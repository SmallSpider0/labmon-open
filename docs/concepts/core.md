# 唯一实现口径：核心基建、通知、报告与测试

返回 [唯一实现主索引](../concepts.md)。本页收录：SSH/状态/锁/租约、通知、问题报告与事件、配置、SQLite 热表、部署与测试运行器。

<a id="c1"></a>
### 1. ssh 参数与执行；按主机隔离长连接与专用密钥

- **唯一实现（全量）**：`lan.ssh_argv`（`ctl_path`、`ext_known_hosts`）、`lan.host_ssh_argv`、`lan.close_host_ssh`、`lan.ssh_run`（`_master_alive`）
- **口径**：外部机隔离密钥与 `ext_known_hosts`。看板进程按 (ControlPath, port, target) 给背景、核心、交互各留 2 槽，不互借。默认交互，`background=True` 兼容背景。冷连单飞，活连接并发复用。排队计入原超时，未发出抛 `lan.SshBusyError`，不记断网。仅可重放采集在原连接失效后原槽重试一次。

<a id="c2"></a>
### 2. 远端持久化代码仅取 main 已提交版本；轻量 zipapp 打包

- **唯一实现（全量）**：`workerctl.committed`（`DEPLOY_REF`、`committed_tree`、`worker_bundle`）、`agent.agent_source`、`workerctl.worker_zipapp_bytes`（`workerctl._ephemeral_runtime_source`、`_bundle_probe`、`_strip_py_source`、`workerctl.WORKER_ZIPAPP_MAX_BYTES`）
- **口径**：**远端持久化代码仅取 main 已提交版本；轻量 zipapp 打包**：传到服务器持久使用的 `labmon_worker.py`、`worker/*.py`、`ka.sh` 与共享盘 README 仅取 `main` 已提交版本，不带未合并分支或脏工作区。常驻 Agent 初装与更新取 `deploy.RUNNING` 指定的部署提交，经 `probe_source.standalone` 组装。临时 zipapp 将 `_ephemeral_runtime.py` 解包为 `labmon_agent.py`。探针与 `worker/osutil.py` 完全相同的生成段只存一次，直接解压时从同包导入，正式安装按条目注释中的行区间还原独立探针。`_strip_py_source` 去掉注释和文档串、压缩空白，保留回溯行号。仅临时包将 `ka.sh` 顶部六行用法说明置空，保留解释器行和脚本正文。体积上限见 `workerctl.WORKER_ZIPAPP_MAX_BYTES`，测试另校验打包预算。

<a id="c3"></a>
### 3. 本机是否在内网；主机是否需要内网；按主机并行探测

- **唯一实现（全量）**：`lan.check`、`lan.gather`、`link.needs_lan`、`link.ensure_lan`（`Link.needs_lan`）
- **口径**：**本机是否在内网；主机是否需要内网；按主机并行探测**：主机是否依赖内网由 `link.needs_lan` / `ensure_lan` 一处判定（`SSHLink` 看是否配了 `ssh` 目标，`AgentLink`/`PushLink` 恒不需要）。`lan.gather` 按主机并行探测、各走独立长连接，远程失败时复检本机是否离开内网。

<a id="c4"></a>
### 4. 整文件原子覆盖写

- **唯一实现（全量）**：`state.write_atomic`（支持 `str \| bytes`，`save_json`、`serve._OfflineHTML`、`web_assets.WebAssets.write_page`、`users.json`、头像落盘共用）
- **口径**：**整文件原子覆盖写**：先写同目录临时文件再原子改名；需要 `0600` 权限时建临时文件即设定，不产生半写状态或短暂放宽权限窗口。

<a id="c5"></a>
### 5. 本机状态根目录与 `overview/` 目录

- **唯一实现（全量）**：`state.state_root`、`state.state_dir`
- **口径**：**本机状态根目录与 `overview/` 目录**：状态根目录取 `LABMON_STATE`（缺省 `~/.local/state/labmon`），工作台状态置于其下 `overview/`，`tools/issue_watch.py` 已见记录也存此根下。

<a id="c6"></a>
### 6. 文件缓存变更签名

- **唯一实现（全量）**：`worker.pure.file_sig`（看板 `state.file_sig` 复用；worker `fsig` 传 `strict=True`）
- **口径**：**文件缓存变更签名**：以 `(inode, st_mtime_ns, size)` 作为变更签名，避免仅比 `st_mtime` 在同一时间戳粒度内连写漏读；看板 `state.file_sig` 与 worker `fsig(strict=True)` 共用 `worker.pure.file_sig`。

<a id="c7"></a>
### 7. JSON 状态文件与快照进程内缓存

- **唯一实现（全量）**：`state.load_json`、`state.load_json_strict`、`state.save_json`、`state.cache_flight`、`state.cached_json`（`state.snapshot`、`serve.Project.snapshot` 共用）
- `load_json_strict` 仅在文件不存在时返回默认值。读改写遇到损坏或读取错误应停止写入。`save_json` 原子写入紧凑 JSON，传 `with_sig=True` 可取本次写入的签名，签名由 `write_atomic` 在改名前取得。工作台与项目快照经 `state.cached_json` 按路径与 `file_sig` 缓存（`_SNAP_CACHE_MAX=16`），返回顶层浅拷贝。快照按路径、响应按缓存和查看者逻辑键合并并发构建。等待者醒来重新核对版本，响应还需核对权限。
- **全局快照**只由 `snapshot_owner` 写入。采集在读取项目摘要前取得基线，发布前复核主节点、实例和全量版本。若已有另一轮发布，看板放弃旧候选并重采。登记、上限和项目告警摘要按基线后的回执合并。告警六字段整组替换，缺省的翻译和池摘要随旧值清除。项目快照仍由 `waits.publish_snapshot` 和 `waits.ack_pending_no_work` 写入。
- **锁序**为主机锁、项目登记锁（按需持有），再取全局快照路径的 `state._lock` 和独立的 `snapshot.lock` 文件锁。快照锁不可重入，锁内不访问远端、不写数据库、不清响应缓存、不通知。读者不取写锁，修改登记前复制受影响的行、队列列表和队列字典。
- **中断恢复**依赖私有的 `overview/snapshot.owner.json`，记录实例、提交序号、全量序号及发布时间、登记保护和未合并变更。写端准备同目录临时快照，记录新旧签名及待提交的撤销表，替换快照后再完成撤销表和协调记录。有待提交时，目标签名匹配就补交，仅旧签名匹配则中止，两者都不符或文件损坏则拒写。
- **外部替换**且无待提交时，写端校验快照后换代，以文件修改时间作为最近全量时间，清空旧版本、登记保护和未合并变更。快照被删除时仅全量采集可重建基线。冷备不带协调记录、锁和临时文件，恢复后从已有快照建立新实例。

<a id="c8"></a>
### 8. JSONL 读写（低频纯文件与远端 worker 共享盘）

- **唯一实现（全量）**：解析共用 `worker.pure.parse_jsonl` / `read_jsonl_from` / `scan_jsonl`；看板 `state.parse_rows` / `load_rows` / `iter_rows` / `read_rows_since` / `cached_rows_since` / `cached_rows_state` / `cached_rows` / `append_rows` / `append_row`；worker `load_jsonl` / `append_jsonl`（服务端热表见第 206 条 `store.py`）
- **滑窗**：`state.cached_rows_since` 逆向冷读基本有序的日志，追加时从最后一个换行续读。按进程、绝对路径和时间字段隔离，缓存行及其嵌套值只读。文件替换、截断或扩大窗口时重建。按结束写入、按开始筛选的用量明细不得使用早停。
- **主机曲线**：`host_series` 统一追加、裁剪、窗口读取、流式读取、签名和清理。线程锁与旁路文件锁覆盖同一主机的迁移和读写。常规主机首次追加时按 UTC 日迁移，逐日核对行数和时间边界，连同发布标记原子改名，最后删除旧文件。中断后按发布标记选择完整版本。同一时刻的样本全部保留。所有节点常规主机及可恢复备份完成迁移后，旧单文件兼容可删。临时主机继续使用单文件。
- **口径**：**JSONL 读写（低频纯文件与远端 worker 共享盘）**：逐行解析共用 `worker.pure.parse_jsonl`，按保留期修剪或 `keep=None` 仅追加，写侧按文件加锁。读侧按场景分层：流式 `iter_rows`、64 KiB 逆向窗口 `read_rows_since`、只追加字节偏移增量读 `scan_jsonl`、以及带内存预算与 key `sys.intern` 的 `cached_rows_state`。服务端 4 张热表已迁入内置 SQLite（见第 206 条）。

<a id="c10"></a>
### 10. 时刻文字与解析

- **唯一实现（全量）**：`worker.pure.parse_tz_offset` / `tz_from_offset` / `local_tz_offset` / `fmt_tz_time` / `parse_iso_time` / `epoch_tok` / `parse_epoch_tok`；看板 `config.fmt_time` / `parse_time`；CLI `__main__.parse_until`；探针 `probe._local_tz_offset` / `_attach_local_tz` / `_parse_ts` / `_parse_epoch_tok`
- **口径**：**时刻文字与解析**：跨主机/共享盘落盘的 `queue.log`、`ka.sh` 日志带明确时区偏移 `±HH:MM`，`current` 附 `t<epoch>`、`reg.json` 附整型 `added_t`，统一收口于 `worker.pure`（Python 3.8 纯标准库）。`config.parse_time` 默认仅认绝对时刻，相对写法只在 CLI 传 `rel=True` 解析并落盘为绝对时刻；单文件探针 `probe.py` 内置同口径偏移与夏令时补全。

