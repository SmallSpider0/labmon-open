"""统一 Colab 池兼容入口。实现按职责放在 colab_pool，子模块不回引此门面。"""
from __future__ import annotations

import sys as _sys
import types as _types
import copy
import hashlib
import json
import math
import os
import random
import re
import secrets
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Sequence, cast

from . import fleetgrab as FG
from . import lease as LS
from . import projects as PJ
from . import store as DB
from . import util
from .config import GIB
from .records import log_events
from .state import file_sig, load_json, read_rows_since, state_dir
from .worker import ops as WOPS
from .worker import pure as WP
from .colab_pool import model, guard, pools, revocation, billing, schedule, attempts, provider, budgets, queue, leases, views, sessions, grab

from .colab_pool.model import (
    COLAB_POOL_PREFIX, USER_ID_RE, COLAB_POOL_RE, DEFAULT_MAX_CONCURRENT, MAX_CONCURRENT_LIMIT,
    DEFAULT_TIMEOUT_MIN, MAX_TIMEOUT_MIN, DEFAULT_IDLE_RELEASE_S, MAX_IDLE_RELEASE_S, LABEL_MAX, GPU_ORDER_MAX,
    DRIVE_SUMMARY_MAX_BYTES, DRIVE_BYTES_MAX, LOG_MAX_BYTES, CU_UNIT_SCALE, CU_LEDGER_NOTE, CU_LEDGER_KINDS,
    JOB_STATUSES, UNFINISHED_STATUSES, LEASE_ACTIVE_STATES, LEASE_ALL_STATES, WARM_CARD_ACTIVE_STATES, KILL_STAGE_LABELS, LOG_MAX_LINES,
    ColabPoolError, is_colab_pool_entry, is_colab_pool_id, colab_pool_owner, colab_pool_id, canonical_pool_id,
    split_colab_target, target_allowed, is_pending_legacy_colab_file, normalize_drive_summary, VALID_COLAB_ACCELS,
    MANAGED_SESSION_PREFIX, GRAB_SUBMIT_TIMEOUT_S, GRAB_RECONCILE_ATTENTION_GRACE_S, GRAB_LAUNCH_GRACE_S, GRAB_412_COOL_S, GRAB_503_COOL_S,
    GRAB_TRANSIENT_TIER_COOL_S, GRAB_TRANSIENT_TIER_FAIL_THRESHOLD, GRAB_429_BASE_S,
    PROBE_COOL_S, effective_cap, GRAB_429_CAP_S, GRAB_MAX_TARGETS, GRAB_MIN_INTERVAL_S, GRAB_DEFAULT_INTERVAL_S, GRAB_MAX_INTERVAL_S,
    GRAB_DEFAULT_SETTINGS, normalize_colab_grab_settings, validate_colab_grab_settings, next_colab_check_at,
    is_managed_session_name, is_pool_owned_session, colab_tier_key,
    normalize_colab_targets, GRAB_PROCESSED_OPS_LIMIT, GRAB_STOP_RETRY_BASE_S, GRAB_STOP_RETRY_CAP_S,
    GRAB_STOP_ALERT_STREAK, GRAB_LAUNCH_FAIL_TRIP,
)
from .colab_pool.pools import (
    accept_invite, decline_invite, withdraw_invite, invitations, retry_share,
    ensure_migrated, ensure_pool, get_pool, is_owner, is_member, need_pool_member, need_pool_read, need_pool_owner, need_card_release, user_pool_ids,
    list_pools_for_user, update_pool_config, add_member, user_delete_block_reason,
    get_provider_state, save_drive_summary, cu_ledger, pool_host_summary,
)
from .colab_pool.revocation import leave_pool, remove_member, remove_user_memberships
from .colab_pool.billing import save_provider_state, record_ended_instance
from .colab_pool.attempts import (
    record_attempt_start, record_attempt_finish, confirm_instance_stopped, acquire_lease, release_lease,
    active_pool_hosts_map, active_lease_for_host, active_pool_hosts, pool_for_project,
)
from .colab_pool.provider import (
    record_grab_op_delivered, record_stop_op_delivered, is_pool_lease_frozen, is_pool_dispatch_frozen, DispatchFrozen, colab_provider_health_tick, flush_pool_side_effects,
    materialize_provider_command,
)
from .colab_pool.budgets import check_cu_budgets
from .colab_pool.queue import (
    queue_new, queue_ls, queue_add, queue_rm, queue_move, queue_par, queue_kill, queue_retry, queue_log,
    unfinished_block_reason, remove_project,
)
from .colab_pool.leases import (
    on_ephemeral_agent_synced, reconcile_pool_project_handover, dispatch_pool_lease_start,
    dispatch_pool_lease_reset,
)
from .colab_pool.views import (
    member_management, attach_my_drive, strip_materialized_lanes, project_lanes_and_jobs, filter_project_snapshot_for_viewer, waits_deps_overlay,
    waits_project_snapshot_overlay, COLAB_SERIES_RANGES, colab_pool_series, overview_pools_for_user, attach_pool_waiting,
    viewer_pools_sig, colab_pools_sig, get_pool_host_view,
)
from .colab_pool.grab import (
    handle_grab_new_result, colab_grab_tick, next_colab_grab_due_at, handle_provider_heartbeat, handle_provider_ack, adopt_manual_session, stop_manual_session,
    update_colab_grab_settings, control_colab_grab_task, release_warm_card, request_provider_sync,
)

