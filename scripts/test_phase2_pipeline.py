"""Isolated tests using synthetic data."""
from __future__ import annotations

import csv
import json
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

from archive_db import open_archive_db
from config import HealthPaths, atomic_write_json
from oppo_parser import ZipSecurityError, validate_and_extract_oppo_zip

TZ = ZoneInfo("Asia/Shanghai")


def test_zip_security() -> None:
    with tempfile.TemporaryDirectory() as td:
        p = Path(td)
        # 1. Path traversal
        bad1 = p / "traversal.zip"
        with zipfile.ZipFile(bad1, "w") as zf:
            zf.writestr("../evil.csv", "a,b\n1,2\n")
        try:
            validate_and_extract_oppo_zip(bad1, p / "out1")
            raise AssertionError("Expected ZipSecurityError for traversal")
        except ZipSecurityError:
            pass

        # 2. Disallowed executable file
        bad2 = p / "exec.zip"
        with zipfile.ZipFile(bad2, "w") as zf:
            zf.writestr("run.sh", "#!/bin/sh\necho hi\n")
        try:
            validate_and_extract_oppo_zip(bad2, p / "out2")
            raise AssertionError("Expected ZipSecurityError for .sh")
        except ZipSecurityError:
            pass

        # 3. Non-zip file
        bad3 = p / "fake.zip"
        bad3.write_text("not a zip", encoding="utf-8")
        try:
            validate_and_extract_oppo_zip(bad3, p / "out3")
            raise AssertionError("Expected ZipSecurityError for non-zip")
        except ZipSecurityError:
            pass
    print("[PASS] test_zip_security")


def test_latest_sleep_fallback_and_unmapped_strength() -> None:
    """Verify dual-source latest sleep priority/no-fake-timestamp and unmapped strength action alerting."""
    from exporter import export_cloud_files
    from oppo_schema import ensure_oppo_fusion_schema

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        paths = HealthPaths(base)
        paths.ensure_runtime_dirs()
        paths.config.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SCRIPTS_DIR.parent / "config" / "oppo_mappings.json", paths.config / "oppo_mappings.json")
        db_path = paths.database / "health_archive.sqlite"

        conn = open_archive_db(db_path)
        try:
            ensure_oppo_fusion_schema(conn)
            with conn:
                conn.execute(
                    "INSERT INTO import_runs (imported_at_utc, source_filename, zip_sha256, db_sha256, zip_size_bytes, schema_fingerprint, snapshot_total_records, record_counts_json, status) "
                    "VALUES ('2024-12-24T04:00:00Z', 'seed.ndjson.gz', 's', 's', 10, 'hb.v1', 1, '{}', 'success')"
                )
                # Case A: HC only covers 2024-12-22 (445 min), OPPO covers 2024-12-24 (465 min) WITHOUT in/out timestamps
                hc_st = int(datetime(2024, 12, 22, 0, 30, 0, tzinfo=TZ).timestamp() * 1000)
                hc_et = int(datetime(2024, 12, 22, 8, 5, 0, tzinfo=TZ).timestamp() * 1000)
                conn.execute(
                    "INSERT INTO sleep_sessions (record_uid, source_package, start_time_ms, end_time_ms, total_span_min, asleep_min, deep_min, light_min, rem_min, awake_min, first_seen_run_id, last_seen_run_id) "
                    "VALUES ('hc:sleep:1222', 'com.heytap.health', ?, ?, 455.0, 445.0, 90.0, 240.0, 115.0, 10.0, 1, 1)",
                    (hc_st, hc_et),
                )
                conn.execute(
                    "INSERT INTO oppo_sleep_daily (date, version, is_current, row_hash, sleep_in_ms, sleep_out_ms, total_sleep_min, deep_min, light_min, rem_min, awake_min, basal_hrv_ms, avg_sleep_spo2, basal_breath_rpm, ahi, import_id, updated_at) "
                    "VALUES ('2024-12-24', 1, 1, 'h1', NULL, NULL, 465.0, 106.0, 231.0, 128.0, 4.0, 53.0, 97.0, 12.5, 4.35, 'imp1', '2024-12-24T04:00:00Z')"
                )
                # Add an unmapped strength action_id=999 across 2 workouts (3 sets)
                wk1 = int(datetime(2024, 12, 23, 20, 0, 0, tzinfo=TZ).timestamp() * 1000)
                wk2 = int(datetime(2024, 12, 24, 19, 0, 0, tzinfo=TZ).timestamp() * 1000)
                for uid, wst, sidx in [("u1", wk1, 1), ("u2", wk2, 1), ("u3", wk2, 2)]:
                    conn.execute(
                        "INSERT INTO oppo_strength_sets (set_uid, version, is_current, row_hash, first_import_id, last_import_id, source_workout_id, workout_start_ms, action_index, action_id, action_name, set_index, repetitions, updated_at) "
                        "VALUES (?, 1, 1, 'rh', 'imp1', 'imp1', 'sw', ?, 1, 999, '未知动作(action_id=999)', ?, 10, '2024-12-24T04:00:00Z')",
                        (uid, wst, sidx),
                    )
        finally:
            conn.close()

        export_cloud_files(db_path, paths.cloud, tz_name="Asia/Shanghai")
        latest_a = (paths.cloud / "latest.md").read_text(encoding="utf-8")
        cov_a = (paths.cloud / "data_coverage.md").read_text(encoding="utf-8")
        assert "起床日期：`2024-12-24`（精确入睡/起床时间戳未提供）| 数据来源：`OPPO`" in latest_a, latest_a
        assert "实际睡眠：`465 min`（深睡 `106m` / 浅睡 `231m` / REM `128m` / 清醒 `4m`）" in latest_a, latest_a
        assert "## 待补充动作映射" in latest_a and "| `999` | `2024-12-24` | 2 | 3 |" in latest_a, latest_a
        assert "## 4. 待补充动作映射" in cov_a and "| `999` | `2024-12-24` | 2 | 3 |" in cov_a, cov_a

        # Case B: HC ALSO covers 2024-12-24 -> HC must win same-date priority!
        conn = open_archive_db(db_path)
        with conn:
            hc_st2 = int(datetime(2024, 12, 24, 0, 20, 0, tzinfo=TZ).timestamp() * 1000)
            hc_et2 = int(datetime(2024, 12, 24, 8, 15, 0, tzinfo=TZ).timestamp() * 1000)
            conn.execute(
                "INSERT INTO sleep_sessions (record_uid, source_package, start_time_ms, end_time_ms, total_span_min, asleep_min, deep_min, light_min, rem_min, awake_min, first_seen_run_id, last_seen_run_id) "
                "VALUES ('hc:sleep:1224', 'com.heytap.health', ?, ?, 475.0, 470.0, 110.0, 230.0, 130.0, 5.0, 1, 1)",
                (hc_st2, hc_et2),
            )
        conn.close()

        export_cloud_files(db_path, paths.cloud, tz_name="Asia/Shanghai")
        latest_b = (paths.cloud / "latest.md").read_text(encoding="utf-8")
        assert "起床日期：`2024-12-24`" in latest_b and "数据来源：`Health Connect`" in latest_b, latest_b
        assert "实际睡眠：`470 min`" in latest_b, latest_b
        print("[PASS] test_latest_sleep_fallback_and_unmapped_strength")


