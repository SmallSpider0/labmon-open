"""worker 队列登记、清单解析、current 状态与本地依赖（needs= / stage）。"""
import contextlib
from collections import namedtuple
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess

from . import common as _C
from . import runtime as _RT
from .move_state import drop_move, intent, move_block, move_path, move_view, read_moves, refresh_moves
from . import osutil as _OS
from . import ops as _OP
from . import pure as _P
from . import sched as _S

def qslug(root, jobs):
    """登记文件名：目录末级名 + 清单路径 + 完整目录的短哈希（两个项目的子目录同名、清单路径也相同时不撞）。"""
    tail = os.path.basename(_P.norm_path(root).rstrip("/"))
    return _C.NAME_RE.sub("_", tail + "__" + str(jobs).replace("\\", "/"))[:110] + "__" + hashlib.sha1(root.encode()).hexdigest()[:6]


_read_reg = _P.read_reg


def regs(qdir, *, cache=None, with_meta=False):
    """一台主机登记目录（Paths.queues）下的登记：[(文件, 登记内容（带 _slug）或读坏了时的异常)]，按登记文件名（qslug）的顺序，不是登记先后。
    登记目录只在这里扫描：reg_files、registry（worker add 查状态目录、fit 找清单行）、Worker.registry 都经它（#164）。
    cache：可选的 {文件: (rsig, st_mtime, reg)} 缓存；只缓存成功读到的 dict，临时读取失败或坏 JSON 不缓存，下一轮自动重试；已消失的文件一并清理。
    with_meta=True 时返回 [(文件, 登记内容或异常, rsig, st_mtime, changed)]（rsig 为文件签名，changed 表示相较缓存有更新）。"""
    out, seen = [], set()
    for f in sorted(glob.glob(os.path.join(qdir, "*.json"))):
        if cache is not None or with_meta:
            try:
                st = os.stat(f)
            except OSError:                       # 这一轮刚被 rm、被 worker add 搬走
                continue
            seen.add(f)
            rsig, mtime = (st.st_ino, st.st_mtime_ns, st.st_size), st.st_mtime
            cached = cache.get(f) if cache is not None else None
            if cached and cached[0] == rsig:
                reg, changed = cached[2], False
            else:
                changed = cached is not None
                try:
                    reg = _read_reg(f)
                    reg["_slug"] = os.path.basename(f)[:-5]
                except (OSError, ValueError, TypeError, AttributeError) as e:
                    reg = e
                    if cache is not None:
                        cache.pop(f, None)        # 不按文件签名永久缓存临时 I/O 异常或坏文件
                else:
                    if cache is not None:
                        cache[f] = (rsig, mtime, reg)
            out.append((f, reg, rsig, mtime, changed) if with_meta else (f, reg))
        else:
            try:
                reg = _read_reg(f)
                reg["_slug"] = os.path.basename(f)[:-5]
                out.append((f, reg))
            except (OSError, ValueError, TypeError, AttributeError) as e:
                out.append((f, e))
    if cache is not None:
        for k in [k for k in cache if k not in seen]:
            cache.pop(k, None)
    return out


def registry(qdir, *, read_env=True, cache=None):
    """登记的队列（load_queue 载入，带登记文件 file）与坏了的登记 [(文件, 异常)]（不是 JSON、缺 root / jobs / project）。
    read_env=False 时不读 .env、不查其存在（peers 认归属、休眠登记用，省掉共享盘 I/O）。"""
    qs, bad = [], []
    for f, reg in regs(qdir, cache=cache):
        try:
            if isinstance(reg, Exception):
                raise reg
            qs.append(dict(load_queue(reg, read_env=read_env), file=f))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            bad.append((f, e))
    return qs, bad


def matching_regs(qdir, root, jobs, *, aliases=False, by_file=False):
    """一台主机的登记目录 qdir 里登记过这条队列（同一目录、同一清单）的文件：按内容认，11-06 前不带哈希的旧文件名也认得；缺 project 的旧登记也认（rm 删得掉）。
    by_file（rm 用，#77）：ROOT 与 JOBS 拼起来规整后是同一个清单文件就算，不管从哪里断开（status 列的是拼起来的 ROOT/JOBS，看不出登记时在哪断开），
    只比文字、不碰文件，目录已经删了的也认得。aliases：另认经符号链接是同一个文件的（文件要还在）。"""
    def same(reg):
        r, j = reg.get("root"), reg.get("jobs")
        if _P.path_key(r or "") == _P.path_key(root) and _P.path_key(j or "") == _P.path_key(jobs):
            return True
        if by_file and _P.same_list(reg, root, jobs):
            return True
        if aliases and r and j:
            try:
                return os.path.samefile(os.path.join(r, j), os.path.join(root, jobs))
            except OSError:
                pass
        return False

    return [(f, reg) for f, reg in regs(qdir) if isinstance(reg, dict) and same(reg)]


def reg_files(qdir, root, jobs):
    return [f for f, _ in matching_regs(qdir, root, jobs)]


def reg_added(reg):
    """登记时刻：优先取 reg.json 的 added_t（epoch 秒），否则解析 added 文字（兼容带时区偏移与旧版 naive）→ epoch 秒；没写、写坏了为 None。"""
    if not isinstance(reg, dict):
        return None
    at = reg.get("added_t")
    if isinstance(at, (int, float)) and not isinstance(at, bool):
        return int(at)
    ts = _P.parse_iso_time(reg.get("added"))
    return int(ts) if ts is not None else None


def reg_dirs():
    """各主机的登记目录 {主机: Paths.queues}（共享盘上同一个 HOME，含已归还的、主机清单里已没有的）：worker add 搬登记、查共用状态目录用（#95）。
    共享清单的登记目录（hosts/<池伪主机 id 或 domain>/shared，#581、#671 B4）也算一处，键是 shared_key（"pool:a100/shared"、"domain/shared"）：同一条清单只登记在一处、状态目录唯一，与各主机目录同一口径。"""
    out = {os.path.basename(os.path.dirname(d)): d for d in sorted(glob.glob(os.path.join(_C.HOME, "hosts", "*", "queues")))}
    for d in sorted(glob.glob(os.path.join(_C.HOME, "hosts", "*", _P.SHARED_SUB))):
        phid = os.path.basename(os.path.dirname(d))
        if _P.is_shared_host(phid) and os.path.isdir(d):
            out[_P.shared_key(phid)] = d
    joint = _P.joint_dir(_C.HOME)
    if os.path.isdir(joint):
        out[_P.JOINT_KEY] = joint
    return out


def queue_state_conflict(queue, host, directories, *, states=None, source=None):
    """登记锁内检查状态目录唯一（worker add 用，#314）：
    复用 worker.pure.same_list（加 samefile 软链兜底）排除同一清单的重登记/搬主机，
    若同 worker_home（含算力池的共享登记目录）已有另一条不同清单使用相同规整 state 目录，返回中文拒绝原因。"""
    q_state = queue.get("state")
    if not q_state:
        return None
    if states is not None:
        # 批内只有已核实的原登记可以共用该目录，另一个别名也须拒绝。
        return any(states.get(k, set()) - {source} for k in _aliases(q_state))
    st_norm = _P.norm_path(q_state)
    st_key = _P.path_key(q_state)
    q_path = queue.get("jobs_path") or os.path.join(queue["root"], queue["jobs"])
    for h, directory in directories.items():
        for other in registry(directory)[0]:
            o_state = other.get("state")
            if not o_state:
                continue
            same_state = (_P.path_key(o_state) == st_key)
            if not same_state and _P.JOINT_KEY in (host, h):
                same_state = os.path.realpath(o_state) == os.path.realpath(q_state)
            if not same_state:
                try:
                    same_state = os.path.samefile(o_state, q_state)
                except OSError:
                    same_state = False
            if not same_state:
                continue
            same = _P.same_list(other, queue["root"], queue["jobs"])
            if not same:
                try:
                    same = os.path.samefile(other.get("jobs_path") or os.path.join(other["root"], other["jobs"]), q_path)
                except OSError:
                    same = False
            if not same:
                sh = _P.shared_host_of(h)
                where = ("" if h == host else ("域 %s 的共享清单里登记的" % sh) if sh == _P.DOMAIN else ("算力池 %s 的共享队列里登记的" % sh) if sh
                         else (("算力池 %s 上登记的" if _P.is_pool_id(h) else "主机 %s 上登记的") % h))
                return "状态目录 %s 已被%s %s/%s 用着：请修改清单旁 .env 中的 QUEUE_STATE" % (
                    st_norm, where, other["root"], other["jobs"])
    return None


def reg_lock(*, required=False, home=None, timeout: "float | None" = None):
    """登记归属的锁（共享盘上同一个 HOME 下的 hosts/registry.lock，各主机共用，#95）：worker add 查、写、比、删登记，与 Worker.start
    核登记还在、没有 current 到写下 current，都在它里面。搬登记与开跑因此不会交错：搬过去的那台要么看得到原主机刚写的 current，要么原主机看得到登记已搬走。"""
    hosts = os.path.join(home or _C.HOME, "hosts")
    os.makedirs(hosts, exist_ok=True)
    return _C.flock(os.path.join(hosts, "registry"), required=required, timeout=timeout)


def joint_check(reg, fences, env_from=None, *, remove=False, saved_state=None):
    """登记和发布都在登记锁内逐一复核实盘目录。"""
    root, jobs = reg["root"], reg["jobs"]
    state, logs = _OP.joint_dirs(root, jobs, fences, env_from, remove=remove, saved_state=saved_state)
    return dict(root=root, jobs=jobs, jobs_path=os.path.join(root, jobs), state=state, logs=logs)


def _joint_unsettled(q, entries=None, *, strict=False):
    """清单锁内检查未核验结果。已结算后残留的退出码不阻止空闲转换。"""
    if entries is None:
        entries = set(os.listdir(q["state"]))
    if any(f.endswith(_P.VERIFY_EXT) for f in entries):
        return True
    if not any(f.endswith(".rc") for f in entries):
        return False
    text = _C.read(q["jobs_path"], strict=True)
    if strict or (text is None and q.get("joint")):
        # 批量转换和清单已删时，只有对应任务已结算的退出码可以放过。
        names = {name for name, _ in _P.parse_jobs(text or "")}
        for fn in entries:
            if fn.endswith(".rc") and not marked(entries, fn[:-3]):
                attempt = _OP._ATTEMPT_RC_RE.match(fn)
                if fn[:-3] in names or not attempt or not marked(entries, attempt.group(1)):
                    return True
        return False
    names = {name for name, _ in _P.parse_jobs(text)}
    pending = {name for name in names if not marked(entries, name)}
    return bool(_OP._list_removable_marks(q["state"], pending, shared=True, keep_names=names, entries=entries))


