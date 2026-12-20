# 清单写法细则

[SKILL.md](SKILL.md)「一套统一实验流程」的展开说明。底层算法与调度机制见 [docs/worker.md](../../docs/worker.md)。

## 命令

一个课题用一个项目，同项目按资源类建长期清单。默认用 `labmon queue new` 自动建清单、配隔离 `.env` 并登记（同共享盘多机首选 `pool[:<池id>]` 或 `domain`）：

```bash
labmon project init <pool[:<池id>]|主机> <课题>                 # 建项目目录并列出共享资源
labmon queue new <pool[:<池id>]|domain|主机> <清单> [--env-from <已有清单>] [--par N] [--root <目录>] [--project <id>]
labmon queue ls --project <id> [--host <主机|pool>] [--jobs <清单>]
labmon queue par <pool[:<池id>]|domain|主机> <清单> <N> [--project <id>] [--root <目录>]
labmon queue add <pool[:<池id>]|domain|主机> <清单> --project <id> --line "名 | 命令" [--before <任务名>]
labmon queue rm <pool[:<池id>]|domain|主机> <清单> --project <id> --job <任务名> [--cascade-after] [--dry-run] [--force]
labmon queue kill <pool[:<池id>]|主机> <任务名> [--project <id>] [--requeue]
labmon queue retry <pool[:<池id>]|domain|主机> <清单> --project <id> (--job <任务名> [...] [--force] | --all-failed)
labmon queue log <pool[:<池id>]|主机> <清单> <任务名> --project <id>
labmon worker status <pool[:<池id>]|主机>
labmon worker fit <pool[:<池id>]|主机> <目录> <清单> --list --project <id>   # 评估可开几条车道
labmon worker fit <主机> <任务名>…                                           # 评估单任务能否放下
labmon worker start <主机> / labmon worker stop <主机> / labmon worker limit <主机> heavy=2
labmon worker clean <主机> [--project <id>] [--cache|--scratch] [--yes]     # 默认 --dry-run，只清自管缓存
labmon worker rm <pool[:<池id>]|主机> <目录> <清单>                          # 摘除废弃登记
```