__all__ = (
    "accept_invite", "decline_invite", "withdraw_invite", "invitations", "leave_pool", "retry_share", "member_management", "attach_my_drive",
    "annotations", "Any", "Callable", "DB", "FG", "GIB", "Iterable", "LS", "Mapping", "PJ", "Path", "Sequence", "TYPE_CHECKING",
    "WOPS", "WP", "cast", "copy", "file_sig", "hashlib", "json", "load_json", "log_events", "math", "os", "random",
    "re", "read_rows_since", "secrets", "sqlite3", "state_dir", "threading", "util", "uuid", "COLAB_POOL_PREFIX",
    "USER_ID_RE", "COLAB_POOL_RE", "DEFAULT_MAX_CONCURRENT", "MAX_CONCURRENT_LIMIT", "DEFAULT_TIMEOUT_MIN",
    "MAX_TIMEOUT_MIN", "DEFAULT_IDLE_RELEASE_S", "MAX_IDLE_RELEASE_S", "LABEL_MAX", "GPU_ORDER_MAX",
    "DRIVE_SUMMARY_MAX_BYTES", "DRIVE_BYTES_MAX", "LOG_MAX_BYTES", "CU_UNIT_SCALE", "CU_LEDGER_NOTE",
    "CU_LEDGER_KINDS", "JOB_STATUSES", "UNFINISHED_STATUSES", "LEASE_ACTIVE_STATES", "LEASE_ALL_STATES",
    "WARM_CARD_ACTIVE_STATES", "KILL_STAGE_LABELS", "LOG_MAX_LINES", "ColabPoolError", "is_colab_pool_entry", "is_colab_pool_id",
    "colab_pool_owner", "colab_pool_id", "canonical_pool_id", "split_colab_target", "target_allowed",
    "is_pending_legacy_colab_file", "normalize_drive_summary", "ensure_migrated", "ensure_pool", "get_pool",
    "is_owner", "is_member", "need_pool_member", "need_pool_read", "need_pool_owner", "need_card_release", "user_pool_ids", "list_pools_for_user",
    "attach_pool_waiting", "update_pool_config", "add_member", "remove_member", "user_delete_block_reason", "remove_user_memberships",
    "get_provider_state", "save_provider_state", "record_ended_instance", "save_drive_summary", "cu_ledger",
    "record_attempt_start", "record_attempt_finish", "confirm_instance_stopped", "acquire_lease", "release_lease",
    "active_pool_hosts_map", "active_lease_for_host", "active_pool_hosts", "pool_for_project", "queue_new",
    "queue_ls", "queue_add", "queue_rm", "queue_move", "queue_par", "queue_kill", "queue_retry", "queue_log",
    "unfinished_block_reason", "remove_project", "strip_materialized_lanes", "project_lanes_and_jobs",
    "filter_project_snapshot_for_viewer", "waits_deps_overlay", "waits_project_snapshot_overlay",
    "COLAB_SERIES_RANGES", "colab_pool_series", "overview_pools_for_user", "viewer_pools_sig", "colab_pools_sig",
    "VALID_COLAB_ACCELS", "MANAGED_SESSION_PREFIX", "GRAB_SUBMIT_TIMEOUT_S", "GRAB_RECONCILE_ATTENTION_GRACE_S", "GRAB_LAUNCH_GRACE_S",
    "PROBE_COOL_S", "effective_cap", "GRAB_412_COOL_S", "GRAB_503_COOL_S", "GRAB_TRANSIENT_TIER_COOL_S",
    "GRAB_TRANSIENT_TIER_FAIL_THRESHOLD", "GRAB_429_BASE_S", "GRAB_429_CAP_S", "GRAB_MAX_TARGETS",
    "GRAB_MIN_INTERVAL_S", "GRAB_DEFAULT_INTERVAL_S", "GRAB_MAX_INTERVAL_S", "GRAB_DEFAULT_SETTINGS",
    "normalize_colab_grab_settings", "validate_colab_grab_settings", "next_colab_check_at", "is_managed_session_name",
    "is_pool_owned_session", "colab_tier_key", "normalize_colab_targets", "GRAB_PROCESSED_OPS_LIMIT",
    "GRAB_STOP_RETRY_BASE_S", "GRAB_STOP_RETRY_CAP_S", "GRAB_STOP_ALERT_STREAK", "GRAB_LAUNCH_FAIL_TRIP",
    "colab_provider_health_tick", "DispatchFrozen", "is_pool_dispatch_frozen", "record_grab_op_delivered", "record_stop_op_delivered", "is_pool_lease_frozen", "flush_pool_side_effects",
    "materialize_provider_command", "on_ephemeral_agent_synced", "reconcile_pool_project_handover",
    "dispatch_pool_lease_start", "dispatch_pool_lease_reset", "check_cu_budgets", "handle_grab_new_result",
    "colab_grab_tick", "next_colab_grab_due_at", "handle_provider_heartbeat", "handle_provider_ack", "adopt_manual_session", "stop_manual_session",
    "update_colab_grab_settings", "control_colab_grab_task", "release_warm_card", "request_provider_sync",
    "pool_host_summary", "get_pool_host_view",
)

