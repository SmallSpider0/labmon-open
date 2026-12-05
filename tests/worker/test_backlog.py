"""算力池共享清单的积压推演（#671 PR2）：还没认领的行不再只放在积压推演机一台的卡上推，各消费者（池内成员与同共享盘借来的主机）
从本机推演里报能接一行的空位（list_slots，状态 shared_lists[].slots），积压推演机把各台的空位合起来，按“最早空出的空位领下一行”
用事件堆推（backlog_sched，Graham list scheduling）；只出展示与依赖用的时刻，不驱动挪动。借来的主机约定归还前跑不完的行不派给它。"""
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


def row(name, dur, ngpu=1, vram=10.0, hold=False, deps=(), cut=None, excl=None, cpus=1.0):
    """backlog_sched 认的一行（job_spec 的样子）。"""
    return {"name": name, "ngpu": ngpu, "vram": vram, "excl": excl, "cpus": cpus, "hold": hold, "dur": dur,
            "cut": dur and dur * 1.2 if cut is None else cut, "deps": list(deps), "deps_any": [], "gang": None}


class BacklogSchedTest(UnitBase):
    """backlog_sched 本身：窗口（全池 par）、空位、截止、依赖、几条清单共用一台的空位、排不上的原因。"""

    def sched(self, lists, **kw):
        """units 可只写时刻（各是一张卡）；也可写 [时刻, 卡序号]。"""
        for L in lists:
            L["units"] = {h: [u if isinstance(u, list) else [u, i] for i, u in enumerate(us)] for h, us in (L.get("units") or {}).items()}
        out, stuck = self.m.backlog_sched(T, [dict({"project": "pa", "par": 1, "since": T, "run": [], "cuts": {}}, **L) for L in lists], **kw)
        return {e["name"]: (round((e["t0"] - T) / 60), e["t1"] and round((e["t1"] - T) / 60)) for e in out}, stuck

    def test_earliest_free_slot_takes_next_row(self):
        # 两台：a 此刻空着一个空位，b 30 分钟后空出；par=3。最早空出的领下一行，空位到这一行跑完再空出（列表调度）
        got, stuck = self.sched([{"key": "q", "par": 3, "jobs": [row("j%d" % i, 60) for i in range(1, 6)],
                                  "units": {"a": [T], "b": [T + 1800]}}])
        self.assertEqual(got, {"j1": (0, 60), "j2": (30, 90), "j3": (60, 120), "j4": (90, 150), "j5": (120, 180)})
        self.assertEqual(stuck, {})

    def test_pool_par_counts_rows_claimed_elsewhere(self):
        # 全池 par=2：别处认领着的两行（一行 40 分钟后跑完、一行不知道何时跑完）占着窗口，空位再多也只能等那一行跑完
        got, stuck = self.sched([{"key": "q", "par": 2, "jobs": [row("j3", 60), row("j4", 60)], "units": {"a": [T, T], "b": [T, T]},
                                  "run": [("pa", "j1", T + 2400), ("pa", "j2", None)]}])
        self.assertEqual(got, {"j3": (40, 100), "j4": (100, 160)})
        got, stuck = self.sched([{"key": "q", "par": 1, "jobs": [row("j3", 60)], "units": {"a": [T]}, "run": [("pa", "j2", None)]}])
        self.assertEqual(got, {})
        self.assertIn("不知道何时跑完", stuck["q"])

    def test_cut_host_gets_only_rows_that_fit(self):
        # b 是借来的主机，约定 100 分钟后归还：60 分钟的行（截止前的准入按 72 分钟）此刻派得给它，60 分钟后它的空位再空出时就不派了；
        # 2 小时的行一开始就不派给它；a 的空位照常
        L = {"key": "q", "par": 3, "jobs": [row("long", 120), row("j1", 60), row("j2", 60), row("j3", 60)],
             "units": {"a": [T], "b": [T]}, "cuts": {"b": (T + 6000, True)}}
        got, _ = self.sched([L])
        self.assertEqual(got, {"long": (0, 120), "j1": (0, 60), "j2": (120, 180), "j3": (180, 240)})
        L["cuts"] = {}                                                               # 没有截止时 b 接着领
        got, _ = self.sched([L])
        self.assertEqual(got, {"long": (0, 120), "j1": (0, 60), "j2": (60, 120), "j3": (120, 180)})
        L.update(cuts={"b": (T + 6000, False)}, jobs=[row("u", None), row("j1", 60)], units={"b": [T]})   # 截止前没估时的不放（续租）
        got, _ = self.sched([L])
        self.assertEqual(got, {"j1": (0, 60)})

    def test_deps_and_holds(self):
        # j2 after=j1（同一条清单）：j1 排上后 j2 等它跑完；占位任务 h 不占空位，依赖满足就放行；等的跑失败了的排不上
        got, stuck = self.sched([{"key": "q", "par": 3, "jobs": [row("j1", 60), row("j2", 30, deps=["j1"]), row("h", None, hold=True, deps=["j2"]),
                                                                  row("j3", 30)],
                                  "units": {"a": [T, T]}}])
        self.assertEqual(got, {"j1": (0, 60), "j2": (60, 90), "h": (90, 90), "j3": (60, 90)})   # 等依赖的行占着窗口（同 simulate 与认领）
        od = {}
        got, stuck = self.sched([{"key": "q", "jobs": [row("j2", 30, deps=["x"])], "units": {"a": [T]}}], dead={("pa", "x")}, on_dep=od)
        self.assertEqual(got, {})
        self.assertIn("j2 等的 x", stuck["q"])
        self.assertEqual(od, {"q": "j2"})

    def test_lists_share_a_hosts_slots_round_robin(self):
        # 两条清单都领 a 的两个空位：同一时刻轮流各领一行（不让先等的一条领光），一条占着的空位另一条要等它跑完
        got, _ = self.sched([{"key": "q1", "par": 2, "jobs": [row("x1", 60), row("x2", 60)], "units": {"a": [T, T]}},
                             {"key": "q2", "project": "pb", "par": 2, "since": T + 1, "jobs": [row("y1", 60), row("y2", 60)], "units": {"a": [T, T]}}])
        self.assertEqual(got, {"x1": (0, 60), "y1": (0, 60), "x2": (60, 120), "y2": (60, 120)})

    def test_multi_gpu_row_and_unknown_duration(self):
        # 要 2 张卡的行在同一台上取两个空位；时长不明的行排上后一直占着它的空位与窗口，后面的写原因
        got, stuck = self.sched([{"key": "q", "par": 2, "jobs": [row("g2", 60, ngpu=2), row("j1", 30)], "units": {"a": [T], "b": [T, T + 600]}}])
        self.assertEqual(got, {"g2": (10, 70), "j1": (0, 30)})
        got, stuck = self.sched([{"key": "q", "jobs": [row("u", None), row("j1", 30)], "units": {"a": [T, T]}}])
        self.assertEqual(got, {"u": (0, None)})
        self.assertIn("前面的 u 不知道要跑多久", stuck["q"])

    def test_multi_gpu_row_needs_distinct_cards(self):
        # Codex 审查 P2：一张卡按显存放得下两行时有两个空位，但要 2 张卡的行不能拿同一张卡的两个空位
        got, stuck = self.sched([{"key": "q", "jobs": [row("g2", 60, ngpu=2)], "units": {"a": [[T, 0], [T, 0]]}}])
        self.assertEqual(got, {})
        got, _ = self.sched([{"key": "q", "jobs": [row("g2", 60, ngpu=2)], "units": {"a": [[T, 0], [T, 0], [T + 600, 1]]}}])
        self.assertEqual(got, {"g2": (10, 70)})

    def test_excl_row_takes_whole_card(self):
        # 独占的行占着整张卡：别的清单放得下两行的那张卡上，它跑着时第二个空位也不给别人
        got, _ = self.sched([{"key": "q1", "jobs": [row("x", 60, excl=True)], "units": {"a": [[T, 0]]}},
                             {"key": "q2", "project": "pb", "since": T + 1, "jobs": [row("y", 30)], "units": {"a": [[T, 0], [T, 0]]}}])
        self.assertEqual(got, {"x": (0, 60), "y": (60, 90)})

    def test_gang_rows_not_scheduled(self):
        # Codex 审查 P2：成组的行（交给算力池的清单本来不收 gang=）不当普通行排出时刻，占着窗口、写原因、记 on_dep
        od = {}
        got, stuck = self.sched([{"key": "q", "jobs": [dict(row("g1", 60), gang="G"), row("j2", 60)], "units": {"a": [T, T]}}], on_dep=od)
        self.assertEqual(got, {})
        self.assertIn("成组 G", stuck["q"])
        self.assertEqual(od, {"q": "g1"})

    def test_no_units(self):
        got, stuck = self.sched([{"key": "q", "jobs": [row("j1", 30)], "units": {}}])
        self.assertEqual(got, {})
        self.assertIn("此刻都接不了", stuck["q"])

    def test_list_slots(self):
        # 要卡的：显存总量够这一类的卡，按 plan 里那张卡最后一行何时跑完；放得下两行算两个（最多 2），独占的一个；停不了的保活的卡不算；截止及以后的作废
        cards = [{"i": i, "uuid": "G%d" % i, "total": 81920.0} for i in range(3)] + [{"i": 3, "uuid": "G3", "total": 20000.0}]
        S = {"cards": cards, "owner": {"G2"}, "unacct": set(), "cpu_cap": 16.0}
        done = [{"gpus": ["G0"], "t1": T + 600}, {"gpus": ["G0"], "t1": T + 1200}, {"gpus": ["G1"], "t1": None}]
        sl = self.m.list_slots([row("a", 60, vram=30.0)], S, done, T)
        self.assertEqual(sl, [[T + 1200, 0], [T + 1200, 0]])                          # G1 不知道何时空出、G2 有保活、G3 放不下；空位带卡号
        self.assertEqual(self.m.list_slots([row("a", 60, vram=10.0)], S, [], T), [[T, 0], [T, 0], [T, 1], [T, 1], [T, 3]])   # 两张 80G 各两行、20G 的一行
        self.assertEqual(self.m.list_slots([row("a", 60, vram=10.0, excl=True)], S, [], T, allowed=[0, 1]), [[T, 0], [T, 1]])
        self.assertEqual(self.m.list_slots([row("a", 60, vram=30.0)], S, done, T, cut=(T + 900, True)), [])
        self.assertEqual(self.m.list_slots([row("c", 60, ngpu=0, cpus=4.0)], S, done, T), [[T, None]] * 8)   # 读不到配额（不记 CPU）：此刻就能接
        self.assertEqual(self.m.list_slots([row("h", None, hold=True)], S, done, T), [])   # 没有要占空位的行

    def test_cpu_slots_follow_cpu_accounting(self):
        # Codex 审查 P2：纯 CPU 的空位按 CPU 记账（同真放行的 cpu_room_for）算何时腾出：8 核里 4 核被一个还要跑 60 分钟的任务占着，
        # 每行 4 核：第一个空位此刻就有，第二个要等它跑完；推演排上的任务同样占核
        S = {"cards": [], "owner": set(), "unacct": set(), "cpu_cap": 8.0, "cpu_room": 8.0, "jobs": [], "ngpus": 0}
        done = [{"gpus": [], "t0": T - 600, "t1": T + 3600, "cpu": 4.0}]
        cpu = self.m.cpu_after(S, done, T)
        self.assertEqual(self.m.list_slots([row("c", 10, ngpu=0, cpus=4.0)], S, done, T, cpu=cpu), [[T, None], [T + 3600, None]])
        done.append({"gpus": [], "t0": T + 600, "t1": T + 1800, "cpu": 4.0})           # 推演里 10 分钟后另有一个 4 核的任务开跑
        cpu = self.m.cpu_after(S, done, T)
        self.assertEqual(self.m.list_slots([row("c", 10, ngpu=0, cpus=4.0)], S, done, T, cpu=cpu), [[T + 1800, None], [T + 3600, None]])
        done.append({"gpus": [], "t0": T, "t1": None, "cpu": 4.0})                      # 不知道何时跑完的一直占着
        cpu = self.m.cpu_after(S, done, T)
        self.assertEqual(self.m.list_slots([row("c", 10, ngpu=0, cpus=4.0)], S, done, T, cpu=cpu), [[T + 3600, None]])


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

    def shared(self, lines, par):
        q, = self.hosts.queues({"s": ["# labmon: par=%d" % par] + lines}, "pa")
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
        self.assertEqual({h: len(x["shared_lists"][0]["slots"]) for h, x in st.items()}, {"t": 1, "o": 1})   # 一张卡只放得下一行：一个空位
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

    def test_borrowed_cut_and_status_slots(self):
        # 借来的主机 b（只领 pa，约定 100 分钟后归还）：状态报 cut，截止及以后的空位不报；积压推演机不把约定前跑不完的行派给它
        self.b = self.hosts.worker("b")
        Path(self.b.p.sched).write_text(json.dumps({"claim": [{"pool": "a100", "projects": ["pa"]}]}))
        at = self.hosts.now() + 100 * 60
        Path(self.b.p.overrides).write_text(json.dumps([{"kind": "guest", "target": "pa"}, {"kind": "deadline", "at": at, "target": "borrow"}]))
        self.shared(["j%d|%s   # vram=30 est_min=60" % (i, gate(self.d, "g%d" % i)) for i in range(1, 7)], par=6)
        for _ in range(3):
            st = {w.host: self.tick(w) for w in (self.w, self.o, self.b)}
        sb = st["b"]["shared_lists"][0]
        self.assertEqual(sb["cut"], [round(at), True])
        self.assertTrue(sb["slots"] and all(u < at for u, _ in sb["slots"]))           # 手上那一行 60 分钟后跑完时空出（早于约定）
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
        self.assertEqual([u[0] for u in st["shared_lists"][0]["slots"]], [st["shared_lists"][0]["next"]])
