"""#968 回归测试：响应缓存写回完整签名复核、请求中途撤权/降权保护、双序权限隔离与 worker zipapp DEFLATE 9 / 去冗余二次压缩。"""
from __future__ import annotations

import base64
import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

from labmon import colab_launch as CL
from labmon import disk as DK
from labmon import labmon_ephemeral as LE
from labmon import lease as LS
from labmon import projects as PJ
from labmon import serve as SV
from labmon import users as U
from labmon import workerctl as W
from tests import fixtures
from tests._worker_bundle import worker_bundle
from tests.sizes import MediumTest, SmallTest


def _clear_all_resp_caches() -> None:
    caches = (
        SV._OVERVIEW_CACHE, SV._PROJ_SNAP_CACHE, SV._HTML_CACHE, SV._RECORDS_CACHE,
        SV._EVENTS_RESP_CACHE, SV._HOST_SERIES_CACHE, SV._POOL_SERIES_CACHE, SV._POOL_QUEUE_CACHE, SV._OVERVIEW_OCC_CACHE, SV._DISK_DETAIL_CACHE,
    )
    with SV._RESP_CACHE_LOCK:
        for c in caches:
            c.clear()


def _http_req(base: str, path: str, *, tok: str) -> tuple[int, bytes]:
    req = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {tok}"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _init_state(td: str) -> tuple[Path, Path, dict[str, str]]:
    root = Path(td)
    ov_dir = root / "overview"
    ov_dir.mkdir(parents=True, exist_ok=True)
    hf = root / "hosts.toml"
    env = {
        "LABMON_STATE": str(root),
        "LABMON_HOSTS": str(hf),
        "LABMON_NO_NOTIFY": "1",
        "LABMON_NO_KEYCHAIN": "1",
        "LABMON_LAN": "off",
    }
    with mock.patch.dict(os.environ, env):
        fixtures.add_account("boss", "admin", "test", t=1700000000, person="Boss")
        fixtures.add_account("alice", "user", "test", t=1700000001, person="Alice")
    hf.write_text(
        '[[hosts]]\nid = "pub-1"\nssh = "u@203.0.113.10"\nowner = "public"\nusers = ["alice"]\n'
        '[[hosts]]\nid = "adm-only"\nssh = "u@203.0.113.11"\nowner = "boss"\n',
        encoding="utf-8",
    )
    snap = {
        "generated": 1700000000,
        "lan": False,
        "hosts": [
            {"id": "pub-1", "label": "pub-1", "ok": True, "owner": "public", "users": ["alice"], "gpus": [], "jobs": []},
            {"id": "adm-only", "label": "adm-only", "ok": True, "owner": "boss", "gpus": [], "jobs": []},
        ],
        "projects": [],
        "disk": {},
    }
    (ov_dir / "snapshot.json").write_text(json.dumps(snap), encoding="utf-8")
    return root, hf, env


