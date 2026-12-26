# labmon

[English](README.en.md)

labmon 帮实验室统一调度和监控 GPU 实验。[图文指南](docs/intro.html)可下载后离线打开，登录看板也能从「使用说明」展开。

- **项目看板**（`#/p/<id>`）按项目展示时间线、进度、等待原因和预计完成时间。
- **工作台**（`#/`）汇总告警、项目与调度。点「主机」「算力池」「共享盘」或「记录」看明细。「算力池」可切换共有池和共享主机。
- **服务器端 worker** 按主机检查资源、公平调度项目队列并保活。常驻机支持 CUDA、ROCm、MPS。ROCm 需 `amd-smi` 支持完整进程查询。
- **组内服务器管理**按权限提供监控、平台续租和借还功能。SCM 长任务提单时会提示租期风险，排队和运行中同步提醒项目主人与实验会话。开通账号的组员机默认接入本人调度，可切回「仅监控」。

看板服务可常驻在 Linux（含 WSL2，systemd 用户单元）或 macOS（launchd）。命令行通过看板接口工作；远端部署、HTTPS、公网反代及冷备见 [部署文档](docs/deploy.md)。仓库中的主机、人员、地址和项目均为示例。

本项目采用 [MIT 许可证](LICENSE)，Copyright (c) 2026 SmallSpider0。

