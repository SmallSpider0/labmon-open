"""worker 保活停启、看门狗（watchdogs / freeze / thaw）与借来主机（guest）逻辑。"""
import glob
import json
import os
import re
import signal
import subprocess

from . import common as _C
from . import measure as _M
from . import pure as _P
from .pure import script_arg

def ka_log_time(ts):
    """ka.sh 日志行开头的时刻（date -Iseconds，带时区）换成 epoch 秒；不带时区的按本机时区；认不出为 None（复用 worker.pure.parse_iso_time）。"""
    return _P.parse_iso_time(ts)


# ---- 保活看门狗：会把 worker 停掉的 GPU 保活又拉起来的进程（借来的主机上暂停，还卡时恢复）----
KA_REF = re.compile(r"(?i)keep_?alive\w*\.(?:py|sh)\b|\bka\.sh\b")   # 提到保活程序：train_keep_alive.py、keepalive_guard.sh、ka.sh 这类文件名


LOOP_RE = re.compile(r"\bwhile\b|\buntil\b|\bsleep\b|\bwatch\b|schedule\.every")  # 在循环里、隔一会儿再看


GPU_RE = re.compile(r"nvidia-smi|pynvml|gpustat|nvitop")                   # 盯着 GPU


WATCH_SKIP = ("ka.sh", "gpu_queue.sh", "labmon_worker.py", "fleet_guard.sh")   # labmon 自己的：保活停启入口、旧队列、worker、保活守护


WATCH_EVERY = 600        # 借来的主机多久找一遍看门狗


SURE_WAIT = "；确定的：要卡时它把保活拉起来就暂停，还卡时恢复"   # 找到、还没暂停的确定的看门狗（frozen.json 的 seen）后面接的说明（#31）


LOCK_WAIT_S = 60         # 看门狗一直持着平时不持的锁这么久：记一次事件（照样不暂停，#38）


FIGHT_S = 3600           # 保活被重开的次数按这么久算（状态的 kafight、看板告警）


KA_STUCK_S = 120         # 要卡时停保活连着失败这么久（且至少两次）算 worker 停不了它：ka_stuck 事件、状态的 keepalive.stuck（#102）


KA_LOG_LAG = (-5, 30)    # ka.sh 记 RESTORED 的时刻比保活进程启动晚多少秒（它起来后最多等 20 秒才记；前后各留余量）：ka_caller 按它认这台的那条


CRON = ("/etc/crontab", "/etc/cron.d", "/var/spool/cron")   # cron 在跑时看这些定时任务里有没有拉起保活的（暂停不了，只提醒）


def head(path, n=65536):
    """文件的前 n 字节（文字）；读不到为空串。"""
    try:
        with open(path, "rb") as f:
            return f.read(n).decode(errors="replace")
    except OSError:
        return ""


def proc_args(pid):
    """进程的参数列表与工作目录（读 PROC）；读不到为 ([], "")。"""
    try:
        with open(os.path.join(_C.PROC, str(pid), "cmdline"), "rb") as f:
            args = [x.decode(errors="replace") for x in f.read().split(b"\0")]
    except OSError:
        return [], ""
    while args and not args[-1]:
        args.pop()
    try:
        cwd = os.readlink(os.path.join(_C.PROC, str(pid), "cwd"))
    except OSError:
        cwd = ""
    return args, cwd


def refs(text, *dirs):
    """文字里提到的 .sh / .py 脚本的内容（写了绝对路径的按路径，否则在 dirs 里按文件名找），各取前 64 KB，最多 8 个：
    看门狗常是一个循环脚本去调另一个拉起保活的脚本。"""
    out, seen = [], set()
    for d0, name in re.findall(r"((?:/[\w.-]+)*/)?([\w.-]+\.(?:sh|py))\b", text):
        if name in seen or len(seen) >= 8:
            continue
        seen.add(name)
        for path in [d0 + name] * bool(d0) + [os.path.join(d, name) for d in dirs if d]:
            if os.path.isfile(path):
                out.append(head(path))
                break
    return "\n".join(out)


def script_of(args, cwd, pid=None):
    """shell 或 python 进程在跑什么：(脚本路径、-c、-s 或 -m 模块, 文字)。文字是命令行、脚本内容（前 64 KB）和它直接调到的脚本（refs）；
    不是这两种解释器、交互 shell 与 REPL 为 None。脚本文件已被删掉的，bash 还开着它（fd 255），给了 pid 就从那里读。"""
    sa = script_arg(args, cwd)
    if not sa:
        return None
    what, i = sa
    line = " ".join(args)
    if what == "-c":
        return "-c", line + "\n" + refs(args[i] if i < len(args) else "", cwd)
    if what == "-s" or what.startswith("-m "):
        return what, line
    py = os.path.basename(args[0]).startswith("python")
    text = head(what) or (head(os.path.join(_C.PROC, str(pid), "fd", "255")) if pid and not py else "")
    return what, line + "\n" + text + "\n" + refs(text, os.path.dirname(what), cwd)


def ka_owned(args, cwd, ka_full):
    """ka.sh 认得、停得了的保活（与 ka.sh 的 ka_procs 同一条规则，#29、#105；两份：worker 不 import 本包，tests/test_ka.py 核对结论一致）：python 跑的，命令行里写着 ka_full（AGRI_KA_DIR/AGRI_KA_SCRIPT）这个完整路径，
    或跑的脚本（相对路径按进程工作目录还原）解开符号链接后就是它：先 cd 进保活目录、用 train_keep_alive.py、./train_keep_alive.py 起的也算。
    cwd 读不到（进程没了）的相对路径认不出。"""
    if not args or not re.match(r"python[\d.]*$", os.path.basename(args[0])):
        return False
    if ka_full in " ".join(args):
        return True
    sa = script_arg(args, cwd or "")
    return bool(sa and sa[0].startswith("/") and os.path.realpath(sa[0]) == os.path.realpath(ka_full))


def ours(pid):
    """labmon 自己起的（保活守护在后台盯着的 bash 带 ST=/tmp/labmon-guard.state，worker 调 ka.sh 带 KA_CALLER=labmon-worker:…）。"""
    return "labmon-guard" in (_C.proc_env(pid, "ST") or "") or (_C.proc_env(pid, "KA_CALLER") or "").startswith("labmon")


def wd_text(ws):
    """看门狗列成一句：PID 123（bash keepalive_final_check.sh：拉起了保活）、…"""
    return "、".join("PID %d（%s：%s）" % (w["pid"], w["cmd"] if len(w["cmd"]) <= 80 else w["cmd"][:77] + "…", w["why"]) for w in ws)


def ka_card_stuck(stuck, card_idx=None):
    """某张物理卡上的保活是否处于“worker 停不了（keepalive.stuck）”态（唯一实现，#889）：
    Worker.snapshot、fit.fit_snapshot、forecast.room_run_snap、Worker.assign_pool_holds 与 ka_lines 共用。
    - stuck 为空返回 False；
    - stuck 带非空 gpus 列表（多卡逐卡口径）时，仅当 card_idx 命中或 card_idx 未知（None）返回 True；
    - stuck 不带 gpus（单卡或旧版 status.json）时保守返回 True。"""
    if not isinstance(stuck, dict) or not stuck:
        return False
    if card_idx is None:
        return True
    gs = stuck.get("gpus")
    if isinstance(gs, (list, tuple, set)) and gs:
        return card_idx in gs
    return True


