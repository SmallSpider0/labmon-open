"""API、CLI 与公告共用离线请求，不监听端口。"""
import io
import json
import os
import re
import time
from contextlib import redirect_stdout, redirect_stderr
from http.client import HTTPMessage
from types import SimpleNamespace
from unittest import mock

from labmon import __main__ as cli, api, client, i18n, lease, maint, serve, state, users
from tests import fixtures
from tests.sizes import MediumTest, SmallTest


class ApiLanguageTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self, primary=True, reset_overview=True)
        self.enterContext(mock.patch.object(serve, "log"))
        self.admin = fixtures.make_token()
        self.member = fixtures.make_token("member", "user", ("read",))

    def test_session_and_denials(self):
        with mock.patch.dict(os.environ, LABMON_LANG="en"):
            for headers, text in [({}, "要先登录"), ({"Accept-Language": "fr,en;q=.8,zh;q=.4"}, "Sign in first.")]:
                code, _, raw = fixtures.memory_request("/api/me", None, headers=headers)
                self.assertEqual((code, json.loads(raw)), (401, {"error": text}))
        with users._edit() as d:
            d["users"]["member"]["lang"] = "en"
        for override, expected in [("", "Only administrators"), ("EN", "Only administrators"),
                                   ("zh-CN", "只有管理员"), ("zh-CN,en", "Only administrators")]:
            headers = {"Accept-Language": "zh", "X-Labmon-Lang": override}
            code, _, raw = fixtures.memory_request("/api/announcements", self.member, headers=headers, body={})
            self.assertEqual(code, 403)
            self.assertIn(expected, json.loads(raw)["error"])
        self.assertEqual(users._read()["users"]["member"]["lang"], "en")

    def test_gate_reuse(self):
        handler = object.__new__(serve.Handler)
        handler.server = SimpleNamespace(dport=80, hosts={("localhost", 80)}, entry="lan", board=SimpleNamespace(min_client_commit=None))
        handler.path = "/api/me"
        handler.command = "GET"
        handler.headers = HTTPMessage()
        handler.headers["Host"] = "localhost"
        handler.headers["Authorization"] = "Bearer " + self.admin
        with users._edit() as d:
            d["users"]["boss"]["lang"] = "en"
        self.assertTrue(handler._gate())
        self.assertTrue(handler._allow("/api/me"))
        self.assertEqual(handler._lang, "en")
        del handler.headers["Authorization"]
        self.assertTrue(handler._gate())
        with mock.patch.object(handler, "_send") as send:
            self.assertFalse(handler._allow("/api/me"))
        self.assertEqual(json.loads(send.call_args.args[1]), {"error": "要先登录"})

    def test_status_and_standby(self):
        headers = {"Accept-Language": "en"}
        for action, body, status, text in [("", {}, 400, "announcement text"),
                                            ("/remove", {"id": "gone"}, 404, "not found")]:
            code, _, raw = fixtures.memory_request("/api/announcements" + action, self.admin, headers=headers, body=body)
            self.assertEqual(code, status)
            self.assertIn(text, json.loads(raw)["error"])
        with mock.patch.object(lease, "primary", return_value=False), mock.patch.object(lease, "text", return_value=""):
            code, _, raw = fixtures.memory_request("/api/announcements", self.admin, headers=headers, body={})
        self.assertEqual(code, 409)
        self.assertEqual(json.loads(raw), {"standby": True, "error": "This dashboard is on standby. Use the primary for changes."})

    def test_announcements_cache(self):
        snap = {"hosts": [], "generated": time.time(), "projects": []}
        state.save_json(state.state_dir() / "snapshot.json", snap)
        fixtures.memory_request("/api/announcements", self.admin, body={"title": "人工", "body": "原文"})
        maint.start(time.time() + 600, "boss")
        for path in ("/overview.json", "/api/announcements"):
            etag = None
            for lang, title in [("en", "Scheduled dashboard maintenance"), ("zh", "看板计划维护"), ("en", "Scheduled dashboard maintenance")]:
                code, headers, raw = fixtures.memory_request(path, self.admin, etag=etag, headers={"Accept-Language": lang})
                self.assertEqual(code, 200)
                system, manual = json.loads(raw)["announcements"]
                self.assertEqual(system["title"], title)
                self.assertEqual((manual["title"], manual["body"]), ("人工", "原文"))
                etag = headers.get("ETag")
                if path == "/overview.json":
                    self.assertTrue(etag)
        self.assertEqual(state.snapshot(), snap)

    def test_server_cli(self):
        with mock.patch.object(serve, "report", return_value="r-1"):
            code, _, raw = fixtures.memory_request("/api/report", self.admin, headers={"Accept-Language": "en"},
                                                   body={"title": "用户输入", "evidence": "日志"})
        self.assertEqual((code, json.loads(raw)), (201, {"out": "[labmon] Submitted report r-1\n", "rc": 0, "report_id": "r-1"}))
        with mock.patch.object(users, "visible_project_owners", return_value={"样例": "boss"}), \
                mock.patch.object(api.PJ, "archived", return_value={"样例": {"title": "标题"}}):
            results = [json.loads(fixtures.memory_request("/api/projects", self.admin, headers={"Accept-Language": lang})[2])
                       for lang in ("zh", "en")]
        self.assertEqual(results[0]["data"], results[1]["data"])
        self.assertIn("样例\t标题\tMine\tArchived", results[1]["out"])

    def test_localize_host_preserves_win_maint_ready(self):
        from labmon import caps as CP
        han = r"[\u4e00-\u9fff]"
        prof = CP.CAP_PROFILES["scm_self"]
        ready_entry = {**prof.cfg, "id": "win-ready", "status": prof.runtime_status, "win_maint_ready": True}
        not_ready_entry = {**prof.cfg, "id": "win-off", "status": prof.runtime_status, "win_maint_ready": False}
        CP.attach_caps(ready_entry, prof.cfg)
        CP.attach_caps(not_ready_entry, prof.cfg)
        self.assertNotIn("win_maint_task", ready_entry["unsupported"])
        self.assertIn("win_maint_task", not_ready_entry["unsupported"])
        snap = {"generated": time.time(), "hosts": [ready_entry, not_ready_entry], "projects": []}
        boss_en = users.Ident(name="boss", role="admin", scopes=users.ROLE_SCOPES["admin"], via="token", key="k-en", lang="en")
        en_view = users.view(boss_en, snap)
        by_id = {h["id"]: h for h in en_view["hosts"]}
        self.assertNotIn("win_maint_ready", by_id["win-ready"])
        self.assertNotIn("win_maint_task", by_id["win-ready"]["unsupported"])
        self.assertIn("win_maint_task", by_id["win-off"]["unsupported"])
        for h in by_id.values():
            for why in h["unsupported"].values():
                self.assertNotRegex(why, han)
            for tg in h["tags"]:
                self.assertNotRegex(tg["text"] + tg["tip"], han)
        # 无 raw_host 的直接调用也不得翻转原有支持/不支持键集。
        cleaned = users._clean_host(ready_entry, set(), admin=True)
        self.assertNotIn("win_maint_task", users._localize_host(cleaned, "en")["unsupported"])
        # 池授权撤销分支重算 caps 时同样保留原主机 win_maint_ready。
        pooled = {**ready_entry, "id": "win-pool", "pool_id": "p1", "pool_label": "Pool 1"}
        CP.attach_caps(pooled, {**prof.cfg, "id": "win-pool"}, pool_map={"p1": {"id": "p1", "hosts": ["win-pool"], "label": "Pool 1"}})
        revoked = users._clean_host(pooled, set(), vis_pools=set())
        self.assertNotIn("win_maint_task", revoked["unsupported"])
        self.assertNotIn("win_maint_task", users._localize_host(revoked, "en")["unsupported"])


