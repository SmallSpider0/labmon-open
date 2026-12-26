"""组内服务器的开机参数：人 × 池 × 规格 × 端口（见 docs/fleet.md「人员、端口与模板作业」「关机、开机、换人与换节点」）。

- 人：一份名单 people.json，每人一份设置（镜像、启动命令、备注），提交时就用它，没有别的优先级。
  占着服务器的人第一次读到他现有作业的克隆配置时自动记进名单（只记一次，之后照名单）；新的人按「新的人默认」（defaults.json，
  没存过就取各台作业里最常见的镜像与启动命令）预填，存下来就是这人的设置。名单外的名字不列，要用就在页面上加。占着服务器的人不能删。
- 名字与作业名分开：作业名缺省就是名字，同名作业已在跑（比如自己已有 ALICE）就加后缀 ALICE-2，记进 [[fleet.servers]] 的 job。
- 池：模板作业 = boot.json 里这个池最近一份克隆配置（换人、换节点时先用这台自己的；关机删了登记的那台的开机参数也留着当模板，#632），给出 poolId、规格、挂载卷、启动命令与环境变量。
  与平台核对时顺带读回资源池、规格（空卡、能否排队）、存储卷与镜像，存进 pools.json，供页面预览与提交前核对。
- 端口：换人沿用原来那台的端口；开新的在 [fleet] port_range（缺省 15151–15199，须在平台规定的 10000–20000 内）里
  挑最小的空闲端口：这个池的节点上，登记的服务器、自用主机、平台上运行中的作业都没占，本机连过去也被拒（别的账号的容器也避开）。

提交前逐项核对（check）：作业名、端口、规格属于这个池且有空卡、挂载卷属于账号、镜像在仓库里。
平台返回的字段是照平台前端代码推的：认得出格式而查不到的算不合法（不提交），格式认不出的只提示“没核对上”。
"""
from __future__ import annotations

import copy
import os
import re
from collections import Counter
import socket
import time
from typing import TYPE_CHECKING, Callable, Iterable, Sequence, TypedDict, cast, overload

from . import caps as CAP
from . import fleet as F
from . import i18n
from . import platform as P
from .config import active_hosts, all_hosts, fleet_host_id, fleet_server_for_host, fmt_dur, fmt_time, parse_time
from .records import log_events
from .state import load_json, save_json, snapshot
from .users import people_of, person_of
from .worker.pure import admission_info, allocated_cards, unacct_busy_cards

PORT_RANGE = (15151, 15199)
GPU_MAX = 64
_JOB_SEPS = ("-", "_", "~")
OPEN_POOL_ONLY = "开机只选资源池开新的：关了机的服务器已从清单删掉（#632）"


# ---------- 人 ----------
if TYPE_CHECKING:
    _Probe = Callable[[str, int], bool]
    _Endpoints = Iterable[tuple[str, str | int]]

    class _Quota(TypedDict):
        private: int
        public: int
        private_servers: int
        public_servers: int
        private_stopped: int
        public_stopped: int
        private_max: int | None
        public_max: int | None
        private_pools: list[str]
        by_id: dict[str, int]
        active_job_ids: set[str]


def image_of(e: dict) -> str | None:
    c = e.get("clone") or {}
    return ((c.get("cloneTaskRoleVOList") or [{}])[0]).get("imageName") or e.get("image")


def worker_probe_state(e: dict | None, *, borrowed: bool = False, maintenance: bool = False, grab: bool = False,
                       lang: str = "zh-CN") -> tuple[str | None, list[dict]]:
    """自用主机与借用中组内服务器的平台操作口径状态与负载列表（fleetboot.mine、fleetview.view 与 fleetops._probe_mine 共用）：
    worker 的任务在跑（含只用 CPU 的）算 job、只有保活（含 p.ka）算 keepalive、没状态是 None。
    labmon 之外的非保活 GPU 进程：自用主机一律算 unknown；借用中组内服务器（borrowed=True）按容器内找不找得到 pid 区分——
    有 pid（原持有人在容器内跑实验）算 job（与 fleet.from_worker 一致），仅 pid 为空（容器内找不到）时算 unknown（#332）。"""
    e = e or {}
    st, hl = e.get("status") or {}, e.get("health") or {}
    procs = st.get("gpu_procs") or []

    def _kind(p: dict) -> str | None:
        if p.get("ka") or p.get("owner") == "keepalive":
            return "keepalive"
        if p.get("owner") == "job":
            return "job"
        if p.get("owner") == "other":
            return "job" if borrowed and p.get("pid") is not None else "unknown"
        return p.get("owner")

    kinds = {_kind(p) for p in procs}
    # 维护可忽略纯占位，但必须能排除查询失败、未知进程和宿主机不可见占卡。
    info = st.get("info") or {}
    query_failed = st.get("gpu_procs_ok") is not True or info.get("gpus_stale")
    if grab and (query_failed or not F.worker_fresh(e) or not info.get("gpus")
                 or any(g.get("unacct_kind") == "unavailable" for g in info["gpus"])):
        return None, []
    if (maintenance or grab) and (query_failed or unacct_busy_cards(st) or kinds - {"keepalive", "job"}):
        kinds.add("unknown")
    running = [j for j in st.get("running") or [] if not (maintenance and j.get("hold") is True and not j.get("gpus"))]
    state = ("down" if hl.get("state") == "down" else "job" if "job" in kinds or running
             else "unknown" if "unknown" in kinds else "keepalive" if "keepalive" in kinds else "idle" if st else None)
    work = [{"kind": "job", "label": j.get("name"), "mb": None} for j in running]
    for p in procs:
        if p.get("owner") == "other" and not p.get("ka"):
            k = _kind(p)
            label = p.get("comm") or (
                i18n.t("fleet.probe_host_pid", lang, hpid=p.get("hpid"))
                if borrowed and k == "unknown" and p.get("hpid") is not None
                else i18n.t("fleet.probe_outside", lang)
            )
            work.append({"kind": k, "label": label, "mb": p.get("mb")})
    return state, work


def mine(cfg: dict | None, hosts: Sequence[dict] = ()) -> list[dict]:
    """自用主机（主机清单写了 platform_job、platform_pool 的）当成组内的一台：换人、关机、续租、配额与组内页列表里的一行都用它。
    holder 是这台自用主机的人员归属（fleet.host_holder），job 是平台作业名；known_hosts 是拉起 worker 的 ssh 用的那份（forget 删旧密钥、fleet._ssh_cmd 等 ssh 时记新密钥都用它，#109）。
    hosts：工作台快照里的主机，给了就带上状态。两种口径分开：
    - state、work 给平台操作（fleetops._probe_mine → _need_ack）与页面的红框、勾选（经 worker_probe_state）：worker 的任务在跑（含只用 CPU 的）算 job、
      labmon 之外的 GPU 进程算 unknown（与组内服务器同口径：勾「已说好」才续租、关机、换人）、只有保活算 keepalive、没状态是 None（没探到）。
    - sample：与探针的 analyze 同形的样本（fleet.from_worker：使用记录、组内页的卡片与抽屉都读它），只在本机在内网、worker 状态新鲜且没掉线时有。
    - lw：本地盘开机以来的新写入（fleet.local_writes，overview._annotate 算好放在快照的主机上；续租、关机、换人的确认看它，#149）。
    其余字段与 fleetview.view 的 servers 同名（last、error、down、since、started、public），组内页抽屉同一套模板（#58）。"""
    snap = {e["id"]: e for e in hosts}
    priv = (cfg or {}).get("private_pools") or []
    out = []
    for h in active_hosts():
        if CAP.host_caps(h).source == "member" or not (h.get("platform_job") and h.get("platform_pool") and h.get("ssh")):
            continue
        e = snap.get(h["id"]) or {}
        st, hl = e.get("status") or {}, e.get("health") or {}
        state, work = worker_probe_state(e)
        fresh = F.worker_fresh(e)
        error = None if fresh or state == "down" or not e else "本机不在内网" if e.get("lan_off") \
            else e.get("error") or e.get("status_error") or (f"worker 已停（{e['stopped']}）" if e.get("stopped") else
                                                              f"worker 状态 {fmt_dur(e['age'])} 没更新" if e.get("age") is not None else "worker 没有状态")
        name = F.host_holder(h, cfg)
        out.append({"id": h["id"], "holder": name, "job": str(h["platform_job"]), "label": h.get("label", h["id"]), "pool": h["platform_pool"],
                    "public": h["platform_pool"] not in priv, "ssh": h["ssh"], "port": int(h["port"]), "mine": True,
                    "known_hosts": h.get("known_hosts") or os.path.expanduser("~/.ssh/known_hosts"),
                    "state": state, "lease_end": e.get("lease_end"),
                    **({"platform_fault": e["platform_fault"]} if e.get("platform_fault") else {}),
                    "work": work,
                    "last": st.get("t"), "error": error, "down": hl.get("why") or "连不上" if state == "down" else None,
                    "since": hl.get("since") if state == "down" else None, "started": (st.get("info") or {}).get("started"),
                    "sample": F.from_worker(st, cfg, name) if fresh else None, "lw": e.get("lw")})
    return out


def _active_gpu_people(st: dict, cfg: dict | None) -> list[str]:
    """从 worker 状态中提取此刻正在占用 GPU 的 labmon 任务所属组内人员名（去重排序）。
    优先直接读取 worker gpu_owners() 写在每条 gpu_procs 上的 project 字段（避免跨项目同名任务冲突，
    同时覆盖 external 任务）；缺少 project 时回退按任务名反查。逐进程不可见的卡按在跑任务绑定补齐。"""
    gp = st.get("gpu_procs") or []
    cards = admission_info(st.get("info") or {}, st.get("gpu_procs_ok")).get("gpus") or ()
    unseen = {g["uuid"] for g in cards if g.get("unacct_kind") == "unknown" and g.get("uuid")}
    pids: set[str] = set()
    runs_by_name: dict[str, set[str]] = {}
    for bucket in ("running", "external"):
        for j in st.get(bucket) or []:
            if isinstance(j, dict) and j.get("name") and j.get("project"):
                runs_by_name.setdefault(str(j["name"]), set()).add(str(j["project"]))
                if unseen and not unseen.isdisjoint(allocated_cards(j, ())):
                    pids.add(str(j["project"]))
    for p in gp:
        if not isinstance(p, dict) or p.get("owner") != "job":
            continue
        pid = p.get("project")
        if pid:
            pids.add(str(pid))
            continue
        jname = p.get("job")
        if isinstance(jname, str) and jname:
            matched = runs_by_name.get(jname)
            if matched:
                pids.update(matched)
            elif "/" in jname:
                pids.add(jname.split("/", 1)[0])
    if not pids:
        return []
    people_map = F.project_people(sorted(pids), cfg)
    return sorted({str(person) for person in people_map.values() if person})


