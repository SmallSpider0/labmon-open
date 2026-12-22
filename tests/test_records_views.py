"""#939 记录页默认关键视图（view=key）、统一可见性 Facet 计数、双序零串缓存与撤权回归测试。"""
from __future__ import annotations

from collections import Counter
import http.client
import json
import os
import sys
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("LABMON_NO_NOTIFY", "1")
os.environ.setdefault("LABMON_NO_KEYCHAIN", "1")
os.environ.setdefault("LABMON_LAN", "off")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from labmon import projects as PJ  # noqa: E402
from labmon import records as RC  # noqa: E402
from labmon import serve as S  # noqa: E402
from labmon import state as ST  # noqa: E402
from labmon import store as DB  # noqa: E402
from labmon import users as U  # noqa: E402
from tests import fixtures as FX  # noqa: E402
from tests.sizes import MediumTest, SmallTest  # noqa: E402


def _http_json(host: str, port: int, path: str, tok: str, headers: dict | None = None,
               *, method: str = "GET", body_obj: dict | None = None) -> tuple[int, dict, dict]:
    conn = http.client.HTTPConnection(host, port, timeout=10)
    try:
        hdrs = {"Authorization": f"Bearer {tok}"}
        if headers:
            hdrs.update(headers)
        raw_req = None
        if body_obj is not None:
            raw_req = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        conn.request(method, path, body=raw_req, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        body = json.loads(raw.decode("utf-8")) if raw else {}
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
    finally:
        conn.close()


class RecordsViewUnitTest(SmallTest):
    """#939 纯视图判定、SQL 下推等价性、Facet 增量计数与 CLI 兼容测试。"""

    def setUp(self):
        FX.isolated(self)
        with RC._CAT_LOCK:
            RC._CAT_ACC.clear()

    def test_view_matches_and_sql_filter_equivalence(self):
        """全部已登记 kind 与未知 kind 在 view_matches 与 SQL _view_kind_filter 下语义完全一致。"""
        all_kinds = [*RC.EVENT_KINDS.keys(), "future_unknown_kind"]
        t0 = 1760000000
        # report / notify 只落在 events 表（无 out_cats 时会跳过 hostlog），其余 kind 照常写 hostlog 验证 SQL 下推等价
        ev_only = {"report", *RC.NOTIFY_KINDS}
        RC.log_events([{"kind": k, "msg": f"m-{k}"} for k in all_kinds if k in ev_only], t=t0)
        DB.keep_hostlog("h1", [{"t": t0 + i, "kind": k, "msg": f"m-{k}"} for i, k in enumerate(all_kinds) if k not in ev_only], keep_s=RC.EVENT_KEEP_S, t=t0 + 1000)
        for v in RC.RECORD_VIEWS:
            expected = {k for k in all_kinds if RC.view_matches(k, v)}
            got = {e["kind"] for e in RC.records(view=v)}
            self.assertEqual(got, expected, f"view={v} SQL 下推与 view_matches 不一致")
        self.assertNotIn("wait", {e["kind"] for e in RC.records(view="key")})
        for hi in ("dep", "gate", "failcnt", "kill", "queue_edit", "override", "qend", "failed"):
            self.assertIn(hi, {e["kind"] for e in RC.records(view="key")})
        self.assertIn("wait", {e["kind"] for e in RC.records(view="all")})
        with self.assertRaises(ValueError):
            RC.records(view="bogus")

    def test_high_noise_key_view_facets_and_cli_compat(self):
        """大量 wait 噪音下 view=key 首屏直出高价值事件，增量与流式 Facet 一致，CLI project_rows 兼容。"""
        t0 = 1760010000
        RC.log_events([
            {"kind": "host_down", "host": "h1", "msg": "h1 掉线"},
            {"kind": "op_done", "host": "h1", "msg": "续租完成"},
            {"kind": "config", "host": "h1", "msg": "改配置"},
        ], t=t0)
        hl_rows = [{"t": t0 + 10 + i, "kind": "wait", "project": "p1", "msg": f"等待 {i}"} for i in range(60)]
        hl_rows.append({"t": t0 + 5, "kind": "dep", "project": "p1", "msg": "依赖死锁"})
        DB.keep_hostlog("h1", hl_rows, keep_s=RC.EVENT_KEEP_S, t=t0 + 100)
        c_key, v_key = Counter(), Counter()
        rows_key = RC.records(view="key", limit=10, out_cats=c_key, out_views=v_key)
        self.assertEqual({e["kind"] for e in rows_key}, {"host_down", "op_done", "config", "dep"})
        self.assertEqual((v_key["key"], v_key["all"], c_key["queue"]), (4, 64, 1))
        c_all, v_all = Counter(), Counter()
        rows_all = RC.records(view="all", out_cats=c_all, out_views=v_all)
        self.assertEqual((len(rows_all), c_all["queue"]), (64, 61))
        self.assertEqual(v_all, v_key)
        # 带 q 走流式统计与无 q 增量统计一致
        c_q, v_q = Counter(), Counter()
        RC.records(q="等待", view="key", out_cats=c_q, out_views=v_q)
        self.assertEqual((v_q["key"], v_q["all"], c_q["queue"]), (0, 60, 0))
        # CLI project_rows 默认不丢失原始记录
        cli_rows = RC.project_rows("p1", ["h1"])
        self.assertEqual(len([e for e in cli_rows if e["kind"] == "wait"]), 60)

    def test_sliding_window_reuses_day_buckets_without_evicting_lru(self):
        """#1577：days 滑动窗口复用共享 UTC 日桶缓存，边界半天精确一致且连续多分钟不挤出 since=0。"""
        base = 20_300 * 86400.0
        for d in range(-4, 1):
            t_d = base + d * 86400
            RC.log_events([{"kind": "config", "host": "h1", "msg": f"ev-{d}"}], t=t_d + 100)
            DB.keep_hostlog("h1", [
                {"t": t_d + 100, "kind": "wait", "project": "p1", "msg": f"hl-early-{d}"},
                {"t": t_d + 43200, "kind": "dep", "project": "p1", "msg": f"hl-mid-{d}"},
                {"t": t_d + 86399.5, "kind": "gate", "project": "p1", "msg": f"hl-late-{d}"},
            ], keep_s=RC.EVENT_KEEP_S, t=base + 2 * 86400)
        # 1) 冷启动先查边界半天再查整点与 since=0，结果与逐行全扫严格一致
        for s in (base - 43200, base - 43200 + 1, base - 86400, 0.0):
            c_fast, v_fast, c_slow, v_slow = Counter(), Counter(), Counter(), Counter()
            RC.records(since=s, view="key", out_cats=c_fast, out_views=v_fast)
            RC.records(since=s, view="key", out_cats=c_slow, out_views=v_slow, see=lambda e: True)
            self.assertEqual((c_fast, v_fast), (c_slow, v_slow), f"since={s}")
        self.assertEqual(len(RC._CAT_ACC), 1)
        # 2) 连续 12 分钟变化 since（超出 _CAT_ACC_MAX=8）仍只占 1 个 key，不挤出 since=0
        acc_ref = next(iter(RC._CAT_ACC.values()))
        for m in range(12):
            s = base - 86400 + m * 60 + 123
            c_fast, v_fast, c_slow, v_slow = Counter(), Counter(), Counter(), Counter()
            RC.records(since=s, view="all", out_cats=c_fast, out_views=v_fast)
            RC.records(since=s, view="all", out_cats=c_slow, out_views=v_slow, see=lambda e: True)
            self.assertEqual((c_fast, v_fast), (c_slow, v_slow), f"m={m}")
        self.assertEqual(len(RC._CAT_ACC), 1)
        self.assertIs(next(iter(RC._CAT_ACC.values())), acc_ref)
        # 3) since=0 跨 UTC 零点写入新行，只扫新行且结果与全扫一致
        RC.log_events([{"kind": "host_down", "host": "h1", "msg": "next-day"}], t=base + 86400 + 10)
        c_new, v_new, c_ref, v_ref = Counter(), Counter(), Counter(), Counter()
        with mock.patch.object(DB, "record_rows", wraps=DB.record_rows) as spy:
            RC.records(view="key", out_cats=c_new, out_views=v_new)
        self.assertEqual(spy.call_count, 1)
        RC.records(view="key", out_cats=c_ref, out_views=v_ref, see=lambda e: True)
        self.assertEqual((c_new, v_new), (c_ref, v_ref))

    def test_search_without_cats_early_stops_and_skips_hostlog(self):
        """#1577：无 cats 的列表搜索按 limit 早停，view=report / cat=notify 跳过 hostlog。"""
        t0 = 1760030000
        RC.log_events([
            {"kind": "report", "report_id": "R-1", "reporter": "amy", "msg": "alpha report"},
            {"kind": "notify", "to": "amy", "category": "project_alert", "result": "sent", "msg": "alpha notify"},
            *[{"kind": "config", "host": "h1", "msg": f"alpha cfg {i}"} for i in range(10)],
        ], t=t0)
        DB.keep_hostlog("h1", [{"t": t0 + 10 + i, "kind": "wait", "project": "p1", "msg": f"alpha wait {i}"} for i in range(10)],
                        keep_s=RC.EVENT_KEEP_S, t=t0 + 100)
        real_iter = DB.iter_records_merged
        seen_hl: list[bool] = []

        def spy_iter(**kw):
            seen_hl.append(kw.get("include_hostlog", True))
            return real_iter(**kw)

        with mock.patch.object(DB, "iter_records_merged", side_effect=spy_iter):
            got_r = RC.records(view="report", q="alpha", limit=5)
            got_n = RC.records(cat="notify", q="alpha", limit=5)
            got_q = RC.records(view="all", q="alpha", limit=3)
        self.assertEqual((seen_hl[0], seen_hl[1], seen_hl[2]), (False, False, True))
        self.assertEqual(len(got_r), 1)
        self.assertEqual(len(got_n), 1)
        self.assertEqual(len(got_q), 3)
        # cats_only=True + q 仍扫描 hostlog 精确计数且不返列表
        c_only, v_only = Counter(), Counter()
        self.assertEqual(RC.records(view="report", q="alpha", out_cats=c_only, out_views=v_only, cats_only=True), [])
        self.assertEqual((c_only["report"], v_only["all"]), (1, 22))


class RecordsHttpPrivacyAndCacheTest(MediumTest):
    """#939 HTTP /records.json 默认关键视图、双序零串缓存、管理员私有机边界与撤权测试。"""

    def setUp(self):
        root = FX.isolated(self, primary=True)
        with RC._CAT_LOCK:
            RC._CAT_ACC.clear()
        with S._RESP_CACHE_LOCK:
            S._RECORDS_CACHE.clear()
        self.srv = FX.board(self, scopes=("read",), name="boss", role="admin")
        self.port = self.srv.server_address[1]
        self._seed_users_hosts_and_events(root)

    def _seed_users_hosts_and_events(self, root: Path):
        self.tok_boss = FX.make_token("boss", "admin", ("read",))
        self.tok_amy = FX.make_token("amy", "user", ("read",))
        self.tok_bob = FX.make_token("bob", "user", ("read",))
        (root / "hosts.toml").write_text(
            '[[hosts]]\nid = "pub1"\nlabel = "公共机"\nssh = "pub1"\nusers = ["amy", "bob"]\n'
            '[[hosts]]\nid = "amy-pc"\nlabel = "Amy私有机"\nssh = "amy-pc"\nowner = "amy"\naccess = "private"\nmode = "standalone"\n'
            '[[hosts]]\nid = "bob-pc"\nlabel = "Bob私有机"\nssh = "bob-pc"\nowner = "bob"\naccess = "private"\nmode = "standalone"\n',
            encoding="utf-8",
        )
        PJ.put_config("pa", 'id = "pa"\ntitle = "PA"\n', {}, owner="amy")
        PJ.put_config("pb", 'id = "pb"\ntitle = "PB"\n', {}, owner="bob")
        ST.write_atomic(ST.state_dir() / "snapshot.json", json.dumps({
            "generated": 1760020000,
            "hosts": [{"id": "pub1", "label": "公共机"}, {"id": "amy-pc", "owner": "amy", "access": "private"}, {"id": "bob-pc", "owner": "bob", "access": "private"}],
            "projects": [{"id": "pa"}, {"id": "pb"}],
        }))
        t0 = 1760020000
        RC.log_events([
            {"kind": "op_done", "host": "pub1", "msg": "公共机续租完成"},
            {"kind": "host_down", "host": "pub1", "msg": "公共机掉线"},
            {"kind": "host_down", "host": "amy-pc", "msg": "amy私有机掉线"},
            {"kind": "disk", "host": "amy-pc", "msg": "amy私有机磁盘满"},
            {"kind": "guard_start", "host": "bob-pc", "msg": "bob私有机保活"},
            {"kind": "report", "report_id": "R-amy", "reporter": "amy", "msg": "R-amy · amy：问题"},
            {"kind": "notify", "to": "amy", "category": "project_alert", "result": "sent", "sent": True, "msg": "推给amy"},
            {"kind": "notify", "to": "bob", "category": "project_alert", "result": "sent", "sent": True, "msg": "推给bob"},
        ], t=t0)
        DB.keep_hostlog("pub1", [
            {"t": t0 + 1, "kind": "wait", "project": "pa", "msg": "pa等卡"},
            {"t": t0 + 2, "kind": "dep", "project": "pa", "msg": "pa依赖死锁"},
            {"t": t0 + 3, "kind": "wait", "project": "pb", "msg": "pb等卡"},
            {"t": t0 + 4, "kind": "kill", "project": "pb", "msg": "pb人工终止"},
        ], keep_s=RC.EVENT_KEEP_S, t=t0 + 10)
        DB.keep_hostlog("amy-pc", [{"t": t0 + 5, "kind": "wait", "project": "pa", "msg": "amy私有机等卡"}], keep_s=RC.EVENT_KEEP_S, t=t0 + 10)

    def test_http_default_key_view_compat_and_validation(self):
        """默认 /records.json 为 view=key，cat= 兼容 view=all，days/since 与非法参数校验准确。"""
        st, _, d_key = _http_json("127.0.0.1", self.port, "/records.json?cats=1", self.tok_amy)
        self.assertEqual((st, d_key["view"]), (200, "key"))
        self.assertNotIn("wait", [r["kind"] for r in d_key["rows"]])
        self.assertEqual(d_key["views"]["all"] - d_key["views"]["key"], 2)
        st, _, d_all = _http_json("127.0.0.1", self.port, "/records.json?view=all&cats=1", self.tok_amy)
        self.assertEqual((st, d_all["view"]), (200, "all"))
        self.assertEqual(len([r for r in d_all["rows"] if r["kind"] == "wait"]), 2)
        st, _, d_qcat = _http_json("127.0.0.1", self.port, "/records.json?cat=queue", self.tok_amy)
        self.assertEqual((st, d_qcat["view"]), (200, "all"))
        self.assertEqual(len([r for r in d_qcat["rows"] if r["kind"] == "wait"]), 2)
        st, _, d_days = _http_json("127.0.0.1", self.port, "/records.json?days=1", self.tok_amy)
        self.assertEqual(st, 200)
        self.assertGreater(d_days.get("since", 0), 0)
        for bad in ("/records.json?view=bad", "/records.json?days=0", "/records.json?days=999", "/records.json?since=-1"):
            self.assertEqual(_http_json("127.0.0.1", self.port, bad, self.tok_amy)[0], 400)

    def test_dual_order_facet_zero_leak_and_admin_private_host(self):
        """双序（先管后普、先普后管）下行/Facet 计数/ETag 严格隔离，管理员看不到他人私有机含 disk/keepalive。"""
        def check_once():
            s_b, h_b, d_b = _http_json("127.0.0.1", self.port, "/records.json?view=all&cats=1", self.tok_boss)
            s_a, h_a, d_a = _http_json("127.0.0.1", self.port, "/records.json?view=all&cats=1", self.tok_amy)
            s_o, _, d_o = _http_json("127.0.0.1", self.port, "/records.json?view=all&cats=1", self.tok_bob)
            self.assertEqual((s_b, s_a, s_o), (200, 200, 200))
            self.assertNotEqual(h_b.get("etag"), h_a.get("etag"))
            self.assertTrue(all(r.get("host") not in ("amy-pc", "bob-pc") for r in d_b["rows"]))
            self.assertEqual((sum(d_b["cats"].values()), d_b["views"]["all"]), (len(d_b["rows"]), len(d_b["rows"])))
            self.assertTrue(all(r.get("host") != "bob-pc" and r.get("project") != "pb" and r.get("to") != "bob" for r in d_a["rows"]))
            self.assertEqual((sum(d_a["cats"].values()), d_a["views"]["all"]), (len(d_a["rows"]), len(d_a["rows"])))
            self.assertTrue(all(r.get("host") != "amy-pc" and r.get("project") != "pa" and r.get("to") != "amy" for r in d_o["rows"]))
            self.assertEqual((sum(d_o["cats"].values()), d_o["views"]["all"]), (len(d_o["rows"]), len(d_o["rows"])))
        check_once()
        with S._RESP_CACHE_LOCK:
            S._RECORDS_CACHE.clear()
        _http_json("127.0.0.1", self.port, "/records.json?view=all&cats=1", self.tok_amy)
        check_once()

    def test_revocation_and_mid_request_permission_change(self):
        """撤权后缓存立即失效；请求计算中途发生撤权时不写缓存且直接拒绝返回旧数据。"""
        self.assertEqual(_http_json("127.0.0.1", self.port, "/records.json?cats=1", self.tok_bob)[0], 200)
        orig_records = S.records
        revoked = {"done": False}

        def _revoke_mid(*a, **kw):
            res = orig_records(*a, **kw)
            if not revoked["done"]:
                revoked["done"] = True
                with mock.patch.object(U, "_log", lambda msg: None):
                    U.remove("bob", "boss")
            return res

        with S._RESP_CACHE_LOCK:
            S._RECORDS_CACHE.clear()
        with mock.patch.object(S, "records", side_effect=_revoke_mid):
            st2, _, _ = _http_json("127.0.0.1", self.port, "/records.json?cats=1", self.tok_bob)
        self.assertEqual(st2, 401)
        self.assertEqual(_http_json("127.0.0.1", self.port, "/records.json?cats=1", self.tok_bob)[0], 401)

    def test_cats_only_endpoint_matches_cats_and_isolates_roles(self):
        """#1577：/records.json?cats_only=1 仅返计数、与 cats=1 一致、忽略列表子筛选且严格隔离权限。"""
        s_full, _, d_full = _http_json("127.0.0.1", self.port, "/records.json?view=all&cats=1", self.tok_boss)
        s_only, _, d_only = _http_json("127.0.0.1", self.port, "/records.json?view=all&cats_only=1&limit=1&before=999", self.tok_boss)
        self.assertEqual((s_full, s_only), (200, 200))
        self.assertNotIn("rows", d_only)
        self.assertNotIn("more", d_only)
        self.assertEqual((d_only["view"], d_only["cats"], d_only["views"]), (d_full["view"], d_full["cats"], d_full["views"]))
        # 相同筛选下带不同 limit/before/pending/to 命中同一响应缓存，不重复扫库
        with mock.patch.object(S, "records", side_effect=AssertionError("cats_only 应复用忽略子筛选的缓存")):
            st_hit, _, d_hit = _http_json("127.0.0.1", self.port, "/records.json?view=all&cats_only=1&limit=50&pending=1&to=amy", self.tok_boss)
        self.assertEqual((st_hit, d_hit), (200, d_only))
        # 普通用户视角与管理员严格隔离；days 返回 since；非法值返回 400
        _, _, d_amy_full = _http_json("127.0.0.1", self.port, "/records.json?view=all&cats=1", self.tok_amy)
        _, _, d_amy_only = _http_json("127.0.0.1", self.port, "/records.json?view=all&cats_only=1", self.tok_amy)
        self.assertEqual((d_amy_only["cats"], d_amy_only["views"]), (d_amy_full["cats"], d_amy_full["views"]))
        self.assertNotEqual(d_amy_only["views"]["all"], d_only["views"]["all"])
        s_days, _, d_days = _http_json("127.0.0.1", self.port, "/records.json?days=1&cats_only=1", self.tok_amy)
        self.assertEqual(s_days, 200)
        self.assertGreater(d_days.get("since", 0), 0)
        self.assertEqual(_http_json("127.0.0.1", self.port, "/records.json?cats_only=bad", self.tok_amy)[0], 400)


class ReportSummaryAndViewTest(MediumTest):
    """#1186 问题报告摘要权限隔离、提交/处置缓存实时联动与记录页 report 视图/待处理筛选测试。"""

    def setUp(self):
        root = FX.isolated(self, primary=True)
        with RC._CAT_LOCK:
            RC._CAT_ACC.clear()
        with S._RESP_CACHE_LOCK:
            S._OVERVIEW_CACHE.clear()
            S._RECORDS_CACHE.clear()
        self.srv = FX.board(self, scopes=("admin",), name="boss", role="admin")
        self.port = self.srv.server_address[1]
        self.tok_boss = FX.make_token("boss", "admin", ("admin",))
        self.tok_amy = FX.make_token("amy", "user", ("project",))
        self.tok_bob = FX.make_token("bob", "user", ("project",))
        self.tok_carol = FX.make_token("carol", "user", ("read",))
        (root / "hosts.toml").write_text(
            '[[hosts]]\nid = "pub1"\nlabel = "公共机"\nssh = "pub1"\nusers = ["amy", "bob"]\n',
            encoding="utf-8",
        )
        ST.write_atomic(ST.state_dir() / "snapshot.json", json.dumps({
            "generated": 1760020000,
            "hosts": [{"id": "pub1", "label": "公共机"}],
            "projects": [],
        }))

    def test_overview_reports_summary_isolation_and_live_invalidation(self):
        """管理员看全站计数、普通用户仅看本人计数且零泄露；提交与处置后 /overview.json 缓存实时失效。"""
        st0, _, ov0 = _http_json("127.0.0.1", self.port, "/overview.json", self.tok_boss)
        self.assertEqual((st0, ov0["reports_summary"]), (200, {"pending": 0, "total": 0}))
        s1, _, r1 = _http_json("127.0.0.1", self.port, "/api/report", self.tok_amy,
                               method="POST", body_obj={"title": "amy 报告 1", "evidence": "证据 A"})
        s2, _, r2 = _http_json("127.0.0.1", self.port, "/api/report", self.tok_bob,
                               method="POST", body_obj={"title": "bob 报告 1", "evidence": "证据 B"})
        self.assertEqual((s1, s2), (201, 201))
        _, _, ov_boss = _http_json("127.0.0.1", self.port, "/overview.json", self.tok_boss)
        _, _, ov_amy = _http_json("127.0.0.1", self.port, "/overview.json", self.tok_amy)
        _, _, ov_carol = _http_json("127.0.0.1", self.port, "/overview.json", self.tok_carol)
        self.assertEqual(ov_boss["reports_summary"], {"pending": 2, "total": 2})
        self.assertEqual(ov_amy["reports_summary"], {"pending": 1, "total": 1})
        self.assertEqual(ov_carol["reports_summary"], {"pending": 0, "total": 0})
        st_tr, _, tr = _http_json("127.0.0.1", self.port, "/api/report/triage", self.tok_boss,
                                  method="POST", body_obj={"report_id": r1["report_id"], "status": "accepted", "issue": 1186})
        self.assertEqual((st_tr, tr["reports_summary"]), (200, {"pending": 1, "total": 2}))
        _, _, ov_boss2 = _http_json("127.0.0.1", self.port, "/overview.json", self.tok_boss)
        _, _, ov_amy2 = _http_json("127.0.0.1", self.port, "/overview.json", self.tok_amy)
        _, _, ov_bob2 = _http_json("127.0.0.1", self.port, "/overview.json", self.tok_bob)
        self.assertEqual(ov_boss2["reports_summary"], {"pending": 1, "total": 2})
        self.assertEqual(ov_amy2["reports_summary"], {"pending": 0, "total": 1})
        self.assertEqual(ov_bob2["reports_summary"], {"pending": 1, "total": 1})
        self.assertTrue(r2["report_id"].startswith("R-"))

    def test_records_report_view_and_pending_filter(self):
        """/records.json?view=report 与 pending=1 精确筛选待处理、兼容 cat=report 且按角色严格隔离。"""
        _, _, r1 = _http_json("127.0.0.1", self.port, "/api/report", self.tok_amy,
                              method="POST", body_obj={"title": "amy 待处理", "evidence": "e1"})
        _, _, r2 = _http_json("127.0.0.1", self.port, "/api/report", self.tok_amy,
                              method="POST", body_obj={"title": "amy 已采纳", "evidence": "e2"})
        _, _, r3 = _http_json("127.0.0.1", self.port, "/api/report", self.tok_bob,
                              method="POST", body_obj={"title": "bob 待处理", "evidence": "e3"})
        _http_json("127.0.0.1", self.port, "/api/report/triage", self.tok_boss,
                   method="POST", body_obj={"report_id": r2["report_id"], "status": "accepted", "issue": 99})
        s_all, _, d_all = _http_json("127.0.0.1", self.port, "/records.json?view=report&cats=1", self.tok_boss)
        s_pend, _, d_pend = _http_json("127.0.0.1", self.port, "/records.json?view=report&pending=1&cats=1", self.tok_boss)
        s_cat, _, d_cat = _http_json("127.0.0.1", self.port, "/records.json?cat=report", self.tok_amy)
        s_ap, _, d_ap = _http_json("127.0.0.1", self.port, "/records.json?view=report&pending=1", self.tok_amy)
        self.assertEqual((s_all, s_pend, s_cat, s_ap), (200, 200, 200, 200))
        self.assertEqual({x["report_id"] for x in d_all["rows"]}, {r1["report_id"], r2["report_id"], r3["report_id"]})
        self.assertEqual({x["report_id"] for x in d_pend["rows"]}, {r1["report_id"], r3["report_id"]})
        self.assertEqual(d_pend["views"]["report"], 3)
        self.assertEqual((d_cat["view"], {x["report_id"] for x in d_cat["rows"]}), ("report", {r1["report_id"], r2["report_id"]}))
        self.assertEqual({x["report_id"] for x in d_ap["rows"]}, {r1["report_id"]})
        self.assertEqual(_http_json("127.0.0.1", self.port, "/records.json?view=report&pending=bad", self.tok_boss)[0], 400)
