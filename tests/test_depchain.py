"""下游依赖链空等的提醒（depchain.dep_chain_wakes）与给 worker 的 sched.json、份额口径单元测试。

已迁至 SmallTest + fixtures.isolated / fixtures.host_entry + subTest 表驱动。"""
from __future__ import annotations

import json
import shlex
import unittest
from unittest import mock

from labmon import __main__ as cli
from labmon.worker.common import DOMAIN_CAP
from labmon import caps as CP
from labmon import config as CF
from labmon import depchain as DC
from labmon import fleet as F
from labmon import overview as O
from labmon import projects as PJ
from labmon import queuectl
from labmon import users as U
from labmon import waits as WT
from labmon.worker.pure import merge_pool_shares, pick_share
from tests import fixtures as FX
from tests.sizes import SmallTest

HOME = "/shared/worker"
NOW = 1_700_000_000.0


def _host(
    hid: str,
    *,
    ngpus: int = 1,
    running: list[dict] | None = None,
    todo: list[dict] | None = None,
    share: dict | None = None,
    overrides: list[dict] | None = None,
    borrow_late: list[dict] | None = None,
    t: float = NOW,
    **extra,
) -> dict:
    st: dict = {
        "t": t,
        "caps": [DOMAIN_CAP],
        "external": [],
        "waiting": [dict(project=ln["project"], root=ln["root"], queue=ln["queue"], name=n, kind="queue", gpu_n=1, vram=18)
                    for ln in todo or () for n in ln["jobs"]],
        "info": {"os": "linux", "gpus": [{"i": i, "total": 24576, "uuid": f"GPU-{hid}-{i}"} for i in range(ngpus)]},
        "running": list(running or []),
        "todo": list(todo or []),
    }
    if share is not None:
        st["share"] = share
    if overrides is not None:
        st["overrides"] = overrides
    e: dict = {"id": hid, "worker_home": HOME, "label": hid, "worker_up": True, "status": st, **extra}
    if borrow_late:
        e["borrow"] = {"late": borrow_late}
    return e


def _share(use: dict, run=(), pool: str | None = None, pw: dict | None = None) -> dict:
    return {
        "wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {}, "use": use, "run": list(run),
        **({"pool": pool} if pool else {}), **({"person_weight": pw} if pw else {}),
    }


def _pair(name="train", root="/proj", queue="q.txt"):
    lane = dict(project="pa", root=root, queue=queue, held="drain", jobs=[name])
    down = dict(project="pa", root=root, queue="next.txt", jobs=["next"], deps={"next": [["pa", name]]})
    return _host("src", todo=[lane, down]), _host("dst")


def _scope(hosts):
    return [dict(id=e["id"], worker_home=HOME, ssh="test@192.0.2.1") for e in hosts]


def _wakes(hosts, pm=None):
    return DC.dep_chain_wakes(hosts, NOW, scope_hosts=_scope(hosts), pool_map=pm or {})


