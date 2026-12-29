#!/usr/bin/env python3
"""Isolated automated tests for Phase 3A incremental cursor & chunked upload API."""

from __future__ import annotations

import gzip
import http.client
import json
import logging
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

from archive_db import open_archive_db
from config import HealthPaths, atomic_write_json
from oppo_importer import get_sync_watermarks, receive_incremental_chunk
from oppo_schema import ensure_oppo_fusion_schema


def _multipart_body(meta: dict, filename: str, file_bytes: bytes) -> tuple[bytes, str]:
    boundary = "----TestPhase3ABoundary"
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"meta\"\r\n\r\n{json.dumps(meta)}\r\n".encode("utf-8"),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\nContent-Type: application/gzip\r\n\r\n".encode("utf-8"),
        file_bytes,
        f"\r\n--{boundary}--\r\n".encode("utf-8"),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def test_out_of_order_gzip_chunks_and_idempotency() -> None:
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        paths = HealthPaths(base)
        paths.ensure_runtime_dirs()
        paths.config.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SCRIPTS_DIR.parent / "config" / "oppo_mappings.json", paths.config / "oppo_mappings.json")
        shutil.copy2(SCRIPTS_DIR.parent / "config" / "enum_mappings.json", paths.config / "enum_mappings.json")
        atomic_write_json(paths.config / "health.json", {"base_dir": str(base), "timezone": "Asia/Shanghai"})

        db_path = paths.database / "health_archive.sqlite"
        conn = open_archive_db(db_path)
        ensure_oppo_fusion_schema(conn)
        conn.close()

        assert get_sync_watermarks(base) == {}

        # Chunk 1: DBExerciseLoad + first half of DBStrengthTrainingAction (49=俯卧撑)
        chunk1_csv = (
            "===TABLE:DBExerciseLoad|TIMECOL:modified_timestamp===\n"
            "ssoid,date,total_exercise_load,acute_fatigue_load,chronic_training_load,reasonable_range_low,reasonable_range_high,sync_status,modified_timestamp\n"
            "999,20261224,12500,9800,10400,8320,13520,0,0\n"
            "===TABLE:DBStrengthTrainingAction|TIMECOL:modified_timestamp===\n"
            "ssoid,device_unique_id,workout_start_time,workout_type,action_index,action_id,set_index,value_unit_type,value,weight_type,weight_value,duration,rest_duration,modified_timestamp\n"
            "999,AA:BB,1798090000000,231,1,49,1,1,15,3,0,0,90,1798091000000\n"
        ).encode("utf-8")
        # Chunk 2 (FINAL): second set of same strength workout + DBBreathRate
        chunk2_csv = (
            "===TABLE:DBStrengthTrainingAction|TIMECOL:modified_timestamp===\n"
            "ssoid,device_unique_id,workout_start_time,workout_type,action_index,action_id,set_index,value_unit_type,value,weight_type,weight_value,duration,rest_duration,modified_timestamp\n"
            "999,AA:BB,1798090000000,231,1,49,2,1,15,3,0,0,120,1798091005000\n"
            "===TABLE:DBBreathRate|TIMECOL:data_created_timestamp===\n"
            "ssoid,device_type,device_unique_id,data_created_timestamp,value,config,display,sync_status,modified_timestamp,updated\n"
            "999,,AA:BB,1798092000000,135,1,1,1,0,0\n"
        ).encode("utf-8")

        c1_gz = gzip.compress(chunk1_csv)
        c2_gz = gzip.compress(chunk2_csv)

        # Send chunk 2 (final=1, total_chunks=2) FIRST (out-of-order!)
        r_oof = receive_incremental_chunk(
            {"batch_id": "batch_oof_1", "chunk": 2, "final": 1, "total_chunks": 2},
            c2_gz,
            filename="part2.csv.gz",
            base_dir=base,
            trigger_upload=False,
            is_simulation=True,
        )
        assert r_oof["status"] == "chunk_accepted", r_oof
        assert r_oof["received_chunks"] == 1 and r_oof["final_received"] is True

        # Retry chunk 2 (duplicate chunk before batch complete)
        r_cdup = receive_incremental_chunk(
            {"batch_id": "batch_oof_1", "chunk": 2, "final": 1, "total_chunks": 2},
            c2_gz,
            filename="part2.csv.gz",
            base_dir=base,
            trigger_upload=False,
            is_simulation=True,
        )
        assert r_cdup["status"] == "chunk_duplicate", r_cdup

        # Now send chunk 1 -> triggers complete assembly + ingest + watermark update!
        r_done = receive_incremental_chunk(
            {"batch_id": "batch_oof_1", "chunk": 1, "final": 0, "total_chunks": 2},
            c1_gz,
            filename="part1.csv.gz",
            base_dir=base,
            trigger_upload=False,
            is_simulation=True,
        )
        assert r_done["status"] == "success", r_done
        assert r_done["chunks_assembled"] == 2
        assert r_done["watermarks_updated"] == 2  # DBStrengthTrainingAction & DBBreathRate

        wm = get_sync_watermarks(base)
        assert wm["DBStrengthTrainingAction"] == 1798091005000, wm
        assert wm["DBBreathRate"] == 1798092000000, wm

        # Verify SQLite rows & archived incremental ZIP
        conn = sqlite3.connect(str(db_path))
        assert conn.execute("SELECT COUNT(*) FROM oppo_strength_sets WHERE is_current=1").fetchone()[0] == 2
        assert conn.execute("SELECT total_exercise_load FROM oppo_daily_training_load WHERE date='2026-12-24' AND is_current=1").fetchone()[0] == 125.0
        assert conn.execute("SELECT normalized_value FROM oppo_vitals_samples WHERE metric_type='respiratory_rate_rpm'").fetchone()[0] == 13.5
        conn.close()
        assert any(paths.oppo_archive.glob("*_inc_batch_oof_1.zip"))

        # Repeat whole batch -> idempotent duplicate!
        r_dup = receive_incremental_chunk(
            {"batch_id": "batch_oof_1", "chunk": 1, "final": 1, "total_chunks": 1},
            c1_gz,
            filename="part1.csv.gz",
            base_dir=base,
            trigger_upload=False,
            is_simulation=True,
        )
        assert r_dup["status"] == "duplicate", r_dup

        for lg in list(logging.Logger.manager.loggerDict.values()):
            if isinstance(lg, logging.Logger):
                for h in list(lg.handlers):
                    h.close()
                    lg.removeHandler(h)
    print("[PASS] test_out_of_order_gzip_chunks_and_idempotency")


