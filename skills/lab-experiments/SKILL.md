---
name: lab-experiments
description: 本机所有科研项目在已接入 labmon 的算力（含实验室共享盘主机、共有算力池、独立 SSH/出站 Agent 主机、个人本机及 Colab 临时实例）上跑正式实验的统一做法：用 labmon 接入项目（先一次问清用户）、体检已接入的项目、写任务清单排队、暂停与插队、持续运行 labmon wait 盯看板和告警、等任务跑完、取回结果。凡是要在已接入 labmon 的远端服务器或本机上跑正式实验/耗时训练/评测/批处理，续跑、暂停、终止实验，看有哪些卡与主机、GPU 与队列状态、磁盘用量，回答实验何时跑完，或处理 labmon 告警时先读它。秒级短命令（单测、lint、快速调试）可直接本地运行；不用于已有独立远端管理工具的项目和一般服务器管理。
---

# 实验室算力统一实验规范

工具是 labmon，shell 里直接敲 `labmon`（`~/.config/labmon/client.toml` 指定看板地址）。项目自己的 `AGENTS.md` 比这里优先。
原则是**快**：不加快照哈希、逐次确认等流程，只守下面会真出事的规则。展开细则见同目录：清单与目录 [lists.md](lists.md)、告警处置 [alerts.md](alerts.md)、各客户端挂 `labmon wait` [sessions.md](sessions.md)、Colab 独有差异 [colab.md](colab.md)。

> **两种保活严格区分（不混称）**：
> - **GPU 空载保活**：集群平台防空闲回收的 CUDA 空载占位（由 worker 与 `ka.sh` 自动管，实验会话绝不碰）；
> - **会话/连接保活**：Colab 统一池模式下由池主本机 `labmon colab host` 自动维持；仅在跑的旧实例需本机后台跑 `labmon colab keepalive` 定时发短 exec 防 kernel 闲置回收。

## 红线