def public_fixed(cfg: dict | None, hosts: Sequence[dict] = (), *, skip_ids: set[str] | None = None) -> list[dict]:
    """除 SCM 自用主机与组内服务器外，基于 host_caps(h) 判定应纳入组内「使用记录」的公共固定机（SSH / Agent / 外租公共机，#716）：
    严格限定 tenancy == "public" 且 supports(caps, "fleet_usage")，个人私有/个人共享机与临时实例一律不进入。
    holder 为 None（不经 legacy_person 误归管理员）；此刻在跑 GPU 实验的组内人员写入 by，供 fleet._hour 记入按人统计。"""
    snap = {e["id"]: e for e in hosts}
    fleet_srvs = (cfg or {}).get("servers") or []
    fleet_ids = {s["id"] for s in fleet_srvs}
    skip = set(skip_ids) if skip_ids is not None else {x["id"] for x in mine(cfg, hosts)}
    out: list[dict] = []
    for h in active_hosts():
        hid = str(h["id"])
        if hid in skip or hid in fleet_ids or fleet_server_for_host(h, servers=fleet_srvs) is not None:
            continue
        c = CAP.host_caps(h)
        if c.tenancy != "public" or not CAP.supports(c, "fleet_usage")[0]:
            continue
        e = snap.get(hid) or {}
        st = e.get("status") or {}
        state, work = worker_probe_state(e)
        fresh = F.worker_fresh(e)
        sample = F.from_worker(st, cfg, None) if fresh else None
        by = _active_gpu_people(st, cfg) if (sample and sample.get("state") == "job") else []
        out.append({"id": hid, "holder": None, "label": h.get("label", hid), "public_fixed": True,
                    "state": state, "work": work, "sample": sample, "by": by})
    return out


def usage_hosts(cfg: dict | None, hosts: Sequence[dict] = ()) -> list[dict]:
    """全部应经 fleet.record_mine 记入组内使用记录的 [[hosts]] 主机：SCM 自用主机 + 公共固定机（#716）。"""
    mine_rows = mine(cfg, hosts)
    return mine_rows + public_fixed(cfg, hosts, skip_ids={x["id"] for x in mine_rows})


def slots(cfg: dict | None) -> list[dict]:
    """能换人、关机的服务器：组内服务器（关了机的已从清单删掉，#632）加自用主机。"""
    return list((cfg or {}).get("servers") or []) + mine(cfg)


def run_cmd_of(e: dict) -> str | None:
    return ((e.get("clone") or {}).get("cloneTaskRoleVOList") or [{}])[0].get("runCmd")


def _from_jobs() -> dict:
    """各人现有作业的镜像与启动命令：{使用人: {"image", "run_cmd"}}，同一人取最近的一份；没有克隆配置的不算。"""
    out = {}
    for _, e in sorted(load_json(F.state_file("boot.json"), {}).items(), key=lambda kv: kv[1].get("t", 0)):
        if e.get("holder") and e.get("clone") and not e.get("dropped"):
            out[e["holder"]] = {"image": image_of(e), "run_cmd": run_cmd_of(e)}
    return out


def defaults() -> dict:
    """新的人默认的镜像与启动命令：页面上存过的（defaults.json），否则取各台作业里最常见的。"""
    d = load_json(F.state_file("defaults.json"), {})
    if d.get("image"):
        return {"image": d["image"], "run_cmd": d.get("run_cmd"), "saved": True}
    es = [e for e in load_json(F.state_file("boot.json"), {}).values() if e.get("clone")]
    top = lambda xs: Counter(x for x in xs if x).most_common(1)[0][0] if any(xs) else None  # noqa: E731
    return {"image": top([image_of(e) for e in es]), "run_cmd": top([run_cmd_of(e) for e in es]), "saved": False}


def _check_image(img: str | None) -> None:
    if not img:
        raise P.PlatformError("镜像不能空")
    if re.search(r"\s", img) or ":" not in img.rsplit("/", 1)[-1]:
        raise P.PlatformError(f"镜像要写全（仓库地址/项目/名字:标签），不能有空格：{img}")


def set_defaults(image: str, run_cmd: str, t: float | None = None) -> dict:
    image, run_cmd = (image or "").strip(), (run_cmd or "").strip()
    _check_image(image)
    if not run_cmd:
        raise P.PlatformError("启动命令不能空")
    old = defaults()
    F.state_dir().mkdir(parents=True, exist_ok=True)
    save_json(F.state_file("defaults.json"), {"image": image, "run_cmd": run_cmd, "t": round(time.time() if t is None else t)})
    ch = _changes(old, {"image": image, "run_cmd": run_cmd})
    if ch:
        log_events([{"kind": "config", "msg": f"新的人默认：{ch}"}], t)
    return defaults()


def _changes(old: dict, new: dict) -> str:
    """人员设置改了哪几项（给记录看）：镜像、启动命令、备注各写旧 → 新。"""
    names = {"image": "镜像", "run_cmd": "启动命令", "note": "备注"}
    return "；".join(f"{n} {old.get(k) or '空'} → {new.get(k) or '空'}" for k, n in names.items() if k in new and (old.get(k) or None) != (new.get(k) or None))


def roster_name(roster: dict, name: str) -> str | None:
    """按人员名查名册原写法，历史重名不按遍历顺序选人。"""
    if name in roster:
        return name
    matches = [n for n in roster if n.casefold() == name.casefold()]
    if len(matches) > 1:
        raise P.PlatformError(f"人员 {name} 有多个大小写不同的登记，请先核对名册")
    return matches[0] if matches else None


def _seed(cfg: dict | None) -> dict:
    """占着服务器而名单里还没有的人：读到他现有作业的克隆配置就记进名单（只记这一次，src=job），返回名单。"""
    saved = F.registered_people()
    jobs = _from_jobs()
    new = {s["holder"]: jobs[s["holder"]] for s in slots(cfg)
           if s["holder"] in jobs and (saved.get(roster_name(saved, s["holder"])) or {}).get("src") in (None, "roster")}
    if new:
        t = round(time.time())
        def seed(d: dict[str, dict]) -> None:
            for holder, v in new.items():
                n = roster_name(d, holder) or holder
                old = d.get(n, {})
                if n not in d or old.get("src") == "roster":
                    d[n] = {**old, **v, "src": "job", "t": t}

        F.edit_state("people.json", seed)
        saved = F.registered_people()
    return saved


def people(cfg: dict | None = None) -> dict:
    """{名字: {"image", "run_cmd", "note", "src", "saved", "slots"}}。
    占着服务器的也在：读到克隆配置前先列出来，image 为空。
    src：job 从现有作业读的、default 按新的人默认、manual 页面上设置的、roster 只登记了姓名。"""
    saved, servers = _seed(cfg), slots(cfg)
    blank = {"image": None, "run_cmd": None, "note": None, "src": None, "saved": False}
    out: dict[str, dict] = {n: {**blank, **{k: p.get(k) for k in ("image", "run_cmd", "note", "src", "t")}, "saved": True} for n, p in saved.items()}
    for p in out.values():
        p["slots"] = []
    for s in servers:
        if name := s["holder"]:
            key = roster_name(out, name) or name
            out.setdefault(key, {**blank, "slots": []})["slots"].append(s["id"])
    return out


def taken_jobs(cfg: dict, release: str | None = None, running: Iterable[str] | None = None) -> set[str]:
    """已在用的平台作业名：登记的各台、在用的自用主机，加上平台上运行中的。release：马上要停掉的那个。
    running：刚读的平台作业列表里运行中的名字（真操作时给，只认它）；没给（预览）用上次核对存的 platform.json，
    labmon 自己停掉的作业已从里面删去（fleetops._mark_off），免得关了的自用主机还算占着名字。"""
    if running is None:
        running = [r.get("name") for r in load_json(F.state_file("platform.json"), {}).get("running") or [] if r.get("name")]
    return ({s["job"] for s in slots(cfg)} | set(running)) - {release}


def back_port(cfg: dict, pool: str, name: str | None) -> int | None:
    """给一个人在池里开新的：这人在这个池里上次关掉的那台（最近关的；组内服务器看 boot.json 的 dropped（关机时删了登记，#632），自己的看已归还的自用主机）的端口，
    开回来优先沿用它。端口不变则作业多半落回同一 ssh 与端口：组内服务器按同一个 id 重新登记（_adopt 去掉 dropped），自用主机由 config.add_mine_host 恢复那一块，
    这人本机的 ssh 配置不用改（新容器的主机密钥会变：看板这边的旧条目由 run_swap 在等 ssh 前删掉，自用主机连同拉起 worker 用的那份）；
    被占了 pick_port 照常往后挑。"""
    if not name:
        return None
    cands = [(d.get("t") or 0, d["port"]) for e in load_json(F.state_file("boot.json"), {}).values()
             if (d := e.get("dropped")) and d.get("pool") == pool and d.get("port") and d.get("holder") == name]
    if h := last_mine(pool, cfg=cfg, holder=name):
        cands.append((parse_time(str(h["returned"])) or 0, h["port"]))
    return int(max(cands, key=lambda x: x[0])[1]) if cands else None


def last_mine(pool: str | None, skip: str | None = None, *, cfg: dict | None = None, holder: str | None = None) -> dict | None:
    """这个池里最近归还的自用主机（写了 platform_job 的，主机清单里的一块；skip 这一台不算）：给自己开回来时 back_port 沿用它的端口；
    端口被占、开成了新 id 时，新主机页的「接上原来的项目」把它留下的登记排第一（overview._regs 的 prev）。没有就是 None。"""
    hs = [h for h in all_hosts()
          if h.get("returned") and h.get("platform_job") and pool and h.get("platform_pool") == pool
          and h.get("port") and h["id"] != skip and (holder is None or F.host_holder(h, cfg) == holder)]
    return max(hs, key=lambda h: parse_time(str(h["returned"])) or 0, default=None)


def job_name(person: str, taken: set[str], *, suffix: str = "") -> str:
    """作业名：缺省就是名字；同名的已在跑就加后缀 -2、-3……（还要合平台作业名的规则）。"""
    if suffix:
        # 抢卡按尝试区分作业，留足后缀空间，避免同人短时间重开时认错旧作业。
        person = f"{person[:31 - len(suffix)]}-{suffix}"
    if person not in taken:
        return person
    for k in range(2, 100):
        n = f"{person}-{k}"
        if n not in taken and P.NAME_RE.match(n):
            return n
    raise P.PlatformError(f"{person} 加后缀后的作业名都被占了或太长")


