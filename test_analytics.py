"""Local-only regression tests for the site analytics and filtered history."""
import os
import tempfile
import unittest
from unittest.mock import patch

from app import create_app
from monitor import DEFAULT, encode
from quality import VERSION


class History(unittest.TestCase):
    stamp = 1820000123
    headers = {"X-Pulse": "1", "Origin": "http://localhost"}

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"PULSE_PASSWORD": "", "PULSE_KEY": ""}))
        self.enterContext(patch("subapi.request", side_effect=AssertionError("no network")))
        self.enterContext(patch("monitor.now", return_value=self.stamp))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        app = create_app(folder.name)
        self.client = app.test_client()
        self.db = app.store
        self.policy = dict(DEFAULT, model="model-a", main=11, reasoning_effort="high")
        self.sid = self.site("demo")
        self.url = f"/api/{self.sid}/logs"
        self.client.post("/api/auth/setup",json={"username":"owner","password":"123456"},headers={"X-Pulse":"1","Origin":"http://localhost"})

    def site(self, name):
        snapshot = {"accounts": [{"id": 55, "name": "Demo_号@example.org"}, {"id": 6, "name": "BetA"}]}
        return self.db.execute("""INSERT INTO sites(name,url,auth,secret,snapshot,policy)
            VALUES(?,?,?,?,?,?)""", name, f"https://{name}.invalid", "key", self.db.seal({}),
            encode(snapshot), encode(self.policy))

    def sample(self, score, age=0, aid=55, model="model-a", kind="sample", sid=None, **meta):
        details = dict({"version": VERSION, "confirmed": True, "stage": "standard",
                        "reasoning_effort": "high"}, **meta)
        with patch("monitor.now", return_value=self.stamp-age):
            return self.db.log(sid or self.sid, kind, "ok", aid, group=13, score=score, model=model,
                               ms=120, meta=details, prompt="private-question", answer="private-answer")

    def logs(self, **params):
        res = self.client.get(self.url, headers=self.headers, query_string=params)
        self.assertEqual(res.status_code, 200, res.json)
        return res.json

    def analytics(self):
        res = self.client.get(f"/api/state?site={self.sid}", headers=self.headers)
        self.assertEqual(res.status_code, 200, res.json)
        return res.json["site"]["analytics"]

    def test_full_history_weighted_average_and_last_for_inactive_account(self):
        oldest = self.sample(15, age=8*86400, aid=6)
        first = self.sample(0, age=1800)
        for _ in range(3):
            last = self.sample(100)
        with self.db.db() as db:
            db.executemany("INSERT INTO logs(site,ts,kind) VALUES(?,?,'skip')",
                           [(self.sid, self.stamp)]*305)
        state = self.db.public(self.sid)
        self.assertEqual(len(state["logs"]), 300)
        self.assertTrue(all(row["id"] > last for row in state["logs"]))
        summary = self.analytics()
        self.assertEqual((summary["avg"], summary["n"]), (75, 4))
        self.assertEqual(summary["ranges"]["24"][-1], {"ts": self.stamp, "n": 4, "avg": 75})
        self.assertEqual(summary["ranges"]["6"][-2], {"ts": self.stamp-1800, "n": 1, "avg": 0})
        self.assertEqual(summary["latest"]["55"]["id"], last)
        self.assertEqual(summary["latest"]["6"]["id"], oldest)
        self.assertTrue(summary["latest"]["55"]["meta"]["confirmed"])
        self.assertNotIn("private", encode(summary))
        self.assertNotIn("answer", summary["latest"]["55"])
        self.assertNotIn("prompt", summary["latest"]["55"])
        self.assertEqual(self.logs(q=f"#{first}")["logs"][0]["prompt"], "private-question")

    def test_rolling_half_open_intervals_and_no_data(self):
        empty = self.analytics()
        self.assertEqual((empty["avg"], empty["n"], empty["latest"]), (None, 0, {}))
        for key, count in [("6", 12), ("24", 24), ("168", 14)]:
            series = empty["ranges"][key]
            step = int(key)*3600//count
            self.assertEqual(series, [{"ts": self.stamp-i*step, "avg": None, "n": 0}
                                      for i in reversed(range(count))])
        self.sample(25, age=168*3600)
        self.sample(50, age=24*3600)
        self.sample(75, age=6*3600)
        last = self.sample(100, age=6*3600-1)
        self.sample(0, age=-1)
        summary = self.analytics()
        self.assertEqual((summary["avg"], summary["n"]), (87.5, 2))
        for key, n in [("6", 1), ("24", 2), ("168", 3)]:
            self.assertEqual(sum(r["n"] for r in summary["ranges"][key]), n)
        self.assertEqual(summary["latest"]["55"]["id"], last)

    def test_excludes_incompatible_samples_and_other_sites(self):
        epoch = self.sample(0)
        self.db.execute("UPDATE sites SET policy=? WHERE id=?", encode(dict(self.policy, epoch=epoch)), self.sid)
        valid = self.sample(75)
        for changes in ({"stage": "quick"}, {"stage": "deep"}, {"stage": "custom"}, {"stage": "review"},
                        {"kind": "retest"}, {"kind": "fingerprint"}, {"reasoning_effort": "low"},
                        {"confirmed": False}, {"version": "v1"}, {"model": "other"}, {"aid": None}):
            self.sample(0, **changes)
        self.sample(None)
        self.sample(0, sid=self.site("other"))
        self.db.log(self.sid, "sample", "legacy", 55, score=100, model=self.policy["model"])
        summary = self.analytics()
        self.assertEqual((summary["avg"], summary["n"]), (75, 1))
        self.assertEqual(summary["latest"]["55"]["id"], valid)
        self.assertEqual(self.logs(q="legacy")["total"], 1)
        self.assertEqual(self.logs()["total"], 15)

    def test_page_boundaries_and_intersection(self):
        with self.db.db() as db:
            db.executemany("INSERT INTO logs(site,ts,kind,aid) VALUES(?,?,'warn',?)",
                           [(self.sid, self.stamp, 55)]*60)
        self.db.log(self.sid, "config", "config")
        for kind in ("sample", "retest", "fingerprint", "error", "signal", "skip", "followup"):
            self.db.log(self.sid, kind, kind, 6)
        self.assertEqual(self.logs(view="results")["total"], 3)
        self.assertEqual(self.logs(view="alerts")["total"], 64)
        self.assertEqual(self.logs(view="all")["total"], 68)
        self.assertEqual(self.logs(view="results", kind="skip")["total"], 0)
        self.assertEqual(self.logs(kind="signal", aid=6)["total"], 1)
        params = {"view": "alerts", "kind": "warn", "aid": 55}
        first = self.logs(**params)
        self.assertEqual((first["total"], first["more"], len(first["logs"])), (60, True, 30))
        older = self.logs(before=first["logs"][-1]["id"], **params)
        self.assertEqual((older["total"], older["more"], len(older["logs"])), (60, False, 30))
        self.assertEqual([r["id"] for r in first["logs"]+older["logs"]], list(range(60, 0, -1)))
        self.assertEqual(len(self.logs(limit=5)["logs"]), 5)

    def test_search_literal_fields_excludes_ciphertext(self):
        lid = self.db.log(self.sid, "sample", "摘要 50%", 55, rid="request-A76", model="Pilot",
                          reported="returned-A", prompt="a-secret", answer="b-secret")
        self.db.log(self.sid, "skip", "other", 6)
        self.db.log(self.site("other"), "sample", "摘要 50%", 55)
        for key in ("demo_号", "55", "摘要", "%", "_", "PILOT", "returned-a", "request-a76", f"#{lid}"):
            page = self.logs(q=key)
            self.assertEqual([l["id"] for l in page["logs"]], [lid], key)
        for key in ("a-secret", "b-secret", "' OR 1=1 --"):
            self.assertEqual(self.logs(q=key)["total"], 0, key)
        self.assertEqual(self.logs(q="beta", view="results")["total"], 0)

    def test_invalid_parameters_and_ownership(self):
        for query in ({"before": "bad"}, {"aid": "0"}, {"aid": 2**63}, {"view": "other"}, {"q": "x"*201}):
            res = self.client.get(self.url, headers=self.headers, query_string=query)
            self.assertEqual(res.status_code, 400)
        self.sample(100)
        self.assertEqual(self.logs(aid=55)["total"], 1)
        guest = {"username":"guest", "password":"123456"}
        self.assertEqual(self.client.post("/api/admin/users",headers=self.headers,json=guest).status_code,200)
        self.client.post("/api/lock", headers=self.headers, json={})
        self.assertEqual(self.client.get(self.url, headers=self.headers).status_code, 401)
        self.assertEqual(self.client.post("/api/auth/login", headers=self.headers,json=guest).status_code,200)
        denied = self.client.get(self.url+"?q=demo", headers=self.headers)
        self.assertEqual(denied.status_code, 400)
        self.assertIn("无权", denied.json["error"])
        self.assertIsNone(self.client.get(f"/api/state?site={self.sid}", headers=self.headers).json["site"])
