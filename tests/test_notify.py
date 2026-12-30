"""通知推到手机的离线测试（#159）：service.notify 的推送后端（Bark、ntfy）打桩，不连真服务、不弹真通知。

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import base64
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import ROOT  # noqa: E402,F401
from tests import _repo_scan  # noqa: E402
from tests.sizes import LargeTest, MediumTest  # noqa: E402

from labmon import push as P  # noqa: E402
from labmon import service as S  # noqa: E402
from labmon.config import ConfigError  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon.__main__ import main  # noqa: E402

ENC_KEY = "0123456789abcdef"                         # 测试用的 16 位加密密钥（不是谁的真密钥）


class _Resp:
    def __init__(self, body: bytes = b'{"code":200,"message":"success"}', status: int = 200):
        self.body, self.status = body, status

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class NotifyBase:
    """推送配置写在临时目录；去掉 LABMON_NO_NOTIFY；弹窗与推送请求打桩，记下发了什么。"""

    REAL_USERS = False

    def setUp(self):
        from labmon import store as DB, users as U
        self.d = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.conf = self.d / "notify.toml"
        env = {k: v for k, v in os.environ.items() if k != "LABMON_NO_NOTIFY"}
        env["LABMON_NOTIFY_CONF"] = str(self.conf)
        env["LABMON_HOSTS"] = str(self.d / "hosts.toml")
        env["LABMON_STATE"] = str(self.d / "state")
        self.popups, self.reqs, self.logs = [], [], []
        self.resp = lambda req, timeout: _Resp()
        opener = mock.Mock()
        opener.open.side_effect = self._urlopen
        self.opener = opener
        patches = [
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(LS, "primary", return_value=True),
            mock.patch.object(S, "_popup", lambda msgs, lang: self.popups.extend(
                (f"{t}: {c}" if lang == "en" else f"{t}：{c}") if t != "labmon" else c
                for t, c in S._render(msgs, lang)
            )),
            mock.patch.object(S, "log", lambda m: self.logs.append(m)),
            mock.patch("urllib.request.urlopen", self._urlopen),
        ]
        if not self.REAL_USERS:
            patches.append(mock.patch.object(U, "admins", return_value=["boss"]))
        self._op_patch = mock.patch.object(P.urllib.request, "build_opener", return_value=opener)
        self.build_opener = self._op_patch.start()
        self.addCleanup(self._op_patch.stop)
        for p in patches:
            self.enterContext(p)
        self.addCleanup(DB.close_all)

    def _urlopen(self, req, timeout=None):
        self.reqs.append((req, timeout))
        return self.resp(req, timeout)

    def write(self, text: str, mode: int = 0o600, user: str = "boss") -> Path:
        p = S.user_push_file(user)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        os.chmod(p, mode)
        return p

    def send(self, msgs, cat: str = "host_lease"):
        th = S.notify(msgs, cat=cat)
        if th is not None:
            th.join(5)
        return th


class LocalizedNotifyTest(NotifyBase, MediumTest):
    def setUp(self):
        super().setUp()
        from labmon import health, users
        self.msg = health.up_notice("gpu1", 240)
        self.accounts = {"Ann": {"lang": "en"}, "bob": {"lang": "en"}, "old": {}, "auto": {"lang": "auto"}}
        self.enterContext(mock.patch.object(users, "_read", return_value={"users": self.accounts}))
        self.one = self.enterContext(mock.patch.object(P, "one"))
        self.audit = self.enterContext(mock.patch.object(S, "_audit_notify"))
        for name in self.accounts:
            self.write('push = "ntfy"\ninclude_info = true\n[ntfy]\ntopic = "shared"\n', user=name)

    def assert_buckets(self, msg, cat, english):
        from labmon import i18n
        self.assertIsInstance(msg, i18n.Notice)
        for name in ("Ann", "old", "auto"):
            self.accounts[name]["role"] = "admin"
        self.one.reset_mock()
        S.notify([msg], cat=cat, to=["Ann", "old", "auto"]).join(5)
        self.assertEqual(self.one.call_count, 2)
        bodies = [c.kwargs["title"] + "：" + c.args[1] if c.kwargs["title"] != "labmon" else c.args[1]
                  for c in self.one.call_args_list]
        self.assertIn(english, bodies[0])
        self.assertEqual(bodies[1], str(msg))
        self.assertNotEqual(*bodies)

    def test_fleet_grab_and_borrow(self):
        from labmon import borrow, fleetops as fo
        with mock.patch.object(fo.FG, "record_task_error", return_value=(True, 3, {"holder": "member"})), \
                mock.patch.object(fo.F, "holder_notify_accounts", return_value=["member"]), \
                mock.patch.object(fo, "notify") as send, mock.patch.object(fo, "log_events"):
            fo._grab_record_error_and_notify("t1", "raw log", now=123)
            self.assertEqual([c.kwargs for c in send.call_args_list],
                             [{"cat": "fleet_ops"}, {"cat": "host_lease", "to": ["member"]}])
            msg = send.call_args.args[0][0]
        self.assert_buckets(msg, "fleet_ops", "3 consecutive errors: raw log")
        alert = mock.Mock()
        with mock.patch.object(fo.F, "edit_state"), mock.patch.object(fo, "log_events"):
            fo._warn_force_renew({}, (600, 1000, {}, True, "idle", False, None), "h", "gpu1", 400, 60, alert)
        admin, holder = alert.call_args.args[1:]
        self.assert_buckets(admin, "fleet_ops", "dashboard")
        self.assert_buckets(holder, "host_lease", "Contact an administrator")
        say = mock.Mock()
        borrow._check_borrow_due(10, 20, None, name="gpu1", who="Ann", swap=False,
                                 run=[], late=[], say=say)
        self.assert_buckets(say.call_args.args[2], "host_lease", "return to Ann")

    def test_hostcheck_and_maintenance(self):
        from labmon import hostcheck as hc, hostmaint as hm, projects
        st = {"since": {"tunnel": 0}}
        now = 86400
        warn = hc.judge(st, now)
        with mock.patch.object(hc, "daytime", return_value=True):
            self.assertEqual(hc.due(st, warn, now, maint_until=now+1), [])
            messages = hc.due(st, warn, now)
            self.assertEqual(hc.due(st, warn, now), [])
        self.assert_buckets(messages[0], "service", "24.0 h")
        entry = {"id": "m", "owner": "Ann", "state": "verifying"}
        with mock.patch.object(hm.C, "maintenance_rows", return_value={"h": entry}), \
                mock.patch.object(hm, "_advance", return_value={"state": "idle"}), mock.patch.object(hm, "_save"), \
                mock.patch.object(hm, "view"), mock.patch.object(S, "notify") as send:
            host = {"id": "h", "status": {"waiting": [{"project": "queued"}]}}
            with mock.patch.object(projects, "owner", return_value=entry["owner"]):
                hm.tick([host], {"h": {"owner": entry["owner"]}}, now, pool_map={})
            self.assertEqual(send.call_args.kwargs, {"cat": "host_lease", "to": ["Ann"]})
            msg = send.call_args.args[0][0]
        self.assert_buckets(msg, "host_lease", "h: Maintenance complete")

    def test_lease_and_deployed_reports(self):
        from labmon import projects, records
        reading = {"lease": {"holder": "b", "renew": 90, "ttl": 60}, "now": 100}
        with mock.patch.object(LS, "ident", return_value="a"), mock.patch.object(S, "notify") as send:
            LS.decide({}, [], 90)
            self.assertEqual(LS.decide({"home": [reading]}, ["home"], 100), "standby")
            self.assertEqual(send.call_args.kwargs, {"force": True, "cat": "service"})
            msg = send.call_args.args[0][0]
        self.assert_buckets(msg, "service", "primary b")
        orig = {rid: {"reporter": "Ann", "msg": rid + "：原文"} for rid in ("r1", "r2")}
        with mock.patch.object(projects, "project_ids", return_value=[]), mock.patch.object(S, "notify") as send:
            records._tell_deployed(orig, {"r1": {"issue": 12}, "r2": {}})
            send.assert_not_called()

    def test_announcement_buckets(self):
        from labmon import announcements
        for title in ("", "用户标题"):
            with mock.patch.object(S, "notify") as send:
                announcements._send({"title": title, "body": "原文 {text}"}, ["Ann", "auto"])
                self.assertEqual(send.call_args.kwargs, {"to": ["Ann", "auto"], "cat": "project_alert"})
                msg = send.call_args.args[0][0]
            self.assert_buckets(msg, "project_alert", "[" + (title or "Announcement") + "] 原文 {text}")

    def test_endpoint_buckets_and_receipts(self):
        sent = []
        th = S.notify([self.msg, self.msg], cat="host_lease", to=["ann", "ANN", "bob", "old", "auto"],
                      sent=sent.append)
        th.join(5)
        self.assertEqual(sent, [["Ann", "bob"], ["old", "auto"]])
        self.assertEqual([(c.kwargs["title"], c.args[1]) for c in self.one.call_args_list],
                         [("gpu1 back online", "Offline for 4 min."), ("gpu1 恢复连接", "离线 4 分钟")])
        self.assertEqual([c.args[0] for c in self.audit.call_args_list], ["Ann", "bob", "old", "auto"])
        self.assertEqual(self.popups, [])

    def test_missing_keys_and_legacy(self):
        from labmon import i18n
        old = "10:30 https://example.org/abc"
        msgs = [i18n.Notice("原文", "notify.absent"), old, "提醒：旧消息", self.msg]
        with mock.patch.object(i18n, "cached_json", side_effect=lambda path: {} if path.parent.name == "en" else
                               {"up": "离线 {minutes} 分钟", "up_title": "{host} 恢复连接"}):
            S.notify(msgs, cat="host_lease", to=["Ann", "auto"]).join(5)
        self.assertEqual([c.args[1] for c in self.one.call_args_list],
                         [f"• 原文\n• {old}\n• 提醒: 旧消息\n• gpu1 恢复连接: 离线 4 分钟"])
        self.assertEqual(self.audit.call_count, 2)

    def test_broadcast_only_force_and_disabled(self):
        from labmon import users
        with mock.patch.object(users, "notify_langs", wraps=users.notify_langs) as langs, \
                mock.patch.object(S, "user_push", wraps=S.user_push) as conf, \
                mock.patch.object(users, "admins", return_value=["Ann", "bob", "old"]):
            self.assertIsNone(S.notify([self.msg], cat="host_lease", to=[]))
            with mock.patch.dict(os.environ, LABMON_NO_NOTIFY="1"):
                self.assertIsNone(S.notify([self.msg], cat="host_lease", force=True))
            with mock.patch.object(LS, "primary", return_value=False):
                self.assertIsNone(S.notify([self.msg], cat="host_lease"))
                langs.assert_not_called()
                conf.assert_not_called()
                S.notify([self.msg], cat="host_lease", only=("", "ANN", "old"), force=True).join(5)
            langs.assert_called_once()
            self.assertEqual(self.popups, ["gpu1 恢复连接：离线 4 分钟"])
            self.assertEqual([c.args[0] for c in self.audit.call_args_list], ["Ann", "old"])

    def test_suppression_failure_and_test_push(self):
        self.accounts.update(bad={"lang": "en"}, empty={"lang": "en"})
        self.write("invalid =", user="bad")
        self.write('push = "ntfy"\nmute = ["host_lease"]\n[ntfy]\ntopic = "shared"\n', user="bob")
        self.one.side_effect = OSError("offline")
        sent = []
        S.notify([self.msg], cat="host_lease", to=["bad", "empty", "bob", "ann"], sent=sent.extend).join(5)
        self.assertEqual(sent, [])
        self.assertEqual({c.args[0]: c.kwargs["code"] for c in self.audit.call_args_list},
                         {"bad": "bad_config", "empty": "no_push", "bob": "muted", "Ann": "send_failed"})
        for call in self.audit.call_args_list:
            self.assertEqual(call.kwargs["title"], "gpu1 back online")
            self.assertEqual(call.kwargs["text"], "Offline for 4 min.")
        self.one.side_effect = None
        S.user_push_test("bob")
        self.assertEqual(self.one.call_args.kwargs["title"], "labmon test")
        self.assertIn("Push notifications are working", self.audit.call_args.kwargs["text"])

    def test_body_and_explicit_title(self):
        from labmon import i18n
        text = "10:30 https://example.org/：" + "长" * P.BODY_MAX
        n = i18n.notice("project", title="project_title", title_params={"project": "A: B"}, message=text)
        for lang, suffix in (("en", P.MORE_EN), ("zh-CN", P.MORE)):
            title, body = S._render([n], lang)[0]
            self.assertEqual(title, "A: B")
            self.assertTrue(body.startswith("10:30 https://example.org/："))
            self.assertTrue(body.endswith(suffix))
            self.assertLessEqual(P._json_len(body), P.BODY_MAX)

    def test_host_and_project_messages(self):
        from labmon import caps, collect, health, i18n
        caps1 = caps.host_caps({"id": "gpu1", "ssh": "user@example.org"})
        down = health.host_down_event_msg(caps1, "gpu1", 100, health.host_down_why(caps1))
        low = collect.disk_low_alert(caps1, "gpu1", "gpu1", "/work", "work", 1.2)
        failed = collect._failure_alert({"id": "job"}, {"host": "gpu1", "id": "q"}, "failed:job", "gpu1", "p")
        msgs = [down, health.lease_notice("gpu1", 3600, 0, "external"), low["page"],
                i18n.notice("wait", message=failed["msg"], note=collect.NO_WAIT_NOTE)]
        rendered = S._render(msgs, "en")
        self.assertIn("SSH failed", rendered[0][1])
        self.assertIn("Renew on the external platform", rendered[1][1])
        self.assertIn("1.2 GiB free", rendered[2][1])
        self.assertIn("Job job failed", rendered[3][1])
        self.assertIn("restart labmon wait", rendered[3][1])
        self.assertEqual(json.loads(json.dumps(msgs)), msgs)


class NotifyTest(NotifyBase, MediumTest):
    def test_no_config_only_popup(self):
        # 管理员没配个人推送：只弹窗，不推
        self.assertIsNone(self.send(["a 掉线"]))
        self.assertEqual(self.popups, ["a 掉线"])
        self.assertEqual(self.reqs, [])

    def test_handled_popup_and_blank(self):
        handled = []
        with mock.patch.object(S, "_popup", return_value=True):
            self.assertIsNone(S.notify(["  "], cat="service", handled=handled.extend))
            self.assertEqual(handled, [])
            self.assertIsNone(S.notify(["服务提醒"], cat="service", handled=handled.extend))
            self.assertEqual(handled, [""])

    def test_legacy_global_notify_toml_is_ignored(self):
        # 即使存在旧的全局 notify.toml，看板服务也不再读取（#405 单一配置源）
        self.conf.write_text('push = "bark"\n[bark]\nkey = "LEGACY"\n', encoding="utf-8")
        os.chmod(self.conf, 0o600)
        self.assertIsNone(self.send(["a 掉线"]))
        self.assertEqual(self.popups, ["a 掉线"])
        self.assertEqual(self.reqs, [])

    def test_notify_dir_env_override(self):
        alt = self.d / "alt_cfg"
        with mock.patch.dict(os.environ, {"LABMON_NOTIFY_DIR": str(alt)}):
            self.assertEqual(S.user_push_file("Boss"), alt / "notify.d" / "boss.toml")

    def test_no_notify_env_sends_nothing(self):
        # LABMON_NO_NOTIFY 一并管推送：弹窗、推送都不发
        self.write('push = "bark"\n[bark]\nkey = "K"\n')
        with mock.patch.dict(os.environ, {"LABMON_NO_NOTIFY": "1"}):
            self.assertIsNone(S.notify(["a 掉线"], cat="host_lease"))
        self.assertEqual((self.popups, self.reqs), ([], []))

    def test_empty_sends_nothing(self):
        self.write('push = "bark"\n[bark]\nkey = "K"\n')
        self.assertIsNone(S.notify([], cat="host_lease"))
        self.assertEqual((self.popups, self.reqs), ([], []))

    def test_bark_plain(self):
        self.write('push = "bark"\n[bark]\nkey = "DEVKEY"\n')
        self.send(["a 掉线", "b 恢复"])
        self.assertEqual(self.popups, ["a 掉线", "b 恢复"])             # 配了推送照样弹窗
        self.assertEqual(len(self.reqs), 1)
        req, timeout = self.reqs[0]
        self.assertEqual(req.full_url, "https://api.day.app/push")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(timeout, P.TIMEOUT_S)
        body = json.loads(req.data)
        self.assertEqual(body, {"device_key": "DEVKEY", "title": "2 条提醒 · a 掉线", "body": "• a 掉线\n• b 恢复", "group": "labmon"})
        self.assertEqual(len(self.logs), 1)                              # 推成功也记一行：账号与正文开头，不带设备 key（#702）
        self.assertIn("boss", self.logs[0])
        self.assertIn("a 掉线", self.logs[0])
        self.assertNotIn("DEVKEY", "".join(self.logs))

    def test_bark_server_override(self):
        # 宿主机上管理员个人配置文件可写自建 Bark 地址
        self.write('push = "bark"\n[bark]\nkey = "K"\nserver = "https://bark.example.org/"\n')
        self.send(["x"])
        self.assertEqual(self.reqs[0][0].full_url, "https://bark.example.org/push")


class EncryptedNotifyTest(NotifyBase, LargeTest):
    def test_bark_encrypted(self):
        # 推送加密：AES-128-CBC 加密参数 JSON，base64 后以表单 ciphertext + iv POST 到 /<设备 key>；用 openssl 解回来核对
        self.write(f'push = "bark"\n[bark]\nkey = "DEVKEY"\nencrypt_key = "{ENC_KEY}"\n')
        self.send(["租期剩 6 小时"])
        req = self.reqs[0][0]
        self.assertEqual(req.full_url, "https://api.day.app/DEVKEY")
        form = urllib.parse.parse_qs(req.data.decode())
        self.assertEqual(set(form), {"ciphertext", "iv", "title", "body"})
        self.assertEqual((form["title"], form["body"]), (["labmon"], [P.SEALED]))   # 外层只有不含内容的说明：扩展没解开时显示它，不是 Empty Message（#702）
        iv = form["iv"][0]
        self.assertEqual(len(iv), 16)
        self.assertNotIn("租期", req.data.decode())
        plain = subprocess.run(["openssl", "enc", "-d", "-aes-128-cbc", "-K", ENC_KEY.encode().hex(), "-iv", iv.encode().hex()],
                               input=base64.b64decode(form["ciphertext"][0]), capture_output=True, check=True).stdout
        self.assertEqual(json.loads(plain), {"title": "labmon", "body": "租期剩 6 小时", "group": "labmon"})
        self.send(["再一条"])                                             # iv 每条随机
        self.assertNotEqual(urllib.parse.parse_qs(self.reqs[1][0].data.decode())["iv"][0], iv)

    def test_blank_messages_not_sent(self):
        # 空串、纯空白不弹窗、不推，记一行说是哪个类别、哪里来的（#702）；同一批里有内容的照推
        self.write(f'push = "bark"\n[bark]\nkey = "DEVKEY"\nencrypt_key = "{ENC_KEY}"\n')
        self.assertIsNone(S.notify(["", "  \n "], cat="fleet_ops"))
        self.assertEqual((self.popups, self.reqs), ([], []))
        self.assertEqual(len(self.logs), 1)
        self.assertIn("空推送", self.logs[0])
        self.assertIn("fleet_ops", self.logs[0])
        self.logs.clear()
        self.send(["", "a 掉线\n"])
        self.assertEqual(self.popups, ["a 掉线"])
        self.assertEqual(len(self.reqs), 1)
        conf = P.parse({"push": "bark", "bark": {"key": "K"}})
        with self.assertRaises(ValueError):                              # 推送的汇合处同样不发空的（看门狗也走它）
            P.one(conf, " \t")
        self.assertEqual(len(self.reqs), 1)

    def test_long_message_cut_to_fit_apns(self):
        # 太长的截短并注明“详见看板”：加密后连同 bark-server 的外层仍在 APNs 4096 字节以内（#702）；
        # 标题取 80 字，正文全是汉字和换行（JSON 里最占地方）
        long = ("共享盘净增很多，大头在运行目录\n" * 400).strip()
        title = "标" * 80
        for enc in (ENC_KEY, None):
            with self.subTest(encrypted=bool(enc)):
                self.reqs.clear()
                conf = P.parse({"push": "bark", "bark": {"key": "DEVKEY", **({"encrypt_key": enc} if enc else {})}})
                P.one(conf, long, title)
                req = self.reqs[0][0]
                if enc:
                    form = urllib.parse.parse_qs(req.data.decode())
                    iv, ct = form["iv"][0], form["ciphertext"][0]
                    plain = subprocess.run(["openssl", "enc", "-d", "-aes-128-cbc", "-K", ENC_KEY.encode().hex(), "-iv", iv.encode().hex()],
                                           input=base64.b64decode(ct), capture_output=True, check=True).stdout
                    fields = json.loads(plain)
                    aps = {"aps": {"alert": {"title": form["title"][0], "body": form["body"][0]}, "sound": "1107.caf",
                                   "category": "myNotificationCategory", "mutable-content": 1}, "ciphertext": ct, "iv": iv}
                else:
                    fields = json.loads(req.data)
                    aps = {"aps": {"alert": {"title": fields["title"], "body": fields["body"]}, "sound": "1107.caf",
                                   "category": "myNotificationCategory", "mutable-content": 1, "thread-id": "labmon"}, "group": "labmon"}
                self.assertTrue(fields["body"].endswith("…（详见看板）"))
                self.assertTrue(long.startswith(fields["body"][:-len("…（详见看板）")]))
                self.assertLessEqual(len(json.dumps(aps, ensure_ascii=False, separators=(",", ":")).encode()), 4096)
        self.assertEqual(P.body("短的 \n"), "短的")                      # 不长的原样（只去首尾空白）
        self.assertEqual(P.body(P.body(long)), P.body(long))             # 截过的再过一遍不变


    def test_split_notice_and_batch_dedup(self):
        """#808：split_notice 按首个中文冒号拆锁屏标题与正文，不拆 ASCII 冒号；单批重复消息只推 1 次。"""
        self.assertEqual(P.split_notice("h1 掉线：10:12 起连不上，租期已到"), ("h1 掉线", "10:12 起连不上，租期已到"))
        self.assertEqual(P.split_notice("10:30 访问 https://example.com 失败"), ("labmon", "10:30 访问 https://example.com 失败"))
        self.assertEqual(P.split_notice("超" * 40 + "：正文"), ("labmon", "超" * 40 + "：正文"))
        self.assertEqual(P.split_notice("第一行\n第二行：正文"), ("labmon", "第一行\n第二行：正文"))
        self.assertEqual(P.split_notice("h1 掉线："), ("labmon", "h1 掉线："))
        self.assertEqual(P.split_notice("   "), ("labmon", ""))
        # 端到端验证 Bark 与 ntfy 均拆出短标题，且同批重复消息去重只发 1 次
        S.set_user_push("amy", {"push": "bark", "bark": {"key": "K1", "encrypt_key": ENC_KEY}})
        S.notify(["h1 掉线：10:12 起连不上", "h1 掉线：10:12 起连不上", ""], to=["amy"], cat="host_lease").join(5)
        self.assertEqual(len(self.reqs), 1)
        form = urllib.parse.parse_qs(self.reqs[0][0].data.decode())
        self.assertEqual((form["title"], form["body"]), (["labmon"], [P.SEALED]))  # 加密外层不泄露标题与正文
        plain = subprocess.run(["openssl", "enc", "-d", "-aes-128-cbc", "-K", ENC_KEY.encode().hex(),
                                "-iv", form["iv"][0].encode().hex()],
                               input=base64.b64decode(form["ciphertext"][0]), capture_output=True, check=True).stdout
        self.assertEqual(json.loads(plain), {"title": "h1 掉线", "body": "10:12 起连不上", "group": "labmon"})


