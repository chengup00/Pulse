"""Read-only views over site-scoped logs. Neither checks nor traffic are generated here."""
import json

from quality import VERSION
from subapi import Problem


# The temporary group used by a precise probe is not the production group.
# The policy epoch is reset when the production group or requested effort changes.
_STANDARD = """kind='sample' AND aid IS NOT NULL AND score IS NOT NULL
    AND json_valid(meta) AND json_extract(meta,'$.confirmed')=1
    AND json_extract(meta,'$.stage')='standard'"""
SCHEMA = f"""
CREATE INDEX IF NOT EXISTS logs_page ON logs(site,id);
CREATE INDEX IF NOT EXISTS logs_standard ON logs(
    site,model,json_extract(meta,'$.version'),id,aid,ts,score,json_extract(meta,'$.reasoning_effort')
) WHERE {_STANDARD};
"""

_VIEWS = {
    "results": ("sample", "retest", "fingerprint"),
    "alerts": ("warn", "error", "signal", "skip", "followup"),
    "all": (),
}


def _buckets(bins, stamp, hours, count):
    # Each interval includes its end but not its start. Never average averages.
    step = hours*2 // count
    points = []
    for first in range((count-1)*step, -1, -step):
        total = n = 0
        for bucket in range(first, first+step):
            score, samples = bins.get(bucket, (0, 0))
            total += score
            n += samples
        points.append({"ts": stamp-first*1800, "avg": total/n if n else None, "n": n})
    return points


def summary(store, sid, policy, stamp):
    where = f"""site=? AND model=? AND json_extract(meta,'$.version')=?
        AND id>? AND ts<=? AND {_STANDARD}"""
    params = [sid, policy["model"], VERSION, policy.get("epoch", 0), stamp]
    # When no explicit effort was requested, the upstream may still report its default.
    if policy.get("reasoning_effort"):
        where += " AND json_extract(meta,'$.reasoning_effort')=?"
        params.append(policy["reasoning_effort"])
    with store.db() as db:
        db.execute("BEGIN")
        bins = {age: (total, n) for age, total, n in db.execute(f"""
            SELECT CAST((?-ts)/1800 AS INTEGER),sum(score),count(*) FROM logs
            WHERE {where} AND ts>? GROUP BY 1""", (stamp, *params, stamp-7*86400))}
        # Include inactive accounts' last confirmed sample even if it's older than 7 days.
        latest = {}
        for row in db.execute(f"""
                SELECT id,ts,kind,aid,group_id,score,ms,rid,model,reported,detail,meta
                FROM logs WHERE site=? AND id IN
                (SELECT max(id) FROM logs WHERE {where} GROUP BY aid)""", (sid, *params)):
            record = dict(row)
            record["meta"] = json.loads(record["meta"])
            latest[record["aid"]] = record
    total = sum(score for age, (score, _) in bins.items() if age < 48)
    n = sum(count for age, (_, count) in bins.items() if age < 48)
    ranges = {str(h): _buckets(bins, stamp, h, count) for h, count in ((6,12), (24,24), (168,14))}
    return {"avg": total/n if n else None, "n": n, "ranges": ranges, "latest": latest}


def _positive_id(value):
    if not value:
        return None
    if not value.isascii() or not value.isdigit() or len(value) > 19 or not 0 < int(value) < 2**63:
        raise Problem("账号或记录编号无效")
    return int(value)


def _search(query, snapshot, params):
    if query.startswith("#") and query[1:].isascii() and query[1:].isdigit():
        params.append(_positive_id(query[1:]))
        return "id=?"
    # Use literal substring matching, including % and _. Never search encrypted fields.
    columns = ("id", "aid", "model", "reported", "detail", "rid")
    terms = [f"instr(lower({field}),?)" for field in columns]
    params.extend([query.lower()]*len(columns))
    names = [a["id"] for a in snapshot.get("accounts", [])
             if query.casefold() in str(a.get("name", "")).casefold()]
    if names:
        terms.append("aid IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(names))
    return "(" + " OR ".join(terms) + ")"


def logs_page(store, sid, args):
    before = _positive_id(args.get("before"))
    aid = _positive_id(args.get("aid"))
    limit = max(1, min(args.get("limit", 30, type=int), 500))
    view = args.get("view") or "all"
    kind = args.get("kind", "").strip()
    query = args.get("q", "").strip()
    if view not in _VIEWS or len(kind) > 64 or len(query) > 200:
        raise Problem("记录筛选条件无效")
    conditions, params = ["site=?"], [sid]
    if aid is not None:
        conditions.append("aid=?")
        params.append(aid)
    if kind:
        conditions.append("kind=?")
        params.append(kind)
    if _VIEWS[view]:
        conditions.append("kind IN (" + ",".join("?" for _ in _VIEWS[view]) + ")")
        params.extend(_VIEWS[view])
    with store.db() as db:
        db.execute("BEGIN")
        site = db.execute("SELECT snapshot FROM sites WHERE id=?", (sid,)).fetchone()
        if site is None:
            raise Problem("站点不存在")
        if query:
            conditions.append(_search(query, json.loads(site["snapshot"]), params))
        where = " AND ".join(conditions)
        total = db.execute(f"SELECT count(*) FROM logs WHERE {where}", params).fetchone()[0]
        if before is not None:
            where += " AND id<?"
            params.append(before)
        rows = [dict(row) for row in db.execute(
            f"SELECT * FROM logs WHERE {where} ORDER BY id DESC LIMIT ?", (*params, limit+1))]
    return {"logs": store.decode_logs(rows[:limit]), "more": len(rows)>limit, "total": total}
