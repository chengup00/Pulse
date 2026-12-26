"""Supervisor integration. All releases are signed in-memory, the GitHub client is stubbed,
and all service requests go to temporary loopback listeners with no Sub2API sites.
"""
import base64
import hashlib
from http.cookiejar import CookieJar
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import zipfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import updater


def fixtures(code, files, private, version, offset, bad):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files):
            body = (code / name).read_bytes()
            if name == "VERSION":
                body = version.encode()
            if bad and name == "app.py":
                body = b"raise SystemExit(42)\n"
            archive.writestr(name, body)
    payload = stream.getvalue()
    manifest = json.dumps(dict(repo="owner/project", version=version, runtime=1, schema=1,
                               sha256=hashlib.sha256(payload).hexdigest())).encode()
    signature = base64.b64encode(private.sign(manifest))
    item = {"tag_name": version, "assets": []}
    for i, part in enumerate((payload, manifest, signature), 1):
        (code.parent / str(offset+i)).write_bytes(part)
        item["assets"].append(dict(state="uploaded", id=offset+i, name=("pulse.zip", "pulse.json", "pulse.sig")[i-1]))
    return item


class SupervisorTests(unittest.TestCase):
    def test_full_switch_then_downgrade_and_automatic_recovery(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        base = Path(updater.__file__).parent
        code = root / "code"
        files = updater.REQUIRED | {"static/"+f.name for f in (base / "static").iterdir() if f.is_file()}
        for name in files | {"launch.py"}:
            dest = code / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes((base / name).read_bytes())

        # Replace only the external download dependency, in the temporary code copy.
        with (code / "updater.py").open("a", encoding="utf8") as f:
            f.write('''
def _download(path, limit, asset=False):
    number = path.rsplit("/", 1)[-1] if asset else "catalog"
    return (Path(os.environ["TEST_FIXTURE"]) / number).read_bytes()
def _stop_child():
    while not (Path(os.environ["TEST_FIXTURE"]) / "stop").exists():
        time.sleep(.1)
    os._exit(0)
if os.environ.get("TEST_FIXTURE") and os.environ.get("PULSE_MANAGED") == "1":
    threading.Thread(target=_stop_child, daemon=True).start()
''')
        private = Ed25519PrivateKey.generate()
        public = base64.b64encode(private.public_key().public_bytes_raw()).decode()
        (code / "update-trust.json").write_text(json.dumps({"repo": "owner/project", "public_key": public}))
        rows = [fixtures(code, files, private, "v991.0.0", 0, False),
                fixtures(code, files, private, "v992.0.0", 3, True)]
        (root / "catalog").write_text(json.dumps(rows))
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith("PULSE_")}
        env.update(PULSE_BIND="127.0.0.1", PULSE_PORT=str(port), PULSE_DATA=str(root / "state"), TEST_FIXTURE=str(root))
        log = self.enterContext((root / "server.log").open("w+b"))
        process = subprocess.Popen([sys.executable, "-B", "launch.py"], cwd=code, env=env,
                                   stdout=log, stderr=log)
        origin = f"http://127.0.0.1:{port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()), urllib.request.ProxyHandler({}))

        def request(path, data=None):
            body = json.dumps(data).encode() if data is not None else None
            req = urllib.request.Request(origin + "/api/" + path, body, {"X-Pulse": "1", "Origin": origin,
                                         "Content-Type": "application/json"})
            with opener.open(req, timeout=5) as response:
                return json.load(response)

        def wait_ready():
            for _ in range(180):
                if process.poll() is not None:
                    break
                try:
                    if not request("auth/status")["authenticated"]:
                        return
                except (OSError, ValueError):
                    pass
                time.sleep(.1)
            log.seek(0)
            self.fail("Trial did not finish: " + log.read().decode("utf8", "replace")[-800:])

        credentials = {"username": "fixture", "password": "temporary-login"}
        try:
            wait_ready()
            request("auth/setup", credentials)
            self.assertEqual(request("system/version")["current"], updater.VERSION)
            self.assertEqual(len(request("system/releases")["releases"]), 2)
            for action, target, expected in (("update", "v991.0.0", "v991.0.0"),
                                             ("rollback", updater.VERSION, updater.VERSION),
                                             ("update", "v992.0.0", updater.VERSION)):
                result = request("system/" + action, {"version": target})
                self.assertTrue(result["restarting"])
                wait_ready()
                request("auth/login", credentials)
                status = request("system/version")
                self.assertEqual(status["current"], expected)
                if target != expected:
                    self.assertEqual(status["failed"]["version"], target)
            updates = root / "state" / "updates"
            self.assertTrue((updates / "failed.json").exists())
            self.assertFalse((updates / "pending.json").exists())
            self.assertEqual(len(list((updates / "backups").iterdir())), 3)
        finally:
            # Parent and child are identical code copies and can stop cooperatively on Windows.
            (root / "stop").touch()
            try:
                process.wait(8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            time.sleep(.5)


if __name__ == "__main__":
    unittest.main()