- **队列改动全走 `labmon queue *`**：内置语法/重名/成环/窗口死锁校验、目录围栏、休眠唤醒与锁内原子操作；不手改 `.txt`/`.env`、不手删 `.failed`。项目 `restore` 或 `worker rm` 摘除旧清单后，`queue new --env-from <源>:<旧清单.txt>` 会自动复用同项目围栏内磁盘 `.env` 并隔离 `QUEUE_STATE`/`QUEUE_LOGS`（不存在则报 404）。
- **失败与废弃行处置**：失败留 `.failed` 并跳过，修好后用 `labmon queue retry` 重跑；确认不再重跑且有 `after=` 下游时，用 `labmon queue rm ... --cascade-after`（可先 `--dry-run` 预览）连同传递下游与残留标记一起清理（保留 `.done` 与 `afterany=` 行）。
- **共享清单冻结认领（失联/已归还主机）**：核对结果后，要重跑用 `labmon queue retry --force`，不重跑直接 `labmon queue rm --force`（可配 `--cascade-after`/`--dry-run`）；在线认领须先 `labmon queue kill`。
- 同清单插队重排、旧单机清单迁移（`queue move`）与手动补登（`worker add`）见文末[「进阶与附录」](#进阶与附录)。

## 文件放哪

用 `labmon host list --json` 查 `project_root` 和 `public_root`。脚本、`.env` 与 `needs=` 统一用 `$LABMON_PUBLIC/{datasets,weights,envs}`。根为空时先准备依赖，不拼接路径。仅需跨机共享时检查 `$LABMON_SHARED`。

| 类别 | 共享盘（默认无盘标签：集群机 / 共有算力池） | 本机盘（标签 `本机盘`：独立 SSH / Agent / 个人机） | 临时盘（标签 `临时盘`：Colab 等临时实例） |
|---|---|---|---|
| 代码、队列与长期产物 | `<共享根>/<本人目录>/projects/<项目>/`（以 `project init` 输出为准，不从主机工作根拼路径，不挂个人根目录） | `<data_root>/users/<账号>/projects/<项目>/`（小写账号，机主开启 `allow_outside_root` 后可原地运行，访客仍用本人目录） | 在 VM 热盘工作区运行，自动交付读取 `$LABMON_OUT_DIR` |
| 公共根 `$LABMON_PUBLIC` | 与 `$LABMON_SHARED` 相同，工作根可能在其下 | 本机配置的工作根，未配置时为空 | 显式公共根或挂载的 Drive 根，均未指定时为空。托管池按 [colab.md](colab.md) 准备个人输入 |
| 跨任务可重算缓存 | `$LABMON_CACHE`（容器 `/tmp`，续租清空，下游必写 `needs=`） | `$LABMON_CACHE`（`<data_root>/.tmp/cache`，本机持久，人工核查清理） | `$LABMON_CACHE`（随工作区回收） |
| 单任务临时文件 | `$LABMON_SCRATCH`（`/tmp/labmon/jobs`） | `$LABMON_SCRATCH`（`<data_root>/.tmp/jobs`，失败残留超过 7 天且无活跃引用时由 worker 自动清理） | `$LABMON_SCRATCH`（每次尝试独立） |
| 统一只读环境变量 | `$LABMON_PROJ` = 共享盘项目目录<br>`$LABMON_SHARED` = 共享盘根<br>`$LABMON_GPU_TYPE` / `$LABMON_VRAM_GIB` / `$LABMON_RAM_GIB` | `$LABMON_PROJ` = 本机项目目录<br>`$LABMON_SHARED` = `""`<br>`$LABMON_GPU_TYPE` / `$LABMON_VRAM_GIB` / `$LABMON_RAM_GIB` | `$LABMON_PROJ` = 项目工作区根<br>`$LABMON_SHARED` 默认空，手工 Agent 可指定已挂载的 `--drive-root`<br>`$LABMON_GPU_TYPE` / `$LABMON_VRAM_GIB` / `$LABMON_RAM_GIB`（Colab 池另注 5 项） |

- **一套脚本跨算力与硬件自省**：所有统一 worker（全部 11 类主机）启动任务时统一经 `apply_task_env` 注入只读环境变量：`$LABMON_PROJ`、`$LABMON_PUBLIC`、`$LABMON_SHARED`（兼容 `set -u` 下 `[ -n "$LABMON_SHARED" ]`）、`$LABMON_GPU_TYPE`（实际分配 GPU 型号，纯 CPU 任务为 `""`）、`$LABMON_VRAM_GIB`（实际分配卡中最小单卡显存 GiB，未知留空 `""` 绝不伪造 `0`）、`$LABMON_RAM_GIB`（任务环境实际可用内存 GiB，未知留空 `""`）。脚本可据此自动适配 `batch_size` 而无需硬编码卡型；最终产物与日志按上表存放，**高频随机读写、单任务临时和大数据集/权重预热优先落容器本地盘（`$LABMON_SCRATCH` / `$LABMON_CACHE` + `needs=`）**，避免压慢整组共享盘。
- **本机盘隔离**。用 `labmon project init <主机> <项目>` 建项目目录。独立 Linux 主机和 WSL2 的代码、队列、日志与虚拟环境都放在原生 Linux 文件系统（WSL2 用 ext4），不复用 Windows 等其他系统的旧环境。
  - 外部大盘的 `datasets/`、`weights/`、`archive/` 可软链到 `<data_root>/`，个人项目目录须通过目录围栏校验。跨盘挂载（如 WSL2 的 `/mnt/<盘>`）仅作只读数据源或历史冷归档，禁止用跨盘历史目录作 `--root`。DataLoader 读取大量小文件等高频随机读写须先将数据预热到原生盘的 `$LABMON_CACHE` 或 `$LABMON_SCRATCH`。
- **实验依赖一律装入独立环境目录**。共享盘主机、独立本机盘和个人机均禁止在系统全局 Python 或 `conda base` 直接 `pip install` 或修改系统环境。公共环境先在上表对应的 `envs/` 下查重，缺失按下方规则原子占位新建。项目私有增量依赖装进项目内 `.venv` 或独立 conda/venv 目录，在队列 `.env` 中用 `PY=` 显式指定解释器。
- **公共资源先查重**。固定主机和共有池以 `labmon project init` 列出的公共目录为准。`needs=$LABMON_PUBLIC/datasets/demo` 在独立机按本地依赖处理，在共享挂载点内按共享依赖处理。公共数据集与开源预训练底座模型不默认下载到个人项目，不跨人硬依赖他人个人目录。公共 `envs/`、`datasets/`、`weights/` 已有子目录只读共用，禁止修改、删除，绝不覆盖已有目录。缺失时按类型新增，遇共享盘只读联系管理员。
  - **开源底座权重**先查 `$LABMON_PUBLIC/weights/`，缺失时按下条建入公共 `weights/`。冷热双盘固定机优先写冷盘，再把 `weights/` 软链到工作根。禁止把 `HF_HOME` 或 `TORCH_HOME` 指向 `$LABMON_CACHE`（`.tmp/cache`）长期下载、存放底座权重。
  - **`datasets/`、`weights/`（静态资产）**：先写同级 `<名称>.tmp`，校验完整后同盘防嵌套原子改名——Linux 用 `mv -Tn <名称>.tmp <名称> && test ! -e <名称>.tmp`（`-T` 防嵌套移入已有目录，`-n` 防覆盖，接 `test ! -e` 确保目标已存在时立刻报错并保留 `.tmp` 待清理；macOS 无 `-T` 时先确认目标不存在再改名）。
  - **`envs/`（含绝对安装前缀的环境）**：**禁止**先建 `.tmp` 再改名（shebang 与绝对路径会写死 `.tmp`）。查重后先 `mkdir envs/<名称>` 原子占位（已存在即失败），直接在该最终路径创建（如 `uv venv envs/<名称>` / `python3 -m venv`）并验证核心入口可用；仅本次占位成功后创建失败才执行  `rm -rf envs/<名称>`（`conda-pack` 解压至最终路径后执行 `conda-unpack`）。
- **大中间权重写本机、压缩包用完即删**：单次 run 权重 > 5–10 GiB 或批量 sweep 预计总写入 > 30 GiB 的「训完即评、仅留 JSON/图表指标」逐层中间权重/probe/mapper/消融 checkpoint，写本机 `$LABMON_SCRATCH`（同任务内训完立即评测，仅把最终指标与极少数代表性权重写回共享盘并清理中间权重）；开跑批量 sweep 前先跑 `labmon disk` 核余量，确保预计总落盘不超过共享盘剩余空间的 15%。传到共享盘的 `.tar`/`.zip` 解压校验后立刻删原包；> 20 GiB 跨机中转暂存在同清单补一条 `after=<下游>`、`gpus=0` 的清理行。
- **共享清单跨容器盘守卫**：投给 `pool[:<id>]`/`domain` 时相邻任务可能落在不同物理机（续租也会清空容器本地盘，但共享盘 `.done` 仍在）。凡依赖容器本地盘或 `$LABMON_CACHE`，**必在行尾写 `needs=<本地><共享盘主副本>` 或命令开头写 `[ -f 路径 ] || 重新生成`**；强绑单机独有本地文件且不重算的任务直接挂单机清单。

## 清单行

- 格式 `名称|命令`，`#` 注释，资源提示写在行尾 ` # ` 后：
  `x4_s20|{ [ -f $LABMON_CACHE/w0.pt ] || $PY $LABMON_PROJ/cap.py --out $LABMON_CACHE/w0.pt; } && $PY $LABMON_PROJ/e4.py --w0 $LABMON_CACHE/w0.pt --out $LABMON_PROJ/runs/x4_s20   # est_min=216 vram=20 ram=30 tag=x4 needs=$LABMON_CACHE/w0.pt`
- 常用提示键：
  - `gpus=`：卡数（默认 1，`gpus=0` 或未写 `gpus=` 但写 `vram=0` 为不用卡）。
  - `vram=` / `ram=` / `est_min=` / `tag=` / `cpus=`：单卡显存（GiB）、内存（GiB）、单卡预估时长（分）、同类标识、核数。
  - `needs=`：本地缓存依赖（`needs=本地` 或 `needs=本地<主副本`）；`after=` / `afterany=`：任务依赖（跨清单/跨项目写 `项目/任务名`）；`gang=组名:人数`：多机 DDP 成组。
  - `exclusive=gpu|host|none`：独占模式（`gpus >= 2` 默认等效 `exclusive=gpu` 整卡独占，确需拼卡显式写 `exclusive=none`）；`io=heavy|light`：IO 标记。
  - `timeout_min=`（仅行尾 `#` 注释，全主机通用）：任务单调时钟硬超时（分钟，跨 worker 重启续算），超时优雅终止进程组并记 `.failed` 与 `timeout` 事件，防训练死循环。
  - Colab 先查 `labmon colab pools --json` 的 `effective_targets` 与 `accel_specs`。按用户顺位写 `# gpu=L4,A100`，只要 L4 写 `# gpu=L4`，只要至少 20 GB 显存写 `# vram=20`。整队同要求用 `labmon queue new colab:<池主> jobs.txt --gpu L4,A100`，行尾 `gpu=` 优先，纯 CPU 写 `# gpu=CPU`。无匹配先看追加回执，勿重复提交。详见 [Colab 选卡](colab.md#按任务选卡)。
  - Colab 行尾 `high_mem=1` 要求高系统内存，`max_cu=` 设置单任务 CU 预算保护上限（`max_cu=` 在分配前做并发余额预留防超订，运行期按估算账本提前止损并做最终对账，属预算保护而非绝对零超支）。
- 同名 `.env` 声明 `PY`、`QUEUE_STATE`、`QUEUE_LOGS`、`PYTHONPATH`（不同清单 `QUEUE_STATE` 必须隔离）。
- **Windows 标签主机**：原生 PowerShell 执行（不切 WSL2；可设 `LABMON_WIN_SHELL=cmd`），变量写 `$env:PY`；**PowerShell 5.1 不支持 `&&`/`||`**，多步命令拆成带 `after=` 的独立行、封装进 Python 或用 `; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }`。设 `PY=<路径>\python.exe` 自动前置同级 `Scripts`/`Library\bin` 到 `Path`。
- **单容器多卡模型并行（TP / PP / FSDP / DeepSpeed / `device_map="auto"`）**：
  - 行尾写 `gpus=2`/`gpus=4` 并如实填单卡最高 `vram=` 与整任务 `cpus=`；worker 自动导出 `LABMON_NGPUS`、`LABMON_MASTER_PORT`（不覆盖已有 `MASTER_PORT`）并按卡分摊未显式设置的 BLAS/OMP 线程数（`$LABMON_CPUS` 保持整任务核数）。
  - 推荐写法：`torchrun --nproc_per_node=$LABMON_NGPUS --master_port=$LABMON_MASTER_PORT train.py ...   # gpus=4 vram=30 cpus=16 est_min=120`。
  - **单卡与多卡均保留 UUID**。worker 默认按 `GPU-<UUID>` 绑定 `CUDA_VISIBLE_DEVICES`，避免 CUDA 默认 `FASTEST_FIRST` 与物理序号不同导致串卡。一行拆多个子进程时按逗号拆这个变量，每个子进程传完整 UUID。继承整组绑定的进程内用逻辑号 `0..N-1`，如物理卡 `0,2` 对应逻辑卡 `0,1`。
  - **框架强制解析整数**（如 vLLM 0.8.x 部分路径调用 `int()`）时，在同一容器用 `nvidia-smi --query-gpu=index,uuid,pci.bus_id --format=csv` 核对 NVML index 与 CUDA 按 `PCI_BUS_ID` 排序的序号一致、UUID 逐项匹配后，才用 `test -n "$LABMON_GPU_INDICES" && CUDA_DEVICE_ORDER=PCI_BUS_ID CUDA_VISIBLE_DEVICES="$LABMON_GPU_INDICES" python infer.py`。变量为空（CPU、MPS、MIG 或缺号）或顺序未确认时禁用整数替换。
  - **严禁 `deepspeed --include localhost:0,1`**（会覆盖 worker 注入的 UUID 版 `CUDA_VISIBLE_DEVICES` 致跑歪卡互踩）；直接让 DeepSpeed 继承 `CUDA_VISIBLE_DEVICES` 或改用 `torchrun`。
  - 容器 `/dev/shm < 2 GiB` 易引发多卡 `SIGBUS`，按提示调大 `--shm-size` 或临时设 `NCCL_SHM_DISABLE=1`。

## 进度行（必须）

每个任务须在代码内打印随真实步数推进的 `PROGRESS k/N`（至少每 epoch 或阶段一行，超 10 分钟按 step 打；flush 到 stdout/stderr；不用静态 `[[queues]].progress_re`）。看板仅在出现 `k > 0` 后认定有进度：

- **严禁外层 shell 假壳进度**（如 `echo "PROGRESS 0/1" && train && echo "PROGRESS 1/1"`），否则既无 ETA 仍会反复触发 `noprogress:`。
- **主流框架回调**：
  - 纯 PyTorch：`print(f"PROGRESS {epoch}/{epochs} loss={loss:.4f}", flush=True)`（`epoch` 从 1 起）；
  - Ultralytics：`model.add_callback("on_train_epoch_end", lambda t: print(f"PROGRESS {t.epoch + 1}/{t.epochs}", flush=True))`；
  - PyTorch Lightning：在 `on_train_epoch_end`（或长 epoch 的 `on_train_batch_end`）打 `PROGRESS {trainer.current_epoch + 1}/{trainer.max_epochs}`；
  - HuggingFace `Trainer`：仅主进程（`state.is_world_process_zero`）打 `PROGRESS {state.global_step}/{state.max_steps}`。
- **多折 / 多阶段**：优先拆成多行用 `after=` 串联；单任务串联须用贯穿全程、单调递增的累计进度（如 `PROGRESS 120/196 [fold=3]`），不得每阶段归 1。
- **刻度须与墙钟耗时大致同权**：看板按线性速度外推到分母 `N`，轻量验证/导出/打包阶段应折叠为 **1–2 步**，禁止与重训练 1:1 拼接（否则尾部 ETA 严重高估并触发 `progress_skew:`）：
  - 正例：90 epoch 重训练 + 90 文件轻量导出 → `tot = 92`（训练 `1/92..90/92`，验证 `91/92`，导出 `92/92`）；
  - 反例：等权拼成 `tot = 182`（训练跑完仅 `90/182`，尾部 2 分钟瞬跳 `182/182`）。

## SCM 长任务

- 提交前用 `labmon host list --project <id>` 核对剩余租期，按实际运行耗时填 `est_min`，计入保存断点和收尾，排队时间另算。默认租期 7 天，提前 30 分钟强续，单期最多 167 小时 30 分钟。实际时间看主机策略和本期截止。
- 优先按阶段拆行，用 `after=` 串联。把下一阶段必需的结果放到共享盘，保证换容器后可读。
- 无法拆分时定期把必要状态写入共享盘同目录临时文件，写完后原子替换断点。保留上一份有效断点，用短样例从干净环境重跑原命令，确认能恢复步数、权重和优化器状态。容器本地缓存会被清空，支持优雅停也不能替代可恢复断点。

## 估计：会话自行设定

- `est_min`：按独占单卡耗时如实填写（worker 结合历史自动折算；不写估时无法回填）；调整直接改清单，不改任务名或 tag。
- `vram=` / `ram=`：按实际需求如实估值，切勿虚写过大 `ram=`；跨模型复用旧 `tag` 时如实填大提示值即可（worker 会保守保护，无需换 `tag` 绕开）；收到 `ram_high:` 及时下调未开跑同类 `ram=`；OOM 时 worker 自动抬高同类估计，确认非程序 bug 后直接 `labmon queue retry`。
- `cpus=`：配额以 `labmon worker status <主机>` 为准（不看宿主机 `nproc`）；多线程/DataLoader 首次务必声明 `cpus=`，代码读取 `$LABMON_CPUS` 限线程防限流；脚本优先按 `$LABMON_ACCEL`（`cuda|mps|cpu`）选设备；纯 CPU 任务自动封顶并降优先级，严禁写 `cpus=0` 逃记账。

## 排到哪台、开不开并行

- **异构选机分流**：同时拥有个人本机、独立机、共有算力池或 Colab 池时，先按 [SKILL.md「多算力异构选机与分流」](SKILL.md#多算力异构选机与分流) 依任务形态选机（纯 CPU 与池拥堵时的中小 GPU/MPS 任务优先分流个人本机或空闲独立机，大显存/多卡/重度共享盘训练走算力池），跨机前后处理用 `after=` 衔接。
- **沿用长期清单**：新任务追加到同项目对应资源类清单末尾，用 `main_`、`abl_` 等前缀分计划项；废弃清单用 `labmon worker rm` 摘除。
- **并发与扩车道**：互不依赖的任务用 `labmon queue par` 调并行数，不拆清单；新批次先 `labmon worker fit <算力> <目录> <清单> --list --project <id>` 评估。同盘有借用机或资源释放时直接重跑 `fit --list` 并调大已有共享清单 `par`（不另建借用机单机直投清单）；收到 `par:` 提示直接按提示调大 `par`。
- **核对瓶颈**：卡吃不满且提示核跑满则调大 `cpus=`；提示被限流则减少代码线程/进程数。

## 依赖、成组与占位

- **依赖**：行尾写 `after=前置`（成功放行）或 `afterany=前置`（结束放行），跨清单/跨项目写 `项目/任务名`；所有运行 worker 的主机（含独立 SSH/Agent 与 Colab worker）均经看板中转支持跨主机依赖，推模式临时实例可作上游。并行清单遇不可自愈死依赖时会自动跳过窗口放行后续无依赖行，同时留 `dep:` 告警待修。禁止成环、窗口死锁或在 GPU 命令里 sleep 轮询。
- **成组（多机 DDP）**：共享盘多机各自清单行尾写 `gang=组名:人数` 并带 `--stop term` 登记（本机盘与共有算力池不支持 `gang=`）；任一成员失败则整组联动标 `.failed`，修好后 `queue retry`。
- **占位任务**：等待人工或外部数据时插按词含 `hold`/`pause` 的行（写 `est_min=`），满足条件正常退出，不手动 kill。
- **单元申请**：外部监督进程动态拉起短任务时可走 `labmon_worker.py slot` 申请资源（详见 [docs/worker.md「单元申请」](../../docs/worker.md#单元申请)）。

## 进阶与附录

以下仅在特定兜底场景使用：

- **同清单插队重排 / 旧单机清单迁移（`labmon queue move`）**：
  ```bash
  labmon queue move --project <id> --from <pool|主机>:<清单> --to <pool|主机>:<清单> --job <任务名> [--before <目标任务>]
  ```
  `--from` 与 `--to` 写同一清单即单锁原子重排（省 `--before` 置尾，指定 `--before` 插前，自动检环与窗口死锁）。
- **手动登记已有清单（`labmon worker add`）**：
  ```bash
  labmon worker add <pool[:<池id>]|domain|主机> <目录> <清单> --project <id> [--stop term] [--par N]
  ```
  仅在补登已有清单或变更 `--stop` 时使用；**labmon 绝不读取 `.env` 中的 `PAR`**（并发度唯一真相源是清单头 `# labmon: par=N`）；一条非共享清单只归一台，向新主机 `worker add` 等于从原主机搬走。
