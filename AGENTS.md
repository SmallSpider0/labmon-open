# AGENTS.md

高频硬红线与索引（≤ 16,000 B）。细则 [`docs/dev-workflow.md`](docs/dev-workflow.md)；唯一实现 [`docs/concepts.md`](docs/concepts.md)；17 维 [`docs/interactions.md`](docs/interactions.md)；导览 [`README.md`](README.md)；流程图 [`docs/workflow.html`](docs/workflow.html)。

## 合作开发者模式（仅提 PR）

外部/组内合作者走「仅提 PR + 过 Codex 审查」，先读 [`CONTRIBUTING.md`](CONTRIBUTING.md)：守本文件红线，**跳过** `issue_watch.py`、直推 `main`、`gh pr merge`、`deploy.py`，不连真机与看板。

## 这个仓库是什么

labmon：实验室 GPU 服务器调度与监控，含看板（`labmon serve`）、worker（`labmon_worker.py`）、组内机管理与 `skills/lab-experiments/`。配置 `~/.config/labmon/hosts.toml`；状态 `~/.local/state/labmon/`（测试隔离 `LABMON_STATE`）。各项目只写 `monitor.toml`。

## 语言

- 回复、文档、注释、页面文字一律用中文（标识符、命令、路径保留原文）；续接后仍用中文，brief 写“用中文”。
- 页面提到某人用“这人”或名字，不用他/她。
- **文案克制、去 AI 味**：直白短句，禁套话、多余解释、像素断点与内部细节。
- **避免滥用下拉框**：2–5 个互斥选项用 `.seg` 或单选胶囊，禁原生 `<select>`；动态长列表（≥ 6 项）复用 `filterMenu`（> 8 项带搜索），时刻类留紧凑控件。
- **抽屉单一职责**：具名入口开独立抽屉，禁借综合设置抽屉滚动凑合；外提设置项同步拆分并移除原区块（[`gui.md`](docs/workflow/gui.md#页面二级操作规范)）。

## 沟通与主动推进

总控与子 agent 共守；开始、续接或压缩后先读本节与 Issue 最新批复。

- **说人话**：先给结论与影响，再给证据与下一步。
- **带着判断合作**：先核事实、现有实现与 skill 分工；前提不成立直说并推荐，授权内自己推进。
- **沿流程追根因**：从入口追到状态、权限、生命周期、页面、文档与测试；连带缺口一并修，超范围拆单。
- **先参考成熟项目**：第 3–4 档新功能/架构/调度/异构/权限/重要交互，先调研开源实践写借鉴与取舍（[`interactions.md`](docs/interactions.md#先参考现有成熟项目设计)），不引重型依赖。
- **范围门槛与效率优先**：只负责算力调度、监控、告警与权限；代码/环境/数据/实验依赖由实验会话沿 SSH 与共享盘完成。不平台化文件传输、环境/代码版本管理、源码快照/哈希或池内依赖编排；跨职责须经维护者确认。
- **算力透明化、免人工操作**：调度、抢卡、保卡、移池与自愈等算力细节尽量全自动闭环，让用户只管跑实验；仅会致资金/数据/他人实验损失的高危动作保留人工确认，并明示原因与操作人。
- **做到验收与交接**：跨阶段任务用 Goal（或 Issue 检查点）管到部署与验收；brief 与交接必带本节链接及目标、决定、证据与剩余工作。

## 怎么开发

总控按风险定 0–4 档，拿不准往高放；超档写一句再升档（只升不降），批内升档拆出单走。细则 [`dev-workflow.md`](docs/dev-workflow.md#开发分档合批与兜底完整细则)。

| 档 | 适用 | 步骤 | 谁做 |
|---|---|---|---|
| **0 急修** | 维护者明说，或**自动 P0 快轨**（现网阻塞实验/看板不可用/持续算力或数据损失）：① 刚上线回归且 3 分钟未看清根因或修复 >30 行，**优先 `git revert`**；② 根因明确且单点修 ≤30 行 | **止血（3–5 分钟）**：worktree 回滚或单点改 → 失败单测 + `ruff`/`py38_smoke` + 最小定向测 → 快合或直推 `origin main` → 立刻部署；**补账**：记 `hotfix` Issue，后续 PR 补防复发单测、全仓扫查与复核（回滚则另开 PR 重做） | 对话会话或急修代理（总控例外） |
| **1 直接提交 main** | 文档措辞、补测试、单点小修、点名纯视觉调整 | worktree 改 → 测（视觉跑 `tests.test_pages` + 预览）→ 推 `origin main` → 随下批部署 | 按角色表选 |
| **2 小改** | 局部页面/交互 bug、告警文字，<100 行；可合批（≤4 单、≤300 行） | 核实 → 贴“根因 + 改法”（不等）→ 每单 1 提交 → PR → 审查 → 合并 → 进部署批 | 按角色表选 |
| **3 标准** | 1–2 模块行为改动、新功能（显示数据变化） | 核实 → 贴涉及维度设计说明 → 无“必须等”即实现 → PR → 审查 → 合并 | 同一 agent 做到底 |
| **4 核心** | 调度、保活、借用、平台操作、跨主机、契约、方向与布局 | 17 维设计说明 → 只等“必须等”，其余按推荐先做 → 实现 → PR → 审查 → 合并 | 设计者接着实现；正交拆小 PR |

- **worktree / PR**：一单元一 worktree/分支/PR（第 3–4 档一单一 PR）；主 checkout 只放 `main` 用于部署；PR 逐单写 `Closes #N`。第 1–2 档遇系统欠账先最小改动修齐，架构扩展另拆 follow-up。
- **开 PR 前门禁**：统一跑 `python3.11 tests/run.py pre-pr`，并核：
  1. **文档五件套**：行为/交互/权限变动核 `docs/workbench.md`、`docs/api.md`、`docs/intro.html`、`help.js`；入口/模块核 `README.md`。
  2. **上游集成单测**：消费 `_host_entry()`、`collect()` 等补真实上游构造器断言（配置/快照等价），不只用 mock dict。
  3. **判定与能力棘轮**：概念判定变动全仓 `/usr/bin/grep` 清残余；主机新功能声明 `FEATURE_NEEDS` 并过 `tests/test_caps_ratchet.py`。
  4. **测试与条件先拆**：继承 `SmallTest`/`MediumTest`/`LargeTest`，单方法 ≤ 60 行，过 `tests/test_suite_ratchet.py`。`labmon/` 新函数超限、存量超限函数加深或明显恶化先拆，见[审查清单](docs/workflow/review.md#审查清单18-条)。文件长度只提示。
- **报问题与工作流**：实验会话用 `labmon report` 上报，不改 `main`、不绕开。改工作流打 `workflow` 标签并守[`改工作流三条铁律`](docs/dev-workflow.md#改工作流三条铁律)。

## 审查要点

先核范围门槛。各档 PR（含纯文档）主审交 Codex；约 30 分钟无果或失败时派全新子 agent 按[审查清单](docs/workflow/review.md#完整审查清单与兜底审查流程)兜底。

- **请审纪律**：协作者同仓非 Draft PR 由 `.github/workflows/codex-auto-review.yml` 与 `checks` 并行自动发单行 `@codex review`（同 `head_sha` 去重，半成品开 Draft）；不再常规手发，前台等结果。仅未自动触发、外部 PR 或限额恢复时单发仅含 `@codex review` 的评论（正文/普通评论禁写带 `@` 的 codex）。无冲突变基且 `git range-diff` 不变可免重审。
- **同模式全仓扫查**：P1/P2 属实先 `/usr/bin/grep` 扫全仓同类修齐并补失败测试，复审写检索范围；不属实写依据，不降需求不关测试。
- **线上 Codex**：R1 遇权限/安全、数据损坏或低成本真实 P2 仍在当前 PR 修完推 R2；阻塞用户体验的 bug 若 0 P0/0 真实 P1 且 CI 全绿，仅剩非安全/非损坏的高成本或边缘 P2 可拆 follow-up 并在 PR 标单号与影响后直接合并部署止血。极冷门/过度防御或 R2 无 P0/真实 P1 的非同类 P2 逐条说明结论，免推 R3。
- **返工熔断**：仅 P0/真实业务 P1 屡次未清、返工引入新 P0/P1 或同模式多轮复现时熔断（纯非同类 P2 不触发）。总控拦推送，实现者停手交复盘、全仓清盘表与全量测试，按[四选一](docs/workflow/review.md#完整审查清单与兜底审查流程)达 0 P0 + 0 真实业务 P1 后推送终审；理论 P2 拆单或说明不做。
- **合并与清理**：`main` 要求 PR + 1 Approve + `tests (3.11)` / `worker-py38` 全绿（推 `main`/手动加测 3.12、3.13）；审过且全绿、意见已回后管理员跑 `gh pr merge <N> --squash --delete-branch --admin`（fork 不带 `--delete-branch`），回收 worktree 并查同批冲突。
- **8 项清单**：先例与 17 维/性能、唯一实现表（另读 `docs/concepts.md`）、同提交删旧、文档五件套与图文同更/删旧控长、测试与先拆、硬约束与 GUI 铁律、PR 正文、能力棘轮（[`review.md`](docs/workflow/review.md#审查清单18-条)）。

## 一个概念只有一处实现（硬约束）

1. **先找现有实现**：改前 `/usr/bin/grep` 搜同义函数/字段/文案；[`docs/concepts.md`](docs/concepts.md) 所列概念只能复用，不另写。
2. **不够用就扩展**：加参数或拆共用，只差一条件也合并。
3. **同提交删旧**：路由/字段/分支/文档/测试一起删；仅补不出来的历史数据暂留兼容并标“何时可删”，登记[`现有的兼容代码`](docs/concepts.md#现有的兼容代码)，动附近代码顺手 `/usr/bin/grep -rn '可删' labmon`。
4. **前端同理**：双页共用进 `labmon/common.js`，同类文案唯一函数。
5. **改完自查**：提交前复搜，新复用概念同步补入主表与域子页。导入图、函数复杂度、文档预算共用[静态门禁入口](docs/concepts/core.md#c252)。

## 只守真会出事的规则

不写防御性代码，但以下红线一条不破：

- **平台与验证**：SCM 像人操作（不连刷、共用账号留一登录）；验证页面不点真平台最后一步。
- **SSH 与扫盘**：SSH 共用长连接、多文件单连接打包；能用 `statvfs` 不遍历，低 IO 优先级、内容变才重扫。
- **容器与保活**：临时放 `/tmp`，共享盘 `/root/data1` 只写结果与日志；不直接 kill 保活；容器重启由看板拉起。
- **组内他人机只读**：在跑实验须勾“已说好”才续租/关机；共用账号停前核作业名/池/端口。仅 6 项例外（保活守护、借用、扫本地盘、临期强续、异常停机拉起、一次性自动抢卡），见 [`ops.md`](docs/workflow/ops.md#组内服务器例外与权限完整条款)。
- **看板登录与权限**：全登录；平台操作限管理员，公网另需 `public_ops` + `admin` 令牌（`users.can_ops`）；禁“本机放行”；新路由入 `serve.ROUTES`；部署/推 worker/池管理限 `admin=True, lan=True`；凭据不落盘不打印不进 URL。
- **租约与测试隔离**：仅主节点主动动作，新动作过 `lease.need`/`lease.primary`（[`deploy.md`](docs/deploy.md#主与备用服务租约)），损坏不自动抢；测试带 `LABMON_NO_NOTIFY=1 LABMON_NO_KEYCHAIN=1` 与 `LABMON_LAN=on|off`。
- **最小推送原则**：增改 `service.notify` 须过三问准入（无真实算力/费用/数据损失、无需立刻手动操作或页面/会话已够用则禁接手机推送）；恢复/完成/回执/建议类必标 `severity="info"`；周期 `tick()` 禁裸调无去重推送（[`review.md`](docs/workflow/review.md#最小推送门禁)）。

## 公开仓库中的证据

Issue、PR、评论、源码、夹具与 CI 输出均公开可读。仅用合成复现或脱敏摘要；严禁上传生产日志、原始截图、配置、私有报告编号、令牌、私钥或受限研究材料。截图仅用离线合成预览；测试不读生产凭据、不打环境变量。

## 流程总览

[`docs/workflow.html`](docs/workflow.html) 概括工作流，不一致时以 `AGENTS.md`、`docs/dev-workflow.md` 与 `docs/workflow/*.md` 为准；改工作流同提交更新。

## 项目介绍页

`help.js` 供 30 秒上手，[`docs/intro.html`](docs/intro.html) 给图文导览，`docs/*.md` 写权威规格。改可见功能或关键算法必核：**图文同更**（同步 SVG 图元/文字/折叠数字）、**删旧控长**（禁追加补丁括号、单号、像素值或 CSS 补丁）。

## 事先同意的事与要等维护者的事

三类：**自己定**（客观可查证）、**按推荐先做**（设计/界面/阈值/重构/CI 门禁，直接推进并在 PR 列出，不反复请示）、**必须等**（真平台最后一步、超例外动他人机、删生产数据、改账号/仓库安全设置、实质破坏用法）。推分支、开 PR、请审、离线测试、隔离清理、脆测试小 PR、审过合并、部署接管与**0 档自动 P0 快轨止血部署**均事先同意。细则 [`dev-workflow.md`](docs/dev-workflow.md#事先同意的事与要等维护者的事)。

## 谁做什么、子 agent 怎么派

- **总控会话**（主 checkout）：只开单、定档合批、派工、转达批复（脱敏贴 Issue）、看简报与清已合并 PR 栏；不读整份代码、不改代码、不部署（急修例外）。
- **等待与分诊**：总控后台常驻 `python3 -I tools/issue_watch.py wait --reports-token ~/.config/labmon/reports.token`（仅监报告加 `--reports-only`）；后台进程随会话/服务端重启清空，**启动、重启或恢复后须立刻检查重挂**防 P0 盲区。新报告/外部 Issue 先派只读 Triage 查重核实落账，无“必须等”按推荐推进；开单后接 `issue_watch.py mark N`。给指定项目实验会话发即时提醒并唤醒 `labmon wait` 用 `labmon tell <project> <msg>`（不拿面向人的 `labmon announce` 公告替代）。
- **部署与兜底**：部署 agent 不在 worktree 派；兜底审查用全新子 agent（不给实现者结论）。
- **档位、brief 与交接**：见 [`triage.md`](docs/workflow/triage.md#谁做什么子-agent-怎么派)（个人模型名放本地私有配置，不入公开仓）。

## 怎么测

全套与 `pre-pr` 快测默认 `--workers auto`（`LABMON_TEST_WORKERS` 优先，本机 `CPU-2` 限 1–6，CI ≤ 4），多进程按历史耗时均衡，定向串行。

```bash
python3.11 tests/run.py pre-pr                     # 预检快测跳过本轮已过棘轮（--ratchets-only 仅门禁）
python3.11 tests/run.py --size small,medium        # 日常快跑
python3.11 tests/run.py --size all                 # 全量回归
python3.11 tests/run.py sim --seeds 20 --steps 8   # 多机不变量模拟
ruff check labmon tools                           # 本地 pre-pr 缺 Ruff 时回退 flake8 F 类
python3.11 -I tools/type_gate.py all               # 类型门禁（pyright + checkJs）
```

- 推后先查 `gh pr view <N> --json mergeable,mergeStateStatus`（冲突先变基），再前台 `gh pr checks <N> --watch`。
- **脆测试**：确认属抖动/竞态/未隔离后，无需请示另开小 PR 修稳并同模式扫查，禁删测试或降断言。
- **禁调浏览器**：编码代理与 CLI 禁呼本机/无头浏览器；总控内置浏览器或人工验收后即停预览服并关会话。Bash 计数用 `/usr/bin/grep`。细则 [`ops.md`](docs/workflow/ops.md#怎么测与离线预览)。

### 验收隔离与清理

写入默认隔离（临时 `LABMON_STATE`/`LABMON_HOSTS`/`fixtures.board`），真机写入先核互斥；本轮隔离测试项目用完即删不归档，真实项目与生产日志不动。细则 [`ops.md`](docs/workflow/ops.md#验收隔离与清理)。

## 部署到本机看板

按批部署（约 2 小时或一批合完；急修/严重 bug 当场；纯文档不单布）。仅主 checkout `main` 上的单个部署 agent 跑 `python3.11 -I tools/deploy.py`（带 `deploy.token`；0 完成、1 查因/revert、2 未动手先排障；远端见 [`deploy.md`](docs/deploy.md#部署)）。其余子 agent 不连真机不碰看板（调研可对自用机 `lan.ssh_run` 单命令只读采样 1 次）。细则 [`ops.md`](docs/workflow/ops.md#部署到本机看板完整步骤)。

## 文档与提交

行为变更同 PR 更新受影响文档、删旧说法；一处写全，别处简述加链接。中文提交，做完即推 `origin`（`SmallSpider0/labmon-open`）。仓库不进 iCloud。细则 [`dev-workflow.md`](docs/dev-workflow.md#文档与提交细则)。
