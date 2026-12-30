"""#690 U9 / S4 / S6 真实上游集成测试：
1. 使用真实 overview._host_entry() + ephemeral.overview_hosts() + CAP_PROFILES 验证 GET /api/hosts 与
   `labmon host list` 统一 4 列单表（算力 | 状态 | 卡 | 标签），含 pool:<id>、固定/个人/借用/独立机、
   离线/worker 未运行/已归还机与在线临时实例，及多角色权限隔离；
2. 验证 CLI 对在线临时实例执行不支持操作时统一经 caps.supports() 返回自然中文原因且不泄露他人实例；
3. 验证 skills/lab-experiments/ 通盘换血后的一致性与 S6 两种保活称呼严格区分。
"""
from __future__ import annotations

import contextlib
import io
import json
import re
import time
import unittest
from pathlib import Path
from unittest import mock

from labmon import __main__ as CLI
from labmon import api as A
from labmon import caps as CP
from labmon import config as CF
from labmon import ephemeral as EP
from labmon import fleetboot as FB
from labmon import overview as O
from labmon import projects as PJ
from labmon import queuectl as QCTL
from labmon import state as ST
from labmon import users as U
from tests.sizes import MediumTest, SmallTest  # noqa: E402
from tests.fixtures import host_table_rows, isolated  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _agent_raw(status_dict: dict, *, t: float, alive: bool = True) -> dict:
    """构造 overview._host_entry 可直接消费的真实上游结构化采样结果。"""
    st = dict(status_dict)
    st.setdefault("t", t if alive else t - 3600.0)
    st.setdefault("running", [])
    st.setdefault("waiting", [])
    st.setdefault("queues", [])
    st.setdefault("overrides", [])
    return {
        "status": st,
        "events": [],
        "usage": [],
        "worker_alive": alive,
    }


# 覆盖共有池、自用、借用、独立 SSH/Agent、外租、离线、已归还各类主机。
_HOSTS_TOML = """
[pools.main]
label = "公共池"
hosts = ["srv-pool-1"]
members = ["*"]
exclusive = true

[[hosts]]
id = "srv-self"
label = "自用机 A6000"
ssh = "u@192.0.2.1"
platform_kind = "scm"
lease_days = 7
data_root = "/data/labmon"
worker_home = "/data/labmon/labmon"

[[hosts]]
id = "srv-pool-1"
label = "池节点 A6000"
ssh = "u@192.0.2.4"
platform_kind = "scm"
lease_days = 7
share = "pool"
users = ["*"]
data_root = "/data/labmon"
worker_home = "/data/labmon/labmon"

[[hosts]]
id = "srv-swap"
label = "换人借用机"
ssh = "u@192.0.2.5"
platform_kind = "scm"
lease_days = 7
borrow_from = "Dave"
borrow_until = "2099-12-20 18:00"
data_root = "/data/labmon"
worker_home = "/data/labmon/labmon"

[[hosts]]
id = "ext-pub"
label = "公共独立 4090"
ssh = "u@203.0.113.10"
standalone = true
platform_kind = "none"
share = "private"
users = ["boss", "bob"]
data_root = "/srv/labmon"

[[hosts]]
id = "mac-bob"
label = "Bob Mac"
transport = "agent"
standalone = true
platform_kind = "none"
share = "private"
owner = "bob"
users = ["bob"]
data_root = "/Users/bob/work"

[[hosts]]
id = "win-bob"
label = "Bob Win"
transport = "agent"
standalone = true
platform_kind = "none"
share = "private"
owner = "bob"
users = ["bob", "boss"]
data_root = "D:/labmon"

[[hosts]]
id = "rent-a"
label = "外租 4090"
ssh = "u@203.0.113.20"
standalone = true
platform_kind = "other"
lease_until = "2099-12-20 18:00"
share = "private"
data_root = "/root/labmon"

[[hosts]]
id = "srv-off"
label = "离线节点"
ssh = "u@192.0.2.9"
platform_kind = "scm"
lease_days = 7
data_root = "/data/labmon"
worker_home = "/data/labmon/labmon"

[[hosts]]
id = "srv-ret"
label = "已归还节点"
ssh = "u@192.0.2.10"
platform_kind = "scm"
returned = "2026-11-01 10:00"
data_root = "/data/labmon"
worker_home = "/data/labmon/labmon"
""".strip() + "\n"


