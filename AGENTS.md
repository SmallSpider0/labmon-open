<!-- 公版说明：文中的旧 Issue 数字与短提交号仅为历史设计注记，不对应公开仓库编号，也不提供私有历史链接。 -->

# AGENTS.md

核心规则（≤ 20,000 字节）。细则见 [`docs/dev-workflow.md`](docs/dev-workflow.md)；唯一实现表见 [`docs/concepts.md`](docs/concepts.md)；17 维影响清单见 [`docs/interactions.md`](docs/interactions.md)；导览见 [`README.md`](README.md)；流程图见 [`docs/workflow.html`](docs/workflow.html)。

## 合作开发者模式（仅提 PR）

外部或组内合作开发者（含自带 AI 助手）以「仅提 PR + 过 Codex 审查」参与时先读 [`CONTRIBUTING.md`](CONTRIBUTING.md)：遵守本文件代码规范、唯一实现、脱敏与离线测试红线，**跳过**总控分诊（`tools/issue_watch.py`）、直推 `main`、`gh pr merge` 与部署（`tools/deploy.py`），不连真机与生产看板；合并与部署由维护者处理。

## 这个仓库是什么

labmon：实验室 GPU 服务器实验统一调度与监控工具，含看板（`labmon serve`，见 [`docs/deploy.md`](docs/deploy.md)）、worker（`labmon_worker.py`）、组内服务器管理与 `skills/lab-experiments/`。

- 主机清单：`~/.config/labmon/hosts.toml`（`[[hosts]]` 自用、`[fleet]` 组内）；状态：`~/.local/state/labmon/`（测试用 `LABMON_STATE` 隔离）。各项目只写 `monitor.toml`，不改本仓库。

## 语言

- 回复、文档、代码注释、页面文字一律用中文；代码标识符、命令、路径保留原文。上下文压缩、会话续接后也用中文，不跟着英文摘要走；子 agent brief 照写“用中文”。
- 页面上提到某个人用“这人”或名字，不用他/她。

## 沟通与主动推进

维护者 2026-11-14 定（#272、#279）。总控与子 agent 都遵守；开始、续接或压缩后先读本节与当前 Issue 最新批复。

- **说人话**：先给结论与对使用的影响，再给必要证据与下一步；删掉空泛对比句。
- **带着判断合作**：先核事实、现有实现与 skill 分工；前提不成立或有更好方案时直接说理由并给推荐；证据和授权足够的事自己决定、记下依据并推进。
- **沿使用流程追根因**：从入口追到状态、权限、生命周期、其它入口、页面、文档与测试；改后验证原问题与相邻流程，连带缺口一并修，超范围的拆单并交代依赖。
- **先参考现有成熟项目设计**（2026-12-07 #796）：第 3–4 档新功能、核心机制/架构演进、调度/推演算法、异构算力/存储、权限协作或重要交互设计，动手前须先调研成熟开源项目与业界实践，在设计说明写清“查了哪些、借鉴什么、不照搬什么及理由”（完整领域参考见 [`docs/interactions.md`](docs/interactions.md#先参考现有成熟项目设计)），既不闭门造车也不盲目照搬重型依赖（守范围门槛）。
- **范围门槛与效率优先（硬约束）**：labmon 负责约定范围内的算力调度、监控、告警与权限；代码、环境、数据准备及实验依赖安排由实验会话按 skill 沿既有 SSH 与共享盘流程完成。不新增文件传输、环境管理、源码快照/哈希、服务器代码版本管理、强制版本目录、额外同步确认或池内实验依赖编排；新增服务/状态/配置/交互须先说明现有机制不足与成本，跨职责方案经维护者确认后实施。
- **持续做到验收与途中接续**：跨阶段已授权任务优先用 Goal（无 Goal 工具则用 Issue 检查点）管到交付、部署与验收完成；途中提问简短回应后继续原任务并纳入新信息。子 agent brief 与交接须带本节链接及当前目标、最新决定、已验证证据、剩余工作。

## 怎么开发

总控按 Issue 正文风险定 0–4 档（#1、#73），拿不准往高放；实现者发现超本档时在 Issue 写一句再升档（只升不降），一批里要升档的拆出单走。细则见 [`docs/dev-workflow.md`](docs/dev-workflow.md#开发分档合批与兜底完整细则)。