def set_person(name: str, image: str | None = None, run_cmd: str | None = None, note: str | None = None,
               remove: bool = False, cfg: dict | None = None, t: float | None = None, *, create: bool = False, roster_only: bool = False) -> dict:
    """页面上存一个人的设置（镜像、启动命令都要写，备注可空）。src 记来源：镜像与启动命令没改就沿用原来的，与新的人默认相同记 default，
    否则 manual。本机首次登记可只写名册，之后仍可由现有作业补齐设置。remove 删掉（还占着服务器或已开通账号的不让删）。"""
    name = (name or "").strip()
    if not P.NAME_RE.match(name):
        raise P.PlatformError(f"名字也是平台作业名：只能用字母、数字、_ ~ -，最多 32 个：{name or '（空）'}")
    if remove:
        sl = (people(cfg).get(name) or {}).get("slots")
        if sl:
            raise P.PlatformError(f"{name} 还占着 {'、'.join(sl)}，不能删：先把服务器分配给别人或关机")
        from . import users as U
        with U.removing_person(name):
            F.edit_state("people.json", lambda d: d.pop(name, None))
        log_events([{"kind": "config", "who": name, "msg": f"人员：删了 {name}"}], t)
        return people(cfg)
    old = F.registered_people().get(name)
    if roster_only:
        rec: dict[str, str | None] = {"src": "roster"}
    else:
        rec = {"image": (image or "").strip(), "run_cmd": (run_cmd or "").strip()}
        _check_image(rec["image"])
        if not rec["run_cmd"]:
            raise P.PlatformError("启动命令不能空")
        d = defaults()
        ic = (rec["image"], rec["run_cmd"])
        rec["src"] = (old["src"] if old and old.get("src") and ic == (old.get("image"), old.get("run_cmd"))
                      else "default" if ic == (d["image"], d["run_cmd"]) else "manual")
    if note is not None:
        rec["note"] = note.strip() or None
    t = time.time() if t is None else t
    def save(d: dict[str, dict]) -> None:
        existing = roster_name(d, name)
        if existing and (create or existing != name):
            raise P.PlatformError(f"已登记组内人员 {existing}，请在名单中选择")
        d[name] = {**d.get(name, {}), **rec, "t": round(t)}

    F.edit_state("people.json", save)
    if old is None:
        msg = f"人员：新加 {name}" + (f"（镜像 {rec['image']}）" if not roster_only else "")
    else:
        changes = _changes(old, rec)
        msg = f"人员：改了 {name} 的设置：{changes}" if changes else None
    if msg:
        log_events([{"kind": "config", "who": name, "msg": msg}], t)
    return people(cfg)


# ---------- 池 ----------
def is_private(cfg: dict | None, pool: str | None) -> bool:
    return bool(pool and cfg and pool in (cfg.get("private_pools") or ()))


def ref(pool: str, sid: str | None = None) -> tuple[str | None, dict | None, str | None]:
    """池的模板作业：boot.json 里这个池最近一份克隆配置，返回 (作业 id, 克隆配置, id)。给了 sid 且这台自己有就用它的。"""
    b = load_json(F.state_file("boot.json"), {})
    if sid and (b.get(sid) or {}).get("pool") == pool and b[sid].get("clone"):
        return b[sid].get("clone_job") or b[sid].get("job_id"), b[sid]["clone"], sid
    cs = [(e.get("clone_t") or e.get("t") or 0, k, e) for k, e in b.items() if e.get("pool") == pool and e.get("clone")]
    if not cs:
        return None, None, None
    _, k, e = max(cs, key=lambda x: x[0])
    return e.get("clone_job") or e.get("job_id"), e["clone"], k


def pool_names(cfg: dict) -> list[str]:
    """看板认得的池：专用池、登记的服务器与自用主机所在的池、开机参数里出现过的池。"""
    names = list(cfg.get("private_pools") or []) + [s["pool"] for s in (cfg.get("servers") or []) if s.get("pool")]
    names += [h.get("platform_pool") for h in active_hosts() if h.get("platform_pool")]
    names += [e.get("pool") for e in load_json(F.state_file("boot.json"), {}).values() if e.get("pool")]
    return list(dict.fromkeys(n for n in names if n))


def all_known_pools(cfg: dict | None, *, info: dict | None = None) -> list[str]:
    """全部可作为目标池的池名（唯一实现，#1098）：包含 pool_names(cfg) 与 pools.json 中具备合法 poolId 的平台池。"""
    names = pool_names(cfg) if cfg else []
    pinfo = pools_info() if info is None else info
    for pname, prec in (pinfo.get("pools") or {}).items():
        if pname and isinstance(prec, dict) and prec.get("id") not in (None, ""):
            names.append(str(pname))
    return list(dict.fromkeys(names))


def pool_id_of(pool_name: str | None, *, pool_rows: list[dict] | None = None,
               info: dict | None = None) -> str | int | None:
    """按池名唯一解析平台 poolId（优先本轮 pool_rows → pools.json → boot.json 模板）。"""
    if not pool_name:
        return None
    if pool_rows:
        ids = {
            str(r["poolId"])
            for r in pool_rows
            if isinstance(r, dict) and r.get("poolName") == pool_name and r.get("poolId") not in (None, "")
        }
        if len(ids) == 1:
            return next(
                r["poolId"]
                for r in pool_rows
                if isinstance(r, dict) and r.get("poolName") == pool_name and r.get("poolId") not in (None, "")
            )
    pinfo = pools_info() if info is None else info
    pid = ((pinfo.get("pools") or {}).get(pool_name) or {}).get("id")
    if pid not in (None, ""):
        return pid
    _, base, _ = ref(pool_name)
    if isinstance(base, dict) and base.get("poolId") not in (None, ""):
        return base["poolId"]
    return None


def is_multi_role_clone(c: dict | None) -> bool:
    """判断克隆配置是否为多角色模板（唯一实现，#1098）：存在多个容器角色时返回 True，防卡数放大或角色错配。"""
    if not isinstance(c, dict):
        return False
    roles = [r for r in (c.get("cloneTaskRoleVOList") or []) if isinstance(r, dict)]
    return len(roles) > 1


def holder_last_clone(holder: str | None) -> tuple[str | None, dict | None]:
    """查找持有人最近一份非多角色历史克隆配置，供无模板目标池空位补开重建参考。"""
    if not holder:
        return None, None
    b = load_json(F.state_file("boot.json"), {})
    cands = [
        (e.get("clone_t") or e.get("t") or 0, k, e["clone"])
        for k, e in b.items()
        if isinstance(e, dict) and e.get("holder") == holder and isinstance(e.get("clone"), dict)
        and e["clone"] and not is_multi_role_clone(e["clone"])
    ]
    if not cands:
        return None, None
    _, sid, clone = max(cands, key=lambda x: x[0])
    return sid, clone


def _strip_pool_binding(base: dict, target_pool_id: str | int, target_spec: str | None) -> dict:
    """清理源作业的节点/实例绑定字段并写入目标池与可选目标规格。"""
    c = copy.deepcopy(base)
    c["poolId"] = target_pool_id
    c["machineAmount"] = 1
    for k in ("id", "taskId", "createTime", "status", "runningCount", "waitingCount", "nodeName", "hostName", "ipAddress"):
        c.pop(k, None)
    roles = [r for r in (c.get("cloneTaskRoleVOList") or []) if isinstance(r, dict)]
    for role in roles:
        for rk in ("id", "containerId", "ipAddress", "nodeName", "hostName", "status", "remark"):
            role.pop(rk, None)
        role["poolId"] = target_pool_id
        if target_spec:
            role["specificationId"] = target_spec
    c["cloneTaskRoleVOList"] = roles
    return c


def resolve_target_base(cfg: dict, *, target_pool: str, target_pool_id: str | int | None = None,
                        source_clone: dict | None = None, holder: str | None = None,
                        source_job_id: str | None = None,
                        target_spec: str | None = None,
                        pool_rows: list[dict] | None = None) -> tuple[dict | None, str, str | None]:
    """跨池目标作业基础克隆配置唯一装配入口（#1098）：
    返回 (base_clone, template_source, error_msg)：
    - 目标池已有 boot.json 模板时，取目标池资源结构（poolId/卷/默认规格），并用源机或持有人配置覆盖工作负载，
      绝不继承目标池旧模板中其他人的镜像、启动命令或私有 envMap；
    - 目标池无 boot.json 模板时，从已核实的源机克隆（或持有人历史克隆）重建，覆盖 poolId、清理节点绑定并保留挂载卷；
    - 多角色模板或缺少有效模板/poolId 时返回明确中文错误，绝不写入 boot.json。"""
    pid = target_pool_id if target_pool_id not in (None, "") else pool_id_of(target_pool, pool_rows=pool_rows)
    if source_clone is not None and is_multi_role_clone(source_clone):
        return None, "multi_role", "源机为多角色作业模板，首版抢卡暂不支持多角色自动装配"
    _, target_ref, ref_sid = ref(target_pool)
    if isinstance(target_ref, dict) and target_ref:
        if is_multi_role_clone(target_ref):
            return None, "multi_role", f"目标池 {target_pool} 模板包含多个容器角色，首版抢卡暂不支持自动装配"
        eff_pid = pid if pid not in (None, "") else target_ref.get("poolId")
        if eff_pid in (None, ""):
            return None, "missing_pool_id", f"缺少目标池 {target_pool} 的平台 poolId，请先「与平台核对」获取池信息"
        base = _strip_pool_binding(target_ref, eff_pid, target_spec)
        ref_holder = (load_json(F.state_file("boot.json"), {}).get(ref_sid) or {}).get("holder") if ref_sid else None
        if source_clone is not None:
            # 迁移模式：目标池提供资源骨架，源机提供工作负载（镜像、启动命令、环境变量、卷）
            src_role = ((source_clone.get("cloneTaskRoleVOList") or [{}])[0]) if isinstance(source_clone, dict) else {}
            tgt_role = (base.get("cloneTaskRoleVOList") or [{}])[0]
            if isinstance(src_role, dict) and isinstance(tgt_role, dict):
                if src_role.get("imageName"):
                    tgt_role["imageName"] = src_role["imageName"]
                if src_role.get("runCmd"):
                    tgt_role["runCmd"] = src_role["runCmd"]
            base["envMap"] = copy.deepcopy(source_clone.get("envMap") or {})
            src_vols = source_clone.get("cloneStorageVolumeVOList") or []
            if src_vols and not (base.get("cloneStorageVolumeVOList") or []):
                base["cloneStorageVolumeVOList"] = copy.deepcopy(src_vols)
        elif ref_holder and holder and ref_holder != holder:
            # 补开模式遇到他人模板：清空他人私有环境变量，镜像与启动命令交由 compose 按持有人设置覆盖
            base["envMap"] = {}
        return base, "target_pool", None

    if source_job_id and not source_clone:
        # 预览和巡检只确认有可读来源，命中后再核实并缓存实际模板。
        return None, "source_job", None
    fallback_clone = source_clone
    src_kind = "source_clone"
    if fallback_clone is None and holder:
        _, fallback_clone = holder_last_clone(holder)
        src_kind = "holder_clone"
    if not isinstance(fallback_clone, dict) or not fallback_clone:
        return None, "missing", f"目标池 {target_pool} 暂无开机模板且缺少可复用的源机克隆配置，请先「与平台核对」获取池与卷信息"
    if is_multi_role_clone(fallback_clone):
        return None, "multi_role", "源模板包含多个容器角色，首版抢卡暂不支持自动装配"
    if pid in (None, ""):
        return None, "missing_pool_id", f"缺少目标池 {target_pool} 的平台 poolId，请先「与平台核对」获取池信息"
    base = _strip_pool_binding(fallback_clone, pid, target_spec)
    return base, src_kind, None