class UnifiedHostListIntegrationTest(MediumTest):
    """基于真实 overview._host_entry + ephemeral.overview_hosts + CAP_PROFILES 的端到端集成测试。"""

    def setUp(self):
        self.d = isolated(self, lan="on", reset_overview=True)
        self.state_root = self.d / "state"
        self.hf = self.d / "hosts.toml"
        self.now = time.time()
        self.lease_patch = mock.patch("labmon.lease.primary", return_value=True)
        self.lease_patch.start()
        self.addCleanup(self.lease_patch.stop)

        # 注册管理员 boss 与普通用户 bob
        for p in ("BOSS", "BOB"):
            FB.set_person(p, create=True, roster_only=True)
        U.add("boss", "admin", "test", person="BOSS")
        U.add("bob", "user", "test", person="BOB")
        self.hf.write_text(_HOSTS_TOML, encoding="utf-8")

        self.boss = U.Ident("boss", "admin", frozenset(U.SCOPES), "session", "")
        self.bob = U.Ident("bob", "user", frozenset({"read", "project"}), "session", "")

        # 注册两个项目：proj-a 归 boss，proj-b 归 bob
        PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "项目A"\n', owner="boss")
        PJ.put_config("proj-b", 'id = "proj-b"\ntitle = "项目B"\n', owner="bob")

        self._write_snapshot()

    def _write_snapshot(self):
        # 通过真实 overview._host_entry() 构造各常驻主机快照条目
        pm = CF.pools()
        sd = ST.state_dir()
        sd.mkdir(parents=True, exist_ok=True)
        cfg_by_id = {str(h["id"]): h for h in CF.all_hosts()}
        runtime_map = {
            "srv-self": CP.CAP_PROFILES["scm_self"].runtime_status,
            "srv-pool-1": CP.CAP_PROFILES["pool_member"].runtime_status,
            "srv-swap": CP.CAP_PROFILES["swap_borrow"].runtime_status,
            "ext-pub": CP.CAP_PROFILES["pub_standalone_ssh"].runtime_status,
            "mac-bob": CP.CAP_PROFILES["personal_agent_mac"].runtime_status,
            "win-bob": CP.CAP_PROFILES["personal_agent_win"].runtime_status,
            "rent-a": CP.CAP_PROFILES["leased_other"].runtime_status,
        }
        snap_hosts: list[dict] = []
        for hid, rt_st in runtime_map.items():
            h = cfg_by_id[hid]
            # 让 ext-pub 模拟 worker 未运行
            alive = hid != "ext-pub"
            e = O._host_entry(h, _agent_raw(rt_st, t=self.now, alive=alive), None, False, None, sd, self.now, pool_map=pm)
            if hid in ("srv-self", "srv-swap"):
                e["lease_end"] = self.now + 86400
            e["worker_up"] = bool(e["status"] and (self.now - float(e["status"].get("t") or 0)) < CF.STALE_S)
            snap_hosts.append(e)
        # 离线主机
        snap_hosts.append(O._host_entry(cfg_by_id["srv-off"], None, "ssh 连接超时", False, None, sd, self.now, pool_map=pm))

        # 通过真实 ephemeral.push() + ephemeral.overview_hosts() 构造 2 台在线临时实例
        EP.push({
            "host_id": "colab-l4-boss",
            "project": "proj-a",
            "instance_id": "inst-boss-1",
            "label": "Colab L4 Boss",
            "accel": "L4",
            "cu_rate": 1.96,
            "started_at": self.now - 600,
            "gpus": [{"index": 0, "uuid": "GPU-C1", "name": "NVIDIA L4", "mem_total": 24, "mem_used": 4, "util": 55}],
            "jobs": [{"id": "exp_a", "status": "running", "gpus": [0], "start_ts": self.now - 300, "est_min": 60}],
        }, t=self.now)
        EP.push({
            "host_id": "colab-t4-bob",
            "project": "proj-b",
            "instance_id": "inst-bob-1",
            "label": "Colab T4 Bob",
            "accel": "T4",
            "cu_rate": 1.17,
            "started_at": self.now - 300,
            "gpus": [{"index": 0, "uuid": "GPU-C2", "name": "Tesla T4", "mem_total": 16, "mem_used": 2, "util": 40}],
            "jobs": [{"id": "exp_b", "status": "running", "gpus": [0], "start_ts": self.now - 200, "est_min": 30}],
        }, t=self.now)
        eph_hosts, _ = EP.overview_hosts(
            [{"id": "proj-a"}, {"id": "proj-b"}],
            {},
            {},
            self.now,
        )
        snap_hosts.extend(eph_hosts)
        ST.save_json(sd / "snapshot.json", {"generated": self.now, "hosts": snap_hosts})

    def test_unified_single_table_admin_and_project_scope(self):
        """管理员视角与 --project 过滤：单表统一展示 pool:<id>、各类主机、离线/未运行/已归还与本人项目在线临时实例。"""
        r_admin = A.hosts(who=self.boss)
        # 管理员看到 proj-a 的在线临时实例，按 admin_projects 隔离掉 bob 的 proj-b 临时实例
        eph_ids = [e["id"] for e in r_admin["ephemeral_hosts"]]
        self.assertEqual(eph_ids, ["colab-l4-boss"])
        # 管理员看不到 bob 未共享的私有个人机 mac-bob，能看到共享给 boss 的 win-bob
        host_ids = [h["id"] for h in r_admin["hosts"]]
        self.assertNotIn("mac-bob", host_ids)
        self.assertIn("win-bob", host_ids)

        # CLI 单表输出校验
        buf = io.StringIO()
        with mock.patch.object(CLI, "_call", return_value=r_admin), contextlib.redirect_stdout(buf):
            rc = CLI.cmd_host(["list"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        lines = [ln for ln in out.splitlines() if ln.strip()]
        # 1. 表头必须为统一 4 列：算力 | 状态 | 卡 | 标签
        self.assertIn("算力", lines[0])
        self.assertIn("状态", lines[0])
        self.assertIn("卡", lines[0])
        self.assertIn("标签", lines[0])
        self._assert_admin_rows(lines)

        # 3. 传 --project proj-a 时仅留该项目范围主机、池及 proj-a 的在线临时实例
        r_proj = A.hosts(who=self.boss, project="proj-a")
        self.assertEqual([e["id"] for e in r_proj["ephemeral_hosts"]], ["colab-l4-boss"])

    def _assert_admin_rows(self, lines):
        # 2. 池、常驻、共享独立、外租、借用、离线、已归还与在线临时实例全部在同一张表
        by_key = host_table_rows(lines)
        self.assertIn("pool:main", by_key)
        self.assertIn("1/1 在线", by_key["pool:main"])
        self.assertIn("1×A6000", by_key["pool:main"])
        self.assertIn("共有池·独占", by_key["pool:main"])

        self.assertIn("srv-self", by_key)
        self.assertIn("在线", by_key["srv-self"])
        self.assertIn("1×A6000", by_key["srv-self"])
        when = CF.fmt_time(self.now + 86400)
        self.assertIn(f"租期到 {when}（续租重启容器，非收回）", by_key["srv-self"])

        self.assertIn("srv-swap", by_key)
        self.assertIn("借自 Dave", by_key["srv-swap"])
        self.assertIn("限时归还", by_key["srv-swap"])
        self.assertIn("换给自己借来的，约定 12-20 18:00 还", by_key["srv-swap"])
        self.assertIn(f"主机租期到 {when}", by_key["srv-swap"])
        self.assertNotIn("续租重启", by_key["srv-swap"])

        self.assertIn("ext-pub", by_key)
        self.assertIn("worker 未运行", by_key["ext-pub"])
        self.assertIn("本机盘", by_key["ext-pub"])

        self.assertIn("win-bob", by_key)
        self.assertIn("个人·共享", by_key["win-bob"])
        self.assertIn("客户端直连", by_key["win-bob"])
        self.assertIn("Windows", by_key["win-bob"])

        self.assertIn("rent-a", by_key)
        self.assertIn("外租限时", by_key["rent-a"])
        self.assertIn("外租到期 12-20 18:00", by_key["rent-a"])
        self.assertIn("1×RTX 4090", by_key["rent-a"])

        self.assertIn("srv-off", by_key)
        self.assertIn("离线", by_key["srv-off"])

        self.assertIn("srv-ret", by_key)
        self.assertIn("已归还", by_key["srv-ret"])

        self.assertIn("colab-l4-boss", by_key)
        self.assertIn("1×L4", by_key["colab-l4-boss"])
        self.assertIn("临时实例", by_key["colab-l4-boss"])
        self.assertIn("主动上报", by_key["colab-l4-boss"])
        self.assertNotIn("colab-t4-bob", by_key)

    def test_unified_host_list_normal_user_isolation(self):
        """普通用户视角：只看自己项目的在线临时实例与自己的个人 Mac（MPS 标签），绝不看管理员临时实例。"""
        r_bob = A.hosts(who=self.bob)
        self.assertEqual([e["id"] for e in r_bob["ephemeral_hosts"]], ["colab-t4-bob"])
        bob_mac = next(h for h in r_bob["hosts"] if h["id"] == "mac-bob")
        mac_tag_texts = [t["text"] for t in bob_mac["tags"]]
        self.assertEqual(mac_tag_texts, ["个人", "本机盘", "客户端直连", "Mac MPS"])

        buf = io.StringIO()
        with mock.patch.object(CLI, "_call", return_value=r_bob), contextlib.redirect_stdout(buf):
            rc = CLI.cmd_host(["list"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("colab-t4-bob", out)
        self.assertIn("1×T4", out)
        self.assertIn("Mac MPS", out)
        self.assertNotIn("colab-l4-boss", out)

    def test_directory_fields_for_visible_hosts_and_cli(self):
        self.hf.write_text("""
[storage.shared01]
root = "/data/shared"
[[hosts]]
id = "shared01"
ssh = "shared01"
storage = "shared01"
users = ["bob"]
[[hosts]]
id = "workstation01"
ssh = "workstation01"
standalone = true
owner = "alice"
users = ["bob"]
data_root = "/data/work"
allow_outside_root = true
[[hosts]]
id = "other01"
ssh = "other01"
standalone = true
owner = "alice"
data_root = "/data/hidden"
""")
        result = A.hosts(who=self.bob)
        expected = {"shared01": ("/data/shared", "/data/shared/bob/projects"),
                    "workstation01": ("/data/work", "/data/work/users/bob/projects")}
        self.assertEqual({h["id"] for h in result["hosts"]}, set(expected))
        self.assertNotIn("/data/hidden", json.dumps(result))
        for args in (["list"], ["list", "--json"]):
            buf = io.StringIO()
            with mock.patch.object(CLI, "_call", return_value=result), contextlib.redirect_stdout(buf):
                self.assertEqual(CLI.cmd_host(args), 0)
            out = buf.getvalue()
            self.assertNotIn("/data/hidden", out)
            if "--json" in args:
                rows = json.loads(out)["hosts"]
                self.assertEqual({h["id"]: (h["public_root"], h["project_root"]) for h in rows}, expected)
            else:
                for hid, (public, base) in expected.items():
                    self.assertIn(f"{hid}  $LABMON_PUBLIC：{public}  你的项目目录：{base}", out)

    def test_ephemeral_public_root_only_from_worker(self):
        cfg = EP._agent_host_cfg(dict(host_id="vm1", project="proj-b", data_root="/data/work"))
        for public in ("", "/data/shared"):
            raw = _agent_raw({"public_root": public}, t=self.now)
            e = O._host_entry(cfg, raw, None, False, None, self.state_root, self.now)
            e.update(ephemeral=True, project="proj-b")
            with mock.patch.object(A, "snapshot", return_value={"hosts": [e]}):
                row, = A.hosts(who=self.bob)["ephemeral_hosts"]
                self.assertEqual(row["public_root"], public)
                self.assertEqual(row["project_root"], "")
                self.assertFalse(A.hosts(who=self.boss)["ephemeral_hosts"])

    def test_cli_unsupported_ops_use_caps_supports_without_leaking_others(self):
        """CLI 对在线临时实例执行不支持操作时统一走 caps.supports() 返回自然中文原因，且绝不泄露他人临时实例。"""
        eph_caps = CP.host_caps(CP.CAP_PROFILES["colab_ephemeral"].cfg)

        # 1. 对本人可见的临时实例：返回与 caps.supports() 完全一致的中文原因
        r_start = A.worker("start", "colab-l4-boss", [], who=self.boss)
        self.assertEqual(r_start["rc"], 2)
        self.assertIn(CP.supports(eph_caps, "worker_ctrl")[1], r_start["err"])

        r_add = A.worker("add", "colab-l4-boss", ["/tmp", "q.txt"], project="proj-a", who=self.boss)
        self.assertEqual(r_add["rc"], 2)
        self.assertIn(CP.supports(eph_caps, "queue")[1], r_add["err"])

        r_drain = A.override("drain", "colab-l4-boss", None, None, False, who=self.boss)
        self.assertEqual(r_drain["rc"], 2)
        self.assertIn(CP.supports(eph_caps, "pause")[1], r_drain["err"])

        r_pause = A.override("pause", "proj-a", ["colab-l4-boss"], None, False, who=self.boss)
        self.assertEqual(r_pause["rc"], 2)
        self.assertIn(CP.supports(eph_caps, "pause")[1], r_pause["err"])

        r_init = A.project_init("colab-l4-boss", "proj-a", who=self.boss)
        self.assertEqual(r_init["rc"], 2)
        self.assertIn(CP.supports(eph_caps, "queue")[1], r_init["err"])

        r_rh = A.reset_hist("colab-l4-boss", "proj-a", tag="t1", who=self.boss)
        self.assertEqual(r_rh["rc"], 2)
        self.assertIn(CP.supports(eph_caps, "queue")[1], r_rh["err"])

        with self.assertRaises(QCTL.QueueError) as cm_new:
            QCTL.new_queue(self.boss, "proj-a", "colab-l4-boss", "q.txt")
        self.assertIn(CP.supports(eph_caps, "queue")[1], cm_new.exception.msg)

        with self.assertRaises(QCTL.QueueError) as cm_kill:
            QCTL.kill_job(self.boss, "proj-a", "colab-l4-boss", "exp_a")
        self.assertIn(CP.supports(eph_caps, "job_kill")[1], cm_kill.exception.msg)

        with self.assertRaises(QCTL.QueueError) as cm_retry:
            QCTL.retry_jobs(self.boss, "proj-a", "colab-l4-boss", "q.txt", ["exp_a"])
        self.assertIn(CP.supports(eph_caps, "job_retry")[1], cm_retry.exception.msg)

        with self.assertRaises(QCTL.QueueError) as cm_log:
            QCTL.read_job_log(self.boss, "proj-a", "colab-l4-boss", "q.txt", "exp_a")
        self.assertIn(CP.supports(eph_caps, "job_log")[1], cm_log.exception.msg)

        # 2. 对他人项目的临时实例：绝不返回“临时实例”提示泄露存在性
        self.assertIsNone(U.check_host_feature("colab-l4-boss", "queue", who=self.bob))
        self.assertIsNone(U.check_host_feature("colab-t4-bob", "queue", who=self.boss))

    def test_missing_hosts_toml_still_lists_online_ephemeral_hosts(self):
        """回归测试：尚未创建 hosts.toml（纯 Colab 部署）时，api.hosts 与 labmon host list 仍返回并渲染在线临时实例。"""
        self.hf.unlink()
        r_admin = A.hosts(who=self.boss)
        self.assertIsNotNone(r_admin["missing"])
        self.assertEqual(r_admin["hosts"], [])
        self.assertEqual([e["id"] for e in r_admin["ephemeral_hosts"]], ["colab-l4-boss"])

        buf = io.StringIO()
        with mock.patch.object(CLI, "_call", return_value=r_admin), contextlib.redirect_stdout(buf):
            rc = CLI.cmd_host(["list"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("colab-l4-boss", out)
        self.assertIn("1×L4", out)
        self.assertNotIn("没有用户级主机清单", out)

        # 若既无 hosts.toml 也无可见在线临时实例，仍按原约定返回 1
        r_empty = A.hosts(who=self.boss, project="proj-b")
        self.assertEqual(r_empty["ephemeral_hosts"], [])
        buf2 = io.StringIO()
        with mock.patch.object(CLI, "_call", return_value=r_empty), contextlib.redirect_stdout(buf2):
            rc2 = CLI.cmd_host(["list"])
        self.assertEqual(rc2, 1)
        self.assertIn("没有用户级主机清单", buf2.getvalue())

    def test_platform_op_state_precedes_expected_ssh_error(self):
        """回归测试：主机经真实 overview.health() 标为续租中（含预期 SSH error）时，host list 优先展示「续租中」而非「离线」。"""
        sd = ST.state_dir()
        snap = ST.load_json(sd / "snapshot.json", {})
        # 找到 srv-self 模拟正在续租且出现预期 SSH 中断，经过真实 overview.health() 写入 op_kind / op_label / health.state
        target = next(e for e in snap["hosts"] if e["id"] == "srv-self")
        target["error"] = "ssh 连接被重置"
        cfg_map = {str(h["id"]): h for h in CF.all_hosts()}
        with mock.patch("labmon.fleetops.busy_ops", return_value={"srv-self": {"kind": "renew", "label": "续租"}}):
            O.health(snap["hosts"], cfg_map, self.now, sd, fleet_ids=set())
        self.assertEqual(target.get("op_kind"), "renew")
        self.assertEqual(target.get("op_label"), "续租")
        self.assertEqual((target.get("health") or {}).get("state"), "renew")
        ST.save_json(sd / "snapshot.json", snap)

        r_admin = A.hosts(who=self.boss)
        srv_row = next(h for h in r_admin["hosts"] if h["id"] == "srv-self")
        self.assertEqual(srv_row["state_text"], "续租中")

        buf = io.StringIO()
        with mock.patch.object(CLI, "_call", return_value=r_admin), contextlib.redirect_stdout(buf):
            rc = CLI.cmd_host(["list"])
        self.assertEqual(rc, 0)
        srv_line = host_table_rows(buf.getvalue().splitlines())["srv-self"]
        self.assertIn("续租中", srv_line)
        self.assertNotIn("离线", srv_line)

    def test_host_list_empty_friendly_hint_for_normal_user(self):
        """#825：普通用户无任何可用主机/池且未传 -p 时，labmon host list 打印友好中文提示并返回 0。"""
        r_empty = {"hosts": [], "pools": [], "ephemeral_hosts": [], "missing": None}
        buf = io.StringIO()
        with mock.patch.object(CLI, "_call", return_value=r_empty), contextlib.redirect_stdout(buf):
            rc = CLI.cmd_host(["list"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("当前账号暂无可用主机或共有算力池", out)
        self.assertIn("联系管理员", out)

        # 传了 -p 且为空时不重复打印无算力空态提示（保留项目范围摘要）
        r_proj_empty = {
            "hosts": [], "pools": [], "ephemeral_hosts": [], "missing": None,
            "compute_scope": {"restricted": True, "borrowed_hosts": [], "stale": []},
        }
        buf2 = io.StringIO()
        with mock.patch.object(CLI, "_call", return_value=r_proj_empty), contextlib.redirect_stdout(buf2):
            rc2 = CLI.cmd_host(["list", "-p", "proj-b"])
        self.assertEqual(rc2, 0)
        self.assertIn("项目 proj-b 可用算力范围", buf2.getvalue())
        self.assertNotIn("当前账号暂无可用主机或共有算力池", buf2.getvalue())


class SkillRewriteConsistencyTest(SmallTest):
    """校验 skills/lab-experiments/ 通盘换血后的一致性与 S6 称呼统一。"""

    def test_skill_unified_flow_and_tag_table(self):
        skill = (ROOT / "skills" / "lab-experiments" / "SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn("## 四类主机与独立主机规范", skill)
        self.assertNotIn("我的账号 → 命令行", skill)
        onboarding = (ROOT / "skills/lab-experiments/onboarding.md").read_text(encoding="utf-8")
        for token in (
            "## Unified experiment workflow", "## Extra steps by host tag", "$LABMON_PROJ", "$LABMON_SHARED",
            "onboarding.md", "after=", "exclusive pools disallow direct single-host submission",
            "From <who>", "Personal · Shared", "Timed return", "Metered", "Local disk", "Temp disk", "Agent link", "Push link",
            "Windows", "Mac MPS", "CPU only", "GPU idle keepalive", "Session/connection keepalive",
            "gpus=0",
        ):
            self.assertIn(token, skill, f"SKILL.md 缺少关键内容：{token}")
        self.assertNotIn("labmon notify send", skill)
        for token in (
            "My account → Account & setup", "Get-Command labmon", "$LABMON_PUBLIC/{datasets,weights,envs}",
            "ask_question", "AskUserQuestion", "request_user_input", "recommended option first", "plain-terminal Gemini CLI",
        ):
            self.assertIn(token, onboarding, f"onboarding.md 缺少关键内容：{token}")
        # #825 Codex P1 回归：onboarding.md 内嵌的普通用户最小 monitor.toml 模板必须能通过真实 config.load() 校验
        m_toml = re.search(r"```toml\s*\n(.*?)\n\s*```", onboarding, flags=re.S)
        self.assertIsNotNone(m_toml, "onboarding.md 缺少最小 monitor.toml 模板代码块")
        tmpl = "\n".join(ln.lstrip() for ln in m_toml.group(1).splitlines()) + "\n"
        cfg = CF.load(Path("/tmp/skill_min_monitor.toml"), text=tmpl)
        self.assertEqual(cfg["id"], "demo-paper")
        self.assertEqual(len(cfg["markers"]), 1)

    def test_lists_three_column_storage_table(self):
        lists = (ROOT / "skills" / "lab-experiments" / "lists.md").read_text(encoding="utf-8")
        self.assertIn("$LABMON_PUBLIC/{datasets,weights,envs}", lists)
        m = re.search(r"^\|\s*Category\s*\|(.+)$", lists, flags=re.M)
        self.assertIsNotNone(m, "lists.md 缺少存储盘对照表")
        cols = [c.strip() for c in m.group(1).strip().strip("|").split("|")]
        self.assertEqual(len(cols), 3, f"lists.md 存储盘对照表应为 3 列，实际 {len(cols)} 列：{cols}")
        self.assertTrue(any("Shared Drive" in c for c in cols))
        self.assertTrue(any("Local disk" in c for c in cols))
        self.assertTrue(any("Temp disk" in c for c in cols))

    def test_alerts_aligned_with_u8_and_s7_s8(self):
        alerts = (ROOT / "skills" / "lab-experiments" / "alerts.md").read_text(encoding="utf-8")
        for key in ("host_down:", "host_expiring:", "host_cut:", "disk_low:", "gpu_idle:"):
            self.assertIn(key, alerts, f"alerts.md 缺少统一告警键：{key}")
        self.assertIn("CU/hr", alerts)
        self.assertIn("container local disk", alerts)
        for old_key in ("ephemeral_down:", "ephemeral_ttl:", "ephemeral_disk:", "ext_lease:", "borrow_ending:", "borrow_cut:", "ext_cut:", "work_disk:"):
            self.assertNotIn(old_key, alerts, f"alerts.md 仍残留已删旧告警键：{old_key}")

    def test_colab_trimmed_and_s6_keepalive_terms_clean(self):
        colab_text = (ROOT / "skills" / "lab-experiments" / "colab.md").read_text(encoding="utf-8")
        colab_lines = colab_text.splitlines()
        self.assertLess(len(colab_lines), 130, f"colab.md 应大幅精简，当前 {len(colab_lines)} 行")
        # #821 / #842 / #1239：首次接入 Colab 一次问清（优先调用可点击选择题工具）并引导纯 Python drive-login 与空闲 15 分钟定时 labmon colab sync
        for tok in ("Ask once up front", "clickable choice tools", "drive-login", "15-minute idle timer", "labmon colab sync"):
            self.assertIn(tok, colab_text, f"colab.md 缺少 #821 关键内容：{tok}")
        # S6：检查 skills/lab-experiments/ 全文“保活”前均有限定词（GPU 空载保活 / 会话/连接保活 / 两种保活 / 仅作短 exec 保活动词说明时紧跟会话/连接保活段落）
        for p in sorted((ROOT / "skills" / "lab-experiments").glob("*.md")):
            txt = p.read_text(encoding="utf-8")
            self.assertNotRegex(txt, r"(?i)(self.managed|low.frequency) keepalive|## four (types of hosts|host types)|my account → (cli|command line)")
            self.assertNotIn("自管保活", txt, f"{p.name} 残留旧称呼“自管保活”")
            self.assertNotIn("低频保活", txt, f"{p.name} 残留模糊称呼“低频保活”")

    def test_skill_windows_ssh_tar_guidance(self):
        skill = (ROOT / "skills/lab-experiments/SKILL.md").read_text(encoding="utf-8")
        onboarding = (ROOT / "skills/lab-experiments/onboarding.md").read_text(encoding="utf-8")
        alerts = (ROOT / "skills/lab-experiments/alerts.md").read_text(encoding="utf-8")
        self.assertNotIn("to every `ssh`/`scp`", skill)
        for tok in ("macOS/Linux/WSL Linux SSH", "Windows OpenSSH", "Git Bash/MSYS2", "ControlMaster", "-o BatchMode=yes -o ConnectTimeout=10", "`-p`, not `-P`"):
            self.assertIn(tok, skill)
        for tok in (
            "macOS / Linux / WSL Linux",
            "Git Bash / MSYS2",
            "-o ControlMaster=no -o ControlPath=none -o ControlPersist=no",
            "Windows native OpenSSH",
            "PowerShell 5.1",
            "cmd.exe /d /c",
            r"C:\Windows\System32\OpenSSH\ssh.exe",
            "subprocess.Popen",
            "shlex.quote",
            "tar → scp → ssh",
            "lowercase `-p <port>`",
            '["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "gpu01"',
        ):
            self.assertIn(tok, onboarding)
        self.assertEqual(onboarding.count("-o BatchMode=yes -o ConnectTimeout=10"), 4)
        win_block = onboarding.split("**Windows native OpenSSH", 1)[1].split("**Strict exit-code checking", 1)[0]
        self.assertNotIn("ControlMaster=auto", win_block)
        for tok in ("getsockname ... Not a socket", "Failed to connect to new control master", "local ControlMaster incompatibility", "10–15 minutes"):
            self.assertIn(tok, alerts)


if __name__ == "__main__":
    unittest.main()