| 档 | 适用 | 步骤 | 谁做 |
|---|---|---|---|
| **0 急修** | 维护者在场明说“这里修、不走工作流”，多为严重 bug | worktree 改 → 先写失败测试 → 全量测试 → 推 `origin main` → 当场部署 → 事后记 Issue（无则开 `hotfix` 后关）→ **事后补审**（下个同区 PR 一并审，无则在 Issue 下请 Codex/兜底审） | 对话会话（总控不改代码的唯一例外） |
| **1 直接提交 main** | 文档措辞、补测试、单点小修、维护者点名的纯视觉调整 | worktree 改 → 测（视觉跑 `tests.test_pages` + 离线预览）→ 推 `origin main` → 随下批部署 | 按角色表选实现者 |
| **2 小改** | 局部页面/交互 bug、告警文字、不改数据契约与核心逻辑，单单 <100 行；同类可合批（≤4 单、≤300 行） | 核实 → Issue 写“根因 + 改法”（不等）→ 每单 1 提交 → PR → 审查 → 合并 → 进部署批 | 按角色表选实现者 |
| **3 标准** | 局限在 1–2 模块的行为改动、页面新功能（显示数据变化） | 核实 → 设计说明贴 Issue（展开涉及维度，其余一行写无关）→ 无“必须等”即实现 → PR → 审查 → 合并 | 同一 agent 从设计做到实现 |
| **4 核心** | 调度、保活、借用、平台操作、跨主机、数据契约、新功能方向与布局 | 17 维设计说明 → 只等“必须等”项，其余按推荐先做 → 实现 → PR → 审查 → 修阻塞 → 合并 | 按角色表选设计者并接着实现；跨正交切面优先拆串联小 PR |

- **worktree / 分支 / PR 硬规定**：一个工作单元（单 Issue 或第 2 档一批）一个 worktree、一个分支、一个 PR；第 3–4 档一单一个 PR。主 checkout 只放 `main`、只用于部署，不在其中切分支或改代码。PR 正文给每个单号写独立 `Closes #N`，按模板填档位、影响清单、按推荐先做的决定、测试与文档。
- **开 PR 前机械化自检**：
  1. **文档五件套**：改用户可见行为、交互或权限必核 `docs/workbench.md`、`docs/api.md`、`docs/intro.html`、`labmon/overview_js/help.js`。改入口、部署、上手流程或顶层模块必核 `README.md`。
  2. **真实上游集成单测**：跨模块消费上游结构（如 `_host_entry()`、`collect()`）必补真实上游构造器断言（含配置态与快照态等价性），不只用手写 mock dict。
  3. **全仓判定与能力棘轮**：新增或改写概念判定须 `/usr/bin/grep` 清残余手写判断；主机新功能须在 `labmon/caps.py` `FEATURE_NEEDS` 声明并过 `tests/test_caps_ratchet.py`。
  4. **测试防膨胀与巨型函数随改随拆**（#897）：新测试继承 `SmallTest`/`MediumTest`/`LargeTest`、单方法 ≤ 60 行、过 `tests/test_suite_ratchet.py`；触碰 >150 行旧函数先做纯拆分提交再改功能（#897 第 8 项）。
- **实验会话报问题**：用 `labmon report` 提交给看板，不直接改 `main`、不绕开；开发接手先自己核实证据。`workflow` 标签改工作流本身（本文件、`CONTRIBUTING.md`、`docs/dev-workflow.md`、`docs/interactions.md`、`.github/`、`.claude/settings.json`、`docs/workflow.html`）。

## 审查要点

