#!/usr/bin/env python3
"""Detect, validate, snapshot, quarantine, and ingest Health Connect ZIP exports."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from archive_db import DataDropGuardError, import_health_connect_db
from config import (
    atomic_write_json,
    get_logger,
    load_config,
    load_enum_mappings,
    now_local_iso,
    now_utc_iso,
    read_json,
    safe_filename_part,
)
from exporter import export_cloud_files
from schema_probe import probe_sqlite_db, write_probe_outputs

SQLITE_MAGIC = b"SQLite format 3\x00"
SNAPSHOT_NAME_RE = re.compile(r"^HealthConnect_(\d{4}-\d{2}-\d{2})_(\d{6})\.zip$")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def is_file_stable(path: Path, stability_wait_sec: int, double_stat_delay_sec: int) -> bool:
    try:
        st1 = path.stat()
    except FileNotFoundError:
        return False
    age = time.time() - st1.st_mtime
    if age < stability_wait_sec:
        return False
    if double_stat_delay_sec > 0:
        time.sleep(double_stat_delay_sec)
    try:
        st2 = path.stat()
    except FileNotFoundError:
        return False
    return st1.st_size == st2.st_size and st1.st_mtime_ns == st2.st_mtime_ns


def _validate_zip_and_extract_db(
    zip_path: Path,
    extract_dir: Path,
    max_zip_mb: int,
    max_uncompressed_mb: int,
    deep_check: bool = False,
) -> Tuple[Path, str]:
    size_bytes = zip_path.stat().st_size
    if size_bytes <= 0:
        raise ValueError("ZIP file is empty (0 bytes)")
    if size_bytes > max_zip_mb * 1024 * 1024:
        raise ValueError(f"ZIP size {size_bytes} exceeds limit {max_zip_mb} MiB")

    if not zipfile.is_zipfile(zip_path):
        raise ValueError("Not a valid ZIP archive")

    max_uncomp_bytes = max_uncompressed_mb * 1024 * 1024
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if not infos:
            raise ValueError("ZIP archive contains no files")

        total_uncomp = 0
        db_member: Optional[zipfile.ZipInfo] = None

        for info in infos:
            # Path traversal & symlink protection
            fname = info.filename
            if fname.startswith("/") or fname.startswith("\\") or ".." in Path(fname).parts:
                raise ValueError(f"Unsafe archive entry path: {fname}")
            # Reject symlinks (Unix mode 0120000 in external_attr >> 16)
            unix_mode = info.external_attr >> 16
            if (unix_mode & 0o170000) == 0o120000:
                raise ValueError(f"Symlink entry rejected: {fname}")
            total_uncomp += info.file_size
            if total_uncomp > max_uncomp_bytes:
                raise ValueError(f"Uncompressed size exceeds limit {max_uncompressed_mb} MiB")

            base = Path(fname).name.lower()
            if not info.is_dir() and base.endswith(".db"):
                if base == "health_connect_export.db" or db_member is None:
                    db_member = info

        bad_member = zf.testzip()
        if bad_member is not None:
            raise ValueError(f"ZIP CRC check failed on member: {bad_member}")

        if db_member is None:
            raise ValueError("No SQLite .db file found inside ZIP archive")

        out_db = extract_dir / "health_connect_export.db"
        with zf.open(db_member, "r") as src, out_db.open("wb") as dst:
            written = 0
            while True:
                buf = src.read(1024 * 1024)
                if not buf:
                    break
                written += len(buf)
                if written > max_uncomp_bytes:
                    raise ValueError("Extracted DB exceeds uncompressed size limit")
                dst.write(buf)

    # Verify SQLite magic header
    with out_db.open("rb") as f:
        header = f.read(16)
    if header != SQLITE_MAGIC:
        raise ValueError("Extracted .db file does not have a valid SQLite 3 header")

    # Verify SQLite integrity in read-only mode
    uri = f"file:{out_db.as_posix()}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    try:
        qc = [r[0] for r in conn.execute("PRAGMA quick_check").fetchall()]
        if qc != ["ok"]:
            ic = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
            raise ValueError(f"SQLite quick_check/integrity_check failed: {qc} / {ic}")
        if deep_check:
            ic = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
            if ic != ["ok"]:
                raise ValueError(f"SQLite integrity_check failed: {ic}")
        # Ensure at least 1 table exists
        tcount = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()[0]
        if tcount <= 0:
            raise ValueError("SQLite database contains no user tables")
    finally:
        conn.close()

    return out_db, sha256_file(out_db)


def _create_dedup_snapshot(
    zip_path: Path,
    zip_sha: str,
    snapshots_dir: Path,
    tz_name: str,
) -> Path:
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = snapshots_dir / ".manifest.json"
    manifest = read_json(manifest_path, default={}) or {}
    existing_name = manifest.get(zip_sha)
    if existing_name and (snapshots_dir / existing_name).exists():
        return snapshots_dir / existing_name

    ts = datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d_%H%M%S")
    snap_name = f"HealthConnect_{ts}.zip"
    snap_path = snapshots_dir / snap_name
    counter = 1
    while snap_path.exists():
        snap_name = f"HealthConnect_{ts}_{counter}.zip"
        snap_path = snapshots_dir / snap_name
        counter += 1

    tmp_snap = snapshots_dir / f".{snap_name}.tmp"
    shutil.copy2(zip_path, tmp_snap)
    os.replace(tmp_snap, snap_path)
    manifest[zip_sha] = snap_name
    atomic_write_json(manifest_path, manifest)
    return snap_path


def prune_snapshots(
    snapshots_dir: Path,
    daily_keep: int = 7,
    weekly_keep: int = 4,
    monthly_keep: int = 12,
) -> List[str]:
    """Prune only system-created snapshots beyond retention policy, always keeping newest valid one."""
    if not snapshots_dir.exists():
        return []
    snaps: List[Tuple[datetime, Path]] = []
    for p in snapshots_dir.iterdir():
        if not p.is_file():
            continue
        m = SNAPSHOT_NAME_RE.match(p.name)
        if not m:
            continue
        dt = datetime.strptime(f"{m.group(1)}_{m.group(2)}", "%Y-%m-%d_%H%M%S")
        snaps.append((dt, p))

    if len(snaps) <= 1:
        return []

    snaps.sort(key=lambda x: x[0], reverse=True)
    keep: set[Path] = {snaps[0][1]}  # Always protect newest valid snapshot

    seen_days: set[str] = set()
    seen_weeks: set[Tuple[int, int]] = set()
    seen_months: set[Tuple[int, int]] = set()

    for dt, p in snaps:
        day_k = dt.strftime("%Y-%m-%d")
        wk_k = (dt.isocalendar().year, dt.isocalendar().week)
        mo_k = (dt.year, dt.month)

        if day_k not in seen_days and len(seen_days) < daily_keep:
            seen_days.add(day_k)
            keep.add(p)
        if wk_k not in seen_weeks and len(seen_weeks) < weekly_keep:
            seen_weeks.add(wk_k)
            keep.add(p)
        if mo_k not in seen_months and len(seen_months) < monthly_keep:
            seen_months.add(mo_k)
            keep.add(p)

    removed: List[str] = []
    for _, p in snaps:
        if p not in keep:
            p.unlink(missing_ok=True)
            removed.append(p.name)

    # Sync manifest
    manifest_path = snapshots_dir / ".manifest.json"
    manifest = read_json(manifest_path, default={}) or {}
    if manifest:
        cleaned = {k: v for k, v in manifest.items() if (snapshots_dir / v).exists()}
        atomic_write_json(manifest_path, cleaned)

    return removed


def _quarantine_file(zip_path: Path, quarantine_dir: Path, reason: str, tz_name: str) -> Path:
    quarantine_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(ZoneInfo(tz_name)).strftime("%Y%m%d_%H%M%S")
    safe = safe_filename_part(zip_path.stem, max_len=50)
    dest = quarantine_dir / f"{ts}_{safe}.zip"
    shutil.copy2(zip_path, dest)
    atomic_write_json(
        quarantine_dir / f"{ts}_{safe}.error.json",
        {
            "quarantined_at_local": now_local_iso(tz_name),
            "original_name": zip_path.name,
            "size_bytes": zip_path.stat().st_size,
            "reason": reason,
        },
    )
    return dest


def run_ingest(
    base_dir: Optional[Path] = None,
    force: bool = False,
    skip_stability: bool = False,
    allow_drop: bool = False,
    deep_check: bool = False,
    trigger_upload: bool = True,
    is_simulation: bool = False,
) -> Dict[str, Any]:
    cfg, paths = load_config(base_dir)
    paths.ensure_runtime_dirs()
    logger = get_logger("health.ingest", paths)
    tz_name = cfg.get("timezone", "Asia/Shanghai")
    ingest_cfg = cfg["ingest"]
    ret_cfg = cfg["retention"]
    enum_mappings = load_enum_mappings(paths)
    enum_verified = bool((enum_mappings.get("_meta") or {}).get("verified_on_real_device", False))

    lock_path = paths.state / "ingest.lock"
    lock_fd = lock_path.open("w", encoding="utf-8")
    try:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info("Another ingest process holds the lock; exiting cleanly.")
            return {"status": "locked", "processed": 0}

        state_path = paths.state / "status.json"
        hashes_path = paths.state / "processed_hashes.json"
        status = read_json(state_path, default={}) or {}
        processed_hashes = read_json(hashes_path, default={}) or {}

        # Discover candidate ZIPs in incoming/ (sorted oldest mtime first so chronological order is preserved)
        candidates = sorted(
            [p for p in paths.incoming.iterdir() if p.is_file() and p.name.lower().endswith(".zip")],
            key=lambda p: p.stat().st_mtime,
        )

        if not candidates:
            logger.info("No ZIP files in incoming directory.")
            return {"status": "idle", "processed": 0}

        processed_count = 0
        errors: List[str] = []

        for zp in candidates:
            if not skip_stability and not is_file_stable(
                zp,
                int(ingest_cfg["stability_wait_sec"]),
                int(ingest_cfg["double_stat_delay_sec"]),
            ):
                logger.info("Skipping unstable/recently-modified file: %s", zp.name)
                continue

            z_size = zp.stat().st_size
            z_sha = sha256_file(zp)
            if not force and z_sha in processed_hashes:
                logger.info("Skipping already processed ZIP (sha256=%s): %s", z_sha[:12], zp.name)
                continue

            logger.info("Processing ZIP: %s (size=%d, sha256=%s)", zp.name, z_size, z_sha[:12])
            tmp_dir = Path(tempfile.mkdtemp(prefix="hc_extract_", dir=str(paths.tmp)))
            try:
                db_path, db_sha = _validate_zip_and_extract_db(
                    zp,
                    tmp_dir,
                    max_zip_mb=int(ingest_cfg["max_zip_mb"]),
                    max_uncompressed_mb=int(ingest_cfg["max_uncompressed_mb"]),
                    deep_check=deep_check,
                )

                probe_report = probe_sqlite_db(db_path, tz_name=tz_name, is_simulation=is_simulation)
                archive_db = paths.database / "health_archive.sqlite"

                import_res = import_health_connect_db(
                    source_db_path=db_path,
                    archive_db_path=archive_db,
                    source_filename=zp.name,
                    zip_sha256=z_sha,
                    db_sha256=db_sha,
                    zip_size_bytes=z_size,
                    probe_report=probe_report,
                    enum_mappings=enum_mappings,
                    max_record_drop_ratio=float(ingest_cfg["max_record_drop_ratio"]),
                    min_records_for_drop_guard=int(ingest_cfg["min_records_for_drop_guard"]),
                    allow_drop=allow_drop,
                )

                # Snapshot only after validation & successful DB merge
                snap_path = _create_dedup_snapshot(zp, z_sha, paths.snapshots, tz_name)

                # Write data_coverage.md & probe JSON, then export cloud CSV/Markdown (latest.md LAST)
                write_probe_outputs(probe_report, paths.processed, paths.cloud, enum_verified=enum_verified)
                export_res = export_cloud_files(
                    archive_db_path=archive_db,
                    cloud_dir=paths.cloud,
                    tz_name=tz_name,
                    enum_verified=enum_verified,
                    stale_warning_hours=int(cfg["monitoring"]["stale_warning_hours"]),
                    last_sync_error="",
                    is_simulation=is_simulation,
                )

                # Update persistent state
                processed_hashes[z_sha] = {
                    "filename": zp.name,
                    "processed_at_utc": now_utc_iso(),
                    "snapshot": snap_path.name,
                    "run_id": import_res["run_id"],
                }
                atomic_write_json(hashes_path, processed_hashes)

                status.update(
                    {
                        "last_zip_received_at_local": datetime.fromtimestamp(
                            zp.stat().st_mtime, tz=timezone.utc
                        )
                        .astimezone(ZoneInfo(tz_name))
                        .isoformat(timespec="seconds"),
                        "last_zip_filename": zp.name,
                        "last_zip_size_bytes": z_size,
                        "last_zip_sha256": z_sha,
                        "last_zip_integrity": "ok",
                        "last_parse_success_utc": now_utc_iso(),
                        "last_parse_success_local": now_local_iso(tz_name),
                        "last_snapshot": snap_path.name,
                        "schema_fingerprint": probe_report["schema_fingerprint"],
                        "archive_workouts_total": import_res["archive_workouts_total"],
                        "archive_hr_samples_total": import_res["archive_hr_samples_total"],
                        "archive_sleep_sessions_total": import_res["archive_sleep_sessions_total"],
                        "date_range": export_res["date_range"],
                        "last_error": "",
                        "last_error_at_local": "",
                        "pending_cloud_upload": True,
                    }
                )
                atomic_write_json(state_path, status)
                processed_count += 1
                logger.info(
                    "Successfully ingested %s -> run_id=%d, workouts=%d, hr_samples=%d, snapshot=%s",
                    zp.name,
                    import_res["run_id"],
                    import_res["archive_workouts_total"],
                    import_res["archive_hr_samples_total"],
                    snap_path.name,
                )

            except (ValueError, sqlite3.Error, zipfile.BadZipFile, DataDropGuardError) as exc:
                reason = f"{type(exc).__name__}: {exc}"
                logger.error("Rejected/quarantined ZIP %s: %s", zp.name, reason)
                qpath = _quarantine_file(zp, paths.quarantine, reason, tz_name)
                errors.append(f"{zp.name}: {reason}")
                status.update(
                    {
                        "last_zip_integrity": f"failed ({type(exc).__name__})",
                        "last_quarantine_file": qpath.name,
                        "last_error": reason,
                        "last_error_at_local": now_local_iso(tz_name),
                    }
                )
                atomic_write_json(state_path, status)
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        # Prune old snapshots if any new snapshot was created
        if processed_count > 0:
            pruned = prune_snapshots(
                paths.snapshots,
                daily_keep=int(ret_cfg["daily_keep"]),
                weekly_keep=int(ret_cfg["weekly_keep"]),
                monthly_keep=int(ret_cfg["monthly_keep"]),
            )
            if pruned:
                logger.info("Pruned %d expired snapshots: %s", len(pruned), ", ".join(pruned))

            # Trigger Google Drive upload immediately after successful parse (if enabled)
            if trigger_upload:
                try:
                    from cloud_sync import upload_cloud_dir

                    upload_cloud_dir(base_dir=paths.base)
                except Exception as exc:
                    logger.error("Post-ingest cloud upload failed (will retry later): %s", exc)

        return {
            "status": "ok" if not errors else "partial_or_error",
            "processed": processed_count,
            "errors": errors,
        }
    finally:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fd.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Health Connect ZIP ingest pipeline")
    ap.add_argument("--force", action="store_true", help="Re-process even if SHA-256 was already processed")
    ap.add_argument("--skip-stability", action="store_true", help="Do not wait for file mtime stability")
    ap.add_argument("--allow-drop", action="store_true", help="Allow massive record count drop")
    ap.add_argument("--deep-check", action="store_true", help="Run full PRAGMA integrity_check")
    ap.add_argument("--no-upload", action="store_true", help="Skip automatic Google Drive upload after ingest")
    ap.add_argument("--prune-only", action="store_true", help="Only prune expired snapshots")
    args = ap.parse_args()

    cfg, paths = load_config()
    if args.prune_only:
        pruned = prune_snapshots(
            paths.snapshots,
            daily_keep=int(cfg["retention"]["daily_keep"]),
            weekly_keep=int(cfg["retention"]["weekly_keep"]),
            monthly_keep=int(cfg["retention"]["monthly_keep"]),
        )
        print(f"Pruned {len(pruned)} expired snapshots.")
        return 0

    res = run_ingest(
        force=args.force,
        skip_stability=args.skip_stability,
        allow_drop=args.allow_drop,
        deep_check=args.deep_check,
        trigger_upload=not args.no_upload,
    )
    if res.get("errors"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