# 保留历史调用方和测试使用的内部入口。
_UNSET_BAL = model._UNSET_BAL
_LEGACY_COLAB_KEYS = model._LEGACY_COLAB_KEYS
_SHARED_PROVIDER_KEYS = model._SHARED_PROVIDER_KEYS
_MIGRATE_LOCK = model._MIGRATE_LOCK
_MIGRATED_DIR_SIG = model._MIGRATED_DIR_SIG
_MEM_WM_LOCK = model._MEM_WM_LOCK
_MEM_WATERMARKS = model._MEM_WATERMARKS
_DENIED_MSG = model._DENIED_MSG
_mem_watermark = model._mem_watermark
_persisted_provider_watermark = model._persisted_provider_watermark
_norm_provider_baseline = model._norm_provider_baseline
_has_provider_baseline = model._has_provider_baseline
_merge_provider_baseline = model._merge_provider_baseline
_provider_sample_baseline = model._provider_sample_baseline
_ack_provider_baseline = model._ack_provider_baseline
_is_sample_after_provider_baseline = model._is_sample_after_provider_baseline
_is_sample_before_provider_baseline = model._is_sample_before_provider_baseline
_mark_session_stopped_in_tx = model._mark_session_stopped_in_tx
_same_sample_stream = model._same_sample_stream
_update_mem_watermark = model._update_mem_watermark
_max_batch_lines = model._max_batch_lines
_cu_grant_tol = model._cu_grant_tol
_actor_name = model._actor_name
_canonical_user = model._canonical_user
_legacy_users_dir = model._legacy_users_dir
_legacy_user_file = model._legacy_user_file
_is_valid_legacy_colab_dict = model._is_valid_legacy_colab_dict
_find_legacy_file = model._find_legacy_file
_json_dumps = model._json_dumps
_json_loads_dict = model._json_loads_dict
_json_loads_list = model._json_loads_list
_nonneg_int = model._nonneg_int
_finite_float = model._finite_float
_clean_str = model._clean_str
_truncate_utf8_tail = model._truncate_utf8_tail
_recompute_drive_in_pool = model._recompute_drive_in_pool
_sync_pstate_drive_views = model._sync_pstate_drive_views
_ACCEL_CANON = model._ACCEL_CANON
_blank_colab_grab = model._blank_colab_grab
_norm_colab_grab = model._norm_colab_grab
_queue_cancel_in_tx = model._queue_cancel_in_tx
_queue_outbox_in_tx = model._queue_outbox_in_tx
_queue_cleanup_in_tx = model._queue_cleanup_in_tx
_record_processed_op = model._record_processed_op
_refresh_unsubmitted_task_targets = model._refresh_unsubmitted_task_targets
_pool_effective_targets = model._pool_effective_targets
_session_matches_targets = model._session_matches_targets
_sessions_snapshot_trustworthy = model._sessions_snapshot_trustworthy
_trim_colab_grab_tasks = model._trim_colab_grab_tasks
_save_grab_in_tx = model._save_grab_in_tx
_new_managed_session_name = model._new_managed_session_name
_new_host_id_for_session = model._new_host_id_for_session
_notify_colab_grab = model._notify_colab_grab
_launching_job_ids = model._launching_job_ids
_launching_queue_counts = model._launching_queue_counts
_pool_requires_drive_sync_from_ps = model._pool_requires_drive_sync_from_ps
_pool_requires_drive_sync_in_conn = model._pool_requires_drive_sync_in_conn
_file_stat_id = pools._file_stat_id
_rename_migrated_file = pools._rename_migrated_file
_ensure_pool_row_in_tx = pools._ensure_pool_row_in_tx
_merge_legacy_provider_state = pools._merge_legacy_provider_state
_read_legacy_provider_state = pools._read_legacy_provider_state
_POOL_SELECT = pools._POOL_SELECT
_shared_provider_summary = pools._shared_provider_summary
_row_to_pool = pools._row_to_pool
_empty_cu_ledger = pools._empty_cu_ledger
_virtual_default_pool = pools._virtual_default_pool
_is_member_in_conn = pools._is_member_in_conn
_require_member_in_tx = pools._require_member_in_tx
_revoke_member_in_tx = revocation._revoke_member_in_tx
_notify_stop_targets = revocation._notify_stop_targets
_pool_unfinished_reason_in_conn = pools._pool_unfinished_reason_in_conn
_cu_ledger_in_conn = pools._cu_ledger_in_conn
_overlap_s = billing._overlap_s
_allocate_cu_units = billing._allocate_cu_units
_merge_spans = billing._merge_spans
_estimate_uncovered_tail_cu = billing._estimate_uncovered_tail_cu
_refresh_provisional_in_tx = billing._refresh_provisional_in_tx
_settle_cu_delta_in_tx = billing._settle_cu_delta_in_tx
_resolve_effective_cu_rate = billing._resolve_effective_cu_rate
_live_budget_rates = billing._live_budget_rates
_pool_observed_cu_rates_in_conn = billing._pool_observed_cu_rates_in_conn
_resolve_running_cu_rate = billing._resolve_running_cu_rate
_eval_running_cu_budget = billing._eval_running_cu_budget
_pool_defaults_in_conn = billing._pool_defaults_in_conn
_effective_job_limits = billing._effective_job_limits
_pool_balance_cu_in_conn = billing._pool_balance_cu_in_conn
_reserved_cu_in_conn = billing._reserved_cu_in_conn
_job_max_cu = billing._job_max_cu
_reserve_cu_check_in_conn = billing._reserve_cu_check_in_conn
_reconcile_attempt_cu_in_tx = billing._reconcile_attempt_cu_in_tx
_is_project_archived = attempts._is_project_archived
_require_project_active = attempts._require_project_active
_expire_stale_leases_in_tx = attempts._expire_stale_leases_in_tx
_expire_stale_leases_committed = attempts._expire_stale_leases_committed
_check_pool_capacity_in_tx = attempts._check_pool_capacity_in_tx
_build_kill_stages = attempts._build_kill_stages
_job_matches_card = schedule._job_matches_card
_is_cpu_only_hints = model._is_cpu_only_hints
_record_attempt_finish_in_tx = attempts._record_attempt_finish_in_tx
_extract_ephemeral_job_log = attempts._extract_ephemeral_job_log
_online_pool_agent_host = guard._online_pool_agent_host
_update_attempt_meta_in_tx = attempts._update_attempt_meta_in_tx
_set_attempt_kill_stage_in_tx = attempts._set_attempt_kill_stage_in_tx
_prefetch_board_deps_for_pool = attempts._prefetch_board_deps_for_pool
_pool_dep_status_maps_in_conn = attempts._pool_dep_status_maps_in_conn
_deps_satisfied_for_job = attempts._deps_satisfied_for_job
_queue_busy_counts_in_conn = attempts._queue_busy_counts_in_conn
_row_to_sched_job = attempts._row_to_sched_job
_replaceable_grab_task_ids_for_job = attempts._replaceable_grab_task_ids_for_job
_job_schedulable_in_conn = attempts._job_schedulable_in_conn
_next_queued_job_in_conn = attempts._next_queued_job_in_conn
_occupied_pool_slots_in_conn = attempts._occupied_pool_slots_in_conn
_enter_releasing_in_tx = attempts._enter_releasing_in_tx
_resolve_board_url_for_ephemeral = provider._resolve_board_url_for_ephemeral
_rollback_launch_reservation = provider._rollback_launch_reservation
_has_active_lease_switch_work = provider._has_active_lease_switch_work
_ensure_lease_owner_checked_in_tx = provider._ensure_lease_owner_checked_in_tx
_sample_fresh_for_destructive = provider._sample_fresh_for_destructive
_advance_sample_watermark_in_tx = provider._advance_sample_watermark_in_tx
_parse_and_validate_line = queue._parse_and_validate_line
_build_queue_text = queue._build_queue_text
_check_queue_cycle = queue._check_queue_cycle
_norm_jobs_name = queue._norm_jobs_name
_default_root = queue._default_root
_clean_logical_root = queue._clean_logical_root
_load_queue_rows_in_conn = queue._load_queue_rows_in_conn
_get_queue_in_conn = queue._get_queue_in_conn
_reindex_positions = queue._reindex_positions
_check_before_deps_guard = queue._check_before_deps_guard
_unfinished_block_in_conn = queue._unfinished_block_in_conn
_reserve_warm_card_launch_in_tx = leases._reserve_warm_card_launch_in_tx
_commit_launching_card_running_in_tx = leases._commit_launching_card_running_in_tx
_ephemeral_matches_launch_card = leases._ephemeral_matches_launch_card
_sync_lease_scope_aid = guard._sync_lease_scope_aid
_sync_ephemeral_running_logs = leases._sync_ephemeral_running_logs
_mark_card_resetting_in_tx = leases._mark_card_resetting_in_tx
_reconcile_ephemeral_terminal_jobs = leases._reconcile_ephemeral_terminal_jobs
_card_matches_pool_lease_identity = guard._card_matches_pool_lease_identity
_reconcile_pool_lease_sync = leases._reconcile_pool_lease_sync
_reserve_online_warm_card_reuse_in_tx = leases._reserve_online_warm_card_reuse_in_tx
_verify_start_dispatch_preconditions = leases._verify_start_dispatch_preconditions
_dispatch_reserved_pool_lease_start = leases._dispatch_reserved_pool_lease_start
_match_group = views._match_group
_build_pool_host_entry = views._build_pool_host_entry
_project_lane_jobs = views._project_lane_jobs
_pool_waiting_preview = views._pool_waiting_preview
_pool_warm_cards_preview = views._pool_warm_cards_preview
_grab_attention_view = views._grab_attention_view
_pool_member_stats = views._pool_member_stats
_COLAB_ACCEL_VRAM_GIB = views._COLAB_ACCEL_VRAM_GIB
_infer_vram_total_gib = views._infer_vram_total_gib
_subtract_spans = views._subtract_spans
_pool_colab_rec = views._pool_colab_rec
_SeriesSpans = views._SeriesSpans
_pool_manual_colab_recs = views._pool_manual_colab_recs
_pool_gpu_sources = views._pool_gpu_sources
_pool_series_gpu_vram = views._pool_series_gpu_vram
_sync_warm_cards_from_sessions = sessions._sync_warm_cards_from_sessions
_inspect_orphaned_and_idle_cards_in_tx = sessions._inspect_orphaned_and_idle_cards_in_tx
_reconcile_task_with_sessions_in_tx = sessions._reconcile_task_with_sessions_in_tx
_converge_allocated_session_in_tx = sessions._converge_allocated_session_in_tx
_select_next_colab_tier = grab._select_next_colab_tier
_tick_pool_timeouts_and_absorb_in_tx = grab._tick_pool_timeouts_and_absorb_in_tx
_tick_pool_dispatch_new_in_tx = grab._tick_pool_dispatch_new_in_tx
_handle_launch_worker_ack = grab._handle_launch_worker_ack
_handle_stop_ack = grab._handle_stop_ack
_handle_keepalive_ack = grab._handle_keepalive_ack


# 与 worker 门面一致，覆盖与恢复旧入口时也更新持有同一绑定的子模块。
_MODULES = (model, guard, pools, revocation, billing, schedule, attempts, provider, budgets, queue, leases, views, sessions, grab,)


class _Facade(_types.ModuleType):
    def __setattr__(self, name: str, value: Any) -> None:
        if name in self.__dict__ and not name.startswith("__"):
            previous = self.__dict__[name]
            for module in _MODULES:
                if name in vars(module) and vars(module)[name] is previous:
                    setattr(module, name, value)
        super().__setattr__(name, value)


_sys.modules[__name__].__class__ = _Facade
