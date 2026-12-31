"""Synthetic regression tests for transient precise-scan preflight failures."""
import threading
import unittest
from unittest.mock import patch

import subapi
import test_precise


class PreflightTests(unittest.TestCase):
    setUp = test_precise.PreciseTests.setUp
    public = test_precise.PreciseTests.public
    samples = test_precise.PreciseTests.samples

    def skip_ids(self):
        return [l["aid"] for l in self.public()["logs"] if l["kind"] == "skip"]

    def test_single_account_read_timeout_continues_next_peer(self):
        read = self.pool.account
        def fail_second(aid):
            if aid == 2:
                raise subapi.ReadUnavailable("连接超时")
            return read(aid)

        with patch.object(self.pool, "account", fail_second):
            self.m.cycle("tick")
        self.assertEqual(self.samples(), [1, 3])
        self.assertEqual(self.skip_ids(), [2])
        self.assertEqual(self.db.spent(self.sid), 2)
        self.assertEqual([w[0] for w in self.pool.writes], [1, 1, 3, 3])
        self.assertFalse(self.public()["bindings"])
        self.assertEqual(self.public()["round"]["state"], "partial")
        self.assertTrue(self.public()["policy"]["enabled"])

    def test_final_precondition_get_failure_releases_slot_before_next_account(self):
        write = self.pool.replace_groups
        adapter = subapi.Client("https://example.org", {"admin": "test"}, lambda _: None)

        def preflight(aid, before, after, *, cleanup=False):
            if aid == 1:
                return adapter.replace_groups(aid, before, after)
            return write(aid, before, after, cleanup=cleanup)

        with patch.object(adapter, "account", side_effect=subapi.ReadUnavailable("读取超时")), \
                patch.object(adapter, "admin") as put, patch.object(self.pool, "replace_groups", preflight):
            self.m.cycle("tick")
            put.assert_not_called()
        self.assertEqual(self.samples(), [2, 3])
        self.assertEqual(self.skip_ids(), [1])
        self.assertFalse(self.public()["bindings"])

    def test_concurrent_slot_failure_does_not_cancel_healthy_probes(self):
        self.m.configure(dict(self.config, slots=[13, 14], slotKeys={"14": "second-only"}))
        self.pool.syncpoint = threading.Barrier(2)
        read = self.pool.account
        def fail_first(aid):
            if aid == 1:
                raise subapi.ReadUnavailable("连接超时")
            return read(aid)

        with patch.object(self.pool, "account", fail_first):
            self.m.cycle("tick")
        self.assertEqual(self.skip_ids(), [1])
        self.assertCountEqual(self.samples(), [2, 3])
        self.assertEqual(self.public()["round"]["state"], "partial")
        self.assertFalse(self.public()["bindings"])

    def test_all_preflights_unavailable_report_site_outage(self):
        with patch.object(self.pool, "accounts", side_effect=subapi.ReadUnavailable("DNS 解析失败")):
            with self.assertRaisesRegex(subapi.ReadUnavailable, "DNS"):
                self.m.cycle("tick")
        self.assertCountEqual(self.skip_ids(), [1, 2, 3])
        self.assertEqual(self.public()["round"]["state"], "failed")
        self.assertFalse(self.pool.writes or self.pool.probes or self.public()["bindings"])
        self.assertEqual(self.db.spent(self.sid), 0)

    def test_cancelled_preflight_is_not_counted_as_outage(self):
        def cancel(gid):
            self.db.execute("UPDATE rounds SET cancel=1")
            raise subapi.ReadUnavailable("连接超时")

        self.pool.unavailable = {2, 3}
        with patch.object(self.pool, "accounts", cancel):
            self.m.cycle("tick")
        self.assertEqual(self.public()["round"]["state"], "cancelled")
        self.assertFalse(self.pool.writes or self.pool.probes)

    def test_user_selected_account_returns_error(self):
        with patch.object(self.pool, "account", side_effect=subapi.ReadUnavailable("读取超时")):
            with self.assertRaises(subapi.ReadUnavailable):
                self.m.cycle("sample", 2)
        self.assertFalse(self.skip_ids() or self.pool.writes or self.pool.probes)

    def test_admin_failure_is_not_an_account_skip(self):
        with patch.object(self.pool, "account", side_effect=subapi.RemoteError(403, management=True)):
            with self.assertRaises(subapi.RemoteError):
                self.m.cycle("tick")
        self.assertFalse(self.skip_ids() or self.pool.writes or self.pool.probes)

    def test_cleanup_precondition_failure_requires_manual_check(self):
        write = self.pool.replace_groups
        def fail_cleanup(aid, before, after, *, cleanup=False):
            if cleanup:
                raise subapi.BeforeWriteReadUnavailable("清理前读取超时")
            return write(aid, before, after)

        with patch.object(self.pool, "replace_groups", fail_cleanup):
            with self.assertRaisesRegex(subapi.Problem, "待核查"):
                self.m.cycle("tick")
        self.assertFalse(self.skip_ids())
        self.assertEqual(self.pool.probes, [(1, 13)])
        self.assertEqual(self.public()["bindings"][0]["stage"], "check")
        self.assertFalse(self.public()["policy"]["enabled"])

    def test_attachment_write_ambiguity_keeps_journal(self):
        write = self.pool.replace_groups
        def lost_ack(aid, before, after, *, cleanup=False):
            write(aid, before, after)
            raise subapi.ReadUnavailable("写入后确认失败")

        with patch.object(self.pool, "replace_groups", lost_ack):
            with self.assertRaisesRegex(subapi.Problem, "待核查"):
                self.m.cycle("tick")
        self.assertFalse(self.skip_ids() or self.pool.probes)
        self.assertEqual(self.public()["bindings"][0]["stage"], "check")
        self.assertFalse(self.public()["policy"]["enabled"])

    def test_skipped_preflight_can_reuse_last_unspent_request(self):
        self.m.configure(dict(self.config, budget=1))
        read = self.pool.account
        def fail_first(aid):
            if aid == 1:
                raise subapi.ReadUnavailable("连接超时")
            return read(aid)

        with patch.object(self.pool, "account", fail_first):
            self.m.cycle("tick")
        self.assertEqual(self.skip_ids(), [1])
        self.assertEqual(self.samples(), [2])
        self.assertEqual(self.db.spent(self.sid), 1)
        self.assertEqual(self.public()["round"]["planned"], 1)
        self.assertFalse(self.public()["bindings"])

    def test_replacement_never_crosses_active_priority_tier(self):
        self.m.configure(dict(self.config, budget=1, priority_mode="active"))
        with patch.object(self.pool, "account", side_effect=subapi.ReadUnavailable("连接超时")):
            with self.assertRaises(subapi.ReadUnavailable):
                self.m.cycle("tick")
        self.assertCountEqual(self.skip_ids(), [1, 2])
        self.assertFalse(self.pool.writes or self.pool.probes)

    def test_busy_group_stops_without_trying_replacement(self):
        with patch.object(self.pool, "accounts", return_value=[{"id": 77}]):
            with self.assertRaisesRegex(subapi.Problem, "已被占用"):
                self.m.cycle("tick")
        self.assertFalse(self.skip_ids() or self.pool.writes or self.pool.probes)
