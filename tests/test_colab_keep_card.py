"""整机释卡与普通停单的权限边界。"""
from contextlib import redirect_stderr
from dataclasses import replace
import io
import json
from unittest.mock import patch

from labmon import __main__ as cli, client, colabpool as pool, store
from tests import fixtures
from tests import test_colab_warm_reuse as warm
from tests.sizes import MediumTest


class StopPermission(MediumTest):
    def setUp(self):
        self.now = 1796000000.
        _, self.owner, self.member, self.other, _ = warm._setup_pool_env(self, now=self.now)
        self.pid = "colab:" + self.owner.name
        self.args = ("proj-b", self.pid, "demo")
        host, iid = "colab-pool-demo", "inst-demo"
        warm._register_online_pool_card(host, iid, now=self.now)
        queue = self.member, "proj-b", self.pid, "jobs.txt"
        pool.queue_new(*queue, t=self.now)
        pool.queue_add(*queue, ["demo|echo ok"], t=self.now)
        self.aid = pool.record_attempt_start(self.pid, "proj-b", "jobs.txt", "demo", host_id=host,
                                             instance_id=iid, t=self.now)["attempt_id"]
        self.sent = []

    def stop_job(self, actor, release):
        return pool.queue_kill(actor, *self.args, release=release, t=self.now+1,
            dispatch_fn=lambda h, op, p: self.sent.append(p) or dict(ok=True, data=dict(stage="accepted")))

    def test_member_stop_cannot_inherit_or_upgrade_release(self):
        with self.assertRaises(pool.ColabPoolError) as denied:
            self.stop_job(None, True)
        self.assertEqual(denied.exception.code, 403)
        with self.assertRaises(pool.ColabPoolError) as denied:
            self.stop_job(self.other, False)
        self.assertEqual(denied.exception.code, 403)
        self.stop_job(self.member, False)
        with store.colab_write_tx("模拟历史停止意图") as db:
            meta = json.loads(db.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id=?", (self.aid,)).fetchone()[0])
            db.execute("UPDATE colab_attempts SET meta_json=? WHERE attempt_id=?", (json.dumps(dict(meta, kill_release=True)), self.aid))
        self.stop_job(self.member, False)
        with self.assertRaises(pool.ColabPoolError) as denied:
            self.stop_job(self.member, True)
        self.assertEqual(denied.exception.code, 403)
        self.assertEqual([p["release"] for p in self.sent], [False, False])

    def test_owner_and_admin_may_release(self):
        self.stop_job(self.owner, True)
        self.stop_job(replace(self.other, role="admin"), True)
        self.assertEqual([p["release"] for p in self.sent], [True, True])
        self.assertEqual(self.sent[0]["gen"], self.sent[1]["gen"])

    def test_http_pool_access_before_parameters(self):
        admin = fixtures.make_token("boss", "admin", ("admin", "project", "read"))
        owner = fixtures.make_token(self.owner.name, "user", ("project", "read"))
        member = fixtures.make_token(self.member.name, "user", ("project", "read"))
        path = f"/api/colab/pools/{self.pid}/cards/release"
        for token, expected in ((admin, 403), (member, 403), (owner, 400)):
            self.assertEqual(fixtures.memory_request(path, token, body={})[0], expected)
            body = dict(host=self.pid, release=True)
            self.assertEqual(fixtures.memory_request("/api/queue/kill", token, body=body)[0], expected)
        for release in (False, "bad"):
            body = dict(host=self.pid, release=release)
            self.assertEqual(fixtures.memory_request("/api/queue/kill", admin, body=body)[0], 403)

    def test_http_and_cli_preserve_denial(self):
        token = fixtures.make_token(self.member.name, "user", ("read", "project"))
        body = dict(project="proj-b", host=self.pid, job="demo", release=True)
        code, _, raw = fixtures.memory_request("/api/queue/kill", token, body=body)
        doc = json.loads(raw)
        self.assertEqual(code, 403)
        self.assertIn("池主或管理员", doc["error"])
        err = io.StringIO()
        with patch.object(client, "call", side_effect=client.Failed(code, doc["error"])) as call, redirect_stderr(err):
            self.assertEqual(cli.cmd_queue(["kill", self.pid, "demo", "--project", "proj-b", "--release"]), 3)
        self.assertTrue(call.call_args.args[2]["release"])
        self.assertIn(doc["error"], err.getvalue())
        with store.colab_read_conn() as db:
            self.assertEqual(db.execute("SELECT status FROM colab_jobs WHERE name='demo'").fetchone()[0], "running")