class DepChainWakesTest(SmallTest):
    def setUp(self):
        FX.isolated(self)

    def test_blocked_chain_skips_traversal_without_usable_host(self):
        scope, pm = self._make_scope_world({"pa": ["pool:p1"]})
        jobs = [f"j{i}" for i in range(240)]
        lane = {"project": "pa", "root": "/proj", "queue": "q.txt", "jobs": jobs,
                "deps": {cur: [["pa", prev]] for prev, cur in zip(jobs, jobs[1:])}}
        blocked = _host("srv-p1", overrides=[{"kind": "drain"}], todo=[lane])
        for case, extra in (("全局无空闲", []), ("项目无权限", [_host("srv-p2")])):
            with self.subTest(case=case), mock.patch.object(DC, "_affected_by_project", return_value={}) as walk:
                with mock.patch.object(DC, "_host_allows_project", wraps=DC._host_allows_project) as allows:
                    self.assertEqual(DC.dep_chain_wakes([blocked, *extra], NOW, scope_hosts=scope, pool_map=pm), [])
                    self.assertEqual(walk.call_count, 0)
                    self.assertEqual(allows.call_count, len(extra))

    def test_available_host_preserves_wakes_and_group_order(self):
        scope, pm = self._make_scope_world({"pa": ["pool:p1"]})
        hosts = [_host("srv-p1", todo=[
            {"project": "pa", "root": "/proj", "queue": "q.txt", "held": "drain", "jobs": ["u"]},
            {"project": "pc", "root": "/proj", "queue": "c.txt", "jobs": ["z", "a"], "deps": {"z": [["pa", "u"]]}},
            {"project": "pb", "root": "/proj", "queue": "b.txt", "jobs": ["b"], "deps": {"b": [["pa", "u"]]}},
        ]), _host("srv-p1b", ngpus=2)]
        expected = [{
            "key": f"dep_blocked:{proj}:srv-p1:u", "projects": [proj],
            "msg": ("下游依赖链空等：上游任务 u 因车道 drain 中滞留未跑，"
                    f"导致本项目 {count} 个下游任务（{names}）空等。请联系上游项目处理。"),
        } for proj, count, names in [("pb", 1, "b"), ("pc", 2, "a、z")]]
        self.assertEqual(DC.dep_chain_wakes(hosts, NOW, scope_hosts=scope, pool_map=pm), expected)

    def test_dep_chain_wakes_detects_blocked_upstream_and_respects_free_capacity(self):
        """上游卡在受阻借用机/掉线致下游空等且有空位时生成 dep_blocked wake；无空位或纯串行不误报。"""
        hb_stuck = _host("B", todo=[{"project": "pa", "root": "/proj", "queue": "up.txt", "jobs": ["u1"]}])
        hb_stuck["status"]["guest"] = {"stuck": True, "block": "借来的主机：内存超预留，暂不放行", "stuck_gpus": [], "stuck_since": NOW - 700}
        hb_stuck["status"]["plan"] = {"lanes": [{"kind": "queue", "root": "/proj", "queue": "up.txt", "project": "pa", "jobs": [], "stuck": "借来的主机：内存超预留，暂不放行", "stuck_dep": None}]}
        hc_down = _host("A", ngpus=1, running=[{"name": "busy0", "gpus": ["GPU-A-0"]}], todo=[{
            "project": "pa", "root": "/proj", "queue": "down.txt",
            "jobs": [f"s{i}" for i in range(1, 31)], "deps": {"s1": [["pa", "u1"]]},
        }])
        hc_free = _host("C", ngpus=2, running=[])

        self.assertEqual(_wakes([hb_stuck, hc_down]), [])
        wakes = _wakes([hb_stuck, hc_down, hc_free])
        self.assertEqual(len(wakes), 1)
        self.assertEqual((wakes[0]["key"], wakes[0]["projects"]), ("dep_blocked:pa:B:u1", ["pa"]))
        self.assertIn("30 个下游任务", wakes[0]["msg"])
        self.assertIn("C", wakes[0]["msg"])

        tmp = FX.mkdtemp(self, prefix="labmon-dc-")
        ov = tmp / "snapshot.json"
        ov.write_text(json.dumps({"wake": wakes}), encoding="utf-8")
        self.assertIn("dep_blocked:pa:B:u1", WT._wakes("pa", {"A"}, overview=ov))
        self.assertNotIn("dep_blocked:pa:B:u1", WT._wakes("pb", {"A"}, overview=ov))

        hb_down = _host("B", todo=[{"project": "pa", "root": "/proj", "queue": "up.txt", "jobs": ["u1"]}], health={"state": "down", "since": NOW - 600})
        wakes_down = _wakes([hb_down, hc_down, hc_free])
        self.assertEqual(len(wakes_down), 1)
        self.assertIn("主机掉线", wakes_down[0]["msg"])

        hb_serial = _host("B", todo=[{"project": "pa", "root": "/proj", "queue": "up.txt", "jobs": ["u1", "u2", "u3"]}])
        hb_serial["status"]["guest"] = {"stuck": True, "block": "借来的主机：内存超预留，暂不放行"}
        self.assertEqual(_wakes([hb_serial, hc_free]), [])

    def test_dep_chain_wakes_exclusive_pool_uses_pool_entry(self):
        """独占池按本轮配置选入口，不采信快照残留池标记。"""
        src, dst = _pair()
        pm = {"demo": dict(id="demo", hosts=["dst"], active_hosts=["dst"], exclusive=True, worker_home=HOME)}
        for extra in ({}, dict(pool_id="demo", pool_exclusive=True)):
            with self.subTest(extra=extra):
                msg = _wakes([src, dict(dst, **extra)], pm)[0]["msg"]
                self.assertIn("labmon queue new pool:demo ", msg)
                self.assertIn("--to pool:demo:migrate.txt", msg)
                self.assertNotIn("labmon worker add", msg)

    def _make_scope_world(self, projs: dict[str, list[str]]) -> tuple[list[dict], dict]:
        tmp = FX.isolated(self)
        wh = (tmp / "home").as_posix()
        (tmp / "hosts.toml").write_text(
            '[pools.p1]\nhosts = ["srv-p1", "srv-p1b"]\nexclusive = true\n'
            '[pools.p2]\nhosts = ["srv-p2"]\nexclusive = true\n'
            f'[[hosts]]\nid = "srv-p1"\nssh = "root@192.0.2.21"\nworker_home = "{wh}"\n'
            f'[[hosts]]\nid = "srv-p1b"\nssh = "root@192.0.2.22"\nworker_home = "{wh}"\n'
            f'[[hosts]]\nid = "srv-p2"\nssh = "root@192.0.2.23"\nworker_home = "{wh}"\n'
            f'[[hosts]]\nid = "srv-pub"\nssh = "root@192.0.2.24"\nworker_home = "{wh}"\n',
            encoding="utf-8",
        )
        for pid, compute in projs.items():
            PJ.put_config(pid, f'id = "{pid}"\ntitle = "{pid}"\n', ops=True)
            PJ.set_compute(pid, compute, by="admin")
        pm = {
            "p1": {"id": "p1", "host_id": "pool:p1", "label": "P1", "hosts": ["srv-p1", "srv-p1b"], "active_hosts": ["srv-p1", "srv-p1b"], "exclusive": True},
            "p2": {"id": "p2", "host_id": "pool:p2", "label": "P2", "hosts": ["srv-p2"], "active_hosts": ["srv-p2"], "exclusive": True},
        }
        return [dict(id=h, worker_home=HOME) for h in ("srv-p1", "srv-p1b", "srv-p2", "srv-pub")], pm

    def test_dep_chain_wakes_respects_compute_scope(self):
        """同项目与跨项目算力范围过滤：仅按待迁移上游项目权限筛选解堵目标，告警仍按下游项目组织。"""
        cases = [
            ("same_proj", {"proj-x": ["pool:p1"]}, "proj-x", "proj-x", ["srv-pub", "srv-p2"]),
            ("cross_proj_up_scope", {"proj-up": ["pool:p1"], "proj-dn": ["pool:p2"]}, "proj-up", "proj-dn", ["srv-p2"]),
        ]
        for label, projs, up_proj, dn_proj, denied_ids in cases:
            with self.subTest(case=label):
                scope_hosts, pm = self._make_scope_world(projs)
                h_down = _host("srv-p1", worker_up=False, health={"state": "down"},
                               todo=[{"project": up_proj, "root": "/proj", "queue": "q1.txt", "jobs": ["up1"], "deps": {}}])
                h_wait = _host("srv-wait", running=[{"name": "busy", "gpus": ["GPU-srv-wait-0"]}],
                               todo=[{"project": dn_proj, "root": "/proj", "queue": "q2.txt", "jobs": ["dn1"], "deps": {"dn1": [[up_proj, "up1"]]}}])
                h_pub = _host("srv-pub")
                h_p2 = _host("srv-p2", pool_id="p2", pool_exclusive=True)
                h_p1b = _host("srv-p1b", pool_id="p1", pool_exclusive=True)

                self.assertEqual(DC.dep_chain_wakes([h_down, h_wait, h_pub, h_p2], NOW, scope_hosts=scope_hosts, pool_map=pm), [])
                wakes_ok = DC.dep_chain_wakes([h_down, h_wait, h_pub, h_p2, h_p1b], NOW, scope_hosts=scope_hosts, pool_map=pm)
                self.assertEqual(len(wakes_ok), 1)
                self.assertEqual((wakes_ok[0]["projects"], wakes_ok[0]["key"]), ([dn_proj], f"dep_blocked:{dn_proj}:srv-p1:up1"))
                if up_proj == dn_proj:
                    self.assertIn("srv-p1b", wakes_ok[0]["msg"])
                    self.assertIn(f"--project {up_proj}", wakes_ok[0]["msg"])
                else:
                    for private in ("srv-p1b", "/proj", "labmon queue", "--project"):
                        self.assertNotIn(private, wakes_ok[0]["msg"])
                for bad in denied_ids:
                    self.assertNotIn(bad, wakes_ok[0]["msg"])


