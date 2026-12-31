# 唯一实现口径：工作台与项目页前端组件

返回 [唯一实现主索引](../concepts.md)。本页收录：前端公共原语、时间线、主机卡、抽屉与浮窗、筛选菜单、时间轴、主题、公告、帮助与 iframe 缓存。

<a id="c13"></a>
### 13. 页面时刻格式化

- **唯一实现（全量）**：`ts`、`tsMD`、`tsHM`、`tsNear`（common.js）
- **口径**：**页面时刻格式化**：输入均为 epoch 秒（空值显示 `—`），按浏览器本地时区输出月-日 时:分、月-日、时:分或“今天只写时分”。

<a id="c14"></a>
### 14. 时长文字格式化

- **唯一实现（全量）**：页面 `dur`（common.js）；后端 `config.fmt_dur`
- **口径**：**时长文字格式化**：输入为秒，按 1 分钟内写秒、90 分钟内写分钟、2 天内写小时、更长写天的统一档位；前端 `dur` 与后端 `config.fmt_dur` 同口径。

<a id="c69"></a>
### 69. 服务器池类型文字

- **唯一实现（全量）**：`fKind`（overview_js/fleet.js）
- **口径**：**服务器池类型文字**：统一映射为「自用 / 公用 / 专用」。

<a id="c71"></a>
### 71. 普通用户此刻可用主机列表

- **唯一实现（全量）**：`myHosts`（overview_js/home.js）
- **口径**：**普通用户此刻可用主机列表**：合并单独授权的 `ME.hosts` 与快照中本人项目已有车道的主机，总览「开始使用」与「我的账号」同口径。

<a id="c79"></a>
### 79. 按钮旁浮窗、轻量动作菜单与平台操作确认弹窗

- **唯一实现（全量）**：`popMenu`、`popConfirm`、`popToggle`、`popClose`、`closePop`、`fitPops`、`opPop`（overview_js/fleet.js）
- **口径**：**按钮旁浮窗与平台操作确认弹窗**：同一时刻只开一个浮窗（`POP`），点击外部或 Esc 关闭（含输入控件时不因点外部关闭），窄屏贴底避让底栏与软键盘；配色区分主色推荐、红框中断与琥珀框撤销。

<a id="c80"></a>
### 80. 平台操作风险三层文案与中断说明

- **唯一实现（全量）**：`riskSay`、`riskNeed`、`riskMore`、`busyText`（`renewWarn`，overview_js/fleetops.js）
- **口径**：**平台操作风险三层文案与中断说明**：按「一句结论 → 必勾风险项 → 折叠细节」三层呈现，单台续租、关机弹窗与换人向导共用。

<a id="c81"></a>
### 81. 批量续租抽屉

- **唯一实现（全量）**：`renewDrawer`（`rpList`、`rpBody`、`DH.renew`，overview_js/fleetops.js）
- **口径**：**批量续租抽屉**：路由 `#/hosts/scm/renew`（单台预勾带 `/<id>`），每行独立勾「已说好」，借用中禁选并提示归还或核对；无有效会话时确认后后端自动无感续登。

<a id="c82"></a>
### 82. 弹窗选将来时刻控件

- **唯一实现（全量）**：`whenPick`（`whenInit`、`whenNow`、`whenTap`、`whenAdd`、`whenBlur`、`whenInput`、`whenRead`、`whenSync`、`whenSay`、`whenT`、`whenPast`、`whenHalf`、`whenStop`、`dtLocal`，overview_js/fleet.js）
- **口径**：**弹窗选将来时刻控件**：缺省取下一个 5 分钟档，快捷加时签基于当前值累加，晚于租期给出说明，过去或未填完标红拦截提交。

<a id="c83"></a>
### 83. 主机名三种写法（短名/全名/使用人）

- **唯一实现（全量）**：`hostShort`（common.js）、`h.label`、`fName`（overview_js/fleet.js）
- **口径**：**主机名三种写法（短名/全名/使用人）**：表格/小图/时间线/车道用短名 `hostShort`（普通主机优先用配置的 `h.short`，未配时按 `id` 或顶栏去括号 `label`；借用机叫「借 X」），告警/标题/悬停用全名 `h.label`，组内服务器用 `fName`（「使用人（id）」）。

<a id="c84"></a>
### 84. 工作台项目名与主机操作波及项目

- **唯一实现（全量）**：`projName`（overview_js/home.js）、`affects`（overview_js/sched.js）
- **口径**：**工作台项目名与主机操作波及项目**：多项目时才显示带配色点的 `projName`（指令对象始终显示）；主机操作影响范围统一由 `affects` 汇总。

<a id="c113"></a>
### 113. 工作台在跑任务预计结束

- **唯一实现（全量）**：`etaOf`（overview_js/home.js）
- **口径**：**工作台在跑任务预计结束**：按「项目看板进度估算 → plan run 条 → worker 队列 `dur` → 清单估时」顺序回退取值。

<a id="c119"></a>
### 119. 时间线绘制、拖拽缩放、空态画布、本人结构强调与图例聚焦

- 项目页 `timeline_model.js` 用 `evMaxWaitDt` 建立等待跨度索引，`waitHitsIn` 按闭区间裁剪。完整覆盖显示实计次数，局部重叠按时长估算并用 ≈ 标注。

