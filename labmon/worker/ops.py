"""唯一远端队列编辑与受限日志操作实现（#690 U6 / #725，只用 Python 3.8+ 标准库）。

SSH 通道（经 link.SSHLink）与出站 Agent 通道（经 labmon_agent._load_worker_ops）严格共用本模块，
彻底消除 queuectl._REMOTE_* 内联源码串与 labmon_agent._op_queue_* 手抄平行实现：
- 清单解析、依赖提示、并行窗口死锁、路径安全围栏与 .env 改写全部复用同包 worker.pure；
- 跨平台文件锁（POSIX flock / Windows LockFileEx）、原子替换与 .env 解析全部复用同包 worker.osutil；
- 不 import labmon 其余模块，自动随 worker_bundle 打包下发至远端 worker_home/worker/ops.py。
"""
from collections import Counter
import hashlib
import json
from contextlib import ExitStack
import os
import re
import threading
import time

from . import osutil as _OS
from . import pure as _P

_ATTEMPT_RC_RE = re.compile(r"(.+)\.a\d+\.rc$")
JOB_LOG_MAX_BYTES = 64 * 1024


class _OpError(Exception):
    """操作受控拒绝或远端前置校验失败（映射为结构化 {ok: False, code, error}）。"""

    def __init__(self, code, error):
        super().__init__(error)
        self.code = int(code)
        self.error = str(error)


def _err(code, error):
    return {"ok": False, "code": int(code), "error": str(error)}


def _expand(path):
    return os.path.abspath(os.path.expanduser(str(path)))


def _write_atomic(path, text):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp.%d.%d" % (path, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        _OS.atomic_replace(tmp, path)
    except OSError:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