def _joint_remove_states(q, saved_state, locks):
    """清单锁覆盖新旧目录。旧登记全部移除后可删缺少 saved_state 的兼容。"""
    try:
        locks.enter_context(list_lock(q, required=True))
        orphan = False
    except FileNotFoundError:
        # 项目目录已删，不能重建清单旁的锁，改在仍存在的状态目录内加锁。
        orphan = True
    for st in sorted({os.path.realpath(path) for path in (saved_state, q["state"]) if path}):
        try:
            os.stat(st)
        except FileNotFoundError:
            continue
        if orphan:
            locks.enter_context(_C.flock(os.path.join(st, "current"), required=True))
        yield st


def _joint_remove(path, reg, fences, meta, saved_state):
    """登记锁内核对原目录和当前目录，全部空闲才撤登记和标记。"""
    q = joint_check(reg, fences, remove=True, saved_state=saved_state)
    if reg.get("gpus"):
        return {"refused": "changed"}
    markers = []
    with contextlib.ExitStack() as locks:
        for st in _joint_remove_states(q, saved_state, locks):
            marker = os.path.join(st, _P.JOINT_STATE)
            if _C.read(marker, strict=True) not in (None, meta["id"]):
                return {"refused": "changed"}
            state_q = dict(q, state=st, joint=meta)
            entries = set(os.listdir(st))
            # 认领文件已被部分清理时，仍按 current 的每一条非空行拦截。
            current = joint_current(state_q) if {"current", ATTEMPTS} <= entries else _cur_lines(st)
            if current or _joint_unsettled(state_q, entries):
                return {"refused": "busy"}
            markers.append(marker)
        os.unlink(path)
        for marker in (move_path(meta["id"]), *markers):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(marker)
    return {"registered": meta["id"]}


def _aliases(path):
    yield _P.path_key(path)
    yield os.path.realpath(path)
    try:
        st = os.stat(path)
        yield st.st_dev, st.st_ino
    except FileNotFoundError:
        pass


def _joint_index():
    """登记锁内按盘建一次。转换不移动清单和状态目录，批内索引一直有效。"""
    files, states = {}, {}
    for key, directory in reg_dirs().items():
        for path, r in regs(directory):
            if not isinstance(r, dict) or not all(isinstance(r.get(k), str) and r[k] for k in ("root", "jobs")):
                continue
            for k in _aliases(os.path.join(r["root"], r["jobs"])):
                files.setdefault(k, {})[path] = (key, path, r)
            if r.get("project"):
                for k in _aliases(load_queue(r)["state"]):
                    states.setdefault(k, set()).add(path)
    return files, states


def _resume(req):
    if os.path.realpath(req["state"]) != req["state"]:
        raise ValueError()
    path = os.path.join(req["state"], "paused")
    if _C.read(path, strict=True) == req["pause"]:
        os.unlink(path)


check_scratch = _OP.check_scratch


def check_pending_limits(q, ctx, unsupported=False, joint=False):
    text = _C.read(q["jobs_path"], strict=True)
    if not ctx and not joint and not any(k in text for k in ("scratch=", "gpus=", "ngpu=", "excl", "gpu=")):
        return
    cur, done, failed, _, verify = _OP._locked_state(q["state"])
    skip = cur | done | failed | verify
    lines = [(n, cmd) for n, cmd in parse_jobs(text) if n not in skip]
    check_scratch(lines, unsupported, joint)
    _S.check_limits(ctx, lines)


def _expand_specs(q, entries, active, ctx=None, cache=None, sig=None, ready=False, unsupported=False):
    cache = {} if cache is None else cache
    groups = _S.limit_history(ctx, cache) if ctx else None
    specs, deps = set(), set()
    text = _C.read(q["jobs_path"], strict=True)
    try:
        if _P.list_per_host(text) and not ready:
            return "per_host", None
    except ValueError:
        return "header", None
    for name, cmd in parse_jobs(text):
        if marked(entries, name) or name in active:
            continue
        h = row_hints(name, cmd)
        if h.get("gpu_error"):
            return "gpu_count", None
        if h.get("scratch_error"):
            return "scratch_invalid", None
        if unsupported and h.get("scratch"):
            return "scratch", None
        spec = [0, 0] if _P.is_hold(name) else _P.joint_spec(h)
        if len(spec) > 2:
            return spec[2], None
        if ctx:
            r = dict(h, name=name, project=ctx["project"], fair_owner=cache.get("owner"))
            spec.extend([_P.admit_minutes(groups, r, deps) or 0, name])
        specs.add(tuple(spec))
    if ctx and sig is not None:
        rules = [r for r in (cache or {}).get("rules", ()) if r.get("dur") and r.get("project") == ctx["project"]]
        sig.extend([list(_P.file_sig(q["jobs_path"], strict=True)),
                    _P.sync_content_hash([rules, [(k, groups.get(k)) for k in sorted(deps)]])])
    return None, specs


def _expand_check(req, q, old, cache):
    _, path, prev = old[0]
    st = q["state"]
    sig = list(_P.file_sig(path, strict=True)) + [os.path.realpath(st), os.path.realpath(q["logs"])]
    if (prev.get("lease") or prev.get("stop") != req["reg"].get("stop")
            or req["auto"] != (prev.get("auto_expand") is True) or req.get("sig", sig)[:5] != sig):
        return {"refused": "changed"}
    try:
        entries = set(os.listdir(st))
    except FileNotFoundError:
        entries = set()
    if _P.JOINT_STATE in entries:
        return {"refused": "changed"}
    paused = os.path.join(st, "paused")
    if (("paused" in entries and (not req.get("pause") or _C.read(paused, strict=True) != req["pause"]))
            or (req.get("pause") and req["op"] != "drain" and "paused" not in entries)):
        return {"refused": "paused"}
    cur = [_parse_cur_line(line) for line in _cur_lines(st)]
    if any(c[1] <= 1 or c[3] not in req["live"] for c in cur) or _joint_unsettled(q, entries, strict=True):
        return {"refused": "busy"}
    if ATTEMPTS in entries and any(type(n) is not int or n < 1 for n in _read_reg(os.path.join(st, ATTEMPTS)).values()):
        return {"refused": "busy"}
    active = {c[0] for c in cur}
    refused, specs = _expand_specs(q, entries, active, req.get("job_limit"), cache, sig,
                                   ready=req.get("per_host_ready"), unsupported=req.get("scratch_unsupported"))
    if refused:
        return {"refused": refused}
    if not specs:
        return {"refused": "empty"}
    if req.get("sig", sig) != sig:
        return {"refused": "changed"}
    if req["op"] == "preview":
        return dict(sig=sig, running=bool(cur), specs=sorted(specs))
    expected = set(map(tuple, req["specs"]))
    if (specs != expected if req.get("job_limit") else not specs.issubset(expected)):
        return {"refused": "changed"}
    if req["op"] == "drain":
        if not cur:
            return {"refused": "changed"}
        if "paused" not in entries:
            with open(paused, "x", encoding="utf-8") as f:
                f.write(req["pause"])
        return {"draining": True}
    if cur:
        return {"refused": "busy"}


def _joint_batch(directory, req, until, clock):
    rows = []
    index, cache = None, {}
    for item in req["items"]:
        try:
            if clock() >= until:
                raise ValueError()
            if item["op"] == "cancel":
                with contextlib.ExitStack() as locks:
                    for _ in _joint_remove_states(item, item["state"], locks):
                        _resume(item)
                row = {"cancelled": True}
            else:
                index = index or _joint_index()
                row = _joint_edit(directory, item, index, lambda: clock() < until, cache)
        except _JOINT_ERRORS:
            row = {"refused": "error"}
        rows.append(row)
    return {"items": rows}


def _recover_expansion(req, path, index):
    """安装被中断时只收尾已落盘的同一代，未安装则撤掉本次标记，保留原登记。"""
    reg = req["reg"]
    rid = reg["joint"]["id"]
    q = joint_check(reg, req["fences"])
    with list_lock(q, required=True):
        marker = os.path.join(q["state"], _P.JOINT_STATE)
        installed = os.path.lexists(path)
        if _C.read(marker, strict=True) != rid:
            if installed:
                raise ValueError()
            return {"refused": "changed"}
        if not installed:
            if _cur_lines(q["state"]):
                raise ValueError()
            os.unlink(marker)
            return {"refused": "changed"}
        if _read_reg(path) != reg:
            raise ValueError()
        for key, old, prev in index[0].get(_P.path_key(q["jobs_path"]), {}).values():
            if key == req["source"]:
                if (prev.get("project") != reg["project"] or _cur_lines(q["state"])
                        or list(_P.file_sig(old, strict=True)) != req["sig"][:3]):
                    raise ValueError()
                os.unlink(old)
        if req.get("pause"):
            _resume(req)
        text = _C.read(q["jobs_path"], strict=True)
        return dict(registered=rid, state=os.path.realpath(q["state"]), **_OP.par_receipt(text, text))


