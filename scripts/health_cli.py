#!/usr/bin/env python3
"""Unified CLI for health-status, health-check, health-import, health-upload, health-backup."""

from __future__ import annotations

import argparse
import http.client
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Tuple

from cloud_sync import run_encrypted_backup, upload_cloud_dir
from config import atomic_write_json, get_logger, load_config, now_local_iso, read_json
from healthbridge_ingest import run_batch_ingest
from oppo_importer import run_oppo_ingest
from zip_ingest import run_ingest


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def _fmt_bytes(n: int) -> str:
    val = float(n)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if val < 1024.0 or unit == "GiB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{n} B"


def _systemd_active(unit: str) -> str:
    try:
        proc = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=5)
        return proc.stdout.strip() or proc.stderr.strip() or "unknown"
    except Exception:
        return "unavailable"


def _probe_local_webdav(host: str = "127.0.0.1", port: int = 8090) -> Tuple[bool, str]:
    try:
        conn = http.client.HTTPConnection(host, port, timeout=5)
        conn.request("OPTIONS", "/")
        resp = conn.getresponse()
        resp.read()
        conn.close()
        # 401 proves server is listening AND enforcing Basic Auth!
        if resp.status == 401:
            return True, "listening (401 auth enforced)"
        return False, f"unexpected HTTP {resp.status}"
    except Exception as exc:
        return False, str(exc)


