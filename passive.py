"""Bounded, read-only sampling of Sub2API v0.2.30 admin usage metadata.

No prompts, user identifiers, API keys, request IDs or raw response bodies are
stored. Signals are observations for targeted follow-up, never quality scores.
"""
from collections import Counter
import re
import time
from urllib.parse import urlencode


PAGE = 100
DAY = 86400
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
SCHEMA = """
CREATE TABLE IF NOT EXISTS passive_state(
    site INTEGER PRIMARY KEY REFERENCES sites(id) ON DELETE CASCADE,
    main INTEGER NOT NULL, model TEXT NOT NULL, epoch INTEGER NOT NULL,
    checked INTEGER NOT NULL DEFAULT 0, attempted INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS passive_usage(
    site INTEGER REFERENCES passive_state(site) ON DELETE CASCADE,
    usage_id INTEGER NOT NULL, aid INTEGER NOT NULL, ts INTEGER NOT NULL,
    effort TEXT NOT NULL, forwarded TEXT NOT NULL, reported TEXT,
    effective TEXT, mismatch INTEGER, PRIMARY KEY(site,usage_id));
CREATE INDEX IF NOT EXISTS passive_recent ON passive_usage(site,ts);
CREATE INDEX IF NOT EXISTS passive_history ON passive_usage(site,aid,effort,ts DESC,usage_id DESC);
CREATE TABLE IF NOT EXISTS passive_signals(
    site INTEGER REFERENCES passive_state(site) ON DELETE CASCADE,
    aid INTEGER NOT NULL, ts INTEGER NOT NULL, reason TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS passive_latest ON passive_signals(site,ts DESC);
"""


def describe(row):
    """Project admin usage fields only. Absence of a declaration is not a match."""
    def model(key):
        value = row.get(key)
        if (isinstance(value, str) and not value.lower().startswith(("sk-", "sess-", "rt-"))
                and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/+\-]{0,119}", value)):
            return value

    def effort(key):
        value = row.get(key)
        if isinstance(value, str) and value.lower() in EFFORTS:
            return value.lower()

    flag = row.get("upstream_model_mismatch")
    return {"upstream_model": model("upstream_model"),
            "upstream_response_model": model("upstream_response_model"),
            "reasoning_effort": effort("reasoning_effort"),
            "upstream_reasoning_effort": effort("upstream_reasoning_effort"),
            "upstream_model_mismatch": flag if isinstance(flag, bool) else None}


def _scope(sid, policy):
    return sid, policy["main"], policy["model"], policy.get("epoch", 0)


def clear(db, sid):
    db.execute("DELETE FROM passive_state WHERE site=?", sid)


def summary(db, sid, policy):
    empty = {"checked": 0, "seen": 0, "alerts": 0, "error": "", "latest": []}
    if not policy.get("passive", True) or not policy.get("main"):
        return empty
    cutoff = int(time.time()) - DAY
    with db.db() as conn:
        row = conn.execute("""SELECT checked,error FROM passive_state
                              WHERE site=? AND main=? AND model=? AND epoch=?""",
                           _scope(sid, policy)).fetchone()
        if not row:
            return empty
        seen = conn.execute("SELECT count(*) FROM passive_usage WHERE site=? AND ts>?", (sid, cutoff))
        alerts = conn.execute("SELECT count(*) FROM passive_signals WHERE site=? AND ts>?", (sid, cutoff))
        latest = conn.execute("""SELECT aid,reason,ts FROM passive_signals WHERE site=? AND ts>?
                                 ORDER BY ts DESC,rowid DESC LIMIT 5""", (sid, cutoff))
        return dict(row, seen=seen.fetchone()[0], alerts=alerts.fetchone()[0],
                    latest=[dict(r) for r in latest])


def _samples(m, rows, stamp):
    from subapi import _timestamp
    p = m.p
    excluded = {p.get("hold"), p.get("review"), *p.get("slots", [])}
    allowed = {a["id"] for a in m.s["snapshot"]["accounts"]
               if a.get("platform") == "openai" and p["main"] in a["groups"]
               and not excluded.intersection(a["groups"])}
    for row in rows[:PAGE]:
        if not isinstance(row, dict):
            continue
        uid, aid, gid = row.get("id"), row.get("account_id"), row.get("group_id")
        rid = row.get("request_id")
        if (type(uid) is not int or not 0 < uid < 2**63 or type(aid) is not int or aid not in allowed
                or type(gid) is not int or gid != p["main"] or row.get("model") != p["model"]
                or not isinstance(rid, str) or not 0 < len(rid) <= 512
                or str(row.get("user_agent") or "").startswith("Pulse-Quality/")
                or row.get("native_compaction_v2") or row.get("image_count")):
            continue
        ts = _timestamp(row.get("created_at"))
        if not ts or not stamp-DAY < ts <= stamp+60:
            continue
        info = describe(row)
        if any(row.get(k) not in (None, "") and v is None for k, v in info.items()):
            continue
        # v0.2.30 omits unchanged upstream_model and upstream_reasoning_effort.
        effort = info["reasoning_effort"] or ""
        yield rid, (m.sid, uid, aid, min(int(ts), stamp), effort,
                    info["upstream_model"] or p["model"], info["upstream_response_model"],
                    info["upstream_reasoning_effort"] or effort, info["upstream_model_mismatch"])


