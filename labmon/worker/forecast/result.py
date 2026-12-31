"""推演：管理单轮求解的预算与结果返回。"""
import time as _time
from ..pure import _fin
from .base import _check_budget, _forecast_start, _forecast_work
from .passes import _ForecastRun, _prefix as _prefix  # noqa: F401


def solve_forecast(fc, marks=None):
    """比较与求解共用一份输入。命中或软节流时没有待发布的新计划。"""
    if marks is None:
        marks = {"passes": 0}
    if fc.reuse:
        if fc.reuse == "soft_throttled":
            marks["soft"] = marks["key"] = fc.key
        _check_budget()
        return {}
    token = None
    if not _fin(_forecast_start.get()):
        token = _forecast_start.set(marks.get("start", _time.monotonic()))
    work = _forecast_work.set(marks)
    try:
        result = _ForecastRun(fc).forecast(fc, marks)
        _check_budget()
        return dict(result, _plan_anchors=fc.next_anchors)
    finally:
        _forecast_work.reset(work)
        if token is not None:
            _forecast_start.reset(token)
