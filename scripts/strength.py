"""OPPO history snapshots. A snapshot may arrive before its Health Connect parent."""
import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone

CST = timezone(timedelta(hours=8))
FIELDS = ("workout_id exercise_index exercise_name set_index actual_repetitions planned_repetitions "
          "weight_kg weight_label start_time end_time duration_s rest_duration_s completion_status "
          "source extraction_method confidence updated_at").split()
SCHEMA = """
CREATE TABLE IF NOT EXISTS strength_observations (
  observation_id TEXT PRIMARY KEY, minute_ms INTEGER NOT NULL, duration_s INTEGER NOT NULL,
  hc_uid TEXT, start_ms INTEGER, end_ms INTEGER, captured_ms INTEGER NOT NULL,
  fingerprint TEXT NOT NULL, body TEXT NOT NULL, workout_id TEXT, status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS strength_set_history (
  observation_id TEXT NOT NULL REFERENCES strength_observations(observation_id),
  workout_id TEXT NOT NULL REFERENCES workouts(record_uid),
  exercise_index INTEGER NOT NULL, exercise_name TEXT NOT NULL, set_index INTEGER NOT NULL,
  actual_repetitions INTEGER, planned_repetitions INTEGER, weight_kg REAL, weight_label TEXT,
  start_time TEXT, end_time TEXT, duration_s REAL, rest_duration_s REAL, completion_status TEXT,
  source TEXT NOT NULL, extraction_method TEXT NOT NULL, confidence REAL, updated_at TEXT NOT NULL,
  PRIMARY KEY (observation_id,exercise_index,set_index)
);
CREATE INDEX IF NOT EXISTS strength_parent ON strength_set_history(workout_id);
CREATE VIEW IF NOT EXISTS strength_sets AS
 SELECT s.* FROM strength_set_history s JOIN strength_observations o
 USING(observation_id) WHERE o.status='current' AND o.workout_id=s.workout_id;
"""


def require(ok):
    if not ok:
        raise ValueError("Invalid or incomplete OPPO strength snapshot")


def validate(p):
    require(p["source"] == "oppo_ui" and p["extraction_method"] in ("uiautomator_xml", "accessibility_node"))
    minute = datetime.strptime(p["minute"], "%Y-%m-%d %H:%M").replace(tzinfo=CST)
    require(type(p["duration_s"]) is int and 0 < p["duration_s"] <= 86400)
    require(type(p["exercise_count"]) is int and 0 < p["exercise_count"] <= 100)
    require(type(p["set_count"]) is int and 0 < p["set_count"] == len(p["sets"]) <= 500)
    ex, idx, count, name = 0, 0, 0, ""
    for r in p["sets"]:
        for key in ("exercise_index", "set_index", "exercise_sets", "actual_repetitions"):
            require(type(r[key]) is int and 0 < r[key] <= 9999)
        if r["exercise_index"] != ex:
            require(r["exercise_index"] == ex+1 and idx == count)
            ex, idx, count, name = ex+1, 0, r["exercise_sets"], r["exercise_name"]
            require(re.fullmatch(r"[\w一-鿿][\w一-鿿 ·（）()、./-]{0,79}",name))
        idx += 1
        require((idx, count, name) == (r["set_index"],r["exercise_sets"],r["exercise_name"]))
        require(r["completion_status"] == "recorded")
        for k in ("start_time","end_time","duration_s","planned_repetitions","confidence"):
            require(r.get(k) is None)
        rest, kg, label = r.get("rest_duration_s"), r.get("weight_kg"), r.get("weight_label")
        require(rest is None or type(rest) is int and 0 <= rest <= p["duration_s"])
        if label not in (None, "自重", "-", "--"):
            m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*(?:kg|公斤|千克)", label, re.I)
            require(m and type(kg) in (int,float) and math.isfinite(kg) and kg == float(m[1]))
        else:
            require(kg is None)
    require(ex == p["exercise_count"] and idx == count)
    return int(minute.timestamp()*1000)


def canonical(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",",":"), allow_nan=False)


def digest(x):
    return hashlib.sha256(canonical(x).encode()).hexdigest()


