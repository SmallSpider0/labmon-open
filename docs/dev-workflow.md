# 开发工作流操作手册

本文承接 [`AGENTS.md`](../AGENTS.md) 的常规操作总览与分档规则，重型按需细则已按角色拆入 `docs/workflow/`：

| 子页 | 适用角色与内容 |
|---|---|
| [`docs/workflow/triage.md`](workflow/triage.md) | 总控等待、按需只读分诊（Triage）、报告生命周期、角色与能力档位表、brief 模板与交接 |
| [`docs/workflow/review.md`](workflow/review.md) | 自动请审机制与去重、返工熔断与红队复核、分支保护与合并、审查清单（1–8 条） |
| [`docs/workflow/gui.md`](workflow/gui.md) | GUI 防按钮墙与防表单摊平 5 条铁律、浮窗/抽屉与确认规范 |
| [`docs/workflow/ops.md`](workflow/ops.md) | 组内服务器 6 项例外与权限条款、主备租约、测试/CI/离线预览、验收隔离、部署与自用机只读采样 |

面向外部/组内合作开发者见 [`CONTRIBUTING.md`](../CONTRIBUTING.md)；唯一实现表见 [`docs/concepts.md`](concepts.md)；17 维清单与设计模板见 [`docs/interactions.md`](interactions.md)；流程图见 [`docs/workflow.html`](workflow.html)。

---

## 改工作流三条铁律

1. **能写进 `pre-pr` 门禁的，不写长段文字叮嘱**：正文只留一行入口与阻断条件。
2. **改写取代追加（Replace-not-Append）**：规则正文只写“现在怎么做”，禁追加单号/日期补丁括号；单次偶发事故不入常驻 `AGENTS.md`。
3. **严守体积预算与按需拆分**：主文件只放高频约束与目录，专题细则下沉子页。[文档预算表](../tests/test_doc_budget_ratchet.py)统一按 UTF-8 字节检查。常驻入口、主索引和工作流页先提醒，超过上限才阻断。概念子页从 80,000 B 起提醒，达到 96,000 B 列出较大章节，编号、链接与唯一实现仍须通过。

## 静态质量门禁

