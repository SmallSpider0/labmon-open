"""看板账号、会话与令牌（labmon/users.py，#160）的离线测试：口令只存哈希、连着输错锁定、设置码、作用域与角色取交集、吊销立即生效、最后一个管理员。

    python -m unittest tests.test_users -v
"""
from __future__ import annotations

import copy
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures  # noqa: E402

from labmon import store as DB  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon.records import records  # noqa: E402
from tests.sizes import MediumTest, SmallTest  # noqa: E402

T0 = 1_800_000_000.0


def hdr(token=None, cookie=None) -> dict:
    """请求头：令牌走 Authorization，会话走 Cookie。"""
    h = {}
    if token:
        h["Authorization"] = f"Bearer {token}"
    if cookie:
        h["Cookie"] = f"{U.COOKIE}={cookie}"
    return h


class UsersBase:
    def setUp(self):
        self.tmp = fixtures.isolated(self)
        # 降低测试口令哈希的计算量，账号缓存和失败计数也按用例隔离。
        self.enterContext(mock.patch.object(U, "ITER", 1000))
        self.enterContext(mock.patch.object(U, "_GHOST", {}))
        self.enterContext(mock.patch.object(U, "_CACHE", [None, U._blank()]))

    def admin(self, name="boss", pw="correct horse", t=T0) -> str:
        """建一个设好口令的管理员，返回会话原文。"""
        code = fixtures.add_account(name, "admin", "本机命令行", t=t)
        raw, _ = U.setup(name, code, pw, "lan", t=t)
        return raw


class LocalOwnerTest(UsersBase, SmallTest):
    REQUIRES = frozenset({"posix"})

    def test_local_bootstrap_requires_roster_then_opens_admin(self):
        import contextlib
        import io
        from labmon.__main__ import cmd_user
        from labmon import fleet as F
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            add = ["add", "boss", "--person", "Owner", "--admin"]
            self.assertEqual(cmd_user(add), 3)
            self.assertIsNone(U.account("boss"))
            self.assertEqual(cmd_user(["person", "Owner"]), 0)
            self.assertIn("Owner", F.registered_people())
            self.assertEqual(cmd_user(add), 0)
        self.assertIn("设置码", out.getvalue())
        self.assertEqual(U.listing(directory=True)["users"][0]["fleet_person"], "Owner")

    def test_local_add_reports_residual_grants(self):
        import contextlib
        import io
        from labmon.__main__ import cmd_user
        from labmon import fleetboot as FB
        FB.set_person("Alice", create=True, roster_only=True)
        (self.tmp / "hosts.toml").write_text('[pools.demo]\nmembers=["ALICE"]', encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(cmd_user(["add", "alice", "--admin", "--person", "Alice"]), 3)
        self.assertIn("共有池 demo", err.getvalue())
        self.assertIsNone(U.account("alice"))

    def test_local_ok_refuses_other_owner(self):
        self.admin()
        U.local_ok()
        with mock.patch("os.getuid", return_value=os.getuid() + 1):
            with self.assertRaises(U.Denied):
                U.local_ok()

    def test_account_file_mode_600(self):
        self.admin()
        U.token_add("boss", "部署", ["deploy"], t=T0)
        self.assertEqual(stat.S_IMODE(U.path().stat().st_mode), 0o600)


class AccountRaceTest(UsersBase, MediumTest):
    def test_only_one_account_can_open_for_registered_person(self):
        import concurrent.futures
        from labmon import fleetboot as FB
        self.admin()
        FB.set_person("Owner", create=True, roster_only=True)

        def add(name):
            try:
                return U.add(name, "user", "boss", person="Owner")
            except U.Denied as e:
                return e.code

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(add, ("amy", "bob")))
        self.assertEqual(results.count(409), 1)
        self.assertEqual(sum(isinstance(v, str) for v in results), 1)


class StoreTest(UsersBase, SmallTest):
    def test_account_directory_keeps_registered_people_when_config_is_unreadable(self):
        from labmon import fleetboot as FB
        self.admin()
        FB.set_person("Pending", create=True, roster_only=True)
        (self.tmp / "hosts.toml").write_text("[fleet\n")
        listing = U.listing(directory=True)
        self.assertEqual(listing["people"], ["boss", "Pending"])
        self.assertEqual(listing["users"][0]["fleet_person"], "boss")
        self.assertIn("hosts_error", listing)
        self.assertIn("people_error", listing)
        self.assertNotIn("person_choices", listing)

    def test_no_plaintext(self):
        code = fixtures.add_account("boss", "admin", "本机命令行", t=T0)
        raw, who = U.setup("boss", code.lower().replace("-", " "), "correct horse", "lan", "Safari", t=T0)   # 设置码不分大小写、不管空格与连字符
        self.assertEqual(who, "boss")
        tok, _ = U.token_add("boss", "部署", ["deploy"], t=T0)
        text = U.path().read_text()
        for secret in ("correct horse", code, code.replace("-", ""), raw, tok):
            self.assertNotIn(secret, text)
        d = json.loads(text)
        self.assertRegex(d["users"]["boss"]["pw"], r"^pbkdf2_sha256\$1000\$[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+$")
        self.assertIsNone(d["users"]["boss"]["setup"])                   # 用过的设置码作废
        self.assertTrue(tok.startswith("lm_"))

    def test_pw_hash_salted_and_checked(self):
        a, b = U.hash_pw("same pw 123"), U.hash_pw("same pw 123")
        self.assertNotEqual(a, b)                                          # 随机盐
        self.assertTrue(U._pw_ok(a, "same pw 123"))
        self.assertFalse(U._pw_ok(a, "same pw 124"))
        self.assertFalse(U._pw_ok(None, "anything"))
        self.assertFalse(U._pw_ok("garbage", "anything"))
        self.assertTrue(U._pw_ok(U.hash_pw("x" * 8, it=500), "x" * 8))     # 轮数随哈希存：以后加轮数旧口令照样认

    def test_corrupt_file_means_nobody(self):
        sid = self.admin()
        U.path().write_text("{坏了")
        with self.assertRaises(U.Denied) as e:
            U.check(hdr(cookie=sid), "read")
        self.assertEqual(e.exception.code, 401)
        self.assertFalse(U.any_user())


class LoginTest(UsersBase, SmallTest):
    def test_login_and_wrong_pw(self):
        self.admin()
        raw, who = U.login("BOSS", "correct horse", "public", t=T0 + 5)     # 名字不分大小写
        self.assertEqual(who, "boss")
        w = U.check(hdr(cookie=raw), "admin", admin=True, t=T0 + 6)
        self.assertEqual((w.name, w.role, w.via), ("boss", "admin", "session"))
        self.assertIn(U.ACCOUNT, w.scopes)
        with self.assertRaises(U.Denied) as e:
            U.login("boss", "wrong", "lan", t=T0 + 7)
        self.assertEqual((e.exception.code, e.exception.msg), (401, "登录名或口令不对"))

    def test_lock_after_five_failures_then_unlock(self):
        self.admin()
        for i in range(U.FAIL_MAX):
            with self.assertRaises(U.Denied) as e:
                U.login("boss", f"wrong{i}", "lan", t=T0 + 10 + i)
            self.assertEqual(e.exception.code, 401)
        with self.assertRaises(U.Denied) as e:                             # 锁着时对的口令也不行
            U.login("boss", "correct horse", "lan", t=T0 + 20)
        self.assertEqual(e.exception.code, 429)
        self.assertIn("15 分钟", e.exception.msg)
        self.assertTrue(any("连着输错 5 次" in r["msg"] for r in records(cat="config")))
        raw, _ = U.login("boss", "correct horse", "lan", t=T0 + 20 + U.LOCK_S)    # 15 分钟后解锁
        self.assertTrue(raw)
        self.assertNotIn("fails", json.loads(U.path().read_text())["users"]["boss"])   # 登录成功清零

    def test_lock_rechecked_before_write(self):
        # 并发的几次登录都在第一次失败落盘前过了开头的锁检查、排在 PBKDF2 上（PR #176 审查）：写之前按最新的账号状态再查锁，
        # 锁了的对的口令也不收、不清锁；错的不再记次数、不延长锁
        self.admin()
        lock = T0 + 30 + U.LOCK_S
        real = U._pw_ok

        def racing(stored, pw):
            with U._edit() as d:                                           # 验口令的这段时间里，别的请求输错满 5 次、把账号锁上了
                d["users"]["boss"]["lock"] = lock
            return real(stored, pw)
        for pw in ("correct horse", "wrong"):
            with U._edit() as d:
                d["users"]["boss"].pop("lock", None)
            with mock.patch.object(U, "_pw_ok", racing), self.assertRaises(U.Denied) as e:
                U.login("boss", pw, "lan", t=T0 + 30)
            self.assertEqual(e.exception.code, 429, pw)
            d = json.loads(U.path().read_text())
            self.assertEqual(len(d["sessions"]), 1, pw)                    # 只有 admin() 设口令时那一个，没开新会话
            self.assertEqual((d["users"]["boss"].get("lock"), d["users"]["boss"].get("fails")), (lock, None), pw)

    def test_unknown_name_same_answer_and_lock(self):
        self.admin()
        for i in range(U.FAIL_MAX):
            with self.assertRaises(U.Denied) as e:
                U.login("ghost", "whatever", "lan", t=T0 + i)
            self.assertEqual((e.exception.code, e.exception.msg), (401, "登录名或口令不对"))
        with self.assertRaises(U.Denied) as e:
            U.login("ghost", "whatever", "lan", t=T0 + 10)
        self.assertEqual(e.exception.code, 429)
        self.assertNotIn("ghost", U.path().read_text())                    # 不存在的名字不落盘
        with mock.patch.object(U, "_pw_ok", wraps=U._pw_ok) as kdf:        # 不存在的名字照样算一次 PBKDF2
            with self.assertRaises(U.Denied):
                U.login("nobody", "whatever", "lan", t=T0)
            self.assertEqual(kdf.call_count, 1)

    def test_setup_code_single_use_and_expiry(self):
        code = fixtures.add_account("boss", "admin", "本机命令行", t=T0)
        with self.assertRaises(U.Denied) as e:
            U.setup("boss", code, "short", "lan", t=T0)
        self.assertEqual(e.exception.code, 400)                            # 口令太短：不算一次输错
        with self.assertRaises(U.Denied) as e:
            U.setup("boss", "AAAA-BBBB-CCCC", "long enough", "lan", t=T0)
        self.assertEqual((e.exception.code, e.exception.msg), (401, "登录名或设置码不对"))
        U.setup("boss", code, "long enough", "lan", t=T0 + 1)
        with self.assertRaises(U.Denied):                                  # 用过就作废
            U.setup("boss", code, "another one", "lan", t=T0 + 2)
        code2 = fixtures.add_account("amy", "user", "boss", t=T0)
        with self.assertRaises(U.Denied) as e:
            U.setup("amy", code2, "long enough", "lan", t=T0 + U.SETUP_S + 1)
        self.assertEqual(e.exception.code, 400)
        self.assertIn("过期", e.exception.msg)
        self.assertIn("人员与账号", e.exception.msg)

    def test_login_setup_code_fallback_and_security(self):
        # #841：误将真实设置码当口令填进 login，经完整 PBKDF2 失败 + 锁内复核后精准返回 409 need_setup / 400 setup_expired，
        # 不累加 fails、不消耗码、不回传原文；输错任意 1 位、不存在账号、已设口令账号或并发失效均统一 401，已锁仍 429
        self.admin()
        code = fixtures.add_account("amy", "user", "boss", t=T0)
        # 先输错 4 次，再输真实设置码（含小写/去连字符/首尾空格）：409 need_setup，fails 保持 4（既不锁号也不清零），不消耗设置码
        for i in range(U.FAIL_MAX - 1):
            with self.assertRaises(U.Denied) as e:
                U.login("amy", f"wrong-pw-{i}", "lan", t=T0 + i)
            self.assertEqual((e.exception.code, e.exception.msg, e.exception.extra), (401, "登录名或口令不对", {}))
        variant = f"  {code.lower().replace('-', ' ')}  "
        with mock.patch.object(U, "_pw_ok", wraps=U._pw_ok) as kdf:
            with self.assertRaises(U.Denied) as e:
                U.login("AMY", variant, "lan", t=T0 + 10)
            self.assertEqual(kdf.call_count, 1)                            # 必须完整跑完 PBKDF2，零时序捷径
        self.assertEqual(e.exception.code, 409)
        self.assertEqual(e.exception.extra, {"need_setup": True})
        self.assertNotIn(code, e.exception.msg)
        d = json.loads(U.path().read_text())
        self.assertEqual(d["users"]["amy"].get("fails"), U.FAIL_MAX - 1)   # 不累加也不清零
        self.assertIsNotNone(d["users"]["amy"].get("setup"))               # 不消耗设置码

        # 差 1 位设置码：零枚举面，仍 401 并触发第 5 次锁定
        last = code[-1]
        bad_code = code[:-1] + ("2" if last != "2" else "3")
        with mock.patch.object(U, "_pw_ok", wraps=U._pw_ok) as kdf:
            with self.assertRaises(U.Denied) as e:
                U.login("amy", bad_code, "lan", t=T0 + 11)
            self.assertEqual(kdf.call_count, 1)
        self.assertEqual((e.exception.code, e.exception.msg, e.exception.extra), (401, "登录名或口令不对", {}))

        # 已锁定账号传入真实未过期设置码：仍严格 429，不泄露设置码有效
        with self.assertRaises(U.Denied) as e:
            U.login("amy", code, "lan", t=T0 + 12)
        self.assertEqual(e.exception.code, 429)
        self.assertEqual(e.exception.extra, {})

        # 解锁后同一设置码仍可正常完成 setup 激活，且激活后该码不再触发 need_setup
        sid, who = U.setup("amy", code, "amy new password", "lan", t=T0 + 12 + U.LOCK_S)
        self.assertTrue(sid and who == "amy")
        with self.assertRaises(U.Denied) as e:
            U.login("amy", code, "lan", t=T0 + 20 + U.LOCK_S)
        self.assertEqual((e.exception.code, e.exception.msg, e.exception.extra), (401, "登录名或口令不对", {}))

    def test_expired_setup_code_and_unknown_login(self):
        self.admin()
        # 已过期设置码：400 setup_expired，不累加 fails、不消耗 setup、不回传原文
        code_exp = fixtures.add_account("carol", "user", "boss", t=T0)
        with self.assertRaises(U.Denied) as e:
            U.login("carol", code_exp, "lan", t=T0 + U.SETUP_S + 5)
        self.assertEqual(e.exception.code, 400)
        self.assertEqual(e.exception.extra, {"setup_expired": True})
        self.assertIn("人员与账号", e.exception.msg)
        self.assertNotIn(code_exp, e.exception.msg)
        d = json.loads(U.path().read_text())
        self.assertIsNone(d["users"]["carol"].get("fails"))
        self.assertIsNotNone(d["users"]["carol"].get("setup"))

        # 不存在的账号输入合法设置码形态：401 且完整算 PBKDF2
        with mock.patch.object(U, "_pw_ok", wraps=U._pw_ok) as kdf:
            with self.assertRaises(U.Denied) as e:
                U.login("nonexistent", code_exp, "lan", t=T0 + 5)
            self.assertEqual(kdf.call_count, 1)
        self.assertEqual((e.exception.code, e.exception.msg, e.exception.extra), (401, "登录名或口令不对", {}))

    def test_login_setup_code_race_conditions(self):
        # 并发竞争：在验口令 PBKDF2 期间发生锁定、设置码被消费、被重置换码或账号被删，锁内复核均能安全拦截
        self.admin()
        real = U._pw_ok

        # 1. 并发被锁 → 429
        code1 = fixtures.add_account("r1", "user", "boss", t=T0)
        def race_lock(stored, pw):
            with U._edit() as d:
                d["users"]["r1"]["lock"] = T0 + 10 + U.LOCK_S
            return real(stored, pw)
        with mock.patch.object(U, "_pw_ok", race_lock), self.assertRaises(U.Denied) as e:
            U.login("r1", code1, "lan", t=T0 + 10)
        self.assertEqual((e.exception.code, e.exception.extra), (429, {}))

        # 2. 并发设置码已被 setup 消费 → 401
        code2 = fixtures.add_account("r2", "user", "boss", t=T0)
        def race_consumed(stored, pw):
            with U._edit() as d:
                d["users"]["r2"]["setup"] = None
            return real(stored, pw)
        with mock.patch.object(U, "_pw_ok", race_consumed), self.assertRaises(U.Denied) as e:
            U.login("r2", code2, "lan", t=T0 + 10)
        self.assertEqual((e.exception.code, e.exception.extra), (401, {}))

        # 3. 并发管理员重置换了新码 → 401
        code3 = fixtures.add_account("r3", "user", "boss", t=T0)
        def race_reset(stored, pw):
            with U._edit() as d:
                _, d["users"]["r3"]["setup"] = U._new_code(T0 + 10)
            return real(stored, pw)
        with mock.patch.object(U, "_pw_ok", race_reset), self.assertRaises(U.Denied) as e:
            U.login("r3", code3, "lan", t=T0 + 10)
        self.assertEqual((e.exception.code, e.exception.extra), (401, {}))

        # 4. 并发账号被删 → 401
        code4 = fixtures.add_account("r4", "user", "boss", t=T0)
        def race_del(stored, pw):
            with U._edit() as d:
                d["users"].pop("r4", None)
            return real(stored, pw)
        with mock.patch.object(U, "_pw_ok", race_del), self.assertRaises(U.Denied) as e:
            U.login("r4", code4, "lan", t=T0 + 10)
        self.assertEqual((e.exception.code, e.exception.extra), (401, {}))

    def test_change_pw_logs_out_other_browsers(self):
        a = self.admin()
        b, _ = U.login("boss", "correct horse", "public", t=T0 + 1)
        tok, _ = U.token_add("boss", "读", ["read"], t=T0)
        who = U.check(hdr(cookie=a), U.ACCOUNT, t=T0 + 2)
        with self.assertRaises(U.Denied) as e:
            U.change_pw(who, "wrong", "brand new pw", t=T0 + 3)
        self.assertEqual((e.exception.code, e.exception.msg), (403, "原口令不对"))    # 不是 401：会话还有效，页面不该跳登录页（PR #176 审查）
        self.assertIn("别的 1 个浏览器", U.change_pw(who, "correct horse", "brand new pw", t=T0 + 3))
        U.check(hdr(cookie=a), "read", t=T0 + 4)                            # 这个浏览器留着
        with self.assertRaises(U.Denied):
            U.check(hdr(cookie=b), "read", t=T0 + 4)
        U.check(hdr(token=tok), "read", t=T0 + 4)                           # 令牌不动
        U.login("boss", "brand new pw", "lan", t=T0 + 5)


class ScopeTest(UsersBase, SmallTest):
    def test_public_ops_changes_existing_credentials(self):
        sid = self.admin()
        self.admin("other")
        token, _ = U.token_add("boss", "admin", ["admin"], t=T0)
        narrow, _ = U.token_add("boss", "project", ["project"], t=T0)
        for enabled in (True, False, True):
            U.set_public_ops("boss", enabled, "other")
            for headers in (hdr(cookie=sid), hdr(token=token)):
                who = U.check(headers, "read", t=T0)
                self.assertEqual(U.me(who, "public")["ops"], enabled)
            self.assertFalse(U.can_ops(U.check(hdr(token=narrow), "read", t=T0), "public"))
        U.set_role("boss", "user", "other")
        self.assertFalse(U.can_ops(U.check(hdr(cookie=sid), "read", t=T0), "public"))
        U.set_role("boss", "admin", "other")
        self.assertFalse(U.can_ops(U.check(hdr(cookie=sid), "read", t=T0), "public"))
        with self.assertRaises(U.Denied):
            U.set_public_ops("boss", "yes", "other")

    def _create_ssh_accounts(self):
        boss_sid = self.admin()
        self.admin("other")
        # 1. 缺省 False：开通后 users.json 落盘 False，/api/me 返回 ssh_setup=False 且 ssh_hosts=[]
        code_amy = fixtures.add_account("amy", "user", "boss", t=T0)
        (self.tmp / "hosts.toml").write_text(
            '[[hosts]]\nid = "srv-lab"\nlabel = "实验室机"\nssh = "root@192.0.2.11"\nport = 15155\nworker_home = "/data/share/labmon"\nusers = ["amy"]\n',
            encoding="utf-8",
        )
        amy_sid, _ = U.setup("amy", code_amy, "amy password", "lan", t=T0)
        amy_who = U.check(hdr(cookie=amy_sid), "read", t=T0)
        me0 = U.me(amy_who, "lan")
        self.assertFalse(me0["ssh_setup"])
        self.assertEqual(me0["ssh_hosts"], [])

        # 2. 历史账号 users.json 中没有 ssh_setup 键时，同样默认解析为 False（无需迁移）
        raw = json.loads(U.path().read_text(encoding="utf-8"))
        raw["users"]["amy"].pop("ssh_setup", None)
        U.path().write_text(json.dumps(raw), encoding="utf-8")
        me_legacy = U.me(amy_who, "lan")
        self.assertFalse(me_legacy["ssh_setup"])
        self.assertEqual(me_legacy["ssh_hosts"], [])

        # 3. 开通时显式传 ssh_setup=True；非布尔值拒绝 400
        from labmon import fleetboot as FB
        FB.set_person("CAROL", create=True, roster_only=True)
        with self.assertRaises(U.Denied) as bad_add:
            U.add("carol", "user", "boss", t=T0, person="CAROL", ssh_setup="yes")  # type: ignore[arg-type]
        self.assertEqual(bad_add.exception.code, 400)
        code_carol = U.add("carol", "user", "boss", t=T0, person="CAROL", ssh_setup=True)
        carol_sid, _ = U.setup("carol", code_carol, "carol password", "lan", t=T0)
        carol_me = U.me(U.check(hdr(cookie=carol_sid), "read", t=T0), "lan")
        self.assertTrue(carol_me["ssh_setup"])
        self.assertEqual(carol_me["ssh_hosts"], [])  # carol 无实验室 SSH 主机
        return boss_sid, amy_who

    def test_ssh_setup_default_toggle_and_legacy_records(self):
        """#865：ssh_setup 缺省与历史缺失记录默认 False，支持开通指定与管理员切换，非布尔拒绝，变更入 config 审计，且不随降级清除。"""
        boss_sid, amy_who = self._create_ssh_accounts()
        # 4. set_ssh_setup 切换普通用户与管理员（管理员降级不清除），非布尔 400，不存在 404，变更入 config 审计
        U.set_ssh_setup("amy", True, "boss")
        me_on = U.me(amy_who, "lan")
        self.assertTrue(me_on["ssh_setup"])
        self.assertEqual([h["id"] for h in me_on["ssh_hosts"]], ["srv-lab"])

        U.set_ssh_setup("boss", True, "other")
        boss_who = U.check(hdr(cookie=boss_sid), "read", t=T0)
        self.assertTrue(U.me(boss_who, "lan")["ssh_setup"])
        self.assertEqual([h["id"] for h in U.me(boss_who, "lan")["ssh_hosts"]], ["srv-lab"])
        U.set_role("boss", "user", "other")
        self.assertTrue(U.me(U.check(hdr(cookie=boss_sid), "read", t=T0), "lan")["ssh_setup"])
        U.set_role("boss", "admin", "other")

        U.set_ssh_setup("amy", False, "boss")
        me_off = U.me(amy_who, "lan")
        self.assertFalse(me_off["ssh_setup"])
        self.assertEqual(me_off["ssh_hosts"], [])

        for bad_v in ("yes", 1, None):
            with self.assertRaises(U.Denied) as e:
                U.set_ssh_setup("amy", bad_v, "boss")  # type: ignore[arg-type]
            self.assertEqual(e.exception.code, 400)
        with self.assertRaises(U.Denied) as e404:
            U.set_ssh_setup("nobody", True, "boss")
        self.assertEqual(e404.exception.code, 404)

        # 5. listing() 真实上游集成：ssh_setup 与只读 has_lab_ssh 准确
        rows = {u["name"]: u for u in U.listing(t=T0)["users"]}
        self.assertEqual((rows["boss"]["ssh_setup"], rows["boss"]["has_lab_ssh"]), (True, True))
        self.assertEqual((rows["amy"]["ssh_setup"], rows["amy"]["has_lab_ssh"]), (False, True))
        self.assertEqual((rows["carol"]["ssh_setup"], rows["carol"]["has_lab_ssh"]), (True, False))

        # 6. 审计日志记入「配置改动」分类
        msgs = [r.get("msg") or "" for r in records(cat="config", limit=50)]
        self.assertTrue(any("把 amy 的连服务器 SSH 设为「要（需配固定私钥）」" in m for m in msgs))
        self.assertTrue(any("把 amy 的连服务器 SSH 设为「不要（已配好）」" in m for m in msgs))

    def test_token_scopes_and_role(self):
        sid = self.admin()
        ro, _ = U.token_add("boss", "只读", ["read"], t=T0)
        dep, _ = U.token_add("boss", "部署", ["deploy"], t=T0)
        pj, _ = U.token_add("boss", "会话", ["project"], t=T0)
        self.assertEqual(U.check(hdr(token=dep), ("project", "deploy"), t=T0).scopes, {"deploy", "read"})
        for tok, need in ((ro, "project"), (dep, "admin"), (pj, "admin"), (ro, U.ACCOUNT)):
            with self.assertRaises(U.Denied) as e:
                U.check(hdr(token=tok), need, t=T0)
            self.assertEqual(e.exception.code, 403)
        self.assertTrue(U.can_ops(U.check(hdr(cookie=sid), "admin", t=T0), "lan"))
        self.assertFalse(U.can_ops(U.check(hdr(cookie=sid), "admin", t=T0), "public"))
        self.assertFalse(U.can_ops(U.check(hdr(token=pj), "read", t=T0), "lan"))     # project 令牌做不了平台操作
        code = fixtures.add_account("amy", "user", "boss", t=T0)
        amy, _ = U.setup("amy", code, "amy password", "lan", t=T0)
        w = U.check(hdr(cookie=amy), "read", t=T0)
        self.assertEqual(w.scopes, {"read", "project", U.ACCOUNT})
        for need, admin in (("admin", False), ("read", True)):
            with self.assertRaises(U.Denied) as e:
                U.check(hdr(cookie=amy), need, admin=admin, t=T0)
            self.assertEqual(e.exception.code, 403)
        project, _ = U.token_add("amy", "实验", ["project"], t=T0)
        self.assertEqual(U.check(hdr(token=project), "project", t=T0).scopes, {"read", "project"})
        with self.assertRaises(U.Denied) as e:
            U.token_add("amy", "x", ["admin"], t=T0)
        self.assertEqual(e.exception.code, 403)
        me = U.me(w, "lan")
        self.assertEqual((me["admin"], me["ops"], me["write"], me["token_scopes"]), (False, False, True, ["read", "project"]))

    def test_admin_token_expires_in_an_hour(self):
        self.admin()
        tok, v = U.token_add("boss", "临时", ["admin"], t=T0)
        self.assertEqual(v["until"], T0 + U.ADMIN_TOKEN_S)
        U.check(hdr(token=tok), "admin", admin=True, t=T0 + 3599)
        with self.assertRaises(U.Denied) as e:
            U.check(hdr(token=tok), "read", t=T0 + 3601)
        self.assertEqual(e.exception.code, 401)

    def test_admin_token_never_expire_lan_only(self):
        """#1197：管理员仅内网显式传 never_expire=True 可签发无限期 admin 令牌；非 bool 报 400，公网/普通用户报 403，且支持一键吊销。"""
        self.admin()
        code = fixtures.add_account("amy", "user", "boss", t=T0)
        U.setup("amy", code, "amy password", "lan", t=T0)
        for bad in (1, "true", None):
            with self.assertRaises(U.Denied) as e:
                U.token_add("boss", "非法", ["admin"], t=T0, never_expire=bad, lan=True)  # type: ignore[arg-type]
            self.assertEqual(e.exception.code, 400)
        for kw in ({"never_expire": True}, {"never_expire": True, "lan": False}):
            with self.assertRaises(U.Denied) as e:
                U.token_add("boss", "公网永久", ["admin"], t=T0, **kw)
            self.assertEqual(e.exception.code, 403)
            self.assertIn("只允许在内网入口签发", e.exception.msg)
        with self.assertRaises(U.Denied) as e:
            U.token_add("amy", "普通永久", ["admin"], t=T0, never_expire=True, lan=True)
        self.assertEqual(e.exception.code, 403)
        logs = []
        with mock.patch("labmon.users._log", logs.append):
            tok, v = U.token_add("boss", "常用本机", ["admin"], t=T0, never_expire=True, lan=True)
        self.assertIsNone(v["until"])
        self.assertTrue(any("长期有效" in m and tok not in m for m in logs))
        self.assertEqual(U.check(hdr(token=tok), "admin", admin=True, t=T0 + 365 * 86400).name, "boss")
        U.revoke("boss", "boss", ids=[v["id"]], t=T0 + 10)
        with self.assertRaises(U.Denied) as e:
            U.check(hdr(token=tok), "read", t=T0 + 11)
        self.assertEqual(e.exception.code, 401)

    def test_demoted_admin_loses_admin_at_once(self):
        self.admin()
        code = fixtures.add_account("amy", "admin", "boss", t=T0)
        amy, _ = U.setup("amy", code, "amy password", "lan", t=T0)
        tok, _ = U.token_add("amy", "临时", ["admin"], t=T0)
        U.check(hdr(token=tok), "admin", admin=True, t=T0)
        U.set_role("amy", "user", "boss")
        for h in (hdr(token=tok), hdr(cookie=amy)):
            with self.assertRaises(U.Denied) as e:
                U.check(h, "admin", admin=True, t=T0 + 1)
            self.assertEqual(e.exception.code, 403)
        self.assertEqual(U.check(hdr(token=tok), "read", t=T0 + 1).scopes, {"read", "project"})     # 令牌作用域 ∩ 角色

    def test_bad_auth_header_and_missing(self):
        with self.assertRaises(U.Denied) as e:
            U.check({}, "read")
        self.assertEqual(e.exception.code, 401)
        with self.assertRaises(U.Denied) as e:
            U.check({"Authorization": "Basic abc"}, "read")
        self.assertEqual(e.exception.code, 401)


class AdminTest(UsersBase, SmallTest):
    def test_last_admin_cannot_be_demoted(self):
        self.admin()
        with self.assertRaises(U.Denied) as e:
            U.set_role("boss", "user", "boss")
        self.assertEqual(e.exception.code, 409)
        self.assertIn("最后一个管理员", e.exception.msg)
        fixtures.add_account("amy", "admin", "boss", t=T0)
        self.assertEqual(U.set_role("boss", "user", "amy"), "boss 现在是普通用户")
        with self.assertRaises(U.Denied):
            U.set_role("amy", "user", "amy")

    def test_remove(self):
        """删账号（人不再用看板）：连同会话与令牌立即失效；删不了自己，也删不了最后一个管理员（本机命令行同样）。"""
        self.admin()
        fixtures.add_account("amy", "user", "boss", t=T0)
        tok, _ = U.token_add("amy", "读", ["read"], t=T0)
        U.check(hdr(token=tok), "read", t=T0)
        with self.assertRaises(U.Denied) as e:
            U.remove("boss", "boss")
        self.assertEqual(e.exception.code, 409)
        with self.assertRaises(U.Denied) as e:
            U.remove("boss", "本机命令行")
        self.assertIn("最后一个管理员", e.exception.msg)
        self.assertEqual(U.remove("AMY", "boss"), "删了账号 amy，它的会话与令牌都已失效")
        with self.assertRaises(U.Denied):
            U.check(hdr(token=tok), "read", t=T0)
        self.assertEqual([u["name"] for u in U.listing(t=T0)["users"]], ["boss"])
        self.assertFalse([r for r in U._read()["tokens"].values() if r["user"] == "amy"])
        with self.assertRaises(U.Denied) as e:
            U.remove("amy", "boss")
        self.assertEqual(e.exception.code, 404)

    def test_remove_then_same_name_does_not_inherit_person(self):
        """删账号时人员绑定随账号一起删（#19：主机清单的 [fleet.account_people] 不再读，删账号也不再改主机清单）；同名新账号要重新选人。"""
        hosts = self.tmp / "hosts.toml"
        text = '[fleet]\n\n[fleet.account_people]\namy = "AMY"\n'
        hosts.write_text(text)
        self.admin()
        fixtures.add_account("amy", "user", "boss", t=T0, person="Amy")
        U.remove("amy", "boss")
        self.assertEqual(hosts.read_text(), text)
        fixtures.add_account("amy", "user", "boss", t=T0, person="Other")
        self.assertEqual(U.person_of("amy"), ("Other", None))

    def test_first_account_must_be_admin(self):
        with self.assertRaises(U.Denied) as e:
            fixtures.add_account("amy", "user", "本机命令行", t=T0)
        self.assertIn("--admin", e.exception.msg)
        for bad in ("", "1abc", "a b", "张三", "x" * 33):
            with self.assertRaises(U.Denied):
                U.add(bad, "admin", "本机命令行", t=T0, person="boss")
        fixtures.add_account("boss", "admin", "本机命令行", t=T0)
        with self.assertRaises(U.Denied) as e:
            U.add("Boss", "user", "boss", t=T0, person="boss")
        self.assertEqual(e.exception.code, 409)

    def test_revoke_takes_effect_immediately(self):
        sid = self.admin()
        tok, v = U.token_add("boss", "读", ["read"], t=T0)
        tok2, _ = U.token_add("boss", "部署", ["deploy"], t=T0)
        U.check(hdr(token=tok), "read", t=T0)
        self.assertIn("1 个令牌", U.revoke("boss", "boss", ids=[v["id"]], t=T0))
        with self.assertRaises(U.Denied) as e:
            U.check(hdr(token=tok), "read", t=T0)
        self.assertEqual(e.exception.code, 401)
        U.check(hdr(token=tok2), "read", t=T0)
        with self.assertRaises(U.Denied):
            U.revoke("boss", "boss", ids=[v["id"]], t=T0)
        msg = U.revoke("boss", "管理员 amy ", t=T0)
        self.assertIn("1 个会话、1 个令牌", msg)
        for h in (hdr(cookie=sid), hdr(token=tok2)):
            with self.assertRaises(U.Denied):
                U.check(h, "read", t=T0)
        self.assertTrue(any("吊销了账号 boss" in r["msg"] for r in records(cat="config")))

    def test_reset_logs_out_and_new_code(self):
        sid = self.admin()
        fixtures.add_account("amy", "user", "boss", t=T0)
        amy, _ = U.setup("amy", U.reset("amy", "boss", t=T0), "amy password", "lan", t=T0)
        tok, _ = U.token_add("amy", "读", ["read"], t=T0)
        boss_tok, _ = U.token_add("boss", "部署", ["deploy"], t=T0)
        code = U.reset("amy", "boss", t=T0 + 1)
        with self.assertRaises(U.Denied):
            U.check(hdr(cookie=amy), "read", t=T0 + 2)
        with self.assertRaises(U.Denied):
            U.login("amy", "amy password", "lan", t=T0 + 2)
        with self.assertRaises(U.Denied) as e:                             # 令牌一并吊销（#18：口令泄露时重置要把令牌也收回）
            U.check(hdr(token=tok), "read", t=T0 + 2)
        self.assertEqual(e.exception.code, 401)
        U.check(hdr(token=boss_tok), "read", t=T0 + 2)                     # 别人的令牌不动
        self.assertTrue(any("1 个令牌" in r["msg"] for r in records(cat="config") if "重置了账号 amy" in r["msg"]))
        U.setup("amy", code, "new amy pw", "lan", t=T0 + 3)
        tok2, _ = U.token_add("amy", "读", ["read"], t=T0 + 3)
        U.reset("amy", "本机命令行", self_ok=True, keep_tokens=True, t=T0 + 4)   # 本机命令行找回口令：可留着令牌
        U.check(hdr(token=tok2), "read", t=T0 + 5)
        U.setup("amy", U.reset("amy", "boss", t=T0 + 5), "new amy pw", "lan", t=T0 + 6)
        with self.assertRaises(U.Denied) as e:                             # 页面上不能重置自己
            U.reset("boss", "boss", t=T0)
        self.assertEqual(e.exception.code, 409)
        U.reset("boss", "本机命令行", self_ok=True, t=T0)
        with self.assertRaises(U.Denied):
            U.check(hdr(cookie=sid), "read", t=T0)

    def test_session_sliding_renewal(self):
        sid = self.admin()
        w = U.check(hdr(cookie=sid), "read", t=T0 + 60)
        self.assertIsNone(w.cookie)                                        # 一小时内不落盘、不重发
        w = U.check(hdr(cookie=sid), "read", t=T0 + U.TOUCH_S + 1)
        self.assertEqual(w.cookie, sid)
        late = T0 + U.SESSION_S + U.TOUCH_S                                # 续过期：从上次用起再算 30 天
        U.check(hdr(cookie=sid), "read", t=late)
        with self.assertRaises(U.Denied):
            U.check(hdr(cookie=sid), "read", t=late + U.SESSION_S + 1)

    def test_listing_has_no_secrets(self):
        sid = self.admin()
        tok, _ = U.token_add("boss", "部署", ["deploy"], t=T0)
        text = json.dumps(U.listing(t=T0))
        self.assertNotIn(tok, text)
        self.assertNotIn(sid, text)
        L = U.listing(t=T0)
        self.assertEqual([(u["name"], u["role"], u["pw"], len(u["sessions"]), len(u["tokens"])) for u in L["users"]], [("boss", "admin", True, 1, 1)])


