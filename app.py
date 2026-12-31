"""Pulse is a single-process service. One lock serializes each site's remote operations."""
from collections import defaultdict
from contextlib import contextmanager
import os
import hashlib
import hmac
import re
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from urllib.parse import urlsplit

from flask import g, Flask, request, jsonify, session, send_from_directory
from waitress import serve

import precise
import pulse_analytics
from monitor import Store, Monitor, DEFAULT, NETWORK_LIMIT, Problem, RemoteError, now, encode
from subapi import Client, origin, login, ReadUnavailable, ProbeTransportUnavailable


def due_jobs(store, stamp):
    # An outage suppresses *all* patrols, follow-ups and quarantine jobs, even overdue ones.
    # Checking connectivity costs no model quota and is allowed with an exhausted budget.
    return store.rows("""SELECT s.id, s.due, (SELECT min(due) FROM followups WHERE site=s.id) AS next_check,
                         coalesce(n.failures,0)>=? AS recovering
        FROM sites s LEFT JOIN network_state n ON n.site=s.id
        WHERE json_extract(s.policy,'$.enabled') AND coalesce(n.next_retry,0)<=?
        AND (recovering OR (
          (SELECT count(*) FROM spend WHERE site=s.id AND ts>?) < json_extract(s.policy,'$.budget')
          AND (s.due<=? OR next_check<=? OR (json_extract(s.policy,'$.auto') AND EXISTS
              (SELECT 1 FROM holds WHERE site=s.id AND stage='hold' AND due<=?)))))""",
        NETWORK_LIMIT, stamp, stamp-86400, stamp, stamp, stamp)


SCHEDULED = ("tick", "followup", "recover")


def schedule_allowed(store, sid, mode, policy, stamp):
    # The user might have paused the site between the scheduler query and acquiring the lock.
    if not policy["enabled"]:
        return False
    network = store.network(sid)
    if network and network["next_retry"] > stamp:
        return False
    if mode == "recover":
        return bool(network and network["paused"])
    return not (network and network["paused"]) and store.spent(sid) < policy["budget"]


def scheduled_mode(row, stamp):
    if row["recovering"]:
        return "recover"
    check = row["next_check"]
    return "followup" if check is not None and check <= min(row["due"], stamp) else "tick"


def run_job(store, sid, mode, target=None, template_id=None, confirmed_group=None):
    scheduled = mode in SCHEDULED
    try:
        monitor = Monitor(store, sid)
        if mode == "recover":
            monitor.check_connection()
        else:
            monitor.cycle(mode, target, template_id, confirmed_group)
        if scheduled or (mode == "sync" and monitor.s["snapshot"]["usage"] and not store.unresolved(sid)):
            store.network_ok(sid)
    except Problem as exc:
        pending = store.unresolved(sid)
        remote = isinstance(exc, RemoteError)
        transient = (isinstance(exc, (ReadUnavailable, ProbeTransportUnavailable)) or
                     (remote and exc.admin_read and exc.code in (502, 503, 504)))
        if scheduled and not pending and (transient or (mode == "recover" and remote and exc.code == 429)):
            store.network_failed(sid, str(exc), mode, model_attempted=isinstance(exc, ProbeTransportUnavailable))
            return
        # No network retry or automatic restart for a write whose result is unknown.
        stop = pending or (remote and exc.code in (401, 403)) or scheduled
        if not pending and remote and exc.code in (429, 502, 503, 504):
            stop = False
        message = str(exc)
        if stop and "已停止" not in message:
            message += "，已暂停自动任务"
        store.fault(sid, message, stop)
        if target is None and mode not in ("followup", "recover"):
            store.execute("UPDATE sites SET due=? WHERE id=?", now()+300, sid)
            if not stop:
                store.execute("UPDATE holds SET due=? WHERE site=? AND due<=?", now()+300, sid, now())
    except Exception:
        store.fault(sid, "任务异常或记录重复，已停用自动任务", True)


