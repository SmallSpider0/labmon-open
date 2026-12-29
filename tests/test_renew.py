"""预备续租（renew.py）的离线测试与平台登录的 RSA 加密。续租本身与组内服务器同一条流程，测试在 test_fleetops.py（模拟平台）。

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import KEY, fake_host, fake_status, host_entry, isolated, rsa_decrypt, running_job  # noqa: E402
from tests.sizes import SmallTest  # noqa: E402
from labmon import platform as P  # noqa: E402
from labmon import renew as R  # noqa: E402
from labmon.state import write_atomic  # noqa: E402


class RsaTest(SmallTest):
    def test_rsa_roundtrip(self):
        key = P.rsa_public_key(KEY[0])
        self.assertEqual(key[0], KEY[1])
        for pw in ("s3cret", "中文密码!@#"):
            self.assertEqual(rsa_decrypt(KEY[1], KEY[2], P.rsa_encrypt(key, pw)), pw)


class ReserveTest(SmallTest):
    def setUp(self):
        isolated(self)
        self.drains = []

    def host(self, running, end):
        """主机 29，租期 end 到期；running 是 [(任务名, 项目看板算的预计结束)]。"""
        return fake_host("29", lease_end=end, status=dict(running=[running_job(n, "a1", prog={"eta_ts": eta}) for n, eta in running]))

    def ovr(self, action, kind, hid, until=None, at=None):
        self.drains.append((action, kind, until, at))
        return 0

    def test_wait_then_ready(self):
        t = time.time()
        end = t + 30 * 3600
        R.reserve("29", end, ovr=self.ovr)
        self.assertEqual(self.drains, [("add", "drain", end + R.EXTRA_S, None)])
        cfg = {"29": {"platform": "http://x/"}}
        e = self.host([("x1", t + 3600)], end)
        self.assertEqual(R.check([e], cfg, t), [])
        self.assertEqual(e["renew"]["state"], "waiting")
        self.assertIn("跑完", e["renew"]["why"])
        e = self.host([], end)
        msgs = R.check([e], cfg, t + 3700)
        self.assertEqual(len(msgs), 1)
        self.assertIn("可以续租了", msgs[0])
        self.assertEqual(R.check([self.host([], end)], cfg, t + 3800), [])          # 只通知一次

    def test_hold_placeholder_does_not_wait(self):
        t = time.time()
        end = t + 30 * 3600
        R.reserve("29", end, ovr=self.ovr)
        e = self.host([("hold_until_ok", None)], end)
        e["status"]["running"][0]["hold"] = True                                    # 暂停占位：等人删标记才退出
        msgs = R.check([e], {"29": {}}, t)
        self.assertEqual(e["renew"]["state"], "ready")
        self.assertEqual(e["renew"]["interrupt"], [])
        self.assertIn("可以续租了", msgs[0])

    def test_late_job_does_not_wait(self):
        t = time.time()
        end = t + 3 * 3600
        R.reserve("29", end, ovr=self.ovr)
        e = self.host([("x1", end - 1800)], end)                                    # 预计跑完时已过截止（到期前 1 小时）
        msgs = R.check([e], {"29": {}}, t)
        self.assertEqual(e["renew"]["state"], "ready")
        self.assertEqual(e["renew"]["interrupt"], ["x1"])
        self.assertIn("中断", msgs[0])

    def test_deadline_passed(self):
        t = time.time()
        end = t + 1800
        R.reserve("29", end, ovr=self.ovr)
        e = self.host([("x1", None)], end)
        R.check([e], {"29": {}}, t)
        self.assertEqual(e["renew"]["state"], "ready")
        self.assertIn("不再等", e["renew"]["why"])

    def test_legacy_renew_forecast(self):
        from labmon import fleetboot, fleetops, overview
        now = 1_800_000_000
        end = now + 20000
        at = end - 7200
        self.enterContext(mock.patch.object(fleetboot, "slots", return_value=[{"id": "29"}]))
        reason = "推演到 7 天后还没轮到（最后一次：截止前跑不完）"
        for mode in ("auto", "skip", "off"):
            o = dict(kind="deadline", at=at, until=end + R.EXTRA_S)
            e = self.host([("long", end - 30)], end)
            e["status"]["overrides"] = [o]
            ar = {"skip": {"29": {"lease_end": end}}} if mode == "skip" else {}
            cfg = dict(auto_renew=mode != "off", auto_renew_drain_h=2)
            with mock.patch.object(R.F, "conf", return_value=cfg), mock.patch.object(fleetops, "auto_renew_state", return_value=ar):
                R.check([e], {"29": {"platform": "https://example.invalid"}}, now, ovr=self.ovr)
            lane = dict(stuck=reason, eta_reasons=[dict(k="host_cut", n=1, at=at), dict(k="fair_share", n=1)])
            e["status"]["plan"] = dict(lanes=[lane])
            overview.strip_renew_stuck([e])
            self.assertEqual(lane["stuck"], None if mode == "auto" else reason, mode)
            self.assertEqual(len(lane["eta_reasons"]), 1 if mode == "auto" else 2)
            if mode == "auto":
                self.assertTrue(e["renew"]["late"])
                for target in ("borrow", "lease"):
                    o["target"] = target
                    hard = dict(stuck=reason)
                    overview.clean_renew_lane(hard, e)
                    self.assertEqual(hard["stuck"], reason)

    def test_shared_renew_proxy_preserves_other_blocks(self):
        from labmon import overview
        q = dict(pool="demo", project="p", root="/tmp/demo", jobs="rows")
        lane = dict(shared="demo", project="p", root=q["root"], queue=q["jobs"],
                    stuck="推演到 7 天后还没轮到（最后一次：截止前跑不完）",
                    eta_reasons=[dict(k="host_cut", at=100, n=2)])
        lanes = [dict(lane), dict(lane, queue="other"), dict(lane, stuck="依赖失败", stuck_dep="row")]
        hosts = [dict(status=dict(plan=dict(lanes=lanes)))]
        for at in (100, 200):
            hosts.append(dict(renew=dict(forecast_window=[at, at + 100]),
                              status=dict(shared_lists=[q], overrides=[dict(kind="deadline", at=at, until=1000)])))
        overview.strip_renew_stuck(hosts)
        self.assertIsNone(lanes[0]["stuck"])
        self.assertNotIn("eta_reasons", lanes[0])
        self.assertEqual(lanes[1]["stuck"], lane["stuck"])
        self.assertEqual(lanes[2]["stuck"], "依赖失败")

    def test_auto_reserve(self):
        t = time.time()
        cfg = {"29": {"platform": "http://x/"}}
        calls = []
        fn = lambda hid, end, auto=False: calls.append(auto) or R.reserve(hid, end, auto=auto, ovr=self.ovr)  # noqa: E731
        R.check([self.host([("x1", t + 600)], t + 30 * 3600)], cfg, t, reserve_fn=fn, ovr=self.ovr)
        self.assertEqual(calls, [])                                                  # 离到期 30 小时：不自动预备
        msgs = R.check([self.host([("x1", t + 600)], t + 20 * 3600)], cfg, t, reserve_fn=fn, ovr=self.ovr)
        self.assertEqual(calls, [True])
        self.assertIn("自动预备", msgs[0])
        r = R.state()["res"]["29"]
        self.assertTrue(r["auto"])
        self.assertEqual(r["mode"], "deadline")                                      # 自动预备用截止准入，不 drain
        self.assertEqual(self.drains[0][:2], ("add", "deadline"))
        self.assertAlmostEqual(self.drains[0][3], t + 20 * 3600 - R.MARGIN_S, delta=1)
        # 没在跑的、但还有跑得完的在排队：不算可以续租
        e = self.host([], t + 20 * 3600)
        e["status"]["waiting"] = [{"name": "x2", "why": "没有可用显存", "held": None}]
        self.assertEqual(R.check([e], cfg, t, ovr=self.ovr), [])
        # 剩下的都被临时指令挡住（截止、项目暂停；按 worker 状态里的 held 认，不按文字）：可以续租，并下 drain 冻结
        e["status"]["waiting"] = [{"name": "x2", "why": "续租截止 11-12 09:54 前跑不完（估 300 分钟）", "held": "deadline"},
                                  {"name": "x3", "why": "项目 a1 暂停中", "held": "pause"}]
        msgs = R.check([e], cfg, t, ovr=self.ovr)
        self.assertIn("可以续租了", msgs[0])
        self.assertEqual(self.drains[-1][:2], ("add", "drain"))
        self.assertEqual(R.state()["res"]["29"]["mode"], "drain")
        R.cancel("29", ovr=self.ovr)
        R.check([self.host([("x1", t + 600)], t + 5 * 3600)], {"29": {"platform": "http://x/", "lease_reserve_h": 0}}, t, reserve_fn=fn)
        self.assertEqual(calls, [True])

    def test_local_loss_warning(self):
        t = time.time()
        end = t + 30 * 3600
        R.reserve("29", end, ovr=self.ovr)
        e = self.host([], end)
        e["status"]["local"] = {"t": t, "jobs": [
            {"job": "x4_s20_seed1", "files": ["/tmp/a1_r9/w0/a.pt"], "heal": False},
            {"job": "x4_s50_seed1", "files": ["/tmp/a1_r9/w0/b.pt"], "heal": True}]}
        msgs = R.check([e], {"29": {"platform": "http://x/"}}, t)
        self.assertIn("可以续租了", msgs[0])
        self.assertIn("x4_s20_seed1 要用的本地文件（/tmp/a1_r9/w0）会丢", msgs[0])
        self.assertIn("x4_s50_seed1 的本地文件会丢，命令能自己补", msgs[0])
        self.assertEqual(R.state()["loss"]["29"]["fatal"], ["x4_s20_seed1"])
        # 读不到主机状态时（如续租中容器重启）不覆盖续租前记下的依赖
        R.check([dict(e, status=None)], {"29": {"platform": "http://x/"}}, t)
        self.assertEqual(R.state()["loss"]["29"]["fatal"], ["x4_s20_seed1"])

    def test_check_writes_once(self):
        """每轮 renew.json 只读一次；状态没变不写，变了一次写完。"""
        t = time.time()
        end = t + 30 * 3600
        R.reserve("29", end, ovr=self.ovr)
        cfg = {"29": {"platform": "http://x/"}}
        e = self.host([("x1", t + 3600)], end)
        e["status"]["local"] = {"t": t, "jobs": [{"job": "x1", "files": ["/tmp/a/b.pt"], "heal": False}]}
        with mock.patch.object(R, "save_json", wraps=R.save_json) as sv, mock.patch.object(R, "load_json_strict", wraps=R.load_json_strict) as ld:
            R.check([e], cfg, t)                                                     # 第一次：依赖与预备状态都变了
            self.assertEqual((sv.call_count, ld.call_count), (1, 1))
            R.check([self.host([("x1", t + 3600)], end) | {"status": e["status"]}], cfg, t + 60)
            self.assertEqual((sv.call_count, ld.call_count), (1, 2))                 # 没变：只读不写
        self.assertEqual(R.state()["res"]["29"]["state"], "waiting")
        self.assertEqual(R.state()["loss"]["29"]["fatal"], ["x1"])

    def test_cancel(self):
        R.reserve("29", time.time() + 86400, ovr=self.ovr)
        self.assertEqual(R.cancel("29", ovr=self.ovr), "已取消，恢复放行")
        self.assertEqual([d[:2] for d in self.drains[1:]], [("rm", "drain"), ("rm", "deadline")])
        self.assertNotIn("29", R.state()["res"])

    def test_cancel_in_auto_window(self):
        """自动预备时段里取消：这一期不再自动预备；早于这个时段取消的、或续租后的新一期照常自动预备。"""
        t = time.time()
        cfg = {"29": {"platform": "http://x/"}}
        calls = []
        fn = lambda hid, end, auto=False: calls.append(end) or R.reserve(hid, end, auto=auto, ovr=self.ovr)  # noqa: E731
        early = t + 40 * 3600
        R.reserve("29", early, ovr=self.ovr)
        R.cancel("29", early, ovr=self.ovr)                                         # 离到期 40 小时取消：不算
        e = self.host([], early)
        R.check([e], cfg, t, reserve_fn=fn, ovr=self.ovr)
        self.assertEqual(e["auto_res"], {"at": round(early - 24 * 3600), "off": False})
        R.check([self.host([], early)], cfg, early - 20 * 3600, reserve_fn=fn, ovr=self.ovr)
        self.assertEqual(calls, [early])                                             # 到了时段照常自动预备
        R.cancel("29", early, ovr=self.ovr, t=early - 19 * 3600)                    # 时段里取消
        e = self.host([], early)
        R.check([e], cfg, early - 18 * 3600, reserve_fn=fn, ovr=self.ovr)
        self.assertEqual(calls, [early])                                             # 这一期不再预备回来
        self.assertTrue(e["auto_res"]["off"])
        self.assertIsNone(e["renew"])
        new = early + 7 * 86400                                                      # 续租后的新一期
        R.check([self.host([], new)], cfg, new - 20 * 3600, reserve_fn=fn, ovr=self.ovr)
        self.assertEqual(calls, [early, new])
        self.assertNotIn("29", R.state()["kept"])                                   # 再预备时清掉

    def test_after_blocks_stale_lease_auto_reserve(self):
        """续租完成清除 res 后，在途采集持续租前旧 lease_end 进入 check 绝不重新触发自动预备与 drain；
        进入新租期的自动预备窗口时仍正常触发。"""
        t = time.time()
        old_end = t + 10 * 3600
        new_end = t + 7 * 86400
        cfg = {"29": {"platform": "http://x/"}}
        calls = []
        fn = lambda hid, end, auto=False: calls.append((hid, end, auto)) or R.reserve(hid, end, auto=auto, ovr=self.ovr)  # noqa: E731
        R.reserve("29", old_end, auto=True, ovr=self.ovr)
        self.drains.clear()
        R.after("29", "29", new_end, start_worker=lambda hid: (0, "ok"), ovr=self.ovr, t=t)
        self.assertNotIn("29", R.state()["res"])
        self.assertEqual(R.state()["done"]["29"], {"t": round(t), "end": round(new_end)})
        self.drains.clear()
        stale_host = self.host([], old_end)
        msgs = R.check([stale_host], cfg, t + 1, reserve_fn=fn, ovr=self.ovr, busy=())
        self.assertEqual(msgs, [])
        self.assertEqual(calls, [])
        self.assertEqual(self.drains, [])
        self.assertIsNone(stale_host["renew"])
        self.assertNotIn("29", R.state()["res"])
        # 真正临近新租期（new_end - 20h）时，正常触发自动预备
        next_host = self.host([("x1", new_end - 19 * 3600)], new_end)
        msgs2 = R.check([next_host], cfg, new_end - 20 * 3600, reserve_fn=fn, ovr=self.ovr, busy=())
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], new_end)
        self.assertIn("自动预备", msgs2[0])
        self.assertIn("29", R.state()["res"])

    def test_check_prefers_newer_boot_lease_end(self):
        """boot.json 中该主机已有更新的 created 时，check 先用新 lease_end 覆盖旧值，不误触发自动预备。"""
        from labmon import fleet as F
        from labmon.config import parse_time
        from labmon.state import save_json
        t = parse_time("2026-11-29 12:00:00")
        old_end = t + 8 * 3600
        created_str = "2026-11-29 11:58:00"
        expected_end = parse_time(created_str) + 7 * 86400
        F.state_dir().mkdir(parents=True, exist_ok=True)
        save_json(F.state_file("boot.json"), {"29": {"created": created_str}})
        cfg = {"29": {"platform": "http://x/", "lease_days": 7}}
        calls = []
        fn = lambda hid, end, auto=False: calls.append(end) or R.reserve(hid, end, auto=auto, ovr=self.ovr)  # noqa: E731
        e = self.host([], old_end)
        msgs = R.check([e], cfg, t, reserve_fn=fn, ovr=self.ovr, busy=())
        self.assertEqual(msgs, [])
        self.assertEqual(calls, [])
        self.assertEqual(self.drains, [])
        self.assertEqual(e["lease_end"], expected_end)
        self.assertEqual(e["auto_res"]["at"], round(expected_end - 24 * 3600))
        # 若 boot.json 里的 created 比当前 e["lease_end"] 更旧，不倒退覆盖
        newer_end = expected_end + 3 * 86400
        e2 = self.host([], newer_end)
        R.check([e2], cfg, t, reserve_fn=fn, ovr=self.ovr, busy=())
        self.assertEqual(e2["lease_end"], newer_end)

    def test_after_none_lease_end_grace_window(self):
        """after() 未能算出新租期（lease_end=None）时，宽限期内拦截旧租期自动预备，过宽限期后恢复正常。"""
        t = time.time()
        old_end = t + 10 * 3600
        cfg = {"29": {"platform": "http://x/"}}
        calls = []
        fn = lambda hid, end, auto=False: calls.append(end) or R.reserve(hid, end, auto=auto, ovr=self.ovr)  # noqa: E731
        R.after("29", "29", None, start_worker=lambda hid: (0, "ok"), ovr=self.ovr, t=t)
        self.assertEqual(R.state()["done"]["29"], {"t": round(t), "end": None})
        R.check([self.host([], old_end)], cfg, t + 60, reserve_fn=fn, ovr=self.ovr, busy=())
        self.assertEqual(calls, [])
        R.check([self.host([], old_end)], cfg, t + R.DONE_GRACE_S + 10, reserve_fn=fn, ovr=self.ovr, busy=())
        self.assertEqual(calls, [old_end])


class RenewStateTest(SmallTest):
    def setUp(self):
        isolated(self)
        self.now = 1_800_000_000
        self.path = R._file()
        self.cfg = {}
        self.ovr = mock.Mock(return_value=0)
        self.event = self.enterContext(mock.patch.object(R, "_event"))

    def entry(self, hid, offset=0):
        self.cfg[hid] = dict(id=hid, platform="https://example.invalid")
        status = fake_status(local={"jobs": [{"job": hid, "heal": True}]})
        e = host_entry(self.cfg[hid], status, now=self.now)
        e["lease_end"] = self.now + 36000 + offset
        return e

    def test_twenty_reservations_share_one_read(self):
        entries = [self.entry(f"node{i}", i) for i in range(20)]
        R.save_json(self.path, {"kept": {hid: {"t": 1, "end": 2} for hid in self.cfg}})
        read = Path.read_text
        for phase in ("自动预备", "依赖清空", "无变化"):
            with self.subTest(phase=phase):
                with mock.patch.object(Path, "read_text", autospec=True, side_effect=read) as reads, \
                        mock.patch.object(R, "save_json", wraps=R.save_json) as saves:
                    R.check(entries, self.cfg, self.now, ovr=self.ovr)
                self.assertEqual(sum(c.args[0] == self.path for c in reads.call_args_list), 1)
                self.assertEqual(saves.call_count, 0 if phase == "无变化" else len(entries))
                st = R.state()
                self.assertEqual(st["kept"], {})
                self.assertEqual(st["res"], {e["id"]: e["renew"] for e in entries})
                self.assertEqual(st["loss"], {e["id"]: R.loss_of(e["status"]) for e in entries})
                for e in entries:
                    rec = st["res"][e["id"]]
                    self.assertEqual((rec["end"], rec["mode"], rec["state"]), (e["lease_end"], "drain", "ready"))
                    e["status"]["local"] = None

    def assert_unreadable(self, raw):
        write_atomic(self.path, raw)
        e = self.entry("node")
        with mock.patch.object(R, "log") as log, mock.patch.object(R, "save_json") as save:
            self.assertEqual(R.state()["res"], {})
            self.assertEqual(R.wakes(self.now), [])
            self.assertEqual(R.check([e], self.cfg, self.now, ovr=self.ovr), [])
            with self.assertRaisesRegex(P.PlatformError, "续租状态"):
                R.begin("node")
            with self.assertRaises(P.PlatformError):
                R.reserve("node", e["lease_end"], ovr=self.ovr)
            self.assertIn("renew.json", log.call_args.args[0])
            self.ovr.assert_not_called()
            save.assert_not_called()
            self.assertEqual(self.path.read_bytes(), raw)

    def test_bad_file_is_read_only(self):
        for raw in (b'{', b'[]', b'{"res":[]}', b'{"wakes":[null]}'):
            with self.subTest(raw=raw):
                self.assert_unreadable(raw)

    def test_read_error_preserves_held(self):
        read = Path.read_text

        def read_state(path, *args, **kwargs):
            if path == self.path:
                raise OSError("模拟读失败")
            return read(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", read_state):
            self.assert_unreadable(b'{"res":{"node":{"state":"held"}}}')
        self.assertEqual(R.state()["res"]["node"]["state"], "held")

    def test_same_pool_sees_earlier_drain_and_concurrent_cancellation(self):
        first, second, third = [self.entry(hid, i) for i, hid in enumerate(("early", "next", "last"))]
        R.reserve("last", third["lease_end"], auto=True, ovr=self.ovr)

        def during_drain(action, kind, hid, *args):
            if hid == "early" and kind == "drain":
                R.cancel("last", third["lease_end"], ovr=self.ovr, t=self.now)
            return 0

        with mock.patch.object(R, "list_pools", return_value={"pool": {"hosts": list(self.cfg)}}):
            R.check([third, second, first], self.cfg, self.now, ovr=during_drain)
        st = R.state()
        self.assertEqual(st["res"]["early"]["mode"], "drain")
        self.assertEqual(st["res"]["next"]["mode"], "deadline")
        self.assertIn("错峰", second["renew"]["why"])
        self.assertNotIn("last", st["res"])
        self.assertEqual(st["kept"]["last"]["end"], third["lease_end"])
        self.assertEqual(set(st["loss"]), set(self.cfg))

    def test_corruption_during_remote_call_stops_round(self):
        entries = [self.entry("first"), self.entry("next", 1)]
        R.reserve("first", entries[0]["lease_end"], auto=True, ovr=self.ovr)
        raw = b'{"done":'

        def corrupt(*args):
            write_atomic(self.path, raw)
            return 0

        with mock.patch.object(R, "log") as log, mock.patch.object(R, "save_json") as save:
            self.assertEqual(R.check(entries, self.cfg, self.now, ovr=corrupt), [])
        self.assertTrue(log.called)
        save.assert_not_called()
        self.assertEqual(self.path.read_bytes(), raw)
        self.assertNotIn("renew", entries[1])

    def test_external_replacement_just_after_save(self):
        entries = [self.entry("first"), self.entry("next", 1)]
        save = R.save_json

        def replace_after_save(path, st, **kwargs):
            result = save(path, st, **kwargs)
            if "next" not in st["res"]:
                latest = R.state()
                latest["res"]["next"] = {"state": "held"}
                save(path, latest)
            return result

        with mock.patch.object(R, "save_json", side_effect=replace_after_save):
            R.check(entries, self.cfg, self.now, ovr=self.ovr)
        self.assertEqual(entries[1]["renew"]["state"], "held")
        self.assertEqual(R.state()["res"]["next"], {"state": "held"})
        self.assertEqual({call.args[2] for call in self.ovr.call_args_list}, {"first"})

    def test_external_hold_wins_during_drain(self):
        e = self.entry("node")
        R.reserve("node", e["lease_end"], auto=True, ovr=self.ovr)

        def hold(*args):
            st = R.state()
            st["res"]["node"] = {"state": "held"}
            R.save_json(self.path, st)
            return 0

        self.assertEqual(R.check([e], self.cfg, self.now, ovr=hold), [])
        self.assertEqual(R.state()["res"]["node"], {"state": "held"})
        self.assertEqual(e["renew"]["state"], "held")
        self.event.assert_called_once()  # 只有巡检前的预备，不能提前记下就绪。


if __name__ == "__main__":
    unittest.main()
