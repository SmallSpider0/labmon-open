# 服务器端队列执行器（worker）

[`labmon/worker/`](../labmon/worker/) 与入口脚本 [`labmon/labmon_worker.py`](../labmon/labmon_worker.py) 一起打包部署到服务器上运行（单条 SSH 传 `worker_home/labmon_worker.py` 与 `worker_home/worker/`）。每台主机一个 worker，统一调度本机登记的所有队列：准入、公平份额、独占、临时指令与保活。仅依赖 Python 3.8 标准库，不 import 本包其余模块。

设计与依据见 [scheduler.md](scheduler.md)；工作台呈现见 [workbench.md](workbench.md)；状态字段契约见 [schema.md](schema.md)。

## 命令

经 `labmon worker …` 操作：命令行发往看板服务（`POST /api/worker/<动作>`），由看板复用的 SSH 长连接或出站 Agent 通道执行。`start`、`stop`、`limit` 需要 `admin` 令牌（`start` 仅限内网入口），实验会话的 `project` 令牌不可调用（详见 [api.md](api.md)）：

```bash
labmon worker start <主机>                                   # 部署 main 已提交版本并拉起；已在跑则等待本轮 tick 结束后无缝替换（最多 60 秒）
labmon worker add <主机> <ROOT> <JOBS> --project <id> [--gpus 0,1] [--stop term] [--par 2]
                                                             # 登记队列：ROOT 为服务器绝对路径，JOBS 相对 ROOT，--project 必写
labmon worker add pool[:<id>] <ROOT> <JOBS> --project <id>   # 登记到共有算力池共享队列（拒绝 --gpus 与 gang=），见 fleet.md「算力池」
labmon worker limit <主机> heavy=2                           # 设置同 tag 整机并发上限（heavy= 清除），各项目同名 tag 合并计数
labmon worker status <主机>                                  # 查看 CPU 配额、已登记队列（空着/已休眠）、在跑与等待任务、保活状态；普通用户仅见本人队列与匿名他人聚合负载
labmon worker fit <主机> <任务名> --project <id>              # 开并行车道前评估：复用真放行准入、同卡并行估时与 CPU/限流检查（普通用户必传 --project）
labmon worker fit <主机> <ROOT> <JOBS> --list --project <id> # 评估整条清单在同共享盘可用主机上还能开几条车道
labmon worker rm <主机> <ROOT> <JOBS>                        # 按清单路径撤登记（同 worker_home 失联/已归还主机可由在用主机代办）
labmon worker clean <主机|pool[:<id>]> [--project <id>] [--cache] [--scratch] [--dry-run] [--yes]
                                                             # 仅清理 <LABMON_LOCAL>/{cache,jobs} 自管缓存与已结束临时目录，默认 --dry-run，显式 --yes 才删
labmon worker reset-hist <主机|pool|all> --project <id> (--tag T | --name N | --all-tags)
                                                             # 写入轻量时间戳水印（<worker_home>/hist_reset.json），使此前资源峰值与 OOM 下限失效，不删 usage.jsonl
labmon worker stop <主机>                                    # 停 worker；在跑任务不受影响，下次启动时接管
```

临时指令（`labmon pause` 等）与单元申请见下文各节。

## 装在哪、写什么

worker 装在主机的 `worker_home`（缺省 `<data_root>/labmon`，同共享盘主机共用一份）。各主机登记、状态与日志位于 `hosts/<主机>/`：

| 文件 | 内容 |
|---|---|
| `queues/<目录哈希>.json` | 队列登记（目录、清单、项目、停法、限定的卡）；禁止两条不同清单共用同一 `QUEUE_STATE` |
| `status.json` | 每轮写出的状态快照（容量、GPU 进程归属、在跑/等待/旧队列任务、推演 `plan`、待跑 `todo`、公平份额 `share`、本地依赖、存储、临时指令），为看板 ↔ worker 契约。GPU 查询失败时 `info.gpus_stale=true`，旧卡仅供展示，实时利用率未知。准入和推演按无卡处理，成功采样后以本轮卡表为准，空表也生效 |
| `usage.jsonl` | 任务结束记录，每行一条（供估时、峰值、时长、公平份额与时间线使用） |
| `gang.json` | 本机成组成员状态与近 1 天结果，供同组跨主机读取（无成组行时不建） |
| `press.jsonl` | 每 5 分钟一行主机 CPU/读写压力与外部占用采样，留 14 天 |
| `events.jsonl` | 结构化事件流 |
| `worker.log` | 文本日志（慢 tick 耗时分解与崩溃堆栈记于此） |
| `overrides.json` | 本机临时指令（配 `.lock` 锁） |
| `limits.json` | 本机 `tag` 并发上限 |
| `eta.json`、`sched.json`、`returned.json`、`hist_shared.json`、`deps_board.json` | 看板主节点下发的控制文件（SSH 走长连接 stdin 落盘，Agent 随 sync 响应原子下发）：在跑进度预计结束、调度设置与份额/认领/权限配置、已归还主机表、独立主机跨机裁剪历史（仅喂估时与时长）、跨盘依赖中转快照 |
| `../hist_reset.json` | 位于 `worker_home` 根的历史峰值重置水印（90 天自动清理） |
| `stopped` | `labmon worker stop` 留下的停机标记：存在时看板不自动拉起 |

容器本地盘由 labmon 管理的目录为 `/tmp/labmon/`（独立主机缺省 `<data_root>/.tmp/`），存放单格临时目录、项目缓存与单元申请交换文件。独立主机启用 `WorkDisk` 仅扫描 `<data_root>` 并开启 `disk_gate` 准入闸门（默认预警 `20 GiB`、停止线 `10 GiB` + `2 GiB` 滞回，触发时只拦新任务、不杀在跑任务）；独立模式下不扫同盘同行，跨主机 `after=`/`afterany=` 由看板中转 `deps_board.json` 放行与推演。WSL2 下若 `data_root` 位于 `/mnt/[a-z]/` 会提示性能风险。

**macOS 轻量 POSIX 与 Apple Silicon MPS**：
- 启动经 `labmon_worker.py run --daemon`（无 Linux `setsid` 硬依赖）；无 `/proc`/cgroup/`nvidia-smi` 时回退 `ps` + `vm_stat` + `sysctl` + `os.statvfs`。
- macOS 缺省为桌面留 2 核（`cpu_quota` 可覆盖），小于 64 GiB 内存机器按 `min(8, max(1, 0.125 × limit))` 适配内存余量；个人机与固定机可配 `mem_quota_gb`、`vram_quota_gb` 软上限（免重启即时生效）。
- Apple Silicon 暴露单逻辑 MPS 卡（`uuid="mps-0"`、`backend="mps"`、`util=null`），保守容量 `min(0.65 × 总内存, max(1, 总内存 − 4 GiB))`（可经 `mps_vram_gb` 覆盖），默认单卡互斥（`gpus=0` 纯 CPU 照常并发），日志匹配 `MPS backend out of memory` 记为 `vram` OOM。

**原生 Windows Worker（不依赖 WSL2）**：
- 经薄适配层 `labmon/worker/osutil.py` 直接运行在原生 Windows：互斥锁走 Win32 `LockFileEx`，队列任务绑定 Win32 Job Object（优雅停发 `CTRL_BREAK_EVENT`，宽限满后 `TerminateJobObject` 清整棵子进程树，正常退出或 `--replace` 前 `detach()` 保活在跑任务）。
- 纯 CPU 降优先级映射为 `BELOW_NORMAL_PRIORITY_CLASS`；纯 Python 解析 `.env`（大小写不敏感合并环境变量，`PY` 指向存在的 `python.exe` 时自动前置注入其目录及 `Scripts`/`Library\bin` 到 `Path`），默认经 PowerShell 执行（`LABMON_WIN_SHELL=cmd` 可切 `cmd.exe`；PowerShell 5.1 多步命令用 `;` 配合 `$LASTEXITCODE` 或拆行加 `after=`）。
- GPU 复用 `nvidia-smi`，内存/CPU/进程树走 Win32 API，磁盘走 `shutil.disk_usage`，默认旁路 `keepalive`。常驻计划任务安装见 [deploy.md](deploy.md)。

