"""CLI、SSH 和 Agent 共用的写操作回执校验。"""
from __future__ import annotations

import math

from .worker import osutil as WOS
from .worker import pure as WP


def unique_reply_fields(pairs: list[tuple[str, object]]) -> dict:
    """写操作回执出现同名字段时，禁止用最后一个值覆盖前面的执行证据。"""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("回执字段重复")
    return result


def _valid_retry_identity(spec: dict, data: dict, names: set[str], http: bool) -> bool:
    """文件清单核对目录、代次和原标记。旧看板和原生池都不返回文件代次。"""
    file_fields = {"retry_seq", "state_id", "initial_ids", "state_dir", "previous_mtimes"}
    if "retried_attempts" in data:
        attempts = data["retried_attempts"]
        if (not http or data.get("backend") != "colab_pool" or file_fields.intersection(data)
                or not isinstance(attempts, dict) or attempts.keys() != names):
            return False
        for item in attempts.values():
            if not isinstance(item, dict) or "attempt_id" not in item or "end_ts" not in item:
                return False
            attempt, end = item["attempt_id"], item["end_ts"]
            if attempt is not None and (not isinstance(attempt, str) or not attempt.strip()):
                return False
            if end is not None and type(end) is not int and not (type(end) is float and math.isfinite(end)):
                return False
        return True
    if not file_fields.intersection(data):
        return http or not names
    state, seq, initial = data.get("state_id"), data.get("retry_seq"), data.get("initial_ids", {})
    if (not names or data.get("backend") == "colab_pool" or not WOS.valid_state_id(state) or type(seq) is not int or seq <= 0
            or not isinstance(initial, dict) or not initial.keys() <= names
            or not all(WOS.valid_state_id(value, directory=state) for value in initial.values())):
        return False
    directory, times = data.get("state_dir"), data.get("previous_mtimes")
    return (isinstance(directory, str) and bool(directory.strip()) and isinstance(times, dict)
            and times.keys() <= names and (not spec.get("all_failed") or times.keys() == names)
            and all(type(t) is float and math.isfinite(t) for t in times.values()))


def valid_retry_success(spec: dict, data: dict, *, http: bool = False) -> bool:
    """SSH、Agent 和 CLI 共同核对提交结果与原请求。"""
    code = data.get("code")
    if (data.get("ok") is not True or data.get("error") not in (None, "") or data.get("maybe") or data.get("standby")
            or (code is not None and (type(code) is not int or code != 200)) or "need_bundle" in data):
        return False
    if http and (not isinstance(data.get("out"), str) or not data["out"].strip()):
        return False
    names, forced = data.get("retried"), data.get("forced", [])
    if not isinstance(names, list) or not all(isinstance(n, str) and n and n not in (".", "..") and not WP.NAME_RE.search(n) for n in names):
        return False
    targets = set(names)
    return (len(targets) == len(names)
            and (bool(spec.get("all_failed")) or targets == {n.strip() for n in spec.get("names") or []})
            and ("all_failed" not in data or data["all_failed"] is bool(spec.get("all_failed")))
            and isinstance(forced, list) and (not forced or bool(spec.get("force")))
            and all(isinstance(f, dict) and f.get("name") in names for f in forced)
            and _valid_retry_identity(spec, data, targets, http))


RETRY_UNCERTAIN = "重跑回执不完整或矛盾，操作可能已生效，请先核对清单"
