#!/usr/bin/env python3
"""Google Drive incremental upload and encrypted backup via rclone."""

from __future__ import annotations

import argparse
import fcntl
import gzip
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from config import (
    atomic_write_json,
    get_logger,
    load_config,
    now_local_iso,
    now_utc_iso,
    read_json,
)

RCLONE_BIN = shutil.which("rclone") or "/usr/local/bin/rclone"


def _list_configured_remotes(rclone_conf: Path) -> List[str]:
    if not rclone_conf.exists() or rclone_conf.stat().st_size == 0:
        return []
    proc = subprocess.run(
        [RCLONE_BIN, "listremotes", "--config", str(rclone_conf)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        return []
    return [line.strip().rstrip(":") for line in proc.stdout.splitlines() if line.strip()]


def _run_rclone_with_retry(
    args: List[str],
    rclone_conf: Path,
    max_retries: int,
    retry_delay_sec: int,
    logger: Any,
    timeout_sec: int = 600,
) -> subprocess.CompletedProcess:
    cmd = [RCLONE_BIN, "--config", str(rclone_conf)] + args
    last_proc = None
    for attempt in range(1, max_retries + 1):
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)
        last_proc = proc
        if proc.returncode == 0:
            return proc
        logger.warning(
            "rclone attempt %d/%d failed (rc=%d): %s",
            attempt,
            max_retries,
            proc.returncode,
            (proc.stderr or proc.stdout).strip().splitlines()[-1:] or "",
        )
        if attempt < max_retries:
            time.sleep(retry_delay_sec * attempt)
    assert last_proc is not None
    return last_proc


def count_pending_files(
    cloud_dir: Path,
    rclone_conf: Path,
    remote_target: str,
) -> Optional[int]:
    """Return number of files in cloud_dir that differ or are missing on remote_target."""
    if not cloud_dir.exists():
        return 0
    local_files = [p for p in cloud_dir.rglob("*") if p.is_file() and not p.name.startswith(".")]
    if not local_files:
        return 0
    proc = subprocess.run(
        [
            RCLONE_BIN,
            "copy",
            str(cloud_dir),
            remote_target,
            "--config",
            str(rclone_conf),
            "--dry-run",
            "--no-traverse",
            "--combined",
            "-",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    # Fallback: use rclone check --one-way --combined -
    proc = subprocess.run(
        [
            RCLONE_BIN,
            "check",
            str(cloud_dir),
            remote_target,
            "--config",
            str(rclone_conf),
            "--one-way",
            "--combined",
            "-",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode not in (0, 1):
        return None
    pending = 0
    for line in proc.stdout.splitlines():
        if line and line[0] in ("+", "*", "!"):
            pending += 1
    return pending


def upload_cloud_dir(base_dir: Optional[Path] = None, verify: bool = True) -> Dict[str, Any]:
    """Non-destructively copy /srv/health/cloud to gdrive:Health/, uploading latest.md LAST."""
    cfg, paths = load_config(base_dir)
    paths.ensure_runtime_dirs()
    logger = get_logger("health.upload", paths)
    tz_name = cfg.get("timezone", "Asia/Shanghai")
    rcfg = cfg["rclone"]
    rclone_conf = Path(rcfg["config_path"])
    drive_remote = rcfg["drive_remote"]
    drive_root = rcfg["drive_root_dir"].strip("/")
    remote_target = f"{drive_remote}:{drive_root}"
    max_retries = int(rcfg.get("max_retries", 3))
    retry_delay = int(rcfg.get("retry_delay_sec", 10))

    lock_path = paths.state / "upload.lock"
    rerun_flag = paths.state / "upload_rerun_requested"
    lock_fd = lock_path.open("w", encoding="utf-8")
    try:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Coalesce concurrent upload requests so latest.md & newly exported CSVs are never dropped
            try:
                rerun_flag.write_text(now_utc_iso(), encoding="utf-8")
            except OSError:
                pass
            logger.info("Another upload process is running; flagged coalesced follow-up pass.")
            return {"status": "queued_coalesced"}

        state_path = paths.state / "status.json"
        status = read_json(state_path, default={}) or {}

        remotes = _list_configured_remotes(rclone_conf)
        if drive_remote not in remotes:
            logger.info("Google Drive remote '%s' not configured yet; local archive intact.", drive_remote)
            status.update(
                {
                    "gdrive_configured": False,
                    "gdrive_status": "pending_oauth",
                    "pending_cloud_upload": True,
                }
            )
            atomic_write_json(state_path, status)
            return {"status": "pending_oauth"}

        # Loop up to 3 passes if another ingest requested a coalesced follow-up upload while we ran
        verified_ok = True
        pending_cnt = 0
        for pass_idx in range(1, 4):
            try:
                rerun_flag.unlink(missing_ok=True)
            except OSError:
                pass

            local_files = [p for p in paths.cloud.rglob("*") if p.is_file() and not p.name.startswith(".")]
            if not local_files:
                logger.info("Cloud export directory is empty; nothing to upload.")
                return {"status": "empty"}

            # Step 1: Non-destructive copy of everything EXCEPT latest.md
            logger.info("Uploading %d cloud files (pass %d, excluding latest.md first) to %s", len(local_files), pass_idx, remote_target)
            p1 = _run_rclone_with_retry(
                [
                    "copy",
                    str(paths.cloud),
                    remote_target,
                    "--exclude",
                    "/latest.md",
                    "--exclude",
                    ".*",
                    "--transfers",
                    "2",
                    "--checkers",
                    "4",
                    "--low-level-retries",
                    "5",
                    "--contimeout",
                    "30s",
                    "--timeout",
                    "120s",
                    "--stats",
                    "0",
                ],
                rclone_conf=rclone_conf,
                max_retries=max_retries,
                retry_delay_sec=retry_delay,
                logger=logger,
            )
            if p1.returncode != 0:
                err = "rclone copy failed (data files); will retry on next schedule"
                logger.error(err)
                status.update(
                    {
                        "gdrive_configured": True,
                        "gdrive_status": "upload_failed",
                        "pending_cloud_upload": True,
                        "last_error": err,
                        "last_error_at_local": now_local_iso(tz_name),
                    }
                )
                atomic_write_json(state_path, status)
                return {"status": "error", "error": err}

            # Step 2: Upload latest.md LAST so index never outruns data files
            latest_md = paths.cloud / "latest.md"
            if latest_md.exists():
                p2 = _run_rclone_with_retry(
                    [
                        "copyto",
                        str(latest_md),
                        f"{remote_target}/latest.md",
                        "--low-level-retries",
                        "5",
                        "--contimeout",
                        "30s",
                        "--timeout",
                        "120s",
                    ],
                    rclone_conf=rclone_conf,
                    max_retries=max_retries,
                    retry_delay_sec=retry_delay,
                    logger=logger,
                )
                if p2.returncode != 0:
                    err = "rclone copyto failed for latest.md; will retry"
                    logger.error(err)
                    status.update(
                        {
                            "gdrive_configured": True,
                            "gdrive_status": "upload_failed",
                            "pending_cloud_upload": True,
                            "last_error": err,
                            "last_error_at_local": now_local_iso(tz_name),
                        }
                    )
                    atomic_write_json(state_path, status)
                    return {"status": "error", "error": err}

            if not rerun_flag.exists():
                break
            logger.info("Detected concurrent export during upload pass %d; running coalesced follow-up pass", pass_idx)

        # Step 3: Verify integrity (one-way checksum & size verification on Google Drive)
        verified_ok = True
        pending_cnt = 0
        if verify:
            chk = subprocess.run(
                [
                    RCLONE_BIN,
                    "check",
                    str(paths.cloud),
                    remote_target,
                    "--config",
                    str(rclone_conf),
                    "--one-way",
                    "--exclude",
                    ".*",
                    "--checkers",
                    "4",
                ],
                capture_output=True,
                text=True,
                timeout=300,
            )
            if chk.returncode != 0:
                verified_ok = False
                pending_cnt = count_pending_files(paths.cloud, rclone_conf, remote_target) or 1
                logger.warning("rclone one-way verification reported discrepancies (pending=%d)", pending_cnt)

        status.update(
            {
                "gdrive_configured": True,
                "gdrive_status": "ok" if verified_ok else "verify_mismatch",
                "last_cloud_upload_success_utc": now_utc_iso(),
                "last_cloud_upload_success_local": now_local_iso(tz_name),
                "pending_cloud_upload": not verified_ok,
                "pending_files_count": pending_cnt,
            }
        )
        if verified_ok:
            status["last_error"] = ""
            status["last_error_at_local"] = ""
        atomic_write_json(state_path, status)
        logger.info("Google Drive upload completed (verified=%s, files=%d)", verified_ok, len(local_files))
        return {"status": "ok" if verified_ok else "verify_mismatch", "files": len(local_files)}
    finally:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fd.close()


def create_consistent_db_backup(archive_db_path: Path, out_gz_path: Path) -> Path:
    """Use SQLite online backup API to create a verified, gzipped DB backup."""
    out_gz_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = out_gz_path.parent / f".backup_{os.getpid()}.sqlite"
    try:
        src = sqlite3.connect(str(archive_db_path), timeout=30.0)
        dst = sqlite3.connect(str(tmp_db))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

        # Verify backup integrity before compressing
        chk = sqlite3.connect(f"file:{tmp_db.as_posix()}?mode=ro", uri=True)
        try:
            qc = [r[0] for r in chk.execute("PRAGMA quick_check").fetchall()]
            if qc != ["ok"]:
                raise RuntimeError(f"Backup DB failed quick_check: {qc}")
        finally:
            chk.close()

        tmp_gz = out_gz_path.parent / f".{out_gz_path.name}.tmp"
        with tmp_db.open("rb") as f_in, gzip.open(tmp_gz, "wb", compresslevel=6) as f_out:
            shutil.copyfileobj(f_in, f_out, length=1024 * 1024)
        os.replace(tmp_gz, out_gz_path)
        return out_gz_path
    finally:
        tmp_db.unlink(missing_ok=True)


def run_encrypted_backup(
    base_dir: Optional[Path] = None,
    verify_restore: bool = False,
) -> Dict[str, Any]:
    """Create consistent archive DB backup and upload encrypted DB + latest ZIP snapshot via rclone crypt."""
    cfg, paths = load_config(base_dir)
    paths.ensure_runtime_dirs()
    logger = get_logger("health.backup", paths)
    tz_name = cfg.get("timezone", "Asia/Shanghai")
    rcfg = cfg["rclone"]
    rclone_conf = Path(rcfg["config_path"])
    crypt_remote = rcfg["crypt_remote"]
    max_retries = int(rcfg.get("max_retries", 3))
    retry_delay = int(rcfg.get("retry_delay_sec", 10))

    archive_db = paths.database / "health_archive.sqlite"
    if not archive_db.exists():
        logger.info("No archive database yet; nothing to back up.")
        return {"status": "no_database"}

    backup_dir = paths.database / "backups"
    ts = datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d_%H%M%S")
    gz_path = backup_dir / f"health_archive_{ts}.sqlite.gz"
    create_consistent_db_backup(archive_db, gz_path)
    logger.info("Created local consistent DB backup: %s (%d bytes)", gz_path.name, gz_path.stat().st_size)

    # Prune local DB backups to latest 7
    local_bks = sorted(backup_dir.glob("health_archive_*.sqlite.gz"), reverse=True)
    for old_bk in local_bks[7:]:
        old_bk.unlink(missing_ok=True)

    state_path = paths.state / "status.json"
    status = read_json(state_path, default={}) or {}
    status["last_local_backup_local"] = now_local_iso(tz_name)
    status["last_local_backup_file"] = gz_path.name

    remotes = _list_configured_remotes(rclone_conf)
    if crypt_remote not in remotes:
        logger.info("Encrypted remote '%s' not configured yet; local backup saved.", crypt_remote)
        status["crypt_backup_status"] = "pending_config"
        atomic_write_json(state_path, status)
        return {"status": "local_only", "backup_file": str(gz_path)}

    # Upload encrypted DB backup
    p1 = _run_rclone_with_retry(
        ["copy", str(gz_path), f"{crypt_remote}:database/", "--low-level-retries", "5"],
        rclone_conf=rclone_conf,
        max_retries=max_retries,
        retry_delay_sec=retry_delay,
        logger=logger,
    )
    if p1.returncode != 0:
        status["crypt_backup_status"] = "upload_failed"
        atomic_write_json(state_path, status)
        return {"status": "error", "error": "Failed to upload encrypted DB backup"}

    # Upload valid ZIP snapshots & HealthBridge NDJSON.GZ batches to encrypted remote (non-destructive incremental copy)
    if paths.snapshots.exists():
        p2 = _run_rclone_with_retry(
            [
                "copy",
                str(paths.snapshots),
                f"{crypt_remote}:snapshots/",
                "--include",
                "HealthConnect_*.zip",
                "--include",
                "batches/**",
                "--transfers",
                "2",
                "--low-level-retries",
                "5",
            ],
            rclone_conf=rclone_conf,
            max_retries=max_retries,
            retry_delay_sec=retry_delay,
            logger=logger,
        )
        if p2.returncode != 0:
            status["crypt_backup_status"] = "snapshot_upload_failed"
            atomic_write_json(state_path, status)
            return {"status": "error", "error": "Failed to upload encrypted snapshots"}

    # Upload archived raw OPPO ZIP/CSV files to encrypted remote (strictly separated from plaintext cloud/)
    if paths.oppo_archive.exists():
        p_oppo = _run_rclone_with_retry(
            [
                "copy",
                str(paths.oppo_archive),
                f"{crypt_remote}:oppo_archive/",
                "--transfers",
                "2",
                "--low-level-retries",
                "5",
            ],
            rclone_conf=rclone_conf,
            max_retries=max_retries,
            retry_delay_sec=retry_delay,
            logger=logger,
        )
        if p_oppo.returncode != 0:
            status["crypt_backup_status"] = "oppo_archive_upload_failed"
            atomic_write_json(state_path, status)
            return {"status": "error", "error": "Failed to upload encrypted OPPO archive"}

    restore_verified = False
    if verify_restore:
        with tempfile.TemporaryDirectory(prefix="hc_restore_chk_", dir=str(paths.tmp)) as td:
            td_p = Path(td)
            p3 = _run_rclone_with_retry(
                ["copyto", f"{crypt_remote}:database/{gz_path.name}", str(td_p / gz_path.name)],
                rclone_conf=rclone_conf,
                max_retries=max_retries,
                retry_delay_sec=retry_delay,
                logger=logger,
            )
            if p3.returncode != 0:
                raise RuntimeError("Encrypted backup restore download failed")
            restored_db = td_p / "restored.sqlite"
            with gzip.open(td_p / gz_path.name, "rb") as fin, restored_db.open("wb") as fout:
                shutil.copyfileobj(fin, fout)
            chk = sqlite3.connect(f"file:{restored_db.as_posix()}?mode=ro", uri=True)
            try:
                ic = [r[0] for r in chk.execute("PRAGMA integrity_check").fetchall()]
                if ic != ["ok"]:
                    raise RuntimeError(f"Restored DB integrity_check failed: {ic}")
            finally:
                chk.close()
            restore_verified = True
            logger.info("Verified encrypted backup restore + integrity_check OK!")

    status["crypt_backup_status"] = "ok"
    status["last_crypt_backup_local"] = now_local_iso(tz_name)
    atomic_write_json(state_path, status)
    return {"status": "ok", "backup_file": gz_path.name, "restore_verified": restore_verified}


def main() -> int:
    ap = argparse.ArgumentParser(description="Health Connect Google Drive sync & encrypted backup")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_up = sub.add_parser("upload", help="Upload cloud CSV/Markdown to Google Drive")
    p_up.add_argument("--no-verify", action="store_true")
    p_bk = sub.add_parser("backup", help="Create DB backup and upload encrypted backup")
    p_bk.add_argument("--verify-restore", action="store_true")
    args = ap.parse_args()

    if args.cmd == "upload":
        res = upload_cloud_dir(verify=not args.no_verify)
        print(res)
        return 0 if res.get("status") in ("ok", "pending_oauth", "empty", "locked") else 1
    if args.cmd == "backup":
        res = run_encrypted_backup(verify_restore=args.verify_restore)
        print(res)
        return 0 if res.get("status") in ("ok", "local_only", "no_database") else 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
