"""Small v0.2.30 adapter. Never log response bodies, authorization headers or prompts."""
import errno
import ipaddress
import json
import logging
import math
import re
import socket
import ssl
import threading
import time
from datetime import datetime
from urllib.parse import urlsplit, urlencode

import urllib3
from quality import challenge, grade


class Problem(Exception):
    pass


class AccountUnavailable(Problem):
    """No request or group write was made at this readiness check."""


class ProbeUnavailable(Problem):
    """Transport or output failure limited to the model endpoint."""


class ReadUnavailable(Problem):
    """Transient transport failure of a read-only management GET after retrying."""


class BeforeWriteReadUnavailable(ReadUnavailable):
    """The group precondition read failed before any write was attempted."""


class ProbeTransportUnavailable(ProbeUnavailable):
    """Transient model transport failure. The paid request must never be replayed."""


class RemoteError(Problem):
    def __init__(self, code, *, management=False, admin_read=False):
        self.code, self.management, self.admin_read = code, management, admin_read
        super().__init__({
            401: "认证失效，请重新连接或检查密钥",
            403: "权限不足，或站点需要人工验证",
            404: "接口或账号不存在，请检查站点版本",
            429: "上游限流，已跳过本次判定",
        }.get(code, f"站点请求失败（HTTP {code}）"))


def origin(raw):
    try:
        u = urlsplit(raw.strip())
        if (u.scheme != "https" or not u.hostname or u.username is not None or
                u.password is not None or u.query or u.fragment or u.path not in ("", "/")):
            raise ValueError
        host = u.hostname.encode("idna").decode().lower()
        if not re.fullmatch(r"[a-z0-9.-]+", host) or u.port == 0:
            raise ValueError
        return "https://" + host + (f":{u.port}" if u.port and u.port != 443 else "")
    except (ValueError, UnicodeError):
        raise Problem("请输入 HTTPS 站点根地址，不含路径、账号或参数") from None


_RETRY_DELAYS = (0.25, 0.5, 1.0)
_READ_BUDGET = 30
_logger = logging.getLogger(__name__)


def _failure(exc):
    """Only return fixed labels. Transport exceptions may contain URLs, headers or bodies."""
    err = urllib3.exceptions
    if isinstance(exc, (ssl.SSLError, err.SSLError)):
        return "TLS 证书验证或握手失败", False
    if isinstance(exc, socket.gaierror):
        return "DNS 暂时无法解析" if exc.errno == socket.EAI_AGAIN else "DNS 解析失败", exc.errno == socket.EAI_AGAIN
    if isinstance(exc, err.NameResolutionError):
        return "DNS 解析失败", True
    if isinstance(exc, err.NewConnectionError):
        return "连接失败", True
    if isinstance(exc, err.ConnectTimeoutError):
        return "连接超时", True
    if isinstance(exc, err.ReadTimeoutError):
        return "读取响应超时", True
    if isinstance(exc, TimeoutError):
        return "请求超时", True
    if isinstance(exc, (ConnectionError, err.ProtocolError, err.IncompleteRead)):
        return "连接中断或响应不完整", True
    if isinstance(exc, OSError):
        return "网络连接异常", exc.errno in {errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN}
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError, RecursionError)):
        return "响应不是有效的 JSON", False
    return "网络协议或响应格式异常", False


