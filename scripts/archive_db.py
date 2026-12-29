#!/usr/bin/env python3
"""Long-term incremental SQLite archive for Android Health Connect exports."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from config import (
    normalize_epoch_ms,
    normalize_uuid,
    normalize_zone_offset_seconds,
    now_utc_iso,
)

ARCHIVE_SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS import_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    imported_at_utc TEXT NOT NULL,
    source_filename TEXT NOT NULL,
    zip_sha256 TEXT NOT NULL,
    db_sha256 TEXT NOT NULL,
    zip_size_bytes INTEGER NOT NULL,
    schema_fingerprint TEXT NOT NULL,
    snapshot_min_ms INTEGER,
    snapshot_max_ms INTEGER,
    snapshot_total_records INTEGER NOT NULL,
    record_counts_json TEXT NOT NULL,
    status TEXT NOT NULL,
    warning_notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS data_sources (
    source_key TEXT PRIMARY KEY,
    package_name TEXT NOT NULL DEFAULT '',
    app_name TEXT NOT NULL DEFAULT '',
    manufacturer TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    device_type TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS workouts (
    record_uid TEXT PRIMARY KEY,
    source_package TEXT NOT NULL DEFAULT '',
    device_key TEXT NOT NULL DEFAULT '',
    start_time_ms INTEGER NOT NULL,
    end_time_ms INTEGER NOT NULL,
    start_zone_offset_s INTEGER,
    end_zone_offset_s INTEGER,
    total_duration_s REAL NOT NULL,
    active_duration_s REAL,
    pause_duration_s REAL,
    exercise_type_code INTEGER,
    exercise_type_name TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    distance_m REAL,
    active_energy_kcal REAL,
    total_energy_kcal REAL,
    avg_hr_bpm REAL,
    max_hr_bpm INTEGER,
    min_hr_bpm INTEGER,
    hr_sample_count INTEGER NOT NULL DEFAULT 0,
    last_modified_ms INTEGER,
    first_seen_run_id INTEGER NOT NULL,
    last_seen_run_id INTEGER NOT NULL,
    source_deleted_flag INTEGER NOT NULL DEFAULT 0,
    raw_meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_workouts_start ON workouts(start_time_ms);

CREATE TABLE IF NOT EXISTS workout_segments (
    segment_uid TEXT PRIMARY KEY,
    workout_uid TEXT NOT NULL,
    start_time_ms INTEGER NOT NULL,
    end_time_ms INTEGER NOT NULL,
    segment_type_code INTEGER,
    segment_type_name TEXT NOT NULL,
    repetitions INTEGER,
    raw_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY(workout_uid) REFERENCES workouts(record_uid) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_workout_segments_wk ON workout_segments(workout_uid, start_time_ms);

CREATE TABLE IF NOT EXISTS workout_laps (
    lap_uid TEXT PRIMARY KEY,
    workout_uid TEXT NOT NULL,
    start_time_ms INTEGER NOT NULL,
    end_time_ms INTEGER NOT NULL,
    length_m REAL,
    raw_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY(workout_uid) REFERENCES workouts(record_uid) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_workout_laps_wk ON workout_laps(workout_uid, start_time_ms);

CREATE TABLE IF NOT EXISTS heart_rate_samples (
    sample_uid TEXT PRIMARY KEY,
    parent_record_uid TEXT NOT NULL DEFAULT '',
    source_package TEXT NOT NULL DEFAULT '',
    epoch_ms INTEGER NOT NULL,
    zone_offset_s INTEGER,
    bpm INTEGER NOT NULL,
    last_modified_ms INTEGER,
    first_seen_run_id INTEGER NOT NULL,
    last_seen_run_id INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hr_epoch ON heart_rate_samples(epoch_ms);
CREATE INDEX IF NOT EXISTS idx_hr_src_epoch ON heart_rate_samples(source_package, epoch_ms);

CREATE TABLE IF NOT EXISTS sleep_sessions (
    record_uid TEXT PRIMARY KEY,
    source_package TEXT NOT NULL DEFAULT '',
    device_key TEXT NOT NULL DEFAULT '',
    start_time_ms INTEGER NOT NULL,
    end_time_ms INTEGER NOT NULL,
    start_zone_offset_s INTEGER,
    end_zone_offset_s INTEGER,
    total_span_min REAL NOT NULL,
    asleep_min REAL,
    deep_min REAL,
    light_min REAL,
    rem_min REAL,
    awake_min REAL,
    out_of_bed_min REAL,
    unknown_stage_min REAL,
    title TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    last_modified_ms INTEGER,
    first_seen_run_id INTEGER NOT NULL,
    last_seen_run_id INTEGER NOT NULL,
    source_deleted_flag INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sleep_end ON sleep_sessions(end_time_ms);

CREATE TABLE IF NOT EXISTS sleep_stages (
    stage_uid TEXT PRIMARY KEY,
    sleep_uid TEXT NOT NULL,
    start_time_ms INTEGER NOT NULL,
    end_time_ms INTEGER NOT NULL,
    stage_type_code INTEGER,
    stage_type_name TEXT NOT NULL,
    FOREIGN KEY(sleep_uid) REFERENCES sleep_sessions(record_uid) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_sleep_stages_sl ON sleep_stages(sleep_uid, start_time_ms);

CREATE TABLE IF NOT EXISTS interval_metrics (
    record_uid TEXT PRIMARY KEY,
    metric_type TEXT NOT NULL,
    source_package TEXT NOT NULL DEFAULT '',
    start_time_ms INTEGER NOT NULL,
    end_time_ms INTEGER NOT NULL,
    start_zone_offset_s INTEGER,
    end_zone_offset_s INTEGER,
    value_real REAL NOT NULL,
    unit TEXT NOT NULL,
    last_modified_ms INTEGER,
    first_seen_run_id INTEGER NOT NULL,
    last_seen_run_id INTEGER NOT NULL,
    source_deleted_flag INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_interval_type_time ON interval_metrics(metric_type, start_time_ms, end_time_ms);

CREATE TABLE IF NOT EXISTS instant_metrics (
    record_uid TEXT PRIMARY KEY,
    metric_type TEXT NOT NULL,
    source_package TEXT NOT NULL DEFAULT '',
    time_ms INTEGER NOT NULL,
    zone_offset_s INTEGER,
    value_real REAL NOT NULL,
    unit TEXT NOT NULL,
    last_modified_ms INTEGER,
    first_seen_run_id INTEGER NOT NULL,
    last_seen_run_id INTEGER NOT NULL,
    source_deleted_flag INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_instant_type_time ON instant_metrics(metric_type, time_ms);

CREATE TABLE IF NOT EXISTS series_metrics (
    sample_uid TEXT PRIMARY KEY,
    metric_type TEXT NOT NULL,
    parent_record_uid TEXT NOT NULL DEFAULT '',
    source_package TEXT NOT NULL DEFAULT '',
    epoch_ms INTEGER NOT NULL,
    zone_offset_s INTEGER,
    value_real REAL NOT NULL,
    unit TEXT NOT NULL,
    first_seen_run_id INTEGER NOT NULL,
    last_seen_run_id INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_series_type_time ON series_metrics(metric_type, epoch_ms);
"""


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _hash_uid(*parts: Any) -> str:
    raw = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _get_tables_and_cols(conn: sqlite3.Connection) -> Dict[str, set[str]]:
    res: Dict[str, set[str]] = {}
    for (tname,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall():
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({_q(tname)})").fetchall()}
        res[tname] = cols
    return res


def _first_col(cols: set[str], candidates: Sequence[str]) -> Optional[str]:
    for c in candidates:
        if c in cols:
            return c
    return None


def _row_val(row: sqlite3.Row, col: Optional[str]) -> Any:
    if not col:
        return None
    return row[col]


def _make_record_uid(
    table_name: str,
    uuid_val: Any,
    source_pkg: str,
    *fallback_parts: Any,
) -> str:
    u = normalize_uuid(uuid_val)
    if u:
        return f"{table_name}:{u}"
    return f"{table_name}:h:{_hash_uid(source_pkg, *fallback_parts)}"


def open_archive_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.executescript(ARCHIVE_SCHEMA_SQL)
    return conn


class DataDropGuardError(RuntimeError):
    """Raised when an incoming snapshot shows an unexpected massive drop in records."""


def _count_source_records(src: sqlite3.Connection, schema: Dict[str, set[str]]) -> int:
    tracked = [
        "exercise_session_record_table",
        "heart_rate_record_series_table",
        "sleep_session_record_table",
        "steps_record_table",
        "distance_record_table",
        "active_calories_burned_record_table",
        "total_calories_burned_record_table",
        "resting_heart_rate_record_table",
        "heart_rate_variability_rmssd_record_table",
        "oxygen_saturation_record_table",
        "respiratory_rate_record_table",
        "vo2_max_record_table",
        "floors_climbed_record_table",
        "elevation_gained_record_table",
        "weight_record_table",
        "body_fat_record_table",
        "lean_body_mass_record_table",
        "speed_record_series_table",
        "steps_cadence_record_series_table",
    ]
    total = 0
    for t in tracked:
        if t in schema:
            total += int(src.execute(f"SELECT COUNT(*) FROM {_q(t)}").fetchone()[0])
    return total


def deduplicate_overlapping_intervals(
    rows: Sequence[sqlite3.Row],
    workout_window: Optional[Tuple[int, int]] = None,
) -> List[sqlite3.Row]:
    """Deduplicate overlapping Health Connect interval records from the same source.

    Root cause fixed (verified on real OPPO Health -> Health Connect exports):
    OPPO Health writes BOTH:
      1) Fine-grained 60-second bucket TotalCaloriesBurnedRecord intervals covering the whole day
         (including during workouts), AND
      2) A single workout-span TotalCaloriesBurnedRecord [workout_start, workout_end] carrying the
         exact same active workout calories.
    Summing both caused ~2x double-counting for every workout and inflated daily totals.

    Rules:
      - In workout_window mode: if one or more records match the workout span directly
        (within +/- 5s on both start and end), use ONLY that workout-span record and do NOT
        add overlapping fine-grained 60s buckets on top of it.
      - In general / daily mode: detect redundant coarse summary intervals (>120s) whose time
        span is >=70% covered by finer non-overlapping intervals (<=120s) from the same
        source_package, and exclude the redundant coarse duplicate so intervals are never
        double-counted. Also drop exact duplicate (source_package, start_time_ms, end_time_ms).
    """
    if not rows:
        return []

    # 1. Drop exact duplicate (source_package, start_time_ms, end_time_ms) keeping highest last_modified / last row
    by_span: Dict[Tuple[str, int, int], sqlite3.Row] = {}
    for r in rows:
        pkg = r["source_package"] if "source_package" in r.keys() else ""
        key = (pkg or "", int(r["start_time_ms"]), int(r["end_time_ms"]))
        by_span[key] = r
    uniq = list(by_span.values())

    # 2. Workout-window exact span preference
    if workout_window is not None:
        ws, we = workout_window
        exact_matches = [
            r for r in uniq
            if abs(int(r["start_time_ms"]) - ws) <= 5000 and abs(int(r["end_time_ms"]) - we) <= 5000
        ]
        if exact_matches:
            # Prefer the single closest exact workout-span record (avoids summing overlapping 60s buckets)
            exact_matches.sort(
                key=lambda r: abs(int(r["start_time_ms"]) - ws) + abs(int(r["end_time_ms"]) - we)
            )
            return [exact_matches[0]]

    # 3. Group by source_package and exclude coarse intervals (>120s) already covered by finer buckets (<=120s)
    by_pkg: Dict[str, List[sqlite3.Row]] = {}
    for r in uniq:
        pkg = r["source_package"] if "source_package" in r.keys() else ""
        by_pkg.setdefault(pkg or "", []).append(r)

    kept: List[sqlite3.Row] = []
    for pkg, pkg_rows in by_pkg.items():
        fine = []
        coarse = []
        for r in pkg_rows:
            dur = int(r["end_time_ms"]) - int(r["start_time_ms"])
            if dur <= 120_000:
                fine.append(r)
            else:
                coarse.append(r)

        if not fine or not coarse:
            kept.extend(pkg_rows)
            continue

        # Merge fine intervals into union spans for O(n log n) coverage check
        fine_spans = sorted((int(r["start_time_ms"]), int(r["end_time_ms"])) for r in fine)
        merged: List[Tuple[int, int]] = []
        for s0, e0 in fine_spans:
            if merged and s0 <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e0))
            else:
                merged.append((s0, e0))

        kept.extend(fine)
        for r in coarse:
            cs, ce = int(r["start_time_ms"]), int(r["end_time_ms"])
            cdur = max(1, ce - cs)
            covered = 0
            for ms, me in merged:
                if me <= cs:
                    continue
                if ms >= ce:
                    break
                covered += max(0, min(ce, me) - max(cs, ms))
            if (covered / cdur) < 0.70:
                kept.append(r)

    return kept


