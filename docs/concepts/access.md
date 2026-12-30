# 唯一实现口径：账号权限、多域存储与语言

返回 [唯一实现主索引](../concepts.md)。本页收录：账号与路由鉴权、多用户视图、共享盘与多域目录树、成员目录绑定、双语词典与客户端分发。

<a id="c38"></a>
### 38. 命名存储域、共用 `worker_home` 与快照同盘身份

- **唯一实现（全量）**：`labmon/storage.py`（`normalize`、`inherit_domain`、`host_storage`、`storage_domain_id`、`storage_root`、`shared_roots`、`public_root`、`DEFAULT_WORKER_HOME_DIR`）、`storage_preview.migration_preview` / `scan_history`（离线迁移预检）、`config._storage_config`、`users._storage_hosts`、`config.home_key`、`config.home_peers`、`caps.norm_shared_home_path`、`caps.shared_home_of_entry`、`api.hosts`（`home_with`）、`api.home_text`
- **口径**：**命名存储域与快照同盘身份**。[`[storage.<id>]`](deploy.md#命名存储域) 由 `storage.normalize` 校验，主机 `storage` 转为 `storage_id`，`read_storage` 只扩展可达挂载点。旧配置不推断域 ID。调度仍按 `config.home_key` 分组；快照条目统一由 `caps.shared_home_of_entry` 提取规整共享盘路径，供跨主机代理推演同盘校验与搬登记边界共用。

<a id="c51"></a>
### 51. 账号与组内人员绑定、主机使用人与人员名册

- **唯一实现（全量）**：`users.resolve_accounts` / `effective_members` / `person_account` / `person_of` / `people_of` / `_check_bind` / `free_people` / `add` / `residual_references` / `bind_person` / `removing_person` / `remove`；`fleet.host_holder` / `legacy_person` / `account_person` / `project_people` / `share_key` / `pool_person_weights` / `registered_people`、`fleetboot.roster_name` / `set_person`；页面 `personCard` / `directoryDrawer`（overview_js/fleetops.js）
- **口径**：**账号与组内人员绑定、主机使用人与人员名册**：账号与组内人员仅认账号库显式 `fleet_person` 绑定（不按同名猜），人员反查经 `person_account` 按 `casefold()` 匹配，冲突时不选。账号名单经 `resolve_accounts` 统一解析，等待队列由 `users._filter_queue_member` 区分账号和人员。`users.add` 与 `users.remove` 经 `_edit_account_resources` 依次锁主机配置、项目登记、账号。建号前由 `users.residual_references` 只读核查主机、共有池、项目（含归档）、存储域成员目录及 Colab 池显式引用。删号清理个人主机、授权、权重及项目归属。主机与池共用 `config._table_path` / `_blocks` 定位表头，`_remove_account_refs` / `_check_removed` 清除并复核指定账号。人员名册与历史用量按登记人员统计，无主兜底走 `fleet.legacy_person`。

<a id="c70"></a>
### 70. 人员缩写、自定义头像与账号转人员名

- **唯一实现（全量）**：后端 `users.parse_avatar` / `set_avatar` / `clear_avatar` / `avatar_meta` / `read_avatar` / `avatars_map` / `avatar_path`；前端 `pabbr` / `avatarInfo` / `avatarUrl` / `avatarInner` / `pfav`（overview_js/core.js）、`accAv` / `avatarPickFile`（overview_js/account.js）、`syncAvatarFromSnap`（overview_js/app.js）、`acctPerson`（overview_js/project.js）
- **口径**：**人员缩写、自定义头像与账号转人员名**：头像由 `users.parse_avatar` 做纯标准库魔数与宽高校验（≤128 KiB、1..512 px 静态 PNG/JPEG/WebP），落盘按哈希存储并显式分 `users`/`people` 命名空间防同名歧义；加载失败自动回退文字缩写与共享盘配色。账号转人员名只读账号库 `fleet_person`。

<a id="c116"></a>
### 116. 工作台用量记录查询与独立机历史转送索引

- **唯一实现（全量）**：`store.keep_usage` / `query_usage` / `has_usage` / `drop_usage_rows` / `usage_index` / `usage_index_drop` / `usage_rows_by_id`；`ephemeral.spec_cu_rates`、`colab_pool.schedule.packing_histories`、`overview._hist_payload` 与 `worker_history.resource_history`（`_hist_pick`、`_hist_add`、`_hist_prune`、`HIST_ROW_KEYS`）；`collect._attempts`
- **口径**：**工作台用量记录查询与独立机历史转送索引**：统一读写内置 SQLite `usage` 表（保留 30 天）；历史转送和规格单价用 `usage_index` 只读新增行，按键删除或修正后重建。单价按规格保留最新观测，查询时按秒裁剪。总览同一轮按项目集合复用历史，分别保留各组上限。

<a id="c146"></a>
### 146. 账号、会话、令牌、个人 Google 邮箱、登录/设置码与用户 CLI

- **唯一实现（全量）**：`users.check` / `recheck` / `ident` / `_resolve_ident` / `_require_scope` / `SCOPES` / `IMPLIES` / `ROLE_SCOPES` / `can_ops` / `login` / `setup` / `change_pw` / `_setup_code_ok` / `token_add`（含内网 `never_expire` 守卫）/ `revoke` / `add` / `set_role` / `reset` / `remove` / `listing` / `_edit` / `local_ok` / `GMAIL_TYPO_DOMAINS` / `normalize_google_email` / `get_google_email` / `_save_google_email` / `set_google_email`；CLI `__main__.cmd_user`、`client.login` / `_save_admin_meta` / `admin_expired_hint` / `has_valid_admin_token`
- **口径**：**账号、会话、令牌、登录/设置码与用户 CLI**：口令 PBKDF2 加盐常数时间比较，设置码/会话/令牌仅存 SHA-256 哈希；错误登录防枚举计数锁定，真实账号命中真实设置码返 `409 need_setup`/`400 setup_expired` 且不耗码不漏原文；作用域与角色取交集，吊销立即生效。详见[接口文档](../api.md#账号与角色)。

<a id="c147"></a>
### 147. 路由权限单源表、HTTP 分派、登录跳转与 Cookie 属性

- **唯一实现（全量）**：`serve.ROUTES`（`Route.handler`，含 `/api/account/google-email`、`/api/colab/invitations`、`/api/colab/pools/<pool>/members` 及 `withdraw`/`accept`/`decline`/`leave`/`retry-share`）、`serve.route_of`、`serve.Handler._allow` / `_cookie`、`serve.login_url`、`serve.safe_next`
- **口径**：**路由权限单源表、HTTP 分派、登录跳转与 Cookie 属性**：全量路由权限与分派方法单一收口在 `serve.ROUTES`（未登记 GET 按 `read`、写方法按 `admin`）；`Handler` 鉴权后按表分派，看板按需查询委托 `http_views`，项目页与明细委托 `http_project_views`。平台操作路由在公网入口直接 404；登录跳转 `next` 限本站相对路径。详见[接口文档](../api.md#路由要的权限)。

<a id="c148"></a>
### 148. 对象所有权、主机使用/管理权与表驱动对象鉴权

- **唯一实现（全量）**：`users.owner_of` / `can_write_project` / `can_manage_project_lifecycle` / `can_manage_pool` / `need_pool_manage` / `need_room` / `can_manage_host` / `need_host_manage` / `is_non_owner_personal` / `can_host_project` / `need_host_project` / `need_project_read` / `need_project` / `need_host` / `need_list` / `need_reg` / `need_pause` / `need_holder`、`projects.owner` / `set_owner`、`config.host_users` / `host_allows_user` / `set_host_users`、`serve.OWN_HANDLERS` / `OWN` / `Handler._own` / `Handler.guard`
- **口径**：**对象所有权、主机使用/管理权与表驱动对象鉴权**：管理员只写本人和无主项目。他人项目可只读排障、换归属、按版本清理归档。管理员可向任意活跃项目发送运维提醒。池主按 Colab 池号或算力池登记归属判定，公共池由管理员管理。普通用户名下项目上限 `USER_PROJECTS`（含已归档）；个人主机管理权严格仅放行机主本人（被共享管理员亦 403 且限本人项目）；全站对象级鉴权表驱动收口于 `serve.OWN_HANDLERS` / `Handler._own`，锁内复核复用同一 `Handler.guard`。

<a id="c149"></a>
### 149. 多用户/管理员快照投影、时间线占用与记录隔离

`users.access` 确定访问范围，`users.view` 组装响应。`domain.user_view` 按已解析的权限裁剪任务、借用、本人服务器和调度标记，从可见快照归集项目、人员与账号。`joint.views` 把有效授权与查看者可见池取交集，`domain.user_view._joint_row` 据此裁剪登记和车道，`users.project_joint_view` 再裁剪任务落点。匿名排队行只显示联合标识与归属类别。总览和项目响应按身份、查看范围、语言、配置与联合授权签名隔离。

- **唯一实现（全量）**：`users.read_viewer` / `full_view` / `_view_scope` / `management_fields` / `project_permissions` / `host_permissions` / `record_filter` / `observation`、`users.access`、`users.admin_projects`、`users.HostView`、`users._RunTimes`、`users.view`（`VIEW_KEYS`、`_clean_host`、`clean_occ`、`_host_visibility`、`_clean_admin_wake`、`_build_person_colors`）、`users.view_host_series` / `view_pool_series` / `view_occ` / `view_disk` / `project_events_view`、`users.visible`（`_related`）、`domain.user_view`（`Access`、`SELF_FLEET_KEYS`、`SELF_BORROW_KEYS`、`VIEW_DONE_MAX`、`_clean_with`、`_norm_prog_num`、`_clean_done_row`、`_clean_after`、`_barriers`、`_clean_host_borrow`、`_trim_done`、`_occ_host_plan_pins`、`_is_other_work`、`_sanitize_work`、`_clean_srv`、`_self_fleet`、`_host_projects`、`_admin_private_projects`、`_clean_sched_flag`、`_sched_rows`、`_collect_view_projects`、`_pool_entries`、`_add_person_name`、`_collect_occ_people`、`_collect_host_people`、`_collect_view_people`、`_joint_row`、`_view_reg_queues`）、`disk.person_storage`、`disk.member_totals`、`pool.summary`；前端 `objReadonly` / `objCanManage` / `isReadonlyProject` / `isReadonlyPool` / `isOtherPersonalHost` / `isReadonlyHost` / `isAdminView` / `isAdminRoProject` / `isAdminRoPool` / `isAdminRoPersonalHost` / `isAdminRoHost` / `personalOwnerTagHtml` / `canChangeProjectOwner` / `canWrite` / `canWeight` / `MEMBER_PALETTE` / `buildPersonColorFallback` / `personColor` / `poolMemColor` / `otherPersonName` / `otherPersonColor` / `otherJobLabel` / `otherProgSteps` / `occEnd` / `occTimeText` / `behindDesc`（common.js）、`canUseFullScope` / `viewScope` / `isFullView` / `withScope` / `setViewScope` / `viewScopeSegHtml` / `ownProjects` / `OTHER_PROJS` / `otherProjOf` / `otherProjsNeed` / `isOtherJob`（overview_js/core.js）、`visibleProject`（overview_js/home.js）、`otherProjsDrawer`（overview_js/project.js）、`colabIsObserver`（overview_js/colab.js）、`diskByPersonCard`（overview_js/storage.js）
- **口径**：先经 `_host_visibility` 判可见范围再按白名单裁字段（`caps.HostDisplayFields`、`_STATUS_KEYS`，绝不整份复制主机/状态字典，新字段默认不暴露）。普通用户仅见本人项目与授权主机，他人任务严格匿名脱敏，`Access.hidden` 撤权即刻生效。管理员日常工作台按 `admin_projects`（本人 + 无主）裁剪项目与通知、排除他人私有机与未参与的临时机，在可见公共机、池机和临时机上保留各人真实占用与轻量 `proj_meta`；前端所有项目跳转链接统一复用 `visibleProject`（普通用户严格限于本人项目，管理员可从算力池调度表、记录页、人员页或侧边栏独立「他人项目 (M)」抽屉进入他人项目页只读排障，顶栏显示 `<人名> · 他人项目 · 只读排障` 并隐藏写操作，管理抽屉仅保留管理员生命周期操作 `POST /project/owner` 与已归档 `POST /project/delete`）；主机页/总览主机墙、算力池页与 Colab 池页仅对管理员提供紧凑 `.seg` 开关切至 `scope=all` 只读排障，所有下钻接口透传范围并按范围隔离缓存，他人个人机/私有池隐藏全部控制控件。记录页默认降噪，支持显式 `host`/`project`/`scope=all` 并保持 `cats_only`/分页参数一致。常规读与全景按身份、角色和生效范围隔离缓存，观测响应过滤凭据且绝不原地改共享快照。详见[接口文档](../api.md#普通用户看到的)。

<a id="c150"></a>
### 150. 个人推送配置与发送及未配推送/未连 CLI 引导判定

- **唯一实现（全量）**：`service.set_user_push` / `user_push` / `push_view` / `user_push_test` / `notify`（复用 `push.py`）；`isPushConfigured` / `activeCliTokens` / `hasActiveCliToken`（common.js）；`isPushMissing`（overview_js/core.js）；`accPushHintBanner`（overview_js/account.js）
- **口径**：**个人推送配置与发送**：各账号独立配置 `notify.d/<账号>.toml`，页面仅显示打码目标，发送与防 SSRF 复用 `push.py`。`push.preferences` 校验例行回执与免打扰，`dnd_active` 按北京时间判定每日免打扰时段，支持跨午夜。字段见[推送接口](../api.md)。未配推送提醒与强引导统一复用 `common.js` 的 `isPushConfigured` / `pushRecommendBanner`（支持 `ttlMs` 限时暂隐与 `dismissible: false` 常驻无关闭态）/ `pushRecommendDismissed` / `dismissPushRecommend` 与 `overview_js/core.js` 的 `isPushMissing`：覆盖总览主页「新手上手清单」（`homeChecklistCard`，未配推送仅 24 小时暂隐）、侧边栏与移动端「更多」常驻红点（`navModel`）、「我的账号」顶部「通知推送」页签红点（`meTabs`）、「账号与安装」页内轻量引导条（`accPushHintBanner` 仅做场景判定并调用 `pushRecommendBanner({..., dismissible: false})`）及进入 `#/me/push` 自动展开配置表单（`accLeave`）、Colab 共享池池主与本人项目页顶部轻引导条（`projectPushBanner`）。

<a id="c151"></a>
### 151. 客户端分发、自动更新、旧版清理与 skill 同步/漂移体检

- **唯一实现（全量）**：`dist.wheel` / `install_sh` / `ca_cert` / `server_url_key` / `merge_client_servers` / `upsert_client_toml` / `update_temp_dir` / `bootstrap_install` / `strip_win_long_prefix` / `normalize_link_target` / `same_path` / `probe_link_target` / `is_junction` / `fixed_entry` / `resolve_fixed` / `updated_executable` / `path_entry_points_to_fixed` / `_install_win_entry` / `_remove_path` / `install_wheel` / `Installed` / `version` / `note_failure` / `failed_wait` / `clear_failure` / `_prune` / `hold_version` / `release_version` / `client_status`；skill 相关 `dist.SKILL_REL` / `skill_entry` / `_skill_entries` / `_link_skill` / `ensure_skill` / `skill_status` / `skill_status_lines` / `skill_problem_hint` / `skill_files` / `skill_changes` / `skill_changes_text` / `skill_read_paths` / `skill_diff_summary` / `skill_diff_commits` / `skill_note` / `encode_skill_header` / `decode_skill_header`、`config.COMMIT_HEADER` / `SKILL_CHANGED_HEADER`、`deploy.tell_text`、`colab_host._instance_lock` / `ColabHostDaemon._try_update`、`client.install_update` / `suppress_stale_hint` / `stale_hint`、`__main__.cmd_skill` / `cmd_check` / `_wait_update` / `_wait_resume` / `_wait_outdated`
- **口径**：**客户端分发、自动更新、旧版清理与 skill 同步/漂移体检**：客户端和看板共用 `labmon` 入口。仅 `dist.wheel` 构建时读取 `workerctl.DEPLOY_REF`，从已提交版本生成零第三方运行时依赖的离线 wheel，`client.toml` 增量合并与 URL 等价去重统一走 `dist.upsert_client_toml`。`dist.update_temp_dir` 统一管理更新与引导安装的临时目录，系统临时目录创建失败时回退到数据目录下的 `.tmp`，并供 `venv` 和 `pip` 使用。`wait` 与 [Colab 本机守护](../colab-pool.md) 共用指定版本安装、入口复核和失败退避。守护用供给端令牌及入口后台安装，后续空闲心跳复核版本后按池互斥换版。skill 随客户端分发至 Claude/Codex/Gemini/Cursor 目录，自动补修断链而不覆盖旧副本（`--force-skill` 强制同步）；带鉴权 CLI 响应附 `X-Labmon-Commit` 与 `X-Labmon-Skill-Changed`，客户端 stderr 至多提示一次版本/skill 漂移，换版后 skill 变更唤醒会话并附精简变更摘要。详见[接口文档](../api.md#客户端分发)。

<a id="c152"></a>
### 152. 页面身份裁剪、401 回登录页与账号管理视图

- **唯一实现（全量）**：`users.me`（`serve.Handler._me_packed`、`web_assets.fill`）；前端 `canOps` / `canWrite` / `canWeight` / `opsNote` / `toLogin`（common.js）、`labmon/login.html`、`ACC` / `accClearSensitive` / `accGoogleEmail` / `accSaveGoogleEmail` / `accLoad`（含 `googleEmail`） / `accPost` / `accAct` / `tokAdminOptSync` / `accountFormSubPop` / `avatarRemoveSubPop` / `googleEmailSec` / `mePage` / `accItem` / `accShow`（overview_js/account.js）、`directoryDrawer`（overview_js/fleetops.js）
- **口径**：**页面身份裁剪、401 回登录页与账号管理视图**：`users.me` 为页面内嵌 `ME` 与 `/api/me` 同源，前端按 `canOps`/`canWrite`/`canWeight` 裁剪操作入口（公网管理员将平台操作换成提示），遇 401 统一跳转登录页。

<a id="c153"></a>
### 153. 共享盘用量扫描、默认公共目录、归属判定与按人投影

- **唯一实现（全量）**：`worker.pure.project_root`、worker `Disk`（`step`/`start`/`done`/`want`/`forced`）、`Worker.disk_ends` / `scan_chain` / `disk_do`、`Pace`；看板 `disk.PUBLIC` / `PUBLIC_RES_DIRS` / `default_public_dirs` / `public_dirs_for` / `_worker_home_dirs` / `_sanitize_public_owner` / `owner_of` / `owners_sig` / `shared_root_for` / `shared_top_dir` / `_disk_dir_owners` / `disk_dir_relation` / `shared_project_root` / `update` / `project_storage` / `person_storage` / `person_disk_dir`、`api.my_disk`、`collect._storage` / `_person_disk_burst_alert` / `write_groups` / `write_text` / `gb` / `dir_name`；前端 `GB` / `dGB`（common.js）、`DKC` / `diskSelfOwners` / `diskBar` / `diskBarSelf` / `diskDomains` / `diskPublicSection` / `squarifyTreemap` / `diskWorkspaceSection` / `diskDrawer` / `diskOwner`（overview_js/storage.js）、`dirName` / `storageChip`（page_js/resources.js）
- **口径**：**共享盘用量扫描、默认公共目录、归属判定与按人投影**：`disk._alerts` 按存储域和告警键为管理员保留 6 小时冷却。低余量与项目挂载点共用 `disk.low_limit`，余量回升 5%（最多 10 GiB）解除。预计耗尽与暴涨也留 5% 恢复带。worker 限速串行扫描（共享盘与本地盘共用节奏与限速 `Pace`），`worker.common.project_dir` 与 `disk.shared_project_root` 共用 `worker.pure.project_root`，以项目根拆分统计和触发重扫。服务端 `_ours` 与 `project_storage` 通过 `disk.shared_project_root` 综合主机队列、全局 `regs`、近 7 天共享主机用量与扫描索引中归属一致的 `<shared_root>/<owner>/projects/<pid>` 发现所有成员共享盘项目根（不局限于单机 `data_root` 前缀），活跃共享盘项目未触发单项目 `disk:` 时由 `collect._person_disk_burst_alert` 将全局 `burst:<人>` 同步为会话告警 `disk_person:<项目>`。默认公共目录涵盖 `envs`/`datasets`/`weights` 及共享盘一级 `worker_home`（`owners.json` 覆盖优先）；普通用户按人投影经 `disk.person_storage` 白名单下发总盘概况、本人目录与脱敏公共分组（折叠 `worker_home` 与 `.` 并剥离 `top`，变更 `owners.json` 同步失效缓存），屏蔽他人与未认领目录。详见[组内服务器文档](../fleet.md#共享盘)。

<a id="c154"></a>
### 154. 本地盘开机以来新写入扫描

- **唯一实现（全量）**：worker `rootfs_info`、`LocalDisk`（`scan_units`、`scan_unit`、`prune`、`since`、`storage`）；组内探针 `fleet_probe.sh`、`fleet._scan` / `scan_due` / `_wrote`
- **口径**：**本地盘开机以来新写入扫描**：`rootfs_info` 比较挂载表中 overlay 的 `upperdir` 与本地盘绑定文件的根路径。隐藏写入层或无法识别共同存储目录时忽略绑定卷。仅当 `/tmp` 共用根卷时，才用宿主卷限制其有效容量和余量。worker `LocalDisk` 与组内探针 `fleet_probe.sh` 仅扫开机后变动过的目录并按前三级汇总，同一次区分 labmon 缓存/临时与外部写入。

<a id="c155"></a>
### 155. 本地盘新写入汇总与提示文案

- **唯一实现（全量）**：`fleet.local_writes`（`server_lw`、`overview._annotate`）、`fleet.lw_text`、`borrow.wrote_note`；页面 `lwText` / `lwLeft`（overview_js/storage.js）
- **口径**：**本地盘新写入汇总与提示文案**：合并 labmon 之外的新增写入与私有 `/dev/shm`，超 `LOCAL_ACK` 触发操作二次确认；Python `lw_text` 与 JS `lwText` 保持同句同口径（单测跨端对齐）。

<a id="c184"></a>
### 184. 独立主机本地工作盘扫描、成员分组、可回收判定与展示

- **唯一实现（全量）**：worker `worker/disk.py` `WorkDisk`；看板 `disk.local_by_person` / `_local_account` / `_local_owners` / `local_view`、`disk.host_work_disk`、`disk.project_storage`、`api.disk`；页面 `workDiskBar` / `workDiskBlock`（overview_js/storage.js）、`storageChip`（page_js/resources.js）
- **口径**：**独立主机本地工作盘扫描、可回收判定与展示**：worker `WorkDisk` 复用 `Disk` 与 `Pace(LOCAL_IOPS)` 限速扫描 `<data_root>`（`follow_symlinks=False`）。`disk.local_by_person` 复用 `config.is_personal_host` 和成员目录证据区分独享与多人布局。`local_view` 经 `_local_owners` 复用 `users.owner_of` 与 `users._key` 归并登记项目、临时文件、未登记目录和外链。可见范围先由 `users.storage_views` 确定，计量不授予权限。看板 `disk.host_work_disk` 对闲置 ≥14 天、体积 ≥1 GiB 且无活跃队列的目录标为 `reclaimable` 并汇入 `disk.project_storage` 的 `standalone` 分组，前端由 `workDiskBar`/`workDiskBlock` 与项目页 `storageChip` 展示。`WorkDisk.summary` 单列 `cache_m`，`_local_owners` 传给缓存子项。`diskNodeRoleTag` 统一标记独立机项目下达到 20 GiB 或非空且超过 14 天未改的缓存。

<a id="c242"></a>
### 242. 按存储域绑定成员目录与账号代次

- **唯一实现（全量）**：`storage.resolve_member_dirs`、`storage.update_member_dirs`、`storage._checked_members`、`storage.member_owners`、`disk.member_dirs` / `set_member_dirs` / `settings`、`users.account_uid`、`users.residual_references`
- **口径**：**按存储域绑定成员目录与账号代次**。由 `disk.member_dirs` 装配账号、配置和同盘快照，`storage.resolve_member_dirs` 区分新建首选与已确认访问集合。仅账号 UID 匹配的主目录和别名进入集合，旧代次占位并阻止回退。计量只按域补齐归属，不能反推授权。删号保留绑定，`users.residual_references` 经 `disk.member_references` 检查所有域。见[维护契约](../deploy.md#成员目录绑定)。

<a id="c243"></a>
### 243. 多域磁盘与目录树

- **唯一实现（全量）**：`disk._default_domain` / `_scope` / `storage_tree`、`users._domain_sources` / `storage_views`、`api.disk_query_params` / `disk_query_result`、worker `scan_unit` / `WorkDisk._public_units`
- **口径**：**多域磁盘与目录树**。`disk._default_domain` 将旧盘历史固定到原扫描域，`_scope` 隔离扫描索引、小时历史、告警与计量。旧盘继续读原文件，其余域用独立子目录，归属和提醒线写入 `owners.json` 的 `storage.<域>`。`users._domain_sources` 核当前主机与池权限，`users.storage_views` 裁剪，`disk.storage_tree` 唯一构树并识别正式资源。线上与离线预览共用 `api.disk_query_params` 和 `api.disk_query_result` 校验参数、筛选分页、展开子树和统计公共资源分类。worker 的 `scan_unit` 单遍保留最多 32 个增强子项，`WorkDisk._public_units` 最多回传 96 个资源单位。公共资源与成员直属外链共用 `_scan_links` 限时轮扫和 `_external_mounts` 按设备采样。`WorkDisk.scanner` 为成员外链单设预算和缓存，`summary` 只读索引，`_user_unit` 汇总 `storage.work.users`。成员 `b` 与外链 `ext_b` 分账，`ext_partial` 标记不完整，`external` 子项不进入祖先热盘合计。见[存储查询](../api.md#存储查询)。

<a id="c244"></a>
### 244. 公共资源查询与待清理

- **唯一实现（全量）**：`worker.pure.public_refs`、`disk.keep_public_refs` / `reference_hints` / `mark_cleanup`
- **口径**：**公共资源查询与待清理**。`worker.pure.public_refs` 从任务命令和声明提取资源相对路径，`disk.keep_public_refs` 只保留任务标识摘要、项目、时间与路径，`reference_hints` 按域和可见项目去重。`disk.mark_cleanup` 只在主节点改标记。查询、覆盖边界和权限见[存储查询](../api.md#存储查询)。

<a id="c245"></a>
### 245. 语言偏好、双语词典、无副作用显式语言与双语指引/提示词

- **唯一实现（全量）**：`i18n.normalize_pref` / `resolve_lang` / `language_fields` / `t` / `PAGE_I18N_SCOPES` / `LOGIN_COMMON_KEYS` / `frontend_bundle(..., scope=..., language=...)` / `Notice` / `notice` / `notice_parts` / `error_text` / `ok_text` / `localize_response` / `cli` / `cli_headers` / `cli_response`、`web_assets.WebAssets._i18n_script`、`serve.Handler._request_lang`、`users.notify_langs`、`service._render`、`users.set_lang` / `me`、`api.set_me_lang`、`labmon/locales/glossary.toml`；前端 `langLoad` / `registerI18n` / `t(key, params, opts)` / `hasI18nKey` / `featureMetaLocal` / `fleetOpLabel` / `fleetOpLabelByName` / `scopeDisplayName` / `scopeDisplayHelp` / `actorDisplayName` / `langMeApiUrl` / `langSystemMatch` / `langSystemResolve` / `langDescText` / `langSyncDetected` / `langToggleHtml` / `langPopOpen` / `langPopClose` / `langPopToggle` / `langPopPlace` / `langSyncFromParent`（common.js/page_js/app.js）、`onboardText` / `onboardAiItems`（help.js）、`tokenDisplayName` / `accGuideLang` / `guideLangSegHtml` / `setupGuideText(..., opts)` / `aiOnboardPrompt(..., opts)`（account.js）
- **口径**：**语言偏好与词典**。显式偏好保存在 `users.json` 的账号字段 `lang`。页面和[账号接口](../api.md#账号接口json都过防跨站检查)共用 `i18n.language_fields`。后台推送由 `users.notify_langs` 批量读取，`auto` 偏好优先沿用账号最近上报的 `detected_lang`（尚未上报时回退中文），显式 `en`/`zh-CN` 优先。`i18n.notice` 使用仅后端可读的 `notify` 词典，缺英文回退中文，双语缺失沿用原文。`Handler._gate` 每次请求重置语言，`_allow` 使用 `Ident.lang` 协商展示语言。账号、请求头与命令行的优先级见[账号接口](../api.md#账号接口json都过防跨站检查)。`localize_response` 替换错误响应顶层 `error` 及写操作 2xx 响应顶层已知提示 `msg`（`ok_` 前缀或 `Notice`，未知自由文本原样透传），`cli_response` 处理命令提示。系统公告由 `announcements_view` 按请求生成，总览和项目缓存区分语言。词典按 `locales/<语言>/<命名空间>.json` 拆分。看板分发的 wheel 包含全部 `locales` 资源，远端 worker 的 zipapp 不带词典。`i18n._words` 按文件签名刷新磁盘词典，压缩包内按资源读取。两种语言都缺译文时，命令行保留诊断参数。前端 `t(key, params, opts)` 只替换 `{name}`，缺译文时依次回退已加载的另一语言和键名；前端支持 `opts.lang` 无副作用指定语言（不改 `ME.lang` / `localStorage` / `<html lang>`），供 `setupGuideText`、`aiOnboardPrompt`、`onboardText`/`onboardAiItems` 与双语 `.seg` 指引预览/复制共用；工作台切换语言时经 `langSyncFromParent` 同步项目详情 iframe。`web_assets.WebAssets._i18n_script` 按页面域与语言导出白名单词典。HTTP 壳只引用当前语言包。单语包另从另一语言的词典按页面域提取 `i18n.CANONICAL_KEYS` 指定的原文，供 `i18nDomain` 识别默认池名、主机标签等。`__LABMON_I18N_CANON__` 不计入已加载语言。首次切换由 `langLoad` 加载并经 `registerI18n` 合并到 `I18N`。`notify`、`errors`、`cli`、`caps` 和 `fleet` 仅供后端使用。术语和禁用词由 `tests/test_i18n_ratchet.py` 校验，并附 Push/Notice 裸中文 AST 棘轮（`tests/py_i18n_budget.json`）与 `notify.json` 英文全条目渲染零汉字校验；迁移后用 `python3.11 -m tests.test_i18n_ratchet --update` 下调页面中文行数上限。`i18n.Notice.to_meta` / `render_meta` 供快照（`collect.alert`、`hostcheck`）保存精简元数据，在 `/overview.json` 与 `/p/<id>/snapshot.json` 按请求者语言延迟渲染并剥离内部 `_i18n` 字段；`caps.host_tags` / `host_unsupported` / `supports`、`health.alert_summary` / `dur_notice`、`fleetops.op_name`、`hostcheck.view` / `localize_view`、`lease.view` / `text`、`fleetboot.preview` / `worker_probe_state`、`fleetgrab.quota_preview_for_pool` / `preview_task` 均支持按 `lang` 本地化。保留的中文匹配项按来源分组：`common.js` 与 `app.js` 识别离线状态、成员与池名；`colab.js` 识别倒计时、默认池名和同步结果；`fleet.js`、`fleetops.js` 识别租期、平台作业、主机密钥和检查项；`home.js`、`sched.js` 解析等待原因与事件；`storage.js` 识别存储分类和清理结果；`page_js/` 识别估时、依赖、实例事件和任务组状态。

<a id="c251"></a>
### 251. 运维代操作授权、确认与结果追踪

- **唯一实现（全量）**：`cli_contract.MAINTENANCE_ID` / `validate_reason` / `observation_text` / `Denied`；`maintenance.MaintenanceContext` / `preview` / `execute` / `status` / `recover`、`joint.maintenance_grant`、`queuectl.retry_registered` / `kill_job`、`store.save_maintenance` / `maintenance_rows`、`records.maintenance_event`；前端 `canMaintenanceRetry` / `maintenanceEventMeta` / `maintenanceResultMeta` / `maintenanceStateLabel` / `maintenanceDeliveryLabel` / `maintenanceEventText` / `maintenanceEventDetail`（common.js）、`isOtherActiveProject` / `canOpenMaintenance`（overview_js/core.js）、`maintDrawer`（overview_js/project.js）、`projectMaintenanceMarks`（page_js/timeline_model.js）
- **口径**：内网管理员只可经[独立接口](../api.md#运维代操作)代为重跑他人项目的一条失败任务，或请求终止一条在跑任务。`actor` 负责鉴权和审计，`owner` 与 `owner_uid` 确定项目身份，目录按 `directory_account` 展开。复用算力范围、认领来源和代办机筛选。联合登记仅复核已提交授权与全部有效围栏。实际宿主必须仍在授权内。预览绑定动作、失败代次或运行实例和重排选择，操作编号跨动作冲突。重跑与[受控终止](worker.md#c137)分别核验回执，只有重跑成功才重置失败提醒。SQLite 先落意图再发一次请求，终态与项目事件同写。恢复只补回执、唤醒和个人推送。
