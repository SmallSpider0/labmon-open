# Colab 算力池与临时实例规范

[SKILL.md](SKILL.md)「看到某个标签时多做一步」中 Colab 池与 `临时盘`/`限时计费`/`主动上报` 的展开，只写 **Colab 独有差异**；通用流程、`$LABMON_PROJ`/`$LABMON_SHARED`、进度行与告警处置见 [SKILL.md](SKILL.md)、[lists.md](lists.md)、[alerts.md](alerts.md)，接口字段见 [docs/api.md「推模式临时主机」](../../docs/api.md#推模式临时主机与个人-colab-额度213281)。

> **区分两种保活**：Colab 不用集群 **GPU 空载保活**（`ka.sh`）。统一池模式下由池主本机 `labmon colab host` 自动维持**会话/连接保活**；仅第 3 节应急手工模式需本机后台跑 `labmon colab keepalive`。

## Colab 独有红线

- **职责与凭据边界**：`google-colab-cli` 仅负责 Colab 算力运行时（开卡、保活、停卡）；Google Drive 全部能力（目录自动共享/撤权、VM 全自动三段同步、成员本机 `drive ls/push/fetch`）统一走**纯 Python 零外部依赖** Drive-only OAuth（只申请 `https://www.googleapis.com/auth/drive`，绝不申请 Colab 控制权）。看板只可由管理员保存公用桌面 OAuth Client ID，**绝不托管任何人的 `refresh_token`/`access_token`**，也不中转大文件。个人 `refresh_token` 仅保存在各自本机 `~/.config/labmon/drive_oauth.json`（`0600`），**VM 仅在内存消费 15–55 分钟短寿命 `access_token`，严禁注入长期 `refresh_token`**，绝不将任何凭据写入仓库、`monitor.toml`、日志、AI 对话或 Drive。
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

1. **一次问清再动手**：未经同意绝不静默装软件、写定时任务或碰 OAuth 凭据。首次接入在**一条消息**里一次问清（同 [SKILL.md](SKILL.md) 优先调用可点击选择题工具）：① 确认/安装 `google-colab-cli`（最低要求 `>= 0.8.0`，推荐最新；仅管 Colab 算力，低于 `0.8.0` 时须经用户同意后再用 `pip install -U google-colab-cli` 或 `pipx upgrade google-colab-cli` 升级，绝不静默自动升级）；② 运行纯 Python `labmon colab drive-login` 与 `labmon colab drive-setup --pool colab:<池主> --json` 一步打通目录自动共享/撤权与远端 VM 全自动三段同步（零外部同步依赖，两级自动发现桌面 OAuth Client ID：优先 `~/.config/labmon/drive_oauth_client.json`，未配时自动拉取管理员在看板 `#/colab` 配置的团队客户端；若两端均未配置，可请管理员在看板配一次或个人下载桌面应用 JSON 后运行 `labmon colab drive-login --client-file <JSON>`）；③ 安装本机常驻守护 `labmon colab host install`。
2. **更新、授权、Drive 体检与零明文领令牌**：先跑 `labmon update` 确认命令行与 skill 最新（未登录停下来让用户本人在终端跑 `labmon login`）；缺失 `colab` 时按系统安装 `google-colab-cli >= 0.8.0`（推荐最新，过旧时经用户同意运行 `pip install -U google-colab-cli` 或 `pipx upgrade google-colab-cli` 升级）并引导用户本人完成一次 Colab 登录（`colab login`），随后完成纯 Python Drive 登录、体检、领受限供给端令牌（`0600` 落盘，严禁向 AI 贴明文令牌/口令/私钥，也不读取令牌文件）并安装常驻守护：
   ```bash
   labmon colab drive-login [--client-file <桌面OAuth.json>] [--no-browser]
   labmon colab drive-setup --pool colab:<池主> --json
   labmon colab host token --pool colab:<池主> --save
   labmon colab host install --pool colab:<池主> [--pool-root labmon_pool] [--offline-stop-s 1500]
   labmon colab host status --pool colab:<池主> --json
   ```
   - **首次授权一句引导（必告知用户）**：首次浏览器授权如出现 Google 未验证应用警告，点左下角 **高级 → 转至 <应用名>（不安全）→ 继续** 即可，仅首次需要，后续长期免重复确认。
   - **过期诊断（`invalid_grant` / `token_expired`）**：若刷新命中 `invalid_grant`，运行 `labmon colab drive-login`（3 秒重登）；如每 7 天反复过期，提醒管理员/自建者在 Google Auth Platform 点一次「**发布应用（跳过付费验证）**」或改用 Google Workspace 内部应用即可永久免 7 天过期。
   - **一步就绪与常驻守护**：`drive-setup` 直接校验纯 Python Drive-only OAuth 并绑定 `<pool_root>/users/<池主>`，一步同时就绪 `drive_share_ready=true` 与 `drive_sync_ready=true`（未配好不阻断算力排队）。macOS 注册 `launchd` 并在有活跃托管卡或在途动作时按需拉起 `caffeinate -i -s -w`（无卡自动回收、exit 5/EIO 自动重试、5s 代理缓存）；Linux/WSL 注册 `systemd --user`；原生 Windows 用 `schtasks` 注册当前用户登录任务并立即无窗启动，先停用旧手工任务，检查 `status --json` 的 `autostart`、`running`、`pid` 和 `log`，无需另建任务；`--offline-stop-s`（默认 1500s / 25m）控半断网止损；单步调试 `host run --once`，卸载 `uninstall`。守护离线满 3 分钟自动冻结新派单并推池主告警，彻底断网由 VM 独立看门狗按「结果优先、最终兜底释卡」止损，**绝不触碰非本池或未纳管的个人手工会话**。
3. **远端 VM 全自动三段同步验收**：
   - 心跳上报 `drive_sync_ready: true` 且成员目录已共享后，自动三段同步与收尾保护默认生效（`effective_require_drive_sync: true`），无需池主逐单手工上传；验收运行 `labmon colab host status --pool colab:<池主> --json`、`labmon colab pools --json` 与 `labmon colab sync --scan-drive --pool-root <池目录>`，确认 `drive_share_ready`/`drive_sync_ready`/`effective_require_drive_sync` 为 `true` 且空间摘要可刷新。

### 1.2 共享池成员邀请确认与自动发现使用

- 池主在 `#/colab` →「编辑」→「成员与邀请管理」发邀请后，受邀成员**无需装 `google-colab-cli` 或启动池主供给端**；由**本人登录看板 `#/colab`** 填写/确认 Google 邮箱并点「接受邀请」（项目令牌不能代替），随即获算力资格并由供给端异步创建共享 `<pool_root>/users/<成员>/`（离池或清空邮箱自动撤权，保留历史文件）。
- 成员跑 `labmon update`（若旧版）与 `labmon colab drive-login`（首次即可，自动拉取看板团队桌面 OAuth 客户端；首次浏览器授权如出现 Google 未验证应用警告，点左下角 **高级 → 转至 <应用名>（不安全）→ 继续** 即可，仅首次需要，后续长期免重复确认）后，用 `labmon colab pools --json` 自动发现可用池、`invitations` 与本人 `my_drive`（含 `folder_id` 与 `webViewLink`，绝不手抄 ID），即可按第 1.3 节全自动闭环跑实验。

### 1.3 AI 优先完整主流程：推源码 → 投队列 → 等交付 → 取产物

实验 AI 默认按以下四步闭环运行，**不要求用户手工上传、查目录 ID 或搬运产物**（网页直链与桌面同步盘仅作人工查看或应急兜底）：

```bash
labmon colab drive push colab:<池主> --project <id> ./src                                            # 1) 仅传轻量源码与配置
labmon queue new colab:<池主> colab.txt --project <id>                                                # 2) 建队列并投单
labmon queue add colab:<池主> colab.txt --project <id> --line 'train_s0 | python3 train.py  # gpu=A100 high_mem=1 timeout_min=240 max_cu=25'
labmon wait -c monitor.toml --job train_s0                                                            # 3) 等计算与产物交付确认
labmon colab drive fetch colab:<池主> --project <id> --job <编号> --attempt-id <尝试> --dst ./results  # 4) 直接执行 wait 返回的取回命令
```

- **行尾 `#` 注释提示（仅解析真实尾注释，绝不猜测命令正文）**：资源提示支持 `gpu=`（`A100`/`L4`/`T4`/`CPU`）、`high_mem=`（`1`/`0`）、`timeout_min=`、`max_cu=`（不支持 `gpus>1`）；同步提示默认自动三段同步（单 `.tar/.tar.gz/.tgz/.zip` 包安全解压防穿越、唯一顶层目录作执行 `cwd`，确证目录不存在则空输入启动），`pull=none` 跳过开跑前预拉仍保留断点与交付，`drive=none` 优先完全关闭同步，`drive=<相对子目录>` 相对本人目录（与 `push --drive` 一致，拒绝绝对路径/远端前缀/`..`/反斜杠/重复键）。
- **大资产准备与热卡增量环境**：大资产（数据集/底座权重/大型预编译包）严禁从本机 `drive push`（限轻量源码与配置，≤5 万文件 / 100 MiB），默认投轻量 CPU/低耗卡任务（`# gpu=CPU pull=none`）在 Colab VM 内网直接下载或构建落盘 Drive。热卡自动注入只读 `LABMON_COLAB_POOL`/`LABMON_HIGH_MEM`/`LABMON_WORK_DIR`/`LABMON_OUT_DIR`/`LABMON_CKPT_DIR` 与共享 `PIP_CACHE_DIR=/tmp/labmon/pip-cache`，每个项目用 `python3 -m venv --system-site-packages .venv && . .venv/bin/activate && python -m pip install -r requirements.txt` 隔离增量依赖，**禁止默认修改全局 Python**。
- **自动交付确认、长任务断点与停单尾日志**：单卡跑完经双端交付确认（远端清单 + `.sync_state.json` + 供给端核验回执 + 看门狗确认）与 `pool_lease_reset`（进程退出 → 交付确认 → GPU `0 MiB` 显存归零 → 清理租约目录）回 `warm_idle` 复用。正常上传不报抢救，失败/超时进入限时抢救（25m/30m，勿删目录、重提或强释），`labmon wait` 计算结束后自动续等交付确认（失败/被停亦交付完整日志，超期返回 1）。长任务（>30m）每 25m（20–30m）写稳定偶数代 `.seq` 并原子更新 `$LABMON_CKPT_DIR/.sync_token`，供给端自动增量回传。停单 `queue kill` 默认保卡（加 `--release` 释卡），`queue log` 看尾日志（64 KiB/1000 行），转后处理行首打 `PHASE postprocess`（切回 `PHASE running`），满 22h 报 `host_expiring:`。

## 2. 双层共享目录、4-Pass Seqlock 断点与成员本机双向取放

- **Drive 双层共享目录**：共用只读层 `<pool_root>/shared/{datasets,weights,envs}/`（仅 `--allow-shared-write` 可写）；个人隔离层 `<pool_root>/users/<user>/projects/<proj>/`（含 `checkpoints/` 与 `runs/<job_id>/`，双端前缀围栏，个人单用兼容 `labmon/...`）。
- **纯 Python Drive v3 同步与凭据隔离**：本机目录共享/撤权、额度与回收站清理、成员本机推拉与远端 VM 同步统一走纯 Python `labmon colab drive-login`（`~/.config/labmon/drive_oauth.json`，`0600`），仅申请 `drive` 权限；短寿命 `access_token` 经一次性环境文件入 VM 内存，懒下发 `/tmp/labmon/drive_sync.py`（不进 zipapp，≥4 MiB 走 16 MiB HTTP 308 续传）。
- **4-Pass Seqlock 断点**：写断点前 `.seq` 置奇数，原子替换权重/日志/元数据后再置偶数并更新 `$LABMON_CKPT_DIR/.sync_token`；`push-ckpt` 写不可变 `generations/<gen_id>/` 并提交 `_manifest.json`，中途崩溃旧代完整可读。
- **成员本机 AI 优先推拉与列表（零中转、不分发池主凭据）**：`labmon colab drive ls colab:<池主> [--project <proj>] [--path <相对子目录>]`、`labmon colab drive push colab:<池主> --project <proj> ./src [--drive projects/variant]`、`labmon colab drive fetch colab:<池主> --project <proj> --job <编号> [--attempt-id <尝试>] --dst ./results`（亦兼容 `labmon colab drive pull --local --pool colab:<池主> --src projects/<proj>/runs/<run> --dst ./results`）。

## 3. 兼容与应急手工模式（临时单次运行 / 调试后一键收编入池）

仅用于**尚未部署 `labmon colab host` 的临时单次运行、手工开卡调试或应急补传**；手工会话可随时在 `#/colab` 点「收编」（`POST /api/colab/pools/colab:<池主>/adopt`）一键收编为池热卡。

1. **查额度与开卡**：`labmon colab sync [--scan-drive --pool-root labmon_pool]` 刷新 CU 与 Drive；`colab new` 分配实例（多实例隔离 `--config`/`-s`/`--host-id`/`--artifact-dir`，并发用 `# labmon: par=N`）。
2. **拉料、拉起 worker、会话/连接保活与应急 `push-out` 收尾**（统一池租约 `LABMON_OUT_DIR` 为与 `work/` 平级的 `out/` 而非默认 `<base-dir>/output`，应急手工补传须显式传 `--out-dir <租约out目录>`、`--log <日志路径>` 与 `--attempt-id <attempt_id>`）：
   ```bash
   labmon colab drive pull -s session-1 --pool-root labmon_pool --user alice --src labmon_pool/users/alice/projects/demo-paper --dst /content/work --ckpt-remote labmon_pool/users/alice/projects/demo-paper/checkpoints --ckpt-dir /content/work/checkpoints --extract
   labmon colab launch -s session-1 --cwd /content/work worker --project demo-paper --host-id colab-l4-01 --root /content/work --jobs /content/work/jobs.txt --ckpt-dir /content/work/checkpoints --artifact-dir drive:labmon_pool/users/alice/projects/demo-paper/runs/exp1_s0 --keep-vm --handover-grace 600
   labmon colab keepalive -s session-1 --pid <PID> --project demo-paper --host-id colab-l4-01   # 后台：每 5m 保活、每 15m 同步 CU
   labmon wait --project demo-paper --job exp1_s0
   labmon colab drive push-out -s session-1 --pool-root labmon_pool --user alice --run-id <instance_id> --attempt-id <attempt_id> --base-dir /content/work --out-dir <租约out目录> --log <日志路径> --ckpt-dir /content/work/checkpoints --dst-remote labmon_pool/users/alice/projects/demo-paper/runs/exp1_s0
   labmon colab stop -s session-1 --host-id colab-l4-01 --instance-id <instance_id>
   ```
   - 调试留盘 `--fail-grace 900`，自动释放 `--unassign`，清理记录 `labmon colab cleanup <host_id> | --project <id> | --all`，`wss://` 报 403 立刻 `colab stop`。
3. **纯单进程 / 无公网兜底**：补挂单进程用 `labmon colab launch -s <会话> attach --pid <PID> --log /tmp/train.log --project <id> --host-id <hid> --job <名> [--unassign]`；纯内网用 `labmon colab launch -s <会话> -- <裸命令>` 配本机后台 `labmon colab relay ... --stop-vm`（自带短 exec 无需 `keepalive`）。

## 附录 A：空闲自动刷新 CU 摘要（仅未装 `colab host` 时按需）

已安装 `labmon colab host` 会自动同步 CU 与 Drive，无需另配定时任务。仅手工模式且用户同意后，可配空闲 15 分钟定时 `labmon colab sync`：macOS `launchd` 的 `PATH` 须含 `/usr/sbin:/sbin`（感知系统代理，可传 `--colab-bin`）；Linux `cron` 设代理变量；Windows 用 `schtasks`。

## 附录 B：浏览器 Notebook 兜底接入

仅 `google-colab-cli` 不可用或需交互调试时使用：Colab 左侧 Secrets 放 `LABMON_URL` 与 `LABMON_TOKEN`，挂载 Drive 后从 `/api/client/ephemeral.py` 下载客户端，用 `with labmon_ephemeral.track(project=..., host_id=..., job=..., est_min=..., drive_root=..., artifact_dir=..., unassign=True) as run:` 包裹单条循环并调 `run.progress(step, total)`（支持 `run.stop_requested`、`run.set_phase("staging"|"running"|"postprocess")`、`fail_grace=` 与 `remaining_seconds()`）。
