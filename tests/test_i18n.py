"""语言协商、个人偏好与页面资产用离线词典和隔离账号验收。"""
import gzip
import json
import os
import time
from unittest import mock

from labmon import collect, deploy, i18n, lease, serve, state, users
from tests import fixtures
from tests.sizes import MediumTest, SmallTest


class LanguageTest(SmallTest):
    def test_language_priority(self):
        for header, expected in [
            ("en-US,en;q=0.9,zh-CN;q=0.8", "en"),
            ("fr, en;q=0.4, zh-Hans;q=0.8", "zh-CN"),
            ("zh;q=0.7, EN-gb ; Q=0.9", "en"),
            ("en;q=0.8,zh-CN;q=0.8", "en"),
            ("en;q=0,zh", "zh-CN"),
            ("en;q=bad,en;q=1.1, *", "zh-CN"),
            ("fr,english,zh-Hans", "zh-CN"),
            ("zh-Hans,en", "zh-CN"),
            ("zh-HK", "zh-CN"),
            ("zh-Hans-HK", "zh-CN"),
            ("zh_HK", "zh-CN"),
            ("en-HK", "en"),
            ("en_GB,zh_CN;q=0.8", "en"),
            ("zh_HK;q=0.9,en_US;q=0.8", "zh-CN"),
            ("", "zh-CN"),
        ]:
            self.assertEqual(i18n.resolve_lang("auto", header), expected, header)
        self.assertEqual(i18n.resolve_lang("en", "zh"), "en")
        self.assertEqual(i18n.resolve_lang("zh-CN", "en"), "zh-CN")
        self.assertEqual(i18n.normalize_pref(None), "auto")
        with self.assertRaises(ValueError):
            i18n.normalize_pref("EN", strict=True)

    def test_environment(self):
        self.assertEqual(i18n.resolve_lang(env_lang="en_GB.UTF-8"), "en")
        with mock.patch.dict(os.environ, {"LABMON_LANG": "zh-CN", "LC_ALL": "en_US.UTF-8", "LANG": "zh"}):
            self.assertEqual(i18n.resolve_lang(), "zh-CN")
            os.environ["LABMON_LANG"] = ""
            self.assertEqual(i18n.resolve_lang(), "en")
            self.assertEqual(i18n.language_fields(None, "")["resolved_lang"], "zh-CN")
            os.environ["LC_ALL"] = ""
            self.assertEqual(i18n.resolve_lang(), "zh-CN")

    def test_notification_domains_and_account_languages(self):
        for lang, domains in i18n.frontend_bundle().items():
            self.assertEqual(domains["help"], json.loads((i18n.LOCALES / lang / "help.json").read_text(encoding="utf-8")))
            self.assertEqual(set(domains), {"common", "auth", "member", "disk", "colab", "onboard", "admin", "help"})
            self.assertTrue({"notify", "errors", "cli"}.isdisjoint(domains))
        data = {"Alice": {"lang": "en", "role": "user"}, "old": {}, "auto": {"lang": "auto"},
                "det_en": {"lang": "auto", "detected_lang": "en"},
                "det_zh": {"lang": "auto", "detected_lang": "zh-CN"},
                "det_bad": {"lang": "auto", "detected_lang": "fr"},
                "cn_det": {"lang": "zh-CN", "detected_lang": "en"},
                "bad": {"lang": ["en"]}, "cn": {"lang": "zh-CN"}}
        names = ["aLiCe", "old", "auto", "det_en", "det_zh", "det_bad", "cn_det", "bad", "cn", "missing"]
        with mock.patch.object(users, "_read", return_value={"users": data}) as read, \
                mock.patch.dict(os.environ, {"LANG": "en_US", "LC_ALL": "en_GB", "LABMON_LANG": "en"}):
            self.assertEqual(users.notify_langs(names), {
                "aLiCe": "en", "det_en": "en",
                **{k: "zh-CN" for k in ("old", "auto", "det_zh", "det_bad", "cn_det", "bad", "cn", "missing")},
            })
            read.assert_called_once_with()
            self.assertEqual(users.account("alice"), {"name": "Alice", "role": "user"})

    def test_localize_response_ok_msg_and_passthrough(self):
        self.assertEqual(i18n.localize_response(200, {"msg": "已退出"}, "en"), {"msg": "Signed out."})
        self.assertEqual(i18n.localize_response(200, {"msg": "已退出"}, "zh-CN"), {"msg": "已退出"})
        tok_msg = "建好了令牌「CLI (dev host)」：原文只显示这一次，现在复制"
        self.assertEqual(
            i18n.localize_response(200, {"msg": tok_msg, "name": "已退出"}, "en"),
            {"msg": 'Created token "CLI (dev host)". Copy it now; it will not be shown again.', "name": "已退出"},
        )
        self.assertEqual(
            i18n.localize_response(200, {"msg": "推上来了 p1：没有改动"}, "en"),
            {"msg": "Pushed p1: no changes."},
        )
        self.assertEqual(
            i18n.localize_response(200, {"msg": "管理员（boss） 12-01 10:00：请检查日志"}, "en"),
            {"msg": "管理员（boss） 12-01 10:00：请检查日志"},
        )
        notice = i18n.Notice(
            "存好了：推到 Bark https://api.day.app，设备 key abc…yz，推送加密；点「测试推送」看手机收不收得到",
            "errors.ok_push_saved",
            {"target": i18n.Notice(
                "Bark https://api.day.app，设备 key abc…yz，推送加密",
                "errors.ok_target_bark",
                {"server": "https://api.day.app", "key_preview": "abc…yz",
                 "enc": i18n.Notice("，推送加密", "errors.ok_target_enc_on")},
            )},
        )
        self.assertEqual(
            i18n.localize_response(200, {"msg": notice}, "en"),
            {"msg": "Saved: sending to Bark https://api.day.app, device key abc…yz, encrypted. Use Test push to verify delivery."},
        )
        self.assertEqual(
            i18n.localize_response(400, {"error": "请只提交 lang 或 detected_lang 字段"}, "en"),
            {"error": "Submit only the lang or detected_lang field."},
        )
        self.assertEqual(
            i18n.localize_response(400, {"error": "detected_lang 只接受 zh-CN、en"}, "en"),
            {"error": "detected_lang must be zh-CN or en."},
        )

    def test_render_and_cache(self):
        self.assertEqual(i18n.t("auth.password_short", "en", min=8), "Use at least 8 characters.")
        self.assertIn("{min}", i18n.t("auth.password_short"))
        self.assertEqual(i18n.t("common.theme_current", "en", mode=r"\1{mode}"), r"Appearance: \1{mode}")
        self.assertEqual(i18n.t("auth.unknown"), "auth.unknown")
        self.assertEqual(i18n.t("unknown"), "unknown")
        bundle = i18n.frontend_bundle()
        bundle["en"]["auth"]["username"] = ""
        self.assertEqual(i18n.t("auth.username", "en"), "Username")

    def test_missing_translation_and_backend_only_domain(self):
        root = fixtures.mkdtemp(self)
        state.save_json(root / "zh-CN/api.json", {"test": "你好，{name}"})
        state.save_json(root / "en/api.json", {"other": "Hi, {name}"})
        with mock.patch.object(i18n, "LOCALES", root):
            self.assertEqual(i18n.t("api.test", "en", name="A"), "你好，A")
            self.assertEqual(i18n.t("api.other", name="B"), "Hi, B")
            state.save_json(root / "en/api.json", {"test": "Hello, {name}!"})
            self.assertEqual(i18n.t("api.test", "en", name="A"), "Hello, A!")
            message = i18n.cli("unreachable", details="CERTIFICATE_VERIFY_FAILED") + i18n.cli("ca", path="ca.crt")
            self.assertIn("CERTIFICATE_VERIFY_FAILED", message)
            self.assertIn("ca.crt", message)
            self.assertNotIn("cli.", message)
            self.assertNotIn("api", i18n.frontend_bundle()["en"])


class LanguageAccountTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self, primary=True)
        self.enterContext(mock.patch.object(users, "ITER", 1000))
        self.enterContext(mock.patch.object(serve, "log"))
        self.token = fixtures.make_token()
        code = fixtures.add_account("member", "user")
        session, _ = users.setup("member", code, "test-password", "lan")
        self.headers = {"Cookie": f"{users.COOKIE}={session}", "Accept-Language": "en-US"}

    def request(self, body=None, expected=200):
        path = "/api/me" if body is None else "/api/me/lang"
        status, headers, raw = fixtures.memory_request(path, None, headers=self.headers, body=body)
        self.assertEqual(status, expected)
        self.assertEqual(headers["Cache-Control"], "no-store")
        return json.loads(raw)

    def test_switch_language_with_cached_project_and_overview(self):
        from threading import Event
        from types import SimpleNamespace
        from labmon import projects

        projects.put_config("demo", 'id = "demo"\n', owner="member")
        proj = serve.Project("demo")
        board = SimpleNamespace(shutdown_ev=Event(), projects={"demo": proj}, min_client_commit=None, ephemeral_urls=[], secure=False)
        alert = collect._failure_alert({"id": "j"}, {"id": "q", "host": "h"}, "failed:j", "h 车道 2", "demo")
        alert["to"] = "both"
        state.save_json(proj.out / "snapshot.json", dict(id="demo", generated=1, alerts=[alert], jobs=[], lanes=[], hosts=[], groups=[]))
        summary = dict(id="demo", title="demo", **serve._project_alert_summary([alert]))
        state.save_json(state.state_dir() / "snapshot.json", dict(generated=time.time(), projects=[summary], hosts=[]))

        def get(path, tag=None):
            code, headers, raw = fixtures.memory_request(path, None, headers=self.headers, etag=tag, board=board)
            self.assertEqual(code, 200, path)
            return headers["ETag"], raw.decode() if path.endswith("/") else json.loads(raw)

        paths = ["/p/demo/snapshot.json", "/p/demo/snapshot.json?lite=1", "/p/demo/resources.json", "/overview.json",
                 "/p/demo/jobs.json", "/p/demo/events.json", "/p/demo/", "/"]
        self.request({"lang": "zh-CN"})
        zh = [get(path) for path in paths]
        self.assertIn("车道 2", zh[0][1]["alerts"][0]["msg"])
        self.request({"lang": "en"})
        en = [get(path, old[0]) for path, old in zip(paths, zh)]
        for old, new in zip(zh, en):
            self.assertNotEqual(old[0], new[0])
        for _, view in en[:2]:
            self.assertNotRegex(json.dumps(view["alerts"], ensure_ascii=False), r"[\u4e00-\u9fff]")
            self.assertIn("Lane 2", view["alerts"][0]["msg"])
        self.assertNotEqual(zh[0][1]["content_rev"], en[0][1]["content_rev"])
        self.assertEqual(en[3][1]["projects"][0]["alert_msgs"], [en[0][1]["alerts"][0]["msg"]])
        self.assertNotIn("Lane 2", en[-2][1])
        self.assertNotIn("resolved_lang", en[-2][1])
        self.assertIn('window.__LABMON_BOOT_LANG__ = "en";', en[-2][1])
        self.assertIn('src="../../assets/i18n-page-en.', en[-2][1])
        me = self.request()
        self.assertEqual((me["lang"], me["resolved_lang"]), ("en", "en"))
        self.assertNotIn("Lane 2", en[-1][1])
        self.assertIn('window.__LABMON_BOOT_LANG__ = "en";', en[-1][1])
        self.assertEqual({key[3] for key in serve._PROJ_VIEW_CACHE if key[0] == str(proj.out / "snapshot.json")}, {"zh-CN", "en"})

    def test_language_alone_changes_revisions_and_validators(self):
        viewer = users.check(self.headers, "read")
        def signatures(lang):
            viewer.lang = lang
            view = serve._project_projection(dict(jobs=[], lanes=[], alerts=[]), viewer, "demo")
            return view["content_rev"], serve._storage_response(viewer, b"{}")[2], *serve._overview_cache_parts(viewer, (1, 2, 3))

        for zh, en in zip(signatures("zh-CN"), signatures("en")):
            self.assertNotEqual(zh, en)

    def test_preference_round_trip(self):
        self.assertNotIn("lang", users._read()["users"]["member"])
        me = self.request()
        self.assertEqual((me["lang"], me["resolved_lang"]), ("auto", "en"))
        for pref, actual in (("zh-CN", "zh-CN"), ("en", "en"), ("auto", "zh-CN")):
            if pref == "en":
                self.headers["Accept-Language"] = "zh"
            fields = self.request({"lang": pref})
            self.assertEqual(fields, {"lang": pref, "resolved_lang": actual})
            me = self.request()
            self.assertEqual({k: me[k] for k in fields}, fields)
        self.assertNotIn("lang", users._read()["users"]["boss"])
        self.headers["Accept-Language"] = "en"
        self.assertEqual(self.request()["resolved_lang"], "en")

    def test_page_cache_tracks_browser_and_account(self):
        state.save_json(state.state_dir() / "snapshot.json", {"generated": 1, "hosts": [], "projects": []})
        status, headers, raw = fixtures.memory_request("/", None, headers=self.headers)
        self.assertEqual(status, 200)
        self.assertIn(b'window.__LABMON_BOOT_LANG__ = "en";', raw)
        self.assertIn(b'src="assets/i18n-overview-en.', raw)
        self.headers["Accept-Language"] = "zh"
        status, headers, raw = fixtures.memory_request("/", None, headers=self.headers, etag=headers["ETag"])
        self.assertEqual(status, 200)
        self.assertIn(b'window.__LABMON_BOOT_LANG__ = "zh-CN";', raw)
        self.assertIn(b'src="assets/i18n-overview-zh-CN.', raw)
        self.request({"lang": "en"})
        status, headers, raw = fixtures.memory_request("/", None, headers=self.headers, etag=headers["ETag"])
        self.assertEqual(status, 200)
        self.assertNotIn(b'"resolved_lang"', raw)
        self.assertEqual(self.request()["lang"], "en")
        self.assertIn(b'window.__LABMON_BOOT_LANG__ = "en";', raw)
        self.assertIn(b'src="assets/i18n-overview-en.', raw)

    def test_invalid_and_unauthorized_writes(self):
        for token, expected in ((None, 401), (self.token, 403)):
            status, _, _ = fixtures.memory_request("/api/me/lang", token, body={"lang": "en"})
            self.assertEqual(status, expected)
        for value in ("", "EN", "en-US", " zh-CN", "fr", None, True, 0, [], {}):
            self.request({"lang": value}, 400)
        self.request({}, 400)
        self.request({"name": "boss", "lang": "en"}, 400)
        for bad_det in ("", "EN", "en-US", "fr", None, True, 0, []):
            err = self.request({"detected_lang": bad_det}, 400)
            self.assertEqual(err["error"], "detected_lang must be zh-CN or en.")
        self.assertEqual(self.request()["lang"], "auto")
        self.assertIsNone(self.request()["detected_lang"])

    def test_detected_lang_sync_and_me_field(self):
        self.assertIsNone(self.request()["detected_lang"])
        fields = self.request({"detected_lang": "en"})
        self.assertEqual(fields, {"lang": "auto", "resolved_lang": "en"})
        me = self.request()
        self.assertEqual((me["lang"], me["detected_lang"]), ("auto", "en"))
        self.assertEqual(users.notify_langs(["member"])["member"], "en")
        self.request({"lang": "zh-CN"})
        me = self.request()
        self.assertEqual((me["lang"], me["detected_lang"]), ("zh-CN", "en"))
        self.assertEqual(users.notify_langs(["member"])["member"], "zh-CN")
        self.request({"lang": "auto", "detected_lang": "zh-CN"})
        me = self.request()
        self.assertEqual((me["lang"], me["detected_lang"]), ("auto", "zh-CN"))
        self.assertEqual(users.notify_langs(["member"])["member"], "zh-CN")

    def test_http_200_write_msg_localized_in_english(self):
        status, _, raw = fixtures.memory_request(
            "/api/tokens/add", None, headers=self.headers, body={"name": "CLI (lab-box)", "scopes": ["project"]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(raw)["msg"],
            'Created token "CLI (lab-box)". Copy it now; it will not be shown again.',
        )
        status, _, raw = fixtures.memory_request("/api/push", None, headers=self.headers, body={"push": None})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["msg"], "Push notifications removed. You will no longer receive dashboard alerts.")

    def test_standby_and_revocation(self):
        lease.set_marker(False, "测试备用节点")
        self.assertTrue(self.request({"lang": "en"}, 409)["standby"])
        lease.set_marker(True, "测试主节点")
        with mock.patch.object(lease, "primary", side_effect=[True, False]):
            self.request({"lang": "en"}, 409)
        who = users.ident(self.headers)
        users.logout(self.headers)
        with self.assertRaises(users.Denied):
            users.set_lang(who, "en")
        self.assertNotIn("lang", users._read()["users"]["member"])

    def test_login_language_and_errors(self):
        status, _, raw = fixtures.memory_request("/login", None, headers={"Accept-Language": "en"})
        self.assertEqual(status, 200)
        self.assertIn(b'"resolved_lang": "en"', raw)
        code = fixtures.add_account("other", "user", t=time.time() - users.SETUP_S - 10)
        body = {"name": "other", "code": code, "password": "test-password"}
        status, _, raw = fixtures.memory_request("/api/setup", None, body=body)
        self.assertEqual(status, 400)
        self.assertTrue(json.loads(raw)["setup_expired"])
        with users._edit() as data:
            data["users"]["other"]["lock"] = time.time() + 90
        status, _, raw = fixtures.memory_request("/api/login", None, body=body)
        self.assertEqual(status, 429)
        self.assertEqual(set(json.loads(raw)), {"error"})


