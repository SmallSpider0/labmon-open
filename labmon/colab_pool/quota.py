"""个人 CU 批次、订阅、到期与同步状态。"""
from __future__ import annotations

import calendar
import datetime
import math
import re
import time
from typing import Any, Mapping

from ..ephemeral_fields import EphemeralError, _num


DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
COLAB_SYNC_STALE_S = 1800        # 个人 Colab 同步快照满 30 分钟算过时（colab_sync_stale，#520）
COLAB_LOW_CU = 20.0              # colab_budget：余额低于这么多 CU 算偏低（约 A100 1.5 小时、L4 4 小时，#700）
CU_LOT_TTL_DAYS = 90             # 一批 CU 发放后多久到期（天）：Colab 公开说明是 90 天（以 Colab 页面为准，#700、#742）
CU_LOT_TTL_S = CU_LOT_TTL_DAYS * 86400
SUB_MONTHLY_CU_MAX = 100_000.0   # 月度订阅单期赠额校验上限（#742）
CU_GRANT_TOL = 1.0               # 两次同步之间余额上升超过这么多 CU 才记一批发放（读数两位小数，期间消耗按速率估有误差）
CU_LOTS_MAX = 24                 # 批次账最多留几批（按月发放约两年），多了把最早的两批并成一批


def _fnum(v: object) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) else None


def _norm_ledger(raw: object) -> dict | None:
    """落盘的 CU 批次账（_ledger_apply 写的）读回来时校验：{since, bal, at, lots: [{t, cu, pre}]}，坏了当没开始记账。"""
    if not isinstance(raw, dict) or _fnum(raw.get("since")) is None or _fnum(raw.get("bal")) is None or _fnum(raw.get("at")) is None:
        return None
    lots = []
    for x in raw.get("lots") or []:
        if not isinstance(x, dict) or _fnum(x.get("cu")) is None or x["cu"] <= 0:
            continue
        pre = x.get("pre") is True
        lt = None if pre else _fnum(x.get("t"))
        if not pre and lt is None:
            continue
        item = {"t": lt, "cu": float(x["cu"]), "pre": pre}
        gap = _fnum(x.get("gap"))
        if not pre and gap is not None and gap >= 0:
            item["gap"] = round(gap)
        lots.append(item)
    return {"since": float(raw["since"]), "bal": float(raw["bal"]), "at": float(raw["at"]), "lots": lots[:CU_LOTS_MAX]}


def _take_cu(lots: list[dict], amount: float) -> None:
    """从最早的一批起扣 amount CU（先用最早的一批；记账前那批最早）。原地改。"""
    for x in lots:
        if amount <= 0:
            break
        d = min(x["cu"], amount)
        x["cu"] -= d
        amount -= d


def _ledger_apply(led: dict | None, bal: float, rate: float | None, prev_rate: float | None, t: float) -> dict:
    """按这次同步的余额记 CU 批次账（唯一实现，#700；Colab 没有查批次与到期日的接口，只能从余额变化推）：
    - 还没开始记账：现有余额来源不明，记成一批“记账前余额”（pre，到期日用手填的 expire_at），从此刻起记；
    - 两次同步之间余额上升超过 CU_GRANT_TOL：记一批发放，时刻取两次同步的中点，数额 = 升幅 + 这段时间的消耗
      （两端速率取小的乘时长，消耗先从旧批里扣）；同步间隔很长时发放日与数额都是约数；
    - 其余变化（消耗、到期作废、读数误差）按先用最早的一批扣减，最后把各批之和对齐到这次的余额。"""
    if not led:
        return {"since": t, "bal": bal, "at": t, "lots": [{"t": None, "cu": bal, "pre": True}] if bal > 0 else []}
    lots = [dict(x) for x in led["lots"]]
    burn = min(rate or 0.0, prev_rate or 0.0) * max(0.0, t - led["at"]) / 3600
    rise = bal - led["bal"]
    if rise > CU_GRANT_TOL:
        _take_cu(lots, burn)
        lots.append({"t": round((led["at"] + t) / 2), "cu": rise + burn, "pre": False, "gap": round(max(0.0, t - led["at"]))})
    total = sum(x["cu"] for x in lots)
    if total > bal:
        _take_cu(lots, total - bal)
    elif total < bal:
        if lots:
            lots[-1]["cu"] += bal - total
        else:
            lots.append({"t": round(t), "cu": bal, "pre": False})
    lots = [dict(x, cu=round(x["cu"], 2)) for x in lots if x["cu"] >= 0.005]
    while len(lots) > CU_LOTS_MAX:
        a, b = lots[0], lots[1]
        lots[:2] = [dict(a, cu=round(a["cu"] + b["cu"], 2))]
    return {"since": led["since"], "bal": bal, "at": t, "lots": lots}