def pools_info() -> dict:
    return load_json(F.state_file("pools.json"), {})


def pool_specs(pool: str) -> list[dict]:
    """上次核对存进 pools.json 的这个池的规格列表。"""
    return ((pools_info().get("pools") or {}).get(pool) or {}).get("specs") or []


def spec_of(specs: list[dict], spec_id: str | None) -> dict | None:
    """规格列表里找 specificationId == spec_id 的那一项。"""
    return next((x for x in specs or [] if x.get("specificationId") not in (None, "")
                 and str(x["specificationId"]) == str(spec_id)), None)


def spec_name(specs: list[dict], spec_id: str | None) -> str | None:
    sp = spec_of(specs, spec_id)
    return (sp.get("specificationName") if sp else None) or spec_id


SPEC_FIELDS = ("specificationId", "specificationName", "quantityAvailable", "specificationAmount", "isSchedule", "queueNum")


def _has_spec_id(specs: list[dict] | None) -> bool:
    return bool(specs) and any(isinstance(x, dict) and x.get("specificationId") not in (None, "") for x in specs)


def specs_from_pools(rows: list[dict] | None, pool_id: str | int | None) -> list[dict]:
    """从 cli.pools() 返回的行里按 poolId 提取规格列表（唯一实现），按 specificationId 去重并保留顺序。"""
    if pool_id in (None, ""):
        return []
    want = str(pool_id)
    out, seen = [], set()
    for r in rows or []:
        if not isinstance(r, dict) or r.get("poolId") in (None, "") or str(r.get("poolId")) != want:
            continue
        sid = r.get("specificationId")
        if sid in (None, "") or sid in seen:
            continue
        seen.add(sid)
        out.append({k: r.get(k) for k in SPEC_FIELDS})
    return out


def parse_gpus(val: object) -> int | None:
    """校验可选单容器 GPU 卡数（allocatedQuantity 唯一解析实现，#890）：空值返回 None；须为 1..GPU_MAX 整数，拒绝 bool/浮点/负数/0/非数字。"""
    if val is None or (isinstance(val, str) and not val.strip()):
        return None
    if isinstance(val, bool):
        raise P.PlatformError("GPU 卡数须为正整数（至少 1 张）")
    if isinstance(val, int):
        n = val
    elif isinstance(val, str):
        s = val.strip()
        if not re.fullmatch(r"[+-]?\d+", s):
            raise P.PlatformError(f"GPU 卡数须为正整数（至少 1 张）：{val}")
        n = int(s)
    else:
        raise P.PlatformError(f"GPU 卡数须为正整数（至少 1 张）：{val!r}")
    if n < 1 or n > GPU_MAX:
        raise P.PlatformError(f"GPU 卡数须在 1–{GPU_MAX} 之间：{n}")
    return n


def _clone_gpu_info(c: dict | None) -> tuple[int | None, int]:
    """解析克隆配置的 GPU 总卡数与正 GPU 角色个数（唯一实现，#903）：
    返回 (total_gpus, positive_role_count)：
    - 无 cloneTaskRoleVOList 或无正整数 role 时返回 (None, 0)（由 gpus_of_clone 统一回落 1，server_gpus 则继续穿透后续来源）；
    - 显式 0 辅助 role 计 0，不计入 positive_role_count。"""
    roles = (c or {}).get("cloneTaskRoleVOList") or []
    if not roles:
        return None, 0
    total = 0
    pos_roles = 0
    for role in roles:
        v = role.get("allocatedQuantity") if isinstance(role, dict) else None
        if _opt_int(v) == 0:
            continue
        g = _pos_gpus(v)
        if g is not None:
            total += g
            pos_roles += 1
    return (total, pos_roles) if total > 0 else (None, 0)


def gpus_of_clone(c: dict | None) -> int:
    """从克隆配置读取 GPU 总卡数（汇总 cloneTaskRoleVOList 各角色 allocatedQuantity，单角色兼容原语义；显式 0 计 0，无正数时整体回落 1）。"""
    return _clone_gpu_info(c)[0] or 1


def _opt_int(v: str | float | None) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _pos_gpus(v: object) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        n = parse_gpus(v)
        return n if n is not None and n >= 1 else None
    except P.PlatformError:
        return None


if TYPE_CHECKING:
    @overload
    def server_gpus(*, sample: dict | None = None, boot_rec: dict | None = None,
                    host: dict | None = None, fallback_sample: dict | None = None,
                    fallback_host: dict | None = None, default: int = 1) -> int: ...

    @overload
    def server_gpus(*, sample: dict | None = None, boot_rec: dict | None = None,
                    host: dict | None = None, fallback_sample: dict | None = None,
                    fallback_host: dict | None = None, default: None) -> int | None: ...


def server_gpus(*, sample: dict | None = None, boot_rec: dict | None = None,
                host: dict | None = None, fallback_sample: dict | None = None,
                fallback_host: dict | None = None, default: int | None = 1) -> int | None:
    """单台平台服务器/自用主机占用 GPU 卡数的唯一实现（#903）：
    1) 优先取实时采集 sample.gpus 长度（或新鲜工作台快照 host.status.info.gpus 长度）；
       若 boot.json 的 clone 包含多个正 GPU role（多容器/多角色作业），单容器探测仅反映单个容器卡数，
       总卡数保底取 max(clone_gpus, live_gpus) 绝不向下覆盖；
    2) 离线或尚未探到时回退 boot.json 中 clone 的 allocatedQuantity 汇总（gpus_of_clone）；
    3) 若 boot.json 无 clone 但有合法 gpu 字段（如核对/导入的 gpuTotal），取该值；
    4) 再回退历史探测样本 fallback_sample.gpus 或过期快照 fallback_host.status.info.gpus 长度；
    5) 缺省返回 default（默认 1；传 None 供上层继续回退 cached_gpu 等来源）。"""
    clone = boot_rec.get("clone") if isinstance(boot_rec, dict) else None
    clone_gpus, pos_roles = _clone_gpu_info(clone if isinstance(clone, dict) else None)
    live_gpus: int | None = None
    if isinstance(sample, dict):
        gs = sample.get("gpus")
        if isinstance(gs, list) and len(gs) > 0:
            live_gpus = len(gs)
    if live_gpus is None and isinstance(host, dict):
        gs = ((host.get("status") or {}).get("info") or {}).get("gpus")
        if isinstance(gs, list) and len(gs) > 0:
            live_gpus = len(gs)
    if live_gpus is not None:
        if pos_roles > 1 and clone_gpus is not None:
            return max(clone_gpus, live_gpus)
        return live_gpus
    if clone_gpus is not None:
        return clone_gpus
    if isinstance(boot_rec, dict):
        bg = _pos_gpus(boot_rec.get("gpu"))
        if bg is not None:
            return bg
    if isinstance(fallback_sample, dict):
        gs = fallback_sample.get("gpus")
        if isinstance(gs, list) and len(gs) > 0:
            return len(gs)
    if isinstance(fallback_host, dict):
        gs = ((fallback_host.get("status") or {}).get("info") or {}).get("gpus")
        if isinstance(gs, list) and len(gs) > 0:
            return len(gs)
    return default


def pool_avail_gpus(specs: list[dict] | None, checked_at: float | None) -> tuple[int | None, bool]:
    """核算资源池平台实测可用 GPU 卡数与是否已满（唯一实现，#903）：
    返回 (avail_gpus, exhausted)：
    - checked_at 为空（从未查询过平台余量）：(None, False)，不误判已满；
    - checked_at 非空且 specs 为空：(0, True)（平台暂无可用规格/可能已满）；
    - specs 非空且含合法 quantityAvailable 整数：(sum(max(0, v)), total <= 0)；
    - specs 非空但 quantityAvailable 均认不出：(None, False)，不误拦。"""
    if checked_at is None:
        return None, False
    if not specs:
        return 0, True
    vals = [_opt_int(sp.get("quantityAvailable")) for sp in specs if isinstance(sp, dict)]
    nums = [v for v in vals if v is not None]
    if not nums:
        return None, False
    tot = sum(max(0, v) for v in nums)
    return tot, tot <= 0


