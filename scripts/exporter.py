#!/usr/bin/env python3
"""Unified dual-source exporter generating ChatGPT-friendly UTF-8 CSV and Markdown files
from health_archive.sqlite (Health Connect + OPPO raw/fusion layers).

Key guarantees:
- Single unified Google Drive/Health/ directory (zero duplicate workout reports).
- Preserves existing directory/file naming conventions for backward compatibility.
- Uses deduplicated interval metrics (fixing Health Connect workout-span + 60s double-counting).
- Enforces source priority:
  * 1s HR / speed / cadence -> Health Connect (zero downsampling)
  * Strength sets / swim laps / run dynamics / training load -> OPPO
  * Calories -> active/static/total clearly separated with source attribution
- Never exports PII (ssoid, MAC, device_unique_id, token, userName, birthday, GPS/lat/lng).
- Writes latest.md LAST.
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import statistics
import strength
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from archive_db import deduplicate_overlapping_intervals
from config import (
    atomic_write_text,
    format_zone_offset,
    ms_to_iso_tz,
    ms_to_iso_utc,
    ms_to_local_date,
    now_local_iso,
    safe_filename_part,
)


def _fmt_num(val: Any, ndigits: int = 2) -> str:
    if val is None or val == "":
        return ""
    if isinstance(val, int):
        return str(val)
    fv = float(val)
    if fv.is_integer() and ndigits == 0:
        return str(int(fv))
    return f"{fv:.{ndigits}f}".rstrip("0").rstrip(".")


def _fmt_pace(sec_per_unit: Optional[float]) -> str:
    if sec_per_unit is None or sec_per_unit <= 0:
        return ""
    total = int(round(sec_per_unit))
    return f"{total // 60}'{total % 60:02d}\""


def _to_csv(headers: List[str], rows: List[List[Any]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow(["" if v is None else v for v in row])
    return buf.getvalue()


def _load_mapped_strength_action_ids(archive_db_path: Path) -> Optional[set[str]]:
    """Load confirmed strength_action_ids from config/oppo_mappings.json if available."""
    candidates = [
        archive_db_path.parent.parent / "config" / "oppo_mappings.json",
        Path(__file__).resolve().parent.parent / "config" / "oppo_mappings.json",
    ]
    for p in candidates:
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                amap = data.get("strength_action_ids")
                if isinstance(amap, dict):
                    return {str(k) for k in amap.keys()}
            except Exception:
                continue
    return None


def _find_unmapped_strength_actions(
    conn: sqlite3.Connection,
    archive_db_path: Path,
    tz_name: str,
) -> List[Dict[str, Any]]:
    """Scan current oppo_strength_sets for action_ids not registered in oppo_mappings.json."""
    if not _table_exists(conn, "oppo_strength_sets"):
        return []
    mapped_ids = _load_mapped_strength_action_ids(archive_db_path)
    grouped: Dict[int, Dict[str, Any]] = {}
    for r in conn.execute(
        "SELECT action_id, action_name, workout_start_ms FROM oppo_strength_sets WHERE is_current = 1"
    ):
        aid = r["action_id"]
        if aid is None:
            continue
        aname = str(r["action_name"] or "")
        is_unmapped = aname.startswith("未知动作(") or (mapped_ids is not None and str(aid) not in mapped_ids)
        if not is_unmapped:
            continue
        entry = grouped.get(int(aid))
        wst = int(r["workout_start_ms"])
        if entry is None:
            entry = {
                "action_id": int(aid),
                "latest_ms": wst,
                "workouts": {wst},
                "set_count": 1,
            }
            grouped[int(aid)] = entry
        else:
            if wst > entry["latest_ms"]:
                entry["latest_ms"] = wst
            entry["workouts"].add(wst)
            entry["set_count"] += 1

    out: List[Dict[str, Any]] = []
    for entry in sorted(grouped.values(), key=lambda x: (-x["latest_ms"], x["action_id"])):
        out.append({
            "action_id": entry["action_id"],
            "latest_date": ms_to_local_date(entry["latest_ms"], tz_name),
            "workout_count": len(entry["workouts"]),
            "set_count": entry["set_count"],
        })
    return out


def _render_unmapped_strength_lines(unmapped: List[Dict[str, Any]], heading: str) -> List[str]:
    lines = [
        heading,
        "- 检测到以下未在 `config/oppo_mappings.json` (`strength_action_ids`) 注册的力量训练动作 ID，确认中文名称后可补充映射：",
        "",
        "| action_id | 最近出现日期 | 场次 | 组数 |",
        "|---:|---|---:|---:|",
    ]
    for item in unmapped:
        lines.append(
            f"| `{item['action_id']}` | `{item['latest_date']}` | {item['workout_count']} | {item['set_count']} |"
        )
    lines.append("")
    return lines


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ?", (name,)
    ).fetchone() is not None


def _distribute_interval_by_local_date(
    start_ms: int, end_ms: int, value: float, tz: ZoneInfo
) -> List[Tuple[str, float]]:
    if end_ms <= start_ms:
        d = datetime.fromtimestamp(start_ms / 1000.0, tz=timezone.utc).astimezone(tz).strftime("%Y-%m-%d")
        return [(d, value)]
    dt_start = datetime.fromtimestamp(start_ms / 1000.0, tz=timezone.utc).astimezone(tz)
    dt_end = datetime.fromtimestamp(end_ms / 1000.0, tz=timezone.utc).astimezone(tz)
    if dt_start.date() == dt_end.date():
        return [(dt_start.strftime("%Y-%m-%d"), value)]
    total_ms = end_ms - start_ms
    out: List[Tuple[str, float]] = []
    cur_date = dt_start.date()
    while cur_date <= dt_end.date():
        day_start = datetime(cur_date.year, cur_date.month, cur_date.day, tzinfo=tz)
        day_end = day_start + timedelta(days=1)
        s0 = max(start_ms, int(day_start.timestamp() * 1000))
        e0 = min(end_ms, int(day_end.timestamp() * 1000))
        if e0 > s0:
            out.append((cur_date.strftime("%Y-%m-%d"), value * ((e0 - s0) / total_ms)))
        cur_date += timedelta(days=1)
    return out


def _merge_sedentary_bouts(rows: List[sqlite3.Row], tz_name: str) -> Tuple[List[List[Any]], Dict[str, Tuple[float, int]]]:
    """Merge consecutive 60s sedentary intervals into real sedentary bouts (gap <= 120s)."""
    bouts_csv: List[List[Any]] = []
    daily_stats: Dict[str, Tuple[float, int]] = {}  # date -> (total_min, bout_count)
    by_date: Dict[str, List[Tuple[int, int]]] = defaultdict(list)
    for r in rows:
        if not r["is_valid"]:
            continue
        st = int(r["start_time_ms"])
        et = int(r["end_time_ms"] or (st + 60000))
        by_date[str(r["local_date"])].append((st, et))

    for dstr, spans in sorted(by_date.items()):
        spans.sort()
        merged: List[Tuple[int, int]] = []
        for s0, e0 in spans:
            if merged and s0 <= merged[-1][1] + 120_000:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e0))
            else:
                merged.append((s0, e0))
        tot_min = 0.0
        for idx, (ms, me) in enumerate(merged, start=1):
            dur = round(max(1.0, (me - ms) / 60000.0), 1)
            tot_min += dur
            bouts_csv.append([
                dstr,
                idx,
                ms_to_iso_tz(ms, tz_name),
                ms_to_iso_tz(me, tz_name),
                dur,
                "oppo_db",
            ])
        daily_stats[dstr] = (round(tot_min, 1), len(merged))
    return bouts_csv, daily_stats


def _build_readme_md(tz_name: str, enum_verified: bool, has_oppo: bool, is_simulation: bool = False) -> str:
    sim_banner = "\n> **注意：当前目录为模拟测试导出，非真实个人健康数据。**\n" if is_simulation else ""
    return f"""# 个人运动健康数据统一归档说明 (README.md)
{sim_banner}
本目录由自托管服务器自动融合**双数据源**并增量同步至 Google Drive，整理为面向 AI 与 Python 分析的统一 UTF-8 CSV 与 Markdown 格式（有歧义的记录单独保留，需人工核对）。

## 1. 双数据源架构与融合规则

- **数据源 A：Health Connect（自动每 2 小时增量同步）**
  - 链路：Health Connect → Health Sync 或 HealthBridge → HTTPS WebDAV → SQLite。
  - 优先负责：**逐秒运动心率**（1s 原始点，不降采样）、**跑步逐秒速度**、**跑步逐秒步频**、**全天心率**、**标准睡眠分期**、**日常步数**。
- **数据源 B：OPPO 健康（增量上传或手动导入）**
  - 链路：OPPO 健康 → 增量上传或手动导入 ZIP → 原始归档与 SQLite 融合。
  - 优先负责：**力量训练逐组明细（动作/组数/次数/休息）**、**游泳逐趟明细（泳姿/划水/时间/SWOLF）**、**跑步进阶跑姿与供能指标**、**每日训练负荷（ATL/CTL）**、**OPPO HRV**、**血氧**、**呼吸频率**、**手腕温度**、**压力**、**久坐**、**光照/日照**、**睡眠专项指标（OSA/鼾声/睡眠指数）**。
- **隐私策略**：不向明文云盘输出账号 ID (`ssoid`)、设备唯一标识/MAC、Token、姓名/生日、GPS 轨迹或经纬度。原始 ZIP 与 SQLite 在服务器本地保留，云端备份使用 `rclone crypt` 加密目录 `backup/` 中。

## 2. 统一目录结构

```text
Health/
├── README.md                     # 本说明文档
├── latest.md                     # 最近同步状态、最近5次融合运动、最近睡眠与近7天摘要（最后更新）
├── data_coverage.md              # 双数据源覆盖范围、52表解析审计、融合匹配统计与心率采样密度
├── data_dictionary.md            # 完整字段、单位、动作ID映射、热量口径与未确认单位说明
├── summary/
│   ├── daily.csv                 # 全历史每日汇总（单源权威口径，绝不重复相加）
│   ├── workouts.csv              # 全历史统一融合运动索引（一场运动仅一行）
│   ├── last_7_days.csv           # 最近 7 天每日汇总
│   ├── last_30_days.csv          # 最近 30 天每日汇总
│   ├── last_90_days.csv          # 最近 90 天每日汇总
│   ├── training_load.csv         # 每日训练负荷 / 急性疲劳 / 慢性负荷（原始100x与换算值）
│   ├── strength_summary.csv      # 力量训练汇总（动作、组数、总次数、负荷）
│   ├── swimming_summary.csv      # 游泳汇总（泳池长度、趟数、有效时长、划水、SWOLF）
│   └── running_summary.csv       # 跑步汇总（含跑姿进阶指标与供能比例）
├── workouts/
│   └── YYYY/MM/
│       ├── YYYY-MM-DD_HHMMSS_<运动类型>.md           # 统一融合单次运动报告
│       ├── YYYY-MM-DD_HHMMSS_<运动类型>.csv          # 1秒级原始心率序列（Health Connect）
│       ├── YYYY-MM-DD_HHMMSS_<运动类型>_speed.csv    # 逐秒速度（Health Connect）
│       ├── YYYY-MM-DD_HHMMSS_<运动类型>_cadence.csv  # 逐秒步频（Health Connect）
│       ├── YYYY-MM-DD_HHMMSS_<运动类型>_segments.csv # 运动分段（Health Connect）
│       ├── YYYY-MM-DD_HHMMSS_<运动类型>_sets.csv     # 力量训练逐组明细（OPPO）
│       ├── YYYY-MM-DD_HHMMSS_<运动类型>_laps.csv     # 游泳逐趟明细（OPPO）
│       └── YYYY-MM-DD_HHMMSS_<运动类型>_run_metrics.csv # 跑步进阶跑姿原始值与单位状态（OPPO）
├── heart_rate/YYYY/MM/YYYY-MM-DD.csv
├── sleep/
│   ├── YYYY-MM.csv               # Health Connect 睡眠会话
│   ├── stages/YYYY-MM.csv        # Health Connect 睡眠分期
│   ├── oppo_daily/YYYY-MM.csv    # OPPO 睡眠专项日汇总（睡眠指数/基础HRV/呼吸/OSA/鼾声/干扰）
│   └── oppo_pieces/YYYY-MM.csv   # OPPO DBSleepPiece 睡眠片段
├── vitals/
│   ├── YYYY-MM.csv               # Health Connect 点测体征（兼容原有路径）
│   ├── hrv/YYYY-MM.csv           # OPPO Watch HRV（明确区分算法口径与旧版未确认编码）
│   ├── spo2/YYYY-MM.csv          # OPPO 血氧连续采样
│   ├── respiratory_rate/YYYY-MM.csv # OPPO 呼吸频率（÷10 换算 breaths/min）
│   ├── wrist_temperature/YYYY-MM.csv # OPPO 手腕温度（÷100 换算 °C）
│   ├── stress/YYYY-MM.csv        # OPPO 30分钟压力与状态
│   └── ecg/YYYY-MM.csv           # OPPO 心电元数据（脱敏，无医学诊断）
├── lifestyle/
│   ├── sedentary/YYYY-MM.csv     # 久坐合并事件（合并连续60秒采样为实际久坐段）
│   └── sunshine/YYYY-MM.csv      # 每日日照时长与环境光照统计
├── training_load/YYYY-MM.csv     # 按月训练负荷明细
└── backup/                       # rclone crypt 加密备份（SQLite + HC 批次 + OPPO 原始 ZIP）
```

