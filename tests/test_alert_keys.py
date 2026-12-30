"""#690 U8 + S3 / #715：告警键按事件彻底归并并删除旧键兼容的回归测试。

覆盖：
1. host_down（取代 ssh_fail / ephemeral_down）：SSH / 出站 Agent / 推模式临时实例均发统一 host_down，
   文案贴合 host_caps(h).link（Agent 不含“探针连续失败”或裸 ssh）；overview.health 同步按 caps.link 生成原因；
2. is_host_link_down 在 push_owner / proj_info.alert_msgs / _no_work / lan_off 中的精确边界：
   常驻主机 host_down（to="user"）跳过重复推送，推模式 host_down（to="both"）照推照留，
   lan_off 仅滤 SSH 主机 host_down 而保留 Agent / 推模式 host_down；
3. host_expiring（取代 borrow_due wake / ephemeral_ttl_warn / 外租提醒）：外租机 24h / 6h 两档与 no_work 过滤；
4. host_cut（取代 borrow_cut 并覆盖外租 caps.deadline）：外租机被 deadline 挡住发 host_cut，SCM 续租截止不发；
5. disk_low（并入 ephemeral_disk_low）：推模式云盘 / 独立机工作盘 / 共享盘按 caps 生成贴合处置；
6. 全仓静态防回退扫描：labmon/ 非注释代码行零残留旧告警键发射或双兼容分支。
"""
from __future__ import annotations

import re
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from labmon import agent as AG, labmon_agent as LA, probe as PR  # noqa: E402
from labmon.worker import ops as OPS, pure as WP, queue as WQ  # noqa: E402
from labmon import collect as C  # noqa: E402
from labmon import ephemeral as EP  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon import serve as SV  # noqa: E402
from labmon.health import DOWN_S  # noqa: E402
from labmon import waits as WT, projects as PJ  # noqa: E402
from labmon.state import load_json, save_json, state_dir  # noqa: E402
from tests import _repo_scan as SCAN  # noqa: E402
from tests.sizes import LargeTest, MediumTest  # noqa: E402
from tests.fixtures import NO_HOSTS, isolated, register  # noqa: E402


class AlertKeysUnificationTest(MediumTest):
    """U8 + S3 事件语义告警键归并、能力驱动文案与全链路边界回归测试。"""

    def setUp(self):
        self.d = isolated(self, reset_overview=True).resolve()
        (self.d / "hosts.toml").write_text("", encoding="utf-8")

    def _proj_cfg(self, hosts: list[dict], queues: list[dict] | None = None, pid: str = "p-u8") -> dict:
        return {
            "id": pid,
            "title": "U8 Test",
            "interval": 60,
            "refresh": 60,
            "history_hours": 24,
            "hide_done_hours": 24,
            "hosts": hosts,
            "queues": queues or [],
            "groups": [],
            "auto_groups": False,
            "markers": [],
            "alerts": {"stale_min": 5, "log_silent_min": 60, "gpu_idle_util": 5, "gpu_idle_min": 30},
        }

    def test_host_down_ssh_and_agent_wording_by_caps_link(self):
        """SSH 与出站 Agent 掉线均发统一 host_down:<主机>，Agent 文案绝不提探针连续失败或裸 ssh（S3 + U8）。"""
        out_dir = self.d / "out_down"
        t0 = 1_795_000_000.0
        hosts = [
            {"id": "h-ssh", "label": "集群机 S", "ssh": "u@192.0.2.1", "transport": "ssh", "returned": None,
             "mounts": [], "checks": [], "shared": [], "worker_home": "/data/labmon"},
            {"id": "h-ag", "label": "个人本机 A", "ssh": None, "transport": "agent", "standalone": True,
             "platform_kind": "none", "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": ""},
        ]
        cfg = self._proj_cfg(hosts)
        glob = {"hosts": [
            {"id": "h-ssh", "status": {"waiting": [{"project": "p-u8", "name": "j1"}]}},
            {"id": "h-ag", "status": {"waiting": [{"project": "p-u8", "name": "j2"}]}},
        ]}
        probes = {
            "h-ssh": (None, "ssh 超时"),
            "h-ag": (None, "Agent 心跳超时（180 秒未同步）"),
        }
        lan_ok = {"ok": True, "since": None}
        with mock.patch.object(C.time, "time", return_value=t0):
            C.build(cfg, probes, out_dir, lan_ok, glob)
        with mock.patch.object(C.time, "time", return_value=t0 + DOWN_S + 10):
            snap = C.build(cfg, probes, out_dir, lan_ok, glob)

        by_key = {a["key"]: a for a in snap["alerts"]}
        self.assertIn("host_down:h-ssh", by_key)
        self.assertIn("host_down:h-ag", by_key)
        self.assertFalse(any(k.startswith("ssh_fail:") for k in by_key))

        a_ssh = by_key["host_down:h-ssh"]
        self.assertEqual(a_ssh["to"], "user")
        self.assertIn("SSH 采集连续失败", a_ssh["msg"])
        self.assertIn("SSH 限流", a_ssh["msg"])

        a_ag = by_key["host_down:h-ag"]
        self.assertEqual(a_ag["to"], "user")
        self.assertIn("客户端直连连续失联", a_ag["msg"])
        self.assertIn("labmon-agent", a_ag["msg"])
        self.assertNotIn("探针连续失败", a_ag["msg"])
        self.assertNotIn("裸 ssh", a_ag["msg"])

    def test_quiet_offline_keeps_history_and_link_state(self):
        from labmon import config as CF, users as U

        t = 1_795_010_000.0
        h = CF.host_defaults(dict(id="desk", transport="agent", quiet_offline=True))
        entry = O._host_entry(h, None, "timeout", False, None, self.d, t)
        for row in (h, entry, U._clean_host(entry, set(), lite=True)):
            self.assertIs(row["quiet_offline"], True)
            self.assertTrue(CF.host_quiet_offline(row))
        per_host = {}
        with mock.patch.object(O, "log_events") as events:
            for dt, state in ((0, "suspect"), (DOWN_S + 1, "down"), (DOWN_S + 2, "down"), (DOWN_S + 3, "ok")):
                if dt > DOWN_S + 1:
                    entry["error"] = None
                self.assertEqual(O.health([entry], {"desk": h}, t + dt, per_host=per_host, fleet_ids=set()), [])
                self.assertEqual(entry["health"]["state"], state)
                if state == "down":
                    self.assertTrue(load_json(state_dir() / "health.json", {})["desk"]["down"])
        self.assertEqual(per_host, {})
        self.assertEqual([e["kind"] for call in events.call_args_list for e in call.args[0]], ["host_down", "host_up"])

    def test_quiet_offline_project_alerts(self):
        from labmon import config as CF

        h = CF._norm_host(dict(id="desk", transport="agent", quiet_offline=True))
        cfg = self._proj_cfg([h])
        glob = {"hosts": [{"id": "desk", "status": {"waiting": [{"project": cfg["id"], "name": "fit"}]}}]}
        for dt in (0, DOWN_S + 1):
            snap = C.build(cfg, {"desk": (None, "timeout")}, self.d / "out", {"ok": True}, glob, t=1_795_010_000.0 + dt)
        self.assertFalse(snap["hosts"][0]["ok"])
        self.assertNotIn("host_down:desk", {a["key"] for a in snap["alerts"]})

    def test_overview_health_agent_vs_ssh_down_reason(self):
        """overview.health 消费 host_caps(c).link 生成贴合连通方式的掉线原因与 host_down 事件正文。"""
        t0 = 1_795_010_000.0
        cfg_map = {
            "ag-mac": {"id": "ag-mac", "label": "Mac 本机", "transport": "agent", "standalone": True, "platform_kind": "none"},
            "ssh-ext": {"id": "ssh-ext", "label": "外接 SSH 机", "ssh": "u@192.0.2.5", "transport": "ssh", "standalone": True, "platform_kind": "none"},
        }
        entries = [
            {"id": "ag-mac", "label": "Mac 本机", "error": "Agent 心跳超时（180 秒未同步）", "lan_off": False},
            {"id": "ssh-ext", "label": "外接 SSH 机", "error": "ssh 超时", "lan_off": False},
        ]
        self.assertEqual(O.health(entries, cfg_map, t0, fleet_ids=set()), [])
        notices = O.health(entries, cfg_map, t0 + DOWN_S + 5, fleet_ids=set())
        self.assertEqual(len(notices), 2)
        ag_msg = next(m for m in notices if "Mac 本机" in m)
        ssh_msg = next(m for m in notices if "外接 SSH 机" in m)
        self.assertIn("客户端失联超时", ag_msg)
        self.assertIn("labmon-agent", ag_msg)
        self.assertNotIn("裸 ssh", ag_msg)
        self.assertIn("SSH 连不上", ssh_msg)
        self.assertEqual(entries[0]["health"]["state"], "down")
        self.assertIn("客户端失联超时", entries[0]["health"]["why"])
        self.assertIn("SSH 连不上", entries[1]["health"]["why"])

    def test_host_down_distinguishes_permanent_vs_ephemeral_in_push_no_work_and_lan_off(self):
        """常驻 host_down(to='user') 与推模式 host_down(to='both') 在 push_owner / alert_msgs / _no_work / lan_off 中严格区分。"""
        # 1) is_host_link_down 唯一判定
        a_perm = C.alert("host_down:srv-1", "user", "srv-1 掉线")
        a_eph = C.alert("host_down:colab-1:inst-1", "both", "临时机失联续跑", "临时机失联")
        self.assertTrue(C.is_host_link_down(a_perm))
        self.assertFalse(C.is_host_link_down(a_eph))

        # 2) serve.Project.push_owner 与 Overview.proj_info：跳过常驻 host_down，推模式 host_down 照推照列
        from labmon import projects as PJ
        PJ.put_config("p-u8", 'id = "p-u8"\ntitle = "U8 项目"\n')
        p = SV.Project("p-u8")
        p.push_owner([], t=1000.0)
        with mock.patch.object(SV, "notify") as m_notify, \
                mock.patch.object(SV.U, "owner_of", return_value=None), \
                mock.patch.object(SV.U, "admins", return_value=["boss"]):
            pushed = p.push_owner([a_perm, a_eph], t=1060.0)
        self.assertEqual(pushed, ["临时机失联"])
        m_notify.assert_called_once()
        ov = SV.Overview([p])
        with mock.patch.object(p, "snapshot", return_value={"id": "p-u8", "title": "U8 项目", "alerts": [a_perm, a_eph]}), \
                mock.patch.object(SV.U, "owner_of", return_value=None), \
                mock.patch.object(ov, "cfg_info", return_value={}), \
                mock.patch.object(SV.PJ, "compute_view", return_value={}), \
                mock.patch.object(SV.PJ, "archive_block", return_value=None):
            info = ov.proj_info()[0]
        self.assertEqual(info["alerts"], 2)
        self.assertEqual(info["alert_msgs"], ["临时机失联"])

        # 3) _no_work：唯一运行中任务随临时实例失联转 failed 触发 no_work_since 时，推模式 host_down 不得被吞；常驻 host_down 须滤掉
        t0 = 1_795_020_000.0
        EP.push({
            "project": "p-u8", "host_id": "colab-lost", "instance_id": "i-lost",
            "label": "Colab T4", "ttl_s": 120, "client_t": t0, "closing": False,
            "jobs": [{"id": "j-only", "status": "running", "start_ts": t0 - 30, "artifact_dir": "/content/drive/MyDrive/runs/j-only"}],
        }, who="boss", t=t0)
        out_dir = self.d / "out_nowork"
        cfg = self._proj_cfg([
            {"id": "srv-ssh", "label": "SSH 机", "ssh": "u@192.0.2.2", "transport": "ssh", "returned": None,
             "mounts": [], "checks": [], "shared": [], "worker_home": "/data/labmon"},
        ])
        with mock.patch.object(C.time, "time", return_value=t0), \
                mock.patch.object(C.L, "gather", return_value=({"ok": True, "since": None}, {"srv-ssh": (None, "ssh 超时")})):
            C.collect(cfg, out_dir=out_dir, use_ssh=True, write_html=False)
        with mock.patch.object(C.time, "time", return_value=t0 + 200), \
                mock.patch.object(C.L, "gather", return_value=({"ok": True, "since": None}, {"srv-ssh": (None, "ssh 超时")})):
            snap_nw = C.collect(cfg, out_dir=out_dir, use_ssh=True, write_html=False)
        self.assertIsNotNone(snap_nw["no_work_since"])
        keys_nw = {a["key"] for a in snap_nw["alerts"]}
        self.assertIn("host_down:colab-lost:i-lost", keys_nw)
        self.assertNotIn("host_down:srv-ssh", keys_nw)

        self._assert_lan_off_alerts(t0)

    def _assert_lan_off_alerts(self, t0):
        # 4) lan_off：离开内网仅滤 SSH 主机 host_down，保留 Agent 与推模式 host_down
        out_lan = self.d / "out_lan"
        cfg_lan = self._proj_cfg([
            {"id": "h-ssh", "label": "SSH 机", "ssh": "u@192.0.2.3", "transport": "ssh", "returned": None,
             "mounts": [], "checks": [], "shared": [], "worker_home": "/data/labmon"},
            {"id": "h-ag", "label": "Agent 机", "ssh": None, "transport": "agent", "standalone": True,
             "platform_kind": "none", "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": ""},
        ])
        save_json(state_dir() / "snapshot.json", {"hosts": [
            {"id": "h-ssh", "status": {"waiting": [{"project": "p-u8", "name": "j1"}]}},
            {"id": "h-ag", "status": {"waiting": [{"project": "p-u8", "name": "j2"}]}},
        ]})
        with mock.patch.object(C.time, "time", return_value=t0), \
                mock.patch.object(C.L, "gather", return_value=({"ok": True, "since": None}, {"h-ssh": (None, "ssh 超时")})), \
                mock.patch.object(C.AG, "probe_for_project", return_value=(None, "Agent 心跳超时")):
            C.collect(cfg_lan, out_dir=out_lan, use_ssh=True, write_html=False)
        with mock.patch.object(C.time, "time", return_value=t0 + 200), \
                mock.patch.object(C.L, "gather", return_value=({"ok": True, "since": None}, {"h-ssh": (None, "ssh 超时")})), \
                mock.patch.object(C.AG, "probe_for_project", return_value=(None, "Agent 心跳超时")):
            snap_in = C.collect(cfg_lan, out_dir=out_lan, use_ssh=True, write_html=False)
        self.assertIn("host_down:h-ssh", {a["key"] for a in snap_in["alerts"]})
        self.assertIn("host_down:h-ag", {a["key"] for a in snap_in["alerts"]})

        # 本机离开内网后：SSH 主机 host_down 滤除，Agent 与推模式 host_down 照留
        with mock.patch.object(C.time, "time", return_value=t0 + 260), \
                mock.patch.object(C.L, "gather", return_value=({"ok": False, "since": t0 + 260}, {"h-ssh": (None, "本机不在内网")})), \
                mock.patch.object(C.AG, "probe_for_project", return_value=(None, "Agent 心跳超时")):
            snap_off = C.collect(cfg_lan, out_dir=out_lan, use_ssh=True, write_html=False)
        keys_off = {a["key"] for a in snap_off["alerts"]}
        self.assertNotIn("host_down:h-ssh", keys_off)
        self.assertIn("host_down:h-ag", keys_off)
        self.assertIn("host_down:colab-lost:i-lost", keys_off)

    def test_hourly_agent_lease_cut(self):
        host = EP._agent_host_cfg(dict(host_id="vm", project="p-u8", colab_pool="colab:demo"))
        q = dict(id="q1", host="vm", name="训练", root="/work", jobs="jobs.txt", type="gpu_queue",
                 discover=False, reg=False, hide_done_hours=24)
        cfg = self._proj_cfg([host], [q])
        now = time.time()
        raw = dict(jobs=[dict(name="long", cmd="true", est_min=364)], marks={}, log_tail=[], lock_alive=False,
                   current=[], activity=now, worker=dict(wait="租期截止前跑不完", held="deadline"))
        probe = dict(t=now, gpu=[], gpu_procs=[], checks=[], queues=dict(q1=raw))
        snap = C.build(cfg, {"vm": (probe, None)}, self.d / "hourly", dict(ok=True, since=None), {"hosts": []})
        item, = [a for a in snap["alerts"] if a["key"] == "host_cut:q1:vm"]
        self.assertEqual(item["to"], "both")
        self.assertIn("按时计费", item["msg"])

    def test_external_lease_host_expiring_and_host_cut(self):
        """外租短租主机（platform_kind='other' + lease_until）触发 host_expiring（24h/6h 两档）与 host_cut；SCM 主机不触发。"""
        out_dir = self.d / "out_ext"
        t0 = 1_795_100_000.0
        lease_24 = t0 + 12 * 3600
        lease_6 = t0 + 3 * 3600
        lease_far = t0 + 48 * 3600
        root = self.d / "proj"
        (root / "jobs").mkdir(parents=True)
        (root / "state").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("job_long :: echo hi # est_min=600\n", encoding="utf-8")

        def run_case(lease_ts: float, platform_kind: str = "other", active: bool = True, held: str | None = None):
            h = {
                "id": "ext-1", "label": "外租 A100", "ssh": "u@192.0.2.8", "transport": "ssh",
                "standalone": platform_kind == "other", "platform_kind": platform_kind,
                "lease_until": time.strftime("%Y-%m-%d %H:%M", time.localtime(lease_ts)),
                "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": "",
            }
            q = {
                "id": "q1", "name": "车道 1", "host": "ext-1", "root": str(root), "jobs": "jobs/q.txt",
                "type": "gpu_queue", "discover": False, "reg": False, "hide_done_hours": 24,
            }
            cfg = self._proj_cfg([h], [q] if active else [])
            raw_q = {
                "jobs": [{"name": "job_long", "cmd": "echo hi", "est_min": 600}],
                "marks": {}, "log_tail": [], "lock_alive": False, "current": [], "activity": t0 - 10,
                "worker": {"wait": "租期截止前跑不完（估 600 分钟）", "held": held},
            }
            probe = ({"t": t0, "gpu": [], "gpu_procs": [], "checks": [], "queues": {"q1": raw_q} if active else {}}, None)
            glob = {"hosts": [{"id": "ext-1", "lease_end": lease_ts}]}
            with mock.patch.object(C.time, "time", return_value=t0):
                return C.build(cfg, {"ext-1": probe}, out_dir, {"ok": True, "since": None}, glob)

        self._assert_lease_windows(run_case, lease_far, lease_24, lease_6)

    def _assert_lease_windows(self, run_case, lease_far, lease_24, lease_6):
        # 距到期 > 24h：不报 host_expiring
        s_far = run_case(lease_far)
        self.assertFalse(any(a["key"].startswith("host_expiring:") for a in s_far["alerts"]))

        # 距到期 12h：报 24h 档 host_expiring（to="agent"）
        s_24 = run_case(lease_24)
        k24 = f"host_expiring:ext-1:24h:{round(lease_24)}"
        by24 = {a["key"]: a for a in s_24["alerts"]}
        self.assertIn(k24, by24)
        self.assertEqual(by24[k24]["to"], "agent")
        self.assertIn("回传本机或持久存储", by24[k24]["msg"])

        # 距到期 3h 且被 deadline 挡住：报 6h 档 host_expiring 与 host_cut（to="both"）
        s_6 = run_case(lease_6, held="deadline")
        by6 = {a["key"]: a for a in s_6["alerts"]}
        self.assertIn(f"host_expiring:ext-1:6h:{round(lease_6)}", by6)
        kcut = f"host_cut:q1:ext-1:{round(lease_6)}"
        self.assertIn(kcut, by6)
        self.assertEqual(by6[kcut]["to"], "both")
        self.assertIn("labmon host edit ext-1 --until", by6[kcut]["msg"])
        self.assertIn("外平台续租", by6[kcut]["page"])

        # SCM 集群主机（非外租）被预备续租 deadline 挡住：不报 host_cut，也不报外租 host_expiring
        s_scm = run_case(lease_6, platform_kind="scm", held="deadline")
        self.assertFalse(any(a["key"].startswith("host_cut:") for a in s_scm["alerts"]))
        self.assertFalse(any(a["key"].startswith("host_expiring:") for a in s_scm["alerts"]))

        # 项目无活（no_work_since）：外租 host_expiring（to="agent"）自动滤除
        s_idle = run_case(lease_6, active=False)
        self.assertIsNotNone(s_idle["no_work_since"])
        self.assertFalse(any(a["key"].startswith("host_expiring:") for a in s_idle["alerts"]))

    def test_disk_low_unifies_standalone_shared_and_ephemeral_wording(self):
        """disk_low:<主机>:<路径> 消费 host_caps 生成贴合盘类型的处置文案（无旧 ephemeral_disk_low）。"""
        out_dir = self.d / "out_disk"
        t0 = 1_795_200_000.0
        gib = 1024 ** 3
        hosts = [
            {"id": "st-1", "label": "独立机 1", "quiet_offline": True, "ssh": "u@192.0.2.10", "standalone": True, "platform_kind": "none",
             "returned": None, "mounts": [{"path": "/work", "label": "工作盘", "min_gb": 20}], "checks": [], "shared": [], "worker_home": ""},
            {"id": "cl-1", "label": "集群机 1", "ssh": "u@192.0.2.11", "standalone": False, "platform_kind": "scm",
             "returned": None, "mounts": [{"path": "/data", "label": "共享盘", "min_gb": 50}], "checks": [], "shared": [], "worker_home": "/data/labmon"},
        ]
        cfg = self._proj_cfg(hosts)
        glob = {"hosts": [
            {"id": "st-1", "status": {"waiting": [{"project": "p-u8", "name": "j1"}]}},
            {"id": "cl-1", "status": {"waiting": [{"project": "p-u8", "name": "j2"}]}},
        ]}
        probes = {
            "st-1": ({"t": t0, "gpu": [], "gpu_procs": [], "checks": [],
                      "mounts": {"/work": {"total": 100 * gib, "avail": 5 * gib, "used": 95 * gib}}}, None),
            "cl-1": ({"t": t0, "gpu": [], "gpu_procs": [], "checks": [],
                      "mounts": {"/data": {"total": 500 * gib, "avail": 10 * gib, "used": 490 * gib}}}, None),
        }
        with mock.patch.object(C.time, "time", return_value=t0):
            snap = C.build(cfg, probes, out_dir, {"ok": True, "since": None}, glob)
        by_key = {a["key"]: a for a in snap["alerts"]}
        self.assertIn("disk_low:st-1:/work", by_key)
        self.assertIn("labmon worker clean st-1", by_key["disk_low:st-1:/work"]["msg"])
        self.assertNotIn("组内服务器页", by_key["disk_low:st-1:/work"]["msg"])
        self.assertIn("disk_low:cl-1:/data", by_key)
        self.assertIn("组内服务器页「共享盘」", by_key["disk_low:cl-1:/data"]["msg"])

    def test_ram_high_alert_agent_only_and_cross_host_merge(self):
        """#873：ram_high:<by>:<cls> 跨主机合并、严格 to='agent'（不进 user_alerts 与工作台红点）、无关项目不混入。"""
        out_dir = self.d / "out_ram_high"
        t0 = 1_795_090_000.0
        hosts = [
            {"id": "h1", "label": "机器 A", "ssh": "u@192.0.2.21", "transport": "ssh", "returned": None,
             "mounts": [], "checks": [], "shared": [], "worker_home": "/data/labmon"},
            {"id": "h2", "label": "机器 B", "ssh": "u@192.0.2.22", "transport": "ssh", "returned": None,
             "mounts": [], "checks": [], "shared": [], "worker_home": "/data/labmon"},
        ]
        queues = [
            {"id": "l1", "name": "车道 1", "label": "车道 1", "type": "gpu_queue", "host": "h1", "root": "/data/p1", "jobs": "jobs/q1.txt", "discover": False},
            {"id": "l2", "name": "车道 2", "label": "车道 2", "type": "gpu_queue", "host": "h2", "root": "/data/p1", "jobs": "jobs/q2.txt", "discover": False},
        ]
        cfg = self._proj_cfg(hosts, queues=queues, pid="p-ram")
        glob = {"hosts": [
            {"id": "h1", "status": {"running": [
                {"kind": "queue", "project": "p-ram", "root": "/data/p1", "queue": "jobs/q1.txt", "name": "exp_s1",
                 "ram_fit": {"peak": 2.0, "ram": 24.0, "sug": 4, "by": "tag", "cls": "big_hint"}},
                {"kind": "queue", "project": "other-proj", "root": "/data/other", "queue": "jobs/o.txt", "name": "other_s1",
                 "ram_fit": {"peak": 1.0, "ram": 32.0, "sug": 3, "by": "tag", "cls": "big_hint"}},
            ]}},
            {"id": "h2", "status": {"running": [
                {"kind": "queue", "project": "p-ram", "root": "/data/p1", "queue": "jobs/q2.txt", "name": "exp_s2",
                 "ram_fit": {"peak": 2.8, "ram": 24.0, "sug": 5, "by": "tag", "cls": "big_hint"}},
            ]}},
        ]}
        for host in glob["hosts"]:
            for r in host["status"]["running"]:
                r["vram_fit"] = dict(by="tag", cls="big_hint", vram=24, peak=2)
        glob["hosts"][0]["status"]["running"][0]["vram_fit"]["util_mean"] = 12
        probe_ok = {"t": t0, "gpu": [], "gpu_procs": [], "checks": [], "mounts": {}, "queues": {}}
        probes = {"h1": (probe_ok, None), "h2": (probe_ok, None)}
        with mock.patch.object(C.time, "time", return_value=t0):
            snap = C.build(cfg, probes, out_dir, {"ok": True, "since": None}, glob)
        vf, = [a for a in snap["alerts"] if a["key"].startswith(("vram_high:", "gpu_low:"))]
        self.assertEqual((vf["key"], vf["to"]), ("vram_high:tag:big_hint", "agent"))
        for text in ("exp_s1", "exp_s2", "单卡 vram=24", "独用期间平均 GPU 利用率约 12%", "在跑任务不必停"):
            self.assertIn(text, vf["msg"])
        self.assertNotIn("other_s1", vf["msg"])
        ram_als = [a for a in snap["alerts"] if a["key"].startswith("ram_high:")]
        self.assertEqual(len(ram_als), 1)
        a = ram_als[0]
        self.assertEqual((a["key"], a["to"]), ("ram_high:tag:big_hint", "agent"))
        self.assertIn("exp_s1", a["msg"])
        self.assertIn("exp_s2", a["msg"])
        self.assertIn("ram=5", a["msg"])
        self.assertNotIn("other_s1", a["msg"])
        # 严格不进工作台用户告警（user_alerts）
        self.assertFalse(any(x["key"].startswith("ram_high:") for x in C.user_alerts(snap["alerts"])))

    def test_ram_and_cpu_high_alerts_on_shared_pool_lanes(self):
        """#873 P1-1 回归：共有算力池共享清单车道（lane.host=pool:<id>, shared=<id>）在成员机进/不进 snap['hosts'] 两种场景均正常跨机产出 ram_high: 与 cpu_high:，且离线 worker 不误报。"""
        t0 = 1_795_095_000.0
        raw_q = {
            "jobs": [{"name": "exp_s1", "cmd": "true"}, {"name": "exp_s2", "cmd": "true"}],
            "marks": {}, "log_tail": [], "lock_alive": False, "current": [], "activity": t0 - 10,
        }
        q_pool = {
            "id": "l_pool", "name": "共享车道", "label": "共享车道", "type": "gpu_queue",
            "host": "pool:p1", "read_via": "h1", "reg_shared": "p1",
            "root": "/data/p1", "jobs": "jobs/pool.txt", "discover": False,
        }
        h_pool = {"id": "pool:p1", "label": "算力池 P1", "pool": True, "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": ""}
        h1 = {"id": "h1", "label": "成员机 1", "ssh": "u@192.0.2.31", "transport": "ssh", "returned": None,
              "mounts": [], "checks": [], "shared": [], "worker_home": "/data/labmon"}
        h2 = {"id": "h2", "label": "成员机 2", "ssh": "u@192.0.2.32", "transport": "ssh", "returned": None,
              "mounts": [], "checks": [], "shared": [], "worker_home": "/data/labmon"}
        glob = self._pool_snapshot(t0)
        for host in glob["hosts"]:
            r = host["status"]["running"][0]
            r["vram_fit"] = dict(by="tag", cls=r["ram_fit"]["cls"], peak=1.5, vram=36)
        probe_h1 = {"t": t0, "gpu": [], "gpu_procs": [], "checks": [], "mounts": {}, "queues": {"l_pool": raw_q}}
        probe_h2 = {"t": t0, "gpu": [], "gpu_procs": [], "checks": [], "mounts": {}, "queues": {}}

        # 场景 1：物理成员机 h1/h2 也在 snap["hosts"] 中，但共享车道 lane.host="pool:p1"
        cfg1 = self._proj_cfg([h_pool, h1, h2], queues=[q_pool], pid="p-pool")
        with mock.patch.object(C.time, "time", return_value=t0):
            snap1 = C.build(cfg1, {"pool:p1": (None, None), "h1": (probe_h1, None), "h2": (probe_h2, None)},
                            self.d / "out_pool_1", {"ok": True, "since": None}, glob)
        by1 = {a["key"]: a for a in snap1["alerts"]}
        self.assertIn("ram_high:tag:pool_big", by1)
        self.assertEqual(by1["ram_high:tag:pool_big"]["to"], "agent")
        self.assertIn("exp_s1", by1["ram_high:tag:pool_big"]["msg"])
        self.assertIn("exp_s2", by1["ram_high:tag:pool_big"]["msg"])
        self.assertIn("ram=5", by1["ram_high:tag:pool_big"]["msg"])
        self.assertIn("cpu_high:tag:pool_big", by1)
        self.assertNotIn("ram_high:tag:stale_only", by1)

        # 场景 2：项目仅配池（h1 标 reader_only 不进 snap["hosts"]，h2 仅在 glob["hosts"]），仍跨机合并且跳过离线 h3
        cfg2 = self._proj_cfg([h_pool, dict(h1, reader_only=True)], queues=[q_pool], pid="p-pool")
        with mock.patch.object(C.time, "time", return_value=t0):
            snap2 = C.build(cfg2, {"pool:p1": (None, None), "h1": (probe_h1, None)},
                            self.d / "out_pool_2", {"ok": True, "since": None}, glob)
        self.assertEqual([h["id"] for h in snap2["hosts"]], ["pool:p1"])
        by2 = {a["key"]: a for a in snap2["alerts"]}
        self.assertIn("ram_high:tag:pool_big", by2)
        self.assertIn("exp_s1", by2["ram_high:tag:pool_big"]["msg"])
        self.assertIn("exp_s2", by2["ram_high:tag:pool_big"]["msg"])
        self.assertIn("cpu_high:tag:pool_big", by2)
        self.assertNotIn("ram_high:tag:stale_only", by2)
        for alerts in (by1, by2):
            vf = alerts["vram_high:tag:pool_big"]
            self.assertEqual(vf["to"], "agent")
            self.assertIn("exp_s1", vf["msg"])
            self.assertIn("exp_s2", vf["msg"])
            self.assertNotIn("利用率", vf["msg"])
            self.assertNotIn("vram_high:tag:stale_only", alerts)

    def _pool_snapshot(self, t0):
        glob = {"hosts": [
            {"id": "h1", "label": "成员机 1", "worker_up": True, "status": {
                "t": t0, "shared_pools": ["p1"], "shared_scope": {"p1": None}, "caps": ["shared"],
                "running": [{
                    "kind": "queue", "project": "p-pool", "shared": "p1", "root": "/data/p1", "queue": "jobs/pool.txt",
                    "name": "exp_s1", "cpus": 8,
                    "ram_fit": {"peak": 2.0, "ram": 24.0, "sug": 4, "by": "tag", "cls": "pool_big"},
                    "cpu_fit": {"how": "high", "avg": 1.0, "peak": 1.2, "give": 8, "sug": 2, "by": "tag", "cls": "pool_big"},
                }],
            }},
            {"id": "h2", "label": "成员机 2", "worker_up": True, "status": {
                "t": t0, "shared_pools": ["p1"], "shared_scope": {"p1": None}, "caps": ["shared"],
                "running": [{
                    "kind": "queue", "project": "p-pool", "shared": "p1", "root": "/data/p1", "queue": "jobs/pool.txt",
                    "name": "exp_s2", "cpus": 8,
                    "ram_fit": {"peak": 2.6, "ram": 24.0, "sug": 5, "by": "tag", "cls": "pool_big"},
                }],
            }},
            {"id": "h3", "label": "离线成员机 3", "worker_up": False, "status": {
                "t": t0 - 3600, "shared_pools": ["p1"], "shared_scope": {"p1": None}, "caps": ["shared"],
                "running": [{
                    "kind": "queue", "project": "p-pool", "shared": "p1", "root": "/data/p1", "queue": "jobs/pool.txt",
                    "name": "exp_stale", "cpus": 8,
                    "ram_fit": {"peak": 1.0, "ram": 32.0, "sug": 3, "by": "tag", "cls": "stale_only"},
                }],
            }},
        ]}
        return glob