- **唯一实现（全量）**：`common.js` 的 `TL_RUN_STROKE` / `TL_SELF_RUN_STROKE` / `TL_BAR_GAP` / `TL_BAR_GAP_X` / `TL_MAX_FUTURE` / `TL_EMPTY_H` / `TL_OV` / `OCC_DAYS_STEPS` / `OCC_MAX_DAYS` / `occApiUrl` / `occStaleAt` / `occStaleNote` / `occStaleLegend` / `occTerminal` / `occStatusToJobStatus` / `occRunDedupKey` / `occDedupeRows` / `occProjectMerge` / `IV_SHORT_SPAN` / `lbNum` / `ubNum` / `buildIvIndex` / `queryIvIndex` / `createTlCache` / `tlVpKey` / `tlEnsureDataCache` / `tlEnsureVpCache` / `tlResetVpCache` / `tlResetCache` / `makeTimelineTask` / `occToTimelineTask` / `asTimelineTask` / `tlTaskRange` / `tlBarsFromClusters` / `tlLodBucket` / `tlLayoutTrack` / `tlBuildRowLayout` / `tlInit` / `tlPresetWindow` / `tlRange` / `tlClampViewRange` / `tlView` / `tlResetView` / `tlFollow` / `tlBindPanZoom` / `tlBind` / `tlEmptyOverlayHtml` / `tlSvg` / `tlTicks` / `tlShow` / `jobBar` / `tlPack` / `tlRowLayout` / `tlOverflow` / `tlMoreBar` / `occCollectSeen` / `occBars` / `tlFrame` / `tlLock` / `tlUnlock` / `tlReq` / `tlTick` / `tlPan` / `tlBuf` / `tlBand` / `tlResize` / `tlBusy` / `tlCover` / `tlAt` / `tlSpan` / `tlFit` / `tlFitRange` / `tlSegHtml` / `afterText`；项目页 `jobToTimelineTask` / `buildRunEtaIndex` / `afterStaleInfo` / `afterStaleTip` / `jobSeenKey` / `TL_OCC_HIST` / `tlLanesOf` / `tlWantsOccHist` / `loadTlOccHist` / `ensureTlOccHist`（page_js/core.js、page_js/timeline_model.js、page_js/timeline_view.js）；总览 `tlFarEnvKey` / `occGetFarView` / `ovRowLayout` / `occIndexByCard` / `occBuildStickyRow` / `occRows` / `isSelfProject` / `isSelfOcc` / `TL_FOCUS` / `tlLegendKey` / `tlLegendOrder` / `tlLegendHtml` / `tlApplyFocus` / `tlHoverFocus` / `tlToggleFocus` / `tlClearFocus` / `tlBindLegend`（overview_js/home.js）；Colab 池时间线 `colabTimelineMode` / `colabTimelineSetMode` / `colabTimelineNearRange` / `colabTimelineDayRange` / `colabTimelineAllRange` / `colabTimelinePresetRange` / `colabTimelineSetView` / `colabTimelineBind` / `colabTimelineSvgHtml`（overview_js/colab.js，复用 `tlFitRange` / `tlSegHtml` / `tlSpan` / `tlClampViewRange` / `tlBindPanZoom` / `tlEmptyOverlayHtml` 与 `TL_WIN` / `TL_FIT` / `TL_EMPTY_H`）
- **口径**：**时间线绘制、拖拽缩放与增量渲染**：项目页与工作台在权限裁剪后分别经 `jobToTimelineTask`（`page_js/core.js`）与 `occToTimelineTask`（`common.js`）转为扁平统一 `TimelineTask`（分离 `actualEnd`/`estimatedEnd`/`plannedStart`/`plannedEnd`、调度依赖 `dependencies` 与资源让位 `after`、逻辑车道 `lane` 与实际主机 `host`、稳定组合 `key` 与 `generatedAt`），时间区间统一走 `tlTaskRange`；两页共用 `common.js` 下沉的区间二分索引（`IV_SHORT_SPAN`/`lbNum`/`ubNum`/`buildIvIndex`/`queryIvIndex`，支持可选 `rangeFn` 与 `keepZero`）与两层缓存原语（`createTlCache`/`tlVpKey`/`tlEnsureDataCache`/`tlEnsureVpCache`/`tlResetVpCache`/`tlResetCache`），统一按真实时间区间走 `tlPack` 稳定分道（支持可选 `{prevTracks, outTracks, keyOf, stickyMax}` 视觉分道粘性：无时间冲突优先保留上一版分道，仅冲突或新增任务分配新道，项目页不因 `par<=1` 跳过分道，上限 10 道）；总览 `occRows`/`occIndexByCard` 按主机数组引用与头尾哨兵缓存 GPU/CPU 分桶索引，`occBuildStickyRow` 同引用 O(1) 短路跳过逐项深比，`occGetFarView` 按数据版本与环境键缓存 `buildFarHorizonRow` 结果，`tlSpan` 以循环扫描替代大数组展开防栈溢出，并统一由 `tlBuildRowLayout` / `tlLayoutTrack` 结合可选 `ivIdx` 二分裁剪与像素桶 LOD 聚合（`tlLodBucket`，仅在单轨细碎条密度过高时将 `< 10px` 连续细碎条按像素桶归并为摘要块并保留宽条不吞入细碎桶，随后统一经 `tlOverflow` 与 `tlBarsFromClusters` 保留重叠宽条与簇的同轨像素碰撞聚合，放大后无缝还原明细）计算行内各子轨的 `{rowKey, height, tracks, bars, byKey}`（共享 `TL_BAR_GAP` / `TL_BAR_GAP_X` 留足描边净空、最小宽度、`showLabel` 门槛、半开区间 `[t0, t1)` 裁剪与 `tlOverflow` 同轨像素碰撞聚合，消除两页手算 `x`/`y`/`width`/`height` 与文字门槛的重复逻辑）。占用条图例状态收集统一走 `occCollectSeen`（`occBars` 与总览虚拟滚动预收集共用，统一处理远景聚合、池预计、状态映射、匿名斜纹、本人标记、估时可信度与 `stale_at` 停滞提示）。两页共用 `occApiUrl`（支持 `scope=all` 透传）按需拉取最长 30 天历史，总览 7 天/30 天阶梯并沿用 `occDedupeRows`，项目页经 `TL_OCC_HIST` 与 `occProjectMerge` 按 `(host, p, root, queue, n, t0)` 终态优先去重并把 `lane=null` 已收起清单归组到只读历史车道（不覆写未来推演与 ETA）；双页在跑块统一经 `occStaleAt`/`occStaleNote`/`jobBar` 右端琥珀停滞标提示最后状态时刻而不缩短条尾。项目页对 `after` 前置运行任务 ETA 晚于排队推演起点的条目仅标「推演待更新」、不本地重排程。支持拖拽缩放布局锁、按帧合并重画（`tlReq`/`tlTick`）、适度过画缓冲（`TL_OV = 0.5`，2× 总画幅）、视口带裁剪（`tlBand`；总览传 `virtual: true` 开启静止态与拖动平移一致的常态化纵向虚拟滚动并回收带外行 DOM）与按块签名增量更新（保留 SVG 根节点），拖拽/滚轮实时跟手；无激活焦点态时 `tlApplyFocus({fromDraw: true})` 零 DOM 扫描；手动拖拽偏移仅存内存，刷新、切页或后台久置 5 分钟回前台自动回到现在（开关抽屉与在线轮询不打断）。任务条视觉形态统一收口于 `common.js::jobBar`、`occBars` 与 `TL_DEFS`：正常已完成为无框纯彩实心块、在跑为进填描边、排队/池预计为浅色实/虚线、带成员归属 `person` 的他人任务经 `personColor`/`otherPersonColor` 按成员稳定色同质绘制、仅占位任务与无归属匿名/外部占用保留 `45°` 中性灰斜纹（`#hatch`/`#hatch-run`）、失败（`failed`）为浅红底 + `135°` 反向红斜纹（`#hatch-bad`）+ 左侧实心红强调边 + 红实线框（宽条前缀 `✕ `）、被终止/停下重排（`stopped`）为浅琥珀底 + `135°` 琥珀斜纹（`#hatchw`）+ 左侧实心琥珀强调边 + 琥珀虚线框（宽条前缀 `⊘ `），交互属性仅挂顶层透明框，与红/橙系正常项目彻底区隔。

<a id="c120"></a>
### 120. 项目页时间线依赖连线

- **唯一实现（全量）**：`depLines`（`depEdges`、`depPts`、`depRoute`、`depViaFast`）、`depChain`、`depOn`、`depHover`、`depAvoid`、`laneMeasure`（page_js/timeline_view.js）
- **口径**：**项目页时间线依赖连线**：`depLines` 与 `depAvoid` 直接消费 `tlBuildRowLayout` 产出的真实子轨道矩形坐标与聚合簇成员映射（独立条保留未横向截短端点 `x0`/`x1`，纵坐标取真实子轨顶底 `[bar.y, bar.y + bar.height]`；被碰撞聚合的任务自动锚定所属聚合簇矩形，同簇内不画自指箭头）。隐藏同子轨顺序与可传递推导的冗余边，同车道跨子轨仍作为关键边绘制并精准指向目标子轨/簇边缘（箭头高 `3px` 贴齐 `TL_BAR_GAP` 缝隙）；悬停或轻点高亮完整上下游链并在全图口径下裁剪绘制，同时自适应避让悬停提示框。

<a id="c121"></a>
### 121. 触屏二次轻点确认

- **唯一实现（全量）**：`tapTwice`（page_js/groups.js、`gsqClick`）
- **口径**：**触屏二次轻点确认**：触屏首次轻点仅显示悬停提示，3 秒内再次轻点同一元素才触发跳转或展开。

<a id="c123"></a>
### 123. 估计字宽截断与条上任务名

- **唯一实现（全量）**：`fit`、`textW`（common.js）；`barName`（page_js/core.js）
- **口径**：**估计字宽截断与条上任务名**：按估计字宽截断（缺省截尾，任务名省略中间保留前缀），时间线条名另去掉自动分组前缀与 `hold_`。

<a id="c124"></a>
### 124. 编辑态防刷与点击空白失焦

- **唯一实现（全量）**：`editing`（`typingEl`）与捕获阶段 click 监听（common.js）；工作台 `selecting`（overview_js/app.js）；项目页 `redraw`（page_js/render.js）
- **口径**：**编辑态防刷与点击空白失焦**：正在拖拽排序、焦点在文本输入控件或近 1 分钟内选着文字时跳过定时重绘；全局捕获阶段 click 监听在点击非输入区域时自动令输入框失焦。

<a id="c125"></a>
### 125. 拖拽排序

- **唯一实现（全量）**：`sortBind`（`SORT`、`sortMove`、`sortEnd`，common.js）
- **口径**：**拖拽排序**：基于 pointer 事件统一支持鼠标与触屏，仅从把手起拖，Esc 或拖出列表取消，计划项排序与总览自定义模块共用。

<a id="c126"></a>
### 126. 前端本地存储封装

- **唯一实现（全量）**：`mkStore(前缀, 存储)`（common.js）
- **口径**：**前端本地存储封装**：`mkStore` 统一做前缀隔离与 JSON 容错读写，异常时按缺省值返回。

<a id="c144"></a>
### 144. 页面断连提示与网络重试状态