class PeopleTest(UsersBase, SmallTest):
    """#19：账号对应的组内人员只认账号库的显式绑定（fleet_person）。项目主人只经 owner_of 判。"""

    def legacy(self, *names, role="user"):
        """直接写几条无 fleet_person 键的账号。"""
        with U._edit() as d:
            for n in names:
                d["users"][n] = {"role": role, "pw": None, "setup": None, "t": T0, "by": "旧版"}

    def test_unbound_account_not_guessed_by_name(self):
        """迁完之后没有绑定的账号（手改过账号库的）不再按同名猜：与组内人员同名也不关联。"""
        from labmon import fleetboot as FB
        self.admin()
        FB.set_person("Amy", create=True, roster_only=True)
        self.legacy("amy")
        self.assertEqual(U.person_of("amy"), (None, None))
        self.assertEqual(U.person_of("boss"), ("boss", None))
        self.assertEqual(U.person_of("nobody"), (None, None))
        self.assertIn("Amy", U.free_people())

    def test_bound_conflict_reported_and_rebindable(self):
        from labmon import fleetboot as FB
        self.admin()
        FB.set_person("Pat", create=True, roster_only=True)
        with U._edit() as d:                                               # 手改出两个账号绑同一人
            d["users"]["x1"] = {"role": "user", "fleet_person": "Pat"}
            d["users"]["x2"] = {"role": "user", "fleet_person": "pat"}
        self.assertIsNone(U.person_of("x1")[0])
        self.assertIn("对应多个账号", U.person_of("x2")[1])
        FB.set_person("Kim", create=True, roster_only=True)
        U.bind_person("x2", "Kim", "本机命令行")
        self.assertEqual((U.person_of("x1"), U.person_of("x2")), (("Pat", None), ("Kim", None)))
        with self.assertRaises(U.ConfigError):
            U.bind_person("x2", "Pat", "本机命令行")                       # 已关联别人的不能改绑

    def test_owner_of_one_rule(self):
        """项目主人只经 owner_of 判（#19）：大小写与账号不同的认作那个账号，账号已删的归管理员；can_write_project、access、need_room、listing 同一结论。"""
        from labmon import projects as PJ
        self.admin()
        fixtures.add_account("amy", "user", "boss", t=T0)
        PJ.put_config("p1", 'id = "p1"\n', owner="AMY")
        PJ.put_config("p2", 'id = "p2"\n', owner="ghost")
        PJ.put_config("p3", 'id = "p3"\n')
        self.assertEqual([U.owner_of(p) for p in ("p1", "p2", "p3", "bad/id")], ["amy", None, None, None])
        amy = U.Ident("amy", "user", frozenset({"read", "project"}), "token", "k")
        self.assertEqual([U.can_write_project(amy, p) for p in ("p1", "p2", "p3")], [True, False, False])
        self.assertEqual(U.access(amy, {}).projects, {"p1"})
        self.assertEqual({u["name"]: u["projects"] for u in U.listing(t=T0)["users"]}, {"boss": [], "amy": ["p1"]})
        with mock.patch.object(U, "USER_PROJECTS", 1), self.assertRaises(U.Denied) as e:
            U.need_room(amy, "p4")
        self.assertIn("1 个", e.exception.msg)

    def test_two_client_versions_on_one_token_do_not_write_every_request(self):
        """读请求不每次写账号库（#19）：同一令牌被两个版本的客户端交替用，版本变化至多每 CLIENT_TOUCH_S 记一次。"""
        from labmon.config import CLIENT_HEADER
        from labmon.state import file_sig
        self.admin()
        tok, _ = U.token_add("boss", "t", ["read"], t=T0)
        a, b = "a" * 40, "b" * 40
        U.ident({**hdr(token=tok), CLIENT_HEADER: a}, t=T0)
        sig = file_sig(U.path())
        for i, v in enumerate((b, a, b, a, b)):
            U.ident({**hdr(token=tok), CLIENT_HEADER: v}, t=T0 + 10 + i)
        self.assertEqual(file_sig(U.path()), sig)
        U.ident({**hdr(token=tok), CLIENT_HEADER: b}, t=T0 + U.CLIENT_TOUCH_S + 1)
        self.assertEqual(next(iter(U._read()["tokens"].values()))["client_commit"], b)