- 依赖环禁止扩大或合并，分层违规边和 pyright 指纹只减不增，已覆盖模块不得退出检查。文件长度只提示。
- [函数复杂度](../tools/complexity_gate.py)按 [审查清单第 5 项](workflow/review.md#审查清单18-条)检查 `labmon/` 的增量。用 `python3.11 -I tools/complexity_gate.py --base origin/main` 复现。基准依次取 `--base`、`LABMON_COMPLEXITY_BASE`、`GITHUB_BASE_REF` 指定的分支或默认主线，按共同祖先比对。缺少基准时复杂度只自检并提示，现有架构、类型诊断和文档硬门禁照常运行。

---

## 开发分档、合批与兜底完整细则

定档由总控凭 Issue 正文定，拿不准往高一档放。实现者发现超档时在 Issue 写一句再升档（只升不降）；批内有要升档的拆出单走。

| 档 | 适用 | 步骤 | 谁做 | 兜底 |
|---|---|---|---|---|
| **0 急修** | ① 维护者在场明说“这里修、不走工作流”；② **自动 P0 极速止血快轨**（纳入事先同意）：现网出现实锤阻塞用户跑实验 / 看板不可用 / 持续算力或数据损失的 P0 回归，按两条并列路径止血——**快速回滚优先**：刚上线提交引发且 3 分钟内根因未完全看清或修复 > 30 行时，优先直接 `git revert <commit>`；**单点急修**：根因 100% 明确且单点小修 ≤ 30 行 | **先止血（目标 3–5 分钟上线）**：worktree 回滚（`git revert` 优先）或单点改 → 复现失败单测 + `ruff`/`py38_smoke` + 最小受影响定向单测 → 管理员快合或直推 `origin main` → 立刻按[部署步骤](workflow/ops.md#部署到本机看板完整步骤)上线止血（不等全量云端 CI 与多轮 Codex）；**后补账**：上线后紧接补记/关联 `hotfix` Issue，并在后续 PR 补全永久防复发门禁单测、同类全仓扫查与事后 Codex 复核（回滚路径另开 PR 从容重做） | 对话会话或急修代理（总控例外） | 止血最小回归 + 部署核对；**事后补账**：补记 `hotfix` Issue 并开后续 PR 补防复发单测、全仓扫查与 Codex（或兜底）复核 |
| **1 直接提交 main** | 文档措辞、补测试、明显单点小修、维护者点名的纯视觉小调整 | worktree 改 → 测（视觉跑 `tests.test_pages` + 总控[离线预览](workflow/ops.md#怎么测与离线预览)）→ 推 `origin main` → 随下批部署 | 按[角色表](workflow/triage.md#角色与能力档位表)选 | 测试、离线预览（改数据/交互的不算此档） |
| **2 小改** | 局部页面/交互 bug、告警文字；不动契约与核心逻辑；每单 <100 行 | 逐个核实 → 每单写“根因 + 改法”（不等）→ 每单 1 提交 → PR → [审查](workflow/review.md#完整审查清单与兜底审查流程) → 合并 → 进部署批 | 按角色表选 | `tests.test_pages`、离线预览；超档拆出 |
| **3 标准** | 1–2 模块行为改动，或页面新功能（显示数据变化） | 核实 → 贴设计说明（只展涉及维度）→ 无“必须等”即实现 → PR → 审查 → 合并 → 进部署批 | 同一 agent 做到底 | 设计说明贴 Issue，审查对照影响清单 |
| **4 核心** | 调度、保活、借用、平台操作、跨主机、数据契约；新功能方向与布局 | 17 维设计说明 → 只等“必须等”，其余按推荐先做 → 实现 → PR → 审查 → 修阻塞 → 合并 → 进部署批 | 设计者接着实现，不中途换人 | 全部防线 |

- **工作单元、worktree、合批与拆单**：
  - 一工作单元一 worktree、一分支、一 PR。批内最多 4 单、约 300 行，只合第 2 档改同组文件或同页面模块且无“必须等”项的；批内每单 1 提交带号，PR 给每个号各写关键字（如 `Closes #N, closes #M`），影响清单按 Issue 分节。
  - 日常单个 Issue 不为凑批而等；同块代码已有在途 PR 可并入。第 1–2 档返修遇系统欠账先最小改动修齐原需求，架构扩展另开 follow-up PR；若必须改核心契约则先升档。
  - 第 3、4 档一单一个 PR。跨多正交切面的第 4 档改动，优先按“底层唯一分类/权限 → 上层投影/界面”拆串联小 PR。
- **PR、设计说明与提问**：
  - PR 按模板填写，推提交与开 PR 前统一跑 `python3.11 tests/run.py pre-pr`。快测复用本轮棘轮结果，CI 独立核验分片全集，耗时超标先告警，见[测试与 CI](workflow/ops.md#怎么测与离线预览)。合并后进下一批部署；严重 bug 须当场部署的在 PR 正文写明。
  - 第 3、4 档设计说明按 [`docs/interactions.md`](interactions.md) 写，动笔前先做[成熟项目调研](interactions.md#先参考现有成熟项目设计)。只有“必须等”项停在检查点；提问一题一句、推荐放第一位。
- **主 checkout 只放 `main`**：不在其中切分支、改代码或留未提交改动，它只用于部署。直接提交 `main` 的小修与急修均在 worktree 改完推 `origin main`，再由部署流程拉入主 checkout。
- **实验会话报问题与常驻报告监听**：实验会话用 `labmon report` 提交（现象、证据、主机、时刻），不改 `main`、不绕开；总控后台常驻挂起 `issue_watch.py wait --reports-only`（或双路监听）及时唤醒分诊新 `bug` 报告，且后台进程随会话/服务端重启必然清空，启动、重启或上下文压缩恢复后须立刻检查并重挂，缩短从用户上报到发现 P0 的盲区时间（细则见 [`triage.md`](workflow/triage.md#总控的等待按需只读分诊与报告生命周期)）；开发接手先自行核实证据，实验会话的判断仅作线索。
- **`workflow` 标签**：改动 `AGENTS.md`、`CONTRIBUTING.md`、`docs/dev-workflow.md`、`docs/workflow/`、`docs/interactions.md`、`.github/` 或 `docs/workflow.html` 时打此标签。

---

## 审查与自动请审要点

完整条款、去重逻辑、返工熔断与 8 项审查清单见 [`docs/workflow/review.md`](workflow/review.md)。核心机制摘要：

- **自动请审**：协作者同仓非 Draft PR 开启或推新提交后，由 [`.github/workflows/codex-auto-review.yml`](../.github/workflows/codex-auto-review.yml) 自动发单行 `@codex review`（同 `head_sha` 去重，半成品先开 Draft）；编码 agent 不再常规手发。
- **令牌与原生设置**：仓库 Secret 配置 Fine-grained PAT `CODEX_REVIEW_PAT`（仅本仓、`Pull requests: Read and write`，默认有效期通常 90 天，到期前续期）；建议在 Codex 网页端关闭本仓原生 Automatic reviews，避免重复请审。
- **合并**：审过且 CI 全绿、0 P0、0 真实业务 P1、意见已逐条回应后，管理员执行 `gh pr merge <N> --squash --delete-branch --admin`（fork 不带 `--delete-branch`）。

---

## 流程总览、项目介绍页与三类问题细则

### 流程总览与项目介绍页维护

- **[`docs/workflow.html`](workflow.html)** 是概括工作流的一页流程图，随仓库分发。与规则文档不一致时以 `AGENTS.md`、`docs/dev-workflow.md` 与 `docs/workflow/*.md` 为准。改工作流的提交须同步更新并核对一致。
- **帮助文档三层分工**：
  - [`labmon/overview_js/help.js`](../labmon/overview_js/help.js)：30 秒就地上手，说明当前能做什么、从哪操作。
  - [`docs/intro.html`](intro.html)：随源码分发的用户图文导览，短要点 + 关键算法示意图 + 必要数字折叠；页头写“内容随当前源码版本维护”，禁写提交号、单号、像素值或补丁括号。
  - `docs/*.md`：权威完整规格书。
- 改用户可见功能或关键算法时同 PR 核对介绍页（纯内部重构免改）；按里程碑或季度随[兼容代码清理](concepts.md#现有的兼容代码)巡检整页图文与链接。

### 事先同意的事与要等维护者的事

设计说明与“根因 + 改法”评论里的问题分三类标明：

1. **自己定**：客观可查证事实（查代码/研究/实验能高把握确定），写证据与结论后继续。
2. **按推荐先做**：除「必须等」外的主观与设计问题（措辞、缺省值、阈值、估计公式、准入策略、页面布局与细节、实验会话可见的数据契约）。写推荐项即实现，在 PR 正文列出，维护者随时可改。
3. **必须等**：停在设计检查点等维护者拍板，不设超时自动通过；不依赖它的工作照做。

**事先同意、不用再问**：推分支、开 PR、在 Issue/PR 评论（含请审）、跑离线测试；顺手开独立小 PR 修稳确认与当前改动无关的脆测试（禁删测试或降断言）；按[验收隔离与清理](workflow/ops.md#验收隔离与清理)删除本轮隔离测试产物；CI 绿且审查通过后 squash 合并；由负责部署的 agent 按[部署步骤](workflow/ops.md#部署到本机看板完整步骤)部署并接管 worker；满足 0 档**自动 P0 极速止血快轨**条件的优先 `git revert` 回滚或 ≤ 30 行单点小修、快合或直推 `origin main` 与立刻部署上线止血（上线后紧接补账）；迁完旧数据后删兼容代码。

**要等维护者（必须等）**：
- 直接影响维护者用法：删改已有功能与操作、需要改写已有配置（`hosts.toml`、`monitor.toml`、清单写法）才能继续用、新功能要不要做。
- 安全类：真平台最后一步（续租提交、「登录并开始」等）、借卡、超[授权例外](workflow/ops.md#组内服务器例外与权限完整条款)动他人服务器、删生产数据、改仓库或账号设置（含开关 Codex）、改动工作流本身（`workflow` 标签）。

---

## 文档与提交细则

- 行为变更同 PR 更新受影响文档并删旧说法：`README.md`、`docs/workbench.md`、`docs/worker.md`、`docs/fleet.md`、`docs/schema.md`、`docs/scheduler.md`、`skills/lab-experiments/SKILL.md`；一处写全，别处一句话加链接。
- 增改 skill 前先看整体结构：高频红线放 `SKILL.md` 与 `colab.md` 开头「红线」，正文只补做法不堆砌。
- 可见功能或关键算法变更另更新 `docs/intro.html`（见上文三层分工）。
- 推送到 `origin`（`SmallSpider0/labmon-open`），中文提交，写清做了什么与为什么；仓库目录不进 iCloud。
