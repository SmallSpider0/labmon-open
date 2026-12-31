"""本机操作服务器上的 labmon worker：部署、拉起、停、看状态、登记队列。每条命令一次 ssh（复用看板的连接）。

    labmon worker start  29                       部署 main 上已提交的 labmon_worker.py 并拉起（已在跑则无缝替换，任务不受影响）
    labmon worker stop   29                       停 worker（运行中的任务继续跑）
    labmon worker status 29                       登记的队列、运行中与等待中的任务
    labmon worker add    29 ROOT JOBS --project a1 [--gpus 0] [--stop term]
                                                   登记一条队列（ROOT 是服务器上的绝对路径，JOBS 相对 ROOT）
    labmon worker rm     29 ROOT JOBS              移除登记（已归还或 SSH 失联的共享盘主机可经同盘在用主机代办）
    labmon worker limit  29 [heavy=2 …]           同 tag 同时运行数的上限（heavy= 删掉）
    labmon pause demo-b [--host 29] [--until 11-10] [--now]   临时指令：暂停、恢复、优先、drain（项目的不带 --host 记在主机清单、所有主机生效；
    labmon resume demo-b | focus a1 [--until 11-17] | unfocus a1 | drain 29 [--until …] | undrain 29     带 --host 的经 override_each 只下给那几台）
    labmon project init  29 [项目名]              按共享盘目录规范建目录（给了项目名连 projects/<项目名>/ 一起建），列出可共用的环境、数据集与权重

远端命令的输出由 run_out / override_each 收回来返回，这里不打印：命令行入口（__main__）打印出来，看板服务、借用与续租记进带时刻的日志或事件。
共享盘公共资源按 shared 挂载点定位，工作根 data_root 的目录规范见 data_root_readme.md（部署为其中的 README.md）；
传到服务器上的这两个文件都取 main 上已提交的版本（committed），工作区里改了一半的、分支上还没合并的都不会被拉起、借用、续租带上去。
worker 装在 worker_home（缺省 <data_root>/labmon，共享盘上一份供各主机共用）。都可在 ~/.config/labmon/hosts.toml 的 [[hosts]] 里改。
主机写了 shared（与其它主机共用的目录）时，start 让 worker 限速轮流统计其中第一个的按人用量（同一时刻只有一台在扫）；借来的主机不扫。
借来的组内服务器（borrow.py）也在这里当主机用（config.user_hosts），id 用组内服务器的。
"""
from __future__ import annotations

import ast
import base64
import bisect
import errno
from functools import partial
import inspect
import io
import json
import re
import secrets
import shlex
import subprocess
import symtable
import tarfile
import threading
import time
import tokenize
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, Iterator, Literal, cast

from . import agent as AG
from .labmon_agent import _install_tree
from . import caps as CP
from . import lan as L
from . import lease as LS
from . import link as LK
from .config import DOMAIN, ConfigError, active_hosts, all_hosts, home_candidates, home_host, home_key, host_defaults, host_pool, hosts_file, is_entry, is_other_private_host, is_pool_id, is_shared_host, pool_home, public_resource_root, rank_online, resolve_pool, shell_path, user_hosts
from .disk import DEFAULT_WORKER_HOME_DIR, PUBLIC_RES_DIRS
from .state import snapshot
from .worker import pure as WP

# worker 门面按导出表动态绑定 common.queue_stop_path。
from .worker import queue_stop_path  # pyright: ignore[reportGeneralTypeIssues]

if TYPE_CHECKING:
    _DocOwner = ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef

    _RunSSH = Callable[[dict, str], tuple[int, str]]
    _HomeKey = tuple[Literal["shared"], str] | tuple[Literal["host"], str, str]
    # 沿用 agent 已导入的身份类型，保持 users 的延迟导入。
    _Ident = AG.U.Ident

HERE = Path(__file__).resolve().parent


def host_conf(hid: str) -> dict:
    hosts = {str(h.get("id")): h for h in user_hosts()}
    if hid not in hosts:
        from . import ephemeral as EP
        eph = EP.active_agent_host(hid)
        if eph is not None:
            return eph
        raise ConfigError(f"{hosts_file()} 里没有主机 {hid}")
    h = host_defaults(hosts[hid])
    if h.get("returned"):
        raise ConfigError(f"主机 {hid} 已归还（{h['returned']}）；" + ("再借用 labmon borrow " if h.get("borrow") else "再借到时先 labmon host restore ") + hid)
    return h


def via_candidates(hid: str, home: str | _HomeKey | None = None, *, fallback_peers: bool = False, who: _Ident | None = None,
                   snap: dict | None = None, priority: dict[str, int] | None = None) -> list[dict]:
    """返回可代办 hid 登记/共享盘操作的主机候选列表（在线且 worker 运行中的排最前，供 via、run_out、project_init 与 queuectl 共用）：
    - 在用主机返回它自己；当 fallback_peers=True 且为非独立共享盘主机时，将同 worker_home 其余在用非独立主机按在线健康排前作为 rc==255 备选
      （严格排除他人个人私有主机，对普通用户还须满足 users.may_host 权限边界）；
    - 已归还、清单已无或共享清单入口（池 is_pool_id、域 domain）返回同共享盘的非私有在用主机（非独立主机），优先按全局快照把在线主机排前；
      域每个 worker_home 一份，home 必须给（pool.domain_home 或登记里的 home）。"""
    from . import users as U
    act = active_hosts()
    non_admin = who is not None and getattr(who, "role", None) != "admin"
    if any(str(h["id"]) == hid for h in act):
        h0 = host_conf(hid)
        if not fallback_peers or CP.host_caps(h0).home[0] != "shared":
            return [h0]
        key = home_key(h0)
        rest = [
            x for x in act
            if str(x["id"]) != hid
            and CP.host_caps(x).home[0] == "shared"
            and not is_other_private_host(x, who)
            and (not non_admin or U.may_host(cast("_Ident", who), str(x["id"])))
        ]
        peers = [host_conf(str(o["id"])) for o in home_candidates(key, rest)]
        return [h0, *rank_online(peers)]
    from . import ephemeral as EP
    eph = EP.active_agent_host(hid)
    if eph is not None:
        return [eph]
    if hid == DOMAIN and home is None:
        raise ConfigError(f"域 {DOMAIN} 的登记要指明在哪个共享盘（worker_home）：带上 --project <项目>")
    if is_pool_id(hid) and home is None:                 # 共有型算力池（#24、#212）：登记在对应池的 worker_home 下，经共用该目录的在用主机代办
        home = pool_home(hid)
        if home is None:
            raise ConfigError("主机清单里没有可用主机：算力池的登记没有地方放")
    old_h = next((h for h in all_hosts() if str(h["id"]) == str(hid)), None)
    if old_h and CP.host_caps(old_h).home[0] != "shared":
        raise ConfigError(f"{hid} 是独立主机且已不在用，没有共享盘代办主机：它的登记现在动不了")
    key = home_key(old_h) if old_h else (("shared", home.rstrip("/")) if isinstance(home, str) else home)
    rest = [x for x in act if not is_other_private_host(x, who)]
    cands = [host_conf(str(o["id"])) for o in home_candidates(key, rest)] if key else []
    if not cands:
        show = key[-1] if isinstance(key, tuple) else (key or "不知道在哪")
        raise ConfigError(f"{hid} 已不在用，又没有与它共用 worker 目录（{show}）的在用主机：它的登记现在动不了")
    return rank_online(cands, snap, priority)


def via(hid: str, home: str | _HomeKey | None = None) -> dict:
    """在哪台上操作这台目录下的登记（worker rm 与共有池 add/rm）：返回 via_candidates 的首选主机。"""
    return via_candidates(hid, home)[0]


DEPLOY_REF = "main"     # 部署到服务器上的只取这个分支：在分支的 worktree 里跑 labmon 也不会把没合并的版本推上去
START_CHECK_S = 3       # 拉起 worker 后隔多久看它还在不在（启动即崩的报“拉起失败”）
START_WAIT_S = 60       # 有旧 worker 时最多等多久让它交接（新 worker 等旧的做完这一轮、退出后才写 worker.pid，#686）；
                        # 超过 worker.TICK_SLOW_S（60 秒）的一轮本身就算慢


def committed(name: str, *, commit: str | None = None) -> str:
    """本包里一个文件在 main 上已提交的版本：部署到服务器上的只取它，改了要先合进 main（本地的 main，合并后先 pull）。
    路径相对本包目录（./），仓库根在哪都一样。"""
    return subprocess.run(["git", "-C", str(HERE), "show", f"{commit or DEPLOY_REF}:./{name}"], capture_output=True, text=True, encoding="utf-8", check=True).stdout


def committed_probe() -> str:
    """与 worker_bundle 一样只取部署分支，旧 worker 目录也能独立运行。"""
    from .probe_source import standalone
    return standalone("probe.py", committed)


def committed_tree(subdir: str) -> list[str]:
    """本包里一个子目录在 main 上已提交的所有 .py 文件路径（相对本包目录，按字母序）。目录在 DEPLOY_REF 上还不存在时返回空表。"""
    r = subprocess.run(["git", "-C", str(HERE), "ls-tree", "-r", "--name-only", DEPLOY_REF, "--", subdir], capture_output=True, text=True, encoding="utf-8")
    if r.returncode != 0 or not isinstance(r.stdout, str):
        return []
    return sorted(p for p in r.stdout.splitlines() if p.endswith(".py"))


def worker_tree_files() -> list[str]:
    """与提交版相同的递归相对路径，兼作打包缓存签名。"""
    return sorted(p.relative_to(HERE).as_posix() for p in (HERE / "worker").rglob("*.py") if p.is_file())


def worker_bundle() -> tuple[str, list[str]]:
    """把 main 上已提交的 labmon_worker.py、worker/**/*.py 与 ka.sh 打成 tar.gz 再 base64，经一条 ssh 的 stdin 送出。
    返回 (base64 文字, worker/**/*.py 的文件名列表)；全部文件内容仍只经 committed() 读取。"""
    now = int(time.time())
    pkg = committed_tree("worker")
    items = [("labmon_worker.py", 0o755), ("ka.sh", 0o755)] + [(p, 0o644) for p in pkg]
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, mode in items:
            data = committed(name).encode("utf-8")
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mode = mode
            ti.mtime = now
            tf.addfile(ti, io.BytesIO(data))
    return base64.b64encode(buf.getvalue()).decode("ascii"), [p.split("/", 1)[1] for p in pkg]


