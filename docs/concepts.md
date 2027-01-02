# 唯一实现表

[AGENTS.md「一个概念只有一处实现」](../AGENTS.md#一个概念只有一处实现硬约束)索引（审查清单第 2 条）。
按概念或模块查表，详见 `docs/concepts/*.md`。
[唯一入口棘轮](../tests/test_single_source_ratchet.py)核对高频入口和各页编号。

分域：[核心基建(58)](concepts/core.md) · [权限与存储(20)](concepts/access.md) · [Worker 与调度(62)](concepts/worker.md) · [组内与平台(46)](concepts/fleet.md) · [算力池(11)](concepts/pool.md) · [Colab 池(12)](concepts/colab.md) · [前端组件(43)](concepts/ui.md)

写法：`worker` 指 `labmon/worker/`（入口 `labmon_worker.py`）；JS 标文件；其余为 `labmon/<模块>.<名字>`。

| # | 概念 | 主模块与入口 | 口径 |
|---|---|---|---|
| 1 | ssh 参数与执行 | `lan.ssh_argv`、`lan.host_ssh_argv`、`lan.ssh_run` | [→](concepts/core.md#c1) |
| 2 | 远端持久化代码仅取 main 已提交版本 | `workerctl.committed`、`workerctl.worker_zipapp_bytes` | [→](concepts/core.md#c2) |
| 3 | 本机是否在内网、主机是否需要内网 | `lan.check`、`lan.gather`、`link.needs_lan` | [→](concepts/core.md#c3) |
| 4 | 整文件原子覆盖写 | `state.write_atomic` | [→](concepts/core.md#c4) |
| 5 | 本机状态根目录与 `overview/` 目录 | `state.state_root`、`state.state_dir` | [→](concepts/core.md#c5) |
| 6 | 文件缓存变更签名 | `worker.pure.file_sig` | [→](concepts/core.md#c6) |
| 7 | JSON 状态文件与快照进程内缓存 | `state.load_json`、`state.save_json`、`state.cache_flight` | [→](concepts/core.md#c7) |
| 8 | JSONL 与主机曲线 | `worker.pure` / `state.cached_rows_since` / `host_series` | [→](concepts/core.md#c8) |
| 9 | 组内服务器状态 JSON 跨进程读改写 | `fleet.edit_state` | [→](concepts/fleet.md#c9) |
| 10 | 时刻文字与解析 | `worker.pure.parse_tz_offset` / `tz_from_offset` / `local_tz_offset` / `fmt_tz_time` / `parse_iso_time` / `epoch_tok` / `parse_epoch_tok` | [→](concepts/core.md#c10) |
| 11 | 项目快照过期门槛 | `config.stale_limit`、`waits.collector_stale` | [→](concepts/core.md#c11) |
| 12 | 时刻必须在将来校验 | `config.check_future`（`parse_until` 复用） | [→](concepts/core.md#c12) |
| 13 | 页面时刻格式化 | `ts`、`tsMD`、`tsHM`、`tsNear`（common.js） | [→](concepts/ui.md#c13) |
| 14 | 时长文字格式化 | 页面 `dur`（common.js）；后端 `config.fmt_dur` | [→](concepts/ui.md#c14) |
| 15 | 看板系统托管服务与 launchd bootstrap 重试 | `service._write_and_restart` | [→](concepts/core.md#c15) |
| 16 | 服务日志、系统通知 | `service.notify` / `_send_one`、`push.SEVERITIES` / `push.dnd_active`、`records.log_notify`、`serve.Project.push_owner` / `waits.record_escalated_pushed`、`health.active_host_projects` / `users.host_project_users` | [→](concepts/core.md#c16) |
| 17 | 秘密与外部机专用 SSH 密钥对 | `platform.secrets_root` / `secret` / `set_secret` / `del_secret` / `prompt_secret` / `password` | [→](concepts/core.md#c17) |
| 18 | 看板宿主体检 | `hostcheck.enabled`、`hostcheck.tick` | [→](concepts/core.md#c18) |
| 19 | 看板计划维护 | `maint.active`、`maint.until`、`maint.start` | [→](concepts/core.md#c19) |
| 20 | 服务租约 | `lease.primary` / `need` / `decide` / `tick` / `view` / `holds_lease` | [→](concepts/core.md#c20) |
| 21 | 冷备与恢复 | `backup.make` / `make_bytes` / `pull` / `schedule` / `restore` | [→](concepts/core.md#c21) |
| 22 | 双入口绑定、内网 TLS | `config.server`、`config.host_pair`、`config.lan_url` | [→](concepts/core.md#c22) |
| 23 | 探活与 TX 公网/TLS 看门狗 | `serve.health`、`tools/tx/labmon-watch.py` | [→](concepts/core.md#c23) |
| 24 | 服务端相对路径跳转回看板根 | `serve.root_rel`（`serve.login_url`） | [→](concepts/core.md#c24) |
| 25 | PID 文件 | worker 的 `read_pid`、`read_current`、`drop_current` | [→](concepts/worker.md#c25) |
| 26 | 跨平台文件锁 | `worker.osutil.lock_file` / `unlock_file` / `file_lock`、`worker.common.flock`、`worker.queue.reg_lock` | [→](concepts/core.md#c26) |
| 27 | 告警受众、规范告警键、资源与估时调优、wait 唤醒 | `collect.alert` / `session_first` / `_ram_fit_alerts` / `_est_low_alerts` / `TUNING_ALERT_PREFIXES` / `OWNER_PUSH_PREFIXES`、`serve.Project.push_owner`、`failures.alert_key`、`waits.wait_check` | [→](concepts/core.md#c27) |
| 28 | 问题报告、处置回执自动推进 | `records.report` / `triage_report`、`tools/issue_watch.py` | [→](concepts/core.md#c28) |
| 29 | 事件记录、种类/主视图降噪 | `records.log_events` / `records`、`store.iter_records_merged` / `aggregate_wait_events`、`waitHitsIn` | [→](concepts/core.md#c29) |
| 30 | 主机缺省值、worker 过期门槛 | `config.host_defaults`、`config.PORT` | [→](concepts/core.md#c30) |
| 31 | 用户级主机清单（在用与全部） | `config.user_hosts`、`config.active_hosts` | [→](concepts/core.md#c31) |
| 32 | 项目 ID 口径与核对 | `config.load`、`projects.project_ids` | [→](concepts/core.md#c32) |
| 33 | 队列登记 | `worker.pure.list_path`、`worker.pure.list_key`、`worker.pure.same_list`、`users.reg_projects` / `conflicting_projects` | [→](concepts/worker.md#c33) |
| 34 | 清单停止请求文件 | worker `queue_stop_path`、`write_queue_stop` | [→](concepts/worker.md#c34) |
| 35 | 一条清单只归一台与改名重键 | worker `main`、`Worker.registry`、`Worker.adopt_left` | [→](concepts/worker.md#c35) |
| 36 | 清单登记全局视图 | `overview._regs` | [→](concepts/worker.md#c36) |
| 37 | 项目配置摘要与页面编辑 `monitor.toml` | `serve.Overview.cfg_info` / `proj_info` | [→](concepts/core.md#c37) |
| 38 | 命名存储域 | `labmon/storage.py`、`config.home_key` | [→](concepts/access.md#c38) |
| 39 | 同盘代办与清理 | `config.home_candidates` / `rank_online`、`workerctl.via` / `via_candidates` / `ssh_via` | [→](concepts/core.md#c39) |
| 40 | 页面搬迁与移除登记 | `serve.reg_move`、`serve.reg_rm` | [→](concepts/core.md#c40) |
| 41 | 上一台自用主机与新机续接项目 | `fleetboot.last_mine` | [→](concepts/fleet.md#c41) |
| 42 | 项目登记、配置版本与高危字段鉴权 | `projects.root` / `cfg_file` / `files_dir` / `out_dir` / `registered` / `project_ids` / `load_cfg` / `get_config` / `check_config` / `put_config`/ `set_config` / `_reg_locked` / `GUARDED`；`project_contract.ver_of` / `Refused` | [→](concepts/core.md#c42) |
| 43 | 本地 `monitor.toml` 与看板同步 | `projsync.status` / `push` / `pull` / `sync` / `say` / `mark` / `base_of` | [→](concepts/core.md#c43) |
| 44 | 项目归档、恢复与永久删除 | `projects.archive_block` / `archive` / `restore` / `archived` / `archived_msg` / `archived_rows` / `delete` | [→](concepts/core.md#c44) |
| 45 | 等待放行请求：清单解析 | `worker.pure.parse_job_lines` / `parse_jobs` / `job_body` / `job_hints` / `NAME_RE` / `normalize_hold` | [→](concepts/worker.md#c45) |
| 46 | 并行清单与并发窗口 | `worker.pure.PAR_RE` / `PAR_MAX` / `list_par` / `list_per_host` / `per_host_full`、`worker.ops.checked_par_edit`、`worker.queue.window_candidates` / `next_jobs` / `pick_window_indices`、`Worker._queue_window` / `_window_requests`、`worker.forecast.windows._DepWindows` / `_LaneWindow` | [→](concepts/worker.md#c46) |
| 47 | 临时指令阻挡、截止检查与中断下界 | `worker.sched.HistIndex.interrupt_floor` / `duration`、`worker.pure.allowed_projects` / `project_hit` / `override_hit` / `cut_block` / `fits_before` / `cutoff` | [→](concepts/worker.md#c47) |
| 48 | 项目暂时没实验（空闲告警） | worker 队列 `empty`、`collect._no_work` | [→](concepts/worker.md#c48) |
| 49 | 配置文件安全写回与主机清单锁 | `config._blocks` / `_set_keys` / `_write_checked` | [→](concepts/core.md#c49) |
| 50 | 占位任务判定 | `worker.pure.is_hold`、`worker.pure.HOLD_RE` | [→](concepts/worker.md#c50) |
| 51 | 账号与组内人员绑定 | `users.resolve_accounts` / `effective_members` / `person_account` / `person_of` / `people_of` / `_check_bind` / `free_people` / `add` / `residual_references` / `bind_person` / `removing_person` / `remove` | [→](concepts/access.md#c51) |
| 52 | 组内服务器状态文件与借用状态 | `fleet.state_file`、`fleet.borrowed`、`fleet.borrower` | [→](concepts/fleet.md#c52) |
| 53 | 共有型算力池 | `worker.pure.POOL`、`pool.may_use_pool` / `submission_groups` / `submission_options`、`users.pool_members`、`sched.js:poolLoadSignal` | [→](concepts/pool.md#c53) |
| 54 | 旧借用池配置残留校验 | `config.LEGACY_POOL_KEYS`、`config.check_legacy_pool` | [→](concepts/fleet.md#c54) |
| 55 | 服务器持有人鉴权 | `users.need_holder` | [→](concepts/fleet.md#c55) |
| 56 | 租期到期、组内有效启动时间同步 | `health.lease_end`、`health.lease_deadline` | [→](concepts/fleet.md#c56) |
| 57 | 持续异常推送、掉线/恢复判定 | 共用状态机 `health.alert_step` / `link_step`，组内机 `fleet.notify_tick` / `_link_accounts`，缺文件 `overview._missing_file_notices`，主机判定 `health.worker_alerts` / `_resource_hits` / `_oom_window`，采集巡检 `serve.collection_tick` / `overview.collection_notices`，摘要与回执 `health.alert_summary` / `overview._alert_notice` / `_alert_sent` | [→](concepts/fleet.md#c57) |
| 58 | 平台操作、登录态续登、自动续租 | `fleetops.run_*`、`domain.fleet_jobs`、`fleet_lifecycle`、`fleet_renew`、`fleet_recovery`、`fleet_quota` | [→](concepts/fleet.md#c58) |
| 59 | 组内服务器操作风险与二次确认 | `fleetops._risk`、`fleetops._need_ack` | [→](concepts/fleet.md#c59) |
| 60 | 换人/换节点/开机参数校验 | `fleetboot.taken_jobs` / `job_name` / `back_port` / `pick_port` / `used_ports` / `parse_gpus` / `gpus_of_clone` / `server_gpus` / `pool_avail_gpus` / `quota_usage` / `pool_specs` / `spec_of` / `spec_name` / `specs_from_pools` / `merge_pool_rows` / `strict_spec_complete` / `check_spec` | [→](concepts/fleet.md#c60) |
| 61 | worker 停启保活 | worker `keepalive`、`ka`、`ka_stop_for_launch` | [→](concepts/fleet.md#c61) |
| 62 | CLI 保活状态文案 | worker `ka_lines` | [→](concepts/fleet.md#c62) |
| 63 | CLI 单机 CPU 状态文案 | worker `cpu_line` | [→](concepts/fleet.md#c63) |
| 64 | 保活被拉起对抗检测 | worker `ka_restarted` / `ka_caller` / `ka_others` / `Worker.ka_fought` / `ka_gone` / `ka_groups_by_gpu` / `ka_groups` / `started_at` / `Worker.load_prev` | [→](concepts/fleet.md#c64) |
| 65 | 停保活失败逐卡判定与可回收保活显存 | worker `Worker.ka_stop` / `ka_note` / `ka_stuck` | [→](concepts/fleet.md#c65) |
| 66 | 保活看门狗冻结与解冻 | worker `watchdogs`、`freeze`、`thaw`、`Worker.watch` | [→](concepts/fleet.md#c66) |
| 67 | 平台忙态与交接宽限 | `fleetops._live`、`domain.fleet_lifecycle._busy_ids` | [→](concepts/fleet.md#c67) |
| 68 | 自用主机映射为组内台与 worker 侧平台探测状态 | `fleetboot.mine`、`fleetboot.worker_probe_state` | [→](concepts/fleet.md#c68) |
| 69 | 服务器池类型文字 | `fKind`（overview_js/fleet.js） | [→](concepts/ui.md#c69) |
| 70 | 人员缩写、自定义头像与账号转人员名 | 后端 `users.parse_avatar` / `set_avatar` / `clear_avatar` / `avatar_meta` / `read_avatar` / `avatars_map` / `avatar_path` | [→](concepts/access.md#c70) |
| 71 | 普通用户此刻可用主机列表 | `myHosts`（overview_js/home.js） | [→](concepts/ui.md#c71) |
| 72 | 组内页视图、详情曲线 | `fleetview.view`、`fleetview.detail` | [→](concepts/fleet.md#c72) |
| 73 | 组内使用记录落盘与按人统计 | `fleet._hour`、`fleet.record` / `record_mine` | [→](concepts/fleet.md#c73) |
| 74 | worker 状态新鲜度 | `fleet.worker_fresh`、`fleet.from_worker` | [→](concepts/fleet.md#c74) |
| 75 | 可共享判定 | `fleet.shareable`（`analyze`、`from_worker` 共用） | [→](concepts/fleet.md#c75) |
| 76 | 预备续租、先锁排空 | `renew.drain_margin_s` / `reserve` / `lock_drain` / `unlock_idle_drain` / `cancel` / `release` / `begin` / `abort` / `confirm_running` / `after` / `wakes` | [→](concepts/fleet.md#c76) |
| 77 | 在跑任务预计结束与 SCM 长任务提醒 | `renew.eta_of` | [→](concepts/fleet.md#c77) |
| 78 | 借用与归还全链路 | `borrow.state` / `is_returning` / `begin` / `cutoff` / `check` / `request_return` / `cancel_return` / `finish` | [→](concepts/fleet.md#c78) |
| 79 | 按钮旁浮窗 | `popMenu`、`popConfirm`、`popToggle`、`popClose` | [→](concepts/ui.md#c79) |
| 80 | 平台操作风险三层文案与中断说明 | `riskSay`、`riskNeed`、`riskMore`、`busyText` | [→](concepts/ui.md#c80) |
| 81 | 批量续租抽屉 | `renewDrawer` | [→](concepts/ui.md#c81) |
| 82 | 弹窗选将来时刻控件 | `whenPick` | [→](concepts/ui.md#c82) |
| 83 | 主机名三种写法 | `hostShort`、`h.label`、`fName` | [→](concepts/ui.md#c83) |
| 84 | 工作台项目名与主机操作波及项目 | `projName`、`affects` | [→](concepts/ui.md#c84) |
| 85 | 项目车道来源、收起与终态缓存 | `probe._terminal_state` / `_still_done`、`collect.reg_queues` / `reg_sig` / `lanes_cfg` / `_prune_out_of_scope_hosts` / `_quiet` / `_is_done_lane` / `_sync_returned_done` / `_prune_dead_reg_lanes` | [→](concepts/worker.md#c85) |
| 86 | 车道名与车道所属计划项 | `collect._lane_specs` | [→](concepts/worker.md#c86) |
| 87 | 运行格/池车道实际落机归属 | `probe.py` | [→](concepts/pool.md#c87) |
| 88 | 给 `labmon wait` 的全局唤醒消息与非阻塞通知分类 | 全局快照 `wake` | [→](concepts/core.md#c88) |
| 89 | 任务状态核心判定 | `store.row_attempt_id`、`worker.pure.usage_unknown` | [→](concepts/worker.md#c89) |
| 90 | 看板客户端 | `client.call` / `run` / `ca_hint` / `login` / `urls` / `url_info` / `sync_public_server` / `sync_public_server_from_board` / `public_sync_note` / `opener` | [→](concepts/core.md#c90) |
| 91 | CLI 看板侧接口、单机状态渲染 | `api.host` / `worker` / `status`；`cli_contract.OVR` / `WORKER_ACTS`；`caps.borrow_text` / `lease_text`；`cli_format.render_table` / `filter_available_colab_pools`；`api.colab_pool_summary` / `format_colab_pools` | [→](concepts/core.md#c91) |
| 92 | `labmon wait` 长轮询 | `waits.wait`、`__main__.cmd_wait` | [→](concepts/core.md#c92) |
| 93 | wait 活跃追踪 | `failures.retried` / `advance` / `obsolete` / `reconcile` / `_complete_lanes` / `_reject_cache` / `_compact` / `receipts` | [→](concepts/core.md#c93) |
| 94 | 页面改动与管理员定向通知实验会话 | `records.tell`、`records.told`、`POST /api/admin/tell` | [→](concepts/core.md#c94) |
| 95 | 资源估计、内存闸门与显存偏高提醒 | `worker.measure.mem_gate_step`、worker `estimate`、`hist_index`、`peak_rows`、`vram_fit` | [→](concepts/worker.md#c95) |
| 96 | 预计时长、同卡并发 `k` 与单格准入 | worker `duration` / `HistIndex` / `pure.admit_minutes` / `pure.job_limit_hit` | [→](concepts/worker.md#c96) |
| 97 | 任务依赖 | `worker.pure.job_hints` / `dep_keys` / `clean_dep_pairs` / `clean_dep_lane` / `filter_todo_lanes` / `peer_dep_view` / `terminal_supersedes` / `pick_newer_pending` / `after_closure` / `par_window_blocks` / `PAR_WIN_DEADLOCK_MARK` / `DEAD_DEPS` / `lane_file_key` / `lane_authority_rank` / `dedup_lane_replicas` / `on_shared_disk` / `encode_deps_board` / `parse_deps_board` / `merge_dep_state`、`worker.ops.check_cycle`、`worker.deps.dead_dep_closure`、`probe.par_dead_dep_stall` | [→](concepts/worker.md#c97) |
| 98 | 成组起跑 | worker `hints` | [→](concepts/worker.md#c98) |
| 99 | 准入判断与每卡显存下限 | `worker.pure.job_spec`、`worker.sched.card_need` / `place` / `scratch_room` / `scratch_block` / `scratch_fields` | [→](concepts/worker.md#c99) |
| 100 | 容器不可回收内存与页面内存五段拆分 | `worker.pure.mem_unevictable`、页面 `memParts` | [→](concepts/worker.md#c100) |
| 101 | GPU 吃不满与核数适配建议 | worker `gpu_slack`、`cpu_fit`、`cpu_from_peak` | [→](concepts/worker.md#c101) |
| 102 | 放不下原因代码 | worker `WHY` / `why_text` / `why_of`、`cpu_held`、`pure.wait_reason_code` / `Worker.note_waits` | [→](concepts/worker.md#c102) |
| 103 | 调度决策、单点预约与屏障回填 | `worker.sched` 的 `candidate_order`、`eligible_hosts`、`worker.queue.joint_wait` | [→](concepts/worker.md#c103) |
| 104 | 等待任务排位与解释 | worker `admit`、`forecast`、`cli.format_status` | [→](concepts/worker.md#c104) |
| 105 | 任务放行前等待时长 | worker `tick`、`launch` | [→](concepts/worker.md#c105) |
| 106 | 调度卡、权重调节与竞争期配额条 | `overview.sched_view`、`users._clean_sched` | [→](concepts/pool.md#c106) |
| 107 | 公平份额 | `config.pool_share_scope` / `pool.fair_policies` / `worker.pure.fair_chargeable` / `worker.sched.same_pool` / `Worker.hist_share`、`worker.pure.merge_spans` / `host_cards` / `card_share` / `allocated_cards` / `solo_gpu` / `job_util` / `gpu_shares` / `pick_share(strict_scope)` / `merge_pool_shares` / `person_use` / `fair_ranks` / `pool._fair_capacity` | [→](concepts/pool.md#c107) |
| 108 | 调度设置下发、限长与权重写回 | `config.normalize_max_job_min` / `overview.job_limit_projects` / `config.priority_admins` / `config.sched` / `set_pool_member_weight` | [→](concepts/pool.md#c108) |
| 109 | 目标暂停、项目级暂停/优先、Colab 单池暂停 | `config.set_sched_ovr` / `project_pauses`、`config.set_target_pause` / `worker.pure.target_pause_hit` | [→](concepts/worker.md#c109) |
| 110 | 看板写给 worker 的文件下发通道 | `worker.queue.joint_update` / `joint_queues`、`worker.pure.joint_authorized`、`overview._to_worker` / `_refresh_joint_sched`，经 `overview.fetch`或 `link.link_for(h).put`下发 | [→](concepts/worker.md#c110) |
| 111 | 分量推演与分池记账 | `worker.queue.control` / `control_id`、`worker.pure.control_stamp` / `control_matches`、`worker.forecast.input._inventory`、`worker.forecast.keys._control_change` / `_near_capacity`、`ForecastRuntime._publish` / `_release`、`worker.plan_view.topology` / `strip_aggregate` / `_policy_matches` / `project` / `_conflict` / `interval_conflict` / `same_run`、`plan_view.queued_times` / `version` / `carry_allowed` / `carry_conflict`、`worker.pure.shared_components`、`worker.forecast_room.shared_list_rows`、`worker.forecast_input.ForecastInput` / `_claim_samples` / `_SimInputs` / `_BacklogInputs`、`worker.forecast.frontier.has_bans` / `LaneFrontier` / `HostResIndex.snapshot` / `WakeBook.early`、`worker.forecast.base.ext_paused` / `rate._ps_sync` / `solvers.hybrid._Tail`、`worker.forecast_pool.backlog_sched` / `_BacklogRunner._windows` / `_refill_priv` / `_PoolLedger`、`fit` | [→](concepts/worker.md#c111) |
| 112 | 依赖链空等唤醒 | `depchain.dep_chain_wakes` | [→](concepts/worker.md#c112) |
| 113 | 工作台在跑任务预计结束 | `etaOf`（overview_js/home.js） | [→](concepts/ui.md#c113) |
| 114 | 超时任务剩余时长兜底估计 | `worker.pure.overrun_left` | [→](concepts/worker.md#c114) |
| 115 | 各卡与纯 CPU 占用时间线归并及视窗流式加载 | `plan_view._plan_base` / `timeline` / `far_plans` / `project_ends`、`pool.active_pool_member`、`overview.occupancy` / `occ_meta`、`users.view_occ` / `_overview_occ` / `_inline_occ` / `clean_occ` / `occ_window` / `_project_far` | [→](concepts/worker.md#c115) |
| 116 | 工作台用量记录查询与独立机历史转送索引 | `store.keep_usage` / `query_usage` / `has_usage` / `drop_usage_rows` / `usage_index` / `usage_index_drop` / `usage_rows_by_id` | [→](concepts/access.md#c116) |
| 117 | 等待原因结构化字段 | `worker.queue.check_needs` / `need_mounts` / `local_need` / `local_deps` | [→](concepts/worker.md#c117) |
| 118 | 容量单位常量 | `worker.pure.GIB`、页面 `GIB` | [→](concepts/core.md#c118) |
| 119 | 时间线绘制、拖拽缩放、空态画布 | `common.js:TL_*` / `tlPresetWindow`、`page_js/timeline_view.js` | [→](concepts/ui.md#c119) |
| 120 | 项目页时间线依赖连线 | `depLines`、`depChain`、`depOn`、`depHover` | [→](concepts/ui.md#c120) |
| 121 | 触屏二次轻点确认 | `tapTwice`（page_js/groups.js、`gsqClick`） | [→](concepts/ui.md#c121) |
| 122 | 自动归组前缀正则 | `worker.pure.GROUP_RE` | [→](concepts/worker.md#c122) |
| 123 | 估计字宽截断与条上任务名 | `fit`、`textW`（common.js）；`barName`（page_js/core.js） | [→](concepts/ui.md#c123) |
| 124 | 编辑态防刷与点击空白失焦 | `editing`与捕获阶段 click 监听 | [→](concepts/ui.md#c124) |
| 125 | 拖拽排序 | `sortBind`（`SORT`、`sortMove`、`sortEnd`，common.js） | [→](concepts/ui.md#c125) |
| 126 | 前端本地存储封装 | `mkStore(前缀, 存储)`（common.js） | [→](concepts/ui.md#c126) |
| 127 | worker 用量历史与终止原因 | worker `load_hist` / `Worker._job_pool` / `Worker.usage_rec` / `pure.stop_reason` / `pure.exit_ok` / `pure.ran_ok` | [→](concepts/worker.md#c127) |
| 128 | 进程树归集、CPU/IO 与挂起测量 | `worker.pure.proc_tree`、worker `scan_procs` | [→](concepts/worker.md#c128) |
| 129 | 主机 CPU/读写压力与共享盘慢基线 | worker `Worker.press`、`io_base`、`nfs_slow` | [→](concepts/worker.md#c129) |
| 130 | 容器 CPU 限流与超核检测 | worker `thr_step`、`cpu_over`、`Worker.throttle` | [→](concepts/worker.md#c130) |
| 131 | GPU 利用率双口径 | AMD CLI 解析 `worker.amd.Sampler`，单文件分发 `probe_source.standalone`，无 GPU 设备确认 `measure.linux_no_gpu` / `measure.darwin_no_nvidia`，卡表采样 `measure.gpu_table` / `measure.sample_gpu_table` / `Worker.sample` / `Worker.write_status`，准入经 `pure.admission_info` 排除旧卡与进程未核实的卡 | [→](concepts/worker.md#c131) |
| 132 | 共享盘慢时推迟盘扫与后台任务 | worker `Worker.io_yield`、页面 `diskProg` | [→](concepts/worker.md#c132) |
| 133 | 读写拥塞嫌疑判定 | worker `Worker.io_suspect`（事件种类 `io_suspect`） | [→](concepts/worker.md#c133) |
| 134 | `cpus=`/`io=`/`scratch=` 提示 | worker `hints`、`job_cpus`、`cpu_cap`、`cpu_env` | [→](concepts/worker.md#c134) |
| 135 | 任务日志当次输出切片与探针尾读 | worker `START_RE`、`log_tail` | [→](concepts/worker.md#c135) |
| 136 | 外来 GPU 进程检测与独占任务作废 | worker `Worker._classify_gp`、`sample`、`gpu_now` | [→](concepts/worker.md#c136) |
| 137 | 停下重排 | worker `note_stop`、`send_signal`、`send_stop` | [→](concepts/worker.md#c137) |
| 138 | 借用机、外租机与计费临时机的截止告警 | `borrow.late_jobs`、`borrow.late_do`、`collect.host_cut_alert` | [→](concepts/fleet.md#c138) |
| 139 | 对方轻用时可借判定与在用摘要 | `borrow.can_borrow`、`borrow.using` | [→](concepts/fleet.md#c139) |
| 140 | 借用给对方的资源预留 | `borrow.reserve_for`、`borrow._keep` | [→](concepts/fleet.md#c140) |
| 141 | 借用机对方用量、超预留让步 | worker `other`、`guest_scan`、`guest_block` | [→](concepts/fleet.md#c141) |
| 142 | 外部内存/CPU 统计扣除保活进程树 | `worker.pure.proc_tree`、worker `mem_of` | [→](concepts/worker.md#c142) |
| 143 | 后台采集线程、同步与显式异步采集 | `serve.Project._initial_delay`、`serve.Overview.wake_moved` / `Project.wake_drained`、`serve._Collector._target_run` / `collect_now` / `collect_async` / `collect_status` | [→](concepts/core.md#c143) |
| 144 | 页面断连提示与网络重试状态 | `api`、`netText`、`pollNet`、`offBadge` | [→](concepts/ui.md#c144) |
| 145 | 看板请求来源校验与前端写请求封装 | `serve.Handler._gate`、页面 `postJSON` | [→](concepts/core.md#c145) |
| 146 | 账号、会话、令牌 | `users.check` / `ident` / `can_ops` | [→](concepts/access.md#c146) |
| 147 | 路由权限单源表、HTTP 分派 | `serve.ROUTES`、`serve.route_of` | [→](concepts/access.md#c147) |
| 148 | 对象所有权 | `users.owner_of` / `can_write_project` / `can_manage_project_lifecycle` / `can_manage_pool` / `need_room` / `can_manage_host` / `need_host_manage` / `is_non_owner_personal` / `can_host_project` / `need_host_project` / `need_project_read` / `need_project` / `need_host` / `need_list` / `need_reg` / `need_pause` / `need_holder` | [→](concepts/access.md#c148) |
| 149 | 多用户/管理员快照投影 | `joint.views`、`domain.user_view`、`users.project_joint_view`、`users.access`、`users.read_viewer`、`users._view_scope`、`users.record_filter`、`users.observation`、`objReadonly`/`isAdminRo*`/`personalOwnerTagHtml`/`canWrite`（common.js）、`viewScope`/`withScope`/`OTHER_PROJS`（overview_js/core.js）、`otherProjsDrawer`（overview_js/project.js）、`colabIsObserver`（overview_js/colab.js） | [→](concepts/access.md#c149) |
| 150 | 个人推送配置与发送及未配推送/未连 CLI 引导判定 | `push.preferences`、`service.set_user_push` / `user_push` / `push_view` / `user_push_test` / `notify` | [→](concepts/access.md#c150) |
| 151 | 客户端分发、自动更新 | `dist.wheel` / `install_sh` / `skill_sync` | [→](concepts/access.md#c151) |
| 152 | 页面身份裁剪 | `users.me` | [→](concepts/access.md#c152) |
| 153 | 共享盘用量扫描、默认公共目录 | `worker.pure.project_root`、worker `Disk`、`disk.low_limit` / `_alerts` | [→](concepts/access.md#c153) |
| 154 | 本地盘开机以来新写入扫描与临时盘有效余量 | worker `rootfs_info`、`LocalDisk` | [→](concepts/access.md#c154) |
| 155 | 本地盘新写入汇总与提示文案 | `fleet.local_writes`、`fleet.lw_text` | [→](concepts/access.md#c155) |
| 156 | 本地盘可视化画法 | `lwBar`、`lwSegs`、`lwVal`、`lwBlock`、`lwHeat` | [→](concepts/ui.md#c156) |
| 157 | 共享盘增长关注档 | `diskHeat`、`heatTag`、`heatNum` | [→](concepts/ui.md#c157) |
| 158 | 保活守护状态判定 | `fleet.guard_state`、`fleet.guard_act` | [→](concepts/fleet.md#c158) |
| 159 | 组内服务器开/停/修保活 | `fleet.ka_start`、`fleet.ka_stop`、`fleet.ka_cmd` | [→](concepts/fleet.md#c159) |
| 160 | 停启保活脚本 | `labmon/ka.sh`、worker `Worker.ka` | [→](concepts/fleet.md#c160) |
| 161 | 借用期间 worker 保活接管登记 | worker `Worker.ka_mark` | [→](concepts/fleet.md#c161) |
| 162 | `ka.sh running` 解析 | `fleet_guard.sh`、worker `Worker.ka_groups` | [→](concepts/fleet.md#c162) |
| 163 | 进程出生时钟与守护身份比对 | `fleet_guard.sh`、`fleet_probe.sh`、`fleet.parse` | [→](concepts/fleet.md#c163) |
| 164 | 全卡利用率归零检测 | `fleet.parse`、`fleet.analyze`、`fleet_guard.sh` | [→](concepts/fleet.md#c164) |
| 165 | 组内 GPU 负载归类与按路径归人 | `fleet.classify`、`fleet.mark_keepalive`、`disk.whose` | [→](concepts/fleet.md#c165) |
| 166 | 进程脚本解析 | `worker.pure.script_arg`、`ka.sh` `ka_procs` | [→](concepts/fleet.md#c166) |
| 167 | 固定配色分配 | `config.PALETTE`、`config.PRIMARY_PALETTE_SIZE` | [→](concepts/ui.md#c167) |
| 168 | 页面渲染、轻壳启动与静态资源 | `web_assets.WebAssets`、`tools/gen_web_meta.py`、`web_boot.js` | [→](concepts/ui.md#c168) |
| 169 | 页面租期文字与剩余时间格式化 | `leaseLeft`、`leaseSoon`、`leaseRem`、`leaseText` | [→](concepts/ui.md#c169) |
| 170 | 悬停提示与双页 KPI 明细抽屉 | `TIP` / `placeTip` / `viewBand` / `showTip` / `pinTip` / `flashTip` / `hideTip` / `tipCheck` / `tipBind` | [→](concepts/ui.md#c170) |
| 171 | 工作台导航 | `isAdminView`（common.js）、`navModel` / `addHostItem` / `canAddHost` / `tabbarDefaults` / `tabbarCatalog` / `tabbarSlots` / `tabbarEditAct` / `projPop` | [→](concepts/ui.md#c171) |
| 172 | 前端路由、历史记录与抽屉底页叠加 | `nav` / `route` / `parsePage` / `parseDrw` / `pageHref` / `baseRoute` / `BG` / `closeDrw` | [→](concepts/ui.md#c172) |
| 173 | 测试多主机夹具与隔离缝 | `tests/fixtures.Hosts`、`touch_changed`、`no_host` | [→](concepts/core.md#c173) |
| 174 | 测试看板鉴权与离线按身份预览 | `tests/fixtures.make_token` / `login` / `bearer_opener` | [→](concepts/core.md#c174) |
| 175 | 部署判定、计划重启、业务核对与运行异常提取 | `tools/deploy.py`、`deploy._claim` / `planned_restart` / `crash_errors` | [→](concepts/core.md#c175) |
| 176 | 主机其他项目聚合负载提示 | `worker.pure.other_load`、`worker.pure.other_load_text` | [→](concepts/worker.md#c176) |
| 177 | 项目页主机 CPU 实时占用与时间线折线 | `collect._host_cpu`、`collect._add_hourly` | [→](concepts/worker.md#c177) |
| 178 | 主机分类、传输模式 | `config.TRANSPORT_MODES` / `host_transport` / `is_agent` / `host_platform` / `host_share` / `share_host` / `is_standalone` / `host_owner` / `is_personal_host` / `is_public_standalone` / `host_shared_users` / `host_kind` / `host_ssh_key` / `home_key` / `shell_path` | [→](concepts/worker.md#c178) |
| 179 | 独立主机目录防污染边界 | `worker.pure.sensitive_root_reason` / `rewrite_queue_env` / `external_run_dirs` / `standalone_root_inside` / `standalone_root_hint` / `project_fence_paths` / `realpath_user_prefix` / `user_fence_inside` / `standalone_project_root` | [→](concepts/worker.md#c179) |
| 180 | 临时主机 | `ephemeral.py`、`labmon_ephemeral._LogTailer` / `_read_log_chunk`、`users._ended_view` | [→](concepts/colab.md#c180) |
| 181 | GPU 主机的保底 CPU 核 | worker `job_ngpu`、`snap_ngpus`、`gpu_cpu_reserve` | [→](concepts/worker.md#c181) |
| 182 | 独立主机跨机历史转送与隔离 | `overview._keep_usage` / `overview._hist_payload` / `worker_history.resource_history` | [→](concepts/worker.md#c182) |
| 183 | 临时盘与工作盘准入闸门（含滞回） | `worker/measure.py` `tmp_limits` / `MeasureMixin.disk_events` | [→](concepts/worker.md#c183) |
| 184 | 独立主机本地工作盘扫描、成员分组 | worker `worker/disk.py` `WorkDisk` | [→](concepts/access.md#c184) |
| 185 | 自管本地缓存/临时目录清理 | `Worker.expire_scratch`、`Worker._clear_scratch` | [→](concepts/worker.md#c185) |
| 186 | 外部主机双入口配置 | `exthost.py`、`account.js` | [→](concepts/fleet.md#c186) |
| 187 | 逐卡显存估算、归属与外部占卡 | `worker.amd.process_rows` / `worker.keepalive.gpu_owners` / `worker.measure.unacct_vram` | [→](concepts/worker.md#c187) |
| 188 | WSL2 环境检测与 `/mnt/[a-z]/` 9p 路径预警 | `worker/pure.py` `is_wsl_mnt` / `wsl_mnt_warn` | [→](concepts/worker.md#c188) |
| 189 | 组员服务器自动接入、他人私有机隔离 | `domain.host_access`、`config.check_fleet_manage` / `member_manage_state` / `member_host` / `member_owner` / `host_owner` / `is_personal_host` / `host_shared_users` / `host_kind` / `is_other_member_auto` / `is_other_private_host` / `own_hosts` / `project_host_for_owner` / `stopped_blocks_relaunch` / `relaunch_state` / `set_fleet_holder` | [→](concepts/fleet.md#c189) |
| 190 | macOS 轻量 POSIX 采集回退 | `worker/common.py` `posix_fallback_ok` / `parse_lstart` / `parse_boottime` / `MACOS_RESERVE_CPUS` | [→](concepts/worker.md#c190) |
| 191 | 任务绑卡环境变量、ROCm 物理卡与 MPS 单逻辑卡互斥 | `worker/measure.py` `gpu_table` / `mps_gpu` / `accel_kind` / `recover_binding` / `accel_env` | [→](concepts/worker.md#c191) |
| 192 | 项目页多主机/多卡调色板 | `CC`、`HIST_MAP`、`summaryChart`、`clipTipLines` | [→](concepts/ui.md#c192) |
| 193 | 受控队列读写 API、路径围栏 | `storage.project_dirs` / `project_fence`、`queuectl._check_registered` / `joint_fences` / `_converted`、`api._worker_pool_fit` | [→](concepts/worker.md#c193) |
| 194 | 项目级「可用算力范围」动态求值与管理入口 | `projects.compute` / `compute_scope` / `compute_view` / `check_compute_target` / `set_compute` / `replace_compute_host` | [→](concepts/pool.md#c194) |
| 195 | 全站分段进度条与主机页实测/记账竖标分离 | `segBar` | [→](concepts/ui.md#c195) |
| 196 | GPU 竖柱阵列（组内页）与全站唯一主机卡片 | `gpuTiles`、唯一主机卡 `hostCard` + `hostGpuBlock` | [→](concepts/ui.md#c196) |
| 197 | worker 跨平台薄 OS 适配层 | `worker.pure.is_abs_path`、`norm_path`、`worker.osutil`（含作业文件描述符上限 `job_nofile`） | [→](concepts/worker.md#c197) |
| 198 | 出站 HTTPS Agent 通道 | `agent.start_guide`、`labmon_agent.main` / `_install_service`、`config.TRANSPORT_MODES` / `host_transport` / `is_agent` / `share_host`、`labmon_agent._prefer_console_python` / `_run_child` | [→](concepts/worker.md#c198) |
| 199 | HTTP 契约、缓存、查询与投影 | `serve._ver_cache_load`、`users.overview_live`、`http_contract`、`http_views`、`http_project_views`、`domain.project_view` | [→](concepts/core.md#c199) |
| 200 | 看板内嵌两层使用说明 | `overview_js/help.js`（`helpTip`） | [→](concepts/ui.md#c200) |
| 201 | 前端版本指纹与长驻页面安全自动刷新 | `config.UI_VERSION_HEADER` | [→](concepts/ui.md#c201) |
| 202 | 共享队列：逻辑身份、逐行认领 | `worker.pure.ROOM_JOB`、`queuectl.py`、`worker.queue.claim_try` / `joint_current` / `settle` | [→](concepts/pool.md#c202) |
| 203 | 组内页池类 GPU 卡数配额核算与开新可用性 | `fleetboot.server_gpus` / `_clone_gpu_info` / `pool_avail_gpus` / `quota_usage` | [→](concepts/fleet.md#c203) |
| 204 | 页面局部 DOM 差异更新与记录按天对齐 | `morphHtml` | [→](concepts/ui.md#c204) |
| 205 | 总览任务卡行数折叠上限与必显行置顶 | `tkFold`、`tkMore`、`TK_WAIT`、`TK_RUN`、`tkPinW` | [→](concepts/ui.md#c205) |
| 206 | 服务端热表内置 SQLite（WAL）混合存储与迁移 | `labmon/store.py`、`project_events_sig` | [→](concepts/core.md#c206) |
| 207 | 新用户上手引导、未接本机轻提示 | `account.js`（`aiOnboardPrompt`、`aiPromptBox`）、`common.js`（`activeCliTokens`、`hasActiveCliToken`） | [→](concepts/ui.md#c207) |
| 208 | 工作台滚动容器 | `pageScroller`、`scrollDrawerTo`、`frameFit` | [→](concepts/ui.md#c208) |
| 209 | 调 `par` 提示 | worker `forecast.par_hints` | [→](concepts/worker.md#c209) |
| 210 | 同盘选池、域与联合清单资格、撤权 | `queuectl.per_host_ready`、 `worker.pure.DOMAIN` / `is_shared_host` / `is_source` / `source_host` / `source_of` / `joint_meta`、`pool.submission_target` / `_submission_group` / `Submission.verify` / `joint_ready` / `joint_eligibility`、`expand.preview` / `apply` / `tick`、`joint._exchange` / `register` / `reg_rows` / `remove_locked` / `change`、`worker.queue.joint_left` | [→](concepts/pool.md#c210) |
| 211 | 主机能力模型、功能需求声明 | `labmon/caps.py`（`host_caps`、`caps_of_entry`、`host_runtime`、`FEATURE_NEEDS`（含 `per_host1`、`scratch1`、`rocm_gpu`）、`supports`、`host_tags`、`CAP_PROFILES`、`host_unsupported`、`render_caps_matrix_md`） | [→](concepts/fleet.md#c211) |
| 212 | 任务统一只读环境变量 | `worker.pure.TASK_ENV_KEYS` / `COLAB_TASK_ENV_KEYS` / `task_env` / `apply_task_env` | [→](concepts/worker.md#c212) |
| 213 | 统一主机传输适配层与唯一远端队列操作模块 | `labmon/link.py`、`lan.targets` | [→](concepts/worker.md#c213) |
| 214 | 前端主机展示原语 | `common.js`、`hostCard` / `hostGpuBlock`、`hostDrawer` | [→](concepts/ui.md#c214) |
| 215 | 全站统一存储展示组件 | `storage.js`（`storageBar`、`storageTrendSvg`、`storageOverviewCard`、`driveOwnerCard`、`driveTab`、`colabDriveResRow`、`colabDriveDrawer`） | [→](concepts/ui.md#c215) |
| 216 | 排队去重、单池投影、时长与硬件阻塞 | `pool.limit_context` / `collect._joint_limits` / `_no_consumer` / `worker.plan_view.row_key` / `joint_versions` / `_summary_valid`、`plan_view._handoff` / `QueueRows`、`pool.pool_queue_all` / `_visible_count` / `joint_capacity`、`worker.pure.joint_spec` / `wait_state` | [→](concepts/pool.md#c216) |
| 217 | Linux 看板进程 glibc 内存回收与 64 MiB arena 自诊 | `service.DEFAULT_MALLOC_ARENA_MAX` / `unit_text` / `_unit_has_arena_limit` | [→](concepts/core.md#c217) |
| 218 | 单容器多卡模型并行运行时与异构混池调度收口 | `worker.pure.effective_excl` / `card_fit_rank` / `host_fit_rank` / `ANTI_FRAG_WAIT_S` / `shared_wait_tier` / `ext_other_vram_mb` / `ext_busy_cards` / `idle_gpu_cards` / `cfs_exempt_lane` / `SHM_MIN_GIB` / `shm_small_warn` | [→](concepts/pool.md#c218) |
| 219 | 多卡主机与模型并行 GUI 展示 | `collect._enrich_job_gpu`、`pool.idle_capacity`、`IdleCapacity.match`、`common.js:gpuModelSummary` | [→](concepts/pool.md#c219) |
| 220 | 升格入池组内 SCM 常驻主机识别与续租/worker 善后链路 | `config._host_fleet_match_kind` / `host_for_fleet_server` / `fleet_server_for_host` / `promoted_fleet_host` / `is_promoted_fleet` / `fleet_host_id` / `is_scm_slot` / `is_fleet_worker_managed` / `is_scm_managed_host` / `host_platform` | [→](concepts/fleet.md#c220) |
| 221 | 看板时刻、预算与冻结时钟 | `labmon/util.py` | [→](concepts/core.md#c221) |
| 222 | 目标池自动抢卡状态机、多档位阶梯升级 | `labmon/fleetgrab.py`、`fleetgrab.js` | [→](concepts/fleet.md#c222) |
| 223 | 项目永久累计卡·时与 CPU 核·时统计与展示 | `store.py` `project_totals` | [→](concepts/core.md#c223) |
| 224 | 前端轻量自绘单选筛选菜单 | `common.js` | [→](concepts/ui.md#c224) |
| 225 | 本机 Colab CLI 与受管控制内核 | `colab_cli.py`、`colab_sync.py`、`colab_relay.build_colab_argv`、`colab_kernel.py`、`colab_kernel_ledger.Ledger.budget` / `creation_wait`、`colab_kernel_runtime.execute_request`、`colab_cli.kernel_budget_wait` | [→](concepts/colab.md#c225) |
| 226 | Colab 纯 Python Google Drive OAuth 与本机授权生命周期 | `drive_oauth.save_local_token` / `commit_local_refresh` / `clear_local_token`、`colab_drive.DriveAuthProvider`、`colab_drive_setup.DriveSetup`、`colab_drive_sync.py` | [→](concepts/colab.md#c226) |
| 227 | 统一 Colab 池模型 | `colab_pool/`、`ephemeral._subscription_cycle`、`store.py`、`storage.js:ephEndedMeta` | [→](concepts/colab.md#c227) |
| 228 | Colab 抢卡、供给代次、心跳与会话授权 | `agent.provider_record_heartbeat`、`colab_pool.provider._sample_order`、`colab_cli.new_refused`、`labmon_agent._win_task_error`、`colab_host.ProviderLocalState`、`colab_host._has_session_fields`、`ColabHostDaemon._session_activity` / `_is_owned_locally`、`AutoSync.blocks_launch_check`、`colab_pool/model.py`（`normalize_colab_targets`、`COLAB_ACCEL_SPECS`、`session_key`、`session_index`、`missing_identity`、`anonymous_baseline`、`conflicting_anonymous_sessions`、`is_pool_owned_session`、`session_changes_blocked`）、`colab_pool/reservations.py`、`grab._handle_launch_worker_ack` / `_retry_launch` / `_retry_unstarted_launches`、`provider.launch_action` / `launch_followup` / `launch_probe_delay` / `launch_unstarted`、`sessions.confirm_missing_sessions`、`store.launch_reserved` | [→](concepts/colab.md#c228) |
| 229 | Colab 池互信热卡连续复用 | `provider.launch_proved` / `unstarted_ready` / `launch_conflict` / `leases.settle_unstarted_launch` / `attempts.py` / `card_lifecycle.transition` / `guard.recover_idle_holds_in_tx` / `guard.can_restart_idle` / `guard._idle_inflight` / `model.idle_session` / `recovery.py` / `ephemeral.cancel_recovery` / `colab_vm_guard.recovery_protected` | [→](concepts/colab.md#c229) |
| 230 | Colab 池成员权重、公平选单 | `colab_pool/schedule.py` / `pools.py` | [→](concepts/colab.md#c230) |
| 231 | Colab 池并发探测 | `colab_cli.classify_error`、`colab_pool/grab.py`、`grab_policy.py`、`grab_history.py` | [→](concepts/colab.md#c231) |
| 232 | Colab 供给健康与释卡 | `sessions._inspect_launching_in_tx`、`provider.queue_launch_probe` / `launch_holds` / `_launch_alerts`、`colab_cli.probe_fields`、`pools.launch_diagnostics` / `project_launch_card`、`views._project_launch`、`colab_pool.guard.release_permit` / `stats_health_view`、`model.stop_kind`、`colab_vm_guard.py`、`core.js:colabSupplyMeta` / `colabStatsHealthMeta` | [→](concepts/colab.md#c232) |
| 233 | Colab 池成员邀请确认制 | `colab_pool/sharing.py`（`HOST_PROTOCOLS`、`host_report`、`capabilities`）、`colab.js`（`colabDriveSetupMeta`、`colabDriveShareMeta`） | [→](concepts/colab.md#c233) |
| 234 | Colab 池三段 Drive 同步与回执确认 | `drive_plan.py`、`attempts.attempt_origin`、`sync._assignment_plan`、`AutoSync._authorization_failure`、`colab_drive.run_remote_drive_action`、`attempts.rollback_prepare`、`sync.reconcile_cancellations`、`colab_vm_guard._cancel_prepare`、`colab_vm_isolation.cancel_proven`、`colab_sync_receipts.CANCEL_ERRORS` | [→](concepts/colab.md#c234) |
| 235 | 全站唯一共用可拖动时间轴组件与统一抢卡巡检间隔 | `common.js`，公共样式 `overview.css` | [→](concepts/ui.md#c235) |
| 236 | 全站唯一 4 档浅深主题控制器 | `common.js`，首屏防闪白内联 `<script id="theme-init">`，样式驱动 `:root[data-theme="dark"]` + 无 JS 降级 | [→](concepts/ui.md#c236) |
| 237 | 离线测试运行器 | `tests/run.py`、`tests/sizes.py`、`tools/local_slot_pool.py` | [→](concepts/core.md#c237) |
| 238 | 全站公告、系统横幅、公告推送 | `announcements.change` / `announcements_view` / `cache_sig` / `push_due`；`cli_notice.hint` | [→](concepts/ui.md#c238) |
| 239 | Colab 物理租约 | `colab_pool/leases.py` / `billing.py` | [→](concepts/colab.md#c239) |
| 240 | 主机维护 | `hostmaint.py`、`pool.maintaining`、`winmaint.py`、`common.js:hostMaintState` | [→](concepts/fleet.md#c240) |
| 241 | PR 自动请审与进度监听 | `tools/codex_auto_review.py` 的 `is_review_request` / `is_codex_bot_login` / `parse_codex_review_state` | [→](concepts/core.md#c241) |
| 242 | 按存储域绑定成员目录与账号代次 | `storage.resolve_member_dirs` | [→](concepts/access.md#c242) |
| 243 | 多域磁盘与目录树 | `disk.storage_tree`、`users.storage_views`、`api.disk_query_result` | [→](concepts/access.md#c243) |
| 244 | 公共资源查询与待清理 | `worker.pure.public_refs`、`disk.keep_public_refs` / `mark_cleanup` | [→](concepts/access.md#c244) |
| 245 | 语言偏好与词典分包 | `labmon/i18n.py`、`common.js:t` | [→](concepts/access.md#c245) |
| 246 | 主机探针磁盘缓存清理与采集代际/新鲜度护栏 | `state.clear_host_probe_cache`、`collect._load_last_probe` | [→](concepts/fleet.md#c246) |
| 247 | 工作台有界项目页 iframe LRU 缓存 | `app.js`（`MAX_PROJ_FRAMES`、`FRAME_SNAP`、`sendFrame`） | [→](concepts/ui.md#c247) |
| 248 | 项目空闲核对与同机公共采样 | `collect.run_probe` / `_host_sample` / `_idle_inputs`、`agent.probe_for_project` | [→](concepts/core.md#c248) |
| 249 | 内网只读诊断与脱敏 | `diag.system_diag`、`projection_diag`、`host_diag` | [→](concepts/core.md#c249) |
| 250 | 项目人工介入待办、定级、消警和补推 | `escalate.change` / `rows` / `_deliver` | [→](concepts/core.md#c250) |
| 251 | 运维代操作授权、确认与结果追踪 | `maintenance.MaintenanceContext` / `preview` / `execute` / `status` / `recover`、`joint.maintenance_grant`、`queuectl.retry_registered`、`store.save_maintenance` / `maintenance_rows`、`records.maintenance_event` | [→](concepts/access.md#c251) |
| 252 | 静态门禁的导入图、函数复杂度与文档预算 | `tools/import_graph.py`、`tools/complexity_gate.py`、`tests/test_doc_budget_ratchet.py` | [→](concepts/core.md#c252) |

## 现有的兼容代码

- 联合清单旧摘要仅含代次和待办摘要。旧 worker 与快照退出且控制版本可核实时，可删 `worker.plan_view._joint_match` 的旧格式校验。

- 本机部署核实旧看板缺重启登记路由并确认空闲后升级。旧服务未返回 `crash_errors` 时只核对 Traceback。全量升级后可删 `tools/deploy.py` 的 `_legacy_board` 和 `_log_delta` 中的旧服务分支。

- 旧 worker 用 `win_deadlock` 上报位置窗口死锁，探针和 `wait --job` 继续按该标记识别受阻的窗外行。旧写端与快照退出后可删位置死锁的兼容说明，保留成组无法共同入窗的判定。
- 旧 worker 无 `fair_scope1` 时不启用互通。旧 `current`、单元回执和四、五、八项 `share.run` 缺资格时，只认能确认的普通项目。旧池未写代次只匹配无代次历史。全部写端升级、旧任务结束且历史退出 30 天窗口后可删资格回退。存量池补齐代次并度过历史窗口后可删无代次匹配。
- 旧池编辑器和锚定主机省略默认权重，写回保留管理员已设的 1。两处编辑器均能显式区分 1 和移除后可删 `preserve_ones`。

- 旧 `usage.jsonl` 缺 `pool` 时，`Worker.hist_share` 池内仅接纳当前成员机近 7 天缺键行，池外仍接纳。旧写端退出满 7 天后可删。旧同伴快照缺 `share.pool` 按主机范围判，升级并过期后可删。

- 旧供给端无端点的在途创建由 `ProviderLocalState._load` 恢复 `cli_succeeded`，待完整列表确权。旧令牌属第 0 代，旧守护疑似缺卡暂缓确认。旧申请、令牌、守护及备份退出后可删。

- 旧 `wait.dt` 是相对末时刻的秒偏移。`store._wait_parts` 还原旧点，`page_js/timeline_model.js` 的 `evMaxWaitDt` / `waitHitsIn` 按偏移索引和精确裁剪。旧写端退出、存量数据滚过 30 天且备份恢复窗口关闭后可删这三处偏移分支。

- `waits.blocked_versions` 将旧版 `escalated_blocked` 列表视为配置版本未知。存量项目及可恢复备份均已写回新版回执后可删列表转换。

- 升级前遗留的未取消 `card["recovery"]` 在巡检确认原正式成员明确不存在时补登记取消；历史恢复记录结清后可删该兼容补登分支。

- `WorkDisk.summary` 对缺 `ext_devs` 的旧扫描索引按挂点合并。存量工作盘索引刷新并过冷备保留期后可删。

- `overview._same_host_storage` 仅对未命名域的旧集群快照按缺省工作根补判。缺 `data_root` 的快照滚出后可删此分支。

- 联合清单在看板索引中保存登记时的实际状态目录。旧索引缺少 `state` 时按现有环境解析，环境文件已删时只能核对默认目录。旧登记全部移除后可删此兼容。
- `queuectl._target_dirs` 兼容旧共享盘工作子目录和模板。旧盘迁入命名域并核实目录后可删子目录分支。`_registered_work_root` 只认独立机同机、本人项目的现有登记，旧登记全部退出后可删。

- 存量账号缺 `uid` 时仅在首次确认目录时补写。所有在用账号及可恢复备份均含代次后可删补写分支。旧计量键 `dirs` / `quotas` 按原名读写，旧文件和备份均已迁到 `owners` / `limits` 后可删键名兼容。

- 旧版 `.sync_state.json` 的错误缺少 `err_retryable` 或 `ckpt_err_retryable` 时按不可重试处理。旧实例全部退出后可删缺字段兼容。

- 只读备机可能仍为 SQLite v5/v6。`queue_ls` 经 `store.has_queue_gpu` 投影空默认值，所有备机与可恢复备份升级到 v7 后可删缺列分支。

- `model._norm_colab_grab` 处理 Colab 旧池 `:hm`、`-hm` 的冷却、瞬态计数和资格限制。G4、H100 因误传 `--high-mem` 丢弃旧键，保留原有 `:std`。L4、v5e1、v6e1 并入 `:std`，冷却取较晚时刻，计数取较大值。各池写回新键且旧申请全部结案后可删。
- 旧 `provider_state.grab.concurrency_mode` 兼容 `"manual"`/缺失：`_norm_colab_grab` 规范为 `"auto"`，只读暂输出 `"auto"`，写拒非 `"auto"`。存量写回且外部不再依赖后可删。
- 无显式撤销协议的存量看门狗全部换租后，可删 `labmon_ephemeral._cancel_capability` 的历史摘要表、`_compat_update`、`colab_vm_guard.compat_cancel` 和供给端、看板的兼容授权分支。
- 旧版单槽 Guard 的 `cancelled_prepares` 只存尝试号。`_cancel_prepare` 首次写入时转为按代记录，旧实例全部换租后可删列表转换。
- 旧自动同步计划缺原任务号时，`reservations._preserve_delivery_ids` 删队前从外键补齐；单槽核租约指向，拼卡核槽租约；缺目录号仍核绑定代次。旧尝试结清、迁移完且不恢复旧备份后可删。
- `model.stop_kind` 识别旧超时停卡文案（见 colab.md#c232，结清后可删）。
- `agent.py` 对缺少 `unreconciled_since` 的旧供给健康记录从下一次有效未对账心跳起算；存量状态和备份全量写回且旧供给端退出后可删缺键回退及旧端完整清单保留阻塞分支。`provider._advance_supply_alert` 对缺恢复锚点的旧提醒沿用首次巡检时刻，旧摘要写回且备份退出后可删回退。
- Colab 旧账缺原始在线实例采样。`billing._replay_windows` 跳过这类窗口，避免用当前实例追溯历史。旧窗口全部早于活动尝试后可删。
- `failures.remember` / `_bind_legacy_failures` 为裸键和无目录时间键保存清单、任务、目录和标记证据。旧裸键还要求失败行唯一，已知清单不按车道编号或同名任务回退。精确时间直接比对，旧探针校时舍入每侧最多 0.05 秒。旧时间键按截断的秒区间匹配。裸键缺标记时间且两次日志结束秒相同时，兼容同秒写标记或标记先于日志不超过一秒。`failure_aliases` 把迟到回执归到原事件，`failure_migrations` 随渠道回收。旧快照和等待状态迁完、旧探针全部退出后可删上述兼容。

- 旧 worker 无 `gpu_s`。队列和单元接管由 `resume_use` 按旧卡数乘已跑有效秒数衔接，旧 `share.run`、`shared_room` 维持原字段回退。所有 worker 升级并结束旧任务后可删这些状态回退。旧用量行无法重建同卡采样，`hist_share`、`store`、`gpu_mine` 在旧行退出历史窗口、备份恢复范围和所有旧上报来源后可删回退。已结算累计不改写。

[AGENTS.md「一个概念只有一处实现」第 3 条](../AGENTS.md#一个概念只有一处实现硬约束)允许暂留、到期即删的兼容代码（均已对照源码核实在用；删代码时同步从此表删除）：

- `push.load` 忽略旧个人推送配置中的 `[session]` 和 `mute` 里的 `session_action`，存量文件全部重存后可删旧静音项过滤。历史 `session_notify` 仅供查询，沿用收件人隔离和脱敏规则，旧记录及可恢复备份过保留期后可删。

- 旧 worker 缺 `plan_meta` 时由 `worker.plan_view._candidate` 按整份计划合成版本，缺私有行索引时不猜测对应关系。所有 worker 升级并刷新旧快照后可删旧版合成与无车道时的等待时刻回退。
- 旧 worker 将续租排空视作永久截止。`plan_view.clean_renew_lane` 统一清理旧推演的截止原因，所有 worker 升级并刷新快照后可删此函数及代推清单匹配，保留等待状态投影。
- 主机分组折叠由 `overview_js/core.js` 的 `poolFold` 统一读写。总览和主机页首次操作前沿用 `tblPoolFold`，两页都已写入独立偏好后可删旧键回退。
- 混版期 `worker.pure.decode_room_job` 旧 13 列位置数组读取分支：所有受支持读取端（含可回退版本）均支持字典格式后才切换写端，待最后受支持的旧 worker 退出且旧备份恢复窗口关闭后删除。
- 2026-12-27 项目页旧快照缺 `hosts[].cpu` 回退（`page_js/core.js` `cpuView` 回退 `h.cpu_pct` / `cgroup.cpu_quota`）与旧状态缺 `cpu_h` 回填（`collect._long_term`）：活跃项目采过一轮新快照即不再产生，2026-12-27 后可删。
- 2026-12-28 人员页 30 天用量汇总跳过旧算力池借用方（`fleetview._by_person` 跳过 `POOL_LABEL`）：旧 `hours/*.jsonl` 滑出 30 天窗口即 2026-12-28 后可删。
- 2026-12-28 `relaunch.json` 兼容读旧版纯浮点时间戳（`overview.relaunch`）：新版本写入 `{t, rc, err}`，下次拉起或清冷却即覆盖，2026-12-28 后可删。
- 2026-12-18 `boot.json` 旧 `off` 迁 `dropped` 迁移（`fleetops.migrate_off` 与 `serve.Fleet.tick` 调用行）：主看板组内探测跑过一轮即完成，最晚 2026-12-18 删除。
- 2026-12-18 worker 状态旧字段 `shared_pool` 与缺 `shared_scope` 回退（`worker.pure.consumes` 两处分支）：各台 worker 升级重拉起写过一轮状态即不再产生，2026-12-18 后可删。
- 2027-01-31 Colab Drive 旧格式无 `_manifest.json` 断点目录兼容回退（仅手动指定目录时，`colab_drive_sync.action_pull` 在无 `_manifest.json` 且无 `generations/` 时排除 `generations/` 遍历下载）：存量旧断点目录全部迁移为带 `_manifest.json` 的 generation 布局后于 2027-01-31 后可删。
- 2026-12-18 `sched.json` 缺 `claim` 时按 `pool` 领自己池共享清单（`Worker.shared_sources` 的 `"claim" not in pol` 分支）：看板写过一轮新 `sched.json` 即不再产生，2026-12-18 后可删。
- 2026-12-21 总览 `localStorage` 旧单键清理（`overview_js/home.js` `clearLegacyHomePrefs` 清除 `homeHostMode` / `homeTlOpen`）：2026-12-21 后可删。
- 2026-12-20 临时主机历史状态只读兼容（`ephemeral._strip_legacy_queued`、`_legacy_shared_flags` 与 `_norm_jobs` 保留历史 `with_host`/`with_gpu` 标志）：滤除旧并行记录残留 `queued` 行并屏蔽共享峰值，满 `PURGE_S`（7 天）清理后于 2026-12-20 后可删。
- 2027-01-15 服务端历史 JSONL 自动无损迁入 SQLite（`store.migrate_events` / `migrate_hostlogs` / `migrate_usage` / `migrate_history` / `migrate_all`、`serve.start_migrate`、`backup.restore` 自动迁移与 `backup._write`/`store.is_legacy_file` 跳旧文件）：全节点迁移归档为 `*.migrated` 并过冷备保留期后于 2027-01-15 后可删。
- 2027-01-10 worker `usage.jsonl` 历史行缺 `c_spans` 自然衰减兼容（`worker/sched.py` `hist_share`/`usage_cuse` 回退 `[t0, t1]`，以及 `overview.sched_view`/`sched.js` 回退 `share.use`/`use_sum`）：旧行滑出 30 天窗口且 worker 升级后于 2027-01-10 后可删。
- 2026-12-22 项目页共享车道缺 `lane.consumers` 回退（`page_js/core.js` `sharedOutageHosts`）：活跃项目采过一轮新快照即不再触发，2026-12-22 后可删。
- 2026-12-22 并行死依赖边类型兼容：`worker/deps.py`（`compute_dead_deps` / `dead_dep_closure`）与 `worker/pure.py:clean_dep_lane` 对未报 `deps2` 或缺 `da` 的旧元数据保守按 `"unknown"` 边处理；各机升级且旧夹具迁完后于 2026-12-22 后可删。
- 2027-01-10 worker `usage.jsonl` 历史行缺 `vram_card_peak` 均摊回退（`worker/sched.py` `_peak_val`/`peak_rows` 回退 `vram_peak / max(1, len(gpus))`）：旧行滑出 30 天窗口后于 2027-01-10 后可删。
- 2026-12-23 前端 `common.js:hostHoldSummary` 对缺 `status.room.hold_summary` 的旧/离线快照做只读脱敏规约兜底：旧静态快照滚出后于 2026-12-23 后可删。
- `disk._normalize_public_resource` 对旧版 `index.json` 快照中 `envs` 下缺 `symlink` 字段、`b == 0` 且非文档/数据后缀的非目录非外链项按同盘软链保留并补 `symlink=True`：各 worker 升级并刷新全部旧版索引后可删。
- 2027-03-01 历史未写 `platform_kind` 的旧升格入池 `hosts.toml` 兼容识别（`config._host_fleet_match_kind` 在未归还时按同 `(ssh, port)` 关联，`config.host_platform` 反查 `hosts.toml`）：存量已升格条目均补齐 `platform_kind = "scm"` 且同 `id` 后可删。
- 2027-06-01 历史旧色板与中性灰 `#888780` 迁移兼容（`config.LEGACY_GRAY_COLOR` / `is_legacy_gray`、`config.LEGACY_PALETTE_MAP` / `migrate_palette_color`、`common.js:_LEGACY_PALETTE_MAP`）：`colors.json` 与 `disk/state.json` 迁入新色板并过冷备保留期后可删。
- 旧跨池意图由 `_normalize_fallback` 还原作业名与尝试后缀，缺 `target_gpus` 按池上限预留，`_match_fallback` 核实后计实占；旧回迁缺原机快照时 `_retire_recovery_origin` 与 `_bound_known_id` 核实，无法核实则保留原机。旧意图与回迁结清且冷备过期后可删。

- `auto_recover.json` 失败的 `tried` 缺 `submit_sent` 时硬熔断（`domain.fleet_lifecycle._is_submit_hard_tripped`）。各节点已写新格式、旧记录滚出且已过 2027-06-01 可删。
- 单池 `grab.json` 任务缺 `targets` 时归一化（`fleetgrab._normalize_task` 回退 `target_pool`/`target_spec` 补单元素 `targets`）：旧单池任务均结束并滚出 `MAX_HISTORY=100` 且已过 2027-06-01 可删。
- 个人 Colab JSON 迁入 SQLite v5 单人池（`colab_pool.pools.ensure_migrated`、备机只读 `_read_legacy_provider_state`），原 `ephemeral/users/<user>.json` 改名 `*.migrated`。全节点迁完、过冷备保留期和 2027-06-01 后可删。
- `colab_pool.model._restore_start_binding` 恢复旧单槽预约身份，既有投递标未知。预约结清且冷备无旧记录后可删。
- Colab 旧让位记录滚出历史后可删 `grab_history.LEGACY_NOTE` 匹配。
- 旧版抢卡锁创建与排空同刻，覆盖已有自动预备时保留原创建时间。迁移仅删除纯锁，叠加锁恢复软截止。旧版抢卡在 `res` 写入的 `drain_reason=grab` 全部结清后，可删 `renew.lock_drain` 中先加独立锁再撤旧锁的迁移分支及已停机清理 `forget_stopped_grab`。
- 抢卡配置缺 `interval_s` 时只读回退（`fleetgrab.normalize_grab_settings` 与前端 `common.js:grabIntervalNormSec` 依次回退 `min_s` / `min_min * 60` 并钳位至 `[15, 3600]`）：存量 `grab.json`、SQLite `colab_pools` 与离线旧快照均重存单一 `interval_s` 格式并过冷备保留期且已过 2027-06-01 可删。
- 旧 `overview/tell.jsonl` 可能缺 `quiet`。`waits.is_quiet_wake` 对缺字段的旧 `page:report:` 与不含 `skill` 更新提示的旧 `page:deploy:` 暂按纯信息通知处理；旧行滚出 7 天保留期后可删。
- 项目页本地视图偏好旧键 `labmon:<title>`（`page_js/core.js` `mkProjectStore` / `LEGACY_KEY`）在稳定项目 ID 与查看者作用域新键 `labmon:p:<id>[:u:<viewer>]:` 缺失时做一次性只读回退并迁入新键，不删旧键以免影响同名未迁移项目。所有活跃浏览器完成迁移后可删 `mkProjectStore` 与 `LEGACY_KEY` 回退分支，直接复用 `mkStore(KEY, ...)`。