class NotifyDeliveryTest(NotifyBase, MediumTest):
    def test_maintenance_kill_delivery(self):
        from labmon import records, users
        self.write('push = "ntfy"\ninclude_info = true\n[ntfy]\ntopic = "isolated"\n', user="u1")
        receipt = {"owner_uid": "original", "project": "demo"}
        row = dict(action="kill", actor="operator", project="demo", job="task", reason="check disk", actual_host="nodeA",
                   t=1, requeue=True, result="succeeded")
        with mock.patch.object(users, "_read", return_value={"users": {"u1": {"uid": "original", "lang": "en"}}}), \
                mock.patch.object(users, "owner_of", return_value="u1") as owner, mock.patch.object(P, "one", wraps=P.one) as send:
            for level, result in (("info", "succeeded"), ("warn", "unknown")):
                msg = records.maintenance_event(dict(row, result=result))["msg"]
                S.notify([msg], cat="project_alert", to=["u1"], maintenance=receipt, severity=level)
                self.assertEqual(send.call_args.kwargs["severity"], level)
                payload = json.loads(self.reqs[-1][0].data)
                self.assertIn("terminate and requeue", payload["message"])
                self.assertEqual(payload.get("priority"), 2 if level == "info" else None)
            owner.return_value = "u2"
            S.notify([msg], cat="project_alert", to=["u1"], maintenance=receipt)
            self.assertEqual(receipt["delivery_result"], "skipped")
            self.assertEqual(send.call_count, 2)

    def test_maintenance_uid_and_private_audit(self):
        from labmon import i18n, records, users
        self.write('push = "ntfy"\n[ntfy]\ntopic = "isolated"\n', user="u1")
        receipt = {"owner_uid": "original"}
        msg = i18n.notice("maintenance_succeeded", actor="operator", project="demo", job="task", reason="synthetic reason")
        with mock.patch.object(users, "_read", return_value={"users": {"u1": {"uid": "original", "lang": "en"}}}), \
                mock.patch.object(records, "log_notify") as audit:
            S.notify([msg], cat="project_alert", to=["u1"], maintenance=receipt)
            self.assertEqual(receipt["delivery_result"], "sent")
            self.assertIn("synthetic reason", json.loads(self.reqs[0][0].data)["message"])
            self.assertNotIn("synthetic reason", str(audit.call_args))
            self.assertNotIn("synthetic reason", str(self.logs))
            receipt["owner_uid"] = "replaced"
            S.notify([msg], cat="project_alert", to=["u1"], maintenance=receipt)
            self.assertEqual(receipt["delivery_result"], "skipped")
            with self.assertRaises(ValueError):
                S.notify([msg], cat="project_alert", maintenance=receipt)
        self.assertEqual(len(self.reqs), 1)
        self.assertFalse(self.popups)

    def test_ntfy(self):
        self.write('push = "ntfy"\n[ntfy]\ntopic = "labmon-abc"\ntoken = "tk_test"\n')
        self.send(["共享盘快满"])
        req = self.reqs[0][0]
        self.assertEqual(req.full_url, "https://ntfy.sh/")
        self.assertEqual(req.get_header("Authorization"), "Bearer tk_test")
        self.assertEqual(json.loads(req.data), {"topic": "labmon-abc", "title": "labmon", "message": "共享盘快满"})

    def test_ntfy_self_hosted_no_token(self):
        self.write('push = "ntfy"\n[ntfy]\ntopic = "t"\nserver = "https://ntfy.example.org"\n')
        self.send(["x"])
        req = self.reqs[0][0]
        self.assertEqual(req.full_url, "https://ntfy.example.org/")
        self.assertIsNone(req.get_header("Authorization"))

    def test_slow_push_does_not_block(self):
        # 推送卡住（连不上、超时）：notify 马上返回，采集线程不等；之后失败只记一行日志
        gate = threading.Event()

        def stuck(req, timeout):
            gate.wait(5)
            raise TimeoutError("timed out")
        self.resp = stuck
        self.write('push = "ntfy"\n[ntfy]\ntopic = "t"\n')
        t0 = time.monotonic()
        th = S.notify(["a 掉线"], cat="host_lease")
        self.assertLess(time.monotonic() - t0, 2.5)
        self.assertTrue(th.is_alive())
        gate.set()
        th.join(5)
        self.assertEqual(len(self.reqs), 1)                              # 不重试
        self.assertEqual(len(self.logs), 1)
        self.assertIn("推送失败", self.logs[0])

    def test_queue_full_and_worker_survives_exception(self):
        from labmon import records as RC
        self.write('push = "ntfy"\n[ntfy]\ntopic = "demo"\n')
        entered, release = threading.Event(), threading.Event()

        def stuck(*args, **kwargs):
            entered.set()
            release.wait(5)
            raise RuntimeError("异常")

        with mock.patch.object(S._pending, "maxsize", 1), mock.patch.object(P, "one", side_effect=stuck) as send:
            first = S.notify(["一"], cat="host_lease")
            try:
                self.assertTrue(entered.wait(5))
                second = S.notify(["二"], cat="host_lease")
                self.assertIsNone(S.notify(["三"], cat="host_lease"))
                self.assertTrue(second.is_alive())
                send.side_effect = None
            finally:
                release.set()
            first.join(timeout=5)
            second.join(timeout=5)
            self.assertFalse(first.is_alive() or second.is_alive())
            self.assertEqual(send.call_count, 2)
        self.assertEqual(RC.records(cat="notify", nres="failed")[0]["code"], "queue_full")
        self.assertEqual(RC.records(cat="notify", nres="sent")[0]["detail"], "二")

    def test_failure_logged_no_retry(self):
        self.resp = lambda req, timeout: _Resp(b'{"code":400,"message":"failed to get device token"}')
        self.write('push = "bark"\n[bark]\nkey = "SECRETKEY"\n')
        self.send(["a", "b"])
        self.assertEqual(len(self.reqs), 1)                              # 摘要一次，不重试
        self.assertEqual(len(self.logs), 1)
        self.assertIn("推送失败", self.logs[0])
        self.assertNotIn("SECRETKEY", "".join(self.logs))                 # 日志里不写密钥

    def test_bad_config_still_popup(self):
        # 配错：弹窗照弹、不推，记一行日志说错在哪
        for text, word in (('push = "slack"\n', "push"), ('push = "bark"\n', "key"), ('push = "ntfy"\n[ntfy]\n', "topic"),
                           ('push = "bark"\n[bark]\nkey = "K"\nencrypt_key = "short"\n', "encrypt_key"), ('push = \n', "boss.toml")):
            with self.subTest(text=text):
                self.popups.clear(), self.reqs.clear(), self.logs.clear()
                self.write(text)
                self.assertIsNone(self.send(["a"]))
                self.assertEqual((self.popups, self.reqs), (["a"], []))
                self.assertEqual(len(self.logs), 1)
                self.assertIn(word, self.logs[0])

    def test_no_push_key_only_popup(self):
        # 文件在、没写 push（比如两段都写好了还没选）：只弹窗
        self.write('[bark]\nkey = "K"\n')
        self.assertIsNone(self.send(["a"]))
        self.assertEqual((self.popups, self.reqs, self.logs), (["a"], [], []))

    def test_notify_recipient_dedup_case_insensitive(self):
        """notify(to=...) 按账号名大小写不敏感与去空白去重，只推 1 条（#486）。"""
        self.write('push = "ntfy"\n[ntfy]\ntopic = "alice-topic"\n', user="alice")
        th = S.notify(["重复收件人测试"], to=["Alice", "alice", " ALICE ", "", "  "], cat="host_lease")
        if th:
            th.join(5)
        self.assertEqual(len(self.reqs), 1)
        self.assertEqual(json.loads(self.reqs[0][0].data)["topic"], "alice-topic")


