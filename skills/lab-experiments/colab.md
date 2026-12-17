# Colab 算力池与临时实例规范

[SKILL.md](SKILL.md)「看到某个标签时多做一步」中 Colab 池与 `临时盘`/`限时计费`/`主动上报` 的展开，只写 **Colab 独有差异**；通用流程、`$LABMON_PROJ`/`$LABMON_SHARED`、进度行与告警处置见 [SKILL.md](SKILL.md)、[lists.md](lists.md)、[alerts.md](alerts.md)，接口字段见 [docs/api.md「推模式临时主机」](../../docs/api.md#推模式临时主机与个人-colab-额度213281)。

> **区分两种保活**：Colab 不用集群 **GPU 空载保活**（`ka.sh`）。统一池模式下由池主本机 `labmon colab host` 自动维持**会话/连接保活**；仅第 3 节应急手工模式需本机后台跑 `labmon colab keepalive`。

## Colab 独有红线

- **职责与凭据边界**：看板不托管个人 Google OAuth 凭据，也不中转大文件。池主 Google OAuth（`colab login` 与本机 Drive OAuth）与长期 `client.token` **永不离池主本机**；**VM 内严禁运行 `rclone` 或注入长期 `refresh_token`**（会被 Colab 反滥用查杀并外泄授权）。Drive 同步统一走本机 `labmon colab drive`（纯 Python Drive v3 + 内存短寿命 `access_token`），绝不将任何凭据写入仓库、`monitor.toml`、日志、AI 对话或 Drive。
- **开卡前已登记、降级先问用户**：正式提交前先 `labmon project push` 并确认已 `labmon login`；无货降级（如 `A100` → `L4`）或回退实验室队列先问用户并同步 `labmon notify send`。
- **只用短 exec，不空烧 CU**：统一走 `labmon colab host` / `labmon colab launch / keepalive / drive / relay / stop`（均带外层硬超时），**勿裸跑无超时 `colab exec`**（禁 `--timeout 0`）；应急手工模式用完或失败立刻 `labmon colab stop -s <会话>`。
- **热盘训练 + 轻推快取 + 大资产 VM 内网直下**：成员本机 `labmon colab drive push` 仅上传轻量源码与配置（自动打包单 `source.tar.gz`，跳过 `.git/`、venv、缓存、密钥与大文件）；**数据集、底座权重与大型预编译包默认投轻量 CPU/低耗卡任务在 Colab VM 内网直接下载或构建并落盘 Drive**，不从成员本机上传。训练读写在容器热盘 `/tmp/labmon/leases/<attempt_id>/`（或手工 `/content/work/`）；不直接 mmap Drive FUSE，不对 Drive 跑 `du`/`find`。热卡环境统一用 `python3 -m venv --system-site-packages .venv` 按项目隔离增量依赖，复用自动注入的 `PIP_CACHE_DIR=/tmp/labmon/pip-cache`，禁止默认修改全局 Python 环境。

## 1. 首选主路径：统一 Colab 池（`colab:<池主>` + 池主本机 `labmon colab host`）

正式 Colab 实验**首选统一 Colab 池**：所有实验按常规 `labmon queue` 投给 `colab:<池主>`（0 台在线实例即可排队），由池主本机常驻守护 `labmon colab host` 自动按需抢卡、下发统一 `labmon/worker/`、维持会话/连接保活、复用热卡并在空闲超时后两阶段确权释卡。

### 1.0 多池发现与透明路由（用户说「用 Colab 跑」时）

用户可能同时拥有个人池与多个他人共享池。凡是用户让实验会话把实验放到 Colab 跑（未显式指定完整 `colab:<池主>`），按以下 5 步透明决策：

1. **先静默发现**：先运行 `labmon colab pools --json`（人类阅读可用 `labmon colab pools`；`labmon host list` / `labmon hosts` 底部同样附带同一摘要）查看本人全部可用 Colab 池（`pools`）、待接受邀请（`invitations`）与本人共享目录（`my_drive`）。若 `invitations` 非空且尚无对应可用池，简洁提醒用户本人在看板 `#/colab` 确认 Google 邮箱并接受邀请（接受后重跑 `labmon colab pools --json` 自动发现共享目录 `folder_id` 与状态，绝不让用户手抄 `folder_id`）。若既无可用池也无邀请，请用户选择自建供给端（第 1.1 节）或请池主在看板 `#/colab` 发出邀请，不擅自装软件或碰凭据。
2. **仅 1 个可用池 → 透明直投不追问**：直接向该池建队列或加任务，完成后顺带一句回报所用池（`pool_id` / 池名）、供给端在线状态与 CU 余额（若供给端离线或余额偏低一并提醒）。
3. **多个可用池且用户话里有线索 → 直接匹配不追问**：按用户提及的池主名、池名或 GPU 档位（如 `A100`、`L4`、`T4`、`高内存` 等）匹配目标池；命中唯一池即直接投放并回报现状（若线索同时命中多个池则转第 5 步确认一次）。
4. **多个可用池且本项目已在某池建过队列 → 默认沿用并提示可切换**：运行 `labmon queue ls --project <id>` 若能看到本项目已登记在某个可用 `colab:<池主>` 池的队列（唯一池），直接沿用该池追加任务，回报时顺口提示已沿用该池、如需切换到其他可用池可随时告知。
5. **多个可用池且本项目首次使用 Colab → 一次列出各池并给推荐确认**：在一条消息中一次列出各可用池状态（`pool_id`/池名、角色、供给端在线/离线、CU 余额、活跃热卡/并发上限、排队数、生效 GPU 档位），并按「**供给端在线 → CU 余额充足 → 排队少**」给出推荐池请用户确认一次（若当前客户端支持可点击选择题工具如 `ask_question`、`AskUserQuestion`、`request_user_input`，直接调用并将推荐池排首位）。

### 1.1 池主首次接入（一次配置、长期常驻）

1. **一次问清再动手**：未经同意绝不静默装软件、写定时任务或碰 OAuth 凭据。首次接入在**一条消息**里一次问清（同 [SKILL.md](SKILL.md) 优先调用可点击选择题工具）：① 确认/安装 `google-colab-cli`；② 自动体检并启用本机 Google Drive 目录共享（默认运行 `labmon colab drive-setup --pool colab:<池主> --json` 复用 Colab OAuth 自动发现 GCP 配额项目，**本机建目录/自动共享与撤权无需默认安装 `rclone`**；但如需后文远端 VM 断点/产物同步 `pull`/`push-ckpt`/`push-out` 或开启收尾同步保护 `require_drive_sync`，出于安全隔离边界不得向远端 VM 下发宽权限 Colab 登录令牌，须另在本机配置独立 Drive-only `rclone` 远端并在命令中显式传 `--remote <远端名>`）；③ 安装本机常驻守护 `labmon colab host install`。
2. **更新、授权、Drive 分级体检与零明文领令牌**：先跑 `labmon update` 确认命令行与 skill 最新（未登录停下来让用户本人在终端跑 `labmon login`）；缺失 `colab` 时按系统安装 `google-colab-cli` 并引导用户本人完成一次 Google OAuth 登录（`colab login`），随后体检 Drive 共享、领受限供给端令牌（`0600` 落盘，严禁向 AI 贴明文令牌/口令/私钥，也不读取令牌文件）并安装常驻守护：
   ```bash
   labmon colab drive-setup --pool colab:<池主> --json
   labmon colab host token --pool colab:<池主> --save
   labmon colab host install --pool colab:<池主> [--drive-remote gdrive --pool-root labmon_pool] [--offline-stop-s 1500]
   labmon colab host status --pool colab:<池主> --json
   ```
   - **本机目录共享分级体检（免装 `rclone`）**：`drive-setup` 默认复用 Colab CLI OAuth（或显式 `--auth adc`）查找可用 GCP 配额项目并验证 `serviceusage.services.use`，覆盖**本机目录创建、成员自动共享/撤权与体检**；若项目未启用 Drive API，仅在用户确认后执行 `labmon colab drive-setup --pool colab:<池主> --project <项目ID> --enable --json`（绝不自动开通付费/绑定结算或改 IAM）。体检依据实际授权范围分级上报 `drive_scope_level`：
     - `app_only`（`drive.file`，默认）：即可自动创建成员目录 `<pool_root>/users/<成员>/`、自动共享/撤权，成员可通过网页或桌面 Drive 取回结果；
     - `full`（完整 Drive 权限）：支持跨账号 CLI 无人值守双向同步（需读取/拉取端各自具备 `full`）；
     - `none` / 体检失败：不阻断算力供给进程，先完成算力接入并按返回 `links`/`command` 后续修复。
   - macOS 注册 `launchd` 并由守护在存在活跃托管卡或在途动作时按需拉起 `caffeinate -i -s -w`（无活跃卡自动回收，安装遇 exit 5/EIO 自动重试），按 5 秒缓存跟随系统代理；Linux / WSL 注册 `systemd --user`；`--offline-stop-s`（默认 1500 秒 / 25 分钟）控制半断网自主止损阈值；单步调试用 `labmon colab host run --pool colab:<池主> --once`，卸载用 `uninstall`。
   - 守护在线后，看板 `#/colab` 显示「本机供给端在线」并自动收起引导卡；供给端离线满 3 分钟自动冻结新派单并向池主推送计费提醒，本机彻底断网后由 VM 独立看门狗按「结果优先、最终兜底释卡」接力止损，**绝不触碰非本池或未纳管的个人手工会话**。
3. **启用远端 VM 全自动三段 Drive 同步与收尾保护**：
   - **本机共享 vs 远端同步的凭据隔离边界**：`drive-setup` 默认复用本机 Colab 登录负责**本机目录创建、成员自动共享与撤权**（免装 `rclone`）。开启**远端 VM 全自动三段同步**（开跑前自动拉取输入与断点、运行中按 `.sync_token` 自动增量回传断点、结束后自动上传产物与完整日志）或开启收尾同步保护（`require_drive_sync`）时，出于安全隔离边界（绝不向远端 VM 下发宽权限 Colab 登录令牌），须在本机配置独立 Drive-only `rclone` 远端并在安装守护时传 `--drive-remote <远端名>`（或具备受控白名单范围的完整 `full` 授权）。
   - **自动三段同步就绪与收尾保护**：供给端心跳上报 `drive_sync_ready: true` 且成员目录已共享后，自动三段同步与收尾保护默认生效（`effective_require_drive_sync: true`），无需池主逐单手工上传；若供给端尚未升级或仅配了旧式保护，仍可在 `#/colab` 编辑抽屉勾选「切单/释卡前要求确认 Google Drive 同步完成」（`POST /api/colab/pools/colab:<池主>/config` 传 `{"require_drive_sync": true}`）作为兼容保护。
   - **完整验收**：运行 `labmon colab host status --pool colab:<池主> --json` 与 `labmon colab pools --json`，核对供给端在线、`drive_share_ready: true`、`drive_sync_ready: true`、`effective_require_drive_sync: true`，且 `labmon colab sync --scan-drive --pool-root <池目录>` 可刷新空间摘要；首单试跑确认自动预拉、交付确认与正常切单/释卡（无需池主手工执行 `push-out`；仅应急手工补传时再用第 3 节 `push-out`）。

### 1.2 共享池成员邀请确认与自动发现使用

- 池主在看板 `#/colab` →「编辑」→「成员与邀请管理」发送邀请后，受邀成员**无需安装 `google-colab-cli`、也无需启动池主本机供给端**；受邀成员需由**本人登录看板 `#/colab`**，在待接受邀请卡中**填写或确认本人 Google 邮箱**并点击「接受邀请」（普通项目令牌不能代替本人确认）。
- 确认加入后立即获得算力资格，池主供给端异步创建 `<pool_root>/users/<成员>/` 并自动共享给本人邮箱（离池或清空邮箱时自动撤销托管授权，保留历史文件；已有存量成员未设邮箱时不影响算力，在「我的账号」补邮箱即可自动共享）。
- 成员只需确认 `labmon update`（若旧版），运行 `labmon colab pools --json` 自动发现可用池、`invitations` 与本人共享目录 `my_drive`（含 `folder_id` 与 `webViewLink`，绝不手抄目录 ID），即可在课题项目中按上方透明路由与统一队列命令直接投放与盯进度。

### 1.3 AI 优先完整主流程：推源码 → 投队列 → 等交付 → 取产物

实验 AI 默认按以下四步端到端闭环运行，**不要求用户手工上传、查目录 ID 或手工搬运产物**（网页直链与桌面同步盘仅作人工查看或应急兜底）：

```bash
# 1) 仅上传轻量源码与配置（默认传到本人目录 projects/<id>/，自动打包 source.tar.gz）
labmon colab drive push colab:<池主> --project <id> ./src

# 2) 建队列并投单（支持行尾 drive=<相对子目录> / drive=none / pull=none 与资源提示）
labmon queue new colab:<池主> colab.txt --project <id>
labmon queue add colab:<池主> colab.txt --project <id> --line \
  'train_s0 | python3 train.py  # gpu=A100 high_mem=1 timeout_min=240 max_cu=25'

# 3) 持续等待直到计算结束且产物与完整日志确认交付（直接输出取回命令）
labmon wait -c monitor.toml --job train_s0

# 4) 直接执行 wait 返回的 fetch_command 取回本次产物（output/ 与完整日志）
labmon colab drive fetch colab:<池主> --project <id> --job <编号> --attempt-id <尝试> --dst ./results
```

- **行尾 `#` 注释提示（仅解析真实尾注释，绝不猜测命令正文）**：
  - 通用资源提示：`gpu=`（`A100`/`L4`/`T4`/`CPU` 等）、`high_mem=`（`1`/`0`）、`timeout_min=`（运行超时保护）、`max_cu=`（CU 预算保护）；Colab 池不支持 `gpus>1`。
  - 自动三段同步提示：
    - 默认不写（且供给端 `drive_sync_ready=true`、本人目录已共享）：开跑前自动预拉 `projects/<id>/`（仅存在单个 `.tar/.tar.gz/.tgz/.zip` 源码包时安全解压防穿越，唯一顶层目录自动作为执行 `cwd`；确认项目目录不存在则按空输入启动）、运行中检测 `.sync_token` 自动增量回传断点、结束后自动上传 `$LABMON_OUT_DIR` 与完整日志并双端校验交付；
    - `pull=none`：跳过开跑前输入与历史断点拉取（适合任务内自行 `git clone` 或拉远端数据），仍保留断点与最终产物交付；
    - `drive=none`：优先级最高，完全关闭本次三段同步与交付等待（适合纯计算/无文件交付探测）；
    - `drive=<相对子目录>`：覆盖本人目录下的相对路径（如 `drive=projects/variant`，与 `push --drive projects/variant` 保持一致），拒绝绝对路径、远端前缀、`..`、反斜杠与重复键。
- **大资产准备与热卡多项目增量环境规范**：
  - **大资产（数据集、底座权重、大型预编译包）**：严禁从成员本机 `drive push` 推送（`push` 限轻量源码与配置，≤5 万文件 / 100 MiB，自动过滤 `.git`/venv/缓存/密钥/大文件）。默认提交一条纯 CPU 或低耗卡任务（`# gpu=CPU pull=none`），在 Colab VM 内网直接高速下载/预处理并落盘 Drive（个人目录或池主管理的 `<pool_root>/shared/`）。
  - **热卡多项目环境隔离**：冷启与热复用均自动注入卡内共享缓存 `PIP_CACHE_DIR=/tmp/labmon/pip-cache`，每个尝试在独立租约目录内使用虚拟环境复用系统预装深度学习包，**禁止默认修改全局 Python 环境**：
    ```bash
    python3 -m venv --system-site-packages .venv
    . .venv/bin/activate
    python -m pip install -r requirements.txt
    ```
- **扩展只读环境变量**：除全主机统一的 `LABMON_PROJ`/`LABMON_SHARED`/`LABMON_GPU_TYPE`/`LABMON_VRAM_GIB`/`LABMON_RAM_GIB` 外，Colab 池额外注入 `LABMON_COLAB_POOL`、`LABMON_HIGH_MEM`、`LABMON_WORK_DIR`、`LABMON_OUT_DIR`、`LABMON_CKPT_DIR` 与共享 `PIP_CACHE_DIR=/tmp/labmon/pip-cache`（只读变量不被 `.env` 覆盖）。
- **互信热卡连续复用、自动交付确认与自动释卡**：单卡跑完一单经供给端最终上传与双端交付确认（远端清单 + `.sync_state.json` + 供给端核验回执 + 看门狗确认），再经 `pool_lease_reset`（进程组退出 → 交付已确认 → GPU 任务 `nvidia-smi` `0 MiB` 显存归零核查 → 清理独立租约目录）回 `warm_idle` 接力下一单。正常上传阶段持续等待、**不报抢救**；仅回传失败或进度超时才进入限时抢救（常规 25 分钟、硬窗 30 分钟），阻断热卡复用并保留租约目录自动重试；`labmon wait` 在计算结束后会自动继续等待交付确认（失败或被停任务同样交付完整日志与已有产物），交付超期未确认返回退出码 `1`。
- **长任务断点约定**：运行超过 30 分钟的实验，脚本每 **25 分钟**（可按开销调至 20–30 分钟）按 `.seq` 与原子更新 `$LABMON_CKPT_DIR/.sync_token` 提交稳定偶数代断点即可，供给端后台会自动检测令牌变化并增量回传（无变化不遍历目录也不发起上传）。抢救期间勿删除租约目录、重复提交同一实验或手动强行释放实例。
- **`app_only` 权限兜底与成员推拉**：`labmon colab drive push` / `fetch` 复用本机 Drive 登录，看板绝不中转文件内容。若跨账号仅具 `app_only` 权限无法保证可见性，引导成员切换本人完整 `full` 授权的 `--remote <远端名>`，或改用桌面同步盘 / 看板与 `wait` 给出的次级 Drive 网页直链人工取回。
- **停单双语义、尾日志与收尾**：`labmon queue kill colab:<池主> <job>` 默认「仅停此单保卡续跑」（Agent 离线回 409 不静默毁卡），加 `--release` 才「停止并释卡」（4 态反馈）；`labmon queue log colab:<池主> <jobs> <job> [--attempt-id <ID>]` 拉取在线实时尾日志（限 64 KiB / 1000 行，离线回落留存尾日志，越权 403）。GPU 训练转 CPU 后处理前在日志行首打 `PHASE postprocess`（豁免 `gpu_idle` 最多 20 分钟并暂停 `noprogress`，切回打 `PHASE running`）；满 22h 报 `host_expiring:`，脚本可调 `labmon_ephemeral.remaining_seconds(max_hours=24.0)` 提前换卡。

## 2. 双层共享目录、4-Pass Seqlock 断点与成员本机双向取放

- **Drive 双层共享目录**（推荐池主用专用共享 Google 账号）：
  - **共用资产层**：`<pool_root>/shared/{datasets,weights,envs}/` — 全池只读复用（单包 `.tar`/`.parquet` 等，仅显式 `--allow-shared-write` 可写）。
  - **个人隔离层**：`<pool_root>/users/<user>/projects/<proj>/` — 各成员代码、断点（`checkpoints/`）与产物（`runs/<job_id>/`）；双端严格按 `<pool_root>/users/<user>/` 前缀围栏校验（`pull` 默认排除 `checkpoints/`、`runs/`、`generations/`，按 `_out_manifest.json` 精准恢复运行产物）。个人单用兼容 `labmon/{datasets,weights,envs,cache,tmp-transfer}/` 与 `labmon/projects/<proj>/`。
- **纯 Python Drive v3 同步与双后端凭据隔离**：
  - **本机目录共享、撤权与本机拉取（`drive-setup` / `colab host` / `drive pull --local`）**：默认复用本机 Colab OAuth / ADC（无需安装 `rclone`）。
  - **远端 VM 断点与产物同步（`pull` / `push-ckpt` / `push-out` 及开启 `require_drive_sync`）**：出于安全隔离边界（`export_vm_auth` 拒绝向互信成员跑代码的远端 VM 下发宽权限 Colab 登录令牌），**须在本机配置独立 Drive-only `rclone` 远端**（执行 `rclone config` 创建 `type = drive` 远端写入 `~/.config/rclone/rclone.conf`，或配置 `~/.config/labmon/rclone-gdrive.env`；高频读写建议自建 `client_id` 防 `403 rateLimitExceeded`），并在所有远端同步命令中**显式传 `--remote <远端名>`**。执行时仅经一次性环境文件（读后即删、日志脱敏）将独立远端短寿命 `access_token` 送入 VM 内存，按需懒下发 `/tmp/labmon/drive_sync.py`（绝不进 `worker_zipapp`）；≥4 MiB 走 16 MiB 分块 HTTP 308 续传，MD5 一致跳过。
- **4-Pass Seqlock 断点**：写断点前向槽位 `.seq` 写奇数（`1`），写 `.tmp` 后 `os.replace` 替换 `ckpt.pt`/`ckpt_log.jsonl`/`ckpt_meta.json`（含偶数 `seq`），再向 `.seq` 写偶数（`2`）并原子更新 `$LABMON_CKPT_DIR/.sync_token`。`push-ckpt` 先清旧槽位 → 硬链稳定偶数代 → 传不可变 `generations/<gen_id>/` 复核 → 提交 `_manifest.json` 与 `.sync_token` → 裁剪已完结大权重（中途崩溃旧代完整可读，同代幂等）。
- **成员本机自动发现与 AI 优先推拉（绝不分发池主凭据、看板零中转）**：成员接受邀请并确认 Google 邮箱后，池主供给端自动创建并共享 `<pool_root>/users/<成员>/`；AI 经 `labmon colab pools --json` 读取 `my_drive.folder_id`（不要求手抄 ID），优先使用 `push` / `fetch`（兼容 `pull --local`）：
  ```bash
  # 推送轻量源码与配置（跳过 .git / venv / 缓存 / 密钥 / 大数据集与权重）
  labmon colab drive push colab:<池主> --project <proj> ./src [--drive projects/variant] [--remote <名称>]
  # 按任务与尝试核对清单取回 output/ 与完整日志（优先直接执行 wait 返回的 fetch_command）
  labmon colab drive fetch colab:<池主> --project <proj> --job <编号> [--attempt-id <尝试>] --dst ./results [--remote <名称>]
  # 兼容通用相对目录拉取（跨账号 CLI 需本人 full 授权，仅 app_only 时切换 --remote 或用次级 Drive 网页直链）
  labmon colab drive pull --local --pool colab:<池主> --src projects/<proj>/runs/<run> --dst ./results
  ```

## 3. 兼容与应急手工模式（临时单次运行 / 调试后一键收编入池）

仅用于**尚未部署 `labmon colab host` 的临时单次运行**或**手工开卡调试**；手工开出的会话可随时在 `#/colab` 点「收编」（或 `POST /api/colab/pools/colab:<池主>/adopt`）一键收编为池热卡接管排队任务。

1. **查额度与开卡**：`labmon colab sync [--scan-drive --pool-root labmon_pool]` 刷新 CU 与 Drive；`colab new` 分配实例（多实例隔离 `--config`、`-s <会话>`、`--host-id` 与 `--artifact-dir`，单台并发用 `# labmon: par=N`）。
2. **拉料、拉起 worker、会话/连接保活与收尾**：
   ```bash
   # 远端 VM 同步须显式指定本机独立 Drive-only rclone 远端（如 --remote gdrive，绝不下发 Colab 登录令牌）
   labmon colab drive pull -s session-1 --remote gdrive --pool-root labmon_pool --user alice --src labmon_pool/users/alice/projects/demo-paper --dst /content/work --ckpt-remote labmon_pool/users/alice/projects/demo-paper/checkpoints --ckpt-dir /content/work/checkpoints --extract
   labmon colab launch -s session-1 --cwd /content/work worker --project demo-paper --host-id colab-l4-01 --root /content/work --jobs /content/work/jobs.txt --ckpt-dir /content/work/checkpoints --artifact-dir gdrive:labmon_pool/users/alice/projects/demo-paper/runs/exp1_s0 --keep-vm --handover-grace 600
   labmon colab keepalive -s session-1 --pid <PID> --project demo-paper --host-id colab-l4-01   # 独立放后台：每 5m 保活、每 15m 同步 CU
   labmon wait --project demo-paper --job exp1_s0
   # 结束推送最终产物并立刻止损（--ckpt-dir 启用时自动释卡须确认 .sync_token 与 final_ok=True）
   labmon colab drive push-out -s session-1 --remote gdrive --pool-root labmon_pool --user alice --run-id <instance_id> --base-dir /content/work --ckpt-dir /content/work/checkpoints --dst-remote labmon_pool/users/alice/projects/demo-paper/runs/exp1_s0
   labmon colab stop -s session-1 --host-id colab-l4-01 --instance-id <instance_id>
   ```
   - 调试留盘可加 `--fail-grace 900`，自动释放用 `--unassign`；清理旧记录用 `labmon colab cleanup <host_id> | --project <id> | --all`；`wss://` 被代理拦截报 403 时立刻 `labmon colab stop` 止损。
3. **纯单进程 / 无公网兜底**：补挂单进程用 `labmon colab launch -s <会话> attach --pid <PID> --log /tmp/train.log --project <id> --host-id <hid> --job <名> [--unassign]`；纯内网用 `labmon colab launch -s <会话> -- <裸命令>` 配本机后台 `labmon colab relay ... --stop-vm`（自带短 exec 无需 `keepalive`）。

## 附录 A：空闲自动刷新 CU 摘要（仅未装 `colab host` 时按需）

已安装 `labmon colab host` 会自动同步 CU 与 Drive，无需另配定时任务。仅手工模式且用户同意后，可配空闲 15 分钟定时 `labmon colab sync`：macOS `launchd` 的 `PATH` 须含 `/usr/sbin:/sbin`（感知系统代理，可传 `--colab-bin`）；Linux `cron` 设代理变量；Windows 用 `schtasks`。

## 附录 B：浏览器 Notebook 兜底接入

仅 `google-colab-cli` 不可用或需交互调试时使用：Colab 左侧 Secrets 放 `LABMON_URL` 与 `LABMON_TOKEN`，挂载 Drive 后从 `/api/client/ephemeral.py` 下载客户端，用 `with labmon_ephemeral.track(project=..., host_id=..., job=..., est_min=..., drive_root=..., artifact_dir=..., unassign=True) as run:` 包裹单条循环并调 `run.progress(step, total)`（支持 `run.stop_requested`、`run.set_phase("staging"|"running"|"postprocess")`、`fail_grace=` 与 `remaining_seconds()`）。
