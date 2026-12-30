"""共有型算力池（#212 PR 2）与旧借用池防回归（PR 1）离线测试：
- 旧借用推广型算力池字段（lend / lend_hours / borrow_pool）与旧路由彻底移除；
- `[pools.<id>]` 多池配置强校验（非法 id、重名、非 share_host、独立机、借用机、跨 worker_home、单机双池互斥、默认池解析、exclusive 缺省 true）；
- 权限与隐私隔离（池成员 / 通配 * / 非成员 / 管理员、pool.summary 脱敏、kind=pool 归 sched 分类且按本人项目过滤、exclusive=true 拦截直投单台）；
- 池只用共享队列（#671 PR4a）：pool.tick 不落机不搬，只记失联、出池卡共享队列统计；
- 多池共存、worker status/fit --list/add/rm 路由、借来主机认领与失联跟踪。
不连服务器：ssh 打桩，主机清单与状态目录都在临时目录。

    python -m unittest tests.test_pool -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import isolated, make_token, memory_request  # noqa: E402
from tests.sizes import LargeTest, MediumTest, SmallTest  # noqa: E402
from labmon import api as A  # noqa: E402
from labmon import config as CF  # noqa: E402
from labmon import fleet as F  # noqa: E402
from labmon import fleetview as FV  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import pool as P  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import records as RC  # noqa: E402
from labmon import serve as S  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon import workerctl as W  # noqa: E402
from labmon.state import load_json, save_json, state_dir  # noqa: E402
from labmon.state import write_atomic  # noqa: E402

HOSTS = """[[hosts]]
id = "here"
data_root = "/data/me"
platform_holder = "AA"
platform_job = "AA"
platform_pool = "P"

[fleet]
interval = 600

[[fleet.servers]]
id = "a"
holder = "AA"
ssh = "root@h"
port = 1
pool = "P"
{extra}
[[fleet.servers]]
id = "b"
holder = "BB"
ssh = "root@h"
port = 2
pool = "Q"
"""

SHARED_HOSTS = """[[hosts]]
id = "h1"
ssh = "root@10.0.0.1"
data_root = "/data/lab"
worker_home = "/data/lab/labmon"
share_host = true
label = "A100-1"

[[hosts]]
id = "h2"
ssh = "root@10.0.0.2"
data_root = "/data/lab"
worker_home = "/data/lab/labmon"
share_host = true
label = "A100-2"

[[hosts]]
id = "h3"
ssh = "root@10.0.0.3"
data_root = "/data/lab"
worker_home = "/data/lab/labmon"
share_host = true
label = "4090-1"

[[hosts]]
id = "solo"
ssh = "root@10.0.0.4"
data_root = "/data/lab"
worker_home = "/data/lab/labmon"
users = ["alice"]
label = "自用机"

{pools}
"""


def who(name: str, role: str = "user") -> U.Ident:
    return U.Ident(name, role, frozenset({"read", "project"}), "token", "k")


def make_host_entry(hid: str, *, gpus: int = 2, busy_gpus: int = 0, running: list | None = None,
                    waiting: list | None = None, overrides: list | None = None,
                    share: dict | None = None,
                    worker_up: bool = True, error: str | None = None, t: float = 1_700_000_000.0) -> dict:
    run = list(running or [])
    for i in range(busy_gpus):
        if i >= len(run):
            run.append({"name": f"busy_{i}", "project": "other", "root": "/r/o", "queue": "jobs/o.txt",
                        "gpus": [f"GPU-{hid}-{i}"], "t0": t - 600})
    gs = [{"i": i, "uuid": f"GPU-{hid}-{i}", "name": "A100", "total": 40000.0,
           "used": 20000.0 if i < busy_gpus else 200.0, "free": 20000.0 if i < busy_gpus else 39800.0,
           "util": 90.0 if i < busy_gpus else 0.0} for i in range(gpus)]
    st = {
        "t": t, "pid": 1000, "host": hid,
        "info": {"gpus": gs, "nproc": 32, "cpu_quota": 16.0, "cpu_used": 2.0,
                 "mem": {"limit": 128.0, "used": 10.0, "anon": 4.0}},
        "running": run, "external": [], "waiting": list(waiting or []),
        "overrides": list(overrides or []),
        "share": share or {"use": {}, "weight": {}, "run": [], "half_life_h": 24.0},
        "plan": {"t": t, "lanes": []},
    }
    return {"id": hid, "label": hid, "error": error, "status_error": None,
            "status": None if error else st, "worker_up": worker_up and not error,
            "lease_end": t + 86400}


class Base:
    def setUp(self):
        self.d = isolated(self).resolve()
        for name in ("boss", "AA", "BB", "alice", "bob", "carol"):
            make_token(name, role="admin" if name == "boss" else "user", scopes=("read", "project"))
        self.write()

    def write(self, extra: str = ""):
        (self.d / "hosts.toml").write_text(HOSTS.format(extra=extra))


class LegacyPoolRemovedTest(Base, SmallTest):
    def test_legacy_pool_fields_rejected(self):
        """残留旧借用型算力池字段（lend / lend_hours / borrow_pool）时，config.user_hosts 与 fleet.conf 均给出清晰报错提示移除。"""
        for extra, field in (
            ("lend = true\n", "lend"),
            ('lend_hours = "22:00-09:00"\n', "lend_hours"),
            ("borrow_pool = true\n", "borrow_pool"),
        ):
            self.write(extra)
            for fn in (F.conf, CF.user_hosts, CF.active_hosts):
                with self.assertRaises(CF.ConfigError) as e:
                    fn()
                self.assertIn(field, str(e.exception))
                self.assertIn("移除", str(e.exception))
        (self.d / "hosts.toml").write_text(HOSTS.format(extra="").replace('id = "here"\n', 'id = "here"\nlend = true\n'))
        for fn in (F.conf, CF.user_hosts):
            with self.assertRaises(CF.ConfigError) as e:
                fn()
            self.assertIn("lend", str(e.exception))

    def test_legacy_pool_borrow_never_reaches_overview_or_relaunch(self):
        """升级时若残留未归还的 borrow_since + borrow_pool=true，overview.collect 在读取主机清单即拒绝，绝不放进 active_hosts 或触发 relaunch。"""
        from labmon import overview as O
        self.write('borrow_since = "2026-11-20 10:00"\nborrow_pool = true\n')
        with self.assertRaises(CF.ConfigError) as e:
            O.collect([])
        self.assertIn("borrow_pool", str(e.exception))

    def test_legacy_pool_hours_bw_filtered_from_holders(self):
        """历史 hours/*.jsonl 若仍含 30 天内的 bw["算力池"]，人员页统计不把“算力池”当成真人加入 holders，同时保留原持有人的借出小时数。"""
        t = 1_700_000_000.0
        h0 = int(t // 3600 * 3600) - 3600
        hdir = F.state_dir() / "hours"
        hdir.mkdir(parents=True, exist_ok=True)
        row = {"h": h0, "holder": "AA", "n": 4, "sh": 0, "uj": 80, "vj": 4000, "cr": 4, "mr": 8, "nr": 4,
               "c": {"job": 4}, "bw": {CF.POOL_LABEL: {"n": 4, "uj": 80, "vj": 4000, "cr": 4, "mr": 8, "nr": 4, "c": {"job": 4}}}}
        (hdir / "a.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n")
        by = FV._by_person(t - 30 * 86400)
        self.assertNotIn(CF.POOL_LABEL, by)
        self.assertIn("AA", by)
        v = FV.view([], t)
        names = [x["holder"] for x in v["holders"]]
        self.assertNotIn(CF.POOL_LABEL, names)
        aa = next(x for x in v["holders"] if x["holder"] == "AA")
        self.assertEqual(aa["lent"], [{"id": "a", "to": CF.POOL_LABEL, "h": 1.0}])

    def test_pool_reserved_id_rejected(self):
        for bad in ("pool", "pool:a100"):
            (self.d / "hosts.toml").write_text(HOSTS.format(extra="").replace('id = "b"', f'id = "{bad}"'))
            with self.assertRaises(CF.ConfigError):
                F.conf()
            (self.d / "hosts.toml").write_text(HOSTS.format(extra="").replace('id = "here"', f'id = "{bad}"'))
            with self.assertRaises(CF.ConfigError):
                CF.user_hosts()

    def test_legacy_routes_removed_and_shared_pool_present(self):
        """旧入池/收回路由已从 serve.ROUTES 移除；PR 2 恢复共有池引擎 pool.tick 与 pool.summary。"""
        for path in ("/api/pool/lend", "/api/pool/reclaim"):
            self.assertFalse(any(r.path.fullmatch(path) for r in S.ROUTES), f"旧路由仍存在：{path}")
        self.assertNotIn("holder", S.OWN)
        v = FV.view([], 1700000000.0)
        for s in v["servers"]:
            self.assertNotIn("lend", s)
        self.assertNotIn("servers", U.me(who("AA"), "lan"))
        self.assertFalse(hasattr(P, "set_lend"))
        self.assertFalse(hasattr(P, "reclaim"))
        self.assertFalse(hasattr(P, "need_holder"))
        self.assertTrue(hasattr(P, "tick"))
        self.assertTrue(hasattr(P, "summary"))

    def test_need_holder_in_users(self):
        """users.need_holder 支持组内服务器与自用主机的持有人鉴权，他人或不存在的服务器一律拒绝（403）。"""
        self.assertEqual(U.need_holder(who("AA"), "a")["id"], "a")
        self.assertEqual(U.need_holder(who("AA"), "here")["id"], "here")
        for u, sid in ((who("BB"), "a"), (who("BB"), "here"), (who("AA"), "b"), (who("AA"), "nope"), (who("nobody"), "a")):
            with self.assertRaises(U.Denied) as e:
                U.need_holder(u, sid)
            self.assertEqual(e.exception.code, 403)


class PoolConfigValidationTest(Base, SmallTest):
    def write_shared(self, pools_toml: str):
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools=pools_toml))

    def test_single_and_multi_pool_resolution(self):
        # 单命名池时，pool 自动指向该池；default 池直接叫 pool
        self.write_shared("""
[pools.a100]
label = "A100 共有池"
hosts = ["h1", "h2"]
members = ["alice", "bob"]
""")
        pm = CF.pools()
        self.assertEqual(list(pm), ["a100"])
        self.assertEqual(pm["a100"]["host_id"], "pool:a100")
        self.assertTrue(pm["a100"]["exclusive"])
        self.assertEqual(CF.resolve_pool("pool")["id"], "a100")
        self.assertEqual(CF.resolve_pool("pool:a100")["id"], "a100")
        self.assertEqual(CF.host_pool("h1")["id"], "a100")
        self.assertIsNone(CF.host_pool("solo"))

        # 多池且无 default 时，pool 必须明确报错提示 pool:<id>
        self.write_shared("""
[pools.a100]
label = "A100 池"
hosts = ["h1", "h2"]
members = ["alice"]

[pools.rtx4090]
label = "4090 池"
hosts = ["h3"]
members = ["bob"]
exclusive = false
""")
        pm = CF.pools()
        self.assertEqual(set(pm), {"a100", "rtx4090"})
        self.assertFalse(pm["rtx4090"]["exclusive"])
        self.assertEqual(CF.resolve_pool("pool:rtx4090")["id"], "rtx4090")
        with self.assertRaises(CF.ConfigError) as e:
            CF.resolve_pool("pool")
        self.assertIn("pool:a100", str(e.exception))
        self.assertIn("pool:rtx4090", str(e.exception))

        # 多池含 [pools.pool] 默认池时，pool 指向默认池
        self.write_shared("""
[pools.pool]
label = "默认共有池"
hosts = ["h1", "h2"]
members = ["*"]

[pools.rtx4090]
label = "4090 池"
hosts = ["h3"]
members = ["bob"]
""")
        self.assertEqual(CF.resolve_pool("pool")["id"], "pool")
        self.assertEqual(CF.resolve_pool("pool")["host_id"], "pool")

    def test_shared_key_rejected_and_agent_host_rejected(self):
        # #671 PR4a：池只用共享队列。旧的 [pools.<id>] shared 开关 #671 PR4b 起按“不认识”报错；
        # 池里有出站 Agent 主机一律报错（不再只在开共享时拒），原因与池编辑页候选主机的说法同一句
        base = '[pools.a100]\nhosts = ["h1", "h2"]\nmembers = ["alice"]\n'
        self.write_shared(base)
        self.assertNotIn("shared", CF.pools()["a100"])
        for extra in ("shared = false\n", "shared = true\n"):
            self.write_shared(base + extra)
            with self.assertRaises(CF.ConfigError) as e:
                CF.pools()
            self.assertIn("不认识 shared", str(e.exception))
        ag = '[[hosts]]\nid = "ag1"\ntransport = "agent"\nstandalone = false\nworker_home = "/data/lab/labmon"\ndata_root = "/data/lab"\nshare_host = true\n\n'
        self.write_shared(ag + '[pools.a100]\nhosts = ["h1", "ag1"]\nmembers = ["alice"]\n')
        with self.assertRaises(CF.ConfigError) as e:
            CF.pools()
        self.assertIn("ag1", str(e.exception))
        self.assertIn(CF.supports(CF.host_caps({"id": "ag1", "transport": "agent", "standalone": True}), "pool_join")[1], str(e.exception))

    def test_validation_rejects_bad_configs(self):
        cases = [
            # 非法池 id
            ('[pools."Bad!"]\nhosts = ["h1"]\nmembers = ["alice"]\n', "不合法"),
            # 与主机重名
            ('[pools.h1]\nhosts = ["h2"]\nmembers = ["alice"]\n', "重名"),
            # 未知键
            ('[pools.a100]\nhosts = ["h1"]\nmembers = ["alice"]\nextra = 1\n', "不认识"),
            # 本机/回环主机（非 share_host）
            ('[pools.a100]\nhosts = ["local1"]\nmembers = ["alice"]\n', "本机或回环"),
            # 单机双池互斥
            ('[pools.a100]\nhosts = ["h1"]\nmembers = ["alice"]\n[pools.b]\nhosts = ["h1"]\nmembers = ["bob"]\n', "同时出现"),
            # 不存在的主机
            ('[pools.a100]\nhosts = ["nope"]\nmembers = ["alice"]\n', "不在 [[hosts]]"),
        ]
        for toml, expect in cases:
            self.write_shared(toml + '\n[[hosts]]\nid = "local1"\n')
            with self.assertRaises(CF.ConfigError, msg=toml) as e:
                CF.pools()
            self.assertIn(expect, str(e.exception))

    def test_rejects_mixed_worker_homes_and_standalone_hosts(self):
        # 独立主机与不同 worker_home 混池
        (self.d / "hosts.toml").write_text("""
[[hosts]]
id = "h1"
ssh = "root@10.0.0.1"
worker_home = "/data/a/labmon"
share_host = true

[[hosts]]
id = "h2"
ssh = "root@10.0.0.2"
worker_home = "/data/b/labmon"
share_host = true

[pools.mix]
hosts = ["h1", "h2"]
members = ["alice"]
""")
        with self.assertRaises(CF.ConfigError) as e:
            CF.pools()
        self.assertIn("worker_home", str(e.exception))

        (self.d / "hosts.toml").write_text("""
[[hosts]]
id = "ind1"
ssh = "root@10.0.0.1"
standalone = true
share_host = true

[pools.s]
hosts = ["ind1"]
members = ["alice"]
""")
        with self.assertRaises(CF.ConfigError) as e:
            CF.pools()
        self.assertIn(CF.supports(CF.host_caps({"id": "ind1", "standalone": True}), "pool_join")[1], str(e.exception))

    def test_rejects_borrowed_pool_member(self):
        # 借用机不能加入共有池
        (self.d / "hosts.toml").write_text("""
[[hosts]]
id = "b1"
ssh = "root@10.0.0.1"
share_host = true
[hosts.borrow]
holder = "bob"
since = 1

[pools.s]
hosts = ["b1"]
members = ["alice"]
""")
        with self.assertRaises(CF.ConfigError) as e:
            CF.pools()
        self.assertIn("借用", str(e.exception))


class PoolAuthAndExclusiveTest(Base, SmallTest):
    def setUp(self):
        super().setUp()
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "A100 共有池"
hosts = ["h1", "h2"]
members = ["alice"]
exclusive = true

[pools.rtx4090]
label = "4090 开放池"
hosts = ["h3"]
members = ["*"]
exclusive = false
"""))
        PJ.put_config("pa", 'id = "pa"\n', owner="alice")
        PJ.put_config("pb", 'id = "pb"\n', owner="bob")

    def test_membership_and_may_host(self):
        alice, bob, carol, boss = who("alice"), who("bob"), who("carol"), who("boss", "admin")
        self.assertTrue(P.member(alice, "a100"))
        self.assertFalse(P.member(bob, "a100"))
        self.assertTrue(P.member(bob, "rtx4090"))          # 通配 *
        self.assertTrue(P.member(boss, "a100"))
        # 池入口与池内主机只读权限
        self.assertTrue(U.may_host(alice, "pool:a100"))
        self.assertTrue(U.may_host(alice, "h1"))
        self.assertFalse(U.may_host(bob, "pool:a100"))
        self.assertFalse(U.may_host(bob, "h1"))
        self.assertTrue(U.may_host(carol, "pool:rtx4090"))
        self.assertTrue(U.may_host(carol, "h3"))
        # users.me 暴露 pools 与 pool_member
        me_a = U.me(alice, "lan")
        self.assertTrue(me_a["pool_member"])
        self.assertEqual(set(me_a["pools"]), {"pool:a100", "pool:rtx4090"})

    def test_exclusive_blocks_direct_add_move_compute(self):
        # exclusive=true 的 h1：管理员与普通用户均不能直接 worker add h1 / reg_move h1 / set_compute(["h1"])
        for caller in (who("boss", "admin"), who("alice")):
            r = A.worker("add", "h1", ["/data/lab/pa", "jobs/q.txt"], project="pa", who=caller)
            self.assertEqual(r["rc"], 2)
            self.assertIn("pool:a100", r["err"])
        with self.assertRaises(CF.ConfigError) as e:
            S.reg_move("h1", [{"host": "solo", "project": "pa", "root": "/data/lab/pa", "jobs": "jobs/q.txt"}])
        self.assertIn("pool:a100", str(e.exception))
        with mock.patch.object(LS, "need"), self.assertRaises(CF.ConfigError) as e:
            PJ.set_compute("pa", ["h1"], "boss")
        self.assertIn("pool:a100", str(e.exception))

        # 搬到池入口 pool:a100（#671 PR4a：进池的共享队列，不再有池引擎落机到单台）；开放池 h3（exclusive=false）允许直接 add
        with mock.patch.object(W, "run_out", return_value=(0, "ok\n")) as run:
            S.reg_move("pool:a100", [{"host": "solo", "project": "pa", "root": "/data/lab/pa", "jobs": "jobs/q.txt"}], who=who("boss", "admin"))
            self.assertEqual(run.call_args.args[1], "pool:a100")
            self.assertNotIn("pool", run.call_args.kwargs)
            r = A.worker("add", "h3", ["/data/lab/pa", "jobs/q.txt"], project="pa", who=who("alice"))
            self.assertEqual(r["rc"], 0)

    def test_summary_and_records_privacy(self):
        # 仅给 alice 分配 a100，去掉 rtx4090 的通配以测非成员
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "A100 共有池"
hosts = ["h1", "h2"]
members = ["alice"]
"""))
        snap_pool = {
            "pools": [{"id": "a100", "host_id": "pool:a100", "label": "A100 共有池", "exclusive": True,
                       "members": ["alice"], "hosts": [{"id": "h1", "online": True}], "online": 1, "total": 2,
                       "gpus": 2, "free_gpus": 1, "running": 1, "queued": 0,
                       "queue": {"lists": 2, "claims": {"h1": 1}, "backlog": 3}}],
        }
        # #550：管理员保留完整池管理（含 members）；#671 PR4a：池卡只有共享队列统计（不带清单路径与项目），成员与管理员看到一样的数
        adm = P.summary(snap_pool, who("boss", "admin"))
        self.assertEqual(adm["pools"][0]["members"], ["alice"])
        self.assertEqual(adm["pools"][0]["queue"]["backlog"], 3)
        self.assertNotIn("lists", adm)
        # 池成员 alice：看不到 members，共享队列统计照看
        mem = P.summary(snap_pool, who("alice"))
        self.assertNotIn("members", mem["pools"][0])
        self.assertEqual(mem["pools"][0]["queue"], {"lists": 2, "claims": {"h1": 1}, "backlog": 3})
        self.assertNotIn("/data/lab", json.dumps(mem, ensure_ascii=False))
        # 非池成员 bob：返回 None
        self.assertIsNone(P.summary(snap_pool, who("bob")))

        current = (self.d / "hosts.toml").read_text()
        # #479：manage_data 自动排除他人个人私有独立机
        CF.hosts_file().write_text(
            '[[hosts]]\nid = "h1"\nssh = "u@h1"\nworker_home = "/data/lab/labmon"\n'
            '[[hosts]]\nid = "ext-alice"\nssh = "u@203.0.113.55"\nstandalone = true\nshare = "private"\nowner = "alice"\nusers = ["alice"]\n'
            '[[hosts]]\nid = "pub-sa"\nssh = "u@203.0.113.56"\nstandalone = true\nshare = "private"\n'
        )
        md = P.manage_data({}, who=who("boss", "admin"))
        md_ids = [h["id"] for h in md["hosts"]]
        self.assertIn("h1", md_ids)
        self.assertIn("pub-sa", md_ids)
        self.assertNotIn("ext-alice", md_ids)

        # kind="pool" 事件归入 sched 分类，且普通池成员仅见自己项目的迁移记录，不因能看池内主机 h1 而泄露他人 pb
        self.assertEqual(RC.cat_of("pool"), "sched")
        ev_a = {"kind": "pool", "hosts": ["h1", "pool:a100"], "project": "pa", "msg": "pa 搬到 h1"}
        ev_b = {"kind": "pool", "hosts": ["h1", "pool:a100"], "project": "pb", "msg": "pb 搬到 h1"}
        vis_alice = U.visible(who("alice"), U.Access({"pa"}, {"solo"}, {"solo", "h1", "h2"}))
        self.assertFalse(vis_alice(ev_a))  # 上一步已移除池，旧迁移记录也应隐藏
        (self.d / "hosts.toml").write_text(current)
        vis_alice = U.visible(who("alice"), U.Access({"pa"}, {"solo"}, {"solo", "h1", "h2"}))
        self.assertTrue(vis_alice(ev_a))
        self.assertFalse(vis_alice(ev_b))

    def test_remove_user_clears_pool_member(self):
        """Codex P1：删除账号时同步清理 [pools.*].members 显式成员；重建同名账号绝不继承旧池权限。"""
        self.assertTrue(P.member(who("alice"), "a100"))
        self.assertTrue(U.may_host(who("alice"), "h1"))
        self.assertTrue(U.may_host(who("alice"), "pool:a100"))
        # 删除 alice 后为新人重新开通同名账号 alice
        with mock.patch.object(U, "_check_bind"):
            U.remove("alice", "boss")
            U.add("alice", "user", "boss", person="NewAlice")
        self.assertNotIn("alice", CF.pools()["a100"]["members"])
        self.assertFalse(P.member(who("alice"), "a100"))
        self.assertFalse(U.may_host(who("alice"), "h1"))
        self.assertFalse(U.may_host(who("alice"), "pool:a100"))
        # 不影响其他池成员 bob
        self.assertTrue(P.member(who("bob"), "rtx4090"))


class PoolSchedulingTest(Base, SmallTest):
    def setUp(self):
        super().setUp()
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "A100 共有池"
hosts = ["h1", "h2", "h3"]
members = ["alice", "bob"]
"""))
        PJ.put_config("pa", 'id = "pa"\n', owner="alice")
        PJ.put_config("pb", 'id = "pb"\n', owner="bob")
        self.t = 1_700_000_000.0
        self.sw = {"owner": {"pa": "k-alice", "pb": "k-bob"}, "weight": {}, "focus": {}, "pause": {}}

    def test_tick_only_counts_shared_regs(self):
        # #671：池只用共享队列。tick 不落机、不搬、不迁；池卡只统计共享登记，旧的整条登记不算，也不出 migrate；状态只存失联
        hosts = [make_host_entry(h, gpus=2, busy_gpus=0, t=self.t) for h in ("h1", "h2", "h3")]
        regs = [{"host": "pool:a100", "state": "pool", "queues": [
                    {"root": "/data/lab/pa", "jobs": "jobs/s.txt", "project": "pa", "shared": "a100"},
                    {"root": "/data/lab/pb", "jobs": "jobs/w.txt", "project": "pb"}]}]
        with mock.patch.object(LS, "primary", return_value=True):
            pc = P.tick(hosts, regs, self.t)["pools"][0]
        self.assertEqual(pc["queue"]["lists"], 1)
        self.assertNotIn("migrate", pc)
        self.assertEqual(set(load_json(P.state_file(), {})), {"t", "down_state"})

    def test_api_fit_fallback_and_reg_move_pool_alias(self):
        """Codex P2：① worker fit pool:<id> --list 首台不可达时自动回退下一台可用池主机；② reg_move('pool', ...) 规范化为实际池入口 pool:a100。"""
        tried = []

        def fake_fit(cmd, via, args, *p, **kw):
            tried.append((cmd, via, kw.get("hosts")))
            if via == "h1":
                return (255, "ssh: connect failed\n")
            return (0, "ok from " + via + "\n")

        with mock.patch.object(W, "run_out", side_effect=fake_fit):
            r = A.worker("fit", "pool:a100", ["/data/lab/pa", "jobs/q.txt"], project="pa", lst=True)
        self.assertEqual(r["rc"], 0, r)
        self.assertEqual([v for _, v, _ in tried][:2], ["h1", "h2"])

        moved_to = []
        with mock.patch.object(W, "run_out", side_effect=lambda cmd, to, *a, **k: moved_to.append(to) or (0, "已登记")):
            S.reg_move("pool", [{"host": "h1", "root": "/data/lab/pa", "jobs": "jobs/q.txt", "project": "pa"}])
        self.assertEqual(moved_to, ["pool:a100"])

    def test_overview_regs_fallback_when_first_host_down(self):
        """Codex 第五轮 P2：同共享域首台 h1 失联时，overview.collect 当轮立即回退到可达的 h2 补读登记；下轮直接选 h2 读取。"""
        from labmon import overview as OV
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "双机池"
hosts = ["h1", "h2"]
members = ["alice"]
"""))
        import time
        now = time.time()
        st_h2 = make_host_entry("h2", gpus=1, busy_gpus=0,
                                share={"wait_cap_min": 180, "half_life_h": 24, "use": {}, "weight": {}}, t=now)["status"]
        reg_line = f"{OV.REG} pool:a100 q1.json {int(now)}\n" + json.dumps({"root": "/data/lab/pa", "jobs": "jobs/q.txt", "project": "pa"})
        calls = []

        def fake_fetch(h):
            calls.append((h["id"], h.get("regs") is not None))
            if h["id"] == "h1":
                return (None, "ssh: connect failed")
            reg_part = reg_line if h.get("regs") is not None else ""
            raw = ("\n" + OV.SEP + "\n").join([json.dumps(st_h2), "", "", str(int(now)), "", "", "", reg_part, ""])
            return (raw, None)

        with mock.patch.object(OV, "fetch", side_effect=fake_fetch), \
                mock.patch.object(LS, "decide", return_value="primary"), \
                mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(OV.L, "gather", side_effect=lambda items, fn, *a: ({"ok": True, "since": None}, {k: fn(v) for k, v in items.items()})):
            snap1 = OV.collect(use_ssh=True)
            self.assertIsNotNone(snap1)
            pool_reg = next((r for r in snap1["regs"] if r["host"] == "pool:a100"), None)
            self.assertIsNotNone(pool_reg, snap1["regs"])
            self.assertEqual(len(pool_reg["queues"]), 1)
            # 第二轮：old_hosts 已知 h1 失败，直接选 h2 读 regs，不再补采
            calls.clear()
            snap2 = OV.collect(use_ssh=True)
            self.assertIsNotNone(snap2)
            self.assertEqual([c for c in calls if c[1]], [("h2", True)])

    def test_collect_reads_shared_regs_and_tick_leaves_them(self):
        """#581：看板代读把 hosts/<池>/shared 的登记归到池伪主机下并标 shared（_reg_cmd → _parse_regs → _regs），同轮 pool.tick 不迁它、池卡记一条共享清单。
        走真实上游：overview.collect 的代读与解析，不手写登记视图。"""
        from labmon import overview as OV
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "双机池"
hosts = ["h1", "h2"]
members = ["alice"]
"""))
        import time
        now = time.time()
        sh = {"wait_cap_min": 180, "half_life_h": 24, "use": {}, "weight": {}}
        st = {h: make_host_entry(h, gpus=2, busy_gpus=0, share=sh, t=now)["status"] for h in ("h1", "h2", "h3", "solo")}
        reg_part = (f"{OV.REG} pool:a100\n"
                    f"{OV.REG} pool:a100/shared s.json {int(now)}\n" + json.dumps({"root": "/data/lab/pa", "jobs": "jobs/s.txt", "project": "pa"}) + "\n"
                    f"{OV.REG} h9/other x.json {int(now)}\n" + json.dumps({"root": "/data/lab/px", "jobs": "jobs/x.txt", "project": "px"}) + "\n")
        def fake_fetch(h):
            raw = ("\n" + OV.SEP + "\n").join([json.dumps(st[h["id"]]), "", "", str(int(now)), "", "", "",
                                                  reg_part if h.get("regs") is not None else "", ""])
            return (raw, None)

        with mock.patch.object(OV, "fetch", side_effect=fake_fetch), \
                mock.patch.object(LS, "decide", return_value="primary"), \
                mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(OV.L, "gather", side_effect=lambda items, fn, *a: ({"ok": True, "since": None}, {k: fn(v) for k, v in items.items()})):
            snap = OV.collect(use_ssh=True)
        self.assertIsNotNone(snap)
        pool_reg = next(r for r in snap["regs"] if r["host"] == "pool:a100")
        self.assertEqual([(q["jobs"], q.get("shared")) for q in pool_reg["queues"]], [("jobs/s.txt", "a100")])
        self.assertNotIn("h9/other", {r["host"] for r in snap["regs"]})       # 别的子目录不当主机
        self.assertEqual(snap["pool"]["pools"][0]["queue"]["lists"], 1)
        self.assertNotIn("migrate", snap["pool"]["pools"][0])

    def _write_borrowed_pool(self):
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "双机池"
hosts = ["h1", "h2"]
members = ["alice"]
""") + """
[fleet]
interval = 600

[[fleet.servers]]
id = "fb"
holder = "BB"
ssh = "root@10.0.0.11"
port = 15003
borrow_since = "2026-11-30 10:00"
borrow_for = ["pa", "pc"]
""")
        PJ.put_config("pc", 'id = "pc"\n', owner="boss")
        PJ.put_config("pd", 'id = "pd"\n', owner="boss")

    def test_borrowed_host_claims_via_real_collect(self):
        """#671 真实上游：overview.collect 读到的登记视图（snap regs）与 worker 状态（caps）→ overview._to_worker → pool.claim_sources：
        同共享盘借来的组内服务器 fb（borrow_for 限 pa、pc）的 sched.json 带 claim，只列借给它（pd 不在内）、项目可用范围也允许它（pa 归普通账号 alice、fb 不归她，不列）、
        池里有共享清单的项目；池内成员领整池；独立主机与池外自用机不带。进入归还阶段（borrow.json returning）或 worker 没报 shq2 时不再领。
        池卡统计把借来的主机认领的行另算（aid：只给台数与行数）；借来的主机进入失联跟踪（失联满门槛时它认领的行冻结、收得回）。"""
        from labmon import overview as OV
        self._write_borrowed_pool()
        import time
        now = time.time()
        sh = {"wait_cap_min": 180, "half_life_h": 24, "use": {}, "weight": {}}
        st = {h: make_host_entry(h, gpus=2, busy_gpus=0, share=sh, t=now)["status"] for h in ("h1", "h2", "h3", "solo", "fb")}
        sl = {"root": "/data/lab/pc", "jobs": "jobs/s.txt", "project": "pc", "pool": "a100", "par": 2}
        for h in ("h1", "h2", "fb"):
            st[h].update(caps=["shq1", "shq2"], shared_pools=["a100"], shared_lists=[dict(sl, fc=h == "h1", next=int(now))],
                         todo=[{"project": "pc", "root": "/data/lab/pc", "queue": "jobs/s.txt", "jobs": ["s1", "s2", "s3"], "shared": "a100"}])
        st["fb"]["running"] = [{"name": "s1", "project": "pc", "root": "/data/lab/pc", "queue": "jobs/s.txt", "gpus": ["GPU-fb-0"], "t0": now - 60, "attempt": 1}]
        reg_part = "".join(f"{OV.REG} pool:a100/shared {p}.json {int(now)}\n" + json.dumps({"root": f"/data/lab/{p}", "jobs": "jobs/s.txt", "project": p}) + "\n"
                           for p in ("pa", "pc", "pd"))

        lost = set()

        def fake_fetch(h):
            if h["id"] in lost:
                return (None, "连不上")
            raw = ("\n" + OV.SEP + "\n").join([json.dumps(st[h["id"]]), "", "", str(int(now)), "", "", "",
                                                  reg_part if h.get("regs") is not None else "", ""])
            return (raw, None)

        def collect():
            with mock.patch.object(OV, "fetch", side_effect=fake_fetch), \
                        mock.patch.object(LS, "decide", return_value="primary"), \
                    mock.patch.object(LS, "primary", return_value=True), \
                    mock.patch.object(OV.L, "gather", side_effect=lambda items, fn, *a: ({"ok": True, "since": None}, {k: fn(v) for k, v in items.items()})):
                return OV.collect(use_ssh=True)
        snap = collect()
        hosts = {str(h["id"]): h for h in CF.user_hosts()}
        self.assertTrue(hosts["fb"]["borrow"])

        def claims(snap):
            _, for_host = OV._to_worker([], now, {}, snap, pool_map=CF.pools())
            return {hid: for_host(h)["sched.json"].get("claim") for hid, h in hosts.items()}
        self.assertEqual(claims(snap), {"h1": [{"pool": "a100", "projects": None}], "h2": [{"pool": "a100", "projects": None}],
                                        "h3": None, "solo": None, "fb": [{"pool": "a100", "projects": ["pc"]}]})
        pm = snap["pool"]["pools"][0]
        self.assertEqual((pm["queue"]["lists"], pm["queue"]["claims"], pm["queue"]["aid"], pm["queue"]["backlog"]), (3, {}, {"n": 1, "rows": 1}, 2))
        self.assertIn("借来的卡 1 台认领 1 行", P.queue_text(pm))
        st["fb"]["caps"] = ["shq1"]                                                    # 旧版 worker：不下发借用来源
        self.assertIsNone(claims(collect())["fb"])
        st["fb"]["caps"] = ["shq1", "shq2"]
        save_json(state_dir() / "borrow.json", {"fb": {"warned": [], "returning": round(now)}})
        self.assertIsNone(claims(collect())["fb"])                                     # 进入归还阶段：不再领
        lost.add("fb")
        collect()
        self.assertTrue(load_json(P.state_file(), {})["down_state"]["fb"].get("fails"))   # 借来的主机也跟踪失联（满门槛时它认领的行冻结）

    def test_real_collect_shared_empty_and_member_gate(self):
        """#671 PR4a（Codex 审查）真实上游：overview.collect 代读的共享登记 → _regs → pool 卡与 pool_activity；_to_worker → claim_sources。
        - 登记文件本身没有 empty：领这个池的各台状态 shared_lists 都报空的清单算跑完（池卡 lists、删池与换共享域不再被它挡住），有一台报没空就照算；
        - 项目主人已不是池成员（迁移前就被移出、或之后被移出）：池内各台不领它（claim 只列成员的项目），车道写明原因、不报队列进程不在；
          全是成员的项目时照旧不限（projects 为 None，新交的清单不等下一轮）。"""
        from labmon import overview as OV
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "双机池"
hosts = ["h1", "h2"]
members = ["alice", "bob"]
"""))
        PJ.put_config("pc", 'id = "pc"\n', owner="carol")                          # carol 是普通账号、不是池成员
        import time
        now = time.time()
        sh = {"wait_cap_min": 180, "half_life_h": 24, "use": {}, "weight": {}}
        st = {h: make_host_entry(h, gpus=2, busy_gpus=0, share=sh, t=now)["status"] for h in ("h1", "h2", "h3", "solo")}
        lists = {p: {"root": f"/data/lab/{p}", "jobs": "jobs/s.txt", "project": p, "pool": "a100", "par": 1} for p in ("pa", "pb")}
        for h in ("h1", "h2"):
            st[h].update(caps=["shq1", "shq2"], shared_pools=["a100"],
                         shared_lists=[dict(lists["pa"], empty=True), dict(lists["pb"], empty=h == "h1")])
        reg_part = "".join(f"{OV.REG} pool:a100/shared {p}.json {int(now)}\n" + json.dumps({"root": f"/data/lab/{p}", "jobs": "jobs/s.txt", "project": p}) + "\n"
                           for p in ("pa", "pb", "pc"))

        def fake_fetch(h):
            raw = ("\n" + OV.SEP + "\n").join([json.dumps(st[h["id"]]), "", "", str(int(now)), "", "", "",
                                                  reg_part if h.get("regs") is not None else "", ""])
            return (raw, None)
        with mock.patch.object(OV, "fetch", side_effect=fake_fetch), \
                mock.patch.object(LS, "decide", return_value="primary"), \
                mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(OV.L, "gather", side_effect=lambda items, fn, *a: ({"ok": True, "since": None}, {k: fn(v) for k, v in items.items()})):
            snap = OV.collect(use_ssh=True)
        pool_reg = next(r for r in snap["regs"] if r["host"] == "pool:a100")
        self.assertEqual({q["project"]: bool(q.get("empty")) for q in pool_reg["queues"]}, {"pa": True, "pb": False, "pc": False})
        self.assertEqual(snap["pool"]["pools"][0]["queue"]["lists"], 2)             # pa 各台都报空：不算；pb 有一台没空、pc 没人报：照算
        self.assertEqual(P.pool_activity("a100", snap=snap), {"lists": 2})
        hosts = {str(h["id"]): h for h in CF.user_hosts()}
        _, for_host = OV._to_worker([], now, {}, snap, pool_map=CF.pools())
        self.assertEqual(for_host(hosts["h1"])["sched.json"].get("claim"), [{"pool": "a100", "projects": ["pa", "pb"]}])
        self.assertEqual(P.member_block("a100", "pc"), P.POOL_NOT_MEMBER)
        self.assertIsNone(P.member_block("a100", "pa"))
        self.assertIsNone(P.member_block("gone", "pc"))                            # 池已删：不在这里另说
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools='[pools.a100]\nlabel = "双机池"\nhosts = ["h1", "h2"]\nmembers = ["*"]\n'))
        _, for_host = OV._to_worker([], now, {}, snap, pool_map=CF.pools())
        self.assertEqual(for_host(hosts["h1"])["sched.json"].get("claim"), [{"pool": "a100", "projects": None}])


class PoolRegistrationShellTest(Base, LargeTest):
    REQUIRES = frozenset({"posix", "sh", "stat", "cat"})

    def test_reg_cmd_reads_shared_dir_in_shell(self):
        """#581：代读登记的那段 shell 真跑一遍：只有 shared/ 的池伪主机目录也读回，归到池下带 shared；有状态的在用主机照旧跳过。"""
        import subprocess
        from labmon import overview as OV
        home = self.d / "wh"
        for sub, name, reg in (("pool:a100/shared", "s.json", {"root": "/data/lab/pa", "jobs": "jobs/s.txt", "project": "pa"}),
                               ("pool:a100/queues", "w.json", {"root": "/data/lab/pa", "jobs": "jobs/w.txt", "project": "pa"}),
                               ("h1/queues", "a.json", {"root": "/data/lab/pb", "jobs": "jobs/a.txt", "project": "pb"}),
                               ("h9/shared", "x.json", {"root": "/data/lab/px", "jobs": "jobs/x.txt", "project": "px"})):
            (home / "hosts" / sub).mkdir(parents=True, exist_ok=True)
            (home / "hosts" / sub / name).write_text(json.dumps(reg))
        write_atomic(home / "hosts" / "h1" / "status.json", "{}")
        cmd = OV._reg_cmd({"id": "h1", "worker_home": str(home), "regs": ["h1"]})
        out = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, check=True).stdout
        regs = OV._parse_regs(out)
        self.assertEqual(sorted(regs), ["pool:a100"])                  # h1 在用、有状态：跳过；h9 不是池，只有 shared 子目录的不认
        self.assertEqual(sorted((q["jobs"], q.get("shared")) for q in regs["pool:a100"]), [("jobs/s.txt", "a100"), ("jobs/w.txt", None)])

    def test_reg_cmd_reads_domain_dir_in_shell(self):
        import subprocess
        from labmon import overview as OV
        home = self.d / "wh"
        (home / "hosts" / "domain" / "shared").mkdir(parents=True)
        (home / "hosts" / "domain" / "shared" / "d.json").write_text(json.dumps({"root": "/data/lab/pa", "jobs": "jobs/d.txt", "project": "pa"}))
        cmd = OV._reg_cmd({"id": "h1", "worker_home": str(home), "regs": ["h1"]})
        regs = OV._parse_regs(subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, check=True).stdout)
        self.assertEqual([(q["jobs"], q.get("shared")) for q in regs["domain"]], [("jobs/d.txt", "domain")])


class DomainSharedTest(Base, SmallTest):
    """同盘域 domain（#671 B4）：项目可用算力里同一共享盘上的几台一起逐行领的共享清单。走真实上游：overview.collect 代读 hosts/domain/shared →
    _regs（每块盘一项）→ _to_worker → pool.claim_sources；worker add domain 经 api.worker 定盘、带 home 代办；check_compute_target 与 domain_home 判能不能用。"""

    def setUp(self):
        super().setUp()
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "双机池"
hosts = ["h1", "h2"]
members = ["alice", "bob"]
"""))
        PJ.put_config("pa", 'id = "pa"\n', owner="boss")
        PJ.put_config("pb", 'id = "pb"\n', owner="boss")

    def collect(self, st, reg_part, now):
        from labmon import overview as OV

        def fake_fetch(h):
            raw = ("\n" + OV.SEP + "\n").join([json.dumps(st[h["id"]]), "", "", str(int(now)), "", "", "",
                                                  reg_part if h.get("regs") is not None else "", ""])
            return (raw, None)
        with mock.patch.object(OV, "fetch", side_effect=fake_fetch), \
                mock.patch.object(LS, "decide", return_value="primary"), \
                mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(OV.L, "gather", side_effect=lambda items, fn, *a: ({"ok": True, "since": None}, {k: fn(v) for k, v in items.items()})):
            return OV.collect(use_ssh=True)

    def test_domain_consumer_down_freezes_claims(self):
        # Codex 审查：领域清单的自用主机（不在池里、不是借来的）失联满 POOL_DOWN_S，它认领着的行也要冻结、retry --force 收得回；没配池时同样要记
        for pm in ({}, CF.pools()):
            save_json(P.state_file(), {})
            t0 = 1_700_000_000.0
            with mock.patch.object(LS, "primary", return_value=True):
                for dt in (0, 300, P.POOL_DOWN_S + 100):
                    down = dict(make_host_entry("h3", gpus=2, busy_gpus=0, t=t0 + dt), error="连不上")
                    P.tick([make_host_entry("h1", gpus=2, busy_gpus=0, t=t0 + dt), down], [], t0 + dt, pool_map=pm)
            self.assertNotIn("h3", P.live_hosts(), pm)
            self.assertTrue(P.frozen_claim("h3"), pm)
            self.assertFalse(P.frozen_claim("h1"), pm)

    def test_real_collect_domain_claims(self):
        from labmon import overview as OV
        import time
        now = time.time()
        sh = {"wait_cap_min": 180, "half_life_h": 24, "use": {}, "weight": {}}
        st = {h: make_host_entry(h, gpus=2, busy_gpus=0, share=sh, t=now)["status"] for h in ("h1", "h2", "h3", "solo")}
        for h in ("h1", "h2", "h3"):
            st[h]["caps"] = ["shq1", "shq2", "dom1"]
        st["solo"]["caps"] = ["shq1", "shq2"]                                        # 旧版 worker：没报 dom1，不领域
        reg_part = f"{OV.REG} domain/shared pa.json {int(now)}\n" + json.dumps({"root": "/data/lab/pa", "jobs": "jobs/s.txt", "project": "pa"}) + "\n"
        snap = self.collect(st, reg_part, now)
        dom = [r for r in snap["regs"] if r["host"] == "domain"]
        self.assertEqual([(r["state"], r["home"], [(q["jobs"], q.get("shared")) for q in r["queues"]]) for r in dom],
                         [("pool", "/data/lab/labmon", [("jobs/s.txt", "domain")])])
        self.assertEqual(dom[0]["label"], CF.DOMAIN_LABEL)
        sc = PJ.compute_scope("pa")
        self.assertTrue({"h3"} <= set(sc["static_hosts"]), sc)
        hosts = {str(h["id"]): h for h in CF.user_hosts()}
        _, for_host = OV._to_worker([], now, {}, snap, pool_map=CF.pools())
        claims = {hid: for_host(h)["sched.json"].get("claim") for hid, h in hosts.items()}
        want_dom = {hid: ({"pool": "domain", "projects": ["pa"]} if hid in sc["static_hosts"] else None) for hid in ("h1", "h2", "h3")}
        self.assertEqual(claims["h3"], [want_dom["h3"]])                           # 池外自用机：只领域
        for hid in ("h1", "h2"):                                                     # 池内成员：领自己的池，可用算力含它时另领域
            self.assertEqual(claims[hid], [{"pool": "a100", "projects": None}] + ([want_dom[hid]] if want_dom[hid] else []))
        self.assertIsNone(claims["solo"])
        self.assertEqual(P.domain_home("pa"), "/data/lab/labmon")
        self.assertIsNone(PJ.check_compute_target("pa", "domain"))

    def test_domain_home_needs_one_shared_disk(self):
        txt = (self.d / "hosts.toml").read_text().replace('id = "h3"\nssh = "root@10.0.0.3"\ndata_root = "/data/lab"\nworker_home = "/data/lab/labmon"',
                                                         'id = "h3"\nssh = "root@10.0.0.3"\ndata_root = "/data/other"\nworker_home = "/data/other/labmon"')
        (self.d / "hosts.toml").write_text(txt)
        with self.assertRaises(CF.ConfigError) as cm:
            P.domain_home("pa")
        self.assertIn("几个共享盘", str(cm.exception))
        self.assertIn("几个共享盘", PJ.check_compute_target("pa", "domain") or "")
        with mock.patch.object(LS, "need", return_value=None):
            PJ.set_compute("pa", ["h3"], "boss")
            self.assertEqual(P.domain_home("pa"), "/data/other/labmon")
            PJ.set_compute("pa", ["pool:a100"], "boss")                                # 只勾了池：池内各台按池领，域里没有它能用的自用主机
        self.assertIn("没有共享盘上的主机", PJ.check_compute_target("pa", "domain") or "")

    def test_domain_keeps_pool_user_root_fence(self):
        # Codex 审查：项目能用的主机在配了 user_root_prefix 的池里时，换成 domain 入口也要守那个池的目录围栏（新建、worker add、搬登记同一口径）；
        # 只有不在这种池里的主机时不设围栏，管理员照旧豁免
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "双机池"
hosts = ["h1", "h2"]
members = ["alice", "bob"]
user_root_prefix = "/data/lab/{user}"
"""))
        from labmon import queuectl as QC
        alice = who("alice")
        sc = {"static_hosts": ["h1", "h3"], "borrowed_hosts": []}
        with mock.patch.object(P.PJ, "compute_scope", return_value=sc):
            self.assertEqual([p["id"] for p in QC.domain_fence_pools("pa")], ["a100"])
            with self.assertRaises(QC.QueueError) as e:
                QC.check_user_root_fence(alice, "/data/lab/pa", hid="domain", project="pa")
            self.assertEqual(e.exception.code, 403)
            QC.check_user_root_fence(alice, "/data/lab/alice/pa", hid="domain", project="pa")
            QC.check_user_root_fence(who("boss", "admin"), "/data/lab/pa", hid="domain", project="pa")
            self.assertEqual(QC.user_root_prefix_for(alice, hid="domain", project="pa")[0], "/data/lab/alice")
            calls = []
            with mock.patch.object(W, "run_out", side_effect=lambda sub, hid, args, **kw: calls.append((sub, hid, kw.get("home"))) or (0, "已登记")), \
                    mock.patch.object(LS, "need", return_value=None):
                with self.assertRaises(QC.QueueError):
                    A.worker("add", "domain", ["/data/lab/pa", "jobs/d.txt"], project="pa", who=alice)
                self.assertEqual(calls, [])
                items = [{"host": "h1", "project": "pa", "root": "/data/lab/pa", "jobs": "jobs/q.txt"}]
                with self.assertRaisesRegex(CF.ConfigError, "项目 pa 不属于你"):
                    S.reg_move("domain", items, who=alice)
                for owner in (None, "alice"):
                    with self.subTest(owner=owner):
                        PJ.set_owner("pa", owner, "boss")
                        with self.assertRaisesRegex(CF.ConfigError, "清单目录位于 /data/lab/alice/<项目>/ 下"):
                            S.reg_move("domain", items, who=alice)
                self.assertEqual(calls, [])
        with mock.patch.object(P.PJ, "compute_scope", return_value={"static_hosts": ["h3"], "borrowed_hosts": []}):
            self.assertEqual(QC.domain_fence_pools("pa"), [])
            QC.check_user_root_fence(alice, "/data/lab/pa", hid="domain", project="pa")

    def test_worker_add_domain_goes_to_project_disk(self):
        calls = []

        def fake_run_out(sub, hid, args, gpus=None, home=None, **kw):
            calls.append((sub, hid, args, home))
            return 0, "已登记"
        with mock.patch.object(W, "run_out", side_effect=fake_run_out), mock.patch.object(LS, "need", return_value=None):
            res = A.worker("add", "domain", ["/data/lab/pa", "jobs/d.txt"], project="pa")
            self.assertEqual(res["rc"], 0, res)
            res = A.worker("rm", "domain", ["/data/lab/pa", "jobs/d.txt"], project="pa")
            self.assertEqual(res["rc"], 0, res)
            res = A.worker("status", "domain", [])
        self.assertEqual(calls, [("add", "domain", ["/data/lab/pa", "jobs/d.txt"], "/data/lab/labmon"),
                                 ("rm", "domain", ["/data/lab/pa", "jobs/d.txt"], "/data/lab/labmon")])
        self.assertNotEqual(res["rc"], 0)
        cands = W.via_candidates("domain", "/data/lab/labmon")
        self.assertTrue({c["id"] for c in cands} <= {"h1", "h2", "h3", "solo"} and cands, cands)
        with self.assertRaises(CF.ConfigError):
            W.via_candidates("domain", None)


    def _two_disks(self, *static):
        """h3 挪到另一块盘 /data/other，项目 pa 的可用算力换成 static 这几台。"""
        txt = (self.d / "hosts.toml").read_text().replace('id = "h3"\nssh = "root@10.0.0.3"\ndata_root = "/data/lab"\nworker_home = "/data/lab/labmon"',
                                                         'id = "h3"\nssh = "root@10.0.0.3"\ndata_root = "/data/other"\nworker_home = "/data/other/labmon"')
        (self.d / "hosts.toml").write_text(txt)
        with mock.patch.object(LS, "need", return_value=None):
            PJ.set_compute("pa", list(static), "boss")

    def test_domain_stays_on_registered_disk(self):
        # #699 方向 A：一个项目的域登记只在一块盘上。已有登记时一律用它所在的盘：可用算力换到别的盘后新建被拒（409，先撤掉或搬走），
        # 已有清单照样只在它那块盘上撤；可用算力跨两块盘、其中一块是登记所在的盘时，新建落在登记那块
        A_HOME = "/data/lab/labmon"
        reg = {"root": "/data/lab/pa", "jobs": "jobs/d.txt", "project": "pa", "shared": "domain"}
        save_json(state_dir() / "snapshot.json", {"regs": [{"host": "domain", "home": A_HOME, "queues": [reg]}]})
        self._two_disks("h3")
        calls = []

        def fake_run_out(sub, hid, args, gpus=None, home=None, **kw):
            calls.append((sub, hid, home))
            return 0, "已登记"
        with mock.patch.object(W, "run_out", side_effect=fake_run_out), mock.patch.object(LS, "need", return_value=None):
            self.assertEqual(P.domain_home("pa"), A_HOME)                                     # 看、调已有清单：登记所在的盘
            with self.assertRaisesRegex(CF.ConfigError, "已登记在 /data/lab/labmon"):
                P.domain_home("pa", new=True)
            self.assertIn("已登记在", PJ.check_compute_target("pa", "domain") or "")
            res = A.worker("add", "domain", ["/data/other/pa", "jobs/n.txt"], project="pa")
            self.assertNotEqual(res["rc"], 0, res)
            self.assertEqual(calls, [])                                                       # 换盘后新建被拒，没连上去
            res = A.worker("rm", "domain", ["/data/lab/pa", "jobs/d.txt"])                     # 没带 --project：按这条登记的项目定盘
            self.assertEqual(res["rc"], 0, res)
            self.assertEqual(calls, [("rm", "domain", A_HOME)])
            calls.clear()
            self._two_disks("solo", "h3")                                                       # 可用算力跨两块盘：新建落在登记所在的那块
            res = A.worker("add", "domain", ["/data/lab/pa", "jobs/n.txt"], project="pa")
            self.assertEqual(res["rc"], 0, res)
            self.assertEqual(calls, [("add", "domain", A_HOME)])
        save_json(state_dir() / "snapshot.json", {"regs": []})
        self.assertIn("几个共享盘", PJ.check_compute_target("pa", "domain") or "")              # 还没有登记：可用算力要在一块盘上

    def test_domain_lane_reads_current_disk(self):
        # #699（Codex 审查）：读侧按本轮看到的登记定域盘，不让缓存的旧车道决定。先撤掉 A 盘上的、再在 B 盘新建以后，
        # 经真实的 reg_queues → with_queues：合成的域主机在 B 盘、新清单由 B 盘上的主机代读；旧车道过了 REG_GONE_S 不因别的盘上有慢主机而算“暂时看不到”
        from labmon import collect as C
        self._two_disks("h3")
        cfg = PJ.load_cfg("pa")
        sd = self.d / "out" / ".labmon"
        sd.mkdir(parents=True)
        t = 1_700_000_000.0
        reg = lambda home, root, jobs: {"host": "domain", "state": "pool", "home": home, "stale": False,  # noqa: E731
                                        "queues": [{"root": root, "jobs": jobs, "project": "pa", "shared": "domain"}]}
        C.lanes_cfg(cfg, {"regs": [reg("/data/lab/labmon", "/data/lab/pa", "jobs/old.txt")]}, sd, t)
        cur = {"regs": [reg("/data/other/labmon", "/data/other/pa", "jobs/new.txt")]}
        e = C.lanes_cfg(cfg, cur, sd, t + 30)
        dom = next(h for h in e["hosts"] if h["id"] == "domain")
        self.assertEqual(dom["worker_home"].rstrip("/"), "/data/other/labmon")
        lanes = {q["jobs"]: q for q in e["queues"] if q["host"] == "domain"}
        self.assertEqual(set(lanes), {"jobs/old.txt", "jobs/new.txt"})                    # 旧车道还在 REG_KEEP_S 里
        self.assertEqual(lanes["jobs/new.txt"]["read_via"], "h3")
        h3 = {"host": "h3", "state": "active", "home": "/data/other/labmon", "stale": False, "queues": []}
        qs, _ = C.reg_queues(cfg, cur["regs"] + [h3], load_json(sd / "reg_lanes.json", {}), t + C.REG_GONE_S + 60, {"h3"})   # B 盘上的 h3 慢：只影响 B 盘上的域车道
        live = {q["jobs"]: q["reg_live"] for q in qs if q.get("host") == "domain"}
        self.assertEqual(live, {"jobs/old.txt": False, "jobs/new.txt": True})

    def test_project_idle_checks_only_own_domain_disk(self):
        # #699 扫查：删项目前核收尾，域按本项目那一项（有本项目清单的）定盘；登记视图里别的项目在另一块盘上的域项不顶掉它，
        # 那块盘上没有在用主机也不该挡住本项目
        from labmon import overview as OV
        dom = lambda home, pid: {"host": "domain", "state": "pool", "home": home, "queues": [{"root": "/x/" + pid, "jobs": "j.txt", "project": pid, "shared": "domain"}]}  # noqa: E731
        glob = {"hosts": [], "regs": [dom("/data/lab/labmon", "pa"), dom("/data/nowhere/labmon", "pb")]}
        seen = []

        class Stop(Exception):
            pass

        def fake_gather(targets, fn, *a):
            seen.append(sorted(targets))
            raise Stop
        with mock.patch.object(OV.L, "gather", side_effect=fake_gather), self.assertRaises(Stop):
            OV.check_project_idle("pa", {"regs": []}, {"hosts": []}, {"hosts": [], "lanes": []}, glob)
        self.assertEqual(seen, [[("shared", "/data/lab/labmon")]])

    def test_domain_regs_on_two_disks_not_merged(self):
        # #699：登记分在两块盘上（快照没跟上时两次新建撞了）不猜：同一路径两块盘都有的拒绝，只在一块盘上的清单可以单独撤，新建一律拒
        A_HOME, B_HOME = "/data/lab/labmon", "/data/other/labmon"
        same = {"root": "/data/lab/pa", "jobs": "jobs/d.txt", "project": "pa", "shared": "domain"}
        only_b = {"root": "/data/lab/pa", "jobs": "jobs/b.txt", "project": "pa", "shared": "domain"}
        save_json(state_dir() / "snapshot.json", {"regs": [{"host": "domain", "home": B_HOME, "queues": [same, only_b]},
                                                                {"host": "domain", "home": A_HOME, "queues": [same]}]})
        self._two_disks("solo", "h3")
        calls = []
        with mock.patch.object(W, "run_out", side_effect=lambda sub, hid, args, gpus=None, home=None, **kw: calls.append((sub, home)) or (0, "ok")), \
                mock.patch.object(LS, "need", return_value=None):
            res = A.worker("rm", "domain", ["/data/lab/pa", "jobs/d.txt"], project="pa")
            self.assertNotEqual(res["rc"], 0, res)
            self.assertEqual(calls, [])
            res = A.worker("rm", "domain", ["/data/lab/pa", "jobs/b.txt"], project="pa")
            self.assertEqual(res["rc"], 0, res)
            self.assertEqual(calls, [("rm", B_HOME)])
            with self.assertRaisesRegex(CF.ConfigError, "分在几块共享盘上"):
                P.domain_home("pa", new=True, root="/data/lab/pa", jobs="jobs/b.txt")


class PoolInfraTest(Base, SmallTest):
    def test_locate_and_worker_rm(self):
        """池里的清单只登记在池入口（共享队列，#671 PR4a）：pool.locate 只在池入口的登记里找（含命名池），找不到落回池入口；普通主机登记不被误认。"""
        snap = {"regs": [
            {"host": "pool", "state": "pool", "queues": [{"root": "/r/x", "jobs": "jobs/x.txt", "project": "p", "shared": "pool"}]},
            {"host": "pool:a100", "state": "pool", "queues": [{"root": "/r/m", "jobs": "jobs/m.txt", "project": "p", "shared": "a100"}]},
            {"host": "here", "state": "active", "queues": [{"root": "/r/z", "jobs": "jobs/z.txt", "project": "p"}]},
        ]}
        self.assertEqual(P.locate("/r/x/", "jobs/x.txt", snap), "pool")
        self.assertEqual(P.locate("/r/m", "jobs/m.txt", snap, pid="a100"), "pool:a100")
        self.assertEqual(P.locate("/r/m", "jobs/m.txt", snap), "pool:a100")
        self.assertEqual(P.locate("/r/z", "jobs/z.txt", snap), "pool")
        self.assertEqual(P.locate("/r/z", "jobs/z.txt", snap, pid="a100"), "pool:a100")
        self.assertEqual(P.locate("/r/none", "jobs/none.txt", snap), "pool")
        self.assertEqual(W.via("pool")["id"], "here")
        got = []
        with mock.patch.object(W, "run_out", side_effect=lambda *a, **k: got.append(a) or (0, "ok\n")), \
                mock.patch.object(P, "locate", return_value="here"), \
                mock.patch.object(A, "resolve_pool", return_value={"id": "pool", "host_id": "pool", "label": "算力池", "hosts": ["here"], "active_hosts": ["here"]}):
            r = A.worker("rm", "pool", ["/r/y", "jobs/y.txt"])
        self.assertEqual(r["rc"], 0)
        self.assertEqual(got[0][:2], ("rm", "here"))


class PoolGuiBase(Base):
    """Issue #240：管理员 GUI 可视化新建/编辑/删除共有型算力池，含原子写入、强校验与安全红线。"""

    HOSTS_TOML = """# 保留顶部注释
[[hosts]]
id = "h1"
ssh = "root@10.0.0.1"
data_root = "/data/lab"
worker_home = "/data/lab/labmon"
label = "A100-1"

[[hosts]]
id = "h2"
ssh = "root@10.0.0.2"
data_root = "/data/lab"
worker_home = "/data/lab/labmon"
label = "A100-2"

[[hosts]]
id = "h3"
ssh = "root@10.0.0.3"
data_root = "/data/other"
worker_home = "/data/other/labmon"
label = "异域机"

[[hosts]]
id = "ind1"
ssh = "root@10.0.0.4"
standalone = true
label = "独立机"

[[hosts]]
id = "local1"
label = "看板本机"

[[hosts]]
id = "ret1"
ssh = "root@10.0.0.5"
data_root = "/data/lab"
worker_home = "/data/lab/labmon"
returned = "2026-11-20"
label = "已归还机"

[[hosts]]
id = "swp1"
ssh = "root@10.0.0.6"
data_root = "/data/lab"
worker_home = "/data/lab/labmon"
borrow_until = "2026-12-01 18:00"
borrow_from = "AA"
label = "借用机"

[fleet]
interval = 600

[[fleet.servers]]
id = "fsrv1"
holder = "AA"
ssh = "root@10.0.0.9"
port = 15001
pool = "P"
"""

    def setUp(self):
        super().setUp()
        (self.d / "hosts.toml").write_text(self.HOSTS_TOML)


class PoolGuiManagementTest(PoolGuiBase, SmallTest):
    def test_save_edit_remove_pool_atomic_and_events(self):
        """save_pool / remove_pool 原子改写 hosts.toml，保留原注释与其他段，记录 config 事件。"""
        res = CF.save_pool("a100", label="A100 共有池", hosts=["h1", "h2"], members=["alice", "Bob"],
                           exclusive=True, create=True, by="boss")
        self.assertTrue(res["changed"])
        self.assertEqual(res["pool"]["host_id"], "pool:a100")
        self.assertEqual(res["pool"]["members"], ["alice", "bob"])
        text = (self.d / "hosts.toml").read_text()
        self.assertIn("# 保留顶部注释", text)
        self.assertIn("[pools.a100]", text)
        # 无变动编辑短路不重写
        res_same = CF.save_pool("a100", label="A100 共有池", hosts=["h1", "h2"], members=["alice", "bob"],
                                exclusive=True, create=False, by="boss")
        self.assertFalse(res_same["changed"])
        # 编辑改开放模式、通配成员、移出 h2（提示它不再认领本池的行）
        res2 = CF.save_pool("a100", label="A100 开放池", hosts=["h1"], members=["alice", "*"],
                            exclusive=False, create=False, by="boss")
        self.assertTrue(res2["changed"])
        self.assertFalse(res2["pool"]["exclusive"])
        self.assertEqual(res2["pool"]["members"], ["*"])
        self.assertEqual(res2["pool"]["hosts"], ["h1"])
        self.assertIn("h2", res2["msg"])
        self.assertIn("不再认领", res2["msg"])
        # 支持默认池 [pools.pool] 与命名池共存
        res_def = CF.save_pool("pool", label="默认池", hosts=["h2"], members=[], exclusive=True, create=True, by="boss")
        self.assertEqual(res_def["pool"]["host_id"], "pool")
        self.assertEqual(set(CF.pools()), {"a100", "pool"})
        # 删除两个池
        msg1 = CF.remove_pool("a100", by="boss", snap={"regs": [], "pool": {"lists": {}}})
        self.assertIn("已删除", msg1)
        self.assertEqual(list(CF.pools()), ["pool"])
        CF.remove_pool("pool", by="boss", snap={"regs": [], "pool": {"lists": {}}})
        self.assertEqual(CF.pools(), {})
        self.assertIn("# 保留顶部注释", (self.d / "hosts.toml").read_text())
        evs = RC.records(cat="config")
        self.assertTrue(any("新建了共有算力池" in e["msg"] for e in evs), evs)
        self.assertTrue(any("删除了共有算力池" in e["msg"] for e in evs), evs)

    def test_save_pool_validation_rejects_invalid_inputs(self):
        """save_pool 复用 pools() 强校验并拦截非法 id、保留名、重名、异域、互斥、独立/借用/本机/归还机与未知账号。"""
        CF.save_pool("a100", label="已有池", hosts=["h1"], members=["alice"], create=True, by="boss")
        bad_cases = [
            # 非法 id / 保留名 / 重名 / 已存在 / 不存在
            (dict(pid="Bad!", hosts=["h2"], create=True), "不合法"),
            (dict(pid="new", hosts=["h2"], create=True), "保留名"),
            (dict(pid="edit", hosts=["h2"], create=True), "保留名"),
            (dict(pid="h1", hosts=["h2"], create=True), "重名"),
            (dict(pid="fsrv1", hosts=["h2"], create=True), "重名"),
            (dict(pid="a100", hosts=["h2"], create=True), "已存在"),
            (dict(pid="nope", hosts=["h2"], create=False), "找不到"),
            # 非法主机组合
            (dict(pid="p2", hosts=[], create=True), "至少选择"),
            (dict(pid="p2", hosts=["nohost"], create=True), "不在 [[hosts]]"),
            (dict(pid="p2", hosts=["h1"], create=True), "同时出现"),
            (dict(pid="p2", hosts=["h2", "h3"], create=True), "worker_home"),
            (dict(pid="p2", hosts=["ind1"], create=True), "不可加入共有算力池"),
            (dict(pid="p2", hosts=["local1"], create=True), "本机或回环"),
            (dict(pid="p2", hosts=["swp1"], create=True), "借用"),
            (dict(pid="p2", hosts=["ret1"], create=True), "已归还"),
            (dict(pid="p2", hosts=["fsrv1"], create=True), "组内服务器"),
            # 成员账号不存在 / 名称超长
            (dict(pid="p2", hosts=["h2"], members=["ghost"], create=True), "账号不存在"),
            (dict(pid="p2", hosts=["h2"], label="x" * 41, create=True), "最多"),
        ]
        before = (self.d / "hosts.toml").read_text()
        for kw, expect in bad_cases:
            with self.assertRaises(CF.ConfigError, msg=str(kw)) as e:
                CF.save_pool(**kw, by="boss")
            self.assertIn(expect, str(e.exception))
        # 所有失败校验均未污染 hosts.toml
        self.assertEqual((self.d / "hosts.toml").read_text(), before)

    def test_remove_pool_guards_active_lists(self):
        """共享队列里还有清单时默认阻止删除并提示条数（旧的整条登记不算），force=True 可强制删除。"""
        CF.save_pool("a100", label="A100 池", hosts=["h1", "h2"], members=["alice"], create=True, by="boss")
        snap = {
            "regs": [
                {"host": "pool:a100", "state": "pool", "queues": [
                    {"root": "/data/lab/pa", "jobs": "jobs/q1.txt", "project": "pa", "shared": "a100"},
                    {"root": "/data/lab/pa", "jobs": "jobs/q0.txt", "project": "pa", "shared": "a100", "empty": True},
                    {"root": "/data/lab/pa", "jobs": "jobs/q3.txt", "project": "pa", "shared": "a100"},
                    {"root": "/data/lab/pa", "jobs": "jobs/q2.txt", "project": "pa"},
                ]},
            ],
        }
        with self.assertRaises(CF.ConfigError) as e:
            CF.remove_pool("a100", force=False, by="boss", snap=snap)
        self.assertIn("2 条没跑完的清单", str(e.exception))
        msg = CF.remove_pool("a100", force=True, by="boss", snap=snap)
        self.assertIn("已删除", msg)
        self.assertIn("不受中断", msg)
        self.assertEqual(CF.pools(), {})

    def test_manage_data_structure(self):
        """pool.manage_data 准确返回候选主机（含 worker_home / pool_id / 不可入池原因）与普通用户列表（不含管理员）。"""
        CF.save_pool("a100", label="A100 池", hosts=["h1"], members=["alice"], create=True, by="boss")
        data = P.manage_data({"regs": [], "pool": {"lists": {}}})
        by_id = {h["id"]: h for h in data["hosts"]}
        self.assertTrue(by_id["h1"]["eligible"])
        self.assertEqual(by_id["h1"]["pool_id"], "a100")
        self.assertTrue(by_id["h2"]["eligible"])
        self.assertIsNone(by_id["h2"]["pool_id"])
        self.assertEqual(by_id["h3"]["worker_home"], "/data/other/labmon")
        self.assertFalse(by_id["ind1"]["eligible"])
        self.assertEqual(by_id["ind1"]["why"], CF.supports(CF.host_caps({"id": "ind1", "standalone": True}), "pool_join")[1])
        self.assertFalse(by_id["local1"]["eligible"])
        self.assertFalse(by_id["ret1"]["eligible"])
        self.assertFalse(by_id["swp1"]["eligible"])
        self.assertNotIn("fsrv1", by_id)
        # #330：未接入 [[hosts]] 的 [[fleet.servers]] 应出现在 fleet_servers 列表
        fs_by_id = {f["id"]: f for f in data["fleet_servers"]}
        self.assertIn("fsrv1", fs_by_id)
        self.assertEqual(fs_by_id["fsrv1"]["holder"], "AA")
        self.assertEqual(fs_by_id["fsrv1"]["pool"], "P")
        self.assertEqual(fs_by_id["fsrv1"]["state"], "member")
        self.assertTrue(fs_by_id["fsrv1"]["can_promote"])
        self.assertIn("尚未登记为常驻主机", fs_by_id["fsrv1"]["why"])
        self.assertNotIn("请先在 hosts.toml 登记", fs_by_id["fsrv1"]["why"])
        unames = [u["name"] for u in data["users"]]
        self.assertIn("alice", unames)
        self.assertNotIn("boss", unames)

    def test_multiuser_user_root_prefix_and_fleet_servers_visibility(self):
        """#330：save_pool 读写/清除 user_root_prefix、异域报错清晰指引、manage_data 返回未入池组内服务器及原因并去重已入 [[hosts]] 机器。"""
        # 1. save_pool 支持新建/保留/修改/清除 user_root_prefix，拦截非法路径
        res = CF.save_pool("a100", label="多用户池", hosts=["h1", "h2"], members=["alice"],
                           exclusive=True, user_root_prefix="/root/data1/{user}", create=True, by="boss")
        self.assertEqual(res["pool"]["user_root_prefix"], "/root/data1/{user}")
        # 未传 user_root_prefix 时保持原值
        res_keep = CF.save_pool("a100", label="多用户池2", hosts=["h1", "h2"], members=["alice"],
                                exclusive=True, create=False, by="boss")
        self.assertEqual(res_keep["pool"]["user_root_prefix"], "/root/data1/{user}")
        # 改为 {person} 占位符
        res_p = CF.save_pool("a100", label="多用户池2", hosts=["h1", "h2"], members=["alice"],
                             exclusive=True, user_root_prefix="/root/data1/{person}", create=False, by="boss")
        self.assertEqual(res_p["pool"]["user_root_prefix"], "/root/data1/{person}")
        # 传空字符串清除
        res_clr = CF.save_pool("a100", label="多用户池2", hosts=["h1", "h2"], members=["alice"],
                               exclusive=True, user_root_prefix="", create=False, by="boss")
        self.assertIsNone(res_clr["pool"]["user_root_prefix"])
        # 非法相对路径 / .. 拦截
        for bad_urp in ("relative/dir", "/root/../etc", "/root/a\nb"):
            with self.assertRaises(CF.ConfigError):
                CF.save_pool("a100", label="多用户池2", hosts=["h1", "h2"], members=["alice"],
                             exclusive=True, user_root_prefix=bad_urp, create=False, by="boss")

        # 2. 不同 worker_home 报错应明确区分调度元数据目录并提示如何统一
        with self.assertRaises(CF.ConfigError) as cm:
            CF.save_pool("a100", label="多用户池2", hosts=["h1", "h3"], members=["alice"], create=False, by="boss")
        self.assertIn("调度元数据目录", str(cm.exception))
        self.assertIn("user_root_prefix", str(cm.exception))
        self.assertIn("重启对应 worker", str(cm.exception))

        self._check_fleet_servers_visibility_and_pool_prefix()

    def _check_fleet_servers_visibility_and_pool_prefix(self):
        # 3. manage_data 返回 pools[].user_root_prefix 与各类未接入 [[hosts]] 的 [[fleet.servers]]，并去重已入 [[hosts]] 项
        CF.save_pool("a100", label="多用户池2", hosts=["h1"], members=["alice"],
                     exclusive=True, user_root_prefix="/root/data1/{user}", create=False, by="boss")
        extra_fleet = """
[[fleet.servers]]
id = "fsrv_hosted"
holder = "AA"
ssh = "root@10.0.0.1"
pool = "P"

[[fleet.servers]]
id = "fsrv_optout"
holder = "AA"
ssh = "root@10.0.0.10"
port = 15002
pool = "P"
manage = false

[[fleet.servers]]
id = "fsrv_borrow"
holder = "BB"
ssh = "root@10.0.0.11"
port = 15003
pool = "P"
borrow_since = "2026-11-30 10:00"

[[fleet.servers]]
id = "fsrv_noacct"
holder = "DD"
ssh = "root@10.0.0.13"
port = 15005
pool = "P2"
"""
        (self.d / "hosts.toml").write_text((self.d / "hosts.toml").read_text() + extra_fleet)
        data = P.manage_data({"regs": [], "pool": {"lists": {}}})
        p_a100 = next(x for x in data["pools"] if x["id"] == "a100")
        self.assertEqual(p_a100["user_root_prefix"], "/root/data1/{user}")
        fs_map = {x["id"]: x for x in data["fleet_servers"]}
        # fsrv_hosted 与 [[hosts]] h1 的 ssh+port 相同，应被 member_manage_state(hosted=True) 去重
        self.assertNotIn("fsrv_hosted", fs_map)
        self.assertEqual(fs_map["fsrv1"]["state"], "member")
        self.assertIn("仅本人调度", fs_map["fsrv1"]["status"])
        self.assertEqual(fs_map["fsrv_optout"]["state"], "monitor_only")
        self.assertIn("仅监控", fs_map["fsrv_optout"]["why"])
        self.assertEqual(fs_map["fsrv_borrow"]["state"], "borrowed")
        self.assertEqual(
            fs_map["fsrv_borrow"]["why"],
            CF.supports(CF.host_caps({"id": "fsrv_borrow", "borrow": {"holder": "BB", "since": 1}}, pool_map={}), "pool_join")[1],
        )
        self.assertEqual(fs_map["fsrv_noacct"]["state"], "no_account")
        self.assertIn("未开通看板账号", fs_map["fsrv_noacct"]["why"])

    def _add_custom_fleet_servers(self):
        extra = """
[[fleet.servers]]
id = "fsrv_borrow"
holder = "BB"
ssh = "root@10.0.0.21"
port = 15021
pool = "P"
borrow_since = "2026-11-30 10:00"

[[fleet.servers]]
id = "fsrv_custom"
holder = "DD"
label = "DD-A100"
ssh = "root@10.0.0.23"
port = 15023
pool = "P"
worker_home = "/data/lab/labmon"
ka_bin = "/data/lab/ka/bin"
"""
        (self.d / "hosts.toml").write_text((self.d / "hosts.toml").read_text() + extra)

    def _check_fleet_promotion(self):
        # 未确认拒绝
        with self.assertRaises(CF.ConfigError):
            P.promote_fleet_server("fsrv_custom", confirmed=False, by="boss")
        # 不存在（含关机删掉了登记的）、借用中拒绝
        with self.assertRaises(CF.ConfigError):
            P.promote_fleet_server("no_such", confirmed=True, by="boss")
        with self.assertRaises(CF.ConfigError):
            P.promote_fleet_server("fsrv_borrow", confirmed=True, by="boss")

        # 正常 promote：继承 label/ssh/port/worker_home/ka_bin，写入 worker=auto、share=pool
        res = P.promote_fleet_server("fsrv_custom", confirmed=True, by="boss")
        self.assertEqual(res["id"], "fsrv_custom")
        raw = CF._read_toml(self.d / "hosts.toml")
        h_ent = next(h for h in raw["hosts"] if h["id"] == "fsrv_custom")
        self.assertEqual(h_ent["label"], "DD-A100")
        self.assertEqual(h_ent["ssh"], "root@10.0.0.23")
        self.assertEqual(h_ent["port"], 15023)
        self.assertEqual(h_ent["worker_home"], "/data/lab/labmon")
        self.assertEqual(h_ent["ka_bin"], "/data/lab/ka/bin")
        self.assertEqual(h_ent["worker"], "auto")
        self.assertEqual(h_ent["share"], "pool")
        self.assertIn("known_hosts", h_ent)

        # 重复 promote 拒绝
        with self.assertRaises(CF.ConfigError):
            P.promote_fleet_server("fsrv_custom", confirmed=True, by="boss")

    def test_promote_and_demote_fleet_server_lifecycle(self):
        """#434：promote/demote 继承字段、拦截各类边界条件（未确认/借用中/已登记/入池中/有活跃任务/非组内来源）并记审计（关了机的已删掉登记，#632）。"""
        self._add_custom_fleet_servers()
        with mock.patch.object(LS, "primary", return_value=True):
            self._check_fleet_promotion()

            # 非源自组内服务器的常驻主机不能 demote
            with self.assertRaises(CF.ConfigError):
                P.demote_fleet_server("h1", by="boss", snap={"hosts": [], "regs": []})

            # 入池后不可 demote
            CF.save_pool("p_test", label="测试池", hosts=["fsrv_custom"], members=["alice"], create=True, by="boss")
            with self.assertRaises(CF.ConfigError) as cm:
                P.demote_fleet_server("fsrv_custom", by="boss", snap={"hosts": [], "regs": []})
            self.assertIn("测试池", str(cm.exception))
            CF.remove_pool("p_test", by="boss", snap={"regs": [], "pool": {"lists": {}}})

            # 有在跑任务、排队任务或活跃登记队列时不可 demote，且 manage_data 标 can_demote=False
            snap_run = {"hosts": [{"id": "fsrv_custom", "status": {"running": [{"name": "j1"}], "waiting": []}}], "regs": []}
            data_run = P.manage_data(snap_run)
            hc = next(h for h in data_run["hosts"] if h["id"] == "fsrv_custom")
            self.assertTrue(hc["from_fleet"])
            self.assertFalse(hc["can_demote"])
            self.assertIn("1 个在跑", hc["demote_why"])
            with self.assertRaises(CF.ConfigError):
                P.demote_fleet_server("fsrv_custom", by="boss", snap=snap_run)

            snap_wait = {"hosts": [{"id": "fsrv_custom", "status": {"running": [], "waiting": [{"name": "j2"}]}}], "regs": []}
            with self.assertRaises(CF.ConfigError):
                P.demote_fleet_server("fsrv_custom", by="boss", snap=snap_wait)

            snap_reg = {"hosts": [], "regs": [{"host": "fsrv_custom", "queues": [{"root": "/r", "jobs": "q.txt", "empty": False}]}]}
            with self.assertRaises(CF.ConfigError):
                P.demote_fleet_server("fsrv_custom", by="boss", snap=snap_reg)

            # 空闲且未入池时正常 demote，移除 [[hosts]] 块并记审计
            res_d = P.demote_fleet_server("fsrv_custom", by="boss", snap={"hosts": [], "regs": []})
            self.assertEqual(res_d["id"], "fsrv_custom")
            raw2 = CF._read_toml(self.d / "hosts.toml")
            self.assertFalse(any(h["id"] == "fsrv_custom" for h in raw2["hosts"]))
            from labmon.records import records
            evs = records()
            msgs = [e.get("msg", "") for e in evs if e.get("kind") == "config" and e.get("host") == "fsrv_custom"]
            self.assertTrue(any("登记为常驻主机" in m for m in msgs), msgs)
            self.assertTrue(any("撤回组内服务器" in m for m in msgs), msgs)

    def _check_restricted_worker(self, stopped, fake_stop):
        from labmon import borrow as B
        # 验证 config.fleet_host_label 与 member_host 同口径（含持有人前后空白）
        s_ws = {"id": "fsrv_ws", "ssh": "root@10.0.0.99", "holder": " AA ", "label": " AA "}
        self.assertEqual(CF.fleet_host_label(s_ws), "99（AA）")
        self.assertEqual(CF.member_host(s_ws, [], "alice")["label"], CF.fleet_host_label(s_ws))

        snap_up = {"hosts": [{"id": "fsrv1", "worker_up": True, "status": {"running": [], "waiting": []}}], "regs": []}
        # promote 旧 member_auto 在跑或状态不可读时，若停旧 worker 失败须中止且不写 [[hosts]]
        for fail_snap in (snap_up, {"hosts": [{"id": "fsrv1", "error": "ssh timeout", "status": None}], "regs": []}):
            with self.assertRaises(CF.ConfigError) as cm_pf:
                P.promote_fleet_server("fsrv1", confirmed=True, by="boss", snap=fail_snap, stop_fn=lambda h, r: (255, "ssh timeout"))
            self.assertIn("已中止操作", str(cm_pf.exception))
            self.assertFalse(any(h["id"] == "fsrv1" for h in CF._read_toml(self.d / "hosts.toml")["hosts"]))

        res_p = P.promote_fleet_server("fsrv1", confirmed=True, by="boss", snap=snap_up, stop_fn=fake_stop)
        self.assertEqual(res_p["id"], "fsrv1")
        self.assertEqual(stopped, [("fsrv1", "promote", True)])

        # 2. 已登记常驻的服务器禁止再进入个人借用流程
        with self.assertRaises(CF.ConfigError) as cm:
            B.begin("fsrv1", account="boss")
        self.assertIn("已登记为常驻主机", str(cm.exception))

        # 3. 无法读取任务状态（error / status=None / stale）或队列未知（queues=None / stale）一律拒撤回
        bad_snaps = [
            {"hosts": [{"id": "fsrv1", "error": "ssh timeout", "status": None}], "regs": []},
            {"hosts": [{"id": "fsrv1", "status": None}], "regs": []},
            {"hosts": [{"id": "fsrv1", "stale": True, "status": {"running": [], "waiting": []}}], "regs": []},
            {"hosts": [{"id": "fsrv1", "status": {"running": [], "waiting": []}}], "regs": [{"host": "fsrv1", "queues": None, "stale": True}]},
        ]
        for bs in bad_snaps:
            data = P.manage_data(bs)
            hf = next(h for h in data["hosts"] if h["id"] == "fsrv1")
            self.assertFalse(hf["can_demote"], f"不可读状态应禁止撤回：{bs}")
            self.assertIn("无法读取", hf["demote_why"])
            with self.assertRaises(CF.ConfigError):
                P.demote_fleet_server("fsrv1", by="boss", snap=bs, stop_fn=fake_stop)

        # 4. 回落普通用户 member_auto 且 worker 在跑时，停旧 worker 失败须中止且保留 [[hosts]]；成功后才撤回
        with self.assertRaises(CF.ConfigError) as cm_df:
            P.demote_fleet_server("fsrv1", by="boss", snap=snap_up, stop_fn=lambda h, r: (255, "ssh timeout"))
        self.assertIn("已中止操作", str(cm_df.exception))
        self.assertTrue(any(h["id"] == "fsrv1" for h in CF._read_toml(self.d / "hosts.toml")["hosts"]))
        stopped.clear()
        res_d = P.demote_fleet_server("fsrv1", by="boss", snap=snap_up, stop_fn=fake_stop)
        self.assertEqual(res_d["id"], "fsrv1")
        self.assertEqual(stopped, [("fsrv1", "demote", False)])

    def _check_monitor_only_worker(self, stopped, fake_stop):
        # 5. 撤回后回到仅监控（manage=false / 未开账号）时同样必须停止遗留常驻 worker
        (self.d / "hosts.toml").write_text((self.d / "hosts.toml").read_text() + """
[[fleet.servers]]
id = "fsrv_mon"
holder = "NOACCT"
ssh = "root@10.0.0.88"
port = 15088
pool = "P"
manage = false
""")
        P.promote_fleet_server("fsrv_mon", confirmed=True, by="boss", snap={"hosts": [], "regs": []}, stop_fn=fake_stop)

        # 6. 已登记常驻的组内服务器在换节点/换人/关机前应被拦截，提示先移出池并撤回常驻登记
        from labmon import fleetops as FO, platform as PL
        cfg_f = F.conf(self.d / "hosts.toml")
        for op_kind, op_kw in (("move", {"spec": "A100"}), ("swap", {"person": "AA"}), ("off", {})):
            with self.assertRaises(PL.PlatformError) as cm_op:
                FO._check_start(op_kind, cfg_f, ["fsrv_mon"], dict(op_kw))
            self.assertIn("撤回常驻登记", str(cm_op.exception))

        # 7. 存在在途平台操作（fleetops.busy）时拒绝登记与撤回
        with mock.patch.object(FO, "busy", return_value={"fsrv_mon": "move"}):
            with self.assertRaises(CF.ConfigError) as cm_busy:
                P.demote_fleet_server("fsrv_mon", by="boss", snap={"hosts": [], "regs": []}, stop_fn=fake_stop)
            self.assertIn("平台操作", str(cm_busy.exception))
        stopped.clear()
        snap_mon = {"hosts": [{"id": "fsrv_mon", "worker_up": True, "status": {"running": [], "waiting": []}}], "regs": []}
        # 8. 撤回为仅监控且旧 worker 在跑时，若停止失败必须中止撤回并保留 [[hosts]]
        with self.assertRaises(CF.ConfigError) as cm_stopfail:
            P.demote_fleet_server("fsrv_mon", by="boss", snap=snap_mon, stop_fn=lambda h, r: (255, "ssh timeout"))
        self.assertIn("已中止操作", str(cm_stopfail.exception))
        self.assertTrue(any(h["id"] == "fsrv_mon" for h in CF._read_toml(self.d / "hosts.toml")["hosts"]))

        # 停止成功后才真正移除 [[hosts]]
        P.demote_fleet_server("fsrv_mon", by="boss", snap=snap_mon, stop_fn=fake_stop)
        self.assertEqual(stopped, [("fsrv_mon", "demote", False)])
        self.assertFalse(any(h["id"] == "fsrv_mon" for h in CF._read_toml(self.d / "hosts.toml")["hosts"]))

    def _check_admin_worker(self, stopped, fake_stop):
        # 9. 管理员本人持有的 member_auto（member_restrict=False 但带 LABMON_NO_KA=1）升格/撤回同样须先严格停旧 worker
        (self.d / "hosts.toml").write_text((self.d / "hosts.toml").read_text() + """
[[fleet.servers]]
id = "fsrv_adm"
holder = "BOSS_P"
ssh = "root@10.0.0.89"
port = 15089
pool = "P"
""")
        with mock.patch.object(U, "people_of", return_value={"boss": ("BOSS_P", None), "alice": ("AA", None)}):
            stopped.clear()
            snap_adm = {"hosts": [{"id": "fsrv_adm", "worker_up": True, "status": {"running": [], "waiting": []}}], "regs": []}
            P.promote_fleet_server("fsrv_adm", confirmed=True, by="boss", snap=snap_adm, stop_fn=fake_stop)
            self.assertEqual(stopped, [("fsrv_adm", "promote", False)])
            with self.assertRaises(CF.ConfigError) as cm_admf:
                P.demote_fleet_server("fsrv_adm", by="boss", snap=snap_adm, stop_fn=lambda h, r: (255, "ssh timeout"))
            self.assertIn("已中止操作", str(cm_admf.exception))
            self.assertTrue(any(h["id"] == "fsrv_adm" for h in CF._read_toml(self.d / "hosts.toml")["hosts"]))
            stopped.clear()
            P.demote_fleet_server("fsrv_adm", by="boss", snap=snap_adm, stop_fn=fake_stop)
            self.assertEqual(stopped, [("fsrv_adm", "demote", False)])

    def test_promote_demote_codex_fixes(self):
        """#434 审查回归：受限 worker 权限模式切换、唯一显示名复用、常驻机禁止个人借用、状态不可读拒撤回。"""
        from labmon import fleetops as FO

        # 1. 受限 member_auto（fsrv1，持有人 AA 对应普通用户 alice）promote/demote 均平滑停止旧模式 worker
        stopped: list[tuple[str, str, bool]] = []

        def fake_stop(h, reason):
            stopped.append((h["id"], reason, bool(h.get("member_restrict"))))
            return 0, ""

        with mock.patch.object(LS, "primary", return_value=True):
            self._check_restricted_worker(stopped, fake_stop)
            self._check_monitor_only_worker(stopped, fake_stop)
            self._check_admin_worker(stopped, fake_stop)
            with mock.patch.object(FO, "busy", return_value={"fsrv_mon": "move"}):
                with self.assertRaises(CF.ConfigError) as cm_pbusy:
                    P.promote_fleet_server("fsrv_mon", confirmed=True, by="boss", snap={"hosts": [], "regs": []}, stop_fn=fake_stop)
                self.assertIn("平台操作", str(cm_pbusy.exception))

    def test_save_pool_blocks_domain_switch_with_active_lists(self):
        """Codex P2-1：池的共享队列里还有清单时，拒绝编辑切换到另一 worker_home 共享域；清单清空后才允许切换。"""
        CF.save_pool("a100", label="A100 池", hosts=["h1"], members=["alice"], create=True, by="boss")
        before = (self.d / "hosts.toml").read_text()
        snap_shared = {
            "regs": [{"host": "pool:a100", "state": "pool", "home": "/data/lab/labmon", "queues": [{"root": "/data/lab/pa", "jobs": "jobs/q1.txt", "project": "pa", "shared": "a100"}]}],
        }
        for label, sn in (("共享", snap_shared),):
            with self.assertRaises(CF.ConfigError, msg=label) as e:
                CF.save_pool("a100", label="A100 池", hosts=["h3"], members=["alice"], create=False, by="boss", snap=sn)
            self.assertIn("共享域", str(e.exception))
            self.assertEqual((self.d / "hosts.toml").read_text(), before)
        # 清单清空后允许切换到新共享域
        res = CF.save_pool("a100", label="A100 池", hosts=["h3"], members=["alice"], create=False, by="boss",
                           snap={"regs": []})
        self.assertTrue(res["changed"])
        self.assertEqual(res["pool"]["worker_home"], "/data/other/labmon")

    def test_pool_activity_counts_shared_only(self):
        """池还没跑完的清单（#671 PR4a）：共享队列里没空、没休眠的；空的、休眠的、别的池的、旧的整条登记不算，不阻断删池或切域。"""
        CF.save_pool("a100", label="A100 池", hosts=["h1"], members=["alice"], create=True, by="boss")
        snap_done = {"regs": [
            {"host": "pool:a100", "state": "pool", "home": "/data/lab/labmon", "queues": [
                {"root": "/data/lab/pa", "jobs": "jobs/done.txt", "project": "pa", "shared": "a100", "empty": True},
                {"root": "/data/lab/pa", "jobs": "jobs/zz.txt", "project": "pa", "shared": "a100", "sleeping": True},
            ]},
            {"host": "h1", "state": "active", "queues": [{"root": "/data/lab/pa", "jobs": "jobs/x.txt", "project": "pa", "pool": "other"}]},
        ]}
        self.assertEqual(P.pool_activity("a100", snap=snap_done), {"lists": 0})
        res = CF.save_pool("a100", label="A100 池", hosts=["h3"], members=["alice"], create=False, by="boss", snap=snap_done)
        self.assertEqual(res["pool"]["worker_home"], "/data/other/labmon")
        snap_live = {"regs": snap_done["regs"] + [
            {"host": "pool:a100", "state": "pool", "queues": [{"root": "/data/other/pa", "jobs": "jobs/new.txt", "project": "pa", "shared": "a100"},
                                                              {"root": "/data/other/pa", "jobs": "jobs/old.txt", "project": "pa"}]}]}
        self.assertEqual(P.pool_activity("a100", snap=snap_live), {"lists": 1})
        msg = CF.remove_pool("a100", force=False, by="boss", snap=snap_done)
        self.assertIn("已删除", msg)

    def test_project_snapshot_host_pool_badge_and_isolation(self):
        """项目快照 hosts[] 透传 pool_id/pool_label（#251）：管理员与池成员可见，非池成员不泄露池名，未入池/临时/已归还主机不设。"""
        from labmon import collect as CL
        from labmon import projects as PJ
        from labmon.state import save_json

        CF.save_pool("a100", label="A100 共有池", hosts=["h1"], members=["alice"], create=True, by="boss")
        for pid, owner in (("p-admin", "boss"), ("p-alice", "alice"), ("p-bob", "bob"), ("p-anon", None)):
            f = PJ.cfg_file(pid)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(f'[project]\nid = "{pid}"\n')
            if owner:
                save_json(f.parent / "meta.json", {"owner": owner})

        def run_hosts(pid: str) -> dict[str, dict]:
            cfg = {
                "id": pid,
                "hosts": [
                    {"id": "h1", "label": "h1（A100）", "ssh": None, "returned": None, "mounts": [], "checks": []},
                    {"id": "h2", "label": "h2（未入池）", "ssh": None, "returned": None, "mounts": [], "checks": []},
                    {"id": "eph1", "label": "colab-t4", "ephemeral": True, "returned": None, "mounts": [], "checks": []},
                    {"id": "ret1", "label": "已归还", "ssh": None, "returned": 1700000000, "mounts": [], "checks": []},
                ],
                "queues": [],
            }
            probes = {
                "h1": ({"t": 1700001000, "gpu": [], "cgroup": {}, "mounts": {}, "checks": {}}, None),
                "h2": ({"t": 1700001000, "gpu": [], "cgroup": {}, "mounts": {}, "checks": {}}, None),
                "eph1": ({"online": True, "instance_id": "inst-1", "gpu": [], "cgroup": {}, "storage": []}, None),
                "ret1": (None, None),
            }
            snap: dict = {"hosts": [], "alerts": []}
            sd = self.d / f"sd_{pid}"
            sd.mkdir(parents=True, exist_ok=True)
            CL._hosts(cfg, probes, False, {"hosts": []}, snap, {}, [], sd, 1700001000.0)
            return {h["id"]: h for h in snap["hosts"]}

        # 管理员名下项目、无主项目与池成员 alice 项目均透传 pool_id / pool_label
        for pid in ("p-admin", "p-anon", "p-alice"):
            by = run_hosts(pid)
            self.assertEqual(by["h1"].get("pool_id"), "a100", pid)
            self.assertEqual(by["h1"].get("pool_label"), "A100 共有池", pid)
            for other in ("h2", "eph1", "ret1"):
                self.assertNotIn("pool_id", by[other], f"{pid}/{other}")
                self.assertNotIn("pool_label", by[other], f"{pid}/{other}")

        # 非池成员 bob 的项目不泄露池名
        by_bob = run_hosts("p-bob")
        self.assertNotIn("pool_id", by_bob["h1"])
        self.assertNotIn("pool_label", by_bob["h1"])


class PoolHttpBase:
    def _start_listeners(self, *, public_ops=False):
        import threading
        import urllib.error
        import urllib.request
        from fixtures import board

        srv = board(self, scopes=("admin",), name="boss", role="admin")
        pub = S.Listener(("127.0.0.1", 0), srv)
        threading.Thread(target=pub.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(pub.server_close)
        self.addCleanup(pub.shutdown)
        if public_ops:
            U.set_public_ops("boss", True, "test")
        admin_tok = make_token("boss", role="admin", scopes=("admin",))
        user_tok = make_token("alice", role="user", scopes=("read", "project"))
        lan_base = f"http://127.0.0.1:{srv.server_address[1]}"
        pub_base = f"http://127.0.0.1:{pub.server_address[1]}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(base: str, method: str, path: str, tok: str, body: dict | None = None):
            data = json.dumps(body).encode() if body is not None else None
            hdr = {"Authorization": f"Bearer {tok}"}
            if method == "POST":
                hdr["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, method=method, headers=hdr)
            try:
                with opener.open(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode())

        return srv, call, lan_base, pub_base, admin_tok, user_tok


class PoolGuiHttpTest(PoolHttpBase, PoolGuiBase, MediumTest):
    def _check_route_permissions(self, call, lan_base, pub_base, admin_tok, user_tok):
        # 2. 普通用户一律 403
        for method, path, body in (
            ("GET", "/api/pools/options", None),
            ("POST", "/api/pools/save", {"id": "p2", "hosts": ["h3"], "members": [], "create": True}),
            ("POST", "/api/pools/remove", {"id": "a100"}),
            ("POST", "/api/fleet/promote", {"id": "fsrv1", "confirmed": True}),
            ("POST", "/api/fleet/demote", {"id": "fsrv1"}),
        ):
            st, err = call(lan_base, method, path, user_tok, body)
            self.assertEqual(st, 403, f"普通用户应 403：{method} {path} → {st} {err}")

        # 3. 公网入口（即使管理员开启了 public_ops）一律 404
        for method, path, body in (
            ("GET", "/api/pools/options", None),
            ("POST", "/api/pools/save", {"id": "p2", "hosts": ["h3"], "members": [], "create": True}),
            ("POST", "/api/pools/remove", {"id": "a100"}),
            ("POST", "/api/fleet/promote", {"id": "fsrv1", "confirmed": True}),
            ("POST", "/api/fleet/demote", {"id": "fsrv1"}),
        ):
            st, err = call(pub_base, method, path, admin_tok, body)
            self.assertEqual(st, 404, f"公网入口应 404：{method} {path} → {st} {err}")

        # 4. 校验失败返回 409（含未确认 confirmed=false）
        st, err = call(lan_base, "POST", "/api/pools/save", admin_tok,
                       {"id": "bad_mix", "hosts": ["h1", "h3"], "members": [], "create": True})
        self.assertEqual(st, 409, err)
        st, err = call(lan_base, "POST", "/api/fleet/promote", admin_tok,
                       {"id": "fsrv1", "confirmed": False})
        self.assertEqual(st, 409, err)
        st, err = call(lan_base, "POST", "/api/fleet/promote", admin_tok,
                       {"id": "fsrv1", "confirmed": "yes"})
        self.assertEqual(st, 400, err)

    def _check_fleet_routes(self, srv, call, lan_base, admin_tok):
        # 4b. 内网管理员一键 promote 与 demote（均唤醒采集并写 config 审计）
        srv.overview.wake.clear()
        st, out = call(lan_base, "POST", "/api/fleet/promote", admin_tok,
                       {"id": "fsrv1", "confirmed": True})
        self.assertEqual(st, 200, out)
        self.assertTrue(srv.overview.wake.is_set())
        self.assertEqual(out["id"], "fsrv1")
        st, opts2 = call(lan_base, "GET", "/api/pools/options", admin_tok)
        self.assertEqual(st, 200, opts2)
        self.assertTrue(any(h["id"] == "fsrv1" and h["from_fleet"] and h["can_demote"] for h in opts2["hosts"]))
        self.assertFalse(any(f["id"] == "fsrv1" for f in opts2["fleet_servers"]))

        srv.overview.wake.clear()
        st, out = call(lan_base, "POST", "/api/fleet/demote", admin_tok, {"id": "fsrv1"})
        self.assertEqual(st, 200, out)
        self.assertTrue(srv.overview.wake.is_set())
        st, opts3 = call(lan_base, "GET", "/api/pools/options", admin_tok)
        self.assertEqual(st, 200, opts3)
        self.assertFalse(any(h["id"] == "fsrv1" for h in opts3["hosts"]))
        self.assertTrue(any(f["id"] == "fsrv1" and f["can_promote"] for f in opts3["fleet_servers"]))

    def test_http_routes_security_lan_user_standby(self):
        """HTTP 接口安全红线：内网管理员读写正常并唤醒采集；普通用户 403；公网（含开启 public_ops 管理员）一律 404；备用机写操作 409。"""
        # 开启 boss 的公网平台操作，验证池管理仍严格 lan=True 绝不随 public_ops 开放
        srv, call, lan_base, pub_base, admin_tok, user_tok = self._start_listeners(public_ops=True)
        with U._edit() as d:
            d["users"]["boss"]["fleet_person"] = "AA"
        with mock.patch.object(LS, "primary", return_value=True):
            # 1. 内网管理员读取 options、新建、编辑、删除
            st, data = call(lan_base, "GET", "/api/pools/options", admin_tok)
            self.assertEqual(st, 200, data)
            self.assertTrue(any(h["id"] == "h1" for h in data["hosts"]))
            self.assertTrue(any(f["id"] == "fsrv1" for f in data["fleet_servers"]))
            self.assertTrue(any(u["name"] == "alice" for u in data["users"]))

            srv.overview.wake.clear()
            st, out = call(lan_base, "POST", "/api/pools/save", admin_tok,
                           {"id": "a100", "label": "A100 池", "hosts": ["h1", "h2"], "members": ["alice"],
                            "exclusive": True, "user_root_prefix": "/root/data1/{user}", "create": True})
            self.assertEqual(st, 200, out)
            self.assertTrue(srv.overview.wake.is_set())
            self.assertIn("a100", CF.pools())
            self.assertEqual(CF.pools()["a100"]["user_root_prefix"], "/root/data1/{user}")
            # #671 PR4a：池只用共享队列，没有调度方式开关；旧客户端带的 shared 不认、不写进 hosts.toml
            st, out = call(lan_base, "POST", "/api/pools/save", admin_tok,
                           {"id": "a100", "label": "A100 池", "hosts": ["h1", "h2"], "members": ["alice"], "shared": True})
            self.assertEqual(st, 200, out)
            self.assertNotIn("shared", CF.pools()["a100"])
            self.assertNotIn("shared", (self.d / "hosts.toml").read_text())

            self._check_route_permissions(call, lan_base, pub_base, admin_tok, user_tok)
            self._check_fleet_routes(srv, call, lan_base, admin_tok)

            # 5. 内网管理员正常删除
            srv.overview.wake.clear()
            st, out = call(lan_base, "POST", "/api/pools/remove", admin_tok, {"id": "a100"})
            self.assertEqual(st, 200, out)
            self.assertTrue(srv.overview.wake.is_set())
            self.assertEqual(CF.pools(), {})

        # 6. 备用机拦截写操作返回 409（含 standby=True）
        with mock.patch.object(LS, "primary", return_value=False):
            st, err = call(lan_base, "POST", "/api/pools/save", admin_tok,
                           {"id": "sb", "hosts": ["h1"], "members": [], "create": True})
            self.assertEqual(st, 409, err)
            self.assertTrue(err.get("standby"))
            st, err = call(lan_base, "POST", "/api/pools/remove", admin_tok, {"id": "sb"})
            self.assertEqual(st, 409, err)
            self.assertTrue(err.get("standby"))
            st, err = call(lan_base, "POST", "/api/fleet/promote", admin_tok, {"id": "fsrv1", "confirmed": True})
            self.assertEqual(st, 409, err)
            self.assertTrue(err.get("standby"))
            st, err = call(lan_base, "POST", "/api/fleet/demote", admin_tok, {"id": "fsrv1"})
            self.assertEqual(st, 409, err)
            self.assertTrue(err.get("standby"))

    def test_worker_rm_deleted_named_pool_pending_list(self):
        """Codex P2-2：强制删除命名池后，仍可经 worker rm pool:<id> 按快照 home 精准撤回共享清单（含普通用户撤自己项目），而未知池名仍报错。"""
        import urllib.error
        import urllib.request
        from fixtures import board
        from labmon import projects as PJ
        from labmon.state import save_json, state_dir

        CF.save_pool("p1", label="默认域池", hosts=["h1"], members=["alice"], create=True, by="boss")
        CF.save_pool("a100", label="他域池", hosts=["h3"], members=["alice"], create=True, by="boss")
        PJ.put_config("pa", 'id = "pa"\n', owner="alice")
        snap = {
            "hosts": [make_host_entry("h1", gpus=1, busy_gpus=0), make_host_entry("h3", gpus=1, busy_gpus=0)],
            "pool": {"lists": {"a100|/data/other/pa|jobs/q1.txt": {"pool": "a100", "root": "/data/other/pa", "jobs": "jobs/q1.txt", "done": False}}},
            "regs": [
                {"host": "pool:a100", "state": "pool", "home": "/data/other/labmon", "queues": [
                    {"root": "/data/other/pa", "jobs": "jobs/q1.txt", "project": "pa", "shared": "a100"},
                ]},
            ],
        }
        save_json(state_dir() / "snapshot.json", snap)
        msg = CF.remove_pool("a100", force=True, by="boss", snap=snap)
        self.assertIn("labmon worker rm pool:a100", msg)
        self.assertNotIn("a100", CF.pools())

        # ① CLI / api.worker 撤回已删命名池的共享清单：必须携带 /data/other/labmon 并通过 h3 执行，而不是误连 h1
        seen_ssh = []
        with mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(W, "ssh", side_effect=lambda h, cmd, *a, **k: seen_ssh.append((h["id"], h["worker_home"], cmd)) or (0, "已移除\n")):
            r = A.worker("rm", "pool:a100", ["/data/other/pa", "jobs/q1.txt"])
        self.assertEqual(r["rc"], 0, r)
        self.assertEqual(seen_ssh[0][0], "h3")
        self.assertEqual(seen_ssh[0][1], "/data/other/labmon")
        self.assertIn("--host pool:a100", seen_ssh[0][2])

        # ② 乱写从未存在且快照无残留的命名池仍报找不到算力池，不误连别的共享域
        r_bad = A.worker("rm", "pool:ghost", ["/data/other/pa", "jobs/q1.txt"])
        self.assertEqual(r_bad["rc"], 3)
        self.assertIn("找不到算力池", r_bad["err"])

        # ③ 普通用户经 HTTP API 撤回已删命名池里自己项目的共享清单：按 need_reg 核准放行
        srv = board(self, scopes=("admin",), name="boss", role="admin")
        save_json(state_dir() / "snapshot.json", snap)
        user_tok = make_token("alice", role="user", scopes=("read", "project"))
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            base + "/api/worker/rm",
            data=json.dumps({"host": "pool:a100", "args": ["/data/other/pa", "jobs/q1.txt"]}).encode(),
            method="POST",
            headers={"Authorization": f"Bearer {user_tok}", "Content-Type": "application/json"},
        )
        seen_ssh.clear()
        with mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(W, "ssh", side_effect=lambda h, cmd, *a, **k: seen_ssh.append((h["id"], cmd)) or (0, "已移除\n")):
            with opener.open(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode())
        self.assertEqual(body["rc"], 0, body)
        self.assertEqual(seen_ssh[0][0], "h3")


class PoolWeightsBase(Base):
    """#455：按算力池独立配置多用户调度权重 [[pools]].member_weights（配置解析/校验/写回/删人清理/pool.tick 挑机/sched.json 下发/HTTP 权限）。"""

    def setUp(self):
        super().setUp()
        (self.d / "hosts.toml").write_text(
            '[[hosts]]\nid = "h1"\nlabel = "主机 1"\nssh = "root@10.0.0.1"\nworker_home = "/data/lab/labmon"\n\n'
            '[[hosts]]\nid = "h2"\nlabel = "主机 2"\nssh = "root@10.0.0.2"\nworker_home = "/data/lab/labmon"\n\n'
            '[[hosts]]\nid = "h3"\nlabel = "池外共享机"\nssh = "root@10.0.0.3"\nworker_home = "/data/lab/labmon"\n'
        )


class PoolWeightsHttpTest(PoolHttpBase, PoolWeightsBase, MediumTest):
    def test_http_save_member_weights_security_and_manage_data(self):
        _, call, lan_base, pub_base, admin_tok, user_tok = self._start_listeners()
        # 内网管理员带 member_weights 新建池成功，manage_data 返回 member_weights 与 admins
        code, body = call(lan_base, "POST", "/api/pools/save", admin_tok, {
            "id": "a100", "label": "A100 池", "hosts": ["h1", "h2"],
            "members": ["alice", "bob"], "member_weights": {"alice": 3, "bob": 1}, "exclusive": True, "create": True,
        })
        self.assertEqual(code, 200, body)
        self.assertEqual(body["pool"]["member_weights"], {"alice": 3})
        code_o, opts = call(lan_base, "GET", "/api/pools/options", admin_tok)
        self.assertEqual(code_o, 200)
        self.assertEqual(opts["pools"][0]["member_weights"], {"alice": 3})
        self.assertEqual([a["name"] for a in opts["admins"]], ["boss"])
        # 普通用户 POST /api/pools/save 返回 403，公网管理员返回 404，非法类型返回 400
        c_u, _ = call(lan_base, "POST", "/api/pools/save", user_tok, {
            "id": "a100", "hosts": ["h1"], "members": ["alice"], "member_weights": {"alice": 5}, "create": False,
        })
        self.assertEqual(c_u, 403)
        c_p, _ = call(pub_base, "POST", "/api/pools/save", admin_tok, {
            "id": "a100", "hosts": ["h1"], "members": ["alice"], "member_weights": {"alice": 5}, "create": False,
        })
        self.assertEqual(c_p, 404)
        c_bad, _ = call(lan_base, "POST", "/api/pools/save", admin_tok, {
            "id": "a100", "hosts": ["h1"], "members": ["alice"], "member_weights": [1, 2], "create": False,
        })
        self.assertEqual(c_bad, 400)


class PoolInlineWeightTest(MediumTest):
    def setUp(self):
        self.d = isolated(self, lan="on", primary=True)
        self.admin = make_token("testadmin")
        self.member = make_token("testmember", role="user", scopes=("read", "project"))
        for user in ("testpeer", "testother"):
            make_token(user, role="user", scopes=("read",))
        CF.hosts_file().write_text(SHARED_HOSTS.format(pools="""
[pools.pa]
hosts = ["h1", "h2"]
members = ["testmember", "testpeer"]
[pools.pa.member_weights]
testpeer = 2

[pools.pb]
hosts = ["h3"]
members = ["testmember", "testother"]
member_weights = { testmember = 4 }
"""))
        self.body = {"id": "pa", "user": "testmember", "weight": 2.5}
        self.path = "/api/pools/weight"
        self.send = self.enterContext(mock.patch.object(S.O, "_write_host_sched", return_value=(True, "")))

    def _priority_config(self, **kwargs):
        return CF.save_pool("pa", hosts=["h1", "h2"], members=["testmember", "testpeer"], **kwargs)["pool"]

    def test_share_group_config_and_domain(self):
        self.assertEqual(self._priority_config(share_group=" Group-1 ")["share_group"], "group-1")
        self.assertEqual(self._priority_config()["share_group"], "group-1")
        for invalid in (True, 2, ["a"], "a b", "a" * 33):
            with self.assertRaises(CF.ConfigError):
                self._priority_config(share_group=invalid)
        CF.save_pool("pb", hosts=["h3"], members=["testmember"], share_group="GROUP-1")
        self.assertEqual(CF.pool_share_scope("pa", CF.pools()), ["pa", "pb"])
        path = CF.hosts_file()
        before = path.read_bytes()
        with self.assertRaisesRegex(CF.ConfigError, "同一共享盘"):
            CF.edit_host("h3", {"worker_home": "/other"}, "改盘")
        self.assertEqual(path.read_bytes(), before)
        self.assertIsNone(self._priority_config(share_group=None)["share_group"])
        self.assertEqual(CF.pool_share_scope("pa", CF.pools()), ["pa"])
        path.write_text(path.read_text().replace("[pools.pa]", '[pools.pa]\nowner = "testmember"'))
        with self.assertRaisesRegex(CF.ConfigError, "个人池"):
            self._priority_config(share_group="g")

    def test_group_save_and_explicit_one(self):
        body = dict(id="pa", hosts=["h1", "h2"], members=["testmember"], share_group="G",
                    member_weights={"TESTADMIN": 1, "testmember": 1})
        code, _, raw = memory_request("/api/pools/save", self.admin, body=body)
        self.assertEqual(code, 200, raw)
        reply = json.loads(raw)
        self.assertEqual(reply["share_state"], "pending")
        self.assertEqual(reply["pool"]["share_group"], "g")
        self.assertEqual(reply["pool"]["member_weights"], {"testadmin": 1})
        self.assertEqual(self._priority_config(member_weights={})["member_weights"], {"testadmin": 1})
        self.assertFalse(CF.set_pool_member_weight("pa", "testadmin", None)["member_weights"])
        self.assertEqual(CF.set_pool_member_weight("pa", "testadmin", 1)["member_weights"], {"testadmin": 1})
        self.assertFalse(self._priority_config(admin_priority=True)["member_weights"])
        self.assertFalse(self._priority_config(share_group="  ")["share_group"])
        self.assertEqual(memory_request("/api/pools/save", self.member, body=body)[0], 403)
        self.send.assert_not_called()

    def test_priority_toggle_and_private_pool(self):
        self.assertIs(CF.pools()["pa"]["admin_priority"], False)
        CF.set_pool_member_weight("pa", "testadmin", 9)
        enabled = self._priority_config(admin_priority=True)
        self.assertEqual(enabled["member_weights"], {"testpeer": 2})
        self.assertTrue(self._priority_config()["admin_priority"])
        self.assertEqual(self._priority_config(member_weights={"TESTADMIN": 7, "testpeer": 3})["member_weights"], {"testpeer": 3})
        self.assertTrue(P.manage_data({})["pools"][0]["admin_priority"])
        self.assertFalse(self._priority_config(admin_priority=False)["admin_priority"])
        self.assertNotIn("admin_priority", CF.hosts_file().read_text())
        self.assertEqual(CF.set_pool_member_weight("pa", "testadmin", 4)["weight"], 4)
        for invalid in (1, "true", None):
            with self.assertRaisesRegex(CF.ConfigError, "布尔"):
                self._priority_config(admin_priority=invalid)
        path = CF.hosts_file()
        path.write_text(path.read_text().replace("[pools.pa]", '[pools.pa]\nowner = "testmember"'))
        before = path.read_bytes()
        with self.assertRaisesRegex(CF.ConfigError, "仅共有"):
            self._priority_config(admin_priority=True)
        self.assertEqual(path.read_bytes(), before)

    def test_priority_save_and_weight_api(self):
        body = {"id": "pa", "hosts": ["h1", "h2"], "members": ["testmember", "testpeer"],
                "admin_priority": True, "member_weights": {"testadmin": 9, "testpeer": 2}}
        for invalid in (1, None, "false"):
            code, _, _ = memory_request("/api/pools/save", self.admin, body={**body, "admin_priority": invalid})
            self.assertEqual(code, 400)
        code, _, raw = memory_request("/api/pools/save", self.admin, body=body)
        self.assertEqual(code, 200, raw)
        pool = json.loads(raw)["pool"]
        self.assertTrue(pool["admin_priority"])
        self.assertEqual(pool["member_weights"], {"testpeer": 2})
        for value in (None, 3):
            code, _, raw = memory_request(self.path, self.admin, body={**self.body, "user": "TESTADMIN", "weight": value})
            self.assertEqual(code, 400)
            self.assertIn("管理员非抢占优先", str(json.loads(raw)))
        self.send.assert_not_called()
        code, _, raw = memory_request(self.path, self.admin, body=self.body)
        self.assertEqual(code, 200, raw)
        self.assertEqual(json.loads(raw)["member_weights"], {"testpeer": 2, "testmember": 2.5})

    def _priority_projects(self):
        owners = {"high": "testadmin", "low": "testmember", "peer": "testpeer"}
        for pid, user in owners.items():
            PJ.put_config(pid, f'id = "{pid}"\n', owner=user)
        return {pid: F.share_key(F.account_person(user)) for pid, user in owners.items()}

    def test_joint_preference_uses_all_effective_admins(self):
        make_token("u2", role="admin")
        PJ.put_config("p2", 'id = "p2"\n', owner="u2")
        owners = self._priority_projects()
        self._priority_config(admin_priority=True)
        pm = CF.pools()
        pm["pa"]["member_weights"].update(testadmin=9, u2=3)
        _, put = S.O._to_worker([], 1700000000, {"owner": owners}, pool_map=pm)
        host = next(h for h in CF.all_hosts() if h["id"] == "h1")
        pol = put(host)["sched.json"]
        self.assertEqual(pol["owner_projects"], ["high", "p2"])
        self.assertEqual(pol["person_weight"], {owners["peer"]: 2})

    def test_priority_worker_policy_is_per_pool(self):
        from fixtures import load_worker
        owners = self._priority_projects()
        self._priority_config(admin_priority=True)
        pm = CF.pools()
        self.assertEqual(pm["pa"]["worker_home"], pm["pb"]["worker_home"])
        # 模拟手写配置或成员升为管理员后尚未清理的旧权重。
        pm["pa"]["member_weights"]["testadmin"] = 99
        _, put = S.O._to_worker([], 1700000000, {"owner": owners}, pool_map=pm)
        module = load_worker({"LABMON_HOME": str(self.d)})
        worker = object.__new__(module.Worker)
        path = self.d / "sched.json"
        worker.p = type("Paths", (), {"sched": str(path)})()
        hosts = {h["id"]: h for h in CF.all_hosts()}
        for hid, pid in (("h1", "pa"), ("h3", "pb")):
            worker.host = hid
            doc = put(hosts[hid])["sched.json"]
            write_atomic(path, json.dumps(doc))
            policy = worker.policy()
            self.assertEqual(policy["pool"], pid)
            self.assertIs(policy["admin_prio"], pid == "pa")
            self.assertEqual(policy["own"], owners)
            self.assertEqual(policy["pw"], {owners["peer"]: 2} if pid == "pa" else {owners["low"]: 4})
            self.assertEqual(policy.get("owner_projects", []), ["high"] if pid == "pa" else [])
            use = {"high": 1000000, "low": 0}
            def key(project):
                return module.fair_key({"project": project, "since": 1}, {"low"}, policy, use)
            self.assertGreater(key("high")[1], key("low")[1])
            self.assertEqual(key("high") < key("low"), pid == "pa")
            self._assert_non_preemptive(module, policy, use, "high" if pid == "pa" else "low")

    def _assert_non_preemptive(self, module, policy, use, expected):
        now = 1700000000
        busy = {"key": "busy", "lane": "busy", "name": "busy", "project": "low", "t0": now - 60,
                "t1": now + 600, "gpus": ["g0"], "vram": {"g0": 30000}, "ram": 1, "cpu": 1,
                "excl": None, "tag": None, "hold": False, "ngpu": 1, "use": {}, "cards": 1}
        snap = {"cards": [{"i": 0, "uuid": "g0", "total": 40000, "free": 40000, "keep": 0, "other": 0, "ka": False}],
                "room": None, "margin": 8, "limit": None, "cpu_cap": None, "cpu_room": None, "jobs": [busy],
                "ext": [], "gp": [], "cpu": 0, "holds": {}, "tags": {}, "owner": set(), "who": "对方",
                "kept": False, "cut": None, "brief": True}
        queues = []
        for project in ("low", "high"):
            row = {"key": project, "lane": project, "project": project, "allowed": None, "since": now - 10}
            job = {**row, "name": project, "ngpu": 1, "vram": 30, "ram": 1, "cpus": 1, "src": "提示值",
                   "ram_src": "提示值", "cpu_src": "提示值", "excl": None, "tag": None, "hold": False,
                   "dur": 20, "cut": 24, "cards": 1, "charge": 0.33}
            queues.append({**row, "kind": "queue", "par": 1, "jobs": [job]})
        jobs, stuck = module.simulate(now, snap, queues, set(), pol=policy, use=use)
        self.assertFalse(stuck)
        starts = {j["name"]: j["t0"] for j in jobs if j["name"] in ("low", "high")}
        self.assertEqual(sorted(starts.values()), [busy["t1"], busy["t1"] + 1200])
        self.assertEqual(starts[expected], busy["t1"])

    def test_priority_stats_and_summary(self):
        self._priority_projects()
        self._priority_config(admin_priority=True, member_weights={})
        running = [{"project": p, "name": p, "gpus": [f"GPU-h1-{i}"]} for i, p in enumerate(("high", "low", "low", "peer"))]
        waiting = [{"project": "high", "name": "next", "shared": "pa", "root": "/d/a", "queue": "q.txt", "pos": {"n": 1}}]
        host = make_host_entry("h1", gpus=5, busy_gpus=4, running=running, waiting=waiting,
                               share={"pool": "pa", "contended": True, "use": {}, "cuse": {"high": 98, "low": 2, "peer": 1}})
        host["status"]["shared_scope"] = {"pa": None}
        admin = who("testadmin", "admin")
        snap = P.tick([host], [], 1700000000)
        P.attach_member_usage(snap, {"high": {"h1": {"gpu_h": 5, "cpu_h": 7}}}, [])
        pool = P.summary(snap, admin)["pools"][0]
        self.assertTrue(pool["admin_priority"])
        self.assertEqual((pool["total_w"], pool["active_w"], pool["crank_n"]), (2, 2, 2))
        self.assertEqual([r["pct"] for r in pool["shares"]], [50, 50])
        first, *others = pool["user_stats"]
        self.assertTrue(first["admin_priority"])
        self.assertEqual((first["weight"], first["deserved"], first["deserved_pct"], first["crank"]), (0, 0, 0, None))
        self.assertEqual((first["running"], first["queued"], first["gpus"], first["gpu_h"], first["cpu_h"]), (1, 1, 1, 5, 7))
        self.assertEqual(first["projects"], {"high": {"running": 1, "queued": 1}})
        self.assertIsNone(first["puse"])
        self.assertIsNone(first.get("used_pct"))
        self.assertEqual([r["cuse_sum"] for r in others], [3, 3])
        self.assertAlmostEqual(sum(r["used_pct"] for r in others), 100)
        self.assertEqual([(r["deserved"], r["deserved_pct"]) for r in others], [(2, 50), (2, 50)])
        acc = U.Access({"low"}, {"h1"}, {"h1"})
        with mock.patch.object(U, "people_of", return_value={"testadmin": ("示例甲", None)}):
            view = P.summary(snap, who("testmember"), acc)["pools"][0]
        self.assertTrue(view["admin_priority"])
        self.assertEqual(view["my_stat"]["deserved_all"], 2)
        top = view["user_stats"][0]
        self.assertTrue(top["admin_priority"])
        self.assertFalse({"projects", "user", "pk", "admin"} & top.keys())
        self._priority_config(admin_priority=False)
        off = P.summary(P.tick([host], [], 1700000000), admin)["pools"][0]
        self.assertFalse(off["admin_priority"])
        self.assertEqual((off["total_w"], off["active_w"]), (2, 2))
        self.assertEqual(sorted(r["deserved"] for r in off["user_stats"]), [0, 2, 2])
        self.assertFalse(any(r.get("admin_priority") for r in off["user_stats"]))

    def test_only_target_pool_sync_and_reset(self):
        before = CF.pools()["pb"]
        for value in (2.5, 1, 1000, None):
            self.send.reset_mock()
            code, _, raw = memory_request(self.path, self.admin, body={**self.body, "weight": value})
            self.assertEqual(code, 200, raw)
            out = json.loads(raw)
            expected = {"testpeer": 2}
            if value not in (1, None):
                expected["testmember"] = value
            self.assertEqual(out["weight"], value or 1)
            self.assertEqual(out["member_weights"], expected)
            self.assertEqual(CF.pools()["pa"]["member_weights"], expected)
            self.assertEqual(CF.pools()["pb"], before)
            self.assertCountEqual([c.args[0]["id"] for c in self.send.call_args_list], ["h1", "h2"])
            for call in self.send.call_args_list:
                self.assertEqual(call.args[1]["pool"], "pa")
                self.assertEqual(call.args[1]["person_weight"], {F.share_key(F.account_person(u)): w for u, w in expected.items()})
        self.send.reset_mock()
        code, _, raw = memory_request(self.path, self.admin, body={**self.body, "weight": 1})
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(raw)["changed"])
        self.send.assert_not_called()

    def test_denied_and_bad_input_never_write(self):
        before = CF.hosts_file().read_bytes()
        self.assertEqual(memory_request(self.path, self.member, body=self.body)[0], 403)
        self.assertEqual(memory_request(self.path, self.admin, body=self.body, entry="public")[0], 404)
        with mock.patch.dict(os.environ, LABMON_LAN="off"):
            self.assertEqual(memory_request(self.path, self.admin, body=self.body)[0], 403)
        with mock.patch.object(LS, "primary", return_value=False):
            self.assertEqual(memory_request(self.path, self.admin, body=self.body)[0], 409)
        for delta in ({"user": "testother"}, {"id": "missing"}, {"weight": 0}, {"weight": True}, {"weight": 1001}):
            self.assertEqual(memory_request(self.path, self.admin, body={**self.body, **delta})[0], 400)
        self.assertEqual(memory_request(self.path, self.admin, body={"id": "pa", "user": "testpeer"})[0], 400)
        self.assertEqual(CF.hosts_file().read_bytes(), before)
        self.send.assert_not_called()

    def test_other_pool_owner_blocks_admin(self):
        path = CF.hosts_file()
        path.write_text(path.read_text().replace("[pools.pa]", '[pools.pa]\nowner = "testpeer"'))
        self.assertEqual(memory_request(self.path, self.admin, body=self.body)[0], 403)
        self.send.assert_not_called()

    def test_queued_project_deduplicated_and_private_project_filtered(self):
        PJ.put_config("pending", 'id = "pending"\n', owner="testmember")
        wait = {"project": "pending", "name": "job", "shared": "pa", "root": "/data/test", "queue": "q.txt", "pos": {"n": 1}}
        hosts = [make_host_entry(h, waiting=[wait]) for h in ("h1", "h2")]
        for host in hosts:
            host["status"]["shared_scope"] = {"pa": None}
        snap = P.tick(hosts, [], 1700000000)
        admin = who("testadmin", "admin")
        rows = P.summary(snap, admin)["pools"][0]["user_stats"]
        self.assertEqual(next(r for r in rows if r["user"] == "testmember")["projects"], {"pending": {"running": 0, "queued": 1}})
        filtered = P.summary(snap, admin, exclude_projs={"pending"})
        self.assertTrue(all(r["projects"] == {} for r in filtered["pools"][0]["user_stats"]))
        CF.save_pool("pa", hosts=["h1", "h2"], members=["testpeer"])
        retired = next(r for r in P.summary(snap, admin)["pools"][0]["user_stats"] if r["user"] == "testmember")
        self.assertEqual((retired["queued"], retired["weight"]), (1, 0))

    def test_failed_sync_keeps_saved_weight(self):
        self.send.side_effect = [(False, "失败"), (True, "")]
        code, _, raw = memory_request(self.path, self.admin, body=self.body)
        self.assertEqual(code, 200)
        self.assertIn("1 台主机待同步", json.loads(raw)["msg"])
        self.assertEqual(CF.pools()["pa"]["member_weights"]["testmember"], 2.5)

    def test_removed_member_keeps_live_jobs_without_weight(self):
        PJ.put_config("busy", 'id = "busy"\n', owner="testpeer")
        host = make_host_entry("h1", busy_gpus=1, running=[{"project": "busy", "name": "job", "gpus": ["GPU-h1-0"]}])
        old = P.tick([host], [], 1700000000)
        CF.save_pool("pa", hosts=["h1", "h2"], members=["testmember"])
        self.assertEqual(memory_request(self.path, self.admin, body={**self.body, "user": "testpeer"})[0], 400)
        admin = who("testadmin", "admin")
        for snap in (old, P.tick([host], [], 1700000000)):
            pool = P.summary(snap, admin)["pools"][0]
            row = next(r for r in pool["user_stats"] if r["user"] == "testpeer")
            self.assertEqual((row["running"], row["gpus"], row["weight"], row["deserved"]), (1, 1, 0, 0))
            self.assertEqual(row["projects"], {"busy": {"running": 1, "queued": 0}})
            self.assertEqual((pool["active_w"], pool["total_w"]), (0, 1))
            self.assertNotIn("testpeer", pool["members"])
            self.assertEqual(pool["member_weights"], {})
        self.assertEqual(old["pools"][0]["total_w"], 3)
        idle = P.summary(P.tick([], [], 1700000000), admin)["pools"][0]
        self.assertEqual([r["user"] for r in idle["user_stats"]], ["testmember"])

    def test_remove_member_reports_weight_cleanup(self):
        snap = P.tick([], [], 1700000000)
        out = CF.save_pool("pa", hosts=["h1", "h2"], members=["testmember"])
        self.assertIn("已同步清理移出成员的独立权重：testpeer", out["msg"])
        self.assertEqual(CF.pools()["pa"]["member_weights"], {})
        pool = P.summary(snap, who("testadmin", "admin"))["pools"][0]
        self.assertEqual([row["user"] for row in pool["user_stats"]], ["testmember"])
        self.assertEqual(pool["total_w"], 1)
        self.assertEqual(pool["member_weights"], {})
        self.assertEqual(snap["pools"][0]["total_w"], 3)

    def test_projects_follow_effective_scope_and_live_jobs(self):
        import time
        now = time.time()
        projects = []
        for pid, owner, pool in (("idle", "testmember", "pa"), ("busy", "testmember", "pb"),
                                 ("secret", "testpeer", "pa"), ("outside", "testother", "pb")):
            PJ.put_config(pid, f'id = "{pid}"\n', owner=owner)
            PJ.set_compute(pid, ["pool:" + pool], "测试")
            projects.append({"id": pid, "compute": PJ.compute_view(pid)})

        def fetch(h):
            runs = [{"project": "busy", "name": "job", "gpus": [], "t0": now - 10}] if h["id"] == "h1" else []
            st = make_host_entry(h["id"], t=now, running=runs)["status"]
            st["share"]["wait_cap_min"] = 180
            return (("\n" + S.O.SEP + "\n").join([json.dumps(st), "", "", str(int(now)), "", "", "", "", ""]), None)

        with mock.patch.object(S.O, "fetch", side_effect=fetch), mock.patch.object(LS, "decide", return_value="primary"), \
                mock.patch.object(S.L, "gather", side_effect=lambda items, fn, *a: ({"ok": True, "since": None}, {k: fn(v) for k, v in items.items()})):
            snap = S.O.collect(projects, write_html=False)
        admin = U.view(who("testadmin", "admin"), snap)
        pools = {p["id"]: {r["user"]: r for r in p["user_stats"]} for p in admin["pool"]["pools"]}
        self.assertEqual(set(pools["pa"]), {"testmember", "testpeer"})
        self.assertEqual(set(pools["pb"]), {"testmember", "testother"})
        self.assertEqual(pools["pa"]["testmember"]["projects"], {"idle": {"running": 0, "queued": 0}, "busy": {"running": 1, "queued": 0}})
        self.assertEqual(pools["pb"]["testmember"]["projects"], {"busy": {"running": 0, "queued": 0}})
        self.assertIn("secret", pools["pa"]["testpeer"]["projects"])
        self.assertTrue({"idle", "busy", "secret"} <= {r["id"] for r in admin["sched"]["projects"]})
        member = U.view(who("testmember"), snap)
        self.assertNotIn("secret", json.dumps(member["pool"]))
        self.assertTrue(all("projects" not in r for p in member["pool"]["pools"] for r in p["user_stats"]))


class PoolMemberWeightsTest(PoolWeightsBase, SmallTest):
    def test_parse_validate_save_subtable_and_remove_user(self):
        # 1. save_pool 校验、归一化（移除非池成员 carol 与等于 1 的默认项 bob，保留池成员 alice 与管理员 boss）并原子写回
        res = CF.save_pool(
            "a100", label="A100 池", hosts=["h1", "h2"], members=["alice", "bob"],
            member_weights={"Alice": 2.0, "bob": 1, "carol": 5, "boss": 1.5},
            create=True, by="boss",
        )
        self.assertTrue(res["changed"])
        self.assertEqual(res["pool"]["member_weights"], {"alice": 2, "boss": 1.5})
        self.assertEqual(CF.pools()["a100"]["member_weights"], {"alice": 2, "boss": 1.5})
        # 2. 非法 member_weights 被强校验拒绝（非 dict、*、<=0、>1000、bool、大小写重复）
        for bad in (
            "not-a-dict",
            {"*": 2},
            {"alice": 0},
            {"alice": -1},
            {"alice": 1000.1},
            {"alice": True},
            {"alice": float("nan")},
            {"Alice": 2, "alice": 3},
            {"": 2},
        ):
            with self.assertRaises(CF.ConfigError, msg=f"应拒绝非法 member_weights={bad!r}"):
                CF.save_pool("a100", label="A100 池", hosts=["h1", "h2"], members=["alice", "bob"],
                             member_weights=bad, create=False, by="boss")
        # 3. 编辑移出成员 alice 且未传 member_weights 时，自动裁剪已不在池内的普通成员权重（保留管理员 boss）
        res2 = CF.save_pool("a100", label="A100 池", hosts=["h1", "h2"], members=["bob"], create=False, by="boss")
        self.assertEqual(res2["pool"]["member_weights"], {"boss": 1.5})
        # 4. 手写 TOML 子表 [pools.a100.member_weights] 也能正常解析，经 save_pool 写回时自动清理子表不出现重复键
        hf = self.d / "hosts.toml"
        hf.write_text(hf.read_text().replace("member_weights = { boss = 1.5 }\n", "") + "\n[pools.a100.member_weights]\nbob = 3\n")
        self.assertEqual(CF.pools()["a100"]["member_weights"], {"bob": 3})
        res3 = CF.save_pool("a100", label="A100 池", hosts=["h1", "h2"], members=["alice", "bob"],
                            member_weights={"alice": 2.5, "bob": 0.5}, create=False, by="boss")
        self.assertEqual(res3["pool"]["member_weights"], {"alice": 2.5, "bob": 0.5})
        self.assertNotIn("[pools.a100.member_weights]", hf.read_text())
        # 5. 恢复均分（传 {}）删掉 member_weights 行
        res4 = CF.save_pool("a100", label="A100 池", hosts=["h1", "h2"], members=["alice", "bob"],
                            member_weights={}, create=False, by="boss")
        self.assertEqual(res4["pool"]["member_weights"], {})
        self.assertNotIn("member_weights", hf.read_text())
        # 6. 删除账号同步清理 member_weights（即使在 members = ["*"] 池中）
        CF.save_pool("a100", label="A100 池", hosts=["h1", "h2"], members=["*"],
                     member_weights={"alice": 3, "bob": 2}, create=False, by="boss")
        U.remove("alice", "boss")
        self.assertEqual(CF.pools()["a100"]["member_weights"], {"bob": 2})

    def test_weights_to_worker_sched_json_and_pool_card(self):
        from labmon import fleet as F
        from labmon import overview as O
        CF.save_pool("a100", label="A100 池", hosts=["h1"], members=["alice", "bob"],
                     member_weights={"alice": 2}, create=True, by="boss")
        t = 1764000000.0
        pk_alice = F.share_key(F.account_person("alice"))
        pk_bob = F.share_key(F.account_person("bob"))
        # 1. overview._to_worker 仅给池内主机 h1 下发 person_weight，池外主机 h3 不下发
        sw = {"owner": {"pa": pk_alice, "pb": pk_bob}}
        _, put = O._to_worker([], t, sw)
        h1_cfg = CF.host_defaults({"id": "h1", "ssh": "root@10.0.0.1", "worker_home": "/data/lab/labmon"})
        h3_cfg = CF.host_defaults({"id": "h3", "ssh": "root@10.0.0.3", "worker_home": "/data/lab/labmon"})
        self.assertEqual(put(h1_cfg)["sched.json"].get("person_weight"), {pk_alice: 2})
        self.assertNotIn("person_weight", put(h3_cfg)["sched.json"])
        # 池的份额只算池成员主机（#683）：成员名单随 pool 只写给池成员，池外 h3 不写
        self.assertEqual((put(h1_cfg)["sched.json"]["pool"], put(h1_cfg)["sched.json"]["pool_hosts"]), ("a100", ["h1"]))
        self.assertNotIn("pool_hosts", put(h3_cfg)["sched.json"])
        # 2. 池卡带成员权重与份额（#671 PR4a：看板不再挑机落清单，按人公平份额由池内各台认领时按 person_weight 排）
        hosts = [{"id": "h1", "label": "主机 1", "worker_up": True, "error": None,
                  "status": {"t": t, "info": {"gpus": [{"i": 0, "uuid": "g0"}, {"i": 1, "uuid": "g1"}]},
                             "running": [], "external": [], "gpu_procs": [], "waiting": [], "overrides": []}}]
        regs = [{"host": "pool:a100", "queues": [{"root": "/data/pa", "jobs": "q.txt", "project": "pa", "shared": "a100"}]}]
        with mock.patch.object(P.LS, "primary", return_value=True):
            res = P.tick(hosts, regs, t, lan_ok=True)
        self.assertEqual(res["pools"][0]["member_weights"], {"alice": 2})
        self.assertEqual([(r["user"], r["weight"]) for r in res["pools"][0]["shares"]], [("alice", 2), ("bob", 1)])
        # 3. 恢复均分后，_to_worker 不再下发 person_weight
        CF.save_pool("a100", label="A100 池", hosts=["h1"], members=["alice", "bob"],
                     member_weights={}, create=False, by="boss")
        _, put2 = O._to_worker([], t, sw)
        self.assertNotIn("person_weight", put2(h1_cfg)["sched.json"])

    def test_gpu_owners_project_and_clean_host_same_name_jobs(self):
        """#548 Codex P1 回归：真实上游 gpu_owners() 透传 project 区分同卡多项目同名任务，且 _clean_host 对非本人任务严格脱敏。"""
        from labmon.worker import keepalive as WK
        from labmon import users as U

        apps = [
            (9001, 16384, "GPU-0"),
            (9002, 24576, "GPU-0"),
            (9003, 20480, "GPU-0"),
        ]
        procs = {
            101: {"hpid": 9001, "comm": "python"},
            102: {"hpid": 9002, "comm": "python"},
            103: {"hpid": 9003, "comm": "python"},
        }
        j_a = {"project": "proj-a", "name": "train", "gpus": ["GPU-0"], "pid": 101}
        j_b = {"project": "proj-b", "name": "train", "gpus": ["GPU-0"], "pid": 102}
        j_s = {"project": "proj-secret", "name": "train", "gpus": ["GPU-0"], "pid": 103}
        gp_raw = WK.gpu_owners(apps, procs, {101: j_a, 102: j_b, 103: j_s})
        gp_pub = [{k: v for k, v in g.items() if k != "_j"} for g in gp_raw]

        # 上游 gpu_owners() 必须准确携带每个进程的真实 project 归属
        self.assertEqual([(g["pid"], g["project"], g["job"], g["mb"]) for g in gp_pub], [
            (101, "proj-a", "train", 16384),
            (102, "proj-b", "train", 24576),
            (103, "proj-secret", "train", 20480),
        ])

        # 经 users._clean_host 投影后：普通成员仅见 proj-a 的 project/job，其余同名任务一律脱敏为 other_job（零泄露）
        host = {
            "id": "h1", "label": "h1", "worker_up": True,
            "status": {"running": [j_a, j_b, j_s], "gpu_procs": gp_pub},
        }
        cleaned = U._clean_host(host, {"proj-a"})
        cgp = cleaned["status"]["gpu_procs"]
        self.assertEqual(len(cgp), 3)
        self.assertEqual(cgp[0]["owner"], "job")
        self.assertEqual(cgp[0]["project"], "proj-a")
        self.assertEqual(cgp[0]["mb"], 16384)
        for item, exp_mb in ((cgp[1], 24576), (cgp[2], 20480)):
            self.assertEqual(item, {"uuid": "GPU-0", "mb": exp_mb, "owner": "other_job"})

    def _borrowed_project_snapshot(self):
        import time
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "A100 池"
hosts = ["h1", "h2"]
members = ["boss"]
exclusive = true

[fleet]
[fleet.people]
BB = "组员乙"

[[fleet.servers]]
id = "fb"
holder = "BB"
ssh = "root@10.0.0.11"
port = 15003
borrow_since = "2026-11-30 10:00"
borrow_for = ["pc"]
"""))
        PJ.put_config("pc", 'id = "pc"\ntitle = "共享测试项目"\n', owner="boss")
        cfg0 = PJ.load_cfg("pc")
        now = time.time()
        sh = {"wait_cap_min": 180, "half_life_h": 24, "use": {}, "weight": {}}
        sl = {"root": "/data/lab/pc", "jobs": "jobs/s.txt", "project": "pc", "pool": "a100", "par": 2}
        st_h1 = make_host_entry("h1", gpus=1, busy_gpus=1, share=sh, t=now)
        st_fb = make_host_entry("fb", gpus=1, busy_gpus=1, share=sh, t=now)
        for ent in (st_h1, st_fb):
            ent["busy"] = [{"i": 0, "m10": 75.0}]
            ent["status"].update(
                caps=["shq1", "shq2"], shared_pools=["a100"],
                shared_lists=[dict(sl, fc=ent["id"] == "h1", next=int(now))],
                plan={"lanes": [{"root": "/data/lab/pc", "queue": "jobs/s.txt", "jobs": [
                    {"name": "s3", "t0": now + 600, "t1": now + 1800},
                ]}]},
            )
        st_h1["status"]["running"] = [{"name": "s1", "project": "pc", "root": "/data/lab/pc", "queue": "jobs/s.txt", "gpus": ["GPU-0"], "t0": now - 120}]
        st_fb["status"]["running"] = [{"name": "s2", "project": "pc", "root": "/data/lab/pc", "queue": "jobs/s.txt", "gpus": ["GPU-0"], "t0": now - 90}]
        glob_snap = {
            "generated": now,
            "hosts": [st_h1, st_fb],
            "regs": [{"host": "pool:a100", "queues": [{"project": "pc", "root": "/data/lab/pc", "jobs": "jobs/s.txt", "shared": "a100"}]}],
        }
        return cfg0, now, glob_snap

    def test_project_collect_shared_pool_and_borrowed_host_history(self):
        """#732 真实上游集成：项目使用算力池共享清单且池外借用机一同认领时，collect.lanes_cfg + collect.build
        完整带回池成员与池外借用机的 snap['hosts']（含 caps / borrow / pool_id）、snap['history'] 与 jobs[].host。"""
        from labmon import collect as CO
        cfg0, now, glob_snap = self._borrowed_project_snapshot()
        out_dir = self.d / "proj_pc"
        out_dir.mkdir(parents=True, exist_ok=True)
        cfg = CO.lanes_cfg(cfg0, glob_snap, out_dir / ".labmon", now)
        hids = [h["id"] for h in cfg["hosts"]]
        self.assertIn("h1", hids)
        self.assertIn("fb", hids)
        self.assertIn("pool:a100", hids)

        q_obj = next(q for q in cfg["queues"] if q["host"] == "pool:a100")
        q_id, reader_hid = q_obj["id"], q_obj.get("read_via") or "h1"
        q_raw = {
            "jobs": [{"name": "s1", "est_min": 30}, {"name": "s2", "est_min": 30}, {"name": "s3", "est_min": 20}],
            "marks": {},
            "current": [
                {"name": "s1", "alive": True, "host": "h1", "t0": now - 120},
                {"name": "s2", "alive": True, "host": "fb", "t0": now - 90},
            ],
            "log_tail": [],
            "lock_alive": True,
        }
        base_probe = lambda qmap=None: {
            "t": now,
            "gpu": [{"index": 0, "name": "A100", "util": 80, "mem_used": 10240, "mem_total": 40960, "temp": 55, "power": 220, "power_limit": 400}],
            "gpu_procs": [],
            "cgroup": {"cpu_usage_ns": 10_000_000_000, "cpu_quota": 8.0, "mem_rss": 2 * (1 << 30), "mem_used": 4 * (1 << 30)},
            "mounts": [],
            "checks": [],
            "queues": qmap or {},
        }
        probes = {h["id"]: (base_probe({q_id: q_raw} if h["id"] == reader_hid else {}), None) for h in cfg["hosts"] if not h.get("pool")}
        probes["pool:a100"] = (None, "算力池")
        snap = CO.build(cfg, probes, out_dir, {"ok": True, "since": None}, glob_snap)

        by_host = {h["id"]: h for h in snap["hosts"]}
        self.assertIn("h1", by_host)
        self.assertIn("fb", by_host)
        self.assertIn("pool:a100", by_host)
        self.assertEqual(by_host["h1"]["caps"]["pool"], "a100")
        self.assertIsNone(by_host["fb"]["caps"]["pool"])
        self.assertTrue(by_host["fb"].get("borrow"))
        hist_hosts = {r["host"] for r in snap["history"] if r.get("ok")}
        self.assertTrue({"h1", "fb"}.issubset(hist_hosts), f"快照 history 缺少池成员或池外借用机: {hist_hosts}")
        by_job = {j["id"]: j for j in snap["jobs"]}
        self.assertEqual(by_job["s1"].get("host"), "h1")
        self.assertEqual(by_job["s2"].get("host"), "fb")
        self.assertIsNone(by_job["s3"].get("host"))

    def _aid_host_entries(self, now):
        from labmon import caps as CP, overview as OV
        from labmon.worker.common import CLAIM_CAP
        (self.d / "hosts.toml").write_text(
            '[[hosts]]\nid = "h1"\nssh = "root@198.51.100.1"\nworker_home = "/data/lab/labmon"\n\n'
            '[[hosts]]\nid = "h2"\nssh = "root@198.51.100.2"\nworker_home = "/data/lab/labmon"\n\n'
            '[[hosts]]\nid = "fb"\nssh = "root@198.51.100.9"\nworker_home = "/data/lab/labmon"\n'
            'borrow = { from = "CAROL", until = "2099-01-01 00:00", for = ["pa", "pb"] }\n\n'
            '[pools.a100]\nhosts = ["h1"]\nmembers = ["alice", "bob"]\nmember_weights = { alice = 3 }\n\n'
            '[pools.h100]\nhosts = ["h2"]\nmembers = ["alice", "bob"]\n'
        )
        pm = CF.pools()
        h_map = {h["id"]: h for h in CF.user_hosts()}
        gpus = lambda hid, n: [{"i": i, "uuid": f"GPU-{hid}-{i}"} for i in range(n)]  # noqa: E731
        sd = state_dir()
        snap_hosts = [
            OV._host_entry(h_map["h1"], {"status": {"t": now, "info": {"gpus": gpus("h1", 4)}, "caps": [CLAIM_CAP]}}, None, False, None, sd, now, pool_map=pm),
            OV._host_entry(h_map["h2"], {"status": {"t": now, "info": {"gpus": gpus("h2", 2)}, "caps": [CLAIM_CAP]}}, None, False, None, sd, now, pool_map=pm),
            OV._host_entry(h_map["fb"], {"status": {"t": now, "info": {"gpus": gpus("fb", 1)}, "caps": [CLAIM_CAP]}}, None, False, None, sd, now, pool_map=pm),
        ]
        for e in snap_hosts:
            self.assertEqual(CP.host_caps(h_map[e["id"]], pool_map=pm), CP.caps_of_entry(e))
        return pm, h_map, snap_hosts

    def test_borrow_host_aiding_pool_syncs_person_weight_without_pool_scope(self):
        """#800：直接借用机外援共有算力池共享清单时同步下发外援池 person_weight（单池直取、多池按 GPU 数加权），
        绝不下发 pool 与 pool_hosts（保留 #683 借用机用量不计入池内份额的既有设计），归还阶段自动移除。"""
        import time
        from labmon import overview as OV, state as ST
        now = time.time()
        pm, h_map, snap_hosts = self._aid_host_entries(now)
        pk_alice = F.share_key(F.account_person("alice", {}))
        snap_base = {
            "hosts": snap_hosts,
            "regs": [
                {"host": "pool:a100", "queues": [{"project": "pa", "root": "/data/lab/pa", "jobs": "q.txt", "shared": "a100"}]},
            ],
        }
        scope_map = {
            "pa": {"borrowed_hosts": {"fb"}, "static_hosts": set()},
            "pb": {"borrowed_hosts": {"fb"}, "static_hosts": set()},
        }
        with mock.patch.object(PJ, "compute_scope", side_effect=lambda p, **kw: scope_map[p]):
            # 1. 外援单池 a100：fb 收到 claim 与 a100 的 person_weight，但绝无 pool / pool_hosts
            _, for_host = OV._to_worker([], now, {"weight": {}, "owner": {"pa": pk_alice}}, snap=snap_base, pool_map=pm, fcfg={})
            sh_fb = for_host(h_map["fb"])["sched.json"]
            self.assertEqual(sh_fb.get("claim"), [{"pool": "a100", "projects": ["pa"]}])
            self.assertEqual(sh_fb.get("person_weight"), {pk_alice: 3.0})
            self.assertNotIn("pool", sh_fb)
            self.assertNotIn("pool_hosts", sh_fb)
            # 池成员 h1 照旧带 pool / pool_hosts / person_weight
            sh_h1 = for_host(h_map["h1"])["sched.json"]
            self.assertEqual(sh_h1.get("pool"), "a100")
            self.assertEqual(sh_h1.get("pool_hosts"), ["h1"])
            self.assertEqual(sh_h1.get("person_weight"), {pk_alice: 3.0})

            # 2. 同时外援 a100（4 卡，alice=3）和 h100（2 卡，均分 1）：按 GPU 数加权 (4*3+2*1)/6 = 2.333，仍无 pool / pool_hosts
            snap_multi = {
                **snap_base,
                "regs": [
                    {"host": "pool:a100", "queues": [{"project": "pa", "root": "/data/lab/pa", "jobs": "q.txt", "shared": "a100"}]},
                    {"host": "pool:h100", "queues": [{"project": "pb", "root": "/data/lab/pb", "jobs": "q.txt", "shared": "h100"}]},
                ],
            }
            _, for_host2 = OV._to_worker([], now, {"weight": {}, "owner": {"pa": pk_alice}}, snap=snap_multi, pool_map=pm, fcfg={})
            sh_fb2 = for_host2(h_map["fb"])["sched.json"]
            self.assertEqual(len(sh_fb2.get("claim") or []), 2)
            self.assertEqual(sh_fb2.get("person_weight"), {pk_alice: 2.333})
            self.assertNotIn("pool", sh_fb2)
            self.assertNotIn("pool_hosts", sh_fb2)

            # 3. 进入归还阶段（returning=True）：不再外援，自动移除 claim 与 person_weight
            ST.save_json(ST.state_dir() / "borrow.json", {"fb": {"returning": True}})
            _, for_host3 = OV._to_worker([], now, {"weight": {}, "owner": {"pa": pk_alice}}, snap=snap_base, pool_map=pm, fcfg={})
            sh_fb3 = for_host3(h_map["fb"])["sched.json"]
            self.assertNotIn("claim", sh_fb3)
            self.assertNotIn("person_weight", sh_fb3)

    def _queue_entry_builder(self, now):
        from labmon import overview as OV
        pm = CF.pools()
        h_map = {h["id"]: h for h in CF.active_hosts()}
        sd = self.d / "state" / "overview"
        sd.mkdir(parents=True, exist_ok=True)

        def mk_entry(hid, st):
            e = OV._host_entry(h_map[hid], {"status": st, "clock": int(now)}, None, False, None, sd, now, pool_map=pm)
            OV._annotate(e, h_map[hid], [], {}, {}, now)
            return e

        return pm, mk_entry

    def _backlog_entries(self, now, mk_entry):
        # 构造真实 _host_entry：4 台池成员机同报共享清单队头 s_head（h2 是 fc 积压推演机，h1 预约排空，h3/h4 报 pool_hold_other）
        # 外加 b_aid 同盘借用机在跑 s_running、todo 中含 frozen/verify 与未进 waiting 的 s_b1/s_b2，以及 h4 直投任务 direct_1 与阻塞项 blocked_1
        sh_list = {"root": "/data/alice/pa", "jobs": "jobs/s.txt", "project": "pa", "pool": "a100", "par": 2, "empty": False, "take": True}
        todo_entry = {
            "project": "pa", "root": "/data/alice/pa", "queue": "jobs/s.txt", "shared": "a100",
            "jobs": ["s_running", "s_frozen", "s_verify", "s_head", "s_b1", "s_b2"],
            "frozen": ["s_frozen"], "verify": ["s_verify"],
        }
        plan_fc = {"t": now, "lanes": [{
            "project": "pa", "root": "/data/alice/pa", "queue": "jobs/s.txt", "shared": "a100", "kind": "queue",
            "jobs": [
                {"name": "s_head", "t0": now + 600, "t1": now + 3600, "gpus": [], "host": "h1", "gpu_n": 2, "excl": "gpu"},
                {"name": "s_b1", "t0": now + 1800, "t1": now + 5400, "gpus": [], "host": "h3", "gpu_n": 1},
            ],
        }]}

        def mk_st(hid, *, fc=False, waiting=(), running=(), plan=None):
            return {
                "t": now, "info": {"gpus": [{"i": 0, "uuid": f"G-{hid}-0"}, {"i": 1, "uuid": f"G-{hid}-1"}]},
                "shared_pools": ["a100"], "shared_scope": {"a100": None},
                "shared_lists": [{**sh_list, "fc": fc}],
                "todo": [todo_entry], "running": list(running), "external": [], "gpu_procs": [],
                "waiting": list(waiting), "overrides": [], "plan": plan or {"t": now, "lanes": []},
            }

        w_h1 = {"kind": "queue", "project": "pa", "name": "s_head", "root": "/data/alice/pa", "queue": "jobs/s.txt",
                "gpu_n": 2, "excl": "gpu", "code": "xgpu_wait", "why": "独占：等卡 0 腾空", "since": now - 2400,
                "start": now + 900, "pos": {"n": 1, "barrier": True}}
        w_h2 = {"kind": "queue", "project": "pa", "name": "s_head", "root": "/data/alice/pa", "queue": "jobs/s.txt",
                "gpu_n": 2, "excl": "gpu", "code": "vram", "why": "显存不够", "since": now - 1800,
                "start": now + 600, "pos": {"n": 1, "barrier": False}}
        w_other = {"kind": "queue", "project": "pa", "name": "s_head", "root": "/data/alice/pa", "queue": "jobs/s.txt",
                   "gpu_n": 2, "excl": "gpu", "code": "pool_hold_other", "why": "由主机 h1 预约排空", "since": now - 1200,
                   "pos": {"n": 1, "barrier": False}}
        w_direct = {"kind": "queue", "project": "pb", "name": "direct_1", "root": "/data/bob/pb", "queue": "jobs/d.txt",
                    "gpu_n": 1, "code": "vram", "why": "显存不够 24 GiB", "since": now - 600,
                    "start": now + 1200, "pos": {"n": 2, "barrier": False}}
        w_blocked = {"kind": "queue", "project": "pb", "name": "blocked_1", "root": "/data/bob/pb", "queue": "jobs/d.txt",
                     "gpu_n": 1, "dep": "failed", "why": "等 pb/prep 跑成功，但它失败了", "since": now - 300}
        r_aid = {"project": "pa", "name": "s_running", "root": "/data/alice/pa", "queue": "jobs/s.txt", "gpus": ["G-b_aid-0"], "t0": now - 100}

        entries = [
            mk_entry("h1", mk_st("h1", waiting=[w_h1])),
            mk_entry("h2", mk_st("h2", fc=True, waiting=[w_h2], plan=plan_fc)),
            mk_entry("h3", mk_st("h3", waiting=[w_other])),
            mk_entry("h4", mk_st("h4", waiting=[w_other, w_direct, w_blocked])),
            mk_entry("b_aid", mk_st("b_aid", running=[r_aid])),
        ]
        return entries, mk_st, todo_entry

    def _assert_backlog_items(self, res, now):
        q = res["pools"][0]["queue"]
        # 原有字段向后兼容
        self.assertEqual(q["lists"], 1)
        self.assertEqual(q["aid"], {"n": 1, "rows": 1})
        self.assertEqual(q["backlog"], 3)
        items = q["items"]
        names = [x["name"] for x in items]
        # 4 台共享队头 s_head 严格去重只保留 1 行；running/frozen/verify 均被排除；s_b1/s_b2、direct_1、blocked_1 全部合入
        self.assertEqual(names.count("s_head"), 1)
        for excluded in ("s_running", "s_frozen", "s_verify"):
            self.assertNotIn(excluded, names)
        self.assertEqual(names, ["s_head", "direct_1", "s_b1", "s_b2", "blocked_1"])
        # s_head 取屏障代表行 + 最小 since + fc 推演的 start/est_host
        head = items[0]
        self.assertEqual((head["shared"], head["host"], head["est_host"]), ("a100", None, "h1"))
        self.assertEqual((head["since"], head["start"], head["gpu_n"], head["excl"], head["state"]), (now - 2400, now + 600, 2, "gpu", "excl"))
        self.assertTrue(head["pos"]["barrier"])
        self.assertEqual(head["pool_rank"], 1)
        # direct_1 标明绑定主机 h4
        self.assertEqual((items[1]["host"], items[1]["shared"], items[1]["pool_rank"]), ("h4", None, 2))
        # s_b1 取 fc 预计落机 h3 与推演 start；s_b2 无推演时刻走 todo 积压兜底
        self.assertEqual((items[2]["backlog"], items[2]["est_host"], items[2]["start"], items[2]["state"], items[2]["pool_rank"]), (True, "h3", now + 1800, "backlog", 3))
        self.assertEqual((items[3]["backlog"], items[3]["est_host"], items[3]["start"], items[3]["state"], items[3]["pool_rank"]), (True, None, None, "backlog", 4))
        # blocked_1 排在末尾、无 pool_rank、状态为 dep_fail
        self.assertEqual((items[4]["state"], items[4]["pool_rank"]), ("dep_fail", None))

    def test_pool_timeline_views(self):
        from labmon import overview as O
        now = 1_760_000_000.0
        with (self.d / "hosts.toml").open("a") as fh:
            fh.write('[pools.a100]\nhosts = ["h1", "h2"]\nmembers = ["alice"]\n')
        pm, mk = self._queue_entry_builder(now)
        entries, _, _ = self._backlog_entries(now, lambda h, st: mk(h, st) if h in pm["a100"]["hosts"] else None)
        hs = entries[:2]
        lane = hs[1]["status"]["plan"]["lanes"][0]
        lane["jobs"][0]["gpus"] = [0, 1]
        # 换主时旧副本还在 h1，时间更早也不能覆盖 h2 的推演。
        hs[0]["status"]["plan"]["lanes"] = [dict(lane, jobs=[dict(lane["jobs"][0], t0=now, host="h2")])]
        lane["jobs"].extend(dict(lane["jobs"][1], name=n) for n in ("s_frozen", "s_verify"))
        snap = {"hosts": hs, "generated": now, "occ": O.occupancy(hs, [], now),
                "pool": P.tick(hs, [], now, pool_map=pm)}
        self.assertEqual([r["n"] for r in snap["occ"]["pool:a100"]], ["s_b1"])
        self.assertFalse(snap["occ"]["h2"])
        self.assertEqual(snap["occ"]["h1"][0]["t0"], now + 600)
        for name in ("alice", "bob", "boss"):
            role = "admin" if name == "boss" else "user"
            who = U.Ident(name, role, frozenset({"read"}), "session", "")
            acc = U.Access(set(), set(), {"h1", "h2"})
            projected = U.view(who, snap, acc, lite=True)
            if role != "admin":
                for secret in ('"pa"', "s_head", "s_b1", "/data/alice/pa", "jobs/s.txt"):
                    self.assertNotIn(secret, json.dumps(projected))
            occ = projected["occ"]
            self.assertEqual(occ, U.view_occ(who, snap, acc=acc)["occ"])
            self.assertEqual("pool:a100" in occ, name != "bob")
            if name == "boss":
                self.assertEqual(occ["h1"][0]["n"], "s_head")
                self.assertEqual(occ["pool:a100"][0]["p"], "pa")
            else:
                for rows in occ.values():
                    for r in rows:
                        self.assertTrue(r["other"] and r["pool_plan"])
                        self.assertEqual((r["p"], r["n"], r["lane"]), (None, "他人占用", None))
                        self.assertFalse(set(r) - {"p", "n", "lane", "t0", "t1", "g", "st", "pool_plan", "other", "person", "gpu_n"})
        owner = U.Ident("alice", "user", frozenset({"read"}), "session", "")
        mine = U.view_occ(owner, snap, acc=U.Access({"pa"}, set(), {"h1", "h2"}))["occ"]
        self.assertEqual(mine, snap["occ"])
        hidden = U.clean_occ(snap["occ"], set(), keep_others=True, exclude_projs={"pa"})
        self.assertTrue(hidden["pool:a100"][0]["other"] and hidden["h1"][0]["other"])

    def test_pool_queue_items_dedup_backlog_and_perf(self):
        """#859：4 台池成员机共享清单队头去重只留 1 行、融合积压推演机 fc、排除 running/frozen/verify、混排直投单机及最坏规模性能截断。"""
        import time
        now = 1_760_000_000.0
        hosts_toml = """
[pools.a100]
label = "A100 开放池"
hosts = ["h1", "h2", "h3", "h4"]
members = ["alice", "bob"]
exclusive = false
""" + "\n".join(
            f'[[hosts]]\nid = "{hid}"\nlabel = "节点 {hid}"\nssh = "root@10.0.0.{i}"\nworker_home = "/data/lab/labmon"\n'
            for i, hid in enumerate(("h1", "h2", "h3", "h4", "b_aid"), 1)
        )
        (self.d / "hosts.toml").write_text(hosts_toml)
        pm, mk_entry = self._queue_entry_builder(now)
        entries, mk_st, todo_entry = self._backlog_entries(now, mk_entry)
        regs = [{"host": "pool:a100", "queues": [{"root": "/data/alice/pa", "jobs": "jobs/s.txt", "project": "pa", "shared": "a100"}]}]
        with mock.patch.object(P.LS, "primary", return_value=True), mock.patch.object(U, "_read", return_value={"users": {"alice": {"role": "user"}, "bob": {"role": "user"}}}):
            res = P.tick(entries, regs, now, lan_ok=True, pool_map=pm)
        self._assert_backlog_items(res, now)

        # 性能与截断回归：超 POOL_QUEUE_ITEMS_MAX（3000 积压行 × 4 机）正常截断且耗时远低于 1 秒
        big_todo = {**todo_entry, "jobs": [f"bulk_{i}" for i in range(3000)], "frozen": [], "verify": []}
        big_entries = [mk_entry(hid, {**mk_st(hid), "todo": [big_todo]}) for hid in ("h1", "h2", "h3", "h4")]
        t0 = time.monotonic()
        with mock.patch.object(P.LS, "primary", return_value=True), mock.patch.object(U, "_read", return_value={"users": {}}):
            res_big = P.tick(big_entries, regs, now, lan_ok=True, pool_map=pm)
        dt = time.monotonic() - t0
        qb = res_big["pools"][0]["queue"]
        self.assertEqual(len(qb["items"]), P.POOL_QUEUE_ITEMS_MAX)
        self.assertEqual(qb["items_total"], 3000)
        self.assertTrue(qb["items_truncated"])
        self.assertLess(dt, self.perf_limit(3.0), f"3000 行池去重耗时过长：{dt:.3f}s")

    def _write_open_pool(self):
        hosts_toml = """
[pools.a100]
label = "A100 开放池"
hosts = ["h1", "h2"]
members = ["alice", "bob"]
exclusive = false

[[hosts]]
id = "h1"
label = "节点 1"
ssh = "root@10.0.0.1"
worker_home = "/data/lab/labmon"

[[hosts]]
id = "h2"
label = "节点 2"
ssh = "root@10.0.0.2"
worker_home = "/data/lab/labmon"

[[hosts]]
id = "b_aid"
label = "借来代领机"
ssh = "root@10.0.0.9"
worker_home = "/data/lab/labmon"
"""
        (self.d / "hosts.toml").write_text(hosts_toml)

    def _paused_host_statuses(self, now, sh_active):
        sh_paused = {"root": "/data/alice/pa", "jobs": "jobs/paused.txt", "project": "pa", "pool": "a100", "par": 1, "empty": False, "take": True}

        # h1 处于单机 drain（held='drain'），h2 正常（held=None）→ active.txt 仍可由 h2 认领，不算全池暂停；
        # paused.txt 状态目录有 paused 文件（held='paused'）→ 必须标 state='paused'、backlog=False、pool_rank=None 且排在末尾；
        # 池外借来代领机 b_aid 同时报告共享等待 aid_shared_head 与自己的非共享任务 aid_local_only
        st_h1 = {
            "t": now, "info": {"gpus": [{"i": 0, "uuid": "G1"}]}, "shared_pools": ["a100"], "shared_scope": {"a100": None},
            "shared_lists": [sh_active, sh_paused],
            "todo": [
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/active.txt", "shared": "a100", "jobs": ["act_1", "aid_shared_head"], "held": "drain"},
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/paused.txt", "shared": "a100", "jobs": ["paused_1"], "held": "paused"},
            ],
            "running": [], "external": [], "gpu_procs": [], "waiting": [], "overrides": [], "plan": {"t": now, "lanes": []},
        }
        st_h2 = {
            "t": now, "info": {"gpus": [{"i": 0, "uuid": "G2"}]}, "shared_pools": ["a100"], "shared_scope": {"a100": None},
            "shared_lists": [sh_active, sh_paused],
            "todo": [
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/active.txt", "shared": "a100", "jobs": ["act_1", "aid_shared_head"], "held": None},
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/paused.txt", "shared": "a100", "jobs": ["paused_1"], "held": "paused"},
            ],
            "running": [], "external": [], "gpu_procs": [], "waiting": [], "overrides": [], "plan": {"t": now, "lanes": []},
        }
        st_aid = {
            "t": now, "info": {"gpus": [{"i": 0, "uuid": "GA"}]}, "shared_pools": ["a100"], "shared_scope": {"a100": None},
            "shared_lists": [sh_active],
            "todo": [
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/active.txt", "shared": "a100", "jobs": ["act_1", "aid_shared_head"], "held": None},
            ],
            "running": [], "external": [], "gpu_procs": [],
            "waiting": [
                {"kind": "queue", "project": "pa", "name": "aid_shared_head", "root": "/data/alice/pa", "queue": "jobs/active.txt",
                 "shared": "a100", "gpu_n": 1, "code": "pool_hold_other", "why": "由主机 h1 预约排空", "since": now - 500, "pos": {"n": 1, "barrier": False}},
                {"kind": "queue", "project": "pb", "name": "aid_local_only", "root": "/data/bob/pb", "queue": "jobs/local.txt",
                 "gpu_n": 1, "code": "vram", "why": "显存不够", "since": now - 200, "pos": {"n": 2, "barrier": False}},
            ],
            "overrides": [], "plan": {"t": now, "lanes": []},
        }
        return st_h1, st_h2, st_aid

    def _check_aid_during_drain(self, now, pm, mk_entry, regs, st_h1, st_h2, st_aid):
        # 回归：正式成员机 h1 处于单机 drain（held='drain', pos=None），池外代领机 b_aid 正常参与认领（pos={n:1}, start=now+300）
        # 必须选中可认领的 b_aid 记录，绝不因成员机优先把单机 drain 误升为全池 paused；
        # 且若只有 drain 成员机上报了 waiting（另一个活跃成员机 h2 在 todo 里 held=None），也不误判为全池 paused。
        st_h1_drain = {
            **st_h1,
            "waiting": [
                {"kind": "queue", "project": "pa", "name": "aid_shared_head", "root": "/data/alice/pa", "queue": "jobs/active.txt",
                 "shared": "a100", "gpu_n": 1, "held": "drain", "why": "已暂停：本机正在排空（drain）", "since": now - 10, "pos": None},
                {"kind": "queue", "project": "pa", "name": "act_1", "root": "/data/alice/pa", "queue": "jobs/active.txt",
                 "shared": "a100", "gpu_n": 1, "held": "drain", "why": "已暂停：本机正在排空（drain）", "since": now - 10, "pos": None},
            ],
        }
        st_aid_live = {
            **st_aid,
            "waiting": [
                {"kind": "queue", "project": "pa", "name": "aid_shared_head", "root": "/data/alice/pa", "queue": "jobs/active.txt",
                 "shared": "a100", "gpu_n": 1, "code": "vram", "why": "显存不够", "since": now - 500, "start": now + 300,
                 "pos": {"n": 1, "barrier": False}},
            ],
        }
        entries_drain = [mk_entry("h1", st_h1_drain), mk_entry("h2", st_h2), mk_entry("b_aid", st_aid_live)]
        with mock.patch.object(P.LS, "primary", return_value=True), mock.patch.object(U, "_read", return_value={"users": {}}):
            res_drain = P.tick(entries_drain, regs, now, lan_ok=True, pool_map=pm)
        by_d = {x["name"]: x for x in res_drain["pools"][0]["queue"]["items"]}
        self.assertEqual((by_d["aid_shared_head"]["state"], by_d["aid_shared_head"]["held"], by_d["aid_shared_head"]["pool_rank"],
                          by_d["aid_shared_head"]["since"], by_d["aid_shared_head"]["start"]),
                         ("vram", None, 1, now - 500, now + 300))
        self.assertEqual((by_d["act_1"]["state"], by_d["act_1"]["held"], by_d["act_1"]["backlog"], by_d["act_1"]["pool_rank"]),
                         ("backlog", None, True, 2))
        self.assertEqual((by_d["paused_1"]["state"], by_d["paused_1"]["held"], by_d["paused_1"]["pool_rank"]),
                         ("paused", "paused", None))

    def test_pool_queue_items_paused_todo_and_aid_host(self):
        """#859 复审回归：todo 中 held='paused' 清单保留暂停状态且不占正常顺位；单机 drain 不误判全池暂停；池外代领机共享 waiting 合并去重且不吞其直投任务。"""
        now = 1_760_000_000.0
        self._write_open_pool()
        pm, mk_entry = self._queue_entry_builder(now)
        sh_active = {"root": "/data/alice/pa", "jobs": "jobs/active.txt", "project": "pa", "pool": "a100", "par": 1, "empty": False, "take": True}
        st_h1, st_h2, st_aid = self._paused_host_statuses(now, sh_active)
        regs = [{"host": "pool:a100", "queues": [
            {"root": "/data/alice/pa", "jobs": "jobs/active.txt", "project": "pa", "shared": "a100"},
            {"root": "/data/alice/pa", "jobs": "jobs/paused.txt", "project": "pa", "shared": "a100"},
        ]}]
        entries = [mk_entry("h1", st_h1), mk_entry("h2", st_h2), mk_entry("b_aid", st_aid)]
        with mock.patch.object(P.LS, "primary", return_value=True), mock.patch.object(U, "_read", return_value={"users": {}}):
            res = P.tick(entries, regs, now, lan_ok=True, pool_map=pm)

        items = res["pools"][0]["queue"]["items"]
        by_name = {x["name"]: x for x in items}
        # 池外代领机的共享等待项进入池列表并排在首位，但它的非共享本地任务绝不混入池列表
        self.assertIn("aid_shared_head", by_name)
        self.assertNotIn("aid_local_only", by_name)
        # 顺序：已排位 aid_shared_head (#1) -> 正常积压 act_1 (#2，单机 drain 不误判暂停) -> 暂停清单 paused_1 (无顺位)
        self.assertEqual([x["name"] for x in items], ["aid_shared_head", "act_1", "paused_1"])
        self.assertEqual((by_name["aid_shared_head"]["pool_rank"], by_name["aid_shared_head"]["shared"]), (1, "a100"))
        self.assertEqual((by_name["act_1"]["state"], by_name["act_1"]["backlog"], by_name["act_1"]["pool_rank"]), ("backlog", True, 2))
        self.assertEqual((by_name["paused_1"]["state"], by_name["paused_1"]["held"], by_name["paused_1"]["backlog"], by_name["paused_1"]["pool_rank"]),
                         ("paused", "paused", False, None))

        self._check_aid_during_drain(now, pm, mk_entry, regs, st_h1, st_h2, st_aid)
        self._check_domain_and_stale_rows(now, pm, mk_entry, regs, sh_active)

    def _domain_statuses(self, now, sh_active):
        # 预审回归 1（P2）：开放池成员机同时认领同盘域共享清单（shared='domain'），绝不误归为本池 direct_items 重复计入；
        # 预审回归 2（P2）：单机 pause 覆盖（仅 h1 held='pause'，h2 活跃 held=None）不得将同清单队头/队身误升为全池暂停；
        # 预审回归 3（P3）：同项目多清单含同名任务时，仅按 pk 隔离跳过 running，不误杀另一清单同名任务。
        sh_dom = {"root": "/data/alice/pa", "jobs": "jobs/dom.txt", "project": "pa", "pool": "domain", "par": 1, "empty": False, "take": True}
        sh_b = {"root": "/data/alice/pa", "jobs": "jobs/other_pool.txt", "project": "pa", "pool": "a100", "par": 1, "empty": False, "take": True}
        w_dom_explicit = {"kind": "queue", "project": "pa", "name": "dom_job", "root": "/data/alice/pa", "queue": "jobs/dom.txt",
                          "shared": "domain", "gpu_n": 1, "code": "vram", "why": "显存不够", "since": now - 90, "pos": {"n": 1, "barrier": False}}
        w_dom_legacy = {"kind": "queue", "project": "pa", "name": "dom_job_old", "root": "/data/alice/pa", "queue": "jobs/dom.txt",
                        "gpu_n": 1, "code": "vram", "why": "显存不够", "since": now - 80, "pos": {"n": 2, "barrier": False}}
        st_h1_pause = {
            "t": now, "info": {"gpus": [{"i": 0, "uuid": "G1"}]}, "shared_pools": ["a100", "domain"], "shared_scope": {"a100": None, "domain": ["pa"]},
            "shared_lists": [sh_active, sh_b, sh_dom],
            "todo": [
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/active.txt", "shared": "a100", "jobs": ["same_name", "tail_1"], "held": "pause"},
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/other_pool.txt", "shared": "a100", "jobs": ["same_name"], "held": None},
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/dom.txt", "shared": "domain", "jobs": ["dom_job", "dom_job_old"], "held": None},
            ],
            "running": [
                {"project": "pa", "name": "same_name", "root": "/data/alice/pa", "queue": "jobs/active.txt", "gpus": ["G1"], "t0": now - 60},
            ],
            "external": [], "gpu_procs": [],
            "waiting": [
                {"kind": "queue", "project": "pa", "name": "tail_1", "root": "/data/alice/pa", "queue": "jobs/active.txt",
                 "shared": "a100", "gpu_n": 1, "held": "pause", "why": "已暂停：项目在本机暂停", "since": now - 20, "pos": None},
                w_dom_explicit, w_dom_legacy,
            ],
            "overrides": [], "plan": {"t": now, "lanes": []},
        }
        st_h2_live = {
            "t": now, "info": {"gpus": [{"i": 0, "uuid": "G2"}]}, "shared_pools": ["a100", "domain"], "shared_scope": {"a100": None, "domain": ["pa"]},
            "shared_lists": [sh_active, sh_b, sh_dom],
            "todo": [
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/active.txt", "shared": "a100", "jobs": ["same_name", "tail_1", "tail_2"], "held": None},
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/other_pool.txt", "shared": "a100", "jobs": ["same_name"], "held": None},
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/dom.txt", "shared": "domain", "jobs": ["dom_job", "dom_job_old"], "held": None},
            ],
            "running": [], "external": [], "gpu_procs": [],
            "waiting": [w_dom_explicit, w_dom_legacy],
            "overrides": [], "plan": {"t": now, "lanes": []},
        }
        return st_h1_pause, st_h2_live, sh_dom, w_dom_explicit

    def _check_domain_and_stale_rows(self, now, pm, mk_entry, regs, sh_active):
        st_h1_pause, st_h2_live, sh_dom, w_dom_explicit = self._domain_statuses(now, sh_active)
        regs_dom = regs + [
            {"host": "pool:a100", "queues": [{"root": "/data/alice/pa", "jobs": "jobs/other_pool.txt", "project": "pa", "shared": "a100"}]},
            {"host": "domain", "queues": [{"root": "/data/alice/pa", "jobs": "jobs/dom.txt", "project": "pa", "shared": "domain"}]},
        ]
        entries_dom = [mk_entry("h1", st_h1_pause), mk_entry("h2", st_h2_live)]
        with mock.patch.object(P.LS, "primary", return_value=True), mock.patch.object(U, "_read", return_value={"users": {}}):
            res_dom = P.tick(entries_dom, regs_dom, now, lan_ok=True, pool_map=pm)
        by_dom = {x["name"]: x for x in res_dom["pools"][0]["queue"]["items"]}
        self.assertNotIn("dom_job", by_dom)
        self.assertNotIn("dom_job_old", by_dom)
        # 单机 pause 下，同清单队头 tail_1 与队身 tail_2 均保持正常待认领且获正常顺位
        self.assertEqual((by_dom["tail_1"]["state"], by_dom["tail_1"]["held"], by_dom["tail_1"]["backlog"]), ("backlog", None, True))
        self.assertIsNotNone(by_dom["tail_1"]["pool_rank"])
        self.assertEqual((by_dom["tail_2"]["state"], by_dom["tail_2"]["held"], by_dom["tail_2"]["backlog"]), ("backlog", None, True))
        self.assertIsNotNone(by_dom["tail_2"]["pool_rank"])
        # 同项目另一条清单 other_pool.txt 的同名任务 same_name 不因 active.txt 的 running 被误跳过
        self.assertIn("same_name", by_dom)
        self.assertEqual(by_dom["same_name"]["queue"], "jobs/other_pool.txt")

        # 终审回归（P2）：状态过期的开放池成员机（worker_up=False）仍保留其最后已知非共享直投等待任务并标 stale=True，
        # 不将其过时共享等待掺入活跃共享队列，且同机曾领过的 domain 共享等待也不误归直投。
        st_h1_stale = {
            "t": now - 3600, "info": {"gpus": [{"i": 0, "uuid": "G1"}]},
            "shared_pools": ["a100", "domain"], "shared_scope": {"a100": None, "domain": ["pa"]},
            "shared_lists": [sh_active, sh_dom],
            "todo": [{"project": "pa", "root": "/data/alice/pa", "queue": "jobs/dom.txt", "shared": "domain", "jobs": ["dom_job"], "held": None}],
            "running": [], "external": [], "gpu_procs": [],
            "waiting": [
                {"kind": "queue", "project": "pb", "name": "stale_direct_job", "root": "/data/bob/pb", "queue": "jobs/direct.txt",
                 "gpu_n": 1, "code": "vram", "why": "显存不够", "since": now - 4000, "pos": {"n": 1, "barrier": False}},
                {"kind": "queue", "project": "pa", "name": "stale_pool_shared", "root": "/data/alice/pa", "queue": "jobs/active.txt",
                 "shared": "a100", "gpu_n": 1, "code": "vram", "why": "显存不够", "since": now - 4000, "pos": {"n": 2, "barrier": False}},
                w_dom_explicit,
            ],
            "overrides": [], "plan": {"t": now - 3600, "lanes": []},
        }
        e_h1_stale = mk_entry("h1", st_h1_stale)
        self.assertFalse(e_h1_stale["worker_up"])
        e_h2_empty = mk_entry("h2", {**st_h2_live, "shared_lists": [], "todo": [], "waiting": []})
        with mock.patch.object(P.LS, "primary", return_value=True), mock.patch.object(U, "_read", return_value={"users": {}}):
            res_stale = P.tick([e_h1_stale, e_h2_empty], regs_dom, now, lan_ok=True, pool_map=pm)
        q_stale = res_stale["pools"][0]["queue"]
        by_st = {x["name"]: x for x in q_stale["items"]}
        self.assertEqual(list(by_st), ["stale_direct_job"])
        self.assertEqual((by_st["stale_direct_job"]["host"], by_st["stale_direct_job"]["stale"], by_st["stale_direct_job"]["pool_rank"]),
                         ("h1", True, 1))

    def _borrow_rank_ctx(self, now):
        self._write_open_pool()
        pm, mk_entry = self._queue_entry_builder(now)
        sh_a = {"root": "/data/alice/pa", "jobs": "jobs/a.txt", "project": "pa", "pool": "a100", "par": 1, "empty": False, "take": True}
        sh_b = {"root": "/data/bob/pb", "jobs": "jobs/b.txt", "project": "pb", "pool": "a100", "par": 1, "empty": False, "take": True}
        regs = [{"host": "pool:a100", "queues": [
            {"root": "/data/alice/pa", "jobs": "jobs/a.txt", "project": "pa", "shared": "a100"},
            {"root": "/data/bob/pb", "jobs": "jobs/b.txt", "project": "pb", "shared": "a100"},
        ]}]

        def mk_st(t_val, scope, *, waiting=(), overrides=(), lists=(sh_a, sh_b)):
            return {
                "t": t_val, "info": {"gpus": [{"i": 0, "uuid": "G0"}]},
                "shared_pools": ["a100"], "shared_scope": {"a100": scope},
                "shared_lists": list(lists), "todo": [], "running": [], "external": [],
                "gpu_procs": [], "waiting": list(waiting), "overrides": list(overrides),
                "plan": {"t": t_val, "lanes": []},
            }

        return pm, mk_entry, regs, mk_st

    def test_pool_borrow_early_report_does_not_jump_rank(self):
        """#1596：池外借用代领机率先上报局部 pos.n=1 而正式池机慢半拍未上报时，不顶到全池 #1，也不伪造屏障/est_host。"""
        now = 1_760_000_000.0
        pm, mk_entry, regs, mk_st = self._borrow_rank_ctx(now)
        w_p1 = {"kind": "queue", "project": "pb", "name": "pool_j1", "root": "/data/bob/pb", "queue": "jobs/b.txt",
                "shared": "a100", "gpu_n": 1, "code": "vram", "why": "显存不够", "since": now - 300, "pos": {"n": 1, "barrier": False}}
        w_p2 = {"kind": "queue", "project": "pb", "name": "pool_j2", "root": "/data/bob/pb", "queue": "jobs/b.txt",
                "shared": "a100", "gpu_n": 1, "code": "vram", "why": "显存不够", "since": now - 200, "pos": {"n": 2, "barrier": False}}
        w_brw = {"kind": "queue", "project": "pa", "name": "borrow_j1", "root": "/data/alice/pa", "queue": "jobs/a.txt",
                 "shared": "a100", "gpu_n": 1, "code": "vram", "why": "借用机显存不够", "since": now - 10, "start": now + 60,
                 "pos": {"n": 1, "barrier": True, "hold_host": "b_aid"}}
        e_h1 = mk_entry("h1", mk_st(now, None, waiting=[w_p1, w_p2]))
        e_h2 = mk_entry("h2", mk_st(now, None))
        e_brw = mk_entry("b_aid", mk_st(now, ["pa"], waiting=[w_brw], lists=(w_brw,)))
        with mock.patch.object(P.LS, "primary", return_value=True), mock.patch.object(U, "_read", return_value={"users": {}}):
            res_early = P.tick([e_h1, e_h2, e_brw], regs, now, lan_ok=True, pool_map=pm)
        items_early = res_early["pools"][0]["queue"]["items"]
        self.assertEqual([x["name"] for x in items_early], ["pool_j1", "pool_j2", "borrow_j1"])
        bj_early = items_early[2]
        self.assertEqual((bj_early["pool_rank"], bj_early["pos"], bj_early["est_host"], bj_early["state"]), (3, None, None, "vram"))
        # 正式池机刷新赶上后：以正式池机排位为准，顺位稳定在 #3，无屏障或 est_host 污染
        w_pool_a = {**w_brw, "why": "正式机显存不够", "pos": {"n": 3, "barrier": False}}
        e_h1_sync = mk_entry("h1", mk_st(now, None, waiting=[w_p1, w_p2, w_pool_a]))
        snap_sync = {"hosts": [e_h1_sync, e_h2, e_brw], "regs": regs, "generated": now}
        with mock.patch.object(P.LS, "primary", return_value=True), mock.patch.object(U, "_read", return_value={"users": {}}):
            res_sync = P.tick([e_h1_sync, e_h2, e_brw], regs, now, lan_ok=True, pool_map=pm)
        items_sync = res_sync["pools"][0]["queue"]["items"]
        self.assertEqual([x["name"] for x in items_sync], ["pool_j1", "pool_j2", "borrow_j1"])
        bj_sync = items_sync[2]
        self.assertEqual((bj_sync["pool_rank"], bj_sync["pos"], bj_sync["est_host"], bj_sync["why"]),
                         (3, {"n": 3, "barrier": False}, None, "正式机显存不够"))
        self.assertEqual([x["name"] for x in P.pool_queue_all("a100", pm["a100"], snap_sync)], ["pool_j1", "pool_j2", "borrow_j1"])

    def test_pool_borrow_does_not_override_member_tiers(self):
        """#1596：正式池成员机处于无 pos（tier 1）、dep='wait'（tier 2）、pool_hold_other 或无屏障时，借用机不得压过正式成员机。"""
        now = 1_760_000_000.0
        pm, mk_entry, regs, mk_st = self._borrow_rank_ctx(now)
        base_a = {"kind": "queue", "project": "pa", "root": "/data/alice/pa", "queue": "jobs/a.txt", "shared": "a100", "gpu_n": 1}
        w_m1 = {**base_a, "name": "t1_job", "code": "vram", "why": "正式机等待", "since": now - 100, "pos": None}
        w_b1 = {**base_a, "name": "t1_job", "code": "vram", "why": "借用机等待", "since": now - 50, "pos": {"n": 1, "barrier": False}}
        w_m2 = {**base_a, "name": "t2_job", "dep": "wait", "why": "等待前置依赖", "since": now - 100, "pos": None}
        w_b2 = {**base_a, "name": "t2_job", "code": "vram", "why": "借用机等待", "since": now - 50, "pos": {"n": 1, "barrier": False}}
        w_m3 = {**base_a, "name": "t3_hold", "code": "pool_hold_other", "why": "由主机 h2 预约排空", "since": now - 100, "pos": {"n": 14, "barrier": False}}
        w_b3 = {**base_a, "name": "t3_hold", "code": "vram", "why": "借用机等待", "since": now - 50, "pos": {"n": 1, "barrier": True, "hold_host": "b_aid"}}
        e_h1 = mk_entry("h1", mk_st(now, None, waiting=[w_m1, w_m2, w_m3]))
        e_h2 = mk_entry("h2", mk_st(now, None))
        e_brw = mk_entry("b_aid", mk_st(now, ["pa"], waiting=[w_b1, w_b2, w_b3]))
        with mock.patch.object(P.LS, "primary", return_value=True), mock.patch.object(U, "_read", return_value={"users": {}}):
            res = P.tick([e_h1, e_h2, e_brw], regs, now, lan_ok=True, pool_map=pm)
        by_n = {x["name"]: x for x in res["pools"][0]["queue"]["items"]}
        self.assertEqual((by_n["t1_job"]["pos"], by_n["t1_job"]["why"]), (None, "正式机等待"))
        self.assertEqual((by_n["t2_job"]["state"], by_n["t2_job"]["pos"]), ("dep", None))
        self.assertEqual((by_n["t3_hold"]["pos"], by_n["t3_hold"]["est_host"], by_n["t3_hold"]["why"]),
                         ({"n": 14, "barrier": False}, None, "由主机 h2 预约排空"))

    def test_pool_borrow_fallback_when_no_active_member(self):
        """#1596：全池无在线正式成员机或正式成员机全员 drain 时回退保留借用机排位；仍有任一非 drain 正式成员在线时不信借用机 pos。"""
        now = 1_760_000_000.0
        pm, mk_entry, regs, mk_st = self._borrow_rank_ctx(now)
        w_brw = {"kind": "queue", "project": "pa", "name": "borrow_j1", "root": "/data/alice/pa", "queue": "jobs/a.txt",
                 "shared": "a100", "gpu_n": 1, "code": "vram", "why": "借用机显存不够", "since": now - 10, "pos": {"n": 1, "barrier": False}}
        e_brw = mk_entry("b_aid", mk_st(now, ["pa"], waiting=[w_brw]))
        drain_ovr = [{"kind": "drain", "until": now + 3600}]
        cases = (
            ("all_offline", [mk_entry("h1", mk_st(now - 3600, None)), mk_entry("h2", mk_st(now - 3600, None)), e_brw], {"n": 1, "barrier": False}),
            ("all_drain", [mk_entry("h1", mk_st(now, None, overrides=drain_ovr)), mk_entry("h2", mk_st(now, None, overrides=drain_ovr)), e_brw], {"n": 1, "barrier": False}),
            ("one_active", [mk_entry("h1", mk_st(now, None, overrides=drain_ovr)), mk_entry("h2", mk_st(now, None)), e_brw], None),
        )
        for label, entries, want_pos in cases:
            with self.subTest(label):
                with mock.patch.object(P.LS, "primary", return_value=True), mock.patch.object(U, "_read", return_value={"users": {}}):
                    res = P.tick(entries, regs, now, lan_ok=True, pool_map=pm)
                item = res["pools"][0]["queue"]["items"][0]
                self.assertEqual((item["name"], item["pos"], item["pool_rank"]), ("borrow_j1", want_pos, 1))


class SharedConsumerBase(PoolWeightsBase):
    """#875：项目事件和页面掉线归因共用 collect.build 生成的借用机快照。"""

    t_now = 1700010000.0
    h_sec = 3600.0
    ret_since = t_now - 5 * h_sec
    ret_at = t_now - 1.3 * h_sec
    brw_since = t_now - 0.5 * h_sec

    def setUp(self):
        super().setUp()
        self.regs = [{"host": "pool:p1", "state": "pool", "home": "/data/labmon", "queues": [
            {"root": "/data/pa", "jobs": "jobs/s.txt", "project": "pa", "shared": "p1"},
        ]}]

    def _consumer_inputs(self):
        brw_since, ret_since, ret_at = self.brw_since, self.ret_since, self.ret_at
        hosts_cfg = [
            {"id": "h1", "label": "h1（池成员）", "worker_home": "/data/labmon"},
            {"id": "h-brw", "label": "h-brw（同盘借用）", "worker_home": "/data/labmon",
             "borrow": {"holder": "PEER", "since": brw_since, "for": ["pa"]}},
            {"id": "h-ret", "label": "h-ret（已归还借用）", "worker_home": "/data/labmon", "users": ["alice"],
             "returned": ret_at, "borrow": {"holder": "PEER2", "since": ret_since, "for": ["pa"]}},
            {"id": "h-other", "label": "h-other（别处）", "worker_home": "/other/labmon"},
        ]
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1"], "members": ["alice"], "worker_home": "/data/labmon"}}
        # h1 掉线（无 status）、h-brw 在线带 CLAIM_CAP 但尚未认领过任务、h-ret 已归还、h-other 不在同盘
        glob_snap = {
            "hosts": [
                {"id": "h1", "error": "SSH 超时", "worker_up": False, "status": None},
                {"id": "h-brw", "error": None, "worker_up": True,
                 "status": {"caps": [P.CLAIM_CAP], "shared_pools": [], "shared_lists": []}},
            ],
            "regs": self.regs,
            "projects": [],
            "colors": {},
        }
        cfg = {
            "id": "pa", "title": "项目 A", "refresh": 60, "interval": 60, "history_hours": 24,
            "markers": [], "groups": [], "auto_groups": False, "alerts": {"stale_min": 5, "disk_gb": 10, "gpu_idle_min": 15, "noprogress_min": 30, "log_silent_min": 30},
            "hosts": [
                {"id": "pool:p1", "label": "池1", "pool": True, "ssh": None, "returned": None, "mounts": [], "checks": []},
                {"id": "h1", "label": "h1（池成员）", "ssh": None, "returned": None, "mounts": [], "checks": []},
                {"id": "h-brw", "label": "h-brw（同盘借用）", "reader_only": True, "ssh": None, "returned": None, "mounts": [], "checks": []},
            ],
            "queues": [
                {"id": "ps/jobs/s.txt", "host": "pool:p1", "read_via": "h-brw", "type": "gpu_queue", "root": "/data/pa", "jobs": "jobs/s.txt",
                 "label": "车道 1", "discover": False, "project": "pa", "reg_shared": "p1", "state_dir": "state", "logs_dir": "logs", "par": 2},
            ],
        }
        return hosts_cfg, pm, glob_snap, cfg

    def _build_consumer_snapshot(self):
        from labmon import collect as CL
        t_now = self.t_now
        hosts_cfg, pm, glob_snap, cfg = self._consumer_inputs()
        probes = {
            "pool:p1": (None, None),
            "h-brw": ({"t": t_now, "gpu": [], "cgroup": {}, "mounts": {}, "checks": {},
                       "queues": {"ps/jobs/s.txt": {"jobs": [{"name": "j1", "est": 60, "done": False, "failed": False}],
                                                    "current": None, "activity": t_now - 100}}}, None),
            "h1": (None, "SSH 超时"),
        }
        scope = lambda p: {"static_hosts": [], "pool_hosts": ["h1"], "borrowed_hosts": ["h-brw"], "pools": ["p1"]}  # noqa: E731
        out_dir = self.d / "out_build_875"
        out_dir.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(P.CF, "pools", return_value=pm), \
                mock.patch.object(P.CF, "active_hosts", return_value=[h for h in hosts_cfg if not h.get("returned")]), \
                mock.patch.object(P.CF, "all_hosts", return_value=hosts_cfg), \
                mock.patch.object(P.PJ, "compute_scope", side_effect=scope), \
                mock.patch.object(P, "_member_projects", return_value=None), \
                mock.patch.object(CL, "pools", return_value=pm), \
                mock.patch.object(CL, "user_hosts", return_value=hosts_cfg):
            snap = CL.build(cfg, probes, out_dir, lan={"ok": True}, glob_snap=glob_snap)
        return snap, hosts_cfg, glob_snap, out_dir


class SharedConsumerTest(SharedConsumerBase, SmallTest):
    def test_shared_consumers_includes_unclaimed_borrow_and_proj_events(self):
        """#875：验证借用机的消费窗口，并将真实采集快照交给 serve.proj_events。"""
        from labmon import serve as SV
        snap, hosts_cfg, glob_snap, _ = self._build_consumer_snapshot()
        brw_since, ret_since, ret_at = self.brw_since, self.ret_since, self.ret_at
        snap_host_ids = [h["id"] for h in snap["hosts"]]
        self.assertNotIn("h-brw", snap_host_ids)
        self.assertNotIn("h-ret", snap_host_ids)
        sh_lane = next((ln for ln in snap["lanes"] if ln.get("id") == "ps/jobs/s.txt"), None)
        self.assertIsNotNone(sh_lane, snap["lanes"])
        self.assertEqual(sh_lane.get("consumers"), ["h-brw", "h-ret", "h1"])
        self.assertEqual(sh_lane.get("consumer_spans"), {
            "h-brw": [brw_since, None],
            "h-ret": [ret_since, ret_at],
        })

        # 直接把真实 collect.build() 产出的 snap 喂给 serve.proj_events()
        fake_proj = mock.MagicMock()
        fake_proj.id = "pa"
        fake_proj.snapshot.return_value = snap
        captured = {}
        with mock.patch.object(SV.U, "owner_of", return_value="alice"), \
                mock.patch.object(SV, "snapshot", return_value=glob_snap), \
                mock.patch.object(SV, "user_hosts", return_value=hosts_cfg), \
                mock.patch.object(SV, "project_timeline_events", side_effect=lambda pid, hs, *a, **k: (captured.setdefault("hs", list(hs)) and {}, [])):
            SV.proj_events(fake_proj, days=7)
        for hid in ("h-brw", "h-ret", "h1"):
            self.assertIn(hid, captured["hs"])

    def test_shared_consumers_config_fallback(self):
        # hosts.toml 池配置异常（ConfigError）时不中断采集，温和降级从 wst 的 consumes 汇总在线消费机
        wst_fallback = {"h2": {"id": "h2", "status": {"shared_pools": ["p1"]}}}
        with mock.patch.object(P.CF, "pools", side_effect=P.CF.ConfigError("bad pool")), \
                mock.patch.object(P.CF, "active_hosts", side_effect=P.CF.ConfigError("bad hosts")), \
                mock.patch.object(P.CF, "all_hosts", side_effect=P.CF.ConfigError("bad hosts")):
            self.assertEqual(P.shared_consumers("p1", "pa", wst_fallback), ["h2"])

    def test_returned_consumer_visibility(self):
        ret_since, ret_at, regs = self.ret_since, self.ret_at, self.regs
        # 独立兜底复核 P1-1 + P2-1 回归：
        # 1) 管理员归还 borrow_for=None 的私借机（users=[]）不得泄露到普通用户 alice 的项目 consumers/consumer_spans；
        # 2) 非池成员项目不得看到已归还池成员；
        # 3) returned=True（无有限时间戳）的归还机即使 wst 仍残留 shared_pools，也不得进入 consumers/consumer_spans
        alice_ident = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "k")
        bob_ident = U.Ident("bob", "user", frozenset({"read", "project"}), "session", "k")
        sec_hosts = [
            {"id": "h1", "label": "h1（池成员）", "worker_home": "/data/labmon"},
            {"id": "h-admin-ret", "label": "h-admin-ret（管理员私借已还）", "worker_home": "/data/labmon",
             "users": [], "returned": ret_at, "borrow": {"holder": "PEER", "since": ret_since, "for": None}},
            {"id": "h-bool-ret", "label": "h-bool-ret（无时间戳归还）", "worker_home": "/data/labmon",
             "users": ["alice"], "returned": True, "borrow": {"holder": "PEER", "since": ret_since, "for": ["pa"]}},
            {"id": "h-pool-ret", "label": "h-pool-ret（已归还池成员）", "worker_home": "/data/labmon",
             "returned": ret_at},
        ]
        pm_sec = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1", "h-pool-ret"], "members": ["alice"], "worker_home": "/data/labmon"}}
        wst_sec = {"h-bool-ret": {"id": "h-bool-ret", "status": {"shared_pools": ["p1"]}}}
        with mock.patch.object(P.CF, "pools", return_value=pm_sec), \
                mock.patch.object(P.CF, "all_hosts", return_value=sec_hosts), \
                mock.patch.object(P.PJ, "_scope_actor", return_value=alice_ident), \
                mock.patch.object(P, "_proj_member", side_effect=lambda proj, pcfg: proj == "pa"):
            c_alice, sp_alice = P.shared_consumer_view("p1", "pa", wst_sec, regs=regs, include_returned=True)
            self.assertNotIn("h-admin-ret", c_alice)
            self.assertNotIn("h-admin-ret", sp_alice)
            self.assertNotIn("h-bool-ret", c_alice)
            self.assertNotIn("h-bool-ret", sp_alice)
            self.assertIn("h-pool-ret", c_alice)
        with mock.patch.object(P.CF, "pools", return_value=pm_sec), \
                mock.patch.object(P.CF, "all_hosts", return_value=sec_hosts), \
                mock.patch.object(P.PJ, "_scope_actor", return_value=bob_ident), \
                mock.patch.object(P, "_proj_member", return_value=False):
            c_bob, sp_bob = P.shared_consumer_view("p1", "p-outsider", wst_sec, regs=regs, include_returned=True)
            self.assertNotIn("h-pool-ret", c_bob)
            self.assertNotIn("h-admin-ret", c_bob)
            self.assertNotIn("h-bool-ret", c_bob)


class SharedConsumerPageTest(SharedConsumerBase, LargeTest):
    REQUIRES = frozenset({"node"})

    def test_returned_consumer_outage_window(self):
        import re
        import subprocess
        from labmon import collect as CL
        snap, _, _, out_dir = self._build_consumer_snapshot()
        t_now, h_sec, ret_at = self.t_now, self.h_sec, self.ret_at
        # 直接把真实 collect.build() 产出的 snap 渲染进 page.html，在 node DOM 桩中验证已归还借用机归还前不误标整池掉线、归还后仅剩 h1 时显示主机名（#1613）
        snap["generated"] = t_now
        page_html = CL.render_offline("page.html", snap)
        pg_js = re.search(r"<script>([\s\S]*)</script>", page_html).group(1)
        js_path = out_dir / "page.js"
        snap_path = out_dir / "snap.json"
        ev_path = out_dir / "ev.json"
        js_path.write_text(pg_js, encoding="utf-8")
        snap_path.write_text(json.dumps(snap), encoding="utf-8")
        ev_path.write_text(json.dumps({
            "colors": {}, "occ": {},
            "events": {
                "h1": [{"t": t_now - 1.9 * h_sec, "kind": "host_down", "host": "h1", "msg": "h1 掉线"},
                       {"t": t_now - 1.0 * h_sec, "kind": "host_up", "host": "h1", "msg": "h1 恢复"}],
                "h-ret": [], "h-brw": [],
            },
        }), encoding="utf-8")
        dom_js = Path(__file__).resolve().parent / "pages" / "dom.js"
        node_code = (
            "const fs=require('fs'),{mkCtx,run,freezeClock}=require(process.argv[1]);"
            "const snap=JSON.parse(fs.readFileSync(process.argv[3],'utf8'));"
            "const ev=JSON.parse(fs.readFileSync(process.argv[4],'utf8'));"
            "freezeClock(snap.generated*1000);"
            "const C=mkCtx(fs.readFileSync(process.argv[2],'utf8'),snap,{filename:'page.js'});"
            "C.EV0=ev; run(C,'EV=EV0; render();');"
            "const w=run(C,`gapWhy(D.lanes.find(l=>l.id==='ps/jobs/s.txt'),${Number(process.argv[5])},${Number(process.argv[6])},hostBands('pool:p1'))`);"
            "console.log(JSON.stringify(w));"
        )
        out = subprocess.check_output(
            ["node", "-e", node_code, str(dom_js), str(js_path), str(snap_path), str(ev_path),
             str(t_now - 2.0 * h_sec), str(t_now - 0.8 * h_sec)],
            text=True, encoding="utf-8",
        )
        why = json.loads(out)
        self.assertEqual(len(why), 1, why)
        self.assertEqual(why[0]["short"], "h1 掉线", why)
        self.assertAlmostEqual(why[0]["t0"], ret_at, places=1)
        self.assertAlmostEqual(why[0]["t1"], t_now - 1.0 * h_sec, places=1)


class MixedPoolGpuTest(PoolWeightsBase, SmallTest):
    """#889 PR3：异构混池（1×4卡 + 2×1卡）pool.tick / manage_data / summary 端到端集成：
    - pool 摘要输出 max_free_gpus（在线非 drain 最大单机空卡）与 gpu_specs（按卡数降序分布）；
    - manage_data 返回候选主机 gpu_names 列表；
    - 准确区分全池无匹配卡数主机（no_host）、匹配主机维护/排空（drain，不再错退化为 backlog）与匹配主机离线（offline）；
    - 普通用户经 pool.summary() 收到脱敏 nofit_reason 且绝不泄露他人任务名或隐藏主机名。"""

    def setUp(self):
        super().setUp()
        self.t_now = 1795120000.0
        self.hosts_cfg = [
            {"id": "h4", "label": "4卡主节点", "worker_home": "/data/labmon", "ssh": "u@h4"},
            {"id": "h1a", "label": "1卡节点 A", "worker_home": "/data/labmon", "ssh": "u@h1a"},
            {"id": "h1b", "label": "1卡节点 B", "worker_home": "/data/labmon", "ssh": "u@h1b"},
        ]
        self.pm = {
            "mix": {
                "id": "mix", "host_id": "pool:mix", "label": "异构混池",
                "hosts": ["h4", "h1a", "h1b"], "active_hosts": ["h4", "h1a", "h1b"],
                "members": ["alice", "bob"], "member_weights": {}, "exclusive": True,
                "worker_home": "/data/labmon",
            },
        }
        self.regs = [{"host": "pool:mix", "state": "pool", "home": "/data/labmon", "queues": [
            {"root": "/data/alice/p", "jobs": "jobs/q.txt", "project": "pa", "shared": "mix"},
            {"root": "/data/bob/sec", "jobs": "jobs/b.txt", "project": "pb", "shared": "mix"},
        ]}]

    def _mk_host(self, hid, gpu_names, *, online=True, drain=False, running=None, waiting=None, todo=None):
        gs = [{"i": i, "uuid": f"{hid}-G{i}", "name": nm, "total": 40960, "used": 200, "util": 0} for i, nm in enumerate(gpu_names)]
        st = {
            "t": self.t_now, "host": hid,
            "caps": [P.CLAIM_CAP], "shared_pools": ["mix"],
            "shared_lists": [{"pool": "mix", "root": "/data/alice/p", "jobs": "jobs/q.txt", "fc": hid == "h1a"}],
            "info": {"gpus": gs},
            "running": running or [], "external": [], "gpu_procs": [],
            "waiting": waiting or [], "todo": todo or [],
            "overrides": ([{"kind": "drain", "until": self.t_now + 3600}] if drain else []),
            "plan": {"t": self.t_now, "lanes": []},
        }
        return {"id": hid, "label": hid, "worker_up": online, "error": None if online else "SSH 超时", "status": st}

    def test_mixed_pool_gpu_specs_max_free_and_nofit_reason(self):
        # 场景 A：4 卡机在线且 2 卡在跑（空 2 卡）、1 卡机空 1 卡；另有 8 卡任务 → no_host
        snap_hosts_a = [
            self._mk_host("h4", ["NVIDIA A100", "NVIDIA A100", "NVIDIA L40", "NVIDIA L40"],
                     running=[{"project": "pa", "name": "mp2", "gpus": ["h4-G0", "h4-G1"], "hold": False}],
                     waiting=[{"project": "pa", "name": "need8", "root": "/data/alice/p", "queue": "jobs/q.txt",
                               "shared": "mix", "gpu_n": 8, "code": "nofit_gpu_count", "why": "要 8 张卡，本机只有 4 张"}]),
            self._mk_host("h1a", ["NVIDIA RTX 4090"],
                     waiting=[{"project": "pa", "name": "need8", "root": "/data/alice/p", "queue": "jobs/q.txt",
                               "shared": "mix", "gpu_n": 8, "code": "nofit_gpu_count", "why": "要 8 张卡，本机只有 1 张"}]),
            self._mk_host("h1b", ["NVIDIA RTX 4090"]),
        ]
        with mock.patch.object(P.CF, "all_hosts", return_value=self.hosts_cfg), \
                mock.patch.object(P.CF, "pools", return_value=self.pm):
            res_a = P.tick(snap_hosts_a, self.regs, self.t_now, pool_map=self.pm)
        pa_a = res_a["pools"][0]
        self.assertEqual((pa_a["gpus"], pa_a["free_gpus"], pa_a["max_free_gpus"]), (6, 4, 2))
        self.assertEqual([(s["gpus"], s["total"], s["sched"], s["max_free"]) for s in pa_a["gpu_specs"]],
                         [(4, 1, 1, 2), (1, 2, 2, 1)])
        self.assertEqual(pa_a["hosts"][0]["gpu_names"], ["NVIDIA A100", "NVIDIA A100", "NVIDIA L40", "NVIDIA L40"])
        it_nohost = next(x for x in pa_a["queue"]["items"] if x["name"] == "need8")
        self.assertEqual((it_nohost["state"], it_nohost["nofit_reason"]), ("nofit", "no_host"))
        self.assertIn("全池无匹配卡数主机", it_nohost["why"])

        # 场景 D：manage_data 附带候选主机 gpu_names
        raw_cfg = {"hosts": self.hosts_cfg, "pools": {"mix": {"label": "异构混池", "hosts": ["h4", "h1a", "h1b"], "members": ["alice"]}}}
        with mock.patch.object(P.CF, "_read_toml", return_value=raw_cfg), \
                mock.patch.object(P.CF, "hosts_file", return_value=self.d / "hosts.toml"), \
                mock.patch.object(P.CF, "pools", return_value=self.pm):
            (self.d / "hosts.toml").write_text("", encoding="utf-8")
            md = P.manage_data({"hosts": snap_hosts_a, "regs": self.regs})
        h4_md = next(x for x in md["hosts"] if x["id"] == "h4")
        self.assertEqual((h4_md["gpus"], h4_md["gpu_names"]), (4, ["NVIDIA A100", "NVIDIA A100", "NVIDIA L40", "NVIDIA L40"]))

    def test_drain_reason_and_anonymous_summary(self):
        # 场景 B：4 卡机在线但处于 drain 维护（即使 4 卡机报 held=drain、1 卡机报 nofit_gpu_count，也不得错变 backlog！）
        snap_hosts_b = [
            self._mk_host("h4", ["NVIDIA A100"] * 4, drain=True,
                     waiting=[{"project": "pb", "name": "bob_need4", "root": "/data/bob/sec", "queue": "jobs/b.txt",
                               "shared": "mix", "gpu_n": 4, "held": "drain", "why": "主机维护排空中"}],
                     todo=[{"project": "pb", "root": "/data/bob/sec", "queue": "jobs/b.txt", "shared": "mix", "held": "drain", "jobs": ["bob_need4"]}]),
            self._mk_host("h1a", ["NVIDIA RTX 4090"],
                     waiting=[{"project": "pb", "name": "bob_need4", "root": "/data/bob/sec", "queue": "jobs/b.txt",
                               "shared": "mix", "gpu_n": 4, "code": "nofit_gpu_count", "why": "要 4 张卡，本机只有 1 张"}],
                     todo=[{"project": "pb", "root": "/data/bob/sec", "queue": "jobs/b.txt", "shared": "mix", "held": None, "jobs": ["bob_need4"]}]),
            self._mk_host("h1b", ["NVIDIA RTX 4090"]),
        ]
        with mock.patch.object(P.CF, "all_hosts", return_value=self.hosts_cfg), \
                mock.patch.object(P.CF, "pools", return_value=self.pm):
            res_b = P.tick(snap_hosts_b, self.regs, self.t_now, pool_map=self.pm)
        pa_b = res_b["pools"][0]
        # 4 卡机 drain 时，max_free_gpus 仅计在线可调度主机（1 卡），gpu_specs 准确标注 drain=1
        self.assertEqual(pa_b["max_free_gpus"], 1)
        self.assertEqual(pa_b["gpu_specs"][0], {"gpus": 4, "total": 1, "online": 1, "sched": 0, "drain": 1, "offline": 0, "free_hosts": 0, "max_free": 0})
        it_drain = next(x for x in pa_b["queue"]["items"] if x["name"] == "bob_need4")
        self.assertEqual((it_drain["state"], it_drain["nofit_reason"], it_drain["backlog"]), ("nofit", "drain", False))
        # 普通用户 alice 经 pool.summary() 看到他人任务脱敏 nofit_reason="drain" 且零泄名
        alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "k")
        acc_a = U.Access(projects=frozenset({"pa"}), hosts=frozenset({"h4", "h1a", "h1b"}), allowed=frozenset({"h4", "h1a", "h1b"}))
        sum_b = P.summary(res_b, alice, acc=acc_a, pool_map=self.pm)
        anon_b = sum_b["pools"][0]["queue"]["items"][0]
        self.assertEqual((anon_b["other"], anon_b["state"], anon_b["nofit_reason"]), (True, "nofit", "drain"))
        self.assertNotIn("bob_need4", json.dumps(sum_b, ensure_ascii=False))

    def test_offline_and_cold_members(self):
        # 场景 C：4 卡机离线 → nofit_reason="offline"
        snap_hosts_c = [
            self._mk_host("h4", ["NVIDIA A100"] * 4, online=False),
            self._mk_host("h1a", ["NVIDIA RTX 4090"],
                     waiting=[{"project": "pa", "name": "alice_need4", "root": "/data/alice/p", "queue": "jobs/q.txt",
                               "shared": "mix", "gpu_n": 4, "code": "nofit_gpu_count", "why": "要 4 张卡，本机只有 1 张"}]),
            self._mk_host("h1b", ["NVIDIA RTX 4090"]),
        ]
        with mock.patch.object(P.CF, "all_hosts", return_value=self.hosts_cfg), \
                mock.patch.object(P.CF, "pools", return_value=self.pm):
            res_c = P.tick(snap_hosts_c, self.regs, self.t_now, pool_map=self.pm)
        pa_c = res_c["pools"][0]
        self.assertEqual(pa_c["gpu_specs"][0]["offline"], 1)
        it_off = next(x for x in pa_c["queue"]["items"] if x["name"] == "alice_need4")
        self.assertEqual((it_off["state"], it_off["nofit_reason"]), ("nofit", "offline"))
        self.assertIn("离线", it_off["why"])

        # 场景 E（回归 #152）：冷离线成员（status=None，卡数未知）+ 1 卡在线机，4 卡任务必须归 offline 而非误判 no_host
        snap_hosts_cold = [
            {"id": "h4", "label": "h4", "worker_up": False, "error": "SSH 超时", "status": None},
            self._mk_host("h1a", ["NVIDIA RTX 4090"],
                     waiting=[{"project": "pa", "name": "alice_need4_cold", "root": "/data/alice/p", "queue": "jobs/q.txt",
                               "shared": "mix", "gpu_n": 4, "code": "nofit_gpu_count", "why": "要 4 张卡，本机只有 1 张"}]),
            self._mk_host("h1b", ["NVIDIA RTX 4090"]),
        ]
        with mock.patch.object(P.CF, "all_hosts", return_value=self.hosts_cfg), \
                mock.patch.object(P.CF, "pools", return_value=self.pm):
            res_cold = P.tick(snap_hosts_cold, self.regs, self.t_now, pool_map=self.pm)
        it_cold = next(x for x in res_cold["pools"][0]["queue"]["items"] if x["name"] == "alice_need4_cold")
        self.assertEqual((it_cold["state"], it_cold["nofit_reason"]), ("nofit", "offline"))
        self.assertNotIn("全池无匹配卡数主机", it_cold["why"])

    def test_single_member_drain_pauses_pool(self):
        # 场景 F（回归 #152）：全池唯一 1 卡机处于 drain（全池统一维护而非异构局部 drain），保持 state="paused" 不覆写为 nofit
        pm_solo = {
            "solo": {
                "id": "solo", "host_id": "pool:solo", "label": "单机池",
                "hosts": ["h1a"], "active_hosts": ["h1a"],
                "members": ["alice"], "member_weights": {}, "exclusive": True,
                "worker_home": "/data/labmon",
            },
        }
        regs_solo = [{"host": "pool:solo", "state": "pool", "home": "/data/labmon", "queues": [
            {"root": "/data/alice/p", "jobs": "jobs/q.txt", "project": "pa", "shared": "solo"},
        ]}]
        h1_drain = self._mk_host(
            "h1a", ["NVIDIA RTX 4090"], drain=True,
            waiting=[{"project": "pa", "name": "j_1g", "root": "/data/alice/p", "queue": "jobs/q.txt",
                      "shared": "solo", "gpu_n": 1, "held": "drain", "why": "主机已 drain"}],
            todo=[{"project": "pa", "root": "/data/alice/p", "queue": "jobs/q.txt", "shared": "solo", "held": "drain", "jobs": ["j_1g"]}],
        )
        h1_drain["status"]["shared_pools"] = ["solo"]
        h1_drain["status"]["shared_lists"] = [{"pool": "solo", "root": "/data/alice/p", "jobs": "jobs/q.txt", "fc": True}]
        with mock.patch.object(P.CF, "all_hosts", return_value=[self.hosts_cfg[1]]), \
                mock.patch.object(P.CF, "pools", return_value=pm_solo):
            res_solo = P.tick([h1_drain], regs_solo, self.t_now, pool_map=pm_solo)
        it_solo = next(x for x in res_solo["pools"][0]["queue"]["items"] if x["name"] == "j_1g")
        self.assertEqual(it_solo["state"], "paused")
        self.assertNotIn("nofit_reason", it_solo)

    def test_borrowed_gpu_scope_and_capacity(self):
        # 场景 G（PR #911 终审回归）：池外 4 卡借用机仅授权认领 pa（shared_scope={"mix": ["pa"]}），
        # 绝不可被算入 pb 的可调度能力——既不能让 pb 4 卡任务在仅 1 卡成员池漏判 no_host，也不能在 4 卡成员 drain/离线时掩盖 drain/offline
        brw4 = self._mk_host("brw4", ["NVIDIA A100"] * 4)
        brw4["status"]["shared_pools"] = ["mix"]
        brw4["status"]["shared_scope"] = {"mix": ["pa"]}
        brw4["status"]["shared_lists"] = [{"pool": "mix", "root": "/data/alice/p", "jobs": "jobs/q.txt", "fc": False}]
        brw4["status"]["waiting"] = [
            {"project": "pa", "name": "pa_need4", "root": "/data/alice/p", "queue": "jobs/q.txt",
             "shared": "mix", "gpu_n": 4, "excl": "gpu", "why": "等 4 卡独占", "since": self.t_now - 100},
        ]
        regs_ab = [{"host": "pool:mix", "state": "pool", "home": "/data/labmon", "queues": [
            {"root": "/data/alice/p", "jobs": "jobs/q.txt", "project": "pa", "shared": "mix"},
            {"root": "/data/bob/p", "jobs": "jobs/qb.txt", "project": "pb", "shared": "mix"},
        ]}]
        # G1: 仅 1 卡成员池 + 仅限 pa 的 4 卡借用机 → pa 可跑（非 nofit），pb 精准判 no_host
        pm_1g = dict(self.pm["mix"], hosts=["h1a", "h1b"], active_hosts=["h1a", "h1b"])
        h1a_ab = self._mk_host(
            "h1a", ["NVIDIA RTX 4090"],
            waiting=[
                {"project": "pa", "name": "pa_need4", "root": "/data/alice/p", "queue": "jobs/q.txt",
                 "shared": "mix", "gpu_n": 4, "code": "gpu_nofit", "why": "主机只有 1 张卡，需要 4 张卡"},
                {"project": "pb", "name": "pb_need4", "root": "/data/bob/p", "queue": "jobs/qb.txt",
                 "shared": "mix", "gpu_n": 4, "code": "gpu_nofit", "why": "主机只有 1 张卡，需要 4 张卡"},
            ],
        )
        h1a_ab["status"]["shared_lists"] = [
            {"pool": "mix", "root": "/data/alice/p", "jobs": "jobs/q.txt", "fc": True},
            {"pool": "mix", "root": "/data/bob/p", "jobs": "jobs/qb.txt", "fc": True},
        ]
        with mock.patch.object(P.CF, "all_hosts", return_value=self.hosts_cfg[1:]), \
                mock.patch.object(P.CF, "pools", return_value={"mix": pm_1g}):
            res_g1 = P.tick([h1a_ab, self._mk_host("h1b", ["NVIDIA RTX 4090"]), brw4], regs_ab, self.t_now, pool_map={"mix": pm_1g})
        items_g1 = {x["name"]: x for x in res_g1["pools"][0]["queue"]["items"]}
        self.assertNotEqual(items_g1["pa_need4"]["state"], "nofit")
        self.assertNotIn("nofit_reason", items_g1["pa_need4"])
        self.assertEqual((items_g1["pb_need4"]["state"], items_g1["pb_need4"]["nofit_reason"]), ("nofit", "no_host"))
        self._check_borrowed_scope_drain_and_offline(h1a_ab, brw4, regs_ab)

    def _check_borrowed_scope_drain_and_offline(self, h1a_ab, brw4, regs_ab):
        # G2: 4 卡成员机 drain + 1 卡成员机 + 仅限 pa 的 4 卡借用机 → pa 可跑，pb 仍精准判 drain
        h4_dr_ab = self._mk_host(
            "h4", ["NVIDIA A100"] * 4, drain=True,
            waiting=[
                {"project": "pa", "name": "pa_need4", "root": "/data/alice/p", "queue": "jobs/q.txt",
                 "shared": "mix", "gpu_n": 4, "held": "drain", "why": "drain"},
                {"project": "pb", "name": "pb_need4", "root": "/data/bob/p", "queue": "jobs/qb.txt",
                 "shared": "mix", "gpu_n": 4, "held": "drain", "why": "drain"},
            ],
            todo=[
                {"project": "pa", "root": "/data/alice/p", "queue": "jobs/q.txt", "shared": "mix", "held": "drain", "jobs": ["pa_need4"]},
                {"project": "pb", "root": "/data/bob/p", "queue": "jobs/qb.txt", "shared": "mix", "held": "drain", "jobs": ["pb_need4"]},
            ],
        )
        import copy
        h1a_g2 = copy.deepcopy(h1a_ab)
        h1a_g2["status"]["todo"] = [
            {"project": "pa", "root": "/data/alice/p", "queue": "jobs/q.txt", "shared": "mix", "held": None, "jobs": ["pa_need4"]},
            {"project": "pb", "root": "/data/bob/p", "queue": "jobs/qb.txt", "shared": "mix", "held": None, "jobs": ["pb_need4"]},
        ]
        with mock.patch.object(P.CF, "all_hosts", return_value=self.hosts_cfg), \
                mock.patch.object(P.CF, "pools", return_value=self.pm):
            res_g2 = P.tick([h4_dr_ab, h1a_g2, self._mk_host("h1b", ["NVIDIA RTX 4090"]), brw4], regs_ab, self.t_now, pool_map=self.pm)
        items_g2 = {x["name"]: x for x in res_g2["pools"][0]["queue"]["items"]}
        self.assertNotEqual(items_g2["pa_need4"]["state"], "nofit")
        self.assertEqual((items_g2["pb_need4"]["state"], items_g2["pb_need4"]["nofit_reason"]), ("nofit", "drain"))

        # G3: 4 卡成员机离线 + 仅限 pa 的 4 卡借用机 → pa 可跑，pb 精准判 offline
        h4_off_ab = self._mk_host("h4", ["NVIDIA A100"] * 4, online=False)
        with mock.patch.object(P.CF, "all_hosts", return_value=self.hosts_cfg), \
                mock.patch.object(P.CF, "pools", return_value=self.pm):
            res_g3 = P.tick([h4_off_ab, h1a_ab, self._mk_host("h1b", ["NVIDIA RTX 4090"]), brw4], regs_ab, self.t_now, pool_map=self.pm)
        items_g3 = {x["name"]: x for x in res_g3["pools"][0]["queue"]["items"]}
        self.assertNotEqual(items_g3["pa_need4"]["state"], "nofit")
        self.assertEqual((items_g3["pb_need4"]["state"], items_g3["pb_need4"]["nofit_reason"]), ("nofit", "offline"))

    def test_free_gpu_count_excludes_busy_and_held_cards(self):
        # 场景 H（PR #911 终审回归）：_free_gpu_count 与 pool_gpu_stats 同步排除 room.owner、room.unacct、keepalive.stuck 与 room.holds
        h4_own = self._mk_host("h4", ["NVIDIA A100"] * 4)
        h4_own["status"]["room"] = {
            "owner": ["h4-G0", "h4-G1"],
            "unacct": ["h4-G2"],
            "holds": {},
        }
        with mock.patch.object(P.CF, "all_hosts", return_value=self.hosts_cfg), \
                mock.patch.object(P.CF, "pools", return_value=self.pm):
            res_h = P.tick([h4_own, self._mk_host("h1a", ["NVIDIA RTX 4090"], running=[{"project": "pa", "name": "r1", "gpus": ["h1a-G0"]}]),
                            self._mk_host("h1b", ["NVIDIA RTX 4090"], running=[{"project": "pa", "name": "r2", "gpus": ["h1b-G0"]}])],
                           self.regs, self.t_now, pool_map=self.pm)
        ph = res_h["pools"][0]
        self.assertEqual((ph["free_gpus"], ph["max_free_gpus"]), (1, 1), "room.owner(2) 与 room.unacct(1) 必须排除出可调度空卡")
        # 再叠加卡 3 的 keepalive.stuck，整机可调度空卡降为 0
        h4_own["status"]["gpu_procs"] = [{"uuid": "h4-G3", "owner": "keepalive", "mb": 500}]
        h4_own["status"]["keepalive"] = {"stuck": {"t0": self.t_now - 200, "n": 3, "why": "timeout", "gpus": [3]}}
        self.assertEqual(P._free_gpu_count(h4_own["status"]), 0)
        # 单独留卡排空也排除出可调度空卡（原始 holds 与脱敏 hold_summary 同口径）
        h4_hold = self._mk_host("h4", ["NVIDIA A100"] * 4)
        h4_hold["status"]["room"] = {"holds": {"k1": {"cards": ["h4-G0", "h4-G1"], "until": self.t_now + 600}}}
        self.assertEqual(P._free_gpu_count(h4_hold["status"]), 2)
        h4_hs = self._mk_host("h4", ["NVIDIA A100"] * 4)
        h4_hs["status"]["room"] = {"hold_summary": [{"kind": "excl", "cards": ["h4-G0", "h4-G1"], "card_indices": [0, 1], "all_cards": False}]}
        self.assertEqual(P._free_gpu_count(h4_hs["status"]), 2)
        h4_hs_all = self._mk_host("h4", ["NVIDIA A100"] * 4)
        h4_hs_all["status"]["room"] = {"hold_summary": [{"kind": "excl", "cards": ["*"], "card_indices": [0, 1, 2, 3], "all_cards": True}]}
        self.assertEqual(P._free_gpu_count(h4_hs_all["status"]), 0)

    def test_free_gpu_count_host_exclusive_and_explicit_hold(self):
        # 整机独占 excl="host"（1 卡绑定与 0 卡绑定）整机可调度空卡均为 0
        h4_xh1 = self._mk_host("h4", ["NVIDIA A100"] * 4, running=[{"project": "pa", "name": "xh1", "gpus": ["h4-G0"], "excl": "host"}])
        h4_xh0 = self._mk_host("h4", ["NVIDIA A100"] * 4, running=[{"project": "pa", "name": "xh0", "gpus": [], "excl": "host"}])
        self.assertEqual((P._free_gpu_count(h4_xh1["status"]), P._free_gpu_count(h4_xh0["status"])), (0, 0))
        # 显式 hold=False 不被任务名 is_hold 覆写（与 worker.pure.idle_gpu_cards 一致）
        h4_hf = self._mk_host("h4", ["NVIDIA A100"] * 4, running=[{"project": "pa", "name": "hold_gpu", "gpus": ["h4-G0"], "hold": False}])
        h4_ht = self._mk_host("h4", ["NVIDIA A100"] * 4, running=[{"project": "pa", "name": "hold_gpu", "gpus": ["h4-G0"], "hold": True}])
        self.assertEqual((P._free_gpu_count(h4_hf["status"]), P._free_gpu_count(h4_ht["status"])), (3, 4))
        # 复审回归（PR #911 comment 4853023450）：成组留卡 gholds（1 卡或 0 卡 excl="host"）与 holds excl="host" 均须判定全卡留卡返回 0
        h4_gh1 = self._mk_host("h4", ["NVIDIA A100"] * 4)
        h4_gh1["status"]["room"] = {"gholds": {"g1": {"gang": ["pa", "g"], "name": "m1", "until": self.t_now + 600,
                                                      "job": {"gpus": ["h4-G0"], "ngpu": 1, "excl": "host", "hold": False}}}}
        h4_gh0 = self._mk_host("h4", ["NVIDIA A100"] * 4)
        h4_gh0["status"]["room"] = {"gholds": {"g0": {"gang": ["pa", "g"], "name": "m0", "until": self.t_now + 600,
                                                      "job": {"gpus": [], "ngpu": 0, "excl": "host", "hold": False}}}}
        h4_hx = self._mk_host("h4", ["NVIDIA A100"] * 4)
        h4_hx["status"]["room"] = {"holds": {"k1": {"cards": ["h4-G0"], "excl": "host", "until": self.t_now + 600}}}
        h4_hsx = self._mk_host("h4", ["NVIDIA A100"] * 4)
        h4_hsx["status"]["room"] = {"hold_summary": [{"kind": "gang", "cards": ["h4-G0"], "card_indices": [0], "all_cards": False, "excl": "host"}]}
        self.assertEqual(
            (P._free_gpu_count(h4_gh1["status"]), P._free_gpu_count(h4_gh0["status"]),
             P._free_gpu_count(h4_hx["status"]), P._free_gpu_count(h4_hsx["status"])),
            (0, 0, 0, 0),
        )


class MultiGpuCollectionTest(PoolWeightsBase, SmallTest):
    def _multigpu_snapshot(self, t_now):
        return {
            "hosts": [{
                "id": "gpu4-a", "label": "4卡节点 A", "worker_up": True, "error": None,
                "status": {
                    "t": t_now,
                    "info": {"gpus": [
                        {"i": 0, "uuid": "GPU-0", "name": "NVIDIA A100", "total": 40960, "used": 22528, "util": 90},
                        {"i": 1, "uuid": "GPU-1", "name": "NVIDIA A100", "total": 40960, "used": 14336, "util": 70},
                        {"i": 2, "uuid": "GPU-2", "name": "NVIDIA A100", "total": 40960, "used": 500, "util": 0},
                        {"i": 3, "uuid": "GPU-3", "name": "NVIDIA A100", "total": 40960, "used": 100, "util": 0},
                    ]},
                    "running": [{
                        "kind": "queue", "project": "pm", "name": "train_mp2",
                        "root": "/data/pm", "queue": "jobs/q.txt", "pid": 321, "t0": t_now - 600,
                        "gpus": ["GPU-1", "GPU-0"], "gpu_n": 2, "excl": "gpu",
                        "use": {
                            "vram": 36864, "vram_peak": 38912, "vram_card_peak": 24576,
                            "vram_by": {"GPU-0": 22528, "GPU-1": 14336},
                            "ram": 30.0, "cores": 8.0,
                        },
                    }],
                    "external": [],
                },
                "done": [{
                    "project": "pm", "name": "prev_mp4", "root": "/data/pm", "queue": "jobs/q.txt",
                    "t0": t_now - 3900, "t1": t_now - 1200, "min": 45, "rc": "0",
                    "gpu": "NVIDIA A100-SXM4-40GB", "gpus": ["GPU-0", "GPU-1", "GPU-2", "GPU-3"],
                    "vram_peak": 90112, "vram_card_peak": 25600, "ram_peak": 64.0,
                }],
            }],
            "regs": [], "projects": [], "colors": {},
        }

    def test_collect_build_multigpu_job_fields(self):
        """#889 PR3：collect.build() 构造项目页 snap['jobs'] 时合入多卡运行中/历史任务的
        gpus（卡号列表）、gpu_n、vram、vram_by（卡号键）、vram_peak 与 vram_card_peak，保持单卡兼容。"""
        from labmon import collect as CL
        t_now = 1795120000.0
        glob_snap = self._multigpu_snapshot(t_now)
        cfg = {
            "id": "pm", "title": "多卡项目", "refresh": 60, "interval": 60, "history_hours": 24,
            "markers": [], "groups": [], "auto_groups": False,
            "alerts": {"stale_min": 5, "disk_gb": 10, "gpu_idle_min": 15, "gpu_idle_util": 5, "noprogress_min": 30, "log_silent_min": 30},
            "hosts": [{"id": "gpu4-a", "label": "4卡节点 A", "ssh": None, "returned": None, "mounts": [], "checks": []}],
            "queues": [{
                "id": "gpu4-a/jobs/q.txt", "host": "gpu4-a", "type": "gpu_queue",
                "root": "/data/pm", "jobs": "jobs/q.txt", "name": "主队列", "discover": False,
                "project": "pm", "state_dir": "state", "logs_dir": "logs", "par": 2,
            }],
        }
        probes = {
            "gpu4-a": ({
                "t": t_now,
                "gpu": [{"index": i, "name": "NVIDIA A100", "util": 0, "mem_used": 100, "mem_total": 40960} for i in range(4)],
                "cgroup": {}, "mounts": {}, "checks": [],
                "queues": {
                    "gpu4-a/jobs/q.txt": {
                        "jobs": [
                            {"name": "prev_mp4", "cmd": "python train.py # gpus=4", "est_min": 50, "ngpu": 4},
                            {"name": "train_mp2", "cmd": "python train.py # gpus=2", "est_min": 60, "ngpu": 2},
                            {"name": "single_q", "cmd": "python eval.py", "est_min": 15},
                        ],
                        "marks": {"prev_mp4.done": t_now - 1200},
                        "current": [{"name": "train_mp2", "pid": 321, "t0": t_now - 600, "alive": True}],
                        "activity": t_now - 10,
                    },
                },
            }, None),
        }
        out_dir = self.d / "out_multigpu_889"
        out_dir.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(CL, "pools", return_value={}), \
                mock.patch.object(CL, "user_hosts", return_value=[]):
            snap = CL.build(cfg, probes, out_dir, lan={"ok": True}, glob_snap=glob_snap)

        by_id = {j["id"]: j for j in snap["jobs"]}
        run_j = by_id["train_mp2"]
        self.assertEqual(run_j["gpus"], [0, 1])
        self.assertEqual(run_j["gpu_n"], 2)
        self.assertEqual(run_j["vram"], 36864)
        self.assertEqual(run_j["vram_peak"], 38912)
        self.assertEqual(run_j["vram_card_peak"], 24576)
        self.assertEqual(run_j["vram_by"], {"0": 22528, "1": 14336})

        done_j = by_id["prev_mp4"]
        self.assertEqual((done_j["gpu_n"], done_j["vram_peak"], done_j["vram_card_peak"]), (4, 90112, 25600))

        # 单卡未声明任务向后兼容，无噪声字段
        q_j = by_id["single_q"]
        self.assertNotIn("vram_by", q_j)
        self.assertNotIn("vram_card_peak", q_j)

    def _same_name_work(self, t_now):
        return {
            "wst": {
                "gpu4-a": {
                    "id": "gpu4-a",
                    "status": {
                        "info": {"gpus": [{"i": i, "uuid": f"GPU-{i}"} for i in range(4)]},
                        "running": [
                            {"project": "pm", "name": "train", "root": "/data/pm", "queue": "jobs/q_a.txt",
                             "t0": t_now - 100, "gpus": ["GPU-0", "GPU-1", "GPU-2", "GPU-3"],
                             "use": {"vram": 80000, "vram_peak": 82000, "vram_card_peak": 22000}},
                            {"project": "pm", "name": "no_gpus_key", "root": "/data/pm", "queue": "jobs/q_b.txt",
                             "t0": t_now - 50, "use": {"vram": 12000}},
                        ],
                        "external": [],
                    },
                    "done": [
                        {"project": "pm", "name": "eval", "root": "/data/pm", "queue": "jobs/q_a.txt",
                         "t1": t_now - 200, "gpu": "NVIDIA A100", "gpus": ["GPU-0", "GPU-1", "GPU-2", "GPU-3"],
                         "vram_peak": 88000, "vram_card_peak": 24000},
                    ],
                },
            },
        }

    def test_enrich_job_gpu_distinguishes_queues(self):
        from labmon import collect as CL
        t_now = 1795120000.0
        # 回归 #152：同项目两条清单同名任务防串台（running / done / DB.query_usage）+ 缺 gpus 键不覆写 ng
        work_iso = self._same_name_work(t_now)
        j_run_b = {"id": "train", "status": "running", "host": "gpu4-a"}
        CL._enrich_job_gpu(j_run_b, 1, {"host": "gpu4-a", "root": "/data/pm", "jobs": "jobs/q_b.txt"},
                           {"root": "/data/pm", "queue": "jobs/q_b.txt"}, "pm", work_iso)
        self.assertNotIn("vram", j_run_b)
        self.assertNotIn("gpus", j_run_b)
        self.assertEqual(j_run_b["gpu_n"], 1)

        j_nog = {"id": "no_gpus_key", "status": "running", "host": "gpu4-a"}
        CL._enrich_job_gpu(j_nog, 2, {"host": "gpu4-a", "root": "/data/pm", "jobs": "jobs/q_b.txt"},
                           {"root": "/data/pm", "queue": "jobs/q_b.txt"}, "pm", work_iso)
        self.assertEqual(j_nog["gpu_n"], 2)

        # DB.query_usage 同样严防跨清单串台，并按真实 ngpu/g 取卡数
        fake_db_rows = [
            ("gpu4-a", {"n": "eval", "p": "pm", "root": "/data/pm", "queue": "jobs/q_a.txt",
                        "t": t_now - 200, "gpu": "NVIDIA A100", "g": ["GPU-0", "GPU-1", "GPU-2", "GPU-3"], "ngpu": 4,
                        "vram_peak": 88000, "vram_card_peak": 24000}),
            ("gpu4-a", {"n": "eval_db", "p": "pm", "root": "/data/pm", "queue": "jobs/q_b.txt",
                        "t": t_now - 100, "gpu": "NVIDIA A100", "g": ["GPU-0", "GPU-1"], "ngpu": 2,
                        "vram_peak": 32000, "vram_card_peak": 18000}),
        ]
        with mock.patch.object(CL.DB, "query_usage", return_value=fake_db_rows):
            j_done_b = {"id": "eval", "status": "done", "host": "gpu4-a"}
            CL._enrich_job_gpu(j_done_b, 1, {"host": "gpu4-a", "root": "/data/pm", "jobs": "jobs/q_b.txt"},
                               {"root": "/data/pm", "queue": "jobs/q_b.txt"}, "pm", work_iso)
            self.assertNotIn("vram_peak", j_done_b)
            self.assertEqual(j_done_b["gpu_n"], 1)

            j_done_db = {"id": "eval_db", "status": "done", "host": "gpu4-a"}
            CL._enrich_job_gpu(j_done_db, None, {"host": "gpu4-a", "root": "/data/pm", "jobs": "jobs/q_b.txt"},
                               {"root": "/data/pm", "queue": "jobs/q_b.txt"}, "pm", work_iso)
            self.assertEqual((j_done_db["gpu_n"], j_done_db["vram_peak"], j_done_db["vram_card_peak"]), (2, 32000, 18000))


class PoolUserStatsTest(PoolWeightsBase, SmallTest):
    """#1120：单池 user_stats / active_w 精确聚合与跨池隔离（不串池、同卡分摊、去重占位）。"""

    def test_single_pool_user_stats_and_active_w_no_cross_pool(self):
        t_now = 1795130000.0
        users_map = {
            "boss": {"role": "admin", "fleet_person": "Boss"},
            "amy": {"role": "user", "fleet_person": "Amy"},
            "bob": {"role": "user", "fleet_person": "Bob"},
            "carol": {"role": "user", "fleet_person": "Carol"},
        }
        pm = {
            "a100": {"id": "a100", "host_id": "pool:a100", "label": "A100 池", "hosts": ["h1", "h2"],
                     "members": ["amy", "bob", "carol"], "member_weights": {"amy": 2}, "exclusive": True, "worker_home": "/data/w"},
            "v100": {"id": "v100", "host_id": "pool:v100", "label": "V100 池", "hosts": ["h3"],
                     "members": ["amy", "bob", "carol"], "member_weights": {}, "exclusive": True, "worker_home": "/data/w"},
        }
        all_h = [{"id": hid, "worker_home": "/data/w"} for hid in ("h1", "h2", "h3")]

        def mk(hid, ng, running, waiting=(), pid="a100"):
            return {
                "id": hid, "label": hid, "worker_up": True, "error": None,
                "status": {
                    "t": t_now, "shared_scope": {pid: None},
                    "info": {"gpus": [{"i": i, "uuid": f"{hid}-G{i}", "name": "GPU"} for i in range(ng)]},
                    "running": running, "waiting": list(waiting), "todo": [], "plan": {"lanes": []},
                },
            }

        hosts = [
            mk("h1", 2, [
                {"project": "p-amy", "name": "a1", "gpus": ["h1-G0"]},
                {"project": "p-amy", "name": "a2", "gpus": ["h1-G0"]},
                {"project": "p-amy", "name": "ahold", "gpus": ["h1-G1"], "hold": True},
                {"project": "p-bob", "name": "b1", "gpus": ["h1-G1"]},
            ], waiting=[{"project": "p-amy", "name": "aq1", "shared": "a100", "root": "/d/a", "queue": "q.txt", "pos": {"n": 1}}]),
            mk("h2", 2, [
                {"project": "p-amy", "name": "a3", "gpus": ["h2-G0"]},
                {"project": "p-bob", "name": "b2", "gpus": ["h2-G0"]},
            ], waiting=[{"project": "p-amy", "name": "aq1", "shared": "a100", "root": "/d/a", "queue": "q.txt", "pos": {"n": 2}}]),
            mk("h3", 2, [{"project": "p-carol", "name": "c1", "gpus": ["h3-G0", "h3-G1"]}], pid="v100"),
        ]
        owners = {"p-amy": "amy", "p-bob": "bob", "p-carol": "carol"}
        with mock.patch.object(P.CF, "all_hosts", return_value=all_h), \
                mock.patch.object(P.U, "_read", return_value={"users": users_map}), \
                mock.patch.object(P.U, "owner_of", side_effect=lambda p, *_: owners.get(p)):
            res = P.tick(hosts, [], t_now, pool_map=pm)
        by_pid = {p["id"]: p for p in res["pools"]}
        pa, pv = by_pid["a100"], by_pid["v100"]
        self.assertEqual((pa["active_w"], pa["total_w"], pa["contended"]), (3.0, 4.0, True))
        sa = {r["user"]: r for r in pa["user_stats"]}
        self.assertEqual((sa["amy"]["gpus"], sa["amy"]["running"], sa["amy"]["queued"], sa["amy"]["deserved"]), (1.5, 3, 1, 2.0))
        self.assertEqual((sa["bob"]["gpus"], sa["bob"]["running"], sa["bob"]["queued"], sa["bob"]["deserved"]), (1.5, 2, 0, 1.0))
        self.assertEqual((sa["carol"]["gpus"], sa["carol"]["running"], sa["carol"]["queued"]), (0.0, 0, 0))
        self.assertEqual((pv["active_w"], pv["contended"]), (1.0, False))
        sv = {r["user"]: r for r in pv["user_stats"]}
        self.assertEqual((sv["carol"]["gpus"], sv["carol"]["running"], sv["amy"]["gpus"]), (2.0, 1, 0.0))

    def test_hold_jobs_excluded_from_queued_active_w_and_contended(self):
        """waiting / plan / todo 三种来源的占位任务（hold）均不计入 queued、queued_total、active_w 与 contended。"""
        t_now = 1795131000.0
        um = {"amy": {"role": "user", "fleet_person": "Amy"}, "bob": {"role": "user", "fleet_person": "Bob"}}
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1"],
                     "members": ["amy", "bob"], "member_weights": {}, "exclusive": True, "worker_home": "/data/w"}}
        h1 = {
            "id": "h1", "label": "h1", "worker_up": True, "error": None,
            "status": {
                "t": t_now, "shared_scope": {"p1": None},
                "info": {"gpus": [{"i": 0, "uuid": "G0", "name": "GPU"}]},
                "running": [{"project": "p-amy", "name": "a_run", "gpus": ["G0"], "hold": False}],
                "waiting": [
                    {"project": "p-bob", "name": "hold_wait", "shared": "p1", "root": "/d/b", "queue": "q.txt", "hold": True, "pos": {"n": 1}},
                    {"project": "p-bob", "name": "cpu_only", "shared": "p1", "root": "/d/b", "queue": "q.txt", "gpu_n": 0, "pos": {"n": 2}},
                ],
                "plan": {"lanes": [{"project": "p-bob", "root": "/d/b", "queue": "q.txt", "shared": "p1", "jobs": [
                    {"name": "hold_plan", "t0": t_now + 60, "t1": t_now + 120, "hold": True}]}]},
                "todo": [{"project": "p-bob", "root": "/d/b", "queue": "q.txt", "shared": "p1", "jobs": ["hold_todo"]}],
            },
        }
        owners = {"p-amy": "amy", "p-bob": "bob"}
        with mock.patch.object(P.CF, "all_hosts", return_value=[{"id": "h1", "worker_home": "/data/w"}]), \
                mock.patch.object(P.U, "_read", return_value={"users": um}), \
                mock.patch.object(P.U, "owner_of", side_effect=lambda p, *_: owners.get(p)):
            p = P.tick([h1], [], t_now, pool_map=pm)["pools"][0]
        by_u = {r["user"]: r for r in p["user_stats"]}
        self.assertEqual(by_u["bob"]["queued"], 1, "仅非占位 cpu_only 计入排队，三种 hold 均排除")
        self.assertFalse(by_u["bob"]["active"], "纯 CPU 排队不计入 GPU 活跃竞争态 active")
        self.assertEqual(p["queue"]["queued_total"], 1)
        self.assertEqual(p["active_w"], 1.0, "仅占卡成员 amy 计入 active_w，纯 CPU 排队成员 bob 不计入")
        self.assertFalse(p["contended"], "对方仅有纯 CPU 排队与占位任务，不构成 GPU 竞争")

    def test_sched_free_gpus_and_shared_card_hamilton_and_invalid_uuid(self):
        """drain/归还空卡不计入 sched_free_gpus；3/6 人同卡最大余额法守恒且过滤失效 UUID。"""
        gstats = P.pool_gpu_stats([
            {"id": "h1", "online": True, "drain": True, "returned": False, "gpus": 4, "free_gpus": 4},
            {"id": "h2", "online": True, "drain": False, "returned": False, "gpus": 4, "free_gpus": 1},
            {"id": "h3", "online": True, "drain": False, "returned": True, "gpus": 4, "free_gpus": 4},
        ])
        self.assertEqual((gstats["sched_free_gpus"], gstats["max_free_gpus"]), (1, 1))
        t_now = 1795132000.0
        names = [f"u{i}" for i in range(6)]
        um = {u: {"role": "user", "fleet_person": u.upper()} for u in names}
        pm = {"p6": {"id": "p6", "host_id": "pool:p6", "label": "池6", "hosts": ["h6"],
                     "members": names, "member_weights": {}, "exclusive": True, "worker_home": "/data/w"}}
        runs = [{"project": f"p-{u}", "name": f"j-{u}", "gpus": ["G0", "G-STALE-99"]} for u in names]
        h6 = {
            "id": "h6", "label": "h6", "worker_up": True, "error": None,
            "status": {"t": t_now, "shared_scope": {"p6": None}, "info": {"gpus": [{"i": 0, "uuid": "G0", "name": "GPU"}]},
                       "running": runs, "waiting": [], "todo": [], "plan": {"lanes": []}},
        }
        with mock.patch.object(P.CF, "all_hosts", return_value=[{"id": "h6", "worker_home": "/data/w"}]), \
                mock.patch.object(P.U, "_read", return_value={"users": um}), \
                mock.patch.object(P.U, "owner_of", side_effect=lambda p, *_: p[2:]):
            p = P.tick([h6], [], t_now, pool_map=pm)["pools"][0]
        self.assertEqual(round(sum(r["gpus"] for r in p["user_stats"]), 2), 1.0, "6 人共享 1 卡守恒 1.00 且失效 UUID 过滤")
        self.assertTrue(p["contended"])
        # 3 人共享 1 卡同样守恒 1.00；未满卡合计严格保留真实值不凑整放大
        self.assertEqual(round(sum(P._alloc_rounded_gpus({"a": 1 / 3, "b": 1 / 3, "c": 1 / 3}).values()), 2), 1.0)
        self.assertEqual(P._alloc_rounded_gpus({"a": 0.25, "b": 0.25}), {"a": 0.25, "b": 0.25})

    def _run_vram_share_pool(self, t_now, gpus, raw_jobs, *, extra_hosts=(), extra_entries=(), extra_owners=None, share=None, full=None, live_util=None):
        """经真实 worker.pure.gpu_shares 计算 running[].cards，走 P.tick 校验口径。"""
        from labmon.worker.pure import gpu_shares
        um = {"amy": {"role": "user", "fleet_person": "Amy"}, "bob": {"role": "user", "fleet_person": "Bob"}}
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1"],
                     "members": ["amy", "bob"], "member_weights": {}, "exclusive": True, "worker_home": "/data/w"}}
        shares = gpu_shares(raw_jobs, gpus, full=full, live_util=live_util)
        runs = [{**j, "cards": shares[id(j)]} for j in raw_jobs]
        st = {"t": t_now, "shared_scope": {"p1": None}, "info": {"gpus": gpus},
              "running": runs, "waiting": [], "todo": [], "plan": {"lanes": []}}
        if share is not None:
            st["share"] = share
        h1 = {"id": "h1", "label": "h1", "worker_up": True, "error": None, "status": st}
        all_h = [{"id": "h1", "worker_home": "/data/w"}, *extra_hosts]
        owners = {"p-amy": "amy", "p-bob": "bob", **(extra_owners or {})}
        with mock.patch.object(P.CF, "all_hosts", return_value=all_h), \
                mock.patch.object(P.U, "_read", return_value={"users": um}), \
                mock.patch.object(P.U, "owner_of", side_effect=lambda p, *_: owners.get(p)):
            return P.tick([h1, *extra_entries], [], t_now, pool_map=pm)["pools"][0], st

    def test_user_stats_uses_gpu_shares_for_excl_partial_mixed_and_overcommit(self):
        """#1565：经 gpu_shares → running[].cards 验证独占 1.0、半满 0.5 不凑整、异显存拼卡 0.25/0.75 与超容量归一化。"""
        from labmon import overview as O
        t_now = 1795131500.0
        gpus = [{"i": i, "uuid": f"G{i}", "name": "GPU", "total": 49152} for i in range(4)]
        raw_jobs = [
            {"project": "p-amy", "name": "ex", "gpus": ["G0"], "excl": "gpu"},
            {"project": "p-bob", "name": "half", "gpus": ["G1"], "est": {"vram": 24}},
            {"project": "p-amy", "name": "m1", "gpus": ["G2"], "use": {"vram_by": {"G2": 12288}}},
            {"project": "p-bob", "name": "m2", "gpus": ["G2"], "use": {"vram_by": {"G2": 36864}}},
            {"project": "p-amy", "name": "ov1", "gpus": ["G3"], "est": {"vram": 30}},
            {"project": "p-bob", "name": "ov2", "gpus": ["G3"], "est": {"vram": 20}},
        ]
        p, st = self._run_vram_share_pool(t_now, gpus, raw_jobs)
        by_u = {r["user"]: r["gpus"] for r in p["user_stats"]}
        self.assertEqual(by_u["amy"], 1.85, "独占 1.0 + 拼卡 0.25 + 归一化 0.6")
        self.assertEqual(by_u["bob"], 1.65, "半满 0.5 + 拼卡 0.75 + 归一化 0.4")
        # 单独半满显存卡严格记 0.5，绝不被凑整放大为 1.0
        p_half, _ = self._run_vram_share_pool(t_now, gpus[:1], [{"project": "p-amy", "name": "h", "gpus": ["G0"], "est": {"vram": 24}}])
        self.assertEqual({r["user"]: r["gpus"] for r in p_half["user_stats"]}["amy"], 0.5)
        # 与 overview.sched_view 经真实 _host_entry 消费 share.run 的口径完全一致
        st["share"] = {"pool": "p1", "half_life_h": 24.0, "wait_cap_min": 30.0, "contended": True,
                       "use": {"p-amy": 1.0, "p-bob": 1.0}, "cuse": {"p-amy": 1.0, "p-bob": 1.0}, "weight": {},
                       "run": [[j["project"], j["cards"], t_now - 60, t_now + 60, []] for j in st["running"]]}
        hcfg = {"id": "h1", "label": "h1", "ssh": "root@192.0.2.10", "worker_home": "/data/w", "share": "pool"}
        pm = {"p1": {"id": "p1", "hosts": ["h1"], "member_weights": {}}}
        with tempfile.TemporaryDirectory() as td:
            h_entry = O._host_entry(hcfg, {"status": st, "worker_alive": True}, None, False, None, Path(td), t_now, pool_map=pm)
            h_entry["worker_up"] = True
            sv = O.sched_view([h_entry], [{"id": "p-amy"}, {"id": "p-bob"}], t_now,
                              sw={"weight": {}, "pause": {}, "focus": {}},
                              people={"p-amy": "Amy", "p-bob": "Bob"}, pool_map=pm)
        assert sv is not None
        sv_cards = {x["id"]: x["cards"] for x in sv["projects"]}
        self.assertEqual((sv_cards["p-amy"], sv_cards["p-bob"]), (by_u["amy"], by_u["bob"]))

    def test_user_stats_drf_full_card_and_residual_aligns_with_sched_view(self):
        """#1568：小显存高算力任务经 gpu_shares(full=..., live_util=...) 后，池页与调度卡口径一致。"""
        from labmon import overview as O
        t_now = 1795131550.0
        gpus = [{"i": 0, "uuid": "G0", "name": "GPU", "total": 40960}]
        hcfg = {"id": "h1", "label": "h1", "ssh": "root@192.0.2.10", "worker_home": "/data/w", "share": "pool"}
        pm = {"p1": {"id": "p1", "hosts": ["h1"], "member_weights": {}}}
        # 单人小显存满载卡守恒为 1.0
        p_solo, st_solo = self._run_vram_share_pool(
            t_now, gpus, [{"project": "p-amy", "name": "s", "gpus": ["G0"], "est": {"vram": 4, "util": 95}}],
            full={"G0"}, live_util={"G0": 95.0})
        self.assertEqual({r["user"]: r["gpus"] for r in p_solo["user_stats"]}["amy"], 1.0)
        # 多人满载卡：Amy 小显存未知算力吃剩余 65%，Bob 大显存已知 30%，按主瓶颈 0.65 / 0.6 归一
        p_mix, st_mix = self._run_vram_share_pool(
            t_now, gpus, [
                {"project": "p-amy", "name": "a", "gpus": ["G0"], "est": {"vram": 4}},
                {"project": "p-bob", "name": "b", "gpus": ["G0"], "est": {"vram": 24, "util": 30}},
            ], full={"G0"}, live_util={"G0": 95.0})
        by_u = {r["user"]: r["gpus"] for r in p_mix["user_stats"]}
        self.assertEqual((by_u["amy"], by_u["bob"]), (0.52, 0.48))
        for st, want in ((st_solo, {"p-amy": 1.0}), (st_mix, {"p-amy": 0.52, "p-bob": 0.48})):
            st["share"] = {"pool": "p1", "half_life_h": 24.0, "wait_cap_min": 30.0, "contended": len(want) > 1,
                           "use": {k: 1.0 for k in want}, "cuse": {k: 1.0 for k in want}, "weight": {},
                           "run": [[j["project"], j["cards"], t_now - 60, t_now + 60, []] for j in st["running"]]}
            with tempfile.TemporaryDirectory() as td:
                he = O._host_entry(hcfg, {"status": st, "worker_alive": True}, None, False, None, Path(td), t_now, pool_map=pm)
                he["worker_up"] = True
                sv = O.sched_view([he], [{"id": k} for k in want], t_now,
                                  sw={"weight": {}, "pause": {}, "focus": {}},
                                  people={"p-amy": "Amy", "p-bob": "Bob"}, pool_map=pm)
            assert sv is not None
            self.assertEqual({x["id"]: x["cards"] for x in sv["projects"]}, want)

    def test_user_stats_fallback_without_cards_and_excludes_borrowed_host(self):
        """#1565：老快照缺 cards 经 gpu_shares 回退并过滤失效 UUID 与 hold/ext/sus_on/vrel；借用机不计入池占卡与 puse。"""
        t_now = 1795131600.0
        um = {"amy": {"role": "user", "fleet_person": "Amy"}, "bob": {"role": "user", "fleet_person": "Bob"}}
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1"],
                     "members": ["amy", "bob"], "member_weights": {}, "exclusive": True, "worker_home": "/data/w"}}
        gpus = [{"i": 0, "uuid": "G0", "name": "GPU", "total": 49152}]
        legacy_runs = [
            {"project": "p-amy", "name": "a1", "gpus": ["G0", "G-DEAD"], "est": {"vram": 12}},
            {"project": "p-bob", "name": "b1", "gpus": ["G0"], "est": {"vram": 36}},
            {"project": "p-bob", "name": "b_sus", "gpus": ["G0"], "cards": 1.0, "use": {"sus_on": True}},
            {"project": "p-bob", "name": "b_vrel", "gpus": ["G0"], "cards": 1.0, "vrel": t_now - 10},
            {"project": "p-bob", "name": "b_ext", "gpus": ["G0"], "cards": 1.0, "ext": True},
        ]
        guest_st = {"t": t_now, "info": {"gpus": gpus},
                    "running": [{"project": "p-bob", "name": "g1", "gpus": ["G0"], "excl": "gpu", "cards": 1.0}],
                    "share": {"half_life_h": 24.0, "wait_cap_min": 30.0, "use": {"p-bob": 50.0}, "cuse": {"p-bob": 50.0}},
                    "waiting": [], "todo": [], "plan": {"lanes": []}}
        pool_share = {"pool": "p1", "half_life_h": 24.0, "wait_cap_min": 30.0, "contended": True,
                      "use": {"p-amy": 4.0, "p-bob": 2.0}, "cuse": {"p-amy": 4.0, "p-bob": 2.0}, "weight": {}}
        h1 = {"id": "h1", "label": "h1", "worker_up": True, "error": None,
              "status": {"t": t_now, "shared_scope": {"p1": None}, "info": {"gpus": gpus},
                         "running": legacy_runs, "share": pool_share, "waiting": [], "todo": [], "plan": {"lanes": []}}}
        guest = {"id": "g-host", "label": "g-host", "worker_up": True, "error": None, "status": guest_st}
        all_h = [{"id": "h1", "worker_home": "/data/w"}, {"id": "g-host", "worker_home": "/data/w", "borrow": {"by": "bob"}}]
        owners = {"p-amy": "amy", "p-bob": "bob"}
        with mock.patch.object(P.CF, "all_hosts", return_value=all_h), \
                mock.patch.object(P.U, "_read", return_value={"users": um}), \
                mock.patch.object(P.U, "owner_of", side_effect=lambda p, *_: owners.get(p)):
            p = P.tick([h1, guest], [], t_now, pool_map=pm)["pools"][0]
        by_u = {r["user"]: r for r in p["user_stats"]}
        self.assertEqual((by_u["amy"]["gpus"], by_u["bob"]["gpus"]), (0.25, 0.75))
        self.assertEqual((by_u["amy"]["puse"], by_u["bob"]["puse"]), (4.0, 2.0), "池外借用机不计入池成员 puse")

    def test_stale_waiting_excluded_from_contended_and_active_w(self):
        """离线成员机留存的 stale 直投 GPU 等待项继续保留在排队列表，但不计入实时 contended 与 active_w。"""
        t_now = 1795133000.0
        um = {"amy": {"role": "user", "fleet_person": "Amy"}, "bob": {"role": "user", "fleet_person": "Bob"}}
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h_on", "h_off"],
                     "members": ["amy", "bob"], "member_weights": {}, "exclusive": False, "worker_home": "/data/w"}}
        h_on = {
            "id": "h_on", "label": "h_on", "worker_up": True, "error": None,
            "status": {
                "t": t_now, "shared_scope": {"p1": None},
                "info": {"gpus": [{"i": i, "uuid": f"ON-G{i}", "name": "GPU"} for i in range(4)]},
                "running": [{"project": "p-bob", "name": "b_run", "gpus": ["ON-G0"], "hold": False}],
                "waiting": [], "todo": [], "plan": {"lanes": []},
            },
        }
        h_off = {
            "id": "h_off", "label": "h_off", "worker_up": False, "error": "SSH 超时",
            "status": {
                "t": t_now - 900, "shared_scope": {"p1": None},
                "info": {"gpus": [{"i": 0, "uuid": "OFF-G0", "name": "GPU"}]},
                "running": [], "todo": [], "plan": {"lanes": []},
                "waiting": [{"project": "p-amy", "name": "amy_stale_q", "root": "/d/a", "queue": "q.txt", "gpu_n": 1, "code": "vram", "why": "显存不够"}],
            },
        }
        owners = {"p-amy": "amy", "p-bob": "bob"}
        all_h = [{"id": "h_on", "worker_home": "/data/w"}, {"id": "h_off", "worker_home": "/data/w"}]
        with mock.patch.object(P.CF, "all_hosts", return_value=all_h), \
                mock.patch.object(P.U, "_read", return_value={"users": um}), \
                mock.patch.object(P.U, "owner_of", side_effect=lambda p, *_: owners.get(p)):
            snap_pool = P.tick([h_on, h_off], [], t_now, pool_map=pm)
        p = snap_pool["pools"][0]
        stale_items = [x for x in p["queue"]["items"] if x.get("name") == "amy_stale_q"]
        self.assertEqual(len(stale_items), 1, "排队列表应继续保留离线直投等待项")
        self.assertTrue(stale_items[0].get("stale"))
        self.assertFalse(p["contended"], "离线主机 stale 等待项不得将在线单人独用误报为竞争态")
        self.assertEqual(p["active_w"], 1.0, "离线主机 stale 等待项不得计入活跃竞争权重 active_w")
        who_bob = U.Ident("bob", "user", frozenset(), "session", "k-bob")
        acc_bob = U.Access(projects={"p-bob"}, allowed={"h_on", "h_off"}, hosts={"h_on", "h_off"})
        u_view = P.summary(snap_pool, who_bob, acc=acc_bob, pool_map=pm)
        self.assertEqual(u_view["pools"][0]["my_stat"]["deserved_active"], 4.0)

    def test_derive_my_stat_stale_only_member_uses_active_flag(self):
        """12 卡 3 人同权，2 人在线活跃、本人仅离线机 stale 等待时：active=False，deserved_active=4.0 而非 6.0；本人在线排队时 active=True 且不重复加权。"""
        t_now = 1795134000.0
        um = {u: {"role": "user", "fleet_person": u.title()} for u in ("amy", "bob", "carol")}
        pm = {"p12": {"id": "p12", "host_id": "pool:p12", "label": "12卡池", "hosts": ["h1", "h2", "h_off"],
                      "members": ["amy", "bob", "carol"], "member_weights": {}, "exclusive": False, "worker_home": "/data/w"}}
        mk_on = lambda hid, runs, waits=(): {
            "id": hid, "label": hid, "worker_up": True, "error": None,
            "status": {
                "t": t_now, "shared_pools": ["p12"], "shared_scope": {"p12": None},
                "info": {"gpus": [{"i": i, "uuid": f"{hid}-G{i}", "name": "GPU"} for i in range(6)]},
                "running": runs, "waiting": list(waits), "todo": [], "plan": {"lanes": []},
            },
        }
        h_off = {
            "id": "h_off", "label": "h_off", "worker_up": False, "error": "SSH 超时",
            "status": {
                "t": t_now - 900, "shared_scope": {"p12": None},
                "info": {"gpus": [{"i": 0, "uuid": "OFF-G0", "name": "GPU"}]},
                "running": [], "todo": [], "plan": {"lanes": []},
                "waiting": [{"project": "p-carol", "name": "carol_stale", "root": "/d/c", "queue": "q.txt", "gpu_n": 1, "code": "vram", "why": "显存不够"}],
            },
        }
        owners = {"p-amy": "amy", "p-bob": "bob", "p-carol": "carol"}
        all_h = [{"id": hid, "worker_home": "/data/w"} for hid in ("h1", "h2", "h_off")]
        who_c = U.Ident("carol", "user", frozenset(), "session", "k-carol")
        acc_c = U.Access(projects={"p-carol"}, allowed={"h1", "h2", "h_off"}, hosts={"h1", "h2", "h_off"})
        with mock.patch.object(P.CF, "all_hosts", return_value=all_h), \
                mock.patch.object(P.U, "_read", return_value={"users": um}), \
                mock.patch.object(P.U, "owner_of", side_effect=lambda p, *_: owners.get(p)):
            h1 = mk_on("h1", [{"project": "p-amy", "name": "a1", "gpus": ["h1-G0"]}])
            h2 = mk_on("h2", [{"project": "p-bob", "name": "b1", "gpus": ["h2-G0"]}])
            snap1 = P.tick([h1, h2, h_off], [], t_now, pool_map=pm)
            by_u1 = {r["user"]: r for r in snap1["pools"][0]["user_stats"]}
            self.assertEqual((snap1["pools"][0]["active_w"], by_u1["carol"]["active"], by_u1["carol"]["queued"]), (2.0, False, 1))
            ms1 = P.summary(snap1, who_c, acc=acc_c, pool_map=pm)["pools"][0]["my_stat"]
            self.assertEqual((ms1["queued"], ms1["deserved_active"]), (1, 4.0))
            # 本人在在线主机也有非 stale 排队时：active=True、active_w=3.0、分母不重复加权仍为 4.0
            h2_live = mk_on("h2", [{"project": "p-bob", "name": "b1", "gpus": ["h2-G0"]}],
                            waits=[{"project": "p-carol", "name": "carol_live", "shared": "p12", "root": "/d/c", "queue": "q2.txt", "gpu_n": 1, "pos": {"n": 1}}])
            snap2 = P.tick([h1, h2_live, h_off], [], t_now, pool_map=pm)
            by_u2 = {r["user"]: r for r in snap2["pools"][0]["user_stats"]}
            self.assertEqual((snap2["pools"][0]["active_w"], by_u2["carol"]["active"], by_u2["carol"]["queued"]), (3.0, True, 2))
            ms2 = P.summary(snap2, who_c, acc=acc_c, pool_map=pm)["pools"][0]["my_stat"]
            self.assertEqual((ms2["queued"], ms2["deserved_active"]), (2, 4.0))

    def test_active_matches_gpu_contention_scope_and_legacy_fallback(self):
        """纯 CPU 运行/排队、暂停、依赖阻塞、nofit 均 active=False；0 卡但有未阻塞 GPU 排队 active=True；老快照缺 user_stats 返回 None，缺 active 只认 gpus>0。"""
        t_now = 1795135000.0
        users_l = ("amy", "cpu_r", "cpu_q", "held_u", "dep_u", "nofit_u", "gpu_q")
        um = {u: {"role": "user", "fleet_person": u.upper()} for u in users_l}
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1"],
                     "members": list(users_l), "member_weights": {}, "exclusive": True, "worker_home": "/data/w"}}
        h1 = {
            "id": "h1", "label": "h1", "worker_up": True, "error": None,
            "status": {
                "t": t_now, "shared_pools": ["p1"], "shared_scope": {"p1": None},
                "info": {"gpus": [{"i": 0, "uuid": "G0", "name": "GPU"}]},
                "running": [
                    {"project": "p-amy", "name": "a1", "gpus": ["G0"], "hold": False},
                    {"project": "p-cpu_r", "name": "cr1", "gpus": [], "hold": False},
                ],
                "waiting": [
                    {"project": "p-cpu_q", "name": "cq1", "shared": "p1", "root": "/d/1", "queue": "q.txt", "gpu_n": 0, "pos": {"n": 1}},
                    {"project": "p-held_u", "name": "h1", "shared": "p1", "root": "/d/2", "queue": "q.txt", "gpu_n": 1, "held": "pause"},
                    {"project": "p-dep_u", "name": "d1", "shared": "p1", "root": "/d/3", "queue": "q.txt", "gpu_n": 1, "dep": "wait"},
                    {"project": "p-nofit_u", "name": "nf1", "shared": "p1", "root": "/d/4", "queue": "q.txt", "gpu_n": 8, "code": "nofit_gpu_count"},
                    {"project": "p-gpu_q", "name": "gq1", "shared": "p1", "root": "/d/5", "queue": "q.txt", "gpu_n": 1, "pos": {"n": 2}},
                ],
                "todo": [], "plan": {"lanes": []},
            },
        }
        with mock.patch.object(P.CF, "all_hosts", return_value=[{"id": "h1", "worker_home": "/data/w"}]), \
                mock.patch.object(P.U, "_read", return_value={"users": um}), \
                mock.patch.object(P.U, "owner_of", side_effect=lambda p, *_: p[2:]):
            p = P.tick([h1], [], t_now, pool_map=pm)["pools"][0]
        by_u = {r["user"]: r for r in p["user_stats"]}
        self.assertTrue(by_u["amy"]["active"] and by_u["gpu_q"]["active"])
        for inactive_u in ("cpu_r", "cpu_q", "held_u", "dep_u", "nofit_u"):
            self.assertFalse(by_u[inactive_u]["active"], f"{inactive_u} 不应计入 GPU 竞争活跃态")
        self.assertEqual((p["active_w"], p["contended"]), (2.0, True))
        # 老快照缺 user_stats 返回 None，绝不伪造 0 占用 my_stat
        self.assertIsNone(P._derive_my_stat({"id": "p1", "gpus": 8, "shares": [{"user": "amy", "weight": 1}]}, "amy"))
        # 老快照有 user_stats 但缺 active 字段时保守只认 gpus > 0（不拿可能含 stale 的 queued 判活跃）
        legacy_p = {"id": "p1", "gpus": 12, "active_w": 2.0, "total_w": 3.0,
                    "user_stats": [{"user": "amy", "gpus": 0.0, "running": 0, "queued": 2, "weight": 1}]}
        self.assertEqual(P._derive_my_stat(legacy_p, "amy")["deserved_active"], 4.0)

    def test_member_stats_projection_sorting_and_immutability(self):
        """#1130：_member_stats 白名单脱敏、同分 self 优先、静默成员保留权重、缺字段降级且 summary 不污染原快照。"""
        users = {u: {"role": "user", "fleet_person": u.title()} for u in ("amy", "bob", "carol", "dave")}
        users["unbound"] = {"role": "user"}
        self.enterContext(mock.patch.object(U, "_read", return_value={"users": users}))
        people = U._ProjectPeople({})
        unbound = {"user_stats": [{"user": "unbound", "name": "unbound", "gpus": 3}]}
        self.assertEqual(P._member_stats(unbound, "amy", None, cfg={"members": ["*"]}, people=people), [])
        self.assertIsNone(P._member_stats({"id": "p1"}, "amy", None, cfg={}, people=people))
        self.assertIsNone(P._member_stats({"id": "p1", "user_stats": None}, "amy", None, cfg={}, people=people))
        raw_p = {
            "id": "p1", "host_id": "pool:p1", "label": "池1", "exclusive": True,
            "members": ["amy", "bob", "carol", "dave"], "member_weights": {"amy": 2, "dave": 3},
            "gpus": 8, "free_gpus": 4, "online": 1, "total": 1, "running": 4, "queued": 3,
            "user_stats": [
                {"user": "bob", "name": "Bob", "pk": "k-bob", "gpus": 2.0, "running": 5, "queued": 1, "weight": 1, "deserved": 2.0, "active": True, "admin": False},
                {"user": "amy", "name": "Amy", "pk": "k-amy", "gpus": 2.0, "running": 1, "queued": 1, "weight": 2, "deserved": 4.0, "active": True, "admin": True},
                {"user": "carol", "name": "Carol", "pk": "k-c", "gpus": 0.0, "running": 0, "queued": 2, "weight": 1, "deserved": 2.0, "active": False, "admin": False},
                {"user": "dave", "name": "Dave", "pk": "k-d", "gpus": 0.0, "running": 0, "queued": 0, "weight": 3, "deserved": 3.0, "active": False, "admin": False},
            ],
            "hosts": [], "queue": {"lists": 1, "claims": {}, "backlog": 0, "items": []},
        }
        orig_snapshot = json.loads(json.dumps(raw_p))
        rows = P._member_stats(raw_p, "amy", P._derive_my_stat(raw_p, "amy"), cfg=raw_p, people=people)
        self.assertEqual([r["name"] for r in rows], ["Amy", "Bob", "Carol", "Dave"])
        self.assertEqual([r["weight"] for r in rows], [2, 1, 1, 3])
        self.assertEqual(rows[0]["deserved"], 2.3)
        self.assertTrue(rows[0]["self"])
        self.assertTrue(all(r["other"] and not {"user", "pk", "admin"} & r.keys() for r in rows[1:]))
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1"], "active_hosts": ["h1"],
                     "members": ["amy", "bob", "carol", "dave"], "member_weights": {"amy": 2}, "exclusive": True, "worker_home": "/data/w"}}
        amy = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "ka")
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "kb")
        out_u = P.summary({"pools": [raw_p]}, amy, U.Access(set(), {"h1"}, {"h1"}), pool_map=pm)
        out_a = P.summary({"pools": [raw_p]}, boss, pool_map=pm)
        self.assertEqual(raw_p, orig_snapshot, "summary 不得原地修改原快照")
        self.assertEqual(len(out_a["pools"][0]["user_stats"]), 4)
        self.assertEqual(out_u["pools"][0]["user_stats"], rows)

    def test_member_stats_deserved_parity_and_reprojection_idempotency(self):
        """#1130 审计回归：本人行 deserved 唯一消费 my_stat.deserved_all（非整数权重/老行缺 deserved 零漂移）；预脱敏快照同查看者幂等、跨查看者零泄露。"""
        from tests.fixtures import add_account
        add_account("amy", "user", person="Amy")
        add_account("dave", "user", person="Dave")
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1"], "active_hosts": ["h1"],
                     "members": ["*"], "member_weights": {}, "exclusive": True, "worker_home": "/data/w"}}
        amy = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "ka")
        bob = U.Ident("bob", "user", frozenset({"read", "project"}), "session", "kb")
        acc = U.Access(set(), {"h1"}, {"h1"})
        # 1. 非整数权重（0.1 vs 0.7，2 卡）与老行缺 deserved：self 行与 my_stat.deserved_all 严格同值
        p_frac = {
            "id": "p1", "host_id": "pool:p1", "label": "池1", "exclusive": True, "gpus": 2, "free_gpus": 1,
            "online": 1, "total": 1, "running": 1, "queued": 0, "total_w": 0.8, "active_w": 0.8, "hosts": [],
            "user_stats": [
                {"user": "amy", "name": "Amy", "gpus": 0.0, "running": 0, "queued": 0, "weight": 0.1, "deserved": 0.2, "active": True},
                {"user": "bob", "name": "Bob", "gpus": 1.0, "running": 1, "queued": 0, "weight": 0.7, "deserved": 1.8, "active": True},
            ],
        }
        p_nod = {
            "id": "p1", "host_id": "pool:p1", "label": "池1", "exclusive": True, "gpus": 8, "free_gpus": 8,
            "online": 1, "total": 1, "running": 0, "queued": 0, "hosts": [],
            "user_stats": [
                {"user": "amy", "name": "Amy", "gpus": 0.0, "running": 0, "queued": 0, "weight": 1},
                {"user": "bob", "name": "Bob", "gpus": 0.0, "running": 0, "queued": 0, "weight": 1},
            ],
        }
        for raw_p in (p_frac, p_nod):
            out = P.summary({"pools": [raw_p]}, amy, acc, pool_map=pm)["pools"][0]
            self_row = next(r for r in out["user_stats"] if r.get("self"))
            self.assertEqual(self_row["deserved"], out["my_stat"]["deserved_all"])
        # 2. * 全员池（amy 未在原表 + 1 静默他人）二次投影：同查看者严格幂等，跨查看者绝不泄露 amy 与 my_stat
        raw_wild = {
            "id": "p1", "host_id": "pool:p1", "label": "池1", "exclusive": True, "gpus": 10, "free_gpus": 8,
            "online": 1, "total": 1, "running": 1, "queued": 0, "total_w": 4.0, "active_w": 2.0, "hosts": [],
            "user_stats": [
                {"user": "carol", "name": "Carol", "gpus": 2.0, "running": 1, "queued": 0, "weight": 2, "deserved": 5.0, "active": True},
                {"user": "dave", "name": "Dave", "gpus": 0.0, "running": 0, "queued": 0, "weight": 2, "deserved": 5.0, "active": False},
            ],
        }
        out1 = P.summary({"pools": [raw_wild]}, amy, acc, pool_map=pm)
        out2 = P.summary(out1, amy, acc, pool_map=pm)
        self.assertEqual(out2, out1)
        self.assertEqual(len(out2["pools"][0]["user_stats"]), 3)
        out_cross = P.summary(out1, bob, acc, pool_map=pm)["pools"][0]
        self.assertNotIn("my_stat", out_cross)
        self.assertNotIn("user_stats", out_cross)
        for secret in ("amy", "Amy", "carol", "Carol", "dave", "Dave"):
            self.assertNotIn(secret, json.dumps(out_cross, ensure_ascii=False))

    def test_fair_ranks_and_pool_clarity_metrics_upstream(self):
        """#1151：fair_ranks 同分并列；经 overview._host_entry 上游构造跑 pool.tick 验证卡型、room.gpus 拼卡剩显存、满载最早空卡与 24h 利用率。"""
        from labmon import overview as O
        from labmon.worker.pure import fair_ranks
        self.assertEqual(fair_ranks({"a": (1.0, 1.0)}), {})
        self.assertEqual(fair_ranks({"a": (4.0, 2.0), "b": (2.0, 1.0), "c": (5.0, 1.0)}), {"a": 1, "b": 1, "c": 3})
        t_now = 1795140000.0
        um = {"amy": {"role": "user", "fleet_person": "Amy"}, "bob": {"role": "user", "fleet_person": "Bob"}}
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1"],
                     "members": ["amy", "bob"], "member_weights": {"amy": 2}, "exclusive": True, "worker_home": "/data/w"}}
        hcfg = {"id": "h1", "label": "H1", "ssh": "root@192.0.2.10", "worker_home": "/data/w", "share": "pool"}
        st = {
            "t": t_now, "shared_pools": ["p1"], "shared_scope": {"p1": None},
            "info": {"gpus": [
                {"i": 0, "uuid": "G0", "name": "NVIDIA RTX A6000", "used": 16384, "total": 49140},
                {"i": 1, "uuid": "G1", "name": "NVIDIA RTX A6000", "used": 40000, "total": 49140},
            ]},
            "room": {"gpus": {"G0": 32756.9, "G1": 9140.0}},
            "running": [
                {"project": "p-amy", "name": "a_s1", "gpus": ["G0"], "hold": False, "prog": {"eta_ts": t_now + 600}},
                {"project": "p-bob", "name": "b_s2", "gpus": ["G0"], "hold": False, "prog": {"eta_ts": t_now + 1800}},
                {"project": "p-amy", "name": "a_ex", "gpus": ["G1"], "excl": "gpu", "hold": False, "prog": {"eta_ts": t_now + 900.2}},
            ],
            "waiting": [], "todo": [], "plan": {"lanes": []},
            "share": {"pool": "p1", "half_life_h": 24.0, "wait_cap_min": 30.0, "contended": True,
                      "use": {"p-amy": 12.0, "p-bob": 8.0}, "cuse": {"p-amy": 12.0, "p-bob": 8.0}, "weight": {}},
        }
        with tempfile.TemporaryDirectory() as td:
            e1 = O._host_entry(hcfg, {"status": st, "worker_alive": True}, None, False, None, Path(td), t_now, pool_map=pm)
            e1["worker_up"] = True
            st["gpu_busy"] = {"G0": {"m10": 2, "alloc10": 100}, "G1": {"m10": 4, "alloc10": 100}}
            for t in range(int(t_now) - 7200, int(t_now) + 1, 600):
                rows = O._series(hcfg, st, t)
            e1["busy"] = O.gpu_busy(st, rows)
            owners = {"p-amy": "amy", "p-bob": "bob"}
            with mock.patch.object(P.CF, "all_hosts", return_value=[hcfg]), \
                    mock.patch.object(P.U, "_read", return_value={"users": um}), \
                    mock.patch.object(P.U, "owner_of", side_effect=lambda p, *_: owners.get(p)):
                p = P.tick([e1], [], t_now, pool_map=pm)["pools"][0]
            self.assertEqual(p["gpu_models"], [{"name": "NVIDIA RTX A6000", "total_mb": 49140, "count": 2}])
            self.assertEqual(p["max_card_free_mb"], 32756, "优先采用 worker room.gpus 向下取整并排除独占卡 G1")
            self.assertEqual(p["next_free_ts"], int(t_now + 901), "next_free_ts 向上取整严格晚于 t_now")
            self.assertEqual((p["util_24h"], p["util_24h_cov"]), (3.0, 7200))
            amy = U.Ident("amy", "user", frozenset({"read"}), "session", "a")
            member = P.summary({"pools": [p]}, amy, U.Access(set(), {"h1"}, {"h1"}), pool_map=pm)["pools"][0]
            for view in (p, member):
                self.assertEqual((view["alloc_24h"], view["alloc_24h_cov"]), (100.0, 7200))
            by_u = {r["user"]: r for r in p["user_stats"]}
            self.assertEqual((p["crank_n"], by_u["amy"]["crank"], by_u["bob"]["crank"]), (2, 1, 2))
            e1["busy"] = O.gpu_busy(st, rows[-2:])
            st["running"][2].pop("prog")
            st["running"][0].pop("prog")
            with mock.patch.object(P.CF, "all_hosts", return_value=[hcfg]), \
                    mock.patch.object(P.U, "_read", return_value={"users": um}), \
                    mock.patch.object(P.U, "owner_of", side_effect=lambda p, *_: owners.get(p)):
                p2 = P.tick([e1], [], t_now, pool_map=pm)["pools"][0]
            self.assertEqual((p2["alloc_24h"], p2["alloc_24h_cov"]), (None, 0))
            self.assertIsNone(p2["util_24h"])
            self.assertIsNone(p2["next_free_ts"])

    def test_pool_alloc_coverage_and_scope(self):
        views = [{"id": "a", "online": True}, {"id": "b", "online": False},
                 {"id": "c", "online": True, "returned": True}]
        cards = [{"i": 0}, {"i": 1}, {"i": 2}, {"i": 3, "backend": "mps"}]
        busy = [{"i": i, "alloc_d1": value, "alloc_d1cov": cov}
                for i, value, cov in [(0, 0, 3600), (1, 75, 7200), (2, 100, 3599), (3, 100, 7200)]]
        hosts = {"a": {"status": {"info": {"gpus": cards}}, "busy": busy}}
        for hid in ("b", "c"):
            hosts[hid] = {"status": {"info": {"gpus": cards}}, "busy": busy[:1]}
        self.assertEqual(P._pool_util_24h({"hosts": list(hosts)}, hosts, views, "alloc_d1"), (37.5, 3600))

    def test_pool_clarity_audit_edge_cases(self):
        """#1151 审计边界：strict_scope 防跨池 share；room.gpus=0 与 MPS 互斥；异清单同名不借 ETA；busy 缺索引不重复取样、0 卡返回 None。"""
        t_now = 1795140500.0
        # 1. room.gpus=0 不回退物理余量；MPS 已占卡返回 None
        st_zero = {"info": {"gpus": [{"i": 0, "uuid": "G0", "total": 49140, "used": 2048}]},
                   "running": [{"project": "p1", "gpus": ["G0"], "hold": False}], "room": {"gpus": {"G0": 0}}}
        self.assertEqual(P._card_sched_free_mb(st_zero), 0)
        st_mps = {"info": {"gpus": [{"i": 0, "uuid": "M0", "total": 49140, "used": 2048, "backend": "mps"}]},
                  "running": [{"project": "p1", "gpus": ["M0"], "hold": False}], "room": {"gpus": {"M0": 40000}}}
        self.assertIsNone(P._card_sched_free_mb(st_mps))
        # 2. 同项目异清单同名任务不借 ETA；极近未来 0.3s 向上取整严格 > t_now
        st_eta = {
            "info": {"gpus": [{"i": 0, "uuid": "G0", "total": 24000, "used": 1000}]},
            "running": [{"project": "p1", "root": "/r1", "queue": "q1.txt", "name": "train", "gpus": ["G0"], "hold": False}],
            "plan": {"lanes": [{"project": "p1", "root": "/r2", "queue": "q2.txt", "jobs": [{"name": "train", "run": True, "t1": t_now + 300}]}]},
        }
        self.assertIsNone(P._job_eta_ts(st_eta["running"][0], st_eta, t_now))
        st_eta["plan"] = {"lanes": []}
        st_eta["running"][0]["prog"] = {"eta_ts": t_now + 0.3}
        hv = [{"id": "h1", "online": True, "returned": False, "drain": False}]
        self.assertEqual(P._pool_next_free_ts({"hosts": ["h1"]}, {"h1": {"status": st_eta}}, hv, t_now), int(t_now) + 1)
        # 3. busy 缺 i=0 时不回退位置重复取样；0 卡返回 (None, 0)
        e_gap = {"status": {"info": {"gpus": [{"i": 0}, {"i": 1}, {"i": 2}]}},
                 "busy": [{"i": 1, "d1": 90.0, "d1cov": 7200}, {"i": 2, "d1": 10.0, "d1cov": 7200}]}
        self.assertEqual(P._pool_util_24h({"hosts": ["h1"]}, {"h1": e_gap}, hv), (50.0, 7200))
        e_nogpu = {"status": {"info": {"gpus": []}}, "busy": [{"i": 0, "d1": 50.0, "d1cov": 7200}]}
        self.assertEqual(P._pool_util_24h({"hosts": ["h1"]}, {"h1": e_nogpu}, hv), (None, 0))
        # 4. strict_scope：主机属池 p1 但 worker 报 share.pool="q" 或缺 pool，不采纳异池份额、不伪造 #1
        um = {"amy": {"role": "user", "fleet_person": "Amy"}, "bob": {"role": "user", "fleet_person": "Bob"}}
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1"],
                     "members": ["amy", "bob"], "member_weights": {}, "exclusive": True, "worker_home": "/data/w"}}
        hcfg = {"id": "h1", "label": "H1", "ssh": "root@192.0.2.10", "worker_home": "/data/w", "share": "pool"}
        st_wrong = {"t": t_now, "info": {"gpus": [{"i": 0, "uuid": "G0", "total": 24000, "used": 0}]},
                    "running": [], "waiting": [], "todo": [], "plan": {"lanes": []},
                    "share": {"pool": "q", "half_life_h": 16.0, "contended": True, "cuse": {"p-amy": 3.0, "p-bob": 1.0}}}
        st_nopool = {**st_wrong, "share": {"half_life_h": 16.0, "contended": True, "cuse": {"p-amy": 3.0, "p-bob": 1.0}}}
        with mock.patch.object(P.CF, "all_hosts", return_value=[hcfg]), \
                mock.patch.object(P.U, "_read", return_value={"users": um}), \
                mock.patch.object(P.U, "owner_of", side_effect=lambda p, *_: {"p-amy": "amy", "p-bob": "bob"}.get(p)):
            for bad_st in (st_wrong, st_nopool):
                p_bad = P.tick([{"id": "h1", "label": "H1", "worker_up": True, "status": bad_st}], [], t_now, pool_map=pm)["pools"][0]
                self.assertEqual((p_bad["crank_n"], p_bad["hl_h"]), (0, None))
                self.assertTrue(all(r.get("crank") is None and "puse" not in r for r in p_bad["user_stats"]))

    def test_pool_sched_parity_r2_audit_counterexamples(self):
        """#1151 R2 红队反例回归：离线等待、异清单同名 GPU/CPU、live contended、NaN 污染、权重兜底、未绑定双主体与 ETA 严格身份。"""
        import math
        from labmon import fleet as F, overview as O
        t_now = 1795141500.0
        um = {"admin": {"role": "admin"}, "amy": {"role": "user", "fleet_person": "Amy"}, "bob": {"role": "user", "fleet_person": "Bob"}}
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1", "h2"],
                     "members": ["amy", "bob"], "member_weights": {}, "exclusive": True, "worker_home": "/data/w"}}
        h1_c = {"id": "h1", "label": "H1", "ssh": "root@192.0.2.21", "worker_home": "/data/w", "share": "pool"}
        h2_c = {"id": "h2", "label": "H2", "ssh": "root@192.0.2.22", "worker_home": "/data/w", "share": "pool"}
        st1 = {"t": t_now, "shared_pools": ["p1"], "shared_scope": {"p1": None}, "todo": [],
               "info": {"gpus": [{"i": 0, "uuid": "G0", "total": 24000, "used": 1000}]},
               "running": [{"project": "p-amy", "name": "a1", "gpus": ["G0"], "hold": False}],
               "waiting": [{"project": "p-bob", "root": "/r1", "queue": "q1.txt", "name": "w", "gpu_n": 0, "pos": {"n": 1}}],
               "plan": {"lanes": [{"project": "p-bob", "root": "/r2", "queue": "q2.txt", "jobs": [{"name": "w", "run": False, "gpu_n": 1}]}]},
               "share": {"pool": "p1", "half_life_h": 24.0, "wait_cap_min": 30.0, "contended": False,
                         "person_weight": {}, "use": {"p-amy": 2.0, "p-bob": 0.0}, "cuse": {"p-amy": 2.0, "p-bob": 0.0}, "weight": {}}}
        st2 = {"t": t_now - 900, "info": {"gpus": [{"i": 0, "uuid": "G2", "total": 24000, "used": 0}]},
               "running": [], "waiting": [{"project": "p-old", "name": "stale_g", "gpu_n": 1, "pos": {"n": 1}}], "todo": [], "plan": {"lanes": []},
               "share": {"pool": "p1", "half_life_h": 24.0, "wait_cap_min": 30.0, "contended": True,
                         "use": {"p-amy": 9.0, "p-bob": 1.0}, "cuse": {"p-amy": 9.0, "p-bob": 1.0}, "weight": {}}}
        e1 = {"id": "h1", "label": "H1", "worker_up": True, "error": None, "status": st1}
        e2 = {"id": "h2", "label": "H2", "worker_up": False, "error": "down", "status": st2}
        owners = {"p-amy": "amy", "p-bob": "bob", "p-adm": "admin", "p-old": None}
        with mock.patch.object(P.CF, "all_hosts", return_value=[h1_c, h2_c]), mock.patch.object(P.U, "_read", return_value={"users": um}), \
                mock.patch.object(P.U, "owner_of", side_effect=lambda p, *_: owners.get(p)), mock.patch.object(O.DB, "query_usage", return_value=[]):
            p_off = P.tick([e2], [], t_now, pool_map=pm)["pools"][0]
            self.assertEqual((p_off["contended"], p_off["crank_n"]), (False, 0))
            self.assertIsNone(O.sched_view([e2], [{"id": "p-amy"}, {"id": "p-bob"}], t_now, sw={"weight": {}}, pool_map=pm, fcfg=None))
            p_res = P.tick([e1, e2], [], t_now, pool_map=pm)["pools"][0]
            sc_res = O.sched_view([e1, e2], [{"id": "p-amy"}, {"id": "p-bob"}, {"id": "p-old"}], t_now, sw={"weight": {}}, pool_map=pm, fcfg=None)
            self.assertEqual((p_res["contended"], sc_res["contended"], p_res["crank_n"], sc_res["crank_n"]), (True, True, 2, 2))
            st1["share"]["cuse"] = {"p-amy": float("nan"), "p-bob": 3.0}
            sc_nan = O.sched_view([e1], [{"id": "p-amy"}, {"id": "p-bob"}], t_now, sw={"weight": {}}, pool_map=pm, fcfg=None)
            self.assertTrue(math.isfinite(sc_nan["cuse_sum"]) and sc_nan["crank_n"] == 0)
            st1["plan"], st1["running"] = {"lanes": []}, [{"project": "p-old", "name": "old1", "gpus": ["G0"], "hold": False}]
            pm["p1"]["member_weights"] = {"admin": 2}
            st1["share"]["cuse"] = st1["share"]["use"] = {"p-adm": 1.0, "p-old": 4.0, "p-amy": 3.0}
            p_dual = P.tick([e1], [], t_now, pool_map=pm)["pools"][0]
            sc_dual = O.sched_view([e1], [{"id": "p-adm"}, {"id": "p-old"}, {"id": "p-amy"}], t_now, sw={"weight": {}}, pool_map=pm, fcfg=None)
            by_pk = {r["pk"]: r for r in p_dual["user_stats"]}
            leg_pk, adm_pk = F.share_key(F.ADMIN_PERSON), F.share_key("账号 admin")
            self.assertEqual((by_pk[leg_pk]["gpus"], by_pk[leg_pk]["running"], by_pk[adm_pk]["gpus"]), (1.0, 1, 0.0))
            self.assertEqual({r["pk"]: r["crank"] for r in p_dual["user_stats"] if r.get("crank")},
                             {r["pk"]: r["crank"] for r in sc_dual["projects"] if r.get("crank")})
            pm["p1"]["member_weights"] = {}
            pk_amy, pk_bob = F.share_key("Amy"), F.share_key("Bob")
            st1["share"]["person_weight"], st1["share"]["cuse"] = {pk_amy: 2}, {"p-amy": 1.5, "p-bob": 1.0}
            p_fb = P.tick([e1], [], t_now, pool_map=pm)["pools"][0]
            self.assertEqual({r["pk"]: (r["weight"], r["crank"]) for r in p_fb["user_stats"] if r["pk"] in (pk_amy, pk_bob)},
                             {pk_amy: (2, 1), pk_bob: (1, 2)})

    def test_job_eta_strict_identity_r2(self):
        """#1151 R2/R3：exact plan 压过歧义 prog；另一车道 t1=None 时仍识别歧义 prog 并回退本任务 est_min；异项目 dur 与 root 冲突均拒绝。"""
        t_now = 1795141500.0
        st_e = {
            "running": [
                {"project": "pa", "root": "/r1", "queue": "q1", "name": "j", "t0": t_now - 30, "est_min": 10, "prog": {"eta_ts": t_now + 60}},
                {"project": "pa", "root": "/r2", "queue": "q2", "name": "j", "prog": {"eta_ts": t_now + 60}},
            ],
            "plan": {"lanes": [
                {"project": "pa", "root": "/r1", "queue": "q1", "jobs": [{"name": "j", "run": True, "t1": None}]},
                {"project": "pa", "root": "/r2", "queue": "q2", "jobs": [{"name": "j", "run": True, "t1": t_now + 60}]},
            ]},
            "queues": [{"project": "pb", "root": "/r3", "jobs": "q3", "dur": {"j": {"min": 5}}}],
        }
        self.assertEqual(P._job_eta_ts(st_e["running"][0], st_e, t_now), t_now + 570)
        self.assertEqual(P._job_eta_ts(st_e["running"][1], st_e, t_now), t_now + 60)
        self.assertIsNone(P._job_eta_ts({"project": "pa", "root": "/r3", "queue": "q3", "name": "j", "t0": t_now - 10}, st_e, t_now))
        self.assertIsNone(P._job_eta_ts({"project": "pa", "root": "/wrong", "name": "j"}, st_e, t_now))

    def test_single_pool_sched_parity_archived_cpu_and_unbound_admin(self):
        """#1151 P1-2 一致性：已归档历史竞争者、纯 CPU 排队、未绑定单管理员 + 无主历史项目三场景下 pool.tick 与 overview.sched_view 严格同顺位。"""
        from labmon import overview as O
        t_now = 1795141200.0
        um = {"admin": {"role": "admin"}, "amy": {"role": "user", "fleet_person": "Amy"},
              "bob": {"role": "user", "fleet_person": "Bob"}, "carol": {"role": "user", "fleet_person": "Carol"}}
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1"],
                     "members": ["amy", "bob", "carol"], "member_weights": {"admin": 2}, "exclusive": True, "worker_home": "/data/w"}}
        hcfg = {"id": "h1", "label": "H1", "ssh": "root@192.0.2.13", "worker_home": "/data/w", "share": "pool"}
        # p-old 无主（归管理员权重 2，cuse=4 -> 分数 2.0）；p-arch 归 bob 已归档（cuse=1 -> 分数 1.0）；p-amy 归 amy（cuse=3 -> 分数 3.0）；
        # p-carol 归 carol 仅纯 CPU 排队（gpu_n=0，不得计入 GPU 竞争者）
        st = {
            "t": t_now, "shared_pools": ["p1"], "shared_scope": {"p1": None},
            "info": {"gpus": [{"i": 0, "uuid": "G0", "name": "GPU", "used": 1000, "total": 24000}]},
            "running": [],
            "waiting": [{"project": "p-carol", "name": "cpu_only", "gpu_n": 0, "pos": {"n": 1}}],
            "todo": [], "plan": {"lanes": [{"project": "p-carol", "jobs": [{"name": "cpu_only", "run": False, "gpu_n": 0}]}]},
            "share": {"pool": "p1", "half_life_h": 24.0, "wait_cap_min": 30.0, "contended": True,
                      "use": {"p-amy": 3.0, "p-old": 4.0, "p-arch": 1.0},
                      "cuse": {"p-amy": 3.0, "p-old": 4.0, "p-arch": 1.0}, "weight": {}},
        }
        owners = {"p-amy": "amy", "p-arch": "bob", "p-carol": "carol", "p-old": None}
        with tempfile.TemporaryDirectory() as td:
            e1 = O._host_entry(hcfg, {"status": st, "worker_alive": True}, None, False, None, Path(td), t_now, pool_map=pm)
            e1["worker_up"] = True
            with mock.patch.object(P.CF, "all_hosts", return_value=[hcfg]), \
                    mock.patch.object(P.U, "_read", return_value={"users": um}), \
                    mock.patch.object(P.U, "owner_of", side_effect=lambda p, *_: owners.get(p)), \
                    mock.patch.object(O.DB, "query_usage", return_value=[]):
                p_out = P.tick([e1], [], t_now, pool_map=pm)["pools"][0]
                sc_out = O.sched_view([e1], [{"id": "p-amy"}, {"id": "p-old"}, {"id": "p-carol"}], t_now,
                                      sw={"weight": {}, "focus": {}, "pause": {}}, pool_map=pm, fcfg=None)
        p_by_u = {r["user"]: (r["puse"], r["crank"]) for r in p_out["user_stats"]}
        s_by_id = {r["id"]: (r["puse"], r["crank"], r["gpu_active"]) for r in sc_out["projects"]}
        self.assertEqual((p_out["crank_n"], sc_out["crank_n"]), (3, 3), "归档 bob 纳入排名，纯 CPU carol 排除")
        self.assertEqual(p_by_u["bob"], (1.0, 1))
        self.assertEqual((p_by_u["admin"], s_by_id["p-old"][:2]), ((4.0, 2), (4.0, 2)))
        self.assertEqual((p_by_u["amy"], s_by_id["p-amy"][:2]), ((3.0, 3), (3.0, 3)))
        self.assertEqual((p_by_u["carol"][1], s_by_id["p-carol"][1], s_by_id["p-carol"][2]), (None, None, False))

    def test_multi_pool_independent_crank_and_single_pool_sched_parity(self):
        """#1151：单池 pool.tick 与 overview.sched_view 顺位完全一致；多池按各自 share.cuse 与权重独立排名互不串池。"""
        from labmon import overview as O
        t_now = 1795141000.0
        um = {"amy": {"role": "user", "fleet_person": "Amy"}, "bob": {"role": "user", "fleet_person": "Bob"}}
        pm = {
            "pa": {"id": "pa", "host_id": "pool:pa", "label": "池A", "hosts": ["ha"],
                   "members": ["amy", "bob"], "member_weights": {"amy": 2}, "exclusive": True, "worker_home": "/data/wa"},
            "pb": {"id": "pb", "host_id": "pool:pb", "label": "池B", "hosts": ["hb"],
                   "members": ["amy", "bob"], "member_weights": {}, "exclusive": True, "worker_home": "/data/wb"},
        }
        ha_cfg = {"id": "ha", "label": "HA", "ssh": "root@192.0.2.11", "worker_home": "/data/wa", "share": "pool"}
        hb_cfg = {"id": "hb", "label": "HB", "ssh": "root@192.0.2.12", "worker_home": "/data/wb", "share": "pool"}
        st_a = {"t": t_now, "shared_pools": ["pa"], "shared_scope": {"pa": None},
                "info": {"gpus": [{"i": 0, "uuid": "GA0", "name": "GPU", "used": 1000, "total": 24000}]},
                "running": [], "waiting": [], "todo": [], "plan": {"lanes": []},
                "share": {"pool": "pa", "half_life_h": 24.0, "wait_cap_min": 30.0, "contended": True,
                          "use": {"p-amy": 10.0, "p-bob": 8.0}, "cuse": {"p-amy": 10.0, "p-bob": 8.0}, "weight": {}}}
        st_b = {"t": t_now, "shared_pools": ["pb"], "shared_scope": {"pb": None},
                "info": {"gpus": [{"i": 0, "uuid": "GB0", "name": "GPU", "used": 1000, "total": 24000}]},
                "running": [], "waiting": [], "todo": [], "plan": {"lanes": []},
                "share": {"pool": "pb", "half_life_h": 24.0, "wait_cap_min": 30.0, "contended": True,
                          "use": {"p-amy": 20.0, "p-bob": 2.0}, "cuse": {"p-amy": 20.0, "p-bob": 2.0}, "weight": {}}}
        with tempfile.TemporaryDirectory() as td:
            ea = O._host_entry(ha_cfg, {"status": st_a, "worker_alive": True}, None, False, None, Path(td), t_now, pool_map=pm)
            eb = O._host_entry(hb_cfg, {"status": st_b, "worker_alive": True}, None, False, None, Path(td), t_now, pool_map=pm)
            ea["worker_up"] = eb["worker_up"] = True
            owners = {"p-amy": "amy", "p-bob": "bob"}
            with mock.patch.object(P.CF, "all_hosts", return_value=[ha_cfg, hb_cfg]), \
                    mock.patch.object(P.U, "_read", return_value={"users": um}), \
                    mock.patch.object(P.U, "owner_of", side_effect=lambda p, *_: owners.get(p)), \
                    mock.patch.object(O.DB, "query_usage", return_value=[]):
                res_multi = P.tick([ea, eb], [], t_now, pool_map=pm)
                pm_a = {"pa": pm["pa"]}
                res_one = P.tick([ea], [], t_now, pool_map=pm_a)["pools"][0]
                sc_one = O.sched_view([ea], [{"id": "p-amy"}, {"id": "p-bob"}], t_now, sw={"weight": {}, "focus": {}, "pause": {}},
                                      people={"p-amy": "Amy", "p-bob": "Bob"}, pool_map=pm_a, fcfg=None)
        by_pid = {x["id"]: {r["user"]: r["crank"] for r in x["user_stats"]} for x in res_multi["pools"]}
        self.assertEqual(by_pid["pa"], {"amy": 1, "bob": 2}, "池 A: amy 10/2=5 < bob 8/1=8")
        self.assertEqual(by_pid["pb"], {"amy": 2, "bob": 1}, "池 B: bob 2/1=2 < amy 20/1=20")
        sc_ranks = {r["id"]: r["crank"] for r in sc_one["projects"]}
        one_ranks = {r["user"]: r["crank"] for r in res_one["user_stats"]}
        self.assertEqual((sc_one["crank_n"], sc_ranks["p-amy"], sc_ranks["p-bob"]),
                         (res_one["crank_n"], one_ranks["amy"], one_ranks["bob"]))

    def test_card_sched_free_mb_reclaims_stoppable_keepalive_only(self):
        """#1151 P2 回归：单卡可用余量复用 worker.keepalive.ka_reclaim_vram 加回可停保活显存并封顶，拒绝加回不可控/卡住/外部显存。"""
        from labmon.worker.fit import fit_snapshot
        # 1. 可停保活：room.gpus=1000 + 可回收保活 22000 = 23000，与 fit_snapshot 严格同口径
        st_ok = {
            "info": {"gpus": [{"i": 0, "uuid": "G0", "total": 49140, "used": 23000, "free": 26140}]},
            "keepalive": {"ctl": True, "stuck": None},
            "gpu_procs": [{"uuid": "G0", "owner": "keepalive", "mb": 22000.0}],
            "room": {"gpus": {"G0": 1000.0}},
            "running": [], "external": [],
        }
        self.assertEqual(P._card_sched_free_mb(st_ok), 23000)
        self.assertEqual(P._card_sched_free_mb(st_ok), int(fit_snapshot(st_ok)["cards"][0]["free"]))
        # 2. keepalive.ctl=False（不可停保活）：有 room.gpus 时不加回，无 room.gpus 降级时保守扣减
        st_noctl = {**st_ok, "keepalive": {"ctl": False, "stuck": None}}
        self.assertEqual(P._card_sched_free_mb(st_noctl), 1000)
        st_noctl_noroom = {**st_noctl, "room": {}}
        self.assertEqual(P._card_sched_free_mb(st_noctl_noroom), 49140 - 22000)
        # 3. 多卡局部卡住：卡 0 stuck 不加回且跳过，卡 1 未卡住正常加回
        st_multi = {
            "info": {"gpus": [
                {"i": 0, "uuid": "G0", "total": 49140, "used": 24000, "free": 25140},
                {"i": 1, "uuid": "G1", "total": 49140, "used": 22000, "free": 27140},
            ]},
            "keepalive": {"ctl": True, "stuck": {"t0": 1, "n": 2, "why": "busy", "gpus": [0]}},
            "gpu_procs": [
                {"uuid": "G0", "owner": "keepalive", "mb": 20000.0},
                {"uuid": "G1", "owner": "keepalive", "mb": 18000.0},
            ],
            "room": {"gpus": {"G0": 5000.0, "G1": 3000.0}},
            "running": [], "external": [],
        }
        self.assertEqual(P._card_sched_free_mb(st_multi), 21000)
        # 4. 采样错拍超总显存 / vram_cap 封顶：不超过 min(total - keep - unacct, vram_cap)
        st_cap = {
            "info": {"gpus": [{"i": 0, "uuid": "G0", "total": 24576, "unacct_mb": 1024}]},
            "keepalive": {"ctl": True, "stuck": None},
            "gpu_procs": [{"uuid": "G0", "owner": "keepalive", "mb": 12000.0}],
            "room": {"gpus": {"G0": 18000.0}, "keep": {"G0": 2048.0}},
            "running": [], "external": [],
        }
        self.assertEqual(P._card_sched_free_mb(st_cap), 24576 - 2048 - 1024)
        st_vcap = {**st_cap, "room": {"gpus": {"G0": 2000.0}, "vram_cap": {"G0": 16384.0}}}
        st_vcap["gpu_procs"] = [{"uuid": "G0", "owner": "keepalive", "mb": 20000.0}]
        self.assertEqual(P._card_sched_free_mb(st_vcap), 16384)
        # 5. 外部进程 owner="other" 绝不加回，且卡不可调度返回 None
        st_ext = {**st_ok, "gpu_procs": [{"uuid": "G0", "owner": "other", "mb": 22000.0}]}
        self.assertIsNone(P._card_sched_free_mb(st_ext))

    def test_pool_shareable_reclaims_keepalive_and_drain_includes_shared_backlog(self):
        """#1238：后端权威统计在跑可拼卡（复用可回收保活显存）与全池推演清队参考（含共享积压、跳过 prep）。"""
        import labmon.overview as O
        t_now = 1795140600.0
        um = {"amy": {"role": "user", "fleet_person": "Amy"}, "bob": {"role": "user", "fleet_person": "Bob"}}
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1"],
                     "members": ["amy", "bob"], "member_weights": {}, "exclusive": True, "worker_home": "/data/w"}}
        hcfg = {"id": "h1", "label": "H1", "ssh": "root@192.0.2.11", "worker_home": "/data/w", "share": "pool"}
        st = {
            "t": t_now, "shared_pools": ["p1"], "shared_scope": {"p1": None},
            "info": {"gpus": [
                {"i": 0, "uuid": "G0", "name": "A6000", "used": 26000, "total": 49140},
                {"i": 1, "uuid": "G1", "name": "A6000", "used": 40000, "total": 49140},
                {"i": 2, "uuid": "G2", "name": "A6000", "used": 10000, "total": 49140},
                {"i": 3, "uuid": "G3", "name": "A6000", "used": 47000, "total": 49140},
            ]},
            "keepalive": {"ctl": True, "stuck": None},
            "gpu_procs": [{"uuid": "G0", "owner": "keepalive", "mb": 22000.0}],
            "room": {"gpus": {"G0": 1000.0, "G1": 8192.0, "G2": 30000.0, "G3": 2048.0}},
            "running": [
                {"project": "p-bob", "name": "b_run0", "gpus": ["G0"], "hold": False, "prog": {"eta_ts": t_now + 1800}},
                {"project": "p-bob", "name": "b_run1", "gpus": ["G1"], "hold": False, "prog": {"eta_ts": t_now + 1800}},
                {"project": "p-bob", "name": "b_excl", "gpus": ["G2"], "excl": "gpu", "hold": False, "prog": {"eta_ts": t_now + 1800}},
                {"project": "p-bob", "name": "b_tight", "gpus": ["G3"], "hold": False, "prog": {"eta_ts": t_now + 1800}},
            ],
            "waiting": [], "todo": [],
            "plan": {"t": t_now, "lanes": [
                {"project": "p-bob", "root": "/r", "queue": "q.txt", "shared": "p1", "fc": True, "jobs": [
                    {"name": "b_run0", "run": True, "t0": t_now - 300, "t1": t_now + 1800, "gpus": [0]},
                    {"name": "b_wait6h", "run": False, "t0": t_now + 1800, "t1": t_now + 6 * 3600, "host": "h1", "gpus": [0]},
                ]},
                {"project": "p-amy", "root": "/a", "queue": "qa.txt", "prep": True, "jobs": [
                    {"name": "a_prep", "run": True, "t0": t_now - 60, "t1": t_now + 99 * 3600, "gpus": [1]},
                ]},
            ]},
        }
        with tempfile.TemporaryDirectory() as td:
            e1 = O._host_entry(hcfg, {"status": st, "worker_alive": True}, None, False, None, Path(td), t_now, pool_map=pm)
            e1["worker_up"] = True
            owners = {"p-amy": "amy", "p-bob": "bob"}
            with mock.patch.object(P.CF, "all_hosts", return_value=[hcfg]), \
                    mock.patch.object(P.U, "_read", return_value={"users": um}), \
                    mock.patch.object(P.U, "owner_of", side_effect=lambda p, *_: owners.get(p)):
                p = P.tick([e1], [], t_now, pool_map=pm)["pools"][0]
            self.assertEqual((p["shareable_cards"], p["shareable_max_free_mb"], p["max_card_free_mb"]), (2, 23000, 23000))
            self.assertEqual((p["drain_ts"], p["drain_prep"]), (int(t_now + 6 * 3600), True))
            # 空闲卡不计入 shareable_cards
            st_idle = {**st, "running": [], "gpu_procs": [], "room": {"gpus": {"G0": 49140.0}}, "plan": {"lanes": []}}
            st_idle["info"] = {"gpus": [{"i": 0, "uuid": "G0", "used": 0, "total": 49140}]}
            e2 = O._host_entry(hcfg, {"status": st_idle, "worker_alive": True}, None, False, None, Path(td), t_now, pool_map=pm)
            e2["worker_up"] = True
            with mock.patch.object(P.CF, "all_hosts", return_value=[hcfg]), \
                    mock.patch.object(P.U, "_read", return_value={"users": um}), \
                    mock.patch.object(P.U, "owner_of", side_effect=lambda p, *_: owners.get(p)):
                p_idle = P.tick([e2], [], t_now, pool_map=pm)["pools"][0]
            self.assertEqual((p_idle["shareable_cards"], p_idle["shareable_max_free_mb"], p_idle["max_card_free_mb"]), (0, None, 49140))

    def test_pool_drain_respects_paused_frozen_fc_and_proxy(self):
        """#1238 复核 P1：共享车道未认领项唯一走 _pool_queue_plan，过滤 paused/end/frozen、按 fc 选主并纳入同盘代理机。"""
        import labmon.overview as O
        t_now = 1795140800.0
        um = {"amy": {"role": "user", "fleet_person": "Amy"}}
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1", "h2"],
                     "members": ["amy"], "member_weights": {}, "exclusive": True, "worker_home": "/data/w"}}
        h1 = {"id": "h1", "label": "H1", "ssh": "root@192.0.2.21", "worker_home": "/data/w", "share": "pool"}
        h2 = {"id": "h2", "label": "H2", "ssh": "root@192.0.2.22", "worker_home": "/data/w", "share": "pool"}
        hp = {"id": "hp", "label": "Proxy", "ssh": "root@192.0.2.23", "worker_home": "/data/w"}
        base_g = {"gpus": [{"i": 0, "uuid": "G0", "used": 10000, "total": 49140}]}
        # 1) 双机：h1(fc=True) 推演 +2h，h2(fc=False) 陈旧推演 +10h；paused 车道（含空 jobs + end）与 frozen 任务均须排除
        st1 = {
            "t": t_now, "shared_pools": ["p1"], "shared_scope": {"p1": None}, "info": base_g, "running": [], "waiting": [],
            "shared_lists": [{"pool": "p1", "root": "/r", "jobs": "q.txt", "fc": True}],
            "todo": [
                {"project": "p-amy", "root": "/r", "queue": "q.txt", "shared": "p1", "frozen": ["j_frz"]},
                {"project": "p-amy", "root": "/r", "queue": "qp.txt", "shared": "p1", "held": "paused"},
                {"project": "p-amy", "root": "/r", "queue": "qe.txt", "shared": "p1", "held": "paused"},
            ],
            "plan": {"t": t_now, "lanes": [
                {"project": "p-amy", "root": "/r", "queue": "q.txt", "shared": "p1", "jobs": [
                    {"name": "j_ok", "run": False, "t0": t_now + 60, "t1": t_now + 2 * 3600, "host": "h1", "gpus": [0]},
                    {"name": "j_frz", "run": False, "t0": t_now + 60, "t1": t_now + 12 * 3600, "host": "h1", "gpus": [0]},
                ]},
                {"project": "p-amy", "root": "/r", "queue": "qp.txt", "shared": "p1", "jobs": [
                    {"name": "j_p", "run": False, "t0": t_now + 60, "t1": t_now + 9 * 3600, "host": "h1", "gpus": [0]},
                ]},
                {"project": "p-amy", "root": "/r", "queue": "qe.txt", "shared": "p1", "jobs": [], "end": t_now + 11 * 3600},
            ]},
        }
        st2 = {
            "t": t_now, "shared_pools": ["p1"], "shared_scope": {"p1": None}, "info": base_g, "running": [], "waiting": [],
            "shared_lists": [{"pool": "p1", "root": "/r", "jobs": "q.txt", "fc": False}], "todo": [],
            "plan": {"t": t_now, "lanes": [
                {"project": "p-amy", "root": "/r", "queue": "q.txt", "shared": "p1", "jobs": [
                    {"name": "j_ok", "run": False, "t0": t_now + 60, "t1": t_now + 10 * 3600, "host": "h2", "gpus": [0]},
                ]},
            ]},
        }
        with tempfile.TemporaryDirectory() as td:
            mk = lambda hc, s: {**O._host_entry(hc, {"status": s, "worker_alive": True}, None, False, None, Path(td), t_now, pool_map=pm), "worker_up": True}
            with mock.patch.object(P.CF, "all_hosts", return_value=[h1, h2]), \
                    mock.patch.object(P.U, "_read", return_value={"users": um}), \
                    mock.patch.object(P.U, "owner_of", return_value="amy"):
                p = P.tick([mk(h1, st1), mk(h2, st2)], [], t_now, pool_map=pm)["pools"][0]
            self.assertEqual(p["drain_ts"], int(t_now + 2 * 3600))
            # 2) 成员机均无 fc，同盘代理机(proxy=True, fc=True)独立承载 +5h 共享积压须纳入 drain_ts
            st_m = {"t": t_now, "shared_pools": ["p1"], "shared_scope": {"p1": None}, "info": base_g, "running": [], "waiting": [], "todo": [], "plan": {"lanes": []}}
            st_p = {"t": t_now, "info": base_g, "running": [], "waiting": [], "todo": [], "plan": {"t": t_now, "lanes": [
                {"project": "p-amy", "root": "/r", "queue": "q.txt", "shared": "p1", "fc": True, "proxy": True, "jobs": [
                    {"name": "j_px", "run": False, "t0": t_now + 60, "t1": t_now + 5 * 3600, "host": "h1", "gpus": [0]},
                ]},
            ]}}
            with mock.patch.object(P.CF, "all_hosts", return_value=[h1, hp]), \
                    mock.patch.object(P.U, "_read", return_value={"users": um}), \
                    mock.patch.object(P.U, "owner_of", return_value="amy"):
                p_px = P.tick([mk(h1, st_m), mk(hp, st_p)], [], t_now, pool_map=pm)["pools"][0]
            self.assertEqual(p_px["drain_ts"], int(t_now + 5 * 3600))


class PoolSeriesTest(SmallTest):
    """#1153：算力池按需历史曲线聚合、去保活/空桶断线、成员占用同口径与普通用户严格零泄露。"""

    def _setup_pool_env(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        hf = root / "hosts.toml"
        hf.write_text(
            '[[hosts]]\nid = "h1"\nlabel = "节点1"\nssh = "root@192.0.2.1"\nworker_home = "/data/w"\n'
            '[[hosts]]\nid = "h2"\nlabel = "节点2"\nssh = "root@192.0.2.2"\nworker_home = "/data/w"\n'
            '[pools.p1]\nlabel = "公共池"\nhosts = ["h1", "h2"]\nmembers = ["alice"]\n',
            encoding="utf-8",
        )
        env = {"LABMON_STATE": str(root / "state"), "LABMON_HOSTS": str(hf),
               "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off"}
        p_env = mock.patch.dict(os.environ, env)
        p_env.start()
        self.addCleanup(p_env.stop)
        from labmon import store as DB
        self.addCleanup(DB.close_all)
        sd = state_dir()
        sd.mkdir(parents=True, exist_ok=True)
        return root, sd

    def _mk_snap(self, now: float, h1_ser=None, h2_ser=None, running=None) -> dict:
        def _e(hid, gpus, ccap, ser, runs):
            return {
                "id": hid, "label": hid, "worker_up": True, "error": None,
                "series": ser or [],
                "status": {
                    "t": now,
                    "info": {"gpus": gpus, "cpu_quota": ccap, "mem": {"used": 20.0, "anon": 15.0, "limit": 100.0}},
                    "running": runs or [],
                },
            }
        g_h1 = [{"i": 0, "uuid": "G1-0", "name": "A100", "used": 20480, "total": 40960, "util": 80},
                {"i": 1, "uuid": "G1-1", "name": "MPS", "backend": "mps", "used": 1024, "total": 40960, "util": 0}]
        g_h2 = [{"i": 0, "uuid": "G2-0", "name": "A100", "used": 10240, "total": 40960, "util": 40}]
        return {
            "generated": now,
            "hosts": [_e("h1", g_h1, 32, h1_ser, running), _e("h2", g_h2, 16, h2_ser, [])],
            "pool": {"pools": [{"id": "p1", "host_id": "pool:p1", "label": "公共池", "members": ["alice"],
                                "hosts": [{"id": "h1", "online": True, "returned": False}, {"id": "h2", "online": True, "returned": False}]}]},
        }

    def test_buckets_empty_gaps_and_dekeepalive(self):
        _, st = self._setup_pool_env()
        now = 1795200000.0
        sdir = st / "series"
        sdir.mkdir(parents=True, exist_ok=True)
        b_last = int(now // 600) * 600 - 600
        b_prev = b_last - 1200
        # h1 在 b_last 写 2 条、h2 写 1 条，验证先单机单桶平均再整池汇总；卡 1 为 MPS 不进 GPU 利用率；仅保活时 g[3]=0（尽管 g[2]=99）
        rows_h1 = [
            {"t": b_last + 60, "mem": 40.0, "anon": 30.0, "lim": 100.0, "cpu": 12.0, "gpu": [[20480, 40960, 99.0, 80.0], [1024, 40960, 50.0, 99.0]]},
            {"t": b_last + 180, "mem": 40.0, "anon": 30.0, "lim": 100.0, "cpu": 20.0, "gpu": [[20480, 40960, 99.0, 60.0], [1024, 40960, 50.0, 99.0]]},
            {"t": b_prev + 60, "mem": 20.0, "anon": 10.0, "lim": 100.0, "cpu": 4.0, "gpu": [[0, 40960, 95.0, 0.0], [0, 40960, 0.0, 0.0]]},
        ]
        rows_h2 = [{"t": b_last + 90, "mem": 25.0, "anon": 20.0, "lim": 100.0, "cpu": 8.0, "gpu": [[10240, 40960, 50.0, 30.0]]}]
        (sdir / "h1.jsonl").write_text("\n".join(json.dumps(r) for r in rows_h1) + "\n", encoding="utf-8")
        (sdir / "h2.jsonl").write_text("\n".join(json.dumps(r) for r in rows_h2) + "\n", encoding="utf-8")
        snap = self._mk_snap(now)
        res24 = P.pool_series("p1", snap, range_key="24h", is_admin=True, pcfg=CF.pools()["p1"])
        self.assertEqual((len(res24["ts"]), res24["bucket_s"]), (144, 600))
        self.assertEqual(res24["covered_buckets"], 2)
        i_last = res24["ts"].index(b_last)
        i_gap = i_last - 1
        i_prev = res24["ts"].index(b_prev)
        # h1 卡0 桶均值 (80+60)/2=70，h2 卡0 30 -> 整池均 (70+30)/2=50.0
        self.assertEqual(res24["metrics"]["gpu"][i_last], 50.0)
        self.assertEqual(res24["metrics"]["cpu_used"][i_last], 24.0)   # (12+20)/2 + 8 = 24
        self.assertEqual(res24["metrics"]["cpu_pct"][i_last], 50.0)    # 24 / (32+16) = 50%
        self.assertEqual(res24["metrics"]["mem_used"][i_last], 50.0)   # anon 30 + 20 = 50
        self.assertEqual(res24["metrics"]["mem_pct"][i_last], 25.0)    # 50 / 200 = 25%
        self.assertIsNone(res24["metrics"]["gpu"][i_gap], "空桶必须返回 None 断线不伪造 0")
        self.assertEqual(res24["metrics"]["gpu"][i_prev], 0.0, "仅保活按 m10=0 计，不采用原始 util=95")
        res7 = P.pool_series("p1", snap, range_key="7d", is_admin=True, pcfg=CF.pools()["p1"])
        self.assertEqual((len(res7["ts"]), res7["bucket_s"]), (168, 3600))

    def test_unowned_member_usage_goes_to_admin(self):
        self._setup_pool_env()
        users = {"Admin": {"role": "admin"}}
        row = {"user": "admin"}
        data = {"pools": [{"hosts": [{"id": "h1"}], "user_stats": [row]}]}
        totals = {"legacy": {"h1": {"gpu_h": 1.5, "cpu_h": 4}}}
        with mock.patch.object(U, "_read", return_value={"users": users}), \
                mock.patch.object(U, "owner_of", return_value=None):
            P.attach_member_usage(data, totals, [("h1", "legacy", 2), ("h1", "legacy", 4)])
        self.assertEqual((row["gpu_h"], row["cpu_h"], row["avg_wait_s"]), (1.5, 4, 180))

    def test_member_usage_and_wait_only_from_current_pool(self):
        from labmon import overview as O, store as DB
        self._setup_pool_env()
        now = 1795200000.0
        cfg = {**CF.pools()["p1"], "members": ["alice", "bob"], "hosts": ["h1"], "active_hosts": ["h1"]}
        pm = {"p1": cfg}
        users = {u: {"role": "user", "fleet_person": u.title()} for u in ("alice", "bob", "eve")}
        owners = {"private-run": "bob", "private-done": "bob", "excluded": "eve", "own": "alice"}
        self.enterContext(mock.patch.object(U, "_read", return_value={"users": users}))
        self.enterContext(mock.patch.object(U, "people_of", return_value={u: (u.title(), None) for u in users}))
        self.enterContext(mock.patch.object(U, "owner_of", side_effect=lambda pid, *_: owners.get(pid)))
        done = {"p": "private-done", "n": "secret", "s": now - 3600, "t": now, "min": 60,
                "cards": 1, "cores_mean": 2, "wait": 2}
        DB.keep_usage("h1", [done, {**done, "p": "own", "n": "mine", "wait": 5}], t=now)
        runs = [{"project": "private-run", "name": "secret", "t0": now - 1800, "wait": 4,
                 "gpus": ["G1-0"], "cards": 1.0, "use": {"cpu_s": 3600.0}}]
        hosts = self._mk_snap(now, running=runs)["hosts"]
        hosts[0]["status"].update(waiting=[], share={"pool": "p1", "use": {}, "cuse": {"own": 3, "private-run": 7}})
        hosts[1]["status"]["share"] = {"pool": "p2", "use": {}, "cuse": {"private-run": 900}}
        for hid in ("h2", "private", "colab:alice"):
            DB.keep_usage(hid, [{**done, "wait": 900, "cards": 900}], t=now)
        pool_data = P.tick(hosts, [], now, pool_map=pm)
        _, buckets = DB.project_usage_totals_pair(hosts=hosts, now=now)
        P.attach_member_usage(pool_data, buckets, O._recent_waits(hosts, now))
        raw = pool_data["pools"][0]["user_stats"]
        raw.append({"user": "eve", "name": "Eve", "gpu_h": 999})
        for row in raw:
            row.update(projects=["private-run"], root="/secret", token="secret", can_ops=True)
        acc = U.Access({"own"}, {"h1"}, {"h1"})
        def view(name):
            return P.summary(pool_data, U.Ident(name, "user", frozenset({"read"}), "session", "a"), acc, pool_map=pm)
        out = view("alice")
        self.assertIsNone(view("eve"))
        rows = {r["name"]: r for r in out["pools"][0]["user_stats"]}
        self.assertEqual(set(rows), {"Alice", "Bob"})
        self.assertTrue(rows["Alice"]["self"])
        self.assertEqual(rows["Alice"]["avg_wait_s"], 300)
        other = rows["Bob"]
        self.assertEqual((other["gpu_h"], other["cpu_h"], other["avg_wait_s"]), (1.5, 3, 180))
        self.assertEqual((other["puse"], other["crank"], other["used_pct"], other["deserved_pct"]), (7, 2, 70, 50))
        self.assertFalse({"user", "pk", "admin", "projects", "root", "token", "can_ops"} & other.keys())
        for marker in ("private-run", "private-done", "secret", "Eve"):
            self.assertNotIn(marker, json.dumps(out))

    def test_shared_board_stats_and_live_permissions(self):
        from labmon import overview as O
        from tests.test_public_standalone_weights import _seed_env
        root = isolated(self)
        sd = state_dir()
        boss, alice, _ = _seed_env(root, pub_extra='users = ["*"]\nweight_pool = "p1"\n')
        cfg = next(h for h in CF.all_hosts() if h["id"] == "pub-sa")
        pm, now = CF.pools(), 1795200000.0
        entry = O._host_entry(cfg, None, None, False, None, sd, now, pool_map=pm)
        st = self._mk_snap(now)["hosts"][0]["status"]
        st.update(running=[{"project": "p-bob", "name": "secret", "gpus": ["G1-0"], "t0": now - 60}],
                  waiting=[{"project": "p-alice", "name": "mine", "gpu_n": 1}],
                  share={"use": {}, "cuse": {"p-alice": 3, "p-bob": 7}, "half_life_h": 24})
        entry.update(worker_up=True, status=st)
        board = entry["shared_board"] = P.shared_board(cfg, entry, now, pool_map=pm)
        for key in ("member_weights", "weight_pool", "weight_pool_label"):
            self.assertEqual(board[key], entry[key])
        totals = {"p-bob": {"pub-sa": {"gpu_h": 4, "cpu_h": 6}, "private": {"gpu_h": 90, "cpu_h": 99}}}
        P.attach_member_usage({"pools": [board]}, totals, [("pub-sa", "p-bob", 2), ("private", "p-bob", 800)])
        snap = {"generated": now, "hosts": [entry], "projects": [], "regs": [], "colors": {}, "notices": [], "wake": []}
        adm = U.view(boss, snap)["hosts"][0]["shared_board"]
        self.assertIn("p-bob", json.dumps(adm))
        self.assertEqual(adm["members"], ["*"])
        clean = U.view(alice, snap, lite=True)["hosts"][0]["shared_board"]
        self.assertNotIn("members", clean)
        rows = {r["name"]: r for r in clean["user_stats"]}
        self.assertEqual((rows["Alice"]["queued"], rows["Alice"]["weight"]), (1, 2))
        other = rows["Bob"]
        self.assertEqual((other["gpus"], other["gpu_h"], other["cpu_h"], other["avg_wait_s"]), (1, 4, 6, 120))
        self.assertEqual((other["used_pct"], other["deserved_pct"], other["cuse_sum"], other["crank"]), (70, 20, 10, 2))
        self.assertEqual(clean["weight_pool_label"], "演示共有池")
        self.assertFalse({"user", "pk", "admin", "projects"} & other.keys())
        for marker in ("p-bob", "secret", "member_weights", "private"):
            self.assertNotIn(marker, json.dumps(clean))
        self.assertEqual(board, adm)
        st["share"]["pool"] = "p1"
        self.assertFalse(any("puse" in row for row in P.shared_board(cfg, entry, now)["user_stats"]))
        CF.edit_host("pub-sa", {"users": ["alice"]}, "收窄名单")
        visible = U.view(alice, snap)["hosts"][0]["shared_board"]["user_stats"]
        self.assertEqual([r["name"] for r in visible], ["Alice"])
        CF.edit_host("pub-sa", {"users": None}, "撤权")
        lane = U.Access({"p-alice"}, set(), {"pub-sa"})
        self.assertNotIn("shared_board", U.view(alice, snap, lane)["hosts"][0])
        self.assertIsNone(U.view_host_series(alice, snap, "pub-sa", lane, range_key="24h"))

    def test_collect_shared_host_without_any_pool(self):
        from labmon import overview as O
        from tests.fixtures import fake_status
        from tests.test_public_standalone_weights import _seed_env
        root = isolated(self)
        _, alice, _ = _seed_env(root, with_pool=False, pub_extra='users = ["alice"]\n')
        cfg = next(h for h in CF.active_hosts() if h["id"] == "pub-sa")
        status = fake_status(host="pub-sa")
        t = status["t"]
        done = {"project": "p-alice", "name": "done", "t0": t - 3600, "t1": t, "min": 60, "cards": 1, "cores_mean": 2, "wait": 2, "rc": "0"}
        got = {"pub-sa": ({"status": status, "usage": [done]}, None)}
        gathered = ({"pub-sa": cfg}, {}, {"ok": True, "since": None}, got)
        with mock.patch.object(O, "_gather_hosts", return_value=gathered):
            snap = O.collect([{"id": "p-alice"}], use_ssh=False, write_html=False)
        self.assertIsNone(snap["pool"])
        self.assertTrue(snap["hosts"][0]["can_share"])
        projected = U.view(alice, snap, lite=True)["hosts"][0]
        self.assertNotIn("can_share", projected)
        row, = projected["shared_board"]["user_stats"]
        self.assertTrue(row["self"])
        self.assertEqual((row["gpu_h"], row["cpu_h"], row["avg_wait_s"]), (1, 2, 120))

    def test_shared_host_board_and_range_access(self):
        from labmon import overview as O, caps as CP
        from tests.fixtures import add_account
        isolated(self)
        sd = state_dir()
        add_account("boss", "admin")
        add_account("alice", "user")
        add_account("bob", "user")
        now = 1795200000.0
        base = {"id": "node", "ssh": "root@192.0.2.10", "standalone": True, "worker_home": "/data/w"}
        for attrs, visible in [({}, False), ({"users": ["alice"]}, True), ({"owner": "alice"}, False),
                               ({"users": ["*"]}, True), ({"users": ["alice", "bob"]}, True),
                               ({"owner": "alice", "users": ["bob"]}, True)]:
            cfg = {**base, **attrs}
            entry = O._host_entry(cfg, None, None, False, None, sd, now, pool_map={})
            self.assertEqual(CP.caps_of_entry(entry), CP.host_caps(cfg, pool_map={}))
            self.assertEqual(bool(P.shared_board(cfg, entry, now)), visible)
        st = self._mk_snap(now)["hosts"][0]["status"]
        st["running"] = [{"project": "secret", "name": "task1", "gpus": ["G1-0"], "t0": now - 3600}]
        st["waiting"] = [{"project": "secret", "name": "task2", "root": "/secret", "gpu_n": 1}]
        entry.update(status=st, worker_up=True, busy=[{"i": 0, "d1": 22, "alloc_d1": 61, "d1cov": 7200, "alloc_d1cov": 7200}])
        entry["shared_board"] = P.shared_board(cfg, entry, now)
        projected = U._clean_host(entry, set(), lite=True)
        board = projected["shared_board"]
        self.assertEqual((board["alloc_24h"], board["util_24h"]), (61, 22))
        self.assertTrue(projected["status"]["waiting"][0]["other"])
        self.assertNotIn("secret", json.dumps(projected))
        snap = {"hosts": [entry], "generated": now}
        who = U.Ident("bob", "user", frozenset({"read"}), "session", "b")
        acc = U.Access(set(), {"node"}, {"node"})
        for key, n in [("24h", 144), ("7d", 168), ("30d", 120)]:
            out = U.view_host_series(who, snap, "node", acc, range_key=key)
            self.assertEqual((len(out["ts"]), out["hosts_total"], out["usage"]["scope"]), (n, 1, "user"))
            self.assertNotIn("secret", json.dumps(out))
            self.assertIsNone(U.view_host_series(who, snap, "node", U.Access(set(), set(), set()), range_key=key))
        del entry["shared_board"]
        self.assertIsNone(U.view_host_series(who, snap, "node", acc, range_key="7d"))
        self.assertIn("series", U.view_host_series(who, snap, "node", acc))

    def test_host_series_handler_keeps_raw_and_dashboard_ranges_separate(self):
        from labmon import serve as SV
        _, sd = self._setup_pool_env()
        snap = self._mk_snap(1795200000.0)
        snap["hosts"][0]["shared_board"] = {"online": True}
        (sd / "snapshot.json").write_text(json.dumps(snap))
        handler = SV.Handler.__new__(SV.Handler)
        handler._matched_route = None
        handler._send_packed = lambda packed, *_a, **_kw: json.loads(SV._packed_raw(packed))
        handler._json = lambda status, data: status
        who = U.Ident("alice", "user", frozenset({"read"}), "session", "a")
        self.enterContext(mock.patch.object(U, "access", return_value=U.Access(set(), {"h1"}, {"h1"})))

        def get(query, hid="h1"):
            path = f"/api/host/{hid}/series.json"
            handler.path = path + query
            return handler._get_host_series(who, path)

        self.assertIn("series", get(""))
        self.assertEqual(get("?range=7d")["bucket_s"], 3600)
        self.assertEqual(get("?range=24h")["bucket_s"], 600)
        self.assertIn("series", get(""))
        self.assertEqual(get("?range=7d&range=24h"), 400)
        self.assertEqual(get("?range=7d", "h2"), 404)

    def test_usage_matches_totals_and_user_zero_leak(self):
        from labmon import store as DB
        self._setup_pool_env()
        now = 1795200000.0
        # 写入已完成任务（含保活、proxy 代收与多成员拼卡），验证与 store.usage_row_totals 同口径及 Top-N 裁剪
        u_rows = [
            {"p": "p-alice", "n": "j_a", "s": now - 3600, "t": now - 1800, "min": 30.0, "cards": 0.5, "cpu_s": 7200.0},
            {"p": "p-bob", "n": "j_b", "s": now - 3600, "t": now, "min": 60.0, "cards": 2.0, "cores_mean": 4.0},
            {"p": "p-bob", "n": "hold_ka", "s": now - 3600, "t": now, "min": 60.0, "cards": 4.0, "cpu_s": 9999.0},
            {"p": "p-bob", "n": "j_proxy", "s": now - 3600, "t": now, "min": 60.0, "cards": 4.0, "proxy": True},
        ]
        DB.keep_usage("h1", u_rows, t=now)
        runs = [{"project": "p-alice", "name": "j_run", "t0": now - 1800, "gpus": ["G1-0"], "cards": 1.0, "use": {"cpu_s": 3600.0}}]
        snap = self._mk_snap(now, running=runs)
        # 无超额时仍与累计量一致，给同时在跑的三卡任务留足容量。
        snap["hosts"][0]["status"]["info"]["gpus"].append({"i": 2, "uuid": "G1-2"})
        um = {"boss": {"role": "admin"}, "alice": {"role": "user", "fleet_person": "Alice"}, "bob": {"role": "user", "fleet_person": "Bob"}}
        owners = {"p-alice": "alice", "p-bob": "bob"}
        with mock.patch.object(U, "_read", return_value={"users": um}), \
                mock.patch.object(U, "owner_of", side_effect=lambda p, *_: owners.get(p)):
            adm = P.pool_series("p1", snap, range_key="24h", is_admin=True, pcfg=CF.pools()["p1"])
            usr = P.pool_series("p1", snap, range_key="24h", is_admin=False, own_projs={"p-alice"}, pcfg=CF.pools()["p1"])
            same = U.view_pool_series(U.Ident("alice", "user", frozenset({"read"}), "session", "a"), snap, "p1",
                                      acc=U.Access({"p-alice"}, set(), {"h1", "h2"}))
            self.assertEqual(same["usage"], usr["usage"])
            cfg = {**CF.pools()["p1"], "members": ["alice", "bob"]}
            with mock.patch.object(CF, "pools", return_value={"p1": cfg}):
                peer = U.view_pool_series(U.Ident("alice", "user", frozenset({"read"}), "session", "a"), snap, "p1",
                                          acc=U.Access({"p-alice"}, set(), {"h1", "h2"}))
            self.assertEqual(peer["usage"]["members"], [{"label": "Bob", **usr["usage"]["others"]}])
            for secret in ("p-alice", "p-bob", "j_b", "j_run", "bob", "j_proxy"):
                self.assertNotIn(secret, json.dumps(peer))
        by_k = {m["key"]: m for m in adm["usage"]["members"]}
        # Alice: done 0.5*0.5h=0.25 + run 1.0*0.5h=0.5 -> 0.75 卡·时; cpu: 2.0 + 1.0 = 3.0 核·时
        self.assertEqual((by_k["alice"]["gpu_h"], by_k["alice"]["cpu_h"]), (0.75, 3.0))
        # Bob: done 2.0*1h=2.0 卡·时, 4.0 核·时（保活与 proxy 已跳过）
        self.assertEqual((by_k["bob"]["gpu_h"], by_k["bob"]["cpu_h"]), (2.0, 4.0))
        # 退池成员仅计入合计，不下发人员曲线，mine/others 精确守恒
        self.assertEqual(usr["usage"]["scope"], "user")
        self.assertEqual(usr["usage"]["members"], [])
        self.assertEqual((usr["usage"]["mine"]["gpu_h"], usr["usage"]["mine"]["cpu_h"]), (0.75, 3.0))
        self.assertEqual((usr["usage"]["others"]["gpu_h"], usr["usage"]["others"]["cpu_h"]), (2.0, 4.0))
        raw_u = json.dumps(usr, ensure_ascii=False)
        for secret in ("Bob", "bob", "p-bob", "p-alice"):
            self.assertNotIn(secret, raw_u)

    def _usage_views(self, snap):
        users = {k: {"role": "user", "fleet_person": k.upper()} for k in ("alice", "bob", "c", "d")}
        cfg = {**CF.pools()["p1"], "members": ["alice", "bob"]}
        with mock.patch.object(U, "_read", return_value={"users": users}), \
                mock.patch.object(U, "owner_of", side_effect=lambda p, *_: p.removeprefix("p-")), \
                mock.patch.object(CF, "pools", return_value={"p1": cfg}):
            adm = P.pool_series("p1", snap, range_key="24h", is_admin=True, pcfg=cfg)
            self.assertEqual(adm, P.pool_series("p1", snap, range_key="24h", is_admin=True))
            usr = U.view_pool_series(U.Ident("alice", "user", frozenset({"read"}), "session", ""), snap, "p1",
                                     acc=U.Access({"p-alice"}, set(), {"h1", "h2"}))
        return {m["key"]: m for m in adm["usage"]["members"]}, usr["usage"]

    def test_four_cards_shared_by_uuid_and_slot(self):
        from labmon import overview
        _, sd = self._setup_pool_env()
        now = 1795200000
        # 换过容器，旧 UUID 的落库序号仍与在跑卡一致。峰值显存不参与分配。
        overview._keep_usage(sd, "h1", [
            {"project": "p-alice", "name": "a", "t0": now - 600, "t1": now, "cards": 1,
             "gpus": ["old"], "vram_peak": 900},
            {"project": "p-d", "name": "two", "t0": now - 600, "t1": now, "cards": 2,
             "gpus": ["G1-1", "G1-2"]},
        ], now, {"old": 0, "G1-1": 1, "G1-2": 2})
        snap = self._mk_snap(now, running=[
            {"project": "p-" + k, "name": k, "t0": now - 600, "gpus": ["G1-0"], "use": {"vram_peak": 50}}
            for k in ("bob", "c")])
        snap["hosts"][0]["status"]["info"]["gpus"].append({"i": 2, "uuid": "G1-2"})
        snap["hosts"][1]["status"]["running"] = [
            {"project": "p-d", "name": "single", "t0": now - 600, "gpus": ["G2-0"]}]
        adm, usr = self._usage_views(snap)
        self.assertEqual(sorted(m["gpu"][-1] for m in adm.values()), [0.3, 0.3, 0.4, 3.0])
        for col in zip(*(m["gpu"] for m in adm.values())):
            self.assertLessEqual(sum(col), 4)
        self.assertEqual(usr["mine"]["gpu"][-1] + usr["others"]["gpu"][-1], 4)
        self.assertEqual(len(usr["members"]), 1)
        mine = usr["mine"]["gpu"][-1]
        peer = usr["members"][0]["gpu"][-1]
        rest = round(usr["others"]["gpu"][-1] - peer, 1)
        self.assertIn(rest, (3.3, 3.4))
        self.assertEqual(sum(round(x * 10) for x in (mine, peer, rest)), 40)

    def test_suspended_usage_matches_totals(self):
        from labmon import store as DB
        self._setup_pool_env()
        now = 1795200000
        done = {"p": "p-alice", "n": "a", "s": now - 3600, "t": now, "cards": 1, "gi": [0], "sus": 1800}
        live = {"project": "p-bob", "name": "b", "t0": now - 3600, "cards": 1,
                "gpus": ["G1-1"], "sus_s": 1800, "suspended": True}
        DB.keep_usage("h1", [done], t=now)
        snap = self._mk_snap(now, running=[live])
        adm, _ = self._usage_views(snap)
        for key, totals in (("alice", DB.usage_row_totals(done)),
                            ("bob", DB.running_job_totals(live, {}, now))):
            with self.subTest(key=key):
                self.assertEqual(sum(r[2] for r in totals), 0.5)
                self.assertEqual(adm[key]["gpu_h"], 0.5)
                self.assertEqual(adm[key]["gpu"][-6:], [0.5] * 6)

        # 同卡叠加一张整卡，按 1:2 分摊，逐桶均不超过一张。
        snap["hosts"][0]["status"]["running"].append(
            {"project": "p-c", "name": "c", "t0": now - 3600, "cards": 1, "gpus": ["G1-0"]})
        adm, _ = self._usage_views(snap)
        self.assertEqual((adm["alice"]["gpu_h"], adm["c"]["gpu_h"]), (0.33, 0.67))
        for a, c in zip(adm["alice"]["gpu"], adm["c"]["gpu"]):
            self.assertLessEqual(a + c, 1)

    def test_suspended_usage_without_slots_and_release_tail(self):
        from labmon import store as DB
        self._setup_pool_env()
        now = 1795200000
        # 缺卡号时仍按有效时长折算，显式 min 优先，不再扣 sus。
        done = {"s": now - 3600, "t": now, "min": 30, "sus": 600, "ngpu": 1}
        DB.keep_usage("h1", [
            dict(done, p="p-alice", n="a", cards=1),
            dict(done, p="p-bob", n="b", v_tail=30),
        ], t=now)
        live = {"t0": now - 3600, "use": {"sus_s": 1800}, "gpu_n": 1}
        snap = self._mk_snap(now, running=[
            dict(live, project="p-c", name="c", cards=1, vrel=now - 1800),
            dict(live, project="p-d", name="d"),
        ])
        adm, _ = self._usage_views(snap)
        for key in ("alice", "bob", "c", "d"):
            with self.subTest(key=key):
                released = key in ("bob", "c")
                self.assertEqual(adm[key]["gpu_h"], 0.25 if released else 0.5)
                self.assertEqual(adm[key]["gpu"][-6:], [0.5] * 3 + [0 if released else 0.5] * 3)

    def test_measured_gpu_seconds_before_release(self):
        from labmon import store as DB
        self._setup_pool_env()
        now = 1795200000
        DB.keep_usage("h1", [
            dict(p="p-alice", n="a", s=now - 7200, t=now, gi=[0], cards=0.5, gpu_s=3600, v_tail=60, cpu_s=7200),
        ], t=now)
        snap = self._mk_snap(now, running=[
            dict(project="p-bob", name="b", t0=now - 7200, gpus=["G1-1"], cards=0, use=dict(gpu_s=3600, cpu_s=7200), vrel=now - 3600),
        ])
        adm, usr = self._usage_views(snap)
        for row in (adm["alice"], adm["bob"], usr["mine"], usr["others"]):
            self.assertEqual(row["gpu_h"], 1)
            self.assertEqual(row["gpu"][-12:], [1] * 6 + [0] * 6)
            self.assertEqual(row["cpu"][-12:], [1] * 12)

    def test_release_tail_and_cpu(self):
        from labmon import store as DB
        self._setup_pool_env()
        now = 1795200000
        DB.keep_usage("h1", [
            {"p": "p-alice", "n": "a", "s": now - 1200, "t": now, "gi": [0], "v_tail": 10, "cores_mean": 1.23},
            {"p": "p-bob", "n": "b", "s": now - 1200, "t": now, "gi": [1], "v_tail": 10, "v_back": 1},
        ], t=now)
        snap = self._mk_snap(now, running=[
            {"project": "p-c", "name": "c", "t0": now - 600, "gpus": ["G1-0"], "vrel": now - 300},
            {"project": "p-d", "name": "d", "t0": now - 300, "gpus": ["G1-0"], "cards": 0.4}])
        adm, _ = self._usage_views(snap)
        self.assertEqual(adm["alice"]["gpu"][-2:], [1, 0])
        self.assertEqual(adm["alice"]["cpu"][-2:], [1.23, 1.23])
        self.assertEqual(adm["bob"]["gpu"][-2:], [1, 1])
        self.assertEqual(adm["c"]["gpu"][-1], 0.5)
        self.assertEqual(adm["d"]["gpu"][-1], 0.2)

    def test_partial_overlap_and_missing_slots(self):
        from labmon import store as DB
        self._setup_pool_env()
        now = 1795200000
        DB.keep_usage("h1", [
            {"p": "p-alice", "n": "a", "s": now - 1200, "t": now, "gi": [0], "conc": 2},
            {"p": "p-bob", "n": "b", "s": now - 960, "t": now - 600, "g": ["G1-0"], "cards": 1},
            {"p": "p-c", "n": "c", "s": now - 600, "t": now - 300, "cards": 2},
        ], t=now)
        adm, usr = self._usage_views(self._mk_snap(now))
        # 前桶六分钟同卡 1:2，后桶半程整机兜底缩放至 2 卡，剩余半程独跑半卡。
        self.assertEqual(adm["alice"]["gpu"][-2], 0.4)
        self.assertEqual(adm["bob"]["gpu"][-2], 0.4)
        self.assertEqual(adm["c"]["gpu"][-1], 0.8)
        self.assertEqual(adm["c"]["gpu_h"], 0.13)
        self.assertEqual(usr["others"]["gpu"][-2:], [0.4, 0.8])

    def test_offline_capacity_and_admin_grouping(self):
        from labmon import store as DB
        self._setup_pool_env()
        now = 1795200000
        DB.keep_usage("h1", [
            {"p": f"p-m{i}", "n": f"j{i}", "s": now - 600, "t": now, "cards": 1}
            for i in range(8)
        ], t=now)
        snap = self._mk_snap(now, h1_ser=[{"t": now - 60, "gpu": [[0, 1], [0, 1]]}])
        snap["hosts"][0]["status"] = None
        snap["pool"]["pools"][0]["hosts"][0]["gpus"] = 0
        adm, usr = self._usage_views(snap)
        self.assertTrue(adm["__others__"]["other"])
        self.assertEqual(adm["__others__"]["gpu"][-1], 0.5)
        self.assertEqual(sum(round(m["gpu"][-1] * 10) for m in adm.values()), 20)
        self.assertEqual(usr["others"]["gpu"][-1], 2)
        self.assertEqual(usr["members"], [])

    def test_snapshot_fallback(self):
        self._setup_pool_env()
        now = 1795200000.0
        b_last = int(now // 600) * 600 - 600
        h1_ser = [{"t": b_last + 60, "mem": 20.0, "anon": 16.0, "lim": 64.0, "cpu": 8.0, "gpu": [[10240, 40960, 60.0, 55.0]]}]
        snap = self._mk_snap(now, h1_ser=h1_ser)
        res_snap = P.pool_series("p1", snap, range_key="24h", is_admin=True, pcfg=CF.pools()["p1"])
        self.assertEqual(res_snap["metrics"]["gpu"][res_snap["ts"].index(b_last)], 55.0)

    def test_stale_worker_and_dedup_parity(self):
        """Astra P1-1 & P1-2：失联 worker 不产虚假用量；同机同名不同 queue 不误去重、min=0 完成行正确去重。"""
        from labmon import store as DB
        self._setup_pool_env()
        now = 1795200000.0
        t0 = now - 3600.0
        # 1) P1-1: worker_up=False 时旧 running 不得计入（与 project_usage_totals 一致）
        stale_snap = self._mk_snap(now, running=[{"project": "p-a", "name": "j1", "root": "/r", "queue": "q1",
                                                  "t0": t0, "gpus": ["G1-0"], "cards": 1.0}])
        stale_snap["hosts"][0]["worker_up"] = False
        um = {"alice": {"role": "user", "fleet_person": "Alice"}}
        with mock.patch.object(U, "_read", return_value={"users": um}), \
                mock.patch.object(U, "owner_of", return_value="alice"):
            res_stale = P.pool_series("p1", stale_snap, range_key="24h", is_admin=True, pcfg=CF.pools()["p1"])
        self.assertEqual(res_stale["usage"]["members"], [])
        # 2) P1-2: 同机同项目同名同 t0 但 queue 不同（q1 已完成 0.5 卡·时，q2 在跑 1.0 卡·时）+ 已落库 min=0 去重
        DB.keep_usage("h1", [
            {"p": "p-a", "n": "dup", "root": "/r", "queue": "q1", "s": t0, "t": t0 + 1800, "min": 30.0, "cards": 1.0},
            {"p": "p-a", "n": "zero_done", "root": "/r", "queue": "qz", "s": t0, "t": t0 + 60, "min": 0.0, "cards": 1.0},
        ], t=now)
        runs = [
            {"project": "p-a", "name": "dup", "root": "/r", "queue": "q2", "t0": t0, "gpus": ["G1-0"], "cards": 1.0},
            {"project": "p-a", "name": "zero_done", "root": "/r", "queue": "qz", "t0": t0, "gpus": ["G1-0"], "cards": 1.0},
        ]
        snap2 = self._mk_snap(now, running=runs)
        with mock.patch.object(U, "_read", return_value={"users": um}), \
                mock.patch.object(U, "owner_of", return_value="alice"):
            res2 = P.pool_series("p1", snap2, range_key="24h", is_admin=True, pcfg=CF.pools()["p1"])
        by_k = {m["key"]: m for m in res2["usage"]["members"]}
        self.assertEqual(by_k["alice"]["gpu_h"], 1.5, "q1(0.5) + q2(1.0) = 1.5，且 min=0 已完成行必须去重不双算")

    def test_cpu_peaks_active_hosts_and_tail_precision(self):
        """Astra P2-1/P2-3/P2-4：CPU 核数与百分比峰值分离、配置态 active_hosts 排归还机、尾桶浮点 now_cap 统一。"""
        from labmon import store as DB
        _, st = self._setup_pool_env()
        sdir = st / "series"
        sdir.mkdir(parents=True, exist_ok=True)
        # P2-1：桶 A h2 独自上报 4/4=100%，桶 B h1(16)+h2(4) 上报 10/20=50%
        now_a = 1795200000.0
        b_a = int(now_a // 600) * 600 - 1200
        b_b = b_a + 600
        (sdir / "h1.jsonl").write_text(json.dumps({"t": b_b + 60, "cpu": 6.0, "gpu": [[0, 40960, 0, 0]]}) + "\n", encoding="utf-8")
        (sdir / "h2.jsonl").write_text("\n".join(json.dumps(r) for r in [
            {"t": b_a + 60, "cpu": 4.0, "gpu": [[0, 40960, 0, 0]]},
            {"t": b_b + 60, "cpu": 4.0, "gpu": [[0, 40960, 0, 0]]},
        ]) + "\n", encoding="utf-8")
        snap = self._mk_snap(now_a)
        snap["hosts"][0]["status"]["info"]["cpu_quota"] = 16
        snap["hosts"][1]["status"]["info"]["cpu_quota"] = 4
        res = P.pool_series("p1", snap, range_key="24h", is_admin=True, pcfg=CF.pools()["p1"])
        scpu = res["summary"]["cpu"]
        self.assertEqual((scpu["peak_used"], scpu["peak_used_ts"]), (10.0, b_b))
        self.assertEqual((scpu["peak_pct"], scpu["peak_pct_ts"], scpu["peak_pct_used"]), (100.0, b_a, 4.0))
        # P2-3：无池快照时配置态 active_hosts 仅含 h2（排除已归还 h1），h1 用量不得计入
        DB.keep_usage("h1", [{"p": "p-a", "n": "j_ret", "s": now_a - 1800, "t": now_a, "min": 30.0, "cards": 2.0}], t=now_a)
        snap_nopool = {**snap, "pool": {"pools": []}}
        pcfg_ret = {**CF.pools()["p1"], "hosts": ["h1", "h2"], "active_hosts": ["h2"]}
        with mock.patch.object(U, "owner_of", return_value="alice"):
            res_ret = P.pool_series("p1", snap_nopool, range_key="24h", is_admin=True, pcfg=pcfg_ret)
        self.assertEqual((res_ret["hosts_total"], res_ret["usage"]["members"]), (1, []))
        # P2-4：尾桶推进 10.49 秒，任务覆盖完整有效尾桶 -> 尾桶平均占卡为 1.0（非 0.95），且晚于 now_cap 的采样被剔除
        now_t = 1795200010.49
        b_tail = 1795200000
        (sdir / "h2.jsonl").write_text(json.dumps({"t": now_t + 5.0, "cpu": 4.0, "gpu": [[0, 40960, 0, 99.0]]}) + "\n", encoding="utf-8")
        snap_t = self._mk_snap(now_t, running=[{"project": "p-a", "name": "j_tail", "t0": b_tail - 600, "gpus": ["G1-0"], "cards": 1.0}])
        with mock.patch.object(U, "owner_of", return_value="alice"):
            res_t = P.pool_series("p1", snap_t, range_key="24h", is_admin=True, pcfg=CF.pools()["p1"])
        self.assertEqual(res_t["ts"][-1], b_tail)
        self.assertIsNone(res_t["metrics"]["gpu"][-1], "晚于 now_cap 的未来采样必须被过滤")
        self.assertEqual(res_t["usage"]["members"][0]["gpu"][-1], 1.0, "尾桶浮点 now_cap 分子分母一致应为 1.0")


    def test_month_retention_keeps_overview_week(self):
        from labmon import overview as O, store as DB
        from labmon import host_series as HS
        _, sd = self._setup_pool_env()
        now, day = 1795200000, 86400
        host = self._mk_snap(now)["hosts"][0]
        for age in (31, 25, 7, 0):
            recent = O._series(host, host["status"], now - age * day)
        rows = HS.read_window(sd / "series", "h1", 0)
        self.assertEqual([r["t"] for r in rows], [now - 25 * day, now - 7 * day, now])
        self.assertEqual(recent, rows[-1:])
        self.assertEqual((O.SERIES_KEEP_S, O.KEEP_S), (30 * day, 7 * day))
        DB.keep_usage("h1", [{"n": str(d), "p": "task", "s": now - d * day - 60,
                              "t": now - d * day, "st": "done", "gi": [0]} for d in (25, 8, 7, 1)], t=now)
        occ = O.occupancy([host], [], now - O.KEEP_S)
        self.assertEqual({r["n"] for r in occ["h1"]}, {"7", "1"})

    def test_month_streaming_buckets_tail_cache_and_disorder(self):
        _, sd = self._setup_pool_env()
        step = 21600
        edge = 1800000000 // step * step
        snap = self._mk_snap(edge + 60)
        path = sd / "series/h1.jsonl"
        path.parent.mkdir()
        samples = [(edge - step, 2), (edge - 30, 6), (edge, 8), (edge + 90, 12)]
        path.write_text("".join(json.dumps({"t": t, "cpu": v}) + "\n" for t, v in samples))

        def tail():
            return P.pool_series("p1", snap, range_key="30d")["metrics"]["cpu_used"][-2:]

        with mock.patch.object(P.HS, "iter_window", wraps=P.HS.iter_window) as stream:
            self.assertEqual(tail(), [4, 8])
            snap["generated"] += 30
            self.assertEqual(tail(), [4, 10])
            self.assertEqual(stream.call_count, 1)
            with path.open("a") as dest:
                dest.write(json.dumps({"t": edge - 10, "cpu": 10}) + "\n")
            self.assertEqual(tail(), [6, 10])
            self.assertEqual(stream.call_count, 2)

    def test_month_routes_metrics_usage_and_private_etags(self):
        from fixtures import memory_request
        from labmon import store as DB
        _, sd = self._setup_pool_env()
        now = 1800000000 // 21600 * 21600
        old = now - 25 * 86400
        snap = self._mk_snap(now)
        snap["hosts"][0]["shared_board"] = {"online": True}
        save_json(sd / "snapshot.json", snap)
        save_json(sd / "series/h1.jsonl", {"t": old + 60, "cpu": 8, "mem": 5, "lim": 10, "gpu": [[1024, 4096, 90, 42]]})
        DB.keep_usage("h1", [{"p": "private", "n": "job", "s": old, "t": old + 3600, "gi": [0],
                              "min": 60, "cards": 1, "cpu_s": 7200}], t=now)
        with mock.patch.dict(os.environ, LABMON_HOSTS=str(sd / "empty.toml")):
            admin, second = [make_token(name, "admin", ("read", "admin")) for name in ("boss", "second")]
            user, peer = [make_token(name, "user", ("read",)) for name in ("alice", "guest")]
        self.enterContext(mock.patch.object(U, "access", return_value=U.Access(set(), {"h1"}, {"h1"})))
        self.enterContext(mock.patch.object(U, "owner_of", return_value="guest"))
        for target in ("pool/p1", "host/h1"):
            path = f"/api/{target}/series.json?range="
            url = path + "30d"
            for invalid in ("", "31d", "30d&range=7d"):
                self.assertEqual(memory_request(path + invalid, user)[0], 400)
            status, headers, body = memory_request(url, admin)
            self.assertEqual(status, 200)
            tag = headers["ETag"]
            self.assertEqual(memory_request(url, admin, etag=tag)[0], 304)
            self.assertEqual(memory_request(url, second, etag=tag)[0], 200)
            data = json.loads(body)
            self.assertEqual((data["range"], data["bucket_s"], data["ts"]), ("30d", 21600, list(range(now - 30 * 86400, now, 21600))))
            self.assertEqual(data["covered_buckets"], 1)
            for dim, key, val in (("gpu", "gpu", 42), ("cpu", "cpu_used", 8), ("mem", "mem_pct", 50), ("vram", "vram_pct", 25)):
                self.assertEqual(data["metrics"][key][20], val)
                self.assertIsNone(data["metrics"][key][19])
                self.assertEqual(data["summary"][dim]["peak_ts"], old)
            self.assertEqual(data["usage"]["scope"], "admin")
            member = data["usage"]["members"][0]
            self.assertEqual((member["key"], member["gpu_h"], member["cpu_h"]), ("guest", 1, 2))
            self.assertTrue(data["person_colors"])
            status, headers, body = memory_request(url, user, etag=tag)
            self.assertEqual(status, 200)
            user_tag = headers["ETag"]
            self.assertNotEqual(user_tag, tag)
            view = json.loads(body)
            self.assertEqual((view["usage"]["scope"], view["usage"]["others"]["gpu_h"]), ("user", 1))
            self.assertEqual(view["person_colors"], {})
            self.assertNotIn(b"guest", body)
            self.assertNotIn(b"private", body)
            self.assertEqual(memory_request(url, user, etag=user_tag)[0], 304)
            self.assertEqual(memory_request(url, peer, etag=user_tag)[0], 404 if target == "pool/p1" else 200)
            status, _, week = memory_request(path + "7d", user, etag=user_tag)
            self.assertEqual((status, json.loads(week)["covered_buckets"]), (200, 0))

    def test_series_wal_noise_and_usage_refresh(self):
        from labmon import store as DB
        _, sd = self._setup_pool_env()
        now = 1795200000
        snap = self._mk_snap(now)
        snap["hosts"][0]["shared_board"] = {"online": True}
        save_json(sd / "snapshot.json", snap)
        who = U.Ident("viewer", "user", frozenset({"read"}), "session", "v")
        self.enterContext(mock.patch.object(U, "access", return_value=U.Access({"task"}, {"h1"}, {"h1"})))
        self.enterContext(mock.patch.object(P, "user_pools", return_value={"p1"}))
        handler = S.Handler.__new__(S.Handler)
        handler._matched_route = None
        handler._send_packed = lambda packed, *_a, **_kw: json.loads(S._packed_raw(packed))
        original = P.resource_series
        DB.append_events([{"t": now, "kind": "config"}])
        wal = Path(str(DB.db_path()) + "-wal")

        def noise():
            before = S.file_sig(wal)
            stamp = now + build.call_count + wal.stat().st_size
            DB.append_events([{"t": stamp, "kind": "config"}])
            DB.keep_hostlog("h1", [{"t": stamp, "kind": "wait"}], t=stamp)
            self.assertNotEqual(before, S.file_sig(wal))

        def noisy_build(*args, **kwargs):
            noise()
            return original(*args, **kwargs)

        def both():
            for path, get in (("/api/pool/p1/series.json", handler._get_pool_series),
                              ("/api/host/h1/series.json", handler._get_host_series)):
                handler.path = path + "?range=7d"
                yield get(who, path)

        with mock.patch.object(P, "resource_series", side_effect=noisy_build) as build:
            first = list(both())
            self.assertEqual(build.call_count, 2)
            noise()
            self.assertEqual(list(both()), first)
            self.assertEqual(build.call_count, 2)
            DB.keep_usage("h1", [{"p": "task", "n": "j", "s": now - 3600, "t": now, "min": 60, "cards": 1}], t=now)
            for result in both():
                self.assertEqual(result["usage"]["mine"]["gpu_h"], 1)
            self.assertEqual(build.call_count, 4)
            (sd / "series").mkdir()
            (sd / "series/h1.jsonl").write_text(json.dumps({"t": now, "cpu": 3}))
            for result in both():
                self.assertEqual(result["metrics"]["cpu_used"][-1], 3)
            self.assertEqual(build.call_count, 6)

    def test_cached_host_buckets_tail_mps_and_append(self):
        _, sd = self._setup_pool_env()
        now = 1795200000 + 12.25
        snap = self._mk_snap(now)
        path = sd / "series/h1.jsonl"
        path.parent.mkdir()

        def row(t, val):
            return json.dumps({"t": t, "cpu": 2, "gpu": [[512, 1024, 0, val], [512, 1024, 0, 100]]}) + "\n"

        path.write_text(row(now - 3600, 10) + row(now, 20) + row(now + 0.25, 80))

        def metrics():
            return P.pool_series("p1", snap, range_key="7d")["metrics"]

        with mock.patch.object(P.HS, "read_window", wraps=P.HS.read_window) as read:
            first = metrics()
            self.assertEqual(first["gpu"][-2:], [10, 20])
            self.assertEqual(first["vram_used"][-1], 1)
            snap["generated"] += 0.25
            self.assertEqual(metrics()["gpu"][-1], 50)
            snap["generated"] = now
            self.assertEqual(metrics(), first)
            self.assertEqual(read.call_count, 1)
            snap["hosts"][0]["status"]["info"]["gpus"][1].pop("backend")
            self.assertEqual(metrics()["gpu"][-2:], [55, 60])
            with path.open("a") as f:
                f.write(row(now, 60))
            self.assertEqual(metrics()["gpu"][-1], 70)
            self.assertEqual(read.call_count, 3)

    def test_sweep_merges_member_before_host_cap(self):
        rows = [(0, 10, "u1", 1.0), (0, 10, "u1", 0.5), (5, 10, "u2", 0.5)]
        self.assertEqual(list(P._sweep_gpu_segments(rows, 1)),
                         [(0, 5, "u1", 1), (5, 10, "u1", 0.75), (5, 10, "u2", 0.25)])
        slots = {0: rows, None: [(5, 10, "u2", 2.0)]}
        self.assertEqual(list(P._host_gpu_segments(slots, 2)),
                         [(0, 5, "u1", 1), (5, 10, "u1", 0.5), (5, 10, "u2", 1.5)])


class PoolSeriesPerformanceTest(MediumTest):
    def test_week_four_hosts(self):
        from time import process_time
        from labmon import store as DB
        isolated(self)
        sd = state_dir()
        (sd / "series").mkdir(parents=True)
        now = 1795200000
        hosts = [f"node{i}" for i in range(4)]
        snap = {"generated": now, "hosts": [{"id": hid, "status": {"info": {"gpus": [{"i": i} for i in range(4)]}}}
                                            for hid in hosts]}
        series = "".join(json.dumps({"t": now - i * 60, "cpu": 3, "gpu": [[512, 1024, 0, 40]] * 4}) + "\n"
                         for i in range(10080, 0, -1))
        rows = [{"p": "task", "n": f"job{i}", "s": now - i * 180, "t": now - i * 180 + 1800,
                 "min": 30, "cards": 4 if i % 12 == 0 else 1, "gi": [i % 4], "excl": "host" if i % 12 == 0 else ""}
                for i in range(3360, 0, -1)]
        for hid in hosts:
            (sd / f"series/{hid}.jsonl").write_text(series)
            DB.keep_usage(hid, rows, t=now)

        def load():
            start = process_time()
            res = P.pool_series("week", snap, range_key="7d", pcfg={"active_hosts": hosts})
            return process_time() - start, res

        with mock.patch.object(P.HS, "read_window", wraps=P.HS.read_window) as read:
            cold, first = load()
            self.assertEqual(read.call_count, 4)
            warms = []
            for _ in range(3):
                elapsed, second = load()
                self.assertEqual(first, second)
                self.assertEqual(read.call_count, 4)
                warms.append(elapsed)
        warm = sorted(warms)[1]
        self.assertEqual(first["covered_buckets"], 168)
        self.assertEqual(first["metrics"]["gpu"], [40] * 168)
        self.assertGreater(first["usage"]["members"][0]["gpu_h"], 0)
        self.assertLess(cold, self.perf_limit(5))
        self.assertLess(warm, cold * 0.8)
        cache = P._read_pool_host_series
        self.addCleanup(cache.cache_clear)
        limit = cache.cache_info().maxsize
        self.assertLessEqual(limit, 64)
        path = sd / "series/node0.jsonl"
        for i in range(limit + 1):
            path.write_text(json.dumps({"t": now, "cpu": i}) + " " * i)
            cache(path.with_suffix(""), S.file_sig(path), now - 604800, 3600, 168, frozenset())
        self.assertEqual(cache.cache_info().currsize, limit)


class PoolSeriesRouteTest(MediumTest):
    """#1153：GET /api/pool/<id>/series.json 路由鉴权、400、404 防枚举与 ETag 304。"""

    def _http_get(self, port: int, path: str, tok: str | None = None, inm: str | None = None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        h = {**({"Authorization": f"Bearer {tok}"} if tok else {}), **({"If-None-Match": inm} if inm else {})}
        c.request("GET", path, headers=h)
        r = c.getresponse()
        body, hdrs = r.read(), {k.lower(): v for k, v in r.getheaders()}
        c.close()
        return r.status, hdrs, body

    def test_route_auth_redaction_and_etag(self):
        from labmon import serve as SV
        from labmon import store as DB

        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        hf = root / "hosts.toml"
        env = {"LABMON_STATE": str(root / "state"), "LABMON_HOSTS": str(hf),
               "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off"}
        with mock.patch.dict(os.environ, env):
            self.addCleanup(DB.close_all)
            sd = state_dir()
            sd.mkdir(parents=True, exist_ok=True)
            now = 1795200000.0
            b_last = int(now // 600) * 600 - 600
            snap = {
                "generated": now,
                "hosts": [{"id": "h1", "label": "节点1", "worker_up": True, "error": None,
                           "series": [{"t": b_last + 60, "mem": 20.0, "anon": 16.0, "lim": 64.0, "cpu": 8.0, "gpu": [[10240, 40960, 60.0, 55.0]]}],
                           "status": {"t": now, "info": {"gpus": [{"i": 0, "uuid": "G1-0", "name": "A100", "used": 10240, "total": 40960}], "cpu_quota": 16}, "running": []}}],
                "pool": {"pools": [{"id": "p1", "host_id": "pool:p1", "label": "公共池", "members": ["alice"],
                                    "hosts": [{"id": "h1", "online": True, "returned": False}]}]},
            }
            (sd / "snapshot.json").write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
            with SV._RESP_CACHE_LOCK:
                SV._POOL_SERIES_CACHE.clear()
            tok_adm = make_token("boss", "admin", ["read", "admin"])
            tok_al = make_token("alice", "user", ["read"])
            tok_bob = make_token("bob", "user", ["read"])
            hf.write_text(
                '[[hosts]]\nid = "h1"\nlabel = "节点1"\nssh = "root@192.0.2.1"\nworker_home = "/data/w"\n'
                '[pools.p1]\nlabel = "公共池"\nhosts = ["h1"]\nmembers = ["alice"]\n',
                encoding="utf-8",
            )
            srv = SV.Server(("127.0.0.1", 0))
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                self.assertEqual(self._http_get(port, "/api/pool/p1/series.json")[0], 401)
                self.assertEqual(self._http_get(port, "/api/pool/p1/series.json?range=31d", tok_adm)[0], 400)
                self.assertEqual(self._http_get(port, "/api/pool/p1/series.json?range=24h", tok_bob)[0], 404)
                self.assertEqual(self._http_get(port, "/api/pool/nope/series.json?range=24h", tok_bob)[0], 404)
                st1, hd1, b1 = self._http_get(port, "/api/pool/p1/series.json?range=24h", tok_al)
                self.assertEqual((st1, json.loads(b1)["usage"]["scope"]), (200, "user"))
                self.assertEqual(self._http_get(port, "/api/pool/p1/series.json?range=24h", tok_al, inm=hd1["etag"])[0], 304)
                st2, _, b2 = self._http_get(port, "/api/pool/p1/series.json?range=7d", tok_adm)
                self.assertEqual((st2, json.loads(b2)["usage"]["scope"], len(json.loads(b2)["ts"])), (200, "admin", 168))
            finally:
                srv.shutdown()
                srv.server_close()

    def test_route_public_and_revocation_cache_invalidation(self):
        """公网 read 可访问所属池，撤权移出 members 后缓存立即失效统一回 404。"""
        from labmon import serve as SV
        from labmon import store as DB

        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        hf = root / "hosts.toml"
        env = {"LABMON_STATE": str(root / "state"), "LABMON_HOSTS": str(hf),
               "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off"}
        with mock.patch.dict(os.environ, env):
            self.addCleanup(DB.close_all)
            sd = state_dir()
            sd.mkdir(parents=True, exist_ok=True)
            now = 1795200000.0
            snap = {
                "generated": now,
                "hosts": [{"id": "h1", "label": "节点1", "worker_up": True, "error": None, "series": [],
                           "status": {"t": now, "info": {"gpus": [{"i": 0, "uuid": "G1-0", "name": "A100", "used": 0, "total": 40960}]}, "running": []}}],
                "pool": {"pools": [{"id": "p1", "host_id": "pool:p1", "label": "公共池", "members": ["alice"],
                                    "hosts": [{"id": "h1", "online": True, "returned": False}]}]},
            }
            (sd / "snapshot.json").write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
            with SV._RESP_CACHE_LOCK:
                SV._POOL_SERIES_CACHE.clear()
            tok_al = make_token("alice", "user", ["read"])
            tok_adm = make_token("boss", "admin", ["read", "admin"])
            hf.write_text(
                '[[hosts]]\nid = "h1"\nlabel = "节点1"\nssh = "root@192.0.2.1"\nworker_home = "/data/w"\n'
                '[pools.p1]\nlabel = "公共池"\nhosts = ["h1"]\nmembers = ["alice"]\n',
                encoding="utf-8",
            )
            srv = SV.Server(("127.0.0.1", 0))
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                st1, hd1, _ = self._http_get(port, "/api/pool/p1/series.json?range=24h", tok_al)
                self.assertEqual(st1, 200)
                # 撤权：将 alice 移出 members，带原 ETag 必须即时回 404
                hf.write_text('[[hosts]]\nid = "h1"\nlabel = "节点1"\nssh = "root@192.0.2.1"\nworker_home = "/data/w"\n[pools.p1]\nlabel = "公共池"\nhosts = ["h1"]\nmembers = ["carol"]\n', encoding="utf-8")
                self.assertEqual(self._http_get(port, "/api/pool/p1/series.json?range=24h", tok_al, inm=hd1["etag"])[0], 404)
                # 删除最后一个池后，配置为空绝不回退旧快照 members（普通用户与管理员均即时回 404）
                hf.write_text('[[hosts]]\nid = "h1"\nlabel = "节点1"\nssh = "root@192.0.2.1"\nworker_home = "/data/w"\n', encoding="utf-8")
                self.assertEqual(self._http_get(port, "/api/pool/p1/series.json?range=24h", tok_al)[0], 404)
                self.assertEqual(self._http_get(port, "/api/pool/p1/series.json?range=24h", tok_adm)[0], 404)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