def request(base, path, headers=None, data=None, method=None):
    host = urlsplit(origin(base))
    method = method or ("GET" if data is None else "POST")
    admin_read = method == "GET" and data is None and path.startswith("/api/v1/admin/")
    model = path == "/v1/responses"
    if admin_read:
        label = "管理接口读取"
    elif model:
        label = "模型请求"
    elif path.startswith("/api/v1/auth/"):
        label = "认证请求"
    elif method != "GET":
        label = "管理接口写入"
    else:
        label = "站点读取"
    deadline = time.monotonic() + (_READ_BUDGET if admin_read else 65)
    attempt = 0
    while True:
        try:
            return _request_once(host, path, headers, data, method, admin_read, deadline)
        except (urllib3.exceptions.HTTPError, OSError, ValueError, OverflowError, RecursionError) as exc:
            reason, temporary = _failure(exc)
        if (admin_read and temporary and attempt < len(_RETRY_DELAYS)
                and time.monotonic() + _RETRY_DELAYS[attempt] < deadline):
            _logger.warning("%s%s，准备第 %d 次重试", label, reason, attempt + 1)
            time.sleep(_RETRY_DELAYS[attempt])
            attempt += 1
            continue
        message = label + reason + (f"（已重试 {attempt} 次）" if attempt else "")
        _logger.warning("%s", message)
        if admin_read and temporary:
            raise ReadUnavailable(message)
        if model and temporary:
            raise ProbeTransportUnavailable(message)
        if model:
            raise ProbeUnavailable(message)
        raise Problem(message)


def _request_once(host, path, headers, data, method, admin_read, deadline):
    # Re-check DNS on every attempt and pin the validated address for this connection.
    port = host.port or 443
    addresses = [a[4][0] for a in socket.getaddrinfo(host.hostname, port, type=socket.SOCK_STREAM)]
    if not addresses or not all(ipaddress.ip_address(ip).is_global and
                                not ipaddress.ip_address(ip).is_multicast for ip in addresses):
        raise Problem("仅允许公网 HTTPS 站点")
    ip = next((s for s in addresses if ":" not in s), addresses[0])
    with urllib3.HTTPSConnectionPool(ip, port, server_hostname=host.hostname,
            assert_hostname=host.hostname, ssl_context=ssl.create_default_context()) as pool:
        h = {"Host": host.netloc, "Content-Type": "application/json",
             "Accept": "application/json", "Accept-Encoding": "identity", **(headers or {})}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        with pool.urlopen(method, path,
                headers=h, body=None if data is None else json.dumps(data).encode(),
                retries=False, redirect=False, preload_content=False,
                timeout=urllib3.Timeout(total=remaining, connect=6, read=55 if path == "/v1/responses" else 17)) as resp:
            if not 200 <= resp.status < 300:
                raise RemoteError(resp.status, management=path.startswith("/api/v1/"), admin_read=admin_read)
            buf = bytearray()
            for chunk in resp.stream(32768, decode_content=False):
                buf.extend(chunk)
                if len(buf) > 6_000_000:
                    raise Problem("响应过大")
                if time.monotonic() > deadline:
                    raise TimeoutError
            obj = json.loads(buf)
            if not isinstance(obj, dict):
                raise Problem("站点响应格式不匹配")
            if path.startswith("/api/v1/"):
                if obj.get("code") != 0 or "data" not in obj:
                    raise Problem("管理接口返回异常，请检查权限或二次验证要求")
                return obj["data"]
            return obj, resp.headers.get("X-Client-Request-ID", "")


def tokens(response):
    if not isinstance(response, dict) or not response.get("access_token"):
        raise Problem("缺少有效会话，请重新登录")
    return {"access": response["access_token"], "refresh": response.get("refresh_token", ""),
            "expires": time.time() + (response.get("expires_in") or 3600)}


def login(url, email, password, otp="", temp=""):
    if temp:
        result = request(url, "/api/v1/auth/login/2fa", data={"temp_token": temp, "totp_code": otp})
    else:
        result = request(url, "/api/v1/auth/login", data={"email": email, "password": password})
    if result.get("requires_2fa"):
        return {"challenge": result["temp_token"]}
    return tokens(result)


