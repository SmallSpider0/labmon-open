"""用户快照投影的迁移基准与领域边界。"""

import ast
import inspect
import json
from copy import deepcopy

from labmon import users
from labmon.domain import user_view as view
from tests.sizes import SmallTest


EXPORTS = """
Access SELF_FLEET_KEYS SELF_BORROW_KEYS VIEW_DONE_MAX
_clean_with _norm_prog_num _clean_done_row _clean_after _barriers _clean_host_borrow _trim_done _occ_host_plan_pins
_is_other_work _sanitize_work _clean_srv _self_fleet
_host_projects _admin_private_projects _clean_sched_flag _sched_rows _collect_view_projects _pool_entries
_add_person_name _collect_occ_people _collect_host_people _collect_view_people
_joint_row _view_reg_queues
""".split()

# 由 79d7aacf 的 labmon.users 对下方合成快照生成。仅集合排序，保留字段顺序。
EXPECTED = {
    "done": '{"t1":1,"with_gpu":["自己","他人任务"]}',
    "after": '["p/a",["p","b","any"],[null,"他人任务"]]',
    "pins": '[0,1]',
    "borrow": '{"since":1,"returning":4,"by":"乙","for":["p"],"back":["对方正在使用"],"late":[]}',
    "fleet": '{"scope":"self","ops":null,"servers":[{"id":"h","holder":"甲","borrow":{"since":1,"by":"乙","returning":4},'
             '"sample":{"work":[{"kind":"job","label":"借用方任务","mb":3,"n":null,"etime":null}]}}],"mine":[{"id":"m","holder":"甲",'
             '"borrow":null,"sample":null}],"holders":[],"quota":null,"unknown":[{"id":"h","holder":null,"kind":"unknown",'
             '"label":null,"mb":null,"n":null}],"interval":null,"share":null,"names":null}',
    "projects": '["p","q","私"]',
    "private": '["私"]',
    "flag": '{"hosts":["h"],"by":{"h":1}}',
    "people": '[["丁","丙","乙","甲"],["a"]]',
    "joint": '{"project":"p","joint":"j","consumers":["h"],"root":"/合成","joint_state":"ok","pools":["池"]}',
    "queues": '[{"project":"p","joint":"j","consumers":["h","x"],"root":"/合成","joint_state":"ok","pools":["池"]}]',
}


def sample():
    borrow = {"since": 1, "by": "乙", "for": ["p", "q"], "late": [{"project": "q"}], "away": True, "back": ["进程"]}
    work = dict(kind="job", label="外单", cwd="/tmp/labmon", chain=["labmon"], owner="乙", mb=3)
    host = dict(id="h", holder="甲", borrow=dict(borrow, returning=4),
                status=dict(running=[dict(project="q", name="外单", person="丙")]))
    fleet = dict(servers=[dict(id="h", holder="甲", borrow=borrow, reserve=True, sample=dict(work=[work]))],
                 mine=[dict(id="m", holder="甲")], unknown=[dict(id="h", pid=9), dict(id="x")])
    row = dict(project="p", joint={"id": "j"}, consumers=["h", "x"], hosts=["x"], root="/合成")
    return dict(hosts=[host], fleet=fleet, accounts=[dict(name="a", person="甲")],
                done=[dict(t1=i, with_gpu=["自己", "外单"]) for i in range(21)],
                after=["p/a", ("p", "b", "any"), ["q", "c"], "q/d"],
                plan=[dict(st="plan", t0=5, t1=8, g=[0, 1]), dict(st="plan", t0=7, t1=9)],
                regs=[dict(host="h", queues=[row])], views={"j": dict(joint="j", joint_state="ok", pools=["池"])},
                flag=dict(hosts=["h", "x"], by={"h": 1, "x": 2}), occ={"x": [dict(p="私", person=" 丁 ")]})


def project(snap, acc):
    host = snap["hosts"][0]
    rows = view._trim_done(snap["done"])
    queues = snap["regs"][0]["queues"]
    return dict(done=view._clean_done_row(rows[0], {"自己"}), after=view._clean_after(snap["after"], acc.projects),
                pins=sorted(view._occ_host_plan_pins(snap["plan"], 4, now=1)),
                borrow=view._clean_host_borrow(host["borrow"], acc.projects),
                fleet=view._self_fleet(snap["fleet"], "甲", snap, acc),
                projects=sorted(view._collect_view_projects(snap, acc.projects)),
                private=sorted(view._admin_private_projects(snap, acc.projects, acc.hosts)),
                flag=view._clean_sched_flag(snap["flag"], acc.hosts),
                people=list(map(sorted, view._collect_view_people(snap))),
                joint=view._joint_row(queues[0], snap["views"], acc.hosts),
                queues=view._view_reg_queues(queues, acc.projects, snap["views"]))


