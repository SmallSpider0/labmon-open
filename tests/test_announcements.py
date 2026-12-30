"""公告使用真实路由、权限、调度配置与本地状态，全程不监听端口。"""
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest import mock

from labmon import __main__ as cli, announcements as an, config, lease, maint, overview, projects, serve, state, users, util
from tests import fixtures
from tests.sizes import SmallTest


class AnnouncementsTest(SmallTest):
    def setUp(self):
        self.root = fixtures.isolated(self, reset_overview=True, fake_gpus="")
        self.now = int(util.now())
        self.clock = self.enterContext(util.freeze_clock(self.now))
        self.admin = {"Authorization": "Bearer " + fixtures.make_token()}
        self.member = {"Authorization": "Bearer " + fixtures.make_token("alice", "user", ("project",))}
        self.who = users.check(self.member, "read")

    def request(self, suffix="", *, headers=None, entry="lan", method="POST", **fields):
        h = object.__new__(serve.Handler)
        h.command, h.headers = method, headers or self.admin
        h.server = SimpleNamespace(entry=entry, board=SimpleNamespace(min_client_commit=None))
        h._body = lambda: fields
        h._json = mock.Mock()
        act = "announcements" + suffix
        path = "/api/" + act
        who = h._allow(path)
        if who:
            if method == "POST":
                h._api(act, who)
            else:
                getattr(h, h._matched_route.handler)(who, path)
        return h._json.call_args.args

    def test_permissions_and_strict_write(self):
        for path in ("", "/update", "/remove"):
            self.assertEqual(self.request(path, headers=self.member)[0], 403)
            self.assertEqual(self.request(path, entry="public")[0], 404)
        self.assertEqual(self.request("/remove", id="absent")[0], 404)
        with mock.patch.object(lease, "primary", return_value=False), mock.patch.object(lease, "text", return_value="备用"):
            self.assertEqual(self.request(body="提醒")[0], 409)
        with mock.patch.object(lease, "need", side_effect=config.ConfigError("备用")):
            self.assertEqual(self.request(body="提醒")[0], 409)
        path = state.state_dir() / "announcements.json"
        state.write_atomic(path, "{")
        self.assertEqual(self.request(body="提醒")[0], 409)
        self.assertEqual(path.read_text(encoding="utf-8"), "{")

    def test_validation_and_update(self):
        for link in ("javascript:alert(1)", "//example.org", "/\\x", "data:text/plain,x", "https:///"):
            self.assertEqual(self.request(body="提醒", link=link)[0], 400)
        for fields in (dict(body=" "), dict(body="文"*501), dict(title="题"*81), dict(scope="team"), dict(scope="host:.."),
                       dict(level="urgent"), dict(level="urgent", ends_at=self.now+86401), dict(starts_at=True)):
            self.assertEqual(self.request(**{"body": "提醒", **fields})[0], 400)
        code, res = self.request(level="urgent", body="提醒", ends_at=self.now+86400, link="#/hosts", dismissible=True)
        self.assertEqual(code, 200)
        self.assertEqual(self.request("/update", id=res["id"], body="更正", link="https://example.org")[0], 200)
        row = self.request(method="GET")[1]["all"][0]
        self.assertFalse(row["dismissible"])
        self.assertEqual(row["body"], "更正")
        self.assertEqual(self.request("/remove", id=res["id"])[0], 200)
        self.assertEqual(self.request(method="GET")[1]["all"], [])

    def test_window_cache_and_maintenance(self):
        state.save_json(state.state_dir() / "snapshot.json", {"hosts": [], "generated": self.now})
        self.assertEqual(self.request(body="预告", starts_at=self.now+10, ends_at=self.now+20)[0], 200)
        self.assertEqual(len(self.request(method="GET")[1]["all"]), 1)
        self.assertEqual(self.request(method="GET", headers=self.member)[1], {"announcements": []})

        def active():
            packed = serve._overview_packed(self.who)
            return json.loads(serve._packed_raw(packed))["announcements"]

        self.assertFalse(active())
        self.clock.advance(10)
        self.assertEqual(active()[0]["body"], "预告")
        self.clock.advance(10)
        self.assertFalse(active())
        maint.start(self.now+60, "boss")
        row = active()[0]
        self.assertEqual(row["source"], "maint")
        self.assertFalse(row["dismissible"])
        self.assertNotIn("boss", json.dumps(row))
        self.assertEqual((row["title"], row["body"], row["ends_at"]),
                         ("看板计划维护", "维护期间看板可能短暂不可用。", self.now+60))
        maint.stop("boss")
        self.assertFalse(active())
        maint.start(self.now+60, "hostmaint", owner="a")
        row = active()[0]
        self.assertEqual((row["source"], row["title"]), ("maint", "看板计划维护"))
        self.assertEqual(row["body"], "宿主机维护重启中，预计几分钟内恢复，完成后自动解除。")
        self.assertIsNone(row["ends_at"])
        self.assertEqual(maint.until(), self.now+60)
        maint.start(self.now+60, "boss")
        self.assertEqual(active()[0]["ends_at"], self.now+60)
        self.clock.advance(40)
        self.assertFalse(active())
        maint.start(self.now+120, "hostmaint", owner="b")
        self.assertNotEqual(active()[0]["id"], row["id"])

    def test_scopes_pause_and_push(self):
        fixtures.touch_changed(config.hosts_file(), "".join(
            f'[[hosts]]\nid = "{hid}"\nssh = "demo@192.0.2.{i}"\nshare_host = true\n'
            for i, hid in enumerate(("h1", "h2"), 1)
        ) + '[pools.lab]\nhosts = ["h1", "h2"]\nmembers = ["alice"]\n')
        other = {"Authorization": "Bearer " + fixtures.make_token("bob", "user", ("read",))}
        config.set_target_pause("pool:lab", "add", until=self.now+600, by="boss",
                                allow_projects=["hidden-demo"], reason="hidden-demo")
        h = config.active_hosts()[0]
        raw = dict(status=fixtures.fake_status(t=self.now, host=h["id"]), events=[], usage=[], host_time=self.now)
        gathered = ({h["id"]: h}, {}, {"ok": True, "since": None}, {h["id"]: (raw, None)})
        with mock.patch.object(overview, "_gather_hosts", return_value=gathered):
            snap = overview.collect([], use_ssh=False, write_html=False)
        with mock.patch.object(an.service, "notify") as send:
            self.assertEqual(self.request(body="池调整", scope="pool:lab", notify=True)[0], 200)
            self.assertEqual(set(send.call_args.kwargs["to"]), {"boss", "alice"})
            send.assert_called_once()
        self.request(body="主机提醒", scope="host:h1", level="warn")
        self.request(body="内部", scope="host:private")
        self.request(body="紧急", level="urgent", ends_at=self.now+200)
        view = users.view(self.who, snap, lite=True)
        rows = view["announcements"]
        self.assertNotIn("announcements_all", view)
        self.assertEqual([r["level"] for r in rows], ["urgent", "warn", "warn", "info"])
        self.assertEqual(rows[1]["source"], "target_pause")
        self.assertEqual(rows, self.request(method="GET", headers=self.member)[1]["announcements"])
        for word in ("hidden-demo", "boss", "private"):
            self.assertNotIn(word, json.dumps(rows))
        self.assertEqual([r["body"] for r in self.request(method="GET", headers=other)[1]["announcements"]], ["紧急"])
        self.clock.advance(600)
        self.assertNotIn("target_pause", json.dumps(users.view(self.who, snap)["announcements"]))

    def test_host_audience_and_management(self):
        admin = users.check(self.admin, "admin")
        member = self.who.name
        fixtures.touch_changed(config.hosts_file(), "".join(
            f'[[hosts]]\nid="{hid}"\nssh="demo@{hid}.invalid"\nstandalone=true\n{extra}\n'
            for hid, extra in (("own", f'owner="{admin.name}"'), ("other", f'owner="{member}"'),
                               ("shared", f'owner="{member}"\nusers=["{admin.name}"]'), ("public", ""))
        ))
        entries = [fixtures.host_entry(h, fixtures.fake_status(t=self.now, host=h["id"]), now=self.now)
                   for h in config.active_hosts()]
        snap = {"hosts": entries, "generated": self.now}
        state.save_json(state.state_dir() / "snapshot.json", snap)
        scopes = {"host:other", "host:shared", "host:own", "host:public", "host:unknown", "pool:lab", "all"}
        excluded = {"host:other", "host:shared"}
        for scope in sorted(scopes):
            self.assertEqual(self.request(body=scope, scope=scope)[0], 200)
            recipients = an._recipients(scope)
            self.assertEqual(admin.name in recipients, scope not in excluded, scope)
            self.assertEqual(member in recipients, scope in excluded | {"all"}, scope)
        view = users.view(admin, snap, lite=True)
        self.assertEqual({r["scope"] for r in view["announcements_all"]}, scopes)
        self.assertEqual({r["scope"] for r in view["announcements"]}, scopes - excluded)
        self.assertEqual(self.request(method="GET")[1]["announcements"], view["announcements"])
        self.assertEqual({r["scope"] for r in an.cache_sig(admin)[1]}, scopes - excluded)
        ordinary = self.request(method="GET", headers=self.member)[1]
        self.assertEqual({r["scope"] for r in ordinary["announcements"]}, excluded | {"all"})
        self.assertNotIn("all", ordinary)

    def test_consecutive_pushes(self):
        with mock.patch.object(an.service, "notify") as send:
            for scope in ("host:first", "host:second", "all"):
                self.assertEqual(self.request(scope=scope, body=scope, notify=True)[0], 200)
            self.assertEqual(self.request(body=" ", notify=True)[0], 400)
            self.assertEqual(self.request(body="提醒", headers=self.member, notify=True)[0], 403)
            self.assertEqual(send.call_count, 3)
            self.assertEqual(len(self.request(method="GET")[1]["all"]), 3)

    def test_cli_commands(self):
        def call(method, path, body=None, **kw):
            code, data = self.request(path.removeprefix("/api/announcements"), method=method, **(body or {}))
            self.assertEqual(code, 200, data)
            return data

        with mock.patch.object(cli.client, "call", side_effect=call), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.cmd_announce(["add", "--level", "urgent", "--body", "调整", "--duration", "24h"]), 0)
            key = out.getvalue().strip()
            self.assertEqual(cli.cmd_announce(["ls", "--all", "--json"]), 0)
            row = json.loads(out.getvalue().splitlines()[1])[0]
            self.assertEqual(row["id"], key)
            self.assertEqual(row["ends_at"] - row["starts_at"], 86400)
            self.assertEqual(cli.cmd_announce(["ls"]), 0)
            self.assertIn(" 至 ", out.getvalue())
            self.assertEqual(cli.cmd_announce(["rm", key]), 0)
            self.assertFalse(call("GET", "/api/announcements")["all"])

    def test_status_check_wait_hint(self):
        self.request(body="轻提示", level="warn")
        self.request(body="无提示")
        h = object.__new__(serve.Handler)
        h.connection, h.wfile, h._json = mock.Mock(), mock.Mock(), mock.Mock()
        h.server = SimpleNamespace(board=SimpleNamespace(shutdown_ev=None))
        h.headers = {}
        h._client_version = lambda: (None, "ok")
        h._board_urls_info = lambda: dict(lan="", public="", public_exact=False)
        with mock.patch.object(serve.WT, "wait", return_value={"done": True}):
            h._api_wait("wait", {"project": "demo"}, self.who)
        res = h._json.call_args.args[1]
        self.assertEqual(len(res["announcements"]), 2)
        res.update(rc=0, data={"ok": True})
        cfg = state.state_root() / "monitor.toml"
        cfg.write_text('id = "demo"\n', encoding="utf-8")
        with (mock.patch.object(cli.client, "call", return_value=res), mock.patch.object(cli, "_sync", return_value={"act": "ok"}),
              mock.patch.object(cli.client, "session_id", return_value=None), mock.patch.object(cli.dist, "version", return_value="test"),
              mock.patch.object(cli.PS, "status"), mock.patch.object(cli.PS, "say", return_value="同步"),
              mock.patch.object(cli.dist, "skill_problem_hint", return_value=None), mock.patch.object(cli.client, "sync_public_server"),
              redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
            self.assertEqual(cli.cmd_read(["status", "demo", "--json"]), 0)
            self.assertEqual(json.loads(out.getvalue()), {"ok": True})
            self.assertFalse(err.getvalue())
            self.assertEqual(cli.cmd_read(["status", "demo"]), 0)
            self.assertIn("轻提示", err.getvalue())
            res["announcements"].append(dict(id="next", level="urgent", body="第二条"))
            self.assertEqual(cli.cmd_check(str(cfg)), 0)
            self.assertIn("第二条", err.getvalue())
            self.assertEqual(cli._wait_poll(str(cfg), [], False, {"id": "demo"}, 30, {}), 0)
            self.assertEqual(err.getvalue().count("轻提示"), 1)
            self.assertEqual(err.getvalue().count("第二条"), 1)
            self.assertNotIn("无提示", err.getvalue())

    def test_scheduled_push_and_early_removal(self):
        with mock.patch.object(an.service, "notify") as send:
            removed = self.request(body="已撤", starts_at=self.now+10, notify=True)[1]["id"]
            self.request("/remove", id=removed)
            self.request(body="预告", starts_at=self.now+10, notify=True)
            self.request(body="同时", starts_at=self.now+10, notify=True)
            an.push_due()
            self.clock.advance(10)
            with mock.patch.object(lease, "primary", return_value=False):
                an.push_due()
            send.assert_not_called()
            an.push_due()
            self.assertEqual(send.call_count, 2)
            an.push_due()
            self.assertEqual(send.call_count, 2)
            for body in ("预告", "同时"):
                self.assertTrue(any(body in c.args[0][0] for c in send.call_args_list))

    def test_project_page_and_host_pause(self):
        projects.put_config("demo", 'id = "demo"\ntitle = "示例"\n', owner="alice")
        proj = serve.Project("demo")
        state.save_json(proj.out / "snapshot.json", {"hosts": []})
        fixtures.touch_changed(config.hosts_file(), '[[hosts]]\nid="solo"\nssh="demo@192.0.2.1"\n'
                               'share_host=true\nstandalone=true\nusers=["alice"]\n')
        config.set_target_pause("solo", "add", by="boss", until=self.now+300)
        host = config.active_hosts()[0]
        entry = fixtures.host_entry(host, fixtures.fake_status(t=self.now, host="solo"), now=self.now)
        snap = {"hosts": [entry], "target_pause": config.sched()["target_pause"]}
        state.save_json(state.state_dir() / "snapshot.json", snap)
        self.request(body="维护预告", starts_at=self.now+300, scope="host:solo")

        def page(who):
            return json.loads(serve._packed_raw(serve._proj_snap_entry(proj, viewer=who)[1]))

        self.assertEqual(page(self.who)["announcements"][0]["source"], "target_pause")
        self.assertNotIn("announcements_all", page(self.who))
        # 仅总览更新，同一暂停目标改了截止时间也要刷新项目横幅。
        snap["target_pause"]["solo"]["until"] = self.now + 200
        state.save_json(state.state_dir() / "snapshot.json", snap)
        self.assertEqual(page(self.who)["announcements"][0]["ends_at"], self.now + 200)
        self.assertEqual(len(page(users.check(self.admin, "admin"))["announcements_all"]), 1)
        self.clock.advance(300)
        self.assertEqual([r["body"] for r in page(self.who)["announcements"]], ["维护预告"])
        self.assertNotIn("announcements", state.load_json(proj.out / "snapshot.json", {}))