def _joint_edit(directory, req, index=None, valid=None, cache=None):
    """持登记锁，空闲转换只接受看板已核实的原登记。重试逐字段确认，绝不重新初始化已有状态。"""
    reg, fences = req["reg"], req["fences"]
    meta = _P.joint_meta(reg["joint"])
    path = os.path.join(directory, meta["id"] + ".json")
    remove = req["op"] == "remove"
    if req["op"] == "recover":
        return _recover_expansion(req, path, index)
    if os.path.lexists(path):
        if _read_reg(path) != reg:
            return {"refused": "changed"}
        if remove:
            return _joint_remove(path, reg, fences, meta, req.get("state"))
        q = _joint_load(reg, fences)
        with list_lock(q, required=True):
            joint_check(reg, fences, req.get("env_from"))
            text = _C.read(q["jobs_path"], "", strict=True)
            try:
                limit = _P.list_per_host(text)
            except ValueError:
                return {"refused": "header"}
            if ((req.get("par") is not None and _P.list_par(text) != req["par"]) or
                    (req.get("per_host") is not None and limit != (req["per_host"] or None))):
                return {"refused": "changed"}
            return dict(registered=meta["id"], state=os.path.realpath(q["state"]),
                        par=_P.list_par(text), per_host=limit)
    if remove:
        return {"registered": meta["id"]}
    root, jobs = reg["root"], reg["jobs"]
    if index:
        old = list({f: row for k in _aliases(os.path.join(root, jobs)) for f, row in index[0].get(k, {}).items()}.values())
    else:
        dirs = reg_dirs()
        old = [(key, f, r) for key, d in dirs.items()
               for f, r in matching_regs(d, root, jobs, by_file=True, aliases=True)]
    if old:
        key, _, prev = old[0]
        if (len(old) != 1 or key == _P.JOINT_KEY or key != req.get("source")
                or prev.get("project") != reg["project"] or prev.get("gpus")
                or (prev["root"], prev["jobs"]) != (root, jobs)):
            return {"refused": "changed"}
    elif req.get("source"):
        return {"refused": "changed"}
    create = req.get("create")
    if create:
        if (create["root"], create["jobs"]) != (root, jobs) or any(not _P.user_fence_inside(root, prefix, True) for prefix in fences):
            return {"refused": "path"}
        res = _OP.run_op("queue_new", create)
        if not res.get("ok"):
            return {"refused": "root" if res.get("code") == 404 else "exists"}
    try:
        q = joint_check(reg, fences, req.get("env_from"))
        if index:
            if not old or queue_state_conflict(q, _P.JOINT_KEY, None, states=index[1], source=old[0][1]):
                return {"refused": "path"}
        elif queue_state_conflict(q, _P.JOINT_KEY, dirs):
            return {"refused": "path"}
        with list_lock(q, required=True):
            st = q["state"]
            if pool_refuse(q["jobs_path"], None, None):
                return {"refused": "path"}
            if index:
                if not valid() or joint_check(reg, fences) != q:
                    return {"refused": "changed"}
                result = _expand_check(req, q, old, cache)
                if result:
                    return result
            os.makedirs(st, exist_ok=True)
            if _cur_lines(st) or _joint_unsettled(q, strict=bool(old)):
                return {"refused": "busy"}
            if not index and old and _P.is_pool_id(_P.shared_host_of(old[0][0])):
                entries = set(os.listdir(st))
                if "paused" in entries:
                    return {"refused": "paused"}
                refused, _ = _expand_specs(q, entries, (), ready=req.get("per_host_ready"),
                                          unsupported=req.get("scratch_unsupported"))
                if refused:
                    return {"refused": refused}
            if os.path.lexists(os.path.join(st, _P.JOINT_STATE)):
                return {"refused": "changed"}
            if valid and not valid():
                raise ValueError()
            if not index:
                try:
                    check_pending_limits(q, req.get("job_limit"), req.get("scratch_unsupported"), joint=True)
                except _OP.ScratchError as exc:
                    return {"refused": exc.reason or ("scratch_invalid" if exc.code == 400 else "scratch")}
                except _OP._OpError:
                    return {"refused": "job_limit"}
            reply = _joint_install(q, path, reg, old, req)
            if reply.get("registered") and req.get("pause"):
                _resume(req)
            return reply
    except _OP._OpError:
        return {"refused": "path"}
    finally:
        if create and not os.path.lexists(path):
            _OP.op_queue_rollback_new(create)


def _joint_limits(q, req, jp):
    par, limit = req.get("par"), req.get("per_host")
    if par is not None or limit is not None:
        return _OP.checked_par_edit(jp, q["state"], req["reg"]["project"], par, limit)
    text = _C.read(jp, "", strict=True)
    return text, text


def _joint_install(q, path, reg, old, req):
    """登记锁和清单锁内先核并发，再安装登记。失败时恢复原清单。"""
    st, rid = q["state"], reg["joint"]["id"]
    jp = os.path.realpath(q["jobs_path"])
    reply = {"registered": rid, "state": os.path.realpath(st)}
    try:
        edit = _joint_limits(q, req, jp)
        reply.update(_OP.par_receipt(*edit))
    except ValueError:
        return {"refused": "header"}
    except _OP._OpError as exc:
        return {"refused": "header" if "per_host" in exc.error else "cycle"}
    if reply["per_host"] and not req.get("per_host_ready"):
        return {"refused": "per_host"}
    af = os.path.join(st, ATTEMPTS)
    if not os.path.exists(af):
        _C.write(af, "{}")
    _C.write(os.path.join(st, "current"), "\n")
    marker = os.path.join(st, _P.JOINT_STATE)
    _C.write(marker, rid)
    with contextlib.ExitStack() as rollback:
        rollback.callback(os.unlink, marker)
        if edit[0] != edit[1]:
            _OP._write_atomic(jp, edit[1])
            rollback.callback(_OP._write_atomic, jp, edit[0])
        _C.write(path, json.dumps(reg))
        rollback.callback(os.unlink, path)
        if old:
            os.unlink(old[0][1])
        rollback.pop_all()
    return reply


def joint_update(req, holder, until, clock):
    """代办端在有效租约锁内调用。登记锁覆盖读代次到原子替换，延迟到达的旧发布不能越过拒绝屏障。"""
    directory = _P.joint_dir(_C.HOME)
    with reg_lock(required=True, timeout=10):
        op = req["op"]
        if op != "batch" or any(i["op"] == "register" for i in req["items"]):
            os.makedirs(directory, exist_ok=True)
        if op == "batch":
            return _joint_batch(directory, req, until, clock)
        if op in ("register", "remove"):
            return _joint_edit(directory, req)
        path = os.path.join(directory, "authority")
        prev = json.loads(_C.read(path, '{"generation":0}', strict=True))
        grants = {}
        if op == "publish":
            if req["revision"] != prev.get("revision"):
                # 仅向同一主节点回报紧邻的发布版本。旧请求不能写盘，撤权清除上一版本。
                if (prev.get("holder") == holder and "parent" in prev and prev["parent"] == req["revision"]
                        and req.get("generation") == prev["generation"] - 1):
                    return dict(conflict=True, revision=prev["revision"], generation=prev["generation"],
                                holder=holder, until=prev["until"])
                raise ValueError("授权已变，请重新同步")
            for rid, grant in req["grants"].items():
                reg = grant["reg"]
                if _P.joint_meta(reg["joint"])["id"] != rid:
                    raise ValueError("登记代次无效")
                current = _read_reg(os.path.join(directory, rid + ".json"))
                if current != reg:
                    raise ValueError("联合登记已变化")
                joint_check(reg, grant["fences"])
                grants[rid] = grant
        elif op != "deny":
            raise ValueError("未知授权操作")
        changed = op == "deny" or prev.get("grants") != grants or prev.get("holder") != holder
        # 同一份授权只续期，回执丢失也能重试。重建授权文件不能回退到已确认过的代次。
        generation = max(prev["generation"], req.get("floor", 0)) + int(changed)
        auth = dict(generation=generation, revision=os.urandom(16).hex() if changed else prev["revision"],
                    grants=grants, holder=holder, until=until)
        if op == "publish" and (changed or "parent" in prev):
            auth["parent"] = req["revision"] if changed else prev["parent"]
        if clock() >= until:
            raise ValueError("主租约过期")
        _C.write(path, json.dumps(auth))
        return {k: v for k, v in auth.items() if k not in ("grants", "parent")}


_JOINT_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, _OP._OpError)


def _joint_snapshot():
    return _P.joint_snapshot(_C.HOME)


def _joint_queue(snapshot, host, pol, grant):
    auth, holder, now = snapshot
    rid = grant["joint"]
    entry = auth["grants"][rid]
    if entry["hosts"].get(host) != pol["pool"] or _P.joint_meta(entry["reg"]["joint"])["id"] != rid:
        raise ValueError("主机无授权")
    path = os.path.join(_P.joint_dir(_C.HOME), rid + ".json")
    reg = _read_reg(path)
    if not _P.joint_authorized(auth, grant, reg, host, pol["pool"], holder, now):
        raise ValueError("联合授权已失效")
    q = _joint_load(reg, entry["fences"], grant["generation"])
    return dict(q, file=path, _grant=grant, _hosts=entry["hosts"], _revision=auth["revision"],
                _migration_limits=entry.get("migration_limits"))


def _joint_load(reg, fences, generation=None):
    meta = _P.joint_meta(reg["joint"])
    checked = joint_check(reg, fences)
    q = load_queue(dict(reg, _slug=meta["id"]), read_env=False)
    if q["gpus"] or _C.read(os.path.join(checked["state"], _P.JOINT_STATE), strict=True) != meta["id"]:
        raise ValueError("联合清单状态目录不符")
    env = env_path(reg["root"], reg["jobs"])
    q.update(checked, shared=_P.DOMAIN, pool=_P.DOMAIN, joint=meta, _reg=reg, _fences=fences,
             env=env if os.path.isfile(env) else None)
    if generation is not None:
        q["generation"] = generation
    refresh_moves(q)
    return q


def moving(q, cur, moves=None):
    if q.get("joint"):
        name, pid, _, host, attempt = cur
        if moves is None:
            moves = read_moves(q["key"])
        if (rec := moves.get(name)) and (rec["row"]["host"], rec["pid"], rec["row"]["attempt"]) == (host, pid, attempt):
            return rec


def joint_queues(host, pol, allowed):
    """只按本机下发项点读。无资格时不访问联合目录。"""
    if not pol.get("joint") or not pol.get("pool") or pol.get("standalone") or not _P.joint_capable(_C.CAPS):
        return []
    try:
        snap = _joint_snapshot()
    except _JOINT_ERRORS:
        return []
    out = {}
    for grant in pol["joint"]:
        try:
            if not _P.project_hit(allowed, grant["project"]):
                q = _joint_queue(snap, host, pol, grant)
                out[q["key"]] = q
        except _JOINT_ERRORS:
            continue
    return list(out.values())


def _joint_recheck(q, host):
    """调用方已持租约锁、登记锁和清单锁，禁止旧轮次换用新的授权。"""
    pol = _read_reg(_C.Paths(host).sched)
    grant = q["_grant"]
    if (q.get("drain") or not _P.joint_capable(_C.CAPS) or pol.get("standalone") or grant not in pol["joint"]
            or _P.project_hit(_P.allowed_projects(pol, os.environ.get("LABMON_RESTRICT_PROJECTS") == "1"), q["project"])):
        raise ValueError("联合授权已撤销")
    fresh = _joint_queue(_joint_snapshot(), host, pol, grant)
    if any(q[k] != fresh[k] for k in ("key", "project", "root", "jobs", "state", "logs", "env", "jobs_path", "joint", "generation", "_revision")):
        raise ValueError("联合登记已变化")
    q.update(_moves=fresh["_moves"], _floors=fresh["_floors"])
    return fresh


def _drain_path(host, key):
    return os.path.join(_C.Paths(host).dir, "joint-running", key + ".json")


def joint_left(host, taken, pending=()):
    """只读本机认领前留下的定位，覆盖握手后尚未发布首份状态就重启的窗口。"""
    for path in glob.glob(_drain_path(host, "*")):
        if os.path.basename(path)[:-5] in taken:
            continue
        try:
            item = _read_reg(path)
            q = _joint_load(item["reg"], item["fences"])
            if any(k[0] == q["key"] for k in pending) or any(c[3] == host for c in joint_current(q)):
                yield dict(q, drain=True)
            else:
                os.remove(path)
        except _JOINT_ERRORS:
            continue


def env_path(root, jobs):
    """一条清单的 .env 路径（清单名 .txt 换成 .env；load_queue 用。看板探针 probe.py 不 import 本文件，另有一份）。"""
    return os.path.join(root, re.sub(r"\.txt$", ".env", jobs))


