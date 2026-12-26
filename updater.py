"""Pulse administration API and signed release reader. No shell commands or host privileges."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from flask import jsonify, request

VERSION = (Path(__file__).resolve().parent / "VERSION").read_text("ascii").strip()
RUNTIME = SCHEMA = 1
MAX_ZIP = 16 * 1024 * 1024
MAX_FILES = 250
REQUIRED = {"app.py", "monitor.py", "precise.py", "passive.py", "insights.py",
            "pulse_analytics.py", "subapi.py", "quality.py", "fingerprint.py",
            "updater.py", "requirements.txt", "VERSION", "static/index.html"}
ZIP_FILES = {"pulse.zip", "pulse.json", "pulse.sig"}
RESTART = 77


class UpdateError(Exception):
    """Only safe messages from this class may be shown to the administrator."""


def tag(value):
    if not isinstance(value, str) or not re.fullmatch(r"v(?:0|[1-9]\d{0,8})(?:\.(?:0|[1-9]\d{0,8})){2}", value, re.ASCII):
        raise UpdateError("版本必须是 v1.2.3 格式的正式版本")
    return value


def rank(version):
    return tuple(int(v) for v in tag(version)[1:].split("."))


def repo():
    value = os.getenv("PULSE_UPDATE_REPO", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][\w.-]{0,99}/[A-Za-z0-9_][\w.-]{0,99}", value, re.ASCII):
        raise UpdateError("请在部署环境设置 PULSE_UPDATE_REPO（仓库所有者/仓库名）")
    return value


def public_key():
    try:
        raw = base64.b64decode(os.getenv("PULSE_UPDATE_PUBLIC_KEY", "").strip(), validate=True)
        return Ed25519PublicKey.from_public_bytes(raw)
    except (ValueError, TypeError):
        raise UpdateError("请在部署环境配置 PULSE_UPDATE_PUBLIC_KEY 发布公钥") from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _download(path, limit, asset=False):
    """All API paths are generated locally. Never forward the token to an asset CDN."""
    opener = urllib.request.build_opener(_NoRedirect())
    url = "https://api.github.com/repos/" + repo() + "/" + path
    headers = {"User-Agent": "Pulse-Updater/1", "Accept": "application/octet-stream" if asset else "application/vnd.github+json"}
    token = os.getenv("PULSE_UPDATE_TOKEN", "").strip()
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        for _ in range(3):
            try:
                response = opener.open(urllib.request.Request(url, headers=headers), timeout=20)
            except urllib.error.HTTPError as exc:
                with exc:
                    if not asset or exc.code not in (301, 302, 303, 307, 308):
                        raise UpdateError(f"读取发布仓库失败（HTTP {exc.code}），请核对仓库、权限和版本") from None
                    url = exc.headers.get("Location", "")
                    target = urllib.parse.urlsplit(url)
                    if (target.scheme != "https" or target.port not in (None, 443)
                            or target.username is not None or target.password is not None
                            or target.hostname not in {"release-assets.githubusercontent.com",
                                                       "objects.githubusercontent.com", "github-releases.githubusercontent.com"}):
                        raise UpdateError("发布资源重定向地址不受信任")
                    headers.pop("Authorization", None)
                    continue
            with response:
                data = response.read(limit + 1)
                if not 0 < len(data) <= limit:
                    raise UpdateError("发布文件大小不符合要求")
                return data
    except (OSError, ValueError, urllib.error.URLError):
        raise UpdateError("无法读取发布仓库，检查连接和仓库配置") from None
    raise UpdateError("发布文件的重定向次数过多")


def _catalog():
    try:
        rows = json.loads(_download("releases?per_page=100", 4 * 1024 * 1024))
        if not isinstance(rows, list):
            raise ValueError
        entries = {}
        for item in rows:
            if not isinstance(item, dict) or item.get("draft") or item.get("prerelease"):
                continue
            try:
                version = tag(item.get("tag_name"))
            except UpdateError:
                continue
            assets = {a["name"]: a["id"] for a in item.get("assets", [])
                      if a.get("state") == "uploaded" and a.get("name") in ZIP_FILES
                      and type(a.get("id")) is int and a["id"] > 0}
            if set(assets) == ZIP_FILES:
                entries[version] = dict(tag=version, name=str(item.get("name") or version)[:120],
                                        published=str(item.get("published_at") or "")[:32], assets=assets)
        return entries
    except (ValueError, KeyError, TypeError, AttributeError):
        raise UpdateError("发布版本列表格式错误") from None


def releases():
    catalog = _catalog()
    return [{k: v for k, v in catalog[key].items() if k != "assets"}
            for key in sorted(catalog, key=rank, reverse=True) if rank(key) > rank(VERSION)]


def _verify(version, manifest, signature):
    try:
        public_key().verify(base64.b64decode(signature.strip(), validate=True), manifest)
        meta = json.loads(manifest)
        if not isinstance(meta, dict) or meta["version"] != tag(version) or meta["repo"] != repo():
            raise UpdateError("签名清单中的仓库或版本不匹配")
        if (type(meta["runtime"]) is not int or meta["runtime"] != RUNTIME
                or type(meta["schema"]) is not int or meta["schema"] != SCHEMA):
            raise UpdateError("该版本的运行环境或数据库不兼容，需手动升级")
        if not re.fullmatch("[0-9a-f]{64}", meta["sha256"]):
            raise ValueError
        return meta["sha256"]
    except (InvalidSignature, ValueError, KeyError, TypeError):
        raise UpdateError("发布清单格式或签名错误，已拒绝更新") from None


def _safe_path(rel):
    if rel in REQUIRED:
        return True
    # Only scripts shipped by the release workflow and static assets are allowed.
    return (bool(re.fullmatch(r"static/[A-Za-z0-9_-][A-Za-z0-9_.-]{0,120}\.(?:css|js|svg|html|png|woff2)", rel))
            and not re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", rel.split("/")[-1].split(".")[0], re.I))


def _contents(payload, version, requirements):
    if len(payload) > MAX_ZIP:
        raise UpdateError("更新包过大")
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_FILES or sum(entry.file_size for entry in entries) > 32 * 1024 * 1024:
                raise UpdateError("解压后文件过多或过大")
            files, seen = {}, set()
            for entry in entries:
                name = entry.filename
                if entry.is_dir() and name == "static/":
                    continue
                if (not _safe_path(name) or name.casefold() in seen or entry.flag_bits & 1
                        or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)
                        or entry.file_size > 8 * 1024 * 1024):
                    raise UpdateError("更新包包含无效路径、重复文件或不允许的文件")
                seen.add(name.casefold())
                files[name] = archive.read(entry)
            if not REQUIRED.issubset(files):
                raise UpdateError("更新包缺少核心文件")
            if files["VERSION"].decode("ascii").strip() != version:
                raise UpdateError("更新包版本标记不符")
            if files["requirements.txt"].replace(b"\r\n", b"\n") != requirements.replace(b"\r\n", b"\n"):
                raise UpdateError("依赖有变化，需要重建运行环境")
            for name, body in files.items():
                if name.endswith(".py"):
                    compile(body, name, "exec")
            return files
    except (SyntaxError, ValueError, RuntimeError, OSError, TypeError, zipfile.BadZipFile, EOFError):
        raise UpdateError("更新包损坏或代码语法错误") from None


def atomic_json(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(json.dumps(data, ensure_ascii=True, separators=(",", ":")).encode("ascii"))
            f.flush()
            os.fsync(f.fileno())
        except Exception:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path):
    try:
        row = json.loads(path.read_text("utf8"))
        if not isinstance(row, dict):
            raise ValueError
        return row
    except (ValueError, OSError):
        raise UpdateError("本机版本信息损坏，需检查部署目录") from None


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _verify_install(path, version):
    if path.is_symlink() or not path.is_dir():
        raise UpdateError("本机版本目录不可用")
    try:
        manifest = (path / ".manifest").read_bytes()
        signature = (path / ".signature").read_bytes()
        digest = _verify(version, manifest, signature)
        payload = (path / ".archive").read_bytes()
        if _sha(payload) != digest:
            raise UpdateError("本机发布包校验失败")
        files = _contents(payload, version, Path(__file__).with_name("requirements.txt").read_bytes())
        expected = set(files) | {".manifest", ".signature", ".archive"}
        for child in path.rglob("*"):
            if child.is_symlink() or (not child.is_dir() and child.relative_to(path).as_posix() not in expected):
                raise UpdateError("本机版本包含额外文件")
        for rel, body in files.items():
            if (path / rel).read_bytes() != body:
                raise UpdateError("本机版本的代码校验失败")
        return digest
    except OSError:
        raise UpdateError("读取本机版本失败") from None


def stage(root, version):
    tag(version)
    if rank(version) <= rank(VERSION):
        raise UpdateError("仅可升级到更高版本，旧版本请通过本机回退功能选择")
    item = _catalog().get(version)
    if not item:
        raise UpdateError("版本不在已发布的正式版本列表中")

    def fetch(name, limit):
        return _download(f"releases/assets/{item['assets'][name]}", limit, asset=True)

    manifest, signature = fetch("pulse.json", 16384), fetch("pulse.sig", 256)
    digest = _verify(version, manifest, signature)
    versions = root / "versions"
    versions.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest = versions / version
    if dest.exists():
        if _verify_install(dest, version) != digest:
            raise UpdateError("该版本已存在但签名清单已变化，请发布新版本")
        return
    payload = fetch("pulse.zip", MAX_ZIP)
    if _sha(payload) != digest:
        raise UpdateError("更新包 SHA-256 校验失败")
    files = _contents(payload, version, Path(__file__).with_name("requirements.txt").read_bytes())
    tmp = Path(tempfile.mkdtemp(dir=versions, prefix="staging-"))
    try:
        for name, body in files.items():
            dest_file = tmp / name
            dest_file.parent.mkdir(exist_ok=True, parents=True)
            dest_file.write_bytes(body)
        (tmp / ".manifest").write_bytes(manifest)
        (tmp / ".signature").write_bytes(signature)
        (tmp / ".archive").write_bytes(payload)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)


def deployment(root):
    statefile = root / "active.json"
    if not statefile.exists():
        return {"current": VERSION, "factory": VERSION, "history": []}
    state = read_json(statefile)
    tag(state.get("current"))
    tag(state.get("factory"))
    if not isinstance(state.get("history"), list):
        raise UpdateError("版本历史损坏")
    return state


def checked_version(root, state, target):
    tag(target)
    if target == state["factory"]:
        return
    _verify_install(root / "versions" / target, target)


def backup(data, root):
    """SQLite online backup includes WAL contents. Never persist an external PULSE_KEY."""
    directory = root / "backups"
    directory.mkdir(exist_ok=True, parents=True, mode=0o700)
    path = Path(tempfile.mkdtemp(dir=directory, prefix=time.strftime("%Y%m%d-%H%M%S-")))
    try:
        from contextlib import closing
        with closing(sqlite3.connect((data / "pulse.sqlite").as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(path / "pulse.sqlite")) as dest:
                src.backup(dest)
                if dest.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise UpdateError("数据库备份校验失败")
                if (dest.execute("SELECT 1 FROM bindings UNION SELECT 1 FROM rounds WHERE state='running' "
                                 "UNION SELECT 1 FROM holds WHERE stage!='hold' LIMIT 1").fetchone()):
                    raise UpdateError("存在检测、临时分组或未完成的迁移，需先核查")
        if not os.environ.get("PULSE_KEY"):
            shutil.copyfile(data / "master.key", path / "master.key")
            if (path / "master.key").read_bytes() != (data / "master.key").read_bytes():
                raise UpdateError("主密钥备份校验失败")
        return path
    except Exception:
        shutil.rmtree(path)
        raise


def _restart():
    # Let Waitress flush the successful response before the supervisor takes over.
    timer = threading.Timer(1.5, os._exit, (RESTART,))
    timer.daemon = True
    timer.start()


def install_routes(app, store, folder, current_user, locks):
    data = Path(folder).resolve()
    root = data / "updates"
    guard = threading.Lock()
    probe = os.environ.get("PULSE_PROBE")
    activated = threading.Event()
    if probe:
        original_scheduler = app.scheduler

        def delayed_scheduler():
            while not activated.wait(.2):
                # The supervisor commits active.json before this process may send requests.
                if not (root / "pending.json").exists():
                    activated.set()
            original_scheduler()

        app.scheduler = delayed_scheduler

        @app.before_request
        def trial_only():
            if not activated.is_set() and not (
                    request.method == "GET" and request.path == "/" and request.headers.get("X-Pulse-Probe") == probe):
                return jsonify(error="版本切换中"), 503

        @app.after_request
        def health_header(response):
            if not activated.is_set() and request.path == "/" and request.headers.get("X-Pulse-Probe") == probe:
                response.headers["X-Pulse-Probe"] = probe
            return response

    def admin():
        user = current_user()
        return bool(user and user.get("role") == "admin" and user.get("enabled", True) and not user.get("disabled"))

    def status(refresh=False):
        state = deployment(root)
        result = dict(current=VERSION, history=state["history"], releases=[], enabled=False, reason="",
                      updated_at=state.get("updated_at", ""), failed=None)
        if (root / "failed.json").exists():
            failed = read_json(root / "failed.json")
            result["failed"] = {"version": tag(failed["version"]), "time": failed["time"]}
        if os.environ.get("PULSE_MANAGED") != "1":
            result["reason"] = "请使用 launch.py 启动服务后启用在线更新"
            return result
        try:
            result["repo"] = repo()
            public_key()
            result["enabled"] = True
            if refresh:
                result["releases"] = releases()
        except UpdateError as exc:
            result["reason"] = str(exc)
        return result

    @app.get("/api/system/version")
    @app.get("/api/system/releases")
    def system_versions():
        if not admin():
            return jsonify(error="仅管理员可查看系统版本"), 403
        try:
            return jsonify(status(request.path.endswith("/releases")))
        except UpdateError as exc:
            return jsonify(error=str(exc)), 400

    @app.post("/api/system/update")
    @app.post("/api/system/rollback")
    def system_switch():
        if not admin():
            return jsonify(error="仅管理员可管理系统版本"), 403
        if not guard.acquire(False):
            return jsonify(error="已有更新任务正在执行"), 409
        maintenance = committed = False
        try:
            version = tag(request.json.get("version") if isinstance(request.json, dict) else None)
            info = status()
            if not info["enabled"]:
                raise UpdateError(info["reason"])
            state = deployment(root)
            if (root / "pending.json").exists() or state["current"] != VERSION:
                raise UpdateError("版本切换尚未完成")
            if request.path.endswith("/rollback"):
                if version == VERSION or not any(r["revision"] == version for r in state["history"]):
                    raise UpdateError("该版本不在可用回退列表")
                checked_version(root, state, version)
            else:
                stage(root, version)
            maintenance = app.begin_maintenance()
            if not maintenance or any(lock.locked() for lock in list(locks.values())):
                raise UpdateError("有任务正在进行，请待其结束后重试")
            if not admin():
                raise UpdateError("管理员会话失效")
            snapshot = backup(data, root)
            atomic_json(root / "pending.json", {"from": VERSION, "to": version, "backup": snapshot.name})
            try:
                _restart()
                committed = True
            except Exception:
                (root / "pending.json").unlink(missing_ok=True)
                raise
            return jsonify(ok=True, version=version, restarting=True)
        except UpdateError as exc:
            return jsonify(error=str(exc)), 400
        except (sqlite3.Error, OSError):
            return jsonify(error="版本文件或数据库备份失败，检查存储权限和可用空间"), 500
        finally:
            if maintenance and not committed:
                app.end_maintenance()
            guard.release()
