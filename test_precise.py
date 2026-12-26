"""Targeted probes on a synthetic Sub2API. All data lives in a temporary directory."""
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

import app
from monitor import Store, Monitor, DEFAULT, encode, now
from subapi import AccountUnavailable, Client, Problem, RemoteError, parse_account
from test_pulse import Fake


class Pool(Fake):
    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()
        self.writes, self.probes, self.unavailable = [], [], set()
        self.syncpoint = self.after_probe = None

    def snapshot(self):
        s = super().snapshot()
        s["groups"].append(dict(s["groups"][0], id=14, name="alternate"))
        for a in s["accounts"]:
            a["ready"] = a["id"] not in self.unavailable
            a["priority"] = 2 if a["id"] == 3 else 1
        return s

    def account(self, aid):
        return next(a for a in self.snapshot()["accounts"] if a["id"] == aid)

    def accounts(self, gid):
        return [a for a in self.snapshot()["accounts"] if gid in a["groups"]]

    def replace_groups(self, aid, before, after, *, cleanup=False):
        with self.lock:
            if sorted(self.groups[aid]) != sorted(before):
                raise Problem("edited")
            if aid in self.unavailable and not cleanup:
                raise Problem("not ready")
            self.writes.append((aid, after[:], cleanup))
            self.groups[aid] = after[:]

    def detect(self, key, model, group, expected=None, custom_prompt="", *, question=None):
        assert key == {11: "prod-only", 13: "review-only", 14: "second-only"}[group]
        assert [a["id"] for a in self.accounts(group)] == [expected]
        with self.lock:
            self.probes.append((expected, group))
            n = len(self.probes)
        if self.syncpoint and n <= 2:
            self.syncpoint.wait(timeout=5)
        if self.after_probe:
            self.after_probe(expected)
        return dict(aid=expected, score=self.score, detail="ok", ms=120,
                    rid=f"request-{n}", reported=model)

    def ask(self, key, model, group, expected, prompt):
        return dict(self.detect(key, model, group, expected), text="answer")


def identify(model, ask):
    aid = None
    for i in range(3):
        aid = ask(f"question {i}", aid)["aid"]
    return aid, "verified"


class PreciseTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.enterContext(patch.dict(os.environ, {"PULSE_PASSWORD": "", "PULSE_KEY": ""}))
        self.enterContext(patch("precise.time.sleep"))
        self.enterContext(patch("subapi.request", side_effect=AssertionError("no network")))
        self.pool = Pool()
        self.db = Store(self.folder)
        legacy = dict(DEFAULT, main=11, hold=12, review=13, model="model")
        for k in ("slots", "mode", "temporary"):
            del legacy[k]
        self.sid = self.db.execute("INSERT INTO sites(name,url,auth,secret,snapshot,policy) VALUES(?,?,?,?,?,?)",
            "Mock", "https://example.org", "key",
            self.db.seal(dict(primary="prod-only", secondary="review-only", admin="admin-only")),
            encode(self.pool.snapshot()), encode(legacy))
        self.config = dict(legacy, mode="precise", temporary=True, slots=[13], enabled=True,
                           priority_mode="all")
        self.m = Monitor(self.db, self.sid, self.pool)
        self.assertEqual(self.m.p["mode"], "random")
        self.m.configure(self.config)

    def public(self):
        return self.db.public(self.sid)

    def samples(self):
        return [l["aid"] for l in reversed(self.public()["logs"]) if l["kind"] == "sample"]

    def test_single_shared_account_keeps_order_and_membership(self):
        self.pool.groups[2] = [20, 11]
        self.m.cycle("sample", 2)
        self.assertEqual(self.pool.writes, [(2, [20, 11, 13], False), (2, [20, 11], True)])
        self.assertEqual(self.samples(), [2])
        self.assertEqual(self.public()["bindings"], [])
        self.assertEqual(self.db.spent(self.sid), 1)
        for secret in ("admin-only", "prod-only", "review-only"):
            self.assertNotIn(secret, encode(self.public()))

    def test_only_rounds_filter_by_active_priority(self):
        self.m.configure(dict(self.config, priority_mode="active"))
        self.m.cycle("sample")
        self.assertEqual(self.samples(), [1, 2])
        self.assertEqual(self.db.spent(self.sid), 2)
        self.m.cycle("sample", 3)
        self.assertEqual(self.samples(), [1, 2, 3])
        self.assertEqual(self.db.spent(self.sid), 3)
        self.m.cycle("tick")
        self.assertEqual(self.samples(), [1, 2, 3, 1, 2])
        self.pool.unavailable.update({1, 2})
        self.m.cycle("tick")
        self.assertEqual(self.samples(), [1, 2, 3, 1, 2, 3])

    def test_limits_precede_priority_and_expiry_reactivates_first_tier(self):
        self.m.configure(dict(self.config, priority_mode="active"))
        snapshot = self.pool.snapshot
        deadline = now() + 600
        def live():
            s = snapshot()
            for a in s["accounts"]:
                row = dict(a, status="active", schedulable=True, group_ids=a["groups"])
                if a["id"] == 1:
                    row["rate_limit_reset_at"] = deadline
                if a["id"] == 2:
                    row["extra"] = {"codex_5h_used_percent":100, "codex_5h_reset_at":deadline}
                a.update(parse_account(row, "model"))
            return s
        with patch.object(self.pool, "snapshot", live):
            self.m.cycle("tick")
            self.assertEqual(self.samples(), [3])
            self.assertEqual([w[0] for w in self.pool.writes], [3,3])
            with self.assertRaisesRegex(Problem, "限流"):
                self.m.cycle("sample", 1)
            with self.assertRaisesRegex(Problem, "额度"):
                self.m.cycle("fingerprint", 2)
            self.assertEqual(self.db.spent(self.sid), 1)
            deadline = now()-1
            self.m.cycle("tick")
        self.assertEqual(self.samples(), [3,1,2])

    def test_all_unavailable_skips_and_reschedules_without_spending(self):
        self.pool.unavailable.update({1,2,3})
        for mode in ("precise","random"):
            self.m.configure(dict(self.config,mode=mode))
            self.db.execute("UPDATE sites SET due=0")
            self.m.cycle("tick")
            s = self.public()
            self.assertEqual(s["logs"][0]["kind"], "skip")
            self.assertTrue(s["policy"]["enabled"])
            self.assertGreater(s["due"], now())
            if mode == "precise":
                self.assertEqual(s["round"]["state"], "skipped")
            else:
                self.m.cycle("fingerprint")
        self.assertEqual(self.db.spent(self.sid), 0)
        self.assertFalse(self.pool.writes or self.pool.probes)

    def test_mid_round_429_continues_only_after_cleanup(self):
        def rate_limit(aid):
            if aid == 1:
                raise RemoteError(429)
        self.pool.after_probe = rate_limit
        self.m.cycle("tick")
        self.assertEqual(self.samples(), [2,3])
        self.assertEqual(self.pool.groups, Fake().groups)
        self.assertEqual(self.pool.writes[1], (1,[11],True))
        self.assertEqual(self.db.spent(self.sid), 3)
        self.assertEqual(self.public()["round"]["state"], "partial")
        self.assertEqual(self.public()["round"]["failed"], 0)
        self.assertFalse(self.public()["bindings"])
        self.assertEqual([l["aid"] for l in self.public()["logs"] if l["kind"]=="skip"],[1])

    def test_management_429_is_not_an_account_limit(self):
        with patch.object(self.pool,"detect",side_effect=RemoteError(429,management=True)):
            with self.assertRaises(RemoteError):
                self.m.cycle("tick")
        self.assertEqual(self.pool.groups,Fake().groups)
        self.assertEqual(self.db.spent(self.sid),1)
        self.assertEqual(self.public()["round"]["state"],"failed")

    def test_new_limit_before_write_or_after_binding_does_not_abort_peers(self):
        write = self.pool.replace_groups
        def changed(aid,before,after,*,cleanup=False):
            if aid==1:
                raise AccountUnavailable("账号限流")
            write(aid,before,after,cleanup=cleanup)
            if aid==2:
                self.pool.unavailable.add(aid)
        with patch.object(self.pool,"replace_groups",changed):
            self.m.cycle("tick")
        self.assertEqual(self.samples(),[3])
        self.assertEqual(self.db.spent(self.sid),1)
        self.assertFalse(self.public()["bindings"])
        self.assertEqual(self.pool.groups,Fake().groups)
        self.assertEqual([w[0] for w in self.pool.writes],[2,2,3,3])

    def test_due_limited_review_stays_in_hold_and_next_ready_runs(self):
        self.pool.groups[1]=self.pool.groups[2]=[12]
        self.pool.unavailable.add(1)
        self.m.p.update(auto=True,verified=True)
        for aid in (1,2):
            self.db.execute("INSERT INTO holds VALUES(?,?,11,'hold',0,1)", self.sid, aid)
        self.pool.score=100
        self.m.cycle("tick")
        self.assertEqual(self.pool.groups, {1:[12], 2:[11], 3:[11]})
        self.assertEqual(self.pool.probes,[(2,13)])
        hold, = self.m.stage_rows()
        self.assertEqual((hold["aid"],hold["stage"],hold["passed"]), (1,"hold",1))
        self.assertGreater(hold["due"],now())
        self.assertFalse([l for l in self.public()["logs"] if l["kind"]=="intent" and l["aid"]==1])

    def test_review_new_limit_after_move_returns_without_sampling(self):
        self.pool.groups[1]=[12]
        self.m.p.update(auto=True,verified=True)
        self.db.execute("INSERT INTO holds VALUES(?,1,11,'hold',0,1)",self.sid)
        change=self.pool.change_group
        def limited(aid, source, target, **kw):
            change(aid,source,target,**kw)
            if target==13:
                self.pool.unavailable.add(1)
            else:
                self.assertTrue(kw.get("returning"))
        with patch.object(self.pool,"change_group",limited):
            self.m.cycle("tick")
        self.assertEqual(self.pool.groups[1],[12])
        self.assertEqual(self.db.spent(self.sid),0)
        hold, = self.m.stage_rows()
        self.assertEqual((hold["stage"],hold["passed"]), ("hold",1))
        self.assertGreater(hold["due"],now())

    def test_random_single_uses_only_confirmed_group_and_preserves_schedule(self):
        self.m.configure(dict(self.config, mode="random", priority_mode="active"))
        before = self.public()
        self.m.cycle("sample", 3, confirmed_group=13)
        self.assertEqual(self.pool.probes, [(3,13)])
        self.assertEqual(self.pool.writes, [(3,[11,13],False),(3,[11],True)])
        self.assertEqual(self.samples(), [3])
        self.assertEqual(self.pool.groups, Fake().groups)
        after = self.public()
        self.assertEqual(after["bindings"], [])
        self.assertEqual(after["due"], before["due"])
        self.assertEqual(after["policy"], before["policy"])
        with self.assertRaises(Problem):
            self.m.cycle("sample", 3)
        self.assertEqual(self.db.spent(self.sid), 1)

    def test_no_random_routing_on_stale_or_unsafe_target(self):
        self.m.configure(dict(self.config, mode="random", priority_mode="active"))
        for group in (None, 14, 11, True, "13"):
            with self.subTest(group=group), self.assertRaises(Problem):
                self.m.cycle("sample", 3, confirmed_group=group)
        self.pool.unavailable.add(3)
        with self.assertRaises(Problem):
            self.m.cycle("sample", 3, confirmed_group=13)
        self.pool.unavailable.clear()
        self.pool.groups[1].append(13)
        with self.assertRaises(Problem):
            self.m.cycle("sample", 3, confirmed_group=13)
        self.pool.groups[1].remove(13)
        self.db.execute("INSERT INTO spend VALUES(?,?)", self.sid, now())
        self.m.p["budget"]=1
        with self.assertRaisesRegex(Problem, "预算"):
            self.m.cycle("sample", 3, confirmed_group=13)
        self.assertFalse(self.pool.writes)
        self.assertFalse(self.pool.probes)

    def test_manual_random_detaches_on_mismatch(self):
        self.m.configure(dict(self.config, mode="random"))
        with patch.object(self.pool, "detect", return_value={"aid":1}), self.assertRaises(Problem):
            self.m.cycle("sample", 3, confirmed_group=13)
        self.assertFalse(self.samples())
        self.assertEqual(self.pool.groups, Fake().groups)
        self.assertFalse(self.public()["bindings"])

    def test_all_priority_mode_can_check_reserve_accounts(self):
        self.m.configure(dict(self.config, priority_mode="all"))
        self.m.cycle("sample", 3)
        self.assertEqual(self.samples(), [3])
        self.assertEqual(self.db.spent(self.sid), 1)

    def test_denies_unapproved_slots_and_mixed_keys(self):
        for bad in [dict(temporary=False), dict(slots=[]), dict(slots=[13, 13]),
                    dict(slots=[11]), dict(slots=[12]), dict(slots=[True]), dict(slots=[14]),
                    *[dict(slots=[13, 14], slotKeys={"14": k})
                      for k in ("admin-only", "prod-only", "review-only")]]:
            with self.subTest(bad=bad), self.assertRaises(Problem):
                Monitor(self.db, self.sid, self.pool).configure(dict(self.config, **bad))
        self.assertFalse(self.pool.writes)

    def test_visible_priorities_and_fallback_block_writes(self):
        account = dict(self.pool.account(2), priorities={11: 50})
        with patch.object(self.pool, "account", return_value=account):
            with self.assertRaisesRegex(Problem, "优先级"):
                self.m.cycle("sample", 2)
        s = self.pool.snapshot()
        next(g for g in s["groups"] if g["id"] == 13)["fallback"] = True
        with patch.object(self.pool, "snapshot", return_value=s):
            with self.assertRaisesRegex(Problem, "回退"):
                self.m.cycle("sample", 2)
            with self.assertRaisesRegex(Problem, "回退"):
                self.m.configure(self.config)
        self.assertFalse(self.pool.writes)
        self.assertFalse(self.public()["bindings"])
        self.assertEqual(0, self.db.spent(self.sid))

    def test_adapter_preserves_detail_order_and_rejects_priority_edits(self):
        c = Client("https://example.org", {"admin":"mock"}, None)
        row = dict(id=2, group_ids=[20, 11], status="active", schedulable=True,
                   account_groups=[dict(group_id=20,priority=1),dict(group_id=11,priority=2)])
        bound = dict(row,group_ids=[20,11,13])
        with patch.object(c, "admin", side_effect=[row,{},bound]) as request:
            c.replace_groups(2,[20,11],[20,11,13])
            self.assertEqual(request.call_args_list[1].args[1], {"group_ids":[20,11,13]})
        bound["account_groups"][0]["priority"] = 4
        with patch.object(c, "admin", return_value=bound) as request:
            with self.assertRaisesRegex(Problem, "优先级"):
                c.replace_groups(2,[20,11,13],[20,11],cleanup=True)
            self.assertEqual(1,request.call_count)

    def test_rotation_persists_over_restart(self):
        self.m.configure(dict(self.config, budget=2))
        self.m.cycle("tick")
        self.assertEqual(self.samples(), [1, 2])
        self.assertEqual(self.public()["round"]["state"], "partial")
        with self.assertRaises(Problem):
            self.m.cycle("tick")
        self.db.execute("UPDATE spend SET ts=0")
        Monitor(Store(self.folder), self.sid, self.pool).cycle("tick")
        self.assertEqual(self.samples(), [1, 2, 3, 1])
        self.assertEqual(self.db.spent(self.sid), 2)

    def test_parallel_groups_never_share_a_target(self):
        self.m.configure(dict(self.config, slots=[13, 14], slotKeys={"14": "second-only"}))
        self.pool.syncpoint = threading.Barrier(2)
        self.m.cycle("sample")
        self.assertEqual({g for _, g in self.pool.probes[:2]}, {13, 14})
        self.assertCountEqual(self.samples(), [1, 2, 3])
        self.assertEqual(self.pool.groups, Fake().groups)
        self.assertEqual(self.public()["round"]["done"], 3)
        self.assertNotIn("second-only", encode(self.public()))

    def test_busy_or_unavailable_accounts_never_probed(self):
        self.pool.groups[3] = [13]
        with self.assertRaises(Problem):
            self.m.cycle("sample", 2)
        self.pool.groups[3] = [11, 12]
        self.pool.unavailable.add(1)
        for aid in (1, 3, 9):
            with self.assertRaises(Problem):
                self.m.cycle("sample", aid)
        self.assertFalse(self.pool.writes)
        self.m.cycle("sample")
        self.assertEqual(self.samples(), [2])

    def test_mismatch_and_rate_limit_detach_without_scoring(self):
        with patch.object(self.pool, "detect", side_effect=[{"aid": 3}, RemoteError(429)]):
            with self.assertRaises(Problem):
                self.m.cycle("sample", 1)
            with self.assertRaises(RemoteError):
                self.m.cycle("sample", 1)
        self.assertEqual(self.db.spent(self.sid), 2)
        self.assertEqual(self.pool.groups, Fake().groups)
        self.assertFalse(self.samples())
        self.assertFalse(self.public()["bindings"])

    def test_user_edit_kept_and_cleanup_blocked(self):
        self.pool.after_probe = lambda aid: self.pool.groups[aid].append(20)
        with self.assertRaises(Problem):
            self.m.cycle("sample", 2)
        self.assertEqual(self.pool.groups[2], [11, 13, 20])
        self.assertFalse(self.public()["policy"]["enabled"])
        self.assertFalse(self.samples())
        self.assertEqual(self.public()["bindings"][0]["stage"], "check")
        with self.assertRaises(Problem):
            self.m.cycle("cleanup")
        self.pool.groups[2].remove(13)
        self.m.cycle("cleanup")
        self.assertFalse(self.public()["bindings"])
        self.assertEqual(self.pool.groups[2], [11, 20])

    def test_restart_releases_only_confirmed_binding_once(self):
        self.db.execute("INSERT INTO bindings VALUES(?,2,13,'[11]','bound',?)", self.sid, now())
        self.db.execute("INSERT INTO rounds(site,state) VALUES(?,'running')", self.sid)
        self.pool.groups[2] = [11, 13]
        self.pool.unavailable.add(2)
        m = Monitor(Store(self.folder), self.sid, self.pool)
        self.assertFalse(m.p["enabled"])
        self.assertEqual(self.public()["round"]["state"], "interrupted")
        m.cycle("startup")
        self.assertEqual(self.pool.groups, Fake().groups)
        self.assertFalse(self.public()["bindings"])
        m.configure(self.config)
        self.assertTrue(Store(self.folder).site(self.sid)["policy"]["enabled"])

    def test_uncertain_write_requires_explicit_cleanup(self):
        self.db.execute("INSERT INTO bindings VALUES(?,1,13,'[11]','attaching',?)", self.sid, now())
        self.pool.groups[1] = [11, 13]
        m = Monitor(Store(self.folder), self.sid, self.pool)
        with self.assertRaises(Problem):
            m.cycle("startup")
        self.assertEqual(self.pool.groups[1], [11, 13])
        m.cycle("cleanup")
        self.assertEqual(self.pool.groups[1], [11])

    def test_cancel_stops_dispatch_but_releases_in_flight(self):
        self.pool.after_probe = lambda _: self.db.execute("UPDATE rounds SET cancel=1")
        self.m.cycle("sample")
        self.assertEqual(self.samples(), [1])
        self.assertEqual(self.pool.groups, Fake().groups)
        self.assertEqual(self.public()["round"]["state"], "cancelled")

    def test_auto_only_after_release(self):
        self.m.cycle("sample", 2)
        self.m.configure(dict(self.config, auto=True, verified=True))
        for _ in range(3):
            self.m.cycle("sample", 2)
        self.assertEqual(self.pool.groups[2], [12])
        self.assertEqual(self.pool.writes[-1], (2, [11], True))
        self.assertFalse(self.public()["bindings"])
        self.pool.score = 100
        for _ in range(2):
            self.db.execute("UPDATE holds SET due=0")
            self.m.cycle("tick")
        self.assertEqual(self.pool.groups[2], [11])
        self.assertFalse(self.m.stage_rows())

    @patch("fingerprint.identify", identify)
    def test_fingerprint_uses_one_binding_and_three_probes(self):
        self.m.configure(dict(self.config, priority_mode="active"))
        self.m.cycle("fingerprint", 3)
        self.assertEqual(self.pool.probes, [(3, 13)] * 3)
        self.assertEqual(len(self.pool.writes), 2)
        self.assertEqual(self.pool.groups, Fake().groups)
        self.assertEqual(self.db.spent(self.sid), 3)
        self.assertFalse(self.samples())
        self.assertEqual([l["aid"] for l in self.public()["logs"] if l["kind"] == "fingerprint"], [3])

    @patch("fingerprint.identify", identify)
    def test_fingerprint_rechecks_before_next_probe(self):
        self.pool.after_probe = lambda _: self.pool.groups[2].append(13)
        with self.assertRaises(Problem):
            self.m.cycle("fingerprint", 1)
        self.assertEqual(self.db.spent(self.sid), 1)
        self.assertEqual(self.pool.groups[1], [11])
        self.assertEqual(self.pool.groups[2], [11, 13])
        self.assertFalse(any(l["kind"] == "fingerprint" for l in self.public()["logs"]))

    def test_reject_bad_target_and_stale_policy(self):
        web = app.create_app(self.folder).test_client()
        web.post("/api/auth/setup",json={"username":"owner","password":"123456"},headers={"X-Pulse":"1","Origin":"http://localhost"})
        def run(body):
            return web.post(f"/api/{self.sid}/run", json=body, headers={"X-Pulse":"1", "Origin":"http://localhost"})
        for body in [dict(mode="sync", aid=1), dict(mode="fingerprint"),
                     dict(mode="sample", strategy="random"), dict(mode="sample"),
                     *[dict(mode="sample", aid=i) for i in (None, -1, "2", False, 0)]]:
            self.assertEqual(run(body).status_code, 400)
        self.m.configure(dict(self.config, mode="random"))
        for body in [dict(mode="sample", aid=3, strategy="random"),
                     dict(mode="sample", aid=3, strategy="random", confirmed_group=14),
                     dict(mode="sample", strategy="random", confirmed_group=13),
                     dict(mode="sample", aid=3, strategy="precise", confirmed_group=13),
                     dict(mode="fingerprint", aid=3, strategy="random", confirmed_group=13)]:
            self.assertEqual(run(body).status_code, 400)
        self.pool.groups={2:[11]}
        self.m.sync()
        self.m.cycle("sample", 2)
        self.assertEqual(self.pool.probes[-1], (2, 11))

    def test_client_refuses_unfiltered_accounts(self):
        c = Client("https://example.org", {"admin":"mock"}, None)
        with patch.object(c, "admin", return_value={"items":[{"id":2,"group_ids":[11]}], "pages":1}) as call:
            with self.assertRaises(Problem):
                c.accounts(13)
            self.assertIn("&group=13", call.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