def load_queue(reg, *, read_env=True):
    """登记文件 → 队列：清单路径、.env、状态与日志目录（解析方式与看板探针相同）。
    read_env=False 时跳过读 .env（休眠登记与 peers 认归属用，不碰清单目录里的 .env）。"""
    root, jobs = reg["root"], reg["jobs"]
    project = reg["project"]
    if read_env:
        envf = env_path(root, jobs)
        env_raw = _C.read(envf, None)
        env_ok = env_raw is not None or not os.path.exists(envf)
        env_txt = env_raw or ""
        ev = envf if os.path.exists(envf) else None
        st, lg = _OS.queue_dirs(root, env_txt)
    else:
        ev, st, lg, env_ok = None, None, None, True
    return {"key": reg["_slug"], "root": root, "jobs": jobs, "jobs_path": os.path.join(root, jobs),
            "env": ev, "lease": reg.get("lease"), "_env_ok": env_ok, "gpus": reg.get("gpus"),
            # 项目 id 就是登记时写的 --project（add 必写）
            "project": project, "stop": reg.get("stop") or "boundary",
            "added_t": reg_added(reg),            # 登记时刻（epoch 秒）：状态里带出去，看板在同一清单登记在两台在用主机上时取晚的（collect.reg_queues）
            "state": st, "logs": lg}


hints = _P.job_hints


def rows_left(state, rows, cur=(), skip_verify=False, *, joint_claims=None):
    """清单里还会跑的行（list_state 写 todo、forecast 推演共用）：返回 (状态目录里的标记，读不了为 None,
    [(任务, 资源提示)] 去掉标了 .done、.failed 的与在跑的 cur（任务名的集合：并行清单几行在跑，#147）)。还没跑过的清单没有状态目录：标记为 None，行都算还会跑。
    待核验（.verify，#581）的行算还会跑（todo 与依赖按待跑认）；推演（skip_verify）不排它：项目方重试之前不会开跑。"""
    try:
        ms = set(os.listdir(state))
    except OSError:
        ms = None
    # 联合待办按清单原位保留认领和待核验行。锁内可能已写终态但尚未删 current。
    if joint_claims is not None and ms:
        pending = joint_claims | {n for n, _ in rows if n + _P.VERIFY_EXT in ms}
        ms -= {n + ext for n in pending for ext in (".done", ".failed")}
    m, cur = ms or (), set(cur or ())
    return ms, [(n, h) for n, h in rows if n not in cur and n + ".done" not in m and n + ".failed" not in m
                and not (skip_verify and n + _P.VERIFY_EXT in m)]


def claims(q, mine=(), *, pools=None):
    """共享清单（#581）里别的主机正认领着的行：current 里名字不在 mine 里的 [(名称, PID, 开始, 放行的主机, attempt)]；不是共享清单为 []。
    推演按放行的主机取它们的预计结束占住全池 par（forecast 的 ext），todo 按它把所在主机失联的行列成冻结（list_state）。
    只用于推演与展示，不做锁内判定，读不了按没有（下一轮重读）；认领与收尾在锁内另用 strict 读。"""
    if not q.get("shared"):
        return []
    mine = set(mine)
    rows = read_current(q["state"]) if pools is None else read_current(q["state"], pools=pools)
    return [c for c in rows if c[0] not in mine]


def claimed(q, mine=()):
    """共享清单（#581）里别的主机正认领着的行名（claims 的名字）；不是共享清单为 []。推演与 todo 把它们排出本机的待跑。"""
    return [c[0] for c in claims(q, mine)]


def first_rows(rows):
    """[(任务, X)] → {任务: X}：同名的取第一条（worker 跑的是第一条：next_job 取第一个没标完的，它跑完后同名的后一条因名字已标完永远不跑；
    job_cmd 同理）。按名字取清单行的资源提示都经它（queue_durs）。"""
    out = {}
    for n, x in rows:
        out.setdefault(n, x)
    return out


def list_jobs(q):
    """清单里的任务 [(名称, 命令)]：跳过空行、# 注释与没有 | 的行。顺带把清单声明的并行数记进 q["par"]（list_par；读不到清单为 1），
    并把正文是否读成功记进 q["_jobs_ok"]（用于休眠判定：临时读取失败不能当成空清单进休眠，#164）。"""
    text = _C.read(q["jobs_path"], None)
    q["_jobs_ok"] = text is not None
    q["par"] = list_par(text or "")
    q.pop("_limit_error", None)
    try:
        q["per_host"] = _P.list_per_host(text)
    except ValueError as exc:
        q.update(_jobs_ok=False, _limit_error=str(exc), per_host=None)
        return []
    return parse_jobs(text or "")


def control(q, rows, previous=None):
    """只在重读原文时核对有序前缀。缓存只留长度与摘要，不传命令。"""
    n, stamp, marker, revision = previous or (0, None, None, None)
    current = _C.read(os.path.join(q["state"], _OP._CONTROL))
    digest = _P.sync_content_hash(rows)
    if current != marker:
        revision = current
    elif n and _P.sync_content_hash(rows[:n]) != stamp:
        revision = _P.sync_content_hash([stamp, digest])
    return len(rows), digest, current, revision


def control_id(q, marks, revision):
    try:
        seq = _OS.retry_versions(q["state"])["seq"] if _OS.RETRY_FILE in marks else 0
    except (OSError, ValueError):
        return None
    return _P.sync_content_hash([revision, seq, q.get("par"), q.get("per_host"), "paused" in marks])[:24]


def list_par(text):
    """清单声明的并行数（#147）：复用 worker.pure.list_par，封顶 _C.PAR_MAX。"""
    return _P.list_par(text, max_par=_C.PAR_MAX)


def run_key(q, name):
    """清单任务的请求 key 与运行中任务的 key（#147）：串行清单（par=1）就是队列 key（同以前，状态、接管都不变），并行清单是 `队列 key|任务名`，
    按 key 记的（等了多久 wsince、独占留卡、成组留的资源、等待原因、推演里的 starts）因此逐行独立。车道身份一律按队列 key（运行中的 j["q"]["key"]、请求的 r["q"]["key"]）认。"""
    return q["key"] if (q.get("par") or 1) <= 1 else q["key"] + "|" + name


parse_jobs = _P.parse_jobs


def row_hints(name, cmd):
    """带任务名的清单提示，真放行、推演缓存、跨机代理和 fit 共用。"""
    return dict(_P.normalize_hold(name, hints(cmd)), cmd_sig=_P.command_sig({"cmd": cmd}))


def job_of(name, cmd):
    return dict(row_hints(name, cmd), name=name, cmd=cmd.strip())


def window_marks(q):
    """读取终态与待核验标记。目录未创建算无标记，读取失败不能当成跑空。"""
    try:
        marks = set(os.listdir(q["state"]))
    except FileNotFoundError:
        marks = set()
    except OSError:
        q["_state_ok"] = False
        return None
    q["_state_ok"] = True
    return marks


def window_candidates(items, project, par, cap, dead_deps=None, blocked=None, waiting=None, *, busy=0):
    """按原序扫描 (下标, 任务)，返回 (下标, 任务, 分类, 策略原因)。仅候选消耗余量。
    串行只交出队首给准入复核。并行按显式依赖筛选，成组与资源条件留给准入。
    真放行用 None 表示在跑行，满额后仍报告排在这些行前的阻挡。"""
    if cap <= 0 and not busy:
        return
    for i, job in items:
        if job is None:
            busy -= 1
        elif par > 1 and dead_deps and (project, job["name"]) in dead_deps:
            yield i, job, "dead", None
        elif par > 1 and waiting and waiting(project, job):
            yield i, job, "wait", None
        else:
            code = blocked(job) if par > 1 and blocked else None
            if code:
                yield i, job, "policy", code
            elif cap > 0:
                yield i, job, "ready", None
                cap -= 1
        if cap <= 0 and busy <= 0:
            break


def next_jobs(q, busy=(), rows=None, skip_dead=None, return_dead=False, blocked=None, *, waiting=None, marks=None):
    """返回准入候选。return_dead 另返回前缘阻挡，供等待表与告警使用。
    普通等待只展示前 par 行，池限时每种原因展示一行，均不限制向后查找。"""
    ms = window_marks(q) if marks is None else marks
    if ms is None:
        return ([], []) if return_dead else []
    rows = list_jobs(q) if rows is None else rows
    par = q.get("par") or 1
    busy = set(busy)
    need = max(0, par - len(busy))
    if not need and (par == 1 or not return_dead):
        return ([], []) if return_dead else []

    def items():
        seen = set()
        for name, cmd in rows:
            if name in seen:
                continue
            seen.add(name)
            if not marked(ms, name):
                yield name, None if name in busy else job_of(name, cmd)

    out, reports, reported = [], [], set()
    waits = 0
    for _, job, kind, code in window_candidates(items(), q.get("project"), par, need, skip_dead, blocked, waiting, busy=min(par, len(busy))):
        if kind == "ready":
            out.append(job)
            continue
        if kind == "wait":
            waits += 1
            if waits > par:
                continue
        if kind == "policy":
            if code in reported:
                continue
            reported.add(code)
        reports.append(job)
    return (out, reports) if return_dead else out


def pick_window_indices(indices, jobs, project, par, cap, dead_deps=None, blocked=None, waiting=None):
    """推演按下标复用真放行选窗。已按依赖建好索引且无额外策略时直接取前缀。"""
    n = max(0, int(cap))
    if (par or 1) <= 1 or not (dead_deps or blocked or waiting):
        return list(indices[:n]), None
    win, first_dead = [], None
    items = ((i, jobs[i]) for i in indices)
    for i, _, kind, _ in window_candidates(items, project, par, n, dead_deps, blocked, waiting):
        if kind == "ready":
            win.append(i)
        elif kind == "dead" and first_dead is None:
            first_dead = i
    return win, first_dead


def new_req(kind, key, project, name, **kw):
    """一个等待放行的请求（清单队首 kind=queue，或一次单元申请 kind=slot）：tick、slot_reqs 与测试都从这里拼，字段只在这一处列全。
    资源提示（ngpu、vram、ram、tag、excl、share_gpu、est_min、cpus、scratch、io、needs、deps、deps_any、gang、gn）的缺省同 hints；清单任务另带 q、root、queue，单元另带 id、pid、t（申请时刻）。
    est、held、stall、since、dur、charge 按主机现状算，由 Worker.prep 补。单元申请不成组（slot_reqs 不带 gang）。"""
    r = {"key": key, "kind": kind, "project": project, "name": name, "ngpu": 1, "vram": 0.0, "ram": 0.0, "tag": None, "excl": None, "share_gpu": False,
         "est_min": None, "cpus": None, "scratch": 0.0, "io": None, "needs": [], "deps": [], "deps_any": [], "gang": None, "gn": None, "cmd": "", "q": None, "root": None, "queue": None}
    r.update(kw)
    error = _P.gpu_count_error(r["ngpu"], r.get("excl"))
    if error:
        r.update(ngpu=0, excl=None, gpu_error=error)
    if r.get("excl") == "none":
        r["share_gpu"] = True
    r["excl"] = _P.effective_excl(r["ngpu"], r.get("excl"), r.get("share_gpu"))
    return _P.normalize_hold(name, r)