## 3. 关键口径说明（详细见 `data_dictionary.md`）

- **统一时区**：展示与自然日切分采用 `{tz_name}`，所有时序同时保留 UTC 时间戳。
- **热量去重与口径区分**：
  - 已修复 Health Connect 区间重叠重复累计问题（OPPO 同时写入全天 60 秒分段与运动整段 `TotalCaloriesBurnedRecord`，现自动去重）。
  - 明确区分 **活动热量**（`active_energy_kcal`，对应 OPPO `meta_data.totalCalories / 1000` 与去重后 HC 值）、**静息热量**（`static_energy_kcal`，对应 OPPO `runExtra.staticCal`）与 **总热量（含静息）**（`total_energy_kcal`，对应 OPPO `runExtra.totalCal`）。
- **缺失值与未确认单位**：缺失值留空 `""`，绝不填 `0`；未确认缩放倍率的跑姿原始字段同时保留 `raw_value`、`raw_unit` 与 `interpretation_status=unverified_unit`。
- **非医学诊断声明**：HRV、压力、OSA/AHI、心电记录均为消费级可穿戴设备原始记录与厂商算法估算值，不构成医学诊断。
"""


def _build_data_dictionary_md(tz_name: str) -> str:
    return f"""# 数据字典与单位换算说明 (data_dictionary.md)

> 更新时间（{tz_name}）：`{now_local_iso(tz_name)}`

## 1. 数据源优先级与融合原则

| 指标类别 | 优先来源 | 融合与去重策略 |
|---|---|---|
| 逐秒运动心率 | Health Connect | 完整保留 1 秒级原始采样；无 HC 数据时（早期历史）回退 OPPO 运动均值/极值 |
| 跑步逐秒速度 / 步频 | Health Connect | 完整保留原始时序，不降采样 |
| 力量训练逐组明细 | OPPO (`DBStrengthTrainingAction`) | 按 `workout_start_time` 与运动一对一关联；保留动作 ID 与组间/末组后休息区分 |
| 游泳逐趟明细 | OPPO (`DBOneTimeSport.meta_data.runExtra`) | 二次 JSON 解析 `swimType`/`strokeDetail`/`lapDetail`，同时校验总距离/时长/划水/SWOLF |
| 跑步进阶跑姿与供能 | OPPO (`runExtra`) | 已确认单位标准化；未确认单位保留 `raw_value` + `raw_unit` + `interpretation_status` |
| 训练负荷 | OPPO (`DBExerciseLoad` & `runExtra.trainload`) | 已验证 100 倍缩放（如 示例原始值 `24300` → `243.0`） |
| 运动热量 | 双源对照 + 区间去重 | HC 去除 60s 分段与运动整段重叠；同时呈现活动热量、静息热量、总热量（含静息） |
| 日常步数 / 日总热量 | Health Connect（单源权威去重） | 禁止将 HC 与 OPPO 同日步数/热量相加 |
| HRV / 压力 / 腕温 / 久坐 / 光照 | OPPO | 明确区分传感器采样、厂商算法估算与未验证编码；久坐合并连续分钟为实际事件段 |

## 2. 已确认的力量训练动作 ID 映射（`config/oppo_mappings.json`）

| `action_id` | 中文动作名称 | 状态 |
|---:|---|---|
| `49` | 俯卧撑 | 用户实测确认 |
| `61` | 引体向上 | 用户实测确认 |
| `29` | 深蹲 | 用户实测确认 |
| 其他未知 ID | `未知动作(action_id=XX)` | 保留原始 ID，不猜测 |

- `duration_s`：部分记录原始 `duration=0`，如实保留 `0`，**不伪造**每组精确起止时间。
- `inter_set_rest_s` 与 `post_last_set_s`：同一动作非最后一组归入 `inter_set_rest_s`（组间休息），最后一组归入 `post_last_set_s`（末组后时间），同时保留原始 `rest_duration_s`。

## 3. 热量口径与换算规则

| 字段 | 含义 | 原始来源与换算 |
|---|---|---|
| `active_energy_kcal` | 运动活动消耗（不含静息） | OPPO `meta_data.totalCalories / 1000`（原单位 `cal`），与去重后 HC `TotalCaloriesBurnedRecord` 一致 |
| `static_energy_kcal` | 运动期间基础/静息代谢消耗 | OPPO `runExtra.staticCal`（单位 `kcal`） |
| `total_energy_kcal` | 运动总热量（活动 + 静息） | OPPO `runExtra.totalCal`（单位 `kcal`）；无 OPPO 时回退去重后 HC 值 |

## 4. 跑步 `runExtra` 进阶指标单位状态

| 字段 | 中文名 | 原始单位/推测 | 换算状态 (`interpretation_status`) |
|---|---|---|---|
| `maxFrequency` | 最大步频 | `spm` | `confirmed` |
| `avgStance` | 平均触地时间 | `ms` | `confirmed` |
| `avgPower` | 平均跑步功率 | `W` | `confirmed` |
| `lactateHrm` | 乳酸阈值心率 | `bpm` | `confirmed` |
| `trainload` | 训练负荷 | `score` | `confirmed` |
| `fatBurningRatio` / `sugarConsumptionRatio` | 脂肪/糖原供能比例 | `%` | `confirmed` |
| `totalCal` / `staticCal` | 总热量/静息热量 | `kcal` | `confirmed` |
| `stride` / `maxStride` | 平均/最大步幅 | `cm_suspected` | `unverified_unit`（仅保留原始值） |
| `avgVertical` | 平均垂直振幅 | `0.1cm_or_mm_suspected` | `unverified_unit`（仅保留原始值） |
| `avgBalance` | 左右触地平衡 | `0.1pct_suspected` | `unverified_unit`（仅保留原始值） |
| `avgVerticalRatio` | 平均垂直比例 | `0.1pct_suspected` | `unverified_unit`（仅保留原始值） |
| `relativeHeight` / `cumulativeDecline` | 相对高度/累计下降 | `raw_height_unit` | `unverified_unit`（仅保留原始值） |

## 5. 日常体征与睡眠专项单位换算