## 清单与状态

- 清单每行 `名称|命令`，`#` 开头为注释；每次启动任务前重读，修改清单须写临时文件后原子替换。
- 同名 `.env` 读入并自动导出变量；worker 额外导出 `QUEUE_ROOT`、`PYTHONUNBUFFERED=1`，清除 `PYTHONPATH`，并统一注入只读环境变量 `LABMON_PROJ`（当前任务项目工作目录绝对路径）与 `LABMON_SHARED`（共享盘根路径或 Colab Drive 根路径，独立本机盘为空串）。
- 状态目录（`QUEUE_STATE`）含 `lock`、`current`（每行一个在跑任务：`名称 PID 开始日期 开始时刻 放行主机 [a<N>] t<epoch>`）、`<名称>.done`/`.failed`/`.rc`（共享队列另有待核验 `.verify`）、`queue.log`（带明确时区偏移）；存在 `paused` 时暂停放行。日志目录为 `QUEUE_LOGS`。
- **一条清单只归一台**：`worker add` 在共享盘登记锁 `<worker_home>/hosts/registry.lock` 内把同 `worker_home` 下其他主机的旧登记搬来（只删比本次旧的，并发登记不会互删）；原主机在跑任务继续跑完并自行收尾，新主机见 `current` 为他机放行时等待其收尾（`run_elsewhere`，标 `elsewhere`）。同 `worker_home`（或同独立机）禁止两条不同清单共用同一 `QUEUE_STATE`（登记时拒绝返回 409）。若原队列被摘除且状态目录被删但进程仍在，重启接管仍继续记账与收尾，不重建已删目录。
- **退出与重试**。退出码写入 `<名称>.rc`，成功留 `.done`，失败或信号终止留 `.failed`。用 `labmon queue retry` 重跑时，清单锁内先原子写 `QUEUE_STATE/.labmon-retries.json`，为目标行预留递增代次，`pending` 保存原标记签名和代次。清单修改时间递增并复读确认后，才收回认领、清理退出码，把 `.failed` 在原目录原子改名为放行凭据。退出时再次递增修改时间。中断后未放行的原标记仍属旧代，有凭据的行即使复用文件号和时间也按新代报告。提交版本后删除凭据，遗留项在下次成功重跑时回收。探针前后复核版本与放行状态，变化时舍弃本轮。503 可能已部分生效，请先核对清单。
- **状态目录身份**：首次重跑前用目录路径、文件号和可用的创建时刻生成摘要。首次预留时在摘要后加入随机标识，写入 `state_id`。没有目录创建时刻时，零代任务另取失败标记的文件号、可用的创建时刻和修改时刻生成摘要，预留时按任务存入 `initial_ids`，避免目录文件号复用压住新失败。未重跑行保持原标识，重跑行的序号只在对应版本文件内比较。切换或重建目录允许从零开始。看板按来源保留历史代次，旧回执不能覆盖新目录。共享队列的 `attempts.json` 仍只管逐行认领。
- **受控人工终止**：`labmon queue kill <host|pool> <job> [--requeue]` 写 `hosts/<主机>/kills.json`；worker 核对身份后向进程组发 `SIGTERM`，宽限 10 秒后发 `SIGKILL` 清孤儿子进程；默认写 `.failed` 防死循环重拉，带 `--requeue` 则按作废重排。
- **跑空自动休眠**：清单连续空满 2 天（`IDLE_REG_S`，无在跑与待办且未暂停）在清单短锁内复核签名与待办后转休眠（`sleeping: true`）。锁忙时下一轮重查，避免重跑清理途中睡回去。休眠期间只用文件签名检查清单是否变化，不再扫 `.env` 与状态目录；清单变动或重新登记立即唤醒。
- **日志与加速后端**：`<名称>.log` 追加写，每次开跑先写 `===== 时刻 labmon 开始（GPU …）=====` 分隔行；看板、进度与 OOM 检测只看本次分隔行之后，且界面展示折叠本次已逐字出现过的重复套话行。清单与 `slot` 统一导出 `LABMON_ACCEL`（`cuda` / `mps` / `cpu`）及下述绑卡变量。

### GPU 绑卡与整数卡号

NVIDIA 任务默认按分配顺序设置 `CUDA_VISIBLE_DEVICES=GPU-<UUID>,…`。CUDA 默认的 `FASTEST_FIRST` 枚举顺序可能与 `nvidia-smi` 不同，异构机上直接传整数可能跑到别人的卡。UUID 能指定物理卡，worker 重启缺少旧状态时也能据此接管。

普通 NVIDIA 物理卡同时导出 `LABMON_GPU_INDICES`，按 `nvidia-smi` 的 index 升序与 UUID 逐项对应。单卡可以是 `0`，两卡可以是 `0,2`。整机独占也只列实际分配的卡。纯 CPU、Apple MPS、MIG、其他非 NVIDIA 后端或任一卡缺少有效序号时，整个变量为空。清单加载 `.env` 后会恢复这个值。

- **一行任务拆子进程**时，按逗号拆原始 `CUDA_VISIBLE_DEVICES`，逐个把完整 UUID 传给对应子进程。进程继承整组绑定时，使用逻辑号 `0..N-1`。例如物理卡 `0,2` 在进程内是 `cuda:0` 和 `cuda:1`。
- **只接受整数的框架**（如 vLLM 0.8.5 的部分路径用 `int()` 解析卡号）才需转换。在任务所在容器运行 `nvidia-smi --query-gpu=index,uuid,pci.bus_id --format=csv`，确认按 PCI 总线排序后从 0 开始的 CUDA 序号与 NVML index 一致，且各序号对应分配的 UUID。若容器重编号、顺序不符或无法确认，保留 UUID。核对通过后仅对该命令设置：

```bash
test -n "$LABMON_GPU_INDICES" && CUDA_DEVICE_ORDER=PCI_BUS_ID CUDA_VISIBLE_DEVICES="$LABMON_GPU_INDICES" python infer.py
```

### 共享队列