def marked(ms, name):
    """这一行已经标完（状态目录的文件名集合 ms 里有 .done / .failed / 待核验 .verify）：next_jobs 的窗口、共享清单锁内的认领（claim）与直接记结果（mark_free）共用。"""
    return any(name + ext in ms for ext in (".done", ".failed", _P.VERIFY_EXT))


def queue_req(q, job):
    """清单队列 q 里的任务 job（job_of）→ 请求：真放行（Worker.requests）与 fit 共用。key 按 run_key（并行清单逐行一个，#147）。"""
    r = new_req("queue", run_key(q, job["name"]), q["project"], q=q, root=q["root"], queue=q["jobs"], **job)
    if rec := intent(q, job["name"], job.get("cmd")):
        r.update(migration=move_view(rec, "queued"), _original_since=rec["since"])
    return r


def _parse_cur_line(line, pools=None):
    """解析 current 文件的一行为 (名称, PID, 开始 epoch 秒, 放行的主机, attempt)；空行返回 None。
    read_current 与 claim_try 共用，保证 t<epoch>、ISO 时间与字段下标口径唯一。"""
    p = line.split()
    if not p:
        return None
    if pools is not None and len(p) >= 9:
        pools[p[0]] = p[7]
    t0 = None
    for tok in p[5:]:
        ep = _P.parse_epoch_tok(tok)
        if ep is not None:
            t0 = ep
            break
    if t0 is None and len(p) >= 4:
        t0 = _P.parse_iso_time(" ".join(p[2:4]))
    if t0 is None:
        t0 = _C.time.time()
    return (p[0], int(p[1]) if len(p) > 1 and p[1].isdigit() else 0, t0, p[4] if len(p) > 4 else None,
            _P.parse_attempt(p[5]) if len(p) > 5 else None)


def is_orphan_claim(host, q, cur, peer_st):
    """共享清单 current 别机认领是否已成孤儿（Worker.orphan_claim / start 共用）。"""
    if q.get("joint"):
        return False  # 撤权、换池、状态过期均不能证明进程已退出
    name, _pid, t0, who = cur[:4]
    st = (peer_st or {}).get(who) if who and who != host else None
    if not st or (st.get("t") or 0) < (t0 or 0) + 60 or _P.consumes(st, q.get("shared"), q.get("project")):
        return False
    return not any(j.get("name") == name and _P.same_list(q, j.get("root"), j.get("queue")) for j in st.get("running") or [])


def launch_intent(root):
    """单槽独立工作目录内的启动凭据。登记锁覆盖创建、拉起和 current 交接。"""
    return os.path.join(root, ".labmon-launching")


def recover_fair(q, cur):
    """首次状态写出前重启，按认领次数核对联合定位或按原五元组重读普通握手。"""
    if q.get("joint"):
        try:
            item = _read_reg(_drain_path(cur[3], q["key"]))
            attempt, meta = item["fair"][cur[0]]
            if attempt != cur[4]:
                return {}
            launch = meta.get("launch", {})
            return {**_P.fair_fields(meta), **{k: meta[k] for k in (*_RT.LIMITS, "launch") if k in meta},
                    **{k: launch[k] for k in ("excl", "gpus") if k in launch}}
        except _JOINT_ERRORS:
            return {}
    for line in _cur_lines(q["state"], strict=False):
        if _parse_cur_line(line) == cur:
            return {**_P.current_fair(line.split()), **_RT.recover(line.split())}
    return {}


def read_current(state, strict=False, *, require_host=False, pools=None):
    """状态目录的 current：一行一个在跑的任务（`名称 PID 开始日期 开始时刻 [放行的主机 [a<attempt>]]`；并行清单有几行，#147；看板探针 probe.py 另读，放行的主机它也认，#95），
    返回 [(名称, PID, 开始的 epoch 秒, 放行的主机, attempt)]，没有为 []。旧读法（整个文件 split）读到的正是第一行。
    放行的主机 11-10 起 worker 写（#88），旧 gpu_queue.sh 与之前的 worker 不写，为 None。PID 写坏了为 0；没写时刻的（很旧的文件）算现在。
    attempt 只有算力池共享队列的认领行写（第 6 段 a<N>，#581），别的为 None；按位置取的（c[:4]、c[3]）不受影响。
    接管（adopt）、别的主机在不在管它（run_elsewhere）与旁观旧 gpu_queue.sh 的任务（ext_jobs）共用。
    strict 同 common.read：读不了（不是没有）抛 OSError，要据此做决定的（add 到共享清单入口核在跑行的主机）用它。"""
    out = []
    for line in (_C.read(os.path.join(state, "current"), "", strict) or "").splitlines():
        row = _parse_cur_line(line, pools)
        if require_host and line.strip() and (not row or not row[3]):
            raise OSError("无法确认在跑行归属")
        if row is not None:
            out.append(row)
    return out


def _cur_lines(state, strict=True):
    """current 的非空行。没有这个文件为 []；strict 时别的读错（共享盘一时出错）抛 OSError：认领、握手、收尾不能把读不到当成没有行。"""
    return [l for l in (_C.read(os.path.join(state, "current"), "", strict) or "").splitlines() if l.split()]


def _put_cur(state, lines):
    f = os.path.join(state, "current")
    if lines:
        _C.write(f, "\n".join(lines) + "\n")
    elif os.path.exists(f):
        os.remove(f)


def drop_current(state, name, pid=None):
    """从 current 里删掉一个任务那一行（收尾、记中断；pid 给了只删 PID 对得上的），删空了删文件。整条清单只有放行它的那台写这条清单的 current
    （别的主机见到它不是自己的行就整条清单等，run_elsewhere），所以读改写不用另加锁；共享清单（#581）几台同写，走清单锁里的 settle。"""
    lines = _cur_lines(state, strict=False)
    keep = [l for l in lines if not (l.split()[0] == name and (pid is None or (l.split() + [""])[1] == str(pid)))]
    if keep != lines:
        _put_cur(state, keep)


# ---------- 算力池共享队列：逐行认领（#581） ----------
ATTEMPTS = "attempts.json"       # 状态目录里每行最后一次认领的 attempt 编号 {任务: N}，只在清单锁内写、单调递增


def list_lock(q, required=False):
    """清单短锁：清单旁的 <清单>.lock（queuectl 远端脚本锁的同一个文件）。共享清单的认领、握手、收尾与受控编辑，整条清单改 current（cur_lock）都在它里面，
    required=True 锁不上就抛 OSError（不写）。锁顺序：reg_lock → 清单锁。"""
    return _C.flock(q["jobs_path"], required=required)


def cur_lock(q):
    """整条清单的 worker 改 current（开跑写行、收尾与接管删行）用的锁：一律在清单短锁里读改写（#581、#671 PR4a）。
    清单随时可能被 worker add 交给共享清单入口（算力池或域）原地转成共享：放它的那台这一轮还拿着改登记前的队列对象收尾，
    领它的别的主机已经在这把锁里认领，两边不在同一把锁里就会互相吞掉对方刚写的 current 行。开跑、收尾都是逐个任务一次，开销可忽略。
    已登记的固定清单启动必须取得 list_lock。收尾和无清单的直接启动沿用可选锁。"""
    d = os.path.dirname(q.get("jobs_path") or "")
    if d and os.path.isdir(d) and os.access(d, os.W_OK):
        return list_lock(q)
    return contextlib.nullcontext()


def rc_path(state, name, attempt=None):
    """任务退出码文件：共享认领的写 <名称>.a<N>.rc（旧 attempt 的进程晚到写的不会被新 attempt 读到），普通的 <名称>.rc。"""
    return os.path.join(state, name + ("." + _P.attempt_tok(attempt) if attempt else "") + ".rc")


def cur_line(name, pid, t0, host, attempt=None):
    """current 的一行：`名称 PID 开始日期 开始时刻 放行的主机 [a<attempt>] t<epoch>`（PID 0 是共享认领的启动中，握手后换成真 PID）。
    p[2:4] 保持 YYYY-MM-DD HH:MM:SS 以兼容滚动升级期间旧 worker 与旧探针的固定 strptime（不误伤 orphan_claim）；
    尾部 t<epoch> 为无歧义 UTC epoch，供新 worker 与新探针跨时区精确还原 t0（#843）。"""
    ts = _C.time.time() if t0 is None else t0
    return ("%s %d %s %s" % (name, pid, _C.now_str(ts), host)
            + (" " + _P.attempt_tok(attempt) if attempt else "")
            + " " + _P.epoch_tok(ts))


def is_claim(c, name, pid, host, attempt):
    """current 的一项 c（read_current 的元组，或一行 split 后的列表）是不是这一格：名称、放行的主机（旧行没写主机的不比）、attempt 对得上，
    PID 对得上或这一行还是启动中（PID 0，共享认领的握手没做完：attempt 已唯一认定这一格）。"""
    if isinstance(c, list):
        c = (c[0], int(c[1]) if len(c) > 1 and c[1].isdigit() else 0, None, c[4] if len(c) > 4 else None,
             _P.parse_attempt(c[5]) if len(c) > 5 else None)
    return (c[0] == name and (c[1] == pid or (attempt is not None and c[1] == 0)) and (c[3] is None or c[3] == host)
            and c[4] == attempt)


def shared_row(q, attempt=None):
    """这一格按不按共享协议收尾（#581，唯一判定；finish、adopt、fail_unstarted 共用）：共享认领的（有 attempt），或所在清单此刻是共享的
    （worker add 到共享清单入口原地转来、转换前就在跑的旧行没有 attempt，按 PID 认）。是就只在清单锁内核对行身份才算提交结果（settle；没认领过的行用 mark_free），
    结果消息与提交之后的事（成组结果、完成或失败事件、主副本）等提交了再做（Worker.after_commit）。"""
    return bool(attempt or q.get("shared"))


def holds(q, name, pid, host, attempt):
    """current 里还是不是这一格（不加锁先看一眼：每轮查本机认领的行有没有被隔离、收尾前定结果作不作废；真正写标记时 settle 在锁内再核一次）。
    读不了（共享盘一时出错、状态目录不在）按还在算：只有确实读到 current、里面没有这一格，才算被隔离，免得一次读错就停掉在跑的任务。"""
    if not os.path.isdir(q["state"]):
        return True
    try:
        lines = _claim_lines(q)
    except OSError:
        return True
    return any(is_claim(l.split(), name, pid, host, attempt) for l in lines)


def _wait_path(q):
    return os.path.join(q["state"], "joint-wait.json")


def _read_wait(q):
    try:
        return _read_reg(_wait_path(q))
    except FileNotFoundError:
        return {}


def _drop_joint_wait(q, name):
    rows = _read_wait(q)
    if name in rows:
        del rows[name]
        _C.write(_wait_path(q), json.dumps(rows))