class PersonalNotifyTest(NotifyBase, MediumTest):
    def test_personal_push_rejects_unknown_server_and_malformed_kind(self):
        for who in ("amy", "boss"):
            for form in ({"push": {"bad": "secret"}},
                         {"push": "ntfy", "ntfy": {"topic": "secret", "server": "http://127.0.0.1:9000"}}):
                with self.assertRaises(ConfigError) as cm:
                    S.set_user_push(who, form)
                self.assertNotIn("secret", str(cm.exception))
            self.assertFalse(S.user_push_file(who).exists())
        self.build_opener.assert_not_called()

    def test_admin_self_hosted_server_allowlist_and_ssrf_boundary(self):
        # 宿主机上管理员配置文件声明自建 ntfy 地址（如旧 notify.toml 迁移而来）
        self.write('push = "ntfy"\n[ntfy]\ntopic = "boss-t"\nserver = "https://ntfy.example.org"\n', user="boss")
        # 管理员自己可正常读取与改 mute/keep_credentials，且保留 personal=True 防重定向
        cur = S.user_push("boss")
        self.assertEqual(cur["server"], "https://ntfy.example.org")
        self.assertTrue(cur.get("personal"))
        S.set_user_push("boss", {"mute": ["service"]})
        self.assertEqual(S.user_push("boss")["server"], "https://ntfy.example.org")
        # 普通用户同渠道可使用管理员自建地址，但跨渠道或内网地址仍被拦截
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "amy-t", "server": "https://ntfy.example.org"}})
        self.assertEqual(S.user_push("amy")["server"], "https://ntfy.example.org")
        with self.assertRaises(ConfigError):
            S.set_user_push("amy", {"push": "bark", "bark": {"key": "k", "server": "https://ntfy.example.org"}})
        with self.assertRaises(ConfigError):
            S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "amy-t", "server": "http://127.0.0.1:9000"}})
        # 管理员也不能经网页 API 把地址改成未授权内网地址
        with self.assertRaises(ConfigError):
            S.set_user_push("boss", {"push": "ntfy", "ntfy": {"topic": "boss-t", "server": "http://127.0.0.1:9000"}})

    def test_personal_push_is_private_and_targeted(self):
        form = {"push": "ntfy", "ntfy": {"topic": "topicsecret", "token": "token-secret"}}
        S.set_user_push("amy", form)
        S.set_user_push("bob", {"push": "bark", "bark": {"key": "other"}})
        if sys.platform != "win32":
            self.assertEqual(S.user_push_file("amy").stat().st_mode & 0o777, 0o600)
        self.assertNotIn("topicsecret", str(S.push_view("amy")))
        self.assertNotIn("token-secret", str(S.push_view("amy")))
        S.notify(["一条消息"], to=["amy"], cat="host_lease").join(5)
        self.assertEqual([r.full_url for r, _ in self.reqs], ["https://ntfy.sh/"])
        self.assertEqual(json.loads(self.reqs[0][0].data)["topic"], "topicsecret")
        self.assertEqual(self.popups, [])
        self.assertIsInstance(self.build_opener.call_args.args[0](), P.urllib.request.HTTPRedirectHandler)
        self.assertIsNone(self.build_opener.call_args.args[0]().redirect_request(None, None, None, None, None, None))

    def test_admin_target_is_not_pushed_twice(self):
        from labmon import users as U
        S.set_user_push("boss1", {"push": "bark", "bark": {"key": "same"}})
        S.set_user_push("boss2", {"push": "bark", "bark": {"key": "same"}})
        with mock.patch.object(U, "admins", return_value=["boss1", "boss2"]):
            self.send(["一条消息"])
        self.assertEqual(len(self.reqs), 1)

    def test_mute_validation_and_roundtrip(self):
        # 未知类别或非列表拒绝落盘
        for bad in ("host_lease", ["unknown_cat"], [123]):
            with self.assertRaises(ConfigError):
                S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "t1"}, "mute": bad})
        self.assertFalse(S.user_push_file("amy").exists())
        # 合法 mute 归一化并可读写往返
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "secret-topic-99", "token": "tk-secret-1"}, "mute": ["host_lease", "host_lease"]})
        self.assertEqual(S.user_push("amy")["mute"], ["host_lease"])
        v_user = S.push_view("amy", admin=False)
        v_admin = S.push_view("amy", admin=True)
        self.assertEqual(v_user["mute"], ["host_lease"])
        self.assertEqual([c["id"] for c in v_user["cats"]], ["project_alert", "host_lease"])
        self.assertEqual([c["id"] for c in v_admin["cats"]], ["project_alert", "host_lease", "fleet_ops", "service"])
        self.assertNotIn("secret-topic-99", str(v_user))
        self.assertNotIn("tk-secret-1", str(v_user))

    def test_update_mute_only_keeps_credentials(self):
        # 未配推送时仅改 mute 拒绝
        with self.assertRaises(ConfigError):
            S.set_user_push("amy", {"mute": ["host_lease"]})
        # 先保存带加密密钥的 Bark 配置
        S.set_user_push("amy", {"push": "bark", "bark": {"key": "DEVKEY999", "encrypt_key": ENC_KEY}})
        # 仅改 mute：旧 key 与 encrypt_key 完整保留，且 push_view 不暴露原文
        msg = S.set_user_push("amy", {"mute": ["project_alert"]})
        self.assertIn("测试推送", msg)
        cur = S.user_push("amy")
        self.assertEqual(cur["key"], "DEVKEY999")
        self.assertEqual(cur["encrypt_key"], ENC_KEY)
        self.assertEqual(cur["mute"], ["project_alert"])
        # 同渠道 keep_credentials=True 留空 key 但更换 encrypt_key
        S.set_user_push("amy", {"push": "bark", "keep_credentials": True, "bark": {"encrypt_key": "fedcba9876543210"}, "mute": []})
        cur2 = S.user_push("amy")
        self.assertEqual(cur2["key"], "DEVKEY999")
        self.assertEqual(cur2["encrypt_key"], "fedcba9876543210")
        self.assertEqual(cur2["mute"], [])
        self.assertNotIn("DEVKEY999", str(S.push_view("amy")))
        self.assertNotIn("fedcba9876543210", str(S.push_view("amy")))

    def test_same_channel_key_swap_keeps_secret_server_mute_and_clear_secret(self):
        from labmon import users as U
        # 宿主机上管理员配置了自建 Bark server + 加密密钥 + mute
        custom_srv = "https://bark.lab.example/sub"
        f = S.user_push_file("boss")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(P.dump({
            "push": "bark", "server": custom_srv, "key": "OLDKEY111", "encrypt_key": ENC_KEY,
            "mute": ["service"],
        }), encoding="utf-8")
        with mock.patch.object(U, "admins", return_value=["boss"]):
            # 1. 同渠道换新 key、留空加密密钥且不传 server/mute：全部保留不清空
            S.set_user_push("boss", {"push": "bark", "keep_credentials": True, "bark": {"key": "NEWKEY222"}})
            cur = S.user_push("boss")
            self.assertEqual(cur["key"], "NEWKEY222")
            self.assertEqual(cur["encrypt_key"], ENC_KEY)
            self.assertEqual(cur["server"], custom_srv)
            self.assertEqual(cur["mute"], ["service"])
            # 2. 勾选 clear_secret=True 单独清除加密密钥，保留 key、自建 server、mute
            S.set_user_push("boss", {"push": "bark", "keep_credentials": True, "clear_secret": True, "bark": {}})
            cur2 = S.user_push("boss")
            self.assertEqual(cur2["key"], "NEWKEY222")
            self.assertIsNone(cur2.get("encrypt_key"))
            self.assertEqual(cur2["server"], custom_srv)
            self.assertEqual(cur2["mute"], ["service"])
            v = S.push_view("boss", admin=True)
            self.assertFalse(v["encrypted"])
            self.assertEqual(v["server"], custom_srv)
            # 3. ntfy 同渠道换 topic 保 token，再 clear_secret 清 token
            S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "old-t", "token": "tk-123"}, "mute": ["host_lease"]})
            S.set_user_push("amy", {"push": "ntfy", "keep_credentials": True, "ntfy": {"topic": "new-t"}})
            ac = S.user_push("amy")
            self.assertEqual(ac["topic"], "new-t")
            self.assertEqual(ac["token"], "tk-123")
            self.assertEqual(ac["mute"], ["host_lease"])
            S.set_user_push("amy", {"push": "ntfy", "keep_credentials": True, "clear_secret": True, "ntfy": {"token": "ignored"}})
            ac2 = S.user_push("amy")
            self.assertEqual(ac2["topic"], "new-t")
            self.assertIsNone(ac2.get("token"))
            self.assertEqual(ac2["mute"], ["host_lease"])

    def test_bark_url_normalize_and_reject_mismatched_server(self):
        from labmon import users as U
        # 1. 官方服自动提取完整链接中的设备 key
        S.set_user_push("amy", {"push": "bark", "bark": {"key": "https://api.day.app/AbCdEf123456/测试标题/测试正文?sound=minuet"}})
        self.assertEqual(S.user_push("amy")["key"], "AbCdEf123456")
        self.assertEqual(S.user_push("amy")["server"], "https://api.day.app")
        # 2. 官方服拒绝贴入其他服务器地址、缺 key、/push 路径与含斜杠非 URL
        for bad_key in (
            "https://other-bark.example/AbCdEf123456/test",
            "https://api.day.app/",
            "https://api.day.app/push",
            "api.day.app/AbCdEf123456",
            "AbCdEf123456/正文",
            "AbCd Ef",
        ):
            with self.assertRaises(ConfigError, msg=f"应拒绝非法 Bark key: {bad_key!r}"):
                S.set_user_push("amy", {"push": "bark", "bark": {"key": bad_key}})
        # 3. 管理员自建服（含路径前缀）：同服链接自动提取，官方服链接明确拦截不误提取
        custom_srv = "https://bark.lab.example/sub"
        f = S.user_push_file("boss")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(P.dump({"push": "bark", "server": custom_srv, "key": "INITKEY"}), encoding="utf-8")
        with mock.patch.object(U, "admins", return_value=["boss"]):
            S.set_user_push("boss", {"push": "bark", "keep_credentials": True,
                                     "bark": {"key": f"{custom_srv}/SelfHostedKey9/hello"}})
            self.assertEqual(S.user_push("boss")["key"], "SelfHostedKey9")
            self.assertEqual(S.user_push("boss")["server"], custom_srv)
            with self.assertRaises(ConfigError) as cm:
                S.set_user_push("boss", {"push": "bark", "keep_credentials": True,
                                         "bark": {"key": "https://api.day.app/WrongServerKey/hello"}})
            self.assertIn(custom_srv, str(cm.exception))

    def test_legacy_push_file_ignores_retired_settings(self):
        path = S.user_push_file("amy")
        path.parent.mkdir(parents=True, exist_ok=True)
        for mute in ([], ["host_lease"]):
            old = json.dumps(["session_action", *mute])
            path.write_text(f'push = "ntfy"\nmute = {old}\ninclude_info = true\n'
                            '[ntfy]\ntopic = "demo"\n[session]\nprojects = ["*"]\n', encoding="utf-8")
            view = S.push_view("amy")
            self.assertTrue(view["set"])
            self.assertTrue(view["include_info"])
            self.assertEqual(view["mute"], mute)
            self.assertFalse({"session", "session_status", "session_quota", "holidays"} & view.keys())
            S.set_user_push("amy", {"dnd_enabled": True})
            self.assertNotIn("session", path.read_text(encoding="utf-8"))
            self.assertEqual(S.user_push("amy")["topic"], "demo")
        with self.assertRaises(ConfigError):
            S.set_user_push("amy", {"mute": ["session_action"]})

    def test_notify_filters_by_category_and_test_push_bypasses(self):
        from labmon import users as U
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "amy-t"}, "mute": ["host_lease"]})
        S.set_user_push("boss", {"push": "ntfy", "ntfy": {"topic": "boss-t"}, "mute": ["fleet_ops", "service"]})
        # amy 关闭了 host_lease，收不到 host_lease，但照收 project_alert
        self.assertIsNone(S.notify(["主机 g1 掉线"], to=["amy"], cat="host_lease"))
        self.assertEqual(self.reqs, [])
        S.notify(["项目 p1 磁盘告警"], to=["amy"], cat="project_alert").join(5)
        self.assertEqual(len(self.reqs), 1)
        self.assertEqual(json.loads(self.reqs[0][0].data)["message"], "项目 p1 磁盘告警")
        # boss 关闭了 fleet_ops 和 service，收不到这两类，但照收 host_lease
        self.reqs.clear()
        with mock.patch.object(U, "admins", return_value=["boss"]):
            self.assertIsNone(S.notify(["续租完成"], cat="fleet_ops"))
            self.assertIsNone(S.notify(["宿主机待重启"], cat="service"))
            self.assertEqual(self.reqs, [])
            S.notify(["srv-a 租期剩 6 小时"], cat="host_lease").join(5)
        self.assertEqual(len(self.reqs), 1)
        self.assertEqual(json.loads(self.reqs[0][0].data)["message"], "srv-a 租期剩 6 小时")
        # 即使把全部类别都静音，测试推送 POST /api/push/test 依然正常发出
        self.reqs.clear()
        S.set_user_push("amy", {"mute": ["project_alert", "host_lease", "fleet_ops", "service"]})
        out = S.user_push_test("amy")
        self.assertIn("已推到", out)
        self.assertEqual(len(self.reqs), 1)
        payload = json.loads(self.reqs[0][0].data)
        self.assertEqual(payload["title"], "labmon 试推")
        self.assertIn("已连通", payload["message"])

    def test_set_user_push_serializes_concurrent_field_updates(self):
        # 删除不存在目录的用户时不创建 notify.d 目录
        S.set_user_push("ghost", None)
        self.assertFalse(S.user_push_file("ghost").parent.exists())
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "amy-t"}})
        orig_write = S.write_atomic
        guard = threading.Lock()
        active = 0
        max_active = 0
        errors: list[BaseException] = []
        entered, release = threading.Event(), threading.Event()
        second_started = threading.Event()

        def slow_write(path, text, mode=0o600):
            nonlocal active, max_active
            with guard:
                active += 1
                max_active = max(max_active, active)
            try:
                if not entered.is_set():
                    entered.set()
                    release.wait(timeout=5)
                orig_write(path, text, mode=mode)
            finally:
                with guard:
                    active -= 1

        def worker(patch: dict, mark: threading.Event | None = None) -> None:
            try:
                if mark is not None:
                    entered.wait(timeout=5)
                    mark.set()
                S.set_user_push("amy", patch)
            except BaseException as exc:
                errors.append(exc)

        with mock.patch.object(S, "write_atomic", side_effect=slow_write):
            t1 = threading.Thread(target=worker, args=({"escalate_push": True},))
            t2 = threading.Thread(target=worker, args=({"dnd_enabled": True, "dnd_start": "22:30", "mute": ["host_lease"]}, second_started))
            t1.start()
            t2.start()
            self.assertTrue(second_started.wait(timeout=5))
            release.set()
            t1.join(timeout=5)
            t2.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertEqual(max_active, 1)
        conf = S.user_push("amy")
        self.assertIsNotNone(conf)
        self.assertEqual(conf["topic"], "amy-t")
        self.assertTrue(conf["escalate_push"])
        self.assertTrue(conf["dnd_enabled"])
        self.assertEqual(conf["dnd_start"], "22:30")
        self.assertEqual(conf["mute"], ["host_lease"])

class AudienceTest(NotifyBase, MediumTest):
    """只推给用户的那份（#142）：工作台一轮的 notices 推，只给实验会话的 wake 不推。"""

    def test_overview_once(self):
        from labmon import serve as SV
        self.write('push = "bark"\n[bark]\nkey = "K"\n')
        snap = {"notices": ["srv-a 掉线"], "wake": [{"key": "borrow:x", "msg": "借到卡了：给会话的", "hosts": ["g1"]}]}
        threads = []
        real = S.notify

        def spy(msgs, **kw):
            th = real(msgs, **kw)
            threads.append(th)
            return th
        with mock.patch.object(SV.O, "collect", lambda projects, **kw: snap), mock.patch.object(SV.O, "relaunch", lambda s: []), \
                mock.patch.object(SV, "notify", spy), mock.patch.object(SV, "log", lambda m: None):
            SV.Overview([]).once()
        for th in threads:
            if th is not None:
                th.join(5)
        self.assertEqual([json.loads(r.data)["body"] for r, _ in self.reqs], ["srv-a 掉线"])


class NotifyTestCommand(NotifyBase, LargeTest):
    """labmon notify test [--user 账号] [文字]：测试指定账号（缺省为唯一管理员）的个人推送配置。"""

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = main(["notify", "test", *args])
        return rc, out.getvalue()

    def test_ok(self):
        self.write('push = "bark"\n[bark]\nkey = "DEVKEY123456"\nencrypt_key = "' + ENC_KEY + '"\n')
        rc, out = self.run_cli()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.reqs), 1)
        self.assertIn("boss", out)
        self.assertIn("Bark", out)
        self.assertIn("已发出", out)
        self.assertNotIn("DEVKEY123456", out)                           # 密钥打码
        self.assertNotIn(ENC_KEY, out)
        self.assertEqual(len(self.popups), 1)

    def test_custom_text(self):
        self.write('push = "ntfy"\n[ntfy]\ntopic = "t"\n')
        rc, out = self.run_cli("你好")
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(self.reqs[0][0].data)["message"], "你好")

    def test_explicit_user_flag(self):
        self.write('push = "ntfy"\n[ntfy]\ntopic = "amy-t"\n', user="amy")
        rc, out = self.run_cli("--user", "amy", "测试指定账号")
        self.assertEqual(rc, 0, out)
        self.assertIn("amy", out)
        self.assertEqual(json.loads(self.reqs[0][0].data)["topic"], "amy-t")
        self.assertEqual(json.loads(self.reqs[0][0].data)["message"], "测试指定账号")

    def test_multiple_admins_requires_user_flag(self):
        from labmon import users as U
        self.write('push = "ntfy"\n[ntfy]\ntopic = "b2"\n', user="boss2")
        with mock.patch.object(U, "admins", return_value=["boss1", "boss2"]):
            rc, out = self.run_cli()
            self.assertEqual(rc, 1)
            self.assertIn("--user", out)
            self.assertEqual(self.reqs, [])
            rc2, out2 = self.run_cli("--user", "boss2")
            self.assertEqual(rc2, 0, out2)
            self.assertEqual(len(self.reqs), 1)

    def test_no_admin_returns_error(self):
        from labmon import users as U
        with mock.patch.object(U, "admins", return_value=[]):
            rc, out = self.run_cli()
        self.assertEqual(rc, 1)
        self.assertIn("初始化管理员", out)
        self.assertEqual(self.reqs, [])

    def test_not_configured(self):
        rc, out = self.run_cli()
        self.assertEqual(rc, 1)
        self.assertIn("我的账号", out)
        self.assertIn(str(S.user_push_file("boss")), out)
        self.assertEqual(self.reqs, [])
        # 若宿主机仍有旧 notify.toml，给出一次性 mv 迁移提示且不发送
        self.conf.write_text('push = "ntfy"\n[ntfy]\ntopic = "legacy"\n', encoding="utf-8")
        rc2, out2 = self.run_cli()
        self.assertEqual(rc2, 1)
        self.assertIn("chmod 600", out2)
        self.assertIn(str(self.conf), out2)
        self.assertEqual(self.reqs, [])

    def test_bad_config(self):
        self.write('push = "bark"\n')
        rc, out = self.run_cli()
        self.assertEqual(rc, 3)
        self.assertIn("key", out)

    def test_send_failed(self):
        def boom(req, timeout):
            raise OSError("connection refused")
        self.resp = boom
        self.write('push = "ntfy"\n[ntfy]\ntopic = "t"\n')
        rc, out = self.run_cli()
        self.assertEqual(rc, 1)
        self.assertIn("connection refused", out)

    def test_loose_permission_warned(self):
        self.write('push = "ntfy"\n[ntfy]\ntopic = "t"\n', mode=0o644)
        rc, out = self.run_cli()
        self.assertEqual(rc, 0, out)
        self.assertIn("chmod 600", out)

    def test_no_notify_env(self):
        self.write('push = "ntfy"\n[ntfy]\ntopic = "t"\n')
        with mock.patch.dict(os.environ, {"LABMON_NO_NOTIFY": "1"}):
            rc, out = self.run_cli()
        self.assertEqual(rc, 1)
        self.assertIn("LABMON_NO_NOTIFY", out)
        self.assertEqual(self.reqs, [])