def ka_lines(st):
    """status.json 里这台的 GPU 保活说成几句（#61、#889；`labmon worker status` 与看板的 `labmon status` 共用）：在跑的（几点起、
    nvidia-smi 里的 PID 与卡、占多少显存；要卡时 worker 停不了它的照实写，keepalive.stuck，多卡标明具体卡号）、停着的（worker 为要卡的任务停的；多卡部分卡已停在在跑行末注明）、没在跑又不拉起的原因、借来的主机上 ka.sh 停不了的、
    近 1 小时被拉起几次。归属取状态里 gpu_procs 的 owner 与 ka（sample 经 gpu_owners、ka_owned 认的），这里不另判；PID 写宿主机的（nvidia-smi 列的那个）。"""
    idx = {g["uuid"]: g["i"] for g in (st.get("info") or {}).get("gpus") or [] if "uuid" in g}
    ka = st.get("keepalive") or {}

    def procs(gs):
        by = {}
        for g in gs:
            by.setdefault(g.get("hpid"), []).append(g)
        return "；".join("PID %s%s，卡 %s 占 %.1f GiB" % (hp, "（容器内 %s）" % v[0]["pid"] if v[0].get("pid") not in (None, hp) else "",
                                                       ",".join(str(idx.get(g.get("uuid"), "?")) for g in v), sum(g.get("mb") or 0 for g in v) / 1024)
                        for hp, v in by.items())
    out = []
    mine = [g for g in st.get("gpu_procs") or [] if g.get("owner") == "keepalive"]
    if mine:
        t0 = min((g["t0"] for g in mine if g.get("t0")), default=None)
        stuck = ka.get("stuck")              # worker 要卡时停不了它（Worker.ka_note，#102）：不说“自动停”
        stuck_gs = stuck.get("gpus") if isinstance(stuck, dict) and stuck.get("gpus") else None
        if stuck:
            prefix = "；卡 %s 上 worker 要卡时停它没停成" % ",".join(str(i) for i in stuck_gs) if stuck_gs else "；worker 要卡时停它没停成"
            tail = "%s（%s，%s 起 %d 次），和任务同卡分算力、占着显存" % (prefix, stuck["why"], _C.now_str(stuck["t0"])[5:16], stuck["n"])
        elif ka.get("ctl"):
            tail = "；有任务要卡时 worker 自动停"
        elif ka.get("ctl") is False:
            tail = "；这台没配 ka.sh，worker 不停它"
        else:
            tail = ""
        # 多卡部分卡在保活、其余卡因有任务已停保活时注明已停卡号（单卡或不带 ka_stop_gpus 时原文不变）
        stop_map = st.get("ka_stop_gpus")
        if isinstance(stop_map, dict) and stop_map:
            mine_cards = {idx.get(g.get("uuid")) for g in mine if g.get("uuid") in idx}
            stopped_only = sorted(int(k) for k in stop_map if str(k).isdigit() and int(k) not in mine_cards)
            if stopped_only:
                tail += "；卡 %s 有任务已停保活" % ",".join(str(i) for i in stopped_only)
        out.append("GPU 保活：在跑%s：%s%s" % ("（%s 起）" % _C.now_str(t0)[5:16] if t0 else "", procs(mine), tail))
    elif st.get("ka_stop") is not None:
        out.append("GPU 保活：停着（%s有任务要卡；卡空下来后 worker 再拉起）" % ("worker %s 停的，" % _C.now_str(st["ka_stop"])[5:16] if st["ka_stop"] else ""))
    elif ka.get("why"):
        out.append("GPU 保活：没在跑，没有任务要卡，但%s，不拉起" % ka["why"])
    elif ka.get("ctl"):
        out.append("GPU 保活：没在跑（卡连着空两轮后 worker 拉起）")
    ext = [g for g in st.get("gpu_procs") or [] if g.get("ka")]
    if ext:
        out.append("对方的保活（ka.sh 停不了，这几张卡不放）：" + procs(ext))
    if st.get("kafight"):
        out.append("GPU 保活 %d 小时内被拉起 %d 次（最近 %s）：%s" % (FIGHT_S // 3600, st["kafight"]["n"], _C.now_str(st["kafight"]["t"])[5:16], st["kafight"]["who"]))
    return out


def watchdogs(procs, skip):
    """找会把保活又拉起来的进程（看门狗）。procs 是 scan_procs 的结果，skip 是不算的 PID（labmon 的任务、worker 自己、用着 GPU 的）。
    确定的（sure）：保活的父进程（脚本）、保活的上级进程或同一会话里提到保活程序的，以及提到保活程序又在循环里的；
    可能的（maybe）：只提到保活程序、没见循环的，保活更上级的进程，循环盯着 GPU 的，提到保活程序的 1 号进程（暂停不了），
    cron 在跑时定时任务里提到保活程序的（暂停不了），以及够得上确定、但下面在跑程序的（python 或 skip 里用着 GPU 的：
    对方的实验队列跑完一批再拉保活，暂停它会耽误对方后面的实验）。只看 shell 与 python 跑的脚本，交互 shell 与二进制程序不算。
    1 号进程不算保活的上级：ka.sh 拉起的保活脱离后父进程就成了它（平台容器的 1 号是 sh -c "… && sleep infinity"）。
    返回 (sure, maybe)，每项 {pid, start, cmd, cwd, why}。"""
    info = {pid: proc_args(pid) for pid in procs}
    keep = [pid for pid, (args, _) in info.items()
            if args and re.match(r"python[\d.]*$", os.path.basename(args[0])) and any("keep_alive" in a for a in args[1:])]
    up, ses, kids = {}, {}, {}             # 保活的上级进程（PID → 第几级）、与保活同一会话的、各进程的子进程
    for pid, p in procs.items():
        kids.setdefault(p["ppid"], []).append(pid)

    def running(pid):
        """pid 下面在跑的程序（python 或 skip 里的）：第一个的 PID，没有为 None。保活连同它的整棵子树不算
        （DataLoader 用 spawn 起的子进程命令行不带 keep_alive，不跳过整棵会把拉起保活的看门狗降成可能的）。"""
        todo = list(kids.get(pid, []))
        while todo:
            x = todo.pop()
            if x in keep:
                continue
            a = info.get(x, ([], ""))[0]
            if x in skip or a and re.match(r"python[\d.]*$", os.path.basename(a[0])):
                return x
            todo += kids.get(x, [])
        return None
    for k in keep:
        x, n = procs[k]["ppid"], 1
        while x in procs and x != 1 and n <= 20:
            up.setdefault(x, (n, k))
            x, n = procs[x]["ppid"], n + 1
        if procs[k]["sid"] != k:
            ses.update({pid: k for pid, p in procs.items() if p["sid"] == procs[k]["sid"]})
    sure, maybe = [], []
    for pid in sorted(procs):
        if pid in skip or pid in keep:
            continue
        args, cwd = info[pid]
        sc = script_of(args, cwd, pid)
        if not sc or os.path.basename(sc[0]) in WATCH_SKIP or any(n in " ".join(args) for n in ("labmon_worker.py", "fleet_guard.sh")):
            continue
        ref, loop = bool(KA_REF.search(sc[1])), bool(LOOP_RE.search(sc[1]))
        n, k = up.get(pid, (0, None))
        why = ("拉起了保活（PID %d 的父进程）" % k if n == 1 and not sc[0].startswith("-m") else
               "是保活（PID %d）的上级进程，提到保活程序" % k if n and ref else
               "与保活（PID %d）在同一会话里，提到保活程序" % ses[pid] if pid in ses and ref else
               "提到保活程序，在循环里" if ref and loop else None)
        maybe_why = ("是保活（PID %d）的上级进程" % k if n else "提到保活程序，没见循环" if ref else
                     "在循环里盯着 GPU" if loop and GPU_RE.search(sc[1]) else None)
        if not (why or maybe_why) or ours(pid):
            continue
        w = {"pid": pid, "start": _C.pstart(pid), "cmd": " ".join(args)[:200], "cwd": cwd}
        r = running(pid) if why else None
        if pid == 1:
            maybe.append(dict(w, why="容器的 1 号进程，" + (why or maybe_why) + "（暂停不了）"))
        elif r:
            maybe.append(dict(w, why="%s，但下面在跑 PID %d（%s），暂停会耽误对方，没动" % (why, r, " ".join(info[r][0])[:60])))
        else:
            (sure if why else maybe).append(dict(w, why=why or maybe_why))
    cron = [pid for pid, p in procs.items() if p["comm"] in ("cron", "crond", "supercronic")]
    if cron:
        for path in CRON:
            for f in [path] if os.path.isfile(path) else sorted(glob.glob(os.path.join(path, "*")) + glob.glob(os.path.join(path, "*", "*"))):
                for ln in head(f).splitlines():
                    if KA_REF.search(ln) and not ln.lstrip().startswith("#"):
                        maybe.append({"pid": cron[0], "start": _C.pstart(cron[0]), "cmd": ln.strip()[:200], "cwd": f,
                                      "why": "cron 定时任务（%s）提到保活程序（暂停不了）" % f})
    return sure, maybe


def held_locks(pid):
    """进程此刻持着的文件锁（读 PROC/locks，#38）：{"主:次:inode": 文件路径（读不到为 None）}。FLOCK、POSIX 锁按持有者 PID 认；
    OFD 锁不属于单个进程（PID 写 -1），按它开着的文件（PROC/<pid>/fd）认；在等的（"->"）与租约不算。读不到 PROC/locks 为 None。
    PID 是读这个 /proc 的 PID 命名空间里的（Linux 4.9 起按命名空间过滤），worker 与看门狗在同一个容器里，对得上。"""
    try:
        with open(os.path.join(_C.PROC, "locks")) as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    fds, d = {}, os.path.join(_C.PROC, str(pid), "fd")
    try:
        names = os.listdir(d)
    except OSError:
        names = []
    for n in names:
        try:
            st = os.stat(os.path.join(d, n))
            fds["%02x:%02x:%d" % (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)] = os.readlink(os.path.join(d, n))
        except OSError:
            continue
    out = {}
    for ln in lines:
        x = ln.split()
        if len(x) < 6 or x[1] not in ("FLOCK", "POSIX", "OFDLCK"):
            continue
        if x[4] == str(pid) or x[4] == "-1" and x[5] in fds:
            out[x[5]] = fds.get(x[5])
    return out


def lock_text(locks):
    """锁住的文件列成一句（有路径写路径，没有写 inode）。"""
    return "、".join(sorted(v or "inode " + k for k, v in locks.items()))


def lock_base(seen):
    """frozen.json 的 seen 里记过平时持的锁的看门狗：{(pid, start): 那一项}（locks、locks_t 见 Worker.note_seen）。"""
    return {(w["pid"], w["start"]): w for w in seen if "locks" in w}


def load_frozen(p):
    """frozen.json：{"frozen": 暂停着的看门狗, "seen": 找到了、没动的（可能的、下面在跑程序的，或确定的但还没把保活拉起来过：why 接 SURE_WAIT）}；
    确定的带 locks：它平时一直持着的文件锁（held_locks 的键，每次找到与上次的取交集，Worker.note_seen）；第一份是保活刚被拉起时记的
    另带 locks_t（那一刻）。暂停着的不带（停着拿不了新锁，不再看）。没有或写坏了当作都空。"""
    try:
        d = json.loads(_C.read(p.frozen, "{}") or "{}")
    except ValueError:
        d = {}
    return {"frozen": d.get("frozen") or [], "seen": d.get("seen") or []}


def freeze(p, ws=(), seen=None):
    """暂停看门狗（SIGSTOP）并记进 frozen.json，还卡时 thaw 恢复。保活真被拉起来时才调（ka_restarted）；
    已暂停过的再发一次（被人恢复后又拉起了保活），不重复记。返回这次停住的。seen 给了就换掉找到了、没动的那份（已暂停的不再列）。"""
    with _C.flock(p.frozen):
        d = load_frozen(p)
        old = {(w["pid"], w["start"]) for w in d["frozen"]}
        done = []
        for w in ws:
            try:
                os.kill(w["pid"], signal.SIGSTOP)
            except OSError:
                continue
            done.append(w)
            if (w["pid"], w["start"]) not in old:
                d["frozen"].append(dict(w, t=round(_C.time.time())))
                old.add((w["pid"], w["start"]))
        if seen is not None:
            d["seen"] = [w for w in seen if (w["pid"], w["start"]) not in old]
        _C.write(p.frozen, json.dumps(d, ensure_ascii=False))
    return done


def thaw(p):
    """恢复暂停的看门狗（SIGCONT；PID 已被复用的不碰），清空 frozen.json。返回一句话，没暂停过的为空串。"""
    with _C.flock(p.frozen):
        back, gone = [], []
        for w in load_frozen(p)["frozen"]:
            ok = w["start"] is not None and _C.pstart(w["pid"]) == w["start"]
            try:
                if ok:
                    os.kill(w["pid"], signal.SIGCONT)
            except OSError:
                ok = False
            (back if ok else gone).append(w)
        if os.path.exists(p.frozen):
            os.remove(p.frozen)
    return "；".join(x for x in ["看门狗：恢复了 " + wd_text(back) if back else "",
                                ("看门狗：" if not back else "") + "已不在 " + "、".join("PID %d" % w["pid"] for w in gone) if gone else ""] if x)


def gpu_owners(apps, procs, owner, ka_full=None, no_ka=False):
    """GPU 进程的归属（gp）：nvidia-smi 给的宿主机 PID 经 /proc/<pid>/sched 对回容器 PID（scan_procs 的 hpid），再看它属于哪个任务
    （owner {pid: 任务}）、是不是保活（命令行里有 keep_alive），都不是的算 labmon 之外的。
    ka_full（借来的主机上给）：ka.sh 认的保活脚本。ka.sh 认不出（ka_owned：不是 python 跑它，相对路径按工作目录还原后也不是它）的保活
    worker 停不了（other，ka 为真）：那张卡不放；它整棵进程树不算对方的用量（sample 里扣，#37）。
    no_ka（#224 自动接入的组员服务器 LABMON_NO_KA=1）：worker 不接管保活，容器内所有非 labmon 进程（含用户自开保活）均归为 other，
    如实扣减显存/内存/CPU 并在独占检查中避让，不强行抢卡、不停保活。"""
    by_hpid = {p["hpid"]: pid for pid, p in procs.items() if p["hpid"]}
    gp = []
    for hp, mb, uu in apps:
        cp = by_hpid.get(hp)
        j = owner.get(cp)
        args, cwd = proc_args(cp) if not j and cp is not None else ([], "")
        keep = (not no_ka) and any("keep_alive" in a for a in args)
        ext = keep and ka_full is not None and not ka_owned(args, cwd, ka_full)
        gp.append({"hpid": hp, "pid": cp, "mb": mb, "uuid": uu, "comm": procs[cp]["comm"] if cp in procs else None,
                   "owner": "job" if j else "keepalive" if keep and not ext else "other", "ka": ext,
                   "job": j["name"] if j else None, "project": j.get("project") if j else None, "_j": j})
    return gp


def guest_ram_hi(ram_keep):
    """借来的主机：对方内存触发退让的滞回上限（GiB），超出 keep["ram"] + max(0.5, 0.1 * keep["ram"]) 才计入连续确认。"""
    return ram_keep + max(_C.GUEST_RAM_HYST_MIN, _C.GUEST_RAM_HYST_FRAC * ram_keep)


def guest_cpu_hi(cpu_keep):
    """借来的主机：对方 CPU 触发退让的滞回上限（核），超出 keep["cpu"] + max(0.5, 0.2 * keep["cpu"]) 才计入连续确认。"""
    return cpu_keep + max(_C.GUEST_CPU_HYST_MIN, _C.GUEST_CPU_HYST_FRAC * cpu_keep)


class KeepaliveMixin:

    # ---- 保活（逐卡统一口径：1 卡与 N 卡走同一套卡集合逻辑，闲哪张保哪张，#889）----
    def ka_cards(self):
        """当前主机可见的物理 GPU 序号有序列表；尚未采样到卡时回退重启前卡列表（_ka_prev_cards）或 [0]。"""
        gs = sorted({int(g["i"]) for g in (self.info.get("gpus") or []) if isinstance(g, dict) and g.get("i") is not None})
        if gs:
            return gs
        prev = getattr(self, "_ka_prev_cards", None)
        return list(prev) if prev else [0]

    def _ka_uuid_map(self):
        return {g["uuid"]: int(g["i"]) for g in (self.info.get("gpus") or []) if isinstance(g, dict) and g.get("uuid") and g.get("i") is not None}

    def _ka_idx_to_uuid(self):
        return {int(g["i"]): g["uuid"] for g in (self.info.get("gpus") or []) if isinstance(g, dict) and g.get("uuid") and g.get("i") is not None}

    @property
    def ka_off(self):
        return bool(self.ka_stop_by)

    @ka_off.setter
    def ka_off(self, val):
        if val:
            if not self.ka_stop_by:
                t = self._ka_stop_t
                self.ka_stop_by = {i: t for i in self.ka_cards()}
        else:
            self.ka_stop_by = {}

    @property
    def ka_stop_t(self):
        return max(self.ka_stop_by.values()) if self.ka_stop_by else self._ka_stop_t

    @ka_stop_t.setter
    def ka_stop_t(self, val):
        t = float(val or 0.0)
        self._ka_stop_t = t
        if self.ka_stop_by:
            for k in list(self.ka_stop_by):
                self.ka_stop_by[k] = t

    @property
    def ka_idle(self):
        return max(self.ka_idle_by.values(), default=0)

    @ka_idle.setter
    def ka_idle(self, val):
        v = int(val or 0)
        if v <= 0:
            self.ka_idle_by = {}
        else:
            self.ka_idle_by = {i: v for i in self.ka_cards()}

    @property
    def ka_fail(self):
        if not self.ka_fails:
            return None
        if len(self.ka_fails) == 1:
            return next(iter(self.ka_fails.values()))
        vals = list(self.ka_fails.values())
        return {"t0": min(f["t0"] for f in vals), "n": max(f["n"] for f in vals),
                "why": vals[0]["why"], "said": any(f.get("said") for f in vals)}

    @ka_fail.setter
    def ka_fail(self, val):
        if val is None:
            self.ka_fails = {}
        elif isinstance(val, dict):
            gs = val.get("gpus")
            if isinstance(gs, (list, tuple)) and gs:
                base = {k: v for k, v in val.items() if k != "gpus"}
                self.ka_fails = {int(i): dict(base) for i in gs if isinstance(i, int) or str(i).isdigit()}
            else:
                self.ka_fails = {self.ka_cards()[0]: val}

    @property
    def ka_mine(self):
        if not self.ka_mine_by:
            return None
        first_k = min(self.ka_mine_by)
        m = self.ka_mine_by[first_k]
        base = {"g": m["g"], "born": m["born"], "t": m["t"]}
        if len(self.ka_cards()) <= 1 and len(self.ka_mine_by) == 1:
            return base
        return dict(base, by_gpu={str(k): {"g": v["g"], "born": v["born"], "t": v["t"]} for k, v in sorted(self.ka_mine_by.items())})

    @ka_mine.setter
    def ka_mine(self, val):
        if not val or not isinstance(val, dict):
            self.ka_mine_by = {}
            return
        bg = val.get("by_gpu")
        if isinstance(bg, dict) and bg:
            out = {}
            for k, v in bg.items():
                if str(k).isdigit() and isinstance(v, dict) and {"g", "born"} <= set(v):
                    out[int(k)] = {"g": int(v["g"]), "born": v["born"], "t": v.get("t")}
            self.ka_mine_by = out
        elif {"g", "born"} <= set(val):
            self.ka_mine_by = {self.ka_cards()[0]: {"g": int(val["g"]), "born": val["born"], "t": val.get("t")}}
        else:
            self.ka_mine_by = {}

    def ka_mine_pgids(self):
        """全部由 worker 自己拉起、此刻仍记在册的保活进程组 ID 集合（send_signal / _pgrp_alive 保护全卡保活）。"""
        return {int(v["g"]) for v in self.ka_mine_by.values() if isinstance(v, dict) and v.get("g")}

    def ka(self, action, gpus=None):
        """跑 ka.sh 的一个动作（可选传物理卡索引列表 gpus），返回 CompletedProcess（stdout 是文字：status 打印 `<gpu> <pgid>`，
        running 打印保活的进程组）。stop 另收下标准错误（停不下来时写进原因，ka_note，#102）；别的动作不收：start 起的保活进程会继承管道，run 就等不到头。"""
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}   # 保活用 py38，不能继承项目的补装包
        env["KA_CALLER"] = "labmon-worker:" + self.host
        env["KA_ENV"] = _C.KA_ENV
        cmd = ["bash", _C.KA_SH, action]
        if gpus is not None:
            cmd += [str(int(i)) for i in sorted({int(x) for x in gpus})]
        return subprocess.run(cmd, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE if action == "stop" else subprocess.DEVNULL, text=True)

    def ka_stop(self, gpus=None):
        """ka.sh stop [gpu...]：停了返回 None，没停成返回原因（退出码与它的报错末行）。"""
        r = self.ka("stop", gpus=gpus)
        tail = ((r.stderr or "").strip().splitlines() or [""])[-1][:200]
        return None if r.returncode == 0 else "ka.sh stop 退出码 %d%s" % (r.returncode, "：" + tail if tail else "")

    def ka_note(self, why, gpus=None):
        """逐卡记录停保活结果（keepalive / ka_stop_for_launch 调，#102、#889）：why 为 None 是指定卡已停下或保活不在，否则是没停成的原因。
        单卡或某张卡连着没停成满 KA_STUCK_S、至少两次算停不了：记一条 ka_stuck 事件（哪个保活、占多少、要谁处理），状态的 keepalive.stuck
        给 ka_lines、看板告警、fit 与推演照实说、仅对卡住的卡照它一直占着算。worker 照旧每轮再停；任务之间的空档不清（同一段只记一次），停下了、保活没了才清。"""
        target = sorted(self.ka_cards()) if gpus is None else sorted({int(i) for i in gpus})
        if not target:
            return
        now = _C.time.time()
        single_host = len(self.ka_cards()) <= 1
        if why is None:
            cleared = [(i, self.ka_fails.pop(i)) for i in target if i in self.ka_fails]
            if cleared:
                t0 = min(f["t0"] for _, f in cleared)
                n = max(f["n"] for _, f in cleared)
                cs = [i for i, _ in cleared]
                tag = "" if single_host or len(cs) == len(self.ka_cards()) else "（卡 %s）" % ",".join(str(i) for i in cs)
                self.wlog("GPU 保活%s停下了（之前从 %s 起 %d 次没停成）" % (tag, _C.now_str(t0)[5:16], n))
            return
        if any(i not in self.ka_fails or self.ka_fails[i]["why"] != why for i in target):
            tag = "" if single_host or len(target) == len(self.ka_cards()) else "（卡 %s）" % ",".join(str(i) for i in target)
            self.wlog("停 GPU 保活%s没停成：%s" % (tag, why))
        newly = []
        for i in target:
            f = self.ka_fails.get(i)
            if f is None:
                f = self.ka_fails[i] = {"t0": now, "n": 0, "why": why, "said": False}
            else:
                f["why"] = why
            f["n"] += 1
            if not f["said"] and f["n"] >= 2 and now - f["t0"] >= KA_STUCK_S:
                f["said"] = True
                newly.append(i)
        if newly:
            t0 = min(self.ka_fails[i]["t0"] for i in newly)
            n = max(self.ka_fails[i]["n"] for i in newly)
            idx = self._ka_uuid_map()
            ka_all = [g for g in self.gp if g["owner"] == "keepalive"]
            ka_hit = [g for g in ka_all if idx.get(g.get("uuid")) in newly] or ka_all
            which = "、".join("PID %d，卡 %s 占 %.1f GiB" % (g["hpid"], idx.get(g.get("uuid"), "?"), g["mb"] / 1024) for g in ka_hit) or "保活"
            self.event("ka_stuck", "要卡时停 GPU 保活没停成（%s，从 %s 起 %d 次）：保活（%s）和任务同卡分算力、占着显存，放卡与推演都照它一直占着算，"
                       "worker 每轮再停；%s" % (why, _C.now_str(t0)[5:16], n, which,
                                             "请对方停掉它或查 ka.sh" if self.guest() else "请查 ka.sh"))

    def ka_stuck(self):
        """worker 要卡时停不了的保活（ka_note 判的，记过事件的那段）：单卡为 {t0, n, why}，多卡另带 gpus（卡号有序列表）；没有为 None。状态的 keepalive.stuck。"""
        stuck = {i: f for i, f in sorted(self.ka_fails.items()) if f.get("said")}
        if not stuck:
            return None
        vals = list(stuck.values())
        whys = []
        for f in vals:
            if f["why"] not in whys:
                whys.append(f["why"])
        out = {"t0": min(f["t0"] for f in vals), "n": max(f["n"] for f in vals), "why": "；".join(whys)}
        if len(self.ka_cards()) > 1:
            out["gpus"] = sorted(stuck)
        return out

    def ka_card_reclaimable(self, card_idx, stuck=None):
        """某张卡上的可控保活此刻在真放行快照中是否允许预先加回显存/从独占 gp 中忽略（唯一实现，snapshot 与 ka_stop_for_launch 共用，#889）：
        未配置保活目录、已进入 ka_stuck 或近期停保活失败尚未清零（ka_fails）的卡一律不可乐观回收。"""
        if not self.ka_reg:
            return False
        ks = self.ka_stuck() if stuck is None else stuck
        if ka_card_stuck(ks, card_idx):
            return False
        if card_idx is None:
            return not self.ka_fails
        return card_idx not in self.ka_fails

    def _ka_prune_mine(self, by):
        """对照当前实测保活表 by 清理已消失或出生时钟对不上的 self.ka_mine_by 记录。"""
        if not self.ka_mine_by:
            return
        if not by:
            self.ka_mine_by = {}
            return
        live_all = {pg for d in by.values() for pg in d}
        for idx, m in list(self.ka_mine_by.items()):
            pg = m.get("g")
            ok_card = (idx in by and pg in by[idx]) or ("*" in by and pg in by["*"]) or (pg in live_all and not any(isinstance(k, int) for k in by))
            if not (ok_card and _C.pstart(pg) == m.get("born")):
                self.ka_mine_by.pop(idx, None)

    def ka_groups_by_gpu(self):
        """按物理卡查询当前在跑的保活进程组：{gpu_idx | '*': {pgid: 组长启动时刻}}，无保活为 None。
        优先调新版 ka.sh status；旧版 ka.sh / 测试桩不支持 status 时透明回退 ka.sh running（归入 '*'）。
        测试打桩覆盖 ka_groups 时亦兼容透传。"""
        if "ka_groups" in self.__dict__ or type(self).ka_groups is not KeepaliveMixin.ka_groups:
            g = self.ka_groups()
            if g is None:
                return None
            if isinstance(g, dict):
                return {"*": g}
            return {"*": {int(x): None for x in g}}
        r = self.ka("status")
        by = None
        parsed = False
        if r.returncode == 1 and not (r.stdout or "").strip():
            by, parsed = None, True
        elif r.returncode == 0 and (r.stdout or "").strip():
            tmp = {}
            for ln in r.stdout.splitlines():
                ps = ln.split()
                if len(ps) >= 2 and (ps[0].isdigit() or ps[0] == "*") and ps[1].isdigit():
                    key = int(ps[0]) if ps[0].isdigit() else "*"
                    pg = int(ps[1])
                    tmp.setdefault(key, {})[pg] = _C.started_at(pg)
            if tmp:
                by, parsed = tmp, True
        if not parsed:
            r2 = self.ka("running")
            if r2.returncode == 0:
                gs = {int(g): _C.started_at(int(g)) for g in r2.stdout.split() if g.isdigit()}
                by = {"*": gs}
            else:
                by = None
        self._ka_prune_mine(by)
        return by

    @staticmethod
    def _ka_on_cards(by, cards):
        """从 ka_groups_by_gpu 结果中取出落在 cards 上的卡与进程组：(命中的卡集合, {pgid: t0}, 是否含未分卡 '*')。"""
        if by is None:
            return set(), {}, False
        cset = set(cards)
        hit = set()
        groups = {}
        has_unscoped = "*" in by
        if has_unscoped:
            hit |= cset
            groups.update(by["*"])
        for c in cset:
            if c in by:
                hit.add(c)
                groups.update(by[c])
        return hit, groups, has_unscoped

    def _ka_drop_gp(self, cards):
        """成功停掉 cards 上保活后，从本轮内存态 gp / gprocs 移除对应卡的 keepalive 项，防止同轮后续放行重复回收显存。"""
        if not cards:
            return
        all_set = set(self.ka_cards())
        if len(all_set) <= 1 or set(cards) >= all_set:
            drop_u = None
        else:
            i2u = self._ka_idx_to_uuid()
            drop_u = {i2u[c] for c in cards if c in i2u}
            if not drop_u:
                return
        self.gp = [g for g in self.gp if not (g.get("owner") == "keepalive" and (drop_u is None or g.get("uuid") in drop_u))]
        self.gprocs = [g for g in self.gprocs if not (g.get("owner") == "keepalive" and (drop_u is None or g.get("uuid") in drop_u))]

    def ka_groups(self):
        """保活在跑时为 {进程组: 组长的启动时刻（epoch 秒，读不到为 None）}（兼容全部既有调用方），没在跑为 None。"""
        by = self.ka_groups_by_gpu()
        if by is None:
            return None
        out = {}
        for d in by.values():
            out.update(d)
        return out

    def ka_mark(self, target_gpus=None):
        """ka.sh start 退出 0 之后：按卡核对每张卡上此刻只有一个保活进程组、且 events.log 里它的 RESTORED 是这台 worker 记的
        （ka_caller，调用者 labmon-worker:<主机>），才记成自己开的（ka_mine_by[gpu]：进程组与组长出生时钟）。
        退出 0 也可能是别人刚开了一个（start 见已在跑就不起），所以不凭退出码认。"""
        by = self.ka_groups_by_gpu()
        if not by:
            return
        me = "labmon-worker:" + self.host
        if list(by.keys()) == ["*"]:
            gs = by["*"]
            if len(gs) == 1 and self.ka_caller(gs) == me:
                g = next(iter(gs))
                born = _C.pstart(g)
                if born is not None:
                    idx = sorted(target_gpus)[0] if target_gpus else self.ka_cards()[0]
                    self.ka_mine_by[idx] = {"g": g, "born": born, "t": round(gs[g] or _C.time.time())}
            return
        check = sorted(target_gpus) if target_gpus is not None else sorted(k for k in by if isinstance(k, int))
        for idx in check:
            gs = by.get(idx)
            if gs and len(gs) == 1 and self.ka_caller(gs, gpu=idx, since=self.ka_stop_by.get(idx, 0.0)) == me:
                g = next(iter(gs))
                born = _C.pstart(g)
                if born is not None:
                    self.ka_mine_by[idx] = {"g": g, "born": born, "t": round(gs[g] or _C.time.time())}

    def ka_stop_for_launch(self, sel_cards, excl=None, gpus_buf=None, apps_buf=None):
        """任务放行前精准停掉即将占用卡的 GPU 保活（#889）：
        - 仅停本次选中的卡（excl == 'host' 时停全卡），绝不干扰其余闲卡正在运行的保活；
        - 单卡或已在 gpu_state 中停净的卡直接短路、零额外 ka.sh 调用；
        - 成功停下后同步清理内存态 self.gp / apps_buf 并刷新 gpus_buf 实测空闲；
        - 凡停前尚未处于 ka_stuck（且非本轮 gpu_state 已试停失败而未在快照回收）的目标卡，只要停保活失败（无论是否刚达到 ka_stuck 门槛），
          一律返回 (原因, False) 拒绝沿用停止前可能虚增显存/过滤 gp 的快照放行，下轮按更新后的实测显存与 stuck 状态重评防 OOM。"""
        if not self.ka_reg:
            return None
        all_cards = self.ka_cards()
        all_set = set(all_cards)
        if excl == "host":
            target = set(all_set)
        else:
            target = {int(c["i"]) for c in (sel_cards or ()) if isinstance(c, dict) and c.get("i") is not None} & all_set
        if not target:
            return None
        u2i = self._ka_uuid_map()
        has_live_gp = any(g.get("owner") == "keepalive" and (len(all_set) <= 1 or u2i.get(g.get("uuid")) in target) for g in self.gp)
        if target <= set(self.ka_stop_by) and not has_live_gp:
            return None
        pidf = os.path.join(self.ka_reg, "pid")
        if _C.read(pidf) != str(os.getpid()):
            os.makedirs(self.ka_reg, exist_ok=True)
            _C.write(pidf, str(os.getpid()))
        ks_before = self.ka_stuck()
        tried = getattr(self, "_ka_tried_fail", None)
        if tried is None:
            tried = self._ka_tried_fail = set()
        by = self.ka_groups_by_gpu()
        hit_cards, _, has_unscoped = self._ka_on_cards(by, target)
        # 停前已进入 ka_stuck 或本轮 gpu_state 已试停失败的卡，snapshot 未回收其显存且未从独占 gp 剔除，无需在此重复阻塞停保活
        stop_cards = {c for c in hit_cards if not ka_card_stuck(ks_before, c) and c not in tried}
        still_stuck = hit_cards - stop_cards
        now = _C.time.time()
        single_host = len(all_set) <= 1
        if stop_cards:
            stop_arg = None if (single_host or has_unscoped or stop_cards == all_set) else sorted(stop_cards)
            why = self.ka_stop(stop_arg)
            self._ka_stop_t = now
            if why is None:
                if single_host or stop_cards == all_set:
                    self.wlog("停 GPU 保活")
                else:
                    self.wlog("放行前停 GPU 保活（卡 %s）" % ",".join(str(i) for i in sorted(stop_cards)))
                for c in target - still_stuck:
                    self.ka_stop_by[c] = now
                    self.ka_idle_by[c] = 0
                    self.ka_why_by.pop(c, None)
                self.ka_note(None, gpus=sorted(stop_cards))
                self._ka_drop_gp(stop_cards)
                if apps_buf is not None:
                    i2u = self._ka_idx_to_uuid()
                    drop_u = None if (single_host or stop_cards == all_set) else {i2u[c] for c in stop_cards if c in i2u}
                    apps_buf[:] = [g for g in apps_buf if not (g.get("owner") == "keepalive" and (drop_u is None or g.get("uuid") in drop_u))]
                if gpus_buf is not None:
                    fresh_g = _M.query_gpus(mps_vram_gb=self._mps_vram_gb)
                    if fresh_g:
                        gpus_buf[:] = fresh_g
            else:
                for c in stop_cards:
                    self.ka_stop_by.pop(c, None)
                tried.update(stop_cards)
                self.ka_note(why, gpus=sorted(stop_cards))
                return ("放行前停卡 %s 保活失败（%s），下一轮按实测显存重评" % (",".join(str(i) for i in sorted(stop_cards)), why), False)
        else:
            for c in target - still_stuck:
                self.ka_stop_by.setdefault(c, self._ka_stop_t)
                self.ka_idle_by[c] = 0
                self.ka_why_by.pop(c, None)
        return None

    def keepalive(self, need_gpu):
        """逐卡保活状态机（#889）：1 卡与 N 卡统一走卡集合路径，闲哪张保哪张。
        need_gpu 可为 bool（兼容单卡与旧调用）或需要停保活的物理卡号集合 set/list/tuple。"""
        if not self.ka_reg:
            return
        all_cards = self.ka_cards()
        all_set = set(all_cards)
        if isinstance(need_gpu, (set, list, tuple)):
            need_set = {int(i) for i in need_gpu} & all_set
        elif need_gpu:
            need_set = set(all_set)
        else:
            need_set = set()
        idle_set = all_set - need_set
        single_host = len(all_cards) <= 1
        u2i = self._ka_uuid_map()
        i2u = self._ka_idx_to_uuid()
        now = _C.time.time()

        pidf = os.path.join(self.ka_reg, "pid")
        if need_set:
            if _C.read(pidf) != str(os.getpid()):
                os.makedirs(self.ka_reg, exist_ok=True)
                _C.write(pidf, str(os.getpid()))
        else:
            if os.path.exists(pidf):
                os.remove(pidf)

        # 不再需要停保活的卡退出 ka_stop_by；需要停保活的卡清零空闲计数
        for c in idle_set:
            self.ka_stop_by.pop(c, None)
        if not self.ka_stop_by:
            self.ka_wait = None
        for c in need_set:
            self.ka_idle_by[c] = 0
            self.ka_why_by.pop(c, None)

        by = None
        by_loaded = False

        # 1. 有任务/已锁卡需求（need_set）：每轮必查，被外部拉起立刻停并按需触发看门狗冻结
        if need_set:
            by = self.ka_groups_by_gpu()
            by_loaded = True
            hit_cards, hit_groups, has_unscoped = self._ka_on_cards(by, need_set)
            if hit_cards:
                restarted = sorted(c for c in hit_cards if c in self.ka_stop_by)
                if restarted:
                    if has_unscoped:
                        r_groups = hit_groups
                    else:
                        r_groups = {}
                        for c in restarted:
                            r_groups.update(by.get(c) or {})
                    if self.ka_restarted(r_groups, cards=restarted):
                        self.ka_why = None
                        return               # 看门狗正持着平时不持的锁：这一轮不停保活，下一轮再看
                stop_arg = None if (single_host or has_unscoped or hit_cards == all_set) else sorted(hit_cards)
                why = self.ka_stop(stop_arg)
                self._ka_stop_t = now
                if why is None:
                    if single_host or hit_cards == all_set:
                        self.wlog("停 GPU 保活")
                    else:
                        self.wlog("停 GPU 保活（卡 %s）" % ",".join(str(i) for i in sorted(hit_cards)))
                    for c in hit_cards:
                        self.ka_stop_by[c] = now
                    self._ka_drop_gp(hit_cards)
                    if stop_arg is None:
                        by = None
                    elif by is not None:
                        for c in hit_cards:
                            by.pop(c, None)
                        if not by:
                            by = None
                else:
                    for c in hit_cards:
                        self.ka_stop_by.pop(c, None)
                    tried = getattr(self, "_ka_tried_fail", None)
                    if tried is None:
                        tried = self._ka_tried_fail = set()
                    tried.update(hit_cards)
                self.ka_note(why, gpus=sorted(hit_cards))
            quiet_need = sorted(need_set - hit_cards)
            if quiet_need:
                if not hit_cards and self.ka_wait and any(c in self.ka_stop_by for c in quiet_need):
                    self.ka_gone()
                for c in quiet_need:
                    self.ka_stop_by.setdefault(c, self._ka_stop_t)
                    stop_t_c = self.ka_stop_by.get(c, 0.0)
                    uu = i2u.get(c)
                    # ka.sh 说没在跑、GPU 上却有它管的保活（ka_owned）：同样停不了。刚停下的那一分钟里 nvidia-smi 可能还列着正在退出的，不算
                    if now - stop_t_c > 60:
                        mine_c = ["PID %d" % g["hpid"] for g in self.gp
                                  if g["owner"] == "keepalive" and (single_host or not uu or g.get("uuid") == uu)]
                    else:
                        mine_c = []
                    self.ka_note("ka.sh running 说没在跑，GPU 上却有它管的保活（%s）" % "、".join(mine_c) if mine_c else None, gpus=[c])

        if not idle_set:
            self.ka_why = None
            return

        # 2. 空闲卡（idle_set）：按 KA_CHECK_S 节流检查让路与逐卡拉起（闲哪张保哪张）
        if now - self.ka_checked < _C.KA_CHECK_S:
            return
        self.ka_checked = now
        if not by_loaded:
            by = self.ka_groups_by_gpu()

        idle_running, _, idle_unscoped = self._ka_on_cards(by, idle_set)
        unacct = self.other.get("unacct") or {}
        yield_cards = {}
        for c in sorted(idle_running):
            uu = i2u.get(c)
            busy_c = [_C.gp_label(g) for g in self.gp
                      if g["owner"] != "keepalive" and (single_host or not uu or not g.get("uuid") or g.get("uuid") == uu)]
            if uu and (unacct.get(uu) or {}).get("busy"):
                busy_c.append(unacct[uu]["why"])
            elif single_host and not uu:
                busy_c += [v["why"] for v in unacct.values() if v.get("busy")]
            if busy_c:
                yield_cards[c] = busy_c
        if yield_cards:
            yc = sorted(yield_cards)
            stop_arg = None if (single_host or idle_unscoped or set(yc) == all_set) else yc
            why = self.ka_stop(stop_arg)
            if single_host:
                who_s = "、".join(yield_cards[yc[0]])
                self.wlog("GPU 上有了 %s，停保活让路" % who_s + ("" if why is None else "，没停成（%s）" % why))
            else:
                who_s = "；".join("卡 %d：%s" % (c, "、".join(yield_cards[c])) for c in yc)
                self.wlog("GPU 上有了 %s，停对应卡保活让路" % who_s + ("" if why is None else "，没停成（%s）" % why))
            self.ka_note(why, gpus=yc)
            if why is None:
                self._ka_stop_t = now
                self._ka_drop_gp(yc)
                idle_running -= set(yc)
            for c in yc:
                self.ka_idle_by[c] = 0
                self.ka_why_by.pop(c, None)

        # 仍在正常保活中的闲卡：清零空闲待启计数与阻塞原因
        for c in idle_running - set(yield_cards):
            self.ka_idle_by[c] = 0
            self.ka_why_by.pop(c, None)

        # 停不了的保活在空闲卡上消失了（有人停了）：清掉，免得一直误报、下一段失败沿用旧起点（#102）
        for c in sorted(idle_set):
            if c in self.ka_fails:
                uu = i2u.get(c)
                if not any(g["owner"] == "keepalive" and (single_host or not uu or g.get("uuid") == uu) for g in self.gp):
                    self.ka_note(None, gpus=[c])

        # 还没在跑保活的闲卡：逐卡检查是否有别的队列/进程/外部占卡，连续两轮空则一次性批量拉起
        need_start = sorted(idle_set - idle_running - set(yield_cards))
        if need_start:
            others = self.ka_others()
            patched_apps = _M.gpu_apps() if _M.gpu_apps is not _M._ORIG_GPU_APPS else None
            live_procs, procs_ok = ([], True) if patched_apps is not None else _M.gpu_procs(with_ok=True)
            # 仅当本机已知有 GPU（info.gpus 非空）时，nvidia-smi 查询失败才保守阻止拉起保活；
            # 尚未采到卡（如无 nvidia-smi 的离线测试环境）沿用旧版 gpu_apps() 空列表口径。
            if not procs_ok and not self.info.get("gpus"):
                procs_ok = True
            pids_by_card = {}
            for hp, _, uu in live_procs:
                ci = u2i.get(uu) if uu else None
                pids_by_card.setdefault(ci, []).append(str(hp))
            ready = []
            for c in need_start:
                uu = i2u.get(c)
                if patched_apps is not None:
                    apps_c = list(patched_apps)
                else:
                    apps_c = sorted(set(pids_by_card.get(c, []) + pids_by_card.get(None, [])))
                ext_c = []
                if uu and (unacct.get(uu) or {}).get("busy"):
                    ext_c.append(unacct[uu]["why"])
                elif single_host and not uu:
                    ext_c = [v["why"] for v in unacct.values() if v.get("busy")]
                why_c = ("别的队列登记在跑（%s）" % ", ".join(others) if others else
                         "还有进程在用 GPU（PID %s）" % ", ".join(apps_c) if apps_c else
                         "、".join(ext_c) if ext_c else
                         "查不到 GPU 进程状态" if not procs_ok else None)
                if why_c:
                    if self.ka_why_by.get(c) != why_c:
                        if single_host:
                            self.wlog("没有任务要卡，但%s，不拉起保活" % why_c)
                        else:
                            self.wlog("卡 %d 没有任务要卡，但%s，不拉起保活" % (c, why_c))
                    self.ka_idle_by[c] = 0
                    self.ka_why_by[c] = why_c
                else:
                    self.ka_why_by.pop(c, None)
                    self.ka_idle_by[c] = self.ka_idle_by.get(c, 0) + 1
                    if self.ka_idle_by[c] >= 2:
                        ready.append(c)
            if ready:
                start_arg = None if (single_host and ready == [0]) else ready
                rc = self.ka("start", start_arg).returncode
                if single_host:
                    self.wlog("拉起 GPU 保活" + ("" if rc == 0 else "失败（退出码 %d）" % rc))
                else:
                    self.wlog("拉起 GPU 保活（卡 %s）" % ",".join(str(i) for i in ready) + ("" if rc == 0 else "失败（退出码 %d）" % rc))
                # 多卡批量启动即使部分卡失败返回非零，仍经 ka_mark 核对并登记本次已成功拉起的卡（ka_mark 按实测进程与日志核对，不凭退出码）
                self.ka_mark(ready)
                for c in ready:
                    self.ka_idle_by[c] = 0
                    self.ka_why_by.pop(c, None)

        if self.ka_why_by:
            uniq = list(dict.fromkeys(self.ka_why_by.values()))
            if single_host or (len(uniq) == 1 and set(self.ka_why_by) >= idle_set):
                self.ka_why = uniq[0]
            else:
                self.ka_why = "；".join("卡 %d：%s" % (c, w) for c, w in sorted(self.ka_why_by.items()))
        else:
            self.ka_why = None

    def ka_others(self):
        """别的登记着在跑的队列（旧 gpu_queue.sh 等，退出时会无条件 ka.sh start）。"""
        return [os.path.basename(os.path.dirname(f)) for f in glob.glob(os.path.join(os.path.dirname(self.ka_reg), "*", "pid"))
                if _C.read_pid(f) != os.getpid() and _C.alive(_C.read_pid(f), ("gpu_queue", "labmon_worker"))]

    def watch_scan(self):
        """在这台上找看门狗（watchdogs）：跳过 labmon 的任务、worker 自己和用着 GPU 的（保活除外）。"""
        skip = self.mine | {os.getpid()} | {g["pid"] for g in self.gp if g["pid"] and g["owner"] != "keepalive"}
        return watchdogs(self.procs or _M.scan_procs(), skip)

    def ka_caller(self, groups, gpu=None, since=None):
        """这台此刻在跑的保活（groups：ka_groups 给的 {进程组: 组长的启动时刻}）是谁经 ka.sh 拉起的：events.log 里 ka.sh 记的 RESTORED 的调用者
        （没写 KA_CALLER 的是 ?）；不是经 ka.sh 拉起的为 None。events.log 在共享盘上、各容器的 ka.sh 都写这一份、行里不带主机（#123），
        所以只认这三条都对得上的：进程组是 groups 里的；时刻（带时区）不早于上次停保活；组长的启动时刻读得到时，时刻落在它之后
        KA_LOG_LAG 以内（ka.sh 起来后最多等 20 秒才记，不同容器的 PID 很小、常撞号）。带卡号时亦核对卡号一致。有几条取最近的。"""
        try:
            with open(self.ka_ev, "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 8192))
                lines = f.read().decode(errors="replace").splitlines()
        except (OSError, TypeError):
            return None
        min_t = (self.ka_stop_by.get(gpu, self._ka_stop_t) if gpu is not None else self.ka_stop_t) if since is None else since
        for ln in reversed(lines):
            ts, _, rest = ln.partition(" ")
            m = re.match(r"RESTORED 进程组 (\d+)", rest)
            t = ka_log_time(ts) if m else None
            if t is None or t < min_t - 1 or int(m.group(1)) not in groups:
                continue
            if gpu is not None:
                mc = re.search(r"；卡 (\d+)；", rest)
                if mc and int(mc.group(1)) != gpu:
                    continue
            t0 = groups[int(m.group(1))]
            if t0 is None or t0 + KA_LOG_LAG[0] <= t <= t0 + KA_LOG_LAG[1]:
                return rest.rpartition("调用者 ")[2].strip() or "?"
        return None

    def ka_restarted(self, groups, cards=None):
        """要卡的这段里保活停过又被拉起来了（groups：此刻在跑的保活，ka_groups 给的；cards：受影响卡号列表，可选）：找是谁（ka.sh 记的调用者、看门狗），记事件；借来的主机上这时才暂停确定的看门狗
        （平时只列出来，见 watch）；在跑的受影响卡独占任务的队列日志里记一笔（同卡上保活的那段也记在它用量记录的 with_gpu 里）。
        借来的主机上确定的看门狗正持着平时不持的文件锁（lock_busy）时这一轮不暂停、返回 True，keepalive 也不停保活：
        它多半正在拉起保活、持着对方 run/start 共用的锁，暂停了锁就一直占到还卡（#38）。等它放了再暂停，事件只记一次。"""
        if self.ka_others():
            self.ka_wait = None
            return False                          # 旧 gpu_queue.sh 退出时会无条件拉起，不算打架
        now = _C.time.time()
        sure, maybe = self.watch_scan()
        waited = None
        if self.guest():
            busy, due = self.lock_busy(sure, maybe, now)
            if busy:
                text = "；".join("PID %d %s" % (w["pid"], "还没记过它平时持的锁" if x is None else "正持着 " + lock_text(x) if x else
                                                "平时持的锁是保活刚被拉起时第一次记的，等它放下一把或满 %d 秒" % LOCK_WAIT_S) for w, x in busy)
                if not self.ka_wait:
                    self.ka_wait = {"t0": now, "said": False, "groups": groups, "cards": list(cards) if cards else None}   # 推迟中保活自己没了（ka_gone）时按这份认调用者
                    self.wlog("GPU 保活被拉起，看门狗 %s：这一轮先不暂停、不停保活，下一轮再看" % text)
                elif not self.ka_wait["said"] and now - self.ka_wait["t0"] >= LOCK_WAIT_S:
                    self.ka_wait["said"] = True
                    self.event("watchdog", "看门狗一直持着平时不持的锁已 %d 秒（%s）：不暂停它（暂停会把对方的锁一直占到还卡），"
                               "保活停不下来、和任务同卡，每轮照旧再看" % (now - self.ka_wait["t0"], text))
                return True
            if self.ka_wait:
                waited = now - self.ka_wait["t0"]
        self.ka_wait = None
        frozen = freeze(self.p, sure, maybe) if self.guest() else []
        cgpu = cards[0] if cards and len(cards) == 1 else None
        caller = self.ka_caller(groups, gpu=cgpu)
        self.ka_fought(now, "；".join(x for x in [
            "ka.sh 记的调用者 %s" % caller if caller else "不是经 ka.sh 拉起的",
            "暂停了看门狗 %s，还卡时恢复" % wd_text(frozen) if frozen else "看门狗多半是 %s" % wd_text(sure) if sure else "",
            "" if not frozen or waited is None else
            "推迟 %d 秒：%s 平时持的锁是保活刚被拉起时第一次记的，满 1 分钟没少，到点暂停" % (waited, "、".join("PID %d" % w["pid"] for w in due)) if due else
            "等它放了平时不持的锁才暂停（推迟 %d 秒）" % waited,
            "可能有关：%s" % wd_text(maybe) if maybe else "", "没找到拉起它的进程" if not (sure or maybe) else ""] if x), cards=cards)
        return False

    def ka_gone(self):
        """推迟暂停看门狗（ka_wait）时保活自己没了（例如同卡显存不够、CUDA OOM）：推迟到此为止，这次被拉起照样记一次；看门狗没暂停。"""
        cards = self.ka_wait.get("cards")
        cgpu = cards[0] if cards and len(cards) == 1 else None
        now, caller = _C.time.time(), self.ka_caller(self.ka_wait["groups"], gpu=cgpu)
        waited, self.ka_wait = now - self.ka_wait["t0"], None
        self.ka_fought(now, "；".join(x for x in ["ka.sh 记的调用者 %s" % caller if caller else "不是经 ka.sh 拉起的",
                                                   "等看门狗放了平时不持的锁时（推迟 %d 秒）保活自己退了，看门狗没暂停" % waited] if x), "它自己退了", cards=cards)

    def ka_fought(self, now, who, how="已停", cards=None):
        """保活被拉起这一次记下来：近 FIGHT_S 秒的次数、状态的 kafight、受影响卡上在跑的独占任务的队列日志、“保活被拉起”事件。how：保活后来怎样了。"""
        self.ka_hits = [t for t in self.ka_hits if t > now - FIGHT_S] + [now]
        self.fight = {"t": round(now), "who": who}
        hit_u = ({self._ka_idx_to_uuid().get(c) for c in cards} - {None}) if cards else None
        for j in self.running.values():
            if j.get("excl") and j.get("q"):
                if hit_u and j.get("excl") != "host" and j.get("gpus") and not (set(j["gpus"]) & hit_u):
                    continue
                self.qlog(j["q"], "%s 运行中 GPU 保活被拉起过一次（%s），%s；这段的计时可能受了影响" % (j["name"], who, how))
        self.event("ka_fight", "GPU 保活在任务运行中被拉起（%d 小时内第 %d 次），%s；%s" % (FIGHT_S // 3600, len(self.ka_hits), how, who))

    def lock_busy(self, sure, maybe, t):
        """确定的看门狗里这一轮还不能暂停的 busy：[(看门狗, x)]。x 为多出来的锁 {键: 路径}：此刻持着平时不持的文件锁；
        None：还没记过它平时持的锁（上次找过之后才出现）；{}：平时持的锁是要卡这段里第一次记的（locks_t，那时它可能正拉回保活、持着锁），
        这次没比那份少、又不到 LOCK_WAIT_S。平时持的锁是 frozen.json 里 seen 的 locks（note_seen 记，同一进程每次与上次取交集；
        BOB 的 watchdog 一生持着自己的单例锁，所以不能“持锁就不暂停”）。此刻一把锁都不持的、已暂停的（停着拿不了新锁，freeze 对它只是
        再发一次 SIGSTOP）不看；读不到 PROC/locks 的不算（照旧暂停）。有要等的就顺手把这次读到的记进 seen（没记过的记下第一份，带上 t）。
        另返回 due：放过的里头因 locks_t 满 LOCK_WAIT_S、到点放过的（这次推迟的期间那份还在起作用），事件里不写成“等它放了锁”。"""
        d = load_frozen(self.p)
        base, held = lock_base(d["seen"]), {(w["pid"], w["start"]) for w in d["frozen"]}
        now = {w["pid"]: held_locks(w["pid"]) for w in sure}
        t0 = self.ka_wait["t0"] if self.ka_wait else t
        busy, due = [], []
        for w in sure:
            cur, prev = now[w["pid"]], base.get((w["pid"], w["start"]))
            if not cur or (w["pid"], w["start"]) in held:
                continue
            if prev is None:
                busy.append((w, None))
                continue
            extra = {k: v for k, v in cur.items() if k not in prev["locks"]}
            same = not extra and len(cur) == len(prev["locks"]) and prev.get("locks_t")
            if extra or same and t - prev["locks_t"] < LOCK_WAIT_S:
                busy.append((w, extra))
            elif same and prev["locks_t"] + LOCK_WAIT_S > t0:
                due.append(w)
        if busy:
            self.note_seen(sure, maybe, now, t)
        return busy, due

    def note_seen(self, sure, maybe, now=None, t=None):
        """找到的看门狗记进 frozen.json 的 seen（已暂停的不再列）：确定的 why 接 SURE_WAIT，带上它平时持的锁 locks（这次读到的与上次记的取交集，
        只出现过一次的筛掉；读不到 PROC/locks 的沿用上次的）。now 是已读好的 {pid: held_locks}。t 给了是要卡这段里（保活被拉起时的 lock_busy，
        或保活已被 worker 停着时的 watch：看门狗这时可能正拉回保活、持着锁）：这时才第一次记的带上 locks_t = t（lock_busy 据此等它放下一把），之后沿用。"""
        now = now or {w["pid"]: held_locks(w["pid"]) for w in sure}
        base = lock_base(load_frozen(self.p)["seen"])
        seen = []
        for w in sure:
            cur, prev = now.get(w["pid"]), base.get((w["pid"], w["start"]))
            x = dict(w, why=w["why"] + SURE_WAIT)
            if prev is not None:
                x["locks"] = prev["locks"] if cur is None else sorted(set(cur) & set(prev["locks"]))
                if prev.get("locks_t"):
                    x["locks_t"] = prev["locks_t"]
            elif cur is not None:
                x["locks"] = sorted(cur)
                if t is not None:
                    x["locks_t"] = round(t, 3)
            seen.append(x)
        freeze(self.p, seen=seen + maybe)

    def watch(self, now):
        """借来的主机：每 WATCH_EVERY 秒找一遍看门狗（第一轮就是借来时），只列出来（frozen.json 的 seen），新的各记一次事件。
        不预先暂停：组里的 ka-watchdog.sh 认 labmon 的登记、不会来拉；真把保活拉起来了 ka_restarted 才暂停确定的。"""
        if not self.guest() or now - self.watch_t < WATCH_EVERY:
            return
        self.watch_t = now
        sure, maybe = self.watch_scan()
        self.note_seen(sure, maybe, t=_C.time.time() if self.ka_off else None)
        fresh = [w for w in load_frozen(self.p)["seen"] if (w["pid"], w["start"], w["cmd"]) not in self.watch_seen]
        self.watch_seen |= {(w["pid"], w["start"], w["cmd"]) for w in fresh}
        if fresh:
            self.event("watchdog", "找到保活看门狗，没动（把保活拉起来了才暂停确定的）：%s" % wd_text(fresh))

    # ---- 借来的主机（guest 指令）：给对方留的量、对方超出预留、快撞上限 ----
    def guest(self):
        return next((o for o in self.ovr if o["kind"] == "guest"), None)

    def keep(self):
        """给对方留的量 {vram: 每张对方的卡 GiB, ram: GiB, cpu: 核}；不是借来的、或指令没带（旧指令）为 None。"""
        return (self.guest() or {}).get("keep")

    def away(self):
        """对方说好不用到几点（guest 指令的 keep.away，epoch 秒）：还在这段里、这次没作废（end_away）时返回那个时刻，否则 None。"""
        a = (self.keep() or {}).get("away")
        if self.away_end and self.away_end["until"] != a:     # 看板重下了另一次说好不用（改约定时重新勾）：上次的作废不算
            self.away_end = None
        return a if a and _C.time.time() < a and not self.away_end else None

    def held(self):
        """要不要预先给对方留（准入时扣掉对方还没用上的预留）：借来时对方在轻用（keep.hold），且不在对方说好不用的时段里。"""
        k = self.keep()
        return bool(k) and k.get("hold", True) and not self.away()

    def end_away(self, t, why):
        """对方说好不用、却回来了（有了 GPU 进程、内核杀了 labmon 之外的进程）：这次说好不用作废，立刻按普通借卡规则；
        状态的 guest.away.end 告诉看板，看板清掉主机清单的 borrow_away、重下指令、提醒一次。"""
        a = self.away()
        if a:
            self.away_end = {"until": a, "t": round(t), "why": why}
            self.event("guest", "对方说好 %s 前不用，现在回来了（%s）：恢复按预留借卡" % (_C.now_str(a)[5:16], why), what=[why])

    def away_state(self):
        """状态的 guest.away：{until: 说好不用到几点, end: 作废的时刻（没作废为 None）, why}；指令没带 away 为 None。"""
        self.away()                                          # 指令换了的先清掉上次的作废
        a = (self.keep() or {}).get("away")
        if not a:
            return None
        e = self.away_end if self.away_end and self.away_end["until"] == a else {}
        return {"until": a, "end": e.get("t"), "why": e.get("why")}

    def keep_left(self, i, uuid):
        """这张卡给对方留着、对方还没用上的显存（MB）。对方的卡：单卡就是它，多卡是 0 号卡与对方有进程的卡；别的卡不留。
        借来时对方空着的（keep.hold 为假）与对方说好不用的时段里（away）不预先留。"""
        k, other = self.keep(), self.other["vram"].get(uuid, 0.0)
        if not k or not self.held() or (len(self.info.get("gpus") or []) > 1 and i != 0 and not other):
            return 0.0
        return max(0.0, k.get("vram", 0.0) * 1024 - other)

    def guest_scan(self, t):
        """借来的主机：对方哪几项超出预留（各卡显存、内存、CPU），变了记事件。超出的一项回到预留以内后 GUEST_QUIET_S 内仍算着
        （back_last），那部分不放新任务。借来时对方空着的（keep.hold 为假）与指令没带 keep 的（旧指令）：对方在哪张卡上有进程就算那张卡超出。
        卡上有 ka.sh 停不了的保活（对方另起的）也算那张卡超出。
        对方说好不用的时段里（away）：不判内存、CPU（此刻占着的照算在可用量外，见 mem_room、cpu_room），之前的超出也不再挡；
        这次说好不用开始时对方已有的 GPU 进程照算在可用量外、不算超出（变大了也不算回来）。之后新出现的对方 GPU 进程：那张卡当轮就不放新任务，
        连着两轮都在才算对方回来了（end_away），这一轮起按普通规则；新起的 ka.sh 停不了的保活不算回来，只挡它那张卡（#37）。勾上前已记的超出（back_last 里早于这次开始的，卡也算）这一轮起不挡。
        基线在这次第一轮读到 GPU 表时取；到点、作废、指令不带 away 时清掉，下次重新取（约定时间相同也一样）。worker 重启后以重启时对方已有的进程为准。"""
        if not self.guest():
            self.back, self.back_last, self.back_since, self.tight, self.cpu_hot, self.ram_hot, self.away_base = {}, {}, {}, None, 0, 0, None
            return
        k, o, over = self.keep(), self.other, {}
        new = set()                                    # 说好不用开始以后新出现对方 GPU 进程的卡
        a = self.away()
        if a and not self.away_base and self.info.get("gpus"):   # 这次说好不用的第一轮：对方此刻已有的（轻用时开着的 Jupyter 之类）不算回来；没读到 GPU 表的那轮不取
            self.away_base = {"until": a, "t0": t, "pids": {p for v in o["gid"].values() for p in v}, "n": 0}
        if a and self.away_base:                       # ka.sh 停不了的保活不算回来（只占位、不算对方干活，维护者 11-09 定，#37）：那张卡照样不放（下面 ka 那条）
            new = {u for u, v in o["gid"].items() if v - self.away_base["pids"] - set(o["ka"].get(u) or ())}
            self.away_base["n"] = self.away_base["n"] + 1 if new else 0
            if self.away_base["n"] >= 2:               # 连着两轮才算回来：归属只看一次采样会误判（任务刚结束 nvidia-smi 还列着、宿主 PID 对不上）
                self.end_away(t, "卡 %s 上有了对方的 GPU 进程" % ",".join(str(g["i"]) for g in self.info.get("gpus") or [] if g["uuid"] in new))
        away = self.away()
        if not away:                                   # 到点、作废、指令不带 away：下次说好不用（哪怕约定时间相同）重新取基线、计数从 0 起
            self.away_base = None
        lim = k.get("vram", 0.0) * 1024 if self.held() else 0.0
        for g in self.info.get("gpus") or []:
            mb, ka = o["vram"].get(g["uuid"], 0.0), o["ka"].get(g["uuid"])
            if away and g["uuid"] not in new and not ka:   # 说好不用：开始时已有的对方进程照算在可用量外（card_free 扣它），不算超出
                continue
            if ka or (mb and mb > lim):                # ka.sh 停不了的保活：占着算力、worker 停不了，那张卡不放新任务
                over[g["uuid"]] = "卡 %d：对方用 %.1f GiB 显存" % (g["i"], mb / 1024) + (
                    "，其中保活 PID %s 不归 ka.sh 管、停不了，要停请对方停" % "、".join(map(str, ka)) if ka else
                    "，预留 %g" % k["vram"] if lim else "，说好不用、这是新出现的" if away else "，借来时对方空着")
        # 对方内存：连续多轮超滞回上限（guest_ram_hi）才触发退让，退让后回落至 <= keep["ram"] 才清零并进入冷却，
        # 防止常驻内存贴线微幅波动反复重置 GUEST_QUIET_S；容器整机收不回内存到 TIGHT_MEM（95%）时硬底线立即生效。
        if k and o["ram"] is not None:
            ram_keep = k.get("ram", 0.0)
            ram_hi = guest_ram_hi(ram_keep)
            m = self.info.get("mem") or {}
            mem_tight = bool(m.get("limit") and m["anon"] / m["limit"] >= _C.TIGHT_MEM)
            in_ram = "ram" in self.back
            if o["ram"] <= ram_keep:
                self.ram_hot = 0
            elif mem_tight:
                self.ram_hot = max(self.ram_hot + 1, _C.GUEST_RAM_HOT)
            elif o["ram"] > ram_hi:
                self.ram_hot += 1
            elif in_ram:
                self.ram_hot = max(self.ram_hot, _C.GUEST_RAM_HOT)
            else:
                self.ram_hot = 0
            if not away and (mem_tight and o["ram"] > ram_keep or self.ram_hot >= _C.GUEST_RAM_HOT):
                over["ram"] = "内存：对方用 %.1f GiB，预留 %g" % (o["ram"], k["ram"])
        else:
            self.ram_hot = 0
        # 对方 CPU：与内存对称的滞回上限（guest_cpu_hi）+ 连续多轮防抖（GUEST_CPU_HOT）；
        # 结合容器总 CPU 配额与 GPU 状态：对方未占 GPU、非 CPU 重载（< GUEST_CPU_HEAVY_FRAC）且整机 CPU 充裕（< GUEST_CPU_TIGHT_FRAC 且无限流）时，
        # 不因零点几核轻度波动一刀切整机退让，仅由 cpu_room() 扣减对方实际 CPU 占用（或预留）参与准入；
        # 整机 CPU 紧张/限流时硬底线首轮即触发（与 mem_tight 对称）。说好不用期间照样累计 cpu_hot，只是不判超出。
        if k and o["cpu"] is not None:
            cpu_keep = k.get("cpu", 0.0)
            cpu_hi = guest_cpu_hi(cpu_keep)
            cap = _M.cpu_cap(self.info.get("cpu_quota"), self.info.get("cpu_quota_src"))
            ka_map = o.get("ka") or {}
            owner_gpu = any(v - set(ka_map.get(u) or ()) for u, v in (o.get("gid") or {}).items()) or any(
                mb > 0 and not ka_map.get(u) for u, mb in (o.get("vram") or {}).items())
            our_cpu = sum(self.acct(j)["cpu"] for j in self.running.values()) + sum(
                (j.get("use") or {}).get("cores") or 0.0 for j in self.ext.values())
            used_cpu = max(self.info.get("cpu_used") or 0.0, o["cpu"] + o.get("ka_cpu", 0.0) + our_cpu)
            cpu_tight = bool(cap and cap > 0 and (used_cpu / cap >= _C.GUEST_CPU_TIGHT_FRAC or getattr(self, "thr_since", None)))
            cpu_heavy = bool(cap and cap > 0 and o["cpu"] >= cap * _C.GUEST_CPU_HEAVY_FRAC)
            need_yield = owner_gpu or not (cap and cap > 0) or cpu_heavy or cpu_tight
            in_cpu = "cpu" in self.back
            if o["cpu"] <= cpu_keep or not need_yield:
                self.cpu_hot = 0
            elif cpu_tight:
                self.cpu_hot = max(self.cpu_hot + 1, _C.GUEST_CPU_HOT)
            elif o["cpu"] > cpu_hi:
                self.cpu_hot += 1
            elif in_cpu:
                self.cpu_hot = max(self.cpu_hot, _C.GUEST_CPU_HOT)
            else:
                self.cpu_hot = 0
            if not away and (cpu_tight and o["cpu"] > cpu_keep or self.cpu_hot >= _C.GUEST_CPU_HOT):
                over["cpu"] = "CPU：对方用 %.1f 核，预留 %g" % (o["cpu"], k["cpu"])
        else:
            self.cpu_hot = 0
        for key in over:
            self.back_last[key] = t
            self.back_since.setdefault(key, t)
        self.back_last = {key: v for key, v in self.back_last.items() if key in over or t - v < _C.GUEST_QUIET_S}
        if away and self.away_base:                    # 说好不用：开始以前的超出（卡、内存、CPU）不再挡（guest_block 与快照的 owner 都看 back_last），这一轮起就放行
            self.back_last = {key: v for key, v in self.back_last.items() if key in over or v > self.away_base["t0"]}
        self.back_since = {key: self.back_since.get(key, t) for key in self.back_last}
        if bool(over) != bool(self.back):
            self.event("guest", "借来的主机上对方用得比预留多（%s）：这部分不再放新任务" % "；".join(over.values()) if over else
                       "对方说好 %s 前不用：不再按预留挡，照常放行" % _C.now_str(away)[5:16] if away else
                       "对方回到预留以内，%d 分钟后恢复放行" % (_C.GUEST_QUIET_S / 60), what=list(over.values()))
        self.back = over

    def guest_block(self):
        """借来的主机上整台不放新任务的原因（对方的内存或 CPU 超出预留、或回到预留以内还不到 GUEST_QUIET_S）；没有为 None。"""
        hit = [k for k in ("ram", "cpu") if k in self.back_last]
        if not hit:
            return None
        return "借来的主机：" + "；".join(self.back.get(k) or "对方的%s %d 分钟前超出预留" % (
            {"ram": "内存", "cpu": "CPU"}[k], (_C.time.time() - self.back_last[k]) / 60) for k in hit) + "，暂不放行"

    def guest_stuck(self, now=None):
        """借来的主机持续受阻判定（#333）：某项超出预留（含冷却期）持续满 GUEST_STUCK_S 才算持续受阻，过滤短抖动。
        返回 (whole_why 整机持续受阻原因或 None, stuck_gpus 持续受阻的卡 UUID 集合, stuck_since 最早起始时刻或 None)。"""
        if not self.guest():
            return None, set(), None
        t = _C.time.time() if now is None else now
        whole_keys = [k for k in ("ram", "cpu") if k in self.back_last and k in self.back_since and t - self.back_since[k] >= _C.GUEST_STUCK_S]
        stuck_gpus = {u for u in self.back_last if u not in ("ram", "cpu") and u in self.back_since and t - self.back_since[u] >= _C.GUEST_STUCK_S}
        ts = [self.back_since[k] for k in whole_keys] + [self.back_since[u] for u in stuck_gpus]
        whole_why = (self.guest_block() or "借来的主机：对方持续超出预留，暂不放行") if whole_keys else None
        return whole_why, stuck_gpus, (min(ts) if ts else None)

    def guest_tight(self, t):
        """借来的主机快撞上限：对方超出预留，且那张卡空闲显存不到 TIGHT_FREE_MB、或容器内存到 TIGHT_MEM。不停正在跑的
        （这一格跑完，停了白跑；要不要停由用户线下和对方商量），超出的部分本来就不放新任务；变了记事件，状态里的 guest.tight 给看板提醒。"""
        why = None
        for g in self.info.get("gpus") or []:
            if g["uuid"] in self.back and g["free"] < _C.TIGHT_FREE_MB:
                why = "%s，这张卡只剩 %.0f MB" % (self.back[g["uuid"]], g["free"])
        m = self.info.get("mem") or {}
        if not why and "ram" in self.back and m.get("limit") and m["anon"] / m["limit"] >= _C.TIGHT_MEM:
            why = "%s，容器内存（不算页缓存）%.0f / %.0f GiB" % (self.back["ram"], m["anon"], m["limit"])
        if why and not self.tight:
            self.event("guest", "借来的主机快撞上限（%s）：正在跑的照常跑完，不放新任务" % why, what=[why])
        self.tight = why

    def squeezed_by(self, j, oom):
        """失败的清单任务是不是被挤掉的（oom 是 oom_of 认出的这一次 OOM）。是就返回说明；被挤掉的不算我们的 OOM，不抬同类的估计，重新排队（finish）。
        - 同卡让出显存的任务回到卡上（#582）：运行期间同卡有让出了显存的任务回卡（vram_release 记的 use.vback），这一次 CUDA OOM 是让出造成的，不是它自己要得多；
        - 借来的主机上被对方挤掉：容器内存撞上限被内核杀掉——我们的 oom_score_adj 最高，先杀的是我们；或 CUDA OOM 且对方在它的卡上用过显存。"""
        vb = (j.get("use") or {}).get("vback")
        if oom == "vram" and vb:
            return "同卡让出显存的%s回到卡上，显存不够（CUDA out of memory）" % ("别的项目的任务" if vb is True else "任务 %s " % vb)
        if not self.guest():
            return None
        if oom == "ram":
            self.oom_ours += 1
            return "容器内存撞上限，被内核杀掉"
        if oom == "vram" and j.get("owner_gpu"):
            return "对方在同一张卡上，显存不够（CUDA out of memory）"
        return None

    def oom_check(self, t):
        """容器 oom_kill 计数涨了、又不是我们的任务被杀（这一轮 finish 里 squeezed_by 认下的）：内核杀了 labmon 之外的进程，
        借来的主机上多半是对方的，记下时刻 hit（看板据此提醒、调高预留）、作废对方说好不用（end_away），留 VOID_KEEP_S。
        上一轮还有我们的任务进程（self.mine，sample 末尾才换成这一轮的）或有任务在跑时不算：我们的 oom_score_adj 是 1000（GUEST_ADJ），
        内核一定先杀我们的，squeezed_by 认不出的（DataLoader 子进程、某个 rank 被杀，任务以退出码 1 退出或接着跑）也是我们的。"""
        n = (self.info.get("mem") or {}).get("oom_kill")
        if n is not None and self.oom_n is not None:
            k = int(n - self.oom_n) - self.oom_ours
            if k > 0 and self.guest() and (self.mine or self.running):
                self.event("guest", "容器内存撞上限，内核杀了进程 %d 次：我们的任务在跑、最先被杀，不算对方的" % k)
            elif k > 0 and self.guest():
                self.hit = round(t)
                self.event("owner_oom", "容器内存撞上限，内核杀了 labmon 之外的进程 %d 次（多半是对方的）" % k)
                self.end_away(t, "内核杀了 labmon 之外的进程")
        if self.hit and t - self.hit > _C.VOID_KEEP_S:
            self.hit = None
        self.oom_n, self.oom_ours = n, 0
