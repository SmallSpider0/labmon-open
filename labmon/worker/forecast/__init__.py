"""推演公共入口与补丁转发。"""
import bisect  # noqa: F401
from collections import Counter  # noqa: F401
from contextvars import ContextVar  # noqa: F401
from copy import copy  # noqa: F401
from dataclasses import InitVar, dataclass, field as dc_field  # noqa: F401
from typing import Any, Callable, Optional  # noqa: F401
import json  # noqa: F401
import math  # noqa: F401
import re  # noqa: F401
import time as _time  # noqa: F401
from .. import common as _C, crash as _CR, deps as _DP, keepalive as _K, measure as _M, plan_view as _PV, pure as _P, queue as _Q, sched as _S  # noqa: F401
from ..plan_view import backlog_group  # noqa: F401
from ..pure import _fin, _norm_cr_spec, _rel_t1  # noqa: F401
from .base import FLUID_ENABLED, RESERVE_REUSE, SIM_ADMIT_SIMPLIFICATIONS, _ForecastTimeout, _SIM_EPHEMERAL_KEYS, _apply_sim_gates, _forecast_start, card_cap_allowed, spec_key, uwin_stale_card_cap  # noqa: F401
from .engine import _SimRunner, simulate  # noqa: F401
from .input import ForecastInput, build_forecast_input  # noqa: F401
from .pool import _BacklogRunner, backlog_next, backlog_sched, lane_end, comp_fc, pool_cands  # noqa: F401
from .pool.peer import _PRIV_NOFOLD, _PRIV_SYN_RE  # noqa: F401
from .rate import _cut_bar_retry, _ps_dur_info, _ps_factor, _ps_util_factor, _resolve_model_dur, dur_on  # noqa: F401
from .result import _ForecastRun, solve_forecast  # noqa: F401
from .room import _RoomHost, _UNSET, host_can_hold, host_ready_wait, room_run_snap  # noqa: F401
from .runtime import ForecastRuntime, ForecastMixin, status_plan  # noqa: F401
from .snapshot import ROOM_JOB, _apply_ext_reg, _build_ext_reg, room_key, shared_room, sim_snapshot  # noqa: F401
from .wake import FORECAST_WAKE_INDEX  # noqa: F401
from .frontier import FORECAST_FRONTIER  # noqa: F401
