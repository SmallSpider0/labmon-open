# labmon

[English](README.en.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/Dashboard%20%26%20CLI-Python%203.11%2B-3776AB.svg)
![Worker](https://img.shields.io/badge/Worker-Python%203.8%2B%20stdlib-2EA44F.svg)
![Frontend](https://img.shields.io/badge/Web%20UI-Vue%203%20%2B%20TS-42B883.svg)

**实验室 GPU 调度与监控看板——让算力对使用者透明，调度、保卡、移池与自愈全自动闭环。**

![labmon 调度总览（离线合成预览）](docs/assets/overview-preview.png)

[图文指南](docs/intro.html)可离线打开，看板内也可从「使用说明」展开。仓库中的主机、人员、地址与项目均为示例。

- **多机与双池公平调度**：支持 CUDA、ROCm（需 `amd-smi` 完整进程查询）与 MPS 常驻机；同盘有权池自动联合，短时池两层防扩散与低沉没自动移池。
- **未来推演排期**：看板（`#/p/<id>`、总览 `#/`）结合进度、依赖、公平份额与租期预测完成时间；推演在独立进程中先排近期任务，再逐步细化远期排程。
- **Colab 与临时算力池**：`labmon colab host` 托管抢卡、Drive 授权与三段同步。单槽热卡失联时可[保卡重接并核对交付](docs/colab-pool.md#自动交付与抢救)。
- **平台托管与借用自愈**：按权限提供监控、预备续租、借还与自动抢卡，托管与借用归还全自动自愈；开通账号的组员机默认接入本人调度，可切回「仅监控」。
- **共享盘与成员配额**：按人统计共享盘用量、增量与冷数据，支持多用户登录隔离与按权限可见。
- **AI 实验助手协作**：配套 [lab-experiments](skills/lab-experiments/SKILL.md) skill，`labmon wait` 长轮询唤醒会话处理告警与结果。

看板服务常驻 Linux（含 WSL2，systemd 用户单元）或 macOS（launchd）。命令行经看板接口工作；远端部署、HTTPS、公网反代及冷备见[部署文档](docs/deploy.md)。用 `labmon host maint <主机>` 查看[主机维护](docs/workbench.md#主机维护)，加 `start` 开始排空；可选 [Windows 维护任务](docs/deploy.md#windows-维护任务)默认关闭。本项目采用 [MIT 许可证](LICENSE)，Copyright (c) 2026 SmallSpider0。

## 文档

| 要找什么 | 看哪里 |
|---|---|
| 一页图文介绍：架构配合、看板六图、告警处理与核心算法图解 | [docs/intro.html](docs/intro.html)（规则见 [AGENTS.md「项目介绍页」](AGENTS.md#项目介绍页)） |
| 新组员接入与 AI 一键上手指南 | [docs/onboarding.md](docs/onboarding.md) |
| 实验会话操作规程（接入、排队、暂停、告警、取结果） | [skills/lab-experiments/SKILL.md](skills/lab-experiments/SKILL.md) |
| 工作台、项目页、告警清单、掉线与租期、预备续租、借还 | [docs/workbench.md](docs/workbench.md)（[告警清单](docs/workbench.md#告警)） |
| worker：清单、资源提示、依赖、独占、准入、公平份额、推演 | [docs/worker.md](docs/worker.md) |
| 跨项目调度设计与分期记录 | [docs/scheduler.md](docs/scheduler.md) |
| 组内服务器、保活守护、平台操作、故障待修、借用、共享盘 | [docs/fleet.md](docs/fleet.md) |
| 快照与状态字段、登录/令牌与路由权限 | [docs/schema.md](docs/schema.md) · [docs/api.md](docs/api.md) |
| 看板部署、远端模式、CA、公网入口、主备租约与冷备 | [docs/deploy.md](docs/deploy.md) |
| SCM 平台接口与配置示例 | [docs/platform_scm.md](docs/platform_scm.md) · [monitor.toml](examples/monitor.toml) · [hosts.toml](examples/hosts.toml) |
| 外部/合作者提 PR 指南 | [CONTRIBUTING.md](CONTRIBUTING.md) |
| 开发规则、唯一实现表与设计维度 | [AGENTS.md](AGENTS.md) · [docs/dev-workflow.md](docs/dev-workflow.md) · [docs/interactions.md](docs/interactions.md) · [docs/workflow.html](docs/workflow.html) |
| 唯一实现表（按域拆页） | [docs/concepts.md](docs/concepts.md)：[core](docs/concepts/core.md) · [access](docs/concepts/access.md) · [worker](docs/concepts/worker.md) · [fleet](docs/concepts/fleet.md) · [pool](docs/concepts/pool.md) · [colab](docs/concepts/colab.md) · [ui](docs/concepts/ui.md) |

## 安装

首次自建看板：克隆仓库，Python ≥ 3.11 下执行 `python -m pip install -e .`，复制修改 `examples/hosts.toml`，执行 `labmon user person <人员名>`、`labmon user add <账号> --person <人员名> --admin` 与 `labmon service install`。通用 SSH 调度无需配置 SCM。

客户端和看板需 Python ≥ 3.11（客户端零第三方运行时依赖，支持离线 wheel）；远端 worker 仅需 Python ≥ 3.8 标准库。新组员完整接入见 [onboarding.md](docs/onboarding.md)，客户端分发与 `labmon update` / `labmon skill sync` 见 [api.md「客户端分发」](docs/api.md#客户端分发)。

快速安装：登录后在「我的账号 → 账号与安装」复制 AI 上手指令或一键安装命令；装完运行 `labmon login` 和 `labmon host list` 核对权限。用 `labmon host list --json` 查看 `public_root` / `project_root`，`labmon project init <主机或池> demo` 建目录。任务用 `$LABMON_PROJ`、`$LABMON_PUBLIC/{datasets,weights,envs}`，跨机共享看 `$LABMON_SHARED`（[任务目录](docs/worker.md#共享盘)）。

**配套 skill**：安装脚本随 CLI 自动同步（覆盖 Claude Code、Codex、Antigravity、Cursor）；新装客户端后跑 `labmon skill sync`，`labmon wait` 更新时发出 `skill_updated`。也可软链：

```bash
mkdir -p ~/.agents/skills ~/.claude/skills
ln -s /path/to/labmon/skills/lab-experiments ~/.agents/skills/lab-experiments
ln -s /path/to/labmon/skills/lab-experiments ~/.claude/skills/lab-experiments
```

## 用法

主机配置 `~/.config/labmon/hosts.toml` 可用 `LABMON_HOSTS` 覆盖（[示例](examples/hosts.toml)）。`labmon queue new pool <list> --project P` 自动联合同盘有权池（跨盘用 `pool:<id>`，指定子集用 `domain --pools A,B`，见[联合清单](docs/worker.md#同盘联合清单)）。一篇课题一个项目，根目录放 `monitor.toml`（[示例](examples/monitor.toml)）。

```bash
# 登录、配置与项目同步
labmon update                                  # 从看板更新命令行
labmon login                                   # 登录签发令牌；--admin 申请 1h 管理员令牌
labmon check -c monitor.toml [--probe]         # 校验配置（--probe 打印探针规格 JSON）
labmon status | disk | records                 # 查进度、磁盘、记录（加 --json 输出原始数据）
labmon project list [--json] | init shared01 [项目] | archive|restore <id>
labmon project push -c monitor.toml            # 登记/推送配置（改 [[hosts]]/[[queues]] 加 --admin）
labmon collect -c monitor.toml | render -c monitor.toml
labmon wait -c monitor.toml [--job 任务] [--take]  # 长轮询等告警或任务完成

# worker、算力池与临时指令
labmon worker start|status|stop srv-a          # 启查停 worker
labmon worker add pool[:<id>] ROOT JOBS --project <id>
labmon worker fit srv-a 任务名… | fit srv-a ROOT JOBS --list --project P | limit srv-a heavy=2 | rm srv-a ROOT JOBS
labmon pool expand --preview | pause pool:lab --minutes 30 --allow proj-a --reason "腾空四卡" | resume pool:lab
labmon pause <项目> [--until 11-10] [--now] [--host srv-a] | resume | focus <项目> --until … | unfocus | drain|undrain srv-a
labmon pause <项目> --host colab:<池主> --until +3h   # 仅暂停本池抢卡与派单，同范围用 unpause 恢复
labmon disk migrate-preview | public --json

# 组内服务器、公告、维护与冷备
labmon host list | return <id> [--now] | restore <id> | maint <id> [start|schedule|cancel|finish|reset]
labmon borrow <组内服务器> [--until "明天 18:30"] [--for a1]
labmon fleet [status <id>] | probe <id> | boot [id] | import <id> <Json>
labmon announce ls [--all] [--json] | add --level warn --body "清理共享盘" --duration 4h --scope pool:lab | rm <id>
labmon escalate open|resolve|list --project ID
labmon notify test [--user 账号] [文字]
labmon service install | server maint 30m|18:30|off | server lease [--take | --release] | server restore <备份>
labmon backup pull --to 看板地址 [--ca 证书] | schedule --to … | list | make
labmon secret set|rm platform [--user 账号]

# Colab 多池与 Drive 同步
labmon colab pools [--json]
labmon colab drive-login [--client-file <JSON>] [--no-browser] [--logout|--status]
labmon colab drive-setup --pool colab:<池主> [--pool-root <目录>] [--json]
labmon colab host token --pool colab:<池主> --save | install | status | uninstall | run
labmon colab drive ls colab:maple --public --category datasets --json
labmon colab drive push colab:bay --public datasets/orbit-v2 ./orbit-v2
labmon colab drive submissions colab:bay --json | publish colab:bay datasets/orbit-v2 --from mira
labmon colab drive ls|push|fetch colab:<池主> …
labmon queue new colab:<你的账号> jobs.txt     # 已有队列用 labmon queue add；冷启动预约撤单用 queue rm --cancel-reservation
labmon colab keepalive -s <会话> --pid N [--project P --host-id H] | stop -s <会话> | sync | drive-cleanup | cleanup <host_id> | relay …
```

`labmon --help` 列出全部子命令。

## 结构

<details>
<summary>展开完整目录与模块说明</summary>

```
labmon/__main__.py          命令行入口
labmon/config.py            读写 monitor.toml 与主机清单（HOSTS_LOCK）、时刻解析、PORT 与 STALE_S
labmon/storage.py           命名存储域、成员目录绑定与公共资源根解析
labmon/caps.py              主机能力模型、FEATURE_NEEDS、host_tags 与标准夹具 CAP_PROFILES
labmon/link.py              传输适配层（SSHLink / AgentLink / PushLink）
labmon/util.py / state.py / snapshot_owner.py / store.py / records.py
labmon/health.py            持续异常、掉线、换容器与租期判定
labmon/lan.py               共用 SSH 长连接、内网判定与并行探测
labmon/probe_source.py / probe.py  远端探针（Python 3.8 标准库）
labmon/domain/              纯计算：project_view / host_access / user_view / fleet_{jobs,lifecycle,quota,recovery,renew}
labmon/plan_view.py         看板计划投影、短窗回退与排期选版
labmon/collect.py / overview.py / worker_history.py
labmon/web_assets.py        模板、词典与静态资源（tools/gen_web_meta.py --check 校验）
labmon/page.html / overview.html / overview_js/ (含 help.js) / types/ / web_boot.js / common.js
web/                        Vue 3 + TypeScript + Vite + Vitest 渐进式岛屿前端（含 src/api/client.ts）
labmon/web_dist/            预构建产物：共享 v2-runtime.js + v2-log / v2-disk / v2-people / v2-overview / v2-project / v2-ops / v2-colab
labmon/serve.py / http_contract.py / http_views.py / http_project_views.py
labmon/maintenance.py / users.py / deploy.py / service.py / push.py / escalate.py / announcements.py
labmon/hostmaint.py / winmaint.py / maint.py / projects.py / projsync.py
labmon/client.py / dist.py / api.py / failures.py / waits.py / lease.py / backup.py / hostcheck.py
labmon/labmon_worker.py / labmon_agent.py / labmon_ephemeral.py  执行器、出站 Agent（常驻自动更新）、临时接入
labmon/agent.py / exthost.py / ephemeral.py / colabpool.py / queuectl.py
labmon/colab_pool/          Colab 多池：card_lifecycle（显式状态机）、dispatch_queue（异步派发）、
                            slot_reap（完成槽单事务收敛）、pool_cache（按池分域缓存）、
                            sharing / drive_plan / sync / guard / billing / grab / views（docs/concepts/colab.md）
labmon/worker/              独立执行器（Python 3.8 标准库）：pure / osutil / ops / common / queue / disk / amd /
                            measure / keepalive / deps / sched / plan_view / migrate（低沉没自动移池）/
                            forecast/（前沿、求解器与常驻推演进程）/ core / fit / cli
labmon/workerctl.py / renew.py / depchain.py / borrow.py / pool.py / joint.py
labmon/fleet.py / fleetview.py / fleetops.py / fleetgrab.py / fleetboot.py / platform.py / disk.py
labmon/fleet_probe.sh / fleet_guard.sh
labmon/colab_auto_sync.py / colab_cli.py / drive_oauth.py / colab_drive.py / colab_drive_setup.py
labmon/colab_kernel.py / colab_kernel_ledger.py / colab_kernel_runtime.py  本机受管控制内核、台账与隔离执行
labmon/colab_drive_sync.py / colab_host.py / colab_host_guard.py / colab_vm_guard.py
labmon/colab_host_acks.py / colab_sync_receipts.py / colab_launch.py / colab_relay.py
tools/complexity_gate.py / gate_base.py / import_graph.py / type_gate.py  复杂度、导入图与类型门禁
tools/deploy.py             本机/远端部署，核对 worker、推演、异常和页面（docs/deploy.md）
tools/issue_watch.py / tx/ / wsl/
```

页面与告警只认统一快照（[docs/schema.md](docs/schema.md)）。新增队列两步：在 `probe.py` 登记 `QUEUE_ADAPTERS`，在 `collect.py` 登记 `QUEUE_PARSERS`；现有 `gpu_queue` 格式见 [docs/worker.md](docs/worker.md#进度行)。

</details>

## 测试

```bash
python3.11 tests/run.py pre-pr          # 提交前离线预检（含全套棘轮与文档预算 tests/test_doc_budget_ratchet.py）
python3.11 tests/run.py --size all      # 全量并行回归，串行加 -j 1
python3.11 -I tools/type_gate.py all    # 类型门禁（pyright + checkJs）
python3.11 -I tools/complexity_gate.py  # 函数复杂度增量门禁
cd web && npm run typecheck && npm test # Vue 3 类型检查与 Vitest 单测
```

测试结构见 [docs/workbench.md「测试」](docs/workbench.md#测试)，开发规范见 [AGENTS.md](AGENTS.md)；CI 在 Linux 上跑同类检查。

## 参与开发（仅提 PR）

外部或组内合作开发者走「Fork/分支提 PR + 过 Codex 审查」，先读 [CONTRIBUTING.md](CONTRIBUTING.md)；合并与部署统一由维护者处理。内部总控与部署流程见 [AGENTS.md](AGENTS.md) 与 [docs/dev-workflow.md](docs/dev-workflow.md)。