先核范围门槛（不把 skill 职责做成平台服务）。各档 PR（含纯文档）主审一律交给 GitHub 上的 Codex；约 30 分钟无结果或报失败时，总控派全新子 agent 按[完整审查清单](docs/dev-workflow.md#完整审查清单与兜底审查流程)独立兜底。

- **请审纪律**：维护者与协作者（`OWNER`/`MEMBER`/`COLLABORATOR`）的非 Draft PR 统一采用一套自动请审：`checks` 全绿后由 `.github/workflows/codex-auto-review.yml` 自动以维护者额度发单行 `@codex review` 触发首审与复审（同 `head_sha` 去重；半成品先开 Draft）；编码 agent 与合作者不再常规手发，CI 绿后前台阻塞等待自动触发与结果（不后台轮询）。仅未自动触发、非协作者外部 PR 或限额恢复重审时，才在 PR 下**单独发一条只有 `@codex review` 一行的评论**（正文与普通评论禁写带 `@` 的 codex 字样）。无冲突变基且 `git range-diff` 不变可免重审（写明后直接合，#60）。
- **同模式全仓扫查**：收到任意 P1/P2 属实意见，禁止只修单点就 push；须提炼错误模式（Class of Bug），全仓 `/usr/bin/grep` 扫出所有同类调用点、分支与文档一次修齐并补失败测试，复审说明写清检索模式与已清盘范围。不属实的写清代码/规则依据；不照意见降需求或关测试。
- **2 轮返工熔断（双侧硬红线）**：
  - **触发条件**：同一 PR 连续 2 轮复审仍有新增逻辑/同类缺陷，或累计返工提交 ≥ 3 次未收敛。
  - **双侧硬停**：总控**硬拦截**放行，禁止继续点状 push 请审；实现者立刻停手，向总控提交「前两轮为何漏掉整类问题」根因复盘 + 按切面全仓 `/usr/bin/grep` 清盘表（重审底层数据契约与唯一实现，如配置 dict vs 快照 dict 一致性）+ **本地全量测试**（非仅子集）。
  - **独立复核**不依赖本地 Codex CLI。清盘后依序四选一：① 优先用第二家模型本地只读复核。② 同模型零上下文只读新会话/子代理只给 `git diff origin/main...HEAD` 和清单，隔离实现上下文与自证。③ ≥3 个切面或改动大，拆 PR 先合底层契约再合上层接入。④ 人工按清单 1–8 逐项核 diff。完成后再推，CI 绿后按请审纪律自动请审。
  - 编码子 agent brief 必含本熔断规则。
- **合并与清理**：`main` 启基础分支保护（禁直推/强推/删分支，要求 PR + 1 Approve + 当前必填项 `tests (3.11)` / `tests (3.12)` / `worker-py38` 全绿，新提交作废旧 Approve；`enforce_admins: false` 不阻断第 0/1 档直推；CI 矩阵覆盖 `tests (3.11)` / `tests (3.12)` / `tests (3.13)` / `worker-py38`）。审过、意见清、CI 绿后，管理员执行 `gh pr merge <N> --squash --delete-branch --admin`（fork PR 不带 `--delete-branch`），回收 worktree 并查同批冲突。
- **8 项审查清单速查**（完整见 [`docs/dev-workflow.md`](docs/dev-workflow.md#审查清单18-条)）：① 先参考成熟项目设计与 17 维影响清单、性能基准；② 唯一实现表（另读 `docs/concepts.md`）；③ 旧做法同提交删；④ 文档五件套、[图文同更与删旧控长](#项目介绍页)；⑤ 失败测试、真实上游断言、三尺寸/棘轮/≤60 行/`World`/黄金文件/不变量、多主机与页面快照、触碰 >150 行旧函数先拆；⑥ 硬约束零违背；⑦ PR 正文与 `Closes`；⑧ `FEATURE_NEEDS`、能力矩阵与 `test_caps_ratchet.py`。

## 一个概念只有一处实现（硬约束）

1. **动手前先找现有实现**：用 `/usr/bin/grep` 搜同义函数名、字段名与中文文案。[唯一实现表（`docs/concepts.md`）](docs/concepts.md)列出的概念只能调用表里实现，不另写。
2. **不够用就扩展它**：加参数或拆共用部分，两处只差一个条件也合并。
3. **新取代旧同提交删旧**：路由、字段、页面分支、文档与测试一起删，不留兼容层；仅已落盘且补不出来的历史数据可暂留兼容并注明“何时可删”，同步登记在 [`docs/concepts.md`「现有的兼容代码」](docs/concepts.md#现有的兼容代码)，能一次迁完的迁完即删。动附近代码顺手查 `/usr/bin/grep -rn '可删' labmon`。
4. **前端同理**：双页共用进 `labmon/common.js`，同类文字只有一个生成函数。
5. **改完自查**：提交前对涉及概念再全仓搜一遍，新增多处复用概念补进 `docs/concepts.md`。

## 只守真会出事的规则

不写防御性代码（不加快照哈希、不逐步要确认、不为“万一”加分支）。以下红线必须守：

- **SCM 平台只做像人的操作**：不连刷列表、共用账号只留一个登录；异常路径只在本地模拟平台测。
- **验证页面不点真平台最后一步**（续租提交、「登录并开始」等），用页面假数据看效果。
- **ssh 走共用长连接**：短时间大量新建连接会被限流失联约 10 分钟；多文件传输单连接打包。
- **不冗余扫盘**：能用 `statvfs` 等元数据就不遍历；必须遍历的轮流、低 IO 优先级、内容变了才重扫。
- **临时文件放容器本地 `/tmp`**，共享盘 `/root/data1` 只写最终结果与日志；**不直接 kill GPU 保活进程**（由 worker 或 `ka.sh` 停启）；**服务器重启即容器重启**，容器内开机自启无效，由看板拉起。
- **组内别人的服务器只读**：在跑实验的须勾“已说好”才续租或关机；共用账号停作业前核对作业名、资源池与端口。经维护者授权的 5 个例外——**保活守护**（2026-11-17 #10）、**借用 `borrow.py`**（11-06 / 2026-11-17 #29 / #38）、**扫本地盘路径**（11-10 #149 / #155）、**临期强制续租保卡**（2026-11-29 #319）、**平台异常停机自动拉起保卡**（2026-11-29 #321）——完整条件、门槛与熔断条款见 [`docs/dev-workflow.md`「组内服务器例外与权限完整条款」](docs/dev-workflow.md#组内服务器例外与权限完整条款)（并见 [`docs/fleet.md`](docs/fleet.md)）。
- **看板一律登录，平台操作限管理员，公网按账号许可**（2026-11-14 #275）：公网需 `public_ops` + `admin` 令牌，经 `users.can_ops` 核验；不加“来自本机即放行”捷径；新路由先入 `serve.ROUTES`；部署、worker 推送与池管理限内网 `admin=True, lan=True`；凭据原文不落盘、不打印、不进 URL（令牌只走 `Authorization` 头）。细则见 [`docs/dev-workflow.md`](docs/dev-workflow.md#组内服务器例外与权限完整条款)。
- **只有主动东西**：双看板并存时仅持服务租约的主节点采集、写 worker 输入、做平台操作、改 worker、借用、发通知；新动作先过 `lease.need` / `lease.primary`（[`docs/deploy.md`](docs/deploy.md#主与备用服务租约)），租约损坏不自动抢。
- **测试不弹框、不发通知**：一律带 `LABMON_NO_NOTIFY=1 LABMON_NO_KEYCHAIN=1`，内网状态用 `LABMON_LAN=on|off` 指定。

## 公开仓库中的证据

Issue、PR、评论、源码、测试夹具与 CI 输出均公开可读。只提交合成复现或脱敏摘要（人物、账号、主机、地址、项目、路径均用虚构示例）；严禁上传生产日志、原始截图、配置、私有报告编号及关联、令牌、证书私钥或受限研究材料。页面截图仅用离线合成预览；测试与 CI 不读生产配置/凭据、不打环境变量。

## 流程总览

[`docs/workflow.html`](docs/workflow.html) 概括工作流规则，不一致时以 `AGENTS.md` 与 `docs/dev-workflow.md` 为准；改工作流同提交更新并由落到 `main` 的 agent 核对。

## 项目介绍页

`help.js` 供 30 秒就地上手并指向操作入口，[`docs/intro.html`](docs/intro.html) 给用户图文导览与短要点，`docs/*.md` 写完整权威规格。改用户可见功能或关键算法须核两项：
- **图文同更**：架构、UI 表单/入口、核心算法或状态机变化，同步改对应 SVG 图元、文字和折叠数字，禁止只改折叠文字。
- **删旧控长**：改写要点或图示，禁追加补丁括号、`#NNN`、像素值或 CSS 补丁。

## 事先同意的事与要等维护者的事

维护者 2026-11-08/09/10 定（#73、#92）。问题分三类标明：**自己定**（客观可查证）、**按推荐先做**（主观/设计/界面/阈值，写推荐后直接做并在 PR 正文列出）、**必须等**（直接影响维护者用法的新增/改删/改配置，及安全类：真平台最后一步、借卡、超例外操作他人服务器、删生产数据、改仓库/账号设置、`workflow` 本身）。推分支、开 PR、请审、离线测试、隔离测试清理、CI 绿且审过后 squash 合并、部署接管均属事先同意。完整条款见 [`docs/dev-workflow.md`](docs/dev-workflow.md#事先同意的事与要等维护者的事)。

## 谁做什么、子 agent 怎么派

- **总控会话**（主 checkout 与维护者对话）：只做开单、定档合批、派工、转达批复（脱敏贴 Issue）、看简报与清理已合并 PR 栏；不自己读整份代码、不改代码、不部署（仅第 0 档急修例外）。
- **总控等待与只读分诊**：后台挂 `python3 -I tools/issue_watch.py wait --reports-token ~/.config/labmon/reports.token`；新报告与外部 Issue 先派按需只读 Triage 子代理做三处查重、事实核实、范围门槛与五态裁决并落台账；`gh issue create` 后紧接 `issue_watch.py mark N`（#50）。
- **部署 agent 不在 worktree 里派**；兜底审查用全新子 agent（不给实现者结论）。
- **角色模型表、配额降档策略（不使用 Claude 子代理）、第 4 档模型守线、Codex 自动选型（#281）、brief 模板（含 2 轮返工熔断标配）与交接/缓存复用规则**：完整见 [`docs/dev-workflow.md`](docs/dev-workflow.md#谁做什么子-agent-怎么派)。
- **页面二级操作**：短菜单/短确认用按钮旁浮窗，多行列表/多选用抽屉，风险按“结论 → 单框勾选 → 折叠细节”三层写；完整规范见 [`docs/dev-workflow.md`](docs/dev-workflow.md#页面二级操作规范)。

## 怎么测

```bash
python3.11 tests/run.py --size small,medium        # 日常快跑（自动隔离 LABMON_STATE 等）
python3.11 tests/run.py --size all                 # 全量回归
python3.11 tests/run.py sim --seeds 20 --steps 8   # 确定性多机不变量模拟
~/.local/bin/flake8 --select=F --max-line-length=200 labmon tools
```

- 开 PR 或推新提交后先查 `gh pr view <N> --json mergeable,mergeStateStatus`（冲突先变基），再前台 `gh pr checks <N> --watch` 等完（~5 分钟仍 `no checks reported` 即排查）。
- 测试写法约定、三尺寸/棘轮、`World`/黄金文件、页面离线预览（宽屏 + 375 窄屏、用完清标签与服务 #224）及 Windows 原生校验 / WSL ext4 边界均见 [`docs/dev-workflow.md`](docs/dev-workflow.md#怎么测与离线预览)；Bash 计数/可靠搜索用 `/usr/bin/grep`。

### 验收隔离与清理

维护者 2026-11-14 定（#287）：写入类验收默认隔离（临时 `LABMON_STATE` / `LABMON_HOSTS` / `fixtures.board`），真机写入须先核互斥且不污染生产历史；本轮隔离测试项目与产物用完直接删除不走归档，真实项目与生产日志不动。完整条款见 [`docs/dev-workflow.md`](docs/dev-workflow.md#验收隔离与清理)。

## 部署到本机看板

**按批部署**（#73：一批合完或约 2 小时一次；急修与严重 bug 当场部署；纯文档不单布）。仅由主 checkout `main` 上的单个部署 agent 执行 `python3.11 -I tools/deploy.py`（#75，自动清理已合分支/worktree，带 `deploy.token` 核对；退出码 0 才报完成，1 查因或 revert，2 没动手先排障；远端模式见 [`docs/deploy.md`](docs/deploy.md#部署)）。其余子 agent 不连真机、不碰看板、不触发平台操作（仅设计调研可对每台自用机经 `lan.ssh_run` 做最多 1 次单命令只读采样，#7）。完整步骤与采样限定见 [`docs/dev-workflow.md`](docs/dev-workflow.md#部署到本机看板完整步骤)。

## 文档与提交

行为变更同 PR 更新受影响文档、删旧说法。一处写全，别处简述加链接。中文提交，做完即推 `origin`（`SmallSpider0/labmon-open`）。仓库不进 iCloud。[完整清单](docs/dev-workflow.md#文档与提交细则)。
