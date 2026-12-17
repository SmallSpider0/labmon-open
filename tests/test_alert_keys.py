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
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from labmon import collect as C  # noqa: E402
from labmon import ephemeral as EP  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon import serve as SV  # noqa: E402
from labmon.health import DOWN_S  # noqa: E402
from labmon.state import save_json, state_dir  # noqa: E402
from tests import _repo_scan as SCAN  # noqa: E402
from tests.sizes import LargeTest, MediumTest  # noqa: E402
from tests.fixtures import isolated  # noqa: E402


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
            {"id": "st-1", "label": "独立机 1", "ssh": "u@192.0.2.10", "standalone": True, "platform_kind": "none",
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
        probe_ok = {"t": t0, "gpu": [], "gpu_procs": [], "checks": [], "mounts": {}, "queues": {}}
        probes = {"h1": (probe_ok, None), "h2": (probe_ok, None)}
        with mock.patch.object(C.time, "time", return_value=t0):
            snap = C.build(cfg, probes, out_dir, {"ok": True, "since": None}, glob)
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


class AlertSourceTest(LargeTest):
    def test_no_legacy_alert_keys_in_labmon_source(self):
        """静态防回退扫描：labmon/ 非注释代码行不得残留任何旧告警键发射或双兼容判断（Q12）。"""
        legacy_rx = re.compile(
            r"\b(?:ssh_fail|ephemeral_down|ephemeral_ttl_warn|ephemeral_disk_low|borrow_cut)\b|borrow_due:"
        )
        hits: list[str] = []
        for _p, rel in SCAN.iter_files(ROOT, "labmon", (".py", ".js", ".html")):
            for ln in SCAN.code_lines(ROOT, rel):
                if legacy_rx.search(ln):
                    hits.append(f"{rel}: {ln.strip()}")
        self.assertEqual(hits, [], "检测到残留旧告警键代码行（违反 #690 Q12 / #715）：\n  - " + "\n  - ".join(hits))


if __name__ == "__main__":
    unittest.main()