def test_gateway_auth_and_cursor_http() -> None:
    try:
        import oppo_gateway
    except ModuleNotFoundError as exc:
        if sys.platform != "win32" or exc.name not in ("bcrypt", "fcntl"):
            raise
        print(f"[SKIP] test_gateway_auth_and_cursor_http locally ({exc}, requires Linux with bcrypt)")
        return

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        paths = HealthPaths(base)
        paths.ensure_runtime_dirs()
        paths.config.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SCRIPTS_DIR.parent / "config" / "oppo_mappings.json", paths.config / "oppo_mappings.json")
        atomic_write_json(paths.config / "health.json", {"base_dir": str(base), "timezone": "Asia/Shanghai"})
        tok = secrets.token_hex(32)
        (paths.config / "oppo_sync.token").write_text(tok + "\n", encoding="utf-8")

        oppo_gateway.UnifiedGatewayHandler.auth = oppo_gateway.HtpasswdAuth(
            paths.config / "webdav.htpasswd",
            bearer_token_path=paths.config / "oppo_sync.token",
        )
        oppo_gateway.UnifiedGatewayHandler.base_dir = base
        oppo_gateway.UnifiedGatewayHandler.max_upload_bytes = 50 * 1024 * 1024
        oppo_gateway.UnifiedGatewayHandler.logger = logging.getLogger("test.gw")

        srv = oppo_gateway.ThreadingGatewayServer(("127.0.0.1", 0), oppo_gateway.UnifiedGatewayHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # 1. No token -> 401
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/oppo/api/cursor", timeout=5)
                raise AssertionError("Expected 401")
            except urllib.error.HTTPError as e:
                assert e.code == 401

            # 2. Bad token -> 401
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{port}/oppo/api/cursor", headers={"Authorization": "Bearer wrong"})
                urllib.request.urlopen(req, timeout=5)
                raise AssertionError("Expected 401")
            except urllib.error.HTTPError as e:
                assert e.code == 401

            # 3. Valid Bearer token -> 200 JSON {}
            req = urllib.request.Request(f"http://127.0.0.1:{port}/oppo/api/cursor", headers={"Authorization": f"Bearer {tok}"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                assert json.loads(resp.read().decode()) == {}

            # 4. Upload gzip chunk via Bearer token -> 200 success & cursor advances
            c_gz = gzip.compress(
                b"===TABLE:DBBreathRate|TIMECOL:data_created_timestamp===\n"
                b"ssoid,device_type,device_unique_id,data_created_timestamp,value,config,display,sync_status,modified_timestamp,updated\n"
                b"999,,AA,1798095000000,140,1,1,1,0,0\n"
            )
            body, ctype = _multipart_body({"batch_id": "gw_b1", "chunk": 1, "final": 1, "total_chunks": 1}, "p1.csv.gz", c_gz)
            req_up = urllib.request.Request(
                f"http://127.0.0.1:{port}/oppo/api/upload?no_upload=1",
                data=body,
                method="POST",
                headers={"Authorization": f"Bearer {tok}", "Content-Type": ctype, "Content-Length": str(len(body))},
            )
            with urllib.request.urlopen(req_up, timeout=15) as resp:
                assert resp.status == 200
                res = json.loads(resp.read().decode())
                assert res["status"] == "success", res

            req2 = urllib.request.Request(f"http://127.0.0.1:{port}/oppo/api/cursor", headers={"Authorization": f"Bearer {tok}"})
            with urllib.request.urlopen(req2, timeout=5) as resp:
                wm = json.loads(resp.read().decode())
                assert wm["DBBreathRate"] == 1798095000000, wm
        finally:
            srv.shutdown()
            srv.server_close()
            for lg in list(logging.Logger.manager.loggerDict.values()):
                if isinstance(lg, logging.Logger):
                    for h in list(lg.handlers):
                        h.close()
                        lg.removeHandler(h)
    print("[PASS] test_gateway_auth_and_cursor_http")


if __name__ == "__main__":
    test_out_of_order_gzip_chunks_and_idempotency()
    test_gateway_auth_and_cursor_http()
    print("Phase 3A checks complete")
