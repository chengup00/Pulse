"""Offline release checks. Tests create their own signing key and temporary data."""
import base64
from contextlib import closing
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import zipfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from flask import Flask

import launch
import updater
from monitor import Store


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name).resolve()
        self.root = self.data / 'updates'
        self.private = Ed25519PrivateKey.generate()
        public = base64.b64encode(self.private.public_key().public_bytes_raw()).decode()
        self.enterContext(patch.dict(os.environ, PULSE_UPDATE_PUBLIC_KEY=public, PULSE_UPDATE_REPO="owner/project",
                                     PULSE_MANAGED="1", PULSE_KEY="", PULSE_PROBE="", PULSE_UPDATE_TOKEN=""))
        self.store = Store(self.data)
        self.app = Flask(__name__)
        self.app.scheduler = lambda: None
        self.idle = True
        self.used = False
        self.app.begin_maintenance = lambda: self.idle
        self.app.end_maintenance = self.thaw
        self.user = {"role": "admin"}
        self.locks = {}
        updater.install_routes(self.app, self.store, self.data, lambda: self.user, self.locks)
        self.client = self.app.test_client()
        self.restart = self.enterContext(patch("updater._restart"))
        self.new = "v999.1.2"
        self.assets = {}
        self.publish()
        self.download = updater._download
        self.fetch = self.enterContext(patch("updater._download", side_effect=self.fetch_asset))

    def thaw(self):
        self.used = True

    def fetch_asset(self, path, limit, asset=False):
        if asset:
            return self.assets[int(path.rsplit("/", 1)[-1])]
        return json.dumps([self.item]).encode()

    def publish(self, override=None, schema=1):
        files = {r: b"# stub" for r in updater.REQUIRED}
        files["requirements.txt"] = Path(updater.__file__).with_name("requirements.txt").read_bytes()
        files["VERSION"] = self.new.encode()
        files.update(override or {})
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            for name, body in files.items():
                z.writestr(name, body)
        self.assets[1] = out.getvalue()
        self.assets[2] = json.dumps(dict(repo="owner/project", version=self.new, runtime=1, schema=schema,
                                   sha256=hashlib.sha256(self.assets[1]).hexdigest())).encode()
        self.assets[3] = base64.b64encode(self.private.sign(self.assets[2]))
        self.item = dict(tag_name=self.new, assets=[dict(id=i, state="uploaded", name=name)
                         for i, name in enumerate(["pulse.zip", "pulse.json", "pulse.sig"], 1)])

    def apply(self, version=None, action="update"):
        return self.client.post("/api/system/" + action, json={"version": version or self.new})

    def test_authorization_and_offline(self):
        self.assertTrue(self.client.get("/api/system/version").json["enabled"])
        self.fetch.assert_not_called()
        for user in (None, {"role": "user"}, {"role": "admin", "disabled": True}):
            self.user = user
            self.assertEqual(self.client.get("/api/system/releases").status_code, 403)
            self.assertEqual(self.apply().status_code, 403)
            self.assertEqual(self.apply(action="rollback").status_code, 403)
        self.fetch.assert_not_called()
        self.restart.assert_not_called()

    def test_unmanaged_installs_are_read_only(self):
        os.environ.pop("PULSE_MANAGED")
        self.assertFalse(self.client.get("/api/system/version").json["enabled"])
        self.assertEqual(self.apply().status_code, 400)
        self.fetch.assert_not_called()

    def test_release_allowlist(self):
        for version in ["latest", "../v1.2.3", "v0.0.1", "v1.2.3-beta", "v9999.6.2", updater.VERSION]:
            self.assertEqual(self.apply(version).status_code, 400)
        self.item["prerelease"] = True
        self.assertEqual(self.apply().status_code, 400)
        self.restart.assert_not_called()

    def test_bad_signature_hash_compatibility_and_zip_paths(self):
        self.assets[3] = b"bad"
        self.assertEqual(self.apply().status_code, 400)
        self.publish()
        self.assets[1] += b"bad"
        self.assertEqual(self.apply().status_code, 400)
        self.publish(schema=2)
        self.assertEqual(self.apply().status_code, 400)
        for filename in ["../outside.py", "static/../app.js", "app.py", "requirements.txt",
                         "data/master.key", "/etc/example", "static/index.html.exe", "static/INDEX.html"]:
            self.publish({filename: b"!!!"})
            self.assertEqual(self.apply().status_code, 400)
        self.restart.assert_not_called()
        self.assertFalse((self.root / "pending.json").exists())

    def test_inflight_work_prevents_switch(self):
        self.idle = False
        self.assertEqual(self.apply().status_code, 400)
        self.idle = True
        self.locks[1] = threading.Lock()
        with self.locks[1]:
            self.assertEqual(self.apply().status_code, 400)
        self.assertTrue(self.used)
        self.restart.assert_not_called()

    def test_backup_failure_blocks_activation(self):
        with patch("updater.backup", side_effect=OSError):
            self.assertEqual(self.apply().status_code, 500)
        self.assertTrue(self.used)
        self.assertFalse((self.root / "pending.json").exists())
        self.restart.assert_not_called()

    def test_pending_round_prevents_switch(self):
        with closing(sqlite3.connect(self.data / "pulse.sqlite")) as db:
            db.execute("INSERT INTO rounds(site,state) VALUES(1,'running')")
            db.commit()
        self.assertEqual(self.apply().status_code, 400)
        self.restart.assert_not_called()

    def test_activation_and_offline_rollback_keep_new_data(self):
        self.assertEqual(self.client.get("/api/system/releases").json["releases"][0]["tag"], self.new)
        before = updater.deployment(self.root)
        self.assertEqual(self.apply().status_code, 200)
        self.restart.assert_called_once()
        pending = updater.read_json(self.root / "pending.json")
        saved = self.root / "backups" / pending["backup"]
        self.assertTrue((saved / "pulse.sqlite").is_file())
        self.assertEqual((saved / "master.key").read_bytes(), (self.data / "master.key").read_bytes())
        state = launch.activate(self.root, before, pending)
        self.assertEqual(state["current"], self.new)
        self.assertEqual(state["history"][0]["revision"], updater.VERSION)
        self.store.execute("CREATE TABLE modified_after_update(dummy)")
        self.fetch.reset_mock()
        with patch("updater.VERSION", self.new):
            self.assertEqual(self.apply("v888.8.8", "rollback").status_code, 400)
            self.assertEqual(self.apply(before["current"], "rollback").status_code, 200)
        self.fetch.assert_not_called()
        launch.activate(self.root, state, updater.read_json(self.root / "pending.json"))
        self.assertEqual(updater.deployment(self.root)["current"], before["current"])
        self.store.rows("SELECT * FROM modified_after_update")

    def test_failed_trial_restores_snapshot(self):
        state = updater.deployment(self.root)
        self.assertEqual(self.apply().status_code, 200)
        self.store.execute("CREATE TABLE incomplete_migration(dummy)")
        launch.recover(self.root, state)
        self.assertFalse((self.root / "pending.json").exists())
        self.assertEqual(updater.deployment(self.root), state)
        self.assertFalse(self.store.rows("SELECT 1 FROM sqlite_master WHERE name='incomplete_migration'"))

    def test_modified_install_is_rejected(self):
        self.assertEqual(self.apply().status_code, 200)
        updater.checked_version(self.root, updater.deployment(self.root), self.new)
        (self.root / "versions" / self.new / "app.py").write_text("modified")
        with self.assertRaises(updater.UpdateError):
            updater.checked_version(self.root, updater.deployment(self.root), self.new)

    def test_redirect_drops_token_and_rejects_unknown_host(self):
        os.environ["PULSE_UPDATE_TOKEN"] = "fixture"
        with patch("updater.urllib.request.build_opener") as build:
            op = build.return_value
            redirect = urllib.error.HTTPError("a", 302, "go", {"Location": "https://release-assets.githubusercontent.com/file"}, io.BytesIO())
            op.open.side_effect = [redirect, io.BytesIO(b"data")]
            self.assertEqual(self.download("releases/assets/1", 16, True), b"data")
            first, second = op.open.call_args_list
            self.assertTrue(first.args[0].has_header("Authorization"))
            self.assertFalse(second.args[0].has_header("Authorization"))
            op.open.side_effect = urllib.error.HTTPError("a", 302, "go", {"Location": "https://untrusted.example/file"}, io.BytesIO())
            with self.assertRaises(updater.UpdateError):
                self.download("releases/assets/1", 16, True)


if __name__ == "__main__":
    unittest.main()
