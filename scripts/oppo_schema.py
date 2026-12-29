#!/usr/bin/env python3
"""SQLite schema for OPPO raw layer, structured domain tables, and dual-source fusion layer.

All tables live cleanly alongside existing Health Connect tables inside health_archive.sqlite
without modifying or overwriting any Health Connect raw records.
"""

from __future__ import annotations

import sqlite3

OPPO_AND_FUSION_SCHEMA_SQL = """
-- ==================== OPPO RAW & IMPORT AUDIT LAYER ====================

CREATE TABLE IF NOT EXISTS oppo_imports (
    import_id TEXT PRIMARY KEY,
    source TEXT NOT NULL DEFAULT 'oppo_health_export',
    original_filename TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    export_time TEXT NOT NULL DEFAULT '',
    imported_at TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '',
    table_count INTEGER NOT NULL DEFAULT 0,
    succeeded_tables INTEGER NOT NULL DEFAULT 0,
    failed_tables INTEGER NOT NULL DEFAULT 0,
    skipped_tables INTEGER NOT NULL DEFAULT 0,
    row_count INTEGER NOT NULL DEFAULT 0,
    date_min TEXT NOT NULL DEFAULT '',
    date_max TEXT NOT NULL DEFAULT '',
    processing_status TEXT NOT NULL,
    error_message TEXT NOT NULL DEFAULT '',
    table_report_json TEXT NOT NULL DEFAULT '{}',
    archive_path TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_oppo_imports_sha ON oppo_imports(sha256);

CREATE TABLE IF NOT EXISTS oppo_table_manifests (
    import_id TEXT NOT NULL,
    table_name TEXT NOT NULL,
    source_file TEXT NOT NULL DEFAULT '',
    columns_json TEXT NOT NULL DEFAULT '[]',
    db_total_rows INTEGER,
    csv_row_count INTEGER NOT NULL DEFAULT 0,
    parsed_row_count INTEGER NOT NULL DEFAULT 0,
    error_row_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (import_id, table_name)
);

CREATE TABLE IF NOT EXISTS oppo_parse_errors (
    error_id INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id TEXT NOT NULL,
    table_name TEXT NOT NULL,
    row_number INTEGER,
    error_type TEXT NOT NULL,
    error_message TEXT NOT NULL,
    raw_row_snippet TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oppo_parse_errors_imp ON oppo_parse_errors(import_id, table_name);

-- Versioned preservation of OPPO DBOneTimeSport raw records (excluding GPS/routes)
CREATE TABLE IF NOT EXISTS oppo_workouts (
    oppo_workout_uid TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    is_current INTEGER NOT NULL DEFAULT 1,
    row_hash TEXT NOT NULL,
    first_import_id TEXT NOT NULL,
    last_import_id TEXT NOT NULL,
    client_data_id TEXT NOT NULL DEFAULT '',
    device_category TEXT NOT NULL DEFAULT '',
    start_time_ms INTEGER NOT NULL,
    end_time_ms INTEGER NOT NULL,
    timezone_raw TEXT NOT NULL DEFAULT '',
    zone_offset_s INTEGER,
    total_duration_s REAL NOT NULL,
    active_duration_s REAL,
    sport_mode INTEGER NOT NULL,
    sport_name_raw TEXT NOT NULL DEFAULT '',
    canonical_sport_name TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'other',
    distance_m REAL,
    total_steps INTEGER,
    total_climb_m REAL,
    meta_total_calories_raw_cal REAL,
    active_energy_kcal REAL,
    static_energy_kcal REAL,
    total_energy_kcal REAL,
    avg_hr_bpm REAL,
    max_hr_bpm INTEGER,
    min_hr_bpm INTEGER,
    avg_pace_s REAL,
    best_pace_s REAL,
    avg_step_rate REAL,
    best_step_rate REAL,
    trainload REAL,
    vo2max REAL,
    aerobic_te REAL,
    recovery_time_min REAL,
    fat_burning_ratio REAL,
    sugar_consumption_ratio REAL,
    fat_burning_cal REAL,
    sugar_consumption_cal REAL,
    swim_summary_json TEXT NOT NULL DEFAULT '{}',
    run_extra_json TEXT NOT NULL DEFAULT '{}',
    meta_data_json TEXT NOT NULL DEFAULT '{}',
    extra_json TEXT NOT NULL DEFAULT '{}',
    modified_time_ms INTEGER,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (oppo_workout_uid, version)
);
CREATE INDEX IF NOT EXISTS idx_oppo_workouts_cur_start ON oppo_workouts(is_current, start_time_ms);

-- Versioned structured strength sets from DBStrengthTrainingAction.csv
CREATE TABLE IF NOT EXISTS oppo_strength_sets (
    set_uid TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    is_current INTEGER NOT NULL DEFAULT 1,
    row_hash TEXT NOT NULL,
    first_import_id TEXT NOT NULL,
    last_import_id TEXT NOT NULL,
    canonical_workout_id TEXT,
    source_workout_id TEXT NOT NULL,
    workout_start_ms INTEGER NOT NULL,
    workout_type INTEGER,
    action_id INTEGER NOT NULL,
    action_name TEXT NOT NULL,
    action_index INTEGER NOT NULL,
    set_index INTEGER NOT NULL,
    repetitions INTEGER,
    value_unit_type INTEGER,
    weight_kg REAL,
    weight_type INTEGER,
    weight_value_raw TEXT NOT NULL DEFAULT '',
    duration_s REAL,
    rest_duration_s REAL,
    is_last_set INTEGER NOT NULL DEFAULT 0,
    inter_set_rest_s REAL,
    post_last_set_s REAL,
    source TEXT NOT NULL DEFAULT 'oppo_db',
    modified_time_ms INTEGER,
    updated_at TEXT NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (set_uid, version)
);
CREATE INDEX IF NOT EXISTS idx_oppo_strength_cur_wk ON oppo_strength_sets(is_current, workout_start_ms, action_index, set_index);
CREATE INDEX IF NOT EXISTS idx_oppo_strength_canonical ON oppo_strength_sets(canonical_workout_id);

-- Structured swimming per-lap records from DBOneTimeSport.meta_data.runExtra
CREATE TABLE IF NOT EXISTS oppo_swim_laps (
    lap_uid TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    is_current INTEGER NOT NULL DEFAULT 1,
    row_hash TEXT NOT NULL,
    import_id TEXT NOT NULL,
    canonical_workout_id TEXT,
    source_workout_id TEXT NOT NULL,
    workout_start_ms INTEGER NOT NULL,
    lap_index INTEGER NOT NULL,
    pool_length_m REAL NOT NULL,
    distance_m REAL NOT NULL,
    cumulative_distance_m REAL NOT NULL,
    swim_type_code INTEGER,
    swim_type TEXT NOT NULL,
    duration_s REAL NOT NULL,
    pace_per_100m_s REAL,
    strokes INTEGER,
    swolf_calculated REAL,
    stroke_rate REAL,
    source TEXT NOT NULL DEFAULT 'oppo_db',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (lap_uid, version)
);
CREATE INDEX IF NOT EXISTS idx_oppo_swim_laps_cur ON oppo_swim_laps(is_current, workout_start_ms, lap_index);
CREATE INDEX IF NOT EXISTS idx_oppo_swim_laps_canonical ON oppo_swim_laps(canonical_workout_id);

-- Structured running dynamics & energy metrics from DBOneTimeSport.meta_data.runExtra
CREATE TABLE IF NOT EXISTS oppo_run_metrics (
    metric_uid TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    is_current INTEGER NOT NULL DEFAULT 1,
    row_hash TEXT NOT NULL,
    import_id TEXT NOT NULL,
    canonical_workout_id TEXT,
    source_workout_id TEXT NOT NULL,
    workout_start_ms INTEGER NOT NULL,
    metric_key TEXT NOT NULL,
    cn_label TEXT NOT NULL DEFAULT '',
    raw_value TEXT NOT NULL,
    raw_unit TEXT NOT NULL DEFAULT '',
    normalized_value REAL,
    normalized_unit TEXT NOT NULL DEFAULT '',
    interpretation_status TEXT NOT NULL DEFAULT 'unverified_unit',
    source TEXT NOT NULL DEFAULT 'oppo_db',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (metric_uid, version)
);
CREATE INDEX IF NOT EXISTS idx_oppo_run_metrics_cur ON oppo_run_metrics(is_current, workout_start_ms);
CREATE INDEX IF NOT EXISTS idx_oppo_run_metrics_canonical ON oppo_run_metrics(canonical_workout_id);

-- Daily training load from DBExerciseLoad.csv (raw 100x + scaled values)
CREATE TABLE IF NOT EXISTS oppo_daily_training_load (
    date TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    is_current INTEGER NOT NULL DEFAULT 1,
    row_hash TEXT NOT NULL,
    import_id TEXT NOT NULL,
    total_exercise_load_raw REAL,
    total_exercise_load REAL,
    acute_fatigue_load_raw REAL,
    acute_fatigue_load REAL,
    chronic_training_load_raw REAL,
    chronic_training_load REAL,
    reasonable_range_low_raw REAL,
    reasonable_range_low REAL,
    reasonable_range_high_raw REAL,
    reasonable_range_high REAL,
    scale_factor REAL NOT NULL DEFAULT 100.0,
    extra_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (date, version)
);
CREATE INDEX IF NOT EXISTS idx_oppo_load_cur ON oppo_daily_training_load(is_current, date);

-- OPPO vitals time-series (HRV, SpO2, breath rate, wrist temp, stress)
CREATE TABLE IF NOT EXISTS oppo_vitals_samples (
    sample_uid TEXT PRIMARY KEY,
    metric_type TEXT NOT NULL,
    source_table TEXT NOT NULL,
    time_ms INTEGER NOT NULL,
    end_time_ms INTEGER,
    local_date TEXT NOT NULL,
    raw_value TEXT NOT NULL,
    normalized_value REAL,
    unit TEXT NOT NULL DEFAULT '',
    metric_definition TEXT NOT NULL DEFAULT '',
    value_kind TEXT NOT NULL DEFAULT 'sensor_sample',
    interpretation_status TEXT NOT NULL DEFAULT 'confirmed',
    state_code TEXT NOT NULL DEFAULT '',
    state_label TEXT NOT NULL DEFAULT '',
    is_valid INTEGER NOT NULL DEFAULT 1,
    import_id TEXT NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_oppo_vitals_type_time ON oppo_vitals_samples(metric_type, time_ms);
CREATE INDEX IF NOT EXISTS idx_oppo_vitals_type_date ON oppo_vitals_samples(metric_type, local_date);

-- OPPO daily vitals summaries (DBPhysicalMentalStat, DBWristTemperatureStat, DBBreathRateStat, DBSunshineStat, etc.)
CREATE TABLE IF NOT EXISTS oppo_daily_vitals_stats (
    stat_uid TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    is_current INTEGER NOT NULL DEFAULT 1,
    row_hash TEXT NOT NULL,
    source_table TEXT NOT NULL,
    date TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    import_id TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (stat_uid, version)
);
CREATE INDEX IF NOT EXISTS idx_oppo_dvstats_cur ON oppo_daily_vitals_stats(is_current, source_table, date);

-- OPPO lifestyle samples (sedentary minutes, sunshine/light intensity minutes)
CREATE TABLE IF NOT EXISTS oppo_lifestyle_samples (
    sample_uid TEXT PRIMARY KEY,
    metric_type TEXT NOT NULL,
    source_table TEXT NOT NULL,
    start_time_ms INTEGER NOT NULL,
    end_time_ms INTEGER,
    local_date TEXT NOT NULL,
    value_real REAL,
    flag_int INTEGER,
    unit TEXT NOT NULL DEFAULT '',
    is_valid INTEGER NOT NULL DEFAULT 1,
    import_id TEXT NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_oppo_lifestyle_type_time ON oppo_lifestyle_samples(metric_type, start_time_ms);
CREATE INDEX IF NOT EXISTS idx_oppo_lifestyle_type_date ON oppo_lifestyle_samples(metric_type, local_date);

-- OPPO sleep records (daily sleep stat, sleep index, sleep pieces, OSA, snore, RR interval summary, disturb sleep summary)
CREATE TABLE IF NOT EXISTS oppo_sleep_daily (
    date TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    is_current INTEGER NOT NULL DEFAULT 1,
    row_hash TEXT NOT NULL,
    sleep_in_ms INTEGER,
    sleep_out_ms INTEGER,
    total_sleep_min REAL,
    deep_min REAL,
    light_min REAL,
    rem_min REAL,
    awake_min REAL,
    wake_count INTEGER,
    sleep_score REAL,
    avg_sleep_spo2 REAL,
    avg_sleep_hr REAL,
    min_sleep_hr REAL,
    max_sleep_hr REAL,
    basal_hrv_ms REAL,
    min_hrv_ms REAL,
    max_hrv_ms REAL,
    basal_breath_rpm REAL,
    breath_low_rpm REAL,
    breath_high_rpm REAL,
    osa_level INTEGER,
    ahi REAL,
    snore_sum_time_s REAL,
    snore_sum_num INTEGER,
    disturb_phone_use_s REAL,
    disturb_event_count INTEGER,
    rr_segment_count INTEGER,
    import_id TEXT NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (date, version)
);
CREATE INDEX IF NOT EXISTS idx_oppo_sleep_daily_cur ON oppo_sleep_daily(is_current, date);

CREATE TABLE IF NOT EXISTS oppo_sleep_pieces (
    piece_uid TEXT PRIMARY KEY,
    local_date TEXT NOT NULL,
    start_time_ms INTEGER NOT NULL,
    end_time_ms INTEGER NOT NULL,
    stage_code INTEGER NOT NULL,
    stage_name TEXT NOT NULL,
    stage_sleep_end INTEGER NOT NULL DEFAULT 0,
    import_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oppo_sleep_pieces_date ON oppo_sleep_pieces(local_date, start_time_ms);

-- OPPO ECG metadata records (no raw PII userName/birthday exported to plaintext)
CREATE TABLE IF NOT EXISTS oppo_ecg_records (
    ecg_uid TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    is_current INTEGER NOT NULL DEFAULT 1,
    row_hash TEXT NOT NULL,
    start_time_ms INTEGER NOT NULL,
    end_time_ms INTEGER NOT NULL,
    local_date TEXT NOT NULL,
    avg_heart_rate INTEGER,
    result_id INTEGER,
    result_name TEXT NOT NULL DEFAULT '',
    is_valid INTEGER NOT NULL DEFAULT 1,
    import_id TEXT NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (ecg_uid, version)
);

-- OPPO daily sport stats (DBSportDataStat)
CREATE TABLE IF NOT EXISTS oppo_daily_sport_stats (
    stat_uid TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    is_current INTEGER NOT NULL DEFAULT 1,
    row_hash TEXT NOT NULL,
    date TEXT NOT NULL,
    sport_mode INTEGER NOT NULL,
    total_steps INTEGER,
    total_distance_m REAL,
    total_calories_kcal REAL,
    total_static_cal_kcal REAL,
    total_duration_s REAL,
    total_workout_minutes REAL,
    sedentary_counts INTEGER,
    sedentary_total_duration_min REAL,
    import_id TEXT NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (stat_uid, version)
);
CREATE INDEX IF NOT EXISTS idx_oppo_sport_stats_cur ON oppo_daily_sport_stats(is_current, date, sport_mode);

-- Generic raw archive for remaining/unknown OPPO tables so zero business columns are dropped
CREATE TABLE IF NOT EXISTS oppo_raw_extra_rows (
    table_name TEXT NOT NULL,
    row_key TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    is_current INTEGER NOT NULL DEFAULT 1,
    row_hash TEXT NOT NULL,
    raw_time_ms INTEGER,
    row_json TEXT NOT NULL,
    first_import_id TEXT NOT NULL,
    last_import_id TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (table_name, row_key, version)
);
CREATE INDEX IF NOT EXISTS idx_oppo_raw_extra_cur ON oppo_raw_extra_rows(table_name, is_current);

-- ==================== DUAL-SOURCE FUSION LAYER ====================

CREATE TABLE IF NOT EXISTS canonical_workouts (
    canonical_workout_id TEXT PRIMARY KEY,
    hc_record_uid TEXT,
    oppo_workout_uid TEXT,
    match_status TEXT NOT NULL,
    match_delta_start_s REAL,
    match_delta_duration_s REAL,
    match_note TEXT NOT NULL DEFAULT '',
    local_date TEXT NOT NULL,
    start_time_ms INTEGER NOT NULL,
    end_time_ms INTEGER NOT NULL,
    start_zone_offset_s INTEGER,
    total_duration_s REAL NOT NULL,
    active_duration_s REAL,
    pause_duration_s REAL,
    canonical_exercise_type TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'other',
    hc_exercise_type_code INTEGER,
    hc_exercise_type_name TEXT NOT NULL DEFAULT '',
    oppo_sport_mode INTEGER,
    oppo_sport_name TEXT NOT NULL DEFAULT '',
    distance_m REAL,
    distance_source TEXT NOT NULL DEFAULT '',
    active_energy_kcal REAL,
    static_energy_kcal REAL,
    total_energy_kcal REAL,
    energy_source TEXT NOT NULL DEFAULT '',
    hc_energy_dedup_kcal REAL,
    oppo_active_kcal REAL,
    oppo_total_kcal REAL,
    avg_hr_bpm REAL,
    max_hr_bpm INTEGER,
    min_hr_bpm INTEGER,
    hr_sample_count INTEGER NOT NULL DEFAULT 0,
    hr_source TEXT NOT NULL DEFAULT '',
    training_load REAL,
    has_strength_sets INTEGER NOT NULL DEFAULT 0,
    has_swim_laps INTEGER NOT NULL DEFAULT 0,
    has_run_dynamics INTEGER NOT NULL DEFAULT 0,
    source_deleted_flag INTEGER NOT NULL DEFAULT 0,
    conflict_notes_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_canonical_wk_start ON canonical_workouts(start_time_ms);
CREATE INDEX IF NOT EXISTS idx_canonical_wk_hc ON canonical_workouts(hc_record_uid);
CREATE INDEX IF NOT EXISTS idx_canonical_wk_oppo ON canonical_workouts(oppo_workout_uid);

CREATE TABLE IF NOT EXISTS fusion_conflicts (
    conflict_id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT NOT NULL,
    entity_key TEXT NOT NULL,
    conflict_type TEXT NOT NULL,
    hc_value TEXT NOT NULL DEFAULT '',
    oppo_value TEXT NOT NULL DEFAULT '',
    adopted_source TEXT NOT NULL DEFAULT '',
    adopted_value TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fusion_conflicts_ent ON fusion_conflicts(entity_type, entity_key);

-- ==================== PHASE 3A: AUTO INCREMENTAL SYNC STATE ====================

CREATE TABLE IF NOT EXISTS oppo_sync_watermarks (
    table_name TEXT PRIMARY KEY,
    time_col TEXT NOT NULL DEFAULT '',
    last_ts INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    last_batch_id TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS oppo_sync_batches (
    batch_id TEXT PRIMARY KEY,
    total_chunks INTEGER NOT NULL DEFAULT 0,
    final_received INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'receiving',
    import_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    completed_at TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS oppo_sync_chunks (
    batch_id TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    total_chunks INTEGER NOT NULL DEFAULT 0,
    is_final INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    file_path TEXT NOT NULL,
    received_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'received',
    PRIMARY KEY (batch_id, chunk_index)
);
"""


def ensure_oppo_fusion_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(OPPO_AND_FUSION_SCHEMA_SQL)