def _legacy_colab_lots(d: dict, t: float) -> list[dict]:
    """未配置月度订阅（或订阅超额兜底）时的原 CU 批次账视图（#700）。"""
    led = d.get("ledger")
    if led:
        raw = led["lots"]
    else:
        raw = [{"t": None, "cu": d["balance"], "pre": True}] if d.get("balance") else []
    out = []
    for x in raw:
        exp = (_day_end(d["expire_at"]) if d.get("expire_at") else None) if x["pre"] else x["t"] + CU_LOT_TTL_S
        if exp is not None and exp <= t:
            continue
        out.append({"cu": x["cu"], "exp": exp, "exp_date": time.strftime("%Y-%m-%d", time.localtime(exp)) if exp is not None else None,
                    "pre": x["pre"]})
    return out


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + delta
    return divmod(total, 12)[0], divmod(total, 12)[1] + 1


def _grant_date(day: datetime.date, grant_day: int, offset: int = 0) -> datetime.date:
    y, m = _shift_month(day.year, day.month, offset)
    return datetime.date(y, m, min(grant_day, calendar.monthrange(y, m)[1]))


def _subscription_mode(sub: dict) -> Any:
    return sub.get("expiry_mode", "monthly")


def apply_monthly_reset(ps: dict, previous: float | None, old_rate: float | None, t0: float, t1: float) -> bool:
    """只在发放日及随后三天识别一次异常下降，按余额样本时间判断，允许延迟同步。"""
    sub = ps.get("subscription")
    if previous is None or not isinstance(sub, dict) or _subscription_mode(sub) != "monthly":
        return False
    balance = ps["balance"]
    quota = sub.get("monthly_cu")
    if not isinstance(quota, (int, float)) or quota <= 0:
        return False
    # 两端取高速率，避免停机后速率归零把正常消耗算成清零。
    burn = max(old_rate or 0, ps.get("rate") or 0) * (t1 - t0) / 3600
    if balance > quota or round(previous - balance, 2) <= max(5, quota * 0.1, 3 * burn):
        return False
    day = datetime.date.fromtimestamp(t1)
    grant, _ = _subscription_cycle(day, sub["grant_day"])
    if (day - grant).days > 3 or grant.isoformat() < (sub.get("start_date") or ""):
        return False
    if ps.get("monthly_reset_date") == grant.isoformat():
        return False
    ps["monthly_reset_date"] = grant.isoformat()
    # 以当期发放日重建余额基准，旧批次不再占用超额兜底。
    grant_t = datetime.datetime.combine(grant, datetime.time.min).timestamp()
    ledger = _ledger_apply(None, balance, None, None, t1)
    for lot in ledger["lots"]:
        lot.update(t=grant_t, pre=False)
    ps["ledger"] = ledger
    return True


def _subscription_cycle(day: datetime.date, grant_day: int) -> tuple[datetime.date, datetime.date]:
    """发放日（含短月对齐日）零点进入新一期。下期仍按原配置日算，避免月末逐月提前。"""
    current = _grant_date(day, grant_day)
    if day < current:
        return _grant_date(day, grant_day, -1), current
    return current, _grant_date(day, grant_day, 1)