def _number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) and not isinstance(value, bool) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _timestamp(value):
    numeric = _number(value)
    if numeric is not None:
        return numeric / 1000 if numeric >= 10**12 else numeric
    try:
        return datetime.fromisoformat(value).timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def availability(row, model=""):
    """Return only the local reason and reset time. Never save raw account extra."""
    if row.get("status") != "active" or row.get("schedulable") is not True or row.get("parent_account_id"):
        return "不可调度", None
    now = time.time()
    if row.get("expires_at") and (_timestamp(row["expires_at"]) or 0) <= now:
        return "账号已过期或时间无效", None
    extra = row.get("extra")
    extra = extra if isinstance(extra, dict) else {}
    limits = extra.get("model_rate_limits")
    scoped = limits.get(model) if model and isinstance(limits, dict) else None
    windows = []
    for reason, value in (
            ("账号限流", row.get("rate_limit_reset_at")),
            ("上游过载", row.get("overload_until")),
            ("暂不可调度", row.get("temp_unschedulable_until")),
            ("模型限流", scoped.get("rate_limit_reset_at") if isinstance(scoped, dict) else None)):
        if not value:
            continue
        end = _timestamp(value)
        if end is None:
            return reason + "时间无效", None
        if end > now:
            windows.append((reason, end))

    # The v0.2.30 list DTO already zeroes expired daily/weekly usage.
    for prefix, label in (("quota", "总"), ("quota_daily", "日"), ("quota_weekly", "周")):
        limit = _number(row.get(prefix + "_limit"))
        used = _number(row.get(prefix + "_used"))
        if limit and limit > 0 and used is not None and used >= limit:
            end = _timestamp(row.get(prefix + "_reset_at"))
            if end is None or end > now:
                windows.append((label + "额度已用尽", end))

    for window, label, duration in (("5h", "5 小时", 18000), ("7d", "7 天", 604800)):
        prefix = "codex_" + window
        if (_number(extra.get(prefix + "_used_percent")) or 0) < 100:
            continue
        end = _timestamp(extra.get(prefix + "_reset_at"))
        observed = _timestamp(extra.get("codex_usage_updated_at"))
        if end is None and observed is not None:
            # Anchor relative resets to the observation, never to each new poll.
            seconds = _number(extra.get(prefix + "_reset_after_seconds"))
            end = observed + (seconds if seconds is not None and seconds > 0 else duration)
        if end is None or end > now:
            windows.append((label + "额度已用尽", end))
    if not windows:
        return "", None
    reason, end = max(windows, key=lambda item: item[1] or math.inf)
    return reason, math.ceil(end) if end else None


def eligible(row, model=""):
    return not availability(row, model)[0]


def parse_account(row, model=""):
    if (not isinstance(row, dict) or type(row.get("id")) is not int or not 0 < row["id"] < 2**53 or
            not isinstance(row.get("group_ids", []), list) or
            any(type(g) is not int or not 0 < g < 2**53 for g in row.get("group_ids", []))):
        raise Problem("账号字段不完整，无法安全判断分组")
    groups = row.get("group_ids", [])
    if len(set(groups)) != len(groups):
        raise Problem("账号分组列表重复，无法安全判断分组")
    priority = row.get("priority", 1)
    if type(priority) is not int or not 1 <= priority <= 1000000:
        raise Problem("账号优先级字段无效，无法安全判断调度")
    reason, until = availability(row, model)
    return {"id": row["id"], "name": str(row.get("name") or row["id"])[:100],
            "groups": groups,
            "platform": row.get("platform"), "type": row.get("type"),
            "priority": priority,
            "ready": not reason, "reason": reason, "until": until}


def check_group_order(account, original):
    # A full-admin group_ids update recreates bindings at priorities 1..n.
    if [gid for gid in account["groups"] if gid in original] != original:
        raise Problem("原有分组顺序已变化，未覆盖")
    priorities = account.get("priorities")
    if priorities and any(priorities.get(gid) != i for i, gid in enumerate(original, 1)):
        raise Problem("原分组含自定义优先级，临时加组无法保证保留，已停止写入")


def items(page):
    if not isinstance(page, dict) or not isinstance(page.get("items"), list):
        raise Problem("站点分页格式不兼容")
    return page["items"]


def model_ids(rows):
    """Return displayable IDs only, never pass remote metadata through to the UI."""
    if not isinstance(rows, list):
        return []
    result = set()
    for row in rows:
        value = row.get("id") if isinstance(row, dict) else row
        if isinstance(value, str) and value.isprintable() and 0 < len(value.strip()) <= 120:
            result.add(value.strip())
    return sorted(result, key=lambda v: (v.casefold(), v))[:1000]


