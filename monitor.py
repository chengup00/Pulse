"""Persistent per-site policies, audit log and three-group state machine."""
from contextlib import contextmanager
from pathlib import Path
import json
import os
import sqlite3
import time

from cryptography.fernet import Fernet

import insights
import passive
import precise
import pulse_analytics
from quality import VERSION
from subapi import (AccountUnavailable, BeforeWriteReadUnavailable, Client, Problem,
                    ProbeUnavailable, RemoteError)


DEFAULT = {"main": 0, "hold": 0, "review": 0, "model": "", "interval": 5,
           "recheck": 10, "budget": 300, "floor": 1, "enabled": False, "auto": False,
           "verified": False, "mode": "random", "slots": [], "temporary": False,
           "priority_mode": "active", "circuit_until": 0, "circuit_reason": "",
           "rapid": True, "auto_fingerprint": False, "passive": True, "reasoning_effort": ""}


def now():
    return int(time.time())


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def number(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise Problem(f"数值必须是 {low} 到 {high} 之间的整数")
    return value


NETWORK_LIMIT = 3
NETWORK_CHECK_SECONDS = 60


class Store:
    def __init__(self, folder):
        path = Path(folder)
        path.mkdir(exist_ok=True, parents=True, mode=0o700)
        key = path / "master.key"
        self.file = path / "pulse.sqlite"
        if not key.exists() and not os.getenv("PULSE_KEY"):
            if self.file.exists():
                raise RuntimeError("Missing PULSE_KEY or master.key")
            with os.fdopen(os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
                f.write(Fernet.generate_key())
        self.box = Fernet(os.getenv("PULSE_KEY") or key.read_bytes())
        with self.db() as db:
            db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS sites(
              id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, url TEXT UNIQUE, auth TEXT,
              secret BLOB, snapshot TEXT, policy TEXT, due INT DEFAULT 0, error TEXT DEFAULT '');
            CREATE TABLE IF NOT EXISTS network_state(
              site INTEGER PRIMARY KEY REFERENCES sites ON DELETE CASCADE,
              failures INTEGER NOT NULL, next_retry INTEGER NOT NULL, reason TEXT NOT NULL);
            CREATE TRIGGER IF NOT EXISTS clear_network_on_pause AFTER UPDATE OF policy ON sites
              WHEN NOT json_extract(NEW.policy,'$.enabled')
              BEGIN DELETE FROM network_state WHERE site=NEW.id; END;
            CREATE TABLE IF NOT EXISTS logs(
              id INTEGER PRIMARY KEY AUTOINCREMENT, site INTEGER REFERENCES sites ON DELETE CASCADE,
              ts INTEGER, kind TEXT, aid INT, group_id INT, score INT, ms INT, rid TEXT, model TEXT, reported TEXT, detail TEXT,
              prompt BLOB, answer BLOB);
            CREATE INDEX IF NOT EXISTS logs_recent ON logs(site,kind,ts);
            CREATE UNIQUE INDEX IF NOT EXISTS request_once ON logs(site,rid) WHERE rid IS NOT NULL;
            CREATE TABLE IF NOT EXISTS holds(
              site INTEGER REFERENCES sites ON DELETE CASCADE, aid INTEGER, original INT, stage TEXT,
              due INT, passed INT DEFAULT 0, PRIMARY KEY(site, aid));
            CREATE TABLE IF NOT EXISTS spend(site INT REFERENCES sites ON DELETE CASCADE, ts INT);
            CREATE INDEX IF NOT EXISTS spend_recent ON spend(site,ts);
            CREATE INDEX IF NOT EXISTS holds_due ON holds(site,stage,due);
            CREATE TABLE IF NOT EXISTS templates(
              id INTEGER PRIMARY KEY AUTOINCREMENT, site INTEGER REFERENCES sites ON DELETE CASCADE,
              name TEXT NOT NULL, prompt BLOB NOT NULL, created INT NOT NULL, updated INT NOT NULL);
            CREATE TABLE IF NOT EXISTS users(
              id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
              password_hash TEXT NOT NULL, created INT NOT NULL, last_login INT,
              role TEXT NOT NULL DEFAULT 'user');
            CREATE TABLE IF NOT EXISTS site_users(
              site INTEGER REFERENCES sites ON DELETE CASCADE,
              user_id INTEGER REFERENCES users ON DELETE CASCADE,
              role TEXT NOT NULL DEFAULT 'owner', PRIMARY KEY(site,user_id));
            CREATE INDEX IF NOT EXISTS site_users_user ON site_users(user_id,site);
            """)
            user_columns = {row[1] for row in db.execute("PRAGMA table_info(users)")}
            if "role" not in user_columns:
                db.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user'")
            if "enabled" not in user_columns:
                db.execute("ALTER TABLE users ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1")
            if "session_version" not in user_columns:
                db.execute("ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 1")
            # The very first account originally claimed the local sites during setup.
            db.execute("""UPDATE users SET role='admin' WHERE id=(SELECT min(id) FROM users)
                          AND NOT EXISTS (SELECT 1 FROM users WHERE role='admin')""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(logs)")}
            for column, definition in (("prompt", "BLOB"), ("answer", "BLOB"), ("group_id", "INT"), ("meta", "TEXT")):
                if column not in columns:
                    db.execute(f"ALTER TABLE logs ADD COLUMN {column} {definition}")
            for row in db.execute("SELECT id,policy FROM sites"):
                policy = json.loads(row["policy"] or "{}")
                if policy.get("prompt_mode") == "custom" and str(policy.get("prompt_text", "")).strip():
                    if not db.execute("SELECT 1 FROM templates WHERE site=? LIMIT 1", (row["id"],)).fetchone():
                        stamp = now()
                        db.execute("INSERT INTO templates(site,name,prompt,created,updated) VALUES(?,?,?,?,?)",
                                   (row["id"], str(policy.get("prompt_name") or "自定义模板")[:80],
                                    self.box.encrypt(str(policy["prompt_text"]).strip().encode()), stamp, stamp))
                if any(key in policy for key in ("prompt_mode", "prompt_name", "prompt_text")):
                    for key in ("prompt_mode", "prompt_name", "prompt_text"):
                        policy.pop(key, None)
                    db.execute("UPDATE sites SET policy=? WHERE id=?", encode(policy), row["id"])
            db.executescript(precise.SCHEMA)
            db.executescript(insights.SCHEMA)
            db.executescript(passive.SCHEMA)
            db.executescript(pulse_analytics.SCHEMA)
            db.execute("""UPDATE sites SET error='上次精准检测中断，已暂停自动任务',
                       policy=json_set(policy,'$.auto',json('false'),'$.enabled',json('false'))
                       WHERE id IN (SELECT site FROM bindings UNION SELECT site FROM rounds WHERE state='running')""")
            db.execute("UPDATE rounds SET state='interrupted' WHERE state='running'")
            db.execute("UPDATE holds SET stage='check' WHERE stage NOT IN ('hold','check')")
            db.execute("""UPDATE sites SET error='上次迁移中断，请核对分组',
                        policy=json_set(policy,'$.auto',json('false'),'$.enabled',json('false'))
                        WHERE id IN (SELECT site FROM holds WHERE stage='check')""")
            for row in db.execute("SELECT secret FROM sites"):
                self.box.decrypt(row[0])

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.file, timeout=8)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    def rows(self, sql, *args):
        with self.db() as db:
            return [dict(row) for row in db.execute(sql, args)]

    def execute(self, sql, *args):
        with self.db() as db:
            return db.execute(sql, args).lastrowid

    def seal(self, obj):
        return self.box.encrypt(encode(obj).encode())

    def seal_text(self, value):
        return self.box.encrypt(str(value).encode("utf-8"))

    def open_text(self, value):
        return self.box.decrypt(value).decode("utf-8")

    def site(self, sid):
        row = self.rows("SELECT * FROM sites WHERE id=?", sid)
        if not row:
            raise Problem("站点不存在")
        s = row[0]
        s["secret"] = json.loads(self.box.decrypt(s["secret"]))
        for key in ("snapshot", "policy"):
            s[key] = json.loads(s[key])
        s["policy"] = dict(DEFAULT, **s["policy"])
        return s

    def user_count(self):
        return self.rows("SELECT count(*) AS n FROM users")[0]["n"]

    def user(self, uid, version=None):
        sql = "SELECT id,username,created,last_login,role,enabled FROM users WHERE id=?"
        if version is not None:
            rows = self.rows(sql+" AND enabled=1 AND session_version=?", uid, version)
        else:
            rows = self.rows(sql, uid)
        if rows:
            rows[0]["enabled"] = bool(rows[0]["enabled"])
        return rows[0] if rows else None

    def user_by_name(self, username):
        rows = self.rows("SELECT * FROM users WHERE username=?", username)
        return rows[0] if rows else None

    def user_sites(self, uid):
        return self.rows("""SELECT s.id,s.name,s.url,s.auth,s.error FROM sites s
                          JOIN site_users su ON su.site=s.id WHERE su.user_id=? ORDER BY s.id""", uid)

    def owns_site(self, uid, sid):
        return bool(self.rows("SELECT 1 FROM site_users WHERE user_id=? AND site=?", uid, sid))

    def claim_all_sites(self, uid):
        self.execute("INSERT OR IGNORE INTO site_users(site,user_id,role) SELECT id,?,'owner' FROM sites", uid)

    def create_user(self, username, password_hash):
        return self.execute("INSERT INTO users(username,password_hash,created,role) VALUES(?,?,?,'user')",
                            username, password_hash, now())

    def create_admin(self, username, password_hash):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                raise Problem("已完成初始化，请直接登录")
            uid = db.execute("""INSERT INTO users(username,password_hash,created,role)
                              VALUES(?,?,?,'admin')""", (username, password_hash, now())).lastrowid
            db.execute("INSERT INTO site_users(site,user_id,role) SELECT id,?,'owner' FROM sites", (uid,))
            return uid

    def log(self, sid, kind, detail, aid=None, group=None, score=None, ms=None, rid=None, model="", reported="",
            prompt="", answer="", meta=None):
        seal_text = lambda value: self.box.encrypt(str(value).encode()) if value else None
        return self.execute("""INSERT INTO logs(site,ts,kind,aid,group_id,score,ms,rid,model,reported,detail,prompt,answer,meta)
                     VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     sid, now(), kind, aid, group, score, ms, rid, model, reported, detail,
                     seal_text(prompt), seal_text(answer), encode(meta) if meta else None)

    def public(self, sid):
        s = self.site(sid)
        secret = s.pop("secret")
        s["hasMain"] = bool(secret.get("primary"))
        s["hasReview"] = bool(secret.get("secondary"))
        s["savedSlots"] = list(secret.get("slot_keys", {}).keys())
        s["templates"] = self.templates(sid)
        s["bindings"] = self.rows("SELECT aid,gid,stage FROM bindings WHERE site=?", sid)
        s["round"] = next(iter(self.rows("SELECT * FROM rounds WHERE site=?", sid)), None)
        s["logs_total"] = self.rows("SELECT count(*) AS n FROM logs WHERE site=?", sid)[0]["n"]
        s["logs"] = self.logs_public(sid, limit=300)
        s["logs_more"] = s["logs_total"] > len(s["logs"])
        s["holds"] = self.rows("SELECT * FROM holds WHERE site=? ORDER BY due", sid)
        s["network"] = self.network(sid)
        s["spent"] = self.spent(sid)
        s["budgetExhausted"] = s["spent"] >= s["policy"]["budget"]
        stamp = now()
        s["quality"] = insights.summary(self, sid, s["policy"], stamp)
        s["analytics"] = pulse_analytics.summary(self, sid, s["policy"], stamp)
        s["passive"] = passive.summary(self, sid, s["policy"])
        return s

    def logs_public(self, sid, before=None, limit=300):
        limit = max(1, min(int(limit), 500))
        if before is None:
            rows = self.rows("SELECT * FROM logs WHERE site=? ORDER BY id DESC LIMIT ?", sid, limit)
        else:
            rows = self.rows("SELECT * FROM logs WHERE site=? AND id<? ORDER BY id DESC LIMIT ?",
                             sid, int(before), limit)
        return self.decode_logs(rows)

    def decode_logs(self, rows):
        for log in rows:
            if log.get("meta"):
                log["meta"] = json.loads(log["meta"])
            for key in ("prompt", "answer"):
                if log.get(key):
                    try:
                        log[key] = self.box.decrypt(log[key]).decode("utf-8")
                    except Exception:
                        log[key] = ""
        return rows

    def templates(self, sid):
        result = []
        for row in self.rows("SELECT id,name,prompt,created,updated FROM templates WHERE site=? ORDER BY id", sid):
            result.append({"id": row["id"], "name": row["name"], "prompt": self.open_text(row["prompt"]),
                           "created": row["created"], "updated": row["updated"]})
        return result

    def template(self, sid, tid):
        row = self.rows("SELECT id,name,prompt,created,updated FROM templates WHERE site=? AND id=?", sid, tid)
        if not row:
            raise Problem("检测模板不存在")
        row = row[0]
        row["prompt"] = self.open_text(row["prompt"])
        return row

    def spent(self, sid):
        return self.rows("SELECT count(*) AS n FROM spend WHERE site=? AND ts>?", sid, now()-86400)[0]["n"]

    def spend(self, sid, budget):
        # Reserve under the same write lock as the rolling count for parallel slots.
        stamp = now()
        with self.db() as db:
            reserved = db.execute("""INSERT INTO spend(site,ts) SELECT ?,? WHERE
                       (SELECT count(*) FROM spend WHERE site=? AND ts>?) < ?""",
                       (sid,stamp,sid,stamp-86400,budget))
            if not reserved.rowcount:
                raise Problem("已达到近 24 小时检测预算")

    def network(self, sid):
        rows = self.rows("SELECT failures,next_retry,reason FROM network_state WHERE site=?", sid)
        return dict(rows[0], paused=rows[0]["failures"] >= NETWORK_LIMIT) if rows else None

    def unresolved(self, sid):
        return bool(self.rows("""SELECT 1 FROM bindings WHERE site=?
                       UNION ALL SELECT 1 FROM holds WHERE site=? AND stage!='hold' LIMIT 1""", sid, sid))

    def network_failed(self, sid, reason, mode, *, model_attempted=False):
        # Called under the site lock. Only the scheduler can enter recovery.
        stamp = now()
        with self.db() as db:
            row = db.execute("""SELECT json_extract(policy,'$.interval') AS minutes
                             FROM sites WHERE id=? AND json_extract(policy,'$.enabled')""", (sid,)).fetchone()
            if not row:
                return
            prev = db.execute("SELECT failures,reason FROM network_state WHERE site=?", (sid,)).fetchone()
            count = min(NETWORK_LIMIT, 1 + (prev["failures"] if prev else 0))
            paused = count >= NETWORK_LIMIT
            delay = NETWORK_CHECK_SECONDS if paused or mode == "followup" else row["minutes"] * 60
            retry = stamp + delay
            db.execute("INSERT OR REPLACE INTO network_state(site,failures,next_retry,reason) VALUES(?,?,?,?)",
                       (sid, count, retry, reason))
            if mode == "tick" and (not paused or model_attempted):
                db.execute("UPDATE sites SET due=? WHERE id=?", (stamp + row["minutes"] * 60, sid))
            db.execute("UPDATE sites SET error='' WHERE id=?", (sid,))
            # Repeated identical maintenance checks must not flood the event list.
            if not prev or prev["failures"] != count or reason != prev["reason"]:
                action = ("临时暂停巡检，每分钟检查连接" if paused else f"{delay//60} 分钟后重试")
                detail = f"{reason} · 连续 {count} 轮网络异常，{action}"
                db.execute("INSERT INTO logs(site,ts,kind,detail) VALUES(?,?,'warn',?)", (sid, stamp, detail))

    def network_ok(self, sid):
        with self.db() as db:
            if db.execute("DELETE FROM network_state WHERE site=?", (sid,)).rowcount:
                db.execute("UPDATE sites SET error='' WHERE id=?", (sid,))
                db.execute("INSERT INTO logs(site,ts,kind,detail) VALUES(?,?,'sync',?)",
                           (sid, now(), "站点连接已恢复，继续按原策略检测"))

    def fault(self, sid, message, stop=False):
        if stop:
            self.execute("DELETE FROM followups WHERE site=?", sid)
            self.execute("""UPDATE sites SET error=?,policy=json_set(policy,'$.enabled',json('false'),
                         '$.auto',json('false')) WHERE id=?""", message, sid)
        else:
            self.execute("UPDATE sites SET error=? WHERE id=?", message, sid)
        self.log(sid, "error", message)


class Monitor:
    def __init__(self, db, sid, client=None):
        self.db, self.sid = db, sid
        self.s = db.site(sid)
        self.p = self.s["policy"]
        self.keys = self.s["secret"]
        self.client = client or Client(self.s["url"], self.keys, self.save_secret, self.p["model"])
        self.client.reasoning_effort = self.p["reasoning_effort"]

    def save_secret(self, secret):
        self.db.execute("UPDATE sites SET secret=? WHERE id=?", self.db.seal(secret), self.sid)

    def sync(self):
        snap = self.client.snapshot()
        self.s["snapshot"] = snap
        self.db.execute("UPDATE sites SET snapshot=?,error='' WHERE id=?", encode(snap), self.sid)
        return snap

    def stage_rows(self):
        return self.db.rows("SELECT * FROM holds WHERE site=? ORDER BY due,aid", self.sid)

    def model_circuit_open(self):
        until = int(self.p.get("circuit_until") or 0)
        if until > now():
            return True
        if until:
            self.p["circuit_until"] = 0
            self.p["circuit_reason"] = ""
            self.db.execute("UPDATE sites SET policy=? WHERE id=?", encode(self.p), self.sid)
        return False

    def trip_model_circuit(self, reason):
        until = now() + 30 * 60
        if int(self.p.get("circuit_until") or 0) >= until:
            return
        self.p["circuit_until"] = until
        self.p["circuit_reason"] = reason
        self.db.execute("DELETE FROM followups WHERE site=?", self.sid)
        self.db.execute("UPDATE sites SET policy=? WHERE id=?", encode(self.p), self.sid)
        self.db.log(self.sid, "warn", "模型级熔断，暂停自动隔离 30 分钟 · " + reason)

    def configure(self, data):
        prev = self.p
        if precise.bindings(self):
            raise Problem("请先处理未清理的临时关联")
        p = {"model": str(data.get("model", "")).strip(),
             "interval": number(data.get("interval"), 1, 1440),
             "recheck": number(data.get("recheck"), 3, 1440),
             "budget": number(data.get("budget"), 1, 5000),
             "floor": number(data.get("floor"), 1, 5000),
             "enabled": data.get("enabled") is True, "auto": data.get("auto") is True,
             "verified": data.get("verified") is True}
        p["circuit_until"] = 0 if data.get("model", prev.get("model")) != prev.get("model") else prev.get("circuit_until", 0)
        p["circuit_reason"] = "" if not p["circuit_until"] else prev.get("circuit_reason", "")
        p["priority_mode"] = data.get("priority_mode", prev.get("priority_mode", "active"))
        for field in ("passive", "rapid", "auto_fingerprint"):
            p[field] = data.get(field, prev[field])
            if type(p[field]) is not bool:
                raise Problem("请使用开关设置检测选项")
        p["reasoning_effort"] = data.get("reasoning_effort", prev["reasoning_effort"])
        if p["reasoning_effort"] not in ("", "low", "medium", "high", "xhigh"):
            raise Problem("推理强度无效")
        if p["priority_mode"] not in ("active", "all"):
            raise Problem("账号优先级策略无效")
        if not p["model"] or len(p["model"]) > 120:
            raise Problem("请指定检测模型")
        for k in ("main", "hold", "review"):
            p[k] = number(data.get(k), 0, 2**53-1)
        gids = [p[k] for k in ("main", "hold", "review") if p[k]]
        groups = {g["id"]: g for g in self.s["snapshot"]["groups"]}
        if not p["main"] or len(set(gids)) != len(gids):
            raise Problem("必须选择生产组，三个分组不能重叠")
        if any(g not in groups or groups[g]["platform"] != "openai" or
               groups[g]["status"] != "active" for g in gids):
            raise Problem("请选择可用的 OpenAI 分组")
        changed = any(p[k] != prev[k] for k in ("model", "main", "hold", "review", "reasoning_effort"))
        changed |= p["priority_mode"] != prev.get("priority_mode", "active")
        if self.stage_rows() and changed:
            raise Problem("已有隔离任务，请先核对原分组并完成处置")
        for k in ("primary", "secondary"):
            new = str(data.get(k, "")).strip()
            if new:
                if len(new) > 4096 or not new.isascii() or not new.isprintable():
                    raise Problem("模型密钥格式错误")
                self.keys[k] = new
                changed = True
        if prev["review"] != p["review"] and not data.get("secondary","").strip():
            self.keys.pop("secondary", None)
        if prev["main"] != p["main"] and not data.get("primary","").strip():
            self.keys.pop("primary", None)
        changed |= precise.configure_slots(p,prev,self.keys,data,groups,self.s["snapshot"])
        if p["mode"] == "random" and not self.keys.get("primary"):
            raise Problem("随机抽样需要生产检测密钥")
        if not self.s["snapshot"]["usage"]:
            raise Problem("需要 usage.read 权限")
        if p["auto"]:
            if not p["verified"] or len(gids) != 3 or not self.keys.get("secondary"):
                raise Problem("自动迁移需要三个组、复检密钥及分组隔离确认")
            if self.keys.get("primary") == self.keys["secondary"]:
                raise Problem("复检密钥必须独立绑定复检组")
            if any(h["stage"] != "hold" for h in self.stage_rows()):
                raise Problem("有迁移待核查，请先处理")
            if changed or not self.db.rows("""SELECT id FROM logs WHERE site=? AND kind='sample'
                    AND score IS NOT NULL AND ts>? AND id>? AND json_extract(meta,'$.confirmed')=1
                    AND json_extract(meta,'$.version')=? LIMIT 1""",
                    self.sid, now()-86400, prev.get("epoch", 0), VERSION):
                raise Problem("请先关闭自动迁移，保存策略并完成一次能确认账号归属的质量检测")
        p["epoch"] = prev.get("epoch", 0)
        if changed or p["auto"] != prev.get("auto"):
            p["epoch"] = self.db.rows("SELECT coalesce(max(id),0) n FROM logs WHERE site=?", self.sid)[0]["n"]
        if changed and not p["auto"]:
            p["verified"] = False
        self.db.execute("UPDATE sites SET policy=?,secret=?,due=?,error='' WHERE id=?",
                        encode(p), self.db.seal(self.keys), now()+60*p["interval"], self.sid)
        if changed or not insights.automatic(p) or any(prev[k]!=p[k] for k in ("passive","auto","rapid","auto_fingerprint")):
            self.db.execute("DELETE FROM followups WHERE site=?", self.sid)
        if changed or not p["passive"]:
            passive.clear(self.db, self.sid)
        if changed:
            self.db.execute("DELETE FROM quality_state WHERE site=?", self.sid)
            self.db.execute("DELETE FROM rounds WHERE site=?", self.sid)
        label = "逐账号精准检测" if p["mode"] == "precise" else "随机抽样"
        self.db.log(self.sid, "config", label + (" · 自动隔离" if p["auto"] else " · 不自动隔离"))
        self.s["policy"] = self.p = p
        self.client.reasoning_effort = p["reasoning_effort"]
        if isinstance(self.client, Client):
            self.client.model = p["model"]

    def probe(self, expected, group, key, template=None, *, question=None, stage="standard"):
        p = self.p
        if not p["main"]:
            raise Problem("请先保存检测策略")
        self.db.spend(self.sid, p["budget"])
        custom = template["prompt"] if template else ""
        res = self.client.detect(key, p["model"], group, expected, custom, question=question)
        account = next((a for a in self.s["snapshot"]["accounts"] if a["id"] == res["aid"]), None)
        if not account or (not expected and group not in account["groups"]) or (expected and res["aid"] != expected):
            raise Problem("采样账号不在预期分组中")
        if not expected and not precise.eligible(account, p):
            raise AccountUnavailable("随机路由命中不可测账号，本次未评分")
        res["group"] = group
        res.setdefault("meta", {}).update(stage="custom" if template else stage,
                                           version=VERSION if not template else None)
        if not template and res["meta"].get("upstream_model_mismatch"):
            res.update(score=None, detail="上游声明与转发模型不一致，保留回答，不计质量分")
        return res

    def record(self, res, kind="sample"):
        res["_id"] = self.db.log(self.sid, kind, model=self.p["model"], **res)

    def sample(self, expected=None):
        res = self.probe(expected, self.p["review" if expected else "main"],
                         self.keys["secondary" if expected else "primary"],
                         stage="review" if expected else "standard")
        self.record(res, "retest" if expected else "sample")
        return res

    def manual_sample(self, target, template, confirmed_group):
        account = precise.manual_account(self.s, target, confirmed_group)
        if confirmed_group is None:
            result = self.probe(target, self.p["main"], self.keys["primary"], template)
        else:
            key = self.keys["secondary"]
            precise.check_slots(self, {confirmed_group: key})
            if self.db.spent(self.sid) >= self.p["budget"]:
                raise Problem("近 24 小时可用预算不足")
            with precise.temporary_group(self, account, confirmed_group):
                result = self.probe(target, confirmed_group, key, template)
        self.record(result)
        insights.finish(self, [result], now())

    def fingerprint(self, target=None, group=None, key=None):
        import fingerprint
        p = self.p
        if not p["main"] or self.db.spent(self.sid)+3 > p["budget"]:
            raise Problem("请设置生产组并预留三次检测预算")
        accounts = self.s["snapshot"]["accounts"]
        original = next((a["groups"] for a in accounts if a["id"] == target), None)
        def ask(prompt, expected):
            if target and expected is not None:
                precise.confirm(self, group, target, original)
            elif expected is not None:
                current = self.client.account(expected)
                if not precise.eligible(current, p):
                    raise AccountUnavailable("指纹样本账号已不可测，停止后续请求")
            self.db.spend(self.sid, p["budget"])
            res = self.client.ask(key or self.keys["primary"], p["model"], group or p["main"], target or expected, prompt)
            if target and res["aid"] != target:
                raise Problem("指纹样本账号不符")
            if not any(a["id"] == res["aid"] and precise.eligible(a, p) for a in accounts):
                raise Problem("样本账号不在可测生产账号中")
            self.db.log(self.sid, "probe", "指纹样本", res["aid"], ms=res["ms"], rid=res["rid"],
                        group=group or p["main"], model=p["model"], reported=res["reported"],
                        meta=dict(res.get("meta",{}),stage="fingerprint"), prompt=prompt, answer=res["text"])
            if res.get("meta",{}).get("unscored"):
                raise ProbeUnavailable(res["meta"]["unscored"])
            return res
        aid, report = fingerprint.identify(p["model"], ask)
        self.db.log(self.sid, "fingerprint", report, aid, group=group or p["main"], model=p["model"],
                    meta={"stage":"fingerprint"})

    def log_move(self, aid, src, dst, label):
        self.db.log(self.sid, "intent", f"准备{label} · {src} → {dst}", aid)
        if src == self.p["review"] and dst == self.p["hold"]:
            # Only rollback may leave the review group after a mid-test rate limit.
            self.client.change_group(aid, src, dst, returning=True)
        else:
            self.client.change_group(aid, src, dst)
        self.db.log(self.sid, "move", f"{label} · {src} → {dst}", aid)

    def can_move(self):
        if not self.p["auto"] or not self.p["verified"]:
            raise Problem("自动迁移尚未授权")
        snap = self.s["snapshot"]
        if not snap["usage"] or any(not any(g["id"] == self.p[k] and g["status"] == "active"
                and g["platform"] == "openai" for g in snap["groups"]) for k in ("main","hold","review")):
            raise Problem("站点分组或授权变化，迁移已停止")
        if any(h["stage"] != "hold" for h in self.stage_rows()):
            raise Problem("存在待人工核查的迁移")

    def quarantine(self, aid):
        p = self.p
        snap = self.sync()
        self.can_move()
        if self.model_circuit_open():
            self.db.log(self.sid, "warn", "模型级熔断期间不执行自动隔离", aid)
            return
        active = [a for a in snap["accounts"] if a["groups"] == [p["main"]]
                  and a["ready"] and a["platform"] == "openai"]
        if not any(a["id"] == aid for a in active) or len(active) <= p["floor"]:
            self.db.log(self.sid, "warn", "共享账号、状态不符或已到生产组保留数量，仅告警", aid)
            return
        if any(p["review"] in a["groups"] for a in snap["accounts"]):
            raise Problem("复检组已被占用，停止隔离")
        if self.db.rows("SELECT id FROM logs WHERE site=? AND kind='move' AND ts>? AND detail LIKE '隔离%'",
                        self.sid, now()-900):
            self.db.log(self.sid, "warn", "15 分钟内已隔离一个账号，触发保护", aid)
            return
        self.db.execute("INSERT INTO holds(site,aid,original,stage,due) VALUES(?,?,?,'moving',?)",
                        self.sid, aid, p["main"], now()+p["recheck"]*60)
        try:
            self.log_move(aid, p["main"], p["hold"], "隔离")
        except (AccountUnavailable, BeforeWriteReadUnavailable) as exc:
            self.db.execute("DELETE FROM holds WHERE site=? AND aid=?", self.sid, aid)
            self.db.log(self.sid, "skip", f"{exc}，未执行隔离", aid)
            return
        self.db.execute("UPDATE holds SET stage='hold' WHERE site=? AND aid=?", self.sid, aid)
        self.db.execute("DELETE FROM followups WHERE site=? AND aid=?", self.sid, aid)
        self.sync()

    def defer_review(self, aid, reason):
        self.db.execute("UPDATE holds SET stage='hold',due=? WHERE site=? AND aid=?",
                        now()+60*self.p["recheck"], self.sid, aid)
        self.db.log(self.sid, "skip", f"{reason}，已推迟复检", aid)

    def check_connection(self):
        """No model probes, group changes, evaluation or follow-up work during recovery."""
        if self.db.unresolved(self.sid):
            raise Problem("有临时关联或分组迁移待核查")
        snap = self.sync()
        if not snap["usage"]:
            raise Problem("缺少 usage.read 权限，无法确认账号归属")
        if self.p["mode"] == "precise":
            keys = self.keys.get("slot_keys", {})
            precise.check_slots(self, {gid: keys.get(str(gid)) for gid in self.p["slots"]})
        if self.p["auto"]:
            self.can_move()

    def review(self, h, snap=None):
        p, aid = self.p, h["aid"]
        snap = snap or self.sync()
        self.can_move()
        account = next((a for a in snap["accounts"] if a["id"] == aid), None)
        if not account or account["groups"] != [p["hold"]] or account["platform"] != "openai":
            raise Problem("隔离账号分组或平台已变化，未执行复检，请人工核查")
        if not account["ready"]:
            self.defer_review(aid, account.get("reason") or "账号不可用")
            return False
        if self.db.spent(self.sid) >= p["budget"]:
            raise Problem("已达到近 24 小时检测预算")
        if any(p["review"] in a["groups"] for a in snap["accounts"]):
            raise Problem("复检组已被占用，未修改任何分组")
        self.db.execute("UPDATE holds SET stage='moving' WHERE site=? AND aid=?", self.sid, aid)
        try:
            self.log_move(aid, p["hold"], p["review"], "移入复检")
        except (AccountUnavailable, BeforeWriteReadUnavailable) as exc:
            self.defer_review(aid, str(exc))
            return False
        count = 0
        try:
            time.sleep(2)
            members = [a for a in self.sync()["accounts"] if p["review"] in a["groups"]]
            if len(members) != 1 or members[0]["id"] != aid or members[0]["groups"] != [p["review"]]:
                raise Problem("复检组不是单一目标账号，停止检测")
            if not members[0]["ready"]:
                raise AccountUnavailable(members[0].get("reason") or "账号不可用")
            result = self.sample(aid)
            if result["score"] == 100:
                count = h["passed"] + 1
        except AccountUnavailable as exc:
            count = h["passed"]
            self.db.log(self.sid, "skip", f"{exc}，已推迟复检", aid)
        except RemoteError as exc:
            if exc.code == 429 and not exc.management:
                count = h["passed"]
            raise
        finally:
            # An inconclusive test can only return to quarantine, never to production.
            restore = count >= 2 and h["original"] == p["main"]
            if restore:
                try:
                    self.log_move(aid, p["review"], h["original"], "恢复原组")
                except AccountUnavailable as exc:
                    restore, count = False, h["passed"]
                    self.db.log(self.sid, "skip", f"{exc}，暂不恢复生产组", aid)
            if restore:
                self.db.execute("DELETE FROM holds WHERE site=? AND aid=?", self.sid, aid)
                self.db.log(self.sid, "reset", "复检通过，重新累计", aid)
            else:
                self.log_move(aid, p["review"], p["hold"], "返回隔离")
                self.db.execute("UPDATE holds SET stage='hold',passed=?,due=? WHERE site=? AND aid=?",
                                count, now()+60*p["recheck"], self.sid, aid)
            self.sync()
        return True

    def cycle(self, mode, target=None, template_id=None, confirmed_group=None):
        try:
            self._cycle(mode, target, template_id, confirmed_group)
        except Exception:
            if precise.bindings(self):
                self.db.execute("UPDATE bindings SET stage='check' WHERE site=?", self.sid)
                msg = "临时关联待核查，已停止自动任务。请在隔离复检页核查清理"
                self.db.fault(self.sid, msg, True)
                raise Problem(msg) from None
            if any(h["stage"] == "moving" for h in self.stage_rows()):
                self.db.execute("UPDATE holds SET stage='check' WHERE site=? AND stage='moving'", self.sid)
                self.db.fault(self.sid, "迁移未确认，已停止自动任务。请在 Sub2API 核对分组", True)
                raise Problem("迁移未确认，已停止自动任务。请在 Sub2API 核对分组") from None
            raise

    def _cycle(self, mode, target, template_id=None, confirmed_group=None):
        p = self.p
        self.model_circuit_open()
        if confirmed_group is not None and (mode != "sample" or target is None or p["mode"] != "random"):
            raise Problem("本次临时加组授权仅限单账号检测")
        if mode in ("cleanup", "startup"):
            precise.reconcile(self, manual=mode=="cleanup")
            return
        if template_id is not None and (mode != "sample" or target is None):
            raise Problem("自定义检测模板只能用于指定账号的质量检测")
        template = self.db.template(self.sid, template_id) if template_id is not None else None
        if precise.bindings(self) and mode != "sync":
            raise Problem("存在待清理的精准检测关联")
        if mode == "sync":
            self.sync()
            insights.observe(self, now())
            self.db.log(self.sid, "sync", "分组与账号同步完成")
            return
        due = [h for h in self.stage_rows() if h["due"] <= now() and h["stage"] == "hold"]
        if mode in ("review", "tick", "followup") and due and p["auto"]:
            snap = self.sync()
            for h in due:
                try:
                    reviewed = self.review(h, snap)
                except RemoteError as exc:
                    if mode not in ("tick", "followup") or exc.code != 429 or exc.management:
                        raise
                    self.db.log(self.sid, "skip", "复检请求限流（429），已返回隔离组", h["aid"])
                    return
                if reviewed:
                    break
            return
        if mode == "review":
            raise Problem("暂无到期的自动复检任务")
        if mode == "followup":
            job = insights.take_due(self, now())
            if not job:
                return
            snap = self.sync()
            if not snap["usage"]:
                raise Problem("缺少 usage.read 权限，无法确认账号归属")
            if job["aid"] not in {a["id"] for a in precise.candidates_for(snap["accounts"], p)}:
                self.db.log(self.sid, "skip", "复核目标已不可用或不在当前巡检优先级，已取消", job["aid"])
                return
            precise.scan(self, job["aid"], scheduled=True, job=job)
            return
        snap = self.sync()
        if not snap["usage"]:
            raise Problem("缺少 usage.read 权限，无法确认账号归属")
        if mode == "tick":
            insights.observe(self, now())
        if target is not None and p["mode"] == "random" and mode == "sample":
            self.manual_sample(target, template, confirmed_group)
            return
        if p["mode"] == "precise":
            started = now()
            precise.scan(self, target, mode == "fingerprint", template, scheduled=mode=="tick")
            if not target:
                self.db.execute("UPDATE sites SET due=? WHERE id=?", max(now()+30,started+p["interval"]*60), self.sid)
            return
        if target is not None:
            raise Problem("请先启用逐账号精准检测")
        if not p["main"]:
            raise Problem("请先保存检测策略")
        if mode != "fingerprint":
            self.db.execute("UPDATE sites SET due=? WHERE id=?", now()+60*p["interval"], self.sid)
        if not any(precise.eligible(a, p) for a in snap["accounts"]):
            self.db.log(self.sid, "skip", "生产组暂无可测账号，本次未发送请求")
            return
        if mode == "fingerprint":
            self.fingerprint()
            return
        try:
            result = self.sample()
        except AccountUnavailable as exc:
            self.db.log(self.sid, "skip", str(exc))
            return
        except RemoteError as exc:
            if mode != "tick" or exc.code != 429 or exc.management:
                raise
            self.db.log(self.sid, "skip", "随机抽样请求限流（429），未评分")
            return
        insights.finish(self, [result], now(), scheduled=mode=="tick")

    def evaluate(self, res):
        p = self.p
        if not res["meta"].get("confirmed") or res["score"] is None or res["score"] > 50:
            return
        aid = res["aid"]
        if self.model_circuit_open():
            return
        model_rows = self.db.rows("""SELECT aid,score FROM logs
                                  WHERE site=? AND kind='sample' AND model=? AND score IS NOT NULL
                                    AND ts>? AND id>? AND json_extract(meta,'$.version')=?
                                    AND json_extract(meta,'$.confirmed')=1
                                    ORDER BY id DESC LIMIT 3""",
                                  self.sid, p["model"], now()-1800, p.get("epoch", 0), VERSION)
        model_accounts = {r["aid"] for r in model_rows if r["aid"] is not None}
        if len(model_rows) == 3 and len(model_accounts) >= 2 and all(r["score"]<=50 for r in model_rows):
            self.trip_model_circuit("同一模型在多个账号上连续低分")
            return
        recent = self.db.rows("""SELECT score,meta,reported FROM logs WHERE site=? AND aid=? AND
                             (kind='reset' OR (kind='sample' AND model=? AND json_extract(meta,'$.version')=?
                              AND json_extract(meta,'$.confirmed')=1))
                             AND ts>? AND id>? ORDER BY id DESC LIMIT 3""",
                              self.sid, aid, p["model"], VERSION,
                              now()-3600, p.get("epoch", 0))
        path = insights.route(p, res)
        if len(recent) == 3 and all(r["score"] is not None and r["score"] <= 50 and
                insights.route(p, dict(r, meta=json.loads(r["meta"]))) == path for r in recent):
            self.db.log(self.sid, "warn", "同账号一小时内连续三次低分", aid)
            if p["auto"] and not self.db.rows("SELECT 1 FROM followups WHERE site=? AND aid=?", self.sid, aid):
                self.quarantine(aid)