def colab_lots(d: dict, t: float) -> list[dict]:
    """个人摘要里的 CU 各批（唯一实现，页面、labmon status、告警与续航共用，#700、#742）：
    按 FIFO 先用顺序返回 [{cu, exp, exp_date, pre, (sub?, grant_date?)}]，已过期的不列。
    - 已配置月度订阅（subscription）且 balance > 0：
      1) 以余额采样时刻还原有效订阅批（不早于 start_date）。默认按月重置仅取当期，90d 模式按发放后 90 天计算。
      2) 短间隔（≤ 2 天）且远离发放日的加量包保留原到期日。按月重置先分配订阅额度，其余按从新到旧分配。
      3) 超额部分沿用 ledger / expire_at 兜底，按查询时刻过滤过期批次。
    - 未配置订阅：沿用既有 ledger / expire_at 批次账逻辑。"""
    sub = d.get("subscription")
    if not isinstance(sub, dict) or not sub.get("grant_day") or (_subscription_mode(sub) != "monthly" and not sub.get("monthly_cu")):
        return _legacy_colab_lots(d, t)
    bal = _fnum(d.get("balance"))
    if bal is None or bal < 0.005:
        return []
    grant_day = int(sub["grant_day"])
    raw_mcu = _fnum(sub.get("monthly_cu"))
    monthly_cu = float(raw_mcu) if (raw_mcu is not None and raw_mcu > 0) else None
    start_s = sub.get("start_date")
    start_d = None
    if isinstance(start_s, str) and start_s:
        try:
            start_d = datetime.date.fromisoformat(start_s)
        except ValueError:
            start_d = None
    monthly = _subscription_mode(sub) == "monthly"
    upd = _fnum(d.get("updated"))
    led = d.get("ledger")
    if monthly:
        # 单独上报速率也会推进 updated，不能给尚未同步的旧余额续期。
        upd = _fnum(d.get("balance_updated")) or (_fnum(led.get("at")) if isinstance(led, dict) else None) or upd
    ref_t = min(upd, t) if (upd is not None and upd > 0) else t
    ref_today = datetime.datetime.fromtimestamp(ref_t).date()
    sources: list[tuple[float, float, dict]] = []
    if monthly:
        periods = [_subscription_cycle(ref_today, grant_day)]
    else:
        # 90 天内最多有四期同时有效。
        grants = (_grant_date(ref_today, grant_day, -back) for back in range(5))
        periods = [(g, g + datetime.timedelta(days=CU_LOT_TTL_DAYS)) for g in grants]
    for gdate, exp_date in periods:
        if gdate > ref_today or (start_d is not None and gdate < start_d):
            continue
        if monthly:
            exp = datetime.datetime.combine(exp_date, datetime.time.min).timestamp()
        else:
            exp = _day_end(exp_date.isoformat())
        if exp is None or exp <= ref_t:
            continue
        g_ts = datetime.datetime(gdate.year, gdate.month, gdate.day).timestamp()
        lot_tpl: dict[str, Any] = {
            "exp": exp,
            "exp_date": exp_date.isoformat(),
            "grant_date": gdate.isoformat(),
            "pre": False,
            "sub": True,
        }
        if monthly:
            lot_tpl["expiry_mode"] = "monthly"
        sources.append((g_ts, bal if (monthly and monthly_cu is None) else float(monthly_cu or 0.0), lot_tpl))
    # 合并 ledger 中短间隔观测到且远离订阅发放日（> 2 天）的明确额外买包批次
    used_topup_ts: set[float] = set()
    if isinstance(led, dict) and isinstance(led.get("lots"), list) and (
        not monthly or (monthly_cu is not None and bal > monthly_cu) or not sources
    ):
        for x in led["lots"]:
            if not isinstance(x, dict) or x.get("pre"):
                continue
            lt = _fnum(x.get("t"))
            cu = _fnum(x.get("cu"))
            gap = _fnum(x.get("gap"))
            if lt is None or cu is None or cu < 0.005 or gap is None or gap > 2 * 86400:
                continue
            exp = lt + CU_LOT_TTL_S
            if exp <= ref_t or lt > ref_t + 60:
                continue
            lot_d = datetime.datetime.fromtimestamp(lt).date()
            if all(abs((lot_d - gd).days) > 2 for gd in _subscription_cycle(lot_d, grant_day)):
                used_topup_ts.add(lt)
                sources.append((lt, cu, {
                    "exp": exp,
                    "exp_date": time.strftime("%Y-%m-%d", time.localtime(exp)),
                    "pre": False,
                }))
    sources.sort(key=lambda item: (monthly and bool(item[2].get("sub")), item[0]), reverse=True)
    rem = round(bal, 2)
    alloc_lots: list[dict] = []
    for _sort_ts, cap, tpl in sources:
        if rem < 0.005:
            break
        take = round(min(rem, cap), 2)
        if take < 0.005:
            continue
        alloc_lots.append(dict(tpl, cu=take))
        rem = round(rem - take, 2)
    alloc_lots.reverse()
    merged = alloc_lots
    if rem >= 0.005:
        # 余额超出有效订阅与已识别买包总额（如早于首期 start_date 或长间隔未同步期间另买加量包）：退回 ledger / expire_at 兜底不丢数额
        extra: list[dict] = []
        need = rem
        for x in _legacy_colab_lots(d, ref_t):
            if need < 0.005:
                break
            if not x["pre"] and x["exp"] is not None and (x["exp"] - CU_LOT_TTL_S) in used_topup_ts:
                continue
            take = round(min(need, float(x["cu"])), 2)
            if take < 0.005:
                continue
            extra.append(dict(x, cu=take))
            need = round(need - take, 2)
        if need >= 0.005:
            exp_s = d.get("expire_at")
            exp = _day_end(exp_s) if exp_s else None
            if exp is not None and exp <= ref_t:
                exp, exp_s = None, None
            extra.append({"cu": need, "exp": exp, "exp_date": exp_s if exp is not None else None, "pre": True})
        merged = extra + alloc_lots
    # 按查询时刻 t 滤掉 ref_t 到 t 之间已到期的批次；无到期日的兜底批置前，其余按到期时刻升序（FIFO）
    live = [x for x in merged if x["exp"] is None or x["exp"] > t]
    return sorted(live, key=lambda x: (0, 0.0) if x["exp"] is None else (1, x["exp"]))