用 `labmon host maint <主机>` 查看[主机维护](docs/workbench.md#主机维护)，加 `start` 开始排空。可选的 [Windows 维护任务](docs/deploy.md#windows-维护任务)默认关闭。页面入口由 PR2 跟进。

## 文档

| 要找什么 | 看哪里 |
|---|---|
| 一页图文介绍：labmon 是什么、各部分怎么配合、看板上各块的意思、告警该怎么办，关键算法的示意图（只概括，以下面各文档为准） | [docs/intro.html](docs/intro.html)；维护规则见 [AGENTS.md「项目介绍页」](AGENTS.md#项目介绍页) |
| 新组员接入与 AI 一键上手指南（向管理员要什么、怎么交给 AI、管理员要做的、AI 上手指令原文） | [docs/onboarding.md](docs/onboarding.md) |
| 接入一个项目、排队、暂停、看告警、取结果（给实验会话的操作规程） | [skills/lab-experiments/SKILL.md](skills/lab-experiments/SKILL.md) |
| 看板服务与命令、工作台各块、项目页各块、告警清单、掉线与租期、预备续租、借用与归还 | [docs/workbench.md](docs/workbench.md)（告警清单在 [这里](docs/workbench.md#告警)） |
| worker：命令、清单写法、资源提示、占位、依赖、独占、秒崩修复缓冲期、准入与公平份额、预计时长、推演、临时指令、单元申请 | [docs/worker.md](docs/worker.md) |
| 跨项目调度的设计与依据、分期、改动记录 | [docs/scheduler.md](docs/scheduler.md) |
| 组内服务器：配置、探测与归类、保活守护、平台操作（核对、续租、开关机、换人）、故障待修、借用、共享盘 | [docs/fleet.md](docs/fleet.md) |
| 快照与状态文件的字段 | [docs/schema.md](docs/schema.md) |
| 看板的登录、账号与令牌、两个入口、各路由要的权限与账号接口 | [docs/api.md](docs/api.md) |
| 看板服务所在机：装服务、平台密码、部署（远端模式）、体检、内网 CA、TX 公网入口与看门狗、计划维护、主与备用、冷备与恢复 | [docs/deploy.md](docs/deploy.md) |
| SCM 平台的接口记录 | [docs/platform_scm.md](docs/platform_scm.md) |
| 配置逐项说明 | [examples/monitor.toml](examples/monitor.toml)、[examples/hosts.toml](examples/hosts.toml) |
| 参与开发（合作开发者指南：Fork/分支提 PR、本地离线校验、5 条红线、过 Codex 审查与自带 AI 提示） | [CONTRIBUTING.md](CONTRIBUTING.md) |
| 改 labmon 本身的规则（高频硬红线、开发档位、审查与返工熔断、唯一实现硬约束、测试与部署速查） | [AGENTS.md](AGENTS.md)；完整操作手册见 [docs/dev-workflow.md](docs/dev-workflow.md)；唯一实现表在 [docs/concepts.md](docs/concepts.md) |
| 设计新功能、改行为时逐维度对照的影响清单与设计说明模板 | [docs/interactions.md](docs/interactions.md) |
| 开发流程一页图：从 Issue 到部署、分工与强度档、返工熔断、实验会话怎么报问题（只概括，以 AGENTS.md 与 docs/dev-workflow.md 为准） | [docs/workflow.html](docs/workflow.html)；维护规则见 [AGENTS.md「流程总览」](AGENTS.md#流程总览) |

## 安装

首次自建看板：克隆本仓库，在 Python 3.11 或更新环境执行 `python -m pip install -e .`，复制并修改 `examples/hosts.toml`，运行 `labmon user person <人员名>`、`labmon user add <账号> --person <人员名> --admin`，再运行 `labmon service install`。主机地址、共享目录和可选平台接口须按部署环境填写；通用 SSH 调度无需配置 SCM。

本机需要 Python ≥ 3.11（用到内置的 `tomllib`），没有第三方依赖。服务器端只需要系统自带的 `python3`（≥ 3.8）。

新组员的完整首次接入流程（领账号与一次性设置码、AI 一键安装、可选配本机 SSH 与手机推送）见 [新组员接入指南](docs/onboarding.md)。公网入口默认零客户端证书直连，内网自签 HTTPS 按提示信任看板 CA；客户端版本管理与 `labmon update` / `labmon skill sync` 见 [api.md「客户端分发」](docs/api.md#客户端分发)。

快速安装：登录后在「我的账号 → 账号与安装」复制 AI 上手指令或对应平台的一键安装命令（离线环境展开「无 GitHub / 离线环境备用」）；装完由本人在终端运行 `labmon login`，再用 `labmon host list` 核对权限。看到版本提示时运行 `labmon update`。维护者开发本机看板可在仓库里运行 `python3 -m pip install -e .`。

用 `labmon host list --json` 查看本人可用的公共资源根 `public_root` 和项目父目录 `project_root`。`labmon project init <主机或池> demo` 返回实际项目目录。任务用 `$LABMON_PROJ` 访问项目，用 `$LABMON_PUBLIC/{datasets,weights,envs}` 访问公共资源。仅跨机共享时检查 `$LABMON_SHARED`，独立机上它为空。详见[任务目录](docs/worker.md#共享盘)。

**配套 skill**：[skills/lab-experiments](skills/lab-experiments/SKILL.md) 是给编码智能体的统一操作规程。

- **安装脚本安装**：随命令行一同安装并随 `labmon update` 同步更新（覆盖 Claude Code、Codex、Antigravity、Cursor 入口，已有自定义目录或软链不覆盖；新装 AI 客户端后跑 `labmon skill sync` 补齐；细节见 [api.md「客户端分发」](docs/api.md#客户端分发)）。`labmon wait` 检测到 skill 更新时会唤醒会话一次（`skill_updated`）提示重读。
- **从仓库直接软链**：

```bash
mkdir -p ~/.agents/skills    # Codex
ln -s /path/to/labmon/skills/lab-experiments ~/.agents/skills/lab-experiments
mkdir -p ~/.claude/skills    # Claude Code
ln -s /path/to/labmon/skills/lab-experiments ~/.claude/skills/lab-experiments
```

新会话确认技能列表出现 `lab-experiments`（Codex 可用 `$lab-experiments` 调用），持续监听见 [sessions.md](skills/lab-experiments/sessions.md)。

## 用法

主机配置 `~/.config/labmon/hosts.toml` 可用 `LABMON_HOSTS` 覆盖（[示例](examples/hosts.toml)）。`labmon queue new pool <list> --project P` 自动选同盘池，跨盘用 `pool:<id>` 或 `domain --pools A,B`（[联合清单](docs/worker.md#同盘联合清单)）。

一篇论文 / 课题建一个项目，根目录放 `monitor.toml`（见 [examples/monitor.toml](examples/monitor.toml)）；车道由 `labmon worker add --project <id>`（或 `queue new`）动态登记；项目覆盖项写在 `[[hosts]] id = "…"` 下合并。

```bash
labmon update                           # 从看板下载当前版本并更新命令行
labmon login                            # 登录并为本机签发项目令牌。--admin 申请 1 小时的管理员令牌
labmon check   -c monitor.toml [--probe]   # 看板校验配置并输出紧凑摘要（--probe 打印完整探针规格 JSON）
labmon status | disk | records          # 分别查项目进度、磁盘和记录。加 --json 输出原始数据
labmon announce ls [--all] [--json]    # 默认看生效公告，管理员加 --all 看全部手工公告
labmon announce add --level warn --body "今晚清理共享盘" --duration 4h --scope pool:lab  # 内网管理员
labmon announce rm <id>                 # 内网管理员提前撤下手工公告
labmon collect -c monitor.toml          # 命令行等待采集结果。网页「立即采集」在后台运行，完成后自动刷新
labmon render  -c monitor.toml          # 看板那台机器上：只用上次的 snapshot.json 重新渲染页面（改页面时用）
labmon project list [--json]           # 查工作台可见项目的 ID、标题、归属和状态，含已归档项目
labmon project push -c monitor.toml     # 登记到看板上（第一次推就是登记）/ 推上改动；看板上改过的先 labmon project pull；改了 [[hosts]]、[[queues]] 的加 --admin（docs/workbench.md「项目登记与配置」）
labmon service install                  # 安装常驻看板服务，首次自建见上文
labmon wait    -c monitor.toml          # 每轮先与看板同步配置，再问看板等告警（长轮询）：出现新告警或采集停了即退出（退出码 1），用来唤醒会话
labmon wait    -c monitor.toml --job 任务   # 同时等任务跑完（问看板、不连服务器）：都有结果时退出，全成功 0、其余 4（>5 个任务时打汇总并仅列变动/异常项）
labmon wait    -c monitor.toml --take   # 一个项目只让一个会话等：别的会话已在等时 wait 以 3 退出；--take 改由本会话等（那边下一轮退出）

labmon worker start srv-a               # 部署并启动 worker。本人私有独立机可自助操作，集群主机需要管理员令牌
labmon worker add srv-a ROOT JOBS --project <id>   # 登记一条队列；之后改清单即可
labmon worker add pool[:<池id>] ROOT JOBS --project <id>  # 交给共有型算力池（单池写 pool，docs/fleet.md「算力池」）
labmon worker status srv-a | fit srv-a 任务名… | fit srv-a ROOT JOBS --list --project P | limit srv-a heavy=2 | rm srv-a ROOT JOBS | stop srv-a   # 查状态、试排、限流、移除登记或停止
labmon pool expand --preview              # 内网管理员预览存量单池扩池，确认与取消见 docs/api.md
labmon pool pause pool:lab --minutes 30 --allow proj-a --reason "腾空四卡"  # 内网管理员，省略 --allow 全拦，也可把池入口换成主机 ID
labmon pool resume pool:lab                    # 提前恢复该目标，在跑任务不受影响
labmon pause <项目> [--until 11-10] [--now] [--host srv-a] | resume | focus <项目> --until … | unfocus | drain srv-a | undrain srv-a   # 临时指令（项目的缺省所有主机；--until：11-10、11-10 18:30、明天 9:00、+30m、+3h）
labmon disk migrate-preview               # 只读预览命名存储域迁移，见 docs/deploy.md
labmon disk public --json                  # 查可见存储域的公共资源和待清理标记
labmon project init shared01 [项目]        # 建个人项目目录，列出公共资源
labmon project archive|restore <项目 id>  # 项目做完了收起（要求暂时没实验；移除登记、撤权重与指令、看板不再采集，不删数据）/ 加回

labmon host list | return <id> [--now] | restore <id>    # 主机清单：在用 / 借来的 / 已归还，共用共享盘的几台
labmon borrow <组内服务器> [--until "明天 18:30"] [--for a1]   # 借来用（约定精确到分；要 admin 令牌）；不给参数列出在借的
labmon fleet [status <id>] | probe <id> | boot [id] | import <id> <Json 文件>   # 组内服务器（看板那台机器上）
labmon escalate open|resolve|list --project ID  # 人工介入待办
labmon notify test [--user 账号] [文字] # 在看板主机测推送，默认唯一管理员
labmon host maint <id> [start|schedule|cancel|finish|reset]  # 整机排空维护，限内网管理员
labmon server maint 30m | 18:30 | off   # 看板服务的计划维护：期间 TX 的看门狗与体检不推（最长 1 天）
labmon server lease [--take | --release]   # 服务租约：这台看板服务是主还是备用；强制拿到；释放（docs/deploy.md「主与备用」）
labmon backup pull --to 看板地址 [--ca 证书] | schedule --to … | list | make   # 冷备：笔记本每天经 API 取一份、留 14 份（不含秘密）
labmon server restore <备份>              # 从冷备恢复成这台的看板服务（原来的状态挪到旁边）
labmon secret set|rm platform [--user 账号]   # 在看板服务那台机器上放（或删）平台密码：macOS 钥匙串，Linux 600 权限的文件（docs/deploy.md）

labmon colab pools [--json]                                  # 列出本人可用 Colab 池、待接受邀请与本人共享目录（folder_id / 链接）
labmon colab drive-login [--client-file <JSON>] [--no-browser] [--logout|--status]  # 纯 Python Drive-only OAuth 登录（本机客户端优先，缺失时自动拉取看板团队配置，凭据 0600 留本机）
labmon colab drive-setup --pool colab:<池主> [--pool-root <目录>] [--json]          # 体检并一次就绪本机 Google Drive 目录共享与远端 VM 全自动三段同步（零外部同步依赖）
labmon colab host token --pool colab:<池主> --save | install | status | uninstall | run    # 统一 Colab 池供给侧本机常驻守护（自动抢卡、Drive 目录授权与三段同步，升级迁移见 docs/colab-pool.md）
labmon colab drive ls colab:maple --public --category datasets --json         # 查询本池公共资源，清单用 public=datasets/flowers-v1，任务从 $LABMON_PUBLIC 读取
labmon colab drive push colab:bay --public datasets/orbit-v2 ./orbit-v2      # 成员投放，池主上传直接发布
labmon colab drive submissions colab:bay --json                              # 查看提交与池级策略
labmon colab drive publish colab:bay datasets/orbit-v2 --from mira            # 池主确认发布
labmon colab drive ls|push|fetch colab:<池主> …                                # 成员本机纯 Python 查看目录、直传轻量源码或按任务/尝试核对清单取回产物与完整日志
labmon update                                                # 旧式 labmon colab launch 已停用，池主升级后安装守护
labmon colab host install --pool colab:<你的账号>
labmon queue new colab:<你的账号> jobs.txt                     # 已有队列用 labmon queue add colab:<你的账号> jobs.txt
labmon colab keepalive -s <会话> --pid N [--project P --host-id H] | stop -s <会话> | sync | drive-cleanup | cleanup <host_id> | relay …   # 每 5 分钟短 exec 保活并每 15 分钟顺带同步 / 停实例 / 同步 CU 与 Drive 额度 / 本机纯 Python 清空 Drive 回收站并同步 / 清理已结束记录 / 纯内网中继
```

`labmon --help` 列出全部子命令；各命令的含义与规则见上面的文档索引。

## 结构

```
labmon/__main__.py      命令行入口：collect / render / check / serve、wait（读快照等告警与全局消息）、service、host、worker、project、fleet、colab，
                        临时指令 pause / resume / focus / unfocus / drain / undrain，borrow
labmon/config.py        读取并补全 monitor.toml 与用户级主机清单（含调度设置 sched）；时刻的格式化与解析（fmt_time / parse_time）；
                        改主机清单（HOSTS_LOCK 下读 → 改 → 校验 → 写）；缺省端口 PORT、worker 存活判定 STALE_S
labmon/storage.py       校验命名存储域、主机与池的引用，解析成员目录绑定、工作根、共享挂载点与公共资源根
labmon/caps.py          唯一主机能力模型（host_caps / caps_of_entry / host_runtime）、功能需求声明（FEATURE_NEEDS / supports）、
                        服务端统一展示标签生成（host_tags）与标准能力档案夹具（CAP_PROFILES）
labmon/link.py          统一主机传输适配层（Link / SSHLink / AgentLink / PushLink / link_for / needs_lan / ensure_lan），
                        消费 caps.host_caps(h).link 分发拉取、推送与受控队列操作（调用 worker/ops.py）
labmon/util.py          看板统一取时与离线测试时钟
labmon/state.py         状态目录、JSON 与 JSONL 文件读写和全局快照
labmon/store.py         SQLite 事件、主机日志、用量与历史数据的索引、查询和备份
labmon/records.py       记录：事件、平台操作、配置改动的写入（log_events）与按条件读取（records，底层走 store.py 索引与归并）；事件种类表 EVENT_KINDS / EVENT_CATS；页面改动给会话的消息 tell / told（tell.jsonl）
labmon/health.py        持续异常与恢复 alert_step、worker 与资源告警 worker_alerts、掉线与恢复 link_step、换容器 container_step、到期时刻 lease_end、提醒档 lease_due
labmon/lan.py           连服务器的 ssh（共用长连接）与“本机在不在内网”；按主机并行探测 gather
labmon/probe_source.py  复用 worker/amd.py 组装探针和接入自检脚本
labmon/probe.py         项目页远端探针（Python 3.8 标准库）：GPU、cgroup、磁盘、自定义检查、队列原始数据
labmon/collect.py       项目页：跑探针 → 统一快照（hosts / lanes / jobs / groups / alerts / history）→ 渲染 page.html
labmon/page.html        项目页模板，样式和脚本在 page.css、page_js/*.js，离线导出为单文件
labmon/overview.py      工作台的数据：读各主机 worker 的状态、连通与租期（health）、调度卡 sched_view、各卡被谁占着 occupancy；
                        写给各主机 worker 的 eta.json、sched.json 与 returned.json；渲染 overview.html
labmon/worker_history.py  跨主机资源、时长历史与重置水印，供独立机转送和 Colab 拼卡准入共用
labmon/overview.html    工作台模板，样式在 overview.css，离线导出为单文件
labmon/overview_js/     工作台脚本。core 管路由和导航，app 处理渲染与事件，account 管账号与安装，colab 管 Colab 池独立页与全站任务尾日志抽屉
                        home 和 sched 展示总览、记录与调度，project 管项目，storage 管磁盘与主机详情
                        fleet、fleetops 和 fleetgrab 管组内服务器、平台操作、自动抢卡和人员
labmon/overview_js/help.js  问号微提示和使用说明抽屉，按需加载 docs/intro.html 的图文
labmon/types/           接口与页面的类型声明
labmon/common.js        两页共用的时间线、提示、请求与后台采集逻辑
labmon/serve.py         看板服务：项目、工作台、组内服务器的采集线程、独立采集巡检与 HTTP（路由全表见文件头部注释）；内网与公网两个入口，路由表 ROUTES 定每条要的权限（docs/api.md）；
                        只认 JSON 类型与同源的 POST、校验 Host（防跨站，docs/workbench.md「防跨站请求」）
labmon/users.py         看板的账号、会话与令牌：口令哈希、登录限速、作用域、普通用户看到的快照与记录（docs/api.md）
labmon/deploy.py        看板服务收部署（快进只放 main 的 checkout、按改动等平台操作做完再重启）、在跑哪个提交；部署脚本与它共用的判断（is_doc、日志 Traceback）
labmon/service.py       service install 托管 serve（launchd/systemd）、日志、弹窗与手机推送
labmon/push.py          Bark/ntfy 配置、地址白名单与推送，纯标准库，TX 看门狗复用
labmon/escalate.py      人工介入待办与免打扰补推
labmon/announcements.py 手工公告、维护与暂停横幅、定时推送和命令行提示（见 docs/api.md）
labmon/hostmaint.py     主机预约、排空、验证与恢复。Windows 票据见 labmon/winmaint.py 和 tools/win/
labmon/maint.py         看板服务的计划维护（labmon server maint）：/healthz、体检与总览小卡读它
labmon/projects.py      项目的登记（状态根的 projects/<id>/：配置、done_when 的文件、输出目录；推 put_config、取 get_config、页面上改 set_config）与归档、恢复
labmon/projsync.py      项目目录里的 monitor.toml 与看板上那份同步：labmon project push|pull、labmon wait 每轮的 sync
labmon/client.py        命令行入口、令牌、登录与更新。重跑回执异常时停止重发，先核对清单
labmon/dist.py          从 main 的已提交文件生成客户端 wheel 与安装脚本
labmon/api.py           命令行那几条命令（借卡、归还、临时指令、worker、project init、check；只读的 project list、status、disk、records）在看板服务这边的做法，回 {rc, out, err}
labmon/failures.py      失败尝试、重跑代次、旧键迁移、历史回收与两渠道回执
labmon/waits.py         labmon wait 在看板这边：新告警与全局消息、按名字认任务、长轮询 /api/wait
labmon/lease.py         服务租约：每个 worker_home 下一份，只有主动 worker 的输入、平台与组内服务器、发通知；备用只读租约（labmon server lease）
labmon/backup.py        冷备与恢复：打包状态根（SQLite 数据库经 sqlite3.backup() 在线一致导出）与主机清单（不含秘密），笔记本经 API 取、留 14 份，labmon server restore 验库后恢复并兼容旧纯 JSONL 冷备自动迁移
labmon/hostcheck.py     看板服务跑在 WSL 里时体检所在的 Windows 机（待装更新、待重启、开机时长、内存、隧道），到时推提醒；总览的「看板服务」小卡（labmon hostcheck）
labmon/labmon_worker.py worker/ 入口
labmon/labmon_agent.py  出站 HTTPS Agent 单文件客户端（零第三方依赖、兼容 Python 3.8+）：免开 SSH 穿透 NAT，承载个人电脑/外部机与 Colab 临时 Agent 双向长轮询
labmon/labmon_ephemeral.py  Colab / 临时实例最薄 HTTPS Push 客户端（零第三方依赖）：用于 attach 补挂单进程、Notebook track() 与纯内网 colab relay 采样
labmon/agent.py         服务端出站 Agent 管理（单台受限令牌签发/轮换、心跳与长轮询动作分发、安装命令生成）
labmon/exthost.py       外部独立主机管理（零私钥 Ed25519 SSH / Agent 接入、共享与撤回、防卡顿上限与外租机截止保护）
labmon/ephemeral.py     Colab 与临时实例服务端汇聚（临时 Agent 注册、Push 心跳、180s TTL 结转、个人 CU 订阅推算与 Drive 摘要）
labmon/colabpool.py     统一 Colab 池兼容入口，保留原有导入路径
labmon/colab_pool/      池模型与邀请确认制成员管理、SQLite v9 原生队列与 Drive 自动共享/撤权（sharing.py）、自动同步计划与交付投影（drive_plan.py / sync.py）、公平排位与现卡推演、并发自适应探测、供给健康与结果抢救（guard.py）、按物理实例拆账与预算、抢卡、热卡租约与任务槽位、看板投影（模块索引见 docs/concepts.md 第 227–234、236 条）
labmon/queuectl.py      统一队列 CLI（labmon queue new/ls/add/rm/move/par/kill/retry/log）与项目目录围栏校验
labmon/worker/          独立执行器（仅 Python 3.8 标准库）：pure（与看板共用纯函数和常量）、osutil（跨平台）、ops（SSH/Agent 共用远端队列操作）、common、queue、disk、amd（解析 AMD SMI）、measure、keepalive、deps、sched、forecast（入口）、forecast_*、core、fit、cli
labmon/workerctl.py     在看板服务那台上部署、拉起、停止 worker，登记队列，下临时指令（每条命令一次 ssh，复用看板的连接）
labmon/renew.py         平台主机预备续租、自动续租与续租后的恢复放行
labmon/depchain.py      下游依赖链空等的提醒（dep_blocked:）：上游滞留在受阻车道、项目能用的别的主机空着时，建议拆进共享清单（池或同盘域 domain）
labmon/borrow.py        借用组内服务器：借来拉起 worker、按对方历史用量推荐给这人留的量、约定时间准入、跑完自动归还；给 labmon wait 的全局消息
labmon/pool.py          算力池：多池配置与权限、共享队列统计与失联冻结、摘要与排版（docs/fleet.md）
labmon/joint.py         同盘联合清单登记、授权与撤权屏障
labmon/fleet.py         组内服务器的探测、归类、保活守护（fleet_guard.sh）与状态文件
labmon/fleetview.py     组内服务器页面的数据（概览、详情曲线、按人）与命令行 labmon fleet status
labmon/fleetops.py      平台操作：核对、续租（自用主机与组内服务器共用）、开保活、关机、换人、开机、借来用与目标池抢卡的后台执行与进度
labmon/fleetgrab.py     目标池自动抢卡：任务持久化状态机（grab.json）、准入校验、主备切换暂停、在途预留与冲突判定
labmon/fleetboot.py     开机参数：人员名单、资源池与模板作业、跨池模板装配、端口；自用主机当成组内的一台 mine
labmon/colab_auto_sync.py  Colab 池供给端自动三段 Drive 同步巡检、重启对账与并发限流（冷热准备、增量断点与最终产物回传）
labmon/colab_cli.py     本机 Colab CLI 进程入口，统一会话间隔、幂等操作退避重试、错误分类与系统代理
labmon/drive_oauth.py   纯 Python Google Drive OAuth 2.0（RFC 8252 + PKCE S256）客户端、两级桌面 Client ID 自动发现与看板团队配置接口
labmon/colab_drive.py   本机 Google Drive OAuth 短寿命令牌供给、单飞刷新、双层共享目录围栏、按人空间汇总与 `labmon colab drive` CLI
labmon/colab_drive_setup.py 本机纯 Python Google Drive 目录共享与自动三段同步体检（`labmon colab drive-setup` 与供给端常驻复检共用）
labmon/colab_drive_sync.py 独立纯标准库 Python 3.8+ Drive v3 同步、权限管理与 4-Pass Seqlock 断点引擎（按需懒下发，不进 worker zipapp）
labmon/colab_host.py    Colab 池供给侧本机常驻守护（`labmon colab host`）：出站 HTTPS 长轮询、轻量唤醒对账、两阶段停卡、低频保活、按需防休眠、空闲升级与 launchd/systemd/Windows 登录计划任务托管
labmon/colab_host_guard.py  Colab 供给侧连接代次与可取消轮询、唤醒/网络恢复监督、按需 caffeinate 防休眠与半断网自主止损
labmon/colab_vm_guard.py    独立纯标准库 Python 3.8+ Colab VM 结果优先死手看门狗（按 SHA-256 按需下发，不进 worker zipapp）：本机彻底离线时核验最终交付、限时抢救并经本地 `/unassign` 兜底止损
labmon/colab_launch.py  Colab 旧命令迁移提示、会话保活与停机收尾（keepalive / stop）
labmon/colab_relay.py   纯内网无公网入口看板的本机侧 Colab 中继上报（labmon colab relay）：经 colab exec 把 labmon_ephemeral 的只读探测送去远端，结果交给 EphemeralTracker 经 client.call 上报、响应远程 stop（令牌不下发远端）
labmon/platform.py      SCM 平台的接口（登录、作业列表、克隆、停止、提交）
labmon/disk.py          共享盘：取回 worker 的扫描索引，按人汇总用量、增量、冷数据，快满与暴涨告警；GPU 负载按归属表归人 whose
labmon/fleet_probe.sh   组内服务器的只读探针（bash，经标准输入送去）
labmon/fleet_guard.sh   在组内服务器上开、停、重开看板登记的保活；用户空转保活经配置脚本核实归属后换成看板保活
tools/issue_watch.py    总控的常驻等待：有新 Issue、新报告或漏分诊催办时打印并退出（见 AGENTS.md「谁做什么、子 agent 怎么派」）
tools/tx/               TX 上的看门狗 labmon-watch.py（探 /healthz，异常 15 分钟推到手机）与它的 systemd 单元、nginx、sshd、fail2ban 模板（装法见 docs/deploy.md）
tools/wsl/              dashboard-host 的 WSL 里到 TX 的反向隧道单元 labmon-tunnel.service
tools/deploy.py         部署到看板并核对（本机模式 pull；远端模式经 POST /api/admin/deploy 传 git bundle，docs/deploy.md）：等平台操作做完、pull、重启前再等一次、按改动重启与拉起 worker、核对日志、worker 与页面（页面用 tests/pages/smoke.js；见 AGENTS.md「部署到本机看板」）
```

页面和告警只认统一快照（字段见 [docs/schema.md](docs/schema.md)），不认识具体项目。

**新增一种队列**（如 pueue、task-spooler、Slurm）分两步：

1. 在 `probe.py` 写 `queue_<type>(spec) -> dict`（在主机上取原始数据），登记到 `QUEUE_ADAPTERS`。
2. 在 `collect.py` 写 `parse_<type>(raw, t) -> (lane, jobs)`，把原始数据转成统一的任务结构，登记到 `QUEUE_PARSERS`。

ETA、时间线、计划项和告警都不用改。

**现有队列类型 `gpu_queue`**：文件标记式队列（清单每行 `名称|命令`，行内 `est_min=N` 估时；状态目录含 `lock`、`current`、`<名称>.done|.failed` 和 `queue.log`；日志输出标准 `PROGRESS k/N` 进度行，见 [docs/worker.md](docs/worker.md#进度行)）。

## 测试

```bash
python3.11 tests/run.py pre-pr        # 提交前离线预检（含全套棘轮）
python3.11 tests/run.py --size all    # 全量并行回归，串行加 -j 1
```

测试的结构见 [docs/workbench.md「测试」](docs/workbench.md#测试)，改代码的规则见 [AGENTS.md](AGENTS.md)；PR 上由 CI 在 Linux 上跑同样的测试。

## 参与开发（仅提 PR）

外部贡献者或组内合作开发者以「仅提 PR + 过 Codex 审查」方式参与时，请直接阅读 [CONTRIBUTING.md](CONTRIBUTING.md)（含 Fork/分支提 PR 约定、与 CI 对齐的本地离线校验命令、5 条红线、过 Codex 审查实战要点及自带 AI 助手提示词）；合并与部署统一由维护者处理。维护者内部多 agent 总控与本机部署流程见 [AGENTS.md](AGENTS.md) 与 [docs/dev-workflow.md](docs/dev-workflow.md)。