class LockDeadAlertTest(MediumTest):
    """#1265：lock_dead 文案杜绝 PID None、区分队列模式，及共享队列 worker 升级/拉起短暂间隙去抖回归测试。"""

    def setUp(self):
        self.d = isolated(self, reset_overview=True).resolve()
        (self.d / "hosts.toml").write_text("", encoding="utf-8")

    def _cfg(self, hosts: list[dict], queues: list[dict], pid: str = "p-ld", interval: int = 60) -> dict:
        return {
            "id": pid, "title": "LockDead Test", "interval": interval, "refresh": 60,
            "history_hours": 24, "hide_done_hours": 24, "hosts": hosts, "queues": queues,
            "groups": [], "auto_groups": False, "markers": [],
            "alerts": {"stale_min": 5, "log_silent_min": 60, "gpu_idle_util": 5, "gpu_idle_min": 30},
        }

    def _shared_setup(self, t0: float, *, pid: str = "p-sh") -> tuple[dict, dict, dict]:
        h_pool = {"id": "pool:p1", "label": "算力池 P1", "pool": True, "returned": None,
                  "mounts": [], "checks": [], "shared": [], "worker_home": ""}
        h1 = {"id": "h1", "label": "成员机 1", "ssh": "u@192.0.2.41", "transport": "ssh", "returned": None,
              "mounts": [], "checks": [], "shared": [], "worker_home": "/data/labmon", "reader_only": True}
        q_pool = {
            "id": "l_pool", "name": "车道 1", "label": "", "type": "gpu_queue",
            "host": "pool:p1", "read_via": "h1", "reg_shared": "p1", "reg": True, "reg_live": True,
            "root": "/data/p1", "jobs": "jobs/pool.txt", "discover": False,
        }
        raw_q = {"jobs": [{"name": "j1", "cmd": "true"}], "marks": {}, "log_tail": [],
                 "lock_alive": False, "lock_pid": None, "current": [], "activity": t0 - 10}
        probes = {
            "pool:p1": (None, None),
            "h1": ({"t": t0, "gpu": [], "gpu_procs": [], "checks": [], "mounts": {}, "queues": {"l_pool": raw_q}}, None),
        }
        glob_up = {"hosts": [{"id": "h1", "label": "成员机 1", "worker_up": True, "worker_slow": False, "status": {
            "t": t0, "caps": ["shq1", "shq2"], "shared_pools": ["p1"], "shared_scope": {"p1": None}, "shared_lists": [],
        }}]}
        return self._cfg([h_pool, h1], [q_pool], pid=pid), probes, glob_up

    def test_est_low_and_task_lease(self):
        t = time.time()
        cfg, probes, glob = self._shared_setup(t)
        raw = probes["h1"][0]["queues"]["l_pool"]
        raw["jobs"][0]["est_min"] = 170
        raw["current"] = [dict(name="j1", alive=True, t0=t - 340 * 60, host="h1")]
        raw["worker"] = {"dur": {"j1": {"min": 600, "src": "同类历史"}}}
        glob["hosts"][0].update(platform_kind="scm", lease_days=7, lease_end=t + 3600)
        self.enterContext(mock.patch.object(C.PO, "claim_view", return_value={"live": {"h1"}, "returned": set()}))
        snap = C.build(cfg, probes, self.d / "shared", {"ok": True}, glob, t=t)
        self.assertEqual(snap["jobs"][0]["dur_min"], 600)
        self.assertEqual([(a["key"].split(":")[0], a["to"]) for a in snap["alerts"]
                          if a["key"].startswith(("task_lease:", "est_low:"))], [("task_lease", "both"), ("est_low", "agent")])

    def test_tuning_alerts_stay_agent_without_wait(self):
        from labmon import deploy
        t = time.time()
        out = self.d / "out"
        self.enterContext(mock.patch.dict(deploy.RUNNING, started=t - 86400))
        save_json(WT.state_file(out), {"wait_t": t - WT.WAIT_ALERT_GRACE_S - 1})
        alerts = [C.alert(k + ":x", "agent", k) for k in ("ram_high", "vram_high", "cpu_high", "est_low", "cpu_low")]
        snap = dict(alerts=alerts, lanes=[], jobs=[dict(id="a", status="running")])
        C._wait_gone({"id": "p"}, snap, out, t)
        self.assertEqual([a["to"] for a in alerts], ["agent", "agent", "agent", "agent", "both"])
        self.assertEqual([k for k, _ in C.user_alerts(alerts, keys=True)], ["cpu_low:x"])

    def test_task_lease_whole_pool_and_execution_host(self):
        t = time.time()
        cfg, probes, glob = self._shared_setup(t)
        raw = probes["h1"][0]["queues"]["l_pool"]
        raw["jobs"][0]["est_min"] = 120
        h1 = glob["hosts"][0]
        h1.update(platform_kind="scm", lease_days=7, lease_end=t + 3600)
        h2 = dict(h1, id="h2", lease_end=t + 86400)
        glob["hosts"].append(h2)

        def risks():
            snap = C.build(cfg, probes, self.d / "shared", {"ok": True}, glob, t=t)
            return [a for a in snap["alerts"] if a["key"].startswith("task_lease:")]

        self.assertFalse(risks())
        h2["lease_end"] = t + 5400
        queued = risks()[0]
        self.assertIn(":j1:late:", queued["key"])
        self.assertIn("候选机最晚", queued["page"])
        glob["fleet"] = {"ops": {"auto_renew": {"enabled_by_id": {"h1": True}, "force_renew_min": 30}}}
        self.assertFalse(risks())
        del glob["fleet"]
        h2["platform_kind"] = "none"
        self.assertFalse(risks())
        self.enterContext(mock.patch.object(C.PO, "claim_view", return_value={"live": {"h1", "h2"}, "returned": set()}))
        raw["current"] = [dict(name="j1", alive=True, t0=t - 60, host="h1")]
        self.assertIn("在跑", risks()[0]["page"])
        raw["current"][0]["host"] = "h2"
        self.assertFalse(risks())


    def test_lock_dead_wording_no_pid_none(self):
        """#1265：lock_dead 文案绝不输出 PID None，且区分共享队列、worker 托管与传统 gpu_queue.sh 锁进程。"""
        t0 = 1_796_000_000.0
        h = {"id": "h1", "label": "机器 1", "ssh": "u@192.0.2.40", "transport": "ssh", "returned": None,
             "mounts": [], "checks": [], "shared": [], "worker_home": "/data/labmon"}
        q_trad_pid = {"id": "q_pid", "name": "车道 1", "label": "", "type": "gpu_queue", "host": "h1",
                      "root": "/data/p", "jobs": "jobs/a.txt", "discover": False}
        q_trad_none = {"id": "q_none", "name": "车道 2", "label": "", "type": "gpu_queue", "host": "h1",
                       "root": "/data/p", "jobs": "jobs/b.txt", "discover": False}
        q_reg_none = {"id": "q_reg", "name": "车道 3", "label": "", "type": "gpu_queue", "host": "h1",
                      "root": "/data/p", "jobs": "jobs/c.txt", "discover": False, "reg": True, "reg_live": True}
        mk_q = lambda lp: {"jobs": [{"name": "j1", "cmd": "true"}], "marks": {}, "log_tail": [],
                           "lock_alive": False, "lock_pid": lp, "current": [], "activity": t0 - 10}
        probe = ({"t": t0, "gpu": [], "gpu_procs": [], "checks": [], "mounts": {},
                  "queues": {"q_pid": mk_q(43210), "q_none": mk_q(None), "q_reg": mk_q(None)}}, None)
        snap = C.build(self._cfg([h], [q_trad_pid, q_trad_none, q_reg_none]), {"h1": probe},
                       self.d / "out_ld_1", {"ok": True, "since": None}, {"hosts": []}, t=t0)
        by_k = {a["key"]: a for a in snap["alerts"] if a["key"].startswith("lock_dead:")}
        self.assertIn("lock_dead:q_pid:43210", by_k)
        self.assertIn("（PID 43210）", by_k["lock_dead:q_pid:43210"]["msg"])
        self.assertIn("lock_dead:q_none", by_k)
        self.assertNotIn("PID None", by_k["lock_dead:q_none"]["msg"])
        self.assertIn("队列进程不在", by_k["lock_dead:q_none"]["msg"])
        self.assertIn("lock_dead:q_reg", by_k)
        self.assertNotIn("PID None", by_k["lock_dead:q_reg"]["msg"])
        self.assertIn("托管 worker 未运行", by_k["lock_dead:q_reg"]["msg"])
        # 共享队列（无在线 worker、无 lock_pid）：不输出 PID None 且提示共享队列无在线 worker
        cfg_sh, probes_sh, _ = self._shared_setup(t0, pid="p-sh-cold")
        snap_sh = C.build(cfg_sh, probes_sh, self.d / "out_ld_sh", {"ok": True, "since": None}, {"hosts": []}, t=t0)
        sh_als = [a for a in snap_sh["alerts"] if a["key"].startswith("lock_dead:")]
        self.assertEqual([a["key"] for a in sh_als], ["lock_dead:l_pool"])
        self.assertNotIn("PID None", sh_als[0]["msg"])
        self.assertIn("共享队列", sh_als[0]["msg"])

    def test_joint_lock_dead_waits_for_scope_only_with_online_candidate(self):
        """联合登记先于全局快照到达，宽限从登记时算，候选离线立即告警。"""
        t = time.time()
        cfg, probes, glob = self._shared_setup(t)
        cfg["hosts"][0]["id"] = WP.DOMAIN
        probes[WP.DOMAIN] = probes.pop("pool:p1")
        q = cfg["queues"][0]
        q.update(host=WP.DOMAIN, reg_shared=WP.DOMAIN, joint=dict(id="sample"), reg_t=t)
        entry = glob["hosts"][0]
        entry["status"]["caps"].append(WP.JOINT_CAP)
        self.enterContext(mock.patch.object(C.PO, "shared_consumer_view", return_value=(["h1"], {})))

        def dead(out, offset, hosts):
            snap = C.build(cfg, probes, self.d / out, {"ok": True}, {"hosts": hosts}, t=t + offset)
            self.assertFalse(snap["lanes"][0]["managed"])
            return [a["key"] for a in snap["alerts"] if a["key"].startswith("lock_dead:")]

        self.assertEqual(dead("sync", 10, [entry]), [])
        state = load_json(self.d / "sync" / ".labmon" / "state.json", {})["shared_dead"][q["id"]]
        self.assertEqual((state["down_since"], state["down_n"]), (t, 1))
        self.assertEqual(dead("sync", C.SHARED_DEAD_GRACE_S - 1, [entry]), [])
        self.assertEqual(dead("sync", C.SHARED_DEAD_GRACE_S, [entry]), ["lock_dead:l_pool"])
        self.assertEqual(dead("lost", 10, [entry]), [])
        self.assertEqual(dead("lost", 20, []), ["lock_dead:l_pool"])
        for i, hosts in enumerate(([], [dict(entry, worker_up=False)], [dict(entry, id="h2")],
                                   [dict(entry, status={"caps": []})])):
            with self.subTest(case=i):
                self.assertEqual(dead(f"offline{i}", 10, hosts), ["lock_dead:l_pool"])

        self.assertEqual(dead("skew", -5, [entry]), [])
        self.assertEqual(dead("future", -6, [entry]), ["lock_dead:l_pool"])
        q.pop("reg_t")
        self.assertEqual(dead("missing", 10, [entry]), ["lock_dead:l_pool"])

    def test_joint_no_consumer_requires_new_board_and_suppresses_lock_dead(self):
        from labmon import joint
        t = time.time()
        cfg, probes, _ = self._shared_setup(t)
        cfg["queues"][0].update(joint=dict(id="sample"))
        with mock.patch.object(joint, "views", return_value={"sample": dict(joint_state="blocked")}):
            for i, at in enumerate((None, None, t, t, t + 1)):
                glob = dict(hosts=[], generated=at)
                snap = C.build(cfg, probes, self.d / "joint", {"ok": True}, glob, t=t + 10 * i)
                self.assertEqual(snap["jobs"][0]["nofit_reason"], "no_consumer")
                self.assertEqual(snap["lanes"][0]["no_consumer_confirmed"], i == 4)
                alerts = [a["key"] for a in snap["alerts"] if a["key"].startswith(("lock_dead:", "no_consumer:"))]
                self.assertEqual(alerts, ["no_consumer:sample"] if i == 4 else [])

    def test_shared_queue_transient_gap_debounced_and_recovers(self):
        """#1265：共享队列在 worker 升级/拉起单轮瞬时不可达期间去抖不误报，恢复后清零可再次去抖。"""
        t0 = 1_796_010_000.0
        cfg, probes, glob_up = self._shared_setup(t0, pid="p-sh-gap")
        out_dir = self.d / "out_sh_gap"
        glob_down = {"hosts": [{"id": "h1", "label": "成员机 1", "worker_up": False, "worker_slow": False, "error": "ssh 超时"}]}
        lan_ok = {"ok": True, "since": None}
        # 轮 1：新鲜在线
        s1 = C.build(cfg, probes, out_dir, lan_ok, glob_up, t=t0)
        self.assertFalse(any(a["key"].startswith("lock_dead:") for a in s1["alerts"]))
        # 轮 2（+60s）：升级/瞬时不可达第 1 轮，去抖不误报
        s2 = C.build(cfg, probes, out_dir, lan_ok, glob_down, t=t0 + 60)
        self.assertFalse(any(a["key"].startswith("lock_dead:") for a in s2["alerts"]))
        # 轮 3（+100s，距首次不可达 40s < SHARED_DEAD_GRACE_S）：仍在宽限窗内，不误报
        s3 = C.build(cfg, probes, out_dir, lan_ok, glob_down, t=t0 + 100)
        self.assertFalse(any(a["key"].startswith("lock_dead:") for a in s3["alerts"]))
        # 轮 4（+110s）：新 worker 上线恢复
        s4 = C.build(cfg, probes, out_dir, lan_ok, glob_up, t=t0 + 110)
        self.assertFalse(any(a["key"].startswith("lock_dead:") for a in s4["alerts"]))
        # 轮 5（+170s）：再次单轮不可达，重新进入去抖不误报
        s5 = C.build(cfg, probes, out_dir, lan_ok, glob_down, t=t0 + 170)
        self.assertFalse(any(a["key"].startswith("lock_dead:") for a in s5["alerts"]))

    def test_shared_queue_sustained_outage_and_relaunch_grace(self):
        """#1265：共享队列持续不可达满宽限窗仍正常告警；刚经 relaunch 拉起享宽限，超时未起照报。"""
        t0 = 1_796_020_000.0
        cfg, probes, glob_up = self._shared_setup(t0, pid="p-sh-dead")
        out_dir = self.d / "out_sh_dead"
        glob_down = {"hosts": [{"id": "h1", "label": "成员机 1", "worker_up": False, "worker_slow": False, "status": {
            "t": t0 - 300, "caps": ["shq1", "shq2"], "shared_pools": ["p1"], "shared_scope": {"p1": None},
        }}]}
        lan_ok = {"ok": True, "since": None}
        # 1) 持续不可达：轮 1 在线 -> 轮 2 不可达抑制 -> 满 SHARED_DEAD_GRACE_S 仍不可达正常报 lock_dead
        C.build(cfg, probes, out_dir, lan_ok, glob_up, t=t0)
        s2 = C.build(cfg, probes, out_dir, lan_ok, glob_down, t=t0 + 60)
        self.assertFalse(any(a["key"].startswith("lock_dead:") for a in s2["alerts"]))
        s3 = C.build(cfg, probes, out_dir, lan_ok, glob_down, t=t0 + 60 + C.SHARED_DEAD_GRACE_S)
        als = [a for a in s3["alerts"] if a["key"].startswith("lock_dead:")]
        self.assertEqual([a["key"] for a in als], ["lock_dead:l_pool"])
        self.assertNotIn("PID None", als[0]["msg"])
        self.assertIn("没有在线 worker 托管该共享队列", als[0]["msg"])
        # 2) 冷启动但 relaunch.json 记录成员机刚成功拉起：首轮宽限不误报，超窗仍未起照常告警
        (self.d / "hosts.toml").write_text('[pools.p1]\nlabel = "算力池 P1"\nhosts = ["h1"]\n', encoding="utf-8")
        save_json(state_dir() / "relaunch.json", {"h1": {"t": t0 - 10, "rc": 0, "err": ""}})
        cfg_r, probes_r, _ = self._shared_setup(t0, pid="p-sh-relaunch")
        out_r = self.d / "out_sh_relaunch"
        sr1 = C.build(cfg_r, probes_r, out_r, lan_ok, glob_down, t=t0)
        self.assertFalse(any(a["key"].startswith("lock_dead:") for a in sr1["alerts"]))
        sr2 = C.build(cfg_r, probes_r, out_r, lan_ok, glob_down, t=t0 + C.SHARED_DEAD_GRACE_S + 5)
        self.assertEqual([a["key"] for a in sr2["alerts"] if a["key"].startswith("lock_dead:")], ["lock_dead:l_pool"])

    def test_shared_queue_mid_outage_relaunch_extends_once_without_reset_loop(self):
        """#1265 Codex R1 P2：已进入失联去抖期间发生新的 relaunch 成功，宽限窗从拉起时刻顺延一次；同一次拉起超 120s 仍照报。"""
        t0 = 1_796_030_000.0
        (self.d / "hosts.toml").write_text('[pools.p1]\nlabel = "算力池 P1"\nhosts = ["h1"]\n', encoding="utf-8")
        cfg, probes, glob_up = self._shared_setup(t0, pid="p-sh-mid")
        out_dir = self.d / "out_sh_mid"
        glob_down = {"hosts": [{"id": "h1", "label": "成员机 1", "worker_up": False, "worker_slow": False, "status": {
            "t": t0 - 300, "caps": ["shq1", "shq2"], "shared_pools": ["p1"], "shared_scope": {"p1": None},
        }}]}
        lan_ok = {"ok": True, "since": None}
        # t0 在线 -> t0+60 首次失联进入去抖
        C.build(cfg, probes, out_dir, lan_ok, glob_up, t=t0)
        s1 = C.build(cfg, probes, out_dir, lan_ok, glob_down, t=t0 + 60)
        self.assertFalse(any(a["key"].startswith("lock_dead:") for a in s1["alerts"]))
        # t0+170 成员机经 overview.relaunch 成功拉起 -> t0+180（虽距原失联已满 120s，但刚拉起仅 10s）不误报
        relaunch_t = t0 + 170
        save_json(state_dir() / "relaunch.json", {"h1": {"t": relaunch_t, "rc": 0, "err": ""}})
        s2 = C.build(cfg, probes, out_dir, lan_ok, glob_down, t=t0 + 180)
        self.assertFalse(any(a["key"].startswith("lock_dead:") for a in s2["alerts"]))
        # t0+240（距同一次拉起 70s < 120s）：仍在本次拉起宽限窗内，且绝不重复重置 down_since
        s3 = C.build(cfg, probes, out_dir, lan_ok, glob_down, t=t0 + 240)
        self.assertFalse(any(a["key"].startswith("lock_dead:") for a in s3["alerts"]))
        # t0+290（距同一次拉起恰好满 120s）：未恢复上线，必须照报 lock_dead（未因反复读同一 relaunch.json 无限延期）
        s4 = C.build(cfg, probes, out_dir, lan_ok, glob_down, t=relaunch_t + C.SHARED_DEAD_GRACE_S)
        als = [a for a in s4["alerts"] if a["key"].startswith("lock_dead:")]
        self.assertEqual([a["key"] for a in als], ["lock_dead:l_pool"])
        self.assertNotIn("PID None", als[0]["msg"])


