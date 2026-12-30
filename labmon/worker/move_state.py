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
            key = P.base_name(name)
            q["_floors"][key] = max(q["_floors"].get(key, 0), rec["row"]["migration"]["projected_min"])
        q["_moves"] = active
    return moves


def drop_move(q, name, moves=None):
    """只在清单锁内调用。用量历史独立保存，删除排队意图不撤销已发布的时长证据。"""
    if moves is None:
        moves = read_moves(q["key"])
    if name in moves:
        del moves[name]
        C.write(move_path(q["key"]), json.dumps(moves))
        refresh_moves(q, moves)


def move_block(pool, move):
    """原池排除不受限时放宽、解除或其他池暂时不可用影响。"""
    if pool and move and move.get("from_pool") == pool:
        return "job_too_long"