def _change(history, fresh, stamp):
    # Compare like-for-like requests, newest first. Look for a *transition*:
    # two consecutive observations after a stable history, never a fixed alias.
    for key in ("forwarded", "effective", "reported", "mismatch"):
        current = history[0][key]
        if current in (None, "") or (key == "mismatch" and not current):
            continue
        n = 1
        while n < len(history) and history[n][key] == current:
            n += 1
        if n < 2 or history[n-2]["usage_id"] not in fresh or history[n-1]["ts"] < stamp-900:
            continue
        previous = [r[key] for r in history[n:n+8] if r[key] not in (None, "")]
        if len(previous) < 3:
            continue
        old, count = Counter(previous).most_common(1)[0]
        if old == current or count < 3 or count*4 < len(previous)*3:
            continue
        if key == "effective":
            if not history[0]["effort"] or EFFORTS.index(current) >= EFFORTS.index(old):
                continue
            reason = f"相同请求档位的转发推理强度下降（{old} → {current}）"
        elif key == "forwarded":
            reason = f"转发模型发生变化（{old} → {current}）"
        elif key == "reported":
            reason = f"上游声明模型变化（{old} → {current}）"
        else:
            reason = "上游连续报告模型不匹配"
        return (key, current), reason


def _record(conn, m, rows, stamp, priming):
    sid = m.sid
    fresh = set()
    cohorts = set()
    for rid, sample in _samples(m, rows, stamp):
        if conn.execute("SELECT 1 FROM logs WHERE site=? AND rid=?", (sid, rid)).fetchone():
            continue
        inserted = conn.execute("INSERT OR IGNORE INTO passive_usage VALUES(?,?,?,?,?,?,?,?,?)", sample)
        if inserted.rowcount:
            fresh.add(sample[1])
            cohorts.add((sample[2], sample[4]))
    if priming:
        return []
    changes = {}
    for aid, effort in sorted(cohorts):
        history = conn.execute("""SELECT * FROM passive_usage WHERE site=? AND aid=? AND effort=?
                                  ORDER BY ts DESC,usage_id DESC LIMIT ?""",
                               (sid, aid, effort, PAGE+10)).fetchall()
        change = _change(history, fresh, stamp)
        if change:
            changes.setdefault(aid, change)
    results = []
    routes = Counter(route for route, _ in changes.values())
    for aid, (route, reason) in changes.items():
        shared = routes[route] > 1
        if shared:
            reason = "多个账号同步变化，请核对分组策略 · " + reason
        conn.execute("INSERT INTO passive_signals VALUES(?,?,?,?)", (sid, aid, stamp, reason))
        results.append({"aid": aid, "reason": reason, "shared": shared})
    return results


def poll(m):
    """Call once after a site sync. A failed metadata read never blocks probes."""
    from subapi import Problem, items
    p, sid = m.p, m.sid
    if (not p.get("passive", True) or not p.get("main") or not p.get("model")
            or m.s["snapshot"].get("usage") is False):
        return []
    stamp = int(time.time())
    scope = _scope(sid, p)
    with m.db.db() as conn:
        state = conn.execute("""SELECT checked,attempted FROM passive_state
                                WHERE site=? AND main=? AND model=? AND epoch=?""", scope).fetchone()
        if state and stamp-state["attempted"] < 30:
            return []
        if not state:
            conn.execute("DELETE FROM passive_state WHERE site=?", (sid,))
            conn.execute("INSERT INTO passive_state(site,main,model,epoch) VALUES(?,?,?,?)", scope)
        conn.execute("UPDATE passive_state SET attempted=? WHERE site=?", (stamp, sid))
        conn.execute("DELETE FROM passive_usage WHERE site=? AND ts<=?", (sid, stamp-DAY))
        conn.execute("DELETE FROM passive_signals WHERE site=? AND ts<=?", (sid, stamp-DAY))
    query = urlencode({"group_id": p["main"], "model": p["model"], "page": 1, "page_size": PAGE,
                       "sort_by": "created_at", "sort_order": "desc", "exact_total": "false"})
    try:
        rows = items(m.client.admin("usage?" + query))
    except Problem:
        m.db.execute("UPDATE passive_state SET error=? WHERE site=?", "用量样本读取失败，请检查权限和接口", sid)
        return []
    with m.db.db() as conn:
        changes = _record(conn, m, rows, stamp, not state or not state["checked"])
        conn.execute("UPDATE passive_state SET checked=?,error='' WHERE site=?", (stamp, sid))
    return changes
