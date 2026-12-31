# 影响清单：改一处要对照的维度

第 3、4 档的改动（分档见 [AGENTS.md「怎么开发」](../AGENTS.md#怎么开发)）在动手前写设计说明，按下面 17 个维度写影响：
第 4 档逐个写；第 3 档只展开涉及的维度，其余一行写“无关：维度号 + 理由”。第 2 档不写设计说明，只写“根因 + 改法”评论，影响清单在 PR 正文里勾。
若改动涉及改掉一个全局前提（如将“一条清单 = 一条串行车道”改为并行窗口、将单卡扩展到多卡、将单机扩展到跨机等），必须用 `/usr/bin/grep` 检索并列出该前提的全部消费方，逐处标明“已支持 / 需改 / 无关 + 理由”，避免局部打补丁。
设计说明写在 Issue 评论里；里面的问题分自己定、按推荐先做、必须等三类，只有“必须等”的等维护者定了再写那部分代码（[AGENTS.md「事先同意的事与要等维护者的事」](../AGENTS.md#事先同意的事与要等维护者的事)）。审查按同一张清单核对（[AGENTS.md「审查要点」](../AGENTS.md#审查要点)）。模板在[文末](#设计说明模板)。

### 先参考现有成熟项目设计

凡第 3–4 档新功能、核心机制/架构演进、调度/推演算法、异构算力/存储、权限协作或重要前端交互设计，动手前须先调研现有成熟开源项目、业界实践及本仓库同类功能，并在设计说明「参考的现有做法」中写清**查了哪些、借鉴什么、不照搬什么及理由**：

- **调度、推演与匹配算法**：Linux CFS/EEVDF（按虚拟运行时增量维护）、Slurm backfill（预约与每轮考察上限）、离散事件模拟事件堆等。
- **异构算力、Agent 与生命周期**：Kubernetes / Nomad / Ray / systemd 的节点状态机、出站心跳与能力声明等。
- **存储、同步与传输**：rsync / rclone / 对象存储元数据查询与增量扫描策略等。
- **权限、多用户与隔离**：RBAC、最小权限原则、多租户视图投影与缓存隔离实践等。
- **运维工作台与重要前端交互**：Grafana / Linear / GitHub 等成熟控制台的列表、抽屉、浮窗、筛选与高密度状态呈现模式。
- **取舍与边界**：既不闭门造车，也不盲目照搬重型框架或引入外部运行时依赖；严格守住 [AGENTS.md「范围门槛与效率优先」](../AGENTS.md#沟通与主动推进)，不把实验会话 skill 职责做成平台服务。

### 调度与推演抗抖动

- 输入未变时，墙钟快慢不应让排期尾部反复伸缩。先把精确近景做长、做稳，再接远景流体。后续增量续算只延伸仍有效的前缀，输入失效才从受影响处重算。
- 等价资源优先保持原位置和顺位，核对双卡对称互换、跨机互换和同卡插队。真实放行始终按当前资源、依赖和预约独立判定。
- 对比相邻发布的联合占用，含同伴私有行。核对换机、换卡、同卡逆序、尾部进出和最大起止偏移。缓存命中不能用零覆盖上次差分。详见[推演缓存诊断](worker.md#推演缓存诊断)。
- 用 `python3.11 tools/forecast_bench.py` 对照等量事件与两秒软预算，分别微调 ETA、历史份额、同伴时钟和外部占用。精确前缀核对放行顺序、拼卡改期、预约、依赖终态和边界标记。用 `--stage7 all --baseline-dir <基线目录> --repeat 3` 对照合成七天档，交替裸跑取中位数，另做调用剖析与逐成员审计。私有快照只在本机读，只报汇总。

### 算力透明化与免人工闭环

设计说明与审查必问：**能否由系统自动闭环，而不增加人工按钮、参数或确认步骤？**

- **默认自动闭环**：调度、抢卡、保卡、移池与瞬态异常自愈尽可能自动完成；可安全恢复的故障不打“需恢复”红牌停等人工点击，失效/离队任务自动收口。
- **减少心智负担**：底层机器、池、配额与冷却细节优先自动探测、兜底或折叠呈现，只暴露用户决策真正需要的信息。
- **保留少数硬红线**：仅真会造成资金损失、不可逆数据丢失、他人运行中实验受损或外部平台高危操作时保留人工确认，且明确说明原因与谁有权操作。

每个维度列：要问的问题、相关代码与历史上漏过的典型坑。函数名不带模块前缀的是 `labmon/worker/` 里的（由 `labmon/worker/__init__.py` 统一导出，入口脚本 `labmon/labmon_worker.py`），其余写 `模块.函数`；概念的唯一实现以 [唯一实现表](concepts.md) 为准。

## 1. 多主机

几台主机的 worker 共用共享盘上同一个 `worker_home`，各写 `hosts/<主机>/` 下自己的 `status.json`、`usage.jsonl`，互相读。

- 别的主机要不要知道这件事？要的话写进 `write_status` 的哪个字段，`peers` 读不读得到（`share.run`、`plan` → `peer_ends`、`todo` → `peer_todo`）。
- 那台 worker 不在时怎么算：状态过了 `STATUS_STALE_S` 还算不算；续租、重启的一天内（`DEP_STALE_S`）照样算吗；`worker stop` 过（`stopped`，含借用归还）的呢。
- 过期一律看状态里那台自己写的 `t`，不看文件修改时间（时钟偏差见[第 7 维](#7-主机与项目的进出)）。
- 用量记录：各主机的 `usage.jsonl` 由 `load_hist` / `reload_hist` 一起读，新加的字段各台口径一致吗；公平份额（`share`）是不是跨主机算。
- 看板这一侧：`overview.collect` 读各主机状态、`config.STALE_S` 与 worker 同一口径；共享盘扫描只由拿着租约的那台做（`Disk`）。
- 测试：用多主机夹具 `tests/fixtures.Hosts`（共享 HOME 的几台 worker、别的主机的假状态、推进时钟）写一条用例。

相关代码：`peers`、`write_status`、`dep_state`、`load_hist`、`share`、`own_runs`；`overview.collect`、`overview.fetch`。

漏过的：
- 占位任务与 `after=` 依赖最初只看本机队列，看不见别的主机上未开跑/暂停/重启中的被等任务，成环不报且被挡独占仍留卡；已由各台写 `todo` 解决。
- 曾按共享盘 `status.json` 修改时间判过期，共享盘时钟慢数分钟导致各台互相当对方不在、跨机公平份额失效。
- 同行状态有 `PEER_EVERY` 缓存，跨机新建 `after=` 曾被立刻误报“找不到”导致实验会话挪行；已改为持续满 `DEP_MISS_S` 才报。

## 2. 同机多项目

- 按项目 id（`cfg["id"]`，即 `worker add --project`）认，不按目录猜；新加的东西是按项目、按清单还是按主机生效。
- 公平份额（`share`、`card_share`，权重 `policy` 来自 `[sched]`）、`focus` 与放行顺序 `admit` 受不受影响；一个项目的状态会不会挡住别的项目。
- 同 tag 的上限整台主机共用、各项目合并计数（`tag_full`）；两条队列不能共用状态目录（`qslug`）。
- 项目暂时没实验（`empty`、`no_work_since`）时这件事还报不报。

相关代码：`admit`、`share`、`policy`、`tag_full`、`qslug`；`config.load`、`api.unknown_project`、`collect.build`。

漏过的：
- 屏障曾排到所有非 focus 请求前导致整机停等，且放不下的请求满 30 分钟也会持续挡住别人；已改为只拦会耽误它的请求。
- 项目暂停时它的独占任务留着的卡未释放，挡住别的项目。

## 3. 多卡

- 一台几张卡：这件事按卡算还是按整机算；放在哪张卡上（`place` 里的 `card_free`、`card_need`），几张都放得下时先挑哪张。
- 一个任务几张卡（`gpus=N`）：显存估计与历史（`estimate`、`need_mb`）是每张卡的还是合计；份额按占几张卡算（`card_share`、用量行的 `cards`）。
- 保活看整机：一台只要一张卡开着保活就算保活（平台按整机判空闲）。要卡时停、空闲时开（`keepalive`、`ka`）；只用了部分卡时要不要保活、组内服务器上一张卡有保活其余空着算什么（`fleet.classify`、`fleet.guard_state`）。

相关代码：`place`、`card_free`、`card_need`、`need_mb`、`card_share`、`keepalive`、`ka`；`fleet.classify`、`fleet.guard_state`。

漏过的：
- 借来主机上独占卡曾只看有无进程、不扣给对方的预留，多卡时也没优先挑未给对方留的卡。
- 曾误以为每张卡都要开保活，实际单卡开着即算整机保活。

## 4. 借来的主机

- 在借来的主机上（`guest` 指令）还成立吗：给对方留的量（`borrow.reserve_for`、`keep_left`、`guest_block`）、对方回来用时（`squeezed_by`、`oom_check`）。
- 预留（组内探针的历史样本算）与对方此刻的用量（worker 量）是不是同一口径：哪些进程算对方的、哪些扣掉（保活按整棵进程树，`ka.sh` 管的与对方另起的都扣），内存与 CPU 各怎么量。
- 只动自己的：只停自己的 worker、占位任务与 `ka.sh` 保活；看门狗只在保活真被拉起时暂停确定的（`watchdogs`、`freeze`），还时恢复（`thaw`）。
- 归还（`borrow.finish`）后留不留下东西：`/tmp/labmon` 以外不删，临时指令清掉；约定时间（`borrow.cutoff`）前跑不完的不放。
- 借来的主机不扫共享盘（`workerctl.run_out` 不给 `--shared`）。

相关代码：`guest`、`guest_scan`、`keep_left`、`squeezed_by`、`oom_check`、`watchdogs`、`ka`；`borrow.py`、`fleetops.run_borrow`。

漏过的：
- 对方的实验队列曾被误判成看门狗在第一轮暂停，且上次归还时 labmon 开的保活被记成对方的；已改为仅保活真被拉起时暂停并区分归属。
- 暂停看门狗时若它正持着对方业务锁会导致对方后续实验卡死；已改为暂停前查 `/proc/locks`。
- 对方另起、`ka.sh` 停不了的保活，探针扣掉但 worker 未扣，导致多卡借用机内存/CPU 误判超预留。

## 5. 临时指令与截止

- 被 `pause`、`drain`、`deadline`、`guest` 的“只给谁用”挡住的请求（`override_hit` 给的 `held`）：不进 `admit`、不排位、不算等待、不为它停保活，新东西也这样吗。
- 截止：真放行由 `override_hit` 挡、推演由 `cutoff` 挡，两边一致吗；截止前跑不跑得完用 `fits_before` 与 `req_dur`。
- 预备续租要 drain（`renew.reserve`），自用主机每周一次：drain 期间这件事怎样。
- `pause --now` 按登记的停法停（`send_stop`），被停的重新排队、不记失败。

相关代码：`load_overrides`、`override_hit`、`cutoff`、`fits_before`、`gpu_state`；`config.set_sched_ovr`、`workerctl.override_each`、`renew.reserve`、`borrow.cutoff`。

漏过的：
- 暂停项目或预备续租时卡空着保活未开；等待时间曾计入被 pause 挡住的时段，一 resume 队首立刻成屏障。
- 截止曾只在真放行挡占位任务、推演里漏挡。

## 6. 生命周期

- worker 重启（`--replace`、`labmon worker start`）：新状态只在内存里吗，接管（`adopt`）后还在不在。
- 续租、平台重启就是容器重启：`/tmp` 清空（本地依赖 `needs=`、`scan_local`），PID 全变，容器里的自启无效，由看板拉起（`worker = "auto"`、`renew.after`）；换了容器 `health.container_step`。
- 掉线（`health.link_step`）、状态过期（`STATUS_STALE_S`、看板 `config.STALE_S`）、`worker stop`（`stopped`）时这件事怎么显示、怎么算。
- 看板与服务器上的 worker 版本可以不同：worker 只在 `labmon worker start` 时更新（部署的是 main 上已提交的版本，`workerctl.committed`）。

相关代码：`adopt`、`settle`、`finish`、`scan_local`；`health.py`、`renew.py`、`serve._Collector`、`workerctl.run_out`。

漏过的：
- 被等任务所在机续租重启时，别的主机曾误报依赖“找不到”或错认旧 `.done` 直接放行；已加 `DEP_STALE_S` 保护。

## 7. 主机与项目的进出

- 主机归还（`labmon host return`，主机清单的 `returned`；借来的由 `borrow.finish` 还）：不再连接、不报它的告警；页面上它最后的状态、登记在上面的队列、临时指令、给 wait 的消息怎么收尾；没跑完的怎么报。
- 项目结束或暂时没实验（队列的 `empty`、快照的 `no_work_since`）：还报不报主机的事、还占不占份额与卡、登记要不要注销。
- 本机离开内网（`lan.check`、`lan.gather`；测试用 `LABMON_LAN=off`）：连不上的是本机，不记连不上、不判掉线（`health.link_step` 的 `ok=None`），按旧数据算的空闲、日志多久没更新这类不报；回到内网后重新计。
- 时钟偏差：本机、各容器、共享盘服务器三处时钟不同。比时刻只拿同一台写的比：worker 状态里自己写的 `t`，看板写给 worker 的时刻按 `overview._CLOCK` 换算，探针看共享盘文件按 `probe._fs_skew` 校正；不拿文件修改时间与本机时钟比。

相关代码：`config.active_hosts`、`borrow.finish`、`collect.build`（`no_work_since`）、`lan.py`、`health.link_step`、`overview._CLOCK`、`probe._fs_skew`。

漏过的：
- 主机归还后未清理面板状态；共享盘时钟慢约 3 分钟未校正导致完成标记与日志时间偏差。
- 项目跑完后空队列仍登记，未标“空着/暂时没实验”，导致别的项目误以为它在抢卡。

## 8. 任务种类

- 占位任务（`is_hold`，名字按词含 hold / pause）：不要卡、不独占、不进时长与等待统计、不算份额（`own_runs` 不记）。
- 独占（`exclusive=gpu|host`）：留卡 `excl_hold`、腾空时刻 `hold_until`、外来进程 `intruders`、运行中作废 `void_check`；被挡住时放掉留卡。
- 单元申请（`slot`，`/tmp/labmon/slots`，`slot_reqs`）：没有清单、没有 `.done`，原因写 `.why`。
- `gpus=0` 的任务、同机并行车道（`fit`、`card_need`）、tag、`needs=` 本地依赖。

相关代码：`is_hold`、`job_spec`、`as_job`、`excl_hold`、`hold_until`、`intruders`、`void_check`、`slot_reqs`、`fit`。

漏过的：
- 引入清单并行窗口时未先检索所有“清单 = 串行车道”假设的消费方，导致看板、推演、依赖图与本地依赖拷贝多轮补丁；改全局前提须先列全消费方。
- 占位任务漏写 `gpus=0` 时曾长期占卡停保活（已由 `test_hold_never_takes_a_card` 守卫）；被临时指令或依赖挡住的独占任务曾继续占着留卡。

## 9. 真放行与推演

- 新规则只写在 `place(x, S, t, pre)` / `admit` 里一次，推演（`simulate`、`forecast`）走同一份吗；快照真放行用 `snapshot`、推演用 `sim_snapshot`，口径差在哪。
- 推演看得到同样的输入吗：依赖（`dep_end`）、临时指令与截止（`cutoff`）、借来主机的预留、运行中任务的预计结束（`run_end`、看板写来的 `eta.json`）。
- 页面上排队任务的预计时间只取推演的 `plan`，不另算。
- 只在此刻才有的信号（共享盘慢时的让路、读写拥塞嫌疑、对方超出预留）不是准入规则、推演不模拟；它们要是改了放不放，就得写进 `place`，再想推演怎么近似。

相关代码：`place`、`admit`、`shadow`、`fits_before`、`snapshot`、`sim_snapshot`、`simulate`、`forecast`、`run_end`、`dep_end`。

漏过的：
- 运行中占位任务的预计结束曾读回看板的 `eta.json`（推演自己的回声），被等任务预测变化时无法跟随。
- 推演曾把瞬时 `guest_block` 当持久拦截整条丢弃，或把 `sim_snapshot` 里含“停不了保活”的卡也一并清空，导致预计开始与屏障回填偏早；已改为只排除持久拦截（`lasting`）并保留不可停保活的占卡。

## 10. 借用现有数据

- 先查 [唯一实现表](concepts.md)：要的数已经有人算了吗（状态字段、快照、用量记录、`renew.eta_of`、`estimate`、`duration`）。
- 不够用就扩展那一处（加参数、拆出共用部分），不复制一份改改；新做法取代旧做法时同一次提交删掉旧的。
- 新增一个会被多处用到的概念，补进那张表。

漏过的：自用机与组内机续租各写一套、掉线判定两份、JSONL 读写多份、租期文字多种格式（现均已收口为唯一实现）。

## 11. 数据契约

- worker 状态（`write_status`，`tests/test_contract.py` 守着）、项目快照（`collect.SCHEMA`，[schema.md](schema.md)）、用量行（`usage.jsonl`）、事件（`records.EVENT_KINDS`）、看板写给 worker 的 `eta.json` / `sched.json` / `returned.json`（`overview.fetch` 的 `put`）、用户级主机清单（`config._set_keys`）：加了什么字段、谁写谁读。
- 旧 worker 写的状态没有新字段时看板怎样；共享盘上的旧数据：能一次迁完就迁、删兼容代码，迁不了的留兼容并写明何时可删（AGENTS.md 硬约束第 3 条）。
- `labmon/labmon_worker.py`、`labmon/worker/*.py`（含看板复用的 `labmon/worker/pure.py`）与 `probe.py` 在服务器上用 Python 3.8 跑、不 import 本包其余模块（CI 专测）。

相关代码：`write_status`、`usage`；`collect.build`、`overview.collect`、`probe.worker_view`、`records.py`、`state.py`。

漏过的：
- 用量行与状态字段升级时若未统一迁移共享盘旧行，新旧口径混算会拖偏估时与份额；新增契约字段须明确缺省兼容或一次性迁移策略。

## 12. 呈现与告警

- 用户在哪看到：工作台（`overview.html` 与 `overview_js/`）、项目页（`page.html` 与 `page_js/`）、两页共用的放 `common.js`；同一种文字只有一个函数生成。
- 要不要告警（有稳定的 key，[workbench.md「告警」](workbench.md#告警)）、要不要记事件（记录页）；`labmon worker status` 等命令行的文字。
- 新告警要定受众：给用户（只有用户能做、或要人看的事）、只给实验会话（会话自己能处理）还是两边都要（`collect.alert` 的 `to`；工作台 `alertsOf` 同样）。只给会话的不进页面显眼位置（告警数、红框、红点、系统通知）；两边都要的给用户写人话，给会话写照着做的操作。
- 告警会唤醒谁：`labmon wait` 收告警与全局快照的 `wake`（`waits.wait_check`），只叫醒相关项目的会话吗（按主机、按项目定向）。
- 会不会误报：任务之间的空档、worker 刚重启、本机刚回到内网时会不会报；要连续多久才报。
- 会不会重复：同一件事几个项目各报一遍、工作台总览列好几遍、条件来回跳时反复报。
- 页面测试：`tests/pages/snapshots.py` 补字段与分支，`tests/pages/checks/` 对应页面模块补断言（入口 `tests/pages/check.js`）。

相关代码：`collect.build`（告警）、`overview.py`、`records.log_events`、`waits.wait_check`、`common.js`。

漏过的：
- 依赖目标失败或成环时未告警，占位任务一直干等；空闲关机告警在任务空档误报反复唤醒会话（已改为有在跑不算空闲且连续 5 分钟才报）；同机磁盘余量被多个项目各报一遍（已在总览合并）。

## 13. 实验会话侧

- [SKILL](../skills/lab-experiments/SKILL.md) 里实验会话要不要改做法（只写它要做的事，细节链接到 docs）；旧说法删掉。
- `labmon wait` 的消息：新事件有没有给 wait 的 key，醒来后会话知道该做什么吗；几件事接连发生时会不会漏掉后面的。
- 实验会话会怎么读这件事：`worker status`、项目页的文字会不会让它误判（以为别人在抢卡、以为任务卡死）；被挡住时它会不会想绕开（改任务名、换 tag、改清单），报问题用 `labmon report`，由总控评估，值得跟进的开成 `from-experiment` Issue（[SKILL「主动提报 labmon 问题与改进建议」](../skills/lab-experiments/SKILL.md#reporting-labmon-issues-and-suggestions)）。

相关代码：`waits.wait_check`、`collect.build`（告警）、`worker/cli.py` 的 `status` 命令文字；`skills/lab-experiments/SKILL.md`。

漏过的：
- 借卡通知曾唤醒所有项目会话（已改为定向只报给该机上有车道的项目）；连续事件曾让会话只处理第一条（SKILL 已明确醒来先重挂 wait 再逐条处理）；一次 OOM 拉高内存估时后会话曾换名/换 tag 绕开而未提报。

## 14. 硬约束

逐条对照 [AGENTS.md「只守真会出事的规则」](../AGENTS.md#只守真会出事的规则)：

- 平台只做像人的操作、验证码由用户输入、验证时不点真平台的最后一步。
- 主/备服务租约（只有主动东西）：两个看板服务同时跑时，采集、写 worker 输入、平台操作、借用、配置写回、发通知等一切主动动作必须先过 `lease.need` 或 `lease.primary`（备用节点写请求经 `serve.Handler._standby` 返回 409 `standby`）；新增主动动作或后台循环必核租约门。
- ssh 不新建连接：一律 `lan.ssh_run`；这件事会不会让每轮多一次连接。
- 热路径性能（每轮/每次请求的计算量、缓存、唤醒与远端探测）：见[第 17 维](#17-性能)。
- 服务器上不冗余扫盘：能用元数据就不遍历；临时文件放 `/tmp`，共享盘只写结果与日志。
- 不直接 kill 保活；组内别人的服务器只读（例外只有保活守护、借用、扫本地盘、临期强制续租与异常停机自动拉起，范围见 AGENTS.md）。
- 测试不弹授权框、不发通知，不碰真平台、不连服务器。

相关代码：`lease.need`、`lease.primary`、`serve.Handler._standby`、`lan.ssh_run`。

漏过的：
- 看门狗认定曾把对方的实验队列误判成确定的看门狗导致对方后续实验停摆（见第 4 维）。

### 页面二级操作

小菜单、短确认和短表单使用 AGENTS.md 约定的按钮旁浮窗；多行列表、多项选择用抽屉。具名任务抽屉保持单一职责，外提一级入口时拆出独立抽屉并从原设置抽屉删旧，不靠打开综合设置页滚动定位凑合。确认里的风险按“结论 → 要勾的 → 折叠细节”分层，长路径能断行。核对桌面定位、窄屏贴底、软键盘、Esc 和焦点返回。提交中切换操作或导航时，旧请求的回执不得关闭新弹窗或暴露一次性原文。

## 15. 多用户、权限与隔离

看板面向多成员共用，凡涉及数据投影、接口鉴权、缓存、通知或主机/项目归属的改动，必须逐项核对以下边界：

- **4 种身份边界**：
  - 管理员（`admin`）：可见全部公共主机、算力池、组内服务器与系统运维信息，具备平台操作（公网需另核 `public_ops`）与部署权限；但在日常工作台与个人私有主机上同样受隔离约束，不能无视机主所有权。
  - 普通池成员：仅可见本人项目、本人授权主机与所属算力池的聚合概况；看不到平台操作、保活、借用、账号管理、其他人的任务/路径/日志明细。
  - 个人机机主（`config.host_owner`）：独占本人个人独立机（`personal` / `owner_shared`）的管理权（配置编辑、共享授权与撤回、worker 启停/限流、清理等）及机主非抢占优先调度（`owner_projects`）。
  - 被共享访客（`users.is_non_owner_personal`）：即使该访客是管理员，在他人共享出来的个人主机上也只有使用权、没有管理权（管理接口统一 403），且仅限操作本人名下项目（`users.can_host_project`），目录围栏不豁免管理员且不受机主 `allow_outside_root` 豁免。
- **3 类视图边界**：
  - 公共与算力池资源占用视图：管理员在可见的公共主机、算力池主机与本人主机上保留各人各项目的真实在跑/排队/等待/推演/占用明细（不脱敏成匿名占位）；普通池成员在同一主机上必须经 `users._clean_host` / `users.clean_occ` 裁剪他人项目名、任务名、命令、路径与日志，仅留匿名占位与聚合负载 `other_load`。
  - 他人个人机脱敏/隐藏：`config.is_other_private_host` 对未授权的他人个人私有主机与 `member_auto` 主机，管理员与普通用户一视同仁全部隐藏；已共享个人机对非机主脱敏 `users` 列表与 `ssh_key_fp` 等敏感配置。
  - 日常工作台防打扰区：管理员日常工作台项目集合统一走 `users.admin_projects`（仅本人名下与历史无主项目），他人私人项目、他人个人机告警/租期提醒、他人临时主机事件不进管理员工作台与全局 `notices` / `wake`；项目缺文件等告警按 `per_user` 定向推给项目主人。
- **跨主机聚合字段与权限校验**：
  - 共享 `worker_home` 的跨主机汇总字段 `status.share`、`sched`（`overview.sched_view`）必须裁剪仅在隐藏私有机或他人个人机上运行的纯私有项目（`exclude_projs`、`_host_projects` 禁止读跨主机 `status.share`），防止私有项目名通过共享盘统计外泄到公共主机视图。
  - 共享盘按人投影 `disk.person_storage`（`VIEW_DISK`）将账号名/人员名匹配到共享盘一级目录时必须防撞名拦截（核对大小写与多账号绑定冲突），不得把他人目录错算成当前用户的存储用量。
  - 项目级可用算力范围 `projects.compute_scope` / `projects.check_compute_target` 必须贯穿主机列表、队列新增/登记/搬移、共享清单认领来源（`pool.claim_sources`）与项目快照收口（`collect.lanes_cfg`），禁止越权落到未授权或范围外主机。
- **`serve.ROUTES` 鉴权与公网边界**：
  - 所有新路由必须先登记进 `serve.ROUTES`，按需声明 `admin`、`ops`、`lan`、`own`（对象归属统一走 `serve.Handler._own` / `guard`，锁内复核只调 `guard`）；平台操作与借还必须 `admin=True, ops=True`（公网经 `users.can_ops` 检查账号 `public_ops` 与 `admin` 令牌作用域）；部署、worker 推送与池管理保持 `admin=True, lan=True`，严禁加“源地址 127.0.0.1 即放行”的捷径。
- **防串缓存与防快照污染硬要求**：
  - 凡按身份裁剪的 HTTP/视图缓存（`_OVERVIEW_CACHE`、`_HTML_CACHE`、`_RECORDS_CACHE`、`_EVENTS_RESP_CACHE`、`_HOST_SERIES_CACHE`、`_OVERVIEW_OCC_CACHE`、`_DISK_DETAIL_CACHE`）缓存键必须包含 `(who.name, who.role)`（经 `_overview_cache_parts` / `_vis_cache_parts` 生成）。
  - 视图裁剪函数（`users.view`、`_clean_host`、`clean_occ` 等）严禁原地修改共享 `snap` 及其嵌套字典/列表，必须返回拷贝后的新对象。
  - 凡改动多用户视图或响应缓存，**必须编写同进程“先管理员后普通用户”与“先普通用户后管理员”双序集成断言**，验证无串缓存、无字段泄露且不反向污染管理员视图。

相关代码：`users.access`、`users.admin_projects`、`users.view`、`users._clean_host`、`users.clean_occ`、`users.visible`、`users.can_ops`、`users.can_manage_host`、`users.is_non_owner_personal`、`users.can_host_project`、`config.is_other_private_host`、`config.host_kind`、`disk.person_storage`、`projects.compute_scope`、`serve.ROUTES`、`serve._overview_cache_parts`、`serve._vis_cache_parts`。

漏过的：
- 放开管理员在公共/算力池查看明细后，跨机 `status.share` 曾把他人私有机项目带入公共机视图（需 `exclude_projs` 裁剪）；个人独立机早期误给非机主管理员管理权与目录豁免；共享盘按人投影曾缺账号精确匹配与防撞名拦截；视图裁剪原地改 `snap` 或缓存键漏 `(who.name, who.role)` 会导致串视图。

## 16. 共有算力池与多主机形态

labmon 已演进为“共有算力池 + 多种异构主机形态”并存；改动调度、队列、存储、探针或页面时，必须核对各类池与主机形态的适用与排除边界：

- **共有算力池（`pool`）**：
  - 独占池与开放池入口约束：池配置经 `config.pools` 热读取、单机单池互斥强校验（`config.host_pool` / `pool.exclusive_pool`）；独占池与同池拆分的目标入口统一指向逻辑池 ID `pool:<id>`（`worker.pure.pool_host_id`），禁止绕过池直接把清单登记到独占池单台主机或跨池误搬。
  - 池只用共享队列：`pool.tick` 不落机、不搬清单，只记失联（冻结认领行）与出池卡统计；去处由各台开跑时的真放行决定（同盘多台非池主机一起跑走域 `domain` 共享清单）。新加跨主机逻辑绝不再让看板替各台估“立刻可放行”再搬清单，避免估不准来回抖动。
  - `member_weights` 人员权重与冷启动公平份额：成员权重经 `pool.pool_shares` 与 `fleet.pool_person_weights` 写入 `sched.json`，由 `fair_key` + `person_use` 跨机按人算公平份额；冷启动或低用量成员按权重优先获得认领与放行机会，多用户跨机仲裁需累加虚拟用量（`charge`）防待跑任务集中压向同一台机。
  - 纯算力池无个人主机用户的 GUI/CLI 闭环：当普通用户仅作为共有算力池成员使用、名下无个人 `[[hosts]]` 时，工作台导航（含共享盘入口）、按人共享盘投影（`disk.person_storage` / `labmon disk --me`）、`user_root_prefix` 目录围栏及 `labmon host list` / `worker` / `queue` 命令必须全部闭环，不因“无个人主机”隐藏入口或报错。
- **多主机形态适用与排除边界**：
  - **独立主机（`standalone`）**：统一经 `config.host_kind` 区分 `public` / `personal` / `owner_shared`（配置态与 `overview._host_entry()` 快照态 100% 等价）。无共享盘（`worker_home` 隔离、仅靠 `hist_shared.json` 转送估时历史且不串份额）；受本地工作盘准入闸门（`DISK_WARN_GB`/`DISK_STOP_GB` 含滞回）、敏感目录与 `user_root_prefix` 围栏约束；个人共享机支持机主非抢占优先（`owner_projects`）；兼容原生 Windows 与 macOS（Apple Silicon MPS 单逻辑卡互斥 `WHY["mps_busy"]`、桌面留核 `MACOS_RESERVE_CPUS`）。
  - **出站 HTTPS Agent 主机（`config.is_agent`）**：无入站 SSH，所有探测与控制只能经 `agent.py` 白名单 `ALLOWED_OPS` 与 `/api/agent/{sync,poll,ack,bundle}` 通道，严禁对 Agent 主机直接拼 SSH 命令；`lease.homes()` 排除 Agent 主机；支持防卡顿软上限 `mem_quota_gb` / `vram_quota_gb`。
  - **推模式临时主机（`ephemeral` / Colab）**：零 worker、无 SSH、不进入 `pool` 或共享清单认领，由客户端 `labmon_ephemeral.py` 推心跳至 `/api/ephemeral/push`（`ephemeral.py`）。仅参与运行态监控、归档拦截、远程停止请求与用量统计；实例释放后经 `cleanup` 收尾，绝不触发常驻主机掉线告警、保活或共享盘扫描逻辑。

相关代码：`pool.py`、`pool.claim_sources`、`depchain.dep_chain_wakes`、`config.pools`、`config.host_kind`、`config.is_standalone`、`config.is_agent`、`queuectl.user_root_prefix_for`、`agent.py`、`ephemeral.py`、`labmon/labmon_ephemeral.py`、`worker/osutil.py`。

漏过的：
- 早期看板凭估测跨机搬移清单曾导致单条清单在多台机间反复抖动，且并发搬移未累加虚拟用量会同时压向同一台空闲机；现已彻底收口为共享队列按真放行逐行认领。
- 纯算力池普通用户因无个人主机曾出现缺少共享盘入口、`user_root_prefix` 无法展开或 CLI 报错；推模式临时主机释放后若未与常驻主机隔离会残留陈旧速率或误报掉线。

## 17. 性能

热路径性能要尽可能优，包括：worker 每轮 tick 的准入与推演（`admit`、`simulate`、`forecast`，含共享清单积压推演），看板采集与 `pool.tick`，HTTP 高频读路径与页面轮询。下面每一问都要给出具体答案，不写“影响不大”：

- **最坏规模与复杂度**：按真实最坏规模估（例如主机数 × 共享清单数 × 每条行数 × 屏障/依赖数，写出各取多少），复杂度随哪一项怎么长；单轮/单次请求在这个规模下的耗时估算（实测或按单步耗时乘次数）。
- **余量**：这个耗时比下面的上限低多少：worker 单轮对 `STATUS_STALE_S`（`worker/pure.py` 的 `STALE_S`，超了别的主机和看板就当它不在）与 tick 间隔 `TICK`；看板一轮采集对采集周期；HTTP 响应对 `serve.COLLECT_HTTP_TIMEOUT` 与反代超时。余量不到一个数量级的要说明为什么够。
- **重复计算**：有没有在循环里嵌套整段重推（每个候选、每条清单各跑一遍 `simulate`）、每轮重复全量重算本可增量或复用上一轮结果的东西、同一份数据一轮读几遍。
- **缓存**：缓存键会不会被无关变化打穿（时间戳、mtime、无关字段进了键，导致每轮都不命中或条目越积越多）；进程内缓存有容量/内存上限并按稳定逻辑键原地覆写（如 `state.cached_json` 的 `_SNAP_CACHE_MAX`、`state.cached_rows` 的 `_ROWS_CACHE_MAX` 与 16 MiB 原始字节预算、`serve._ver_cache_put` 按逻辑键原地覆写 `(ver_sig, packed)`），不把不断变化的版本/mtime 元组直接当键让 RSS 长期爬坡。
- **唤醒与落盘**：防抖、只在真实状态跃迁时触发（如 `agent.sync_wakes` 仅在状态跃迁时唤醒采集、`collect._should_persist_hist` 写盘防抖），不让高频心跳或轮询无条件触发全量重算。
- **时间预算只作兜底**：给了时间预算或截断（超时作废、只算前 N 个）的，写明正常规模下根本碰不到它；不能拿预算代替算法优化，碰到预算时的结果要能看出“没算完”，不悄悄给错的数。
- **远端与资源上限**：每轮/每次多几次 ssh（一律 `lan.ssh_run` 长连接，多次查询打包成一条）、盘 I/O（能用元数据不遍历，见[第 14 维](#14-硬约束)）、内存上限；热路径或调度循环里不发无短路的串行远端探测；HTTP 高频读路径按需拆分重字段并复用 `ETag`/`304`，前端 `visPoll` 后台暂停轮询。
- **前端**：
  - 首屏与每次轮询的渲染耗时，按真实规模估（几十台主机、上百条清单、数月记录）。
  - 整页重绘还是局部更新；大列表是否分页、虚拟化或折叠后才渲染（懒渲染折叠里的重组件）。
  - 每次轮询的载荷大小；是否复用 `ETag`/`304`，后台标签是否经 `visPoll` 暂停轮询；重字段（曲线、占用、明细）是否按需拆成单独接口。
  - `common.js` 共用函数有没有在一次渲染里对同一份数据重复计算（循环里反复格式化、反复遍历全表）。
  - 改页面的 PR 给出渲染耗时或载荷大小的改前、改后数字（`tests.test_pages` 的 node DOM 桩里可计时，载荷按快照 JSON 字节数）。
- **参考成熟算法**（广义全领域要求见文首[「先参考现有成熟项目设计」](#先参考现有成熟项目设计)）：调度、推演、匹配这类算法优先参考成熟实现，不全自己写，如 Linux CFS/EEVDF、Slurm backfill、离散事件模拟事件堆，并在设计说明写清借鉴与取舍。
- **上线前基准**：涉及热路径或推演的改动，上线前必须用按真实最坏规模构造的基准测过；PR 正文给出改前、改后的耗时数字（同一台机器、同一输入），达不到上面写的余量不合并。
- **性能回归用例**：涉及热路径或推演的改动，按上面写的最坏规模构造输入（可用 `tests/fixtures.Hosts` 多主机夹具），断言耗时或调用次数的上限（调用次数优先，不依赖机器快慢；耗时上限留足 CI 余量）。

相关代码：`simulate`、`forecast`、`admit`、`STATUS_STALE_S`、`TICK`；`pool.tick`、`state.cached_json`、`state.cached_rows`、`serve._ver_cache_put`、`serve.COLLECT_HTTP_TIMEOUT`、`agent.sync_wakes`、`collect._should_persist_hist`、`lan.ssh_run`。

漏过的：
- 共享队列初版未估最坏规模耗时，真实规模下 worker 单轮推演近 5 分钟超 `STATUS_STALE_S`，导致看板误判掉线反复替换。
- 服务端缓存曾把含 `mtime`/版本的元组直接作键导致 RSS 长期爬坡；Agent 心跳无条件触发全量采集与写盘导致空闲 CPU 空转。
- 前端多轮返工（缺 `ETag`/`304`、后台轮询、首屏同步加载重组件与整包下发曲线/占用/磁盘明细）均源于设计阶段未估算真实规模的渲染耗时与载荷。

## 设计说明模板

贴在 Issue 评论里：

```markdown
## 设计说明

**目标**：要解决什么，现象或需求（附证据：主机、时刻、状态字段、日志行）。

**参考的现有做法**：按文首「先参考现有成熟项目设计」要求，列出查过的成熟开源项目与业界实践（按涉及领域覆盖新功能架构、异构算力/存储、调度/推演算法、权限隔离、重要前端交互等）及本仓库已有的同类功能，写清**查了哪些、借鉴什么、不照搬什么及理由**（既不闭门造车，也不盲目照搬重型依赖、守范围门槛）；未找到合适先例的写明查了哪些。

**方案**：怎么改，改哪几个函数；取代了什么旧做法（同一次提交删掉）。

**通用机制还是个案适配**：是一条以后同类情况都走的规则，还是只为眼前这个例子加的分支；个案适配写明为什么不做成通用的。

**失败与边界场景**：会出错的情况（worker 重启、对方回来用、时钟偏差、任务之间的空档、两件事同时发生……），
动手前先用测试桩与夹具试过，写试出了什么、方案因此改了什么。

**UI 类**（改页面时）：改前、改后各看到了什么，用文字写（截图自己看，不提交进分支；`gh` 传不了图片，要给图就在网页上编辑评论时拖进去）；复用了唯一实现表里哪些组件（`popConfirm`、`tlSvg`、`leaseHtml` 等），新写的为什么不能复用。

**逐维度影响**（docs/interactions.md；不涉及的写“无关”加一句理由）
1. 多主机：
2. 同机多项目：
3. 多卡：
4. 借来的主机：
5. 临时指令与截止：
6. 生命周期：
7. 主机与项目的进出：
8. 任务种类：
9. 真放行与推演：
10. 借用现有数据：
11. 数据契约：
12. 呈现与告警（会唤醒谁、会不会误报或重复）：
13. 实验会话侧：
14. 硬约束：
15. 多用户、权限与隔离：
16. 共有算力池与多主机形态：
17. 性能（最坏规模、单轮/单次耗时与余量、缓存键、参考的成熟算法、改前改后基准耗时、前端渲染耗时与载荷、性能回归用例）：

**要改的文档**：README / docs/… / SKILL.md / docs/concepts.md 唯一实现表

**要加的测试**：在旧代码上会失败的用例；多主机用例（tests/fixtures.Hosts）；页面快照与断言（改了页面时）；性能回归用例（涉及热路径或推演时，按真实最坏规模构造，断言调用次数或耗时上限）

**问题**（三类分开写；一个问题一句话，推荐项放第一位）
- 自己定：客观问题，写证据与结论。
- 按推荐先做：除“必须等”之外的主观与设计问题（措辞、缺省值、阈值、估计公式、准入策略、页面布局与细节、数据契约），写推荐项，接着实现，PR 正文再列一次。
- 必须等（直接影响维护者用法的事与安全类，见 AGENTS.md「事先同意的事与要等维护者的事」）：写选项与推荐，等维护者定。
```