def _norm_date_str(raw: object, field: str) -> str | None:
    """严格校验可选 YYYY-MM-DD 日期字符串（None 或空串返回 None）。"""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise EphemeralError(400, f"{field} 须为 YYYY-MM-DD 日期字符串")
    s = raw.strip()
    if not s:
        return None
    if not DATE_RE.fullmatch(s):
        raise EphemeralError(400, f"{field} 日期格式须为 YYYY-MM-DD")
    try:
        datetime.date.fromisoformat(s)
    except ValueError as e:
        raise EphemeralError(400, f"{field} 不是有效日期：{s}") from e
    return s


def _norm_subscription(raw: object, *, compact: bool = False) -> dict | None:
    """校验订阅。紧凑格式仅在原字段缺失时省略模式，避免部分更新覆盖已有模式；按月重置允许不填 monthly_cu。"""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise EphemeralError(400, "subscription 须为对象或 null")
    mode = _subscription_mode(raw)
    if mode not in ("90d", "monthly"):
        raise EphemeralError(400, "subscription.expiry_mode 须为 90d 或 monthly")
    gd = raw.get("grant_day")
    if isinstance(gd, bool) or not isinstance(gd, int) or gd < 1 or gd > 31:
        raise EphemeralError(400, "subscription.grant_day 须为 1–31 的整数")
    raw_mcu = raw.get("monthly_cu")
    if raw_mcu is None and mode == "monthly":
        mcu = None
    else:
        mcu = _num(raw_mcu, "subscription.monthly_cu", lo=0.0, hi=SUB_MONTHLY_CU_MAX, allow_none=False)
        if mcu is None or mcu <= 0:
            raise EphemeralError(400, "subscription.monthly_cu 须大于 0")
    sd = _norm_date_str(raw.get("start_date"), "subscription.start_date")
    result: dict[str, Any] = {"grant_day": gd, "monthly_cu": round(mcu, 2) if mcu is not None else None, "start_date": sd}
    if not compact or "expiry_mode" in raw:
        result["expiry_mode"] = mode
    return result