# 轻量零依赖临时 worker/agent zipapp 引导入口（Python 3.8+ 纯标准库，#690 C4 / #739）：
# 启动时将 worker、探针与临时运行时原子解包到容器本地盘（绝不落 Drive FUSE），
# 再按首个子命令分发给 labmon_worker.py 或 labmon_agent.py（缺省直接进 labmon_agent.py）。
_ZIPAPP_MAIN = """#!/usr/bin/env python3
import hashlib
import os
import sys
import tempfile
import zipfile
import shutil


from _ephemeral_runtime import _install_tree

def _find_flag(argv, names):
    for i, tok in enumerate(argv):
        if tok in names and i + 1 < len(argv):
            return argv[i + 1]
        for nm in names:
            if tok.startswith(nm + "="):
                return tok.split("=", 1)[1]
    return None


def _default_worker_home(argv):
    wh = _find_flag(argv, ("--worker-home",))
    if wh:
        return os.path.abspath(os.path.expanduser(wh))
    dr = _find_flag(argv, ("--worker-dir", "--data-root"))
    if dr:
        return os.path.join(os.path.abspath(os.path.expanduser(dr)), "labmon")
    hid = _find_flag(argv, ("--host-id", "--host"))
    if hid:
        return os.path.join("/tmp/labmon", hid, "labmon")
    env_wh = os.environ.get("LABMON_HOME")
    if env_wh:
        return os.path.abspath(os.path.expanduser(env_wh))
    return "/tmp/labmon/work/labmon"


def _restore_probe(zf, info):
    start, left, right = map(int, info.comment.split())
    lines = zf.read(info).splitlines(True)
    lines[start:start+right-left] = zf.read("worker/osutil.py").splitlines(True)[left:right]
    return b"".join(lines)


def extract_bundle(zip_path, target_home):
    os.makedirs(target_home, exist_ok=True)
    with open(zip_path, "rb") as fh:
        sha = hashlib.sha256(fh.read()).hexdigest()[:24]
    stamp = os.path.join(target_home, ".zipapp_sha")
    required = ("labmon_worker.py", "labmon_agent.py", "probe.py")
    try:
        if os.path.isfile(stamp) and all(os.path.isfile(os.path.join(target_home, n)) for n in required):
            with open(stamp, "r", encoding="utf-8") as sf:
                if sf.read().strip() == sha:
                    with zipfile.ZipFile(zip_path) as zf:
                        if all(os.path.isfile(os.path.join(target_home, n)) for n in zf.namelist() if n.startswith("worker/")):
                            return target_home
    except OSError:
        pass
    tmp_dir = tempfile.mkdtemp(prefix=".unpack.", dir=target_home)
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                nm = info.filename
                if nm == "__main__.py" or nm.endswith("/"):
                    continue
                if nm.startswith("/") or ".." in nm.replace("\\\\", "/").split("/"):
                    continue
                dst = zf.extract(info, tmp_dir)
                if nm == "probe.py" and info.comment:
                    with open(dst, "wb") as f:
                        f.write(_restore_probe(zf, info))
                if nm == "_ephemeral_runtime.py":
                    nm = "labmon_agent.py"
                    os.replace(dst, os.path.join(tmp_dir, nm))
                    dst = os.path.join(tmp_dir, nm)
                if nm in ("labmon_worker.py", "labmon_agent.py", "ka.sh"):
                    os.chmod(dst, 0o755)
            names = [n[7:] for n in zf.namelist() if n.startswith("worker/") and n.endswith(".py")]
        _install_tree(tmp_dir, target_home, names)
        import glob
        cache = os.path.join(target_home, "__pycache__")
        if not os.path.islink(cache):
            for stale in glob.glob(os.path.join(glob.escape(cache), "labmon_agent.*.pyc")):
                os.unlink(stale)
            try:
                os.rmdir(cache)
            except OSError:
                pass
        tmp_s = os.path.join(tmp_dir, ".zipapp_sha.tmp")
        with open(tmp_s, "w", encoding="utf-8") as sf:
            sf.write(sha + "\\n")
        os.replace(tmp_s, stamp)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return target_home


def main():
    argv = list(sys.argv[1:])
    zip_path = os.path.dirname(os.path.abspath(__file__))
    if not os.path.isfile(zip_path):
        zip_path = os.path.abspath(sys.argv[0])
    target_home = _default_worker_home(argv)
    extract_bundle(zip_path, target_home)
    if target_home not in sys.path:
        sys.path.insert(0, target_home)
    # 这里直接导入解包后的入口，不经过脚本的 __main__。
    sys.dont_write_bytecode = True
    sys.pycache_prefix = os.devnull
    if argv[:1] == ["worker"]:
        import labmon_worker as lw
        sys.argv = [os.path.join(target_home, "labmon_worker.py")] + argv[1:]
        return lw.main()
    sys.modules.pop("labmon_agent", None)  # 入口需使用解包后的 __file__
    import labmon_agent as la
    return la.main(argv)


if __name__ == "__main__":
    sys.exit(main())
"""

