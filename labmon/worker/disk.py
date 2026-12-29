"""worker 共享盘（Disk）与容器本地盘（LocalDisk）的限速轮流扫描。"""
import json
import math
import os
import re
import shutil
import sys
import stat
import threading

from . import common as _C
from . import osutil as _OS
from . import pure as _P


def _stat_bytes(st, isdir=False):
    """按块取文件/目录占用字节（与 du 一致）；Windows 无 st_blocks 时文件回退 st_size、目录为 0。"""
    blocks = getattr(st, "st_blocks", None)
    if blocks is not None:
        return blocks * 512
    return 0 if isdir else int(getattr(st, "st_size", 0) or 0)

# 容器根盘开机以来的新写入（续租、关机、换人会清空，#149）：LocalDisk 按共享盘扫描同一套调度扫容器自己的根盘，只进开机后动过的目录（见 scan_unit 的 prune）
LOCAL_IOPS = 1000        # 本地盘每秒最多这么多次列目录、stat（NVMe 上 ionice 多半不起作用，同样自己数）


LOCAL_DRIFT = 64 * 2 ** 20   # labmon 之外的新写入（根盘已用 − labmon 自己的）比上次对账变了这么多，最近一天有写入的单位提前重扫（看板扫组内服务器用同一个数：fleet.WROTE_DRIFT）


LOCAL_SKIP = ("proc", "sys", "dev", "run")   # 根盘下不扫的（各自挂载的伪文件系统、运行时文件）；别的挂载点（共享盘、/dev/shm）按设备号不进


LOCAL_TOP = 8            # 写进状态的新写入目录取前这么多个，其余合成一项


# 共享盘（组里各服务器挂的同一块 NFS）的用量：拿着扫描租约的一台 worker 扫全盘（见 Disk）。
# NFS 上 ionice 不管用，只能自己数元数据操作限速；总量与剩余直接读 statvfs，明细按冷热轮流扫。
SCAN_IOPS = 200          # 每秒最多这么多次列目录、stat


SCAN_HOT_S = 3600        # 上次扫出变化的单位隔这么久可再扫


SCAN_MAX_S = 7 * 86400   # 一直没变的单位间隔翻倍，最长这么久


SCAN_COST = 50           # 同一单位两次至少隔上次耗时的这么多倍


SCAN_SPLIT_S = 1200      # 一个单位扫超过这么久就停下，拆成它的各子目录分别扫


SCAN_LIST_S = 600        # 多久列一次一、二级目录：看新建、删除与目录自身的修改时间


SCAN_DRIFT = 10 * 2 ** 30   # df 已用比上次对账变了这么多，就把最近一天有修改的单位提前扫


SCAN_LEASE_S = 900       # 别的主机这么久没续扫描租约，本机接着扫


SCAN_SAVE_S = 10         # 一件接一件做的时候索引最多这么久写一次（整份重写；手上没活了立刻写）


EXT_DIR_BUDGET_S = 10
EXT_UNIT_BUDGET_S = 20
EXT_RETRY_S = 60
USER_DIR_BUDGET_S = 6
USER_ROUND_BUDGET_S = 18
USER_LINK_GAP_S = 6 * 3600
EXT_IO_GRACE_S = 1  # 留给挂点采样和收尾，单次系统调用卡住时也能交还扫描线程


SCAN_AGES = (7, 30, 90, 365)   # 按修改时间分龄的界（天）


class Pace:
    """限速：数元数据操作，快过每秒 iops 次就睡；这一件超过 limit 秒抛 TimeoutError（拆开再扫，按这一件自己的用时与次数）。
    rate：同一个扫描者接连几件共用的计数（Disk.rate，#153）：一件接一件做时合起来也守每秒 iops 次（每件各算各的话，不满 20 次的小件从不睡）；
    开始一件时实际已慢于 iops（闲过）就从头算，闲着的时间不攒成一阵猛扫。"""

    def __init__(self, iops, limit=None, rate=None):
        self.iops, self.limit, self.k, self.t = iops, limit, 0, _C.time.time()
        r = self.r = {} if rate is None else rate
        if not r or r["t0"] + r["n"] / iops < self.t:
            r.update(t0=self.t, n=0)

    def __call__(self):
        r = self.r
        r["n"] += 1
        self.k += 1
        if self.limit and self.k % 20 == 0 and _C.time.time() - self.t > self.limit:
            raise TimeoutError
        if r["n"] % 20 == 0:
            ahead = r["n"] / self.iops - (_C.time.time() - r["t0"])
            if ahead > 0:
                _C.time.sleep(ahead)


def dot(d):
    """目录 d 本层的文件这个扫描单位的键：<目录>/.（根目录是 /.，Windows 盘符根是 C:/.）。"""
    return _P.norm_path(d).rstrip("/") + "/."


def scan_units(root, split, pace, prune=None, skip=(), *, split_children=None):
    """扫描单位 {路径: 目录自身的修改时刻}：一级目录下的各子目录（拆过的再往下一层），以及根、各一级目录（与拆过的目录）本层的文件（键为 <目录>/.）。
    prune（容器根盘，LocalDisk 给开机时刻）：ctime 早于它的目录整棵不要（overlay 上开机以后动过的目录都已复制到上层、ctime 晚于开机，
    早于开机的只在镜像层里，下面没有新写入）；不跨文件系统（共享盘、/proc 等挂载点不进），skip 里的也不进。"""
    out = {}
    base = _P.norm_path(root) or "/"
    dev = os.stat(base).st_dev if prune is not None else None
    split_n = {_P.norm_path(x) for x in (split or ())}
    skip_n = {_P.norm_path(x) for x in (skip or ())}

    def walk(d, depth):
        pace()
        try:
            es = list(os.scandir(d))
            out[dot(d)] = os.stat(d).st_mtime
        except OSError:
            return
        for e in es:
            if not e.is_dir(follow_symlinks=False):
                continue
            pace()
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            # Windows 上 NTFS junction 的 is_dir(follow_symlinks=False) 仍为真：必须显式过滤重解析点，防越界或回环扫盘（#403）
            if _OS.is_reparse_point(e.path, st):
                continue
            ep = _P.norm_path(e.path)
            if prune is not None and (ep in skip_n or st.st_dev != dev or st.st_ctime < prune):
                continue
            if depth == 0 or ep in split_n or d == split_children:
                walk(ep, depth + 1)
            else:
                out[ep] = st.st_mtime
    walk(base, 0)
    return out