class TestOverviewCacheRecheck(SmallTest):
    """覆盖 _overview_packed 8 维签名写回复核、请求中途撤权与降权保护。"""

    def test_overview_cache_rejects_stale_writeback_on_all_8_dims(self):
        """计算中途任一维度变化（8 维逐一验证）均绝不将旧投影写入 _OVERVIEW_CACHE。"""
        with tempfile.TemporaryDirectory() as td:
            root, hf, env = _init_state(td)
            ov_snap = root / "overview" / "snapshot.json"
            with mock.patch.dict(os.environ, env):
                tok = U.token_add("boss", "t", ["read", "admin"])[0]
                who = U.ident({"Authorization": f"Bearer {tok}"})
                dims = (
                    ("snap", lambda: ov_snap.write_text(ov_snap.read_text() + " ", encoding="utf-8")),
                    ("hosts", lambda: hf.write_text(hf.read_text() + "\n# changed\n", encoding="utf-8")),
                    ("users", lambda: fixtures.add_account("bob", "user", "test", t=1700000002, person="Bob")),
                    ("proj_file", lambda: PJ._file().write_text(f'{{"t":{time.time()}}}\n', encoding="utf-8")),
                    ("proj_reg", lambda: (PJ.root() / "p_new").mkdir(parents=True, exist_ok=True)),
                    ("colab", lambda: (
                        __import__("labmon.colabpool", fromlist=["_legacy_user_file"])._legacy_user_file("boss").parent.mkdir(parents=True, exist_ok=True),
                        __import__("labmon.colabpool", fromlist=["_legacy_user_file"])._legacy_user_file("boss").write_text('{"cu":12.5}', encoding="utf-8"),
                    )),
                    ("lease", lambda: LS._file().write_text(f'{{"t":{time.time()}}}\n', encoding="utf-8")),
                    ("owners", lambda: (DK._f("owners.json").parent.mkdir(parents=True, exist_ok=True), DK._f("owners.json").write_text('{"owners":{"dir1":"boss"}}', encoding="utf-8"))),
                )
                for name, mutate in dims:
                    _clear_all_resp_caches()
                    calls = {"n": 0}
                    orig_view = U.view

                    def wrapped(u, s, _m=mutate, _n=name, **kw):
                        calls["n"] += 1
                        res = orig_view(u, s, **kw)
                        if calls["n"] == 1:
                            _m()
                            res = {**res, "_stale_marker": _n}
                        return res

                    with mock.patch.object(U, "view", side_effect=wrapped):
                        packed = SV._overview_packed(who)
                    self.assertIsNotNone(packed, name)
                    self.assertEqual(calls["n"], 2, f"{name} 变化后应触发一次重算")
                    self.assertNotIn("_stale_marker", json.loads(SV._packed_raw(packed).decode("utf-8")), name)
                    cached_raw = SV._packed_raw(next(iter(SV._OVERVIEW_CACHE.values()))[1]).decode("utf-8")
                    self.assertNotIn("_stale_marker", json.loads(cached_raw), name)

    def test_overview_cache_midflight_revoke_denies_and_no_writeback(self):
        """请求中途吊销令牌：抛出 Denied(401) 且零陈旧缓存写回。"""
        with tempfile.TemporaryDirectory() as td:
            _, _, env = _init_state(td)
            with mock.patch.dict(os.environ, env):
                tok = U.token_add("alice", "t", ["read"])[0]
                who = U.ident({"Authorization": f"Bearer {tok}"})
                _clear_all_resp_caches()
                orig_view = U.view

                def revoke_midflight(u, s, **kw):
                    res = orig_view(u, s, **kw)
                    U.revoke("alice", "boss")
                    return res

                with mock.patch.object(U, "view", side_effect=revoke_midflight):
                    with self.assertRaises(U.Denied) as ctx:
                        SV._overview_packed(who)
                self.assertEqual(ctx.exception.code, 401)
                self.assertEqual(len(SV._OVERVIEW_CACHE), 0)

    def test_overview_cache_midflight_demote_switches_role_and_no_cross_cache(self):
        """管理员请求中途降权为普通用户：按最新角色重算且不污染 admin 逻辑键缓存。"""
        with tempfile.TemporaryDirectory() as td:
            _, _, env = _init_state(td)
            with mock.patch.dict(os.environ, env):
                fixtures.add_account("boss2", "admin", "test", t=1700000001, person="Boss2")
                tok = U.token_add("boss", "t", ["read", "admin"])[0]
                who = U.ident({"Authorization": f"Bearer {tok}"})
                _clear_all_resp_caches()
                seen_roles: list[str] = []
                orig_view = U.view

                def demote_midflight(u, s, **kw):
                    seen_roles.append(u.role)
                    res = orig_view(u, s, **kw)
                    if len(seen_roles) == 1:
                        U.set_role("boss", "user", "boss2")
                    return res

                with mock.patch.object(U, "view", side_effect=demote_midflight):
                    packed = SV._overview_packed(who)
                self.assertIsNotNone(packed)
                self.assertEqual(seen_roles, ["admin", "user"])
                keys = list(SV._OVERVIEW_CACHE.keys())
                self.assertEqual(len(keys), 1)
                self.assertEqual(keys[0][3], "user")

    def test_second_round_demote_after_lease_change_never_leaks_admin_host(self):
        """首轮租约变化触发重算、第二轮管理员降权：绝不返回 adm-only 主机，只返回最新普通用户视图。"""
        with tempfile.TemporaryDirectory() as td:
            _, _, env = _init_state(td)
            with mock.patch.dict(os.environ, env):
                fixtures.add_account("boss2", "admin", "test", t=1700000001, person="Boss2")
                tok = U.token_add("boss", "t", ["read", "admin"])[0]
                who = U.ident({"Authorization": f"Bearer {tok}"})
                _clear_all_resp_caches()
                calls = {"n": 0}
                orig_view = U.view

                def hook(u, s, **kw):
                    calls["n"] += 1
                    res = orig_view(u, s, **kw)
                    if calls["n"] == 1:
                        LS._file().write_text('{"t":1}\n', encoding="utf-8")
                    elif calls["n"] == 2:
                        U.set_role("boss", "user", "boss2")
                    return res

                with mock.patch.object(U, "view", side_effect=hook):
                    packed, final_who = SV._overview_packed_with_ident(who)
                self.assertIsNotNone(packed)
                self.assertEqual(final_who.role, "user")
                self.assertEqual(calls["n"], 3)
                hids = {h["id"] for h in json.loads(SV._packed_raw(packed).decode("utf-8")).get("hosts", [])}
                self.assertNotIn("pub-1", hids)
                self.assertEqual([k[3] for k in SV._OVERVIEW_CACHE.keys()], ["user"])

    def test_persistent_perm_churn_exhausting_retries_rejects_503_no_stale_bytes(self):
        """连续 3 轮均发生权限变化时抛 Denied(503) 且零缓存写回；仅非权限变化则安全返回且不写缓存。"""
        with tempfile.TemporaryDirectory() as td:
            _, hf, env = _init_state(td)
            with mock.patch.dict(os.environ, env):
                fixtures.add_account("boss2", "admin", "test", t=1700000001, person="Boss2")
                tok = U.token_add("boss", "t", ["read", "admin"])[0]
                who = U.ident({"Authorization": f"Bearer {tok}"})
                _clear_all_resp_caches()
                orig_view = U.view
                step = {"n": 0}

                def perm_churn(u, s, **kw):
                    step["n"] += 1
                    res = orig_view(u, s, **kw)
                    if step["n"] < 3:
                        hf.write_text(hf.read_text() + f"\n# r{step['n']}\n", encoding="utf-8")
                    else:
                        U.set_role("boss", "user", "boss2")
                    return res

                with mock.patch.object(U, "view", side_effect=perm_churn):
                    with self.assertRaises(U.Denied) as ctx:
                        SV._overview_packed(who)
                self.assertEqual(ctx.exception.code, 503)
                self.assertEqual(len(SV._OVERVIEW_CACHE), 0)

                # 仅非权限维度（lease）连续 3 轮变化：不误抛 503，返回最新结果且不写回缓存
                tok2 = U.token_add("boss2", "t2", ["read", "admin"])[0]
                who2 = U.ident({"Authorization": f"Bearer {tok2}"})
                n_lease = {"n": 0}

                def lease_churn(u, s, **kw):
                    n_lease["n"] += 1
                    res = orig_view(u, s, **kw)
                    LS._file().write_text(f'{{"n":{n_lease["n"]}}}\n', encoding="utf-8")
                    return res

                with mock.patch.object(U, "view", side_effect=lease_churn):
                    packed2 = SV._overview_packed(who2)
                self.assertIsNotNone(packed2)
                self.assertEqual(n_lease["n"], 3)
                self.assertEqual(len(SV._OVERVIEW_CACHE), 0)