def quota_usage(cfg: dict, hosts: list[dict] | None = None, *,
                sts: dict | None = None, boots: dict | None = None,
                servers: list[dict] | None = None, mine_rows: list[dict] | None = None,
                plat: dict | None = None) -> _Quota:
    """看板口径专用/公用池 GPU 卡数与台数唯一汇总（fleetview.view 与 fleetboot.preview 共用，#903/#1102）：
    - private / public 为运行中已占 GPU 卡数（排除已确认 platform_stopped 的旧登记，与 private_max / public_max 同口径）；
    - private_servers / public_servers 为对应台数，private_stopped / public_stopped 为排除的已停台数；
    - active_job_ids 仅含实际计入卡数的作业，供抢卡预留去重。
    - by_id 给出每台服务器计入的卡数（platform_stopped 记 0），供 preview 换人/换节点扣减 old_gpus 保持加减守恒。"""
    from . import fleetops as FO
    priv_pools = list(cfg.get("private_pools") or [])
    if servers is None or mine_rows is None:
        if hosts is None:
            hosts = (snapshot() or {}).get("hosts") or []
        snap_by_id = {e["id"]: e for e in hosts or [] if isinstance(e, dict) and e.get("id")}
        sts = F._load_state() if sts is None else sts
        if plat is None:
            plat = FO.platform_state()
    else:
        snap_by_id = {e["id"]: e for e in hosts or [] if isinstance(e, dict) and e.get("id")}
    if boots is None:
        boots = load_json(F.state_file("boot.json"), {})
    priv_gpus = pub_gpus = priv_n = pub_n = priv_stopped = pub_stopped = 0
    by_id: dict[str, int] = {}
    if servers is not None:
        for x in servers:
            if x.get("platform_stopped"):
                by_id[x["id"]] = 0
                if x.get("pool") in priv_pools:
                    priv_stopped += 1
                else:
                    pub_stopped += 1
                continue
            snap_e = snap_by_id.get(x.get("host_id") or x["id"]) or snap_by_id.get(fleet_host_id(x))
            live = F.worker_fresh(snap_e) if snap_e else False
            g = _pos_gpus(x.get("gpus")) or server_gpus(
                sample=None if (x.get("down") and not live) else x.get("sample"),
                boot_rec=cast(dict, boots).get(x["id"]),
                host=snap_e if live else None,
                fallback_sample=x.get("sample"),
                fallback_host=snap_e,
            )
            by_id[x["id"]] = g
            if x.get("pool") in priv_pools:
                priv_gpus += g
                priv_n += 1
            else:
                pub_gpus += g
                pub_n += 1
    else:
        faults = FO.auto_recover_state()["platform_fault"]
        for s in cfg.get("servers") or []:
            sid = s["id"]
            st = (sts or {}).get(sid) or {}
            snap_e = snap_by_id.get(fleet_host_id(s))
            live = F.worker_fresh(snap_e) if snap_e else False
            if not live and FO.is_platform_stopped(sid, down=st.get("down"), since=st.get("since"),
                                                   fault=FO.host_fault(sid, faults), plat=plat, boots=boots):
                by_id[sid] = 0
                if s.get("pool") in priv_pools:
                    priv_stopped += 1
                else:
                    pub_stopped += 1
                continue
            g = server_gpus(
                sample=None if (st.get("down") and not live) else st.get("sample"),
                boot_rec=(boots or {}).get(sid),
                host=snap_e if live else None,
                fallback_sample=st.get("sample"),
                fallback_host=snap_e,
                default=_pos_gpus(s.get("gpus")) or 1,
            )
            by_id[sid] = g
            if s.get("pool") in priv_pools:
                priv_gpus += g
                priv_n += 1
            else:
                pub_gpus += g
                pub_n += 1
    m_list = mine_rows if mine_rows is not None else mine(cfg, hosts or [])
    for x in m_list:
        m_stopped = (bool(x.get("platform_stopped")) if mine_rows is not None
                     else FO.is_platform_stopped(x["id"], state=x.get("state"), down=x.get("down"),
                                                 since=x.get("since"), fault=x.get("platform_fault"),
                                                 plat=plat, boots=boots))
        if m_stopped:
            by_id[x["id"]] = 0
            if x.get("pool") in priv_pools:
                priv_stopped += 1
            else:
                pub_stopped += 1
            continue
        snap_e = snap_by_id.get(x["id"])
        fresh = F.worker_fresh(snap_e) if snap_e else False
        g = _pos_gpus(x.get("gpus")) or server_gpus(
            sample=None if x.get("down") else x.get("sample"),
            boot_rec=(boots or {}).get(x["id"]),
            host=snap_e if fresh else None,
            fallback_sample=x.get("sample"),
            fallback_host=snap_e,
        )
        by_id[x["id"]] = g
        if x.get("pool") in priv_pools:
            priv_gpus += g
            priv_n += 1
        else:
            pub_gpus += g
            pub_n += 1
    return {
        "private": priv_gpus,
        "private_servers": priv_n,
        "private_stopped": priv_stopped,
        "private_max": cfg.get("private_max"),
        "public": pub_gpus,
        "public_servers": pub_n,
        "public_stopped": pub_stopped,
        "public_max": cfg.get("public_max"),
        "private_pools": priv_pools,
        "by_id": by_id,
        "active_job_ids": {jid for sid, n in by_id.items() if n > 0
                           and (jid := P.job_id({"id": ((boots or {}).get(sid) or {}).get("job_id")}))},
    }


def _matches_person_job(jn: str, pn: str) -> bool:
    return jn == pn or any(jn.startswith(pn + sep) for sep in _JOB_SEPS)


def known_people_names(cfg: dict | None = None) -> set[str]:
    """收集已知人员名（people.json、组内服务器与自用主机持有人、账号绑定人员），供未登记作业默认持有人推断共用。"""
    names: set[str] = set(F.registered_people().keys())
    for s in slots(cfg):
        if s.get("holder"):
            names.add(str(s["holder"]))
    for h in all_hosts():
        if h.get("platform_job"):
            nm = F.host_holder(h, cfg)
            if nm:
                names.add(str(nm))
    for nm, err in people_of().values():
        if nm and not err:
            names.add(str(nm))
    return names


def infer_job_holder(job_name: str | None, known_people: Iterable[str] = ()) -> str | None:
    """按未登记 SCM 作业名推断默认持有人（唯一实现，#1100）：
    1) 优先匹配已知人员名（精确等于或以 -/_/~ 为边界前缀，多人命中时取最长名，保留名册原始大小写）；
    2) 未命中已知人员时，去掉末尾 -数字 后缀（如 ALICE-2 → ALICE）并校验符合平台作业/人员名格式。"""
    jn = str(job_name or "").strip()
    if not jn:
        return None
    jl = jn.casefold()
    best: str | None = None
    best_len = -1
    for raw in known_people or ():
        p = str(raw or "").strip()
        pl = p.casefold()
        if not p or not _matches_person_job(jl, pl):
            continue
        if len(pl) > best_len or (len(pl) == best_len and best is not None and p < best):
            best, best_len = p, len(pl)
    if best:
        return best
    cand = re.sub(r"-\d+$", "", jn).strip()
    if cand and P.NAME_RE.match(cand):
        return cand
    return jn if P.NAME_RE.match(jn) else None


def _spec_schedule(raw: object) -> bool | None:
    """平台数字 0 表示不排队，布尔 false 才表示禁用。"""
    if raw is False or (isinstance(raw, str) and raw.strip().lower() == "false"):
        return False
    if raw in (0, 1, True) or (isinstance(raw, str) and raw.strip().lower() in ("0", "1", "true")):
        return True
    return None


def _strict_spec_fields(sp: dict) -> tuple[int | None, bool | None, int | None]:
    """粗筛补查和严格校验共用余量、调度状态和排队数的解析规则。"""
    queue = _opt_int(sp.get("queueNum"))
    return (_opt_int(sp.get("quantityAvailable")), _spec_schedule(sp.get("isSchedule")),
            queue if queue is not None and queue >= 0 else None)


def strict_spec_complete(sp: dict | None) -> bool:
    """粗列表信息是否足以执行零排队校验。"""
    return sp is not None and None not in _strict_spec_fields(sp)


def check_spec(specs: list[dict], spec_id: str | None, *, freed: bool = False, cached: bool = False,
               checked_at: float | None = None, gpus: int | None = None,
               freed_gpus: int | None = None, strict: bool = False,
               require_zero_queue: bool = False, lang: str = "zh-CN") -> tuple[bool | None, str]:
    """核对规格在不在池里、单容器卡数是否超规格上限及有没有足够空位（fleetboot.check、preview、自动拉起与抢卡共用，#890/#1096/#1098）。
    freed：同池、同规格先停一台再开（缺省视为释放 1 卡；传入 freed_gpus 时按实际释放卡数计入）；改选别的规格、换节点或跨池抢卡时为 False。
    gpus：请求的单容器 GPU 卡数（默认 1）；为避免排队，要求 specificationAmount >= gpus 且 quantityAvailable + freed_n >= gpus。
    cached：来自上次核对/查询的 pools.json；checked_at：pools.json 的更新时间。
    strict：无人值守严格模式——specs 为空、格式认不出、quantityAvailable 缺失、余量 < gpus 或 isSchedule 显式不可用均明确返回 False。
    require_zero_queue：抢卡零排队严格模式——同时要求 isSchedule 语义可核实且合法、queueNum 明确存在且为 0，关键字段缺失或非零一律返回 False。"""
    try:
        need = parse_gpus(gpus) or 1
    except P.PlatformError as x:
        return False, str(x)
    eff_strict = strict or require_zero_queue
    if not specs:
        if cached:
            msg = (i18n.t("fleet.spec_empty_at", lang, at=fmt_time(checked_at))
                   if checked_at else i18n.t("fleet.spec_empty_never", lang))
            return (False if eff_strict else None), msg
        return (False if eff_strict else None), i18n.t("fleet.spec_empty_live", lang)
    if not _has_spec_id(specs):
        return (False if eff_strict else None), i18n.t("fleet.spec_bad_format", lang)
    sp = spec_of(specs, spec_id)
    if sp is None:
        return False, i18n.t("fleet.spec_missing", lang, id=spec_id)
    sp_name = sp.get("specificationName") or spec_id
    avail = sp.get("quantityAvailable")
    amount = sp.get("specificationAmount")
    avail_n, schedule, q_n = _strict_spec_fields(sp)
    amount_n = _opt_int(amount)
    if amount_n is not None and amount_n > 0 and need > amount_n:
        return False, i18n.t("fleet.spec_over_max", lang, name=sp_name, need=need, max=amount_n)
    freed_n = int(freed_gpus) if freed_gpus is not None else (1 if freed else 0)
    raw_sched = sp.get("isSchedule")
    sched_disabled = schedule is False
    raw_q = sp.get("queueNum")
    q = (i18n.t("fleet.spec_q_off", lang) if str(raw_sched) == "0" or sched_disabled
         else i18n.t("fleet.spec_q_num", lang, num=raw_q) if raw_q else "")
    when = i18n.t("fleet.spec_when_cached" if cached else "fleet.spec_when_live", lang)
    if eff_strict and avail_n is None:
        return False, i18n.t("fleet.spec_no_avail", lang, name=sp_name, q=q)
    if eff_strict and sched_disabled:
        return False, i18n.t("fleet.spec_disabled", lang, name=sp_name, q=q)
    if require_zero_queue:
        if schedule is None:
            return False, i18n.t("fleet.spec_bad_sched", lang, name=sp_name, raw=repr(raw_sched))
        if q_n is None:
            return False, i18n.t("fleet.spec_bad_q", lang, name=sp_name, raw=repr(raw_q))
        if q_n > 0:
            return False, i18n.t("fleet.spec_queued", lang, name=sp_name, num=q_n)
    ok = True if avail_n is None else (avail_n + freed_n) >= need
    if need == 1:
        return ok, i18n.t("fleet.spec_ok_1", lang, name=sp_name, when=when, avail=avail, amount=amount, q=q)
    if ok:
        return True, i18n.t("fleet.spec_ok_n", lang, name=sp_name, need=need, when=when, avail=avail, amount=amount, q=q)
    extra = i18n.t("fleet.spec_low_extra", lang, freed=freed_n) if freed_n > 0 else ""
    return False, i18n.t("fleet.spec_low_n", lang, name=sp_name, need=need, when=when, avail=avail, amount=amount, extra=extra, q=q)


