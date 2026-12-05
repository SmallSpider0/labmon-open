"""算力池共享清单的积压推演（#671 PR2）：还没认领的行不再只放在积压推演机一台的卡上推，各消费者（池内成员与同共享盘借来的主机）
从本机推演里报容量摘要（shared_room，状态 shared_room），积压推演机把各台的摘要拼回快照，经准入核心 place 判放不放得下，
按“最早能放下的领下一行”用事件堆推（backlog_sched 调 pure.event_sched，Graham list scheduling）；只出展示与依赖用的时刻，不驱动挪动。
借来的主机约定归还前跑不完的行不派给它。"""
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

from fixtures import gate, release  # noqa: E402
from helpers import UnitBase  # noqa: E402

POOL = {"pool": "a100", "claim": [{"pool": "a100", "projects": None}]}
T = 1_000_000.0


def row(name, dur, ngpu=1, vram=10.0, hold=False, deps=(), cut=None, excl=None, cpus=1.0, tag=None, durk=None):
    """backlog_sched 认的一行（job_spec 的样子，资源都按清单写的提示值）。"""
    return {"name": name, "ngpu": 0 if hold else ngpu, "vram": vram, "src": "提示值", "ram": 0.0, "ram_src": "提示值", "excl": excl,
            "cpus": 0 if hold else cpus, "cpu_src": "提示值", "tag": tag, "hold": hold, "dur": dur, "durk": durk,
            "cut": dur and dur * 1.2 if cut is None else cut, "deps": list(deps), "deps_any": [], "gang": None, "cards": float(ngpu)}


def view(*cards, cpu=None, cap=None, jobs=(), cut=None, tags=None, mps=()):
    """shared_room 的摘要：cards 各是 (几分钟后空出, 显存 GiB)；cpu 为 [(几分钟后, 核)]；jobs 为 [(几分钟后跑完或 None, 独占, tag)]。"""
    m = lambda x: None if x is None else T + x * 60
    return {"cards": [[i, m(f), g * 1024, 1 if i in mps else 0] for i, (f, g) in enumerate(cards)],
            "cpu": None if cpu is None else [[m(t), c] for t, c in cpu], "cap": cap, "ng": len(cards),
            "jobs": [[m(t), e, g] for t, e, g in jobs], "tags": tags or {}, **({"cut": [m(cut[0]), cut[1]]} if cut else {})}


