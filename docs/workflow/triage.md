# 总控、分诊、角色档位与 brief 模板

返回 [`docs/dev-workflow.md`](../dev-workflow.md) · [`AGENTS.md`](../../AGENTS.md)。本页供总控（`coordinator`）与分诊子代理（Triage）按需查阅。

## 谁做什么、子 agent 怎么派

### 总控职责

主会话（主 checkout 中和维护者对话的总控会话；worktree 会话与子 agent 均不是）只做总控：开 Issue、定档合批、派子 agent、转达批复摘要（去掉私人部署与研究信息，标“维护者已定”，原话留私有会话）、读简短报告、PR 合并后清理已合并 PR 栏。不读整份代码与日志，不自己改代码或部署（第 0 档急修例外）。

### 总控的等待、按需只读分诊与报告生命周期

- **常驻后台监听（启动/重启/恢复必检）**：总控应在主 checkout 后台常驻挂起 `python3 -I tools/issue_watch.py wait --reports-only --reports-token ~/.config/labmon/reports.token`（仅监听生产报告与催办，不读写 Issue 已见列表、不自动回写 `fixed`），或省略 `--reports-only` 同时轮询 GitHub Issue 与看板报告（输出不重定向，默认每 5 分钟轮询，任一路网络失败不影响另一路，满 1 小时往 stderr 提示），以第一时间唤醒分诊新 `bug` 报告，缩短从用户上报到发现现网 P0 回归的盲区时间。**后台进程随会话/服务端重启必然清空，总控每次启动、重启或上下文压缩恢复时必须立刻检查并重新拉起 `issue_watch.py wait`**（已有活跃实例时会以退出码 4 提示，必要时用 `--replace` 切换）。首次运行记现有 Issue 为已见、待处理报告照报；未见过但已关的 Issue 或已处置报告直接记为已见。提交超 15 分钟未分诊再次唤醒（同号冷却 30 分钟）。双路模式下每轮幂等把“以 completed 关闭”的单号交看板，关联报告自动推进为已修复。
- **令牌异常与退出码**：报告令牌无效/过期/作用域不够（退出码 4）时不重试，打完本轮新条目后以**退出码 3** 退出，由维护者按 [`docs/api.md`「问题报告」](../api.md#问题报告)重建令牌。退出码 0 时先重挂再处理新条目；非 0 或 Traceback 时不重挂，先查原因。
- **单实例排他锁**：`wait` 对 `<stem>.wait.lock` 加非阻塞排他锁（复用 `worker.osutil.lock_file`）。已有活跃实例时默认报 PID 并以**退出码 4** 退出；加 `--replace` 或检测到孤儿进程时校验命令行后发送 `SIGTERM` 并等待最多 3 秒接管。新条目在 `stdout` 刷新后再写 `seen`，接管不吞通知。
- **按需只读分诊（Triage）**：捕获新报告或非维护者新 GitHub Issue（如 `needs-triage`）时，先派按需只读 Triage 子代理（单条或整批审完即回收）执行 4 步核查：
  1. **三处查重**：查公开仓库 open / 近期 closed Issue 与在途 PR；查私有台账 `python3 -I tools/issue_watch.py triage find <关键词>` / `list`；同批互查归并。
  2. **事实核实**：总控先在看板「记录 → 问题报告」或 `/records.json?cat=report`（管理员 `client.token`，不用 `admin.token`；`labmon records` 不含报告）取脱敏必要上下文，Triage 只读核验代码与文档。
  3. **范围门槛裁决**：对照 [`AGENTS.md`「沟通与主动推进」](../../AGENTS.md#沟通与主动推进)边界与效率红线（不接代码同步、环境管理、源码快照/哈希、版本服务或池内实验依赖编排）。
  4. **五态裁决与两处落账**：
     - `ACCEPT_AUTO`（属实 bug、摩擦、文案纠错及无「必须等」项的第 1–3 档改进）→ 脱敏开单（必要时打 `from-experiment`）、看板回执 `accepted --issue N`，直接按推荐自动派工推进，合并部署后统一汇报。
     - `ACCEPT_NEED_APPROVAL`（含「必须等」项）→ 不自动开工，整理摘要/建单等维护者拍板（建单写 `accepted --issue N`，未建单先保持待处理）。
     - `DUPLICATE` → 不建新单，看板回执 `duplicate --issue N`（新证据脱敏追加原单）。
     - `OUT_OF_SCOPE` / `WONTFIX` → 不建公开单（外部 Issue 礼貌说明边界后关），回执同名状态。
     - `NEED_INFO` → 挂起待补证，回执 `need_info --note "缺什么"`。
  - 看板回执：`labmon report triage <编号…> <状态> [--issue N] [--note "一句话"]`；私有台账：`python3 -I tools/issue_watch.py triage add` 写入 `$LABMON_STATE/issue_watch/triage.jsonl`（不入库、不公开）。公开 Issue/PR 禁写报告编号与报告人；拦截项留痕并向维护者做一行简报。
- **报告生命周期**：待处理 → 已采纳 → 已修复 → 已部署 → 已完成（中途可结束为重复/超出范围/暂不做/待补充；唯一状态在 `records.REPORT_TRIAGE`）。`--reports-only` 模式下合并关单后手动跑 `labmon report fixed N --token-file ~/.config/labmon/reports.token`；部署核对通过后脚本把此前已修复推进为已部署并静默通知项目会话（`not planned` 或重开不自动动）。部署结论列出超 15 分钟未分诊明细并默认退出 1（`--allow-pending-reports` 仅放行此项）。已完成由管理员手标。
- **直达实验会话提醒**：需要向指定活跃项目的实验会话发送即时提醒并唤醒 `labmon wait` 时，直接使用 `labmon tell <project> <msg>`（`POST /api/admin/tell`）；`labmon announce` 仅用于面向人的横幅/CLI 公告，不拿 `announce` 替代项目会话直发消息。
- **自己开的 Issue 不报**：监听 GitHub Issue 时，`gh issue create` 后紧接 `python3 -I tools/issue_watch.py mark N`。常用辅助：`seen`、`forget N…`、`wait --every 秒`、`wait --replace`、`triage add/list/find`。

### 角色与能力档位表

定义与具体商业模型和客户端无关的 4 档能力分级（维护者可在本地私有配置维护具体模型与配额路由，不入公开仓）：

| 角色 | 建议能力档位 | 分工与说明 |
|---|---|---|
| 分诊子代理（Triage，按需只读） | **轻量只读与机械执行** | 复杂查重或灰度边界可升常规档；审完即回收 |
| 机械活、查状态、纯文档（第 1 档） | **轻量只读与机械执行** | 低风险任务 |
| 部署（每批一个） | **轻量只读与机械执行**（脚本）/ **常规实现与修小阻塞**（手工） | 主 checkout 跑脚本；跑不了才升档手工走七步 |
| 总控（`coordinator`） | **常规实现与修小阻塞** | 开单、定档合批、派工、转达批复与读简报，不改代码不部署（急修除外） |
| 修小阻塞（1–2 处明确修法） | **常规实现与修小阻塞** | 原实现者在热缓存中当场修；已停则新开小修 agent |
| 第 1–2 档、常规第 3 档、按定案实现 | **常规实现与修小阻塞** | 常规行为修改、页面功能与测试补齐 |
| 复杂第 3 档、第 4 档设计与实现、疑难 bug | **深度推理与核心设计** | 调度、保活、借用、平台操作、跨主机与契约；极难设计或红队可启用最高推理档 |
| 主审与独立兜底审查 | **独立复核与主审** | PR 主审交 GitHub Codex；兜底用全新子 agent（第 2 档/纯文档常规档，第 3–4 档深度档） |

**选型守线**：维护者显式指定优先；缺失时选最接近档位（等距取低）并在 brief 注明；第 4 档遇瞬时错误优先重试，不静默降级；brief 注明目标子模块，等 CI/主审用单条阻塞命令，合并后及时回收子 agent。

### brief 模板、工作区隔离与交接

brief 只填**本单增量信息**，常驻红线以锚点短引用替代，不重复抄写 `AGENTS.md` 全文（控制在 8 行内）：

```text
工作单元：Issue #N[, #M]（第 X 档）｜worktree：<路径>｜分支：<分支名>
检查点：设计说明 / PR + CI 绿 + 请审 / 合并｜档位/选型：<能力档位，回退时写原因>
已知/已排除：<总控已确认事实或无>
红线锚点：用中文回复与汇报；守 AGENTS.md「沟通与主动推进」「审查要点」（返工熔断/双侧硬停/红队 0 P0+0 真实业务 P1/线上 P2）、pre-pr 与测试先拆、禁调浏览器、范围门槛。
按需必读：docs/concepts.md（唯一实现表）；改前查目标子模块；gh issue create 后跑 issue_watch.py mark N；所有 Issue/PR/提交号从 gh 输出复制。
```

- **部署 agent 不在 worktree 派**（直接在主 checkout 派工，不加 worktree 隔离）；直接提交 `main` 的改动仍在 worktree 改完推 `origin main`，由部署 agent 收尾。
- **兜底审查用全新子 agent**：只给 PR 号与档位，不给实现者结论。
- **交接与续用**：停在检查点时在 Issue 评论写目标、最新决定、已验证证据与剩余工作；不在调试半途交接。仅在热缓存未过期（不停顿）时复用同一 agent：第 3 档不停、第 4 档设计后接着实现、本轮审查阻塞当场修；停顿较久后的一两处明确小阻塞改派新小修 agent。
- **汇报要求**：子 agent 只报要点（PR、结果、偏离处、按推荐先做的决定、待定问题），不贴大段代码与日志。
