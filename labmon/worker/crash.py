"""久等后秒崩的限时独占预约。准入仍由 sched.place 判，这里只管归属、收尾和持久化。"""
import json
import os

from . import common as _C
from . import pure as _P
from . import queue as _Q

WAIT_S = 900
SHORT_S = 300
WINDOW_S = 900
EXTEND_S = 600
MAX_STREAK = 2


def active(holds, now):
    return {k: h for k, h in (holds or {}).items() if h.get("crash") and h["until"] > now}


def match(holds, r, now):
    """串行清单换行复用 key，并行清单逐行有 key，均须核对车道和原规格。"""
    if not holds:
        return None
    lane = (r.get("q") or {}).get("key") or r.get("lane") or r.get("key")
    for h in holds.values():
        if (h.get("crash") and h["until"] > now and h["project"] == r.get("project")
                and h["lane"] == lane and h["ngpu"] == r.get("ngpu") and h["excl"] == r.get("excl")
                and r.get("name") in h["names"]):
            return h
    return None


def backfill_limit(holds, x, cards, now, limit, *, live=False):
    """拼卡后只复核用到的预约卡，换卡重试时重新选截止。"""
    if holds:
        own = match(holds, x, now)
        for key, h in holds.items():
            if not h.get("crash") and (not live or key == x.get("key")):
                continue
            if h.get("until") is None or h["until"] <= now:
                continue
            if h is not own and (h["cards"] == ["*"] or x.get("excl") == "host"
                                 or any(c["uuid"] in h["cards"] for c in cards)):
                limit = min(limit, h["until"]) if limit is not None else h["until"]
    return limit


def order(holds, q, rows, now):
    """只提原任务或失败后新增的同规格行，不让原来排在后面的长任务误领预约。"""
    if not holds:
        return rows
    for h in active(holds, now).values():
        if h["lane"] != q["key"] or h["project"] != q["project"]:
            continue
        old = set(h.get("prior", ()))
        chosen = None
        for name, cmd in rows:
            if name in old and name != h["name"]:
                continue
            hint = _Q.row_hints(name, cmd) if isinstance(cmd, str) else cmd
            if hint.get("ngpu") != h["ngpu"] or hint.get("excl") != h["excl"]:
                continue
            if name == h["name"]:
                if not os.path.exists(os.path.join(q["state"], name + ".failed")):
                    chosen = name
                    break
            elif chosen is None:
                chosen = name
        h["names"] = [chosen or h["name"]]
        if chosen:
            rows = sorted(rows, key=lambda row: row[0] != chosen)
    return rows


def _read(p, now):
    data = json.loads(_C.read(p.prev, "{}", strict=True))
    return active(data.get("holds"), now), data.get("streak", {})


def _write(p, holds, streak):
    _C.write(p.prev, json.dumps({"holds": holds, "streak": streak}, ensure_ascii=False))


def restore(worker, now):
    """原子文件可直接读。只替换修复预约，正常排空预约由 load_prev 和 admit 维护。"""
    sig = _P.file_sig(worker.p.prev)
    if sig and sig == getattr(worker, "_crash_sig", None):
        return
    try:
        holds, worker.crash_streak = _read(worker.p, now)
        worker._crash_sig = sig
    except (OSError, ValueError) as err:
        worker.wlog("修复预约暂时无法读取：%s" % err)
        worker.crash_streak = {}
        return
    for key in list(worker.excl_hold):
        if worker.excl_hold[key].get("crash"):
            del worker.excl_hold[key]
    worker.excl_hold.update(holds)


