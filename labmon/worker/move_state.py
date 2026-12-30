"""联合清单移池日志。进程恢复按原认领，重新排队按原登记和任务正文。"""
import json

from . import common as C
from . import ops
from . import pure as P


def move_path(key):
    return ops.move_path(C.HOME, key)


def identity(row, cmd):
    """授权续期或调限不改变原认领身份。登记、执行代次和命令（含行尾规格）共同标识任务。"""
    return P.sync_content_hash([row["joint"], row["generation"], row["project"], row["name"], row["attempt"], cmd.strip()])


def intent(q, name, cmd):
    rec = q.get("_moves", {}).get(name)
    if rec and cmd is not None:
        row = rec["row"]
        if (row["joint"] == q["key"] and row["project"] == q["project"] and row["name"] == name
                and row["generation"] <= q.get("generation", row["generation"]) and rec.get("identity") == identity(row, cmd)):
            return rec


def read_moves(key):
    """恢复进程和更新日志必须用完整记录，不能依赖当前清单正文。"""
    try:
        return P.read_reg(move_path(key))
    except FileNotFoundError:
        return {}
    except (ValueError, TypeError) as exc:
        raise OSError("移池记录不可核实") from exc


def refresh_moves(q, moves=None):
    """待排行只接收仍与正文相符的已提交意图。"""
    if moves is None:
        moves = read_moves(q["key"])
    q.update(_moves=moves, _floors={})
    if moves and q.get("jobs_path"):
        rows = P.parse_jobs(C.read(q["jobs_path"], "", strict=True))
        active = {}
        for name, cmd in rows:
            rec = intent(q, name, cmd)
            if not rec or rec.get("unsent"):
                continue
            active[name] = rec
            if rec["row"]["migration"].get("maintenance"):
                continue
            key = P.base_name(name)
            q["_floors"][key] = max(q["_floors"].get(key, 0), rec["row"]["migration"]["projected_min"])
        q["_moves"] = active
    return moves


def drop_move(q, name, moves=None, *, restore=None):
    """只在清单锁内调用。用量历史独立保存，删除排队意图不撤销已发布的时长证据。"""
    if moves is None:
        moves = read_moves(q["key"])
    if name in moves:
        if restore:
            moves[name] = restore
        else:
            del moves[name]
        C.write(move_path(q["key"]), json.dumps(moves))
        refresh_moves(q, moves)


def move_block(rule, move, project=None):
    """仅限仍启用限长且未豁免的原池；兼容推演侧 (pool_id, move) 双参数调用。"""
    if not move:
        return None
    if isinstance(rule, dict):
        if P.active_limit(rule.get("max_job_min")) and not P.limit_exempt(rule, project):
            if P.excluded_here(rule, P.excluded_pools(move)):
                return "job_too_long"
        return None
    if rule and move.get("from_pool") == rule:
        return "job_too_long"


def stage(rec):
    """调用方持清单锁。只写移池日志，返回被替换的记录供撤回。"""
    row = rec["row"]
    moves = read_moves(row["joint"])
    # 正文被改过的旧行不再参与准入。持有新认领时才可覆盖其旧日志。
    if (old := moves.get(row["name"])) and old["row"]["attempt"] >= row["attempt"]:
        raise OSError("已有移池记录")
    moves[row["name"]] = rec
    C.write(move_path(row["joint"]), json.dumps(moves))
    return old


def move_view(rec, state):
    move = dict(rec["row"]["migration"], state=state)
    if move.get("maintenance"):
        move.pop("projected_min", None)
    return move


def queued_moves(q, left, claimed, overruns):
    """只向同族传播自动移池的时间下界。维护排除只认原行。"""
    moves = {n: move_view(q["_moves"][n], "queued")
             for n, _ in left if n in q.get("_moves", {}) and n not in claimed}
    for n, move in moves.items():
        if not move.get("maintenance"):
            overruns[n] = max(overruns.get(n, 0), move["projected_min"])
    return moves


def maintenance(q, j, debit):
    """清单锁内绑定本次认领。维护只排除原池，不给本行或同族虚构超时证据。"""
    # 同盘 jobmigrate1 消费者直接索引此下界。0 不抬高任何时长，展示时去掉。
    move = dict(maintenance=True, state="stopping", from_pool=j["pool"], attempt=j["attempt"], projected_min=0)
    if prior := intent(q, j["name"], j["cmd"]):
        prev = prior["row"]["migration"]
        move["previous_pools"] = sorted(set(prev.get("previous_pools", ())) | {prev["from_pool"]})
    row = dict(joint=q["key"], host=debit["host"], project=j["project"], name=j["name"], pool=j["pool"],
               generation=j["generation"], attempt=j["attempt"], migration=move)
    return stage(dict(row=row, debit=debit, identity=identity(row, j["cmd"]), pid=j["pid"], since=j.get("since", j["t0"])))
