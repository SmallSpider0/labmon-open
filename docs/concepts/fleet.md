# 唯一实现口径：组内服务器、借用、平台操作与主机能力

返回 [唯一实现主索引](../concepts.md)。本页收录：组内机状态、租期与借用、平台操作与自动抢卡、保活守护、外部主机、能力模型、维护与探针缓存。

<a id="c9"></a>
### 9. 组内服务器状态 JSON 跨进程读改写

- **唯一实现（全量）**：`fleet.edit_state`
- **口径**：**组内服务器状态 JSON 跨进程读改写**：`op.json`、`boot.json`、`people.json` 可能被平台操作线程、HTTP 线程与 CLI 并发改写，统一经 `fleet.edit_state` 在跨进程文件锁内完成读改写。

<a id="c41"></a>
### 41. 上一台自用主机与新机续接项目

- **唯一实现（全量）**：`fleetboot.last_mine`；页面 `adoptSrc` / `adoptCard` / `adoptHint`（overview_js/project.js）
- **口径**：**上一台自用主机与新机续接项目**：`fleetboot.last_mine` 定位同池最近归还自用机，用于开机沿用端口与新主机页一键续接原有项目队列。

<a id="c52"></a>
### 52. 组内服务器状态文件与借用状态

- **唯一实现（全量）**：`fleet.state_file`、`fleet.borrowed`、`fleet.borrower`
- **口径**：**组内服务器状态文件与借用状态**：`fleet.state_file` 定位状态目录 JSON；借用中服务器由 `fleet.borrowed`/`borrower` 标识，用量归入借用人。

<a id="c54"></a>
### 54. 旧借用池配置残留校验

- **唯一实现（全量）**：`config.LEGACY_POOL_KEYS`、`config.check_legacy_pool`（`config.user_hosts`、`fleet.conf` 共用）
- **口径**：**旧借用池配置残留校验**：`hosts.toml` 残留已移除字段（`lend`、`lend_hours`、`borrow_pool`）时由 `config.check_legacy_pool` 直接拒绝并提示清理。

<a id="c55"></a>
### 55. 服务器持有人鉴权

- **唯一实现（全量）**：`users.need_holder`（`serve.Handler._own` 的 `fleet_srv` 调用）
- **口径**：**服务器持有人鉴权**：管理员直接放行，普通用户须已绑定组内人员且匹配目标服务器 `holder`（或自用机 `fleet.host_holder`）。

<a id="c56"></a>
### 56. 租期到期、组内有效启动时间同步、外租机截止与提醒档

- **唯一实现（全量）**：`health.lease_end`、`health.lease_deadline`（`LEASE_DEADLINE_MARGIN_S`）、`health.lease_due`；`fleet.effective_started`（`LEASE_BOOT_TOL_S`）、`fleet.lease_end`、`fleet.sync_started`
- **口径**：**租期到期、组内有效启动时间同步、外租机截止与提醒档**：组内机综合探针 `started`、新鲜 worker `info.started` 与 `boot.json["created"]`（跨期容差 `LEASE_BOOT_TOL_S`）算有效启动时间，续租/拉起/换人后经 `fleet.sync_started` 在 `state.json` 同锁内推进并清旧提醒。外租短租机（配 `lease_until` 的非 SCM 主机）自动下发提前 15 分钟的 `lease_deadline`；提醒按 24h / 6h 两档不补发远档。

<a id="c57"></a>
### 57. 持续异常推送、掉线/恢复判定、掉线原因文案与换容器检测

