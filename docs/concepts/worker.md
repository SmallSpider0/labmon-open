# 唯一实现口径：Worker、调度准入、推演与跨平台适配

返回 [唯一实现主索引](../concepts.md)。本页收录：队列登记、任务清单、资源估计、准入与回填、推演、依赖、探针测量、停启清理与跨平台适配。

<a id="c25"></a>
### 25. PID 文件、`current` 文件与跨机归属防抢

- **唯一实现（全量）**：worker 的 `read_pid`、`read_current`、`drop_current`、`run_elsewhere`；探针 `probe.py`（`probe._ProcSnapshot`）
- **口径**：损坏或缺失的 PID 文件按无进程处理。`current` 每行记一条在跑任务（名称、PID、开始时刻、放行主机、认领尝试号），并行清单有多行；放行主机非本机时本机不查其 PID 且按在跑处理。单文件探针每轮复用 `probe._ProcSnapshot` 减少 `/proc` 扫描。

<a id="c33"></a>
### 33. 队列登记、按清单文件认归属与状态目录唯一性校验

- **唯一实现（全量）**：`worker.pure.list_path`、`worker.pure.list_key`、`worker.pure.same_list`；worker `qslug` / `reg_files` / `regs` / `registry` / `reg_dirs` / `queue_state_conflict`；看板 `users.reg_projects` / `conflicting_projects`、`queuectl.raise_add_conflict`、`collect._state_dir_dup_alerts`
- **口径**：登记与撤登记按 `ROOT/JOBS` 规整路径认同一清单。跨项目检查始终包含目标实机的登记，跨主机按 `worker_home` 区分共享域。独立机只查本机，`domain` 等共享入口按盘区分。`worker add` 在登记锁内校验跨主机（含共享目录）状态目录唯一性，冲突转 409；采集侧另兜底检测同项目同盘域活跃车道状态目录重复并报 `state_dir_dup:`。

<a id="c34"></a>
### 34. 清单停止请求文件

- **唯一实现（全量）**：worker `queue_stop_path`、`write_queue_stop`、`Worker.send_stop`
- **口径**：清单内停止信号路径由 `queue_stop_path` 统一语法生成（远端另校验真实路径），供页面、CLI 与 worker 优雅停队列共用。

<a id="c35"></a>
### 35. 一条清单只归一台与改名重键

- **唯一实现（全量）**：worker `main`（add）、`Worker.registry`（`peer_regs`、`yielded`）、`Worker.adopt_left`、`Worker.start`、`reg_lock`、`Worker.rekey`
- **口径**：`worker add` 搬移较旧登记、让位给较新登记，查写与开跑核归属共用 `reg_lock`。搬走或摘除后原主机接管在跑行至结束（状态目录被删时 `adopt_left` 仍凭存活进程兜底收尾且不重建已删目录）；旧登记搬回换名时经 `Worker.rekey` 重键在跑任务。

<a id="c36"></a>
### 36. 清单登记全局视图