def packed(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


class UserViewBoundaryTest(SmallTest):
    def test_exports(self):
        self.assertEqual(len(set(EXPORTS)), 28)
        for name in EXPORTS:
            with self.subTest(name=name):
                self.assertIs(getattr(users, name), getattr(view, name))

    def test_imports(self):
        tree = ast.parse(inspect.getsource(view))
        allowed = {"__future__": {"annotations"}, "typing": {"Mapping", "Any"},
                   "dataclasses": {"dataclass", "field"}}
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                self.assertIn(node, tree.body)
                for alias in node.names:
                    if isinstance(node, ast.Import):
                        self.assertIn(alias.name, {"heapq", "math"})
                    else:
                        self.assertEqual(node.level, 0)
                        self.assertIn(alias.name, allowed[node.module])

    def test_no_implicit_clock_io_random_or_environment(self):
        # 限定调用入口，同时拦截动态导入和间接调用。
        functions = set(EXPORTS) | set("all any bool dict enumerate field float int isinstance len list "
                                       "next range round set sorted str sum type".split())
        methods = set("add append get is_integer isfinite items nsmallest pop split startswith strip update values".split())
        for node in ast.walk(ast.parse(inspect.getsource(view))):
            if isinstance(node, ast.Call):
                with self.subTest(line=node.lineno):
                    if isinstance(node.func, ast.Name):
                        self.assertIn(node.func.id, functions)
                    else:
                        self.assertIsInstance(node.func, ast.Attribute)
                        self.assertIn(node.func.attr, methods)

    def test_no_module_cache(self):
        for name, value in vars(view).items():
            if not name.startswith("__"):
                self.assertNotIsInstance(value, (dict, list, set), name)

    def test_hidden_is_per_instance(self):
        a = users.Access(set(), set(), set())
        b = view.Access(set(), set(), set())
        a.hidden.add("x")
        self.assertEqual(b.hidden, set())

    def test_original_bytes_and_inputs(self):
        snap = sample()
        acc = view.Access({"p"}, {"h"}, {"h"})
        before = deepcopy((snap, acc))
        result = project(snap, acc)
        self.assertEqual((snap, acc), before)
        self.assertEqual(result.keys(), EXPECTED.keys())
        for key, expected in EXPECTED.items():
            with self.subTest(key=key):
                self.assertEqual(packed(result[key]), expected.encode())


class UserViewTest(SmallTest):
    def test_task_names_and_dependencies(self):
        names = ["甲", "乙", None, "GPU 保活", "甲", "丙", "外部（进程）", "labmon 之外任务"]
        self.assertEqual(view._clean_with(names, {"甲"}), ["甲", "他人任务", "GPU 保活", "外部（进程）", "labmon 之外任务"])
        self.assertEqual(view._clean_with(None, set()), [])
        after = [["p", "a", "any"], ("p", "a", "any"), "p/b", "c", ["q", "d"], [], None]
        self.assertEqual(view._clean_after(after, {"p"}), [["p", "a", "any"], "p/b", [None, "他人任务"]])
        self.assertEqual(view._clean_after(None, set()), [])
        self.assertIs(type(view._norm_prog_num(2.0)), int)
        self.assertEqual(view._norm_prog_num(1.123456), 1.1235)
        barrier = dict(project="p", name="a", pos=dict(barrier=True))
        self.assertIs(view._barriers([barrier, dict(pos={})])[("p", "a")], barrier)

    def test_done_copy_and_limit(self):
        row = dict(meta={})
        self.assertIs(view._clean_done_row(row, set()), row)
        row.update(with_host=["乙"])
        clean = view._clean_done_row(row, set())
        self.assertIsNot(clean, row)
        self.assertIs(clean["meta"], row["meta"])
        self.assertEqual(clean["with_host"], ["他人任务"])
        self.assertEqual(row["with_host"], ["乙"])
        for n in (0, 19, 20, 21):
            rows = [dict(t1=i) for i in range(n)]
            trimmed = view._trim_done(rows)
            self.assertIsNot(trimmed, rows)
            self.assertEqual(trimmed, rows[-20:])
        rows = [dict(t1=2, name="a"), {}, dict(t1=2, name="b")] + [dict(t1=i) for i in range(3, 21)]
        before = deepcopy(rows)
        trimmed = view._trim_done(rows)
        self.assertEqual(rows, before)
        self.assertEqual(trimmed, [rows[0], *rows[2:]])
        self.assertIs(trimmed[0], rows[0])

    def test_plan_slots(self):
        pins = view._occ_host_plan_pins
        rows = [dict(st="plan", g=[i], t0=20-i, t1=30) for i in range(10)]
        self.assertEqual(pins(rows, 10), set(range(2, 10)))
        self.assertEqual(pins(rows, 10, max_pins=2), {8, 9})
        rows = [dict(st="plan", t0=10, t1=20, g=[0, 1], p="p", n="a"),
                dict(st="plan", t0=11, t1=20, g=[1]), dict(st="plan", t0=12, t1=20)]
        self.assertEqual(pins(rows, 10, now=None), {0, 2})
        self.assertEqual(pins(rows, 11), set())
        self.assertEqual(pins(rows, 10, pin_plans={("p", "a")}), set())
        self.assertEqual(pins(rows, 10, now=20), set())
        for bad in (True, float("nan"), float("inf")):
            for key in ("t0", "t1"):
                self.assertEqual(pins([{**rows[0], key: bad}], 0), set())
        self.assertEqual(pins([dict(st="plan", t0=2, t1=2)], 0), set())

    def test_fleet_scope_and_return(self):
        snap = sample()
        acc = view.Access({"p"}, set(), set())
        fleet = snap["fleet"]
        for data, person in ((fleet, None), (None, "甲"), ({}, "甲"), (dict(fleet, error=True), "甲"), (fleet, "乙")):
            self.assertIsNone(view._self_fleet(data, person, snap, acc))
        fleet["servers"].append(dict(holder="乙", id="x"))
        fleet["mine"].append(dict(holder="乙", id="y"))
        srv = fleet["servers"][0]
        srv["borrow"]["returned"] = 5
        result = view._self_fleet(fleet, "甲", snap, acc)
        self.assertEqual([r["id"] for r in result["servers"]], ["h"])
        self.assertEqual([r["id"] for r in result["mine"]], ["m"])
        self.assertNotIn("returning", result["servers"][0]["borrow"])
        self.assertIs(result["servers"][0]["sample"], srv["sample"])
        self.assertIs(result["unknown"][0], fleet["unknown"][0])

    def test_work_and_borrow(self):
        snap = sample()
        borrow = snap["hosts"][0]["borrow"]
        admin = view._clean_host_borrow(borrow, set(), admin=True)
        self.assertEqual(admin, borrow)
        self.assertIsNot(admin, borrow)
        self.assertIs(admin["back"], borrow["back"])
        self.assertNotIn("for", view._clean_host_borrow(borrow, set()))
        keep = dict(kind="keepalive", owner="乙")
        other = dict(kind="job", label="外单", pid=2, mb=5)
        mine = dict(kind="job", label="本人", owner="甲")
        work = [keep, other, mine]
        srv = dict(id="h", mine=True, work=work, sample=dict(work=work))
        before = deepcopy(srv)
        out = view._clean_srv(srv, "甲", snap, view.Access({"p"}, set(), set()))
        self.assertEqual(srv, before)
        self.assertEqual(out["work"][1], dict(kind="job", label="他人任务", mb=5))
        self.assertIs(out["sample"]["work"][0], keep)
        self.assertIs(out["sample"]["work"][2], mine)
        self.assertNotIn("pid", out["sample"]["work"][1])
        for w in ({}, dict(mine, chain=["labmon"]), dict(mine, cwd="/tmp/labmon/a")):
            self.assertTrue(view._is_other_work(w, "甲", True, set()))
        self.assertFalse(view._is_other_work(keep, "甲", True, set()))


    def test_visible_projects(self):
        keys = {"running", "external", "waiting", "queues", "todo", "voided", "gpu_procs"}
        status = {k: [dict(project=k)] for k in keys}
        status.update(share=[dict(project="私")], plan=dict(lanes=[dict(project="车道")]))
        host = dict(id="h", done=[dict(project="完成")], status=status, borrow={"for": ["借"], "late": [dict(project="迟")]})
        self.assertEqual(view._host_projects(host), keys | {"完成", "车道"})
        snap = dict(hosts=[host, dict(id="x", done=[dict(project=k) for k in ("私", "完成", "本人")])],
                    occ={"x": [dict(p="预测", pool_plan=True), dict(p="占用")]},
                    regs=[dict(host="x", queues=[dict(project="登记")])])
        self.assertEqual(view._admin_private_projects(snap, {"本人"}, {"h"}), {"私", "占用", "登记"})
        out = dict(hosts=[host], regs=snap["regs"], sched=dict(projects=[dict(id="调度")]),
                   pool=dict(pools=[dict(queue=dict(items=[dict(project="池")]))]))
        base = {"本人"}
        self.assertEqual(view._collect_view_projects(out, base, raw_occ={"h": [dict(p="历史")]}),
                         keys | {"完成", "车道", "借", "迟", "登记", "调度", "池", "本人", "历史"})
        self.assertEqual(base, {"本人"})

    def test_schedule(self):
        flag = sample()["flag"]
        self.assertIsNone(view._clean_sched_flag(flag, set()))
        projects = [dict(queued=2), {}]
        base = dict(unique_queued=9)
        result = view._sched_rows(base, projects)
        self.assertEqual(result["unique_queued"], 2)
        self.assertIs(result["projects"], projects)
        self.assertEqual(base["unique_queued"], 9)
        self.assertNotIn("unique_queued", view._sched_rows({}, projects))
        pools = {k: dict(host_id=k, hosts=hosts) for k, hosts in (("z", ["h"]), ("x", []), ("a", ["h"]))}
        self.assertEqual(view._pool_entries(pools), ["a", "z"])

    def test_visible_people_and_accounts(self):
        out = sample()
        out.update(disk=dict(by_person=[dict(name=" 戊 "), dict(name="公共")]),
                   pool=dict(pools=[dict(members=["b"], user_stats=[dict(name="己", user="c")],
                                         queue=dict(items=[dict(person="庚", pos=dict(behind_person="辛"))]))]),
                   colab_pools=[dict(owner="d", member_weights={"e": 1})],
                   raw_occ={"h": [dict(person="不可见")]})
        before = deepcopy(out)
        expected = set("甲乙丙丁戊己庚辛"), set("abcde")
        self.assertEqual(view._collect_view_people(out), expected)
        self.assertEqual(view._collect_view_people({}), (set(), set()))
        self.assertEqual(view._collect_view_people(out), expected)
        self.assertEqual(out, before)
        target = {"已有"}
        for name in (None, " ", "公共", "其他成员", "他人", "其他/已退池", "*"):
            view._add_person_name(target, name)
        self.assertEqual(target, {"已有"})
        view._collect_occ_people(out["occ"], target)
        view._collect_host_people(out["hosts"], target)
        self.assertEqual(target, {"已有", "甲", "乙", "丙", "丁"})

    def test_joint_revocation(self):
        plain = dict(project="p")
        self.assertIs(view._joint_row(plain, {}), plain)
        row = dict(project="p", joint="j", root="/合成", queue="q", jobs=[1], read_via="h", where="x",
                   consumers=["h", "x"], consumer_spans={"h": [1], "x": [2]}, no_consumer_confirmed=True)
        before = deepcopy(row)
        views = sample()["views"]
        full = view._joint_row(row, views)
        self.assertIs(full["consumers"], row["consumers"])
        self.assertNotIn("no_consumer_confirmed", full)
        for hosts in (set(), {"h"}):
            part = view._joint_row(row, views, hosts)
            self.assertEqual(set(part["consumers"]), hosts)
            self.assertEqual(set(part["consumer_spans"]), hosts)
            self.assertEqual("read_via" in part, bool(hosts))
        blocked = view._joint_row(row, {"j": dict(joint_state="blocked")})
        self.assertEqual(blocked["consumers"], [])
        self.assertEqual(blocked["consumer_spans"], {})
        revoked = view._joint_row(row, {})
        self.assertEqual(revoked["joint_state"], "blocked")
        self.assertFalse({"root", "queue", "jobs", "read_via", "where"} & revoked.keys())
        self.assertEqual(row, before)
        self.assertIsNone(view._view_reg_queues(None, None, views))
        self.assertEqual(view._view_reg_queues([plain, row, dict(row, joint={"id": "j"})], None, {}), [plain])
        self.assertEqual(view._view_reg_queues([plain, row], set(), views), [])
