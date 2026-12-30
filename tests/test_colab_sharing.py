"""邀请、共享和撤权的隔离验收。"""
from __future__ import annotations

import sqlite3

from labmon import agent, colabpool as pool, store, users
from tests import fixtures
from tests.sizes import MediumTest


class SharingTest(MediumTest):
    pid = "colab:alpha"

    def setUp(self):
        fixtures.isolated(self)
        for name in ("gamma", "alpha", "beta", "delta"):
            fixtures.add_account(name, "admin" if name == "gamma" else "user", t=100)
        pool.ensure_pool("alpha")

    def invite(self, name="beta"):
        return pool.add_member(self.pid, name, who="alpha")["invite_id"]

    def join(self, name="beta"):
        return pool.accept_invite(self.pid, self.invite(name), who=name, google_email=name+"@example.org")

    def test_pending(self):
        iid = self.invite()
        self.assertFalse(pool.is_member(self.pid, "beta"))
        self.assertNotIn("beta", pool.get_pool(self.pid)["member_weights"])
        self.assertEqual(self.invite(), iid)
        with self.assertRaises(pool.ColabPoolError):
            pool.accept_invite(self.pid, iid, who="delta", google_email="d@example.org")
        with self.assertRaises(pool.ColabPoolError):
            pool.accept_invite(self.pid, iid, who="beta")
        pool.withdraw_invite(self.pid, iid, who="alpha")
        new = self.invite()
        self.assertNotEqual(iid, new)
        with self.assertRaises(pool.ColabPoolError):
            pool.accept_invite(self.pid, iid, who="beta", google_email="b@example.org")
        pool.decline_invite(self.pid, new, who="beta")
        self.assertFalse(pool.invitations("beta"))

    def test_rollback(self):
        iid = self.invite()
        with store.colab_write_tx("合成失败") as db:
            db.execute("""CREATE TRIGGER fail BEFORE INSERT ON colab_drive_shares
                          BEGIN SELECT RAISE(ABORT,'模拟失败'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.join()
        self.assertEqual(pool.invitations("beta")[0]["invite_id"], iid)
        self.assertFalse(pool.is_member(self.pid, "beta"))
        self.assertIsNone(users.get_google_email("beta")["google_email"])

    def test_offline_then_late_grant(self):
        self.join()
        self.assertFalse(self.poll(False))
        cmd, = self.poll()
        pool.leave_pool(self.pid, who="beta")
        self.ack(cmd)
        self.assertFalse(pool.is_member(self.pid, "beta"))
        revoke, = self.poll()
        self.assertEqual(revoke["op"], "drive_revoke")
        self.assertEqual(revoke["payload"]["permission_id"], "perm")
        self.ack(revoke)
        self.assertFalse(pool.member_management(self.pid, who="alpha")["revocations"])

    def poll(self, ready=True):
        hb = dict(sessions=[], reconciled=True)
        if ready:
            hb.update(drive_share_protocol=1, drive_share_ready=True, drive_scope_level="app_only", drive_setup_code="ready")
        pool.handle_provider_heartbeat(self.pid, hb, provider_id="local")
        pool.colab_grab_tick(self.pid)
        return agent.provider_poll(self.pid, timeout=0)["commands"]

    def ack(self, cmd, folder='folder'):
        pl = cmd["payload"]
        body = dict(op=cmd["op"], op_id=cmd["op_id"], generation=pl["generation"], binding_id=pl["binding_id"],
                    ok=True, folder_id=folder, permission_id="perm", managed_permission=True)
        pool.handle_provider_ack(self.pid, body, provider_id="local")

    def test_public_remove_and_delete(self):
        from labmon import colab_drive_sync as sync
        from labmon.colab_pool import sharing
        root = dict(shared_id="demo", shared_category_ids={c: "demo-"+c for c in sync.SYNC_ASSETS})
        with store.colab_write_tx("合成公共目录") as conn:
            sharing.bind_root(conn, self.pid, root, 100)
        hb = dict(sessions=[], reconciled=True, drive_share_protocol=1, drive_scope_level="full",
                  drive_share_ready=True, drive_setup_code="ready", drive_public_protocol=1,
                  drive_public_ready=True, public_binding=root)

        def consume(op):
            seen = set()
            for _ in range(2):
                pool.handle_provider_heartbeat(self.pid, hb, provider_id="local")
                pool.colab_grab_tick(self.pid)
                cmd, = agent.provider_poll(self.pid, timeout=0)["commands"]
                self.assertEqual(cmd["op"], op)
                scope = cmd["payload"]["scope"]
                seen.add(scope)
                self.ack(cmd, "demo" if scope == "public" else "home")
            self.assertEqual(seen, {"personal", "public"})

        for name in ("maple", "river"):
            fixtures.add_account(name, "user", t=100)
            self.join(name)
            consume("drive_grant")
            if name == "maple":
                pool.remove_member(self.pid, name, who="alpha")
            else:
                pool.remove_user_memberships(name)
            consume("drive_revoke")
            self.assertFalse(pool.is_member(self.pid, name))
            self.assertFalse(pool.member_management(self.pid, who="alpha")["revocations"])

    def test_multiple_pools_change_and_clear(self):
        first = self.pid
        self.join()
        self.ack(self.poll()[0])
        self.pid = "colab:delta"
        iid = pool.add_member(self.pid, "beta", who="delta")["invite_id"]
        pool.accept_invite(self.pid, iid, who="beta")
        self.ack(self.poll()[0])
        result = users.set_google_email("beta", "b+new@EXAMPLE.org")
        self.assertEqual(result["affected_pools"], 2)
        for pid in (first, self.pid):
            self.pid = pid
            old, = self.poll()
            self.assertEqual(old["op"], "drive_revoke")
            self.assertEqual(old["payload"]["google_email"], "beta@example.org")
            self.ack(old)
            new, = self.poll()
            self.assertEqual(new["payload"]["google_email"], "b+new@example.org")
            self.ack(new)
        self.assertEqual(users.set_google_email("beta", None)["revision"], 3)
        self.assertTrue(pool.is_member(first, "beta"))
        self.assertEqual(self.poll()[0]["op"], "drive_revoke")

    def test_view_order(self):
        self.join()
        self.ack(self.poll()[0])
        self.join("gamma")
        self.join("delta")
        snap = dict(hosts=[], projects=[])
        for name in ("gamma", "delta", "delta", "gamma", "alpha", "beta", "delta"):
            admin = name == "gamma"
            who = users.Ident(name, "admin" if admin else "user", frozenset(["admin"] if admin else ["read"]), "cookie", "session")
            if name == "alpha":
                data = pool.member_management(self.pid, who=who)
                self.assertIn("beta@example.org", str(data))
            else:
                with self.assertRaises(pool.ColabPoolError):
                    pool.member_management(self.pid, who=who)
            rows = pool.list_pools_for_user(who)
            pool.attach_my_drive(rows, who)
            self.assertEqual("drive.google.com" in str(rows), name == "beta")
            self.assertNotIn("@example.org", str(rows))
            view = users.view(who, snap)
            self.assertNotIn("@example.org", str(view))
            self.assertNotIn("drive.google.com", str(view))
        self.assertEqual(snap, dict(hosts=[], projects=[]))

    def test_email_and_routes(self):
        from labmon import serve
        self.assertEqual(users.normalize_google_email(" A.b+x@EXAMPLE.org "), "A.b+x@example.org")
        for bad in (False, 1, "x", "xx@org", "x@a_b.org", "x.@a.org", "x@y.z\n", "x@y.z,b@a.org", "甲 <x@y.z>"):
            with self.assertRaises(users.Denied) as cm:
                users.normalize_google_email(bad)
            self.assertEqual(cm.exception.msg, "请填写有效的 Google 邮箱")
        for action in ("accept", "decline", "leave"):
            path = f"/api/colab/pools/{self.pid}/members/{action}"
            self.assertEqual(serve.route_of("POST", path).scope, users.ACCOUNT)
        self.assertEqual(serve.route_of("GET", "/api/account/google-email").scope, users.ACCOUNT)

    def test_email_typo_validation_and_history_recovery(self):
        from labmon import i18n
        typos = (
            "gamil.com", "gmial.com", "gmal.com", "gmai.com", "gmail.con",
            "gmail.co", "gmail.cm", "gnail.com", "gmaill.com", "gmail.om",
            "gamil.con", "gimail.com",
        )
        for dom in typos:
            raw = f" User@{dom.upper()} "
            with self.assertRaises(users.Denied) as cm:
                users.normalize_google_email(raw)
            self.assertIn(dom, cm.exception.msg)
            self.assertIn("gmail.com", cm.exception.msg)
            self.assertIn(dom, i18n.error_text(cm.exception.msg, "en"))
        for ok_addr in ("a@gmail.com", "a@example.edu.cn", "a@company.com", "a@googlemail.com"):
            self.assertEqual(users.normalize_google_email(ok_addr), ok_addr)
        # 接受邀请与账号设置共用唯一校验并透传拼错提示
        iid = self.invite("beta")
        with self.assertRaises(pool.ColabPoolError) as cm:
            pool.accept_invite(self.pid, iid, who="beta", google_email="beta@gamil.com")
        self.assertIn("gamil.com", str(cm.exception))
        with self.assertRaises(users.Denied) as cm:
            users.set_google_email("beta", "beta@gmail.con")
        self.assertIn("gmail.con", cm.exception.msg)
        # 历史库已落盘拼错邮箱仍可读取并修改回合法邮箱
        with store.colab_write_tx("模拟历史拼错邮箱") as conn:
            conn.execute(
                "INSERT INTO account_google(user, google_email, revision, updated_at) VALUES (?,?,?,?)",
                ("beta", "beta@gamil.com", 1, 100.0),
            )
        self.assertEqual(users.get_google_email("beta")["google_email"], "beta@gamil.com")
        self.assertEqual(users.normalize_google_email("beta@gamil.com", check_typo=False), "beta@gamil.com")
        saved = users.set_google_email("beta", "beta@gmail.com")
        self.assertEqual(saved["google_email"], "beta@gmail.com")
        self.assertEqual(users.get_google_email("beta")["google_email"], "beta@gmail.com")

    def test_delete_and_recreate(self):
        self.join()
        self.ack(self.poll()[0])
        self.assertTrue(pool.user_delete_block_reason("alpha"))
        users.remove("beta", by="gamma")
        self.assertFalse(pool.is_member(self.pid, "beta"))
        self.assertIsNone(users.get_google_email("beta")["google_email"])
        self.ack(self.poll()[0])
        fixtures.add_account("beta", "user", t=500)
        self.assertEqual(self.join()["drive_share"]["state"], "grant_failed")
        self.assertFalse(self.poll())
        pool.retry_share(self.pid, "beta", who="alpha")
        self.assertTrue(self.poll()[0]["payload"]["fresh_only"])

    def test_recreated_member_needs_new_folder_sample(self):
        def projects():
            return pool.get_pool(self.pid, for_viewer="beta")["drive_storage"]["projects"]

        def sample(fid):
            row = dict(name="sample", bytes=9, subdirs=[dict(name="private", bytes=9)])
            summary = dict(by_user={"beta": dict(bytes=9, folder_id=fid, project_dirs=[row])})
            pool.save_drive_summary(self.pid, summary, who="alpha")

        self.join()
        sample("folder")
        self.assertEqual(projects(), [])
        self.ack(self.poll()[0])
        sample("folder")
        self.assertEqual(projects()[0]["subdirs"][0]["name"], "private")
        users.remove("beta", by="gamma")
        self.ack(self.poll()[0])
        fixtures.add_account("beta", "user", t=500)
        joined = pool.accept_invite(self.pid, self.invite(), who="beta", google_email="new@example.org")
        self.assertEqual(joined["drive_share"]["state"], "grant_failed")
        self.assertEqual(projects(), [])
        pool.retry_share(self.pid, "beta", who="alpha")
        self.assertEqual(projects(), [])
        self.ack(self.poll()[0], "newfolder")
        self.assertEqual(projects(), [])
        sample("newfolder")
        self.assertEqual(len(projects()), 1)

    def test_cli_and_failure_redaction(self):
        import contextlib
        import io
        import json
        from unittest.mock import patch
        from labmon import __main__ as cli
        self.join()
        grant, = self.poll()
        pl = grant["payload"]
        ack = dict(op="drive_grant", op_id=grant["op_id"], generation=pl["generation"], binding_id=pl["binding_id"],
                   ok=False, error_code="隐私内容", error="隐私内容")
        pool.handle_provider_ack(self.pid, ack, provider_id="local")
        detail = pool.member_management(self.pid, who="alpha")
        self.assertNotIn("隐私内容", str(detail))
        self.assertIn("grant_failed", str(detail))
        pool.retry_share(self.pid, "beta", who="alpha")
        self.ack(self.poll()[0])
        pool.add_member("colab:delta", "beta", who="delta")
        rows = pool.list_pools_for_user("beta")
        pool.attach_my_drive(rows, "beta")
        data = dict(pools=rows, invitations=pool.invitations("beta"))
        with patch.object(cli, "_call", return_value=data), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.cmd_colab(["pools", "--json"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["invitations"][0]["pool_id"], "colab:delta")
        self.assertEqual(result["pools"][0]["my_drive"]["folder_id"], "folder")
        self.assertNotIn("@example.org", str(result))

    def test_business_commit_precedes_outbox_ack_for_both_channels(self):
        from unittest.mock import patch
        from labmon.colab_pool import grab, sharing

        self.join()
        cmd, = self.poll()
        pl = cmd["payload"]
        share = dict(op=cmd["op"], op_id=cmd["op_id"], binding_id=pl["binding_id"], generation=pl["generation"],
                     ok=True, managed_permission=True, folder_id="folder", permission_id="perm")
        agent.provider_enqueue(self.pid, "usage", {}, op_id="metrics")
        agent.provider_poll(self.pid, timeout=0)
        usage = dict(op="usage", op_id="metrics", ok=False)
        for module, handler, body in ((sharing, "apply_ack", share), (grab, "_handle_usage_ack", usage)):
            with patch.object(module, handler, side_effect=sqlite3.OperationalError("事务回滚")):
                with self.assertRaises(sqlite3.OperationalError):
                    pool.handle_provider_ack(self.pid, body, provider_id="local")
            self.assertTrue(agent.provider_op_was_delivered(self.pid, body["op_id"]))
            with patch.object(agent, "_provider_write_outbox_snapshot", side_effect=OSError("确认写盘中断")):
                with self.assertRaises(OSError):
                    pool.handle_provider_ack(self.pid, body, provider_id="local")
            self.assertTrue(agent.provider_op_was_delivered(self.pid, body["op_id"]))
            replay = pool.handle_provider_ack(self.pid, body, provider_id="local")
            self.assertTrue(replay["matched"])
            if body is usage:
                self.assertTrue(replay["detail"]["idempotent_replay"])
            self.assertFalse(pool.handle_provider_ack(self.pid, body, provider_id="local")["matched"])
        self.assertEqual(pool.member_management(self.pid, who="alpha")["active"][-1]["drive_share"]["state"], "shared")

    def test_expired_and_cross_pool_ack(self):
        self.join()
        cmd, = self.poll()
        pl = cmd["payload"]
        ack = dict(op="drive_grant", op_id=cmd["op_id"], binding_id=pl["binding_id"], generation=pl["generation"], ok=True,
                   managed_permission=True, folder_id="folder", permission_id="perm", webViewLink="https://invalid.invalid/")
        with self.assertRaises(pool.ColabPoolError):
            pool.handle_provider_ack("colab:delta", ack, provider_id="local")
        with self.assertRaises(pool.ColabPoolError):
            pool.handle_provider_ack(self.pid, dict(ack, generation=-1), provider_id="local")
        self.assertTrue(agent.provider_op_was_delivered(self.pid, cmd["op_id"]))
        for _ in range(2):
            pool.handle_provider_ack(self.pid, ack, provider_id="local")
        rows = pool.list_pools_for_user("beta")
        pool.attach_my_drive(rows, "beta")
        self.assertNotIn("invalid.invalid", str(rows))
        self.assertIn("drive.google.com/drive/folders/folder", str(rows))

    def test_revoke_after_unknown_write(self):
        self.join()
        cmd, = self.poll()
        pl = cmd["payload"]
        pool.leave_pool(self.pid, who="beta")
        ack = dict(op="drive_grant", op_id=cmd["op_id"], binding_id=pl["binding_id"], generation=pl["generation"],
                   ok=False, uncertain=True, folder_id="folder", error_code="network")
        pool.handle_provider_ack(self.pid, ack, provider_id="local")
        pool.retry_share(self.pid, "beta", who="alpha")
        cmd, = self.poll()
        self.assertEqual(cmd["op"], "drive_revoke")
        self.assertEqual(cmd["payload"]["folder_id"], "folder")
        self.assertIsNone(cmd["payload"]["permission_id"])
        revoke = dict(ack, op=cmd["op"], op_id=cmd["op_id"], ok=True, generation=cmd["payload"]["generation"])
        pool.handle_provider_ack(self.pid, revoke, provider_id="local")
        self.assertEqual(self.poll(), [])

    def test_pending_denies_queue_and_standby_denies_writes(self):
        from unittest.mock import patch
        from labmon import config
        iid = self.invite()
        who = users.Ident("beta", "user", frozenset(["project", "read"]), "token", "session")
        with self.assertRaises(users.Denied):
            users._require_scope(who, users.ACCOUNT)
        with self.assertRaises(pool.ColabPoolError):
            pool.queue_add(who, "demo", self.pid, "jobs.txt", ["job | echo ok"])
        with patch("labmon.lease.primary", return_value=False), self.assertRaises(config.ConfigError):
            pool.accept_invite(self.pid, iid, who=who, google_email="beta@example.org")
        self.assertFalse(self.poll())
        self.assertEqual(len(pool.invitations(who)), 1)

    def test_lost_create_response_retries_same_binding_without_revoking(self):
        self.join()
        cmd, = self.poll()
        payload = cmd["payload"]
        ack = dict(op=cmd["op"], op_id=cmd["op_id"], binding_id=payload["binding_id"], generation=payload["generation"],
                   ok=False, uncertain=True, folder_id="folder", error_code="network")
        pool.handle_provider_ack(self.pid, ack, provider_id="local")
        self.assertTrue(pool.user_delete_block_reason("alpha"))
        pool.retry_share(self.pid, "beta", who="alpha")
        retry, = self.poll()
        self.assertEqual(retry["op"], "drive_grant")
        self.assertTrue(retry["payload"]["previous_attempt"])
        self.ack(retry)
        self.assertFalse(self.poll())

    def test_stable_heartbeat_and_management_query_count(self):
        from labmon.colab_pool import sharing, views
        heartbeat = {"drive_share_ready": True}
        with store.colab_write_tx("构造合成成员") as db:
            queries = []
            db.set_trace_callback(queries.append)
            try:
                views._management_snapshot(db, self.pid, "alpha", {})
                count = len(queries)
                db.executemany("INSERT INTO colab_pool_members VALUES(?,?,'member',1,'alpha')",
                               [(self.pid, f"sample{i}") for i in range(256)])
                queries.clear()
                rows = views._management_snapshot(db, self.pid, "alpha", {})
                self.assertEqual(len(rows["active"]), 257)
                self.assertEqual(len(queries), count)
            finally:
                db.set_trace_callback(None)
        before = store.colab_sig()
        sharing.dispatch(self.pid, heartbeat, 200)
        self.assertEqual(store.colab_sig(), before)

    def test_member_api_without_listener(self):
        """走真实路由和请求分派，隔离 HTTP 输入输出。"""
        from threading import Event
        from types import SimpleNamespace
        from labmon import serve
        handler = object.__new__(serve.Handler)
        handler.server = SimpleNamespace(board=SimpleNamespace(overview=SimpleNamespace(wake=Event())))
        handler._json = lambda code, body, **kwargs: (code, body)
        prefix = f"colab/pools/{self.pid}/members/"
        owner, member = [users.Ident(name, "user", frozenset(["read"]), "cookie", "session") for name in ("alpha", "beta")]

        def post(act, who, **body):
            handler._matched_route = serve.route_of("POST", "/api/"+act)
            handler._body = lambda: body
            return handler._api(act, who)

        _, invite = post(prefix+"add", owner, user="beta")
        self.assertNotIn("pool", invite)
        iid = invite["invite_id"]
        self.assertEqual(handler._get_invitations(member, "")[1]["invitations"][0]["invite_id"], iid)
        self.assertEqual(post(prefix+"accept", member, invite_id=iid, user="alpha")[0], 400)
        self.assertEqual(post(prefix+"accept", owner, invite_id=iid)[0], 403)
        self.assertEqual(post(prefix+"accept", member, invite_id=iid)[0], 400)
        self.assertEqual(post("account/google-email", member, google_email="b@example.org", user="alpha")[0], 400)
        self.assertEqual(post("account/google-email", member, google_email="b@example.org")[0], 200)
        self.assertEqual(handler._get_google_email(member, "")[1]["revision"], 1)
        self.assertEqual(post(prefix+"accept", member, invite_id=iid)[1]["membership"], "active")
        self.ack(self.poll()[0])
        path = "/api/"+prefix[:-1]
        self.assertEqual(handler._get_pool_members(member, path)[0], 403)
        self.assertIn("b@example.org", str(handler._get_pool_members(owner, path)))
        detail = path.removesuffix("/members")
        self.assertIn("webViewLink", str(handler._get_colab_pool(member, detail)))
        self.assertNotIn("webViewLink", str(handler._get_colab_pool(owner, detail)))
        self.assertEqual(post(prefix+"leave", member, user="beta")[0], 400)
        self.assertEqual(post(prefix+"leave", member)[0], 200)
        self.assertEqual(handler._get_colab_pool(member, detail)[0], 403)
        self.assertNotIn("webViewLink", str(handler._get_colab_pools(member, "")))
        self.assertEqual(self.poll()[0]["op"], "drive_revoke")

    def test_pending_invites_count_projection(self):
        """池主在总览与池列表真实投影待确认邀请数，非池主（含管理员成员）绝不泄露该字段。"""
        alpha_id = users.Ident("alpha", "user", frozenset(["read"]), "cookie", "session")
        gamma_id = users.Ident("gamma", "admin", frozenset(["read", "admin"]), "cookie", "session")
        delta_id = users.Ident("delta", "user", frozenset(["read"]), "cookie", "session")

        def by_id(rows, pid):
            return next(p for p in rows if p["pool_id"] == pid)

        self.assertEqual(by_id(pool.overview_pools_for_user(alpha_id), self.pid)["pending_invites_count"], 0)
        self.assertEqual(by_id(pool.list_pools_for_user(alpha_id), self.pid)["pending_invites_count"], 0)
        self.assertEqual(by_id(pool.overview_pools_for_user(delta_id), "colab:delta")["pending_invites_count"], 0)

        iid = self.invite("beta")
        self.assertEqual(by_id(pool.overview_pools_for_user(alpha_id), self.pid)["pending_invites_count"], 1)
        self.assertEqual(by_id(pool.list_pools_for_user(alpha_id), self.pid)["pending_invites_count"], 1)

        self.join("gamma")
        self.assertEqual(by_id(pool.overview_pools_for_user(alpha_id), self.pid)["pending_invites_count"], 1)
        self.assertNotIn("pending_invites_count", by_id(pool.overview_pools_for_user(gamma_id), self.pid))
        self.assertNotIn("pending_invites_count", by_id(pool.list_pools_for_user(gamma_id), self.pid))
        self.assertNotIn("pending_invites_count", pool.get_pool(self.pid, for_viewer=gamma_id))

        pool.withdraw_invite(self.pid, iid, who="alpha")
        self.assertEqual(by_id(pool.overview_pools_for_user(alpha_id), self.pid)["pending_invites_count"], 0)

    def test_revocations_count_projection(self):
        """池主移除最后成员后仍有撤权记录时，生产快照投影 revocations_count > 0 且非池主绝不泄露。"""
        alpha_id = users.Ident("alpha", "user", frozenset(["read"]), "cookie", "session")
        gamma_id = users.Ident("gamma", "admin", frozenset(["read", "admin"]), "cookie", "session")
        delta_id = users.Ident("delta", "user", frozenset(["read"]), "cookie", "session")

        def by_id(rows, pid):
            return next(p for p in rows if p["pool_id"] == pid)

        self.assertEqual(by_id(pool.overview_pools_for_user(alpha_id), self.pid)["revocations_count"], 0)
        self.assertEqual(by_id(pool.overview_pools_for_user(delta_id), "colab:delta")["revocations_count"], 0)

        self.join("beta")
        self.ack(self.poll()[0])
        self.join("gamma")
        self.ack(self.poll()[0])
        pool.remove_member(self.pid, "beta", who="alpha")
        # 仍有在池管理员成员时：池主可见 revocations_count=1，非池主（含管理员成员）剥离该字段
        self.assertEqual(by_id(pool.overview_pools_for_user(alpha_id), self.pid)["revocations_count"], 1)
        self.assertEqual(by_id(pool.list_pools_for_user(alpha_id), self.pid)["revocations_count"], 1)
        self.assertNotIn("revocations_count", by_id(pool.overview_pools_for_user(gamma_id), self.pid))
        self.assertNotIn("revocations_count", by_id(pool.list_pools_for_user(gamma_id), self.pid))
        self.assertNotIn("revocations_count", pool.get_pool(self.pid, for_viewer=gamma_id))

        # 移除最后一位其他成员后退回单人池：revoke_pending -> revoke_failed -> external_access 均与 member_management 同口径
        pool.remove_member(self.pid, "gamma", who="alpha")
        rev_cmds = self.poll()
        self.assertEqual(len(rev_cmds), 1)
        pl = rev_cmds[0]["payload"]
        pool.handle_provider_ack(
            self.pid,
            dict(op=rev_cmds[0]["op"], op_id=rev_cmds[0]["op_id"], generation=pl["generation"],
                 binding_id=pl["binding_id"], ok=False, error_code="network"),
            provider_id="local",
        )
        snap_own = by_id(pool.overview_pools_for_user(alpha_id), self.pid)
        self.assertFalse(snap_own["shared"])
        self.assertEqual(snap_own["revocations_count"], len(pool.member_management(self.pid, who=alpha_id)["revocations"]))
        self.assertGreaterEqual(snap_own["revocations_count"], 1)

        # 撤权成功且标记 external_access（外部访问提醒）仍计入；普通撤权完成后归 0
        with store.colab_write_tx("模拟外部访问提醒") as db:
            db.execute("UPDATE colab_drive_shares SET state='revoked', error_code='external_access' WHERE pool_id=? AND user='beta'", (self.pid,))
            db.execute("UPDATE colab_drive_shares SET state='revoked', error_code=NULL WHERE pool_id=? AND user='gamma'", (self.pid,))
        self.assertEqual(by_id(pool.overview_pools_for_user(alpha_id), self.pid)["revocations_count"], 1)
        with store.colab_write_tx("清理外部访问提醒") as db:
            db.execute("UPDATE colab_drive_shares SET error_code=NULL WHERE pool_id=? AND user='beta'", (self.pid,))
        self.assertEqual(by_id(pool.overview_pools_for_user(alpha_id), self.pid)["revocations_count"], 0)

    def test_has_custom_config_projection(self):
        """池主保存任意非默认并发/保护/抢卡策略后均由后端唯一投影 has_custom_config，非池主剥离。"""
        alpha_id = users.Ident("alpha", "user", frozenset(["read"]), "cookie", "session")
        gamma_id = users.Ident("gamma", "admin", frozenset(["read", "admin"]), "cookie", "session")
        delta_id = users.Ident("delta", "user", frozenset(["read"]), "cookie", "session")

        def mine():
            return next(p for p in pool.overview_pools_for_user(alpha_id) if p["pool_id"] == self.pid)

        self.assertFalse(mine()["has_custom_config"])
        self.assertFalse(next(p for p in pool.overview_pools_for_user(delta_id) if p["pool_id"] == "colab:delta")["has_custom_config"])

        cases = [
            ({"max_concurrent": 1}, {"max_concurrent": 5}),
            ({"default_timeout_min": 60}, {"default_timeout_min": 360}),
            ({"idle_release_s": 0}, {"idle_release_s": 3600}),
            ({"label": "我的训练池"}, {"label": ""}),
            ({"require_drive_sync": False}, None),
        ]
        for patch, reset in cases:
            pool.update_pool_config(self.pid, patch, who=alpha_id)
            self.assertTrue(mine()["has_custom_config"], f"保存 {patch!r} 后应投影 has_custom_config=True")
            if reset is not None:
                pool.update_pool_config(self.pid, reset, who=alpha_id)
                self.assertFalse(mine()["has_custom_config"], f"还原 {reset!r} 后应回到 has_custom_config=False")

        self.join("gamma")
        self.assertNotIn("has_custom_config", next(p for p in pool.overview_pools_for_user(gamma_id) if p["pool_id"] == self.pid))
        self.assertNotIn("has_custom_config", pool.get_pool(self.pid, for_viewer=gamma_id))

        pool.update_colab_grab_settings("colab:delta", {"interval_s": 180}, who=delta_id)
        self.assertTrue(next(p for p in pool.overview_pools_for_user(delta_id) if p["pool_id"] == "colab:delta")["has_custom_config"])

    def test_token_expired_and_auth_errors_auto_retry_grant_and_revoke(self):
        """#1239：token_expired / oauth_client_missing 经 DriveSetup.execute -> apply_ack 保留 next_retry_at，重登后 _due 自动重新派发共享与离池撤权。"""
        from labmon import colab_drive as CD, colab_drive_setup as CDSU
        from labmon.colab_pool import sharing

        self.join("beta")
        cmd, = self.poll()
        setup_svc = CDSU.DriveSetup(self.pid)
        setup_svc.client = type("_C", (), {"get_folder_capabilities": lambda _s, _f: (_ for _ in ()).throw(CD.DriveAuthError("invalid_grant", code="token_expired"))})()
        setup_svc.users_id = "users-dir"
        ack = setup_svc.execute(cmd["op"], cmd["payload"], type("_S", (), {"drive_attempt": lambda _s, _o: ""})(), cmd["op_id"])
        self.assertEqual((ack["ok"], ack["error_code"]), (False, "token_expired"))
        sharing.apply_ack(self.pid, ack, now=100)
        with store.colab_read_conn() as conn:
            row = sharing._one(conn, "pool_id=? AND user=?", (self.pid, "beta"))
            self.assertEqual((row["state"], row["error_code"]), ("grant_failed", "token_expired"))
            self.assertIsNotNone(row["next_retry_at"])
            self.assertIsNone(sharing._due(conn, self.pid, row["next_retry_at"] - 1))
            self.assertEqual(sharing._due(conn, self.pid, row["next_retry_at"])["user"], "beta")

        sharing.dispatch(self.pid, {"drive_share_ready": True}, row["next_retry_at"])
        self.ack(self.poll()[0])
        pool.leave_pool(self.pid, who="beta")
        rev_cmd, = self.poll()
        sharing.apply_ack(self.pid, dict(op="drive_revoke", op_id=rev_cmd["op_id"], binding_id=rev_cmd["payload"]["binding_id"],
                                         generation=rev_cmd["payload"]["generation"], ok=False, error_code="oauth_client_missing"), now=200)
        with store.colab_read_conn() as conn:
            r_rev = sharing._one(conn, "pool_id=? AND user=?", (self.pid, "beta"))
            self.assertEqual((r_rev["state"], r_rev["error_code"]), ("revoke_failed", "oauth_client_missing"))
            self.assertIsNotNone(r_rev["next_retry_at"])
        sharing.dispatch(self.pid, {"drive_share_ready": True}, r_rev["next_retry_at"])
        retry_rev, = self.poll()
        self.assertEqual(retry_rev["op"], "drive_revoke")
        self.ack(retry_rev)

        self.join("gamma")
        g_cmd, = self.poll()
        sharing.apply_ack(self.pid, dict(op="drive_grant", op_id=g_cmd["op_id"], binding_id=g_cmd["payload"]["binding_id"],
                                         generation=g_cmd["payload"]["generation"], ok=False, error_code="recipient_invalid"), now=300)
        with store.colab_read_conn() as conn:
            self.assertIsNone(sharing._one(conn, "pool_id=? AND user=?", (self.pid, "gamma"))["next_retry_at"])

    def test_unconnected_vs_legacy_provider_capabilities(self):
        """#1283：从未接入供给端的新池不误标 upgrade_required，曾接入过的旧版心跳（即使后续离线）仍标待升级。"""
        alpha_id = users.Ident("alpha", "user", frozenset(["read"]), "cookie", "session")
        beta_id = users.Ident("beta", "user", frozenset(["read"]), "cookie", "session")
        self.join("beta")

        def view_pool(who):
            return next(p for p in pool.overview_pools_for_user(who) if p["pool_id"] == self.pid)

        # 1. 从未连入过供给端：setup_required 且无旧版 guard_version，绝不误挂 upgrade_required
        p_new = view_pool(alpha_id)
        self.assertEqual(p_new["drive_setup_code"], "setup_required")
        self.assertIsNone(p_new["provider_info"]["last_seen"])
        self.assertIsNone(p_new["provider_info"]["guard_version"])
        self.assertEqual(view_pool(beta_id)["drive_setup_code"], "setup_required")

        # 2. 收到旧版心跳（无 drive_share_protocol=1 与 guard_version）后：标记 upgrade_required 与 guard_version=0
        pool.handle_provider_heartbeat(self.pid, dict(sessions=[], reconciled=True), provider_id="legacy", t=1000.0)
        p_leg = view_pool(alpha_id)
        self.assertEqual(p_leg["drive_setup_code"], "upgrade_required")
        self.assertEqual(p_leg["drive_share_protocol"], 0)
        self.assertEqual(p_leg["provider_info"]["guard_version"], 0)
        self.assertEqual(p_leg["provider_info"]["last_seen"], 1000.0)

        # 3. 该旧版供给端随后离线：last_seen 仍在，依然准确识别为 upgrade_required
        pstat_off = agent.provider_status(self.pid, t=2000.0)
        self.assertFalse(pstat_off["online"])
        self.assertEqual(pstat_off["drive_setup_code"], "upgrade_required")
        self.assertEqual(pool.pool_host_summary(self.pid, t=2000.0)["provider_info"]["drive_setup_code"], "upgrade_required")