class BacklogSchedTest(UnitBase):
    """backlog_sched 本身：窗口（全池 par）、各台的容量摘要经准入核心 place 判、截止、依赖、几条清单共用一台、排不上的原因。"""

    def sched(self, lists, views, **kw):
        out, stuck = self.m.backlog_sched(T, [dict({"project": "pa", "par": 1, "since": T, "run": [], "hosts": sorted(views)}, **L) for L in lists], views, **kw)
        return {e["name"]: (round((e["t0"] - T) / 60), e["t1"] and round((e["t1"] - T) / 60)) for e in out}, stuck

    def test_earliest_free_host_takes_next_row(self):
        # 两台：a 的卡此刻空着，b 的 30 分钟后空出；一张 40G 的卡放一行 30G 的，par=3。最早空出的领下一行，到这一行跑完再空出来（列表调度）
        got, stuck = self.sched([{"key": "q", "par": 3, "jobs": [row("j%d" % i, 60, vram=30.0) for i in range(1, 6)]}],
                                {"a": view((0, 40)), "b": view((30, 40))})
        self.assertEqual(got, {"j1": (0, 60), "j2": (30, 90), "j3": (60, 120), "j4": (90, 150), "j5": (120, 180)})
        self.assertEqual(stuck, {})

    def test_pool_par_counts_rows_claimed_elsewhere(self):
        # 全池 par=2：别处认领着的两行（一行 40 分钟后跑完、一行不知道何时跑完）占着窗口，卡再多也只能等那一行跑完
        got, stuck = self.sched([{"key": "q", "par": 2, "jobs": [row("j3", 60), row("j4", 60)], "run": [("pa", "j1", T + 2400), ("pa", "j2", None)]}],
                                {"a": view((0, 40), (0, 40)), "b": view((0, 40), (0, 40))})
        self.assertEqual(got, {"j3": (40, 100), "j4": (100, 160)})
        got, stuck = self.sched([{"key": "q", "par": 1, "jobs": [row("j3", 60)], "run": [("pa", "j2", None)]}], {"a": view((0, 40))})
        self.assertEqual(got, {})
        self.assertIn("不知道何时跑完", stuck["q"])

    def test_cut_host_gets_only_rows_that_fit(self):
        # b 是借来的主机，约定 100 分钟后归还：60 分钟的行（截止前的准入按 72 分钟）此刻派得给它，60 分钟后它的卡再空出时就不派了；
        # 2 小时的行一开始就不派给它；a 照常（place 的截止判断，同真放行的 override_hit）
        L = {"key": "q", "par": 3, "jobs": [row("long", 120, vram=30.0), row("j1", 60, vram=30.0), row("j2", 60, vram=30.0), row("j3", 60, vram=30.0)]}
        got, _ = self.sched([L], {"a": view((0, 40)), "b": view((0, 40), cut=(100, True))})
        self.assertEqual(got, {"long": (0, 120), "j1": (0, 60), "j2": (120, 180), "j3": (180, 240)})
        got, _ = self.sched([L], {"a": view((0, 40)), "b": view((0, 40))})               # 没有截止时 b 接着领
        self.assertEqual(got, {"long": (0, 120), "j1": (0, 60), "j2": (60, 120), "j3": (120, 180)})
        L["jobs"] = [row("u", None), row("j1", 60)]                                       # 截止前没估时的不放（续租）
        got, _ = self.sched([L], {"b": view((0, 40), cut=(100, False))})
        self.assertEqual(got, {"j1": (0, 60)})

    def test_deps_and_holds(self):
        # j2 after=j1（同一条清单）：j1 排上后 j2 等它跑完；占位任务 h 不占资源，依赖满足就放行；等的跑失败了的排不上
        got, stuck = self.sched([{"key": "q", "par": 3, "jobs": [row("j1", 60, vram=30.0), row("j2", 30, vram=30.0, deps=["j1"]),
                                                                  row("h", None, hold=True, deps=["j2"]), row("j3", 30, vram=30.0)]}],
                                {"a": view((0, 40), (0, 40))})
        self.assertEqual(got, {"j1": (0, 60), "j2": (60, 90), "h": (90, 90), "j3": (60, 90)})   # 等依赖的行占着窗口（同 simulate 与认领）
        od = {}
        got, stuck = self.sched([{"key": "q", "jobs": [row("j2", 30, deps=["x"])]}], {"a": view((0, 40))}, dead={("pa", "x")}, on_dep=od)
        self.assertEqual(got, {})
        self.assertIn("j2 等的 x", stuck["q"])
        self.assertEqual(od, {"q": "j2"})

    def test_lists_share_a_host_round_robin(self):
        # 两条清单都领 a 的两张卡：同一时刻轮流各领一行（不让先等的一条领光），一条占着的卡另一条要等它跑完
        got, _ = self.sched([{"key": "q1", "par": 2, "jobs": [row("x1", 60, vram=30.0), row("x2", 60, vram=30.0)]},
                             {"key": "q2", "project": "pb", "par": 2, "since": T + 1, "jobs": [row("y1", 60, vram=30.0), row("y2", 60, vram=30.0)]}],
                            {"a": view((0, 40), (0, 40))})
        self.assertEqual(got, {"x1": (0, 60), "y1": (0, 60), "x2": (60, 120), "y2": (60, 120)})

    def test_lists_share_card_by_vram(self):
        # Codex 复审 P2：几条清单在同一张卡上的行按 place 的显存记账（card_free 扣、card_need 要）：25G 与 20G 的两行一张 40G 的卡放不下，一前一后；
        # 10G 与 20G 的放得下，一起跑
        got, _ = self.sched([{"key": "q1", "jobs": [row("a1", 60, vram=25.0)]}, {"key": "q2", "since": T + 1, "jobs": [row("b1", 60, vram=20.0)]}],
                            {"a": view((0, 40))})
        self.assertEqual(got, {"a1": (0, 60), "b1": (60, 120)})
        got, _ = self.sched([{"key": "q1", "jobs": [row("a1", 60, vram=10.0)]}, {"key": "q2", "since": T + 1, "jobs": [row("b1", 60, vram=20.0)]}],
                            {"a": view((0, 40))})
        self.assertEqual(got, {"a1": (0, 60), "b1": (0, 60)})

    def test_excl_host_row_holds_whole_host(self):
        # Codex 复审 P2：整机独占的行等这台的 labmon 任务都跑完才开跑（xhost_wait；摘要里本机 plan 的按最晚跑完的那条），
        # 跑着时这台不接别的（xhost_run），别的行去别的台
        got, _ = self.sched([{"key": "q1", "jobs": [row("x", 60, excl="host")]}, {"key": "q2", "since": T + 1, "par": 2, "jobs": [row("y1", 30), row("y2", 30)]}],
                            {"a": view((0, 40), (0, 40), jobs=[(20, None, None)])})
        self.assertEqual(got, {"y1": (0, 30), "y2": (0, 30), "x": (30, 90)})
        got, _ = self.sched([{"key": "q1", "jobs": [row("x", 60, excl="host")]}, {"key": "q2", "since": T + 1, "jobs": [row("y1", 30)]}],
                            {"a": view((0, 40), (0, 40)), "b": view((10, 40))})
        self.assertEqual(got, {"x": (0, 60), "y1": (10, 40)})                         # a 被整机独占着：y1 等 b 空出

    def test_duration_by_rows_on_card(self):
        # Codex 复审 P2：时长按开跑时同卡上的 labmon 任务数（含自己）取（dur_on，同 simulate 的 launch，#67）
        dk = lambda k: {"min": 30 * k}
        got, _ = self.sched([{"key": "q", "par": 2, "jobs": [row("s1", 30, durk=dk), row("s2", 30, durk=dk)]}], {"a": view((0, 40))})
        self.assertEqual(got, {"s1": (0, 30), "s2": (0, 60)})

    def test_mps_card_and_tag_limit(self):
        # MPS 卡上有任务时不再放（place 的 mps_busy）；tag 上限把这台本机 plan 里还没跑完的同 tag 行一起算（摘要的 jobs）
        got, _ = self.sched([{"key": "q", "par": 2, "jobs": [row("m1", 30), row("m2", 30)]}], {"a": view((0, 40), mps=(0,))})
        self.assertEqual(got, {"m1": (0, 30), "m2": (30, 60)})
        got, _ = self.sched([{"key": "q", "par": 2, "jobs": [row("t1", 30, tag="io"), row("t2", 30, tag="io")]}],
                            {"a": view((0, 40), jobs=[(20, None, "io")], tags={"io": 1})})
        self.assertEqual(got, {"t1": (20, 50), "t2": (50, 80)})

    def test_multi_gpu_row_and_unknown_duration(self):
        # 要 2 张卡的行要同一台上两张不同的卡（place 选卡）：a 只有一张、b 第二张 10 分钟后空出；时长不明的行排上后一直占着它的卡与窗口，后面的写原因
        got, stuck = self.sched([{"key": "q", "par": 2, "jobs": [row("g2", 60, ngpu=2), row("j1", 30)]}], {"a": view((0, 80)), "b": view((0, 80), (10, 80))})
        self.assertEqual(got, {"g2": (10, 70), "j1": (0, 30)})
        got, stuck = self.sched([{"key": "q", "jobs": [row("u", None), row("j1", 30)]}], {"a": view((0, 40), (0, 40))})
        self.assertEqual(got, {"u": (0, None)})
        self.assertIn("前面的 u 不知道要跑多久", stuck["q"])

    def test_excl_gpu_row_takes_whole_card(self):
        # GPU 独占的行占着整张卡：别的清单放得下两行的那张卡上，它跑着时也不给别人
        got, _ = self.sched([{"key": "q1", "jobs": [row("x", 60, excl="gpu")]}, {"key": "q2", "project": "pb", "since": T + 1, "jobs": [row("y", 30)]}],
                            {"a": view((0, 40))})
        self.assertEqual(got, {"x": (0, 60), "y": (60, 90)})

    def test_cpu_rows_follow_cpu_timeline(self):
        # 纯 CPU 的行按 CPU 记账（摘要的 cpu 时间线换进 cpu_room，place 的 cpu_free_for 扣积压排上的）：此刻空 4 核、60 分钟后空 8 核，每行 4 核
        got, _ = self.sched([{"key": "q", "par": 3, "jobs": [row("c%d" % i, 90, ngpu=0, cpus=4.0) for i in range(1, 4)]}],
                            {"a": view(cpu=[(0, 4.0), (60, 8.0)], cap=8.0)})
        self.assertEqual(got, {"c1": (0, 90), "c2": (60, 150), "c3": (90, 180)})

    def test_gang_rows_not_scheduled(self):
        # Codex 审查 P2：成组的行（交给算力池的清单本来不收 gang=）不当普通行排出时刻，占着窗口、写原因、记 on_dep
        od = {}
        got, stuck = self.sched([{"key": "q", "jobs": [dict(row("g1", 60), gang="G"), row("j2", 60)]}], {"a": view((0, 40))}, on_dep=od)
        self.assertEqual(got, {})
        self.assertIn("成组 G", stuck["q"])
        self.assertEqual(od, {"q": "g1"})

    def test_nofit_cache_key_follows_job_spec(self):
        # 交接用例 4（Codex 复审 P2）：放不下的缓存键随 job_spec 的字段自动生成，不手列。两行只差 cpu_src：写了 cpus=8 的（提示值，超过配额 4 核）
        # 永远放不下；按历史估的 8 核 place 封顶到全停时能给的 4 核，r1 跑完就放得下。改前缓存键没有 cpu_src，第三行命中第二行的失败，一直排不上
        got, stuck = self.sched([{"key": "q", "par": 3, "jobs": [row("r1", 60), row("r2", 60, cpus=8.0), dict(row("r3", 60, cpus=8.0), cpu_src="历史")]}],
                                {"a": view((0, 40), (0, 40), cpu=[(0, 4.0)], cap=4.0)})
        self.assertEqual(got, {"r1": (0, 60), "r3": (60, 120)})
        self.assertIn("还没轮到", stuck["q"])
        k = self.m.spec_key
        self.assertNotEqual(k(row("r2", 60, cpus=8.0)), k(dict(row("r3", 60, cpus=8.0), cpu_src="历史")))
        self.assertEqual(k(row("x", 60, deps=["a"], durk=len)), k(row("y", 60)))        # 身份、依赖与开跑后的时长函数不进键

    def test_pool_cands(self):
        # 积压推演机按池选（#671 PR2）：候选是读这个池全部项目的（池内成员），取它在本池各条清单（不算收尾的）里最早的 next、有没有一条报 fc；
        # 借来只领个别项目的不当候选（它读不到别的项目的清单，推不了整个池）；成员都不在时退回领着这个池的任一台
        caps = ["shq1", "shq2"]
        sl = lambda *xs: [dict(zip(("pool", "next", "fc", "drain"), x)) for x in xs]
        sts = {"m1": {"shared_pools": ["p"], "shared_scope": {"p": None}, "caps": caps, "shared_lists": sl(("p", T + 60, False, False), ("p", T + 30, False, False), ("q", T, True, False))},
               "m2": {"shared_pools": ["p"], "shared_scope": {"p": None}, "caps": caps, "shared_lists": sl(("p", None, True, False), ("p", T, False, True))},
               "b": {"shared_pools": ["p"], "shared_scope": {"p": ["pa"]}, "caps": caps, "shared_lists": sl(("p", T, False, False))},
               "old": {"shared_pools": ["p"], "shared_scope": {"p": None}, "caps": [], "shared_lists": sl(("p", T, False, False))}}
        self.assertEqual(self.m.pool_cands(sts, "p"), {"m1": (T + 30, False), "m2": (None, True)})
        self.assertEqual(self.m.pool_cands({h: sts[h] for h in ("b", "old")}, "p"), {"b": (T, False)})
        self.assertTrue(self.m.consumes(sts["b"], "p", "pa") and not self.m.consumes(sts["b"], "p", whole=True))

    def test_no_views(self):
        got, stuck = self.sched([{"key": "q", "jobs": [row("j1", 30)]}], {})
        self.assertEqual(got, {})
        self.assertIn("都没报能接多少", stuck["q"])
        got, stuck = self.sched([{"key": "q", "jobs": [row("j1", 30, vram=60.0)]}], {"a": view((0, 40))})   # 放不下：原因带上 place 的最后一次
        self.assertIn("还没轮到（最后一次：", stuck["q"])

    def test_shared_room(self):
        # 摘要：卡按本机 plan 里那张卡最后一行何时跑完与 sim_snapshot 的显存；停不了的保活的、外部占卡的、上面有不知道何时跑完的不报；
        # CPU 时间线按记账；整机独占与有上限的 tag 的行单报，其余合成一条最晚跑完的；截止照报
        cards = [{"i": i, "uuid": "G%d" % i, "total": 81920.0, "free": 81920.0, "backend": "mps" if i == 3 else None} for i in range(5)]
        S = {"cards": cards, "owner": {"G2"}, "unacct": {"G4"}, "cpu_cap": 16.0, "cpu_room": 16.0, "ngpus": 5, "tags": {"io": 2}}
        done = [{"gpus": ["G0"], "t0": T, "t1": T + 600, "cpu": 2.0}, {"gpus": ["G0"], "t0": T, "t1": T + 1200, "cpu": 2.0, "tag": "io"},
                {"gpus": ["G1"], "t0": T, "t1": None, "cpu": 4.0}, {"gpus": [], "t0": T, "t1": T + 1800, "cpu": 1.0, "excl": "host"}]
        v = self.m.shared_room(S, done, T, cut=(T + 7200, False))
        self.assertEqual(v["cards"], [[0, T + 1200, 81920, 0], [3, T, 81920, 1]])
        self.assertEqual(v["cpu"], [[T, 7.0], [T + 600, 9.0], [T + 1200, 11.0], [T + 1800, 12.0]])   # 各行跑完腾出；不知道何时跑完的 4 核一直占着
        self.assertEqual(v["jobs"], [[T + 1200, None, "io"], [T + 1800, "host", None], [None, None, None]])
        self.assertEqual((v["cap"], v["ng"], v["tags"], v["cut"]), (16.0, 5, {"io": 2}, [T + 7200, False]))
        self.assertIsNone(self.m.shared_room(dict(S, cpu_room=None), [], T)["cpu"])      # 读不到配额：不记 CPU

    def test_backlog_next(self):
        # 这台最早何时能接这条清单的下一行（状态 next）：同样经 place 判，跳过占位任务、不算依赖；放不下为 None
        q = {"key": "q", "project": "pa", "jobs": [row("h", None, hold=True), row("j1", 60, vram=30.0, deps=["x"])]}
        self.assertEqual(self.m.backlog_next(T, q, view((30, 40))), T + 1800)
        self.assertIsNone(self.m.backlog_next(T, q, view((30, 20))))
        self.assertIsNone(self.m.backlog_next(T, q, view((0, 40), cut=(60, True))))     # 截止前跑不完
        # 交接用例 2：第一行放不下不代表这台接不了这条清单，next 取各类行里最早放得下的（改前只排第一行，为 None）
        q = {"key": "q", "project": "pa", "jobs": [row("g2", 60, ngpu=2), row("long", 120), row("j1", 30)]}
        self.assertEqual(self.m.backlog_next(T, q, view((20, 40))), T + 1200)
        self.assertEqual(self.m.backlog_next(T, q, view((0, 40), cut=(100, True))), T)  # 120 分钟的行截止前跑不完，30 分钟的放得下


