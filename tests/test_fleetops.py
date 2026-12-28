"""组内服务器平台操作（fleetops.py、fleetboot.py）的离线测试：本机起一个模拟 SCM 平台，有多台服务器、别人的作业、按名字查、令牌被顶掉、
停止与提交（过几次列表才生效）、资源池与规格、存储卷、镜像仓库。ssh、探测与端口探测用替身，不连任何服务器。

    python -m unittest tests.test_fleetops -v
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from functools import cached_property
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import KEY, fake_op, fake_status, fleet_cfg, isolated, rsa_decrypt  # noqa: E402
from tests.sizes import LargeTest, MediumTest, SmallTest, check_requires  # noqa: E402

from labmon import config as C  # noqa: E402
from labmon import disk as DK  # noqa: E402
from labmon import fleet as F  # noqa: E402
from labmon import fleetboot as FB  # noqa: E402
from labmon import fleetops as FO  # noqa: E402
from labmon import fleetview as FV  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon import platform as P  # noqa: E402
from labmon import renew as R  # noqa: E402
from labmon.records import records  # noqa: E402
from labmon.state import load_json, save_json, state_dir  # noqa: E402

LOCAL_URL = "http://127.0.0.1/"  # 只构造配置、不发请求的用例
PRIV, PUB = "node07-专用", "GPUs-A6000"
IP = {PRIV: "192.0.2.29", PUB: "192.0.2.27"}
PID = {PRIV: "p1", PUB: "p2"}                       # 平台上的池 id
REG = "h:8888/grp/"
RUN = "/etc/init.d/ssh restart && sleep infinity"
JSONTEXT = """{
  "workTaskRoleVOList": [
    "0": {
      "id": "r1", "taskRoleName": "taskRole1", "imageName": "reg/ubuntu:aa", "containerId": "c1", "ipAddress": "192.0.2.29",
      "port": "8081", "cpuCoreNumber": 17, "memory": 122, "hardDisk": 750, "gpuTotal": 1, "status": 1, "remark": "容器正在运行",
      "portMap": {
        "22": "15001",
      },
    },
  ],
  "envMap": {
  },
  "createTime": "2026-11-05 10:00:00",
  "poolName": "node07-专用",
  "uuidList": [
    "0": "GPU-x",
  ],
}"""


class FleetPlat:
    """模拟平台：作业有各自的端口与镜像；支持真实子串模糊匹配、poolName 过滤、多页分页元数据、roles 状态与提交返回 ID。"""

    def __init__(self, page=50, lag=1, *, fuzzy_name=True, pool_filter=True, real_paging=None, submit_return_id=False, memory=False):
        self.codes, self.tokens, self.calls, self.page, self.lag = {}, set(), [], page, lag
        self.fuzzy_name = fuzzy_name
        self.pool_filter = pool_filter
        self.real_paging = (page >= P.JOB_PAGE_SIZE) if real_paging is None else bool(real_paging)
        self.submit_return_id = submit_return_id
        self.pending, self.n_new, self.on = [], 0, {}      # pending：[还要查几次, 作业, 改成的 runningCount]；on：接口 → 钩子
        self.fail, self.avail = {}, {}                    # fail：接口 → 报错信息；avail：池 → 空卡数
        self.specs, self.spec_ip = {}, {}                 # specs：池 id → 规格列表（不设时单规格 "s"）；spec_ip：规格 id → 节点 IP
        self.specs_raw = None                             # 设成非 None 时 getResourceSpecification 原样返回（测空列表/未知格式回退）
        self.tags = {"grp/ubuntu": ["aa", "bb", "zz", "dd"], "grp/pt": ["1"]}
        self.jobs = [
            {"id": "j1", "taskName": "AA", "poolName": PRIV, "createTime": "2026-11-05 10:00:00", "runningCount": 1, "port": "15001", "image": REG + "ubuntu:aa"},
            {"id": "j0", "taskName": "AA", "poolName": PRIV, "createTime": "2026-10-29 10:00:00", "runningCount": 0, "port": "15001", "image": REG + "ubuntu:aa"},
            {"id": "jz", "taskName": "ZZ", "poolName": PUB, "createTime": "2026-11-04 09:00:00", "runningCount": 1, "port": "15999", "image": REG + "ubuntu:zz"},
            {"id": "jx", "taskName": "ALICE", "poolName": PRIV, "createTime": "2026-11-05 11:00:00", "runningCount": 1, "port": "15155", "image": REG + "pt:1"},
            {"id": "jh", "taskName": "HH", "poolName": PUB, "createTime": "2026-10-20 09:00:00", "runningCount": 0, "port": "15003", "image": REG + "ubuntu:hh"},
            {"id": "j2", "taskName": "BB", "poolName": PUB, "createTime": "2026-11-03 09:00:00", "runningCount": 1, "port": "15002", "image": REG + "ubuntu:bb"},
        ]
        if memory:
            self.url = "https://example.invalid/"
            return
        plat = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _out(self, b, sid=None):
                self.send_response(200)
                self.send_header("Content-Length", str(len(b)))
                if sid:
                    self.send_header("Set-Cookie", f"sid={sid}; Path=/")
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                u = urlsplit(self.path)
                if u.path == "/":
                    return self._out(b"<script src=/js/app.abc.js></script>")
                if u.path == "/js/app.abc.js":
                    return self._out(f'var o="{KEY[0]}";'.encode())
                self._api("GET", u, None)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self._api("POST", urlsplit(self.path), json.loads(self.rfile.read(n)) if n else None)

            def _api(self, method, u, body):
                res = plat.api(method, u.path[4:], {k: v[0] for k, v in parse_qs(u.query).items()}, body, self.headers)
                sid = res.pop("_sid", None)
                self._out(json.dumps(res, ensure_ascii=False).encode(), sid)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/"

    def kick(self):
        self.tokens.clear()                       # 网页上有人登录：看板的令牌失效

    def _advance_pending(self):
        for x in self.pending:
            x[0] -= 1
            if x[0] <= 0:
                x[1]["runningCount"] = x[2]
                if "status" not in x[1] or x[1]["status"] in ("0", "1", "5", "6"):
                    x[1]["status"] = "1" if x[2] >= 1 else "5"
        self.pending = [x for x in self.pending if x[0] > 0]

    def api(self, method, path, q, body, hdr):
        self.calls.append((path, q, body))
        if path in self.on:
            self.on[path]()
        if path in self.fail:
            return {"code": "-1", "msg": self.fail[path]}
        ok = lambda data=None: {"code": "0", "data": data}  # noqa: E731
        sid = next((c.split("=", 1)[1] for c in (hdr.get("Cookie") or "").split("; ") if c.startswith("sid=")), None)
        if path == "/user/captchaImage":
            sid = secrets.token_hex(4)
            self.codes[sid] = "q7Wz"
            return {**ok({"verifyCode": "q7Wz"}), "_sid": sid}
        if path == "/user/login":
            if self.codes.get(sid) != body["verifyCode"] or rsa_decrypt(KEY[1], KEY[2], body["passWord"]) != "pw":
                return {"code": "-1", "msg": "验证码错误"}
            tok = secrets.token_hex(8)
            self.tokens.add(tok)
            return ok({"token": tok, "userId": "u1"})
        if hdr.get("Authorization") not in self.tokens:
            return {"code": "-2", "msg": "令牌失效"}
        pub = lambda j: {k: v for k, v in j.items() if k not in ("port", "image", "spec", "ip", "gpu", "roles")}  # noqa: E731
        if path == "/workManage/list":
            self._advance_pending()
            q_name = str((body or {}).get("taskName") or "")
            q_pool = str((body or {}).get("poolName") or "")
            js = list(self.jobs)
            if q_name:
                js = [j for j in js if (q_name in str(j.get("taskName") or "") if self.fuzzy_name else j.get("taskName") == q_name)]
            if q_pool and self.pool_filter:
                js = [j for j in js if j.get("poolName") == q_pool]
            if self.real_paging:
                preq = (body or {}).get("pageReq") or {}
                pnum = max(1, int(preq.get("pageNum") or 1))
                psize = max(1, min(int(preq.get("pageSize") or self.page), self.page))
                total = len(js)
                pages = (total + psize - 1) // psize if total else 0
                chunk = js[(pnum - 1) * psize:pnum * psize]
                return ok({"workManageVOList": [pub(j) for j in chunk], "total": total, "pages": pages, "pageNum": pnum})
            if not q_name:
                js = js[:self.page]
            return ok({"workManageVOList": [pub(j) for j in js]})
        if path.startswith("/workManage/getWorkTaskInfo/"):
            self._advance_pending()
            j = next(j for j in self.jobs if j["id"] == path.rsplit("/", 1)[1])
            if "roles" in j:
                return ok({"workTaskRoleVOList": j["roles"]})
            ip = j.get("ip") or self.spec_ip.get(j.get("spec")) or IP[j["poolName"]]
            st = j.get("status")
            if st is None:
                st = "1" if int(j.get("runningCount") or 0) >= 1 else "5"
            return ok({"workTaskRoleVOList": [{"id": "r-" + j["id"], "imageName": j["image"], "ipAddress": ip, "portMap": {"22": j["port"]},
                                               "port": "8081", "cpuCoreNumber": 17, "memory": 122, "hardDisk": 750, "gpuTotal": j.get("gpu", 1),
                                               "status": st, "containerId": "c-" + j["id"]}]})
        if path == "/submitWork/getResourcePool/1":
            rows = []
            for p in IP:
                pid = PID[p]
                if pid in self.specs:
                    for sp in self.specs[pid]:
                        rows.append({**sp, "poolId": pid, "poolName": p, "host": self.spec_ip.get(sp["specificationId"], IP[p])})
                else:
                    rows.append({"poolId": pid, "poolName": p, "host": IP[p], "specificationId": "s", "specificationName": "1 卡",
                                 "quantityAvailable": self.avail.get(pid, 1), "specificationAmount": 4, "isSchedule": 0, "queueNum": 0})
            return ok(rows)
        if path.startswith("/submitWork/getResourceSpecification/"):
            if self.specs_raw is not None:
                return ok(self.specs_raw)
            pid = path.rsplit("/", 1)[1]
            if pid in self.specs:
                return ok([{**sp, "poolId": pid} for sp in self.specs[pid]])
            return ok([{"specificationId": "s", "specificationName": "1 卡", "poolId": pid, "quantityAvailable": self.avail.get(pid, 1),
                        "specificationAmount": 4, "isSchedule": 0, "queueNum": 0}])
        if path == "/dataManage/volumeByUserList/u1":
            return ok([{"fullPath": "/nfs/x", "volumeName": "x"}])
        if path == "/imageManage/queryArtifactsAndTags":
            if not body.get("repositoriesId"):
                return ok({"rows": [{"id": k, "depositoryName": k} for k in self.tags], "total": len(self.tags)})
            repo = body["repositoriesId"]
            return ok({"rows": [{"fullPath": f"{REG}{repo.split('/', 1)[1]}:{t}", "tagName": t} for t in self.tags[repo]], "total": 1})
        j = next((j for j in self.jobs if j["id"] == q.get("id")), None)
        if path == "/workManage/stop":
            self.pending.append([self.lag, j, 0])
            return ok()
        if path == "/submitWork/addWorkTask":
            role = body["taskRoleAddDTOList"][0]
            self.n_new += 1
            pool_name = next(k for k, v in PID.items() if v == body["poolId"])
            spec_id = role.get("specificationId") or "s"
            new = {"id": f"n{self.n_new}", "taskName": body["taskName"], "poolName": pool_name, "createTime": f"2026-11-06 0{self.n_new}:00:00",
                   "runningCount": 0, "port": role["taskHostPortAddDTOList"][0]["hostPort"], "image": role["imageName"],
                   "spec": spec_id, "gpu": role.get("allocatedQuantity", 1), "ip": self.spec_ip.get(spec_id, IP[pool_name])}
            self.jobs.insert(0, new)
            self.pending.append([self.lag + 1, new, 1])
            return ok({"id": new["id"]} if self.submit_return_id else None)
        if path == "/workManage/clone":
            role_out = {"taskRoleName": "taskRole1", "specificationId": j.get("spec") or "s", "imageName": j["image"],
                        "runCmd": "/etc/init.d/ssh restart && sleep infinity",
                        "cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": j["port"]}]}
            if "gpu" in j:
                role_out["allocatedQuantity"] = j["gpu"]
            return ok({"taskName": j["taskName"], "poolId": PID[j["poolName"]], "machineAmount": 1, "envMap": {}, "minFail": None, "minSuccess": None,
                       "cloneStorageVolumeVOList": [{"mountPath": "/root/data1", "perm": "rw", "storagePath": "/nfs/x"}],
                       "cloneTaskRoleVOList": [role_out]})
        return {"code": "-1", "msg": "未知接口 " + path}


def cfg(url):
    """三台服务器（平台上的作业名同使用人）、指向模拟平台。"""
    return fleet_cfg(private_pools=[PRIV], public_max=1, platform=url, platform_user="u", keepalive_cmd="KA_CALLER=labmon-fleet bash /x/ka.sh",
                     servers=[{"id": "a", "holder": "AA", "job": "AA", "ssh": "root@198.51.100.29", "port": 15001, "pool": PRIV},
                              {"id": "b", "holder": "BB", "job": "BB", "ssh": "root@198.51.100.27", "port": 15002, "pool": PUB},
                              {"id": "c", "holder": "CC", "job": "CC", "ssh": "root@198.51.100.27", "port": 15003, "pool": PUB}])


class Remote:
    """ssh 与探测的替身：down 次内连不上（255），之后开保活（fleet_guard.sh）照 ka 的结果；记下每次调用。"""

    def __init__(self, down=1, ka="ok start 123", states=None):
        self.down, self.ka, self.states = down, ka, states or {}
        self.ssh_calls, self.forgot, self.probed = [], [], []

    def ssh(self, s, remote, input=None, timeout=60):
        self.ssh_calls.append((s["id"], remote))
        if sum(1 for x in self.ssh_calls if x[0] == s["id"]) <= self.down:
            return 255, "", "ssh: connect to host h port 1: Connection refused"
        return 0, self.ka + "\n", ""

    def forget(self, s):
        self.forgot.append(s["id"])

    def probe(self, sid):
        self.probed.append(sid)
        return self.states.get(sid, ("keepalive", ""))


class ScmStubCli:
    def __init__(self, job_resps, role_resps=None):
        self._jobs = list(job_resps)
        self._roles = list(role_resps or [])
        self.job_calls = 0
        self.role_calls = 0
        self.submits = 0

    def jobs(self, name=""):
        self.job_calls += 1
        return self._jobs.pop(0) if len(self._jobs) > 1 else self._jobs[0]

    def roles(self, jid):
        self.role_calls += 1
        item = self._roles.pop(0) if len(self._roles) > 1 else self._roles[0]
        if isinstance(item, Exception):
            raise item
        return item

    def submit(self, c):
        self.submits += 1


class _FleetFixture:
    def setUp(self):
        self.tmp = isolated(self, lan="on", reset_overview=True)
        self.hf = self.tmp / "hosts.toml"
        self.hf.write_text(f'[[hosts]]\nid = "29"\nssh = "root@198.51.100.29"\nport = 15155\nplatform_job = "ALICE"\nplatform_pool = "{PRIV}"\n')
        self.enterContext(unittest.mock.patch.dict(FO.SESS, clear=True))
        FO.logout()
        self.busy = set()                             # 本机连得上的 (节点, 端口)：端口探测的替身
        self.enterContext(unittest.mock.patch.dict(FB._TCP, clear=True))

    def me(self, account="alice", person="ALICE") -> str:
        """看板上登录的管理员账号，绑着组内人员 person：平台操作认“我”只认账号库的绑定（#19）。"""
        from fixtures import add_account
        with unittest.mock.patch("labmon.users._log"):
            add_account(account, "admin", person=person)
        return account


class FleetLogicTest(_FleetFixture, SmallTest):
    def _renew_wait_view(self, *, jobs=1, left=36000, eta=None, res=None, proc=None, lw=False,
                         fatal=False, expired=False, failed=False, stagger=False, expected_key=None,
                         pooled=True, mine=True, ignore_mine_lw=False):
        from labmon import users as U
        now = 1_800_000_000
        end = now + left
        c = dict(cfg(LOCAL_URL), auto_renew=True, auto_renew_h=24, force_warn_min=60)
        c["auto_renew_ignore_mine_lw"] = ignore_mine_lw
        slot = {**c["servers"][0], "id": "a", "mine": mine}
        if not mine:
            slot["borrow_since"] = now - 3600
        pools = {"p": {"hosts": ["a", "b"]}} if pooled else {}
        running = [{"name": f"j{i}", "prog": {"eta_ts": end + eta} if eta is not None else {}} for i in range(jobs)]
        status = {"t": now, "running": running, "gpu_procs": [proc] if proc else []}
        host = {"id": "a", "worker_up": True, "lease_end": end, "status": status, "lw": {"risk": lw}}
        rst = {"res": {}, "loss": {"a": {"fatal": ["j0"]}} if fatal else {}}
        if res is not None:
            rst["res"]["a"] = {"end": end, "deadline": end - 7200, "state": "waiting",
                               "stage": "deadline", "late": [], "interrupt": [], **res}
        if stagger:
            rst["res"]["b"] = {"mode": "drain", "state": "waiting"}
        if failed:
            FO._finish_auto_try("a", end, "gentle", ok=False, err="拒绝", t=now)
        with unittest.mock.patch.object(FB, "slots", return_value=[slot]), \
             unittest.mock.patch.object(FO, "_pools_safe", return_value=pools), \
             unittest.mock.patch.object(FO, "session", return_value={"logged_in": True, "state": "expired" if expired else "ok"}), \
             unittest.mock.patch.object(R, "state", return_value=rst):
            ops = FO.view(c, hosts=[host], t=now, keep_i18n=True)
        ar = ops["auto_renew"]
        if expected_key:
            self.assertEqual(ar["blocked_i18n"]["a"]["k"], expected_key)
        for lang in ("zh-CN", "en"):
            view = U._localize_view({"fleet": {"ops": ops}}, lang)["fleet"]["ops"]["auto_renew"]
            self.assertNotIn("blocked_i18n", view)
            self.assertEqual(view["blocked_quiet"], ar["blocked_quiet"])
        return ar["blocked"]["a"], ar["blocked_quiet"]

    def test_renew_wait_quiet(self):
        for args, text in [({"res": {}, "eta": -9000}, "空出后自动续租"),
                           ({"left": 3601}, "在跑任务"), ({"jobs": 0, "proc": {"owner": "job"}}, "在跑任务"),
                           ({"jobs": 4}, "等 4 个"),
                           ({"jobs": 0, "stagger": True}, "错峰等待中")]:
            with self.subTest(args=args):
                why, quiet = self._renew_wait_view(**args)
                self.assertIn(text, why)
                self.assertEqual(quiet, ["a"])

    def test_renew_wait_after_deadline(self):
        # 排空截止在 8 小时后，租期在 10 小时后结束。三种情况都记入 late。
        for hours, interrupt, key, quiet in (
            (9, [], "fleet.renew_blk_jobs_fit", ["a"]),
            (11, [], "fleet.renew_blk_jobs_late_one", []),
            (9, ["j0"], "fleet.renew_blk_jobs_late_one", []),
        ):
            with self.subTest(hours=hours, interrupt=interrupt):
                res = {"late": [{"name": "j0", "eta": 1_800_000_000 + hours * 3600}], "interrupt": interrupt}
                _, actual = self._renew_wait_view(eta=(hours - 10) * 3600, res=res, expected_key=key)
                self.assertEqual(actual, quiet)

    def test_renew_wait_local_writes(self):
        """正常等待沿用温和续租的本地盘策略，不可自愈的依赖始终告警。"""
        for args, expected in (
            ({}, ["a"]),
            ({"fatal": True}, []),
            ({"pooled": False, "ignore_mine_lw": True}, ["a"]),
            ({"pooled": False, "ignore_mine_lw": True, "fatal": True}, []),
            ({"pooled": False, "ignore_mine_lw": False}, []),
            ({"pooled": False, "mine": False, "ignore_mine_lw": True}, []),
        ):
            with self.subTest(args=args):
                why, quiet = self._renew_wait_view(lw=True, **args)
                self.assertIn("在跑任务", why)
                self.assertEqual(quiet, expected)

    def test_renew_wait_alert(self):
        for jobs in (1, 2, 4):
            why, quiet = self._renew_wait_view(jobs=jobs, eta=1)
            self.assertIn("预计超过到期", why)
            self.assertEqual(quiet, [])
        for args in ({"res": {"interrupt": ["j0"]}}, {"res": {"state": "held"}},
                     {"res": {"late": [{"name": "j0", "eta": 1_800_036_001}]}},
                     {"proc": {"owner": "other"}}, {"proc": {"owner": "unknown"}},
                     {"left": 3600, "res": {}, "eta": -600}, {"fatal": True},
                     {"expired": True}, {"failed": True}):
            with self.subTest(args=args):
                why, quiet = self._renew_wait_view(**args)
                self.assertTrue(why)
                self.assertEqual(quiet, [])

    def test_parse_jobjson(self):
        d = FO.from_detail(FO.parse_jobjson(JSONTEXT))
        self.assertEqual((d["image"], d["ports"], d["cpu"], d["pool"], d["gpu_uuids"]), ("reg/ubuntu:aa", {"22": "15001"}, 17, PRIV, ["GPU-x"]))
        with self.assertRaises(ValueError):
            FO.parse_jobjson(JSONTEXT[:300])
        e = FO.import_json("a", JSONTEXT, cfg(LOCAL_URL))
        self.assertEqual((e["holder"], e["src"]), ("AA", "网页 Json 文件"))
        with self.assertRaises(P.PlatformError):
            FO.import_json("b", JSONTEXT, cfg(LOCAL_URL))          # 端口对不上，不存

    def test_op_thread_gone(self):
        """操作线程在收尾里出错退出、没来得及清 active：op() 看线程不在就标成停下，能收起、不挡新操作。"""
        F.state_dir().mkdir(parents=True, exist_ok=True)
        (F.state_dir() / "op.json").write_text(json.dumps({"kind": "renew", "active": True, "pid": os.getpid(), "ids": ["a"],
                                                           "steps": [{"name": "登录", "state": "ok", "note": None}, {"name": "探测并核对", "state": "run", "note": None}]}))
        op = FO.op()
        self.assertFalse(op["active"])
        self.assertEqual(op["steps"][1]["state"], "err")
        FO.dismiss()
        self.assertEqual(FO.op(), {})

    def test_reconcile(self):
        """核对的比对段是纯函数：规格变了、没登记的作业（自用主机的算登记）、各池台数与公用池上限。"""
        c = cfg(LOCAL_URL)
        sl = [*c["servers"], {"id": "29", "holder": "ALICE", "job": "ALICE", "pool": PRIV, "mine": True}]
        j = lambda i, n, p: {"id": i, "taskName": n, "poolName": p, "createTime": "2026-11-05 10:00:00", "unusedTime": "6d"}  # noqa: E731
        running = [j("j1", "AA", PRIV), j("jz", "ZZ", PUB), j("jx", "ALICE", PRIV), j("j2", "BB", PUB)]
        found = {"a": (running[0], {"image": "i2", "cpu": 17, "ip": "203.0.113.1"}), "b": (running[3], {"image": "i1"})}
        old = {"a": {"image": "i1", "cpu": 17, "ip": None}, "b": {"image": "i1"}}
        r = FO.reconcile(c, sl, running, found, old, {"ALICE": "29"})
        self.assertEqual(r["changes"], [("a", "AA（a）的镜像由 i1 变为 i2")])                # IP 以前没存：不算变
        self.assertEqual([(x["name"], x["sid"]) for x in r["rows"]], [("AA", "a"), ("ZZ", None), ("ALICE", "自用 29"), ("BB", "b")])
        self.assertEqual((r["pools"], r["public"]), ({PRIV: 2, PUB: 2}, 2))
        self.assertEqual(r["issues"], [f"平台上运行中、看板没登记：ZZ（{PUB}，11-05 10:00 创建）", "公用池运行中 2 卡，超过全组上限 1 卡"])
        found["29"] = (running[2], {})
        r = FO.reconcile(c, sl, running, found, old, {})
        self.assertEqual(next(x["sid"] for x in r["rows"] if x["name"] == "ALICE"), "自用 29")   # 核对时找到的自用主机也写“自用”
        self.assertEqual(FO.reconcile(dict(c, public_max=None), sl, [], {}, {}, {}),
                         {"changes": [], "rows": [], "pools": {}, "public": 0, "issues": [], "partial": False})

    def test_note(self):
        """出错时这一台此刻的状态只有一处文案（_note）：按 op.json 里记的进度标记，续租与换人、关机、开机各写各的下一步。"""
        a, m = cfg(LOCAL_URL)["servers"][0], {"id": "29", "label": "29", "holder": "ALICE", "mine": True}
        self.assertEqual(FO._note("renew", a, "AA", {}), "平台上什么都没动。")
        self.assertIn("AA 的停止请求已发出", FO._note("renew", a, "AA", {"stop_sent": True}))
        self.assertIn("再点一次续租会克隆重开", FO._note("renew", a, "AA", {"stop_sent": True, "stopped": True}))
        self.assertIn("不要再续租，免得重复开", FO._note("renew", a, "AA", {"stopped": True, "submit_sent": True}))
        self.assertIn("「开保活」；不要再续租，否则会把新作业又停掉", FO._note("renew", a, "AA", {"submit_sent": True, "up": True}))
        self.assertIn("「继续恢复」", FO._note("renew", m, "29", {"up": True}))
        b_lent = {**a, "borrow_since": "2026-11-06 10:00"}
        note_lent = FO._note("renew", b_lent, "AA", {"up": True})
        self.assertIn("下一轮采集会自动拉起 worker", note_lent)
        self.assertNotIn("「开保活」", note_lent)
        self.assertIn("29 的停止请求", FO._note("swap", m, "DD", {"stop_sent": True}))             # 自用主机按主机名称叫
        self.assertIn("这台从清单删掉登记（这次没删成的，看板下一轮自动再删）；新作业还没登记上：要接着开就在这个池点「+ 开新的」", FO._note("swap", a, "DD", {"stopped": True}))
        self.assertTrue(FO._note("off", a, "AA", {"stopped": True}).endswith("看板下一轮自动再删）。"))
        self.assertIn("已标成归还；DD 的新作业还没提交：要接着开就在这个池点「+ 开新的」", FO._note("swap", m, "DD", {"stopped": True}))
        self.assertIn("不要再开机，免得重复开", FO._note("open", None, "EE", {"submit_sent": True}))
        self.assertIn("「开保活」；不要再开机", FO._note("swap", a, "DD", {"up": True}))

    def test_pick_port_probes_few(self):
        """挑端口：登记里没占的候选才试连，最多试 TCP_MAX 个；预览里的试连结果按 (节点, 端口) 缓存。"""
        c, node = cfg(LOCAL_URL), "root@198.51.100.27"
        tried = []
        with self.assertRaises(P.PlatformError) as cm:
            FB.pick_port(c, [node], {node: {15151}}, None, [], lambda n, p: tried.append(p) or True)
        self.assertEqual(tried, list(range(15152, 15152 + FB.TCP_MAX)))
        self.assertIn("没再试", str(cm.exception))
        FB._TCP.clear()
        hits = []
        for _ in range(3):
            self.assertTrue(FB.tcp_cached(node, 15151, tcp=lambda n, p: hits.append(p) or True))
        self.assertEqual(hits, [15151])
        self.assertFalse(FB.tcp_cached(node, 15152, time.time() + FB.TCP_TTL + 1, tcp=lambda n, p: False))

    def test_mine_host_keeps_access_only_for_same_holder(self):
        hf = self.hf
        hf.write_text('[[hosts]]\nid = "old"\nssh = "root@h"\nport = 15151\nplatform_pool = "p"\n'
                      'platform_job = "ALICE"\nusers = ["amy"]\nreturned = "2026-11-09 20:00"\n'
                      '[fleet]\nme = "ALICE"\n')
        c = F.conf()
        self.assertEqual(FB.back_port(c, "p", "ALICE"), 15151)
        self.assertIsNone(FB.back_port(c, "p", "EE"))
        _, new = C.add_mine_host("new", "EE", "root@h", 15152, "p", holder="EE")
        _, old = C.add_mine_host("newer", "EE-2", "root@h", 15151, "p", holder="EE")
        hs = {h["id"]: h for h in C.all_hosts()}
        self.assertEqual(old, "old")
        self.assertEqual({h["holder"] for h in FB.mine(c)}, {"EE"})
        self.assertNotIn("users", hs[new])
        self.assertNotIn("users", hs[old])

    def test_reopening_last_legacy_host_keeps_old_borrower(self):
        hf = self.hf
        hf.write_text('[[hosts]]\nid = "old"\nssh = "root@h"\nport = 15151\nplatform_pool = "p"\n'
                      'platform_job = "ALICE"\nreturned = "2026-11-09 20:00"\n'
                      '[fleet]\npublic_max = 2\n[[fleet.servers]]\nid = "s"\nholder = "AA"\n'
                      'ssh = "root@h"\nport = 15152\npool = "p"\nborrow_since = "2026-11-09 10:00"\n')
        c = F.conf()
        self.assertEqual(F.borrower(c["servers"][0], c), "ALICE")
        C.add_mine_host("old", "EE", "root@h", 15151, "p", holder="EE")
        c = F.conf()
        self.assertEqual(c.get("me"), "ALICE")
        self.assertEqual(F.borrower(c["servers"][0], c), "ALICE")

    def test_disk_keeps_returned_hosts_in_people(self):
        hf = self.hf
        hf.write_text('[[hosts]]\nid = "old"\nssh = "root@h"\nport = 15151\nplatform_pool = "p"\n'
                      'platform_job = "ALICE"\nreturned = "2026-11-09 20:00"\n'
                      '[fleet]\nme = "ALICE"\n')
        self.assertEqual(DK.owner_of("alice", {}, DK._names(F.conf())), "ALICE")

    def test_mine_host_config(self):
        """主机清单：照抄自用主机加一台（不带原主机的整行注释），同 ssh 与端口的已归还主机就恢复它；job 行随换人加、去。"""
        hf = self.hf
        hf.write_text('[[hosts]]\nid = "29"\nlabel = "29（A6000）"\n# 原主机的说明\nssh = "root@h"\nport = 15155\nworker = "auto"   # 自动拉起\n'
                      'platform_job = "ALICE"\nplatform_pool = "p"\n\n[[hosts.checks]]\nid = "keepalive"\ncmd = "ka running"\n\n'
                      '[fleet]\npublic_max = 2\n\n[[fleet.servers]]\nid = "a"\nholder = "AA"\nssh = "root@h"\nport = 15001\npool = "p"\n')
        _, hid = C.add_mine_host("h-15158", "ALICE-2", "root@h", 15158, "p", "h-15158（自用）")
        hs = {h["id"]: h for h in C._read_toml(hf)["hosts"]}
        self.assertEqual(hid, "h-15158")
        self.assertEqual((hs[hid]["platform_job"], hs[hid]["port"], hs[hid]["worker"], hs[hid]["checks"][0]["id"]), ("ALICE-2", 15158, "auto", "keepalive"))
        self.assertEqual(hf.read_text().count("# 原主机的说明"), 1)
        self.assertEqual(hs["29"]["port"], 15155)
        C.set_returned(hid, "2026-11-05 20:00")
        _, hid2 = C.add_mine_host("other", "ALICE-3", "root@h", 15158, "p")
        hs = {h["id"]: h for h in C._read_toml(hf)["hosts"]}
        self.assertEqual((hid2, hs[hid].get("returned"), hs[hid]["platform_job"]), (hid, None, "ALICE-3"))
        with self.assertRaises(C.ConfigError):
            C.add_mine_host("x", "ALICE-4", "root@h", 15158, "p")                # 在用的主机
        C.set_fleet_holder("a", "ALICE", "ALICE-2")
        self.assertEqual([(x["holder"], x["job"]) for x in F.conf(hf)["servers"]], [("ALICE", "ALICE-2")])
        C.set_fleet_holder("a", "DD")
        self.assertNotIn("\njob =", hf.read_text())

    def test_set_fleet_holder(self):
        hf = self.hf
        hf.write_text('[[hosts]]\nid = "29"\nssh = "root@h"\n\n[fleet]\npublic_max = 2\n\n[[fleet.servers]]\nid = "a"\n'
                      'holder = "AA"   # 平台作业名\nssh = "root@h"\nport = 15001\npool = "p"\n\n'
                      '[[fleet.servers]]\nid = "b"\nholder = "BB"\nssh = "root@h"\nport = 15002\npool = "p"\n')
        C.set_fleet_holder("b", "DD")
        t = hf.read_text()
        self.assertIn('holder = "AA"   # 平台作业名', t)
        self.assertIn('holder = "DD"', t)
        self.assertEqual([x["holder"] for x in F.conf(hf)["servers"]], ["AA", "DD"])
        with self.assertRaises(C.ConfigError):
            C.set_fleet_holder("zz", "DD")

    def test_specs_from_pools_and_check_spec(self):
        # 1) specs_from_pools 去重与字段提取
        rows = [
            {"poolId": "p2", "specificationId": "sA", "specificationName": "nodeA", "quantityAvailable": 1,
             "specificationAmount": 4, "isSchedule": 0, "queueNum": 0, "extra": "drop"},
            {"poolId": "p2", "specificationId": "sA", "specificationName": "dup", "quantityAvailable": 9},
            {"poolId": "p1", "specificationId": "s1", "specificationName": "priv"},
            {"poolId": "p2", "specificationName": "missing-id"},
            {"poolId": "p2", "specificationId": "sB", "specificationName": "nodeB", "quantityAvailable": 2,
             "specificationAmount": 4, "isSchedule": 1, "queueNum": 3},
        ]
        got = FB.specs_from_pools(rows, "p2")
        self.assertEqual([x["specificationId"] for x in got], ["sA", "sB"])
        self.assertEqual(set(got[0]), set(FB.SPEC_FIELDS))
        self.assertEqual(got[0]["specificationName"], "nodeA")
        self.assertEqual(got[1]["queueNum"], 3)
        self.assertEqual(FB.specs_from_pools(rows, None), [])

        # 2) check_spec 区分空列表（从未查过 / 已查过可能已满）与字段不匹配
        self.assertEqual(FB.check_spec([], "sA"), (None, "平台未返回该池的规格列表，没核对"))
        self.assertEqual(FB.check_spec([], "sA", cached=True), (None, "还没读过这个池的规格列表，先「与平台核对」或在「池余量」里点「刷新余量」"))
        ok_full, note_full = FB.check_spec([], "sA", cached=True, checked_at=1794000000)
        self.assertIsNone(ok_full)
        self.assertIn("该池暂无可用规格（可能已满）", note_full)
        self.assertEqual(FB.check_spec([{"foo": 1}], "sA"), (None, "规格列表格式认不出，没核对"))

    def test_mine_off_needs_ack_for_unknown_and_rejects_jobs(self):
        """#332：关机时 unknown 需确认，job 即使确认后也拒绝。"""
        s_mine = {"id": "m", "label": "M", "holder": "ME", "mine": True}
        with self.assertRaises(P.PlatformError):
            FO._need_ack("off", s_mine, "unknown", "python", (), "什么都没动")
        FO._need_ack("off", s_mine, "unknown", "python", ("m",), "什么都没动")
        with self.assertRaises(P.PlatformError):
            FO._need_ack("off", s_mine, "job", "exp", ("m",), "什么都没动")

    def test_job_failed_multiple_roles(self):
        """#567：多角色中有活跃角色且无失败时不判错，任一明确失败时截断超长 remark。"""
        base_row = {"id": "m1", "taskName": "jm", "poolName": "p1", "runningCount": 0, "waitingCount": 0, "totalCount": 2}
        self.assertIsNone(FO._job_failed(base_row, [{"status": "5", "remark": "已停"}, {"status": 0, "remark": "创建中"}]))
        long_why = FO._job_failed(base_row, [{"status": 0}, {"status": "3", "remark": "X" * 400}])
        self.assertIsNotNone(long_why)
        self.assertIn("失败", long_why)
        self.assertLess(len(long_why), 290)
        self.assertTrue(long_why.endswith("…"))

    def _hosted_fleet(self, hid="fsrv1", pools="", *, returned=False):
        """用同一地址和端口构造常驻登记，按场景切换主机 ID、归还状态与池配置。"""
        host_settings = ('returned = "2026-12-01 00:00"' if returned else
                         'worker = "auto"\nworker_home = "/data/lab/labmon"\nshare = "pool"')
        self.hf.write_text(f"""
{pools}

[[hosts]]
id = "{hid}"
label = "{hid}"
ssh = "root@10.0.0.91"
port = 15091
{host_settings}

[fleet]
interval = 600
[[fleet.servers]]
id = "fsrv1"
holder = "AA"
ssh = "root@10.0.0.91"
port = 15091
pool = "pub"
""", encoding="utf-8")
        return F.conf(self.hf)

    def test_check_hosted_fleet_message_distinguishes_pool(self):
        """#901：_check_hosted_fleet 区分“仍在算力池中”与“已不在任何算力池中”的拦截文案。"""
        fcfg = self._hosted_fleet(pools="""
[pools.shared]
label = "共有池"
hosts = ["fsrv1"]
members = ["*"]
""")
        # 1) 仍在算力池中：提示先移出算力池，再在服务器或主机详情中撤回常驻登记
        for kind, kw in (("off", {}), ("swap", {"person": "BB"}), ("move", {"spec": "s1"})):
            with self.assertRaises(P.PlatformError) as cm_in:
                FO._check_start(kind, fcfg, ["fsrv1"], dict(kw))
            msg_in = str(cm_in.exception)
            self.assertIn("仍在算力池中", msg_in)
            self.assertIn("移出算力池", msg_in)
            self.assertIn("撤回常驻登记", msg_in)
        # 2) 已删除全部算力池（不在任何算力池中）：直接指出在当前服务器或主机详情中点击「撤回常驻」
        fcfg2 = self._hosted_fleet()
        for kind, kw in (("off", {}), ("swap", {"person": "BB"}), ("move", {"spec": "s1"})):
            with self.assertRaises(P.PlatformError) as cm_out:
                FO._check_start(kind, fcfg2, ["fsrv1"], dict(kw))
            msg_out = str(cm_out.exception)
            self.assertIn("当前服务器或主机详情中点击「撤回常驻」", msg_out)
            self.assertIn("撤回常驻登记", msg_out)
            self.assertNotIn("算力池管理中移出算力池", msg_out)

    def test_check_hosted_fleet_legacy_id(self):
        # 3) 异 ID 同 (ssh, port) 历史常驻主机：在池中必须识别并提示先移出算力池+清理 hosts.toml，不误导点击不存在的按钮
        fcfg3 = self._hosted_fleet("legacy_h1", pools="""
[pools.gpu]
label = "GPU 池"
hosts = ["legacy_h1"]
members = ["*"]
""")
        with self.assertRaises(P.PlatformError) as cm_leg_in:
            FO._check_start("off", fcfg3, ["fsrv1"], {})
        msg_leg_in = str(cm_leg_in.exception)
        self.assertIn("仍在算力池中", msg_leg_in)
        self.assertIn("移出算力池", msg_leg_in)
        self.assertIn("hosts.toml", msg_leg_in)
        self.assertNotIn("点击「撤回常驻」", msg_leg_in)
        # 异 ID 同 (ssh, port) 不在池中：同样引导清理 hosts.toml，不误导点击不存在的按钮
        fcfg4 = self._hosted_fleet("legacy_h1")
        with self.assertRaises(P.PlatformError) as cm_leg_out:
            FO._check_start("off", fcfg4, ["fsrv1"], {})
        msg_leg_out = str(cm_leg_out.exception)
        self.assertIn("hosts.toml", msg_leg_out)
        self.assertNotIn("仍在算力池中", msg_leg_out)
        self.assertNotIn("点击「撤回常驻」", msg_leg_out)

    def test_check_hosted_fleet_returned_or_broken_pools(self):
        # 4) 同 ID 已归还 [[hosts]]：抽屉不提供撤回按钮，引导清理 hosts.toml
        fcfg5 = self._hosted_fleet(returned=True)
        with self.assertRaises(P.PlatformError) as cm_ret:
            FO._check_start("off", fcfg5, ["fsrv1"], {})
        self.assertIn("hosts.toml", str(cm_ret.exception))
        self.assertNotIn("点击「撤回常驻」", str(cm_ret.exception))
        # 5) 损坏配置 pools = "oops" 与非 list hosts：兜底不崩 AttributeError，正常抛 PlatformError
        for broken_pools in ('pools = "oops"', '[pools.bad]\nhosts = "fsrv1"'):
            fcfg_bad = self._hosted_fleet(pools=broken_pools)
            with self.assertRaises(P.PlatformError) as cm_bad:
                FO._check_start("off", fcfg_bad, ["fsrv1"], {})
            self.assertIn("已登记为常驻主机 [[hosts]]", str(cm_bad.exception))