class TestOverviewCacheDualOrderHTTP(MediumTest):
    """真实本地 HTTP 服务下的双序权限隔离与中途撤权回归验证。"""

    def test_dual_order_and_midflight_revoke_http(self):
        """先管后普 + 先普后管零串缓存，中途撤权 HTTP 立即返回 401 且零缓存写入。"""
        with tempfile.TemporaryDirectory() as td:
            _, _, env = _init_state(td)
            with mock.patch.dict(os.environ, env):
                tok_boss = U.token_add("boss", "tb", ["read", "admin"])[0]
                tok_alice = U.token_add("alice", "ta", ["read"])[0]
                srv = SV.Server(("127.0.0.1", 0), projects=[])
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                try:
                    for order in ((tok_boss, tok_alice), (tok_alice, tok_boss)):
                        _clear_all_resp_caches()
                        for tk in order:
                            st, body = _http_req(base, "/overview.json", tok=tk)
                            self.assertEqual(st, 200)
                            hids = {h["id"] for h in json.loads(body).get("hosts", [])}
                            self.assertEqual("adm-only" in hids, tk == tok_boss)
                    _clear_all_resp_caches()
                    orig_view = U.view

                    def revoke_on_view(u, s, **kw):
                        res = orig_view(u, s, **kw)
                        if u.name == "alice":
                            U.revoke("alice", "boss")
                        return res

                    with mock.patch.object(U, "view", side_effect=revoke_on_view):
                        st, _ = _http_req(base, "/overview.json", tok=tok_alice)
                    self.assertEqual(st, 401)
                    self.assertEqual(len(SV._OVERVIEW_CACHE), 0)
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_other_vis_caches_midflight_revoke_http(self):
        """/api/disk/detail.json、/api/overview/occ.json、/records.json 中途撤权返回 401 且零陈旧写回。"""
        with tempfile.TemporaryDirectory() as td:
            _, _, env = _init_state(td)
            with mock.patch.dict(os.environ, env):
                srv = SV.Server(("127.0.0.1", 0), projects=[])
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                cases = (
                    ("/api/disk/detail.json", U, "view_disk", SV._DISK_DETAIL_CACHE),
                    ("/api/overview/occ.json?days=7", U, "view_occ", SV._OVERVIEW_OCC_CACHE),
                    ("/records.json?limit=10", SV, "records", SV._RECORDS_CACHE),
                )
                try:
                    for path, mod, attr, cache in cases:
                        tok = U.token_add("alice", f"t-{attr}", ["read"])[0]
                        _clear_all_resp_caches()
                        orig = getattr(mod, attr)

                        def hook(*a, _orig=orig, **kw):
                            res = _orig(*a, **kw)
                            U.revoke("alice", "boss")
                            return res

                        with mock.patch.object(mod, attr, side_effect=hook):
                            st, _ = _http_req(base, path, tok=tok)
                        self.assertEqual(st, 401, path)
                        self.assertEqual(len(cache), 0, path)
                finally:
                    srv.shutdown()
                    srv.server_close()