- **唯一实现（全量）**：共用状态机 `health.alert_step`，主机判定 `health.worker_alerts` / `_resource_hits` / `_oom_window`，采集巡检 `serve.collection_tick` / `overview.collection_notices`，摘要与回执 `health.alert_summary` / `overview._alert_notice` / `_alert_sent`；常驻主机 `health.link_step` / `link_quiet`，启动时的 SSH 瞬断提示 `overview._deploy_grace`（复用 `deploy.RUNNING`）；独立机离线静默 `config.host_quiet_offline`（复用 `users.is_external_host` / `caps.external_host_caps`，保留状态与事件，只过滤掉线、恢复通知及项目掉线告警）；推模式临时机 `ephemeral._online_deadline`；原因与正文 `health.host_down_why` / `host_down_event_msg`、`collect.host_down_alert`；换容器 `health.container_changed` / `container_step`
- **口径**：**持续异常推送与连通状态**：同一对象同一异常用 `health.alert_step` 判首次、升级、连续健康恢复与复发合并。调用方传入异常、健康或未核实，区分实际操作失败次数与采集轮数。worker 复用 `worker_slow`、`worker_on` 与 `relaunch_state`，资源停放只看 worker 上报的闸门与等待任务，保活复用 `ka_card_stuck`，容器 OOM 按计数增量或中断记录聚合。主机按机主和异常保存到 `overview/health.json`，共享盘与后台采集分别用 `disk_alerts.json`、`collect_alerts.json`。经 `serve._notify_group` → `service.notify` 仅对成功发送的收件人登记回执，恢复与当前权限取交集。门槛见[工作台](../workbench.md#系统通知与推送)。常驻主机（SSH/Agent）经 `health.link_step` 连续 ≥2 次且持续 `DOWN_S` 才判掉线（在途平台操作和启动后 90 秒暂停失败计数、离内网对 SSH 传 `None`），连续两次连通才恢复。组内机由 `fleet.notify_tick` 统一推掉线、恢复和租期，总览只记链路事件。管理员收全局通知，未入池持有人另收本机提醒。链路变化还由 `fleet._link_accounts` 按实际主机 ID 合并机主和活跃成员，排除管理员并去重。`overview._missing_file_notices` 按主机、项目和工作目录合并缺文件告警，无目录时用缺失原因。仅新鲜完整的 `waiting` 列表能清除旧记录。组内机平台操作善后时，保活步骤已确认 SSH 连通，复探成功即记恢复事件，免发重复推送。恢复后 30 分钟内再次掉线，仍记事件，合并本轮掉线和恢复推送。计划维护与主机排空、执行期按 `maint.until` 和 `maintenance_hosts(draining=True)` 静音。维护结束后首次确认仍掉线时补推一次，不重复记事件。个人独立机由 `overview.health` 按 `is_personal_host` 排除组内机与池机，用 `running_owner` 跨轮保留在跑证据。空载掉线只记事件，不占用后续中断的推送冷却。恢复摘要和连接恢复为 `info`。租期独立判定；推模式临时机走 `ephemeral._online_deadline`，二者仅在上层归并至 `host_down` 告警键。换容器由 `health.container_step` 识别。

<a id="c58"></a>
### 58. 平台操作、登录态续登、自动续租、异常停机拉起/平台故障待修、平台已停移除登记、自动运维设置与未登记作业登记/纳管

- **唯一实现（全量）**：续租窗口、候选、阶段组合与静默见 `domain.fleet_renew`，恢复排序、退避和提交守卫见 `domain.fleet_recovery`。`fleetops.run_*`（`OP_NAMES`、`run_sync`、`run_swap`、`run_merge`）、`_drop`（`config.remove_fleet_server`）/ `finish_drops` / `is_platform_stopped` / `can_remove_stopped` / `remove_stopped_server` / `_active_slots`、`fleetboot.OPEN_POOL_ONLY` / `ext_host` / `fetch_pool_specs` / `check_spec(strict=True)`、`platform.STOP_TIMEOUT` / `CLOCK_OFFSET_MAX_S` / `clock_offset` / `adjusted_submit_time` / `is_http_404` / `JobPage` / `JobInventory` / `job_inventory` / `jobs_truncated` / `unique_jobs` / `submitted_job_id` / `roles_ssh_ports`、作业解析与证据 `domain.fleet_jobs`（`parse_jobjson` / `from_detail` / `_job_active` / `_roles_state` / `_row_confirmed_stopped` / `_row_status_ambiguous` / `_job_failed` / `_is_unique_attempt_job` / `_is_capacity_refusal` / `stopped_evidence` / `stopped_matches` / `drop_pending`）、`fleetops.JobEvidence` / `_job_evidence` / `_fetch_submit_roles` / `_submit_time_check` / `_snapshot_before_submit` / `_prepare_submit_baseline` / `_send_submit_request` / `FAST_STOP_POLL_S` / `FAST_CAPACITY_RETRY_S` / `FAST_CAPACITY_RETRY_INTERVAL_S` / `MERGE_STOP_POLL_S` / `MERGE_CAPACITY_RETRY_INTERVAL_S` / `MERGE_TARGET_CAPACITY_RETRY_S` / `MERGE_SPEC_PROBE_DELAY_S` / `merge_preview` / `_merge_stop_concurrent` / `_merge_fallback_single` / `_merge_grab` / `reconcile` / `job_stopped` / `stop_job` / `submit_job` / `_note`；未登记作业登记与纳管 `fleetboot.known_people_names` / `infer_job_holder`、`config.add_fleet_server` / `add_mine_host`、`fleetops.SYNC_UNLISTED_DETAIL_LIMIT` / `_load_unlisted_row` / `_unlisted_detail` / `_unlisted_target` / `_record_unlisted` / `register_unlisted_server` / `adopt_unlisted` / `_clear_mine_overrides`；会话、续租与恢复判定 `domain.fleet_lifecycle`（`session_summary` / `renew_enabled` / `_same_period` / `_tried_mode` / `_fleet_low_load` / `_pending_grace_jobs` / `_same_down` / `_pending_recover_ids` / `_is_submit_hard_tripped` / `_is_unresolved_submit` / `_pending_fallback`）；登录态与无感续登 `platform.TransientError` / `retry_after` / `Client._open`、`fleetops.RELOGIN_BACKOFF_DELAYS` / `_classify_relogin_error` / `_record_relogin_backoff` / `session` / `probe_session` / `_auto_login` / `auto_relogin_tick` / `session_notices` / `reconnect`；自动续租 `fleetops.slot_pool_id` / `slot_auto_renew_enabled` / `_auto_renew_enabled_map` / `pool_draining_hosts` / `_renew_candidates` / `auto_renew_tick` / `domain.fleet_lifecycle._ignore_renew_lw`（空闲判定、续租执行与等待告警共用本地盘忽略策略）/ `fleetops._auto_renew_blocked_with_i18n`（`blocked` 保留说明，`blocked_quiet` 标记正常等待，前端统一由 `renewAlertMeta` 消费）/ `auto_tick` / `set_skip_renew`、`queuectl.graceful_stop_job`（`GRACE_STOP_CAP`）；异常拉起与平台故障待修 `fleetops._check_recover_owner` / `_interrupt_recover_batch` / `_fallback_intents` / `_match_fallback` / `_registered_fallbacks` / `handoff_registered_fallbacks` / `_handoff_fallback` / `pending_recover_submits` / `_recover_inventory` / `_recover_original_available` / `_charge_recovery` / `_refresh_recovery_origins` / `_retire_recovery_origin` / `fleetops.FAULT_RECHECK_S` / `RECOVER_RETRY_DELAYS_S` / `RECOVER_WAIT_POOL_DELAYS_S` / `RECOVER_FALLBACK_S` / `set_wake_hook` / `notify_overview_wake` / `_reset_recover_gate` / `_record_recover_backoff` / `_recover_slots` / `recover_priority_pools` / `next_recover_due_at` / `set_recover_policy` / `recover_view` / `_recover_plans` / `_send_recovery` / `_wait_submitted` / `_finish_recovery` / `_recover_upgrade` / `auto_recover_tick` / `run_recover` / `set_skip_recover` / `recover_defer_borrow_return` / `host_fault` / `_match_active_fault_job`、`platform.roles_port_ok`；自动运维写回 `config.set_fleet_auto`（`FLEET_AUTO_KEYS`）；页面 `RELOGIN_REASONS` / `reloginState` / `reloginBackoffText` / `safeTs`（common.js）、`sessionBar` / `homeSessionPill` / `reconnectBtn`（overview_js/app.js）、`renewChip`（overview_js/sched.js）、`skipBadge` / `slotAutoRenewOn` / `poolAutoRenewOn` / `skipRenewItem` / `skipRecoverItem` / `skipExemptionItems` / `platformFaultItem` / `canRemoveStopped` / `removeStoppedPop` / `removeStoppedItem` / `scmMoreMenu` / `isRecoverHardTripped` / `autoRecoverStatusText` / `autoOpsDrawer` / `RECOVER_PHASE_META` / `isRecoverLeasePaused` / `recoverCanUnfreeze` / `recoverPhaseMeta` / `recoverSyncOpsProgress` / `fopSkipRecover` / `recoverView` / `recoverProgressOf` / `recoverPolicyOf` / `recoverFallbackEligible` / `recoverProgressText` / `recoverPolicySummary` / `recoverProgressBar` / `recoverLeave` / `recoverDrawer` / `unlistedEligibility` / `registerPop` / `adoptPop` / `unlistedCard`（overview_js/fleetops.js）
- **口径**：**平台操作、登录态续登、自动续租、异常停机拉起/平台故障待修、自动运维设置与未登记作业登记/纳管**：自用与组内机共用 `fleetops.run_*` 串行操作通道。`fleetops._operation_receipt` 将人工续租、开关机、换人、换节点和合并回执限定给发起管理员。自动故障和熔断仍通知全体管理员。平台列表统一经 `platform.job_inventory` 做受控多页去重聚合（保留 `JobPage.truncated` 原始安全语义、防服务端重复返回首页并精确二次过滤名/池，开启 `pool_fallback=True` 时在带 `poolName` 未命中目标池行后受控回退一次仅按 `taskName` 查询并在客户端精确过滤）；单机状态由 `fleetops._job_evidence` 唯一判定，校验可靠 `known_id` 后优先调 `cli.roles(known_id)` 严守多角色三态转换（任一 `0/1/6` 判 `active`、非空全 `2/3/4/5` 判 `terminal`、空/404/缺或未知码/冲突判 `unknown`），原作业终态后再查受控列表排除同槽位人工重开的替代活跃作业，`run_sync` 同步写 `stopped_evidence` 并在 `_clear_stopped` 清除；`Client.stop()` 独立使用 `platform.STOP_TIMEOUT`（90 秒），`stop_job` 仅对 `Refused`/`AuthError` 撤销停机标记，遇 `TransientError` 保留 `stop_sent` 并直接转入轮询确认（优先 `roles(original_id)`、回退受控列表并容忍短暂网络抖动）；`run_renew` 与 `run_swap`（`swap`/`move`）在停旧前经 `_snapshot_before_submit` 提前采样完整基线（`before_inv`），停旧确认阶段采用单作业轮询 `FAST_STOP_POLL_S`（0.2 秒），确认停旧后直发 `submit_job`，经 `stopped_ids` 将 `stopped` 与 `submit_sent` 原子写入 `op.json`。`_stopped_handoff` 收到回执后再推进停旧步骤，换人、换节点同时执行 `_mark_off`；未获回执时补齐停旧记录与清理。`run_renew` 在停旧或提交前才占用本期唯一强续机会，保留提交前的防重提守卫。只读预检失败由 `domain.fleet_renew.force_preflight` 按 2、5、10 分钟退避，之后每次等 10 分钟，平台限流取更晚。平台池计数异步释放延迟导致的明确容量拒绝（`P.Refused` + `_is_capacity_refusal`）由 `_send_submit_request` 在短窗 `FAST_CAPACITY_RETRY_S`（4 秒，间隔 `FAST_CAPACITY_RETRY_INTERVAL_S` 为 0.15 秒，与合并共用两项间隔）内乐观重试（每次重试前复核主租约，严禁对结果未知异常重试）；`submit_job` 通过 `submitted_job_id` 过滤受影响行数与状态码等伪标量值，优先按返回 ID 核验并在未命中角色与列表时同轮自动回退至列表精确匹配（常规提交前后走 `pool_fallback`，抢卡以本地已知 ID 和本轮唯一作业名建立基线），彻底消除历史 >50 条假截断与返回伪 ID 卡死；`Client._open` 从 HTTP 响应 `Date` 头动态校准 `clock_offset_s`（超限或非法头忽略不覆盖），`submit_job` 与 `run_grab_reconcile` 共用 `platform.adjusted_submit_time` 与 `fleetops._submit_time_check` 校验时间窗，对带本轮唯一尝试 ID 后缀且通过新 ID、精确名/池与端口核验的抢卡作业允许跳过偏差下界并记录偏差说明。关机经 `_drop` 删登记并在 `boot.json` 留开机参数，未删净由 `finish_drops` 补删且 `_active_slots` 跳过自动续租/拉起。`run_sync` 统一为本账号下所有未登记运行中作业（上限 `SYNC_UNLISTED_DETAIL_LIMIT = 20`）按人手间隔只读补全连接详情与 `infer_job_holder` 推断持有人；内网管理员经共用复核/防重/落盘 helper 可一键「登记为组内服务器」（`register_unlisted_server` 写 `[[fleet.servers]]` + `boot.json` 并唤醒探活、不装 worker）或二次确认后「纳管为自用主机」（`adopt_unlisted`）。登录态探活与无感自动续登遇瞬态故障按二分退避自愈并节制提醒。算力池走四阶段优雅自动续租（池级错峰、`queuectl.graceful_stop_job` 优雅停）、组内走两段式自动续租，均支持按期「本期不续」豁免。异常停机自动拉起与故障待修统一由 `auto_recover_tick` / `run_recover` 驱动。`_GrabScheduler` 按 `next_recover_due_at` 唤醒，已标故障且可拉起时每 15 秒轻检，按上次核对时间轮转，每轮最多 8 台。普通失联随采集核对。`_reset_recover_gate` 只重置未提交状态，未决提交统一经 `_is_unresolved_submit` 拦截。`_check_recover_owner` 按 `lease.ident()` 检测切主，冻结已启用保底或有未完成恢复的登记，保留原提交证据。启动和巡检仅回收无活跃操作且明确未发送的准备占位。单作业拒绝只冷却本机。批内共用受控作业清单，`_BatchSpecs` 区分精查、粗列表与缓存补全，`fleetboot.charge_specs` 按规格扣减余量。先逐台经 `_send_submit_request` 落盘意图、复核租约、提交并记录回执，再经 `_wait_submitted` 确认和恢复服务。提交前容量不足或明确容量拒收可顺延，结果未明绝不重提。`pending_recover_submits` 为 `reserved_gpus_by_class` 和 `used_ports` 提供跨池在途预留，按尝试和作业 ID 去重。`_release_stopped_fallbacks` 统一核实 `tried` 和 `detached` 中的目标终态，释放预留并保留源机熔断。配额查询只读，主节点经 `handoff_registered_fallbacks` 补记已匹配的登记。提交前瞬态错误退避 2、5、10 分钟，满卡每 15 秒复查。`fleetops.recover_priority_pools` 由当前登记、在线证据与恢复状态计算原池优先权，逐档选池和提交前共用，不向 `grab.json` 复制故障任务。已由保底机接管的原机只走回迁，`fleetgrab.is_return_task` 识别仍指向原池的回迁单，排在普通抢卡前。[恢复策略](../api.md#故障恢复策略)绑定来源身份，原池固定，备选复用第 222 项的归一化、模板、配额和多档探测。新机就绪后经 `fleetgrab.create_task` 幂等挂回迁，收尾和回迁选档前共用 `_retire_recovery_origin` 核实原身份和终态，经 `job_inventory` 跨轮查完历史并排除替代作业后用 `_mark_off` 清登记并重算配额。自动运维参数由 `config.set_fleet_auto` 原子写回。详见[组内服务器文档](../fleet.md#续租)与[平台接口文档](../platform_scm.md)。

<a id="c59"></a>
### 59. 组内服务器操作风险与二次确认

- **唯一实现（全量）**：`fleetops._risk`、`fleetops._need_ack`（`_lw`）；页面 `FBUSY` / `FRISKY` / `ackText`（overview_js/fleetops.js）
- **口径**：**组内服务器操作风险与二次确认**：在跑实验、未识别 GPU 进程、未探到或本地盘 `lw.risk` 超阈须勾选「已说好」；自用机 worker 在跑时仅允许续租并勾「可以中断」，关机/换人/换节点直接拒绝。

<a id="c60"></a>
### 60. 换人/换节点/开机参数校验、资源池余量与主机密钥清理

- **唯一实现（全量）**：卡数来源、活跃计数和漏项补计见 `domain.fleet_quota`。`fleetboot.taken_jobs` / `job_name` / `back_port` / `pick_port` / `used_ports` / `parse_gpus` / `gpus_of_clone` / `server_gpus` / `pool_avail_gpus` / `quota_usage` / `pool_specs` / `spec_of` / `spec_name` / `specs_from_pools` / `merge_pool_rows` / `strict_spec_complete` / `check_spec`（`compose`/`check`/`preview` 共用）；`fleetops._job_gpus` / `_pools_data` / `pools_view` / `refresh_pools`；`fleet.forget`、`fleet._ssh_cmd`；页面 `poolSpecs` / `specName`（overview_js/fleet.js）、`gpuChoices` / `poolEmptyText` / `syncPoolsState` / `refreshPools` / `poolsPopSpec`（overview_js/fleetops.js）
- **口径**：**换人/换节点/开机参数校验、资源池余量与主机密钥清理**：作业名冲突自动加后缀、端口优先沿用原机或上次关机端口；「+ 开新的」支持单容器多卡 `allocatedQuantity`（保持 `machineAmount=1`）并校验 `quantityAvailable + freed_gpus >= qty`；换容器后经 `fleet.forget` 清理旧主机密钥，带独立 `known_hosts` 的自用机与会话裸 ssh 共用同一份。

<a id="c61"></a>
### 61. worker 停启保活

- **唯一实现（全量）**：worker `keepalive`、`ka`、`ka_stop_for_launch`、`ka_card_reclaimable`、`ka_groups_by_gpu`、`ka_mine_pgids`、`gpu_owners`、`guest_scan`、`sim_snapshot`
- **口径**：**worker 停启保活**：按物理卡集合逐卡停启（单卡与多卡同套逻辑）：在跑或锁卡的卡停保活，未限卡放行选中目标卡后仅停目标卡，空闲卡连空两轮批量拉起，遇外部占卡仅停对应卡让路。借用机上 `ka.sh` 停不了的保活按不可回收处理（真放行与推演均不放该卡，且不计入对方用量）。

<a id="c62"></a>
### 62. CLI 保活状态文案

- **唯一实现（全量）**：worker `ka_lines`（`labmon worker status`、`api.status` 共用）
- **口径**：**CLI 保活状态文案**：统一输出在跑保活的启动时刻、PID/卡号/显存、多卡部分已停卡号、未拉起原因及近 1h 被拉起次数；归属只读状态 `gpu_procs` 的 `owner`/`ka` 不另判。

<a id="c63"></a>
### 63. CLI 单机 CPU 状态文案

- **唯一实现（全量）**：worker `cpu_line`（`worker status`、`worker fit`、`api.status` 共用）
- **口径**：**CLI 单机 CPU 状态文案**：统一展示容器配额、记账上限、宿主机 `nproc`、labmon 记账核、外部及对方预留核与剩余可给核。

<a id="c64"></a>
### 64. 保活被拉起对抗检测、ka.sh 日志归属与进程启动时刻

- **唯一实现（全量）**：worker `ka_restarted` / `ka_caller` / `ka_others` / `Worker.ka_fought` / `ka_gone` / `ka_groups_by_gpu` / `ka_groups` / `started_at` / `Worker.load_prev`
- **口径**：**保活被拉起对抗检测、ka.sh 日志归属与进程启动时刻**：要卡停保活后又被外部拉起时定位调用者与看门狗、记 `kafight` 事件（多卡仅对受影响卡的独占任务写队列日志）；按进程组、启动时刻与卡号识别共享盘 `ka.sh` 日志中属于本容器的 `RESTORED` 记录；重启后由 `load_prev` 恢复近 1h 计数与逐卡停保活态。

<a id="c65"></a>
### 65. 停保活失败（`ka_stuck`）逐卡判定与可回收保活显存

- **唯一实现（全量）**：worker `Worker.ka_stop` / `ka_note` / `ka_stuck`、`keepalive.ka_card_stuck` / `ka_proc_reclaimable` / `ka_reclaim_vram`（`fit.fit_snapshot` 与 `pool._card_sched_free_mb` 共用）；看板 `borrow.finish` / `check`；页面 `alertsOf`（overview_js/core.js）
- **口径**：**停保活失败（`ka_stuck`）逐卡判定**：`ka.sh stop` 失败或报未跑但卡上仍有其保活进程，单卡连续满 `KA_STUCK_S` 且 ≥2 次即标该卡 `stuck`；推演、fit 与跨机快照经 `ka_card_stuck` 仅对卡住的卡当持续占用，其余正常卡仍可回收。

<a id="c66"></a>
### 66. 保活看门狗冻结与解冻

- **唯一实现（全量）**：worker `watchdogs`（`script_of`、`refs`、`ours`）、`freeze`、`thaw`、`Worker.watch`、`held_locks`、`Worker.note_seen`、`Worker.lock_busy`、`Worker.ka_wait`；看板 `borrow.finish`；页面 `borrowSec`
- **口径**：**保活看门狗冻结与解冻**：借用机平时仅列看门狗，真发生保活被拉起对抗时才冻结、归还时 `borrow.finish` 解冻；若看门狗正持有非常态文件锁则本轮推迟操作防死锁。

<a id="c67"></a>
### 67. 平台在途操作判定、操作交接宽限期、状态汇总与脱敏展示

- **唯一实现（全量）**：`fleetops._live`、`fleetops.busy_ops`、`fleetops.busy`、`fleetops.host_op_grace`、`fleetops.op_view`；`domain.fleet_lifecycle`（`_busy_ids` / `_is_op_active_for` / `OP_GRACE_S` / `current_grace` / `archived_grace` / `renew_grace` / `host_last_ok` / `op_view`）；页面 `hostOpLabel` / `hostOpTip` / `hostOpBadge`（common.js）
- **口径**：**平台在途操作判定、操作交接宽限期、状态汇总与脱敏展示**。单机忙态由 `_busy_ids` 合并 `ids` 与 `extra_ids`，扣除 `done_at`。`fleetops._platform_slot` 串行共用平台账号，启动占位期即计入 `_live`；操作刚收尾或中途已动作业退出后经唯一 `fleetops.host_op_grace`（`OP_GRACE_S = 240s`）向 `overview.health`、`fleet.record` 与 `collect._hosts` 提供交接宽限（主机成功采集即提前结束），期间继续累计真实 `fails`/`since` 但暂不落 `down` 与误报通知，未发提交的中断态保留 `allow_recover=True` 允许 `auto_recover` 照常兜底，宽限到期仍离线自动升级；普通用户经 `op_view` 看脱敏摘要并剥离内部控制键。

<a id="c68"></a>
### 68. 自用主机映射为组内台与 worker 侧平台探测状态

- **唯一实现（全量）**：`fleetboot.mine`、`fleetboot.worker_probe_state`；页面 `workerSec`（overview_js/fleet.js）
- **口径**：**自用主机映射为组内台与 worker 侧平台探测状态**：自用机映射与 `fleetview.view` 同形，组内页卡片与抽屉共用一套模板（仅按钮与确认文案区分）；平台操作口径的 `state`/`work` 与样本 `sample` 分离。

<a id="c72"></a>
### 72. 组内页视图、详情曲线、人员详情与 CLI 输出

- **唯一实现（全量）**：`fleetview.view`、`fleetview.detail`、`fleetview.person`、`fleetview.show`
- **口径**：**组内页视图、详情曲线、人员详情与 CLI 输出**：组内页各台现状、逐小时统计、按人汇总、配额及 CLI `fleet status`/`probe` 均出自 `fleetview`。

<a id="c73"></a>
### 73. 组内使用记录落盘与按人统计

- **唯一实现（全量）**：`fleet._hour`（`accs`、`_roll_hour`、`_take_acc`）、`fleet.record` / `record_mine`、`fleetboot.public_fixed` / `usage_hosts`；汇总 `fleetview._parts` / `_by_person` / `_stats` / `_lending`；页面 `useBar` / `perHist`（overview_js/fleetops.js）、口径定义 `help.js` `HELP_TIPS.usage_scopes`
- **口径**：**组内使用记录落盘与按人统计**：每小时按整点经 `fleet._roll_hour` 写一行（一台一小时唯一一行，同 ID 在组内与自用切换时经 `_take_acc` 合并，公共固定机按 `caps.supports(..., "fleet_usage")` 纳入、个人机与临时机双侧隔离）；借用时段记入 `bw[借用人]`，按人统计拆给借用人并在原主人处记「借出」；三套用量口径定义见 `help.js` `HELP_TIPS.usage_scopes`。详见[组内服务器文档](../fleet.md#记录与通知)。

<a id="c74"></a>
### 74. worker 状态新鲜度、自用/公共固定机样本转换与逐次样本行

- **唯一实现（全量）**：`fleet.worker_fresh`、`fleet.from_worker`、`fleetboot.usage_hosts`、`fleet.record_mine`、`fleet._series_row`、`fleetview.known`
- **口径**：**worker 状态新鲜度、自用/公共固定机样本转换与逐次样本行**：`fleet.worker_fresh` 要求有状态、未掉线、`worker_up` 且在内网；`from_worker` 将 worker 状态转为与探针同形的样本，借用机 worker 不新鲜时回退探针样本。

<a id="c75"></a>
### 75. 可共享判定

- **唯一实现（全量）**：`fleet.shareable`（`analyze`、`from_worker` 共用）
- **口径**：**可共享判定**：除保活外的显存、利用率、CPU、内存均低于 `[fleet] share` 门槛即判可共享。

<a id="c76"></a>
### 76. 预备续租、先锁排空、续租后恢复 worker 与唤醒

- **唯一实现（全量）**：`renew.drain_margin_s` / `reserve` / `lock_drain` / `unlock_idle_drain` / `cancel` / `release` / `begin` / `abort` / `confirm_running` / `after` / `wakes`、`fleetops._pending_service` / `_restore_worker` / `recover_pending_worker` / `_finish_service`；页面 `renewOpDone` / `renewOpFailedFor` / `renewOp` / `renewChip` / `renewBtns` / `goRenewSpec` / `goRenew`（overview_js/sched.js）、`renewOpForHost`（overview_js/fleet.js）
- `renew.state` 只读失败时返回空视图。操作与巡检严格读取 `renew.json`，仅缺文件时从空状态开始，损坏或读失败时记录错误并停止写入。`_RenewRound` 按到期先后检查，`_host_lock` 串行保护同机核验、指令和提交。单独操作经 `_update` 立即写回，巡检每台有变化才写一次，两者共用 `_save`。锁内同步版本与文件签名，同池下一台可见刚提交的排空。发现外部写入先重读，同机记录有冲突时保留外部更新。
- 抢卡临时排空由 `_grab_drain` 指定独立目标 `grab`，释放时保留续租排空。取消预备后本期不再自动触发。新容器经 `_restore_worker` 拉起 worker、清待恢复标记并发出 `renew_ready:` 唤醒。详见[工作台文档](../workbench.md#平台续租)。

<a id="c77"></a>
### 77. 在跑任务预计结束与 SCM 长任务提醒

- **唯一实现（全量）**：单机边界与任务阻断见 `domain.fleet_renew.task_window` / `job_block`。`renew.eta_of`、`fleetops.task_lease_windows` / `domain.fleet_lifecycle._renew_skipped`、`renew.task_candidates` / `task_lease_risk` / `task_lease_message`、`collect._lease_estimate` / `_task_lease_alerts`、`waits.batch_notice`
- **口径**：**在跑任务预计结束与 SCM 长任务提醒**。续租排空与借用截止共用 `renew.eta_of`。提单与采集只用 `renew.task_lease_risk` 判断单期、本期和未知结束风险。提单和排队时，任一有效候选机可自动续租就免报 `late`，在跑只看执行机。边界取第 56、76、220 条的租期与生效策略，估时复用第 96 条的进度与同类证据。按第 27、93 条分别记录会话与主人送达，借用、外租沿用第 138 条。见[工作台告警](../workbench.md#告警)。

<a id="c78"></a>
### 78. 借用与归还全链路

- **唯一实现（全量）**：归还保护见 `domain.fleet_recovery.before_cutoff` / `defer_borrow`。`borrow.state` / `is_returning` / `begin` / `cutoff` / `check` / `request_return` / `cancel_return` / `finish`、`fleetops.run_borrow` / `recover_defer_borrow_return`；页面 `borrowText`（common.js，徽标见第 214 条 `hostTags`）、`borrowActions` / `borrowBtns`（overview_js/fleet.js）
- **口径**：**借用与归还全链路**：约定归还时刻与对方租期取早作为截止。`borrow.check` 和 `finish` 通过 `_borrow_recipient` 按借用人的唯一管理员绑定限定到期、对方用回与归还回执的收件人。无法确认身份、归还失败与资源故障仍通知全体管理员。`_return_intent` 先保存归还方式和排空目标，`_deliver_return` 补投并核验本次 worker 回执。跑完归还不暂停任务。有效借期内按 `recover_defer_borrow_return` 让已授权的自动拉起先行。已申请归还或到达截止时，`borrow.return_due` 阻止重开，`domain.fleet_recovery.borrow_stop_snapshot` 取最近的完整盘点或同次掉线的有效轻巡检证据，经 `fleetops.borrow_job_stopped` 和 `job_stopped` 核验借用起点、作业身份并排除替代作业后，按 `finish(gone="stopped")` 归还。详见[工作台文档](../workbench.md#借用与归还主机)。

<a id="c138"></a>
### 138. 借用机、外租机与计费临时机的截止告警

- **唯一实现（全量）**：`borrow.late_jobs`、`borrow.late_do`、`collect.host_cut_alert`；页面 `alertsOf`（overview_js/core.js）
- **口径**：**借用机、外租机与计费临时机的截止告警**：借用机因约定归还最早截止或外租短租机、按时计费临时机因 `lease_deadline` 挡住待跑任务时，统一发 `host_cut:` 告警并分别给出会话处置与用户提示。

<a id="c139"></a>
### 139. 对方轻用时可借判定与在用摘要

- **唯一实现（全量）**：`borrow.can_borrow`、`borrow.using`
- **口径**：**对方轻用时可借判定与在用摘要**：借用前由 `borrow.can_borrow`/`using` 判定对方是否轻用及当前占用摘要，轻用借入记 `borrow_light` 决定是否预先留资源。

<a id="c140"></a>
### 140. 借用给对方的资源预留

- **唯一实现（全量）**：`borrow.reserve_for`（`RESERVE_MIN`、`RESERVE_ACTIVE_MIN`）、`borrow._keep`、`borrow.keep_text`；页面 `keepText`（common.js）
- **口径**：**借用给对方的资源预留**：按对方近 7 天轻用活跃样本（去纯 0 空转）加权 95 分位 ×1.15 算预留（下限 2 GiB 显存 / 4 GiB 内存 / 2 核），被挤到后上调，随 guest 指令下发。

<a id="c141"></a>
### 141. 借用机对方用量、超预留让步、不在时段与分级推送

- **唯一实现（全量）**：worker `other`、`guest_scan`、`guest_block`、`guest_stuck`、`held`、`keep_left`、`away`、`end_away`、`guest_tight`、`squeezed_by`、`oom_check`、`GUEST_ADJ`；看板 `borrow.begin` / `check`（`_back_has_gpu`、`_say_cool`、`BACK_NOTIFY_COOL_S`）
- **口径**：**借用机对方用量、超预留让步、不在时段与分级推送**：对方内存/CPU 按剔除全部保活树口径统计（内存用 `mem.anon`）；内存与 CPU 均设滞回上限 + 连续两轮防抖（整机收不回内存 ≥95% 或限流时硬底线首轮即触发，纯 CPU 轻度波动且整机充裕时不整机退让）；对方来用推送按 `gpu`/`tight`/`cpu_ram` 分级并设 4h 冷却，纯 CPU/内存轻波动静默不扰民。

<a id="c158"></a>
### 158. 保活守护状态判定

- **唯一实现（全量）**：`fleet.guard_state`、`fleet.guard_act`；页面 `guardText` / `gdSit` / `probeAt` / `gdIcon`（overview_js/fleet.js）
- **口径**：**保活守护状态判定**：综合探针样本、看门狗状态与托管类型输出守护状态与动作；自用机与借用机返回 `worker`/`borrowed` 由 worker 接管，避免与守护打架。

<a id="c159"></a>
### 159. 组内服务器开/停/修保活

- **唯一实现（全量）**：`fleet.ka_start`、`fleet.ka_stop`、`fleet.ka_cmd`、`fleet._guard_track`、`fleet_guard.sh`（`guard_owner`、`guard_card_owned`、`repair`、`guard_gap`）
- **口径**：**组内服务器开/停/修保活**：启动前核对 GPU 空闲并确认进程组占卡后才算成功；停止与 `repair` 核验所有匹配进程属于已登记组，部分启动失败仍登记已起卡并置 `guard_gap` 下轮补齐；详见[组内服务器文档](../fleet.md#保活守护)。

<a id="c160"></a>
### 160. 停启保活脚本

- **唯一实现（全量）**：`labmon/ka.sh`（`ka_procs`、`pgids`、`signal_ka`）；worker `Worker.ka`；下发 `workerctl.run_out`
- **口径**：**停启保活脚本**：`labmon/ka.sh` 随 worker 分发到 `worker_home`，配置读 `ka_bin/ka.env`，以退出码与 stderr 末行作为失败契约。

<a id="c161"></a>
### 161. 借用期间 worker 保活接管登记

- **唯一实现（全量）**：worker `Worker.ka_mark`（`keepalive.mine`）；`fleet.ka_adopt` → `fleet_guard.sh`（`adopt`）；`borrow.finish`、`fleet.guard_state`（`_adopt_due`）
- **口径**：**借用期间 worker 保活接管登记**：借用归还时将 worker 自起保活原位登记为看板守护进程（不杀不重启），归还与后续补登记共用 `fleet_guard.sh adopt`。

<a id="c162"></a>
### 162. `ka.sh running` 解析

- **唯一实现（全量）**：`fleet_guard.sh`（`running_groups`）；worker `Worker.ka_groups`
- **口径**：**`ka.sh running` 解析**：退出码 0 示在跑并按行输出进程组号，在跑却未列出进程组按「无法识别」处理（绝不盲目重复拉起）。

<a id="c163"></a>
### 163. 进程出生时钟与守护身份比对

- **唯一实现（全量）**：`fleet_guard.sh`（`proc_birth`）、`fleet_probe.sh`（`birth`）、`fleet.parse`、`fleet._guard_identity`；worker epoch 用 `started_at`
- **口径**：**进程出生时钟与守护身份比对**：统一取 `/proc/<pid>/stat` 第 22 项开机时钟滴答比对进程身份（不换算墙上时钟），支持单卡整型与多卡多组逗号串身份。

<a id="c164"></a>
### 164. 全卡利用率归零检测

- **唯一实现（全量）**：`fleet.parse`（`zero`）、`fleet.analyze`（`zero_cards`）、`fleet_guard.sh`（`gpu_zero`）
- **口径**：**全卡利用率归零检测**：要求每张卡至少两条明确零样本才判空转（缺失或少卡不算），远端开保活前再经 `gpu_zero` 复核。

<a id="c165"></a>
### 165. 组内 GPU 负载归类与按路径归人

- **唯一实现（全量）**：`fleet.classify`、`fleet.mark_keepalive`、`disk.whose`（复用 `disk.owner_of`）
- **口径**：**组内 GPU 负载归类与按路径归人**：GPU 负载仅分保活与实验两类；按路径归人复用 `disk.owner_of` 与默认公共目录，绝不把公共目录误归个人。

<a id="c166"></a>
### 166. 进程脚本解析、ka.sh 保活归属与借前核对

- **唯一实现（全量）**：`worker.pure.script_arg`（worker `script_of` / `ka_owned` 与 `fleet._abs_script` 共用）、`ka.sh` `ka_procs`、`fleet_probe.sh` `script_abs`、`fleet_guard.sh` `kacheck`、`borrow._ka_miss`
- **口径**：**进程脚本解析、ka.sh 保活归属与借前核对**：相对路径按进程 cwd 还原并解符号链接后核对 `AGRI_KA_DIR/AGRI_KA_SCRIPT`；worker、探针与 `ka.sh` 规则一致，借用前经 `kacheck` 严格核对。

<a id="c186"></a>
### 186. 外部主机双入口配置、个人主机共享/撤回收尾、公共固定机全员授权与权重锚定、可视化选人与本人 worker 启停

- **唯一实现（全量）**：`exthost.py`（`validate_target`、`_norm_users_field`、`_norm_weight_policy`、`host_user_activity`、`_handle_revoked_users`、`add_external`、`edit_external`、`remove_external`、`test_external`、`key_external`、`token_external`）、`overview.push_host_sched` / `sync_sched_now` / `anchored_standalone_hosts` / `clear_sent`、`users.share_candidates` / `can_share_public_host` / `need_external_host` / `is_external_host`、`config.add_host` / `edit_host` / `remove_host` / `host_allows_user` / `host_weight_pool` / `host_member_weights` / `weight_users` / `_write_host`、`platform.ensure_ssh_key` / `ssh_key_info` / `del_ssh_key` / `ssh_auth_cmd`、`agent.issue_token` / `revoke_token` / `token_info` / `push_put_now`、`client.has_valid_admin_token`、`__main__.cmd_host`；页面 `isPersonalStandalone` / `isOwnStandalone` / `isOtherPersonalStandalone` / `canCtrlOwnExtWorker` / `canStartWorker` / `workerStartSpec` / `workerStartBtn` / `workerStartMenuItem`（overview_js/storage.js）、`canStopStandaloneWorker` / `standaloneWkBtn` / `standaloneWkMenuItems` / `hostWeightSummary` / `hostSharingSummary`（overview_js/fleet.js）、`memberWeightCapHtml`（overview_js/sched.js）、`renderUserPicker` / `userPickerChipsHtml` / `extRevokedInfo` / `extRevokeConfirmBox` / `sharedDrawer` / `saveSharedHost` / `extPublicAuthWeightHtml` / `extHostDrawer`（overview_js/account.js）、`sendJSON`（common.js）
- **口径**：**外部主机双入口配置、个人主机共享/撤回收尾、可视化选人与本人 worker 启停**：管理员与普通用户（限 `USER_EXT_HOSTS=3`）可通过 GUI 抽屉 `extHostDrawer` 或 CLI `labmon host add|edit|rm|test|key|token` 接入外部 SSH/Agent 主机（经 `HOSTS_LOCK` 与 `lease.need` 写回 `hosts.toml`）。撤回个人主机共享成员时，`exthost.edit_external` 先同步将最新 `sched.json` 落盘再按需经 `queuectl.kill_job` 精准强停已撤权成员任务，并清理缓存与发 `records.tell` 通知；普通用户经 `users.need_external_host` 可自助启停与限流本人外部主机 worker，选人统一复用带头像组件 `renderUserPicker`。

<a id="c189"></a>
### 189. 组员服务器自动接入、他人私有机隔离、管理权解耦与拉起状态判定

- **唯一实现（全量）**：`config.check_fleet_manage` / `member_manage_state` / `member_host` / `member_owner` / `host_owner` / `is_personal_host` / `host_shared_users` / `host_kind` / `is_other_member_auto` / `is_other_private_host` / `own_hosts` / `project_host_for_owner` / `stopped_blocks_relaunch` / `relaunch_state` / `set_fleet_holder`；`users.may_host` / `need_host` / `can_manage_host` / `need_host_manage` / `need_external_host` / `event_view`、`records.RAW_DETAIL_KINDS`；`fleet.set_member_manage`、`workerctl.stop_managed_worker` / `clear_stopped` / `clear_overrides`、`overview.clear_relaunch` / `relaunch`、`users.member_allowed_projects` / `host_allowed_projects`（读取账号与绑定）、`domain.host_access.member_accounts` / `host_project_scope` / `projects_for_accounts`（计算范围）、`caps.host_env`、`Worker.no_ka` / `allowed_projects`；页面 `manageBadge` / `canToggleManage` / `managePop` / `manageAct`（overview_js/fleet.js）、`isOtherMemberAuto`（overview_js/project.js）
- **口径**：**组员服务器自动接入、他人私有机隔离、管理权解耦与拉起状态判定**：已绑定持有人的组员名下在线未借用、未显式配在 `[[hosts]]` 且未设 `manage=false` 的 `[[fleet.servers]]` 自动经 `config.member_host` 纳入 `user_hosts()`（`LABMON_NO_KA=1` 与项目白名单隔离）。个人独立机（`owner` 非空）严格将使用权与管理权解耦：未授权他人（含管理员）不可见，被共享成员（含被共享管理员）仅具受目录围栏隔离的使用权与脱敏视图、无任何主机管理权（`can_manage_host` 仅放行机主）。后台 `overview.relaunch` 与 `member_manage_state` 共用 `relaunch_state`（含 `slow` 不拉起）。

<a id="c203"></a>
### 203. 组内页池类 GPU 卡数配额核算与开新可用性

- **唯一实现（全量）**：`fleetboot.server_gpus` / `_clone_gpu_info` / `pool_avail_gpus` / `quota_usage`、`domain.fleet_jobs.roles_gpu_total`（`fleetops._roles_gpu_total` 注入 `fleetboot._pos_gpus`）、`domain.fleet_quota.job_gpus` / `active_usage` / `missing_slots` / `local_usage`（`fleetops._job_gpus` / `_pool_running_gpus`） / `_resolve_unknown_job_gpus` / `_enforce_pool_quota` / `_quota` / `reconcile`；页面 `poolQuota` / `poolOpenState`（overview_js/fleet.js）
- **口径**：**组内页池类 GPU 卡数配额核算与开新可用性**：专用/公用池配额统一按已占 GPU 卡数核算（同时保留台数展示）：单台卡数由 `fleetboot.server_gpus` 唯一取值，看板与平台双口径分别经 `fleetboot.quota_usage` 与 `fleetops._enforce_pool_quota` 汇总（`_roles_gpu_total` 任一角色缺卡返 `None`、`_job_gpus` 禁止跨不同 `job_id` 误套旧卡数；受控读取最多 3 页活跃作业并结合本地确认在线记录防遗漏，遇未知卡数活跃作业按需实查 `roles`，仍无法核实时阻断；所有已见活跃作业核实完整且核算后 ≤ 上限时放行，即使历史已停记录超 50 条也不再死锁）。前端直接消费 `D.fleet.quota` 与 `pool_avail_gpus` 透出的 `avail_gpus`/`exhausted` 控制「已满」与「+ 开新的」可用状态，不在前端重算。

<a id="c211"></a>
### 211. 主机能力模型、功能需求声明、worker 环境变量投影与服务端展示标签

- **唯一实现（全量）**：`labmon/caps.py`（`HostConfig`、`HostEntry`、`HostCaps`、`HostRuntime`、`host_caps`、`caps_of_entry`、`host_runtime`、`caps_to_dict`、`caps_from_dict`、`attach_caps`、`ENV_PATH_KEYS`、`host_env`、`host_env_sh`、`SSH_OPS`、`AGENT_OPS`、`PUSH_OPS`、`EPHEMERAL_AGENT_OPS`、`COLAB_POOL_OPS`、`COLAB_POOL_AGENT_OPS`、`FEATURE_NEEDS` 含 `colab_drive_share`、`rocm_gpu`、`FeatureSpec`、`supports`、`host_features`、`host_unsupported`、`feature_meta`、`render_caps_matrix_md`、`host_tags`、`CAP_PROFILES`）；`storage.mount_roots` / `shared_mounts` / `shared_mount_for` / `public_root`、`disk.shared_root_for`、`workerctl.project_init`；前端 `hostCaps` / `DEFAULT_HOST_CAPS` / `FEATURE_META` / `hostSupports` / `hostFeatures`（common.js）、`hostCapsSec`（overview_js/fleet.js）；棘轮 `tests/test_caps_ratchet.py`
- **口径**：**主机能力模型、功能需求声明、worker 环境变量投影与服务端展示标签**：全仓唯一主机能力判定入口 `labmon/caps.py`，取代分散的旧类别组合判断。`host_runtime` 按卡表与故障证据区分 ROCm、CUDA、MPS 和未知，过期空表不能判纯 CPU。静态能力 `HostCaps` 与运行特征 `HostRuntime` 严格分离，配置态 `host_caps(cfg)` 与快照态 `caps_of_entry(_host_entry(cfg))` 100% 等价（含退池重算与组员识别）。`FEATURE_NEEDS`/`supports` 集中声明功能能力与中文不支持原因，`host_tags` 服务端一处生成至多 4 个展示标签（默认共享盘常驻自用机返回 `[]`），`host_env`/`host_env_sh` 统一下发 worker 环境。`LABMON_DATA_ROOT` 取工作根，`LABMON_PUBLIC_ROOT`、`api._directory_fields` 与 `project_init` 共用 `storage.public_root`。独立机缺省工作目录标记 `data_root_defaulted`，不作为公共根。共享盘同时下发 `LABMON_SHARED_ROOT`。`storage.shared_mounts` 规整有效挂载点，供主机内部快照与多挂载 worker 共用。`storage.shared_mount_for` 通过 `worker.pure.matching_mount` [匹配挂载点](../worker.md#共享盘)，围栏指定路径时只认实际包含该路径的挂载点。`render_caps_matrix_md` 与 `docs/workbench.md` 能力表防漂移校验，`tests/test_caps_ratchet.py` 永久守住旧谓词只降不升。

<a id="c220"></a>
### 220. 升格入池组内 SCM 常驻主机识别与续租/worker 善后链路

- **唯一实现（全量）**：`config._host_fleet_match_kind` / `host_for_fleet_server` / `fleet_server_for_host` / `promoted_fleet_host` / `is_promoted_fleet` / `fleet_host_id` / `is_scm_slot` / `is_fleet_worker_managed` / `is_scm_managed_host` / `host_platform`、`pool.promote_fleet_server`、`fleetops._check_hosted_fleet` / `_host_lease_and_state` / `_host_down_info`；前端 `srvForHost` / `hostForSrv` / `renewOpForHost` / `isPromotedSrv` / `isManagedScmSrv` / `isWorkerSideSrv`（overview_js/fleet.js）、`busyManagedScm`（overview_js/fleetops.js）
- **口径**：**升格入池组内 SCM 常驻主机识别与续租/worker 善后链路**：由 `[[fleet.servers]]` 升格登记至 `[[hosts]]` 入池的组内 SCM 常驻主机不向 `[[hosts]]` 写 `platform_job`/`platform_pool`（防重复计卡），而是写入 `platform_kind = "scm"` 并经唯一 `config._host_fleet_match_kind` / `host_for_fleet_server` 关联两侧条目。`is_scm_managed_host` 在配置态与快照态严格等价，打通 `renew.check`、`fleet.guard_state`（返 `worker` 防保活打架）及 `fleetops` 续租/拉起后的 `mine_up` → `renew.after` 善后链路；前端收口 `srvForHost`/`hostForSrv`/`busyManagedScm` 统一联动预备续租与确认提示。

<a id="c222"></a>
### 222. 目标池自动抢卡状态机、多档位阶梯升级、跨池模板装配、共享轻巡检、先开后停与页面管理抽屉

- **唯一实现（全量）**：同类池扣旧和净占用见 `domain.fleet_quota.calc_deduct` / `net_usage`。`labmon/fleetgrab.py`（`MIN_INTERVAL_S`、`MAX_INTERVAL_S`、`DEFAULT_INTERVAL_S`、`fmt_interval_s`、`normalize_grab_settings`、`validate_grab_settings`、`next_check_at`、`next_due_at`、`set_grab_wake_hook`、`clear_grab_wake_hook`、`notify_grab_wake`、`MAX_TARGETS`、`MAX_SPECS_PROBES_PER_TICK`、`EDITABLE_STATUSES`、`MIN_PRIORITY`、`MAX_PRIORITY`、`GrabExpiredError`、`is_expired`、`task_priority`、`task_sort_key`、`backoff_with_jitter`、`apply_lease_owner_guard`、`apply_task_error_streak`、`normalize_targets`、`task_targets`、`task_active_target`、`reset_unsubmitted_match`、`format_targets_route`、`load_state`、`edit_state`、`ensure_waiting_next_check`、`apply_poll_next_check`、`validate_settings`、`validate_task_spec`、`grab_quota_usage`、`quota_preview_for_pool`、`check_source_eligible`、`preview_task`、`create_task`、`edit_task`、`complete_task_and_maybe_upgrade`、`spawn_upgrade_followup`、`update_settings`、`update_priority`、`pause_task`、`resume_task`、`cancel_task`、`grab_active_for`、`grab_waiting_for`、`has_pending_cleanup`、`reserved_gpus_by_class`、`claimed_source_job_ids`、`source_identity`、`source_matches`、`_controlled_successor`、`refresh_source_job_id`、`retry_at`、`check_lease_owner`、`expire_due_tasks`、`summary`、`view`）；`labmon/fleetboot.py`（`all_known_pools`、`pool_id_of`、`is_multi_role_clone`、`resolve_target_base`、`grab_pool_specs`、`pick_target_spec`、`check_spec(require_zero_queue=True)`、`fetch_pool_specs(..., allow_pool_refetch=False)`）；`domain.fleet_jobs`（`_is_capacity_refusal`、`_grab_short_spec_reason`）；`labmon/fleetops.py`（`_grab_retire_job`、`_grab_verify_before_retire`、`_grab_current_source`、`_grab_retire_registration`、`_pool_capacity`、`_grab_tier_local_check`、`_grab_select_probe_pools`、`_grab_fetch_pool_specs`、`_grab_recheck_skipped_tiers`、`_grab_probe_task_tiers`、`run_grab`、`run_grab_reconcile`、`run_grab_resolve`、`_GRAB_TICK_LOCK`、`_grab_ready_cands`、`auto_grab_tick`）；`labmon/overview_js/fleetgrab.js`（`GRAB_STATUS`、`GRAB_EDITABLE_SET`、`grabPrio`、`grabTaskTargets`、`grabRouteSummary`、`grabSourceEligibility`、`grabParseIntInRange`、`grabCheckPriority`、`grabCheckWaitHours`、`grabCheckPollSec`、`grabAvailablePools`、`grabPoolOptionsHtml`、`grabSpecOptionsHtml`、`grabValidateTargets`、`grabSyncEditWithView`、`grabEditAdvSummary`、`grabEditFormHtml`、`grabSummary`、`grabOpsLink`、`grabCardTag`、`grabDrawer`）、`labmon/overview_js/fleet.js`（`grabSrvMenuItem`）；`labmon/caps.py`（`FEATURE_NEEDS["platform_grab"]`）
- **口径**：**目标池自动抢卡状态机、多档位阶梯升级、跨池模板装配、共享轻巡检、先开后停与页面管理抽屉**：任务持久化于 `overview/fleet/grab.json`（严格 JSON 读写防损坏静默清空），无任务时零巡检零平台请求。`fleetgrab.py` 统一管理 1–5 档有序目标池归一化（`normalize_targets`/`task_targets`/`task_active_target`）、准入校验与逐档预检（`preview_task` 返回 `target_checks` 与 `can_create`，允许满卡挂起，拒绝借用/升格常驻/共有池/多角色/目标含源池/重复池/全档无可用模板或补读来源/重复源机）、静止态（`waiting`/`paused`/`tripped`）任务在线编辑（`edit_task` 复用 `validate_task_spec(..., exclude_task_id=tid)` 并支持可选原子调整队列巡检间隔与重算 `next_check_at`，执行态与异常态拒回 409）、阶梯升级原子续挂（`spawn_upgrade_followup`，仅在 `done` 后触发且通过 `followup_task_id` 幂等防重，补开转迁移默认 `force_ack=False`）、乐观版本、`lease_owner` 主备切换自动暂停、在途 GPU 预留、冲突判定与超轻摘要；`fleetboot.py` 统一提供严格零排队规格校验、单卡缓存补缺与跨池克隆重建。`fleetops.py` 复用 `fleetgrab.quota_preview_for_pool`、`submit_job(local_before=...)` 与 `op.json` 全局锁编排多档位按序顺延轻巡检（同轮复用池规格快照、`specs()` 报错单任务至多计 1 次）、命中直发、明确容量拒绝回守候、先开后停两阶段登记。受管源机未授权强停时，`_grab_drained_probe` 等待 worker 回报本次排空后的负载。人工与自动核对共用 `_grab_reconcile_read`，旧机由 `_grab_retire_job` 排除替代作业。主节点持平台锁时按 `domain.fleet_recovery.next_reconcile` 调度，`reserve_reconcile` 在读前落盘，按 2、5、10 分钟最多查三轮，遵守平台冷却和登录保护。完整列表确认唯一运行作业后只补本地登记，迁移保留旧机待善后。确认未建或已终止则结束守候，证据不足保留 `needs_reconcile`，绝不自动重提。前端 `overview_js/fleetgrab.js` 唯一实现 12 态中文标签、保留 `0` 的优先级读取、多档路线与命中展示（`grabTaskTargets`/`grabRouteSummary`）、源机资格提示、候选池/规格共用渲染与一站式卡片编辑表单（`grabEditFormHtml` 轮询防反弹）、工具栏/卡片状态联动与管理抽屉/创建向导；主机能力声明登记于 `caps.FEATURE_NEEDS["platform_grab"]`。

<a id="c240"></a>
### 240. 主机维护、独立排空目标与 Windows 票据

- **唯一实现（全量）**：`hostmaint.schedule / begin / tick / _announce / step / cancel / finish / reset_breaker / view`、`config.maintenance_hosts`、`pool.maintaining`、`hostmaint.override_target`、`worker.common.maintenance_override`、`workerctl.override_each`、`winmaint`、`tools/win/labmon-win-maint.ps1`；页面 `hostMaintState` / `hostMaintBadge` / `hostMaintBanner`（common.js）、`canHostMaint` / `hostMaintNeed` / `hostMaintSec` / `hostMaintAct`（overview_js/fleet.js）
- **口径**：**主机维护**。配置统一在 `config.host_defaults` 校验。静态能力由 `caps.supports` 判断，Windows 启动探针字段由 `worker.common.win_maint_proof` 统一校验，本机绑定和执行器心跳由 `winmaint.ready` 核实。交易在 `overview/hostmaint.json` 绑定 `lease.ident()`，由 `hostmaint._foreign` 和 `winmaint.conflicts` 核对归属与执行证据。排空复用 `fleetboot.worker_probe_state`、`worker.pure.unacct_busy_cards` 和 `fleetops.pool_draining_hosts`。续租互斥用 `config.maintenance_hosts(renewal=True)`。出票由 `winmaint.submit` 复核主租约后登记票号，停服由 `winmaint.request_stop` 按票号核实受理。进度按[通知矩阵](core.md#c16)定向推送，异常加通知机主或公共机管理员。详见[维护接口](../api.md#主机维护)和[调度](../scheduler.md#维护预约与排空)。

<a id="c246"></a>
### 246. 主机探针磁盘缓存清理与采集代际/新鲜度护栏

- **唯一实现（全量）**：`state.clear_host_probe_cache` / `last_probe_path` / `project_state_lock` / `probe_cleared_map` / `valid_probe_ts` / `HOST_TRANSIENT_KEYS`；`collect._RoundState.read_locked` / `_cleared_since` / `_drop_late_cleared` / `_load_last_probe` / `_save_last_probe` / `_host_gen_bounds` / `_merge_cleared_hosts` / `_BOOT_GEN_SRCS` / `_PROBE_CLOCK_TOL_S` / `_PROBE_MAX_AGE_S`（`state.json["probe_cleared"]`、`state.json["no_work_last"]`）
- **口径**：**主机探针磁盘缓存清理与采集代际/新鲜度护栏**。在主机归还、摘除、登记、纳管、换人/换节点、开机或自动抢卡复用主机 ID（`config.set_returned` / `remove_fleet_server` / `add_fleet_server` / `add_host` / `remove_host` / `add_mine_host`、`fleetops._mark_off` / `_forget_id` / `_adopt` / `_grab_register_new`）时，统一调用 `state.clear_host_probe_cache(hid, now=...)` 删除所有已登记项目（含已归档）下 `out/.labmon/last_probe_<hid>.json` 并重置 `state.json["hosts"][hid]` 的瞬态运行字段（保留项目历史统计、累计用量与其他主机状态），同时写入 `state.json["probe_cleared"][hid]` 防止并发采集把旧缓存或旧瞬态写回。`collect()` 在启动探测前冻结 `start_cleared`，`build()` 对期间发生生命周期清理的主机一律拒绝本轮在途旧探针（不落盘、不进 `raw_by_host`、不生告警）。采集侧仅经 `collect._load_last_probe` 回退读取磁盘缓存，拦截清理前落盘、早于 `boot.json` 新作业创建/纳管时刻或新鲜 worker 容器启动时刻、以及在用主机超过 24 小时的跨代旧缓存；`_lane_specs` 与 `_no_work` 排除未确认失联缓存（`stale`）的旧活动与结束时刻，并用 `state.json["no_work_last"]` 保持同一空闲期已由新鲜探针确认的完工起点单调不回退，避免虚假 `lock_dead`、`no_work`、`previous` 或回退重复推送。
