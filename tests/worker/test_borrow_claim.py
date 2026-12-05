"""借来的主机从算力池的共享清单逐行认领（#671 PR1）：同一共享盘上，池内成员 t、o 与借来的主机 b 都从同一条共享清单在清单锁里认领。
b 只领借用项目（sched.json 的 claim）的行，par=N 是全部消费者合计，约定前跑不完的不领；来源撤了（借用进入归还阶段）就不再领，
在跑的照常跑完、在锁里收尾，剩下的由池接着领；不再出池与借来主机之间的挪法。"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fixtures import dead_pid, gate, release  # noqa: E402
from helpers import UnitBase  # noqa: E402

POOL = {"claim": [{"pool": "a100", "projects": None}], "pool": "a100"}


class BorrowClaimTest(UnitBase):

    def setUp(self):
        super().setUp()
        self.o = self.hosts.worker("o")
        self.b = self.hosts.worker("b")
        for w in (self.w, self.o):
            Path(w.p.sched).write_text(json.dumps(POOL))
        self.lend(["pa"])
        Path(self.b.p.overrides).write_text(json.dumps([{"kind": "guest", "target": "pa"}]))   # 借给 pa（看板下的 guest 指令）

    def lend(self, projects):
        """看板给 b 写的 sched.json：从池 a100 的共享清单只领这些项目的行（pool.claim_sources）；None 是来源撤了（归还阶段）。"""
        Path(self.b.p.sched).write_text(json.dumps({"claim": [{"pool": "a100", "projects": projects}] if projects is not None else []}))

    def shared(self, name, project, lines, par=None, stop=None):
        q, = self.hosts.queues({name: (["# labmon: par=%d" % par] if par else []) + lines}, project)
        d = self.hosts.home / "hosts" / "pool:a100" / "shared"
        d.mkdir(parents=True, exist_ok=True)
        reg = {"root": q["root"], "jobs": "jobs/q.txt", "project": project, **({"stop": stop} if stop else {})}
        (d / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(json.dumps(reg))
        os.makedirs(q["state"], exist_ok=True)
        return q

    def tick(self, w):
        w.peer_t = 0
        w.tick(w.registry(), True)
        return json.loads(Path(w.p.status).read_text())

    def cur(self, q):
        f = Path(q["state"], "current")
        return sorted(l.split()[0] + " " + " ".join(l.split()[4:]) for l in f.read_text().splitlines()) if f.exists() else []

    def wait_exit(self, w, name):
        """等 w 上在跑的 name 进程退出（满载机器上 true 也要几百毫秒）。"""
        j = next(j for j in w.running.values() if j["name"] == name)
        for _ in range(400):
            if j["pid"] and not w.alive_job(j):
                return
            time.sleep(0.05)
        self.fail("%s 没退出" % name)

    def names(self, w):
        return sorted(j["name"] for j in w.running.values())

    def test_borrowed_claims_only_lent_projects_and_par_is_shared(self):
        # 本单场景：池与借来主机同用一条共享清单。改前借来的主机不领（shared_pool 对借来的为 None），只能靠挪法建议把行挪过去、再挪回来
        g = gate(self.d)
        qa = self.shared("sa", "pa", ["a%d|%s   # gpus=0" % (i, g) for i in range(1, 5)], par=3)
        self.shared("sb", "pb", ["b1|%s   # gpus=0" % g])
        self.tick(self.w)
        self.assertEqual(self.names(self.w), ["a1", "a2", "a3", "b1"])                 # 池成员领满 par=3
        sb = self.tick(self.b)
        self.assertEqual(self.b.running, {})                                           # 全部消费者合计 par=3 已满；pb 没借给它
        self.assertEqual([x["project"] for x in sb["shared_lists"]], ["pa"])
        self.assertEqual((sb["shared_pools"], "shq2" in sb["caps"]), (["a100"], True))
        self.assertEqual(sb["waiting"], [])                                             # 别处领着、本机领不到不是受阻（#635）
        Path(qa["jobs_path"]).write_text(Path(qa["jobs_path"]).read_text().replace("par=3", "par=4"))
        sb = self.tick(self.b)
        self.assertEqual(self.names(self.b), ["a4"])                                    # 提了 par：借来的主机领下一行
        self.assertEqual(self.cur(qa), ["a1 t a1", "a2 t a1", "a3 t a1", "a4 b a1"])
        self.assertFalse(any(j["host"].startswith("pool:") for o in sb.get("offers") or [] for j in o.get("jobs") or []))   # 不再出“池 → 借来主机”的挪法
        release(self.d)

    def test_deadline_borrow_blocks_rows_that_cannot_finish(self):
        # 约定归还前跑不完的不领（真放行的 deadline，同借来主机自己的清单）：短的照领
        q = self.shared("sa", "pa", ["long|true   # gpus=0 est_min=120", "short|true   # gpus=0 est_min=5"], par=2)
        Path(self.b.p.overrides).write_text(json.dumps([{"kind": "guest", "target": "pa"},
                                                        {"kind": "deadline", "target": "borrow", "at": time.time() + 1800}]))
        self.tick(self.b)
        self.assertEqual(self.names(self.b), ["short"])
        self.assertEqual([c.split()[0] for c in self.cur(q)], ["short"])               # long 留在共享清单里，池接着领
        self.tick(self.w)
        self.assertEqual(self.names(self.w), ["long"])

    def test_returning_stops_claiming_running_rows_settle_and_pool_takes_rest(self):
        g = gate(self.d)
        q = self.shared("sa", "pa", ["j1|%s   # gpus=0" % g, "j2|true   # gpus=0", "j3|true   # gpus=0"], par=2)
        self.tick(self.b)
        self.assertEqual(self.names(self.b), ["j1", "j2"])
        self.wait_exit(self.b, "j2")
        self.lend(None)                                                                 # 看板：进入归还阶段，claim 里去掉借用来源
        sb = self.tick(self.b)                                                          # j2 跑完收尾，j1 在跑；不再领 j3
        self.assertEqual(self.names(self.b), ["j1"])
        self.assertTrue(Path(q["state"], "j2.done").exists())
        self.assertEqual([(x["project"], x.get("drain")) for x in sb["shared_lists"]], [("pa", True)])
        self.assertEqual(sb["shared_pools"], ["a100"])                                  # 手上还有认领行：照旧按共享规矩收尾
        self.assertEqual(self.cur(q), ["j1 b a1"])
        st = self.tick(self.w)                                                          # 池接着领剩下的
        self.assertEqual(self.names(self.w), ["j3"])
        self.assertFalse(st["shared_lists"][0].get("drain"))
        release(self.d)
        self.wait_exit(self.b, "j1")
        sb = self.tick(self.b)
        self.assertEqual(self.b.running, {})
        self.assertTrue(Path(q["state"], "j1.done").exists())                          # 在锁里核对身份后记完成
        self.assertFalse(list(Path(q["state"]).glob("*.verify")))
        self.assertEqual(sb["shared_pools"], [])                                        # 收完就不再认这个池
        sb = self.tick(self.b)
        self.assertEqual(sb["shared_lists"], [])                                        # 收尾车道下一轮登记表里也没了

    def test_return_now_requeues_claimed_rows_without_verify(self):
        # 「现在停」：看板对在跑的项目下 pause --now，认领行按停法停下，作废重排（删 current 里那一行，用量行记 requeued），不留 .verify；池接着领
        g = gate(self.d)
        q = self.shared("sa", "pa", ["j1|%s   # gpus=0" % g], stop="term")
        self.tick(self.b)
        self.assertEqual(self.names(self.b), ["j1"])
        Path(self.b.p.overrides).write_text(json.dumps([{"kind": "guest", "target": "pa"}, {"kind": "drain"},
                                                        {"kind": "pause", "target": "pa", "now": True}]))
        self.lend(None)
        self.tick(self.b)                                                               # 发停止请求
        self.wait_exit(self.b, "j1")
        self.tick(self.b)
        self.assertEqual(self.b.running, {})
        self.assertEqual(self.cur(q), [])
        self.assertFalse(list(Path(q["state"]).glob("j1.*")))                           # 没有 .done / .failed / .verify
        rec = [json.loads(l) for l in (self.hosts.home / "hosts" / "b" / "usage.jsonl").read_text().splitlines()]
        self.assertEqual([(r["name"], r.get("requeued"), r.get("attempt")) for r in rec], [("j1", True, 1)])
        self.tick(self.w)
        self.assertEqual([(j["name"], j["attempt"]) for j in self.w.running.values()], [("j1", 2)])
        release(self.d)

    def test_orphan_claim_settled_by_pool(self):
        # 借来的主机容器换了、还了以后同一 id 换成持有人自己的 worker（看板不把它算归还）：那一格再没人管。
        # 那台的新状态写在认领之后、已不领这个池、在跑里也没有这一行：池内一台在锁里代收（没有退出码记待核验）
        q = self.shared("sa", "pa", ["j1|true   # gpus=0", "j2|true   # gpus=0"], par=2)
        t0 = self.hosts.now() - 600
        Path(q["state"], "current").write_text("j1 %d %s b a1\n" % (dead_pid(), self.m.now_str(t0)))
        self.hosts.status("b", caps=["shq1", "shq2"], shared_pools=["a100"], t=t0 + 300)   # 还在领：不动（等它收尾）
        self.tick(self.w)
        self.assertIn("j1 b a1", self.cur(q))
        self.hosts.status("b", caps=["shq1", "shq2"], shared_pools=[], t=t0 - 30)         # 状态比认领早：可能还没写到这一行，不动
        self.tick(self.w)
        self.assertIn("j1 b a1", self.cur(q))
        self.assertFalse(Path(q["state"], "j1.verify").exists())
        self.hosts.status("b", caps=["shq1", "shq2"], shared_pools=[])
        self.tick(self.w)
        self.assertNotIn("j1 b a1", self.cur(q))
        v = json.loads(Path(q["state"], "j1.verify").read_text())
        self.assertEqual((v["host"], v["attempt"]), ("b", 1))
        self.assertIn("已不再领这个池的共享清单", v["why"])

    def test_old_board_sched_without_claim(self):
        # 看板还没按新代码写 sched.json（只有 pool）：池内成员照旧领自己池的；借来的主机不领（兼容到 2026-12-18）
        Path(self.w.p.sched).write_text(json.dumps({"pool": "a100"}))
        Path(self.b.p.sched).write_text(json.dumps({"pool": "a100"}))
        self.b.ovr = [{"kind": "guest", "target": "pa"}]                                # tick 时从 overrides.json 读的
        self.assertEqual(self.w.shared_sources(), [("a100", None)])
        self.assertEqual(self.b.shared_sources(), [])
        Path(self.b.p.sched).write_text(json.dumps({"claim": [{"pool": "a100", "projects": None}]}))
        self.assertEqual(self.b.shared_sources(), [])                                  # 借来的主机只认带项目名单的来源
        with mock.patch.object(self.b, "is_standalone", return_value=True):
            self.lend(["pa"])
            self.assertEqual(self.b.shared_sources(), [])
        from labmon.worker import consumes
        self.assertTrue(consumes({"shared_pool": "a100"}, "a100"))                       # 旧 worker 的状态字段（兼容到 2026-12-18）
        self.assertEqual([consumes({"shared_pools": ["a100"]}, p) for p in ("a100", "b")], [True, False])
