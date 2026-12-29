#!/usr/bin/env python3
"""End-to-end OPPO ZIP/CSV import orchestrator.

Pipeline:
  File validation (size, format, SHA-256, ZIP traversal/bomb/type check)
  -> Immutable raw archive (/srv/health/oppo/archive/)
  -> Multi-table CSV parsing
  -> Single-transaction SQLite ingest + dual-source fusion
  -> Export unified Google Drive views (latest.md last)
  -> Google Drive incremental sync via rclone
"""

from __future__ import annotations

import argparse
import csv
try:
    import fcntl
except ImportError:
    fcntl = None  # Windows local tests; Linux server uses full fcntl.flock
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from archive_db import open_archive_db
from config import (
    atomic_write_json,
    get_logger,
    load_config,
    load_oppo_mappings,
    now_local_iso,
    now_utc_iso,
    read_json,
)
from exporter import export_cloud_files
from oppo_fusion import reconcile_all
from oppo_parser import (
    ZipSecurityError,
    parse_oppo_export_into_db,
    sha256_file,
    validate_and_extract_oppo_zip,
)
from oppo_schema import ensure_oppo_fusion_schema


def _process_single_file(
    incoming_path: Path,
    base_dir: Optional[Path],
    cfg: Dict[str, Any],
    paths: Any,
    logger: Any,
    trigger_upload: bool = True,
    is_simulation: bool = False,
) -> Dict[str, Any]:
    tz_name = cfg.get("timezone", "Asia/Shanghai")
    ingest_cfg = cfg.get("ingest") or {}
    max_zip_mb = int(ingest_cfg.get("max_zip_mb", 200))
    max_uncomp_mb = int(ingest_cfg.get("max_uncompressed_mb", 1024))
    orig_name = incoming_path.name
    now_utc = now_utc_iso()
    import_id = f"oppo_{datetime.now(ZoneInfo(tz_name)).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"

    # Move into processing/ atomically
    proc_path = paths.oppo_processing / f"{import_id}_{orig_name}"
    shutil.move(str(incoming_path), str(proc_path))

    archive_db = paths.database / "health_archive.sqlite"
    conn = open_archive_db(archive_db)
    ensure_oppo_fusion_schema(conn)

    try:
        file_size = proc_path.stat().st_size
        file_sha = sha256_file(proc_path)

        # Idempotency check by SHA-256
        dup = conn.execute(
            "SELECT import_id, imported_at, date_min, date_max, table_count, succeeded_tables, failed_tables, row_count, processing_status "
            "FROM oppo_imports WHERE sha256 = ? AND processing_status IN ('success', 'partial') ORDER BY imported_at DESC LIMIT 1",
            (file_sha,),
        ).fetchone()
        if dup is not None:
            proc_path.unlink(missing_ok=True)
            result = {
                "status": "duplicate",
                "import_id": dup["import_id"],
                "original_filename": orig_name,
                "sha256": file_sha,
                "date_min": dup["date_min"],
                "date_max": dup["date_max"],
                "table_count": dup["table_count"],
                "succeeded_tables": dup["succeeded_tables"],
                "failed_tables": dup["failed_tables"],
                "row_count": dup["row_count"],
                "message": f"相同文件（SHA-256={file_sha[:12]}）已于 {dup['imported_at']} 导入，已幂等跳过。",
            }
            logger.info("OPPO duplicate ZIP skipped idempotently: %s (%s)", orig_name, file_sha[:12])
            return result

        # Extract into isolated temp directory inside oppo/processing/
        with tempfile.TemporaryDirectory(prefix=f"{import_id}_ext_", dir=str(paths.oppo_processing)) as tmp_ext:
            ext_dir = Path(tmp_ext)
            ext_lower = proc_path.suffix.lower()
            if ext_lower == ".zip":
                validate_and_extract_oppo_zip(
                    proc_path,
                    ext_dir,
                    max_zip_mb=max_zip_mb,
                    max_uncompressed_mb=max_uncomp_mb,
                )
            elif ext_lower == ".csv":
                if file_size > max_zip_mb * 1024 * 1024:
                    raise ZipSecurityError(f"CSV exceeds max size limit ({max_zip_mb} MB)")
                shutil.copy2(proc_path, ext_dir / orig_name)
            else:
                raise ZipSecurityError(f"Unsupported file extension: {ext_lower} (only .zip / .csv allowed)")

            # Archive immutable raw upload before DB commit
            arch_name = f"{datetime.now(ZoneInfo(tz_name)).strftime('%Y%m%d_%H%M%S')}_{file_sha[:12]}_{orig_name}"
            arch_path = paths.oppo_archive / arch_name
            if not arch_path.exists():
                shutil.copy2(proc_path, arch_path)

            mappings = load_oppo_mappings(paths)

            with conn:
                conn.execute(
                    """
                    INSERT INTO oppo_imports (
                        import_id, source, original_filename, sha256, size_bytes,
                        imported_at, processing_status, archive_path
                    ) VALUES (?, 'oppo_health_export', ?, ?, ?, ?, 'running', ?)
                    """,
                    (import_id, orig_name, file_sha, file_size, now_utc, str(arch_path)),
                )
                parse_res = parse_oppo_export_into_db(
                    conn=conn,
                    extracted_dir=ext_dir,
                    import_id=import_id,
                    mappings=mappings,
                    tz_name=tz_name,
                )
                fusion_res = reconcile_all(conn, tz_name=tz_name, recompute_hc_aggregates=True)

                proc_status = "success" if parse_res["failed_tables"] == 0 else "partial"
                conn.execute(
                    """
                    UPDATE oppo_imports
                    SET export_time = ?, schema_version = ?, table_count = ?,
                        succeeded_tables = ?, failed_tables = ?, skipped_tables = ?,
                        row_count = ?, date_min = ?, date_max = ?,
                        processing_status = ?, table_report_json = ?
                    WHERE import_id = ?
                    """,
                    (
                        parse_res["export_time"],
                        parse_res["schema_version"],
                        parse_res["table_count"],
                        parse_res["succeeded_tables"],
                        parse_res["failed_tables"],
                        parse_res["skipped_tables"],
                        parse_res["row_count"],
                        parse_res["date_min"],
                        parse_res["date_max"],
                        proc_status,
                        json.dumps(parse_res["table_reports"], ensure_ascii=False),
                        import_id,
                    ),
                )

        # Remove processing copy after successful archival & commit
        proc_path.unlink(missing_ok=True)

        # Regenerate unified Google Drive files (latest.md written LAST)
        export_res = export_cloud_files(
            archive_db_path=archive_db,
            cloud_dir=paths.cloud,
            tz_name=tz_name,
            enum_verified=True,
            stale_warning_hours=int(cfg["monitoring"]["stale_warning_hours"]),
            last_sync_error="",
            is_simulation=is_simulation,
        )

        # Update shared status.json & per-import audit report
        state_path = paths.state / "status.json"
        status = read_json(state_path, default={}) or {}
        status.update(
            {
                "last_oppo_import_id": import_id,
                "last_oppo_filename": orig_name,
                "last_oppo_sha256": file_sha,
                "last_oppo_imported_local": now_local_iso(tz_name),
                "last_oppo_status": proc_status,
                "last_oppo_date_range": [parse_res["date_min"], parse_res["date_max"]],
                "last_oppo_tables_ok": parse_res["succeeded_tables"],
                "last_oppo_tables_failed": parse_res["failed_tables"],
                "last_oppo_rows": parse_res["row_count"],
                "canonical_workouts_total": fusion_res["canonical_total"],
                "date_range": export_res["date_range"],
                "pending_cloud_upload": True,
            }
        )
        atomic_write_json(state_path, status)

        report = {
            "status": proc_status,
            "import_id": import_id,
            "original_filename": orig_name,
            "sha256": file_sha,
            "size_bytes": file_size,
            "export_time": parse_res["export_time"],
            "imported_at_utc": now_utc,
            "imported_at_local": now_local_iso(tz_name),
            "date_min": parse_res["date_min"],
            "date_max": parse_res["date_max"],
            "csv_table_count": parse_res["csv_table_count"],
            "table_count": parse_res["table_count"],
            "succeeded_tables": parse_res["succeeded_tables"],
            "failed_tables": parse_res["failed_tables"],
            "skipped_tables": parse_res["skipped_tables"],
            "row_count": parse_res["row_count"],
            "fusion": fusion_res,
            "export": export_res,
            "swim_checks": parse_res.get("swim_checks", []),
            "table_reports": parse_res["table_reports"],
            "error_message": "",
        }
        atomic_write_json(paths.oppo_processed / f"{import_id}_report.json", report)

        if trigger_upload:
            try:
                from cloud_sync import upload_cloud_dir

                up_res = upload_cloud_dir(base_dir=paths.base)
                report["cloud_upload"] = up_res
            except Exception as exc:
                logger.error("Post-OPPO-ingest Google Drive upload failed (will retry): %s", exc)
                report["cloud_upload"] = {"status": "retry_pending", "error": str(exc)}

        logger.info(
            "OPPO import %s (%s) completed: status=%s, csv_tables=%d, ok=%d, failed=%d, rows=%d, canonical_workouts=%d",
            import_id, orig_name, proc_status, parse_res["csv_table_count"],
            parse_res["succeeded_tables"], parse_res["failed_tables"], parse_res["row_count"],
            fusion_res["canonical_total"],
        )
        return report

    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}"
        logger.error("OPPO import %s (%s) FAILED: %s", import_id, orig_name, err_msg)
        failed_dst = paths.oppo_failed / f"{import_id}_{orig_name}"
        if proc_path.exists():
            shutil.move(str(proc_path), str(failed_dst))
        atomic_write_json(
            paths.oppo_failed / f"{import_id}_error.json",
            {
                "import_id": import_id,
                "original_filename": orig_name,
                "error_message": err_msg,
                "failed_at_local": now_local_iso(tz_name),
            },
        )
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO oppo_imports (
                        import_id, source, original_filename, sha256, size_bytes,
                        imported_at, processing_status, error_message
                    ) VALUES (?, 'oppo_health_export', ?, ?, ?, ?, 'failed', ?)
                    ON CONFLICT(import_id) DO UPDATE SET processing_status='failed', error_message=excluded.error_message
                    """,
                    (import_id, orig_name, "", 0, now_utc, err_msg),
                )
        except Exception:
            pass
        return {
            "status": "failed",
            "import_id": import_id,
            "original_filename": orig_name,
            "error_message": err_msg,
        }
    finally:
        conn.close()


_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BATCH_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def get_sync_watermarks(base_dir: Optional[Path] = None) -> Dict[str, int]:
    """Return {table_name: last_ts} from oppo_sync_watermarks (seeding from archive DB if empty)."""
    _, paths = load_config(base_dir)
    archive_db = paths.database / "health_archive.sqlite"
    if not archive_db.exists():
        return {}
    conn = open_archive_db(archive_db)
    ensure_oppo_fusion_schema(conn)
    try:
        rows = conn.execute("SELECT table_name, last_ts FROM oppo_sync_watermarks WHERE last_ts > 0").fetchall()
        return {str(r["table_name"]): int(r["last_ts"]) for r in rows}
    finally:
        conn.close()


def seed_watermarks_from_manifest(manifest_path: Path, base_dir: Optional[Path] = None) -> int:
    """Seed oppo_sync_watermarks from an existing export_manifest.json without overwriting newer watermarks."""
    _, paths = load_config(base_dir)
    archive_db = paths.database / "health_archive.sqlite"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    now_iso = now_utc_iso()
    conn = open_archive_db(archive_db)
    ensure_oppo_fusion_schema(conn)
    seeded = 0
    try:
        with conn:
            for t in data.get("tables") or []:
                tname = str(t.get("name") or "")
                tcol = str(t.get("time_col") or "")
                max_ts = t.get("max_ts")
                tunit = str(t.get("time_unit") or "")
                if not tname or not _IDENT_RE.match(tname) or max_ts is None:
                    continue
                if tunit not in ("ms", "sec"):
                    continue
                ts_int = int(max_ts)
                if ts_int <= 0:
                    continue
                conn.execute(
                    """
                    INSERT INTO oppo_sync_watermarks (table_name, time_col, last_ts, updated_at, last_batch_id)
                    VALUES (?, ?, ?, ?, 'seed_manifest')
                    ON CONFLICT(table_name) DO UPDATE SET
                        time_col = CASE WHEN excluded.time_col != '' THEN excluded.time_col ELSE oppo_sync_watermarks.time_col END,
                        last_ts = MAX(oppo_sync_watermarks.last_ts, excluded.last_ts),
                        updated_at = excluded.updated_at
                    """,
                    (tname, tcol, ts_int, now_iso),
                )
                seeded += 1
        return seeded
    finally:
        conn.close()


def _split_sectioned_chunks_to_dir(
    chunk_paths: List[Path],
    out_dir: Path,
    batch_id: str,
) -> Tuple[Dict[str, Tuple[str, int, Optional[int], Optional[int], List[str]]], int]:
    """Assemble sectioned CSV chunks (plain or gzip) into per-table CSV files under out_dir/tables/.

    Returns ({table_name: (time_col, row_count, min_ts, max_ts, headers)}, total_rows).
    """
    tables_dir = out_dir / "tables"
    tables_dir.mkdir(parents=True, exist_ok=True)
    try:
        csv.field_size_limit(min(sys.maxsize, 64 * 1024 * 1024))
    except OverflowError:
        csv.field_size_limit(10 * 1024 * 1024)

    table_writers: Dict[str, Any] = {}
    table_files: Dict[str, Any] = {}
    table_meta: Dict[str, Dict[str, Any]] = {}
    total_rows = 0

    try:
        for cp in chunk_paths:
            raw_bytes = cp.read_bytes()
            if raw_bytes[:2] == b"\x1f\x8b":
                text = gzip.decompress(raw_bytes).decode("utf-8", errors="replace")
            else:
                text = raw_bytes.decode("utf-8", errors="replace")

            cur_table: Optional[str] = None
            cur_timecol = ""
            expect_header = False

            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("===TABLE:"):
                    inner = line[len("===TABLE:"):]
                    if inner.endswith("==="):
                        inner = inner[:-3]
                    parts = [p.strip() for p in inner.split("|")]
                    if not parts or not _IDENT_RE.match(parts[0]):
                        cur_table = None
                        expect_header = False
                        continue
                    tname = parts[0]
                    tcol = ""
                    for p in parts[1:]:
                        if p.startswith("TIMECOL:"):
                            cand = p[len("TIMECOL:"):].strip()
                            if cand and _IDENT_RE.match(cand):
                                tcol = cand
                    cur_table = tname
                    cur_timecol = tcol
                    expect_header = True
                    continue

                if cur_table is None:
                    continue

                try:
                    cells = next(csv.reader(io.StringIO(line)))
                except csv.Error:
                    cells = line.split(",")

                if expect_header:
                    headers = [c.strip() for c in cells]
                    if cur_table not in table_meta:
                        fobj = (tables_dir / f"{cur_table}.csv").open("w", encoding="utf-8", newline="")
                        wobj = csv.writer(fobj, lineterminator="\n")
                        wobj.writerow(headers)
                        table_files[cur_table] = fobj
                        table_writers[cur_table] = wobj
                        table_meta[cur_table] = {
                            "time_col": cur_timecol,
                            "headers": headers,
                            "ti": headers.index(cur_timecol) if cur_timecol in headers else -1,
                            "rows": 0,
                            "min_ts": None,
                            "max_ts": None,
                        }
                    expect_header = False
                else:
                    if not cells or (len(cells) == 1 and cells[0] == ""):
                        continue
                    tm = table_meta.get(cur_table)
                    if tm is None:
                        continue
                    table_writers[cur_table].writerow(cells)
                    tm["rows"] += 1
                    total_rows += 1
                    ti = tm["ti"]
                    if ti >= 0 and ti < len(cells):
                        try:
                            v = int(float(cells[ti].strip()))
                            if v > 0:
                                tm["min_ts"] = v if tm["min_ts"] is None else min(tm["min_ts"], v)
                                tm["max_ts"] = v if tm["max_ts"] is None else max(tm["max_ts"], v)
                        except (ValueError, TypeError):
                            pass
    finally:
        for fobj in table_files.values():
            try:
                fobj.close()
            except Exception:
                pass

    # Write synthesized export_manifest.json so standard oppo_parser.py works verbatim
    manifest_tables = []
    summary_map: Dict[str, Tuple[str, int, Optional[int], Optional[int], List[str]]] = {}
    for tname, tm in sorted(table_meta.items()):
        max_ts = tm["max_ts"]
        tunit = "none"
        if max_ts is not None:
            if 1_000_000_000_000 <= max_ts <= 9_999_999_999_999:
                tunit = "ms"
            elif 1_000_000_000 <= max_ts <= 9_999_999_999:
                tunit = "sec"
            else:
                tunit = "unknown"
        manifest_tables.append({
            "name": tname,
            "file": f"tables/{tname}.csv",
            "columns": tm["headers"],
            "time_col": tm["time_col"] or None,
            "time_unit": tunit,
            "total_rows_in_db": tm["rows"],
            "exported_rows": tm["rows"],
            "min_ts": tm["min_ts"],
            "max_ts": max_ts,
            "error": None,
        })
        summary_map[tname] = (tm["time_col"], tm["rows"], tm["min_ts"], max_ts, tm["headers"])

    manifest_obj = {
        "schema_version": 2,
        "mode": "incremental_chunked",
        "batch_id": batch_id,
        "exported_at_iso": now_utc_iso(),
        "total_tables": len(manifest_tables),
        "exported_tables": sum(1 for t in manifest_tables if t["exported_rows"] > 0),
        "total_exported_rows": total_rows,
        "tables": manifest_tables,
    }
    (out_dir / "export_manifest.json").write_text(
        json.dumps(manifest_obj, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return summary_map, total_rows


def receive_incremental_chunk(
    meta: Dict[str, Any],
    chunk_bytes: bytes,
    filename: str = "chunk.csv",
    base_dir: Optional[Path] = None,
    trigger_upload: bool = False,
    is_simulation: bool = False,
) -> Dict[str, Any]:
    """Receive one incremental sectioned CSV chunk from DBKeyHook (supports out-of-order & retries).

    When final=1 and all chunks 1..total_chunks are present, assembles an immutable incremental ZIP
    in /srv/health/oppo/archive/, ingests via parse_oppo_export_into_db + reconcile_all, updates
    oppo_sync_watermarks atomically in the same transaction, and regenerates unified cloud files.
    """
    cfg, paths = load_config(base_dir)
    paths.ensure_runtime_dirs()
    logger = get_logger("health.oppo_ingest", paths)
    tz_name = cfg.get("timezone", "Asia/Shanghai")

    batch_id = str(meta.get("batch_id") or "").strip()
    if not _BATCH_ID_RE.match(batch_id):
        raise ValueError(f"Invalid batch_id: {batch_id!r}")
    chunk_idx = int(meta.get("chunk", 1))
    is_final = 1 if int(meta.get("final", 1)) else 0
    total_chunks = int(meta.get("total_chunks", chunk_idx if is_final else 0))
    if chunk_idx < 1 or chunk_idx > 1000:
        raise ValueError(f"Invalid chunk index: {chunk_idx}")
    if is_final and total_chunks < chunk_idx:
        total_chunks = chunk_idx

    chunk_sha = hashlib.sha256(chunk_bytes).hexdigest()
    now_utc = now_utc_iso()

    lock_path = paths.state / "ingest.lock"
    lock_fd = lock_path.open("w", encoding="utf-8")
    try:
        if fcntl is not None:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX)

        archive_db = paths.database / "health_archive.sqlite"
        conn = open_archive_db(archive_db)
        ensure_oppo_fusion_schema(conn)

        try:
            # 1. Batch-level idempotency check
            b_row = conn.execute("SELECT * FROM oppo_sync_batches WHERE batch_id = ?", (batch_id,)).fetchone()
            if b_row is not None and b_row["status"] == "ingested":
                return {
                    "status": "duplicate",
                    "batch_id": batch_id,
                    "import_id": b_row["import_id"],
                    "message": f"批次 {batch_id} 已入库，已幂等跳过。",
                }

            # 2. Persist chunk file safely under oppo/incoming/chunks/<batch_id>/
            chunks_dir = paths.oppo_incoming / "chunks" / batch_id
            chunks_dir.mkdir(parents=True, exist_ok=True)
            ext = ".csv.gz" if (chunk_bytes[:2] == b"\x1f\x8b" or filename.lower().endswith(".gz")) else ".csv"
            chunk_path = chunks_dir / f"chunk_{chunk_idx:04d}{ext}"

            existing_chunk = conn.execute(
                "SELECT sha256, file_path FROM oppo_sync_chunks WHERE batch_id = ? AND chunk_index = ?",
                (batch_id, chunk_idx),
            ).fetchone()
            chunk_dup = False
            if existing_chunk is not None and existing_chunk["sha256"] == chunk_sha and Path(existing_chunk["file_path"]).exists():
                chunk_dup = True
            else:
                chunk_path.write_bytes(chunk_bytes)
                try:
                    os.chmod(chunk_path, 0o640)
                except OSError:
                    pass

            with conn:
                conn.execute(
                    """
                    INSERT INTO oppo_sync_batches (batch_id, total_chunks, final_received, status, created_at)
                    VALUES (?, ?, ?, 'receiving', ?)
                    ON CONFLICT(batch_id) DO UPDATE SET
                        total_chunks = CASE WHEN excluded.total_chunks > 0 THEN excluded.total_chunks ELSE oppo_sync_batches.total_chunks END,
                        final_received = MAX(oppo_sync_batches.final_received, excluded.final_received)
                    """,
                    (batch_id, total_chunks if is_final else 0, is_final, now_utc),
                )
                conn.execute(
                    """
                    INSERT INTO oppo_sync_chunks (batch_id, chunk_index, total_chunks, is_final, sha256, size_bytes, file_path, received_at, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'received')
                    ON CONFLICT(batch_id, chunk_index) DO UPDATE SET
                        sha256=excluded.sha256, size_bytes=excluded.size_bytes, file_path=excluded.file_path,
                        is_final=MAX(oppo_sync_chunks.is_final, excluded.is_final), received_at=excluded.received_at
                    """,
                    (batch_id, chunk_idx, total_chunks, is_final, chunk_sha, len(chunk_bytes), str(chunk_path), now_utc),
                )

            # 3. Check if batch is complete (final received AND all indices 1..total_chunks present)
            b_state = conn.execute("SELECT * FROM oppo_sync_batches WHERE batch_id = ?", (batch_id,)).fetchone()
            have_rows = conn.execute(
                "SELECT chunk_index, file_path FROM oppo_sync_chunks WHERE batch_id = ? ORDER BY chunk_index ASC",
                (batch_id,),
            ).fetchall()
            have_indices = [int(r["chunk_index"]) for r in have_rows]
            expected_total = int(b_state["total_chunks"] or 0)
            is_complete = bool(b_state["final_received"]) and expected_total > 0 and have_indices == list(range(1, expected_total + 1))

            if not is_complete:
                return {
                    "status": "chunk_duplicate" if chunk_dup else "chunk_accepted",
                    "batch_id": batch_id,
                    "chunk": chunk_idx,
                    "received_chunks": len(have_indices),
                    "expected_total_chunks": expected_total,
                    "final_received": bool(b_state["final_received"]),
                }

            # 4. Assemble all chunks -> incremental archive ZIP -> reuse parse_oppo_export_into_db + reconcile_all!
            import_id = f"oppo_inc_{datetime.now(ZoneInfo(tz_name)).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
            with tempfile.TemporaryDirectory(prefix=f"{import_id}_", dir=str(paths.oppo_processing)) as td:
                td_p = Path(td)
                chunk_files = [Path(r["file_path"]) for r in have_rows]
                sec_summary, assembled_rows = _split_sectioned_chunks_to_dir(chunk_files, td_p, batch_id)

                # Package immutable incremental ZIP into /srv/health/oppo/archive/ (auto-backed up via rclone crypt)
                arch_name = f"{datetime.now(ZoneInfo(tz_name)).strftime('%Y%m%d_%H%M%S')}_inc_{batch_id}.zip"
                arch_zip = paths.oppo_archive / arch_name
                with zipfile.ZipFile(arch_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    for fp in sorted(td_p.rglob("*")):
                        if fp.is_file():
                            zf.write(fp, arcname=f"inc_{batch_id}/{fp.relative_to(td_p).as_posix()}")
                arch_sha = sha256_file(arch_zip)
                arch_size = arch_zip.stat().st_size

                mappings = load_oppo_mappings(paths)
                with conn:
                    conn.execute(
                        """
                        INSERT INTO oppo_imports (
                            import_id, source, original_filename, sha256, size_bytes,
                            imported_at, processing_status, archive_path
                        ) VALUES (?, 'oppo_auto_incremental', ?, ?, ?, ?, 'running', ?)
                        """,
                        (import_id, arch_name, arch_sha, arch_size, now_utc, str(arch_zip)),
                    )
                    parse_res = parse_oppo_export_into_db(
                        conn=conn,
                        extracted_dir=td_p,
                        import_id=import_id,
                        mappings=mappings,
                        tz_name=tz_name,
                    )
                    fusion_res = reconcile_all(conn, tz_name=tz_name, recompute_hc_aggregates=True)

                    # Atomically advance per-table sync watermarks in the SAME transaction
                    wm_updated = 0
                    for tname, (tcol, rcnt, _min_ts, max_ts, _hdrs) in sec_summary.items():
                        if max_ts is not None and max_ts > 0 and rcnt > 0:
                            # Only store 10-digit sec or 13-digit ms watermarks
                            if max_ts >= 1_000_000_000:
                                conn.execute(
                                    """
                                    INSERT INTO oppo_sync_watermarks (table_name, time_col, last_ts, updated_at, last_batch_id)
                                    VALUES (?, ?, ?, ?, ?)
                                    ON CONFLICT(table_name) DO UPDATE SET
                                        time_col = CASE WHEN excluded.time_col != '' THEN excluded.time_col ELSE oppo_sync_watermarks.time_col END,
                                        last_ts = MAX(oppo_sync_watermarks.last_ts, excluded.last_ts),
                                        updated_at = excluded.updated_at,
                                        last_batch_id = excluded.last_batch_id
                                    """,
                                    (tname, tcol, int(max_ts), now_utc, batch_id),
                                )
                                wm_updated += 1

                    proc_status = "success" if parse_res["failed_tables"] == 0 else "partial"
                    conn.execute(
                        """
                        UPDATE oppo_imports
                        SET export_time = ?, schema_version = ?, table_count = ?,
                            succeeded_tables = ?, failed_tables = ?, skipped_tables = ?,
                            row_count = ?, date_min = ?, date_max = ?,
                            processing_status = ?, table_report_json = ?
                        WHERE import_id = ?
                        """,
                        (
                            parse_res["export_time"], parse_res["schema_version"], parse_res["table_count"],
                            parse_res["succeeded_tables"], parse_res["failed_tables"], parse_res["skipped_tables"],
                            parse_res["row_count"], parse_res["date_min"], parse_res["date_max"],
                            proc_status, json.dumps(parse_res["table_reports"], ensure_ascii=False), import_id,
                        ),
                    )
                    conn.execute(
                        "UPDATE oppo_sync_batches SET status = 'ingested', import_id = ?, completed_at = ? WHERE batch_id = ?",
                        (import_id, now_utc, batch_id),
                    )
                    conn.execute(
                        "UPDATE oppo_sync_chunks SET status = 'ingested' WHERE batch_id = ?",
                        (batch_id,),
                    )

            # Cleanup staging chunk directory after commit
            shutil.rmtree(chunks_dir, ignore_errors=True)

            # Regenerate unified Google Drive views
            export_res = export_cloud_files(
                archive_db_path=archive_db,
                cloud_dir=paths.cloud,
                tz_name=tz_name,
                enum_verified=True,
                stale_warning_hours=int(cfg["monitoring"]["stale_warning_hours"]),
                last_sync_error="",
                is_simulation=is_simulation,
            )

            state_path = paths.state / "status.json"
            status = read_json(state_path, default={}) or {}
            status.update({
                "last_oppo_import_id": import_id,
                "last_oppo_filename": arch_name,
                "last_oppo_sha256": arch_sha,
                "last_oppo_imported_local": now_local_iso(tz_name),
                "last_oppo_status": proc_status,
                "last_oppo_mode": "auto_incremental",
                "last_oppo_batch_id": batch_id,
                "last_oppo_date_range": [parse_res["date_min"], parse_res["date_max"]],
                "last_oppo_tables_ok": parse_res["succeeded_tables"],
                "last_oppo_tables_failed": parse_res["failed_tables"],
                "last_oppo_rows": parse_res["row_count"],
                "canonical_workouts_total": fusion_res["canonical_total"],
                "date_range": export_res["date_range"],
                "pending_cloud_upload": True,
            })
            atomic_write_json(state_path, status)

            report = {
                "status": proc_status,
                "mode": "auto_incremental",
                "batch_id": batch_id,
                "import_id": import_id,
                "original_filename": arch_name,
                "sha256": arch_sha,
                "chunks_assembled": expected_total,
                "date_min": parse_res["date_min"],
                "date_max": parse_res["date_max"],
                "csv_table_count": parse_res["csv_table_count"],
                "table_count": parse_res["table_count"],
                "succeeded_tables": parse_res["succeeded_tables"],
                "failed_tables": parse_res["failed_tables"],
                "skipped_tables": parse_res["skipped_tables"],
                "row_count": parse_res["row_count"],
                "watermarks_updated": wm_updated,
                "fusion": fusion_res,
                "export": export_res,
            }
            atomic_write_json(paths.oppo_processed / f"{import_id}_report.json", report)

            if trigger_upload:
                try:
                    from cloud_sync import upload_cloud_dir
                    report["cloud_upload"] = upload_cloud_dir(base_dir=paths.base)
                except Exception as exc:
                    logger.error("Post-incremental Google Drive upload failed: %s", exc)
                    report["cloud_upload"] = {"status": "retry_pending", "error": str(exc)}

            logger.info(
                "OPPO incremental batch %s -> %s completed: chunks=%d, tables=%d, rows=%d, wm_updated=%d",
                batch_id, import_id, expected_total, parse_res["csv_table_count"], parse_res["row_count"], wm_updated,
            )
            return report
        finally:
            conn.close()
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fd.close()


def run_oppo_ingest(
    base_dir: Optional[Path] = None,
    trigger_upload: bool = True,
    is_simulation: bool = False,
) -> Dict[str, Any]:
    """Process all pending ZIP/CSV files in /srv/health/oppo/incoming/."""
    cfg, paths = load_config(base_dir)
    paths.ensure_runtime_dirs()
    logger = get_logger("health.oppo_ingest", paths)

    lock_path = paths.state / "ingest.lock"
    lock_fd = lock_path.open("w", encoding="utf-8")
    try:
        if fcntl is not None:
            try:
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                logger.info("Another ingest process holds ingest.lock; skipping OPPO pass.")
                return {"status": "locked", "processed": 0, "results": []}

        candidates = sorted(
            [
                p for p in paths.oppo_incoming.iterdir()
                if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in (".zip", ".csv")
            ],
            key=lambda p: p.stat().st_mtime,
        )
        if not candidates:
            return {"status": "idle", "processed": 0, "results": []}

        results: List[Dict[str, Any]] = []
        errors: List[str] = []
        for p in candidates:
            res = _process_single_file(
                incoming_path=p,
                base_dir=paths.base,
                cfg=cfg,
                paths=paths,
                logger=logger,
                trigger_upload=trigger_upload,
                is_simulation=is_simulation,
            )
            results.append(res)
            if res.get("status") == "failed":
                errors.append(f"{p.name}: {res.get('error_message')}")

        return {
            "status": "ok" if not errors else "partial_or_error",
            "processed": len(results),
            "results": results,
            "errors": errors,
        }
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fd.close()


def import_specific_file(
    file_path: Path,
    base_dir: Optional[Path] = None,
    trigger_upload: bool = True,
    is_simulation: bool = False,
) -> Dict[str, Any]:
    """Stage a validated file into oppo/incoming/ and process it under the ingest lock."""
    cfg, paths = load_config(base_dir)
    paths.ensure_runtime_dirs()
    logger = get_logger("health.oppo_ingest", paths)

    lock_path = paths.state / "ingest.lock"
    lock_fd = lock_path.open("w", encoding="utf-8")
    try:
        if fcntl is not None:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX)
        staged = paths.oppo_incoming / file_path.name
        if file_path.resolve() != staged.resolve():
            shutil.copy2(file_path, staged)
        return _process_single_file(
            incoming_path=staged,
            base_dir=paths.base,
            cfg=cfg,
            paths=paths,
            logger=logger,
            trigger_upload=trigger_upload,
            is_simulation=is_simulation,
        )
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fd.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="OPPO Health Export ZIP/CSV importer")
    ap.add_argument("--file", type=Path, help="Import a specific ZIP/CSV file immediately")
    ap.add_argument("--base-dir", type=Path, default=None)
    ap.add_argument("--no-upload", action="store_true")
    args = ap.parse_args()

    if args.file:
        res = import_specific_file(args.file, base_dir=args.base_dir, trigger_upload=not args.no_upload)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("status") in ("success", "partial", "duplicate") else 1

    res = run_oppo_ingest(base_dir=args.base_dir, trigger_upload=not args.no_upload)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if not res.get("errors") else 1


if __name__ == "__main__":
    sys.exit(main())
