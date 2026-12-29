#!/usr/bin/env python3
"""Read-only SQLite schema & data coverage probe for Health Connect exports."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import statistics
from pathlib import Path
from typing import Any, Dict, List, Optional

from config import (
    atomic_write_json,
    atomic_write_text,
    ms_to_iso_tz,
    normalize_epoch_ms,
    now_local_iso,
)

EXCLUDED_LOCATION_KEYWORDS = ("route", "location", "gps", "latitude", "longitude")

DOMAIN_TABLES = [
    ("运动记录 (Workouts)", ["exercise_session_record_table"]),
    ("运动分段 (Exercise Segments)", ["exercise_segment_table"]),
    ("运动圈次 (Exercise Laps)", ["exercise_lap_table"]),
    ("心率原始序列 (Heart Rate Series)", ["heart_rate_record_series_table", "heart_rate_record_table"]),
    ("静息心率 (Resting HR)", ["resting_heart_rate_record_table"]),
    ("心率变异性 (HRV RMSSD)", ["heart_rate_variability_rmssd_record_table"]),
    ("睡眠会话 (Sleep Sessions)", ["sleep_session_record_table"]),
    ("睡眠分期 (Sleep Stages)", ["sleep_stages_table", "sleep_stage_table"]),
    ("步数 (Steps)", ["steps_record_table"]),
    ("距离 (Distance)", ["distance_record_table"]),
    ("活动能量 (Active Calories)", ["active_calories_burned_record_table"]),
    ("总能量消耗 (Total Calories)", ["total_calories_burned_record_table"]),
    ("血氧饱和度 (SpO2)", ["oxygen_saturation_record_table"]),
    ("呼吸频率 (Respiratory Rate)", ["respiratory_rate_record_table"]),
    ("最大摄氧量 (VO2max)", ["vo2_max_record_table"]),
    ("爬楼层数 (Floors Climbed)", ["floors_climbed_record_table"]),
    ("海拔变化 (Elevation Gained)", ["elevation_gained_record_table"]),
    ("体重 (Weight)", ["weight_record_table"]),
    ("体脂率 (Body Fat)", ["body_fat_record_table"]),
    ("瘦体重 (Lean Body Mass)", ["lean_body_mass_record_table"]),
    ("速度序列 (Speed Series)", ["speed_record_series_table", "speed_record_table"]),
    ("步频序列 (Steps Cadence Series)", ["steps_cadence_record_series_table", "steps_cadence_record_table"]),
]


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _infer_ts_precision(raw_val: Optional[int]) -> str:
    if raw_val is None or raw_val <= 0:
        return "unknown"
    if raw_val < 10**11:
        return "seconds"
    if raw_val < 10**14:
        return "milliseconds"
    if raw_val < 10**17:
        return "microseconds"
    return "nanoseconds"


def probe_sqlite_db(db_path: Path, tz_name: str = "Asia/Shanghai", is_simulation: bool = False) -> Dict[str, Any]:
    uri = f"file:{db_path.as_posix()}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        tables_rows = cur.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()

        tables_info: Dict[str, Any] = {}
        schema_sig_parts: List[str] = []
        location_tables_detected: List[str] = []
        global_min_ms: Optional[int] = None
        global_max_ms: Optional[int] = None

        for trow in tables_rows:
            tname = trow["name"]
            qt = _quote_ident(tname)
            cols = [
                {
                    "cid": r["cid"],
                    "name": r["name"],
                    "type": r["type"],
                    "notnull": bool(r["notnull"]),
                    "pk": bool(r["pk"]),
                }
                for r in cur.execute(f"PRAGMA table_info({qt})").fetchall()
            ]
            fks = [
                {
                    "id": r["id"],
                    "table": r["table"],
                    "from": r["from"],
                    "to": r["to"],
                }
                for r in cur.execute(f"PRAGMA foreign_key_list({qt})").fetchall()
            ]
            row_count = cur.execute(f"SELECT COUNT(*) FROM {qt}").fetchone()[0]
            col_names = [c["name"] for c in cols]
            schema_sig_parts.append(f"{tname}:" + ",".join(f"{c['name']}:{c['type']}" for c in cols))

            if any(k in tname.lower() for k in EXCLUDED_LOCATION_KEYWORDS) or any(
                any(k in cn.lower() for k in ("latitude", "longitude")) for cn in col_names
            ):
                location_tables_detected.append(tname)

            # Detect time range on standard timestamp columns
            ts_col = None
            for candidate in ("epoch_millis", "start_time", "time", "stage_start_time", "end_time"):
                if candidate in col_names:
                    ts_col = candidate
                    break

            min_ms = None
            max_ms = None
            ts_precision = "n/a"
            if ts_col and row_count > 0:
                qc = _quote_ident(ts_col)
                rmin, rmax = cur.execute(
                    f"SELECT MIN({qc}), MAX({qc}) FROM {qt} WHERE {qc} IS NOT NULL AND {qc} > 0"
                ).fetchone()
                if rmin is not None:
                    ts_precision = _infer_ts_precision(int(rmin))
                    min_ms = normalize_epoch_ms(rmin)
                    max_ms = normalize_epoch_ms(rmax)
                for end_candidate in ("end_time", "stage_end_time"):
                    if end_candidate in col_names and end_candidate != ts_col:
                        qec = _quote_ident(end_candidate)
                        emax = cur.execute(
                            f"SELECT MAX({qec}) FROM {qt} WHERE {qec} IS NOT NULL AND {qec} > 0"
                        ).fetchone()[0]
                        emax_ms = normalize_epoch_ms(emax)
                        if emax_ms is not None:
                            max_ms = emax_ms if max_ms is None else max(max_ms, emax_ms)
                if min_ms is not None:
                    global_min_ms = min_ms if global_min_ms is None else min(global_min_ms, min_ms)
                if max_ms is not None:
                    global_max_ms = max_ms if global_max_ms is None else max(global_max_ms, max_ms)

            tables_info[tname] = {
                "row_count": row_count,
                "columns": cols,
                "foreign_keys": fks,
                "ts_column": ts_col,
                "ts_precision": ts_precision,
                "min_ms": min_ms,
                "max_ms": max_ms,
                "min_local": ms_to_iso_tz(min_ms, tz_name),
                "max_local": ms_to_iso_tz(max_ms, tz_name),
            }

        schema_fingerprint = hashlib.sha256("\n".join(schema_sig_parts).encode("utf-8")).hexdigest()[:16]

        # Source apps
        source_apps: List[Dict[str, Any]] = []
        if "application_info_table" in tables_info:
            cols = {c["name"] for c in tables_info["application_info_table"]["columns"]}
            sel_cols = [c for c in ("row_id", "package_name", "app_name") if c in cols]
            if sel_cols:
                qcols = ", ".join(_quote_ident(c) for c in sel_cols)
                for r in cur.execute(f"SELECT {qcols} FROM application_info_table ORDER BY row_id").fetchall():
                    source_apps.append({c: r[c] for c in sel_cols})

        # Devices
        devices: List[Dict[str, Any]] = []
        if "device_info_table" in tables_info:
            cols = {c["name"] for c in tables_info["device_info_table"]["columns"]}
            sel_cols = [c for c in ("row_id", "manufacturer", "model", "device_type") if c in cols]
            if sel_cols:
                qcols = ", ".join(_quote_ident(c) for c in sel_cols)
                for r in cur.execute(f"SELECT {qcols} FROM device_info_table ORDER BY row_id").fetchall():
                    devices.append({c: r[c] for c in sel_cols})

        # Heart rate sampling interval distribution
        hr_interval_stats: Dict[str, Any] = {"available": False}
        if "heart_rate_record_series_table" in tables_info and tables_info["heart_rate_record_series_table"]["row_count"] > 1:
            hr_cols = {c["name"] for c in tables_info["heart_rate_record_series_table"]["columns"]}
            ts_c = "epoch_millis" if "epoch_millis" in hr_cols else ("time" if "time" in hr_cols else None)
            if ts_c:
                rows = cur.execute(
                    f"SELECT {_quote_ident(ts_c)} FROM heart_rate_record_series_table "
                    f"WHERE {_quote_ident(ts_c)} IS NOT NULL ORDER BY {_quote_ident(ts_c)} ASC LIMIT 200000"
                ).fetchall()
                ts_vals = [normalize_epoch_ms(r[0]) for r in rows]
                ts_vals = [v for v in ts_vals if v is not None]
                diffs_s = []
                for a, b in zip(ts_vals, ts_vals[1:]):
                    d = (b - a) / 1000.0
                    if 0 < d <= 3600:
                        diffs_s.append(d)
                if diffs_s:
                    diffs_s.sort()
                    n = len(diffs_s)
                    hr_interval_stats = {
                        "available": True,
                        "sample_count_inspected": len(ts_vals),
                        "interval_count_le_1h": n,
                        "min_s": round(diffs_s[0], 2),
                        "p10_s": round(diffs_s[int(n * 0.10)], 2),
                        "median_s": round(statistics.median(diffs_s), 2),
                        "p90_s": round(diffs_s[min(n - 1, int(n * 0.90))], 2),
                        "p99_s": round(diffs_s[min(n - 1, int(n * 0.99))], 2),
                        "max_s_le_1h": round(diffs_s[-1], 2),
                    }

        # Distinct observed enum codes
        observed_exercise_types: Dict[str, int] = {}
        if "exercise_session_record_table" in tables_info:
            ex_cols = {c["name"] for c in tables_info["exercise_session_record_table"]["columns"]}
            if "exercise_type" in ex_cols:
                for r in cur.execute(
                    "SELECT exercise_type, COUNT(*) AS cnt FROM exercise_session_record_table GROUP BY exercise_type ORDER BY cnt DESC"
                ).fetchall():
                    observed_exercise_types[str(r[0])] = int(r[1])

        observed_sleep_stages: Dict[str, int] = {}
        for st_table in ("sleep_stages_table", "sleep_stage_table"):
            if st_table in tables_info:
                st_cols = {c["name"] for c in tables_info[st_table]["columns"]}
                if "stage_type" in st_cols:
                    for r in cur.execute(
                        f"SELECT stage_type, COUNT(*) AS cnt FROM {_quote_ident(st_table)} GROUP BY stage_type ORDER BY cnt DESC"
                    ).fetchall():
                        observed_sleep_stages[str(r[0])] = int(r[1])
                    break

        # Domain coverage summary
        domain_coverage: List[Dict[str, Any]] = []
        for label, candidates in DOMAIN_TABLES:
            matched_table = None
            count = 0
            for ctable in candidates:
                if ctable in tables_info:
                    matched_table = ctable
                    count = tables_info[ctable]["row_count"]
                    if count > 0:
                        break
            status = "有数据" if count > 0 else ("表存在但无数据（源数据缺失）" if matched_table else "未在导出库中发现（源数据缺失）")
            domain_coverage.append(
                {
                    "domain": label,
                    "table": matched_table or "",
                    "row_count": count,
                    "status": status,
                }
            )

        return {
            "probed_at_local": now_local_iso(tz_name),
            "is_simulation": is_simulation,
            "schema_fingerprint": schema_fingerprint,
            "table_count": len(tables_info),
            "total_rows": sum(t["row_count"] for t in tables_info.values()),
            "global_min_ms": global_min_ms,
            "global_max_ms": global_max_ms,
            "global_min_local": ms_to_iso_tz(global_min_ms, tz_name),
            "global_max_local": ms_to_iso_tz(global_max_ms, tz_name),
            "source_apps": source_apps,
            "devices": devices,
            "hr_interval_stats": hr_interval_stats,
            "observed_exercise_types": observed_exercise_types,
            "observed_sleep_stages": observed_sleep_stages,
            "location_tables_excluded": location_tables_detected,
            "domain_coverage": domain_coverage,
            "tables": tables_info,
        }
    finally:
        conn.close()


def render_coverage_markdown(report: Dict[str, Any], enum_verified: bool = False) -> str:
    lines: List[str] = []
    lines.append("# 数据源完整性与结构检查报告 (data_coverage.md)")
    lines.append("")
    if report.get("is_simulation"):
        lines.append("> **注意：本报告来自隔离模拟测试数据，并非真实手机导出数据。**")
        lines.append("")
    lines.append(f"- 探测时间（Asia/Shanghai）：`{report.get('probed_at_local', '')}`")
    lines.append(f"- 表结构指纹（SHA-256 前 16 位）：`{report.get('schema_fingerprint', '')}`")
    lines.append(f"- 导出数据库表总数：`{report.get('table_count', 0)}`")
    lines.append(f"- 导出数据库总记录行数：`{report.get('total_rows', 0)}`")
    lines.append(f"- 数据时间覆盖范围：`{report.get('global_min_local') or '无'}` 至 `{report.get('global_max_local') or '无'}`")
    lines.append(
        f"- 运动/睡眠内部枚举核验状态：`{'已结合真实数据核验' if enum_verified else '暂定 AOSP 默认映射（待首份真实数据核验）'}`"
    )
    lines.append("")

    lines.append("## 1. 隐私保护说明")
    loc = report.get("location_tables_excluded") or []
    if loc:
        lines.append(f"- 检测到以下位置/轨迹相关表，解析器已按隐私策略**跳过提取且不上传**：`{', '.join(loc)}`")
    else:
        lines.append("- 未检测到 GPS/位置轨迹表；解析器默认禁止提取任何经纬度与运动轨迹数据。")
    lines.append("")

    lines.append("## 2. 数据来源应用与设备")
    apps = report.get("source_apps") or []
    if apps:
        lines.append("| row_id | package_name | app_name |")
        lines.append("|---:|---|---|")
        for a in apps:
            lines.append(f"| {a.get('row_id', '')} | `{a.get('package_name', '')}` | {a.get('app_name', '')} |")
    else:
        lines.append("- 未在 `application_info_table` 中发现来源应用记录。")
    lines.append("")
    devs = report.get("devices") or []
    if devs:
        lines.append("| row_id | manufacturer | model | device_type |")
        lines.append("|---:|---|---|---|")
        for d in devs:
            lines.append(
                f"| {d.get('row_id', '')} | {d.get('manufacturer', '')} | {d.get('model', '')} | {d.get('device_type', '')} |"
            )
        lines.append("")

    lines.append("## 3. 重点健康指标覆盖情况")
    lines.append("| 数据域 | 原始表名 | 原始行数 | 状态 |")
    lines.append("|---|---|---:|---|")
    for item in report.get("domain_coverage") or []:
        tbl = f"`{item['table']}`" if item["table"] else "-"
        lines.append(f"| {item['domain']} | {tbl} | {item['row_count']} | {item['status']} |")
    lines.append("")

    lines.append("## 4. 心率原始采样间隔分布（≤1小时相邻间隔）")
    hr = report.get("hr_interval_stats") or {}
    if hr.get("available"):
        lines.append(f"- 统计样本点：`{hr['sample_count_inspected']}`（有效间隔数 `{hr['interval_count_le_1h']}`）")
        lines.append(
            f"- 最小：`{hr['min_s']} s` | P10：`{hr['p10_s']} s` | 中位数：`{hr['median_s']} s` | "
            f"P90：`{hr['p90_s']} s` | P99：`{hr['p99_s']} s` | 最大(≤1h)：`{hr['max_s_le_1h']} s`"
        )
    else:
        lines.append("- 当前导出库暂无足够心率原始采样点以统计间隔分布。")
    lines.append("")

    lines.append("## 5. 实际观测到的原始枚举代码")
    ex_obs = report.get("observed_exercise_types") or {}
    lines.append(
        "- `exercise_session_record_table.exercise_type`："
        + (", ".join(f"`{k}` ({v}条)" for k, v in ex_obs.items()) if ex_obs else "无记录")
    )
    sl_obs = report.get("observed_sleep_stages") or {}
    lines.append(
        "- `sleep_stages_table.stage_type`："
        + (", ".join(f"`{k}` ({v}条)" for k, v in sl_obs.items()) if sl_obs else "无记录")
    )
    lines.append("")

    lines.append("## 6. 全部非空原始表清单")
    lines.append("| 表名 | 行数 | 时间字段 | 时间戳精度 | 最早时间 | 最新时间 |")
    lines.append("|---|---:|---|---|---|---|")
    for tname, info in sorted((report.get("tables") or {}).items()):
        if info["row_count"] > 0:
            lines.append(
                f"| `{tname}` | {info['row_count']} | `{info['ts_column'] or '-'}` | "
                f"`{info['ts_precision']}` | {info['min_local'] or '-'} | {info['max_local'] or '-'} |"
            )
    lines.append("")
    return "\n".join(lines)


def write_probe_outputs(
    report: Dict[str, Any],
    processed_dir: Path,
    cloud_dir: Path,
    enum_verified: bool = False,
) -> None:
    atomic_write_json(processed_dir / "schema_probe_latest.json", report)
    md = render_coverage_markdown(report, enum_verified=enum_verified)
    atomic_write_text(processed_dir / "schema_probe_report.md", md)
    atomic_write_text(cloud_dir / "data_coverage.md", md)