class CliLanguageTest(SmallTest):
    def setUp(self):
        self.enterContext(mock.patch.object(cli.dist, "hold_version"))
        self.enterContext(mock.patch.object(cli.dist, "version", return_value="test"))
        self.enterContext(mock.patch.dict(os.environ, LABMON_LANG="", LC_ALL="", LANG="en_US.UTF-8"))

    def test_boundary_is_shallow(self):
        for message, expected in [("没有主机 gpu-1", "Host gpu-1 not found."),
                                  ("任务 t1 状态已变化，请刷新后重试", "Task t1 changed. Refresh and retry."),
                                  ("这个令牌没有「项目」或「管理员」权限", "Token lacks permission: Project or Administrator."),
                                  ("title 须为不超过 80 字的文本", "title must be text of at most 80 characters."),
                                  ("诊断：没有主机 x", "诊断：没有主机 x")]:
            raw = {"error": message, "ver": 2, "extra": {"error": message}}
            self.assertIs(i18n.localize_response(400, raw, "zh-CN"), raw)
            self.assertIs(i18n.localize_response(200, raw, "en"), raw)
            result = i18n.localize_response(400, raw, "en")
            self.assertEqual(result, {**raw, "error": expected})
            self.assertEqual(raw["error"], message)
            self.assertIs(raw["extra"], result["extra"])

    def test_early_dispatch_and_locale(self):
        with mock.patch.object(cli, "cmd_queue", side_effect=lambda args: (args, i18n.cli_headers())):
            tail = ["--", "--lang", "zh-CN"]
            for pref, env, lc, expected in [("auto", "", "", "en"), ("auto", "", "POSIX", "zh-CN"),
                                             ("auto", "C", "en", "zh-CN"), ("auto", "de", "en", "zh-CN"),
                                             ("auto", "en", "zh", "en"), ("zh-CN", "en", "", "zh-CN"), ("en", "zh", "", "en")]:
                with mock.patch.dict(os.environ, LABMON_LANG=env, LC_ALL=lc):
                    args, headers = cli.main(["--lang", pref, "queue", *tail])
                    self.assertEqual(args, tail)
                    self.assertEqual(headers["Accept-Language"], expected)
                    self.assertEqual(headers.get("X-Labmon-Lang"), None if pref == "auto" else pref)
                    self.assertEqual(os.environ["LABMON_LANG"], env)
                    self.assertEqual(i18n.CLI_PREF.get(), "auto")

    def test_retry_headers_and_json(self):
        responses = []
        data = [{"state": "已归档", "name": "原样"}]
        for code, obj in [(409, {"standby": True, "error": "Standby"}), (200, {"rc": 4, "out": "unused", "err": "提示", "data": data})]:
            response = mock.MagicMock()
            response.__enter__.return_value = SimpleNamespace(status=code, headers={}, read=lambda obj=obj: json.dumps(obj).encode())
            responses.append(response)
        servers = [{"url": "https://" + name + ".invalid", "ctx": None} for name in ("a", "b")]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(client, "servers", return_value=servers), mock.patch.object(client, "token", return_value=""), \
                mock.patch.object(client, "opener") as opener, redirect_stdout(out), redirect_stderr(err):
            opener.return_value.open.side_effect = responses
            rc = cli.main(["--lang=en", "project", "list", "--json"])
        self.assertEqual((rc, json.loads(out.getvalue()), err.getvalue()), (4, data, "提示"))
        self.assertEqual(opener.return_value.open.call_count, 2)
        for call in opener.return_value.open.call_args_list:
            req = call.args[0]
            self.assertEqual(req.get_header("Accept-language"), "en")
            self.assertEqual(req.get_header("X-labmon-lang"), "en")

    def test_non_idempotent_standby(self):
        servers = [{"url": name} for name in ("a", "b")]
        standby = {"standby": True, "error": "Standby"}
        with mock.patch.object(client, "servers", return_value=servers), mock.patch.object(client, "_once") as once:
            once.return_value = (409, standby, {})
            with self.assertRaises(client.Failed) as caught:
                client.call("POST", "/test", {}, auth_token="", patience=0)
            self.assertEqual((once.call_count, caught.exception.code), (2, 409))
            once.reset_mock()
            once.return_value = (409, {**standby, "data": []}, {})
            with self.assertRaisesRegex(client.Failed, "Check the result"):
                client.call("POST", "/test", {}, auth_token="")
            self.assertEqual(once.call_count, 1)

    def test_help_login_and_reply(self):
        with redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as done:
            cli.main(["--lang", "en", "--help"])
        self.assertEqual(done.exception.code, 0)
        self.assertIn("--lang", out.getvalue())
        self.assertNotRegex(out.getvalue(), "[一-鿿]")
        with mock.patch.dict(os.environ, LABMON_TOKEN=""):
            self.assertIn("admin token", client.login_hint(True))
        result = {"rc": 2, "usage": "--par 只用于 worker add", "out": "[labmon] 完成\n", "err": "[labmon] 没有主机 h\n", "data": ["完成"]}
        self.assertEqual(i18n.cli_response(result, "en"), {**result, "usage": "--par is only valid for worker add.",
                                                           "out": "[labmon] Done\n", "err": "[labmon] Host h not found.\n"})
        self.assertIs(i18n.cli_response(result, "zh-CN"), result)

    def test_help_lists_report_and_subcommands(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        for lang in ("zh-CN", "en"):
            with self.subTest(lang=lang):
                with redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as done:
                    cli.main(["--lang", lang, "--help"])
                self.assertEqual(done.exception.code, 0)
                text = out.getvalue()
                self.assertIn("labmon report", text)
                catalog = json.loads((root / f"labmon/locales/{lang}/cli.json").read_text(encoding="utf-8"))
                listed = set(re.findall(r"[a-z]+", catalog["commands"]))
                for sub in ("host", "queue", "report", "escalate"):
                    self.assertIn(sub, listed)


class BackendNoticeBilingualTest(SmallTest):
    def test_alert_summary_and_worker_detail_bilingual(self):
        from labmon import health as H
        han = r"[\u4e00-\u9fff]"
        details = [("h1", H.dur_notice(1200)), ("h2", i18n.notice("alert_slow_age", age=H.dur_notice(900)))]
        msg = H.alert_summary("slow", "escalate", details)
        self.assertIn("升级", str(msg))
        self.assertNotRegex(msg.render("en"), han)
        self.assertIn("worker.log", msg.render("en"))
        disk_msg = H.alert_summary("disk", "first", [("共享盘", H.dur_notice(1800))])
        self.assertIn("共享盘采集失败", str(disk_msg))
        self.assertNotRegex(disk_msg.render("en"), han)

    def test_caps_all_profiles_english_zero_han(self):
        from labmon import caps as CP
        han = r"[\u4e00-\u9fff]"
        for name, prof in CP.CAP_PROFILES.items():
            ec = CP.host_caps(prof.cfg, pool_map=prof.pool_map)
            rt = CP.host_runtime({**prof.cfg, "status": prof.runtime_status})
            for tg in CP.host_tags(ec, runtime=rt, pool_label="public-pool", holder="Carol", lang="en"):
                self.assertNotRegex(tg["text"] + tg["tip"], han, name)
            for feat, why in CP.host_unsupported(ec, runtime=rt, lang="en").items():
                self.assertNotRegex(why, han, f"{name}:{feat}")

    def test_lease_need_hostcheck_and_probe_state_english(self):
        from labmon import fleetboot as FB, hostcheck as HC
        han = r"[\u4e00-\u9fff]"
        sv = {"role": "standby", "id": "s2", "since": 1, "holder": "s1",
              "renew": 100.0, "until": 700.0, "bad": None, "home": "/d"}
        self.assertNotRegex(lease.text(sv, lang="en"), han)
        with mock.patch.object(lease, "primary", return_value=False), mock.patch.object(lease, "view", return_value=sv):
            with self.assertRaises(Exception) as cm:
                lease.need("edit")
        self.assertNotRegex(i18n.error_text(cm.exception.args[0], "en"), han)
        err = i18n.notice("hc_err_timeout", timeout=60)
        hc = {"au": {"manual": True, "text": "自动安装"}, "warn": {"win_err": str(i18n.notice("hc_read", host="box", elapsed=i18n.notice("hc_min", n=5), reason=err))},
              "warn_i18n": {"win_err": i18n.notice("hc_read", host="box", elapsed=i18n.notice("hc_min", n=5), reason=err).to_meta()},
              "err": {"win": str(err)}, "err_i18n": {"win": err.to_meta()}, "updates": {"err": str(err), "err_i18n": err.to_meta()}}
        loc = HC.localize_view(hc, "en")
        self.assertNotRegex(loc["au"]["text"] + loc["warn"]["win_err"] + loc["err"]["win"] + loc["updates"]["err"], han)
        _, work = FB.worker_probe_state({"status": {"gpu_procs": [{"owner": "other", "hpid": 42}]}}, borrowed=True, lang="en")
        self.assertNotRegex(work[0]["label"], han)

    def test_fleet_lease_and_deployed_notices_english(self):
        from labmon import fleet as F, records as RC
        han = r"[\u4e00-\u9fff]"
        cfg = {"servers": [{"id": "s1", "holder": "alice"}, {"id": "s2", "holder": "bob"}], "lease_days": 1}
        sts = {"s1": {"started": 1000}, "s2": {"started": 1000}}
        msgs = F.lease_notices(cfg, sts, 1000 + 86400 - 3600, hosts=[], boots={})
        self.assertEqual(len(msgs), 1)
        self.assertNotRegex(msgs[0].render("en"), han)
        sent = []
        with mock.patch("labmon.projects.project_ids", return_value=["p1"]), \
                mock.patch("labmon.service.notify", side_effect=lambda ms, **kw: sent.extend(ms)), \
                mock.patch.object(RC, "tell") as tell:
            RC._tell_deployed({"r1": {"project": "p1", "reporter": "alice", "msg": "r1 · alice：bug"}}, {"r1": {"issue": 42}})
        self.assertEqual(sent, [])
        self.assertTrue(tell.call_args.kwargs["quiet"])
        self.assertNotRegex(tell.call_args.args[2].render("en"), han)
