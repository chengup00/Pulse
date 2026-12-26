"""Local-only tests for account setup, login, isolation and revocation."""
from concurrent.futures import ThreadPoolExecutor
import os
import tempfile
import unittest
from unittest.mock import patch
from app import create_app
from monitor import DEFAULT, Store, encode


class AccountTests(unittest.TestCase):
    headers = {"X-Pulse": "1", "Origin": "http://localhost"}
    owner = {"username": "owner", "password": "owner-test"}
    friend = {"username": "friend", "password": "123456"}

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"PULSE_PASSWORD":"","PULSE_KEY":""}))
        self.enterContext(patch("subapi.request",side_effect=AssertionError("no network")))
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.app = create_app(self.folder.name)
        self.db = self.app.store
        self.client = self.app.test_client()

    def post(self, path, body, client=None):
        return (client or self.client).post("/api/"+path,json=body,headers=self.headers)

    def get(self, path, client=None):
        return (client or self.client).get("/api/"+path,headers=self.headers)

    def prepare(self):
        admin = self.post("auth/setup", self.owner)
        self.assertEqual(admin.json["user"]["role"],"admin")
        user = self.post("admin/users",self.friend).json["user"]
        self.assertEqual(user["role"],"user")
        client = self.app.test_client()
        self.assertEqual(self.post("auth/login",self.friend,client).status_code,200)
        return user["id"], client

    def test_preinit_does_not_expose_legacy_sites_or_any_user_management(self):
        self.db.execute("INSERT INTO sites(name,url,auth,secret,snapshot,policy) VALUES(?,?,?,?,?,?)",
                        "private","https://example.org","key",self.db.seal({}),encode({}),encode(DEFAULT))
        state = self.get("state").json
        self.assertEqual(state["sites"],[])
        self.assertIsNone(state["site"])
        self.assertEqual(self.get("1/logs").status_code,401)
        self.assertEqual(self.post("admin/users",self.friend).status_code,401)
        self.assertEqual(self.post("auth/register",self.friend).status_code,403)
        self.assertEqual(self.post("connect",{}).status_code,401)
        self.assertEqual(self.post("auth/setup",self.owner).status_code,200)
        self.assertEqual(len(self.db.user_sites(1)),1)

    def test_only_one_first_admin_concurrently(self):
        def setup(user):
            return self.post("auth/setup",user,self.app.test_client()).status_code
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(setup,[self.owner,self.friend])),[200,400])
        self.assertEqual(self.db.user_count(),1)
        self.assertEqual(self.db.user(1)["role"],"admin")

    def test_server_initialization_password(self):
        with patch.dict(os.environ, {"PULSE_PASSWORD":"random-platform-password"}):
            client = create_app(self.folder.name).test_client()
        self.assertTrue(self.get("state",client).json["setupPasswordRequired"])
        self.assertEqual(self.post("auth/setup",self.owner,client).status_code,400)
        data = dict(self.owner, setup_password="random-platform-password")
        self.assertEqual(self.post("auth/setup",data,client).status_code,200)
        self.assertFalse(self.get("auth/status",client).json["setupPasswordRequired"])

    def test_only_admin_can_create_manage_or_view_and_self_is_protected(self):
        uid, user = self.prepare()
        for path,body in [("admin/users",self.owner),("admin/users/1",{"enabled":False}),
                          ("admin/users/"+str(uid),{"password":"1234567"})]:
            self.assertEqual(self.post(path,body,user).status_code,403)
        self.assertEqual(self.get("admin/users",user).status_code,403)
        self.assertEqual(self.post("auth/register",self.friend,user).status_code,403)
        self.assertEqual(self.post("admin/users",dict(self.friend,username="new",role="admin")).status_code,400)
        self.assertEqual(self.post("admin/users",dict(self.friend,username="new",password="12345")).status_code,400)
        self.assertEqual(self.post("admin/users/1",{"enabled":False}).status_code,400)
        self.assertEqual(self.post("admin/users/1",{"delete":True,"confirm":"owner"}).status_code,400)
        data=self.get("admin/users").json
        self.assertEqual(len(data["users"]),2)
        self.assertNotIn("password",str(data))
        self.assertNotIn("version",str(data))
        self.assertNotIn("scrypt",str(data))

    def test_reactivation_and_password_reset_never_restore_old_sessions(self):
        uid,user = self.prepare()
        path="admin/users/"+str(uid)
        self.assertEqual(self.post(path,{"enabled":False}).status_code,200)
        self.assertEqual(self.post("auth/login",self.friend,self.app.test_client()).status_code,400)
        self.assertEqual(self.post(path,{"enabled":True}).status_code,200)
        self.assertEqual(self.get("state",user).status_code,401)
        self.assertEqual(self.post("auth/login",self.friend,user).status_code,200)
        self.assertEqual(self.post(path,{"password":"new-password"}).status_code,200)
        self.assertEqual(self.get("state",user).status_code,401)
        self.assertEqual(self.post("auth/login",self.friend,user).status_code,400)
        self.assertEqual(self.post("auth/login",dict(self.friend,password="new-password"),user).status_code,200)

    def test_self_password_rotates_other_sessions_only(self):
        self.prepare()
        second=self.app.test_client()
        self.assertEqual(self.post("auth/login",self.owner,second).status_code,200)
        data={"current_password":"wrong","password":"new-password"}
        self.assertEqual(self.post("auth/password",data).status_code,400)
        self.assertEqual(self.get("state",second).status_code,200)
        self.assertEqual(self.post("auth/password",dict(data,current_password="owner-test")).status_code,200)
        self.assertEqual(self.get("state",second).status_code,401)
        self.assertEqual(self.get("state").status_code,200)

    def test_only_empty_user_with_confirmation_can_be_deleted(self):
        uid,user = self.prepare()
        path="admin/users/"+str(uid)
        body={"delete":True,"confirm":"friend"}
        self.assertEqual(self.post(path,dict(body,confirm="other")).status_code,400)
        sid=self.db.execute("INSERT INTO sites(name,url,auth,secret,snapshot,policy) VALUES(?,?,?,?,?,?)",
                            "private","https://example.org","key",self.db.seal({}),encode({}),encode(DEFAULT))
        self.db.execute("INSERT INTO site_users(site,user_id) VALUES(?,?)",sid,uid)
        self.assertEqual(self.post(path,body).status_code,400)
        self.assertEqual(self.db.user_sites(1),[])
        self.assertEqual(self.get("admin/users").json["users"][1]["sites"],1)
        self.db.execute("DELETE FROM sites WHERE id=?", sid)
        self.assertEqual(self.post(path,body).status_code,200)
        self.assertEqual(self.get("state",user).status_code,401)

    def test_legacy_migration_promotes_first_user_once(self):
        with self.db.db() as db:
            db.execute("DROP TABLE users")
            db.execute("""CREATE TABLE users(id INTEGER PRIMARY KEY AUTOINCREMENT,username TEXT UNIQUE,
                             password_hash TEXT,created INT,last_login INT)""")
            db.executemany("INSERT INTO users(username,password_hash,created) VALUES(?,?,?)",
                           [("first","hash",1),("second","hash2",2)])
        for _ in range(2):
            db=Store(self.folder.name)
            self.assertEqual(db.user(1)["role"],"admin")
            self.assertEqual(db.user(2)["role"],"user")
            self.assertEqual(db.user_by_name("second")["password_hash"],"hash2")