- **唯一实现（全量）**：`api`（`NET_WAIT`）、`netText`、`isTransientPollError`、`pollNetReset`、`pollNet`、`offBadge`（common.js）
- **口径**：**页面断连提示与网络重试状态**：所有前端请求经 `api` 封装，服务重启短暂断连不露原始浏览器报错，仅幂等读/采集/探测自动重试，写请求提示手动重试。后台只读快照轮询将网络中断、HTTP 502/504 与带 `shutting_down` 的 503 纳入瞬时重试分类：已有快照时前 2 次静默重试不标红，第 3 次起显示温和重连/更新提示，持续超阈值（约 18s 或退避耗尽）升级原有断连提示；首次无旧数据时保留温和重连加载态并有限退避重试。

<a id="c156"></a>
### 156. 本地盘可视化画法

- **唯一实现（全量）**：`lwBar`、`lwSegs`、`lwVal`、`lwBlock`、`lwHeat`、`lwPath`、`hostLw`（overview_js/storage.js）
- **口径**：**本地盘可视化画法**：总量条区分项目色（labmon 缓存/临时）与斜纹外部目录段，关注档徽章复用共享盘 `heatTag`/`heatNum`。

<a id="c157"></a>
### 157. 共享盘增长关注档

- **唯一实现（全量）**：`diskHeat`、`heatTag`、`heatNum`（`HEAT_HI`、`HEAT_MID`、`burstOf`，overview_js/storage.js）
- **口径**：**共享盘增长关注档**：结合近 24h/7d 较快增速预计占满天数或 `burst:` 告警输出「暴涨 / 在涨」紫色关注档，按人列表、人员卡与本地盘共用。

<a id="c167"></a>
### 167. 固定配色分配、项目主色与无碰撞人员配色

- **唯一实现（全量）**：`config.PALETTE`、`config.PRIMARY_PALETTE_SIZE`、`config.LEGACY_PALETTE_MAP`、`config.migrate_palette_color`、`config.color_lab_distance`、`config.validate_project_color`、`config.is_legacy_gray`、`config.pick_color`、`config.resolve_person_colors`、`config.resolve_project_colors`、`config.effective_project_color`、`config.group_count`、`config.effective_group_color`、`disk._sync_disk_colors`、`disk.sync_colors`、`overview._sync_project_colors`、`users.active_people`、`users._base_people_context`、`users.resolve_all_person_colors`、`users._build_person_colors`；页面 `PRIMARY_PALETTE_SIZE`、`MEMBER_PALETTE`、`buildPersonColorFallback`、`knownPersonColor`、`personColor`、`projectColorDot`（common.js）、`poolSelfColor`、`poolCardColor`（overview_js/sched.js）
- **口径**：**固定配色分配、项目主色与无碰撞人员配色**：前后端同源唯一 24 色感知高对比纯彩调色板（`config.PALETTE` 与 `common.js:MEMBER_PALETTE` 完全一致：前 12 黄金主色两两 CIELAB ΔE ≥ 26.7、前 8 色 ≥ 30.8、前 11 色仅 1 个绿色，第 13–24 扩展区分色浅/深双主题清晰且远离中性灰与警示红，全 24 色两两 ΔE ≥ 23.3，中性灰保留给无归属匿名/外部任务）；`config.migrate_palette_color`、`disk._sync_disk_colors` 与 `disk.sync_colors` 自动将历史旧色板迁入新 24 色并同步落盘杜绝新旧混打；`config.validate_project_color` 校验 `monitor.toml` 顶层可选 `color`（须为 `#RRGGBB` 且 RGB 极差 ≥ 28，拒绝低饱和中性灰）；`users.active_people` 统一汇总当前有在跑/排队/近 7 天占用或有活跃项目的活跃成员，由 `users._base_people_context`、`users.resolve_all_person_colors`、`_build_person_colors` 与 `overview.collect` 共用并经 `priority_people` 传入 `config.resolve_person_colors`——活跃成员优先占据前 12 黄金高对比主色（未冲突既有主色稳定不跳），休眠/历史成员随后占位，24 人以内全组严格 0 碰撞，超 24 人时按 `(active_counts, total_counts, -min_active_lab_dist)` 仅优先复用休眠成员色，避免同屏活跃成员撞色，并在 `/overview.json`、`/api/overview/occ.json`、`/api/pool/<id>/series.json` 与 `/p/<id>/events.json` 严格按当前视图可见白名单人名裁剪下发 `person_colors`（零隐私/名单泄露，管理员与普通用户跨总览/算力池/Colab 池/项目页同人 100% 同色）；`config.resolve_project_colors` 与 `overview._sync_project_colors` 统一协调项目色——手填 `color` 保留并计入已占用色，未手填且归属某成员的首个活跃项目直接继承该成员唯一主色，同一成员第 2 个及以后默认色项目或无主项目自动避开全部人主色与已用项目色（按 `color_lab_distance >= COLOR_NEAR_DE` 避近色）；`config.effective_project_color` / `group_count` / `effective_group_color` 统一求值项目主色与单组继承色；算力池页管理员视角卡槽与显存/CPU/内存水位条统一经 `poolCardColor` 按所属人主色着色；双页顶栏圆点统一走 `projectColorDot`（common.js）；前端全站成员配色统一收口于 `common.js`（`MEMBER_PALETTE` / `buildPersonColorFallback` / `personColor` / `otherPersonColor` / `poolMemColor`），优先消费 `D.person_colors` / `TIMELINE_STORE.person_colors` / `EV.person_colors` / 同源父页 `person_colors` / `D.disk.colors`，离线旧快照自动走同源活跃优先两阶段无碰撞兜底。

<a id="c168"></a>
### 168. 页面渲染、数据注入、PWA 静态清单图标与带哈希静态资源表

- **唯一实现（全量）**：`web_assets.WebAssets.online_shell` / `render_offline` / `render_login`（`_inline_template`、`_inline_js`、`_i18n_script`、`web_assets._login_common_js`）、`web_assets.WebAssets.static_assets`（`_build_static_assets`、`web_assets._light_minify`、`web_assets._V2_ISLAND_MODULES`、`web_assets._V2_OVERVIEW_ISLANDS`、`web_assets._V2_PAGE_ISLANDS`）、`web_assets.pwa_manifest`、`web_assets.pwa_icon_png`、`serve._OfflineHTML`、`web_assets.WebAssets.write_page`、`labmon/web_boot.js`（`loadOverviewBootstrap`、`loadProjectBootstrap`、`labmonToLogin`、`readOfflineBootstrapData`）、`web/src/api/client.ts`（`createApiClient`）、`web/src/entries/v2-{runtime,log,people,disk,overview,project,ops}.ts`（`window.__LABMON_V2__`）
- **口径**：`collect` 保留调用入口。`tools/gen_web_meta.py` 从 `caps.feature_meta()`、`records.REPORT_TRIAGE` 与 `REPORT_PENDING_LABEL`、`push.all_cats_meta()`、`worker.pure.wait_states_meta()` 生成 `web_meta.generated.js`。两页均在 `common.js` 前加载，文件内容计入 UI 版本。模板按 `/*__CSS__*/` 与 `/*__JS:<路径>__*/` 装配（HTTP 按模块和语言独立轻压缩、哈希并缓存 gzip 9）：在线总览（`/`、`/index.html`）与项目页（`/p/<id>/`）均仅下发按语言共享的轻壳，不再内联 `DATA`/`ME`，通过 `<link rel="preload">` 与 `window.__LABMON_BOOT_SCRIPTS__` / `__LABMON_BOOT_LANG__`（项目页另设 `__LABMON_BOOT_MODE__ = "project"`）交由 `web_boot.js` 并发拉取身份与首屏快照（总览拉 `api/me` + `overview.json` 并校验 `admin` 与 `access` 一致；项目页拉 `../../api/me` + `snapshot.json?lite=1` 并客户端设置标题与处理 401/403/404/503），按需补载目标语言词典后按序执行启动脚本；预构建 Vue 3 岛（`web/` 经 Vite 构建至 `labmon/web_dist/*.js` 单文件 IIFE、零 `.map`，由 `web_assets.py` 跳过 `_light_minify` 直接按原始字节算 12 位 sha256 哈希与 gzip 9 并计入 UI 版本，离线单文件与登录页不内联）按页分流经 `window.__LABMON_LAZY_MODULES__` 懒加载（总览带 10 个重模块与 `_V2_OVERVIEW_ISLANDS`，含 `v2-ops` 接管 `#/hosts`、`#/host/<id>`、`#/pool`、`#/me`，以及 `v2-colab` 接管 `#/colab`，分别由 `overview_js/{fleet,storage,sched,account,colab}.js` 抽单一纯 view-model 供 Vue 岛与离线薄包装共用；项目页仅带 `v2-runtime` + `v2-project` 并在 `switchPageFrame` 热切时复用挂载实例、`destroyPageFrame` 卸载；项目页 `page_js/{charts,kpi,groups,resources,jobs}.js` 抽取单一纯 view-model 供 `web/src/pages/project/*`（含原生资源卡 `ProjectResourcesCard.vue` 与复用共享 `FilterMenu.vue` 的任务明细 `ProjectJobsSlot.vue`）与离线单文件薄包装共用）。503 等待页不含账号信息，仅留静态提示与 5 秒自动刷新。两页离线单文件全量内联原文与双语词典，统一改用不可执行的 `#labmon-offline-data`（`ME = null`，零网络请求），注入时 `<` 转义为 `\u003c`；匿名登录页走专用 `render_login`。`web/src/api/client.ts` 与 `web/` 源码不进入 wheel 运行依赖或 worker zipapp（生产零 Node 依赖，由 `tests/test_web_dist_ratchet.py` 与 CI `web-gates` 守门防漂移）。看板由 `serve._OfflineHTML` 串行导出，项目沿用 `collect.project_revisions` 生成的 `content_rev` 与 `collect.ui_version()` 判重，周期见[工作台](../workbench.md)。`labmon/types/*.d.ts` 仅作类型声明与检查，不参与渲染与版本指纹计算。