class ViewTest(UsersBase, SmallTest):
    def test_user_view_strips_fleet(self):
        self.admin()
        fixtures.add_account("amy", "user", "boss", t=T0)
        amy = U.Ident("amy", "user", frozenset({"read"}), "session", "k")
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k")
        snap = {"fleet": {"servers": [1]}, "notices": ["x"], "wake": [{"key": "a"}], "hosts": [{"id": "h"}], "hostcheck": {"t": T0},
                "event_cats": [["link", "连接"], ["op", "平台操作"], ["queue", "队列"]],
                "disk": {"df": {"free": 1}, "owners": [{"name": "zz"}], "names": ["zz"], "owners_set": {}, "colors": {"zz": "#000"},
                         "alerts": [{"key": "low"}, {"key": "burst:zz"}, {"key": "over:zz"}]}}
        va = U.view(boss, snap)
        self.assertEqual(va["fleet"], snap["fleet"])
        self.assertEqual(va["notices"], snap["notices"])
        self.assertEqual(va["wake"], snap["wake"])
        self.assertEqual(va["hostcheck"], snap["hostcheck"])
        self.assertNotIn("access", va)
        acc = U.Access({"p"}, {"h"}, {"h"})
        v = U.view(amy, snap, acc)
        self.assertEqual((v["fleet"], v["notices"], v["wake"], v["hosts"]), (None, [], [], [{"id": "h"}]))
        self.assertIsNone(v["hostcheck"])                                  # 看板服务所在机的体检（#166）也只给管理员
        self.assertEqual(v["disk"], {"df": {"free": 1}, "person": "amy", "owners": [], "alerts": [{"key": "low"}]})
        self.assertIsNone(v["pool"])
        self.assertEqual([c[0] for c in v["event_cats"]], ["link", "queue"])
        see = U.visible(amy, acc)
        see_boss = U.visible(boss)
        self.assertIsNotNone(see_boss)
        rows = [{"kind": "host_down", "host": "h"}, {"kind": "fleet_down"}, {"kind": "fleet_renew"}, {"kind": "guard_start"}, {"kind": "borrow"},
                {"kind": "disk"}, {"kind": "account"}, {"kind": "hostcheck"}, {"kind": "config", "who": "zz"}, {"kind": "config"}, {"kind": "config", "host": "h"}, {"kind": "done", "project": "p"}]
        self.assertEqual([r["kind"] for r in rows if see(r)], ["host_down", "config", "done"])
        # 管理员保留全部运维/系统记录，仅过滤非本人项目记录（p 未登记给 boss）
        self.assertEqual([r["kind"] for r in rows if see_boss(r)],
                         ["host_down", "fleet_down", "fleet_renew", "guard_start", "borrow", "disk", "account", "hostcheck", "config", "config", "config"])

    def test_user_view_drops_old_pool_observed(self):
        # #12 删了算力池，但部署前写的 snapshot.json 里还有 pool_observed（各项目的节点观测与尝试回执）；
        # 备用机不重新采集、照读旧快照，普通用户的视图不能把它带出去
        amy = U.Ident("amy", "user", frozenset({"read"}), "session", "k")
        snap = {"hosts": [{"id": "h"}], "pool_observed": {"hosts": {"x": {"tail": "别人的日志"}}}}
        v = U.view(amy, snap, U.Access({"p"}, {"h"}, {"h"}))
        self.assertNotIn("pool_observed", v)

    def test_user_view_is_allowlist(self):
        # #17：普通用户的快照只取列出的字段，新加的字段默认不给；colors 只留自己的项目，server 不给主是谁，disk 不给正在扫的路径、别人的目录
        amy = U.Ident("amy", "user", frozenset({"read"}), "session", "k")
        snap = {"generated": T0, "lan": {"ok": True}, "event_kinds": {"done": "跑完"}, "sched": {"rows": []}, "future_secret": {"x": 1},
                "pool_observed": {"x": 1}, "host_notices": {"h": ["掉线"]}, "cached": True,
                "reports_summary": {"pending": 99, "total": 99},
                "hosts": [{"id": "h", "status": {"running": [{"project": "q", "cmd": "python train.py"}]}}, {"id": "z"}],
                "projects": [{"id": "p"}, {"id": "q"}], "archived": [{"id": "p"}, {"id": "q"}],
                "colors": {"p": "#111", "q": "#222", "某人": "#333"},
                "server": {"role": "standby", "id": "srv-main", "holder": "srv-other", "renew": T0, "until": T0, "bad": None, "home": "/h", "say": "主是 srv-other"},
                "disk": {"root": "/data", "df": {"free": 1}, "eta": 3, "hist": [[T0, 1]], "warn_gb": 9, "at": T0, "units": 4, "pending": 1, "yield": None,
                         "scanner": "z", "now": "/data/别人/私有目录", "colors": {"某人": "#000"}, "unscanned": 5, "new_field": 1,
                         "ours": {"base": "/data/mine", "dirs": [{"u": "/data/mine/a", "name": "a", "b": 1, "p": "p"}, {"u": "/data/mine/b", "name": "b", "b": 2, "p": "q"},
                                                                 {"u": "/data/mine/c", "name": "c", "b": 3, "p": None}],
                                  "projects": {"p": {"b": 1, "jobs": []}, "q": {"b": 2, "jobs": [{"name": "别人的任务"}]}}},
                         "alerts": [{"key": "low"}, {"key": "soon"}, {"key": "burst:zz"}, {"key": "x"}]}}
        v = U.view(amy, snap, U.Access({"p"}, {"h"}, {"h"}))
        self.assertEqual(set(v), {"generated", "lan", "event_kinds", "event_cats", "sched", "target_pause", "announcements", "hosts", "projects", "archived", "regs", "occ",
                                  "colors", "person_colors", "server", "disk", "fleet", "pool", "notices", "wake", "hostcheck", "access",
                                  "ephemeral_ended", "colab_pools", "colab_invitation_count", "reports_summary"})
        self.assertEqual(v["target_pause"], {})
        self.assertNotIn("某人", v["person_colors"])
        self.assertEqual(v["colab_invitation_count"], 0)
        self.assertEqual(v["reports_summary"], {"pending": 0, "total": 0})
        self.assertEqual([p["pool_id"] for p in v["colab_pools"]], ["colab:amy"])
        self.assertEqual(len(v["hosts"]), 1)
        self.assertEqual(v["hosts"][0]["id"], "h")
        self.assertEqual(v["hosts"][0]["status"]["running"], [{
            "other": True, "person": None, "kind": "queue", "project": None, "name": None,
            "gpus": [], "gpu_n": 0, "t0": None, "hold": False, "excl": None, "use": {}, "acct": None, "vrel": None,
        }])
        self.assertNotIn("python train.py", json.dumps(v["hosts"], ensure_ascii=False))
        self.assertEqual(v["colors"], {"p": "#111"})
        self.assertEqual(v["server"], {"role": "standby", "say": U.STANDBY_SAY})
        self.assertEqual(set(v["disk"]), {"root", "df", "eta", "hist", "warn_gb", "at", "units", "pending", "yield", "owners", "ours", "alerts"})
        self.assertEqual(v["disk"]["owners"], [])
        self.assertEqual(v["disk"]["ours"], {"dirs": [snap["disk"]["ours"]["dirs"][0]], "projects": {"p": {"b": 1, "jobs": []}}})   # 按项目的汇总只留自己的（#53）
        self.assertEqual(v["disk"]["alerts"], [{"key": "low"}, {"key": "soon"}])
        self.assertIsNone(v["pool"])
        snap["disk"]["scanner"] = "h"
        self.assertEqual(U.view(amy, snap, U.Access({"p"}, {"h"}, {"h"}))["disk"]["scanner"], "h")   # 扫盘的主机他看得见时才给
        snap["server"] = None
        self.assertIsNone(U.view(amy, snap, U.Access({"p"}, {"h"}, {"h"}))["server"])
        snap["server"] = {"role": "primary", "id": "srv-main", "say": ""}
        self.assertEqual(U.view(amy, snap, U.Access({"p"}, {"h"}, {"h"}))["server"], {"role": "primary", "say": ""})

    def _member_fleet(self):
        return {
            "ops": {"boot": {"srv-b": {"image": "secret-img"}}, "people": {"OTHER": {}}},
            "holders": [{"holder": "OWNER"}, {"holder": "OTHER"}],
            "quota": {"private": 1, "public": 2},
            "interval": 600, "share": {"vram": 0.3}, "names": {"job": "实验"},
            "servers": [
                {
                    "id": "srv-b", "holder": "OWNER", "job": "OWNER", "label": "OWNER", "pool": "pool-public", "public": True,
                    "state": "job", "last": T0 - 60, "lease_end": T0 + 86400, "lease_cut": T0 + 80000,
                    "reserve": {"vram": 2.0}, "using": "VS Code 远程连着",
                    "borrow": {"since": T0 - 3600, "until": T0 + 3600, "by": "ME", "for": ["secret-proj"], "away": T0 + 3600, "returned": None},
                    "lend": {"on": True, "open": True, "lent": False, "say": "入池，全天"},
                    "strip": [["job", 0.0, ["ME"]], ["keepalive", 0.8]],
                    "sample": {
                        "state": "job", "util": 80,
                        "work": [
                            {"kind": "keepalive", "label": "keep_alive.py", "mb": 700, "n": 1, "etime": 100},
                            {"kind": "job", "label": "python secret_train.py", "mb": 20000, "n": 2, "etime": 500,
                             "cwd": "/data/share/other/secret_repo", "chain": ["bash secret.sh"], "args": "--token xyz", "owner": "ME", "pid": 999},
                            {"kind": "job", "label": "owner_tool.py", "mb": 1000, "n": 1, "etime": 50, "owner": "OWNER", "cwd": "/data/share/owner/work"},
                        ],
                    },
                },
                {"id": "srv-other", "holder": "OTHER", "state": "job", "lend": {"on": True, "open": True, "lent": True, "say": "算力池借着"}},
            ],
            "mine": [
                {
                    "id": "srv-mine", "holder": "OWNER", "mine": True, "state": "job",
                    "lend": {"on": True, "open": True, "mine": True, "placed": 1, "say": "入池，全天；跑着池里 1 条清单"},
                    "work": [
                        {"kind": "job", "label": "my_job", "mb": 10000},
                        {"kind": "job", "label": "secret_other_job", "mb": 12000},
                    ],
                    "sample": {"work": [
                        {"kind": "job", "label": "my_job", "mb": 10000, "n": 1, "etime": 100, "cwd": "/data/owner/p1"},
                        {"kind": "job", "label": "secret_other_job", "mb": 12000, "n": 1, "etime": 200, "cwd": "/data/other/p2"},
                    ]},
                },
                {"id": "srv-other-mine", "holder": "OTHER", "mine": True, "state": "job"},
            ],
            "unknown": [
                {"id": "srv-b", "holder": "OWNER", "kind": "unknown", "label": "proc", "mb": 500, "n": 1, "cwd": "/secret/path", "chain": ["secret"]},
                {"id": "srv-other", "holder": "OTHER", "kind": "unknown", "label": "other_proc", "mb": 500, "n": 1},
            ],
        }

    def _member_snapshot(self):
        return {
            "generated": T0,
            "hosts": [
                {"id": "srv-mine", "worker_up": True, "status": {
                    "info": {"gpus": [{"i": 0, "util": 80, "used": 20000, "total": 46068}]},
                    "running": [
                        {"project": "p1", "name": "my_job", "root": "/data/owner/p1", "queue": "jobs/a.txt", "hold": False, "gpus": ["g0"]},
                        {"project": "p2", "name": "secret_other_job", "root": "/data/other/p2", "queue": "jobs/b.txt", "hold": False, "gpus": ["g0"]},
                    ],
                }},
                {"id": "srv-pool", "borrow": {"pool": True}, "worker_up": True, "status": {
                    "info": {"gpus": [{"i": 0, "util": 90, "used": 30000, "total": 46068}, {"i": 1, "util": 0, "used": 0, "total": 46068}]},
                    "running": [{"project": "p2", "name": "other_pool_job", "hold": False, "gpus": ["g0"]}],
                }},
            ],
            "disk": {
                "root": "/data/share", "df": {"total": 1000, "used": 700, "free": 300}, "eta": 10.5, "eta7": 12.0,
                "warn_gb": 30, "soon_days": 3, "burst_gb": 30, "at": T0, "units": 10, "pending": 0,
                "names": ["OWNER", "OTHER"], "owners_set": {"x": "OTHER"}, "now": "/data/share/other/secret",
                "colors": {"OWNER": "#1D9E75", "OTHER": "#D85A30"},
                "owners": [
                    {"name": "OWNER", "public": False, "b": 100, "units": [{"u": "owner/a", "b": 100}]},
                    {"name": "OTHER", "public": False, "b": 200, "units": [{"u": "other/secret", "b": 200}]},
                    {"name": "公共", "public": True, "b": 50, "units": [{"u": "envs", "b": 50}]},
                ],
                "alerts": [
                    {"key": "low", "msg": "总盘剩余不足"},
                    {"key": "burst:OWNER", "msg": "OWNER 涨得快"},
                    {"key": "over:owner", "msg": "owner 超提醒线"},
                    {"key": "burst:OTHER", "msg": "OTHER 涨得快"},
                    {"key": "over:OTHER", "msg": "OTHER 超提醒线"},
                ],
            },
            "fleet": self._member_fleet(),
            "regs": [
                {"host": "pool", "state": "pool", "queues": [{"root": "/data/owner/p1", "jobs": "jobs/a.txt", "project": "p1"}]},
                {"host": "srv-mine", "state": "active", "queues": [
                    {"root": "/data/owner/p1", "jobs": "jobs/a.txt", "project": "p1"},
                    {"root": "/data/other/p2", "jobs": "jobs/b.txt", "project": "p2", "pool": True},
                ]},
            ],
            "pool": {"pools": []},
        }

    def test_user_view_member_disk_self_fleet_and_pool(self):
        """#211：普通用户只看到本人共享盘、自己持有的服务器（借出保留借用人名并脱敏对方进程）和所属算力池聚合概况（非成员为 None）。"""
        from labmon import fleetboot as FB
        self.admin()
        FB.set_person("OWNER", create=True, roster_only=True)
        fixtures.add_account("amy", "user", "boss", t=T0, person="OWNER")
        amy = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "k")
        snap = self._member_snapshot()
        acc = U.Access({"p1"}, {"srv-mine"}, {"srv-mine"})
        v0 = U.view(amy, snap, acc)
        self.assertIsNone(v0["pool"])                                        # PR 1 清理旧借用池后安全降级为 None
        # 共享盘：总盘 + 本人 OWNER + 只读公共分组，屏蔽他人、names/owners_set/now
        self.assertEqual([o["name"] for o in v0["disk"]["owners"]], ["OWNER", "公共"])
        self.assertEqual(v0["disk"]["colors"], {"OWNER": "#139C6E"})
        self.assertEqual([a["key"] for a in v0["disk"]["alerts"]], ["low", "burst:OWNER", "over:owner"])
        for forbidden in ("names", "owners_set", "now"):
            self.assertNotIn(forbidden, v0["disk"])
        # 本人服务器：仅 OWNER 持有的 srv-b 与 srv-mine，屏蔽 ops/holders/quota/他人服务器与旧 lend
        fl = v0["fleet"]
        self.assertEqual((fl["scope"], fl["ops"], fl["holders"], fl["quota"]), ("self", None, [], None))
        self.assertEqual([s["id"] for s in fl["servers"]], ["srv-b"])
        self.assertEqual([s["id"] for s in fl["mine"]], ["srv-mine"])
        sb = fl["servers"][0]
        self.assertEqual(sb["borrow"], {"since": T0 - 3600, "until": T0 + 3600, "by": "ME", "returned": None})
        for forbidden in ("reserve", "using", "lease_cut", "lend"):
            self.assertNotIn(forbidden, sb)
        self.assertEqual([w["label"] for w in sb["sample"]["work"]], ["keep_alive.py", "借用方任务", "owner_tool.py"])
        self.assertNotIn("secret_train.py", json.dumps(sb, ensure_ascii=False))
        self.assertNotIn("secret_repo", json.dumps(sb, ensure_ascii=False))
        self.assertEqual(fl["unknown"], [{"id": "srv-b", "holder": "OWNER", "kind": "unknown", "label": "proc", "mb": 500, "n": 1}])
        # 自用主机跑他人任务：脱敏他人项目名与 cwd
        sm = fl["mine"][0]
        self.assertEqual([w["label"] for w in sm["work"]], ["my_job", "他人任务"])
        self.assertEqual([w["label"] for w in sm["sample"]["work"]], ["my_job", "他人任务"])
        self.assertNotIn("secret_other_job", json.dumps(sm, ensure_ascii=False))
        self.assertNotIn("lend", sm)

    def test_user_view_isolates_sched_and_host_share(self):
        """#441/#442：普通用户的 sched.projects 仅保留本人项目，附纯匿名活跃人数 people_n；可见主机 status.share 仅留本人项目 + 匿名分母 use_total。"""
        amy = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "k")
        carol = U.Ident("carol", "user", frozenset({"read"}), "session", "k")
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k")
        snap = {
            "generated": T0,
            "hosts": [{
                "id": "srv-a",
                "status": {
                    "running": [{"project": "p1", "name": "j1"}],
                    "share": {"use": {"p1": 6.0, "secret-other": 14.0}, "weight": {"p1": 1, "secret-other": 3},
                              "run": [["p1", 1.0], ["secret-other", 2.0]], "wait_cap_min": 30, "half_life_h": 24},
                },
            }],
            "sched": {
                "cap_min": 30.0, "hl_h": 24.0, "use_sum": 20.0,
                "projects": [
                    {"id": "p1", "person": "AMY", "pk": "pk-amy", "puse": 6.0, "w": 1, "use": 6.0,
                     "cards": 1.0, "queued": 1, "waiting": 0, "wait_avg": 5.0, "wait_n": 1, "focus": None, "paused": None},
                    {"id": "secret-other", "person": "BOB", "pk": "pk-bob", "puse": 14.0, "w": 3, "use": 14.0,
                     "cards": 2.0, "queued": 3, "waiting": 1, "wait_avg": 12.0, "wait_n": 2,
                     "focus": {"until": None, "hosts": None}, "paused": {"until": None, "hosts": None, "by": "boss"}},
                    {"id": "idle-third", "person": "DAVE", "pk": "pk-dave", "puse": 0.0, "w": 1, "use": 0.0,
                     "cards": 0, "queued": 0, "waiting": 0, "wait_avg": None, "wait_n": 0, "focus": None, "paused": None},
                    {"id": "unlisted-proj", "person": None, "pk": None, "puse": 0.0, "w": 1, "use": 0.0,
                     "cards": 0, "queued": 0, "waiting": 1, "wait_avg": None, "wait_n": 0, "focus": None, "paused": None},
                ],
            },
        }
        # #550：管理员在公平份额表与公共主机 status.share 中看到各人各项目细节，同时保留 people_n=3
        va = U.view(boss, snap)
        self.assertEqual([p["id"] for p in va["sched"]["projects"]], ["p1", "secret-other", "idle-third", "unlisted-proj"])
        self.assertEqual(va["sched"]["people_n"], 3)
        self.assertIn("secret-other", va["hosts"][0]["status"]["share"]["use"])
        self.assertIn("proj_meta", va)
        self.assertEqual(va["proj_meta"]["secret-other"]["person"], "BOB")

        # 有项目的普通用户：仅留本人项目，绝不含他人项目 ID/状态；people_n = 3（pk-amy, pk-bob, None；idle-third 不活跃不计入）
        vu = U.view(amy, snap, U.Access({"p1"}, {"srv-a"}, {"srv-a"}))
        self.assertEqual([p["id"] for p in vu["sched"]["projects"]], ["p1"])
        self.assertEqual(vu["sched"]["people_n"], 3)
        self.assertEqual(vu["sched"]["use_sum"], 20.0)
        sched_json = json.dumps(vu["sched"], ensure_ascii=False)
        for leaked in ("secret-other", "idle-third", "unlisted-proj", "BOB", "pk-bob", "DAVE"):
            self.assertNotIn(leaked, sched_json)
        # 可见主机的 status.share 仅留本人项目与匿名汇总分母，绝不泄露全集群他人项目名
        self.assertEqual(vu["hosts"][0]["status"]["share"], {
            "wait_cap_min": 30, "half_life_h": 24,
            "weight": {"p1": 1}, "use": {"p1": 6.0}, "use_total": 20.0, "run": [["p1", 1.0]],
        })
        self.assertNotIn("secret-other", json.dumps(vu["hosts"], ensure_ascii=False))

        # 名下无任何项目的普通用户：projects 为空，people_n 仍为纯匿名数字 3，绝不泄露任何他人项目
        ve = U.view(carol, snap, U.Access(set(), set(), set()))
        self.assertEqual(ve["sched"]["projects"], [])
        self.assertEqual(ve["sched"]["people_n"], 3)
        self.assertNotIn("secret-other", json.dumps(ve, ensure_ascii=False))

    def _weighted_snapshot(self):
        return {
            "generated": T0,
            "hosts": [{
                "id": "srv-a",
                "status": {
                    "running": [{"project": "p1", "name": "j1"}],
                    "share": {"use": {"p1": 6.0, "secret-other": 14.0}, "weight": {"p1": 1, "secret-other": 3},
                              "person_weight": {"pk-amy": 2.0, "pk-bob": 1.0},
                              "run": [["p1", 1.0], ["secret-other", 2.0]], "wait_cap_min": 30, "half_life_h": 24},
                },
            }],
            "sched": {
                "cap_min": 30.0, "hl_h": 24.0, "use_sum": 20.0,
                "projects": [
                    {"id": "p1", "person": "AMY", "pk": "pk-amy", "puse": 6.0, "pw": 2, "w": 1, "use": 6.0,
                     "cards": 1.0, "queued": 0, "waiting": 0, "wait_avg": None, "wait_n": 0, "focus": None, "paused": None},
                    {"id": "secret-other", "person": "BOB", "pk": "pk-bob", "puse": 14.0, "pw": 1, "w": 1, "use": 14.0,
                     "cards": 1.0, "queued": 0, "waiting": 0, "wait_avg": None, "wait_n": 0, "focus": None, "paused": None},
                ],
            },
            "pool": {
                "pools": [{
                    "id": "a100", "host_id": "pool:a100", "label": "A100 池", "exclusive": True,
                    "members": ["amy", "bob"],
                    "member_weights": {"amy": 2},
                    "shares": [
                        {"user": "amy", "name": "AMY", "weight": 2, "pct": 66.7, "admin": False},
                        {"user": "bob", "name": "BOB", "weight": 1, "pct": 33.3, "admin": False},
                    ],
                    "hosts": [{"id": "srv-a", "online": True, "gpus": 4, "free_gpus": 2}],
                    "online": 1, "total": 1, "gpus": 4, "free_gpus": 2, "running": 2, "queued": 0,
                    "queue": {"lists": 2, "claims": {"srv-a": 2}, "backlog": 1},
                }],
            },
        }

    def test_share_group_views_in_both_orders(self):
        from labmon import config as CF
        member = U.Ident("member", "user", frozenset({"read"}), "session", "k")
        admin = U.Ident("manager", "admin", U.ROLE_SCOPES["admin"], "session", "k")
        pm = {p: dict(id=p, host_id="pool:" + p, hosts=[h], active_hosts=[h], members=members, share_group="group_private")
              for p, h, members in (("pa", "h1", ["member"]), ("pb", "h2", ["another"]))}
        share = dict(pool="pa", fair_scope=dict(pools=list(pm), hosts={"pb": ["h2"]}), local_use={"q": 2},
                     run=[["p", 1, 1, 2, [], 0, 1, 0, True, "private_key", "pa"]])
        snap = dict(generated=T0, hosts=[dict(id="h1", status=dict(share=share, running=[]))],
                    pool=dict(pools=[dict(pm["pa"], share_pools=list(pm), share_pool_count=2,
                                         share_state="active", hosts=[dict(id="h1")])]))
        original = copy.deepcopy(snap)
        with mock.patch.object(CF, "pools", return_value=pm):
            for order in ((admin, member), (member, admin)):
                for who in order:
                    view = U.view(who, snap, U.Access({"p"}, {"h1"}, {"h1"}))
                    row = view["pool"]["pools"][0]
                    if who is admin:
                        self.assertEqual(row["share_pools"], ["pa", "pb"])
                    else:
                        self.assertEqual(row["share_pools"], ["pa"])
                        self.assertEqual(row["share_pool_count"], 2)
                        for key in ("group_private", "private_key", "fair_scope", "local_use", '"pb"', '"h2"'):
                            self.assertNotIn(key, json.dumps(view))
                    self.assertEqual(snap, original)

    def test_user_view_weighted_sched_and_pool_shares_readonly(self):
        """#455：普通用户调度卡带匿名总权重分母 people_w 且不泄露他人；本池成员只读可见本池权重分布 shares/member_weights，非成员不可见。"""
        from labmon import config as CF
        amy = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "k")
        carol = U.Ident("carol", "user", frozenset({"read"}), "session", "k")
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k")
        snap = self._weighted_snapshot()
        pm = {"a100": {"id": "a100", "host_id": "pool:a100", "label": "A100 池", "hosts": ["srv-a"], "active_hosts": ["srv-a"],
                       "members": ["amy", "bob"], "member_weights": {"amy": 2}, "exclusive": True, "worker_home": "/data/labmon"}}
        with mock.patch.object(CF, "pools", return_value=pm):
            va = U.view(boss, snap)
            vu = U.view(amy, snap, U.Access({"p1"}, {"srv-a"}, {"srv-a"}))
            vc = U.view(carol, snap, U.Access(set(), set(), set()))
        # 1. #550：管理员保留完整池管理（members/member_weights/shares/共享队列统计），并在 sched 中看到各人项目
        self.assertEqual(va["pool"]["pools"][0]["member_weights"], {"amy": 2})
        self.assertEqual(va["pool"]["pools"][0]["members"], ["amy", "bob"])
        self.assertEqual(va["pool"]["pools"][0]["queue"]["lists"], 2)
        self.assertEqual(va["sched"]["people_w"], 3.0)
        self.assertEqual([p["id"] for p in va["sched"]["projects"]], ["p1", "secret-other"])
        self.assertIn("proj_meta", va)
        self.assertNotIn("proj_meta", vu)
        self.assertNotIn("proj_meta", vc)
        # 2. 本池普通成员 amy：调度卡带纯匿名 people_w=3.0、绝不含他人项目；主机 status.share 剥离 person_weight；
        #    #1120/#1130 老快照缺 user_stats 时不伪造 user_stats / idle_other_count / my_stat，并彻底剥离 members / shares / member_weights
        self.assertEqual([p["id"] for p in vu["sched"]["projects"]], ["p1"])
        self.assertEqual((vu["sched"]["people_n"], vu["sched"]["people_w"]), (2, 3.0))
        self.assertNotIn("secret-other", json.dumps(vu["sched"], ensure_ascii=False))
        self.assertNotIn("person_weight", vu["hosts"][0]["status"]["share"])
        for hidden_k in ("members", "shares", "member_weights", "user_stats", "idle_other_count", "my_stat"):
            self.assertNotIn(hidden_k, vu["pool"]["pools"][0])
        self.assertEqual(vu["pool"]["pools"][0]["queue"], {"lists": 2, "claims": {"srv-a": 2}, "backlog": 1})
        self.assertNotIn("secret-other", json.dumps(vu["pool"], ensure_ascii=False))
        self.assertNotIn("bob", json.dumps(vu["pool"], ensure_ascii=False).lower())
        # 3. 非池成员 carol：pool 严格为 None，彻底不可见池权重与成员
        self.assertIsNone(vc["pool"])
        self.assertEqual(vc["sched"]["people_w"], 3.0)
        self.assertNotIn("a100", json.dumps(vc, ensure_ascii=False))

    def test_clean_sched_contended_people_anonymized_and_solo_excluded(self):
        """#832：_clean_sched 下发纯匿名竞争期活跃人数 cpeople_n 与总权重 cpeople_w，排除纯独用人员且不泄露他人身份。"""
        amy = U.Ident("amy", "user", frozenset({"read", "write"}), "session", "s1")
        boss = U.Ident("boss", "admin", frozenset({"read", "write", "admin"}), "session", "s0")
        sc = {
            "cap_min": 30.0, "hl_h": 24.0, "use_sum": 154.0, "cuse_sum": 4.0, "contended": False, "pool_only": True,
            "projects": [
                {"id": "p-amy", "person": "AMY", "pk": "pk-amy", "puse": 2.0, "pw": 2, "w": 1, "use": 102.0, "cards": 0, "queued": 0, "waiting": 0},
                {"id": "p-bob", "person": "BOB", "pk": "pk-bob", "puse": 2.0, "pw": 1, "w": 1, "use": 2.0, "cards": 0, "queued": 0, "waiting": 0},
                {"id": "p-solo", "person": "CAROL", "pk": "pk-carol", "puse": 0.0, "pw": 3, "w": 1, "use": 50.0, "cards": 0, "queued": 0, "waiting": 0},
                {"id": "p-dave", "person": "DAVE", "pk": "pk-dave", "puse": 0.0, "pw": 1.5, "w": 1, "use": 0.0, "cards": 0, "queued": 1, "waiting": 1},
            ],
        }
        snap = {"generated": 1000.0, "hosts": [], "projects": [], "sched": sc}
        # 1. 非竞争态（contended=False）：仅 AMY/BOB 有竞争期用量（puse > 0.005），CAROL(独用) 与 DAVE(puse=0) 不计入 cpeople
        vu = U.view(amy, snap, U.Access({"p-amy"}, set(), set()))
        va = U.view(boss, snap)
        self.assertEqual((vu["sched"]["people_n"], vu["sched"]["people_w"]), (4, 7.5))
        self.assertEqual((vu["sched"]["cpeople_n"], vu["sched"]["cpeople_w"]), (2, 3.0))
        self.assertEqual((va["sched"]["cpeople_n"], va["sched"]["cpeople_w"]), (2, 3.0))
        self.assertEqual([p["id"] for p in vu["sched"]["projects"]], ["p-amy"])
        dumped = json.dumps(vu["sched"], ensure_ascii=False)
        for secret in ("p-bob", "p-solo", "p-dave", "BOB", "CAROL", "DAVE"):
            self.assertNotIn(secret, dumped)
        # 2. 竞争态（contended=True）：正在排队的 DAVE 同步计入竞争期分母（2 + 1 + 1.5 = 4.5），仅曾独用未在跑/排队的 CAROL 仍不计入
        sc_cont = {**sc, "contended": True}
        vu_cont = U.view(amy, {**snap, "sched": sc_cont}, U.Access({"p-amy"}, set(), set()))
        self.assertEqual((vu_cont["sched"]["cpeople_n"], vu_cont["sched"]["cpeople_w"]), (3, 4.5))
        # 3. 无人有竞争期用量且非竞争态：cpeople_n = 0, cpeople_w = 0.0
        sc_zero = {
            "cap_min": 30.0, "hl_h": 24.0, "use_sum": 50.0, "cuse_sum": 0.0, "contended": False, "pool_only": True,
            "projects": [{"id": "p-amy", "person": "AMY", "pk": "pk-amy", "puse": 0.0, "pw": 2, "w": 1, "use": 50.0, "cards": 1, "queued": 0, "waiting": 0}],
        }
        vu_zero = U.view(amy, {**snap, "sched": sc_zero}, U.Access({"p-amy"}, set(), set()))
        self.assertEqual((vu_zero["sched"]["cpeople_n"], vu_zero["sched"]["cpeople_w"]), (0, 0.0))

    def test_clean_sched_totals_codex_p1_and_mixed_host_isolation(self):
        """#1131：真实 DB.project_usage_totals_pair + users.view 验证历史私有机迁公零泄露、混合主机精准合并可见主机且剥离 totals_by_host。"""
        now = 1795140000.0
        boss = U.Ident("boss", "admin", frozenset({"read", "write", "admin"}), "session", "s0")
        amy = U.Ident("amy", "user", frozenset({"read", "write"}), "session", "s1")
        # 1) p-migrated 曾在私有机 h-priv 跑过 9 卡·时 RTX4090，后已从快照 done/occ/regs 完全消失，仅在公共机活跃；
        # 2) p-mix 在 h-pub 跑 1 卡·时 A6000 + 在 h-priv 跑 9 卡·时 RTX4090；
        # 3) p-boss 为管理员本人项目（含自用机/历史累计）。
        with mock.patch("labmon.lease.primary", return_value=True):
            DB.keep_usage("h-priv", [
                {"s": now - 7200, "t": now - 3600, "n": "m1", "p": "p-migrated", "root": "/r", "queue": "q", "st": "done", "min": 60.0, "cards": 9.0, "gpu": "RTX 4090", "cpu_s": 36000.0},
                {"s": now - 7200, "t": now - 3600, "n": "x1", "p": "p-mix", "root": "/r", "queue": "q", "st": "done", "min": 60.0, "cards": 9.0, "gpu": "RTX 4090", "cpu_s": 36000.0},
            ], t=now, keep_s=30 * 86400)
            DB.keep_usage("h-pub", [
                {"s": now - 7200, "t": now - 3600, "n": "x2", "p": "p-mix", "root": "/r", "queue": "q", "st": "done", "min": 60.0, "cards": 1.0, "gpu": "A6000", "cpu_s": 3600.0},
                {"s": now - 7200, "t": now - 3600, "n": "b1", "p": "p-boss", "root": "/r", "queue": "q", "st": "done", "min": 60.0, "cards": 2.0, "gpu": "A100", "cpu_s": 7200.0},
            ], t=now, keep_s=30 * 86400)
        tot_all, tot_bh = DB.project_usage_totals_pair(projects=["p-boss", "p-migrated", "p-mix"])
        h_pub = {"id": "h-pub", "pool_id": "p1", "status": {"running": [{"project": "p-migrated", "name": "pub_j"}]}}
        h_priv = {"id": "h-priv", "status": {"running": []}}
        hcfg = [{"id": "h-pub", "worker_home": "/w"}, {"id": "h-priv", "owner": "amy", "worker_home": "/p"}]
        sc = {
            "cap_min": 30.0, "hl_h": 24.0, "use_sum": 10.0, "cuse_sum": 10.0, "contended": True, "pool_only": False,
            "projects": [
                {"id": "p-boss", "person": "BOSS", "pk": "k0", "puse": 2.0, "pw": 1, "w": 1, "use": 2.0, "cards": 0, "queued": 0, "waiting": 0,
                 "totals": tot_all["p-boss"], "totals_by_host": tot_bh["p-boss"]},
                {"id": "p-migrated", "person": "AMY", "pk": "k1", "puse": 4.0, "pw": 1, "w": 1, "use": 4.0, "cards": 1, "queued": 0, "waiting": 0,
                 "totals": tot_all["p-migrated"], "totals_by_host": tot_bh["p-migrated"]},
                {"id": "p-mix", "person": "AMY", "pk": "k1", "puse": 4.0, "pw": 1, "w": 1, "use": 4.0, "cards": 0, "queued": 0, "waiting": 0,
                 "totals": tot_all["p-mix"], "totals_by_host": {**tot_bh["p-mix"], "": {"gpu_h": 50.0, "cpu_h": 100.0, "jobs": 5}}},
            ],
        }
        snap = {"generated": now, "hosts": [h_pub, h_priv], "sched": sc,
                "projects": [{"id": pid, "owner": "boss" if pid == "p-boss" else "amy", "totals": tot_all[pid]} for pid in ("p-boss", "p-migrated", "p-mix")]}
        owners = {"p-boss": "boss", "p-migrated": "amy", "p-mix": "amy"}
        with mock.patch.object(U, "user_hosts", return_value=hcfg), \
                mock.patch.object(U, "owner_of", side_effect=lambda p, *_: owners.get(p)), \
                mock.patch.object(U, "admin_projects", return_value={"p-boss"}):
            va = U.view(boss, snap)
            vu = U.view(amy, snap, U.Access({"p-migrated", "p-mix"}, {"h-pub", "h-priv"}, {"h-pub", "h-priv"}))
        adm_by = {p["id"]: p for p in va["sched"]["projects"]}
        self.assertEqual(adm_by["p-boss"]["totals"]["gpu_h"], 2.0)
        self.assertNotIn("totals", adm_by["p-migrated"], "历史私有机任务迁公后公共机为 0 时绝不泄露旧私有机用量")
        self.assertEqual(adm_by["p-mix"]["totals"]["gpu_h"], 1.0)
        self.assertEqual(adm_by["p-mix"]["totals"]["by_gpu"], [{"gpu": "A6000", "gpu_h": 1.0}])
        self.assertNotIn("RTX 4090", json.dumps(va["sched"], ensure_ascii=False))
        self.assertNotIn("totals_by_host", json.dumps(va["sched"], ensure_ascii=False))
        self.assertNotIn("totals_by_host", json.dumps(vu["sched"], ensure_ascii=False))
        usr_by = {p["id"]: p for p in vu["sched"]["projects"]}
        self.assertEqual((usr_by["p-mix"]["totals"]["gpu_h"], set(usr_by)), (10.0, {"p-migrated", "p-mix"}))

    def test_clean_sched_totals_malformed_and_fallback_guards(self):
        """#1131 P2-2：本人行非法 totals 回退/剥离脏引用、by_gpu 过滤深拷；非本人行无 totals_by_host 绝不回退全量 totals。"""
        boss = U.Ident("boss", "admin", frozenset({"read", "write", "admin"}), "session", "s0")
        t_ok = {"gpu_h": 24.0, "cpu_h": 80.0, "jobs": 6, "by_gpu": [{"gpu": "A100", "gpu_h": 24.0}]}
        bad_list: list = []
        bad_by_gpu: list = [[], {"gpu": {"toString": 0}, "gpu_h": 3.0}, {"gpu": "L40", "gpu_h": 5.0}]
        h_pub = {"id": "h-pub", "status": {"running": [{"project": "p-other", "name": "j1"}]}}
        hcfg = [{"id": "h-pub", "worker_home": "/w"}]
        sc = {
            "cap_min": 30.0, "hl_h": 24.0, "use_sum": 6.0, "cuse_sum": 6.0, "contended": False, "pool_only": False,
            "projects": [
                {"id": "p-boss-fb", "person": "BOSS", "pk": "k0", "puse": 1.0, "pw": 1, "w": 1, "use": 1.0, "cards": 0, "queued": 0, "waiting": 0, "totals": {}},
                {"id": "p-boss-bad", "person": "BOSS", "pk": "k0", "puse": 1.0, "pw": 1, "w": 1, "use": 1.0, "cards": 0, "queued": 0, "waiting": 0, "totals": bad_list},
                {"id": "p-boss-bg", "person": "BOSS", "pk": "k0", "puse": 1.0, "pw": 1, "w": 1, "use": 1.0, "cards": 0, "queued": 0, "waiting": 0,
                 "totals": {"gpu_h": 5.0, "cpu_h": 10.0, "jobs": 1, "by_gpu": bad_by_gpu}},
                {"id": "p-other", "person": "AMY", "pk": "k1", "puse": 3.0, "pw": 1, "w": 1, "use": 3.0, "cards": 1, "queued": 0, "waiting": 0, "totals": t_ok},
            ],
        }
        snap = {
            "generated": 1000.0, "hosts": [h_pub], "sched": sc,
            "projects": [
                {"id": "p-boss-fb", "owner": "boss", "totals": t_ok},
                {"id": "p-boss-bad", "owner": "boss", "totals": []},
                {"id": "p-other", "owner": "amy", "totals": t_ok},
            ],
        }
        owners = {"p-boss-fb": "boss", "p-boss-bad": "boss", "p-boss-bg": "boss", "p-other": "amy"}
        with mock.patch.object(U, "user_hosts", return_value=hcfg), \
                mock.patch.object(U, "owner_of", side_effect=lambda p, *_: owners.get(p)), \
                mock.patch.object(U, "admin_projects", return_value={"p-boss-fb", "p-boss-bad", "p-boss-bg"}):
            va = U.view(boss, snap)
        adm = {p["id"]: p for p in va["sched"]["projects"]}
        self.assertEqual(adm["p-boss-fb"]["totals"], t_ok)
        self.assertNotIn("totals", adm["p-boss-bad"])
        self.assertNotIn("totals", adm["p-other"], "非本人项目无 totals_by_host 时绝不回退全量 totals 或 snap.projects")
        self.assertEqual(adm["p-boss-bg"]["totals"]["by_gpu"], [{"gpu": "L40", "gpu_h": 5.0}])
        self.assertIsNot(adm["p-boss-bg"]["totals"]["by_gpu"], bad_by_gpu)
        # 简化分支（无 detail_hosts）：剥离非本人 totals 与所有 totals_by_host
        plain = U._clean_sched(sc, {"p-boss-fb"}, keep_others=True)
        plain_by = {p["id"]: p for p in plain["projects"]}
        self.assertNotIn("totals", plain_by["p-other"])

    def _shared_jobs(self):
        return {
            "t": T0,
            "info": {"gpus": [{"i": 0, "uuid": "G0", "used": 20000, "total": 46068},
                              {"i": 1, "uuid": "G1", "used": 15000, "total": 46068}]},
            "running": [
                {"project": "my-proj", "name": "my_run", "pid": 1001, "gpus": ["G0"], "t0": T0 - 100,
                 "root": "/data/amy/my-proj", "queue": "jobs/a.txt", "cmd": "python my_train.py",
                 "log": "logs/my_run.log", "tail": ["step 10"], "link": "my-proj",
                 "use": {"vram": 8000, "ram": 4.0, "cores": 2.0, "with_gpu": ["secret_train_job", "GPU 保活"],
                         "with_host": ["secret_train_job"]},
                 "acct": {"ram": 6.0, "vram": 10000, "cpu": 4.0}},
                {"project": "secret-proj", "name": "secret_train_job", "pid": 2002, "gpus": ["G0", "G1"], "t0": T0 - 200,
                 "root": "/data/bob/secret-proj", "queue": "jobs/b.txt", "cmd": "python secret_train.py --key xyz",
                 "log": "logs/secret.log", "tail": ["secret_loss=0.1"], "link": "secret-proj",
                 "tag": "secret-tag", "stop": "term", "excl": "gpu", "est_min": 60,
                 "use": {"vram": 16000, "vram_peak": 18000, "ram": 12.0, "ram_peak": 14.0, "cores": 4.0,
                         "with_gpu": ["my_run"], "with_host": ["my_run"]},
                 "acct": {"ram": 16.0, "vram": 20000, "cpu": 4.0}},
                {"project": "secret-proj", "name": "hold_secret", "pid": 2003, "gpus": [], "t0": T0 - 50,
                 "cmd": "sleep 3600", "root": "/data/bob/secret-proj"},
            ],
            "external": [
                {"project": "secret-proj", "name": "secret_ext_job", "pid": 2004, "gpus": ["G1"], "t0": T0 - 80,
                 "root": "/data/bob/secret-proj", "queue": "old.txt", "cmd": "bash secret_ext.sh",
                 "log": "secret_ext.log", "tail": ["ext secret"], "link": "secret-proj",
                 "use": {"vram": 4000, "ram": 2.0, "cores": 1.0}},
            ],
            "waiting": [
                {"project": "my-proj", "name": "my_wait", "root": "/data/amy/my-proj", "queue": "jobs/a.txt",
                 "why": "显存不够", "since": T0 - 60,
                 "pos": {"n": 2, "ratio": 1.2, "barrier": False, "behind": ["secret-proj", "secret_wait_job"]}},
                {"project": "secret-proj", "name": "secret_wait_job", "root": "/data/bob/secret-proj", "queue": "jobs/b.txt",
                 "why": "等 secret-proj/prev_secret", "since": T0 - 300,
                 "pos": {"n": 1, "ratio": 0.5, "barrier": True}},
            ],
        }

    def _shared_queues(self):
        from labmon.worker.queue import qslug
        own_qkey = qslug("/data/amy/my-proj", "jobs/a.txt")
        oth_qkey = qslug("/data/bob/secret-proj", "jobs/b.txt")
        return {
            "queues": [
                {"project": "my-proj", "root": "/data/amy/my-proj", "jobs": "jobs/a.txt", "empty": False},
                {"project": "secret-proj", "root": "/data/bob/secret-proj", "jobs": "jobs/b.txt", "empty": False},
            ],
            "todo": [
                {"project": "my-proj", "root": "/data/amy/my-proj", "queue": "jobs/a.txt", "jobs": ["my_run", "my_wait"]},
                {"project": "secret-proj", "root": "/data/bob/secret-proj", "queue": "jobs/b.txt",
                 "jobs": ["secret_train_job", "secret_wait_job", "secret_q2"]},
            ],
            "plan": {"t": T0, "lanes": [
                {"project": "my-proj", "root": "/data/amy/my-proj", "queue": "jobs/a.txt",
                 "jobs": [{"name": "my_wait", "t0": T0 + 100, "t1": T0 + 500, "gpus": [0],
                           "after": [["secret-proj", "secret_train_job"], ["my-proj", "my_run"]]}]},
                {"project": "secret-proj", "root": "/data/bob/secret-proj", "queue": "jobs/b.txt",
                 "jobs": [{"name": "secret_wait_job", "t0": T0 + 200, "t1": T0 + 900, "gpus": [1]}]},
            ]},
            "voided": [
                {"project": "my-proj", "name": "my_void", "why": "打扰", "t": T0 - 10},
                {"project": "secret-proj", "name": "secret_void", "why": "打扰", "t": T0 - 10},
            ],
            # 算力池共享清单（#581）：每项带项目名与清单路径，普通用户只留本人项目的
            "shared_lists": [
                {"root": "/data/amy/my-proj", "jobs": "jobs/s.txt", "project": "my-proj", "pool": "gpu", "par": 2, "next": T0, "fc": True},
                {"root": "/data/bob/secret-proj", "jobs": "jobs/secret_shared.txt", "project": "secret-proj", "pool": "gpu", "par": 1},
            ],
            "dep_miss": [["my-proj", "my_dep", int(T0)], ["secret-proj", "secret_dep", int(T0)]],
            "offers": [
                {"project": "my-proj", "jobs": ["my_wait"]},
                {"project": "secret-proj", "jobs": ["secret_wait_job"]},
            ],
            "reg_idle": {
                own_qkey: {"since": int(T0 - 60), "sleep": False},
                oth_qkey: {"since": int(T0 - 120), "sleep": True},
            },
            "throttle": {
                "thr": 35.0, "for": 600, "alert": True, "other": 0.2,
                "over": [
                    {"project": "my-proj", "name": "my_run", "cores": 5.0, "give": 4},
                    {"project": "secret-proj", "name": "secret_train_job", "cores": 8.0, "give": 4},
                ],
            },
            "overrides": [
                {"kind": "drain", "target": "shared-1", "by": "boss"},
                {"kind": "pause", "target": "my-proj", "by": "amy"},
                {"kind": "pause", "target": "secret-proj", "by": "bob"},
                {"kind": "focus", "target": "secret-proj", "by": "boss"},
                {"kind": "guest", "target": "my-proj,secret-proj", "by": "boss"},
            ],
            "local": {"t": T0, "jobs": [
                {"project": "my-proj", "job": "my_wait", "files": ["/tmp/my.bin"], "bytes": 100, "heal": True},
                {"project": "secret-proj", "job": "secret_wait_job", "files": ["/tmp/secret_weights.pt"], "bytes": 999, "heal": False},
            ]},
        }

    def _shared_resources(self):
        return {
            "share": {
                "wait_cap_min": 30, "half_life_h": 24,
                "weight": {"my-proj": 1.0, "secret-proj": 2.0, "third-proj": 1.5},
                "use": {"my-proj": 10.5, "secret-proj": 20.0, "third-proj": 5.5},
                "run": {"my-proj": 1.0, "secret-proj": 2.0},
            },
            "storage": {
                "t": T0, "own": 1024,
                "local": {"my-proj": {"cache": 10, "scratch": 5}, "secret-proj": {"cache": 99, "scratch": 88}},
                "projects": {"/data/amy/my-proj": "my-proj", "/data/bob/secret-proj": "secret-proj"},
                "work": {"root": "/work", "t": T0, "b": 500, "pending": 0, "common": {"datasets": {"b": 50}},
                         "projects": {"my-proj": {"b": 100}, "secret-proj": {"b": 300}}},
                "wrote": {"since": T0 - 3600, "b": 8000, "n": 10, "pending": 0, "t": T0,
                          "top": [["/tmp/bob_secret_cache", 6000, T0 - 120]], "more": [1, 2000]},
            },
            "disk": {"root": "/data", "units": 10, "pending": 1, "now": "/data/bob/secret-proj/checkpoints"},
            "gpu_procs": [
                {"uuid": "G0", "mb": 500, "owner": "keepalive", "hpid": 100, "pid": 10, "t0": T0 - 1000},
                {"uuid": "G0", "mb": 8000, "owner": "job", "project": "my-proj", "job": "my_run", "hpid": 10010, "pid": 1001, "comm": "python"},
                {"uuid": "G0", "mb": 9000, "owner": "job", "project": "secret-proj", "job": "secret_train_job", "hpid": 20020, "pid": 2002, "comm": "secret_bin"},
                {"uuid": "G1", "mb": 3000, "owner": "job", "project": "secret-proj", "job": "my_run", "hpid": 20021, "pid": 2099, "comm": "collision_bin"},
                {"uuid": "G1", "mb": 2000, "owner": "other", "hpid": 30030, "pid": 3003, "comm": "secret_manual_proc"},
            ],
            "watchdogs": {"frozen": [{"pid": 4242, "cmd": "bash /data/bob/secret_ka_watch.sh", "cwd": "/data/bob"}], "seen": []},
            "guest": {"keep": {"vram": 4096}, "back": ["PID 8888 (secret_owner_proc)"]},
        }

    def _shared_work_disk(self):
        return {
            "root": "/work", "total": 1000, "free": 400, "used": 600, "work_b": 500,
            "warn_gb": 50, "stop_gb": 10, "quota_gb": 800, "low": False, "quota_warn": False,
            "projects": {
                "my-proj": {"b": 100, "dir": "projects/my-proj"},
                "secret-proj": {"b": 300, "dir": "projects/secret-proj"},
            },
            "dirs": [
                {"u": "projects/my-proj", "name": "my-proj", "p": "my-proj", "b": 100},
                {"u": "projects/secret-proj", "name": "secret-proj", "p": "secret-proj", "b": 300},
                {"u": "datasets", "name": "datasets", "p": None, "b": 50},
                {"u": "secret_unreg_dir", "name": "secret_unreg_dir", "p": None, "b": 50},
            ],
            "reclaimable": [
                {"u": "projects/my-proj", "project": "my-proj", "b": 100},
                {"u": "projects/secret-proj", "project": "secret-proj", "b": 300},
            ],
        }

    def _shared_host_snapshot(self):
        return {
            "generated": T0,
            "hosts": [{
                "id": "shared-1",
                "label": "共享机 1",
                "worker_up": True,
                "log": ["[10:00] launch secret-proj secret_train_job python secret_train.py --lr 1e-4"],
                "done": [
                    {"project": "my-proj", "name": "my_done", "t1": T0 - 10, "min": 5, "rc": "0",
                     "with_gpu": ["GPU 保活", "secret_train_job", "my_run"], "with_host": ["secret_other_done"]},
                    {"project": "secret-proj", "name": "secret_done_job", "t1": T0 - 5, "min": 8, "rc": "0",
                     "cmd": "python secret_done.py", "root": "/data/bob/secret-proj"},
                ],
                "work_disk": self._shared_work_disk(),
                "borrow": {
                    "holder": "OWNER", "since": T0 - 3600, "until": T0 + 3600, "by": "boss",
                    "for": ["my-proj", "secret-proj"], "away": T0 + 3600,
                    "back": ["PID 9999 (python secret_user_proc.py)"],
                    "late": [
                        {"project": "my-proj", "root": "/data/amy/my-proj", "queue": "jobs/a.txt", "n": 1, "why": "来不及"},
                        {"project": "secret-proj", "root": "/data/bob/secret-proj", "queue": "jobs/b.txt", "n": 2, "why": "来不及"},
                    ],
                },
                "lw": {
                    "total": 100.0, "used": 10.0, "own": 2.0, "user": 8.0, "shm": 0.0, "ok": True, "risk": True,
                    "scan": {"b": 8.0, "since": T0 - 3600, "t": T0 - 60,
                             "top": [["/tmp/bob_secret_cache", 6.0, T0 - 120]], "more": [1, 2.0]},
                },
                "status": {
                    **self._shared_jobs(),
                    **self._shared_queues(),
                    **self._shared_resources(),
                },
            }],
            "occ": {
                "shared-1": [
                    {"p": "my-proj", "n": "my_run", "lane": "车道 1", "t0": T0 - 100, "t1": T0 + 100, "g": [0], "st": "run"},
                    {"p": "secret-proj", "n": "secret_train_job", "lane": "秘密车道", "t0": T0 - 200, "t1": T0 + 200,
                     "g": [1], "st": "plan", "after": ["secret-proj/prev_secret"]},
                ],
            },
            "colors": {"my-proj": "#111", "secret-proj": "#222"},
        }

    def _assert_shared_jobs(self, st):
        # running / external
        self.assertEqual(len(st["running"]), 3)
        self.assertEqual(st["running"][0]["name"], "my_run")
        self.assertEqual(st["running"][0]["use"]["with_gpu"], ["他人任务", "GPU 保活"])
        anon = st["running"][1]
        self.assertTrue(anon["other"])
        self.assertIsNone(anon["project"])
        self.assertIsNone(anon["name"])
        self.assertEqual((anon["gpus"], anon["gpu_n"], anon["excl"], anon["hold"]), (["G0", "G1"], 2, "gpu", False))
        self.assertEqual(anon["use"]["vram"], 16000)
        self.assertEqual(anon["acct"]["cpu"], 4.0)
        self.assertTrue(st["running"][2]["hold"])
        self.assertTrue(st["external"][0]["other"])
        self.assertIsNone(st["external"][0]["project"])

        # waiting（#859：非本人等待项改为严格白名单匿名占位）/ queues / todo / plan / voided / throttle / overrides / local；前端零消费的后端内部字段彻底剔除（#518）
        self.assertEqual([w["name"] for w in st["waiting"]], ["my_wait", None])
        self.assertEqual(st["waiting"][0]["pos"]["behind"], [None, "他人任务"])
        aw = st["waiting"][1]
        self.assertTrue(aw["other"])
        self.assertIsNone(aw["project"])
        self.assertIsNone(aw["name"])
        self.assertEqual(aw["pos"], {"n": 1, "barrier": True})
        self.assertEqual(aw["state"], "dep")
        self.assertEqual(aw["why"], "等待前置依赖完成")
        for forbidden in ("root", "queue", "est", "cmd", "link", "miss", "dep", "held", "cpu_wait"):
            self.assertNotIn(forbidden, aw)
        self.assertEqual([q["project"] for q in st["queues"]], ["my-proj"])
        self.assertEqual([t["project"] for t in st["todo"]], ["my-proj"])
        self.assertEqual([l["project"] for l in st["plan"]["lanes"]], ["my-proj", None])
        self.assertEqual(st["plan"]["lanes"][0]["jobs"][0]["after"], [[None, "他人任务"], ["my-proj", "my_run"]])
        self.assertEqual([x["project"] for x in st["voided"]], ["my-proj"])
        self.assertEqual([x["jobs"] for x in st["shared_lists"]], ["jobs/s.txt"])
        for internal_key in ("dep_miss", "offers", "reg_idle"):
            self.assertNotIn(internal_key, st, internal_key)
        self.assertEqual([o["project"] for o in st["throttle"]["over"]], ["my-proj"])
        self.assertEqual([(o["kind"], o.get("target")) for o in st["overrides"]],
                         [("drain", "shared-1"), ("pause", "my-proj"), ("guest", "my-proj")])
        self.assertEqual([r["project"] for r in st["local"]["jobs"]], ["my-proj"])

    def _assert_shared_resources(self, st):
        # share / storage / disk / gpu_procs / watchdogs / guest
        self.assertEqual(st["share"]["use"], {"my-proj": 10.5})
        self.assertEqual(st["share"]["use_total"], 36.0)
        self.assertEqual(st["share"]["weight"], {"my-proj": 1.0})
        self.assertEqual(st["share"]["run"], {"my-proj": 1.0})
        self.assertEqual(list(st["storage"]["local"]), ["my-proj"])
        self.assertEqual(list(st["storage"]["projects"].values()), ["my-proj"])
        self.assertEqual(list(st["storage"]["work"]["projects"]), ["my-proj"])
        self.assertNotIn("top", st["storage"]["wrote"])
        self.assertIsNone(st["disk"]["now"])
        self.assertEqual([(p["owner"], p.get("job"), p.get("mb")) for p in st["gpu_procs"]], [
            ("keepalive", None, 500),
            ("job", "my_run", 8000),
            ("other_job", None, 9000),
            ("other_job", None, 3000),
            ("other", None, 2000),
        ])
        self.assertIsNone(st["watchdogs"])
        self.assertEqual(st["guest"]["back"], ["对方正在使用"])

    def test_user_view_clean_host_full_isolation(self):
        """#442：普通用户共享主机快照经唯一 _clean_host 彻底隔离他人项目/任务/命令/路径/日志/份额/存储/进程明细。"""
        from labmon.worker.pure import other_load
        amy = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "k")
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k")
        snap = self._shared_host_snapshot()
        # #550：管理员在可见公共主机视图保留各人各项目运行/时间线明细（绝不含 access），普通用户 100% 脱敏不变
        v_boss = U.view(boss, snap)
        self.assertNotIn("access", v_boss)
        self.assertIn("secret_train_job", json.dumps(v_boss["hosts"], ensure_ascii=False))
        self.assertIn("secret_train_job", json.dumps(v_boss["occ"], ensure_ascii=False))
        self.assertIn("secret-proj", v_boss["colors"])
        self.assertIn("secret-proj", v_boss["proj_meta"])

        acc = U.Access({"my-proj"}, {"shared-1"}, {"shared-1"})
        v = U.view(amy, snap, acc)
        host = v["hosts"][0]
        st = host["status"]

        # 1. 全文序列化零泄露断言（严禁包含任何他人项目 ID、任务名、命令、路径、日志或进程名）
        dumped = json.dumps({"hosts": v["hosts"], "occ": v["occ"], "colors": v["colors"]}, ensure_ascii=False)
        for secret in (
            "secret-proj", "third-proj", "secret_train_job", "secret_train.py", "secret_ext_job", "secret_ext.sh",
            "secret_wait_job", "prev_secret", "secret_done_job", "secret_done.py", "secret_void", "secret_dep",
            "secret_q2", "hold_secret", "secret-tag", "secret_loss", "secret_unreg_dir", "secret_weights.pt",
            "secret_bin", "collision_bin", "secret_manual_proc", "secret_ka_watch", "secret_owner_proc",
            "secret_user_proc", "bob_secret_cache", "/data/bob", "秘密车道", "checkpoints", "secret_other_done",
        ):
            self.assertNotIn(secret, dumped, f"泄露了敏感串: {secret}")

        # 2. 正向验证：匿名资源占位与本人明细完整可用
        self.assertEqual(host["log"], [])
        self.assertEqual([r["name"] for r in host["done"]], ["my_done"])
        self.assertEqual(host["done"][0]["with_gpu"], ["GPU 保活", "他人任务", "my_run"])
        self.assertEqual(host["done"][0]["with_host"], ["他人任务"])
        self.assertEqual(host["borrow"]["for"], ["my-proj"])
        self.assertNotIn("away", host["borrow"])
        self.assertEqual(len(host["borrow"]["late"]), 1)
        self.assertEqual(host["borrow"]["back"], ["对方正在使用"])
        self.assertEqual(list(host["work_disk"]["projects"]), ["my-proj"])
        self.assertEqual([d["name"] for d in host["work_disk"]["dirs"]], ["my-proj", "datasets"])
        self.assertEqual([r["project"] for r in host["work_disk"]["reclaimable"]], ["my-proj"])
        self._assert_shared_jobs(st)
        self._assert_shared_resources(st)

        # other_load 经脱敏状态仍能准确汇总他项 1 跑/2 排（排除 hold_secret）
        self.assertEqual(other_load(st, "my-proj"), {"running": 1, "queued": 2, "until": float(T0 + 900)})

        # occ 经 clean_occ 脱敏
        self.assertEqual(len(v["occ"]["shared-1"]), 2)
        self.assertEqual(v["occ"]["shared-1"][0]["p"], "my-proj")
        self.assertEqual(v["occ"]["shared-1"][1], {
            "p": None, "person": None, "n": "他人占用", "lane": None, "t0": T0 - 200, "t1": T0 + 200,
            "g": [1], "st": "plan", "other": True,
        })

    def test_clean_occ_isolates_other_projects(self):
        """#442：唯一 clean_occ 保留本人条（脱敏其中非本人 after）、脱敏他人条（GPU 与纯 CPU 均保留区间与卡位，剥离 p/n/lane/after）。"""
        raw = {
            "h1": [
                {"p": "mine", "n": "j1", "lane": "车道 1", "t0": 100, "t1": 200, "g": [0], "st": "plan",
                 "after": [["other", "sec_gpu"], ["mine", "j0"]]},
                {"p": "other", "n": "sec_gpu", "lane": "他车道", "t0": 150, "t1": 300, "g": [0, 1], "st": "run", "after": [["other", "pre"]]},
                {"p": "other", "n": "sec_cpu", "lane": "纯CPU车道", "t0": 200, "t1": 400, "g": [], "st": "plan"},
            ],
        }
        got = U.clean_occ(raw, {"mine"})
        self.assertEqual(got["h1"][0]["after"], [[None, "他人任务"], ["mine", "j0"]])
        self.assertEqual(got["h1"][1], {"p": None, "person": None, "n": "他人占用", "lane": None, "t0": 150, "t1": 300, "g": [0, 1], "st": "run", "other": True})
        self.assertEqual(got["h1"][2], {"p": None, "person": None, "n": "他人占用", "lane": None, "t0": 200, "t1": 400, "g": [], "st": "plan", "other": True})
        self.assertEqual(U.clean_occ(None, {"mine"}), {})

    def test_related_blocks_other_project_events_on_shared_host(self):
        """#442：_related 对带项目归属的记录强制校验命中 acc.projects，严禁仅凭 host in acc.hosts 放行他人事件。"""
        amy = U.Ident("amy", "user", frozenset({"read"}), "session", "k")
        acc = U.Access({"mine"}, {"shared-1"}, {"shared-1"})
        see = U.visible(amy, acc)
        rows = [
            # 纯主机事件：无项目归属，按 acc.hosts 放行
            {"kind": "host_down", "host": "shared-1", "msg": "shared-1 掉线"},
            {"kind": "host_up", "host": "shared-1", "msg": "shared-1 恢复"},
            {"kind": "container_new", "host": "shared-1", "msg": "换了新容器"},
            {"kind": "gate", "host": "shared-1", "msg": "内存闸门关闭"},
            {"kind": "worker", "host": "shared-1", "msg": "worker 启动"},
            # 本人项目事件：放行
            {"kind": "start", "host": "shared-1", "project": "mine", "msg": "开始 my_job"},
            {"kind": "done", "host": "shared-1", "project": "mine", "msg": "完成 my_job"},
            {"kind": "override", "okind": "pause", "target": "mine", "host": "shared-1", "msg": "暂停 mine"},
            {"kind": "config", "host": "shared-1", "projects": ["other", "mine"], "msg": "多项目配置"},
            # 他人项目事件（即便在共享主机 shared-1 上也必须拦截）
            {"kind": "start", "host": "shared-1", "project": "other", "msg": "开始 secret_job"},
            {"kind": "done", "host": "shared-1", "project": "other", "msg": "完成 secret_job"},
            {"kind": "failed", "host": "shared-1", "project": "other", "msg": "失败 secret_job"},
            {"kind": "kill", "host": "shared-1", "project": "other", "msg": "终止 secret_job"},
            {"kind": "queue_edit", "host": "shared-1", "project": "other", "msg": "改队列 secret_job"},
            {"kind": "worker", "host": "shared-1", "project": "other", "msg": "跳过 secret_job"},
            {"kind": "override", "okind": "pause", "target": "other", "host": "shared-1", "msg": "暂停 other"},
            {"kind": "override", "okind": "focus", "target": "other", "host": "shared-1", "msg": "优先 other"},
            {"kind": "override", "okind": "guest", "target": "other", "host": "shared-1", "msg": "借用 guest other"},
            {"kind": "config", "host": "shared-1", "projects": ["other"], "msg": "仅他人项目配置"},
        ]
        kept = [r["msg"] for r in rows if see(r)]
        self.assertEqual(kept, [
            "shared-1 掉线", "shared-1 恢复", "换了新容器", "内存闸门关闭", "worker 启动",
            "开始 my_job", "完成 my_job", "暂停 mine",
        ])


def _make_png(w: int, h: int, *, extra_tail: bytes = b"", drop_iend: bool = False, extra_chunks: list[tuple[bytes, bytes]] | None = None) -> bytes:
    import struct
    import zlib

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xffffffff
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00\x00\x00")
    mid = b"".join(chunk(ct, dt) for ct, dt in (extra_chunks or ()))
    out = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + mid + chunk(b"IDAT", idat)
    if not drop_iend:
        out += chunk(b"IEND", b"")
    return out + extra_tail