def test_oppo_only_workout_links_hc_1s_hr() -> None:
    """Verify oppo_only workouts link dense 1s heart_rate_samples and preserve OPPO summary when sparse."""
    from exporter import export_cloud_files
    from oppo_fusion import reconcile_all
    from oppo_schema import ensure_oppo_fusion_schema

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        paths = HealthPaths(base)
        paths.ensure_runtime_dirs()
        paths.config.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SCRIPTS_DIR.parent / "config" / "oppo_mappings.json", paths.config / "oppo_mappings.json")
        db_path = paths.database / "health_archive.sqlite"

        st_dense = int(datetime(2024, 12, 27, 18, 0, 0, tzinfo=TZ).timestamp() * 1000)
        et_dense = st_dense + 59_000
        st_sparse = int(datetime(2024, 12, 27, 21, 0, 0, tzinfo=TZ).timestamp() * 1000)
        et_sparse = st_sparse + 120_000

        conn = open_archive_db(db_path)
        try:
            ensure_oppo_fusion_schema(conn)
            with conn:
                conn.execute(
                    "INSERT INTO import_runs (imported_at_utc, source_filename, zip_sha256, db_sha256, zip_size_bytes, schema_fingerprint, snapshot_total_records, record_counts_json, status) "
                    "VALUES ('2024-12-27T15:00:00Z', 'seed.ndjson.gz', 's2', 's2', 10, 'hb.v1', 1, '{}', 'success')"
                )
                # Workout 1: oppo_only with 60 dense 1s HR samples
                conn.execute(
                    "INSERT INTO oppo_workouts (oppo_workout_uid, version, is_current, row_hash, first_import_id, last_import_id, start_time_ms, end_time_ms, zone_offset_s, total_duration_s, sport_mode, sport_name_raw, canonical_sport_name, category, avg_hr_bpm, max_hr_bpm, min_hr_bpm, updated_at) "
                    "VALUES ('oppo:wk:dense', 1, 1, 'hd', 'imp1', 'imp1', ?, ?, 28800, 60.0, 231, '模板力量训练', '力量训练', 'strength', 110.0, 130, 90, '2024-12-27T15:00:00Z')",
                    (st_dense, et_dense),
                )
                for sec in range(60):
                    bpm = 100 + sec  # min=100, max=159, avg=129.5
                    conn.execute(
                        "INSERT INTO heart_rate_samples (sample_uid, parent_record_uid, source_package, epoch_ms, zone_offset_s, bpm, first_seen_run_id, last_seen_run_id) "
                        "VALUES (?, 'hc:hr:dense', 'com.heytap.health', ?, 28800, ?, 1, 1)",
                        (f"hr_dense_{sec}", st_dense + sec * 1000, bpm),
                    )

                # Workout 2: oppo_only with only 3 sparse 60s HR samples
                conn.execute(
                    "INSERT INTO oppo_workouts (oppo_workout_uid, version, is_current, row_hash, first_import_id, last_import_id, start_time_ms, end_time_ms, zone_offset_s, total_duration_s, sport_mode, sport_name_raw, canonical_sport_name, category, avg_hr_bpm, max_hr_bpm, min_hr_bpm, updated_at) "
                    "VALUES ('oppo:wk:sparse', 1, 1, 'hs', 'imp1', 'imp1', ?, ?, 28800, 120.0, 231, '模板力量训练', '力量训练', 'strength', 105.0, 128, 84, '2024-12-27T15:00:00Z')",
                    (st_sparse, et_sparse),
                )
                for idx, (offset_s, bpm) in enumerate([(0, 88), (60, 92), (120, 96)]):
                    conn.execute(
                        "INSERT INTO heart_rate_samples (sample_uid, parent_record_uid, source_package, epoch_ms, zone_offset_s, bpm, first_seen_run_id, last_seen_run_id) "
                        "VALUES (?, 'hc:hr:sparse', 'com.heytap.health', ?, 28800, ?, 1, 1)",
                        (f"hr_sparse_{idx}", st_sparse + offset_s * 1000, bpm),
                    )

                reconcile_all(conn, tz_name="Asia/Shanghai", recompute_hc_aggregates=False)

            cw_dense = conn.execute("SELECT * FROM canonical_workouts WHERE oppo_workout_uid='oppo:wk:dense'").fetchone()
            assert cw_dense is not None and cw_dense["match_status"] == "oppo_only"
            assert cw_dense["hr_sample_count"] == 60, cw_dense["hr_sample_count"]
            assert cw_dense["hr_source"] == "health_connect_1s", cw_dense["hr_source"]
            assert cw_dense["avg_hr_bpm"] == 129.5 and cw_dense["min_hr_bpm"] == 100 and cw_dense["max_hr_bpm"] == 159

            cw_sparse = conn.execute("SELECT * FROM canonical_workouts WHERE oppo_workout_uid='oppo:wk:sparse'").fetchone()
            assert cw_sparse is not None and cw_sparse["match_status"] == "oppo_only"
            assert cw_sparse["hr_sample_count"] == 3, cw_sparse["hr_sample_count"]
            assert cw_sparse["hr_source"] == "oppo_summary_with_hc_sparse", cw_sparse["hr_source"]
            assert cw_sparse["avg_hr_bpm"] == 105.0 and cw_sparse["max_hr_bpm"] == 128 and cw_sparse["min_hr_bpm"] == 84
        finally:
            conn.close()

        export_cloud_files(db_path, paths.cloud, tz_name="Asia/Shanghai")
        md_dense = (paths.cloud / "workouts" / "2024" / "12" / "2024-12-27_180000_力量训练.md").read_text(encoding="utf-8")
        csv_dense = paths.cloud / "workouts" / "2024" / "12" / "2024-12-27_180000_力量训练.csv"
        assert "原始心率采样点数：`60`" in md_dense, md_dense
        assert "health_connect_1s" in md_dense, md_dense
        assert csv_dense.is_file(), "Expected dense 1s HR CSV exported for oppo_only workout"
        print("[PASS] test_oppo_only_workout_links_hc_1s_hr")


if __name__ == "__main__":
    test_zip_security()
    test_latest_sleep_fallback_and_unmapped_strength()
    test_oppo_only_workout_links_hc_1s_hr()
    print("ALL_PHASE2_TESTS_PASSED")
