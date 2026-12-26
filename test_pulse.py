"""Offline tests using synthetic sites only. No external requests."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import app
from monitor import Store, Monitor, Problem, DEFAULT, encode, now
from subapi import Client, RemoteError, challenge, grade, origin, parse_account
import fingerprint


class Fake:
    def __init__(self):
        self.groups = {1:[11], 2:[11], 3:[11]}
        self.n, self.score, self.broken = 0, 25, False

    def snapshot(self):
        return {"accounts":[{"id":i, "name":f"Test {i}", "type":"oauth","platform":"openai",
                "groups":list(g), "ready":True} for i,g in self.groups.items()],
                "groups":[{"id":i,"platform":"openai","name":str(i),"status":"active"} for i in (11,12,13)],
                "usage":True, "synced":now()}

    def change_group(self, aid, source, target, *, returning=False):
        if returning:
            assert (source, target) == (13, 12)
        if self.groups[aid] != [source]:
            raise Problem("manual override")
        self.groups[aid] = [target]
        if self.broken:
            raise Problem("interrupted before confirmation")

    def detect(self, key, model, group, expected=None, custom_prompt="", *, question=None):
        if self.score == -1:
            raise RemoteError(429)
        self.n += 1
        return dict(aid=1,score=self.score,detail="test",ms=500,rid=f"id-{self.n}",reported=model)


class Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = temp.name
        self.fake = Fake()
        self.db = Store(temp.name)
        self.policy = dict(DEFAULT,main=11,hold=12,review=13,model="model",verified=True,
                           enabled=True,auto=True)
        self.sid = self.db.execute("INSERT INTO sites(name,url,auth,secret,snapshot,policy) VALUES(?,?,?,?,?,?)",
            "test","https://example.org","key", self.db.seal({"admin":"sensitive", "primary":"key1","secondary":"key2"}),
            encode(self.fake.snapshot()),encode(self.policy))
        self.m = Monitor(self.db, self.sid,self.fake)
        skip = patch("monitor.time.sleep")
        skip.start()
        self.addCleanup(skip.stop)

    def low(self):
        for _ in range(3):
            self.m.cycle("sample")

    def review(self):
        self.db.execute("UPDATE holds SET due=0")
        self.m.cycle("review")

    def test_quarantine_then_restore(self):
        self.low()
        self.assertEqual(self.fake.groups[1],[12])
        self.fake.score = 100
        self.review()
        self.assertEqual(self.fake.groups[1],[12])
        self.review()
        self.assertEqual(self.fake.groups[1],[11])
        self.assertEqual(self.m.stage_rows(),[])
        self.assertNotIn("sensitive",encode(self.db.public(self.sid)))

    def test_protected_capacity_and_shared(self):
        self.fake.groups[1]=[11,21]
        self.low()
        self.assertEqual(self.fake.groups[1],[11,21])
        self.fake.groups={1:[11]}
        self.low()
        self.assertEqual(self.fake.groups[1],[11])

    def test_interrupted(self):
        self.fake.broken=True
        with self.assertRaises(Problem):
            self.low()
        self.assertEqual(self.m.stage_rows()[0]["stage"],"check")
        self.assertFalse(self.db.site(self.sid)["policy"]["auto"])

    def test_occupied(self):
        self.fake.groups[3]=[13]
        with self.assertRaises(Problem):
            self.low()
        self.assertEqual(self.fake.groups[1],[11])

    def test_manual_edit(self):
        self.low()
        self.fake.groups[1]=[99]
        with self.assertRaises(Problem):
            self.review()
        self.assertEqual(self.fake.groups[1],[99])

    def test_failed_review_goes_back(self):
        self.low()
        self.fake.score=-1
        with self.assertRaises(RemoteError):
            self.review()
        self.assertEqual(self.fake.groups[1],[12])
        self.assertEqual(self.m.stage_rows()[0]["passed"],0)

    def test_tick_429_preserves_schedule_and_review_streak(self):
        self.fake.score=-1
        self.m.cycle("tick")
        s = self.db.public(self.sid)
        self.assertEqual(s["logs"][0]["kind"],"skip")
        self.assertGreater(s["due"],now())
        self.fake.groups[1]=[12]
        self.db.execute("INSERT INTO holds VALUES(?,1,11,'hold',0,1)",self.sid)
        self.m.cycle("tick")
        h, = self.m.stage_rows()
        self.assertEqual((h["passed"],h["stage"]),(1,"hold"))
        self.assertGreater(h["due"],now())
        self.assertEqual(self.fake.groups[1],[12])
        self.assertEqual(self.db.spent(self.sid),2)
        s = self.db.public(self.sid)
        self.assertEqual(s["logs"][0]["kind"],"skip")
        self.assertFalse([l for l in s["logs"] if l["score"] is not None])
        self.assertTrue(s["policy"]["enabled"] and s["policy"]["auto"])

    def test_must_observe_and_budget(self):
        self.m.p["auto"]=False
        with self.assertRaises(Problem):
            self.m.configure(self.policy)
        self.m.cycle("sample")
        self.m.configure(self.policy)
        self.m.p["budget"]=1
        with self.assertRaises(Problem):
            self.m.cycle("sample")
        self.assertEqual(self.db.spent(self.sid),1)

    def test_incomplete_and_good(self):
        self.fake.score=None
        self.low()
        self.assertFalse(self.m.stage_rows())
        prompt,rubric=challenge()
        self.assertEqual(grade(json.dumps(dict(zip("abcde",rubric))),rubric)[0],100)
        self.assertIsNone(grade("truncated",rubric)[0])

    def test_single_account_detection_works_in_random_mode(self):
        with self.assertRaisesRegex(Problem, "无法锁定"):
            self.m.cycle("sample", 1)
        self.assertEqual(self.db.spent(self.sid), 0)
        self.fake.groups={1:[11]}
        self.m.cycle("sample", 1)
        logs = self.db.rows("SELECT aid,score FROM logs WHERE site=? AND kind='sample'", self.sid)
        self.assertEqual(logs[-1]["aid"], 1)
        self.assertEqual(logs[-1]["score"], 25)

    @patch("subapi.request")
    def test_usage_exact_match(self, send):
        c=Client("https://example.org",{"admin":"test"},None)
        obj={"status":"completed","output":[{"type":"message","content":[{"type":"output_text",
             "text":'{"a":0,"b":[],"c":"test","d":1}'}]}]}
        entry={"request_id":"client:abc123","account_id":1,"group_id":13,"model":"model"}
        for override in ({"group_id":11},{"account_id":2},{"model":"other"},{"request_id":"other"}):
            send.side_effect=[(obj,"abc123")]+[{"items":[dict(entry,**override)]}]*4
            with self.assertRaises(Problem):
                c.detect("m","model",13,1)
        send.side_effect=[(obj,"abc123"),{"items":[entry]}]
        self.assertEqual(c.detect("m","model",13,1)["aid"],1)

    @patch("subapi.request")
    def test_incomplete_and_empty_answers_keep_attribution_but_never_score(self, send):
        c=Client("https://example.org",{"admin":"test"},None)
        c.reasoning_effort="high"
        entry={"request_id":"client:abc123","account_id":1,"group_id":13,"model":"model"}
        question=challenge()
        for status,answer in (("incomplete",json.dumps(dict(zip("abcde",question[1])))),("completed","")):
            obj={"status":status,"output":[{"type":"message","content":[
                {"type":"output_text","text":answer}]}]}
            send.side_effect=[(obj,"abc123"),{"items":[entry]}]
            result=c.detect("m","model",13,1,question=question)
            self.assertIsNone(result["score"])
            self.assertEqual(result["answer"],answer)
            self.assertEqual(send.call_args_list[-2].args[3]["reasoning"],{"effort":"high"})
            send.side_effect=[(obj,"abc123"),{"items":[dict(entry,group_id=14)]}]
            with self.assertRaisesRegex(Problem,"实际账号或分组"):
                c.detect("m","model",13,1,question=question)

    @patch("subapi.request")
    def test_custom_prompt_is_recorded_with_answer_but_not_scored(self, send):
        c=Client("https://example.org",{"admin":"test"},None)
        obj={"status":"completed","output":[{"type":"message","content":[
            {"type":"output_text","text":"这是自定义回答"}]}]}
        entry={"request_id":"client:custom1","account_id":1,"group_id":13,"model":"model"}
        send.side_effect=[(obj,"custom1"),{"items":[entry]}]
        result=c.detect("m","model",13,1,"请解释这段自定义题目")
        self.assertIsNone(result["score"])
        self.assertEqual(result["prompt"],"请解释这段自定义题目")
        self.assertEqual(result["answer"],"这是自定义回答")
        self.assertIn("仅记录",result["detail"])

    def test_detection_record_keeps_group_id(self):
        self.db.log(self.sid, "sample", "带分组", 1, group=11, model="model")
        row = self.db.public(self.sid)["logs"][0]
        self.assertEqual(row["group_id"], 11)

    def test_logs_are_paginated_and_detail_is_decrypted(self):
        for i in range(305):
            self.db.log(self.sid, "sample", str(i), 1, prompt="题目"+str(i), answer="答案"+str(i))
        public = self.db.public(self.sid)
        self.assertEqual(len(public["logs"]), 300)
        self.assertTrue(public["logs_more"])
        older = self.db.logs_public(self.sid, min(r["id"] for r in public["logs"]), 10)
        self.assertEqual(len(older), 5)
        self.assertEqual(older[-1]["answer"], "答案0")

    def test_prompt_and_answer_are_encrypted_in_sqlite_and_visible_publicly(self):
        self.db.log(self.sid,"sample","自定义模板，仅记录回答",1,prompt="题目内容",answer="模型答案")
        raw=self.db.rows("SELECT prompt,answer FROM logs WHERE site=?",self.sid)[0]
        self.assertNotIn("题目内容",str(raw))
        self.assertNotIn("模型答案",str(raw))
        public=self.db.public(self.sid)["logs"][0]
        self.assertEqual(public["prompt"],"题目内容")
        self.assertEqual(public["answer"],"模型答案")

    @patch.dict(os.environ,{"PULSE_PASSWORD":""})
    def test_template_module_crud_and_encryption(self):
        web=app.create_app(self.folder)
        client=web.test_client()
        headers={"X-Pulse":"1","Origin":"http://localhost"}
        client.post("/api/auth/setup",json={"username":"owner","password":"123456"},headers={"X-Pulse":"1","Origin":"http://localhost"})
        created=client.post(f"/api/{self.sid}/templates",json={"name":"代码检查","prompt":"请解释这段代码"},headers=headers)
        self.assertEqual(created.status_code,200)
        tid=created.json["id"]
        raw=web.store.rows("SELECT prompt FROM templates WHERE site=?",self.sid)[0]["prompt"]
        self.assertNotIn("请解释这段代码".encode(),raw)
        state=client.get(f"/api/state?site={self.sid}",headers={"X-Pulse":"1"}).json["site"]
        self.assertEqual(state["templates"][0]["prompt"],"请解释这段代码")
        updated=client.post(f"/api/{self.sid}/templates",json={"id":tid,"name":"代码检查2","prompt":"回答一行"},headers=headers)
        self.assertEqual(updated.status_code,200)
        self.assertEqual(web.store.template(self.sid,tid)["name"],"代码检查2")
        removed=client.post(f"/api/{self.sid}/templates/delete",json={"id":tid},headers=headers)
        self.assertEqual(removed.status_code,200)
        self.assertEqual(web.store.templates(self.sid),[])

    @patch("subapi.request")
    @patch.dict(os.environ,{"PULSE_PASSWORD":""})
    def test_models_use_saved_production_key_and_never_spend(self, send):
        client = app.create_app(self.folder).test_client()
        client.post("/api/auth/setup",json={"username":"owner","password":"123456"},headers={"X-Pulse":"1","Origin":"http://localhost"})
        def listing(group):
            return client.get(f"/api/{self.sid}/models?group={group}", headers={"X-Pulse":"1"})
        self.assertEqual(listing(99).status_code, 400)
        send.assert_not_called()
        send.return_value = ({"data":[{"id":"b","private":"do-not-show"}, {"id":"a"},
                                       {"id":"a"}, {}, 2, "\nabc", " ", "x"*121]}, "")
        self.assertEqual(listing(11).json, {"models":["a","b"],"source":"production"})
        self.assertEqual(send.call_args.args[1:], ("/v1/models",{"Authorization":"Bearer key1"}))
        send.return_value = {"models":["other-model"]}
        self.assertEqual(listing(13).json, {"models":["other-model"],"source":"candidates"})
        self.assertEqual(send.call_args.args[1], "/api/v1/admin/groups/13/model-allowlist-candidates?platform=openai")
        self.assertEqual(send.call_args.args[4], "GET")
        send.side_effect = [RemoteError(403), {"models":["candidate"]}, RemoteError(401), RemoteError(404)]
        self.assertEqual(listing(11).json, {"models":["candidate"],"source":"candidates"})
        self.assertEqual(listing(11).json, {"models":[],"source":"unavailable"})
        self.assertEqual(self.db.spent(self.sid), 0)
        self.assertEqual(self.db.public(self.sid)["logs"], [])

    @patch("subapi.request")
    def test_refresh(self, send):
        saved=[]
        c=Client("https://example.org",{"access":"expired","refresh":"old","expires":0},saved.append)
        send.side_effect=[{"access_token":"new","refresh_token":"rotated","expires_in":300},[]]
        c.admin("groups/all")
        self.assertEqual(saved[0]["refresh"],"rotated")
        self.assertEqual(send.call_args.args[2]["Authorization"],"Bearer new")

    def test_origin_validation(self):
        for v in ("http://example.org","https://u:p@example.org","https://example.org/?secret","https://x/a"):
            with self.assertRaises(Problem):
                origin(v)
        with self.assertRaisesRegex(Problem,"公网"):
            Client("https://127.0.0.1",{"admin":"test"},None).snapshot()

    def test_unassigned_and_blocked_accounts(self):
        row = {"id":12, "status":"active", "schedulable":True}
        self.assertEqual(parse_account(row)["groups"], [])
        self.assertFalse(parse_account(dict(row,rate_limit_reset_at="2099-01-01T00:00:01Z"))["ready"])
        self.assertFalse(parse_account(dict(row,expires_at=now()-10))["ready"])

    def test_limit_windows_and_quota_in_lite_and_detail(self):
        t = now()
        row = dict(id=1, group_ids=[11], status="active", schedulable=True, platform="openai")
        extra = dict(codex_usage_updated_at=t-100, codex_7d_used_percent="100",
                     codex_7d_reset_after_seconds=400, private="must-not-be-stored",
                     model_rate_limits={"model":{"rate_limit_reset_at":str(t+500)}})
        limited = dict(row, extra=extra, rate_limit_reset_at=(t+100)*1000)
        client = Client("https://example.org", {"admin":"mock"}, None, "model")
        with patch.object(client,"admin",side_effect=[{"items":[limited],"pages":1},limited]):
            a, = client.accounts()
            self.assertEqual(a,client.account(1))
        self.assertEqual((a["ready"],a["reason"],a["until"]),(False,"模型限流",t+500))
        self.assertNotIn("must-not-be-stored",encode(a))
        self.assertEqual(parse_account(limited, "different")["until"], t+300)
        extra["codex_7d_reset_at"]=t-10
        self.assertTrue(parse_account(dict(row,extra=extra,rate_limited_at=t-20,
                                           rate_limit_reset_at=t-1),"different")["ready"])
        for prefix in ("quota","quota_daily","quota_weekly"):
            exhausted = dict(row, **{prefix+"_limit":1, prefix+"_used":1})
            self.assertFalse(parse_account(exhausted)["ready"])
            self.assertTrue(parse_account(dict(exhausted, **{prefix+"_used":0}))["ready"])
        for key in ("temp_unschedulable_until","overload_until","rate_limit_reset_at"):
            self.assertFalse(parse_account(dict(row, **{key:"broken"}))["ready"])
            self.assertFalse(parse_account(dict(row, **{key:t+60}))["ready"])
            self.assertTrue(parse_account(dict(row, **{key:t-60}))["ready"])

    def test_only_rollback_can_exit_review_while_limited(self):
        row=dict(id=1,status="active",schedulable=True,group_ids=[13],rate_limit_reset_at=now()+500)
        c=Client("https://example.org",{"admin":"mock"},None)
        with patch.object(c,"admin",return_value=row) as send:
            with self.assertRaises(Problem):
                c.change_group(1,13,11)
            with self.assertRaises(Problem):
                c.change_group(1,12,13,returning=True)
            self.assertEqual(send.call_count,2)
        with patch.object(c,"admin",side_effect=[row,{},dict(row,group_ids=[12])]) as send:
            c.change_group(1,13,12,returning=True)
            self.assertEqual(send.call_args_list[1].args[1], {"group_ids":[12]})

    def test_manual_hold_is_never_auto_enrolled(self):
        self.fake.groups={1:[12]}
        self.m.cycle("tick")
        with self.assertRaisesRegex(Problem,"暂无到期"):
            self.m.cycle("review")
        self.assertEqual(self.m.stage_rows(),[])
        self.assertEqual(self.db.spent(self.sid),0)
        self.assertEqual(self.fake.groups,{1:[12]})

    def test_random_mixed_pool_does_not_score_blocked_route(self):
        s=self.fake.snapshot()
        s["accounts"][0].update(ready=False,reason="限流")
        with patch.object(self.fake,"snapshot",return_value=s):
            self.m.cycle("tick")
        self.assertEqual(self.db.spent(self.sid),1)
        self.assertEqual([l["kind"] for l in self.db.public(self.sid)["logs"]],["skip"])
        self.assertFalse(self.m.stage_rows())

    def test_model_wide_low_scores_trip_circuit_without_moving_accounts(self):
        self.m.p["auto"] = True
        self.m.p["verified"] = True
        from quality import VERSION
        meta = dict(version=VERSION, confirmed=True)
        for aid in (1, 2, 3):
            self.db.log(self.sid, "sample", "低分", aid, score=25, model="model", meta=meta)
        self.m.evaluate(dict(aid=1, score=25, meta=meta))
        public = self.db.public(self.sid)
        self.assertGreater(public["policy"]["circuit_until"], now())
        self.assertIn("多个账号", public["policy"]["circuit_reason"])
        self.assertFalse(self.m.stage_rows())
        self.assertEqual(self.fake.groups, {1:[11], 2:[11], 3:[11]})

    def test_budget_exhaustion_marks_public_state(self):
        self.db.execute("INSERT INTO spend VALUES(?,?)", self.sid, now())
        self.db.execute("UPDATE sites SET policy=json_set(policy,'$.budget',1) WHERE id=?", self.sid)
        self.assertTrue(self.db.public(self.sid)["budgetExhausted"])

    @patch("fingerprint.load")
    def test_fingerprint_never_combines_accounts(self, loader):
        from unittest.mock import Mock
        sdk, detector = Mock(), Mock()
        loader.return_value = (sdk, detector)
        sdk.generate_challenges.return_value = [{"prompt":"one","expected_count":100}]*3
        for a in [(11,12),(11,11)]:
            replies = iter([{"aid":a[0],"text":"sample","rid":"x"},
                            {"aid":a[1],"text":"sample","rid":"y" if a[0]!=a[1] else "x"}])
            with self.assertRaises(Problem):
                fingerprint.identify("model", lambda *_:next(replies))
        detector.analyze.assert_not_called()

    @patch("subapi.request")
    def test_only_group_ids_can_be_written(self, send):
        row={"id":1,"status":"active","schedulable":True,"group_ids":[11]}
        send.side_effect=[row,{"id":1},dict(row,group_ids=[12])]
        c=Client("https://example.org",{"admin":"test"},None)
        c.change_group(1,11,12)
        self.assertEqual(send.call_args_list[1].args[3:],({"group_ids":[12]},"PUT"))

    def test_restart_preserves_encrypted_session(self):
        db=Store(self.folder)
        self.assertEqual(db.site(self.sid)["secret"]["admin"],"sensitive")
        self.assertNotIn(b"sensitive",db.rows("SELECT secret FROM sites")[0]["secret"])
        self.assertTrue(db.public(self.sid)["hasMain"])

    @patch.dict(os.environ,{"PULSE_PASSWORD":""})
    @patch("subapi.request")
    def test_api_otp_key_and_csrf(self,send):
        web = app.create_app(self.folder)
        client = web.test_client()
        headers={"X-Pulse":"1","Origin":"http://localhost"}
        client.post("/api/auth/setup",json={"username":"owner","password":"123456"},headers={"X-Pulse":"1","Origin":"http://localhost"})
        def post(data):
            return client.post("/api/connect",json=data,headers=headers)
        self.assertEqual(client.post("/api/connect",json={}).status_code,403)
        self.assertEqual(client.get("/api/state",headers={"Host":"untrusted.invalid","X-Pulse":"1"}).status_code,403)
        data={"url":"https://demo.example.org","name":"Test","auth":"login"}
        send.return_value={"requires_2fa":True,"temp_token":"temporary"}
        ch=post(dict(data,email="a@b.c",password="not-stored")).json["challenge"]
        send.side_effect=[{"access_token":"jwt","refresh_token":"ref"},[],{"items":[],"pages":1},{"items":[]}]
        sid=post(dict(data,challenge=ch,otp="000000")).json["id"]
        self.assertNotIn("not-stored",encode(web.store.site(sid)))
        self.assertNotIn("jwt",encode(web.store.public(sid)))
        send.side_effect=[[],{"items":[],"pages":1},{"items":[]}]
        self.assertEqual(post(dict(data,auth="key",key="new-key",sid=sid)).json["id"],sid)
        self.assertEqual(send.call_args.args[2],{"x-api-key":"new-key"})
        self.assertNotIn("access",web.store.site(sid)["secret"])

    @patch.dict(os.environ,{"PULSE_PASSWORD":""})
    def test_first_account_claims_sites_and_logout_blocks_access(self):
        web = app.create_app(self.folder)
        client = web.test_client()
        headers={"X-Pulse":"1","Origin":"http://localhost"}
        state = client.get("/api/state",headers={"X-Pulse":"1"}).json
        self.assertTrue(state["setupRequired"])
        made = client.post("/api/auth/setup",json={"username":"owner","password":"strong-password-123"},headers=headers)
        self.assertEqual(made.status_code,200)
        self.db.execute("INSERT INTO sites(name,url,auth,secret,snapshot,policy) VALUES(?,?,?,?,?,?)",
                        "owned","https://owned.example","key",self.db.seal({}),encode(self.fake.snapshot()),encode(DEFAULT))
        self.db.claim_all_sites(made.json["user"]["id"])
        self.assertEqual(client.get("/api/state",headers={"X-Pulse":"1"}).json["sites"][0]["name"],"test")
        self.assertEqual(client.post("/api/lock",json={},headers=headers).status_code,200)
        blocked=client.get("/api/state",headers={"X-Pulse":"1"})
        self.assertEqual(blocked.status_code,401)
        self.assertTrue(blocked.json["account"])
        login=client.post("/api/auth/login",json={"username":"owner","password":"strong-password-123"},headers=headers)
        self.assertEqual(login.status_code,200)
        self.assertEqual(client.get("/api/state",headers={"X-Pulse":"1"}).status_code,200)
        self.assertEqual(client.post("/api/admin/users",json={"username":"sixuser","password":"123456"},headers=headers).status_code,200)
        self.assertEqual(client.post("/api/admin/users",json={"username":"friend","password":"friend-password-123"},headers=headers).status_code,200)
        client.post("/api/lock",json={},headers=headers)
        registered=client.post("/api/auth/login",json={"username":"friend","password":"friend-password-123"},headers=headers)
        self.assertEqual(registered.status_code,200)
        self.assertEqual(client.get("/api/state",headers={"X-Pulse":"1"}).json["sites"],[])
        with patch("subapi.request",side_effect=AssertionError("no network")) as request:
            denied=client.post("/api/connect",json={"sid":self.sid, "name":"other",
                    "url":"https://example.org","auth":"key","key":"other-key"},headers=headers)
            self.assertEqual(denied.status_code,400)
            self.assertIn("无权",denied.json["error"])
            request.assert_not_called()
        denied=client.get(f"/api/{self.sid}/logs",headers={"X-Pulse":"1"})
        self.assertEqual(denied.status_code,400)
        self.assertIn("无权",denied.json["error"])
        client.post("/api/lock",json={},headers=headers)
        self.assertEqual(client.post("/api/auth/register",json={"username":"sixuser","password":"123456"},headers=headers).status_code,403)
        client.post("/api/lock",json={},headers=headers)
        self.assertEqual(client.post("/api/auth/login",json={"username":"sixuser","password":"12345"},headers=headers).status_code,400)


if __name__ == "__main__":
    unittest.main()