def _wait_owner_status(q, owner, peers):
    """返回原归属机是否受磁盘限制、是否尚未上报同代清单。"""
    gated = ((peers.get(owner) or {}).get("disk_gate") or {}).get("on")
    unseen = owner not in peers or not any(
        sl.get("joint") == q["key"] and sl.get("generation") == q["generation"]
        for sl in peers[owner].get("shared_lists") or ())
    return gated, unseen


def _wait_choice(q, choices, old, host, now, peers):
    rows = {n: v for n, v in old.items() if v.get("revision") == q["_revision"] and v.get("generation") == q["generation"]
            and v.get("host") in q["_hosts"] and v.get("pool") == q["_hosts"][v["host"]]}
    for name, (cands, pick) in choices.items():
        prev = rows.get(name) or {}
        owner = prev.get("host")
        # 未收到同代清单时给新归属留一轮传播时间，已知磁盘受限的同伴除外。
        gated, unseen = _wait_owner_status(q, owner, peers)
        if prev and (owner in cands or (not q.get("per_host") and owner != host and not gated
                                       and (not pick or (unseen and now - prev["since"] < _C.STATUS_STALE_S)))):
            continue
        if pick:
            rows[name] = dict(host=pick, pool=q["_hosts"][pick], revision=q["_revision"],
                              generation=q["generation"], since=now)
        elif gated:
            rows.pop(name, None)
    return rows


def _wait_authorized(q, host, snapshot):
    auth, holder, clock = snapshot
    return auth["revision"] == q["_revision"] and _P.joint_authorized(
        auth, q["_grant"], q["_reg"], host, q["_grant"]["pool"], holder, clock)


def joint_wait(q, choices, host, now, peers):
    """锁内合并各池可见行。局部选窗没有看到的行仍按实盘状态和授权核对。"""
    try:
        with list_lock(q, required=True):
            old = _read_wait(q)
            rows = _wait_choice(q, choices, old, host, now, peers)
            if not _wait_authorized(q, host, _joint_snapshot()):
                return {}
            busy = {c[0] for c in joint_current(q)}
            ms = set(os.listdir(q["state"]))
            present = first_rows(parse_jobs(_C.read(q["jobs_path"], "", strict=True)))
            rows = {n: v for n, v in rows.items() if n in present and n not in busy and not marked(ms, n) and "paused" not in ms}
            if old != rows:
                _C.write(_wait_path(q), json.dumps(rows))
            return rows
    except _JOINT_ERRORS:
        return {}


def joint_waiting(reqs, pool, host):
    """仅按本轮请求与权威归属的交集计费。同行 share.wait 和预测落点均不能续用旧等待。"""
    cache, snapshot = {}, None
    for r in reqs:
        q = r.get("q") or {}
        if not q.get("joint") or r.get("wait_pool") != pool or not pool or r.get("stall") or r.get("held") or r.get("dep"):
            continue
        try:
            if q["key"] not in cache:
                snapshot = snapshot or _joint_snapshot()
                if q["_grant"]["pool"] != pool or not _wait_authorized(q, host, snapshot):
                    continue
                cache[q["key"]] = _read_wait(q)
            owner = cache[q["key"]].get(r["name"]) or {}
            if (owner.get("pool") == pool == q["_hosts"].get(owner.get("host")) and owner.get("revision") == q["_revision"]
                    and owner["generation"] == q["generation"] and _P._fin(owner["since"])):
                yield r["project"], owner["since"]
        except _JOINT_ERRORS:
            continue


def _joint_state(q):
    """联合 current 始终存在，第八、九列固化执行池和授权代次，未决启动末尾附 pending。拒绝半行、重复行和回退计数。"""
    st = q["state"]
    seen = _read_reg(os.path.join(st, ATTEMPTS))
    if any(type(n) is not int or n < 1 for n in seen.values()):
        raise ValueError("认领次数损坏")
    with open(os.path.join(st, "current"), encoding="utf-8") as f:
        lines = f.read().splitlines()
    if lines == [""]:
        return [], {}, seen
    if not lines:
        raise ValueError("认领状态截断")
    bindings, names = {}, set()
    for line in lines:
        p = line.split()
        c = _parse_cur_line(line)
        if ((len(p) != 9 and not _P.pending_start(p)) or not p[1].isascii() or not p[1].isdigit() or not c or c[0] in names
                or not c[4] or seen.get(c[0]) != c[4] or not _P._fin(_P.parse_epoch_tok(p[6]))
                or p[7] not in q["joint"]["pools"] or not p[8].isdigit() or int(p[8]) < 1):
            raise ValueError("认领状态损坏")
        names.add(c[0])
        bindings[c] = dict(pool=p[7], generation=int(p[8]), joint=q["joint"]["id"])
    return lines, bindings, seen


def _joint_checked(q):
    try:
        return _joint_state(q)
    except _JOINT_ERRORS as exc:
        raise OSError("联合认领状态不可核实") from exc


def joint_current(q):
    return _joint_checked(q)[1]


def _claim_lines(q):
    return _joint_checked(q)[0] if q.get("joint") else _cur_lines(q["state"])


def joint_binding(q, cur):
    if not q.get("joint"):
        return {}
    for c, binding in joint_current(q).items():
        if is_claim(c, cur[0], cur[1], cur[3], cur[4]):
            return binding
    raise OSError("联合认领已变化")


def joint_locks(locks):
    locks.enter_context(_C.flock(os.path.join(_C.HOME, _P.LEASE_FILE), required=True, timeout=10))
    locks.enter_context(reg_lock(required=True, timeout=10))


def claim_try(q, name, host, t0, *, stack=None, cmd=None, fair=None, recheck=None):
    """启动方传入外层栈，租约锁与登记锁持续到握手结束。直接调用同样强制加锁。"""
    if not q.get("joint"):
        with contextlib.nullcontext() if (recheck or stack is not None) else reg_lock(required=True):
            return _claim_locked(q, name, host, t0, cmd, fair, recheck)
    try:
        with contextlib.ExitStack() as local:
            joint_locks(stack if stack is not None else local)
            return _claim_locked(q, name, host, t0, cmd, fair, recheck)
    except _JOINT_ERRORS:
        return None, "联合授权、锁或认领状态不可核实，这轮不放行", False


def in_claim_pool(pool, frozen, fallback):
    """有认领时只认冻结池。推演新放行行才按本轮主机归属判断。"""
    return frozen == pool if frozen else fallback


def pool_claims(q, bindings):
    """联合清单按 current 中固化的执行池分开试跑，授权变化不改变存量归属。"""
    pool = (q.get("_grant") or {}).get("pool")
    if not pool:
        return []
    return [c[0] for c, binding in bindings.items() if in_claim_pool(pool, binding["pool"], False)]


def _claim_limit(q, host, name, cmd, fair):
    """没有启动回调的直接认领也只接受当前有效策略。"""
    h = row_hints(name, cmd)
    if h.get("scratch") or _P.hint_error(h, q.get("joint")):  # 直接认领没有本机容量快照
        return False
    path = _C.Paths(host).sched
    try:
        doc = json.loads(_C.read(path, "{}") or "{}")
        if not isinstance(doc, dict) or _S.limit_policy(path, doc, persist=False).get("job_limit_error"):
            return False
        rule = _P.job_policy(doc, q)
        if _P.project_hit(_P.allowed_projects(doc, False), q.get("project")):
            return False
        if _P.active_limit(rule.get("max_job_min")) or h.get("timeout_min"):
            fair.update(_P.run_limits(doc, dict(h, name=name, project=q["project"]), q), timeout_min=h.get("timeout_min"))
        if not _P.active_limit(rule.get("max_job_min")):
            return True
        r = dict(h, project=q["project"], name=name)
        ix = _S.hist_index(_C.load_hist({}) or [], _C.load_hist_resets({}), dur=True)
        _S.trial_policy(doc, ix, (), _S.trial_snapshots(doc, host))
        code = _RT.guard(doc, r, ix.admit, q)
        fair.update(_canary=r.get("_canary"), _trial_slot=r.get("_trial_slot"))
        if code:
            fair["_block"] = code
        return not code
    except (ValueError, TypeError, OSError, AttributeError):
        return False


def _trial_live(state, name, host, attempt, current):
    if state:
        if state not in current:
            current[state] = {(n, h, a) for n, _, _, h, a in read_current(state, strict=True)}
        return (name, host, attempt) in current[state]
    # 单元 .ok 在容器本地。其他主机在下一份运行快照发布前也要看见握手。
    st = json.loads(_C.read(_C.Paths(host).status, "{}", strict=True))
    pid, since = attempt
    if st.get("t", 0) <= since:
        return _C.time.time() - since < _C.STATUS_STALE_S
    return _C.time.time() - st["t"] < _C.STATUS_STALE_S and any(
        j.get("pid") == pid and j.get("name") == name for j in st.get("running", ()))


def trial_taken(job, q, name, host, attempt):
    """登记锁内按池和归属人点读试跑定位。只认仍在 current 的代次，含 PID 0，失败与重试自动释放。"""
    slot = job.pop("_trial_slot", None)
    if not slot:
        return False
    pool, owner, serial, script = slot
    path = os.path.join(_C.HOME, "hosts", ".trial-" + _P.sync_content_hash([pool, owner])[:24])
    try:
        rows = json.loads(_C.read(path, "[]", strict=True))
        keep, current = [], {}
        for state, n, h, att, sig in rows:
            if _trial_live(state, n, h, att, current):
                if serial or (script and script == sig):
                    return True
                keep.append([state, n, h, att, sig])
        keep.append([q.get("state"), name, host, attempt, script])
        _C.write(path, json.dumps(keep))
    except (OSError, ValueError, TypeError):
        return True
    return False