def _recompute_workout_aggregates(arc: sqlite3.Connection, workout_uids: Iterable[str]) -> None:
    for wuid in workout_uids:
        w = arc.execute(
            "SELECT record_uid, source_package, start_time_ms, end_time_ms, total_duration_s FROM workouts WHERE record_uid = ?",
            (wuid,),
        ).fetchone()
        if not w:
            continue
        start_ms = w["start_time_ms"]
        end_ms = w["end_time_ms"]
        src_pkg = w["source_package"]

        # Pause duration from segments (pause=35, rest=40)
        segs = arc.execute(
            "SELECT start_time_ms, end_time_ms, segment_type_name FROM workout_segments WHERE workout_uid = ?",
            (wuid,),
        ).fetchall()
        pause_s = 0.0
        for seg in segs:
            if seg["segment_type_name"] in ("pause", "rest"):
                pause_s += max(0.0, (seg["end_time_ms"] - seg["start_time_ms"]) / 1000.0)
        active_s = max(0.0, float(w["total_duration_s"]) - pause_s)

        # Match raw heart rate samples within [start_ms, end_ms], preferring same source_package
        hr_rows = []
        if src_pkg:
            hr_rows = arc.execute(
                "SELECT bpm FROM heart_rate_samples WHERE source_package = ? AND epoch_ms >= ? AND epoch_ms <= ?",
                (src_pkg, start_ms, end_ms),
            ).fetchall()
        if not hr_rows:
            hr_rows = arc.execute(
                "SELECT bpm FROM heart_rate_samples WHERE epoch_ms >= ? AND epoch_ms <= ?",
                (start_ms, end_ms),
            ).fetchall()

        if hr_rows:
            bpms = [int(r["bpm"]) for r in hr_rows]
            avg_hr = round(sum(bpms) / len(bpms), 2)
            max_hr = max(bpms)
            min_hr = min(bpms)
            hr_cnt = len(bpms)
        else:
            avg_hr = None
            max_hr = None
            min_hr = None
            hr_cnt = 0

        # Match interval metrics (distance, active_energy, total_energy) overlapping workout window
        # with overlap deduplication so workout-span records + 60s buckets are never double-counted
        def sum_overlap(metric_type: str) -> Optional[float]:
            rows = []
            if src_pkg:
                rows = arc.execute(
                    "SELECT source_package, start_time_ms, end_time_ms, value_real FROM interval_metrics "
                    "WHERE metric_type = ? AND source_package = ? AND end_time_ms > ? AND start_time_ms < ? AND source_deleted_flag = 0",
                    (metric_type, src_pkg, start_ms, end_ms),
                ).fetchall()
            if not rows:
                rows = arc.execute(
                    "SELECT source_package, start_time_ms, end_time_ms, value_real FROM interval_metrics "
                    "WHERE metric_type = ? AND end_time_ms > ? AND start_time_ms < ? AND source_deleted_flag = 0",
                    (metric_type, start_ms, end_ms),
                ).fetchall()
            if not rows:
                return None
            deduped = deduplicate_overlapping_intervals(rows, workout_window=(start_ms, end_ms))
            total = 0.0
            for r in deduped:
                s0, e0 = r["start_time_ms"], r["end_time_ms"]
                dur = e0 - s0
                if dur <= 0:
                    total += float(r["value_real"])
                else:
                    ov = max(0, min(end_ms, e0) - max(start_ms, s0))
                    total += float(r["value_real"]) * (ov / dur)
            return round(total, 2)

        dist_m = sum_overlap("distance_m")
        act_kcal = sum_overlap("active_energy_kcal")
        tot_kcal = sum_overlap("total_energy_kcal")

        arc.execute(
            """
            UPDATE workouts
            SET active_duration_s = ?,
                pause_duration_s = ?,
                distance_m = ?,
                active_energy_kcal = ?,
                total_energy_kcal = ?,
                avg_hr_bpm = ?,
                max_hr_bpm = ?,
                min_hr_bpm = ?,
                hr_sample_count = ?
            WHERE record_uid = ?
            """,
            (active_s, round(pause_s, 2), dist_m, act_kcal, tot_kcal, avg_hr, max_hr, min_hr, hr_cnt, wuid),
        )