<a id="c11"></a>
### 11. 项目快照过期门槛

- **唯一实现（全量）**：`config.stale_limit`（`STALE_RUNS`、`STALE_PAD_S`）、`waits.collector_stale`、`WAIT_OFFLINE_MAX_S`、`serve.Overview.cfg_info`；页面 `cfAlerts`（overview_js/project.js）
- **口径**：**项目快照过期门槛**：统一按 `max(3 × 采集间隔, stale_min) + 1 分钟` 计算，供 `waits.collector_stale`、项目页顶栏过期标红、「项目配置」提示及 `labmon wait` 离线重连提示共用；连不上看板满 `WAIT_OFFLINE_MAX_S` 后退出。

<a id="c12"></a>
### 12. 时刻必须在将来校验

- **唯一实现（全量）**：`config.check_future`（`parse_until` 复用）
- **口径**：**时刻必须在将来校验**：借用约定、优先到期与 CLI 到期参数统一经 `config.check_future` 拒绝过去时刻，CLI 将 `ConfigError` 转为非零退出。

<a id="c15"></a>
### 15. 看板系统托管服务与 launchd bootstrap 重试

- **唯一实现（全量）**：`service._write_and_restart`、`service.launchctl_bootstrap`（exit 5/EIO 重试，供 `colab_host.install_service` 共用）、`service.unit_text`（`DEFAULT_MALLOC_ARENA_MAX`、`_unit_has_arena_limit`）、`service._args`、`service.restart` / `restart_later` / `stop` / `installed`
- **口径**：**看板系统托管服务**：按 `service.MANAGER` 自动适配 macOS launchd 与 Linux systemd 用户单元；Linux 单元默认注入 `MALLOC_ARENA_MAX=2`（见第 217 条），详规格见[部署文档](../deploy.md#装看板服务linuxsystemd)。

<a id="c16"></a>
### 16. 服务日志、系统通知、推送矩阵/类别校验、轻量审计

- **唯一实现（全量）**：`service.log`、`service.notify` / `_enqueue` / `_deliver` / `_summary` / `_send_one` / `push_version` / `user_push` / `push_view` / `set_user_push` / `user_push_test` / `notify_test`；类别与发送在 `labmon/push.py`（`SEVERITIES`、`severity`、`dnd_active`、`EVENT_CATS`、`EXTRA_CATS`、`ALL_CATS`、`CAT_LABELS`、`event_cats`、`all_cats_meta`、`require_cat`、`parse_mute`、`normalize_bark_key`、`personal`、`one`、`body`、`split_notice`、`target_meta`、`target`）；定向推送矩阵 `users.person_notify_accounts`、`fleet.holder_notify_accounts` / `notify_tick` / `lease_notices`、`serve.push_host_users` / `Project.push_owner`、`health.status_active_projects` / `health.active_host_projects` / `users.host_project_users`、`colab_pool.model._notify_colab_grab`（抢卡按 `host_lease` 发池主，预算按 `project_alert` 发提交人）；审计 `records.log_notify` / `notify_category` / `notify_result`；页面 `PUSH_CATS_DEF` / `pushCatLabel` / `pushCatDesc` / `pushCatLocal` / `pushCatsFor` / `pushCatBadge` / `pushTargetText` / `notifyResultMeta` / `notifySummaryText` / `notifyReasonText` / `isPushConfigured` / `pushRecommendBanner` / `pushRecommendDismissed` / `dismissPushRecommend`（common.js，支持可选 `ttlMs` 限时暂隐与 `target`）、`pushSec` / `recentPushSec`（overview_js/account.js）、`isMyProjectPage` / `projectPushBanner`（page_js/charts.js）
- **口径**：**服务日志、系统通知、推送矩阵/类别校验、轻量审计**：服务日志落盘至 `service.LOG`；手机推送统一只读各目标账号的 `notify.d/<账号>.toml`（支持 Bark/ntfy，后台线程发送，防 SSRF 白名单限官方与管理员已落盘同渠道地址）。`i18n.Notice` 是带中文原文的字符串，`overview.AlertNotice` 继承它携带主机与回执。`service._render` 按语言生成标题与正文，同批同类按端点和完整渲染结果去重，多条合为一条摘要。通知可携带严重度，未标记时沿用批次参数（默认 `warn`）。同批取最高级，未开 `include_info` 时剔除混入的恢复与例行信息，摘要按实际发送条数记 `count`，例行成功默认静音，预备续租成功与失败归 `fleet_ops`。掉线、6 小时内到期、熔断、租约损坏、维护失败或超时及宿主机重启风险为 `urgent`，可穿透免打扰。普通用户回执由 `users.event_view` 仅投影安全字段。系统通知经有界队列单线程发送，试推同步发送，均由 `_send_one` 调用 `push.one`，逐账号审计。`service.notify` 强制校验 `cat ∈ push.EVENT_CATS`（测试推送固定为不可静音的 `test`），发送结果（成功/拦截/失败）全量记入 30 天轻量推送审计且零密钥。全站定向推送矩阵遵循最小打扰：`users.person_notify_accounts` 排除管理员；组内机按[链路与租期规则](fleet.md#c57)定向发送；共享盘 `burst`/`over` 带 6h 冷却定向推本人；维护按收件人身份分发，普通账号走 `host_lease`，管理员走 `service`。主机告警和维护按实时状态、离线缓存、登记与车道识别在跑或排队项目，含所属池共享队列，个人机限机主和授权成员；`Project.push_owner` 对管理员本人与无主项目开放。详见[工作台文档](../workbench.md#系统通知与推送)。

<a id="c17"></a>
### 17. 秘密与外部机专用 SSH 密钥对

- **唯一实现（全量）**：`platform.secrets_root` / `secret` / `set_secret` / `del_secret` / `prompt_secret` / `password`；外部机密钥 `platform.ssh_key_path` / `ensure_ssh_key` / `ssh_key_info` / `del_ssh_key` / `ssh_identity` / `ssh_auth_cmd`
- **口径**：**秘密与外部机专用 SSH 密钥对**：平台密码与登录令牌存 macOS 钥匙串或 Linux `~/.config/labmon/secrets/`（`0600`），测试带 `LABMON_NO_KEYCHAIN=1` 绝不触碰。外部机专用 SSH 密钥对由看板在服务端本地生成与保管，仅下发公钥授权命令，私钥永不上传或明文外露。

<a id="c18"></a>
### 18. 看板宿主体检

- **唯一实现（全量）**：`hostcheck.enabled`、`hostcheck.tick`（`run_ps`、`read_win`、`read_updates`、`read_wsl`、`sample`、`risk`、`manual_updates`、`judge`、`due`）、`hostcheck.view`；页面 `svcAlertState` / `svcHiddenAlertBar` / `svcCard`（overview_js/home.js）
- **口径**：**看板宿主体检**：仅在 WSL 环境启用（笔记本与 `LABMON_NO_HOSTCHECK` 禁用），通过 `powershell.exe` 与唯一脚本 `tools/win/labmon-wu.ps1` 检查宿主机重启、待装更新与 WSL 状态，重启高风险和暂停到期即时去重提醒，其他告警按本地日期与白天窗口节制推送；详见[部署文档](../deploy.md#看板服务所在机的体检)。

<a id="c19"></a>
### 19. 看板计划维护

- **唯一实现（全量）**：`maint.active`（公告）、`maint.until`、`maint.start`、`maint.stop`（`serve.health`、`hostcheck.loop`/`view` 读）
- **口径**：**看板计划维护**：`labmon server maint` 写入 `overview/maint.json`（最长 1 天），自动维护在文件锁内核对 owner，已有人工记录只能沿用。期间宿主体检不推、TX 看门狗不告警。

<a id="c20"></a>
### 20. 服务租约（主/备节点主动动作门控）

- **唯一实现（全量）**：`lease.remote_sh`（`overview.lease_part`）/ `homes` / `op` / `decide` / `tick` / `release` / `take` / `set_marker` / `flag` / `view` / `text`；门控 `lease.primary`、`lease.need`、`lease.recent_primary`、`lease.holds_lease`；写接口 `serve.Handler._standby` / `standby_ok` / `live_snapshot`；页面 `standbyBar`（overview_js/app.js）
- **口径**：**服务租约（主/备节点主动动作门控）**：多看板并存时在各 `worker_home` 下的 `labmon_server.json` 上仲裁。所有写入都须先取得 `lease._REMOTE_LOCK` 的排他锁。续约复用 `overview.fetch` 的连接，`lock_failed` 使 `decide` 判为备用，无锁读数仅供查看。主机不可达时沿用本机 `server.json` 标记。`lease.tick` 的续约与分持让出共用一次仲裁预算。停机时 `serve._OfflineHTML.close`、`_Collector.halt` 和 `_halt_overview` 共用截止时间，采集未停则不交接、不释放。仅部署重启复核通过且 `joint.revoking()` 为假时主动保留有效主租约，否则按剩余时间尝试释放。`agent.source_primary` 要求主身份和近期仲裁同时有效才下发更新摘要与控制源码。备用节点除 `serve.standby_ok` 外拒绝一切采集、写 worker、平台操作、借用、推送与写请求；详见[部署文档](../deploy.md#主与备用服务租约)。

<a id="c21"></a>
### 21. 冷备与恢复

- **唯一实现（全量）**：`backup.make` / `make_bytes` / `pull` / `schedule` / `restore`（`backup.MINE`、`config.keep_section`）；SQLite 一致备份与恢复走 `store.backup_to` / `check_db_file` / `restore_from` / `is_db_file` / `is_migrated_file` / `is_legacy_file`
- **口径**：**冷备与恢复**：打包状态根与主机清单（不含秘密、本机身份、日志、锁、SQLite 附属文件与 `*.migrated`）；主节点打包前先迁净旧 JSONL，备用遇待迁文件拒绝打包。`labmon.db` 走 `sqlite3.backup()` 在线一致导出，恢复前先 `PRAGMA quick_check` 验库并保留本机 `[server]` 与身份；详见[部署文档](../deploy.md#冷备与恢复)。

<a id="c22"></a>
### 22. 双入口绑定、内网 TLS、Host 校验与双入口根地址组装

- **唯一实现（全量）**：`config.server`（`ephemeral_urls`）、`config.host_pair`、`config.lan_url`（`pinned`、`ca`）；`serve.allowed_hosts`、`serve.host_ok`、`serve.tls_wrap`、`serve.board_urls`
- **口径**：**双入口绑定、内网 TLS、Host 校验与双入口根地址组装**：`[server]` 定义内网与公网双入口绑定、内网 TLS 与允许的 `Host` 列表（端口由命令行给），`serve.board_urls` 统一组装双入口根地址（含可选推模式边缘入口 `ephemeral_urls`）；详见[部署文档](../deploy.md#看板服务的两个入口server)。

<a id="c23"></a>
### 23. 探活与 TX 公网/TLS 看门狗

- **唯一实现（全量）**：`serve.health`；`tools/tx/labmon-watch.py`（`judge`、`step`、`commit`、`probe_tls`、`judge_tls`、`step_tls`、`commit_tls`）
- **口径**：**探活与 TX 公网/TLS 看门狗**：`GET /healthz` 无需登录，返回 `ok`、`primary`、`last_collect`、`maint_until`；TX 看门狗异常持续 15 分钟推送并在恢复时复推，另支持 443 TLS 证书临期/过期巡检，均尊重 `maint_until`。

<a id="c24"></a>
### 24. 服务端相对路径跳转回看板根

- **唯一实现（全量）**：`serve.root_rel`（`serve.login_url`）
- **口径**：**服务端相对路径跳转回看板根**：服务端重定向与页面内请求/链接一律写相对路径，确保反代挂载子路径前缀时正常生效。

<a id="c26"></a>
### 26. 跨平台文件锁

- **唯一实现（全量）**：`worker.osutil.lock_file` / `unlock_file` / `file_lock`、`worker.common.flock`、`worker.queue.reg_lock`
- **口径**：**跨平台文件锁**：worker 的 `overrides.json`/`events.jsonl` 与看板各状态 `.lock` 统一经 `worker.osutil.lock_file` / `file_lock` 跨进程互斥（POSIX 走 `fcntl.flock`，Windows 走 Win32 `LockFileEx` 并回退 `msvcrt`）。`reg_lock` 经 `flock` 将等待时限传给 `lock_file`。登记命令最多等 15 秒，超时关闭句柄并报锁路径，worker 开跑核验仍阻塞等锁。

<a id="c27"></a>
### 27. 告警受众、规范告警键、wait 唤醒、静默阶梯升级与进度偏斜提醒

- **唯一实现（全量）**：`collect.alert`（`AUDIENCE`）、`collect._failure_alert` / `add_pool_failures`、`failures.alert_key` / `marker_time` / `queue_scope` / `parse`、`probe.queue_gpu_queue`、`worker.osutil.retry_versions` / `initial_failure_id` / `valid_state_id` / `released_name` / `released_marks` / `failure_signature` / `failure_seq`（独立探针由 `python3 tools/sync_probe.py` 从该模块生成共享段，测试逐字校验）、`worker.ops._retry_locked` / `_wake_queue`、`Worker._sleep_snapshot`、`collect.user_alerts`、`collect.is_host_link_down` / `host_down_alert` / `host_expiring_lease_alert` / `host_cut_alert` / `disk_low_alert` / `_lock_dead_alert` / `_shared_lock_dead_suppressed`（`SHARED_DEAD_GRACE_S`）、`health.host_down_why` / `host_down_event_msg`；GPU 空转 `collect._gpu_idle_alerts` / `_multi_gpu_idle_alerts` 共用 `health.job_needs_gpu` / `_recent_gpu_progress` 与 `_idle_stretch`；静默与进度偏斜 `collect._progress_samples` / `_silent_tier` / `analyze_progress_skew` / `_record_prog_hist` / `_apply_progress_skew` / `_emit_skew_alerts`、`worker.pure.clamp_progress_eta` / `job_gpu_models` / `mixed_gpu_clamp_ok`；唤醒 `waits.wait_check` / `_new_alerts`；页面 `forUser` / `forAgent` / `alertBox`（common.js）、`alertsOf` / `ownProp` / `autoRenewTryFail` / `autoRenewGrabBlock` / `renewAlertMeta` / `formatRenewAlert` / `leaseAlertForHost`（overview_js/core.js）、`fleetLeaseAlert`（overview_js/fleet.js）
- **口径**：**告警受众、规范告警键、wait 唤醒、静默阶梯升级与进度偏斜提醒**：每条告警必标受众（`user`/`agent`/`both`）；页面显眼红框、红点与计数只算给用户的，仅给会话的折叠收纳；主机与组内服务器续租提醒由 `renewAlertMeta`/`leaseAlertForHost`/`fleetLeaseAlert` 双视角分层降噪（普通用户静默池机与非本人自管机，管理员静默无阻塞/报错的常规自动续租，仅真需人工介入才进红警）；`labmon wait` 只叫醒 `agent`/`both`（消失后 6h 内复现不重唤醒，`failed:` 按可识别的尝试分别唤醒，按登记主机、规范清单路径、状态目录生命周期、任务名和重跑代次区分。优先取探针原生尝试号，否则取失败标记完整时间或临时机结束时刻。旧探针也把目录纳入标记摘要。清单锁内写入的任务代次由探针和重跑回执共同确认，缓存沿用原代次，见[清单状态](../worker.md)）。`collect.session_first` 选出双端的 `gpu_idle`、`throttle`、`host_cut` 和 `colab_budget`。`serve.Project.push_owner` 按键从首次出现计时，有在途 wait 时先交给会话，持续满 `waits.WAIT_ALERT_GRACE_S` 或会话断开后推手机，页面和唤醒保持即时。四组主机告警按事件语义归并规范键：`host_down`、`host_expiring`、`host_cut`、`disk_low:<主机>:<路径>`，按 `host_caps` 生成对应处置文案。有效进度仅在 `k > 0` 时置 `seg["seen"]`；超估且日志静默满 `1h/2h/4h/8h` 阶梯原地升级；`analyze_progress_skew` 识别前慢后快或反常偏斜并经 `clamp_progress_eta` 夹逼异常 ETA 与发出 `progress_skew:` 提醒。详见[工作台文档](../workbench.md#告警)。
- **共享清单**的 `lock_dead` 由 `_shared_lock_dead_suppressed` 统一去抖。联合登记等待 `joint_scope` 同步时从登记时刻计时，仅在仍有支持联合认领的在线候选时宽限。
- **调优提示**中的并行窗口、项目共享盘净增与资源高估由 `TUNING_ALERT_PREFIXES` 保持会话受众，未挂等候也不升级。
- **显存偏高**由 `collect._host_alerts` 汇集本项目本地和共享清单的 `vram_fit`，按 `worker.sched.cpu_cls` 跨机合并。`_ram_fit_alerts` 只向会话发 `vram_high:<by>:<cls>`，经 `TUNING_ALERT_PREFIXES` 排除未挂等候时的升级。独用低利用率只作为线索附在对应任务后。
- **估时偏低**由 `collect._est_low_alerts` 在单项目快照内判断。`_timed_task` 与租期提醒共用任务筛选。按 `failures.queue_scope` 和 `worker.pure.base_name` 建索引，运行行有 `tag` 时再匹配同标签。每类取达到门槛且有效运行最久的样本统计待跑行，共享清单按任务名去重。只比较手写 `est_min` 与 `_job_times` 的 `elapsed_min`，不改推演、准入或截止判断。

<a id="c28"></a>
### 28. 问题报告、处置回执自动推进、摘要计数与分诊台账

- **唯一实现（全量）**：`__main__.cmd_report`、`records.report`（`REPORT_KINDS`、`ReportQuota`）、`records.REPORT_TRIAGE` / `report_is_pending` / `report_summary` / `triage_report` / `advance_reports` / `report_headers` / `events_sig`、`users.can_see_report`、`store.latest_report_triage` / `events_sig`、`tools/issue_watch.py`（`wait`、`triage`）；页面 `reportKindMeta` / `reportTriageLabel` / `reportTriagePendingLabel` / `reportTriageEntries` / `reportTriageMeta` / `reportKindBadge` / `reportTriageHtml`（common.js）、`reportsSummary`（overview_js/core.js）、`homeReportNotice`（overview_js/home.js）、`reportTriagePop` / `reportTriageAct`（overview_js/sched.js）
- **口径**：**问题报告、处置回执自动推进与分诊台账**：报告支持可选分类 `bug`/`friction`/`idea`，普通账号 24h 限 `REPORT_DAY` 份。处置状态唯一定义于 `records.REPORT_TRIAGE`（`accepted`→`fixed`→`deployed`→`closed` 及终态 `duplicate`/`out_of_scope`/`wontfix`/`need_info`），仅主节点可写并附审计事件；`fixed`/`deployed` 分别由总控等待（同时监听 Issue 和报告时）与部署脚本自动推进。已部署只经 `records.tell(quiet=True)` 通知仍登记的项目会话。普通用户仅见本人报告；本地私有台账 `$LABMON_STATE/issue_watch/triage.jsonl` 仅本机分诊查重不公开。详见[接口文档](../api.md#问题报告)。

<a id="c29"></a>
### 29. 事件记录、种类/主视图降噪、时间线白名单/聚合与项目事件归属

- **唯一实现（全量）**：`records.log_events`、`records.records` / `_cat_counts`（按完整 UTC 日桶缓存复用滑动时间窗）/ `records_sig` / `project_events_sig` / `EVENT_KINDS` / `EVENT_CATS` / `RECORD_VIEWS` / `NOISE_KINDS` / `PROJECT_TIMELINE_KINDS` / `PROJECT_TIMELINE_FIELDS` / `_slim_timeline_event` / `view_matches` / `schedule_project` / `project_mine` / `project_timeline_events` / `project_host_events` / `project_rows`、`serve._proj_event_hosts` / `serve.proj_events`、`store.iter_records_merged` / `aggregate_wait_events` / `_compact_waits` / `query_project_events` / `project_events_sig`、`projects.require`；页面 `eventKindMeta` / `eventCatLabel`（common.js）、`_recIdx` / `recSlice` / `recList`（overview_js/sched.js）、`logTabs` / `logLoadCats` / `logPage`（overview_js/home.js）、`evs` / `getEvIndex` / `buildEvIndex` / `buildHostEventBands` / `hostBands` / `explainLaneGap` / `gapWhy`（page_js/timeline_model.js）
- **口径**：**事件记录、种类/主视图降噪与项目事件归属**：底层由 SQLite 归并流式查询并挂载最新报告处置，支持主视图降噪（`NOISE_KINDS`，SQL 下推与内存判定等价）及按用户可见性同步过滤行、分类计数与 ETag；推送审计支持 `to`/`ncat`/`nres` 筛选且不合并行。项目事件按 `records.project_mine` 单遍分桶。主机日志写入时按整小时压缩已满一天的等待明细，区间和防重放的 `wait_seen` 去重键随主机日志保留 30 天。相同权限、根目录、队列和原因的相邻采样间隔不超过 10 分钟就合并，查询时跨小时续接，保留末条样本。

<a id="c30"></a>
### 30. 主机缺省值、worker 过期门槛、进程存活与「worker 慢」

- **唯一实现（全量）**：`config.host_defaults`、`config.PORT`、`worker.pure.STALE_S`（`config.STALE_S`、`STATUS_STALE_S` 共用）；进程探活 `worker.common.alive`、`overview._alive_sh` / `_clock_alive`、`labmon_agent._stale_alive` / `_worker_running`；慢与在线判定 `config.worker_slow`、`config.worker_on` / `host_online`、worker `common.Laps`；页面 `wkDownWord`（overview_js/core.js）
- **口径**：**主机缺省值、worker 过期门槛、进程存活与「worker 慢」**：状态过期统一用 `worker.pure.STALE_S`；过期时额外核对 `worker.pid` 存活（SSH 夹带在采集命令中，Agent 节流调 `ls`），进程仍存活则判为 `worker_slow`（页面标「worker 慢」，不触发自动拉起），并记单轮慢阶段日志；“worker 在管”统一调 `config.worker_on`（新鲜或慢）。

<a id="c31"></a>
### 31. 用户级主机清单（在用与全部）

- **唯一实现（全量）**：`config.user_hosts`（`guest_host`、`member_host`、`fleet_host_label`）、`config.active_hosts`、`config.all_hosts`
- **口径**：**用户级主机清单（在用与全部）**：`config.user_hosts` 合并自用、外部与借用主机及组员自动接入机；`active_hosts` 过滤已归还项，`all_hosts` 在用在前、已归还在后。

<a id="c32"></a>
### 32. 项目 ID 口径与核对

- **唯一实现（全量）**：`config.load`（`cfg["id"]`）、`projects.project_ids`、`api.unknown_project`
- **口径**：**项目 ID 口径与核对**：以 `monitor.toml` 的 `id` 为准，看板只认 worker 状态上报的 `project` 不按目录猜测；跳转项目页须在 `projects.project_ids`（已登记未归档）内。

<a id="c37"></a>
### 37. 项目配置摘要与页面编辑 `monitor.toml`

- **唯一实现（全量）**：`serve.Overview.cfg_info` / `proj_info`、`config.cfg_spec`、`projects.set_config` → `config.set_project`（`PROJ_KEYS`、`ALERT_KEYS`、`_toml_val`）；页面 `projCfgSec` / `cfAdvSummary` / `CFE` / `cfgEdit` / `cfgDiff` / `cfgErrs` / `cfgAct` / `cfgInput` / `cfgSelChange`（overview_js/project.js）
- **口径**：**项目配置摘要与页面编辑 `monitor.toml`**：配置可改项、范围与默认值同源取自 `config.cfg_spec`；保存仅改相关行、整套校验再落盘（与 `put_config` 共锁），并支持计划项拖拽排序与自动组固化为 `[[groups]]`。

<a id="c39"></a>
### 39. 代理操作主机登记目录与清理临时指令/停用标记

- **唯一实现（全量）**：`config.home_candidates` / `rank_online`、`workerctl.via` / `via_candidates` / `ssh_via` / `_cleanup_candidates`、`workerctl.clear_overrides`（`fleetops.run_swap`）、`workerctl.clear_stopped`
- **口径**：同盘代办按共享域筛选在用主机，优先无采集错误且 worker 在线的候选。共享车道代读与项目空闲核验复用该排序。核验和[联合清单](pool.md#c210)经 `ssh_via` 处理传输失败。遗留临时指令与停用标记由 `_cleanup_candidates` 选机清理。

<a id="c40"></a>
### 40. 页面搬迁与移除登记

- **唯一实现（全量）**：`serve.reg_move`、`serve.reg_rm`；页面 `regHostBtns` / `regTo` / `regAct` / `regLeft`（overview_js/project.js）、`queueRow`（overview_js/storage.js）
- **口径**：**页面搬迁与移除登记**：搬登记即在目标机逐条 `worker add` 由 worker 清理旧处，仅限同 `home_key` 且守项目可用算力与借用限制；移除登记在有在跑行时整批拒绝；操作后写配置事件并经 `records.tell` 通知会话。

<a id="c42"></a>
### 42. 项目登记、配置版本与高危字段鉴权

- **唯一实现（全量）**：`projects.root` / `cfg_file` / `files_dir` / `out_dir` / `registered` / `project_ids` / `load_cfg` / `get_config` / `check_config` / `put_config`（`_store`）/ `set_config` / `_reg_locked` / `GUARDED`；`project_contract.ver_of` / `Refused` / `RemoteConfig` / `ProjectFiles` / `PushResult`；`config.done_key` / `done_files`；`GET/PUT /api/project/<id>/config`
- `projects._registered_cached` 每次核对登记根目录。仅后台 `Server.sync` 允许在 15 秒内复用子目录检查结果。显式同步和权限签名逐项核对目录、元数据与配置。
- 项目配置登记于 `<state_root>/projects/<id>/`，以内容哈希为版本号（冲突返回 412），`put_config` 与页面编辑共锁；经接口修改 `[[hosts]]`/`[[queues]]`（`projects.GUARDED`）须具平台操作权限；详见[接口文档](../api.md#项目配置)。

<a id="c43"></a>
### 43. 本地 `monitor.toml` 与看板同步

- **唯一实现（全量）**：`projsync.status` / `push` / `pull` / `sync` / `say` / `mark` / `base_of`（`_get`/`_put` 经 `client.call`）、`config.brief`、`__main__._sync`
- **口径**：**本地 `monitor.toml` 与看板同步**：`labmon project push|pull` 与 `wait` 每轮做三方比对（本地、看板、上次基线），双边修改报 `sync_conflict:` 不覆盖，拉取前本地未同步改动留 `.mine`。

<a id="c44"></a>
### 44. 项目归档、恢复与永久删除

- **唯一实现（全量）**：`projects.archive_block` / `archive` / `restore` / `archived` / `archived_msg` / `archived_rows` / `delete`、`overview.check_project_idle`、`workerctl.rm_many`、`serve.Server.sync` / `delete_project`、`serve.live_snapshot` / `overview.project_rows`；页面 `projArchSec` / `archDrawer` / `pjAct`（overview_js/project.js）
- **口径**：**项目归档、恢复与永久删除**：归档前经 `archive_block` 核清活跃任务与登记，同时撤权重与指令；`serve.Server.sync` 动态摘下/恢复项目采集线程；永久删除前经 `check_project_idle` 只读复核各 worker 目录空闲。

<a id="c49"></a>
### 49. 配置文件安全写回与主机清单锁

- **唯一实现（全量）**：`config._blocks` / `_set_keys` / `_write_checked`、`config.HOSTS_LOCK`、`config._hosts_edit`
- **口径**：**配置文件安全写回与主机清单锁**：修改 `hosts.toml` 与 `monitor.toml` 均只改目标行、整套校验通过后原子落盘；所有主机清单改写经 `_hosts_edit` 持线程 `RLock` + 跨进程 `hosts.lock`。

<a id="c88"></a>
### 88. 给 `labmon wait` 的全局唤醒消息与非阻塞通知分类

- **唯一实现（全量）**：全局快照 `wake`（`borrow.check`、`renew.wakes`、`collect.crash_wakes`、`overview._voided` / `_cycle_wakes` / `collect`、`records.told`）、`waits.is_quiet_wake` / `wait_check` / `_wake_entries` / `_wakes` / `_lane_cycle_alerts` / `check_told`、`worker.pure.cycle_wake_key`、`api.check`
- **口径**：**给 `labmon wait` 的全局唤醒消息**：借用生命周期、预备续租就绪、作废、项目死锁与页面改动汇总进全局快照 `wake`，`waits.wait_check` 按项目与主机过滤唤醒，死锁共用 `worker.pure.cycle_wake_key` 去重。

<a id="c90"></a>
### 90. 看板客户端、直连无代理与公网入口自动同步

- **唯一实现（全量）**：`client.call` / `run` / `ca_hint` / `login` / `urls` / `url_info` / `sync_public_server` / `sync_public_server_from_board` / `public_sync_note` / `opener`、`dist.merge_client_servers` / `server_url_key`
- **口径**：**看板客户端、直连无代理与公网入口自动同步**：CLI 写操作均经 `client.call` 按序试 `client.toml` 地址（非幂等写请求仅明确未送达或备用拒绝时换入口，502/503/504 不重发），`client.opener` 强制直连屏蔽系统与环境代理。令牌按 `LABMON_TOKEN` › `admin.token` › `client.token` 取用；`sync_public_server_from_board` 绑定主节点无损同步公网入口。

<a id="c91"></a>
### 91. CLI 看板侧接口、单机状态渲染、`host list` 单表、`colab pools` 摘要与能力校验

- **唯一实现（全量）**：`cli_contract.OVR` / `WORKER_ACTS` / `HOST_MAINT_ACTIONS` / `ESCALATE_REASONS` / `ESCALATE_HOLDINGS` / `DIAG_SECTIONS`；`api.host` / `borrow` / `override` / `worker` / `project_init` / `project_list`（`GET /api/projects`，`users.visible_project_owners` 与 `access`、`admin_projects` 共用） / `check` / `hosts` / `status` / `disk` / `records` / `_worker_status_text`；`caps.borrow_text` / `lease_text`；`cli_format.disp_width` / `pad_cell` / `render_table` / `is_colab_pool_available` / `filter_available_colab_pools`；`api.colab_pool_summary` / `format_colab_pools`（输出 `pools`、`invitations`、五项 Drive 体检字段与本人 `my_drive`）、`users.visible_ephemeral` / `check_host_feature`、worker `format_status`、`__main__.cmd_host`（含 `hosts` 别名） / `cmd_colab`（`pools` 与 `drive-setup` 子命令）
- **口径**：**CLI 看板侧接口、单机状态渲染、`host list` 单表与能力校验**：写操作接口统一返回 `{rc, out, err}`（只读命令附 `data` 供 `--json`）；`labmon host list` 渲染 4 列单表 `算力 | 状态 | 卡 | 标签`，不支持目标经 `users.check_host_feature` → `caps.supports` 返回自然中文原因；远端 `worker ls` 与普通用户脱敏视图共用 `format_status`。详见[接口文档](../api.md)。

<a id="c92"></a>
### 92. `labmon wait` 长轮询

- **唯一实现（全量）**：`cli_contract.HOLD_MAX` / `JOB_BAD_RC`；`waits.wait`（`POST /api/wait`）、`__main__.cmd_wait`；长排队空卡提示 `wait_hint.poll` / `observe` / `_capacities` / `_choose`，共用[单机空卡匹配](pool.md#c219)
- **口径**：**`labmon wait` 长轮询**：有新告警或目标任务有结果即返回，否则最多挂 `HOLD_MAX` 秒；并发受全局 `SLOTS` 与单账号 `ACCOUNT_SLOTS` 限制（超限回 429）；`rid` 缓存 `RID_KEEP_S` 秒防断线重发重复消费。

<a id="c93"></a>
### 93. wait 活跃追踪、未送达告警升级与单项目互斥

- **唯一实现（全量）**：`failures.retried` / `advance` / `obsolete` / `reconcile` / `_complete_lanes` / `_reject_cache` / `_compact` / `receipts`、`waits.state_file` / `reset_retried` / `_recover_snapshot` / `reconcile_snapshot` / `publish_snapshot` / `is_active` / `read_wait_snapshot` / `sync_collect_state` / `commit_delivery` / `load_escalated_pushed` / `record_escalated_pushed` / `gone_since` / `unattached_since` / `alert_delivered` / `_dep_cycle_lid` / `alert_wait_key` / `lane_cycle_map` / `_claim_window` / `_claim`、`collect._is_real_job` / `_project_work_state` / `_wait_gone`、`client.session_id` / `_session_ancestor` / `_proc`；页面 `WAIT_GONE_LABEL` / `waitGoneTip` / `waitGoneBadge`（common.js）
- **口径**：**wait 活跃追踪、未送达告警升级与单项目互斥**：仅 `wait_check` 推进 `wait_t`（`check` 不推进），进程内 `_ACTIVE` 追踪已通过排他认领的在途长轮询；`/api/wait` 须在响应写出并 flush socket 成功后才经 `commit_delivery` 提交 `reported` 与 `rid` 缓存，防止写出失败/断连提前消费告警。平时正常在跑无异常时不产生红框告警或定时推送，仅在曾挂过 `wait`、存在非 `hold` / 非暂停占位的真实活跃任务且满 `WAIT_GONE_S` 无活跃 `wait` 时写 `wait_gone_since` 供双页统一显示温和灰标。`sync_collect_state` 将未领走的跑空提醒暂存为 `pending_no_work`；项目主人或管理员可在双页经 `POST /api/project/<id>/ack-no-work` 调唯一实现 `waits.ack_pending_no_work` 一键收起已升级 `no_work:*`（清 `pending_no_work`/`escalated_pushed`/`escalated_blocked` 与快照对应告警，登记进 `reported`/`last` 防 24 小时内反弹，绝不改 `wait_t`/`holder`，新批次新时间戳仍正常提醒；有此类告警时 `serve._project_alert_summary` 额外输出 `alert_items`）。预判、发布和领取共用 `failures.reconcile`。发布在登记锁内依次保存旧证据与 `failure_pending`、快照和新账本。中断后先按实际落盘快照恢复，再收回执。完整即时观测才能确认消失，内网中断时在线出站通道与本地原生池仍可确认。同步缓存按目录身份、代次和标记时间排除逆序与跨格式旧事件。仅凭缓存时序暂缓的事件可由即时采集重新确认。别名、代次、退役摘要和离场头、旧证据各限 2048 条，当前快照仍在场的头与证据随任务数保留。回收后进入 `failure_verify`，Agent 同步命中失败时即时复核，磁盘副本不能单独重建已回收的头，授权成员实时补建的池车道可以。`_claim_window` 在登记锁内复核在途响应，锁外等待写出或断连释放。轮询与升级推送各自用发送时的完整事件键确认，重跑只向前推进目标任务代次，旧回执不会替换新记录。满 `WAIT_ALERT_GRACE_S` 无活跃 `wait`（跳过重启缓冲）时，全暂停项目压制非 `no_work` 噪音而仍对有效未送达 `no_work` 兜底；除 `collect.TUNING_ALERT_PREFIXES` 指定的调优建议外，未领走（`alert_delivered` 与 `_dep_cycle_lid` 精确匹配车道 ID）的 `no_work:` 与 `agent` 告警升为 `to="both"`（标 `wait_escalated`），`both` 告警仅在 `page` 末尾附注不双推；`push_owner` 只放行 `collect.OWNER_PUSH_PREFIXES` 所列异常，排除正常跑空与调优提示。发送前复核领取与活跃状态，在手机端抑制 `collect._lane_dep_alerts` 标记且上游失败已覆盖的直接依赖告警。常规、会话优先、升级和租期告警共用 `wait_state.json`。仅无推送账本时为已有常规告警建立静默基线，空首轮也记 `push_initialized`。入队或持续在场时由 `waits.record_escalated_pushed` 更新 `escalated_pushed`，离场满 6 小时再现可重推。整批被拦截时 `waits.blocked_versions` 读取按事件保存的 `escalated_blocked`，由 `service.push_version` 按收件人、配置文件版本和免打扰状态判重，告警消失即清除，网络结果另记推送审计，总览 `alert_msgs[:8]` 优先保留 `no_work`。`client.session_id` 依次取 `LABMON_SESSION`、`CLAUDE_CODE_SESSION_ID`、`CODEX_THREAD_ID`，均为空时跳过 shell、沙箱、`labmon` 启动器和其他包装进程，按宿主机名、进程号与启动时刻生成哈希。Windows 每次用一份 Toolhelp 快照追溯父进程，只对祖先查询创建时间，保留 FILETIME 精度。每项目同时只认一个 `holder`（`--take` 接管），跨会话冲突只回 409。同会话新普通 `wait`（凭 `wid`）直接接替旧的（旧回 409），`wait --job` 可并存。

<a id="c94"></a>
### 94. 页面改动与管理员定向通知实验会话

- **唯一实现（全量）**：`records.tell`（`overview/tell.jsonl`、`TELL_KEEP_S`）、`records.told`、`POST /api/admin/tell`（`labmon tell`）
- **口径**：**页面改动与管理员定向通知实验会话**：搬/撤登记、恢复项目、暂停/优先、改配置、改借用约定及管理员经 `POST /api/admin/tell`（`labmon tell <project> <msg>`）发送的定向提醒统一调 `records.tell` 写 `overview/tell.jsonl`（页面配置、归属说明、保留已有登记的算力范围调整、无需改投的池说明、无 skill 变更的部署与报告回执标 `quiet=true`。暂停、恢复、搬移、删除登记、撤权、要求改投、skill 更新与管理员指令立即唤醒），经 `records.told` 并入全局 `wake` 发给实验会话（`labmon wait` 按 `waits.is_quiet_wake` 区分非阻塞 `notes` 与需立即 `exit 1` 的 `new`；`labmon check` 仍照常列出）。

<a id="c118"></a>
### 118. 容量单位常量

- **唯一实现（全量）**：`worker.pure.GIB`（`config.GIB` 与 worker 共用）；页面 `GIB`（common.js）
- **口径**：**容量单位常量**：全仓统一 `GIB = 2**30`（GiB），用于磁盘、内存与挂载点换算。

<a id="c143"></a>
### 143. 后台采集线程、同步与显式异步采集

- **唯一实现（全量）**：`serve.Project._initial_delay`、`serve.Overview.wake_moved` / `Project.wake_drained`（全局快照落盘后按单机跑空唤醒项目）、`serve._Collector._target_run` / `collect_now` / `collect_async` / `collect_status`；前端 `triggerAsyncCollect`（common.js）
- **口径**：已有快照的项目按 ID 稳定散列，在一个采集间隔内错峰启动。无快照或归档恢复时立即采集。首轮和轮间共用一个唤醒事件，开轮前的唤醒合并，进行中的多次唤醒只补一轮。独立巡检 `serve.collection_tick` 按 `_CollectionProgress` 的成功时刻和 `config.stale_limit` 判断过期，失败轮不刷新成功时刻。同步 `collect_now` 与显式异步 `collect_async`/`collect_status` 共用 `serve._Collector._target_run` 选轮，前端统一经 `triggerAsyncCollect` 提交与轮询；详见[接口文档](../api.md#立即采集)。

<a id="c145"></a>
### 145. 看板请求来源校验与前端写请求封装

- **唯一实现（全量）**：`serve.Handler._gate`（`host_ok`、`allowed_hosts`）；页面 `postJSON`（common.js）；测试 `tests/fixtures.post_req`；`tools/deploy.py` `http`
- **口径**：**看板请求来源校验与前端写请求封装**：`serve.Handler._gate` 先于鉴权做 `Host` 白名单、JSON `Content-Type` 与 `Sec-Fetch-Site` 防跨站检查；前端所有写操作一律经 `postJSON`。

<a id="c173"></a>
### 173. 测试多主机夹具与隔离缝（冻结时钟、原子变更、无 `/proc`、禁 ssh、闸门、清 `GIT_*`）

- **唯一实现（全量）**：`tests/fixtures.Hosts`（`Clock`）、`touch_changed`、`no_host`、`fake_disk_free`、`fake_drive_mount`、`tests/bin/ssh`、`gate` / `release`、`no_git_env`
- **口径**：**测试多主机夹具与隔离缝（冻结时钟、原子变更、无 `/proc`、禁 ssh、闸门、清 `GIT_*`）**：多主机测试用 `fixtures.Hosts`（`Clock` 默认冻结并可绑定看板 `util.now()`）；缓存变更写盘用 `touch_changed`；隔离本机 `/proc`/cgroup/磁盘用 `no_host`/`fake_disk_free`/`fake_drive_mount`；`tests/bin/ssh` 拦截真实 ssh；观测运行态用 `gate`/`release` 不靠 sleep；测试子 git 进程经 `no_git_env` 清除继承的 `GIT_*`。

<a id="c174"></a>
### 174. 测试看板鉴权与离线按身份预览

- **唯一实现（全量）**：`tests/fixtures.make_token` / `login` / `bearer_opener`、`tests/pages/preview.py --as`、`ADMIN_ME`（tests/pages/dom.js）
- **口径**：**测试看板鉴权与离线按身份预览**：测试用 `fixtures.make_token`/`login`/`bearer_opener` 免 PBKDF2 建测试态鉴权；离线预览 `preview.py --as` 覆盖内网管理员、公网管理员与普通用户。

<a id="c175"></a>
### 175. 部署判定、Traceback 提取、按需进程自诊与页面文本泄露检查

- **唯一实现（全量）**：`tools/deploy.py`（`deploy`、`_update_remote`、`make_bundle`、`wait_new`、`business_check`）；`labmon/deploy.py`（`is_doc`、`is_worker`、`has_worker`、`is_page`、`log_text`、`last_start`、`tracebacks`、`crash_errors`、`apply`、`local_restart`、`_restart`、`_claim`、`planned_restart`、`status`、`diag`、`RUNNING`）；页面检查 `leak`（tests/pages/dom.js）
- **口径**：**部署判定、Traceback 提取、按需进程自诊与页面文本泄露检查**：`labmon/deploy.py` 统一判定改动是否纯文档、是否需重启/拉起 worker/通知活跃会话/核对页面，并提取本次启动后的 Traceback 和运行错误类型计数，按需提供只读进程自诊 `diag`（仅内网管理员 `?diag=1`）；`business_check` 核对未受阻任务的排期、本轮事件与日志增量；部署冒烟与页面单测共用 `leak` 拦截 `NaN`/`undefined`/`Infinity`。详见[部署文档](../deploy.md#部署)。

<a id="c199"></a>
### 199. HTTP 契约、静态哈希缓存、多级响应/ETag/304、Keep-Alive、gzip 与后台降频轮询

- **只读接口契约**由 `http_contract.OPERATIONS` 绑定 `serve.ROUTES`。记录查询只在 `http_contract.parse_records_query` 解析，经 `serve._view_deps` 注入 `http_views`。权限与投影仍归现有分派和业务函数。`tools/gen_openapi.py` 核对路由快照和业务枚举后生成 [OpenAPI](../openapi.json) 与 `types/api.generated.d.ts`，覆盖范围见[接口文档](../api.md#只读接口契约)。
- **唯一实现（全量）**：`web_assets.WebAssets.static_assets`、`web_assets.WebAssets.online_shell`、`web_assets.WebAssets.render_offline`、`web_assets.WebAssets.render_login`；`serve.Server` / `Listener` / `Handler`（`_send`、`_send_packed`、`_pack_response`、`_packed_raw`、`_ver_cache_get` / `_ver_cache_put` / `_ver_cache_load`、`_perm_sig`、`_overview_cache_parts`、`_vis_cache_parts`、`_OVERVIEW_CACHE` 等单版本缓存、`_make_etag`、`_etag_matches`）；`users.perm_sig`；项目投影 `domain.project_view.project_parts` / `project_revisions` / `project_job_counts` / `project_lite_projection`，在线项目页与事件、查看者投影及按需明细由 `http_project_views` 的 `get_project_page` / `get_project_events` / `project_projection` / `proj_snap_entry` / `_project_jobs` / `_project_resources` 处理。磁盘、占用、主机与池曲线、池队列和记录查询归 `http_views`，项目明细、池队列与 Colab 共用 `http_views.queue_page`；前端 `etagFetch` / `etagClear` / `visPoll`（common.js）
- `_Collector._wait_next` 合并总览的普通唤醒，上一轮结束后至多等 10 秒再处理已到事件。主动刷新、配置变更和停服可打断等待。
- 总览由 `http_views.OverviewVersion` 区分授权与展示版本。`users.overview_pool_scope` 核对实例归属及同一数据库快照内的成员、共享、池配置、拼卡与租约。授权或快照变化时丢弃重算，连续三轮不稳定返回 503。只有展示变化时，`users.overview_live` 在已脱敏副本上更新个人账本、池、邀请、报告、交付结果与配色。按构建开始时的版本写回。
- `WebAssets` 构建资源，`serve` 处理请求。大块 JS/CSS 拆为带 12 位内容哈希的内存白名单资源 `GET /assets/*`（`immutable` + 哈希作 `ETag`）；在线总览 `/` 与项目页 `/p/<id>/` 均只按 `(shell, lang)` 缓存无用户数据轻壳（`web_boot.js` 分别并发拉 `api/me` + `overview.json` 或 `../../api/me` + `snapshot.json?lite=1`），总览 HTTP 视图走 `lite=True` 剥离重字段并拆出单机曲线、算力池与共享主机 24h/7d/30d 历史曲线、7 天占用与共享盘明细 4 个按需只读接口。`overview.SERIES_KEEP_S` 保留 30 天资源采样，窗口由 `pool.POOL_SERIES_RANGES` 定义。总览占用仍用 7 天的 `overview.KEEP_S`。服务端启用 HTTP/1.1 Keep-Alive（15s）、原生 gzip（≥1024 B）与多级版本签名缓存（写回前复核版本防撤权穿透）实现 304 零重算短路；前端共用 `etagFetch` 与后台暂停轮询 `visPoll`。在线项目页、快照、任务和资源由 `serve._proj_snap_entry` 复核，按查看者、角色、语言及响应种类原地覆盖。`announcements.cache_sig(who)` 只取总览中影响公告的范围与暂停期限。事件接口另经 `_vis_cache_parts` 跟踪总览占用。`_project_projection` 复用 `colab_pool.views.filter_project_snapshot_for_viewer`，叠加本地化告警与公告。`collect.project_revisions` 注入摘要函数，写回 `domain.project_view` 计算的[分区版本](../schema.md#项目内容版本)，`_project_scope` 供总版本与资源弱 ETag 共用。`collect.project_lite_projection` 注入 `worker.pure.clean_dep_pairs`，首屏和采集共用 `project_job_counts`，`_project_jobs_query` 复用 `_queue_page`。[任务和资源接口](../api.md#首屏与任务明细)只读完整授权视图。
<<<<<<< HEAD
=======
>>>>>>> 06e9b0c3 (feat(web): 项目页切纯 JSON 并发启动、503 等待页去 ME 并清理旧注入通路（M2-4）)

<a id="c206"></a>
### 206. 服务端热表内置 SQLite（WAL）混合存储与迁移

- **唯一实现（全量）**：`labmon/store.py`（`_Pool`、`_ensure_db`、`_upgrade_schema`、`write_transaction`、`get_cursor`、`set_cursor`、`delete_host_cursors`、`db_path`、`db_ident`、`close_all`、`record_days`、`record_rows`、`records_sig`、`usage_sig` / `usage_rev`（曲线只读复核）、`project_events_sig`、`append_events`、`find_report`、`latest_report_triage`、`iter_records_merged`、`query_project_events`、`keep_hostlog`、`keep_usage`、`drop_usage_rows`、`has_usage`、`query_usage`、`read_history`、`append_history`、`replace_history`、`delete_history`、`backup_to`、`check_db_file`、`restore_from`、`stats`、`usage_index`、`migrate_events` / `migrate_hostlogs` / `migrate_usage` / `migrate_history` / `migrate_all`；永久累计表见第 223 条）
- **口径**：**服务端热表内置 SQLite（WAL）混合存储与迁移**：零第三方依赖，用标准库 `sqlite3`（校验 ≥3.24）在 `<state_root>/labmon.db`（`0600`、WAL 模式）承载 `events`（含 `event_hosts` 多机倒排表）、`hostlog`、`usage`、`history` 及元数据/游标表 `store_meta`、`host_cursors`。按库维护常驻连接池 `_Pool`（`RLock` 串行写连接 + ≤2 只读连接，支持 `close_all` 与 `atexit` 清理），重复批次经 `_recent_split` 跳过编码插入，记录页计数按库身份、表写入与删除代次、最大 id 复用 UTC 日桶，纯追加只读新行，删除或压缩后核对日行数。主节点首写时在 `BEGIN IMMEDIATE` 内按 `_SCHEMA_STEPS` 升级 schema（只读、备节点与恢复不触发升级），主节点通过 `write_transaction` 保证事件写入与 SSH 增量事件游标（`overview._event_sh` 64 KiB 块 + 64 B 指纹核验，失配或轮转合记 `event_gap`）原子提交或回滚。`state.py` 严禁顶层导入 `store.py` 守住 Python 3.8 编译红线。

<a id="c217"></a>
### 217. Linux 看板进程 glibc 内存回收与 64 MiB arena 自诊

- **唯一实现（全量）**：`service.DEFAULT_MALLOC_ARENA_MAX` / `unit_text` / `_unit_has_arena_limit`、`deploy.malloc_trim` / `maybe_trim_memory` / `_proc_status_mem` / `_proc_smaps_arenas` / `diag`、`serve._Collector.after_round` / `Overview.after_round`
- **口径**：**Linux 看板进程 glibc 内存回收与 64 MiB arena 自诊**：抑制多核 Linux（含 WSL2）下 `labmon serve` 长期运行后 glibc arena 碎片导致 RSS 膨胀：`service.unit_text` 在 Linux systemd 单元默认写入 `MALLOC_ARENA_MAX=2`（尊重 drop-in 覆盖）；`deploy.maybe_trim_memory` 在 `Overview.after_round` 空闲间隙每 300s 且 RSS ≥256 MiB 时执行 `gc.collect()` + `malloc_trim(0)`（非 Linux/musl 静默降级）；`deploy.diag` 按需流式解析 `/proc/self/status` 与 `smaps` 汇总 64 MiB 匿名 arena（不露文件路径与虚拟地址）。

<a id="c221"></a>
### 221. 看板侧取时刻、剩余预算与测试冻结时钟

- **唯一实现（全量）**：`labmon/util.py`（`now`、`monotonic`、`remaining`、`share_deadline`、`set_clock`、`freeze_clock`、`freeze_monotonic`、`FrozenClock`、`reset_clock`）；测试 `tests/fixtures.Clock` / `Hosts`；棘轮 `tests/test_suite_ratchet.py`
- **口径**：停机和仲裁用 `util.monotonic()` 定截止时间，`util.share_deadline` 按剩余待试项数分配本次截止时间，`util.remaining` 按剩余时间和单次上限取较小值，到期返回零。测试用 `freeze_monotonic` 单独冻结当前线程的预算时钟。看板各模块取当前 Unix 时间统一走 `labmon/util.py` 的 `now()`（生产直调 `time.time()`），测试通过 `set_clock`/`freeze_clock`/`FrozenClock`（与 `tests/fixtures.Clock` / `Hosts` 联动，支持 `thread_local` 隔离）确定性推进时钟；防回退棘轮由 `tests/test_suite_ratchet.py` 永久守卫，除 `labmon/util.py` 外其余 `labmon/*.py` 直接调用 `time.time()` 只降不升。

<a id="c223"></a>
### 223. 项目永久累计卡·时与 CPU 核·时统计与展示

- **唯一实现（全量）**：`labmon/store.py`（`SCHEMA_VERSION=4`、原表 `project_totals(project, gpu)` + 独立表 `project_host_totals(project, host, gpu)`、`usage.settled` 三态列、`usage_pruned_t:<host>` 单调裁剪水位、`UNKNOWN_GPU_LABEL`、`_TOTALS_EPS`、`empty_project_totals`、`clone_project_totals`、`merge_project_totals`、`measured_gpu_seconds`、`usage_row_totals`、`running_job_totals`、`iter_active_running_jobs`、`project_totals`、`project_usage_totals`、`project_usage_totals_by_host`、`project_usage_totals_pair`、`attach_archived_totals`、`_migrate_project_host_totals_v4_in_tx`、`_settle_pending_usage_in_tx`、`_recalibrate_project_totals_since`）；`worker.pure.job_gpu_model_counts`；worker `core.py`（`usage_rec` 写 `gpu`/多卡型 `gpu_models` 与 `gpu_s`、`cpu_s`，`write_status.running[]` 透传 `cards`/`gpu_s`/`cpu_s`）；看板 `overview._keep_usage`、`overview.fetch`（断联恢复首轮 `tail -n 3000`）、`overview.collect`、`overview.sched_view`、`users._clean_sched`（`_attach_sched_totals`、`_merge_sched_host_totals`）、`collect.build`、`serve.live_snapshot`；前端 `fmtUsageHrs` / `fmtUsageDay` / `projTotalsSummary` / `sumProjectTotals` / `usageAccountingText` / `projTotalsTip` / `projTotalsHtml`（common.js）、`kpiUsageCard`（page_js/kpi.js）、`projectsSchedCard`（overview_js/home.js）、`projOwnerSec` / `archDrawer`（overview_js/project.js）、`schedCard`（overview_js/sched.js）
- **口径**：**项目永久累计卡·时与 CPU 核·时统计与展示**：统一由 `store.usage_row_totals` 与 `store.running_job_totals` 计算，跳过占位保活（`is_hold`）与 `proxy=True` 代收记录。新行按 `gpu_s / 3600` 计卡·时，含明确的零和分钟舍入为零的短任务。旧行按 `cards` 乘有效时长，显式提供非负 `min`（含 `0.0`）直接取 `min/60`，仅缺 `min` 时回退 `max(0, t1-t0-sus)/3600`；老行无 `cards` 时 `conc>1` 按 `ngpu/conc` 兜底；CPU 核·时优先 `cpu_s/3600`、次选 `cores_mean*hours`，老行缺两者记 `0` 且不写 `cpu_since`（绝不拿 `cores_peak` 伪造）；混型号主机统一复用 `worker.pure.job_gpu_model_counts`（含 `excl="host"`）：单任务跨 ≥2 种卡型时 `usage_rec` 附 `gpu_models` 并在 `store.py` 按各型号张数占比拆分 `gpu_h`（`jobs=1` 与 `cpu_h`/`cpu_since` 仅记主卡型桶防双算，副卡型桶保留 `gpu_h`/`gpu_since` 且仅在三项均归零时删桶），在跑与结束严格对齐。主节点升至 `SCHEMA_VERSION=4`：保留旧表 `project_totals(project, gpu)` 原结构与原主键不动（保障回退 v3 代码 100% 零报错、零跨主机误删），新增独立正交表 `project_host_totals(project, host, gpu)` 并为 `usage` 保持三态 `settled` 列与局部索引 `idx_usage_unsettled`；v3→v4 迁移（`_migrate_project_host_totals_v4_in_tx`）不修改 `project_totals`，仅将库内现存 `usage WHERE settled = 1 AND host != ''` 一次性按真实 `host` 填充 `project_host_totals`，随后 `_settle_pending_usage_in_tx` 将 `settled = 0` 行同步双写两表；`keep_usage` 裁剪旧行单调推进 `usage_pruned_t:<host>` 防时钟回拨双算，且过滤过期 `replace_keys` 不反向扣减永久累计；删改命中最早起点或 `cpu_h<=0` 时分别按两表各自键维度独立重校准 `gpu_since`/`cpu_since`（使用 `_TOTALS_EPS = 1e-12` 防止吞掉微量混卡副桶）；在跑实时增量按已落库 `usage` 去重防重叠双算；SSH 断联恢复首轮放宽至 `tail -n 3000` 补拉记录；未升级只读/备节点全量优雅回退按 `usage` 或旧 v3 表聚合且不写库，`project_usage_totals_by_host` 在无 `project_host_totals` 表时安全返回 `{}`。按主机内部拆桶保留原始浮点精度，由 `merge_project_totals` 跳过无有效贡献空桶并在合并后统一终态舍入；总览快照（`projects`、`sched.projects` 与 `archived`）与项目快照统一导出 `totals` 并严格经 `users.view` / `_clean_sched` 按项目与主机权限隔离（管理员调度表对本人项目保留完整累计、对非本人项目严格仅按 `detail_hosts` 从内部 `totals_by_host` 精确聚合且所有投影一律剥离 `totals_by_host`，普通用户仅见本人项目）；前端由 `common.js`（`fmtUsageHrs`/`fmtUsageDay`/`projTotalsSummary`/`sumProjectTotals`/`projTotalsTip`/`projTotalsHtml`）唯一归一化、汇总与渲染，展示于项目页并列 KPI 卡片（`kpiUsageCard` + 详情抽屉，已移出顶栏胶囊）、总览「项目与调度」卡项目行、项目管理抽屉、已归档项目抽屉与算力池页调度表成员折叠人头行及项目行。

<a id="c237"></a>
### 237. 离线测试运行器、确定性多机模拟与本地开 PR 前一键预检入口

- **唯一实现（全量）**：`tests/run.py`（`_make_isolated_env`、`isolated_test_env`、`_build_shard_env`、`discover_tests`、`filter_suite`、`run_tests`、`run_sim_cli`、`PrePrStep`、`discover_ratchet_targets`、`build_pre_pr_env`、`resolve_flake8_cmd`、`build_pre_pr_steps`、`run_pre_pr_cli`）、`tests/sizes.py`（`SmallTest`、`MediumTest`、`LargeTest`）；本机资源限制 `tools/local_slot_pool.py`；类型门禁 `tools/type_gate.py`；Py3.8 远端冒烟 `tools/py38_smoke.py`
- **口径**：**离线测试运行器、确定性多机模拟与本地开 PR 前一键预检入口**。`tests/run.py` 为全仓唯一的离线测试、模拟与开 PR 前预检 CLI 入口（禁止另起平行零散预检脚本）。`isolated_test_env`、`_build_shard_env` 和 `build_pre_pr_env` 共用 `_make_isolated_env` 设置状态目录、主机配置、禁通知、禁钥匙串、关闭内网与主机检查、默认磁盘余量。常规模式按 `tests/sizes.py` 过滤，未指定目标时默认 `--workers auto`，按历史耗时或文件大小与用例数分片。`sim` 执行确定性多机模拟。`pre-pr` 先查工作区和暂存区空白，再并行检查全尺寸棘轮与 UTF-8、flake8、pyright、checkJs 和 Python 3.8 冒烟。通过后跑快测（`--ratchets-only` 可省略）与附加定向目标。参数和失败处理见[开发流程](../workflow/ops.md#怎么测与离线预览)。
- 本机各工作树默认共享 6 个测试槽位（`LABMON_TEST_SLOT_POOL`），类型门禁与页面测试的 Node 进程串行，默认堆上限分别为 1536 MB 和 3072 MB。`LABMON_NODE_MAX_MB` 可覆盖默认值，`NODE_OPTIONS` 中显式指定的 `--max-old-space-size` 优先。槽位数设为 0、CI 或无 `fcntl` 时不限制。

<a id="c241"></a>
### 241. PR 自动请审与进度监听

- **唯一实现（全量）**：`tools/codex_auto_review.py` 的 `is_review_request` / `is_codex_bot_login` / `parse_codex_review_state`、`tools/pr_watch.py` 的 `evaluate_pr`
- **口径**：**PR 自动请审与进度监听**。自动请审去重和只读监听共用机器人身份与审查状态解析。只认当前提交的完整 SHA 或至少 7 位的前缀，正文中以最后一条匹配状态为准。见[请审流程](../workflow/review.md#完整审查清单与兜底审查流程)。

<a id="c248"></a>
### 248. 项目空闲核对与同机公共采样

- **唯一实现（全量）**：`collect.run_probe` / `_host_sample`（`_probe_sample.host_sample` / `_HostSample.probe`）、`collect._hosts`、`probe._gpu_procs`、`agent.probe_for_project`、`collect._idle_inputs` / `_idle_probe_sig` / `_reuse_idle` / `_remember_idle`、`store.has_unsettled_usage`
- **口径**：后台 SSH 探针按状态目录和主机单飞。同代、连接和挂载配置相同时，等待方复用刚完成的 GPU、cgroup、负载和挂载读数。公共读数缓存 20 秒。跨项目的进程、检查、队列仍现场读取，只有同项目同规格的在途请求可共用整份结果。停止采集可中断等待。等待超时或 SSH 配额满按 `lan.SSH_BUSY` 处理，跳过 `link_step` 和历史写入，沿用通过代际与时效校验的项目探针。Agent 经 `agent._load_state(readonly=True)` 复用同一文件版本，叠加心跳后由 `probe_for_project` 裁剪并复制。池入口沿用物理机代读。`collect._RoundState.read_locked` 在原有叶子锁内复核文件签名，整轮只在磁盘变化时重读。`_idle_inputs` 复用 `worker.pure.probe_hashes`、`_hist_gpu_active_mask`、`_probe_mounts`、`health.status_active_projects`、`_worker_has_work`、权限与事件版本和结算检查。`_remember_idle` 只记成功发布的无告警空闲快照，`_reuse_idle` 用 `_storage` 重算存储告警并核对磁盘版本与心跳期限。唤醒轮走完整发布，见[快照新鲜度](../api.md#项目快照新鲜度)。

<a id="c249"></a>
### 249. 内网只读诊断与脱敏

- **唯一实现（全量）**：`diag.system_diag`、`projection_diag`、`host_diag`，共用 `_names`、`_tail`、`_events`、`_page`。
- **口径**：进程与存储复用 `deploy.diag`、`store.stats`。投影复用 `users.view`、`users.visible` 与项目页投影，只比较计数与缺项。诊断期间 `store.without_imports` 禁止自动迁移。CLI 只传参和显示结果。

<a id="c250"></a>
### 250. 项目人工介入待办

`escalate.change` 按项目和键登记、定级、消警。`escalate.rows` 统一做过期处理和项目页投影，`Project.once` 调它巡检补推。项目输出目录下的 `.labmon/escalations.json` 独立加锁、原子写入。`_deliver` 只计成功投递，个人开关复用 `push.preferences`，类别、常规回执和免打扰沿用 `service.notify`。见[接口](../api.md#人工介入待办)。

<a id="c252"></a>
### 252. 静态门禁的导入图、函数复杂度与文档预算

[导入图](../../tools/import_graph.py) 的 `scan_import_graphs` 分开返回顶层和仅延迟导入的边。架构、客户端和池边界共用这份判定。[函数复杂度](../../tools/complexity_gate.py) 的 `measure` 逐函数计分，`compare` 判定增量和豁免。架构、复杂度和类型检查共用 [Git 基准](../../tools/gate_base.py)。文档容量只在 [文档预算表](../../tests/test_doc_budget_ratchet.py) 定义，由 `check_document` 分级处理。