def settled(worker, j, rc, end, elapsed):
    """仅接受已提交结果。共享清单锁重试仍按进程结束时刻起算。"""
    if (j.get("fenced") or j.get("void") or j.get("gang_stop") or j.get("stopping")
            or j.get("timeout_hit") or (j.get("killing") and j["killing"].get("kind") != "orphan")
            or _C.is_hold(j["name"]) or rc is None):
        return
    q, project = j["q"], j["project"]
    lane = q["key"]
    key = project + "/" + lane
    try:
        rc = int(rc)
    except ValueError:
        return
    reset = rc == 0 or elapsed > SHORT_S
    ngpu = len(j["gpus"])
    if reset:
        if key not in worker.crash_streak:
            return
    elif ((ngpu < 2 and j.get("excl") != "host")
          or not j.get("had_excl") and j["t0"] - j.get("since", j["t0"]) < WAIT_S):
        return
    now = _C.time.time()
    if not reset and worker.crash_streak.get(key, 0) >= MAX_STREAK:
        return
    prior = [] if reset else [n for n, _ in _Q.list_jobs(dict(q))]
    with _C.flock(worker.p.prev, required=True):
        holds, streak = _read(worker.p, now)
        if reset:
            streak.pop(key, None)
        elif streak.get(key, 0) < MAX_STREAK and end + WINDOW_S > now:
            streak[key] = streak.get(key, 0) + 1
            ident = _P.CRASH_PREFIX + os.urandom(8).hex()
            holds[ident] = dict(crash=True, id=ident, project=project, lane=lane, queue=q["jobs"],
                                name=j["name"], names=[j["name"]], prior=prior,
                                cards=["*"] if j.get("excl") == "host" else list(j["gpus"]),
                                ngpu=ngpu, excl=j.get("excl"), since=j.get("since", j["t0"]),
                                start=end, until=end + WINDOW_S, extensions=0)
        else:
            return
        _write(worker.p, holds, streak)
    worker.crash_streak = streak
    worker.excl_hold.update(holds)


def take(holds, job, now):
    """只有实际或推演确认启动后才从相应快照取走预约。"""
    h = match(holds, job, now)
    return holds.pop(h["id"]) if h else None


def consume(worker, job, now):
    """本机已启动或确认同伴已启动。预约文件异常不能打断已启动任务的记账。"""
    h = take(worker.excl_hold, job, now)
    if h:
        try:
            change(worker.p, h["project"], h["id"], False)
        except (OSError, ValueError) as err:
            worker.wlog("释放修复预约失败：%s" % err)


def consume_started(worker, q, rows, claims):
    """同伴认领的 PID 为 0 时尚未确认启动，继续保留。"""
    if not claims or not worker.excl_hold:
        return
    now = _C.time.time()
    wanted = {n for h in active(worker.excl_hold, now).values() if h["lane"] == q["key"] for n in h["names"]}
    started = wanted.intersection(c[0] for c in claims if c[1] > 0)
    if started:
        for name, cmd in rows:
            if name in started:
                consume(worker, _Q.queue_req(q, _Q.job_of(name, cmd)), now)


def change(p, project, ident, extend):
    """override 与成功启动共用锁内核验。旧页面或重放命令不能改动后一次预约。"""
    with _C.flock(p.prev, required=True):
        now = _C.time.time()
        holds, streak = _read(p, now)
        h = holds.get(ident)
        if not h or h["project"] != project:
            return False, "修复预约不存在、已到期或已使用"
        if extend:
            if h["extensions"]:
                return False, "修复缓冲期只能延长一次"
            h.update(extensions=1, until=h["start"] + WINDOW_S + EXTEND_S)
            msg = "修复缓冲期已延长至 " + _C.now_str(h["until"])[11:16]
        else:
            del holds[ident]
            msg = "已释放修复预约"
        _write(p, holds, streak)
        return True, msg


def room_entry(h):
    if h.get("crash"):
        return {k: v for k, v in h.items() if k != "prior"}
    return {"cards": list(h["cards"]), "until": h["until"] and round(h["until"])}


def public(holds, now):
    """只发布简要归属与时限，清单行集合留在本机。"""
    return _P.crash_views([{k: h[k] for k in ("id", "project", "queue", "name", "ngpu", "excl", "start", "until", "extensions")}
                           for h in active(holds, now).values()], now)
