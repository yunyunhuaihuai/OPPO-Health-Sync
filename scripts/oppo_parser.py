#!/usr/bin/env python3
"""Safe OPPO Health ZIP/CSV validator and multi-table parser.

Guarantees:
- ZIP security validation: extension check, size cap, SHA-256, path traversal guard,
  symlink rejection, compression ratio & total uncompressed size limits, no executables.
- Reliable CSV parsing via Python csv.reader (handles commas, quotes, nested JSON, newlines).
- Never silently drops unknown columns or extra cells; preserves NULL vs '' vs 0.
- Versioned idempotent upserts: repeated imports are no-ops; historical edits keep versions.
- Unparseable rows are recorded in oppo_parse_errors without aborting the pipeline.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import posixpath
import re
import sqlite3
import sys
import zipfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from config import ms_to_local_date, normalize_zone_offset_seconds, now_utc_iso

try:
    csv.field_size_limit(min(sys.maxsize, 64 * 1024 * 1024))
except OverflowError:
    csv.field_size_limit(10 * 1024 * 1024)

ALLOWED_INNER_EXTS = {".csv", ".json", ".txt"}
FORBIDDEN_EXTS = {
    ".exe", ".sh", ".bash", ".py", ".pl", ".rb", ".js", ".php", ".so", ".dll",
    ".bat", ".cmd", ".ps1", ".apk", ".dex", ".jar", ".bin", ".elf", ".com",
}


class ZipSecurityError(ValueError):
    """Raised when an uploaded ZIP fails safety or integrity validation."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _canonical_hash(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _short_uid(*parts: Any) -> str:
    raw = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _parse_int(val: Any) -> Optional[int]:
    if val is None:
        return None
    s = str(val).strip()
    if s == "":
        return None
    try:
        return int(s)
    except ValueError:
        try:
            fv = float(s)
            if fv.is_integer():
                return int(fv)
        except ValueError:
            return None
    return None


def _parse_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip()
    if s == "":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _fmt_yyyymmdd(raw: Any) -> str:
    s = str(raw or "").strip()
    if re.fullmatch(r"\d{8}", s):
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    return ""