def _age_bucket(now, st):
    return sum(1 for x in SCAN_AGES if now - st.st_mtime > x * 86400)


def _empty_link(entry):
    return dict(name=entry.name, b=0, n=0, cold=0, m=None, is_dir=False)


def _linked_resource(entry, scan_root, root_dev, now, pace, devices, folders, user):
    """只解析直属链接，先收集设备与目录，递归另算预算。"""
    child = _empty_link(entry)
    pace()
    try:
        st = os.stat(entry.path)
        real = _P.norm_path(os.path.realpath(entry.path))
    except OSError:
        child["partial"] = True
        return child
    child["is_dir"] = stat.S_ISDIR(st.st_mode)
    same, inside = st.st_dev == root_dev, _P.path_under(real, scan_root)
    # 公共资源沿用原来的宽口径。成员链接必须同时跨设备且在根外。
    if (same and inside) or (user and (same or inside)):
        if not user:
            child["symlink"] = True
        return child
    child["external"] = True
    if st.st_dev not in devices and len(devices) < 8:
        devices[st.st_dev] = (real, child["is_dir"])
    if child["is_dir"]:
        folders.append((child, real))
    else:
        size = _stat_bytes(st)
        child.update(b=size, n=1, m=round(st.st_mtime) or None,
                     cold=size if _age_bucket(now, st) >= _P.COLD_BUCKET else 0)
    return child


def _scan_links(entries, scan_root, root_dev, now, pace, previous, run_links, *, user_budget=None):
    """独立交回目录统计，挂点采样超时也保留已扫字节。"""
    completed = []
    # 单个系统调用失去响应时，仍能取回本轮已确认的外链和上次的字节数。
    cached = {c["name"]: c for c in previous.get("children", ()) if c.get("external")}
    progress = {}
    budget = EXT_UNIT_BUDGET_S if user_budget is None else user_budget

    def scan(tick):
        links, result, devices = _link_stats(entries, scan_root, root_dev, now, tick, cached, previous.get("ext_next"),
                                            budget, user_budget is not None, progress)
        completed.append((links, result))
        mounts, devs = _external_mounts(devices, tick)
        return links, dict(result, ext_mounts=mounts, ext_devs=devs) if mounts else result

    wait = budget + EXT_IO_GRACE_S if user_budget is None else budget
    result = run_links(scan, pace, wait) if run_links else scan(pace)
    if result is not None:
        return result
    if completed:
        links, extra = completed[0]
        return links, dict(extra, ext_pending=True)
    links = [dict(progress.get(e.name) or cached.get(e.name) or _empty_link(e), partial=True) for e in entries]
    return links, {"partial": True, "ext_pending": True}


def _link_stats(entries, scan_root, root_dev, now, pace, cached, cursor, budget, user, progress):
    deadline = _C.time.monotonic() + budget
    devices, folders = {}, []
    links = []
    for e in entries:
        if user and _C.time.monotonic() >= deadline:
            child = dict(cached.get(e.name) or _empty_link(e), partial=True)
        else:
            child = _linked_resource(e, scan_root, root_dev, now, pace, devices, folders, user)
        links.append(child)
        if child.get("external"):
            progress[e.name] = cached.get(e.name, child) if child["is_dir"] else child
    result = {}
    # 游标独立于最大的 32 项，避免小目录永远轮不到。首次优先补未采样的目录。

    def order(pair):
        name = pair[0]["name"]
        return (name < cursor if cursor else name in cached, name)

    for child, real in sorted(folders, key=order):
        start = _C.time.monotonic()
        if start >= deadline:
            result.setdefault("ext_next", child["name"])
            child.update(cached.get(child["name"], {}))
            child["partial"] = True
            continue
        tree = _scan_unit(real, now, pace, None, None, external_tree=True,
                          deadline=min(deadline, start + (USER_DIR_BUDGET_S if user else EXT_DIR_BUDGET_S)))
        child.update(b=tree["b"], n=tree["n"], m=tree["m"], cold=sum(tree["age"][_P.COLD_BUCKET:]))
        if tree.get("partial"):
            old = cached.get(child["name"])
            if user and old and old["b"] > child["b"]:
                child.update(old)
            child["partial"] = True
        progress[child["name"]] = child
        if tree.get("timed_out"):
            result["ext_pending"] = True
    if "ext_next" in result:
        result["ext_pending"] = True
    if any(c.get("partial") for c in links):
        result["partial"] = True
    return links, result, devices


def _entries(directory, flags):
    """逐项读取，预算截断或限速器抛出超时时也及时关闭目录。"""
    try:
        yield from os.scandir(directory)
    except OSError:
        flags["partial"] = True


def scan_unit(path, now, pace, prune=None, since=None, *, root=None, previous=None, run_links=None, expire_before=None):
    """扫一个单位：占用（按块，单位内硬链接只算一次，与 du 一致；Windows 无 st_blocks 时回退 st_size）、文件数、最新修改、按修改时间分龄的占用、
    直接子项里最大的 10 个 [名字, 占用, 最新修改]。<目录>/. 只看本层的文件。
    expire_before（过期清理）：遇到近期修改或跨盘的子项即停止，返回 partial，禁止删除。
    prune、since（容器根盘，LocalDisk 给）：ctime 早于 prune 的目录不进（同 scan_units）、不跨文件系统；只数 ctime 不早于 since 的文件
    （开机以来的新写入；借来的主机上 since 是借来的时刻，prune 仍是开机时刻：只按借来时刻剪会漏掉旧目录里新建的文件），
    目录本身的块不算，“最新修改”取 ctime（写进这个容器的时刻）。"""
    return _scan_unit(path, now, pace, prune, since, root=root, previous=previous, run_links=run_links, expire_before=expire_before)


def scratch_used(path, now, pace, since):
    """只加回本次启动后写入临时卷的独占块，跳过跨卷目录、链接和上次尝试的残留。"""
    try:
        dev = os.stat(os.path.join(_C.ROOTFS, "tmp")).st_dev
        if os.lstat(path).st_dev == dev and not os.path.islink(path):
            row = _scan_unit(path, now, pace, None, since, external_tree=True, scratch_dev=dev)
            if not row.get("partial"):
                return row["b"] / _C.GIB
    except OSError:
        pass
    return 0.0