def _make_jpeg(w: int, h: int, *, sof: int = 0xc0, drop_eoi: bool = False) -> bytes:
    import struct
    sof_body = struct.pack(">BHHB", 8, h, w, 1) + b"\x01\x11\x00"
    sof_seg = bytes([0xff, sof]) + struct.pack(">H", len(sof_body) + 2) + sof_body
    sos_seg = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\x00"
    return b"\xff\xd8" + sof_seg + sos_seg + (b"" if drop_eoi else b"\xff\xd9")


def _make_webp_vp8(w: int, h: int) -> bytes:
    import struct
    payload = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", w & 0x3fff, h & 0x3fff)
    chunk = b"VP8 " + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def _make_webp_vp8l(w: int, h: int) -> bytes:
    import struct
    bits = ((w - 1) & 0x3fff) | (((h - 1) & 0x3fff) << 14)
    payload = b"\x2f" + struct.pack("<I", bits)
    chunk = b"VP8L" + struct.pack("<I", len(payload)) + payload + (b"\x00" if len(payload) % 2 else b"")
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def _make_webp_vp8x(w: int, h: int, *, anim: bool = False) -> bytes:
    import struct
    flags = bytes([0x02 if anim else 0x00, 0, 0, 0])
    payload = flags + (w - 1).to_bytes(3, "little") + (h - 1).to_bytes(3, "little")
    chunk = b"VP8X" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


class AvatarTest(UsersBase, SmallTest):
    """#458：纯标准库头像纵深校验、哈希路径隔离、删号清理与多用户投影隔离。"""

    def test_parse_avatar_valid_formats(self):
        self.assertEqual(U.parse_avatar(_make_png(160, 160)), ("png", 160, 160))
        self.assertEqual(U.parse_avatar(_make_jpeg(256, 128, sof=0xc0)), ("jpg", 256, 128))
        self.assertEqual(U.parse_avatar(_make_jpeg(512, 512, sof=0xc2)), ("jpg", 512, 512))
        self.assertEqual(U.parse_avatar(_make_webp_vp8(160, 160)), ("webp", 160, 160))
        self.assertEqual(U.parse_avatar(_make_webp_vp8l(64, 96)), ("webp", 64, 96))
        self.assertEqual(U.parse_avatar(_make_webp_vp8x(320, 320)), ("webp", 320, 320))

    def test_parse_avatar_rejects_malicious_and_invalid(self):
        bad_cases = [
            (b"", 400),
            (b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", 400),
            (b"<html><body>hi</body></html>", 400),
            (b"GIF89a\x01\x00\x01\x00\x00\x00\x00;", 400),
            (b"plain text file", 400),
            (_make_png(160, 160, drop_iend=True), 400),
            (_make_png(160, 160, extra_tail=b"<script>x</script>"), 400),
            (_make_png(160, 160, extra_chunks=[(b"acTL", b"\x00\x00\x00\x02\x00\x00\x00\x00")]), 400),
            (_make_png(160, 160, extra_chunks=[(b"fcTL", b"\x00" * 26)]), 400),
            (_make_png(160, 160, extra_chunks=[(b"fdAT", b"\x00\x00\x00\x01data")]), 400),
            (_make_png(513, 160), 400),
            (_make_png(0, 160), 400),
            (_make_jpeg(600, 160), 400),
            (_make_jpeg(160, 160, drop_eoi=True), 400),
            (_make_webp_vp8x(160, 160, anim=True), 400),
            (_make_webp_vp8l(513, 100), 400),
            (b"\x89PNG\r\n\x1a\n" + b"0" * (U.AVATAR_MAX_BYTES + 1), 413),
        ]
        for raw, code in bad_cases:
            with self.assertRaises(U.Denied) as cm:
                U.parse_avatar(raw)
            self.assertEqual(cm.exception.code, code)

    def test_avatar_lifecycle_isolation_and_cleanup(self):
        from labmon import fleetboot as FB, lease as LS
        from labmon.config import ConfigError
        for p in ("Boss", "Alice", "Bob"):
            FB.set_person(p, create=True, roster_only=True)
        U.add("boss", "admin", "cli", person="Boss")
        U.add("alice", "user", "cli", person="Alice")
        U.add("bob", "user", "cli", person="Bob")

        png = _make_png(160, 160)
        jpg = _make_jpeg(128, 128)
        res = U.set_avatar("boss", png)
        self.assertEqual((res["ext"], res["width"], res["height"]), ("png", 160, 160))
        p_png = U.avatar_path("boss", "png")
        self.assertTrue(p_png.is_file())
        self.assertNotIn("boss", p_png.name)  # 哈希文件名，不含原始账号名

        # 替换格式时自动清理旧扩展名文件
        res2 = U.set_avatar("boss", jpg)
        self.assertEqual(res2["ext"], "jpg")
        self.assertFalse(p_png.exists())
        self.assertTrue(U.avatar_path("boss", "jpg").is_file())

        admin_id = self._check_avatar_visibility(png, jpg)
        self._check_avatar_name_collision(admin_id, png, jpg)

        # 备用机拒写（过 lease.need）
        with mock.patch.object(LS, "need", side_effect=ConfigError("standby")):
            with self.assertRaises(ConfigError):
                U.set_avatar("alice", png)
            with self.assertRaises(ConfigError):
                U.clear_avatar("alice")

        # 清除头像清理文件；删号清理文件
        U.clear_avatar("boss")
        self.assertFalse(U.avatar_path("boss", "jpg").exists())
        self.assertIsNone(U.read_avatar("boss", viewer=admin_id))

        self.assertTrue(U.avatar_path("alice", "png").is_file())
        U.remove("alice", "boss")
        self.assertFalse(U.avatar_path("alice", "png").exists())

    def _check_avatar_visibility(self, png, jpg):
        from labmon import fleetboot as FB
        # 按账号读取头像，同时核对账号与人员两套映射。
        for p in ("Carol",):
            FB.set_person(p, create=True, roster_only=True)
        U.add("carol_acct", "user", "cli", person="Carol")
        U.set_avatar("alice", png)
        U.set_avatar("carol_acct", jpg)
        admin_id = U.Ident("boss", "admin", frozenset({"read", "admin"}), "session", "k1")
        alice_id = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "k2")
        bob_id = U.Ident("bob", "user", frozenset({"read", "project"}), "session", "k3")
        self.assertEqual(U.read_avatar("boss", viewer=admin_id)[1], "image/jpeg")
        self.assertEqual(U.read_avatar("alice", viewer=admin_id)[1], "image/png")
        self.assertEqual(U.read_avatar("alice", viewer=alice_id)[1], "image/png")
        # 所有已登录用户共享已设头像，且按账号名大小写不敏感解析（#487）
        self.assertEqual(U.read_avatar("boss", viewer=alice_id)[1], "image/jpeg")
        self.assertEqual(U.read_avatar("BOSS", viewer=alice_id)[1], "image/jpeg")
        self.assertIsNone(U.read_avatar("bob", viewer=alice_id))  # 未设头像返回 None
        self.assertIsNone(U.read_avatar("../users.json", viewer=admin_id))

        # avatars_map 显式区分 users 与 people，普通用户与管理员一致可见全站已设头像映射（#487）
        amap_admin = U.avatars_map(admin_id)
        self.assertEqual(set(amap_admin["users"]), {"boss", "alice", "carol_acct"})
        self.assertEqual(amap_admin["people"]["Boss"][0], "boss")
        self.assertEqual(amap_admin["people"]["Alice"][0], "alice")
        self.assertEqual(amap_admin["people"]["Carol"][0], "carol_acct")
        amap_alice = U.avatars_map(alice_id)
        self.assertEqual(amap_alice, amap_admin)
        self.assertEqual(U.avatars_map(bob_id), amap_admin)
        return admin_id

    def _check_avatar_name_collision(self, admin_id, png, jpg):
        from labmon import fleetboot as FB
        # 删除再重建同名账号，验证人员名与账号名重合时的头像归属。
        FB.set_person("Eve", create=True, roster_only=True)
        U.add("eve", "user", "cli", person="Eve")
        FB.set_person("Dave", create=True, roster_only=True)
        U.add("dave", "user", "cli", person="Dave")
        # 模拟账号名与另一账号绑定的组内人员名重合：账号 bob2 绑定人员 eve（与账号 eve 同名）
        U.remove("eve", "boss")
        FB.set_person("eve_person", create=True, roster_only=True)
        U.add("eve", "user", "cli", person="eve_person")
        U.add("bob2", "user", "cli", person="Eve")
        U.set_avatar("eve", png)
        U.set_avatar("bob2", jpg)
        amap_col = U.avatars_map(admin_id)
        self.assertEqual(amap_col["people"]["Eve"][0], "bob2")
        self.assertEqual(U.read_avatar(amap_col["people"]["Eve"][0], viewer=admin_id)[1], "image/jpeg")
        self.assertEqual(U.read_avatar("eve", viewer=admin_id)[1], "image/png")
        bob2_id = U.Ident("bob2", "user", frozenset({"read", "project"}), "session", "k4")
        amap_bob2 = U.avatars_map(bob2_id)
        self.assertEqual(amap_bob2["people"]["Eve"][0], "bob2")
        self.assertEqual(U.read_avatar(amap_bob2["people"]["Eve"][0], viewer=bob2_id)[1], "image/jpeg")