- **正式实验一律经 labmon 排队**：耗时训练、评测、批处理一律走 `labmon queue` 排队（含统一 Colab 池 `colab:<池主>`）、`labmon wait` 盯，个人本机与免 SSH 固定机同样如此。仅秒级短命令（单测、lint、快速调试）可直接本地跑。异常不私自绕开；遇工具缺陷或被迫绕过，处置完当次顺手补报 `labmon report`（见「主动提报」）。
- **不逃 CPU 记账**：耗核任务不写 `cpus=0`（只给几乎不占核的监督/等待脚本）；代码按 `$LABMON_CPUS` 限制线程与多进程数。
- **不 SSH kill 任务、不碰 GPU 空载保活**：中止在跑任务只用 `labmon queue kill`；绝不自行 `ka.sh start/stop` 或 kill **GPU 空载保活**进程。
- **不手改队列文件**：新建清单与 `.env`、调 `par`、增删行、重跑失败及共享清单冻结认领 `--force` 处置一律走 `labmon queue new / par / add / rm / retry`（[lists.md「命令」](lists.md#命令)），不手改 `.txt`/`.env`、不手删 `.failed`。
- **不绕开估计与告警**：被 OOM、旧峰值或告警挡住时，不改任务名、不换 tag、不拆清单绕开，按 [alerts.md](alerts.md) 处理（代码瘦身后用 `labmon worker reset-hist` 写水印）。
- **进度行要真**：每个任务打印随真实步数推进的 `PROGRESS k/N`（`k > 0` 才算有效进度），严禁外层 shell 打 `0/1`、`1/1` 假壳（[lists.md「进度行」](lists.md#进度行必须)）。
- **一个项目只一个会话挂 `labmon wait`**，严禁管道过滤输出（如 `2>&1 | grep`），挂法与退出码见 [sessions.md](sessions.md)。
- **所有主机都用独立环境目录**。共享盘主机、独立本机盘和个人机均禁止在系统全局 Python 或 `conda base` 直接 `pip install` 或修改系统环境。公共环境先在 `project init` 列出的 `envs/` 下查重，缺失才用 `mkdir envs/<名称>` 原子占位，在最终路径创建。仅当本次占位成功但创建失败时才执行 `rm -rf envs/<名称>`。项目私有增量依赖装进项目内 `.venv` 或独立 conda/venv 目录，队列 `.env` 用 `PY=` 显式指定解释器。
- **守目录隔离与共享盘安全写入**。队列与产物落 `projects/<项目>/`（`--root` 不挂个人根目录），脚本用 `$LABMON_PROJ` 与 `$LABMON_PUBLIC`，不跨人硬依赖他人个人目录。公共 `envs/`、`datasets/`、`weights/` 已有子目录只读共用，绝不覆盖已有目录。公共数据集与开源预训练底座模型不默认下载到个人项目，先用 `labmon disk public --domain bay --category datasets --json` 查目标主域（省略域可列全部，按 `remaining_count` 用 `--offset` 续查）。按返回的 `$LABMON_PUBLIC/...` 引用。共享盘协作读写、直接新建不覆写。待清理资源仍可读，新任务优先用替代版本。摘要缺项需核对 `labmon project init` 列出的公共目录，确认缺失后按 [文件放哪](lists.md#文件放哪) 用 `.tmp` + `mv -Tn` + `test ! -e` 防嵌套原子改名。单次 run 权重 > 5–10 GiB 或批量 sweep 预计总写入 > 30 GiB 的「训完即评、仅留 JSON/图表指标」逐层中间权重/probe/mapper/消融 checkpoint 写本机 `$LABMON_SCRATCH`（同任务内评完仅将指标与极少数代表性权重回写共享盘并清理中间权重，开跑批量 sweep 前先核估算总落盘 ≤ 共享盘剩余 15%）；压缩包解压校验后即删；不扫共享盘或 Drive（严禁 `du`/`find`，用量看 `labmon disk`）。
- **同一主机只用一条 SSH 长连接**。查目录、建目录、同步代码若分步执行，每次 `ssh` / `scp` 都带同一组参数 `-o ControlMaster=auto -o ControlPersist=10m -o ControlPath=~/.ssh/ssh-%C`。多文件打成一个 tar 包，禁止逐文件上传、连续裸连或轮询 SSH。连接超时立即停手，脚本和会话都禁止循环重试，以免延长源 IP 限流。见 [SSH 端口超时](alerts.md#ssh-端口超时)。
- **SCM 服务器默认每 7 天须重启续租，临期可能提前中断任务。禁止提交单期内跑不完且无法断点续跑的任务。** 长任务须拆分，或把断点持久化到共享盘并验证可恢复，见 [长任务安排](lists.md#scm-长任务)。
- **平台、租期、借卡、权重与优先由用户定**：会话不碰平台、不自行借卡、不改 `[sched]`。重启即容器重置：标了 `worker = "auto"` 的由看板拉起，否则 `labmon worker start <主机>`。
- **要用户亲手做的事同时推送**：登录、开工前一次问清、降级确认、Google Drive OAuth 授权等，对话里说的同时发 `labmon notify send`；首次接入尚未建立并登记 `monitor.toml` 前免发，项目登记后再按需推送。

## 首次使用与接入项目

**一篇论文 / 一个研究课题 = 一个项目（`id`）。** 主实验、消融、复现、调参都复用同一课题项目，例如统一用 `paper-foo`，别把 `exp1`、`abl-lr` 各建成项目。

先查 `command -v labmon`（Windows PowerShell 用 `Get-Command labmon`）与 `labmon host list`（未配置退 2，未登录退 3），缺命令请用户从看板「我的 → 账号与安装」运行安装脚本（Python ≥ 3.11），连不上核对 `client.toml` 与证书，未登录请用户 `labmon login`。

**先查已有项目。** 在看板核对同课题项目，确认不了就问用户。已有则用 `--project <已有id>` 在原项目追加任务，跳过下方新项目登记；不要按实验重复建项目或到处复制 `monitor.toml`。

**第 0 步：一次问清。** 先跑 `labmon host list`。托管 Colab 池跳过 `project init` 和 SSH 接入，按 [colab.md](colab.md) 准备输入。固定主机与共有池用 `labmon project init <算力>` 查看个人项目目录和公共资源。在**一条消息**里向用户确认（若当前客户端提供可点击选择题工具，如 Antigravity 的 `ask_question`、Claude Code 的 `AskUserQuestion`、Codex 的 `request_user_input`，直接调用该工具弹出选项让用户点选并将推荐项放第一位，避免只发大段纯文本问题列表；无此类 GUI 工具如纯终端 Gemini CLI 时，再退回简短编号文字提问）：
1. 看板标题与 id（推荐标题为课题名，id 为小写短名）；
2. 用哪些算力（参考 `labmon host list` 单表，借卡与否由用户定）；
3. 截止与里程碑（换算北京时间 = AoE + 20h）；
4. 本机取回路径（推荐项目内按日期建目录）；
5. 调度权重（推荐 1）与共用环境（优先复用 `envs/` 已有环境）。
*显存、内存、时长、依赖、进度行、cpus、tag 等由会话自己定，不问用户。*

**接入步骤**：
1. `labmon project init <主机|pool[:<id>]> <课题>` 按返回的项目目录上传代码，勿从主机 `data_root` 拼路径。只需上传时，可用一次 SSH 建目录并解包。将“项目目录”替换为返回路径。
   `tar -czf - src | ssh gpu01 'mkdir -p "项目目录" && tar -xzf - -C "项目目录"'`。
   所有 worker 任务统一用 `$LABMON_PUBLIC/{datasets,weights,envs}`。先确认根路径非空，空时不可拼接绝对路径。
2. 项目根目录建 `monitor.toml`（参考 `examples/monitor.toml`；普通用户最小模板如下，不写 `out_dir`/`[[hosts]]`/`[[queues]]`，车道由 `queue new` 自动生成）：
   ```toml
   id = "demo-paper"
   title = "示例论文课题"
   [[markers]]
   label = "阶段截止"
   date = "2026-12-20 20:00"   # 北京时间
   ```
3. `labmon check -c monitor.toml` 校验，`labmon project push -c monitor.toml` 登记。配置以看板登记版为准，`labmon wait` 自动双向同步（冲突先 `labmon project pull` 合并）。
4. 建首条队列并跑 10 秒 `gpus=0` 冒烟验证（`project init` 规范目录唯一存在时可省 `--root`）：
   ```bash
   labmon queue new <pool[:<id>]|主机> jobs.txt --root <项目目录> --project <id>
   labmon queue add <pool[:<id>]|主机> jobs.txt --project <id> --line 'smoke | python3 -c "import time; print(\"PROGRESS 1/2\", flush=True); time.sleep(2); print(\"PROGRESS 2/2\", flush=True)"  # gpus=0 est_min=1'
   ```

**同项目组织多组实验。** 远端清单与产物统一放在 `projects/<课题>/` 下。任务名用 `main_`、`abl_` 等前缀，默认开启的 `auto_groups` 会在看板自动分计划项；也可在同一项目按资源类维护多条长期清单。

**误建过细项目。** 等在跑任务结束、清完待跑任务后，用 `labmon project archive <id>` 收起误建项目。需清除看板记录时，请管理员在「已归档」点「永久删除」。

**已接入老项目体检**：清掉历史残留的 `[[queues]]`/过期检查/旧 **GPU 空载保活**段/已归还 `[[hosts]]`、项目文档里的旧直跑轮询说法及指向容器本地盘的旧 `.venv`；确认可重算缓存走 `$LABMON_CACHE`、开源底座权重走 `$LABMON_PUBLIC/weights/`、截止为北京时间、任务打真实 `PROGRESS k/N`，再用 `labmon check` 核验。

## 一套统一实验流程

所有算力共享同一套工作流；仅在 `labmon host list` 的「标签」列出现特定标签时，按下一节对照表多做一步：

1. **看可用算力**：运行 `labmon host list [--project <id>]`（兼容 `labmon hosts`，4 列单表 `算力 | 状态 | 卡 | 标签`，底部自动附带可用 Colab 池摘要；专查全部 Colab 池用 `labmon colab pools [--json]`）。项目配了「可用算力」时该范围是硬约束；收到 `page:compute:` 后重跑核对。**SCM 常驻机**的「租期到」是周期续租时间（重启容器、保留共享盘、重置本地盘，并非永久收回），用 `needs=` 恢复本地依赖、checkpoint 存共享盘。
2. **写清单与脚本**（详见 [lists.md](lists.md)）：
   - 先查 `labmon host list --json` 的 `project_root`（本人项目父目录）和 `public_root`（公共资源根）。任务用只读变量 `$LABMON_PROJ` 访问项目，公共资源用 `$LABMON_PUBLIC`。仅需跨机共享时检查 `$LABMON_SHARED` 和目标机挂载。独立机和托管 Colab 池的 `$LABMON_SHARED` 默认空，手工 Agent 只认经核验的 `--drive-root`。不要硬编码绝对路径。
   - **共享清单跨容器盘守卫**：投给 `pool[:<id>]`/`domain` 时，凡依赖本地盘文件或 `$LABMON_CACHE` 必写 `needs=<本地><主副本>` 或命令开头 `[ -f 路径 ] || 重新生成`；强绑单机独有本地文件则挂单机清单。
   - **防共享盘 IO 抖动与防撑爆**：开源预训练底座模型先查 `$LABMON_PUBLIC/weights/`，缺失按[文件放哪](lists.md#文件放哪)补入，禁止用 `HF_HOME` 或 `TORCH_HOME` 在 `$LABMON_CACHE` 囤放底座。公共数据集优先复用 `datasets/`；高频随机读写、数据预热及大中间权重（单次 > 5–10 GiB 或批量 sweep 预计 > 30 GiB 的训完即评 checkpoint）落容器本地盘（`$LABMON_SCRATCH`/`$LABMON_CACHE` + `needs=`），开跑批量 sweep 前估算总落盘不超过共享盘剩余 15%，最终指标与极少数代表性权重落共享盘；收到 `disk:`/`disk_person:`/`bigwrite:` 告警按 [alerts.md](alerts.md) 立即止损处置，严禁无视继续写满。
   - **并发与依赖**：单条多卡任务（`gpus=N`）只在同一台物理机运行，不跨机拼卡。同共享盘多机默认投 `pool[:<id>]` 或 `domain` 自动认领，扩并发先 `labmon worker fit … --list` 再 `labmon queue par`（不拆清单）；前后关系写 `after=`/`afterany=`（所有 worker 主机均支持跨机依赖，主动上报临时实例可作上游），多机 DDP 写 `gang=组名:人数`；前训练后 CPU 汇总不必为腾显存拆行。
3. **建队列与开跑**：代码打包 tar 同步后，走 `labmon queue new / add / rm / par / retry`（[lists.md「命令」](lists.md#命令)；`queue move` 与 `worker add` 见 [lists.md「进阶与附录」](lists.md#进阶与附录)）。
4. **挂 `labmon wait` 盯与处理告警**：按 [sessions.md](sessions.md) 后台挂 `labmon wait -c monitor.toml [--job <名>]`。退 1 时**先重挂 wait 再按 [alerts.md](alerts.md) 当次闭环**；退 0/4 结束；退 5 自主 `labmon update`（源码安装退 3 在源码仓 git 更新）。
5. **查状态、停与收尾**：
   - 综合状态与推演 ETA 看 `labmon status [项目]`（不拿 `est_min` 自己外推）；其余：`labmon worker status`、`labmon disk [--me]`、`labmon worker clean`、`labmon records`。
   - 临时让路 `labmon pause/resume`；中止单任务 `labmon queue kill`；清过时峰值 `labmon worker reset-hist`。
   - 完成后打包取回至约定的本机新目录（不覆盖已有产物）；共享盘主机失联后废弃单机清单可用 `labmon worker rm` 经同盘主机撤登记。

## 多算力异构选机与分流

同时有个人本机、公共独立机、共有算力池或 Colab 池时，提交前先看 `labmon host list` 与 `labmon status`，对照能力标签（共享盘 / `本机盘` / `Mac MPS` / `纯 CPU`、显存与卡数）和排队拥堵按任务形态主动分流，不要习惯性把全部任务都堆进算力池：

- **纯 CPU 任务（数据清洗、预处理、汇总出图、统计评测、轻量脚本）**：优先分流到**个人本机**或空闲 CPU 主机，避免挤占高配 GPU 机与算力池的 CPU 配额。
- **中小规模 GPU / MPS 任务（显存适配、单卡小模型消融、快速验证）**：当共有算力池排队拥堵时，主动分流到**个人独显 / Mac MPS 本机**或空闲独立 GPU 主机；投无共享盘主机（`本机盘`，`$LABMON_SHARED=""`）前先核对本机公共资源，确认代码与小数据已就绪。
- **大显存、多卡或重度依赖共享盘大数据集的正式训练**：投**共有算力池**（或高配共享盘主机）；需要衔接本机前后处理时，用跨主机 `after=` 串联（所有 worker 主机均支持跨机依赖，见 [lists.md](lists.md#依赖成组与占位)）。

## 看到某个标签时多做一步

看 `labmon host list` 的「标签」列；无对应标签直接走上方统一流程：

| `labmon host list` 标签 | 多做一步 / 差异说明 |
|---|---|
| （无标签） | 默认共享盘常驻自用机；**GPU 空载保活**由 worker 自动管，会话不碰。 |
| `共有池·独占` / `共有池·开放` / `池·<名>` | 经 `pool[:<id>]` 登记与操作（独占池禁直投单台）；`par=N` 为全池合计；禁 `--gpus` 与 `gang=`；经入口机 SSH 传代码。 |
| `借自 <人>` / `借来` | 借还由用户在看板定；与共有池同共享盘且无特殊硬件/多卡要求时，**默认投给 `pool[:<id>]` 并调大 `par`，不另建借用机单机直投清单**（借用机自动代领、归还零搬迁）；仅异盘、独有硬件或需 `gang=`/`--gpus` 时单投；对方 **GPU 空载保活**由 worker 处理。 |
| `个人` / `个人·共享` | 仅机主及授权成员可用，机主非抢占优先；防卡顿可配 `--cpu-quota`/`--mem-quota`/`--vram-quota`；私有本机原地直跑需 `--allow-outside-root`。 |
| `限时归还` / `外租限时` / `外租` | 长任务必写 `est_min=` 触发截止准入；到期前提前回传核对产物；续租用 `labmon host edit --until`，退租先 `worker rm` 再 `host return`。 |
| `限时计费` | 按时/CU 计费且有 24h 上限；**新任务投给托管 Colab 池 `colab:<池主>`**。用户说「用 Colab 跑」时先静默执行 `labmon colab pools --json`（人类阅读 `labmon colab pools`）查看可用池（核对 `drive_sync_ready`、`my_drive`、允许顺位 `effective_targets` 和规格费率 `accel_specs`）、待接受邀请与本人共享目录（若有未接受邀请，提醒用户本人在看板 `#/colab` 确认 Google 邮箱接受；加入后自动发现 `my_drive.folder_id`，不手抄目录 ID）：1 池直投并回报现状；多池按线索唯一匹配或按 `labmon queue ls` 沿用本项目已有池并提示可切；多池首次使用一次列状态并推荐在线、余额足、排队少的池请用户确认（完整细则见 [colab.md](colab.md#10-多池发现与透明路由用户说用-colab-跑时)）。成员 AI 主流程为先确保本机已完成一次 `labmon colab drive-login`（纯 Python Drive-only 授权，自动拉取看板团队桌面 OAuth 客户端，零外部同步依赖）→ `labmon colab drive push`（仅轻量源码与配置；数据集/底座权重等大资产默认投轻量 CPU/低耗卡任务在 Colab VM 内网直接下载落盘 Drive；热卡增量依赖用 `python3 -m venv --system-site-packages .venv` 复用自动注入的 `PIP_CACHE_DIR=/tmp/labmon/pip-cache`，不改全局 Python）→ `labmon queue new/add colab:<池主> jobs.txt --project <id>`（把“优先 L4，满了用 A100”写成 `# gpu=L4,A100`，整队相同用 `queue new --gpu L4,A100`，只要求显存下限用 `# vram=20`。另支持 `high_mem=`/`timeout_min=`/`max_cu=` 与 `drive=<相对子目录>`/`drive=none`/`pull=none`；`queue kill` 默认保卡停单，加 `--release` 才停止并释卡）→ `labmon wait`（自动等产物与完整日志交付并打印 `fetch_command`）→ `labmon colab drive fetch`（查看目录可用 `labmon colab drive ls`）。成员无需装 `google-colab-cli` 或启动供给端；池主通过 `labmon colab drive-login` + `labmon colab drive-setup` 一步同时打通目录共享与远端 VM 全自动三段同步（绝不向远端 VM 下发宽权限 Colab 登录令牌）。旧实例核对任务结束和产物交付后再用 `labmon colab stop` 收尾（[colab.md](colab.md)）。 |
| `本机盘` | 独立工作盘，`$LABMON_SHARED=""`；先 `project init`（WSL2 放原生 ext4）；支持跨机 `after=`/`afterany=`，不支持 `gang=`、`domain`、算力池与跨盘搬登记；`disk_low:` 先 `worker clean`。 |
| `临时盘` | 实例释放即清本地盘；Colab 池自动同步就绪时由供给端自动检测 `.sync_token` 增量回传断点（长任务 >30m 脚本每 25m 写稳定偶数代断点）并在结束后自动回传产物与完整日志，正常上传不报抢救，同步失败进入限时抢救期间勿删目录或重提（[colab.md](colab.md)）。 |
| `客户端直连` | 本机客户端主动连接看板（无需开放 SSH 端口）；看日志用 `labmon queue log`，轮换令牌用 `labmon host token --rotate`；文件按已有同步入口进出。 |
| `主动上报` | 备用监控模式（Notebook `track()`/`attach`/`relay`），无 worker；Colab 新任务统一走统一 Colab 池 `colab:<池主>`（`labmon queue` 排队 + 池主本机 `labmon colab host`），旧实例按 [colab.md](colab.md) 保活与收尾。 |
| `Windows` | 原生 PowerShell 经 `labmon queue` 跑，不切 WSL2；Python `subprocess` 先 `shutil.which("labmon")`；PowerShell 5.1 不用 `&&`（[lists.md](lists.md#清单行)）。 |
| `Mac MPS` / `macOS` | 默认留 2 核给桌面；Apple Silicon 单卡互斥并导出 `LABMON_ACCEL=mps`；隔离副本可用 `git worktree add --detach` 或 `cp -cR`。 |
| `TPU` / `纯 CPU` | `纯 CPU` 仅跑 `gpus=0`；`TPU` 按框架选设备，均守 `$LABMON_CPUS` 上限。 |

*新增外部机用 `labmon host add <id> --ssh user@host`（零私钥上传，只授权看板公钥）或 `--transport agent`；绝不读取或上传用户本机私钥。*

## 主动通知用户

只在**必须由用户亲自操作或拍板、不然推进不下去**时（登录、验证码、授权、降级确认、扩算力、借卡、续租、删大文件、关键路径全阻），发一条短消息（首次接入尚未建立并登记 `monitor.toml` 前免发，项目登记后再按需推送）：
```bash
labmon notify send "一句话说明阻塞原因与需要用户做的事" [--project <id>] [--title "简短标题"]
```
常规进度、瞬时错误与 `labmon wait` 已覆盖告警不发；被拦或限流时不循环重试、不换项目名绕开。

## 主动提报 labmon 问题与改进建议

遇到调度/推演/告警/命令异常（`--kind bug`）或使用摩擦/文档缺漏（`--kind friction` / `--kind idea`），**发现即直接提报，不等请示**；靠手动补偿绕过后当次务必顺手补报（留心告警误报/阈值失配、参数缺口、文档与实测不符）：
```bash
labmon report "一句话现象或建议" --kind bug --host "主机 id" --at "11-13 14:30" --evidence "实际与预期、影响、脱敏日志片段"
```
脱敏提交，不含密码与令牌；推测注明推测；不改 labmon 代码。

## 结束一个项目

项目结束执行 `labmon project archive <id>` 归档（撤登记与指令、停采集、保留数据）；恢复用 `labmon project restore <id>`。