class MigrationTest(SmallTest):
    def setUp(self):
        FX.isolated(self)
        self.src, self.dst = _pair()
        self.row = self.src["status"]["waiting"][0]
        self.st = self.dst["status"]

    def wakes(self):
        return _wakes([self.src, self.dst])

    def test_memory(self):
        """18 GiB 任务逐卡预留 1 GiB，只认可放显存。"""
        gpu = self.st["info"]["gpus"][0]
        for total, room, ok in ((8192, None, False), (24576, 8192, False), (None, None, False),
                                (24576, 19455, False), (24576, 19456, True)):
            with self.subTest(total=total, room=room):
                gpu["total"] = total
                self.st["room"] = {} if room is None else {"gpus": {gpu["uuid"]: room}}
                self.assertEqual(bool(self.wakes()), ok)

    def test_per_job(self):
        lane, down = self.src["status"]["todo"]
        lane["jobs"].append("small")
        down["deps"]["next"].append(["pa", "small"])
        self.src["status"]["waiting"].append(dict(self.row, name="small", vram=6))
        self.st["info"]["gpus"][0]["total"] = 8192
        self.assertEqual([w["key"] for w in self.wakes()], ["dep_blocked:pa:src:small"])

    def test_multi_card(self):
        self.row["gpu_n"] = 2
        self.assertEqual(_wakes([self.src, self.dst, _host("other")]), [])
        host = _host("large", ngpus=4)
        st = host["status"]
        st["info"]["gpus"][0]["total"] = 8192
        st["running"] = [dict(name="busy", gpus=["GPU-large-1"])]
        msg = _wakes([self.src, self.dst, host])[0]["msg"]
        self.assertIn("large（空 2 卡）", msg)
        self.assertNotIn("dst", msg)
        st["room"] = {"owner": ["GPU-large-2"]}
        self.assertEqual(_wakes([self.src, host]), [])

    def test_cpu_and_exclusive(self):
        cpu = _host("cpu", ngpus=0)
        self.assertFalse(_wakes([self.src, cpu]))
        self.st["running"] = [dict(name="busy", gpus=[])]
        self.assertTrue(self.wakes())
        self.row.update(excl="host")
        self.assertFalse(self.wakes())
        self.st["running"] = []
        self.assertTrue(self.wakes())
        self.row.update(gpu_n=0, kind="queue", vram=None)
        self.assertIn("cpu（空闲）", _wakes([self.src, cpu])[0]["msg"])
        cpu["status"]["running"] = [dict(name="busy", gpus=[])]
        self.assertFalse(_wakes([self.src, cpu]))
        self.st["room"] = {"unacct": ["GPU-dst-0"]}
        self.assertFalse(self.wakes())

    def test_specs(self):
        lane = self.src["status"]["todo"][0]
        st = self.src["status"]
        for change in (dict(root="/else"), dict(queue="else.txt"), dict(project="pb"),
                       dict(gpu_n=None), dict(vram=None), dict(miss=True)):
            with self.subTest(change=change):
                st["waiting"] = [dict(self.row, **change)]
                self.assertFalse(self.wakes())
        st["waiting"] = []
        self.assertFalse(self.wakes())
        lane["requirements"] = {"train": [1, 18]}
        self.assertTrue(self.wakes())
        st["waiting"] = [dict(self.row, miss=True)]
        self.assertFalse(self.wakes())
        st["waiting"] = [dict(self.row, vram=32)]
        self.assertFalse(self.wakes())
        st["waiting"] = [dict(self.row, vram=None, est={"vram": 32})]
        self.assertFalse(self.wakes())

    def test_host_state(self):
        for change in (dict(error="断开"), dict(status_error="读失败"), dict(worker_up=False), dict(stale=True),
                       dict(age=99999), dict(lan_off=True), dict(stopped=True), dict(op_kind="stop"),
                       dict(health={"state": "suspect"}), dict(health={"state": "down"}), dict(returned=True),
                       dict(maintenance={"state": "draining"}), dict(maintenance={"state": "repair"}),
                       dict(borrow={"returning": True}), dict(borrow={"back": True}), dict(drain=True), dict(ephemeral=True)):
            with self.subTest(change=change):
                self.assertFalse(_wakes([self.src, dict(self.dst, **change)]))
        self.dst["maintenance"] = {"state": "idle"}
        self.assertTrue(self.wakes())

    def test_admission(self):
        for change in (dict(disk_gate={"on": True}), dict(waiting=[{"pos": {"barrier": True}}]),
                       dict(guest={"block": "暂停"}), dict(guest={"stuck": True}), dict(gpu_procs_ok=False),
                       dict(overrides=[dict(kind="pause", target="pa")]), dict(overrides=[dict(kind="drain")]),
                       dict(overrides=[dict(kind="target_pause", claim_only="domain", allow_projects=[])]), dict(caps=[])):
            with self.subTest(change=change):
                self.assertFalse(_wakes([self.src, dict(self.dst, status=dict(self.st, **change))]))
        with mock.patch.object(CP, "supports", return_value=(False, "不支持清单")):
            self.assertFalse(self.wakes())
        for change in (dict(gpus_stale=True), dict(gpu_error="采样失败"), dict(gpu_blocked=True)):
            with self.subTest(change=change):
                st = dict(self.st, info=dict(self.st["info"], **change))
                self.assertFalse(_wakes([self.src, dict(self.dst, status=st)]))

    def test_runtime_and_disk(self):
        info = self.st["info"]
        for os_name in ("windows", "darwin", None):
            with self.subTest(os=os_name):
                info["os"] = os_name
                self.assertFalse(self.wakes())
        info["os"] = "linux"
        info["gpus"][0]["backend"] = "mps"
        self.assertFalse(self.wakes())
        info["gpus"][0].pop("backend")
        for change in (dict(worker_home=None), dict(worker_home="/else"), dict(standalone=True),
                       dict(storage_id="other", read_storage=["main"])):
            with self.subTest(change=change):
                self.assertFalse(_wakes([self.src, dict(self.dst, **change)]))
        self.src["standalone"] = self.dst["standalone"] = True
        self.assertFalse(self.wakes())

    def test_source_and_target_permissions(self):
        self.src["status"]["overrides"] = [dict(kind="pause", target="pa")]
        self.assertFalse(self.wakes())
        self.src["status"].pop("overrides")
        self.src["status"]["info"].pop("os")
        self.assertFalse(self.wakes())
        self.src["status"]["info"]["os"] = "linux"
        hosts = [self.src, self.dst]
        cfg = _scope(hosts)
        with mock.patch.object(CF, "active_hosts", return_value=cfg[:1]), mock.patch.object(CF, "pools", return_value={}):
            self.assertFalse(DC.dep_chain_wakes(hosts, NOW))
        for e, h in zip(hosts, cfg):
            e["storage_id"] = h["storage_id"] = "main"
        self.assertTrue(DC.dep_chain_wakes(hosts, NOW, scope_hosts=cfg, pool_map={}))
        for item in (self.dst, cfg[1]):
            item.update(storage_id="other", read_storage=["main"])
        self.assertFalse(DC.dep_chain_wakes(hosts, NOW, scope_hosts=cfg, pool_map={}))

    def test_scope(self):
        hosts = [self.src, self.dst]
        src, dst = _scope(hosts)
        actor = U.Ident("member", "user", frozenset({"read"}), "session", "")
        with mock.patch.object(PJ, "_scope_actor", return_value=actor):
            for cfg in ([], [dict(dst, standalone=True, owner="other")], [dict(dst, users=["other"])],
                        [dict(dst, users=[])], [dict(dst, users=["member"], returned=True)],
                        [dict(dst, users=["member"], borrow={"for": ["pb"]})]):
                with self.subTest(cfg=cfg):
                    self.assertFalse(DC.dep_chain_wakes(hosts, NOW, scope_hosts=[src, *cfg], pool_map={}))
            self.assertTrue(DC.dep_chain_wakes(hosts, NOW, scope_hosts=[src, dict(dst, users=["member"])], pool_map={}))

    def test_domain_registration(self):
        hosts = [self.src, self.dst]
        regs = [dict(host="domain", home="/else", queues=[dict(project="pa")])]
        self.assertFalse(DC.dep_chain_wakes(hosts, NOW, scope_hosts=_scope(hosts), pool_map={}, regs=regs))

    def test_pool_only(self):
        pm = {"blue": dict(id="blue", hosts=["dst"], active_hosts=["dst"], exclusive=False, worker_home=HOME)}
        with mock.patch.object(PJ, "compute", return_value=["pool:blue"]):
            self.assertIn("queue new pool:blue ", _wakes([self.src, self.dst], pm)[0]["msg"])
            self.st["overrides"] = [dict(kind="target_pause", claim_only="blue", allow_projects=[])]
            self.assertFalse(_wakes([self.src, self.dst], pm))

    def test_joint_entry(self):
        from labmon.worker.pure import JOINT_CAP
        PJ.put_config("pa", 'id = "pa"\ntitle = "pa"\n', ops=True)
        hosts = [self.src, self.dst, _host("other")]
        pm = {p: dict(id=p, hosts=[h], active_hosts=[h], exclusive=True, worker_home=HOME)
              for p, h in (("blue", "dst"), ("red", "other"))}
        self.assertFalse(_wakes(hosts, pm))
        for host in hosts[1:]:
            host["status"]["caps"].append(JOINT_CAP)
        msg = _wakes(hosts, pm)[0]["msg"]
        self.assertIn("queue new pool:blue ", msg)
        self.assertIn("--to domain:migrate.txt", msg)

    def test_commands(self):
        src, dst = _pair("a 'b'", "/data/test dir", "my list.txt")
        bad = _host("bad", ngpus=0)
        msg = _wakes([src, bad, dst])[0]["msg"]
        self.assertNotIn("bad", msg)
        parser = cli._queue_parser()
        new, move = [parser.parse_args(shlex.split(line)[2:]) for line in msg.splitlines()[1:]]
        self.assertEqual(queuectl.validate_new_queue_name(new.jobs), "migrate.txt")
        self.assertEqual((new.sub, new.project, new.env_from, new.root), ("new", "pa", "src:my list.txt", "/data/test dir"))
        self.assertEqual((move.sub, move.project, move.src, move.dst, move.job_names),
                         ("move", "pa", new.env_from, "domain:migrate.txt", ["a 'b'"]))
        self.assertEqual((move.from_root, move.to_root), (new.root, new.root))

    def test_real_entries(self):
        """真实采集和标注链路中，8 GiB 不提示，24 GiB 可认领。"""
        hosts = [self.src, self.dst]
        cfg = _scope(hosts)
        for total, eligible in ((8192, False), (24576, True)):
            with self.subTest(total=total):
                self.st["info"]["gpus"][0]["total"] = total
                entries = []
                for h, raw in zip(cfg, hosts):
                    h.update(ssh="test@192.0.2.1", label=h["id"])
                    entry = FX.host_entry(h, raw["status"], now=NOW, pool_map={})
                    O._annotate(entry, h, [], {}, {}, NOW)
                    entries.append(entry)
                self.assertEqual(bool(DC.dep_chain_wakes(entries, NOW, scope_hosts=cfg, pool_map={})), eligible)