def _check_staleness(status: Dict, stale_hours: int) -> Tuple[bool, str]:
    last_utc = status.get("last_parse_success_utc")
    if not last_utc:
        return False, "尚未收到首份有效 ZIP（等待手机首次导出）"
    try:
        dt = datetime.strptime(last_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        age_h = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
        if age_h > stale_hours:
            return True, f"异常：已连续 {age_h:.1f} 小时未收到新的有效 ZIP（阈值 {stale_hours} 小时）"
        return False, f"正常（距上次有效导入 {age_h:.1f} 小时）"
    except Exception:
        return False, "未知"


def cmd_status() -> int:
    cfg, paths = load_config()
    status = read_json(paths.state / "status.json", default={}) or {}
    stale_h = int(cfg["monitoring"]["stale_warning_hours"])
    is_stale, stale_msg = _check_staleness(status, stale_h)
    wd_ok, wd_detail = _probe_local_webdav()

    # Live DB counts if archive exists
    db_path = paths.database / "health_archive.sqlite"
    wk_cnt = status.get("archive_workouts_total", 0)
    hr_cnt = status.get("archive_hr_samples_total", 0)
    sl_cnt = status.get("archive_sleep_sessions_total", 0)
    if db_path.exists():
        try:
            conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
            wk_cnt = conn.execute("SELECT COUNT(*) FROM workouts").fetchone()[0]
            hr_cnt = conn.execute("SELECT COUNT(*) FROM heart_rate_samples").fetchone()[0]
            sl_cnt = conn.execute("SELECT COUNT(*) FROM sleep_sessions").fetchone()[0]
            conn.close()
        except Exception:
            pass

    total_disk = _dir_size_bytes(paths.base)
    dr = status.get("date_range") or []
    dr_str = f"{dr[0]} ~ {dr[1]}" if len(dr) == 2 else "暂无"
    z_sz = status.get("last_zip_size_bytes")
    z_sz_str = _fmt_bytes(int(z_sz)) if z_sz is not None else "暂无"

    print("========== 个人运动健康数据归档系统状态 ==========")
    print(f"统一入口网关状态     : health-gateway={_systemd_active('health-gateway.service')} | 本地探测={wd_detail}")
    print(f"WebDAV 后端服务状态  : health-webdav={_systemd_active('health-webdav.service')}")
    print(f"Cloudflare Tunnel    : cloudflared={_systemd_active('cloudflared.service')}")
    print(f"上次收到 HC 批次     : {status.get('last_zip_received_at_local') or '暂无'} ({status.get('last_zip_filename') or '-'})")
    print(f"上次导入 OPPO 数据   : {status.get('last_oppo_imported_local') or '暂无'} ({status.get('last_oppo_filename') or '-'}, status={status.get('last_oppo_status') or '-'})")
    print(f"ZIP 大小与完整性     : {z_sz_str} | 完整性={status.get('last_zip_integrity') or '暂无'}")
    print(f"上次成功解析时间     : {status.get('last_parse_success_local') or '暂无'}")
    print(f"同步鲜活度检查       : {stale_msg}")
    print(f"累计归档统计         : HC运动 {wk_cnt} 次 | 统一融合运动 {status.get('canonical_workouts_total', wk_cnt)} 次 | 原始心率 {hr_cnt} 点 | 睡眠 {sl_cnt} 条")
    print(f"数据覆盖日期         : {dr_str}")
    print(f"Google Drive 状态    : {status.get('gdrive_status') or 'pending_oauth'} | 最近成功上传={status.get('last_cloud_upload_success_local') or '暂无'}")
    print(f"待上传文件状态       : pending={status.get('pending_cloud_upload', False)} | 待传数={status.get('pending_files_count', 0)}")
    print(f"加密备份状态         : {status.get('crypt_backup_status') or 'pending_config'} | 最近云备份={status.get('last_crypt_backup_local') or '暂无'}")
    print(
        f"健康数据磁盘占用     : 总计 {_fmt_bytes(total_disk)} "
        f"(snapshots={_fmt_bytes(_dir_size_bytes(paths.snapshots))}, "
        f"database={_fmt_bytes(_dir_size_bytes(paths.database))}, "
        f"cloud={_fmt_bytes(_dir_size_bytes(paths.cloud))}, "
        f"logs={_fmt_bytes(_dir_size_bytes(paths.logs))})"
    )
    print(f"最近一次错误         : {status.get('last_error') or '无'} ({status.get('last_error_at_local') or '-'})")
    print("==================================================")
    return 0 if (wd_ok and not is_stale) else 0


def cmd_check() -> int:
    cfg, paths = load_config()
    paths.ensure_runtime_dirs()
    logger = get_logger("health.check", paths)
    tz_name = cfg.get("timezone", "Asia/Shanghai")
    state_path = paths.state / "status.json"
    status = read_json(state_path, default={}) or {}
    issues = []

    wd_ok, wd_detail = _probe_local_webdav()
    if not wd_ok:
        issues.append(f"WebDAV local probe failed: {wd_detail}")

    db_path = paths.database / "health_archive.sqlite"
    if db_path.exists():
        try:
            conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
            qc = [r[0] for r in conn.execute("PRAGMA quick_check").fetchall()]
            conn.close()
            if qc != ["ok"]:
                issues.append(f"Archive DB quick_check failed: {qc}")
        except Exception as exc:
            issues.append(f"Archive DB check error: {exc}")

    stale_h = int(cfg["monitoring"]["stale_warning_hours"])
    is_stale, stale_msg = _check_staleness(status, stale_h)
    if is_stale:
        issues.append(stale_msg)

    status["last_health_check_local"] = now_local_iso(tz_name)
    status["stale_sync_alert"] = is_stale
    status["health_check_issues"] = issues
    if issues:
        logger.warning("Health check recorded issues: %s", "; ".join(issues))
    else:
        logger.info("Health check OK (webdav=%s, stale=%s)", wd_detail, stale_msg)
    atomic_write_json(state_path, status)

    cmd_status()
    return 1 if any("failed" in i or "error" in i for i in issues) else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Health Connect Archive CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("check")
    p_imp = sub.add_parser("import")
    p_imp.add_argument("--force", action="store_true")
    p_imp.add_argument("--skip-stability", action="store_true")
    p_imp.add_argument("--allow-drop", action="store_true")
    p_imp.add_argument("--no-upload", action="store_true")
    p_up = sub.add_parser("upload")
    p_up.add_argument("--no-verify", action="store_true")
    p_bk = sub.add_parser("backup")
    p_bk.add_argument("--verify-restore", action="store_true")
    args = ap.parse_args()

    if args.cmd == "status":
        return cmd_status()
    if args.cmd == "check":
        return cmd_check()
    if args.cmd == "import":
        res_hb = run_batch_ingest(trigger_upload=not args.no_upload)
        print("healthbridge:", res_hb)
        res_oppo = run_oppo_ingest(trigger_upload=not args.no_upload)
        print("oppo:", res_oppo)
        _, paths = load_config()
        has_zips = any(p.is_file() and p.name.lower().endswith(".zip") for p in paths.incoming.iterdir()) if paths.incoming.exists() else False
        res_zip = {"status": "skipped_no_zip", "processed": 0}
        if has_zips or args.force:
            res_zip = run_ingest(
                force=args.force,
                skip_stability=args.skip_stability,
                allow_drop=args.allow_drop,
                trigger_upload=not args.no_upload,
            )
            print("zip_fallback:", res_zip)
        return 0 if (not res_hb.get("errors") and not res_oppo.get("errors") and not res_zip.get("errors")) else 1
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
