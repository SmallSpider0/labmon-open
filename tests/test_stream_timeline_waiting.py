"""Issue #1253：总览时间线按视窗流式加载无限条与等待表按需分页加载更多的上游集成单测。"""
from __future__ import annotations

import errno
import json
import time
import urllib.error
import urllib.request
from pathlib import Path

from labmon import config as CF
from labmon import overview as OV
from labmon import pool as PO
from labmon import projects as PJ
from labmon import serve as SV
from labmon import state as ST
from labmon import users as U
from tests import fixtures
from tests.sizes import MediumTest, SmallTest

NOW = 1700000000.0
H = 3600.0


def _clear_resp_caches() -> None:
    caches = (
        SV._OVERVIEW_CACHE, SV._OVERVIEW_OCC_CACHE, SV._POOL_QUEUE_CACHE,
        SV._POOL_SERIES_CACHE, SV._HOST_SERIES_CACHE, SV._DISK_DETAIL_CACHE,
    )
    with SV._RESP_CACHE_LOCK:
        for c in caches:
            c.clear()


def _board_url(case) -> str | None:
    """禁止监听回环端口时，改用内存流走同一 Handler 和响应头。"""
    try:
        srv = fixtures.board(case)
    except PermissionError as exc:
        if exc.errno != errno.EPERM or exc.filename is not None:
            raise
        return None
    return f"http://127.0.0.1:{srv.server_address[1]}"


def _http_get(base: str | None, path: str, *, tok: str | None = None, etag: str | None = None) -> tuple[int, dict, bytes]:
    if base is None:
        return fixtures.memory_request(path, tok, etag=etag)
    hdrs: dict[str, str] = {}
    if tok:
        hdrs["Authorization"] = f"Bearer {tok}"
    if etag:
        hdrs["If-None-Match"] = etag
    req = urllib.request.Request(base + path, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers.items()), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers.items()), e.read()