def _cn_ts(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    from datetime import datetime, timedelta, timezone
    return datetime(year, month, day, hour, minute, tzinfo=timezone(timedelta(hours=8))).timestamp()


class NotifyMatrixIntegrationTest(NotifyBase, MediumTest):
    """Issue #489：普通成员与管理员全站推送矩阵端到端集成测试（真实上游 fleet.tick / disk.update / overview._notices / serve 入口）。"""

    REAL_USERS = True

    def setUp(self):
        super().setUp()
        from labmon import projects as PJ, users as U
        self.root = self.d / "state"
        self.root.mkdir()
        self.hf = self.d / "hosts.toml"
        self.U, self.PJ = U, PJ
        with mock.patch("labmon.fleet.registered_people", return_value={"BOSS1": {}, "BOSS2": {}, "AMY": {}, "BOB": {}}):
            for name, role, by, person in (
                ("boss1", "admin", "cli", "BOSS1"),
                ("boss2", "admin", "boss1", "BOSS2"),
                ("amy", "user", "boss1", "AMY"),
                ("bob", "user", "boss1", "BOB"),
            ):
                code = U.add(name, role, by, person=person)
                U.setup(name, code, "pass12345", "lan", "ua")
        for u in ("boss1", "boss2", "amy", "bob"):
            S.set_user_push(u, {"push": "ntfy", "ntfy": {"topic": f"{u}-topic"}})

    def _sent_topics_msgs(self) -> list[tuple[str, str]]:
        out = []
        for req, _ in self.reqs:
            d = json.loads(req.data)
            out.append((d["topic"], d["message"]))
        return out

    def test_promoted_alias_link_has_one_sender(self):
        from labmon import config as CF, fleet as F, overview as O
        from labmon.state import state_dir
        self.hf.write_text(
            '[fleet]\ninterval = 600\nlease_days = 7\n'
            '[[hosts]]\nid = "worker"\nssh = "root@192.0.2.10"\nport = 15010\n'
            '[[fleet.servers]]\nid = "slot"\nholder = "AMY"\nssh = "root@192.0.2.10"\nport = 15010\npool = "P"\n',
            encoding="utf-8",
        )
        self.PJ.put_config("demo", 'id = "demo"\n', {}, None, owner="amy", by="test", ops=True)
        h = next(h for h in CF.active_hosts() if h["id"] == "worker")
        cfg = F.conf()
        self.assertEqual(CF.fleet_host_id(cfg["servers"][0]), "worker")
        groups, direct, per_host = {}, {}, {}
        snap = {"host_active_projects": {"worker": ["demo"]}}
        with mock.patch.object(F, "snapshot", return_value=snap):
            for t in (1800000000, 1800000200):
                e = O._host_entry(h, None, "超时", False, None, state_dir(), t)
                self.assertEqual(O.health([e], {"worker": h}, t, per_host=per_host), [])
                F.tick(t, lambda s: (None, "超时"), cfg, force="slot", groups=groups, per_user=direct)
        self.assertEqual(per_host, {})
        self.assertEqual(len(groups["host_lease"]), 1)
        self.assertEqual(direct, {"amy": groups["host_lease"]})

    def test_unpooled_fleet_lease_and_link_dedup_and_guard_category(self):
        from labmon import fleet as F
        t0 = 1_800_000_000
        # 4 台组内服务器：
        # s_off_mgr: AMY 未入池且 manage=false（不在 active_hosts）
        # s_auto:    BOB 未入池且 member_auto 开启（在 active_hosts）
        # s_pool:    AMY 已入共有算力池
        # s_boss:    BOSS1 管理员本人未入池
        self.hf.write_text(
            '[fleet]\ninterval = 600\nlease_days = 7\nguard_idle_min = 60\nkeepalive_cmd = "bash /fake/ka.sh"\n\n'
            '[[hosts]]\nid = "s_pool"\nlabel = "池机"\nssh = "root@192.0.2.10"\nport = 15010\n\n'
            '[[fleet.servers]]\nid = "s_off_mgr"\nholder = "AMY"\nssh = "root@192.0.2.11"\nport = 15011\npool = "pub"\nmanage = false\n\n'
            '[[fleet.servers]]\nid = "s_auto"\nholder = "BOB"\nssh = "root@192.0.2.12"\nport = 15012\npool = "pub"\n\n'
            '[[fleet.servers]]\nid = "s_pool"\nholder = "AMY"\nssh = "root@192.0.2.10"\nport = 15010\npool = "pub"\n\n'
            '[[fleet.servers]]\nid = "s_boss"\nholder = "BOSS1"\nssh = "root@192.0.2.13"\nport = 15013\npool = "pub"\nmanage = false\n\n'
            '[pools.gpu]\nlabel = "共有池"\nhosts = ["s_pool"]\nmembers = ["*"]\n',
            encoding="utf-8",
        )
        cfg = F.conf()
        # 1. 常规租期提醒（24h 档）：未入池机按单台定向推给非管理员持有人，已入池与管理员本人不进 per_user
        started = t0 - 6 * 86400 - 6 * 3600
        sts = {sid: {"started": started, "warned": []} for sid in ("s_off_mgr", "s_auto", "s_pool", "s_boss")}
        per_user: dict[str, list[str]] = {}
        admin_msgs = F.lease_notices(cfg, sts, t0, per_user=per_user)
        self.assertEqual(len(admin_msgs), 1)
        self.assertEqual(sorted(per_user), ["amy", "bob"])
        # amy 只收到未入池的 s_off_mgr 1 条（不收到 s_pool，且消息绝不含 BOB / s_auto）
        self.assertEqual(len(per_user["amy"]), 1)
        self.assertIn("s_off_mgr", per_user["amy"][0])
        self.assertNotIn("s_pool", per_user["amy"][0])
        self.assertNotIn("BOB", per_user["amy"][0])
        # bob 收到未入池的 member_auto 机 s_auto 1 条（overview.health 跳过 in_fleet 租期，不重不漏）
        self.assertEqual(len(per_user["bob"]), 1)
        self.assertIn("s_auto", per_user["bob"][0])
        self.assertIn("Contact an admin", S._render(per_user["bob"], "en")[0][1])
        self.assertNotIn("boss1", per_user)

        self._assert_link_notices(cfg, started, t0)
        self._assert_guard_notices(cfg, started, t0)

    def _assert_link_notices(self, cfg, started, t0):
        from labmon import fleet as F
        from fixtures import KA_PROBE

        # 2. 掉线与恢复去重：
        #    - s_off_mgr（未入池 manage=false）：fleet.tick 推给管理员 + 定向推给 amy
        #    - s_auto（未入池 member_auto）：fleet.tick 同时定向给 bob，总览不再另发
        #    - s_pool（已入池）：fleet.tick 只推管理员，不进 per_user
        F._save_state({sid: {"started": started, "warned": [24, 6]} for sid in ("s_off_mgr", "s_auto", "s_pool", "s_boss")})
        for sid, want_user in (("s_off_mgr", "amy"), ("s_auto", "bob"), ("s_pool", None)):
            g_down, u_down = {}, {}
            F.tick(t0, lambda s: (None, "timeout"), cfg, force=sid, groups=g_down, per_user=u_down)
            F.tick(t0 + 200, lambda s: (None, "timeout"), cfg, force=sid, groups=g_down, per_user=u_down)
            self.assertEqual(len(g_down.get("host_lease") or []), 1)
            if want_user:
                self.assertEqual(list(u_down), [want_user])
                self.assertIn(sid, u_down[want_user][0])
                self.assertIn("Connection failed (timeout)", S._render(u_down[want_user], "en")[0][1])
            else:
                self.assertEqual(u_down, {})
            # 恢复连接
            g_up, u_up = {}, {}
            F.tick(t0 + 350, lambda s: (KA_PROBE, None), cfg, force=sid, groups=g_up, per_user=u_up)
            self.assertFalse(g_up.get("host_lease") or u_up)
            F.tick(t0 + 400, lambda s: (KA_PROBE, None), cfg, force=sid, groups=g_up, per_user=u_up)
            self.assertEqual(len(g_up.get("host_lease") or []), 1)
            if want_user:
                self.assertEqual(list(u_up), [want_user])
                self.assertIn("恢复连接", u_up[want_user][0])
            else:
                self.assertEqual(u_up, {})

    def _assert_guard_notices(self, cfg, started, t0):
        from labmon import fleet as F, serve as SV
        from fixtures import probe_out

        # 3. 保活守护失败拆回 fleet_ops，不再归在 host_lease
        idle_raw = probe_out(clock=t0 + 5000, started=started)
        F._save_state({"s_off_mgr": {"started": started, "warned": [24, 6], "idle_since": t0 + 1000, "last": t0 + 4900}})
        g_guard, u_guard = {}, {}
        ret = F.tick(t0 + 5000, lambda s: (idle_raw, None), cfg, force="s_off_mgr",
                     ssh_fn=lambda s, cmd, input=None, timeout=60: (0, "fail ka.sh 启动失败", ""),
                     groups=g_guard, per_user=u_guard)
        self.assertTrue(any("开保活失败" in m for m in ret))
        self.assertEqual(g_guard.get("host_lease", []), [])
        self.assertEqual(len(g_guard.get("fleet_ops") or []), 1)
        self.assertIn("开保活失败", g_guard["fleet_ops"][0])
        self.assertEqual(u_guard, {})
        # 通过真实 notify_tick 验证：boss1 静音 fleet_ops 后收不到保活守护告警，boss2 正常收到
        S.set_user_push("boss1", {"mute": ["fleet_ops"]})
        threads = []
        orig_notify = S.notify
        with mock.patch.object(S, "notify", side_effect=lambda *a, **kw: (th := orig_notify(*a, **kw), threads.append(th))[0]):
            F.notify_tick(g_guard, u_guard)
        for th in threads:
            if th:
                th.join(5)
        self.assertEqual([t for t, _ in self._sent_topics_msgs()], ["boss2-topic"])
        # serve.Fleet.tick 同样走 notify_tick 分发
        with mock.patch.object(SV.F, "tick", side_effect=lambda **kw: (
            kw["groups"].setdefault("fleet_ops", []).append("保活守护失败测试"),
            kw["per_user"].setdefault("amy", []).append("未入池租期测试"),
            ["保活守护失败测试"],
        )[2]), mock.patch.object(SV, "log", lambda m: None):
            self.reqs.clear()
            threads.clear()
            with mock.patch.object(S, "notify", side_effect=lambda *a, **kw: (th := orig_notify(*a, **kw), threads.append(th))[0]):
                SV.Fleet().tick()
            for th in threads:
                if th:
                    th.join(5)
        sent = self._sent_topics_msgs()
        self.assertIn(("boss2-topic", "保活守护失败测试"), sent)
        self.assertNotIn(("boss1-topic", "保活守护失败测试"), sent)
        self.assertIn(("amy-topic", "未入池租期测试"), sent)

    def test_reservation_category(self):
        from labmon import i18n, overview as O
        groups = {}
        ready = "可以续租"
        reserve = [i18n.notice("renew_reserve_wrap", label="A", msg="已预备", tail=""),
                   i18n.notice("renew_reserve_fail", label="B", reason="超时")]
        with mock.patch.object(O.R, "check", return_value=[*reserve, ready]):
            O._notices([], {}, 1800000000, groups=groups)
        self.assertEqual(groups["host_lease"], [ready])
        for msg in reserve:
            self.assertIn(msg, groups["fleet_ops"])

    def test_shared_disk_personal_over_and_burst_alerts(self):
        from labmon import disk as DK
        from labmon.state import save_json
        G = 2 ** 30
        t0 = 1_800_000_000
        (self.root / "overview" / "fleet").mkdir(parents=True, exist_ok=True)
        save_json(self.root / "overview" / "fleet" / "people.json", {"AMY": {}, "BOSS1": {}})
        self.hf.write_text('[fleet]\ninterval = 600\n\n[[hosts]]\nid = "h1"\nlabel = "共享机"\nssh = "u@192.0.2.20"\n', encoding="utf-8")
        cfg = {"servers": [], "disk": {}}
        u = lambda b, t, **k: {"b": b * G, "n": 2, "m": t, "age": [b * G, 0, 0, 0, 0], "t": t, "s": 5, **k}
        hosts = lambda free, t: [{"id": "h1", "label": "共享机", "status": {"t": t, "info": {"disk": [{"path": "/r/amy", "free": free, "total": 1000}]}}}]

        # 初始扫描：amy 10 GiB，boss1 10 GiB
        ix0 = {"root": "/r", "host": "h1", "t": t0, "listed": t0, "split": [],
               "units": {"/r/amy/d1": u(10, t0), "/r/boss1/d1": u(10, t0)}}
        DK.absorb("100\n" + json.dumps(ix0), t0)
        DK.set_limit("AMY", 20)
        DK.set_limit("BOSS1", 20)
        pu0: dict[str, list[str]] = {}
        _, m0 = DK.update(hosts(200, t0), t0, cfg, per_user=pu0)
        self.assertEqual((m0, pu0), ([], {}))

        # 1. AMY 与 BOSS1 同时越过个人提醒线（25 > 20）：管理员全局 msgs 为空，仅非管理员 amy 收到 over 提醒
        t1 = t0 + 600
        ix1 = {**ix0, "t": t1, "listed": t1, "units": {"/r/amy/d1": u(25, t1), "/r/boss1/d1": u(25, t1)}}
        DK.absorb("101\n" + json.dumps(ix1), t1)
        pu1: dict[str, list[str]] = {}
        _, m1 = DK.update(hosts(200, t1), t1, cfg, per_user=pu1)
        self.assertEqual(m1, [])
        self.assertEqual(list(pu1), ["amy"])
        self.assertIn("提醒线 20 GiB", pu1["amy"][0])
        self.assertIn("20 GiB alert threshold", S._render(pu1["amy"], "en")[0][1])

        # 2. 持续超线下一轮（15 秒后）不重复推送
        pu2: dict[str, list[str]] = {}
        DK.update(hosts(200, t1 + 15), t1 + 15, cfg, per_user=pu2)
        self.assertEqual(pu2, {})

        # 3. 边界抖动：先降到提醒线以下再立刻涨回（< 6 小时冷却），不重复轰炸；满 6 小时后恢复再越线才重新推送
        t2 = t1 + 60
        DK.absorb("102\n" + json.dumps({**ix0, "t": t2, "listed": t2, "units": {"/r/amy/d1": u(15, t2), "/r/boss1/d1": u(15, t2)}}), t2)
        DK.update(hosts(200, t2), t2, cfg, per_user={})
        t3 = t2 + 60
        DK.absorb("103\n" + json.dumps({**ix0, "t": t3, "listed": t3, "units": {"/r/amy/d1": u(25, t3), "/r/boss1/d1": u(25, t3)}}), t3)
        pu3: dict[str, list[str]] = {}
        DK.update(hosts(200, t3), t3, cfg, per_user=pu3)
        self.assertEqual(pu3, {}, "冷却期内边界抖动不得重复推送")

        t4 = t1 + DK.USER_ALERT_COOL_S + 120
        DK.absorb("104\n" + json.dumps({**ix0, "t": t4, "listed": t4, "units": {"/r/amy/d1": u(15, t4), "/r/boss1/d1": u(15, t4)}}), t4)
        DK.update(hosts(200, t4), t4, cfg, per_user={})
        t5 = t4 + 60
        DK.absorb("105\n" + json.dumps({**ix0, "t": t5, "listed": t5, "units": {"/r/amy/d1": u(25, t5), "/r/boss1/d1": u(25, t5)}}), t5)
        pu5: dict[str, list[str]] = {}
        DK.update(hosts(200, t5), t5, cfg, per_user=pu5)
        self.assertEqual(list(pu5), ["amy"])

        self._assert_disk_burst(ix0, u, hosts, t5)

    def _assert_disk_burst(self, ix0, u, hosts, t5):
        from labmon import disk as DK, overview as O, serve as SV

        # 4. burst 集成（经 overview._notices -> user_notice_groups -> serve.push_host_users）：
        #    AMY 与 BOSS1 24h 各暴涨 +60 GiB（剩余 100 GiB）：管理员在 fleet_ops 收到两条，amy 在 project_alert 收到本人 1 条，boss1 不重复
        t6 = t5 + 3600
        DK.absorb("106\n" + json.dumps({**ix0, "t": t6, "listed": t6, "units": {"/r/amy/d1": u(85, t6), "/r/boss1/d1": u(85, t6)}}), t6)
        groups, user_groups = {}, {}
        O._notices(hosts(100, t6), {"h1": {"id": "h1", "label": "共享机"}}, t6, groups=groups, user_groups=user_groups)
        self.assertTrue(any("AMY 共享盘暴涨：近 24 小时" in m for m in groups.get("fleet_ops") or []))
        self.assertTrue(any("BOSS1 共享盘暴涨：近 24 小时" in m for m in groups.get("fleet_ops") or []))
        self.assertEqual(list((user_groups.get("project_alert") or {}).keys()), ["amy"])
        self.assertIn("AMY 共享盘暴涨：近 24 小时", user_groups["project_alert"]["amy"][0])
        self.assertIn("in 24 hours", S._render(user_groups["project_alert"]["amy"], "en")[0][1])
        # 端到端推送校验：amy 收到 project_alert（静音后不收）
        SV.push_host_users({}, {}, user_groups=user_groups)
        S._pending.join()
        self.assertEqual([t for t, _ in self._sent_topics_msgs()], ["amy-topic"])
        # users.view() 剔除 user_notice_groups，不泄露到前端快照
        ident_boss = self.U.Ident("boss1", "admin", frozenset(self.U.SCOPES), "session", "k")
        v_adm = self.U.view(ident_boss, {"generated": t6, "lan": {"ok": True}, "hosts": [], "projects": [], "user_notice_groups": user_groups})
        self.assertNotIn("user_notice_groups", v_adm)

    def test_public_and_pool_host_on_demand_push(self):
        from labmon import serve as SV
        self.hf.write_text(
            '[[hosts]]\nid = "pub1"\nlabel = "公共机"\nssh = "u@192.0.2.30"\nusers = ["amy", "bob"]\n\n'
            '[[hosts]]\nid = "pool1"\nlabel = "池物理机"\nssh = "u@192.0.2.31"\n\n'
            '[[hosts]]\nid = "priv_bob"\nlabel = "Bob私有机"\nssh = "u@203.0.113.32"\nstandalone = true\nshare = "private"\nowner = "bob"\nusers = ["bob"]\n\n'
            '[pools.gpu]\nlabel = "共有池"\nhosts = ["pool1"]\nmembers = ["*"]\n',
            encoding="utf-8",
        )
        self.PJ.put_config("p-amy", 'title = "Amy实验"\nid = "p-amy"\n', {}, None, owner="amy", by="test", ops=True)
        self.PJ.put_config("p-bob", 'title = "Bob实验"\nid = "p-bob"\n', {}, None, owner="bob", by="test", ops=True)
        self.PJ.put_config("p-boss", 'title = "Boss实验"\nid = "p-boss"\n', {}, None, owner="boss1", by="test", ops=True)

        # 场景 A：掉线当轮 hosts[].status=None，靠 regs（未完成队列）与 projects[].lanes 精准识别在跑/排队成员
        snap_down = {
            "hosts": [
                {"id": "pub1", "label": "公共机", "error": "timeout", "status": None},
                {"id": "pool1", "label": "池物理机", "error": "timeout", "status": None},
                {"id": "priv_bob", "label": "Bob私有机", "error": "timeout", "status": None},
            ],
            "regs": [
                {"host": "pub1", "queues": [
                    {"project": "p-amy", "empty": False, "sleeping": False},
                    {"project": "p-bob", "empty": True, "sleeping": False},     # bob 已跑完的空队列不算活跃
                    {"project": "p-boss", "empty": False, "sleeping": False},   # 管理员项目走全局 notices，不重推
                ]},
                {"host": "pool1", "queues": [{"project": "p-amy", "empty": False, "sleeping": False}]},
            ],
            "projects": [],
        }
        pushed = []
        with mock.patch.object(SV, "notify", side_effect=lambda msgs, to=None, cat=None: pushed.append((tuple(to or ()), list(msgs), cat))):
            SV.push_host_users({"pub1": ["公共机 掉线"], "pool1": ["池物理机 掉线"], "priv_bob": ["Bob私有机 掉线"]}, snap=snap_down)
        self.assertEqual(pushed, [
            (("amy",), ["公共机 掉线"], "host_lease"),
            (("amy",), ["池物理机 掉线"], "host_lease"),
            (("bob",), ["Bob私有机 掉线"], "host_lease"),
        ])

        # 场景 B：恢复连接时 hosts[].status 有 running/waiting，无活跃任务的公共机与池机不打扰任何人
        snap_up = {
            "hosts": [
                {"id": "pub1", "label": "公共机", "status": {"running": [], "waiting": [], "queues": []}},
                {"id": "pool1", "label": "池物理机", "status": {"running": [{"project": "p-bob", "name": "j1"}], "waiting": [], "queues": []}},
            ],
            "regs": [],
            "projects": [],
        }
        pushed.clear()
        with mock.patch.object(SV, "notify", side_effect=lambda msgs, to=None, cat=None: pushed.append((tuple(to or ()), list(msgs), cat))):
            SV.push_host_users({"pub1": ["公共机 恢复连接"], "pool1": ["池物理机 恢复连接"]}, snap=snap_up)
        self.assertEqual(pushed, [(("bob",), ["池物理机 恢复连接"], "host_lease")])

        self._assert_slot_disconnect(pushed)

    def _assert_slot_disconnect(self, pushed):
        from labmon import serve as SV

        # 场景 C（Codex P2 回归）：仅通过 labmon_worker.py slot 运行实验（无 regs 登记、无项目清单车道），
        # 主机连续多轮失联触发掉线时 hosts[].status=None，经 health.json -> host_active_projects 仍精准推给该成员，且 users.view() 不外泄
        from labmon import config as CF, overview as O
        hcfg = {h["id"]: CF.host_defaults(h) for h in CF.active_hosts()}
        t_slot = 1_800_005_000
        # 第 1 轮在线：amy 在 pool1 上仅跑一个 slot 任务（无 queues/regs）
        ha1: dict[str, list[str]] = {}
        O.health([{"id": "pool1", "label": "池物理机", "error": None,
                   "status": {"running": [{"project": "p-amy", "name": "slot-1", "kind": "slot"}], "waiting": [], "queues": []}}],
                 hcfg, t_slot, host_active=ha1)
        self.assertEqual(ha1.get("pool1"), ["p-amy"])
        # 第 2、3 轮连续失联（status=None）：第 3 轮触发掉线，host_active 仍保留掉线前的 ["p-amy"]
        ph_down, ha_down = {}, {}
        O.health([{"id": "pool1", "label": "池物理机", "error": "timeout", "status": None}], hcfg, t_slot + 60, per_host=ph_down, host_active=ha_down)
        self.assertEqual(ph_down, {})
        O.health([{"id": "pool1", "label": "池物理机", "error": "timeout", "status": None}], hcfg, t_slot + 240, per_host=ph_down, host_active=ha_down)
        self.assertEqual(len(ph_down.get("pool1") or []), 1)
        self.assertEqual(ha_down.get("pool1"), ["p-amy"])
        snap_slot_down = {
            "hosts": [{"id": "pool1", "label": "池物理机", "error": "timeout", "status": None}],
            "host_active_projects": ha_down,
            "regs": [],
            "projects": [],
        }
        pushed.clear()
        with mock.patch.object(SV, "notify", side_effect=lambda msgs, to=None, cat=None: pushed.append((tuple(to or ()), list(msgs), cat))):
            SV.push_host_users(ph_down, snap=snap_slot_down)
        self.assertEqual(len(pushed), 1)
        self.assertEqual(pushed[0][0], ("amy",))
        self.assertIn("掉线", pushed[0][1][0])
        ident_boss = self.U.Ident("boss1", "admin", frozenset(self.U.SCOPES), "session", "k")
        v_adm = self.U.view(ident_boss, {"generated": t_slot + 240, "lan": {"ok": True}, **snap_slot_down})
        self.assertNotIn("host_active_projects", v_adm)

    def _owner_alert(self):
        from labmon import deploy as DP, serve as SV, waits as WT
        from labmon.state import save_json

        self.PJ.put_config("demo", 'id = "demo"\n', {}, None, owner="boss1", by="test", ops=True)
        project = SV.Project("demo")
        sf = WT.state_file(project.out)
        save_json(sf, {"wait_t": 1000})
        key = "failed:job:q:demo:r1:t:100"
        alert = {"key": key, "msg": "任务失败", "to": "both", "wait_escalated": True}
        self.assertIs(SV.notify, S.notify)
        self.enterContext(mock.patch.dict(DP.RUNNING, started=1000))
        return project, sf, alert

    def test_session_first_until_grace_or_disconnect(self):
        from labmon import collect as C, waits as WT
        project, _, _ = self._owner_alert()
        alerts = [C.alert(k + ":h", "both", k) for k in ("gpu_idle", "throttle", "colab_budget")]
        alerts.append(C.host_cut_alert({"host": "h", "id": "q"}, "A", 1, "截止",
                                       {"borrow": {"late": True, "late_do": "换机", "late_say": "等待换机"}}, {}))
        with mock.patch.object(WT, "is_active", return_value=True) as active:
            self.assertEqual(project.push_owner(alerts, 2000), [])
            self.assertEqual(project.push_owner(alerts, 2000 + WT.WAIT_ALERT_GRACE_S - 1), [])
            self.assertTrue(all(a["to"] == "both" for a in alerts))
            self.assertEqual(len(project.push_owner(alerts, 2000 + WT.WAIT_ALERT_GRACE_S)), 4)
            self.assertEqual(project.push_owner(alerts, 2300), [])
            other = [C.alert("throttle:new", "both", "限速")]
            self.assertEqual(project.push_owner(other, 2301), [])
            active.return_value = False
            self.assertEqual(project.push_owner(other, 2302), ["限速"])
            self.assertEqual(project.push_owner(other, 2303), [])
        S._pending.join()
        self.assertEqual(len(self.reqs), 2)

    def _check_handled_alert(self, code, result="suppressed", *, lease=False):
        from labmon import records as RC, serve as SV
        from labmon.state import load_json

        project, sf, alert = self._owner_alert()
        if lease:
            alert = {"key": "task_lease:demo", "msg": "租期不足", "to": "both"}
        for t in (2000, 2120, 2240):
            project.push_owner([alert], t=t)
        rows = RC.records(cat="notify", to="boss1", ncat="project_alert")
        self.assertEqual([(r["result"], r["code"]) for r in rows], [(result, code)])
        self.assertIn(alert["key"], load_json(sf, {})["escalated_pushed"])
        self.assertEqual(SV.Project("demo").push_owner([alert], t=2360), [])
        self.assertFalse(self.reqs)
        self.assertEqual(SV.Project("demo").push_owner([alert], t=2000 + 2 * SV.PUSH_AGAIN_S), [])
        self.assertEqual(len(RC.records(cat="notify", to="boss1", ncat="project_alert")), 1)
        if result == "suppressed":
            S.set_user_push("boss1", {"push": "ntfy", "ntfy": {"topic": "test-topic"}, "mute": []})
            self._check_owner_send(project, alert, 2001 + 2 * SV.PUSH_AGAIN_S)
            self.assertFalse(load_json(sf, {}).get("escalated_blocked"))

    def test_regular_restart_and_expiry(self):
        from labmon import serve as SV
        project, sf, _ = self._owner_alert()
        sf.unlink()
        old = {"key": "disk_low:a", "msg": "甲磁盘不足"}
        new = {"key": "disk_low:b", "msg": "乙磁盘不足"}
        self.assertEqual(project.push_owner([old], 2000), [])
        self.assertEqual(SV.Project("demo").push_owner([old, new], 2010), [new["msg"]])
        self.assertEqual(SV.Project("demo").push_owner([new], 2100), [])
        end = 2100 + SV.PUSH_AGAIN_S
        self.assertEqual(SV.Project("demo").push_owner([], end - 1), [])
        self.assertEqual(SV.Project("demo").push_owner([new], end), [new["msg"]])
        S._pending.join()
        self.assertEqual(len(self.reqs), 2)

    def test_regular_no_push_restart(self):
        from labmon import records as RC, serve as SV
        project, _, _ = self._owner_alert()
        S.user_push_file("boss1").unlink()
        alert = {"key": "disk_low:a", "msg": "磁盘不足"}
        project.push_owner([], 2000)
        self.assertEqual(SV.Project("demo").push_owner([alert], 2010), [alert["msg"]])
        self.assertEqual(SV.Project("demo").push_owner([alert], 2020), [])
        self.assertEqual([r["code"] for r in RC.records(cat="notify", ncat="project_alert")], ["no_push"])
        S.set_user_push("boss1", {"push": "ntfy", "ntfy": {"topic": "test-topic"}})
        self.assertEqual(SV.Project("demo").push_owner([alert], 2030), [alert["msg"]])
        S._pending.join()
        self.assertEqual(len(self.reqs), 1)

    def test_manual_receipt_and_auto_failure(self):
        from labmon import fleetops as fo
        with mock.patch.object(fo.FB, "slots", return_value=[]), mock.patch.object(fo, "op", return_value={}), \
                mock.patch.object(fo, "platform_conf", side_effect=RuntimeError("合成错误")), \
                mock.patch.object(fo._Run, "fail"), mock.patch.object(S, "_popup", return_value=False):
            fo.run_renew({}, None, [], account="boss1")
            S._pending.join()
            self.assertEqual([name for name, _ in self._sent_topics_msgs()], ["boss1-topic"])
            self.reqs.clear()
            fo.run_renew({}, None, [], account="boss1", auto_mode="force")
            S._pending.join()
            self.assertCountEqual([name for name, _ in self._sent_topics_msgs()], ["boss1-topic", "boss2-topic"])

    def test_dnd_end_retries_pending_owner_alerts(self):
        from labmon import records as RC, serve as SV
        from labmon.state import load_json

        project, sf, alert = self._owner_alert()
        S.set_user_push("boss1", {"dnd_enabled": True})
        alerts = [alert, {"key": "disk_low:h", "msg": "磁盘不足", "to": "both"}]
        t = _cn_ts(2026, 3, 2, 7, 59)
        project.push_owner([], t - 60)
        self.assertEqual(project.push_owner(alerts, t), ["任务失败", "磁盘不足"])
        self.assertEqual(project.push_owner(alerts, t + 30), [])
        self.assertEqual(SV.Project("demo").push_owner(alerts, t + 50), [])
        S._pending.join()
        self.assertFalse(self.reqs)
        rows = RC.records(cat="notify", to="boss1", ncat="project_alert")
        self.assertEqual([r["code"] for r in rows], ["dnd", "dnd"])
        self.assertEqual(SV.Project("demo").push_owner(alerts, t + 120), ["任务失败", "磁盘不足"])
        S._pending.join()
        self.assertEqual(len(self.reqs), 1)
        self.assertFalse(load_json(sf, {}).get("escalated_blocked"))
        self.assertEqual(project.push_owner(alerts, t + 180), [])

    def test_dnd_keeps_single_receipt_past_six_hours(self):
        from labmon import records as RC, serve as SV

        project, _, alert = self._owner_alert()
        S.set_user_push("boss1", {"dnd_enabled": True})
        t = _cn_ts(2026, 3, 2, 0)
        self.assertEqual(project.push_owner([alert], t), ["任务失败"])
        self.assertEqual(project.push_owner([alert], t + SV.PUSH_AGAIN_S + 1), [])
        self.assertEqual([r["code"] for r in RC.records(cat="notify", ncat="project_alert")], ["dnd"])
        self._check_owner_send(project, alert, t + 8 * 3600)

    def test_blocked_reappearance_and_regular_config_change(self):
        from labmon import records as RC, serve as SV
        project, _, alert = self._owner_alert()
        S.set_user_push("boss1", {"mute": ["project_alert"]})
        regular = {"key": "disk_low:h", "msg": "磁盘不足", "to": "both"}
        project.push_owner([], t=1900)
        for t in (2000, 2100):
            self.assertEqual(project.push_owner([alert, regular], t=t), [alert["msg"], regular["msg"]])
            self.assertEqual(project.push_owner([alert, regular], t=t + 1), [])
            if t == 2000:
                project.push_owner([], t=t + 2)
        self.assertEqual(len(RC.records(cat="notify", nres="suppressed")), 4)
        S.set_user_push("boss1", {"mute": []})
        project = SV.Project("demo")
        self.assertEqual(project.push_owner([alert, regular], t=2102), [alert["msg"], regular["msg"]])
        S._pending.join()
        self.assertEqual(len(self.reqs), 1)
        self.assertEqual(project.push_owner([alert, regular], t=2103), [])

    def test_dependency_only_inhibited_on_phone_and_tuning_never_escalates(self):
        from labmon import collect as C, serve as SV
        project, _, _ = self._owner_alert()
        up = {"id": "q1", "host": "h"}
        down = {"id": "q2", "host": "h", "unfinished": 1, "dep": "failed", "waiting": "等待上游", "bad": {"b": "失败"}, "head": "b"}
        a = {"id": "a", "lane": "q1", "status": "failed"}
        b = {"id": "b", "lane": "q2", "status": "queued", "deps": [["demo", "a"]]}
        fail = C._failure_alert(a, up, "failed:a", "h", "demo")
        tuning = [C.alert(k, "agent", k) for k in ("ram_high:tag:x", "cpu_high:tag:x", "vram_high:q:x",
                                                 "par:p:q:1", "bigwrite:x:1", "disk:p", "disk_person:p", "est_low:q:x")]
        snap = {"lanes": [up, down], "jobs": [a, b], "alerts": [fail, *tuning]}
        C._lane_dep_alerts(project.cfg, snap, {"hcfg": {}})
        C._wait_gone(project.cfg, snap, project.out, 2000)
        alerts = snap["alerts"]
        self.assertEqual([x["to"] for x in alerts], ["both", *(["agent"] * len(tuning)), "both"])
        self.assertEqual(alerts[-1]["failed_after"], ["a"])
        with mock.patch.object(SV, "notify", return_value=threading.Thread()):
            self.assertEqual(project.push_owner(alerts, t=2000), [alerts[0]["page"]])
            self.assertEqual(project.push_owner(alerts, t=2001), [])
            self.assertEqual(project.push_owner([dict(alerts[0], to="agent"), *alerts[1:]], t=2002), [])
            self.assertEqual(project.push_owner(alerts[1:], t=2003), [alerts[-1]["page"]])
        self.assertEqual(len(alerts), len(tuning) + 2)
        for deps in ([["other", "a"]], [["demo", "a", "any"]]):
            b["deps"] = deps
            C._lane_dep_alerts(project.cfg, snap, {"hcfg": {}})
            self.assertFalse(alerts[-1].get("failed_after"))

    def test_owner_only_pushes_actionable_keys(self):
        from labmon import collect as C, serve as SV
        project, _, _ = self._owner_alert()
        project.push_owner([], 1900)
        keys = ["no_consumer:q", "nofit:q", "job_limit:q", "verify:p:q:j", "task_lease:q"]
        alerts = [C.alert(k, "both", k) for k in keys + ["unknown:x", "no_work:1", "par:p:q:1", "bigwrite:j:2"]]
        with mock.patch.object(SV, "notify", return_value=threading.Thread()):
            self.assertEqual(project.push_owner(alerts, 2000), keys)

    def test_owner_no_push_once(self):
        S.user_push_file("boss1").unlink()
        self._check_handled_alert("no_push")

    def test_owner_muted_once(self):
        S.set_user_push("boss1", {"mute": ["project_alert"]})
        self._check_handled_alert("muted", lease=True)

    def test_owner_bad_config_once(self):
        self.write("push = [", user="boss1")
        self._check_handled_alert("bad_config", "failed")

    def _check_owner_send(self, project, alert, t):
        from labmon import serve as SV
        threads = []

        def send(*args, **kwargs):
            thread = S.notify(*args, **kwargs)
            threads.append(thread)
            return thread

        with mock.patch.object(SV, "notify", side_effect=send):
            self.assertEqual(project.push_owner([alert], t=t), [alert["msg"]])
        threads[0].join(5)
        self.assertEqual(len(self.reqs), 1)

    def test_owner_retry_after_standby_or_disabled(self):
        from labmon import records as RC, serve as SV
        from labmon.state import load_json

        project, sf, alert = self._owner_alert()
        with mock.patch.object(LS, "primary", return_value=False):
            self.assertEqual(project.push_owner([alert], t=2000), [])
        with mock.patch.dict(os.environ, {"LABMON_NO_NOTIFY": "1"}):
            self.assertEqual(project.push_owner([alert], t=2001), [])
        self.assertFalse(load_json(sf, {}).get("escalated_pushed"))
        self.assertFalse(RC.records(cat="notify"))
        self.assertFalse(self.reqs)
        self._check_owner_send(project, alert, 2003)
        self.assertEqual(load_json(sf, {})["escalated_pushed"], {alert["key"]: 2003})
        self.assertEqual(SV.Project("demo").push_owner([alert], t=2004), [])
        self.assertEqual([r["result"] for r in RC.records(cat="notify")], ["sent"])

    def test_unattached_wait_escalation_and_push_owner(self):
        """#1146 方案 A：正常在跑无异常不推手机；未挂 wait 时失败推人、跑空只留页面，both 附注不双推。"""
        from labmon import collect as C
        from labmon import deploy as DP
        from labmon import serve as SV
        from labmon import waits as WT
        self.PJ.put_config("p-amy", 'title = "成员项目"\nid = "p-amy"\n', {}, None, owner="amy", by="test", ops=True)
        out = self.PJ.out_dir("p-amy")
        sent: list[list[str]] = []
        now = 200000.0
        sf = WT.state_file(out)
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps({"reported": [], "last": {}, "t": now - 3600, "wait_t": now - 3600}), encoding="utf-8")
        with mock.patch.object(SV, "notify", side_effect=lambda msgs, **kw: sent.append(list(msgs)) or threading.Thread()), \
                mock.patch.dict(DP.RUNNING, {"started": 1000.0}):
            p = SV.Project("p-amy")
            p.push_owner([], t=now - 60)                                         # 首轮基线
            # 1) 正常在跑零异常且 wait 断联 1 小时：仅置 wait_gone_since，不报红、不推手机，proj_info 透传灰标字段
            s_ok = {"lanes": [{"id": "q1", "unfinished": 1, "paused": None}], "jobs": [{"id": "j1", "status": "running"}], "no_work_since": None, "alerts": []}
            C._wait_gone({"id": "p-amy"}, s_ok, out, now)
            self.assertAlmostEqual(s_ok["wait_gone_since"], now - 3600)
            self.assertEqual(p.push_owner(s_ok["alerts"], t=now), [])
            (out / "snapshot.json").write_text(json.dumps(s_ok), encoding="utf-8")
            pi_ok = SV.Overview([p]).proj_info()[0]
            self.assertEqual((pi_ok["alerts"], pi_ok["alert_msgs"], pi_ok["wait_gone_since"]), (0, [], now - 3600))
            # 2) agent 失败 + both 告警在无活跃 wait 时：各只推 1 条（both 合并附注不双推），次轮按 PUSH_AGAIN_S 去重
            s_err = {**s_ok, "alerts": [C.alert("failed:j1", "agent", "失败 j1"), C.alert("disk_low:h", "both", "详述", "磁盘不足")]}
            C._wait_gone({"id": "p-amy"}, s_err, out, now + 60)
            pushed = p.push_owner(s_err["alerts"], t=now + 60)
            self.assertEqual(len(pushed), 2)
            self.assertTrue(all(C.NO_WAIT_NOTE in m for m in pushed))
            self.assertEqual(p.push_owner(s_err["alerts"], t=now + 120), [])
            # 3) 实验跑完（no_work）且无活跃 wait：只进 proj_info
            s_nw = {"lanes": [], "jobs": [], "no_work_since": now + 150, "alerts": [C.alert(f"no_work:{round(now + 150)}", "agent", "跑空了")]}
            C._wait_gone({"id": "p-amy"}, s_nw, out, now + 180)
            self.assertEqual(p.push_owner(s_nw["alerts"], t=now + 180), [])
            (out / "snapshot.json").write_text(json.dumps(s_nw), encoding="utf-8")
            pi_nw = SV.Overview([p]).proj_info()[0]
            self.assertEqual((pi_nw["alerts"], pi_nw["alert_msgs"], pi_nw["wait_gone_since"]), (1, [C.NO_WORK_UNATTACHED_PAGE], None))
        self.assertEqual(len(sent), 1)
        self.assertIn("Experiments finished", C.NO_WORK_UNATTACHED_PAGE.render("en"))

    def test_wait_deliver_failure_rid_expiry_restart_and_reattach(self):
        """P1-1：响应写出 socket 失败不提交 reported/rid，超 RID_KEEP_S 与服务重启后仍可升级或重挂领走，写出成功才提交。"""
        from labmon import collect as C
        from labmon import deploy as DP
        from labmon import waits as WT
        self.PJ.put_config("p-deliv", 'title = "投递测试"\nid = "p-deliv"\n', {}, None, owner="amy", by="test", ops=True)
        out = self.PJ.out_dir("p-deliv")
        now = 250000.0
        nw_key = f"no_work:{round(now - 30)}"
        (out / "snapshot.json").write_text(json.dumps({
            "generated": now, "hosts": [], "lanes": [], "no_work_since": now - 30,
            "alerts": [C.alert(nw_key, "agent", "实验跑空了")],
        }), encoding="utf-8")
        WT._RIDS.clear()
        # 1) 写出 socket 抛 BrokenPipeError：reported 与 _RIDS 均未提交
        with mock.patch.object(WT.util, "now", return_value=now):
            with self.assertRaises(BrokenPipeError):
                WT.wait("p-deliv", hold=0, rid="r1", on_deliver=lambda _r: (_ for _ in ()).throw(BrokenPipeError("broken")))
        st_after_fail = json.loads(WT.state_file(out).read_text(encoding="utf-8"))
        self.assertNotIn(nw_key, st_after_fail.get("reported", []))
        self.assertNotIn("r1", WT._RIDS)
        # 2) 超 RID_KEEP_S 与模拟服务重启后：未提交的 no_work 仍能被升级，重挂且写出成功才真正提交 reported
        t_late = now + WT.WAIT_ALERT_GRACE_S + 60
        with mock.patch.dict(DP.RUNNING, {"started": now - 1000}):
            sn = {"lanes": [], "jobs": [], "no_work_since": now - 30, "alerts": [C.alert(nw_key, "agent", "实验跑空了")]}
            C._wait_gone({"id": "p-deliv"}, sn, out, t_late)
            self.assertEqual(sn["alerts"][0]["to"], "both")
        delivered: list[dict] = []
        WT._RIDS.clear()
        with mock.patch.object(WT.util, "now", return_value=t_late):
            WT.wait("p-deliv", hold=0, rid="r2", on_deliver=lambda r: delivered.append(dict(r)))
        self.assertEqual(list(delivered[0]["new"]), [nw_key])
        self.assertIn(nw_key, json.loads(WT.state_file(out).read_text(encoding="utf-8"))["reported"])
        self.assertIn("r2", WT._RIDS)

    def test_escalated_push_restart_dedup_race_and_proj_info_priority(self):
        """P1-2 + P2-2 + P2-4：跨重启持久化防重推、首轮晚于宽限不吞推送、发前锁外复核防竞态、proj_info 优先保留 no_work。"""
        from labmon import collect as C
        from labmon import deploy as DP
        from labmon import serve as SV
        from labmon import waits as WT
        self.PJ.put_config("p-rst", 'title = "重启测试"\nid = "p-rst"\n', {}, None, owner="amy", by="test", ops=True)
        out = self.PJ.out_dir("p-rst")
        now = 300000.0
        sf = WT.state_file(out)
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps({"reported": [], "last": {}, "t": now - 3600, "wait_t": now - 3600}), encoding="utf-8")
        nw1 = f"no_work:{round(now - 20)}"
        nw2 = f"no_work:{round(now + 400)}"
        sent: list[list[str]] = []
        with mock.patch.object(SV, "notify", side_effect=lambda msgs, **kw: sent.append(list(msgs)) or threading.Thread()), \
                mock.patch.dict(DP.RUNNING, {"started": 1000.0}):
            p1 = SV.Project("p-rst")
            # 1) 重启首轮晚于宽限（pushed=None）：失败照推，跑空不记推送账
            s1 = {"lanes": [], "jobs": [], "no_work_since": now - 20,
                  "alerts": [C.alert("failed:j", "agent", "失败"), C.alert(nw1, "agent", "跑空 1")]}
            C._wait_gone({"id": "p-rst"}, s1, out, now)
            self.assertEqual(p1.push_owner(s1["alerts"], t=now), [s1["alerts"][0]["page"]])
            self.assertNotIn(nw1, json.loads(sf.read_text(encoding="utf-8"))["escalated_pushed"])
            # 2) 重启后 30s→190s：因 escalated_pushed 已持久化，同一失败不重推
            DP.RUNNING["started"] = now + 30
            p2 = SV.Project("p-rst")
            p2.push_owner([], t=now + 60)
            s1_r = {"lanes": [], "jobs": [], "no_work_since": now - 20, "alerts": [C.alert("failed:j", "agent", "失败"), C.alert(nw1, "agent", "跑空 1")]}
            C._wait_gone({"id": "p-rst"}, s1_r, out, now + 220)
            self.assertEqual(p2.push_owner(s1_r["alerts"], t=now + 220), [])
            # 3) P2-2 竞态复核：采集已升级但推送前会话刚变为活跃或刚领走，不发推送
            s2 = {"lanes": [], "jobs": [], "no_work_since": now + 400, "alerts": [C.alert("failed:k", "agent", "失败"), C.alert(nw2, "agent", "跑空 2")]}
            C._wait_gone({"id": "p-rst"}, s2, out, now + 420)
            with mock.patch.dict(WT._ACTIVE, {"p-rst": 1}):
                self.assertEqual(p2.push_owner(s2["alerts"], t=now + 420), [])
            # 4) P2-4：10 条失败叠加 no_work，proj_info.alert_msgs[:8] 优先保留 no_work 且总数不丢
            many = [C.alert(f"failed:j{i}", "agent", f"失败 {i}") for i in range(10)] + [C.alert(nw2, "agent", "跑空 2")]
            s_many = {"lanes": [], "jobs": [], "no_work_since": now + 400, "alerts": many}
            C._wait_gone({"id": "p-rst"}, s_many, out, now + 430)
            (out / "snapshot.json").write_text(json.dumps(s_many), encoding="utf-8")
            pi = SV.Overview([p2]).proj_info()[0]
            self.assertEqual((pi["alerts"], len(pi["alert_msgs"]), pi["alert_msgs"][0]), (11, 8, C.NO_WORK_UNATTACHED_PAGE))
        self.assertEqual(len(sent), 1)

    def test_admin_project_alert_real_switch_and_frontend_cats_sync(self):
        from labmon import serve as SV
        self.PJ.put_config("p-boss1", 'title = "管理员项目"\nid = "p-boss1"\n', {}, None, owner="boss1", by="test", ops=True)
        self.PJ.put_config("p-unowned", 'title = "无主项目"\nid = "p-unowned"\n', {}, None, owner=None, by="test", ops=True)
        self.PJ.put_config("p-amy", 'title = "成员项目"\nid = "p-amy"\n', {}, None, owner="amy", by="test", ops=True)

        orig_notify = S.notify
        threads = []

        def run_push(proj, alerts, t):
            with mock.patch.object(SV, "notify", side_effect=lambda *a, **kw: (th := orig_notify(*a, **kw), threads.append(th))[0]):
                res = proj.push_owner(alerts, t=t)
            for th in threads:
                if th:
                    th.join(5)
            threads.clear()
            return res

        # 1. 管理员本人项目：开启 project_alert 时收到推送，不群发 boss2；标题拆出项目名，正文不复读项目名
        p1 = SV.Project("p-boss1")
        p1.push_owner([], t=1000)                                            # 首轮基线
        self.assertEqual(run_push(p1, [{"key": "disk_low:h1", "msg": "磁盘不足"}], 1060), ["磁盘不足"])
        self.assertEqual(self._sent_topics_msgs(), [("boss1-topic", "磁盘不足")])
        self.assertEqual(json.loads(self.reqs[0][0].data)["title"], "管理员项目")

        # 2. 管理员静音 project_alert 后静默不发
        self.reqs.clear()
        S.set_user_push("boss1", {"mute": ["project_alert"]})
        self.assertEqual(run_push(p1, [{"key": "disk_low:h2", "msg": "磁盘空间不足"}], 1120), ["磁盘空间不足"])
        self.assertEqual(self.reqs, [])

        # 3. 无主项目：推给所有未静音的管理员（boss1 静音不收，boss2 正常收）；恢复 boss1 且配置同端点时去重只发 1 条
        p_u = SV.Project("p-unowned")
        p_u.push_owner([], t=1000)
        self.assertEqual(run_push(p_u, [{"key": "host_down:e1:i1", "to": "both", "msg": "临时机掉线"}], 1060), ["临时机掉线"])
        self.assertEqual(self._sent_topics_msgs(), [("boss2-topic", "临时机掉线")])
        self.assertEqual(json.loads(self.reqs[0][0].data)["title"], "无主项目")
        self.reqs.clear()
        S.set_user_push("boss1", {"push": "ntfy", "ntfy": {"topic": "shared-adm-topic"}, "mute": []})
        S.set_user_push("boss2", {"push": "ntfy", "ntfy": {"topic": "shared-adm-topic"}, "mute": []})
        self.assertEqual(run_push(p_u, [{"key": "disk_low:h2", "msg": "空间告急"}], 1120), ["空间告急"])
        self.assertEqual(self._sent_topics_msgs(), [("shared-adm-topic", "空间告急")])
        self.assertEqual(json.loads(self.reqs[0][0].data)["title"], "无主项目")

        # 4. 设置页复用公共脚本的推送类别。
        acc_js = (ROOT / "labmon" / "overview_js" / "account.js").read_text(encoding="utf-8")
        self.assertNotIn("const PUSH_CATS_DEF =", acc_js)
        com_js = (ROOT / "labmon" / "common.js").read_text(encoding="utf-8")
        self.assertIn("LABMON_WEB_META.push_cats", com_js)
        self.assertEqual(
            [(c["id"], c["label"], c["desc"], c["admin"]) for c in P.all_cats_meta() if c["configurable"]],
            list(P.EVENT_CATS),
        )