class TestZipappDeflate9AndColabB64(MediumTest):
    """验证 worker zipapp 显式 DEFLATE 9 体积达标且 colab_launch 去冗余二次 zlib.compress 自洽。"""

    @unittest.skipUnless(os.name == "posix", "共享只读包使用文件锁")
    def test_session_bundle_tracks_content_and_bypasses_committed(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, LABMON_TEST_BUNDLE_DIR=td), \
                mock.patch.object(W, "HERE", Path(td)), mock.patch.object(W, "worker_zipapp_bytes", side_effect=[b"a", b"b", b"c"]) as build:
            source = Path(td) / "probe.py"
            source.write_bytes(b"x")
            self.assertEqual(worker_bundle(), b"a")
            self.assertEqual(worker_bundle(), b"a")
            source.write_bytes(b"y")
            self.assertEqual(worker_bundle(), b"b")
            self.assertEqual(worker_bundle(from_committed=True), b"c")
            build.assert_called_with(from_committed=True)
            self.assertEqual(worker_bundle(), b"b")
            self.assertEqual(build.call_count, 3)

    def test_worker_zipapp_deflate9_size_and_b64_roundtrip(self):
        raw = worker_bundle()
        self.assertLessEqual(len(raw), W.WORKER_ZIPAPP_MAX_BYTES, f"DEFLATE 9 打包后超出安全上限 {W.WORKER_ZIPAPP_MAX_BYTES} B：{len(raw)}")
        buf6 = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zin, \
                zipfile.ZipFile(buf6, "w", compression=zipfile.ZIP_DEFLATED) as z6:
            for info in zin.infolist():
                zi = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.external_attr = info.external_attr
                z6.writestr(zi, zin.read(info.filename))
        self.assertLess(len(raw), len(buf6.getvalue()), "DEFLATE 9 产物应严格小于默认等级 6")

        with mock.patch.object(W, "worker_zipapp_bytes", return_value=raw) as build:
            blob = CL._worker_zipapp_blob()
        build.assert_called_once_with()
        self.assertEqual(base64.b64decode(blob), raw)
        with tempfile.TemporaryDirectory() as td:
            zpath = Path(td) / "labmon_colab.pyz"
            log = Path(td) / "run.log"
            fake_proc = mock.Mock(pid=4242)
            with mock.patch("subprocess.Popen", return_value=fake_proc) as popen:
                res = LE.launch_detached({
                    "zipapp_path": str(zpath),
                    "zipapp_b64": blob,
                    "argv": ["ephemeral", "--help"],
                    "log": str(log),
                })
            self.assertNotIn("error", res)
            self.assertEqual(res["pid"], 4242)
            self.assertEqual(zpath.read_bytes(), raw)
            popen.assert_called_once()