class _FleetPlatform(_FleetFixture):
    @cached_property
    def plat(self):
        """仅在用到模拟平台时启动回环服务，先停服再释放端口。"""
        plat = FleetPlat(page=5)  # BB 不在第一页，要按名字查
        self.addCleanup(plat.srv.server_close)
        self.addCleanup(plat.srv.shutdown)
        return plat

    def sync(self, code="q7Wz"):
        c = cfg(self.plat.url)
        FO.start("sync", c, password=lambda u: "pw", pace=0)
        for t in threading.enumerate():
            if t.name == "fleet-sync":
                t.join(10)
        return FO.op()

    def renew(self, ids, remote=None, code="q7Wz", ack=(), kind="renew", **kw):
        c = cfg(self.plat.url)
        self.remote = remote or Remote()
        base = {"probe": self.remote.probe}
        if kind != "off":
            base.update(ssh_fn=self.remote.ssh, forget_fn=self.remote.forget, ssh_poll=0.01)
        if kind != "ka":
            base.update(password=lambda u: "pw", pace=0, poll=0.01)
        if kind in ("renew", "off", "swap", "move"):
            base["ack"] = list(ack)
        if kind in ("off", "swap", "move", "open"):
            self.hosts = []
            base.update(fast=0.01, tcp=lambda n, p: (n, p) in self.busy, hosts=self.fake_hosts())
        kw = {**base, **kw}
        FO.start(kind, c, ids=ids, **kw)
        for t in threading.enumerate():
            if t.name == f"fleet-{kind}":
                t.join(10)
        return FO.op()

    def fake_hosts(self):
        """改主机清单的替身：记下调用；add_mine 返回新自用主机的 id。"""
        return {"holder": lambda *a: self.hosts.append(("holder",) + a), "add": lambda *a: self.hosts.append(("add",) + a),
                "remove": lambda sid: self.hosts.append(("remove", sid)), "return_mine": lambda hid: self.hosts.append(("return_mine", hid)),
                "add_mine": lambda *a: self.hosts.append(("add_mine",) + a) or a[0]}