class _AuditFixture(NotifyBase):
    """#812：全仓推送类别强制校验与 AST 守卫、全量轻量审计入库（保留 30 天）、角色隐私隔离与 /records.json 筛选。"""

    REAL_USERS = True

    def setUp(self):
        super().setUp()
        import fixtures
        from labmon import fleetboot as FB, projects as PJ, records as RC, serve as SV, users as U
        self.U, self.RC, self.PJ, self.SV = U, RC, PJ, SV
        self.enterContext(mock.patch.object(U, "ITER", 1000))
        self.hfile = self.d / "hosts.toml"
        for name, role, person in (("boss", "admin", "BOSS"), ("amy", "user", "AMY"), ("bob", "user", "BOB")):
            FB.set_person(person, create=True, roster_only=True)
            fixtures.add_account(name, role, "test", person=person)
        self.hfile.write_text('[[hosts]]\nid = "g1"\nlabel = "G1"\nworker_home = "/tmp/labmon"\nusers = ["amy", "bob"]\n', encoding="utf-8")
        PJ.put_config("proj-amy", 'title = "Amy项目"\nid = "proj-amy"\n', {}, None, owner="amy", by="test", ops=True)
        PJ.put_config("proj-bob", 'title = "Bob项目"\nid = "proj-bob"\n', {}, None, owner="bob", by="test", ops=True)
        PJ.put_config("proj-boss", 'title = "Boss项目"\nid = "proj-boss"\n', {}, None, owner="boss", by="test", ops=True)

    def _ident(self, name: str):
        acc = self.U.account(name)
        role = acc["role"]
        return self.U.Ident(acc["name"], role, self.U.ROLE_SCOPES[role], "session", "k-" + name)