| 数据表 / 指标 | 原始单位 | 标准化单位与规则 | 备注 |
|---|---|---|---|
| `DBExerciseLoad` | 100× 整数（如 `24300`） | `÷ 100` 得负荷值（`243.0`） | 同时保留原始值与换算值 |
| `DBBreathRate` | 10× 整数（如 `125`） | `÷ 10` 得 `12.5 breaths/min` | 已与 HC `respiratory_rate` 逐点交叉验证 |
| `DBWristTemperature` | 100× 整数（如 `3439`） | `÷ 100` 得 `34.39 °C` | 含 `confidence` 置信度过滤 |
| `DBPhysicalMentalStatus.value` | 整数（0=无值） | `ms`（Watch X3 HRV） | OPPO 算法 HRV，未确认严格 RMSSD/SDNN 定义，标记为 `unit_ms_formula_unconfirmed` |
| `DBHrvTable.hrv_value` | 16448..32639 压缩整数 | 仅保留 `raw_value` | 旧设备打包编码，标记为 `unverified_encoding`，绝不误标为 RMSSD |
| `DBBloodOxygenSaturation` | 整数 `%` | `%`（过滤有效区间 `50..100`） | 传感器连续采样 |
| `DBPhysicalMentalStatus.stress` | `1..100` | 压力评分 + 状态码（1放松/2正常/3中等/4偏高） | 厂商算法估算 |
| `DBSedentary` | 每行 60 秒 | 合并相邻采样（间隔 ≤120s）为实际久坐段 | 行数 = 久坐分钟数，≠ 事件次数 |
| `DBSunshineDetail` | 每分钟 `light_intensity` & `sun_bathing` | 每日汇总有效户外日照分钟与平均/峰值光照 | 过滤无效负值 |
| `DBSleepPiece.type` | `0/2/3/4` | `0=awake, 2=deep, 3=rem, 4=light` | 结合 `DBSleepDayStat`/`DBSleepIndex` 输出 |
"""


def _render_strength_section(sets: List[sqlite3.Row], rel_sets_csv: str) -> List[str]:
    lines = ["", "## 力量训练明细（OPPO 原始记录）", ""]
    total_sets = len(sets)
    total_reps = sum(int(r["repetitions"] or 0) for r in sets)
    lines.append(
        f"来源：`oppo_db`（`DBStrengthTrainingAction`）。共记录 **{total_sets} 组**、合计 **{total_reps} 次**。"
        "（原始 `duration=0` 的记录不伪造每组起止时间；组间休息与末组后时间已分开展示。）"
    )
    lines.append("")
    lines.append("| 动作 | 动作ID | 实际组数 | 逐组次数 | 合计次数 | 负重(kg) | 组间休息(s) | 末组后时间(s) |")
    lines.append("|---|---:|---:|---|---:|---|---|---|")

    by_act: Dict[int, List[sqlite3.Row]] = defaultdict(list)
    for r in sets:
        by_act[int(r["action_index"])].append(r)

    for aidx in sorted(by_act.keys()):
        grp = sorted(by_act[aidx], key=lambda x: int(x["set_index"]))
        aname = grp[0]["action_name"]
        aid = grp[0]["action_id"]
        reps_list = "、".join(str(r["repetitions"] if r["repetitions"] is not None else "-") for r in grp)
        reps_sum = sum(int(r["repetitions"] or 0) for r in grp)
        wt_vals = [r["weight_kg"] for r in grp if r["weight_kg"] is not None]
        wt_str = "、".join(_fmt_num(x, 1) for x in wt_vals) if wt_vals else "自重/未记录"
        inter_rests = [
            _fmt_num(r["inter_set_rest_s"], 0)
            for r in grp
            if not r["is_last_set"] and r["inter_set_rest_s"] is not None
        ]
        post_rests = [
            _fmt_num(r["post_last_set_s"], 0)
            for r in grp
            if r["is_last_set"] and r["post_last_set_s"] is not None
        ]
        lines.append(
            f"| {aname} | `{aid}` | {len(grp)} | {reps_list} | {reps_sum} | {wt_str} | "
            f"{'、'.join(inter_rests) if inter_rests else '-'} | {'、'.join(post_rests) if post_rests else '-'} |"
        )
    lines.append("")
    lines.append(f"- 力量训练逐组 CSV：`{rel_sets_csv}`")
    return lines


def _render_swim_section(swim_summary: Dict[str, Any], laps: List[sqlite3.Row], rel_laps_csv: str) -> List[str]:
    lines = ["", "## 游泳专项与逐趟明细（OPPO 原始记录）", ""]
    pool_m = swim_summary.get("pool_length_m")
    rec_laps = swim_summary.get("recorded_laps") or len(laps)
    act_s = swim_summary.get("recorded_active_duration_s")
    tot_strokes = swim_summary.get("recorded_strokes")
    avg_stroke = swim_summary.get("recorded_avg_stroke")
    avg_sr = swim_summary.get("recorded_avg_stroke_speed")
    avg_swolf = swim_summary.get("recorded_avg_swolf")
    calc_avg_swolf = swim_summary.get("calculated_avg_swolf")
    best_swolf = swim_summary.get("recorded_best_swolf")
    calc_best_swolf = swim_summary.get("calculated_best_swolf")
    main_style = swim_summary.get("main_swim_type") or ""
    avg_pace = swim_summary.get("avg_pace_per_100m_s") or swim_summary.get("freestyle_pace_s_per_100m")

    lines.extend([
        f"- 泳池长度：`{_fmt_num(pool_m, 0)} m` | 总趟数：`{rec_laps}` 趟 | 主要泳姿：`{main_style or '未知'}`",
        f"- 有效游泳时长：`{_fmt_num(act_s, 0)} s`（`{_fmt_num((act_s or 0)/60.0, 2)} min`） | 平均配速：`{_fmt_pace(avg_pace)} /100m`（`{_fmt_num(avg_pace, 1)} s/100m`）",
        f"- 总划水次数：`{tot_strokes}` | 平均每趟划水：`{_fmt_num(avg_stroke, 1)}` | 平均划频：`{_fmt_num(avg_sr, 1)} 次/分`",
        f"- SWOLF：记录平均 `{_fmt_num(avg_swolf, 1)}`（程序计算 `{_fmt_num(calc_avg_swolf, 2)}`） | 记录最佳 `{_fmt_num(best_swolf, 0)}`（程序计算 `{_fmt_num(calc_best_swolf, 0)}`）",
        "- 说明：逐趟缺乏精确绝对时间戳，未虚构每趟对应逐秒心率。",
        "",
        "| 趟次 | 距离(m) | 累计距离(m) | 泳姿 | 用时(s) | 配速(/100m) | 划水次数 | SWOLF(计算) | 划频(次/分) |",
        "|---:|---:|---:|---|---:|---|---:|---:|---:|",
    ])
    for lp in laps:
        lines.append(
            f"| {lp['lap_index']} | {_fmt_num(lp['distance_m'], 0)} | {_fmt_num(lp['cumulative_distance_m'], 0)} | "
            f"{lp['swim_type']} | {_fmt_num(lp['duration_s'], 0)} | {_fmt_pace(lp['pace_per_100m_s'])} | "
            f"{lp['strokes'] if lp['strokes'] is not None else '-'} | {_fmt_num(lp['swolf_calculated'], 0)} | {_fmt_num(lp['stroke_rate'], 1)} |"
        )
    lines.append("")
    lines.append(f"- 游泳逐趟 CSV：`{rel_laps_csv}`")
    return lines


def _render_run_section(run_metrics: List[sqlite3.Row], rel_run_csv: str) -> List[str]:
    lines = ["", "## 跑步进阶跑姿与供能指标（OPPO `runExtra`）", ""]
    lines.append("已确认单位字段直接展示标准值；尚未确认缩放倍率的字段严格保留原始值与 `unverified_unit` 标记。")
    lines.append("")
    lines.append("| 指标 | 原始键 | 原始值 | 原始/推测单位 | 标准值 | 解释状态 |")
    lines.append("|---|---|---|---|---|---|")
    for rm in run_metrics:
        norm_s = f"{_fmt_num(rm['normalized_value'], 2)} {rm['normalized_unit']}".strip() if rm["normalized_value"] is not None else "-"
        lines.append(
            f"| {rm['cn_label']} | `{rm['metric_key']}` | `{rm['raw_value']}` | `{rm['raw_unit']}` | {norm_s} | `{rm['interpretation_status']}` |"
        )
    lines.append("")
    lines.append(f"- 跑步进阶指标 CSV：`{rel_run_csv}`")
    return lines


def export_cloud_files(
    archive_db_path: Path,
    cloud_dir: Path,
    tz_name: str = "Asia/Shanghai",
    enum_verified: bool = False,
    stale_warning_hours: int = 48,
    last_sync_error: str = "",
    is_simulation: bool = False,
) -> Dict[str, Any]:
    """Export unified CSV and Markdown views to cloud_dir, writing latest.md LAST."""
    tz = ZoneInfo(tz_name)
    conn = sqlite3.connect(f"file:{archive_db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    try:
        has_canonical = _table_exists(conn, "canonical_workouts") and (
            conn.execute("SELECT COUNT(*) FROM canonical_workouts").fetchone()[0] > 0
        )
        has_oppo = _table_exists(conn, "oppo_imports") and (
            conn.execute("SELECT COUNT(*) FROM oppo_imports WHERE processing_status IN ('success','partial')").fetchone()[0] > 0
        )

        # 1. README.md & data_dictionary.md
        atomic_write_text(
            cloud_dir / "README.md",
            _build_readme_md(tz_name=tz_name, enum_verified=enum_verified, has_oppo=has_oppo, is_simulation=is_simulation),
        )
        atomic_write_text(cloud_dir / "data_dictionary.md", _build_data_dictionary_md(tz_name=tz_name))

        # 2. Daily raw heart rate files (Health Connect, zero downsampling)
        hr_by_date: Dict[str, List[sqlite3.Row]] = defaultdict(list)
        for r in conn.execute(
            "SELECT epoch_ms, zone_offset_s, bpm, source_package FROM heart_rate_samples ORDER BY epoch_ms ASC"
        ):
            dstr = ms_to_local_date(r["epoch_ms"], tz_name)
            hr_by_date[dstr].append(r)

        daily_hr_stats: Dict[str, Tuple[float, int, int, int]] = {}
        for dstr, rows in sorted(hr_by_date.items()):
            yyyy, mm, _ = dstr.split("-")
            hr_rows_csv = []
            bpms = []
            for r in rows:
                ems = r["epoch_ms"]
                bpm = int(r["bpm"])
                bpms.append(bpm)
                hr_rows_csv.append([
                    ms_to_iso_tz(ems, tz_name),
                    ms_to_iso_utc(ems),
                    ems,
                    format_zone_offset(r["zone_offset_s"]),
                    bpm,
                    r["source_package"],
                ])
            daily_hr_stats[dstr] = (round(sum(bpms) / len(bpms), 2), min(bpms), max(bpms), len(bpms))
            atomic_write_text(
                cloud_dir / "heart_rate" / yyyy / mm / f"{dstr}.csv",
                _to_csv(["timestamp", "timestamp_utc", "epoch_ms", "zone_offset", "heart_rate_bpm", "source_package"], hr_rows_csv),
            )

        # 3. Unified Workouts (canonical_workouts when available; fallback to HC workouts)
        workout_index_csv: List[List[Any]] = []
        strength_summary_csv: List[List[Any]] = []
        swimming_summary_csv: List[List[Any]] = []
        running_summary_csv: List[List[Any]] = []
        daily_exercise_min: Dict[str, float] = defaultdict(float)
        workout_summaries_for_latest: List[Dict[str, Any]] = []
        used_paths: set[str] = set()
        has_legacy_sets = _table_exists(conn, "strength_sets")

        if has_canonical:
            wk_records = conn.execute("SELECT * FROM canonical_workouts ORDER BY start_time_ms ASC").fetchall()
        else:
            wk_records = conn.execute("SELECT * FROM workouts ORDER BY start_time_ms ASC").fetchall()

        # Pre-load OPPO workout details for quick lookup
        oppo_wk_map: Dict[str, sqlite3.Row] = {}
        if _table_exists(conn, "oppo_workouts"):
            for ow in conn.execute("SELECT * FROM oppo_workouts WHERE is_current = 1"):
                oppo_wk_map[ow["oppo_workout_uid"]] = ow

        # Clean stale duplicate workout .md files if an HC "其他运动" got upgraded to "力量训练"
        expected_workout_files: set[Path] = set()

        for w in wk_records:
            is_canon = has_canonical
            cid = w["canonical_workout_id"] if is_canon else w["record_uid"]
            hc_uid = w["hc_record_uid"] if is_canon else w["record_uid"]
            op_uid = w["oppo_workout_uid"] if is_canon else None
            st_ms = int(w["start_time_ms"])
            et_ms = int(w["end_time_ms"])
            ex_type = w["canonical_exercise_type"] if is_canon else w["exercise_type_name"]
            category = w["category"] if is_canon else "other"
            match_status = w["match_status"] if is_canon else "hc_only"
            del_flag = int(w["source_deleted_flag"])

            dt_st = datetime.fromtimestamp(st_ms / 1000.0, tz=timezone.utc).astimezone(tz)
            yyyy, mm, dstr, tstr = dt_st.strftime("%Y"), dt_st.strftime("%m"), dt_st.strftime("%Y-%m-%d"), dt_st.strftime("%H%M%S")
            ex_label = safe_filename_part(ex_type)
            rel_base = f"workouts/{yyyy}/{mm}/{dstr}_{tstr}_{ex_label}"
            if rel_base in used_paths:
                rel_base = f"{rel_base}_{cid[-6:]}"
            used_paths.add(rel_base)

            rel_md = f"{rel_base}.md"
            rel_hr_csv = f"{rel_base}.csv"

            if not del_flag:
                daily_exercise_min[dstr] += float(w["total_duration_s"]) / 60.0

            # Raw 1s HR samples from Health Connect
            hr_wk = conn.execute(
                "SELECT epoch_ms, zone_offset_s, bpm, source_package FROM heart_rate_samples "
                "WHERE epoch_ms >= ? AND epoch_ms <= ? ORDER BY epoch_ms ASC",
                (st_ms, et_ms),
            ).fetchall()
            if hr_wk:
                hr_csv_rows = [
                    [
                        ms_to_iso_tz(r["epoch_ms"], tz_name),
                        ms_to_iso_utc(r["epoch_ms"]),
                        round((r["epoch_ms"] - st_ms) / 1000.0, 2),
                        r["bpm"],
                        format_zone_offset(r["zone_offset_s"]),
                        r["source_package"],
                    ]
                    for r in hr_wk
                ]
                p_hr = cloud_dir / rel_hr_csv
                atomic_write_text(p_hr, _to_csv(["timestamp", "timestamp_utc", "elapsed_s", "heart_rate_bpm", "zone_offset", "source_package"], hr_csv_rows))
                expected_workout_files.add(p_hr.resolve())
            else:
                rel_hr_csv = ""

            # HC segments, speed, cadence
            rel_segs = ""
            if hc_uid:
                segs = conn.execute(
                    "SELECT start_time_ms, end_time_ms, segment_type_code, segment_type_name, repetitions "
                    "FROM workout_segments WHERE workout_uid = ? ORDER BY start_time_ms ASC",
                    (hc_uid,),
                ).fetchall()
                if segs:
                    rel_segs = f"{rel_base}_segments.csv"
                    p_sg = cloud_dir / rel_segs
                    atomic_write_text(
                        p_sg,
                        _to_csv(
                            ["segment_index", "start_time", "end_time", "duration_s", "segment_type_code", "segment_type_name", "repetitions"],
                            [
                                [
                                    idx + 1, ms_to_iso_tz(sg["start_time_ms"], tz_name), ms_to_iso_tz(sg["end_time_ms"], tz_name),
                                    round((sg["end_time_ms"] - sg["start_time_ms"]) / 1000.0, 2),
                                    sg["segment_type_code"], sg["segment_type_name"],
                                    "" if sg["repetitions"] is None else sg["repetitions"],
                                ]
                                for idx, sg in enumerate(segs)
                            ],
                        ),
                    )
                    expected_workout_files.add(p_sg.resolve())

            extra_series_links: List[str] = []
            for mtype, suffix, col_label in (("speed_mps", "speed", "speed_mps"), ("steps_cadence_spm", "cadence", "cadence_spm")):
                srows = conn.execute(
                    "SELECT epoch_ms, value_real, source_package FROM series_metrics "
                    "WHERE metric_type = ? AND epoch_ms >= ? AND epoch_ms <= ? ORDER BY epoch_ms ASC",
                    (mtype, st_ms, et_ms),
                ).fetchall()
                if srows:
                    rel_s = f"{rel_base}_{suffix}.csv"
                    p_s = cloud_dir / rel_s
                    atomic_write_text(
                        p_s,
                        _to_csv(
                            ["timestamp", "timestamp_utc", "elapsed_s", col_label, "source_package"],
                            [
                                [
                                    ms_to_iso_tz(sr["epoch_ms"], tz_name),
                                    ms_to_iso_utc(sr["epoch_ms"]),
                                    round((sr["epoch_ms"] - st_ms) / 1000.0, 2),
                                    round(float(sr["value_real"]), 4),
                                    sr["source_package"],
                                ]
                                for sr in srows
                            ],
                        ),
                    )
                    expected_workout_files.add(p_s.resolve())
                    extra_series_links.append(f"`{rel_s}`")

            # OPPO Strength sets (preferred) or legacy strength_sets fallback
            rel_sets = ""
            oppo_sets: List[sqlite3.Row] = []
            if _table_exists(conn, "oppo_strength_sets"):
                oppo_sets = conn.execute(
                    "SELECT * FROM oppo_strength_sets WHERE is_current = 1 AND (canonical_workout_id = ? OR source_workout_id = ? OR workout_start_ms = ?) "
                    "ORDER BY action_index ASC, set_index ASC",
                    (cid, op_uid or "", st_ms),
                ).fetchall()
            if oppo_sets:
                rel_sets = f"{rel_base}_sets.csv"
                p_sets = cloud_dir / rel_sets
                atomic_write_text(
                    p_sets,
                    _to_csv(
                        [
                            "workout_id", "source_workout_id", "action_id", "action_name",
                            "action_index", "set_index", "repetitions", "weight_kg",
                            "duration_s", "rest_duration_s", "is_last_set",
                            "inter_set_rest_s", "post_last_set_s", "source", "updated_at",
                        ],
                        [
                            [
                                cid, r["source_workout_id"], r["action_id"], r["action_name"],
                                r["action_index"], r["set_index"], r["repetitions"], _fmt_num(r["weight_kg"], 2),
                                _fmt_num(r["duration_s"], 1), _fmt_num(r["rest_duration_s"], 0), r["is_last_set"],
                                _fmt_num(r["inter_set_rest_s"], 0), _fmt_num(r["post_last_set_s"], 0),
                                r["source"], r["updated_at"],
                            ]
                            for r in oppo_sets
                        ],
                    ),
                )
                expected_workout_files.add(p_sets.resolve())
                # Append to summary/strength_summary.csv
                act_names = list(dict.fromkeys(r["action_name"] for r in oppo_sets))
                reps_per_set = ",".join(str(r["repetitions"] or 0) for r in oppo_sets)
                strength_summary_csv.append([
                    cid, dstr, ms_to_iso_tz(st_ms, tz_name), round(float(w["total_duration_s"]) / 60.0, 2),
                    " / ".join(act_names), len(oppo_sets), sum(int(r["repetitions"] or 0) for r in oppo_sets),
                    reps_per_set,
                    _fmt_num(w["training_load"] if is_canon else None, 1),
                    _fmt_num(w["active_energy_kcal"], 1),
                    _fmt_num(w["total_energy_kcal"], 1),
                    _fmt_num(w["avg_hr_bpm"], 1),
                    "" if w["max_hr_bpm"] is None else w["max_hr_bpm"],
                    rel_md, rel_sets,
                ])

            # OPPO Swimming laps
            rel_laps = ""
            oppo_laps: List[sqlite3.Row] = []
            swim_summary: Dict[str, Any] = {}
            if op_uid and op_uid in oppo_wk_map:
                try:
                    swim_summary = json.loads(oppo_wk_map[op_uid]["swim_summary_json"] or "{}")
                except Exception:
                    swim_summary = {}
            if _table_exists(conn, "oppo_swim_laps") and op_uid:
                oppo_laps = conn.execute(
                    "SELECT * FROM oppo_swim_laps WHERE is_current = 1 AND (canonical_workout_id = ? OR source_workout_id = ?) ORDER BY lap_index ASC",
                    (cid, op_uid),
                ).fetchall()
            if oppo_laps:
                rel_laps = f"{rel_base}_laps.csv"
                p_laps = cloud_dir / rel_laps
                atomic_write_text(
                    p_laps,
                    _to_csv(
                        [
                            "workout_id", "lap_index", "pool_length_m", "distance_m",
                            "cumulative_distance_m", "swim_type_code", "swim_type",
                            "duration_s", "pace_per_100m_s", "strokes", "swolf",
                            "stroke_rate", "source",
                        ],
                        [
                            [
                                cid, lp["lap_index"], _fmt_num(lp["pool_length_m"], 0), _fmt_num(lp["distance_m"], 0),
                                _fmt_num(lp["cumulative_distance_m"], 0), lp["swim_type_code"], lp["swim_type"],
                                _fmt_num(lp["duration_s"], 1), _fmt_num(lp["pace_per_100m_s"], 2),
                                lp["strokes"], _fmt_num(lp["swolf_calculated"], 1),
                                _fmt_num(lp["stroke_rate"], 2), lp["source"],
                            ]
                            for lp in oppo_laps
                        ],
                    ),
                )
                expected_workout_files.add(p_laps.resolve())
                swimming_summary_csv.append([
                    cid, dstr, ms_to_iso_tz(st_ms, tz_name),
                    _fmt_num(swim_summary.get("pool_length_m"), 0),
                    _fmt_num(w["distance_m"], 0),
                    swim_summary.get("recorded_laps") or len(oppo_laps),
                    round(float(w["total_duration_s"]), 1),
                    _fmt_num(swim_summary.get("recorded_active_duration_s"), 1),
                    _fmt_num(swim_summary.get("avg_pace_per_100m_s"), 2),
                    swim_summary.get("main_swim_type") or "",
                    swim_summary.get("recorded_strokes") or "",
                    _fmt_num(swim_summary.get("recorded_avg_stroke"), 1),
                    _fmt_num(swim_summary.get("recorded_avg_stroke_speed"), 1),
                    _fmt_num(swim_summary.get("recorded_avg_swolf"), 1),
                    _fmt_num(swim_summary.get("recorded_best_swolf"), 0),
                    _fmt_num(swim_summary.get("calculated_best_swolf"), 0),
                    _fmt_num(w["avg_hr_bpm"], 1),
                    "" if w["max_hr_bpm"] is None else w["max_hr_bpm"],
                    _fmt_num(w["training_load"] if is_canon else None, 1),
                    _fmt_num(w["total_energy_kcal"], 1),
                    rel_md, rel_laps,
                ])

            # OPPO Running dynamics
            rel_run_m = ""
            run_metrics: List[sqlite3.Row] = []
            if _table_exists(conn, "oppo_run_metrics") and op_uid and category == "running":
                run_metrics = conn.execute(
                    "SELECT * FROM oppo_run_metrics WHERE is_current = 1 AND (canonical_workout_id = ? OR source_workout_id = ?) ORDER BY metric_key ASC",
                    (cid, op_uid),
                ).fetchall()
            if run_metrics:
                rel_run_m = f"{rel_base}_run_metrics.csv"
                p_rm = cloud_dir / rel_run_m
                atomic_write_text(
                    p_rm,
                    _to_csv(
                        ["workout_id", "metric_key", "cn_label", "raw_value", "raw_unit", "normalized_value", "normalized_unit", "interpretation_status", "source"],
                        [
                            [
                                cid, rm["metric_key"], rm["cn_label"], rm["raw_value"], rm["raw_unit"],
                                _fmt_num(rm["normalized_value"], 4), rm["normalized_unit"],
                                rm["interpretation_status"], rm["source"],
                            ]
                            for rm in run_metrics
                        ],
                    ),
                )
                expected_workout_files.add(p_rm.resolve())
                rm_map = {rm["metric_key"]: rm["raw_value"] for rm in run_metrics}
                running_summary_csv.append([
                    cid, dstr, ms_to_iso_tz(st_ms, tz_name),
                    round(float(w["total_duration_s"]) / 60.0, 2),
                    _fmt_num(w["distance_m"], 1),
                    _fmt_num(w["avg_hr_bpm"], 1),
                    "" if w["max_hr_bpm"] is None else w["max_hr_bpm"],
                    rm_map.get("stride", ""), rm_map.get("maxStride", ""),
                    rm_map.get("maxFrequency", ""), rm_map.get("avgStance", ""),
                    rm_map.get("avgVertical", ""), rm_map.get("avgBalance", ""),
                    rm_map.get("avgVerticalRatio", ""), rm_map.get("avgPower", ""),
                    rm_map.get("lactateHrm", ""), rm_map.get("trainload", ""),
                    rm_map.get("fatBurningRatio", ""), rm_map.get("sugarConsumptionRatio", ""),
                    rm_map.get("totalCal", ""), rm_map.get("staticCal", ""),
                    rel_md, rel_run_m,
                ])

            # Build single unified Markdown report for this canonical workout
            tot_min = round(float(w["total_duration_s"]) / 60.0, 2)
            act_min = round(float(w["active_duration_s"]) / 60.0, 2) if w["active_duration_s"] is not None else ""
            pause_min = round(float(w["pause_duration_s"]) / 60.0, 2) if w["pause_duration_s"] is not None else ""
            t_load = w["training_load"] if is_canon else None
            stat_kcal = w["static_energy_kcal"] if is_canon else None
            e_src = w["energy_source"] if is_canon else "health_connect_dedup"
            hr_src = w["hr_source"] if is_canon else "health_connect_1s"

            sources_label = []
            if hc_uid:
                sources_label.append(f"Health Connect (`{hc_uid}`)")
            if op_uid:
                sources_label.append(f"OPPO (`{op_uid}`)")

            md_lines = [
                f"# 运动记录：{dstr} {dt_st.strftime('%H:%M:%S')} {ex_type}",
                "",
                "## 基本信息（双源统一融合）",
                f"- 统一运动 ID：`{cid}`",
                f"- 匹配状态：`{match_status}` | 数据来源：{' + '.join(sources_label)}",
                f"- 运动类型：`{ex_type}`",
                f"- 开始时间（{tz_name}）：`{ms_to_iso_tz(st_ms, tz_name)}`（UTC：`{ms_to_iso_utc(st_ms)}`）",
                f"- 结束时间（{tz_name}）：`{ms_to_iso_tz(et_ms, tz_name)}`（UTC：`{ms_to_iso_utc(et_ms)}`）",
                f"- 总持续时间：`{tot_min} min`（`{round(float(w['total_duration_s']), 1)} s`）",
                f"- 有效运动时间：`{act_min} min`" if act_min != "" else "- 有效运动时间：源数据缺失",
                f"- 暂停/休息时间：`{pause_min} min`" if pause_min != "" else "- 暂停/休息时间：源数据缺失",
                "",
                "## 核心指标",
                f"- 距离：`{_fmt_num(w['distance_m'], 2)} m`" if w["distance_m"] is not None else "- 距离：源数据缺失",
                f"- 活动热量：`{_fmt_num(w['active_energy_kcal'], 1)} kcal`" if w["active_energy_kcal"] is not None else "- 活动热量：源数据缺失",
                f"- 静息热量：`{_fmt_num(stat_kcal, 1)} kcal`" if stat_kcal is not None else "- 静息热量：源数据未提供",
                f"- 总热量（含静息）：`{_fmt_num(w['total_energy_kcal'], 1)} kcal`（来源：`{e_src}`）" if w["total_energy_kcal"] is not None else "- 总热量：源数据缺失",
                f"- 训练负荷：`{_fmt_num(t_load, 1)}`" if t_load is not None else "- 训练负荷：源数据未提供",
                f"- 平均心率：`{_fmt_num(w['avg_hr_bpm'], 1)} bpm`（来源：`{hr_src}`）" if w["avg_hr_bpm"] is not None else "- 平均心率：源数据缺失",
                f"- 最大心率：`{w['max_hr_bpm']} bpm`" if w["max_hr_bpm"] is not None else "- 最大心率：源数据缺失",
                f"- 最低心率：`{w['min_hr_bpm']} bpm`" if w["min_hr_bpm"] is not None else "- 最低心率：源数据缺失",
                f"- 原始心率采样点数：`{w['hr_sample_count']}`",
            ]

            if oppo_sets:
                md_lines.extend(_render_strength_section(oppo_sets, rel_sets))
            elif has_legacy_sets and hc_uid:
                leg_sets = conn.execute("SELECT * FROM strength_sets WHERE workout_id=? ORDER BY exercise_index,set_index", (hc_uid,)).fetchall()
                if leg_sets:
                    rel_sets = f"{rel_base}_sets.csv"
                    p_ls = cloud_dir / rel_sets
                    atomic_write_text(p_ls, _to_csv(strength.FIELDS, [[r[k] for k in strength.FIELDS] for r in leg_sets]))
                    expected_workout_files.add(p_ls.resolve())
                    md_lines.extend(strength.render(leg_sets, rel_sets))

            if oppo_laps:
                md_lines.extend(_render_swim_section(swim_summary, oppo_laps, rel_laps))

            if run_metrics:
                md_lines.extend(_render_run_section(run_metrics, rel_run_m))

            md_lines.extend(["", "## 关联原始时间序列文件"])
            if rel_hr_csv:
                md_lines.append(f"- 原始 1 秒级心率序列：`{rel_hr_csv}`")
            else:
                md_lines.append("- 原始 1 秒级心率序列：无（仅 OPPO 摘要数据）")
            if rel_segs:
                md_lines.append(f"- 分段记录：`{rel_segs}`")
            for link in extra_series_links:
                md_lines.append(f"- 附加时间序列：{link}")
            if rel_sets:
                md_lines.append(f"- 力量训练逐组明细：`{rel_sets}`")
            if rel_laps:
                md_lines.append(f"- 游泳逐趟明细：`{rel_laps}`")
            if rel_run_m:
                md_lines.append(f"- 跑步进阶跑姿指标：`{rel_run_m}`")
            md_lines.append("")

            p_md = cloud_dir / rel_md
            atomic_write_text(p_md, "\n".join(md_lines))
            expected_workout_files.add(p_md.resolve())

            workout_index_csv.append([
                cid,
                hc_uid or "",
                op_uid or "",
                match_status,
                ex_type,
                category,
                ms_to_iso_tz(st_ms, tz_name),
                ms_to_iso_tz(et_ms, tz_name),
                ms_to_iso_utc(st_ms),
                ms_to_iso_utc(et_ms),
                tot_min,
                act_min,
                pause_min,
                _fmt_num(w["distance_m"], 2),
                _fmt_num(w["active_energy_kcal"], 1),
                _fmt_num(stat_kcal, 1),
                _fmt_num(w["total_energy_kcal"], 1),
                e_src,
                _fmt_num(w["avg_hr_bpm"], 1),
                "" if w["max_hr_bpm"] is None else w["max_hr_bpm"],
                "" if w["min_hr_bpm"] is None else w["min_hr_bpm"],
                w["hr_sample_count"],
                hr_src,
                _fmt_num(t_load, 1),
                rel_md,
                rel_hr_csv,
                rel_sets,
                rel_laps,
                rel_run_m,
                del_flag,
            ])
            workout_summaries_for_latest.append({
                "date": dstr,
                "start_local": ms_to_iso_tz(st_ms, tz_name),
                "type": ex_type,
                "duration_min": tot_min,
                "distance_m": w["distance_m"],
                "total_kcal": w["total_energy_kcal"],
                "training_load": t_load,
                "avg_hr": w["avg_hr_bpm"],
                "max_hr": w["max_hr_bpm"],
                "hr_samples": w["hr_sample_count"],
                "rel_md": rel_md,
                "rel_hr_csv": rel_hr_csv,
            })

        # Remove superseded local workout files (e.g. old 其他运动.md replaced by unified 力量训练.md)
        wk_root = cloud_dir / "workouts"
        if wk_root.exists():
            for existing_f in wk_root.rglob("*"):
                if existing_f.is_file() and existing_f.resolve() not in expected_workout_files:
                    existing_f.unlink(missing_ok=True)

        atomic_write_text(
            cloud_dir / "summary" / "workouts.csv",
            _to_csv(
                [
                    "canonical_workout_id", "hc_record_uid", "oppo_workout_uid", "match_status",
                    "exercise_type", "category", "start_time", "end_time",
                    "start_time_utc", "end_time_utc", "total_duration_min", "active_duration_min",
                    "pause_duration_min", "distance_m", "active_energy_kcal", "static_energy_kcal",
                    "total_energy_kcal", "energy_source", "avg_hr_bpm", "max_hr_bpm", "min_hr_bpm",
                    "hr_sample_count", "hr_source", "training_load",
                    "detail_md_path", "detail_hr_csv_path", "detail_sets_csv_path",
                    "detail_laps_csv_path", "detail_run_metrics_csv_path", "source_deleted_flag",
                ],
                workout_index_csv,
            ),
        )
        atomic_write_text(
            cloud_dir / "summary" / "strength_summary.csv",
            _to_csv(
                [
                    "canonical_workout_id", "date", "start_time", "duration_min", "actions",
                    "total_sets", "total_repetitions", "reps_per_set", "training_load",
                    "active_energy_kcal", "total_energy_kcal", "avg_hr_bpm", "max_hr_bpm",
                    "detail_md_path", "detail_sets_csv_path",
                ],
                strength_summary_csv,
            ),
        )
        atomic_write_text(
            cloud_dir / "summary" / "swimming_summary.csv",
            _to_csv(
                [
                    "canonical_workout_id", "date", "start_time", "pool_length_m", "distance_m",
                    "laps", "total_duration_s", "active_duration_s", "avg_pace_per_100m_s",
                    "main_swim_type", "total_strokes", "avg_strokes_per_lap", "avg_stroke_speed",
                    "recorded_avg_swolf", "recorded_best_swolf", "calculated_best_swolf",
                    "avg_hr_bpm", "max_hr_bpm", "training_load", "total_energy_kcal",
                    "detail_md_path", "detail_laps_csv_path",
                ],
                swimming_summary_csv,
            ),
        )
        atomic_write_text(
            cloud_dir / "summary" / "running_summary.csv",
            _to_csv(
                [
                    "canonical_workout_id", "date", "start_time", "duration_min", "distance_m",
                    "avg_hr_bpm", "max_hr_bpm", "stride_raw", "maxStride_raw", "maxFrequency_spm",
                    "avgStance_ms", "avgVertical_raw", "avgBalance_raw", "avgVerticalRatio_raw",
                    "avgPower_W", "lactateHrm_bpm", "trainload", "fatBurningRatio_pct",
                    "sugarConsumptionRatio_pct", "totalCal_kcal", "staticCal_kcal",
                    "detail_md_path", "detail_run_metrics_csv_path",
                ],
                running_summary_csv,
            ),
        )

        # 4. Sleep (Health Connect preserved + OPPO sleep daily & pieces)
        sleep_rows = conn.execute("SELECT * FROM sleep_sessions ORDER BY end_time_ms ASC").fetchall()
        sleep_by_ym: Dict[str, List[List[Any]]] = defaultdict(list)
        stages_by_ym: Dict[str, List[List[Any]]] = defaultdict(list)
        daily_sleep: Dict[str, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
        hc_sleep_by_date: Dict[str, Dict[str, Any]] = {}

        for sl in sleep_rows:
            suid = sl["record_uid"]
            st_ms, et_ms = sl["start_time_ms"], sl["end_time_ms"]
            wake_date = ms_to_local_date(et_ms, tz_name)
            ym = wake_date[:7]
            asleep_m = sl["asleep_min"] if sl["asleep_min"] is not None else sl["total_span_min"]
            sleep_by_ym[ym].append([
                suid, wake_date, ms_to_iso_tz(st_ms, tz_name), ms_to_iso_tz(et_ms, tz_name),
                ms_to_iso_utc(st_ms), ms_to_iso_utc(et_ms),
                _fmt_num(sl["total_span_min"], 2), _fmt_num(asleep_m, 2),
                _fmt_num(sl["deep_min"], 2), _fmt_num(sl["light_min"], 2),
                _fmt_num(sl["rem_min"], 2), _fmt_num(sl["awake_min"], 2),
                _fmt_num(sl["out_of_bed_min"], 2), sl["source_package"],
            ])
            if not sl["source_deleted_flag"]:
                daily_sleep[wake_date]["sleep_duration_min"] += float(asleep_m or 0.0)
                for dk, sk in (("deep_sleep_min", "deep_min"), ("light_sleep_min", "light_min"), ("rem_sleep_min", "rem_min"), ("awake_min", "awake_min")):
                    if sl[sk] is not None:
                        daily_sleep[wake_date][dk] += float(sl[sk])

                if asleep_m is not None and float(asleep_m) > 0.0:
                    is_main = float(asleep_m) >= 120.0
                    sl_item = {
                        "wake_date": wake_date,
                        "start_local": ms_to_iso_tz(st_ms, tz_name),
                        "end_local": ms_to_iso_tz(et_ms, tz_name),
                        "asleep_min": float(asleep_m),
                        "deep_min": sl["deep_min"],
                        "light_min": sl["light_min"],
                        "rem_min": sl["rem_min"],
                        "awake_min": sl["awake_min"],
                        "source": "Health Connect",
                        "is_main": is_main,
                    }
                    prev = hc_sleep_by_date.get(wake_date)
                    if prev is None or is_main or not prev["is_main"]:
                        hc_sleep_by_date[wake_date] = sl_item

            for sr in conn.execute("SELECT start_time_ms, end_time_ms, stage_type_code, stage_type_name FROM sleep_stages WHERE sleep_uid = ? ORDER BY start_time_ms ASC", (suid,)):
                stages_by_ym[ym].append([
                    suid, wake_date, ms_to_iso_tz(sr["start_time_ms"], tz_name), ms_to_iso_tz(sr["end_time_ms"], tz_name),
                    round((sr["end_time_ms"] - sr["start_time_ms"]) / 60000.0, 2), sr["stage_type_code"], sr["stage_type_name"],
                ])

        for ym, rows in sorted(sleep_by_ym.items()):
            atomic_write_text(
                cloud_dir / "sleep" / f"{ym}.csv",
                _to_csv(["sleep_uid", "wake_date", "start_time", "end_time", "start_time_utc", "end_time_utc", "total_span_min", "sleep_duration_min", "deep_sleep_min", "light_sleep_min", "rem_sleep_min", "awake_min", "out_of_bed_min", "source_package"], rows),
            )
        for ym, rows in sorted(stages_by_ym.items()):
            atomic_write_text(
                cloud_dir / "sleep" / "stages" / f"{ym}.csv",
                _to_csv(["sleep_uid", "wake_date", "stage_start_time", "stage_end_time", "duration_min", "stage_type_code", "stage_type_name"], rows),
            )

        oppo_sleep_by_date: Dict[str, sqlite3.Row] = {}
        if _table_exists(conn, "oppo_sleep_daily"):
            os_by_ym: Dict[str, List[List[Any]]] = defaultdict(list)
            for r in conn.execute("SELECT * FROM oppo_sleep_daily WHERE is_current = 1 ORDER BY date ASC"):
                dstr = r["date"]
                oppo_sleep_by_date[dstr] = r
                os_by_ym[dstr[:7]].append([
                    dstr, ms_to_iso_tz(r["sleep_in_ms"], tz_name), ms_to_iso_tz(r["sleep_out_ms"], tz_name),
                    _fmt_num(r["total_sleep_min"], 1), _fmt_num(r["deep_min"], 1), _fmt_num(r["light_min"], 1),
                    _fmt_num(r["rem_min"], 1), _fmt_num(r["awake_min"], 1), "" if r["wake_count"] is None else r["wake_count"],
                    _fmt_num(r["sleep_score"], 1), _fmt_num(r["avg_sleep_spo2"], 1), _fmt_num(r["avg_sleep_hr"], 1),
                    _fmt_num(r["basal_hrv_ms"], 1), _fmt_num(r["basal_breath_rpm"], 2),
                    "" if r["osa_level"] is None else r["osa_level"], _fmt_num(r["ahi"], 3),
                    _fmt_num(r["snore_sum_time_s"], 1), "" if r["snore_sum_num"] is None else r["snore_sum_num"],
                    _fmt_num(r["disturb_phone_use_s"], 1), "" if r["disturb_event_count"] is None else r["disturb_event_count"],
                    "" if r["rr_segment_count"] is None else r["rr_segment_count"],
                ])
            for ym, rows in sorted(os_by_ym.items()):
                atomic_write_text(
                    cloud_dir / "sleep" / "oppo_daily" / f"{ym}.csv",
                    _to_csv([
                        "date", "sleep_in_time", "sleep_out_time", "total_sleep_min", "deep_min", "light_min", "rem_min", "awake_min",
                        "wake_count", "sleep_score", "avg_sleep_spo2", "avg_sleep_hr", "basal_hrv_ms", "basal_breath_rpm",
                        "osa_level", "ahi", "snore_sum_time_s", "snore_sum_num", "disturb_phone_use_s", "disturb_event_count", "rr_segment_count",
                    ], rows),
                )
        if _table_exists(conn, "oppo_sleep_pieces"):
            op_by_ym: Dict[str, List[List[Any]]] = defaultdict(list)
            for r in conn.execute("SELECT * FROM oppo_sleep_pieces ORDER BY start_time_ms ASC"):
                op_by_ym[r["local_date"][:7]].append([
                    r["local_date"], ms_to_iso_tz(r["start_time_ms"], tz_name), ms_to_iso_tz(r["end_time_ms"], tz_name),
                    round((r["end_time_ms"] - r["start_time_ms"]) / 60000.0, 2), r["stage_code"], r["stage_name"], r["stage_sleep_end"],
                ])
            for ym, rows in sorted(op_by_ym.items()):
                atomic_write_text(
                    cloud_dir / "sleep" / "oppo_pieces" / f"{ym}.csv",
                    _to_csv(["date", "start_time", "end_time", "duration_min", "stage_code", "stage_name", "stage_sleep_end"], rows),
                )

        # 5. Vitals (legacy HC YYYY-MM.csv + structured OPPO subdirs)
        vitals_by_ym: Dict[str, List[List[Any]]] = defaultdict(list)
        daily_instant: Dict[str, Dict[str, List[float]]] = defaultdict(lambda: defaultdict(list))
        for r in conn.execute("SELECT metric_type, time_ms, zone_offset_s, value_real, unit, source_package FROM instant_metrics WHERE source_deleted_flag = 0 ORDER BY time_ms ASC"):
            dstr = ms_to_local_date(r["time_ms"], tz_name)
            vitals_by_ym[dstr[:7]].append([
                ms_to_iso_tz(r["time_ms"], tz_name), ms_to_iso_utc(r["time_ms"]),
                format_zone_offset(r["zone_offset_s"]), r["metric_type"], _fmt_num(r["value_real"], 3), r["unit"], r["source_package"],
            ])
            daily_instant[dstr][r["metric_type"]].append(float(r["value_real"]))
        for ym, rows in sorted(vitals_by_ym.items()):
            atomic_write_text(
                cloud_dir / "vitals" / f"{ym}.csv",
                _to_csv(["timestamp", "timestamp_utc", "zone_offset", "metric_type", "value", "unit", "source_package"], rows),
            )

        daily_oppo_vitals: Dict[str, Dict[str, List[float]]] = defaultdict(lambda: defaultdict(list))
        if _table_exists(conn, "oppo_vitals_samples"):
            v_subdirs = {
                "hrv_oppo_ms": ("hrv", "hrv"),
                "hrv_legacy_raw": ("hrv", "hrv"),
                "spo2_percent": ("spo2", "spo2"),
                "respiratory_rate_rpm": ("respiratory_rate", "respiratory_rate"),
                "wrist_temperature_c": ("wrist_temperature", "wrist_temperature"),
                "stress_score": ("stress", "stress"),
            }
            buckets_ym: Dict[Tuple[str, str], List[List[Any]]] = defaultdict(list)
            for r in conn.execute("SELECT * FROM oppo_vitals_samples ORDER BY time_ms ASC"):
                mtype = r["metric_type"]
                if mtype not in v_subdirs:
                    continue
                sub, _ = v_subdirs[mtype]
                dstr = r["local_date"]
                buckets_ym[(sub, dstr[:7])].append([
                    ms_to_iso_tz(r["time_ms"], tz_name), ms_to_iso_utc(r["time_ms"]),
                    dstr, mtype, r["raw_value"], _fmt_num(r["normalized_value"], 2),
                    r["unit"], r["metric_definition"], r["value_kind"], r["interpretation_status"],
                    r["state_code"], r["state_label"], r["is_valid"], r["source_table"],
                ])
                if r["is_valid"] and r["normalized_value"] is not None:
                    daily_oppo_vitals[dstr][mtype].append(float(r["normalized_value"]))

            for (sub, ym), rows in sorted(buckets_ym.items()):
                atomic_write_text(
                    cloud_dir / "vitals" / sub / f"{ym}.csv",
                    _to_csv([
                        "timestamp", "timestamp_utc", "date", "metric_type", "raw_value", "normalized_value",
                        "unit", "metric_definition", "value_kind", "interpretation_status",
                        "state_code", "state_label", "is_valid", "source_table",
                    ], rows),
                )

        if _table_exists(conn, "oppo_ecg_records"):
            ecg_by_ym: Dict[str, List[List[Any]]] = defaultdict(list)
            for r in conn.execute("SELECT * FROM oppo_ecg_records WHERE is_current = 1 ORDER BY start_time_ms ASC"):
                ecg_by_ym[r["local_date"][:7]].append([
                    r["local_date"], ms_to_iso_tz(r["start_time_ms"], tz_name), ms_to_iso_tz(r["end_time_ms"], tz_name),
                    "" if r["avg_heart_rate"] is None else r["avg_heart_rate"], r["result_id"], r["result_name"], r["is_valid"], "non_diagnostic_device_record",
                ])
            for ym, rows in sorted(ecg_by_ym.items()):
                atomic_write_text(
                    cloud_dir / "vitals" / "ecg" / f"{ym}.csv",
                    _to_csv(["date", "start_time", "end_time", "avg_heart_rate_bpm", "result_id", "result_name", "is_valid", "note"], rows),
                )

        # 6. Lifestyle (Sedentary merged bouts + Sunshine daily & light stats)
        daily_sedentary: Dict[str, Tuple[float, int]] = {}
        daily_sunshine: Dict[str, Tuple[float, float, int]] = {}  # date -> (sun_min, max_lux, samples)
        if _table_exists(conn, "oppo_lifestyle_samples"):
            sed_rows = conn.execute("SELECT * FROM oppo_lifestyle_samples WHERE metric_type = 'sedentary_minute' ORDER BY start_time_ms ASC").fetchall()
            if sed_rows:
                bouts_csv, daily_sedentary = _merge_sedentary_bouts(sed_rows, tz_name)
                sed_by_ym: Dict[str, List[List[Any]]] = defaultdict(list)
                for br in bouts_csv:
                    sed_by_ym[br[0][:7]].append(br)
                for ym, rows in sorted(sed_by_ym.items()):
                    atomic_write_text(
                        cloud_dir / "lifestyle" / "sedentary" / f"{ym}.csv",
                        _to_csv(["date", "bout_index", "start_time", "end_time", "duration_min", "source"], rows),
                    )
            sun_rows = conn.execute("SELECT local_date, value_real, flag_int, is_valid FROM oppo_lifestyle_samples WHERE metric_type = 'light_intensity_lux'").fetchall()
            if sun_rows:
                sun_agg: Dict[str, List[float]] = defaultdict(list)
                sun_bath: Dict[str, int] = defaultdict(int)
                for r in sun_rows:
                    if not r["is_valid"]:
                        continue
                    d = r["local_date"]
                    if r["value_real"] is not None:
                        sun_agg[d].append(float(r["value_real"]))
                    if r["flag_int"]:
                        sun_bath[d] += 1
                sun_by_ym: Dict[str, List[List[Any]]] = defaultdict(list)
                for d in sorted(sun_agg.keys()):
                    vals = sun_agg[d]
                    sb_min = float(sun_bath.get(d, 0))
                    mx = max(vals) if vals else 0.0
                    avg_l = round(sum(vals) / len(vals), 1) if vals else 0.0
                    daily_sunshine[d] = (sb_min, mx, len(vals))
                    sun_by_ym[d[:7]].append([d, sb_min, avg_l, round(mx, 1), len(vals), "oppo_db"])
                for ym, rows in sorted(sun_by_ym.items()):
                    atomic_write_text(
                        cloud_dir / "lifestyle" / "sunshine" / f"{ym}.csv",
                        _to_csv(["date", "sunbathing_min", "avg_light_intensity_lux", "max_light_intensity_lux", "sample_minutes", "source"], rows),
                    )

        # 7. Training load (summary/training_load.csv + training_load/YYYY-MM.csv)
        daily_load_map: Dict[str, sqlite3.Row] = {}
        load_all_csv: List[List[Any]] = []
        load_by_ym: Dict[str, List[List[Any]]] = defaultdict(list)
        if _table_exists(conn, "oppo_daily_training_load"):
            for r in conn.execute("SELECT * FROM oppo_daily_training_load WHERE is_current = 1 ORDER BY date ASC"):
                d = r["date"]
                daily_load_map[d] = r
                row_l = [
                    d,
                    _fmt_num(r["total_exercise_load"], 2), _fmt_num(r["total_exercise_load_raw"], 0),
                    _fmt_num(r["acute_fatigue_load"], 2), _fmt_num(r["acute_fatigue_load_raw"], 0),
                    _fmt_num(r["chronic_training_load"], 2), _fmt_num(r["chronic_training_load_raw"], 0),
                    _fmt_num(r["reasonable_range_low"], 2), _fmt_num(r["reasonable_range_high"], 2),
                    _fmt_num(r["scale_factor"], 0), "oppo_db",
                ]
                load_all_csv.append(row_l)
                load_by_ym[d[:7]].append(row_l)
        load_headers = [
            "date", "total_exercise_load", "total_exercise_load_raw",
            "acute_fatigue_load", "acute_fatigue_load_raw",
            "chronic_training_load", "chronic_training_load_raw",
            "reasonable_range_low", "reasonable_range_high", "scale_factor", "source",
        ]
        atomic_write_text(cloud_dir / "summary" / "training_load.csv", _to_csv(load_headers, load_all_csv))
        for ym, rows in sorted(load_by_ym.items()):
            atomic_write_text(cloud_dir / "training_load" / f"{ym}.csv", _to_csv(load_headers, rows))

        # 8. Interval metrics aggregated by local date WITH OVERLAP DEDUPLICATION (fixes daily calorie double-count!)
        daily_interval: Dict[str, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
        iv_by_metric: Dict[str, List[sqlite3.Row]] = defaultdict(list)
        for r in conn.execute(
            "SELECT metric_type, source_package, start_time_ms, end_time_ms, value_real "
            "FROM interval_metrics WHERE source_deleted_flag = 0"
        ):
            iv_by_metric[r["metric_type"]].append(r)

        for mtype, mrows in iv_by_metric.items():
            deduped = deduplicate_overlapping_intervals(mrows, workout_window=None)
            for r in deduped:
                for dstr, val in _distribute_interval_by_local_date(r["start_time_ms"], r["end_time_ms"], float(r["value_real"]), tz):
                    daily_interval[dstr][mtype] += val

        # 9. Unified summary/daily.csv + last_7/30/90_days.csv
        all_dates = sorted(
            set(daily_hr_stats.keys())
            | set(daily_exercise_min.keys())
            | set(daily_sleep.keys())
            | set(daily_instant.keys())
            | set(daily_interval.keys())
            | set(daily_load_map.keys())
            | set(daily_oppo_vitals.keys())
            | set(oppo_sleep_by_date.keys())
        )
        daily_headers = [
            "date", "steps", "distance_m", "active_energy_kcal", "total_energy_kcal",
            "exercise_duration_min", "resting_hr_bpm", "average_hr_bpm", "minimum_hr_bpm", "maximum_hr_bpm",
            "hrv_rmssd_ms", "oppo_hrv_ms", "sleep_duration_min", "deep_sleep_min", "light_sleep_min",
            "rem_sleep_min", "awake_min", "spo2_percent", "respiratory_rate", "wrist_temp_c",
            "stress_avg", "sedentary_min", "sedentary_bouts", "sunbathing_min",
            "training_load", "acute_fatigue_load", "chronic_training_load",
            "vo2max", "weight_kg", "floors_climbed", "elevation_gained_m",
            "heart_rate_sample_count", "data_completeness",
        ]

        def _avg_or_none(vals: List[float], nd: int = 2) -> Optional[float]:
            return round(sum(vals) / len(vals), nd) if vals else None

        daily_csv_rows: List[List[Any]] = []
        daily_map: Dict[str, Dict[str, Any]] = {}
        for dstr in all_dates:
            iv = daily_interval.get(dstr, {})
            ins = daily_instant.get(dstr, {})
            ov = daily_oppo_vitals.get(dstr, {})
            sl = daily_sleep.get(dstr, {})
            osl = oppo_sleep_by_date.get(dstr)
            hr_s = daily_hr_stats.get(dstr)
            ld = daily_load_map.get(dstr)
            sed = daily_sedentary.get(dstr)
            sun = daily_sunshine.get(dstr)

            steps = round(iv["steps"]) if "steps" in iv else None
            dist_m = round(iv["distance_m"], 2) if "distance_m" in iv else None
            act_kcal = round(iv["active_energy_kcal"], 1) if "active_energy_kcal" in iv else None
            tot_kcal = round(iv["total_energy_kcal"], 1) if "total_energy_kcal" in iv else None
            ex_min = round(daily_exercise_min[dstr], 2) if dstr in daily_exercise_min else None
            rhr = _avg_or_none(ins.get("resting_hr_bpm", []), 1)
            avg_hr = hr_s[0] if hr_s else None
            min_hr = hr_s[1] if hr_s else None
            max_hr = hr_s[2] if hr_s else None
            hr_cnt = hr_s[3] if hr_s else None
            hrv_hc = _avg_or_none(ins.get("hrv_rmssd_ms", []), 2)
            hrv_oppo = _avg_or_none(ov.get("hrv_oppo_ms", []), 1) or (float(osl["basal_hrv_ms"]) if (osl and osl["basal_hrv_ms"] is not None) else None)

            # Sleep: prefer HC if present, fallback OPPO daily stat (NEVER sum both!)
            sl_dur = round(sl["sleep_duration_min"], 2) if "sleep_duration_min" in sl else (float(osl["total_sleep_min"]) if (osl and osl["total_sleep_min"] is not None) else None)
            sl_deep = round(sl["deep_sleep_min"], 2) if "deep_sleep_min" in sl else (float(osl["deep_min"]) if (osl and osl["deep_min"] is not None) else None)
            sl_light = round(sl["light_sleep_min"], 2) if "light_sleep_min" in sl else (float(osl["light_min"]) if (osl and osl["light_min"] is not None) else None)
            sl_rem = round(sl["rem_sleep_min"], 2) if "rem_sleep_min" in sl else (float(osl["rem_min"]) if (osl and osl["rem_min"] is not None) else None)
            sl_awake = round(sl["awake_min"], 2) if "awake_min" in sl else (float(osl["awake_min"]) if (osl and osl["awake_min"] is not None) else None)

            spo2 = _avg_or_none(ins.get("spo2_percent", []), 2) or _avg_or_none(ov.get("spo2_percent", []), 2)
            resp = _avg_or_none(ins.get("respiratory_rate", []), 2) or _avg_or_none(ov.get("respiratory_rate_rpm", []), 2)
            wtemp = _avg_or_none(ov.get("wrist_temperature_c", []), 2)
            stress = _avg_or_none(ov.get("stress_score", []), 1)
            sed_min = sed[0] if sed else None
            sed_bouts = sed[1] if sed else None
            sun_min = sun[0] if sun else None
            t_load = float(ld["total_exercise_load"]) if (ld and ld["total_exercise_load"] is not None) else None
            atl = float(ld["acute_fatigue_load"]) if (ld and ld["acute_fatigue_load"] is not None) else None
            ctl = float(ld["chronic_training_load"]) if (ld and ld["chronic_training_load"] is not None) else None
            vo2 = _avg_or_none(ins.get("vo2max", []), 2)
            wt = _avg_or_none(ins.get("weight_kg", []), 2)
            flr = round(iv["floors_climbed"], 2) if "floors_climbed" in iv else None
            elev = round(iv["elevation_gained_m"], 2) if "elevation_gained_m" in iv else None

            core_present = sum(1 for x in (steps, avg_hr, sl_dur, act_kcal if act_kcal is not None else tot_kcal, rhr) if x is not None)
            completeness = round(core_present / 5.0, 2)

            daily_csv_rows.append([
                dstr, "" if steps is None else steps, _fmt_num(dist_m, 2), _fmt_num(act_kcal, 1), _fmt_num(tot_kcal, 1),
                _fmt_num(ex_min, 2), _fmt_num(rhr, 1), _fmt_num(avg_hr, 1), "" if min_hr is None else min_hr, "" if max_hr is None else max_hr,
                _fmt_num(hrv_hc, 2), _fmt_num(hrv_oppo, 1), _fmt_num(sl_dur, 2), _fmt_num(sl_deep, 2), _fmt_num(sl_light, 2),
                _fmt_num(sl_rem, 2), _fmt_num(sl_awake, 2), _fmt_num(spo2, 2), _fmt_num(resp, 2), _fmt_num(wtemp, 2),
                _fmt_num(stress, 1), _fmt_num(sed_min, 1), "" if sed_bouts is None else sed_bouts, _fmt_num(sun_min, 1),
                _fmt_num(t_load, 2), _fmt_num(atl, 2), _fmt_num(ctl, 2),
                _fmt_num(vo2, 2), _fmt_num(wt, 2), _fmt_num(flr, 2), _fmt_num(elev, 2),
                "" if hr_cnt is None else hr_cnt, f"{completeness:.2f}",
            ])
            daily_map[dstr] = {"resting_hr_bpm": rhr, "training_load": t_load, "oppo_hrv_ms": hrv_oppo}

        atomic_write_text(cloud_dir / "summary" / "daily.csv", _to_csv(daily_headers, daily_csv_rows))
        if all_dates:
            latest_dt = datetime.strptime(all_dates[-1], "%Y-%m-%d").date()
            for n_days in (7, 30, 90):
                cutoff = (latest_dt - timedelta(days=n_days - 1)).strftime("%Y-%m-%d")
                atomic_write_text(cloud_dir / "summary" / f"last_{n_days}_days.csv", _to_csv(daily_headers, [r for r in daily_csv_rows if r[0] >= cutoff]))
        else:
            for n_days in (7, 30, 90):
                atomic_write_text(cloud_dir / "summary" / f"last_{n_days}_days.csv", _to_csv(daily_headers, []))

        # 10. data_coverage.md
        unmapped_strength = _find_unmapped_strength_actions(conn, archive_db_path, tz_name)
        cov_lines = [
            "# 个人健康双数据源覆盖与采样密度报告 (data_coverage.md)",
            "",
            f"- 报告生成时间（{tz_name}）：`{now_local_iso(tz_name)}`",
            f"- 覆盖日期范围：`{all_dates[0]} 至 {all_dates[-1]}`（共 `{len(all_dates)}` 天）" if all_dates else "- 覆盖日期范围：暂无",
            "- 隐私保护：明文目录不含 `ssoid`、MAC/设备唯一 ID、Token、GPS 经纬度或姓名/生日。",
            "",
        ]
        if has_canonical:
            f_counts = {r["match_status"]: r["cnt"] for r in conn.execute("SELECT match_status, COUNT(*) cnt FROM canonical_workouts GROUP BY match_status")}
            cov_lines.extend([
                "## 1. 双数据源运动融合统计",
                f"- 统一融合运动总数：`{len(wk_records)}` 次",
                f"- 精确匹配 (`matched_exact`)：`{f_counts.get('matched_exact', 0)}` | 模糊匹配 (`matched_fuzzy`)：`{f_counts.get('matched_fuzzy', 0)}` | 仅 HC (`hc_only`)：`{f_counts.get('hc_only', 0)}` | 仅 OPPO (`oppo_only`)：`{f_counts.get('oppo_only', 0)}` | 待核验 (`needs_review`)：`{f_counts.get('needs_review', 0)}`",
                f"- 力量训练已关联：`{len(strength_summary_csv)}` 场 | 游泳逐趟已关联：`{len(swimming_summary_csv)}` 场 | 跑步跑姿已关联：`{len(running_summary_csv)}` 场",
                f"- 未映射力量动作：`{len(unmapped_strength)}`",
                "",
            ])
        if has_oppo:
            last_imp = conn.execute("SELECT * FROM oppo_imports WHERE processing_status IN ('success','partial') ORDER BY imported_at DESC LIMIT 1").fetchone()
            if last_imp:
                cov_lines.extend([
                    "## 2. OPPO 原始导出导入概览",
                    f"- 最近批次：`{last_imp['import_id']}`（文件 `{last_imp['original_filename']}`，状态 `{last_imp['processing_status']}`）",
                    f"- 覆盖日期：`{last_imp['date_min']} ~ {last_imp['date_max']}` | 表统计：成功 `{last_imp['succeeded_tables']}` / 失败 `{last_imp['failed_tables']}` / 跳过 `{last_imp['skipped_tables']}` | 总行数 `{last_imp['row_count']}`",
                    "",
                ])
        hr_ts_all = [r[0] for r in conn.execute("SELECT epoch_ms FROM heart_rate_samples ORDER BY epoch_ms ASC")]
        cov_lines.extend([
            "## 3. Health Connect 原始心率采样统计",
            f"- 累计原始心率采样点：`{len(hr_ts_all)}` 个（全部逐点保留，未降采样、无数量上限）",
            "",
        ])
        if unmapped_strength:
            cov_lines.extend(_render_unmapped_strength_lines(unmapped_strength, "## 4. 待补充动作映射"))
        atomic_write_text(cloud_dir / "data_coverage.md", "\n".join(cov_lines))

        # 11. latest.md (ALWAYS WRITTEN LAST!)
        last_run = conn.execute("SELECT * FROM import_runs WHERE status = 'success' ORDER BY run_id DESC LIMIT 1").fetchone()
        last_oppo = conn.execute("SELECT * FROM oppo_imports WHERE processing_status IN ('success','partial') ORDER BY imported_at DESC LIMIT 1").fetchone() if _table_exists(conn, "oppo_imports") else None

        max_candidates = [
            conn.execute("SELECT MAX(end_time_ms) FROM workouts").fetchone()[0],
            conn.execute("SELECT MAX(epoch_ms) FROM heart_rate_samples").fetchone()[0],
            conn.execute("SELECT MAX(end_time_ms) FROM sleep_sessions").fetchone()[0],
        ]
        if _table_exists(conn, "oppo_workouts"):
            max_candidates.append(conn.execute("SELECT MAX(end_time_ms) FROM oppo_workouts WHERE is_current=1").fetchone()[0])
        global_latest_ms = max((v for v in max_candidates if v is not None), default=None)

        last7_wk_count = 0
        last7_wk_min = 0.0
        last7_rhr: List[float] = []
        last7_load = 0.0
        if all_dates:
            cutoff7 = (datetime.strptime(all_dates[-1], "%Y-%m-%d").date() - timedelta(days=6)).strftime("%Y-%m-%d")
            for w in workout_summaries_for_latest:
                if w["date"] >= cutoff7:
                    last7_wk_count += 1
                    last7_wk_min += float(w["duration_min"] or 0.0)
            for dstr in all_dates:
                if dstr >= cutoff7:
                    if daily_map[dstr]["resting_hr_bpm"] is not None:
                        last7_rhr.append(float(daily_map[dstr]["resting_hr_bpm"]))
                    if daily_map[dstr]["training_load"] is not None:
                        last7_load += float(daily_map[dstr]["training_load"])

        latest_lines = [
            "# 个人健康数据最新同步摘要 (latest.md)",
            "",
            "## 同步状态",
            f"- 摘要生成时间（{tz_name}）：`{now_local_iso(tz_name)}`",
            f"- Health Connect 最近导入（UTC）：`{last_run['imported_at_utc'] if last_run else '暂无'}`",
            f"- OPPO 最近导入（UTC）：`{last_oppo['imported_at'] if last_oppo else '暂无'}`（{last_oppo['original_filename'] if last_oppo else '-'}）",
            f"- 最新原始数据时间：`{ms_to_iso_tz(global_latest_ms, tz_name) if global_latest_ms else '暂无'}`",
            f"- 数据覆盖日期：`{all_dates[0]} 至 {all_dates[-1]}`（共 `{len(all_dates)}` 天）" if all_dates else "- 数据覆盖日期：暂无",
            f"- 累计归档：统一融合运动 `{len(wk_records)}` 次 | 力量 `{len(strength_summary_csv)}` 次 | 游泳 `{len(swimming_summary_csv)}` 次 | 跑步 `{len(running_summary_csv)}` 次 | 原始心率 `{len(hr_ts_all)}` 点 | 睡眠 `{len(sleep_rows)}` 条",
            "",
            "## 最近 5 次运动（统一融合）",
        ]
        if workout_summaries_for_latest:
            latest_lines.append("| 开始时间 | 运动类型 | 时长(min) | 距离(m) | 总热量(kcal) | 训练负荷 | 平均/最大心率 | 详细文件 |")
            latest_lines.append("|---|---|---:|---:|---:|---:|---|---|")
            for w in reversed(workout_summaries_for_latest[-5:]):
                hr_txt = f"{_fmt_num(w['avg_hr'], 1)}/{w['max_hr']}" if w["avg_hr"] is not None else "-"
                latest_lines.append(
                    f"| `{w['start_local']}` | {w['type']} | {w['duration_min']} | "
                    f"{_fmt_num(w['distance_m'], 1) or '-'} | {_fmt_num(w['total_kcal'], 1) or '-'} | "
                    f"{_fmt_num(w['training_load'], 1) or '-'} | {hr_txt} | `{w['rel_md']}` |"
                )
        else:
            latest_lines.append("- 暂无运动记录。")

        latest_lines.extend(["", "## 最近一晚睡眠"])
        oppo_valid_sleep_by_date: Dict[str, Dict[str, Any]] = {}
        for dstr, r in oppo_sleep_by_date.items():
            if r["total_sleep_min"] is not None and float(r["total_sleep_min"]) > 0.0:
                in_ms = r["sleep_in_ms"]
                out_ms = r["sleep_out_ms"]
                oppo_valid_sleep_by_date[dstr] = {
                    "wake_date": dstr,
                    "start_local": ms_to_iso_tz(int(in_ms), tz_name) if (in_ms is not None and int(in_ms) > 0) else "",
                    "end_local": ms_to_iso_tz(int(out_ms), tz_name) if (out_ms is not None and int(out_ms) > 0) else "",
                    "asleep_min": float(r["total_sleep_min"]),
                    "deep_min": r["deep_min"],
                    "light_min": r["light_min"],
                    "rem_min": r["rem_min"],
                    "awake_min": r["awake_min"],
                    "source": "OPPO",
                }
        valid_sleep_dates = sorted(set(hc_sleep_by_date.keys()) | set(oppo_valid_sleep_by_date.keys()))
        primary_sl: Optional[Dict[str, Any]] = None
        if valid_sleep_dates:
            latest_sl_date = valid_sleep_dates[-1]
            primary_sl = hc_sleep_by_date.get(latest_sl_date) or oppo_valid_sleep_by_date.get(latest_sl_date)

        def _fmt_stage_m(val: Any) -> str:
            return f"`{_fmt_num(val, 1)}m`" if val is not None else "`缺失`"

        if primary_sl:
            if primary_sl["start_local"] and primary_sl["end_local"]:
                latest_lines.append(
                    f"- 起床日期：`{primary_sl['wake_date']}`（`{primary_sl['start_local']}` → `{primary_sl['end_local']}`）| 数据来源：`{primary_sl['source']}`"
                )
            else:
                latest_lines.append(
                    f"- 起床日期：`{primary_sl['wake_date']}`（精确入睡/起床时间戳未提供）| 数据来源：`{primary_sl['source']}`"
                )
            latest_lines.append(
                f"- 实际睡眠：`{_fmt_num(primary_sl['asleep_min'], 1)} min`（深睡 {_fmt_stage_m(primary_sl['deep_min'])} / 浅睡 {_fmt_stage_m(primary_sl['light_min'])} / REM {_fmt_stage_m(primary_sl['rem_min'])} / 清醒 {_fmt_stage_m(primary_sl['awake_min'])}）"
            )
        else:
            latest_lines.append("- 暂无有效睡眠记录。")

        latest_oppo_sl = None
        for dstr in reversed(sorted(oppo_sleep_by_date.keys())):
            cand = oppo_sleep_by_date[dstr]
            if any(cand[k] is not None for k in ("basal_hrv_ms", "avg_sleep_spo2", "basal_breath_rpm", "ahi")):
                latest_oppo_sl = cand
                break
        def _fmt_opt_metric(val: Any, nd: int, suffix: str = "") -> str:
            s = _fmt_num(val, nd)
            return f"`{s}{suffix}`" if s != "" else "`-`"

        if latest_oppo_sl:
            latest_lines.append(
                f"- OPPO 睡眠专项（`{latest_oppo_sl['date']}`）：基础 HRV {_fmt_opt_metric(latest_oppo_sl['basal_hrv_ms'], 1, ' ms')} | 平均血氧 {_fmt_opt_metric(latest_oppo_sl['avg_sleep_spo2'], 1, '%')} | 基础呼吸 {_fmt_opt_metric(latest_oppo_sl['basal_breath_rpm'], 1, ' 次/分')} | AHI {_fmt_opt_metric(latest_oppo_sl['ahi'], 2)}"
            )

        if unmapped_strength:
            latest_lines.append("")
            latest_lines.extend(_render_unmapped_strength_lines(unmapped_strength, "## 待补充动作映射"))

        latest_lines.extend([
            "",
            "## 最近 7 天汇总（确定性统计）",
            f"- 运动次数与总时长：`{last7_wk_count}` 次，共 `{round(last7_wk_min, 1)} min`",
            f"- 最近 7 天累计训练负荷：`{round(last7_load, 1)}`" if last7_load > 0 else "- 最近 7 天累计训练负荷：暂无",
            f"- 最近 7 天平均静息心率：`{round(sum(last7_rhr) / len(last7_rhr), 1)} bpm`" if last7_rhr else "- 最近 7 天平均静息心率：源数据缺失",
            "",
            "> 字段口径与数据源优先级见 `README.md` 与 `data_dictionary.md`，覆盖审计见 `data_coverage.md`。",
            "",
        ])
        atomic_write_text(cloud_dir / "latest.md", "\n".join(latest_lines))

        return {
            "days_exported": len(all_dates),
            "workouts_exported": len(wk_records),
            "hr_samples_exported": len(hr_ts_all),
            "sleep_sessions_exported": len(sleep_rows),
            "strength_workouts": len(strength_summary_csv),
            "swimming_workouts": len(swimming_summary_csv),
            "running_workouts": len(running_summary_csv),
            "date_range": [all_dates[0], all_dates[-1]] if all_dates else [],
        }
    finally:
        conn.close()