class FleetOpsTest(_FleetPlatform, MediumTest):
    def test_sync(self):
        op = self.sync()
        self.assertIsNone(op["error"], op)
        self.assertEqual([s["state"] for s in op["steps"]], ["ok"] * 6)
        b = FO.boot()
        self.assertEqual((b["a"]["job_id"], b["a"]["image"], b["a"]["created"]), ("j1", REG + "ubuntu:aa", "2026-11-05 10:00:00"))
        self.assertEqual(b["b"]["job_id"], "j2")                       # 第一页没有，按名字查到
        self.assertEqual(b["a"]["clone"]["cloneTaskRoleVOList"][0]["runCmd"], "/etc/init.d/ssh restart && sleep infinity")
        self.assertNotIn("c", b)
        pf = FO.platform_state()
        self.assertFalse({"pools", "public", "public_max"} & set(pf), "各池台数没有读者，不存（页面由 fleetview 现算）")
        self.assertTrue(any("CC" in m and "没有运行中" in m for m in pf["issues"]))
        self.assertTrue(any("ZZ" in m and "没登记" in m for m in pf["issues"]))
        self.assertTrue(any("超过全组上限" in m for m in pf["issues"]))
        self.assertFalse(any("ALICE" in m for m in pf["issues"]))          # 自用主机的作业算登记了
        self.assertEqual({r["name"]: r["sid"] for r in pf["running"]}["ALICE"], "自用 29")
        paths = [c[0] for c in self.plat.calls]
        self.assertFalse([p for p in paths if p in ("/workManage/stop", "/submitWork/addWorkTask")])   # 只读
        self.assertEqual(sorted(c[1]["id"] for c in self.plat.calls if c[0] == "/workManage/clone"), ["j1", "j2", "jx"])   # 只克隆登记的
        self.assertEqual((b["29"]["holder"], b["29"]["job"]), ("ALICE", "ALICE"))   # 自用主机也核对、存克隆配置
        info = FB.pools_info()                                          # 顺带读回的池、规格、存储卷、镜像
        self.assertEqual((info["pools"][PUB]["hosts"], info["pools"][PRIV]["specs"][0]["quantityAvailable"]), (["192.0.2.27"], 1))
        self.assertEqual((info["volumes"], sorted(info["images"])), ([{"path": "/nfs/x", "name": "x"}], ["grp/pt", "grp/ubuntu"]))   # 只读人用到的仓库
        # 再核对一次：沿用登录，不再登录、不再克隆；镜像变了记下来
        self.plat.jobs[0]["image"] = REG + "ubuntu:aa2"
        n = len(self.plat.calls)
        op = self.sync(code=None)
        self.assertIsNone(op["error"], op)
        later = [c[0] for c in self.plat.calls[n:]]
        self.assertNotIn("/user/login", later)
        self.assertNotIn("/workManage/clone", later)
        self.assertIn("沿用", op["steps"][0]["note"])
        self.assertTrue(any("镜像" in m and "aa2" in m for m in FO.platform_state()["changes"]))
        self.assertEqual(FO.boot()["a"]["image"], REG + "ubuntu:aa2")

    def test_kicked(self):
        self.sync()
        self.plat.kick()
        op = self.sync(code=None)
        self.assertEqual([s["state"] for s in op["steps"][:2]], ["ok", "err"])
        self.assertIn("平台登录已失效", op["error"])
        self.assertNotIn("验证码", op["error"])
        self.assertFalse(FO.session()["logged_in"])
        r = records(cat="op")
        self.assertEqual(r[0]["kind"], "op_fail")                              # 停下的原因留在记录里
        self.assertIn("与平台核对停在「读作业列表」", r[0]["msg"])
        self.assertIn("平台登录失效", r[1]["msg"])
        # 掉线后再次发起核对：无需验证码，后端第一步自动无感重登并完成核对
        op2 = self.sync(code=None)
        self.assertIsNone(op2["error"], op2)
        self.assertTrue(FO.session()["logged_in"])
        self.assertIn("自动登录", op2["steps"][0]["note"])

    def test_borrowed_refuses_ops(self):
        """借来在用的服务器：关机、换人、换节点、开保活都拒绝（先还）；续租放开（#316）。"""
        c = cfg(LOCAL_URL)
        c["servers"][1]["borrow_since"] = "2026-11-06 10:00"
        for kind, kw in (("off", {}), ("swap", {"person": "DD"}), ("move", {"spec": "s2"}), ("ka", {})):
            with self.assertRaises(P.PlatformError) as cm:
                FO.start(kind, c, ids=["b"], **kw)
            self.assertIn("先在它的「借用」里还掉", str(cm.exception))
            self.assertIn("与平台核对", str(cm.exception))
        # 借用中允许续租：通过本地前置校验，缺平台配置时才报平台配置错
        c_no_plat = {**c, "platform": None, "platform_user": None}
        with self.assertRaises(P.PlatformError) as cm:
            FO.start("renew", c_no_plat, ids=["b"])
        self.assertIn("platform_user", str(cm.exception))
        c_no_plat["servers"][1]["borrow_returned"] = "2026-11-07 10:00"
        with self.assertRaises(P.PlatformError) as cm:
            FO.start("off", c_no_plat, ids=["b"])
        self.assertIn("platform_user", str(cm.exception))

    def test_unlisted_ports_progress(self):
        """核对步骤里逐个读没登记作业的端口：进度写明读到第几个。"""
        self.sync()
        cli, c, notes = FO.SESS["cli"], cfg(self.plat.url), []
        ports = FO._unlisted_ports(cli, c, cli.jobs(), lambda: None, notes.append)
        self.assertEqual(notes, ["读第 1/1 个未登记作业（ZZ）的端口"])
        self.assertEqual(ports, [("root@198.51.100.27", 15999)])

    def test_view(self):
        self.sync()
        v = FO.view()
        self.assertTrue(v["boot"]["a"]["has_clone"])
        self.assertNotIn("clone", v["boot"]["a"])
        self.assertEqual(v["boot"]["a"]["volumes"], ["/nfs/x → /root/data1（rw）"])
        self.assertTrue(v["session"]["logged_in"])

    def paths(self, n=0):
        return [(c[0], (c[1] or {}).get("id") or ((c[2] or {}).get("taskName") if c[0] == "/submitWork/addWorkTask" else None))
                for c in self.plat.calls[n:] if c[0] in ("/workManage/stop", "/submitWork/addWorkTask")]

    def test_renew(self):
        op = self.renew(["a", "b"])
        self.assertIsNone(op["error"], op)
        self.assertEqual([x["state"] for x in op["steps"]], ["ok"] * 8)
        self.assertEqual(op["steps"][2]["name"], "AA：停止旧作业")
        self.assertEqual(self.paths(), [("/workManage/stop", "j1"), ("/submitWork/addWorkTask", "AA"),
                                        ("/workManage/stop", "j2"), ("/submitWork/addWorkTask", "BB")])   # 一台续完再动下一台
        new = {j["taskName"]: j for j in self.plat.jobs if j["id"].startswith("n")}
        self.assertEqual((new["AA"]["port"], new["AA"]["poolName"], new["BB"]["port"], new["BB"]["poolName"]), ("15001", PRIV, "15002", PUB))
        self.assertEqual([j["runningCount"] for j in self.plat.jobs if j["id"] in ("j1", "j2")], [0, 0])
        b = FO.boot()
        self.assertEqual((b["a"]["job_id"], b["a"]["created"], b["a"]["clone_job"], b["a"]["src"]), (new["AA"]["id"], new["AA"]["createTime"], new["AA"]["id"], "续租"))
        self.assertEqual(self.remote.forgot, ["a", "b"])                       # 换了容器，清旧主机密钥
        ka = [r for sid, r in self.remote.ssh_calls if sid == "a"]
        self.assertEqual(len(ka), 2)                                           # 第一次连不上，隔一会再连
        self.assertEqual(ka[-1], "bash -s -- start 'KA_CALLER=labmon-fleet bash /x/ka.sh' 300 '看板'")     # 开了以后盯 5 分钟
        self.assertEqual(self.remote.probed, ["a", "b", "a", "b"])            # 核对前探一次，开完保活再探一次
        self.assertEqual(op["servers"]["b"], {"stop_sent": True, "stopped": True, "submit_sent": True, "up": True, "job": new["BB"]["id"], "ka": True})
        evs = records(cat="op")[::-1]
        self.assertEqual([e["host"] for e in evs if e["kind"] == "fleet_renew"], ["a", "b"])
        self.assertEqual([e["kind"] for e in evs if e["kind"].startswith("op_")][-2:], ["op_start", "op_done"])
        self.assertEqual(evs[-1]["hosts"], ["a", "b"])                         # 一次续两台：记录里两台都能筛到
        self.assertTrue(any(e["msg"].startswith("平台操作按需登录") for e in evs if e["kind"] == "login"))
        # 再续一次：沿用登录，换掉的是上次新开的那个
        n = len(self.plat.calls)
        op = self.renew(["a"], code=None)
        self.assertIsNone(op["error"], op)
        self.assertEqual(self.paths(n)[0], ("/workManage/stop", new["AA"]["id"]))
        self.assertNotIn("/user/login", [c[0] for c in self.plat.calls[n:]])

    def test_experiment_needs_ack(self):
        r = Remote(states={"b": ("job", "demo_eval 评测")})
        op = self.renew(["a", "b"], r)
        self.assertEqual([x["state"] for x in op["steps"][:3]], ["ok", "err", "wait"])
        self.assertIn("没确认", op["error"])
        self.assertIn("什么都没动", op["server"])
        self.assertEqual(self.paths(), [])                                     # a 也没动
        op = self.renew(["b"], Remote(states={"b": ("job", "demo_eval 评测")}), code=None, ack=["b"])
        self.assertIsNone(op["error"], op)

    def test_port_mismatch_touches_nothing(self):
        self.plat.jobs[5]["port"] = "15999"                                    # BB 的端口对不上
        op = self.renew(["a", "b"])
        self.assertEqual(op["steps"][1]["state"], "err")
        self.assertIn("哪台都没动", op["error"])
        self.assertEqual(self.paths(), [])

    def test_stopped_by_platform(self):
        self.plat.jobs[0]["runningCount"] = 0                                  # AA 已被平台停掉：克隆最近一个重开，不停
        op = self.renew(["a"])
        self.assertIsNone(op["error"], op)
        self.assertEqual(self.paths(), [("/submitWork/addWorkTask", "AA")])
        self.assertEqual(op["steps"][2]["note"], "作业已被平台停掉，跳过")
        self.assertIn("j1", [c[1].get("id") for c in self.plat.calls if c[0] == "/workManage/clone"])
        # 公用池：BB 停了，ZZ 还开着，再开 BB 就超全组上限（1）
        self.plat.jobs = [j for j in self.plat.jobs if j["id"] != "n1"]
        next(j for j in self.plat.jobs if j["id"] == "j2")["runningCount"] = 0
        n = len(self.plat.calls)
        op = self.renew(["b"], code=None)
        self.assertIn("会超", op["error"])
        self.assertEqual(self.paths(n), [])

    def test_submit_refused_can_retry(self):
        """停了旧作业、平台明确拒绝提交：不算“已提交”，页面说再点续租会克隆重开（以前写成“不要再续租”）。"""
        self.plat.fail["/submitWork/addWorkTask"] = "资源不足"
        op = self.renew(["a"])
        self.assertIn("资源不足", op["error"])
        self.assertEqual(op["servers"]["a"], {"stop_sent": True, "stopped": True, "submit_sent": False})
        self.assertIn("再点一次续租会克隆重开", op["server"])
        self.assertNotIn("不要再续租", op["server"])
        del self.plat.fail["/submitWork/addWorkTask"]
        n = len(self.plat.calls)
        op = self.renew(["a"], code=None)                                       # 再续：已停的跳过，克隆重开
        self.assertIsNone(op["error"], op)
        self.assertEqual(self.paths(n), [("/submitWork/addWorkTask", "AA")])

    def test_kicked_after_stop(self):
        self.plat.on["/workManage/stop"] = self.plat.kick                     # 停止请求发出后，网页上有人登录
        op = self.renew(["a", "b"])
        self.assertEqual(op["steps"][2]["state"], "err")
        self.assertIn("平台登录已失效", op["error"])
        self.assertNotIn("验证码", op["error"])
        self.assertIn("停止请求已发出", op["server"])
        self.assertIn("还没动：BB", op["server"])
        self.assertFalse(FO.session()["logged_in"])
        self.assertEqual(self.paths(), [("/workManage/stop", "j1")])

    def test_ssh_timeout_then_ka(self):
        op = self.renew(["a", "b"], Remote(down=10 ** 6), ssh_wait_s=0.05)
        self.assertEqual([x["state"] for x in op["steps"]], ["ok"] * 4 + ["err", "wait", "wait", "wait"])
        self.assertIn("还没连上", op["error"])
        self.assertIn("开保活", op["server"])
        self.assertIn("不要再续租", op["server"])
        self.assertIn("还没动：BB", op["server"])
        # 只补开保活：不碰平台、不要验证码
        n = len(self.plat.calls)
        op = self.renew(["a"], Remote(down=0), code=None, kind="ka")
        self.assertIsNone(op["error"], op)
        self.assertEqual(op["steps"][0]["note"], "ssh 已连上，保活已开")
        self.assertEqual(len(self.plat.calls), n)
        self.assertEqual(self.remote.forgot, [])                               # 主机密钥没报错，不清

    def test_ka_failed(self):
        op = self.renew(["a"], Remote(down=0, ka="fail 保活没起来"), kind="ka", code=None)
        self.assertIn("保活没起来", op["error"])
        op = self.renew(["a"], Remote(down=0, states={"a": ("job", "demo_eval 评测")}), kind="ka", code=None)
        self.assertIn("不开保活", op["error"])
        self.assertEqual(self.remote.ssh_calls, [])                            # 在跑实验：没去开

    def mine_kw(self, seq):
        """自用主机续租后那一步的替身：拉起 worker、给 worker 下指令都只记下来。"""
        return {"start_worker": lambda hid: seq.append("start") or (0, "worker 起来了\n"),
                "ovr": lambda action, kind, hid, until=None, at=None: seq.append(f"{action} {kind}") or 0}

    def test_renew_mine(self):
        """自用主机与组内服务器同一条续租：沿用登录；最后一步等 ssh、拉起 worker、撤掉预备（不开保活）。"""
        self.sync()
        R._update(lambda st: st["res"].__setitem__("29", {"state": "ready"}))
        seq, n = [], len(self.plat.calls)
        op = self.renew(["29"], code=None, probe_mine=lambda h: ("keepalive", ""), **self.mine_kw(seq))
        self.assertIsNone(op["error"], op)
        self.assertEqual([x["name"] for x in op["steps"]], ["登录", "探测并核对", "29：停止旧作业", "29：提交新作业、等运行", "29：等 ssh、拉起 worker"])
        self.assertIn("沿用", op["steps"][0]["note"])
        self.assertNotIn("/user/login", [c[0] for c in self.plat.calls[n:]])
        self.assertEqual(self.paths(n), [("/workManage/stop", "jx"), ("/submitWork/addWorkTask", "ALICE")])
        self.assertEqual(seq, ["start", "rm drain", "rm deadline"])
        self.assertEqual(op["steps"][-1]["note"], "worker 已拉起；已恢复放行")
        self.assertEqual([r for sid, r in self.remote.ssh_calls if sid == "29"], ["true", "true"])   # 第一次连不上，隔一会再连
        self.assertEqual(self.remote.probed, [])                             # 自用主机不另外探，看看板最近一次采集
        self.assertNotIn("29", R.state()["res"])
        self.assertEqual(R.state()["renewing"], {})
        self.assertEqual(FO.boot()["29"]["src"], "续租")
        from labmon.records import records
        self.assertIn("29 续租完成", [e["msg"] for e in records() if e.get("kind") == "renew"][0])

    def test_renew_mine_needs_ack(self):
        self.sync()
        seq = []
        op = self.renew(["29"], code=None, probe_mine=lambda h: ("job", "r9 第 3 条"), **self.mine_kw(seq))
        self.assertIn("没确认", op["error"])
        self.assertEqual((self.paths(), seq), ([], []))
        op = self.renew(["29"], code=None, ack=["29"], probe_mine=lambda h: ("job", "r9 第 3 条"), **self.mine_kw(seq))
        self.assertIsNone(op["error"], op)
        self.assertEqual(seq, ["start"])                                    # 没预备过：不动 drain

    def test_renew_mine_unprobed_needs_ack(self):
        """自用主机没探到（快照里没它、或 worker 没状态）：按未识别处理，要勾「已说好」才续租。"""
        self.sync()
        seq = []
        op = self.renew(["29"], code=None, probe_mine=lambda h: (None, "没探到"), **self.mine_kw(seq))
        self.assertIn("没探到这台此刻在跑什么", op["error"])
        self.assertEqual((self.paths(), seq), ([], []))
        op = self.renew(["29"], code=None, ack=["29"], probe_mine=lambda h: (None, "没探到"), **self.mine_kw(seq))
        self.assertIsNone(op["error"], op)
        self.assertIn("没探到", op["steps"][1]["note"])

    def test_renew_mine_local_loss_holds(self):
        """续租前扫到有任务要用本地文件（不能自愈）：续租完先挡住再拉 worker，不恢复放行。"""
        self.sync()
        loss = {"fatal": ["x4_s20_seed1"], "heal": [], "dirs": ["/tmp/a1_r9/w0"]}
        R._update(lambda st: (st["res"].__setitem__("29", {"state": "ready"}), st["loss"].__setitem__("29", loss)))
        seq = []
        op = self.renew(["29"], code=None, probe_mine=lambda h: ("idle", ""), **self.mine_kw(seq))
        self.assertIsNone(op["error"], op)
        self.assertEqual(seq, ["add drain", "start"])
        r = R.state()["res"]["29"]
        self.assertEqual(r["state"], "held")
        self.assertIn("x4_s20_seed1", r["why"])
        self.assertIn("保持不放行", op["steps"][-1]["note"])

    def test_renew_mine_ssh_timeout_then_continue(self):
        self.sync()
        seq = []
        op = self.renew(["29"], Remote(down=10 ** 6), code=None, ssh_wait_s=0.05, probe_mine=lambda h: ("idle", ""), **self.mine_kw(seq))
        self.assertEqual(op["steps"][-1]["state"], "err")
        self.assertTrue(op["servers"]["29"]["up"])
        self.assertIn("继续", op["server"])
        self.assertIn("不要再续租", op["server"])
        self.assertEqual(seq, [])
        # 继续：只等 ssh、拉起 worker，不碰平台、不要验证码
        n = len(self.plat.calls)
        op = self.renew(["29"], Remote(down=0), code=None, kind="ka", **self.mine_kw(seq))
        self.assertIsNone(op["error"], op)
        self.assertEqual(op["steps"][0]["name"], "29：等 ssh、拉起 worker")
        self.assertEqual(len(self.plat.calls), n)
        self.assertEqual(seq, ["start"])

    def test_renew_mine_worker_fails(self):
        self.sync()
        op = self.renew(["29"], code=None, probe_mine=lambda h: ("idle", ""), start_worker=lambda hid: (3, "no python\n"), ovr=lambda *a, **k: 0)
        self.assertIn("worker 拉起失败（退出码 3）", op["error"])
        self.assertIn("29", R.state()["renewing"])                         # 还没做完：「继续」时照这次开始前的依赖

    def _renew_borrowed(self, c, rem, seq, **kw):
        FO.start("renew", c, ids=["b"], password=lambda u: "pw", pace=0, poll=0.01, wait_s=5, ssh_poll=0.01, ssh_wait_s=5,
                 probe=rem.probe, ssh_fn=rem.ssh, forget_fn=rem.forget, **self.mine_kw(seq), **kw)
        for th in threading.enumerate():
            if th.name == "fleet-renew":
                th.join(10)

    def test_renew_borrowed(self):
        """#316：借用中组内服务器续租走 probe_mine 核对（在跑任务无 ack 被拦），带 ack 续租后保持借用状态不归还，走 mine_up 拉起 worker（不走组内 keepalive，不动借用 overrides）。"""
        self.sync()
        c = cfg(self.plat.url)
        c["servers"][1].update(borrow_since="2026-11-06 10:00", borrow_until="2026-11-12 18:00", borrow_for=["p1"])
        save_json(state_dir() / "snapshot.json", {"hosts": [{"id": "b", "label": "27（借 BB）", "status": fake_status(running=[{"name": "exp_b"}])}]})
        self.assertEqual(FO._probe_mine("b"), ("job", "exp_b"))
        seq, n = [], len(self.plat.calls)
        rem = Remote(down=1)
        # 1. 无 ack：在跑任务被拦截，平台零动作、不拉起 worker
        self._renew_borrowed(c, rem, seq)
        op = FO.op()
        self.assertIn("worker 还有任务在跑（exp_b）", op["error"])
        self.assertIn("没确认", op["error"])
        self.assertEqual((self.paths(n), seq, rem.probed), ([], [], []))
        # 2. 带 ack：成功续租，尾步等 ssh 并拉起 worker，保持借用状态不归还且不触碰 overrides
        self._renew_borrowed(c, rem, seq, ack=["b"])
        op = FO.op()
        self.assertIsNone(op["error"], op)
        self.assertEqual([x["name"] for x in op["steps"]], ["登录", "探测并核对", "BB：停止旧作业", "BB：提交新作业、等运行", "BB：等 ssh、拉起 worker"])
        self.assertEqual(self.paths(n), [("/workManage/stop", "j2"), ("/submitWork/addWorkTask", "BB")])
        self.assertEqual(seq, ["start"])                                   # 仅拉起 worker，不删借用 overrides（guest / deadline borrow）
        self.assertEqual(op["steps"][-1]["note"], "worker 已拉起")
        self.assertEqual([r for sid, r in rem.ssh_calls if sid == "b"], ["true", "true"])
        self.assertEqual(rem.probed, [])                                   # 借用中走 probe_mine + mine_up，不走组内 probe / keepalive
        self.assertTrue(F.borrowed(c["servers"][1]))                       # 借用状态保持不归还
        self.assertEqual(c["servers"][1]["borrow_until"], "2026-11-12 18:00")
        self.assertEqual(c["servers"][1]["borrow_for"], ["p1"])
        self.assertEqual(FO.boot()["b"]["src"], "续租")
        self.assertNotIn("b", R.state()["res"])                            # 不写入自用主机预备续租状态

    def test_renew_borrowed_cpu_and_worker_lw_aligned(self):
        """#316 审查回归：借用中服务器跑纯 CPU 任务或仅有 worker 侧 lw.risk 时，fleetview.view 与 fleetops._probe_mine / _lw 同源对齐，前后端风险口径一致。"""
        self.sync()
        c = cfg(self.plat.url)
        c["servers"][1].update(borrow_since="2026-11-06 10:00")
        t_now = time.time()
        lw_risk = {"ok": True, "used": 3.2, "lab": 0.2, "user": 3.0, "shm": 0.0, "risk": True, "top": [["/root/out", 3.0, round(t_now)]]}
        st_cpu = fake_status(t=t_now, running=[{"name": "cpu_only"}], gpu_procs=[{"owner": "keepalive", "pid": 10, "mb": 500, "comm": "python"}])
        host_cpu = {"id": "b", "worker_up": True, "lan_off": False, "status": st_cpu, "lw": lw_risk,
                    "health": {"state": "ok", "fails": 0, "since": None, "why": None}}
        save_json(state_dir() / "snapshot.json", {"hosts": [host_cpu]})
        # 1. 纯 CPU 任务 + worker 侧 lw.risk：fleetview.view 与 fleetops._probe_mine / _lw 口径完全一致
        v_b = FV.view([host_cpu], t_now, c)["servers"][1]
        self.assertEqual(v_b["state"], "job")
        self.assertEqual(v_b["work"], [{"kind": "job", "label": "cpu_only", "mb": None}])
        self.assertEqual(v_b["lw"], lw_risk)
        self.assertEqual(FO._probe_mine("b"), ("job", "cpu_only"))
        self.assertEqual(FO._lw(c["servers"][1]), lw_risk)
        # 2. 无在跑任务但 worker 侧 lw.risk=True（探针无 lw）：fleetview 透出 lw.risk，后端无 ack 拦截、带 ack 放行
        st_idle = fake_status(t=t_now, running=[], gpu_procs=[{"owner": "keepalive", "pid": 10, "mb": 500, "comm": "python"}])
        host_lw = {**host_cpu, "status": st_idle}
        save_json(state_dir() / "snapshot.json", {"hosts": [host_lw]})
        self.assertTrue(FV.view([host_lw], t_now, c)["servers"][1]["lw"]["risk"])
        seq, n = [], len(self.plat.calls)
        rem = Remote(down=0)
        self._renew_borrowed(c, rem, seq)
        self.assertIn("本地盘", FO.op()["error"])
        self.assertEqual((self.paths(n), seq), ([], []))
        self._renew_borrowed(c, rem, seq, ack=["b"])
        self.assertIsNone(FO.op()["error"])
        self.assertEqual(seq, ["start"])

    def test_borrowed_holder_gpu_job_and_host_unknown(self):
        """#332：借用中组内服务器原持有人容器内 GPU 实验（有 pid）显示 job、容器外无 pid 进程显示 unknown、纯 CPU 任务仍为 job，且借用续租仍需确认。"""
        self.sync()
        c = cfg(self.plat.url)
        c["servers"][1].update(borrow_since="2026-11-06 10:00")
        t_now = time.time()
        base = {"id": "b", "worker_up": True, "lan_off": False,
                "health": {"state": "ok", "fails": 0, "since": None, "why": None}}

        # 1. 原持有人容器内跑 GPU 实验（owner=="other", pid!=None）：借用机显示 job，自用主机口径仍为 unknown
        st_holder = fake_status(t=t_now, running=[], gpu_procs=[{"owner": "other", "pid": 42, "hpid": 4200, "mb": 8000, "comm": "python"}])
        host_holder = {**base, "status": st_holder}
        save_json(state_dir() / "snapshot.json", {"hosts": [host_holder]})
        v_holder = FV.view([host_holder], t_now, c)["servers"][1]
        self.assertEqual(v_holder["state"], "job")
        self.assertEqual(v_holder["sample"]["state"], "job")
        self.assertEqual(v_holder["work"], [{"kind": "job", "label": "python", "mb": 8000}])
        self.assertEqual(FO._probe_mine("b", borrowed=True), ("job", "python"))
        self.assertEqual(FB.worker_probe_state(host_holder)[0], "unknown")        # 自用主机口径不变
        _, is_idle, _, _, why = FO._host_lease_and_state(c["servers"][1], c, {"b": host_holder}, {})
        self.assertFalse(is_idle)
        self.assertIn("python", why)
        seq, n = [], len(self.plat.calls)
        rem = Remote(down=0)
        self._renew_borrowed(c, rem, seq)
        self.assertIn("没确认", FO.op()["error"])
        self.assertEqual((self.paths(n), seq), ([], []))

        # 2. 容器外无 pid 占卡进程（owner=="other", pid=None）：借用机显示 unknown，续租无 ack 仍拦截、带 ack 放行
        st_ext = fake_status(t=t_now, running=[], gpu_procs=[{"owner": "other", "pid": None, "hpid": 999, "mb": 6000, "comm": None}])
        host_ext = {**base, "status": st_ext}
        save_json(state_dir() / "snapshot.json", {"hosts": [host_ext]})
        v_ext = FV.view([host_ext], t_now, c)["servers"][1]
        self.assertEqual(v_ext["state"], "unknown")
        self.assertEqual(v_ext["sample"]["state"], "unknown")
        self.assertEqual(v_ext["work"], [{"kind": "unknown", "label": "宿主机 PID 999（容器里找不到）", "mb": 6000}])
        self.assertEqual(FO._probe_mine("b", borrowed=True), ("unknown", "宿主机 PID 999（容器里找不到）"))
        self._renew_borrowed(c, rem, seq)
        self.assertIn("没确认", FO.op()["error"])
        self.assertEqual((self.paths(n), seq), ([], []))
        self._renew_borrowed(c, rem, seq, ack=["b"])
        self.assertIsNone(FO.op()["error"])
        self.assertEqual(seq, ["start"])

        self._check_borrowed_cpu_job(c, base, t_now)

    def _check_borrowed_cpu_job(self, c, base, t_now):
        # 3. 纯 CPU labmon 任务在跑：仍判 job
        st_cpu = fake_status(t=t_now, running=[{"name": "cpu_only"}], gpu_procs=[{"owner": "keepalive", "pid": 10, "mb": 500, "comm": "python"}])
        host_cpu = {**base, "status": st_cpu}
        save_json(state_dir() / "snapshot.json", {"hosts": [host_cpu]})
        v_cpu = FV.view([host_cpu], t_now, c)["servers"][1]
        self.assertEqual(v_cpu["state"], "job")
        self.assertEqual(v_cpu["work"], [{"kind": "job", "label": "cpu_only", "mb": None}])
        self.assertEqual(FO._probe_mine("b", borrowed=True), ("job", "cpu_only"))

    def test_busy_server_not_probed(self):
        """正在做平台操作的服务器只有一种问法（fleetops.busy）：探测跳过它，掉线判定、自动预备、借用都按它。线程没了的不算在做。"""
        c = cfg(LOCAL_URL)
        seen = []
        with fake_op(["a", "b"]):
            self.assertEqual(FO.busy(), {"a": "renew", "b": "renew"})
            F.tick(t=10 ** 9, fetch_fn=lambda s: (seen.append(s["id"]), (None, "x"))[1], cfg=c, busy=FO.busy())
            self.assertEqual(seen, ["c"])                                      # 正在续租的服务器不探，免得记成掉线
            e = {"id": "a", "label": "A", "error": "ssh 超时", "status": None}
            O.health([e], {"a": {}}, 10 ** 9)                                    # 掉线判定自己问 fleetops.busy
            self.assertEqual((e["health"]["state"], e["health"]["why"]), ("renew", "正在续租"))   # 连不上是预期的，不算掉线
        self.assertEqual(FO.busy(), {})
        F.state_dir().mkdir(parents=True, exist_ok=True)
        (F.state_dir() / "op.json").write_text(json.dumps({"kind": "renew", "active": True, "pid": os.getpid(), "ids": ["a"]}))
        self.assertEqual(FO.busy(), {})                                        # 本进程里没有那个线程：操作已停下

    def test_stale_op(self):
        F.state_dir().mkdir(parents=True, exist_ok=True)
        (F.state_dir() / "op.json").write_text(json.dumps({"kind": "renew", "active": True, "pid": 2 ** 22 + 7, "ids": ["a"],
                                                           "steps": [{"name": "登录", "state": "run", "note": None}]}))
        op = FO.op()
        self.assertFalse(op["active"])
        self.assertIn("中途重启", op["steps"][0]["note"])
        fails = lambda: [e for e in records(cat="op") if e["kind"] == "op_fail"]
        self.assertEqual([e["host"] for e in fails()], ["a"])
        self.assertIn("续租停在「登录」：看板服务中途重启", fails()[0]["msg"])
        FO.op()
        self.assertEqual(len(fails()), 1)                                      # 只记一次
        op = self.renew(["a"], kind="ka", code=None)                           # 不再挡着新操作
        self.assertIsNone(op["error"], op)

    def submits(self, n=0):
        return [c[2] for c in self.plat.calls[n:] if c[0] == "/submitWork/addWorkTask"]

    def test_off(self):
        """关机（#632）：停了作业就从主机清单删掉这一台的登记；boot.json 留着开机参数，记 dropped（关机时刻、当时的使用人、端口、池）。
        按这台 id 记的自动续租、自动拉起与预备续租的状态一并去掉（同一个 id 开回来从头算），别的台的不动。"""
        self.sync()
        for name in ("auto_renew.json", "auto_recover.json"):
            save_json(F.state_file(name), {"skip": {"a": {"t": 1}, "b": {"t": 1}}, "tried": {"a": {"t": 1}}, "warned": {"a": 1}})
        save_json(FO.R._file(), {"res": {"a": {"t": 1}, "b": {"t": 1}}, "kept": {"a": {"end": 1}}, "done": {"a": {"t": 1}}, "wakes": []})
        op = self.renew(["a"], code=None, kind="off")
        self.assertIsNone(op["error"], op)
        self.assertEqual([x["name"] for x in op["steps"]], ["登录", "核对", "AA：停止作业"])
        self.assertIn("已从清单删掉登记", op["steps"][-1]["note"])
        self.assertEqual([p for p in self.paths() if p[0] == "/workManage/stop"], [("/workManage/stop", "j1")])
        self.assertEqual(self.hosts, [("remove", "a")])                       # 关机删掉登记
        b = FO.boot()["a"]
        self.assertNotIn("off", b)
        self.assertEqual({k: b["dropped"][k] for k in ("holder", "port", "pool")}, {"holder": "AA", "port": 15001, "pool": PRIV})
        self.assertTrue(b.get("clone"))                                        # 开机参数留着：池的模板作业照样取得到
        self.assertEqual(FB.ref(PRIV)[2], "a")
        self.assertIn("已从清单删掉登记", next(e["msg"] for e in records() if e["kind"] == "fleet_off"))
        for name in ("auto_renew.json", "auto_recover.json"):
            self.assertEqual(load_json(F.state_file(name), {}), {"skip": {"b": {"t": 1}}, "tried": {}, "warned": {}})
        rn = load_json(FO.R._file(), {})
        self.assertEqual((rn["res"], rn["kept"], rn["done"]), ({"b": {"t": 1}}, {}, {}))
        c = cfg(self.plat.url)
        c["servers"] = [s for s in c["servers"] if s["id"] != "a"]             # 主机清单真删了以后的样子
        with self.assertRaises(P.PlatformError):
            FO.start("renew", c, ids=["a"])                                    # 已删的不能续租、换人
        with self.assertRaises(P.PlatformError):
            FO.start("swap", c, ids=["a"], person="DD")

    def write_fleet_hosts(self) -> Path:
        """真的主机清单：[fleet] 段与 a、b、c 三台（带注释），连同 setUp 里的自用主机 29；fleet.conf 读出来与 cfg() 同形。"""
        hf = self.hf
        srv = "".join(f'\n# {s["holder"]} 的服务器\n[[fleet.servers]]\nid = "{s["id"]}"\nholder = "{s["holder"]}"   # 使用人\n'
                      f'ssh = "{s["ssh"]}"\nport = {s["port"]}\npool = "{s["pool"]}"\nlabel = "{s["holder"]}-卡"\n' for s in cfg(self.plat.url)["servers"])
        hf.write_text(hf.read_text() + f'\n[fleet]\nprivate_pools = ["{PRIV}"]\npublic_max = 1\nplatform = "{self.plat.url}"\nplatform_user = "u"\n'
                      f'keepalive_cmd = "KA_CALLER=labmon-fleet bash /x/ka.sh"   # 保活脚本\n' + srv)
        return hf

    def test_off_real_hosts_then_sync(self):
        """#632：关机经真的写清单（config.remove_fleet_server）删掉 a 那一块，别的块、注释原样；之后与平台核对不再报“平台上没有运行中的 AA”，
        别的对不上的照报。"""
        hf = self.write_fleet_hosts()
        self.sync()
        before = hf.read_text()
        op = self.renew(["a"], code=None, kind="off", hosts=None)
        self.assertIsNone(op["error"], op)
        block = (f'\n# AA 的服务器\n[[fleet.servers]]\nid = "a"\nholder = "AA"   # 使用人\nssh = "root@198.51.100.29"\n'
                 f'port = 15001\npool = "{PRIV}"\nlabel = "AA-卡"\n')
        self.assertIn(block, before)
        self.assertEqual(hf.read_text(), before.replace(block, "\n# AA 的服务器\n"))   # 只删这一块，块上方的注释与别的块原样
        c = F.conf()
        self.assertEqual([s["id"] for s in c["servers"]], ["b", "c"])
        self.assertIn("从清单里删了组内服务器 a", [e["msg"] for e in records() if e["kind"] == "config"])
        v = FV.view(cfg=c)
        self.assertNotIn("a", [x["id"] for x in v["servers"]])
        self.assertTrue(all("off" not in x for x in v["servers"]))
        self.assertEqual(v["quota"]["private"], 1)                             # 自用主机 29 算，删掉的 a 不算
        self.plat.jobs[0]["runningCount"] = 0                                  # 平台上 AA 已停
        FO.start("sync", c, password=lambda u: "pw", pace=0)
        for t in threading.enumerate():
            if t.name == "fleet-sync":
                t.join(10)
        issues = FO.platform_state()["issues"]
        self.assertFalse(any("AA" in m for m in issues), issues)               # 关了机的不再报“平台上没有运行中的”
        self.assertTrue(any("CC" in m and "没有运行中" in m for m in issues), issues)
        self.assertNotIn("a", FO.platform_state()["stopped"])
        # 池里最后一台关了（别的都没留内网 IP）：节点地址照样从 dropped 记的 ssh 换算出来，开新的认得出节点（#638 审查）
        ip = FO.boot()["a"]["ip"]
        F.edit_state("boot.json", lambda b: [e.pop("ip", None) for k, e in b.items() if k != "a"])
        self.assertEqual(FO.boot()["a"]["dropped"]["ssh"], "root@198.51.100.29")
        self.assertEqual(FB.ext_host(ip, F.conf()), "root@198.51.100.29")
        self.assertEqual(FB.ext_host("192.0.2.31", F.conf()), "root@198.51.100.31")

    def test_off_remove_fails_then_retry(self):
        """#638 审查：关机时删登记那步写不进清单（权限等）：作业已停，boot.json 记着 dropped.pending，登记还在；
        自动拉起不把它当异常停机，主看板下一轮 finish_drops 再删（还写不进就照旧抛出、pending 留着），删成了去掉 pending。"""
        hf = self.write_fleet_hosts()
        self.sync()
        with unittest.mock.patch.object(FO.C, "remove_fleet_server", side_effect=PermissionError("只读")):
            op = self.renew(["a"], code=None, kind="off", hosts=None)
            self.assertIn("只读", op["error"])
            self.assertIn('id = "a"', hf.read_text())
            self.assertTrue(FO.drop_pending(FO.boot()["a"]))
            ids = [x["id"] for x in FO._active_slots(F.conf(), hosts=[])[0]]
            self.assertNotIn("a", ids)                                         # 自动续租、自动拉起的候选不算它（还登记着）
            self.assertIn("b", ids)
            with self.assertRaises(PermissionError):
                FO.finish_drops()
            self.assertTrue(FO.drop_pending(FO.boot()["a"]))
        with unittest.mock.patch.object(FO, "op", return_value={"active": True, "kind": "renew"}):
            self.assertEqual(FO.finish_drops(), [])                            # 平台操作在做：这轮不动
        self.assertEqual(FO.finish_drops(), ["AA（a）已关机，从清单删掉登记"])
        self.assertEqual([s["id"] for s in F.conf()["servers"]], ["b", "c"])
        self.assertFalse(FO.drop_pending(FO.boot()["a"]))
        self.assertEqual(FO.finish_drops(), [])
        hf.write_text(hf.read_text() + f'\n[[fleet.servers]]\nid = "a"\nholder = "AA"\nssh = "root@198.51.100.29"\nport = 15001\npool = "{PRIV}"\n')
        self.assertEqual(FO.finish_drops(), [])                                # 删成以后手工登记回来的不再删
        self.assertIn("a", [s["id"] for s in F.conf()["servers"]])

    def test_migrate_off(self):
        """#632 迁移（可删）：#632 之前关机只在 boot.json 记 off、登记留着。主看板一轮里先把 off 换成 dropped（还登记着的记 pending），
        紧接着 finish_drops 删掉那一块；只认旧键，迁完不再动，手工重新登记回来的不会被再删；已不在清单里的只换键；有平台操作在做时这轮不动。"""
        hf = self.write_fleet_hosts()
        self.sync()
        F.edit_state("boot.json", lambda b: (b["a"].update(off={"t": 1000, "holder": "AA"}),
                                             b.setdefault("gone", {}).update(pool=PUB, ports={"22": "15009"}, off={"t": 900, "holder": "GG"})))
        with unittest.mock.patch.object(FO, "op", return_value={"active": True, "kind": "renew"}):
            FO.migrate_off()                                                   # 平台操作在做：这轮不动
        self.assertIn('id = "a"', hf.read_text())
        self.assertIn("off", FO.boot()["a"])
        FO.migrate_off()
        self.assertTrue(FO.drop_pending(FO.boot()["a"]))
        self.assertFalse(FO.drop_pending(FO.boot()["gone"]))
        self.assertEqual(FO.finish_drops(), ["AA（a）已关机，从清单删掉登记"])
        self.assertEqual([s["id"] for s in F.conf()["servers"]], ["b", "c"])
        b = FO.boot()
        self.assertEqual((b["a"]["dropped"], "off" in b["a"]), ({"t": 1000, "holder": "AA", "port": 15001, "pool": PRIV, "ssh": "root@198.51.100.29"}, False))
        self.assertEqual((b["gone"]["dropped"], "off" in b["gone"]), ({"t": 900, "holder": "GG", "port": 15009, "pool": PUB, "ssh": None}, False))
        self.assertEqual(FB.back_port(F.conf(), PRIV, "AA"), 15001)
        hf.write_text(hf.read_text() + f'\n[[fleet.servers]]\nid = "a"\nholder = "AA"\nssh = "root@198.51.100.29"\nport = 15001\npool = "{PRIV}"\n')
        FO.migrate_off()
        self.assertEqual(FO.finish_drops(), [])                                # 迁完不再触发：手工登记回来的不删
        self.assertIn("a", [s["id"] for s in F.conf()["servers"]])

    def test_drop_clears_platform_cache(self):
        """#640：删登记（迁移后 finish_drops 那一轮）时，上次平台核对缓存里这台的 stopped 与“某人（id）：”提示一并去掉，别的台与别的提示不动。"""
        self.write_fleet_hosts()
        self.sync()
        keep = ["平台上运行中、看板没登记：XX（pool，昨天 创建）", "CC（c）：平台上没有运行中的 CC"]
        F.edit_state("platform.json", lambda d: d.update(stopped=["a", "c"], issues=["AA（a）：平台上没有运行中的 AA", *keep]))
        F.edit_state("boot.json", lambda b: b["a"].update(off={"t": 1000, "holder": "AA"}))
        FO.migrate_off()
        self.assertEqual(FO.finish_drops(), ["AA（a）已关机，从清单删掉登记"])
        d = FO.platform_state()
        self.assertEqual((d["stopped"], d["issues"]), (["c"], keep))
        self.assertEqual(FO.job_stopped("a")[0], False)

    def test_off_gone(self):
        """连不上、平台上也没有它运行中的作业：直接删掉登记；连得上的不这样做。"""
        self.plat.jobs[0]["runningCount"] = 0
        op = self.renew(["a"], Remote(states={"a": ("keepalive", "")}), kind="off")
        self.assertIn("平台上没有运行中的 AA", op["error"])
        self.assertEqual(self.hosts, [])
        op = self.renew(["a"], Remote(states={"a": ("down", "连不上")}), kind="swap")
        self.assertIn("先点「关机」", op["error"])
        F.state_dir().mkdir(parents=True, exist_ok=True)
        save_json(F.state_file("platform.json"), {"running": [{"id": "old", "name": "AA", "pool": PRIV}, {"id": "o2", "name": "AA", "pool": PUB}]})
        op = self.renew(["a"], Remote(states={"a": ("down", "连不上")}), kind="off")
        self.assertIsNone(op["error"], op)
        self.assertEqual(op["steps"][-1]["note"], "平台上已没有它的作业，已从清单删掉登记")
        # #86：上次核对存的同名同池的行是过时的（平台上已没有），删掉，预览不再当 AA 占着；别的池同名的不动
        self.assertEqual([x["id"] for x in FO.platform_state()["running"]], ["o2"])
        self.assertEqual((self.hosts, FO.boot()["a"]["dropped"]["holder"]), ([("remove", "a")], "AA"))
        self.assertEqual([p for p in self.paths() if p[0] == "/workManage/stop"], [])

    def test_off_needs_ack(self):
        op = self.renew(["a"], Remote(states={"a": ("job", "demo_eval 评测")}), kind="off")
        self.assertIn("没确认", op["error"])
        self.assertIn("什么都没动", op["server"])
        self.assertEqual(self.paths(), [])
        self.assertEqual((self.hosts, FO.boot().get("a", {}).get("dropped")), ([], None))

    def local_disk(self, sid, gib=3.2):
        """这台本地盘开机以来 labmon 之外写了 gib GiB（#149）：组内服务器写进探测状态（样本的根盘与扫出的路径），自用主机写进工作台快照（overview._annotate 算的 lw）。"""
        root, b = {"used": gib, "total": 750.0, "fs": "overlay", "ok": True}, int(gib * 2 ** 30)
        wrote = {"t": 1, "started": 100, "since": 100, "used": b, "b": b, "n": 3, "top": [["/root/ckpt", b, 1]], "more": [0, 0]}
        if sid == "29":
            save_json(state_dir() / "snapshot.json", {"hosts": [{"id": "29", "lw": F.local_writes(root, wrote, 0)}]})
        else:
            F.state_dir().mkdir(parents=True, exist_ok=True)
            F._save_state({sid: {"sample": {"state": "keepalive", "root": root, "started": 100}, "wrote": wrote}})

    def test_local_disk_needs_ack(self):
        """本地盘开机以来 labmon 之外写了 1 GiB 以上（#149）：续租、关机、换人同一个判断，没勾「已确认」就停下、什么都没动，提示里写多少、大头在哪；
        不到 1 GiB 的照常做。"""
        self.sync()
        FB.set_person("DD", image=REG + "ubuntu:dd", run_cmd=RUN, cfg=cfg(self.plat.url))
        self.local_disk("a")
        for kind, verb in (("renew", "续租"), ("off", "关机"), ("swap", "换人")):
            op = self.renew(["a"], code=None, kind=kind, **({"person": "DD"} if kind == "swap" else {}))
            self.assertIn(f"本地盘开机以来 labmon 之外写了 3.2 GiB（/root/ckpt），{verb}会清空，要留的先挪到共享盘，选的时候没确认", op["error"])
            self.assertEqual(self.paths(), [])
        self.local_disk("a", 0.5)
        op = self.renew(["a"], code=None, kind="off")
        self.assertIsNone(op["error"], op)

    def test_local_disk_ack_renews(self):
        """勾了「已确认」照常续租；自用主机取工作台快照里的 lw，同一个判断。"""
        self.sync()
        self.local_disk("29")
        seq = []
        op = self.renew(["29"], code=None, probe_mine=lambda h: ("keepalive", ""), **self.mine_kw(seq))
        self.assertIn("本地盘开机以来 labmon 之外写了 3.2 GiB", op["error"])
        self.assertEqual((self.paths(), seq), ([], []))
        op = self.renew(["29"], code=None, ack=["29"], probe_mine=lambda h: ("keepalive", ""), **self.mine_kw(seq))
        self.assertIsNone(op["error"], op)

    def test_swap(self):
        """换人：停 AA 后立刻按 DD 存的镜像提交，沿用端口 15001，id 不变，主机清单只改 holder。"""
        self.sync()
        FB.set_person("DD", image=REG + "ubuntu:dd", run_cmd=RUN, cfg=cfg(self.plat.url))
        n = len(self.plat.calls)
        op = self.renew(["a"], code=None, kind="swap", person="DD")
        self.assertIsNone(op["error"], op)
        self.assertEqual([x["name"] for x in op["steps"]], ["登录", "核对", "AA：停止作业", "DD：提交新作业、等运行", "DD：等 ssh、开保活"])
        self.assertIn("端口 15001（沿用原端口）", op["steps"][1]["note"])
        self.assertEqual(self.paths(n), [("/workManage/stop", "j1"), ("/submitWork/addWorkTask", "DD")])
        sub = self.submits(n)[0]
        role = sub["taskRoleAddDTOList"][0]
        self.assertEqual((sub["taskName"], role["imageName"], role["taskHostPortAddDTOList"][0]["hostPort"], role["poolId"]),
                         ("DD", REG + "ubuntu:dd", "15001", "p1"))
        self.assertEqual(self.hosts, [("holder", "a", "DD", "DD")])
        b = FO.boot()["a"]
        self.assertNotIn("off", b)
        self.assertEqual((b["holder"], b["src"], b["ip"]), ("DD", "换人", "192.0.2.29"))
        self.assertEqual(op["conn"]["cmd"], "ssh -p 15001 root@198.51.100.29")
        self.assertEqual(self.remote.forgot, ["a"])
        self.assertEqual(op["servers"]["a"], {"stop_sent": True, "stopped": True, "submit_sent": True, "up": True,
                                              "job": self.plat.jobs[0]["id"], "ka": True})
        kinds = [e["kind"] for e in records()[::-1] if e["kind"] in ("op_start", "fleet_off", "fleet_boot", "op_done")]
        self.assertEqual(kinds[-4:], ["op_start", "fleet_off", "fleet_boot", "op_done"])
        # #1507：提交前基线已在停旧前提前采样，停到提交之间只查一次原作业 roles 确认终态，零额外 list 翻页
        calls = [c[0] for c in self.plat.calls[n:]]
        i, j = calls.index("/workManage/stop"), calls.index("/submitWork/addWorkTask")
        self.assertEqual(calls[i + 1:j], ["/workManage/getWorkTaskInfo/j1"])

    def test_swap_refuses(self):
        op = self.renew(["a"], Remote(states={"a": ("job", "demo_eval 评测")}), kind="swap", person="DD")
        self.assertIn("没确认", op["error"])                                   # 在跑实验：要先说好
        FB.set_person("DD", image=REG + "ubuntu:nope", run_cmd=RUN, cfg=cfg(self.plat.url))
        op = self.renew(["a"], code=None, kind="swap", person="DD")
        self.assertIn("镜像：grp/ubuntu 里没有标签 nope", op["error"])         # 换人克隆旧作业，不用模板作业；镜像要在仓库里
        self.assertIn("什么都没动", op["error"])
        self.assertEqual(self.paths(), [])
        with self.assertRaises(P.PlatformError):
            FO.start("swap", cfg(self.plat.url), ids=["a"], person="D D")      # 作业名不合法
        with self.assertRaises(P.PlatformError):
            FO.start("open", cfg(self.plat.url), pool="不认得的池", person="EE")

    def test_swap_fails_after_adopt_keeps_new(self):
        """#638 审查：换人沿用同一个 id，_adopt 已把主机清单改成 DD（新作业在跑）之后出错：不能当成“新的没登记上”把这台删掉。"""
        self.sync()
        with unittest.mock.patch.object(FO, "_clear_stopped", side_effect=OSError("写不进")):
            op = self.renew(["a"], code=None, kind="swap", person="DD")
        self.assertIn("写不进", op["error"])
        self.assertEqual(self.hosts, [("holder", "a", "DD", "DD")])               # 只改了 holder，没删 a
        self.assertNotIn("dropped", FO.boot().get("a", {}))

    def test_open_reused_id_clears_leftovers(self):
        """#632：关机删掉的那台（boot.json 记着 dropped）按原节点原端口开回来、同一个 id 重新登记：前任留在共享盘这台目录下的
        临时指令整份删掉（不只借用的）、队列只留新使用人的；dropped 去掉。新 id 的开机不碰这些。"""
        self.sync()
        F.edit_state("boot.json", lambda b: b.setdefault("29-15001", {}).update(
            pool=PRIV, dropped={"t": 1, "holder": "GG", "port": 15001, "pool": PRIV, "ssh": "root@198.51.100.29"}))
        self.plat.jobs[0]["runningCount"] = 0                                  # 原来那台 AA 已停，15001 空着
        c = cfg(self.plat.url)
        c["servers"] = [s for s in c["servers"] if s["id"] != "a"]
        calls = []
        self.hosts = []
        FO.start("open", c, ids=[], person="GG", pool=PRIV, probe=Remote().probe,
                 ssh_fn=Remote().ssh, forget_fn=Remote().forget, ssh_poll=0.01, password=lambda u: "pw", pace=0, poll=0.01, fast=0.01,
                 tcp=lambda nd, p: False, hosts=self.fake_hosts(),
                 clear_ovr=lambda hid, **k: calls.append((hid, k.get("borrow_only"), k.get("clear_queues") is not None)) or (True, "已清"))
        for t in threading.enumerate():
            if t.name == "fleet-open":
                t.join(10)
        op = FO.op()
        self.assertIsNone(op["error"], op)
        self.assertEqual(self.hosts, [("add", "29-15001", "GG", "root@198.51.100.29", 15001, PRIV, "GG")])   # GG 上次关掉的端口沿用，同一个 id
        self.assertTrue(op["conn"]["reused"])
        self.assertEqual(calls, [("29-15001", False, True)])
        self.assertNotIn("dropped", FO.boot()["29-15001"])

    def test_swap_submit_fails_then_open(self):
        """停了旧的、新的没提交成（#632）：旧的那台与关机一样删掉登记，在这个池「+ 开新的」接着开（这人上次关掉的端口优先，不再停什么）。"""
        self.sync()
        self.plat.fail["/submitWork/addWorkTask"] = "资源不足"
        op = self.renew(["a"], code=None, kind="swap", person="DD")
        self.assertIn("资源不足", op["error"])
        self.assertIn("这台从清单删掉登记", op["server"])
        self.assertIn("「+ 开新的」", op["server"])
        self.assertEqual(self.hosts, [("remove", "a")])
        self.assertEqual(FO.boot()["a"]["dropped"]["holder"], "AA")
        del self.plat.fail["/submitWork/addWorkTask"]
        c = cfg(self.plat.url)
        c["servers"] = [s for s in c["servers"] if s["id"] != "a"]             # 主机清单真删了以后的样子
        with self.assertRaises(P.PlatformError) as cm:
            FO.start("open", c, ids=["a"], person="AA", pool=PRIV)             # 关了的不能按 id 重开
        self.assertIn("只选资源池", str(cm.exception))
        n, self.hosts = len(self.plat.calls), []
        FO.start("open", c, ids=[], person="AA", pool=PRIV, probe=self.remote.probe, ssh_fn=self.remote.ssh, forget_fn=self.remote.forget,
                 ssh_poll=0.01, password=lambda u: "pw", pace=0, poll=0.01, fast=0.01, tcp=lambda nd, p: False, hosts=self.fake_hosts())
        for t in threading.enumerate():
            if t.name == "fleet-open":
                t.join(10)
        op = FO.op()
        self.assertIsNone(op["error"], op)
        self.assertEqual([x["name"] for x in op["steps"]], ["登录", "核对", "AA：提交新作业、等运行", "AA：等 ssh、开保活"])
        self.assertEqual(self.paths(n), [("/submitWork/addWorkTask", "AA")])
        self.assertEqual(self.submits(n)[0]["taskRoleAddDTOList"][0]["taskHostPortAddDTOList"][0]["hostPort"], "15001")
        self.assertEqual(self.hosts, [("add", "29-15001", "AA", "root@198.51.100.29", 15001, PRIV, "AA")])
        self.assertNotIn("dropped", FO.boot()["29-15001"])

    def test_open_new_slot(self):
        """开新的：公用池按模板作业（BB 的）开，新的人用新的人默认的镜像；端口挑 15151 起的空闲端口（15151 本机连得上，算占着），主机清单加一块。"""
        self.sync()
        FB.set_defaults(REG + "ubuntu:bb", RUN)
        op = self.renew([], code=None, kind="open", person="EE", pool=PUB)
        self.assertIn("会超", op["error"])                                     # 公用池上限 1，已开 2
        c = cfg(self.plat.url)
        c["public_max"] = 3
        self.busy = {("root@198.51.100.27", 15151)}
        self.plat.jobs[2]["port"] = "15152"                                    # 没登记的 ZZ 占着 15152（要取详情才知道）
        n = len(self.plat.calls)
        FO.start("open", c, ids=[], person="EE", pool=PUB, probe=self.remote.probe, ssh_fn=self.remote.ssh, forget_fn=self.remote.forget,
                 ssh_poll=0.01, password=lambda u: "pw", pace=0, poll=0.01, fast=0.01, tcp=lambda nd, p: (nd, p) in self.busy,
                 hosts=self.fake_hosts())
        self.hosts = []
        for t in threading.enumerate():
            if t.name == "fleet-open":
                t.join(10)
        op = FO.op()
        self.assertIsNone(op["error"], op)
        self.assertIn("jz", [c[0].rsplit("/", 1)[1] for c in self.plat.calls[n:] if c[0].startswith("/workManage/getWorkTaskInfo/")])
        sub = self.submits(n)[0]
        role = sub["taskRoleAddDTOList"][0]
        self.assertEqual((sub["taskName"], role["imageName"], role["taskHostPortAddDTOList"][0]["hostPort"]), ("EE", REG + "ubuntu:bb", "15153"))
        self.assertEqual(self.hosts, [("add", "27-15153", "EE", "root@198.51.100.27", 15153, PUB, "EE")])
        self.assertEqual((FO.boot()["27-15153"]["holder"], op["conn"]["cmd"]), ("EE", "ssh -p 15153 root@198.51.100.27"))

    def test_open_checks(self):
        """提交前逐项核对：镜像不在仓库、池里没有空卡，都什么都不动。"""
        self.sync()
        c = cfg(self.plat.url)
        FB.set_person("EE", image=REG + "ubuntu:nope", run_cmd=RUN, cfg=c)
        op = self.renew(["c"], code=None, kind="off")                          # c 在平台上没有运行中的作业：关不了
        self.assertIn("没有运行中的 CC", op["error"])
        self.plat.avail["p1"] = 0
        op = self.renew([], code=None, kind="open", person="EE", pool=PRIV)
        self.assertIn("规格：", op["error"])
        self.assertIn("镜像：grp/ubuntu 里没有标签 nope", op["error"])
        self.assertEqual(self.paths(), [])

    def test_people_and_preview(self):
        """一人一份设置：占着服务器的人读到现有作业就记进名单；新的人按新的人默认；占着服务器的不能删。"""
        self.sync()
        c = cfg(self.plat.url)
        ps = FB.people(c)
        self.assertEqual((ps["AA"]["image"], ps["AA"]["run_cmd"], ps["AA"]["slots"], ps["AA"]["saved"], ps["AA"]["src"]),
                         (REG + "ubuntu:aa", RUN, ["a"], True, "job"))
        FB.set_person("AA", REG + "ubuntu:dd", RUN, "博士生", cfg=c)
        self.assertEqual(records(who="AA")[0]["msg"], f"人员：改了 AA 的设置：镜像 {REG}ubuntu:aa → {REG}ubuntu:dd；备注 空 → 博士生")
        self.assertEqual({k: FB.people(c)["AA"][k] for k in ("image", "note", "src")}, {"image": REG + "ubuntu:dd", "note": "博士生", "src": "manual"})
        self.plat.jobs[0]["image"] = REG + "ubuntu:aa2"                     # 之后作业换了镜像：名单不跟着变
        self.sync()
        self.assertEqual(FB.people(c)["AA"]["image"], REG + "ubuntu:dd")
        with self.assertRaises(P.PlatformError):
            FB.set_person("AA", remove=True, cfg=c)                            # 还占着服务器
        for bad in (("ubuntu", RUN), (REG + "ubuntu:ee", ""), ("", RUN)):     # 镜像没写全、启动命令空、镜像空
            with self.assertRaises(P.PlatformError):
                FB.set_person("EE", *bad, cfg=c)
        self.assertEqual(FB.defaults()["run_cmd"], RUN)                       # 没存过：取各台作业里最常见的
        FB.set_defaults(REG + "ubuntu:bb", RUN)
        self.assertEqual(FB.defaults(), {"image": REG + "ubuntu:bb", "run_cmd": RUN, "saved": True})
        pv = FB.preview(c, "swap", "a", "EE", tcp=lambda n, p: True)            # 换人：原端口马上空出来，不探
        self.assertEqual((pv["port"], pv["image"], pv["run_cmd"], pv["image_src"], pv["new_person"], pv["ref"]),
                         ("15001", REG + "ubuntu:bb", RUN, "新的人默认", True, "a"))
        self.assertTrue(all(x["ok"] for x in pv["items"]), pv["items"])
        FB.set_person("EE", REG + "ubuntu:bb", RUN, cfg=c)                    # 照新的人默认存：来源记 default
        self.assertEqual(FB.people(c)["EE"]["src"], "default")
        FB.set_person("AA", REG + "ubuntu:dd", RUN, "博士", cfg=c)              # 只改备注：来源不变
        self.assertEqual(FB.people(c)["AA"]["src"], "manual")
        FB.set_person("EE", REG + "ubuntu:zz", RUN, cfg=c)
        pv = FB.preview(c, "open", None, "EE", PUB, tcp=lambda n, p: p == 15151)
        self.assertEqual((pv["port"], pv["sid"], pv["image"], pv["image_src"]), ("15152", "27-15152", REG + "ubuntu:zz", "这人的设置"))
        self.assertFalse(next(x for x in pv["items"] if x["item"] == "配额")["ok"])   # 公用池上限 1
        FB.set_person("EE", remove=True, cfg=c)                                # 没占服务器：能删，删了回到其他作业名之外
        self.assertNotIn("EE", FB.people(c))
        v = FO.view(c)
        self.assertEqual((v["pools"][PUB]["ref"], v["pools"][PUB]["nodes"], v["defaults"]["image"]), ("b", ["root@198.51.100.27"], REG + "ubuntu:bb"))

    def test_people_groups(self):
        """名单：我与工作台（存过的、占着服务器的）；平台上没登记的作业名（ZZ、已停的 HH）不列。"""
        self.sync()
        c = cfg(self.plat.url)
        FB.set_person("EE", REG + "ubuntu:aa", RUN, "新来的", cfg=c)
        ps = FB.people(c)
        self.assertEqual(set(ps), {"ALICE", "AA", "BB", "CC", "EE"})
        from labmon import users as U
        self.me()
        self.assertEqual(U.person_of("alice"), ("ALICE", None))
        self.assertEqual(U.person_of("ee"), (None, None))                    # 没开账号：不按同名去猜（#19）
        self.assertNotIn("me", ps["ALICE"])
        self.assertEqual((ps["ALICE"]["slots"], ps["ALICE"]["image"], ps["ALICE"]["src"]), (["29"], REG + "pt:1", "job"))
        self.assertEqual((ps["CC"]["image"], ps["CC"]["saved"]), (None, False))   # 占着服务器、还没读到作业：先列出来
        self.assertEqual(FB.job_name("ALICE", FB.taken_jobs(c)), "ALICE-2")
        self.assertEqual(FB.job_name("ALICE", FB.taken_jobs(c, "ALICE")), "ALICE")
        self.assertEqual(FB.job_name("EE", FB.taken_jobs(c)), "EE")
        pv = FB.preview(c, "swap", "a", "ALICE", tcp=lambda n, p: True, account="alice")
        self.assertEqual((pv["job"], pv["name"], pv["mine"], pv["image"], pv["image_src"]), ("ALICE-2", "ALICE-2", True, REG + "pt:1", "这人的设置"))
        self.assertIn("自用", pv["after"])
        self.assertIn("加了后缀", pv["items"][0]["note"])
        pv = FB.preview(c, "swap", "29", "DD", tcp=lambda n, p: True)          # 自己的服务器换给别人
        self.assertEqual((pv["port"], pv["job"]), ("15155", "DD"))
        self.assertIn("已归还", pv["after"])
        pv = FB.preview(c, "swap", "a", "CC", tcp=lambda n, p: True)            # CC 还没读到作业：镜像那项提示先核对
        self.assertIsNone(next(x for x in pv["items"] if x["item"] == "镜像")["ok"])

    def test_swap_to_me(self):
        """换给自己：作业名加后缀 ALICE-2、用自己作业的镜像，组内服务器里这台去掉，接成自用主机。"""
        self.sync()
        n = len(self.plat.calls)
        c = cfg(self.plat.url)
        self.me()
        self.assertTrue(FB.preview(c, "swap", "a", "ALICE", account="alice")["mine"])
        self.assertFalse(FB.preview(c, "swap", "a", "ALICE", account="another")["mine"])
        op = self.renew(["a"], code=None, kind="swap", person="ALICE", account="alice")
        self.assertIsNone(op["error"], op)
        sub = self.submits(n)[0]
        role = sub["taskRoleAddDTOList"][0]
        self.assertEqual((sub["taskName"], role["imageName"], role["taskHostPortAddDTOList"][0]["hostPort"]), ("ALICE-2", REG + "pt:1", "15001"))
        self.assertEqual(self.hosts, [("remove", "a"), ("add_mine", "a", "ALICE-2", "root@198.51.100.29", 15001, PRIV, "a（自用）", "ALICE")])
        self.assertTrue(op["conn"]["mine"])
        self.assertEqual((FO.boot()["a"]["holder"], FO.boot()["a"]["job"]), ("ALICE", "ALICE-2"))

    def test_sync_records_stopped_and_renew_clears_it(self):
        """#171：与平台核对把无运行中同名同池作业的记入 platform.json['stopped']（端口不对不算不在运行）；
        job_stopped 校验 after 与 down_since - SYNC_GRACE_S；续租新作业起来后从 stopped 移除。"""
        self.plat.jobs[1]["port"] = "19999"                                    # b 在运行但端口对不上：不算 stopped
        op = self.sync()
        self.assertIsNone(op["error"], op)
        pf = FO.platform_state()
        self.assertEqual(pf["stopped"], ["c"])                                 # 只有 c 无运行中作业；a 正常、b 端口不对均不在 stopped
        pt = pf["t"]
        self.assertEqual(FO.job_stopped("c", after=pt - 10, down_since=pt - 5), (True, pt))
        self.assertEqual(FO.job_stopped("c", after=pt - 10, down_since=pt + 120), (True, pt))      # 300s 容错内
        self.assertEqual(FO.job_stopped("c", after=pt + 1, down_since=pt), (False, None))          # 核对早于借来
        self.assertEqual(FO.job_stopped("c", after=pt - 1000, down_since=pt + 400), (False, None)) # 核对早于掉线前 300s
        self.assertEqual(FO.job_stopped("b", after=pt - 10, down_since=pt), (False, None))
        # c 续租重开（克隆已停的旧作业）后从 stopped 移除
        self.plat.jobs.append({"id": "jc0", "taskName": "CC", "poolName": PUB, "createTime": "2026-11-01 09:00:00",
                               "runningCount": 0, "port": "15003", "image": REG + "ubuntu:bb"})
        self.plat.jobs[1]["runningCount"] = 0                                  # 公用池空出名额（public_max=1）
        self.plat.jobs[2]["runningCount"] = 0
        op = self.renew(["c"], code=None)
        self.assertIsNone(op["error"], op)
        self.assertNotIn("c", FO.platform_state().get("stopped") or [])

    def test_swap_from_me(self):
        """自己的服务器换给别人：worker 有任务在跑就不动；否则停 ALICE，标成归还，组内服务器加一台。"""
        self.sync()
        op = self.renew(["29"], code=None, kind="swap", person="DD", ack=["29"], probe_mine=lambda h: ("job", "r9 第 3 条"))
        self.assertIn("先在主机页暂停队列", op["error"])
        self.assertEqual(self.paths(), [])
        n = len(self.plat.calls)
        op = self.renew(["29"], code=None, kind="swap", person="DD", probe_mine=lambda h: ("keepalive", ""))
        self.assertIsNone(op["error"], op)
        self.assertEqual(self.paths(n), [("/workManage/stop", "jx"), ("/submitWork/addWorkTask", "DD")])
        self.assertEqual(self.submits(n)[0]["taskRoleAddDTOList"][0]["taskHostPortAddDTOList"][0]["hostPort"], "15155")
        self.assertEqual(self.hosts, [("return_mine", "29"), ("add", "29-15155", "DD", "root@198.51.100.29", 15155, PRIV, "DD")])
        self.assertNotIn("29", FO.boot())
        self.assertEqual(FO.boot()["29-15155"]["holder"], "DD")

    def test_off_mine(self):
        self.sync()
        op = self.renew(["29"], code=None, kind="off", probe_mine=lambda h: ("idle", ""))
        self.assertIsNone(op["error"], op)
        self.assertEqual(self.hosts, [("return_mine", "29")])
        self.assertNotIn("dropped", FO.boot().get("29", {}))

    def test_off_mine_already_stopped_clears_waiting_and_renewal(self):
        self.sync()
        self.plat.jobs[3].update(runningCount=0, status="5")
        save_json(F.state_file("auto_recover.json"), {"retry": {"29": {"kind": "pool_full"}},
                  "platform_fault": {"29": {"t": 1}}, "cooldown": {"29": {"until": 100}}})
        save_json(F.state_file("auto_renew.json"), {"skip": {"29": {}, "a": {}}})
        op = self.renew(["29"], kind="off", code=None, probe_mine=lambda h: ("down", "offline"),
                        hosts=FO._host_edits(time.time))
        self.assertIsNone(op["error"], op)
        self.assertIn("归还", op["steps"][-1]["note"])
        self.assertIn("returned =", self.hf.read_text())
        self.assertFalse(FB.mine(cfg(self.plat.url)))
        self.assertNotIn("29", FO.recover_view(cfg(self.plat.url))["progress"])
        self.assertNotIn("29", FO.auto_recover_state()["cooldown"])
        self.assertEqual(FO.auto_renew_state()["skip"], {"a": {}})
        self.assertNotIn("jx", {x["id"] for x in FO.platform_state()["running"]})
        self.assertFalse(self.paths())

    def test_off_mine_requires_down_and_complete_unambiguous_history(self):
        self.sync()
        old = self.plat.jobs[3]
        old.update(runningCount=0, status="5")
        for state, complete, status in (("idle", True, "5"), ("down", False, "5"), ("down", True, "unknown")):
            with self.subTest(state=state, complete=complete, status=status):
                inv = P.JobInventory([dict(old, status=status)], complete, 1)
                with unittest.mock.patch.object(P, "job_inventory", return_value=inv):
                    op = self.renew(["29"], kind="off", probe_mine=lambda h: (state, ""))
                self.assertTrue(op["error"], op)
                self.assertEqual(self.hosts, [])
        self.assertFalse(self.paths())

    def test_off_mine_rejects_list_and_role_disagreement(self):
        self.sync()
        old = self.plat.jobs[3]
        for running, role in ((1, "5"), (0, "1")):
            with self.subTest(running=running, role=role):
                old.update(runningCount=running, roles=[{"status": role, "portMap": {"22": old["port"]}}])
                op = self.renew(["29"], kind="off", probe_mine=lambda h: ("down", "offline"))
                self.assertTrue(op["error"], op)
                self.assertFalse(self.hosts)
                self.assertFalse(self.paths())

    def test_off_mine_without_binding_uses_complete_history(self):
        self.plat.jobs.pop(3)
        op = self.renew(["29"], kind="off", probe_mine=lambda h: ("down", "offline"))
        self.assertIsNone(op["error"], op)
        self.assertEqual(self.hosts, [("return_mine", "29")])
        self.assertFalse(self.paths())

    def test_reopen_for_me_after_off(self):
        """自用主机关了再给自己开新的（11-09）：平台账号只写在已归还的自用主机上也能登录；上次核对存的运行中作业里删掉已停的 ALICE，
        作业名不加后缀；端口沿用已归还那台的 15155；新作业仍接成自用主机。"""
        self.sync()
        op = self.renew(["29"], code=None, kind="off", probe_mine=lambda h: ("idle", ""))
        self.assertIsNone(op["error"], op)
        self.hf.write_text(
            f'[[hosts]]\nid = "29"\nreturned = "2026-11-09 18:23"\nssh = "root@198.51.100.29"\nport = 15155\n'
            f'platform = "{self.plat.url}"\nplatform_user = "u"\nplatform_job = "ALICE"\nplatform_pool = "{PRIV}"\n')
        c = cfg(self.plat.url)
        del c["platform"], c["platform_user"]
        self.assertEqual((FO.platform_conf(c), F.legacy_person(c)), ((self.plat.url, "u"), "ALICE"))
        self.assertNotIn("ALICE", FB.taken_jobs(c))
        pv = FB.preview(c, "open", None, "ALICE", PRIV, tcp=lambda n, p: False, account=self.me())
        self.assertEqual((pv["job"], pv["port"], pv["mine"]), ("ALICE", "15155", True))
        self.assertIn("沿用上次的端口", next(x for x in pv["items"] if x["item"] == "端口")["note"])
        self.assertIn("恢复已归还的自用主机 29", pv["after"])                  # #86：会恢复那一块，不是“加一台”
        n = len(self.plat.calls)
        self.hosts = []
        FO.start("open", c, ids=[], person="ALICE", pool=PRIV, probe=self.remote.probe, ssh_fn=self.remote.ssh, forget_fn=self.remote.forget,
                 ssh_poll=0.01, password=lambda u: "pw", pace=0, poll=0.01, fast=0.01, tcp=lambda nd, p: False, hosts=self.fake_hosts(), account="alice")
        for t in threading.enumerate():
            if t.name == "fleet-open":
                t.join(10)
        op = FO.op()
        self.assertIsNone(op["error"], op)
        sub = self.submits(n)[0]
        self.assertEqual((sub["taskName"], sub["taskRoleAddDTOList"][0]["taskHostPortAddDTOList"][0]["hostPort"]), ("ALICE", "15155"))
        self.assertEqual(self.hosts[-1][:4], ("add_mine", "29-15155", "ALICE", "root@198.51.100.29"))

    def test_reopen_for_other_reuses_port(self):
        """给别人开新的（11-09）：这人在这个池里上次关掉的那台的端口优先沿用（AA 关掉的 a 在 15001），别的人照常挑最小的空闲端口。"""
        self.sync()
        op = self.renew(["a"], code=None, kind="off", ack=["a"])
        self.assertIsNone(op["error"], op)
        self.assertEqual(self.hosts, [("remove", "a")])
        c = cfg(self.plat.url)
        c["servers"] = [s for s in c["servers"] if s["id"] != "a"]             # 登记删了：端口从 boot.json 的 dropped 取
        self.assertEqual(FB.back_port(c, PRIV, "AA"), 15001)
        self.assertIsNone(FB.back_port(c, PUB, "AA"))
        pv = FB.preview(c, "open", None, "AA", PRIV, tcp=lambda n, p: False)
        self.assertEqual((pv["job"], pv["port"]), ("AA", "15001"))
        self.assertNotEqual(FB.preview(c, "open", None, "DD", PRIV, tcp=lambda n, p: False)["port"], "15001")
        FB._TCP.clear()
        pv = FB.preview(c, "open", None, "AA", PRIV, tcp=lambda n, p: p == 15001)     # 上次的端口有东西在听：照常往后挑
        self.assertNotIn(pv["port"], ("15001", None))
        self.assertIn("上次的端口 15001 被占，改用 %s" % pv["port"], next(x for x in pv["items"] if x["item"] == "端口")["note"])   # #86：说明里写上次那个

    def test_reopen_for_me_forgets_own_known_hosts(self):
        """给自己开回来、端口沿用（急修 69a0541 的事后审查）：同一 ssh 与端口恢复已归还的那台自用主机，新容器的主机密钥与旧的不同，
        它拉起 worker 用的那份 known_hosts（fleetboot.mine 给，这里写在主机清单里）里旧容器的条目也要删（与续租同口径），
        不然看板拉起 worker 被 accept-new 拒连。主机清单用真的改写（关机标归还、开回来恢复那一块）。"""
        self.hf.write_text(
            f'[[hosts]]\nid = "29"\nssh = "root@198.51.100.29"\nport = 15155\nknown_hosts = "/x/kh"\n'
            f'platform_job = "ALICE"\nplatform_pool = "{PRIV}"\n')
        self.sync()
        op = self.renew(["29"], code=None, kind="off", probe_mine=lambda h: ("idle", ""), hosts=None)
        self.assertIsNone(op["error"], op)
        self.assertEqual(C.active_hosts(), [])
        got, sshed = [], []

        def ssh_fn(s, remote, input=None, timeout=60):
            sshed.append(s.get("known_hosts"))
            return self.remote.ssh(s, remote, input, timeout)
        FO.start("open", cfg(self.plat.url), ids=[], person="ALICE", pool=PRIV, probe=self.remote.probe, ssh_fn=ssh_fn,
                 forget_fn=lambda s: got.append(dict(s)), ssh_poll=0.01, password=lambda u: "pw", pace=0, poll=0.01, fast=0.01,
                 tcp=lambda nd, p: False, account=self.me())
        for t in threading.enumerate():
            if t.name == "fleet-open":
                t.join(10)
        op = FO.op()
        self.assertIsNone(op["error"], op)
        h = next(x for x in C.active_hosts() if x["id"] == "29")                 # 恢复了已归还的那一块
        self.assertEqual((h["port"], h["platform_job"]), (15155, "ALICE"))
        self.assertEqual([(s["id"], s["ssh"], s["port"], s.get("known_hosts")) for s in got], [("29", "root@198.51.100.29", 15155, "/x/kh")])
        # 等 ssh、开保活也用这一项（#109）：长连接由它建起，新密钥记进拉起 worker 与实验会话裸 ssh 用的那份，不记进状态目录
        self.assertTrue(sshed and set(sshed) == {"/x/kh"}, sshed)

    def test_swap_mine_other_process_with_ack(self):
        """自用主机上有 labmon 之外的 GPU 进程（fleetboot.mine 归 unknown）：换人、关机提示写清是外来进程，勾「已说好」就放行（以前永远做不了）。"""
        self.sync()
        snap = {"hosts": [{"id": "29", "status": fake_status(gpu_procs=[{"owner": "other", "comm": "python", "mb": 900}])}]}
        save_json(state_dir() / "snapshot.json", snap)
        self.assertEqual(FO._probe_mine("29"), ("unknown", "python"))
        op = self.renew(["29"], code=None, kind="swap", person="DD")
        self.assertIn("有 labmon 之外的 GPU 进程（python）", op["error"])
        self.assertEqual(self.paths(), [])
        n = len(self.plat.calls)
        op = self.renew(["29"], code=None, kind="off", ack=["29"])
        self.assertIsNone(op["error"], op)
        self.assertEqual(self.paths(n), [("/workManage/stop", "jx")])
        self.assertEqual(FO._probe_mine("nope"), (None, "没探到"))

    def test_other_admin_gets_own_host(self):
        self.sync()
        c = cfg(self.plat.url)
        FB.set_person("EE", REG + "ubuntu:aa", RUN, cfg=c)
        self.assertTrue(FB.preview(c, "swap", "a", "EE", account=self.me("ee", "EE"))["mine"])
        op = self.renew(["a"], code=None, kind="swap", person="EE", account="ee")
        self.assertIsNone(op["error"], op)
        self.assertTrue(op["conn"]["mine"])
        self.assertEqual(self.hosts[-1][-1], "EE")

    def test_session_restore(self):
        self.sync()
        tok, uid = FO.SESS["cli"].token, FO.SESS["cli"].user_id
        FO.logout()
        self.assertFalse(FO.session()["logged_in"])
        FO.SESS["tried"] = False
        saved = P.load_session

        def fake(base, user, now=None):
            cli = P.Client(base)
            cli.token, cli.user_id = tok, uid
            return cli, 1
        P.load_session = fake
        try:
            with unittest.mock.patch.object(F, "conf", lambda *a: cfg(self.plat.url)):
                self.assertTrue(FO.session()["logged_in"])                     # 服务重启后从钥匙串接着用
            op = self.sync(code=None)
            self.assertIsNone(op["error"], op)
        finally:
            P.load_session = saved
        self.assertEqual(P.token_exp("x.eyJleHAiOjE3OTM5MDAwMDB9.y"), 1793900000.0)
        self.assertEqual(P.token_exp("bad", 100), 100 + P.TOKEN_TTL)

    def _multi_spec_pub(self, avail_a=1, avail_b=2):
        """公用池配两个物理节点规格（nodeA→.27，nodeB→.28），BB 的作业在 nodeA 上。"""
        self.plat.specs[PID[PUB]] = [
            {"specificationId": "sA", "specificationName": "nodeA-1GPU", "quantityAvailable": avail_a, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0},
            {"specificationId": "sB", "specificationName": "nodeB-1GPU", "quantityAvailable": avail_b, "specificationAmount": 4, "isSchedule": 0, "queueNum": 0},
        ]
        self.plat.spec_ip = {"sA": "192.0.2.27", "sB": "192.0.2.28"}
        next(j for j in self.plat.jobs if j["id"] == "j2")["spec"] = "sA"
        next(j for j in self.plat.jobs if j["id"] == "jz")["spec"] = "sA"

    def test_open_and_swap_choose_spec(self):
        """开机（开新的）与换人可选规格：缺省沿用原规格，改选后提交带新的 specificationId 并落到新节点。"""
        self._multi_spec_pub(avail_a=1, avail_b=2)
        self.sync()
        c = cfg(self.plat.url)
        c["public_max"] = 4
        v = FO.view(c)
        self.assertEqual(v["boot"]["b"]["spec"], "sA")
        self.assertEqual([x["specificationId"] for x in v["pools"][PUB]["specs"]], ["sA", "sB"])
        FB.set_defaults(REG + "ubuntu:bb", RUN)
        # 预览：默认原规格 sA，可改选 sB
        pv_def = FB.preview(c, "open", None, "EE", PUB, tcp=lambda n, p: False)
        self.assertEqual((pv_def["spec"], pv_def["orig_spec"], pv_def["spec_name"]), ("sA", "sA", "nodeA-1GPU"))
        pv_b = FB.preview(c, "open", None, "EE", PUB, tcp=lambda n, p: False, spec="sB")
        self.assertEqual((pv_b["spec"], pv_b["orig_spec"], pv_b["spec_name"], pv_b["sid"]), ("sB", "sA", "nodeB-1GPU", None))
        self.assertTrue(all(x["ok"] for x in pv_b["items"]), pv_b["items"])
        # 开新的选 sB：提交带 sB，落到 192.0.2.28 → 新 id 28-15151
        self.remote = Remote()
        n = len(self.plat.calls)
        self.hosts = []
        FO.start("open", c, ids=[], person="EE", pool=PUB, spec="sB", probe=self.remote.probe, ssh_fn=self.remote.ssh,
                 forget_fn=self.remote.forget, ssh_poll=0.01, password=lambda u: "pw", pace=0, poll=0.01, fast=0.01,
                 tcp=lambda nd, p: False, hosts=self.fake_hosts())
        for t in threading.enumerate():
            if t.name == "fleet-open":
                t.join(10)
        op = FO.op()
        self.assertIsNone(op["error"], op)
        self.assertEqual(self.submits(n)[0]["taskRoleAddDTOList"][0]["specificationId"], "sB")
        self.assertEqual(self.hosts, [("add", "28-15151", "EE", "root@198.51.100.28", 15151, PUB, "EE")])
        self.assertEqual((op["conn"]["sid"], op["conn"]["cmd"], op["conn"]["spec"]), ("28-15151", "ssh -p 15151 root@198.51.100.28", "nodeB-1GPU"))
        self.assertEqual(FO.view(c)["boot"]["28-15151"]["spec"], "sB")
        # 换人改选 sB：停 b（sA）后按 sB 开给 DD，主机清单新加 28-15002、删旧 b
        FB.set_person("DD", REG + "ubuntu:dd", RUN, cfg=c)
        n = len(self.plat.calls)
        self.hosts = []
        FO.start("swap", c, ids=["b"], person="DD", spec="sB", ack=[], probe=self.remote.probe, ssh_fn=self.remote.ssh,
                 forget_fn=self.remote.forget, ssh_poll=0.01, password=lambda u: "pw", pace=0, poll=0.01, fast=0.01,
                 tcp=lambda nd, p: False, hosts=self.fake_hosts())
        for t in threading.enumerate():
            if t.name == "fleet-swap":
                t.join(10)
        op = FO.op()
        self.assertIsNone(op["error"], op)
        self.assertEqual(self.submits(n)[0]["taskRoleAddDTOList"][0]["specificationId"], "sB")
        self.assertEqual(self.hosts, [("add", "28-15002", "DD", "root@198.51.100.28", 15002, PUB, "DD"), ("remove", "b")])
        self.assertNotIn("b", FO.boot())
        self.assertEqual(FO.view(c)["boot"]["28-15002"]["spec"], "sB")
        # 开机不再按 id 重开一台（关了机的已删掉登记，#632）：预览与开始都只收资源池
        with self.assertRaises(P.PlatformError):
            FB.preview(c, "open", "c", "CC", PUB, tcp=lambda n, p: False, spec="sA")
        with self.assertRaises(P.PlatformError):
            FO.start("open", c, ids=["c"], person="CC", spec="sA")

    def test_spec_unavailable_blocks_and_same_spec_freed(self):
        """目标规格无空位时（开新的、换人改选规格、换节点）预览与提交前均拦截、平台上什么都不动；换人沿用原规格空位 0 仍放行（freed=True）。"""
        self._multi_spec_pub(avail_a=0, avail_b=0)
        self.sync()
        c = cfg(self.plat.url)
        c["public_max"] = 4
        FB.set_person("DD", REG + "ubuntu:dd", RUN, cfg=c)
        # 预览：换人改选无空位的 sB → 规格 ok=False；沿用原规格 sA → freed=True，规格 ok=True；换节点选 sB → ok=False；未知规格 → ok=False
        pv_swap_b = FB.preview(c, "swap", "b", "DD", tcp=lambda n, p: False, spec="sB")
        self.assertFalse(next(x for x in pv_swap_b["items"] if x["item"] == "规格")["ok"])
        pv_swap_a = FB.preview(c, "swap", "b", "DD", tcp=lambda n, p: False)
        self.assertTrue(next(x for x in pv_swap_a["items"] if x["item"] == "规格")["ok"])
        pv_move_b = FB.preview(c, "move", "b", tcp=lambda n, p: False, spec="sB")
        self.assertFalse(next(x for x in pv_move_b["items"] if x["item"] == "规格")["ok"])
        pv_bad = FB.preview(c, "open", None, "DD", PUB, tcp=lambda n, p: False, spec="nope")
        bad_item = next(x for x in pv_bad["items"] if x["item"] == "规格")
        self.assertFalse(bad_item["ok"])
        self.assertIn("池里没有规格 nope", bad_item["note"])
        # 提交前实时核对：swap 改选 sB（空 0）与 move 选 sB（空 0）均拒绝，平台上什么都不动
        self.remote = Remote()
        for kind, kw in (("swap", {"person": "DD", "spec": "sB"}), ("move", {"spec": "sB"})):
            n = len(self.plat.calls)
            self.hosts = []
            FO.start(kind, c, ids=["b"], ack=[], probe=self.remote.probe, ssh_fn=self.remote.ssh, forget_fn=self.remote.forget,
                     ssh_poll=0.01, password=lambda u: "pw", pace=0, poll=0.01, fast=0.01, tcp=lambda nd, p: False, hosts=self.fake_hosts(), **kw)
            for t in threading.enumerate():
                if t.name == f"fleet-{kind}":
                    t.join(10)
            op = FO.op()
            self.assertIn("规格：nodeB-1GPU", op["error"])
            self.assertIn("什么都没动", op["error"])
            self.assertEqual(self.paths(n), [])
        # swap 沿用原规格 sA（空 0，但停旧释放同规格）：照常放行
        n = len(self.plat.calls)
        self.hosts = []
        FO.start("swap", c, ids=["b"], person="DD", ack=[], probe=self.remote.probe, ssh_fn=self.remote.ssh, forget_fn=self.remote.forget,
                 ssh_poll=0.01, password=lambda u: "pw", pace=0, poll=0.01, fast=0.01, tcp=lambda nd, p: False, hosts=self.fake_hosts())
        for t in threading.enumerate():
            if t.name == "fleet-swap":
                t.join(10)
        op = FO.op()
        self.assertIsNone(op["error"], op)
        self.assertEqual(self.paths(n), [("/workManage/stop", "j2"), ("/submitWork/addWorkTask", "DD")])

    def test_move_server_changes_id_port(self):
        """组内服务器同池换节点：先停后开换规格，主机清单新加删旧，原端口空闲时沿用、目标节点被占时改挑空闲端口，给新连接命令。"""
        hf = self.hf
        hf.write_text(
            f'[[hosts]]\nid = "29"\nssh = "root@198.51.100.29"\nport = 15155\nplatform_job = "ALICE"\nplatform_pool = "{PRIV}"\n\n'
            f'[fleet]\nprivate_pools = ["{PRIV}"]\npublic_max = 4\nplatform = "{self.plat.url}"\nplatform_user = "u"\n'
            f'keepalive_cmd = "KA_CALLER=labmon-fleet bash /x/ka.sh"\n\n'
            f'[[fleet.servers]]\nid = "a"\nholder = "AA"\nssh = "root@198.51.100.29"\nport = 15001\npool = "{PRIV}"\n\n'
            f'[[fleet.servers]]\nid = "27-15002"\nholder = "BB"\nssh = "root@198.51.100.27"\nport = 15002\npool = "{PUB}"\n'
        )
        self._multi_spec_pub(avail_a=1, avail_b=2)
        c = F.conf()
        FO.start("sync", c, password=lambda u: "pw", pace=0)
        for t in threading.enumerate():
            if t.name == "fleet-sync":
                t.join(10)
        self.assertIsNone(FO.op()["error"])
        # 第一次换节点：27-15002 → sB（28），原端口 15002 在 28 空闲 → 28-15002
        self.remote = Remote()
        n = len(self.plat.calls)
        FO.start("move", F.conf(), ids=["27-15002"], spec="sB", ack=[], probe=self.remote.probe, ssh_fn=self.remote.ssh,
                 forget_fn=self.remote.forget, ssh_poll=0.01, password=lambda u: "pw", pace=0, poll=0.01, fast=0.01, tcp=lambda nd, p: False)
        for t in threading.enumerate():
            if t.name == "fleet-move":
                t.join(10)
        op = FO.op()
        self.assertIsNone(op["error"], op)
        self.assertEqual([x["name"] for x in op["steps"]], ["登录", "核对", "BB：停止作业", "BB：提交新作业、等运行", "BB：等 ssh、开保活"])
        self.assertEqual(self.paths(n), [("/workManage/stop", "j2"), ("/submitWork/addWorkTask", "BB")])
        self.assertEqual(self.submits(n)[0]["taskRoleAddDTOList"][0]["specificationId"], "sB")
        srvs = {s["id"]: s for s in F.conf()["servers"]}
        self.assertNotIn("27-15002", srvs)
        self.assertIn("28-15002", srvs)
        self.assertEqual((srvs["28-15002"]["holder"], srvs["28-15002"]["ssh"], srvs["28-15002"]["port"]),
                         ("BB", "root@198.51.100.28", 15002))
        self.assertNotIn("27-15002", FO.boot())
        self.assertEqual((FO.boot()["28-15002"]["src"], FO.view()["boot"]["28-15002"]["spec"]), ("换节点", "sB"))
        self.assertEqual((op["conn"]["sid"], op["conn"]["cmd"], op["conn"]["spec"]), ("28-15002", "ssh -p 15002 root@198.51.100.28", "nodeB-1GPU"))
        evs = records(who="BB")
        self.assertTrue(any(e["kind"] == "fleet_boot" and "换节点" in e["msg"] and "原节点 27-15002" in e["msg"] for e in evs), evs)
        # 第二次换节点：28-15002 → sA（27），但 27 上 15002 被占 → 自动挑 15151，id 变 27-15151
        n = len(self.plat.calls)
        FO.start("move", F.conf(), ids=["28-15002"], spec="sA", ack=[], probe=self.remote.probe, ssh_fn=self.remote.ssh,
                 forget_fn=self.remote.forget, ssh_poll=0.01, password=lambda u: "pw", pace=0, poll=0.01, fast=0.01,
                 tcp=lambda nd, p: (nd, p) == ("root@198.51.100.27", 15002))
        for t in threading.enumerate():
            if t.name == "fleet-move":
                t.join(10)
        op = FO.op()
        self.assertIsNone(op["error"], op)
        self.assertEqual(self.submits(n)[0]["taskRoleAddDTOList"][0]["taskHostPortAddDTOList"][0]["hostPort"], "15151")
        srvs = {s["id"]: s for s in F.conf()["servers"]}
        self.assertNotIn("28-15002", srvs)
        self.assertIn("27-15151", srvs)
        self.assertEqual(op["conn"]["cmd"], "ssh -p 15151 root@198.51.100.27")

    def test_move_mine_host_by_other_admin_keeps_mine(self):
        """自用主机换节点（哪怕由另一管理员操作）：仍保持原持有人的自用主机；旧台标归还、last_mine 指向旧台；worker 在跑时拒绝。"""
        hf = self.hf
        hf.write_text(
            f'[[hosts]]\nid = "27-15155"\nssh = "root@198.51.100.27"\nport = 15155\nworker = "auto"\n'
            f'platform_holder = "ALICE"\nplatform_job = "ALICE"\nplatform_pool = "{PUB}"\n\n'
            f'[fleet]\nprivate_pools = ["{PRIV}"]\npublic_max = 4\nplatform = "{self.plat.url}"\nplatform_user = "u"\n'
            f'keepalive_cmd = "KA_CALLER=labmon-fleet bash /x/ka.sh"\n\n'
            f'[[fleet.servers]]\nid = "b"\nholder = "BB"\nssh = "root@198.51.100.27"\nport = 15002\npool = "{PUB}"\n'
        )
        next(j for j in self.plat.jobs if j["id"] == "jx").update(poolName=PUB, spec="sA")
        self._multi_spec_pub(avail_a=1, avail_b=2)
        bob = self.me("bob", "BOB")
        c = F.conf()
        FO.start("sync", c, password=lambda u: "pw", pace=0)
        for t in threading.enumerate():
            if t.name == "fleet-sync":
                t.join(10)
        # 另一管理员 bob 预览 ALICE 的自用主机换节点：mine 仍为 True
        pv = FB.preview(F.conf(), "move", "27-15155", tcp=lambda n, p: False, account=bob, spec="sB")
        self.assertTrue(pv["mine"])
        self.assertEqual((pv["person"], pv["spec"], pv["orig_spec"]), ("ALICE", "sB", "sA"))
        # worker 有任务在跑：即使勾 ack 也拒绝
        self.remote = Remote()
        FO.start("move", F.conf(), ids=["27-15155"], spec="sB", ack=["27-15155"], account=bob,
                 probe_mine=lambda h: ("job", "exp1"), ssh_fn=self.remote.ssh, forget_fn=self.remote.forget,
                 ssh_poll=0.01, password=lambda u: "pw", pace=0, poll=0.01, fast=0.01, tcp=lambda nd, p: False)
        for t in threading.enumerate():
            if t.name == "fleet-move":
                t.join(10)
        self.assertIn("先在主机页暂停队列", FO.op()["error"])
        # 空闲时由 bob 触发换节点：旧 27-15155 标归还，新 28-15155 仍归 ALICE 为自用主机，last_mine 指向 27-15155
        n = len(self.plat.calls)
        FO.start("move", F.conf(), ids=["27-15155"], spec="sB", ack=[], account=bob,
                 probe_mine=lambda h: ("keepalive", ""), ssh_fn=self.remote.ssh, forget_fn=self.remote.forget,
                 ssh_poll=0.01, password=lambda u: "pw", pace=0, poll=0.01, fast=0.01, tcp=lambda nd, p: False)
        for t in threading.enumerate():
            if t.name == "fleet-move":
                t.join(10)
        op = FO.op()
        self.assertIsNone(op["error"], op)
        self.assertEqual(self.paths(n), [("/workManage/stop", "jx"), ("/submitWork/addWorkTask", "ALICE")])
        self.assertEqual(self.submits(n)[0]["taskRoleAddDTOList"][0]["specificationId"], "sB")
        hs = {h["id"]: h for h in C.all_hosts()}
        self.assertTrue(hs["27-15155"].get("returned"))
        self.assertFalse(hs["28-15155"].get("returned"))
        self.assertEqual((hs["28-15155"]["platform_holder"], hs["28-15155"]["ssh"], hs["28-15155"]["port"]),
                         ("ALICE", "root@198.51.100.28", 15155))
        self.assertEqual(FB.last_mine(PUB, skip="28-15155", cfg=F.conf(), holder="ALICE")["id"], "27-15155")
        self.assertTrue(op["conn"]["mine"])
        self.assertEqual(op["conn"]["cmd"], "ssh -p 15155 root@198.51.100.28")

    def test_move_guards_and_errors(self):
        """换节点的各种前置拦截、风险确认、同规格拒绝、提交失败说明，以及未知节点 IP 不误落旧节点。"""
        self._multi_spec_pub(avail_a=1, avail_b=2)
        self.sync()
        c = cfg(self.plat.url)
        c["public_max"] = 4
        # 缺 spec / 换人 / 借用中 / 已关机
        with self.assertRaises(P.PlatformError) as cm:
            FO.start("move", c, ids=["b"])
        self.assertIn("目标规格", str(cm.exception))
        with self.assertRaises(P.PlatformError) as cm:
            FO.start("move", c, ids=["b"], spec="sB", person="DD")
        self.assertIn("不换使用人", str(cm.exception))
        c_bor = cfg(self.plat.url)
        c_bor["servers"][1]["borrow_since"] = "2026-11-06 10:00"
        with self.assertRaises(P.PlatformError) as cm:
            FO.start("move", c_bor, ids=["b"], spec="sB")
        self.assertIn("先在它的「借用」里还掉", str(cm.exception))
        self.assertIn("再换节点", str(cm.exception))
        # 预览：未选规格 / 选了当前规格
        pv0 = FB.preview(c, "move", "b", tcp=lambda n, p: False)
        self.assertFalse(next(x for x in pv0["items"] if x["item"] == "规格")["ok"])
        pv_same = FB.preview(c, "move", "b", tcp=lambda n, p: False, spec="sA")
        self.assertIn("续租", next(x for x in pv_same["items"] if x["item"] == "规格")["note"])
        # 后端选了当前规格：拒绝且什么都不动
        n = len(self.plat.calls)
        op = self.renew(["b"], code=None, kind="move", spec="sA")
        self.assertIn("续租", op["error"])
        self.assertEqual(self.paths(n), [])
        # 在跑实验 / 本地盘写超 1 GiB 没勾确认：拒绝
        n = len(self.plat.calls)
        op = self.renew(["b"], Remote(states={"b": ("job", "train")}), code=None, kind="move", spec="sB")
        self.assertIn("没确认", op["error"])
        self.assertEqual(self.paths(n), [])
        self.local_disk("b")
        n = len(self.plat.calls)
        op = self.renew(["b"], code=None, kind="move", spec="sB")
        self.assertIn("换节点会清空", op["error"])
        self.assertEqual(self.paths(n), [])
        self.local_disk("b", 0.2)
        # 停旧后提交被拒：_note 给续开指引
        self.assertIn("点「+ 开新的」", FO._note("move", c["servers"][1], "BB", {"stopped": True}))
        self.assertIn("点「+ 开新的」", FO._note("move", {"id": "29", "label": "29", "holder": "ALICE", "mine": True}, "ALICE", {"stopped": True}))
        # 新容器落在未知网段的不同 IP（ext_host 换算不出）：不误落回旧节点
        self.hf.write_text("")
        c_odd = fleet_cfg(private_pools=[PRIV], public_max=4, platform=self.plat.url, platform_user="u",
                          servers=[{"id": "b", "holder": "BB", "job": "BB", "ssh": "root@node-a", "port": 15002, "pool": PUB}])
        self.plat.spec_ip["sB"] = "10.99.0.50"
        self.remote = Remote()
        self.hosts = []
        FO.start("move", c_odd, ids=["b"], spec="sB", ack=[], probe=self.remote.probe, ssh_fn=self.remote.ssh,
                 forget_fn=self.remote.forget, ssh_poll=0.01, password=lambda u: "pw", pace=0, poll=0.01, fast=0.01,
                 tcp=lambda nd, p: False, hosts=self.fake_hosts())
        for t in threading.enumerate():
            if t.name == "fleet-move":
                t.join(10)
        self.assertIn("不知道本机怎么连它", FO.op()["error"])

    def test_specs_fallback_from_pools(self):
        """#234：getResourceSpecification 返回空或无 specificationId 时，read_pools 与 check 回退从 getResourcePool 提取。"""
        # 3) getResourceSpecification 返回空：read_pools 复用已有 rows（零额外 getResourcePool 请求），preview 正常
        self._multi_spec_pub(avail_a=1, avail_b=2)
        self.plat.specs_raw = []
        n0 = len(self.plat.calls)
        op = self.sync()
        self.assertIsNone(op["error"], op)
        pool_calls = [c[0] for c in self.plat.calls[n0:] if c[0] == "/submitWork/getResourcePool/1"]
        self.assertEqual(len(pool_calls), 1)
        info = FB.pools_info()
        self.assertEqual([x["specificationId"] for x in info["pools"][PUB]["specs"]], ["sA", "sB"])
        self.assertEqual(info["pools"][PUB]["specs"][1]["quantityAvailable"], 2)
        c = cfg(self.plat.url)
        c["public_max"] = 4
        FB.set_defaults(REG + "ubuntu:bb", RUN)
        pv = FB.preview(c, "open", None, "EE", PUB, tcp=lambda n, p: False, spec="sB")
        self.assertEqual(pv["spec_name"], "nodeB-1GPU")
        sp_item = next(x for x in pv["items"] if x["item"] == "规格")
        self.assertTrue(sp_item["ok"])
        self.assertIn("nodeB-1GPU，上次核对时空 2 / 4", sp_item["note"])

        self._check_spec_requests()

        # 5) 端到端开机：specs() 返回空时仍能正常核对并完成开机
        self.remote = Remote()
        self.hosts = []
        FO.start("open", c, ids=[], person="EE", pool=PUB, spec="sB", probe=self.remote.probe, ssh_fn=self.remote.ssh,
                 forget_fn=self.remote.forget, ssh_poll=0.01, password=lambda u: "pw", pace=0, poll=0.01, fast=0.01,
                 tcp=lambda nd, p: False, hosts=self.fake_hosts())
        for t in threading.enumerate():
            if t.name == "fleet-open":
                t.join(10)
        op = FO.op()
        self.assertIsNone(op["error"], op)
        self.assertEqual(op["conn"]["spec"], "nodeB-1GPU")

    def _check_spec_requests(self):
        # 4) check() 在 specs() 返回空时经 human() 停顿后回退调用一次 pools()，并正确核对有空位与无空位
        cli = FO.SESS["cli"]
        base = FB.ref(PUB)[1]
        comp = FB.compose(base, "EE", REG + "ubuntu:bb", RUN, 15151, spec="sB")
        n1, pauses = len(self.plat.calls), []
        checks = FB.check(cli, comp, human=lambda: pauses.append(1))
        sp_chk = next(x for x in checks if x["item"] == "规格")
        self.assertEqual(sp_chk["ok"], True)
        self.assertIn("nodeB-1GPU，空 2 / 4", sp_chk["note"])
        self.assertEqual([x[0] for x in self.plat.calls[n1:] if x[0] == "/submitWork/getResourcePool/1"], ["/submitWork/getResourcePool/1"])
        self.assertGreaterEqual(len(pauses), 5)

        # specs() 有效时不额外调 pools()
        self.plat.specs_raw = None
        n2 = len(self.plat.calls)
        FB.check(cli, comp)
        self.assertEqual([x[0] for x in self.plat.calls[n2:] if x[0] == "/submitWork/getResourcePool/1"], [])

        # specs() 返回无效格式且 pools() 也无该池规格时保留“格式认不出”提示；均为空时提示“平台未返回”
        self.plat.specs_raw = [{"foo": 1}]
        comp_unknown = {**comp, "poolId": "p-none"}
        chk_bad = next(x for x in FB.check(cli, comp_unknown) if x["item"] == "规格")
        self.assertEqual((chk_bad["ok"], chk_bad["note"]), (None, "规格列表格式认不出，没核对"))
        self.plat.specs_raw = []
        chk_empty = next(x for x in FB.check(cli, comp_unknown) if x["item"] == "规格")
        self.assertEqual((chk_empty["ok"], chk_empty["note"]), (None, "平台未返回该池的规格列表，没核对"))

    def _seed_pool_cache(self):
        # 预置旧 pools.json（含 volumes/images/sample 与两个池）
        old = {
            "t": 1000,
            "pools": {
                PRIV: {"id": "p-priv", "hosts": ["192.0.2.10"], "specs": [
                    {"specificationId": "s1", "specificationName": "1GPU", "quantityAvailable": 2, "specificationAmount": 4, "isSchedule": "1", "queueNum": 0},
                ]},
                PUB: {"id": "p-pub", "hosts": ["192.0.2.11"], "specs": [
                    {"specificationId": "s2", "specificationName": "2GPU", "quantityAvailable": 3, "specificationAmount": 4, "isSchedule": "1", "queueNum": 0},
                ]},
            },
            "volumes": [{"path": "/nfs/u", "name": "vol-u"}],
            "images": {"lab/ubuntu": ["registry.local/lab/ubuntu:v1"]},
            "sample": {"pool": [{"poolId": "old"}], "repo": [{"depositoryName": "lab/ubuntu"}]},
            "extra_meta": "keep-me",
        }
        F.state_dir().mkdir(parents=True, exist_ok=True)
        S_save = F.state_file("pools.json")
        S_save.write_text(json.dumps(old), encoding="utf-8")
        return old

    def test_merge_pool_rows_and_probe_session_persist(self):
        """#328：merge_pool_rows 保留既有 volumes/images/sample；满池未出现在 rows 时清空旧 specs；
        池出现在 rows 但未带规格时保留原 specs；probe_session 探活顺手落盘且零额外 specs() 请求。"""
        old = self._seed_pool_cache()
        # 1) rows 仅返回 PRIV（带最新余量）与新池 pool-other；PUB 未出现（SCM 满池行为）→ PUB specs 必须清空为 []
        rows = [
            {"poolId": "p-priv", "poolName": PRIV, "host": "192.0.2.10",
             "specificationId": "s1", "specificationName": "1GPU", "quantityAvailable": 1, "specificationAmount": 4, "isSchedule": "0", "queueNum": 2},
            {"poolId": "p-other", "poolName": "pool-other", "host": "192.0.2.99",
             "specificationId": "s9", "specificationName": "4GPU", "quantityAvailable": 2, "specificationAmount": 2, "isSchedule": "1", "queueNum": 0},
        ]
        res = FB.merge_pool_rows(rows, 2000)
        self.assertEqual(res["t"], 2000)
        self.assertEqual(res["volumes"], old["volumes"])
        self.assertEqual(res["images"], old["images"])
        self.assertEqual(res["sample"]["repo"], old["sample"]["repo"])
        self.assertEqual(res["extra_meta"], "keep-me")
        self.assertEqual(res["pools"][PRIV]["specs"][0]["quantityAvailable"], 1)
        self.assertEqual(res["pools"][PUB]["specs"], [])
        self.assertEqual(res["pools"]["pool-other"]["specs"][0]["specificationName"], "4GPU")

        # 2) 池在 rows 中出现但行里不含 specificationId → 保留原 specs 不清空；extra_specs 优先覆盖
        rows_no_spec = [{"poolId": "p-priv", "poolName": PRIV, "host": "192.0.2.10"}]
        res2 = FB.merge_pool_rows(rows_no_spec, 3000, extra_specs={
            PUB: [{"specificationId": "s2", "specificationName": "2GPU", "quantityAvailable": 1, "specificationAmount": 4, "isSchedule": "1", "queueNum": 0}],
        })
        self.assertEqual(res2["pools"][PRIV]["specs"][0]["quantityAvailable"], 1)
        self.assertEqual(res2["pools"][PUB]["specs"][0]["quantityAvailable"], 1)

        self._check_probe_persists_pools()

    def _check_probe_persists_pools(self):
        # 3) probe_session 每 5h 探活拿到 rows 后顺手 merge_pool_rows 落盘（零额外 specs() 请求）
        c = cfg(LOCAL_URL)
        calls = []

        class FakeCli:
            token = "tok"

            def pools(self):
                calls.append("pools")
                return [{"poolId": "p-priv", "poolName": PRIV, "host": "192.0.2.10",
                         "specificationId": "s1", "specificationName": "1GPU", "quantityAvailable": 4, "specificationAmount": 4, "isSchedule": "1", "queueNum": 0}]

            def specs(self, pid):
                calls.append(("specs", pid))
                raise AssertionError("probe_session 不得调 cli.specs()")

        now = 1794000000
        FO.SESS.update(cli=FakeCli(), at=now - FO.PROBE_INTERVAL_S - 10, user="u", tried=True)
        out = FO.probe_session(c, hosts=[], t=now)
        self.assertEqual(out["action"], "ok")
        self.assertEqual(calls, ["pools"])
        saved = FB.pools_info()
        self.assertEqual(saved["t"], now)
        self.assertEqual(saved["pools"][PRIV]["specs"][0]["quantityAvailable"], 4)
        self.assertEqual(saved["pools"][PUB]["specs"], [])

    def test_refresh_pools_all_branches(self):
        """#328：refresh_pools 覆盖备用机、在途操作、60s 冷却、无会话/临期过期、正常刷新与 specs 回退、AuthError 与网络错、pools_view 同源组装。"""
        c = cfg(LOCAL_URL)
        t0 = 1794010000

        self._check_refresh_guards(c, t0)
        self._check_refresh_specs_and_lock(c, t0)
        self._check_refresh_session_errors(c, t0)

    def _check_refresh_guards(self, c, t0):
        # 1) 备用机被 LS.need 拦下
        with unittest.mock.patch.object(FO.LS, "primary", return_value=False):
            with self.assertRaises(C.ConfigError):
                FO.refresh_pools(c, t=t0, human=lambda: None)

        # 2) 在途平台操作期间不并发碰平台，直接返回缓存
        FB.merge_pool_rows([{"poolId": "p-priv", "poolName": PRIV, "host": "192.0.2.10",
                             "specificationId": "s1", "specificationName": "1GPU", "quantityAvailable": 2, "specificationAmount": 4}], t0 - 300)
        with unittest.mock.patch.object(FO, "op", return_value={"active": True, "kind": "renew"}):
            r_act = FO.refresh_pools(c, t=t0, human=lambda: None)
        self.assertTrue(r_act["cached"])
        self.assertFalse(r_act["stale"])
        self.assertIn("平台操作进行中", r_act["note"])

        # 3) 60 秒冷却期内直接返回缓存
        r_cool = FO.refresh_pools(c, t=t0 - 270, human=lambda: None)
        self.assertTrue(r_cool["cached"])
        self.assertIn("60 秒", r_cool["note"])

        # 4) 无登录态且未存密码：零平台请求直接熔断并返回缓存与错误
        FO.SESS.update(cli=None, at=None, user="u", tried=True)
        r_none = FO.refresh_pools(c, t=t0, human=lambda: None)
        self.assertTrue(r_none["cached"] and r_none["stale"] and r_none["session"]["tripped"] and "自动登录平台失败" in r_none["note"])

        # 5) 传入显式临期过期 client 时不碰平台，返回 stale=True
        class DummyCli:
            token = "tok"

            def pools(self):
                raise AssertionError("临期过期令牌不得碰平台")

        dummy_cli = DummyCli()
        FO.SESS.update(cli=dummy_cli, at=t0 - 48 * 3600 + 300, user="u", tried=True)
        r_exp = FO.refresh_pools(c, t=t0, client=dummy_cli, human=lambda: None)
        self.assertTrue(r_exp["cached"] and r_exp["stale"] and "即将过期" in r_exp["note"])

    def _check_refresh_specs_and_lock(self, c, t0):
        # 6) 正常刷新：cli.pools() 返回 pool-extra（带规格）与 PRIV（不带规格，触发 1 次 cli.specs 回退）
        calls = []

        class OkCli:
            token = "tok"

            def pools(self):
                calls.append("pools")
                return [
                    {"poolId": "p-priv", "poolName": PRIV, "host": "192.0.2.10"},
                    {"poolId": "p-extra", "poolName": "pool-extra", "host": "192.0.2.50",
                     "specificationId": "sX", "specificationName": "8GPU", "quantityAvailable": 1, "specificationAmount": 2, "isSchedule": "0", "queueNum": 0},
                ]

            def specs(self, pid):
                calls.append(("specs", pid))
                return [{"specificationId": "s1", "specificationName": "1GPU", "quantityAvailable": 3, "specificationAmount": 4, "isSchedule": "1", "queueNum": 0}]

        F.edit_state("session_probe.json", lambda d: d.update(probe_t=t0 - 1000, probe_err="old err"))
        ok_cli = OkCli()
        FO.SESS.update(cli=ok_cli, at=t0 - 100, user="u", tried=True)
        r_ok = FO.refresh_pools(c, t=t0, human=lambda: None)
        self.assertFalse(r_ok["cached"])
        self.assertFalse(r_ok["stale"])
        self.assertIsNone(r_ok["note"])
        self.assertEqual(r_ok["t"], t0)
        self.assertEqual(calls, ["pools", ("specs", "p-priv")])
        self.assertEqual(r_ok["pools"][PRIV]["specs"][0]["quantityAvailable"], 3)
        self.assertEqual(r_ok["pools"]["pool-extra"]["specs"][0]["specificationName"], "8GPU")
        self.assertEqual(FO._probe_state().get("probe_t"), t0)
        self.assertIsNone(FO._probe_state().get("probe_err"))
        # pools_view 与 view 同源返回全部平台资源池，并用 known 区分本组认得的池与陌生池
        pv = FO.pools_view(c, t=t0)
        v = FO.view(c, t=t0)
        self.assertEqual(pv["pools"], v["pools"])
        self.assertIn("pool-extra", pv["pools"])
        self.assertTrue(pv["pools"][PRIV]["known"])
        self.assertFalse(pv["pools"]["pool-extra"]["known"])

        # 6b) 并发刷新非阻塞互斥锁：已有刷新持锁时直接返回缓存，不穿透 60s 冷却并发打平台
        self.assertTrue(FO._POOL_REFRESH_LOCK.acquire(blocking=False))
        try:
            r_busy = FO.refresh_pools(c, t=t0 + 120, human=lambda: None)
        finally:
            FO._POOL_REFRESH_LOCK.release()
        self.assertTrue(r_busy["cached"])
        self.assertIn("正在刷新", r_busy["note"])
        self.assertEqual(calls, ["pools", ("specs", "p-priv")])

    def _check_refresh_session_errors(self, c, t0):
        # 7) 遇 AuthError：并发核对 SESS["cli"] is cli 后立即 logout(..., mark_expired=True) 绝不重试
        class AuthFailCli:
            token = "tok"

            def __init__(self):
                self.n = 0

            def pools(self):
                self.n += 1
                raise P.AuthError("token invalid")

        af = AuthFailCli()
        FO.SESS.update(cli=af, at=t0, user="u", tried=True)
        r_auth = FO.refresh_pools(c, t=t0 + 120, human=lambda: None)
        self.assertEqual(af.n, 1)
        self.assertTrue(r_auth["cached"])
        self.assertTrue(r_auth["stale"])
        self.assertIn("token invalid", r_auth["error"])
        self.assertIsNone(FO.SESS["cli"])
        self.assertEqual(r_auth["session"]["state"], "expired")

        # 8) 遇网络/平台错：返回错误与缓存，绝不重试，不误清会话
        class NetFailCli:
            token = "tok"

            def __init__(self):
                self.n = 0

            def pools(self):
                self.n += 1
                raise P.PlatformError("gateway 502")

        nf = NetFailCli()
        FO.SESS.update(cli=nf, at=t0 + 100, user="u", tried=True)
        r_net = FO.refresh_pools(c, t=t0 + 240, human=lambda: None)
        self.assertEqual(nf.n, 1)
        self.assertTrue(r_net["cached"])
        self.assertIn("gateway 502", r_net["error"])
        self.assertIs(FO.SESS["cli"], nf)

    def test_busy_ops_and_op_view(self):
        """busy_ops() 为在途平台操作唯一实现，busy() 由其派生；op_view() 区分管理员全量文案与普通用户脱敏文案（#562）。"""
        self.assertEqual(FO.op_view("renew", admin=True), {"kind": "renew", "label": "续租中"})
        self.assertEqual(FO.op_view("swap", admin=True), {"kind": "swap", "label": "换人中"})
        self.assertEqual(FO.op_view("recover", admin=True), {"kind": "recover", "label": "自动拉起中"})
        self.assertEqual(FO.op_view("renew", admin=False), {"kind": "renew", "label": "续租中"})
        for k in ("swap", "off", "move", "open", "borrow", "ka", "recover", "sync"):
            self.assertEqual(FO.op_view(k, admin=False), {"kind": "maint", "label": "维护中"})
        with fake_op(["a", "b"], kind="swap"):
            self.assertEqual(FO.busy_ops(), {
                "a": {"kind": "swap", "label": "换人中"},
                "b": {"kind": "swap", "label": "换人中"},
            })
            self.assertEqual(FO.busy(), {"a": "swap", "b": "swap"})
            e = {"id": "a", "label": "A", "error": "ssh 超时", "status": None}
            O.health([e], {"a": {}}, 10 ** 9)
            self.assertEqual((e["op_kind"], e["op_label"]), ("swap", "换人中"))
            self.assertEqual((e["health"]["state"], e["health"]["why"]), ("renew", "正在换人"))
        self.assertEqual(FO.busy_ops(), {})
        self.assertEqual(FO.busy(), {})

    def test_submit_job_fast_fail_on_failed_count_and_status(self):
        """submit_job 复用既有 cli.jobs(name) 轮询快速识别新作业失败终态（零额外请求、不超时、不重试），活跃态绝不误判（#562）。"""
        class StubCli:
            def __init__(self, responses):
                self._res = list(responses)
                self.job_calls = 0
                self.submits = 0

            def jobs(self, name=""):
                self.job_calls += 1
                return self._res.pop(0) if len(self._res) > 1 else self._res[0]

            def submit(self, c):
                self.submits += 1

        r = FO._Run(0)
        # 1) failedCount >= 1 + errorMsg：第 1 次轮询即抛 PlatformError，总 jobs() 调用仅 2 次（提交前 1 次 + 轮询 1 次）
        cli1 = StubCli([
            [{"id": "old-1", "taskName": "j1", "poolName": "p1", "runningCount": 0}],
            [
                {"id": "old-1", "taskName": "j1", "poolName": "p1", "runningCount": 0},
                {"id": "new-1", "taskName": "j1", "poolName": "p1", "runningCount": 0, "failedCount": 1,
                 "status": "FAILED", "errorMsg": "节点显卡初始化失败"},
            ],
        ])
        with self.assertRaises(P.PlatformError) as cm1:
            FO.submit_job(r, cli1, "a", {"taskName": "j1"}, "j1", "p1", wait_s=900, poll=0.01)
        self.assertIn("FAILED", str(cm1.exception))
        self.assertIn("节点显卡初始化失败", str(cm1.exception))
        self.assertEqual(cli1.submits, 1)
        self.assertEqual(cli1.job_calls, 2)

        # 2) taskStatus 为中文失败态 + failReason（failedCount 为 0）：同样立刻中止
        cli2 = StubCli([
            [],
            [{"id": "new-2", "taskName": "j2", "poolName": "p1", "runningCount": 0, "failedCount": 0,
              "taskStatus": "运行失败", "failReason": "镜像拉取超时"}],
        ])
        with self.assertRaises(P.PlatformError) as cm2:
            FO.submit_job(r, cli2, "a", {"taskName": "j2"}, "j2", "p1", wait_s=900, poll=0.01)
        self.assertIn("运行失败", str(cm2.exception))
        self.assertIn("镜像拉取超时", str(cm2.exception))
        self.assertEqual(cli2.job_calls, 2)

        # 3) 排队/启动中（_job_active 为真）绝不误判失败，下一轮变为运行中后正常返回
        cli3 = StubCli([
            [],
            [{"id": "new-3", "taskName": "j3", "poolName": "p1", "runningCount": 0, "pendingCount": 1, "status": "排队中"}],
            [{"id": "new-3", "taskName": "j3", "poolName": "p1", "runningCount": 1, "status": "运行中"}],
        ])
        got = FO.submit_job(r, cli3, "a", {"taskName": "j3"}, "j3", "p1", wait_s=900, poll=0.01)
        self.assertEqual(got["id"], "new-3")
        self.assertEqual(cli3.job_calls, 3)

    def test_submit_job_scm_role_status(self):
        """#567：列表行无失败字段时按需查 roles()，区分创建中与失败、停止等终态。"""
        r = FO._Run(0)

        # 1) 真实 SCM 协议形状：列表行只有 id/taskName/poolName/runningCount=0/waitingCount=0/totalCount=1，
        #    roles() 返回 status=3 与 remark，第 1 次轮询即抛 PlatformError，总 jobs() 2 次、roles() 1 次、submit 1 次
        remark = "任务角色:taskRole1,调用计算节点服务 192.0.2.30 创建容器接口失败：宿主机 GPU 初始化异常"
        cli1 = ScmStubCli(
            [
                [{"id": "old-1", "taskName": "j1", "poolName": "p1", "runningCount": 0, "waitingCount": 0, "totalCount": 1}],
                [
                    {"id": "old-1", "taskName": "j1", "poolName": "p1", "runningCount": 0, "waitingCount": 0, "totalCount": 1},
                    {"id": "new-1", "taskName": "j1", "poolName": "p1", "runningCount": 0, "waitingCount": 0, "totalCount": 1},
                ],
            ],
            [[{"status": 3, "remark": remark}]],
        )
        with self.assertRaises(P.PlatformError) as cm1:
            FO.submit_job(r, cli1, "a", {"taskName": "j1"}, "j1", "p1", wait_s=900, poll=0.01)
        self.assertIn("失败", str(cm1.exception))
        self.assertIn("192.0.2.30", str(cm1.exception))
        self.assertIn("创建容器接口失败", str(cm1.exception))
        self.assertEqual((cli1.submits, cli1.job_calls, cli1.role_calls), (1, 2, 1))

        # 2) roles() 返回 status=0（整数 0 创建中）/ status="0" / status="6"（等待）时不误判，下一轮 runningCount=1 正常返回
        for active_st in (0, "0", "6", 6):
            cli_act = ScmStubCli(
                [
                    [],
                    [{"id": f"new-{active_st}", "taskName": "ja", "poolName": "p1", "runningCount": 0, "waitingCount": 0, "totalCount": 1}],
                    [{"id": f"new-{active_st}", "taskName": "ja", "poolName": "p1", "runningCount": 1, "waitingCount": 0, "totalCount": 1}],
                ],
                [[{"status": active_st, "remark": "正在创建容器"}]],
            )
            got = FO.submit_job(r, cli_act, "a", {"taskName": "ja"}, "ja", "p1", wait_s=900, poll=0.01)
            self.assertEqual(got["id"], f"new-{active_st}")
            self.assertEqual((cli_act.job_calls, cli_act.role_calls), (3, 1))

        # 3) roles() 返回非运行终态 status="5"（已停止）/ "4"（暂停）/ "2"（已结束）时立即抛错
        for code, expect_label in (("5", "已停止"), ("4", "暂停"), ("2", "已结束")):
            cli_term = ScmStubCli(
                [
                    [],
                    [{"id": f"t-{code}", "taskName": "jt", "poolName": "p1", "runningCount": 0, "waitingCount": 0, "totalCount": 1}],
                ],
                [[{"status": code, "remark": f"平台侧状态变化({code})"}]],
            )
            with self.assertRaises(P.PlatformError) as cm_t:
                FO.submit_job(r, cli_term, "a", {"taskName": "jt"}, "jt", "p1", wait_s=900, poll=0.01)
            self.assertIn(expect_label, str(cm_t.exception))
            self.assertIn(f"平台侧状态变化({code})", str(cm_t.exception))
            self.assertEqual((cli_term.job_calls, cli_term.role_calls), (2, 1))

    def test_submit_job_waiting_count_and_role_errors(self):
        """#567：排队时跳过角色查询，查询出错时立即停止。"""
        r = FO._Run(0)

        # 4) 列表行 waitingCount=1 时 _job_active 为真，不调用 roles()，继续等待直到运行
        row_wait = {"id": "new-w", "taskName": "jw", "poolName": "p1", "runningCount": 0, "waitingCount": 1, "totalCount": 1}
        self.assertTrue(FO._job_active(row_wait))
        cli_w = ScmStubCli(
            [
                [],
                [row_wait],
                [{"id": "new-w", "taskName": "jw", "poolName": "p1", "runningCount": 1, "waitingCount": 0, "totalCount": 1}],
            ],
            [[{"status": 3, "remark": "不应被调用"}]],
        )
        got_w = FO.submit_job(r, cli_w, "a", {"taskName": "jw"}, "jw", "p1", wait_s=900, poll=0.01)
        self.assertEqual(got_w["id"], "new-w")
        self.assertEqual((cli_w.job_calls, cli_w.role_calls), (3, 0))

        # 5) cli.roles 遇 AuthError / Refused / PlatformError 均立即上抛、不自动重试（与 cli.jobs 行为一致）
        for exc_cls, msg in ((P.AuthError, "令牌失效"), (P.Refused, "详情接口拒绝"), (P.PlatformError, "详情接口 502")):
            cli_err = ScmStubCli(
                [
                    [],
                    [{"id": "new-e", "taskName": "je", "poolName": "p1", "runningCount": 0, "waitingCount": 0, "totalCount": 1}],
                ],
                [exc_cls(msg)],
            )
            with self.assertRaises(exc_cls):
                FO.submit_job(r, cli_err, "a", {"taskName": "je"}, "je", "p1", wait_s=900, poll=0.01)
            self.assertEqual((cli_err.job_calls, cli_err.role_calls), (2, 1))

    def test_collect_suppresses_host_down_and_preserves_health_during_op(self):
        """collect.build 在平台操作期间暂停 link_step、不发 host_down、保留既有健康历史，并按归属人角色脱敏 op_label（#562、#715）。"""
        from unittest import mock
        from labmon import collect as COL
        from labmon import users as U

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            cfg_proj = {
                "id": "p-op-test", "title": "Op Test", "interval": 60, "refresh": 60, "history_hours": 24,
                "hosts": [{"id": "a", "label": "节点 A", "ssh": "a", "returned": False,
                           "mounts": [], "checks": [], "gpus": 1}],
                "queues": [], "groups": [], "markers": [],
                "alerts": {"stale_min": 5, "log_silent_min": 60, "gpu_idle_util": 5, "gpu_idle_min": 30},
            }
            lan_ok = {"ok": True, "since": None}
            glob_active = {"hosts": [{"id": "a", "worker_up": True,
                                      "status": {"running": [{"project": "p-op-test", "name": "j1"}]}}]}
            t0 = 1_700_000_000.0

            # 1) 续租期间连续探针失败跨过 DOWN_S：不产生 host_down、不累加 fails、透传 op_kind/op_label
            with fake_op(["a"], kind="renew"):
                with mock.patch("labmon.collect.time.time", return_value=t0):
                    s1 = COL.build(cfg_proj, {"a": (None, "ssh 超时")}, out_dir, lan_ok, glob_active)
                with mock.patch("labmon.collect.time.time", return_value=t0 + 400):
                    s2 = COL.build(cfg_proj, {"a": (None, "ssh 超时")}, out_dir, lan_ok, glob_active)
            self.assertFalse(any(a["key"] == "host_down:a" for a in s1["alerts"]))
            self.assertFalse(any(a["key"] == "host_down:a" for a in s2["alerts"]))
            self.assertEqual((s2["hosts"][0]["op_kind"], s2["hosts"][0]["op_label"]), ("renew", "续租中"))
            st = json.loads((out_dir / ".labmon" / "state.json").read_text())
            self.assertEqual(st["hosts"]["a"].get("fails", 0), 0)
            self.assertIsNone(st["hosts"]["a"].get("down"))

            # 2) 无操作时连续掉线产生 host_down；随后进入自动拉起（recover）时抑制 host_down 且保留既有 down/since 历史
            with mock.patch("labmon.collect.time.time", return_value=t0 + 500):
                COL.build(cfg_proj, {"a": (None, "ssh 断开")}, out_dir, lan_ok, glob_active)
            with mock.patch("labmon.collect.time.time", return_value=t0 + 800):
                s_down = COL.build(cfg_proj, {"a": (None, "ssh 断开")}, out_dir, lan_ok, glob_active)
            self.assertTrue(any(a["key"] == "host_down:a" for a in s_down["alerts"]))
            prev_st = json.loads((out_dir / ".labmon" / "state.json").read_text())["hosts"]["a"]
            self.assertEqual(prev_st["down"], "ssh 断开")
            self.assertEqual(prev_st["since"], t0 + 500)

            with fake_op(["a"], kind="recover"):
                with mock.patch("labmon.collect.time.time", return_value=t0 + 900):
                    s_rec = COL.build(cfg_proj, {"a": (None, "ssh 断开")}, out_dir, lan_ok, glob_active)
            self.assertFalse(any(a["key"] == "host_down:a" for a in s_rec["alerts"]))
            self.assertEqual((s_rec["hosts"][0]["op_kind"], s_rec["hosts"][0]["op_label"]), ("recover", "自动拉起中"))
            kept_st = json.loads((out_dir / ".labmon" / "state.json").read_text())["hosts"]["a"]
            self.assertEqual(kept_st["down"], "ssh 断开")
            self.assertEqual(kept_st["since"], t0 + 500)

            # 3) 普通用户项目在换人（swap）操作期间：项目快照主机仅看到脱敏后的 maint / 维护中
            with mock.patch.object(U, "owner_of", return_value="alice"), \
                 mock.patch.object(U, "_read", return_value={"users": {"alice": {"role": "user"}}}):
                with fake_op(["a"], kind="swap"):
                    with mock.patch("labmon.collect.time.time", return_value=t0 + 950):
                        s_usr = COL.build(cfg_proj, {"a": (None, "ssh 断开")}, out_dir, lan_ok, glob_active)
            self.assertEqual((s_usr["hosts"][0]["op_kind"], s_usr["hosts"][0]["op_label"]), ("maint", "维护中"))
            self.assertFalse(any(a["key"] == "host_down:a" for a in s_usr["alerts"]))

    # ---------- #890 部分 A：开新支持选择 GPU 卡数 ----------
    def test_open_choose_gpu_count_1_2_4(self):
        """#890 部分 A：compose / preview / open 支持 1/2/4 卡覆写 allocatedQuantity，machineAmount 恒保持 1，specificationId 不变。"""
        self.plat.avail[PID[PRIV]] = 4
        self.sync()
        c = cfg(self.plat.url)
        c["private_max"] = 16
        FB.set_defaults(REG + "ubuntu:aa", RUN)
        base = FB.ref(PRIV)[1]
        # 1) compose 缺省不强改模板；显式传入 1/2/4 写入 allocatedQuantity 且 machineAmount=1
        base_with_2 = FB.compose(base, "X", REG + "ubuntu:aa", RUN, 15160, gpus=2)
        self.assertEqual(base_with_2["machineAmount"], 1)
        self.assertEqual(base_with_2["cloneTaskRoleVOList"][0]["allocatedQuantity"], 2)
        kept = FB.compose(base_with_2, "X2", REG + "ubuntu:aa", RUN, 15161)
        self.assertEqual(kept["cloneTaskRoleVOList"][0]["allocatedQuantity"], 2)

        # 2) preview 与真实开新 1/2/4 卡端到端（本地模拟平台）
        self.remote = Remote()
        for idx, qty in enumerate((1, 2, 4), start=1):
            pname = f"G{qty}"
            pv = FB.preview(c, "open", None, pname, PRIV, tcp=lambda n, p: False, gpus=qty)
            self.assertEqual(pv["gpus"], qty)
            self.assertTrue(all(x["ok"] for x in pv["items"]), pv["items"])
            n0 = len(self.plat.calls)
            self.hosts = []
            FO.start("open", c, ids=[], person=pname, pool=PRIV, gpus=qty, probe=self.remote.probe,
                     ssh_fn=self.remote.ssh, forget_fn=self.remote.forget, ssh_poll=0.01,
                     password=lambda u: "pw", pace=0, poll=0.01, fast=0.01, tcp=lambda nd, p: False, hosts=self.fake_hosts())
            for th in threading.enumerate():
                if th.name == "fleet-open":
                    th.join(10)
            op = FO.op()
            self.assertIsNone(op["error"], op)
            sub = self.submits(n0)[0]
            role = sub["taskRoleAddDTOList"][0]
            self.assertEqual(sub["machineAmount"], 1)
            self.assertEqual(role["specificationId"], "s")
            self.assertEqual(role["allocatedQuantity"], qty)
            self.assertEqual(op["conn"]["gpus"], qty)
            self.assertEqual(FO.boot()[op["conn"]["sid"]]["gpu"], qty)
            for forbidden in ("gpuNum", "cardNum", "cpu", "memory", "quota"):
                self.assertNotIn(forbidden, role)

    def test_open_gpu_count_bounds_and_invalid_rejected(self):
        """#890 部分 A：余量不足、超规格上限 specificationAmount 及非法卡数（0/负/浮点/非整数/bool）均在预览与提交前拦截，平台上什么都不动。"""
        self.plat.specs[PID[PRIV]] = [
            {"specificationId": "s4", "specificationName": "node7-4GPUs", "quantityAvailable": 2,
             "specificationAmount": 4, "isSchedule": 1, "queueNum": 0},
        ]
        self.plat.jobs[0]["spec"] = "s4"
        self.sync()
        c = cfg(self.plat.url)
        c["private_max"] = None
        FB.set_defaults(REG + "ubuntu:aa", RUN)
        # 非法卡数在 parse_gpus / compose / preview / start 均拦截
        for bad in (0, -1, "0", "-2", "1.5", 1.5, "abc", True, False, 65):
            with self.assertRaises(P.PlatformError, msg=f"应拦截非法卡数 {bad!r}"):
                FB.parse_gpus(bad)
            with self.assertRaises(P.PlatformError, msg=f"preview 应拦截 {bad!r}"):
                FB.preview(c, "open", None, "EE", PRIV, tcp=lambda n, p: False, gpus=bad)
            with self.assertRaises(P.PlatformError, msg=f"start 应拦截 {bad!r}"):
                FO.start("open", c, ids=[], person="EE", pool=PRIV, gpus=bad)
        # 余量 2 / 上限 4：选 2 卡通过；选 3 卡余量不足拦截（即便 isSchedule=1 也不排队）；选 5 卡超上限拦截
        pv2 = FB.preview(c, "open", None, "EE", PRIV, tcp=lambda n, p: False, gpus=2)
        self.assertTrue(next(x for x in pv2["items"] if x["item"] == "规格")["ok"])
        pv3 = FB.preview(c, "open", None, "EE", PRIV, tcp=lambda n, p: False, gpus=3)
        sp3 = next(x for x in pv3["items"] if x["item"] == "规格")
        self.assertFalse(sp3["ok"])
        self.assertIn("需要 3 卡", sp3["note"])
        pv5 = FB.preview(c, "open", None, "EE", PRIV, tcp=lambda n, p: False, gpus=5)
        sp5 = next(x for x in pv5["items"] if x["item"] == "规格")
        self.assertFalse(sp5["ok"])
        self.assertIn("超过规格上限 4 卡", sp5["note"])
        # 提交前实时核对同样拦截，平台上什么都不动
        self.remote = Remote()
        for qty, expect in ((3, "需要 3 卡"), (5, "超过规格上限 4 卡")):
            n0 = len(self.plat.calls)
            FO.start("open", c, ids=[], person="EE", pool=PRIV, gpus=qty, probe=self.remote.probe,
                     ssh_fn=self.remote.ssh, forget_fn=self.remote.forget, ssh_poll=0.01,
                     password=lambda u: "pw", pace=0, poll=0.01, fast=0.01, tcp=lambda nd, p: False, hosts=self.fake_hosts())
            for th in threading.enumerate():
                if th.name == "fleet-open":
                    th.join(10)
            op = FO.op()
            self.assertIn(expect, op["error"])
            self.assertIn("什么都没动", op["error"])
            self.assertEqual(self.paths(n0), [])

    # ---------- #890/#1100：与平台核对未登记作业一键登记为组内服务器或纳管为自用主机 ----------
    def _sync_unlisted_jobs(self):
        hf = self.hf
        hf.write_text(
            f'[[hosts]]\nid = "29"\nlabel = "29（主）"\nssh = "root@198.51.100.29"\nport = 15155\nworker = "auto"\n'
            f'platform = "{self.plat.url}"\nplatform_user = "u"\nplatform_job = "ALICE"\nplatform_pool = "{PRIV}"\n\n'
            f'[[hosts]]\nid = "29-old"\nlabel = "旧四卡"\nssh = "root@198.51.100.29"\nport = 15162\nworker = "auto"\n'
            f'returned = "2026-11-05 18:00"\nplatform_job = "ALICE-old"\nplatform_pool = "{PRIV}"\n\n'
            f'[fleet]\nprivate_pools = ["{PRIV}"]\npublic_max = 4\nplatform = "{self.plat.url}"\nplatform_user = "u"\n'
            f'[[fleet.servers]]\nid = "a"\nholder = "AA"\nssh = "root@198.51.100.29"\nport = 15001\npool = "{PRIV}"\n'
            f'[[fleet.servers]]\nid = "b"\nholder = "BB"\nssh = "root@198.51.100.27"\nport = 15002\npool = "{PUB}"\n'
        )
        acct = self.me("alice", "ALICE")
        self.plat.jobs.insert(0, {"id": "j_own4", "taskName": "ALICE-4gpu", "poolName": PRIV,
                                  "createTime": "2026-11-06 08:00:00", "runningCount": 1, "port": "15160",
                                  "image": REG + "ubuntu:aa", "gpu": 4})
        self.plat.jobs.insert(1, {"id": "j_own_ret", "taskName": "ALICE_restore", "poolName": PRIV,
                                  "createTime": "2026-11-06 08:10:00", "runningCount": 1, "port": "15162",
                                  "image": REG + "ubuntu:aa", "gpu": 4})
        self.plat.jobs.insert(2, {"id": "j_carol2", "taskName": "CAROL-2", "poolName": PUB,
                                  "createTime": "2026-11-06 08:20:00", "runningCount": 1, "port": "15163",
                                  "ip": "192.0.2.27", "image": REG + "ubuntu:aa", "gpu": 2})
        self.plat.page = 20
        c = F.conf()
        FO.start("sync", c, account=acct, password=lambda u: "pw", pace=0)
        for th in threading.enumerate():
            if th.name == "fleet-sync":
                th.join(10)
        return acct

    def test_sync_populates_all_unlisted_and_adopt_unlisted(self):
        """#890/#1100：sync 为所有未登记运行中作业读 1 次 roles（不克隆）补全连接详情与建议持有人；一键纳管写 hosts.toml、boot.json、清提醒并调 forget。"""
        acct = self._sync_unlisted_jobs()
        self.assertIsNone(FO.op()["error"], FO.op())
        role_ids = [p.rsplit("/", 1)[1] for p, _, _ in self.plat.calls if p.startswith("/workManage/getWorkTaskInfo/")]
        clone_ids = [q["id"] for p, q, _ in self.plat.calls if p == "/workManage/clone"]
        for jid in ("j_own4", "j_own_ret", "j_carol2", "jz"):
            self.assertIn(jid, role_ids)
            self.assertNotIn(jid, clone_ids)
        pf = FO.platform_state()
        by_id = {r["id"]: r for r in pf["running"]}
        self.assertEqual((by_id["j_own4"]["suggested_holder"], by_id["j_own4"]["port"], by_id["j_own4"]["gpu"], by_id["j_own4"]["suggested_id"]),
                         ("ALICE", 15160, 4, "29-15160"))
        self.assertEqual((by_id["j_own_ret"]["restore_id"], by_id["j_own_ret"]["suggested_id"]), ("29-old", "29-15162"))
        self.assertEqual((by_id["j_carol2"]["suggested_holder"], by_id["j_carol2"]["port"], by_id["j_carol2"]["gpu"], by_id["j_carol2"]["suggested_id"]),
                         ("CAROL", 15163, 2, "27-15163"))
        self.assertEqual((by_id["jz"]["suggested_holder"], by_id["jz"]["port"]), ("ZZ", 15999))

        forgot, ovr_calls = [], []
        noop_ovr = lambda hid, **k: ovr_calls.append((hid, k.get("borrow_only"))) or (True, "无遗留借用指令")  # noqa: E731
        res = FO.adopt_unlisted("j_own4", acct, label="29 四卡自用", forget_fn=lambda s: forgot.append((s["id"], s["port"])), clear_ovr=noop_ovr)
        self.assertEqual((res["id"], res["label"], res["port"], res["gpu"], res["has_clone"], res["restored"]),
                         ("29-15160", "29 四卡自用", 15160, 4, True, False))
        self.assertEqual((forgot, ovr_calls), ([("29-15160", 15160)], [("29-15160", True)]))
        hs = {h["id"]: h for h in C.active_hosts()}
        self.assertEqual((hs["29-15160"]["platform_job"], hs["29-15160"]["platform_pool"], hs["29-15160"]["port"], hs["29-15160"]["label"]),
                         ("ALICE-4gpu", PRIV, 15160, "29 四卡自用"))
        self.assertEqual((FO.boot()["29-15160"]["src"], FO.boot()["29-15160"]["gpu"], bool(FO.boot()["29-15160"].get("clone"))), ("平台纳管", 4, True))
        pf2 = FO.platform_state()
        self.assertEqual({r["id"]: r["sid"] for r in pf2["running"]}["j_own4"], "自用 29-15160")
        self.assertFalse(any("ALICE-4gpu" in m for m in pf2["issues"]))

        res2 = FO.adopt_unlisted("j_own_ret", acct, label="新四卡", forget_fn=lambda s: forgot.append((s["id"], s["port"])), clear_ovr=noop_ovr)
        self.assertEqual((res2["id"], res2["label"], res2["restored"]), ("29-old", "新四卡", True))
        hs2 = {h["id"]: h for h in C.active_hosts()}
        self.assertEqual((hs2["29-old"]["platform_job"], hs2["29-old"]["label"], hs2["29-old"].get("returned")),
                         ("ALICE_restore", "新四卡", None))

    def test_register_unlisted_server_flow_and_guards(self):
        """#1100：组员名未登记作业一键登记为组内服务器（写 [[fleet.servers]] + boot.json + 自动补名册 + 消告警 + 唤醒探活、不装 worker）与防重/权限拦截。"""
        from labmon import lease as LS
        from labmon import users as U

        acct = self._sync_unlisted_jobs()
        forgot, wakes = [], []
        FO.set_wake_hook(lambda: wakes.append(1))
        try:
            res = FO.register_unlisted_server("j_carol2", acct, forget_fn=lambda s: forgot.append((s["id"], s["port"])))
        finally:
            FO.set_wake_hook(None)
        self.assertEqual((res["id"], res["holder"], res["job"], res["port"], res["gpu"], res["has_clone"], res["person_added"]),
                         ("27-15163", "CAROL", "CAROL-2", 15163, 2, True, True))
        self.assertEqual((forgot, len(wakes)), ([("27-15163", 15163)], 1))
        cfg2 = F.conf()
        srv = next(s for s in cfg2["servers"] if s["id"] == "27-15163")
        self.assertEqual((srv["holder"], srv["job"], srv["port"], srv["pool"], srv.get("gpus"), srv.get("manage")),
                         ("CAROL", "CAROL-2", 15163, PUB, 2, False))
        self.assertNotIn("27-15163", {h["id"] for h in C.all_hosts()})
        self.assertIn("CAROL", F.registered_people())
        be = FO.boot()["27-15163"]
        self.assertEqual((be["src"], be["job_id"], be["holder"], bool(be.get("clone"))), ("平台登记", "j_carol2", "CAROL", True))
        pf = FO.platform_state()
        self.assertEqual({r["id"]: r["sid"] for r in pf["running"]}["j_carol2"], "27-15163")
        self.assertFalse(any("CAROL-2" in m for m in pf["issues"]))
        # 重复登记、非法 holder / server_id 与备节点均被拦截
        with self.assertRaises(P.PlatformError):
            FO.register_unlisted_server("j_carol2", acct, forget_fn=lambda s: None)
        with self.assertRaises(U.Denied) as cm:
            FO.register_unlisted_server("jz", acct, holder="bad name!", forget_fn=lambda s: None)
        self.assertEqual(cm.exception.code, 400)
        with self.assertRaises(U.Denied) as cm:
            FO.register_unlisted_server("jz", acct, server_id="../bad", forget_fn=lambda s: None)
        self.assertEqual(cm.exception.code, 400)
        with unittest.mock.patch.object(LS, "primary", return_value=False):
            with self.assertRaises(C.ConfigError):
                FO.register_unlisted_server("jz", acct, forget_fn=lambda s: None)

    def test_sync_unlisted_detail_limit_caps_roles_calls(self):
        """#1100：单次 run_sync 补查未登记作业 roles 上限保护（防极端连刷），超限作业仍推断 suggested_holder 并记核对提示。"""
        hf = self.hf
        hf.write_text(
            f'[[hosts]]\nid = "29"\nssh = "root@198.51.100.29"\nport = 15155\nworker = "auto"\n'
            f'platform = "{self.plat.url}"\nplatform_user = "u"\nplatform_job = "ALICE"\nplatform_pool = "{PRIV}"\n\n'
            f'[fleet]\nprivate_pools = ["{PRIV}"]\npublic_max = 4\nplatform = "{self.plat.url}"\nplatform_user = "u"\n'
        )
        acct = self.me("alice", "ALICE")
        self.plat.jobs = [
            {"id": "j_alice", "taskName": "ALICE", "poolName": PRIV, "createTime": "2026-11-05 10:00:00",
             "runningCount": 1, "port": "15155", "ip": "192.0.2.29", "image": REG + "ubuntu:aa", "gpu": 1},
            *[{"id": f"j_u{i}", "taskName": f"MEM{i}-2", "poolName": PRIV, "createTime": "2026-11-06 08:00:00",
               "runningCount": 1, "port": str(15160 + i), "ip": "192.0.2.29", "image": REG + "ubuntu:aa", "gpu": 1}
              for i in range(4)],
        ]
        self.plat.page = 20
        with unittest.mock.patch.object(FO, "SYNC_UNLISTED_DETAIL_LIMIT", 2):
            FO.start("sync", F.conf(), account=acct, password=lambda u: "pw", pace=0)
            for th in threading.enumerate():
                if th.name == "fleet-sync":
                    th.join(10)
        self.assertIsNone(FO.op()["error"], FO.op())
        unlisted_roles = [p.rsplit("/", 1)[1] for p, _, _ in self.plat.calls
                          if p.startswith("/workManage/getWorkTaskInfo/j_u")]
        self.assertEqual(len(unlisted_roles), 2)
        pf = FO.platform_state()
        by_id = {r["id"]: r for r in pf["running"]}
        self.assertEqual(by_id["j_u0"]["port"], 15160)
        self.assertEqual(by_id["j_u3"].get("suggested_holder"), "MEM3")
        self.assertIsNone(by_id["j_u3"].get("port"))
        self.assertTrue(any("暂未补查连接详情" in m for m in pf["issues"]))

    def _seed_unlisted_jobs(self):
        hf = self.hf
        hf.write_text(
            f'[[hosts]]\nid = "29"\nssh = "root@198.51.100.29"\nport = 15155\nworker = "auto"\n'
            f'platform = "{LOCAL_URL}"\nplatform_user = "u"\nplatform_job = "ALICE"\nplatform_pool = "{PRIV}"\n\n'
            f'[fleet]\nprivate_pools = ["{PRIV}"]\npublic_max = 4\nplatform = "{LOCAL_URL}"\nplatform_user = "u"\n'
            f'[[fleet.servers]]\nid = "a"\nholder = "AA"\nssh = "root@198.51.100.29"\nport = 15001\npool = "{PRIV}"\n'
        )
        acct = self.me("alice", "ALICE")
        from fixtures import add_account
        from labmon import users as U
        with unittest.mock.patch("labmon.users._log"):
            add_account("unbound_adm", "admin")
        with U._edit() as ud:
            ud["users"]["unbound_adm"].pop("fleet_person", None)
        FO.logout()  # 无热平台登录态，测纯本地安全校验与缓存回退
        save_json(F.state_file("boot.json"), {"29": {"ip": "192.0.2.29", "pool": PRIV, "job": "ALICE"}})
        save_json(F.state_file("platform.json"), {
            "t": 1700000000, "user": "u",
            "running": [
                {"id": "j_member", "name": "ZZ", "pool": PRIV, "created": "2026-11-06 08:00:00", "left": "6d", "sid": None,
                 "suggested_holder": "ZZ", "ip": "192.0.2.29", "port": 15170},
                {"id": "j_dup_srv", "name": "ALICE-dup", "pool": PRIV, "created": "2026-11-06 08:00:00", "left": "6d", "sid": None,
                 "ip": "192.0.2.29", "port": 15001},
                {"id": "j_ok", "name": "ALICE-4gpu", "pool": PRIV, "created": "2026-11-06 08:00:00", "left": "6d", "sid": None,
                 "suggested_holder": "ALICE", "ip": "192.0.2.29", "port": 15175, "gpu": 4},
            ],
            "stopped": [], "issues": ["平台上运行中、看板没登记：ALICE-4gpu（node07-专用，11-06 08:00 创建）"], "changes": [],
        })
        return acct

    def test_adopt_unlisted_security_and_duplicate_guards(self):
        """#890/#1100：管理员可纳管任意本账号未登记作业；保留未绑定拒绝、参数校验、核对账号校验、防重复登记、备用节点拒绝与离线回退。"""
        from labmon import lease as LS
        from labmon import users as U

        acct = self._seed_unlisted_jobs()
        # 1) 未绑定组内人员的管理员不能纳管为自用主机（403）
        with self.assertRaises(U.Denied) as cm:
            FO.adopt_unlisted("j_ok", "unbound_adm", forget_fn=lambda s: None)
        self.assertEqual(cm.exception.code, 403)
        # 2) 非法主机 id 与标签 → 400
        for bad_id in ("../evil", "pool", "pool:x", "bad id"):
            with self.assertRaises(U.Denied) as cm:
                FO.adopt_unlisted("j_ok", acct, host_id=bad_id, forget_fn=lambda s: None)
            self.assertEqual(cm.exception.code, 400)
        with self.assertRaises(U.Denied) as cm:
            FO.adopt_unlisted("j_ok", acct, label="line1\nline2", forget_fn=lambda s: None)
        self.assertEqual(cm.exception.code, 400)
        # 3) 备用节点拒绝（LS.need → ConfigError）
        with unittest.mock.patch.object(LS, "primary", return_value=False):
            with self.assertRaises(C.ConfigError):
                FO.adopt_unlisted("j_ok", acct, forget_fn=lambda s: None)
        # 4) 与组内服务器同 (ssh, port) 冲突 → PlatformError（纳管与登记均拦截）
        for fn in (lambda: FO.adopt_unlisted("j_dup_srv", acct, forget_fn=lambda s: None),
                   lambda: FO.register_unlisted_server("j_dup_srv", acct, holder="ZZ", forget_fn=lambda s: None)):
            with self.assertRaises(P.PlatformError) as cm:
                fn()
            self.assertIn("已登记为组内服务器 a", str(cm.exception))
        # 5) 核对缓存账号与当前配置不一致 → 403
        pf = FO.platform_state()
        save_json(F.state_file("platform.json"), {**pf, "user": "other_plat_acct"})
        with self.assertRaises(U.Denied) as cm:
            FO.register_unlisted_server("j_member", acct, holder="ZZ", forget_fn=lambda s: None)
        self.assertEqual(cm.exception.code, 403)
        save_json(F.state_file("platform.json"), pf)
        # 6) 管理员二次确认也可纳管组员名作业（j_member）与本人作业（j_ok），再次纳管报重复
        out_m = FO.adopt_unlisted("j_member", acct, forget_fn=lambda s: None, clear_ovr=lambda *a, **k: (True, "无遗留借用指令"))
        self.assertEqual((out_m["id"], out_m["holder"], out_m["job"]), ("29-15170", "ALICE", "ZZ"))
        out = FO.adopt_unlisted("j_ok", acct, host_id="my-4gpu", forget_fn=lambda s: None, clear_ovr=lambda *a, **k: (True, "无遗留借用指令"))
        self.assertEqual((out["id"], out["has_clone"], out["gpu"]), ("my-4gpu", False, 4))
        with self.assertRaises(P.PlatformError) as cm:
            FO.adopt_unlisted("j_ok", acct, forget_fn=lambda s: None)
        self.assertIn("不能重复纳管", str(cm.exception))

    def test_adopt_unlisted_auto_id_and_restore_conflict_guards(self):
        """#890 复审回归 P1-1：自动推导与恢复路径的最终主机 ID 同样必须拦截与组内服务器/既有主机重名，保护对方 boot.json 与 hosts.toml。"""
        hf = self.hf
        hf.write_text(
            f'[[hosts]]\nid = "29"\nssh = "root@198.51.100.29"\nport = 15155\nworker = "auto"\n'
            f'platform = "{self.plat.url}"\nplatform_user = "u"\nplatform_job = "ALICE"\nplatform_pool = "{PRIV}"\n\n'
            f'[[hosts]]\nid = "29-ret"\nssh = "root@198.51.100.29"\nport = 15177\nworker = "auto"\n'
            f'platform = "{self.plat.url}"\nplatform_user = "u"\nplatform_job = "ALICE-old"\nplatform_pool = "{PRIV}"\n'
            f'returned = "2026-11-05 20:00"\n\n'
            f'[fleet]\nprivate_pools = ["{PRIV}"]\npublic_max = 4\nplatform = "{self.plat.url}"\nplatform_user = "u"\n'
            f'[[fleet.servers]]\nid = "29-15176"\nholder = "ZZ"\nssh = "root@198.51.100.28"\nport = 15009\npool = "{PRIV}"\n'
        )
        acct = self.me("alice", "ALICE")
        # 给组内服务器 29-15176 预置受保护开机参数，严禁被自动推导同名纳管覆盖
        orig_srv_boot = {"holder": "ZZ", "job": "ZZ", "job_id": "j_zz_srv", "pool": PRIV, "ip": "192.0.2.28"}
        save_json(F.state_file("boot.json"), {
            "29": {"ip": "192.0.2.29", "pool": PRIV, "job": "ALICE"},
            "29-15176": dict(orig_srv_boot),
        })
        self.plat.jobs = [
            {"id": "j_mine", "taskName": "ALICE", "poolName": PRIV, "createTime": "2026-11-05 10:00:00",
             "runningCount": 1, "port": "15155", "ip": "192.0.2.29", "image": REG + "ubuntu:aa", "gpu": 1, "userName": "u"},
            {"id": "j_zz_srv", "taskName": "ZZ", "poolName": PRIV, "createTime": "2026-11-05 10:00:00",
             "runningCount": 1, "port": "15009", "ip": "192.0.2.28", "image": REG + "ubuntu:aa", "gpu": 1, "userName": "u"},
            {"id": "j_clash", "taskName": "ALICE-clash", "poolName": PRIV, "createTime": "2026-11-06 08:00:00",
             "runningCount": 1, "port": "15176", "ip": "192.0.2.29", "image": REG + "ubuntu:aa", "gpu": 2, "userName": "u"},
            {"id": "j_ret", "taskName": "ALICE-ret", "poolName": PRIV, "createTime": "2026-11-06 08:05:00",
             "runningCount": 1, "port": "15177", "ip": "192.0.2.29", "image": REG + "ubuntu:aa", "gpu": 1, "userName": "u"},
        ]
        self.plat.page = 20
        c = F.conf()
        FO.start("sync", c, account=acct, password=lambda u: "pw", pace=0)
        for th in threading.enumerate():
            if th.name == "fleet-sync":
                th.join(10)
        self.assertIsNone(FO.op()["error"], FO.op())
        rows = {r["id"]: r for r in FO.platform_state()["running"]}
        # 冲突的默认 id（29-15176）不应被推荐为 suggested_id
        self.assertIsNone(rows["j_clash"].get("suggested_id"))

        # 省略 host_id 时自动生成 29-15176 撞上组内服务器 id → 必须拒绝且不得覆盖对方 boot.json
        with self.assertRaises(P.PlatformError) as cm:
            FO.adopt_unlisted("j_clash", acct, forget_fn=lambda s: None)
        self.assertIn("组内服务器占用", str(cm.exception))
        self.assertEqual(FO.boot()["29-15176"]["job_id"], "j_zz_srv")
        self.assertNotIn("29-15176", {h["id"] for h in C.all_hosts()})

        # 底层 config.add_mine_host 锁内同样拒绝与 [[fleet.servers]] 重名
        with self.assertRaises(C.ConfigError):
            C.add_mine_host("29-15176", "ALICE-clash", "root@198.51.100.29", 15176, PRIV, holder="ALICE")

        # 显式传入不冲突的新 id 可正常纳管，且对方 boot.json 完好无损
        ok_res = FO.adopt_unlisted("j_clash", acct, host_id="my-15176", forget_fn=lambda s: None, clear_ovr=lambda *a, **k: (True, "无遗留借用指令"))
        self.assertEqual(ok_res["id"], "my-15176")
        self.assertEqual(FO.boot()["29-15176"]["job_id"], "j_zz_srv")

        # 恢复同地址端口已归还主机 29-ret 时若显式指定不匹配的 custom_id → 必须拒绝（防校验 A 落盘 B）
        with self.assertRaises(P.PlatformError) as cm:
            FO.adopt_unlisted("j_ret", acct, host_id="wrong-id", forget_fn=lambda s: None)
        self.assertIn("29-ret", str(cm.exception))

    def test_adopt_unlisted_restore_clears_stale_clone_when_no_new_clone(self):
        """#890 复审回归 P1-2：恢复已归还主机且未取得当前作业新 clone 时，必须清除旧条目遗留的 clone/clone_job/clone_t 与 dropped，防止错配进新池模板。"""
        hf = self.hf
        old_pool = "old-pool-other"
        hf.write_text(
            f'[[hosts]]\nid = "29"\nssh = "root@198.51.100.29"\nport = 15155\nworker = "auto"\n'
            f'platform = "{LOCAL_URL}"\nplatform_user = "u"\nplatform_job = "ALICE"\nplatform_pool = "{PRIV}"\n\n'
            f'[[hosts]]\nid = "29-old"\nssh = "root@198.51.100.29"\nport = 15165\nworker = "auto"\n'
            f'platform = "{LOCAL_URL}"\nplatform_user = "u"\nplatform_job = "ALICE-old"\nplatform_pool = "{old_pool}"\n'
            f'returned = "2026-11-05 20:00"\n\n'
            f'[fleet]\nprivate_pools = ["{PRIV}"]\npublic_max = 4\nplatform = "{LOCAL_URL}"\nplatform_user = "u"\n'
        )
        acct = self.me("alice", "ALICE")
        stale_clone = {
            "taskName": "ALICE-old", "poolId": "p_old_stale", "machineAmount": 1,
            "cloneTaskRoleVOList": [{"taskRoleName": "r", "allocatedQuantity": 1, "specificationId": "sp_stale",
                                     "imageName": "reg/stale:v0", "runCmd": "old",
                                     "cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": "15165"}]}],
        }
        save_json(F.state_file("boot.json"), {
            "29": {"ip": "192.0.2.29", "pool": PRIV, "job": "ALICE"},
            "29-old": {"ip": "192.0.2.29", "pool": old_pool, "job": "ALICE-old", "job_id": "j_old",
                       "clone": stale_clone, "clone_job": "j_old", "clone_t": 1600000000,
                       "dropped": {"t": 1600000100, "holder": "ALICE", "port": 15165, "pool": old_pool, "ssh": "root@198.51.100.29"}},
        })
        FO.logout()  # 无热登录态，clone_cfg 为 None
        save_json(F.state_file("platform.json"), {
            "t": 1700000000,
            "running": [
                {"id": "j_new_priv", "name": "ALICE-new", "pool": PRIV, "created": "2026-11-06 09:00:00",
                 "left": "6d", "sid": None, "owner": "ALICE", "platform_user": "u",
                 "ip": "192.0.2.29", "port": 15165, "gpu": 4},
            ],
            "stopped": [], "issues": [], "changes": [],
        })
        res = FO.adopt_unlisted("j_new_priv", acct, forget_fn=lambda s: None, clear_ovr=lambda *a, **k: (True, "无遗留借用指令"))
        self.assertEqual((res["id"], res["restored"], res["has_clone"]), ("29-old", True, False))
        be = FO.boot()["29-old"]
        for stale_k in ("clone", "clone_job", "clone_t", "dropped"):
            self.assertNotIn(stale_k, be, f"恢复主机无新 clone 时不应保留旧字段 {stale_k}")
        self.assertEqual((be["pool"], be["job_id"], be["gpu"]), (PRIV, "j_new_priv", 4))
        # 真实上游集成断言：fleetboot.ref() 绝不能把旧池 stale_clone 当成新池模板
        self.assertEqual(FB.ref(F.conf(), PRIV), (None, None, None))

    def test_sync_multi_admin_real_users_add_and_known_people_unpack(self):
        """#890/#1100：经真实 users.add() 创建管理员与普通用户，known_people_names 正确解包、infer_job_holder 准确推断，所有未登记作业均补全详情并可登记/纳管。"""
        from labmon import users as U
        hf = self.hf
        hf.write_text(
            f'[[hosts]]\nid = "29"\nssh = "root@198.51.100.29"\nport = 15155\nworker = "auto"\n'
            f'platform = "{self.plat.url}"\nplatform_user = "u"\nplatform_job = "ALICE"\nplatform_pool = "{PRIV}"\n\n'
            f'[fleet]\nprivate_pools = ["{PRIV}"]\npublic_max = 4\nplatform = "{self.plat.url}"\nplatform_user = "u"\n'
        )
        for p in ("ALICE", "BOB", "CAROL"):
            FB.set_person(p, roster_only=True)
        with unittest.mock.patch("labmon.users._log"):
            U.add("alice", "admin", person="ALICE", by="test")
            U.add("bob_adm", "admin", person="BOB", by="test")
            U.add("carol", "user", person="CAROL", by="test")
        cfg = F.conf()
        known = FB.known_people_names(cfg)
        self.assertTrue({"ALICE", "BOB", "CAROL"}.issubset(known), known)
        self.assertFalse(any("(" in str(x) for x in known), f"不应把 people_of() 元组字符串化塞入集合：{known}")
        self.assertEqual(FB.infer_job_holder("carol-2gpu", known), "CAROL")
        self.assertEqual(FB.infer_job_holder("DAVE-2", known), "DAVE")

        self.plat.jobs = [
            {"id": "j_alice", "taskName": "ALICE", "poolName": PRIV, "createTime": "2026-11-05 10:00:00",
             "runningCount": 1, "port": "15155", "ip": "192.0.2.29", "image": REG + "ubuntu:aa", "gpu": 1},
            {"id": "j_bob_4gpu", "taskName": "BOB-4gpu", "poolName": PRIV, "createTime": "2026-11-06 08:00:00",
             "runningCount": 1, "port": "15168", "ip": "192.0.2.29", "image": REG + "ubuntu:aa", "gpu": 4},
            {"id": "j_carol", "taskName": "CAROL-2gpu", "poolName": PRIV, "createTime": "2026-11-06 08:10:00",
             "runningCount": 1, "port": "15169", "ip": "192.0.2.29", "image": REG + "ubuntu:aa", "gpu": 2},
        ]
        self.plat.page = 20
        FO.start("sync", cfg, account="alice", password=lambda u: "pw", pace=0)
        for th in threading.enumerate():
            if th.name == "fleet-sync":
                th.join(10)
        self.assertIsNone(FO.op()["error"], FO.op())
        role_ids = [p.rsplit("/", 1)[1] for p, _, _ in self.plat.calls if p.startswith("/workManage/getWorkTaskInfo/")]
        self.assertIn("j_carol", role_ids)
        rows = {r["id"]: r for r in FO.platform_state()["running"]}
        self.assertEqual((rows["j_bob_4gpu"].get("suggested_holder"), rows["j_bob_4gpu"].get("port"), rows["j_bob_4gpu"].get("gpu")),
                         ("BOB", 15168, 4))
        self.assertEqual((rows["j_carol"].get("suggested_holder"), rows["j_carol"].get("port"), rows["j_carol"].get("gpu")),
                         ("CAROL", 15169, 2))
        FO.logout()
        reg = FO.register_unlisted_server("j_carol", "alice", holder="carol", forget_fn=lambda s: None)
        self.assertEqual((reg["id"], reg["holder"], reg["person_added"]), ("29-15169", "CAROL", False))
        # P1 回归：已绑定看板账号的组员机显式落盘 manage = false，绝不自动接入调度或生成 worker="auto"
        self.assertIn("manage = false", self.hf.read_text(encoding="utf-8"))
        srv_c = next(s for s in F.conf()["servers"] if s["id"] == "29-15169")
        self.assertIs(srv_c.get("manage"), False)
        st_c = C.member_manage_state(srv_c, C.all_hosts())
        self.assertEqual((st_c["on"], st_c["opt_out"], st_c["state"]), (False, True, "opt_out"))
        self.assertNotIn("29-15169", {h["id"] for h in C.active_hosts()})
        res = FO.adopt_unlisted("j_bob_4gpu", "bob_adm", forget_fn=lambda s: None, clear_ovr=lambda *a, **k: (True, "无遗留借用指令"))
        self.assertEqual((res["id"], res["holder"], res["gpu"]), ("29-15168", "BOB", 4))

    def _lease_hosts(self, now, old_started):
        from fixtures import add_account

        with unittest.mock.patch("labmon.users._log"):
            add_account("alice", "admin", person="ALICE")
            add_account("aa_member", "user", person="AA")
        hf = self.hf
        hf.write_text(
            f'[[hosts]]\nid = "29"\nssh = "root@198.51.100.29"\nport = 15155\nplatform_job = "ALICE"\nplatform_pool = "{PRIV}"\n'
            'worker_home = "/root/data1/labmon"\ndata_root = "/root/data1"\npython = "/usr/bin/python3"\n\n'
            f'[fleet]\nprivate_pools = ["{PRIV}"]\nlease_days = 7\nauto_renew = true\nauto_renew_h = 24\n'
            f'platform = "{LOCAL_URL}"\nplatform_user = "u"\n\n'
            f'[[fleet.servers]]\nid = "a"\nholder = "AA"\nssh = "root@198.51.100.29"\nport = 15158\npool = "{PRIV}"\n\n'
            f'[[fleet.servers]]\nid = "b"\nholder = "BB"\nssh = "root@198.51.100.28"\nport = 15159\npool = "{PUB}"\n'
            'borrow_since = "2026-11-01 00:00"\nborrow_by = "ALICE"\n',
            encoding="utf-8",
        )
        c = F.conf()
        # 写入旧探针缓存（两台均空闲、启动于 6.5 天前）
        save_json(F.state_dir() / "state.json", {
            "a": {"started": old_started, "last": now - 600, "sample": {"state": "keepalive", "work": [], "share": True}},
            "b": {"started": old_started, "last": now - 600, "sample": {"state": "keepalive", "work": [], "share": True}},
        })
        cli = P.Client(LOCAL_URL)
        cli.token = "tok"
        FO.SESS.update(cli=cli, at=now, url=LOCAL_URL, user="u", bad=False)

        uh = {h["id"]: h for h in C.active_hosts()}
        self.assertTrue(uh["a"].get("member_auto"))
        self.assertTrue(uh["b"].get("borrow"))

        def make_entry(hid: str, *, st_started: float, st_t: float):
            h = uh[hid]
            info = {"gpus": [{"i": 0, "uuid": "G0", "name": "A6000", "used": 2000, "total": 46000, "free": 44000, "util": 0}],
                    "mem": {"used": 4.0, "limit": 120.0, "anon": 2.0, "src": "cgroup"},
                    "cpu_used": 0.5, "cpu_quota": 16.0, "nproc": 64, "started": st_started}
            raw = {"status": fake_status(t=st_t, info=info), "clock": round(now)}
            e = O._host_entry(h, raw, None, False, None, state_dir(), now)
            O._annotate(e, h, [], {}, {}, now)
            O.health([e], {hid: h}, now, fleet_ids={"a", "b"})
            return e

        return c, make_entry

    def test_auto_renew_and_borrow_respect_fresh_worker_and_boot_lease(self):
        """#904 真实上游集成回归：探针 st['started'] 滞后在 6.5 天前（已进 24h 自动续租窗口），
        经 overview._host_entry/_annotate/health 产出的新鲜 worker 快照 info.started 为刚刚启动（0 天前）时：
        1. member_auto 与 borrowed 主机在 _host_lease_and_state / auto_renew_tick / set_skip_renew / borrow.check 均立即使用约 7 天新租期；
        2. worker 过期（not worker_fresh）时自动回退 st['started'] 或更晚的 boot.json created。"""
        from labmon import borrow as B

        now = 1_800_000_000.0
        old_started = now - 6.5 * 86400                        # 剩 12 小时，已进 24h 温和自动续租窗口
        new_started = now - 120                                # 刚启动的新容器，剩约 7 天
        c, make_entry = self._lease_hosts(now, old_started)
        e_a = make_entry("a", st_started=new_started, st_t=now - 10)
        e_b = make_entry("b", st_started=new_started, st_t=now - 10)
        expected_end = new_started + 7 * 86400

        # 1. _host_lease_and_state 与 auto_renew_tick：两台均识别为约 7 天新租期，绝不误触发自动续租
        end_a, _, _, _, _ = FO._host_lease_and_state(c["servers"][0], c, {"a": e_a, "b": e_b}, F._load_state())
        end_b, _, _, _, _ = FO._host_lease_and_state(c["servers"][1], c, {"a": e_a, "b": e_b}, F._load_state())
        self.assertAlmostEqual(end_a, expected_end, delta=1)
        self.assertAlmostEqual(end_b, expected_end, delta=1)

        called = []
        FO.auto_renew_tick(c, hosts=[e_a, e_b], t=now, start_fn=lambda *a, **kw: called.append(kw))
        self.assertEqual(called, [])

        # set_skip_renew 绑定的期号也是新租期，而非旧探针租期
        FO.set_skip_renew("a", True, cfg=c, hosts=[e_a, e_b], account="alice", t=now)
        self.assertAlmostEqual(FO.auto_renew_state()["skip"]["a"]["lease_end"], round(expected_end), delta=1)
        FO.set_skip_renew("a", False, cfg=c, hosts=[e_a, e_b], account="alice", t=now)

        # borrow.check 与 _guest_cut：借用截止同步反映新租期（不再按旧租期剩 11 小时截止）
        ovr_calls = []
        B.check([e_a, e_b], now, cfg=c, ovr=lambda *a: (ovr_calls.append(a), 0)[1])
        self.assertAlmostEqual(e_b["borrow"]["cutoff"], expected_end - B.MARGIN_S, delta=1)
        save_json(state_dir() / "snapshot.json", {"t": round(now), "hosts": [e_a, e_b]})
        self.assertAlmostEqual(B._guest_cut("b")[1], expected_end - B.MARGIN_S, delta=1)

        # 2. worker 过期（not worker_fresh）且无 boot.json 时，回退旧探针 st['started']（会触发温和自动续租）
        e_a_stale = make_entry("a", st_started=new_started, st_t=now - C.STALE_S - 60)
        self.assertFalse(F.worker_fresh(e_a_stale))
        end_a_stale, is_idle, _, _, _ = FO._host_lease_and_state(c["servers"][0], c, {"a": e_a_stale}, F._load_state())
        self.assertEqual(end_a_stale, old_started + 7 * 86400)
        self.assertTrue(is_idle)
        # 写入更新的 boot.json created 后，即使 worker 仍过期也不再退回旧租期
        save_json(F.state_file("boot.json"), {"a": {"created": C.fmt_time(new_started, year=True)}})
        end_a_boot, _, _, _, _ = FO._host_lease_and_state(c["servers"][0], c, {"a": e_a_stale}, F._load_state())
        self.assertAlmostEqual(end_a_boot, expected_end, delta=60)
        FO.auto_renew_tick(c, hosts=[e_a_stale], t=now, start_fn=lambda *a, **kw: called.append(kw))
        self.assertEqual(called, [])

        self._check_mine_lease(c, make_entry, now, old_started, called)

    def _check_mine_lease(self, c, make_entry, now, old_started, called):
        hf = self.hf
        # 3. 未配 lease_days / lease_until 的自用主机绝不回退 [fleet] lease_days，不误触发自动续租
        mine_slot = next(x for x in FB.slots(c) if x["id"] == "29")
        e_29 = make_entry("29", st_started=old_started, st_t=now - 10)
        self.assertIsNone(e_29.get("lease_days"))
        self.assertIsNone(e_29.get("lease_end"))
        end_29, _, _, _, _ = FO._host_lease_and_state(mine_slot, c, {"29": e_29}, F._load_state(), boots={})
        self.assertIsNone(end_29)
        FO.auto_renew_tick(c, hosts=[e_29], t=now, start_fn=lambda *a, **kw: called.append(kw))
        self.assertFalse(any("29" in kw.get("ids", []) for kw in called))
        # 若自用机自身配了独立短租期 lease_days=3 且快照条目缺 lease_days 键，按自身 3 天算而不被 [fleet] 7 天覆写
        hf.write_text(hf.read_text(encoding="utf-8").replace('platform_job = "ALICE"\n', 'platform_job = "ALICE"\nlease_days = 3\n'), encoding="utf-8")
        e_29_min = {k: v for k, v in e_29.items() if k not in ("lease_days", "lease_until", "lease_end")}
        end_29_3d, _, _, _, _ = FO._host_lease_and_state(mine_slot, c, {"29": e_29_min}, F._load_state(), boots={})
        self.assertAlmostEqual(end_29_3d, old_started + 3 * 86400, delta=1)

    def test_renew_and_recover_sync_fleet_started_without_probe(self):
        """#904 善后同步回归：
        1. 借用中组内服务器续租走 mine_up（不跑 _probe），写完 boot.json 后即同步刷新 state.json[sid]['started'] 并清旧 warned；
           紧接着跑 fleet.lease_notices 与 auto_renew_tick 均不误触发旧租期提醒或重复自动续租；
        2. 普通组内服务器续租在 keepalive/_probe 失败停在最后一步时，state.json[sid]['started'] 同样已刷新，不残留旧租期；
        3. 异常停机自动拉起 run_recover 走借用机 mine_up 分支时，同样同步刷新 state.json[sid]['started']。"""
        self.sync()
        c = cfg(self.plat.url)
        c.update(auto_renew=True, auto_renew_h=24, public_max=4)
        c["servers"][1].update(borrow_since="2026-11-06 10:00", borrow_until="2026-11-20 18:00", borrow_for=["p1"])
        # FleetPlat 提交第 1/2/3 个新作业的 createTime 分别为 "2026-11-06 01/02/03:00:00"
        ct1 = C.parse_time("2026-11-06 01:00:00")
        ct2 = C.parse_time("2026-11-06 02:00:00")
        ct3 = C.parse_time("2026-11-06 03:00:00")
        old_started = ct1 - 6.5 * 86400
        save_json(F.state_dir() / "state.json", {
            "a": {"started": old_started, "warned": [24], "lease_end": round(old_started + 7 * 86400),
                  "sample": {"state": "keepalive", "work": [], "share": True}},
            "b": {"started": old_started, "warned": [24], "lease_end": round(old_started + 7 * 86400),
                  "sample": {"state": "keepalive", "work": [], "share": True}},
        })
        save_json(state_dir() / "snapshot.json", {"hosts": [{"id": "b", "label": "27（借 BB）", "worker_up": True,
                                                             "status": fake_status(running=[])}]})

        self._check_borrowed_renew_started(c, ct1)
        self._check_failed_probe_started(c, ct2)
        self._check_recovered_started(c, ct3, old_started)

    def _check_borrowed_renew_started(self, c, ct1):
        # 1. 借用机 b 续租走 mine_up（不跑 _probe）
        seq = []
        rem = Remote(down=0)
        self._renew_borrowed(c, rem, seq, t=ct1)
        self.assertIsNone(FO.op()["error"], FO.op())
        self.assertEqual(rem.probed, [])
        st_b = F._load_state()["b"]
        self.assertEqual(st_b["started"], round(ct1))
        self.assertEqual(st_b["warned"], [])
        self.assertEqual(F.lease_notices(c, F._load_state(), ct1 + 60, hosts=[]), [])
        called = []
        FO.auto_renew_tick(c, hosts=[], t=ct1 + 60, start_fn=lambda *a, **kw: called.append(kw))
        self.assertFalse(any("b" in kw.get("ids", []) for kw in called))

    def _check_failed_probe_started(self, c, ct2):
        # 2. 普通组内机 a 续租在 _probe 失败窗口内，state.json['a']['started'] 依然已更新
        def boom_probe(sid):
            raise RuntimeError("ssh 探测临时失败")

        rem_a = Remote(down=0)
        FO.start("renew", c, ids=["a"], password=lambda u: "pw", pace=0, poll=0.01, wait_s=5, ssh_poll=0.01, ssh_wait_s=5,
                 probe=lambda sid: ("keepalive", "") if sid == "a" and not rem_a.ssh_calls else boom_probe(sid),
                 ssh_fn=rem_a.ssh, forget_fn=rem_a.forget, t=ct2)
        for th in threading.enumerate():
            if th.name == "fleet-renew":
                th.join(10)
        self.assertIsNotNone(FO.op()["error"])
        st_a = F._load_state()["a"]
        self.assertEqual(st_a["started"], round(ct2))
        self.assertEqual(st_a["warned"], [])

    def _check_recovered_started(self, c, ct3, old_started):
        # 3. 异常停机自动拉起 run_recover 走借用机 b 的 mine_up 分支同样同步刷新 state.json['b']['started']
        st_all = F._load_state()
        st_all["b"]["started"] = old_started
        st_all["b"]["warned"] = [24]
        save_json(F.state_dir() / "state.json", st_all)
        self.plat.jobs = [j for j in self.plat.jobs if j["taskName"] != "BB"]
        seq2 = []
        rem_r = Remote(down=0)
        FO.start("recover", c, ids=["b"], password=lambda u: "pw", pace=0, poll=0.01, wait_s=5, ssh_poll=0.01, ssh_wait_s=5,
                 probe=rem_r.probe, ssh_fn=rem_r.ssh, forget_fn=rem_r.forget, t=ct3, down_since=round(ct3 - 300),
                 **self.mine_kw(seq2))
        for th in threading.enumerate():
            if th.name == "fleet-recover":
                th.join(10)
        self.assertIsNone(FO.op()["error"], FO.op())
        st_b2 = F._load_state()["b"]
        self.assertEqual(st_b2["started"], round(ct3))
        self.assertEqual(st_b2["warned"], [])

    def test_gpu_quota_preview_open_swap_reconcile_renew_recover(self):
        """#903：按 GPU 卡数核算配额——4 卡占满专用池、2+1 卡剩 1 卡再开 2 卡拦截、换人守恒放行、公用池多卡拦截（open/reconcile/renew/recover）、离线回退与 _pools_data 余量。"""
        self.remote = Remote()
        self.plat.avail[PID[PRIV]] = 4
        self.plat.avail[PID[PUB]] = 4
        self._check_full_private_pool()
        c2 = self._check_one_private_gpu_left()
        self._check_public_quota(c2)
        self._check_public_restart_quota()
        self._check_unlisted_quota(c2)
        self._check_gpu_counts(c2)
        self._check_multi_role_quota(c2)

    def _check_full_private_pool(self):
        # 1) 1 台 4 卡容器占满 private_max=4：open 预检与提交均拦截，原地换人（4 - 4 + 4 = 4）守恒放行
        hf = self.hf
        hf.write_text(
            f'[fleet]\nprivate_pools = ["{PRIV}"]\nprivate_max = 4\npublic_max = 2\n'
            f'platform = "{self.plat.url}"\nplatform_user = "u"\n'
            f'[[fleet.servers]]\nid = "a4"\nholder = "AA"\nssh = "root@198.51.100.29"\nport = 15001\npool = "{PRIV}"\n'
            f'[[fleet.servers]]\nid = "b1"\nholder = "BB"\nssh = "root@198.51.100.27"\nport = 15002\npool = "{PUB}"\n',
            encoding="utf-8",
        )
        self.plat.jobs = [
            {"id": "ja4", "taskName": "AA", "poolName": PRIV, "createTime": "2026-11-05 10:00:00",
             "runningCount": 1, "port": "15001", "image": REG + "ubuntu:aa", "gpu": 4},
            {"id": "jb1", "taskName": "BB", "poolName": PUB, "createTime": "2026-11-05 10:00:00",
             "runningCount": 1, "port": "15002", "image": REG + "ubuntu:bb", "gpu": 1},
        ]
        c = F.conf()
        FO.start("sync", c, password=lambda u: "pw", pace=0)
        for th in threading.enumerate():
            if th.name == "fleet-sync":
                th.join(10)
        self.assertIsNone(FO.op()["error"], FO.op())
        FB.set_defaults(REG + "ubuntu:aa", RUN)
        # 此时 a4 无实时 state.json（离线/未探到），回退 boot.json clone allocatedQuantity=4
        pv_open = FB.preview(c, "open", None, "EE", PRIV, tcp=lambda n, p: False, gpus=1)
        q_open = next(x for x in pv_open["items"] if x["item"] == "配额")
        self.assertFalse(q_open["ok"], q_open)
        self.assertIn("开完 5 卡（上限 4 卡）", q_open["note"])
        # 同台 4 卡机原地换人：4 - 4 + 4 = 4 <= 4 应通过
        pv_swap = FB.preview(c, "swap", "a4", "EE", tcp=lambda n, p: False)
        q_swap = next(x for x in pv_swap["items"] if x["item"] == "配额")
        self.assertTrue(q_swap["ok"], q_swap)
        self.assertIn("开完 4 卡（上限 4 卡）", q_swap["note"])
        # 真提交 open 同样被 _new_job 按 GPU 卡数拦截，平台零提交
        n0 = len(self.plat.calls)
        FO.start("open", c, ids=[], person="EE", pool=PRIV, gpus=1, probe=self.remote.probe,
                 ssh_fn=self.remote.ssh, forget_fn=self.remote.forget, ssh_poll=0.01,
                 password=lambda u: "pw", pace=0, poll=0.01, fast=0.01, tcp=lambda nd, p: False, hosts=self.fake_hosts())
        for th in threading.enumerate():
            if th.name == "fleet-open":
                th.join(10)
        self.assertIn("专用池运行中 4 卡（上限 4 卡），再开 1 卡会超（开完 5 卡）", FO.op()["error"])
        self.assertEqual(self.paths(n0), [])

    def _check_one_private_gpu_left(self):
        hf = self.hf
        # 2) 1 台 2 卡 + 1 台 1 卡剩 1 卡（private_max=4）：开 1 卡放行，开 2 卡在 preview 与 _new_job 均拦截
        hf.write_text(
            f'[fleet]\nprivate_pools = ["{PRIV}"]\nprivate_max = 4\npublic_max = 2\n'
            f'platform = "{self.plat.url}"\nplatform_user = "u"\n'
            f'[[fleet.servers]]\nid = "a2"\nholder = "AA"\nssh = "root@198.51.100.29"\nport = 15001\npool = "{PRIV}"\n'
            f'[[fleet.servers]]\nid = "a1"\nholder = "CC"\nssh = "root@198.51.100.29"\nport = 15003\npool = "{PRIV}"\n'
            f'[[fleet.servers]]\nid = "b1"\nholder = "BB"\nssh = "root@198.51.100.27"\nport = 15002\npool = "{PUB}"\n',
            encoding="utf-8",
        )
        self.plat.jobs = [
            {"id": "ja2", "taskName": "AA", "poolName": PRIV, "createTime": "2026-11-05 10:00:00",
             "runningCount": 1, "port": "15001", "image": REG + "ubuntu:aa", "gpu": 2},
            {"id": "ja1", "taskName": "CC", "poolName": PRIV, "createTime": "2026-11-05 10:00:00",
             "runningCount": 1, "port": "15003", "image": REG + "ubuntu:aa", "gpu": 1},
            {"id": "jb1", "taskName": "BB", "poolName": PUB, "createTime": "2026-11-05 10:00:00",
             "runningCount": 1, "port": "15002", "image": REG + "ubuntu:bb", "gpu": 1},
        ]
        c2 = F.conf()
        FO.start("sync", c2, password=lambda u: "pw", pace=0)
        for th in threading.enumerate():
            if th.name == "fleet-sync":
                th.join(10)
        self.assertIsNone(FO.op()["error"], FO.op())
        pv1 = FB.preview(c2, "open", None, "EE", PRIV, tcp=lambda n, p: False, gpus=1)
        self.assertTrue(next(x for x in pv1["items"] if x["item"] == "配额")["ok"])
        pv2 = FB.preview(c2, "open", None, "EE", PRIV, tcp=lambda n, p: False, gpus=2)
        self.assertFalse(next(x for x in pv2["items"] if x["item"] == "配额")["ok"])
        n1 = len(self.plat.calls)
        FO.start("open", c2, ids=[], person="EE", pool=PRIV, gpus=2, probe=self.remote.probe,
                 ssh_fn=self.remote.ssh, forget_fn=self.remote.forget, ssh_poll=0.01,
                 password=lambda u: "pw", pace=0, poll=0.01, fast=0.01, tcp=lambda nd, p: False, hosts=self.fake_hosts())
        for th in threading.enumerate():
            if th.name == "fleet-open":
                th.join(10)
        self.assertIn("专用池运行中 3 卡（上限 4 卡），再开 2 卡会超（开完 5 卡）", FO.op()["error"])
        self.assertEqual(self.paths(n1), [])
        return c2

    def _check_public_quota(self, c2):
        # 3) 公用池多卡超 public_max=2：open 2 卡（1+2>2）、reconcile、停机重开 renew 与异常拉起 recover 均拦截
        n2 = len(self.plat.calls)
        FO.start("open", c2, ids=[], person="EE", pool=PUB, gpus=2, probe=self.remote.probe,
                 ssh_fn=self.remote.ssh, forget_fn=self.remote.forget, ssh_poll=0.01,
                 password=lambda u: "pw", pace=0, poll=0.01, fast=0.01, tcp=lambda nd, p: False, hosts=self.fake_hosts())
        for th in threading.enumerate():
            if th.name == "fleet-open":
                th.join(10)
        self.assertIn("公用池运行中 1 卡（上限 2 卡），再开 2 卡会超（开完 3 卡）", FO.op()["error"])
        self.assertEqual(self.paths(n2), [])

        # reconcile：公用池仅 1 台 3 卡（> public_max=2）也必须报警
        rec = FO.reconcile(
            c2, c2["servers"],
            [{"id": "jb3", "taskName": "BB", "poolName": PUB, "createTime": "2026-11-05 10:00:00", "unusedTime": "6d"}],
            {"b1": ({"id": "jb3"}, {"gpu": 3})}, {}, {},
        )
        self.assertEqual((rec["pools"][PUB], rec["public"]), (3, 3))
        self.assertIn("公用池运行中 3 卡，超过全组上限 2 卡", rec["issues"])

    def _check_public_restart_quota(self):
        hf = self.hf
        # run_renew（平台已停重开）与 run_recover（异常停机自动拉起）：公用池已有 1 卡，重开 2 卡（1+2>2）必须拦截
        hf.write_text(
            hf.read_text(encoding="utf-8")
            + f'[[fleet.servers]]\nid = "b2"\nholder = "DD"\nssh = "root@198.51.100.27"\nport = 15004\npool = "{PUB}"\n',
            encoding="utf-8",
        )
        c3 = F.conf()
        self.plat.jobs.append({"id": "jb2_old", "taskName": "DD", "poolName": PUB, "createTime": "2026-11-05 09:00:00",
                               "runningCount": 0, "port": "15004", "image": REG + "ubuntu:bb", "gpu": 2})
        F.edit_state("boot.json", lambda b: b.setdefault("b2", {}).update(
            holder="DD", job="DD", pool=PUB, clone={
                "taskName": "DD", "poolId": PID[PUB], "machineAmount": 1, "envMap": {},
                "cloneStorageVolumeVOList": [{"mountPath": "/root/data1", "perm": "rw", "storagePath": "/nfs/x"}],
                "cloneTaskRoleVOList": [{"taskRoleName": "taskRole1", "allocatedQuantity": 2, "specificationId": "s",
                                         "imageName": REG + "ubuntu:bb", "runCmd": RUN,
                                         "cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": "15004"}]}],
            }))
        n3 = len(self.plat.calls)
        FO.start("renew", c3, ids=["b2"], probe=lambda sid: ("down", "已停"),
                 ssh_fn=self.remote.ssh, forget_fn=self.remote.forget, ssh_poll=0.01,
                 password=lambda u: "pw", pace=0, poll=0.01)
        for th in threading.enumerate():
            if th.name == "fleet-renew":
                th.join(10)
        self.assertIn("公用池已占 1 卡（全组上限 2 卡），再开 DD（2 卡）会超", FO.op()["error"])
        self.assertEqual(self.paths(n3), [])

        n4 = len(self.plat.calls)
        FO.start("recover", c3, ids=["b2"], probe=self.remote.probe,
                 ssh_fn=self.remote.ssh, forget_fn=self.remote.forget, ssh_poll=0.01,
                 password=lambda u: "pw", pace=0, poll=0.01, down_since=1700000000)
        for th in threading.enumerate():
            if th.name == "fleet-recover":
                th.join(10)
        self.assertIn("公用池已占 1 卡（全组上限 2 卡），再开 DD（2 卡）会超", FO.op()["error"])
        self.assertEqual(self.paths(n4), [])

    def _check_unlisted_quota(self, c2):
        # 4) 未登记多卡作业（列表行不带 gpu，经 _unlisted_ports 顺带读 roles 的 gpuTotal=3）复核拦截
        c4 = dict(c2, public_max=4)
        self.plat.jobs.append({"id": "jun3", "taskName": "ZZ3", "poolName": PUB, "createTime": "2026-11-05 11:00:00",
                               "runningCount": 1, "port": "15188", "image": REG + "ubuntu:bb", "gpu": 3})
        n5 = len(self.plat.calls)
        FO.start("open", c4, ids=[], person="EE", pool=PUB, gpus=1, probe=self.remote.probe,
                 ssh_fn=self.remote.ssh, forget_fn=self.remote.forget, ssh_poll=0.01,
                 password=lambda u: "pw", pace=0, poll=0.01, fast=0.01, tcp=lambda nd, p: False, hosts=self.fake_hosts())
        for th in threading.enumerate():
            if th.name == "fleet-open":
                th.join(10)
        self.assertIn("公用池运行中 4 卡（上限 4 卡），再开 1 卡会超（开完 5 卡）", FO.op()["error"])
        self.assertEqual(self.paths(n5), [])

    def _check_gpu_counts(self, c2):
        # 5) _pools_data 透出 avail_gpus / exhausted
        pd_full = FO._pools_data(c2, {"t": 1794000000, "pools": {
            PRIV: {"id": "p1", "hosts": [], "specs": []},
            PUB: {"id": "p2", "hosts": [], "specs": [{"specificationId": "s", "quantityAvailable": 0, "specificationAmount": 4}]},
        }})
        self.assertEqual((pd_full[PRIV]["avail_gpus"], pd_full[PRIV]["exhausted"]), (0, True))
        self.assertEqual((pd_full[PUB]["avail_gpus"], pd_full[PUB]["exhausted"]), (0, True))
        pd_never = FO._pools_data(c2, {"pools": {PRIV: {"id": "p1", "hosts": [], "specs": []}}})
        self.assertEqual((pd_never[PRIV]["avail_gpus"], pd_never[PRIV]["exhausted"]), (None, False))

        # 6) 回归（#903 预审项 2/3/4）：_job_gpus 穿透命中 cached_gpu、reconcile 写回已知 row["gpu"]（未知不写假 1）、
        #    from_detail 多 role 汇总、_pool_running_gpus 实时 unlisted_gpus 优先级高于旧缓存、_new_job 多 role 模板同源拦截
        self.assertEqual(
            FO._job_gpus({"id": "j1", "taskName": "AA", "poolName": PRIV},
                         boot_rec={"job_id": "j1"}, state_rec={"down": 1700000000}, cached_gpu=4),
            4,
        )
        self.assertIsNone(
            FO._job_gpus({"id": "j_unk", "taskName": "UNK", "poolName": PUB}, default=None),
        )
        self.assertEqual(
            FO.from_detail({"workTaskRoleVOList": [
                {"gpuTotal": 2, "imageName": "img:1", "portMap": {"22": "15001"}},
                {"gpuTotal": 2, "imageName": "img:1", "portMap": {"22": "15002"}},
            ]})["gpu"],
            4,
        )
        rec = FO.reconcile(
            c2,
            [{"id": "a1", "holder": "AA", "job": "AA", "pool": PRIV, "ssh": "u@198.51.100.1", "port": 15001}],
            [
                {"id": "j_reg4", "taskName": "AA", "poolName": PRIV, "createTime": "2026-11-05 10:00:00", "unusedTime": "1天"},
                {"id": "j_unk0", "taskName": "UNKNOWN", "poolName": PUB, "createTime": "2026-11-05 10:05:00", "unusedTime": "1天"},
            ],
            {"a1": ({"id": "j_reg4", "taskName": "AA", "poolName": PRIV}, {"gpu": 4})},
            {},
            {},
        )
        row_reg = next(x for x in rec["rows"] if x["id"] == "j_reg4")
        row_unk = next(x for x in rec["rows"] if x["id"] == "j_unk0")
        self.assertEqual(row_reg["gpu"], 4)
        self.assertNotIn("gpu", row_unk)
        # _pool_running_gpus 中实时 unlisted_gpus（3 卡）优先级高于旧本地 boot.json（1 卡）
        save_json(F.state_file("boot.json"), {"a1": {"job_id": "j_reg4", "pool": PRIV, "gpu": 1}})
        tot_live, by_live = FO._pool_running_gpus(
            [{"id": "j_reg4", "taskName": "AA", "poolName": PRIV, "runningCount": 1}],
            c2, True, unlisted_gpus={"j_reg4": 3},
        )
        self.assertEqual((tot_live, by_live["j_reg4"]), (3, 3))

    def _check_multi_role_quota(self, c2):
        # _new_job 多 role 模板：2 个 role 在 open(gpus=1) 时 compose 实际提交 2 卡；private_max=2 且已有 1 卡运行时必须直接拦截
        c_mr = dict(
            c2,
            servers=[{"id": "a1", "holder": "AA", "job": "AA", "pool": PRIV, "ssh": "u@198.51.100.1", "port": 15001}],
            private_pools=[PRIV], private_max=2, public_max=4,
        )
        clone_2r = {
            "taskName": "AA", "poolId": "p1",
            "cloneTaskRoleVOList": [
                {"taskRoleName": "r1", "allocatedQuantity": 1, "specificationId": "s", "imageName": REG + "ubuntu:aa", "runCmd": RUN,
                 "cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": "15001"}]},
                {"taskRoleName": "r2", "allocatedQuantity": 0, "specificationId": "s", "imageName": REG + "ubuntu:aa", "runCmd": RUN,
                 "cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": "15001"}]},
            ],
        }
        save_json(F.state_file("boot.json"), {"a1": {"job_id": "j_mr1", "pool": PRIV, "holder": "AA", "job": "AA", "clone": clone_2r, "ip": "192.0.2.1", "gpu": 1}})
        save_json(F.state_file("state.json"), {"a1": {"last": 1700000000, "sample": {"gpus": [{"i": 0}]}}})
        self.plat.jobs = [{"id": "j_mr1", "taskName": "AA", "poolName": PRIV, "createTime": "2026-11-05 10:00:00",
                           "runningCount": 1, "port": "15001", "image": REG + "ubuntu:aa", "gpu": 1}]
        n6 = len(self.plat.calls)
        FO.start("open", c_mr, ids=[], person="CC", pool=PRIV, gpus=1, probe=self.remote.probe,
                 ssh_fn=self.remote.ssh, forget_fn=self.remote.forget, ssh_poll=0.01,
                 password=lambda u: "pw", pace=0, poll=0.01, fast=0.01, tcp=lambda nd, p: False, hosts=self.fake_hosts())
        for th in threading.enumerate():
            if th.name == "fleet-open":
                th.join(10)
        self.assertIn("专用池运行中 1 卡（上限 2 卡），再开 2 卡会超（开完 3 卡）", FO.op()["error"])
        self.assertEqual(self.paths(n6), [])

    def test_unknown_unlisted_job_quota_enforced_across_renew_recover_open(self):
        """#903 终审 P1 回归：run_renew（停机重开）、run_recover 与 _new_job 遇到未知未登记作业时，
        按需实查 cli.roles 核实真实卡数；查得超限立即拦截，查询失败或无合法卡数时保守阻断且零提交。"""
        self.remote = Remote()
        c = self._seed_unlisted_quota()
        self._check_unlisted_restarts(c)
        self._check_unknown_gpu_count(c)
        self._check_recover_without_gpu_count(c)

    def _seed_unlisted_quota(self):
        hf = self.hf
        hf.write_text(
            f'[fleet]\nprivate_pools = ["{PRIV}"]\nprivate_max = 2\npublic_max = 2\n'
            f'platform = "{self.plat.url}"\nplatform_user = "u"\n'
            f'[[fleet.servers]]\nid = "b1"\nholder = "BB"\nssh = "root@198.51.100.27"\nport = 15002\npool = "{PUB}"\n'
            f'[[fleet.servers]]\nid = "a1"\nholder = "AA"\nssh = "root@198.51.100.29"\nport = 15001\npool = "{PRIV}"\n',
            encoding="utf-8",
        )
        c = F.conf()
        # 平台公用池已有 1 个未登记 2 卡作业（列表行不带 gpu，本地无 boot/state/platform.json 缓存），
        # 待恢复/重开的 b1 为已停 1 卡作业，public_max=2：旧实现按 1+1<=2 漏放行，新实现须实查 roles 识出 2 卡拦截
        clone_b1 = {
            "taskName": "BB", "poolId": PID[PUB], "machineAmount": 1, "envMap": {},
            "cloneStorageVolumeVOList": [{"mountPath": "/root/data1", "perm": "rw", "storagePath": "/nfs/x"}],
            "cloneTaskRoleVOList": [{"taskRoleName": "taskRole1", "allocatedQuantity": 1, "specificationId": "s",
                                     "imageName": REG + "ubuntu:bb", "runCmd": RUN,
                                     "cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": "15002"}]}],
        }
        clone_a1 = {
            "taskName": "AA", "poolId": PID[PRIV], "machineAmount": 1, "envMap": {},
            "cloneStorageVolumeVOList": [{"mountPath": "/root/data1", "perm": "rw", "storagePath": "/nfs/x"}],
            "cloneTaskRoleVOList": [{"taskRoleName": "taskRole1", "allocatedQuantity": 1, "specificationId": "s",
                                     "imageName": REG + "ubuntu:aa", "runCmd": RUN,
                                     "cloneTaskHostPortDTOList": [{"containerPort": "22", "hostPort": "15001"}]}],
        }
        save_json(F.state_file("boot.json"), {
            "b1": {"holder": "BB", "job": "BB", "pool": PUB, "clone": clone_b1},
            "a1": {"holder": "AA", "job": "AA", "pool": PRIV, "clone": clone_a1},
        })
        self.plat.jobs = [
            {"id": "jb1_stopped", "taskName": "BB", "poolName": PUB, "createTime": "2026-11-05 09:00:00",
             "runningCount": 0, "port": "15002", "image": REG + "ubuntu:bb", "gpu": 1},
            {"id": "jun_pub2", "taskName": "OTHER2", "poolName": PUB, "createTime": "2026-11-05 10:00:00",
             "runningCount": 1, "port": "15188", "image": REG + "ubuntu:bb", "gpu": 2},
            {"id": "ja1_stopped", "taskName": "AA", "poolName": PRIV, "createTime": "2026-11-05 09:00:00",
             "runningCount": 0, "port": "15001", "image": REG + "ubuntu:aa", "gpu": 1},
            {"id": "jun_priv2", "taskName": "OTHER_P2", "poolName": PRIV, "createTime": "2026-11-05 10:00:00",
             "runningCount": 1, "port": "15189", "image": REG + "ubuntu:aa", "gpu": 2},
        ]
        return c

    def _check_unlisted_restarts(self, c):
        # 1) run_renew（公用池停机重开）：实查 jun_pub2 roles=2 卡，2+1>2 拦截，零 submit
        n0 = len(self.plat.calls)
        FO.start("renew", c, ids=["b1"], probe=lambda sid: ("down", "已停"),
                 ssh_fn=self.remote.ssh, forget_fn=self.remote.forget, ssh_poll=0.01,
                 password=lambda u: "pw", pace=0, poll=0.01)
        for th in threading.enumerate():
            if th.name == "fleet-renew":
                th.join(10)
        self.assertIn("公用池已占 2 卡（全组上限 2 卡），再开 BB（1 卡）会超", FO.op()["error"])
        self.assertEqual(self.paths(n0), [])
        self.assertIn("/workManage/getWorkTaskInfo/jun_pub2", [p for p, *_ in self.plat.calls[n0:]])

        # 2) run_recover（公用池自动拉起）：实查 jun_pub2 roles=2 卡，2+1>2 拦截，零 submit
        n1 = len(self.plat.calls)
        FO.start("recover", c, ids=["b1"], probe=self.remote.probe,
                 ssh_fn=self.remote.ssh, forget_fn=self.remote.forget, ssh_poll=0.01,
                 password=lambda u: "pw", pace=0, poll=0.01, down_since=1700000000)
        for th in threading.enumerate():
            if th.name == "fleet-recover":
                th.join(10)
        self.assertIn("公用池已占 2 卡（全组上限 2 卡），再开 BB（1 卡）会超", FO.op()["error"])
        self.assertEqual(self.paths(n1), [])
        self.assertIn("/workManage/getWorkTaskInfo/jun_pub2", [p for p, *_ in self.plat.calls[n1:]])

        # 3) 专用池 private_max 在 run_renew（停机重开）与 run_recover 同样按唯一实现实查拦截
        n2 = len(self.plat.calls)
        FO.start("renew", c, ids=["a1"], probe=lambda sid: ("down", "已停"),
                 ssh_fn=self.remote.ssh, forget_fn=self.remote.forget, ssh_poll=0.01,
                 password=lambda u: "pw", pace=0, poll=0.01)
        for th in threading.enumerate():
            if th.name == "fleet-renew":
                th.join(10)
        self.assertIn("专用池已占 2 卡（上限 2 卡），再开 AA（1 卡）会超", FO.op()["error"])
        self.assertEqual(self.paths(n2), [])

        n3 = len(self.plat.calls)
        FO.start("recover", c, ids=["a1"], probe=self.remote.probe,
                 ssh_fn=self.remote.ssh, forget_fn=self.remote.forget, ssh_poll=0.01,
                 password=lambda u: "pw", pace=0, poll=0.01, down_since=1700000001)
        for th in threading.enumerate():
            if th.name == "fleet-recover":
                th.join(10)
        self.assertIn("专用池已占 2 卡（上限 2 卡），再开 AA（1 卡）会超", FO.op()["error"])
        self.assertEqual(self.paths(n3), [])

    def _check_unknown_gpu_count(self, c):
        # 4) 查询失败或 roles 未返回合法正整数 gpuTotal：run_renew / run_recover / _new_job 保守阻断新增占用
        class _FailRolesCli:
            def __init__(self, jobs_list, mode="error"):
                self._jobs = jobs_list
                self.mode = mode
                self.role_calls = []

            def jobs(self, name=""):
                return [j for j in self._jobs if not name or j.get("taskName") == name]

            def roles(self, jid):
                self.role_calls.append(jid)
                if self.mode == "error":
                    raise P.PlatformError("平台详情超时")
                return [{"id": "r-x", "ipAddress": IP[PUB], "portMap": {"22": "15188"}, "gpuTotal": None}]

        pub_jobs = [{"id": "jun_bad", "taskName": "MYSTERY", "poolName": PUB, "runningCount": 1}]
        cli_err = _FailRolesCli(pub_jobs, mode="error")
        with self.assertRaises(P.PlatformError) as cm_err:
            FO._enforce_pool_quota(cli_err, c, PUB, 1, jobs=pub_jobs, action_name="BB", suffix="；什么都没动")
        self.assertIn("无法确认 GPU 卡数", str(cm_err.exception))
        self.assertIn("MYSTERY", str(cm_err.exception))
        self.assertEqual(cli_err.role_calls, ["jun_bad"])

        # _unlisted_ports 已查过但 roles 无合法 gpuTotal：通过 probed_ids 去重不二次请求，且仍保守拦截
        cli_nogpu = _FailRolesCli(pub_jobs, mode="nogpu")
        unlisted_g: dict[str, int] = {}
        probed: set[str] = set()
        FO._unlisted_ports(cli_nogpu, c, pub_jobs, lambda: None, gpus_out=unlisted_g, probed_out=probed)
        self.assertEqual(cli_nogpu.role_calls, ["jun_bad"])
        self.assertEqual(unlisted_g, {})
        self.assertEqual(probed, {"jun_bad"})
        with self.assertRaises(P.PlatformError) as cm_nogpu:
            FO._enforce_pool_quota(cli_nogpu, c, PUB, 1, jobs=pub_jobs,
                                   unlisted_gpus=unlisted_g, probed_ids=probed, suffix="；什么都没动")
        self.assertIn("无法确认 GPU 卡数", str(cm_nogpu.exception))
        self.assertEqual(cli_nogpu.role_calls, ["jun_bad"])  # 去重生效，零重复平台请求

    def _check_recover_without_gpu_count(self, c):
        # 端到端通过 run_recover 验证 roles 缺合法 gpuTotal 时保守拦截且零 submit
        self.plat.jobs = [
            {"id": "jb1_stopped", "taskName": "BB", "poolName": PUB, "createTime": "2026-11-05 09:00:00",
             "runningCount": 0, "port": "15002", "image": REG + "ubuntu:bb", "gpu": 1},
            {"id": "jun_nogpu", "taskName": "MYSTERY", "poolName": PUB, "createTime": "2026-11-05 10:00:00",
             "runningCount": 1, "port": "15188", "image": REG + "ubuntu:bb", "gpu": None},
        ]
        n4 = len(self.plat.calls)
        FO.start("recover", c, ids=["b1"], probe=self.remote.probe,
                 ssh_fn=self.remote.ssh, forget_fn=self.remote.forget, ssh_poll=0.01,
                 password=lambda u: "pw", pace=0, poll=0.01, down_since=1700000002)
        for th in threading.enumerate():
            if th.name == "fleet-recover":
                th.join(10)
        self.assertIn("无法确认 GPU 卡数", FO.op()["error"])
        self.assertIn("MYSTERY", FO.op()["error"])
        self.assertEqual(self.paths(n4), [])


