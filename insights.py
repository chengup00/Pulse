"""Per-site comparisons and bounded, persisted confirmation requests."""
from collections import defaultdict
import json
from statistics import mean

import precise
from quality import VERSION

SCHEMA = """
CREATE TABLE IF NOT EXISTS quality_state(
  site INTEGER REFERENCES sites ON DELETE CASCADE, aid INTEGER,
  scope TEXT NOT NULL, tail TEXT NOT NULL, last TEXT NOT NULL,
  PRIMARY KEY(site,aid));
CREATE TABLE IF NOT EXISTS followups(
  site INTEGER REFERENCES sites ON DELETE CASCADE, aid INTEGER, stage TEXT NOT NULL,
  created INTEGER NOT NULL, due INTEGER NOT NULL, reason TEXT NOT NULL, source TEXT NOT NULL,
  PRIMARY KEY(site,aid));
CREATE INDEX IF NOT EXISTS pending_checks ON followups(site,due);
CREATE INDEX IF NOT EXISTS account_checks ON logs(site,aid,kind,ts);
"""

DROP = 25
WINDOW = 7 * 86400
TTL = 1800
COOLDOWN = 900


def scope(p):
    return json.dumps([VERSION, p["main"], p["model"], p["reasoning_effort"]])


def route(p, res):
    meta = res["meta"]
    return (meta.get("upstream_model") or p["model"],
            meta.get("upstream_response_model") or res.get("reported") or None,
            meta.get("upstream_reasoning_effort") or meta.get("reasoning_effort") or p["reasoning_effort"])


def reference(tail, stamp):
    valid = [score for ts, score in tail if ts > stamp - WINDOW]
    return {"baseline": round(mean(valid), 1) if len(valid) >= 5 else None, "n": len(valid)}


def summary(db, sid, p, stamp):
    data = {}
    for row in db.rows("SELECT * FROM quality_state WHERE site=? AND scope=?", sid, scope(p)):
        last = json.loads(row["last"])
        last.pop("route", None)
        last.update(reference(json.loads(row["tail"]), stamp))
        data[row["aid"]] = dict(last, stage="", due=0)
    for job in db.rows("SELECT * FROM followups WHERE site=? AND created>?", sid, stamp-TTL):
        item = data.setdefault(job["aid"], dict(n=0, baseline=None, peers=0, peer_score=None, score=None))
        item.update(stage=job["stage"], due=job["due"], reason=job["reason"])
    return data


def automatic(p):
    return p["enabled"] and p["rapid"] and p["mode"] == "precise" and p["temporary"] and bool(p["slots"])


def enqueue(m, aid, reason, stamp, source="quality"):
    if not automatic(m.p) or m.model_circuit_open():
        return
    if m.db.rows("SELECT 1 FROM logs WHERE site=? AND aid=? AND kind='followup' AND ts>? LIMIT 1",
                 m.sid, aid, stamp-COOLDOWN):
        return
    with m.db.db() as db:
        inserted = db.execute("""INSERT OR IGNORE INTO followups(site,aid,stage,created,due,reason,source)
                              VALUES(?,?,'quick',?,?,?,?)""", (m.sid, aid, stamp, stamp+60, reason, source))
    if inserted.rowcount:
        m.db.log(m.sid, "followup", f"{reason}，60 秒后快速复核", aid, model=m.p["model"])


def observe(m, stamp):
    """Read group-scoped admin metadata once per regular patrol or manual sync."""
    if not m.p["passive"] or not m.p["main"] or not m.s["snapshot"]["usage"] or not hasattr(m.client, "admin"):
        return
    import passive
    signals = passive.poll(m)
    active = {a["id"] for a in precise.candidates_for(m.s["snapshot"]["accounts"], m.p)}
    for signal in signals:
        aid, reason = signal["aid"], signal["reason"]
        m.db.log(m.sid, "signal", reason, aid, group=m.p["main"], model=m.p["model"])
        if not signal.get("shared") and aid in active:
            enqueue(m, aid, reason, stamp, "passive")


def take_due(m, stamp):
    """Claim before sending. Never replay an uncertain probe after an interruption."""
    if not automatic(m.p) or m.model_circuit_open():
        m.db.execute("DELETE FROM followups WHERE site=?", m.sid)
        return None
    with m.db.db() as db:
        db.execute("DELETE FROM followups WHERE site=? AND created<=?", (m.sid, stamp-TTL))
        job = db.execute("""SELECT * FROM followups WHERE site=? AND due<=?
                            ORDER BY due,aid LIMIT 1""", (m.sid,stamp)).fetchone()
        if job:
            db.execute("DELETE FROM followups WHERE site=? AND aid=?", (m.sid,job["aid"]))
            return dict(job)


