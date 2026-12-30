# 审查流程、熔断与 8 项审查清单

返回 [`docs/dev-workflow.md`](../dev-workflow.md) · [`AGENTS.md`](../../AGENTS.md)。本页供 PR 作者、兜底审查者与总控按需查阅。

## 完整审查清单与兜底审查流程

先核对改动是否符合 [`AGENTS.md`「沟通与主动推进」](../../AGENTS.md#沟通与主动推进)范围门槛：是否把 skill 已负责的实验工作做成平台服务；新增状态、配置与交互是否有必要性与效率依据。

**谁审**：各档 PR（含纯文档）主审交 GitHub Codex；约 30 分钟没结果或报失败时，总控按[角色表](triage.md#角色与能力档位表)派全新子 agent 独立兜底。

- **原生设置与误触发规避**：建议在 Codex 网页端关闭本仓原生 Automatic reviews（仅留响应 `@codex review` 的 Code review），避免重复请审（开关由维护者操作）。PR 正文与普通评论禁写带 `@` 的 codex 字样（会被误认作建环境任务）。
- **自动请审（[`.github/workflows/codex-auto-review.yml`](../../.github/workflows/codex-auto-review.yml)）**：协作者同仓非 Draft PR 开启、推新提交、重新打开或转为可审时，CI 与请审并行触发；半成品先开 Draft。
  - **权限与读写分离**：仅稀疏检出默认分支 [`tools/codex_auto_review.py`](../../tools/codex_auto_review.py)，绝不检出 PR head。仅放行同仓且作者为 `OWNER`/`MEMBER`/`COLLABORATOR` 的非 Draft PR。查询只用只读 `GITHUB_TOKEN`（actions/contents/issues/pull-requests: read）；发评前复核 PR 仍开放、非 Draft、资格与 `head.sha` 未变，才用 `CODEX_REVIEW_PAT` 发单行 `@codex review`。
  - **去重**：同一 PR 与 `head_sha` 串行执行；当前提交已有 Codex review、匹配 `codex-review-state` 或本轮单行请审评论即跳过；转为可审不重置同提交请审。
  - **`CODEX_REVIEW_PAT` 维护**：Fine-grained PAT，仅限本仓、权限仅需 `Pull requests: Read and write`；未配置或 fork PR 不可读时静默跳过（退出码 0）。默认有效期通常 90 天，到期前续期更新；报 HTTP 401/403 优先查过期或权限。
- **例外手动补发与免重审**：仅未自动触发、令牌待续期、非协作者外部 PR 或限额恢复时，CI 绿后单独发一条仅含 `@codex review` 的评论。无冲突变基且 `git range-diff <旧基>..<旧头> <新基>..<新头>` 显示 PR 改动不变时沿用原审查并留言说明；手工解过冲突或改动有变化须等自动复审。
- **如何算审过与前台等待**：Codex 对最新提交发出审查（或 👍 无意见、留言无问题）即算审过（👀 表示审查中）。前台运行 `python3 -I tools/pr_watch.py <PR号>` 等 CI 与自动请审（默认每 20s 查一次，最长 40 分钟，首次 CI 全绿后等审查 30 分钟，换提交重计；退出码 0 通过/已关、1 查询失败、2 需开发处理、3 需重查/兜底、4 单轮仍在进行；支持 `--all`、`--once`、`--json`）。仅当已核对无冲突变基（`range-diff` 不变）或极小微调提交无需重审、本轮未启动且此前已有无意见审查时，可显式传 `--allow-prior-clean-review` 在 CI 全绿后沿用前序净审放行（默认模式不放行，仅附提示）。
- **意见处理与返工熔断**：
  - **同模式全仓扫查**：P1/P2 属实先用 `/usr/bin/grep` 扫全仓同类调用、分支与文档，当前 PR 一次修齐并补失败测试，复审写明检索模式与范围。不属实写清依据，不降需求、不关测试、不绕约束。
  - **线上 Codex 的 P2 处置**：未触发熔断时，按风险与止血优先级处理：
    - **当场修完推 R2**：R1 发现涉及权限/安全绕过、数据损坏的 P2，或几行即可顺手修齐的高价值、低成本真实 P2，仍在当前 PR 修完推 R2。
    - **先合并部署止血**：修复阻塞用户体验的真实 bug（如影响实验提交、调度或看板可用性），在 0 P0、0 真实业务 P1 且 CI 全绿前提下，若 R1 仅剩不涉及权限/安全绕过、不涉及数据损坏的边缘或高成本 P2，可先开 follow-up Issue、在 PR 评论写明单号与剩余影响，直接合并并优先部署止血，后续补修。
    - **无需推 R3**：极冷门合成场景、过度防御建议，或 R2 已无 P0 和真实业务 P1 时剩余的非同类 P2，逐条在 PR 评论说明结论（不属实/过度防御不做/已拆 follow-up 附单号与剩余影响），无需推 R3。
  - **返工熔断触发条件**：仅 P0 或真实业务 P1 屡次未清、返工引入新 P0/P1，或连续多轮复现同模式缺陷时熔断（纯非同类 P2 不触发；按实际路径与后果判断，不按轮数硬停）。
  - **双侧硬停**：总控拦截继续点状 push 请审；实现者立即停手，提交根因复盘 + 按切面全仓 `/usr/bin/grep` 清盘表（核对唯一实现及配置/快照一致性）+ 本地全量测试结果。
  - **独立复核四选一**（清盘后按优先级选，无需本地 Codex CLI）：
    1. 有第二家模型 CLI/会话时，优先本地跨模型只读复核；
    2. 仅同模型时，新开零上下文只读会话/子代理，只给 `git diff origin/main...HEAD` 与本清单；
    3. 横跨 ≥ 3 个切面或改动过大时拆小 PR，先合底层契约再合上层接入；
    4. 人工按下方 1–8 条逐项核对 diff。
  - **推送门槛**：本地独立复核（红队）达到 **0 P0 + 0 真实可触发业务 P1** 即可推 GitHub 交 CI 和线上 Codex 终审。理论 P2 不反复返修，拆 follow-up 或记录不做过度防御的理由。
- **分支保护与合并**：`main` 禁直推/强推/删分支，要求 PR + 1 Approve + `tests (3.11)` 与 `worker-py38` 全绿（推 `main` 与手动运行加测 3.12、3.13；`enforce_admins: false` 不阻断管理员第 0/1 档直推）。Codex 审过（或兜底无阻塞）、CI 全绿、0 P0、0 真实业务 P1、意见已逐条回应后，管理员执行 `gh pr merge <N> --squash --delete-branch --admin`（fork 不带 `--delete-branch`），回收 worktree 并查同批其它开着 PR 是否冲突。

## 审查清单（1–8 条）

Codex（另读 `docs/concepts.md` 核第 2 条）与兜底审查共守。兜底审查先读 diff 与调用点（`/usr/bin/grep`），不通读全模块；第 4 档逐维核对影响清单。

1. **先例调研与 17 维影响/性能**：第 3–4 档设计说明是否按 [`docs/interactions.md`](../interactions.md#先参考现有成熟项目设计)写清查了哪些成熟开源项目、借鉴与取舍、守范围门槛。各维结论是否成立（最常漏多主机、真放行与推演）。第 17 维「性能」核最坏规模耗时与余量、缓存键防打穿、热路径回归用例及改前改后基准；调度/推演参考成熟算法；页面给出渲染耗时或载荷改前改后数字。批内 PR 逐单看是否需升档。
2. **唯一实现表**：读 [`docs/concepts.md`](../concepts.md)，`/usr/bin/grep` 查有无第二份实现（同义函数、字段、文案）；新复用概念是否补入主表与对应域子页。
3. **旧做法同提交删旧**：路由、状态字段、页面分支、文档段落与测试一并删除；暂留兼容代码写明何时可删并登记 `docs/concepts.md#现有的兼容代码`。
4. **文档五件套**：同 PR 更新受影响文档并删旧。可见行为、交互或权限变动核 `docs/workbench.md`、`docs/api.md`、`docs/intro.html`、`labmon/overview_js/help.js`；入口、部署、上手或顶层模块变动核 `README.md`。文案克制去 AI 味、不暴露实现细节。对 `docs/intro.html` 分两项核对：
   - **图文同更**：改架构、UI 表单/入口、核心算法或状态机时，同步更新 SVG 图元、图注与折叠数字，禁只改折叠文字留旧图。
   - **删旧控长**：改写要点或图示并删旧说法，禁同段追加补丁括号、单号、像素值或 CSS 补丁。
5. **测试、防膨胀棘轮与函数增量复杂度**：
   - **失败测试与上游集成**：新用例在旧代码失败（用临时 detached worktree 验，不用 `git stash`）；跨模块消费 `_host_entry()`、`collect()` 等补真实上游构造器集成断言（含配置态与快照态分类等价性）；跨主机用 `World` 或 `fixtures.Hosts`；改页面补快照与断言。
   - **4 条写法约定**：① 表驱动 `subTest` 优先；② 复用 `tests/scenario.py`（`World`）、`tests/fixtures.py`、`tests/worker/helpers.py`、`tests/golden.py`（`assert_golden`）与 `tests/sim/`；③ 禁墙钟耗时断言与 `time.sleep` 协调，阻塞必带 `timeout`；④ 改写被缓存读的 JSON 一律用 `state.write_atomic` 或 `fixtures.touch_changed`。
   - **三尺寸、7 项棘轮与三测试缝**：新测试继承 `SmallTest`（2s）/ `MediumTest`（15s）/ `LargeTest`（60s，标 `REQUIRES`）；新 `def test_*` ≤ 60 行；过 `tests/test_suite_ratchet.py`（7 项指标只降不升）；优先用时间缝（`labmon/util.now()` / `fixtures.Clock`）、缓存写缝、`LABMON_FAKE_DISK_FREE_GB`。测试/源码新增行比 > 2 或方法超 60 行须在 PR 写理由。
   - **条件先拆**：`labmon/` 按函数计圈复杂度 CC、仓库认知复杂度 Cog、控制流嵌套、有效逻辑行 LLOC。依次超过 10、15、3、80 提醒。新函数任一前三项超过 15、25、5，或 LLOC > 150 且前三项之一超过提醒线，先拆再提交。平铺数据声明不计行。
   - **存量修改**：超限函数不恶化可过。新增 ≤ 20 有效行、不加深、ΔCC ≤ 1 且 ΔCog ≤ 2 的小修只提醒。超限时加深嵌套、ΔCC ≥ 3 或 ΔCog ≥ 5 任一命中即阻断，其余增量只提示。高嵌套、多职责函数先拆职责再加逻辑。
   - **限期豁免**：只适用于复杂度。在 [EXEMPTIONS](../../tools/complexity_gate.py) 登记规则（`new` 或 `growth`）、文件、限定函数名、四项最大值、理由、责任人、到期日，通常不超过 30 天。即使函数未改，超额、过期、目标消失或已降至硬阈值内均失败。
6. **硬约束与 GUI 防反弹铁律**：[`AGENTS.md`「只守真会出事的规则」](../../AGENTS.md#只守真会出事的规则)与[授权例外和权限](ops.md#组内服务器例外与权限完整条款)一条不破；涉及页面交互/表单须同时过[`docs/workflow/gui.md`](gui.md) 5 条铁律；涉及手机推送须过下方[最小推送门禁](#最小推送门禁)。
7. **PR 正文**：含档位、独立 `Closes`、按单分节影响清单、“按推荐先做的决定”（不混入“必须等”项）。
8. **主机能力与 `FEATURE_NEEDS`**：新增或扩展主机功能须在 `labmon/caps.py` `FEATURE_NEEDS` 声明所需能力与不支持原因（`supports`）、补 `CAP_PROFILES` 矩阵断言、页面展示不支持原因，且过 `tests/test_caps_ratchet.py`（白名单外禁增旧谓词）。

### 最小推送门禁

新增或修改 `service.notify` 调用时，审查逐条核对：

1. **三问准入**：① 不推是否会导致真实算力/费用/数据损失；② 接收人此刻能否且必须立刻手动操作；③ 页面或会话提示是否不足以替代推送。三问全成立才准接手机推送，任一不成立禁接。
2. **信息类禁冒充 `warn`**：恢复通知、完成回执、进度与建议类必显式标 `severity="info"`，禁沿用默认 `warn` 绕过 `include_info=False`。
3. **周期推送必去重与冷却**：周期 `tick()` 禁裸调 `notify()`，须具备持久化去重或冷却窗口，并配“连续两轮不重推”单测。

发现影响清单缺维度或警示例子时在审查评论提出，由实现者补入 `docs/interactions.md`。

**审查之后**：未触发熔断的阻塞修复先补旧代码失败测试再改，推后等 CI 与自动复审；仅兜底审查且动到核心逻辑（准入/推演/内存判定/平台操作/时刻解析）时另派全新子 agent 复核。未采纳小建议记入原 Issue 检查点，供后续 PR 顺手带走。