class FleetOverridesTest(_FleetPlatform, LargeTest):
    # SSH 由替身接管，清理指令实际经本地 bash 调用 sys.executable。
    REQUIRES = frozenset({"posix", "bash", "python"})

    @staticmethod
    def _run_local(cmd):
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)

    def test_swap_to_me_clears_legacy_borrow_overrides(self):
        """#171 评论 #1：换人接成自用主机时清掉同 id 遗留的 guest（含带 target）与 deadline(target=borrow)，保留其他指令；
        无其他共用 worker_home 的在用主机时，在等上新容器 ssh 后直接在自身上清理。"""
        wh = self.tmp / "wh"
        ovr = wh / "hosts" / "a" / "overrides.json"
        ovr.parent.mkdir(parents=True)
        self.hf.write_text(
            f'[[hosts]]\nid = "29"\nssh = "root@198.51.100.29"\nport = 15155\npython = "{sys.executable}"\n'
            f'worker_home = "{wh}"\nplatform_job = "ALICE"\nplatform_pool = "{PRIV}"\n'
        )
        self.sync()
        self.me()

        def write_legacy():
            ovr.write_text(json.dumps([
                {"kind": "guest", "target": "a1,b2", "keep": {"vram": 2.0, "ram": 4.0, "cpu": 1.0, "hold": True}},
                {"kind": "deadline", "target": "borrow", "at": 1900000000},
                {"kind": "pause", "target": "p2", "until": 1900000000},
            ], ensure_ascii=False))

        # 1) 经共用 worker_home 的自用主机 29 清理
        write_legacy()
        via = []

        def ssh_exec(s, cmd, input=None, timeout=60):
            if "overrides.json" in cmd:
                via.append(s["id"])
                if only_new and s["id"] == "29":
                    return 255, "", "Connection refused"
                r = self._run_local(cmd)
                return r.returncode, r.stdout, r.stderr
            return 0, "ok start 123\n", ""

        only_new = False
        rem = Remote(down=0)
        rem.ssh = ssh_exec
        op = self.renew(["a"], rem, code=None, kind="swap", person="ALICE", account="alice")
        self.assertIsNone(op["error"], op)
        self.assertEqual(via, ["29"])
        self.assertIn("已清 2 条遗留借用指令", op["steps"][-1]["note"])
        self.assertEqual([(o["kind"], o.get("target")) for o in json.loads(ovr.read_text())], [("pause", "p2")])

        # 2) 其他共用主机连不上（255）→ 等新容器 a 的 ssh 连上后直接在 a 上清理
        write_legacy()
        via.clear()
        only_new = True
        rem2 = Remote(down=0)
        rem2.ssh = ssh_exec
        self.plat.jobs[0]["taskName"] = "AA"                                   # 让旧的 a 可再次换人
        self.plat.jobs[0]["runningCount"] = 1
        op2 = self.renew(["a"], rem2, code=None, kind="swap", person="ALICE", account="alice")
        self.assertIsNone(op2["error"], op2)
        self.assertEqual(via, ["29", "a"])
        self.assertIn("已清 2 条遗留借用指令", op2["steps"][-1]["note"])
        self.assertEqual([(o["kind"], o.get("target")) for o in json.loads(ovr.read_text())], [("pause", "p2")])
        self.assertIn("worker", op["steps"][-1]["note"])

    def _seed_reused_hosts(self, H):
        hf = self.hf
        hf.write_text(
            f'[[hosts]]\nid = "29"\nssh = "root@198.51.100.29"\nport = 15155\npython = "{sys.executable}"\n'
            f'worker_home = "{H.home}"\nshared = ["{self.tmp}"]\nworker = "auto"\n'
            f'platform = "{LOCAL_URL}"\nplatform_user = "u"\nplatform_job = "ALICE"\nplatform_pool = "{PRIV}"\n\n'
            f'[fleet]\nprivate_pools = ["{PRIV}"]\npublic_max = 4\nplatform = "{LOCAL_URL}"\nplatform_user = "u"\n'
        )
        acct = self.me("alice", "ALICE")
        FO.logout()
        save_json(F.state_file("boot.json"), {
            "29": {"ip": "192.0.2.29", "pool": PRIV, "job": "ALICE"},
            "29-15161": {
                "ip": "192.0.2.29", "pool": PRIV, "job": "OLD", "job_id": "j_old_drop",
                "dropped": {"t": 1700000000, "holder": "BB", "port": 15161, "pool": PRIV, "ssh": "root@198.51.100.29"},
            },
        })
        save_json(F.state_file("auto_renew.json"), {"skip": {"29-15161": {"lease_end": 1800000000, "by": "alice"}}})
        save_json(F.state_file("platform.json"), {
            "t": 1700000100, "user": "u", "user_id": "u1",
            "running": [
                {"id": "j_reuse_borrow", "name": "ALICE-4gpu", "pool": PRIV, "created": "2026-11-06 08:00:00",
                 "left": "6d", "sid": None, "owner": "ALICE", "platform_user_id": "u1",
                 "ip": "192.0.2.29", "port": 15160, "gpu": 4},
                {"id": "j_reuse_dropped", "name": "ALICE-drop", "pool": PRIV, "created": "2026-11-06 08:05:00",
                 "left": "6d", "sid": None, "owner": "ALICE", "platform_user_id": "u1",
                 "ip": "192.0.2.29", "port": 15161, "gpu": 2},
                {"id": "j_clr_fail", "name": "ALICE-failclr", "pool": PRIV, "created": "2026-11-06 08:10:00",
                 "left": "6d", "sid": None, "owner": "ALICE", "platform_user_id": "u1",
                 "ip": "192.0.2.29", "port": 15162, "gpu": 1},
            ],
            "stopped": [], "issues": [], "changes": [],
        })
        return acct

    def test_adopt_unlisted_clears_leftover_borrow_overrides_and_state(self):
        """#890 第 2 轮熔断回归 P2：纳管复用主机 ID 时自动经 workerctl.clear_overrides 清理遗留借用指令（先同盘代办、失败回退目标机），并清本机遗留状态。"""
        from fixtures import Hosts

        # 复用已撤销的登记时，清理脚本会用 rm 删除整份旧指令。
        if reason := check_requires({"rm"}):
            self.skipTest(reason)
        if shutil.which("rm") is None:
            self.skipTest("未找到 rm 可执行程序")
        H = Hosts(self.tmp / "adopt_multi")
        self.addCleanup(H.close)
        acct = self._seed_reused_hosts(H)
        now_ts = time.time()
        self._check_shared_cleanup(H, acct, now_ts)
        self._check_target_cleanup(H, acct, now_ts)

        # 场景 C：远端清理失败或抛异常不阻断已写入 hosts.toml 的纳管结果
        res3 = FO.adopt_unlisted(
            "j_clr_fail", acct,
            forget_fn=lambda s: None,
            clear_ovr=lambda *a, **k: (False, "ssh 连不上"),
        )
        self.assertEqual(res3["id"], "29-15162")
        self.assertIn("29-15162", {h["id"] for h in C.active_hosts()})

    def _check_shared_cleanup(self, H, acct, now_ts):
        # 场景 A：29-15160 曾被借用，共享盘残留 guest + deadline(borrow) + 普通 pause
        ovr1 = H.home / "hosts" / "29-15160" / "overrides.json"
        ovr1.parent.mkdir(parents=True, exist_ok=True)
        ovr1.write_text(json.dumps([
            {"kind": "guest", "target": "p1", "keep": {"vram": 2.0}},
            {"kind": "deadline", "target": "borrow", "at": round(now_ts + 600)},
            {"kind": "pause", "target": "my-proj", "until": round(now_ts + 3600)},
        ], ensure_ascii=False))
        save_json(state_dir() / "relaunch.json", {"29-15160": {"t": 1700000000, "rc": 1}})
        O._SENT[("29-15160", "sched.json")] = {"stale": 1}
        O._CLOCK["29-15160"] = 99

        via_hosts = []

        def local_run(h, cmd):
            via_hosts.append(str(h["id"]))
            r = self._run_local(cmd)
            return r.returncode, r.stdout + r.stderr

        res1 = FO.adopt_unlisted("j_reuse_borrow", acct, forget_fn=lambda s: None, ssh_fn=local_run)
        self.assertEqual(res1["id"], "29-15160")
        self.assertEqual(via_hosts, ["29"], "应优先经同共享盘在线主机 29 代办清理，不连目标机")
        self.assertIn("已清 2 条遗留借用指令", res1["msg"])
        left1 = json.loads(ovr1.read_text())
        self.assertEqual([(o["kind"], o.get("target")) for o in left1], [("pause", "my-proj")])
        self.assertNotIn("29-15160", load_json(state_dir() / "relaunch.json", {}))
        self.assertNotIn(("29-15160", "sched.json"), O._SENT)
        self.assertNotIn("29-15160", O._CLOCK)

    def _check_target_cleanup(self, H, acct, now_ts):
        # 场景 B：29-15161 复用曾 dropped 组内机 ID；同盘主机 29 / 29-15160 均返回 255 时兜底走 target=mine_h 且整份删掉 overrides.json
        ovr2 = H.home / "hosts" / "29-15161" / "overrides.json"
        ovr2.parent.mkdir(parents=True, exist_ok=True)
        ovr2.write_text(json.dumps([
            {"kind": "guest", "target": "p1"},
            {"kind": "pause", "target": "prev-owner-proj", "until": round(now_ts + 3600)},
        ], ensure_ascii=False))
        order = []

        def fallback_run(h, cmd):
            order.append(f"ssh:{h['id']}")
            if str(h["id"]) != "29-15161":
                return 255, "Connection refused"
            r = self._run_local(cmd)
            return r.returncode, r.stdout + r.stderr

        res2 = FO.adopt_unlisted(
            "j_reuse_dropped", acct,
            forget_fn=lambda s: order.append(f"forget:{s['id']}"),
            ssh_fn=fallback_run,
        )
        self.assertEqual(res2["id"], "29-15161")
        self.assertFalse(ovr2.exists(), "复用曾 dropped 主机 ID 应整份删除前任遗留 overrides.json")
        self.assertLess(order.index("forget:29-15161"), order.index("ssh:29-15161"), "兜底连目标机前须先清理旧 host key")
        self.assertNotIn("29-15161", load_json(F.state_file("auto_renew.json"), {}).get("skip", {}))


if __name__ == "__main__":
    unittest.main()