# 轻量 worker/agent zipapp 防误打包统一安全体积上限（512 KiB = 524,288 字节）
WORKER_ZIPAPP_MAX_BYTES = 512 * 1024
_ZIPAPP_LOCK = threading.Lock()
_ZIPAPP_CACHE: dict[bool, tuple[tuple, bytes]] = {}
_CODING_COOKIE_RE = re.compile(r"^[ \t\f]*#.*?coding[:=][ \t]*([-_.a-zA-Z0-9]+)")
_DOC_OWNERS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def _iter_doc_stmts(root: ast.AST) -> Iterator[tuple[_DocOwner, ast.Expr]]:
    """仅遍历语句树，枚举 Module / ClassDef / FunctionDef / AsyncFunctionDef 体中真正的 docstring 语句。"""
    stack = [root]
    while stack:
        node = stack.pop()
        body = getattr(node, "body", None)
        if isinstance(node, _DOC_OWNERS) and body:
            first = body[0]
            if (isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                yield node, first
        if body:
            stack.extend(body)
        for attr in ("orelse", "finalbody", "handlers", "cases"):
            sub = getattr(node, attr, None)
            if sub:
                stack.extend(sub)


def _doc_strip_edits(
    lines: list[str],
    line_starts: list[int],
    tokens: list[tokenize.TokenInfo],
    doc_nodes: list[tuple[_DocOwner, ast.Expr]],
) -> tuple[list[tuple[int, int, str]], list[tuple[int, int]]]:
    """为每个真正的 docstring 计算精确字符替换跨度（向外吸收包裹括号，按语法上下文决定替空或替 pass）。"""
    tok_starts = [t.start for t in tokens]
    n_tok = len(tokens)
    skip_types = (tokenize.NL, tokenize.COMMENT)

    def _byte_to_char(lineno: int, byte_col: int) -> int:
        line = lines[lineno - 1]
        return byte_col if line.isascii() else len(line.encode("utf-8")[:byte_col].decode("utf-8"))

    def _prev_sig(idx: int) -> int:
        j = idx - 1
        while j >= 0 and tokens[j].type in skip_types:
            j -= 1
        return j

    def _next_sig(idx: int) -> int:
        j = idx + 1
        while j < n_tok and tokens[j].type in skip_types:
            j += 1
        return j

    edits: list[tuple[int, int, str]] = []
    doc_ranges: list[tuple[int, int]] = []
    for owner, stmt in doc_nodes:
        s_pos = (stmt.lineno, _byte_to_char(stmt.lineno, stmt.col_offset))
        e_pos = (cast(int, stmt.end_lineno), _byte_to_char(cast(int, stmt.end_lineno), cast(int, stmt.end_col_offset)))
        i = bisect.bisect_left(tok_starts, s_pos)
        first_i = last_i = None
        while i < n_tok and tokens[i].start < e_pos:
            if tokens[i].type == tokenize.STRING and tokens[i].end <= e_pos:
                first_i = i if first_i is None else first_i
                last_i = i
            i += 1
        if first_i is None or last_i is None:
            continue
        # 向外吸收完整包裹括号（如 (("a"\n "b"))），避免残留空括号或 `(pass)` 语法错
        while True:
            pi, ni = _prev_sig(first_i), _next_sig(last_i)
            if (pi >= 0 and ni < n_tok
                    and tokens[pi].type == tokenize.OP and tokens[pi].string == "("
                    and tokens[ni].type == tokenize.OP and tokens[ni].string == ")"):
                first_i, last_i = pi, ni
            else:
                break
        pi, ni = _prev_sig(first_i), _next_sig(last_i)
        prev_tok = tokens[pi] if pi >= 0 else None
        next_tok = tokens[ni] if ni < n_tok else None
        after_colon = bool(prev_tok and prev_tok.type == tokenize.OP and prev_tok.string == ":")
        before_semi = bool(next_tok and next_tok.type == tokenize.OP and next_tok.string == ";")
        sole_stmt = (not isinstance(owner, ast.Module)) and (len(owner.body) == 1)

        s_line, s_col = tokens[first_i].start
        e_line, e_col = tokens[last_i].end
        s_off, e_off = line_starts[s_line] + s_col, line_starts[e_line] + e_col
        end_line_str = lines[e_line - 1]
        has_bslash = "\\" in end_line_str[e_col:].split("#", 1)[0]
        is_future_semi = (
            isinstance(owner, ast.Module) and before_semi and len(owner.body) > 1
            and isinstance(owner.body[1], ast.ImportFrom) and owner.body[1].module == "__future__"
        )
        if is_future_semi and next_tok is not None:
            se_line, se_col = next_tok.end
            se_str = lines[se_line - 1]
            while se_col < len(se_str) and se_str[se_col] in (" ", "\t"):
                se_col += 1
            e_off = line_starts[se_line] + se_col
            repl = "\n" * (se_line - s_line)
            if not lines[s_line - 1][:s_col].strip():
                s_off = line_starts[s_line]
        else:
            need_pass = sole_stmt or after_colon or before_semi
            nl_cnt = e_line - s_line
            if need_pass and nl_cnt > 0 and (before_semi or has_bslash):
                if after_colon:
                    repl = "\\\n" * nl_cnt + "pass"
                else:
                    lead = lines[s_line - 1][:s_col]
                    repl = "\n" * nl_cnt + lead + "pass"
                    if not lead.strip():
                        s_off = line_starts[s_line]
            elif need_pass:
                repl = "pass" + ("\n" * nl_cnt)
            else:
                if has_bslash and next_tok is not None and 1 <= next_tok.start[0] <= len(lines):
                    e_line, e_col = next_tok.start
                    e_off = line_starts[e_line] + e_col
                    end_line_str = lines[e_line - 1]
                    nl_cnt = e_line - s_line
                repl = "\n" * nl_cnt
                if not lines[s_line - 1][:s_col].strip():
                    s_off = line_starts[s_line]
            if not (before_semi or (need_pass and has_bslash)):
                m = e_col
                while m < len(end_line_str) and end_line_str[m] in (" ", "\t"):
                    m += 1
                if m == len(end_line_str) or end_line_str[m] in ("\n", "\r"):
                    e_off = line_starts[e_line] + m
        edits.append((s_off, e_off, repl))
        doc_ranges.append((s_off, e_off))
    return edits, doc_ranges


def _comment_strip_edits(
    lines: list[str],
    line_starts: list[int],
    tokens: list[tokenize.TokenInfo],
    doc_ranges: list[tuple[int, int]],
) -> list[tuple[int, int, str]]:
    """为非保留的 `#` 注释计算删除跨度（保留首行 shebang、1–2 行 PEP 263 编码声明与字符串内 `#`）。"""
    doc_ranges.sort()
    doc_starts = [r[0] for r in doc_ranges]

    def _enclosing_doc_end(off: int) -> int:
        idx = bisect.bisect_right(doc_starts, off) - 1
        return doc_ranges[idx][1] if (idx >= 0 and doc_ranges[idx][0] <= off < doc_ranges[idx][1]) else -1

    line1_comment_or_blank = (not lines[0].strip()) or lines[0].lstrip(" \t\f").startswith("#")
    edits: list[tuple[int, int, str]] = []
    for tok in tokens:
        if tok.type != tokenize.COMMENT:
            continue
        c_line, c_col = tok.start
        c_off = line_starts[c_line] + c_col
        if _enclosing_doc_end(c_off) >= 0:
            continue
        if c_line == 1 and c_col == 0 and tok.string.startswith("#!"):
            continue
        if (c_line == 1 or (c_line == 2 and line1_comment_or_blank)) and _CODING_COOKIE_RE.match(lines[c_line - 1]):
            continue
        line_str = lines[c_line - 1]
        k = c_col
        while k > 0 and line_str[k - 1] in (" ", "\t"):
            k -= 1
        start_del = line_starts[c_line] + k
        enc_end = _enclosing_doc_end(start_del)
        if enc_end >= 0:
            start_del = enc_end
        edits.append((start_del, line_starts[tok.end[0]] + tok.end[1], ""))
    return edits


def _compact_gap(prev: tokenize.TokenInfo, tok: tokenize.TokenInfo) -> bool:
    # 点号可能接数字，两个运算符合并可能变成新 token。保留这些边界。
    if tokenize.OP not in (prev.type, tok.type) or "." in (prev.string, tok.string):
        return False
    return prev.type != tok.type or prev.string + tok.string not in tokenize.EXACT_TOKEN_TYPES


def _compress_py_indent(src: str) -> str:
    """无损压缩缩进、括号续行前导空白与分隔符和运算符旁空白（完整保护三引号多行字符串与 Python 3.12+ 多行 f-string，保真行号，#1171 / P2-A）。"""
    lines = src.splitlines(keepends=True)
    if not lines:
        return src
    toks = list(tokenize.generate_tokens(iter(lines).__next__))
    inner_str_lines: set[int] = set()
    fstart = getattr(tokenize, "FSTRING_START", None)
    fend = getattr(tokenize, "FSTRING_END", None)
    fstack: list[int] = []
    # 仅去掉同一行的安全空白。调试 f-string 会输出表达式原文，内部必须原样保留。
    gaps: dict[int, list[tuple[int, int]]] = {}
    for i, tok in enumerate(toks):
        if i and not fstack and _compact_gap(toks[i - 1], tok):
            line, col = tok.start
            prev_line, end = toks[i - 1].end
            if prev_line == line and col > end:
                gaps.setdefault(line, []).append((end, col))
        if tok.type == tokenize.STRING and tok.end[0] > tok.start[0]:
            inner_str_lines.update(range(tok.start[0] + 1, tok.end[0] + 1))
        elif fstart is not None and tok.type == fstart:
            fstack.append(tok.start[0])
        elif fend is not None and tok.type == fend and fstack:
            sl = fstack.pop()
            if tok.end[0] > sl:
                inner_str_lines.update(range(sl + 1, tok.end[0] + 1))
    first_tok_by_line: dict[int, tuple[tokenize.TokenInfo, int, int]] = {}
    depth = 0
    paren = 0
    for tok in toks:
        if tok.type in (tokenize.ENCODING, tokenize.ENDMARKER):
            continue
        ln = tok.start[0]
        if ln not in first_tok_by_line:
            first_tok_by_line[ln] = (tok, depth, paren)
        if tok.type == tokenize.INDENT:
            depth += 1
            first_tok_by_line[ln] = (tok, depth, paren)
        elif tok.type == tokenize.DEDENT:
            depth = max(0, depth - 1)
            if first_tok_by_line[ln][0].type in (tokenize.DEDENT, tokenize.INDENT):
                first_tok_by_line[ln] = (tok, depth, paren)
        elif tok.type == tokenize.OP:
            if tok.string in "([{":
                paren += 1
            elif tok.string in ")]}":
                paren = max(0, paren - 1)
    out: list[str] = []
    for i, ln in enumerate(lines, 1):
        if i in inner_str_lines:
            out.append(ln)
            continue
        for a, b in reversed(gaps.get(i, [])):
            ln = ln[:a] + ln[b:]
        eol = "\r\n" if ln.endswith("\r\n") else ("\n" if ln.endswith("\n") else "")
        body = ln[:-len(eol)] if eol else ln
        stripped = body.lstrip(" \t")
        if not stripped:
            out.append(eol)
            continue
        prev_bslash = (
            i > 1
            and (i - 1) not in inner_str_lines
            and lines[i - 2].rstrip("\r\n").endswith("\\")
            and (first_tok_by_line.get(i - 1) is None or first_tok_by_line[i - 1][0].type != tokenize.COMMENT)
        )
        info = first_tok_by_line.get(i)
        if info is not None and not prev_bslash:
            tok0, d, p = info
            if p > 0:
                out.append(stripped + eol)
                continue
            if tok0.type != tokenize.COMMENT:
                out.append((" " * d) + stripped + eol)
                continue
        out.append(ln)
    return "".join(out)


def _strip_py_source(src: str) -> str:
    """打包期无损剥离 Python 源码中的 `#` 注释、docstring 并压缩冗余缩进（唯一实现，纯标准库 ast + tokenize，#958 / #1171）：
    - 仅剥离 Module/ClassDef/FunctionDef/AsyncFunctionDef 首个独立字符串常量 docstring（含括号包裹与隐式拼接），
      不误伤普通表达式字符串、赋值或 f-string；
    - 类/函数唯一语句、单行 suite（`:` 后）或与同行 `;` / 续行符 `\\` 共行时替换为 `pass`（模块 docstring 后紧跟 `; from __future__`
      时连同分号一并移除），彻底避免 SyntaxError；
    - 仅剔除 `tokenize.COMMENT`，严格保留第 1 行 shebang（`#!`）与第 1–2 行 PEP 263 编码声明注释，且不改动字符串字面量内部空白；
    - 经 tokenize 精确缩进层栈将每级缩进规整为单空格（括号续行去前导空白），完整保护多行字符串与 Python 3.12+ 多行 f-string，
      严格保留等量 `\\n` 换行符：相对剥离注释与 docstring 后的源码，AST 语义与定义/异常行号保持一致（列偏移会随缩进压缩变化）。"""
    tree = ast.parse(src)
    lines = src.splitlines(keepends=True)
    if not lines:
        return src
    line_starts = [0]
    acc = 0
    for ln in lines:
        line_starts.append(acc)
        acc += len(ln)
    tokens = list(tokenize.generate_tokens(iter(lines).__next__))
    edits, doc_ranges = _doc_strip_edits(lines, line_starts, tokens, list(_iter_doc_stmts(tree)))
    edits.extend(_comment_strip_edits(lines, line_starts, tokens, doc_ranges))
    if edits:
        edits.sort(key=lambda x: (x[0], x[1]))
        out: list[str] = []
        pos = 0
        for s_off, e_off, repl in edits:
            if s_off < pos:
                continue
            out.append(src[pos:s_off])
            out.append(repl)
            pos = e_off
        out.append(src[pos:])
        src = "".join(out)
    return _compress_py_indent(src)


def _runtime_globals(scope: symtable.SymbolTable) -> Iterator[str]:
    """由编译器区分全局引用、局部变量和闭包变量，递归覆盖嵌套作用域。"""
    for symbol in scope.get_symbols():
        if symbol.is_global() and symbol.is_referenced():
            yield symbol.get_name()
    for child in scope.get_children():
        yield from _runtime_globals(child)


def _statement_start(node: ast.stmt) -> int:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.decorator_list:
        return node.decorator_list[0].lineno
    return node.lineno


def _blank_runtime_lines(lines: list[str], start: int, end: int) -> None:
    for i in range(start, end):
        lines[i] = "\n" if lines[i].endswith("\n") else ""


def _runtime_bindings(block: list[str]) -> set[str]:
    table = symtable.symtable("".join(block), "labmon_agent.py", "exec")
    return {s.get_name() for s in table.get_symbols() if s.is_assigned() or s.is_imported()}


def _prune_runtime_nodes(lines: list[str], nodes: list[ast.stmt]) -> str:
    """暂存常驻区的顶层语句，按原行号逐轮放回临时入口间接引用的定义。"""
    candidates: dict[int, tuple[set[str], list[str]]] = {}
    for node in nodes:
        start, end = _statement_start(node) - 1, node.end_lineno or node.lineno
        block = lines[start:end]
        candidates[start] = _runtime_bindings(block), block
        _blank_runtime_lines(lines, start, end)

    while True:
        result = "".join(lines)
        refs = set(_runtime_globals(symtable.symtable(result, "_ephemeral_runtime.py", "exec")))
        needed = [start for start, (names, _) in candidates.items() if refs & names]
        if not needed:
            return result
        for start in needed:
            _, block = candidates.pop(start)
            lines[start:start + len(block)] = block


def _runtime_signatures(source: str) -> str:
    """临时命令不用延迟求值的函数注解。保留参数、默认值、装饰器和每一行。"""
    tree = ast.parse(source)
    if not any(isinstance(n, ast.ImportFrom) and n.module == "__future__"
               and any(a.name == "annotations" for a in n.names) for n in tree.body):
        return source
    lines = source.encode().splitlines(keepends=True)
    for node in ast.walk(tree):
        if isinstance(node, ast.arg):
            expr, sep = node.annotation, b":"
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            expr, sep = node.returns, b"->"
        else:
            continue
        if expr and expr.end_lineno == expr.lineno:
            i = expr.lineno - 1
            a = lines[i].rfind(sep, 0, expr.col_offset)
            if a >= 0 and not lines[i][a+len(sep):expr.col_offset].strip():
                lines[i] = lines[i][:a] + b" " * (int(expr.end_col_offset or 0) - a) + lines[i][expr.end_col_offset:]
    return b"".join(lines).decode()


def _prune_log(lines, defs, removed):
    # 日志文件仅常驻入口配置。临时运行时保留 stderr，其他引用仍由符号表核对。
    removed += [defs[n] for n in ("_configure_log_file", "_write_log_file") if n in defs]
    for node in defs["_log"].body:
        if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "_LOG_FILE":
            _blank_runtime_lines(lines, node.lineno - 1, node.end_lineno or node.lineno)


def _prune_overrides(lines, defs, methods):
    # 临时入口只实例化 EphemeralAgent。仅裁掉子类完全接管且没有回调基类的常驻实现。
    overrides = {n.name: n for n in defs["EphemeralAgent"].body if isinstance(n, ast.FunctionDef)}
    for name in ("_worker_running", "_extra_sync_fields", "_on_sync_response", "_on_poll_response"):
        if name in methods and name in overrides and not any(
                isinstance(node, ast.Attribute) and node.attr == name and ast.unparse(node.value) != "self"
                for node in ast.walk(defs["EphemeralAgent"])):
            node = methods[name]
            _blank_runtime_lines(lines, _statement_start(node) - 1, node.end_lineno or node.lineno)


def _bundled_helpers(lines, defs):
    """临时入口与 worker 同包解开。保留原模块查找，只省去单文件运行时的后备锁和替换逻辑。"""
    helpers = {
        "_FileLock": "def _FileLock(path, worker_home=None, *, nonblocking=False): return _load_worker_osutil(worker_home).file_lock(path, nonblocking=nonblocking)",
        "_atomic_replace": "def _atomic_replace(src, dst, worker_home=None): _load_worker_osutil(worker_home).atomic_replace(src, dst)",
    }
    for key, text in helpers.items():
        node = defs[key]
        _blank_runtime_lines(lines, node.lineno - 1, node.end_lineno)
        lines[node.lineno - 1] = text + "\n"


def _ephemeral_runtime_source(source: str) -> str:
    """只保留共享定义、临时生命周期和临时命令。按 AST 范围置空，保留上游行号。"""
    lines = source.splitlines(keepends=True)
    tree = ast.parse(source)
    defs = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    entry = defs["main"]
    if not isinstance(entry, ast.FunctionDef):
        raise ValueError("临时入口无效")

    removed = tree.body[tree.body.index(defs["_validate_host_id"]):tree.body.index(defs["_has_parent_guard_env"])]
    removed += tree.body[tree.body.index(defs["_win_pid_alive_fallback"]):tree.body.index(entry)]
    if "_terminal_usage" in defs:
        removed.append(defs["_terminal_usage"])
    _bundled_helpers(lines, defs)
    _prune_log(lines, defs, removed)
    methods = {n.name: n for n in defs["LabmonAgent"].body if isinstance(n, ast.FunctionDef)}
    _prune_overrides(lines, defs, methods)
    _blank_runtime_lines(lines, methods["_wait_or_stop"].lineno - 1, methods["stop"].lineno - 1)
    # 兼容部署分支仍在 main 内联注册常驻参数的版本。只选取临时入口所需语句。
    for stmt in entry.body:
        if not _ephemeral_statement(stmt):
            _blank_runtime_lines(lines, stmt.lineno - 1, stmt.end_lineno or stmt.lineno)
    result = _prune_runtime_nodes(lines, removed)
    result = _runtime_signatures(result)
    _check_ephemeral_runtime(result)
    return result


def _check_ephemeral_runtime(result: str) -> None:
    names = {n.name for n in ast.walk(ast.parse(result)) if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    required = {"main", "EphemeralAgent", "build_ephemeral_parser", "_slot_compute_state", "_on_eph_sig"}
    resident = {"_AgentSupervisor", "_run_agent_controller", "_install_service", "_UpdateStore",
                "_ControllerProcess", "_ResidentAgent", "_source_request", "_register_resident"}
    if not required <= names or names & resident:
        raise ValueError("临时运行时提取失败")


def _ephemeral_statement(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Assign):
        target = stmt.targets[0]
        return isinstance(target, ast.Name) and target.id in {"ap", "sub", "p_eph", "args", "raw_argv"}
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        return ast.unparse(stmt.value.func) == "build_ephemeral_parser"
    return isinstance(stmt, ast.If) and ast.unparse(stmt.test) == "args.cmd == 'ephemeral'"


def _bundle_probe(source: bytes, osutil: bytes) -> tuple[bytes, bytes]:
    """生成段只存一份。直接解压时从同包导入，正式安装按行还原独立探针。"""
    begin, end = "# 探针共享段开始".encode(), "# 探针共享段结束".encode()
    if begin not in osutil or end not in osutil:
        return source, b""
    left = osutil.index(b"\n", osutil.index(begin)) + 1
    right = osutil.index(end)
    block = osutil[left:right]
    start = source.find(block)
    if start < 0 or not block:
        return source, b""
    outside = source.replace(block, b"", 1).decode()
    refs = _runtime_globals(symtable.symtable(outside, "probe.py", "exec"))
    names = sorted(_runtime_bindings([block.decode()]).intersection(refs))
    stub = ("sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\n"
            "from worker.osutil import " + ", ".join(names) + "\nsys.path.pop(0)\n").encode()
    stub += b"\n" * (block.count(b"\n") - stub.count(b"\n"))
    offsets = (source[:start].count(b"\n"), osutil[:left].count(b"\n"), osutil[:right].count(b"\n"))
    return source.replace(block, stub, 1), b"%d %d %d" % offsets


def worker_zipapp_bytes(*, from_committed: bool = False) -> bytes:
    """将统一 worker 包（labmon_worker.py、worker/**/*.py、probe.py、临时运行时、ka.sh）
    打包为纯标准库零依赖轻量 zipapp（唯一实现，#690 C4 / #739 / #958）。

    - 缺省读取本包当前安装版本（无需目标机或本机有 git）；
    - from_committed=True 时走 committed() / committed_tree() 仅取 DEPLOY_REF 上已提交版本；
    - 两条路径均在打包期对 `.py` 条目统一经 `_strip_py_source` 无损剥离 `#` 注释与 docstring 并严格保真行号，不改动仓库源码；
    - 产物可直接 `python3 <bundle.pyz> ephemeral ...` 或 `python3 <bundle.pyz> worker ...` 运行，
      启动时自动原子解包到容器本地盘 <worker_home>（绝不依赖 Drive FUSE 锁）。"""
    from .worker import pure as _WP

    if from_committed:
        pkg = committed_tree("worker")
        names = ["labmon_worker.py", "probe.py", "labmon_agent.py", "ka.sh"] + pkg
        entries = [(nm, committed(nm).encode("utf-8")) for nm in names]
    else:
        pkg = worker_tree_files()
        names = ["labmon_worker.py", "probe.py", "labmon_agent.py", "ka.sh"] + pkg
        sig = tuple((nm, _WP.file_sig(str(HERE / nm))) for nm in names)
        with _ZIPAPP_LOCK:
            cached = _ZIPAPP_CACHE.get(False)
            if cached is not None and cached[0] == sig:
                return cached[1]
        entries = []
        for nm in names:
            fp = HERE / nm
            if fp.is_file():
                entries.append((nm, fp.read_bytes()))
            elif nm != "ka.sh":
                raise FileNotFoundError(f"缺少打包所需模块：{fp}")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        def _add(arcname: str, data: bytes, mode: int = 0o644) -> None:
            comment = b""
            if arcname == "probe.py":
                data, comment = _bundle_probe(data, dict(entries).get("worker/osutil.py", b""))
            if arcname == "ka.sh":
                # 仅置空脚本开头的六行用法说明，保留解释器、行号和全部正文。
                data = re.sub(rb"\A(#![^\n]*\n)(?:# [^\n]*\n){6}", rb"\1" + b"\n" * 6, data)
            if arcname.endswith(".py"):
                data = _strip_py_source(data.decode("utf-8")).encode("utf-8")
            zi = zipfile.ZipInfo(arcname, date_time=(2026, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.comment = comment
            zi.external_attr = (mode & 0xFFFF) << 16
            zf.writestr(zi, data, compresslevel=9)

        main = _ZIPAPP_MAIN
        if not any(n == "labmon_agent.py" and b"def _install_tree(" in data for n, data in entries):
            # 从旧提交打包时，旧版独立 Agent 没有递归安装器。
            main = main.replace("from _ephemeral_runtime import _install_tree", inspect.getsource(_install_tree))
        _add("__main__.py", main.encode("utf-8"), 0o755)
        for nm, data in entries:
            mode = 0o755 if nm in ("labmon_worker.py", "labmon_agent.py", "ka.sh") else 0o644
            if nm == "labmon_agent.py":
                nm = "_ephemeral_runtime.py"
                data = _ephemeral_runtime_source(data.decode("utf-8")).encode("utf-8")
            _add(nm, data, mode)
    out = buf.getvalue()
    if not from_committed:
        with _ZIPAPP_LOCK:
            _ZIPAPP_CACHE[False] = (sig, out)  # pyright: ignore[reportUnboundVariable]  只有读取本地文件的分支会写缓存，该分支已计算 sig
    return out


def ssh(h: dict, remote: str, stdin: str = "", timeout: float | None = None, *, purpose: L.SshPurpose = "interactive") -> tuple[int, str]:
    """在主机上跑一条命令（stdin 是喂给它的文字），返回 (退出码, 输出)；输出里 stderr 接在 stdout 后面（ssh 连不上的原因也在里面）。"""
    hc = CP.host_caps(h)
    if hc.link != "ssh":
        return 255, f"主机 {h.get('id') or ''} 走 {hc.link} 通道，禁止在看板本机经 ssh() 执行"
    if h.get("ssh"):
        try:
            cmd = L.host_ssh_argv(h) + [remote]
        except ConfigError as e:
            return 255, str(e)
        r = L.ssh_run(cmd, purpose=purpose, input=stdin, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    else:
        r = subprocess.run(["bash", "-c", remote], input=stdin, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    # 两条流都可能在行中间截断，不能拼出一条原本不存在的协议回执。
    sep = "\n" if r.stdout and r.stderr and not r.stdout.endswith("\n") else ""
    return r.returncode, r.stdout + sep + r.stderr


def ssh_via(cands: list[dict], run: Callable[[dict], tuple[int, str]], *, replayable: bool) -> tuple[int, str]:
    """只在传输失败时换代办机。255 也可能是命令执行后断线，写操作只认明确的建连失败。"""
    for i, h in enumerate(cands):
        last = i + 1 == len(cands)
        try:
            rc, out = run(h)
        except L.SshBusyError:
            raise
        except subprocess.TimeoutExpired as exc:
            if last or not replayable or exc.output:
                raise
            continue
        except OSError as exc:
            unreachable = isinstance(exc, ConnectionRefusedError) or exc.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH)
            if last or not (unreachable or replayable and isinstance(exc, (ConnectionError, TimeoutError))):
                raise
            continue
        if last or rc != 255 or out.lstrip().startswith(("{", "[")):
            return rc, out
        if not replayable and not out.startswith(("ssh: connect to host ", "ssh: Could not resolve hostname ",
                                                 "kex_exchange_identification:", "ssh_exchange_identification:",
                                                 "Connection timed out during banner exchange")):
            return rc, out
    raise ConfigError("没有可用的代办主机")


def _timed_ssh(timeout: float | None):
    """适配层显式限定时长，直接调用者沿用原命令签名。"""
    return ssh if timeout is None else partial(ssh, timeout=timeout)


def _ssh_hint(h: dict) -> str:
    """格式化一条主机用于传代码提示的 SSH 目标写法。"""
    s = h.get("ssh")
    if not s:
        return str(h.get("id") or "")
    port = h.get("port", 22)
    return f"{s}（端口 {port}）" if port and int(port) != 22 else str(s)


def _project_init_guard(base: str, name: str | None) -> str:
    """建目录前在同一连接检查个人目录、项目父目录和目标。"""
    from .worker.pure import project_fence_paths
    paths = list(project_fence_paths(base))
    if name:
        paths.append(f"{base}/{name}")
    checks = " && ".join(f"test ! -L {shell_path(path)}" for path in paths)
    return checks + ' || { echo "项目目录不能是符号链接" >&2; exit 2; }; '


def project_init(hid: str, name: str | None, *, who: _Ident | None = None, timeout: float | None = None) -> tuple[int, str]:
    """一条连接：建规范目录（和 projects/<名称>/），更新根目录 README，列出现有的环境、数据集与权重。返回 (退出码, 输出)。
    - 支持共有算力池入口 pool / pool:<id>（按 resolve_pool(..., who=who) 解析，经 via_candidates 优先选池内在线健康机，SSH 255 回退同池下一台）；
    - 独立主机（is_standalone）建立 labmon/.tmp 与 projects/<名称>/{code,queues,runs} 隔离分层并写独立机版 README；
    - 所有账号按 queuectl.project_layout 引导，命中个人前缀时不改共享盘 README.md。"""
    from . import queuectl as QCTL

    if name and (name in (".", "..") or re.search(r"[/\\\x00-\x1f]", name)):
        raise QCTL.QueueError(400, "项目目录名称要是单个目录名")
    if hid == DOMAIN:
        raise ConfigError(f"域 {DOMAIN} 不是一台主机：project init 请写项目所在共享盘上的某台主机")
    want_pool = is_entry(hid)
    pcfg: dict | None = None
    if want_pool:
        pcfg = resolve_pool(hid, who=who)
        if pcfg is None:
            if who is not None and getattr(who, "role", None) != "admin":
                raise ConfigError(f"你没有使用算力池 {hid} 的权限或尚未配置可用算力池")
            raise ConfigError("主机清单（hosts.toml）尚未配置共有型算力池（[pools.<id>]）")
        active = [str(x) for x in (pcfg.get("active_hosts") or [])]
        if not active:
            raise ConfigError(f"算力池「{pcfg['label']}」（{pcfg['host_id']}）目前没有在用主机")
        active_set = set(active)
        cands = [c for c in via_candidates(pcfg["host_id"], pcfg.get("worker_home"), who=who) if str(c["id"]) in active_set]
        if not cands:
            cands = rank_online([host_conf(x) for x in active])
    else:
        h = host_conf(hid)
        if who is not None and is_other_private_host(h, who):
            raise ConfigError(f"主机 {hid} 是他人的个人私有主机，仅归机主本人独占使用")
        pcfg = host_pool(hid)
        cands = [h]

    run = _timed_ssh(timeout)
    res_sp = " ".join(PUBLIC_RES_DIRS)
    res_brace = "{" + ",".join(PUBLIC_RES_DIRS) + "}"
    h0 = cands[0]
    h0_caps = CP.host_caps(h0)
    dirs = QCTL.project_layout(who, pool_cfg=pcfg, host_cfg=h0)

    def with_resources(result: tuple[int, str], public: str, *, shared: bool) -> tuple[int, str]:
        rc, out = result
        if rc:
            return result
        if not public:
            return rc, out + "未配置公共资源根，$LABMON_PUBLIC 和 $LABMON_SHARED 为空。\n"
        location = "与 $LABMON_SHARED 指向同一共享根" if shared else "仅本机可用，独立机无跨机共享盘，$LABMON_SHARED 为空"
        return rc, out + f"脚本用 $LABMON_PUBLIC/{{datasets,weights,envs}}。$LABMON_PUBLIC {location}。\n"

    if not want_pool and h0_caps.home[0] != "shared":
        root = h0["data_root"].rstrip("/")
        base = dirs.base(root)
        public = public_resource_root(h0, home_kind=h0_caps.home[0])
        if h0_caps.link == "agent":
            result = AG.project_init(h0, name, proj_base=base if dirs.prefix else None)
            return with_resources(result, public, shared=False)
        rq = shell_path(root)
        pbq = shell_path(base)
        proj = " ".join(f"{pbq}/{shlex.quote(name)}/{sub}" for sub in ("code", "queues", "runs")) if name else pbq
        done_msg = f"已建 {base}/{name}/（含 code/、queues/、runs/）" if name else f"个人项目目录：{base}/"
        remote = (f"mkdir -p {rq} && cd {rq} && mkdir -p {DEFAULT_WORKER_HOME_DIR} {res_sp} archive .tmp {proj} && "
                  f"cat > README.md.new && mv README.md.new README.md && "
                  f"for d in {res_sp}; do echo \"$d/：$(ls $d | tr '\\n' ' ')\"; done && echo {shlex.quote(done_msg)}")
        if public:
            remote += f' && printf "共用资源位于 %s/{res_brace}\\n" {rq}'
        result = run(h0, _project_init_guard(base, name) + remote, committed("data_root_standalone_readme.md"))
        return with_resources(result, public, shared=False)

    def _run_shared(hc: dict) -> tuple[int, str]:
        root = hc["data_root"].rstrip("/")
        public = public_resource_root(hc)
        pub = shell_path(public)
        proj_base = dirs.base(root)
        target_dir = f"{proj_base}/{name}" if name else proj_base
        QCTL.check_user_root_fence(who, target_dir, pcfg, host_cfg=hc, automatic=True, init_base=not name)
        via_note = f"（本次经 {hc['id']} 执行）" if (want_pool or pcfg) else ""
        tip_prefix = (
            f"共享盘同池各机互通，可通过 {_ssh_hint(hc)} 传代码{via_note}。多文件请打包后通过一条 SSH 连接上传，勿逐文件传输或频繁新建连接。共用资源位于 "
            if (want_pool or pcfg) else "共用资源位于 "
        )
        done_msg = f"已建 {target_dir}/" if name else f"{'个人' if dirs.prefix else ''}项目目录：{target_dir}/"
        remote = f"PUB={pub} && "
        if dirs.prefix:
            remote = _project_init_guard(proj_base, name) + remote + f"mkdir -p {shell_path(target_dir)} && "
        else:
            proj = shell_path(target_dir)
            resources = " ".join(f'"$PUB/{d}"' for d in PUBLIC_RES_DIRS)
            remote += (
                f"cd {shell_path(root)} && mkdir -p archive {proj} {resources} && "
                "cat > README.md.new && mv README.md.new README.md && "
            )
        remote += (
            f'for d in {res_sp}; do if [ -d "$PUB/$d" ]; then echo "$d/：$(ls "$PUB/$d" | tr \'\\n\' \' \')"; fi; done && '
            f"echo {shlex.quote(done_msg)}"
            f' && printf "%s%s/{res_brace}\\n" {shlex.quote(tip_prefix)} "$PUB"'
        )
        result = run(hc, remote) if dirs.prefix else run(hc, remote, committed("data_root_readme.md"))
        return with_resources(result, public, shared=True)

    last_rc, last_out = 255, ""
    for hc in cands:
        rc, out = _run_shared(hc)
        if rc == 255 and len(cands) > 1:
            last_rc, last_out = rc, out
            continue
        return rc, out
    return last_rc, last_out


def override_each(action: str, kind: str, target: str | None, hosts: list[str], until: float | None = None, now: bool = False,
                  at: float | None = None, keep: dict | None = None, once: bool = False, by: str | None = None, expect_by: str | None = None,
                  pool: str | None = None, host_pools: dict[str, str] | None = None, timeout: float | None = None) -> list[dict]:
    """在各主机的 worker 目录写只给这几台的临时指令（overrides.json），worker 下一轮生效。项目级的暂停、优先（所有主机）不经这里，
    记在主机清单（config.set_sched_ovr）。keep：guest 指令给对方留的量（borrow.reserve_for）；once：pause --now 停完就删（暂停由全局的那条挡）。
    by：谁下的（看板账号名，记进那条的 by，#27）；expect_by：worker 在锁里核对那台已有的同目标指令是这个账号下的（或没有），不是就不改、退出码 2
    （普通用户经看板写按主机的暂停时传，判断在 users.need_pause，这里只核快照之后有没有变）。
    pool / host_pools：按算力池入口下发暂停（pause --host pool[:<id>]）时记录来源池 id（#902），供退池或删池后 resume --host pool:<id> 精准收尾。
    返回每台的结果 [{"host", "rc", "out"}]（out 是 worker 打印的“生效中：…”，或 ssh 连不上的原因）。备用的看板服务上不写（#163）。"""
    LS.need("临时指令")
    out = []
    for hid in hosts:
        h = host_conf(hid)
        hp = ((host_pools or {}).get(hid) or pool) if (action == "add" and kind == "pause" and not once) else None
        if LK.link_for(h).kind == "agent":
            out.append(AG.override_one(h, action, kind, target, until=until, now=now, at=at, keep=keep, once=once, by=by, expect_by=expect_by,
                                       **({"pool": hp} if hp else {})))
            continue
        w = f"env {CP.host_env_sh(h)} {shlex.quote(h['python'])} {shell_path(h['worker_home'].rstrip('/') + '/labmon_worker.py')}"
        args = ["override", action, kind] + ([target] if target else [])
        extra = (f" --until {until}" if until else "") + (" --now" if now else "") + (f" --at {at}" if at else "") \
            + (f" --keep {shlex.quote(json.dumps(keep))}" if keep else "") + (" --once" if once else "") \
            + (f" --by {shlex.quote(by)}" if by else "") + (f" --expect-by {shlex.quote(expect_by)}" if expect_by is not None else "") \
            + (f" --pool {shlex.quote(hp)}" if hp else "")
        rc, text = _timed_ssh(timeout)(h, f"{w} {' '.join(shlex.quote(x) for x in args)}{extra} --host {shlex.quote(hid)}")
        out.append({"host": hid, "rc": rc, "out": text})
    return out


def _clear_borrow_cmd(path: str) -> str:
    """在远端用 Python 3.8+ 清掉 overrides.json 里遗留的借用指令（guest、target=borrow 的 deadline），
    与 worker/common.py 共用 overrides.json.lock 互斥锁与原子替换；文件不存在时直接返回 ok 0。"""
    code = (
        "import fcntl, json, os, sys\n"
        "p = sys.argv[1]\n"
        "if not os.path.exists(p):\n"
        "    print('ok 0')\n"
        "    sys.exit(0)\n"
        "with open(p + '.lock', 'w') as lk:\n"
        "    try:\n"
        "        fcntl.flock(lk, fcntl.LOCK_EX)\n"
        "    except OSError:\n"
        "        pass\n"
        "    if not os.path.exists(p):\n"
        "        print('ok 0')\n"
        "        sys.exit(0)\n"
        "    raw = open(p).read().strip()\n"
        "    cur = json.loads(raw) if raw else []\n"
        "    keep = [o for o in cur if not (o.get('kind') == 'guest' or (o.get('kind') == 'deadline' and o.get('target') == 'borrow'))]\n"
        "    n = len(cur) - len(keep)\n"
        "    if n:\n"
        "        tmp = '%s.tmp.%d' % (p, os.getpid())\n"
        "        with open(tmp, 'w') as f:\n"
        "            f.write(json.dumps(keep, ensure_ascii=False))\n"
        "        os.replace(tmp, p)\n"
        "    print('ok %d' % n)\n"
    )
    return f"{shlex.quote(code)} {shlex.quote(path)}"


def _clear_queues_cmd(home: str, hid: str, *, keep_projects: set[str] | None = None,
                      drop_projects: set[str] | None = None, since: float | None = None,
                      rm_sched: bool = True) -> str:
    """在远端用 Python 3.8+ 于共享盘 reg.lock 锁内清理 hosts/<hid>/queues/*.json 遗留登记（#224）：
    - keep_projects 不为 None（普通持有人或未开账号）：删除 project 不在 keep_projects 或损毁的登记；
    - keep_projects 为 None（管理员持有人）：按 drop_projects / since 删除借用方登记，若两者均未提供则清空全部；
    - rm_sched 为真时一并删除 hosts/<hid>/sched.json，防止新拉起 worker 在下一轮采集前读到旧主人的策略。
    输出 qclean=ok:<清理条数>（不含独立纯数字，避免干扰 du 输出解析）。"""
    spec = {
        "home": home.rstrip("/"),
        "hid": str(hid),
        "keep": sorted(keep_projects) if keep_projects is not None else None,
        "drop": sorted(drop_projects) if drop_projects else None,
        "since": float(since) if since is not None else None,
        "rm_sched": bool(rm_sched),
    }
    code = (
        "import fcntl, glob, json, os, sys\n"
        "cfg = json.loads(sys.argv[1])\n"
        "home, hid = cfg['home'], cfg['hid']\n"
        "hd = os.path.join(home, 'hosts', hid)\n"
        "qd = os.path.join(hd, 'queues')\n"
        "n = 0\n"
        "if os.path.isdir(qd):\n"
        "    lk_path = os.path.join(home, 'reg.lock')\n"
        "    os.makedirs(home, exist_ok=True)\n"
        "    with open(lk_path, 'w') as lk:\n"
        "        try:\n"
        "            fcntl.flock(lk, fcntl.LOCK_EX)\n"
        "        except OSError:\n"
        "            pass\n"
        "        keep = set(cfg['keep']) if cfg['keep'] is not None else None\n"
        "        drop = set(cfg['drop']) if cfg['drop'] is not None else None\n"
        "        since = cfg['since']\n"
        "        for f in glob.glob(os.path.join(qd, '*.json')):\n"
        "            rm = False\n"
        "            try:\n"
        "                reg = json.loads(open(f).read())\n"
        "                proj = reg.get('project') if isinstance(reg, dict) else None\n"
        "            except (OSError, ValueError):\n"
        "                proj = None\n"
        "                rm = True\n"
        "            if not rm:\n"
        "                if keep is not None:\n"
        "                    rm = proj not in keep\n"
        "                elif drop is not None or since is not None:\n"
        "                    if drop and proj in drop:\n"
        "                        rm = True\n"
        "                    elif since is not None:\n"
        "                        try:\n"
        "                            rm = os.stat(f).st_mtime >= since - 5\n"
        "                        except OSError:\n"
        "                            rm = False\n"
        "                else:\n"
        "                    rm = True\n"
        "            if rm:\n"
        "                try:\n"
        "                    os.remove(f)\n"
        "                    n += 1\n"
        "                except OSError:\n"
        "                    pass\n"
        "if cfg['rm_sched']:\n"
        "    sp = os.path.join(hd, 'sched.json')\n"
        "    if os.path.exists(sp):\n"
        "        try:\n"
        "            os.remove(sp)\n"
        "        except OSError:\n"
        "            pass\n"
        "print('qclean=ok:%d' % n)\n"
    )
    return f"{shlex.quote(code)} {shlex.quote(json.dumps(spec, ensure_ascii=False))}"


def stop_managed_worker(h: dict, reason: str, *, ssh_fn: _RunSSH | None = None, timeout: float | None = 15) -> tuple[int, str]:
    """停止组员自动接入服务器（member_auto）的 worker，并写入带 auto:<reason> 前缀的 stopped 标记（#224）：
    - 仅停进程、绝不上传或替换 worker 代码；
    - 与管理员手动 labmon worker stop 留下的 manual:<ts> 标记区分开：重新开通账号或切回接入调度后，
      overview.relaunch 会自动识别 auto:* 并恢复拉起，而手动 stop 仍保持不自动拉起；
    - peer worker 仍见 hosts/<id>/stopped 存在，停机期间不会误当在用 peer。"""
    LS.need(f"停用受管 worker（{reason}）")
    hc = host_defaults(dict(h))
    if ssh_fn is None and LK.link_for(hc).kind == "agent":
        return AG.stop_managed_worker(hc, reason)
    hid = str(hc["id"])
    we = CP.host_env_sh(hc)
    w = (f"env {we} " if we else "env ") + f"{shlex.quote(hc['python'])} {shell_path(hc['worker_home'].rstrip('/') + '/labmon_worker.py')}"
    sf = shell_path(f"{hc['worker_home'].rstrip('/')}/hosts/{hid}/stopped")
    hd = shell_path(f"{hc['worker_home'].rstrip('/')}/hosts/{hid}")
    tag = f"auto:{reason}"
    cmd = f"{w} stop --host {shlex.quote(hid)}; rc=$?; mkdir -p {hd} && printf '%s %s\\n' {shlex.quote(tag)} \"$(date '+%F %T')\" > {sf}; exit $rc"
    return ssh(hc, cmd, timeout=timeout) if ssh_fn is None else ssh_fn(hc, cmd)


def _cleanup_candidates(hid: str, *, home: str | None = None, skip: Iterable[str] = (), target: dict | None = None) -> tuple[list[dict], str | None, str | None]:
    """清理共享盘或本机 hosts/<hid>/ 下文件时的代办主机候选与 worker_home 唯一选择逻辑（clear_stopped 与 clear_overrides 共用，#236）：
    - target 给了直接返回该主机；
    - 独立主机只允许自身执行（不跨共享域代办）；
    - 共享盘主机优先目标机自身，再经 config.home_host 依次追加同 worker_home 在用主机（排除 skip）。
    返回 (cands, home, err)；无可用候选或未知目录时 cands 为空且 err 给出原因。"""
    if target is not None:
        h = host_defaults(dict(target))
        return [h], (home or h["worker_home"]), None
    skip_ids = {str(x) for x in skip}
    act = [h for h in active_hosts() if str(h["id"]) not in skip_ids]
    known_h = next((h for h in all_hosts() if str(h["id"]) == str(hid)), None)
    if known_h is None:
        from . import ephemeral as EP
        known_h = EP.active_agent_host(str(hid))
    if known_h and CP.host_caps(known_h).home[0] != "shared":
        me = next((h for h in act if str(h["id"]) == str(hid)), None)
        if me is None and CP.host_caps(known_h).source == "ephemeral" and str(hid) not in skip_ids:
            me = known_h
        wh = home or known_h["worker_home"]
        cands = [me] if me is not None else []
        return cands, wh, (None if cands else f"没有与 {hid} 共用 worker 目录（{wh}）的在用主机")
    if home is None:
        home = known_h["worker_home"] if known_h else None
    if not home:
        return [], None, f"不知道 {hid} 的 worker 目录"
    cands, rest = [], list(act)
    me = next((h for h in rest if str(h["id"]) == str(hid) and home_host(home, [h])), None)
    if me is not None:
        cands.append(me)
        rest.remove(me)
    cands.extend(home_candidates(home, rest))
    if not cands:
        return [], home, f"没有与 {hid} 共用 worker 目录（{home}）的在用主机"
    return cands, home, None


def clear_stopped(hid: str, *, home: str | None = None, skip: Iterable[str] = (), ssh_fn: _RunSSH | None = None, target: dict | None = None,
                  timeout: float | None = 15) -> tuple[bool, str]:
    """清除远端/共享盘上 hosts/<hid>/stopped 停用标记（#236，切换接入调度/恢复拉起时调用）：
    - 绝不推送或替换 worker 代码，仅执行单条轻量 rm -f；
    - 代办候选统一经 _cleanup_candidates 选择（目标主机优先，连不上时共享盘主机回退同 worker_home 在用主机，独立机严格只连自身）；
    - 返回 (是否清理成功, 说明或原因)，不抛错阻塞开启。"""
    LS.need("清除停用标记")
    cands, home, err = _cleanup_candidates(hid, home=home, skip=skip, target=target)
    if err or not home:
        return False, err or f"不知道 {hid} 的 worker 目录"
    sf = shell_path(f"{home.rstrip('/')}/hosts/{hid}/stopped")
    cmd = f"rm -f {sf}"
    last_err = ""
    for cand in cands:
        if ssh_fn is None and LK.link_for(cand).kind == "agent":
            ok, msg = AG.clear_stopped(cand)
            if ok:
                return True, msg
            last_err = msg
            continue
        try:
            rc, out = ssh(cand, cmd, timeout=timeout) if ssh_fn is None else ssh_fn(cand, cmd)
        except (OSError, subprocess.TimeoutExpired) as e:
            last_err = f"{cand['id']}：{e}"
            continue
        if rc == 0:
            return True, f"已清除 {hid} 的停用标记"
        last_err = f"{cand['id']}：{((out or '').strip().splitlines() or [f'退出码 {rc}'])[-1][:120]}"
        if rc != 255:
            return False, last_err
    return False, last_err or "无可达主机"


def clear_overrides(hid: str, *, home: str | None = None, borrow_only: bool = False, skip: Iterable[str] = (),
                    ssh_fn: _RunSSH | None = None, target: dict | None = None, clear_queues: dict | None = None,
                    timeout: float | None = None) -> tuple[bool, str]:
    """清理共享盘上 hosts/<hid>/overrides.json：借用归还连不上目标机时删整份（borrow_only=False）；
    换人或开机接成自用主机时只清遗留借用指令 guest 与 target=borrow 的 deadline（borrow_only=True，保留其它主机级指令）。
    clear_queues 非空时在同一条 ssh 中顺带清理 hosts/<hid>/queues 遗留登记与旧 sched.json（#224，一条连接不加额外 ssh）。
    代办候选统一经 _cleanup_candidates 选择，连不上（rc == 255）顺延试下一台。返回 (是否清理成功, 说明或原因)，不抛错阻塞归还与开机。"""
    LS.need("清理临时指令")
    run = ssh_fn or _timed_ssh(timeout)
    cands, home, err = _cleanup_candidates(hid, home=home, skip=skip, target=target)
    if err or not home:
        return False, err or f"不知道 {hid} 的 worker 目录"
    ovr = f"{home.rstrip('/')}/hosts/{hid}/overrides.json"
    q_extra = ""
    if clear_queues is not None:
        q_extra = _clear_queues_cmd(
            home, hid,
            keep_projects=clear_queues.get("keep_projects"),
            drop_projects=clear_queues.get("drop_projects"),
            since=clear_queues.get("since"),
            rm_sched=clear_queues.get("rm_sched", True),
        )
    last_err = ""
    for c in cands:
        if ssh_fn is None and LK.link_for(c).kind == "agent":
            ok, msg = AG.clear_overrides(c, borrow_only=borrow_only, clear_queues=clear_queues)
            if ok:
                return True, msg
            last_err = msg
            continue
        cmd = f"{shlex.quote(c['python'])} -c {_clear_borrow_cmd(ovr)}" if borrow_only else f"rm -f {shell_path(ovr)}"
        if q_extra:
            cmd = f"{cmd} && {shlex.quote(c['python'])} -c {q_extra}"
        rc, out = run(c, cmd)
        if rc == 0:
            if borrow_only:
                m = re.search(r"ok (\d+)", out or "")
                n = int(m.group(1)) if m else 0
                return True, f"已清 {n} 条遗留借用指令" if n else "无遗留借用指令"
            return True, f"经 {c['id']} 删掉 overrides.json" if str(c["id"]) != str(hid) else "已删 overrides.json"
        last_err = f"{c['id']}：{(out or '').strip() or f'退出码 {rc}'}"
        if rc != 255:
            break
    return False, last_err or "没有可用的代办主机"


CHANGE = ("start", "stop", "add", "rm", "limit")     # 改 worker 的子命令（备用时不做）


def _reset_hist_cmd(home: str, project: str, tag: str | None = None, name: str | None = None, *,
                    all_tags: bool = False, dur: bool = False) -> str:
    """随 SSH 命令带上同一份规则函数，旧 worker 目录也能写新水印。"""
    spec = {"home": home.rstrip("/"), "project": project, "tag": tag, "name": name, "all_tags": all_tags, "dur": dur}
    code = (
        "import fcntl, json, os, re, sys, time\n"
        f"HIST_RESET_KEEP_S = {WP.HIST_RESET_KEEP_S}\n"
        f"{inspect.getsource(WP.base_name)}\n"
        f"{inspect.getsource(WP.hist_reset_rule)}\n"
        f"{inspect.getsource(WP.normalize_hist_resets)}\n"
        "cfg = json.loads(sys.argv[1])\n"
        "home = os.path.expanduser(cfg['home'])\n"
        "os.makedirs(home, exist_ok=True)\n"
        "p = os.path.join(home, 'hist_reset.json')\n"
        "with open(p + '.lock', 'a+') as lk:\n"
        "    fcntl.flock(lk, fcntl.LOCK_EX)\n"
        "    now = round(time.time(), 3)\n"
        "    rule = hist_reset_rule(cfg, now)\n"
        "    if not rule:\n"
        "        sys.exit('水印参数无效')\n"
        "    try:\n"
        "        with open(p, encoding='utf-8') as f:\n"
        "            d = json.load(f)\n"
        "    except (FileNotFoundError, ValueError):\n"
        "        d = {}\n"
        "    rules = d.get('rules') if isinstance(d, dict) else None\n"
        "    out = normalize_hist_resets((rules if isinstance(rules, list) else []) + [rule], now)\n"
        "    tmp = '%s.tmp.%d' % (p, os.getpid())\n"
        "    with open(tmp, 'w', encoding='utf-8') as f:\n"
        "        json.dump({'rules': out}, f, ensure_ascii=False)\n"
        "    os.replace(tmp, p)\n"
        "print(json.dumps(dict(rule, ok=True, count=len(out), all_tags=cfg['all_tags'])))\n"
    )
    return f"{shlex.quote(code)} {shlex.quote(json.dumps(spec, ensure_ascii=False))}"


def reset_hist(hosts: list[dict], project: str, *, tag: str | None = None, name: str | None = None,
               all_tags: bool = False, dur: bool = False, ssh_fn: _RunSSH | None = None, timeout: float | None = None) -> list[dict]:
    """向目标主机所在的 worker_home 原子写入历史重置水印（#300/#784）：
    - 按 config.home_key 分组去重，同一共享盘只写一次；独立主机各自独立写入；
    - 组内优先挑全局快照里在线且 worker 运行中的主机，SSH 不可达（rc == 255）顺延试下一台；
    - 返回每组结果 [{"hosts": [...], "via": str, "home": str, "rc": int, "t": float|None, "name": str|None, "out": str}]。"""
    LS.need("重置历史水印")
    all_tags = bool(all_tags)
    tg = tag.strip() if isinstance(tag, str) and tag.strip() else None
    nm = name.strip() if isinstance(name, str) and name.strip() else None
    if not WP.hist_reset_rule(dict(project=project, tag=tg, name=nm, all_tags=all_tags, dur=dur), 0):
        raise ValueError("reset_hist 的项目、范围或 dur 参数无效")
    run = ssh_fn or _timed_ssh(timeout)
    snap = snapshot()
    groups: dict[tuple, list[dict]] = {}
    for raw in hosts:
        h = host_defaults(dict(raw))
        key = home_key(h)
        groups.setdefault(key, []).append(h)
    results = []
    for _key, cands in groups.items():
        ids = [str(c["id"]) for c in cands]
        ordered = rank_online(cands, snap)
        home = ordered[0]["worker_home"]
        rc, out, via_id, wt, wname = 255, "", str(ordered[0]["id"]), None, None
        for cand in ordered:
            via_id = str(cand["id"])
            if ssh_fn is None and LK.link_for(cand).kind == "agent":
                r = AG.reset_hist(cand, project, tag=tg, name=nm, all_tags=all_tags, dur=dur)
                rc, wt, wname, out = r["rc"], r["t"], r["name"], r["out"]
                if rc == 0 or rc != 255:
                    break
                continue
            cmd = f"{shlex.quote(cand['python'])} -c {_reset_hist_cmd(cand['worker_home'], project, tg, nm, all_tags=all_tags, dur=dur)}"
            rc, out = run(cand, cmd)
            if rc == 0:
                for ln in reversed((out or "").splitlines()):
                    ln = ln.strip()
                    if ln.startswith("{"):
                        try:
                            parsed = json.loads(ln)
                            if isinstance(parsed, dict) and parsed.get("ok"):
                                wt = parsed.get("t")
                                wname = parsed.get("name")
                                break
                        except ValueError:
                            pass
                break
            if rc != 255:
                break
        results.append({"hosts": ids, "via": via_id, "home": home, "rc": rc, "t": wt, "name": wname, "out": out})
    return results


def _check_standalone_root(h: dict, root: str, *, who: _Ident | None = None) -> str | None:
    """看板侧独立主机路径边界前置校验（复用 worker.pure.sensitive_root_reason 与 standalone_root_inside，与 worker/common.py:queue_root_ok 同口径，防旧 worker 绕过）：
    - 始终执行敏感系统目录、根目录、.. 与控制字符校验；
    - 未开 allow_outside_root 时（以及个人共享独立机上的非机主，含被共享管理员，绝不受机主 allow_outside_root 豁免），
      若 data_root 与 root 均为明确路径（或本机无 ssh 可展开）则校验位于合法项目边界内；远端含 ~ 的另由远端 worker 经 realpath 校验。"""
    hcaps = CP.host_caps(h)
    if hcaps.home[0] == "shared":
        return None
    from .worker import pure as _WP
    is_local_stub = hcaps.link == "ssh" and not h.get("ssh")
    if is_local_stub:
        import os as _os
        rt = _os.path.expanduser(root)
    else:
        rt = root
    if bad := _WP.sensitive_root_reason(rt):
        return bad
    from . import queuectl as QCTL
    if QCTL.allow_outside_root(who, h):
        return None
    dr = str(h.get("data_root") or "")
    if not dr:
        return None
    urp = h.get("user_root_prefix")
    if is_local_stub:
        import os as _os
        dr = _os.path.expanduser(dr)
        urp_eff = _os.path.expanduser(str(urp)) if isinstance(urp, str) and urp.strip() else None
    else:
        if dr.startswith("~") or root.startswith("~"):
            return None
        if isinstance(urp, str) and urp.strip().startswith("~"):
            return None
        urp_eff = str(urp).strip() if isinstance(urp, str) and urp.strip() else None
    if not _WP.standalone_root_inside(rt, dr, user_root_prefix=urp_eff):
        return _WP.standalone_root_hint(dr)
    return None


class NoWorkerTarget(ConfigError):
    """找不到可操作登记目录的主机，归档可跳过这个目录。"""


def _worker_targets(sub: str, hid: str, home: str | None, who: _Ident | None, *, clean: bool = False) -> tuple[list[dict], str | None]:
    if sub in CHANGE or clean:
        LS.need(f"worker {sub}")
    if sub == "rm":
        try:
            cands = via_candidates(hid, home, fallback_peers=True, who=who)
        except ConfigError as exc:
            raise NoWorkerTarget(str(exc)) from exc
    else:
        cands = via_candidates(hid, home, who=who) if is_shared_host(hid) else [host_conf(hid)]
    h = cands[0]
    if who is not None and not is_shared_host(hid):
        target_h = next((x for x in all_hosts() if str(x.get("id")) == str(hid)), None) or h
        if is_other_private_host(target_h, who):
            return cands, f"主机 {hid} 是他人的个人私有主机，仅归机主本人独占使用"
    return cands, None


def _install_cmd(python: str, home: str, names: list[str]) -> str:
    code = ("import os, sys\n" + inspect.getsource(_install_tree)
            + "\n_install_tree(sys.argv[1], sys.argv[2], sys.argv[3:])")
    return f'{shlex.quote(python)} -I -c {shlex.quote(code)} "$d" {home} {shlex.join(names)}'


def _worker_cmd(hc: dict, user_fence: str | None = None, user_fence_child: bool = False) -> str:
    we = CP.host_env_sh(hc, user_fence=user_fence, user_fence_child=user_fence_child)
    return (f"env {we} " if we else "env ") + f"{shlex.quote(hc['python'])} {shell_path(hc['worker_home'].rstrip('/') + '/labmon_worker.py')}"


def _registration_result(sub: str, h: dict, hid: str, args: list[str], expect_project: bool, rc: int, out: str) -> tuple[int, str]:
    if sub == "add" and rc and "unrecognized arguments: --no-move" in out:
        return rc, "代办程序不支持安全登记，请管理员升级 worker 后重试"
    if expect_project and rc != 0 and "unrecognized arguments: --expect-project" in out:
        return rc, "这台主机的 worker 还不支持按项目核对登记，请让管理员更新 worker 后再试"
    if sub == "rm" and rc == 0 and len(args) == 2:
        from . import queuectl as QCTL
        QCTL.forget_reg(hid, args[0], args[1], home=h.get("worker_home"),
                        remember_removal=h["id"] == hid and CP.host_caps(h).home[0] == "shared")
    return rc, out


def rm_many(hid: str, queues: list[tuple[str, str]], *, home: str | None, who: _Ident | None, expect_project: str | None) -> list[tuple[int, str]]:
    """同一登记目录的多条 rm 共用一次 SSH，逐条保留 worker 的锁、归属校验和退出码。Agent 仍走原单条接口。"""
    if len(queues) < 2:
        return [run_out("rm", hid, list(q), home=home, who=who, expect_project=expect_project) for q in queues]
    cands, error = _worker_targets("rm", hid, home, who)
    if error:
        return [(2, error)] * len(queues)
    h = cands[0]
    results: list[tuple[int, str]] = []
    if CP.host_caps(h).link == "agent":
        for q in queues:
            try:
                results.append(run_out("rm", hid, list(q), home=home, who=who, expect_project=expect_project))
            except ConfigError as exc:
                results.append((1, str(exc)))
        return results

    # 脚本走标准输入，避免命令行长度上限。随机分隔符避免把路径或报错里的文字认成回执。
    marker = secrets.token_hex(16)
    opts = ["--expect-project", expect_project] if expect_project else []
    rc, out, start = 255, "", 0
    for cand in cands:
        worker = _worker_cmd(cand)
        script = ""
        for root, jobs in queues[len(results):]:
            args = shlex.join(["rm", root, jobs, *opts, "--host", hid])
            script += f'{worker} {args} </dev/null 2>&1\nprintf "\\n{marker} %s\\n" "$?"\n'
        rc, out = ssh(cand, "sh -s", script)
        start = 0
        for match in re.finditer(rf"\n{marker} ([0-9]+)\n", out):
            i = len(results)
            results.append(_registration_result("rm", h, hid, list(queues[i]), bool(expect_project), int(match[1]), out[start:match.start()]))
            start = match.end()
        if len(results) == len(queues) or rc != 255:
            break
    # 断线只由同盘候选机补做未确认的部分。即使 shell 成功退出，缺失回执也不能算移除成功。
    return results + [(rc or 1, out[start:].strip() or "未收到移除登记回执")] * (len(queues) - len(results))


_START_LOCKS_GUARD = threading.Lock()
_START_LOCKS: dict[tuple, threading.Lock] = {}


def _ssh_start(h: dict, hid: str, w: str, run: Callable[[dict, str, str], tuple[int, str]], deploy: object) -> tuple[int, str]:
    """持有当前 worker_home 的锁，直到新进程交接和验收结束。"""
    home = cast(str, h["worker_home"])
    hq = shlex.quote(hid)
    hcaps = CP.host_caps(h)
    sh = f" --shared {shlex.quote(h['shared'][0])}" if h["shared"] and hcaps.disk_scan == "shared" else ""      # 共享盘用量由这台的 worker 统计
    sa = " --standalone" if hcaps.home[0] == "local" else ""
    # 一条连接：把 main 上已提交的 labmon_worker.py、worker/**/*.py 与停启保活的 ka.sh 打成 tar.gz 经标准输入送出，
    # 先在 worker_home 下建临时目录解包（失败则清理退出、不破坏现有文件），再替换 worker/**/*.py、清掉已删模块、替换 ka.sh 与入口脚本，
    # 最后后台拉起（--replace 让旧 worker 退出、由新进程接管任务）。后台那句单独写、不接在 cd 或 && 后面，否则 ssh 会挂到进程结束。
    # deploy="if_missing"（主服务后台自动拉起 member_auto，#224）：远端已有 labmon_worker.py 时绝不覆盖共享盘代码也不 --replace，
    # 仅在首次尚未安装时落地 main 已提交版本，彻底将常规自动拉起与管理员内网代码升级分离。
    # 与 Agent 同步：首次启动也等新 PID，忽略残留 PID。交接时等旧 worker 做完当前轮。
    # 再隔 START_CHECK_S 查 ls，启动即崩或仍是旧进程都带日志末尾返回 3。
    log = shell_path(f"{home.rstrip('/')}/hosts/{hid}/worker.log")
    pidf = shell_path(f"{home.rstrip('/')}/hosts/{hid}/worker.pid")
    old_pid = f'previous=$(cat {pidf} 2>/dev/null); old=$previous; case "$old" in ""|*[!0-9]*) old=;; *) kill -0 "$old" 2>/dev/null || old=;; esac\n'
    check = (
        f'if [ -n "$old" ]; then count={START_WAIT_S}; step=1; '
        f'else count={2 * min(START_WAIT_S, 15)}; step=0.5; fi\n'
        'i=0; while [ "$i" -lt "$count" ]; do '
        f'n=$(cat {pidf} 2>/dev/null); [ -n "$n" ] && [ "$n" != "$previous" ] && break; sleep "$step"; i=$((i+1)); done\n'
        f"sleep {START_CHECK_S}; o=$({w} ls --host {hq}); echo \"$o\"\n"
        f'case "$o" in\n'
        f'  "worker：运行中 PID $old"|"worker：运行中 PID $old"[!0-9]*) '
        f"echo '---- worker.log 末尾'; tail -n 12 {log}; "
        f'echo "---- 旧 worker（PID ${{old}}）{START_WAIT_S} 秒内没交接给新 worker（新 worker 等它做完这一轮退出）"; exit 3;;\n'
        f"  worker：运行中*) ;;\n"
        f"  *) echo '---- worker.log 末尾'; tail -n 12 {log}; exit 3;;\n"
        f"esac"
    )
    hq_home = shell_path(home.rstrip("/"))
    b64, pkg_names = worker_bundle()
    install = _install_cmd(h["python"], hq_home, pkg_names)
    b64_dec = "(base64 -d < /dev/null >/dev/null 2>&1 && base64 -d || base64 -D)"
    if deploy == "if_missing":
        remote = (
            f"mkdir -p {hq_home}\n"
            f"if [ ! -f {hq_home}/labmon_worker.py ]; then\n"
            f"  d=$(mktemp -d {hq_home}/.deploy.XXXXXX) || exit 1\n"
            f'  if ! ({b64_dec} > "$d/.pkg.tgz" && tar -xzf "$d/.pkg.tgz" -C "$d" && {install}); then rm -rf "$d"; exit 1; fi\n'
            f'  rm -rf "$d" 2>/dev/null || :\n'
            f"else\n"
            f"  cat >/dev/null\n"
            f"fi\n"
            f"o=$({w} ls --host {hq} 2>/dev/null)\n"
            f"case \"$o\" in worker：运行中*) echo \"$o\"; exit 0;; esac\n"
            + old_pid +
            f"if {w} run --help 2>&1 | grep -q -- --daemon; then\n"
            f"  {w} run --host {hq} --daemon{sh}{sa}\n"
            f"elif command -v setsid >/dev/null 2>&1; then\n"
            f"  setsid nohup {w} run --host {hq}{sh}{sa} > /dev/null 2>&1 < /dev/null &\n"
            f"else\n"
            f"  nohup {w} run --host {hq}{sh}{sa} > /dev/null 2>&1 < /dev/null &\n"
            f"fi\n" + check
        )
    else:
        remote = (
            f"mkdir -p {hq_home} && d=$(mktemp -d {hq_home}/.deploy.XXXXXX) || exit 1\n"
            f'if ! ({b64_dec} > "$d/.pkg.tgz" && tar -xzf "$d/.pkg.tgz" -C "$d" && {install}); then rm -rf "$d"; exit 1; fi\n'
            f'rm -rf "$d" 2>/dev/null || :\n'
            + old_pid +
            f"{w} run --host {hq} --replace --daemon{sh}{sa}\n" + check
        )
    rc, out = run(h, remote, b64)
    dirty = subprocess.run(["git", "-C", str(HERE), "diff", "--quiet", DEPLOY_REF, "--", "labmon_worker.py", "worker", "ka.sh"]).returncode
    return rc, (f"（工作区的 labmon_worker.py、worker/ 或 ka.sh 与 {DEPLOY_REF} 上的不同，部署的是 {DEPLOY_REF} 上已提交的版本）\n" if dirty and deploy != "if_missing" else "") + out


def run_out(sub: str, hid: str, args: list[str], gpus: str | None = None, home: str | None = None, **opts: str | bool | _Ident | None) -> tuple[int, str]:
    """worker 的部署拉起、停、看状态、登记队列：返回 (退出码, 输出)。add 登记到这台（别的主机上同一条清单的登记搬过来，页面上的「搬到…」就是它）；
    rm 对已归还或 SSH 失联的共享盘主机经共用 worker_home 的在用主机代办（via；home 同 via）；算力池（pool）的 add、rm 都经 via 代办。备用的看板服务上只许看（status、fit），改 worker 的到主那台做（#163）。"""
    who = cast("_Ident | None", opts.pop("who", None))
    run = _timed_ssh(cast("float | None", opts.pop("timeout", None)))
    if sub == "add":
        try:
            queue_stop_path(opts.get("stop"))
        except ValueError as e:
            return 2, str(e)
    cands, error = _worker_targets(sub, hid, home, who, clean=sub == "clean" and bool(opts.get("yes")))
    if error:
        return 2, error
    h = cands[0]
    if (sub == "add" or (sub == "fit" and opts.get("list"))) and not is_shared_host(hid) and args:
        if bad := _check_standalone_root(h, args[0], who=who):
            return 2, bad
    user_fence = cast(str | None, opts.pop("user_fence", None))
    user_fence_child = bool(opts.pop("user_fence_child", False))
    h_caps = CP.host_caps(h)
    if h_caps.link == "agent":
        # 旧 Agent 会丢掉不认识的 opts。把经校验的并发选项直接交给目标 worker 解析。
        if sub == "add":
            args = list(args)
            for key in ("par", "per_host"):
                value = opts.pop(key, None)
                if value is not None:
                    args.extend(["--" + key.replace("_", "-"), str(value)])
            if opts.pop("per_host_ready", False):
                args.append("--per-host-ready")
        rc, out = AG.worker_run_out(h, sub, args, gpus=gpus, user_fence=user_fence, user_fence_child=user_fence_child, **opts)
        if sub == "rm" and rc == 0 and len(args) == 2:
            from . import queuectl as QCTL
            QCTL.forget_reg(hid, args[0], args[1], home=h.get("worker_home"))
        elif sub == "add" and rc == 0 and len(args) == 2 and h_caps.home[0] == "shared":
            from . import queuectl as QCTL
            QCTL.forget_reg(hid, args[0], args[1], home=h.get("worker_home"), peer_only=True)
        return rc, out
    hq = shlex.quote(hid)
    def _wcmd(hc: dict) -> str:
        return _worker_cmd(hc, user_fence if sub in ("add", "fit") else None, user_fence_child)
    if sub == "start":
        key_home = home_key(h)
        with _START_LOCKS_GUARD:
            lock = _START_LOCKS.setdefault(key_home, threading.Lock())
        with lock:
            LS.need("worker start")
            return _ssh_start(h, hid, _wcmd(h), run, opts.get("deploy", True))
    extra = " ".join(shlex.quote(a) for a in args) + (f" --gpus {shlex.quote(gpus)}" if gpus else "")
    extra += " --idle" if opts.pop("idle", False) else ""
    extra += " --per-host-ready" if opts.pop("per_host_ready", False) else ""
    extra += " --no-move" if opts.pop("no_move", False) else ""
    extra += " --list" if opts.pop("list", False) else ""    # fit --list（#35 B）：位置参数是 ROOT JOBS，hosts 是看哪几台
    extra += " --cache" if opts.pop("cache", False) else ""
    extra += " --scratch" if opts.pop("scratch", False) else ""
    extra += " --dry-run" if opts.pop("dry_run", False) else ""
    extra += " --yes" if opts.pop("yes", False) else ""
    extra += "".join(f" --{k.replace('_', '-')} {shlex.quote(str(v))}" for k, v in opts.items() if v)
    rc, out = 255, ""
    for cand in cands:
        if sub == "stop":
            # 经看板执行手动 labmon worker stop：兼容远端未升级的旧版 worker，停完统一写入 manual:<ts>（#236）
            sf = shell_path(f"{cand['worker_home'].rstrip('/')}/hosts/{hid}/stopped")
            hd = shell_path(f"{cand['worker_home'].rstrip('/')}/hosts/{hid}")
            cmd = f"{_wcmd(cand)} stop {extra} --host {hq}; rc=$?; if [ $rc -eq 0 ]; then mkdir -p {hd} && printf 'manual:%s\\n' \"$(date '+%F %T')\" > {sf}; fi; exit $rc"
        else:
            cmd = f"{_wcmd(cand)} {'ls' if sub == 'status' else sub} {extra} --host {hq}"   # 位置参数要在 --host 前
        rc, out = run(cand, cmd)
        if rc != 255:
            break
    rc, out = _registration_result(sub, h, hid, args, bool(opts.get("expect_project")), rc, out)
    if sub == "add" and rc == 0 and len(args) == 2 and h_caps.home[0] == "shared":
        from . import queuectl as QCTL
        QCTL.forget_reg(hid, args[0], args[1], home=h.get("worker_home"), peer_only=True)
    return rc, out
