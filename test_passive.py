"""Offline tests for production group usage observations, with a temporary database."""
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import passive
from monitor import Store
from subapi import RemoteError


class PassiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Store(temp.name)
        with self.db.db() as conn:
            conn.executescript(passive.SCHEMA)
        self.sid = self.db.execute("INSERT INTO sites(name,url) VALUES(?,?)", "mock", "https://example.org")
        policy = dict(main=11, hold=12, review=13, slots=[14], model="gpt-test", epoch=1)
        accounts = [dict(id=i, platform="openai", groups=[11]) for i in (1, 2, 3)]
        accounts += [dict(id=4, platform="openai", groups=[12]),
                     dict(id=5, platform="openai", groups=[11,14])]
        self.client = Mock()
        self.m = SimpleNamespace(sid=self.sid, db=self.db, p=policy, client=self.client,
                                 s={"snapshot":{"accounts":accounts}})
        self.stamp = 1800000000
        self.enterContext(patch("passive.time.time", side_effect=lambda:self.stamp))
        self.enterContext(patch("subapi.request", side_effect=AssertionError("no network")))

    def row(self, uid, aid=1, **kw):
        return dict(dict(id=uid, account_id=aid, group_id=11, model="gpt-test", created_at=self.stamp-300+uid,
                         request_id=f"private-{uid}", user_agent="secret-agent", user={"email":"secret-email"},
                         prompt="secret-prompt", api_key={"key":"secret-key"}, reasoning_effort="high",
                         upstream_response_model="gpt-test", upstream_model_mismatch=False), **kw)

    def poll(self, *rows):
        self.stamp += 60
        self.client.admin.return_value = {"items": list(reversed(rows))}
        return passive.poll(self.m)

    def summary(self):
        return passive.summary(self.db, self.sid, self.m.p)

    def test_scope_privacy_own_probes_and_dedup(self):
        self.db.log(self.sid, "sample", "自检", 1, rid="private-3")
        valid = self.row(1, created_at="2027-01-15T07:59:00Z")
        self.poll(valid, valid, self.row(2, group_id=12), self.row(3), self.row(4, aid=4),
                  self.row(5, aid=5), self.row(6, aid=99), self.row(7, model="another"),
                  self.row(8, user_agent="Pulse-Quality/2"), self.row(9, created_at=self.stamp-86401),
                  self.row(10, request_id=None), self.row(11, aid=True), self.row(12, created_at="broken"),
                  self.row(13, image_count=1), self.row(14, native_compaction_v2=True))
        self.assertEqual(self.summary()["seen"], 1)
        params = parse_qs(urlsplit(self.client.admin.call_args.args[0]).query)
        self.assertEqual((params["group_id"],params["model"],params["page_size"]), (["11"],["gpt-test"],["100"]))
        passive.poll(self.m)
        self.client.admin.assert_called_once()
        self.poll(valid)
        self.assertEqual(self.summary()["seen"], 1)
        stored = json.dumps(self.db.rows("SELECT * FROM passive_usage") + [self.summary(), passive.describe(valid)])
        for marker in ("private-", "secret-"):
            self.assertNotIn(marker, stored)
        self.stamp += 86401
        self.poll()
        self.assertEqual(self.db.rows("SELECT * FROM passive_usage"), [])

    def test_effort_reduction_relative_to_stable_group_cap(self):
        old = [self.row(i, upstream_reasoning_effort="medium") for i in range(1,5)]
        self.assertEqual(self.poll(*old), [])
        self.assertEqual(self.poll(self.row(5, reasoning_effort="low"), self.row(6, reasoning_effort="low")), [])
        self.assertEqual(self.poll(self.row(7, upstream_reasoning_effort="low")), [])
        change, = self.poll(self.row(8, upstream_reasoning_effort="low"))
        self.assertIn("medium → low", change["reason"])
        self.assertFalse(change["shared"])
        self.assertEqual(change["aid"], 1)
        self.assertEqual(self.poll(self.row(9, upstream_reasoning_effort="low")), [])
        self.assertEqual(self.summary()["alerts"], 1)
        self.assertEqual(self.summary()["latest"][0]["reason"], change["reason"])

    def test_shared_group_route_change_is_separate_from_account(self):
        def routed(i, name):
            return self.row(i, aid=1+i%2, upstream_model=name, upstream_response_model=name)
        self.assertEqual(self.poll(*[routed(i,"normal-alias") for i in range(8)]), [])
        changes = self.poll(*[routed(i, "next-alias") for i in range(8,22)])
        self.assertEqual(len(changes), 2)
        self.assertTrue(all(c["shared"] and "分组策略" in c["reason"] for c in changes))
        self.assertEqual(self.poll(*[routed(i, "next-alias") for i in range(8,22)]), [])
        self.assertEqual(self.summary()["alerts"], 2)
        self.m.p["epoch"] += 1
        self.assertEqual(self.summary()["seen"], 0)
        self.assertEqual(self.poll(*[routed(i, "next-alias") for i in range(8,22)]), [])
        self.assertEqual(self.summary()["alerts"], 0)
        self.m.p["model"] = "other"
        self.assertEqual(self.summary()["checked"], 0)
        self.m.p["model"] = "gpt-test"
        self.m.p["main"] = 15
        self.assertEqual(self.summary()["seen"], 0)

    def test_unreported_and_wrong_effort_do_not_imply_a_change(self):
        self.poll(*[self.row(i) for i in range(1,5)])
        self.assertEqual(self.poll(*[self.row(i, upstream_response_model=None,upstream_model_mismatch=None)
                                    for i in (5,6)]), [])
        self.assertEqual(self.poll(*[self.row(i, upstream_reasoning_effort="xhigh") for i in (7,8)]), [])
        self.assertEqual(self.summary()["alerts"], 0)
        self.assertEqual(passive.describe({"upstream_model_mismatch":"false","reasoning_effort":"private",
                                           "upstream_model":"invalid\nfield","upstream_response_model":"sk-secret"}),
                         dict(upstream_model=None, upstream_response_model=None, reasoning_effort=None,
                              upstream_reasoning_effort=None, upstream_model_mismatch=None))

    def test_declared_model_change_and_stale_records(self):
        self.poll(*[self.row(i) for i in range(1,5)])
        change, = self.poll(*[self.row(i, upstream_response_model="other", upstream_model_mismatch=True)
                               for i in (5,6)])
        self.assertIn("声明", change["reason"])
        self.assertFalse(change["shared"])
        self.stamp += 3600
        self.assertEqual(self.poll(*[self.row(i, created_at=self.stamp-1800+i) for i in range(7,12)]), [])
        self.assertEqual(self.summary()["alerts"], 1)

    def test_noisy_baseline_does_not_generate_signals(self):
        self.poll(*[self.row(i, upstream_model="one" if i%2 else "two") for i in range(1,9)])
        self.assertEqual(self.poll(*[self.row(i, upstream_model="three") for i in (9,10)]), [])
        self.assertEqual(self.summary()["alerts"], 0)

    def test_site_scope_and_revoked_permission(self):
        rows = [self.row(i) for i in range(1,5)]
        self.poll(*rows)
        self.m.sid = self.db.execute("INSERT INTO sites(name,url) VALUES(?,?)", "other", "https://example.net")
        self.assertEqual(passive.summary(self.db, self.m.sid, self.m.p)["seen"], 0)
        self.m.s["snapshot"]["usage"] = False
        self.poll(*rows)
        self.client.admin.assert_called_once()
        self.m.s["snapshot"]["usage"] = True
        self.poll(*rows)
        self.assertEqual(passive.summary(self.db, self.m.sid, self.m.p)["seen"], 4)
        self.db.execute("DELETE FROM sites WHERE id=?", self.m.sid)
        self.assertEqual(self.summary()["seen"], 4)
        self.assertEqual(len(self.db.rows("SELECT * FROM passive_usage")), 4)

    def test_error_visibility_recovery_and_initial_learning(self):
        self.m.p["passive"] = False
        self.assertEqual(self.poll(), [])
        self.client.admin.assert_not_called()
        self.m.p["passive"] = True
        self.client.admin.side_effect = RemoteError(403)
        self.assertEqual(self.poll(), [])
        self.assertNotEqual(self.summary()["error"], "")
        self.assertEqual(self.summary()["checked"], 0)
        self.client.admin.side_effect = None
        self.assertEqual(self.poll(*[self.row(i, upstream_model="new" if i>=4 else "old")
                                     for i in range(1,7)]), [])
        self.assertEqual(self.summary()["error"], "")
        self.assertEqual(self.summary()["alerts"], 0)
        self.assertEqual(self.summary()["checked"], self.stamp)
        self.assertEqual(self.poll(self.row(7,upstream_model="new")), [])
        passive.clear(self.db,self.sid)
        self.assertEqual(self.summary()["seen"], 0)
        self.assertEqual(self.db.rows("SELECT * FROM passive_usage"), [])