class EventSchedTest(UnitBase):
    """pure.event_sched：最早空出的领下一行的离散事件推进（积压推演与临时实例的并行槽位共用）。"""

    def test_slots(self):
        # 两个槽位、一个 20 分钟后空出：四行各 30 分钟，按顺序放进最早空出的槽位
        slots, out = [T, T + 1200], {}
        L = {"left": [30, 30, 30, 30]}

        def step(L, t, push):
            k = min(range(2), key=slots.__getitem__)
            if slots[k] > t:
                return False
            out[len(out)] = (round((t - T) / 60), round((t + L["left"][0] * 60 - T) / 60))
            slots[k] = t + L["left"].pop(0) * 60
            push(slots[k])
            return True
        self.m.event_sched(T, [L], step, slots)
        self.assertEqual(out, {0: (0, 30), 1: (20, 50), 2: (30, 60), 3: (50, 80)})

    def test_end_and_empty(self):
        n = []
        self.m.event_sched(T, [{"left": [1]}], lambda L, t, push: n.append(t) or False, [T + 60, T + 7200], end=T + 3600)
        self.assertEqual(n, [T, T + 60])                                                # 超过 end 的事件不再推
        self.m.event_sched(T, [{"left": []}], lambda *a: self.fail("没有要排的不调 step"), [T + 60])


