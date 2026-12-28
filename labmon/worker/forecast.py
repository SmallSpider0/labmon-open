"""推演公共入口。各层显式导出，保留原有调用与测试注入路径。"""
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
from . import common as _C  # noqa: F401
from . import crash as _CR  # noqa: F401
from . import keepalive as _K  # noqa: F401
from . import measure as _M  # noqa: F401
from . import pure as _P  # noqa: F401
from . import plan_view as _PV  # noqa: F401
from .plan_view import backlog_group  # noqa: F401
from .pure import _fin, _norm_cr_spec, _rel_t1  # noqa: F401
from . import queue as _Q  # noqa: F401
from . import deps as _DP  # noqa: F401
from . import sched as _S  # noqa: F401

from .forecast_base import (  # noqa: F401
    RESERVE_REUSE, FLUID_ENABLED, SIM_ADMIT_SIMPLIFICATIONS, _SIM_EPHEMERAL_KEYS, _forecast_start,
    _ForecastTimeout, _check_budget, STICKY_NEAR_S, STICKY_FAR_S, ETA_PLAN_STEP_S, RUN_TOT_PLAN_STEP_M,
    RAM_PLAN_STEP_GB, SCRATCH_PLAN_STEP_GB, CPU_PLAN_STEP, VRAM_PLAN_STEP_MB, HIST_SHARE_PLAN_STEP_H, _deadband_item, _plan_sample,
    _future_jobs, _prev_place, _near_place, _sticky_release, _init_ufull, _dyn_wpar_allowed, _util_gate_mode,
    _iint, _call_durk, _cap_sub, uwin_stale_card_cap, _init_card_cap, _eff_card_cap, card_cap_allowed,
    _refresh_parallel, _apply_sim_gates, _priv_lanes,
)
from .forecast_rate import (  # noqa: F401
    _prefer_cards, _fluid_dep_targets, _fluid_job_ok, _fluid_dk_sig, _fluid_spec_id, _cut_bar_retry,
    _fluid_probe_host, _fluid_slot_ready, _fluid_probe_host_domains, _fluid_agg_add, _fluid_agg_flush,
    _fluid_attach_ps, _fluid_cacc_rows, _resolve_model_dur_info, _resolve_model_dur, _exclude_cards, _ps_init_live,
    _ps_needs_clock, _ps_launch_hook, _ps_apply_t1, _cr_wire, _cr_at, _cr_sig, _cr_coarse, _ps_dur_info,
    _ps_dur_cached, _ps_base_dur, _ps_job_meta, _ps_util_factor, _ps_factor, _ps_init_job, _ps_recalc,
    _ps_would_exceed, _dur_cut_on, dur_on, _ps_k_of, _ps_cr_of, _make_pk_durk,
)
from .forecast_room import (  # noqa: F401
    _live_runs, sim_snapshot, _norm_ext_reg, _build_ext_reg, _apply_ext_reg, _hi_ext_reg, ROOM_JOB, _priv_ri,
    shared_room, _room_count, room_key, _RoomHost, _UNSET, host_can_hold, room_run_snap, host_ready_wait,
)
from .forecast_engine import (  # noqa: F401
    _stuck_reason, _sim_dead_deps, _resume_at, _SimRunner, simulate,
)
from .forecast_pool import (  # noqa: F401
    _PRIV_NOFOLD, _pack_priv, _unpack_priv, _PRIV_SYN_RE, _apply_priv_out, SPEC_ID, spec_key, _BacklogRunner,
    backlog_sched, backlog_next, lane_end, pool_cands, comp_fc,
)
from .forecast_input import (  # noqa: F401
    FORECAST_SOFT_MIN_S, _capacity_key, _deadband_map, _eta_plan_key, _durs_plan_key, _hist_share_plan_key,
    _shared_changes, _pool_reservations, _room_events, _share_members, _shared_events, _hard_part, _pending_specs,
    _fit_key, _plan_changes, _plan_drift, _forecast_diag, _share_signatures, _backlog_share, _forecast_samples,
    _forecast_plan_key, _pending_fit, _readonly, _FrozenDict, _FrozenList, _freeze, _DurationCurve,
    _capture_curves, ForecastInput, _isolate_share, _expand_forecast, build_forecast_input,
)
from .forecast_result import (  # noqa: F401
    status_plan, ForecastMixin, _refresh_hold_ends, solve_forecast, _ForecastRun,
)