def _scan_unit(path, now, pace, prune, since, *, root=None, previous=None, run_links=None, external_tree=False, deadline=None, user_entries=None, expire_before=None, scratch_dev=None):
    p_norm = _P.norm_path(path) if not str(path).endswith("/.") else (str(path)[:-2].replace("\\", "/") + "/.")
    flat = p_norm.endswith("/.")
    b = n = 0
    m, age, top, tm, seen = 0.0, [0] * (len(SCAN_AGES) + 1), {}, {}, set()
    if flat:
        head_p = p_norm[:-2]
        if not head_p:
            first = "/"
        elif len(head_p) == 2 and head_p[1] == ":":
            first = head_p + "/"
        else:
            first = head_p
    else:
        first = p_norm
    if _OS.is_reparse_point(first):
        if expire_before is not None:
            return {"partial": True}
        return {"b": 0, "n": 0, "m": None, "age": age, "top": []}
    dev = os.stat(first).st_dev if prune is not None or expire_before is not None else None
    entries = []
    parent, _, name = first.rpartition("/")
    # 拆分后的项目内部也可能有 datasets/.，只在工作根的公共目录解析链接。
    public_flat = flat and since is None and name in _P.PUBLIC_RES_DIRS
    if public_flat:
        scan_root = _P.norm_path(parent or "/")
        public_flat = root is None or _P.path_key(scan_root) == _P.path_key(root)
    if public_flat:
        pace()
        root_dev = os.stat(first).st_dev
        scan_root = _P.norm_path(os.path.realpath(scan_root))
    detail = not external_tree and since is None and (
        name in (*_P.PUBLIC_RES_DIRS, "projects") or parent.rpartition("/")[2] in _P.PUBLIC_RES_DIRS)
    counts = {}
    flags = {}
    stack = [(first, None)]
    while stack and not flags.get("timed_out"):
        d, head = stack.pop()
        if deadline is not None and _C.time.monotonic() >= deadline:
            flags.update(partial=True, timed_out=True)
            break
        pace()
        for e in _entries(d, flags):
            pace()
            if deadline is not None and _C.time.monotonic() >= deadline:
                flags.update(partial=True, timed_out=True)
                break
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                flags["partial"] = True
                continue
            if scratch_dev is not None and (st.st_dev != scratch_dev or stat.S_ISLNK(st.st_mode) or (not stat.S_ISDIR(st.st_mode) and st.st_nlink > 1)):
                continue
            if expire_before is not None and (st.st_mtime >= expire_before or st.st_dev != dev):
                return {"partial": True}
            # 外链树内跳过全部次级链接和重解析点，防止回环。
            isdir = stat.S_ISDIR(st.st_mode)
            if (user_entries is not None or public_flat or external_tree or isdir) and _OS.is_reparse_point(e.path, st):
                if user_entries is not None:
                    user_entries.append((e, st.st_mtime_ns))
                if public_flat:
                    entries.append(e)
                continue
            if isdir and (flat or prune is not None and (st.st_dev != dev or st.st_ctime < prune)):
                continue
            if not isdir and st.st_nlink > 1 and st.st_ino:
                if (st.st_dev, st.st_ino) in seen:
                    continue
                seen.add((st.st_dev, st.st_ino))
            h = head or e.name
            if detail and head is None:
                counts[h] = [0, 0, isdir]
            if isdir:
                if since is None:
                    dsz = _stat_bytes(st, isdir=True)
                    b += dsz
                    if not external_tree:
                        top[h] = top.get(h, 0) + dsz
                stack.append((e.path, h))
                continue
            if since is not None and st.st_ctime < since:
                continue
            sz, t = _stat_bytes(st, isdir=False), st.st_mtime if since is None else st.st_ctime
            b += sz
            n += 1
            m = max(m, t)
            if not external_tree and (not flat or detail):
                top[h] = top.get(h, 0) + sz
                tm[h] = max(tm.get(h, 0), t)
            bucket = _age_bucket(now, st)
            age[bucket] += sz
            if detail:
                counts[h][0] += 1
                if bucket >= _P.COLD_BUCKET:
                    counts[h][1] += sz
    ranked = sorted(([k, v, round(tm.get(k, 0)) or None] for k, v in top.items()), key=lambda kv: -kv[1])
    out = {"b": b, "n": n, "m": round(m) or None, "age": age, "top": [] if flat else ranked[:10]}
    out.update(flags)
    links = []
    if entries:
        links, extra = _scan_links(entries, scan_root, root_dev, now, pace, previous or {}, run_links)
        out.update(extra)
    if detail:
        children = [dict(name=k, b=v, m=mt, n=counts[k][0], cold=counts[k][1], is_dir=counts[k][2])
                    for k, v, mt in ranked[:32]]
        if links:
            children.extend(links)
            children.sort(key=lambda c: -c["b"])
            ext_b = sum(c["b"] for c in links)
            if ext_b:
                out["ext_b"] = ext_b
        out["children"] = children[:32]
        out["omitted"] = max(0, len(ranked) + len(links) - 32)
    return out