class NotifyAuditAndTagGuardTest(_AuditFixture, MediumTest):
    def test_mandatory_category_validation_and_no_escape(self):
        # 缺 cat 直接 TypeError；空串、None、野字符串、非业务类 test 即使在 LABMON_NO_NOTIFY=1 或空消息列表下也立即 ValueError
        with self.assertRaises(TypeError):
            S.notify(["未分类消息"])  # type: ignore[call-arg]
        for bad in (None, "", "unknown_cat", "host", "test", 123):
            with self.subTest(bad=bad):
                with mock.patch.dict(os.environ, {"LABMON_NO_NOTIFY": "1"}):
                    with self.assertRaises(ValueError):
                        S.notify([], cat=bad)  # type: ignore[arg-type]
                    with self.assertRaises(ValueError):
                        S.notify(["msg"], cat=bad)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    S._deliver([], bad, None)  # type: ignore[arg-type]
        conf = P.parse({"push": "ntfy", "ntfy": {"topic": "t"}, "mute": ["host_lease"]})
        self.assertFalse(P.enabled(conf, "host_lease"))
        self.assertTrue(P.enabled(conf, "test"))
        for bad in (None, "", "wild_cat"):
            with self.assertRaises(ValueError):
                P.enabled(conf, bad)  # type: ignore[arg-type]

    def test_reboot_risk_alone_bypasses_dnd(self):
        from labmon import hostcheck as hc
        S.set_user_push("boss", {"push": "ntfy", "ntfy": {"topic": "demo"}, "dnd_enabled": True})
        now = _cn_ts(2026, 3, 2, 2)
        st = {"win_sample_at": now, "win": {"pause_until": now - 1, "reboot_wu": True, "reboot_cbs": False}}
        warn = hc.judge(st, now)
        with mock.patch.object(hc, "daytime", return_value=False):
            self.assertEqual(hc.due(st, warn, now), [warn["reboot_risk"]])
        with mock.patch.object(hc, "daytime", return_value=True), mock.patch.object(P, "_timestamp", return_value=now):
            hc._push_checks(hc.due({}, warn, now))
            S._pending.join()
        self.assertEqual(len(self.reqs), 1)
        rows = self.RC.records(cat="notify")
        self.assertCountEqual([(r["severity"], r["code"]) for r in rows], [("urgent", "ok"), ("warn", "dnd")])

    def test_push_handler_keeps_partial_preferences(self):
        handler = mock.Mock()
        who = self._ident("amy")
        for form in ({"push": "ntfy", "ntfy": {"topic": "test-private-topic"}},
                     {"escalate_push": True},
                     {"dnd_enabled": True, "include_info": True, "dnd_end": "09:00"},
                     {"push": "ntfy", "keep_credentials": True, "mute": []}):
            self.SV.Handler._api_push(handler, "", form, who)
            status, response = handler._json.call_args.args
            self.assertEqual(status, 200)
            self.assertNotIn("test-private-topic", json.dumps(response))
        view = response["push"]
        self.assertTrue(view["include_info"] and view["dnd_enabled"] and view["escalate_push"])
        self.assertIsInstance(view["dnd_active"], bool)
        self.assertEqual((view["dnd_start"], view["dnd_end"]), ("23:00", "09:00"))

    def test_preferences_legacy_partial_and_boundaries(self):
        form = {"push": "ntfy", "ntfy": {"topic": "demo"}}
        S.set_user_push("amy", form)
        self.assertFalse(S.push_view("amy")["include_info"])
        S.set_user_push("amy", {"dnd_enabled": True, "include_info": True, "dnd_start": "22:30"})
        S.set_user_push("amy", {"mute": []})
        S.set_user_push("amy", form)
        for hour, minute, expected in ((22, 29, False), (22, 30, True), (0, 0, True), (7, 59, True), (8, 0, False)):
            view = S.push_view("amy", now=_cn_ts(2026, 1, 1, hour, minute))
            self.assertEqual(view["dnd_active"], expected)
            self.assertTrue(view["include_info"])
        S.set_user_push("amy", {"dnd_start": "06:00"})
        for hour, expected in ((5, False), (6, True), (8, False), (23, False)):
            self.assertEqual(S.push_view("amy", now=_cn_ts(2026, 1, 1, hour))["dnd_active"], expected)
        for bad in ({"escalate_push": 1}, {"dnd_enabled": 1}, {"include_info": "true"}, {"dnd_start": "08:00"}, {"dnd_end": "25:10"}):
            with self.assertRaises(ConfigError):
                S.set_user_push("amy", bad)
        self.assertEqual(S.user_push("amy")["dnd_start"], "06:00")

    def test_recovery_filtered_even_in_mixed_batch(self):
        from labmon import health, overview
        name = "amy"
        S.set_user_push(name, {"push": "ntfy", "ntfy": {"topic": "demo"}})
        up = health.up_notice("demo", 300)
        summary = overview._alert_notice(Path("."), None, "slow", "recover", (name,), [("demo", 1, "正常")])
        self.assertEqual((up.severity, summary.severity), ("info", "info"))
        self.assertIsNone(S.notify([up, summary], to=[name], cat="host_lease"))
        self.assertFalse(self.reqs)
        down = health.down_notice("other", 100, "连接失败")
        for include, count in [(False, 1), (True, 3)]:
            S.set_user_push(name, {"include_info": include})
            S.notify([up, summary, down], to=[name], cat="host_lease").join(5)
            row = self.RC.records(cat="notify")[0]
            self.assertEqual((row["severity"], row.get("count", 1)), ("urgent", count))
            self.assertEqual("恢复连接" in json.loads(self.reqs[-1][0].data)["message"], include)

    def test_severity_batch_and_receipt(self):
        from labmon import health, i18n
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "demo"}})
        def send(*msgs, severity="warn"):
            S.notify(list(msgs), to=["amy"], cat="host_lease", severity=severity)
            S._pending.join()
            return self.RC.records(cat="notify")[0]
        with self.assertRaises(ValueError):
            send("标题", severity="bad")
        self.assertEqual(send("例行", severity="info")["reason_code"], "info_muted")
        S.set_user_push("amy", {"include_info": True, "dnd_enabled": True})
        with mock.patch.object(P, "_timestamp", return_value=_cn_ts(2026, 3, 2, 2)):
            self.assertEqual(send("例行", severity="info")["reason_code"], "dnd")
            self.assertEqual(send("检查")["reason_code"], "dnd")
            self.assertFalse(self.reqs)
            row = send(i18n.notice("hm_done", severity="info"), health.down_notice("h", 100, "连接失败"), "检查")
            self.assertEqual((row["severity"], row["count"], row["result"]), ("urgent", 3, "sent"))
            S.user_push_test("amy")
        self.assertEqual(len(self.reqs), 2)
        S.set_user_push("amy", {"dnd_enabled": False})
        self.assertEqual(send("例行", severity="info")["result"], "sent")
        self.RC.log_notify("amy", "host_lease", result="suppressed", channel="ntfy", code="muted",
                           reason="隐藏原因", title="隐藏标题", text="隐藏内容", error="隐藏错误")
        project = self.U.event_view(self._ident("amy"))
        muted = project(self.RC.records(cat="notify")[0])
        self.assertEqual((muted["reason_code"], muted["reason_cat"]), ("cat_disabled", "host_lease"))
        self.assertNotIn("隐藏", str(muted))
        safe = project(row)
        self.assertEqual(set(safe), {"kind", "to", "t", "msg", "category", "result", "channel", "severity", "count"})
        self.assertEqual((safe["category"], safe["result"], safe["count"]), ("host_lease", "sent", 3))
        self.assertNotIn("连接失败", str(safe))

    def test_maintenance_audience_and_mute(self):
        from labmon import hostmaint as hm, i18n
        for name in ("amy", "boss"):
            S.set_user_push(name, {"push": "ntfy", "ntfy": {"topic": name + "-topic"}})
        self.assertIn("host_lease", {c["id"] for c in S.push_view("amy")["cats"]})
        S.set_user_push("amy", {"mute": ["host_lease"]})
        with mock.patch.object(hm, "_save"), mock.patch.object(hm.lease, "need"), \
                mock.patch.object(hm.health, "active_host_projects", return_value={"proj-amy"}), \
                mock.patch.object(self.U, "host_project_users", return_value=({"proj-amy"}, ["amy", "BOSS"])):
            hm._announce({"id": "h"}, {}, {"state": "failed"}, i18n.notice("hm_partial"), 10, {}, {}, None)
            S._pending.join()
        self.assertEqual(len(self.reqs), 1)
        self.assertEqual(json.loads(self.reqs[0][0].data)["topic"], "boss-topic")
        rows = self.RC.records(cat="notify")
        self.assertCountEqual([(r["to"], r["category"], r["code"]) for r in rows],
                              [("amy", "host_lease", "muted"), ("boss", "service", "ok")])
        for cat, _, _, admin in P.EVENT_CATS:
            if admin:
                self.assertIsNone(S.notify(["运维"], to=["amy"], cat=cat))
        self.assertEqual(len(self.reqs), 1)
        self.assertEqual(len(self.RC.records(cat="notify")), 2)

    @staticmethod
    def _may_notify(src):
        # 只筛必要标识符，标点和别名留给 AST 判断。星号导入可以不出现 one。
        src = unicodedata.normalize("NFKC", src)
        return bool(re.search(r"\b(?:notify|one)\b|\bpush\s*(?:\\|import\b)", src))

    @staticmethod
    def _indexed_values(node):
        """字面量下标能确定时只检查命中的值，否则检查所有可能值。"""
        obj, key = node.value, node.slice
        if isinstance(obj, (ast.List, ast.Tuple)):
            if isinstance(key, ast.Constant) and isinstance(key.value, int):
                return obj.elts[key.value:key.value + 1]
            return obj.elts
        if isinstance(obj, ast.Dict):
            return [v for k, v in zip(obj.keys, obj.values)
                    if not isinstance(key, ast.Constant) or not isinstance(k, ast.Constant) or k.value == key.value]
        return ()

    @classmethod
    def _notification_sites(cls, tree):
        modules = {"push": {"P", "push"}, "service": {"S", "SV", "service"}}
        names = {"notify"}
        direct, attrs, calls, assignments = [], [], [], []
        # 先收集再解析，局部导入可能在遍历顺序上晚于使用点。
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                owner = (node.module or "").split(".")[-1]
                if owner == "push" and any(a.name in ("one", "*") for a in node.names):
                    direct.append(node)
                for a in node.names:
                    if a.name in modules:
                        modules[a.name].add(a.asname or a.name)
                    if owner == "service" and a.name == "notify":
                        names.add(a.asname or a.name)
            elif isinstance(node, ast.Import):
                for a in node.names:
                    if a.asname and a.name in ("labmon.push", "labmon.service"):
                        modules[a.name.split(".")[-1]].add(a.asname)
            elif isinstance(node, ast.Attribute) and node.attr == "one":
                attrs.append(node)
            elif isinstance(node, ast.Call):
                calls.append(node)
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                assignments.extend((t.id, node.value) for t in targets if isinstance(t, ast.Name))

        def module(obj, key):
            return ((isinstance(obj, ast.Name) and obj.id in modules[key])
                    or (isinstance(obj, ast.Attribute) and obj.attr == key))

        def is_notify(fn):
            if isinstance(fn, ast.IfExp):
                return is_notify(fn.body) or is_notify(fn.orelse)
            if isinstance(fn, ast.NamedExpr):
                return is_notify(fn.value)
            if isinstance(fn, ast.Subscript):
                return any(is_notify(value) for value in cls._indexed_values(fn))
            return ((isinstance(fn, ast.Name) and fn.id in names)
                    or (isinstance(fn, ast.Attribute) and fn.attr == "notify" and module(fn.value, "service")))

        # 追踪 send = S.notify、relay = send 等间接调用，排除 Condition.notify。
        while True:
            before = len(names)
            names.update(name for name, value in assignments if is_notify(value))
            if len(names) == before:
                break
        direct.extend(node for node in attrs if module(node.value, "push"))
        return direct, [node for node in calls if is_notify(node.func)]

    def test_direct_push_aliases(self):
        for code in ("from labmon.push import one as send", "from .push import one",
                     "from labmon.push import (one)", "from labmon.ｐｕｓｈ import *",
                     "from . import push as x; x.one(conf, msg)", "import labmon.push as other; send = other.one",
                     "labmon.push.one(conf, msg)", "from .push import *", "from .push import \\\n *",
                     "from . import push as x\nsend = (x\n .one)"):
            self.assertTrue(self._may_notify(code), code)
            self.assertTrue(self._notification_sites(ast.parse(code))[0], code)
        self.assertFalse(self._notification_sites(ast.parse("query.one()"))[0])

    def test_notify_aliases_and_multiline_calls(self):
        for code in ("(notify\n)(msg)", "S.ｎｏｔｉｆｙ(msg)", "from .service import (\n notify as send,\n)\nsend(msg)",
                     "from labmon import service as s; s.notify(msg)", "import labmon.service as s; s.notify(msg)",
                     "[S.notify][0](msg)", '{"f": S.notify}["f"](msg)', "fn = S.notify if cond else other; fn(msg)",
                     "(send := S.notify)(msg)", "labmon.service.notify(msg)",
                     "import labmon.service as svc\nsend = svc.notify\nrelay = send\nrelay(msg)"):
            self.assertTrue(self._may_notify(code), code)
            self.assertEqual(len(self._notification_sites(ast.parse(code))[1]), 1, code)
        self.assertTrue(self._may_notify("{S.notify: 1}"))
        for code in ("cond.notify()", "[other, S.notify][0](msg)", '{"a": S.notify, "b": other}["b"](msg)'):
            self.assertFalse(self._notification_sites(ast.parse(code))[1], code)

    def test_repo_wide_ast_guard_all_notify_calls_bound_to_valid_cat(self):
        """静态 AST 守卫：全仓 labmon/ 所有 notify(...) 调用必须显式传合法 cat=，且业务模块不得绕过 service.py 直调 push.one。"""
        pkg = ROOT / "labmon"
        allowed_dynamic_notify = {"serve.py", "fleet.py"}
        public = {meta["id"] for meta in P.event_cats(admin=False)}
        for py, path in _repo_scan.iter_files(ROOT, "labmon"):
            rel = py.relative_to(pkg).as_posix()
            if rel != "service.py" and not self._may_notify(_repo_scan.read_text(ROOT, path)):
                continue
            direct, calls = self._notification_sites(_repo_scan.parse_ast(ROOT, path))
            self.assertEqual(len(direct), int(rel == "service.py"), f"{rel} 推送出口异常")
            for node in calls:
                cat_kw = next((kw for kw in node.keywords if kw.arg == "cat"), None)
                self.assertIsNotNone(cat_kw, f"{rel}:{node.lineno} 调用 notify() 未显式传 cat=")
                if isinstance(cat_kw.value, ast.Constant):
                    to = next((kw.value for kw in node.keywords if kw.arg == "to"), None)
                    if to is not None and cat_kw.value.value not in public:
                        self.assertEqual((rel, ast.unparse(to)), ("hostmaint.py", "operators or None"),
                                         f"{rel}:{node.lineno} 管理员类别须核实收件人")
                    self.assertIn(cat_kw.value.value, P.EVENT_CAT_IDS,
                                  f"{rel}:{node.lineno} notify(cat={cat_kw.value.value!r}) 不在 push.EVENT_CAT_IDS")
                else:
                    self.assertIn(rel, allowed_dynamic_notify,
                                  f"{rel}:{node.lineno} 使用非常量 cat= 且不在受审计动态分发白名单中")

    def test_dynamic_category_keys(self):
        pkg = ROOT / "labmon"
        public = {meta["id"] for meta in P.event_cats(admin=False)}
        for filename in ("overview.py", "fleet.py", "serve.py"):
            tree = ast.parse((pkg / filename).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.For) and isinstance(node.target, ast.Name) and node.target.id == "cat" and isinstance(node.iter, ast.Tuple):
                    self.assertLessEqual(set(ast.literal_eval(node.iter)), P.EVENT_CAT_IDS)
                if not isinstance(node, ast.Call) or not node.args:
                    continue
                fn = node.func
                if isinstance(fn, ast.Attribute) and fn.attr == "setdefault" and isinstance(fn.value, ast.Name):
                    if fn.value.id not in ("notice_groups", "user_groups", "groups", "user_notice_groups"):
                        continue
                    key = node.args[0]
                    allowed = public if fn.value.id.startswith("user") else P.EVENT_CAT_IDS
                elif isinstance(fn, ast.Name) and fn.id == "_notify_group":
                    key = node.args[1]
                    allowed = public if any(k.arg == "to" for k in node.keywords) else P.EVENT_CAT_IDS
                else:
                    continue
                if isinstance(key, ast.Constant):
                    self.assertIn(key.value, allowed, f"{filename}:{node.lineno} 推送类别错误")

    def test_30_day_retention_prunes_only_notify_kinds(self):
        now = 1800000000.0
        old_t = now - 31 * 86400
        self.RC.log_events([{"kind": "lease", "host": "g1", "msg": "31 天前租期"}], t=old_t)
        self.RC.log_notify("amy", "host_lease", result="sent", channel="bark", code="ok", text="31 天前系统推送", now=old_t)
        self.RC.log_events([{"kind": "session_notify", "to": "amy", "msg": "历史推送"}], t=old_t)
        # 写入新推送审计时自动清理超过 30 天的 notify / session_notify，但保留 31 天前的普通 lease 事件
        self.RC.log_notify("amy", "host_lease", result="sent", channel="bark", code="ok", text="今日推送", now=now)
        n_rows = self.RC.records(cat="notify")
        self.assertEqual([r["detail"] for r in n_rows], ["今日推送"])
        lease_rows = self.RC.records(cat="lease")
        self.assertEqual([r["msg"] for r in lease_rows], ["31 天前租期"])

    def test_role_visibility_privacy_isolation_and_http_filters(self):
        from collections import Counter
        now = time.time()
        self.RC.log_events([{"kind": "host_down", "host": "g1", "msg": "g1 掉线"}], t=now - 50)
        self.RC.log_notify("boss", "fleet_ops", result="sent", channel="bark", code="ok", title="续租完成", text="boss 运维消息", now=now - 40)
        self.RC.log_notify("amy", "host_lease", result="suppressed", channel="ntfy", code="muted", reason="已关闭", title="g1 掉线", text="amy 静音消息", now=now - 30)
        # 直接放入旧审计，覆盖缺少 category 和 result 的记录。
        self.RC.log_events([{"kind": "session_notify", "to": "amy", "project": "proj-amy",
                             "sent": True, "msg": "历史推送"}], t=now - 20)
        self.RC.log_events([{"kind": "session_notify", "to": "bob", "project": "proj-bob",
                             "sent": False, "error": "HTTP 502", "msg": "bob 机密内容"}], t=now - 10)

        # 1. 普通用户 amy：严格只能看到 to == amy 的 2 条，看不到 boss 与 bob；_cat_counts 增量计数与逐行完全一致
        amy_see = self.U.visible(self._ident("amy"))
        amy_cats_fast, amy_cats_slow = Counter(), Counter()
        amy_rows = self.RC.records(cat="notify", see=amy_see, out_cats=amy_cats_fast)
        self.RC.records(cat="notify", see=lambda e: amy_see(e), out_cats=amy_cats_slow)
        self.assertEqual(amy_cats_fast, amy_cats_slow)
        self.assertEqual(amy_cats_fast["notify"], 2)
        self.assertEqual({r["to"] for r in amy_rows}, {"amy"})
        self.assertNotIn("bob 机密内容", json.dumps(amy_rows, ensure_ascii=False))
        # 普通用户显式传 ?to=bob 或 ?to=boss 必须返回空集
        self.assertEqual(self.RC.records(cat="notify", to="bob", see=amy_see), [])
        self.assertEqual(self.RC.records(cat="notify", to="boss", see=amy_see), [])
        # 普通用户按类别与状态子筛选正常
        self.assertEqual(len(self.RC.records(cat="notify", ncat="session_action", see=amy_see)), 1)
        self.assertEqual(len(self.RC.records(cat="notify", nres="suppressed", see=amy_see)), 1)

        # 2. 管理员 boss：可见全部成员的 4 条推送（含普通用户 bob 的 session_notify），支持 to/ncat/nres 筛选且 out_cats 保留其它分类
        boss = self._ident("boss")
        daily = self.RC.records(cat="notify", see=self.U.visible(boss))
        self.assertEqual([r["to"] for r in daily], ["amy", "boss"])
        boss_see = self.U.visible(self.U.read_viewer(boss, "all"))
        boss_cats = Counter()
        boss_all = self.RC.records(cat="notify", see=boss_see, out_cats=boss_cats)
        self.assertEqual(len(boss_all), 4)
        self.assertEqual({r["to"] for r in boss_all}, {"boss", "amy", "bob"})
        self.assertEqual(boss_cats["notify"], 4)
        self.assertEqual(boss_cats["link"], 1)
        boss_bob_cats = Counter()
        boss_bob = self.RC.records(cat="notify", to="bob", nres="failed", see=boss_see, out_cats=boss_bob_cats)
        self.assertEqual(len(boss_bob), 1)
        self.assertEqual(boss_bob[0]["to"], "bob")
        self.assertEqual(boss_bob_cats["link"], 1)  # 推送子筛选不影响顶栏其它分类计数

        self._assert_record_filters_and_accounts(now)

    def test_removed_notify_route(self):
        import fixtures
        token = fixtures.make_token()
        status, _, _ = fixtures.memory_request("/api/notify/send", token, body={"project": "proj-amy", "message": "测试"})
        self.assertEqual(status, 404)
        with self.assertRaises(ValueError):
            self.RC.log_notify("amy", "session_action", result="sent")
        self.assertEqual(self.RC.records(cat="notify"), [])

    def _assert_record_filters_and_accounts(self, now):
        import fixtures

        # 通过真实路由核对缓存键隔离与账号可见范围。
        tok_boss, _ = self.U.token_add("boss", "r-boss", ["read"])
        tok_amy, _ = self.U.token_add("amy", "r-amy", ["read"])

        def get_json(path: str, tok: str) -> dict:
            status, _, raw = fixtures.memory_request(path, tok)
            self.assertEqual(status, 200, (path, raw))
            return json.loads(raw)

        daily = "/records.json?cat=notify&cats=1"
        self.assertEqual(len(get_json(daily, tok_boss)["rows"]), 2)
        j_boss_all = get_json(daily + "&scope=all", tok_boss)
        self.assertEqual(len(get_json(daily, tok_boss)["rows"]), 2)
        j_boss_amy = get_json("/records.json?cat=notify&to=amy&cats=1&scope=all", tok_boss)
        j_boss_fail = get_json("/records.json?cat=notify&nres=failed&project=proj-bob", tok_boss)
        j_amy_all = get_json("/records.json?cat=notify&cats=1", tok_amy)
        j_amy_bob = get_json("/records.json?cat=notify&to=bob&scope=all", tok_amy)
        self.assertEqual(len(j_boss_all["rows"]), 4)
        self.assertEqual(len(j_boss_amy["rows"]), 2)
        self.assertEqual([r["to"] for r in j_boss_fail["rows"]], ["bob"])
        self.assertEqual(len(j_amy_all["rows"]), 2)
        legacy = [r for r in j_amy_all["rows"] if r["kind"] == "session_notify"]
        self.assertEqual(legacy, [{"kind": "session_notify", "to": "amy", "t": round(now - 20), "msg": "个人推送回执"}])
        self.assertNotIn("bob 机密内容", json.dumps(j_amy_all, ensure_ascii=False))
        self.assertEqual({r["to"] for r in j_amy_all["rows"]}, {"amy"})
        self.assertEqual(j_amy_bob["rows"], [])
        # users.view：管理员快照含 accounts（仅 name/person），普通用户不含 accounts
        base_snap = {"generated": now, "hosts": [], "projects": [], "colors": {}, "lan": {"ok": True},
                     "event_cats": self.RC.EVENT_CATS, "event_kinds": self.RC.EVENT_KINDS}
        v_boss = self.U.view(self._ident("boss"), base_snap)
        v_amy = self.U.view(self._ident("amy"), base_snap)
        self.assertEqual([a["name"] for a in v_boss["accounts"]], ["amy", "bob", "boss"])
        self.assertNotIn("accounts", v_amy)
        self.assertIn(("notify", "推送"), v_amy["event_cats"])

    def test_shared_endpoint_dedup_audits_all_recipients_and_distinct_nid(self):
        """回归（#812 Codex P2）：多账号共用推送端点时网络只发 1 次但每个账号均留审计；同秒同标题不同正文生成独立 nid。"""
        import urllib.error
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "shared-team-topic"}})
        S.set_user_push("bob", {"push": "ntfy", "ntfy": {"topic": "shared-team-topic"}})
        # 1. 成功发送：网络只发 1 次，amy 与 bob 均留 sent 审计
        S.notify(["项目告警：任务 A 失败", "项目告警：任务 B 磁盘不足"], to=["amy", "bob"], cat="project_alert").join(5)
        self.assertEqual(len(self.reqs), 1)
        payload = json.loads(self.reqs[0][0].data)
        self.assertEqual(payload["title"], "2 条提醒 · 项目告警")
        self.assertEqual(payload["message"], "• 项目告警：任务 A 失败\n• 项目告警：任务 B 磁盘不足")
        rows = self.RC.records(cat="notify", nres="sent")
        self.assertCountEqual([r["to"] for r in rows], ["amy", "bob"])
        self.assertEqual({r["detail"] for r in rows}, {payload["message"]})
        self.assertEqual(len({r["nid"] for r in rows}), 2)
        now = time.time()
        for text in ("A", "B"):
            self.RC.log_notify("amy", "project_alert", result="sent", title="项目告警", text=text, now=now)
        self.assertEqual(len({r["nid"] for r in self.RC.records(cat="notify", to="amy")}), 3)
        # 2. 失败发送：网络只发 1 次，amy 与 bob 均留 failed 审计
        self.reqs.clear()
        def fail_http(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 503, "err", {}, None)
        self.resp = fail_http
        S.notify(["节点异常：连接断开"], to=["amy", "bob"], cat="host_lease").join(5)
        self.assertEqual(len(self.reqs), 1)
        self.assertEqual(len(self.RC.records(cat="notify", to="amy", nres="failed")), 1)
        self.assertEqual(len(self.RC.records(cat="notify", to="bob", nres="failed")), 1)
        # 3. amy 静音 host_lease、bob 未静音：amy 记 suppressed/muted，bob 照发并记 sent
        self.reqs.clear()
        self.resp = lambda req, timeout: _Resp()
        S.set_user_push("amy", {"mute": ["host_lease"]})
        S.notify(["节点恢复：已重新上线"], to=["amy", "bob"], cat="host_lease").join(5)
        self.assertEqual(len(self.reqs), 1)
        self.assertEqual(len(self.RC.records(cat="notify", to="amy", nres="suppressed")), 1)
        self.assertEqual(len(self.RC.records(cat="notify", to="bob", nres="sent")), 2)

    def test_explicit_to_no_push_writes_suppressed_audit_and_broadcast_skips(self):
        # 1. 显式指定收件人 amy（完全未配置推送通道）与 bob（配置文件存在但未选 push）-> 每条消息写入 suppressed/no_push
        self.write('[bark]\nkey = "UNUSED-KEY"\n', user="bob")
        self.assertIsNone(S.notify(["主机掉线：g1 连不上", "租期提醒：明天到期"], to=["amy", "bob"], cat="host_lease"))
        self.assertEqual(self.reqs, [])
        for who in ("amy", "bob"):
            rows = self.RC.records(cat="notify", to=who, nres="suppressed")
            self.assertEqual(len(rows), 2)
            self.assertEqual({r["code"] for r in rows}, {P.NO_PUSH_CODE})
            self.assertEqual({r["reason"] for r in rows}, {P.NO_PUSH_REASON})
            self.assertTrue(all(r["kind"] == "notify" and r.get("channel") is None and r["suppressed"] and not r["sent"] for r in rows))
            self.assertTrue(all("已拦截" in r["msg"] for r in rows))
            self.assertEqual({r["title"] for r in rows}, {"主机掉线", "租期提醒"})
            self.assertEqual({r["detail"] for r in rows}, {"g1 连不上", "明天到期"})
        # 关键字搜索与按权限隔离均能命中 no_push 审计，且不泄漏未选中的密钥
        amy_see = self.U.visible(self._ident("amy"))
        hit_q = self.RC.records(cat="notify", nres="suppressed", q="未配置", see=amy_see)
        self.assertEqual(len(hit_q), 2)
        self.assertTrue(all(r["to"] == "amy" for r in hit_q))
        self.assertNotIn("UNUSED-KEY", json.dumps(self.RC.records(cat="notify"), ensure_ascii=False))

        # 2. 混合场景：amy 已配通道、bob 未配通道 -> amy 正常发送并记 sent，bob 记 suppressed/no_push
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "amy-ok-topic"}})
        S.notify(["主机恢复：g1 已上线"], to=["amy", "bob"], cat="host_lease").join(5)
        self.assertEqual(len(self.reqs), 1)
        self.assertEqual(len(self.RC.records(cat="notify", to="amy", nres="sent")), 1)
        self.assertEqual(len(self.RC.records(cat="notify", to="bob", nres="suppressed")), 3)

        # 3. 管理员广播（to=None）：boss 未配置推送通道时不写入 no_push 审计（避免刷屏）
        import fixtures
        from labmon import fleetboot as FB
        FB.set_person("BOSS2", create=True, roster_only=True)
        fixtures.add_account("boss2", "admin", "test", person="BOSS2")
        self.assertIsNone(S.notify(["服务提醒：全员管理员均未配通道"], cat="service"))
        self.assertEqual(self.RC.records(cat="notify", to="boss"), [])
        self.assertEqual(self.RC.records(cat="notify", to="boss2"), [])
        # 仅部分管理员配了通道时：已配的 boss2 正常发出并记 sent，未配的 boss 跳过不写 no_push
        S.set_user_push("boss2", {"push": "ntfy", "ntfy": {"topic": "boss2-topic"}})
        S.notify(["运维提醒：仅已配管理员收到"], cat="fleet_ops").join(5)
        self.assertEqual(len(self.RC.records(cat="notify", to="boss2", nres="sent")), 1)
        self.assertEqual(self.RC.records(cat="notify", to="boss"), [])

    def test_deployed_keeps_event_without_push_attempt(self):
        # 真实上游流程：amy 提报问题报告 -> 标为 fixed -> advance_reports("deployed") 触发 _tell_deployed
        rid = self.RC.report("amy", "推送审计漏记复现", "现象与证据", "proj-amy", "g1", None)
        self.RC.triage_report(rid, "fixed", by="boss", issue=847)
        res = self.RC.advance_reports("deployed", by="deploy", before=time.time() + 10)
        self.assertIn(rid, res["advanced"])
        self.assertEqual(self.RC.records(cat="notify"), [])
        self.assertEqual(self.RC.report_headers()[0]["status"], "deployed")

    def test_minimal_push_policy_docs_synced(self):
        """工作流文档契约守门：AGENTS.md、review.md、workflow.html 均固化最小推送门禁。"""
        agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        review = (ROOT / "docs" / "workflow" / "review.md").read_text(encoding="utf-8")
        wf_html = (ROOT / "docs" / "workflow.html").read_text(encoding="utf-8")
        for token in ("最小推送", "三问准入", "页面/会话已够用则禁接手机推送", 'severity="info"', "tick()", "review.md#最小推送门禁"):
            self.assertIn(token, agents, f"AGENTS.md 缺少最小推送条款: {token}")
            self.assertIn(token, wf_html, f"docs/workflow.html 缺少最小推送条款: {token}")
        for token in (
            "### 最小推送门禁",
            "三问准入",
            "不足以替代推送",
            "三问全成立才准接手机推送",
            'severity="info"',
            "include_info=False",
            "tick()",
            "连续两轮不重推",
        ):
            self.assertIn(token, review, f"docs/workflow/review.md 缺少最小推送细则: {token}")