共有算力池清单一律登记在 `hosts/<池伪主机 id>/shared/`（[fleet.md「算力池」](fleet.md#算力池)）；同共享盘项目多机共跑清单登记在域 `hosts/domain/shared/`。各消费者按看板下发 `sched.json` 中的 `claim`（`[{pool, projects}]`）读取共享清单并逐行认领，不再整条落机：

- **认领与并发撞车静默跳过**：开跑前在清单短锁 `<清单>.lock` 内重读清单、`current` 与标记，确认行仍在、未认领、无 `.done`/`.failed`/`.verify` 且全池已认领数 `< par` 后，递增 `attempts.json` 写入 `PID=0` 占位行，放锁起进程后再回写实 PID。多机并发撞车（刚被领走、标完、满 `par` 或行已删）时静默跳过并继续看下一行，不虚增虚拟充电也不记等待噪音。
- **多机单点预约排空**：共享清单完整支持 `exclusive=host|gpu` 与超 `wait_cap_min` 大任务，但每轮基于实时在跑快照与同伴 `shared_room` 计算各机相对最早可满足等待秒数，经 60 秒分桶 + 2 分钟滞回 + host id 确定性选出全池唯一 1 台预约机承接 `excl_hold` / `barrier` 排空（期间允许已知估时短任务回填，整机独占按整机全卡计入竞争期用量）；其余 $M-1$ 台标 `no_hold` 不留卡、不成屏障、照常满速运行（若此刻直接放得下仍零延迟抢跑）。预约机掉线、满盘、开内存闸门、`drain` 或遇外部进程时自动切至次快健康机。
- **窗口与失联冻结**：他机认领行不挡本机窗口；全池跑满 `par` 或余行全被认领属正常运行，不报等待。认领主机失联未标归还时该行冻结（`frozen`），他机不动；看板标归还后，池内任一台在锁内代收：有退出码按之落 `.done`/`.failed`，无退出码记 `<名称>.verify`（重启接管发现进程已失且无退出码亦记 `.verify`）。待核验行不进窗口，核对后用 `labmon queue retry --job <名>` 恢复；认领机失联满 10 分钟或已归还可用 `retry --force` / `rm --force` 作废认领，旧主机回归若核不到自己的 `current` 行则强制终止并标 `fenced` 作废重排。
- **积压推演（按连通分量合选一台）**：各消费者把推演口径快照写入 `shared_room`（含物理总显存、对齐真放行 `eff_free` 的可用显存、卡标记、`model`、CPU/内存余量、外部占用回归 `ext_reg`、稳态回收 `reclaim`、PS 工作量与参考并发度 `ps_cr`、在跑与计划行及压缩私有待排 `priv`）并在 `shared_lists[]` 报 `take` / `next`。无跨源重叠物理机时按池（或域+项目）选最早 `next`（10 分钟滞回）为唯一积压推演机；多池或域消费重叠物理机时，对 `(物理机 ↔ 共享来源)` 二分图求连通分量并合选 1 台联合推演，消除重复预约。推演复用真放行 `place`、`fair_key`、单点预约屏障与回填、按目标机型号查表/跨卡型换算估时及大队列流体推进（边界见[「推演 vs 真放行刻意简化边界」](#推演-vs-真放行刻意简化边界)）。
- **收尾与提交点**：锁内核对 `(名称, 主机, attempt)` 仍在才写标记并删 `current` 行（删行为提交点，之后才清 `.rc`、记日志/事件/用量与写回主副本）；锁不上记入 `unsettled` 逐轮重试，身份已被收回则按作废记账。共享盘短暂不可读时绝不当成“文件不存在”，一律本轮跳过、下轮重试。
- **借用机外援与同盘域**：同 `worker_home` 直接借来的主机（`caps` 含 `shq2`）由看板把借用项目对应池清单写入 `claim`，按自身借用预留与截止约束参与逐行认领；进入归还阶段后标 `drain` 仅收尾不领新行，换容器/归还后遗留孤儿认领由池内他机锁内代收。同盘域（`domain`，`caps` 含 `dom1`）让同 `worker_home` 上项目可用算力内的多台主机共领共享清单；一个项目的域固定在唯一一块共享盘上（由 `pool.domain_home` 定盘），并遵守目标池的目录围栏。

### 并行清单

互不依赖、需多条同时跑的清单在文件中写一行 `# labmon: par=N`（位置不限，取首处，范围 `1..32`，缺省 1；不读 `.env` 的 `PAR`，建议用 `labmon queue new --par` / `worker add --par` / `queue par` 修改）。

- **窗口与死依赖跳过**：按清单顺序取未完成且未在跑的前 `N − 在跑数` 行作为普通请求进入[准入](#准入)。上游仍在跑/排队的正常 `wait` 行继续占格防插队；而当 `N > 1`（含共享并行清单）遇到固有不可自愈死依赖（直接或传递的 `failed` / 满时限 `missing` / 固有显式环 `cycle`，且严格区分 `afterany=`）时，跳过窗口占格、允许后续健康行滑入执行，被跳过的死依赖行持续保留在 `waiting` 中确保告警不闪烁，修好上游重跑后自动恢复占格。
- **加行门槛与补位**：清单已有行在跑时，新增要卡行须满足：容器未 CFS 限流、目标卡未吃满（近 10 分钟利用率 `≥ 90%` `UTIL_FULL` 判满，降至 `< 85%` `UTIL_FULL_CLEAR` 才解除滞回）且无被 CPU 卡住的任务、距上次同清单加行满 60 秒（`PAR_STEP_S`，纯空卡免 60 秒爬坡）。近 10 分钟内曾同时跑到 `k` 行的清单在跑数低于 `k` 时允许立即**补位**（容器限流时不补）。推演区分瞬态 CFS 限流（10 分钟恢复窗 `GPAR_TRANSIENT_S`）与卡级满载并发基线 `card_cap`（绑定初始在跑任务生命期，前任滑窗残影按 10 分钟定时解除）。
- **身份与接管**：车道仍为清单本身，单行 key 为 `队列 key|任务名`，各行等待、独占与接管互不干扰；运行中调小 `par` 不停已在跑行，跑完不再补。

### 调 par 提示

清单并行窗口已占满且还有未开排行、而领它的主机此刻仍有余量卡时，worker 在推演车道写 `more`，看板出只给实验会话的 `par:` 提示（给出建议 `N` 与推演提前时长，详见 [workbench.md「调 par 提示」](workbench.md#调-par-提示)）：

- **余量卡**：通过加行门槛的卡，且近 10 分钟内该卡无新开跑 labmon 任务（避免刚开跑爬坡期误判）。
- **估算**：在当前快照副本上逐行调用 `place` 试放（多条占满清单按等待先后轮流试，不重复分配空卡；纯提示值无实测行仅放空卡并双向隔离）；建议值 `N = par + 各台合计可增行数`（上限 `PAR_MAX`）。换用新 `par` 整体重推一次对比完工时刻，提前不足 15 分钟（`PAR_GAIN_MIN_S`）不提示，超推演预算本轮跳过。

### 进度行

每个非占位清单任务均应在日志中输出进度行：

- **格式**：行内含 `PROGRESS k/N`（`N > 0`，后可附标签与指标，如 `PROGRESS 120/196 [eval] loss=0.31`），看板默认按 `PROGRESS (\d+)/(\d+)` 取本次运行最后一条。
- **频率与有效步进**：至少每 epoch 或阶段一行（超 10 分钟阶段内每几分钟一行），超 10 分钟且超平常间隔 3 倍无新进度则回退按估时推算。必须出现 `k > 0` 的真实步进才算有效进度（禁止外层 shell 伪造 `0/1` / `1/1` 假壳；仅停 `0/N` 且超估时满 30 分钟仍报 `noprogress:`）。
- **输出与多阶段**：打到 stdout/stderr 并及时 flush（Python 已设 `PYTHONUNBUFFERED=1`）；多阶段任务使用贯穿全程单调递增的总步数，避免高频 `\r` 无节制刷屏。

### 资源提示

行尾 `#` 后可写提示（提示键前不可为 `-` 或字母数字，避免误认命令行参数 `--ram=64`）：

- `gpus=N`（缺省 1；`0` 或未写 `gpus=` 且写了 `vram=0` 为纯 CPU）、`vram=X`（每卡显存 GiB）、`ram=X`（内存 GiB）、`cpus=N`（核数，无历史且确需多核时写）、`tag=<名>`、`exclusive=gpu|host|none`、`est_min=N`、`io=heavy|light`（仅记录）、`needs=…`、`after=…`、`afterany=…`、`gang=组名:人数`。
- **占位任务**：名字按词含 `hold` 或 `pause`（由 `_ . -` 或数字分隔，如 `hold_x`、`pause-1`，不含 `threshold`/`unpaused`）。占位任务一律不要卡、不独占、不受屏障与截止限制、不为它停保活、`pause --now` 不停它，时长仅按 `est_min`（带依赖时按依赖满足时刻）。等其他任务请直接用 `after=`，占位任务仅用于等待外部人工条件；不要在 GPU 任务命令开头写等待脚本空占显卡。

### 依赖

行尾写 `after=a,b`（全部成功才放行）或 `afterany=c`（跑完即可，不论成败），支持 `项目/任务名` 跨项目、跨清单、跨主机依赖：

```
train_s42|python train.py --seed 42        # est_min=300
eval_s42|python eval.py --seed 42          # gpus=1 est_min=30 after=train_s42
plot_all|python plot.py                    # gpus=0 est_min=5 after=eval_s42,eval_s43 afterany=proj_b/probe_x
```

- **跨主机可见性**：同共享盘主机互读 `status.json`（`todo`）与 `usage.jsonl`；跨共享盘、独立 SSH、出站 Agent 与 Colab 上游由看板主节点聚合下发 `hosts/<主机>/deps_board.json` 中转（随既有连接下发，按权限裁剪、整分钟时钟校正、5 分钟保活桶防写盘抖动）。`deps_board.json` 超 15 分钟（`DEPS_BOARD_STALE_S`）未更新时走 **fail-closed**：绝不放行跨主机依赖，陈旧外部 `pending` 在 24 小时（`DEP_STALE_S`）内保持等待不误报缺失。推模式 Colab 可作为上游被依赖，暂不支持作为下游声明 `after=`。
- **状态裁决优先级**：① 仍在跑或还会跑（本机未标完、同盘他机 `todo`、外部 `pending`，重启未停机 24 小时内有效）盖过旧结果；② 本机清单 `.done`/`.failed` 标记；③ 各机 `usage.jsonl` 与 `deps_board.json` 终态按最新 `t1` 胜出（作废重排不算）。
- **拦截与告警**：依赖未满足时不排位、不算等待、不停保活；被临时指令挡住的行仍检查不可自愈死依赖以免遮蔽报错。三类不可自愈依赖标 `dep`（`failed` / `missing` / `cycle`）并触发告警：`missing` 须持续满 2 分钟（`DEP_MISS_S`，跨重启继承）才报，防双端刚加行时误报；`cycle` 含串行清单顺序环、跨机环及并行窗口死锁（窗口全满且均等窗口外靠后行，提示将上游前移），触发时会经全局 `wake` 唤醒项目 `labmon wait`。通过线性传递闭包（区分 `after=` 与 `afterany=`）识别多波次传递死依赖，在 `par > 1` 清单中跳过窗口占格。
- **推演**：推演将任务排在依赖满足时刻，多跳链迭代收敛至多 6 遍；等待原因与 `plan` 同轮同源，上游排不上时标 `stuck` 与 `stuck_dep`。

### 成组

多机/多卡分布式训练需同时开跑时，成员分写在不同清单（串行同清单会成环）并标 `gang=组名:人数`（按 `项目 + 组名` 识别，不可用占位任务，不进算力池共享清单）：

- **状态同步**：各机在 `todo` 宣告成员，每轮推演后写 `hosts/<主机>/gang.json`（`wait`/`ready`/`run`/`done`/`fail`/`stop` 及预计 `eta`/`dur`/`cut`）。人数不一致或凑不齐持续满 2 分钟报 `dep` 告警。
- **先留后跑与一起开跑**：成员轮到且放得下时先留资源（`gang_hold`，留到全组最早齐备时刻，期间允许短任务回填，双组互卡按 `(项目, 组名)` 确定性让出，预计 2 分钟内齐备才停保活）。本机留好且他机 `ready`（1 分钟内新鲜）或刚 `run`（90 秒内）时同步放行（留资源期间每 2 秒轮询 `gang.json`）；rendezvous 地址由项目自行协调。
- **一起停**：任一同伴失败（含独占作废）则全组按登记停法停下并记 `.failed`（建议配 `--stop term`；未及开跑的同记失败）；同伴停下重排、所在机归还或开跑满 3 分钟同伴未跟上则全组停下重排（`voided.how="gang"`）。截止与回填按组内最长 `cut` 计。

### 本地目录与本地依赖

- 任务与单元启动时导出 `LABMON_SCRATCH`（`/tmp/labmon/jobs/<项目>/<任务>`，成功后删、失败保留）与 `LABMON_CACHE`（`/tmp/labmon/cache/<项目>`）；续租与容器重启会清空它们。
- 行尾 `needs=a,b`（支持变量与通配符）声明本地依赖：缺失且命令不会自补（无 `[ -f … ] ||`）则拦截并告警“缺本地文件”。写成 `needs=本地<共享盘主副本` 时，缺失则后台拷贝（写 `.part` 原子改名，记 `stage` 事件），主副本尚无则成功后回拷（`publish` 事件，不删主副本）。每 5 分钟汇总待跑任务本地依赖写进 `status.json` 的 `local`，供续租确认提示。
- **本地盘开机以来新写入**：容器根盘为带配额 overlay 时按根盘已用准确度量，否则仅扫 `/tmp/labmon`。后台限速（1000 IOPS）只扫描开机后变动目录，归并至前三级路径记入 `storage.wrote`（借用机从借入时刻起算）；同步采集容器私有 `/dev/shm` 已用与总量（`shm_total < 2 GiB` 且跑多卡任务时提示防 NCCL SHM `SIGBUS`）。看板汇总为 `lw`，超 1 GiB 时续租/关机/换人前须勾选确认（详见 [fleet.md「本地盘」](fleet.md#本地盘)）。

### 独占

行尾写 `exclusive=gpu`、`exclusive=host` 或 `exclusive=none`。多卡任务（`gpus >= 2`）未显式写 `exclusive=none` 时默认等效 `exclusive=gpu` 整卡独占保护（自动走预约排空，且显存让出不对多卡生效；`slot` 同样支持 `--exclusive none`）。

- <a id="秒崩修复缓冲期"></a>**秒崩修复缓冲期**。清单任务用至少两张卡（含拼卡）或整机独占，启动前已等满 15 分钟或曾实际触发独占留卡，扣除挂起后运行不超过 5 分钟且非零退出，结果提交后，原机从结束时起留卡 15 分钟。人工终止、作废重排、超时、占位和退出码未知不触发。同机同项目同队列连续最多两次，正常完成或运行超过 5 分钟清零。重启从 `prev.json` 恢复预约和计数。
  - 预约覆盖原卡，整机独占覆盖整机。其他任务预计时长乘 1.2 后能在截止前跑完才可回填预约资源，未知时长须等到期。其他卡照常调度。真放行、`fit`、单机和池推演共用准入判断。
  - 窗内 `labmon queue retry` 原任务，或在同项目同清单新加卡数和独占模式相同的任务，继承原等待起点并优先尝试。原有其他行不继承。暂停、依赖、截止与资源检查照常，已在跑的短任务继续跑。确认启动后消费预约，未启动则保留到期。主人或管理员可[延长一次或提前释放](workbench.md#管理修复缓冲期)。
- **留卡与回填**：轮到时先留卡/整机等已有 labmon 任务跑完腾空，期间预计在腾空前跑完的已知估时任务照常回填；被临时指令、依赖或其他原因挡住时当轮放掉留卡。跨轮保留的旧预约服从本轮 `admit` 顺序协调：重叠旧预约按准入顺序裁决，本轮因资源受阻未重新确认或被更前屏障取代时释放，独立无重叠预约继续保留原卡偏好。独占放行前发现新 GPU 进程时，按当前进程树复核归属。刚上卡的在跑任务子进程仍可等，外部进程占卡（或整机独占遇外部连续两轮占 ≥ 1 核 CPU）时不留卡，避免堵死整机。
- **作废与残留清理**：运行中连续两轮（约 20 秒）同卡/同机出现打扰进程则直接 `SIGTERM` 记“作废”并重排（经 `void:` 通知；占位任务与 `< 0.2` 核常驻监督进程不算打扰）。主进程退出后若同进程组/会话仍有残留子进程，收尾前自动先 `SIGTERM` 宽限再 `SIGKILL` 清净。用量行记录同卡/同机是否真独占供计时核对。

### 借来的主机给对方留余量

借用主机（[fleet.md「借用」](fleet.md#借用)）收到 `guest` 指令：仅允许借用项目使用，并携带给对方的预留 `keep`（显存、内存、CPU）。

- **预留扣减与退让**：对方轻用时借入的，放行扣减预留；对方用量（收不回内存 `anon` 与 CPU 均扣除己方任务及全部保活进程树，与探针同口径；对方另起、`ka.sh` 停不了的保活单卡禁放且其 CPU 另扣）超预留时：单卡超显存则该卡不放；内存连着两轮超 `keep.ram + max(0.5, 0.1 × keep.ram)` 或 CPU 连着两轮超 `keep.cpu + max(0.5, 0.2 × keep.cpu)`（且整机紧张或对方未轻载）时整机退让，回落至预留内 10 分钟后恢复；整机 `anon ≥ 95%` 硬底线立即生效。
- **说好不用时段（`keep.away`）**：约定对方不用期间不预扣未用部分、不判内存/CPU 超出；仅在出现新的对方 GPU 进程连着两轮（不含停不了的保活）或发生 `owner_oom` 时作废 `away` 并恢复普通预留规则。
- **快撞上限与被挤掉**：对方超预留且卡空闲 `< 1 GiB` 或容器 `anon ≥ 95%` 时标 `guest.tight` 提醒线下沟通，不强杀在跑任务。己方任务设 `oom_score_adj = 1000` 撞上限优先被内核牺牲；借用机上因容器 OOM 或对方同卡导致 CUDA OOM 失败的任务按被挤掉重排（同一任务最多 2 次，不记 `.failed` 与 `oom`）。`oom_kill` 增长且无己方任务在跑时记 `owner_oom` 提醒调高预留。

## 用量

worker 每轮（10 秒）现读主机容量与各任务 PSS 内存、核数、显存（`nvidia-smi` 宿主机 PID 经 `/proc/<pid>/sched` 映射回容器 PID），按 PPID 树及独立 `sid`/`pgid` 归集任务进程树（排除 worker 与其他任务）。任务结束向 `usage.jsonl` 追加一行：含 `t0`/`t1`、项目、峰值显存（合计与单卡最高 `vram_card_peak`）、峰值内存、核数与读写峰值、平均 GPU 利用率、已扣 SIGSTOP 挂起时长的 `min` 与 `sus`、退出码、估时、GPU 型号、`cards`、竞争期切片 `c_spans`、`wait`、`requeued`/`fenced`/`attempt`、`oom`、GPU 离卡段 `v_back`/`v_tail` 及同卡/同机伴跑者。

**OOM 识别**：非停下/作废的清单任务失败时，扫描本次分隔行后日志末尾 300 行 / 128 KiB 识别 CUDA OOM（`oom: "vram"`）；cgroup `oom_kill`/`failcnt` 增长且 `rc=137`、无退出码或日志含明确强杀证据（`SIGKILL`/`Signal 9`/`oom-killer`/`Killed`）且 `rc=1` 时记 `oom: "ram"`。被挤掉重排不记 `oom`。

### CPU 与读写

均通过 `/proc` 与 cgroup 累计计数 10 秒两轮求差，不另起线程、不遍历目录。

- **每任务与主机压力**：任务累计 `/proc/<pid>/io` 的 `rchar`/`wchar` 与 60 秒窗口峰值（`cores_peak`/`rd_peak`/`wr_peak`）；主机每分钟汇总 `info.press`（`thr` CFS 限流周期占比、`nfs` 共享盘读写延迟 `ms`/`ops`/`mib` 及是否偏慢 `slow`、`disk` 本地盘忙碌占比与 `await`、`psi` 压力）。
- **CPU 限流**：`thr ≥ 25%` 起算，降至 `< 10%` 结束（滞回），持续满 10 分钟触发限流告警并列出超核任务（1 分钟窗口核数 ≥ `LABMON_CPUS × 1.5` 且多 ≥ 1 核）与外部核数。
- **共享盘慢基线与让路**：每 5 分钟向 `press.jsonl` 记一行（留 14 天）；取近 14 天 `ops ≥ 2` 样本的 95 分位（下限 20 ms）作基线，超基线且 `ops ≥ 2` 判为共享盘慢。共享盘慢时暂停启动新的磁盘扫描与本地依赖拷贝（单件事最多推迟 30 分钟），并在运行任务已超同类历史预计时长 1.5 倍时记一次 `io_suspect` 事件（不告警、不拦准入）。
- **`LABMON_CPUS`、线程默认值与纯 CPU 降优先级**：开跑导出核数封顶至任务上限（至少 1）；默认将未设置的 `OMP_NUM_THREADS`/`MKL_NUM_THREADS`/`OPENBLAS_NUM_THREADS`/`NUMEXPR_NUM_THREADS` 设为 `LABMON_CPUS`（多卡任务按 `max(1, n // ngpu)` 分摊并导出 `LABMON_NGPUS` 与预分配空闲端口 `LABMON_MASTER_PORT`）。带 GPU 主机上非占位纯 CPU 任务自动降 `nice +10`（未绑 `cpuset` 的 Linux 容器同时错峰绑核）。
- **开跑核数提示（`cpu_fit`）**：运行满 10 分钟后判定。近 10 分钟窗口均值 ≥ `0.9 × give` 且 GPU 利用率 `< 50%` 时报 `low` 并按剩余配额均分给建议核数（若已显式固定线程数或历史给更高核时峰值未涨则抑制）；手写 `cpus=` 且全程 1 分钟峰值 ≤ `0.5 × give` 且少 ≥ 1 核时报 `high`（后续峰值抬头自动清除）。仅出只给实验会话的提示，不直接改准入。

## 准入

每个请求经唯一准入规则 `place` 结合资源快照判定，真放行与推演共用：

- **资源估计（`estimate`）**：显存（优先单卡最重峰值 `vram_card_peak`）与内存逐项独立按顺序查找：`同 tag 同名 (tag, base_name)` › `同 tag` › `同名`（近 5 次成功非 OOM 峰值最大值 × 1.1）› 清单提示值（`vram=`/`ram=`）› `同队列` › `0`。
  - **跨模型保守保护**：声明了 `tag` 但尚无自身 `tag_name` 历史而回退至粗粒度档时，若显式 `vram=` ≥ `2 × hist` 且多 ≥ `4 GiB`（或 `ram=` ≥ `2 × hist` 且多 ≥ `8 GiB`），改按清单提示值保守估算，待首条自身实测后自动切回。
  - **连续瘦身淘汰**：同一档最近连续 ≥ 3 次成功非 OOM 记录峰值均 `< 窗口最大值 × 50%` 且无同资源 OOM 时，截断旧离群高点。
  - **OOM 抬高**：取该档最近一次成功后的 OOM 记录，下限抬至 `max(放行估计 × 2, OOM 峰值 × 1.1)`（连续 OOM 逐次翻倍，封顶至整卡/整机），跑成功一次即回实测；粗粒度 `tag` 档 OOM 仅在新变体无自身画像时回退生效。
  - **CPU 估计与实测收敛**：清单 `cpus=` 优先，其次同类近 5 次 1 分钟峰值 × 1.1，缺省 1 核（`cpus=0` 不记账）。手写 `cpus=n (n ≥ 2)` 若有同类历史或同盘在跑满 10 分钟稳定同变体（且导出核数均 `≥ n`）的峰值 × 1.1 比 `n` 至少小 1 核，排队记账自动收敛至该值（开跑导出仍守 `n`）。
  - **封顶**：显存需求为 `估计 + 1 GiB`；按历史估超过整卡/整机可用量时按整卡/整机封顶（腾空即放），而手写提示值超物理上限直接报“放不下”。
- **开并行车道评估（`labmon worker fit`）**：复用真放行 `place`、闸门、临时指令、截止与排队屏障规则；另加三条保护：仅凭提示值无实测行只放空卡且双向隔离、卡上存在被 CPU 卡住任务时不加、容器限流时不开。`--list` 跳过未满足依赖/被依赖/成组/占位行，按各机空闲与负载试放并脱敏他人项目；`--list --json` 仅评估队首。
- **记账与运行中回收**：在跑任务按 `max(估计, 实测)` 记账。
  - **手写 `ram=` 保守收缩**：历史估或 OOM 下限内存绝不下调；仅手写 `ram=` 提示且同时满足全部 7 道防 OOM 护栏（扣挂起观察满 30 分钟且近 10 分钟稳定、目标 `max(peak × 1.5 + 2, 4, est × 0.25)` 且降幅 ≥ 4 GiB、实测突涨当轮撤销、整机物理水位 `0.75/0.65` 滞回熔断、容器 6 小时 OOM 冷却与本任务 OOM 永锁、借用机禁缩、不向未开排行传递）时保守收缩在跑记账，并给稳定峰值 `≤ 0.5 × ram`（差 ≥ 4 GiB）的任务出 `ram_high:` 提示。
  - **CPU 回收**：开跑满 3 分钟后，估计份替换为近 3 分钟窗口峰值（不超过导出核、不低于 1 核），与实测取大。
  - **显存让出**：命令用卡段结束（用卡进程全退满 3 分钟）且同类近 5 次带记录样本无回卡（至少 2 次完整成功）、无未归因显存、非独占/多卡/借用/Windows/MPS 时，显存改按实测记以提前释放卡位；若后续回卡则当轮恢复记账、同类禁让出，同卡任务因此 CUDA OOM 按被挤掉重排。
- **放行条件与资源闸门**：
  - 显存够 `估计 + 1 GiB`；内存（按收不回 `anon`，不算页缓存）够 `估计 + max(8 GiB, 上限 5%)`（物理水位低且仅因在跑未收缩手写 `ram=` 占账受阻时标 `ram_est`）；`anon > 90%` 开启内存闸门停放行不杀任务；独立主机另受本地盘 `disk_gate` 约束。
  - CPU 记账上限（Linux CFS 配额在向下取整基础上另扣 `max(1, round(quota × 0.08))` 安全留白）扣外部占核与在跑记账后足够；带 GPU 主机为 GPU 保留静态保底核 `min(max(2, 卡数 × 2), cpu_cap // 4)` 及此刻待跑 GPU 动态核预留，纯 CPU 任务可用核扣除此预留；纯 CPU 超核挤满核数而 GPU 空闲时，允许低核非独占 GPU 任务在保底核内弹性放行。
  - 多卡选卡按物理序号升序，`gpus=2` 优先 `(2k, 2k+1)` 相邻偶对；异构混池单卡任务优先落少卡机（真放行设 30 秒短宽限防饿死）。
  - **外部占卡（未归因显存差额）**：`used − sum(可见 compute-apps)`（过滤 `< 512 MiB` 底噪）`≥ 1.5 GiB` 或无可见/己方进程时利用率 `≥ 15%` 触发外部占卡（`< 1.0 GiB` 且利用率 `< 5%` 解除）。默认对该卡暂停放新 GPU 任务（`ext_gpu`，不成屏障、不告警不唤醒、不挡纯 CPU、保活让路，独占运行中连两轮作废）；设 `allow_shared_gpu = true` 后改为扣减未归因显存共享调度。
  - **放不下与 CPU 告警**：全停也放不下的标 `nofit` 不成屏障；仅 `cpu_est`/外部占核/超配额持续挡满 10 分钟才报 `cpu_wait` 告警，己方正常用核排队（`cpu`）不告警。
- **排序、公平份额与竞争期切片**：
  - 排序优先顺序（`admit`）：① 个人共享独立机机主本人项目非抢占优先（`owner_projects`）；② 按人竞争期加权用量 `cuse ÷ 人员权重`；③ 同人项目间 `focus` 优先，再比项目全量用量 `use ÷ 项目权重`；④ 项目内先来先跑。放行即预记预计卡·时（未知时长按保守 30 分钟预记）。
  - **竞争期动态切片 `c_spans`**：全口径存在 ≥ 2 个不同人员在跑或排队要非占位 GPU 卡时才判处于竞争态；单人独用不背人层债，竞争期推进在跑非占位 GPU 任务的 `c_spans` 写入 `usage.jsonl`，人层 `cuse` 仅按 `c_spans` 积分，项目层 `use` 照旧按全量积分（默认半衰期 24 小时）。
  - **口径与跨机同步**：算力池成员份额仅计池内成员主机（`pool_hosts`），池外机与借用机不计入池排位；池内同行状态每 15 秒重读，池外每 60 秒（过期只看状态内时间戳 `t`，不看文件 mtime）。`[sched]` 设置放主机清单，按人员短哈希随 `sched.json` 下发。
- **屏障与回填**：
  - 按排序首个卡在资源上且等满 `wait_cap_min`（缺省 30 分钟）的请求成屏障，排其后的仅预计在屏障放行前跑完（`× 1.2` 余量）的已知估时任务可回填；被临时指令挡住的时段不计入等待。具备屏障资格（等满 `wait_cap_min`、非占位、非 `no_hold`）的靠前请求试放时，本轮尚未轮到的后排旧独占预约临时让路，遇非资源失败自动恢复；真正形成屏障时清除后排旧预约，消除空卡互锁。真放行与单机推演共用同一 `admit(..., holds=...)` 协调规则。

## 预计时长

任务预计时长（分钟）由 `duration` 统一计算，供推演、回填与截止准入共用，按顺序查找：

1. **同型号同类历史**（同项目、去种子编号）：双方均有估时按 `实际/估时` 中位数折算（估时相同记录优先；估时不同且比值偏出 `[1/3, 3]` 视为旧估时写错，改取实际用时中位数），否则取实际用时中位数。
2. **同类在跑实时进度**：取看板 `eta.json` 中真正按日志进度外推的同类在跑任务总时长中位数。
3. **跨型号同类比值**：有 `est_min` 时借别的型号 GPU 同类 `实际/估时` 中位数（多机积压推演另支持基于共同任务类统计的跨卡型相对速度比 `speed_ratio` 换算）。
4. **同型号/跨型号借同类比值**：依次查 `同 tag` › `同名字前缀` › `同一清单` › `本项目`（每档取近 40 条成功记录按同卡并行数挑 20 条，偏出 `[1/3, 3]` 的仅在至少 2 个同类一致偏移且离中位数不超 3 倍时才借，至少 2 条才用该档）。冷启动防护：细粒度档刚出 1 条样本与更粗档方向冲突时向 `1.0` 等权收缩；0 样本新清单 `est_min ≥ 120` 分钟且 `≥ 3×` 项目历史估时中位数并超历史实测中位数时抑制项目级放大、退回清单估时。
5. **清单 `est_min`**（无估时且无历史则时长不明）。

同卡并行数筛选按 `|conc − k| / k` 就近取档（容差 `0.25`），区分单跑与多任务拼卡。占位任务仅按 `est_min`。

### 截止前按多久算

续租截止与约定归还前的准入按已含余量的 `cut` 判定：同类历史取 `max(中位数 × 1.2, 样本最长)`；在跑进度同取 `max(中位数 × 1.2, 最长)`；同型号借比值 `× 1.2`；跨型号或纯清单估时 `× 1.5`。回填按预计时长 `× 1.2`；成组取组内最长 `cut`。

## 推演

状态里的 `plan` 按 `admit` 与 `place` 同一套规则从此刻模拟至未来 7 天。基线快照 `sim_snapshot` 保留物理总显存、借用预留、外部占卡、外部 CPU 与默认 `owner`，保证在 `t = now`、同快照下，**凡真放行不可放行的任务，推演在下方白名单外绝不当场放行**。

### 推演 vs 真放行刻意简化边界

下表集中列明全部因 30 秒推演预算、实时异步过程或不可观测信号而刻意简化的合理差异，与代码中唯一常量 `forecast.SIM_ADMIT_SIMPLIFICATIONS` 保持 1:1 同步（单测自动校验双向一致；凡不在表内的 `t = now` 准入分叉均属 bug，必须收口至唯一实现）：

| 白名单键 | 真放行行为 | 推演刻意简化口径与理由 |
|---|---|---|
| `needs_staging` | `pre()` 触发共享盘至本地盘的异步 `stage_bg` 拷贝并在拷贝期间拦截 | 不模拟实时磁盘拷贝进度与瞬时 I/O 失败（不可观测、离线推演不触碰真实拷贝线程） |
| `par_step_cooldown` | 并行清单加行受 60 秒观察窗（`PAR_STEP_S`）节流（纯空卡豁免） | 推演不插 60 秒微步观察事件，直接按显存、利用率与 `card_cap` 推进（守 30 秒推演预算） |
| `mem_gate_transient` | 容器匿名页超 92% 时内存闸门 `gate` 暂停放行新任务 | 无法预测瞬时内存何时回落，私有长时排期不阻断（但共享清单 `take` 已同步置 `false` 与 `host_can_hold` 自洽） |
| `disk_gate_local_plan` | 独立主机本地盘低水位/超配额时 `disk_gate` 暂停放行新任务 | 需人工清理磁盘，无法预测恢复时刻，私有长时排期不阻断（但共享清单 `take` 已同步置 `false` 与 `host_can_hold` 自洽） |
| `guest_short_jitter` | 借用机对方超出预留或冷却期内立刻通过 `S["owner"]` 拦卡 | `sim_snapshot` 与长时 `Worker.forecast` / `_make_room` 默认仅保留 `ka` 与 `owner_extra=g_gpus`（过滤未满 `GUEST_STUCK_S` 瞬态抖动防误标永久 `stuck`）；`shadow` / `assign_pool_holds` 显式传 `keep_owner=True` 在 `t = now` 严格按 `S["owner"]` 拦截 |
| `anti_frag_grace` | 异构混池多卡机对少卡需求让步 30 秒宽限（`ANTI_FRAG_WAIT_S`）防异步竞态 | 推演在全局同步视角直接按 `card_fit_rank` 优先分配少卡机，无需空等 30 秒宽限 |
| `fallback_run_end_isolation` | 真准入、`hold_until`、`shadow`、`assign_pool_holds` 对无估时在跑任务严格保持 `t1 = None`（绝不乐观回填） | 推演释放层 `_sim_base` / `_rel_t1` 使用分层统计寿命 `est_t1`（`fallback_run_end`）释放资源防锁死 7 天，严格不污染真准入 `t1` |
| `future_ext_regression` | 真放行仅响应此刻实时观测，不预测外部进程何时退场 | 推演按 `press.jsonl` 历史画像外推未来离散退潮事件 `_ext_reg` 并输出保守上界 `eta_hi` |
| `fluid_far_horizon` | 真放行逐条实时准入 | 越过近景保护窗后大队列同质长尾切入流体批聚合近似（`FLUID_ENABLED`），满足 30 秒推演预算并在全部拐点回切精确 DES |
| `io_throttle_advisory` | 共享盘慢时仅记 `io_suspect` 事件告警、不阻断放行 | 两者均不因共享盘 IO 慢拦截准入 |

- 运行中任务的预计结束优先取看板 `eta.json`（占位任务除外），无则按 `开始 + 累计挂起 + 预计时长`；超预计的按已跑（扣挂起）的 20% 且至少 10 分钟外推。无估时在跑任务在真准入中保持 `t1 = None`，推演释放层按分层统计寿命中位数（同项目 › 同人 › 同机 › 全池 › 60 分钟）释放资源，防锁死 7 天。
- **Processor-Sharing（PS）拼卡动态速率与 `UTIL_FULL` 门控**：单机、算力池积压与远景流体推演在离散事件点按剩余归一化工作量动态重算同卡任务结束时间（优先实测多档拥挤曲线，无则按参考并发度 `c_ref` 归一化 `solo util` 倍率并夹紧 `[0.25, 12.0]`，避免已拼卡历史双重惩罚）；`par > 1` 加行与 `cap_new` 统一经 `UTIL_FULL` 拦截新增拼卡，截止与回填同步校验不把同卡在跑任务拖越界。
- **稳态资源回收事件**：推演事件堆复用 `cpu_warm`（3 分钟）、手写 `ram=` 收缩（30 分钟，满足 7 道护栏）与 `vram_release`（离卡 3 分钟或稳定尾段下界）在事件点释放资源，无充分证据时不乐观释放。
- **外部占用统计回归与保守上界 `eta_hi`**：基于 `press.jsonl` 近 14 天 `ext` 样本（不足 6 条或常驻占空比 `≥ 85%` 不回归；永不回归停不了的保活与借用预留）在 `t_reg ∈ [30m, 6h]` 离散回归稳态容量；若外部回归或无估时兜底带来显著不确定性（晚 ≥ 10 分钟且达剩余时长 10%）且预算充裕，输出可选保守上界 `eta_hi` 及 Top 3 瓶颈归因 `eta_reasons`。
- **私有队列统一事件堆与跨池连通分量联合推演**：各机 `shared_room` 附带压缩待排摘要 `priv` 与共享清单同入统一事件堆公平竞争；多池/同盘域存在重叠物理机时按连通分量合选 1 台联合推演（代理车道标 `proxy: true`）。共享清单推演（含精确 DES 与远景流体）均输出目标主机具体物理卡号 `gpus`（纯 CPU 与占位任务为 `[]`），`plan_lanes` 序列化时透传目标机整数卡号，供总览时间线直落每台主机对应卡行。
- **双层混合推演（近景精确 DES + 远景流体推进）**：近景保护窗内（30 分钟 / 前 32 条）及小队列（剩余同质块 `< 48` 条）100% 保持逐任务 PS 精确模拟；越过近景窗口后对连续同质长尾块复用真实 `place`/PS 探针按分层公平份额批量推进，在任一主机 `cut`、外部回归 `t_reg`、限流/回收事件、依赖解锁、份额追平或长尾留尾拐点精确回切 DES。
- **增量缓存与 30 秒预算兜底**：`usage.jsonl` 增量读取并按类建索引，份额由 `DecayAcc` 增量累加，屏障预约跨步复用；仅在关键输入变化时重推，否则每 2 分钟一次。单轮超 30 秒预算（`FORECAST_BUDGET_S`）则完成主推演后立即落盘并标 `plan.over`，跳过后续迭代与调 `par` 提示。

## 保活

保活按物理 GPU 卡集合逐卡管理（**闲哪张保哪张**，单卡与多卡同一逻辑）：

- **要卡停保活**：有 GPU 任务在跑、独占/成组留卡、整机独占、单卡机活跃请求与多卡机已限卡的活跃请求预先停对应卡保活并在 `$AGRI_ROOT/queues/labmon-<主机>/pid` 登记；多卡机未限卡请求不预先撤全机保活，准入选出目标卡后在启动前精准停目标卡保活，不闪断其余闲卡。被临时指令、依赖或无法放行挡住的请求不停保活。
- **空闲逐卡拉起与局部让路**：复用随 worker 部署的 `ka.sh` 与 `ka_bin/ka.env`（缺一不管保活）。每约 30 秒检查空闲卡：保活中出现外部 GPU 进程或外部占卡则仅停该卡让路；连续两次检查无任务、无他队列登记、无 GPU 进程且无外部占卡的闲卡，批量执行 `ka.sh start <闲卡列表>` 拉起保活并按卡记录进程组与出生时钟（`keepalive.mine`）。
- **拉锯与停不下**：已停卡上保活再被拉起则下一轮仅停该卡，非旧脚本退出拉起的记 `kafight` 事件并查 `events.log` 调用者与看门狗（近 1 小时触发主机告警，跨重启保留）。要卡时连续没停成满 2 分钟且至少 2 次标 `keepalive.stuck` 并告警，真放行/推演/`fit` 仅对卡住的卡按保活常驻算、其余卡照常回收；启动前停目标卡失败本轮一律不放行防 OOM。
- **看门狗与暂停前先看锁**：扫描 shell/python 脚本识别提到保活程序的看门狗，区分“确定的”与“可能的”（跳过下面在跑计算程序的对方实验队列）。借用主机上平时只列 `seen` 不预先暂停，仅在要卡时保活真被拉起才 `SIGSTOP` 暂停确定的看门狗（记入 `frozen.json`），还卡时核对 PID 与启动时刻后 `thaw` 恢复。暂停前读 `/proc/locks` 对比该看门狗平时持有的基线锁：若此刻多持临时锁（如拉起保活时持业务锁），推迟暂停与停保活（最多等 1 分钟），防止把对方锁死到还卡。
- **停不了的保活**：借用机上对方另起、`ka.sh` 认不出的保活（不匹配 `AGRI_KA_DIR/AGRI_KA_SCRIPT`）视为单卡超出预留，该卡不放新任务、不计入对方内存/CPU 用量，CPU 另从可用核扣除。

## 单元申请

自带监督进程、单元间有依赖的实验框架可不写清单，在每个单元命令前加前缀阻塞申请，放行后设好[绑卡变量](#gpu-绑卡与整数卡号)再 `exec` 原命令（进程号与退出码不变，退出即释放名额）：

```bash
python3 <worker_home>/labmon_worker.py slot --host <主机> --project <id> --name <单元名> --ram 30 --vram 4 [--gpus 1] [--tag heavy] [--exclusive gpu|host|none] [--cpus N] [--io heavy|light] [--est-min 分钟] [--stop term] [--log 路径] [--timeout 秒] -- <原命令…>
```

经容器本地 `/tmp/labmon/slots/` 交换文件（无 NFS 时钟偏差），约 2 秒内响应，`--timeout` 到期退出码 75。监督进程自身可登记为 `gpus=0` 清单任务随容器重启续跑，其内存/CPU 与所起单元分别记账、不重复计。

## 临时指令

项目级 `pause` / `focus` 默认全主机生效，存于主机清单 `[sched.pause]`/`[sched.focus]`（配 `[sched.pause_by]`），随 `sched.json` 下发；带 `--host` 的指令、`drain` 与看板 `deadline` 存于各机 `hosts/<主机>/overrides.json`。

```bash
labmon pause <项目> [--until 11-10] [--now]   # 停止放行新请求；--now 按登记停法停在跑任务（普通用户仅可改/撤自己下的暂停）
labmon resume <项目>
labmon focus <项目> --until 11-17             # 同人项目内优先，不越过他人
labmon unfocus <项目>
labmon pool pause pool:lab --minutes 30 --allow proj-a,proj-b --reason "腾空四卡"
labmon pool pause srv-a --until +1h --reason "硬件巡检"
labmon pool resume pool:lab
labmon drain <主机> [--until …]               # 主机停止放行新请求
labmon undrain <主机>
```

- **管理员暂停放行**。内网管理员用 `pool pause` 指定池入口或单机 ID，再次设置会替换该目标的规则。省略 `--allow` 会拦住所有新请求，包括新登记的清单、单元申请和占位任务。在跑任务自然结束，保活照常。放行名单只解除这一层限制，仍须符合主机权限、项目暂停、排空、截止和资源条件。多层同时生效时须逐层通过。
- **生效与恢复**。看板将 `[sched.target_pause]` 中对应的指令随 `sched.json` 发给当前各成员，包括后来入池的主机。池成员连本机队列也受限，池外代领机只限制该池的清单。以各机 `status.overrides` 回报为准，离线或未升级的 worker 无法保证应用新设置。可指定正整数分钟或 `--until` 时间（也认 Unix 秒），缺省持续到管理员执行 `pool resume`。worker 自行判断到期。推演把到期列为事件，届时重新参与排序与准入，仍可能等待资源。
- `--until` 支持日期时间（`11-10`、`11-10 18:30`、`明天 9:00`、`21:45`）或相对时长（`+30m`、`+3h`、`+2d`）。不带 `--host` 的 `pause --now` 会向各在线机发一次 `once` 停机并等待全局暂停送达（最多 30 分钟）。
- 看板自动下发 `deadline`（预备续租截止、借用约定归还、外租短租机 `lease_until` 提前 15 分钟安全缓冲）与 `guest`（借用主机约束）。
- 停法在登记时指定（`--stop`）：`boundary`（缺省，等本格跑完）、`term`（`SIGTERM`）、`file:<相对 ROOT 路径>`（校验不越出 ROOT）；被暂停停下的任务重排、不记失败。

## 事件

任务起止/失败/中断、闸门开关、内存高压（`anon / limit ≥ 90%` 每 5 分钟折叠，OOM 立即记）、临时指令（带 `act`/`okind`/`target`/`until` 供时间线绘制）、等待原因切换、本地依赖拷贝/发布、作废、被挤掉、对方超预留、队列跑完与 worker 启动写入 `hosts/<主机>/events.jsonl`（启动超 4000 行截留 2000 行）；看板将非任务起止事件续存入 `labmon.db` 的 `hostlog` 表（留 30 天）。

## 接管与重启

- worker 停止或 `--replace` 升级时在跑任务不停，新 worker 待旧 worker 本轮 tick 退出后接管；慢 IO（拷贝、扫盘）在后台线程执行。单轮 tick 超 60 秒（`TICK_SLOW_S`）在 `worker.log` 记录各阶段耗时，期间看板显示「worker 慢」不误替换。
- 容器重启后 `/tmp` 与进程清空，标有 `worker = "auto"` 的主机（含默认启用的出站 Agent 主机）由看板自动拉起，中断任务按清单重跑（断点续跑由实验脚本负责）。旧 `gpu_queue.sh` 锁仍存活时 worker 不碰该队列。

## 共享盘

- **目录规范**：`labmon project init <主机> [项目]` 在 `data_root` 下建规范目录并写入说明 `README.md`（原文 [`labmon/data_root_readme.md`](../labmon/data_root_readme.md)）：`projects/<项目>/` 放项目产物，`envs/`、`datasets/`、`weights/` 放各项目共用的环境、数据集和权重（**已有子目录只读共用、禁止原地修改/覆盖或删除；查重确认尚无副本时，`datasets/`·`weights/` 先写同级 `<名称>.tmp` 校验完整后再用 `mv -Tn <名称>.tmp <名称> && test ! -e <名称>.tmp` 防嵌套原子改名，`envs/` 禁止 `.tmp` 改名而须先 `mkdir envs/<名称>` 原子占位后直接在最终路径创建并验证可用，失败须 `rm -rf envs/<名称>` 清理**，绝不覆盖已有目录），`archive/<日期>/` 放归档，`labmon/` 放 worker。
- **用量统计**：主机清单写了 `shared` 的自用主机由唯一一台 worker 限速轮流扫描（借用机不扫）；登记清单的项目根拆到一级目录扫描，任一主机清单任务结束会触发对应项目目录提前重扫。详见 [fleet.md「共享盘」](fleet.md#共享盘)。
