"""本机不在内网（lan.py）：不探、不记连不上、不报掉线，租期照常提醒。

    python -m unittest tests.test_lan -v
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import KA_PROBE as KA, T0, fake_status, fleet_cfg as cfg, isolated  # noqa: E402
from tests.sizes import LargeTest, MediumTest, SmallTest  # noqa: E402

from labmon import fleet as F  # noqa: E402
from labmon import lan as L  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon.health import DOWN_S  # noqa: E402
from labmon.records import records  # noqa: E402
from labmon.state import state_dir  # noqa: E402


class _LanFixture:
    def setUp(self):
        self.d = isolated(self, reset_overview=True)


class SshGuardTest(_LanFixture, LargeTest):
    def test_ssh_guard(self):
        """测试里的 ssh 是 tests/bin 下的假程序（fixtures 放到 PATH 最前面）：漏了桩的用例立刻按连不上返回，不真连、不等连接超时（#60：
        test_until_minutes 曾经真连 198.51.100.27、等满 20 秒）。"""
        t = time.time()
        r = L.ssh_run(L.ssh_argv("root@10.255.255.1", 22) + ["true"], capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 255)
        self.assertIn("测试不连 ssh", r.stderr)
        self.assertLess(time.time() - t, 5)


class SshRecoveryTest(_LanFixture, SmallTest):
    def test_lost_master_retries_only_once(self):
        h = {"id": "a", "ssh": "demo.invalid", "port": 22}
        cmd = L.host_ssh_argv(h) + ["probe"]
        check = [*cmd[:-2], "-O", "check", h["ssh"]]
        for rc in (0, 255):
            with self.subTest(rc=rc), mock.patch.object(L.subprocess, "run") as run, mock.patch.object(L, "note") as note:
                run.side_effect = [subprocess.CompletedProcess([], code, "ok" + O.SEP + "\n", "") for code in (0, 255, 255, rc)]
                raw, err = O._fetch_remote(h, "probe", "input", {}, 60)
                self.assertEqual((raw, err), (("ok", None) if not rc else (None, "ssh 失败（退出码 255）")))
                self.assertEqual([c.args[0] for c in run.call_args_list], [check, cmd, check, cmd])
                self.assertEqual(run.call_args.kwargs["input"], "input")
                self.assertLessEqual(run.call_args.kwargs["timeout"], 60)
                note.assert_called_once_with(rc == 0)

    def test_no_replay_without_lost_master(self):
        cmd = L.ssh_argv("demo.invalid", 22) + ["probe"]
        for retry, codes in ((False, [255]), (True, [255, 255]), (True, [0, 255, 0]), (True, [0, 1])):
            with self.subTest(codes=codes), mock.patch.object(L.subprocess, "run") as run:
                run.side_effect = [subprocess.CompletedProcess([], rc) for rc in codes]
                L.ssh_run(cmd, retry_mux=retry)
                self.assertEqual(sum(c.args[0] == cmd for c in run.call_args_list), 1)

    def test_ssh_argv_keepalive_and_slot_key(self):
        cmd = L.ssh_argv("u@demo.invalid", 15001) + ["echo ok"]
        self.assertIn("ServerAliveInterval=15", cmd)
        self.assertIn("ServerAliveCountMax=2", cmd)
        self.assertEqual(L._ssh_slot_key(cmd), (L.CTL, "15001", "u@demo.invalid"))
        self.assertIsNone(L._ssh_slot_key(L.ssh_argv("u@demo.invalid", 15001, "-O", "check")))
        self.assertIsNone(L._ssh_slot_key(["echo", "hi"]))


class SshConcurrencyCapTest(_LanFixture, MediumTest):
    def test_bg_cap_and_fg_reservation(self):
        import threading
        cmd = L.ssh_argv("u@cap.invalid", 22001) + ["probe"]
        L._gates.pop(L._ssh_slot_key(cmd), None)
        gate = L._get_gate(L._ssh_slot_key(cmd))
        bg_in = threading.Event()
        release_bg = threading.Event()
        active_bg = max_bg = 0
        lock = threading.Lock()

        def fake_run(c, **kw):
            nonlocal active_bg, max_bg
            if c[-1] == "probe":
                with lock:
                    active_bg += 1
                    max_bg = max(max_bg, active_bg)
                    if active_bg == L.SSH_BG_CONCURRENT:
                        bg_in.set()
                release_bg.wait(timeout=3.0)
                with lock:
                    active_bg -= 1
            return subprocess.CompletedProcess(c, 0, "", "")

        with mock.patch.object(L.subprocess, "run", side_effect=fake_run):
            ts = [threading.Thread(target=L.ssh_run, args=(cmd,), kwargs={"background": True}) for _ in range(5)]
            for t in ts:
                t.start()
            self.assertTrue(bg_in.wait(timeout=2.0))
            fg = L.ssh_run(L.ssh_argv("u@cap.invalid", 22001) + ["interactive"], timeout=2.0)
            self.assertEqual(fg.returncode, 0)
            with self.assertRaises(subprocess.TimeoutExpired):
                L.ssh_run(cmd, background=True, timeout=0.05)
            release_bg.set()
            for t in ts:
                t.join(timeout=3.0)
        self.assertEqual(max_bg, L.SSH_BG_CONCURRENT)
        self.assertTrue(gate.bg.acquire(blocking=False))
        gate.bg.release()


class DeployGraceTest(_LanFixture, MediumTest):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(O.DP.RUNNING, started=T0))
        self.h = {"id": "a", "ssh": "demo.invalid", "port": 22}

    def sample(self, dt, err="ssh 失败（退出码 255）"):
        t = T0 + dt
        e = O._host_entry(self.h, None, err, False, None, state_dir(), t)
        O._annotate(e, self.h, [], {}, {}, t)
        O.health([e], {"a": self.h}, t, fleet_ids=set())
        return e

    def test_transient_and_recovery(self):
        self.sample(-30, None)
        e = self.sample(1)
        self.assertTrue(e["health"]["deploy_grace"])
        self.assertEqual(e["health"]["last_ok"], T0 - 30)
        self.assertEqual(e["error"], "ssh 失败（退出码 255）")
        self.assertFalse(e.get("worker_up"))
        self.assertIsNone(e.get("age"))
        self.assertEqual(self.sample(30, None)["health"]["state"], "ok")
        self.assertFalse(records())

    def test_expiry_and_down_across_restart(self):
        self.sample(-30, None)
        self.assertTrue(self.sample(1)["health"]["deploy_grace"])
        hl = self.sample(O.DEPLOY_GRACE_S)["health"]
        self.assertNotIn("deploy_grace", hl)
        self.assertEqual((hl["state"], hl["fails"], hl["since"]), ("suspect", 1, T0 + O.DEPLOY_GRACE_S))
        self.sample(O.DEPLOY_GRACE_S + DOWN_S)
        O.DP.RUNNING["started"] = T0 + DOWN_S + O.DEPLOY_GRACE_S
        for dt in (DOWN_S + O.DEPLOY_GRACE_S + 1, DOWN_S + O.DEPLOY_GRACE_S + 2):
            hl = self.sample(dt)["health"]
            self.assertNotIn("deploy_grace", hl)
            self.assertEqual((hl["state"], hl["since"]), ("down", T0 + O.DEPLOY_GRACE_S))
        self.assertEqual([r["kind"] for r in records()], ["host_down"])

    def test_unknown_and_auth_failure_visible(self):
        self.assertNotIn("deploy_grace", self.sample(1)["health"])
        self.sample(2, None)
        self.assertNotIn("deploy_grace", self.sample(3, "Permission denied (publickey).")["health"])


class LanTest(_LanFixture, MediumTest):
    def test_since_kept(self):
        self.assertEqual(L.check(T0), {"ok": False, "since": T0, "checked": T0})
        self.assertEqual(L.check(T0 + 600)["since"], T0)              # 接着上次离线的起点
        L._cache.update(t=0.0, v=None)
        self.assertEqual(L.state()["since"], T0)                       # 服务重启后从 lan.json 读
        with mock.patch.dict(os.environ, LABMON_LAN="on"):
            self.assertEqual(L.check(T0 + 1200)["since"], None)
        self.assertEqual([e["msg"] for e in records()], ["本机回到内网（离开了约 20 分钟）"])       # 第一次判定不记

    def test_few_connects(self):
        """ssh 长连接最近连上过就不试连；有连不上才试，先试平台网页，连上了就不碰各台 sshd。"""
        env = {k: v for k, v in os.environ.items() if k != "LABMON_LAN"}
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))
        tried, up = [], {("plat", 80)}
        with mock.patch.object(L, "_reach", side_effect=lambda hp: tried.append(hp) or hp in up), \
                mock.patch.object(L, "targets", return_value=([("plat", 80)], [("a", 22), ("b", 22)])):
            L.note(True, T0)
            self.assertTrue(L.check(T0 + 10)["ok"])
            self.assertTrue(L.check(T0 + 100, force=True)["ok"])
            self.assertEqual(tried, [])
            L.note(False, T0 + 110)                                      # 有一台连不上：试连一次平台
            self.assertTrue(L.check(T0 + 110)["ok"])
            self.assertEqual(tried, [("plat", 80)])
            self.assertTrue(L.check(T0 + 115)["ok"])                     # TTL 内不再试
            self.assertEqual(len(tried), 1)
            up.clear()
            L.note(False, T0 + 200)                                      # 全连不上：平台、各台 sshd 都试过才算离线
            self.assertFalse(L.check(T0 + 200)["ok"])
            self.assertEqual(sorted(tried[1:]), [("a", 22), ("b", 22), ("plat", 80)])
            L.note(True, T0 + 300)                                       # 回到内网：ssh 一连上就算在
            self.assertTrue(L.check(T0 + 300)["ok"])
            self.assertEqual(len(tried), 4)

    def test_fleet_skips_probe(self):
        c, calls = cfg(), []
        with mock.patch.object(F, "fetch", side_effect=lambda s: calls.append(s["id"]) or (None, "连不上")):
            for k in range(5):
                self.assertEqual(F.tick(T0 + k * 600, None, c), [])
            self.assertEqual(calls, [])
            self.assertFalse((F.state_dir() / "series").exists())      # 统计里算没有数据，不是掉线
        F.tick(T0 + 3000, lambda s: (KA, None), c)                     # 回到内网：照常探，不报恢复
        self.assertNotIn("fleet_down", [e["kind"] for e in records()])

    def test_gather_parallel(self):
        """各台并行探：一台卡住（超时）不拖慢别的；有远程的连不上再查一次，刚离开内网就都记成 ERR。"""
        import threading
        import time as tm
        seen = set()

        both_in = threading.Barrier(2)

        def fetch(h):
            seen.add(threading.get_ident())
            if h["slow"]:
                both_in.wait(timeout=3.0)
            return (None, "超时") if h["slow"] else ("ok", None)
        items = {"a": {"slow": True}, "b": {"slow": False}, "c": {"slow": True}, "d": {"slow": False}}
        with mock.patch.dict(os.environ, LABMON_LAN="on"):
            t0 = tm.monotonic()
            lan, got = L.gather(items, fetch, lambda k: True, T0)
        self.assertLess(tm.monotonic() - t0, 2.0)                        # 真并行：a/c 在屏障汇合，串行会卡超时失败
        self.assertGreater(len(seen), 1)
        self.assertEqual((lan["ok"], got["a"], got["b"]), (True, (None, "超时"), ("ok", None)))
        # 探完发现刚离开内网：这轮都不算连不上
        L._cache.update(t=0.0, v=None)
        lan, got = L.gather(items, fetch, lambda k: True, T0 + 100)
        self.assertEqual((lan["ok"], set(got.values())), (False, {(None, L.ERR)}))

    def test_offline_storage_change_drops_previous_host(self):
        import json
        from fixtures import host_entry
        hf = self.d / "hosts.toml"
        hf.write_text('[storage.bay]\nroot="/vol"\n[storage.cove]\nroot="/vol"\n'
                      '[[hosts]]\nid="h"\nssh="root@192.0.2.1"\nstorage="bay"\n')
        sd = state_dir()
        sd.mkdir(parents=True)
        h = O.active_hosts()[0]
        st = fake_status(t=T0, running=[{"name": "j"}])
        st.pop("queues", None)
        prev = host_entry(h, st, now=T0, clock=T0 + 5)
        for change in ({}, {"storage_id": "cove"}, {"data_root": "/other"}):
            with self.subTest(change=change):
                old = {"hosts": [{**prev, **change}], "regs": [{"host": "h", "queues": [{"root": "/old"}]}]}
                (sd / "snapshot.json").write_text(json.dumps(old))
                snap = O.collect([], use_ssh=True)
                entry = snap["hosts"][0]
                self.assertEqual(bool(entry["status"]), not change)
                self.assertEqual(entry.get("clock_skew"), None if change else 5)
                reg = next(r for r in snap["regs"] if r["host"] == "h")
                self.assertEqual(bool(reg["queues"]), not change)

    def test_overview_keeps_last(self):
        """全局页：离线时不连 ssh，主机沿用上一次采到的状态，不往曲线里写。"""
        import json
        hf = self.d / "hosts.toml"
        hf.write_text('[[hosts]]\nid = "h"\nssh = "root@192.0.2.1"\n')
        sd = state_dir()
        sd.mkdir(parents=True)
        st = fake_status(t=T0 - 100, running=[{"name": "j"}])
        (sd / "snapshot.json").write_text(json.dumps({"hosts": [{"id": "h", "status": st, "clock": T0 - 90}]}))
        snap = O.collect([], use_ssh=True)
        h = snap["hosts"][0]
        self.assertEqual((h["error"], h["health"]["state"], h["status"]["running"][0]["name"]), (L.ERR, "lan", "j"))
        self.assertEqual((snap["lan"]["ok"], snap["notices"]), (False, []))
        self.assertFalse((sd / "series" / "h.jsonl").exists())


class OfflineHealthTest(_LanFixture, SmallTest):
    def test_fleet_leaving_not_counted(self):
        """探的那一下刚好离开内网：这次连不上不记。"""
        c = cfg()
        F._tick(T0, lambda s: (None, "连不上"), c, None, True, True)
        self.assertFalse(any(v.get("fails") for v in F._load_state().values()))

    def test_health_no_down(self):
        e = lambda **kw: {"id": "a", "label": "A", "status": None, **kw}
        cf = {"a": {"lease_days": 7}}
        self.assertEqual(O.health([e(error="连不上")], cf, T0), [])     # 离开内网前那一次连不上
        for k in range(1, 10):
            h = e(error=L.ERR, lan_off=True)
            self.assertEqual(O.health([h], cf, T0 + k * 60), [])
            self.assertEqual(h["health"]["state"], "lan")
        h = e(error="连不上")
        self.assertEqual(O.health([h], cf, T0 + 700), [])              # 回来后重新计：第一次连不上不报
        self.assertEqual(h["health"]["state"], "suspect")


if __name__ == "__main__":
    unittest.main()
