"""Offline regression tests for the scheduler, using real SQLite and a synthetic site."""
import os
import tempfile
import unittest
from unittest.mock import patch

import app
import subapi
from monitor import DEFAULT, Store, encode
from test_precise import Pool


class OutageTests(unittest.TestCase):
    def setUp(self):
        self.t = 1800000000
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"PULSE_PASSWORD": "", "PULSE_KEY": ""}))
        self.enterContext(patch("subapi.request", side_effect=AssertionError("no network")))
        self.enterContext(patch("time.time", side_effect=lambda: self.t))
        self.enterContext(patch("time.sleep"))
        self.pool = Pool()
        self.client = self.enterContext(patch('monitor.Client', return_value=self.pool))
        self.db = Store(self.folder)
        self.policy = dict(DEFAULT, mode="precise", slots=[13], temporary=True, enabled=True,
                           model="model", main=11, hold=12, review=14, interval=5, passive=False)
        self.sid = self.add_site("synthetic")

    def add_site(self, name):
        return self.db.execute("INSERT INTO sites(name,url,auth,secret,snapshot,policy,due) VALUES(?,?,?,?,?,?,?)",
            name, "https://" + name + ".example.org", "key", self.db.seal({"slot_keys":{"13":"review-only"}}),
            encode(self.pool.snapshot()), encode(self.policy), self.t)

    def run_due(self, mode):
        row, = [r for r in app.due_jobs(self.db, self.t) if r["id"] == self.sid]
        self.assertEqual(app.scheduled_mode(row, self.t), mode)
        self.assertTrue(self.allowed(mode))
        app.run_job(self.db, self.sid, mode)

    def allowed(self, mode):
        return app.schedule_allowed(self.db, self.sid, mode, self.db.site(self.sid)["policy"], self.t)

    def outage(self, count=3):
        for i in range(count):
            with patch.object(self.pool, "snapshot", side_effect=subapi.ReadUnavailable("连接超时")):
                self.run_due("tick")
            data = self.db.public(self.sid)
            self.assertTrue(data["policy"]["enabled"])
            self.assertFalse(data["error"])
            net = data["network"]
            self.assertEqual((net["failures"], net["paused"]), (i+1, i==2))
            self.t += 300 if i < 2 else 60
            self.assertEqual(net["next_retry"], self.t)
            self.assertFalse(app.due_jobs(self.db, self.t-1))

    def test_restart_recovers_read_only_then_resumes_at_original_priority(self):
        self.outage()
        self.db = Store(self.folder)
        self.assertFalse(self.allowed("tick"))
        self.assertFalse(self.allowed("followup"))
        self.run_due("recover")
        self.assertIsNone(self.db.network(self.sid))
        self.assertFalse(self.pool.probes or self.pool.writes)
        self.assertEqual(self.db.spent(self.sid), 0)
        self.assertEqual(self.db.site(self.sid)["policy"], self.policy)
        self.run_due("tick")
        self.assertEqual(self.pool.probes, [(1,13),(2,13)])
        self.assertFalse(self.db.unresolved(self.sid))

    def test_one_blip_resets_after_next_round(self):
        self.outage(1)
        self.run_due("tick")
        self.assertIsNone(self.db.network(self.sid))
        self.assertEqual(self.db.spent(self.sid), 2)

    def test_sixty_second_check_no_log_flood_no_budget(self):
        self.outage()
        self.db.execute("UPDATE sites SET policy=json_set(policy,'$.budget',1,'$.auto',json('true'))")
        self.db.spend(self.sid, 1)
        self.db.execute("INSERT INTO holds VALUES(?,7,12,'hold',0,0)", self.sid)
        self.db.execute("INSERT INTO followups(site,aid,stage,created,due,reason,source) VALUES(?,2,'quick',?,0,'','')",
                        self.sid, self.t)
        with patch.object(self.pool, "snapshot", side_effect=subapi.ReadUnavailable("连接超时")):
            for _ in range(4):
                self.run_due("recover")
                self.assertFalse(app.due_jobs(self.db, self.t+59))
                self.assertFalse(self.allowed("tick"))
                self.t += 60
        self.assertEqual(len(self.db.logs_public(self.sid)), 3)
        self.assertEqual(self.db.spent(self.sid), 1)
        self.assertFalse(self.pool.probes or self.pool.writes)
        self.assertEqual(len(self.db.rows("SELECT aid FROM followups")), 1)
        self.assertEqual(len(self.db.rows("SELECT aid FROM holds")), 1)

    def test_auth_during_recovery_permanently_pauses(self):
        self.outage()
        with patch.object(self.pool, "snapshot", side_effect=subapi.RemoteError(401, management=True)):
            self.run_due("recover")
        self.assertFalse(self.allowed("recover"))
        self.assertFalse(self.db.site(self.sid)["policy"]["enabled"])
        self.assertIsNone(self.db.network(self.sid))
        self.assertFalse(app.due_jobs(self.db, self.t+100000))

    def test_pending_binding_wins_over_transport(self):
        self.outage()
        self.db.execute("INSERT INTO bindings VALUES(?,?,?,'[11]','check',0)", self.sid,1,13)
        self.run_due("recover")
        self.assertFalse(self.db.site(self.sid)["policy"]["enabled"])
        self.assertTrue(self.db.unresolved(self.sid))
        self.assertFalse(self.pool.probes or self.pool.writes)

    def test_manual_pause_cancels_stale_recovery(self):
        self.outage()
        self.db.execute("UPDATE sites SET policy=json_set(policy,'$.enabled',json('false'))")
        self.assertFalse(self.allowed("recover"))
        self.assertIsNone(self.db.network(self.sid))
        self.assertFalse(app.due_jobs(self.db, self.t+600))
        other = self.add_site("other")
        self.assertEqual([r["id"] for r in app.due_jobs(self.db, self.t)], [other])

    def test_get_503_and_recovery_rate_limit(self):
        self.outage(2)
        with patch.object(self.pool, "snapshot", side_effect=subapi.RemoteError(503, management=True, admin_read=True)):
            self.run_due("tick")
        self.t += 60
        with patch.object(self.pool, "snapshot", side_effect=subapi.RemoteError(429, management=True, admin_read=True)):
            self.run_due("recover")
        self.assertFalse(app.due_jobs(self.db, self.t+59))
        self.t += 60
        self.run_due("recover")
        self.assertFalse(self.pool.writes or self.pool.probes)

    def test_paid_probe_timeout_does_not_replay(self):
        with patch.object(self.pool,"detect",side_effect=subapi.ProbeTransportUnavailable("连接中断")) as probe:
            self.run_due("tick")
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(self.db.spent(self.sid), 1)
        self.assertFalse(self.db.unresolved(self.sid))
        self.assertFalse(app.due_jobs(self.db, self.t+299))
        self.assertEqual(self.db.network(self.sid)["failures"], 1)

    def test_manual_failure_never_arms_recovery(self):
        self.db.execute("UPDATE sites SET policy=json_set(policy,'$.enabled',json('false'))")
        with patch.object(self.pool, "snapshot", side_effect=subapi.ReadUnavailable("读取超时")):
            app.run_job(self.db, self.sid, "sync")
        self.assertFalse(self.db.site(self.sid)["policy"]["enabled"])
        self.assertIsNone(self.db.network(self.sid))

    def test_partial_round_is_not_a_site_failure(self):
        self.outage(1)
        original = self.pool.account
        def read(aid):
            if aid == 2:
                raise subapi.ReadUnavailable("连接超时")
            return original(aid)
        with patch.object(self.pool, "account", read):
            self.run_due("tick")
        self.assertEqual(self.pool.probes, [(1,13)])
        self.assertIsNone(self.db.network(self.sid))
        self.assertFalse(self.db.unresolved(self.sid))

    def test_stop_on_lost_ack_even_if_network_was_flaky(self):
        self.outage(1)
        with patch.object(self.pool, "replace_groups", side_effect=subapi.ReadUnavailable("读回失败")):
            self.run_due("tick")
        self.assertTrue(self.db.unresolved(self.sid))
        self.assertIsNone(self.db.network(self.sid))
        self.assertFalse(self.db.site(self.sid)["policy"]["enabled"])
        self.assertFalse(app.due_jobs(self.db, self.t+601))

    def test_ambiguous_paid_attempt_respects_original_interval_after_recovery(self):
        self.outage(2)
        with patch.object(self.pool, "detect", side_effect=subapi.ProbeTransportUnavailable("模型连接超时")):
            self.run_due("tick")
        self.t += 60
        self.run_due("recover")
        self.assertFalse(app.due_jobs(self.db, self.t + 239))
        self.assertTrue(app.due_jobs(self.db, self.t + 240))
        self.assertEqual(self.db.spent(self.sid), 1)

    def test_hard_stop_on_recovery_with_missing_usage_permission(self):
        self.outage()
        snap = dict(self.pool.snapshot(), usage=False)
        with patch.object(self.pool, "snapshot", return_value=snap):
            self.run_due("recover")
        self.assertIsNone(self.db.network(self.sid))
        self.assertFalse(self.db.site(self.sid)["policy"]["enabled"])
        self.assertIn("usage.read", self.db.site(self.sid)["error"])
        self.assertFalse(self.pool.probes or self.pool.writes)

    def test_different_site_and_followup_remain_independent(self):
        self.outage()
        other = self.add_site("other")
        self.db.execute("INSERT INTO followups(site,aid,stage,created,due,reason,source) VALUES(?,2,'quick',?,0,'','')",
                        self.sid,self.t)
        jobs = app.due_jobs(self.db, self.t)
        self.assertEqual({row["id"]:app.scheduled_mode(row,self.t) for row in jobs},
                         {self.sid:"recover",other:"tick"})
        self.assertFalse(self.allowed("followup"))
        self.run_due("recover")
        self.assertTrue(self.allowed("followup"))
        self.assertEqual(self.db.spent(self.sid), 0)
