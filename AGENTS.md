# AGENTS.md

高频硬红线与索引（≤ 20,000 字节）。完整细则见 [`docs/dev-workflow.md`](docs/dev-workflow.md)；唯一实现表 [`docs/concepts.md`](docs/concepts.md)；17 维清单 [`docs/interactions.md`](docs/interactions.md)；导览 [`README.md`](README.md)；流程图 [`docs/workflow.html`](docs/workflow.html)。

## 合作开发者模式（仅提 PR）

外部或组内合作开发者（含自带 AI 助手）走「仅提 PR + 过 Codex 审查」，先读 [`CONTRIBUTING.md`](CONTRIBUTING.md)：守本文件代码规范、唯一实现、脱敏与离线测试红线，**跳过** `tools/issue_watch.py`、直推 `main`、`gh pr merge` 与 `tools/deploy.py`，不连真机与生产看板；合并与部署由维护者处理。

## 这个仓库是什么

labmon：实验室 GPU 服务器实验调度与监控工具，含看板（`labmon serve`，见 [`docs/deploy.md`](docs/deploy.md)）、worker（`labmon_worker.py`）、组内服务器管理与 `skills/lab-experiments/`。配置 `~/.config/labmon/hosts.toml`；状态 `~/.local/state/labmon/`（测试用 `LABMON_STATE` 隔离）。各项目只写 `monitor.toml`，不改本仓库。

## 语言