def _setup_backlog_cluster(case, *, n_short: int = 260, late_host: bool = False) -> tuple[Path, dict, dict[str, str]]:
    """通过真实上游 overview._host_entry / overview.occupancy / pool.tick 构建短任务 + 2 条高排位 4 卡独占任务合成环境。"""
    tmp = fixtures.isolated(case, reset_overview=True)
    hf = tmp / "hosts.toml"
    fixtures.add_account("boss", "admin", person="Boss")
    fixtures.add_account("alice", "user", person="Alice")
    fixtures.add_account("bob", "user", person="Bob")
    fixtures.add_account("carol", "user", person="Carol")
    hf.write_text(
        '[[hosts]]\nid = "srv-a"\nlabel = "节点 A"\nssh = "u@203.0.113.10"\nworker_home = "/data/lab/labmon"\nworker = "auto"\n'
        '[[hosts]]\nid = "srv-b"\nlabel = "节点 B"\nssh = "u@203.0.113.11"\nworker_home = "/data/lab/labmon"\nworker = "auto"\n'
        '[[hosts]]\nid = "priv-boss"\nlabel = "Boss私有机"\nssh = "u@203.0.113.12"\nowner = "boss"\nstandalone = true\nworker = "auto"\n'
        '[pools.a100]\nlabel = "A100 共有池"\nhosts = ["srv-a", "srv-b"]\nmembers = ["alice", "bob"]\nexclusive = true\n',
        encoding="utf-8",
    )
    for pid, owner in (("p-alice", "alice"), ("p-bob", "bob"), ("p-boss", "boss")):
        cf = PJ.cfg_file(pid)
        cf.parent.mkdir(parents=True, exist_ok=True)
        cf.write_text(f'[project]\nid = "{pid}"\n', encoding="utf-8")
        ST.save_json(cf.parent / "meta.json", {"owner": owner})

    short_jobs = [
        {
            "name": f"short_{i:04d}",
            "t0": NOW + 600 + i * 380,
            "t1": NOW + 1500 + i * 380,
            "host": "srv-a" if i % 2 == 0 else "srv-b",
            "gpus": [i % 4],
            "gpu_n": 1,
        }
        for i in range(n_short)
    ]
    vip_jobs = [
        {"name": "vip_4gpu_in_win", "t0": NOW + 2.5 * H, "t1": NOW + 5.5 * H,
         "host": "srv-b", "gpus": [0, 1, 2, 3], "gpu_n": 4, "excl": "host"},
        {"name": "vip_4gpu_late", "t0": NOW + 15 * H, "t1": NOW + 18 * H,
         "host": "srv-a", "gpus": [0, 1, 2, 3], "gpu_n": 4, "excl": "host"},
    ]
    if late_host:
        # 两条独占都在第一台，第二台仅分到末尾两轮四卡任务。
        vip_jobs[0]["host"] = "srv-a"
        for i, job in enumerate(short_jobs):
            if i >= n_short - 8:
                start = NOW + 19 * H + (i - n_short + 8) * 380
                job["host"] = "srv-b"
            else:
                start = NOW + 600 + i * 150 + (3.5 * H if i >= 50 else 0)
                job["host"] = "srv-a"
            job.update(t0=start, t1=start + 500)
    else:
        fixtures.avoid_pool_host_overlap(short_jobs, vip_jobs)
    far_pool = [{"name": "pool_far_2gpu", "t0": NOW + 26 * H, "t1": NOW + 29 * H, "host": None, "gpus": [], "gpu_n": 2}]
    sl = [
        {"pool": "a100", "fc": True, "project": "p-alice", "root": "/data/alice/p", "jobs": "jobs/vip.txt", "empty": False},
        {"pool": "a100", "fc": True, "project": "p-bob", "root": "/data/bob/p", "jobs": "jobs/short.txt", "empty": False},
    ]
    gpus_a = [{"i": i, "uuid": f"GPU-A-{i}", "name": "A100", "total": 81920, "used": 1024} for i in range(4)]
    gpus_b = [{"i": i, "uuid": f"GPU-B-{i}", "name": "A100", "total": 81920, "used": 1024} for i in range(4)]
    st_a = {
        "t": NOW, "info": {"gpus": gpus_a}, "shared_pools": ["a100"], "running": [], "external": [],
        "shared_lists": sl,
        "waiting": [
            {"kind": "queue", "project": "p-alice", "name": "vip_4gpu_in_win", "root": "/data/alice/p", "queue": "jobs/vip.txt",
             "shared": "a100", "gpu_n": 4, "excl": "host", "state": "excl", "why": "等待4卡腾空", "since": NOW - 1800,
             "start": NOW + 2.5 * H, "pos": {"n": 1, "barrier": True}},
            {"kind": "queue", "project": "p-alice", "name": "vip_4gpu_late", "root": "/data/alice/p", "queue": "jobs/vip.txt",
             "shared": "a100", "gpu_n": 4, "excl": "host", "state": "fair", "why": "公平排位等待", "since": NOW - 1200,
             "start": NOW + 15 * H, "pos": {"n": 2, "barrier": False}},
        ],
        "plan": {
            "t": NOW,
            "lanes": [
                {"kind": "queue", "project": "p-alice", "root": "/data/alice/p", "queue": "jobs/vip.txt", "shared": "a100", "jobs": vip_jobs},
                {"kind": "queue", "project": "p-bob", "root": "/data/bob/p", "queue": "jobs/short.txt", "shared": "a100", "jobs": short_jobs + far_pool},
            ],
        },
    }
    st_b = {
        "t": NOW, "info": {"gpus": gpus_b}, "shared_pools": ["a100"], "running": [], "external": [],
        "shared_lists": [{**x, "fc": False} for x in sl], "waiting": [], "plan": {"t": NOW, "lanes": []},
    }
    st_priv = {
        "t": NOW, "info": {"gpus": [{"i": 0, "uuid": "GPU-P-0", "name": "4090", "total": 24576, "used": 0}]},
        "running": [], "external": [], "waiting": [],
        "plan": {"t": NOW, "lanes": [{"kind": "queue", "project": "p-boss", "root": "/priv", "queue": "q.txt",
                                      "jobs": [{"name": "secret_priv_far", "t0": NOW + 40 * H, "t1": NOW + 44 * H, "gpus": [0]}]}]},
    }
    pm = CF.pools()
    cfg_hosts = {h["id"]: h for h in CF.user_hosts()}
    hosts = [
        fixtures.host_entry(cfg_hosts["srv-a"], st_a, now=NOW, clock=int(NOW), pool_map=pm),
        fixtures.host_entry(cfg_hosts["srv-b"], st_b, now=NOW, clock=int(NOW), pool_map=pm),
        fixtures.host_entry(cfg_hosts["priv-boss"], st_priv, now=NOW, clock=int(NOW), pool_map=pm),
    ]
    colors = {"p-alice": "#2563eb", "p-bob": "#16a34a", "p-boss": "#dc2626"}
    for he in hosts:
        OV._annotate(he, cfg_hosts[he["id"]], [], {}, colors, NOW)
    regs = [
        {"host": "pool:a100", "queues": [
            {"project": "p-alice", "root": "/data/alice/p", "jobs": "jobs/vip.txt", "shared": True},
            {"project": "p-bob", "root": "/data/bob/p", "jobs": "jobs/short.txt", "shared": True},
        ]},
    ]
    pool_data = PO.tick(hosts, regs, NOW)
    occ = OV.occupancy(hosts, [], NOW - 7 * 86400)
    snap = {
        "generated": NOW, "hosts": hosts, "regs": regs, "pool": pool_data, "occ": occ,
        "colors": {"p-alice": "#2563eb", "p-bob": "#16a34a", "p-boss": "#dc2626"},
        "projects": [
            {"id": "p-alice", "title": "Alice 4卡训练", "owner": "alice"},
            {"id": "p-bob", "title": "Bob 短任务批", "owner": "bob"},
            {"id": "p-boss", "title": "Boss 私有项目", "owner": "boss"},
        ],
        "sched": {"projects": [
            {"id": "p-alice", "person": "Alice", "pk": "Alice", "pw": 1},
            {"id": "p-bob", "person": "Bob", "pk": "Bob", "pw": 1},
            {"id": "p-boss", "person": "Boss", "pk": "Boss", "pw": 1},
        ]},
    }
    ov_dir = tmp / "state" / "overview"
    ov_dir.mkdir(parents=True, exist_ok=True)
    ST.save_json(ov_dir / "snapshot.json", snap)
    tokens = {
        "boss": U.token_add("boss", "t-boss", ["read"])[0],
        "alice": U.token_add("alice", "t-alice", ["read"])[0],
        "carol": U.token_add("carol", "t-carol", ["read"])[0],
    }
    return tmp, snap, tokens


