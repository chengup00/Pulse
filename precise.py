"""Temporary, journaled account-to-group bindings for targeted quality probes."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import threading
import time

import subapi
from subapi import AccountUnavailable, Problem, ProbeUnavailable, RemoteError, check_group_order


SCHEMA = """
CREATE TABLE IF NOT EXISTS bindings(
  site INTEGER REFERENCES sites ON DELETE CASCADE, aid INTEGER, gid INTEGER,
  original TEXT NOT NULL, stage TEXT NOT NULL, ts INTEGER,
  PRIMARY KEY(site,gid), UNIQUE(site,aid));
CREATE TABLE IF NOT EXISTS rounds(
  site INTEGER PRIMARY KEY REFERENCES sites ON DELETE CASCADE, started INTEGER,
  total INTEGER, planned INTEGER, done INTEGER DEFAULT 0, failed INTEGER DEFAULT 0,
  state TEXT, cancel INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS probes_by_account ON logs(site,kind,aid,id);
"""


def configure_slots(p, prev, keys, data, groups, snap):
    mode = data.get("mode", "random")
    if mode not in ("random", "precise"):
        raise Problem("检测方式无效")
    p.update(mode=mode, slots=[], temporary=False)
    if mode == "random":
        return mode != prev.get("mode", "random")
    if data.get("temporary") is not True:
        raise Problem("精准检测需要授权临时绑定检测组")
    ids = data.get("slots")
    if not isinstance(ids, list) or not 1 <= len(ids) <= 5:
        raise Problem("请选择 1 至 5 个空闲检测组")
    supplied = data.get("slotKeys", {})
    if not isinstance(supplied, dict):
        raise Problem("检测密钥格式无效")
    new_keys = {}
    for gid in ids:
        g = groups.get(gid) if type(gid) is int else None
        if not g or gid <= 0 or gid in (p["main"], p["hold"]) or gid in p["slots"] or (
                g["platform"] != "openai" or g["status"] != "active"):
            raise Problem("检测组必须独立、启用且与生产组和隔离组不同")
        if g.get("fallback"):
            raise Problem(f"检测组 #{gid} 存在跨组回退，不能用于精准检测")
        if any(gid in a["groups"] for a in snap["accounts"]):
            raise Problem(f"检测组 #{gid} 非空，请先同步或选择其他组")
        k = str(gid)
        if gid == p["review"]:
            key = keys.get("secondary", "")
        else:
            key = str(supplied.get(k, "")).strip() or keys.get("slot_keys", {}).get(k, "")
        if not key or not key.isascii() or not key.isprintable() or len(key) > 4096:
            raise Problem(f"请设置检测组 #{gid} 专用的普通模型密钥")
        if key in new_keys.values() or key in (keys.get("primary"), keys.get("admin")) or (
                gid != p["review"] and key == keys.get("secondary")):
            raise Problem("每个检测组必须独立绑定模型密钥，不能与其他组或管理员密钥混用")
        new_keys[k] = key
        p["slots"].append(gid)
    changed = (prev.get("mode") != mode or p["slots"] != prev.get("slots")
               or keys.get("slot_keys") != new_keys or not prev.get("temporary"))
    keys["slot_keys"] = new_keys
    p["temporary"] = True
    return changed


def bindings(m):
    return m.db.rows("SELECT aid,gid,original,stage,ts FROM bindings WHERE site=? ORDER BY gid", m.sid)


def release(m, row, manual=False):
    """Restore only our exact membership delta; never overwrite a concurrent edit."""
    aid, gid = row["aid"], row["gid"]
    original = json.loads(row["original"])
    account = m.client.account(aid)
    current = account["groups"]
    if gid in current:
        if sorted(current) != sorted(original + [gid]):
            raise Problem(f"账号 #{aid} 的关联已被人工更改，未覆盖，需核查")
        check_group_order(account, original)
        if row["stage"] == "attaching" and not manual:
            raise Problem(f"账号 #{aid} 绑定回执丢失，请确认后清理")
        m.db.execute("UPDATE bindings SET stage='releasing' WHERE site=? AND aid=?", m.sid, aid)
        m.client.replace_groups(aid, current, original, cleanup=True)
    elif row["stage"] == "attaching" and not manual:
        raise Problem(f"账号 #{aid} 绑定结果不确定，请稍后核查")
    if any(a["id"] == aid for a in m.client.accounts(gid)):
        raise Problem(f"检测组 #{gid} 仍有关联，需核查")
    m.db.execute("DELETE FROM bindings WHERE site=? AND aid=?", m.sid, aid)
    m.db.log(m.sid, "detach", f"已核对临时组 #{gid}，目标账号已退出", aid)


def reconcile(m, manual=False):
    pending = bindings(m)
    errors = []
    for row in pending:
        try:
            if row["stage"] == "check" and not manual:
                raise Problem("有待人工确认的临时关联")
            release(m, row, manual)
        except Exception as exc:
            m.db.execute("UPDATE bindings SET stage='check' WHERE site=? AND aid=?", m.sid, row["aid"])
            errors.append(str(exc) if isinstance(exc, Problem) else "清理结果不明")
    if errors:
        raise Problem(errors[0])
    if pending:
        m.sync()


def eligible(a, p):
    excluded = {p["hold"], p["review"], *p["slots"]}
    return (a["ready"] and a["platform"] == "openai" and p["main"] in a["groups"]
            and not excluded.intersection(a["groups"]))


def candidates_for(accounts, p, target=None):
    pool = [a for a in accounts if eligible(a, p)]
    if target is not None:
        selected = [a for a in pool if a["id"] == target]
        if len(selected) != 1:
            blocked = next((a for a in accounts if a["id"] == target and not a["ready"]), None)
            if blocked:
                raise AccountUnavailable(f"账号 #{target} {blocked.get('reason') or '暂不可用'}，已跳过")
            raise Problem(f"账号 #{target} 不在当前可测生产组")
        return selected
    if not pool or p.get("priority_mode") == "all":
        return pool
    level = min(a.get("priority", 1) for a in pool)
    return [a for a in pool if a.get("priority", 1) == level]


def manual_account(site, target, confirmed_group):
    """Random patrols have no standing permission to add an account to a group."""
    p, snap = site["policy"], site["snapshot"]
    account, = candidates_for(snap["accounts"], p, target)
    if confirmed_group is None:
        main = next((g for g in snap["groups"] if g["id"] == p["main"]), None)
        if (not main or main["status"] != "active" or main["platform"] != "openai" or main.get("fallback")
                or any(a["id"] != target and p["main"] in a["groups"] for a in snap["accounts"])):
            raise Problem("生产组无法锁定此账号，请刷新后确认本次使用独立复检组")
    elif (type(confirmed_group) is not int or not confirmed_group or confirmed_group != p["review"]
          or confirmed_group in (p["main"], p["hold"]) or not site["secret"].get("secondary")):
        raise Problem("本次授权的独立复检组或密钥不可用，请检查检测策略")
    return account


def confirm(m, gid, aid, original):
    members = m.client.accounts(gid)
    if (len(members) != 1 or members[0]["id"] != aid
            or sorted(members[0]["groups"]) != sorted(original + [gid])):
        raise Problem(f"检测组 #{gid} 未独占目标账号或原分组发生变化，已中止")
    if not members[0]["ready"]:
        raise AccountUnavailable(members[0].get("reason") or "目标账号暂不可用")


@contextmanager
def temporary_group(m, a, gid):
    aid, original = a["id"], a["groups"]
    try:
        if m.client.accounts(gid):
            raise Problem(f"检测组 #{gid} 已被占用，未修改该组")
        before = m.client.account(aid)
    except subapi.ReadUnavailable as exc:
        raise subapi.BeforeWriteReadUnavailable(str(exc)) from exc
    if sorted(before["groups"]) == sorted(original) and not before["ready"]:
        raise AccountUnavailable(before.get("reason") or "目标账号暂不可用")
    if not eligible(before, m.p) or sorted(before["groups"]) != sorted(original):
        raise Problem(f"账号 #{aid} 状态已变化，未绑定")
    original = before["groups"]
    check_group_order(before, original)
    m.db.execute("INSERT INTO bindings VALUES(?,?,?,?,'attaching',?)",
                 m.sid, aid, gid, json.dumps(original), int(time.time()))
    m.db.log(m.sid, "target", f"精准检测 · 临时组 #{gid} · 保留原组 {original}", aid)
    try:
        try:
            m.client.replace_groups(aid, original, original + [gid])
        except (AccountUnavailable, subapi.BeforeWriteReadUnavailable):
            # The adapter rejected the precondition before sending a PUT.
            m.db.execute("DELETE FROM bindings WHERE site=? AND aid=?", m.sid, aid)
            raise
        except RemoteError as exc:
            # An explicit denial is different from a lost response after a write.
            if exc.code in (400, 401, 403, 404, 422) and gid not in m.client.account(aid)["groups"]:
                m.db.execute("DELETE FROM bindings WHERE site=? AND aid=?", m.sid, aid)
            raise
        m.db.execute("UPDATE bindings SET stage='bound' WHERE site=? AND aid=?", m.sid, aid)
        time.sleep(2)
        confirm(m, gid, aid, original)
        yield
    finally:
        pending = m.db.rows("SELECT * FROM bindings WHERE site=? AND aid=?", m.sid, aid)
        if pending:
            release(m, pending[0])


def check_slots(m, slots):
    p, snap = m.p, m.s["snapshot"]
    available = {g["id"] for g in snap["groups"] if g["status"] == "active" and g["platform"] == "openai"}
    if not available.issuperset({p["main"], *slots}):
        raise Problem("生产组或检测组状态发生变化")
    if any(g["id"] in slots and g.get("fallback") for g in snap["groups"]):
        raise Problem("检测组出现跨组回退，停止检测")
    if bindings(m) or any(h["stage"] != "hold" for h in m.stage_rows()):
        raise Problem("存在未核查的分组任务")
    for gid, key in slots.items():
        if not key or key in (m.keys.get("primary"), m.keys.get("admin")):
            raise Problem(f"检测组 #{gid} 密钥缺失或未独立绑定")
        if any(gid in a["groups"] for a in snap["accounts"]):
            raise Problem(f"检测组 #{gid} 非空，请检查成员")


def scan(m, target=None, fingerprint=False, template=None, *, scheduled=False, job=None):
    import insights
    p, sid, db = m.p, m.sid, m.db
    if not p.get("temporary") or not p.get("slots"):
        raise Problem("请在检测策略中确认临时分组授权")
    slots = {gid: m.keys.get("slot_keys", {}).get(str(gid)) for gid in p["slots"]}
    check_slots(m, slots)
    if fingerprint and not target:
        raise Problem("精准指纹检测需要指定账号")
    candidates = candidates_for(m.s["snapshot"]["accounts"], p, target)
    if not candidates:
        db.execute("""INSERT OR REPLACE INTO rounds(site,started,total,planned,state)
                      VALUES(?,?,0,0,'skipped')""", sid, int(time.time()))
        db.log(sid, "skip", "生产组暂无可测账号，本轮未发送请求")
        return
    # Stable rotation across rounds and restarts, even if the budget covers only part of the pool.
    previous = {r["aid"]:r["seq"] for r in db.rows(
        "SELECT aid,max(id) seq FROM logs WHERE site=? AND kind='target' GROUP BY aid", sid)}
    candidates.sort(key=lambda a:(previous.get(a["id"], 0), a["id"]))
    quota = p["budget"] - db.spent(sid)
    if quota < (3 if fingerprint else 1):
        raise Problem("近 24 小时可用预算不足")
    planned = min(len(candidates), quota)
    # All slots use this immutable question/answer pair for the round.
    stage = job["stage"] if job else "standard"
    question = None if template or fingerprint else subapi.challenge(deep=stage=="deep")
    db.execute("""INSERT OR REPLACE INTO rounds(site,started,total,planned,state)
                  VALUES(?,?,?,?,'running')""", sid, int(time.time()), len(candidates), planned)
    lock, stop, results, errors = threading.Lock(), threading.Event(), [], []
    preflight_errors = []
    pending = deque(candidates[:planned])
    reserves = iter(candidates[planned:])

    def worker(gid):
        key = slots[gid]
        while not stop.is_set():
            with lock:
                if stop.is_set() or db.rows("SELECT cancel FROM rounds WHERE site=?", sid)[0]["cancel"]:
                    return
                a = pending.popleft() if pending else None
            if not a:
                return
            aid = a["id"]
            try:
                with temporary_group(m, a, gid):
                    if fingerprint:
                        m.fingerprint(aid, gid, key)
                    else:
                        try:
                            result = m.probe(aid, gid, key, template, question=question, stage=stage)
                            if job:
                                insights.followup_meta(m, result, job, int(time.time()))
                                if (stage=="deep" and p["auto_fingerprint"] and result["score"] is not None
                                        and result["score"] <= 50 and not m.model_circuit_open()
                                        and not db.rows("SELECT cancel FROM rounds WHERE site=?",sid)[0]["cancel"]):
                                    auto_fingerprint(m, a, gid, key)
                        except ProbeUnavailable as exc:
                            if not job:
                                raise
                            raise AccountUnavailable("复核未完成，未评分 · " + str(exc)) from exc
                        except RemoteError as exc:
                            if job and not exc.management and exc.code in (408,500,502,503,504):
                                raise AccountUnavailable("复核未完成，未评分 · " + str(exc)) from exc
                            if (target is not None and not job) or exc.code != 429 or exc.management:
                                raise
                            raise AccountUnavailable("模型请求限流（429），未评分") from exc
                if not fingerprint:
                    m.record(result)
                    results.append(result)
                db.execute("UPDATE rounds SET done=done+1 WHERE site=?", sid)
            except Exception as exc:
                # A precondition GET can fail during *cleanup* too. Never dispatch
                # another account while this slot has an unresolved binding.
                if (scheduled and isinstance(exc, subapi.BeforeWriteReadUnavailable)
                        and not db.rows("SELECT 1 FROM bindings WHERE site=? AND gid=?", sid, gid)):
                    db.log(sid, "skip", "账号预检读取失败，未加组、未发模型请求 · " + str(exc), aid)
                    # Nothing was spent. Reuse this slot's budget for a peer
                    # from the same priority-filtered candidate set, if any.
                    with lock:
                        preflight_errors.append(str(exc))
                        replacement = next(reserves, None)
                        if replacement:
                            pending.append(replacement)
                    continue
                if (target is None or job) and isinstance(exc, AccountUnavailable):
                    db.log(sid, "skip", str(exc), aid)
                    continue
                msg = str(exc) if isinstance(exc, Problem) else "精准任务异常或请求记录重复"
                db.log(sid, "error", msg, aid)
                db.execute("UPDATE rounds SET failed=failed+1 WHERE site=?", sid)
                errors.append(exc if isinstance(exc, Problem) else Problem(msg))
                stop.set()
                return

    try:
        with ThreadPoolExecutor(max_workers=min(planned,len(p["slots"]))) as pool:
            tasks = [pool.submit(worker, gid) for gid in p["slots"][:planned]]
            for task in tasks:
                task.result()
        if bindings(m):
            raise Problem("存在未清理的检测组关联")
        if errors:
            # A temporary error on another slot must never mask lost authorization
            # or an integrity failure that needs human attention.
            def priority(exc):
                if isinstance(exc, RemoteError):
                    return 0 if exc.code in (401,403) else (2 if exc.code in (429,502,503,504) else 1)
                return 2 if isinstance(exc, (subapi.ReadUnavailable, subapi.ProbeTransportUnavailable)) else 1
            raise min(errors, key=priority)
        cancelled = db.rows("SELECT cancel FROM rounds WHERE site=?",sid)[0]["cancel"]
        if not cancelled and len(preflight_errors) == len(candidates):
            raise subapi.ReadUnavailable(f"本轮 {len(candidates)} 个账号均未完成预检 · {preflight_errors[0]}")
        if not cancelled and not fingerprint:
            insights.finish(m, results, int(time.time()), scheduled=scheduled, job=job)
        status = "cancelled" if cancelled else (
            "skipped" if not results and not fingerprint else
            "partial" if not fingerprint and len(results) < len(candidates) else "complete")
    except Exception:
        db.execute("UPDATE rounds SET state='failed' WHERE site=?",sid)
        raise
    db.execute("UPDATE rounds SET state=? WHERE site=?", status, sid)


def auto_fingerprint(m, account, gid, key):
    """An optional three-request diagnostic. Never decide a score using a fingerprint."""
    from fingerprint import FingerprintUnavailable
    aid = account["id"]
    if m.db.spent(m.sid)+3 > m.p["budget"]:
        m.db.log(m.sid, "skip", "剩余预算不足 3 次，跳过自动指纹", aid)
        return
    confirm(m, gid, aid, account["groups"])
    try:
        m.fingerprint(aid, gid, key)
    except FingerprintUnavailable as exc:
        # The slot must still be exclusively held even after an inconclusive result.
        confirm(m, gid, aid, account["groups"])
        m.db.log(m.sid, "skip", "自动指纹未完成 · " + str(exc), aid)