class FailureEventTest(MediumTest):
    def setUp(self):
        self.d = isolated(self, lan="on", hosts_toml=NO_HOSTS)
        path = self.d / "m.toml"
        path.write_text('id = "demo"\n', encoding="utf-8")
        self.pid = register(path)
        self.out = PJ.out_dir(self.pid)
        self.sf = WT.state_file(self.out)
        self.cfg = PJ.load_cfg(self.pid)
        self.host = {"id": "node", "label": "测试机", "returned": False, "mounts": [], "checks": [], "shared": [], "worker_home": ""}
        self.q = {"id": "q", "host": "node", "name": "测试", "type": "gpu_queue",
                  "root": "/demo", "jobs": "jobs.txt", "discover": False}

        self.seq = 0

    def publish(self, mark=100, aid=None, *, log=False, stale=False, offline=False, observed=None, now=None, other=False):
        now = time.time() if now is None else now
        seq = self.seq if observed is None else observed
        raw = {"retry_seq": seq, "failures": {"task": {"seq": seq, "mtime": mark}},
               "jobs": [{"name": "task", "attempt_id": aid}], "marks": {"task.failed": mark},
               "log_tail": ["2025-01-01 00:00:00Z 失败 task"] if log else []}
        cfg = dict(self.cfg, hosts=[self.host], queues=[self.q])
        probes = {"node": ({"queues": {"q": raw}, "t": now, "gpus": []}, None)}
        if other:
            cfg["queues"].append(dict(self.q, id="other", jobs="second.txt"))
            probes["node"][0]["queues"]["other"] = dict(raw, retry_seq=0, failures={"task": {"seq": 0, "mtime": mark}})
        if offline:
            probes["node"] = (None, "离线")
        if stale:
            cfg["hosts"].append(dict(self.host, id="other"))
            cfg["queues"].append(dict(self.q, host="other", id="other"))
            probes["other"] = (None, "离线")
        snap = C.build(cfg, probes, self.out, {"ok": True}, {}, t=now)
        if stale:
            self.assertTrue(any(lane.get("stale") for lane in snap["lanes"]))
        WT.publish_snapshot(self.out, snap)
        self.failures = [a for a in snap["alerts"] if a["key"].startswith("failed:")]
        return self.failures[0]

    def test_quiet_offline_keeps_online_failure(self):
        self.host.update(standalone=True, platform_kind="none", quiet_offline=True)
        self.assertEqual(self.publish()["job"], "task")

    def poll(self, **kwargs):
        result = WT.wait(self.pid, on_deliver=lambda _: None, **kwargs)
        return [k for k in result["new"] if k.startswith("failed:")]

    def remote(self):
        self.seq += 1
        return dict(self.q, ok=True, retried=["task"], retry_seq=self.seq)

    def retry(self, before_reset=None):
        handler = mock.Mock()
        project = SV.Project(self.pid)
        project.wake = mock.Mock()
        handler.board.projects = {self.pid: project}
        body = dict(project=self.pid, host="node", jobs="jobs.txt", all_failed=True)

        def remote_retry(*args, **kwargs):
            res = self.remote()
            if before_reset:
                before_reset()
            return res

        with mock.patch.object(SV.QCTL, "retry_jobs", side_effect=remote_retry), mock.patch.object(SV, "log"):
            SV.Handler._api_queue_retry(handler, "", body, mock.Mock())
        project.wake.set.assert_called_once_with()

    def test_attempt_delivered_before_retry_reset(self):
        first = self.publish(aid="a")["key"]
        self.assertEqual(self.poll(), [first])
        def collect_and_deliver():
            self.second = self.publish(aid="b")["key"]
            self.assertTrue(self.second.endswith(":a:b"))
            self.assertEqual(self.poll(), [self.second])

        self.retry(collect_and_deliver)
        self.assertEqual(self.publish(aid="b")["key"], self.second)
        self.assertEqual(self.poll(), [])

    def test_changed_time_delivered_before_reset(self):
        first = self.publish()["key"]
        self.assertTrue(first.endswith(":t:100"))
        self.assertEqual(self.poll(), [first])

        def collect_and_deliver():
            self.second = self.publish(101)["key"]
            self.assertTrue(self.second.endswith(":t:101"))
            self.assertEqual(self.poll(), [self.second])

        self.retry(collect_and_deliver)
        self.assertEqual(self.poll(), [])
        self.assertEqual(self.publish(101)["key"], self.second)
        self.assertEqual(self.poll(), [])

    def test_identical_mark_already_delivered_during_retry(self):
        for mark in (None, 100):
            first = self.publish(mark)["key"]

            def collect_and_deliver():
                self.second = self.publish(mark)["key"]
                self.assertNotEqual(first, self.second)
                self.assertEqual(self.poll(), [self.second])

            self.retry(collect_and_deliver)
            self.assertEqual(self.poll(), [])
            self.assertEqual(self.publish(mark)["key"], self.second)
            self.assertEqual(self.poll(), [])

    def test_repeated_collisions_then_changed_time(self):
        for mark in (100, None):
            previous = self.publish(mark)["key"]
            self.assertEqual(self.poll(), [previous])
            for _ in range(2):
                def collect_and_poll():
                    self.assertEqual(self.publish(mark, observed=self.seq - 1)["key"], previous)
                    self.assertEqual(self.poll(), [])

                self.retry(collect_and_poll)
                self.assertEqual(self.poll(), [])
                current = self.publish(mark)["key"]
                self.assertNotEqual(current, previous)
                self.assertEqual(self.poll(), [current])
                self.assertEqual(self.poll(), [])
                previous = current
        self.retry()
        latest = self.publish(101)["key"]
        self.assertTrue(latest.endswith(":t:101"))
        self.assertEqual(self.poll(), [latest])
        self.assertEqual(self.poll(), [])

    def test_bare_key_is_not_an_upgrade_wildcard(self):
        first = self.publish(None)["key"]
        self.assertEqual(self.poll(), [first])
        second = self.publish(101)["key"]
        self.assertEqual(self.poll(), [second])
        self.assertEqual(self.poll(), [])

    def test_old_snapshot_polled_during_retry(self):
        first = self.publish(None)["key"]
        self.retry(lambda: self.assertEqual(self.poll(), [first]))
        second = self.publish(None)["key"]
        self.assertNotEqual(first, second)
        self.assertEqual(self.poll(), [second])
        self.assertEqual(self.poll(), [])

    def test_same_key_reappears_and_is_delivered_during_retry(self):
        first = self.publish(None)["key"]
        self.assertEqual(self.poll(), [first])

        def disappear_then_fail():
            WT.publish_snapshot(self.out, {"alerts": []})
            self.second = self.publish(None)["key"]
            self.assertEqual(self.poll(), [self.second])

        self.retry(disappear_then_fail)
        self.assertEqual(self.publish(None)["key"], self.second)
        self.assertEqual(self.poll(), [])

    def test_late_old_commit_cannot_erase_new_receipt(self):
        first = self.publish()["key"]
        self.retry()
        second = self.publish(101)["key"]
        self.assertEqual(self.poll(), [second])
        WT.commit_delivery(self.pid, self.sf, [first], [first])
        self.assertEqual(self.poll(), [])

    def test_changed_time_pushed_before_retry_reset(self):
        first = self.publish()["key"]
        old = time.time() - WT.WAIT_ALERT_GRACE_S - 60
        save_json(self.sf, {"wait_t": old, "escalated_pushed": {first: old}})

        def collect_and_push():
            self.second = self.publish(101)
            self.assertTrue(SV.Project(self.pid).push_owner([self.second]))

        with mock.patch.dict(WT.DP.RUNNING, started=old), mock.patch.object(SV.U, "admins", return_value=["demo"]), mock.patch.object(SV, "notify") as send:
            self.retry(collect_and_push)
            WT.record_escalated_pushed(self.pid, self.out, [first], time.time(), SV.PUSH_AGAIN_S)
            self.assertEqual(list(load_json(self.sf, {})["escalated_pushed"]), [self.second["key"]])
            self.assertEqual(SV.Project(self.pid).push_owner([self.publish(101)]), [])
            send.assert_called_once()
        self.assertEqual(self.poll(), [self.second["key"]])

    def test_response_commits_after_changed_time_reset(self):
        first = self.publish()["key"]
        self.assertEqual(self.poll(), [first])
        receipt = self.remote()
        second = self.publish(101)["key"]
        result = WT.wait(self.pid, on_deliver=lambda _: WT.reset_retried(self.out, receipt))
        self.assertIn(second, result["new"])
        self.assertEqual(self.publish(101)["key"], second)
        self.assertEqual(self.poll(), [])

    def test_identical_mark_response_crosses_reset(self):
        for mark in (100, None):
            with self.subTest(mark=mark):
                first = self.publish(mark)["key"]
                receipt = self.remote()
                key = self.publish(mark)["key"]
                self.assertNotEqual(first, key)
                result = WT.wait(self.pid, on_deliver=lambda _: WT.reset_retried(self.out, receipt))
                self.assertIn(key, result["new"])
                self.assertEqual(self.poll(), [])
                self.publish(mark)
                self.assertEqual(self.poll(), [])

    def test_old_response_does_not_claim_later_snapshot(self):
        first = self.publish(None)["key"]

        def deliver_old():
            result = WT.wait(self.pid, on_deliver=lambda _: self.publish(None))
            self.assertIn(first, result["new"])

        self.retry(deliver_old)
        second = self.publish(None)["key"]
        self.assertNotEqual(first, second)
        self.assertEqual(self.poll(), [second])
        self.assertEqual(self.poll(), [])

    def test_retry_rejects_only_previous_attempt(self):
        first = self.publish(aid="a")["key"]
        self.assertEqual(self.poll(), [first])
        self.retry()
        self.assertNotIn(first, load_json(self.sf, {})["reported"])
        WT.commit_delivery(self.pid, self.sf, [first])
        self.assertNotIn(first, load_json(self.sf, {})["reported"])
        self.assertEqual(self.poll(), [])
        self.assertEqual(self.publish(offline=True)["key"], first)
        self.assertEqual(self.poll(), [])
        second = self.publish(aid="b")["key"]
        self.assertEqual(self.poll(), [second])
        self.assertEqual(self.poll(), [])

    def test_attempt_pushed_before_retry_reset(self):
        first = self.publish(aid="a")["key"]
        old = time.time() - WT.WAIT_ALERT_GRACE_S - 60
        save_json(self.sf, {"wait_t": old, "escalated_pushed": {first: old}})

        def collect_and_push():
            self.second = self.publish(aid="b")
            self.assertTrue(SV.Project(self.pid).push_owner([self.second]))

        with mock.patch.dict(WT.DP.RUNNING, started=old), mock.patch.object(SV.U, "admins", return_value=["demo"]), mock.patch.object(SV, "notify") as send:
            self.retry(collect_and_push)
            WT.record_escalated_pushed(self.pid, self.out, [first], time.time(), SV.PUSH_AGAIN_S)
            self.assertEqual(list(load_json(self.sf, {})["escalated_pushed"]), [self.second["key"]])
            self.assertEqual(SV.Project(self.pid).push_owner([self.publish(aid="b")]), [])
            send.assert_called_once()
        self.assertEqual(self.poll(), [self.second["key"]])

    def test_retry_during_wait(self):
        first = self.publish()["key"]
        self.assertEqual(self.poll(), [first])
        nap = mock.Mock()
        nap.is_set.return_value = False

        def retry_and_fail(_):
            self.retry()
            self.assertNotIn(first, load_json(self.sf, {})["reported"])
            self.assertFalse(WT.wait_check(self.cfg, self.out, self.sf))
            self.second = self.publish(101, stale=True)["key"]

        nap.wait.side_effect = retry_and_fail
        result = self.poll(hold=5, stop_ev=nap)
        nap.wait.assert_called_once()
        self.assertNotEqual(first, self.second)
        self.assertEqual(result, [self.second])
        self.assertEqual(self.poll(), [])

    def legacy_snapshot(self):
        save_json(self.out / "snapshot.json", {
            "generated": time.time(), "lanes": [dict(self.q, queue=self.q["jobs"])],
            "jobs": [{"id": "task", "lane": "q", "status": "failed", "end_ts": 100}],
            "alerts": [C.alert("failed:task", "agent", "旧失败")],
        })

    def test_upgrade_and_log_rotation(self):
        self.legacy_snapshot()
        save_json(self.sf, {"reported": ["failed:task"]})
        first = self.publish(log=True, stale=True)["key"]
        self.assertNotEqual(first, "failed:task")
        self.assertEqual(self.poll(), [])
        self.assertEqual(self.publish()["key"], first)
        self.assertEqual(self.poll(), [])
        second = self.publish(102, stale=True)["key"]
        self.assertEqual(self.poll(), [second])

    def test_attempt_and_escalation(self):
        first = self.publish(aid="a")["key"]
        self.assertEqual(self.poll(), [first])
        self.assertEqual(self.publish(101, "a")["key"], first)
        self.assertEqual(self.poll(), [])
        old = time.time() - WT.WAIT_ALERT_GRACE_S - 60
        save_json(self.sf, {"wait_t": old, "reported": [first]})
        with mock.patch.dict(WT.DP.RUNNING, started=old):
            second = self.publish(101, "b", stale=True)
        self.assertTrue(second.get("wait_escalated"))
        self.assertEqual(self.poll(), [second["key"]])

    def test_cached_probe_cannot_consume_retry(self):
        first = self.publish()["key"]
        self.assertEqual(self.poll(), [first])
        self.retry()
        self.assertEqual(self.publish(offline=True)["key"], first)
        self.assertEqual(self.poll(), [])
        second = self.publish()["key"]
        self.assertNotEqual(first, second)
        self.assertEqual(self.poll(), [second])
        self.assertEqual(self.publish(offline=True)["key"], second)
        self.assertEqual(self.poll(), [])

    def test_escalated_push_across_upgrade_and_retry(self):
        self.legacy_snapshot()
        old = time.time() - WT.WAIT_ALERT_GRACE_S - 60
        save_json(self.sf, {"wait_t": old, "escalated_pushed": {"failed:task": old}})
        with mock.patch.dict(WT.DP.RUNNING, started=old), mock.patch.object(SV.U, "admins", return_value=["demo"]), mock.patch.object(SV, "notify") as send:
            project = SV.Project(self.pid)
            first = self.publish()
            self.assertEqual(project.push_owner([first]), [])
            self.retry()
            second = self.publish()
            self.assertTrue(project.push_owner([second]))
            self.assertEqual(SV.Project(self.pid).push_owner([self.publish()]), [])
            send.assert_called_once()

    def test_retry_without_timestamp(self):
        first = self.publish(None, log=True)["key"]
        self.assertTrue(first.endswith(":r0"))
        save_json(self.sf, {"reported": [first, "failed:task:old", "failed:task2", "disk:x"]})
        self.retry()
        self.assertEqual(load_json(self.sf, {})["reported"], ["failed:task2", "disk:x"])
        self.assertEqual(self.poll(), [])
        second = self.publish(None)["key"]
        self.assertNotEqual(first, second)
        self.assertEqual(self.poll(), [second])
        self.assertEqual(self.publish(None)["key"], second)
        self.assertEqual(self.poll(), [])

    def test_offline_republish_during_retry_then_real_collision(self):
        for mark in (None, 100):
            first = self.publish(mark)["key"]

            def cached_delivery():
                self.assertEqual(self.publish(offline=True)["key"], first)
                self.assertEqual(self.poll(), [first])

            self.retry(cached_delivery)
            self.assertEqual(self.poll(), [])
            fresh = self.publish(mark)["key"]
            self.assertNotEqual(first, fresh)
            self.assertEqual(self.poll(), [fresh])
            self.assertEqual(self.poll(), [])

    def test_agent_ack_wakes_sync_first(self):
        agent = mock.Mock()
        agent.execute_op.return_value = {"ok": True, "data": self.remote()}
        calls = []
        agent._wake_sync.set.side_effect = lambda: calls.append("sync")
        agent.http.request.side_effect = lambda *a, **kw: calls.append(kw["body"]["data"]["retry_seq"])
        LA.LabmonAgent._handle_and_ack(agent, {"cmd_id": "command", "op": "queue_retry"})
        self.assertEqual(calls, ["sync", 1])

    def test_online_agent_old_probe_after_ack_and_sync_wake(self):
        cfg = dict(self.cfg, hosts=[self.host], queues=[dict(self.q, read_via=None)])
        now = time.time()
        spec = C.probe_spec(cfg, self.host)

        def sample(seq):
            raw = {"jobs": [{"name": "task"}], "marks": {"task.failed": 100}, "retry_seq": seq,
                   "failures": {"task": {"seq": seq, "mtime": 100}}}
            return {"t": now, "gpus": [], "queues": {"q": raw}}

        def collect(probe):
            st = {"last_sync": now, "probe": probe}
            with mock.patch.object(AG, "_load_state", return_value=st), mock.patch.object(AG, "register_probe_spec"):
                result = AG.probe_for_project(cfg, self.host, now)
            snap = C.build(cfg, {"node": result}, self.out, {"ok": True}, {}, t=now)
            self.assertFalse(snap["lanes"][0]["stale"])
            WT.publish_snapshot(self.out, snap)
            return next(a["key"] for a in snap["alerts"] if a["key"].startswith("failed:"))

        old = collect(sample(0))
        self.assertEqual(self.poll(), [old])
        self.retry()
        self.assertEqual(collect(sample(0)), old)
        self.assertEqual(self.poll(), [])
        prev = {"probe": sample(0)}
        args = ([], [], {self.pid: spec}, False)
        self.assertEqual(AG.sync_wakes(prev, None, sample(0), *args), (False, set()))
        self.assertEqual(AG.sync_wakes(prev, None, sample(1), *args), (False, {self.pid}))
        current = collect(sample(1))
        self.assertNotEqual(old, current)
        self.assertEqual(self.poll(), [current])
        collect(sample(0))
        self.assertEqual(self.poll(), [])
        collect(sample(1))
        self.assertEqual(self.poll(), [])

    def test_old_push_during_retry_cannot_suppress_fresh_failure(self):
        old = time.time() - WT.WAIT_ALERT_GRACE_S - 60
        save_json(self.sf, {"wait_t": old})
        with mock.patch.dict(WT.DP.RUNNING, started=old), mock.patch.object(SV.U, "admins", return_value=["demo"]), mock.patch.object(SV, "notify") as send:
            project = SV.Project(self.pid)
            for mark in (100, None):
                first = self.publish(mark)
                self.retry(lambda: self.assertTrue(project.push_owner([first])))
                self.assertEqual(project.push_owner([first]), [])
                fresh = self.publish(mark)
                self.assertTrue(project.push_owner([fresh]))
                self.assertEqual(SV.Project(self.pid).push_owner([fresh]), [])
            self.assertEqual(send.call_count, 4)

    def test_push_receipt_crossing_reset_on_identical_failure(self):
        old = time.time() - WT.WAIT_ALERT_GRACE_S - 60
        save_json(self.sf, {"wait_t": old})
        with mock.patch.dict(WT.DP.RUNNING, started=old), mock.patch.object(SV.U, "admins", return_value=["demo"]), mock.patch.object(SV, "notify") as send:
            for mark in (100, None):
                first = self.publish(mark)
                receipt = self.remote()
                current = self.publish(mark)
                send.side_effect = lambda *a, **kw: WT.reset_retried(self.out, receipt) or threading.Thread()
                self.assertTrue(SV.Project(self.pid).push_owner([current]))
                WT.record_escalated_pushed(self.pid, self.out, [first["key"]], time.time(), SV.PUSH_AGAIN_S)
                self.assertEqual(list(load_json(self.sf, {})["escalated_pushed"]), [current["key"]])
                self.assertEqual(SV.Project(self.pid).push_owner([self.publish(mark)]), [])
            self.assertEqual(send.call_count, 2)

    def test_legacy_both_channels_never_bind_first_new_failure(self):
        old = time.time() - WT.WAIT_ALERT_GRACE_S - 60
        legacy = {"wait_t": old, "reported": ["failed:task"], "escalated_pushed": {"failed:task": old}}
        save_json(self.sf, legacy)
        WT.publish_snapshot(self.out, {"alerts": [C.alert("failed:task", "agent", "旧失败")]})
        receipt = self.remote()
        with mock.patch.dict(WT.DP.RUNNING, started=old), mock.patch.object(SV.U, "admins", return_value=["demo"]), mock.patch.object(SV, "notify") as send:
            new = self.publish(101)
            self.assertTrue(SV.Project(self.pid).push_owner([new]))
            self.assertEqual(self.poll(), [new["key"]])
            WT.reset_retried(self.out, receipt)
            self.assertEqual(self.poll(), [])
            st = load_json(self.sf, {})
            self.assertEqual(list(st["escalated_pushed"]), [new["key"]])
            self.assertFalse(st.get("failure_migrations"))
            send.assert_called_once()

    def test_migration_before_remote_change_is_retired(self):
        self.legacy_snapshot()
        save_json(self.sf, {"reported": ["failed:task"], "escalated_pushed": {"failed:task": time.time()}})
        key = self.publish()["key"]
        self.assertCountEqual(load_json(self.sf, {})["failure_migrations"][key], ["reported", "escalated_pushed"])
        self.assertEqual(self.poll(), [])
        self.retry()
        st = load_json(self.sf, {})
        for field in ("failure_migrations", "reported", "escalated_pushed"):
            self.assertFalse(st[field])
        fresh = self.publish()["key"]
        self.assertEqual(self.poll(), [fresh])

    def test_snapshot_lags_all_failed_before_worker_lock(self):
        WT.publish_snapshot(self.out, {"alerts": []})

        def in_flight():
            old = self.publish(observed=0)["key"]
            self.assertEqual(self.poll(), [old])

        self.retry(in_flight)
        self.assertEqual(self.poll(), [])
        fresh = self.publish()["key"]
        self.assertEqual(self.poll(), [fresh])
        self.assertEqual(self.poll(), [])

    def test_generated_equal_and_reversed_before_or_inside_commit(self):
        now = time.time()
        for delta in (0, -1):
            for cross in (False, True):
                for mark in (100, None):
                    first = self.publish(mark, now=now)["key"]
                    receipt = self.remote()
                    fresh = self.publish(mark, now=now + delta)["key"]
                    self.assertNotEqual(first, fresh)
                    if cross:
                        result = WT.wait(self.pid, on_deliver=lambda _: WT.reset_retried(self.out, receipt))
                        self.assertIn(fresh, result["new"])
                    else:
                        self.assertEqual(self.poll(), [fresh])
                        WT.reset_retried(self.out, receipt)
                    self.assertEqual(self.poll(), [])
                    self.publish(mark, now=now)
                    self.assertEqual(self.poll(), [])

    def test_two_retries_reverse_acks_and_delayed_receipts(self):
        self.publish(100)
        r1 = self.remote()
        one = self.publish(101)["key"]
        self.assertEqual(self.poll(), [one])
        r2 = self.remote()
        WT.reset_retried(self.out, r2)
        two = self.publish(101)["key"]
        self.assertEqual(self.poll(), [two])
        WT.record_escalated_pushed(self.pid, self.out, [two], time.time(), SV.PUSH_AGAIN_S)
        WT.reset_retried(self.out, r1)
        WT.commit_delivery(self.pid, self.sf, [one], [one])
        WT.record_escalated_pushed(self.pid, self.out, [one], time.time(), SV.PUSH_AGAIN_S)
        st = load_json(self.sf, {})
        self.assertEqual(list(st["retry_epochs"].values()), [2])
        self.assertEqual([k for k in st["reported"] if k.startswith("failed:")], [two])
        self.assertEqual(list(st["escalated_pushed"]), [two])
        self.assertEqual(self.publish(101)["key"], two)
        self.assertEqual(self.poll(), [])

    def test_same_named_jobs_in_two_queues(self):
        self.publish(other=True)
        first, second = [a["key"] for a in self.failures]
        self.assertNotEqual(first, second)
        self.assertCountEqual(self.poll(), [first, second])
        WT.record_escalated_pushed(self.pid, self.out, [first, second], time.time(), SV.PUSH_AGAIN_S)
        self.retry()
        self.assertEqual(list(load_json(self.sf, {})["escalated_pushed"]), [second])
        replacement = self.publish(other=True)["key"]
        self.assertEqual(self.failures[1]["key"], second)
        self.assertEqual(self.poll(), [replacement])
        self.assertEqual(self.poll(), [])

    def disk_queue(self):
        self.q.update(root=str(self.d), read_via=None)
        (self.d / "jobs.txt").write_text("task|echo\nother|echo\n", encoding="utf-8")
        state = self.d / "results" / "_queue"
        state.mkdir(parents=True)
        marker = state / "task.failed"
        marker.touch()
        return marker

    def disk_alert(self, raw):
        cfg = dict(self.cfg, hosts=[self.host], queues=[self.q])
        probes = {"node": ({"queues": {"q": raw}, "t": time.time(), "gpus": []}, None)}
        snap = C.build(cfg, probes, self.out, {"ok": True}, {})
        WT.publish_snapshot(self.out, snap)
        return next(a["key"] for a in snap["alerts"] if a["key"].startswith("failed:task:"))

    def test_retry_lock_and_probe_share_exact_generation(self):
        marker = self.disk_queue()
        cfg = dict(self.q, project=self.pid, all_failed=True)
        first = self.disk_alert(PR.queue_gpu_queue(self.q))
        self.assertEqual(self.poll(), [first])
        for seq in (1, 2):
            response = OPS.run_op("queue_retry", cfg)
            self.assertEqual(response["retried"], ["task"])
            self.assertEqual(response["retry_seq"], seq)
            self.assertFalse(marker.exists())
            marker.touch()
            raw = PR.queue_gpu_queue(self.q)
            self.assertEqual(raw["failures"]["task"]["seq"], seq)
            key = self.disk_alert(raw)
            self.assertEqual(self.poll(), [key])
            WT.reset_retried(self.out, dict(self.q, **response))
            self.assertEqual(self.poll(), [])
            self.assertEqual(self.disk_alert(PR.queue_gpu_queue(self.q)), key)
            self.assertEqual(self.poll(), [])

    def test_probe_drops_torn_generation(self):
        self.disk_queue()
        versions = [{"seq": n, "jobs": {"task": n}} for n in (1, 2)]
        with mock.patch.object(PR, "_retry_versions", side_effect=versions), self.assertRaises(OSError):
            PR.queue_gpu_queue(self.q)

    def test_raw_marker_survives_shared_log_skew(self):
        marker = self.disk_queue()
        PR.os.utime(marker, (110.35, 110.35))
        with mock.patch.object(PR, "_fs_skew", side_effect=[10.3, 10.7]):
            raw1 = PR.queue_gpu_queue(self.q)
            raw2 = PR.queue_gpu_queue(self.q)
        self.assertEqual([int(r["marks"]["task.failed"]) for r in (raw1, raw2)], [100, 99])
        first = self.disk_alert(raw1)
        self.assertTrue(first.endswith(":t:110"))
        self.assertEqual(self.poll(), [first])
        self.assertEqual(self.disk_alert(raw2), first)
        self.assertEqual(self.poll(), [])

    def test_no_reclaim_between_build_publish_and_prune(self):
        for aid in (None, "native"):
            key = self.publish(aid=aid)["key"]
            self.assertEqual(self.poll(), [key])
            snap = {"alerts": [], "lanes": [dict(self.q, queue=self.q["jobs"])],
                    "jobs": [{"id": "task", "lane": "q", "status": "done"}], "generated": time.time()}
            C._wait_gone(self.cfg, snap, self.out, time.time())
            self.assertIn(key, load_json(self.sf, {})["reported"])
            self.assertEqual(self.poll(), [])
            with mock.patch.object(WT, "save_json", side_effect=OSError), self.assertRaises(OSError):
                WT.publish_snapshot(self.out, snap)
            self.assertEqual(self.poll(), [])
            WT.publish_snapshot(self.out, snap)
            self.assertNotIn(key, load_json(self.sf, {})["reported"])
            self.assertEqual(self.poll(), [])

    def test_missing_lane_preserved_on_empty_and_deferred_poll(self):
        key = self.publish()["key"]
        self.assertEqual(self.poll(), [key])
        for alerts in ([], [C.alert("disk:other", "agent", "另一个告警")]):
            snap = {"alerts": alerts, "lanes": [{"id": "q", "missing": True}], "generated": time.time()}
            WT.publish_snapshot(self.out, snap)
            self.assertEqual(self.poll(), [])
            self.assertIn(key, load_json(self.sf, {})["reported"])
            self.assertEqual(self.publish()["key"], key)
            self.assertEqual(self.poll(), [])

    def test_agent_with_old_bundle_does_not_modify_queue(self):
        host = dict(self.host, transport="agent", standalone=True, data_root=str(self.d))
        with mock.patch.object(AG, "_bundle_sha", return_value="current"), mock.patch.object(AG, "_load_state", return_value={}), mock.patch.object(AG, "dispatch") as dispatch:
            with self.assertRaises(C.LK.LinkError) as err:
                C.LK.link_for(host).op("queue_retry", self.q)
        self.assertEqual(err.exception.code, 409)
        dispatch.assert_not_called()

    def test_retry_io_error_never_advances_observed_generation(self):
        marker = self.disk_queue()
        cfg = dict(self.q, project=self.pid, all_failed=True)
        replace = OPS._OS.atomic_replace

        def fail_release(src, dst):
            if Path(src) == marker:
                raise PermissionError
            replace(src, dst)

        with mock.patch.object(OPS._OS, "atomic_replace", side_effect=fail_release):
            self.assertEqual(OPS.run_op("queue_retry", cfg)["code"], 503)
        self.assertTrue(marker.exists())
        self.assertEqual(PR.queue_gpu_queue(self.q)["failures"]["task"]["seq"], 0)
        state = marker.parent / ".labmon-retries.json"
        self.assertIn("task", load_json(state, {})["pending"])
        state.write_text("{", encoding="utf-8")
        self.assertEqual(OPS.run_op("queue_retry", cfg)["code"], 503)
        self.assertTrue(marker.exists())
        with self.assertRaises(ValueError):
            PR.queue_gpu_queue(self.q)

    def test_same_queue_retry_does_not_advance_other_jobs(self):
        marker = self.disk_queue()
        (marker.parent / "other.failed").touch()
        cfg = dict(self.q, project=self.pid, names=["task"])
        for seq in (1, 2):
            self.assertEqual(OPS.run_op("queue_retry", cfg)["retry_seq"], seq)
            marker.touch()
            raw = PR.queue_gpu_queue(self.q)
            self.assertEqual(raw["failures"]["task"]["seq"], seq)
            self.assertEqual(raw["failures"]["other"]["seq"], 0)
        self.assertEqual(OPS.run_op("queue_retry", dict(cfg, names=["other"]))["retry_seq"], 3)
        self.assertEqual(PR.queue_gpu_queue(self.q)["failures"]["task"]["seq"], 2)

    def test_notify_failure_is_not_a_receipt(self):
        old = time.time() - WT.WAIT_ALERT_GRACE_S - 60
        save_json(self.sf, {"wait_t": old})
        project = SV.Project(self.pid)
        with mock.patch.dict(WT.DP.RUNNING, started=old), mock.patch.object(SV.U, "admins", return_value=["demo"]), mock.patch.object(SV, "notify") as send:
            alert = self.publish()
            send.side_effect = [OSError, None, threading.Thread()]
            with self.assertRaises(OSError):
                project.push_owner([alert])
            self.assertEqual(project.push_owner([alert]), [])
            self.assertFalse(load_json(self.sf, {}).get("escalated_pushed"))
            self.assertTrue(project.push_owner([alert]))
            self.assertEqual(project.push_owner([alert]), [])
            self.assertEqual(send.call_count, 3)

    def test_bare_receipt_requires_matching_prior_failure(self):
        for source in ("无证据", "另一清单", "不同标记"):
            with self.subTest(source=source):
                self.legacy_snapshot()
                prior = load_json(self.out / "snapshot.json", {})
                if source == "无证据":
                    prior = {}
                elif source == "另一清单":
                    prior["lanes"][0]["queue"] = "other.txt"
                else:
                    prior["jobs"][0]["end_ts"] = 99
                save_json(self.out / "snapshot.json", prior)
                save_json(self.sf, {"reported": ["failed:task"], "escalated_pushed": {"failed:task": time.time()}})
                key = self.publish()["key"]
                # 另一清单暂时没有展开，不能凭相同车道编号清掉它的旧回执。
                self.assertEqual(list(load_json(self.sf, {})["escalated_pushed"]), ["failed:task"] if source == "另一清单" else [])
                self.assertEqual(self.poll(), [key])

    def test_missing_original_lane_does_not_transfer_bare_receipt(self):
        self.legacy_snapshot()
        old = time.time() - WT.WAIT_ALERT_GRACE_S - 60
        save_json(self.sf, {"reported": ["failed:task"], "escalated_pushed": {"failed:task": old}, "wait_t": old})
        other = dict(self.q, id="b", jobs="b.txt", read_via=None)
        cfg = dict(self.cfg, hosts=[self.host], queues=[dict(self.q, read_via=None), other])
        raw = {"jobs": [{"name": "task"}], "marks": {"task.failed": 100}}
        probes = {"node": ({"queues": {"b": raw}, "t": time.time(), "gpus": []}, None)}
        with mock.patch.dict(WT.DP.RUNNING, started=old), mock.patch.object(SV.U, "admins", return_value=["demo"]), mock.patch.object(SV, "notify"):
            snap = C.build(cfg, probes, self.out, {"ok": True}, {})
            self.assertTrue(snap["lanes"][0]["missing"])
            WT.publish_snapshot(self.out, snap)
            fail = next(a for a in snap["alerts"] if a["key"].startswith("failed:"))
            self.assertTrue(SV.Project(self.pid).push_owner([fail]))
            self.assertEqual(self.poll(), [fail["key"]])

    def test_pool_retry_revokes_bare_keys_without_claiming_native_attempt(self):
        old = time.time() - WT.WAIT_ALERT_GRACE_S - 60
        bare = {"reported": ["failed:task"], "escalated_pushed": {"failed:task": old}, "wait_t": old}
        handler = mock.Mock()
        project = SV.Project(self.pid)
        handler.board.projects = {self.pid: project}
        body = dict(project=self.pid, host="pool", jobs="jobs.txt", all_failed=True)
        result = dict(backend="colab_pool", retried=["task"])
        raw = {"online": True, "jobs": [{"id": "task", "status": "failed", "attempt_id": "B"}]}
        lane, rows = C.parse_ephemeral_queue(raw, time.time())
        lane.update(self.q, ephemeral=True)
        key = C.F.alert_key(rows[0], lane, raw)
        self.assertTrue(key.endswith(":a:B"))
        with mock.patch.object(SV.QCTL, "retry_jobs", return_value=result), mock.patch.object(SV, "log"):
            save_json(self.sf, bare)
            SV.Handler._api_queue_retry(handler, "", body, mock.Mock())
            st = load_json(self.sf, {})
            self.assertFalse(st["reported"] or st["escalated_pushed"])
            self.assertTrue(project.wake.is_set())
        # 即使重跑回执尚未返回，裸键也不能阻止原生尝试的投递。
        save_json(self.sf, bare)
        snap = {"lanes": [lane], "no_work_since": old, "jobs": rows, "alerts": [C.alert(key, "agent", "原生尝试失败")], "generated": time.time()}
        with mock.patch.dict(WT.DP.RUNNING, started=old), mock.patch.object(SV.U, "admins", return_value=["demo"]), mock.patch.object(SV, "notify"):
            C._wait_gone(self.cfg, snap, self.out, time.time())
            WT.publish_snapshot(self.out, snap)
            self.assertTrue(project.push_owner(snap["alerts"]))
            self.assertEqual(self.poll(), [key])
            WT.reset_retried(self.out, result)
            self.assertEqual(self.poll(), [])

    def test_failed_batch_releases_only_versioned_rows(self):
        marker = self.disk_queue()
        other = marker.with_name("other.failed")
        other.touch()
        cfg = dict(self.q, project=self.pid, all_failed=True)
        real = OPS._OS.atomic_replace
        rows = [("task", {}), ("other", {})]
        for path in (marker, other):
            PR.os.utime(path, (110, 110))
        self.disk_alert(PR.queue_gpu_queue(self.q))
        self.assertEqual(len(self.poll()), 2)

        def fail_second(src, dst):
            if Path(src) == marker:
                raise PermissionError
            real(src, dst)

        sig = OPS._P.file_sig(self.d / "jobs.txt")
        with mock.patch.object(OPS._OS, "atomic_replace", side_effect=fail_second):
            self.assertEqual(OPS.run_op("queue_retry", cfg)["code"], 503)
        self.assertNotEqual(sig, OPS._P.file_sig(self.d / "jobs.txt"))
        self.assertEqual(WQ.rows_left(marker.parent, rows)[1], [("other", {})])
        other.touch()
        PR.os.utime(other, (110, 110))
        raw = PR.queue_gpu_queue(self.q)
        self.assertEqual([raw["failures"][j]["seq"] for j, _ in rows], [0, 1])
        self.disk_alert(raw)
        new = self.poll()
        self.assertEqual(len(new), 1)
        self.assertTrue(new[0].startswith("failed:other:"))
        self.assertEqual(OPS.run_op("queue_retry", cfg)["retry_seq"], 2)

    def test_retry_replace_interruption_and_same_second_refailure(self):
        marker = self.disk_queue()
        cfg = dict(self.q, project=self.pid, all_failed=True)
        replace = OPS._OS.atomic_replace
        with mock.patch.object(OPS._OS, "atomic_replace", side_effect=PermissionError):
            self.assertEqual(OPS.run_op("queue_retry", cfg)["code"], 503)
        self.assertTrue(marker.exists())
        self.assertEqual(WQ.rows_left(marker.parent, [("task", {})])[1], [])
        PR.os.utime(marker, (110, 110))
        self.disk_alert(PR.queue_gpu_queue(self.q))
        self.assertEqual(len(self.poll()), 1)

        def stop_after_remove(src, dst):
            if not marker.exists():
                raise PermissionError
            replace(src, dst)

        sig = OPS._P.file_sig(self.d / "jobs.txt")
        with mock.patch.object(OPS._OS, "atomic_replace", side_effect=stop_after_remove):
            self.assertEqual(OPS.run_op("queue_retry", cfg)["code"], 503)
        self.assertFalse(marker.exists())
        self.assertEqual(OPS.run_op("queue_retry", cfg)["retried"], [])
        self.assertNotEqual(sig, OPS._P.file_sig(self.d / "jobs.txt"))
        marker.touch()
        PR.os.utime(marker, (110, 110))
        current = self.disk_alert(PR.queue_gpu_queue(self.q))
        self.assertEqual(self.poll(), [current])
        with mock.patch.object(OPS, "_remove_marks", side_effect=SystemExit), self.assertRaises(SystemExit):
            OPS.run_op("queue_retry", cfg)
        self.assertEqual(self.disk_alert(PR.queue_gpu_queue(self.q)), current)
        self.assertEqual(self.poll(), [])
        self.assertEqual(OPS.run_op("queue_retry", cfg)["retry_seq"], 3)

    def test_interrupted_after_release_before_final_replace(self):
        marker = self.disk_queue()
        cfg = dict(self.q, project=self.pid, names=["task"])
        PR.os.utime(marker, (110, 110))
        key = self.disk_alert(PR.queue_gpu_queue(self.q))
        self.assertEqual(self.poll(), [key])
        replace = OPS._OS.atomic_replace

        def interrupted(src, dst):
            replace(src, dst)
            if Path(src) == marker:
                raise SystemExit

        with mock.patch.object(OPS._OS, "atomic_replace", side_effect=interrupted), self.assertRaises(SystemExit):
            OPS.run_op("queue_retry", cfg)
        self.assertFalse(marker.exists())
        marker.touch()
        PR.os.utime(marker, (110, 110))
        raw = PR.queue_gpu_queue(self.q)
        self.assertEqual(raw["failures"]["task"]["seq"], 1)
        fresh = self.disk_alert(raw)
        self.assertNotEqual(key, fresh)
        self.assertEqual(self.poll(), [fresh])
        self.assertEqual(self.poll(), [])
        self.assertEqual(OPS.run_op("queue_retry", cfg)["retry_seq"], 2)

    def test_pool_retry_preserves_real_receipt_in_other_channel(self):
        key = self.publish(aid="B")["key"]
        save_json(self.sf, {"reported": [key], "escalated_pushed": {key: 1}, "failure_migrations": {key: ["escalated_pushed"]}})
        WT.reset_retried(self.out, dict(backend="colab_pool", retried=["task"]))
        st = load_json(self.sf, {})
        self.assertEqual(st["reported"], [key])
        self.assertFalse(st["failure_migrations"] or st["escalated_pushed"])

    def test_directory_switch_rebuild_and_old_probe_replay(self):
        marker = self.disk_queue()
        cfg = dict(self.q, project=self.pid, all_failed=True)
        for seq in (1, 2):
            res = OPS.run_op("queue_retry", cfg)
            self.assertEqual(res["retry_seq"], seq)
            marker.touch()
            raw = PR.queue_gpu_queue(self.q)
            self.assertEqual(res["state_id"], raw["state_id"])
            key = self.disk_alert(raw)
            self.assertEqual(self.poll(), [key])
        (self.d / "jobs.env").write_text('BASE="output"\nexport QUEUE_STATE="${BASE}/q"\nQUEUE_LOGS=$BASE/logs\n', encoding="utf-8")
        state = self.d / "output" / "q"
        for n in range(2):
            state.mkdir(parents=True)
            new = state / "task.failed"
            new.touch()
            PR.os.utime(new, (201, 201))
            sample = PR.queue_gpu_queue(self.q)
            self.assertEqual(sample["retry_seq"], 0)
            self.assertEqual(sample["state_dir"], str(state))
            self.assertEqual(WQ.load_queue(dict(cfg, _slug="q"))["state"], str(state))
            self.assertEqual(OPS._queue_dirs(str(self.d), "jobs.txt"), (str(state), sample["logs_dir"]))
            first = self.disk_alert(sample)
            self.assertEqual(self.poll(), [first])
            result = OPS.run_op("queue_retry", cfg)
            self.assertEqual(result["retry_seq"], 1)
            WT.reset_retried(self.out, dict(self.q, **result))
            new.touch()
            PR.os.utime(new, (201, 201))
            second = self.disk_alert(PR.queue_gpu_queue(self.q))
            self.assertEqual(self.poll(), [second])
            self.disk_alert(raw)
            self.assertEqual(self.poll(), [])
            WT.reset_retried(self.out, dict(self.q, **res))
            self.assertEqual(self.disk_alert(PR.queue_gpu_queue(self.q)), second)
            self.assertEqual(self.poll(), [])
            state.rename(state.with_name(f"prior{n}"))

    def test_wait_state_read_error_never_replaces_history(self):
        self.seq = 2
        key = self.publish()["key"]
        self.poll()
        WT.record_escalated_pushed(self.pid, self.out, [key], time.time(), SV.PUSH_AGAIN_S)
        st = load_json(self.sf, {})
        save_json(self.sf, dict(st, holder={"s": "existing"}))
        original = self.sf.read_bytes()
        stale = dict(self.q, retried=["task"], retry_seq=1)
        snap = load_json(self.out / "snapshot.json", {})
        snap["alerts"][0]["key"] = key.replace(":r2:", ":r1:")
        read = Path.read_text

        def unavailable(path, **kw):
            if path == self.sf:
                raise OSError
            return read(path, **kw)

        for write in (lambda: WT.publish_snapshot(self.out, snap), lambda: WT.reset_retried(self.out, stale),
                      lambda: WT.commit_delivery(self.pid, self.sf, [key]), lambda: self.poll(session="x"),
                      lambda: WT.record_escalated_pushed(self.pid, self.out, [key], time.time(), SV.PUSH_AGAIN_S),
                      lambda: WT.sync_collect_state(self.pid, self.out, no_work_alert=None, no_work_since=None, no_work_wake_s=1, t=time.time())):
            with mock.patch.object(Path, "read_text", unavailable), self.assertRaises(OSError):
                write()
            self.assertEqual(self.sf.read_bytes(), original)
        self.assertEqual(self.poll(), [])
        for broken in ("{", "[]"):
            self.sf.write_text(broken, encoding="utf-8")
            with self.assertRaises(ValueError):
                WT.publish_snapshot(self.out, snap)
            self.assertEqual(self.sf.read_text(encoding="utf-8"), broken)

    def test_probe_now_then_older_online_sync_same_generation(self):
        cfg = dict(self.cfg, hosts=[self.host], queues=[dict(self.q, read_via=None), dict(self.q, id="b", jobs="b.txt", read_via=None)])
        now = time.time()
        pending = {"jobs": [{"name": "task"}], "retry_seq": 1, "marks": {}}
        failed = dict(pending, marks={"task.failed": 110}, failures={"task": {"seq": 1, "mtime": 110}})
        probe = {"queues": {"q": failed, "b": pending}, "t": now, "gpus": []}
        state = {"last_sync": now, "probe": dict(probe, queues={"q": pending})}
        with mock.patch.object(AG, "_load_state", return_value=state), mock.patch.object(AG, "register_probe_spec"), \
                mock.patch.object(AG, "dispatch", return_value={"ok": True, "data": probe}) as dispatch:
            for i, sample in enumerate([pending, dict(pending, jobs=[]), failed, failed]):
                result = AG.probe_for_project(cfg, self.host, now)
                snap = C.build(cfg, {"node": result}, self.out, {"ok": True}, {}, t=now)
                WT.publish_snapshot(self.out, snap)
                self.assertEqual(len(self.poll()), int(i == 0))
                state["probe"] = dict(probe, queues={"q": sample, "b": pending})
            dispatch.assert_called_once()

    def test_jobs_read_error_or_entire_lane_missing_keeps_receipts(self):
        self.disk_queue()
        for seq in (0, 1):
            raw = PR.queue_gpu_queue(self.q)
            raw["retry_seq"] = raw["failures"]["task"]["seq"] = seq
            key = self.disk_alert(raw)
            self.assertEqual(self.poll(), [key])
            WT.record_escalated_pushed(self.pid, self.out, [key], time.time(), SV.PUSH_AGAIN_S)
            unreadable = dict(raw, jobs=[], jobs_err=True)
            cfg = dict(self.cfg, hosts=[self.host], queues=[self.q])
            snap = C.build(cfg, {"node": ({"queues": {"q": unreadable}, "t": time.time(), "gpus": []}, None)}, self.out, {"ok": True}, {})
            self.assertTrue(snap["lanes"][0]["jobs_err"])
            for observation in (snap, dict(snap, lanes=[])):
                WT.publish_snapshot(self.out, observation)
                self.assertEqual(self.poll(), [])
                self.assertIn(key, load_json(self.sf, {})["escalated_pushed"])
                self.disk_alert(raw)
                self.assertEqual(self.poll(), [])

    def test_concurrent_wait_claim_and_broken_response(self):
        for broken in (False, True):
            key = self.publish(110 + int(broken))["key"]
            gate = threading.Barrier(2)
            in_flight, release = threading.Event(), threading.Event()
            sig, wait_commit = WT._sig, WT._wait_committing
            waiting = threading.Event()

            def observe(pid, *args, **kwargs):
                if WT._COMMITTING.get(pid):
                    waiting.set()
                return wait_commit(pid, *args, **kwargs)

            def together(*args):
                gate.wait(3)
                return sig(*args)

            def send(result):
                if key in result["new"] and not in_flight.is_set():
                    in_flight.set()
                    release.wait(3)
                    if broken:
                        raise BrokenPipeError

            with mock.patch.object(WT, "_sig", side_effect=together), mock.patch.object(WT, "_wait_committing", observe), ThreadPoolExecutor(2) as pool:
                futures = [pool.submit(WT.wait, self.pid, session="same", wid=f"{broken}-{i}", on_deliver=send) for i in range(2)]
                try:
                    self.assertTrue(in_flight.wait(3))
                    self.assertTrue(waiting.wait(3))
                    self.assertEqual(WT._COMMITTING.get(self.pid), 1)
                finally:
                    release.set()
                delivered, errors = [], []
                for future in futures:
                    try:
                        delivered.append(key in future.result(timeout=5)["new"])
                    except BrokenPipeError:
                        errors.append(True)
                self.assertEqual(sum(delivered), 1)
                self.assertEqual(len(errors), int(broken))
                self.assertNotIn(self.pid, WT._COMMITTING)
            self.assertEqual(self.poll(), [])

    def test_old_skew_threshold_and_probe_upgrade(self):
        marker = self.disk_queue()
        PR.os.utime(marker, (110.35, 110.35))
        with mock.patch.object(PR, "_fs_skew", side_effect=[10.3, 10.7, 0]):
            probes = [PR.queue_gpu_queue(self.q) for _ in range(3)]
        old = [{k: v for k, v in raw.items() if k not in ("failures", "state_id", "retry_seq")} for raw in probes]
        for i, sample in enumerate([*old, probes[0], old[1], probes[2], old[2]]):
            key = self.disk_alert(sample)
            self.assertTrue(key.endswith(":t:110"))
            self.assertEqual(self.poll(), [key] if i == 0 else [])

    def test_pre_upgrade_skew_receipt_needs_matching_marker(self):
        marker = self.disk_queue()
        PR.os.utime(marker, (110.35, 110.35))
        raw = PR.queue_gpu_queue(self.q)
        for ts in (100.05, 99.05):
            old = C.F.alert_key({"id": "task"}, self.q, {})
            lane = dict(self.q, queue="jobs.txt", fs_skew=10.3, state_dir=raw["state_dir"])
            save_json(self.out / "snapshot.json", {"lanes": [lane], "alerts": [C.alert(old, "agent", "旧失败")],
                      "jobs": [{"id": "task", "status": "failed", "lane": "q", "end_ts": ts}]})
            save_json(self.sf, {"reported": [old], "escalated_pushed": {old: time.time()}})
            key = self.disk_alert(raw)
            self.assertEqual(self.poll(), [] if ts == 100.05 else [key])
            self.assertEqual(key in load_json(self.sf, {})["escalated_pushed"], ts == 100.05)

    def test_migration_stress_and_per_channel_expiry(self):
        lane = dict(self.q, queue="jobs.txt")
        names = [f"job{i}" for i in range(1000)]
        bare = ["failed:" + name for name in names]
        st = {"reported": bare[:], "escalated_pushed": dict.fromkeys(bare, 1)}
        rows = [{"id": name, "lane": "q", "status": "failed", "end_ts": 100} for name in names]
        prior = {"alerts": [{"key": k} for k in bare], "lanes": [lane], "jobs": rows}
        current = dict(prior, alerts=[{"key": C.F.alert_key(row, lane, {})} for row in rows])
        C.F.reconcile(st, current, previous=prior)
        self.assertEqual(len(st["failure_migrations"]), len(bare))
        C.F.reconcile(st, {"alerts": [], "lanes": [lane], "jobs": []})
        for field in ("failure_migrations", "reported", "escalated_pushed"):
            self.assertFalse(st[field])

    def test_incomplete_probe_or_version_write_wakes_without_guessing(self):
        key = self.publish()["key"]
        self.assertEqual(self.poll(), [key])
        project = SV.Project(self.pid)
        handler = mock.Mock()
        handler.board.projects = {self.pid: project}
        for code in (502, 503):
            project.wake.clear()
            err = SV.QCTL.QueueError(code, "未确认", maybe=code == 502)
            with mock.patch.object(SV.QCTL, "retry_jobs", side_effect=err), self.assertRaises(SV.QCTL.QueueError):
                SV.Handler._api_queue_retry(handler, "", dict(project=self.pid, host="node", jobs="jobs.txt", all_failed=True), mock.Mock())
            self.assertTrue(project.wake.is_set())
            self.assertIn(key, load_json(self.sf, {})["reported"])
        self.disk_queue()
        with mock.patch.object(PR.os, "scandir", side_effect=PermissionError), self.assertRaises(PermissionError):
            PR.queue_gpu_queue(self.q)

    def test_reused_inode_without_birthtime_after_retry(self):
        from types import SimpleNamespace

        marker = self.disk_queue()
        state = marker.parent
        real_stat = PR.os.stat
        marker_ino = 100

        def stat(path, *args, **kwargs):
            result = real_stat(path, *args, **kwargs)
            if str(path) == str(state):
                fields = list(result)
                fields[1] = 17
                return PR.os.stat_result(fields)
            if str(path) == str(marker):
                # 用仅含 POSIX 字段的命名空间剥离 st_birthtime（macOS 的 stat_result 描述符仍返回 None）
                return SimpleNamespace(
                    st_mode=result.st_mode, st_ino=marker_ino, st_dev=result.st_dev, st_nlink=result.st_nlink,
                    st_uid=result.st_uid, st_gid=result.st_gid, st_size=result.st_size,
                    st_atime=result.st_atime, st_mtime=result.st_mtime, st_ctime=result.st_ctime,
                    st_atime_ns=result.st_atime_ns, st_mtime_ns=result.st_mtime_ns, st_ctime_ns=result.st_ctime_ns,
                )
            return result

        cfg = dict(self.q, project=self.pid, names=["task"])
        with mock.patch.object(PR.os, "stat", side_effect=stat):
            for marker_ino, mark in enumerate((100, 999, 999), start=101):
                state.mkdir(exist_ok=True)
                marker.touch()
                PR.os.utime(marker, (mark, mark))
                sample = PR.queue_gpu_queue(self.q)
                self.assertTrue(sample["marker_identity"])
                key = self.disk_alert(sample)
                self.assertEqual(self.poll(), [key])
                marker.with_name("other.failed").touch()
                OPS.run_op("queue_retry", dict(cfg, names=["other"]))
                self.assertEqual(self.disk_alert(PR.queue_gpu_queue(self.q)), key)
                self.assertEqual(self.poll(), [])
                WT.reset_retried(self.out, dict(self.q, **OPS.run_op("queue_retry", cfg)))
                self.assertNotIn(key, load_json(self.sf, {})["reported"])
                self.disk_alert(sample)
                self.assertEqual(self.poll(), [])
                state.rename(state.with_name("old" + str(len(list(state.parent.iterdir())))))

    def old_sample(self, directory="A", job="task", mark=100):
        return {"jobs": [{"name": job}], "marks": {job + ".failed": mark}, "state_dir": directory}

    def observe(self, raw, *, cached=False):
        cfg = dict(self.cfg, hosts=[self.host], queues=[dict(self.q, read_via=None)])
        hp = dict(t=time.time(), queues={"q": raw}, gpus=[], sync_cached=cached)
        snap = C.build(cfg, {"node": (hp, None)}, self.out, {"ok": True}, {})
        WT.publish_snapshot(self.out, snap)
        return [a["key"] for a in snap["alerts"] if a["key"].startswith("failed:")]

    def both(self, keys):
        self.assertEqual(self.poll(), keys)
        WT.record_escalated_pushed(self.pid, self.out, keys, time.time(), SV.PUSH_AGAIN_S)

    def test_legacy_directory_precision_and_sync_matrix(self):
        for cached in (False, True):
            for directory, before, after in (("B", 100, 100), ("A", 100.02, 100.98), ("A", 100, 100.9)):
                with self.subTest(cached=cached, directory=directory, before=before):
                    save_json(self.sf, {})
                    self.both(self.observe(self.old_sample(mark=before), cached=cached))
                    second = self.old_sample(directory, mark=after)
                    self.both(self.observe(second, cached=cached))
                    final = self.observe(dict(second, state_id="a" * 24), cached=cached)
                    self.assertEqual(self.poll(), [])
                    self.assertIn(final[0], load_json(self.sf, {})["escalated_pushed"])
            for retry in (True, False):
                save_json(self.sf, {})
                first = self.old_sample()
                if not retry:
                    first["state_id"] = "b" * 24
                self.observe(first, cached=cached)
                if retry:
                    WT.reset_retried(self.out, dict(self.q, retried=["task"], retry_seq=1, state_id="a" * 24,
                                                   state_dir="A", previous_mtimes={"task": 100}))
                    self.assertEqual(self.poll(), [])
                else:
                    self.assertEqual(len(self.poll()), 1)
                self.both(self.observe(self.old_sample("B"), cached=True))

    def test_unhashed_time_key_still_checks_source(self):
        key = f"failed:task:q:{C.F.queue_scope(self.q)}:r0:t:100"
        for directory, mark in (("B", 100), ("A", 100.9)):
            old = dict(lanes=[dict(self.q, state_dir="A")], alerts=[C.alert(key, "agent", "失败")],
                       jobs=[dict(id="task", status="failed", lane="q", failure_mtime=100)], generated=time.time())
            save_json(self.out / "snapshot.json", old)
            save_json(self.sf, {"reported": [key], "escalated_pushed": {key: 1}})
            current = dict(old, lanes=[dict(old["lanes"][0], state_dir=directory)],
                           jobs=[dict(old["jobs"][0], failure_mtime=mark)])
            WT.publish_snapshot(self.out, current)
            self.assertFalse(load_json(self.sf, {})["escalated_pushed"])
            self.assertEqual(self.poll(), [key])
            self.assertEqual(self.poll(), [])

    def test_cached_directory_switch_ignores_other_clock(self):
        self.both(self.observe(self.old_sample("A", mark=200)))
        self.both(self.observe(self.old_sample("B", mark=100), cached=True))
        self.observe(self.old_sample("A", mark=200), cached=True)
        self.assertEqual(self.poll(), [])

    def test_cached_rebuilt_directory_has_independent_clock(self):
        for a, b in ((0, 0), (2, 1)):
            save_json(self.sf, {})
            def sample(state, seq, ts):
                return dict(self.old_sample(mark=ts), retry_seq=seq, state_id=state,
                            failures={"task": {"seq": seq, "mtime": ts}})
            self.both(self.observe(sample("a" * 24, a, 200)))
            current = sample("b" * 24, b, 100)
            keys = self.observe(current, cached=True)
            self.both(keys)
            self.observe(current)
            self.assertEqual(self.poll(), [])
            self.assertIn(keys[0], load_json(self.sf, {})["escalated_pushed"])

    def test_fresh_observation_can_correct_uncertain_cache_order(self):
        # 旧格式没有身份，只有即时探针能区分回拨后重建的目录和旧缓存。
        self.both(self.observe(self.old_sample(mark=200)))
        rebuilt = dict(self.old_sample(mark=100), state_id="b" * 24)
        self.observe(rebuilt, cached=True)
        self.assertEqual(self.poll(), [])
        self.both(self.observe(rebuilt))
        self.observe(rebuilt, cached=True)
        self.assertEqual(self.poll(), [])

    def test_agent_sync_legacy_clock_and_upgrade(self):
        cfg = dict(self.cfg, hosts=[self.host], queues=[dict(self.q, read_via=None)])
        for immediate in (True, False):
            save_json(self.sf, {})
            for i, skew in enumerate((10.34, 10.36, 0, 0)):
                raw = dict(self.old_sample(mark=110.01 - skew), fs_skew=round(skew, 1))
                if i == 3:
                    raw.update(state_id="b" * 24, failures={"task": {"seq": 0, "mtime": 110.01}})
                now = time.time()
                probe = dict(t=now, queues={"q": raw}, gpus=[])
                state = dict(last_sync=now, probe=None if immediate else probe)
                with mock.patch.object(AG, "_load_state", return_value=state), mock.patch.object(AG, "register_probe_spec"), \
                        mock.patch.object(AG, "dispatch", return_value=dict(ok=True, data=probe)) as dispatch:
                    result = AG.probe_for_project(cfg, self.host, now)
                self.assertEqual(dispatch.call_count, int(immediate))
                snap = C.build(cfg, {"node": result}, self.out, {"ok": True}, {})
                WT.publish_snapshot(self.out, snap)
                self.assertEqual(len(self.poll()), int(i == 0))

    def test_late_delivery_matches_only_same_marker(self):
        for bare in (True, False):
            for mark in (100, 100.9):
                save_json(self.sf, {})
                if bare:
                    self.legacy_snapshot()
                    prev = load_json(self.out / "snapshot.json", {})
                    prev["lanes"][0]["state_dir"] = "A"
                    prev["jobs"][0]["failure_mtime"] = 100
                    save_json(self.out / "snapshot.json", prev)
                else:
                    self.observe(self.old_sample(), cached=True)
                    prev = load_json(self.out / "snapshot.json", {})
                old = WT._new_alerts(self.sf, {a["key"]: a for a in prev["alerts"]}, commit=False, snap=prev)
                self.assertEqual(len(old), 1)
                new = self.observe(dict(self.old_sample(mark=mark), state_id="a" * 24), cached=True)
                WT.commit_delivery(self.pid, self.sf, old)
                WT.record_escalated_pushed(self.pid, self.out, old, time.time(), SV.PUSH_AGAIN_S)
                self.assertEqual(self.poll(), [] if mark == 100 else new)
                self.assertEqual(list(load_json(self.sf, {})["escalated_pushed"]), new if mark == 100 else [])

    def test_cache_multihop_and_retirement(self):
        for native in (True, False):
            save_json(self.sf, {})
            def sample(t):
                row = dict(name="task", attempt_id=str(t)) if native else dict(name="task")
                return dict(self.old_sample(mark=t), jobs=[row], retry_seq=1, failures={"task": {"seq": 1, "mtime": t}})
            for t in (100, 200, 300):
                self.both(self.observe(sample(t), cached=not native))
            self.observe(sample(100), cached=True)
            self.assertEqual(self.poll(), [])
            self.observe(dict(sample(300), jobs=[], marks={}, failures={}))
            for t in (100, 200, 300):
                self.observe(sample(t), cached=True)
                self.assertEqual(self.poll(), [])
            self.assertFalse(load_json(self.sf, {}).get("reported"))

    def test_other_manifest_same_name_and_reused_lane(self):
        for backend in ("colab_pool", "worker"):
            save_json(self.sf, {})
            self.legacy_snapshot()
            self.both(["failed:task"])
            other = dict(self.q, jobs="second.txt")
            WT.reset_retried(self.out, dict(other, backend=backend, retried=["task"], retry_seq=1))
            WT.publish_snapshot(self.out, dict(lanes=[other], jobs=[], alerts=[]))
            for field in ("reported", "escalated_pushed"):
                self.assertIn("failed:task", load_json(self.sf, {})[field])
            key = self.publish()["key"]
            self.assertEqual(self.poll(), [])
            self.assertIn(key, load_json(self.sf, {})["escalated_pushed"])

    def test_same_epoch_initial_evidence_after_incomplete_sample(self):
        base = "a" * 24
        initial = {"task": base + "-" + "b" * 32}
        state = base + "-" + "c" * 32
        for claimed in (True, False):
            save_json(self.sf, {})
            old = self.observe(dict(self.old_sample(), state_id=base, initial_ids=initial))
            if claimed:
                self.both(old)
            previous = load_json(self.out / "snapshot.json", {})
            lane = dict(self.q, state_id=state, retry_seq=1, jobs_err=True)
            raw = dict(lane, failures={"task": {"seq": 1, "mtime": 100}})
            key = C.F.alert_key({"id": "task"}, lane, raw)
            WT.publish_snapshot(self.out, dict(lanes=[lane], alerts=[C.alert(key, "agent", "失败")]))
            WT.reset_retried(self.out, dict(lane, retried=["task"], initial_ids=initial))
            self.assertNotIn(old[0], load_json(self.sf, {}).get("reported", []))
            self.assertEqual(WT._new_alerts(self.sf, {old[0]: "旧"}, snap=previous), [])

    def test_publish_recovers_each_write_boundary(self):
        path = self.out / "snapshot.json"
        self.observe(dict(self.old_sample(), state_id="a" * 24))
        new = load_json(path, {})
        key = next(a["key"] for a in new["alerts"] if a["key"].startswith("failed:"))
        for bare in (True, False):
            for stop in (1, 2, 3):
                save_json(self.sf, {})
                old = "failed:task" if bare else self.observe(self.old_sample())[0]
                prior = dict(new, lanes=[dict(self.q, state_dir="A")], alerts=[C.alert(old, "agent", "旧失败")])
                save_json(path, prior)
                save_json(self.sf, {"reported": [old], "escalated_pushed": {old: 1}})
                writes = []

                def interrupt(p, obj):
                    writes.append(p)
                    if len(writes) == stop:
                        raise OSError("中断")
                    save_json(p, obj)

                with mock.patch.object(WT, "save_json", side_effect=interrupt), self.assertRaises(OSError):
                    WT.publish_snapshot(self.out, new)
                self.assertEqual(writes, [self.sf, path, self.sf][:stop])
                self.assertEqual(self.poll(), [])
                WT.publish_snapshot(self.out, new)
                for field in ("reported", "escalated_pushed"):
                    self.assertEqual(list(load_json(self.sf, {})[field]), [key])

    def test_cache_reverse_fraction_and_format(self):
        for seq, state, legacy in ((0, None, False), (0, "a" * 24, False), (1, "a" * 24, False),
                                   (0, "a" * 24, True), (1, "a" * 24, True)):
            save_json(self.sf, {})
            def sample(t):
                return dict(self.old_sample(mark=t), state_id=state, retry_seq=seq,
                            failures={"task": {"seq": seq, "mtime": t}})
            key = self.observe(sample(100.98))
            self.observe(self.old_sample(mark=100.02) if legacy else sample(100.02), cached=True)
            self.assertEqual(self.poll(), [])
            self.both(self.observe(sample(100.98)))
            self.assertEqual(self.poll(), [])
            self.assertEqual(list(load_json(self.sf, {})["escalated_pushed"]), key)

    def test_late_directory_and_marker_receipt(self):
        for cached in (False, True):
            for directory, stamp in (("B", 100), ("A", 100.9)):
                save_json(self.sf, {})
                self.both(self.observe(self.old_sample()))
                new = self.observe(self.old_sample(directory, mark=stamp), cached=cached)
                WT.reset_retried(self.out, dict(self.q, retried=["task"], retry_seq=1, state_id="a" * 24,
                                               state_dir="A", previous_mtimes={"task": 100}))
                self.both(new)
                self.observe(self.old_sample(directory, mark=stamp), cached=cached)
                self.assertEqual(self.poll(), [])

    def test_online_agent_without_lan_after_compaction(self):
        save_json(self.sf, {"failure_verify": True})
        cfg = dict(self.cfg, hosts=[dict(self.host, transport="agent")], queues=[dict(self.q, read_via=None)])
        raw = dict(self.old_sample(), retry_seq=1, failures={"task": {"seq": 1, "mtime": 100}})
        hp = dict(t=time.time(), queues={"q": raw}, gpus=[])
        snap = C.build(cfg, {"node": (hp, None)}, self.out, {"ok": False}, {})
        self.assertTrue(snap["hosts"][0]["ok"])
        WT.publish_snapshot(self.out, snap)
        self.assertEqual(len(self.poll()), 1)
        self.assertEqual(self.poll(), [])

    def test_log_second_with_unrelated_lane_missing(self):
        for t in (99.95, 100, 100.25, 100.98, 101):
            save_json(self.sf, {})
            raw = dict(self.old_sample(mark=t), log_tail=["1970-01-01 00:01:40Z 失败 task"])
            self.observe(raw)
            prior = load_json(self.out / "snapshot.json", {})
            prior["jobs"][0].pop("failure_mtime")
            self.assertEqual(prior["jobs"][0]["end_ts"], 100)
            prior["alerts"] = [C.alert("failed:task", "agent", "旧失败")]
            prior["lanes"].append(dict(self.q, id="missing", jobs="missing.txt", missing=True))
            save_json(self.out / "snapshot.json", prior)
            save_json(self.sf, {"reported": ["failed:task"], "escalated_pushed": {"failed:task": 1}})
            new = self.observe(dict(raw, state_id="a" * 24))
            self.assertEqual(self.poll(), [] if t < 101 else new)
            self.assertEqual(list(load_json(self.sf, {})["escalated_pushed"]), new if t < 101 else [])

    def test_first_cross_format_cache_after_retirement(self):
        for retry in (False, True):
            for reverse in (False, True):
                save_json(self.sf, {})
                before, after = self.old_sample(), dict(self.old_sample(), state_id="a" * 24)
                if reverse:
                    before, after = after, before
                self.both(self.observe(before))
                if retry:
                    WT.reset_retried(self.out, dict(self.q, retried=["task"], retry_seq=1, state_id="a" * 24,
                                                   state_dir="A", previous_mtimes={"task": 100}))
                else:
                    self.observe(dict(before, jobs=[], marks={}))
                self.observe(after, cached=True)
                self.assertEqual(self.poll(), [])
                self.assertFalse(load_json(self.sf, {})["escalated_pushed"])
                self.both(self.observe(self.old_sample("B"), cached=True))

    def test_vanished_bare_response_both_channels(self):
        self.legacy_snapshot()
        prev = load_json(self.out / "snapshot.json", {})
        stale = WT._new_alerts(self.sf, {"failed:task": "旧失败"}, commit=False, snap=prev)
        self.assertEqual(stale, ["failed:task"])
        self.publish()
        self.observe(dict(self.old_sample(None), jobs=[], marks={}))
        WT.commit_delivery(self.pid, self.sf, stale)
        WT.record_escalated_pushed(self.pid, self.out, stale, time.time(), SV.PUSH_AGAIN_S)
        st = load_json(self.sf, {})
        self.assertFalse(st["reported"] or st["escalated_pushed"])

    def test_empty_publish_interrupted_before_wait_state(self):
        raw = dict(self.old_sample(), state_id="a" * 24)
        self.observe(raw)
        empty = dict(raw, jobs=[], marks={})
        written = []
        def interrupt(path, obj):
            if written and path == self.sf:
                raise OSError("快照已写入")
            save_json(path, obj)
            if path.name == "snapshot.json":
                written.append(path)
        with mock.patch.object(WT, "save_json", side_effect=interrupt), self.assertRaises(OSError):
            self.observe(empty)
        self.assertTrue(written)
        self.observe(raw, cached=True)
        self.assertEqual(self.poll(), [])

    def test_pending_disappearance_precedes_receipts_and_retry(self):
        for action in ("wait", "push", "retry"):
            save_json(self.sf, {})
            raw = dict(self.old_sample(), state_id="a" * 24)
            keys = self.observe(raw)
            st = load_json(self.sf, {})
            self.observe(dict(raw, jobs=[], marks={}))
            save_json(self.sf, dict(st, failure_pending=True))
            if action == "wait":
                WT.commit_delivery(self.pid, self.sf, keys)
            elif action == "push":
                WT.record_escalated_pushed(self.pid, self.out, keys, time.time(), SV.PUSH_AGAIN_S)
            else:
                WT.reset_retried(self.out, dict(self.q, retried=["other"], retry_seq=1, state_id="b" * 24))
            recovered = load_json(self.sf, {})
            self.assertNotIn("failure_pending", recovered)
            self.assertFalse(recovered.get("reported") or recovered.get("escalated_pushed"))
            self.observe(raw, cached=True)
            self.assertEqual(self.poll(), [])

    def test_actual_limit_and_member_only_heads(self):
        # 即便只有成员视图补建原生车道，也不能让已离场清单的头随轮询次数增长。
        limit = C.F._HISTORY_LIMIT
        st = {}
        for i in range(limit + 1):
            scope = f"{i:024x}"
            event = C.F.Event("task", scope, 0)
            key = event.target + ":r0:a:try"
            st.setdefault("failure_heads", {})[event.target] = dict(key=key, pool=True)
            for field in ("failure_retired", "retry_epochs", "failure_aliases"):
                st.setdefault(field, {})[scope] = scope if field == "failure_aliases" else 1
        C.F.reconcile(st, {"alerts": [], "lanes": []}, stored_lanes=set())
        self.assertTrue(st["failure_verify"])
        for field in ("failure_heads", "failure_retired", "retry_epochs", "failure_aliases"):
            self.assertLessEqual(len(st[field]), limit, field)

    def test_compact_every_history_index(self):
        with mock.patch.object(C.F, "_HISTORY_LIMIT", 4):
            for i in range(8):
                self.observe(dict(self.old_sample(mark=90.01 + i / 1000), fs_skew=10))
            self.assertLessEqual(len(load_json(self.sf, {})["failure_aliases"]), 4)
            for i in range(8):
                raw = dict(self.old_sample(str(i)), state_id=f"{i:024x}", retry_seq=1,
                           failures={"task": {"seq": 1, "mtime": 100}})
                self.both(self.observe(raw))
            self.assertEqual(self.poll(), [])
            st = load_json(self.sf, {})
            self.assertTrue(st["failure_verify"])
            for field in ("failure_aliases", "failure_heads", "retry_epochs", "failure_retired", "failure_evidence"):
                self.assertLessEqual(len(st.get(field, {})), 4, field)

    def test_history_compaction_requires_fresh_confirmation(self):
        with mock.patch.object(C.F, "_HISTORY_LIMIT", 2):
            for name in ("a", "b", "c", "d"):
                self.both(self.observe(self.old_sample(job=name)))
            self.observe(dict(self.old_sample(), jobs=[], marks={}))
        st = load_json(self.sf, {})
        self.assertTrue(st["failure_verify"])
        for field in ("failure_heads", "failure_aliases", "failure_evidence", "failure_retired"):
            self.assertFalse(st.get(field))
        self.observe(self.old_sample(job="a"), cached=True)
        self.assertEqual(self.poll(), [])
        cfg = dict(self.cfg, hosts=[self.host], queues=[dict(self.q, read_via=None)])
        now = time.time()
        old = dict(t=now, queues={"q": self.old_sample(job="a")})
        fresh = dict(old, queues={"q": self.old_sample(job="new")})
        with mock.patch.object(AG, "_load_state", return_value=dict(probe=old, last_sync=now)), \
                mock.patch.object(AG, "register_probe_spec"), mock.patch.object(AG, "dispatch", return_value=dict(ok=True, data=fresh)) as probe:
            result = AG.probe_for_project(cfg, self.host, now, verify_failures=True)
        probe.assert_called_once()
        WT.publish_snapshot(self.out, C.build(cfg, {"node": result}, self.out, {"ok": True}, {}))
        self.assertTrue(self.poll()[0].startswith("failed:new:"))

    def test_metadata_changes_keep_original_pending_attempt(self):
        from types import SimpleNamespace

        before, after = [SimpleNamespace(st_ino=12, st_ctime_ns=c, st_mtime_ns=100) for c in (1, 2)]
        versions = dict(marker_identity=True, state_id="a" * 24, jobs={"task": 1},
                        pending={"task": [OPS._OS.failure_signature(before), 0]})
        for impl in (OPS._OS, PR):
            self.assertEqual(impl.initial_failure_id(versions, before), impl.initial_failure_id(versions, after))
            self.assertEqual(impl.failure_seq(versions, "task", after), 0)

    def test_offline_build_uses_final_lan_before_escalation(self):
        cfg = dict(self.cfg, hosts=[self.host], queues=[dict(self.q, read_via=None)])
        hp = dict(t=time.time(), queues={"q": self.old_sample()}, gpus=[])
        with mock.patch.object(WT, "reconcile_snapshot", wraps=WT.reconcile_snapshot) as check:
            snap = C.build(cfg, {"node": (hp, None)}, self.out, {"ok": False}, {})
        self.assertEqual(snap["lan"], {"ok": False})
        self.assertEqual(check.call_args.args[2]["lan"], snap["lan"])
        WT.publish_snapshot(self.out, snap)
        self.assertFalse(load_json(self.sf, {}).get("failure_heads"))

    def test_upgrade_checks_directory_even_for_timed_key(self):
        for directory in ("A", "B", None):
            save_json(self.sf, {})
            self.both(self.observe(self.old_sample(directory)))
            new = self.observe(dict(self.old_sample(), state_id="a" * 24))
            self.assertEqual(self.poll(), [] if directory == "A" else new)
            self.assertEqual(set(load_json(self.sf, {})["escalated_pushed"]), set(new if directory == "A" else []))

    def test_new_source_and_retry_only_affect_that_job(self):
        raw = self.old_sample()
        new = dict(raw, state_id="a" * 24)
        self.both(self.observe(new))
        self.both(self.observe(self.old_sample(job="other")))
        save_json(self.sf, {})
        keys = self.observe(raw)
        self.both(keys)
        WT.reset_retried(self.out, dict(self.q, retried=["other"], retry_seq=1, state_id="a" * 24))
        for field in ("reported", "escalated_pushed"):
            self.assertEqual(list(load_json(self.sf, {})[field]), keys)
        upgraded = self.observe(new)
        self.assertEqual(self.poll(), [])
        self.assertEqual(list(load_json(self.sf, {})["escalated_pushed"]), upgraded)
        self.observe(raw, cached=True)
        self.assertEqual(self.poll(), [])
        self.both(self.observe(self.old_sample(mark=201)))

    def test_cached_replay_after_replacement_and_removal(self):
        def sample(t):
            return dict(self.old_sample(mark=t), retry_seq=1, failures={"task": {"seq": 1, "mtime": t}})
        for with_id in (False, True):
            save_json(self.sf, {})
            current, old = sample(100), sample(90)
            if with_id:
                current["state_id"] = old["state_id"] = "a" * 24
            self.both(self.observe(current))
            for _ in range(2):
                self.observe(old, cached=True)
                self.assertEqual(self.poll(), [])
                self.observe(current)
                self.assertEqual(self.poll(), [])
            self.observe(dict(current, jobs=[], marks={}, failures={}))
            self.assertFalse(load_json(self.sf, {})["reported"])
            self.observe(current, cached=True)
            self.assertEqual(self.poll(), [])
            second = dict(current, retry_seq=2, failures={"task": {"seq": 2, "mtime": 100}})
            self.both(self.observe(second, cached=True))
            self.observe(dict(second, jobs=[], marks={}, failures={}))
            self.observe(second, cached=True)
            self.assertEqual(self.poll(), [])

    def test_cache_first_receipt_cannot_return_after_confirmed_removal(self):
        raw = dict(self.old_sample(), retry_seq=1, failures={"task": {"seq": 1, "mtime": 100}})
        self.both(self.observe(raw, cached=True))
        self.observe(dict(raw, jobs=[], marks={}, failures={}))
        self.observe(raw, cached=True)
        self.assertEqual(self.poll(), [])
        self.assertFalse(load_json(self.sf, {})["escalated_pushed"])

    def test_bare_receipts_survive_partial_wildcard_expansion(self):
        self.legacy_snapshot()
        prior = load_json(self.out / "snapshot.json", {})
        self.both(["failed:task"])
        for _ in range(2):
            other = dict(self.q, id="b", queue="b.txt")
            WT.publish_snapshot(self.out, dict(generated=time.time(), lanes=[other], jobs=[], alerts=[]))
            self.assertEqual(self.poll(), [])
            for field in ("reported", "escalated_pushed"):
                self.assertIn("failed:task", load_json(self.sf, {})[field])
        WT.publish_snapshot(self.out, prior)
        self.assertEqual(self.poll(), [])
        self.publish()
        self.assertEqual(self.poll(), [])

    def test_skew_rounding_on_both_sides_of_second(self):
        for mark in (109.99, 110.01, 110.35):
            save_json(self.sf, {})
            for i, skew in enumerate((10.34, 10.36, 0, 10.34)):
                sample = dict(self.old_sample(mark=mark - skew), fs_skew=round(skew, 1))
                keys = self.observe(sample)
                if not i:
                    self.both(keys)
                else:
                    self.assertEqual(self.poll(), [])
            new = self.observe(dict(self.old_sample(mark=mark), failures={"task": {"seq": 0, "mtime": mark}}, state_id="b" * 24))
            self.assertEqual(self.poll(), [])
            self.assertEqual(list(load_json(self.sf, {})["escalated_pushed"]), new)
            for skew in (10.34, 10.36, 0):
                self.observe(dict(self.old_sample(mark=mark - skew), fs_skew=round(skew, 1)))
                self.assertEqual(self.poll(), [])

    def test_legacy_log_end_is_not_marker_time(self):
        raw = dict(self.old_sample(), log_tail=["1970-01-01 00:01:41Z 失败 task"])
        self.observe(raw)
        prior = load_json(self.out / "snapshot.json", {})
        self.assertEqual(prior["jobs"][0]["end_ts"], 101)
        prior["alerts"] = [C.alert("failed:task", "agent", "旧失败")]
        for current in (self.old_sample(), raw):
            save_json(self.out / "snapshot.json", prior)
            save_json(self.sf, {"reported": ["failed:task"], "escalated_pushed": {"failed:task": 1}})
            new = self.observe(dict(current, state_id="a" * 24))
            self.assertEqual(self.poll(), [])
            self.assertEqual(list(load_json(self.sf, {})["escalated_pushed"]), new)
            prior["jobs"][0].pop("failure_mtime", None)

    def test_timed_key_from_snapshot_before_marker_field(self):
        # 老快照只留下截断后的时间键和来自日志的结束秒，真实标记可能在整秒另一侧。
        for actual, same in ((110.01, True), (110.35, False)):
            save_json(self.sf, {})
            self.both(self.observe(dict(self.old_sample(mark=110.01 - 10.34), fs_skew=10.3)))
            prior = load_json(self.out / "snapshot.json", {})
            prior["jobs"][0].pop("failure_mtime")
            prior["jobs"][0]["end_ts"] = 101
            save_json(self.out / "snapshot.json", prior)
            new = self.observe(dict(self.old_sample(mark=actual), state_id="a" * 24))
            self.assertEqual(self.poll(), [] if same else new)
            self.assertEqual(list(load_json(self.sf, {})["escalated_pushed"]), new if same else [])

    def test_snapshot_read_failure_preserves_both_files(self):
        path = self.out / "snapshot.json"
        read = Path.read_text
        for timed in (False, True):
            save_json(self.sf, {})
            key = self.observe(self.old_sample())[0] if timed else "failed:task"
            if not timed:
                self.legacy_snapshot()
            self.both([key])
            before = [p.read_bytes() for p in (self.sf, path)]
            snap = load_json(path, {})
            for bad in (OSError(), "{", "[]"):
                def broken(p, *args, **kwargs):
                    if p != path:
                        return read(p, *args, **kwargs)
                    if isinstance(bad, OSError):
                        raise bad
                    return bad

                with mock.patch.object(Path, "read_text", broken), self.assertRaises((OSError, ValueError)):
                    WT.publish_snapshot(self.out, dict(snap, generated=42))
                self.assertEqual([p.read_bytes() for p in (self.sf, path)], before)

    def test_upgrade_does_not_escalate_migrated_receipt(self):
        self.legacy_snapshot()
        old = time.time() - WT.WAIT_ALERT_GRACE_S - 60
        save_json(self.sf, {"reported": ["failed:task"], "wait_t": old})
        with mock.patch.dict(WT.DP.RUNNING, started=old):
            fail = self.publish()
        self.assertEqual(fail["to"], "agent")
        self.assertFalse(fail.get("wait_escalated") or fail.get("page"))
        self.assertEqual(self.poll(), [])

    def test_native_cached_replacement_and_late_ack(self):
        raw = self.old_sample()
        old = self.observe(dict(raw, jobs=[dict(name="task", attempt_id="A")]))
        self.both(old)
        new = self.observe(dict(raw, jobs=[dict(name="task", attempt_id="B")]))
        self.both(new)
        self.observe(dict(raw, jobs=[dict(name="task", attempt_id="A")]), cached=True)
        self.assertEqual(self.poll(), [])
        WT.commit_delivery(self.pid, self.sf, old)
        self.assertEqual(load_json(self.sf, {})["reported"], new)

    def test_upgrade_across_unexpanded_lane_uses_saved_evidence(self):
        self.legacy_snapshot()
        save_json(self.sf, {"reported": ["failed:task"], "escalated_pushed": {"failed:task": 1}})
        for _ in range(2):
            ln = dict(self.q, id="b", queue="b.txt")
            WT.publish_snapshot(self.out, dict(generated=time.time(), lanes=[ln], jobs=[], alerts=[]))
            self.assertEqual(self.poll(), [])
        key = self.publish()["key"]
        self.assertEqual(self.poll(), [])
        self.assertEqual(list(load_json(self.sf, {})["escalated_pushed"]), [key])
        self.assertFalse(load_json(self.sf, {}).get("failure_evidence"))

    def test_release_between_build_and_publish_cancels_escalation(self):
        old = time.time() - WT.WAIT_ALERT_GRACE_S - 60
        save_json(self.sf, {"wait_t": old})
        with mock.patch.dict(WT.DP.RUNNING, started=old):
            first = self.publish()
            self.assertTrue(first.get("wait_escalated"))
            snap = load_json(self.out / "snapshot.json", {})
            C.project_revisions(snap)
            before = snap["revisions"]
            WT.commit_delivery(self.pid, self.sf, [first["key"]])
            WT.publish_snapshot(self.out, snap)
        published = load_json(self.out / "snapshot.json", {})
        self.assertNotEqual(before["summary"], published["revisions"]["summary"])
        C.project_revisions(snap)
        self.assertEqual(snap["content_rev"], published["content_rev"])
        current = next(a for a in snap["alerts"] if a["key"] == first["key"])
        self.assertEqual(current["to"], "agent")
        self.assertNotIn("wait_escalated", current)
        self.assertNotIn("page", current)

    def test_migration_sources_follow_both_receipts(self):
        self.legacy_snapshot()
        save_json(self.sf, {"reported": ["failed:task"], "escalated_pushed": {"failed:task": 1}})
        key = self.publish()["key"]
        WT.record_escalated_pushed(self.pid, self.out, ["other"], time.time(), SV.PUSH_AGAIN_S)
        self.assertEqual(load_json(self.sf, {})["failure_migrations"], {key: ["reported"]})
        WT.publish_snapshot(self.out, {"alerts": [], "lanes": [dict(self.q, queue="jobs.txt")], "jobs": []})
        self.assertFalse(load_json(self.sf, {}).get("failure_migrations"))
        save_json(self.sf, {"escalated_pushed": {"failed:task": 1}})
        WT.publish_snapshot(self.out, {"alerts": [], "lanes": [dict(self.q, queue="jobs.txt")], "jobs": []})
        self.assertFalse(load_json(self.sf, {}).get("escalated_pushed"))