class LanguageAssetsTest(MediumTest):
    def test_bundle_and_version_refresh(self):
        root = fixtures.isolated(self, primary=True)
        token = fixtures.make_token()
        self.enterContext(fixtures.page_assets(root))

        def asset(prefix):
            name, = [n for n in collect.static_assets() if n.startswith(prefix)]
            status, headers, raw = fixtures.memory_request("/assets/" + name, token, headers={"Accept-Encoding": "gzip"})
            self.assertEqual(status, 200)
            return name, headers["ETag"], headers["X-Labmon-UI-Version"], gzip.decompress(raw).decode()

        c_name, _, _, c_script = asset("common.")
        zh_name = asset("i18n-overview-zh-CN.")[0]
        ov_name, old_tag, old_version, old_ov = asset("i18n-overview-en.")
        pg_name, _, _, old_pg = asset("i18n-page-en.")
        self.assertNotIn('"username":"Username"', c_script)
        self.assertIn('"username":"Username"', old_ov)
        self.assertIn('"deep_board":"Visual: what you see on the dashboard"', old_ov)
        self.assertNotIn('"username":"Username"', old_pg)
        self.assertNotIn('"deep_board":', old_pg)
        self.assertIn(r'"username":"Username"', collect.render_offline("overview.html", {}))
        self.assertIn(r'"member":{', collect.render_offline("page.html", {}))
        self.assertIn('"username":"Username"', collect.render_login({}))
        self.assertTrue(deploy.is_page("labmon/locales/en/auth.json"))
        self.assertTrue(deploy.is_page("labmon/locales/en/help.json"))

        auth_path, help_path = root / "locales/en/auth.json", root / "locales/en/help.json"
        state.save_json(auth_path, {**json.loads(auth_path.read_text(encoding="utf-8")), "username": "Example</script>/*__JS:sample.js__*/"})
        state.save_json(help_path, {**json.loads(help_path.read_text(encoding="utf-8")), "deep_board": "Help</script>"})
        c_name2, _, _, _ = asset("common.")
        ov_name2, tag, version, ov_script = asset("i18n-overview-en.")
        pg_name2, _, _, _ = asset("i18n-page-en.")
        self.assertEqual(c_name2, c_name)
        self.assertEqual(pg_name2, pg_name)
        self.assertEqual(asset("i18n-overview-zh-CN.")[0], zh_name)
        self.assertNotEqual(ov_name2, ov_name)
        self.assertNotEqual(tag, old_tag)
        self.assertNotEqual(version, old_version)
        self.assertIn(r"Help\u003c/script>", ov_script)
        self.assertNotIn("Help</script>", ov_script)
        self.assertIn(r"Example\u003c/script>/*__JS:sample.js__*/", ov_script)
        self.assertIn(r'Help\u003c/script>', collect.render_offline("overview.html", {}))
        login_rendered = collect.render_login({})
        self.assertIn(r"Example\u003c/script>/*__JS:sample.js__*/", login_rendered)
        self.assertNotIn("Help\\u003c/script>", login_rendered)

        member_path = root / "locales/en/member.json"
        m_words = json.loads(member_path.read_text(encoding="utf-8"))
        m_key = next(iter(m_words))
        state.save_json(member_path, {**m_words, m_key: "Member</script>"})
        c_name3, _, _, _ = asset("common.")
        pg_name3, _, version3, pg_script3 = asset("i18n-page-en.")
        self.assertEqual(c_name3, c_name)
        self.assertNotEqual(pg_name3, pg_name)
        self.assertNotEqual(version3, version)
        self.assertIn(r"Member\u003c/script>", pg_script3)
        self.assertIn(r'Member\u003c/script>', collect.render_offline("page.html", {}))