<a id="c169"></a>
### 169. 页面租期文字与剩余时间格式化

- **唯一实现（全量）**：`leaseLeft`、`leaseSoon`、`leaseRem`、`leaseText`、`leaseHtml`（common.js，与第 214 条 `expiryOf`/`expiryHtml` 共用）
- **口径**：**页面租期文字与剩余时间格式化**：按页面当前时间统一算剩余秒数、24h 临期/已过状态与配色文本，与第 214 条 `expiryOf`/`expiryHtml` 共用。

<a id="c170"></a>
### 170. 悬停提示与双页 KPI 明细抽屉

- **唯一实现（全量）**：`TIP` / `placeTip` / `viewBand` / `showTip` / `pinTip` / `flashTip` / `hideTip` / `tipCheck` / `tipBind`（common.js）；项目页 `KPI_MAP` / `kpiOvHtml` / `openKpi` / `closeKpi` / `placeKpiModal` / `renderKpiModal`（page_js/kpi.js）；总览双视角 KPI 与抽屉 `poolComputeAvailability` / `homeKpiAlertData` / `isSelfLeaseHost` / `homeKpiData` / `createHomeKpiMemo` / `homeKpiValidIds` / `canOpenKpiDrawer` / `homeKpiBuildCards` / `homeKpiCards` / `homeKpiDrawer`（overview_js/home.js）与路由 `DH.kpi` / `dStackPrune`（`#/kpi/<id>`，overview_js/fleet.js）
- **口径**：**悬停提示与双页 KPI 明细抽屉**：悬停框支持纵向滚动；触屏轻点 `[data-tip]` 切为固定可滚动/可复制模式（`#tip.pin`），点外或 Esc 关闭。项目页顶部 7 张 KPI 卡片点击打开结构化详情抽屉 `#kpi-modal`（宽屏右侧、窄屏底部），静态统计口径收进标题栏 `?` 按钮（`.kpop-help`，悬停或点击钉住 `#tip`，关闭抽屉同步收起），顶部以统一紧凑视觉概览组件 `kpiOvHtml`（`.kpop-ov`）呈现指标格、徽章与放大趋势图/占比条，锁定背景并管理焦点循环；总览顶部 KPI 按管理员/普通用户双视角由 `homeKpiData` 单源生成 3–4 张卡片，普通用户算力池模式下由 `poolComputeAvailability` 纯聚合消费后端 `labmon/pool.py` 唯一权威投影字段（最快预计空卡 `next_free_ts` 来自 `pool._pool_next_free_ts`、在跑可拼卡张数与最高剩显存 `shareable_cards`/`shareable_max_free_mb` 来自 `pool._pool_card_free_stats` 复用 `_host_sched_free_cards` 含可控保活回收、全池推演清队参考 `drain_ts`/`drain_prep` 来自 `pool._pool_drain_stats` 含他人未认领共享清单推演，均在第 53 条登记），统一经 `DH.kpi`（`#/kpi/<id>`）复用全站唯一抽屉展示明细并支持 `DSTACK` 返回与底部定位/跳转。

<a id="c171"></a>
### 171. 工作台导航、统一主机页与手机可编辑底栏

- **唯一实现（全量）**：`isAdminView`（common.js）；`canUseFullScope` / `viewScope` / `withScope` / `viewScopeSegHtml` / `ownProjects` / `otherProjItem` / `navModel` / `addHostItem` / `canAddHost` / `tabbarDefaults` / `tabbarCatalog` / `tabbarSlots` / `tabbarEditAct` / `projPop`（overview_js/core.js）；`otherProjsDrawer`（overview_js/project.js）；`hostsPage` / `hostsTabs` / `resourceTabs` / `hasScmTab` / `hostsAllTab` / `hostsScmTab` / `hostsCustomTab` / `diskPage` / `peoplePage` / `summaryStripFromModel` / `hostsEmptyStateFromModel` / `standaloneHosts` / `standaloneMetaNeed` / `standaloneFeedback` / `hostDrawer`（overview_js/fleet.js）；`colabPageModel` / `colabPageTab` / `colabPage` / `colabNavAlerts` / `colabPoolCardModel` / `colabPoolCardFromModel` / `colabHistPanel` / `colabEditDrawer` / `colabGrabDrawer` / `logTailDrawer`（overview_js/colab.js）
- **口径**：**工作台导航、统一主机页与手机可编辑底栏**：导航结构唯一定义于 `navModel`（宽屏核心区：总览 / 主机 / 算力池 / Colab / 共享盘；管理区：人员与账号 / 记录；侧栏「项目」只列本人与无主项目，管理员在「已归档」旁附独立入口「他人项目 (M)」打开 `#/other-projects` 只读排障抽屉；手机底栏按角色默认——管理员 4 格总览/项目/主机/算力池，普通用户 3 格总览/项目/算力池，无池回退主机，并支持 1–4 格自定义与「更多」顶部快捷格去重，窄屏常用导航亦纳入 Colab），`#/hosts` 统一承接全部、平台服务器、独立主机三个选项卡，旧路由 `#/hosts/colab` 自动重定向到 `#/colab`。管理员在 `#/hosts`、`#/pool`、`#/colab` 页头可经紧凑 `.seg` 开关切至 `scope=all` 只读排障。

<a id="c172"></a>
### 172. 前端路由、历史记录与抽屉底页叠加

- **唯一实现（全量）**：`nav` / `route` / `parsePage` / `parseDrw` / `pageHref` / `baseRoute` / `BG` / `closeDrw`（overview_js/core.js）、`canOpenDrawer` / `drawer`（overview_js/app.js）、`srvMoved`（overview_js/fleet.js）
- **口径**：**前端路由、历史记录与抽屉底页叠加**：链接、行点击与抽屉切换统一经 `nav`（抽屉就地叠加当前底页、直达无底页回退默认底页、前进/后退由 `history.state.bg` 还原；换人后抽屉跟随 `srvMoved` 直接 `replaceState` 防重入）。

<a id="c192"></a>
### 192. 项目页多主机/多卡调色板、摘要包络图与历史预索引

- **唯一实现（全量）**：`CC`、`HIST_MAP`（`rebuildHist`、`HIST`）、`summaryChart`、`clipTipLines`（`TIP_SORT_N`、`TIP_MAX_N`）（page_js/core.js、page_js/charts.js）
- **口径**：**项目页多主机/多卡调色板、摘要包络图与历史预索引**：项目页 `HIST_MAP` 预索引各主机历史曲线减少重绘遍历，`summaryChart` 复用 `chart` 的包络带绘多卡摘要，`clipTipLines` 按 `TIP_SORT_N`/`TIP_MAX_N` 收敛多机悬停提示防撑爆视口。

<a id="c195"></a>
### 195. 全站分段进度条与主机页实测/记账竖标分离