class StreamTimelineAndWaitingUnitTest(SmallTest):
    """上游投影与权限隔离单元测试（#1253）。"""

    def test_short_backlog_never_evicts_high_rank_4gpu_excl(self):
        _, snap, _ = _setup_backlog_cluster(self, n_short=260)
        # 1) 全量 occ 包含全部 260 短任务 + 2 条 4 卡独占 + 1 条池待领 + 1 条私有机任务（零 120 条截断）
        all_plan_names = {r["n"] for rows in snap["occ"].values() for r in rows if r.get("st") == "plan"}
        self.assertEqual(len(all_plan_names), 264)
        self.assertIn("vip_4gpu_in_win", all_plan_names)
        self.assertIn("vip_4gpu_late", all_plan_names)
        self.assertIn("pool_far_2gpu", all_plan_names)

        # 2) lite=True 首屏按时间窗保留 0~12h 全量 + 保底等待表首屏晚开跑 4 卡任务，并下发视窗元信息
        adm = U.Ident(name="boss", role="admin", scopes=frozenset({"read"}), via="token", key="k-adm")
        lite_v = U.view(adm, snap, lite=True)
        lite_names = {r["n"] for rows in lite_v["occ"].values() for r in rows if r.get("st") == "plan"}
        self.assertIn("vip_4gpu_in_win", lite_names)
        self.assertIn("vip_4gpu_late", lite_names)
        self.assertNotIn("pool_far_2gpu", lite_names)
        self.assertTrue(lite_v["occ_plan_more"])
        self.assertEqual(lite_v["occ_plan_until"], NOW + U.VIEW_LITE_OCC_PLAN_HOURS * H)
        self.assertEqual(lite_v["occ_plan_end"], NOW + 44 * H)
        pinned_rows = [r for r in lite_v["occ"]["srv-a"] if r.get("n") == "vip_4gpu_late"]
        self.assertTrue(pinned_rows and pinned_rows[0].get("pinned"))

        # 3) lite=False（离线静态快照）直接全量输出，不含裁剪标记
        full_v = U.view(adm, snap, lite=False)
        full_names = {r["n"] for rows in full_v["occ"].values() for r in rows if r.get("st") == "plan"}
        self.assertEqual(len(full_names), 264)
        self.assertNotIn("occ_plan_more", full_v)

    def test_late_host_first_plan_per_card_after_queue_cut(self):
        """209 条等待中，第二台的八条预测均在等待表首屏和时间窗外。"""
        _, snap, _ = _setup_backlog_cluster(self, n_short=206, late_host=True)
        adm = U.Ident(name="boss", role="admin", scopes=frozenset({"read"}), via="token", key="k-adm")
        queue = U.view_pool_queue(adm, snap, "a100", offset=0, limit=120)
        assert queue is not None
        self.assertEqual(queue["total"], 209)
        self.assertEqual(len(queue["items"]), PO.POOL_QUEUE_ITEMS_MAX)
        rows = snap["occ"]["srv-b"]
        self.assertEqual(len(rows), 8)
        self.assertTrue(all(r["t0"] > NOW + 12 * H for r in rows))
        self.assertTrue({r["n"] for r in rows}.isdisjoint(w["name"] for w in queue["items"]))
        expected = {i: min(r["t0"] for r in rows if i in r["g"]) for i in range(4)}
        lite = U.view(adm, snap, lite=True)
        kept = lite["occ"]["srv-b"]
        self.assertEqual(len(kept), 4)
        self.assertEqual({r["g"][0]: r["t0"] for r in kept}, expected)
        self.assertTrue(all(r["pinned"] for r in kept))
        self.assertTrue(lite["occ_plan_more"])
        self.assertEqual(lite["occ_plan_end"], NOW + 44 * H)
        self.assertEqual(lite["occ_plan_until"], NOW + 12 * H)
        self.assertTrue(snap["occ"]["pool:a100"])
        self.assertFalse(lite["occ"].get("pool:a100"))
        window = U.view_occ(adm, snap, plan_only=True, plan_from=NOW, plan_until=NOW + 12 * H)
        self.assertNotIn("srv-b", window["occ"])

        member = U.Ident(name="alice", role="user", scopes=frozenset({"read"}), via="token", key="k-user")
        view = U.view(member, snap, lite=True)
        masked = view["occ"]["srv-b"]
        self.assertEqual(len(masked), 4)
        self.assertTrue(all(r["pinned"] and r["other"] and r["p"] is None and r["n"] == "他人占用" for r in masked))
        self.assertNotIn("p-bob", json.dumps(view["occ"]))
        self.assertNotIn("priv-boss", view["occ"])
        self.assertEqual(view["occ_plan_end"], NOW + 29 * H)

    def test_host_pins_boundary_and_stream_window(self):
        """右边界只能作为首屏保底，分窗按起点左闭右开。"""
        until = NOW + 12 * H
        row = dict(st="plan", p="p", n="edge", t0=until, t1=until + H, g=[0, 1])
        occ = {"a": [row], "b": [row, dict(row, n="near", t0=NOW + H)],
               "c": [row, dict(row, n="queued", t0=until + 1)]}
        meta = {}
        first = U.clean_occ(occ, {"p"}, now=NOW, plan_until=until, pin_hosts=True,
                            pin_plans={("p", "queued")}, meta=meta)
        self.assertEqual(first["a"], [dict(row, pinned=True)])
        self.assertEqual([r["n"] for r in first["b"]], ["near"])
        self.assertEqual([r["n"] for r in first["c"]], ["queued"])
        self.assertTrue(meta["plan_more"])
        single = {"a": [row]}
        self.assertEqual(U.clean_occ(single, {"p"}, plan_until=until), {"a": []})
        self.assertEqual(U.clean_occ(single, {"p"}, plan_until=until, pin_hosts=True, plan_only=True), {})
        self.assertEqual(U.clean_occ(single, {"p"}, plan_from=until, plan_until=until + H,
                                     pin_hosts=True, plan_only=True), single)

    def test_host_pins_multicard_cpu_and_cap(self):
        """乱序多卡只留一行，纯 CPU 单列，全部保底时没有待补拉行。"""
        until = NOW + 12 * H
        row = dict(st="plan", p="p", n="pair", t0=until, t1=until + H, g=[0, 1])
        cpu = dict(row, n="cpu", g=[])
        meta = {}
        first = U.clean_occ({"a": [row, cpu]}, {"p"}, plan_until=until, pin_hosts=True, meta=meta)
        self.assertEqual(first["a"], [dict(row, pinned=True), dict(cpu, pinned=True)])
        self.assertEqual(meta, {"plan_end": until + H, "plan_more": False})
        rows = [dict(row, n=str(i), g=[i], t0=until + i + 1) for i in reversed(range(12))]
        first = U.clean_occ({"a": rows + [row]}, {"p"}, plan_until=until, pin_hosts=True, meta=meta)
        self.assertEqual([r["n"] for r in first["a"]], ["8", "7", "6", "5", "4", "3", "2", "pair"])
        self.assertTrue(meta["plan_more"])

    def test_non_member_plan_meta_never_leaks_hidden_pool_or_private_host(self):
        _, snap, _ = _setup_backlog_cluster(self, n_short=260)
        carol = U.Ident(name="carol", role="user", scopes=frozenset({"read"}), via="token", key="k-carol")
        cv = U.view(carol, snap, lite=True)
        self.assertFalse(cv["occ"])
        self.assertNotIn("occ_meta", cv)
        self.assertNotIn("occ_meta", U.view_occ(carol, snap, plan_only=True))
        self.assertFalse(cv["occ_plan_more"])
        self.assertNotIn("occ_plan_end", cv)
        self.assertIsNone(U.view_pool_queue(carol, snap, "a100"))

    def test_high_backlog_serialization_perf_budget(self):
        _, snap, _ = _setup_backlog_cluster(self, n_short=1500)
        adm = U.Ident(name="boss", role="admin", scopes=frozenset({"read"}), via="token", key="k-adm")
        alice = U.Ident(name="alice", role="user", scopes=frozenset({"read"}), via="token", key="k-alice")
        t0 = time.monotonic()
        lite = U.view(adm, snap, lite=True)
        occ_seg = U.view_occ(adm, snap, plan_only=True, plan_from=NOW + 12 * H, plan_until=NOW + 36 * H)
        q_adm = U.view_pool_queue(adm, snap, "a100", offset=120, limit=120)
        q_usr = U.view_pool_queue(alice, snap, "a100", offset=120, limit=120)
        dt = time.monotonic() - t0
        self.assertTrue(lite["occ_plan_more"])
        self.assertIsNotNone(q_adm)
        self.assertIsNotNone(q_usr)
        assert q_adm is not None and q_usr is not None
        self.assertEqual(q_adm["total"], 1503)
        self.assertEqual(q_usr["total"], 1503)
        self.assertTrue(any(occ_seg["occ"].values()))
        self.assertLess(dt, self.perf_limit(1.5), f"1500 条积压首屏、流式投影与双视角分页耗时过高：{dt:.3f}s")