def _reason(score, baseline, peers, peer_score):
    reasons = []
    if score <= 50:
        reasons.append("得分不超过 50")
    if baseline is not None and baseline-score >= DROP:
        reasons.append(f"比历史均分低 {baseline-score:g} 分")
    if peers and peer_score-score >= DROP:
        reasons.append(f"比同题中位数低 {peer_score-score:g} 分")
    return "，".join(reasons)


def _peers(batch):
    """Sort once, skip the current element when looking up the two middle ranks."""
    size = len(batch)-1
    ordered = sorted(batch, key=lambda r: r["score"])
    for index, result in enumerate(ordered):
        def value(rank):
            return ordered[rank + (rank >= index)]["score"]
        middle = (value((size-1)//2) + value(size//2))/2 if size else None
        yield result, size, middle


def compare(m, results, stamp):
    """Only compare the exact same prompt in one completed scan on equivalent routes."""
    cohorts = defaultdict(list)
    for r in results:
        if r["score"] is not None and r["meta"]["stage"] == "standard":
            cohorts[(r.get("prompt"), route(m.p, r))].append(r)
    widespread = False
    key = scope(m.p)
    with m.db.db() as db:
        for (_, path), batch in cohorts.items():
            abnormal = 0
            for r, peers, peer_score in _peers(batch):
                aid, score = r["aid"], r["score"]
                prev = db.execute("SELECT tail,last FROM quality_state WHERE site=? AND aid=? AND scope=?",
                                  (m.sid,aid,key)).fetchone()
                tail = json.loads(prev["tail"]) if prev and json.loads(prev["last"])["route"] == list(path) else []
                tail = [item for item in tail if item[0] > stamp-WINDOW]
                ref = reference(tail, stamp)
                reason = _reason(score, ref["baseline"], peers, peer_score)
                if score <= 50 or (ref["baseline"] is not None and ref["baseline"]-score >= DROP):
                    abnormal += 1
                info = dict(peers=peers, peer_score=peer_score, reason=reason)
                r["meta"].update(ref, **info)
                tail.append([stamp, score])
                db.execute("""INSERT OR REPLACE INTO quality_state(site,aid,scope,tail,last)
                              VALUES(?,?,?,?,?)""", (m.sid, aid, key, json.dumps(tail[-30:]),
                                                     json.dumps(dict(info, score=score, route=path))))
            if abnormal >= 2 and 2*abnormal >= len(batch):
                widespread = True
        # Probe records are visible while a batch is in flight. A cancelled or
        # failed round must never contribute to any later migration decision.
        for r in results:
            if r["meta"]["stage"] != "custom":
                r["meta"]["confirmed"] = True
                db.execute("UPDATE logs SET meta=? WHERE site=? AND id=?",
                           (json.dumps(r["meta"]), m.sid, r["_id"]))
    if widespread and not m.model_circuit_open():
        m.trip_model_circuit("同题对比中多个账号同时低分或明显下降")


def finish(m, results, stamp, *, scheduled=False, job=None):
    """Only run after the last temporary group was released and the round completed."""
    if not results:
        return
    compare(m, results, stamp)
    for r in results:
        aid, meta = r["aid"], r["meta"]
        if meta["stage"] == "custom":
            continue
        if job:
            score = r["score"]
            if score is None:
                note = "结果无法评分，本次复核结束"
            elif meta["stage"] == "quick" and meta["reason"] and not m.model_circuit_open():
                m.db.execute("""INSERT INTO followups(site,aid,stage,created,due,reason,source)
                                VALUES(?,?,'deep',?,?,?,'quality')""",
                             m.sid, aid, job["created"], stamp+60, meta["reason"])
                note = "快速复核仍异常，60 秒后深度复核"
            else:
                note = "深度复核仍低分" if meta["reason"] else "本次复核未见异常"
            m.db.log(m.sid, "followup", note, aid, model=m.p["model"])
        elif scheduled and meta.get("reason"):
            enqueue(m, aid, meta["reason"], stamp)
        elif r["score"] is not None and not meta.get("reason"):
            # A newer healthy sample supersedes stale quality alarms, not a route change.
            m.db.execute("DELETE FROM followups WHERE site=? AND aid=? AND source='quality'", m.sid, aid)
        m.evaluate(r)


def followup_meta(m, res, job, stamp):
    prev = m.db.rows("SELECT tail,last FROM quality_state WHERE site=? AND aid=? AND scope=?",
                     m.sid, res["aid"], scope(m.p))
    same = prev and json.loads(prev[0]["last"])["route"] == list(route(m.p, res))
    # Deep probes deliberately have harder questions and no ordinary baseline.
    tail = json.loads(prev[0]["tail"]) if same and job["stage"] == "quick" else []
    # A 100 -> 75 drop must still register on a repeat 75. Do not
    # dilute the reference with the triggering sample or later rounds.
    ref = reference([(ts, score) for ts, score in tail if ts < job["created"]], stamp)
    reason = _reason(res["score"], ref["baseline"], 0, None) if res["score"] is not None else ""
    res["meta"].update(ref, reason=reason, trigger=job["reason"])