- **唯一实现（全量）**：`segBar`（common.js）；工作台 `seg`（overview_js/home.js）、`gpuSegs` / `memSegs` / `resCard` / `sharedBar` / `lwBar` / `diskBar` / `diskBarSelf` / `workDiskBar`（overview_js/storage.js）、`fbar`（overview_js/fleet.js）、`tallyBar`（overview_js/project.js）、`shareBar` / `personBar`（overview_js/sched.js）、项目页 `.meter`（page.css）
- **口径**：**全站分段进度条与主机页实测/记账竖标分离**：全站 `.bar`/`.meter` 统一经 `common.js:segBar` 渲染（过滤空段、内层定宽防总宽漂移、内阴影分隔）；主机页 GPU/内存/CPU 分段条仅画实测占用，记账预留超实测时以 `<b class="acct-mark">` 竖标标在放行口径位置（内存为 `anon + sum(resv)` 不叠页缓存）。

<a id="c196"></a>
### 196. GPU 竖柱阵列（组内页）与全站唯一主机卡片

- **唯一实现（全量）**：`gpuTiles`（common.js，供 `fleetGpuTiles` overview_js/fleet.js 唯一调用）；唯一主机卡 `hostCard` + `hostGpuBlock`（overview_js/home.js）
- **口径**：**GPU 竖柱阵列（组内页）与全站唯一主机卡片**：组内页 GPU 竖柱唯一走 `common.js:gpuTiles`（按卡数三档自适应柱宽）。总览首屏按 7 模块（`HOME_MOD_IDS`）经 `homeModAllowed` 解耦角色许可与数据可用性、按端形态 × 角色提供差异化默认顺序与显隐（`defaultHomePrefs`），并支持轻量分端自定义（`homePrefs:<role>:<name>:<d|m>`，任务时间线/列表与主机紧凑/卡片直接内嵌模块行、拖拽跨断点防护）与跨端关注置顶（`homePins`），安全告警框永远置顶不可隐藏；在线 `#/` 首屏后由空闲预热首优先加载 `v2-overview`（`web/src/pages/overview/`）无感接管总览页壳、告警区、KPI 概览卡、看板服务健康卡、项目与调度卡、主机概况与池水位条、记录卡、新手引导/清单卡与时间线控制栏（单一视图模型：`homeAlertsModel`/`homeKpiViewModel`/`homeSvcCardModel`/`homePoolStripModel`/`homeProjectsCardModel`/`homeHostsCardModel`/`homeOnboardModel`/`homeChecklistModel`/`homeRecCardModel`/`recCardModel`/`recCardFromModel`/`tlCtlViewModel`/`tasksCardParts`，时间线画布经 `[data-own]` 桥接 `drawTimeline()`，离线单文件复用同源模型渲染）；主机墙默认高密度紧凑条 `hostCompactRow` 并支持一键切卡片复用唯一 `hostCard`；触屏 `:hover` 统一收进 `@media (hover: hover) and (pointer: fine)`。

<a id="c200"></a>
### 200. 看板内嵌两层使用说明、按需图文展开与抽屉返回栈

- **唯一实现（全量）**：气泡引擎 `HTIP` / `helpTipConfig` / `helpTip` / `helpTipToggle` / `helpTipPlace` / `helpTipClose` / `helpTipBind`（common.js）；抽屉与按需图文展开 `overview_js/help.js`（`HELP_TIPS`、`HELP_SECTIONS`、`HELP_DEEP_SPECS`、`helpIsAdmin`、`helpVisibleSections`、`helpDefaultSection`、`helpDeepBlock`、`helpIntroFetch`、`helpDeepLoad`、`helpDrawerSync`、`helpDrawer`）、项目页 `PAGE_HELP_TIPS`（page_js/core.js）；返回栈 `DSTACK`（overview_js/core.js）+ `dBackLabel` / `dBack` / `dHead`（overview_js/fleet.js）；路由 `GET /intro.html`（`serve._intro_html_packed`）；CI 校验 `tests/test_pages.py`
- **口径**：**看板内嵌两层使用说明、按需图文展开与抽屉返回栈**：全站问号微提示由 `common.js` 唯一气泡引擎 `helpTip` 渲染（工作台取 `overview_js/help.js:HELP_TIPS`，章节、气泡与 `HELP_DEEP_SPECS` 标签按当前语言读取 `locales/<语言>/help.json`，项目页取 `page_js/core.js:PAGE_HELP_TIPS`），CI 强校验零死 key/零孤儿 key 与路由有效。帮助抽屉按角色裁剪章节，支持原地经 Shadow DOM 懒加载 `GET /intro.html`（须登录）展开对应图文块，按 `#intro-i18n` 同步语言并跟随深浅色主题；跨抽屉跳转统一维护返回栈 `DSTACK` 并保留表单草稿。

<a id="c201"></a>
### 201. 前端版本指纹与长驻页面安全自动刷新

- **唯一实现（全量）**：`config.UI_VERSION_HEADER`、`web_assets.WebAssets.asset_snapshot` / `_source_sig` / `asset_sig` / `_compute_ui_version` / `ui_version` / `_asset_bundle`、`serve.Handler._send` / `_is_ui_bust`；前端 `UI_VER` / `UI_STO` / `UI_WRITES` / `uiReloadCleanUrl` / `uiReloadBusy` / `uiReloadBar` / `uiReloadGo` / `uiReloadDo` / `uiReloadTry` / `uiVerSeen` / `checkUiVersion` / `uiProbeVersion`（common.js）
- **口径**：**前端版本指纹与长驻页面安全自动刷新**：`web_assets.WebAssets.asset_snapshot` 统一发布源文件签名、12 位内容指纹、静态资源、HTTP 壳与内联模板。2 秒内无锁复用，到期由首个访问者检查，变更时重建并复核签名，其余请求沿用旧快照。首屏缓存键、HTML 和响应头共用一次取到的快照。`serve.Handler._send` 对所有已鉴权响应（含 304）附带 `X-Labmon-UI-Version`，带 `_ui` 参数的 HTML 壳强制 200 + `no-store`。前端 `common.js` 检测到版本变化后仅在非编辑态、无待提交防抖写入与无在途写请求时安全重载，利用 `sessionStorage` 防刷新死循环并在 `pageshow` bfcache 恢复时主动探测。

<a id="c204"></a>
### 204. 页面局部 DOM 差异更新与记录按天对齐

- **唯一实现（全量）**：`morphHtml`（`morphKids`、`morphNode`、`mKey`，common.js）；项目页 `patchSections` / `patchJobTables`（page_js/render.js、page_js/jobs.js）；工作台 `render` / `drawer`（overview_js/app.js）；记录展示原语 `logPending` / `logHref` / `rowKey` / `hostsOf` / `recGroup` / `recName` / `recText` / `recDest` / `splitNotifyDetail`（overview_js/core.js，总览片段与 Vue 记录页经桥接共用）；记录页 Vue 3 岛（`web/src/pages/records/RecordsPage.vue`、`web/src/components/FilterMenu.vue`、`V2_ACTIVE`）
- **口径**：**页面局部 DOM 差异更新与记录按天对齐**：同一路由/抽屉内刷新经 `common.js:morphHtml` 按 `id`/`data-mk` 就地更新差异节点并保留表单状态与 `data-own` 区域；记录页列表由 `logSync` 按天签名比对跳过未变日期；项目页 `patchSections`/`patchJobTables` 分区与按车道细粒度更新。

<a id="c205"></a>
### 205. 总览任务卡行数折叠上限与必显行置顶

- **唯一实现（全量）**：`tkFold`、`tkMore`、`TK_WAIT`、`TK_RUN`、`tkPinW`、`tkPinJ`（overview_js/home.js）、`data-tkopen`（overview_js/app.js）
- **口径**：**总览任务卡行数折叠上限与必显行置顶**：多机总览的等待表每机默认列前 `TK_WAIT`（3）条、在跑表列前 `TK_RUN`（30）条，需关注行（缺本地文件、依赖失败、CPU 阻塞、展开中、独占被打扰、超时）始终置顶不被折起；单机主机页不折叠。

<a id="c207"></a>
### 207. 新用户上手引导、未接本机轻提示、统一 AI 提示词生成、点击复制目标 ID 与「连服务器 SSH」开关