class Disk:
    """共享盘用量。各主机挂的是同一块盘，只有拿着租约（<HOME>/disk/lease）的那台扫，别的主机只续看。
    扫描在后台线程里一次做一件（列单位或扫一个单位），调度在主线程：每拍的 scan_local，拍与拍之间做完一件就接着下一件（Worker.scan_chain，#153）。
    没扫过的先扫；上次有变化的隔 SCAN_HOT_S，没变的间隔翻倍到 SCAN_MAX_S；目录自身修改时刻比上次扫新、有任务跑完（hint）、df 已用变了很多的提前。
    共享盘慢时不开始新的一件（step 的 defer）。限速按扫描者算（rate：接连几件合起来守 iops）；耗时由扫描线程自己量。
    索引 <HOME>/disk/index.json：各单位的占用、文件数、最新修改、分龄、最大子项、扫完的时刻与耗时，以及上一次的占用（看板算增速）；
    接连做的时候最多 SCAN_SAVE_S 写一次。
    容器根盘的新写入（LocalDisk）用同一套调度，只换根、租约、索引的位置、限速与“变了很多”的算法。"""
    key = "scan"             # io_yield 推迟这件事用的键
    iops = SCAN_IOPS
    shared = True

    def __init__(self, root, host):
        self.root, self.host = _P.norm_path(root), host
        self.dir = os.path.join(_C.HOME, "disk")
        self.ixf = os.path.join(self.dir, "index.json")
        self.ix, self.job, self.mine, self.lease_t, self.wait = None, None, False, 0.0, None   # wait：共享盘慢、推迟中的说明
        self.rate, self.saved, self.dirty = {}, 0.0, False   # 接连几件共用的限速计数（Pace）；索引上次写盘的时刻、有没有没写的
        self.link_thread = None
        self.roots, self.lsplit = set(), set()   # 登记了清单的项目根（want）；这次列目录用的拆开的目录（列完并进索引的 split）

        self.lease_file = os.path.join(self.dir, "lease")
        self.gen = 0

    def _read_lease(self):
        """锁内读取。只有文件不存在才算空，旧租约首次续写后升级到第一代。"""
        raw = _C.read(self.lease_file, strict=True)
        if raw is None:
            return None, 0, 0
        if "\ufffd" in raw:
            raise ValueError("扫描租约编码无效")
        if not raw.startswith("{"):
            # 旧 worker 全部退出且文本租约已换代后可删。
            holder, stamp = raw.split()
            if not stamp.isdecimal():
                raise ValueError("扫描租约时间无效")
            return holder, int(stamp), 0
        row = json.loads(raw)
        holder, t, gen = row.get("holder"), row.get("t"), row.get("gen", 0)
        if (not isinstance(holder, str) or not holder.strip()
                or type(t) not in (int, float) or not math.isfinite(t) or t < 0
                or type(gen) is not int or gen < 0):
            raise ValueError("扫描租约损坏")
        return holder, t, gen

    def lease(self, now):
        """每分钟争抢或续租一次。锁忙、读写失败或租约损坏时让出扫描资格。"""
        if self.lease_t and 0 <= now - self.lease_t < 60:
            return self.mine
        self.lease_t = now
        was_mine, self.mine = self.mine, False
        try:
            os.makedirs(self.dir, exist_ok=True)
            with _C.flock(self.lease_file, required=True, timeout=0):
                holder, t, gen = self._read_lease()
                same = (holder, gen) == (self.host, self.gen)
                if holder is not None and not same and now - t <= SCAN_LEASE_S:
                    return False
                if not (was_mine and same):
                    if self.job and self.job[0].is_alive():
                        return False
                    self.load()
                    self.job, self.dirty = None, False
                # 时间独占第二个空白分隔字段，旧扫描者仍能判断是否过期。
                row = {"t": int(now), "holder": self.host, "gen": gen + 1}
                _C.write(self.lease_file, json.dumps(row, separators=(" ,", ": ")))
                self.gen = gen + 1
        except (OSError, ValueError, OverflowError, RecursionError):
            return False
        self.mine = True
        return True

    def load(self):
        try:
            self.ix = json.loads(_C.read(self.ixf, "", strict=self.shared) or "{}")
        except ValueError:
            self.ix = {}

    def want(self, roots):
        """登记了清单的项目根（各台状态的 storage.projects，Worker.scan_local 合起来给）：下一次列目录时把它们连同在二级以下的各级父目录
        一起拆开（与扫得太慢拆开的同一个 split），项目根下的一级目录各成一个单位、按项目分开统计（#53）。只记下来，列目录时才用。"""
        self.roots = set(roots)

    def forced(self):
        """want 的项目根要拆开的目录：根下第二级起到项目根本身（第一级本来就进）。不在这块盘上的不管。"""
        out = set()
        base = _P.norm_path(self.root)
        prefix = base if base.endswith("/") else base + "/"
        for r in self.roots:
            if not _P.path_under(r, base):
                continue
            rn = _P.norm_path(r)
            rel = rn[len(prefix):] if len(rn) > len(prefix) else ""
            parts = _P.path_parts(rel)
            if parts and parts[0] != "..":
                out.update(prefix + "/".join(parts[:k]) for k in range(2, len(parts) + 1))
        return out

    def hint(self, d):
        """有任务在 d 下跑完：d 里的单位尽快重扫（仍守 SCAN_COST）。"""
        for u, r in list(((self.ix or {}).get("units") or {}).items()):
            if _P.path_under(u, d):
                r["due"] = min(r.get("due", 0), r.get("t", 0) + SCAN_COST * r.get("s", 0))

    def lister(self, split, pace):
        return scan_units(self.root, split, pace)

    def scanner(self, u, now, pace):
        previous = ((self.ix or {}).get("units") or {}).get(u, {})
        return scan_unit(u, now, pace, root=self.root, previous=previous, run_links=self.run_links)

    def run_links(self, scan, pace, budget):
        """单次系统调用可能挂住。每盘最多留一个外链线程，超时后普通单位继续扫。"""
        if self.link_thread is not None and self.link_thread.is_alive():
            return None
        stopped = threading.Event()
        result, errors = [], []

        def tick():
            if stopped.is_set():
                raise TimeoutError
            pace()

        def run():
            try:
                result.append(scan(tick))
            except Exception as exc:  # 交给外层扫描线程统一记录错误
                errors.append(exc)

        self.link_thread = threading.Thread(target=run, daemon=True)
        self.link_thread.start()
        self.link_thread.join(budget)
        if self.link_thread.is_alive():
            stopped.set()
            return None
        if errors:
            raise errors[0]
        return result[0]

    def step(self, now, defer=lambda key, now: None):
        """调度一步：拿着租约、上一件做完了，就收下它的结果、开始下一件（列目录或扫一个单位）。defer（Worker.io_yield）给出推迟的说明时
        这一步先不开始（共享盘慢时让路，推迟有上限，见 IO_YIELD_MAX_S），说明记在 yield（写进状态的 disk）。
        索引有没写的：手上没活了立刻写，接连做的时候隔满 SCAN_SAVE_S 才写。"""
        if not self.lease(now):
            return
        ix = self.ix
        ix.setdefault("units", {})
        ix.setdefault("split", [])
        if self.job and not self.job[0].is_alive():
            self.done()
        if not self.job:
            self.pick(now, defer)
        if self.dirty and (not self.job or now - self.saved >= SCAN_SAVE_S):
            self.save(now)

    def pick(self, now, defer):
        """挑下一件：先列目录（到点了），再扫到期的单位里最早到期的那个。"""
        ix = self.ix
        due = [(r.get("due", 0), u) for u, r in ix["units"].items() if r.get("due", 0) <= now]
        split = set(ix["split"]) | self.forced()
        # 到点了列目录；有新的项目根要拆开时提前列（列失败的隔一分钟再试）
        listing = now - ix.get("listed", 0) >= (60 if split - set(ix["split"]) else SCAN_LIST_S)
        self.wait = (listing or due) and defer(self.key, now) or None
        if self.wait:
            return
        if listing:
            self.lsplit = split
            self.start(now, "list", lambda pace: self.lister(split, pace), None)
            return
        if due:
            u = min(due)[1]
            self.start(now, u, lambda pace: self.scanner(u, now, pace), None if u.endswith("/.") else SCAN_SPLIT_S)

    def start(self, now, what, fn, limit):
        """在后台线程里做一件；扫描本身用了多久由线程自己量（out 的 s），不按主线程哪一拍收的结果算（#153）。"""
        out = {}

        def run():
            t = _C.time.monotonic()
            try:
                out["r"] = fn(Pace(self.iops, limit, self.rate))
                if what == "list":
                    try:
                        du = shutil.disk_usage(self.root)
                        out["df"] = {"total": du.total, "free": du.free, "used": du.used}
                    except OSError:
                        pass
            except TimeoutError:
                out["split"] = True
            except Exception as e:  # noqa: BLE001
                out["err"] = repr(e)
            finally:
                out["s"] = _C.time.monotonic() - t
        th = threading.Thread(target=run, daemon=True)
        self.job = (th, what, now, out)
        th.start()

    slack = SCAN_DRIFT       # 对账的量（acct_of）变了这么多才提前扫

    def acct_of(self):
        """对账看的量：共享盘是 df 已用。"""
        return (self.ix.get("df") or {}).get("used")

    def drift(self, now):
        """列完单位后对账：对账的量比上次对账变了 slack 以上（大文件追加、原地写入：目录修改时刻看不出），把最近一天有修改的单位提前扫。"""
        ix = self.ix
        used = self.acct_of()
        if used is not None and abs(used - ix.get("acct", used)) > self.slack:
            for r in ix["units"].values():
                if r.get("m") and now - r["m"] < 86400:
                    r["due"] = min(r.get("due", 0), r["t"] + SCAN_COST * r.get("s", 0))
            ix["acct"] = used
        ix.setdefault("acct", used)

    def done(self):
        """收下做完的那件：时刻都从它扫完的时刻（开始时刻 + 线程量的耗时）算。"""
        _, what, t0, out = self.job
        self.job = None
        s = out.get("s", 0.0)
        now = t0 + s
        ix, units = self.ix, self.ix["units"]
        if what == "list":
            ix["listed"] = round(now)
            got = out.get("r") or {}
            if got:
                ix["split"] = sorted(set(ix["split"]) | self.lsplit)   # 新拆开的与列出的子单位同一次写进索引：看板按它认“新拆开的”（disk.absorb）
                for u in list(units):
                    if u not in got:
                        units.pop(u)
                for u, dm in got.items():
                    r = units.setdefault(u, {"due": 0})
                    if r.get("t") and dm > r["t"]:     # 目录里增删过东西
                        r["due"] = min(r.get("due", 0), r["t"] + SCAN_COST * r.get("s", 0))
            if "df" in out:
                ix["df"] = dict(out["df"], t=round(now))
            self.drift(now)
        elif out.get("split"):
            ix["split"] = sorted(set(ix["split"]) | {what})
            units.pop(what, None)
            ix["listed"] = 0                          # 下一轮就列出它的子目录
        else:
            r = units.get(what, {})
            if "r" in out:
                new = out["r"]
                changed = r.get("b") is None or abs(new["b"] - r["b"]) > 2 ** 20 or new["n"] != r.get("n")
                gap = SCAN_HOT_S if changed else min(SCAN_MAX_S, 2 * r.get("gap", SCAN_HOT_S))
                delay = EXT_RETRY_S if new.get("ext_pending") else max(gap, SCAN_COST * s)
                if new.get("ext_due"):
                    delay = min(delay, new["ext_due"] - now)
                units[what] = dict(new, t=round(now), s=round(s, 1), pb=r.get("b"), pt=r.get("t"), gap=gap,
                                   due=round(now + delay))
            else:                                     # 出错：一天后再试
                units[what] = dict(r, err=out.get("err"), due=round(now + 86400))
        self.dirty = True

    def save(self, now):
        if not self.shared:
            return self._save_index(now)
        if not self.mine:
            return
        try:
            with _C.flock(self.lease_file, required=True, timeout=0):
                holder, t, gen = self._read_lease()
                if (holder, gen) != (self.host, self.gen) or now - t > SCAN_LEASE_S:
                    self.mine = False
                    return
                self._save_index(now)
        except (OSError, ValueError, OverflowError, RecursionError):
            self.mine = False

    def _save_index(self, now):
        ix = self.ix
        ix.update(root=self.root, host=self.host, t=round(now))
        os.makedirs(os.path.dirname(self.ixf), exist_ok=True)
        _C.write(self.ixf, json.dumps(ix, ensure_ascii=False, separators=(",", ":")))
        self.saved, self.dirty = now, False

    def brief(self):
        """写进 status.json 的一行：是不是本机在扫、正在扫什么、共享盘慢推迟中的说明（yield）。"""
        return {"root": self.root, "mine": self.mine, "now": self.job[1] if self.job else None, "since": round(self.job[2]) if self.job else None,
                "yield": self.wait}