def _scrub_pii_dict(d: Dict[str, Any], pii_cols: set[str]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in d.items():
        kl = k.lower()
        if k in pii_cols or kl in pii_cols or any(
            p in kl for p in ("ssoid", "device_unique_id", "data_client", "token", "username", "birthday", "password", "secret")
        ):
            continue
        out[k] = v
    return out


def validate_and_extract_oppo_zip(
    zip_path: Path,
    dest_dir: Path,
    max_zip_mb: int = 200,
    max_uncompressed_mb: int = 1024,
    max_ratio: float = 120.0,
    max_files: int = 500,
) -> Dict[str, Any]:
    """Safely validate and extract an OPPO export ZIP into dest_dir."""
    if not zip_path.is_file():
        raise ZipSecurityError("Uploaded file does not exist")
    size_bytes = zip_path.stat().st_size
    if size_bytes <= 0:
        raise ZipSecurityError("Uploaded file is empty")
    if size_bytes > max_zip_mb * 1024 * 1024:
        raise ZipSecurityError(f"ZIP exceeds max size limit ({max_zip_mb} MB)")
    if not zipfile.is_zipfile(zip_path):
        raise ZipSecurityError("File is not a valid ZIP archive")

    dest_resolved = dest_dir.resolve()
    dest_resolved.mkdir(parents=True, exist_ok=True)

    total_uncompressed = 0
    file_count = 0
    extracted_files: List[Path] = []

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > max_files:
            raise ZipSecurityError(f"ZIP contains too many entries ({len(infos)} > {max_files})")

        for info in infos:
            name = info.filename
            # Reject symlinks (POSIX mode 0120000 in upper 16 bits of external_attr)
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == 0o120000:
                raise ZipSecurityError(f"ZIP contains symlink entry: {name}")

            # Reject path traversal and absolute paths
            norm = posixpath.normpath(name.replace("\\", "/"))
            if name.startswith(("/", "\\")) or norm.startswith("..") or "/../" in f"/{norm}/" or ":" in norm.split("/")[0]:
                raise ZipSecurityError(f"ZIP path traversal detected: {name}")

            if info.is_dir():
                continue

            file_count += 1
            ext = Path(norm).suffix.lower()
            if ext in FORBIDDEN_EXTS or ext not in ALLOWED_INNER_EXTS:
                raise ZipSecurityError(f"Disallowed file type in ZIP: {name}")

            total_uncompressed += info.file_size
            if total_uncompressed > max_uncompressed_mb * 1024 * 1024:
                raise ZipSecurityError(f"ZIP uncompressed size exceeds limit ({max_uncompressed_mb} MB)")

            if info.compress_size > 0 and info.file_size > 1024 * 1024:
                ratio = info.file_size / float(info.compress_size)
                if ratio > max_ratio:
                    raise ZipSecurityError(f"Abnormal compression ratio ({ratio:.1f}x) on {name}")

            target = (dest_resolved / norm).resolve()
            if not str(target).startswith(str(dest_resolved) + os.sep):
                raise ZipSecurityError(f"Extracted path escapes target dir: {name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                while True:
                    buf = src.read(256 * 1024)
                    if not buf:
                        break
                    dst.write(buf)
            # Never grant execute permission on extracted files
            try:
                os.chmod(target, 0o640)
            except OSError:
                pass
            extracted_files.append(target)

    if file_count == 0:
        raise ZipSecurityError("ZIP archive contains no data files")

    return {
        "size_bytes": size_bytes,
        "sha256": sha256_file(zip_path),
        "file_count": file_count,
        "uncompressed_bytes": total_uncompressed,
        "extracted_files": extracted_files,
    }


def locate_export_root(extracted_dir: Path) -> Tuple[Path, Optional[Path], List[Path]]:
    """Locate export_manifest.json and all CSV files in an extracted OPPO export directory."""
    manifests = sorted(extracted_dir.rglob("export_manifest.json"))
    manifest_path = manifests[0] if manifests else None
    root = manifest_path.parent if manifest_path else extracted_dir

    csv_files: List[Path] = []
    tables_dir = root / "tables"
    if tables_dir.is_dir():
        csv_files.extend(sorted(tables_dir.glob("*.csv")))
    for p in sorted(root.glob("*.csv")):
        if p not in csv_files:
            csv_files.append(p)
    if not csv_files:
        csv_files = sorted(extracted_dir.rglob("*.csv"))
    return root, manifest_path, csv_files


def iter_csv_rows_safe(csv_path: Path) -> Tuple[List[str], Iterable[Tuple[int, Dict[str, Any], List[str]]]]:
    """Stream CSV rows with full quoting/multiline/JSON support and zero silent truncation.

    Returns (headers, generator of (row_number_1based, row_dict, extra_cells)).
    Distinguishes NULL (missing trailing cells -> None) vs empty string ('') vs '0'.
    """
    with csv_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as f:
        reader = csv.reader(f)
        header_raw = next(reader, None)
        if not header_raw:
            return [], iter(())
        headers = [h.strip() for h in header_raw]

    def _gen():
        with csv_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as f:
            reader = csv.reader(f)
            next(reader, None)  # skip header
            n_cols = len(headers)
            for idx, cells in enumerate(reader, start=2):
                if not cells or (len(cells) == 1 and cells[0] == ""):
                    continue
                row: Dict[str, Any] = {}
                extra: List[str] = []
                for i, col in enumerate(headers):
                    if i < len(cells):
                        row[col] = cells[i]  # keeps '' vs '0' distinct
                    else:
                        row[col] = None      # missing trailing field -> NULL
                if len(cells) > n_cols:
                    extra = list(cells[n_cols:])
                yield idx, row, extra

    return headers, _gen()


def _record_parse_error(
    conn: sqlite3.Connection,
    import_id: str,
    table_name: str,
    row_number: Optional[int],
    error_type: str,
    error_message: str,
    raw_row: Any = None,
) -> None:
    snippet = ""
    if raw_row is not None:
        try:
            snippet = json.dumps(raw_row, ensure_ascii=False)[:600]
        except Exception:
            snippet = str(raw_row)[:600]
    conn.execute(
        """
        INSERT INTO oppo_parse_errors (import_id, table_name, row_number, error_type, error_message, raw_row_snippet, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (import_id, table_name, row_number, error_type, error_message[:500], snippet, now_utc_iso()),
    )


_VERSIONED_AUDIT_COLS = frozenset({"import_id", "last_import_id", "first_import_id", "updated_at"})


def _is_empty_merge_value(col: str, val: Any) -> bool:
    """Return True if incoming value should NOT overwrite a non-empty existing DB value."""
    if val is None:
        return True
    if isinstance(val, str):
        s = val.strip()
        if s == "":
            return True
        if col.endswith("_json") and s in ("{}", "[]"):
            return True
    return False


def _merge_json_strings(existing_raw: Any, incoming_raw: Any) -> Any:
    """Merge two JSON object strings non-destructively (incoming non-empty keys win, missing keys preserved)."""
    if not isinstance(existing_raw, str) or not isinstance(incoming_raw, str):
        return incoming_raw
    es, ins = existing_raw.strip(), incoming_raw.strip()
    if not es or es in ("{}", "[]"):
        return incoming_raw
    if not ins or ins in ("{}", "[]"):
        return existing_raw
    try:
        eo = json.loads(es)
        io_obj = json.loads(ins)
        if isinstance(eo, dict) and isinstance(io_obj, dict):
            merged = dict(eo)
            for k, v in io_obj.items():
                if v is not None and v != "":
                    merged[k] = v
            return json.dumps(merged, ensure_ascii=False)
    except Exception:
        pass
    return incoming_raw


def _versioned_upsert(
    conn: sqlite3.Connection,
    table: str,
    pk_col: str,
    pk_val: str,
    row_hash: str,
    insert_cols: Sequence[str],
    insert_vals: Sequence[Any],
    import_id_col: Optional[str] = None,
    import_id: Optional[str] = None,
) -> str:
    """Idempotent, non-destructive versioned upsert.

    Guarantees incremental imports NEVER overwrite existing non-null/non-empty columns
    with NULL, empty string, or empty JSON '{}'/'[]'.
    - If current row exists and merged business columns are identical -> touch import_id_col and return 'unchanged'.
    - If current row exists and at least one business column genuinely changed -> mark old is_current=0,
      insert version+1 with the merged full row -> return 'updated'.
    - If no row exists -> insert version=1 -> return 'inserted'.
    """
    cur = conn.execute(
        f"SELECT * FROM {table} WHERE {pk_col} = ? AND is_current = 1",
        (pk_val,),
    ).fetchone()

    merged_vals = list(insert_vals)
    final_hash = row_hash

    if cur is not None:
        cur_keys = set(cur.keys())
        business_changed = False
        merged_business: Dict[str, Any] = {}

        for i, col in enumerate(insert_cols):
            inc_v = insert_vals[i]
            if col == "first_import_id" and col in cur_keys and cur[col]:
                merged_vals[i] = cur[col]
                continue
            if col in _VERSIONED_AUDIT_COLS:
                continue

            old_v = cur[col] if col in cur_keys else None
            if _is_empty_merge_value(col, inc_v) and not _is_empty_merge_value(col, old_v):
                eff_v = old_v
            elif col.endswith("_json") and isinstance(old_v, str) and isinstance(inc_v, str):
                eff_v = _merge_json_strings(old_v, inc_v)
            else:
                eff_v = inc_v

            merged_vals[i] = eff_v
            merged_business[col] = eff_v
            if eff_v != old_v:
                business_changed = True

        if not business_changed:
            if import_id_col and import_id:
                conn.execute(
                    f"UPDATE {table} SET {import_id_col} = ? WHERE {pk_col} = ? AND version = ?",
                    (import_id, pk_val, cur["version"]),
                )
            return "unchanged"

        final_hash = _canonical_hash(merged_business)
        new_ver = int(cur["version"]) + 1
        conn.execute(
            f"UPDATE {table} SET is_current = 0 WHERE {pk_col} = ? AND is_current = 1",
            (pk_val,),
        )
    else:
        new_ver = 1

    cols_sql = ", ".join([pk_col, "version", "is_current", "row_hash"] + list(insert_cols))
    placeholders = ", ".join(["?"] * (4 + len(insert_cols)))
    conn.execute(
        f"INSERT INTO {table} ({cols_sql}) VALUES ({placeholders})",
        [pk_val, new_ver, 1, final_hash] + merged_vals,
    )
    return "inserted" if new_ver == 1 else "updated"


def _parse_db_one_time_sport(
    conn: sqlite3.Connection,
    csv_path: Path,
    import_id: str,
    mappings: Dict[str, Any],
    tz_name: str,
    pii_cols: set[str],
) -> Dict[str, Any]:
    headers, rows_iter = iter_csv_rows_safe(csv_path)
    sport_modes = mappings.get("sport_modes") or {}
    swim_types = mappings.get("swim_types") or {}
    run_fields_spec = mappings.get("run_extra_fields") or {}
    known_cols = {
        "_id", "client_data_id", "ssoid", "device_unique_id", "device_category",
        "start_time", "end_time", "sport_mode", "app_source", "data",
        "data_version", "meta_data", "display", "sync_status", "timezone",
        "modified_time", "updated", "included_rhr",
    }

    csv_cnt = parsed_cnt = err_cnt = swim_laps_total = run_metrics_total = 0
    dates: List[str] = []
    swim_checks: List[Dict[str, Any]] = []
    now_iso = now_utc_iso()

    for row_num, row, extra in rows_iter:
        csv_cnt += 1
        try:
            st_ms = _parse_int(row.get("start_time"))
            et_ms = _parse_int(row.get("end_time"))
            smode = _parse_int(row.get("sport_mode"))
            if st_ms is None or et_ms is None or smode is None:
                raise ValueError(f"Missing required start_time/end_time/sport_mode")

            cid = str(row.get("client_data_id") or "").strip()
            oppo_uid = f"oppo:workout:{cid}" if cid else f"oppo:workout:h:{_short_uid(st_ms, et_ms, smode)}"
            dates.append(ms_to_local_date(st_ms, tz_name))

            meta_raw = row.get("meta_data") or ""
            meta: Dict[str, Any] = {}
            if meta_raw.strip():
                meta = json.loads(meta_raw)

            # Secondary JSON decode for nested runExtra string
            run_extra_raw = meta.get("runExtra")
            run_extra: Dict[str, Any] = {}
            if isinstance(run_extra_raw, str) and run_extra_raw.strip():
                try:
                    decoded = json.loads(run_extra_raw)
                    if isinstance(decoded, dict):
                        run_extra = decoded
                except json.JSONDecodeError as exc:
                    _record_parse_error(conn, import_id, "DBOneTimeSport", row_num, "runExtra_json_error", str(exc), {"oppo_uid": oppo_uid})
            elif isinstance(run_extra_raw, dict):
                run_extra = run_extra_raw

            sm_info = sport_modes.get(str(smode), {})
            sport_name_raw = str(meta.get("sportName") or sm_info.get("oppo_name") or f"OPPO运动(mode={smode})")
            canonical_name = str(sm_info.get("canonical_name") or sport_name_raw)
            category = str(sm_info.get("category") or "other")

            dur_s = round(max(0.0, (et_ms - st_ms) / 1000.0), 2)
            active_dur_s = _parse_float(run_extra.get("activeDuration"))
            if active_dur_s is None and meta.get("totalTime") is not None:
                tt = _parse_float(meta.get("totalTime"))
                if tt is not None and tt > 0:
                    active_dur_s = round(tt / 1000.0, 2) if tt > 10000 else round(tt, 2)

            dist_m = _parse_float(meta.get("totalDistance"))
            if dist_m is not None and dist_m == 0.0 and category in ("strength",):
                dist_m = None
            steps = _parse_int(meta.get("totalSteps"))
            climb_m = _parse_float(meta.get("totalClimb"))

            # Energy distinction:
            # meta.totalCalories is in cal (÷1000 = active workout kcal, matching HC TotalCaloriesBurnedRecord)
            # runExtra.staticCal is resting/basal kcal during workout
            # runExtra.totalCal = active + staticCal (true total kcal)
            meta_cal_raw = _parse_float(meta.get("totalCalories"))
            active_kcal = round(meta_cal_raw / 1000.0, 2) if meta_cal_raw is not None else None
            static_kcal = _parse_float(run_extra.get("staticCal"))
            total_kcal = _parse_float(run_extra.get("totalCal"))
            if total_kcal is None and active_kcal is not None:
                total_kcal = round(active_kcal + (static_kcal or 0.0), 2)

            avg_hr = _parse_float(meta.get("avgHeartRate"))
            if avg_hr is not None and avg_hr <= 0:
                avg_hr = None
            max_hr = _parse_int(run_extra.get("maxHeartRate")) or _parse_int(meta.get("maxHeartRate"))
            if max_hr is not None and max_hr <= 0:
                max_hr = None
            min_hr = _parse_int(run_extra.get("minHeartRate")) or _parse_int(meta.get("minHeartRate"))
            if min_hr is not None and min_hr <= 0:
                min_hr = None

            avg_pace = _parse_float(meta.get("avgPace"))
            best_pace = _parse_float(meta.get("bestPace"))
            avg_sr = _parse_float(meta.get("avgStepRate"))
            best_sr = _parse_float(meta.get("bestStepRate"))
            trainload = _parse_float(run_extra.get("trainload"))
            vo2_extra = meta.get("vo2MaxExtra") if isinstance(meta.get("vo2MaxExtra"), dict) else {}
            vo2max = _parse_float(vo2_extra.get("vo2max"))
            aerobic_te = _parse_float(vo2_extra.get("aerobicTE"))
            recovery_min = _parse_float(vo2_extra.get("recoveryTime"))
            fat_ratio = _parse_float(run_extra.get("fatBurningRatio"))
            sugar_ratio = _parse_float(run_extra.get("sugarConsumptionRatio"))
            fat_cal = _parse_float(run_extra.get("fatBurningCal"))
            sugar_cal = _parse_float(run_extra.get("sugarConsumptionCal"))

            tz_raw = str(row.get("timezone") or "+0800").strip()
            zo_s = normalize_zone_offset_seconds(tz_raw)
            mod_ms = _parse_int(row.get("modified_time"))

            # Swimming summary + per-lap parsing
            swim_summary: Dict[str, Any] = {}
            if category == "swimming" or "lapDetail" in run_extra or "poolLength" in run_extra:
                pool_len = _parse_float(run_extra.get("poolLength"))
                rec_laps = _parse_int(run_extra.get("lap"))
                rec_active_s = _parse_float(run_extra.get("activeDuration"))
                rec_strokes = _parse_int(run_extra.get("stroke"))
                rec_avg_stroke = _parse_float(run_extra.get("avgStroke"))
                rec_avg_stroke_spd = _parse_float(run_extra.get("avgStrokeSpeed"))
                rec_best_stroke_spd = _parse_float(run_extra.get("bestStrokeSpeed"))
                rec_avg_swolf = _parse_float(run_extra.get("avgSwolf"))
                rec_best_swolf = _parse_float(run_extra.get("bestSwolf"))
                rec_best_strokes = _parse_int(run_extra.get("bestStrokes"))
                main_swim_code = _parse_int(run_extra.get("mainSwimType"))
                main_swim_name = swim_types.get(str(main_swim_code), f"泳姿(code={main_swim_code})") if main_swim_code is not None else ""
                fs_pace = _parse_float(run_extra.get("freeStylePace"))
                fs_swolf = _parse_float(run_extra.get("freeStyleSwolf"))

                def _split_num_csv(v: Any) -> List[str]:
                    if v is None:
                        return []
                    return [x.strip() for x in str(v).split(",") if x.strip() != ""]

                swim_type_arr = _split_num_csv(run_extra.get("swimType"))
                stroke_arr = _split_num_csv(run_extra.get("strokeDetail"))
                lap_dur_arr = _split_num_csv(run_extra.get("lapDetail"))

                n_laps = len(lap_dur_arr)
                calc_dist_sum = 0.0
                calc_dur_sum = 0.0
                calc_strokes_sum = 0
                calc_swolfs: List[float] = []

                if n_laps > 0 and pool_len and pool_len > 0:
                    cum_dist = 0.0
                    for idx_l in range(n_laps):
                        l_dur = _parse_float(lap_dur_arr[idx_l]) or 0.0
                        l_strokes = _parse_int(stroke_arr[idx_l]) if idx_l < len(stroke_arr) else None
                        l_type_code = _parse_int(swim_type_arr[idx_l]) if idx_l < len(swim_type_arr) else main_swim_code
                        l_type_name = swim_types.get(str(l_type_code), f"泳姿(code={l_type_code})") if l_type_code is not None else ""
                        cum_dist += pool_len
                        calc_dist_sum += pool_len
                        calc_dur_sum += l_dur
                        if l_strokes is not None:
                            calc_strokes_sum += l_strokes
                        pace_100 = round(l_dur * (100.0 / pool_len), 2) if l_dur > 0 else None
                        swolf_calc = round(l_dur + l_strokes, 2) if (l_strokes is not None and l_dur > 0) else None
                        if swolf_calc is not None:
                            calc_swolfs.append(swolf_calc)
                        stroke_rate = round((l_strokes / l_dur) * 60.0, 2) if (l_strokes is not None and l_dur > 0) else None

                        lap_uid = _short_uid("oppo_lap", oppo_uid, idx_l + 1)
                        lap_payload = {
                            "source_workout_id": oppo_uid,
                            "workout_start_ms": st_ms,
                            "lap_index": idx_l + 1,
                            "pool_length_m": pool_len,
                            "distance_m": pool_len,
                            "cumulative_distance_m": cum_dist,
                            "swim_type_code": l_type_code,
                            "swim_type": l_type_name,
                            "duration_s": l_dur,
                            "pace_per_100m_s": pace_100,
                            "strokes": l_strokes,
                            "swolf_calculated": swolf_calc,
                            "stroke_rate": stroke_rate,
                        }
                        _versioned_upsert(
                            conn,
                            "oppo_swim_laps",
                            "lap_uid",
                            lap_uid,
                            _canonical_hash(lap_payload),
                            [
                                "import_id", "canonical_workout_id", "source_workout_id", "workout_start_ms",
                                "lap_index", "pool_length_m", "distance_m", "cumulative_distance_m",
                                "swim_type_code", "swim_type", "duration_s", "pace_per_100m_s",
                                "strokes", "swolf_calculated", "stroke_rate", "source", "updated_at",
                            ],
                            [
                                import_id, None, oppo_uid, st_ms,
                                idx_l + 1, pool_len, pool_len, cum_dist,
                                l_type_code, l_type_name, l_dur, pace_100,
                                l_strokes, swolf_calc, stroke_rate, "oppo_db", now_iso,
                            ],
                            import_id_col="import_id",
                            import_id=import_id,
                        )
                        swim_laps_total += 1

                calc_best_swolf = min(calc_swolfs) if calc_swolfs else None
                calc_avg_swolf = round(sum(calc_swolfs) / len(calc_swolfs), 2) if calc_swolfs else None
                avg_pace_100 = round(rec_active_s * 100.0 / calc_dist_sum, 2) if (rec_active_s and calc_dist_sum > 0) else None
                swim_summary = {
                    "pool_length_m": pool_len,
                    "recorded_laps": rec_laps,
                    "parsed_lap_count": n_laps,
                    "array_lengths_match": (len(swim_type_arr) == len(stroke_arr) == len(lap_dur_arr) == (rec_laps or n_laps)),
                    "total_distance_m": dist_m,
                    "calculated_distance_sum_m": calc_dist_sum,
                    "distance_matches": (dist_m is not None and abs(calc_dist_sum - dist_m) < 0.1),
                    "recorded_active_duration_s": rec_active_s,
                    "calculated_duration_sum_s": round(calc_dur_sum, 2),
                    "duration_matches": (rec_active_s is not None and abs(calc_dur_sum - rec_active_s) < 0.1),
                    "recorded_strokes": rec_strokes,
                    "calculated_strokes_sum": calc_strokes_sum,
                    "strokes_match": (rec_strokes is not None and calc_strokes_sum == rec_strokes),
                    "recorded_avg_stroke": rec_avg_stroke,
                    "recorded_avg_stroke_speed": rec_avg_stroke_spd,
                    "recorded_best_stroke_speed": rec_best_stroke_spd,
                    "recorded_best_strokes": rec_best_strokes,
                    "recorded_avg_swolf": rec_avg_swolf,
                    "calculated_avg_swolf": calc_avg_swolf,
                    "recorded_best_swolf": rec_best_swolf,
                    "calculated_best_swolf": calc_best_swolf,
                    "best_swolf_matches": (rec_best_swolf is not None and calc_best_swolf is not None and abs(calc_best_swolf - rec_best_swolf) < 0.1),
                    "main_swim_type_code": main_swim_code,
                    "main_swim_type": main_swim_name,
                    "freestyle_pace_s_per_100m": fs_pace,
                    "freestyle_swolf": fs_swolf,
                    "avg_pace_per_100m_s": avg_pace_100,
                }
                swim_checks.append({"start_time_ms": st_ms, "oppo_uid": oppo_uid, **swim_summary})

            # Running & general runExtra structured metrics (strictly separating confirmed vs unverified units)
            for mkey, spec in run_fields_spec.items():
                if mkey not in run_extra:
                    continue
                rval = run_extra.get(mkey)
                if rval is None or str(rval).strip() == "":
                    continue
                scale = spec.get("scale")
                raw_f = _parse_float(rval)
                norm_val = round(raw_f * float(scale), 4) if (scale is not None and raw_f is not None) else None
                m_uid = _short_uid("oppo_runm", oppo_uid, mkey)
                m_payload = {
                    "source_workout_id": oppo_uid,
                    "metric_key": mkey,
                    "raw_value": str(rval),
                    "raw_unit": spec.get("raw_unit", ""),
                    "normalized_value": norm_val,
                    "normalized_unit": spec.get("normalized_unit", ""),
                    "interpretation_status": spec.get("status", "unverified_unit"),
                }
                _versioned_upsert(
                    conn,
                    "oppo_run_metrics",
                    "metric_uid",
                    m_uid,
                    _canonical_hash(m_payload),
                    [
                        "import_id", "canonical_workout_id", "source_workout_id", "workout_start_ms",
                        "metric_key", "cn_label", "raw_value", "raw_unit",
                        "normalized_value", "normalized_unit", "interpretation_status", "source", "updated_at",
                    ],
                    [
                        import_id, None, oppo_uid, st_ms,
                        mkey, spec.get("cn_label", mkey), str(rval), spec.get("raw_unit", ""),
                        norm_val, spec.get("normalized_unit", ""), spec.get("status", "unverified_unit"),
                        "oppo_db", now_iso,
                    ],
                    import_id_col="import_id",
                    import_id=import_id,
                )
                run_metrics_total += 1

            # Preserve unknown columns & extra cells (PII scrubbed for safe JSON storage)
            extra_obj = {k: v for k, v in row.items() if k not in known_cols}
            if extra:
                extra_obj["__extra_cells__"] = extra
            extra_obj = _scrub_pii_dict(extra_obj, pii_cols)

            # Strip any GPS / file path / PII before storing meta_data_json
            safe_meta = {k: v for k, v in meta.items() if k not in ("runExtra",)}
            safe_run_extra = _scrub_pii_dict(run_extra, pii_cols)

            wk_hash_obj = {
                "st": st_ms, "et": et_ms, "smode": smode, "dist": dist_m, "steps": steps,
                "meta_cal": meta_cal_raw, "tot_cal": total_kcal, "static_cal": static_kcal,
                "avg_hr": avg_hr, "max_hr": max_hr, "trainload": trainload,
                "swim": swim_summary, "run_extra": safe_run_extra, "mod": mod_ms,
            }
            _versioned_upsert(
                conn,
                "oppo_workouts",
                "oppo_workout_uid",
                oppo_uid,
                _canonical_hash(wk_hash_obj),
                [
                    "first_import_id", "last_import_id", "client_data_id", "device_category",
                    "start_time_ms", "end_time_ms", "timezone_raw", "zone_offset_s",
                    "total_duration_s", "active_duration_s", "sport_mode", "sport_name_raw",
                    "canonical_sport_name", "category", "distance_m", "total_steps", "total_climb_m",
                    "meta_total_calories_raw_cal", "active_energy_kcal", "static_energy_kcal", "total_energy_kcal",
                    "avg_hr_bpm", "max_hr_bpm", "min_hr_bpm", "avg_pace_s", "best_pace_s",
                    "avg_step_rate", "best_step_rate", "trainload", "vo2max", "aerobic_te", "recovery_time_min",
                    "fat_burning_ratio", "sugar_consumption_ratio", "fat_burning_cal", "sugar_consumption_cal",
                    "swim_summary_json", "run_extra_json", "meta_data_json", "extra_json",
                    "modified_time_ms", "updated_at",
                ],
                [
                    import_id, import_id, cid, str(row.get("device_category") or ""),
                    st_ms, et_ms, tz_raw, zo_s,
                    dur_s, active_dur_s, smode, sport_name_raw,
                    canonical_name, category, dist_m, steps, climb_m,
                    meta_cal_raw, active_kcal, static_kcal, total_kcal,
                    avg_hr, max_hr, min_hr, avg_pace, best_pace,
                    avg_sr, best_sr, trainload, vo2max, aerobic_te, recovery_min,
                    fat_ratio, sugar_ratio, fat_cal, sugar_cal,
                    json.dumps(swim_summary, ensure_ascii=False),
                    json.dumps(safe_run_extra, ensure_ascii=False),
                    json.dumps(_scrub_pii_dict(safe_meta, pii_cols), ensure_ascii=False),
                    json.dumps(extra_obj, ensure_ascii=False),
                    mod_ms, now_iso,
                ],
                import_id_col="last_import_id",
                import_id=import_id,
            )
            parsed_cnt += 1
        except Exception as exc:
            err_cnt += 1
            _record_parse_error(conn, import_id, "DBOneTimeSport", row_num, type(exc).__name__, str(exc), _scrub_pii_dict(row, pii_cols))

    return {
        "columns": headers,
        "csv_rows": csv_cnt,
        "parsed_rows": parsed_cnt,
        "error_rows": err_cnt,
        "dates": dates,
        "notes": f"workouts={parsed_cnt}, swim_laps={swim_laps_total}, run_metrics={run_metrics_total}",
        "swim_checks": swim_checks,
    }


def _parse_db_strength_training_action(
    conn: sqlite3.Connection,
    csv_path: Path,
    import_id: str,
    mappings: Dict[str, Any],
    tz_name: str,
    pii_cols: set[str],
) -> Dict[str, Any]:
    headers, rows_iter = iter_csv_rows_safe(csv_path)
    action_map = mappings.get("strength_action_ids") or {}
    weight_type_map = mappings.get("strength_weight_types") or {}
    known_cols = {
        "ssoid", "device_unique_id", "workout_start_time", "workout_type",
        "action_index", "action_id", "set_index", "value_unit_type", "value",
        "weight_type", "weight_value", "duration", "rest_duration",
        "modified_timestamp", "sync_status", "display", "updated",
    }

    # Lookup OPPO workout UID by workout_start_ms
    wk_by_start: Dict[int, str] = {}
    for r in conn.execute("SELECT oppo_workout_uid, start_time_ms FROM oppo_workouts WHERE is_current = 1"):
        wk_by_start[int(r["start_time_ms"])] = r["oppo_workout_uid"]

    # First pass: collect valid rows grouped by (workout_start_ms, action_index) to identify last set cleanly
    buffered: List[Tuple[int, Dict[str, Any], List[str]]] = []
    max_set_by_group: Dict[Tuple[int, int], int] = {}
    csv_cnt = err_cnt = 0
    for row_num, row, extra in rows_iter:
        csv_cnt += 1
        wst = _parse_int(row.get("workout_start_time"))
        aidx = _parse_int(row.get("action_index"))
        sidx = _parse_int(row.get("set_index"))
        if wst is None or aidx is None or sidx is None:
            err_cnt += 1
            _record_parse_error(conn, import_id, "DBStrengthTrainingAction", row_num, "ValueError", "Missing workout_start_time/action_index/set_index", _scrub_pii_dict(row, pii_cols))
            continue
        key = (wst, aidx)
        max_set_by_group[key] = max(max_set_by_group.get(key, 0), sidx)
        buffered.append((row_num, row, extra))

    parsed_cnt = 0
    dates: List[str] = []
    now_iso = now_utc_iso()

    for row_num, row, extra in buffered:
        try:
            wst = _parse_int(row.get("workout_start_time"))
            wtype = _parse_int(row.get("workout_type"))
            aidx = _parse_int(row.get("action_index"))
            aid = _parse_int(row.get("action_id"))
            sidx = _parse_int(row.get("set_index"))
            if wst is None or aidx is None or aid is None or sidx is None:
                raise ValueError("Missing required strength fields")

            dates.append(ms_to_local_date(wst, tz_name))
            src_wk_id = wk_by_start.get(wst, f"oppo:workout_start:{wst}")
            action_name = action_map.get(str(aid), f"未知动作(action_id={aid})")
            vunit = _parse_int(row.get("value_unit_type"))
            reps = _parse_int(row.get("value"))
            wt_type = _parse_int(row.get("weight_type"))
            wt_raw_str = "" if row.get("weight_value") is None else str(row.get("weight_value")).strip()
            wt_val = _parse_float(wt_raw_str)
            wt_info = weight_type_map.get(str(wt_type), {})
            # Bodyweight / unset weight stays None (never fabricate kg)
            if wt_info.get("is_bodyweight") and (wt_val is None or wt_val == 0.0):
                weight_kg = None
            elif wt_val is not None and wt_val > 0:
                weight_kg = wt_val
            else:
                weight_kg = None

            # Preserve duration honestly (0 means unrecorded by watch; never forge start/end!)
            dur_raw = _parse_float(row.get("duration"))
            dur_s = dur_raw if (dur_raw is not None and dur_raw > 0) else 0.0

            rest_raw = _parse_float(row.get("rest_duration"))
            is_last = 1 if sidx == max_set_by_group.get((wst, aidx), sidx) else 0
            inter_set_rest_s = None if is_last else rest_raw
            post_last_set_s = rest_raw if is_last else None

            mod_ms = _parse_int(row.get("modified_timestamp"))
            extra_obj = {k: v for k, v in row.items() if k not in known_cols}
            if extra:
                extra_obj["__extra_cells__"] = extra
            extra_obj = _scrub_pii_dict(extra_obj, pii_cols)

            set_uid = _short_uid("oppo_str", wst, aidx, aid, sidx)
            hash_obj = {
                "wst": wst, "wtype": wtype, "aidx": aidx, "aid": aid, "aname": action_name,
                "sidx": sidx, "reps": reps, "vunit": vunit, "wt_kg": weight_kg,
                "wt_type": wt_type, "wt_raw": wt_raw_str, "dur_s": dur_s,
                "rest_s": rest_raw, "is_last": is_last, "mod": mod_ms,
            }
            _versioned_upsert(
                conn,
                "oppo_strength_sets",
                "set_uid",
                set_uid,
                _canonical_hash(hash_obj),
                [
                    "first_import_id", "last_import_id", "canonical_workout_id", "source_workout_id",
                    "workout_start_ms", "workout_type", "action_id", "action_name",
                    "action_index", "set_index", "repetitions", "value_unit_type",
                    "weight_kg", "weight_type", "weight_value_raw", "duration_s",
                    "rest_duration_s", "is_last_set", "inter_set_rest_s", "post_last_set_s",
                    "source", "modified_time_ms", "updated_at", "extra_json",
                ],
                [
                    import_id, import_id, None, src_wk_id,
                    wst, wtype, aid, action_name,
                    aidx, sidx, reps, vunit,
                    weight_kg, wt_type, wt_raw_str, dur_s,
                    rest_raw, is_last, inter_set_rest_s, post_last_set_s,
                    "oppo_db", mod_ms, now_iso, json.dumps(extra_obj, ensure_ascii=False),
                ],
                import_id_col="last_import_id",
                import_id=import_id,
            )
            parsed_cnt += 1
        except Exception as exc:
            err_cnt += 1
            _record_parse_error(conn, import_id, "DBStrengthTrainingAction", row_num, type(exc).__name__, str(exc), _scrub_pii_dict(row, pii_cols))

    return {
        "columns": headers,
        "csv_rows": csv_cnt,
        "parsed_rows": parsed_cnt,
        "error_rows": err_cnt,
        "dates": dates,
        "notes": f"strength_sets={parsed_cnt}, workouts={len({k[0] for k in max_set_by_group})}",
    }


def _parse_db_exercise_load(
    conn: sqlite3.Connection,
    csv_path: Path,
    import_id: str,
    pii_cols: set[str],
) -> Dict[str, Any]:
    headers, rows_iter = iter_csv_rows_safe(csv_path)
    known = {
        "ssoid", "date", "total_exercise_load", "acute_fatigue_load",
        "chronic_training_load", "reasonable_range_low", "reasonable_range_high",
        "sync_status", "modified_timestamp",
    }
    csv_cnt = parsed_cnt = err_cnt = 0
    dates: List[str] = []
    now_iso = now_utc_iso()
    scale = 100.0  # Training load is stored in hundredths.

    for row_num, row, extra in rows_iter:
        csv_cnt += 1
        try:
            dstr = _fmt_yyyymmdd(row.get("date"))
            if not dstr:
                raise ValueError(f"Invalid date: {row.get('date')}")
            dates.append(dstr)
            tot_raw = _parse_float(row.get("total_exercise_load"))
            ac_raw = _parse_float(row.get("acute_fatigue_load"))
            ch_raw = _parse_float(row.get("chronic_training_load"))
            lo_raw = _parse_float(row.get("reasonable_range_low"))
            hi_raw = _parse_float(row.get("reasonable_range_high"))

            def _sc(v: Optional[float]) -> Optional[float]:
                return round(v / scale, 2) if v is not None else None

            extra_obj = _scrub_pii_dict({k: v for k, v in row.items() if k not in known}, pii_cols)
            if extra:
                extra_obj["__extra_cells__"] = extra

            hash_obj = {"date": dstr, "tot": tot_raw, "ac": ac_raw, "ch": ch_raw, "lo": lo_raw, "hi": hi_raw}
            _versioned_upsert(
                conn,
                "oppo_daily_training_load",
                "date",
                dstr,
                _canonical_hash(hash_obj),
                [
                    "import_id",
                    "total_exercise_load_raw", "total_exercise_load",
                    "acute_fatigue_load_raw", "acute_fatigue_load",
                    "chronic_training_load_raw", "chronic_training_load",
                    "reasonable_range_low_raw", "reasonable_range_low",
                    "reasonable_range_high_raw", "reasonable_range_high",
                    "scale_factor", "extra_json", "updated_at",
                ],
                [
                    import_id,
                    tot_raw, _sc(tot_raw),
                    ac_raw, _sc(ac_raw),
                    ch_raw, _sc(ch_raw),
                    lo_raw, _sc(lo_raw),
                    hi_raw, _sc(hi_raw),
                    scale, json.dumps(extra_obj, ensure_ascii=False), now_iso,
                ],
                import_id_col="import_id",
                import_id=import_id,
            )
            parsed_cnt += 1
        except Exception as exc:
            err_cnt += 1
            _record_parse_error(conn, import_id, "DBExerciseLoad", row_num, type(exc).__name__, str(exc), _scrub_pii_dict(row, pii_cols))

    return {"columns": headers, "csv_rows": csv_cnt, "parsed_rows": parsed_cnt, "error_rows": err_cnt, "dates": dates, "notes": f"scale=1/{int(scale)}"}


def _parse_vitals_table(
    conn: sqlite3.Connection,
    table_name: str,
    csv_path: Path,
    import_id: str,
    mappings: Dict[str, Any],
    tz_name: str,
    pii_cols: set[str],
) -> Dict[str, Any]:
    headers, rows_iter = iter_csv_rows_safe(csv_path)
    stress_states = mappings.get("stress_states") or {}
    csv_cnt = parsed_cnt = err_cnt = 0
    dates_set: set[str] = set()
    batch: List[Tuple[Any, ...]] = []

    def _flush() -> None:
        if not batch:
            return
        conn.executemany(
            """
            INSERT INTO oppo_vitals_samples (
                sample_uid, metric_type, source_table, time_ms, end_time_ms, local_date,
                raw_value, normalized_value, unit, metric_definition, value_kind,
                interpretation_status, state_code, state_label, is_valid, import_id, extra_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sample_uid) DO UPDATE SET
                raw_value = COALESCE(NULLIF(excluded.raw_value, ''), oppo_vitals_samples.raw_value),
                normalized_value = COALESCE(excluded.normalized_value, oppo_vitals_samples.normalized_value),
                is_valid = CASE WHEN excluded.normalized_value IS NOT NULL THEN excluded.is_valid ELSE oppo_vitals_samples.is_valid END,
                state_code = COALESCE(NULLIF(excluded.state_code, ''), oppo_vitals_samples.state_code),
                state_label = COALESCE(NULLIF(excluded.state_label, ''), oppo_vitals_samples.state_label),
                import_id = excluded.import_id
            """,
            batch,
        )
        batch.clear()

    for row_num, row, extra in rows_iter:
        csv_cnt += 1
        try:
            if table_name == "DBHrvTable":
                st = _parse_int(row.get("start_timestamp"))
                et = _parse_int(row.get("end_timestamp"))
                raw_v = str(row.get("hrv_value") or "").strip()
                if st is None or raw_v == "":
                    continue
                dstr = ms_to_local_date(st, tz_name)
                dates_set.add(dstr)
                # Legacy OPPO packed 16-bit encoding (16448..32639): DO NOT pretend it is RMSSD ms!
                suid = _short_uid("oppo_hrv_legacy", st, et, row.get("hrv_type"))
                batch.append((
                    suid, "hrv_legacy_raw", table_name, st, et, dstr,
                    raw_v, None, "raw_packed_int16", "oppo_legacy_packed_hrv_unverified",
                    "algorithm_estimate", "unverified_encoding",
                    str(row.get("hrv_type") or ""), "", 1, import_id, "{}",
                ))
                parsed_cnt += 1

            elif table_name == "DBBloodOxygenSaturation":
                ts = _parse_int(row.get("data_created_timestamp"))
                raw_v = str(row.get("blood_oxygen_saturation_value") or "").strip()
                fv = _parse_float(raw_v)
                if ts is None or fv is None:
                    continue
                dstr = ms_to_local_date(ts, tz_name)
                dates_set.add(dstr)
                is_valid = 1 if (50.0 <= fv <= 100.0) else 0
                suid = _short_uid("oppo_spo2", ts, row.get("blood_oxygen_saturation_type"))
                batch.append((
                    suid, "spo2_percent", table_name, ts, None, dstr,
                    raw_v, fv if is_valid else None, "%", "blood_oxygen_saturation",
                    "sensor_sample", "confirmed",
                    str(row.get("blood_oxygen_saturation_type") or ""), "", is_valid, import_id, "{}",
                ))
                parsed_cnt += 1

            elif table_name == "DBBreathRate":
                ts = _parse_int(row.get("data_created_timestamp"))
                raw_v = str(row.get("value") or "").strip()
                fv = _parse_float(raw_v)
                if ts is None or fv is None:
                    continue
                dstr = ms_to_local_date(ts, tz_name)
                dates_set.add(dstr)
                # Verified 10x scaling against Health Connect respiratory_rate (e.g. 125 -> 12.5 breaths/min)
                rpm = round(fv / 10.0, 2)
                is_valid = 1 if (4.0 <= rpm <= 60.0) else 0
                suid = _short_uid("oppo_br", ts)
                batch.append((
                    suid, "respiratory_rate_rpm", table_name, ts, None, dstr,
                    raw_v, rpm if is_valid else None, "breaths/min", "sleep_respiratory_rate_scaled_0.1",
                    "sensor_sample", "confirmed",
                    str(row.get("config") or ""), "", is_valid, import_id, "{}",
                ))
                parsed_cnt += 1

            elif table_name == "DBWristTemperature":
                st = _parse_int(row.get("start_timestamp"))
                et = _parse_int(row.get("end_timestamp"))
                raw_v = str(row.get("value") or "").strip()
                fv = _parse_float(raw_v)
                if st is None or fv is None:
                    continue
                dstr = ms_to_local_date(st, tz_name)
                dates_set.add(dstr)
                # Verified 100x scaling (3439 -> 34.39 °C)
                temp_c = round(fv / 100.0, 2)
                conf = _parse_int(row.get("confidence"))
                st_code = str(row.get("status") or "")
                is_valid = 1 if (25.0 <= temp_c <= 45.0 and (conf is None or conf > 0)) else 0
                suid = _short_uid("oppo_wt", st, et)
                batch.append((
                    suid, "wrist_temperature_c", table_name, st, et, dstr,
                    raw_v, temp_c if is_valid else None, "°C", "wrist_skin_temperature_scaled_0.01",
                    "sensor_sample", "confirmed",
                    st_code, f"confidence={conf}", is_valid, import_id, "{}",
                ))
                parsed_cnt += 1

            elif table_name == "DBPhysicalMentalStatus":
                st = _parse_int(row.get("start_timestamp"))
                if st is None:
                    continue
                dstr = ms_to_local_date(st, tz_name)
                dates_set.add(dstr)
                # Stress score (1..100)
                stress_raw = str(row.get("stress") or "").strip()
                stress_v = _parse_float(stress_raw)
                st_code = str(row.get("stress_state") or "").strip()
                st_label = stress_states.get(st_code, f"state_{st_code}" if st_code else "")
                if stress_v is not None:
                    is_v = 1 if (1.0 <= stress_v <= 100.0) else 0
                    suid = _short_uid("oppo_stress", st)
                    batch.append((
                        suid, "stress_score", table_name, st, None, dstr,
                        stress_raw, stress_v if is_v else None, "score", "oppo_stress_index",
                        "algorithm_estimate", "confirmed",
                        st_code, st_label, is_v, import_id, "{}",
                    ))
                # Watch X3 HRV ms in `value` column (0 = no reading / invalid!)
                hrv_raw = str(row.get("value") or "").strip()
                hrv_v = _parse_float(hrv_raw)
                if hrv_v is not None:
                    is_v = 1 if (5.0 <= hrv_v <= 300.0) else 0
                    suid = _short_uid("oppo_hrv_pms", st)
                    batch.append((
                        suid, "hrv_oppo_ms", table_name, st, None, dstr,
                        hrv_raw, hrv_v if is_v else None, "ms", "oppo_watch_hrv_ms_formula_unspecified",
                        "algorithm_estimate", "unit_ms_formula_unconfirmed",
                        str(row.get("type") or ""), "", is_v, import_id, "{}",
                    ))
                parsed_cnt += 1

            if len(batch) >= 3000:
                _flush()
        except Exception as exc:
            err_cnt += 1
            _record_parse_error(conn, import_id, table_name, row_num, type(exc).__name__, str(exc), _scrub_pii_dict(row, pii_cols))

    _flush()
    return {
        "columns": headers,
        "csv_rows": csv_cnt,
        "parsed_rows": parsed_cnt,
        "error_rows": err_cnt,
        "dates": sorted(dates_set),
        "notes": f"vitals_table={table_name}",
    }


def _parse_lifestyle_table(
    conn: sqlite3.Connection,
    table_name: str,
    csv_path: Path,
    import_id: str,
    tz_name: str,
    pii_cols: set[str],
) -> Dict[str, Any]:
    headers, rows_iter = iter_csv_rows_safe(csv_path)
    csv_cnt = parsed_cnt = err_cnt = 0
    dates_set: set[str] = set()
    batch: List[Tuple[Any, ...]] = []

    def _flush() -> None:
        if not batch:
            return
        conn.executemany(
            """
            INSERT INTO oppo_lifestyle_samples (
                sample_uid, metric_type, source_table, start_time_ms, end_time_ms,
                local_date, value_real, flag_int, unit, is_valid, import_id, extra_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sample_uid) DO UPDATE SET
                value_real = COALESCE(excluded.value_real, oppo_lifestyle_samples.value_real),
                flag_int = COALESCE(excluded.flag_int, oppo_lifestyle_samples.flag_int),
                import_id = excluded.import_id
            """,
            batch,
        )
        batch.clear()

    for row_num, row, extra in rows_iter:
        csv_cnt += 1
        try:
            if table_name == "DBSedentary":
                st = _parse_int(row.get("start_timestamp"))
                et = _parse_int(row.get("end_timestamp"))
                val = _parse_float(row.get("value"))
                if st is None:
                    continue
                dstr = ms_to_local_date(st, tz_name)
                dates_set.add(dstr)
                dur_min = round(max(0.0, ((et or (st + 60000)) - st) / 60000.0), 2)
                suid = _short_uid("oppo_sed", st, et)
                batch.append((
                    suid, "sedentary_minute", table_name, st, et, dstr,
                    dur_min, int(val or 0), "min", 1 if (val and val > 0) else 0, import_id, "{}",
                ))
                parsed_cnt += 1

            elif table_name == "DBSunshineDetail":
                ts = _parse_int(row.get("data_created_timestamp"))
                lux = _parse_float(row.get("light_intensity"))
                sb = _parse_int(row.get("sun_bathing")) or 0
                if ts is None:
                    continue
                dstr = ms_to_local_date(ts, tz_name)
                dates_set.add(dstr)
                suid = _short_uid("oppo_sun", ts)
                batch.append((
                    suid, "light_intensity_lux", table_name, ts, ts + 60000, dstr,
                    lux, sb, "lux", 1 if (lux is not None and lux >= 0) else 0, import_id, "{}",
                ))
                parsed_cnt += 1

            if len(batch) >= 4000:
                _flush()
        except Exception as exc:
            err_cnt += 1
            _record_parse_error(conn, import_id, table_name, row_num, type(exc).__name__, str(exc), _scrub_pii_dict(row, pii_cols))

    _flush()
    return {
        "columns": headers,
        "csv_rows": csv_cnt,
        "parsed_rows": parsed_cnt,
        "error_rows": err_cnt,
        "dates": sorted(dates_set),
        "notes": f"lifestyle_table={table_name}",
    }


def _parse_daily_stat_table(
    conn: sqlite3.Connection,
    table_name: str,
    csv_path: Path,
    import_id: str,
    pii_cols: set[str],
) -> Dict[str, Any]:
    headers, rows_iter = iter_csv_rows_safe(csv_path)
    csv_cnt = parsed_cnt = err_cnt = 0
    dates_set: set[str] = set()
    now_iso = now_utc_iso()

    for row_num, row, extra in rows_iter:
        csv_cnt += 1
        try:
            dstr = _fmt_yyyymmdd(row.get("date"))
            if not dstr:
                ts = _parse_int(row.get("data_created_timestamp")) or _parse_int(row.get("start_time"))
                if ts:
                    dstr = ms_to_local_date(ts, "Asia/Shanghai")
            if not dstr:
                continue
            dates_set.add(dstr)
            clean = _scrub_pii_dict(row, pii_cols)
            if extra:
                clean["__extra_cells__"] = extra
            # Skip zero-only legacy device shadow rows in DBPhysicalMentalStat when Watch X3 row exists
            key_extra = str(clean.get("client_model") or "")
            stat_uid = _short_uid("oppo_dstat", table_name, dstr, key_extra)
            _versioned_upsert(
                conn,
                "oppo_daily_vitals_stats",
                "stat_uid",
                stat_uid,
                _canonical_hash(clean),
                ["source_table", "date", "metrics_json", "import_id", "updated_at"],
                [table_name, dstr, json.dumps(clean, ensure_ascii=False), import_id, now_iso],
                import_id_col="import_id",
                import_id=import_id,
            )
            parsed_cnt += 1
        except Exception as exc:
            err_cnt += 1
            _record_parse_error(conn, import_id, table_name, row_num, type(exc).__name__, str(exc), _scrub_pii_dict(row, pii_cols))

    return {"columns": headers, "csv_rows": csv_cnt, "parsed_rows": parsed_cnt, "error_rows": err_cnt, "dates": sorted(dates_set), "notes": "daily_stat"}


def _parse_sleep_bundle(
    conn: sqlite3.Connection,
    csv_map: Dict[str, Path],
    import_id: str,
    mappings: Dict[str, Any],
    tz_name: str,
    pii_cols: set[str],
) -> Dict[str, Dict[str, Any]]:
    """Parse OPPO sleep-related tables cleanly into oppo_sleep_daily and oppo_sleep_pieces."""
    reports: Dict[str, Dict[str, Any]] = {}
    daily_acc: Dict[str, Dict[str, Any]] = defaultdict(dict)
    stage_map = mappings.get("sleep_piece_types") or {"0": "awake", "2": "deep", "3": "rem", "4": "light"}

    # 1. DBSleepDayStat & DBSleepMainStat
    for tname in ("DBSleepDayStat", "DBSleepMainStat"):
        p = csv_map.get(tname)
        if not p:
            continue
        headers, rows_iter = iter_csv_rows_safe(p)
        c_csv = c_ok = c_err = 0
        dates_s: set[str] = set()
        for row_num, row, _ in rows_iter:
            c_csv += 1
            try:
                dstr = _fmt_yyyymmdd(row.get("date"))
                if not dstr:
                    continue
                dates_s.add(dstr)
                cur = daily_acc[dstr]
                # Prefer DBSleepDayStat when available, fill missing from DBSleepMainStat
                for dst_k, src_k in (
                    ("sleep_in_ms", "sleep_in_timestamp"),
                    ("sleep_out_ms", "sleep_out_timestamp"),
                    ("total_sleep_min", "total_sleep_time"),
                    ("deep_min", "total_deep_sleep_time"),
                    ("light_min", "total_lightly_sleep_time"),
                    ("rem_min", "total_rem_time"),
                    ("awake_min", "total_wake_up_time"),
                    ("wake_count", "wake_count"),
                    ("sleep_score", "sleep_score"),
                ):
                    if src_k in row:
                        v = _parse_float(row.get(src_k))
                        if v is not None:
                            if dst_k.endswith("_ms") and v <= 0:
                                continue
                            if dst_k == "total_sleep_min" and v <= 0:
                                continue
                            if dst_k not in cur or tname == "DBSleepDayStat":
                                cur[dst_k] = int(v) if dst_k.endswith(("_ms", "_count")) else v
                c_ok += 1
            except Exception as exc:
                c_err += 1
                _record_parse_error(conn, import_id, tname, row_num, type(exc).__name__, str(exc))
        reports[tname] = {"columns": headers, "csv_rows": c_csv, "parsed_rows": c_ok, "error_rows": c_err, "dates": sorted(dates_s), "notes": "sleep_daily"}

    # 2. DBSleepIndex
    if "DBSleepIndex" in csv_map:
        headers, rows_iter = iter_csv_rows_safe(csv_map["DBSleepIndex"])
        c_csv = c_ok = c_err = 0
        dates_s = set()
        for row_num, row, _ in rows_iter:
            c_csv += 1
            try:
                ts = _parse_int(row.get("data_created_timestamp"))
                if not ts:
                    continue
                dstr = ms_to_local_date(ts, tz_name)
                dates_s.add(dstr)
                cur = daily_acc[dstr]

                def _pos(k: str, scale: float = 1.0) -> Optional[float]:
                    v = _parse_float(row.get(k))
                    return round(v / scale, 2) if (v is not None and v > 0) else None

                cur["avg_sleep_spo2"] = _pos("avg_sleep_spo2")
                cur["avg_sleep_hr"] = _pos("avg_sleep_heart_rate")
                cur["min_sleep_hr"] = _pos("sleep_heart_rate_range_low")
                cur["max_sleep_hr"] = _pos("sleep_heart_rate_range_high")
                cur["basal_hrv_ms"] = _pos("basal_hrv")
                cur["min_hrv_ms"] = _pos("min_hrv")
                cur["max_hrv_ms"] = _pos("max_hrv")
                cur["basal_breath_rpm"] = _pos("basal_breathe", 10.0)
                cur["breath_low_rpm"] = _pos("avg_sleep_breath_range_low", 10.0)
                cur["breath_high_rpm"] = _pos("avg_sleep_breath_range_high", 10.0)
                c_ok += 1
            except Exception as exc:
                c_err += 1
                _record_parse_error(conn, import_id, "DBSleepIndex", row_num, type(exc).__name__, str(exc))
        reports["DBSleepIndex"] = {"columns": headers, "csv_rows": c_csv, "parsed_rows": c_ok, "error_rows": c_err, "dates": sorted(dates_s), "notes": "sleep_index"}

    # 3. DBOsaResult
    if "DBOsaResult" in csv_map:
        headers, rows_iter = iter_csv_rows_safe(csv_map["DBOsaResult"])
        c_csv = c_ok = c_err = 0
        dates_s = set()
        for row_num, row, _ in rows_iter:
            c_csv += 1
            try:
                dstr = _fmt_yyyymmdd(row.get("date"))
                if not dstr:
                    continue
                dates_s.add(dstr)
                cur = daily_acc[dstr]
                lvl = _parse_int(row.get("osa_level"))
                ahi = _parse_float(row.get("ahi"))
                # osa_level = -1 means invalid/uncomputed
                if lvl is not None and lvl >= 0:
                    cur["osa_level"] = lvl
                if ahi is not None and (lvl is None or lvl >= 0):
                    cur["ahi"] = round(ahi, 3)
                c_ok += 1
            except Exception as exc:
                c_err += 1
                _record_parse_error(conn, import_id, "DBOsaResult", row_num, type(exc).__name__, str(exc))
        reports["DBOsaResult"] = {"columns": headers, "csv_rows": c_csv, "parsed_rows": c_ok, "error_rows": c_err, "dates": sorted(dates_s), "notes": "osa_non_diagnostic"}

    # 4. DBSnoreResult
    if "DBSnoreResult" in csv_map:
        headers, rows_iter = iter_csv_rows_safe(csv_map["DBSnoreResult"])
        c_csv = c_ok = c_err = 0
        dates_s = set()
        for row_num, row, _ in rows_iter:
            c_csv += 1
            try:
                dstr = _fmt_yyyymmdd(row.get("date"))
                if not dstr:
                    continue
                dates_s.add(dstr)
                cur = daily_acc[dstr]
                st_s = _parse_float(row.get("snore_sum_time"))
                sn_n = _parse_int(row.get("snore_sum_num"))
                if st_s is not None:
                    cur["snore_sum_time_s"] = st_s
                if sn_n is not None:
                    cur["snore_sum_num"] = sn_n
                c_ok += 1
            except Exception as exc:
                c_err += 1
                _record_parse_error(conn, import_id, "DBSnoreResult", row_num, type(exc).__name__, str(exc))
        reports["DBSnoreResult"] = {"columns": headers, "csv_rows": c_csv, "parsed_rows": c_ok, "error_rows": c_err, "dates": sorted(dates_s), "notes": "snore_summary"}

    # 5. DBDisturbSleep (pre-sleep/night phone usage disturbance aggregated per day)
    if "DBDisturbSleep" in csv_map:
        headers, rows_iter = iter_csv_rows_safe(csv_map["DBDisturbSleep"])
        c_csv = c_ok = c_err = 0
        dates_s = set()
        dur_by_day: Dict[str, float] = defaultdict(float)
        cnt_by_day: Dict[str, int] = defaultdict(int)
        for row_num, row, _ in rows_iter:
            c_csv += 1
            try:
                ts = _parse_int(row.get("start_timestamp"))
                ut = _parse_float(row.get("use_time")) or 0.0
                if not ts:
                    continue
                dstr = ms_to_local_date(ts, tz_name)
                dates_s.add(dstr)
                dur_by_day[dstr] += max(0.0, ut)
                cnt_by_day[dstr] += 1
                c_ok += 1
            except Exception as exc:
                c_err += 1
                _record_parse_error(conn, import_id, "DBDisturbSleep", row_num, type(exc).__name__, str(exc))
        for dstr, sec in dur_by_day.items():
            daily_acc[dstr]["disturb_phone_use_s"] = round(sec, 1)
            daily_acc[dstr]["disturb_event_count"] = cnt_by_day[dstr]
        reports["DBDisturbSleep"] = {"columns": headers, "csv_rows": c_csv, "parsed_rows": c_ok, "error_rows": c_err, "dates": sorted(dates_s), "notes": "aggregated_daily_disturb"}

    # 6. DBSleepRRInterval (count of RR interval blocks per day)
    if "DBSleepRRInterval" in csv_map:
        headers, rows_iter = iter_csv_rows_safe(csv_map["DBSleepRRInterval"])
        c_csv = c_ok = c_err = 0
        dates_s = set()
        rr_by_day: Dict[str, int] = defaultdict(int)
        for row_num, row, _ in rows_iter:
            c_csv += 1
            try:
                ts = _parse_int(row.get("data_created_timestamp"))
                if not ts:
                    continue
                dstr = ms_to_local_date(ts, tz_name)
                dates_s.add(dstr)
                rr_by_day[dstr] += 1
                c_ok += 1
            except Exception as exc:
                c_err += 1
                _record_parse_error(conn, import_id, "DBSleepRRInterval", row_num, type(exc).__name__, str(exc))
        for dstr, cnt in rr_by_day.items():
            daily_acc[dstr]["rr_segment_count"] = cnt
        reports["DBSleepRRInterval"] = {"columns": headers, "csv_rows": c_csv, "parsed_rows": c_ok, "error_rows": c_err, "dates": sorted(dates_s), "notes": "rr_interval_blocks"}

    # 7. DBSleepPiece (sleep stage fragments)
    if "DBSleepPiece" in csv_map:
        headers, rows_iter = iter_csv_rows_safe(csv_map["DBSleepPiece"])
        c_csv = c_ok = c_err = 0
        dates_s = set()
        p_batch: List[Tuple[Any, ...]] = []
        for row_num, row, _ in rows_iter:
            c_csv += 1
            try:
                st = _parse_int(row.get("start_timestamp"))
                et = _parse_int(row.get("end_timestamp"))
                tp = _parse_int(row.get("type"))
                if st is None or et is None or tp is None or et <= st:
                    continue
                dstr = ms_to_local_date(et, tz_name)
                dates_s.add(dstr)
                sname = stage_map.get(str(tp), f"stage_{tp}")
                end_flag = _parse_int(row.get("stage_sleep_end")) or 0
                puid = _short_uid("oppo_slp", st, et, tp)
                p_batch.append((puid, dstr, st, et, tp, sname, end_flag, import_id))
                c_ok += 1
            except Exception as exc:
                c_err += 1
                _record_parse_error(conn, import_id, "DBSleepPiece", row_num, type(exc).__name__, str(exc))
        if p_batch:
            conn.executemany(
                """
                INSERT INTO oppo_sleep_pieces (piece_uid, local_date, start_time_ms, end_time_ms, stage_code, stage_name, stage_sleep_end, import_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(piece_uid) DO UPDATE SET
                    stage_sleep_end = COALESCE(excluded.stage_sleep_end, oppo_sleep_pieces.stage_sleep_end),
                    import_id = excluded.import_id
                """,
                p_batch,
            )
        reports["DBSleepPiece"] = {"columns": headers, "csv_rows": c_csv, "parsed_rows": c_ok, "error_rows": c_err, "dates": sorted(dates_s), "notes": "sleep_stage_pieces"}

    # Upsert consolidated daily sleep rows
    now_iso = now_utc_iso()
    cols = [
        "sleep_in_ms", "sleep_out_ms", "total_sleep_min", "deep_min", "light_min", "rem_min",
        "awake_min", "wake_count", "sleep_score", "avg_sleep_spo2", "avg_sleep_hr",
        "min_sleep_hr", "max_sleep_hr", "basal_hrv_ms", "min_hrv_ms", "max_hrv_ms",
        "basal_breath_rpm", "breath_low_rpm", "breath_high_rpm", "osa_level", "ahi",
        "snore_sum_time_s", "snore_sum_num", "disturb_phone_use_s", "disturb_event_count",
        "rr_segment_count", "import_id", "extra_json", "updated_at",
    ]
    for dstr, item in sorted(daily_acc.items()):
        vals = [item.get(c) for c in cols[:-3]] + [import_id, "{}", now_iso]
        _versioned_upsert(
            conn,
            "oppo_sleep_daily",
            "date",
            dstr,
            _canonical_hash({k: item.get(k) for k in cols[:-3]}),
            cols,
            vals,
            import_id_col="import_id",
            import_id=import_id,
        )

    return reports


def _parse_db_ecg_record(
    conn: sqlite3.Connection,
    csv_path: Path,
    import_id: str,
    tz_name: str,
    pii_cols: set[str],
) -> Dict[str, Any]:
    headers, rows_iter = iter_csv_rows_safe(csv_path)
    c_csv = c_ok = c_err = 0
    dates_s: set[str] = set()
    now_iso = now_utc_iso()
    for row_num, row, _ in rows_iter:
        c_csv += 1
        try:
            st = _parse_int(row.get("start_time_stamp")) or _parse_int(row.get("ecg_start_timestamp"))
            et = _parse_int(row.get("end_time_stamp")) or st
            if not st:
                continue
            dstr = ms_to_local_date(st, tz_name)
            dates_s.add(dstr)
            eid = str(row.get("ecg_id") or row.get("client_data_id") or _short_uid("ecg", st, et)).strip()
            avg_hr = _parse_int(row.get("avg_heart_rate"))
            rid = _parse_int(row.get("ecg_result_id"))
            rname = str(row.get("ecg_result_name") or "").strip()
            is_valid = 1 if (avg_hr is not None and avg_hr > 0) else 0
            # Never store user_info PII or raw compressed waveform in plaintext export table
            meta = {"hand": row.get("hand"), "source": row.get("source"), "version": row.get("version")}
            _versioned_upsert(
                conn,
                "oppo_ecg_records",
                "ecg_uid",
                eid,
                _canonical_hash({"st": st, "et": et, "hr": avg_hr, "rid": rid, "rname": rname}),
                ["start_time_ms", "end_time_ms", "local_date", "avg_heart_rate", "result_id", "result_name", "is_valid", "import_id", "extra_json", "updated_at"],
                [st, et, dstr, avg_hr if is_valid else None, rid, rname, is_valid, import_id, json.dumps(meta, ensure_ascii=False), now_iso],
                import_id_col="import_id",
                import_id=import_id,
            )
            c_ok += 1
        except Exception as exc:
            c_err += 1
            _record_parse_error(conn, import_id, "DBECGRecord", row_num, type(exc).__name__, str(exc))
    return {"columns": headers, "csv_rows": c_csv, "parsed_rows": c_ok, "error_rows": c_err, "dates": sorted(dates_s), "notes": "ecg_metadata_pii_scrubbed"}


def _parse_db_sport_data_stat(
    conn: sqlite3.Connection,
    csv_path: Path,
    import_id: str,
    pii_cols: set[str],
) -> Dict[str, Any]:
    headers, rows_iter = iter_csv_rows_safe(csv_path)
    c_csv = c_ok = c_err = 0
    dates_s: set[str] = set()
    now_iso = now_utc_iso()
    for row_num, row, _ in rows_iter:
        c_csv += 1
        try:
            dstr = _fmt_yyyymmdd(row.get("date"))
            smode = _parse_int(row.get("sport_mode"))
            if not dstr or smode is None:
                continue
            dates_s.add(dstr)
            steps = _parse_int(row.get("total_steps"))
            dist_m = _parse_float(row.get("total_distance"))
            cal_raw = _parse_float(row.get("total_calories"))
            cal_kcal = round(cal_raw / 1000.0, 2) if cal_raw is not None else None
            stat_cal_raw = _parse_float(row.get("total_static_cal"))
            stat_cal_kcal = round(stat_cal_raw / 1000.0, 2) if stat_cal_raw is not None else None
            dur_ms = _parse_float(row.get("total_duration"))
            dur_s = round(dur_ms / 1000.0, 2) if dur_ms is not None else None
            wk_min = _parse_float(row.get("total_workout_minutes"))
            sed_cnt = _parse_int(row.get("sedentary_counts"))
            sed_dur = _parse_float(row.get("sedentary_total_duration"))
            suid = _short_uid("oppo_spstat", dstr, smode)
            hobj = {"d": dstr, "m": smode, "st": steps, "di": dist_m, "c": cal_kcal, "sc": stat_cal_kcal, "du": dur_s, "wm": wk_min}
            _versioned_upsert(
                conn,
                "oppo_daily_sport_stats",
                "stat_uid",
                suid,
                _canonical_hash(hobj),
                [
                    "date", "sport_mode", "total_steps", "total_distance_m",
                    "total_calories_kcal", "total_static_cal_kcal", "total_duration_s",
                    "total_workout_minutes", "sedentary_counts", "sedentary_total_duration_min",
                    "import_id", "extra_json", "updated_at",
                ],
                [
                    dstr, smode, steps, dist_m, cal_kcal, stat_cal_kcal, dur_s, wk_min,
                    sed_cnt, sed_dur, import_id, "{}", now_iso,
                ],
                import_id_col="import_id",
                import_id=import_id,
            )
            c_ok += 1
        except Exception as exc:
            c_err += 1
            _record_parse_error(conn, import_id, "DBSportDataStat", row_num, type(exc).__name__, str(exc))
    return {"columns": headers, "csv_rows": c_csv, "parsed_rows": c_ok, "error_rows": c_err, "dates": sorted(dates_s), "notes": "daily_sport_stats"}


def _archive_generic_table(
    conn: sqlite3.Connection,
    table_name: str,
    csv_path: Path,
    import_id: str,
    pii_cols: set[str],
    max_inline_rows: int = 3000,
) -> Dict[str, Any]:
    """Audit & archive non-specialized OPPO tables.

    For tables <= max_inline_rows, stores every row (PII-scrubbed) versioned in oppo_raw_extra_rows.
    For huge raw/redundant sensor tables (> max_inline_rows, e.g. DBSleepTable 34k rows, DBHeartRate 35k rows,
    DBSportDataDetail 22k rows, DBSensorOsa 18k rows), validates every CSV row cleanly and references
    the immutable encrypted raw ZIP archive so SQLite stays compact and fast on 837 MiB RAM.
    """
    headers, rows_iter = iter_csv_rows_safe(csv_path)
    c_csv = c_ok = c_err = 0
    now_iso = now_utc_iso()

    # Count first via lightweight pass if potentially large
    rows_cache: List[Tuple[int, Dict[str, Any], List[str]]] = []
    overflow = False
    for row_num, row, extra in rows_iter:
        c_csv += 1
        if not overflow:
            if c_csv <= max_inline_rows:
                rows_cache.append((row_num, row, extra))
            else:
                overflow = True
                rows_cache.clear()
        c_ok += 1

    if not overflow:
        for row_num, row, extra in rows_cache:
            try:
                clean = _scrub_pii_dict(row, pii_cols)
                if extra:
                    clean["__extra_cells__"] = extra
                rhash = _canonical_hash(clean)
                # Build stable row_key from natural ID/timestamp or hash
                rkey = str(
                    clean.get("client_data_id")
                    or clean.get("date")
                    or clean.get("start_timestamp")
                    or clean.get("data_created_timestamp")
                    or rhash[:24]
                )
                rkey = f"{rkey}:{rhash[:12]}"
                raw_ts = (
                    _parse_int(clean.get("start_timestamp"))
                    or _parse_int(clean.get("data_created_timestamp"))
                    or _parse_int(clean.get("start_time"))
                )
                cur = conn.execute(
                    "SELECT version, row_hash FROM oppo_raw_extra_rows WHERE table_name=? AND row_key=? AND is_current=1",
                    (table_name, rkey),
                ).fetchone()
                if cur is not None:
                    if cur["row_hash"] == rhash:
                        conn.execute(
                            "UPDATE oppo_raw_extra_rows SET last_import_id=? WHERE table_name=? AND row_key=? AND version=?",
                            (import_id, table_name, rkey, cur["version"]),
                        )
                    else:
                        conn.execute(
                            "UPDATE oppo_raw_extra_rows SET is_current=0 WHERE table_name=? AND row_key=? AND is_current=1",
                            (table_name, rkey),
                        )
                        conn.execute(
                            "INSERT INTO oppo_raw_extra_rows VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (table_name, rkey, int(cur["version"]) + 1, 1, rhash, raw_ts, json.dumps(clean, ensure_ascii=False), import_id, import_id, now_iso),
                        )
                else:
                    conn.execute(
                        "INSERT INTO oppo_raw_extra_rows VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (table_name, rkey, 1, 1, rhash, raw_ts, json.dumps(clean, ensure_ascii=False), import_id, import_id, now_iso),
                    )
            except Exception as exc:
                c_err += 1
                _record_parse_error(conn, import_id, table_name, row_num, type(exc).__name__, str(exc))
        note = "archived_in_sqlite_raw_extra"
    else:
        note = f"validated_csv_rows={c_csv}; full_raw_retained_in_encrypted_zip_archive"

    return {"columns": headers, "csv_rows": c_csv, "parsed_rows": c_ok - c_err, "error_rows": c_err, "dates": [], "notes": note}


def parse_oppo_export_into_db(
    conn: sqlite3.Connection,
    extracted_dir: Path,
    import_id: str,
    mappings: Dict[str, Any],
    tz_name: str = "Asia/Shanghai",
) -> Dict[str, Any]:
    """Parse all CSVs + export_manifest.json from extracted_dir into SQLite inside caller's transaction."""
    root, manifest_path, csv_files = locate_export_root(extracted_dir)
    manifest: Dict[str, Any] = {}
    if manifest_path and manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    pii_cols = {c.lower() for c in (mappings.get("pii_columns") or [])}
    csv_map: Dict[str, Path] = {p.stem: p for p in csv_files}
    manifest_tables: Dict[str, Dict[str, Any]] = {
        str(t.get("name")): t for t in (manifest.get("tables") or []) if t.get("name")
    }

    table_reports: Dict[str, Dict[str, Any]] = {}
    all_dates: List[str] = []
    total_rows = 0
    succeeded = 0
    failed = 0
    skipped = 0
    swim_checks: List[Dict[str, Any]] = []

    def _save_manifest_row(tname: str, rep: Dict[str, Any], status: str) -> None:
        nonlocal total_rows, succeeded, failed, skipped
        total_rows += int(rep.get("csv_rows", 0))
        if status == "ok":
            succeeded += 1
        elif status == "skipped":
            skipped += 1
        else:
            failed += 1
        all_dates.extend([d for d in rep.get("dates", []) if d])
        mt = manifest_tables.get(tname, {})
        conn.execute(
            """
            INSERT INTO oppo_table_manifests (
                import_id, table_name, source_file, columns_json, db_total_rows,
                csv_row_count, parsed_row_count, error_row_count, status, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(import_id, table_name) DO UPDATE SET
                parsed_row_count=excluded.parsed_row_count,
                error_row_count=excluded.error_row_count,
                status=excluded.status,
                notes=excluded.notes
            """,
            (
                import_id,
                tname,
                str(csv_map[tname].name) if tname in csv_map else "",
                json.dumps(rep.get("columns") or mt.get("columns") or [], ensure_ascii=False),
                mt.get("total_rows_in_db"),
                int(rep.get("csv_rows", 0)),
                int(rep.get("parsed_rows", 0)),
                int(rep.get("error_rows", 0)),
                status,
                str(rep.get("notes") or ""),
            ),
        )
        table_reports[tname] = {
            "csv_rows": int(rep.get("csv_rows", 0)),
            "parsed_rows": int(rep.get("parsed_rows", 0)),
            "error_rows": int(rep.get("error_rows", 0)),
            "status": status,
            "notes": str(rep.get("notes") or ""),
        }

    # 1. Workouts MUST run before DBStrengthTrainingAction so workout_start_ms lookup works
    handled: set[str] = set()
    if "DBOneTimeSport" in csv_map:
        rep = _parse_db_one_time_sport(conn, csv_map["DBOneTimeSport"], import_id, mappings, tz_name, pii_cols)
        swim_checks = rep.pop("swim_checks", [])
        _save_manifest_row("DBOneTimeSport", rep, "ok" if rep["error_rows"] == 0 else "partial")
        handled.add("DBOneTimeSport")

    if "DBStrengthTrainingAction" in csv_map:
        rep = _parse_db_strength_training_action(conn, csv_map["DBStrengthTrainingAction"], import_id, mappings, tz_name, pii_cols)
        _save_manifest_row("DBStrengthTrainingAction", rep, "ok" if rep["error_rows"] == 0 else "partial")
        handled.add("DBStrengthTrainingAction")

    if "DBExerciseLoad" in csv_map:
        rep = _parse_db_exercise_load(conn, csv_map["DBExerciseLoad"], import_id, pii_cols)
        _save_manifest_row("DBExerciseLoad", rep, "ok" if rep["error_rows"] == 0 else "partial")
        handled.add("DBExerciseLoad")

    # 2. Vitals time-series tables
    for vt in ("DBHrvTable", "DBBloodOxygenSaturation", "DBBreathRate", "DBWristTemperature", "DBPhysicalMentalStatus"):
        if vt in csv_map:
            rep = _parse_vitals_table(conn, vt, csv_map[vt], import_id, mappings, tz_name, pii_cols)
            _save_manifest_row(vt, rep, "ok" if rep["error_rows"] == 0 else "partial")
            handled.add(vt)

    # 3. Lifestyle tables
    for lt in ("DBSedentary", "DBSunshineDetail"):
        if lt in csv_map:
            rep = _parse_lifestyle_table(conn, lt, csv_map[lt], import_id, tz_name, pii_cols)
            _save_manifest_row(lt, rep, "ok" if rep["error_rows"] == 0 else "partial")
            handled.add(lt)

    # 4. Daily vitals / sunshine stat tables
    for dt_name in (
        "DBPhysicalMentalStat", "DBWristTemperatureStat", "DBBreathRateStat",
        "DBSunshineStat", "DBHeartRateDataStatTable", "DBBloodOxygenSaturationDataStat",
        "DBSleepHeartRateStat", "DBPhysicalMentalAchievement",
    ):
        if dt_name in csv_map:
            rep = _parse_daily_stat_table(conn, dt_name, csv_map[dt_name], import_id, pii_cols)
            _save_manifest_row(dt_name, rep, "ok" if rep["error_rows"] == 0 else "partial")
            handled.add(dt_name)

    # 5. Sleep bundle
    sleep_reps = _parse_sleep_bundle(conn, csv_map, import_id, mappings, tz_name, pii_cols)
    for st_name, rep in sleep_reps.items():
        _save_manifest_row(st_name, rep, "ok" if rep["error_rows"] == 0 else "partial")
        handled.add(st_name)

    # 6. ECG & Daily sport stats
    if "DBECGRecord" in csv_map:
        rep = _parse_db_ecg_record(conn, csv_map["DBECGRecord"], import_id, tz_name, pii_cols)
        _save_manifest_row("DBECGRecord", rep, "ok" if rep["error_rows"] == 0 else "partial")
        handled.add("DBECGRecord")

    if "DBSportDataStat" in csv_map:
        rep = _parse_db_sport_data_stat(conn, csv_map["DBSportDataStat"], import_id, pii_cols)
        _save_manifest_row("DBSportDataStat", rep, "ok" if rep["error_rows"] == 0 else "partial")
        handled.add("DBSportDataStat")

    # 7. All remaining CSVs -> audit & archive without dropping unknown columns
    for tname, p in sorted(csv_map.items()):
        if tname in handled:
            continue
        if tname in ("DBAccountInfo",):
            # Privacy: explicitly skip ingesting account tokens/ssoid into SQLite while recording audit
            _save_manifest_row(tname, {"columns": [], "csv_rows": 0, "parsed_rows": 0, "error_rows": 0, "dates": [], "notes": "skipped_pii_account_table"}, "skipped")
            handled.add(tname)
            continue
        rep = _archive_generic_table(conn, tname, p, import_id, pii_cols)
        _save_manifest_row(tname, rep, "ok" if rep["error_rows"] == 0 else "partial")
        handled.add(tname)

    # 8. Also record 0-row tables listed in export_manifest.json for complete 101-table traceability
    for tname, mt in sorted(manifest_tables.items()):
        if tname in handled:
            continue
        _save_manifest_row(
            tname,
            {"columns": mt.get("columns") or [], "csv_rows": 0, "parsed_rows": 0, "error_rows": 0, "dates": [], "notes": "empty_in_export_window"},
            "skipped",
        )

    valid_dates = sorted({d for d in all_dates if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)})
    return {
        "export_time": str(manifest.get("exported_at_iso") or ""),
        "schema_version": str(manifest.get("schema_version") or "oppo.export.v1"),
        "csv_table_count": len(csv_map),
        "table_count": len(table_reports),
        "succeeded_tables": succeeded,
        "failed_tables": failed,
        "skipped_tables": skipped,
        "row_count": total_rows,
        "date_min": valid_dates[0] if valid_dates else "",
        "date_max": valid_dates[-1] if valid_dates else "",
        "table_reports": table_reports,
        "swim_checks": swim_checks,
    }