def _legacy_keys(root):
    legacy_rx = re.compile(
        r"\b(?:ssh_fail|ephemeral_down|ephemeral_ttl_warn|ephemeral_disk_low|borrow_cut)\b|borrow_due:"
    )
    hits: list[str] = []
    for _p, rel in SCAN.iter_files(root, "labmon", (".py", ".js", ".html")):
        src = SCAN.read_text(root, rel)
        # JS / HTML 删除行内块注释后可能拼出完整键，不能只搜原文。
        if not legacy_rx.search(src) and not (rel.endswith((".js", ".html")) and ("/*" in src or "<!--" in src)):
            continue
        for ln in SCAN.code_lines(root, rel):
            if match := legacy_rx.search(ln):
                hits.append(f"{rel}: {match.group()}")
    return hits


class AlertSourceTest(LargeTest):
    def test_no_legacy_alert_keys_in_labmon_source(self):
        """静态防回退扫描：labmon/ 非注释代码行不得残留任何旧告警键发射或双兼容判断（Q12）。"""
        hits = _legacy_keys(ROOT)
        self.assertEqual(hits, [], "检测到残留旧告警键代码行（违反 #690 Q12 / #715）：\n  - " + "\n  - ".join(hits))

    def test_prefilter_preserves_comment_boundaries(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "labmon"
            src.mkdir()
            (src / "a.py").write_text('# borrow_cut\nkey = "ssh_fail"\n', encoding="utf-8")
            (src / "b.js").write_text('borrow_/**/due: 0 // borrow_cut', encoding="utf-8")
            (src / "c.html").write_text("ephemeral_<!--注释-->down", encoding="utf-8")
            self.assertEqual(_legacy_keys(root), [
                "labmon/a.py: ssh_fail", "labmon/b.js: borrow_due:", "labmon/c.html: ephemeral_down",
            ])



if __name__ == "__main__":
    unittest.main()