class AdminIsolation479Test(UsersBase, SmallTest):
    """#479：多用户与管理员视角彻底隔离 + 他人个人私有主机默认即便管理员也不可见、不可用。"""

    def test_project_events_only_extend_admin_event_scope(self):
        from labmon import projects as PJ
        self.admin()
        fixtures.add_account("alice", "user")
        fixtures.add_account("bob", "user")
        PJ.put_config("mine", 'id = "mine"\n', owner="bob")
        PJ.put_config("other-proj", 'id = "other-proj"\n', owner="alice")
        admin = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k1")
        bob = U.Ident("bob", "user", frozenset({"read"}), "session", "k2")
        snap = {"hosts": [{"id": "node-1"}, {"id": "node-2", "standalone": True, "owner": "alice"}],
                "projects": [{"id": "mine", "lanes": [{"host": "node-1"}]}]}
        end = {"kind": "qend", "project": "other-proj", "host": "node-1"}
        pause = {"kind": "override", "glob": True, "project": "other-proj"}
        usage = {"p": "third-proj", "n": "job", "st": "done", "t0": T0 - 60, "t1": T0, "g": [0]}
        ev = {"occ": {"node-1": [usage], "node-2": [usage]},
              "events": {"node-1": [end, {**end, "project": "third-proj"}, {**end, "hosts": ["node-2"]},
                                    {**end, "colab_pool": "colab:alice"}], "node-2": [{**end, "host": "node-2"}]},
              "global_events": [pause, {**pause, "project": "third-proj"}], "colors": {"other-proj": "#123456"}}
        default = U.project_events_view(admin, ev, snap, [])
        view = U.project_events_view(admin, ev, snap, [], project_id="other-proj")
        self.assertEqual(view["events"], {"node-1": [end, *ev["events"]["node-1"][2:]], "node-2": ev["events"]["node-2"]})
        self.assertEqual(view["global_events"], [pause])
        self.assertEqual(default["events"], {"node-1": []})
        self.assertNotIn("node-2", default["occ"])
        self.assertEqual(view["occ"]["node-2"], view["occ"]["node-1"])
        self.assertEqual(view["colors"], ev["colors"])
        self.assertNotIn("other-proj", default["colors"])
        self.assertFalse(U.visible(admin)(end))
        self.assertFalse(U.visible(bob, project_id="other-proj")(end))
        member = U.project_events_view(bob, ev, snap, [], project_id="other-proj")
        self.assertEqual(member["events"], {"node-1": []})
        self.assertNotIn("global_events", member)

    def _admin_hosts(self, h_alice, h_boss, h_ma):
        return [
            {"id": "pub-1", "label": "公共机 1", "worker_up": True, "status": {
                "running": [
                    {"project": "p-boss", "name": "boss_run", "gpus": ["G0"], "cmd": "python boss.py"},
                    {"project": "p-alice", "name": "alice_secret_job", "gpus": ["G1"], "cmd": "python alice_secret.py"},
                ],
                "waiting": [{"project": "p-alice", "name": "alice_wait"}],
            }},
            h_alice,
            h_boss,
            h_ma,
            {"id": "colab-alice", "ephemeral": True, "project": "p-alice"},
            {"id": "colab-boss", "ephemeral": True, "project": "p-boss"},
        ]

    def _admin_snapshot(self, h_alice, h_boss, h_ma):
        return {
            "generated": T0, "lan": {"ok": True}, "event_kinds": {"done": "跑完"}, "event_cats": [["link", "连接"], ["op", "平台操作"]],
            "fleet": {"servers": [{"id": "s1", "holder": "ALICE"}], "mine": []},
            "hostcheck": {"t": T0}, "server": {"role": "primary", "id": "main"},
            "hosts": self._admin_hosts(h_alice, h_boss, h_ma),
            "projects": [
                {"id": "p-boss", "compute": {"hosts": ["pub-1", "ext-a"], "static_hosts": ["pub-1", "ext-a"], "configured": ["pub-1", "ext-a"]}},
                {"id": "p-legacy"},
                {"id": "p-alice"},
            ],
            "archived": [{"id": "p-boss"}, {"id": "p-alice"}],
            "colors": {"p-boss": "#111", "p-alice": "#222"},
            "regs": [
                {"host": "pub-1", "state": "active", "queues": [
                    {"project": "p-boss", "root": "/d/b", "jobs": "q.txt"},
                    {"project": "p-alice", "root": "/d/a", "jobs": "secret.txt"},
                ]},
                {"host": "ext-a", "state": "active", "queues": [{"project": "p-alice", "root": "/a", "jobs": "q.txt"}]},
            ],
            "occ": {
                "pub-1": [
                    {"p": "p-boss", "n": "boss_run", "lane": "L1", "t0": T0 - 10, "t1": T0 + 10, "g": [0], "st": "run"},
                    {"p": "p-alice", "n": "alice_secret_job", "lane": "秘密", "t0": T0 - 10, "t1": T0 + 10, "g": [1], "st": "run"},
                ],
                "ext-a": [{"p": "p-alice", "n": "alice_ext", "lane": "L", "t0": T0 - 10, "t1": T0 + 10, "g": [0], "st": "run"}],
            },
            "sched": {
                "cap_min": 30, "hl_h": 24, "use_sum": 10.0,
                "projects": [
                    {"id": "p-boss", "pk": "pk-boss", "pw": 1, "use": 4.0, "cards": 1},
                    {"id": "p-alice", "pk": "pk-alice", "pw": 2, "use": 6.0, "cards": 1},
                ],
            },
            "disk": {
                "df": {"free": 100}, "owners": [{"name": "ALICE", "b": 10}],
                "ours": {"dirs": [{"p": "p-boss", "b": 1}, {"p": "p-alice", "b": 2}],
                         "projects": {"p-boss": {"b": 1}, "p-alice": {"b": 2}}},
            },
            "pool": {
                "pools": [{"id": "gpu", "host_id": "pool:gpu", "members": ["alice"], "queue": {"lists": 2, "claims": {}, "backlog": 4}}],
            },
            "notices": ["公共机 1 掉线", "ext-a 掉线"],
            "host_notices": {"ext-a": ["ext-a 掉线"], "pub-1": ["公共机 1 掉线"]},
            "wake": [
                {"key": "k1", "projects": ["p-boss"], "msg": "boss wake"},
                {"key": "k2", "projects": ["p-alice"], "msg": "alice wake"},
                {"key": "k3", "host": "ext-a", "msg": "ext-a wake"},
                {"key": "k4", "msg": "sys wake"},
            ],
        }

    def _check_admin_projection(self, boss, snap):
        va = U.view(boss, snap)
        self.assertNotIn("access", va, "管理员快照绝不可写 access，否则触发 app.js 无限刷新")
        self.assertNotIn("host_notices", va)
        self.assertEqual([h["id"] for h in va["hosts"]], ["pub-1", "ext-boss", "colab-boss"])
        self.assertEqual([p["id"] for p in va["projects"]], ["p-boss", "p-legacy"])
        self.assertEqual(va["projects"][0]["compute"]["hosts"], ["pub-1"])
        self.assertEqual([a["id"] for a in va["archived"]], ["p-boss"])
        # #550：公共机 pub-1 上的他人项目 p-alice 保留在 colors / proj_meta / hosts / occ / regs / sched 中，
        #       而他人私有主机 ext-a / ma-a / colab-alice 与日常防打扰边界（projects/archived/notices/wake/disk.ours）仍严格隔离
        self.assertEqual(set(va["colors"]), {"p-boss", "p-alice"})
        self.assertIn("p-alice", va["proj_meta"])
        self.assertEqual([x["host"] for x in va["regs"]], ["pub-1"])
        self.assertEqual([q["project"] for q in va["regs"][0]["queues"]], ["p-boss", "p-alice"])
        self.assertEqual(list(va["occ"]), ["pub-1"])
        self.assertEqual(va["occ"]["pub-1"][1]["n"], "alice_secret_job")
        self.assertEqual(va["occ"]["pub-1"][1]["p"], "p-alice")
        self.assertEqual([p["id"] for p in va["sched"]["projects"]], ["p-boss", "p-alice"])
        self.assertEqual((va["sched"]["people_n"], va["sched"]["people_w"]), (2, 3.0))
        self.assertEqual(va["fleet"]["servers"][0]["id"], "s1")
        self.assertEqual(va["disk"]["owners"][0]["name"], "ALICE")
        self.assertEqual(list(va["disk"]["ours"]["projects"]), ["p-boss"])
        self.assertEqual(va["pool"]["pools"][0]["members"], ["alice"])
        self.assertEqual(va["pool"]["pools"][0]["queue"]["backlog"], 4)
        self.assertEqual(va["notices"], ["公共机 1 掉线"])
        self.assertEqual([w["key"] for w in va["wake"]], ["k1", "k4"])
        dumped_work = json.dumps({k: va[k] for k in ("hosts", "projects", "archived", "colors", "regs", "occ", "sched", "notices", "wake", "proj_meta")}, ensure_ascii=False)
        for secret in ("ext-a", "ma-a", "colab-alice"):
            self.assertNotIn(secret, dumped_work)

    def _check_legacy_projects(self, boss):
        from labmon import config as CF, projects as PJ
        # 4. listing / set_host_users / 无主项目前后台一致 / remove 清理个人独立主机（公共固定独立机一律 owner 留空，#481）
        hf = CF.hosts_file()
        hf.write_text(
            '[[hosts]]\nid = "pub-1"\nssh = "u@192.0.2.1"\nusers = ["alice"]\n\n'
            '[[hosts]]\nid = "pub-sa-multi"\nssh = "u@203.0.113.12"\nstandalone = true\nshare = "private"\nusers = ["alice", "bob"]\n\n'
            '[[hosts]]\nid = "ext-a"\nssh = "u@203.0.113.10"\nstandalone = true\nshare = "private"\nowner = "alice"\nusers = ["alice"]\n\n'
            '[[hosts]]\nid = "ext-a-shared"\nssh = "u@203.0.113.13"\nstandalone = true\nshare = "private"\nowner = "alice"\nusers = ["alice", "bob"]\n\n'
            '[[hosts]]\nid = "ext-boss"\nssh = "u@203.0.113.11"\nstandalone = true\nshare = "private"\nowner = "boss"\nusers = ["boss"]\n'
        )
        # 4a. 归档项目在 U.listing() 中仍可查到（含 revision 及历史无 revision 回退 t，供管理员在人员管理中恢复/永久删除），绝不进工作台 D.archived
        PJ.put_config("p-a-arch", 'id = "p-a-arch"\ntitle = "A归档"\n', owner="alice")
        PJ.put_config("p-a-old", 'id = "p-a-old"\ntitle = "A旧归档"\n', owner="alice")
        PJ._save({
            "p-a-arch": {"id": "p-a-arch", "title": "A归档", "t": T0, "revision": "rev123"},
            "p-a-old": {"id": "p-a-old", "title": "A旧归档", "t": T0},
        })
        lst = U.listing()
        self.assertEqual([h["id"] for h in lst["hosts"]], ["pub-1", "pub-sa-multi"])
        u_alice = next(u for u in lst["users"] if u["name"] == "alice")
        self.assertEqual(u_alice["hosts"], ["pub-1", "pub-sa-multi"])
        self.assertEqual(u_alice["archived"], [
            {"id": "p-a-arch", "title": "A归档", "revision": "rev123"},
            {"id": "p-a-old", "title": "A旧归档", "revision": str(T0)},
        ])
        # 4b. 历史无主项目 p-legacy 在前台管理员身份与后台无身份（who=None）下对 ext-boss/ext-a 权限判定完全一致，且 config.load 不崩溃
        sc_fg = PJ.compute_scope("p-legacy", who=boss)
        sc_bg = PJ.compute_scope("p-legacy", who=None)
        self.assertIn("ext-boss", sc_fg["hosts"])
        self.assertIn("ext-boss", sc_bg["hosts"])
        self.assertNotIn("ext-a", sc_fg["hosts"])
        self.assertNotIn("ext-a", sc_bg["hosts"])
        raw_map = {h["id"]: h for h in CF.active_hosts()}
        self.assertFalse(CF.project_host_for_owner(raw_map["ext-boss"], None).get("returned"))
        self.assertTrue(CF.project_host_for_owner(raw_map["ext-a"], None).get("returned"))
        PJ.put_config("p-legacy-h", 'id = "p-legacy-h"\n[[hosts]]\nid = "ext-boss"\n', owner=None)
        cfg_leg = CF.load(PJ.cfg_file("p-legacy-h"), owner=None)
        self.assertEqual([h["id"] for h in cfg_leg["hosts"]], ["ext-boss"])
        self.assertFalse(cfg_leg["hosts"][0].get("returned"))
        return raw_map

    def _check_standalone_access(self, boss, raw_map):
        from labmon import config as CF, overview as OV
        # 4c. 公共固定独立机（owner 留空）与个人已共享独立机（owner 非空 + users 含他人）配置态 vs _host_entry 真实快照输出等价（#481）
        pub_multi = {"id": "pub-sa", "ssh": "u@203.0.113.12", "standalone": True, "share": "private",
                     "users": ["alice", "bob"]}
        self.assertTrue(CF.is_public_standalone(pub_multi))
        self.assertFalse(CF.is_personal_host(pub_multi))
        self.assertFalse(CF.is_other_private_host(pub_multi, boss))
        self.assertFalse(CF.is_other_private_host(pub_multi, "bob"))
        self.assertIs(CF.project_host_for_owner(pub_multi, "bob"), pub_multi)
        he_pub = OV._host_entry(pub_multi, None, None, False, None, self.tmp, T0)
        self.assertNotIn("public_standalone", he_pub)
        self.assertEqual(he_pub.get("host_kind"), "public")
        self.assertEqual(he_pub.get("shared_count"), 0)
        self.assertTrue(CF.is_public_standalone(he_pub))
        self.assertFalse(CF.is_other_private_host(he_pub, None))
        self.assertFalse(CF.is_other_private_host(he_pub, "bob"))
        va_pub_sa = U.view(boss, {
            "generated": T0, "lan": {"ok": True}, "projects": [],
            "hosts": [
                OV._host_entry(raw_map["pub-sa-multi"], None, None, False, None, self.tmp, T0),
                OV._host_entry(raw_map["ext-a"], None, None, False, None, self.tmp, T0),
                OV._host_entry(raw_map["ext-a-shared"], None, None, False, None, self.tmp, T0),
            ],
        })
        self.assertEqual([h["id"] for h in va_pub_sa["hosts"]], ["pub-sa-multi"])

        with self.assertRaises(CF.ConfigError):
            CF.set_host_users("bob", ["ext-a"], "boss")
        # 管理员保存公共机分配时，一律跳过个人主机（不得误删 ext-a 本人或 ext-a-shared 对 bob 的共享授权）
        CF.set_host_users("alice", [], "boss")
        CF.set_host_users("bob", ["pub-sa-multi"], "boss")
        raw_after = {h["id"]: h for h in CF.user_hosts()}
        self.assertEqual(raw_after["ext-a"].get("users"), ["alice"])
        self.assertEqual(raw_after["ext-a-shared"].get("users"), ["alice", "bob"])
        # 删号 users.remove 同步移除遗留个人独立主机 ext-a 与 ext-a-shared，但不误删公共固定独立主机 pub-sa-multi
        with mock.patch("labmon.lan.close_host_ssh") as close:
            U.remove("alice", "boss")
        self.assertEqual({call.args[0]["id"] for call in close.call_args_list}, {"ext-a", "ext-a-shared"})
        self.assertNotIn("alice", U._read()["users"])
        rem_map = {h["id"]: h for h in CF.user_hosts()}
        self.assertNotIn("ext-a", rem_map)
        self.assertNotIn("ext-a-shared", rem_map)
        self.assertIn("pub-1", rem_map)
        self.assertIn("ext-boss", rem_map)
        self.assertIn("pub-sa-multi", rem_map)
        self.assertEqual(rem_map["pub-sa-multi"].get("users"), ["bob"])

    def test_is_other_private_host_and_admin_projects_and_view_projection(self):
        from labmon import config as CF, projects as PJ
        self.admin()
        fixtures.add_account("alice", "user", "boss", t=T0)
        fixtures.add_account("bob", "user", "boss", t=T0)
        fixtures.add_account("boss2", "admin", "boss", t=T0)
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k1")
        alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "k2")

        # 1. is_other_private_host 唯一判定
        h_alice = {"id": "ext-a", "standalone": True, "share": "private", "owner": "alice", "ssh": "u@203.0.113.10"}
        h_boss = {"id": "ext-boss", "standalone": True, "share": "private", "owner": "boss", "ssh": "u@203.0.113.11"}
        h_pub = {"id": "pub-sa", "standalone": True, "share": "private", "ssh": "u@203.0.113.12"}
        h_ma = {"id": "ma-a", "member_auto": True, "member_account": "alice", "users": ["alice"]}
        self.assertTrue(CF.is_other_private_host(h_alice, boss))
        self.assertFalse(CF.is_other_private_host(h_alice, alice))
        self.assertTrue(CF.is_other_private_host(h_alice, None))
        self.assertFalse(CF.is_other_private_host(h_boss, boss))
        self.assertTrue(CF.is_other_private_host(h_boss, None))
        self.assertFalse(CF.is_other_private_host(h_pub, boss))
        self.assertFalse(CF.is_other_private_host(h_pub, None))
        self.assertTrue(CF.is_other_private_host(h_ma, boss))
        self.assertFalse(CF.is_other_private_host(h_ma, alice))

        # 2. admin_projects：本人 + 历史无主，排除 alice / bob / boss2
        PJ.put_config("p-boss", 'id = "p-boss"\n', owner="boss")
        PJ.put_config("p-legacy", 'id = "p-legacy"\n', owner=None)
        PJ.put_config("p-alice", 'id = "p-alice"\n', owner="alice")
        PJ.put_config("p-boss2", 'id = "p-boss2"\n', owner="boss2")
        self.assertEqual(U.admin_projects(boss), {"p-boss", "p-legacy"})

        # 3. users.view 管理员分支全字段隔离 + 严禁写 access + 保留运维字段
        snap = self._admin_snapshot(h_alice, h_boss, h_ma)
        self._check_admin_projection(boss, snap)
        raw_map = self._check_legacy_projects(boss)
        self._check_standalone_access(boss, raw_map)
        self._check_alert_recipients(boss)

    def _check_alert_recipients(self, boss):
        from labmon import config as CF, overview as OV, projects as PJ, serve as SV
        hf = CF.hosts_file()
        # 5. overview.health() 与 serve.push_host_users()：个人私有机租期提醒只进 per_host 推机主本人，公共主机租期提醒只进全局 notices 不进 per_host
        fixtures.add_account("carol", "user", "boss", t=T0)
        hf.write_text(
            '[[hosts]]\nid = "ext-c"\nlabel = "Carol私有机"\nssh = "u@203.0.113.20"\nstandalone = true\nshare = "private"\nowner = "carol"\nusers = ["carol"]\nlease_until = "2026-12-03 12:00"\n\n'
            '[[hosts]]\nid = "ext-boss"\nlabel = "Boss私有机"\nssh = "u@203.0.113.21"\nstandalone = true\nshare = "private"\nowner = "boss"\nusers = ["boss"]\nlease_until = "2026-12-03 12:00"\n\n'
            '[[hosts]]\nid = "pub-lease"\nlabel = "公共机"\nssh = "u@192.0.2.30"\nusers = ["carol"]\nlease_until = "2026-12-03 12:00"\n'
        )
        t_due = CF.parse_time("2026-12-03 10:00")
        cfg_map = {h["id"]: h for h in CF.active_hosts()}
        per_host: dict[str, list[str]] = {}
        global_msgs = OV.health(
            [{"id": "ext-c", "label": "Carol私有机", "error": None, "status": {"info": {"started": t_due - 3600}}},
             {"id": "ext-boss", "label": "Boss私有机", "error": None, "status": {"info": {"started": t_due - 3600}}},
             {"id": "pub-lease", "label": "公共机", "error": None, "status": {"info": {"started": t_due - 3600}}}],
            cfg_map, t_due, per_host=per_host,
        )
        self.assertEqual(len(global_msgs), 1, "仅公共机租期提醒进全局 notices，个人私有机绝不进")
        self.assertIn("公共机", global_msgs[0])
        self.assertNotIn("pub-lease", per_host, "公共主机租期提醒不得写进 per_host 推给无权续租的普通成员")
        self.assertTrue(per_host.get("ext-c") and per_host.get("ext-boss"))
        pushed: list[tuple] = []
        with mock.patch.object(SV, "notify", side_effect=lambda msgs, to=None, cat=None: pushed.append((tuple(to or ()), msgs, cat))):
            SV.push_host_users(per_host)
        by_to = {to: msgs for to, msgs, _ in pushed}
        self.assertIn(("carol",), by_to)
        self.assertIn(("boss",), by_to)
        # 5b. 公共主机上普通用户项目的缺文件任务告警绝不进全局 notices / notice_groups，改为经 per_user 定向推给项目主人
        PJ.put_config("p-carol", 'id = "p-carol"\n', owner="carol")
        per_user: dict[str, list[str]] = {}
        miss_msgs = OV.health(
            [{"id": "pub-lease", "label": "公共机", "error": None, "status": {
                "info": {"started": t_due - 3600},
                "waiting": [{"name": "carol-secret-train", "project": "p-carol", "miss": True, "why": "缺少 /data/carol/private/model.pt"}],
            }}],
            cfg_map, t_due + 10, per_host={}, per_user=per_user,
        )
        self.assertFalse(any("carol-secret-train" in m for m in miss_msgs), miss_msgs)
        self.assertEqual(list(per_user), ["carol"])
        self.assertTrue(any("carol-secret-train" in m for m in per_user["carol"]))
        pushed_u: list[tuple] = []
        with mock.patch.object(SV, "notify", side_effect=lambda msgs, to=None, cat=None: pushed_u.append((tuple(to or ()), msgs, cat))):
            SV.push_host_users({}, per_user)
        self.assertEqual(len(pushed_u), 1)
        self.assertEqual(pushed_u[0][0], ("carol",))
        va_miss = U.view(boss, {
            "generated": T0, "lan": {"ok": True},
            "hosts": [{"id": "pub-lease", "label": "公共机", "status": {
                "waiting": [{"name": "carol-secret-train", "project": "p-carol", "miss": True, "why": "缺少 /data/carol/private/model.pt"}],
            }}],
            "projects": [],
            "notices": ["公共机 掉线", "公共机 的 carol-secret-train 缺少 /data/carol/private/model.pt"],
            "notice_groups": {"host_lease": ["公共机 掉线", "公共机 的 carol-secret-train 缺少 /data/carol/private/model.pt"]},
            "user_notices": per_user,
        })
        self.assertEqual(va_miss["notices"], ["公共机 掉线"])
        self.assertNotIn("notice_groups", va_miss)
        self.assertNotIn("user_notices", va_miss)

    def test_view_trims_queue_dur_and_done_without_mutating_snapshot(self):
        """#518：users.view() 仅保留在跑本人任务的 queues[].dur、截留最近 20 条 done，且不原地修改落盘快照对象。"""
        self.admin()
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k")
        fixtures.add_account("amy", "user", "boss", t=T0)
        amy = U.Ident("amy", "user", frozenset({"read"}), "session", "k")
        # 构造 25 条本人 done + 10 条他人 done，以及包含非在跑任务的大 dur 字典
        raw_done = [{"project": "my-proj", "name": f"j{i}", "t1": int(T0) + i} for i in range(25)]
        raw_done += [{"project": "other-proj", "name": f"o{i}", "t1": int(T0) + 100 + i} for i in range(10)]
        raw_dur = {"run_now": 12.5, "old_done": 30.0, "queued_1": 45.0}
        snap = {
            "generated": T0, "lan": {"ok": True},
            "projects": [{"id": "my-proj"}],
            "hosts": [{
                "id": "h1",
                "done": raw_done,
                "status": {
                    "running": [{"project": "my-proj", "name": "run_now", "gpus": ["G0"]}],
                    "queues": [{"project": "my-proj", "root": "/r", "jobs": "j.txt", "dur": dict(raw_dur)}],
                    "offers": [{"project": "my-proj"}],
                    "shared_room": {"cards": [[0, int(T0), 40960, 0]], "jobs": [[int(T0) + 60, None, "secret-tag"]], "tags": {"secret-tag": 1}},
                    "reg_idle": {"k": {"since": int(T0)}},
                    "dep_miss": [["my-proj", "d1", int(T0)]],
                },
            }],
            "notice_groups": {"host_lease": ["通知"]},
        }
        v_user = U.view(amy, snap, U.Access({"my-proj"}, {"h1"}, {"h1"}))
        h = v_user["hosts"][0]
        self.assertEqual(len(h["done"]), 20)
        self.assertEqual([r["name"] for r in h["done"]], [f"j{i}" for i in range(5, 25)])
        self.assertEqual(h["status"]["queues"][0]["dur"], {"run_now": 12.5})
        for k in ("offers", "reg_idle", "dep_miss", "shared_room"):
            self.assertNotIn(k, h["status"])
        # 原始快照未被原地修改
        self.assertEqual(len(snap["hosts"][0]["done"]), 35)
        self.assertEqual(snap["hosts"][0]["status"]["queues"][0]["dur"], raw_dur)
        self.assertIn("offers", snap["hosts"][0]["status"])
        # 管理员视图同样剔除 notice_groups 与后端内部字段
        v_adm = U.view(boss, snap)
        self.assertNotIn("notice_groups", v_adm)
        for k in ("offers", "reg_idle", "dep_miss", "shared_room"):
            self.assertNotIn(k, v_adm["hosts"][0]["status"])

    def _admin_pool_hosts(self):
        return [
            {
                "id": "pool-1", "label": "池机 1", "worker_up": True, "pool_id": "a100",
                "series": [{"t": T0 - 60, "u": 50}],
                "done": [
                    {"project": "p-boss", "name": "boss_done", "t1": T0 - 100},
                    {"project": "p-alice", "name": "alice_done", "t1": T0 - 50},
                ],
                "status": {
                    "running": [
                        {"project": "p-boss", "name": "boss_run", "gpus": ["G0"], "use": {"vram": 8192}},
                        {"project": "p-alice", "name": "alice_run_secret", "gpus": ["G1"], "use": {"vram": 12288}},
                    ],
                    "waiting": [
                        {"project": "p-bob", "name": "bob_wait_secret", "why": "等卡", "pos": {"rank": 1}},
                    ],
                    "queues": [
                        {"project": "p-alice", "root": "/a", "jobs": "q.txt", "dur": {"alice_run_secret": 12.0, "old": 5.0}},
                    ],
                    "plan": {"lanes": [{"project": "p-bob", "jobs": [{"name": "bob_wait_secret", "t0": T0, "t1": T0 + 60}]}]},
                    "gpu_procs": [
                        {"uuid": "G1", "mb": 12288, "owner": "job", "project": "p-alice", "job": "alice_run_secret"},
                    ],
                    "share": {"use": {"p-boss": 4.0, "p-alice": 8.0, "p-bob": 2.0}, "weight": {"p-boss": 1, "p-alice": 1, "p-bob": 1},
                              "run": [["p-boss", 1.0], ["p-alice", 1.0]], "wait_cap_min": 30, "half_life_h": 24},
                },
            },
            {"id": "ext-bob", "label": "鲍勃私有机", "standalone": True, "share": "private", "owner": "bob",
             "status": {"running": [{"project": "p-bob", "name": "bob_priv_only", "gpus": ["G0"]}]}},
        ]

    def _admin_pool_snapshot(self):
        return {
            "generated": T0, "lan": {"ok": True},
            "hosts": self._admin_pool_hosts(),
            "projects": [
                {"id": "p-boss", "title": "老板实验", "owner": "boss"},
                {"id": "p-alice", "title": "爱丽丝视觉", "owner": "alice"},
                {"id": "p-bob", "title": "鲍勃语音", "owner": "bob"},
            ],
            "archived": [{"id": "p-boss"}, {"id": "p-alice"}],
            "colors": {"p-boss": "#111", "p-alice": "#222", "p-bob": "#333"},
            "regs": [
                {"host": "pool-1", "queues": [
                    {"project": "p-boss", "root": "/b", "jobs": "q.txt"},
                    {"project": "p-alice", "root": "/a", "jobs": "q.txt"},
                ]},
                {"host": "ext-bob", "queues": [{"project": "p-bob", "root": "/p", "jobs": "q.txt"}]},
            ],
            "occ": {
                "pool-1": [
                    {"p": "p-boss", "n": "boss_run", "lane": "L1", "t0": T0 - 60, "t1": T0 + 60, "g": [0], "st": "run"},
                    {"p": "p-alice", "n": "alice_run_secret", "lane": "LA", "t0": T0 - 60, "t1": T0 + 60, "g": [1], "st": "run"},
                ],
                "ext-bob": [{"p": "p-bob", "n": "bob_priv_only", "lane": "LB", "t0": T0 - 60, "t1": T0 + 60, "g": [0], "st": "run"}],
            },
            "sched": {
                "cap_min": 30, "hl_h": 24, "use_sum": 14.0,
                "projects": [
                    {"id": "p-boss", "person": "OWNER", "pk": "pk-boss", "pw": 1, "w": 1, "use": 4.0, "cards": 1},
                    {"id": "p-alice", "person": "ALICE", "pk": "pk-alice", "pw": 1, "w": 1, "use": 8.0, "cards": 1},
                    {"id": "p-bob", "person": "BOB", "pk": "pk-bob", "pw": 1, "w": 1, "use": 2.0, "cards": 0, "queued": 1},
                ],
            },
            "pool": {
                "pools": [{"id": "a100", "host_id": "pool:a100", "members": ["alice", "bob"], "queue": {"lists": 2, "claims": {}, "backlog": 0}}],
            },
        }

    def _setup_pool_projects(self):
        from labmon import config as CF, projects as PJ
        self.admin()
        fixtures.add_account("alice", "user", "boss", t=T0, person="ALICE")
        fixtures.add_account("bob", "user", "boss", t=T0, person="BOB")
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k-boss")
        alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "k-alice")
        bob = U.Ident("bob", "user", frozenset({"read", "project"}), "session", "k-bob")
        PJ.put_config("p-boss", 'id = "p-boss"\ntitle = "老板实验"\n', owner="boss")
        PJ.put_config("p-alice", 'id = "p-alice"\ntitle = "爱丽丝视觉"\n', owner="alice")
        PJ.put_config("p-bob", 'id = "p-bob"\ntitle = "鲍勃语音"\n', owner="bob")
        CF.hosts_file().write_text(
            '[[hosts]]\nid = "pool-1"\nssh = "u@192.0.2.10"\nworker_home = "/data/labmon"\n\n'
            '[[hosts]]\nid = "ext-bob"\nssh = "u@203.0.113.20"\nstandalone = true\nshare = "private"\nowner = "bob"\nusers = ["bob"]\n\n'
            '[pools.a100]\nlabel = "A100 池"\nhosts = ["pool-1"]\nmembers = ["alice", "bob"]\n'
        )
        return boss, alice, bob

    def test_admin_pool_vis_550_no_cross_contamination_and_immutable_snap(self):
        """#550：同进程同快照下管理员与普通用户交替调用 view() / view_occ()（正反两序）：
        - 管理员看到公共/算力池主机他人项目明细 + colors + proj_meta，隐藏他人私有主机，日常防打扰边界不变；
        - 普通用户严格脱敏为「他人占用」、绝不含他人项目 ID/标题/任务名/proj_meta；
        - 共享 snap 全程零原地修改。"""
        boss, alice, bob = self._setup_pool_projects()
        snap = self._admin_pool_snapshot()
        orig = copy.deepcopy(snap)

        # 顺序 1：先管理员后普通用户（lite=True 与 lite=False + view_occ）
        va = U.view(boss, snap, lite=True)
        vo_a = U.view_occ(boss, snap, days=7)
        vu = U.view(alice, snap, lite=True)
        vo_u = U.view_occ(alice, snap, days=7)
        # 顺序 2：先普通用户后管理员
        vb = U.view(bob, snap, lite=False)
        va2 = U.view(boss, snap, lite=False)

        # 原始共享 snap 全程零原地修改
        self.assertEqual(snap, orig, "共享 snap 绝不可被 view / view_occ 原地修改")

        # 管理员断言：公共/池主机保留他人细节 + proj_meta + colors，隐藏他人私有主机，日常防打扰边界不变
        for v in (va, va2):
            self.assertNotIn("access", v)
            self.assertEqual([h["id"] for h in v["hosts"]], ["pool-1"])
            self.assertEqual([p["id"] for p in v["projects"]], ["p-boss"])
            self.assertEqual([a["id"] for a in v["archived"]], ["p-boss"])
            self.assertEqual(set(v["colors"]), {"p-boss", "p-alice", "p-bob"})
            self.assertEqual(v["proj_meta"]["p-alice"], {"title": "爱丽丝视觉", "person": "ALICE"})
            self.assertEqual(v["proj_meta"]["p-bob"], {"title": "鲍勃语音", "person": "BOB"})
            self.assertEqual([j["name"] for j in v["hosts"][0]["status"]["running"]], ["boss_run", "alice_run_secret"])
            self.assertEqual([w["name"] for w in v["hosts"][0]["status"]["waiting"]], ["bob_wait_secret"])
            self.assertEqual([p["id"] for p in v["sched"]["projects"]], ["p-boss", "p-alice", "p-bob"])
            self.assertEqual(v["pool"]["pools"][0]["members"], ["alice", "bob"])
            self.assertNotIn("bob_priv_only", json.dumps(v, ensure_ascii=False))
        self.assertEqual(set(vo_a["occ"]), {"pool-1"})
        self.assertEqual([x["n"] for x in vo_a["occ"]["pool-1"]], ["boss_run", "alice_run_secret"])

        # 普通用户 alice 断言：绝对不含他人项目 ID/标题/任务名/proj_meta
        self.assertNotIn("proj_meta", vu)
        self.assertNotIn("proj_meta", vb)
        self.assertEqual([p["id"] for p in vu["sched"]["projects"]], ["p-alice"])
        self.assertNotIn("members", vu["pool"]["pools"][0])
        vu_dump = json.dumps(vu, ensure_ascii=False)
        vo_u_dump = json.dumps(vo_u, ensure_ascii=False)
        for leak in ("p-boss", "老板实验", "boss_run", "boss_done", "p-bob", "鲍勃语音", "bob_wait_secret", "bob_priv_only", "ext-bob", "proj_meta"):
            self.assertNotIn(leak, vu_dump, f"普通用户 view 绝不能泄露 {leak}")
            self.assertNotIn(leak, vo_u_dump, f"普通用户 view_occ 绝不能泄露 {leak}")
        self.assertEqual([x["n"] for x in vo_u["occ"]["pool-1"]], ["他人占用", "alice_run_secret"])

    def _personal_host_snapshot(self):
        return {
            "generated": T0, "lan": {"ok": True},
            "hosts": [
                {"id": "pub-1", "label": "公共机 1", "worker_up": True, "status": {
                    "running": [{"project": "p-boss", "name": "boss_pub", "gpus": ["G0"]}],
                    # 模拟与私有机共享 worker_home 时公共机 status.share 汇总进来的纯私有项目 p-priv
                    "share": {"use": {"p-boss": 2.0, "p-priv": 5.0}, "weight": {"p-boss": 1, "p-priv": 2},
                              "owner": {"p-boss": "pk-boss", "p-priv": "pk-alice"},
                              "run": [["p-boss", 1.0], ["p-priv", 1.0]], "wait_cap_min": 30, "half_life_h": 24},
                }},
                {"id": "ext-priv", "label": "爱丽丝私有机", "standalone": True, "share": "private", "owner": "alice", "status": {
                    "running": [{"project": "p-priv", "name": "priv_secret_job", "gpus": ["G0"]}],
                    "plan": {"lanes": [{"project": "p-priv", "jobs": [{"name": "priv_q1"}]}]},
                    "share": {"use": {"p-priv": 5.0}, "run": [["p-priv", 1.0]]},
                }},
                {"id": "bob-shared", "label": "鲍勃共享机", "standalone": True, "share": "private", "owner": "bob", "users": ["bob", "boss"], "status": {
                    "running": [
                        {"project": "p-boss", "name": "boss_on_shared", "gpus": ["G0"]},
                        {"project": "p-sh-bob", "name": "bob_shared_secret", "gpus": ["G1"]},
                    ],
                    "share": {"use": {"p-sh-bob": 3.0}, "run": [["p-sh-bob", 1.0]]},
                }},
            ],
            "projects": [
                {"id": "p-boss", "title": "老板项目", "owner": "boss"},
                {"id": "p-priv", "title": "纯私有秘密", "owner": "alice"},
                {"id": "p-sh-bob", "title": "共享私有机秘密", "owner": "bob"},
                {"id": "p-old5d", "title": "五天前池项目", "owner": "alice"},
            ],
            "colors": {"p-boss": "#111", "p-priv": "#222", "p-sh-bob": "#333", "p-old5d": "#444"},
            "regs": [
                {"host": "bob-shared", "queues": [
                    {"project": "p-boss", "root": "/b", "jobs": "q.txt"},
                    {"project": "p-sh-bob", "root": "/secret/bob", "jobs": "q.txt"},
                ]},
            ],
            "occ": {
                "pub-1": [
                    {"p": "p-boss", "n": "boss_pub", "t0": T0 - 60, "t1": T0 + 60, "g": [0], "st": "run"},
                    {"p": "p-old5d", "n": "old5d_job", "t0": T0 - 5 * 86400 - 600, "t1": T0 - 5 * 86400, "g": [0], "st": "done"},
                ],
                "bob-shared": [
                    {"p": "p-boss", "n": "boss_on_shared", "t0": T0 - 60, "t1": T0 + 60, "g": [0], "st": "run"},
                    {"p": "p-sh-bob", "n": "bob_shared_secret", "t0": T0 - 60, "t1": T0 + 60, "g": [1], "st": "run"},
                ],
                "ext-priv": [{"p": "p-priv", "n": "priv_secret_job", "t0": T0 - 60, "t1": T0 + 60, "g": [0], "st": "run"}],
            },
            "sched": {
                "cap_min": 30, "hl_h": 24, "use_sum": 10.0,
                "projects": [
                    {"id": "p-boss", "person": "OWNER", "pk": "pk-boss", "pw": 1, "w": 1, "use": 2.0, "cards": 1, "queued": 0, "waiting": 0,
                     "paused": {"until": T0 + 600, "hosts": ["pub-1", "ext-priv"], "by": {"pub-1": "boss", "ext-priv": "alice"}}},
                    {"id": "p-priv", "person": "ALICE", "pk": "pk-alice", "pw": 1, "w": 1, "use": 5.0, "cards": 1, "queued": 1, "waiting": 0,
                     "paused": {"until": T0 + 600, "hosts": ["ext-priv"]}},
                    {"id": "p-sh-bob", "person": "BOB", "pk": "pk-bob", "pw": 1, "w": 1, "use": 3.0, "cards": 1, "queued": 0, "waiting": 0,
                     "paused": {"until": T0 + 600, "hosts": ["bob-shared"]}},
                ],
            },
        }

    def test_admin_shared_personal_host_desensitized_and_sched_occ_scope_550(self):
        """#550 复审回归：
        1. 他人显式共享给管理员的个人独立主机（bob-shared）仍按仅本人项目脱敏（hosts / occ / view_occ / regs）；
        2. 仅在他人私有主机运行的项目及 paused.hosts=['ext-priv'] 绝不漏进管理员 sched.projects 与 proj_meta，且扣减私有主机 cards/queued；
        3. lite=True 裁剪 48h occ 后，3-7 天历史中出现在公共/池主机上的他人项目仍保留在 colors 与 proj_meta 中。"""
        from labmon import config as CF, projects as PJ
        self.admin()
        fixtures.add_account("alice", "user", "boss", t=T0, person="ALICE")
        fixtures.add_account("bob", "user", "boss", t=T0, person="BOB")
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k-boss")
        PJ.put_config("p-boss", 'id = "p-boss"\ntitle = "老板项目"\n', owner="boss")
        PJ.put_config("p-priv", 'id = "p-priv"\ntitle = "纯私有秘密"\n', owner="alice")
        PJ.put_config("p-sh-bob", 'id = "p-sh-bob"\ntitle = "共享私有机秘密"\n', owner="bob")
        PJ.put_config("p-old5d", 'id = "p-old5d"\ntitle = "五天前池项目"\n', owner="alice")
        CF.hosts_file().write_text(
            '[[hosts]]\nid = "pub-1"\nssh = "u@192.0.2.10"\nworker_home = "/data/labmon"\n\n'
            '[[hosts]]\nid = "ext-priv"\nssh = "u@203.0.113.10"\nstandalone = true\nshare = "private"\nowner = "alice"\nusers = ["alice"]\n\n'
            '[[hosts]]\nid = "bob-shared"\nssh = "u@203.0.113.20"\nstandalone = true\nshare = "private"\nowner = "bob"\nusers = ["bob", "boss"]\n',
            encoding="utf-8",
        )
        snap = self._personal_host_snapshot()

        va = U.view(boss, snap, lite=True)
        vo7 = U.view_occ(boss, snap, days=7)

        # 1. bob-shared 对被共享管理员严格脱敏（hosts / occ / view_occ / regs）
        by_id = {h["id"]: h for h in va["hosts"]}
        self.assertEqual(set(by_id), {"pub-1", "bob-shared"})
        sh_blob = json.dumps(by_id["bob-shared"], ensure_ascii=False)
        self.assertIn("boss_on_shared", sh_blob)
        self.assertNotIn("bob_shared_secret", sh_blob)
        self.assertNotIn("p-sh-bob", sh_blob)
        self.assertEqual([x["n"] for x in va["occ"]["bob-shared"]], ["boss_on_shared", "他人占用"])
        self.assertEqual([x["n"] for x in vo7["occ"]["bob-shared"]], ["boss_on_shared", "他人占用"])
        self.assertEqual([q["project"] for q in va["regs"][0]["queues"]], ["p-boss"])

        # 2. sched 排除纯私有/个人共享机项目 p-priv、p-sh-bob，且过滤 paused.hosts 中的 ext-priv；
        #    同时共享 worker_home 的公共机 pub-1.status.share 也不得泄露纯私有项目 p-priv（且不原地改原 snap）
        self.assertEqual([p["id"] for p in va["sched"]["projects"]], ["p-boss"])
        self.assertEqual(va["sched"]["projects"][0]["paused"]["hosts"], ["pub-1"])
        self.assertEqual(va["sched"]["projects"][0]["paused"]["by"], {"pub-1": "boss"})
        pub_share = by_id["pub-1"]["status"]["share"]
        self.assertEqual(pub_share["use"], {"p-boss": 2.0})
        self.assertEqual(pub_share["weight"], {"p-boss": 1})
        self.assertEqual(pub_share["owner"], {"p-boss": "pk-boss"})
        self.assertEqual(pub_share["run"], [["p-boss", 1.0]])
        self.assertIn("p-priv", snap["hosts"][0]["status"]["share"]["use"], "原 snap 不得被原地修改")
        self.assertNotIn("p-priv", va["proj_meta"])
        self.assertNotIn("p-sh-bob", va["proj_meta"])
        self.assertNotIn("p-priv", json.dumps(va, ensure_ascii=False))
        self.assertNotIn("ext-priv", json.dumps(va, ensure_ascii=False))

        # 3. lite=True 裁掉 5 天前 occ 条目后，p-old5d 仍保留在 colors 与 proj_meta 中，切到 7 天按需加载有色有标题
        self.assertEqual([x["n"] for x in va["occ"]["pub-1"]], ["boss_pub"])
        self.assertIn("old5d_job", [x["n"] for x in vo7["occ"]["pub-1"]])
        self.assertEqual(va["colors"].get("p-old5d"), "#444")
        self.assertEqual(va["proj_meta"].get("p-old5d"), {"title": "五天前池项目", "person": "ALICE"})

    def _write_queue_hosts(self):
        hosts_toml = """
[pools.a100]
label = "A100 共有池"
hosts = ["h1", "h2"]
members = ["alice", "bob"]
exclusive = true

[[hosts]]
id = "h1"
label = "节点 1"
ssh = "root@10.0.0.1"
worker_home = "/data/lab/labmon"

[[hosts]]
id = "h2"
label = "节点 2"
ssh = "root@10.0.0.2"
worker_home = "/data/lab/labmon"

[[hosts]]
id = "secret-borrow"
label = "隐藏借用机"
ssh = "root@10.0.0.9"
worker_home = "/data/lab/labmon"
"""
        (self.tmp / "hosts.toml").write_text(hosts_toml)

    def _pool_queue_snapshot(self, T0):
        from labmon import config as CF
        from labmon import overview as O
        raw_waiting = [
            {"kind": "queue", "project": "bob-secret-proj", "name": "bob_secret_job",
             "root": "/data/bob/ultra-secret", "queue": "jobs/bob_hidden.txt", "link": "bob-secret-proj",
             "gpu_n": 2, "excl": "gpu", "code": "xgpu_wait", "est": {"vram": 40, "ram": 32, "src": "bob_hist"},
             "why": "独占：等 bob-secret-proj/bob_upstream_model_v9 腾空", "since": T0 - 2400, "start": T0 + 600,
             "pos": {"n": 1, "ratio": 0.1, "puse": 0.5, "barrier": True, "behind": ["bob-secret-proj", "bob_upstream_model_v9"]}},
            {"kind": "queue", "project": "bob-secret-proj", "name": None,
             "root": "/data/bob/ultra-secret", "queue": "jobs/bob_blocked_queue.txt",
             "why": "目录不存在：/data/bob/ultra-secret"},
            {"kind": "queue", "project": "alice-proj", "name": "alice_job_1",
             "root": "/data/alice/p1", "queue": "jobs/a.txt", "link": "alice-proj",
             "gpu_n": 1, "code": "vram", "why": "显存不够", "since": T0 - 300, "start": T0 + 1800,
             "pos": {"n": 2, "ratio": 1.2, "barrier": False, "behind": ["bob-secret-proj", "bob_secret_job"]}},
        ]
        pool_items = [
            {**raw_waiting[0], "shared": "a100", "host": None, "est_host": "secret-borrow", "state": "excl", "pool_rank": 1},
            {**raw_waiting[2], "shared": "a100", "host": None, "est_host": "secret-borrow", "state": "vram", "pool_rank": 2},
            {"kind": "queue", "project": "bob-secret-proj", "name": "bob_backlog_secret",
             "root": "/data/bob/ultra-secret", "queue": "jobs/bob_hidden.txt",
             "shared": "a100", "backlog": True, "host": None, "est_host": "h2",
             "gpu_n": 4, "excl": None, "state": "backlog", "why": "等 /data/bob/ultra-secret 待认领",
             "since": None, "start": T0 + 3600, "pos": None, "pool_rank": 3},
        ]
        hcfg = {h["id"]: h for h in CF.active_hosts()}
        pm = CF.pools()
        sd = self.tmp / "state" / "overview"
        sd.mkdir(parents=True, exist_ok=True)
        st1 = {"t": T0, "info": {"gpus": [{"i": 0, "uuid": "G0"}]}, "running": [], "external": [], "gpu_procs": [],
               "waiting": copy.deepcopy(raw_waiting), "queues": [], "todo": [], "overrides": [], "plan": {"t": T0, "lanes": []}}
        h1_e = O._host_entry(hcfg["h1"], {"status": st1}, None, False, None, sd, T0, pool_map=pm)
        h2_e = O._host_entry(hcfg["h2"], {"status": {**st1, "waiting": []}}, None, False, None, sd, T0, pool_map=pm)
        snap = {
            "generated": T0, "hosts": [h1_e, h2_e],
            "projects": [{"id": "alice-proj", "title": "Alice 项目", "owner": "alice"}],
            "archived": [], "colors": {"alice-proj": "#111111", "bob-secret-proj": "#222222"},
            "regs": [], "occ": {}, "sched": None, "disk": None, "fleet": None,
            "pool": {"pools": [{
                "id": "a100", "host_id": "pool:a100", "label": "A100 共有池", "exclusive": True,
                "members": ["alice", "bob"], "member_weights": {}, "shares": [],
                "hosts": [{"id": "h1", "label": "节点 1", "online": True, "gpus": 1, "free_gpus": 0, "running": 0, "queued": 2},
                          {"id": "h2", "label": "节点 2", "online": True, "gpus": 1, "free_gpus": 0, "running": 0, "queued": 0}],
                "online": 2, "total": 2, "gpus": 2, "free_gpus": 0, "running": 0, "queued": 2,
                "queue": {"lists": 2, "claims": {}, "backlog": 1, "items": copy.deepcopy(pool_items)},
            }]},
            "notices": [], "wake": [], "lan": {"ok": True}, "server": {"role": "primary"},
        }
        return snap, st1, raw_waiting

    def _assert_queue_privacy(self, vu1, vu2, secret_tokens, st1, T0):
        from labmon.worker import cli as WC
        from labmon.worker import pure as WP
        # 3. 普通用户严苛零泄露断言（整个 JSON 序列化后不含任何他人敏感词与不可见主机名）
        for vu in (vu1, vu2):
            blob = json.dumps(vu, ensure_ascii=False)
            for tok in secret_tokens:
                self.assertNotIn(tok, blob, f"普通用户视图泄露了敏感串：{tok}")
            self.assertNotIn("bob_backlog_secret", blob)
            # status.waiting：他人任务匿名占位 + 本人任务保留完整明细 + 他人队列级受阻（name=None）被丢弃
            ws = vu["hosts"][0]["status"]["waiting"]
            self.assertEqual(len(ws), 2)
            self.assertEqual((ws[0]["other"], ws[0]["name"], ws[0]["project"], ws[0]["gpu_n"], ws[0]["excl"], ws[0]["state"], ws[0]["pos"]),
                             (True, None, None, 2, "gpu", "excl", {"n": 1, "barrier": True}))
            self.assertEqual((ws[1]["name"], ws[1]["pos"]["behind"]), ("alice_job_1", [None, "他人任务"]))
            # pool.queue.items：3 条都在，本人 1 条 + 他人匿名 2 条，不可见 est_host secret-borrow 均被裁为 None，可见 h2 保留
            pitems = vu["pool"]["pools"][0]["queue"]["items"]
            self.assertEqual(len(pitems), 3)
            self.assertTrue(pitems[0]["other"] and "est_host" not in pitems[0])
            self.assertEqual((pitems[1]["name"], pitems[1].get("est_host")), ("alice_job_1", None))
            self.assertEqual((pitems[2]["other"], pitems[2]["gpu_n"], pitems[2]["est_host"], pitems[2]["state"]),
                             (True, 4, "h2", "backlog"))

            # 4. other_load 与 format_status 不被 other=True 匿名等待行误伤或重复计数
            st_u = vu["hosts"][0]["status"]
            ol_orig = WP.other_load(st1, {"alice-proj"})
            ol_view = WP.other_load(st_u, {"alice-proj"})
            self.assertEqual(ol_view["queued"], ol_orig["queued"])
            txt = WC.format_status(st_u, up=True, pid=100, projects={"alice-proj"}, now=T0)
            self.assertIn("alice_job_1", txt)
            self.assertNotIn("None", txt)
            self.assertNotIn("bob_secret_job", txt)

    def _assert_truncated_queue(self, snap, alice, secret_tokens):
        # 6. 池排队截断（items_total=3000, items_truncated=True）对普通池成员原样透传纯数字总数，同时继续保持零泄露与不可见池裁剪
        from labmon import pool as PO
        snap_trunc_pool = copy.deepcopy(snap["pool"])
        snap_trunc_pool["pools"][0]["queue"]["items_total"] = 3000
        snap_trunc_pool["pools"][0]["queue"]["items_truncated"] = True
        with mock.patch("labmon.users._read", return_value={"users": {"alice": {"role": "user"}, "bob": {"role": "user"}}}), \
             mock.patch("labmon.users.owner_of", side_effect=lambda p, *_: "alice" if p == "alice-proj" else "bob"), \
             mock.patch("labmon.projects.registered", return_value={"alice-proj": {}, "bob-secret-proj": {}}):
            ps_u = PO.summary(snap_trunc_pool, alice)
        pq_u = ps_u["pools"][0]["queue"]
        self.assertEqual((pq_u["items_total"], pq_u["items_truncated"], len(pq_u["items"])), (3000, True, 3))
        blob_p = json.dumps(ps_u, ensure_ascii=False)
        for tok in secret_tokens:
            self.assertNotIn(tok, blob_p)

    def test_pool_queue_privacy_zero_leak_dual_order_and_cli_compat(self):
        """#859：普通用户看他人等待/池排队严格走 _anon_waiting 零泄露白名单（含不可见 est_host 裁剪）、双序防串缓存防原地修改，且不误伤 other_load 与 format_status。"""
        T0 = 1_760_000_000.0
        self._write_queue_hosts()
        boss = U.Ident("boss", "admin", frozenset({"read", "project", "admin"}), "session", "kb")
        alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "ka")

        secret_tokens = [
            "bob-secret-proj", "bob_secret_job", "/data/bob/ultra-secret",
            "jobs/bob_hidden.txt", "bob_upstream_model_v9", "secret-borrow",
            "bob_blocked_queue",
        ]
        snap, st1, raw_waiting = self._pool_queue_snapshot(T0)
        snap_before = json.dumps(snap, ensure_ascii=False, sort_keys=True)

        with mock.patch("labmon.users._read", return_value={"users": {"boss": {"role": "admin"}, "alice": {"role": "user"}, "bob": {"role": "user"}}}), \
             mock.patch("labmon.users.owner_of", side_effect=lambda p, *_: "alice" if p == "alice-proj" else ("bob" if p == "bob-secret-proj" else None)), \
             mock.patch("labmon.projects.registered", return_value={"alice-proj": {}, "bob-secret-proj": {}}):
            # 同进程双序调用：先管理员后普通用户，再先普通用户后管理员
            va1 = U.view(boss, snap)
            vu1 = U.view(alice, snap)
            vu2 = U.view(alice, snap)
            va2 = U.view(boss, snap)

        # 1. 原始共享 snap 零原地修改
        self.assertEqual(json.dumps(snap, ensure_ascii=False, sort_keys=True), snap_before)

        # 2. 管理员全量明细（且 colors/proj_meta 自动覆盖仅排队项目 bob-secret-proj）
        for va in (va1, va2):
            pitems = va["pool"]["pools"][0]["queue"]["items"]
            self.assertEqual([x["name"] for x in pitems], ["bob_secret_job", "alice_job_1", "bob_backlog_secret"])
            self.assertEqual(pitems[0]["est_host"], "secret-borrow")
            self.assertIn("bob-secret-proj", va["colors"])
            self.assertIn("bob-secret-proj", va["proj_meta"])
        self._assert_queue_privacy(vu1, vu2, secret_tokens, st1, T0)
        self._assert_truncated_queue(snap, alice, secret_tokens)

        # 7. _anon_waiting 保留 stale=True 标记且零泄露；collect._normalize_overview_waiting 对旧快照非原地补齐 state/gpu_n
        from labmon import collect as C
        anon_stale = U._anon_waiting({**raw_waiting[0], "stale": True}, vis_hosts={"h1"}, vis_pools={"a100"})
        self.assertIs(anon_stale.get("stale"), True)
        self.assertNotIn("bob_secret_job", json.dumps(anon_stale, ensure_ascii=False))
        legacy_snap = {"hosts": [{"id": "h1", "status": {"waiting": [
            {"kind": "queue", "project": "alice-proj", "name": "old_w", "why": "要 2 张 GPU，显存不够", "pos": {"n": 1}},
        ]}}]}
        norm_snap = C._normalize_overview_waiting(legacy_snap)
        self.assertNotIn("state", legacy_snap["hosts"][0]["status"]["waiting"][0])
        nw0 = norm_snap["hosts"][0]["status"]["waiting"][0]
        self.assertEqual((nw0["state"], nw0["gpu_n"]), ("vram", 2))

    def test_legacy_shared_inference_and_hold_host_visibility(self):
        T0 = 1_760_000_000.0
        # 5. 旧版 worker（waiting 未写 shared）自动按 shared_lists 推断 shared；不可见池 id 在匿名行中收紧为 True 不泄露
        st_infer = {
            "t": T0, "info": {"gpus": []}, "running": [], "external": [], "gpu_procs": [],
            "shared_lists": [
                {"root": "/data/bob/ultra-secret", "jobs": "jobs/vis.txt", "project": "bob-secret-proj", "pool": "a100"},
                {"root": "/data/bob/ultra-secret", "jobs": "jobs/hid.txt", "project": "bob-secret-proj", "pool": "secret-pool-id"},
            ],
            "waiting": [
                {"kind": "queue", "project": "bob-secret-proj", "name": "j_vis", "root": "/data/bob/ultra-secret", "queue": "jobs/vis.txt",
                 "gpu_n": 1, "why": "显存不够", "since": T0 - 60, "pos": {"n": 1, "barrier": False}},
                {"kind": "queue", "project": "bob-secret-proj", "name": "j_hid", "root": "/data/bob/ultra-secret", "queue": "jobs/hid.txt",
                 "gpu_n": 1, "why": "显存不够", "since": T0 - 30, "pos": {"n": 2, "barrier": False}},
            ],
            "queues": [], "todo": [], "overrides": [], "plan": {"t": T0, "lanes": []},
        }
        cleaned_u = U._clean_host({"id": "b_aid", "status": st_infer}, {"alice-proj"}, admin=False, vis_hosts={"h1", "b_aid"}, vis_pools={"a100"})
        w_u = cleaned_u["status"]["waiting"]
        self.assertEqual(w_u[0]["shared"], "a100")
        self.assertIs(w_u[1]["shared"], True)
        self.assertNotIn("secret-pool-id", json.dumps(cleaned_u, ensure_ascii=False))

        # 6. _clean_waiting_row 裁剪不可见 pos.hold_host，保留可见 hold_host，且绝不原地污染原快照（双序零污染）
        raw_w = {"kind": "queue", "project": "alice-proj", "name": "a_wait", "why": "显存不够", "since": T0 - 5 * 3600,
                 "pos": {"n": 1, "barrier": False, "hold_host": "secret-hold-host"}}
        c_user = U._clean_waiting_row(raw_w, {"alice-proj"}, vis_hosts={"h1", "h2"})
        self.assertNotIn("hold_host", c_user["pos"])
        self.assertEqual(raw_w["pos"]["hold_host"], "secret-hold-host")
        c_admin = U._clean_waiting_row(raw_w, {"alice-proj"}, vis_hosts=None)
        self.assertEqual(c_admin["pos"]["hold_host"], "secret-hold-host")

    def _ram_shrink_host(self, T0):
        return {
            "id": "h1", "label": "节点 1", "worker_up": True,
            "status": {
                "t": T0, "host": "h1",
                "info": {"gpus": [{"i": 0, "uuid": "GPU-0", "total": 40960.0, "used": 1000.0, "free": 39960.0}]},
                "room": {"ram": 30.0, "margin": 8.0, "gpus": {"GPU-0": 39960.0}, "cpu": 12.0, "cpu_cap": 16,
                         "ram_shrink_off": "物理内存水位偏高", "ram_oom_until": T0 + 3600},
                "running": [
                    {
                        "kind": "queue", "project": "bob-secret-proj", "name": "bob_ram_secret", "root": "/data/bob/sec", "queue": "jobs/b.txt",
                        "pid": 101, "t0": T0 - 2000, "gpus": ["GPU-0"], "tag": "bob_secret_tag", "hold": False, "excl": None,
                        "est": {"ram": 32.0, "ram_src": "提示值", "vram": 4.0, "src": "提示值", "cpus": 2, "cpu_src": "提示值"},
                        "acct": {"ram": 8.0, "vram": 4096, "cpu": 2.0},
                        "ram_shrunk": {"from": 32.0, "to": 8.0, "peak": 2.0},
                        "ram_fit": {"peak": 2.0, "ram": 32.0, "sug": 4, "by": "tag", "cls": "bob_secret_tag"},
                        "use": {"t": T0, "ram": 2.0, "ram_peak": 2.0, "ram_pk0": T0 - 2000, "ram_peak_t": T0 - 700, "ram_peak_ref": 2.0},
                    },
                    {
                        "kind": "queue", "project": "alice-proj", "name": "alice_run_1", "root": "/data/alice/p", "queue": "jobs/a.txt",
                        "pid": 102, "t0": T0 - 2000, "gpus": ["GPU-0"], "tag": "alice_tag", "hold": False, "excl": None,
                        "est": {"ram": 24.0, "ram_src": "提示值", "vram": 4.0, "src": "提示值", "cpus": 2, "cpu_src": "提示值"},
                        "acct": {"ram": 6.0, "vram": 4096, "cpu": 2.0},
                        "ram_shrunk": {"from": 24.0, "to": 6.0, "peak": 2.0},
                        "use": {"t": T0, "ram": 2.0, "ram_peak": 2.0, "ram_pk0": T0 - 2000, "ram_peak_t": T0 - 700, "ram_peak_ref": 2.0},
                    },
                ],
                "external": [], "gpu_procs": [], "queues": [], "todo": [], "overrides": [], "plan": {"t": T0, "lanes": []},
                "waiting": [
                    {
                        "kind": "queue", "project": "bob-secret-proj", "name": "bob_wait_secret", "tag": "bob_secret_tag",
                        "root": "/data/bob/sec", "queue": "jobs/b.txt", "gpu_n": 1, "code": "ram_est",
                        "why": "内存不够：要 24.0 GiB（提示值）+ 余量 8.0 GiB；实际物理内存充裕，是在跑的 1 个手写 ram= 任务记账共 30 GiB",
                        "since": T0 - 16000, "start": T0 + 600,
                        "pos": {"n": 1, "barrier": True, "hold_host": "h1"},
                    },
                    {
                        "kind": "queue", "project": "alice-proj", "name": "alice_wait_1", "tag": "alice_tag",
                        "root": "/data/alice/p", "queue": "jobs/a.txt", "gpu_n": 1, "code": "ram_est",
                        "why": "内存不够：要 20.0 GiB（提示值）+ 余量 8.0 GiB；实际物理内存充裕",
                        "since": T0 - 15000, "start": T0 + 900,
                        "pos": {"n": 2, "barrier": False, "hold_host": "h1"},
                    },
                ],
            },
        }

    def test_live_ram_shrink_and_waiting_dual_order_isolation(self):
        """同进程「先管理员后普通用户 / 先普通用户后管理员」双序投影零污染；
        他人运行中 ram_shrunk / ram_fit / use.ram_pk0 与等待中 ram_est 原文 / tag 彻底剥离，
        本人条目完整保留，room.ram_oom_until 在视图层剥离且原快照零原地篡改。"""
        T0 = 1_795_120_000
        raw_host = self._ram_shrink_host(T0)
        orig_frozen = copy.deepcopy(raw_host)

        # 序 1：先管理员后普通用户
        va1 = U._clean_host(raw_host, {"alice-proj"}, admin=True)
        vu1 = U._clean_host(raw_host, {"alice-proj"}, admin=False)
        # 序 2：先普通用户后管理员
        vu2 = U._clean_host(raw_host, {"alice-proj"}, admin=False)
        va2 = U._clean_host(raw_host, {"alice-proj"}, admin=True)

        self.assertEqual(raw_host, orig_frozen, "双序投影绝不可原地污染原共享快照")
        self.assertEqual(va1, va2)
        self.assertEqual(vu1, vu2)

        for vu in (vu1, vu2):
            blob = json.dumps(vu, ensure_ascii=False)
            for tok in ("bob-secret-proj", "bob_ram_secret", "bob_wait_secret", "bob_secret_tag", "ram_pk0", "ram_oom_until"):
                if tok == "ram_pk0":
                    continue   # 仅检查他人条目不含 ram_pk0，本人条目照常保留
                self.assertNotIn(tok, blob, f"普通用户视图泄露敏感信息：{tok}")
            r_other, r_own = vu["status"]["running"]
            self.assertTrue(r_other["other"])
            self.assertEqual(r_other["acct"]["ram"], 8.0)
            self.assertNotIn("ram_shrunk", r_other)
            self.assertNotIn("ram_fit", r_other)
            self.assertNotIn("ram_pk0", r_other["use"])
            self.assertEqual(r_own["ram_shrunk"], {"from": 24.0, "to": 6.0, "peak": 2.0})

            w_other, w_own = vu["status"]["waiting"]
            self.assertEqual((w_other["other"], w_other["state"], w_other["why"], w_other["pos"]),
                             (True, "ram", "等待可用内存", {"n": 1, "barrier": True}))
            self.assertNotIn("tag", w_other)
            self.assertNotIn("hold_host", w_other["pos"])
            self.assertEqual((w_own["state"], w_own["pos"]["hold_host"]), ("ram", "h1"))

        for va in (va1, va2):
            self.assertNotIn("ram_oom_until", va["status"]["room"])
            self.assertEqual(va["status"]["room"]["ram_shrink_off"], "物理内存水位偏高")
            self.assertEqual(va["status"]["running"][0]["ram_shrunk"], {"from": 32.0, "to": 8.0, "peak": 2.0})
            self.assertEqual(va["status"]["waiting"][0]["state"], "ram")
            self.assertEqual(va["status"]["waiting"][0]["pos"]["hold_host"], "h1")

    def _room_hold_host(self, T0, bob_slug, alice_slug):
        return {
            "id": "gpu4-a", "label": "4卡节点 A", "worker_up": True,
            "status": {
                "t": T0, "host": "gpu4-a",
                "info": {"gpus": [
                    {"i": 0, "uuid": "GPU-0", "name": "NVIDIA A100", "total": 40960.0, "used": 22528.0, "free": 18432.0, "util": 88},
                    {"i": 1, "uuid": "GPU-1", "name": "NVIDIA A100", "total": 40960.0, "used": 14336.0, "free": 26624.0, "util": 62},
                    {"i": 2, "uuid": "GPU-2", "name": "NVIDIA A100", "total": 40960.0, "used": 600.0, "free": 40360.0, "util": 0},
                    {"i": 3, "uuid": "GPU-3", "name": "NVIDIA A100", "total": 40960.0, "used": 100.0, "free": 40860.0, "util": 0},
                ]},
                "room": {
                    "ram": 64.0, "margin": 8.0,
                    "ram_oom_until": T0 + 1800,
                    "holds": {
                        f"{bob_slug}|bob_4gpu_secret": {"cards": ["GPU-3"], "until": T0 + 1200},
                        f"{alice_slug}|alice_excl_1": {"cards": ["GPU-2"], "until": T0 + 600},
                    },
                    "gholds": {
                        "bob_gang_key": {
                            "gang": ["bob-secret-proj", "bob_secret_gang"],
                            "name": "bob_gang_member",
                            "until": T0 + 900,
                            "job": {"project": "bob-secret-proj", "name": "bob_gang_member", "gpus": ["GPU-2", "GPU-3"]},
                        },
                    },
                },
                "pool_holds": [["/data/bob/secret_repo/jobs/secret_4gpu.txt", "bob_4gpu_secret"]],
                "running": [
                    {
                        "kind": "queue", "project": "bob-secret-proj", "name": "bob_mp2_secret",
                        "root": "/data/bob/secret_repo", "queue": "jobs/secret_4gpu.txt",
                        "pid": 201, "t0": T0 - 900, "gpus": ["GPU-0", "GPU-1"], "gpu_n": 2,
                        "hold": False, "excl": "gpu",
                        "use": {
                            "vram": 36864, "vram_peak": 38912, "vram_card_peak": 24576,
                            "vram_by": {"GPU-0": 22528, "GPU-1": 14336},
                            "ram": 28.0, "ram_peak": 30.0, "cores": 8.0, "cores_peak": 12.0, "nproc": 4,
                        },
                    },
                ],
                "external": [], "gpu_procs": [], "queues": [], "todo": [], "overrides": [], "plan": {"t": T0, "lanes": []},
                "waiting": [
                    {
                        "kind": "queue", "project": "bob-secret-proj", "name": "bob_4gpu_secret",
                        "root": "/data/bob/secret_repo", "queue": "jobs/secret_4gpu.txt",
                        "gpu_n": 4, "excl": "gpu", "shared": "mix", "code": "xgpu_wait",
                        "why": "要 4 张独占卡，正在等 GPU-0/1 腾空（涉及 /data/bob/secret_repo）",
                        "since": T0 - 300, "start": T0 + 1200, "pos": {"n": 1, "barrier": True},
                    },
                    {
                        "kind": "queue", "project": "alice-proj", "name": "alice_excl_1",
                        "root": "/data/alice/repo", "queue": "jobs/a_excl.txt",
                        "gpu_n": 1, "excl": "gpu", "code": "xgpu_wait",
                        "why": "要独占卡，等当前卡腾空",
                        "since": T0 - 120, "start": T0 + 600, "pos": {"n": 2, "barrier": False},
                    },
                ],
            },
        }

    def _assert_member_holds(self, vu1, vs1, T0):
        # 2) 同池普通用户：绝不泄露他人任何敏感标识；本人留卡保留归属，他人留卡严格脱敏
        for view_u, own_visible in ((vu1, True), (vs1, False)):
            blob = json.dumps(view_u, ensure_ascii=False)
            for secret in ("bob-secret-proj", "bob_4gpu_secret", "bob_mp2_secret", "bob_gang_member", "bob_secret_gang", "secret_repo", "secret_4gpu"):
                self.assertNotIn(secret, blob, f"普通用户视图泄露敏感字样：{secret}")
            if not own_visible:
                for secret in ("alice-proj", "alice_excl_1", "/data/alice"):
                    self.assertNotIn(secret, blob, f"陌生用户视图泄露他人字样：{secret}")
            rm = view_u["status"]["room"]
            self.assertNotIn("holds", rm)
            self.assertNotIn("gholds", rm)
            self.assertNotIn("pool_holds", view_u["status"])
            hs = rm["hold_summary"]
            self.assertEqual(len(hs), 3)
            other_excl = next(x for x in hs if x["kind"] == "excl" and x["card_indices"] == [3])
            self.assertTrue(other_excl["other"])
            self.assertEqual(other_excl["label"], "为 4 卡独占任务排空留卡")
            self.assertEqual(other_excl["until"], T0 + 1200)
            for forbidden in ("project", "name", "gang", "key", "root", "queue", "job"):
                self.assertNotIn(forbidden, other_excl)
            other_gang = next(x for x in hs if x["kind"] == "gang")
            self.assertTrue(other_gang["other"])
            self.assertEqual(other_gang["label"], "为 2 卡成组任务排空留卡")
            alice_h = next(x for x in hs if x["kind"] == "excl" and x["card_indices"] == [2])
            if own_visible:
                self.assertFalse(alice_h["other"])
                self.assertEqual(alice_h["project"], "alice-proj")
                self.assertEqual(alice_h["name"], "alice_excl_1")
            else:
                self.assertTrue(alice_h["other"])
                self.assertNotIn("project", alice_h)
            # _anon_job 保留纯数字 vram_by 且零泄名
            run0 = view_u["status"]["running"][0]
            self.assertTrue(run0["other"])
            self.assertEqual(run0["use"]["vram_by"], {"GPU-0": 22528, "GPU-1": 14336})
            self.assertEqual(run0["use"]["vram_card_peak"], 24576)

    def test_room_hold_summary_privacy_and_dual_order_isolation(self):
        """#889 PR3：room.holds / room.gholds / pool_holds 脱敏摘要与双序隔离：
        - 管理员正常视图保留完整归属与预计腾空时刻；管理员带 exclude_projs 时剥离隐藏私有项目留卡；
        - 普通用户（同池成员与无关陌生用户）彻底剥离原始 room.holds / room.gholds（含路径 slug、任务名、成组名），
          仅输出脱敏 room.hold_summary（本人留卡见归属，他人留卡仅见「为 4 卡独占任务排空留卡」等安全文案）；
        - _anon_job 保留纯数字 use.vram_by 供前端逐卡显存拆分且零泄名；
        - _anon_waiting 透传白名单 nofit_reason 枚举并映射安全短文案，拒绝未知值与原始 why 泄漏；
        - 管理员→普通用户 / 普通用户→管理员 双顺序零原地污染原共享快照。"""
        from labmon.worker.queue import qslug
        T0 = 1_795_120_000
        bob_slug = qslug("/data/bob/secret_repo", "jobs/secret_4gpu.txt")
        alice_slug = qslug("/data/alice/repo", "jobs/a_excl.txt")
        raw_host = self._room_hold_host(T0, bob_slug, alice_slug)
        orig_frozen = copy.deepcopy(raw_host)

        # 双顺序投影：管理员→普通用户（同池）→陌生普通用户 vs 陌生普通用户→普通用户→管理员
        va1 = U._clean_host(raw_host, {"alice-proj"}, admin=True)
        vu1 = U._clean_host(raw_host, {"alice-proj"}, admin=False)
        vs1 = U._clean_host(raw_host, {"carol-proj"}, admin=False)
        ve1 = U._clean_host(raw_host, {"alice-proj"}, admin=True, exclude_projs={"bob-secret-proj"})

        vs2 = U._clean_host(raw_host, {"carol-proj"}, admin=False)
        vu2 = U._clean_host(raw_host, {"alice-proj"}, admin=False)
        va2 = U._clean_host(raw_host, {"alice-proj"}, admin=True)

        self.assertEqual(raw_host, orig_frozen, "room_hold_summary 与 _clean_host 绝不可原地污染原共享快照")
        self.assertEqual(va1, va2)
        self.assertEqual(vu1, vu2)
        self.assertEqual(vs1, vs2)

        # 1) 管理员完整可见
        adm_room = va1["status"]["room"]
        self.assertIn("holds", adm_room)
        self.assertIn("gholds", adm_room)
        self.assertNotIn("ram_oom_until", adm_room)
        adm_hs = adm_room["hold_summary"]
        self.assertEqual(len(adm_hs), 3)
        bob_h = next(x for x in adm_hs if x.get("name") == "bob_4gpu_secret")
        self.assertEqual((bob_h["other"], bob_h["project"], bob_h["gpu_n"], bob_h["card_indices"], bob_h["pool"], bob_h["until"]),
                         (False, "bob-secret-proj", 4, [3], True, T0 + 1200))
        self.assertIn("bob-secret-proj/bob_4gpu_secret", bob_h["label"])

        self._assert_member_holds(vu1, vs1, T0)

        # 3) 管理员带 exclude_projs 时同步剔除隐藏私有项目的原始 holds/gholds 并脱敏 hold_summary
        ve_room_blob = json.dumps(ve1["status"]["room"], ensure_ascii=False)
        for secret in ("bob-secret-proj", "bob_4gpu_secret", "bob_gang_member", "bob_secret_gang"):
            self.assertNotIn(secret, ve_room_blob)
        self.assertEqual(len(ve1["status"]["room"]["hold_summary"]), 3)
        self.assertTrue(next(x for x in ve1["status"]["room"]["hold_summary"] if x["card_indices"] == [3])["other"])

    def test_anonymous_waiting_reason_allowlist(self):
        # 4) _anon_waiting 透传白名单 nofit_reason 且屏蔽未知枚举与原始主机名
        w_drain = U._anon_waiting({
            "project": "bob-secret-proj", "name": "b4", "gpu_n": 4, "state": "nofit",
            "nofit_reason": "drain", "why": "gpu4-a 正在 drain 维护",
        })
        self.assertEqual((w_drain["nofit_reason"], w_drain["why"]), ("drain", "匹配规格的主机维护/排空中"))
        self.assertNotIn("gpu4-a", json.dumps(w_drain, ensure_ascii=False))
        w_bad = U._anon_waiting({
            "project": "bob-secret-proj", "name": "b4", "gpu_n": 4, "state": "nofit",
            "nofit_reason": "secret_host_xyz", "why": "secret_host_xyz 离线",
        })
        self.assertNotIn("nofit_reason", w_bad)
        self.assertNotIn("secret_host_xyz", json.dumps(w_bad, ensure_ascii=False))

    def _write_eta_hosts(self):
        hosts_toml = """
[pools.shared]
label = "共有池"
hosts = ["h1"]
members = ["alice", "bob"]

[[hosts]]
id = "h1"
label = "池节点 1"
ssh = "h1"
worker_home = "/data/w"
"""
        (self.tmp / "hosts.toml").write_text(hosts_toml)

    def _eta_status(self, T0):
        raw_reasons = [
            {"k": "host_cut", "n": 1, "at": int(T0 + 3600), "secret": "bob-private-host"},
            {"k": "evil_kind", "n": 9, "text": "bob-secret-proj"},
            {"k": "static_cap", "sub": "ram", "n": 5},
        ]
        return {
            "t": T0, "host": "h1",
            "info": {"gpus": [{"i": 0, "uuid": "G0", "name": "A100", "total": 40960, "free": 20480}]},
            "running": [
                {"project": "alice-p", "name": "a_run", "t0": T0 - 600, "gpus": ["G0"], "prog_min": 120},
                {"project": "bob-secret-proj", "name": "bob_run", "t0": T0 - 600, "gpus": ["G0"], "prog_min": 240},
            ],
            "waiting": [], "queues": [], "todo": [],
            "plan": {"t": T0, "lanes": [
                {"root": "/data/alice", "queue": "q.txt", "project": "alice-p", "kind": "queue",
                 "jobs": [{"name": "a_next", "t0": T0 + 600, "t1": T0 + 1200, "after": [["bob-secret-proj", "bob_run"]]}],
                 "stuck": None, "eta_reasons": copy.deepcopy(raw_reasons)},
                {"root": "/data/bob", "queue": "b.txt", "project": "bob-secret-proj", "kind": "queue",
                 "jobs": [], "stuck": None, "eta_reasons": [{"k": "fair_share", "n": 2}]},
            ]},
        }

    def test_eta_reasons_and_prog_min_privacy_both_orders(self):
        """#920：plan.lanes[].eta_reasons 白名单清洗拷贝与 running[].prog_min 匿名剥离，同进程双序零泄露且不原地改共享快照。"""
        from labmon import overview as O
        from labmon import config as CF

        T0 = 1_760_000_000.0
        self._write_eta_hosts()
        boss = U.Ident("boss", "admin", frozenset({"read", "project", "admin"}), "session", "kb")
        alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "ka")
        st = self._eta_status(T0)
        with mock.patch("labmon.users._read", return_value={"users": {"boss": {"role": "admin"}, "alice": {"role": "user"}}}), \
             mock.patch("labmon.users.owner_of", side_effect=lambda p, *_: "alice" if p == "alice-p" else ("bob" if p == "bob-secret-proj" else None)), \
             mock.patch("labmon.projects.registered", return_value={"alice-p": {}, "bob-secret-proj": {}}):
            hcfg = {h["id"]: h for h in CF.active_hosts()}
            sd = self.tmp / "state" / "overview"
            sd.mkdir(parents=True, exist_ok=True)
            entry = O._host_entry(hcfg["h1"], {"t": T0, "worker": st}, None, False, None, sd, T0)
            entry["status"] = st
            snap = {
                "generated": T0, "hosts": [entry],
                "projects": [{"id": "alice-p", "owner": "alice"}, {"id": "bob-secret-proj", "owner": "bob"}],
                "archived": [], "colors": {}, "regs": [], "occ": {}, "sched": None,
                "disk": None, "fleet": None, "pool": None, "notices": [], "wake": [],
                "lan": {"ok": True}, "server": {"role": "primary"},
            }
            snap_orig = copy.deepcopy(snap)
            va1, vu1 = U.view(boss, snap), U.view(alice, snap)
            vu2, va2 = U.view(alice, snap), U.view(boss, snap)
        # 共享快照未被原地修改
        self.assertEqual(snap, snap_orig)
        for vu in (vu1, vu2):
            dump = json.dumps(vu, ensure_ascii=False)
            self.assertNotIn("bob-secret-proj", dump)
            self.assertNotIn("bob-private-host", dump)
            self.assertNotIn("evil_kind", dump)
            st_u = vu["hosts"][0]["status"]
            # 普通用户保留本人 prog_min，他人任务经 _anon_job 剥离 prog_min
            own_r = [j for j in st_u["running"] if not j.get("other")]
            oth_r = [j for j in st_u["running"] if j.get("other")]
            self.assertEqual(own_r[0].get("prog_min"), 120)
            self.assertNotIn("prog_min", oth_r[0])
            # 本人推演车道 eta_reasons 经白名单清洗：剔除 evil_kind 与 secret 字段
            lanes_u = st_u["plan"]["lanes"]
            self.assertEqual(len(lanes_u), 1)
            self.assertEqual(lanes_u[0]["eta_reasons"], [
                {"k": "host_cut", "n": 1, "at": int(T0 + 3600)},
                {"k": "static_cap", "n": 5, "sub": "ram"},
            ])
        for va in (va1, va2):
            st_a = va["hosts"][0]["status"]
            self.assertEqual(len(st_a["plan"]["lanes"]), 2)
            self.assertEqual(len(st_a["running"]), 2)

    def test_p2a_eta_hi_dual_order_privacy_and_collect_aggregation(self):
        """P2a：eta_hi 透传汇总（probe -> collect._shared_view/_lane/_lanes）与 users._clean_plan_lane 双序隐私隔离。"""
        import copy, time
        from labmon import collect as CL, config as CF, overview as O, probe as PR
        T0 = float(int(time.time()))
        # 1) probe.worker_view 与 collect.parse_gpu_queue / _shared_view 透传校验（含非数字/倒挂过滤）
        st_f = self.tmp / "st.json"
        st_f.write_text(json.dumps({
            "t": T0, "queues": [{"root": "/d/a", "jobs": "q.txt", "par": 1}],
            "plan": {"t": T0, "lanes": [{"root": "/d/a", "queue": "q.txt", "jobs": [{"name": "j1", "t0": T0, "t1": T0 + 1800}], "eta_hi": T0 + 5400}]},
        }), encoding="utf-8")
        wv = PR.worker_view(str(st_f), 600)
        wk = next(iter(wv.values()))
        self.assertEqual(wk["eta_hi"], int(T0 + 5400))
        ln_p, _ = CL.parse_gpu_queue({"jobs": [{"name": "j1"}], "marks": {}, "log_tail": [], "lock_alive": False, "current": [], "worker": wk}, T0)
        self.assertEqual(ln_p["eta_hi"], int(T0 + 5400))
        # 2) 项目级 snap["eta_hi"] 取主导口径 max(eta_hi or eta_ts)，且仅 > all_done_ts 时写入；paused 屏蔽
        cfg = {"id": "p1", "title": "P1", "interval": 60, "refresh": 60, "groups": [], "auto_groups": False,
               "alerts": {"gpu_idle_util": 5, "gpu_idle_min": 15, "stale_min": 10, "log_silent_min": 30},
               "hosts": [{"id": "h1", "label": "H1", "ssh": "h1", "returned": None}], "queues": [
                   {"id": "l1", "label": "L1", "host": "h1", "type": "gpu_queue", "root": "/d/a", "jobs": "q1.txt", "discover": False, "hide_done_hours": 24},
                   {"id": "l2", "label": "L2", "host": "h1", "type": "gpu_queue", "root": "/d/a", "jobs": "q2.txt", "discover": False, "hide_done_hours": 24}]}
        base_q = {"marks": {}, "log_tail": [], "lock_alive": False, "current": []}
        raw = {"h1": {"ok": True, "queues": {
            "l1": {**base_q, "jobs": [{"name": "a1"}], "worker": {"plan": {"a1": {"t0": T0, "t1": T0 + 3600}}, "eta_hi": T0 + 7200}},
            "l2": {**base_q, "jobs": [{"name": "b1"}], "worker": {"plan": {"b1": {"t0": T0, "t1": T0 + 5400}}, "eta_hi": T0 + 5000}}}}}
        snap_c = {"hosts": [{"id": "h1", "ok": True, "gpus": []}], "lanes": [], "jobs": [], "alerts": []}
        CL._lanes(cfg, snap_c, {}, raw, T0)
        by_l = {x["id"]: x for x in snap_c["lanes"]}
        self.assertEqual((by_l["l1"].get("eta_hi"), by_l["l2"].get("eta_hi"), snap_c.get("eta_hi")), (int(T0 + 7200), None, int(T0 + 7200)))
        # 3) users._clean_plan_lane 双序隐私隔离 + 零原地修改（非法/倒挂/stuck 剥离，他人车道过滤）
        (self.tmp / "hosts.toml").write_text('[pools.shared]\nlabel="池"\nhosts=["h1"]\nmembers=["alice","bob"]\n\n[[hosts]]\nid="h1"\nlabel="H1"\nssh="h1"\nworker_home="/data/w"\n', encoding="utf-8")
        boss = U.Ident("boss", "admin", frozenset({"read", "project", "admin"}), "session", "kb")
        alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "ka")
        st_u = {"t": T0, "host": "h1", "info": {"gpus": []}, "running": [], "waiting": [], "queues": [], "todo": [],
                "plan": {"t": T0, "lanes": [
                    {"project": "alice-p", "jobs": [{"name": "a1", "t0": T0, "t1": T0 + 1800}], "stuck": None, "eta_hi": T0 + 5400},
                    {"project": "alice-p", "jobs": [{"name": "a2", "t0": T0, "t1": T0 + 1800}], "stuck": None, "eta_hi": "<script>bob</script>"},
                    {"project": "bob-p", "jobs": [{"name": "b1", "t0": T0, "t1": T0 + 1800}], "stuck": None, "eta_hi": T0 + 9000}]}}
        with mock.patch("labmon.users._read", return_value={"users": {"boss": {"role": "admin"}, "alice": {"role": "user"}}}), \
             mock.patch("labmon.users.owner_of", side_effect=lambda p, *_: "alice" if p == "alice-p" else ("bob" if p == "bob-p" else None)), \
             mock.patch("labmon.projects.registered", return_value={"alice-p": {}, "bob-p": {}}):
            entry = O._host_entry(CF.active_hosts()[0], {"t": T0, "worker": st_u}, None, False, None, self.tmp, T0)
            entry["status"] = st_u
            ov = {"generated": T0, "hosts": [entry], "projects": [{"id": "alice-p", "owner": "alice"}, {"id": "bob-p", "owner": "bob"}],
                  "archived": [], "colors": {}, "regs": [], "occ": {}, "sched": None, "disk": None, "fleet": None, "pool": None, "notices": [], "wake": [], "lan": {"ok": True}}
            orig = copy.deepcopy(ov)
            va1, vu1 = U.view(boss, ov), U.view(alice, ov)
            vu2, va2 = U.view(alice, ov), U.view(boss, ov)
        self.assertEqual(ov, orig)
        for vu in (vu1, vu2):
            lns = vu["hosts"][0]["status"]["plan"]["lanes"]
            self.assertEqual([(l.get("eta_hi")) for l in lns], [int(T0 + 5400), None, None])
            self.assertNotIn("bob-p", json.dumps(vu, ensure_ascii=False))
        self.assertEqual([len(v["hosts"][0]["status"]["plan"]["lanes"]) for v in (va1, va2)], [3, 3])