def _claim_locked(q, name, host, t0, cmd, fair, recheck=None):
    """共享清单认领一行（清单锁内，锁不上抛 OSError，唯一实现；claim 委托它）：
    锁内重读清单正文、current 与标记（这一轮开头读的都可能已过时：`labmon queue` 改清单、改 par 与别的主机认领都在同一把锁里），
    核对这一行还在清单里、没被领走、没标完（.done / .failed / .verify），全池已认领行数（current 的行数，含原地转来的旧行）小于清单此刻声明的 par；
    都满足就把 attempt 加一、写下启动中的一行（PID 0）。
    返回 (attempt, 原因, raced)：
    - 成功：(att, None, False)；
    - 正常多机并发撞车（刚被他机领走、刚标完、全池刚跑满 par、行已移出清单）：(None, 原因, True)，真放行静默跳过继续看下一行、不写 waiting 或发瞬态事件；
    - 真实故障（清单读不到、attempts.json 读不了或写坏了）：(None, 原因, False)，照常报等待供排查。"""
    st = q["state"]
    with list_lock(q, required=True):
        joint = q.get("joint")
        if joint:
            _joint_recheck(q, host)
        text = _C.read(q["jobs_path"], None)
        if text is None:
            return None, "清单读不到，这轮不认领 %s" % name, False
        rows = parse_jobs(text)
        if (bad := pool_refuse(rows=rows)):
            return None, bad, False
        rmap = first_rows(rows)
        if name not in rmap:
            return None, "%s 已不在清单里" % name, True
        par = list_par(text)
        try:
            limit = _P.list_per_host(text)
        except ValueError as exc:
            return None, str(exc), False
        seen = {}
        if cmd is not None and cmd != rmap[name].strip():
            return None, "清单行已变化", True
        if joint and (rec := intent(q, name, rmap[name])):
            if code := move_block(_read_reg(_C.Paths(host).sched), rec["row"]["migration"], q["project"]):
                return None, code, True
        if fair is None:
            fair = {}
        if not (recheck() if recheck else _claim_limit(q, host, name, rmap[name], fair)):
            return None, fair.pop("_block", "调度策略或时长依据已变化"), True
        if joint:
            lines, bindings, seen = _joint_state(q)
            parsed = list(bindings)
            if "paused" in os.listdir(st):
                return None, "联合清单已暂停", False
        else:
            os.makedirs(st, exist_ok=True)
            if {"paused", _P.JOINT_STATE}.intersection(os.listdir(st)):
                return None, "清单已暂停或转换", True
            lines = _cur_lines(st)
            parsed = [c for c in (_parse_cur_line(l) for l in lines) if c is not None]
        hit = next((c for c in parsed if c[0] == name), None)
        if hit is not None:
            return None, "%s 刚被主机 %s 领走" % (name, hit[3] or "?"), True
        # 当前清单锁同时保护 PID 0、握手后的行和旧版没有时限尾列的行。
        canary = fair.pop("_canary", None)
        if canary:
            names = pool_claims(q, bindings) if joint else [c[0] for c in parsed]
            if _RT.canary_block(canary, _RT.active_canary_keys(names, rmap.items(), {"pool": fair.get("pool")} if fair else None)):
                return None, _P.CANARY_WAIT, False
        markers = set(os.listdir(st))
        if marked(markers, name):
            return None, "%s 刚标完" % name, True
        if recheck and par == 1 and name != next((n for n in rmap if not marked(markers, n)), None):
            return None, "串行队首已变化", True
        if limit:
            if len(parsed) != len(lines) or any(not c[3] for c in parsed):
                return None, "无法确认在跑行归属，暂不认领", False
            used = sum(c[3] == host for c in parsed)
            if _P.per_host_full(limit, used):
                return None, _P.per_host_wait(limit, used), True
        if len(lines) >= par:
            return None, "全池已有 %d 行在跑（par=%d），等有行收尾" % (len(lines), par), True
        af = os.path.join(st, ATTEMPTS)
        try:                                      # 计数读不了或写坏了：这一轮不认领，不从 1 重数、不覆盖（attempt 隔离靠它单调）
            if not joint:
                seen = json.loads(_C.read(af, "{}", strict=True) or "{}")
        except OSError as e:
            return None, "认领次数 %s 读不了（%s），这轮不认领 %s" % (ATTEMPTS, e, name), False
        except ValueError:
            seen = None
        n = seen.get(name) if isinstance(seen, dict) else None
        if not isinstance(seen, dict) or not (n is None or (isinstance(n, int) and not isinstance(n, bool) and n > 0)):
            return None, "认领次数 %s 写坏了，不认领 %s（不重数，免得和旧的一次认领撞号）：项目方核对后修好或删掉坏的那一项" % (ATTEMPTS, name), False
        att = (n or 0) + 1
        if trial_taken(fair, q, name, host, att):
            return None, _P.CANARY_WAIT, False
        seen[name] = att
        _C.write(af, json.dumps(seen, ensure_ascii=False))
        line = cur_line(name, 0, t0, host, att)
        if joint:
            path = _drain_path(host, q["key"])
            os.makedirs(os.path.dirname(path), exist_ok=True)
            # 联合 current 固定九列，资格随已有本机定位保存，只保留仍在跑的认领。
            item = dict(reg=q["_reg"], fences=q["_fences"])
            live = {c[0]: c[4] for c in parsed if c[3] == host}
            previous = _read_reg(path).get("fair", {}) if live and os.path.exists(path) else {}
            saved = {k: v for k, v in previous.items() if live.get(k) == v[0]}
            saved[name] = [att, fair]
            item["fair"] = saved
            _C.write(path, json.dumps(item))
            line += " %s %d" % (q["_grant"]["pool"], q["generation"])
            _drop_joint_wait(q, name)
        elif fair:
            line += _P.fair_token(fair) + _RT.token(fair)
        _put_cur(st, lines + [line])
        return att, None, False


def claim(q, name, host, t0):
    """共享清单认领一行（兼容两元组入口，委托 claim_try）：返回 (attempt, 原因)。"""
    att, why, _raced = claim_try(q, name, host, t0)
    return att, why


def mark_pending_start(q, cur):
    """本机接管时只标记仍属于这次启动的 PID 0。正常握手中的行不能被人工收回。"""
    with list_lock(q, required=True):
        lines, bindings, _ = _joint_checked(q)
        for i, claim in enumerate(bindings):
            if claim == cur and not _P.pending_start(lines[i].split()):
                lines[i] += " pending"
                _put_cur(q["state"], lines)
                return True
    return False


def confirm_claim(q, name, host, attempt, pid):
    """启动握手：起了进程后把自己那行启动中的 PID 0 换成真 PID（清单锁内；已换过的不再写，握手锁不上时下一轮 shared_round 补做）。
    行已不在（被 queue retry --force 隔离）返回 False，调用方停掉刚起的进程。"""
    st = q["state"]
    with list_lock(q, required=True):
        lines = _claim_lines(q)
        for i, l in enumerate(lines):
            p = l.split()
            if is_claim(p, name, pid, host, attempt):
                if p[1] != str(pid):
                    if _P.pending_start(p):
                        p.pop()
                    lines[i] = " ".join([p[0], str(pid)] + p[2:])
                    _put_cur(st, lines)
                return True
    return False


def settle(q, name, pid, host, attempt, marks=()):
    """共享清单收尾一格（清单锁内，锁不上抛 OSError）：核对 current 里还是这一格（名称、PID、主机、attempt），才写标记 marks [(扩展名, 内容)]、
    删掉这一行（提交点），再清掉退出码文件，返回 True；行已不在（被显式重试隔离，旧 owner 回来晚了）什么都不写，返回 False：这次结果作废。
    几台同时收尾同一格（owner 已归还、池内别的成员代收）也只做一次。删行写不下时抛 OSError：标记可能已写、这一行与退出码都还在，
    接着重试或接管、代收时按同一个退出码再提交一次（结果一样）；退出码在删行之后才清，清不掉不影响已提交的结果。"""
    st = q["state"]
    with list_lock(q, required=True):
        lines = _claim_lines(q)
        keep = [l for l in lines if not is_claim(l.split(), name, pid, host, attempt)]
        if len(keep) == len(lines):
            return False
        if q.get("joint"):
            moves = read_moves(q["key"])
            move = moving(q, (name, pid, None, host, attempt), moves)
            if move and (not marks or move.get("unsent") is not True):
                log = os.path.join(q["logs"], name + ".log")  # 仍持有 current，崩溃重试时不重复归档。
                with contextlib.suppress(FileNotFoundError):
                    os.rename(log, log + ".a%d" % attempt)
                marks = ()
            elif marks:
                drop_move(q, name, moves)
        for ext, text in marks:
            _C.write(os.path.join(st, name + ext), text)
        _put_cur(st, [""] if q.get("joint") and not keep else keep)
        for f in {rc_path(st, name, attempt), rc_path(st, name)}:
            with contextlib.suppress(OSError):  # 已提交，残留退出码不影响下一次认领。
                os.remove(f)
        return True


def mark_free(q, name, marks):
    """共享清单里没认领过的一行直接记结果（成组的同伴开跑后失败了、这一行还在队首等着，fail_unstarted；#581）：清单锁内核对这一行此刻
    没有任何主机认领（current 里没有它）、也没标完，才写 marks [(扩展名, 内容)]，返回 True；已被认领或已标完的什么都不写，返回 False。
    锁不上、current 读不了抛 OSError（不写）。"""
    st = q["state"]
    with list_lock(q, required=True):
        if any(l.split()[0] == name for l in _claim_lines(q)) or marked(set(os.listdir(st)), name):
            return False
        if q.get("joint") and marks:
            drop_move(q, name)
        for ext, text in marks:
            _C.write(os.path.join(st, name + ext), text)
        return True


def verify_mark(attempt, host, why, t=None):
    """待核验标记 .verify 的那一项（settle 的 marks 用）：attempt、主机、时刻、原因，JSON。"""
    return (_P.VERIFY_EXT, json.dumps({"attempt": attempt, "host": host, "t": round(t or _C.time.time()), "why": why}, ensure_ascii=False))


def outcome_marks(rc, why):
    """有退出码的一格按退出码记标记（owner 已归还、别的成员代为收尾）：0 记 .done，其余记 .failed（内容写原因）。"""
    return [(".done", "")] if rc == "0" else [(".failed", "%s\n" % why)]


def run_elsewhere(host, q, cur, gone):
    """状态目录 current 里的任务 cur（read_current）是不是别的主机放行的、这台不该动：是就返回那台主机，否则为 None（#88）。
    同一条清单登记在两台（借来的主机还了再借回、自用主机恢复时旧登记还在），回来那台的 worker 看不到另一个容器里的 PID，
    以前当成服务器重启记中断、删 current、重跑同一个任务。现在：
    - current 写明了放行的主机（11-10 起）：是别的主机、看板又没说它已归还（gone，容器没了）的，一概不动：不接管、不收尾、不放行这条清单，
      等那台的 worker 自己收尾（跑完删掉 current）。那台 worker 不在、状态多久没更新都一样：判断不了就不动，由等待原因与事件告诉人；
    - 旧格式（没写主机）：别的主机（不在 gone）状态里的 running 列着这条清单的这个任务就不动，没列着的照旧当本机留下的。"""
    name, _, _, who = cur[:4]
    if who:
        return who if who != host and who not in gone else None
    for f in sorted(glob.glob(os.path.join(_C.HOME, "hosts", "*", "status.json"))):
        h = os.path.basename(os.path.dirname(f))
        if h == host or h in gone:
            continue
        try:
            st = json.loads(_C.read(f, "{}") or "{}")
            if any(j.get("kind") == "queue" and j.get("name") == name and _P.same_list(q, j.get("root"), j.get("queue"))
                   for j in st.get("running") or []):
                return h
        except (ValueError, TypeError, AttributeError):
            continue
    return None


GUARD_RE = re.compile(r"(?:\[\[?|\btest)\s+-[efs]\s+['\"]?([^\s'\"\]]+)")