class BacklogForecastTest(UnitBase):
    """真实上游：两台池成员（各一张 40G 卡）真 tick 写的状态里的 slots，积压推演机按它们推积压；再按推演的时刻推进时钟、放行任务，
    逐轮真实认领的开跑时刻与推演一致（误差在一行估时内）。改前积压推演机把积压放在自己一张卡上推，整批晚一倍。"""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, LABMON_GPUS="GPU-aaa:40960:40960", LABMON_GPU_APPS="")   # 各台一张 40G 的卡
        env.start()
        self.addCleanup(env.stop)
        self.o = self.hosts.worker("o")
        for w in (self.w, self.o):
            Path(w.p.sched).write_text(json.dumps(POOL))

    def shared(self, lines, par, name="s"):
        q, = self.hosts.queues({name: ["# labmon: par=%d" % par] + lines}, "pa")
        d = self.hosts.home / "hosts" / "pool:a100" / "shared"
        d.mkdir(parents=True, exist_ok=True)
        (d / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": "pa"}))
        os.makedirs(q["state"], exist_ok=True)
        return q

    def tick(self, w):
        w.peer_t, w.plan_key = 0, None
        w.tick(w.registry(), True)
        return json.loads(Path(w.p.status).read_text())

    def rounds(self, n=2):
        for _ in range(n):
            st = {w.host: self.tick(w) for w in (self.w, self.o)}
        return st

    def backlog(self, st):
        """积压推演机 plan 里这条共享清单还没开跑的行 {任务: 开跑距现在几分钟}。"""
        fc, = [h for h, x in st.items() if x["shared_lists"][0]["fc"]]
        now = self.hosts.now()
        return {j["name"]: round((j["t0"] - now) / 60) for ln in st[fc]["plan"]["lanes"] for j in ln["jobs"] if not j.get("run")}

    def wait_exit(self, w, name):
        j = next(j for j in w.running.values() if j["name"] == name)
        for _ in range(400):
            if not w.alive_job(j):
                return
            time.sleep(0.05)
        self.fail("%s 没退出" % name)

    def test_backlog_spreads_over_consumers_and_matches_real_claims(self):
        # 每行 30G、一张 40G 的卡一次只放得下一行：两台各领一行在跑，积压的 j3、j4 在两台上 60 分钟后一起开跑，j5、j6 120 分钟后
        # （改前积压推演机只按自己一张卡推：j3 60、j4 120、j5 180…，池的预计完工晚一倍，借来的主机与池之间因此来回挪）
        self.shared(["j%d|%s   # vram=30 est_min=60" % (i, gate(self.d, "g%d" % i)) for i in range(1, 7)], par=4)
        st = self.rounds(3)
        run = sorted((w.host, j["name"]) for w in (self.w, self.o) for j in w.running.values())
        self.assertEqual(len(run), 2, run)                                           # 显存只放得下一行：两台各一行（全池 par=4 没满）
        fc = self.backlog(st)
        left = sorted(fc)
        self.assertEqual(len(left), 4)
        self.assertEqual(sorted(fc.values()), [60, 60, 120, 120], fc)
        now = self.hosts.now()
        self.assertEqual({h: [round((c[1] - now) / 60) for c in x["shared_room"]["cards"]] for h, x in st.items()}, {"t": [60], "o": [60]})   # 各台一张卡，手上那行 60 分钟后跑完时空出
        self.assertEqual({h: round((x["shared_lists"][0]["next"] - now) / 60) for h, x in st.items()}, {"t": 60, "o": 60})
        # 按推演推进时钟、放行跑完的，逐轮看真实认领：每一行真实开跑与推演的差不到一行估时
        base, real, seen = self.hosts.now(), {}, {n for _, n in run}
        for _ in range(2):
            self.hosts.advance(60 * 60)
            for w in (self.w, self.o):
                for j in list(w.running.values()):
                    release(self.d, "g" + j["name"][1:])
                    self.wait_exit(w, j["name"])
            self.rounds(1)
            for w in (self.w, self.o):
                for j in w.running.values():
                    if j["name"] not in seen:
                        seen.add(j["name"])
                        real[j["name"]] = round((self.hosts.now() - base) / 60)
        self.assertEqual(sorted(real), left)
        for n in left:
            self.assertLessEqual(abs(real[n] - fc[n]), 60, (n, real, fc))

    def test_borrowed_cut_and_status_view(self):
        # 借来的主机 b（只领 pa，约定 100 分钟后归还）：容量摘要报 cut；积压推演机经 place 的截止判断，不把约定前跑不完的行派给它
        self.b = self.hosts.worker("b")
        Path(self.b.p.sched).write_text(json.dumps({"claim": [{"pool": "a100", "projects": ["pa"]}]}))
        at = self.hosts.now() + 100 * 60
        Path(self.b.p.overrides).write_text(json.dumps([{"kind": "guest", "target": "pa"}, {"kind": "deadline", "at": at, "target": "borrow"}]))
        self.shared(["j%d|%s   # vram=30 est_min=60" % (i, gate(self.d, "g%d" % i)) for i in range(1, 7)], par=6)
        for _ in range(3):
            st = {w.host: self.tick(w) for w in (self.w, self.o, self.b)}
        vb = st["b"]["shared_room"]
        self.assertEqual(vb["cut"], [round(at), True])
        self.assertEqual([round((c[1] - self.hosts.now()) / 60) for c in vb["cards"]], [60])   # 手上那一行 60 分钟后跑完时空出
        self.assertIsNone(st["b"]["shared_lists"][0]["next"])   # 那时再接一行约定前跑不完（60 × 余量 1.5 = 90 分钟，place 的截止判断）：不报能接
        fc = self.backlog(st)
        # 三台各跑一行；b 60 分钟后的空位再接一行约定前跑不完（截止前的准入按 60 × 余量 1.5 = 90 分钟），积压只派给池内两台
        self.assertEqual(sorted(fc.values()), [60, 60, 120], fc)

    def test_own_row_after_backlog_does_not_hold_its_slot(self):
        # Codex 审查 P2：本机普通清单的 b1 after= 共享积压的 a2，两者都要同一张卡。b1 等 a2 跑完才排，算 a2 的空位时不能把 b1 算进去，
        # 不然 a2 要等 b1、b1 又等 a2，几遍推演越推越晚（改前 6 遍后 b1 在 540 分钟、a2 在 600 分钟）
        Path(self.o.p.sched).write_text(json.dumps({}))                               # 只有 t 一台领这条共享清单
        self.shared(["a1|%s   # vram=30 est_min=60" % gate(self.d, "ga1"), "a2|true   # vram=30 est_min=60"], par=1)
        self.hosts.queues({"b": ["b1|true   # vram=30 est_min=60 after=a2"]}, "pa")
        self.hosts.register("t", "b", "pa")
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["a1"])
        pl = {j["name"]: round((j["t0"] - self.hosts.now()) / 60) for ln in st["plan"]["lanes"] for j in ln["jobs"] if not j.get("run")}
        self.assertEqual(pl, {"a2": 60, "b1": 120}, st["plan"])
        self.assertEqual([c[1] for c in st["shared_room"]["cards"]], [st["shared_lists"][0]["next"]])   # 卡在 a1 跑完时空出，不等 b1

    def solo(self, gpus=None):
        """只有 t 一台领共享清单（o 不在池里）；gpus 改这台的卡。"""
        Path(self.o.p.sched).write_text(json.dumps({}))
        if gpus:
            env = mock.patch.dict(os.environ, LABMON_GPUS=gpus)
            env.start()
            self.addCleanup(env.stop)

    def plan(self, st):
        """本机 plan 里还没开跑的行 {任务: (开跑, 跑完) 距现在几分钟}。"""
        now = self.hosts.now()
        return {j["name"]: (round((j["t0"] - now) / 60), j.get("t1") and round((j["t1"] - now) / 60))
                for ln in st["plan"]["lanes"] for j in ln["jobs"] if not j.get("run")}

    def test_lists_share_card_by_vram(self):
        # Codex 复审 P2：两条共享清单的行显存不同（25G、20G），一张 40G 的卡放不下两行一起跑（真放行按 card_free 扣），
        # 积压推演也要一前一后（改前各清单按自己的显存算空位，按“第几个”共用：两行都在 60 分钟后一起开跑）
        self.solo()
        self.hosts.queues({"n": ["n1|%s   # vram=30 est_min=60" % gate(self.d, "gn1")]}, "pa")
        self.hosts.register("t", "n", "pa")
        self.shared(["a1|true   # vram=25 est_min=60"], par=1, name="sa")
        self.shared(["b1|true   # vram=20 est_min=60"], par=1, name="sb")
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["n1"])
        pl = self.plan(st)
        self.assertEqual(sorted(t0 for t0, _ in (pl["a1"], pl["b1"])), [60, 120], pl)

    def test_excl_host_row_holds_whole_host(self):
        # Codex 复审 P2：exclusive=host 的积压行要等整台没有 labmon 任务才开跑，跑着时这台不接别的（真放行的 xhost_wait、xhost_run）。
        # 两张卡：a1（60 分钟）、b1（30 分钟）各占一张在跑；b1 跑完 b2 接上（30–90），整机独占的 a2 要等 b2 跑完（90）。
        # 改前 a2 按 GPU 独占只占一张卡的空位，a1 跑完就在 60 分钟开跑
        self.solo("GPU-aaa:40960:40960,GPU-bbb:40960:40960")
        self.shared(["a1|%s   # vram=30 est_min=60" % gate(self.d, "ga1"), "a2|true   # exclusive=host est_min=60"], par=1, name="sa")
        self.shared(["b1|%s   # vram=30 est_min=30" % gate(self.d, "gb1"), "b2|true   # vram=10 est_min=60"], par=1, name="sb")
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual(sorted(j["name"] for j in self.w.running.values()), ["a1", "b1"])
        pl = self.plan(st)
        self.assertEqual(pl["b2"][0], 30, pl)
        self.assertEqual(pl["a2"][0], 90, pl)

    def test_backlog_duration_by_rows_on_card(self):
        # Codex 复审 P2：积压行的时长按开跑时同卡上的 labmon 任务数取（durk，同 simulate 的 launch，#67）。
        # 卡上 n1 跑满 60 分钟；之后 s1、s2 同卡开跑：s1 开跑时卡上 1 条（30 分钟），s2 时 2 条（60 分钟）。改前两行都按此刻的估计 30 分钟
        self.solo()
        self.hosts.queues({"n": ["n1|%s   # vram=30 est_min=60" % gate(self.d, "gn1")]}, "pa")
        self.hosts.register("t", "n", "pa")
        self.shared(["s1|true   # vram=10 est_min=30", "s2|true   # vram=10 est_min=30"], par=2)
        orig = type(self.w).dur_k

        def dur_k(w, r, deps=None):
            f = orig(w, r, deps)
            return (lambda k: dict(f(k), min=30 * k)) if r["name"] in ("s1", "s2") else f
        with mock.patch.object(type(self.w), "dur_k", dur_k):
            for _ in range(3):
                st = self.tick(self.w)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["n1"])
        self.assertEqual(sorted(self.plan(st).values()), [(60, 90), (60, 120)], self.plan(st))

    def test_room_from_sim_accounting_rows(self):
        # 交接用例 1（Codex 复审 P2）：容量摘要里本机还没开跑的行从 simulate 的记账行取（带 excl、tag、hold），不从展示结果拼。
        # 本机普通清单：n0 只用 CPU、60 分钟；n1 整机独占（60–120）；n2 带有上限的 tag（120–150）；n3 是占位任务（不占资源，不报）。
        # 共享积压的 s1 after=n0：n1 整机独占跑着时这台不接别的，s1 120 分钟才开跑（改前摘要丢了 excl，s1 在 60 分钟排进另一张卡）
        self.solo("GPU-aaa:40960:40960,GPU-bbb:40960:40960")
        Path(self.w.p.limits).write_text(json.dumps({"tags": {"io": 1}}))
        self.hosts.queues({"n": ["n0|%s   # gpus=0 cpus=1 est_min=60" % gate(self.d, "gn0"), "n1|true   # exclusive=host est_min=60",
                                 "n2|true   # vram=10 tag=io est_min=30", "n3_hold|true   # gpus=0 after=n2"]}, "pa")
        self.hosts.register("t", "n", "pa")
        self.shared(["s1|true   # vram=10 est_min=30 after=n0"], par=1)
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["n0"])
        now = self.hosts.now()
        m = lambda t: None if t is None else round((t - now) / 60)
        self.assertEqual(sorted([m(t1), e, g] for t1, e, g in st["shared_room"]["jobs"]),
                         sorted([[120, "host", None], [150, None, "io"], [60, None, None]]), st["shared_room"])
        self.assertEqual(self.plan(st)["s1"][0], 120, self.plan(st))

    def test_first_row_nofit_does_not_drop_host(self):
        # 交接用例 2（Codex 复审 P2）：这台一张卡，共享清单第一行要 2 张卡（这台放不下）、第二行要 1 张。领不领（take）与何时放得下分开：
        # 第二行照样在这台排出时刻，第一行写放不下的原因（改前 next 只排第一行，为空，整台被排除，第二行也没有时刻）
        self.solo()
        self.hosts.queues({"n": ["n0|%s   # gpus=0 cpus=1 est_min=60" % gate(self.d, "gn0")]}, "pa")
        self.hosts.register("t", "n", "pa")
        self.shared(["g2|true   # gpus=2 vram=10 est_min=60 after=n0", "j1|true   # vram=10 est_min=30 after=n0"], par=2)
        for _ in range(3):
            st = self.tick(self.w)
        sl, = st["shared_lists"]
        self.assertTrue(sl.get("take") and sl["fc"], sl)
        self.assertEqual(sl["next"], round(self.hosts.now()))
        self.assertEqual(self.plan(st), {"j1": (60, 90)}, st["plan"])
        why, = [ln["stuck"] for ln in st["plan"]["lanes"] if ln.get("shared")]
        self.assertIn("还没轮到（最后一次：", why)