def pick_target_spec(specs: list[dict], need_gpus: int, *, prefer_spec: str | None = None,
                     require_zero_queue: bool = True, lang: str = "zh-CN") -> tuple[dict | None, str]:
    """在目标池实时规格列表中按严格空位与零排队规则挑选唯一规格（#1098）：
    - 指定 prefer_spec 时仅核对该规格；
    - 未指定时筛选全部满足 check_spec(strict=True, require_zero_queue=...) 的规格，
      按 (余量与申请卡数差值, 规格总卡数, specificationId) 稳定升序选出最贴合的一档。"""
    if prefer_spec:
        ok, note = check_spec(specs, prefer_spec, freed=False, gpus=need_gpus,
                              strict=True, require_zero_queue=require_zero_queue, lang=lang)
        return (spec_of(specs, prefer_spec), note) if ok is True else (None, note)
    if not specs or not _has_spec_id(specs):
        return None, i18n.t("fleet.spec_pick_none", lang)
    cands: list[tuple[tuple[int, int, str], dict, str]] = []
    reasons: list[str] = []
    for sp in specs:
        if not isinstance(sp, dict):
            continue
        sid = sp.get("specificationId")
        if sid in (None, ""):
            continue
        ok, note = check_spec(specs, str(sid), freed=False, gpus=need_gpus,
                              strict=True, require_zero_queue=require_zero_queue, lang=lang)
        if ok is True:
            avail_n = _opt_int(sp.get("quantityAvailable")) or need_gpus
            amt_n = _opt_int(sp.get("specificationAmount")) or 9999
            cands.append(((max(0, avail_n - need_gpus), amt_n, str(sid)), sp, note))
        else:
            reasons.append(note)
    if not cands:
        return None, reasons[0] if reasons else i18n.t("fleet.spec_pick_nomatch", lang, need=need_gpus)
    cands.sort(key=lambda x: x[0])
    return cands[0][1], cands[0][2]


GRAB_SPEC_TTL = 300


def grab_pool_specs(pool: str, pid: str | int | None, rows: list[dict], now: float,
                    need: int, prefer: str | None, *, sources: dict[str, str] | None = None) -> list[dict] | None:
    """优先采用本轮明确可用的规格。仅单卡允许用同池近期核实的规格补缺，余量一律取本轮。"""
    specs = specs_from_pools(rows, pid)
    if specs and pick_target_spec(specs, need, prefer_spec=prefer)[0]:
        if sources is not None:
            sources[pool] = "coarse"
        return specs
    if need != 1 or pid in (None, "") or not rows:
        return None
    info = pools_info()
    rec = (info.get("pools") or {}).get(pool) or {}
    at = rec.get("specs_at", info.get("t"))
    if str(rec.get("id")) != str(pid) or not at or not 0 <= now - at < GRAB_SPEC_TTL:
        return None
    cached = rec.get("specs") or []
    current = [r for r in rows if isinstance(r, dict) and r.get("poolName") == pool and str(r.get("poolId")) == str(pid)]
    if not current or (not specs and len(current) != 1):
        return None
    merged = []
    for row in specs or current:
        sid = row.get("specificationId")
        if sid in (None, ""):
            sp, _ = pick_target_spec(cached, 1, prefer_spec=prefer)
        else:
            sp = spec_of(cached, str(sid))
        if not sp or (row.get("specificationName") and sp.get("specificationName") != row["specificationName"]):
            return None
        # 已知的排队、禁用和余量变化优先于缓存。
        merged.append({**sp, **{k: row[k] for k in SPEC_FIELDS if row.get(k) not in (None, "")},
                       "quantityAvailable": row.get("quantityAvailable")})
    if not pick_target_spec(merged, 1, prefer_spec=prefer)[0]:
        return None
    if sources is not None:
        sources[pool] = "filled"
    return merged


def charge_specs(specs: list[dict], charged: dict[str, int]) -> None:
    """对同一池的规格快照按规格 ID 扣除本批已提交卡数。"""
    for sp in specs:
        n = charged.get(str(sp.get("specificationId")))
        if n:
            sp["quantityAvailable"] = max(0, (_opt_int(sp.get("quantityAvailable")) or 0) - n)


def fetch_pool_specs(cli: P.Client, pool_id: str | int | None, human: Callable[[], None] = lambda: None, *,
                     pool_rows: list[dict] | None = None, allow_pool_refetch: bool = True) -> list[dict]:
    """只读查询指定池的实时规格。"""
    return pool_specs_with_source(cli, pool_id, human, pool_rows=pool_rows, allow_pool_refetch=allow_pool_refetch)[0]


def pool_specs_with_source(cli: P.Client, pool_id: str | int | None, human: Callable[[], None] = lambda: None, *,
                           pool_rows: list[dict] | None = None, allow_pool_refetch: bool = True) -> tuple[list[dict], str]:
    """精查缺少规格 ID 时优先用已有粗列表，保留证据来源以免重复扣卡。"""
    if pool_id in (None, ""):
        return [], "coarse"
    human()
    specs = cli.specs(pool_id)
    if _has_spec_id(specs):
        return specs, "live"
    if pool_rows is None and allow_pool_refetch:
        human()
        pool_rows = cli.pools()
    return specs_from_pools(pool_rows, pool_id) or specs, "coarse"


def compose(base: dict, name: str, image: str | None, run_cmd: str | None, port: int,
            spec: str | None = None, gpus: int | None = None, *,
            pool_id: str | int | None = None) -> dict:
    """模板作业的克隆配置 → 要提交的配置：改作业名、镜像、启动命令、规格（spec 给了才换，否则沿用原规格），
    可选单容器 GPU 卡数 gpus（缺省沿用模板 allocatedQuantity；显式传入时写入 allocatedQuantity 且保持 machineAmount = 1，#890），
    可选 pool_id 覆盖顶层与角色池 ID（#1098），端口只留 22→port（别的映射在新服务器上可能撞）。"""
    qty = parse_gpus(gpus)
    c = copy.deepcopy(base)
    c["taskName"] = name
    if pool_id not in (None, ""):
        c["poolId"] = pool_id
    if qty is not None:
        c["machineAmount"] = 1
    for role in c.get("cloneTaskRoleVOList") or []:
        if pool_id not in (None, ""):
            role["poolId"] = pool_id
        if image:
            role["imageName"] = image
        if run_cmd:
            role["runCmd"] = run_cmd
        if spec:
            role["specificationId"] = spec
        if qty is not None:
            role["allocatedQuantity"] = qty
        p22 = next((p for p in role.get("cloneTaskHostPortDTOList") or [] if str(p.get("containerPort")) == "22"), None)
        role["cloneTaskHostPortDTOList"] = [{**(p22 or {"environmentPortName": "OTHER"}), "containerPort": "22", "hostPort": str(port)}]
    return c


def summary(c: dict) -> dict:
    role = (c.get("cloneTaskRoleVOList") or [{}])[0]
    return {"name": c.get("taskName"), "image": role.get("imageName"), "run_cmd": role.get("runCmd"), "pool_id": c.get("poolId"),
            "spec": role.get("specificationId"), "gpus": gpus_of_clone(c), "env": c.get("envMap") or None,
            "volumes": [f"{v.get('storagePath')} → {v.get('mountPath')}（{v.get('perm')}）" for v in c.get("cloneStorageVolumeVOList") or []],
            "port": next((p.get("hostPort") for p in role.get("cloneTaskHostPortDTOList") or [] if str(p.get("containerPort")) == "22"), None)}


# ---------- 节点与端口 ----------
def _octet(x: str) -> str:
    return x.rsplit("@", 1)[-1].rsplit(".", 1)[-1]


def ext_host(ip: str | None, cfg: dict) -> str | None:
    """平台给的内网 IP（192.0.2.29）→ 本机连它用的 ssh 目标（root@198.51.100.29）：按已知的服务器与开机参数换算。
    关了机删掉登记的那几台（boot.json 的 dropped 记着 ssh，#632）也算：池里最后一台关了，开新的照样认得出节点。"""
    if not ip:
        return None
    b = load_json(F.state_file("boot.json"), {})
    pairs = [(b[s["id"]]["ip"], s["ssh"]) for s in slots(cfg) if (b.get(s["id"]) or {}).get("ip")]
    pairs += [(e["ip"], d["ssh"]) for e in b.values() if e.get("ip") and (d := e.get("dropped")) and d.get("ssh")]
    for kip, ssh in pairs:
        if kip == ip:
            return ssh
    for kip, ssh in pairs:                     # 同一对网段：前三段换掉、末段照抄
        if _octet(kip) == _octet(ssh):
            return ssh.rsplit(".", 1)[0] + "." + _octet(ip)
    return None


def pool_nodes(cfg: dict, pool: str) -> list[str]:
    """这个池的节点（ssh 目标）：池里登记的服务器、自用主机，以及与平台核对时读回的节点。"""
    ns = [s["ssh"] for s in cfg["servers"] if s["pool"] == pool]
    ns += [h["ssh"] for h in active_hosts() if h.get("platform_pool") == pool and h.get("ssh")]
    for host in (pools_info().get("pools", {}).get(pool) or {}).get("hosts") or []:
        if re.match(r"^\d+\.\d+\.\d+\.\d+$", str(host)):
            ns.append(ext_host(str(host), cfg))
    return list(dict.fromkeys(n for n in ns if n))


def used_ports(cfg: dict, extra: _Endpoints = ()) -> dict[str, set[int]]:
    """登记、平台未登记作业和跨池在途申请的端口。未确定落点时保留整个目标池。"""
    from . import fleetops as FO
    out: dict[str, set[int]] = {}
    pairs = [(s["ssh"], s["port"]) for s in cfg["servers"]]
    pairs += [(h["ssh"], h["port"]) for h in active_hosts() if h.get("platform_job") and h.get("ssh") and h.get("port")]
    for tr in FO.pending_recover_submits(cfg):
        if tr.get("target_port"):
            for node in pool_nodes(cfg, tr["target_pool"]) or ["*"]:
                out.setdefault(node, set()).add(int(tr["target_port"]))
    for node, port in list(pairs) + list(extra):
        if node and port:
            out.setdefault(node, set()).add(int(port))
    return out


def tcp_open(node: str, port: int, timeout: float = 2) -> bool:
    """本机连得上这个端口（有容器或别的服务在听）就算占着；被拒算空闲，超时也算占着（拿不准就不用）。"""
    try:
        socket.create_connection((node.rsplit("@", 1)[-1], int(port)), timeout=timeout).close()
        return True
    except ConnectionRefusedError:
        return False
    except OSError:
        return True


TCP_MAX = 6                   # 一次挑端口最多向节点试连这么多个候选（对节点 sshd 连发新连接会被限流）
TCP_TTL = 600                 # 向导预览里试连的结果缓存这么久：每次 /fleet/plan.json 不再连节点；真提交前（run_swap）另探一次
_TCP: dict[tuple[str, int], tuple[float, bool]] = {}               # {(节点, 端口): (时刻, 占着没有)}


def tcp_cached(node: str, port: int, t: float | None = None, tcp: _Probe = tcp_open) -> bool:
    """预览用的端口试连：TCP_TTL 内同一个 (节点, 端口) 只连一次。"""
    t = time.time() if t is None else t
    c = _TCP.get((node, port))
    if c is None or t - c[0] > TCP_TTL:
        _TCP[(node, port)] = c = (t, tcp(node, port))
    return c[1]


