"""纯领域计算与迁移前合成快照的差分。"""

import hashlib
import json
from copy import deepcopy
from types import ModuleType

from labmon import collect
from labmon.domain import host_access as access, project_view as view
from labmon.worker.pure import clean_dep_pairs
from tests.sizes import SmallTest


def packed(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


def sample():
    return dict(id="p", generated=200, title="合成", spans=[[1, 2], [5, 200]], no_work_since=200,
                groups=[dict(id="g")], lanes=[dict(id="a")], history=[1], jobs=[
                    dict(id="d", status="done", lane="a", end_ts=99, cmd="省略"),
                    dict(id="x", status="done", end_ts=99),
                    dict(id="b", status="done", start_ts=100, group="g"),
                    dict(id="c", status="done", log_mtime=100),
                    dict(id="e", status="done", end_ts=100, group="g"),
                    dict(id="r", status="running", lane="a", wait=[["p", "d"]]),
                    dict(id="q", status="queued", hold=True, deps=[["z", "x"], None, []])])


class ProjectViewTest(SmallTest):
    def test_original_json_bytes(self):
        # 迁移前 collect 对空快照和合成快照的紧凑 JSON 摘要，保留字段顺序。
        for snap, expected in [
            ({}, ("87f58dbe3a11de926bad7a7095e1dea2d642034f244e0a8329e65d1e4749afbf",
                  "3cef7db511145599882ae683e05dc0d2d3ef41edc7a137369795c005b60e3dc0",
                  "933b044f85acdba8051077a47a574ba495f6092d60954a7218fd4357d16c2d88")),
            (sample(), ("ab821c398b0c0c054b17c387589722572ddb3e8be1e2cd989848c41c956d3647",
                        "a58160feb6b13599fe2de8c0e122f8d01faec1d00ab8ad551b9eeb0fc7cb5b42",
                        "53adc1b61cbbe064baac97b2fba6b636eb3f7caa16a44a2c5c555e5d55fa48a3")),
        ]:
            before = packed(snap)
            jobs = snap.get("jobs", [])
            actual = (view.project_job_counts(jobs), view.project_parts(snap),
                      view.project_lite_projection(snap, dep_pairs=clean_dep_pairs, window_s=100))
            wrapped = (collect.project_job_counts(jobs), collect._project_parts(snap),
                       collect.project_lite_projection(snap, window_s=100))
            self.assertEqual(packed(actual), packed(wrapped))
            self.assertEqual(tuple(hashlib.sha256(packed(x)).hexdigest() for x in actual), expected)
            self.assertEqual(packed(snap), before)

    def test_window_and_counts(self):
        lite = view.project_lite_projection(sample(), dep_pairs=clean_dep_pairs, window_s=100)
        self.assertEqual([j["id"] for j in lite["jobs"]], list("dbcerq"))
        self.assertEqual(lite["jobs"][0], dict(id="d", lane="a", status="done", end_ts=99, dep_ref=True))
        self.assertEqual(lite["groups"][0]["fin_ts"], 100)
        self.assertEqual(lite["lite_meta"]["kpi_jobs"]["total"], 6)
        self.assertEqual(lite["lite_meta"]["lane_job_counts"]["a"], dict(total=2, done=1, active=1))
        self.assertEqual(view.project_job_counts([dict(status=s) for s in ("failed", "unknown", "other")]),
                         dict(total=3, done=0, failed=1, running=0, queued=0, unknown=1))

    def test_revision_bytes_and_reuse(self):
        self.assertEqual(view.project_revisions({}, digest=collect._project_hash)[1], "88de03405e34513f")
        base = sample()
        self.assertIsNone(collect.project_revisions(base))
        self.assertEqual(base["content_rev"], "a72a86eb0d99a381")
        self.assertEqual(packed(base["revisions"]), packed(dict(jobs="ec5251c7828ad6bd", summary="6057e36e1d9b12a8",
                                                               timeline="0285ebafcf1a139c", resources="3b3ad28b7ff22540")))
        original = packed(base)
        for change, scope, expected, hashes in [
            (dict(generated=201, spans=[[1, 2], [5, 201]], no_work_since=201), (), "a72a86eb0d99a381", 1),
            (dict(announcements=["通知"]), (), "d785cff499bd417d", 1),
            (dict(announcements_all=[]), (), "c9c6795d25ccef86", 1),
            ({}, ("read",), "1e07d49306befd08", 1),
            (dict(history=[2]), (), "570d4b6c09784b7c", 2),
        ]:
            calls = []

            def digest(data):
                calls.append(data)
                return collect._project_hash(data)

            snap = dict(base, **change)
            before = packed(snap)
            rev, total = view.project_revisions(snap, digest=digest, base=base, scope=scope)
            self.assertEqual(packed(snap), before)
            self.assertEqual(len(calls), hashes)
            self.assertEqual(total, expected)
            self.assertEqual([k for k in rev if rev[k] != base["revisions"][k]], ["resources"] if hashes == 2 else [])
            collect.project_revisions(snap, base=base, scope=scope)
            self.assertEqual(packed(snap), packed(dict(base, **change, revisions=rev, content_rev=total)))
            self.assertEqual(packed(base), original)

    def test_large_jobs_hashed_once(self):
        jobs = [dict(id=str(i), status="queued") for i in range(5000)]
        calls = []

        def digest(data):
            calls.append(data)
            return collect._project_hash(data)

        snap = dict(jobs=jobs)
        rev, total = view.project_revisions(snap, digest=digest)
        self.assertEqual(sum(len(data) == 2 and data[1].get("jobs") is jobs for data in calls), 1)
        calls.clear()
        view.project_revisions(snap, digest=digest, base=dict(snap, revisions=rev, content_rev=total))
        self.assertEqual(len(calls), 1)


class HostAccessTest(SmallTest):
    def test_scope_and_registration(self):
        accounts = {"u": dict(name="U"), "v": dict(name="v"), "a": dict(role="admin")}
        owners = {"p": "u", "q": "V", "r": "a", "old": None, "private": "x"}
        for source, facts, expected in [
            ("ephemeral", dict(bound={"q", "p"}), {"q", "p"}),
            ("ephemeral", dict(bound=set()), set()),
            ("member", dict(personal=True, owner="u", users=["v"]), {"p"}),
            ("member", dict(personal=True), set()),
            ("hosts", dict(personal=True, owner="u"), {"p"}),
            ("hosts", dict(personal=True, owner="u", users=["v"]), {"p", "q"}),
            ("hosts", dict(personal=True, owner="u", users=["a"]), {"p", "r", "old"}),
            ("hosts", dict(public=True, users=["*"], admins=["a"]), None),
            ("hosts", dict(public=True, users=["u"]), None),
            ("hosts", dict(public=True, users=["v"], admins=["a"]), {"q", "r", "old"}),
            ("hosts", dict(public=True, admins=[]), set()),
            ("hosts", {}, None),
            ("guest", {}, None),
        ]:
            before = deepcopy(facts)
            scope = access.host_project_scope(source, **facts)
            actual = scope.projects
            if scope.accounts is not None:
                selected = {u: accounts[u] for u in scope.accounts}
                actual = access.projects_for_accounts(selected, owners.items())
            self.assertEqual(actual, expected, (source, facts))
            self.assertEqual(scope, access.host_project_scope(source, **facts))
            self.assertEqual(facts, before)
        self.assertEqual(access.projects_for_accounts(accounts, owners.items(), unowned=False), {"p", "q", "r"})

    def test_priority_owner(self):
        for source, personal, shared, owner, expected in [
            ("hosts", True, True, "u", "u"), ("hosts", True, True, None, None),
            ("hosts", True, False, "u", None), ("member", True, True, "u", None),
            ("hosts", False, True, "u", None), ("guest", False, False, None, None),
        ]:
            self.assertEqual(access.priority_owner(source, personal=personal, shared=shared, owner=owner), expected)

    def test_no_board_imports_or_mutable_caches(self):
        for module in (access, view):
            for name, obj in vars(module).items():
                if name.startswith("__"):
                    continue
                self.assertNotIsInstance(obj, (dict, set, list))
                origin = obj.__name__ if isinstance(obj, ModuleType) else getattr(obj, "__module__", "")
                if origin.startswith("labmon."):
                    self.assertTrue(origin.startswith("labmon.domain."), name)