LOCAL_EVERY = 300        # 多久扫一次待跑任务声明的本地依赖


def scratch_dir(project, name):
    """单格临时目录 $LABMON_SCRATCH：只给这一格用，跑成功后删。"""
    return os.path.join(_C.LOCAL, "jobs", _C.NAME_RE.sub("_", project or "_"), _C.NAME_RE.sub("_", name))


def cache_dir(project):
    """项目的本地缓存目录 $LABMON_CACHE：跨格用、能重算的中间文件；续租、容器重启会清空。"""
    return os.path.join(_C.LOCAL, "cache", _C.NAME_RE.sub("_", project or "_"))


body = _P.job_body


def expand(s, env):
    return re.sub(r"\$\{(\w+)\}|\$(\w+)", lambda m: env.get(m.group(1) or m.group(2), m.group(0)), s)


TaskDirs = namedtuple("TaskDirs", "queue_root project_root execution_cwd cache_dir scratch_dir shared_root public_root")


_LEASE_KEYS = _P.COLAB_TASK_ENV_KEYS + ("LABMON_ATTEMPT_ID", "LABMON_LEASE_ID", "LABMON_LEASE_GEN", "LABMON_PUBLIC_ROOT", "TMPDIR")


def clear_lease_env(env):
    for key in _LEASE_KEYS + ("LABMON_WORKSPACE_OWNER", "LABMON_PREPARED_PUBLIC", "LABMON_SYNC_TOKEN", "QUEUE_STATE", "QUEUE_LOGS"):
        env.pop(key, None)


def task_lease(env):
    """只从 Agent 传给 worker add 的进程环境取本槽租约，不允许普通清单 .env 改写执行目录。"""
    if env.get("LABMON_ATTEMPT_ID") and env.get("LABMON_COLAB_POOL") and env.get("LABMON_WORK_DIR"):
        return {k: env[k] for k in _LEASE_KEYS if k in env}
    return {}


def task_dirs(q, name=None, shared_root=None, public_root=None):
    """队列根存放尝试状态。执行从项目根开始，单包的 cd 只改变命令内的工作目录。"""
    root, project = q["root"], q.get("project")
    lease = q.get("lease") or task_lease(os.environ)
    work = lease.get("LABMON_WORK_DIR")
    if shared_root is None:
        shared_root = _C.task_shared_root()
    return TaskDirs(root, work or root, work or root,
                    os.path.join(work, ".cache") if work else cache_dir(project),
                    os.path.join(root, ".scratch") if work else (scratch_dir(project, name) if name else None),
                    shared_root, lease.get("LABMON_PUBLIC_ROOT", public_root))


def task_environment(q, dirs, **hardware):
    """依赖检查和实际启动共用初始环境及加载 .env 后需要恢复的键。"""
    env = dict(os.environ, QUEUE_ROOT=dirs.queue_root, LABMON_CACHE=dirs.cache_dir)
    lease = q.get("lease") or task_lease(os.environ)
    if lease:
        clear_lease_env(env)
    env.update(lease)
    if dirs.scratch_dir:
        env["LABMON_SCRATCH"] = dirs.scratch_dir
    _P.apply_task_env(env, dirs.project_root, dirs.shared_root, public_root=dirs.public_root, case_insensitive=_OS.is_windows(), **hardware)
    keys = _P.TASK_ENV_KEYS
    if lease:
        keys += _LEASE_KEYS + ("QUEUE_ROOT", "LABMON_CACHE", "LABMON_SCRATCH")
    return env, keys


def env_of(q, shared_root=None, public_root=None):
    """任务看到的变量（普通队列的 $LABMON_SCRATCH 按任务名另算）：标准目录、$LABMON_PROJ / $LABMON_SHARED / $LABMON_PUBLIC 加同名 .env。
    POSIX 有 bash 时与启动任务一致经 bash set -a 读入；Windows 或无 bash 时走纯 Python parse_dotenv，
    Windows 下同步规范化大小写键并按 PY 注入所属环境 Path。"""
    dirs = task_dirs(q, shared_root=shared_root, public_root=public_root)
    env, keys = task_environment(q, dirs)
    loaded = _load_task_env(q, dirs, env)
    # 与 build_job_command 一样，展开后恢复受管值，避免 needs= 与任务看到不同目录。
    loaded.update({k: env[k] for k in keys if k in env})
    return loaded


def _load_task_env(q, dirs, env):
    if _OS.is_windows():
        env = _OS.merge_env(env, case_insensitive=True)
    if q["env"]:
        if _OS.is_windows() or not shutil.which("bash"):
            env = _OS.parse_dotenv(_C.read(q["env"], ""), env)
        else:
            try:
                out = subprocess.run(["bash", "-c", 'set -a; . "$1" >/dev/null 2>&1; set +a; env -0', "_", q["env"]], cwd=dirs.execution_cwd,
                                     env=env, capture_output=True, timeout=20).stdout
                env = dict(x.split("=", 1) for x in out.decode("utf-8", "replace").split("\0") if "=" in x)
            except (OSError, subprocess.SubprocessError):
                env = _OS.parse_dotenv(_C.read(q["env"], ""), env)
    return _OS.inject_py_path(env, cwd=dirs.execution_cwd) if _OS.is_windows() else env


def masters(p, src):
    """有来源的本地依赖（needs=本地<主副本）：[(共享盘主副本, 本地路径)]。来源是目录、或本地路径带通配符时按文件名对应。"""
    if src.endswith(("/", "\\")) or os.path.isdir(src) or glob.has_magic(p):
        d = os.path.dirname(p)
        return [(f, os.path.join(d, os.path.basename(f))) for f in sorted(glob.glob(os.path.join(src, os.path.basename(p)))) if os.path.isfile(f)]
    return [(src, p)]


def check_needs(job, env):
    """清单行尾 needs= 声明的文件依赖：每项展开后的路径、此刻匹配到的文件、缺了怎么补。
    写了来源（needs=$W/w0.pt<$WC/w0.pt，来源可以是目录）的，缺了先从共享盘主副本拷（copy：要拷的 [(主副本, 本地)]），
    主副本还没有时这格跑成功后写回（publish）；没写来源的看命令会不会自己补（先 [ -f 路径 ] || 重新生成）。
    how：copy（从共享盘主副本拷）/ redo（命令自己重算）/ None（补不了）；页面上的文字由看板写。"""
    q = job.get("q") or dict(root=env.get("QUEUE_ROOT", ""), project=job.get("project"), lease=task_lease(env))
    dirs = task_dirs(q, job["name"], env.get("LABMON_SHARED", ""))
    env = dict(env, LABMON_SCRATCH=dirs.scratch_dir)
    guard = set(GUARD_RE.findall(expand(body(job["cmd"]), env)))
    out = []
    for need in job.get("needs") or []:
        pat, _, src = need.partition("<")
        p = expand(pat, env)
        files = sorted(f for f in glob.glob(p) if os.path.isfile(f))
        ms = masters(p, expand(src, env)) if src else []
        have = [m for m in ms if os.path.isfile(m[0])]
        copy = [m for m in have if not os.path.isfile(m[1])]
        redo = p in guard or bool(files) and all(f in guard for f in files)
        how = "copy" if have and (glob.has_magic(p) or len(have) == len(ms)) else "redo" if redo else None
        out.append({"pat": p, "files": files, "src": expand(src, env) or None, "copy": copy, "how": how, "heal": how is not None,
                    "publish": [(m, f) for m, f in ((os.path.join(expand(src, env), os.path.basename(f)) if len(ms) != 1 or glob.has_magic(p) else ms[0][0], f)
                                                    for f in files) if src and not os.path.isfile(m)]})
    return out


def stage(pairs):
    """把文件拷到位（先写 .part 再改名，拷到一半不会被当成好的）。返回 (个数, 字节)；出错抛 OSError。"""
    n = 0
    for a, b in pairs:
        os.makedirs(os.path.dirname(b) or ".", exist_ok=True)
        shutil.copyfile(a, b + ".part")
        os.replace(b + ".part", b)
        n += os.path.getsize(b)
    return len(pairs), n


def need_mounts(roots):
    """与依赖文件一样解析挂载点的真实路径，空根不能展开成当前目录。"""
    if isinstance(roots, str):
        roots = (roots,)
    shared = tuple(os.path.realpath(r) for r in roots if r)
    return shared, os.path.realpath(_C.LOCAL)


def local_need(path, mounts):
    """嵌套目录按最具体的根归类，同根时沿用共享挂载。"""
    shared, local = mounts
    if not shared:
        return True
    real = os.path.realpath(path)
    mount = _P.matching_mount(real, shared)
    return mount is None or (_P.path_under(real, local) and not _P.path_under(mount, local))


def local_deps(queues, shared_roots, envs):
    """只汇总续租会清空的现有本地文件。混合声明的补法也只取对应的本地项。"""
    mounts = need_mounts(shared_roots)
    rows = []
    for q in queues:
        for line in (_C.read(q["jobs_path"], "") or "").splitlines():
            if not line.strip() or line.lstrip().startswith("#") or "|" not in line:
                continue
            name, cmd = (x.strip() for x in line.split("|", 1))
            needs = hints(cmd)["needs"]
            if not needs or any(os.path.exists(os.path.join(q["state"], name + ext)) for ext in (".done", ".failed")):
                continue
            chk = check_needs({"name": name, "cmd": cmd, "needs": needs, "project": q["project"], "q": q}, envs(q))
            files, hows = [], set()
            for c in chk:
                for f in c["files"]:
                    if local_need(f, mounts):
                        files.append(f)
                        hows.add(c["how"])
            if files:
                rows.append({"project": q["project"], "queue": q["jobs"], "job": name, "files": files,
                             "bytes": sum(os.path.getsize(f) for f in files), "heal": None not in hows,
                             "how": None if None in hows else "copy" if hows == {"copy"} else "redo" if hows == {"redo"} else "mixed"})
    return rows


def job_cmd(q, name, rows=None):
    """清单里叫 name 的那一行的命令（按名字找清单行只在这里：接管与旁观的任务、fit 找清单行）：取第一条、跳过注释行，
    没有为 None。rows 是已经读好的 list_jobs(q)（fit 一次调用里只读一遍），不给就现读。"""
    return next((c.strip() for n, c in (list_jobs(q) if rows is None else rows) if n == name), None)


def pool_refuse(path=None, stop=None, gpus=None, *, rows=None):
    """共享清单登记、选窗和认领锁内共用。已读正文时直接校验本次快照。"""
    if gpus:
        return "交给算力池的清单不能写 --gpus：放到哪台、用哪几张卡由看板定"
    rows = rows if rows is not None else parse_jobs(_C.read(path, "") or "")
    gang = [n for n, c in rows if "gang=" in c and hints(c).get("gang")]
    if gang:
        return "交给算力池的清单不能有成组的行（gang=）：%s。成组的放到固定主机上跑" % "、".join(gang[:3])
    return None