class Client:
    def __init__(self, url, secret, persist, model=""):
        self.url, self.secret, self.persist = url, secret, persist
        self.model = model
        self.reasoning_effort = ""
        self.auth_lock = threading.Lock()

    def refresh(self):
        if not self.secret.get("refresh"):
            raise Problem("会话已失效，需要重新认证")
        new = request(self.url, "/api/v1/auth/refresh",
                      data={"refresh_token": self.secret["refresh"]})
        self.secret.update(tokens(new))
        self.persist(self.secret)

    def admin(self, path, body=None):
        # A refresh rotates the token. Concurrent probes must not reuse the old token.
        with self.auth_lock:
            return self._admin(path, body)

    def _admin(self, path, body):
        if self.secret.get("admin"):
            hdr = {"x-api-key": self.secret["admin"]}
        else:
            if self.secret.get("refresh") and self.secret["expires"] < time.time() + 60:
                self.refresh()
            hdr = {"Authorization": "Bearer " + self.secret["access"]}
        try:
            return request(self.url, "/api/v1/admin/" + path, hdr, body, "PUT" if body is not None else "GET")
        except RemoteError as exc:
            if exc.code != 401 or body is not None or not self.secret.get("refresh"):
                raise
            self.refresh()
            return request(self.url, "/api/v1/admin/" + path,
                           {"Authorization": "Bearer " + self.secret["access"]})

    def accounts(self, group=None):
        rows = []
        query = f"&group={int(group)}" if group else ""
        for page in range(1, 101):
            data = self.admin(f"accounts?page_size=50&page={page}&lite=true{query}")
            rows.extend(parse_account(r, self.model) for r in items(data))
            if page >= int(data["pages"]):
                if len(rows) != len(set(a["id"] for a in rows)):
                    raise Problem("账号分页发生变化，请重新同步")
                if group and any(group not in a["groups"] for a in rows):
                    raise Problem("分组筛选未生效，不能验证独占")
                return rows
        raise Problem("单站点超过 5000 个账号")

    def production_models(self, primary):
        try:
            data, _ = request(self.url, "/v1/models", {"Authorization": "Bearer " + primary})
            return model_ids(data.get("data"))
        except Problem:
            return []

    def group_models(self, group):
        try:
            data = self.admin(f"groups/{int(group)}/model-allowlist-candidates?platform=openai")
            return model_ids(data.get("models") if isinstance(data, dict) else data)
        except Problem:
            return []

    def snapshot(self):
        groups = self.admin("groups/all")
        if isinstance(groups, dict):
            groups = items(groups)
        if not isinstance(groups, list):
            raise Problem("分组格式不兼容")
        linked = set()
        for g in groups:
            for field in ("fallback_group_id", "fallback_group_id_on_invalid_request"):
                if g.get(field):
                    linked.update((int(g["id"]), int(g[field])))
        groups = [{"id": int(g["id"]), "name": str(g["name"])[:100], "fallback": int(g["id"]) in linked,
                   "platform": g.get("platform"), "status": g.get("status")} for g in groups]
        accounts = self.accounts()
        try:
            items(self.admin("usage?page_size=1"))
            readable = True
        except RemoteError as e:
            if e.code != 403:
                raise
            readable = False
        return {"groups": groups, "accounts": accounts, "usage": readable, "synced": int(time.time())}

    def account(self, aid):
        detail = self.admin(f"accounts/{int(aid)}")
        row = parse_account(detail, self.model)
        if row["id"] != aid:
            raise Problem("账号详情与请求 ID 不符")
        links = detail.get("account_groups")
        if links:
            row["priorities"] = {link["group_id"]: link.get("priority") for link in links}
        return row

    def replace_groups(self, aid, before_ids, after_ids, *, cleanup=False, returning=False):
        try:
            before = self.account(aid)
        except ReadUnavailable as exc:
            raise BeforeWriteReadUnavailable(str(exc)) from exc
        if sorted(before["groups"]) != sorted(before_ids):
            raise Problem("分组或账号状态已发生变化，停止迁移")
        if returning and (len(before_ids) != 1 or len(after_ids) != 1 or cleanup):
            raise Problem("复检回退仅支持单组账号")
        if not cleanup and not returning and not before["ready"]:
            raise AccountUnavailable(before["reason"])
        if not after_ids or len(set(after_ids)) != len(after_ids):
            raise Problem("无效的目标分组")
        if cleanup or set(before_ids) < set(after_ids):
            check_group_order(before, after_ids if cleanup else before_ids)
        self.admin(f"accounts/{int(aid)}", {"group_ids": after_ids})
        try:
            after = self.account(aid)
        except ReadUnavailable as exc:
            raise Problem(f"分组写入未确认，请人工核查（{exc}）") from exc
        if sorted(after["groups"]) != sorted(after_ids):
            raise Problem("分组写入未确认，请人工核查")

    def change_group(self, aid, source, target, *, returning=False):
        self.replace_groups(aid, [source], [target], returning=returning)

    def detect(self, key, model, group, expected=None, custom_prompt="", *, question=None):
        prompt, rubric = (custom_prompt.strip(), None) if custom_prompt.strip() else (question or challenge())
        result = self.ask(key, model, group, expected, prompt)
        answer = result.pop("text")
        if result.get("meta", {}).get("unscored"):
            score, evidence = None, result["meta"]["unscored"]
        elif rubric is None:
            score, evidence = None, "自定义模板，仅记录回答"
        else:
            score, evidence = grade(answer, rubric)
        return dict(result, group=group, score=score, detail=evidence, prompt=prompt, answer=answer)

    def ask(self, key, model, group, expected, prompt):
        from passive import describe
        payload = {"model": model, "input": [{"role":"user","content":prompt}],
                   "stream": False, "store": False, "max_output_tokens": 2400}
        if self.reasoning_effort:
            payload["reasoning"] = {"effort": self.reasoning_effort}
        start = time.monotonic()
        obj, cid = request(self.url, "/v1/responses",
                           {"Authorization": "Bearer " + key, "User-Agent": "Pulse-Quality/2"}, payload)
        elapsed = round((time.monotonic() - start) * 1000)
        if obj.get("status") not in ("completed","incomplete") or not re.fullmatch(r"[a-zA-Z0-9_.:-]{6,128}", cid):
            raise Problem("响应未完成或缺少 X-Client-Request-ID，跳过判定")
        text = "".join(c["text"] for part in obj.get("output") or []
                       if isinstance(part,dict) and part.get("type") == "message"
                       for c in part.get("content") or [] if isinstance(c,dict)
                       and c.get("type") == "output_text" and isinstance(c.get("text"),str))
        rid = "client:" + cid
        for delay in (0.3, 1, 2, 4):
            time.sleep(delay)
            page = self.admin("usage?" + urlencode({"request_id": rid, "page_size": 5}))
            matches = [x for x in items(page) if x.get("request_id") == rid]
            if matches:
                break
        if len(matches) != 1 or page.get("total", 1) != 1:
            raise Problem("用量记录缺失或不唯一，不计入分数")
        row = matches[0]
        aid = row.get("account_id")
        if type(aid) is not int or row.get("group_id") != group or (expected and aid != expected):
            raise Problem("实际账号或分组与预期不符，未采信结果")
        if row.get("model") != model:
            raise Problem("用量模型与测试模型不一致，需核对模型映射")
        meta = describe(row)
        meta["reasoning_effort"] = meta.get("reasoning_effort") or self.reasoning_effort or None
        if obj["status"] == "incomplete":
            meta["unscored"] = "模型输出中断，本次不评分"
        elif not text.strip():
            meta["unscored"] = "没有可评估的文本输出，本次不评分"
        return {"aid": aid, "text": text, "ms": elapsed, "rid": rid, "meta": meta,
                "reported": str(row.get("upstream_response_model") or obj.get("model", ""))[:96]}