class _ListLock:
    """清单与状态文件的跨进程独占锁（复用 worker.osutil.lock_file / unlock_file）。

    strict=True 时锁不上（如共享盘没起 lockd）立即抛 503 拒绝落盘，绝不吞异常绕过锁。
    """

    def __init__(self, path, strict=True, timeout=None):
        self._path = path
        self._strict = bool(strict)
        self._timeout = timeout
        self._fh = None
        self._tok = None

    def __enter__(self):
        parent = os.path.dirname(self._path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        try:
            self._fh = open(self._path, "a+", encoding="utf-8")
            self._tok = _OS.lock_file(self._fh, timeout=self._timeout)
        except OSError as e:
            if self._fh is not None:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None
            if self._strict:
                raise _OpError(503, "清单锁不上（%s），没有改动：请稍后重试" % e)
        return self

    def __exit__(self, *exc):
        if self._fh is not None:
            try:
                if self._tok is not None:
                    _OS.unlock_file(self._tok)
            finally:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None
                self._tok = None


def _safe_list_paths(root, rel):
    """安全解析清单的 (真实目标路径, 锁文件路径, 逻辑路径)。

    - 真实目标路径与锁文件路径及其父目录均经 realpath + commonpath 校验位于 root 边界内，防止符号链接逃逸；
    - 当登记清单本身是指向 root 内另一文件的符号链接（如 q.txt -> actual.txt）时：
      锁路径保持 <realpath(root)>/<rel>.lock，与 worker.queue.list_lock() 锁住同一个 inode；
      读写目标返回真实路径，确保原子替换不破坏符号链接本身。
    """
    if not isinstance(root, str) or not isinstance(rel, str):
        return None
    if any(c in root or c in rel for c in ("\x00", "\r", "\n")):
        return None
    if _P.is_win_relative(root) or _P.has_path_anchor(rel) or ".." in _P.path_parts(rel):
        return None
    rr = os.path.realpath(os.path.expanduser(root))
    logical = os.path.normpath(os.path.join(rr, rel))
    target = os.path.realpath(logical)
    lock_path = logical + ".lock"
    lock_parent = os.path.realpath(os.path.dirname(logical))
    lock_real = os.path.realpath(lock_path)
    try:
        if os.path.commonpath((rr, target)) != rr:
            return None
        if os.path.commonpath((rr, lock_parent)) != rr:
            return None
        if os.path.commonpath((rr, lock_real)) != rr:
            return None
    except ValueError:
        return None
    return target, lock_path, logical


def _safe_join(root, rel):
    """在真实路径边界内安全拼接 (root, rel)，防止 .. 穿越、绝对路径、控制字符与符号链接逃逸。"""
    res = _safe_list_paths(root, rel)
    return res[0] if res else None


def _queue_dirs(root, jobs, *, missing_state=None):
    """一次解析清单环境，返回状态目录与日志目录。"""
    envf = _safe_join(root, re.sub(r"\.txt$", ".env", jobs))
    if not envf:
        raise _OpError(400, "清单环境文件路径越界")
    try:
        with open(envf, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except FileNotFoundError:
        if missing_state:
            return _OS.queue_dirs(root, "", state=missing_state)
        text = ""
    except OSError as e:
        raise _OpError(503, "清单环境文件不可读") from e
    return _OS.queue_dirs(root, text)


def joint_dirs(root, jobs, fences, env_from=None, *, remove=False, saved_state=None):
    """先核 .env 再读它。清单、环境、状态、日志均须同时满足所有围栏。"""
    jp = _safe_join(root, jobs)
    ep = _safe_join(root, re.sub(r"\.txt$", ".env", jobs))
    if not jp or not ep or (not remove and not os.path.isfile(jp)) or _P.sensitive_root_reason(os.path.realpath(root)):
        raise _OpError(403, "联合清单路径无效")
    for prefix in fences:
        if any(path and not _P.user_fence_inside(path, prefix, True) for path in (root, jp, ep, env_from)):
            raise _OpError(403, "清单或环境文件越界")
    dirs = _queue_dirs(root, jobs, missing_state=saved_state)
    paths = dirs + (saved_state,) if saved_state else dirs
    for prefix in fences:
        if any(not _P.path_under(d, prefix) or not _P.user_fence_inside(d, prefix, True) for d in paths):
            raise _OpError(403, "状态或日志目录越界")
    return dirs


def _checked_dirs(item):
    if "joint_fences" not in item:
        return _queue_dirs(item["root"], item["jobs"])
    dirs = joint_dirs(item["root"], item["jobs"], item["joint_fences"])
    if item.get("joint_id"):
        try:
            with open(os.path.join(dirs[0], _P.JOINT_STATE), encoding="utf-8") as f:
                if f.read() == item["joint_id"]:
                    return dirs
        except OSError:
            pass
        raise _OpError(409, "联合登记已变化，请刷新后重试")
    return dirs


def _soft(err, strict):
    """strict=True（锁内核对共享清单认领）时：只有文件/目录不存在算空，其它读错抛出，绝不把读不了当成没认领。"""
    if strict and not isinstance(err, FileNotFoundError):
        raise err


def _read_state(st_dir, strict=False):
    cur, done, failed = set(), set(), set()
    cf = os.path.join(st_dir, "current")
    if strict or os.path.exists(cf):
        try:
            with open(cf, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh.read().splitlines():
                    p = line.split()
                    if p:
                        cur.add(p[0])
        except OSError as e:
            _soft(e, strict)
    try:
        for fn in os.listdir(st_dir):
            if fn.endswith(".done"):
                done.add(fn[:-5])
            elif fn.endswith(".failed"):
                failed.add(fn[:-7])
    except OSError as e:
        _soft(e, strict)
    return cur, done, failed


def _read_claims(st_dir, strict=False, bindings=None, require_host=False):
    """读取 current 里每行的放行主机与 attempt 段（{任务: (主机, attempt)}）以及待核验 .verify 集合。"""
    claims, verify = {}, set()
    cf = os.path.join(st_dir, "current")
    if strict or os.path.exists(cf):
        try:
            with open(cf, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh.read().splitlines():
                    p = line.split()
                    if p:
                        if require_host and (len(p) < 5 or p[0] in claims):
                            raise _OpError(409, "无法确认在跑行归属，暂不能设置 per_host")
                        att_tok = p[5] if (len(p) > 5 and _P.parse_attempt(p[5]) is not None) else ""
                        claims[p[0]] = (p[4] if len(p) > 4 else "", att_tok)
                        if bindings is not None and (len(p) == 9 or _P.pending_start(p)) and p[8].isdigit():
                            bindings[p[0]] = dict(exec_pool=p[7], generation=int(p[8]))
                            if _P.pending_start(p):
                                bindings[p[0]]["pending_start"] = True
        except OSError as e:
            _soft(e, strict)
    try:
        verify = {fn[:-7] for fn in os.listdir(st_dir) if fn.endswith(".verify")}
    except OSError as e:
        _soft(e, strict)
    return claims, verify


def _locked_state(st_dir, bindings=None, *, require_host=False):
    """清单锁内改清单前严格读取状态：只有不存在才算空，其余 I/O 错误返回 503 拒绝改动。"""
    try:
        cur, done, failed = _read_state(st_dir, strict=True)
        claims, verify = _read_claims(st_dir, strict=True, bindings=bindings, require_host=require_host)
        return cur, done, failed, claims, verify
    except OSError as e:
        raise _OpError(503, "读不了清单的状态目录（%s），这次不改" % e)


def _collect_disk_deps(project, root, jobs, parsed, cur, done, failed, peer_queues):
    """收集本清单及同域其他已登记清单的实盘依赖状态（复用 worker.pure.list_dep_marks）。"""
    m_done, m_failed, m_pending = _P.list_dep_marks([nm for _, nm, _, _ in parsed], done, failed, cur)
    d_done = {(project, n) for n in m_done}
    d_failed = {(project, n) for n in m_failed}
    d_pending = {(project, n) for n in m_pending}
    for item in (peer_queues or ()):
        if not isinstance(item, (list, tuple)) or len(item) < 3:
            continue
        qp, pr, pj = item[0], item[1], item[2]
        p_cur, p_done, p_failed = _read_state(_queue_dirs(pr, pj)[0])
        p_names = []
        pjp = _safe_join(pr, pj)
        if pjp and os.path.isfile(pjp):
            try:
                with open(pjp, "r", encoding="utf-8", errors="replace") as pfh:
                    p_names = [pnm for _, pnm, _, _ in _P.parse_job_lines(pfh.read())]
            except OSError:
                p_names = []
        pm_done, pm_failed, pm_pending = _P.list_dep_marks(p_names, p_done, p_failed, p_cur)
        d_done |= {(qp, n) for n in pm_done}
        d_failed |= {(qp, n) for n in pm_failed}
        d_pending |= {(qp, n) for n in pm_pending}
    return sorted(d_done), sorted(d_failed), sorted(d_pending)


def rewrite_par_header(text, par=None, per_host=None):
    """保留未改字段、其他注释和正文。0 只用于删除单机上限。"""
    old = _P.list_per_host(text)
    if per_host is not None:
        _P.check_per_host(per_host)
    if par is not None and (type(par) is not int or not 1 <= par <= _P.PAR_MAX):
        raise ValueError("par 必须是 1..%d 的整数" % _P.PAR_MAX)
    if par is None and per_host is None:
        raise ValueError("请指定 par 或 per_host")
    if par is not None:
        m = _P.PAR_RE.search(text)
        if m:
            text = text[:m.start(1)] + str(par) + text[m.end(1):]
        elif old:
            header = next(h for h in _P.LIST_HEADER.finditer(text) if _P.PER_HOST_RE.search(h.group()))
            text = text[:header.end()] + " par=%d" % par + text[header.end():]
        else:
            text = "# labmon: par=%d\n" % par + text
    if per_host is None or not (old or per_host):
        return text
    field = "per_host=%d" % per_host
    if old:
        for h in _P.LIST_HEADER.finditer(text):
            m = _P.PER_HOST_RE.search(h.group())
            if m:
                p, end = h.start() + m.start(), h.start() + m.end()
                if per_host:
                    return text[:p] + field + text[end:]
                line = (text[h.start():p].rstrip() + text[end:h.end()]).rstrip()
                if re.fullmatch(r"#[ \t]*labmon:", line.strip()):
                    return text[:h.start()] + text[h.end() + int(text[h.end():].startswith("\n")):]
                return text[:h.start()] + line + text[h.end():]
    header = _P.PAR_RE.search(text)
    if header:
        return text[:header.end()] + " " + field + text[header.end():]
    return "# labmon: " + field + "\n" + text


def check_cycle(text, project, done=(), failed=(), running=()):
    """检查显式依赖、串行顺序与成组混合环，以及成组成员能否共同入窗。

    复用 worker.pure.parse_job_lines / list_par / dep_keys / par_window_blocks；
    看板写前校验（queuectl.check_local_cycle）、SSH 远端执行与 Agent 本地执行统一调用本函数。
    """
    par = _P.list_par(text or "")
    done_set = set(done or ())
    fail_set = set(failed or ())
    run_set = set(running or ())
    run_order, wait_order, cmds = [], [], {}
    for _, nm, cmd, _ in _P.parse_job_lines(text or ""):
        if nm in cmds or nm in done_set or nm in fail_set:
            continue
        cmds[nm] = cmd
        if nm in run_set:
            run_order.append(nm)
        else:
            wait_order.append(nm)
    order = run_order + wait_order
    active = set(order)
    adj = {n: [] for n in order}
    deps_map, groups = {}, {}
    for n in wait_order:
        hints = _P.normalize_hold(n, _P.job_hints(cmds[n]))
        if hints["gang"]:
            groups.setdefault(hints["gang"], []).append(n)
        for p, dn, _ in _P.dep_keys(hints, project):
            if p == project and dn == n:
                return "%s → %s（自依赖成环）" % (n, n)
            if p == project and dn in active and dn not in adj[n]:
                adj[n].append(dn)
                deps_map.setdefault(n, []).append((p, dn))
    if par <= 1:
        for i in range(1, len(order)):
            u, v = order[i], order[i - 1]
            if v not in adj[u]:
                adj[u].append(v)

    # 同组必须同时开跑。缩成一个节点后，成员间任何显式依赖或串行顺序都形成硬环。
    if groups:
        leader = {n: ns[0] for ns in groups.values() for n in ns}
        merged = {}
        for n, deps in adj.items():
            merged.setdefault(leader.get(n, n), []).extend(leader.get(d, d) for d in deps)
        adj = merged
    # 用显式栈避免长反向链超过解释器递归深度。
    seen = set()
    for start in adj:
        if start in seen:
            continue
        stack, pos = [(start, iter(adj[start]))], {start: 0}
        while stack:
            n, edges = stack[-1]
            v = next(edges, None)
            if v is None:
                seen.add(n)
                del pos[n]
                stack.pop()
            elif v in pos:
                path = [x for x, _ in stack[pos[v]:]] + [v]
                return " → ".join(path) + ("（含成组约束）" if groups else "")
            elif v not in seen:
                pos[v] = len(stack)
                stack.append((v, iter(adj[v])))
    if groups and par > 1:
        try:
            limit = _P.list_per_host(text)
        except ValueError as exc:
            return str(exc)
        mates = {}
        for members in groups.values():
            if (conflict := _P.gang_quota_conflict(limit, len(members))):
                return conflict
            keys = {(project, n) for n in members}
            mates.update(dict.fromkeys(keys, keys))
        lanes = [(project, order, deps_map, par)]
        if _P.par_window_blocks(lanes, {(project, n) for n in order}, mates):
            return "%s（par=%d）" % (_P.PAR_WIN_DEADLOCK_MARK, par)
    return None


# ---------------- 全部 12 个远端队列与受限日志操作 ----------------
def op_queue_ls(cfg, **_ctx):
    out = []
    for item in cfg.get("items") or ():
        root, jobs = item.get("root", ""), item.get("jobs", "")
        jp = _safe_join(root, jobs)
        if not jp or not os.path.isfile(jp):
            out.append({"root": root, "jobs": jobs, "error": "清单文件不存在：%s" % (jp or jobs), "rows": [], "par": 1})
            continue
        st_dir = _checked_dirs(item)[0]
        try:
            with open(jp, "r", encoding="utf-8", errors="replace") as fh:
                txt = fh.read()
        except OSError as e:
            out.append({"root": root, "jobs": jobs, "error": str(e), "rows": [], "par": 1})
            continue
        cur, done, failed = _read_state(st_dir)
        bindings = {} if item.get("joint_id") else None
        claims, verify = _read_claims(st_dir, bindings=bindings)
        par = _P.list_par(txt)
        try:
            per_host = _P.list_per_host(txt)
        except ValueError as exc:
            out.append(dict(root=root, jobs=jobs, par=par, rows=[], error=str(exc)))
            continue
        rows = []
        for _, nm, _, raw in _P.parse_job_lines(txt):
            st = (
                "running" if nm in cur else
                ("done" if nm in done else
                 ("failed" if nm in failed else
                  ("verify" if nm in verify else "pending")))
            )
            row = {"name": nm, "status": st, "line": raw.strip()}
            if st == "running" and claims.get(nm, ("", ""))[0]:
                row["host"] = claims[nm][0]
                if bindings:
                    row.update(bindings.get(nm, {}))
            rows.append(row)
        out.append({
            "root": root, "jobs": jobs, "par": par, "per_host": per_host, "rows": rows,
            "done": sorted(done), "failed": sorted(failed), "running": sorted(cur),
        })
    return {"ok": True, "items": out}


class ScratchError(_OpError):
    """区分语法错误和消费者能力不足，供联合登记返回具体原因。"""

    reason = None


def check_scratch(lines, unsupported, joint=False):
    for name, cmd in lines:
        hints = _P.normalize_hold(name, _P.job_hints(cmd))
        error = _P.hint_error(hints, joint and not _P.is_hold(name))
        if error:
            exc = ScratchError(400, error)
            exc.reason = "model" if error == _P.JOINT_ERRORS["model"] else "gpu_count" if hints.get("gpu_error") else None
            raise exc
        if unsupported and hints.get("scratch"):
            raise ScratchError(409, _P.SCRATCH_UPGRADE)


def _check_limits(cfg, lines, ctx):
    check_scratch(lines, cfg.get("scratch_unsupported"), cfg.get("joint_id"))
    if not cfg.get("job_limit"):
        return
    check = ctx.get("limit_check")
    if not check:
        raise _OpError(409, "请先升级远端时长准入模块")
    check(cfg["job_limit"], lines)


def move_path(home, key):
    return os.path.join(_P.joint_dir(home), key + ".moves")


def _edit_journal(cfg, ctx):
    """只使用代办端的登记目录，清单实例已由 _checked_dirs 在锁内核对。"""
    key, home = cfg.get("joint_id"), ctx.get("default_worker_home")
    if not key or not home:
        return None, {}
    if "joint_fences" not in cfg or not re.fullmatch("[0-9a-f]{32}", key):
        raise _OpError(409, "无法核实联合登记")
    journal = move_path(home, key)
    try:
        return journal, _P.read_reg(journal)
    except FileNotFoundError:
        return journal, {}
    except (ValueError, TypeError, OSError) as exc:
        raise _OpError(503, "移池记录不可核实，未改清单") from exc


_CONTROL = ".labmon-control"


def _edit_list(path, text, state):
    # 让两次采样间的删后同名补回也有凭据。普通尾部追加不换代。
    _write_atomic(os.path.join(state, _CONTROL), str(time.time_ns()))
    _write_atomic(path, text)


def _edit_rows(cfg, ctx, path, text, names, state, *, adding=False):
    """剪行先撤行再清意图；追加先清残留或恢复原意图，再让行可见。"""
    journal, moves = _edit_journal(cfg, ctx)
    removed = {n: moves.pop(n) for n in names if n in moves}
    if adding:
        saved = cfg.get("moves", {}) if cfg.get("restore") else {}
        restoring = names.intersection(saved)
        for name in restoring:
            row = saved[name]["row"]
            if not journal or (row["joint"], row["project"], row["name"]) != (cfg["joint_id"], cfg["project"], name):
                raise _OpError(409, "移池记录与源清单不符")
            moves[name] = saved[name]
        if removed or restoring:
            _write_atomic(journal, json.dumps(moves))
    if adding and not cfg.get("before"):
        _write_atomic(path, text)
    else:
        _edit_list(path, text, state)
    if removed and not adding:
        try:
            _write_atomic(journal, json.dumps(moves))
        except OSError as exc:
            raise _OpError(502, "清单已写入，移池记录清理失败") from exc
    return removed


def op_queue_add(cfg, *, allow_shared=True, **_ctx):
    root, jobs, project = cfg["root"], cfg["jobs"], cfg["project"]
    new_items = list(cfg.get("items") or ())
    before = cfg.get("before")
    if cfg.get("restore") and not allow_shared and not cfg.get("same_ok"):
        return _err(400, "固定清单写回须按原行核对")
    paths = _safe_list_paths(root, jobs)
    jp = paths[0] if paths else None
    if not jp or not os.path.isfile(jp):
        return _err(404, "清单文件不存在：%s" % (jp or jobs))
    with _ListLock(paths[1]):
        with open(jp, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
        st_dir = _checked_dirs(cfg)[0]
        cur, done, failed, _cl, _vf = _locked_state(st_dir)
        parsed = _P.parse_job_lines(txt)
        existing = {nm for _, nm, _, _ in parsed} | cur
        have = {}
        for _, nm, _, raw in parsed:
            have.setdefault(nm, raw.strip())
        already = [it["name"] for it in new_items if cfg.get("same_ok") and have.get(it["name"]) == it["line"].strip()]
        dup = [it["name"] for it in new_items if it["name"] in existing and it["name"] not in already]
        if dup:
            return _err(409, "清单中已存在同名任务：%s" % "、".join(dup))
        new_items = [it for it in new_items if it["name"] not in already]
        raw_lines = txt.splitlines()
        ins_lines = [it["line"] for it in new_items]
        if not new_items:
            merged_lines = raw_lines
        elif cfg.get("restore"):
            pos = {}
            for idx, nm, _, _ in parsed:
                pos.setdefault(nm, idx)
            at = {}
            for it in new_items:
                at.setdefault(pos.get(it.get("before")), []).append(it["line"])
            merged_lines = []
            for i, line in enumerate(raw_lines):
                merged_lines += at.get(i, []) + [line]
            merged_lines += at.get(None, [])
        elif before:
            hit_idx = next((idx for idx, nm, _, _ in parsed if nm == before), None)
            if hit_idx is None:
                return _err(404, "找不到插前目标任务：%s" % before)
            if before in cur or before in done or before in failed:
                return _err(409, "任务 %s 已在运行或已结束，不能插在它前面" % before)
            merged_lines = raw_lines[:hit_idx] + ins_lines + raw_lines[hit_idx:]
        else:
            merged_lines = raw_lines + ins_lines
        merged_txt = "\n".join(merged_lines) + ("\n" if merged_lines else "")
        cyc = new_items and check_cycle(merged_txt, project, done, failed, cur)
        if cyc:
            return _err(400, "写入后依赖成环，已拒绝落盘：%s" % cyc)
        if new_items:
            _check_limits(cfg, [(n, cmd) for _, n, cmd, _ in _P.parse_job_lines("\n".join(ins_lines))], _ctx)
            if cfg.get("preview") and cfg.get("job_limit"):
                return {"ok": True}
        if new_items and not cfg.get("preview"):
            _edit_rows(cfg, _ctx, jp, merged_txt, {it["name"] for it in new_items}, st_dir, adding=True)
    return dict(ok=True, added=[it["name"] for it in new_items], already=already,
                total=len(_P.parse_job_lines(merged_txt)), before=before)


def _list_removable_marks(st_dir, targets, *, shared=False, keep_names=(), cur=(), entries=None):
    """枚举目标任务在状态目录中可清理的残留标记文件名（仅 .rc / .a<N>.rc / .failed / .verify，绝不动 .done）。

    op_queue_rm（真删与 --dry-run）与 op_queue_retry 共用唯一实现（#871）。
    按完整任务名与队列类型区分归属：
    - .rc / .failed / .verify 严格按完整任务名精确匹配；
    - .a<N>.rc 仅在共享队列（shared=True 或状态目录存在 attempts.json）下生效，
      且其完整基名（去掉 .rc）不属于保留任务（keep_names）或正在运行任务（cur），
      避免清单中同时存在 train 与 train.a1 时误删 train.a1.rc。
    """
    tset = set(targets or ())
    if not tset or not st_dir:
        return []
    if entries is None:
        try:
            entries = os.listdir(st_dir)
        except OSError:
            return []
    is_shared = bool(shared) or ("attempts.json" in entries)
    protected = set(keep_names or ()) | set(cur or ())
    found = []
    for fn in sorted(entries):
        matched = False
        for ext in (".rc", ".failed", ".verify"):
            if fn.endswith(ext) and fn[:-len(ext)] in tset:
                found.append(fn)
                matched = True
                break
        if matched:
            continue
        if is_shared and fn.endswith(".rc"):
            base = fn[:-3]
            if base in protected:
                continue
            m = _ATTEMPT_RC_RE.match(fn)
            if m and m.group(1) in tset:
                found.append(fn)
    return found


def _remove_marks(st_dir, mark_files, *, strict=False, releases=None):
    """按安全顺序删除状态标记：先删 .rc / .a<N>.rc，后删 .failed / .verify（绝不动 .done）。"""
    rcs = [fn for fn in mark_files if fn.endswith(".rc")]
    others = [fn for fn in mark_files if not fn.endswith(".rc")]
    for fn in rcs + others:
        src = os.path.join(st_dir, fn)
        if releases and fn in releases:
            _OS.atomic_replace(src, os.path.join(st_dir, releases[fn]))
            continue
        try:
            os.remove(src)
        except OSError as e:
            _soft(e, strict)


def _is_shared_claim(claim, shared):
    host, attempt = claim
    return bool(attempt or (shared and host))


def _force_claims(st_dir, busy, claims, shared, alive, act_hint, *, pending=()):
    joint = bool(busy) and os.path.lexists(os.path.join(st_dir, _P.JOINT_STATE))
    if joint and not all(n in pending and claims[n][1] for n in busy):
        raise _OpError(409, "联合认领尚未结清，只能在确认旧进程已退出后收回未决启动")
    not_claim = [n for n in busy if not _is_shared_claim(claims.get(n, ("", "")), shared)]
    if not_claim:
        raise _OpError(409, "--force 只用于共享清单认领行：%s" % "、".join(not_claim))
    live = ["%s（主机 %s）" % (n, claims[n][0]) for n in busy if claims[n][0] in alive]
    if live and not joint:
        raise _OpError(409, "所在主机还在线，不能 --force %s：%s；要停先用 labmon queue kill" % (act_hint, "、".join(live)))
    forced = []
    for n in busy:
        host, attempt = claims[n]
        item = {"name": n, "host": host, "attempt": attempt}
        try:
            with open(os.path.join(st_dir, "%s.%s.rc" % (n, attempt)), encoding="utf-8", errors="replace") as fh:
                item["rc"] = fh.read().strip()
                if joint and _P.valid_exit(item["rc"]):
                    raise _OpError(409, "已收到本次退出码，请等待结算")
        except OSError as exc:
            _soft(exc, joint)
        forced.append(item)
    return forced


def _drop_current(st_dir, drop_names):
    """调用方持清单锁，只移除指定认领行。"""
    if not drop_names:
        return
    cf = os.path.join(st_dir, "current")
    with open(cf, encoding="utf-8", errors="replace") as fh:
        keep = [line for line in fh.read().splitlines() if line.split() and line.split()[0] not in drop_names]
    if keep or os.path.lexists(os.path.join(st_dir, _P.JOINT_STATE)):
        _write_atomic(cf, "\n".join(keep) + "\n")
    else:
        os.remove(cf)


def op_queue_rm(cfg, **_ctx):
    root, jobs = cfg["root"], cfg["jobs"]
    project = cfg.get("project") or ""
    names = list(dict.fromkeys(cfg.get("names") or ()))
    cascade_after = bool(cfg.get("cascade_after"))
    dry_run = bool(cfg.get("dry_run"))
    shared = bool(cfg.get("shared"))
    force = bool(cfg.get("force"))
    if force and not shared:
        return _err(409, "--force 只用于共享清单")
    expect = cfg.get("expect")
    want = set(names)
    paths = _safe_list_paths(root, jobs)
    jp = paths[0] if paths else None
    if not jp or not os.path.isfile(jp):
        return _err(404, "清单文件不存在：%s" % (jp or jobs))
    with _ListLock(paths[1]):
        with open(jp, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
        st_dir = _checked_dirs(cfg)[0]
        cur, done, _failed, claims, _vf = _locked_state(st_dir)
        direct_busy = [n for n in names if n in cur]
        if not force and direct_busy and not cascade_after:
            return _err(409, "任务正在运行中，禁止删除：%s" % "、".join(direct_busy))
        parsed = _P.parse_job_lines(txt)
        present = {nm for _, nm, _, _ in parsed}
        gone = []
        cascaded = []
        downstream = []
        if expect is not None:
            if not force and direct_busy:
                return _err(409, "任务正在运行中，禁止删除：%s" % "、".join(direct_busy))
            have = {}
            for _, nm, _, raw in parsed:
                have.setdefault(nm, raw.strip())
            gone = [n for n in names if n not in present]
            changed = [n for n in names if n in present and have[n] != (expect.get(n) or "").strip()]
            if changed:
                return _err(409, "源清单里这几行刚被改过，没有删：%s" % "、".join(changed))
            want = set(names) - set(gone)
            removed = [n for n in names if n not in gone]
        else:
            missing = [n for n in names if n not in present]
            if missing:
                return _err(404, "清单中找不到任务：%s" % "、".join(missing))
            downstream = _P.after_closure(parsed, project, want, done=done)
            if cascade_after:
                cascaded = downstream
                want = want | set(cascaded)
                removed = list(names) + [n for n in cascaded if n not in set(names)]
                cascade_busy = [n for n in cascaded if n in cur]
                if not force and (direct_busy or cascade_busy):
                    parts = []
                    if direct_busy:
                        parts.append("、".join(direct_busy))
                    if cascade_busy:
                        parts.append("级联展开命中：%s" % "、".join(cascade_busy))
                    return _err(409, "任务正在运行中，禁止删除（%s）" % "；".join(parts))
            else:
                removed = list(names)
        forced = _force_claims(st_dir, [n for n in removed if n in cur], claims, shared,
                               set(cfg.get("alive") or ()), "删除") if force else []
        if downstream and not cascade_after:
            return _err(
                409,
                "清单内仍有未完成任务通过 after= 依赖待删任务，禁止漏删下游：%s（如需一并移除失败任务及全部 after= 下游，请加 --cascade-after）"
                % "、".join(downstream),
            )
        forced_names = {f["name"] for f in forced}
        cleaned_marks = (
            _list_removable_marks(st_dir, want, shared=shared, keep_names=present - want, cur=cur - forced_names)
            if expect is None else []
        )
        drop_idx = {idx for idx, nm, _, _ in parsed if nm in want}
        raw_lines = txt.splitlines()
        kept = [line for i, line in enumerate(raw_lines) if i not in drop_idx]
        new_txt = "\n".join(kept) + ("\n" if kept else "")
        if not dry_run:
            _edit_rows(cfg, _ctx, jp, new_txt, want, st_dir)
            _drop_current(st_dir, forced_names)
            if cleaned_marks:
                _remove_marks(st_dir, cleaned_marks)
    return dict(ok=True, dry_run=dry_run, removed=removed, cascaded=cascaded, forced=forced,
                cleaned_marks=cleaned_marks, gone=gone, remaining=len(_P.parse_job_lines(new_txt)))


def _wake_queue(jp, previous=None):
    """两次触碰都只向前写，避免低精度盘上第二次触碰中断时恢复休眠签名。"""
    st = os.stat(jp)
    floor = max(st.st_mtime_ns, previous or 0)
    for delta in (1, 1000000000, 2000000000, 4000000000):
        os.utime(jp, ns=(st.st_atime_ns, max(time.time_ns(), floor + delta)))
        if os.stat(jp).st_mtime_ns > floor:
            return st.st_mtime_ns
    raise OSError("无法改变清单签名")


def _retry_locked(jp, st_dir, targets, present, cur, cur_after, shared):
    """先原子预留本批代次，再解除任何调度阻挡。中断时探针和下次重跑按原文件身份恢复。"""
    path = os.path.join(st_dir, _OS.RETRY_FILE)
    versions = _OS.retry_versions(st_dir)
    if not versions["seq"]:
        versions["state_id"] += "-" + os.urandom(16).hex()
    seq = versions["seq"] + 1
    entries = os.listdir(st_dir)
    marks = _list_removable_marks(st_dir, targets, shared=shared, keep_names=present - set(targets), cur=cur_after,
                                  entries=entries)
    stale = _OS.released_marks(versions, entries)
    pending = versions.setdefault("pending", {})
    previous_mtimes = {}
    for fn in marks:
        if fn.endswith(".failed"):
            job = fn[:-len(".failed")]
            st = os.stat(os.path.join(st_dir, fn))
            previous_mtimes[job] = st.st_mtime
            old = _OS.failure_seq(versions, job, st)
            pending[job] = [_OS.failure_signature(st), old]
            if not old and versions.get("marker_identity"):
                versions.setdefault("initial_ids", {})[job] = _OS.initial_failure_id(versions, st)
    versions["jobs"].update(dict.fromkeys(targets, seq))
    versions["seq"] = seq
    releases = {job + ".failed": _OS.released_name(versions, job) for job in previous_mtimes}
    _write_atomic(path, json.dumps(versions, ensure_ascii=False))
    # 预留成功后先唤醒再放行，触碰失败不删标记。即使进程在删除中途退出也已有唤醒信号。
    previous = _wake_queue(jp)
    try:
        _drop_current(st_dir, cur - cur_after)
        _remove_marks(st_dir, marks, strict=True, releases=releases)
    finally:
        # 混版期再通知只监听清单的旧 worker。新版在清单锁内复核休眠，不依赖这次触碰。
        _wake_queue(jp, previous)
    for job in targets:
        pending.pop(job, None)
    if not pending:
        del versions["pending"]
    _write_atomic(path, json.dumps(versions, ensure_ascii=False))
    # 版本已确认才可删放行凭据。清理中断时由下次成功重跑一并回收。
    _remove_marks(st_dir, stale + list(releases.values()))
    initial = versions.get("initial_ids", {})
    return seq, versions["state_id"], {n: initial[n] for n in targets if n in initial}, previous_mtimes


MAINTENANCE_VERSION = 2
KILL_PENDING = "已有不同处置或操作人的终止请求"


def _maintenance_locks(locks, cfg, paths):
    m = cfg["maintenance"]
    home = _expand(m["home"])
    try:
        for path in (_P.LEASE_FILE, "hosts/registry"):
            locks.enter_context(_OS.file_lock(os.path.join(home, path + ".lock"), nonblocking=True))
        _checked_dirs(cfg)
        if os.path.islink(paths[1]) or os.path.realpath(paths[2]) != paths[2]:
            raise _OpError(403, "请使用清单的真实登记路径")
    except OSError:
        raise _OpError(409, "租约或登记正忙")


def _maintenance_registration(cfg, jp, state):
    """在租约、登记、清单三把锁内复核，不回传命令、环境或登记原文。"""
    m = cfg["maintenance"]
    home = _expand(m["home"])
    root, jobs = cfg["root"], cfg["jobs"]
    paths = _safe_list_paths(root, jobs)
    if not cfg["joint_fences"] or not paths or paths[0] != jp or not os.path.samefile(paths[2], jp):
        raise ValueError
    if cfg.get("joint_id"):
        path = os.path.join(_P.joint_dir(home), cfg["joint_id"] + ".json")
    else:
        if os.path.lexists(os.path.join(state, _P.JOINT_STATE)):
            raise ValueError
        path = os.path.join(home, "hosts", m["host"], _P.SHARED_SUB if cfg.get("shared") else "queues", m["file"])
    reg = _P.read_reg(path)
    if (reg["project"], reg["root"], reg["jobs"]) != (cfg["project"], root, jobs):
        raise ValueError
    if cfg.get("joint_id"):
        auth, holder, now = _P.joint_snapshot(home)
        g = m["grant"]
        if (auth["revision"] != m["revision"] or auth["grants"][g["joint"]] != m["entry"]
                or not _P.joint_authorized(auth, g, reg, m["via"], g["pool"], holder, now)
                or cfg["joint_fences"] != m["entry"]["fences"] or state != m["state"]):
            raise ValueError
    elif "joint" in reg or _P.lease_snapshot(home)[0] != m["holder"]:
        raise ValueError
    return reg, path


def _maintenance_version(cfg, jp, txt, state, name):
    reg, path = _maintenance_registration(cfg, jp, state)
    root, jobs = cfg["root"], cfg["jobs"]
    marker = os.path.join(state, name + ".failed")
    if not os.path.isfile(marker) or any(os.path.islink(os.path.join(state, f))
            for f in (name + ".failed", "current", _OS.RETRY_FILE, _P.JOINT_STATE)):
        raise ValueError
    versions = _OS.retry_versions(state)
    st = os.stat(marker)
    env = _safe_join(root, re.sub(r"\.txt$", ".env", jobs))
    identity = (reg, _P.file_sig(path, strict=True), jp, _P.file_sig(jp, strict=True), txt,
                env, _P.file_sig(env), os.path.realpath(state), versions["state_id"], versions["seq"],
                _OS.failure_seq(versions, name, st), _OS.failure_signature(st), st.st_ctime_ns,
                _OS.initial_failure_id(versions, st))
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def op_queue_retry(cfg, **_ctx):
    root, jobs, project = cfg["root"], cfg["jobs"], cfg["project"]
    names = list(cfg.get("names") or ())
    all_failed = bool(cfg.get("all_failed"))
    force = bool(cfg.get("force"))
    shared = bool(cfg.get("shared"))
    alive = set(cfg.get("alive") or ())
    paths = _safe_list_paths(root, jobs)
    jp = paths[0] if paths else None
    if not paths or not jp or not os.path.isfile(jp):
        return _err(404, "清单文件不存在：%s" % (jp or jobs))
    m = cfg.get("maintenance")
    with ExitStack() as locks:
        if m is not None:
            if (not isinstance(m, dict) or m.get("version") != MAINTENANCE_VERSION or len(names) != 1
                    or all_failed or force or not cfg.get("joint_fences") or not m.get("home")
                    or m.get("phase") not in ("preview", "retry")):
                return _err(400, "仅允许代为重跑一个失败任务")
            _maintenance_locks(locks, cfg, paths)
        locks.enter_context(_ListLock(paths[1], timeout=2 if m else None))
        with open(jp, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
        st_dir = _checked_dirs(cfg)[0]
        bindings = {} if cfg.get("joint_id") and "joint_fences" in cfg else None
        cur, done, failed, claims, verify = _locked_state(st_dir, bindings)
        pending = {n for n, b in (bindings or {}).items() if b.get("pending_start")}
        parsed = _P.parse_job_lines(txt)
        present_order = list(dict.fromkeys(nm for _, nm, _, _ in parsed))
        present = set(present_order)
        forced = []
        if m is not None:
            name = names[0]
            commands = [cmd for _, n, cmd, _ in parsed if n == name]
            if (name not in failed or name in verify | done | cur | pending or len(commands) != 1
                    or _P.is_hold(name) or _P.job_hints(commands[0]).get("gang")):
                return _err(409, "只能重跑单条明确失败的任务")
        if all_failed:
            targets = [nm for nm in present_order if nm in failed and nm not in cur and nm not in done]
            if not targets:
                return {"ok": True, "retried": [], "all_failed": True, "forced": []}
        else:
            missing = [n for n in names if n not in present]
            if missing:
                return _err(404, "清单中找不到任务：%s" % "、".join(missing))
            busy = [n for n in names if n in cur]
            if busy and not force:
                if bindings is not None:
                    if pending.intersection(busy):
                        return _err(409, "启动未决。请核对输出，确认旧进程已退出后再用 queue retry --force 收回")
                    return _err(409, "联合任务正在启动或运行，不能收回")
                held = [
                    "%s（主机 %s）" % (n, claims[n][0])
                    for n in busy
                    if _is_shared_claim(claims.get(n, ("", "")), shared)
                ]
                tip = "；共享清单的行所在主机失联、确认那台不在跑了，可加 --force 收回：%s" % "、".join(held) if held else ""
                return _err(409, "任务正在运行中，禁止重跑：%s%s" % ("、".join(busy), tip))
            forced = _force_claims(st_dir, busy, claims, shared, alive, "重跑", pending=pending)
            already_done = [n for n in names if n in done]
            if already_done:
                return _err(409, "任务已完成（.done），不能用 queue retry 重跑：%s" % "、".join(already_done))
            not_failed = [n for n in names if n not in failed and n not in verify and n not in busy]
            if not_failed:
                return _err(409, "任务不在失败或待核验状态（缺少 .failed / .verify）：%s" % "、".join(not_failed))
            targets = names
        wanted = set(targets)
        _check_limits(cfg, [(n, cmd) for _, n, cmd, _ in parsed if n in wanted], _ctx)
        new_failed = failed - set(targets)
        cur_after = cur - {f["name"] for f in forced}
        cyc = check_cycle(txt, project, done, new_failed, cur_after)
        if cyc:
            return _err(400, "恢复待跑后依赖成环，已拒绝重跑：%s" % cyc)
        if m is not None:
            try:
                version = _maintenance_version(cfg, jp, txt, st_dir, names[0])
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                return _err(409, "租约、登记、目录或失败标记已变化")
            if m["phase"] == "preview":
                return {"ok": True, "failure_version": version}
            if not m.get("operation_id") or version != m.get("failure_version"):
                return _err(409, "预览已失效，请重新核对")
        try:
            seq, state_id, initial, previous_mtimes = _retry_locked(jp, st_dir, targets, present, cur, cur_after, shared)
        except (OSError, ValueError, TypeError, KeyError) as e:
            raise _OpError(503, "重跑未全部完成，请核对清单后重试") from e
    return {"ok": True, **({"operation_id": m["operation_id"]} if m else {}), "retried": targets, "retry_seq": seq, "state_id": state_id, "initial_ids": initial,
            "state_dir": st_dir, "previous_mtimes": previous_mtimes,
            "all_failed": all_failed, "forced": forced}


def op_queue_extract(cfg, *, allow_shared=True, **_ctx):
    root, jobs = cfg["root"], cfg["jobs"]
    names = list(cfg.get("names") or ())
    if cfg.get("cut") and not allow_shared and cfg.get("expect") is None:
        return _err(400, "固定清单剪行须提供预检原行")
    paths = _safe_list_paths(root, jobs)
    jp = paths[0] if paths else None
    if not jp or not os.path.isfile(jp):
        return _err(404, "源清单文件不存在：%s" % (jp or jobs))
    with _ListLock(paths[1]):
        with open(jp, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
        st_dir = _checked_dirs(cfg)[0]
        cur, done, failed, _cl, verify = _locked_state(st_dir)
        busy = [n for n in names if n in cur]
        if busy:
            return _err(409, "源任务正在运行中，禁止挪行：%s" % "、".join(busy))
        ended = [n for n in names if n in done or n in failed]
        if ended:
            return _err(409, "源任务已结束（.done/.failed），不能挪行：%s" % "、".join(ended))
        unsure = [n for n in names if n in verify]
        if unsure:
            return _err(409, "源任务待核验（.verify，上次中断、结果未知），先核对输出再 queue retry，不能挪行：%s" % "、".join(unsure))
        parsed = _P.parse_job_lines(txt)
        by_name = {}
        for _, nm, _, raw in parsed:
            by_name.setdefault(nm, raw.strip())
        missing = [n for n in names if n not in by_name]
        if missing:
            return _err(404, "源清单中找不到任务：%s" % "、".join(missing))
        lines = [by_name[n] for n in names]
        d_done, d_failed, d_pending = _collect_disk_deps(
            cfg.get("project") or "", root, jobs, parsed, cur, done, failed, cfg.get("peer_queues"),
        )
        want = set(names)
        drop_idx = {idx for idx, nm, _, _ in parsed if nm in want}
        anchors = {
            nm: next((n2 for i2, n2, _, _ in parsed if i2 > idx and n2 not in want), None)
            for idx, nm, _, _ in parsed if nm in want
        }
        receipt = {}
        if cfg.get("cut"):
            if cfg.get("expect") is not None and lines != cfg["expect"]:
                return _err(409, "源清单里这几行刚被改过，没有挪：请重试")
            kept = [line for i, line in enumerate(txt.splitlines()) if i not in drop_idx]
            moves = _edit_rows(cfg, _ctx, jp, "\n".join(kept) + ("\n" if kept else ""), want, st_dir)
            if moves:
                receipt["moves"] = moves
    return dict(ok=True, **receipt, lines=lines, anchors=anchors, done=sorted(done), failed=sorted(failed),
                disk_done=list(map(list, d_done)), disk_failed=list(map(list, d_failed)), disk_pending=list(map(list, d_pending)))


def op_queue_reorder(cfg, **_ctx):
    root, jobs, project = cfg["root"], cfg["jobs"], cfg.get("project", "")
    names = list(cfg.get("names") or ())
    before = cfg.get("before")
    want = set(names)
    paths = _safe_list_paths(root, jobs)
    jp = paths[0] if paths else None
    if not jp or not os.path.isfile(jp):
        return _err(404, "清单文件不存在：%s" % (jp or jobs))
    with _ListLock(paths[1]):
        with open(jp, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
        st_dir = _checked_dirs(cfg)[0]
        cur, done, failed, _cl, _vf = _locked_state(st_dir)
        busy = [n for n in names if n in cur]
        if busy:
            return _err(409, "任务正在运行中，禁止重排：%s" % "、".join(busy))
        ended = [n for n in names if n in done or n in failed]
        if ended:
            return _err(409, "任务已结束（.done/.failed），不能重排：%s" % "、".join(ended))
        parsed = _P.parse_job_lines(txt)
        first_row = {}
        for idx, nm, cmd, raw in parsed:
            first_row.setdefault(nm, (idx, cmd, raw))
        missing = [n for n in names if n not in first_row]
        if missing:
            return _err(404, "清单中找不到任务：%s" % "、".join(missing))
        before_idx = None
        if before:
            if before in want:
                return _err(400, "插前目标 %s 不能与被重排任务同名" % before)
            if before not in first_row:
                return _err(404, "找不到插前目标任务：%s" % before)
            if before in cur or before in done or before in failed:
                return _err(409, "任务 %s 已在运行或已结束，不能插在它前面" % before)
            before_idx = first_row[before][0]
            d_done, d_failed, d_pending = _collect_disk_deps(
                project, root, jobs, parsed, cur, done, failed, cfg.get("peer_queues"),
            )
            bjobs_raw = cfg.get("board_jobs")
            bjobs = {(x[0], x[1]): x[2] for x in bjobs_raw} if bjobs_raw else None
            dep_idx = _P.merge_dep_state(
                cfg.get("board_done"), cfg.get("board_failed"), cfg.get("board_pending"),
                d_done, d_failed, d_pending,
                board_jobs=bjobs,
                board_t=float(cfg.get("board_t") or 0.0),
                local_marks=set(d_done) | set(d_failed),
            )
            dep_blocked = []
            for n in names:
                for dp, dn, anyok in _P.dep_keys(first_row[n][1], project):
                    st = dep_idx.get((dp, dn))
                    satisfied = (st == "done") or (anyok and st == "failed")
                    if not satisfied:
                        dep_blocked.append(n)
                        break
            if dep_blocked:
                return _err(
                    400,
                    "被重排任务 %s 带有未完成的 after=/afterany= 依赖，禁止使用 --before 插到 %s 前面（防止逆序阻塞或成环）"
                    % ("、".join(dep_blocked), before),
                )
        move_idx = {idx for idx, nm, _, _ in parsed if nm in want}
        raw_lines = txt.splitlines()
        kept = [(i, line) for i, line in enumerate(raw_lines) if i not in move_idx]
        moved_lines = [first_row[n][2] for n in names]
        if before_idx is not None:
            ins_pos = next(pos for pos, (i, _) in enumerate(kept) if i == before_idx)
            new_lines = [line for _, line in kept[:ins_pos]] + moved_lines + [line for _, line in kept[ins_pos:]]
        else:
            new_lines = [line for _, line in kept] + moved_lines
        changed = (new_lines != raw_lines)
        if changed:
            new_txt = "\n".join(new_lines) + ("\n" if new_lines else "")
            cyc = check_cycle(new_txt, project, done, failed, cur)
            if cyc:
                return _err(400, "重排后依赖成环或窗口死锁，已拒绝落盘：%s" % cyc)
            _edit_list(jp, new_txt, st_dir)
    return {
        "ok": True,
        "reordered": names,
        "changed": changed,
        "total": len(_P.parse_job_lines("\n".join(new_lines))),
    }


def par_receipt(txt, new_txt):
    return dict(old_par=_P.list_par(txt), par=_P.list_par(new_txt),
                old_per_host=_P.list_per_host(txt), per_host=_P.list_per_host(new_txt))


def checked_par_edit(jp, st_dir, project, par=None, per_host=None):
    """清单锁内生成并发变更，单独调并发和联合登记共用依赖检查。"""
    with open(jp, "r", encoding="utf-8", errors="replace") as fh:
        txt = fh.read()
    try:
        new_txt = rewrite_par_header(txt, par, per_host)
    except ValueError as exc:
        raise _OpError(400, str(exc)) from exc
    if per_host == 0 and par is None:
        return txt, new_txt
    cur, done, failed, claims, _vf = _locked_state(st_dir, require_host=bool(per_host))
    if per_host:
        used = Counter(h for h, _ in claims.values())
        peak = max(used.values(), default=0)
        if peak > per_host:
            raise _OpError(409, "单机当前已认领 %d 行，无法设置 per_host=%d" % (peak, per_host))
    cyc = check_cycle(new_txt, project, done, failed, cur)
    if cyc:
        raise _OpError(400, "调整并行数后依赖成环或窗口死锁，已拒绝落盘：%s" % cyc)
    return txt, new_txt


def op_queue_par(cfg, **_ctx):
    root, jobs, project = cfg["root"], cfg["jobs"], cfg["project"]
    if any(k in cfg and cfg[k] is None for k in ("par", "per_host")):
        return _err(400, "并发参数不能为 null")
    paths = _safe_list_paths(root, jobs)
    jp = paths[0] if paths else None
    if not jp or not os.path.isfile(jp):
        return _err(404, "清单文件不存在：%s" % (jp or jobs))
    with _ListLock(paths[1]):
        st_dir = _checked_dirs(cfg)[0]
        txt, new_txt = checked_par_edit(jp, st_dir, project, cfg.get("par"), cfg.get("per_host"))
        _edit_list(jp, new_txt, st_dir)
    return dict(ok=True, **par_receipt(txt, new_txt))


def op_queue_read_env(cfg, **_ctx):
    root, jobs = cfg["root"], cfg["jobs"]
    strict_env = bool(cfg.get("strict_env"))
    data_root = cfg.get("data_root")
    user_root_prefix = cfg.get("user_root_prefix")
    user_fence = cfg.get("user_fence")
    if strict_env or data_root or (isinstance(user_fence, str) and user_fence.strip()):
        real_root = os.path.realpath(os.path.expanduser(root))
        bad_root = _P.sensitive_root_reason(real_root)
        if bad_root:
            return _err(400, bad_root)
        if data_root:
            if not _P.standalone_root_inside(root, data_root, user_root_prefix=user_root_prefix, resolve=True):
                return _err(400, _P.standalone_root_hint(os.path.expanduser(data_root)))
    if strict_env:
        nj = _P.norm_path(str(jobs or "").strip())
        if not nj.endswith(".txt") or nj == ".txt" or nj.endswith("/.txt"):
            return _err(400, "未登记的源清单文件名必须以 .txt 结尾：%s" % jobs)
    env_rel = re.sub(r"\.txt$", ".env", jobs)
    ep = _safe_join(root, env_rel)
    if not ep:
        if strict_env:
            return _err(403, "源 .env 文件路径越出目录边界：%s" % env_rel)
        return {"ok": True, "exists": False, "text": ""}
    if not os.path.isfile(ep):
        return {"ok": True, "exists": False, "text": ""}
    try:
        with open(ep, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
    except OSError as e:
        return _err(502, "读取源 .env 失败：%s" % e)
    return {"ok": True, "exists": True, "text": txt}


def op_queue_new(cfg, **_ctx):
    root, jobs = cfg["root"], cfg["jobs"]
    jobs_text, env_text = cfg.get("jobs_text", ""), cfg.get("env_text", "")
    data_root = cfg.get("data_root")
    user_root_prefix = cfg.get("user_root_prefix")
    ext_runs = cfg.get("external_runs")
    if not os.path.isdir(os.path.expanduser(root)):
        return _err(404, "清单目录不存在：%s（请先确认项目目录已初始化）" % root)
    real_root = os.path.realpath(os.path.expanduser(root))
    bad_root = _P.sensitive_root_reason(real_root)
    if bad_root:
        return _err(400, bad_root)
    if data_root:
        if not _P.standalone_root_inside(root, data_root, user_root_prefix=user_root_prefix, resolve=True):
            return _err(400, _P.standalone_root_hint(os.path.expanduser(data_root)))
    final_state, final_logs = None, None
    if isinstance(ext_runs, dict) and ext_runs.get("data_root"):
        dr_exp = os.path.expanduser(ext_runs["data_root"])
        inside_proj = _P.standalone_root_inside(root, dr_exp, user_root_prefix=user_root_prefix, resolve=True)
        if inside_proj:
            env_text = ext_runs.get("fallback_env_text", env_text)
            final_state = ext_runs.get("fallback_state")
            final_logs = ext_runs.get("fallback_logs")
        else:
            run_base = os.path.join(dr_exp, "runs", ext_runs["project"], ext_runs["slug"])
            env_text, final_state, final_logs = _P.rewrite_queue_env(
                env_text,
                os.path.join(run_base, "state"),
                os.path.join(run_base, "logs"),
            )
    jpaths = _safe_list_paths(root, jobs)
    epaths = _safe_list_paths(root, re.sub(r"\.txt$", ".env", jobs))
    if not jpaths or not epaths:
        return _err(400, "清单路径非法")
    jp, jlock, jlogical = jpaths
    ep, _, elogical = epaths
    parent = os.path.dirname(jlogical)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    with _ListLock(jlock):
        if os.path.exists(jp) or os.path.lexists(jlogical):
            return _err(409, "清单文件已存在，禁止覆盖：%s" % jp)
        if os.path.exists(ep) or os.path.lexists(elogical):
            return _err(409, "配套 .env 文件已存在，禁止覆盖：%s" % ep)
        _write_atomic(ep, env_text)
        _write_atomic(jp, jobs_text)
    out = {"ok": True, "jobs_path": jp, "env_path": ep}
    if final_state:
        out["queue_state"] = final_state
    if final_logs:
        out["queue_logs"] = final_logs
    return out


def op_queue_rollback_new(cfg, **_ctx):
    root, jobs = cfg["root"], cfg["jobs"]
    for rel in (jobs, re.sub(r"\.txt$", ".env", jobs)):
        target = _safe_join(root, rel)
        if target and os.path.isfile(target):
            try:
                os.unlink(target)
            except OSError:
                pass
    return {"ok": True}


def _prepare_maintenance_kill(cfg, kp, locks):
    """在同一组锁内核对实例。返回待追加列表，预览或去重时返回空值。"""
    m, req, host = cfg["maintenance"], cfg["req"], cfg["host"]
    if (m["version"] != MAINTENANCE_VERSION or m["phase"] not in ("preview", "kill")
            or host not in m["consumers"] or host != req["actual_host"] or m["home"] != cfg["worker_home"]
            or type(req["requeue"]) is not bool or not req["by"] or req["project"] != cfg["project"]
            or (req["root"], req["queue"], req["joint"]) != (cfg["root"], cfg["jobs"], cfg.get("joint_id"))):
        raise ValueError
    paths = _safe_list_paths(cfg["root"], cfg["jobs"])
    _maintenance_locks(locks, cfg, paths)
    locks.enter_context(_ListLock(paths[1], strict=True, timeout=2))
    if os.path.islink(kp + ".lock") or os.path.islink(os.path.dirname(kp)):
        raise ValueError
    if m["phase"] == "kill":
        locks.enter_context(_ListLock(kp + ".lock", strict=True, timeout=2))
    state = _checked_dirs(cfg)[0]
    reg, path = _maintenance_registration(cfg, paths[0], state)
    name = req["name"]
    with open(paths[0], encoding="utf-8") as f:
        cmd, = [c for _, n, c, _ in _P.parse_job_lines(f.read()) if n == name]
    cur, done, failed, _, verify = _locked_state(state)
    if name not in cur or name in done | failed | verify or _P.job_hints(cmd).get("gang"):
        raise ValueError
    claim = _OS.check_kill_claim(state, cfg)
    status = _P.read_reg(os.path.join(os.path.dirname(kp), "status.json"))
    job, = [j for j in status["running"] if j["name"] == name and j["project"] == req["project"]
            and j.get("root") == req["root"] and j.get("queue") == req["queue"]]
    instance = _P.kill_instance(host, job)
    if (status["host"] != host or job.get("shared") != cfg.get("shared")
            or (req["joint"] and job.get("pool") != m["entry"]["hosts"][host])
            or any(req[k] != v for k, v in instance.items())):
        raise ValueError
    version = hashlib.sha256(json.dumps([reg, _P.file_sig(path, strict=True), _P.file_sig(paths[0], strict=True),
                                         state, claim, instance, req["by"], req["requeue"]], sort_keys=True).encode()).hexdigest()
    result = dict(ok=True, instance=instance, requeue=req["requeue"], by=req["by"], version=version)
    if m["phase"] == "preview":
        return result, None
    if not m.get("operation_id") or version != m["kill_version"]:
        raise ValueError
    rows = _OS.read_kills(kp)
    same = [r for r in rows if all(r[k] == req[k] for k in ("project", "name", "pid", "t0"))]
    if any(r.get("mode") or r["by"] != req["by"] or r["requeue"] != req["requeue"]
           or any(k in r and r[k] != v for k, v in instance.items()) for r in same):
        raise _OpError(409, KILL_PENDING)
    return dict(result, operation_id=m["operation_id"], dedup=bool(same)), None if same else rows


def op_queue_kill(cfg, *, default_host=None, default_worker_home=None, **_ctx):
    wh_raw = cfg.get("worker_home") or default_worker_home or ""
    wh = os.path.expanduser(str(wh_raw)) if wh_raw else ""
    host = str(default_host or cfg.get("host") or "")
    req = cfg.get("req") if isinstance(cfg.get("req"), dict) else {}
    if not wh or not host:
        return _err(409, "缺少目标主机的 worker_home 或主机 id")
    hdir = os.path.join(wh, "hosts", host)
    kp = os.path.join(hdir, "kills.json")
    if "maintenance" in cfg:
        with ExitStack() as locks:
            try:
                result, rows = _prepare_maintenance_kill(cfg, kp, locks)
            except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError):
                return _err(409, "运行实例、授权或终止请求文件无法核实")
            except _OpError as exc:
                return _err(409 if exc.code == 503 else exc.code, exc.error)
            # 写入或解锁异常不得转换为明确拒绝，交给调用方按回执不明处理。
            if rows is not None:
                _write_atomic(kp, json.dumps(rows + [req], ensure_ascii=False, allow_nan=False))
            return result
    os.makedirs(hdir, exist_ok=True)
    with _ListLock(kp + ".lock", strict=False):
        cur = []
        if os.path.exists(kp):
            try:
                with open(kp, "r", encoding="utf-8") as fh:
                    raw = json.loads(fh.read() or "[]")
                if isinstance(raw, list):
                    cur = raw
            except (OSError, ValueError):
                cur = []
        key = (req.get("project"), req.get("name"), req.get("pid"))
        dup = any(isinstance(x, dict) and (x.get("project"), x.get("name"), x.get("pid")) == key for x in cur)
        if not dup:
            cur.append(req)
            _write_atomic(kp, json.dumps(cur, ensure_ascii=False))
    return {"ok": True, "dedup": dup, "path": kp}


def op_job_log(cfg, *, default_data_root=None, **_ctx):
    root = cfg.get("root", "")
    jobs = cfg.get("jobs", "")
    job = str(cfg.get("job") or "").strip()
    if not job or job in (".", "..") or _P.NAME_RE.search(job):
        return _err(400, "任务名非法")
    lines_n = max(1, min(int(cfg.get("lines") or 200), 1000))
    max_bytes = max(1024, min(int(cfg.get("max_bytes") or JOB_LOG_MAX_BYTES), JOB_LOG_MAX_BYTES))
    root_real = os.path.realpath(os.path.expanduser(root))
    jp = _safe_join(root_real, jobs)
    if not jp or not os.path.isfile(jp):
        return _err(404, "清单文件不存在：%s" % jobs)

    allowed_jobs = {}
    try:
        with open(jp, "r", encoding="utf-8", errors="replace") as jfh:
            allowed_jobs = dict(_P.parse_jobs(jfh.read()))
    except OSError:
        pass

    eff_dr = cfg.get("data_root") or default_data_root
    ext_run_real = None
    ext_run_rel = cfg.get("ext_run_rel")
    if eff_dr and ext_run_rel:
        rel_parts = [x for x in str(ext_run_rel).replace("\\", "/").split("/") if x and x != "."]
        if rel_parts and ".." not in rel_parts and rel_parts[0] == "runs" and len(rel_parts) >= 3:
            runs_base = os.path.realpath(os.path.join(_expand(eff_dr), "runs"))
            cand_run = os.path.realpath(os.path.join(_expand(eff_dr), *rel_parts))
            try:
                if cand_run != runs_base and os.path.commonpath((runs_base, cand_run)) == runs_base:
                    ext_run_real = cand_run
            except ValueError:
                pass

    def _dir_allowed(d):
        try:
            if os.path.commonpath((root_real, d)) == root_real:
                return True
        except ValueError:
            pass
        if ext_run_real:
            try:
                if d != ext_run_real and os.path.commonpath((ext_run_real, d)) == ext_run_real:
                    return True
            except ValueError:
                pass
        return False

    state, logs = _queue_dirs(root_real, jobs)
    if job not in allowed_jobs:
        state = os.path.realpath(state)
        if not _dir_allowed(state) or not any(job in names for names in _read_state(state)):
            return _err(403, "任务 %s 不属于清单 %s，拒绝读取日志" % (job, jobs))

    logs_dir = os.path.realpath(logs)
    if not _dir_allowed(logs_dir):
        return _err(403, "QUEUE_LOGS 越出队列目录边界")
    lf = os.path.realpath(os.path.join(logs_dir, job + ".log"))
    try:
        if os.path.commonpath((logs_dir, lf)) != logs_dir:
            return _err(403, "日志文件路径越界")
    except ValueError:
        return _err(403, "日志文件路径越界")
    if not os.path.isfile(lf):
        return _err(404, "任务日志不存在：%s.log" % job)

    with open(lf, "rb") as fh:
        fh.seek(0, 2)
        sz = fh.tell()
        fh.seek(max(0, sz - max_bytes))
        raw = fh.read().decode("utf-8", "replace")
    if sz > max_bytes and "\n" in raw:
        raw = raw.split("\n", 1)[1]
    ls = _P.log_lines(raw)[-lines_n:]
    return {"ok": True, "path": lf, "size": sz, "truncated": sz > max_bytes, "lines": ls}


OPS = {
    "queue_ls": op_queue_ls,
    "queue_add": op_queue_add,
    "queue_rm": op_queue_rm,
    "queue_retry": op_queue_retry,
    "queue_extract": op_queue_extract,
    "queue_reorder": op_queue_reorder,
    "queue_par": op_queue_par,
    "queue_read_env": op_queue_read_env,
    "queue_new": op_queue_new,
    "queue_rollback_new": op_queue_rollback_new,
    "queue_kill": op_queue_kill,
    "job_log": op_job_log,
}

OPS_NAMES = frozenset(OPS.keys())


def run_op(op, cfg, *, limit_check=None, allow_shared=True, default_host=None, default_worker_home=None, default_data_root=None):
    """唯一远端队列操作统一分发入口（SSH 通道与 Agent 通道共用）。"""
    fn = OPS.get(op)
    if fn is None:
        return _err(400, "不支持的远端队列操作：%s" % op)
    cfg = cfg or {}
    targets = (cfg.get("items") or ()) if op == "queue_ls" else (cfg,)
    for item in targets:
        if item.get("user_fence") and not _P.user_fence_inside(
                item["root"], item["user_fence"], require_child=bool(item.get("user_fence_child"))):
            return _err(403, "清单目录真实路径越出你的受控用户目录，请检查符号链接")
    try:
        if op in ("job_log", "queue_read_env") and "joint_fences" in cfg:
            _checked_dirs(cfg)
        return fn(
            cfg,
            allow_shared=allow_shared,
            limit_check=limit_check,
            default_host=default_host,
            default_worker_home=default_worker_home,
            default_data_root=default_data_root,
        )
    except _OpError as e:
        return _err(e.code, e.error)