def stage(db, obj):
    require(obj["source_package"] == "com.heytap.health")
    p = obj["payload"]
    minute = validate(p)
    captured = obj["last_modified_time_ms"]
    require(type(captured) is int and minute <= captured <= int(datetime.now(timezone.utc).timestamp()*1000)+86400000)
    uid, st, et = p.get("hc_uid"), obj.get("start_time_ms"), obj.get("end_time_ms")
    if uid:
        require(re.fullmatch(r"hc:exercise_session:[\w-]{1,120}",uid))
    if st is not None or et is not None:
        require(type(st) is int and type(et) is int and minute <= st < minute+60000 and
                abs(et-st-1000*p["duration_s"]) <= 2000)
    # Compare content independently of ingestion channel, JSON null omission and formatting.
    norm = [[r.get(k) for k in FIELDS[1:13]] for r in p["sets"]]
    fp = digest([minute, p["duration_s"], norm])
    oid = digest([uid, st, et, captured, fp, p["extraction_method"]])
    db.execute("INSERT OR IGNORE INTO strength_observations VALUES (?,?,?,?,?,?,?,?,?,NULL,'pending')",
               (oid,minute,p["duration_s"],uid,st,et,captured,fp,canonical(p)))


def reconcile(db):
    """Revalidate parent uniqueness on HC revisions, deletion and late arrival. No raw record is edited."""
    matches = {}
    for o in db.execute("SELECT * FROM strength_observations").fetchall():
        lo = o["minute_ms"]
        candidates = db.execute("""
            SELECT record_uid,start_time_ms,end_time_ms FROM workouts
            WHERE source_package='com.heytap.health' AND source_deleted_flag=0
            AND start_time_ms>=? AND start_time_ms<? AND ABS(end_time_ms-start_time_ms-?)<=2000
            AND (title LIKE '%力量训练%' OR exercise_type_name IN ('力量训练','举重') OR
                 (title='' AND exercise_type_code=0))
        """, (lo,lo+60000,o["duration_s"]*1000)).fetchall()
        status = "ambiguous" if len(candidates)>1 else "pending"
        if len(candidates)==1:
            uid, st, et = candidates[0]
            if ((o["hc_uid"] and o["hc_uid"] != uid) or
                (o["workout_id"] and o["workout_id"] != uid) or
                (o["start_ms"] is not None and (o["start_ms"],o["end_ms"])!=(st,et))):
                status = "conflict"
            else:
                matches.setdefault(uid,[]).append(o)
                continue
        db.execute("UPDATE strength_observations SET status=? WHERE observation_id=?",(status,o["observation_id"]))
    for uid, obs in matches.items():
        obs.sort(key=lambda o: (-o["captured_ms"],o["observation_id"]))
        top = obs[0]
        ambiguous = any(o["captured_ms"]==top["captured_ms"] and o["fingerprint"]!=top["fingerprint"] for o in obs)
        for i, o in enumerate(obs):
            status = "conflict" if ambiguous else ("current" if i==0 else "superseded")
            db.execute("UPDATE strength_observations SET status=?,workout_id=? WHERE observation_id=?",
                       (status,uid,o["observation_id"]))
            if status != "current":
                continue
            p = json.loads(o["body"])
            updated = datetime.fromtimestamp(o["captured_ms"]/1000, timezone.utc).isoformat()
            for r in p["sets"]:
                data = dict(r, workout_id=uid, source=p["source"], extraction_method=p["extraction_method"],updated_at=updated)
                db.execute("INSERT OR IGNORE INTO strength_set_history (observation_id,"+",".join(FIELDS)+
                           ") VALUES (?"+",?"*len(FIELDS)+")",[o["observation_id"]]+[data.get(k) for k in FIELDS])


def render(rows, path):
    lines = ["","## 力量训练（OPPO 健康历史详情）","",
             f"来源为 {rows[0]['source']} / {rows[0]['extraction_method']}。详情记录了 {len(rows)} 组，共 {sum(r['actual_repetitions'] for r in rows)} 次。",
             "次数取自历史记录，无法区分手表识别和手动修正。休息按原表逐行列出，含末组，未推算组间起止时间。","",
             "| 动作 | 记录组数 | 每组次数 | 总次数 | 每组重量 | 休息（秒） |",
             "|---|---:|---|---:|---|---|"]
    for i in sorted({r["exercise_index"] for r in rows}):
        group = [r for r in rows if r["exercise_index"]==i]
        def col(k):
            return "、".join(str(r[k]) if r[k] is not None else "未显示" for r in group)
        lines.append(f"| {group[0]['exercise_name']} | {len(group)} | {col('actual_repetitions')} | "
                     f"{sum(r['actual_repetitions'] for r in group)} | {col('weight_label')} | {col('rest_duration_s')} |")
    if all(r["weight_kg"] is not None for r in rows):
        lines.append(f"\n按记录重量计算的总容量为 {sum(r['weight_kg']*r['actual_repetitions'] for r in rows):g} kg·次。")
    else:
        lines.append("\n缺少公斤数，无法计算负重总容量。")
    return lines+["",f"逐组数据见 `{path}`。"]