- **唯一实现（全量）**：`ONBOARD` / `onboardList`（overview_js/help.js）；`users.is_lab_ssh_host` / `accessible_ssh_hosts` / `set_ssh_setup`（`POST /api/users/ssh-setup`）；`copyIdCode`（common.js，共有池/共享主机/Colab 池卡头与可用算力抽屉统一点击复制目标 ID）；前端 `AI_QA_TOOL_HINT` / `AI_HOST_GROUPS` / `AI_SERVER_TYPES` / `AI_HOST_SCENES` / `aiOnboardPrompt`（含 `setup`/`host`/`project`/`colab`/`colab_member`/`colab_drive_setup`，支持 `drive-setup` 与 `pools --json` 自动发现） / `computeHostHwSummary` / `aiPromptBox` / `newProjectDrawer` / `parseSshTarget` / `mySshHosts` / `manualSshSetupText` / `guideBoardUrls` / `guideAccessSummary` / `setupGuideText` / `accShow` / `accountSections` / `onboardPop` / `clientSec` / `extHostDrawer`（overview_js/account.js）、`colabPoolRequiresDriveSync` / `colabPoolDriveMeta` / `COLAB_POOL_DEFAULTS` / `colabProviderEverConnected` / `colabPoolIsUsable` / `colabIsUnactivatedShell` / `colabPoolHasActivity` / `colabMemberHasActivity` / `colabOwnerOnboardPrompt` / `colabMemberOnboardPrompt` / `colabOwnerDrivePrompt` / `colabCliHintLine` / `colabOwnerManualFold` / `colabDriveManualSteps` / `colabDriveManualFold` / `colabRenderSteps` / `colabInlineGoogleEmail` / `colabGuideEmailInput` / `colabGuideEmailSave` / `colabOwnerSteps` / `colabEmptyGuide` / `colabMultiPoolGhostCard` / `colabOwnerChecklistSec` / `colabMemberChecklistSec`（overview_js/colab.js）、`canNewProject` / `newProjItem`（overview_js/core.js）、`homeOnboardState` / `homeOnboardCard` / `homeChecklistState` / `homeChecklistCard` / `hasOwnPersonalHost` / `personalHostPrompt` / `personalHostHintDismissed` / `dismissPersonalHostHint` / `personalHostHintBanner` / `home`（overview_js/home.js）
- **口径**：**新用户上手引导、未接本机轻提示、统一 AI 提示词生成、点击复制目标 ID 与「连服务器 SSH」开关**：新用户上手三要素由 `ONBOARD` 通过 `onboardText` 与 `onboardAiItems` 动态读取（明确口令/设置码/令牌/私钥内容绝不贴给 AI）；全站引导提示词统一由 `aiOnboardPrompt`（`setup`/`host`/`project`/`colab`/`colab_member`/`colab_drive_setup`，其中 Colab 三段按 `cliReady` 瘦身并指向 `colab.md`）与外壳 `aiPromptBox` 生成；CLI 登录态统一经 `common.js` 的 `activeCliTokens` / `hasActiveCliToken` 判定（供首页 `homeChecklistState` 与 Colab `colabCliHintLine` 及三段提示词共用）。共有池、共享主机、Colab 池卡头与总览可用算力抽屉统一使用 `common.js` 的 `copyIdCode` 渲染可点击复制的目标 ID（复用全局 `[data-copy]` 与 `copyText`；主机硬件摘要仍由 `computeHostHwSummary` 唯一生成）。名下尚无任何个人独立主机（复用 `isOwnStandalone`）的写权限普通用户在非新手引导态总览与非空主机页由 `personalHostHintBanner` 展示一条克制可关闭的接入本机轻提示（复用 `personalHostPrompt` 即 `kind: "host", scene: "personal"` 提示词与 `.push-rec-bar` 样式，点「暂不提醒」按账号持久化于 `ST` 并带内存兜底，接入个人本机后自动永久消失）；总览展示「新手上手清单」（含可选第 4 行接入自有主机，进度仍按 3 项必填计算）或「开始使用」大卡时不再重复叠加该横条，4 步大卡步骤 1 已分配算力时也露出次按钮「接入主机」。主机、算力池与 Colab 池共用 `resourceTabs`。`colabPageModel` 排除未激活个人池，按 `is_owner` 区分「我的池」和「共享池」，供顶栏计数和列表共用。`colabMultiPoolGhostCard` 统一展示接入步骤或邀请说明。`#/colab` 按双角色分流：池主未连入本机供给端时展示「接入自己的 Colab（复制给 AI 自动接入）」引导与手动命令折叠（`colabOwnerOnboardPrompt` → `kind: "colab"`，Drive 共享与全自动三段同步统一走纯 Python `labmon colab drive-login` + `labmon colab drive-setup` 一步到位，在线后自动收起，编辑抽屉「本机供给端」始终保留）；共享池非池主成员仅获得「复制给 AI 使用此池」入口与详情抽屉引导（`colabMemberOnboardPrompt` → `kind: "colab_member"`，引导 `labmon colab pools --json` 自动发现邀请与个人共享目录 `my_drive.folder_id`，首次推拉跑一次 `labmon colab drive-login`，明确无需安装 `google-colab-cli` 或启动本机供给端，绝不泄露池主令牌或供给端安装步骤）。是否附带「连服务器 SSH」配置步骤由管理员账号级 `ssh_setup` 开关唯一控制（`/api/me` 仅在开启时下发权限过滤后的实验室 `ssh_hosts`，严格排除私有机/借用机/Agent/临时机），前端 `mySshHosts` 自动取首选入口不再提供下拉选择；`kind === "host"` 提示词统一引导检查并验证 AMD GPU 的 `amd-smi`（按实际平台能力核验）；卡型简写与异常短码归并统一收口于 `common.js`（`gpuShortName`、`gpuModelShortGb`、`gpuErrorText`、`hostGpuDiag`）；接入主机抽屉默认 AI 优先、手动表单折叠，新建项目仅提供提示词抽屉不新增网页直建后端接口。详见[新手上手文档](../onboarding.md)与[英文版](../onboarding.en.md)。

<a id="c208"></a>
### 208. 工作台滚动容器、抽屉纯纵向定位与窄屏项目页 iframe 自适应高度

- **唯一实现（全量）**：`pageScroller`、`scrollDrawerTo`（overview_js/core.js）、`frameFit`（overview_js/app.js）
- **口径**：**工作台滚动容器、抽屉纯纵向定位与窄屏项目页 iframe 自适应高度**：宽屏滚动 `#main`、窄屏滚动窗口，读写滚动位置统一经 `pageScroller`；抽屉内定位统一经 `scrollDrawerTo` 仅调 `.db.scrollTop`（禁用 `scrollIntoView` 防滑入动画期间横向跳动）；窄屏项目页 iframe 由 `frameFit` 跟随内容自适应高度消除双层滚动，可见竖向视口统一经 `viewBand` 计算，`tlResize` 仅响应宽度变化。

<a id="c214"></a>
### 214. 前端主机展示原语、唯一主机卡与统一主机抽屉

- **唯一实现（全量）**：`common.js`（`isEphemeralHost`、`isLocalDiskHost`、`isAgentHost`、`isMemberHost`、`hostTagList`、`_borrowTagSpec`、`hostTags`、`hostCpuDisplay`、`HOST_STATE_WORDS`、`hostState`、`hostStateBadge`、`expiryOf`、`expiryHtml`、`expiryLine`、`expiryLegend`、`diskLine`）；`hostCard` / `hostGpuBlock`（overview_js/home.js）；`hostDrawer`（overview_js/fleet.js）；`csEphemerals`（overview_js/project.js）
- **口径**：**前端主机展示原语、唯一主机卡与统一主机抽屉**：主机展示原语统一收口于 `common.js`（`hostTags` 承接服务端标签与全部借用警示徽标、`hostState`/`hostStateBadge` 统一全站 5 状态词、`expiryOf`/`expiryLine` 统一到期显示与时间线唯一到期线、`diskLine` 统一盘摘要）。全站共用唯一主机卡 `hostCard`（点击区 `.hc-main` 与操作区 `.hc-acts` 物理分离，危险操作入 `.hc-danger` 经 `popConfirm` 确认），默认点击主机入口就地打开增强版右侧抽屉 `hostDrawer`（支持 `DSTACK` 返回与上下台切换）；完整单机页与项目页顶栏统一用可点击面包屑 `crumbHtml`。

<a id="c215"></a>
### 215. 全站统一存储展示组件（多存储域工作台与 Google Drive 两区共用）

