"""labmon worker 包：服务器端统一的队列执行器，只用 Python 3.8 标准库，不 import labmon 其余模块。

对外统一导出全部公共函数、常量与类；对本包模块对象写入属性（如测试替换 time、PROC、host_info 等）时
由 _Facade 同步转发到归属子模块，确保各子模块看到的始终是同一份值。
"""
import sys
import types

from . import pure
from . import osutil
from . import ops
from . import common
from . import queue
from . import disk
from . import measure
from . import keepalive
from . import deps
from . import sched
from . import forecast
# fit 与 migrate 仍按旧名导入，绑定同一对象，避免再次执行模块。
sys.modules[__name__ + ".forecast_room"] = forecast.room
from . import core
from . import fit
from . import cli


def _exports(mod, omit, extra=""):
    """只取本模块定义的公开函数、类和常量，跨模块别名显式列出。"""
    names = {k for k, v in vars(mod).items() if not k.startswith("_")
             and (k.isupper() or getattr(v, "__module__", None) == mod.__name__)}
    return sorted((names - set(omit.split())).union(extra.split()))


_EXPORTS = (
    (pure, _exports(pure, """
        ACCEL_ENV_KEYS CONC_MAX CPU_CODES DUR_MARGIN FAIR_SCOPE_CAP HIST_N HIST_RESET_KEEP_S
        JOB_GUARD_CAP JOB_LIMIT_CAP JOINT_CAP RAM_CODES ROOM_JOB SCRATCH_CAP TMP_STOP_GB UNVERIFIED_VRAM
        card_share fits_before hist_keys list_par normalize_hist_resets parse_jobs ran_ok""")),
    (osutil, _exports(osutil, "")),
    (ops, _exports(ops, "")),
    (common, _exports(common, """
        DEPS_BOARD_STALE_S DEP_STALE_S GIB GROUP_RE HOLD_RE IDLE_REG_S NAME_RE OVER_FRAC OVER_MIN_S
        PAR_MAX PAR_RE PER_HOST_CAP POOL SKIP SKEW_MIN_SAMPLES""", "normalize_hist_resets")),
    (queue, _exports(queue, "", "body hints parse_jobs")),
    (disk, _exports(disk, "")),
    (measure, _exports(measure, "ram_shrink_gate_step")),
    (keepalive, _exports(keepalive, "")),
    (deps, _exports(deps, "")),
    (sched, _exports(sched, "", "_place card_share fits_before ram_shrink_gate_step ran_ok")),
    (forecast, ['FLUID_ENABLED', 'ForecastMixin', 'RESERVE_REUSE', 'ROOM_JOB', 'SIM_ADMIT_SIMPLIFICATIONS', '_RoomHost', '_apply_ext_reg', '_apply_sim_gates', '_build_ext_reg', '_cut_bar_retry', '_ps_dur_info', '_ps_factor', '_ps_util_factor', '_resolve_model_dur', 'backlog_group', 'backlog_next', 'backlog_sched', 'card_cap_allowed', 'comp_fc', 'dur_on', 'host_can_hold', 'host_ready_wait', 'pool_cands', 'room_key', 'room_run_snap', 'shared_room', 'sim_snapshot', 'simulate', 'spec_key', 'uwin_stale_card_cap']),
    (core, ['Worker']),
    (fit, ['FitHost', 'fit', 'fit_deps', 'fit_eta', 'fit_list', 'fit_snapshot', 'fit_status', 'known_lists', 'list_row']),
    (cli, ['clean_local', 'format_status', 'main', 'slot_main']),
)

class _Facade(types.ModuleType):
    """将包级属性覆盖/恢复同步到归属子模块（支持测试打桩与 Clock 注入）。"""

    def __setattr__(self, name, value):
        for owner in self.__dict__.get("_OWNER", {}).get(name, ()):
            setattr(owner, name, value)
        super().__setattr__(name, value)

    def __delattr__(self, name):
        for owner in self.__dict__.get("_OWNER", {}).get(name, ()):
            if hasattr(owner, name):
                delattr(owner, name)
        super().__delattr__(name)


# 推演各层用显式导入。通过旧入口替换时钟、开关或函数时，同步所有引用该名字的层。
_forecast_parts = tuple(mod for name, mod in sys.modules.copy().items()
                        if name.startswith(forecast.__name__ + "."))
# 兼容历史测试对私有辅助函数和常量的补丁，不对外导出求解器实现。
for _part in _forecast_parts:
    for _name, _value in vars(_part).items():
        if _name.isupper() or (_name.startswith("_") and getattr(_value, "__module__", None) == _part.__name__):
            vars(forecast).setdefault(_name, _value)
_OWNER = {"time": (common,)}
__all__ = []
time = common.time

for _mod, _names in _EXPORTS:
    for _name in _names:
        _OWNER[_name] = (_mod,)
        globals()[_name] = getattr(_mod, _name)
        __all__.append(_name)


for _name in ("FORECAST_FRONTIER", "FORECAST_WAKE_INDEX", "FORECAST_PROCESS"):
    _OWNER[_name] = (forecast,)
    globals()[_name] = getattr(forecast, _name)
forecast._OWNER = {name: tuple(part for part in _forecast_parts if name in vars(part))
                   for name in vars(forecast) if not name.startswith("__")}
forecast.__class__ = _Facade
sys.modules[__name__].__class__ = _Facade
