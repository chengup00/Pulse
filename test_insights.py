"""End-to-end synthetic patrols. These tests cannot call an upstream endpoint."""
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import app
import insights
from monitor import Store, Monitor, DEFAULT, encode
from subapi import Problem, ProbeUnavailable, RemoteError, challenge
from test_precise import Pool, identify


class Synthetic(Pool):
    def __init__(self):
        super().__init__()
        self.questions = []
        self.scores = {}
        self.efforts = {}
        self.score = 100
        self.traffic = []

    def admin(self, path):
        assert path.startswith('usage?')
        return {'items': self.traffic}

    def detect(self,key,model,group,expected=None,custom_prompt="",*,question=None):
        res = super().detect(key,model,group,expected,custom_prompt)
        self.questions.append((expected, question))
        res.update(prompt=custom_prompt or (question[0] if question else "manual"), answer="test",
                   meta={"upstream_reasoning_effort":self.efforts.get(expected,"medium")})
        res["score"] = None if custom_prompt else self.scores.get(expected,100)
        return res


class Workflows(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"PULSE_PASSWORD":"","PULSE_KEY":""}))
        self.enterContext(patch("subapi.request", side_effect=AssertionError("no network")))
        self.enterContext(patch("time.sleep"))
        self.t = 1820000000
        self.enterContext(patch("time.time",side_effect=lambda:self.t))
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Store(folder.name)
        self.pool = Synthetic()
        self.policy = dict(DEFAULT, mode="precise", slots=[13], temporary=True, enabled=True,
                           model="model", main=11, hold=12, review=13, priority_mode="all")
        self.sid = self.db.execute("INSERT INTO sites(name,url,auth,secret,snapshot,policy,due) VALUES(?,?,?,?,?,?,?)",
               "demo","https://example.org","key",self.db.seal(dict(primary="prod-only",secondary="review-only",
               slot_keys={"13":"review-only"})), encode(self.pool.snapshot()), encode(self.policy),self.t)
        self.m=Monitor(self.db,self.sid,self.pool)

    def state(self):
        return self.db.public(self.sid)

    def jobs(self):
        return self.db.rows("SELECT * FROM followups WHERE site=?",self.sid)

    def run_due(self, after=60):
        self.t+=after
        row,=app.due_jobs(self.db,self.t)
        self.assertEqual(row["id"], self.sid)
        self.assertLessEqual(row["next_check"],self.t)
        self.assertLessEqual(row["next_check"],row["due"])
        self.m = Monitor(self.db,self.sid,self.pool)
        self.m.cycle("followup")

    def test_same_round_peer_median_routes_and_cooldown(self):
        self.pool.efforts[3]="low"
        self.pool.scores[1]=75
        self.m.cycle("tick")
        s=self.state()
        self.assertEqual(len(set(q[0] for _,q in self.pool.questions)),1)
        self.assertEqual(s["quality"][1]["peer_score"],100)
        self.assertEqual(s["quality"][3]["peers"],0)
        self.assertEqual(s["quality"][1]["stage"],"quick")
        self.assertEqual(s["quality"][2]["stage"],"")
        self.assertEqual(app.due_jobs(self.db,self.t+59),[])
        self.pool.scores[1]=100
        self.run_due()
        self.assertFalse(self.jobs())
        self.assertNotEqual(self.pool.questions[-1][1][0], self.pool.questions[0][1][0])
        self.assertEqual(self.state()["due"],s["due"])
        self.assertEqual(self.state()["quality"][1]["n"],1)
        self.assertEqual(len(self.pool.probes),4)
        self.pool.scores[1]=50
        self.m.cycle("tick")
        self.assertFalse(self.jobs())

    def test_baseline_ignores_old_templates_route_changes_and_expired_scores(self):
        self.pool.unavailable={2,3}
        for _ in range(6):
            self.db.log(self.sid,'sample','legacy',1,score=25,model='model')
        self.m.cycle("tick")
        self.assertEqual(self.state()["quality"][1]["n"],1)
        template=self.db.execute("INSERT INTO templates(site,name,prompt,created,updated) VALUES(?,?,?,?,?)",
                                 self.sid,"name",self.db.seal_text("custom"),self.t,self.t)
        self.m.cycle("sample",1,template_id=template)
        for _ in range(4):
            self.m.cycle("tick")
        self.assertEqual(self.state()["quality"][1]["baseline"],100)
        self.pool.scores[1]=75
        self.m.cycle("tick")
        log=next(l for l in self.state()["logs"] if l["kind"]=="sample")
        self.assertEqual(log["meta"]["baseline"],100)
        self.assertEqual(log["meta"]["n"],5)
        self.assertIn("历史",self.jobs()[0]["reason"])
        self.pool.efforts[1]="high"
        self.pool.scores[1]=100
        self.m.cycle("sample",1)
        self.assertEqual(self.state()["quality"][1]["n"],1)
        self.t+=insights.WINDOW+10
        self.assertEqual(self.state()["quality"][1]["n"],0)
        self.assertIsNone(insights.take_due(self.m,self.t))

    def test_manual_does_not_schedule_and_new_policy_invalidates(self):
        self.pool.scores[2]=25
        self.m.cycle("sample",2)
        self.m.cycle("sample")
        self.assertFalse(self.jobs())
        self.m.cycle("tick")
        self.assertTrue(self.jobs())
        self.m.configure(dict(self.policy,reasoning_effort="high"))
        self.assertFalse(self.jobs())
        self.assertFalse(self.state()["quality"])
        self.assertEqual(self.pool.reasoning_effort,"high")
        with self.assertRaises(Problem):
            self.m.configure(dict(self.policy,reasoning_effort="invalid"))
        with self.assertRaises(Problem):
            self.m.configure(dict(self.policy,rapid="false"))
        self.m.configure(dict(self.policy,rapid=False))
        self.m.cycle("tick")
        self.assertFalse(self.jobs())

    def test_success_supersedes_pending_quality_but_not_passive(self):
        self.pool.scores[1]=25
        self.m.cycle("tick")
        insights.enqueue(self.m,2,"route changed",self.t,"passive")
        self.assertEqual(len(self.jobs()),2)
        self.pool.scores[1]=100
        self.m.cycle("tick")
        self.assertEqual([job["aid"] for job in self.jobs()],[2])

    def test_quick_uses_history_before_the_drop(self):
        self.pool.unavailable={2,3}
        for _ in range(5):
            self.m.cycle("tick")
            self.t+=300
        self.pool.scores[1]=75
        self.m.cycle("tick")
        self.run_due()
        self.assertEqual(self.jobs()[0]["stage"],"deep")
        log=next(l for l in self.state()["logs"] if l["kind"]=="sample")
        self.assertEqual(log["meta"]["baseline"],100)

    def test_cancelled_round_and_changed_effort_cannot_build_a_low_streak(self):
        self.m.cycle("sample",2)
        self.m.configure(dict(self.policy,auto=True,verified=True))
        self.pool.scores[1]=40
        self.pool.after_probe=lambda _: self.db.execute("UPDATE rounds SET cancel=1")
        self.m.cycle("sample",1)
        self.pool.after_probe=None
        for level in ["medium","medium","high","high"]:
            self.pool.efforts[1]=level
            self.m.cycle("sample",1)
            self.assertFalse(self.m.stage_rows())
        self.m.cycle("sample",1)
        self.assertEqual(self.pool.groups[1],[12])

    def test_model_mismatch_is_diagnostic_only(self):
        real=self.pool.detect
        def mismatch(*args,**kwargs):
            result=real(*args,**kwargs)
            result["meta"]["upstream_model_mismatch"]=True
            return result
        self.pool.scores[1]=25
        with patch.object(self.pool,"detect",side_effect=mismatch):
            self.m.cycle("tick")
        self.assertFalse(self.state()["quality"] or self.jobs())
        self.assertTrue(all(l["score"] is None for l in self.state()["logs"]))

    def test_optional_local_fingerprint_failure_keeps_scored_deep_result(self):
        from fingerprint import FingerprintUnavailable
        self.m.configure(dict(self.policy,auto_fingerprint=True))
        self.pool.scores[1]=25
        self.m.cycle("tick")
        self.run_due()
        with patch("fingerprint.identify",side_effect=FingerprintUnavailable("offline")):
            self.run_due()
        self.assertEqual(self.state()["spent"],5)
        log=next(l for l in self.state()["logs"] if l["kind"]=="sample")
        self.assertEqual(log["meta"]["stage"],"deep")
        self.assertTrue(log["meta"]["confirmed"])
        self.assertFalse(self.state()["bindings"])

    def test_fingerprint_attribution_failure_aborts_migration(self):
        self.m.cycle("sample",2)
        self.m.configure(dict(self.policy,auto_fingerprint=True,auto=True,verified=True))
        self.pool.scores[1]=25
        self.m.cycle("tick")
        self.run_due()
        with patch("fingerprint.identify",side_effect=Problem("wrong group")):
            with self.assertRaisesRegex(Problem,"wrong group"):
                self.run_due()
        self.assertEqual(self.pool.groups,Pool().groups)
        self.assertFalse(self.m.stage_rows() or self.state()["bindings"])
        self.assertEqual(self.state()["round"]["state"],"failed")

    def test_followup_transport_timeout_is_not_retried_after_detach(self):
        self.pool.scores[1]=25
        self.m.cycle("tick")
        with patch.object(self.pool,"detect",side_effect=ProbeUnavailable("timeout")):
            self.run_due()
        self.assertEqual(self.state()["round"]["state"],"skipped")
        self.assertFalse(self.jobs() or self.state()["bindings"])
        self.assertEqual(self.pool.groups,Pool().groups)

    def test_deep_precedes_migration_even_if_an_extra_low_sample_arrives(self):
        self.m.cycle("sample",2)
        self.m.configure(dict(self.policy,auto=True,verified=True))
        self.pool.scores[1]=25
        self.m.cycle("tick")
        self.m.cycle("sample",1)
        self.run_due()
        self.assertEqual(self.jobs()[0]["stage"],"deep")
        self.assertFalse(self.m.stage_rows())
        self.pool.scores[1]=100
        self.run_due()
        self.assertEqual(self.pool.groups,Pool().groups)
        self.assertFalse(self.jobs() or self.m.stage_rows())

    def test_compare_medians_and_exclude_target(self):
        from statistics import median
        for values in ([5], [25,95], [0,15,100,0], [35,25,35,100,90]):
            for r,n,peer in insights._peers([dict(score=x) for x in values]):
                rest=list(values)
                rest.remove(r["score"])
                self.assertEqual(n,len(rest))
                self.assertEqual(peer, median(rest) if rest else None)

    def test_deep_confirmation_fingerprint_and_group_safety(self):
        self.m.configure(dict(self.policy,auto_fingerprint=True))
        self.m.cycle("sample",2)
        self.m.configure(dict(self.policy,auto_fingerprint=True,auto=True,verified=True))
        self.pool.scores[1]=40
        self.m.cycle("tick")
        self.assertFalse(self.m.stage_rows())
        self.run_due()
        self.assertEqual(self.jobs()[0]["stage"],"deep")
        self.assertFalse(self.m.stage_rows())
        with patch("fingerprint.identify", identify), patch("subapi.challenge",wraps=challenge) as make:
            self.run_due()
            make.assert_called_once_with(deep=True)
        self.assertEqual(self.pool.groups[1],[12])
        self.assertEqual(self.m.stage_rows()[0]["stage"],"hold")
        self.assertFalse(self.state()["bindings"] or self.jobs())
        logs=list(reversed(self.state()["logs"]))
        self.assertEqual(len([l for l in logs if l["kind"]=="probe"]),3)
        self.assertEqual(self.state()["spent"],9)
        self.assertEqual([l["meta"]["stage"] for l in logs if l["kind"]=="sample" and l["aid"]==1],
                         ["standard","quick","deep"])
        self.assertLess(max(l["id"] for l in logs if l["kind"]=="detach"),
                        min(l["id"] for l in logs if l["kind"]=="move"))

    def test_fingerprint_budget_guard_stops_before_first_probe(self):
        self.m.configure(dict(self.policy,auto_fingerprint=True,budget=7))
        self.pool.scores[1]=25
        self.m.cycle("tick")
        self.run_due()
        with patch("fingerprint.identify") as identify_mock:
            self.run_due()
            identify_mock.assert_not_called()
        self.assertEqual(self.state()["spent"],5)
        self.assertTrue(any(l["kind"]=="skip" and "预算" in l["detail"] for l in self.state()["logs"]))
        self.assertEqual(self.pool.groups,Pool().groups)
        self.assertFalse(self.jobs())

    def test_followup_unavailable_guard_and_budget_release(self):
        self.m.configure(dict(self.policy,budget=3))
        self.pool.scores[1]=25
        self.m.cycle("tick")
        self.assertFalse(app.due_jobs(self.db,self.t+65))
        self.db.execute("UPDATE spend SET ts=0")
        self.pool.unavailable.add(1)
        self.run_due()
        self.assertEqual(len(self.pool.writes),6)
        self.assertFalse(self.jobs())
        self.assertEqual(self.state()["spent"],0)

    def test_circuit_uses_same_round_before_any_moves(self):
        self.m.cycle("sample",2)
        self.m.configure(dict(self.policy,auto=True,verified=True))
        self.pool.scores.update({1:35,2:40})
        self.m.cycle("tick")
        self.assertEqual(self.state()["policy"]["circuit_until"],self.t+1800)
        self.assertFalse(self.jobs() or self.m.stage_rows())
        self.assertEqual(self.pool.groups,Pool().groups)

    def test_passive_learning_recheck_ignores_shared_and_disabled(self):
        def traffic(uid,effort):
            return dict(id=uid,account_id=2,group_id=11,model="model",reasoning_effort="high",
                        upstream_reasoning_effort=effort,request_id=f"external-{uid}",created_at=self.t+uid-10)
        self.pool.traffic=[traffic(i,"high") for i in (1,2,3)]
        self.m.cycle("sync")
        self.t+=60
        self.pool.traffic.extend(traffic(i,"low") for i in (4,5))
        self.m.cycle("sync")
        self.assertEqual(self.state()["passive"]["alerts"],1)
        self.assertEqual(self.jobs()[0]["aid"],2)
        self.assertFalse(self.pool.probes or self.pool.writes)
        self.m.configure(dict(self.policy,passive=False))
        self.assertFalse(self.jobs())
        self.assertEqual(self.state()["passive"]["seen"],0)
        self.m.configure(self.policy)
        with patch("passive.poll",return_value=[dict(aid=1,reason="mapping",shared=True)]):
            self.m.cycle("sync")
        self.assertFalse(self.jobs())

    def test_429_no_false_score_or_job_loop(self):
        self.pool.scores[1]=25
        self.m.cycle("tick")
        with patch.object(self.pool,"detect",side_effect=RemoteError(429)):
            self.run_due()
        self.assertFalse(self.jobs() or self.state()["bindings"])
        self.assertEqual(self.pool.groups,Pool().groups)
        self.assertEqual(self.state()["round"]["state"],"skipped")
        self.assertTrue(self.state()["policy"]["enabled"])

    def test_parallel_reservations_never_exceed_cap(self):
        def reserve(_):
            try:
                self.db.spend(self.sid,2)
                return True
            except Problem:
                return False
        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(sum(pool.map(reserve,range(5))),2)
        self.assertEqual(self.state()["spent"],2)