class SlotHoldTest(UsersBase, SmallTest):
    def setUp(self):
        super().setUp()
        from labmon.worker.queue import qslug
        T0 = 1_795_120_000
        bob_slug = qslug("/data/bob/secret_repo", "jobs/secret_4gpu.txt")
        self.now = T0
        self.bob_slug = bob_slug
        # 5) 回归 #152：按真实 worker write_status() 结构（waiting 无 key/id）构造双 hold（队列 + slot:）：
        #    - 管理员带 exclude_projs 时，隐藏私有 slot 与无 waiting 佐证的未知归属 hold 一律保守剔除（fail-closed）；
        #    - 普通用户 Alice 自己的 slot 留卡与同机他人队列留卡共存时，精准识别本人 slot 并脱敏他人队列。
        self.slot_host = {
            "id": "gpu4-slot", "label": "4卡节点 Slot", "worker_up": True,
            "status": {
                "t": T0, "host": "gpu4-slot",
                "info": {"gpus": [{"i": i, "uuid": f"GS-{i}", "name": "NVIDIA A100", "total": 40960.0, "used": 100.0} for i in range(4)]},
                "room": {
                    "ram": 64.0, "margin": 8.0,
                    "holds": {
                        f"{bob_slug}|bob_q_secret": {"cards": ["GS-3"], "until": T0 + 1200},
                        "slot:bob-secret-slot-id": {"cards": ["GS-2"], "until": T0 + 900},
                    },
                },
                "queues": [{"root": "/data/bob/secret_repo", "jobs": "jobs/secret_4gpu.txt", "project": "bob-secret-proj"}],
                "shared_lists": [{"root": "/data/bob/shared_repo", "jobs": "jobs/serial_4gpu.txt", "project": "bob-secret-proj", "pool": "mix"}],
                "running": [], "external": [], "gpu_procs": [], "todo": [], "overrides": [], "plan": {"t": T0, "lanes": []},
                "waiting": [
                    # 真实 write_status() 输出不含 "key" 也不含 "id"
                    {"kind": "slot", "queue": None, "root": None, "project": "bob-secret-proj", "name": "bob_slot_job",
                     "gpu_n": 2, "excl": "gpu", "code": "xgpu_wait", "why": "等 2 张独占卡", "since": T0 - 100},
                ],
            },
        }

    def test_slot_hold_exclusion_and_queue_owner(self):
        ve_slot = U._clean_host(self.slot_host, {"alice-proj"}, admin=True, exclude_projs={"bob-secret-proj"})
        ve_slot_blob = json.dumps(ve_slot["status"]["room"], ensure_ascii=False)
        for sec in ("bob-secret-proj", "bob-secret-slot-id", "bob_q_secret", "bob_slot_job"):
            self.assertNotIn(sec, ve_slot_blob, f"exclude_projs 下不得泄漏原始 hold 键或任务名：{sec}")
        self.assertNotIn("holds", ve_slot["status"]["room"])
        self.assertTrue(all(x["other"] for x in ve_slot["status"]["room"]["hold_summary"]))
        # 无 exclude_projs 管理员可凭真实 queues["jobs"] 反查出归属项目
        va_slot = U._clean_host(self.slot_host, {"alice-proj"}, admin=True)
        hs_bob_q = next(x for x in va_slot["status"]["room"]["hold_summary"] if x["card_indices"] == [3])
        self.assertEqual((hs_bob_q["other"], hs_bob_q["project"]), (False, "bob-secret-proj"))

    def test_serial_hold_and_cross_user_queue_isolation(self):
        from labmon.worker.queue import qslug
        # 6) 回归 #159：真实上游 queues/shared_lists 的 "jobs" 键 + par=1 串行留卡（无 "|"）反查 + 跨用户防泄漏/防错绑
        bob_serial_slug = qslug("/data/bob/shared_repo", "jobs/serial_4gpu.txt")
        serial_host = copy.deepcopy(self.slot_host)
        serial_host["status"]["waiting"] = []
        serial_host["status"]["room"]["holds"] = {bob_serial_slug: {"cards": ["GS-3"], "until": self.now + 1200}}
        va_ser = U._clean_host(serial_host, {"alice-proj"}, admin=True)
        self.assertEqual((va_ser["status"]["room"]["hold_summary"][0]["other"], va_ser["status"]["room"]["hold_summary"][0]["project"]),
                         (False, "bob-secret-proj"))
        ve_ser = U._clean_host(serial_host, {"alice-proj"}, admin=True, exclude_projs={"bob-secret-proj"})
        self.assertNotIn("holds", ve_ser["status"]["room"])
        self.assertTrue(ve_ser["status"]["room"]["hold_summary"][0]["other"])

        # 跨用户防泄漏 A/B/C：Bob 的队列留卡暂不在 waiting 且无 queues 佐证，而同机有 Alice 的 queue_excl / slot_excl / 同名 queue_excl 时，
        # 绝不可误绑到 Alice（既不可在 exclude_projs 下泄漏 Bob 原始 holds 键，也不可在 Alice 视角下错标 other=False）
        for case_name, bob_hold_key, alice_wait in (
            ("queue_vs_alice_queue", f"{self.bob_slug}|bob_secret_job",
             {"kind": "queue", "root": "/data/alice/repo", "queue": "jobs/a_excl.txt", "project": "alice-proj",
              "name": "alice_excl_job", "gpu_n": 2, "excl": "gpu", "code": "xgpu_wait", "why": "等 2 卡", "since": self.now - 80}),
            ("queue_vs_alice_slot", f"{self.bob_slug}|bob_secret_job",
             {"kind": "slot", "root": None, "queue": None, "project": "alice-proj",
              "name": "alice_slot_job", "gpu_n": 2, "excl": "gpu", "code": "xgpu_wait", "why": "等 2 卡", "since": self.now - 80}),
            ("serial_vs_alice_queue", bob_serial_slug,
             {"kind": "queue", "root": "/data/alice/repo", "queue": "jobs/a_excl.txt", "project": "alice-proj",
              "name": "alice_excl_job", "gpu_n": 2, "excl": "gpu", "code": "xgpu_wait", "why": "等 2 卡", "since": self.now - 80}),
            ("same_name_diff_slug", f"{self.bob_slug}|train",
             {"kind": "queue", "root": "/data/alice/repo", "queue": "jobs/a_excl.txt", "project": "alice-proj",
              "name": "train", "gpu_n": 2, "excl": "gpu", "code": "xgpu_wait", "why": "等 2 卡", "since": self.now - 80}),
        ):
            leak_host = copy.deepcopy(self.slot_host)
            leak_host["status"]["queues"] = []
            leak_host["status"]["shared_lists"] = []
            leak_host["status"]["room"]["holds"] = {bob_hold_key: {"cards": ["GS-3"], "until": self.now + 1200}}
            leak_host["status"]["waiting"] = [alice_wait]
            ve_leak = U._clean_host(leak_host, {"alice-proj"}, admin=True, exclude_projs={"bob-secret-proj"})
            self.assertNotIn("holds", ve_leak["status"]["room"], f"{case_name}: exclude_projs 下误留原始 holds")
            self.assertNotIn("secret_repo", json.dumps(ve_leak["status"]["room"], ensure_ascii=False), f"{case_name}: 泄露 Bob 路径")
            self.assertNotIn("shared_repo", json.dumps(ve_leak["status"]["room"], ensure_ascii=False), f"{case_name}: 泄露 Bob 路径")
            self.assertTrue(ve_leak["status"]["room"]["hold_summary"][0]["other"], f"{case_name}: exclude_projs 未 fail-closed")
            vu_leak = U._clean_host(leak_host, {"alice-proj"}, admin=False)
            hs_leak = vu_leak["status"]["room"]["hold_summary"][0]
            self.assertTrue(hs_leak["other"], f"{case_name}: 普通用户视图把 Bob 留卡误标为 Alice 本人")
            self.assertNotIn("project", hs_leak, f"{case_name}: 错填他人留卡 project")
            self.assertNotIn("name", hs_leak, f"{case_name}: 错填他人留卡 name")

    def test_gang_hold_card_count(self):
        # 真实 worker acct_job 的 gholds 字段 ngpu（无 gpu_n、无卡片列表）正确识别卡数
        gh_host = copy.deepcopy(self.slot_host)
        gh_host["status"]["waiting"] = []
        gh_host["status"]["room"] = {
            "ram": 64.0, "margin": 8.0,
            "gholds": {
                "g1": {"gang": ["bob-secret-proj", "g_real"], "name": "m1", "until": self.now + 900,
                       "job": {"project": "bob-secret-proj", "name": "m1", "gpus": [], "ngpu": 4, "excl": "gpu"}},
            },
        }
        vu_gh = U._clean_host(gh_host, {"alice-proj"}, admin=False)
        self.assertEqual((vu_gh["status"]["room"]["hold_summary"][0]["gpu_n"], vu_gh["status"]["room"]["hold_summary"][0]["label"]),
                         (4, "为 4 卡成组任务排空留卡"))

    def test_todo_hold_and_mismatched_slot(self):
        from labmon.worker.queue import qslug
        # 7) 回归 #163：真实 worker todo（queue 为路径串、jobs 为待跑任务名列表）正确反查 slug_proj 且绝不把 list 串化为脏键；
        #    显式带不匹配 id/key 的 slot 等待项绝不跨槽位误绑
        todo_slug = qslug("/data/bob/todo_repo", "jobs/todo_4gpu.txt")
        todo_host = copy.deepcopy(self.slot_host)
        todo_host["status"]["queues"] = []
        todo_host["status"]["shared_lists"] = []
        todo_host["status"]["waiting"] = []
        todo_host["status"]["todo"] = [
            {"project": "bob-secret-proj", "root": "/data/bob/todo_repo", "queue": "jobs/todo_4gpu.txt", "jobs": ["t1", "t2"]},
        ]
        todo_host["status"]["room"]["holds"] = {todo_slug: {"cards": ["GS-3"], "until": self.now + 1200}}
        idx_todo = U._index_hold_waits(todo_host["status"])
        self.assertEqual(idx_todo["slug_proj"], {todo_slug: "bob-secret-proj"})
        va_todo = U._clean_host(todo_host, {"alice-proj"}, admin=True)
        self.assertEqual((va_todo["status"]["room"]["hold_summary"][0]["other"], va_todo["status"]["room"]["hold_summary"][0]["project"]),
                         (False, "bob-secret-proj"))
        ve_todo = U._clean_host(todo_host, {"alice-proj"}, admin=True, exclude_projs={"bob-secret-proj"})
        self.assertNotIn("holds", ve_todo["status"]["room"])
        self.assertTrue(ve_todo["status"]["room"]["hold_summary"][0]["other"])

        mismatch_slot = copy.deepcopy(self.slot_host)
        mismatch_slot["status"]["queues"] = []
        mismatch_slot["status"]["shared_lists"] = []
        mismatch_slot["status"]["room"]["holds"] = {"slot:bob-secret-id": {"cards": ["GS-2"], "until": self.now + 900}}
        mismatch_slot["status"]["waiting"] = [
            {"kind": "slot", "id": "alice-other-id", "queue": None, "root": None, "project": "alice-proj",
             "name": "alice_slot", "gpu_n": 2, "excl": "gpu", "code": "xgpu_wait", "why": "等 2 卡", "since": self.now - 50},
        ]
        ve_ms = U._clean_host(mismatch_slot, {"alice-proj"}, admin=True, exclude_projs={"bob-secret-proj"})
        self.assertNotIn("holds", ve_ms["status"]["room"])
        self.assertTrue(ve_ms["status"]["room"]["hold_summary"][0]["other"])
        vu_ms = U._clean_host(mismatch_slot, {"alice-proj"}, admin=False)
        self.assertTrue(vu_ms["status"]["room"]["hold_summary"][0]["other"])
        self.assertNotIn("project", vu_ms["status"]["room"]["hold_summary"][0])

    def test_orphan_and_owned_slot_holds(self):
        # 无法证实归属的孤儿 hold 在带 exclude_projs 时同样保守剔除且标 other=True
        orphan_host = copy.deepcopy(self.slot_host)
        orphan_host["status"]["waiting"] = []
        orphan_host["status"]["queues"] = []
        orphan_host["status"]["room"]["holds"] = {"slot:unmatched-secret": {"cards": ["GS-1"], "until": self.now + 600}}
        ve_orp = U._clean_host(orphan_host, {"alice-proj"}, admin=True, exclude_projs={"bob-secret-proj"})
        self.assertNotIn("holds", ve_orp["status"]["room"])
        self.assertNotIn("unmatched-secret", json.dumps(ve_orp["status"]["room"], ensure_ascii=False))
        self.assertTrue(ve_orp["status"]["room"]["hold_summary"][0]["other"])

        # Alice 自己的 slot 留卡与 Bob 队列留卡同机共存（waiting 均无 key/id）
        alice_slot_host = copy.deepcopy(self.slot_host)
        alice_slot_host["status"]["room"]["holds"] = {
            f"{self.bob_slug}|bob_q_secret": {"cards": ["GS-3"], "until": self.now + 1200},
            "slot:alice-slot-1": {"cards": ["GS-2"], "until": self.now + 600},
        }
        alice_slot_host["status"]["waiting"] = [
            {"kind": "queue", "queue": "jobs/secret_4gpu.txt", "root": "/data/bob/secret_repo",
             "project": "bob-secret-proj", "name": "bob_q_secret", "gpu_n": 4, "excl": "gpu", "code": "xgpu_wait", "why": "等 4 卡", "since": self.now - 200},
            {"kind": "slot", "queue": None, "root": None, "project": "alice-proj", "name": "alice_slot_job",
             "gpu_n": 2, "excl": "gpu", "code": "xgpu_wait", "why": "等 2 卡", "since": self.now - 100},
        ]
        vu_slot = U._clean_host(alice_slot_host, {"alice-proj"}, admin=False)
        vu_hs = vu_slot["status"]["room"]["hold_summary"]
        hs_alice = next(x for x in vu_hs if x["card_indices"] == [2])
        hs_bob = next(x for x in vu_hs if x["card_indices"] == [3])
        self.assertEqual((hs_alice["other"], hs_alice["project"], hs_alice["name"], hs_alice["gpu_n"]),
                         (False, "alice-proj", "alice_slot_job", 2))
        self.assertEqual((hs_bob["other"], hs_bob["label"]), (True, "为 4 卡独占任务排空留卡"))
        self.assertNotIn("bob_q_secret", json.dumps(vu_slot, ensure_ascii=False))

    def test_free_gpu_count_after_host_redaction(self):
        # 8) 熔断清盘回归（PR #911 comment 4852030922）：原始快照与 _clean_host 脱敏快照在全部 GPU 阻断源上严格等价：
        #    - 他人 excl="host"（仅绑 1 卡）脱敏后保留 excl="host" 且不泄名，原始与脱敏视图 _free_gpu_count 均为 0；
        #    - room.holds 剥离后由 hold_summary 承接，叠加 room.owner 与 room.unacct，原始与脱敏视图 _free_gpu_count 严格一致
        from labmon import pool as PL
        xh_raw = copy.deepcopy(self.slot_host)
        xh_raw["status"]["running"] = [{
            "kind": "queue", "project": "bob-secret-proj", "name": "bob_xhost_1g",
            "root": "/data/bob/secret_repo", "queue": "jobs/secret_4gpu.txt",
            "pid": 301, "t0": self.now - 300, "gpus": ["GS-0"], "gpu_n": 1, "hold": False, "excl": "host", "use": {},
        }]
        xh_raw["status"]["room"] = {"ram": 64.0, "margin": 8.0, "owner": [], "unacct": []}
        xh_raw["status"]["waiting"] = []
        xh_user = U._clean_host(xh_raw, {"alice-proj"}, admin=False)
        self.assertEqual(xh_user["status"]["running"][0]["excl"], "host")
        self.assertTrue(xh_user["status"]["running"][0]["other"])
        self.assertNotIn("bob_xhost_1g", json.dumps(xh_user, ensure_ascii=False))
        self.assertEqual(PL._free_gpu_count(xh_raw["status"]), 0)
        self.assertEqual(PL._free_gpu_count(xh_user["status"]), 0)

        mix_blk = copy.deepcopy(self.slot_host)
        mix_blk["status"]["running"] = []
        mix_blk["status"]["waiting"] = []
        mix_blk["status"]["room"] = {
            "ram": 64.0, "margin": 8.0,
            "owner": ["GS-0"],
            "unacct": ["GS-1"],
            "holds": {f"{self.bob_slug}|bob_q_secret": {"cards": ["GS-2"], "until": self.now + 600}},
        }
        mix_user = U._clean_host(mix_blk, {"alice-proj"}, admin=False)
        self.assertNotIn("holds", mix_user["status"]["room"])
        self.assertEqual(PL._free_gpu_count(mix_blk["status"]), 1)
        self.assertEqual(PL._free_gpu_count(mix_user["status"]), 1, "脱敏视图剥离原始 holds 后经 hold_summary 必须与原始快照 _free_gpu_count 严格等价")

    def test_legacy_hold_normalization(self):
        # 显式 hold=False 不被 _anon_job / _clean_own_job / admin _clean_host / collect 离线规范化覆写；
        # 缺 hold 键的旧快照任务在所有视角统一按 worker.pure.is_hold 补齐布尔 hold 且绝不原地污染共享快照
        self.assertFalse(U._anon_job({"name": "hold_gpu", "gpus": ["GS-0"], "hold": False})["hold"])
        self.assertTrue(U._anon_job({"name": "hold_gpu", "gpus": ["GS-0"]})["hold"])
        legacy_run_hold = {"kind": "queue", "project": "alice-proj", "name": "hold_gpu_legacy", "gpus": ["GS-0"], "use": {}}
        legacy_run_false = {"kind": "queue", "project": "alice-proj", "name": "hold_gpu_real", "gpus": ["GS-1"], "hold": False, "use": {}}
        legacy_ext_hold = {"kind": "external", "project": "bob-secret-proj", "name": "pause_slot", "gpus": ["GS-2"], "use": {}}
        legacy_host = copy.deepcopy(self.slot_host)
        legacy_host["status"]["running"] = [legacy_run_hold, legacy_run_false]
        legacy_host["status"]["external"] = [legacy_ext_hold]
        legacy_adm = U._clean_host(legacy_host, {"alice-proj"}, admin=True)
        self.assertIs(legacy_adm["status"]["running"][0]["hold"], True)
        self.assertIs(legacy_adm["status"]["running"][1]["hold"], False)
        self.assertIs(legacy_adm["status"]["external"][0]["hold"], True)
        self.assertNotIn("hold", legacy_run_hold, "管理员视图补齐 hold 不得原地修改共享快照")
        self.assertNotIn("hold", legacy_ext_hold, "管理员视图补齐 external.hold 不得原地修改共享快照")
        legacy_own = U._clean_host(legacy_host, {"alice-proj"}, admin=False)
        self.assertIs(legacy_own["status"]["running"][0]["hold"], True)
        self.assertIs(legacy_own["status"]["running"][1]["hold"], False)
        self.assertIs(legacy_own["status"]["external"][0]["hold"], True)
        self.assertNotIn("hold", legacy_run_hold, "普通用户本人任务视图补齐 hold 不得原地修改共享快照")
        from labmon import collect as C
        ov_legacy = {"hosts": [legacy_host]}
        ov_norm = C._normalize_overview_waiting(ov_legacy)
        self.assertIs(ov_norm["hosts"][0]["status"]["running"][0]["hold"], True)
        self.assertIs(ov_norm["hosts"][0]["status"]["running"][1]["hold"], False)
        self.assertIs(ov_norm["hosts"][0]["status"]["external"][0]["hold"], True)
        self.assertNotIn("hold", legacy_run_hold, "离线渲染规范化补齐 hold 不得原地修改调用方数据")

    def test_host_exclusive_holds_block_all_cards(self):
        from labmon import pool as PL
        # 复审回归（PR #911 comment 4853023450）：成组留卡 gholds 以 excl="host" 仅申请 1 卡或 0 卡（job.gpus 不写 "*"）
        # 以及 holds 命中 excl="host" 时，原始/管理员/普通用户脱敏三视角必须统一为全卡留卡（all_cards=True、cards=["*"]、全卡下标），
        # 且 _free_gpu_count 恒为 0、普通用户零泄名
        for case_name, g_gpus, g_ngpu in (("1卡整机成组留卡", ["GS-0"], 1), ("0卡整机成组留卡", [], 0)):
            gh_xh = copy.deepcopy(self.slot_host)
            gh_xh["status"]["running"] = []
            gh_xh["status"]["waiting"] = []
            gh_xh["status"]["room"] = {
                "ram": 64.0, "margin": 8.0,
                "gholds": {
                    "gx": {
                        "gang": ["bob-secret-proj", "secret_gang_xh"], "name": "bob_gang_xh", "until": self.now + 1200,
                        "job": {"project": "bob-secret-proj", "name": "bob_gang_xh", "gpus": g_gpus, "ngpu": g_ngpu, "excl": "host", "hold": False},
                    },
                },
            }
            gh_adm = U._clean_host(gh_xh, {"alice-proj"}, admin=True)
            gh_usr = U._clean_host(gh_xh, {"alice-proj"}, admin=False)
            for tag, view in (("admin", gh_adm), ("user", gh_usr)):
                hs_list = view["status"]["room"].get("hold_summary") or []
                self.assertEqual(len(hs_list), 1, f"{case_name} ({tag}) 应产出 1 条全卡留卡摘要")
                hs = hs_list[0]
                self.assertTrue(hs["all_cards"], f"{case_name} ({tag}) excl=host 必须置 all_cards=True: {hs}")
                self.assertEqual(hs["cards"], ["*"], f"{case_name} ({tag}) cards 应归一为 ['*']")
                self.assertEqual(hs["card_indices"], [0, 1, 2, 3], f"{case_name} ({tag}) 应覆盖全机 4 张卡")
                self.assertEqual(hs["excl"], "host")
            self.assertEqual(gh_usr["status"]["room"]["hold_summary"][0]["label"], "为独占整机成组任务排空留卡")
            usr_dump = json.dumps(gh_usr, ensure_ascii=False)
            self.assertNotIn("bob_gang_xh", usr_dump)
            self.assertNotIn("secret_gang_xh", usr_dump)
            self.assertNotIn("bob-secret-proj", usr_dump)
            self.assertEqual(PL._free_gpu_count(gh_xh["status"]), 0, f"{case_name}: 原始快照 _free_gpu_count 必须为 0")
            self.assertEqual(PL._free_gpu_count(gh_adm["status"]), 0, f"{case_name}: 管理员视图 _free_gpu_count 必须为 0")
            self.assertEqual(PL._free_gpu_count(gh_usr["status"]), 0, f"{case_name}: 普通用户视图 _free_gpu_count 必须为 0")

        # holds 命中 excl="host"（显式 v.excl 或关联 waiting.excl）同样必须升级为 all_cards=True 且 _free_gpu_count=0
        h_xh = copy.deepcopy(self.slot_host)
        h_xh["status"]["running"] = []
        h_xh["status"]["waiting"] = [{"key": "k_xh", "project": "bob-secret-proj", "name": "bob_w_xh", "excl": "host", "gpu_n": 1}]
        h_xh["status"]["room"] = {"ram": 64.0, "margin": 8.0, "holds": {"k_xh": {"cards": ["GS-0"], "until": self.now + 900}}}
        h_xh_usr = U._clean_host(h_xh, {"alice-proj"}, admin=False)
        self.assertTrue(h_xh_usr["status"]["room"]["hold_summary"][0]["all_cards"])
        self.assertEqual(h_xh_usr["status"]["room"]["hold_summary"][0]["card_indices"], [0, 1, 2, 3])
        self.assertEqual((PL._free_gpu_count(h_xh["status"]), PL._free_gpu_count(h_xh_usr["status"])), (0, 0))