- **唯一实现（全量）**：在线页壳 `web/src/pages/disk/`（`DiskPage.vue`、`DiskWideTable.vue`，共享 `web/src/utils/scrollActiveTab.ts` 与 `FilterMenu.vue`）；`overview_js/storage.js`（`storageBar`、`storageTrendSvg`、`storageOverviewCard`、`diskTabsModel`、`diskPublicSection`、`squarifyTreemap`、`diskWorkspaceParts`、`diskWorkspaceSection`、`diskWideTableModel`、`diskDrawer`、`driveDirRowsHtml`、`driveOwnerCard`、`driveSharedCard`、`driveTab`、`colabDriveResRow`、`colabDriveDrawer`）
- **口径**：**全站统一存储展示组件（存储工作台与 Colab Drive 共用）**：在线存储页由预构建 Vue 3 岛 `v2-disk` 挂载 `DiskPage.vue`（顶栏选项卡 `<Teleport>`、多存储域 `.seg`/超 5 项复用 `FilterMenu.vue`、可排序宽表 `DiskWideTable.vue`），共享运行期 `v2-runtime`（Vue 3 runtime + `FilterMenu.vue`）；公共资源分区、SpaceSniffer 嵌套矩形图、独立存储抽屉（`diskDrawer`，路由 `#/disk-drw/...`）与 Colab Drive 存储块及侧滑抽屉（`driveOwnerCard`、`driveSharedCard`、`colabDriveDrawer`）仍复用 `overview_js/storage.js` 唯一实现（`diskWideTableModel` 为宽表唯一排序与热力投影），成员概览页 `#/people` 由 `v2-people`（`web/src/pages/people/`）渲染，`#/hosts`、`#/host/<id>`、`#/pool`、`#/me` 页壳由 `v2-ops`（`web/src/pages/ops/`，`HostsPage.vue`、`SummaryStrip.vue`、`HostsEmptyState.vue`、`HostDetailPage.vue`、`PoolPage.vue`、`PoolSwitcher.vue`、`PoolUserSummaryGrid.vue`、`PoolCandBar.vue`、`MePage.vue`）渲染，`#/colab` 页壳由 `v2-colab`（`web/src/pages/colab/`，`ColabPage.vue`、`ColabSwitcher.vue`、`ColabPoolCard.vue`）渲染并严格消费后端 `actions` / `viewer_role` / `attention` 单一真源（重型运维/Colab 抽屉经全局 `#drwp` 与 `MorphHtml` 复用唯一实现）。Drive 额度取自账号配额，目录只扫白名单；从 Colab 池左栏 `Drive` 行 `明细 →` 打开 `#/colab/drive/<pool_id>` 独立侧滑抽屉（右上角保留「前往存储页 →」次入口）。

<a id="c224"></a>
### 224. 前端轻量自绘单选筛选菜单（无原生 `<select>`、无图标叠加、超 8 项自动搜索）

- **唯一实现（全量）**：旧壳 `common.js`（`filterMenuDomId`、`filterMenuQuery`、`filterMenu`、`filterMenuSearch`、`filterMenuKey`、`visualViewBand`、`placePopVert`、`filterMenuPlace`、`filterMenuViewportBind`、`filterMenuFocusOpen`）；Vue 3 岛共享 `web/src/components/FilterMenu.vue`（经 `v2-runtime` 全局 `__LABMON_V2_SHARED__` 供 `v2-log`、`v2-disk`、`v2-overview` 等岛共用）
- **口径**：**前端轻量自绘单选筛选菜单（无原生 `<select>`、无图标叠加、超 8 项自动搜索）**：工作台记录页（分类、服务器、成员及推送子维度）、项目页（>5 台时间线主机、>5 项任务明细计划项）、共享盘目录归属（`storage.js`）以及动态项超 4 个的公告可见范围（`announce.js`）与共享主机共有池/独立主机选择器（`account.js`）共用 `common.js:filterMenu` 渲染单层可点击选项浮层（带 `aria-haspopup="listbox"`、`aria-expanded`、`role="listbox"`/`role="option"`、`aria-selected`），选项超 8 项自动在浮层顶部附即时搜索框由 `filterMenuSearch` 就地过滤、键盘上下/Home/End/Enter/Esc 由 `filterMenuKey` 统一处理、定位统一走 `visualViewBand` + `filterMenuPlace` + `filterMenuViewportBind` 同时兼容软键盘 `visualViewport` 缩小与窄屏高 iframe 父滚动，彻底消除二级筛选下拉与 macOS/Safari 原生 `<select>` 忽略左内边距导致的图标叠加问题。

<a id="c235"></a>
### 235. 全站唯一共用可拖动时间轴组件（`single` 单端点非线性调节 + `points` 多节点）与统一抢卡巡检间隔

- **唯一实现（全量）**：`common.js`（`axisFmtSec`、`GRAB_INTERVAL_MIN_S`/`MAX_S`/`STOPS`/`TICKS`、`grabIntervalSnapSec`、`grabIntervalStepSec`、`grabIntervalNormSec`、`grabIntervalParseSec`、`axisScaleToPct`、`axisPctToScale`、`axisStepVal`、`renderAxisSlider`、`renderGrabIntervalAxis`、`syncAxisSingle`、`bindAxisSlider`），公共样式 `overview.css`（`.ax-ctl` / `.ax-*`）；接入 `overview_js/colab.js`（`colabGrabDrawer`）、`overview_js/fleetgrab.js`（`grabSettingsHtml`/`grabEditFormHtml`）与 `overview_js/project.js`（`cfMarkers`/`cfMarkerSpan`/`cfMarkerSyncRowDom`）
- **口径**：**全站唯一共用可拖动时间轴组件（`single` 单端点非线性调节 + `points` 多节点）与统一抢卡巡检间隔**。`fleetgrab.js:grabFollowClock` 统一 SCM 与 Colab 倒计时到期后的有限退避补读，仅刷新看板本地状态。两端合并在途刷新需求，抢卡详情和到期概览补读共用 `grabReadDeadline`，15 秒后中止请求，计时覆盖响应体读取。零外部依赖，基于原生 Pointer Events（`setPointerCapture` + `touch-action: none`）与 WAI-ARIA `role="slider"` 键盘无障碍，经 `common.js` `renderAxisSlider`/`bindAxisSlider` 统一渲染与委托交互，拖拽期间接入 `editing()` 防定时刷新冲毁 DOM，仅原地更新手柄、高亮段及关联读数/输入框，松手再提交。`single` 模式经 `renderGrabIntervalAxis` 以分段等距刻度（`15秒 · 30秒 · 1分 · 5分 · 15分 · 60分`，`axisScaleToPct`/`axisPctToScale` 严格互逆）统一服务 Colab 池与 SCM 目标池自动抢卡固定间隔设置（后端统一收口于 `fleetgrab.py` `MIN_INTERVAL_S=15`、`MAX_INTERVAL_S=3600`、`normalize_grab_settings`/`validate_grab_settings`/`next_check_at`：Colab 默认 30 秒 / 无限守候，SCM 默认 60 秒 / 48 小时，取消常规巡检随机抖动，历史落盘 `min_s`/`min_min` 仅保留只读兼容）；`points` 模式直接升级项目配置 `project.js:cfMarkers` 里程碑时间轴，拖拽期间锁定当前轴范围防漂移、按天吸附保留原有 `HH:MM` 并实时联动下方明细行，有写权限时支持点击轨道空白处新增里程碑。

<a id="c236"></a>
### 236. 全站唯一 4 档浅深主题控制器、首屏防闪白与切换浮层