class SplitNoticeTest(SmallTest):
    def test_split_notice_bilingual_matrix(self):
        from labmon import push as P
        self.assertEqual(P.split_notice("主机掉线：已离线 5 分钟"), ("主机掉线", "已离线 5 分钟"))
        self.assertEqual(P.split_notice("Host offline: unreachable since 12:34", lang="en"), ("Host offline", "unreachable since 12:34"))
        self.assertEqual(P.split_notice("Check https://example.org/a", lang="en"), ("labmon", "Check https://example.org/a"))
        self.assertEqual(P.split_notice("Job finished at 12:34", lang="en"), ("labmon", "Job finished at 12:34"))
        self.assertEqual(P.split_notice("A" * (P.TITLE_MAX + 1) + ": detail", lang="en"),
                         ("labmon", "A" * (P.TITLE_MAX + 1) + ": detail"))
        truncated_en = P.body("x" * (P.BODY_MAX + 50), lang="en")
        self.assertTrue(truncated_en.endswith(P.MORE_EN))
        self.assertTrue(P.body("中" * (P.BODY_MAX + 50), lang="zh-CN").endswith(P.MORE))


class EnglishApiSmokeTest(MediumTest):
    def setUp(self):
        fixtures.isolated(self, primary=True, reset_overview=True)
        self.enterContext(mock.patch.object(serve, "log"))
        self.admin = fixtures.make_token()
        self.headers = {"Accept-Language": "en-US"}

    def test_me_overview_and_project_snapshot_in_english(self):
        from labmon import caps as CP, fleet as F, hostcheck as HC, projects as PJ
        prof = CP.CAP_PROFILES["leased_other"]
        h = dict(prof.cfg)
        CP.attach_caps(h, prof.cfg)
        h["health"] = {"state": "renew", "fails": 0, "since": None, "why": "正在续租"}
        h["op_kind"] = "renew"
        al = collect.alert("disk_low:rent-a:/data", "both", "低盘", i18n.notice("low", host="rent-a", mount="/data", free="1.2"))
        state.save_json(state.state_dir() / "snapshot.json", {
            "generated": time.time(), "hosts": [h],
            "projects": [{"id": "p1", "title": "p1", "alerts": 1, "alert_msgs": [str(al["page"])],
                          "alert_msgs_i18n": [al["_i18n"]["page"]]}],
            "server": {"role": "standby", "id": "s2", "since": 1, "holder": "s1",
                       "renew": 100.0, "until": 700.0, "bad": None, "home": "/d", "say": "备用"},
            "hostcheck": {"au": {"manual": True, "text": "不自动更新"}, "warn": {}, "err": {},
                          "updates": {"list": [], "src": "task", "at": 1, "checked": 1, "err": None}},
        })
        code, _, raw = fixtures.memory_request("/api/me", self.admin, headers=self.headers)
        self.assertEqual(code, 200)
        me = json.loads(raw)
        self.assertEqual(me["resolved_lang"], "en")
        code, _, raw = fixtures.memory_request("/overview.json", self.admin, headers=self.headers)
        self.assertEqual(code, 200)
        ov = json.loads(raw)
        han = r"[\u4e00-\u9fff]"
        for tg in ov["hosts"][0]["tags"]:
            self.assertNotRegex(tg["text"] + tg["tip"], han)
        for why in ov["hosts"][0]["unsupported"].values():
            self.assertNotRegex(why, han)
        self.assertNotRegex(ov["hosts"][0]["health"]["why"], han)
        self.assertNotRegex(ov["server"]["say"], han)
        self.assertNotRegex(ov["hostcheck"]["au"]["text"], han)
        if ov["projects"]:
            self.assertNotRegex(ov["projects"][0]["alert_msgs"][0], han)
            self.assertNotIn("alert_msgs_i18n", ov["projects"][0])
        # 验证管理范围包含 p1 时项目告警摘要也会被渲染为英文且剥离元数据
        adm_view = users.view(users.Ident(name="boss", role="admin", scopes=frozenset({"read"}), via="token", key="k-admin", lang="en"),
                              json.loads((state.state_dir() / "snapshot.json").read_text("utf-8")))
        self.assertNotRegex(adm_view["projects"][0]["alert_msgs"][0], han) if adm_view["projects"] else None
        p_snap_in = state.load_json(state.state_dir() / "snapshot.json", {})
        loc_proj = users._localize_view({"projects": p_snap_in["projects"]}, "en")["projects"][0]
        self.assertNotRegex(loc_proj["alert_msgs"][0], han)
        self.assertNotIn("alert_msgs_i18n", loc_proj)
        self.assertNotIn("warn_i18n", ov["hostcheck"])
        self.assertIsNotNone(HC.localize_view(ov["hostcheck"], "en"))
        p_out = fixtures.mkdtemp(self)
        state.save_json(p_out / "snapshot.json", {"generated": 1, "alerts": [al], "jobs": [], "lanes": [], "hosts": []})
        proj = serve.Project.__new__(serve.Project)
        proj.id, proj.out, proj.cfg = "p1", p_out, {"title": "p1"}
        with mock.patch.object(PJ, "project_ids", return_value=["p1"]):
            entry = serve._proj_snap_entry(proj, viewer=users.Ident(name="boss", role="admin", scopes=frozenset({"read"}), via="token", key="k-admin", lang="en"))
        psnap = json.loads(serve._packed_raw(entry[1]))
        self.assertNotIn("_i18n", psnap["alerts"][0])
        self.assertNotRegex(psnap["alerts"][0]["page"], han)
        self.assertIsNotNone(F)

    def test_fleetboot_and_fleetgrab_preview_in_english(self):
        from labmon import fleetboot as FB, fleetgrab as FG
        han = r"[\u4e00-\u9fff]"
        cfg = {"platform": "http://example.invalid/", "user": "u", "pools": ["pub"], "private_pools": [],
               "public_max": 4, "private_max": 2, "port_range": [15151, 15155],
               "servers": [{"id": "n1", "holder": "alice", "pool": "pub", "ssh": "u@192.0.2.1", "port": 15151, "job": "alice"}],
               "interval": 600}
        base = {"poolName": "pub", "poolId": 1, "cloneTaskRoleVOList": [{"specificationId": "s1", "specificationName": "1xA100", "imageName": "reg/a:1", "resourceCount": 1}]}
        state.save_json(state.state_dir() / "fleet/boot.json", {"old": {"pool": "pub", "clone": base}})
        state.save_json(state.state_dir() / "fleet/pools.json", {"t": 100.0, "pools": {"pub": {"id": 1, "specs": [{"specificationId": "s1", "specificationName": "1xA100", "quantityAvailable": 2, "specificationAmount": 4, "isSchedule": 1, "queueNum": 0}]}}, "images": {}})
        state.save_json(state.state_dir() / "fleet/grab.json", {"version": 1, "tasks": [], "settings": {"interval_s": 60, "default_wait_h": 48}, "settings_rev": 1})
        with mock.patch.object(FB, "person_of", return_value=("alice", None)), mock.patch.object(FB, "quota_usage", return_value={"public": 1, "private": 0, "public_max": 4, "private_max": 2, "by_id": {}}):
            pv = FB.preview(cfg, "open", person="alice", pool="pub", tcp=lambda n, p: False, account="boss", lang="en")
        self.assertTrue(all("code" in it for it in pv["items"]))
        self.assertNotRegex(pv["image_src"], han)
        for it in pv["items"]:
            self.assertNotRegex(it["item"] + " " + it["note"], han)
        with mock.patch.object(FG, "grab_quota_usage", return_value={"public": 1, "private": 0, "public_max": 4, "private_max": 2, "by_id": {}, "active_job_ids": set()}):
            gpv = FG.preview_task(cfg, {"mode": "open", "person": "bob", "targets": [{"pool": "pub", "spec": "s1"}], "gpus": 1}, account="boss", lang="en")
        self.assertNotRegex(gpv["quota"]["note"], han)
        self.assertIn("reason_codes", gpv["target_checks"][0])
        for s in gpv["target_checks"][0]["reasons"] + gpv["risks"]:
            self.assertNotRegex(s, han)

    def test_clean_proj_compute_strips_i18n_and_localizes_pool_alerts(self):
        plain = dict(collect.alert("k1", "both", "纯文本"), pool_id="colab:alice")
        self.assertNotIn("pool_alerts_i18n", serve._project_alert_summary([plain]))
        pub = collect.alert("disk_low:h1:/d", "both", "低盘", i18n.notice("low", host="h1", mount="/d", free="1.0"))
        prv = dict(collect.alert("disk_low:h2:/d", "both", "低盘", i18n.notice("low", host="h2", mount="/d", free="2.0")),
                   pool_id="colab:alice")
        summary = serve._project_alert_summary([pub, prv])
        self.assertIn("pool_alerts_i18n", summary)
        for res in (
            users._clean_proj_compute(summary, my_colab_pools={"colab:alice"}),
            users._clean_proj_compute(summary, my_colab_pools=set()),
            users._clean_proj_compute(summary),
        ):
            self.assertNotIn("alert_msgs_i18n", res)
            self.assertNotIn("pool_alerts_i18n", res)
        zh_vis = users._clean_proj_compute(summary, my_colab_pools={"colab:alice"}, lang="zh-CN")
        self.assertEqual(zh_vis["alerts"], 2)
        en_vis = users._clean_proj_compute(summary, my_colab_pools={"colab:alice"}, lang="en")
        self.assertNotIn("alert_msgs_i18n", en_vis)
        self.assertNotIn("pool_alerts_i18n", en_vis)
        self.assertEqual(len(en_vis["alert_msgs"]), 2)
        for msg in en_vis["alert_msgs"]:
            self.assertNotRegex(msg, r"[\u4e00-\u9fff]")
        en_revoked = users._clean_proj_compute(summary, my_colab_pools=set(), lang="en")
        self.assertEqual(en_revoked["alerts"], 1)
        self.assertEqual(len(en_revoked["alert_msgs"]), 1)
        self.assertNotIn("alert_msgs_i18n", en_revoked)
        self.assertNotIn("pool_alerts_i18n", en_revoked)

    def test_wait_gone_refreshes_i18n_page_and_alert_items(self):
        from labmon import caps as CP, deploy as DP, projects as PJ, waits as WT
        en_note = i18n.t("notify.wait_note", "en")
        zh_note = str(collect.NO_WAIT_NOTE)
        out = fixtures.mkdtemp(self)
        now = 400000.0
        sf = WT.state_file(out)
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps({"reported": [], "last": {}, "t": now - 3600, "wait_t": now - 3600,
                                  "holder": {"s": "s1", "a": "amy", "t0": now - 3600, "t": now - 3600}}))
        caps = CP.host_caps(CP.CAP_PROFILES["scm_self"].cfg)
        disk_al = collect.disk_low_alert(caps, "gpu1", "gpu1", "/work", "work", 1.2)
        nw_al = collect.alert(f"no_work:{round(now - 30)}", "agent", "跑空了")
        ag_al = collect.alert("disk_low:c1:/d", "agent", i18n.notice("cloud_low", host="c1", mount="/d", free="2.0", limit="5"))
        snap = {"lanes": [], "jobs": [], "no_work_since": now - 30, "alerts": [disk_al, nw_al, ag_al]}
        with mock.patch.dict(DP.RUNNING, {"started": 1000.0}):
            collect._wait_gone({"id": "p1"}, snap, out, now)
        # 落盘再读模拟真实快照序列化路径，并二次进入验证幂等性
        state.save_json(out / "snapshot.json", {"generated": now, **snap})
        reloaded = state.load_json(out / "snapshot.json", {})
        with mock.patch.dict(DP.RUNNING, {"started": 1000.0}):
            collect._wait_gone({"id": "p1"}, reloaded, out, now + 10)
        self.assertEqual(reloaded["alerts"][0]["page"], snap["alerts"][0]["page"])
        self.assertEqual(reloaded["alerts"][0]["_i18n"]["page"], snap["alerts"][0]["_i18n"]["page"])
        self.assertEqual(reloaded["alerts"][2]["_i18n"]["msg"], ag_al["_i18n"]["msg"])
        # 项目页英文/中文视图
        proj = serve.Project.__new__(serve.Project)
        proj.id, proj.out, proj.cfg = "p1", out, {"title": "p1"}
        en_id = users.Ident(name="boss", role="admin", scopes=frozenset({"read"}), via="token", key="k-en", lang="en")
        zh_id = users.Ident(name="boss", role="admin", scopes=frozenset({"read"}), via="token", key="k-zh", lang="zh-CN")
        with mock.patch.object(PJ, "project_ids", return_value=["p1"]):
            en_psnap = json.loads(serve._packed_raw(serve._proj_snap_entry(proj, viewer=en_id)[1]))
            zh_psnap = json.loads(serve._packed_raw(serve._proj_snap_entry(proj, viewer=zh_id)[1]))
        self.assertIn(en_note, en_psnap["alerts"][0]["page"])
        self.assertIn(en_note, en_psnap["alerts"][2]["page"])
        self.assertNotIn("The experiment session missed", en_psnap["alerts"][2]["msg"])
        self.assertNotIn("missed", en_psnap["alerts"][1]["page"])
        self.assertNotRegex(en_psnap["alerts"][0]["page"] + en_psnap["alerts"][1]["page"] + en_psnap["alerts"][2]["page"], r"[\u4e00-\u9fff]")
        self.assertIn(zh_note, zh_psnap["alerts"][0]["page"])
        self.assertEqual(zh_psnap["alerts"][1]["page"], str(collect.NO_WORK_UNATTACHED_PAGE))
        # 总览视图（含 alert_items 一致性）
        summary = {"id": "p1", "title": "p1", **serve._project_alert_summary(reloaded["alerts"])}
        en_ov = users._localize_view({"projects": [summary]}, "en")["projects"][0]
        zh_ov = users._localize_view({"projects": [summary]}, "zh-CN")["projects"][0]
        self.assertNotIn("alert_msgs_i18n", en_ov)
        self.assertNotIn("alert_msgs_i18n", zh_ov)
        self.assertEqual([it["msg"] for it in en_ov["alert_items"]], en_ov["alert_msgs"])
        self.assertEqual([it["msg"] for it in zh_ov["alert_items"]], zh_ov["alert_msgs"])
        self.assertTrue(any(en_note in m for m in en_ov["alert_msgs"]))
        self.assertTrue(any("Experiments finished while labmon wait was disconnected" in m for m in en_ov["alert_msgs"]))
        self.assertTrue(all(not any("\u4e00" <= c <= "\u9fff" for c in m) for m in en_ov["alert_msgs"]))
        self.assertTrue(any(zh_note in m for m in zh_ov["alert_msgs"]))
        self.assertIn(str(collect.NO_WORK_UNATTACHED_PAGE), zh_ov["alert_msgs"])

    def test_wait_gone_plain_and_restored_meta(self):
        from labmon import deploy as DP, waits as WT
        en_note = i18n.t("notify.wait_note", "en")
        out = fixtures.mkdtemp(self)
        now = 400000.0
        sf = WT.state_file(out)
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps({"reported": [], "last": {}, "t": now - 3600, "wait_t": now - 3600,
                                  "holder": {"s": "s1", "a": "amy", "t0": now - 3600, "t": now - 3600}}))
        plain = collect.alert("failed:j1", "both", "任务失败：j1")
        # 模拟 JSON 反序列化后的普通 str page + _i18n.page（尚未经过 _wait_gone）
        raw_page = str(i18n.notice("low", host="gpu2", mount="/d", free="0.5"))
        deser = {"key": "disk_low:gpu2:/d", "to": "both", "msg": "低盘", "page": raw_page,
                 "_i18n": {"page": i18n.notice("low", host="gpu2", mount="/d", free="0.5").to_meta()}}
        snap = {"lanes": [], "jobs": [{"id": "j2", "status": "running"}], "alerts": [plain, deser]}
        with mock.patch.dict(DP.RUNNING, {"started": 1000.0}):
            collect._wait_gone({"id": "p2"}, snap, out, now)
        en_plain = collect.localize_alert(snap["alerts"][0], "en")
        en_deser = collect.localize_alert(snap["alerts"][1], "en")
        self.assertEqual(en_plain["page"], f"任务失败：j1 ({en_note})")
        self.assertIn("gpu2 /d: only 0.5 GiB free.", en_deser["page"])
        self.assertIn(en_note, en_deser["page"])
        self.assertEqual(collect.localize_alert(snap["alerts"][0], "zh-CN")["page"],
                         f"任务失败：j1（{collect.NO_WAIT_NOTE}）")

    def test_project_alerts_after_wait_disconnect(self):
        from labmon import waits
        now = 400000
        out = fixtures.mkdtemp(self)
        state.save_json(waits.state_file(out), dict(wait_t=now - 3600, t=now - 3600))
        q = dict(id="q", host="h", jobs="q.txt")
        where = "h 车道 3 train"
        alerts = [collect._failure_alert(dict(id="j", killed=code), q, key, where, "p")
                  for code, key in [(None, "failed:j"), (137, "killed:j")]]
        alerts.append(collect._verify_alert(q, "v", where, "p"))
        snap = dict(alerts=alerts, jobs=[], lanes=[])
        row = dict(name="a", t1=now, top=[(".", 2 * collect.GIB)], b=5 * collect.GIB)
        for count in (1, 4):
            jobs = [dict(row, name=f"j{i}", grp=str(count), big=True, **{"with": count - 1 + (2 if count > 1 else 0)})
                    for i in range(count)]
            with mock.patch.object(collect, "_person_disk_burst_alert", return_value=None):
                collect._shared_alerts({"id": "p"}, snap, {"disk": {"domain_id": "d1"}},
                                       dict(burst=False, jobs=jobs), now, multiple=count > 1)
        collect._no_work({"id": "p"}, snap, {}, now - 30, now)
        snap = json.loads(json.dumps(snap))
        with mock.patch.dict(deploy.RUNNING, {"started": 1000}):
            collect._wait_gone({"id": "p"}, snap, out, now)
            following = dict(alerts=[], jobs=[], lanes=[])
            collect._wait_gone({"id": "p"}, following, out, now + 10)
        expected = ["Lane 3 train", "137", "labmon queue retry", "5.0 GiB", "Other concurrent jobs included in this total: 2", "Experiments finished", "previous batch"]
        items = snap["alerts"] + following["alerts"]
        self.assertEqual(len(items), len(expected))
        for item, fragment in zip(items, expected):
            localized = collect.localize_alert(json.loads(json.dumps(item)), "en")
            if item["key"].startswith("bigwrite:"):
                self.assertEqual(localized["to"], "agent")
                self.assertNotIn("wait_escalated", localized)
                text = localized["msg"]
                for value in ("project root", "2.0 GiB", "$LABMON_CACHE", "needs=", "$LABMON_SCRATCH", "results/", ".csv.gz", "baseline"):
                    self.assertIn(value, text)
                if item["key"].endswith(":d1"):
                    self.assertIn("[d1]", text)
                    self.assertIn("4 jobs including j0, j1, j2", text)
            else:
                self.assertTrue(localized["wait_escalated"])
                text = localized["page"]
            self.assertIn(fragment, text)
            self.assertNotRegex(localized["msg"] + text, r"[\u4e00-\u9fff{}]")

    def test_lane_in_dependency_and_deadline_alerts(self):
        lane = dict(id="q", label="车道 4", host="h", dep="missing", waiting="上游任务缺失", head="j")
        snap = dict(lanes=[lane], alerts=[], jobs=[])
        collect._lane_dep_alerts({"id": "p"}, snap, {"hcfg": {}})
        cut = collect.host_cut_alert(lane, "h 车道 4", 2, "截止", {"borrow": {"late": True}}, {})
        for item in [*snap["alerts"], cut]:
            localized = collect.localize_alert(json.loads(json.dumps(item)), "en")
            self.assertIn("Lane 4", localized["msg"])
            self.assertNotRegex(localized["msg"] + localized.get("page", ""), r"[\u4e00-\u9fff{}]")
        self.assertEqual(len(snap["alerts"]), 1)

    def test_tuning_stays_agent_only(self):
        from labmon import waits
        out = fixtures.mkdtemp(self)
        state.save_json(waits.state_file(out), dict(wait_t=396400, t=396400))
        fit = dict(ram=32, vram=24, peak=2, sug=4, util_mean=31, give=8)
        rows = [(dict(name="train", cpus=8), fit, "h 车道 2", "h")]
        alerts = collect._cpu_fit_alerts({("high", "tag", "train"): rows})
        for vram in (True, False):
            alerts.extend(collect._ram_fit_alerts({("tag", "train"): rows}, vram=vram))
        snap = dict(lanes=[dict(id="q", host="h", root="/work", queue="a.txt")], alerts=alerts,
                    jobs=[dict(id="a_s1", lane="q", status="running", est_min=170, elapsed_min=340)])
        collect._est_low_alerts(snap)
        with mock.patch.dict(deploy.RUNNING, {"started": 1000}):
            collect._wait_gone({"id": "p"}, snap, out, 400000)
        self.assertEqual(len(alerts), 4)
        for item, fragment in zip(alerts, ("cpus=4", "31%", "ram=4", "340 min")):
            localized = collect.localize_alert(json.loads(json.dumps(item)), "en")
            self.assertEqual(localized["to"], "agent")
            self.assertNotIn("page", localized)
            self.assertIn(fragment, localized["msg"])
            self.assertNotRegex(localized["msg"], r"[\u4e00-\u9fff{}]")