class LocalDisk(Disk):
    """容器根盘开机以来的新写入（续租、关机、换人会清空，#149），与共享盘的 Disk 同一套调度：一次做一件、Pace 限速、变了的一小时后再扫、
    没变的间隔翻倍、太慢的拆开、任务跑完提前（hint）、共享盘慢时也让路（键 lscan）。不同的只有：每台扫自己的、不要租约；索引在容器本地
    LOCAL/disk.json（续租即清）；只进开机以后动过的目录（scan_units、scan_unit 的 prune：overlay 上就是开机以来写过东西的那些）；
    “变了很多”看 labmon 之外的新写入（根盘已用 − labmon 目录的占用）比上次对账变了 LOCAL_DRIFT（共享盘是 df 已用变了 SCAN_DRIFT），
    变了同样把最近一天有写入的单位提前重扫。
    labmon 自己的目录（LOCAL）拆到 cache/<项目>、jobs/<项目> 一级：同一次扫描给出各项目缓存与单格临时（summary）。
    根盘不是 overlay、或不知道开机时刻（info.rootfs 测不准）时只扫 LOCAL；借来的主机上 since 是借来的时刻（只数借用期间的新写入，给归还确认）。"""
    key = "lscan"
    iops = LOCAL_IOPS
    shared = False
    slack = LOCAL_DRIFT

    def __init__(self, host):
        Disk.__init__(self, _C.ROOTFS, host)
        self.ixf = os.path.join(_C.LOCAL, "disk.json")
        self.mine, self.cfg = True, None

    def setup(self, prune, since, borrow=False):
        """这一轮的扫法：prune 为 None（测不准）只扫 LOCAL；否则扫整个根盘、只数 since 以后的。扫法变了（换了容器、开始或结束借用）整份索引作废。
        borrow：借来的主机，since 是 guest 指令的时刻；借用中指令重下（预留变了）时刻会往后挪，这时沿用这次借用里最早的那个，不作废索引。"""
        if self.ix is None:
            self.load()
        old = (self.ix.get("cfg") or {}).get("since") or 0
        if borrow and prune is not None and since is not None and (self.ix.get("cfg") or {}).get("prune") == prune and prune < old < since:
            since = old
        cfg = {"root": (_P.norm_path(_C.ROOTFS) or "/") if prune is not None else _P.norm_path(_C.LOCAL), "prune": prune, "since": since}
        if self.ix.get("cfg") != cfg:
            if self.job:                              # 换扫法时正在扫的那件作废（线程跑完自己结束，结果不要）
                self.job = None
            self.ix = {"cfg": cfg}
        self.cfg, self.root = cfg, cfg["root"]

    def lease(self, now):
        return self.cfg is not None

    def splits(self, split):
        """labmon 目录拆到各项目一级：LOCAL 与它在根下的各级上层、cache、jobs（不拆的话 /tmp/labmon 整个是一个单位）。"""
        L, top, out = _P.norm_path(_C.LOCAL), _P.norm_path(self.root), {_P.norm_path(x) for x in split}
        for d in (L, L.rstrip("/") + "/cache", L.rstrip("/") + "/jobs"):
            while d != top and _P.path_under(d, top):
                out.add(d)
                nxt = d.rsplit("/", 1)[0] or "/"
                if nxt == d or (len(nxt) == 2 and nxt[1] == ":" and d == nxt + "/"):
                    break
                d = nxt + "/" if (len(nxt) == 2 and nxt[1] == ":") else nxt
        return out

    def lister(self, split, pace):
        c = self.cfg
        skip = {_P.norm_path(os.path.join(c["root"], x)) for x in LOCAL_SKIP} if c["prune"] is not None else ()
        return scan_units(c["root"], self.splits(split), pace, c["prune"], skip)

    def scanner(self, u, now, pace):
        return scan_unit(u, now, pace, self.cfg["prune"], self.cfg["since"])

    def own(self, u):
        """这个单位是 labmon 自己的（LOCAL 下）。"""
        return _P.path_under(u, _C.LOCAL)

    def acct_of(self):
        """对账看 labmon 之外的新写入：根盘已用 − labmon 目录的占用（只扫 labmon 目录时不对账）。"""
        used = (self.ix.get("df") or {}).get("used")
        if self.cfg["prune"] is None or used is None:
            return None
        return used - sum(r.get("b") or 0 for u, r in self.ix["units"].items() if self.own(u))

    def summary(self):
        """写进状态 storage 的：local 各项目的缓存与单格临时、own labmon 目录的总占用（字节）、wrote labmon 之外的新写入（只扫 LOCAL 时为 None）。
        wrote：since 起算的时刻、b 字节、n 文件数、top 前 LOCAL_TOP 个目录 [路径, 字节, 最近写入]（单位的直接子项；本层的文件写成 <目录>/.；
        子项不止 10 个的，其余合在单位自己的路径上）、more [其余几处, 字节]、pending 还没扫的单位数、t 最近一次扫完一个单位的时刻。"""
        ix, L = self.ix or {}, _P.norm_path(_C.LOCAL)
        l_pref = L if L.endswith("/") else L + "/"
        units = ix.get("units") or {}
        local, own, rows, pend, b, n = {}, 0, [], 0, 0, 0
        for u, r in units.items():
            if r.get("b") is None:
                pend += 1
                continue
            un = _P.norm_path(u) if not u.endswith("/.") else u
            if self.own(u):
                own += r["b"]
                rel_s = un[len(l_pref):] if _P.path_under(un, L) and len(un) > len(l_pref) else ""
                rel = _P.path_parts(rel_s)             # 扫得太慢拆开的（cache/<项目>/models 等更深的单位）按前两段归到所属项目
                if len(rel) >= 2 and rel[0] in ("cache", "jobs") and rel[1] != ".":
                    local.setdefault(rel[1], {"cache": 0, "scratch": 0})["cache" if rel[0] == "cache" else "scratch"] += r["b"]
                continue
            b, n = b + r["b"], n + r["n"]
            if u.endswith("/."):
                rows.append([u, r["b"], r.get("m")])
                continue
            tops = [x for x in r.get("top") or [] if x[1]]
            rows += [[u.rstrip("/\\") + "/" + x[0], x[1], x[2] if len(x) > 2 else None] for x in tops]
            rest = r["b"] - sum(x[1] for x in tops)
            if rest > 0:
                rows.append([u, rest, r.get("m")])
        rows = sorted((x for x in rows if x[1] > 0), key=lambda x: -x[1])
        cfg = ix.get("cfg") or {}
        wrote = {"since": cfg.get("since"), "b": b, "n": n, "top": rows[:LOCAL_TOP], "more": [len(rows[LOCAL_TOP:]), sum(x[1] for x in rows[LOCAL_TOP:])],
                 "pending": pend, "t": max((r.get("t") or 0 for r in units.values()), default=0) or None} if cfg.get("prune") is not None else None
        return {"t": ix.get("t"), "local": local, "own": own if units else None, "wrote": wrote}


