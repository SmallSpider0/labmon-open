# 运维、授权例外、测试与部署细则

返回 [`docs/dev-workflow.md`](../dev-workflow.md) · [`AGENTS.md`](../../AGENTS.md)。本页供涉及组内机权限、测试/CI/离线预览、隔离验收与部署的任务按需查阅。

## 组内服务器例外与权限完整条款

[`AGENTS.md`「只守真会出事的规则」](../../AGENTS.md#只守真会出事的规则)规定“组内别人的服务器只读”，在跑实验须勾“已说好”才续租或关机；共用账号停作业前核对作业名、资源池与端口。以下 6 项是经维护者明确授权的唯一例外：

1. **保活守护**：开启守护、未借用且无平台操作时，若至少两轮有效探测间隔 ≥ 10 分钟、各 GPU 利用率持续为零，只有在 `fleet_guard.sh` 现场复核容器、进程出生时钟、唯一保活进程组及 GPU 无其他负载后，才可经配置保活脚本停用户自开空转保活并改由看板拉起；无法核实归属则告警，其他进程只读。
2. **借用（`borrow.py`）**：用户勾“已和这人说好”后才拉起 worker，仅用于本人项目。仅限 GPU 空闲且只有 `ka.sh` 管保活，或对方轻用（各项低于 `[fleet] share` 且另勾“也借”）时可借。借前核对保活进程组（`kacheck`）；还时只停自己 worker/占位/`ka.sh` 并只删 `/tmp/labmon` 与临时指令；可对确定的保活看门狗 `SIGSTOP` 并在还时校验 PID/启动时刻 `thaw`（持平时不持文件锁时不暂停）。
3. **扫本地盘路径**：随常规探测 `LABMON_SCAN` 执行，仅 `sh`/`find`/`awk` 只读元数据，`nice -n 19` + `ionice -c3`，限时 60s（超时标“没扫完”），根盘新写涨过 64 MiB 且间隔 ≥ 1 小时才重扫，仅回传前三级目录前 30 项；对方在跑实验照扫，借用中不扫（[fleet.md「本地盘」](../fleet.md#本地盘)）。
4. **临期强制续租保卡**：`[fleet] auto_renew` 默认关；开启后覆盖组内机（可按 `lease_end` 期号豁免「本期不续」）。到期前 `force_warn_min`（默认 60 分钟）预警；距到期 `force_renew_min`（默认 30 分钟）仍未续且未豁免时，仅主节点且登录态有效才强续并记 `auto_force_renew`（自用/借用机拉 worker，他人机只拉保活并通知）；登录态失效绝不自动填验证码/登录，立即紧急告警；同期号最多 1 次，失败即熔断。
5. **平台异常停机自动拉起保卡**：`[fleet] auto_recover` 默认关；开启后覆盖未关机且有有效 `clone` 的受管机（支持单台豁免）。SSH 连续失联满门槛（≥ 2 轮且 ≥ `auto_recover_min`，默认 3 分钟）时，仅主节点、无在途平台操作且登录态有效下只读核对（有 `known_id` 优先单次 `roles(known_id)`，停机后再查列表排替代作业）：
   - **故障待修轻巡检**：确认原作业运行/排队标 `platform_fault` 后，开启且未豁免有克隆的主机约 60s 轻巡检（公用池优先，单轮最多 2 台，第 2 台前留拟人间隔；拉起即让出 `op` 锁），其余维持 `auto_recover_cool_min`（默认 30 分钟）长冷却；人工核对/解故障/取消豁免仅清冷却及未提交失败记录，不清已提交硬熔断。
   - **提交前退避/候补与提交后硬熔断**：通过克隆、配额、公用池严格余量 `check_spec(strict=True)` 与借用期校验后，先落盘 `phase="submitting"` / `submit_sent=True` 再调 `cli.submit()`；提交前瞬态错误 2m→5m→10m 最多 3 次，满卡候补 2/3/5/5/5/10m（最长 30 分钟，期间暂缓借用自动归还）；已提交除非明确返回 `Refused`，任何异常/重启/切主一律硬熔断绝不重提并推紧急告警。登录失效绝不借道登录。
6. **一次性目标池自动抢卡与跨池先开后停**：默认关且无任务零巡检；仅具平台操作权管理员可建一次性 `migrate`/`open` 任务（`overview/fleet/grab.json`，1–5 档有序目标池、不含源池）：
   - **共享轻巡检**：单轮共享 1 次 `cli.pools()`，最多精查 `MAX_SPECS_PROBES_PER_TICK = 3` 个池 `cli.specs()`（按 LRU 防饥饿；拟命中低档/低优前若高档未查先补查），严求 `quantityAvailable >= need_gpus`、可调度且 `queueNum == 0`；整池无 1 卡零排队才冷却，单轮最多执行 1 项并复用 `op.json` 锁，连错 3 次非满卡熔断暂停。
   - **先开后停、阶梯升级与实验红线**：先提新单、确运行、通 SSH、两阶段登记并交接保活/worker，停旧前二次复核新旧状态后方停旧；默认跳过在跑实验/未识别进程，仅显式绑原作业 ID 与持有人的强停授权可放行；阶梯升级闭环转 `done` 后在原子事务内续挂更优档位，**所有自动续挂子任务强制 `force_ack=false`**。禁借用中机、升格常驻/共有池成员及多角色模板。
   - **配额、防重与主备保护**：仅同配额类且活跃占用 `> 0` 旧作业允许扣旧；提交前持久化 `submit_sent=True` 硬熔断，结果未知转 `needs_reconcile` 绝不重提；停旧失败转 `cleanup_failed` 保留双机不续挂；`lease_owner` 变更暂停全部待抢任务并冻结在途记录；成功一次永久出队。

**看板登录与公网许可细则**：内网沿原规则；公网还需管理员的 `public_ops` + `admin` 令牌（统一经 `users.can_ops`，默认关，降级清，设置入口仅内网或本机命令行）。禁“本机即放行”；新路由登记 `serve.ROUTES`（平台操作/借还 `admin=True, ops=True`）；7 天曲线 `GET /fleet/<id>.json` 经 `users.need_holder` 鉴权；部署、worker 推送与池管理限 `admin=True, lan=True`。口令、设置码、令牌与会话原文不落盘、不打印、不进日志或 URL（令牌走 `Authorization` 头）。

**主备租约细则**：双看板同时跑时，仅持租约节点执行采集、写 worker 输入、平台操作、改 worker、借用与通知；新动作必过 `lease.need` / `lease.primary`（[`docs/deploy.md`](../deploy.md#主与备用服务租约)）。租约损坏不自动抢，由维护者 `labmon server lease --take`。

---

## 怎么测与离线预览

```bash
python3.11 tests/run.py pre-pr                     # 开 PR 前一键预检（空白/全套棘轮/Ruff F/type_gate/py38_smoke/快测）
python3.11 tests/run.py pre-pr --ratchets-only     # 仅跑空白、全套棘轮、Ruff F、type_gate 与 py38_smoke
python3.11 tests/run.py --size small,medium        # 日常快跑（自动隔离 LABMON_STATE 等）
python3.11 tests/run.py --size all --slowest 20    # 全量回归并打印最慢 20 项
python3.11 tests/run.py sim --seeds 20 --steps 8   # 确定性多机调度不变量模拟
ruff check labmon tools
python3.11 -I tools/type_gate.py all               # 类型门禁（pyright + checkJs）
```

- **本地预检 `pre-pr`** 先查工作区和暂存区空白，再并行跑全尺寸棘轮、架构与编码检查、Ruff F（缺失回退 flake8）、pyright、checkJs 和 Python 3.8 冒烟。自动补齐本机工具目录并要求 tsc。锁定版原生 tsc 走 CPU 槽，其余重型 Node 工具互斥。通过后快测只排除本轮成功报告中的精确用例 ID，独立快测仍跑全部 small、medium。附加目标单独跑。
- **历史耗时** 多进程默认读取 `tests/ci_timings.json`，按组从重到轻分给最空的槽。快照只收录至少 0.10 秒的用例 ID 和秒数，保留两位小数。`--timings` 可指定报告或映射。损坏或缺失时按文件大小和尺寸估算，入选集合不变。默认按类归组，有模块夹具时整模块同槽。仅无自定义共享夹具的类可显式声明 `CI_SPLIT_BY_METHOD = True`。
- **测试隔离与并发**：`--workers auto` 默认取 `LABMON_TEST_WORKERS` 或本机 `CPU-2`（1–6，CI ≤ 4）；定向测试默认串行，`-j 1` 复现。运行器隔离 `LABMON_STATE`/`LABMON_HOSTS` 并置 `LABMON_NO_NOTIFY=1`、`LABMON_NO_KEYCHAIN=1`、`LABMON_LAN=off`、`LABMON_FAKE_DISK_FREE_GB=200`，单片独享临时目录与进程组。支持 `--timings`、`--worker-timeout`、`--report`、`--summary-md`、`--slowest`、`--disable-resource`、`--include-unclassified`。
- **PR 状态与前台等 CI**：开 PR 或推新提交先查 `gh pr view <N> --json mergeable,mergeStateStatus`（冲突则先变基，解过冲突须复审）；再前台 `gh pr checks <N> --watch` 等完。推完约 5 分钟仍 `no checks reported` 立即排查，不干等。
- **脆测试顺手修（无需请示）**：单跑 `-j 1` 核归属；确属墙钟抖动、竞态、未隔离或顺序耦合且与当前改动无关时，不重跑凑绿、不混入功能 PR，直接另开独立小 PR 修稳（改用 CPU 时间、事件同步、完全隔离），`/usr/bin/grep` 扫同模式隐患一并修，禁删测试、加 `skip` 或放宽断言。
- **CI 并行门禁** PR 的 3.11 快测 2 路、慢测 4 路，每路 4 个进程，页面任务显式设 `LABMON_PAGES_WORKERS=3`，按账本分组并行。本地默认单进程，可设正整数指定并发上限。仅快测首片跑 20 种子模拟，仅慢测首片安装并强制运行类型反例。静态门禁、前端和 Python 3.8 冒烟并行。推 main 或手动运行加测 3.12、3.13，各一路快测和慢测。
- **汇总与排障** `tests (3.11)` 和 `worker-py38` 仍为必需检查。汇总在上游失败时也运行，逐片取最新轮，核对提交、版本、计划、独立发现全集及执行结果。缺片、混轮、漏跑、重复或取消均阻断。摘要列出从创建到汇总的墙钟估算、首批排队、最长作业和测试阶段、慢测、夹具与未归因时间。PR 超过 150 秒标黄、180 秒标红。观察期仅告警，仓库变量 `CI_SLA_STRICT=1` 时首轮 PR 超 180 秒阻断，重跑不计入硬门禁。
- **Windows 边界**：无需借道 WSL `/mnt/<盘符>`；原生跑 `ruff check labmon tools` 与涉及单测（改页面跑 `tests.test_pages`），Linux 全量由 CI 兜底。确需 WSL 复现请放原生 ext4 目录。
- **公共夹具与页面测试**：多机场景复用 `tests/scenario.py` `World` 或 `tests/fixtures.Hosts`，大结构回归用 `tests/golden.py` `assert_golden`（`LABMON_UPDATE_GOLDEN=1` 更新）。改页面跑 `tests.test_pages`（快照在 `tests/pages/snapshots.py`，断言在 `tests/pages/checks/`）。
- **SVG 防拉伸门禁（CI 阻断）**：`preserveAspectRatio="none"` 的 `<svg>` 禁嵌 `<text>`/`<tspan>`/`<circle>`/`<ellipse>`，内部带可见描边图形必声明 `vector-effect="non-scaling-stroke"`（由 `tests/pages/check.js` 与 `tests/test_ui_assets.py` 双校验）。
- **视觉验收与禁调浏览器红线**：编码代理与 CLI 严禁拉起本机 Chrome、Chromium、Safari、Playwright 或任何无头浏览器。视觉验收由总控通过客户端内置浏览器（或人工）检查 `tests/pages/preview.py` 合成离线预览（桌面宽屏、375 像素窄屏、控制台，涉及身份时三种 `--as` 全看），步骤见 [`tests/pages/README.md`](../../tests/pages/README.md)。截图不进分支。
- **用完即清理**：先关本任务开的预览标签与内置浏览器会话（如终止完工的 `browser` 子代理），再停后台 `preview.py`，严禁残留堆积；验收结论注明清理状态，中断残留写入交接。Bash 搜索计数用 `/usr/bin/grep`。

### 验收隔离与清理

- **写入先隔离**：默认用临时 `LABMON_STATE`、空/测试 `LABMON_HOSTS` 与 `tests/fixtures.py` `board`；确认服务/任务日志、事件、用量与历史只写测试环境（macOS 服务日志不随 `LABMON_STATE` 变，须打桩或单独隔离）。
- **真机写入前提**：使用测试专用登记、清单、状态、日志与用量路径；先核与生产 worker 设备互斥且生产采集不混入历史；不能确保隔离时生产只做获准只读核验。生产安全与权限审计照常保留。
- **测试项目直接删除**：收尾并撤登记停实例后，直接删除本轮且归属明确的隔离测试项目、状态与产物，不走归档；报告清理结果。真实项目照常归档；生产共享日志、用量和审计不在清理范围，也不加通用删改接口。历史已归档测试项目另列清单核范围后再确认处理。

---

## 部署到本机看板完整步骤

按批部署（一批合完或约 2 小时且 `main` 有新提交时）；急修与严重 bug（起不来、挡住实验或跑错）当场部署；纯文档不单布。

每批按[角色表](triage.md#角色与能力档位表)派**单个**部署 agent 在主 checkout `main` 上执行（带 `~/.config/labmon/deploy.token`，`LABMON_TOKEN` 优先）：

```bash
python3.11 -I tools/deploy.py
```

脚本拉取 `origin/main` 后自动执行本地分支与 worktree 轻量清理（`git fetch --prune`、`git worktree prune`，安全删除已无远端跟踪或已合入 `origin/main` 的非活跃本地分支，异常不阻断），执行手工七步中除核对 HTML 外的六步，输出 ≤ 15 行结论与「问题报告」状态行。退出码：
- **0**：核对全过；按提示手做 HTML 核对（改 `workflow.html`/`intro.html`）或页面模板内置浏览器核验并确认清理标签/会话，报完成。
- **1**：部署做了但有核对未过（查 ✗ 项原因，或因本批引入则 `git revert` 推 `main` 重跑；补拉起失败主机记在 `deploy_pending.json` 下次续拉；未分诊报告超 15 分钟也会退出 1，补回执后复核）。
- **2**：未动手即停（环境带测试变量、不在主 checkout `main`、有脏改动、平台操作等满 30 分钟、非快进、缺/错令牌、远端拒收）；排障后重跑（`--wait 分钟` 延等待）。

看板在常驻机时走远端模式（`~/.config/labmon/deploy.toml`），回退笔记本时走本机模式（[`docs/deploy.md`](../deploy.md#部署)）。脚本本身跑不了时升常规档按[手工七步](../deploy.md#手工部署脚本跑不了时)执行。其余子 agent 严禁连真机、碰看板、在主 checkout pull 或触发平台操作。

### 设计调研自用机只读采样例外

设计调研 agent 查 CPU 配额、共享盘延迟等现场数据时，可对每台**自用**主机最多只读采样 1 次：仅经 `lan.ssh_run`（先 `lan.check` 确认内网）；一条命令打包全部只读查询；禁遍历目录、读写压测、动进程、碰 worker/保活；禁连借来的与组内他人服务器；结果贴调研评论不再重采。
