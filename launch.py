"""Fixed supervisor. Restart a staged version and roll back a failed trial before serving writes."""
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
import urllib.request

import updater

BASE = Path(__file__).resolve().parent


def configure():
    trust = BASE / "update-trust.json"
    if trust.exists():
        defaults = json.loads(trust.read_text(encoding="utf8"))
        for key, name in [("repo", "PULSE_UPDATE_REPO"), ("public_key", "PULSE_UPDATE_PUBLIC_KEY")]:
            if not os.getenv(name, "").strip():
                os.environ[name] = defaults[key]
    data = Path(os.getenv("PULSE_DATA") or BASE / "data").resolve()
    data.mkdir(exist_ok=True, mode=0o700, parents=True)
    os.environ["PULSE_DATA"] = str(data)
    os.environ["PULSE_BANK"] = str(Path(os.getenv("PULSE_BANK") or BASE / "bank").resolve())
    os.environ["PULSE_MANAGED"] = "1"
    os.environ.pop("PULSE_PROBE", None)
    return data


def instance_lock(data):
    guard = (data / "launcher.lock").open("a+b")
    guard.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return guard


def start(root, state, version, probe=None):
    updater.checked_version(root, state, version)
    if state["factory"] != updater.VERSION:
        raise updater.UpdateError("启动器与原装版本不一致，请先检查数据卷和基础镜像")
    code = BASE if version == state["factory"] else root / "versions" / version
    env = dict(os.environ)
    if probe:
        env["PULSE_PROBE"] = probe
    return subprocess.Popen([sys.executable, "-B", str(code / "app.py")], cwd=code, env=env)


def healthy(child, probe, timeout=35):
    host = "[::1]" if os.getenv("PULSE_BIND") == "::1" else "127.0.0.1"
    port = int(os.getenv("PULSE_PORT", "18967"))
    request = urllib.request.Request(f"http://{host}:{port}/", headers={"X-Pulse-Probe": probe})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), updater._NoRedirect())
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and child.poll() is None:
        try:
            with opener.open(request, timeout=1.5) as response:
                if response.status == 200 and response.headers.get("X-Pulse-Probe") == probe and response.read(1):
                    return True
        except OSError:
            pass
        time.sleep(.25)
    return False


def stop(child):
    if child is not None and child.poll() is None:
        child.terminate()
        try:
            child.wait(8)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def recover(root, state):
    pending = root / "pending.json"
    if not pending.exists():
        return
    row = updater.read_json(pending)
    if state["current"] == row["to"]:
        # The commit completed, but the activation marker was not yet removed.
        pending.unlink()
        return
    if row["from"] != state["current"] or not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-z0-9_]+", row["backup"]):
        raise updater.UpdateError("切换记录损坏，无法自动恢复")
    data = root.parent
    old = root / "backups" / row["backup"]
    # No scheduler, web writes or second instance may run during a trial.
    # Roll back only a failed trial, never a normal administrator-requested downgrade.
    for filename in ("pulse.sqlite", "master.key"):
        if filename == "master.key" and not (old / filename).exists():
            continue
        temp = data / (filename + ".restoring")
        shutil.copyfile(old / filename, temp)
        if filename == "pulse.sqlite":
            for suffix in ("-wal", "-shm", "-journal"):
                (data / (filename + suffix)).unlink(missing_ok=True)
        os.replace(temp, data / filename)
    updater.atomic_json(root / "failed.json", {"version": row["to"], "time": int(time.time())})
    pending.unlink()


def activate(root, state, row):
    current, target = state["current"], row["to"]
    if row["from"] != current or target == current:
        raise updater.UpdateError("切换请求已失效")
    history = [dict(tag=current, revision=current, created=time.strftime("%Y-%m-%d %H:%M:%S"))]
    history.extend(h for h in state["history"] if h["revision"] not in (current, target))
    active = dict(factory=state["factory"], current=target, history=history,
                  updated_at=time.strftime("%Y-%m-%d %H:%M:%S"))
    updater.atomic_json(root / "active.json", active)
    (root / "failed.json").unlink(missing_ok=True)
    (root / "pending.json").unlink()
    return active


def supervise(data):
    root = data / "updates"
    state = updater.deployment(root)
    recover(root, state)
    child = None

    def shut_down(signum, frame):
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, shut_down)

    try:
        child = start(root, state, state["current"])
        while True:
            result = child.wait()
            if result != updater.RESTART or not (root / "pending.json").is_file():
                return result
            row = updater.read_json(root / "pending.json")
            probe = secrets.token_urlsafe(32)
            try:
                child = start(root, state, row["to"], probe)
                if not healthy(child, probe):
                    raise updater.UpdateError("新版本未通过启动检查")
                state = activate(root, state, row)
            except Exception as exc:
                stop(child)
                print(f"Pulse update failed ({type(exc).__name__}), recovering previous version", file=sys.stderr)
                state = updater.deployment(root)
                recover(root, state)
                child = start(root, state, state["current"])
    finally:
        stop(child)


if __name__ == "__main__":
    directory = configure()
    with instance_lock(directory):
        raise SystemExit(supervise(directory))