def _recompute_sleep_aggregates(arc: sqlite3.Connection, sleep_uids: Iterable[str]) -> None:
    for suid in sleep_uids:
        stages = arc.execute(
            "SELECT start_time_ms, end_time_ms, stage_type_name FROM sleep_stages WHERE sleep_uid = ?",
            (suid,),
        ).fetchall()
        if not stages:
            continue
        buckets = {"deep": 0.0, "light": 0.0, "rem": 0.0, "awake": 0.0, "out_of_bed": 0.0, "sleeping": 0.0, "unknown": 0.0}
        for st in stages:
            mins = max(0.0, (st["end_time_ms"] - st["start_time_ms"]) / 60000.0)
            name = st["stage_type_name"]
            if name in ("awake", "awake_in_bed"):
                buckets["awake"] += mins
            elif name in buckets:
                buckets[name] += mins
            else:
                buckets["unknown"] += mins
        asleep = buckets["deep"] + buckets["light"] + buckets["rem"] + buckets["sleeping"]
        arc.execute(
            """
            UPDATE sleep_sessions
            SET asleep_min = ?,
                deep_min = ?,
                light_min = ?,
                rem_min = ?,
                awake_min = ?,
                out_of_bed_min = ?,
                unknown_stage_min = ?
            WHERE record_uid = ?
            """,
            (
                round(asleep, 2),
                round(buckets["deep"], 2),
                round(buckets["light"], 2),
                round(buckets["rem"], 2),
                round(buckets["awake"], 2),
                round(buckets["out_of_bed"], 2),
                round(buckets["unknown"], 2),
                suid,
            ),
        )