def _mount_points():
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/mounts", encoding="utf-8", errors="surrogateescape") as f:
                return [re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[1])
                        for line in f if len(line.split()) >= 2]
        except OSError:
            pass
    return []


def _external_mounts(devices, pace):
    """扫描线程按设备各取一次容量，心跳只读已完成的样本。"""
    points = _mount_points() if devices else ()
    mounts, devs = [], []
    for dev, (path, is_dir) in devices.items():
        pace()
        mount = _P.matching_mount(path, points) or (path if is_dir else os.path.dirname(path))
        try:
            usage = shutil.disk_usage(mount)
        except OSError:
            continue
        mounts.append(dict(path=mount, total=usage.total, used=usage.used, free=usage.free))
        devs.append(dev)
    return mounts, devs


class WorkDisk(Disk):
    """独立主机隔离工作盘（<data_root>）的限速轮流扫描（#114）：直接复用 Disk 与 Pace(LOCAL_IOPS)，
    工作盘统计范围为 <data_root>（projects/、datasets/、weights/、envs/、labmon/、.tmp/ 等）。
    为公共资源与成员目录直属外链单独统计目标大小，不计入工作盘占用。
    索引本地化存于 <HOME>/disk/index.json（无需跨机扫描租约），仅将精简汇总 storage.work 写入 status.json 带回看板。"""
    key = "wscan"
    iops = LOCAL_IOPS
    shared = False
    slack = LOCAL_DRIFT

    def __init__(self, host, root=None):
        Disk.__init__(self, _P.norm_path(root or _C.DATA_ROOT), host)
        self.dir = os.path.join(_C.HOME, "disk")
        self.ixf = os.path.join(self.dir, "index.json")
        self.mine = True
        self.users_root = self.root.rstrip("/") + "/users"
        self.user_round_end, self.user_spent = 0, 0

    def lease(self, now):
        if self.ix is None:
            self.load()
        return True

    def splits(self, split):
        """把 projects/<项目>（经 want/forced）、runs/<项目>（外置运行目录，#422）与 .tmp/cache、.tmp/jobs 拆开，按项目与公共目录汇总。"""
        out = {_P.norm_path(x) for x in split}
        L, top = _P.norm_path(_C.LOCAL), _P.norm_path(self.root)
        runs_dir = top.rstrip("/") + "/runs"
        if os.path.isdir(runs_dir):
            out.add(runs_dir)
        for d in (L, L.rstrip("/") + "/cache", L.rstrip("/") + "/jobs"):
            cur = d
            while cur != top and _P.path_under(cur, top):
                out.add(cur)
                nxt = cur.rsplit("/", 1)[0] or "/"
                if nxt == cur or (len(nxt) == 2 and nxt[1] == ":" and cur == nxt + "/"):
                    break
                cur = nxt + "/" if (len(nxt) == 2 and nxt[1] == ":") else nxt
        return out

    def lister(self, split, pace):
        # 列到 users 时就地拆开各账号，避免为生成 split 再遍历一次。
        return scan_units(self.root, self.splits(split), pace, split_children=self.users_root)

    def scanner(self, u, now, pace):
        if not u.endswith("/.") or u[:-2].rpartition("/")[0] != self.users_root:
            return super().scanner(u, now, pace)
        entries = []
        out = _scan_unit(u, now, pace, None, None, root=self.root, user_entries=entries)
        if not entries:
            return out
        previous = ((self.ix or {}).get("units") or {}).get(u, {})
        # 热盘可提前重扫。只有链接本身变化才使外链缓存提前失效。
        sig = {e.name: mt for e, mt in entries}
        if previous.get("ext_sig") != sig:
            previous = {}
        cached = {k: v for k, v in previous.items() if k.startswith("ext_") or k == "children"}
        if previous.get("ext_due", 0) > now:
            out.update(cached)
            return out
        if now >= self.user_round_end:
            self.user_round_end, self.user_spent = now + SCAN_LIST_S, 0
        budget = USER_ROUND_BUDGET_S - self.user_spent
        if budget <= 0:
            out.update(cached)
            out.update(ext_due=self.user_round_end, ext_partial=True, ext_sig=sig,
                       children=[dict(c, partial=True) for c in cached.get("children", ())])
            return out
        start = _C.time.monotonic()
        links, extra = _scan_links([e for e, _ in entries], _P.norm_path(os.path.realpath(self.root)),
                                   os.stat(self.root).st_dev, now, pace, previous, self.run_links, user_budget=budget)
        self.user_spent += _C.time.monotonic() - start
        external = [c for c in links if c.get("external")]
        out.update(ext_sig=sig, ext_at=now, ext_due=now + USER_LINK_GAP_S, children=external,
                   ext_partial=bool(extra.get("partial") or extra.get("ext_pending")), ext_b=sum(c["b"] for c in external))
        for k in ("ext_next", "ext_mounts", "ext_devs"):
            if k in extra:
                out[k] = extra[k]
        return out

    def total_bytes(self):
        units = (self.ix or {}).get("units") or {}
        vals = [r["b"] for r in units.values() if r.get("b") is not None]
        return sum(vals) if vals else None

    def _public_units(self, units, prefix):
        """只从工作盘索引取标准资源，限制心跳大小。拆分单位交给看板统一归并。"""
        rows = []
        for path, r in units.items():
            if not path.startswith(prefix):
                continue
            rel = path[len(prefix):]
            if rel.partition("/")[0] not in _P.PUBLIC_RES_DIRS:
                continue
            if len(rows) == 96:
                return rows, True
            row = {k: r[k] for k in ("b", "m", "n", "t", "partial", "ext_b") if k in r}
            if r.get("err"):
                row["partial"] = True
            row.update(u=rel, cold=sum((r.get("age") or [])[_P.COLD_BUCKET:]))
            if rel.endswith("/.") and rel.count("/") == 1:
                row.update(children=r.get("children", []), omitted=r.get("omitted", 0))
            rows.append(row)
        return rows, False

    @staticmethod
    def _user_unit(users, parts, r):
        """只合并未被项目认领的单位。平层文件留在本层，外链单列。"""
        user = users.setdefault(parts[1], dict(b=0, m=None, top=[]))
        user["b"] += r["b"]
        user["m"] = max(user["m"] or 0, r.get("m") or 0) or None
        user["top"].append(["/".join(parts[2:]) or "本层文件", r["b"], r.get("m")])
        if len(parts) != 2:
            return
        links = [c for c in r.get("children", ()) if c.get("external")]
        if links or r.get("ext_partial"):
            links.sort(key=lambda c: -c["b"])
            user.update(ext_b=r.get("ext_b", 0), ext_partial=bool(r.get("ext_partial") or len(links) > 12),
                        ext=[dict(name=c["name"], b=c["b"], m=c["m"], is_dir=c["is_dir"],
                                  partial=bool(c.get("partial"))) for c in links[:12]])

    def summary(self, proj_map=None):
        """返回 (work, local)：
        work 写入 status.json 的 storage.work（root、b、t、pending、projects {pid: {b, m, d24, top}}、users 未登记目录与外链、common {envs, datasets, weights, labmon, archive, tmp, other}）；
        local 写入 status.json 的 storage.local（{pid: {cache, scratch}}，与集群 LocalDisk 同口径）。
        proj_map：{项目目录路径: 登记项目 id}（来自队列登记，Worker.scan_local 传入）；优先按已登记目录映射归属项目 ID，
        避免目录名与 --project 不一致时归到虚构项目或误标可回收。"""
        ix = self.ix or {}
        units = ix.get("units") or {}
        base = _P.norm_path(self.root)
        b_pref = base if base.endswith("/") else base + "/"
        L = _P.norm_path(_C.LOCAL)
        l_pref = L if L.endswith("/") else L + "/"
        pmap = sorted(
            ((_P.norm_path(k), v) for k, v in (proj_map or {}).items() if k and v),
            key=lambda kv: -len(kv[0]),
        )

        users, samples = {}, []
        has_users = dot(self.users_root) in units
        local, projs, common = {}, {}, {"envs": 0, "datasets": 0, "weights": 0, "labmon": 0, "archive": 0, "tmp": 0, "other": 0}
        total_b, pend = 0, 0
        for u, r in units.items():
            if r.get("b") is None:
                pend += 1
                continue
            b = r["b"]
            m = r.get("m")
            total_b += b
            un_u = _P.norm_path(u) if not str(u).endswith("/.") else str(u).replace("\\", "/")
            if _P.path_under(un_u, L):
                common["tmp"] += b
                rel_l = _P.path_parts(un_u[len(l_pref):] if len(un_u) > len(l_pref) else "")
                if len(rel_l) >= 2 and rel_l[0] in ("cache", "jobs") and rel_l[1] != ".":
                    ent = local.setdefault(rel_l[1], {"cache": 0, "scratch": 0})
                    ent["cache" if rel_l[0] == "cache" else "scratch"] += b
                    if m:
                        ent["m"] = max(ent.get("m", 0), m)
                        if rel_l[0] == "cache":
                            ent["cache_m"] = max(ent.get("cache_m", 0), m)
                continue
            rel = un_u[len(b_pref):] if _P.path_under(un_u, base) and len(un_u) > len(b_pref) else un_u
            parts = _P.path_parts(rel)
            if not parts or parts == ["."]:
                common["other"] += b
                continue
            mpid, mroot = next(((pid, path) for path, pid in pmap if _P.path_under(un_u, path)), (None, None))
            top_dir = parts[0]
            if top_dir == "users":
                has_users = True
            if mpid is not None or (top_dir in ("projects", "runs") and len(parts) >= 2):
                pid = mpid if mpid is not None else parts[1]
                pe = projs.setdefault(pid, {"b": 0, "m": None, "d24": 0, "top": [], "dir": None})
                real_root = mroot or (b_pref + top_dir + "/" + parts[1])
                real_rel = real_root[len(b_pref):] if _P.path_under(real_root, base) and len(real_root) > len(b_pref) else real_root
                if not pe["dir"] or (real_rel.startswith("runs/"), len(real_rel)) < (pe["dir"].startswith("runs/"), len(pe["dir"])):
                    pe["dir"] = real_rel
                pe["b"] += b
                if m and (not pe["m"] or m > pe["m"]):
                    pe["m"] = m
                if r.get("pb") is not None and r.get("pt") and r.get("t") and r["t"] - r["pt"] <= 86400 * 2:
                    pe["d24"] += b - r["pb"]
                if mroot is not None:
                    un_clean = _P.norm_path(un_u)
                    m_pref = mroot if mroot.endswith("/") else mroot + "/"
                    sub = un_clean[len(m_pref):] if _P.path_under(un_clean, mroot) and len(un_clean) > len(m_pref) else "."
                elif top_dir == "runs":
                    sub = "runs/" + "/".join(parts[2:]) if len(parts) > 2 else "runs"
                else:
                    sub = "/".join(parts[2:]) if len(parts) > 2 else "."
                pe["top"].append([sub, b, m])
            elif top_dir == "users" and len(parts) >= 2:
                self._user_unit(users, parts, r)
                if len(parts) == 2:
                    samples.append(r)
            elif top_dir in ("envs", "datasets", "weights", "labmon", "archive"):
                common[top_dir] += b
                if top_dir in _P.PUBLIC_RES_DIRS and rel == top_dir + "/.":
                    samples.append(r)
            else:
                common["other"] += b
        for pe in (*projs.values(), *users.values()):
            pe["top"] = sorted((x for x in pe["top"] if x[1] > 0), key=lambda x: -x[1])[:8]
        public, truncated = self._public_units(units, b_pref)
        work = {"public_units": public, "public_partial": truncated, "root": base, "b": total_b if units else None, "t": ix.get("t"), "pending": pend,
                "projects": projs, "common": common}
        if has_users:
            work["users"] = users
        # 设备号只驻留扫描索引。旧索引刷新并过冷备保留期后可删按挂点兜底。
        mounts = {}
        for r in sorted(samples, key=lambda row: row.get("ext_at") or row.get("t") or 0, reverse=True):
            devs = r.get("ext_devs") or []
            for i, mount in enumerate(r.get("ext_mounts", ())):
                mounts.setdefault(devs[i] if devs else mount["path"], mount)
        if mounts:
            work["ext_mounts"] = list(mounts.values())[:8]
        return work, local