def pick_port(cfg: dict, nodes: list[str], used: dict[str, set[int]], prefer: int | None = None,
              release: _Endpoints = (), tcp: _Probe | None = tcp_open, what: str = "原端口",
              *, lang: str = "zh-CN") -> tuple[int, str]:
    """挑端口，返回 (端口, 为什么选它)。prefer：优先的端口（接替的那台的“原端口”，或 back_port 给的“上次的端口”，说法由 what 给）；
    release：马上要停掉的 (节点, 端口)，不算占用。登记里没占的候选才向节点试连，最多 TCP_MAX 个；都占着就停下报错，不接着扫整段。
    “为什么”只在这里生成，向导预览与真操作（fleetops._new_job）同一句。"""
    lo, hi = cfg.get("port_range") or PORT_RANGE
    if not (P.PORTS[0] <= lo <= hi <= P.PORTS[1]):
        raise P.PlatformError(i18n.t("fleet.port_range_bad", lang, min=P.PORTS[0], max=P.PORTS[1], lo=lo, hi=hi))
    if not nodes:
        raise P.PlatformError(i18n.t("fleet.port_no_nodes", lang))
    rel = {(n, int(p)) for n, p in release}
    cands = ([int(prefer)] if prefer else []) + [p for p in range(lo, hi + 1) if p != prefer]
    tried = []
    for p in cands:
        if not P.PORTS[0] <= p <= P.PORTS[1]:
            continue
        if p in used.get("*", ()) or any(p in used.get(n, set()) and (n, p) not in rel for n in nodes):
            continue
        if len(tried) >= TCP_MAX:
            sep = ", " if lang == "en" else "、"
            raise P.PlatformError(i18n.t("fleet.port_tcp_limit", lang, nodes=sep.join(nodes), tried=sep.join(map(str, tried))))
        tried.append(p)
        if tcp is not None and any((n, p) not in rel and tcp(n, p) for n in nodes):
            continue
        low = i18n.t("fleet.port_lowest", lang, lo=lo, hi=hi)
        return p, (i18n.t("fleet.port_keep", lang, what=what) if p == prefer
                   else i18n.t("fleet.port_fallback", lang, what=what, prefer=prefer, port=p, low=low) if prefer
                   else low)
    sep = ", " if lang == "en" else "、"
    raise P.PlatformError(i18n.t("fleet.port_full", lang, nodes=sep.join(nodes), lo=lo, hi=hi))


def sid_of(node: str, port: str | int) -> str:
    return f"{_octet(node)}-{port}"


# ---------- 合法性 ----------
def _repo_of(image: str) -> tuple[str, str]:
    """192.0.2.20:8888/example-team/ubuntu:demo-tag → ("example-team/ubuntu", "demo-tag")。"""
    path, _, tag = image.rpartition(":")
    parts = path.split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0]):
        parts = parts[1:]
    return "/".join(parts), tag


def find_image(cli: P.Client, image: str, human: Callable[[], None] = lambda: None) -> tuple[bool | None, str]:
    """镜像在不在仓库里：(True/False/None 认不出格式, 说明)。"""
    repo, tag = _repo_of(image)
    rows = cli.image_repos()
    if not rows or not any("depositoryName" in r for r in rows):
        return None, f"镜像仓库列表的格式认不出，没核对 {image}"
    hit = next((r for r in rows if r.get("depositoryName") in (repo, repo.split("/")[-1])
                or str(r.get("depositoryName", "")).endswith("/" + repo)), None)
    if hit is None:
        return False, f"仓库里没有 {repo}"
    repo_id = hit.get("id")
    if repo_id is None or repo_id == "":
        return None, f"仓库 {repo} 缺少 id，没核对 {tag}"
    human()
    tags = cli.image_tags(repo_id)
    if not tags or not any("fullPath" in x or "tagName" in x for x in tags):
        return None, f"{repo} 的标签列表格式认不出，没核对 {tag}"
    if any(x.get("fullPath") == image or x.get("tagName") == tag for x in tags):
        return True, image
    return False, f"{repo} 里没有标签 {tag}"


def check(cli: P.Client, c: dict, human: Callable[[], None] = lambda: None, freed: bool = False,
          freed_gpus: int | None = None, *, specs: list[dict] | None = None,
          strict_spec: bool = False, require_zero_queue: bool = False,
          pool_rows: list[dict] | None = None, allow_pool_refetch: bool = True,
          local_only: bool = False) -> list[dict]:
    """提交前逐项核对（只读）：[{"item", "ok": True/False/None, "note"}]。freed：同池同规格先停一台再开（按 freed_gpus 或默认 1 计入空出卡数）。"""
    s = summary(c)
    out = [{"item": "作业名", "ok": bool(P.NAME_RE.match(s["name"] or "")), "note": s["name"]},
           {"item": "端口", "ok": bool(s["port"]) and P.PORTS[0] <= int(s["port"]) <= P.PORTS[1], "note": f"22→{s['port']}"}]
    roles = [r for r in (c.get("cloneTaskRoleVOList") or []) if isinstance(r, dict)]
    qty_err = None
    has_pos = False
    for role in roles:
        raw_qty = role.get("allocatedQuantity")
        if raw_qty is None:
            continue
        if len(roles) > 1 and _opt_int(raw_qty) == 0:
            continue
        try:
            if (parse_gpus(raw_qty) or 0) >= 1:
                has_pos = True
        except P.PlatformError as x:
            qty_err = str(x)
            break
    if qty_err is None and len(roles) > 1 and any(r.get("allocatedQuantity") is not None for r in roles) and not has_pos:
        qty_err = f"GPU 卡数须在 1–{GPU_MAX} 之间：0"
    if qty_err is not None:
        out.append({"item": "GPU 卡数", "ok": False, "note": qty_err})
        req_gpus = 1
    else:
        req_gpus = s["gpus"]
    pool_id = c.get("poolId")
    if pool_id is None or pool_id == "":
        ok, note = False, "克隆配置缺少资源池 poolId"
    else:
        use_specs = (
            specs
            if specs is not None or local_only
            else fetch_pool_specs(cli, pool_id, human, pool_rows=pool_rows, allow_pool_refetch=allow_pool_refetch)
        )
        ok, note = check_spec(
            use_specs or [],
            s["spec"],
            freed=freed,
            gpus=req_gpus,
            freed_gpus=freed_gpus,
            strict=strict_spec,
            require_zero_queue=require_zero_queue,
        )
    out.append({"item": "规格", "ok": ok, "note": note})
    want = [v.get("storagePath") for v in c.get("cloneStorageVolumeVOList") or []]
    if not all(want):
        out.append({"item": "挂载卷", "ok": False, "note": "克隆配置缺少挂载卷 storagePath"})
    if local_only:
        if not s["image"]:
            out.append({"item": "镜像", "ok": False, "note": "克隆配置缺少镜像"})
        return out
    human()
    vols = cli.volumes()
    paths = {v.get("fullPath") for v in vols}
    if all(want):
        if not vols or not any("fullPath" in v for v in vols):
            out.append({"item": "挂载卷", "ok": None, "note": "存储卷列表格式认不出，没核对"})
        else:
            miss = [w for w in want if w not in paths]
            out.append({"item": "挂载卷", "ok": not miss, "note": "、".join(miss) + " 不是这个账号的" if miss else "、".join(s["volumes"]) or "无"})
    human()
    ok, note = find_image(cli, s["image"] or "", human)
    out.append({"item": "镜像", "ok": ok, "note": note})
    return out


# ---------- 与平台核对时顺带读的 ----------
def _norm_specs(raw: list[dict] | None) -> list[dict]:
    return [{k: x.get(k) for k in SPEC_FIELDS} for x in raw or [] if isinstance(x, dict)]


def _merge_pools(old: dict | None, rows: list[dict] | None, t: float, *,
                 extra_specs: dict[str, list[dict]] | None = None,
                 extra_ids: dict[str, object] | None = None) -> dict:
    """将 cli.pools() 返回行与可选 extra_specs 合并进 pools.json 结构（唯一实现）。
    保留既有 volumes、images、sample 与其他顶层字段；
    当 cli.pools() 成功返回时，未在本次 rows 中出现且 extra_specs 也为空的已知池，其 specs 置为 []（反映暂无可用/可能已满）；
    本次 rows 中出现但未携带规格字段的池保留原有 specs 不清空。"""
    base = copy.deepcopy(old) if isinstance(old, dict) else {}
    pools: dict[str, dict] = {k: copy.deepcopy(v) for k, v in (base.get("pools") or {}).items() if isinstance(v, dict)}
    row_hosts: dict[str, list] = {}
    row_seen: set[str] = set()
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        name = r.get("poolName")
        if not name:
            continue
        row_seen.add(name)
        p = pools.setdefault(name, {"id": None, "hosts": [], "specs": []})
        if r.get("poolId") not in (None, ""):
            if str(p.get("id")) != str(r["poolId"]):
                p["specs"] = []
            p["id"] = r["poolId"]
        if r.get("host"):
            hs = row_hosts.setdefault(name, [])
            if r["host"] not in hs:
                hs.append(r["host"])
    for name, hs in row_hosts.items():
        pools[name]["hosts"] = hs
    for name, pid in (extra_ids or {}).items():
        if name and pid not in (None, ""):
            p = pools.setdefault(name, {"id": pid, "hosts": [], "specs": []})
            if p.get("id") in (None, ""):
                p["id"] = pid
    extra = extra_specs or {}
    for name, raw in extra.items():
        if name and _has_spec_id(raw):
            pools.setdefault(name, {"id": (extra_ids or {}).get(name), "hosts": [], "specs": []})
    for name, p in pools.items():
        raw = extra.get(name)
        if _has_spec_id(raw):
            p["specs"] = _norm_specs(raw)
            p["specs_at"] = t
        else:
            sp = specs_from_pools(rows, p.get("id")) if p.get("id") not in (None, "") else []
            # 仅有粗筛余量时不能把上一轮精查时间刷新为当前时刻。
            p.setdefault("specs_at", base.get("t"))
            if sp and all(x.get("queueNum") is not None and x.get("isSchedule") is not None for x in sp):
                p["specs"] = sp
                p["specs_at"] = t
            elif sp:
                p["specs"] = [{**(spec_of(p.get("specs") or [], x["specificationId"]) or {}),
                               **{k: v for k, v in x.items() if v is not None},
                               "quantityAvailable": x.get("quantityAvailable")} for x in sp]
            elif (rows is not None and name not in row_seen) or (name in extra and raw == []):
                p["specs"] = []
    sample = dict(base.get("sample") or {}) if isinstance(base.get("sample"), dict) else {}
    if rows:
        sample["pool"] = list(rows[:1])
    res = {**base, "t": round(t), "pools": pools}
    if sample:
        res["sample"] = sample
    return res


def merge_pool_rows(rows: list[dict] | None, t: float, *,
                    extra_specs: dict[str, list[dict]] | None = None,
                    extra_ids: dict[str, object] | None = None) -> dict:
    """将 cli.pools() 返回行（及可选 extra_specs）合并进 pools.json 并原子写回（唯一实现，#328）。"""
    res = _merge_pools(pools_info(), rows, t, extra_specs=extra_specs, extra_ids=extra_ids)
    F.state_dir().mkdir(parents=True, exist_ok=True)
    save_json(F.state_file("pools.json"), res)
    return res