class ToWorkerPoolTest(SmallTest):
    def test_to_worker_emits_pool_id_only_for_pool_hosts(self):
        """overview._to_worker 仅对池内常驻主机下发 sched.json.pool，池外/借用/standalone/member_auto 均不下发。"""
        pm = {"a100": {"id": "a100", "label": "A100", "hosts": ["p1"], "active_hosts": ["p1"], "exclusive": True, "member_weights": {}}}
        with mock.patch.object(O, "user_hosts", return_value=[]):
            _, for_host = O._to_worker([], NOW, {"pool": "stale"}, pool_map=pm)
        cases = [
            ("pool_member", {"id": "p1"}, "a100"),
            ("external", {"id": "ext1"}, None),
            ("borrowed", {"id": "b1", "borrow": {"for": ["pa"]}}, None),
            ("standalone", {"id": "p1", "standalone": True}, None),
            ("member_auto", {"id": "p1", "member_auto": True}, None),
        ]
        for label, host_cfg, expected_pool in cases:
            with self.subTest(case=label):
                sc = for_host(host_cfg)["sched.json"]
                if expected_pool is None:
                    self.assertNotIn("pool", sc)
                else:
                    self.assertEqual(sc.get("pool"), expected_pool)


class PoolShareScopeTest(SmallTest):
    """池口径与整盘口径份额归并、pick_share 与 sched_view / _clean_sched 对齐测试。"""

    def setUp(self):
        self.hosts = [
            _host("p1", share=_share({"pb": 2.0}, pool="a100"), t=NOW - 30, pool_id="a100"),
            _host("p2", share=_share({"pb": 2.1}, pool="a100"), t=NOW - 20, pool_id="a100"),
            _host("x1", share=_share({"pa": 9.0, "pb": 2.1}), t=NOW),
        ]
        self.pm = {"a100": {"id": "a100", "label": "A100", "hosts": ["p1", "p2"], "active_hosts": ["p1", "p2"], "exclusive": False, "member_weights": {}}}

    def test_pick_share(self):
        sts = [h["status"] for h in self.hosts]
        self.assertEqual(pick_share(sts, "a100")["use"], {"pb": 2.1})
        self.assertEqual(pick_share(sts, None)["use"], {"pa": 9.0, "pb": 2.1})
        self.assertEqual(pick_share(sts, "*")["use"], {"pb": 2.1})
        self.assertEqual(pick_share(sts[2:], "a100")["use"], {"pa": 9.0, "pb": 2.1})
        self.assertEqual(pick_share([None, {"t": 1}], "*"), {})

    def test_sched_view_scope(self):
        v = O.sched_view(self.hosts, [{"id": "pa"}, {"id": "pb"}], NOW, {"weight": {}}, {"pa": None, "pb": None}, pool_map=self.pm, fcfg={})
        self.assertIs(v["pool_only"], True)
        self.assertEqual({p["id"]: p["use"] for p in v["projects"]}, {"pa": 0.0, "pb": 2.1})
        v2 = O.sched_view(self.hosts[2:], [{"id": "pa"}], NOW, {"weight": {}}, {"pa": None}, pool_map={}, fcfg={})
        self.assertIs(v2["pool_only"], False)

    def _build_multi_pool_entries(self):
        tmp = FX.isolated(self)
        (tmp / "hosts.toml").write_text(
            '[[hosts]]\nid = "p1"\nssh = "root@198.51.100.1"\nworker_home = "/data/lab/labmon"\n\n'
            '[[hosts]]\nid = "p2"\nssh = "root@198.51.100.2"\nworker_home = "/data/lab/labmon"\n\n'
            '[[hosts]]\nid = "p3"\nssh = "root@198.51.100.3"\nworker_home = "/data/lab/labmon"\n\n'
            '[[hosts]]\nid = "x1"\nssh = "root@198.51.100.4"\nworker_home = "/data/lab/labmon"\n'
            'borrow = { from = "CAROL", until = "2099-01-01 00:00", for = ["pc"] }\n\n'
            '[[hosts]]\nid = "priv1"\nssh = "u@203.0.113.9"\nstandalone = true\nowner = "alice"\n'
            'data_root = "/srv/alice"\nworker_home = "/srv/alice/.labmon"\n\n'
            '[pools.a100]\nhosts = ["p1", "p2"]\nmembers = ["alice", "bob"]\nmember_weights = { alice = 3 }\n\n'
            '[pools.h100]\nhosts = ["p3"]\nmembers = ["alice", "bob"]\nmember_weights = { alice = 1.5 }\n',
            encoding="utf-8",
        )
        pm = CF.pools()
        cfg_hosts = {h["id"]: h for h in CF.user_hosts()}
        pk_a = F.share_key("ALICE")
        gpus = lambda hid, n: [{"i": i, "uuid": f"GPU-{hid}-{i}"} for i in range(n)]  # noqa: E731
        raw = {
            "p1": {"t": NOW - 30, "info": {"gpus": gpus("p1", 4)}, "running": [{"project": "pa", "name": "j1"}], "waiting": [], "queues": [],
                   "plan": {"lanes": [{"project": "pa", "jobs": [{"run": False}]}]}, "share": _share({"pa": 4.0}, [("pa", 1.0)], "a100", {pk_a: 3.0})},
            "p2": {"t": NOW - 20, "info": {"gpus": gpus("p2", 4)}, "running": [{"project": "pa", "name": "j1b"}], "waiting": [], "queues": [],
                   "plan": {"lanes": []}, "share": _share({"pa": 4.5}, [("pa", 1.0)], "a100", {pk_a: 3.0})},
            "p3": {"t": NOW - 10, "info": {"gpus": gpus("p3", 2)}, "running": [{"project": "pb", "name": "j2r"}],
                   "waiting": [{"project": "pb", "name": "j2", "pos": {"n": 1}}], "queues": [], "plan": {"lanes": []},
                   "share": _share({"pb": 3.5}, [("pb", 2.0)], "h100", {pk_a: 1.5})},
            "x1": {"t": NOW, "info": {"gpus": gpus("x1", 4)}, "running": [{"project": "pc", "name": "jcr"}],
                   "waiting": [{"project": "pc", "name": "jc", "pos": {"n": 1}}], "queues": [],
                   "plan": {"lanes": [{"project": "pc", "jobs": [{"run": False}, {"run": False}]}]},
                   "share": _share({"pa": 9.0, "pb": 3.5, "pc": 8.0}, [("pc", 4.0)])},
            "priv1": {"t": NOW, "info": {"gpus": gpus("priv1", 2)}, "running": [{"project": "pa", "name": "jp"}], "waiting": [], "queues": [],
                      "plan": {"lanes": []}, "share": _share({"pa": 1.0}, [("pa", 2.0)])},
        }
        entries = [FX.host_entry(cfg_hosts[hid], raw[hid], now=NOW, pool_map=pm) for hid in ("p1", "p2", "p3", "x1", "priv1")]
        return pm, cfg_hosts, entries, pk_a

    def test_multi_pool_sched_view_and_clean_sched_alignment(self):
        """真实 hosts.toml + _host_entry 构造多算力池快照：配置/快照分类等价，sched_view 与 _clean_sched 口径严格对齐。"""
        pm, cfg_hosts, entries, pk_a = self._build_multi_pool_entries()
        for e in entries:
            self.assertEqual(CP.host_caps(cfg_hosts[e["id"]], pool_map=pm), CP.caps_of_entry(e))

        merged, pids, by_pool = merge_pool_shares([e["status"] for e in entries[:4]])
        self.assertEqual((pids, set(by_pool), merged["use"]), (["a100", "h100"], {"a100", "h100"}, {"pa": 4.5, "pb": 3.5}))

        with mock.patch.object(F, "pool_person_weights", side_effect=lambda mw, *a, **kw: {pk_a: float(mw["alice"])} if "alice" in mw else {}):
            sv = O.sched_view(entries, [{"id": "pa"}, {"id": "pb"}, {"id": "pc"}], NOW, {"weight": {}},
                              {"pa": "ALICE", "pb": "BOB", "pc": "CAROL"}, pool_map=pm, fcfg={})
        self.assertIs(sv["pool_only"], True)
        self.assertEqual(sv["use_sum"], 8.0)
        sp = {p["id"]: p for p in sv["projects"]}
        self.assertEqual((sp["pa"]["use"], sp["pa"]["cards"], sp["pa"]["queued"], sp["pa"]["pw"]), (4.5, 2.0, 1, 2.7))
        self.assertEqual((sp["pb"]["use"], sp["pb"]["cards"], sp["pb"]["waiting"], sp["pb"]["pw"]), (3.5, 2.0, 1, 1))
        self.assertEqual((sp["pc"]["use"], sp["pc"]["cards"], sp["pc"]["queued"], sp["pc"]["waiting"]), (0.0, 0.0, 0, 0))

        who_bob = U.Ident("bob", "user", frozenset({"read"}), "session", "k")
        bob_sc = U.view(who_bob, {"generated": NOW, "hosts": [], "projects": [], "sched": sv}, U.Access(projects={"pb"}, allowed=set(), hosts=set()))["sched"]
        self.assertEqual((bob_sc["people_n"], bob_sc["people_w"], bob_sc["cpeople_n"], bob_sc["cpeople_w"]), (2, 3.7, 2, 3.7))
        self.assertEqual([p["id"] for p in bob_sc["projects"]], ["pb"])

        adm_sc = U._clean_sched(sv, {"pb"}, keep_others=True, detail_hosts={"p1", "p2", "p3", "x1"},
                                snap={"generated": NOW, "hosts": entries, "projects": [], "sched": sv})
        adm_sp = {p["id"]: p for p in adm_sc["projects"]}
        self.assertEqual((adm_sp["pa"]["cards"], adm_sc["people_n"], adm_sc["people_w"], adm_sc["cpeople_n"], adm_sc["cpeople_w"]), (2.0, 2, 3.7, 2, 3.7))


if __name__ == "__main__":
    unittest.main()