class HostOperationTest(UsersBase, MediumTest):
    def _write_operation_hosts(self):
        hosts_toml = """
[pools.shared]
label = "共有池"
hosts = ["pool-a"]
members = ["alice"]

[[hosts]]
id = "pool-a"
label = "池节点 A"
ssh = "pool-a"
worker_home = "/data/w"

[[hosts]]
id = "other-b"
label = "其他节点 B"
ssh = "other-b"
worker_home = "/data/w"
"""
        (self.tmp / "hosts.toml").write_text(hosts_toml)

    def test_view_host_op_projection_and_dual_order_isolation(self):
        """真实上游 overview._host_entry() + overview.health() 构造在途操作主机：普通用户仅见可见算力池主机通用状态，双序调用零串缓存零污染（#562）。"""
        from labmon import overview as O
        from fixtures import fake_op

        self._write_operation_hosts()
        boss = U.Ident("boss", "admin", frozenset({"read", "project", "admin"}), "session", "kb")
        alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "ka")
        with mock.patch("labmon.users._read", return_value={"users": {
            "boss": {"role": "admin"},
            "alice": {"role": "user"},
        }}):
            from labmon import config as CF
            hcfg = {h["id"]: h for h in CF.active_hosts()}
            raw = {"pool-a": (None, "ssh 超时"), "other-b": (None, "ssh 超时")}
            sd = self.tmp / "state" / "overview"
            sd.mkdir(parents=True, exist_ok=True)
            entries = [O._host_entry(hcfg[k], raw[k][0], raw[k][1], False, None, sd, T0) for k in ("pool-a", "other-b")]
            with fake_op(["pool-a", "other-b"], kind="swap"):
                O.health(entries, hcfg, T0, fleet_ids=set())
            snap = {
                "generated": T0, "hosts": entries, "projects": [], "archived": [],
                "colors": {}, "regs": [], "occ": {}, "sched": None,
                "disk": None, "fleet": None, "pool": None, "notices": [], "wake": [],
                "lan": {"ok": True}, "server": {"role": "primary"},
            }
            # 序 1：先管理员后普通用户
            va1 = U.view(boss, snap)
            vu1 = U.view(alice, snap)
            # 序 2：先普通用户后管理员
            vu2 = U.view(alice, snap)
            va2 = U.view(boss, snap)

        for va in (va1, va2):
            by_a = {h["id"]: h for h in va["hosts"]}
            self.assertEqual(set(by_a), {"pool-a", "other-b"})
            self.assertEqual((by_a["pool-a"]["op_kind"], by_a["pool-a"]["op_label"]), ("swap", "换人中"))
            self.assertEqual(by_a["pool-a"]["health"]["why"], "正在换人")
        for vu in (vu1, vu2):
            by_u = {h["id"]: h for h in vu["hosts"]}
            self.assertEqual(set(by_u), {"pool-a"})  # 不可见的 other-b 不得泄露
            self.assertEqual((by_u["pool-a"]["op_kind"], by_u["pool-a"]["op_label"]), ("maint", "维护中"))
            self.assertEqual(by_u["pool-a"]["health"]["why"], "维护中")
        # 共享 snap 原对象未被原地修改
        self.assertEqual((snap["hosts"][0]["op_kind"], snap["hosts"][0]["op_label"]), ("swap", "换人中"))
        self.assertEqual(snap["hosts"][0]["health"]["why"], "正在换人")


class P2bPrivacyIsolationTest(UsersBase, SmallTest):
    """Issue #920 P2b 私有队列摘要与跨池代理车道隐私隔离回归（SmallTest）。"""

    def test_p2b_priv_and_proxy_lane_privacy_isolation(self):
        """P2b：shared_room.priv 剥离、跨池 proxy 车道隐私过滤、probe/other_load/active_projects 隔离。"""
        import copy, time
        from labmon import config as CF, overview as O, probe as PR
        from labmon.worker import pure as WP
        T0 = float(int(time.time()))
        (self.tmp / "hosts.toml").write_text(
            '[pools.p1]\nlabel="池1"\nhosts=["h1"]\nmembers=["alice","bob"]\n\n'
            '[[hosts]]\nid="h1"\nlabel="H1"\nssh="h1"\nworker_home="/data/w"\n', encoding="utf-8")
        boss = U.Ident("boss", "admin", frozenset({"read", "project", "admin"}), "session", "kb")
        alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "ka")
        st_u = {
            "t": T0, "host": "h1", "info": {"gpus": []}, "running": [], "waiting": [], "queues": [], "todo": [],
            "shared_room": {"cards": [[0, 48000, 48000, ""]], "ng": 1, "jobs": [], "nrun": 0,
                            "priv": [{"p": "bob-secret-priv", "s": int(T0), "j": [[3, 1, 20.0, 4.0, 2.0, None, None, 30.0, 36.0, "", {"nm": "secret_priv_job"}]]}]},
            "plan": {"t": T0, "lanes": [
                {"project": "alice-p", "root": "/d/a", "queue": "q.txt", "shared": "domain", "fc": True, "proxy": True,
                 "jobs": [{"name": "a1", "t0": T0, "t1": T0 + 1800, "after": [["bob-secret-priv", "secret_priv_job"]]}], "stuck": None},
                {"project": "bob-secret-priv", "root": "/d/b", "queue": "secret.txt", "shared": "domain", "fc": True, "proxy": True,
                 "jobs": [{"name": "b1", "t0": T0, "t1": T0 + 1800}], "stuck": None},
            ]},
        }
        # probe.worker_view / overview.status_active_projects / pure.other_load 均不泄露或误归属
        st_f = self.tmp / "st_p2b.json"
        st_f.write_text(json.dumps(st_u), encoding="utf-8")
        self.assertNotIn("secret_priv_job", json.dumps(PR.worker_view(str(st_f), 600), ensure_ascii=False))
        self.assertEqual(O.status_active_projects(st_u), set())
        self.assertEqual(WP.other_load(st_u, "alice-p"), {"running": 0, "queued": 0, "until": None})
        with mock.patch("labmon.users._read", return_value={"users": {"boss": {"role": "admin"}, "alice": {"role": "user"}}}), \
             mock.patch("labmon.users.owner_of", side_effect=lambda p, *_: "alice" if p == "alice-p" else ("bob" if p == "bob-secret-priv" else None)), \
             mock.patch("labmon.projects.registered", return_value={"alice-p": {}, "bob-secret-priv": {}}):
            entry = O._host_entry(CF.active_hosts()[0], {"t": T0, "worker": st_u}, None, False, None, self.tmp, T0)
            entry["status"] = st_u
            ov = {"generated": T0, "hosts": [entry], "projects": [{"id": "alice-p", "owner": "alice"}, {"id": "bob-secret-priv", "owner": "bob"}],
                  "archived": [], "colors": {}, "regs": [], "occ": {}, "sched": None, "disk": None, "fleet": None, "pool": None, "notices": [], "wake": [], "lan": {"ok": True}}
            orig = copy.deepcopy(ov)
            va1, vu1 = U.view(boss, ov), U.view(alice, ov)
            vu2, va2 = U.view(alice, ov), U.view(boss, ov)
        self.assertEqual(ov, orig)
        for v in (va1, va2, vu1, vu2):
            self.assertNotIn("shared_room", v["hosts"][0]["status"])
        for vu in (vu1, vu2):
            dump = json.dumps(vu, ensure_ascii=False)
            self.assertNotIn("bob-secret-priv", dump)
            self.assertNotIn("secret_priv_job", dump)
            lns = vu["hosts"][0]["status"]["plan"]["lanes"]
            self.assertEqual(len(lns), 1)
            self.assertEqual(lns[0]["jobs"][0]["after"], [[None, "他人任务"]])

    def test_pool_user_stats_redaction_and_my_stat_projection(self):
        """#1120/#1130：管理员得完整 user_stats；普通成员只见同池人员汇总，禁止账号与项目标识。"""
        from labmon import config as CF
        self.admin()
        for key in ("amy", "bob", "carol", "dave"):
            fixtures.add_account(key, "user", person=key.title())
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "kb")
        amy = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "ka")
        carol = U.Ident("carol", "user", frozenset({"read", "project"}), "session", "kc")
        outsider = U.Ident("dave", "user", frozenset({"read"}), "session", "kd")
        pm = {"a100": {"id": "a100", "host_id": "pool:a100", "label": "A100 池", "hosts": ["h1"], "active_hosts": ["h1"],
                       "members": ["amy", "bob", "carol"], "member_weights": {"amy": 2}, "exclusive": True, "worker_home": "/data/w"}}
        snap = {
            "generated": 1000.0, "hosts": [], "projects": [], "regs": [], "occ": {}, "sched": None, "disk": None, "fleet": None,
            "pool": {"pools": [{
                "id": "a100", "host_id": "pool:a100", "label": "A100 池", "exclusive": True,
                "members": ["amy", "bob", "carol"], "member_weights": {"amy": 2},
                "shares": [
                    {"user": "amy", "name": "Amy", "weight": 2, "pct": 50.0, "admin": False},
                    {"user": "bob", "name": "Bob", "weight": 1, "pct": 25.0, "admin": False},
                    {"user": "carol", "name": "Carol", "weight": 1, "pct": 25.0, "admin": False},
                ],
                "active_w": 3.0,
                "user_stats": [
                    {"user": "bob", "name": "Bob", "pk": "pk-bob", "gpus": 5.0, "running": 4, "queued": 7, "weight": 1, "deserved": 2.0, "active": True, "admin": False},
                    {"user": "amy", "name": "Amy", "pk": "pk-amy", "gpus": 3.0, "running": 2, "queued": 1, "weight": 2, "deserved": 4.0, "active": True, "admin": False},
                    {"user": "carol", "name": "Carol", "pk": "pk-carol", "gpus": 0.0, "running": 0, "queued": 0, "weight": 1, "deserved": 2.0, "active": False, "admin": False},
                ],
                "hosts": [], "online": 1, "total": 1, "gpus": 8, "free_gpus": 0, "running": 6, "queued": 8,
                "queue": {"lists": 1, "claims": {}, "backlog": 0, "items": []},
            }]},
        }
        with mock.patch.object(CF, "pools", return_value=pm):
            va = U.view(boss, snap)
            vu_amy = U.view(amy, snap, U.Access({"p-amy"}, {"h1"}, {"h1"}))
            vu_carol = U.view(carol, snap, U.Access(set(), {"h1"}, {"h1"}))
            vu_out = U.view(outsider, snap, U.Access(set(), set(), set()))
        self.assertEqual(len(va["pool"]["pools"][0]["user_stats"]), 3)
        self.assertEqual(va["pool"]["pools"][0]["active_w"], 3.0)
        pa = vu_amy["pool"]["pools"][0]
        for hidden_k in ("members", "shares", "member_weights"):
            self.assertNotIn(hidden_k, pa)
        self.assertEqual(pa["active_w"], 3.0)
        self.assertEqual(pa["my_stat"], {"gpus": 3.0, "running": 2, "queued": 1, "weight": 2, "deserved_all": 4.0, "deserved_active": 5.3})
        self.assertEqual(pa["user_stats"], [
            {"other": True, "name": "Bob", "gpus": 5.0, "running": 4, "queued": 7, "weight": 1, "deserved": 2.0, "active": True},
            {"self": True, "user": "amy", "name": "Amy", "gpus": 3.0, "running": 2, "queued": 1, "weight": 2, "deserved": 4.0, "active": True},
            {"other": True, "name": "Carol", "gpus": 0.0, "running": 0, "queued": 0, "weight": 1, "deserved": 2.0, "active": False},
        ])
        for secret in ("bob", "carol", "pk-amy", '"pk"', '"admin"', '"members"', '"shares"', '"member_weights"'):
            self.assertNotIn(secret, json.dumps(pa, ensure_ascii=False))
        pc = vu_carol["pool"]["pools"][0]
        self.assertEqual([r.get("user") for r in pc["user_stats"]], [None, None, "carol"])
        self.assertEqual([r["name"] for r in pc["user_stats"]], ["Bob", "Amy", "Carol"])
        self.assertIsNone(vu_out["pool"])

    def test_pool_member_stats_legacy_and_wildcard_fallback(self):
        """#1130：同分他人行仅按显示名排序；老快照缺 user_stats 不伪造；全员池 * 本人未入表由 my_stat 兜底。"""
        from labmon import config as CF
        fixtures.add_account("zoe", "admin", person="Zoe")
        for key, person in (("bob", "Bob"), ("idle_hi", "IdleHi"), ("amy", "AmyDisplay")):
            fixtures.add_account(key, "user", person=person)
        amy = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "ka")
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1"], "active_hosts": ["h1"],
                     "members": ["*"], "member_weights": {}, "exclusive": True, "worker_home": "/data/w"}}
        snap = {
            "generated": 1000.0, "hosts": [], "projects": [], "regs": [], "occ": {}, "sched": None, "disk": None, "fleet": None,
            "pool": {"pools": [{
                "id": "p1", "host_id": "pool:p1", "label": "池1", "exclusive": True,
                "members": ["*"], "member_weights": {"zoe": 3, "bob": 1}, "active_w": 4.0, "total_w": 4.0,
                "user_stats": [
                    {"user": "zoe", "name": "Zoe", "pk": "pk-z", "gpus": 2.0, "running": 9, "queued": 1, "weight": 3, "deserved": 6.0, "active": True, "admin": True},
                    {"user": "bob", "name": "Bob", "pk": "pk-b", "gpus": 2.0, "running": 1, "queued": 1, "weight": 1, "deserved": 2.0, "active": True, "admin": False},
                    {"user": "idle_hi", "name": "IdleHi", "pk": "pk-i", "gpus": 0.0, "running": 0, "queued": 0, "weight": 5, "deserved": 4.0, "active": False, "admin": False},
                ],
                "hosts": [], "online": 1, "total": 1, "gpus": 10, "free_gpus": 6, "running": 10, "queued": 2,
                "queue": {"lists": 1, "claims": {}, "backlog": 0, "items": []},
            }]},
        }
        with mock.patch.object(CF, "pools", return_value=pm):
            vu = U.view(amy, snap, U.Access(set(), {"h1"}, {"h1"}))
        p_out = vu["pool"]["pools"][0]
        others = [r for r in p_out["user_stats"] if r.get("other")]
        self.assertEqual([(r["name"], r["weight"]) for r in others], [("Bob", 1), ("Zoe", 3), ("IdleHi", 5)])
        self_rows = [r for r in p_out["user_stats"] if r.get("self")]
        self.assertEqual(self_rows, [{
            "self": True, "user": "amy", "name": "AmyDisplay", "gpus": 0.0, "running": 0,
            "queued": 0, "weight": 1, "deserved": 2.0, "active": False,
        }])
        dumped = json.dumps(p_out, ensure_ascii=False)
        for secret in ("zoe", "bob", "idle_hi", '"pk"', '"admin"'):
            self.assertNotIn(secret, dumped)
        legacy = copy.deepcopy(snap)
        del legacy["pool"]["pools"][0]["user_stats"]
        with mock.patch.object(CF, "pools", return_value=pm):
            vl = U.view(amy, legacy, U.Access(set(), {"h1"}, {"h1"}))
        pl = vl["pool"]["pools"][0]
        for k in ("user_stats", "idle_other_count", "my_stat"):
            self.assertNotIn(k, pl)

    def test_pool_and_sched_clarity_fields_redaction_and_idempotency(self):
        """#1151：普通用户 view 展示同池成员姓名和顺位，绝不泄露项目与账号，二次投影幂等且跨查看者隔离。"""
        from labmon import config as CF, overview as O, pool as PO
        t_now = 1795142000.0
        um = {"amy": {"role": "user", "fleet_person": "Amy"}, "bob": {"role": "user", "fleet_person": "Bob"}}
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1"], "active_hosts": ["h1"],
                     "members": ["amy", "bob"], "member_weights": {"amy": 2}, "exclusive": True, "worker_home": "/data/w"}}
        hcfg = {"id": "h1", "label": "H1", "ssh": "root@192.0.2.15", "worker_home": "/data/w", "share": "pool"}
        st = {
            "t": t_now, "shared_pools": ["p1"], "shared_scope": {"p1": None},
            "info": {"gpus": [{"i": 0, "uuid": "G0", "name": "NVIDIA RTX A6000", "used": 16384, "total": 49140}]},
            "room": {"gpus": {"G0": 32756.0}},
            "running": [{"project": "p-bob", "name": "b_secret", "gpus": ["G0"], "hold": False, "prog": {"eta_ts": t_now + 1200}}],
            "waiting": [], "todo": [], "plan": {"lanes": []},
            "share": {"pool": "p1", "half_life_h": 24.0, "wait_cap_min": 30.0, "contended": True,
                      "use": {"p-amy": 10.0, "p-bob": 8.0}, "cuse": {"p-amy": 10.0, "p-bob": 8.0}, "weight": {}},
        }
        with tempfile.TemporaryDirectory() as td:
            e1 = O._host_entry(hcfg, {"status": st, "worker_alive": True}, None, False, None, Path(td), t_now, pool_map=pm)
            e1["worker_up"] = True
            e1["busy"] = [{"i": 0, "d1": 70.0, "d1cov": 86400}]
            owners = {"p-amy": "amy", "p-bob": "bob"}
            with mock.patch.object(CF, "all_hosts", return_value=[hcfg]), mock.patch.object(CF, "pools", return_value=pm), \
                    mock.patch.object(U, "_read", return_value={"users": um}), \
                    mock.patch.object(U, "owner_of", side_effect=lambda p, *_: owners.get(p)), \
                    mock.patch.object(O.DB, "query_usage", return_value=[]):
                snap_pool = PO.tick([e1], [], t_now, pool_map=pm)
                snap_sched = O.sched_view([e1], [{"id": "p-amy"}, {"id": "p-bob"}], t_now,
                                          sw={"weight": {}, "focus": {}, "pause": {}},
                                          people={"p-amy": "Amy", "p-bob": "Bob"}, pool_map=pm, fcfg=None)
                snap = {"generated": t_now, "hosts": [e1], "projects": [{"id": "p-amy"}, {"id": "p-bob"}],
                        "regs": [], "occ": {}, "sched": snap_sched, "disk": None, "fleet": None, "pool": snap_pool}
                amy = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "ka")
                bob = U.Ident("bob", "user", frozenset({"read", "project"}), "session", "kb")
                acc_a, acc_b = U.Access({"p-amy"}, {"h1"}, {"h1"}), U.Access({"p-bob"}, {"h1"}, {"h1"})
                vu = U.view(amy, snap, acc_a)
                p_out = vu["pool"]["pools"][0]
                self.assertEqual((p_out["crank_n"], p_out["my_stat"]["crank"], p_out["my_stat"]["puse"]), (2, 1, 10.0))
                self.assertEqual((p_out["next_free_ts"], p_out["max_card_free_mb"], p_out["util_24h"]), (int(t_now + 1200), 32756, 70.0))
                peer, = [r for r in p_out["user_stats"] if r.get("other")]
                self.assertEqual((peer["name"], peer["crank"], peer["puse"]), ("Bob", 2, 8.0))
                self.assertEqual(vu["hosts"][0]["status"]["running"][0]["person"], "Bob")
                self.assertEqual((vu["sched"]["crank_n"], len(vu["sched"]["projects"]), vu["sched"]["projects"][0]["crank"]), (2, 1, 1))
                dumped = json.dumps({"pool": vu["pool"], "sched": vu["sched"]}, ensure_ascii=False)
                for secret in ("bob", "p-bob", "b_secret"):
                    self.assertNotIn(secret, dumped)
                # 完整 U.view -> U.view：同查看者幂等，跨查看者严禁泄露上一查看者的 people_w/cpeople_w/my_stat
                vu2 = U.view(amy, vu, acc_a)
                self.assertEqual(vu2["sched"], vu["sched"])
                self.assertEqual(vu2["pool"], vu["pool"])
                vc = U.view(bob, vu, acc_b)
                self.assertEqual((vc["sched"]["projects"], vc["sched"]["crank_n"], vc["sched"]["cpeople_w"]), ([], 0, 0.0))
                self.assertEqual(("people_w" in vc["sched"], "my_unique_queued" in vc["pool"], "my_stat" in vc["pool"]["pools"][0]), (False, False, False))
                self.assertNotIn("Amy", json.dumps(vc["pool"], ensure_ascii=False))
                # 无 user_stats 的旧格式快照严禁盲目透传原 my_stat 给其他查看者
                bare = {"pools": [{"id": "p1", "host_id": "pool:p1", "label": "池1", "exclusive": True,
                                   "hosts": [], "online": 0, "total": 1, "gpus": 0, "free_gpus": 0, "running": 0, "queued": 0,
                                   "my_stat": {"puse": 19, "crank": 2, "weight": 5}}]}
                self.assertNotIn("my_stat", PO.summary(bare, bob, acc_b, pool_map=pm)["pools"][0])

    def test_pool_view_projects_shareable_and_drain_without_leaking(self):
        """#1238：真实 pool.tick -> users.view(lite=True/False) 均准确投影含保活回收的可拼卡与含他人共享积压的清队时刻且零泄露。"""
        import labmon.config as CF
        import labmon.overview as O
        import labmon.pool as PO
        t_now = 1795140700.0
        um = {"amy": {"role": "user", "fleet_person": "Amy"}, "bob": {"role": "user", "fleet_person": "Bob"}}
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1"], "active_hosts": ["h1"],
                     "members": ["amy", "bob"], "member_weights": {}, "exclusive": True, "worker_home": "/data/w"}}
        hcfg = {"id": "h1", "label": "H1", "ssh": "root@192.0.2.16", "worker_home": "/data/w", "share": "pool"}
        st = {
            "t": t_now, "shared_pools": ["p1"], "shared_scope": {"p1": None},
            "info": {"gpus": [
                {"i": 0, "uuid": "G0", "name": "A6000", "used": 26000, "total": 49140},
                {"i": 1, "uuid": "G1", "name": "A6000", "used": 40000, "total": 49140},
            ]},
            "keepalive": {"ctl": True, "stuck": None},
            "gpu_procs": [{"uuid": "G0", "owner": "keepalive", "mb": 22000.0}],
            "room": {"gpus": {"G0": 1000.0, "G1": 8192.0}},
            "running": [
                {"project": "p-bob", "name": "b_secret", "gpus": ["G0"], "hold": False, "prog": {"eta_ts": t_now + 1800}},
                {"project": "p-bob", "name": "b_secret2", "gpus": ["G1"], "hold": False, "prog": {"eta_ts": t_now + 1800}},
            ],
            "waiting": [], "todo": [],
            "plan": {"t": t_now, "lanes": [
                {"project": "p-bob", "root": "/r", "queue": "q.txt", "shared": "p1", "fc": True, "jobs": [
                    {"name": "b_secret", "run": True, "t0": t_now - 300, "t1": t_now + 1800, "gpus": [0]},
                    {"name": "b_backlog", "run": False, "t0": t_now + 1800, "t1": t_now + 6 * 3600, "host": "h1", "gpus": [0]},
                ]},
            ]},
        }
        with tempfile.TemporaryDirectory() as td:
            e1 = O._host_entry(hcfg, {"status": st, "worker_alive": True}, None, False, None, Path(td), t_now, pool_map=pm)
            e1["worker_up"] = True
            owners = {"p-amy": "amy", "p-bob": "bob"}
            with mock.patch.object(CF, "all_hosts", return_value=[hcfg]), mock.patch.object(CF, "pools", return_value=pm), \
                    mock.patch.object(U, "_read", return_value={"users": um}), \
                    mock.patch.object(U, "owner_of", side_effect=lambda p, *_: owners.get(p)):
                snap_pool = PO.tick([e1], [], t_now, pool_map=pm)
                snap = {"generated": t_now, "hosts": [e1], "projects": [{"id": "p-amy"}, {"id": "p-bob"}],
                        "regs": [], "occ": {}, "sched": None, "disk": None, "fleet": None, "pool": snap_pool}
                amy = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "ka")
                acc_a = U.Access({"p-amy"}, {"h1"}, {"h1"})
                for lite in (False, True):
                    vu = U.view(amy, snap, acc_a, lite=lite)
                    p_out = vu["pool"]["pools"][0]
                    self.assertEqual((p_out["shareable_cards"], p_out["shareable_max_free_mb"]), (2, 23000))
                    self.assertEqual((p_out["drain_ts"], p_out["drain_prep"]), (int(t_now + 6 * 3600), False))
                    # 证实他人未认领共享积压已从 host plan 裁剪，单靠前端扫 host plan 必然漏算
                    h_ends = [j.get("t1") or 0 for ln in vu["hosts"][0]["status"]["plan"]["lanes"] for j in ln.get("jobs") or []]
                    self.assertLessEqual(max(h_ends, default=0), t_now + 1800)
                    dumped = json.dumps(vu, ensure_ascii=False)
                    for secret in ("bob", "p-bob", "b_secret", "b_backlog"):
                        self.assertNotIn(secret, dumped)

    def test_clean_sched_r2_redacted_identity_archived_denom_and_private_gpu_active(self):
        """#1151 R2：空项目/仅归档二次投影幂等与跨查看者/跨角色隔离；归档独占 pk 计入 cpeople；管理员裁剪隐藏私有机不泄 gpu_active。"""
        from labmon import config as CF, overview as O
        t_now = 1795143000.0
        um = {"boss": {"role": "admin"}, "amy": {"role": "user", "fleet_person": "Amy"}, "bob": {"role": "user", "fleet_person": "Bob"}}
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h-pub"], "active_hosts": ["h-pub"],
                     "members": ["amy", "bob"], "member_weights": {"amy": 2}, "exclusive": True, "worker_home": "/data/w"}}
        h_pub = {"id": "h-pub", "label": "PUB", "worker_up": True, "pool_id": "p1", "share": "pool",
                 "status": {"t": t_now, "info": {"gpus": [{"i": 0, "uuid": "GP0", "total": 24000, "used": 0}]},
                            "running": [], "waiting": [], "plan": {"lanes": []},
                            "share": {"pool": "p1", "half_life_h": 24.0, "wait_cap_min": 30.0, "contended": True,
                                      "use": {"p-amy": 3.0, "p-arch": 1.0}, "cuse": {"p-amy": 3.0, "p-arch": 1.0}, "weight": {}}}}
        h_priv = {"id": "h-priv", "label": "PRIV", "worker_up": True, "owner": "amy",
                  "status": {"t": t_now, "info": {"gpus": [{"i": 0, "uuid": "GV0", "total": 24000, "used": 1000}]},
                             "running": [{"project": "p-amy", "name": "secret", "gpus": ["GV0"], "hold": False}],
                             "waiting": [], "plan": {"lanes": []}}}
        owners = {"p-amy": "amy", "p-arch": "bob"}
        with mock.patch.object(CF, "all_hosts", return_value=[h_pub, h_priv]), mock.patch.object(CF, "pools", return_value=pm), \
                mock.patch.object(U, "_read", return_value={"users": um}), \
                mock.patch.object(U, "owner_of", side_effect=lambda p, *_: owners.get(p)), \
                mock.patch.object(O.DB, "query_usage", return_value=[]):
            sc_raw = O.sched_view([h_pub], [{"id": "p-amy"}], t_now, sw={"weight": {}}, pool_map=pm, fcfg=None)
            snap = {"generated": t_now, "hosts": [h_pub], "projects": [{"id": "p-amy"}],
                    "regs": [{"host": "h-pub", "queues": [{"project": "p-amy"}]}], "occ": {}, "sched": sc_raw,
                    "disk": None, "fleet": None, "pool": {"pools": [{"id": "p1", "host_id": "pool:p1", "label": "池1",
                                                                    "exclusive": True, "hosts": [], "online": 1, "total": 1, "gpus": 1, "free_gpus": 1,
                                                                    "running": 0, "queued": 0, "user_stats": [{"user": "amy", "name": "Amy", "gpus": 0, "running": 0, "queued": 0, "weight": 2, "deserved": 0.7, "active": False}]}]}}
            bob = U.Ident("bob", "user", frozenset({"read", "project"}), "session", "kb")
            carol = U.Ident("carol", "user", frozenset({"read", "project"}), "session", "kc")
            boss = U.Ident("boss", "admin", frozenset({"read", "admin"}), "session", "ka")
            # 1. 归档独占 pk（bob 仅有 p-arch）保留在 cpeople_n=2, cpeople_w=3.0；仅归档项目二次投影同查看者幂等、跨 0 项目查看者归零
            snap["pool"].update(unique_queued=1, _queue_counts=[(("p1",), {"p-arch": 1})])
            vb1 = U.view(bob, snap, U.Access({"p-arch"}, {"h-pub"}, {"h-pub"}))
            self.assertEqual((vb1["pool"]["my_unique_queued"], vb1["sched"]["cpeople_n"], vb1["sched"]["cpeople_w"], vb1["sched"]["crank_n"]), (1, 2, 3.0, 2))
            vb2 = U.view(bob, vb1, U.Access({"p-arch"}, {"h-pub"}, {"h-pub"}))
            self.assertEqual((vb2["pool"]["my_unique_queued"], vb2["sched"]["cpeople_n"], vb2["sched"]["cpeople_w"], vb2["sched"]["crank_n"]), (1, 2, 3.0, 2))
            vc = U.view(carol, vb1, U.Access(set(), {"h-pub"}, {"h-pub"}))
            self.assertEqual((vc["sched"]["cpeople_n"], vc["sched"]["cpeople_w"], vc["sched"]["crank_n"]), (0, 0.0, 0))
            self.assertNotIn("people_w", vc["sched"])
            # 2. 跨角色：管理员二次投影普通用户快照时剥离 my_stat/user_stats 与 sched 脱敏统计
            va_from_u = U.view(boss, vb1)
            self.assertEqual((va_from_u["sched"]["crank_n"], "my_unique_queued" in va_from_u["pool"], "my_stat" in va_from_u["pool"]["pools"][0], "user_stats" in va_from_u["pool"]["pools"][0]), (0, False, False, False))
            # 3. 管理员裁剪隐藏私有机重算：gpu_active 归 False，同时保留归档竞争者分母且绝不让 NaN 污染者重获 #1
            sc_priv = O.sched_view([h_pub, h_priv], [{"id": "p-amy"}], t_now, sw={"weight": {}}, pool_map={}, fcfg=None)
            sc_priv["pool_only"] = False
            sc_priv["projects"][0]["gpu_active"] = True
            snap_priv = {**snap, "hosts": [h_pub, h_priv], "sched": sc_priv}
            va = U.view(boss, snap_priv)
            self.assertFalse(va["sched"]["projects"][0]["gpu_active"])
            self.assertEqual((va["sched"]["cpeople_n"], va["sched"]["crank_n"]), (2, 2))
            self.assertNotIn("_arch_comp", va["sched"])
            h_pub_nan = {**h_pub, "status": {**h_pub["status"], "share": {**h_pub["status"]["share"], "cuse": {"p-amy": float("nan"), "p-arch": 3.0}}}}
            sc_nan = O.sched_view([h_pub_nan, h_priv], [{"id": "p-amy"}], t_now, sw={"weight": {}}, pool_map={}, fcfg=None)
            sc_nan["pool_only"] = False
            sc_nan["projects"][0]["gpu_active"] = True
            va_nan = U.view(boss, {**snap, "hosts": [h_pub_nan, h_priv], "sched": sc_nan})
            self.assertEqual((va_nan["sched"]["crank_n"], va_nan["sched"]["projects"][0]["crank"]), (0, None))