- 回复、文档、注释、页面文字一律用中文（标识符、命令、路径保留原文）；压缩或续接后仍用中文，brief 照写“用中文”。
- 页面提到某人用“这人”或名字，不用他/她。
- **文案克制、去 AI 味**：页面文字、提示、副标题、空态与文档只写对操作有用的直白短句，所见即所得的控件不配多余解释；禁堆砌 AI 套话（如“实时预览，关闭即生效”“一站式/赋能/无缝/智能助力”等），不把像素断点（如 `>860px`）或内部实现细节暴露给用户。
- **避免滥用下拉框**：前端 2–5 个固定互斥选项一律用分段开关（`.seg`）或紧凑单选胶囊，一眼可见、一键切换，禁写原生 `<select>`；仅动态长列表（人员、主机、项目、平台规格等 ≥ 6 项或持续增长集合）复用自绘单选菜单 `filterMenu`（> 8 项自动带搜索），24h/60m 时刻类保留紧凑时刻控件。
- **抽屉单一职责与独立视图**：具名功能入口（如「邀请成员」「抢卡策略」）打开的抽屉只展示该任务本身，禁打开综合设置大抽屉再滚动到某区凑合；将设置项提为一级入口时，同步拆为独立抽屉并从原设置抽屉移除该区块，避免双处重复与抽屉展开期滚动跳动（细则见 [`docs/dev-workflow.md`](docs/dev-workflow.md#页面二级操作规范)）。

## 沟通与主动推进

总控与子 agent 共守；开始、续接或压缩后先读本节与 Issue 最新批复。

- **说人话**：先给结论与使用影响，再给证据与下一步；删空泛对比句。
- **带着判断合作**：先核事实、现有实现与 skill 分工；前提不成立或有更好方案直说并推荐；证据和授权足够的事自己定并推进。
- **沿流程追根因**：从入口追到状态、权限、生命周期、页面、文档与测试；验证原问题与相邻流程，连带缺口一并修，超范围拆单交代依赖。
- **先参考成熟项目设计**：第 3–4 档新功能、架构、调度/推演算法、异构算力/存储、权限或重要交互，动手前调研成熟开源项目与业界实践，写清“查了哪些、借鉴什么、不照搬什么及理由”（见 [`docs/interactions.md`](docs/interactions.md#先参考现有成熟项目设计)），不闭门造车也不引重型依赖。
- **范围门槛与效率优先（硬约束）**：labmon 只负责算力调度、监控、告警与权限；代码、环境、数据与实验依赖由实验会话按 skill 沿 SSH 与共享盘完成。不把文件传输、环境/代码版本管理、源码快照/哈希或池内依赖编排平台化；跨职责方案须先证现有不足并经维护者确认。
- **持续做到验收与交接**：跨阶段已授权任务用 Goal（无则用 Issue 检查点）管到交付、部署与验收；途中提问简短回应后继续。brief 与交接必带本节链接及目标、最新决定、证据与剩余工作。

## 怎么开发

总控按风险定 0–4 档，拿不准往高放；超档写一句再升档（只升不降），批内升档拆出单走。细则见 [`docs/dev-workflow.md`](docs/dev-workflow.md#开发分档合批与兜底完整细则)。

| 档 | 适用 | 步骤 | 谁做 |
|---|---|---|---|
| **0 急修** | 维护者在场明说“这里修、不走工作流” | worktree 改 → 失败测试 → 全量测 → 推 `origin main` → 当场部署 → 记 Issue（无则开 `hotfix` 后关）→ 事后补审 | 对话会话（总控改代码唯一例外） |
| **1 直接提交 main** | 文档措辞、补测试、单点小修、维护者点名的纯视觉调整 | worktree 改 → 测（视觉跑 `tests.test_pages` + 预览）→ 推 `origin main` → 随下批部署 | 按角色表选 |
| **2 小改** | 局部页面/交互 bug、告警文字、不动契约与核心，<100 行；同类可合批（≤4 单、≤300 行） | 核实 → 贴“根因 + 改法”（不等）→ 每单 1 提交 → PR → 审查 → 合并 → 进部署批 | 按角色表选 |
| **3 标准** | 1–2 模块行为改动、页面新功能（显示数据变化） | 核实 → 贴涉及维度设计说明 → 无“必须等”即实现 → PR → 审查 → 合并 | 同一 agent 做到底 |
| **4 核心** | 调度、保活、借用、平台操作、跨主机、数据契约、新功能方向与布局 | 17 维设计说明 → 只等“必须等”，其余按推荐先做 → 实现 → PR → 审查 → 修阻塞 → 合并 | 设计者接着实现；正交切面拆串联小 PR |

- **worktree / PR 硬规定**：一工作单元一 worktree、一分支、一 PR（第 3–4 档一单一个 PR）。主 checkout 只放 `main`、只用于部署，不在其中切分支或改代码。PR 逐单写独立 `Closes #N`，按模板填档位、影响清单、按推荐先做的决定、测试与文档。
- **单 PR 范围**。第 1–2 档返修发现系统欠账时，先以最小改动修齐原需求并验证后合入，架构扩展另开 follow-up PR。
- **开 PR 前机械化自检**（推提交/开 PR 前统一跑 `python3.11 tests/run.py pre-pr`，自动覆盖全部棘轮与 CI 快检门禁）：
  1. **文档五件套**：改可见行为/交互/权限必核 `docs/workbench.md`、`docs/api.md`、`docs/intro.html`、`labmon/overview_js/help.js`；改入口/部署/模块必核 `README.md`。
  2. **上游集成单测**：跨模块消费 `_host_entry()`、`collect()` 等须补真实上游构造器断言（含配置态与快照态等价性），不只用 mock dict。
  3. **全仓判定与能力棘轮**：概念判定变动须 `/usr/bin/grep` 清残余手写判断；主机新功能须在 `labmon/caps.py` `FEATURE_NEEDS` 声明并过 `tests/test_caps_ratchet.py`。
  4. **测试防膨胀与巨型函数条件先拆**：新测试继承 `SmallTest`/`MediumTest`/`LargeTest`、单方法 ≤ 60 行、过 `tests/test_suite_ratchet.py`；仅约束 `labmon/` 下业务/逻辑函数（排除 `tests/` 夹具、静态配置/路由表与纯数据装配），向 >200 行且高嵌套/多职责的核心逻辑函数新增实质逻辑（新增分支/状态或改动 ≥ 20 行）时先做纯拆分提交再改功能；≤ 20 行且不增嵌套的局部小修不强制先拆，拆分会明显增加透传参数与阅读跳转（平铺流程/紧耦合状态）时允许不拆并在 PR 正文写一句理由（审查不机械打 P1）。
- **报问题与工作流改动**：实验会话用 `labmon report` 上报，不改 `main`、不绕开，开发先核实证据。改工作流文件打 `workflow` 标签。

## 审查要点

先核范围门槛。各档 PR（含纯文档）主审交 GitHub Codex；约 30 分钟无结果或失败时，总控派全新子 agent 按[完整审查清单](docs/dev-workflow.md#完整审查清单与兜底审查流程)兜底。

- **请审纪律**：协作者（`OWNER`/`MEMBER`/`COLLABORATOR`）非 Draft PR 开启或推新提交后，`checks` 与 `.github/workflows/codex-auto-review.yml` 并行触发，后者自动发单行 `@codex review`（同 `head_sha` 去重；半成品开 Draft）；编码 agent 与合作者不再常规手发，前台等 CI 和审查结果。仅未自动触发、外部 PR 或限额恢复时，才单发一条仅含 `@codex review` 的评论（正文与普通评论禁写带 `@` 的 codex 字样）。无冲突变基且 `git range-diff` 不变可免重审。
- **同模式全仓扫查**。P1/P2 属实先用 `/usr/bin/grep` 全仓排查同模式调用、分支与文档。当前 PR 修复时须修齐同类问题并补失败测试，复审写明检索模式与范围。不属实写依据，不降需求不关测试。
- **线上 Codex**。初审 R1 发现高价值、低成本的真实 P2，修完推送复审 R2。极冷门的合成场景、过度防御建议，或 R2 已无 P0 和真实业务 P1 时剩余的非同类 P2，逐条在 PR 评论说明依据及结论（不属实、过度防御不做、已拆 follow-up），无需为此推 R3。
- **返工熔断**。仅在 P0 或真实业务 P1 屡次未清、返工引入新 P0/P1，或连续多轮复现同模式缺陷时熔断。纯非同类 P2 不触发熔断。总控拦截推送，实现者停手交根因复盘、全仓清盘表和本地全量测试结果，按[四选一流程](docs/dev-workflow.md#完整审查清单与兜底审查流程)处理。本地独立复核（红队）达到 0 P0 + 0 真实可触发业务 P1 即可推到 GitHub，交 CI 和线上 Codex 终审。高度合成或极低概率的理论 P2 不反复返修，有价值的另开 follow-up Issue，否则记录不做过度防御的理由。编码 brief 须写明熔断条件、双侧停手步骤、红队放行门槛及线上 P2 处置。
- **合并与清理**：`main` 启分支保护（PR + 1 Approve + `tests (3.11)` / `worker-py38` 全绿）。推 `main` 与手动运行加测 3.12、3.13。审过且 CI 全绿、0 P0、0 真实业务 P1、意见已逐条回应后，管理员执行 `gh pr merge <N> --squash --delete-branch --admin`（fork 不带 `--delete-branch`），回收 worktree 并查同批冲突。
- **8 项审查清单**：先例调研与 17 维影响/性能、唯一实现表（另读 `docs/concepts.md`）、同提交删旧、文档五件套与图文同更/删旧控长、测试与先拆、硬约束、PR 正文、能力棘轮；详目见 [`docs/dev-workflow.md`](docs/dev-workflow.md#审查清单18-条)。

## 一个概念只有一处实现（硬约束）

1. **先找现有实现**：动手前 `/usr/bin/grep` 搜同义函数、字段与文案；[`docs/concepts.md`](docs/concepts.md) 所列概念只能复用，不另写。
2. **不够用就扩展**：加参数或拆共用部分，只差一个条件也合并。
3. **新取代旧同提交删旧**：路由、字段、分支、文档与测试一起删；仅补不出来的已落盘历史数据可暂留兼容并标“何时可删”，登记进 [`docs/concepts.md`「现有的兼容代码」](docs/concepts.md#现有的兼容代码)，能迁完即删。动附近代码顺手 `/usr/bin/grep -rn '可删' labmon`。
4. **前端同理**：双页共用进 `labmon/common.js`，同类文案唯一生成函数。
5. **改完自查**：提交前全仓复搜涉及概念，新复用概念补入 `docs/concepts.md`。

## 只守真会出事的规则

不写防御性代码，但以下红线一条不破：

- **平台与验证**：SCM 平台像人操作（不连刷、共用账号留一登录，异常只在本地测）；验证页面不点真平台最后一步，用假数据看效果。
- **SSH 与扫盘**：SSH 走共用长连接（防短时限流失联约 10 分钟），多文件单连接打包；能用 `statvfs` 不遍历，必须遍历的低 IO 优先级、内容变才重扫。
- **容器与保活**：临时文件放 `/tmp`，共享盘 `/root/data1` 只写最终结果与日志；不直接 kill 保活（由 worker/`ka.sh` 停启）；服务器重启即容器重启，由看板拉起。
- **组内他人服务器只读**：在跑实验须勾“已说好”才续租或关机；共用账号停作业前核对作业名、池与端口。仅 6 项授权例外（保活守护、借用 `borrow.py`、扫本地盘、临期强续、异常停机自动拉起、一次性目标池自动抢卡），条件与熔断见 [`docs/dev-workflow.md`](docs/dev-workflow.md#组内服务器例外与权限完整条款)与 [`docs/fleet.md`](docs/fleet.md)。
- **看板登录与权限**：一律登录，平台操作限管理员，公网还需 `public_ops` + `admin` 令牌（`users.can_ops`）；禁“本机即放行”；新路由入 `serve.ROUTES`；部署/推 worker/池管理限内网 `admin=True, lan=True`；凭据不落盘、不打印、不进 URL（令牌走 `Authorization` 头）。细则见 [`docs/dev-workflow.md`](docs/dev-workflow.md#组内服务器例外与权限完整条款)。
- **主备租约与测试隔离**：双看板仅持租约主节点主动动作，新动作过 `lease.need`/`lease.primary`（[`docs/deploy.md`](docs/deploy.md#主与备用服务租约)），租约损坏不自动抢；测试一律带 `LABMON_NO_NOTIFY=1 LABMON_NO_KEYCHAIN=1`，内网用 `LABMON_LAN=on|off` 指定。

## 公开仓库中的证据

Issue、PR、评论、源码、夹具与 CI 输出均公开可读。只提交合成复现或脱敏摘要（人名、账号、主机、地址、项目、路径均虚构）；严禁上传生产日志、原始截图、配置、私有报告编号及关联、令牌、私钥或受限研究材料。页面截图仅用离线合成预览；测试与 CI 不读生产配置/凭据、不打环境变量。

## 流程总览

[`docs/workflow.html`](docs/workflow.html) 概括工作流，不一致时以 `AGENTS.md` 与 `docs/dev-workflow.md` 为准；改工作流同提交更新并由落到 `main` 的 agent 核对。

## 项目介绍页

`help.js` 供 30 秒就地上手，[`docs/intro.html`](docs/intro.html) 给图文导览，`docs/*.md` 写权威规格。改可见功能或关键算法必核：**图文同更**（同步改 SVG 图元、文字与折叠数字，禁只改折叠文字）、**删旧控长**（改写要点或图示，禁追加补丁括号、`#NNN`、像素值或 CSS 补丁）。

## 事先同意的事与要等维护者的事

三类问题：**自己定**（客观可查证）、**按推荐先做**（主观/设计/界面/阈值，写推荐即做并在 PR 列出）、**必须等**（影响维护者用法的新增/改删/改配置，及安全类：真平台最后一步、借卡、超例外动他人机、删生产数据、改仓库/账号设置、`workflow` 本身）。推分支、开 PR、请审、离线测试、隔离清理、顺手修复 CI / 并行预检暴露的脆测试、审过且 CI 绿后 squash 合并、部署接管均事先同意。细则见 [`docs/dev-workflow.md`](docs/dev-workflow.md#事先同意的事与要等维护者的事)。

## 谁做什么、子 agent 怎么派

- **总控会话**（主 checkout）：只开单、定档合批、派工、转达批复（脱敏贴 Issue）、看简报与清已合并 PR 栏；不读整份代码、不改代码、不部署（第 0 档急修例外）。
- **等待与只读分诊**：后台挂 `python3 -I tools/issue_watch.py wait --reports-token ~/.config/labmon/reports.token`，加 `--reports-only` 只监听看板报告与漏分诊催办。新报告与外部 Issue 先派按需只读 Triage 子代理查重、核实、过范围门槛并落台账，无“必须等”项即按推荐自动推进。监听 GitHub Issue 时，`gh issue create` 后紧接 `issue_watch.py mark N`。
- **部署与兜底**：部署 agent 不在 worktree 派；兜底审查用全新子 agent（不给实现者结论）。
- **能力档位、brief 模板（含 返工熔断规则）、交接与二级操作**：见 [`docs/dev-workflow.md`](docs/dev-workflow.md#谁做什么子-agent-怎么派)与[`页面二级操作规范`](docs/dev-workflow.md#页面二级操作规范)（个人客户端的模型名与配额路由由维护者在本地私有配置维护，不入公开仓库）。

## 怎么测

全套测试和 `pre-pr` 快测默认 `--workers auto`。正整数 `LABMON_TEST_WORKERS` 优先，否则本机按 CPU 数减 2（最少 1、最多 6），CI 最多 4。定向测试默认串行。

```bash
python3.11 tests/run.py pre-pr                     # 开 PR / 推提交前一键预检（对齐 CI 门禁 + 全套棘轮，--ratchets-only 仅门禁）
python3.11 tests/run.py --size small,medium        # 日常快跑（自动隔离 LABMON_STATE 等）
python3.11 tests/run.py --size all                 # 全量回归
python3.11 tests/run.py sim --seeds 20 --steps 8   # 确定性多机不变量模拟
~/.local/bin/flake8 --select=F --max-line-length=200 labmon tools
python3.11 -I tools/type_gate.py all               # 类型门禁（pyright 零新增棘轮 + checkJs 零报错，CI 3.11 阻断）
```

- 推新提交后先查 `gh pr view <N> --json mergeable,mergeStateStatus`（冲突先变基），再前台 `gh pr checks <N> --watch` 等完（~5 分钟无 checks 即排查）。
- **脆测试顺手修**：CI 或并行 `pre-pr` 暴露与当前改动无关的脆测试（墙钟抖动、竞态、未隔离状态）时，不靠反复重跑凑绿。确认属测试本身不稳定后，无需请示，另开独立小 PR 修稳并同模式全仓扫查，严禁删测试或降低断言（细则见 [`docs/dev-workflow.md`](docs/dev-workflow.md#怎么测与离线预览)）。
- 编码代理与 CLI 严禁调用本机或无头浏览器；视觉验收由总控用内置浏览器或人工完成，验收后即停预览服并关闭内置浏览器会话。细则见 [`docs/dev-workflow.md`](docs/dev-workflow.md#怎么测与离线预览)。Bash 搜索计数用 `/usr/bin/grep`。

### 验收隔离与清理

写入类验收默认隔离（临时 `LABMON_STATE`/`LABMON_HOSTS`/`fixtures.board`），真机写入须先核互斥且不污染生产历史；本轮隔离测试项目与产物用完直接删除不走归档，真实项目与生产日志不动。细则见 [`docs/dev-workflow.md`](docs/dev-workflow.md#验收隔离与清理)。

## 部署到本机看板

**按批部署**（一批合完或约 2 小时一次；急修与严重 bug 当场部署；纯文档不单布）。仅主 checkout `main` 上的单个部署 agent 跑 `python3.11 -I tools/deploy.py`（自动清理已合分支/worktree，带 `deploy.token` 核对；退出码 0 报完成，1 查因或 revert，2 未动手先排障；远端模式见 [`docs/deploy.md`](docs/deploy.md#部署)）。其余子 agent 不连真机、不碰看板、不触发平台操作（仅设计调研可对每台自用机经 `lan.ssh_run` 单命令只读采样 1 次）。细则见 [`docs/dev-workflow.md`](docs/dev-workflow.md#部署到本机看板完整步骤)。

## 文档与提交

行为变更同 PR 更新受影响文档、删旧说法；一处写全，别处简述加链接。中文提交，做完即推 `origin`（`SmallSpider0/labmon-open`）。仓库不进 iCloud。[完整清单](docs/dev-workflow.md#文档与提交细则)。