class PoolForecastTest(UnitBase):
    """交接用例 3（Codex 复审 P2）：积压推演机按池选一台，池内各条共享清单在同一次推演里一起记账。
    a 一张 40G 卡、b 一张 80G 卡；清单 ss（par=2，两行各 30G）与 sb（一行 60G），都 after= a 上只用 CPU 的 n0（60 分钟）。
    改前按清单各选推演机：ss 选 a（两台同时能接，按 id）、sb 选 b（a 放不下 60G），a 把 ss2 排到 b、b 又把 sb1 排到自己的卡，b 上同时要 90G。"""

    GPUS = {"a": "GPU-aaa:40960:40960", "b": "GPU-bbb:81920:81920"}

    def setUp(self):
        super().setUp()
        self.ws = [self.hosts.worker(h) for h in ("a", "b")]
        for w in self.ws:
            Path(w.p.sched).write_text(json.dumps(POOL))
        env = mock.patch.dict(os.environ, LABMON_GPU_APPS="")
        env.start()
        self.addCleanup(env.stop)

    def shared(self, name, lines, par):
        q, = self.hosts.queues({name: ["# labmon: par=%d" % par] + lines}, "pa")
        d = self.hosts.home / "hosts" / "pool:a100" / "shared"
        d.mkdir(parents=True, exist_ok=True)
        (d / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": "pa"}))
        os.makedirs(q["state"], exist_ok=True)

    def tick(self, w):
        with mock.patch.dict(os.environ, LABMON_GPUS=self.GPUS[w.host]):
            w.peer_t, w.plan_key = 0, None
            w.tick(w.registry(), True)
        return json.loads(Path(w.p.status).read_text())

    def test_one_forecaster_per_pool_books_capacity_once(self):
        self.hosts.queues({"n": ["n0|%s   # gpus=0 cpus=1 est_min=60" % gate(self.d, "gn0")]}, "pa")
        self.hosts.register("a", "n", "pa")
        self.shared("ss", ["ss1|true   # vram=30 est_min=60 after=n0", "ss2|true   # vram=30 est_min=60 after=n0"], par=2)
        self.shared("sb", ["sb1|true   # vram=60 est_min=60 after=n0"], par=1)
        for _ in range(3):
            st = {w.host: self.tick(w) for w in self.ws}
        self.assertEqual([j["name"] for w in self.ws for j in w.running.values()], ["n0"])
        fcs = {h for h, s in st.items() for x in s["shared_lists"] if x["fc"]}
        self.assertEqual(fcs, {"a"}, st)                                                # 池里只有一台推积压（两台同时能接，按 id 取 a）
        now, t0 = self.hosts.now(), {}
        for s in st.values():                                                           # 各台 plan 合起来（同看板合并：同名取最早）
            for ln in s["plan"]["lanes"]:
                for j in ln["jobs"]:
                    if not j.get("run") and j["name"] != "n0":
                        t0[j["name"]] = min(t0.get(j["name"], j["t0"]), j["t0"])
        self.assertEqual(sorted(round((v - now) / 60) for v in t0.values()), [60, 60, 120], t0)   # 两张卡同一时刻最多跑两行