def import_health_connect_db(
    source_db_path: Path,
    archive_db_path: Path,
    source_filename: str,
    zip_sha256: str,
    db_sha256: str,
    zip_size_bytes: int,
    probe_report: Dict[str, Any],
    enum_mappings: Dict[str, Any],
    max_record_drop_ratio: float = 0.5,
    min_records_for_drop_guard: int = 100,
    allow_drop: bool = False,
) -> Dict[str, Any]:
    """Incrementally merge a validated Health Connect SQLite export into the archive DB."""

    src_uri = f"file:{source_db_path.as_posix()}?mode=ro&immutable=1"
    src = sqlite3.connect(src_uri, uri=True)
    src.row_factory = sqlite3.Row
    arc = open_archive_db(archive_db_path)

    try:
        schema = _get_tables_and_cols(src)
        snapshot_total = _count_source_records(src, schema)
        snap_min_ms = probe_report.get("global_min_ms")
        snap_max_ms = probe_report.get("global_max_ms")

        # Safeguard: check massive unexpected drop vs last successful import
        prev_run = arc.execute(
            "SELECT run_id, snapshot_total_records, snapshot_max_ms, schema_fingerprint "
            "FROM import_runs WHERE status = 'success' ORDER BY run_id DESC LIMIT 1"
        ).fetchone()

        warnings: List[str] = []
        if prev_run is not None:
            prev_total = int(prev_run["snapshot_total_records"])
            prev_max = prev_run["snapshot_max_ms"]
            if (
                not allow_drop
                and prev_total >= min_records_for_drop_guard
                and snapshot_total < prev_total * (1.0 - max_record_drop_ratio)
                and (snap_max_ms is None or prev_max is None or snap_max_ms <= prev_max)
            ):
                raise DataDropGuardError(
                    f"Abnormal record drop detected: previous={prev_total}, incoming={snapshot_total} "
                    f"(drop > {int(max_record_drop_ratio * 100)}% without newer data)"
                )
            if prev_run["schema_fingerprint"] != probe_report.get("schema_fingerprint"):
                warnings.append(
                    f"Schema fingerprint changed: {prev_run['schema_fingerprint']} -> {probe_report.get('schema_fingerprint')}"
                )

        ex_map = enum_mappings.get("exercise_types") or {}
        sl_map = enum_mappings.get("sleep_stages") or {}
        seg_map = enum_mappings.get("segment_types") or {}

        with arc:
            cur_run = arc.execute(
                """
                INSERT INTO import_runs (
                    imported_at_utc, source_filename, zip_sha256, db_sha256, zip_size_bytes,
                    schema_fingerprint, snapshot_min_ms, snapshot_max_ms, snapshot_total_records,
                    record_counts_json, status, warning_notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', 'running', '')
                """,
                (
                    now_utc_iso(),
                    source_filename,
                    zip_sha256,
                    db_sha256,
                    zip_size_bytes,
                    probe_report.get("schema_fingerprint", ""),
                    snap_min_ms,
                    snap_max_ms,
                    snapshot_total,
                ),
            )
            run_id = int(cur_run.lastrowid)

            # 1. Load app & device lookup maps
            app_by_id: Dict[int, Tuple[str, str]] = {}
            if "application_info_table" in schema:
                acols = schema["application_info_table"]
                id_c = _first_col(acols, ("row_id", "id"))
                pkg_c = _first_col(acols, ("package_name",))
                name_c = _first_col(acols, ("app_name",))
                if id_c and pkg_c:
                    sel = [id_c, pkg_c] + ([name_c] if name_c else [])
                    for r in src.execute(f"SELECT {', '.join(_q(c) for c in sel)} FROM application_info_table"):
                        pkg = str(r[pkg_c] or "")
                        aname = str(r[name_c] or "") if name_c else ""
                        app_by_id[int(r[id_c])] = (pkg, aname)
                        arc.execute(
                            "INSERT INTO data_sources(source_key, package_name, app_name) VALUES(?, ?, ?) "
                            "ON CONFLICT(source_key) DO UPDATE SET app_name=excluded.app_name",
                            (f"app:{pkg}", pkg, aname),
                        )

            dev_by_id: Dict[int, str] = {}
            if "device_info_table" in schema:
                dcols = schema["device_info_table"]
                id_c = _first_col(dcols, ("row_id", "id"))
                mfg_c = _first_col(dcols, ("manufacturer",))
                mod_c = _first_col(dcols, ("model",))
                typ_c = _first_col(dcols, ("device_type",))
                if id_c:
                    sel = [c for c in (id_c, mfg_c, mod_c, typ_c) if c]
                    for r in src.execute(f"SELECT {', '.join(_q(c) for c in sel)} FROM device_info_table"):
                        mfg = str(_row_val(r, mfg_c) or "")
                        mod = str(_row_val(r, mod_c) or "")
                        typ = str(_row_val(r, typ_c) or "")
                        dkey = f"{mfg}:{mod}".strip(":") or f"device:{r[id_c]}"
                        dev_by_id[int(r[id_c])] = dkey
                        arc.execute(
                            "INSERT INTO data_sources(source_key, manufacturer, model, device_type) VALUES(?, ?, ?, ?) "
                            "ON CONFLICT(source_key) DO UPDATE SET manufacturer=excluded.manufacturer, model=excluded.model, device_type=excluded.device_type",
                            (f"dev:{dkey}", mfg, mod, typ),
                        )

            def resolve_source(row: sqlite3.Row, cols: set[str]) -> Tuple[str, str]:
                app_id = _row_val(row, _first_col(cols, ("app_info_id", "metadata_data_origin")))
                pkg = ""
                if isinstance(app_id, int) and app_id in app_by_id:
                    pkg = app_by_id[app_id][0]
                elif isinstance(app_id, str):
                    pkg = app_id
                dev_id = _row_val(row, _first_col(cols, ("device_info_id", "device_id", "metadata_device_id")))
                dkey = dev_by_id.get(int(dev_id), "") if isinstance(dev_id, int) else ""
                return pkg, dkey

            counts: Dict[str, int] = {}

            # 2. Workouts (+ segments + laps; explicitly skip exercise_route_table / GPS!)
            seen_workout_uids: set[str] = set()
            wk_rowid_to_uid: Dict[int, str] = {}
            if "exercise_session_record_table" in schema:
                cols = schema["exercise_session_record_table"]
                c_id = _first_col(cols, ("row_id", "id"))
                c_uuid = _first_col(cols, ("uuid",))
                c_st = _first_col(cols, ("start_time",))
                c_et = _first_col(cols, ("end_time",))
                c_szo = _first_col(cols, ("start_zone_offset",))
                c_ezo = _first_col(cols, ("end_zone_offset",))
                c_type = _first_col(cols, ("exercise_type",))
                c_title = _first_col(cols, ("title",))
                c_notes = _first_col(cols, ("notes",))
                c_mod = _first_col(cols, ("last_modified_time", "metadata_last_modified_time"))
                if c_st and c_et:
                    for r in src.execute("SELECT * FROM exercise_session_record_table"):
                        st_ms = normalize_epoch_ms(r[c_st])
                        et_ms = normalize_epoch_ms(r[c_et])
                        if st_ms is None or et_ms is None:
                            continue
                        pkg, dkey = resolve_source(r, cols)
                        ex_code = int(r[c_type]) if c_type and r[c_type] is not None else 0
                        ex_name = ex_map.get(str(ex_code), f"其他运动(code={ex_code})")
                        uid = _make_record_uid("exercise_session", _row_val(r, c_uuid), pkg, st_ms, et_ms, ex_code)
                        if c_id and r[c_id] is not None:
                            wk_rowid_to_uid[int(r[c_id])] = uid
                        seen_workout_uids.add(uid)
                        tot_s = max(0.0, (et_ms - st_ms) / 1000.0)
                        szo = normalize_zone_offset_seconds(_row_val(r, c_szo))
                        ezo = normalize_zone_offset_seconds(_row_val(r, c_ezo))
                        title = str(_row_val(r, c_title) or "")
                        notes = str(_row_val(r, c_notes) or "")
                        mod_ms = normalize_epoch_ms(_row_val(r, c_mod))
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
                            (uid, pkg, dkey, st_ms, et_ms, szo, ezo, tot_s, ex_code, ex_name, title, notes, mod_ms, run_id, run_id),
                        )
            counts["workouts"] = len(seen_workout_uids)

            # 2b. Workout segments
            seg_cnt = 0
            if "exercise_segment_table" in schema and wk_rowid_to_uid:
                cols = schema["exercise_segment_table"]
                c_pk = _first_col(cols, ("parent_key", "exercise_session_id"))
                c_st = _first_col(cols, ("start_time",))
                c_et = _first_col(cols, ("end_time",))
                c_ty = _first_col(cols, ("segment_type",))
                c_rep = _first_col(cols, ("repetitions_count", "repetitions"))
                if c_pk and c_st and c_et:
                    for r in src.execute("SELECT * FROM exercise_segment_table"):
                        pk = r[c_pk]
                        if pk is None or int(pk) not in wk_rowid_to_uid:
                            continue
                        wuid = wk_rowid_to_uid[int(pk)]
                        st_ms = normalize_epoch_ms(r[c_st])
                        et_ms = normalize_epoch_ms(r[c_et])
                        if st_ms is None or et_ms is None:
                            continue
                        sc = int(r[c_ty]) if c_ty and r[c_ty] is not None else 0
                        sn = seg_map.get(str(sc), f"segment_{sc}")
                        reps = int(r[c_rep]) if c_rep and r[c_rep] is not None else None
                        suid = _hash_uid("seg", wuid, st_ms, et_ms, sc)
                        arc.execute(
                            """
                            INSERT INTO workout_segments (segment_uid, workout_uid, start_time_ms, end_time_ms, segment_type_code, segment_type_name, repetitions)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(segment_uid) DO UPDATE SET
                                segment_type_code=excluded.segment_type_code,
                                segment_type_name=excluded.segment_type_name,
                                repetitions=excluded.repetitions
                            """,
                            (suid, wuid, st_ms, et_ms, sc, sn, reps),
                        )
                        seg_cnt += 1
            counts["workout_segments"] = seg_cnt

            # 2c. Workout laps
            lap_cnt = 0
            if "exercise_lap_table" in schema and wk_rowid_to_uid:
                cols = schema["exercise_lap_table"]
                c_pk = _first_col(cols, ("parent_key", "exercise_session_id"))
                c_st = _first_col(cols, ("start_time",))
                c_et = _first_col(cols, ("end_time",))
                c_len = _first_col(cols, ("length", "lap_length"))
                if c_pk and c_st and c_et:
                    for r in src.execute("SELECT * FROM exercise_lap_table"):
                        pk = r[c_pk]
                        if pk is None or int(pk) not in wk_rowid_to_uid:
                            continue
                        wuid = wk_rowid_to_uid[int(pk)]
                        st_ms = normalize_epoch_ms(r[c_st])
                        et_ms = normalize_epoch_ms(r[c_et])
                        if st_ms is None or et_ms is None:
                            continue
                        length_m = float(r[c_len]) if c_len and r[c_len] is not None else None
                        luid = _hash_uid("lap", wuid, st_ms, et_ms)
                        arc.execute(
                            """
                            INSERT INTO workout_laps (lap_uid, workout_uid, start_time_ms, end_time_ms, length_m)
                            VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT(lap_uid) DO UPDATE SET length_m=excluded.length_m
                            """,
                            (luid, wuid, st_ms, et_ms, length_m),
                        )
                        lap_cnt += 1
            counts["workout_laps"] = lap_cnt

            # 3. Heart rate raw samples (ZERO cap! Preserve every single sample!)
            hr_cnt = 0
            if "heart_rate_record_series_table" in schema:
                scols = schema["heart_rate_record_series_table"]
                c_pk = _first_col(scols, ("parent_key",))
                c_ts = _first_col(scols, ("epoch_millis", "time"))
                c_bpm = _first_col(scols, ("beats_per_minute", "bpm"))

                parent_meta: Dict[int, Tuple[str, str, Optional[int], Optional[int]]] = {}
                if "heart_rate_record_table" in schema:
                    pcols = schema["heart_rate_record_table"]
                    p_id = _first_col(pcols, ("row_id", "id"))
                    p_uuid = _first_col(pcols, ("uuid",))
                    p_zo = _first_col(pcols, ("start_zone_offset", "zone_offset"))
                    p_mod = _first_col(pcols, ("last_modified_time", "metadata_last_modified_time"))
                    if p_id:
                        for pr in src.execute("SELECT * FROM heart_rate_record_table"):
                            pkg, _ = resolve_source(pr, pcols)
                            puid = _make_record_uid("hr_rec", _row_val(pr, p_uuid), pkg, pr[p_id])
                            zo = normalize_zone_offset_seconds(_row_val(pr, p_zo))
                            mod = normalize_epoch_ms(_row_val(pr, p_mod))
                            parent_meta[int(pr[p_id])] = (puid, pkg, zo, mod)

                if c_ts and c_bpm:
                    batch: List[Tuple[Any, ...]] = []
                    for r in src.execute("SELECT * FROM heart_rate_record_series_table"):
                        ems = normalize_epoch_ms(r[c_ts])
                        bpm_v = r[c_bpm]
                        if ems is None or bpm_v is None:
                            continue
                        bpm_i = int(round(float(bpm_v)))
                        if bpm_i <= 0 or bpm_i > 300:
                            continue
                        puid, pkg, zo, mod = ("", "", None, None)
                        if c_pk and r[c_pk] is not None and int(r[c_pk]) in parent_meta:
                            puid, pkg, zo, mod = parent_meta[int(r[c_pk])]
                        suid = _hash_uid("hr", pkg, ems)
                        batch.append((suid, puid, pkg, ems, zo, bpm_i, mod, run_id, run_id))
                        hr_cnt += 1
                        if len(batch) >= 5000:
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
                                batch,
                            )
                            batch.clear()
                    if batch:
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
                            batch,
                        )
            counts["heart_rate_samples"] = hr_cnt

            # 4. Sleep sessions & stages
            seen_sleep_uids: set[str] = set()
            sl_rowid_to_uid: Dict[int, str] = {}
            if "sleep_session_record_table" in schema:
                cols = schema["sleep_session_record_table"]
                c_id = _first_col(cols, ("row_id", "id"))
                c_uuid = _first_col(cols, ("uuid",))
                c_st = _first_col(cols, ("start_time",))
                c_et = _first_col(cols, ("end_time",))
                c_szo = _first_col(cols, ("start_zone_offset",))
                c_ezo = _first_col(cols, ("end_zone_offset",))
                c_title = _first_col(cols, ("title",))
                c_notes = _first_col(cols, ("notes",))
                c_mod = _first_col(cols, ("last_modified_time", "metadata_last_modified_time"))
                if c_st and c_et:
                    for r in src.execute("SELECT * FROM sleep_session_record_table"):
                        st_ms = normalize_epoch_ms(r[c_st])
                        et_ms = normalize_epoch_ms(r[c_et])
                        if st_ms is None or et_ms is None:
                            continue
                        pkg, dkey = resolve_source(r, cols)
                        uid = _make_record_uid("sleep_session", _row_val(r, c_uuid), pkg, st_ms, et_ms)
                        if c_id and r[c_id] is not None:
                            sl_rowid_to_uid[int(r[c_id])] = uid
                        seen_sleep_uids.add(uid)
                        span_min = round(max(0.0, (et_ms - st_ms) / 60000.0), 2)
                        szo = normalize_zone_offset_seconds(_row_val(r, c_szo))
                        ezo = normalize_zone_offset_seconds(_row_val(r, c_ezo))
                        mod_ms = normalize_epoch_ms(_row_val(r, c_mod))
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
                                pkg,
                                dkey,
                                st_ms,
                                et_ms,
                                szo,
                                ezo,
                                span_min,
                                str(_row_val(r, c_title) or ""),
                                str(_row_val(r, c_notes) or ""),
                                mod_ms,
                                run_id,
                                run_id,
                            ),
                        )
            counts["sleep_sessions"] = len(seen_sleep_uids)

            stage_cnt = 0
            for st_tbl in ("sleep_stages_table", "sleep_stage_table"):
                if st_tbl in schema and sl_rowid_to_uid:
                    cols = schema[st_tbl]
                    c_pk = _first_col(cols, ("parent_key", "sleep_session_id"))
                    c_st = _first_col(cols, ("stage_start_time", "start_time"))
                    c_et = _first_col(cols, ("stage_end_time", "end_time"))
                    c_ty = _first_col(cols, ("stage_type",))
                    if c_pk and c_st and c_et:
                        for r in src.execute(f"SELECT * FROM {_q(st_tbl)}"):
                            pk = r[c_pk]
                            if pk is None or int(pk) not in sl_rowid_to_uid:
                                continue
                            suid = sl_rowid_to_uid[int(pk)]
                            st_ms = normalize_epoch_ms(r[c_st])
                            et_ms = normalize_epoch_ms(r[c_et])
                            if st_ms is None or et_ms is None:
                                continue
                            sc = int(r[c_ty]) if c_ty and r[c_ty] is not None else 0
                            sn = sl_map.get(str(sc), f"unknown_{sc}")
                            uid = _hash_uid("slst", suid, st_ms, et_ms, sc)
                            arc.execute(
                                """
                                INSERT INTO sleep_stages (stage_uid, sleep_uid, start_time_ms, end_time_ms, stage_type_code, stage_type_name)
                                VALUES (?, ?, ?, ?, ?, ?)
                                ON CONFLICT(stage_uid) DO UPDATE SET
                                    stage_type_code=excluded.stage_type_code,
                                    stage_type_name=excluded.stage_type_name
                                """,
                                (uid, suid, st_ms, et_ms, sc, sn),
                            )
                            stage_cnt += 1
                    break
            counts["sleep_stages"] = stage_cnt

            # 5. Interval metrics
            # (table, metric_type, value_col_candidates, unit, converter)
            interval_specs = [
                ("steps_record_table", "steps", ("count",), "count", lambda v: float(v)),
                ("distance_record_table", "distance_m", ("distance",), "m", lambda v: float(v)),
                # AOSP Health Connect stores energy in calories (small cal) -> divide by 1000 for kcal
                ("active_calories_burned_record_table", "active_energy_kcal", ("energy",), "kcal", lambda v: float(v) / 1000.0),
                ("total_calories_burned_record_table", "total_energy_kcal", ("energy",), "kcal", lambda v: float(v) / 1000.0),
                ("floors_climbed_record_table", "floors_climbed", ("floors", "count"), "floors", lambda v: float(v)),
                ("elevation_gained_record_table", "elevation_gained_m", ("elevation",), "m", lambda v: float(v)),
            ]
            seen_interval_by_type: Dict[str, set[str]] = {}
            for tbl, mtype, vcols, unit, conv in interval_specs:
                seen_uids: set[str] = set()
                if tbl in schema:
                    cols = schema[tbl]
                    c_uuid = _first_col(cols, ("uuid",))
                    c_st = _first_col(cols, ("start_time",))
                    c_et = _first_col(cols, ("end_time",))
                    c_szo = _first_col(cols, ("start_zone_offset",))
                    c_ezo = _first_col(cols, ("end_zone_offset",))
                    c_val = _first_col(cols, vcols)
                    c_mod = _first_col(cols, ("last_modified_time", "metadata_last_modified_time"))
                    if c_st and c_et and c_val:
                        batch = []
                        for r in src.execute(f"SELECT * FROM {_q(tbl)}"):
                            st_ms = normalize_epoch_ms(r[c_st])
                            et_ms = normalize_epoch_ms(r[c_et])
                            raw_v = r[c_val]
                            if st_ms is None or et_ms is None or raw_v is None:
                                continue
                            val = conv(raw_v)
                            pkg, _ = resolve_source(r, cols)
                            uid = _make_record_uid(mtype, _row_val(r, c_uuid), pkg, st_ms, et_ms)
                            seen_uids.add(uid)
                            szo = normalize_zone_offset_seconds(_row_val(r, c_szo))
                            ezo = normalize_zone_offset_seconds(_row_val(r, c_ezo))
                            mod = normalize_epoch_ms(_row_val(r, c_mod))
                            batch.append((uid, mtype, pkg, st_ms, et_ms, szo, ezo, val, unit, mod, run_id, run_id))
                        if batch:
                            arc.executemany(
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
                                batch,
                            )
                seen_interval_by_type[mtype] = seen_uids
                counts[mtype] = len(seen_uids)

            # 6. Instant metrics
            def _norm_pct(v: Any) -> float:
                fv = float(v)
                return fv * 100.0 if 0.0 < fv <= 1.0 else fv

            def _norm_weight_kg(v: Any) -> float:
                fv = float(v)
                return fv / 1000.0 if fv > 500.0 else fv

            instant_specs = [
                ("resting_heart_rate_record_table", "resting_hr_bpm", ("beats_per_minute", "bpm"), "bpm", lambda v: float(v)),
                ("heart_rate_variability_rmssd_record_table", "hrv_rmssd_ms", ("heart_rate_variability_millis", "rmssd"), "ms", lambda v: float(v)),
                ("oxygen_saturation_record_table", "spo2_percent", ("percentage",), "%", _norm_pct),
                ("respiratory_rate_record_table", "respiratory_rate", ("rate",), "breaths/min", lambda v: float(v)),
                ("vo2_max_record_table", "vo2max", ("vo2_milliliters_per_minute_kilogram", "vo2_max"), "mL/kg/min", lambda v: float(v)),
                ("weight_record_table", "weight_kg", ("weight",), "kg", _norm_weight_kg),
                ("body_fat_record_table", "body_fat_percent", ("percentage",), "%", _norm_pct),
                ("lean_body_mass_record_table", "lean_body_mass_kg", ("mass",), "kg", _norm_weight_kg),
            ]
            for tbl, mtype, vcols, unit, conv in instant_specs:
                cnt = 0
                if tbl in schema:
                    cols = schema[tbl]
                    c_uuid = _first_col(cols, ("uuid",))
                    c_t = _first_col(cols, ("time", "epoch_millis"))
                    c_zo = _first_col(cols, ("zone_offset",))
                    c_val = _first_col(cols, vcols)
                    c_mod = _first_col(cols, ("last_modified_time", "metadata_last_modified_time"))
                    if c_t and c_val:
                        batch = []
                        for r in src.execute(f"SELECT * FROM {_q(tbl)}"):
                            tms = normalize_epoch_ms(r[c_t])
                            raw_v = r[c_val]
                            if tms is None or raw_v is None:
                                continue
                            val = conv(raw_v)
                            pkg, _ = resolve_source(r, cols)
                            uid = _make_record_uid(mtype, _row_val(r, c_uuid), pkg, tms)
                            zo = normalize_zone_offset_seconds(_row_val(r, c_zo))
                            mod = normalize_epoch_ms(_row_val(r, c_mod))
                            batch.append((uid, mtype, pkg, tms, zo, val, unit, mod, run_id, run_id))
                            cnt += 1
                        if batch:
                            arc.executemany(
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
                                batch,
                            )
                counts[mtype] = cnt

            # 7. Series metrics (speed, steps_cadence)
            series_specs = [
                ("speed_record_table", "speed_record_series_table", "speed_mps", ("speed",), "m/s"),
                ("steps_cadence_record_table", "steps_cadence_record_series_table", "steps_cadence_spm", ("rate",), "spm"),
            ]
            for ptbl, stbl, mtype, vcols, unit in series_specs:
                cnt = 0
                if stbl in schema:
                    scols = schema[stbl]
                    c_pk = _first_col(scols, ("parent_key",))
                    c_ts = _first_col(scols, ("epoch_millis", "time"))
                    c_val = _first_col(scols, vcols)
                    pmeta: Dict[int, Tuple[str, str, Optional[int]]] = {}
                    if ptbl in schema:
                        pcols = schema[ptbl]
                        p_id = _first_col(pcols, ("row_id", "id"))
                        p_uuid = _first_col(pcols, ("uuid",))
                        p_zo = _first_col(pcols, ("start_zone_offset", "zone_offset"))
                        if p_id:
                            for pr in src.execute(f"SELECT * FROM {_q(ptbl)}"):
                                pkg, _ = resolve_source(pr, pcols)
                                puid = _make_record_uid(mtype, _row_val(pr, p_uuid), pkg, pr[p_id])
                                zo = normalize_zone_offset_seconds(_row_val(pr, p_zo))
                                pmeta[int(pr[p_id])] = (puid, pkg, zo)
                    if c_ts and c_val:
                        batch = []
                        for r in src.execute(f"SELECT * FROM {_q(stbl)}"):
                            ems = normalize_epoch_ms(r[c_ts])
                            raw_v = r[c_val]
                            if ems is None or raw_v is None:
                                continue
                            puid, pkg, zo = ("", "", None)
                            if c_pk and r[c_pk] is not None and int(r[c_pk]) in pmeta:
                                puid, pkg, zo = pmeta[int(r[c_pk])]
                            suid = _hash_uid(mtype, pkg, ems)
                            batch.append((suid, mtype, puid, pkg, ems, zo, float(raw_v), unit, run_id, run_id))
                            cnt += 1
                            if len(batch) >= 5000:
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
                                    batch,
                                )
                                batch.clear()
                        if batch:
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
                                batch,
                            )
                counts[mtype] = cnt

            # 8. Distinguish explicit source deletion vs retention-window roll-off
            # Only flag records strictly INSIDE the incoming snapshot's [snap_min_ms, snap_max_ms] window
            # that were NOT seen in this run. Records older than snap_min_ms stay intact and unflagged!
            if snap_min_ms is not None and snap_max_ms is not None:
                if "exercise_session_record_table" in schema:
                    arc.execute(
                        "UPDATE workouts SET source_deleted_flag = 1 "
                        "WHERE start_time_ms >= ? AND end_time_ms <= ? AND last_seen_run_id < ? AND source_deleted_flag = 0",
                        (snap_min_ms, snap_max_ms, run_id),
                    )
                if "sleep_session_record_table" in schema:
                    arc.execute(
                        "UPDATE sleep_sessions SET source_deleted_flag = 1 "
                        "WHERE start_time_ms >= ? AND end_time_ms <= ? AND last_seen_run_id < ? AND source_deleted_flag = 0",
                        (snap_min_ms, snap_max_ms, run_id),
                    )

            # 9. Recompute derived aggregates for affected workouts & sleep sessions
            all_wk_uids = [r[0] for r in arc.execute("SELECT record_uid FROM workouts").fetchall()]
            _recompute_workout_aggregates(arc, all_wk_uids)
            _recompute_sleep_aggregates(arc, seen_sleep_uids)

            # 10. Finalize import run
            arc.execute(
                "UPDATE import_runs SET record_counts_json = ?, status = 'success', warning_notes = ? WHERE run_id = ?",
                (json.dumps(counts, ensure_ascii=False), "; ".join(warnings), run_id),
            )

        # Fetch cumulative archive stats
        totals = {
            "run_id": run_id,
            "snapshot_counts": counts,
            "warnings": warnings,
            "archive_workouts_total": arc.execute("SELECT COUNT(*) FROM workouts").fetchone()[0],
            "archive_hr_samples_total": arc.execute("SELECT COUNT(*) FROM heart_rate_samples").fetchone()[0],
            "archive_sleep_sessions_total": arc.execute("SELECT COUNT(*) FROM sleep_sessions").fetchone()[0],
        }
        return totals
    finally:
        src.close()
        arc.close()