- **唯一实现（全量）**：`common.js`（`THEME_STORAGE_KEY`、`THEME_MODES`、`THEME_ICONS`、`themeDefaultMode`、`themeNormHour`、`themeScheduleDark`、`themeRead`、`themeResolve`、`themeApply`、`themeSave`、`themeSync`、`themeSyncFrame`、`themeEffective`、`themeToggleBtn`、`themeSchedHtml`、`themePopHtml`、`themePopPatch`、`themeSyncBtns`、`themeSyncUi`、`themePopOpen`、`themePopClose`、`themePopToggle`、`themePopPlace`、`themeInit`），首屏防闪白内联 `<script id="theme-init">`（`overview.html`、`page.html`、`login.html`、`docs/intro.html`），样式驱动 `:root[data-theme="dark"]` + 无 JS 降级（`overview.css`、`page.css`、`login.html`）；接入 `overview_js/core.js`（`side`/`morePanel`）、`page_js/charts.js`（顶栏）与 `overview_js/help.js`（`helpCurrentTheme`/`helpSyncDeepThemes`）
- **口径**：**全站唯一 4 档浅深主题控制器、首屏防闪白与切换浮层**。支持 `system`（跟随系统）、`schedule`（昼夜定时，默认 `19:00–07:00` 深色，支持用户自定义 0–23 起止小时与跨午夜/非跨午夜区间）、`light`（浅色）、`dark`（深色）4 档，零第三方依赖、不请求地理位置权限。未显式保存时按平台开箱默认：macOS/iOS/Android 默认 `system`，Windows/Linux 及其他桌面默认 `schedule`（浮层标注「默认」）。持久化于 `localStorage["labmon_theme"]`（容错解析），监听 `prefers-color-scheme`、`storage`（多标签页同步）、`visibilitychange` 及 `schedule` 模式下 60 秒轻量复检；统一写 `document.documentElement.dataset.theme`、`colorScheme`、根底色与 `<meta name="theme-color">`，联动 `help.js` 内嵌 Shadow DOM 及同源项目页 iframe。项目帧新建或重载由 `app.js:frameBindLoad` 遮挡至同步主题、量高完成。工作台、项目、登录与独立介绍页均置同款 `<script id="theme-init">` 在 CSS 生效前同步落定主题防闪白，全站 CSS 统一由 `:root[data-theme="dark"]` 驱动并经 `@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) { ... } }` 保留无 JS 降级。工作台侧栏与窄屏「更多」底部账号行右侧、独立项目页顶栏共用 `common.js:themeToggleBtn` 与单例浮层 `#theme-pop`。入口由 `themeSyncBtns` 按实际明暗同步太阳或月亮，`title` 与 `aria-label` 同步说明所选模式和生效明暗。

<a id="c238"></a>
### 238. 全站公告、系统横幅、公告推送、CLI 去重与双页唯一横幅/管理抽屉

- **唯一实现（全量）**：`announcements.change` / `announcements_view` / `cache_sig` / `push_due`；`cli_notice.hint`、`users.announcement_scope`；前端双页共用 `common.js`（`ANNOUNCE_LEVEL_META`、`announceLevelMeta`、`safeAnnounceLink`、`resolveAnnounceHref`、`announceScopeLabel`、`announceIsDismissible`、`announceDismissKey`、`announceDismissedSet`、`dismissAnnouncement`、`visibleAnnouncements`、`announceBannerHtml`、`announceBind`），接入 `overview_js/core.js`（`announceTopBar`）与 `page_js/charts.js`（独立项目页顶栏）；管理员抽屉 `overview_js/announce.js`（`ANNOUNCE_TEMPLATES`、`canAnnounceManage`、`canAnnounceWrite`、`announceReadonlyTip`、`announceScopeOptions`、`announceRowStatus`、`announceValidate`、`announceDrawer`、`announceApplyTemplate`、`announceInput`、`announceAct`）
- **口径**：**全站公告、系统横幅、公告推送、CLI 去重与双页唯一横幅/管理抽屉**。手工公告由 `announcements.change` 校验并原子写入。读取统一经 `announcements_view`，复用 `maint.until` 和总览已裁剪的 `target_pause`。独立请求用 `users.announcement_scope` 复用总览权限及暂停投影。系统横幅不写入公共快照。主节点经 `push_due` 处理定时推送，客户端经 `hint` 按 ID 去重。工作台（`overview_js/core.js:announceTopBar`）与独立项目页（`page_js/charts.js`，内嵌 iframe 去重）零重复共用 `common.js:announceBannerHtml`，默认仅展最高优首条并提供「还有 N 条 ▾」展开/收起，按 `urgent`（红，强制不可关）、`warn`（黄，系统联动不可关）、`info`（蓝）三档文字 + 图标同时表达，关闭记录按当前账号名隔离持久化于 `localStorage`，纯文本转义且链接经 `safeAnnounceLink`/`resolveAnnounceHref` 白名单校验与外链 opener 隔离；管理员右侧抽屉 `#/announcements`（`overview_js/announce.js`）提供 4 个快捷草稿模板、既有可见池/主机作用域选择、`urgent` 24 小时上限联动与「生效中 / 定时待生效 / 已到期」三态编辑撤下（写操作严格限内网主节点 `admin` 作用域，编辑草稿防轮询覆盖）。见[全站公告接口](../api.md#全站公告)。

<a id="c247"></a>
### 247. 工作台有界项目页 iframe LRU 缓存、热切复用、快照缓存与统一生命周期协议

- **唯一实现（全量）**：父页 `overview_js/app.js`（`MAX_PROJ_FRAMES`、`MAX_FRAME_SNAP_CACHE`、`FRAME_LRU`、`FRAME_VIEW`、`FRAME_SNAP`、`frameNodes`、`sendFrame`、`frameTouch`、`frameAllowed`、`saveFrameViewState`、`cloneFrameSnapshot`、`saveFrameSnapshot`、`getFrameSnapshot`、`captureFrameSnapshot`、`projectBaseUrl`、`canHotSwitchFrame`、`hotSwitchFrame`、`destroyFrame`、`destroyAllFrames`、`evictOverflowFrames`、`pruneProjectFrames`、`syncFrameOwner`、`syncFrameActive`）；子页 `page_js/core.js` & `page_js/app.js`（`PROJ_BASE`、`PROJ_ID`、`FRAME_GEN`、`resolveProjectBase`、`projUrl`、`rebindProjectStores`、`projectFrame`、`projectFrameDefer`、`resetPageProjectState`、`exportPageSnapshot`、`switchPageFrame`、`destroyPageFrame`、`flushPendingSync`、`abortInflightReads`、`onPage`、`pgTimeout`）及 `common.js`（`triggerAsyncCollect`、`visPoll.dispose`、`tipDispose`、`tlDispose`、`langDispose`、`themeDispose`、`uiVerDispose`）
- **口径**：**工作台有界项目页 iframe LRU 缓存、热切复用、快照缓存与统一生命周期协议**。工作台 `#frames` 按 LRU 最多保留 `MAX_PROJ_FRAMES = 2` 个项目 iframe（1 个当前激活 + 1 个最近访问可热复用），并维护有界内存快照缓存 `FRAME_SNAP`（上限 `MAX_FRAME_SNAP_CACHE = 16`，经 `cloneFrameSnapshot` 在父窗口 realm 克隆以切断子 iframe 引用防内存滞留）。切到第 3+ 个不同项目时，在线模式优先经 `hotSwitchFrame` 选出最久未用的就绪非活跃热 iframe，调用 `projectFrame({type: "switch", ...})` 原地切换项目而不重建 DOM：递增 `FRAME_GEN` 中断旧在途请求、经内部 `PROJ_BASE`/`projUrl` 切换相对路径（绝不调 `history.replaceState` 污染历史栈）、经 `rebindProjectStores` 隔离 per-project `SS`/`LS` 存储作用域、经 `resetPageProjectState` 清空图表/弹窗/事件与时间线状态；命中 `FRAME_SNAP` 时立刻同步渲染并恢复视口实现 0ms 出画面再后台静默刷新，首次冷切展示轻量紧凑加载态并直拉 `snapshot.json?lite=1`。无可用热帧、离线静态模式或 `switch` 不支持时安全回退原有淘汰重建逻辑（`destroy(evict)` 保存 `FRAME_VIEW` 与 `FRAME_SNAP`）。项目归档、删除、权限/可见性变化、账号切换或退出登录时立即经 `destroyFrame`/`destroyAllFrames`/`pruneProjectFrames` 驱逐销毁并同步清理 `FRAME_VIEW` 与 `FRAME_SNAP`（语言切换同步清空 `FRAME_SNAP`）。父子页同源生命周期通信统一收敛到 `sendFrame` → `window.projectFrame({type, ...})`（`capabilities` / `exportSnapshot` / `switch` / `activate` / `suspend` / `sync` / `restore` / `destroy` / `collect` / `state` / `hideTip`，保留旧入口薄包装兼容测试桩）。隐藏态帧暂停周期性轮询，语言与主题变更（含同源 `storage` 事件）经 `projectFrameDefer` 仅记待同步脏标记而不触发全量重绘与 DOM 重排，重新激活时统一执行一次同步并恢复轮询；销毁时统一中断在途 `AbortController` 请求、清理定时器/rAF、断开观察器、解绑 `window`/`document` 监听并清空内存缓存。