def create_app(folder):
    app = Flask(__name__, static_folder="static")
    app.config.update(SECRET_KEY=secrets.token_bytes(32), MAX_CONTENT_LENGTH=32768,
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict",
                      SESSION_COOKIE_SECURE=os.getenv("PULSE_COOKIE_SECURE") == "1",
                      PERMANENT_SESSION_LIFETIME=43200)
    store = Store(folder)
    app.store = store
    locks = defaultdict(threading.Lock)
    pending = {}
    attempts = []
    password = os.environ.get("PULSE_PASSWORD", "")
    if password and len(password) < 14:
        raise ValueError("PULSE_PASSWORD must be at least 14 characters")
    allowed = {"localhost", "127.0.0.1", "::1"}
    if os.getenv("PULSE_HOST") and password:
        allowed.add(os.environ["PULSE_HOST"].lower())

    # Block the switch while a request or a scheduler iteration can start work.
    # A dispatched background job holds its per-site lock until its final cleanup.
    gate = threading.Lock()
    maintenance = False
    active = 0

    def enter():
        nonlocal active
        with gate:
            if maintenance:
                return False
            active += 1
            return True

    def leave():
        nonlocal active
        with gate:
            active -= 1

    def begin_maintenance():
        nonlocal maintenance
        with gate:
            if maintenance or active != 1 or not getattr(g, "entered", False):
                return False
            maintenance = True
            return True

    def end_maintenance():
        nonlocal maintenance
        with gate:
            maintenance = False

    app.begin_maintenance = begin_maintenance
    app.end_maintenance = end_maintenance

    @app.before_request
    def admission():
        if not enter():
            return jsonify(error="正在切换版本，请稍候"), 503
        g.entered = True

    @app.teardown_request
    def release_request(error):
        if g.pop("entered", False):
            leave()

    def account_required():
        return store.user_count() > 0

    def current_user():
        uid = session.get("uid")
        version = session.get("version")
        return store.user(uid, version) if type(uid) is int and type(version) is int else None

    def require_admin():
        user = current_user()
        if not user or user["role"] != "admin":
            from werkzeug.exceptions import Forbidden
            raise Forbidden("仅管理员可以执行此操作")
        return user

    def password_hash(password, salt=None):
        salt = salt or secrets.token_bytes(16)
        digest = hashlib.scrypt(str(password).encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
        return "scrypt$" + salt.hex() + "$" + digest.hex()

    def password_check(password, encoded):
        try:
            kind, salt, digest = encoded.split("$", 2)
            if kind != "scrypt":
                return False
            got = password_hash(password, bytes.fromhex(salt)).split("$", 2)[2]
            return hmac.compare_digest(got, digest)
        except (ValueError, TypeError):
            return False

    def valid_username(value):
        value = str(value or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{2,39}", value):
            raise Problem("用户名需为 3 到 40 位字母、数字、下划线、点或短横线")
        return value

    def valid_password(value):
        if not isinstance(value, str) or len(value) < 6 or len(value) > 256:
            raise Problem("密码长度需为 6 到 256 位")
        return value

    def require_site(sid):
        user = current_user()
        if not user or not store.owns_site(user["id"], sid):
            raise Problem("无权访问该站点")

    @app.before_request
    def check():
        if urlsplit(request.host_url).hostname not in allowed:
            return jsonify(error="访问地址不允许"), 403
        if not request.path.startswith("/api/"):
            return
        if request.headers.get("X-Pulse") != "1" or request.headers.get("Sec-Fetch-Site") == "cross-site":
            return jsonify(error="仅允许本站请求"), 403
        if request.method != "GET":
            site = request.headers.get("Origin", "")
            if not request.is_json or urlsplit(site).netloc.lower() != request.host.lower():
                return jsonify(error="来源验证失败"), 403
        if request.path in ("/api/auth/status", "/api/auth/login", "/api/auth/setup", "/api/auth/register", "/api/unlock"):
            return
        if not account_required() and request.endpoint == "state":
            return jsonify(sites=[],site=None,user=None,accountMode=False,setupRequired=True,
                           setupPasswordRequired=bool(password),lockable=False)
        if not current_user():
            session.clear()
            return jsonify(error="需要登录", locked=True, account=True), 401
        sid = request.view_args.get("sid") if request.view_args else None
        if sid is not None:
            require_site(sid)

    @app.after_request
    def secure(resp):
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Content-Security-Policy"] = ("default-src 'self'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'self'; object-src 'none'; style-src 'self' 'unsafe-inline'")
        return resp

    @app.errorhandler(Problem)
    def api_error(exc):
        return jsonify(error=str(exc)), 400

    @app.errorhandler(Exception)
    def unexpected(exc):
        from werkzeug.exceptions import HTTPException
        if isinstance(exc, HTTPException) and exc.code == 403:
            return jsonify(error="仅管理员可以执行此操作"), 403
        if isinstance(exc, HTTPException):
            return jsonify(error="请求格式或地址错误"), exc.code
        return jsonify(error="响应不兼容或操作异常，请检查站点"), 500

    @app.get("/")
    def index():
        return send_from_directory(app.static_folder, "index.html")

    @app.post("/api/unlock")
    def unlock():
        if not account_required():
            raise Problem("请先创建管理员")
        return account_login()

    @app.get("/api/auth/status")
    def auth_status():
        user = current_user()
        setup = not account_required()
        return jsonify(accounts=not setup, setup=setup, setupPasswordRequired=setup and bool(password),
                       authenticated=bool(user), user=user)

    def throttle_login():
        attempts[:] = [v for v in attempts if time.time()-v < 60]
        if len(attempts) >= 8:
            raise Problem("尝试过多，请稍后重试")

    def sign_in(uid, version):
        session.clear()
        session.update(uid=uid, version=version)
        session.permanent = True
        return jsonify(ok=True, user=store.user(uid, version))

    @app.post("/api/auth/setup")
    def auth_setup():
        if account_required():
            raise Problem("已完成初始化，请直接登录")
        data = request.json or {}
        if password:
            throttle_login()
            if not secrets.compare_digest(password.encode(), str(data.get("setup_password", "")).encode()):
                attempts.append(time.time())
                raise Problem("初始化口令错误")
        username = valid_username(data.get("username"))
        secret = password_hash(valid_password(data.get("password")))
        uid = store.create_admin(username, secret)
        return sign_in(uid, 1)

    def account_login():
        throttle_login()
        data = request.json or {}
        username = valid_username(data.get("username"))
        user = store.user_by_name(username)
        if not user or not user["enabled"] or not password_check(data.get("password", ""), user["password_hash"]):
            attempts.append(time.time())
            raise Problem("用户名或密码错误，或账号已禁用")
        store.execute("UPDATE users SET last_login=? WHERE id=?", now(), user["id"])
        return sign_in(user["id"], user["session_version"])

    @app.post("/api/auth/login")
    def auth_login():
        if not account_required():
            raise Problem("尚未初始化用户")
        return account_login()

    @app.post("/api/auth/register")
    def auth_register():
        return jsonify(error="注册已关闭，请联系管理员分配账号"), 403

    @app.post("/api/auth/password")
    def auth_password():
        data = request.json or {}
        uid = session["uid"]
        throttle_login()
        existing = store.rows("SELECT password_hash FROM users WHERE id=?",uid)
        if not existing or not password_check(data.get("current_password",""), existing[0]["password_hash"]):
            attempts.append(time.time())
            raise Problem("原密码错误")
        secret = password_hash(valid_password(data.get("password")))
        version = session["version"]
        with store.db() as db:
            updated = db.execute("""UPDATE users SET password_hash=?,session_version=session_version+1
                                    WHERE id=? AND enabled=1 AND session_version=?""", (secret,uid,version))
            if not updated.rowcount:
                raise Problem("账号状态已变更，请重新登录")
        return sign_in(uid, version+1)

    @app.get("/api/admin/users")
    def admin_users():
        require_admin()
        users = store.rows("""SELECT u.id,u.username,u.created,u.last_login,u.role,u.enabled,
            (SELECT count(*) FROM site_users su WHERE su.user_id=u.id) AS sites
            FROM users u ORDER BY u.id""")
        for user in users:
            user["enabled"] = bool(user["enabled"])
        return jsonify(users=users)

    @app.post("/api/admin/users")
    def admin_create_user():
        require_admin()
        data = request.json or {}
        if not isinstance(data,dict) or set(data)-{"username","password"}:
            raise Problem("只能创建普通用户")
        username = valid_username(data.get("username"))
        secret = password_hash(valid_password(data.get("password")))
        try:
            uid = store.create_user(username,secret)
        except sqlite3.IntegrityError:
            raise Problem("用户名已存在") from None
        return jsonify(ok=True,user=store.user(uid))

    @app.post("/api/admin/users/<int:uid>")
    def admin_update_user(uid):
        require_admin()
        data = request.json or {}
        if not isinstance(data,dict):
            raise Problem("账号操作参数无效")
        secret = password_hash(valid_password(data["password"])) if set(data)=={"password"} else None
        with store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            user = db.execute("SELECT username,role FROM users WHERE id=?", (uid,)).fetchone()
            if not user:
                raise Problem("用户不存在")
            if user["role"] != "user":
                raise Problem("管理员账号受保护，请在个人资料修改密码")
            if secret:
                db.execute("UPDATE users SET password_hash=?,session_version=session_version+1 WHERE id=?", (secret,uid))
            elif set(data)=={"enabled"} and type(data["enabled"]) is bool:
                db.execute("UPDATE users SET enabled=?,session_version=session_version+1 WHERE id=? AND enabled<>?",
                           (data["enabled"],uid,data["enabled"]))
            elif set(data)=={"delete","confirm"} and data["delete"] is True:
                if data["confirm"] != user["username"]:
                    raise Problem("请准确输入要删除的用户名")
                if db.execute("SELECT 1 FROM site_users WHERE user_id=?", (uid,)).fetchone():
                    raise Problem("用户仍有站点，不能删除。可先禁用登录")
                db.execute("DELETE FROM users WHERE id=?", (uid,))
            else:
                raise Problem("账号操作参数无效")
        return jsonify(ok=True,user=store.user(uid))

    @app.post("/api/lock")
    def logout():
        session.clear()
        return jsonify(ok=True)

    @contextmanager
    def exclusive(sid):
        if not locks[sid].acquire(False):
            raise Problem("本站任务正在进行，请稍后重试")
        try:
            yield
        finally:
            locks[sid].release()

    @app.get("/api/state")
    def state():
        user = current_user()
        if not user:
            return jsonify(error="需要登录",locked=True,account=True),401
        rows = store.user_sites(user["id"])
        sid = request.args.get("site", type=int)
        if rows and sid not in {s["id"] for s in rows}:
            sid = rows[0]["id"]
        for row in rows:
            row["busy"] = locks[row["id"]].locked()
        return jsonify(sites=rows, site=store.public(sid) if rows else None, lockable=bool(password),
                       accountMode=True, setupRequired=False, user=user)

    @app.post("/api/connect")
    def connect():
        data = request.json
        sid = int(data.get("sid") or 0)
        if sid:
            require_site(sid)
        with exclusive(sid):
            url = origin(data.get("url", ""))
            name = str(data.get("name", "")).strip()
            if not 1 <= len(name) <= 50:
                raise Problem("请输入站点名称")
            method = data.get("auth")
            old = store.site(sid) if sid else None
            if old and old["url"] != url:
                raise Problem("重连不能更换地址")
            if not old and store.rows("SELECT id FROM sites WHERE url=?", url):
                raise Problem("该站点已存在，请使用重新认证")
            if method == "key":
                key = data.get("key","").strip()
                if not 1 <= len(key) <= 4096 or not key.isascii() or not key.isprintable():
                    raise Problem("请输入有效的管理员 API Key")
                secret = {"admin": key}
            elif method == "login":
                for k in list(pending):
                    if pending.get(k,(0,))[0] < now():
                        pending.pop(k, None)
                if data.get("challenge"):
                    entry = pending.pop(data["challenge"], None)
                    if not entry or entry[1:3] != (url,sid) or entry[0] < now() or entry[4:] != (session["uid"],session["version"]):
                        raise Problem("验证已过期，请重新登录")
                    secret = login(url, "", "", data["otp"], entry[3])
                else:
                    if not data.get("email") or not data.get("password"):
                        raise Problem("请输入管理员邮箱和密码")
                    secret = login(url, data["email"].strip(), data["password"])
                    if "challenge" in secret:
                        token = secrets.token_urlsafe(24)
                        pending[token] = (now()+180, url, sid, secret["challenge"], session["uid"], session["version"])
                        return jsonify(challenge=token)
            else:
                raise Problem("请选择认证方式")
            snap = Client(url, secret, lambda _: None, old["policy"]["model"] if old else "").snapshot()
            if old:
                for k in ("primary","secondary","slot_keys"):
                    if k in old["secret"]:
                        secret[k] = old["secret"][k]
                policy = dict(old["policy"], auto=False, enabled=False, verified=False, temporary=False,
                              epoch=store.rows("SELECT coalesce(max(id),0) n FROM logs WHERE site=?", sid)[0]["n"])
                store.execute("UPDATE sites SET name=?, auth=?, secret=?, snapshot=?,policy=?,error='' WHERE id=?",
                              name, method, store.seal(secret), encode(snap), encode(policy), sid)
                store.execute("DELETE FROM followups WHERE site=?", sid)
                store.execute("DELETE FROM quality_state WHERE site=?", sid)
                store.execute("DELETE FROM passive_state WHERE site=?", sid)
            else:
                # Check the same session again after network I/O. Create the site
                # and owner atomically, even if the user is concurrently removed.
                with store.db() as db:
                    db.execute("BEGIN IMMEDIATE")
                    uid = session["uid"]
                    if not db.execute("SELECT 1 FROM users WHERE id=? AND enabled=1 AND session_version=?",
                                      (uid, session["version"])).fetchone():
                        raise Problem("账号状态已变更，请重新登录")
                    sid = db.execute("INSERT INTO sites(name,url,auth,secret,snapshot,policy) VALUES(?,?,?,?,?,?)",
                                     (name, url, method, store.seal(secret), encode(snap), encode(DEFAULT))).lastrowid
                    db.execute("INSERT INTO site_users(site,user_id,role) VALUES(?,?,?)", (sid,uid,"owner"))
            store.log(sid,"config","站点认证成功 · 自动任务已关闭")
            return jsonify(id=sid)

    @app.get("/api/<int:sid>/models")
    def list_models(sid):
        gid = request.args.get("group", type=int)
        def validated_monitor():
            m = Monitor(store, sid)
            if not gid or not any(g["id"] == gid and g["status"] == "active" and g["platform"] == "openai"
                                  for g in m.s["snapshot"]["groups"]):
                raise Problem("请先选择可用的生产组")
            return m
        # A saved production key is bound to one group. Listing never submits form credentials.
        m = validated_monitor()
        if gid == m.p["main"] and m.keys.get("primary"):
            models = m.client.production_models(m.keys["primary"])
            if models:
                return jsonify(models=models, source="production")
        # Only the admin fallback can rotate the login token. Re-read under the site lock.
        with exclusive(sid):
            models = validated_monitor().client.group_models(gid)
            return jsonify(models=models, source="candidates" if models else "unavailable")

    @app.get("/api/<int:sid>/logs")
    def logs(sid):
        return jsonify(pulse_analytics.logs_page(store, sid, request.args))

    @app.post("/api/<int:sid>/policy")
    def policy(sid):
        with exclusive(sid):
            Monitor(store, sid).configure(request.json)
        return jsonify(ok=True)

    @app.post("/api/<int:sid>/templates")
    def templates(sid):
        data = request.json or {}
        name = str(data.get("name", "")).strip()
        prompt = str(data.get("prompt", "")).strip()
        if not 1 <= len(name) <= 80:
            raise Problem("模板名称长度应为 1 到 80 个字符")
        if not 1 <= len(prompt) <= 5000:
            raise Problem("模板 Prompt 长度应为 1 到 5000 个字符")
        tid = data.get("id")
        if tid is not None and (type(tid) is not int or tid <= 0):
            raise Problem("模板编号无效")
        with exclusive(sid):
            store.site(sid)
            stamp = now()
            if tid is None:
                tid = store.execute("INSERT INTO templates(site,name,prompt,created,updated) VALUES(?,?,?,?,?)",
                                    sid, name, store.seal_text(prompt), stamp, stamp)
            else:
                store.template(sid, tid)
                store.execute("UPDATE templates SET name=?,prompt=?,updated=? WHERE site=? AND id=?",
                              name, store.seal_text(prompt), stamp, sid, tid)
        return jsonify(id=tid)

    @app.post("/api/<int:sid>/templates/delete")
    def delete_template(sid):
        tid = (request.json or {}).get("id")
        if type(tid) is not int or tid <= 0:
            raise Problem("模板编号无效")
        with exclusive(sid):
            store.template(sid, tid)
            store.execute("DELETE FROM templates WHERE site=? AND id=?", sid, tid)
        return jsonify(ok=True)

    @app.post("/api/<int:sid>/pause")
    def pause(sid):
        with exclusive(sid):
            store.site(sid)
            store.execute("""UPDATE sites SET policy=json_set(policy,'$.enabled',json('false'),
                          '$.auto',json('false')) WHERE id=?""", sid)
            store.execute("DELETE FROM followups WHERE site=?", sid)
            store.log(sid, "config", "已暂停定时检测和自动迁移")
        return jsonify(ok=True)

    @app.post("/api/<int:sid>/handoff")
    def handoff(sid):
        with exclusive(sid):
            aid = int(request.json["aid"])
            if request.json.get("confirm") != str(aid):
                raise Problem("账号编号不一致")
            store.site(sid)
            with store.db() as db:
                db.execute("DELETE FROM holds WHERE site=? AND aid=?", (sid,aid))
                db.execute("DELETE FROM followups WHERE site=?", (sid,))
                db.execute("""UPDATE sites SET policy=json_set(policy,'$.enabled',json('false'),
                           '$.auto',json('false')) WHERE id=?""", (sid,))
            store.log(sid, "reset", "已移交人工处理，未修改远端分组", aid)
        return jsonify(ok=True)

    @app.post("/api/<int:sid>/remove")
    def remove(sid):
        with exclusive(sid):
            if store.site(sid)["name"] != request.json.get("confirm"):
                raise Problem("站点名称不一致")
            if store.rows("SELECT aid FROM holds WHERE site=? UNION SELECT aid FROM bindings WHERE site=?",sid,sid):
                raise Problem("存在未清理的临时关联或隔离任务，请先核查处理")
            store.execute("DELETE FROM sites WHERE id=?", sid)
        return jsonify(ok=True)

    def run(sid, mode, target, template_id=None, confirmed_group=None):
        try:
            run_job(store, sid, mode, target, template_id, confirmed_group)
        finally:
            locks[sid].release()

    def start_job(sid, mode, target=None, strategy=None, template_id=None, confirmed_group=None):
        if not locks[sid].acquire(False):
            return False
        try:
            current = store.site(sid)
            p = current["policy"]
            if mode in SCHEDULED and not schedule_allowed(store, sid, mode, p, now()):
                locks[sid].release()
                return False
            if template_id is not None:
                if type(template_id) is not int or template_id <= 0 or target is None or mode != "sample":
                    raise Problem("自定义检测模板只能用于指定账号的质量检测")
                store.template(sid, template_id)
            if mode in ("sample","fingerprint") and (
                    (strategy is not None and strategy != p["mode"]) or
                    (strategy is None and p["mode"] == "precise" and target is None)):
                raise Problem("检测策略已变更，请刷新页面后重新确认")
            if p["mode"] == "precise" and mode in ("sample", "fingerprint") and not p["temporary"]:
                raise Problem("请先在检测策略中重新确认临时分组授权")
            if mode == "fingerprint" and p["mode"] == "precise" and target is None:
                raise Problem("请选择指纹检测的目标账号")
            if target is not None and p["mode"] == "random":
                if mode != "sample":
                    raise Problem("指定账号指纹检测需要已授权的精准检测组")
                precise.manual_account(current, target, confirmed_group)
            threading.Thread(target=run, args=(sid,mode,target,template_id,confirmed_group), daemon=True).start()
            return True
        except Exception:
            locks[sid].release()
            raise

    @app.post("/api/<int:sid>/run")
    def task(sid):
        mode = request.json.get("mode")
        target = request.json.get("aid")
        template_id = request.json.get("template_id")
        confirmed_group = request.json.get("confirmed_group")
        strategy = request.json.get("strategy")
        if confirmed_group is not None and (mode != "sample" or target is None or strategy != "random"):
            raise Problem("本次临时加组授权仅限单账号检测")
        if "aid" in request.json and (type(target) is not int or not 0 < target < 2**53
                                     or mode not in ("sample","fingerprint")):
            raise Problem("目标账号参数无效")
        if mode not in ("sample", "sync", "review", "fingerprint", "cleanup"):
            raise Problem("任务类型无效")
        if not start_job(sid, mode, target, strategy, template_id, confirmed_group):
            raise Problem("站点已有任务在执行")
        return jsonify(started=True)

    @app.post("/api/<int:sid>/cancel")
    def cancel(sid):
        store.execute("UPDATE rounds SET cancel=1 WHERE site=? AND state='running'", sid)
        return jsonify(ok=True)

    def scheduler():
        next_prune = 0
        if enter():
            try:
                for row in store.rows("SELECT DISTINCT site FROM bindings"):
                    start_job(row["site"], "startup")
            finally:
                leave()
        while True:
            time.sleep(10)
            if not enter():
                continue
            try:
                stamp = now()
                for row in due_jobs(store, stamp):
                    start_job(row["id"], scheduled_mode(row, stamp))
                if stamp >= next_prune:
                    store.execute("DELETE FROM spend WHERE ts<=?", stamp-86400)
                    store.execute("DELETE FROM logs WHERE ts<?", stamp-90*86400)
                    store.execute("DELETE FROM passive_usage WHERE ts<=?", stamp-86400)
                    store.execute("DELETE FROM passive_signals WHERE ts<=?", stamp-86400)
                    store.execute("DELETE FROM followups WHERE created<=?", stamp-1800)
                    next_prune = stamp+600
            except (sqlite3.Error, Problem):
                time.sleep(20)
            finally:
                leave()

    app.scheduler = scheduler
    from updater import install_routes
    install_routes(app, store, folder, current_user, locks)
    return app


if __name__ == "__main__":
    host = os.environ.get("PULSE_BIND","127.0.0.1")
    if host not in ("127.0.0.1","::1") and not os.getenv("PULSE_PASSWORD"):
        raise SystemExit("PULSE_PASSWORD required for network binding")
    directory = Path(os.environ.get("PULSE_DATA", Path(__file__).resolve().parent/"data"))
    directory.mkdir(exist_ok=True, parents=True, mode=0o700)
    guard = (directory/"instance.lock").open("a+b")
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
    app = create_app(directory)
    threading.Thread(target=app.scheduler, daemon=True).start()
    serve(app, host=host, port=int(os.getenv("PULSE_PORT","18967")), threads=8, max_request_body_size=32768)