- **唯一实现（全量）**：`overview._regs`（`_reg_cmd`、`_parse_regs`、`REG_KEYS`、`queuectl.removed_regs`）；页面 `projRegSec` / `regRow` / `regQuiet` / `regTally` / `tallyBar` / `tallyHtml` / `REG_ST`（overview_js/project.js）
- **口径**：全局快照 `regs` 汇总在用主机状态及非在用主机、共享目录的登记。每盘选一台 `home_host` 代读，剔除近期撤项，供项目抽屉的主机队列和状态统计条共用。
- [全局快照写端](core.md#c7) 跨进程保护新登记 90 秒，按 `config.reg_key` 和 `worker.pure.list_key` 定位，核对项目、共享盘和联合身份。只有成功发布的新鲜观测能确认登记，预览和旧数据不解除保护。
- 采集期间的回执按位置和字段保留至全量提交，超过 90 秒仍合并。热改同步更新保护项，显式清除单机上限优先于旧观测。撤登记消失宽限 360 秒，项目车道记忆保留 24 小时。联合转换先提交索引，再按批撤销来源并登记目标。

<a id="c45"></a>
### 45. 等待放行请求：清单解析、行尾提示与任务构造

- **唯一实现（全量）**：`worker.pure.parse_job_lines` / `parse_jobs` / `job_body` / `job_hints` / `NAME_RE` / `normalize_hold`；worker `queue.row_hints` / `job_of` / `queue_req` / `job_cmd` / `first_rows` / `env_path`、`Worker.prep`
- **口径**：`job_hints` 只从尾注读取一次 `scratch=`，缺省 0 GiB。清单行解析统一在 `worker.pure`（未写 `gpus=` 且 `vram=0` 自动视作 `ngpu=0`；`normalize_hold` 按名称清除占位任务的用卡、独占、拼卡与成组要求），真放行、`fit` 与 `worker.ops` 共用。

<a id="c46"></a>
### 46. 并行清单与并发窗口

- **唯一实现（全量）**：`worker.pure.PAR_RE` / `PAR_MAX` / `list_par` / `list_per_host` / `per_host_full` / `gang_quota_conflict`、`worker.ops.checked_par_edit` / `rewrite_par_header`、`worker.sched.quota_wait`；`worker.queue.list_jobs` / `window_marks` / `window_candidates` / `next_jobs` / `pick_window_indices`、`Worker._queue_window` / `_window_requests`、`worker.forecast.windows._DepWindows` / `_LaneWindow`、worker `run_key` / `lane_key` / `Worker.lane` / `free_key` / `par_gate` / `simulate`（`gpar_until`、`card_cap_allowed`、`uwin_stale_card_cap`）；看板 `collect.parse_gpu_queue` / `_queued_times`；页面 `parPack` / `laneTail`（page_js/timeline_view.js）
- **口径**：`per_host` 按项目和清单逐机计数，含同组其他预留行，跨 tag 共用。满额只跳过该机，不建预约或屏障。`# labmon: par=N` 默认 1，上限 `PAR_MAX`。串行只看队首。并行真放行先用本轮 `dep_state` 刷新依赖和死依赖闭包，再由 `window_candidates` 按原序选满剩余名额。已认领行占格，普通依赖等待、固有死依赖和池限时阻挡均跳过，向后查找不限行数。依赖满足后恢复原位优先级。占位、缺本地文件、等成组和资源不足仍占格。等待表保留前缘死依赖、前 `par` 个普通依赖等待和每种限时原因的首行。
- 单机与共享池推演通过 `pick_window_indices` 复用 `window_candidates`，按[增量索引](#c111)选出同一窗口。真放行和两种精确推演共用 `sched.note_parallel`、`par_level` 与 `ramp_wait`。已有行在跑时再加行过 `par_gate`（卡吃满滞回 `UTIL_FULL`/`UTIL_FULL_CLEAR`、爬坡间隔 `PAR_STEP_S`，近 `PAR_REFILL_S` 补位免间隔，限流时不补）；推演同步建模 `GPAR_TRANSIENT_S` 与 `card_cap` 恢复。详见[worker 文档](../worker.md#准入)。

<a id="c47"></a>
### 47. 临时指令阻挡与截止检查

- **唯一实现（全量）**：`worker.pure.allowed_projects` / `project_hit` / `override_hit` / `cut_block` / `fits_before` / `cutoff`、`worker.sched.cut_source` / `override_reason`、`worker.forecast._cut_bar_retry`
- **口径**：先经 `pure.allowed_projects`/`project_hit` 核项目资格（空名单全拒、`None` 不限），再由 `pure.override_hit` 择阻挡指令（`lasting=True` 忽略瞬态退让供推演用）。占位任务免截止检查；其余任务在截止后拒放，未到点时经 `cut_block` 核对已含余量时长（`fits_before` 倍率 1），推演选卡后经 `_cut_bar_retry` 复核同卡拼入是否拖慢越界。
- `HistIndex._index_time` 复用 `pure.sample_end` 和 `keep_recent`，只把项目、任务名明确且实跑分钟数有限为正的 `lease_stop` 记入独立窗口。排除占位、失效认领、作废和 OOM。按 `hist_keys` 的 `tag_name` 区分变体，保留同变体最近一次合格成功之后的近 `HIST_N` 次中断。乱序追加时同刻成功优先，沿用时长水印。
- `HistIndex.interrupt_floor` 取窗口内最大实跑分钟数，异型号 GPU 仅在有 `speed_ratio` 时折算。`duration` 取常规截止值与下界的较大值。真放行、`fit` 和推演共用这个 `cut`。`forecast_rate._scaled_cut` 只放大原估时 `cut_base`，私有队列转送时以 `cb` 携带它。

<a id="c48"></a>
### 48. 项目暂时没实验（空闲告警）

- **唯一实现（全量）**：worker 队列 `empty`（`requests`、`shared_round`、`_queue_window`）；`collect._no_work`（`NO_WORK_WAKE_S`）；页面 `NO_WORK` / `noWorkTip` / `noWorkBadge`（common.js）
- **口径**：清单读成功且无待办、在跑或认领才标 `empty`。全在等依赖时不发结束事件，不计空闲休眠时间。项目整体空闲记 `no_work_since`、压制无关主机提示，并按 `NO_WORK_WAKE_S` 给会话发 `no_work:`；若项目曾挂过 `wait`、此刻无活跃 `wait` 且会话尚未领走，则过宽限后升为 `to="both"`，只提醒页面和会话，不推手机。

<a id="c50"></a>
### 50. 占位任务判定

- **唯一实现（全量）**：`worker.pure.is_hold`、`worker.pure.HOLD_RE`（`config.HOLD_RE`、`collect.is_hold` 共用）
- **口径**：任务名按词边界匹配 `hold` / `pause`（`worker.pure.is_hold`），worker、看板与前端只认同一口径，项目不可另配。

<a id="c85"></a>
### 85. 项目车道来源、非配置车道收起与跑空登记自动休眠

- **唯一实现（全量）**：`collect.reg_queues` / `reg_sig` / `lanes_cfg` / `_prune_out_of_scope_hosts` / `_quiet` / `_is_done_lane` / `_sync_returned_done` / `_prune_dead_reg_lanes`、`config.with_queues`、`serve.Overview.wake_moved`；休眠 `worker.pure.IDLE_REG_S`、`Worker.registry` / `requests` / `_idle_start`、`probe.queue_gpu_queue` / `_terminal_state` / `_retry_versions` / `_still_done`
- **口径**：合并 worker 登记与 `monitor.toml` 的 `[[queues]]`（同清单以登记主机为准），并经 `projects.compute_scope` 收口、裁剪范围外僵尸主机。非 `monitor.toml` 写明且 24h 内全成功的车道不占「车道 N」编号，满 `hide_done_hours` 进 `quiet`；已摘登记无在跑任务经探针确认后提前淘汰记忆；跑空满 `IDLE_REG_S`（2 天）由 worker 自动休眠（仅用 `file_sig` 守变动，改动或重加自动唤醒）。
- **终态缓存**。探针在本机私有临时目录原子缓存标记时间、失败身份和重跑代次，预留期间复核放行凭据。macOS 批量核验标记元数据，其他平台按项核验，缓存损坏则重扫。
- **只读代读**。非空、全成功、已收起的登记可带 `done_sig`。归还即收起，池和域沿用静置时限。登记、代读机、清单、环境文件、状态目录、标记、重跑、认领、锁、当前任务和队列日志均未变才跳过正文。目录时间精度不足时重扫标记。

<a id="c86"></a>
### 86. 车道名与车道所属计划项

- **唯一实现（全量）**：`collect._lane_specs`；页面 `laneName` / `laneLabel` / `laneFit`（common.js）、`laneGroups`（page_js/core.js）、`laneOf`（overview_js/home.js）
- **口径**：同机按配置顺序编「车道 N」（全成功非配置车道叫「已跑完」不占号），告警与页面统一经 `laneName`/`laneLabel` 展示；工作台由 `laneOf` 将 worker 队列映射回项目快照车道。

<a id="c89"></a>
### 89. 任务状态核心判定、跨主机依赖聚合与任务名格式

- **唯一实现（全量）**：`store.row_attempt_id`、`worker.pure.usage_unknown`、`waits._job_state_core`、`waits.job_state`、`waits.JobWatch`、`waits.board_deps_snapshot`、`worker.pure.job_key`（`waits.job_key` 共用）、`projects.load_cfg` / `out_dir`
- **口径**：任务名统一 `项目/任务`（`worker.pure.job_key`）；`store.row_attempt_id` 从快照或 `usage.payload` 取可选尝试标识，`JobWatch` 跨轮保存并精确匹配，缺省沿用旧判定。`worker.pure.usage_unknown` 标记未确认结果，任何依赖均继续等待。状态由 `waits._job_state_core` 统一判定（还会跑优先、终态需 `JobWatch` 两份新快照确认）；`board_deps_snapshot` 聚合项目快照、SQLite `usage`、临时机与在线/宽限期 worker 的 `todo`/`plan`（单轮 SSH 瞬断沿用上轮快照保护）供跨主机依赖中转消费。

<a id="c95"></a>
### 95. 资源估计、显存/内存/核准入与记账回收、在跑 `ram=` 保守收缩、显存让出与历史重置水印

- **唯一实现（全量）**：worker `estimate`、`hist_index`（`HistIndex.ver` 与 `_live_samples` 核对版本，估计与同卡时长共用 `_cache_put` 限容）、`peak_rows`、`hist_after_reset` / `load_hist_resets` / `hist_reset_path`，规则 `worker.pure.hist_reset_rule` / `normalize_hist_resets`、`fit` / `fit_list` / `FitHost`、`need_mb` / `card_need` / `ram_need` / `cpu_need` / `cpu_give` / `acct_job`；内存闸门 `measure.mem_gate_step`（容器重建或 OOM 归零重算）；内存收缩与虚高提醒 `sched.ram_in_oom_cool` / `ram_job_oom_locked` / `ram_job_can_shrink` / `ram_shrink_target` / `ram_acct` / `ram_shrink_gate_step` / `ram_warm` / `live_ram_peaks` / `ram_fit`、`collect._ram_fit_alerts`；显存让出与稳态回收 `sched.vram_tail_ok` / `vram_tail_min` / `job_reclaim_events` / `apply_reclaims` / `reclaimed_job`；看板水印 `workerctl.reset_hist`、`api.reset_hist`、`worker_history.load_board_hist_resets` / `overview.save_board_hist_reset`
- **显存偏高**由 `measure._vram_clock` 记录连续实测，接管、挂起、失测或未归因时重新计时。峰值比基准增加超过 `max(0.5 GiB, 基准 × 10%)` 时更新基准和稳定起点。`sched.vram_fit` 只看仍由手写提示决定估算或受联合清单申报下限约束的可拼单卡任务。经 `_resource_history` 复用估算的同类历史窗口、水印和 OOM 下限，`_peak_val` 统一换算单卡 GiB。有效显存 OOM 下限、已让出、MPS 和基线估算均不提醒。门槛见[工作台](../workbench.md#告警)。仅 `solo_gpu` 且均值低于 20% 时附利用率，不参与放行或记账。
- **口径**：`worker.pure.hist_reset_rule` 与 `normalize_hist_resets` 统一校验并合并看板、SSH、Agent 和 worker 的规则。每个项目与范围保留最新 `dur=true` 水印及比它更新的普通水印。资源取所有匹配规则，时长仅取前者，均只排除早于水印结束的样本。旧规则缺少 `dur` 时按普通水印处理。同类历史统一经 `HistIndex` 查取（显存/内存按 `tag_name` › `tag` › `name` 近 5 次成功峰值 ×1.1 › 清单提示 › 同队列峰值 › 0；含跨模型粗历史保守提示保护、OOM 后 ×2/×1.1 抬高、连续瘦身离群高点淘汰与历史重置水印过滤）。核数记账支持 `cpus=` 历史/在跑实测收敛；开跑满 `CPU_WARM_S`（3m）后 CPU 记账按滑窗峰值平滑回收；在跑手写 `ram=` 经 `ram_shrink_target`/`ram_acct` 有界保守收缩并在虚高时发只给会话的 `ram_high:`；GPU 进程退出满 `VRAM_REL_S` 且同类稳定不回卡时让出显存（回卡则撤销让出），推演经 `job_reclaim_events`/`apply_reclaims` 同步建模稳态回收。详见[worker 文档](../worker.md#准入)与[调度器文档](../scheduler.md#资源模型)。

<a id="c96"></a>
### 96. 预计时长、同卡并发 `k`、跨卡型速度比、统计寿命兜底与 ETA 瓶颈归因

- **单格准入与联锁**。派发、预检、认领与推演共用 `pure.job_block`、`job_limit_hit` 及 `runtime.equiv_rate`（`[0.5,1]`），默认不强杀。按[等效时长与试跑资格](pool.md)准入，等效满限先落 `overrun` 负样本（`hist_shared` 跨机转送）再释放认领，不染估时/公平与 `after=`。联合清单全员报 `jobmigrate1` 时，`runtime.sample`/`projection` 与 `worker.migrate` 在 20–60m、进度 `<25%` 稳推 ≥`4×` 且有合规长池时，`<rid>.moves` 暂存预测。锁内撤回确定未发的意图，`SIGTERM` 可能已发则保排位重排，原池仍限时时排除。
- **唯一实现（全量）**：worker `duration`（`same_dur`、`ratio_dur`、`_scale_rows`、`borrowable`、`_est_dur`、`_sample_c_ref` / `dur_c_ref`、`with_cut`、`speed_ratio`、`near`、`rec_conc`、`conc_key`、`ran_ok`、`trusted`）、`fallback_run_dur` / `fallback_run_end`、`measure`（`conc`、`card_conc`）、`worker.pure.k_now` / `gpu_model`、`Worker.dur_k`（`dur_tier`、`_resolve_model_dur_info`）/ `k_of` / `run_tot`、`req_dur` / `dur_min`、`collect.eta_by_progress`；瓶颈归因与区间 `worker.pure.ETA_REASON_KEYS` / `ETA_REASON_SUBS` / `clean_eta_reasons` / `merge_eta_reasons` / `clean_eta_hi`；前端 `etaReasonText` / `etaReasonShort` / `etaHiValid` / `etaRangeParts` / `etaRangeText` / `etaDurRangeText`（common.js）、`laneEtaHi`（page_js/kpi.js）
- **口径**：`hist_index(..., dur=True)` 为估时与推演提供时长索引，`queue_durs` 与 `dur_k` 共用其编号与分组版本；公平份额的 `hist_share` 和 `own_runs` 继续使用完整历史。按同型号同类 › 在跑进度（仅认 `eta.json` 含 `prog`）› 跨卡型速度比 `speed_ratio` › 借比值（含冷启动冲突收缩）› 清单估时求取。同类与各借用档共用 `_scale_rows` 逐条排除跨尺度放大（含 0 样本跳变防护），再按同卡并发度 `k` 挑近邻。同型号同类同估时保留实测中位数和最长用时。仅外推时按 `RATIO_CAP` 限制倍率。参考并发度 `c_ref` 只取采信样本。截止检查用含余量 `cut`；推演释放层对无估时在跑任务用 `fallback_run_dur`（60m 兜底）不改真准入保守契约；进度偏斜与 `clamp_progress_eta` 联动防误偏；瓶颈归因与完成区间经 `worker.pure` 白名单校验后由前端统一渲染。详见[worker 文档](../worker.md#预计时长)。

<a id="c97"></a>
### 97. 任务依赖（同盘与全类主机跨主机中转）

- **唯一实现（全量）**：`worker.pure.job_hints` / `dep_keys` / `clean_dep_pairs` / `clean_dep_lane` / `filter_todo_lanes` / `peer_dep_view` / `terminal_supersedes` / `pick_newer_pending` / `after_closure` / `par_window_blocks` / `PAR_WIN_DEADLOCK_MARK` / `DEAD_DEPS` / `lane_file_key` / `lane_authority_rank` / `dedup_lane_replicas` / `on_shared_disk` / `encode_deps_board` / `parse_deps_board` / `merge_dep_state`；worker `Worker.list_state` / `dep_state` / `dep_block` / `dep_waiting` / `dep_met` / `dep_next` / `dep_waiters` / `dep_base_ends` / `load_deps_board` / `compute_dead_deps`、`worker.ops.check_cycle`、`worker.deps.dead_dep_closure`、`fit_deps`、`dep_end`、`dep_blocked`、`dep_names`；看板 `overview._deps_board_payload` / `_cycle_wakes`、`probe.worker_view` / `aggregate_lane_waiting` / `par_dead_dep_stall`、`collect._dep_pending` / `_job_times` / `_lane_dep_alerts`、`waits._lane_cycle_alerts`；页面 `depLines` / `holdGuess`（page_js/timeline_view.js、page_js/core.js）、`alertsOf` / `rankTip`
- **口径**：`after=` 要求成功、`afterany=` 要求结束，按 `项目/任务` 认。`worker.pure.lane_file_key` 按项目和规整后的清单全路径生成键，`on_shared_disk` 认共享来源或共享挂载点。看板另按共享域分组，独立机和盘外普通清单各自保留。全类 `runner="worker"` 主机跨机依赖经看板 `overview._deps_board_payload` 按同域去重、权限裁剪与时钟偏移编码为 `deps_board.json` 下发，`worker.pure` 统一编解码并做陈旧 fail-closed 合并。固有不可自愈死依赖由 `dead_dep_closure`（Tarjan SCC + 反向 BFS，严格区分 `after=`/`afterany=`，同盘多机副本经 `dedup_lane_replicas` 选唯一拓扑）判定。不可自愈依赖（`DEAD_DEPS`）不被临时指令遮住，项目级环经 `cycle_wake_key` 主动唤醒 `labmon wait`。
- `check_cycle` 在编辑时检查自依赖、显式环、串行顺序环和成组混合环。并行清单允许上游排在下游之后。`par_window_blocks` 只检查成组成员能否共同入窗。
- `par_dead_dep_stall` 只在并行清单无在跑、无认领、无普通等待且剩余有效行全部命中具名死依赖时判停摆。`collect._dep_pending` 按任务名去重，排除待核验行。探针与 `wait --job` 兼容旧 worker 上报的 `win_deadlock`，只有明确标记的窗口死锁才连带阻挡窗外行。

<a id="c98"></a>
### 98. 成组起跑（`gang`）

- **唯一实现（全量）**：worker `hints`、`deps._gang_conflict`、`Worker.gang_sync` / `gang_block` / `gang_hold` / `gang_recheck` / `gang_commit` / `gang_eta` / `gang_watch` / `gang_stop` / `gang_end` / `gang_lost` / `gang_doomed` / `gang_recs` / `gang_publish` / `gang_poll` / `gang_dur` / `gang_soon`
- **口径**：`gang=组名:人数` 按项目和组名聚合。先查窗口、同类试跑和整机互斥，再预留资源。跨机经 `gang.json` 同步，齐备才启动。任一行复核未过就停止提交，已启动同伴按登记停法重排，启动失败则联动记失败。见[成组](../worker.md#成组)。

<a id="c99"></a>
### 99. 准入判断 `place`、资源快照与可分配余量

- **唯一实现（全量）**：`worker.pure.job_spec`、`worker.sched.place`（`_place`、`scratch_block`、`scratch_fields`、`_card_avail_cap`、`gpu_cpu_flex`、`busy_cards`、`card_free`、`ram_free`、`cpu_free`、`cpu_room_for`、`cpu_free_for`）、`fit_snapshot`、`Worker.snapshot` / `mem_room` / `cpu_room`、`sim_snapshot`、`common.intruders`
- **口径**：真放行、`fit`、单机推演与共享积压推演共用唯一 `place(x, S, t, pre)`。`Worker.sample_scratch` 后台调用 `disk.scratch_used`，同时记录扫描当轮的有效余量。`scratch_room` 按扫描时与当前余量的较小值加回仍在跑的同卷实测，结果不低于当前余量。`scratch_fields` 按发布行号写旁表，`scratch_block` 统一判暂存预算与等待码。`sim_snapshot` 保持 `total` 只反映持久上限不因瞬态 `other` 缩水、`free` 对齐真放行 `eff_free` 消除幽灵显存且嵌套幂等；当前退让由 `keep_owner=True` 严格拦截 `S["owner"]`；`_card_avail_cap` 防 `vram_cap + keep` 双扣。

<a id="c100"></a>
### 100. 容器不可回收内存与页面内存五段拆分

- **唯一实现（全量）**：`worker.pure.mem_unevictable`（worker `host_info`、`fleet.parse` 共用）；页面 `memParts`（overview_js/home.js，`memSegs`、`poolMemState` 共用）
- **口径**：不可回收内存按 cgroup 用量减文件页（含 shmem 与内核）计算；前端 `memParts` 统一拆为任务、系统与其他、页缓存、空闲，供主机页与算力池内存水位共用。

<a id="c101"></a>
### 101. GPU 吃不满与核数适配建议（`LABMON_CPUS`）

- **唯一实现（全量）**：worker `gpu_slack`、`cpu_fit`（`cpu_cls`、`cpu_budget`、`thread_cap`、`job_thread_cap`、`cpu_hist_rows`、`cpu_higher_peak`、`Worker.cpu_hints`）、`cpu_from_peak`、`cpus_export`；看板 `collect._cpu_fit_alerts` / `_cpu_room_text`
- **口径**：满 `CPU_FIT_WARM_S`，均值 ≥ 90% 且卡低载才加核，按 `cpu_budget` 封顶，排除锁线程或加核无增益。手写 `cpus=` 降核要求当前与历史峰值均 ≤ `80% × min(⌈give / 2⌉, sug)`，避免反向建议。看板按类合并 `cpu_low:`、`cpu_high:`，只发给会话。

<a id="c102"></a>
### 102. 放不下原因代码、CPU/RAM 记账占用与阻塞告警

- **唯一实现（全量）**：worker `WHY` / `why_text` / `why_of`、`cpu_held`、`ram_held`、`nofit`、`tag_full`、`pure.wait_reason_code` / `Worker.note_waits`（`CPU_ALERT_S`、`CPU_CODES`、`RAM_CODES`）；看板 `collect._lane`；页面 `alertsOf`
- **口径**：队列按根目录、清单和原因去重，任务换名不重记。CPU、内存各自合并同类代码，缺码时忽略原因中的数字变化。死依赖和单元仍按请求记录。短句、整句与结构化原因代码收口于 `WHY`；区分实测不足与记账估高（`cpu_est`/`ram_est`）；因 CPU 阻塞满 10 分钟且非自身任务用满时发 `cpu:` 告警。

<a id="c103"></a>
### 103. 调度决策、单点预约与屏障回填

- **唯一实现（全量）**：`worker.sched` 的 `candidate_order`、`eligible_hosts`、`evaluate_candidate`、`select_placement`、`reserve_barrier`、`apply_charge`、`fair_key`、`reason_owner`、`shared_claim_fresh`、`queue.is_orphan_claim`、`SKIP`、`admit`、`fits_before`、`shadow`、`hold_until`、`FitHost.queue_block`、`worker.pure.barrier_of` / `crash_views`、`worker.crash`、`api.crash_hold`
- **口径**：**放行顺序与屏障回填**。修复窗内先尝试匹配的重跑。`worker.crash` 统一确认失败、计数、匹配和变更，预约并入 `excl_hold`，`prev.json` 持久化。回填共用 `place` 与 `fits_before`，展示与提醒共用 `pure.crash_views`。其余顺序为「个人共享机机主非抢占优先 › 人层竞争期公平份额（`cuse / 人权`）› 同人项目 `focus` › 项目层全量公平份额（`use / 项权`）› 先来先跑」。按本轮公平顺序首个等满 `wait_cap_min`（默认 30 分钟）且卡在资源上的请求立屏障（非预约机 `no_hold` 不建屏障），后续仅许能在屏障放行前跑完的已知估时任务回填；`admit(..., holds=...)` 统一协调跨轮独占旧预约与本轮顺序：具备屏障资格的靠前请求临时让路后排旧预约（非资源失败恢复，成屏障时清除），未满 `cap` 的重叠旧预约按准入顺序裁决，本轮未重新确认的旧预约即时释放，独立预约保留原卡偏好。真放行、单机推演与 `fit` 的队列检查共用 `admit`。`backlog_sched` 在多机事件堆中复用同一组决策函数。`candidate_order` 按 `fair_key` 稳定排序，同项目多清单不再单独重排。`eligible_hosts` 按 `pure.card_fit_rank` 排列候选机，`Worker._host_pref_yield` 只向即时可放的更优主机让步，`select_placement` 取首个试放成功的位置，`evaluate_candidate` 用 `place` 评估。`admit` 为优先管理员临时移开普通项目旧留卡。`pool_reservation` 委托 `pure.pool_hold_pick` 选一台留卡，`reserve_barrier` 与 `barrier_blocks` 统一屏障资格和回填。`apply_charge` 按落点记账，爬坡和补位见第 46 条。`reason_owner` 负责 ETA 瓶颈归因的主体归并；`shared_claim_fresh` 为独立的共享认领新鲜度与份额范围判定（不承担清单锁内唯一认领裁决）。详见[调度器文档](../scheduler.md#设计要点为什么这样)。

<a id="c104"></a>
### 104. 等待任务排位与解释

- **唯一实现（全量）**：worker `admit`（`pos`）、`forecast`（`starts`）、`cli.format_status`；页面 `rankTip`（overview_js/sched.js）
- **口径**：**等待任务排位与解释**：记录排位、机主优先、人层加权用量、优先、屏障预计放行时刻、非预约机宿主标记与推演预计开跑时刻，前端由 `rankTip` 统一解释。

<a id="c105"></a>
### 105. 任务放行前等待时长

- **唯一实现（全量）**：worker `tick`（`since`、`prev_since`）、`launch`（`wait`）；调度卡平均等待 `overview.sched_view`
- **口径**：**任务放行前等待时长**：从排到队首起算（扣临时指令阻挡时段，worker 重启接管沿用 `prev_since`），开跑记入 `usage.jsonl` 供调度卡 24h 平均等待统计。

<a id="c109"></a>
### 109. 目标暂停、项目级暂停/优先、单次暂停与暂停权限核对

- **唯一实现（全量）**：`config.set_target_pause` / `worker.pure.target_pause_hit`、 `config.set_sched_ovr` / `project_pauses` / `pause_by` / `expire_sched`、`workerctl.override_each`、`projects.host_ovr`、`users.pause_ok` / `need_pause`、worker `sched_ovr` / `load_overrides`（`once`、`ONCE_HOLD_S`）；页面 `schedFlagSpec` / `schedBtns` / `schedRowControls` / `flagTip`（overview_js/sched.js）
- **口径**：**目标暂停、项目级暂停/优先、单次暂停与暂停权限核对**：管理员池与主机暂停经 `api.target_override` → `config.set_target_pause` 复用 `_sched_set`、`pause_by`（键前缀 `target:`）和 `expire_sched`。仅 `overview._worker_pauses` 按成员与代领范围分发，`worker.common.sched_ovr` 并入指令。`worker.pure.target_pause_hit` 统一判准入与推演恢复时刻，`target_pause_view` 裁剪名单。全局暂停/优先落盘至 `[sched.pause]`/`[sched.focus]` 并记下达人 `by`；单机操作记入该机 `overrides.json`（普通用户带 `expect_by` 锁内二次核对）。`focus` 对项目主人与管理员开放且仅在同一人名下项目间生效；`pause --now` 生成限时 `once` 指令仅停一次；过期项由 `expire_sched` 每轮清理。
- **Colab 项目暂停**。`queuectl.expand_override_hosts` 经 `need_pool_member` 核实成员和池是否存在。单池暂停与下达人分别写入 `[sched.colab_pause]` 和 `[sched.pause_by]`，键为 `colab:<池主>:<项目>`，不下发给普通主机。`project_pauses` 与 `sched` 共用 `_active_ovr` 过滤到期指令，`ProjectPauses.reason` 合并全局和单池限制。

<a id="c110"></a>
### 110. 看板写给 worker 的文件下发通道

- **唯一实现（全量）**：`overview._to_worker`（产出 `eta.json`、`sched.json`、`returned.json`、`hist_shared.json`、`deps_board.json`），经 `overview.fetch`（SSH）或 `link.link_for(h).put`（Agent）下发
- **口径**：**看板写给 worker 的文件下发通道**：`overview._to_worker` 产出 `eta.json`、`sched.json`、`returned.json`、`hist_shared.json`、`deps_board.json`，内容变化时经 SSH 同连接 stdin 或 `AgentLink.put` 下发，均受主节点租约门控。

#### 联合协议

`worker.pure.joint_dir(home)` 返回 `<home>/hosts/domain/shared/joint-v1/`。`joint_meta` 校验版本 1、登记代次 `id` 与池上界 `pools`。文件名为 `<id>.json`。旧域扫描不递归。共享盘登记程序必须先升级，旧控制端调用同一程序时也会在 `reg_lock` 内检查重复、路径别名与状态目录冲突。

- `worker.queue._joint_batch` 在租约和登记锁内共用 `_joint_index` 的登记及目录冲突索引。每份仍经 `_joint_edit` 在清单锁内复查，空闲后由 `_joint_install` 原地转换。丢回执时只核对原代次是否已安装。取消仅移除本次排空写入的暂停。
- `joint.register` 写盘前按清单路径保存待确认 ID、操作类型和规范化的 `par`、`per_host`（不含环境正文）；丢回执须按原参数重试，确认前不下发。`worker.queue._joint_edit` 在登记与清单锁内处理空闲转换和移除，指定并发参数先经 `worker.ops.checked_par_edit` 校验，写清清单再装登记。`joint.remove_locked` 同步撤快照，归档共用；换主保留 `next_owner`，待新主人有合格池且过目录核验才提交。
- `joint.projections` 按盘和主机裁剪已确认授权；`pool.claim_sources` 与 `overview._to_worker` 仅给具 `JOINT_CAP`（`joint1`）的合格主机写 `sched.json.joint[]`（含 `joint`/`generation`/`holder`/`project`/`path`/`pool`），旧 `claim` 不含联合授权。`joint.refresh` 后 `_refresh_joint_sched` 仅对授权变化主机复用 `sync_sched_now` 补发并核实主租约。
- `worker.queue.joint_update` 在租约锁和强制登记锁内原子替换同目录的 `authority`。代次 `generation` 随撤权或资格变动递增，写入须匹配盘上 `revision`。发布变更保留上一版本，撤权清除它。回执丢失时，只有同一主节点持紧邻的上一版本和代次才能取回当前版本，再按最新资格重新发布。每份 `grants[id]` 含登记原文、主机到执行池的映射和目录围栏。授权最晚在 `until` 随主租约失效。
- `worker.queue.joint_queues` 仅按本机下发项点读登记。`Worker.shared_regs` 合并清单，`consumes(..., joint=...)` 只认 `joint_scope[id]`。登记时初始化状态目录的 `.joint-id`、`attempts.json` 和 `current`。空窗口写一个换行，认领期间丢失或截断均拒绝放行。
- `claim_try` 依次强制取得租约锁、登记锁、清单锁。`_joint_recheck` 重读调度设置、租约、授权与登记，经 `joint_authorized` 和 `joint_check` 核执行池、代次和目录。锁内核对行内容、标记与全局 `par`，写入 PID 0 后释放清单锁，外层两把锁持至启动握手结束。
- `joint_current` 按原五元组索引认领。联合行在 `t<epoch>` 后追加执行池和授权代次。本机接管 PID 0 缺本次有效退出码时，`mark_pending_start` 在原行末尾标 `pending`，继续占用窗口。只有这一状态允许人工确认后用 `queue retry --force` 收回，锁内再核对退出码。`joint_left` 根据本机 `joint-running/<id>.json` 找回未收尾认领，撤权后只排空。`joint_binding` 供接管与代收恢复执行归属，`settle` 只提交匹配的 attempt。
- `worker.pure.joint_spec` 供准入和诊断共用。`todo[].requirements` 按行记录卡数和每卡下限，型号受限时附 `model`，需画像时附画像状态与任务标签。`job_spec` 保留每卡申报值 `vram_floor`。`worker.sched.card_need` 在画像折算后取申报值加余量与估计需求的较大值，真放行、预约和 `fit` 共用。无显存申报且无画像、指定不支持的型号或单机卡数不足时不放行。
- `Worker.assign_pool_holds` 以 `host_can_hold`、`host_ready_wait`、`pool_hold_pick` 选机。`joint_wait` 只在归属变化时加清单锁，按行写 `joint-wait.json`，认领时删除。`competition` 用 `joint_waiting` 复核本轮有效归属后交给 `contended_from`。普通 `share.wait` 排除联合副本，切换后从新归属生效时间起算。`usage_rec` 收尾按竞争布尔值结清，联合等待转为实际运行仍计费。

<a id="c111"></a>
### 111. 推演（DES + 流体混合、PS 动态速率、外部占用回归、连通分量联合推演与准入一致性白名单）

- **唯一实现（全量）**：`worker.pure.renew_resume` / `event_clock` / `event_sched` / `fluid_plan` / `fluid_emit_host` / `shared_components`；`worker.sched.SchedMixin.run_end`；[`worker.forecast` 统一导出与分层职责](../worker.md#推演输入与发布) 的 `simulate` / `backlog_sched` / `ForecastMixin.forecast` / `dur_on` / `room_key` / `backlog_next` / `spec_key` / `pool_cands` / `_apply_sim_gates` / `_cut_bar_retry` / `_exclude_cards` / `_forecast_plan_key` / `_hard_part` / `_fit_key` / `_pool_reservations` / `FORECAST_SOFT_MIN_S`（[推演缓存刷新](../worker.md#推演缓存刷新)，周期上限 `worker.common.FORECAST_EVERY`） / `_plan_changes` / `_shared_changes` / `_forecast_diag` / `_timings` / `_plan_drift` / `_prev_place` / `_near_place` / `_sticky_release` / `STICKY_NEAR_S` / `STICKY_FAR_S`（[推演位置稳定性](../worker.md#推演位置稳定性)） / [`ForecastInput` / `build_forecast_input` / `solve_forecast` / `status_plan`](../worker.md#推演输入与发布) / `_check_budget` / `SIM_ADMIT_SIMPLIFICATIONS` / `comp_fc` / `_pack_priv` / `_unpack_priv` / `_build_ext_reg` / `_apply_ext_reg` / `_calc_eta_hi` / `_ps_dur_info` / `_ps_factor` / `_ps_recalc` / `_ps_would_exceed` / `_stuck_reason` / `forecast_input._claim_samples` / `ForecastMixin._claim_job` / `worker.forecast.frontier.has_bans` / `LaneFrontier` / `HostResIndex.snapshot` / `WakeBook.early` / `_DepWindows.sync_waits` / `sync_only`；`worker.sched.card_util_load` / `card_util_full`、`worker.measure.util_full` / `ext_profile` / `ext_reg_profile`；`worker.plan_view.topology` / `metadata` / `_policy_matches` / `project` / `same_run` / `_conflict` / `shared_rows`、看板 `plan_view.by_host` / `hosts` / `queued_times` / `version` / `same_resources` / `carry_identity` / `active_trials` / `carry_allowed` / `carry_conflict`、`plan_view.is_paused_stuck_reason` / `overview.strip_paused_stuck`、`collect._queued_times`、`users._lite_plan_todo`；页面 `isHorizonStuckReason`（common.js）、`planLanes` / `laneEnd` / `planEnd` / `stuckWhy` / `isPausedStuckReason` / `isLaneIndefinitelyPaused` / `collectTimelineStuck` / `splitTimelineStuck`（overview_js/home.js）
- **口径**：`_BacklogRunner` 精确推演复用同轮试放失败和预约结果，仅为任意空卡可用的串行独占单卡窗口维护候选堆，由 `candidate_order` 排序和 `place` 放行。`worker.plan_view.topology` 按池、普通域项目或联合登记建组。联合边由 `joint_scope` 和 `consumes` 确定，`comp_fc` 按连通分量选主，优先覆盖全部联合登记。不能直接读清单时，推演机只用获授权消费者转交的资源提示、依赖和认领，缺输入标记 `peer_stale`。代理筛选与 `forecast_room.consumer_list` 共用 `shared_list_rows` 的本轮路径索引，消费者仍核对代次，`joint_host_pool` 核对执行池，`forecast_input._component_pools` 按池采样策略、历史用量与在跑记录。`forecast_pool._PoolLedger` 分池维护竞争与增量。`_BacklogRunner._shares` 汇总同组来源，`_commit_launch` 只在落机池调用一次 `sched.apply_charge`。单机推演、即时准入与真放行共用 `fair_run`、`contended_from`、`usage_cuse`。范围、源竞争态与运行资格进入推演缓存键。各池共用物理容量、依赖和清单窗口。近景按事件逐行排期，远景由 `solvers.hybrid._Tail` 接手。`worker.plan_view.project` 按分量选整版，`shared_rows` 索引该版依赖落点。看板统一经 `plan_view.by_host` 或列表入口 `hosts` 投影，`version` 生成页面版本。单机 `simulate` 与跨机 `backlog_sched` 复用第 103 条的调度决策，共用 `worker.pure.event_clock` 离散事件核心、`_apply_sim_gates` 前置门控与 `_cut_bar_retry` 截止和屏障复核。`_exclude_cards` 仅在可选卡减少且仍够用时允许重试。`_prev_place` 和漂移诊断共用 `_future_jobs` 匹配上一版未来行，`_near_place` 统一时间容差，`_sticky_release` 只查原卡释放事件。推演沿用原卡由 `sched.pick_cards` 在合法候选内判定，显存容差复用 `VRAM_PLAN_STEP_MB`，`_prefer_cards` 用 `dur_on` 确认拼卡耗时不增加。共享认领按尝试核对预测，仅归因时沿阻塞依赖判断[同步宽限](../worker.md#推演缓存刷新)。`build_forecast_input` 每轮采集只读 `ForecastInput`，`_forecast_plan_key` 与 `solve_forecast` 共用。主求解、完成上界和调并行共用 `forecast_input._SimInputs` 与 `_BacklogInputs`，最后一遍积压输入只在本轮求解内复用。嵌套推演经 `_check_budget` 共用起点。刻意简化边界受 `SIM_ADMIT_SIMPLIFICATIONS` 与单测守卫。大队列越过近景保护窗后由 `fluid_plan`/`fluid_emit_host` 对同质长尾自动流体推进并在里程碑拐点精确回切 DES。跨池或同盘域主机重叠时，推演机将私有与共享队列放入同一事件堆，避免重复预约。融合 Processor-Sharing 拼卡动态速率（按 `c_ref` 归一化防双重惩罚）、GPU 利用率吃满门控 `card_util_full`、稳态资源回收、外部占用统计回归 `ext_profile` 及预算保护下的保守完成上界 `eta_hi`。详见[worker 文档](../worker.md#推演)。

- **依赖与选窗**。`forecast.windows._DepWindows` 预解析依赖键，按上游登记直接下游和完工事件。`_LaneWindow` 保存未满足计数和原序就绪下标。`advance` 核对最新结束时间，计数归零才插回。`_SimRunner._collect_reqs` 和 `forecast_pool._BacklogRunner._windows` 按剩余并发与执行池策略取窗，`_refill_priv` 按就绪数补齐私有行。`fluid_limit` 在依赖与就绪行交错时禁止跳步，整条车道等待时保留下次唤醒。`forecast_input._missing_files` 复用准入已确认的缺文件状态，按主机限制落点。
- **远景准入与结算**。`base.ext_paused` 统一借用门控。`_RoomHost.future` 提供预约起点，`_Tail._window` 按段首的 `skip` 和目标机区间复用 `_jobs_at`。普通主机复用稳态槽位。拼卡只改远景副本，用 `rate._ps_recalc` 推进工作量，`_ps_sync` 同步依赖、并发和账本，`_settle` 只结算已完成的波次。
- **跨事件复用**。`LaneFrontier` 只复用重新入窗且可选主机不变的并行候选。`WakeBook.early` 在试放前逐机校验资源版本、失效时刻和失败记录。换窗后只认覆盖全部主机的普通失败，末次复核仍逐行试放。`HostResIndex.snapshot` 按主机版本、释放区间、计划边界和跳过行缓存 `sched._CardJobs`。改期和回收使旧视图失效。限时钟在无满载卡时按原速推进，满载时按在跑成员和离卡状态复用 `pure.gpu_accounting(rates_only=True)` 的逐卡速率。收敛检查保留每遍反馈，只有清除待排行旧排期后的输入完全相同才复用上一遍完整结果。
- **跨轮发布**。`queue.control` / `control_id` 取有序清单、重试和写操作标记。`pure.control_stamp` 压缩凭据，`control_matches` 统一核对前缀。`forecast.input._inventory` 只取可信物理身份。`forecast.keys._control_change` 统一判断抢占，`_near_capacity` 仅用于缓存和节流。`ForecastRuntime._publish` 同时保护近景深度、绝对边界和远景完整性，`_release` 按实时时钟分别核对发布版与候选的有效期。见[推演输入与发布](../worker.md#推演输入与发布)。
- **整版投影**。`_policy_matches` 在选版和投影时逐台核对限长策略。双方均无版本可通过，缺失受限成员、版本不符或读取出错则降级。完整合规的权威版可接管。`_conflict` 只核对选中版，区分计划之间、缓存运行与计划、仅实时运行与计划、运行之间的独占重叠。回填查整机独占。策略失效或冲突时保留运行与待办，撤下整版未来排期，不回选或拼接旧版。
- **运行与时钟**。`same_run` 供冲突检查和 `overview._occ_run_end` 按启动时刻识别重跑。起点取整差只用于匹配，独占区间严格左闭右开。`worker.pure.plan_skew` 识别已校时的联合私有行，运行与固定预订用原机时钟。项目页和池队列共用 `plan_view.queued_times`，共享排期按发布机校时一次。

<a id="c112"></a>
### 112. 依赖链空等唤醒

- **唯一实现（全量）**：`depchain.dep_chain_wakes`（`_waiting_specs`、`_host_allows_project`、`_migration_entry`、`_matching_candidates`；`overview` 每轮调）
- **口径**：**依赖链空等唤醒**：掉线、worker 停止、排空、借用截止或对方持续用回导致上游滞留。仅当同一可写共享盘有项目可用、系统一致且[单机容量](pool.md#c219)满足上游规格的主机，才发 `dep_blocked:` 唤醒下游。跨项目省略路径、目标和命令。

<a id="c114"></a>
### 114. 超时任务剩余时长兜底估计

- **唯一实现（全量）**：`worker.pure.overrun_left`（`OVER_FRAC`、`OVER_MIN_S`，worker `run_end` 与看板 `collect._job_times` / `_segment_eta` 共用）
- **口径**：**超时任务剩余时长兜底估计**：超估时或无有效进度时按「已用 × 20%，至少 10 分钟」兜底，worker `run_end` 与看板 `collect` 共用 `overrun_left`。

<a id="c115"></a>
### 115. 各卡与纯 CPU 占用时间线归并及视窗流式加载

- `users._overview_occ` 在分窗前按可见物理机汇总 `overview.occ_meta`。`plan_view._plan_base` 按规划机校时一次。`timeline` 经 `_occ_reference` 保留原发布时钟与完整摘要，`current_occ` 复核期限和权限，`users._visible_far` 核规划机及池可见性。状态与失效条件见[占用历史接口](../api.md)。
- **唯一实现（全量）**：`overview._keep_usage`、`store.query_usage`、`users.occ_days` / `occ_needs_usage` / `occ_window` / `_far_targets` / `_far_join` / `_project_far`、`pool.active_pool_member`、`overview.occupancy` / `_far_occupancy` / `_occ_run_end` / `_occ_est` / `occ_meta` / `_par_gap`、`plan_view.far_plans` / `near_end` / `partial_meta` / `uncovered_projects`、`worker.pure._rel_t1` / `worker.forecast.par_hints`、`overview._pool_occupancy`、`pool.timeline_plan`、`users._overview_occ` / `_inline_occ`、`users._occ_host_plan_pins`、`users.clean_occ`、`users.view_occ`；前端 `estKindOf` / `occEstNote` / `tlPresetWindow`（common.js）、`TIMELINE_STORE` / `createTimelineStore` / `tlStoreSyncOwner` / `tlStoreResetPlan` / `tlStoreIngestHistory` / `tlStoreIngestRunning` / `tlStoreMaterialize` / `occProjectFar` / `occCheckFarCache` / `occDayTail` / `occPlanEnd` / `occPlanVersion` / `occStableKey` / `occFullMatchesGen` / `occPlanAligned` / `occCurrentBase` / `occSource` / `occVisibleContext` / `occVisiblePoolInfo` / `occProjectionState` / `occStripHostsFromMap` / `occEffectiveMeta` / `occMetaSource` / `occMetaOf` / `occGapClip` / `tlMetaBarHtml` / `occDisplayedGen` / `occStaleAgeText` / `occStatusHint` / `jobsDoneEnd` / `occNearPinPrefetchH` / `occNeedPlanH` / `loadOverviewOcc` / `loadOverviewOccPlan` / `ensureOverviewOcc` / `TL_FAR` / `TL_FAR_HORIZON_S` / `buildBackendFarAggs` / `buildFarHorizonRow` / `tlFarLabel` / `tlFarOneSvg` / `tlFarBarsSvg` / `hostFarRow`（overview_js/home.js）
- `overview._occ_history` 按主机、项目筛选、库身份、用量代次与分钟下界复用历史列。每次按精确时刻裁剪，重算卡号、车道、在跑和计划。
- 总览与项目页共用 [占用历史接口](../api.md)。采集保留 7 天，首屏取 48 小时。更长窗口与单项目按 `store.USAGE_KEEP_S` 上限查库，单项目先核 `users.need_project_read`，仅返回该项目历史与在跑块。`_occ_run_end` 以采集时刻为下限，`occupancy` 按 `worker_slow` 或 `config.STALE_S` 标注最后状态时刻 `stale_at`。
- **口径**：合并本机历史用量、实时 `status.running`、`status.plan` 排队预测与算力池共享清单全量预计块（`overview._pool_occupancy`、`pool.timeline_plan` 取消 120 条硬上限，输出推演视界内全部有效时段；共享积压推演输出目标机物理卡号直接落入对应主机卡行或 `CPU` 行，仅缺目标或卡号时兜底进池待领行），经 `users._overview_occ` / `users.clean_occ` 统一可见性与脱敏；HTTP 首屏轻量视图按未来 12 小时视窗下发等待表首屏保底与无窗内未来预测物理机的每卡首块保底（`users._occ_host_plan_pins`，排除池待领虚拟行，多卡去重、单机上限 8 条，均标 `pinned`），并附 `occ_plan_until`/`occ_plan_more`/`occ_plan_end`；近景未拖动且 `occ_plan_more` 为真时，`occNearPinPrefetchH`（仅读原始 `D.occ`，不调 `occSource()`）仅在存在缺少窗内正常预测且最早 `pinned` 保底落入首个远期分段（`[12h, 36h)`）内的可见物理机时预取该有界分段，超远期保底不触发无界补拉；更远未来经 `/api/overview/occ.json?plan_only=1&plan_from_h=...&plan_until_h=...` 按严格互斥整小时视窗流式拉取，合并时剔除落入已覆盖分段的同代次首屏 `pinned` 条目确保只显示一次。前端统一收口于单一 `TIMELINE_STORE`（含 `revision`/`visibilityVersion`/`history`/`running`/`forecast`/`coverage`/`inFlight`/`error`/`person_colors` 与行缓存）：已完成历史按稳定任务键（优先 `uid`/`task_uid`，缺省用组合键）增量复用对象与主机数组引用，运行态随实时快照刷新，未来预测按权威计划版本（优先 `occ_meta.plan_version` / 顶层 `plan_version`，缺省回退 `occ_meta.plan_t` 与 `generated`）整份原子替换并严禁跨代次拼接或提前推进覆盖范围（遇代次/版本漂移或缺口保留完整旧视窗并重拉全量快照原子切换，失败继续沿用旧视窗并标明计划时间/年龄，切换用户即刻清空并递增 `visibilityVersion`）。总览时间线对 `> now + 12h` 的未来预测默认按资源行连续忙段聚合为远景占位块（`buildFarHorizonRow`/`tlFarBarsSvg`，占比色条 + 任务数/预计忙时 + 不确定性悬停，支持 `TL_FAR`「远景聚合 / 展开明细」一键切换）。总览与主机页在卡行下动态追加纯 CPU 行与物理机远景行，不在总览时间轴单列「池待领」行；原始池远景桶保留在 `occ["pool:<id>"]` 作为唯一计数来源，经 `users._project_far` 授权产出 `far_slots`/`far_join` 后，由前端 `occProjectFar` 在分片合并后衔接投影至物理机远景行并单轨归并（多机共享只在一台主位标整池计数，全局守恒不翻倍）；项目页缺省仅取 GPU 占卡。

<a id="c117"></a>
### 117. 等待原因结构化字段

- **唯一实现（全量）**：`worker.queue.check_needs` / `need_mounts` / `local_need` / `local_deps`、`Worker.missing` / `scan_local`、`renew.loss_of`
- **口径**：**等待原因结构化字段**：`sched.override_reason` 附带命中的截止时刻，`write_status` 透传 `held_at`（Unix 秒），`common.short_tz` 保留文本时区偏移。`miss` 标记放行前缺少且无法补齐的文件。`worker.queue.local_need` 按真实路径匹配最深的本地临时目录或共享挂载点，同根按共享盘处理，`local_deps` 只汇总现有本地文件及其补法。`renew.loss_of` 读取 `local.jobs` 的 `heal` 和 `how` 判断续租风险。

<a id="c122"></a>
### 122. 自动归组前缀正则

- **唯一实现（全量）**：`worker.pure.GROUP_RE`（`config.AUTO_GROUP_RE`、`collect._group_of`、`config.set_project`、worker `duration` 共用）
- **口径**：**自动归组前缀正则**：未归属显式 `[[groups]]` 的任务按统一正则 `worker.pure.GROUP_RE` 提取前缀成组，页面固化分组与 worker 借比值估时共用。

<a id="c127"></a>
### 127. worker 用量历史与终止原因

- **唯一实现（全量）**：worker `load_hist`（`worker.pure.scan_jsonl`、`HistRows`、`Worker.hist_since`）、`Worker._job_pool` / `Worker._add_running` / `Worker.gpu_sample` / `measure.gpu_seconds` / `resume_use`、`Worker.usage_rec`、`Worker.usage_add`
- `fleetops._send_grace_stops` 经 `queuectl.graceful_stop_job` 发 `mode="grace_stop"`。`Worker.load_kills` 核对实例，停法生效后才记录来源。普通暂停、成组连带停和孤儿清理不算续租停。重启时 `_resume_stop_reason` 只沿用同次运行已恢复的停止状态。仅写停文件时缺少可接管的信号状态，原因退回未知。
- `Worker.finish` 和 `drain_unsettled` 按原认领提交一次，失效时清除原因。`pure.stop_reason` 按 `STOP_REASONS` 记[终止原因](../api.md#gpu-用量字段)，不从缺失退出码推断。`pure.ran_ok` 排除重排或带终止原因的耗时样本，资源峰值仍按 `pure.exit_ok` 看进程退出码。
- **口径**：**worker 增量读用量历史与记录写入**：按 `(inode, offset)` 增量扫 `usage.jsonl` 维护 `HistRows`（换 inode 或截短才整份重读）；任务结束、成组未跑连带失败与共享清单代收统一走 `Worker.usage_rec`。队列与单元在放行时固定执行机的 `pool`，池外写 `null`。接管沿用快照，缺归属才取当前策略。代收行只记结果，零卡秒。

<a id="c128"></a>
### 128. 进程树归集、CPU/IO 与挂起测量

- **唯一实现（全量）**：`worker.pure.proc_tree`；worker `scan_procs`、`job_procs`、`measure`（`proc_io`、`PEAK_WIN`、`use.sus_s`）、`job_sus`、`cpu_since`；页面 `ioText`（overview_js/home.js）
- **口径**：**进程树归集、CPU/IO 与挂起测量**：按 `worker.pure.proc_tree` 归集 PPID 树并按需并入独立进程组/会话（排除 worker 自身及其他任务树）；`measure` 汇总 CPU/IO 并累计 `T`（SIGSTOP）挂起秒数 `use.sus_s`，重启接管找回且在用时与预计结束中统一扣除。

<a id="c129"></a>
### 129. 主机 CPU/读写压力与共享盘慢基线

- **唯一实现（全量）**：worker `Worker.press`（`press_raw`、`press_rates`、`nfs_counts`、`local_dev`、`disk_counts`、`psi`）、`io_base`、`nfs_slow`、`Worker.slow`；看板曲线 `overview._series`
- **口径**：**主机 CPU/读写压力与共享盘慢基线**：周期采集 CPU 限流、共享盘读写延时、本地盘忙碌与 PSI（每 5 分钟落 `press.jsonl`）；共享盘慢基线取近 14 天有效样本 95 分位（下限 20 ms），超基线且达最小频次判为慢。

<a id="c130"></a>
### 130. 容器 CPU 限流与超核检测

- **唯一实现（全量）**：worker `thr_step`、`cpu_over`、`Worker.throttle`；看板 `collect._host_alerts`（`throttle:`）；页面 `thrText` / `thrTag` / `thrOver`（overview_js/core.js）
- **口径**：**容器 CPU 限流与超核检测**：限流按滞回阈值（`THR_HOT`/`THR_COOL`）持续满 `THR_HOLD_S` 才告警；超核看 1 分钟窗核数相对 `LABMON_CPUS` 比例与差值；门槛只在 worker 判定，看板与 `fit` 只读状态 `throttle`。

<a id="c131"></a>
### 131. GPU 利用率双口径、24h 均值与项目均值

- **唯一实现（全量）**：AMD CLI 解析 `worker.amd.Sampler`，单文件分发 `probe_source.standalone`，无 GPU 设备确认 `measure.linux_no_gpu` / `measure.darwin_no_nvidia`，卡表采样 `measure.gpu_table` / `measure.sample_gpu_table` / `Worker.sample` / `Worker.write_status`，准入经 `pure.admission_info` 排除旧卡与进程未核实的卡、推模式 `collect_gpus` / `EphemeralTracker._sample_once`（失败沿用卡槽，实时利用率未知）；worker `win_mean` / `Worker.util_window` / `busy_view`；看板 `overview._card_day` / `overview.gpu_busy`、`collect._hosts` / `gpu_mine`、`fleet.from_worker`；页面 `utilText` / `utilAvg` / `utilMine` / `gpuBusy`（common.js）、`fUtil` / `fCardU`（overview_js/fleet.js）
- **口径**：**GPU 利用率双口径、24h 均值与项目均值**：每 10 秒采样区分两口径——「在用时多高」（10m 窗剔除保活，供 `fit`）与「吃满程度」（10m/1h 窗纯保活记 0，供页面大字、24h 均值与常驻机 `gpu_idle` 告警）。`_progress_samples` 在同次运行同段内步数增长时标记 `advanced`，用 `collect.host_skew` 将执行机的 `last_ts` 换算到看板时间后判断窗口内推进（首采、换段首行不算）。计费机按实时利用率判空转，推进只补提示。项目均值按任务累计卡秒加权，跨窗按重叠时长比例折算。

<a id="c132"></a>
### 132. 共享盘慢时推迟盘扫与后台任务

- **唯一实现（全量）**：worker `Worker.io_yield`（`Disk.step`、`defer`、`stage_bg`）；页面 `diskProg`（overview_js/storage.js）
- **口径**：**共享盘慢时推迟盘扫与后台任务**：共享盘判定为慢时自动推迟盘扫与本地依赖拷贝，单件最多推迟 `IO_YIELD_MAX_S`。

<a id="c133"></a>
### 133. 读写拥塞嫌疑判定

- **唯一实现（全量）**：worker `Worker.io_suspect`（事件种类 `io_suspect`）
- **口径**：**读写拥塞嫌疑判定**：在跑任务已超同类历史 `SLOW_RATIO` 倍且共享盘慢时仅记一次 `io_suspect` 事件，同共享盘物理机归并不重复累加。

<a id="c134"></a>
### 134. `cpus=`/`io=`/`scratch=` 提示、线程环境变量与纯 CPU 绑核

- **唯一实现（全量）**：worker `hints`、`job_cpus`、`cpu_cap`、`cpu_env`（`THREAD_VARS`）、`alloc_master_port`、`Worker._cpu_affinity_pool` / `_pick_cpu_affinity`；页面 `hintText` / `estText`（overview_js/home.js）
- **口径**：**`cpus=`/`io=` 提示、线程环境变量与纯 CPU 绑核**：开跑导出 `LABMON_CPUS` 与线程变量（多卡按 `max(1, n // ngpu)` 分摊，含 `NUMEXPR_NUM_THREADS`，并预分 `LABMON_MASTER_PORT`）；真实 Linux CFS 配额另扣安全留白，未绑 `cpuset` 的纯 CPU 任务错峰 `sched_setaffinity`（触发 `cpu_shrink` 时同步收窄绑核上限）。

<a id="c135"></a>
### 135. 任务日志当次输出切片与探针尾读

- **唯一实现（全量）**：worker `START_RE`、`log_tail`；探针 `probe._tail` / `_attempt_lines` / `_pick_progress`
- **口径**：**任务日志当次输出切片与探针尾读**：以 `START_RE` 分隔当次输出并去重套话（OOM 仍看原文）；探针用有界尾读 `probe._tail` 丢弃窗口首行残片、每轮直读不依赖目录 mtime。

<a id="c136"></a>
### 136. 外来 GPU 进程检测与独占任务作废

- **唯一实现（全量）**：worker `Worker._classify_gp`（`measure.job_procs`、`keepalive.gpu_owners`）、`sample`、`gpu_now`、`other_cpu`、`intruders`、`void_check`、`void_job`
- **口径**：**外来 GPU 进程检测与独占任务作废**：`sample` 与独占准入复查 `gpu_now` 共用 `Worker._classify_gp`。先查 GPU 再扫进程树，复查仅遇到新宿主 PID 时重扫一次。`intruders` 区分本机和外部占用。本机整卡独占和拼卡都能预约排空，外占、缺卡不立屏障。

<a id="c137"></a>
### 137. 停下重排、孤儿 rank 清理与受控终止

- [运维代终止](access.md#c251)：固定公共代办机，严格锁读 `kills.json`，断连不重放。

- **唯一实现（全量）**：worker `note_stop`、`send_signal`、`send_stop`、`stop_job`、`void_job`、`load_kills`、`begin_kill` / `_arm_kill`、`poll_kills`、`has_kills`、`Paths.kills`、`osutil.is_pgrp_alive` / `stop_process_tree`
- **口径**：**停下重排、孤儿 rank 清理与受控终止**：作废、被挤掉、成组连带停、受控人工终止与外层退出后的孤儿 rank 清理统一经 `begin_kill`/`_arm_kill`/`poll_kills` 宽限升级 `SIGKILL`（避开 worker 与 `ka_mine_pgids()`，孤儿清理不改任务成败），停下重排经 `wake` 发 `void:` 唤醒会话。

<a id="c142"></a>
### 142. 外部内存/CPU 统计扣除保活进程树

- **唯一实现（全量）**：`worker.pure.proc_tree`；worker `mem_of`、`Worker.ka_cores`；组内 `fleet.analyze`（`mem_ka`）、探针 `fleet_probe.sh`
- **口径**：**外部内存/CPU 统计扣除保活进程树**：识别 GPU 上保活进程整棵子树（含不可停保活，跨轮按 PID+启动时刻防漏认），内存扣 PSS 之和确保预留与判定同口径。

<a id="c176"></a>
### 176. 主机其他项目聚合负载提示

- **唯一实现（全量）**：`worker.pure.other_load`、`worker.pure.other_load_text`（`fit.fit_list`、`api.status` 共用）
- **口径**：**主机其他项目聚合负载提示**：只读 worker 状态汇总除当前项目外的在跑数（去占位）、排队数（去占位与暂停）与最晚忙至时刻，绝不泄露他人项目名或任务名。

<a id="c177"></a>
### 177. 项目页主机 CPU 实时占用与时间线折线

- **唯一实现（全量）**：`collect._host_cpu`、`collect._add_hourly`；页面 `cpuView` / `hostSeries` / `tlHostHover`（page_js/core.js、page_js/timeline_view.js）
- **口径**：**项目页主机 CPU 实时占用与时间线折线**：优先复用新鲜 worker `cpu_used`/`cpu_quota`，不新鲜回退探针 cgroup 差分（0–100% 封顶），同步记录 30 天 `cpu_hourly` 并在时间线 GPU 区同轴叠画青绿 CPU 折线。

<a id="c178"></a>
### 178. 主机分类、传输模式、三类独立机所有权与共享域隔离

- **唯一实现（全量）**：`config.TRANSPORT_MODES` / `host_transport` / `is_agent` / `host_platform` / `host_share` / `share_host` / `is_standalone` / `host_owner` / `is_personal_host` / `is_public_standalone` / `host_shared_users` / `host_kind` / `host_ssh_key` / `home_key` / `shell_path`（能力投影见第 211 条 `caps.host_caps`）；前端标签见第 214 条 `hostTags`，管理权 `isPersonalStandalone` / `isOwnStandalone` / `isOtherPersonalStandalone`（overview_js/storage.js）
- **口径**：**主机分类、传输模式、三类独立机所有权与共享域隔离**：主机按正交属性 `transport`、`platform_kind`、`share`、`standalone` 与 `owner` 分类（能力投影统一走第 211 条 `caps.host_caps`）。`home_key` 严格隔离集群共享盘与各独立机本地 `worker_home`；三类独立机按 `host_kind`（`public`/`personal`/`owner_shared`，配置态与快照态等价）界定可见性与管理权。

<a id="c179"></a>
### 179. 独立主机目录防污染边界、敏感目录校验与外置运行目录

- **唯一实现（全量）**：`worker.pure.sensitive_root_reason` / `rewrite_queue_env` / `external_run_dirs` / `standalone_root_inside` / `standalone_root_hint` / `project_fence_paths` / `realpath_user_prefix` / `user_fence_inside` / `standalone_project_root`；worker `queue_root_ok` / `queue_user_fence_ok` / `project_dir` / `project_of`；看板 `workerctl._check_standalone_root`、`queuectl.allow_outside_root`（临时工作区复用 `caps.HostCaps.is_ephemeral_worker`）、`queuectl.new_queue` / `external_run_dirs`、`worker/ops.py`（`op_queue_new`、`op_job_log`）、`caps.host_env`
- **口径**：**独立主机目录防污染边界、敏感目录校验与外置运行目录**：独立主机默认用 `<data_root>/users/<小写账号>/projects/<项目>/`，远端实盘复核符号链接。仅个人机主可开启 `allow_outside_root` 原地直跑，但仍三层拦截根目录、系统目录及 `.ssh`/`.gnupg`，且 `queue new` 自动将 `QUEUE_STATE`/`QUEUE_LOGS` 外置至 `<data_root>/runs/<project>/<stem>_<hash6>/{state,logs}` 防污染源码仓。

<a id="c181"></a>
### 181. GPU 主机的保底 CPU 核、纯 CPU 封顶降 nice 与弹性放行

- **唯一实现（全量）**：worker `job_ngpu`、`snap_ngpus`、`gpu_cpu_reserve`、`_cpu_yield_reserve`、`cpu_limit`、`cpu_room_for`、`cpu_free_for`、`gpu_cpu_flex`、`cpu_only_nice`
- **口径**：有 GPU 和配额时静态留 `min(max(2, ngpus*2), cpu_cap//4)` 核。纯 CPU 封顶到剩余核数并降 `nice +10`。普通纯 CPU 还为同轮待跑 GPU 动态让核（`gpu_dyn_reserve`），因此等待时不立屏障。整机独占只扣静态保底。纯 CPU 实测挤占保底且有空卡时，`gpu_cpu_flex` 可在保底内放行非占位、非整机独占的低核 GPU 任务。

<a id="c182"></a>
### 182. 独立主机跨机历史转送与隔离

- **唯一实现（全量）**：`overview._keep_usage` 跳过代收行，按原键去重入库。`overview._hist_payload` 按项目授权调用 `worker_history.resource_history`，随 `min` 转送可选的 `stop_reason` 和 `attempt`。worker 经 `common.load_hist` 读取。
- `worker_history._hist_pick` 按目标机和授权项目集缓存最近一次选行。库身份、用量代次与限额不变，且窗口下界前移未越过最早入选行时复用。每次单独读取重置水印。
- **口径**：看板经 `overview._keep_usage` 与 `_hist_payload`（按主机权限与归属过滤防跨人泄露）将同类历史通过 `overview.fetch` `put`（stdin 传参避 `ARG_MAX`）下发为独立机的 `hist_shared.json`；worker `load_hist` 将其标为 `shared_hist=True`，仅喂给资源估计 `estimate` 与时长估计 `duration`，在公平份额 `share`、依赖 `dep_state`、盘扫 `disk_ends` 与空闲休眠 `_idle_start` 中显式跳过防污染本机状态。

<a id="c183"></a>
### 183. 临时盘与工作盘准入闸门（含滞回）

- **唯一实现（全量）**：`worker/measure.py` `MeasureMixin.disk_events`（`DISK_WARN_GB`、`DISK_STOP_GB`、`DISK_HYST_GB`）、`worker/core.py` `place`；看板 `collect._storage`；脱敏 `disk.public_disk_gate`；页面 `diskGateWhy`（common.js）、`workDiskAlertState` / `alertsOf`（overview_js/core.js）
- **口径**：**临时盘与工作盘准入闸门（含滞回）**：`measure.tmp_limits` 为闸门和暂存预算提供同一条停止线。POSIX 主机检查 `/tmp` 有效余量、inode 和可写性。低于 `tmp_stop_gb` 暂停接新，回升到恢复线才解除字节限制。未配置时 worker 按[临时盘容量](../schema.md)限制停止线与恢复增量。独立机另查工作盘配额与剩余空间（`DISK_WARN_GB=20`、`DISK_STOP_GB=10`、滞回 `DISK_HYST_GB=2`）并记 `disk_gate` 事件。任一触发即暂停本机接新，共享和联合队列仍由健康主机认领。看板 `collect._storage` 生成 `disk_low:<hid>:<root>` 告警，前端由 `workDiskAlertState`/`alertsOf` 统一展示。

<a id="c185"></a>
### 185. 自管本地缓存/临时目录清理

- **唯一实现（全量）**：`Worker.expire_scratch`、`Worker.after_commit` / `_clear_scratch`、`caps.FEATURE_NEEDS["scratch_expire"]`、`worker/cli.py` `clean_local` / `_running_scratches`、`workerctl.run_out`、`api.worker`、`POST /api/worker/clean`、`labmon worker clean`
- **口径**：**自管本地缓存/临时目录清理**：`worker/cli.py` `clean_local` 默认 `--dry-run` 预览，仅显式传 `--yes` 时执行删除；严格经 `realpath` 限定在 `<LOCAL>/{cache,jobs}` 范围内并跳过当前运行中任务目录，经 `POST /api/worker/clean` 与 `labmon worker clean` 暴露。清单任务因 ENOSPC 失败时立即复测临时盘，结果提交后仅回收该任务的临时目录，保留共享日志。普通失败保留现场。持久独立机 `Worker.expire_scratch` 每小时后台复用该入口，仅检查 `jobs/`。限速扫描确认目录及内容均超过 7 天未改，锁内复核目录身份、运行任务和活跃进程，再原子移出、锁外删除。缓存只作提示。

<a id="c187"></a>
### 187. 逐卡显存估算、归属与外部占卡

- **唯一实现（全量）**：worker `amd.process_rows` / `keepalive.gpu_owners` / `measure.unacct_vram`（空闲基线、独用估算与拼卡判定）/ `MeasureMixin.measure`（峰值与让出保护）/ `pure.UNSPLIT_VRAM` / `UNVERIFIED_VRAM` / `gpu_bindings` / `_gpu_mb` / `reserved_vram` / `UNACCT_FIELDS` / `unacct_note` / `unacct_lines`、`common.external_busy` / `intruders`、`pure.unacct_busy_cards`、`sched._merge_unseen_vram` / `_vram_release_blocked` / `_retained_pause` / `place` / `snapshot` / `policy` / `local_cards`、`forecast.sim_snapshot` / `shared_room`、`fit.fit_snapshot`、`keepalive.keepalive`；看板 `fleet.analyze` / `from_worker` / `_gpu_usage`、`fleetboot._active_gpu_people`、`borrow.can_borrow`、`caps.host_env`、`overview._to_worker`、`collect._probe_resources` / `_gpu_positions` / `_host_alerts`；页面 `UNACCT_VRAM_MIN_MB` / `unacctPaused` / `gpuUnacctInfo` / `gpuUnsplitBadges` / `gpuProcName`（common.js）、`hostGpuBlock` / `gpuSegs` / `resCard`（overview_js/home.js）、`hostNowSec`（overview_js/fleet.js）、`poolVramState` / `poolVramSegs`（overview_js/sched.js）、`kpiMemCard` / `resourcesCardInner` / `resourcesCard`（page_js/kpi.js、page_js/resources.js）
- **口径**：**未归因显存、归属与外部占卡**。`gpu_bindings` 与 `unacct_vram` 逐卡核对存活任务和计算进程。只有 PID 可见且全部匹配、显存列全部缺失时，独用按空闲基线估算，拼卡标 `card_only`（仅整卡显存）。只有 `external` 的活跃差额算外部干扰。项目与总览透传逐卡归属，逐卡暂停看 `room.unacct`，整机采样失败由 `pure.admission_info` 阻断 GPU 和独占准入；前端统一经 `gpuUnacctInfo` 渲染：`external` 保留警示色与外部占卡提示，`unknown` 以中性柔灰标注「未归属 / 进程不可见」，`unavailable` 以淡灰标注「查询失败」（维持暂停时如实说明）。组内使用记录把 `UNSPLIT_VRAM` 两种状态算作实验，命令行共用 `unacct_note`。自用卡不可拆分的用量（`unknown`、`card_only`）和刚启动未测的显存由 `snapshot` 调 `_merge_unseen_vram` 合账，准入与推演共用 `card_free`，不再分别回补。`_vram_release_blocked` 统一拦下显存未核实或差额超底噪时的提前让出。借用机保留物理预留。借前核验和维护排空均拦下归属不明或查询失败（`unavailable`）的卡。`measure` 保留已测峰值，`press` 在本轮 `other` 更新后采样。阈值、显存让出与暂停规则见 [worker 准入](../worker.md#准入)。

<a id="c188"></a>
### 188. WSL2 环境检测与 `/mnt/[a-z]/` 9p 路径预警

- **唯一实现（全量）**：`worker/pure.py` `is_wsl_mnt` / `wsl_mnt_warn`（`WSL_MNT_RE`）；worker `measure.is_wsl`、`cli.ls`；看板 `api.check`、`exthost.test_external`；页面 `extHostDrawer`（overview_js/account.js）
- **口径**：**WSL2 环境检测与 `/mnt/[a-z]/` 9p 路径预警**：worker 识别 WSL2 写 `info.wsl = true`；独立主机 `data_root` 落于 `/mnt/[a-z]/` 时由 `is_wsl_mnt`/`wsl_mnt_warn` 在 `worker status`、`labmon check`、`host test` 与接入抽屉给出性能风险提示并建议改至 Linux ext4（不硬阻断）。

<a id="c190"></a>
### 190. macOS 轻量 POSIX 采集回退、桌面留核与无 `setsid` 启动

- **唯一实现（全量）**：`worker/common.py` `posix_fallback_ok` / `parse_lstart` / `parse_boottime` / `MACOS_RESERVE_CPUS`；`worker/measure.py` `is_darwin` / `is_apple_silicon` / `sysctl_val` / `parse_ps_time` / `parse_ps_procs` / `parse_vm_stat` / `darwin_mem_info` / `darwin_cpu_quota` / `host_cpu_ticks` / `mem_of` / `apply_cpu_quota`；`worker/cli.py` `run --daemon`、`workerctl.run_out`、`worker/core.py` `sample`、`worker/sched.py` `ram_margin` / `cpu_line`
- **口径**：**macOS 轻量 POSIX 采集回退、桌面留核与无 `setsid` 启动**：macOS 无 `/proc` 与 cgroup 时，worker 经 `sysctl`、`vm_stat` 与 `ps`（仅按 `ppid+pgid` 归集，不依赖 `setsid`）回退采集内存、CPU 配额与进程树，桌面默认留核 `MACOS_RESERVE_CPUS=2`（允许 `cpu_quota` 覆盖）；后台守护用 `start_new_session=True` 与便携 `base64 -d/-D` 启动。

<a id="c191"></a>
### 191. 任务绑卡环境变量、ROCm 物理卡与 MPS 单逻辑卡互斥

- **唯一实现（全量）**：`worker/measure.py` `gpu_table` / `mps_gpu` / `accel_kind` / `recover_binding` / `accel_env`（`Worker.start`、`Worker.grant` → `slot_main`）、`worker/sched.py` `_place` / `policy` / `local_cards`、`worker/fit.py` `fit_snapshot` / `card_lines`、`worker/core.py` `adopt`；看板 `caps.host_env`、`overview._to_worker`、`collect._hosts` / `_host_alerts`、`api._card`；前端 `overview_js/home.js`、`page_js/`
- **口径**：**任务绑卡环境变量、ROCm 物理卡与 MPS 单逻辑卡互斥**：Apple Silicon 经 `mps_gpu` 按统一内存 `MPS_MEM_FRAC=0.65`（保底留白 `MPS_MEM_RESERVE_GIB=4.0`，可用 `mps_vram_gb` 免重启覆盖）抽象为单逻辑卡，放行执行单卡互斥（`WHY["mps_busy"]`，无 GPU Mac 报 `no_gpu_darwin`），看板豁免 MPS 主机 `gpu_idle` 告警。清单与单元共用 `accel_env` 导出 `LABMON_ACCEL=mps|cuda|rocm|cpu` 和 `CUDA_VISIBLE_DEVICES`。CUDA 默认按 UUID 绑定以避开 `FASTEST_FIRST` 枚举差异，ROCm 在 Linux 先筛 ROCr 再按逻辑号设 HIP，Windows 只设 HIP 物理号。整组普通 NVIDIA 卡或 AMD 卡按同序导出 `gpu_table` 采样的 `i` 到 `LABMON_GPU_INDICES`，其余置空。拆子进程保留 UUID，逻辑号与整数框架用法见[绑卡指南](../worker.md#gpu-绑卡与整数卡号)。

<a id="c193"></a>
### 193. 受控队列读写 API、路径围栏、跨项目互斥、编辑/终止/重跑与受限日志

- **唯一实现（全量）**：`worker.pure.log_lines`（任务日志按回车折叠）、`util.clip_line`（队列命令与状态尾行）、`queuectl.py`（`QUEUE_MAX_BYTES`、`check_queue_path`、`check_cross_project`、`joint_fences`、`_target_dirs`、`project_layout`、`user_root_prefix_for`、`check_user_root_fence`、`pool_for_target`、`validate_job_name`、`validate_line`、`validate_par`、`rewrite_par_header`、`validate_new_queue_name`、`build_env_text`、`check_local_cycle`、`_resolve_queue_target`、`_resolve_env_source`、`_resolve_env_disk_fallback`、`ls_queues`、`add_jobs`、`rm_jobs`、`retry_jobs`、`move_jobs`、`set_par`、`new_queue`、`kill_job`、`read_job_log`）、`storage.project_dirs` / `projects_dir` / `project_fence` / `allow_outside_root`、`config.check_user_root_prefix`、`cli_contract.parse_queue_target`；重跑回执 `link._retry_receipt`、重跑审计 `records.retry_audit`；远端执行复用 `link.link_for(h).op` → `worker/ops.py`（第 213 条）；路由 `GET/POST /api/queue/*`、`__main__.cmd_queue`
- **口径**：**受控队列读写 API、路径围栏、跨项目互斥、编辑/终止/重跑与受限日志**：`queuectl.py` 为全部 `GET/POST /api/queue/*` 与 `labmon queue` 入口提供统一校验：限制清单大小、由 `_target_dirs` 装配主机、模板和 `disk.member_dirs` 的结果。`storage.project_dirs` 与 `storage.projects_dir` 生成个人前缀和默认项目目录，`check_user_root_fence` 经 `_directory_account` 区分操作人与存量项目主人，逐目标调用 `storage.project_fence`。队列操作拦截跨项目路径冲突与本地环依赖，`--env-from` 优先读已登记队列未命中时经完整围栏校验受控回退读盘；远端读写统一经 `link.link_for(h).op` 调用 `worker/ops.py`（见第 213 条），写操作记 `queue_edit`/`kill` 审计事件。详见[接口文档](../api.md)。

`queuectl._converted` 仅给原池转换、仍有该池授权的同盘联合清单提供旧入口，歧义时改用 `domain`。`queuectl._check_registered` 核对原登记与读取身份。`api._worker_pool_fit` 的域分支经 `_read_queue_groups` 批量代读，按 `pool.joint_capacity` 评估。联合清单按项目主人展开每个允许池的实际前缀。`queuectl.joint_fences` 逐个核验交集，互斥时拒绝。`worker.ops.joint_dirs` 复核清单根、正文、环境文件及其来源、状态与日志的真实路径。

<a id="c197"></a>
### 197. worker 跨平台薄 OS 适配层（原生 Windows）、路径归一化与 `.env` 解析

- **唯一实现（全量）**：`worker/pure.py` `WIN_DRIVE_RE` / `is_abs_path` / `has_path_anchor` / `is_win_relative` / `norm_path` / `list_path` / `path_key` / `path_parts` / `path_under`；`worker/osutil.py` `is_windows` / `win_probe_ok` / `clk_tck` / `default_local_dir` / `default_rootfs` / `find_nvidia_smi` / `lock_file` / `unlock_file` / `file_lock` / `atomic_replace` / `WinJob` / `is_pid_alive` / `is_pid_zombie` / `is_dead_proc_stat`（`common.cmdline` 共用）/ `is_pgrp_alive` / `stop_process_tree` / `stop_worker_process` / `stop_requested` / `clear_stop_request` / `parent_guard_from_env` / `parent_guard_reason` / `daemon_popen_kwargs` / `job_popen_kwargs` / `job_nofile`（清单任务与单元共用） / `no_window_kwargs` / `resume_process_threads` / `set_low_priority` / `reap_children` / `parse_dotenv` / `queue_dirs` / `merge_env` / `inject_py_path` / `win_shell_kind` / `build_job_command` / `cleanup_job_files` / `is_reparse_point` / `write_queue_stop_win` / `win_mem_info` / `win_host_cpu_ticks` / `win_boot_time` / `win_proc_tree` / `win_proc_start_ft`（客户端与 worker 共用轻量进程树与原始 FILETIME）/ `win_proc_start` / `win_scan_procs` / `win_cmdline`；计划任务脚本 `tools/win/install-worker-task.ps1` / `uninstall-worker-task.ps1`
- **口径**：**worker 跨平台薄 OS 适配层（原生 Windows）、路径归一化与 `.env` 解析**：绝对路径只认 POSIX 根、带根分隔符的盘符路径和 UNC。`D:`、`D:work` 和 `\work` 依赖当前目录或盘符，规整时保留相对语义，不能用作清单根或目录内的相对文件名。调度与推演共用同一套逻辑，通过纯标准库薄层 `worker/osutil.py` 与 `worker.pure` 跨平台路径归一化（兼容盘符与反斜杠）支持原生 Windows：Win32 `LockFileEx` 文件锁、Job Object 进程树强杀（worker 退出前 `detach()` 保留在跑任务可接管）、`is_pid_alive` 跨平台唯一探活（含 POSIX 僵尸态识别）、测试父进程守卫 `parent_guard_from_env`、纯 Python `parse_dotenv`（自动将 `PY` 环境目录注入 `Path`）。调度器、队列操作、Agent 清单初始化和日志读取都用 `worker.osutil.queue_dirs` 展开目录。`worker.osutil.run_bounded` 统一限时回收和单飞，`smi_in_d_state` 只读检查已有挂起进程。`tools/sync_probe.py` 将共享段生成到独立探针，`collect.run_probe` 按 UTF-8 读取并经标准输入发送。Windows 通过 `tools/win/install-worker-task.ps1` 创建常驻计划任务，默认旁路保活。详见[部署文档](../deploy.md#原生-windows-worker-常驻计划任务不依赖-wsl2)。

<a id="c198"></a>
### 198. 出站 HTTPS Agent 通道、两级哈希增量同步与防卡顿软上限

- **安装**：`agent.start_guide` 生成 CLI 与下载命令；`labmon agent` 透传 `labmon_agent.main`，隔离安装时 POSIX 用固定软链、Windows 用稳定启动器。
- `_install_service` 按主机生成安装清单。手动与自身[卸载](../deploy.md#常驻-agent-卸载)共用 `_uninstall_service`。`_AgentSupervisor` 先续办卸载，再探测删除，最后恢复[自动更新](../deploy.md#常驻-agent-自动更新)。`_RevocationTransport` 逐请求挑战，`_RevocationBinding.verify` 统一验签。`_ResidentAgent` 经匿名管道通知启动器，`_begin_uninstall` 锁定安装代次并持久化删除编号，阻止交接和回滚。`_finish_credentials` 在服务清理成功后先确认再删凭据。
- **永久删除**。同名主机用 `config._host_generation` 区分代次。`exthost._remove_permanent` 统一删机和删号，`agent.prepare_deletion` / `maintain_deletions` 提交和恢复墓碑。`provision_revocation` 仅在可信安装时建立独立密钥，`revocation_response` 处理[签名 410 与受限完成确认](../api.md#常驻-agent-永久删除回执)。未确认保留 180 天，确认后再留 7 天。轮换、切 SSH 和临时机释放不产生墓碑。
- **子命令**：`labmon_agent._prefer_console_python` 为 Windows 子命令选 `python.exe`（常驻用 `pythonw.exe`），`_run_child` 隔离 stdin、无窗执行并清理超时进程树。

- **唯一实现（全量）**：`config.TRANSPORT_MODES` / `host_transport` / `is_agent` / `share_host`；增量哈希 `worker/pure.py` `sync_content_hash` / `probe_queue_hashes` / `probe_hashes` / `build_probe_delta` / `merge_probe_delta`；服务端 `agent.py`（`TOKEN_PREFIX`、`AGENT_STALE_S`、`ALLOWED_OPS`、`issue_token`、`revoke_token`、`token_info`、`auth`、`sync`、`sync_wakes`、`poll`、`ack`、`bundle`、`agent_source`、`dispatch`、`fetch_overview`、`probe_for_project`、`project_init`、`override_one`、`clear_overrides`、`clear_stopped`、`reset_hist`、`stop_managed_worker`、`worker_run_out`、`start_guide`）；路由 `serve.AGENT`、`/api/agent/*`；客户端 `labmon/labmon_agent.py`（`LabmonAgent`、`_AgentSupervisor`、`_run_agent_controller`、`_UpdateStore`）；防卡顿软上限 `worker/sched.py`（`mem_quota_gb`、`vram_quota_gb`）
- **口径**：**出站 HTTPS Agent 通道、两级哈希增量同步与防卡顿软上限**：`transport = "agent"` 面向无入站 SSH 的固定机与个人机，复用全部上层调度与 UI。每机颁发绑定 `host_id` 的独立 `lma_...` 令牌（仅存 SHA-256，与用户令牌隔离），双端硬编码白名单 `ALLOWED_OPS` 禁任意 shell。`/api/agent/sync` 支持 gzip 限额解压与 `worker/pure.py` 两级零漂移增量同步（整份哈希跳过 + 清单级增量合并，失配自动回退全量）；可选主机软上限 `mem_quota_gb`/`vram_quota_gb` 防个人本机卡顿。详见[工作台文档](../workbench.md#连通内网与租期)。

<a id="c209"></a>
### 209. 调 `par` 提示（余量卡与可提前时长）

- **唯一实现（全量）**：worker `forecast.par_hints`（`par_rows`、`spare_cards`、`par_more`、`PAR_GAIN_MIN_S`）、`sched.solo_cards` / `solo_note` / `busy_cards`、`plan_lanes`；看板 `collect._par_hint`
- **口径**：**调 `par` 提示（余量卡与可提前时长）**：并行窗口占满且仍有待跑行、同时存在余量卡（`local_cards` 且近 `UTIL_WIN_S` 无新起行）时，在当前快照上经 `place` 估算可增放行数（仅提示值行遵守 `solo_cards` 双向隔离），再换新 `par` 重推一遍确认可提前满 `PAR_GAIN_MIN_S` 后仅向会话发 `par:` 提示；仅作估时，真放行照过加行门槛。

<a id="c212"></a>
### 212. 任务统一只读环境变量（`$LABMON_PROJ`/`$LABMON_PUBLIC`/`$LABMON_SHARED` 与全主机硬件自省及 Colab 扩展）

- **唯一实现（全量）**：`worker.pure.TASK_ENV_KEYS` / `COLAB_TASK_ENV_KEYS` / `task_env` / `apply_task_env`、`worker/measure.py`（`hw_env_info`）、`worker.common.task_shared_root` / `disk_mounts` / `WorkerHomeMixin.shared_root` / `public_root` / `shared_mounts`、`worker/core.py`（`start` / `grant` / `qenv`）、`worker/queue.py`（`worker add` 只从 Agent 环境登记本槽租约，`task_environment` 共用依赖检查和启动的变量，`task_dirs` 统一租约与普通队列的项目根、执行起点、共享根、公共根、缓存和临时目录，`env_of` / `check_needs` 与启动、写回、清理共用）、`worker.pure.check_drive_mount`（手工 Agent、Notebook 和中继共用）、`worker/cli.py`（`slot_main`）、`labmon_agent.EphemeralAgent._build_worker_env`、`caps.FEATURE_NEEDS["task_env"]`
- **口径**：**任务统一只读环境变量（`$LABMON_PROJ`/`$LABMON_PUBLIC`/`$LABMON_SHARED` 与全主机硬件自省及 Colab 扩展）**：所有 `runner == "worker"` 执行端（共享盘、独立机、Windows/macOS 个人机、Colab 临时 Agent 与 `slot`）启动任务前统一经 `worker.pure.apply_task_env` + `worker.measure.hw_env_info` 注入只读环境变量：`$LABMON_PROJ` 为本机项目工作目录绝对路径，`$LABMON_PUBLIC` 为公共资源根，`$LABMON_SHARED` 为跨机共享根。任务、`.env` 和 `needs=` 预检按 `WorkerHomeMixin.public_root` 和 `shared_root` 注入。独立机仅有本机公共根，临时实例优先用本槽准备的公共缓存，未声明时沿用显式公共根或已挂载的 Drive。`slot` 优先采用授权中的 `public`、`shared`（含空串）。`$LABMON_GPU_TYPE` 为实际分配 GPU 型号（纯 CPU 留空 `""`），`$LABMON_VRAM_GIB` 为实际分配卡中最小单卡显存 GiB（未知留空 `""` 绝不伪造 `0`），`$LABMON_RAM_GIB` 为任务可用内存 GiB（受 `mem_quota_gb` 约束，未知留空 `""`）；Colab 池额外注入 `$LABMON_COLAB_POOL`、`$LABMON_HIGH_MEM`、`$LABMON_WORK_DIR`、`$LABMON_OUT_DIR`、`$LABMON_CKPT_DIR`。推模式 `track()`/`attach` 不拉起子进程不注入。

<a id="c213"></a>
### 213. 统一主机传输适配层与唯一远端队列操作模块

- **唯一实现（全量）**：`labmon/link.py`（`Link`、`SSHLink`、`AgentLink`、`PushLink`、`link_for`、`needs_lan`、`ensure_lan`、`build_ssh_ops_invocation`、`_ssh_reply`、`_retry_receipt`、`LinkError`、`UnsupportedOpError`、`LinkTransportError`）、`reply_contract.unique_reply_fields` / `valid_retry_success` / `_valid_retry_identity` / `RETRY_UNCERTAIN`、`lan.targets`；`labmon/worker/ops.py`（`run_op`、`OPS`、`OPS_NAMES`、`check_cycle`、`rewrite_par_header`、`_ListLock` 与 12 个 `op_*`）；`labmon_agent._load_worker_ops` / `_exec_worker_op`
- **口径**：**统一主机传输适配层与唯一远端队列操作模块**：`labmon/link.py` 按 `caps.host_caps(h).link` 分发至 `SSHLink`/`AgentLink`/`PushLink` 统一 `fetch`/`put`/`op`/`needs_lan`（不支持操作经 `caps.supports` 抛 `UnsupportedOpError`）。远端队列读写与受限日志统一收口至纯标准库 `labmon/worker/ops.py`（12 个 `op_*` 共用 `_ListLock` 与 `worker.pure`），`build_ssh_ops_invocation` 首轮只发操作参数及原始、精简两版摘要（`sha`、`packed_sha`）。引导脚本按顺序校验 `labmon_worker.py` zipapp 与散装 `worker/{pure,osutil,ops}.py`，命中直接导入。仅在执行前返回 `need_bundle` 时，`SSHLink.op` 在同一时限内补传一次 `bundle`，纯内存执行。`queue_retry` 的 SSH 补包只接受退出码 0 和唯一的 `{"need_bundle":true}`。`link._retry_receipt` 核对退出码和内外状态，用 `valid_retry_success` 与 CLI 共检任务、代次和目录身份。原生池在 SQLite 事务内取 `retried_attempts`，按原尝试号或结束时间清账。重跑结果不明时停止派发并唤醒采集。客户端写请求复用 `client._NoRedirect`，禁止跳转后换入口重发。清账读写失败时保留成功回执并附 `state_warning`。审计异常由 `records.retry_audit` 在服务日志保留补录信息，不阻塞清账和唤醒。共享池日志由 `read_job_log` 复用 `pool_running_hosts` 精确匹配任务，`workerctl.via_candidates` 在既有候选内按 `_rank_online` 排序。远端 `_queue_dirs` 一次解析环境，`op_job_log` 只在清单未命中时查状态。Agent 经 `_exec_worker_op` 同源调用并在敏感围栏参数上校验 `require_current_bundle`。
