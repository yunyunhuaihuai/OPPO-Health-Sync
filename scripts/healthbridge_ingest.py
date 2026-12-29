#!/usr/bin/env python3
"""Ingest HealthBridge NDJSON.GZ batches from /srv/health/incoming/batches/,
verify SHA-256, merge into health_archive.sqlite, write signed receipts,
export ChatGPT-friendly CSV/Markdown, and trigger Google Drive sync.
"""

from __future__ import annotations

import argparse
import fcntl
import gzip
import hashlib
import hmac
import json
import os
import secrets
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from archive_db import (
    _recompute_sleep_aggregates,
    _recompute_workout_aggregates,
    open_archive_db,
)
from config import (
    atomic_write_json,
    atomic_write_text,
    get_logger,
    load_config,
    load_enum_mappings,
    ms_to_iso_tz,
    now_local_iso,
    now_utc_iso,
    read_json,
)
from exporter import export_cloud_files
from oppo_fusion import reconcile_all
from oppo_schema import ensure_oppo_fusion_schema
import strength

EXTRA_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS batch_imports (
    batch_id TEXT PRIMARY KEY,
    imported_at_utc TEXT NOT NULL,
    filename TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sync_kind TEXT NOT NULL,
    record_count INTEGER NOT NULL,
    sample_count INTEGER NOT NULL,
    app_version TEXT NOT NULL DEFAULT '',
    install_id TEXT NOT NULL DEFAULT '',
    run_id INTEGER,
    status TEXT NOT NULL,
    warning_notes TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_batch_imports_sha ON batch_imports(sha256);

CREATE TABLE IF NOT EXISTS raw_extra_records (
    record_uid TEXT PRIMARY KEY,
    data_type TEXT NOT NULL,
    source_package TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL,
    last_modified_ms INTEGER,
    first_seen_run_id INTEGER NOT NULL,
    last_seen_run_id INTEGER NOT NULL,
    source_deleted_flag INTEGER NOT NULL DEFAULT 0
);
"""

# SDK exercise type code -> Chinese label (explicit SDK enum mapping, never inventing subtypes!)
SDK_EXERCISE_CN = {
    "OTHER_WORKOUT": "其他运动",
    "BADMINTON": "羽毛球",
    "BASEBALL": "棒球",
    "BASKETBALL": "篮球",
    "BIKING": "骑行",
    "BIKING_STATIONARY": "室内骑行",
    "BOOT_CAMP": "训练营体能",
    "BOXING": "拳击",
    "CALISTHENICS": "徒手健身",
    "CRICKET": "板球",
    "DANCING": "舞蹈",
    "ELLIPTICAL": "椭圆机",
    "EXERCISE_CLASS": "有氧操",
    "FENCING": "击剑",
    "FOOTBALL_AMERICAN": "美式橄榄球",
    "FOOTBALL_AUSTRALIAN": "澳式橄榄球",
    "FRISBEE_DISC": "飞盘",
    "GOLF": "高尔夫",
    "GUIDED_BREATHING": "呼吸训练",
    "GYMNASTICS": "体操",
    "HANDBALL": "手球",
    "HIGH_INTENSITY_INTERVAL_TRAINING": "HIIT高强度间歇",
    "HIKING": "徒步",
    "ICE_HOCKEY": "冰球",
    "ICE_SKATING": "滑冰",
    "MARTIAL_ARTS": "武术",
    "PADDLING": "划桨运动",
    "PARAGLIDING": "滑翔伞",
    "PILATES": "普拉提",
    "RACQUETBALL": "壁球",
    "ROCK_CLIMBING": "攀岩",
    "ROLLER_HOCKEY": "轮滑球",
    "ROWING": "划船",
    "ROWING_MACHINE": "划船机",
    "RUGBY": "橄榄球",
    "RUNNING": "跑步",
    "RUNNING_TREADMILL": "跑步机",
    "SAILING": "帆船",
    "SCUBA_DIVING": "水肺潜水",
    "SKATING": "滑冰",
    "SKIING": "滑雪",
    "SNOWBOARDING": "单板滑雪",
    "SNOWSHOEING": "雪鞋健行",
    "SOCCER": "足球",
    "SOFTBALL": "垒球",
    "SQUASH": "壁球",
    "STAIR_CLIMBING": "爬楼",
    "STAIR_CLIMBING_MACHINE": "爬楼机",
    "STRENGTH_TRAINING": "力量训练",
    "STRETCHING": "拉伸",
    "SURFING": "冲浪",
    "SWIMMING_OPEN_WATER": "公开水域游泳",
    "SWIMMING_POOL": "泳池游泳",
    "TABLE_TENNIS": "乒乓球",
    "TENNIS": "网球",
    "VOLLEYBALL": "排球",
    "WALKING": "步行",
    "WATER_POLO": "水球",
    "WEIGHTLIFTING": "举重",
    "WHEELCHAIR": "轮椅运动",
    "YOGA": "瑜伽",
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _hash_uid(*parts: Any) -> str:
    raw = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _get_or_create_hmac_key(config_dir: Path) -> bytes:
    key_path = config_dir / "receipt.hmac.key"
    if key_path.exists():
        return key_path.read_text(encoding="utf-8").strip().encode("utf-8")
    key_hex = secrets.token_hex(32)
    old_umask = os.umask(0o077)
    try:
        key_path.write_text(key_hex + "\n", encoding="utf-8")
    finally:
        os.umask(old_umask)
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    return key_hex.encode("utf-8")


def _sign_receipt(key: bytes, batch_id: str, status: str, sha256_hex: str) -> str:
    msg = f"{batch_id}|{status}|{sha256_hex}".encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def _render_probe_markdown(probe: Dict[str, Any], tz_name: str = "Asia/Shanghai") -> str:
    lines: List[str] = []
    lines.append("# Health Connect SDK 数据源完整性检查报告 (data_coverage.md)")
    lines.append("")
    lines.append(f"- 探测时间（UTC）：`{probe.get('probed_at_utc', '')}`")
    lines.append(f"- 报告生成时间（{tz_name}）：`{now_local_iso(tz_name)}`")
    lines.append(f"- Health Connect SDK 状态：`{probe.get('sdk_status_label', '')}` (code={probe.get('sdk_status')})")
    lines.append(
        f"- 后台读取权限 (`READ_HEALTH_DATA_IN_BACKGROUND`)：featureStatus=`{probe.get('bg_read_feature_status')}`, 已授权=`{probe.get('bg_read_granted')}`"
    )
    lines.append(
        f"- 历史读取权限 (`READ_HEALTH_DATA_HISTORY`)：featureStatus=`{probe.get('history_read_feature_status')}`, 已授权=`{probe.get('history_read_granted')}`"
    )
    lines.append(f"- 增量 Changes API：`{'可用' if probe.get('changes_api_available') else '不可用'}`")
    lines.append(f"- 已授权权限总数：`{probe.get('granted_permission_count', 0)}` | 探测时间窗：最近 `{probe.get('probe_window_days', 7)}` 天")
    lines.append("- 隐私策略：APK 与服务器均**不申请、不读取、不上传** GPS 轨迹与经纬度位置信息。")
    lines.append("")

    hr = probe.get("hr_density") or {}
    lines.append("## 1. 心率采样密度与运动/非运动对比")
    lines.append(f"- 探测窗口心率采样总点数：`{hr.get('total_samples', 0)}`")
    lines.append(
        f"- 全部间隔分布（≤1h）：中位数 `{hr.get('median_interval_s', '-')}` s | "
        f"P90 `{hr.get('p90_interval_s', '-')}` s | 最大 `{hr.get('max_interval_le_1h_s', '-')}` s"
    )
    lines.append(
        f"- 运动期间心率：`{hr.get('workout_samples', 0)}` 点（中位间隔 `{hr.get('workout_median_interval_s', '-')}` s）"
    )
    lines.append(
        f"- 非运动期间心率：`{hr.get('non_workout_samples', 0)}` 点（中位间隔 `{hr.get('non_workout_median_interval_s', '-')}` s）"
    )
    lines.append("")

    lines.append("## 2. 结构化子数据可用性")
    lines.append(f"- 睡眠分期 (`SleepSessionRecord.stages`)：`{'有' if probe.get('sleep_stages_present') else '无（源数据未写入或窗口内无睡眠）'}`")
    lines.append(f"- 运动分段 (`ExerciseSessionRecord.segments`)：`{'有' if probe.get('workout_segments_present') else '无'}`")
    lines.append(f"- 游泳/运动圈次 (`ExerciseSessionRecord.laps`)：`{'有' if probe.get('swim_laps_present') else '无'}`")
    lines.append(f"- 力量训练次数 (`segment.repetitions`)：`{'有' if probe.get('strength_reps_present') else '无'}`")
    lines.append("")

    lines.append("## 3. 各数据类型探测明细")
    lines.append("| 数据类型 | 英文键 | 权限 | 记录数 | 独立采样点数 | 来源应用 | 最早时间(UTC) | 最新时间(UTC) | 备注 |")
    lines.append("|---|---|---|---:|---:|---|---|---|---|")
    for t in probe.get("types") or []:
        pkgs = ", ".join(f"`{p}`" for p in (t.get("source_packages") or [])) or "-"
        lines.append(
            f"| {t.get('display_name', '')} | `{t.get('data_type', '')}` | "
            f"{'已授权' if t.get('permission_granted') else '未授权'} | "
            f"{t.get('record_count', 0)} | {t.get('sample_count', 0)} | {pkgs} | "
            f"{t.get('earliest_utc') or '-'} | {t.get('latest_utc') or '-'} | {t.get('details') or '-'} |"
        )
    lines.append("")
    return "\n".join(lines)


def _ingest_single_batch(
    gz_path: Path,
    meta: Dict[str, Any],
    archive_db_path: Path,
    processed_dir: Path,
    cloud_dir: Path,
    tz_name: str,
) -> Dict[str, Any]:
    arc = open_archive_db(archive_db_path)
    arc.executescript(EXTRA_SCHEMA_SQL)
    arc.executescript(strength.SCHEMA)
    ensure_oppo_fusion_schema(arc)

    batch_id = str(meta["batch_id"])
    filename = str(meta["filename"])
    file_sha = str(meta["sha256"])
    size_bytes = int(meta["size_bytes"])
    sync_kind = str(meta.get("sync_kind") or "incremental")
    app_version = str(meta.get("app_version") or "")
    install_id = str(meta.get("install_id") or "")

    try:
        # Idempotency check by batch_id or sha256
        existing = arc.execute(
            "SELECT batch_id, status, run_id, record_count FROM batch_imports WHERE batch_id = ? OR sha256 = ?",
            (batch_id, file_sha),
        ).fetchone()
        if existing is not None and existing["status"] == "ingested":
            return {
                "status": "duplicate",
                "run_id": existing["run_id"],
                "records_ingested": 0,
                "samples_ingested": 0,
                "probe_updated": False,
            }

        affected_workouts: set[str] = set()
        affected_sleeps: set[str] = set()
        counts: Dict[str, int] = {}
        min_ms: Optional[int] = None
        max_ms: Optional[int] = None
        records_ingested = 0
        samples_ingested = 0
        probe_obj: Optional[Dict[str, Any]] = None
        header_obj: Optional[Dict[str, Any]] = None

        def _track_ts(v: Optional[int]) -> None:
            nonlocal min_ms, max_ms
            if v is None or v <= 0:
                return
            min_ms = v if min_ms is None else min(min_ms, v)
            max_ms = v if max_ms is None else max(max_ms, v)

        with arc:
            cur_run = arc.execute(
                """
                INSERT INTO import_runs (
                    imported_at_utc, source_filename, zip_sha256, db_sha256, zip_size_bytes,
                    schema_fingerprint, snapshot_min_ms, snapshot_max_ms, snapshot_total_records,
                    record_counts_json, status, warning_notes
                ) VALUES (?, ?, ?, ?, ?, 'healthbridge.v1', NULL, NULL, 0, '{}', 'running', '')
                """,
                (now_utc_iso(), filename, file_sha, file_sha, size_bytes),
            )
            run_id = int(cur_run.lastrowid)

            hr_batch: List[Tuple[Any, ...]] = []
            series_batch: List[Tuple[Any, ...]] = []

            def flush_batches() -> None:
                if hr_batch:
                    arc.executemany(
                        """
                        INSERT INTO heart_rate_samples (
                            sample_uid, parent_record_uid, source_package, epoch_ms,
                            zone_offset_s, bpm, last_modified_ms, first_seen_run_id, last_seen_run_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(sample_uid) DO UPDATE SET
                            parent_record_uid=excluded.parent_record_uid,
                            bpm=excluded.bpm,
                            zone_offset_s=COALESCE(excluded.zone_offset_s, heart_rate_samples.zone_offset_s),
                            last_modified_ms=excluded.last_modified_ms,
                            last_seen_run_id=excluded.last_seen_run_id
                        """,
                        hr_batch,
                    )
                    hr_batch.clear()
                if series_batch:
                    arc.executemany(
                        """
                        INSERT INTO series_metrics (
                            sample_uid, metric_type, parent_record_uid, source_package,
                            epoch_ms, zone_offset_s, value_real, unit, first_seen_run_id, last_seen_run_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(sample_uid) DO UPDATE SET
                            value_real=excluded.value_real,
                            last_seen_run_id=excluded.last_seen_run_id
                        """,
                        series_batch,
                    )
                    series_batch.clear()

            with gzip.open(gz_path, "rt", encoding="utf-8") as fin:
                for line in fin:
                    line = line.strip()
                    if not line:
                        continue
                    obj = json.loads(line)
                    ltype = obj.get("type")

                    if ltype == "batch_header":
                        header_obj = obj
                        continue
                    if ltype == "probe_report":
                        probe_obj = obj
                        continue
                    if ltype != "record":
                        continue

                    op = obj.get("operation")
                    orig_id = str(obj.get("original_record_id") or "").strip()
                    dtype = str(obj.get("data_type") or "unknown").strip()
                    if not orig_id:
                        continue

                    if op == "delete":
                        # Mark auditable source_deleted_flag without deleting archive history
                        like_pat = f"%:{orig_id}"
                        arc.execute("UPDATE workouts SET source_deleted_flag = 1 WHERE record_uid LIKE ?", (like_pat,))
                        arc.execute("UPDATE sleep_sessions SET source_deleted_flag = 1 WHERE record_uid LIKE ?", (like_pat,))
                        arc.execute("UPDATE interval_metrics SET source_deleted_flag = 1 WHERE record_uid LIKE ?", (like_pat,))
                        arc.execute("UPDATE instant_metrics SET source_deleted_flag = 1 WHERE record_uid LIKE ?", (like_pat,))
                        arc.execute("UPDATE raw_extra_records SET source_deleted_flag = 1 WHERE record_uid LIKE ?", (like_pat,))
                        counts["deletions"] = counts.get("deletions", 0) + 1
                        records_ingested += 1
                        continue

                    if op != "upsert":
                        continue

                    src_pkg = str(obj.get("source_package") or "")
                    mod_ms = obj.get("last_modified_time_ms")
                    dev = obj.get("device") or {}
                    dev_mfg = str(dev.get("manufacturer") or "")
                    dev_mod = str(dev.get("model") or "")
                    dev_typ = str(dev.get("type") or "")
                    dev_key = f"{dev_mfg}:{dev_mod}".strip(":")
                    if src_pkg:
                        arc.execute(
                            "INSERT INTO data_sources(source_key, package_name) VALUES(?, ?) "
                            "ON CONFLICT(source_key) DO NOTHING",
                            (f"app:{src_pkg}", src_pkg),
                        )
                    if dev_key:
                        arc.execute(
                            "INSERT INTO data_sources(source_key, manufacturer, model, device_type) VALUES(?, ?, ?, ?) "
                            "ON CONFLICT(source_key) DO UPDATE SET manufacturer=excluded.manufacturer, model=excluded.model, device_type=excluded.device_type",
                            (f"dev:{dev_key}", dev_mfg, dev_mod, dev_typ),
                        )

                    payload = obj.get("payload") or {}
                    st_ms = obj.get("start_time_ms")
                    et_ms = obj.get("end_time_ms")
                    t_ms = obj.get("time_ms")
                    szo = obj.get("start_zone_offset_s")
                    ezo = obj.get("end_zone_offset_s")
                    zo = obj.get("zone_offset_s")
                    _track_ts(st_ms)
                    _track_ts(et_ms)
                    _track_ts(t_ms)

                    records_ingested += 1
                    counts[dtype] = counts.get(dtype, 0) + 1

                    if dtype == "strength_detail":
                        strength.stage(arc, obj)
                        samples_ingested += payload["set_count"]
                    elif dtype == "exercise_session" and st_ms is not None and et_ms is not None:
                        uid = f"hc:exercise_session:{orig_id}"
                        ex_code = int(payload.get("exercise_type_code") or 0)
                        sdk_name = str(payload.get("exercise_type_sdk_name") or "")
                        ex_name = SDK_EXERCISE_CN.get(sdk_name, f"其他运动(code={ex_code})")
                        tot_s = max(0.0, (int(et_ms) - int(st_ms)) / 1000.0)
                        arc.execute(
                            """
                            INSERT INTO workouts (
                                record_uid, source_package, device_key, start_time_ms, end_time_ms,
                                start_zone_offset_s, end_zone_offset_s, total_duration_s,
                                exercise_type_code, exercise_type_name, title, notes,
                                last_modified_ms, first_seen_run_id, last_seen_run_id, source_deleted_flag
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                            ON CONFLICT(record_uid) DO UPDATE SET
                                source_package=excluded.source_package,
                                device_key=excluded.device_key,
                                start_time_ms=excluded.start_time_ms,
                                end_time_ms=excluded.end_time_ms,
                                start_zone_offset_s=excluded.start_zone_offset_s,
                                end_zone_offset_s=excluded.end_zone_offset_s,
                                total_duration_s=excluded.total_duration_s,
                                exercise_type_code=excluded.exercise_type_code,
                                exercise_type_name=excluded.exercise_type_name,
                                title=excluded.title,
                                notes=excluded.notes,
                                last_modified_ms=excluded.last_modified_ms,
                                last_seen_run_id=excluded.last_seen_run_id,
                                source_deleted_flag=0
                            """,
                            (
                                uid,
                                src_pkg,
                                dev_key,
                                int(st_ms),
                                int(et_ms),
                                szo,
                                ezo,
                                tot_s,
                                ex_code,
                                ex_name,
                                str(payload.get("title") or ""),
                                str(payload.get("notes") or ""),
                                mod_ms,
                                run_id,
                                run_id,
                            ),
                        )
                        affected_workouts.add(uid)
                        for seg in payload.get("segments") or []:
                            ss, se = int(seg["start_time_ms"]), int(seg["end_time_ms"])
                            sc = int(seg.get("segment_type_code") or 0)
                            sn = str(seg.get("segment_type_sdk_name") or f"segment_{sc}")
                            reps = seg.get("repetitions")
                            suid = _hash_uid("seg", uid, ss, se, sc)
                            arc.execute(
                                """
                                INSERT INTO workout_segments (segment_uid, workout_uid, start_time_ms, end_time_ms, segment_type_code, segment_type_name, repetitions)
                                VALUES (?, ?, ?, ?, ?, ?, ?)
                                ON CONFLICT(segment_uid) DO UPDATE SET
                                    segment_type_code=excluded.segment_type_code,
                                    segment_type_name=excluded.segment_type_name,
                                    repetitions=excluded.repetitions
                                """,
                                (suid, uid, ss, se, sc, sn, int(reps) if reps is not None else None),
                            )
                        for lap in payload.get("laps") or []:
                            ls, le = int(lap["start_time_ms"]), int(lap["end_time_ms"])
                            llen = lap.get("length_m")
                            luid = _hash_uid("lap", uid, ls, le)
                            arc.execute(
                                """
                                INSERT INTO workout_laps (lap_uid, workout_uid, start_time_ms, end_time_ms, length_m)
                                VALUES (?, ?, ?, ?, ?)
                                ON CONFLICT(lap_uid) DO UPDATE SET length_m=excluded.length_m
                                """,
                                (luid, uid, ls, le, float(llen) if llen is not None else None),
                            )
                        samples_ingested += 1

                    elif dtype == "heart_rate":
                        puid = f"hc:heart_rate:{orig_id}"
                        for s in payload.get("samples") or []:
                            ems = int(s["time_ms"])
                            bpm_i = int(round(float(s["bpm"])))
                            if bpm_i <= 0 or bpm_i > 300:
                                continue
                            _track_ts(ems)
                            suid = _hash_uid("hr", src_pkg, ems)
                            hr_batch.append((suid, puid, src_pkg, ems, szo, bpm_i, mod_ms, run_id, run_id))
                            samples_ingested += 1
                            if len(hr_batch) >= 5000:
                                flush_batches()

                    elif dtype == "sleep_session" and st_ms is not None and et_ms is not None:
                        uid = f"hc:sleep_session:{orig_id}"
                        span_min = round(max(0.0, (int(et_ms) - int(st_ms)) / 60000.0), 2)
                        arc.execute(
                            """
                            INSERT INTO sleep_sessions (
                                record_uid, source_package, device_key, start_time_ms, end_time_ms,
                                start_zone_offset_s, end_zone_offset_s, total_span_min,
                                title, notes, last_modified_ms, first_seen_run_id, last_seen_run_id, source_deleted_flag
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                            ON CONFLICT(record_uid) DO UPDATE SET
                                source_package=excluded.source_package,
                                device_key=excluded.device_key,
                                start_time_ms=excluded.start_time_ms,
                                end_time_ms=excluded.end_time_ms,
                                start_zone_offset_s=excluded.start_zone_offset_s,
                                end_zone_offset_s=excluded.end_zone_offset_s,
                                total_span_min=excluded.total_span_min,
                                title=excluded.title,
                                notes=excluded.notes,
                                last_modified_ms=excluded.last_modified_ms,
                                last_seen_run_id=excluded.last_seen_run_id,
                                source_deleted_flag=0
                            """,
                            (
                                uid,
                                src_pkg,
                                dev_key,
                                int(st_ms),
                                int(et_ms),
                                szo,
                                ezo,
                                span_min,
                                str(payload.get("title") or ""),
                                str(payload.get("notes") or ""),
                                mod_ms,
                                run_id,
                                run_id,
                            ),
                        )
                        affected_sleeps.add(uid)
                        for st in payload.get("stages") or []:
                            ss, se = int(st["start_time_ms"]), int(st["end_time_ms"])
                            sc = int(st.get("stage_type_code") or 0)
                            sn = str(st.get("stage_type_sdk_name") or f"unknown_{sc}")
                            suid = _hash_uid("slst", uid, ss, se, sc)
                            arc.execute(
                                """
                                INSERT INTO sleep_stages (stage_uid, sleep_uid, start_time_ms, end_time_ms, stage_type_code, stage_type_name)
                                VALUES (?, ?, ?, ?, ?, ?)
                                ON CONFLICT(stage_uid) DO UPDATE SET
                                    stage_type_code=excluded.stage_type_code,
                                    stage_type_name=excluded.stage_type_name
                                """,
                                (suid, uid, ss, se, sc, sn),
                            )
                            samples_ingested += 1

                    elif dtype in ("steps", "distance", "active_calories_burned", "total_calories_burned", "floors_climbed", "elevation_gained") and st_ms is not None and et_ms is not None:
                        imap = {
                            "steps": ("steps", "count", "count"),
                            "distance": ("distance_m", "distance_m", "m"),
                            "active_calories_burned": ("active_energy_kcal", "energy_kcal", "kcal"),
                            "total_calories_burned": ("total_energy_kcal", "energy_kcal", "kcal"),
                            "floors_climbed": ("floors_climbed", "floors", "floors"),
                            "elevation_gained": ("elevation_gained_m", "elevation_m", "m"),
                        }
                        mtype, pkey, unit = imap[dtype]
                        raw_v = payload.get(pkey)
                        if raw_v is not None:
                            uid = f"hc:{dtype}:{orig_id}"
                            arc.execute(
                                """
                                INSERT INTO interval_metrics (
                                    record_uid, metric_type, source_package, start_time_ms, end_time_ms,
                                    start_zone_offset_s, end_zone_offset_s, value_real, unit,
                                    last_modified_ms, first_seen_run_id, last_seen_run_id, source_deleted_flag
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                                ON CONFLICT(record_uid) DO UPDATE SET
                                    start_time_ms=excluded.start_time_ms,
                                    end_time_ms=excluded.end_time_ms,
                                    value_real=excluded.value_real,
                                    last_modified_ms=excluded.last_modified_ms,
                                    last_seen_run_id=excluded.last_seen_run_id,
                                    source_deleted_flag=0
                                """,
                                (uid, mtype, src_pkg, int(st_ms), int(et_ms), szo, ezo, float(raw_v), unit, mod_ms, run_id, run_id),
                            )
                            samples_ingested += 1

                    elif dtype in ("resting_heart_rate", "heart_rate_variability_rmssd", "oxygen_saturation", "respiratory_rate", "vo2_max", "weight", "body_fat", "lean_body_mass") and t_ms is not None:
                        ins_map = {
                            "resting_heart_rate": ("resting_hr_bpm", "bpm", "bpm"),
                            "heart_rate_variability_rmssd": ("hrv_rmssd_ms", "rmssd_ms", "ms"),
                            "oxygen_saturation": ("spo2_percent", "percentage", "%"),
                            "respiratory_rate": ("respiratory_rate", "rate_rpm", "breaths/min"),
                            "vo2_max": ("vo2max", "vo2_ml_per_min_kg", "mL/kg/min"),
                            "weight": ("weight_kg", "weight_kg", "kg"),
                            "body_fat": ("body_fat_percent", "percentage", "%"),
                            "lean_body_mass": ("lean_body_mass_kg", "mass_kg", "kg"),
                        }
                        mtype, pkey, unit = ins_map[dtype]
                        raw_v = payload.get(pkey)
                        if raw_v is not None:
                            fv = float(raw_v)
                            if mtype in ("spo2_percent", "body_fat_percent") and 0.0 < fv <= 1.0:
                                fv *= 100.0
                            uid = f"hc:{dtype}:{orig_id}"
                            arc.execute(
                                """
                                INSERT INTO instant_metrics (
                                    record_uid, metric_type, source_package, time_ms, zone_offset_s,
                                    value_real, unit, last_modified_ms, first_seen_run_id, last_seen_run_id, source_deleted_flag
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                                ON CONFLICT(record_uid) DO UPDATE SET
                                    time_ms=excluded.time_ms,
                                    value_real=excluded.value_real,
                                    last_modified_ms=excluded.last_modified_ms,
                                    last_seen_run_id=excluded.last_seen_run_id,
                                    source_deleted_flag=0
                                """,
                                (uid, mtype, src_pkg, int(t_ms), zo, fv, unit, mod_ms, run_id, run_id),
                            )
                            samples_ingested += 1

                    elif dtype in ("speed", "steps_cadence"):
                        mtype, skey, unit = (
                            ("speed_mps", "speed_mps", "m/s")
                            if dtype == "speed"
                            else ("steps_cadence_spm", "rate_spm", "spm")
                        )
                        puid = f"hc:{dtype}:{orig_id}"
                        for s in payload.get("samples") or []:
                            ems = int(s["time_ms"])
                            val = float(s[skey])
                            _track_ts(ems)
                            suid = _hash_uid(mtype, src_pkg, ems)
                            series_batch.append((suid, mtype, puid, src_pkg, ems, szo, val, unit, run_id, run_id))
                            samples_ingested += 1
                            if len(series_batch) >= 5000:
                                flush_batches()
                    else:
                        # Safely retain unknown/future record types without silent drop
                        uid = f"hc:{dtype}:{orig_id}"
                        arc.execute(
                            """
                            INSERT INTO raw_extra_records (
                                record_uid, data_type, source_package, raw_json,
                                last_modified_ms, first_seen_run_id, last_seen_run_id, source_deleted_flag
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                            ON CONFLICT(record_uid) DO UPDATE SET
                                raw_json=excluded.raw_json,
                                last_modified_ms=excluded.last_modified_ms,
                                last_seen_run_id=excluded.last_seen_run_id,
                                source_deleted_flag=0
                            """,
                            (uid, dtype, src_pkg, json.dumps(obj, ensure_ascii=False), mod_ms, run_id, run_id),
                        )
                        samples_ingested += 1

            flush_batches()

            if affected_workouts or "strength_detail" in counts or "deletions" in counts:
                strength.reconcile(arc)

            # Recompute workout aggregates whenever workouts, HR, distance, or calories arrived
            if affected_workouts or any(k in counts for k in ("heart_rate", "distance", "active_calories_burned", "total_calories_burned")):
                all_wk_uids = [r[0] for r in arc.execute("SELECT record_uid FROM workouts").fetchall()]
                _recompute_workout_aggregates(arc, all_wk_uids)
                reconcile_all(arc, tz_name=tz_name, recompute_hc_aggregates=False)
            if affected_sleeps:
                _recompute_sleep_aggregates(arc, affected_sleeps)

            arc.execute(
                """
                UPDATE import_runs
                SET snapshot_min_ms = ?, snapshot_max_ms = ?, snapshot_total_records = ?,
                    record_counts_json = ?, status = 'success'
                WHERE run_id = ?
                """,
                (min_ms, max_ms, records_ingested, json.dumps(counts, ensure_ascii=False), run_id),
            )
            arc.execute(
                """
                INSERT INTO batch_imports (
                    batch_id, imported_at_utc, filename, sha256, size_bytes,
                    sync_kind, record_count, sample_count, app_version, install_id, run_id, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ingested')
                ON CONFLICT(batch_id) DO UPDATE SET status='ingested', run_id=excluded.run_id
                """,
                (batch_id, now_utc_iso(), filename, file_sha, size_bytes, sync_kind, records_ingested, samples_ingested, app_version, install_id, run_id),
            )

        if probe_obj is not None:
            atomic_write_json(processed_dir / "healthbridge_probe_latest.json", probe_obj)
            md = _render_probe_markdown(probe_obj, tz_name=tz_name)
            atomic_write_text(processed_dir / "healthbridge_probe_report.md", md)
            atomic_write_text(cloud_dir / "data_coverage.md", md)

        return {
            "status": "ingested",
            "run_id": run_id,
            "records_ingested": records_ingested,
            "samples_ingested": samples_ingested,
            "counts": counts,
            "max_ms": max_ms,
            "probe_updated": probe_obj is not None,
            "archive_workouts_total": arc.execute("SELECT COUNT(*) FROM workouts").fetchone()[0],
            "archive_hr_samples_total": arc.execute("SELECT COUNT(*) FROM heart_rate_samples").fetchone()[0],
            "archive_sleep_sessions_total": arc.execute("SELECT COUNT(*) FROM sleep_sessions").fetchone()[0],
        }
    finally:
        arc.close()


def _write_receipt_and_index(
    receipts_dir: Path,
    hmac_key: bytes,
    batch_id: str,
    status: str,
    sha256_hex: str,
    run_id: Optional[int],
    records_ingested: int,
    archive_workouts_total: int = 0,
    archive_hr_samples_total: int = 0,
) -> None:
    receipts_dir.mkdir(parents=True, exist_ok=True)
    processed_at = now_utc_iso()
    sig = _sign_receipt(hmac_key, batch_id, status, sha256_hex)
    receipt = {
        "schema_version": "healthbridge.receipt.v1",
        "batch_id": batch_id,
        "status": status,
        "sha256": sha256_hex,
        "run_id": run_id,
        "records_ingested": records_ingested,
        "processed_at_utc": processed_at,
        "server_signature": sig,
    }
    atomic_write_json(receipts_dir / f"{batch_id}.receipt.json", receipt)

    idx_path = receipts_dir / "index.json"
    idx = read_json(idx_path, default={}) or {}
    rmap = idx.get("receipts") or {}
    rmap[batch_id] = {
        "batch_id": batch_id,
        "status": status,
        "sha256": sha256_hex,
        "processed_at_utc": processed_at,
        "records_ingested": records_ingested,
    }
    # Keep latest 300 receipts in index so mobile fetch stays tiny (<40 KB)
    if len(rmap) > 300:
        sorted_keys = sorted(rmap.keys(), key=lambda k: rmap[k].get("processed_at_utc", ""))
        for old_k in sorted_keys[:-300]:
            rmap.pop(old_k, None)

    atomic_write_json(
        idx_path,
        {
            "schema_version": "healthbridge.receipt.v1",
            "updated_at_utc": processed_at,
            "archive_workouts_total": archive_workouts_total,
            "archive_hr_samples_total": archive_hr_samples_total,
            "receipts": rmap,
        },
    )


def run_batch_ingest(
    base_dir: Optional[Path] = None,
    trigger_upload: bool = True,
    is_simulation: bool = False,
) -> Dict[str, Any]:
    cfg, paths = load_config(base_dir)
    paths.ensure_runtime_dirs()
    logger = get_logger("health.bridge_ingest", paths)
    tz_name = cfg.get("timezone", "Asia/Shanghai")

    batches_dir = paths.incoming / "batches"
    receipts_dir = paths.incoming / "receipts"
    batches_dir.mkdir(parents=True, exist_ok=True)
    receipts_dir.mkdir(parents=True, exist_ok=True)

    lock_path = paths.state / "ingest.lock"
    lock_fd = lock_path.open("w", encoding="utf-8")
    try:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info("Another ingest process holds the lock; exiting cleanly.")
            return {"status": "locked", "processed": 0}

        meta_files = sorted(batches_dir.glob("*.meta.json"), key=lambda p: p.stat().st_mtime)
        if not meta_files:
            return {"status": "idle", "processed": 0}

        hmac_key = _get_or_create_hmac_key(paths.config)
        archive_db = paths.database / "health_archive.sqlite"
        state_path = paths.state / "status.json"
        status = read_json(state_path, default={}) or {}

        processed_cnt = 0
        data_changed = False
        errors: List[str] = []

        for mp in meta_files:
            try:
                meta = json.loads(mp.read_text(encoding="utf-8"))
                batch_id = str(meta["batch_id"])
                fname = str(meta["filename"])
                expected_sha = str(meta["sha256"]).lower()
                expected_size = int(meta["size_bytes"])
            except Exception as exc:
                reason = f"Malformed meta.json {mp.name}: {exc}"
                logger.error(reason)
                shutil.move(str(mp), str(paths.quarantine / f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{mp.name}"))
                errors.append(reason)
                continue

            # Reject path traversal in filename
            if "/" in fname or "\\" in fname or ".." in fname:
                reason = f"Unsafe batch filename rejected: {fname}"
                logger.error(reason)
                shutil.move(str(mp), str(paths.quarantine / f"unsafe_{mp.name}"))
                errors.append(reason)
                continue

            gz_path = batches_dir / fname
            if not gz_path.exists():
                # Could still be moving; skip unless meta is older than 5 minutes
                if (datetime.now(timezone.utc).timestamp() - mp.stat().st_mtime) < 300:
                    logger.info("Waiting for data file %s referenced by %s", fname, mp.name)
                    continue
                reason = f"Missing data file {fname} for {mp.name}"
                logger.error(reason)
                shutil.move(str(mp), str(paths.quarantine / f"missing_{mp.name}"))
                errors.append(reason)
                continue

            actual_size = gz_path.stat().st_size
            actual_sha = sha256_file(gz_path).lower()
            if actual_size != expected_size or actual_sha != expected_sha:
                reason = f"Integrity mismatch for {fname}: expected size={expected_size}/sha={expected_sha[:12]}, got size={actual_size}/sha={actual_sha[:12]}"
                logger.error(reason)
                ts_q = datetime.now(ZoneInfo(tz_name)).strftime("%Y%m%d_%H%M%S")
                shutil.move(str(gz_path), str(paths.quarantine / f"{ts_q}_{fname}"))
                shutil.move(str(mp), str(paths.quarantine / f"{ts_q}_{mp.name}"))
                atomic_write_json(paths.quarantine / f"{ts_q}_{batch_id}.error.json", {"reason": reason})
                _write_receipt_and_index(receipts_dir, hmac_key, batch_id, "rejected", actual_sha, None, 0)
                errors.append(reason)
                status["last_error"] = reason
                status["last_error_at_local"] = now_local_iso(tz_name)
                atomic_write_json(state_path, status)
                continue

            try:
                res = _ingest_single_batch(
                    gz_path=gz_path,
                    meta=meta,
                    archive_db_path=archive_db,
                    processed_dir=paths.processed,
                    cloud_dir=paths.cloud,
                    tz_name=tz_name,
                )

                # Archive immutable batch file for rebuild & encrypted cloud backup
                ym = datetime.now(ZoneInfo(tz_name)).strftime("%Y/%m")
                arch_dir = paths.snapshots / "batches" / ym
                arch_dir.mkdir(parents=True, exist_ok=True)
                if not (arch_dir / fname).exists():
                    shutil.copy2(gz_path, arch_dir / fname)
                if not (arch_dir / mp.name).exists():
                    shutil.copy2(mp, arch_dir / mp.name)

                # Clean incoming/batches after durable archive + DB commit
                gz_path.unlink(missing_ok=True)
                mp.unlink(missing_ok=True)

                # Write signed receipt & update receipts/index.json
                _write_receipt_and_index(
                    receipts_dir=receipts_dir,
                    hmac_key=hmac_key,
                    batch_id=batch_id,
                    status=res["status"],
                    sha256_hex=actual_sha,
                    run_id=res.get("run_id"),
                    records_ingested=int(res.get("records_ingested", 0)),
                    archive_workouts_total=int(res.get("archive_workouts_total", status.get("archive_workouts_total", 0))),
                    archive_hr_samples_total=int(res.get("archive_hr_samples_total", status.get("archive_hr_samples_total", 0))),
                )

                processed_cnt += 1
                if res["status"] == "ingested" and (res.get("records_ingested", 0) > 0 or res.get("probe_updated")):
                    data_changed = True

                status.update(
                    {
                        "last_ingest_mode": "healthbridge_ndjson",
                        "last_batch_id": batch_id,
                        "last_zip_filename": fname,
                        "last_zip_size_bytes": actual_size,
                        "last_zip_sha256": actual_sha,
                        "last_zip_integrity": "ok",
                        "last_zip_received_at_local": now_local_iso(tz_name),
                        "last_parse_success_utc": now_utc_iso(),
                        "last_parse_success_local": now_local_iso(tz_name),
                        "last_sync_kind": str(meta.get("sync_kind") or "incremental"),
                        "last_error": "",
                        "last_error_at_local": "",
                    }
                )
                if "archive_workouts_total" in res:
                    status["archive_workouts_total"] = res["archive_workouts_total"]
                    status["archive_hr_samples_total"] = res["archive_hr_samples_total"]
                    status["archive_sleep_sessions_total"] = res["archive_sleep_sessions_total"]
                atomic_write_json(state_path, status)
                logger.info(
                    "Processed HealthBridge batch %s (%s): status=%s, records=%d, samples=%d",
                    batch_id[:8],
                    meta.get("sync_kind"),
                    res["status"],
                    res.get("records_ingested", 0),
                    res.get("samples_ingested", 0),
                )
            except Exception as exc:
                reason = f"{type(exc).__name__}: {exc}"
                logger.error("Failed to ingest batch %s: %s", fname, reason)
                ts_q = datetime.now(ZoneInfo(tz_name)).strftime("%Y%m%d_%H%M%S")
                shutil.move(str(gz_path), str(paths.quarantine / f"{ts_q}_{fname}"))
                shutil.move(str(mp), str(paths.quarantine / f"{ts_q}_{mp.name}"))
                atomic_write_json(paths.quarantine / f"{ts_q}_{batch_id}.error.json", {"reason": reason})
                _write_receipt_and_index(receipts_dir, hmac_key, batch_id, "rejected", actual_sha, None, 0)
                errors.append(f"{fname}: {reason}")
                status["last_error"] = reason
                status["last_error_at_local"] = now_local_iso(tz_name)
                atomic_write_json(state_path, status)

        if data_changed and archive_db.exists():
            enum_mappings = load_enum_mappings(paths)
            export_res = export_cloud_files(
                archive_db_path=archive_db,
                cloud_dir=paths.cloud,
                tz_name=tz_name,
                enum_verified=True,  # SDK enum names are official public constants
                stale_warning_hours=int(cfg["monitoring"]["stale_warning_hours"]),
                last_sync_error="",
                is_simulation=is_simulation,
            )
            status["date_range"] = export_res["date_range"]
            status["pending_cloud_upload"] = True
            atomic_write_json(state_path, status)

            if trigger_upload:
                try:
                    from cloud_sync import upload_cloud_dir

                    upload_cloud_dir(base_dir=paths.base)
                except Exception as exc:
                    logger.error("Post-ingest Google Drive upload failed (will retry): %s", exc)

        return {"status": "ok" if not errors else "partial_or_error", "processed": processed_cnt, "errors": errors}
    finally:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fd.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="HealthBridge NDJSON.GZ batch ingest pipeline")
    ap.add_argument("--no-upload", action="store_true")
    args = ap.parse_args()
    res = run_batch_ingest(trigger_upload=not args.no_upload)
    if res.get("errors"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
