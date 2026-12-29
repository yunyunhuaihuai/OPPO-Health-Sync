#!/usr/bin/env python3
"""Dual-source workout reconciliation & fusion engine (Health Connect <-> OPPO).

Core guarantees:
- Strict 1-to-1 matching by start timestamp, duration, and compatible category.
  Never matches solely by date or workout name; multi-candidate ambiguities are flagged
  as 'needs_review' in fusion_conflicts and never force-merged.
- Preserves raw records of both sources untouched.
- Enforces source priority:
  * 1s HR / speed / cadence -> Health Connect (fallback OPPO summary when HC absent)
  * Strength sets / swim laps / run dynamics / training load -> OPPO
  * Calories -> deduplicated HC active energy + OPPO active/static/total distinction
- Idempotent: re-running reconcile_all() produces the exact same canonical_workouts.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from archive_db import _recompute_workout_aggregates
from config import ms_to_local_date, now_utc_iso
from oppo_schema import ensure_oppo_fusion_schema


def _hc_category(ex_code: Optional[int], ex_name: str) -> str:
    if ex_code in (70, 81, 13) or "力量" in ex_name or "举重" in ex_name:
        return "strength"
    if ex_code in (73, 74) or "游泳" in ex_name:
        return "swimming"
    if ex_code in (56, 57) or "跑" in ex_name:
        return "running"
    if ex_code in (8, 9) or "骑行" in ex_name:
        return "cycling"
    if ex_code in (79, 37) or "步行" in ex_name or "徒步" in ex_name or "健走" in ex_name:
        return "walking"
    if ex_code == 0 or "其他" in ex_name:
        return "other"
    return "other"


def _categories_compatible(hc_cat: str, oppo_cat: str) -> bool:
    if hc_cat == oppo_cat:
        return True
    # OPPO writes 模板力量训练 (mode=231) into Health Connect as OTHER_WORKOUT (code=0)
    if hc_cat == "other" and oppo_cat == "strength":
        return True
    if hc_cat == "other" or oppo_cat == "other":
        return True
    return False


def _make_canonical_id(hc_uid: Optional[str], oppo_uid: Optional[str]) -> str:
    if hc_uid:
        return hc_uid
    assert oppo_uid is not None
    return oppo_uid


def reconcile_all(
    conn: sqlite3.Connection,
    tz_name: str = "Asia/Shanghai",
    recompute_hc_aggregates: bool = True,
) -> Dict[str, Any]:
    """Reconcile all Health Connect workouts and OPPO workouts into canonical_workouts."""
    ensure_oppo_fusion_schema(conn)
    now_iso = now_utc_iso()

    # 0. Recompute HC workout aggregates with overlap-deduplicated calories so HC layer is accurate too
    if recompute_hc_aggregates:
        all_hc_uids = [r[0] for r in conn.execute("SELECT record_uid FROM workouts").fetchall()]
        if all_hc_uids:
            _recompute_workout_aggregates(conn, all_hc_uids)

    hc_rows = conn.execute(
        "SELECT * FROM workouts ORDER BY start_time_ms ASC"
    ).fetchall()
    oppo_rows = conn.execute(
        "SELECT * FROM oppo_workouts WHERE is_current = 1 ORDER BY start_time_ms ASC"
    ).fetchall()

    # Pre-index OPPO child details by source_workout_id / workout_start_ms
    strength_wk_starts = {
        int(r[0]) for r in conn.execute(
            "SELECT DISTINCT workout_start_ms FROM oppo_strength_sets WHERE is_current = 1"
        ).fetchall()
    }
    swim_wk_uids = {
        str(r[0]) for r in conn.execute(
            "SELECT DISTINCT source_workout_id FROM oppo_swim_laps WHERE is_current = 1"
        ).fetchall()
    }
    run_metric_wk_uids = {
        str(r[0]) for r in conn.execute(
            "SELECT DISTINCT source_workout_id FROM oppo_run_metrics WHERE is_current = 1 AND metric_key IN ('avgStance','avgVertical','avgBalance','avgVerticalRatio','avgPower','stride')"
        ).fetchall()
    }

    # Build candidate pairs (hc_idx, oppo_idx, tier, delta_start_s, delta_dur_s)
    # Tier 1: exact start (<= 5s) and duration (<= 15s)
    # Tier 2: close start (<= 90s), close duration (<= max(30s, 15%)), compatible category
    hc_candidates: Dict[int, List[Tuple[int, int, float, float]]] = {i: [] for i in range(len(hc_rows))}
    oppo_candidates: Dict[int, List[Tuple[int, int, float, float]]] = {j: [] for j in range(len(oppo_rows))}

    for i, hc in enumerate(hc_rows):
        hc_st = int(hc["start_time_ms"])
        hc_dur = float(hc["total_duration_s"])
        hc_cat = _hc_category(hc["exercise_type_code"], hc["exercise_type_name"])
        for j, op in enumerate(oppo_rows):
            op_st = int(op["start_time_ms"])
            op_dur = float(op["total_duration_s"])
            op_cat = str(op["category"] or "other")
            d_start = abs(hc_st - op_st) / 1000.0
            if d_start > 90.0:
                continue
            d_dur = abs(hc_dur - op_dur)
            dur_tol = max(30.0, 0.15 * max(hc_dur, op_dur, 1.0))
            if d_start <= 5.0 and d_dur <= 15.0 and _categories_compatible(hc_cat, op_cat):
                tier = 1
            elif d_start <= 90.0 and d_dur <= dur_tol and _categories_compatible(hc_cat, op_cat):
                # Optional distance sanity check if both have distance > 0
                hd, od = hc["distance_m"], op["distance_m"]
                if hd and od and hd > 100 and od > 100:
                    if abs(hd - od) / max(hd, od) > 0.25:
                        continue
                tier = 2
            else:
                continue
            hc_candidates[i].append((j, tier, d_start, d_dur))
            oppo_candidates[j].append((i, tier, d_start, d_dur))

    # Strict 1-to-1 matching:
    # First resolve Tier 1 exact matches; flag ambiguities as needs_review (never force-merge!)
    matched_hc: Dict[int, Tuple[int, str, float, float]] = {}
    matched_oppo: Dict[int, int] = {}
    ambiguous_hc: set[int] = set()
    ambiguous_oppo: set[int] = set()
    conflicts_to_insert: List[Tuple[Any, ...]] = []

    for tier in (1, 2):
        for i, cands in hc_candidates.items():
            if i in matched_hc or i in ambiguous_hc:
                continue
            t_cands = [c for c in cands if c[1] == tier and c[0] not in matched_oppo and c[0] not in ambiguous_oppo]
            if not t_cands:
                continue
            if len(t_cands) > 1:
                ambiguous_hc.add(i)
                conflicts_to_insert.append((
                    "workout_match", hc_rows[i]["record_uid"], "ambiguous_multiple_oppo_candidates",
                    hc_rows[i]["record_uid"], ",".join(oppo_rows[c[0]]["oppo_workout_uid"] for c in t_cands),
                    "needs_review", "", json.dumps({"tier": tier, "candidate_count": len(t_cands)}), now_iso,
                ))
                continue
            j, _, ds, dd = t_cands[0]
            # Verify reverse uniqueness at this tier
            rev_cands = [r for r in oppo_candidates[j] if r[1] == tier and r[0] not in matched_hc and r[0] not in ambiguous_hc]
            if len(rev_cands) > 1:
                ambiguous_oppo.add(j)
                conflicts_to_insert.append((
                    "workout_match", oppo_rows[j]["oppo_workout_uid"], "ambiguous_multiple_hc_candidates",
                    ",".join(hc_rows[r[0]]["record_uid"] for r in rev_cands), oppo_rows[j]["oppo_workout_uid"],
                    "needs_review", "", json.dumps({"tier": tier, "candidate_count": len(rev_cands)}), now_iso,
                ))
                continue
            status = "matched_exact" if tier == 1 else "matched_fuzzy"
            matched_hc[i] = (j, status, round(ds, 2), round(dd, 2))
            matched_oppo[j] = i

    # Rebuild canonical_workouts and link child tables cleanly
    conn.execute("DELETE FROM canonical_workouts")
    conn.execute("DELETE FROM fusion_conflicts")
    conn.execute("UPDATE oppo_strength_sets SET canonical_workout_id = NULL WHERE is_current = 1")
    conn.execute("UPDATE oppo_swim_laps SET canonical_workout_id = NULL WHERE is_current = 1")
    conn.execute("UPDATE oppo_run_metrics SET canonical_workout_id = NULL WHERE is_current = 1")

    def _insert_canonical(
        hc: Optional[sqlite3.Row],
        op: Optional[sqlite3.Row],
        match_status: str,
        d_start: Optional[float],
        d_dur: Optional[float],
        match_note: str = "",
    ) -> str:
        hc_uid = hc["record_uid"] if hc is not None else None
        op_uid = op["oppo_workout_uid"] if op is not None else None
        cid = _make_canonical_id(hc_uid, op_uid)

        st_ms = int(hc["start_time_ms"]) if hc is not None else int(op["start_time_ms"])
        et_ms = int(hc["end_time_ms"]) if hc is not None else int(op["end_time_ms"])
        zo_s = hc["start_zone_offset_s"] if (hc is not None and hc["start_zone_offset_s"] is not None) else (op["zone_offset_s"] if op is not None else 28800)
        tot_dur_s = float(hc["total_duration_s"]) if hc is not None else float(op["total_duration_s"])
        local_date = ms_to_local_date(st_ms, tz_name)

        # Active / pause duration
        act_dur_s = hc["active_duration_s"] if hc is not None else (op["active_duration_s"] if op is not None else tot_dur_s)
        pause_dur_s = hc["pause_duration_s"] if hc is not None else 0.0
        if op is not None and op["category"] == "swimming" and op["active_duration_s"] is not None:
            # OPPO swimming activeDuration excludes pool rest pauses accurately
            act_dur_s = float(op["active_duration_s"])
            pause_dur_s = round(max(0.0, tot_dur_s - act_dur_s), 2)

        # Canonical workout type: OPPO refines HC OTHER_WORKOUT(0) -> 力量训练
        hc_code = hc["exercise_type_code"] if hc is not None else None
        hc_name = str(hc["exercise_type_name"]) if hc is not None else ""
        op_mode = op["sport_mode"] if op is not None else None
        op_name = str(op["sport_name_raw"]) if op is not None else ""
        if hc is not None and op is not None:
            if hc_code == 0 and op["canonical_sport_name"]:
                canon_type = str(op["canonical_sport_name"])
                cat = str(op["category"] or "other")
            else:
                canon_type = hc_name
                cat = str(op["category"] or _hc_category(hc_code, hc_name))
        elif hc is not None:
            canon_type = hc_name
            cat = _hc_category(hc_code, hc_name)
        else:
            assert op is not None
            canon_type = str(op["canonical_sport_name"] or op_name)
            cat = str(op["category"] or "other")

        conflict_notes: List[str] = []

        # Distance
        hc_dist = float(hc["distance_m"]) if (hc is not None and hc["distance_m"] is not None) else None
        op_dist = float(op["distance_m"]) if (op is not None and op["distance_m"] is not None) else None
        if hc_dist is not None:
            dist_m, dist_src = hc_dist, "health_connect"
            if op_dist is not None and max(hc_dist, op_dist) > 0 and abs(hc_dist - op_dist) / max(hc_dist, op_dist) > 0.05:
                conflict_notes.append(f"distance_diff: hc={hc_dist}m vs oppo={op_dist}m")
                conflicts_to_insert.append(("workout_metric", cid, "distance_diff", str(hc_dist), str(op_dist), "health_connect", str(hc_dist), "{}", now_iso))
        elif op_dist is not None:
            dist_m, dist_src = op_dist, "oppo_db"
        else:
            dist_m, dist_src = None, ""

        # Energy (preserving HC deduplicated active kcal vs OPPO active/static/total kcal)
        hc_kcal = float(hc["total_energy_kcal"]) if (hc is not None and hc["total_energy_kcal"] is not None) else None
        op_act_kcal = float(op["active_energy_kcal"]) if (op is not None and op["active_energy_kcal"] is not None) else None
        op_stat_kcal = float(op["static_energy_kcal"]) if (op is not None and op["static_energy_kcal"] is not None) else None
        op_tot_kcal = float(op["total_energy_kcal"]) if (op is not None and op["total_energy_kcal"] is not None) else None

        if op_tot_kcal is not None:
            tot_kcal = op_tot_kcal
            act_kcal = op_act_kcal if op_act_kcal is not None else hc_kcal
            stat_kcal = op_stat_kcal
            e_src = "oppo_runExtra_totalCal"
            if hc_kcal is not None and op_act_kcal is not None and abs(hc_kcal - op_act_kcal) > 5.0:
                conflict_notes.append(f"active_kcal_diff: hc_dedup={hc_kcal} vs oppo_active={op_act_kcal}")
                conflicts_to_insert.append(("workout_metric", cid, "active_energy_diff", str(hc_kcal), str(op_act_kcal), "oppo_db", str(op_act_kcal), "{}", now_iso))
        elif hc_kcal is not None:
            tot_kcal = hc_kcal
            act_kcal = float(hc["active_energy_kcal"]) if (hc is not None and hc["active_energy_kcal"] is not None) else hc_kcal
            stat_kcal = None
            e_src = "health_connect_dedup"
        else:
            tot_kcal = act_kcal = stat_kcal = None
            e_src = ""

        # Heart rate: Health Connect 1s samples ALWAYS prioritized over OPPO summary
        if hc is not None and (hc["hr_sample_count"] or 0) > 0:
            avg_hr = hc["avg_hr_bpm"]
            max_hr = hc["max_hr_bpm"]
            min_hr = hc["min_hr_bpm"]
            hr_cnt = int(hc["hr_sample_count"])
            hr_src = "health_connect_1s"
        else:
            hr_rows = conn.execute(
                "SELECT epoch_ms, bpm FROM heart_rate_samples "
                "WHERE epoch_ms >= ? AND epoch_ms <= ? ORDER BY epoch_ms ASC",
                (st_ms, et_ms),
            ).fetchall()
            if hr_rows:
                bpms = [int(r["bpm"]) for r in hr_rows]
                dts = [
                    (int(hr_rows[k]["epoch_ms"]) - int(hr_rows[k - 1]["epoch_ms"])) / 1000.0
                    for k in range(1, len(hr_rows))
                    if int(hr_rows[k]["epoch_ms"]) > int(hr_rows[k - 1]["epoch_ms"])
                ]
                median_dt = sorted(dts)[len(dts) // 2] if dts else None
                if len(bpms) >= 2 and median_dt is not None and median_dt <= 5.0:
                    avg_hr = round(sum(bpms) / len(bpms), 2)
                    max_hr = max(bpms)
                    min_hr = min(bpms)
                    hr_cnt = len(bpms)
                    hr_src = "health_connect_1s"
                elif op is not None and op["avg_hr_bpm"] is not None:
                    avg_hr = op["avg_hr_bpm"]
                    max_hr = op["max_hr_bpm"]
                    min_hr = op["min_hr_bpm"]
                    hr_cnt = len(bpms)
                    hr_src = "oppo_summary_with_hc_sparse"
                else:
                    avg_hr = round(sum(bpms) / len(bpms), 2)
                    max_hr = max(bpms)
                    min_hr = min(bpms)
                    hr_cnt = len(bpms)
                    hr_src = "health_connect_sparse"
            elif op is not None and op["avg_hr_bpm"] is not None:
                avg_hr = op["avg_hr_bpm"]
                max_hr = op["max_hr_bpm"]
                min_hr = op["min_hr_bpm"]
                hr_cnt = 0
                hr_src = "oppo_summary_only"
            else:
                avg_hr = max_hr = min_hr = None
                hr_cnt = 0
                hr_src = ""

        trainload = float(op["trainload"]) if (op is not None and op["trainload"] is not None) else None
        has_str = 1 if (op is not None and int(op["start_time_ms"]) in strength_wk_starts) else 0
        has_swm = 1 if (op is not None and op_uid in swim_wk_uids) else 0
        has_run = 1 if (op is not None and op_uid in run_metric_wk_uids) else 0
        del_flag = int(hc["source_deleted_flag"]) if hc is not None else 0

        conn.execute(
            """
            INSERT INTO canonical_workouts (
                canonical_workout_id, hc_record_uid, oppo_workout_uid, match_status,
                match_delta_start_s, match_delta_duration_s, match_note, local_date,
                start_time_ms, end_time_ms, start_zone_offset_s, total_duration_s,
                active_duration_s, pause_duration_s, canonical_exercise_type, category,
                hc_exercise_type_code, hc_exercise_type_name, oppo_sport_mode, oppo_sport_name,
                distance_m, distance_source, active_energy_kcal, static_energy_kcal,
                total_energy_kcal, energy_source, hc_energy_dedup_kcal, oppo_active_kcal,
                oppo_total_kcal, avg_hr_bpm, max_hr_bpm, min_hr_bpm, hr_sample_count,
                hr_source, training_load, has_strength_sets, has_swim_laps, has_run_dynamics,
                source_deleted_flag, conflict_notes_json, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                cid, hc_uid, op_uid, match_status,
                d_start, d_dur, match_note, local_date,
                st_ms, et_ms, zo_s, tot_dur_s,
                act_dur_s, pause_dur_s, canon_type, cat,
                hc_code, hc_name, op_mode, op_name,
                dist_m, dist_src, act_kcal, stat_kcal,
                tot_kcal, e_src, hc_kcal, op_act_kcal,
                op_tot_kcal, avg_hr, max_hr, min_hr, hr_cnt,
                hr_src, trainload, has_str, has_swm, has_run,
                del_flag, json.dumps(conflict_notes, ensure_ascii=False), now_iso,
            ),
        )

        # Link OPPO detail rows to this canonical_workout_id
        if op is not None:
            conn.execute(
                "UPDATE oppo_strength_sets SET canonical_workout_id = ? WHERE is_current = 1 AND (source_workout_id = ? OR workout_start_ms = ?)",
                (cid, op_uid, int(op["start_time_ms"])),
            )
            conn.execute(
                "UPDATE oppo_swim_laps SET canonical_workout_id = ? WHERE is_current = 1 AND source_workout_id = ?",
                (cid, op_uid),
            )
            conn.execute(
                "UPDATE oppo_run_metrics SET canonical_workout_id = ? WHERE is_current = 1 AND source_workout_id = ?",
                (cid, op_uid),
            )
        return cid

    stats = {"matched_exact": 0, "matched_fuzzy": 0, "hc_only": 0, "oppo_only": 0, "needs_review": 0}

    for i, hc in enumerate(hc_rows):
        if i in matched_hc:
            j, st, ds, dd = matched_hc[i]
            _insert_canonical(hc, oppo_rows[j], st, ds, dd)
            stats[st] += 1
        elif i in ambiguous_hc:
            _insert_canonical(hc, None, "needs_review", None, None, "Multiple OPPO candidates")
            stats["needs_review"] += 1
        else:
            _insert_canonical(hc, None, "hc_only", None, None)
            stats["hc_only"] += 1

    for j, op in enumerate(oppo_rows):
        if j in matched_oppo:
            continue
        if j in ambiguous_oppo:
            _insert_canonical(None, op, "needs_review", None, None, "Multiple HC candidates")
            stats["needs_review"] += 1
        else:
            _insert_canonical(None, op, "oppo_only", None, None)
            stats["oppo_only"] += 1

    if conflicts_to_insert:
        conn.executemany(
            """
            INSERT INTO fusion_conflicts (
                entity_type, entity_key, conflict_type, hc_value, oppo_value,
                adopted_source, adopted_value, details_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            conflicts_to_insert,
        )

    return {
        "canonical_total": sum(stats.values()),
        "hc_total": len(hc_rows),
        "oppo_total": len(oppo_rows),
        "conflicts": len(conflicts_to_insert),
        **stats,
    }