class EncryptedAuditTest(_AuditFixture, LargeTest):
    def test_system_push_audit_sent_muted_failed_bad_config_and_test_push_zero_secrets(self):
        import urllib.error
        S.set_user_push("boss", {"push": "bark", "bark": {"key": "BARK-SECRET-KEY-999", "encrypt_key": ENC_KEY}})
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "AMY-SECRET-TOPIC", "token": "AMY-SECRET-TOKEN"}, "mute": ["host_lease"]})
        S.set_user_push("bob", {"push": "ntfy", "ntfy": {"topic": "BOB-SECRET-TOPIC", "token": "BOB-SECRET-TOKEN"}})
        # 1. boss 推送成功（Bark）
        S.notify(["srv-a 掉线：10:12 起连不上"], to=["boss"], cat="host_lease").join(5)
        # 2. amy 静音 host_lease -> notify 返回 None，但写入 suppressed/muted 审计
        self.assertIsNone(S.notify(["srv-a 掉线：10:12 起连不上"], to=["amy"], cat="host_lease"))
        # 3. bob 推送失败（模拟 HTTP 500）
        def fail_http(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 500, "err", {}, None)
        self.resp = fail_http
        S.notify(["项目异常：磁盘空间不足"], to=["bob"], cat="project_alert").join(5)
        # 4. user_push_test 失败 + 恢复后成功，均记 category="test"
        with self.assertRaises(ConfigError):
            S.user_push_test("boss")
        self.resp = lambda req, timeout: _Resp()
        S.user_push_test("boss")
        self.assertIsNone(S.notify(["静音测试"], to=["amy"], cat="host_lease"))

        rows = self.RC.records(cat="notify")
        self.assertGreaterEqual(len(rows), 6)
        # 零密钥校验
        blob = json.dumps(rows, ensure_ascii=False)
        for sec in ("BARK-SECRET-KEY-999", ENC_KEY, "AMY-SECRET-TOPIC", "AMY-SECRET-TOKEN", "BOB-SECRET-TOPIC", "BOB-SECRET-TOKEN"):
            self.assertNotIn(sec, blob)
        by_key = {(r["to"], r["category"], r["result"], r.get("code")): r for r in rows}
        self.assertIn(("boss", "host_lease", "sent", "ok"), by_key)
        self.assertEqual(by_key[("boss", "host_lease", "sent", "ok")]["channel"], "bark")
        self.assertIn(("amy", "host_lease", "suppressed", "muted"), by_key)
        self.assertEqual(by_key[("amy", "host_lease", "suppressed", "muted")]["channel"], "ntfy")
        self.assertIn(("bob", "project_alert", "failed", "send_failed"), by_key)
        self.assertEqual(by_key[("bob", "project_alert", "failed", "send_failed")]["error"], "HTTP 500")
        self.assertTrue(by_key[("boss", "test", "sent", "ok")]["msg"].startswith("测试推送已发送"))
        self.assertIn(("boss", "test", "failed", "send_failed"), by_key)
        self.assertEqual((by_key[("amy", "host_lease", "suppressed", "muted")].get("reason_code"),
                          by_key[("amy", "host_lease", "suppressed", "muted")].get("reason_cat"),
                          by_key[("amy", "host_lease", "suppressed", "muted")].get("by_user")),
                         ("cat_disabled", "host_lease", None))

    def test_target_meta_and_english_push_helpers(self):
        from labmon import i18n
        bark_enc = {"push": "bark", "server": "https://api.day.app", "key": "SECRET1234", "encrypt_key": ENC_KEY, "mute": []}
        meta = P.target_meta(bark_enc)
        self.assertEqual(meta, {"kind": "bark", "server": "https://api.day.app", "key_preview": "SEC…34",
                                "topic_preview": "", "encrypted": True, "has_token": False})
        short_ntfy = {"push": "ntfy", "server": "https://ntfy.sh", "topic": "abc", "token": "tk-secret", "mute": []}
        self.assertEqual(P.target_meta(short_ntfy), {"kind": "ntfy", "server": "https://ntfy.sh", "key_preview": "",
                                                     "topic_preview": "…", "encrypted": False, "has_token": True})
        self.assertNotIn("SECRET1234", str(meta))
        self.assertNotIn("tk-secret", str(P.target_meta(short_ntfy)))
        self.assertEqual(P.split_notice("Alert: server offline at 10:30 https://example.com", lang="en"),
                         ("Alert", "server offline at 10:30 https://example.com"))
        self.assertEqual(P.split_notice("10:30 https://example.com failed", lang="en"),
                         ("labmon", "10:30 https://example.com failed"))
        long_en = "A" * (P.BODY_MAX + 50)
        self.assertTrue(P.split_notice(long_en, lang="en")[1].endswith(P.MORE_EN))
        P.one(bark_enc, "body", title="labmon test", lang="en")
        form = urllib.parse.parse_qs(self.reqs[-1][0].data.decode())
        self.assertEqual(form["body"], [P.SEALED_EN])
        self.assertEqual(
            i18n.localize_response(200, {"msg": S.set_user_push("boss", {"push": "bark", "bark": {"key": "SECRET1234", "encrypt_key": ENC_KEY}})}, "en"),
            {"msg": "Saved: sending to Bark https://api.day.app, device key SEC…34, encrypted. Use Test push to verify delivery."},
        )
        self.assertEqual(
            i18n.localize_response(200, {"msg": S.user_push_test("boss", lang="en")}, "en"),
            {"msg": "Sent to Bark https://api.day.app, device key SEC…34, encrypted. Check your device."},
        )
        self.assertEqual(S.push_view("boss")["target_meta"]["key_preview"], "SEC…34")

    def test_notify_test_auto_detected_lang_and_structured_audit(self):
        from labmon import users as U
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "amy-topic"}})
        S.set_user_push("bob", {"push": "ntfy", "ntfy": {"topic": "amy-topic"}})
        with mock.patch.object(U, "notify_langs", return_value={"amy": "en", "bob": "zh-CN"}):
            S.notify([S._test_notice()], to=["amy", "bob"], cat="host_lease").join(5)
        self.assertEqual(len(self.reqs), 2)
        titles = sorted(json.loads(req.data)["title"] for req, _ in self.reqs)
        self.assertEqual(titles, ["labmon test", "labmon 试推"])
        self.reqs.clear()
        with mock.patch.object(U, "notify_langs", return_value={"amy": "en"}):
            self.assertEqual(S.notify_test(user="amy"), 0)
        self.assertEqual(json.loads(self.reqs[0][0].data)["title"], "labmon test")
        self.assertEqual(self.popups[-1], f"labmon test: {S._test_notice().render('en')}")
        self.RC.log_notify("amy", "host_lease", result="suppressed", code="no_push", reason=P.NO_PUSH_REASON)
        rows = self.RC.records(cat="notify")
        no_push_row = next(r for r in rows if r.get("code") == "no_push")
        self.assertEqual((no_push_row.get("reason_code"), no_push_row.get("reason_cat"), no_push_row.get("by_user")),
                         ("no_push", None, None))

    def test_ack_pending_no_work_no_rebound_and_new_batch(self):
        """#1526：ack_pending_no_work 清账与快照、不改 wait_t/holder，24h 内不反弹，新批次新时间戳仍正常提醒。"""
        from labmon import collect as C
        from labmon import deploy as DP
        from labmon import serve as SV
        from labmon import waits as WT
        self.PJ.put_config("p-ack", 'title = "确认测试"\nid = "p-ack"\n', {}, None, owner="amy", by="test", ops=True)
        out = self.PJ.out_dir("p-ack")
        now = 400000.0
        sf = WT.state_file(out)
        sf.parent.mkdir(parents=True, exist_ok=True)
        holder = {"s": "sess-1", "a": "amy", "t0": now - 3600, "t": now - 3600}
        sf.write_text(json.dumps({"reported": [], "last": {}, "t": now - 3600, "wait_t": now - 3600, "holder": holder}), encoding="utf-8")
        nw1 = f"no_work:{round(now - 30)}"
        nw2 = f"no_work:{round(now + 1800)}"
        with mock.patch.dict(DP.RUNNING, {"started": 1000.0}), mock.patch.object(SV, "notify", return_value=threading.Thread()):
            p = SV.Project("p-ack")
            s1 = {"lanes": [], "jobs": [], "no_work_since": now - 30, "alerts": [C.alert(nw1, "agent", "跑空 1")]}
            C._wait_gone({"id": "p-ack"}, s1, out, now)
            self.assertEqual(p.push_owner(s1["alerts"], t=now), [])
            (out / "snapshot.json").write_text(json.dumps(s1), encoding="utf-8")
            pi1 = SV.Overview([p]).proj_info()[0]
            self.assertEqual(pi1["alert_items"], [{"key": nw1, "msg": C.NO_WORK_UNATTACHED_PAGE, "wait_escalated": True}])
            with self.assertRaises(ValueError):
                WT.ack_pending_no_work("p-ack", out, "failed:j1", who="amy", t=now + 10)
            self.assertEqual(WT.ack_pending_no_work("p-ack", out, "", who="amy", t=now + 10), nw1)
            st = json.loads(sf.read_text(encoding="utf-8"))
            self.assertNotIn("pending_no_work", st)
            self.assertNotIn("escalated_pushed", st)
            self.assertIn(nw1, st["reported"])
            self.assertEqual((st["wait_t"], st["holder"]), (now - 3600, holder))
            self.assertEqual(json.loads((out / "snapshot.json").read_text(encoding="utf-8"))["alerts"], [])
            # 同一次 nw1 在 24h 内（含 7h 后超出 REWAKE_S）下一轮 _no_work + _wait_gone 不反弹、不重推
            for dt in (60, 7 * 3600):
                st_r = {}
                s_r = {"lanes": [], "jobs": [], "alerts": []}
                C._no_work({"id": "p-ack"}, s_r, {"hosts": []}, now - 30, now + dt, state=st_r)
                C._wait_gone({"id": "p-ack"}, s_r, out, now + dt)
                self.assertFalse(any(a.get("wait_escalated") for a in s_r["alerts"]))
                self.assertEqual(p.push_owner(s_r["alerts"], t=now + dt), [])
            # 新一批任务跑空产生新时间戳 nw2，仍正常升级并提醒
            s2 = {"lanes": [], "jobs": [], "no_work_since": now + 1800, "alerts": [C.alert(nw2, "agent", "跑空 2")]}
            C._wait_gone({"id": "p-ack"}, s2, out, now + 1860)
            self.assertTrue(s2["alerts"][0].get("wait_escalated"))
            self.assertEqual(p.push_owner(s2["alerts"], t=now + 1860), [])


if __name__ == "__main__":
    unittest.main()