def _norm_expire_at(raw: object) -> str | None:
    """规范化用户填写的到期日/刷新日：接受 None、空串、YYYY-MM-DD 或 Unix 时间戳，统一存为 YYYY-MM-DD。"""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise EphemeralError(400, "expire_at 须为 YYYY-MM-DD 日期字符串或时间戳")
    if isinstance(raw, (int, float)):
        x = float(raw)
        if not math.isfinite(x) or x <= 0 or x >= 4102444800:
            raise EphemeralError(400, "expire_at 时间戳超出有效范围")
        return time.strftime("%Y-%m-%d", time.localtime(x))
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        if not DATE_RE.fullmatch(s):
            raise EphemeralError(400, "expire_at 日期格式须为 YYYY-MM-DD")
        try:
            datetime.date.fromisoformat(s)
        except ValueError as e:
            raise EphemeralError(400, f"expire_at 不是有效日期：{s}") from e
        return s
    raise EphemeralError(400, "expire_at 须为 YYYY-MM-DD 日期字符串或时间戳")


def colab_sync_stale(d: dict, live_n: int, t: float) -> dict | None:
    """个人 Colab 同步快照过时判定（唯一实现，#520、#676；页面 common.js colabSyncStale 只读这里算出的 sync_stale 拼文案）：
    只在快照记着非零速率或活跃数时判（已归零的静止快照不标过时）：
    - 条件 A（释机后未同步，reason="ended"）：本人在线 Colab 实例数为 0，且本人 Colab 实例最大结束时刻晚于上次同步；
    - 条件 B（时间兜底，reason="age"）：距上次同步已满 COLAB_SYNC_STALE_S。
    返回 {reason, age_s} 或 None。"""
    upd = d.get("updated")
    if upd is None or upd <= 0:
        return None
    if not ((d.get("rate") or 0) > 0 or (d.get("active") or 0) > 0):
        return None
    age = max(0.0, t - upd)
    if live_n == 0 and (d.get("last_ended_at") or 0) > upd:
        reason = "ended"
    elif age >= COLAB_SYNC_STALE_S:
        reason = "age"
    else:
        return None
    return {"reason": reason, "age_s": round(age)}


def colab_lot_view(d: dict, t: float) -> tuple[list[dict], dict | None, bool]:
    """个人与池视图共用批次、最近到期批次及记账前余额门控。"""
    lots = colab_lots(d, t)
    next_lot = next((x for x in lots if x["exp"] is not None), None)
    return lots, next_lot, any(x["pre"] for x in lots) or (not lots and not d.get("subscription"))


def colab_effective_expire_at(next_lot: Mapping | None, raw_expire_at: str | None, pre_open: bool) -> str | None:
    """优先展示最近批次，仅记账前余额仍有效时沿用手填日期。"""
    if next_lot and next_lot.get("exp_date"):
        return next_lot["exp_date"]
    return raw_expire_at if pre_open else None


def _day_end(date_s: str | None) -> float | None:
    """YYYY-MM-DD 当天本地 23:59:59 的时刻（到期日当天还能用，与页面 colabExpireInfo 同口径）。"""
    try:
        d = datetime.datetime.strptime(str(date_s), "%Y-%m-%d")
    except ValueError:
        return None
    return d.replace(hour=23, minute=59, second=59).timestamp()


def _burn_until(lots: list[dict], rate: float | None, upd: float | None) -> tuple[float | None, float]:
    """按当前速率从同步时刻起逐批用（先用最早的一批），到期还没用完的那部分作废（#700）：返回 (用完的时刻, 作废的 CU)；没在计费为 (None, 0)。
    lots 要是同步那一刻的各批（colab_lots(d, upd)）：同步后才到期的那批在到期前照样撑着，不能先按此刻滤掉再从同步时刻算。"""
    if not rate or not upd:
        return None, 0.0
    cur, waste = upd, 0.0
    for x in lots:
        end = cur + x["cu"] / rate * 3600
        if x["exp"] is not None and end > x["exp"]:
            waste += (end - max(cur, x["exp"])) / 3600 * rate if cur < x["exp"] else x["cu"]
            end = max(cur, x["exp"])
        cur = end
    return cur, round(waste, 1)


def _valid_cu_rate(val: object) -> float | None:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    x = float(val)
    return x if math.isfinite(x) and x >= 0.0 else None