class StreamTimelineAndWaitingHttpTest(MediumTest):
    """真实 serve.Server HTTP 端点集成测试：分段流式合并、分页翻到底、ETag/304 与双序防串缓存（#1253）。"""

    def test_occ_window_streaming_merge_and_etag(self):
        _, _, tokens = _setup_backlog_cluster(self, n_short=260)
        _clear_resp_caches()
        base = _board_url(self)
        st0, _, b0 = _http_get(base, "/overview.json", tok=tokens["boss"])
        self.assertEqual(st0, 200)
        ov = json.loads(b0)
        st1, hd1, b1 = _http_get(base, "/api/overview/occ.json?plan_only=1&plan_from_h=12&plan_until_h=24", tok=tokens["boss"])
        self.assertEqual(st1, 200)
        seg1 = json.loads(b1)
        self.assertTrue(seg1["plan_only"] and seg1["plan_more"])
        st1_304, _, _ = _http_get(base, "/api/overview/occ.json?plan_only=1&plan_from_h=12&plan_until_h=24", tok=tokens["boss"], etag=hd1.get("ETag"))
        self.assertEqual(st1_304, 304)
        st2, _, b2 = _http_get(base, "/api/overview/occ.json?plan_only=1&plan_from_h=24", tok=tokens["boss"])
        self.assertEqual(st2, 200)
        seg2 = json.loads(b2)
        self.assertFalse(seg2["plan_more"])
        self.assertEqual(seg1["occ_meta"], ov["occ_meta"])
        self.assertEqual(seg2["occ_meta"], ov["occ_meta"])

        # 按与前端完全相同的互斥分区合并规则：剔除被覆盖区间的 pinned，合并全部片段应恰好还原 264 条且零重复
        merged: list[str] = []
        for hid in set(ov["occ"]) | set(seg1["occ"]) | set(seg2["occ"]):
            for r in ov["occ"].get(hid) or []:
                if r.get("st") == "plan" and not r.get("pinned"):
                    merged.append(r["n"])
            for seg in (seg1, seg2):
                for r in seg["occ"].get(hid) or []:
                    merged.append(r["n"])
        self.assertEqual(len(merged), 264)
        self.assertEqual(len(set(merged)), 264)
        self.assertIn("vip_4gpu_in_win", merged)
        self.assertIn("vip_4gpu_late", merged)
        self.assertIn("pool_far_2gpu", merged)

        # 向后兼容：传统 ?days=7 仍返回全量 264 条未来推演
        st_full, _, b_full = _http_get(base, "/api/overview/occ.json?days=7", tok=tokens["boss"])
        self.assertEqual(st_full, 200)
        full_occ = json.loads(b_full)
        self.assertEqual(full_occ["days"], 7)
        self.assertFalse(full_occ["plan_more"])
        self.assertEqual(sum(1 for rows in full_occ["occ"].values() for r in rows if r.get("st") == "plan"), 264)

    def test_far_windows_preserve_raw_starts_and_host_join(self):
        _, snap, tokens = _setup_backlog_cluster(self, n_short=4)
        slot = "pool:a100"
        buckets = [dict(st="far", t0=NOW + t * H, t1=NOW + (t + 6) * H, p="p-alice", n="", lane=None,
                        g=[], count=5, pool_plan=True) for t in (10, 12, 24)]
        snap["occ"][slot].extend(buckets)
        ST.save_json(ST.overview_snapshot_path(), snap)
        _clear_resp_caches()
        base = _board_url(self)
        parts = []
        for path in ("/overview.json", "/api/overview/occ.json?plan_only=1&plan_from_h=12&plan_until_h=24",
                     "/api/overview/occ.json?plan_only=1&plan_from_h=24", "/api/overview/occ.json"):
            status, _, raw = _http_get(base, path, tok=tokens["alice"])
            self.assertEqual(status, 200)
            parts.append(json.loads(raw))
        full = parts.pop()
        self.assertEqual(full["occ_meta"]["srv-a"]["far_join"], NOW + 18 * H)
        for view, expected in zip(parts, buckets, strict=True):
            self.assertEqual(view["occ_meta"], full["occ_meta"])
            self.assertEqual([r for r in view["occ"][slot] if r["st"] == "far"], [expected])
        self.assertEqual([r for r in full["occ"][slot] if r["st"] == "far"], buckets)

    def test_pool_queue_pagination_end_to_end_and_filters(self):
        _, _, tokens = _setup_backlog_cluster(self, n_short=260)
        _clear_resp_caches()
        base = _board_url(self)
        ov = json.loads(_http_get(base, "/overview.json", tok=tokens["boss"])[2])
        first_120 = ov["pool"]["pools"][0]["queue"]["items"]
        self.assertEqual(len(first_120), PO.POOL_QUEUE_ITEMS_MAX)

        all_rows: list[dict] = []
        off = 0
        while True:
            st, hd, raw = _http_get(base, f"/api/pool/a100/queue.json?offset={off}&limit=120", tok=tokens["boss"])
            self.assertEqual(st, 200)
            pg = json.loads(raw)
            if off == 0:
                self.assertEqual([r["name"] for r in pg["items"]], [r["name"] for r in first_120])
                st304, _, _ = _http_get(base, "/api/pool/a100/queue.json?offset=0&limit=120", tok=tokens["boss"], etag=hd.get("ETag"))
                self.assertEqual(st304, 304)
            all_rows.extend(pg["items"])
            if not pg["has_more"]:
                break
            off += len(pg["items"])

        self.assertEqual(len(all_rows), 263)
        self.assertEqual(len({r["name"] for r in all_rows}), 263)
        self.assertEqual([r["pool_rank"] for r in all_rows], list(range(1, 264)))

        # 筛选与参数/权限边界检查
        st_f, _, bf = _http_get(base, "/api/pool/a100/queue.json?project=p-alice", tok=tokens["boss"])
        self.assertEqual(st_f, 200)
        self.assertEqual([r["name"] for r in json.loads(bf)["items"]], ["vip_4gpu_in_win", "vip_4gpu_late"])
        self.assertEqual(_http_get(base, "/api/pool/a100/queue.json?offset=-1", tok=tokens["boss"])[0], 400)
        self.assertEqual(_http_get(base, "/api/pool/a100/queue.json?limit=bad", tok=tokens["boss"])[0], 400)
        self.assertEqual(_http_get(base, "/api/pool/a100/queue.json", tok=None)[0], 401)
        self.assertEqual(_http_get(base, "/api/pool/a100/queue.json", tok=tokens["carol"])[0], 404)
        self.assertEqual(_http_get(base, "/api/pool/no-such/queue.json", tok=tokens["boss"])[0], 404)

    def test_dual_order_admin_user_isolation_no_cache_bleed(self):
        _, _, tokens = _setup_backlog_cluster(self, n_short=260)
        base = _board_url(self)

        for order in (("boss", "alice"), ("alice", "boss")):
            _clear_resp_caches()
            res_occ: dict[str, dict] = {}
            res_q: dict[str, dict] = {}
            for who in order:
                st_o, _, bo = _http_get(base, "/api/overview/occ.json?plan_only=1&plan_from_h=12", tok=tokens[who])
                st_q, _, bq = _http_get(base, "/api/pool/a100/queue.json?offset=120&limit=120", tok=tokens[who])
                self.assertEqual((st_o, st_q), (200, 200))
                res_occ[who] = json.loads(bo)
                res_q[who] = json.loads(bq)

            # 管理员完整可见他人任务名与元数据，不被普通用户缓存污染
            adm_occ_names = {r["n"] for rows in res_occ["boss"]["occ"].values() for r in rows}
            self.assertIn("pool_far_2gpu", adm_occ_names)
            self.assertIn("secret_priv_far", adm_occ_names)
            self.assertTrue(all(not r.get("other") and r.get("name") for r in res_q["boss"]["items"]))
            self.assertIn("proj_meta", res_q["boss"])

            # 普通用户（alice）严禁泄露他人任务名/项目名/私有机/元数据
            usr_occ_txt = json.dumps(res_occ["alice"], ensure_ascii=False)
            usr_q_txt = json.dumps(res_q["alice"], ensure_ascii=False)
            for secret in ("short_", "pool_far_2gpu", "secret_priv_far", "p-bob", "p-boss"):
                self.assertNotIn(secret, usr_occ_txt)
                self.assertNotIn(secret, usr_q_txt)
            self.assertNotIn("proj_meta", res_q["alice"])
            self.assertEqual(res_occ["alice"]["plan_end"], NOW + 29 * H)
            self.assertTrue(all(r.get("other") and r.get("name") is None and r.get("project") is None for r in res_q["alice"]["items"]))

            # 普通用户按他人项目筛选：零侧信道泄露（必须返回 0 条）
            st_flt, _, b_flt = _http_get(base, "/api/pool/a100/queue.json?project=p-bob", tok=tokens["alice"])
            self.assertEqual(st_flt, 200)
            self.assertEqual(json.loads(b_flt)["total"], 0)