class CollaborationViewTest(UsersBase, SmallTest):
    def setUp(self):
        super().setUp()
        self.who = U.Ident("amy", "user", frozenset({"read"}), "session", "a")
        self.acc = U.Access({"mine"}, {"node"}, {"node"})
        self.job = {"project": "secret-id", "name": "secret-task", "root": "/secret-path", "queue": "secret-list",
                    "t0": T0 - 600, "est_min": 1, "cmd": "secret-command", "tail": ["secret-tail"], "log": "secret-log",
                    "pid": 9876543, "acct": {"ram": 2, "unknown": "secret-acct"}}
        self.enterContext(mock.patch.object(U, "_read", return_value={"users": {
            "amy": {"role": "user", "fleet_person": "Amy"}, "bob": {"role": "user", "fleet_person": "Bob"}}}))
        self.enterContext(mock.patch.object(U, "owner_of", side_effect=lambda p, *_: {"secret-id": "bob", "mine": "amy"}.get(p)))

    def snapshot(self, st):
        from labmon import overview as O
        h = fixtures.host_entry({"id": "node", "label": "节点"}, {"t": T0, "info": {"gpus": []}, **st})
        return {"hosts": [h], "generated": T0, "occ": O.occupancy([h], [], T0 - 3600, now=T0),
                "projects": [{"id": "secret-id", "title": "secret-title", "owner": "bob"}]}

    def test_occ_estimates_and_plan_evidence_are_anonymous(self):
        job = {**self.job, "gpus": ["gpu-a"]}
        lane = {**job, "jobs": [
            {"name": job["name"], "run": True, "t0": job["t0"], "t1": T0 + 600, "est_overrun": True, "gpus": [0]},
            {"name": "job-b", "t0": T0 + 600, "t1": T0 + 1200, "est_end": True, "gpus": [0]},
        ], "more": {"par": 1, "n": 2, "from": T0 + 1200, "to": T0 + 600,
                    "extra": [[1, T0 + 480]], "hosts": {"host-hidden": 1}}}
        plan = {"t": T0 - 120, "over": 31, "reuse": "budget", "lanes": [lane]}
        snap = self.snapshot({"running": [job], "plan": plan,
                              "info": {"gpus": [{"i": 0, "uuid": "gpu-a"}, {"i": 1, "uuid": "gpu-b"}]}})
        snap["hosts"].append({**snap["hosts"][0], "id": "host-hidden"})
        snap["occ"]["host-hidden"] = snap["occ"]["node"]
        expected = {"node": {"plan_t": T0 - 120, "reuse": "budget", "plan_state": "incomplete",
                            "gap": {"kind": "par_limited", "par": 1, "cards": 2, "idle": 1,
                                    "t0": T0 - 120, "t1": T0 + 480}}}
        for v in (U.view(self.who, snap, self.acc, lite=True), U.view_occ(self.who, snap, acc=self.acc),
                  U.view_occ(self.who, snap, acc=self.acc, plan_only=True)):
            self.assertRegex(v["occ_meta"].pop("plan_version"), r"^[0-9a-f]{24}$")
            self.assertEqual(v["occ_meta"], expected)
            rows = v["occ"]["node"]
            self.assertEqual([r["est_kind"] for r in rows], ["rough"] if v.get("plan_only") else ["overrun", "rough"])
            self.assertTrue(all(r["other"] and r["p"] is None and r["lane"] is None for r in rows))
            for private in ("host-hidden", "secret-", "job-b", '"extra": [['):
                self.assertNotIn(private, json.dumps(v))

    def test_occ_rejects_unverified_gap_and_arbitrary_fields(self):
        from labmon import overview as O
        from tests.pages import snapshots
        raw = snapshots.overview_timeline_trust()
        h = raw["hosts"][0]
        rows = raw["occ"][h["id"]]
        plan = h["status"]["plan"]
        lane = plan["lanes"][0]
        self.assertEqual(O.occ_meta(h, rows)["gap"]["kind"], "par_limited")
        for more in ({}, {"n": 1}, {"to": lane["more"]["from"]}, {"extra": [[0, snapshots.NOW + 60]]}):
            changed = {**lane, "more": {**lane["more"], **more} if more else {}}
            st = {**h["status"], "plan": {**plan, "over": 31, "reuse": "queue-a", "lanes": [changed]}}
            self.assertEqual(O.occ_meta({"status": st}, rows), {"plan_t": plan["t"]})
        for t in (None, 0, True, float("nan")):
            self.assertEqual(O.occ_meta({"status": {"plan": {"t": t, "reuse": "budget"}}}, []), {})
        dirty = {"node": [{"st": "plan", "p": "proj-a", "est_kind": "queue-a"}]}
        for own in (set(), {"proj-a"}):
            self.assertNotIn("est_kind", U.clean_occ(dirty, own)["node"][0])

    def test_occ_statistical_release_keeps_real_end_unknown(self):
        job = {**self.job, "est_min": None}
        run = {"name": job["name"], "t0": job["t0"], "t1": None, "run": True, "est_end": True, "est_t1": T0 + 900}
        snap = self.snapshot({"running": [job], "plan": {"lanes": [{**job, "jobs": [run]}]}})
        v = U.view_occ(self.who, snap, acc=self.acc)
        self.assertNotIn("occ_meta", v)
        row, = v["occ"]["node"]
        self.assertEqual((row["est_kind"], row["t1"]), ("rough", T0 + 900))
        self.assertIsNone(run["t1"])

    def test_display_eta_matches_occ_and_plan(self):
        j = self.job
        lane = {**j, "jobs": [{"name": j["name"], "run": True, "t0": j["t0"], "t1": T0 + 900}]}
        q = {**j, "jobs": j["queue"], "dur": {j["name"]: {"min": 18}}}
        for tier, expected in enumerate((T0 + 1500.5, T0 + 900, T0 + 480, T0 - 540)):
            with self.subTest(tier=tier):
                prog = {"eta_ts": T0 + 1500.5, "progress": [3, 8, "secret-unit"], "eta_source": "secret-log"}
                snap = self.snapshot({"running": [{**j, "prog": prog if tier == 0 else {}}],
                                      "external": [{**j, "name": "secret-ext", "prog": prog}],
                                      "queues": [q] if tier <= 2 else [], "plan": {"lanes": [lane] if tier <= 1 else []}})
                orig = copy.deepcopy(snap)
                for lite in (True, False):
                    v = U.view(self.who, snap, self.acc, lite=lite)
                    st = v["hosts"][0]["status"]
                    row = st["running"][0]
                    self.assertEqual((row["t1"], row["person"]), (expected, "Bob"))
                    self.assertEqual((st["external"][0]["t1"], st["external"][0]["prog_pct"]), (T0 + 1500.5, 38))
                    if tier <= 1:
                        run = st["plan"]["lanes"][0]["jobs"][0]
                        self.assertEqual((run["person"], run["t1"]), ("Bob", expected))
                    self.assertEqual((v["occ"]["node"][0]["person"], v["occ"]["node"][0]["t1"]), ("Bob", max(T0, expected)))
                    self.assertEqual(v["occ"], U.view_occ(self.who, snap, acc=self.acc)["occ"])
                    self.assertNotIn("secret-", json.dumps(v))
                    self.assertNotIn("9876543", json.dumps(v))
                self.assertEqual(orig, snap)

    def test_first_running_match_and_missing_identity(self):
        lanes = [{"project": p, "jobs": [{"name": "secret-task", "run": True, "t1": ts}]}
                 for p, ts in (("secret-other", T0 + 30), ("secret-id", T0 + 90))]
        snap = self.snapshot({"running": [self.job], "plan": {"lanes": lanes}})
        st = U.view(self.who, snap, self.acc)["hosts"][0]["status"]
        self.assertEqual(st["running"][0]["t1"], T0 + 30)
        self.assertIsNone(st["plan"]["lanes"][0]["person"])
        self.assertEqual(st["plan"]["lanes"][1]["jobs"][0]["t1"], T0 + 30)

    def test_phase_suppresses_even_static_fallback(self):
        for phase in ("provisioning", "staging", "postprocess", "grace"):
            field = "phase" if phase in ("staging", "grace") else "ephemeral_phase"
            job = {**self.job, field: phase, "prog": {"eta_ts": T0 + 900}, "t1": T0 + 60}
            snap = self.snapshot({"running": [job], "plan": {"lanes": [{**job, "jobs": [{**job, "run": True}]}]}})
            v = U.view(self.who, snap, self.acc, lite=True)
            st = v["hosts"][0]["status"]
            for row in (st["running"][0], st["plan"]["lanes"][0]["jobs"][0], v["occ"]["node"][0]):
                self.assertNotIn("t1", row)
                self.assertNotIn("est_min", row)

    def test_progress_is_bounded_and_missing_eta_does_not_invent_an_end(self):
        for progress, pct in (([2, 1], 100), ([-1, 4], 0), ([1, 0], None), ([True, 3], None)):
            job = {**self.job, "est_min": None, "prog": {"progress": progress}}
            snap = self.snapshot({"running": [job]})
            v = U.view(self.who, snap, self.acc)
            row = v["hosts"][0]["status"]["running"][0]
            self.assertEqual(row.get("prog_pct"), pct)
            self.assertNotIn("prog", row)
            self.assertNotIn("t1", row)
            self.assertNotIn("t1", v["occ"]["node"][0])

    def test_barrier_strips_raw_worker_text_and_dependency(self):
        blocker = {**self.job, "gpu_n": 2, "pos": {"barrier": True, "n": 1, "until": T0 + 90}}
        own = {"project": "mine", "name": "my-job", "why": "让位：secret-id 的 secret-task",
               "pos": {"behind": ["secret-id", "secret-task"], "n": 2}, "after": [["secret-id", "secret-task"]]}
        lane = {"project": "mine", "stuck": "my-job 等的 secret-id/secret-task 跑失败了",
                "jobs": [{**own, "deps": [["secret-id", "secret-task", "any"]],
                                              "wait": [["secret-id", "secret-task"]]}]}
        snap = self.snapshot({"waiting": [own, blocker], "plan": {"lanes": [lane]}})
        v = U.view(self.who, snap, self.acc)
        mine, other = v["hosts"][0]["status"]["waiting"]
        self.assertEqual(other["person"], "Bob")
        pos = mine["pos"]
        self.assertEqual(pos["behind"], [None, "他人任务"])
        self.assertEqual((pos["behind_person"], pos["behind_gpu_n"], pos["behind_until"]), ("Bob", 2, T0 + 90))
        self.assertNotIn("secret-", json.dumps(v))

    def test_prog_steps_and_zero_leak(self):
        cases = (
            ([150, 300, "secret-epoch"], [150, 300], 50),
            ([0, 100], [0, 100], 0),
            ([1.5, 4.0], [1.5, 4], 38),
            ([2, 1], [2, 1], 100),
            ([-1, 4], None, 0),
            ([1, 0], None, None),
            ([True, 3], None, None),
            ([float("nan"), 10], None, None),
        )
        for progress, exp_steps, exp_pct in cases:
            with self.subTest(progress=progress):
                prog = {"progress": progress, "unit": "secret-unit", "text": "secret-text", "line": "secret-line"}
                snap = self.snapshot({"running": [{**self.job, "prog": prog}]})
                for lite in (True, False):
                    v = U.view(self.who, snap, self.acc, lite=lite)
                    row = v["hosts"][0]["status"]["running"][0]
                    self.assertEqual(row.get("prog_steps"), exp_steps)
                    self.assertEqual(row.get("prog_pct"), exp_pct)
                    self.assertNotIn("secret-", json.dumps(v))

    def test_history_occ_and_archived_person_zero_leak(self):
        self.enterContext(mock.patch.object(U, "owner_of", side_effect=lambda p, *_: {
            "secret-id": "bob", "secret-arch": "bob", "mine": "amy"}.get(p)))
        self.enterContext(mock.patch.object(U, "user_hosts", return_value=[{"id": "node", "ssh": "root@192.0.2.1", "users": ["amy"]}]))
        snap = self.snapshot({})
        snap["archived"] = [{"id": "secret-arch", "title": "secret-arch-title", "owner": "bob"}]
        snap["occ"] = {"node": [
            {"p": "secret-id", "n": "secret-done", "lane": "secret-lane", "t0": T0 - 3600, "t1": T0 - 1800, "g": [0], "st": "done", "after": [["secret-id", "secret-pre"]]},
            {"p": "secret-arch", "n": "secret-old", "lane": "secret-old-lane", "t0": T0 - 7200, "t1": T0 - 5400, "g": [1], "st": "failed"},
            {"p": None, "n": "secret-ext-proc", "lane": None, "t0": T0 - 1200, "t1": T0 - 600, "g": [0], "st": "done"},
        ]}
        for lite in (True, False):
            v = U.view(self.who, snap, self.acc, lite=lite)
            rows = v["occ"]["node"]
            self.assertEqual([r["person"] for r in rows], ["Bob", "Bob", None])
            self.assertTrue(all(r["other"] and r["p"] is None and r["n"] == "他人占用" and r["lane"] is None and "after" not in r for r in rows))
            self.assertNotIn("secret-", json.dumps(v))
        self.assertEqual(U.view_occ(self.who, snap, acc=self.acc)["occ"]["node"], U.view(self.who, snap, self.acc)["occ"]["node"])
        ev = U.project_events_view(self.who, {"events": {}, "occ": snap["occ"], "colors": {"mine": "#111", "secret-id": "#222"}}, snap, snap["hosts"])
        self.assertEqual([r["person"] for r in ev["occ"]["node"]], ["Bob", "Bob", None])
        self.assertNotIn("secret-", json.dumps(ev))

    def test_gpu_procs_other_job_person_zero_leak(self):
        self.enterContext(mock.patch.object(U, "_read", return_value={"users": {
            "amy": {"role": "user", "fleet_person": "Amy"},
            "bob": {"role": "user", "fleet_person": "Bob"},
            "carol": {"role": "user", "fleet_person": "Carol"},
        }}))
        self.enterContext(mock.patch.object(U, "owner_of", side_effect=lambda p, *_: {
            "secret-id": "bob", "secret-carol": "carol", "mine": "amy"}.get(p)))
        carol_job = {**self.job, "project": "secret-carol", "name": "secret-carol-task", "pid": 55501}
        snap = self.snapshot({
            "running": [self.job, carol_job, {"project": "mine", "name": "my-run", "pid": 111}],
            "gpu_procs": [
                {"uuid": "g0", "mb": 8000, "owner": "job", "project": "secret-id", "job": "secret-task", "pid": 9876543},
                {"uuid": "g0", "mb": 4000, "owner": "job", "job": "secret-carol-task", "pid": 55501},
                {"uuid": "g0", "mb": 2000, "owner": "job", "project": "unknown-proj", "job": "secret-anon", "pid": 777},
                {"uuid": "g0", "mb": 1000, "owner": "other", "comm": "secret-bin", "pid": 888},
            ],
        })
        v = U.view(self.who, snap, self.acc)
        gps = v["hosts"][0]["status"]["gpu_procs"]
        self.assertEqual([(p["owner"], p.get("person"), p["mb"]) for p in gps], [
            ("other_job", "Bob", 8000),
            ("other_job", "Carol", 4000),
            ("other_job", None, 2000),
            ("other", None, 1000),
        ])
        self.assertNotIn("secret-", json.dumps(v))

    def test_pool_admin_owner_visible_to_pool_member_and_unbound_blocked(self):
        from labmon import config as CF
        self.enterContext(mock.patch.object(U, "_read", return_value={"users": {
            "amy": {"role": "user", "fleet_person": "Amy"},
            "boss": {"role": "admin", "fleet_person": "Boss"},
            "boss2": {"role": "admin"},
            "dave": {"role": "user", "fleet_person": "Dave"},
        }}))
        self.enterContext(mock.patch.object(U, "owner_of", side_effect=lambda p, *_: {
            "secret-adm": "boss", "secret-adm2": "boss2", "secret-out": "dave", "mine": "amy"}.get(p)))
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["node"], "active_hosts": ["node"],
                     "members": ["amy"], "member_weights": {}, "exclusive": True, "worker_home": "/data/w"}}
        self.enterContext(mock.patch.object(CF, "pools", return_value=pm))
        snap = self.snapshot({"running": [
            {**self.job, "project": "secret-adm", "name": "secret-a1"},
            {**self.job, "project": "secret-adm2", "name": "secret-a2"},
            {**self.job, "project": "secret-out", "name": "secret-o1"},
        ]})
        snap["hosts"][0]["pool_id"] = "p1"
        v = U.view(self.who, snap, self.acc)
        runs = v["hosts"][0]["status"]["running"]
        self.assertEqual([r["person"] for r in runs], ["Boss", None, None])
        self.assertEqual([r["person"] for r in v["occ"]["node"]], ["Boss", None, None])
        self.assertNotIn("secret-", json.dumps(v))
        self.assertNotIn("boss2", json.dumps(v))

    def test_view_person_colors_distinct_consistent_and_zero_leak(self):
        from labmon import config as CF, fleet as F
        members = [("u1", "AA1"), ("u2", "BB2"), ("u3", "CC3"), ("u4", "DD4"), ("u5", "EE5"), ("u6", "FF6")]
        hidden_members = [("u7", "HiddenG"), ("u8", "HiddenH")]
        all_users = {"amy": {"role": "user", "fleet_person": "Amy"}, "boss": {"role": "admin", "fleet_person": "Boss"}}
        all_users.update({u: {"role": "user", "fleet_person": p} for u, p in members + hidden_members})
        owner_map = {"mine": "amy", **{f"sec-{u}": u for u, _ in members}}
        self.enterContext(mock.patch.object(U, "_read", return_value={"users": all_users}))
        self.enterContext(mock.patch.object(U, "owner_of", side_effect=lambda p, *_: owner_map.get(p)))
        self.enterContext(mock.patch.object(F, "registered_people", return_value={p: {} for _, p in members + hidden_members}))
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["node"], "active_hosts": ["node"],
                     "members": ["amy", *(u for u, _ in members)], "member_weights": {}, "exclusive": True, "worker_home": "/data/w"}}
        self.enterContext(mock.patch.object(CF, "pools", return_value=pm))
        snap = self.snapshot({"running": [{**self.job, "project": f"sec-{u}", "name": f"sec-j-{u}"} for u, _ in members]})
        snap["hosts"][0]["pool_id"] = "p1"
        snap["disk"] = {"colors": {"AA1": "#169C72", "BB2": "#169C72", "HiddenG": "#2E7DD1"}, "owners": []}
        snap_before = json.dumps(snap, sort_keys=True)
        boss = U.Ident("boss", "admin", frozenset(U.SCOPES), "session", "adm-k")
        # 双序：先普通用户后管理员，再先管理员后普通用户，颜色 100% 一致且零泄露、不改原 snap
        uv1 = U.view(self.who, snap, self.acc)
        av1 = U.view(boss, snap)
        av2 = U.view(boss, snap)
        uv2 = U.view(self.who, snap, self.acc)
        self.assertEqual(json.dumps(snap, sort_keys=True), snap_before)
        expected_vis = {p for _, p in members}
        self.assertTrue(expected_vis <= set(uv1["person_colors"]))
        self.assertEqual(len({uv1["person_colors"][p] for p in expected_vis}), len(expected_vis))
        for p in expected_vis:
            self.assertEqual(uv1["person_colors"][p], av1["person_colors"][p])
            self.assertEqual(uv2["person_colors"][p], av2["person_colors"][p])
        for _, hp in hidden_members:
            self.assertNotIn(hp, uv1["person_colors"])
            self.assertNotIn(hp, json.dumps(uv1))

    def test_project_events_and_view_occ_person_colors_no_leak(self):
        from labmon import config as CF, fleet as F
        members = [("u1", "AA1"), ("u2", "BB2"), ("u3", "CC3"), ("u4", "DD4"), ("u5", "EE5")]
        all_users = {"amy": {"role": "user", "fleet_person": "Amy"}, "boss": {"role": "admin", "fleet_person": "Boss"},
                     "ghost": {"role": "user", "fleet_person": "GhostX"}}
        all_users.update({u: {"role": "user", "fleet_person": p} for u, p in members})
        owner_map = {"mine": "amy", "sec-ghost": "ghost", **{f"sec-{u}": u for u, _ in members}}
        self.enterContext(mock.patch.object(U, "_read", return_value={"users": all_users}))
        self.enterContext(mock.patch.object(U, "owner_of", side_effect=lambda p, *_: owner_map.get(p)))
        self.enterContext(mock.patch.object(F, "registered_people", return_value={"Amy": {}, "GhostX": {}, **{p: {} for _, p in members}}))
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["node"], "active_hosts": ["node"],
                     "members": ["amy", *(u for u, _ in members)], "member_weights": {}, "exclusive": True, "worker_home": "/data/w"}}
        self.enterContext(mock.patch.object(CF, "pools", return_value=pm))
        snap = self.snapshot({"running": []})
        snap["hosts"][0]["pool_id"] = "p1"
        occ_rows = [{"p": f"sec-{u}", "n": f"sec-t-{u}", "t0": T0 - 200, "t1": T0 - 100, "g": [i], "st": "done"} for i, (u, _) in enumerate(members)]
        occ_rows.append({"p": "sec-ghost", "n": "sec-t-ghost", "t0": T0 - 200, "t1": T0 - 100, "g": [5], "st": "done"})
        snap["occ"] = {"node": occ_rows}
        self.enterContext(mock.patch.object(U, "access", return_value=self.acc))
        ev_raw = {"events": {"node": []}, "occ": {"node": occ_rows}, "colors": {"mine": "#2E7DD1", "sec-u1": "#E06D2B"}}
        ev_view = U.project_events_view(self.who, ev_raw, snap, [{"id": "node"}])
        occ_view = U.view_occ(self.who, snap, days=7, acc=self.acc)
        ov_view = U.view(self.who, snap, self.acc)
        vis_set = {p for _, p in members}
        self.assertEqual(set(ev_view["person_colors"]), vis_set)
        self.assertEqual(set(occ_view["person_colors"]), vis_set)
        self.assertEqual(len(set(ev_view["person_colors"].values())), len(members))
        for p in vis_set:
            self.assertEqual(ev_view["person_colors"][p], ov_view["person_colors"][p])
            self.assertEqual(occ_view["person_colors"][p], ov_view["person_colors"][p])
        self.assertNotIn("GhostX", ev_view["person_colors"])
        self.assertNotIn("sec-", json.dumps(ev_view))

    def test_person_colors_account_colliding_with_other_person_name(self):
        from labmon import config as CF, fleet as F
        # PR #1256 R1 Codex P2 上游集成回归：账号 alice 绑定 Bob、账号 other 绑定 Alice
        all_users = {
            "amy": {"role": "user", "fleet_person": "Amy"},
            "boss": {"role": "admin", "fleet_person": "Boss"},
            "alice": {"role": "user", "fleet_person": "Bob"},
            "other": {"role": "user", "fleet_person": "Alice"},
        }
        owner_map = {"mine": "amy", "sec-alice-p": "other", "sec-bob-p": "alice"}
        self.enterContext(mock.patch.object(U, "_read", return_value={"users": all_users}))
        self.enterContext(mock.patch.object(U, "owner_of", side_effect=lambda p, *_: owner_map.get(p)))
        self.enterContext(mock.patch.object(F, "registered_people", return_value={"Amy": {}, "Boss": {}, "Alice": {}, "Bob": {}}))
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["node"], "active_hosts": ["node"],
                     "members": ["amy", "alice", "other"], "member_weights": {}, "exclusive": True, "worker_home": "/data/w"}}
        self.enterContext(mock.patch.object(CF, "pools", return_value=pm))
        snap = self.snapshot({"running": [
            {**self.job, "project": "sec-alice-p", "name": "sec-ja"},
            {**self.job, "project": "sec-bob-p", "name": "sec-jb"},
        ]})
        snap["hosts"][0]["pool_id"] = "p1"
        snap["disk"] = {"colors": {"Alice": "#139C6E"}, "owners": [{"name": "Alice", "person": True, "b": 1}]}
        snap["pool"] = {"pools": [{
            "id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": [{"id": "node", "online": True}],
            "members": ["amy", "alice", "other"],
            "user_stats": [
                {"user": "amy", "name": "Amy", "gpus": 0, "running": 0, "queued": 0, "active": False},
                {"user": "other", "name": "Alice", "gpus": 1, "running": 1, "queued": 0, "active": True},
                {"user": "alice", "name": "Bob", "gpus": 1, "running": 1, "queued": 0, "active": True},
            ],
        }]}
        boss = U.Ident("boss", "admin", frozenset(U.SCOPES), "session", "adm-k")
        uv = U.view(self.who, snap, self.acc)
        av = U.view(boss, snap)
        self.assertEqual(uv["person_colors"]["Alice"], "#139C6E")
        self.assertEqual(av["person_colors"]["Alice"], "#139C6E")
        self.assertEqual(uv["person_colors"]["Bob"], av["person_colors"]["Bob"])
        self.assertNotEqual(uv["person_colors"]["Alice"], uv["person_colors"]["Bob"])
        self.assertEqual(av["person_colors"]["other"], av["person_colors"]["Alice"])
        self.assertEqual(av["person_colors"]["alice"], av["person_colors"]["Bob"])
        self.assertEqual(av["disk"]["colors"]["Alice"], "#139C6E")

    def test_view_person_colors_18_people_6_active_priority_and_consistent(self):
        from labmon import config as CF, fleet as F
        dormant = [f"A_Dorm{i:02d}" for i in range(1, 13)]
        active = [(f"ua{i}", f"Z_Act{i:02d}") for i in range(1, 7)]
        all_users = {"amy": {"role": "user", "fleet_person": "A_Dorm01"}, "boss": {"role": "admin", "fleet_person": "Boss"}}
        all_users.update({u: {"role": "user", "fleet_person": p} for u, p in active})
        owner_map = {"mine": "amy", **{f"sec-{u}": u for u, _ in active}}
        self.enterContext(mock.patch.object(U, "_read", return_value={"users": all_users}))
        self.enterContext(mock.patch.object(U, "owner_of", side_effect=lambda p, *_: owner_map.get(p)))
        self.enterContext(mock.patch.object(F, "registered_people", return_value={p: {} for p in dormant + [p for _, p in active]}))
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["node"], "active_hosts": ["node"],
                     "members": ["amy", *(u for u, _ in active)], "member_weights": {}, "exclusive": True, "worker_home": "/data/w"}}
        self.enterContext(mock.patch.object(CF, "pools", return_value=pm))
        snap = self.snapshot({
            "running": [{**self.job, "project": f"sec-{u}", "name": f"j-{u}"} for u, _ in active[:2]],
            "waiting": [{"project": f"sec-{u}", "name": f"w-{u}", "pos": {"rank": i}} for i, (u, _) in enumerate(active[2:4], 1)],
        })
        snap["hosts"][0]["pool_id"] = "p1"
        snap["occ"] = {"node": [{"p": f"sec-{u}", "n": f"o-{u}", "t0": T0 - 3600, "t1": T0 - 1800, "g": [i], "st": "done"}
                                for i, (u, _) in enumerate(active[4:])]}
        snap["disk"] = {"colors": {p: CF.PALETTE[i] for i, p in enumerate(dormant)}, "owners": []}
        act_names = {p for _, p in active}
        self.assertTrue(act_names <= U.active_people(snap))
        self.assertFalse(set(dormant[1:]) & U.active_people(snap))
        boss = U.Ident("boss", "admin", frozenset(U.SCOPES), "session", "adm-k")
        uv = U.view(self.who, snap, self.acc)
        av = U.view(boss, snap)
        primary = set(CF.PALETTE[:12])
        self.assertEqual(len({av["person_colors"][p] for p in act_names}), 6)
        for p in act_names:
            self.assertIn(av["person_colors"][p], primary)
            self.assertEqual(uv["person_colors"][p], av["person_colors"][p])
        for dp in dormant[1:]:
            self.assertNotIn(dp, uv["person_colors"])


if __name__ == "__main__":
    unittest.main()