def read_pools(cli: P.Client, cfg: dict, human: Callable[[], None], t: float) -> dict:
    """资源池（含节点）、各池规格、存储卷、人用到的镜像仓库标签 → pools.json。每样只读一次，步骤间像人一样停一下。"""
    rows = cli.pools()
    row_ids = {r.get("poolName"): r.get("poolId") for r in rows or []
               if isinstance(r, dict) and r.get("poolName") and r.get("poolId") not in (None, "")}
    extra_specs: dict[str, list[dict]] = {}
    extra_ids: dict[str, object] = {}
    for name in pool_names(cfg):
        pid = row_ids.get(name) or ((ref(name)[1] or {}).get("poolId"))
        if not pid:
            continue
        extra_ids[name] = pid
        human()
        raw = cli.specs(pid)
        if _has_spec_id(raw) or raw == []:
            extra_specs[name] = raw
    human()
    vols = [{"path": v.get("fullPath"), "name": v.get("volumeName")} for v in cli.volumes()]
    human()
    repos = cli.image_repos()
    want = {_repo_of(p["image"])[0] for p in people(cfg).values() if p.get("image")}
    images = {}
    for r in repos:
        repo_id, name = r.get("id"), r.get("depositoryName")
        if repo_id is None or repo_id == "" or not isinstance(name, str) or not name:
            continue
        if name in want or any(name.endswith("/" + w) or w.endswith("/" + name) for w in want):
            human()
            images[name] = [x.get("fullPath") or x.get("tagName") for x in cli.image_tags(repo_id)]
    res = _merge_pools(pools_info(), rows, t, extra_specs=extra_specs, extra_ids=extra_ids)
    res.update(volumes=vols, images=images,
               sample={"pool": list((rows or [])[:1]), "repo": list((repos or [])[:1])})     # 头一行原样留着，接口格式与文档对照用
    F.state_dir().mkdir(parents=True, exist_ok=True)
    save_json(F.state_file("pools.json"), res)
    return res


# ---------- 给页面预览（不连平台） ----------
def settings_of(pp: dict, *, lang: str = "zh-CN") -> tuple[str | None, str | None, str]:
    """要提交的镜像、启动命令与来源：名单里这人的设置；不在名单里（新名字）或还没读到的，按新的人默认。"""
    if pp.get("image"):
        return pp["image"], pp.get("run_cmd"), i18n.t("fleet.src_person", lang)
    d = defaults()
    return d["image"], d["run_cmd"], i18n.t("fleet.src_default", lang)


def preview(cfg: dict, kind: str, sid: str | None = None, person: str | None = None, pool: str | None = None,
            tcp: _Probe = tcp_open, *, account: str | None = None, spec: str | None = None, gpus: str | int | None = None,
            lang: str = "zh-CN") -> dict:
    """向导里的预览：要提交的参数、挑出的端口、可选规格与 GPU 卡数、本地能核对的各项（真正提交前还会连平台再核一次，端口也再探一次）。
    端口试连的结果按 tcp_cached 缓存：页面每改一下就取一次预览，不能每次都去连节点的 sshd。"""
    if kind not in ("open", "swap", "move"):
        raise P.PlatformError(f"不支持这种向导预览：{kind}")
    if kind == "open" and sid:
        raise P.PlatformError(OPEN_POOL_ONLY)
    req_gpus = parse_gpus(gpus)
    srv = {s["id"]: s for s in slots(cfg)}
    old = srv.get(sid) if sid else None
    if old is None and sid:
        raise P.PlatformError(f"组内服务器里没有 {sid}")
    if kind == "move":
        if old is None:
            raise P.PlatformError("换节点要选一台在用的服务器")
    pool = old["pool"] if old else pool
    if not pool:
        raise P.PlatformError("要选资源池")
    spec = (spec or "").strip() or None
    ppl = people(cfg)
    if kind == "move":
        holder = cast(dict, old)["holder"]
        name = roster_name(ppl, holder) or holder
        pp = ppl.get(name) or {}
        mine = bool(cast(dict, old).get("mine"))
    else:
        name = (person or "").strip()     # 换人不默认原来的人
        name = roster_name(ppl, name) or name
        pp = ppl.get(name) or {}
        actor, error = person_of(account)
        if error:
            raise P.PlatformError(error)
        mine = bool(name and actor and name.casefold() == actor.casefold())
        if mine:
            name = cast(str, actor)
            pp = ppl.get(name) or {}
    stopping = bool(old and kind in ("swap", "move"))
    job_n = job_name(name, taken_jobs(cfg, cast(dict, old)["job"] if stopping else None)) if P.NAME_RE.match(name) else name
    job, base, ref_sid = ref(pool, old["id"] if old else None)        # 换人、换节点：先用这台自己的克隆配置
    info = pools_info()
    specs = ((info.get("pools") or {}).get(pool) or {}).get("specs") or []
    orig_spec = summary(base)["spec"] if base else None
    chosen_spec = spec if kind == "move" else (spec or orig_spec)
    job_note = (i18n.t("fleet.note_job_suffix", lang, job=job_n, name=name) if job_n != name else job_n) if name else i18n.t("fleet.note_pick_person", lang)
    items = [{"code": "job", "item": i18n.t("fleet.item_job", lang), "ok": bool(P.NAME_RE.match(name)), "note": job_note}]
    out = {"kind": kind, "pool": pool, "private": is_private(cfg, pool), "person": name, "new_person": name not in ppl, "mine": mine,
           "job": job_n, "ref": ref_sid, "orig_spec": orig_spec, "specs": specs, "checked_at": info.get("t"), "items": items}
    if base is None:
        items.append({"code": "template", "item": i18n.t("fleet.item_template", lang), "ok": False, "note": i18n.t("fleet.note_no_template", lang)})
        return out
    nodes = pool_nodes(cfg, pool)
    release = [(cast(dict, old)["ssh"], cast(dict, old)["port"])] if stopping else []
    prefer = int(old["port"]) if old else back_port(cfg, pool, name)
    try:
        what = i18n.t("fleet.port_prev" if old else "fleet.port_last", lang)
        port, why = pick_port(cfg, nodes, used_ports(cfg), prefer, release, lambda n, p: tcp_cached(n, p, tcp=tcp), what=what, lang=lang)
        items.append({"code": "port", "item": i18n.t("fleet.item_port", lang), "ok": True, "note": i18n.t("fleet.note_port", lang, port=port, why=why)})
    except P.PlatformError as x:
        port = None
        items.append({"code": "port", "item": i18n.t("fleet.item_port", lang), "ok": False, "note": str(x)})
    img, cmd, src = settings_of(pp, lang=lang)
    orig_gpus = gpus_of_clone(base)
    c = compose(base, job_n or "?", img, cmd, port or 0, spec=chosen_spec, gpus=req_gpus if kind == "open" else None)
    same_spec = bool(orig_spec and chosen_spec == orig_spec)
    out.update(summary(c), spec=chosen_spec, spec_name=spec_name(specs, chosen_spec), orig_gpus=orig_gpus, nodes=nodes,
               sid=sid_of(nodes[0], port) if port and len(nodes) == 1 and same_spec else None, image_src=src, job=job_n)
    if kind == "move":
        out["after"] = i18n.t("fleet.after_move_mine" if mine else "fleet.after_move_fleet", lang, id=cast(dict, old)["id"])
    elif mine and old and not old.get("mine"):
        out["after"] = i18n.t("fleet.after_swap_to_mine", lang)
    elif mine and not old:
        # config.add_mine_host 遇到同一 ssh 与端口、已归还的自用主机就恢复那一块（端口沿用上次的、多半落回同一节点时）
        back = next((h["id"] for h in all_hosts() if h.get("returned") and port and int(h.get("port") or 0) == port and h.get("ssh") in nodes), None)
        out["after"] = i18n.t("fleet.after_open_mine_back", lang, back=back) if back else i18n.t("fleet.after_open_mine_new", lang)
    elif mine and old:
        out["after"] = i18n.t("fleet.after_swap_mine_mine", lang)
    elif (old or {}).get("mine"):
        out["after"] = i18n.t("fleet.after_swap_from_mine", lang, holder=cast(dict, old)["holder"], name=name or "？", id=cast(dict, old)["id"])
    elif old and chosen_spec and orig_spec and not same_spec:
        out["after"] = i18n.t("fleet.after_swap_new_spec", lang, id=old["id"])
    known = info.get("images") or {}
    repo, tag = _repo_of(img or "")
    tags = next((v for k, v in known.items() if k == repo or repo.endswith("/" + k) or k.endswith("/" + repo)), None)
    items.append({"code": "image", "item": i18n.t("fleet.item_image", lang),
                  "ok": None if tags is None else any(x in (img, tag) for x in tags),
                  "note": img if tags is None or any(x in (img, tag) for x in tags) else i18n.t("fleet.note_img_missing", lang, tag=tag)})
    if pp.get("slots") and not pp.get("image"):       # 占着服务器、还没读到现有作业的：别默默用默认镜像
        items[-1] = {"code": "image", "item": i18n.t("fleet.item_image", lang), "ok": None, "pending": True,
                     "note": i18n.t("fleet.note_img_pending", lang, name=name, img=img)}
    priv = is_private(cfg, pool)
    q = quota_usage(cfg)
    lim = q["private_max"] if priv else q["public_max"]
    used_gpus = q["private"] if priv else q["public"]
    old_gpus = q["by_id"].get(old["id"], orig_gpus) if stopping and old else 0
    final_gpus = out.get("gpus") or 1
    after = max(0, used_gpus - old_gpus) + final_gpus
    lim_txt = i18n.t("fleet.note_quota_lim", lang, lim=lim) if lim is not None else ""
    items.append({"code": "quota", "item": i18n.t("fleet.item_quota", lang), "ok": lim is None or after <= lim,
                  "note": i18n.t("fleet.note_quota", lang, kind=i18n.t("fleet.pool_private" if priv else "fleet.pool_public", lang),
                                 after=after, lim=lim_txt)})
    if kind == "move" and not chosen_spec:
        items.append({"code": "spec", "item": i18n.t("fleet.item_spec", lang), "ok": False, "note": i18n.t("fleet.note_spec_required", lang)})
    elif kind == "move" and orig_spec and same_spec:
        items.append({"code": "spec", "item": i18n.t("fleet.item_spec", lang), "ok": False,
                      "note": i18n.t("fleet.note_spec_same", lang, spec=spec_name(specs, orig_spec))})
    elif chosen_spec:
        ok, note = check_spec(specs, chosen_spec, freed=bool(stopping and same_spec), cached=True, checked_at=info.get("t"),
                              gpus=out.get("gpus"), freed_gpus=orig_gpus if (stopping and same_spec) else 0, lang=lang)
        items.append({"code": "spec", "item": i18n.t("fleet.item_spec", lang), "ok": ok, "note": note})
    return out
