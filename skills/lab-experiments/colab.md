# Colab 临时实例独有差异与 Drive 同步规范

[SKILL.md](SKILL.md)「看到某个标签时多做一步」中 `临时盘`/`限时计费`/`仅出站`/`推模式` 的展开，只写 **Colab 独有差异**；通用流程、环境变量 `$LABMON_PROJ`/`$LABMON_SHARED`、进度行与告警处置见 [SKILL.md](SKILL.md)、[lists.md](lists.md)、[alerts.md](alerts.md)，接口字段见 [docs/api.md「推模式临时主机」](../../docs/api.md#推模式临时主机与个人-colab-额度213281)。

> **区分两种保活**：Colab 不使用集群 **GPU 空载保活**（`ka.sh`）。本文 `labmon colab keepalive` 是**会话/连接保活**——定时发短 exec 防 Colab 判 kernel 闲置回收实例。

## Colab 独有红线

- **职责与凭据边界**：labmon 看板服务端不托管个人 Google OAuth 凭据，也不参与大文件传输。主力 `labmon colab launch ... worker` 自动用本机 `labmon login` 预换单实例短寿命 `agent_token`，长期 `client.token` 不离本机；**VM 内严禁运行 `rclone` 或注入长期 `refresh_token`**（Colab 反滥用策略会在短时间内查杀 VM 内 `rclone` 进程，且外泄长期授权）。Drive 同步统一走本机客户端 **`labmon colab drive`**（纯 Python Google Drive v3 + 短寿命 `access_token` 仅驻留内存），池主 OAuth 凭据永不离池主本机，绝不写入仓库、`monitor.toml`、日志或 Drive。
- **开卡前已登记、降级先问用户**：开卡前先 `labmon project push` 并确认已 `labmon login`；无货降级（如 `A100` → `L4`）或回退实验室队列先问用户并同步 `labmon notify send`。
- **只用短 exec，不空烧 CU**：统一走 `labmon colab launch / keepalive / drive / relay / stop`（均带外层硬超时），**勿裸跑无超时上游 `colab exec`**（禁 `colab exec --timeout 0`）。队列收尾带 `--unassign`（短跑带 `--unassign-delay`）；结束、放弃或失败立刻 `labmon colab stop -s <会话>`；后台抢卡进程每会话最多一个，不用即停。
- **热盘训练 + Drive 单包/断点同步**：训练读写在容器热盘 `/content/work/`；Drive 只放打包资产、断点快照与最终产物，不放 `.git/`、碎文件与高频日志，不直接 mmap Drive FUSE，不对 Drive 跑 `du`/`find`，多小文件打单 `.tar` 中转（自动解压严格校验路径防穿越，不改 `$LABMON_SHARED` 语义）。

## 1. 无头 CLI 工作流（`google-colab-cli` + 统一 worker + `labmon colab drive`）

首选官方 `google-colab-cli` 搭配主力 **`labmon colab launch -s <会话> worker`** 与 **`labmon colab drive`**（临时 Agent 运行统一 `labmon/worker/`，完整支持 `labmon queue *`、`par=N`、跨机 `after=`/`afterany=`，并直接观察 `$LABMON_CKPT_DIR/.sync_token` 随 15s 状态同步上报看板，不再用 `colab exec` 轮询；仅无公网入口无法回连时退回 `relay`；浏览器 Notebook 见[附录 B](#附录-b浏览器-notebook-兜底接入)）：

0. **首次接入一次问清与准备**：
   - 沿用同课题已有的 `--project <id>`。
   - 未经同意绝不静默装软件、写定时任务或碰 OAuth 凭据。首次接入 Colab 在**一条消息**里一次问清用户（同 [SKILL.md](SKILL.md) 优先调用可点击选择题工具），**默认推荐配齐** `google-colab-cli`、本机 Google Drive OAuth（`rclone config` 或 `~/.config/labmon/rclone-gdrive.env`，仅在本机刷短寿命 `access_token` 与查额度，不在 VM 运行 `rclone`）与空闲 15 分钟定时 `labmon colab sync`（附录 A）。
   - 获同意后按当前系统自动装好并配定时任务，仅把浏览器 OAuth 授权留给用户本人。
1. **查额度与抢卡**：
   - 跑 `labmon colab sync` 刷新 CU（配了本机 Drive 顺带刷 Drive 额度；共享池可加 `--pool-root <根> --pool-members u1,u2,...` 沿用同一次文件列表附带按人与共用资产空间汇总），看 `labmon status`「Colab 额度」规划。
   - 无货时可在本机起单个独立后台探测脚本：每 30 秒先查 `colab usage`（`Active assignments = 0` 才试）再带超时 `colab new`，分配成功打 `ALLOCATED` 即退；取消或会话结束前必须终止。
2. **多实例隔离**：多台并发须隔离 `--config <状态.json>` + `-s <session>`、`--host-id`（单项目最多 5 台）、任务名与 `--artifact-dir`。单台吃不满卡用 `# labmon: par=N`，不拆假 `host_id`；见 `ephemeral_dup:` 立刻停多余实例。
3. **存储选型与落盘提示**（看板与 CLI 按 `--artifact-dir` 自动标明 Google Drive 保留 vs 容器本地盘销毁即丢失）：

   | 场景 | 存储方式 | `--drive-root` | 释放方式 |
   |---|---|---|---|
   | 几小时短跑、不跨 VM | 仅热盘 `/content/work/`（0 弹窗） | 不写 | `--unassign-delay 300`，宽限期内 `colab download` 后 `colab stop` |
   | 多实例、跨 VM 续跑、大产物、共享池 | **首选** `labmon colab drive`（纯 Python Drive v3 + 内存短时 token，0 弹窗、VM 内无 `rclone`） | 不写 | 收尾前 `push-ckpt` / `push-out` 提交最终清单并等收敛后再 `--unassign` |
   | 单台 VM 临时挂载 Drive | `colab drivemount` 挂 `/content/drive/MyDrive`（每台需确认一次） | `/content/drive/MyDrive/labmon` | `--unassign` |

4. **拉料、启动统一 worker、会话/连接保活与盯**：
   ```bash
   # 1) 本机触发 VM 拉取共用资产/代码并按 manifest 恢复最新完整断点（按需懒下发 /tmp/labmon/drive_sync.py）
   labmon colab drive pull -s session-1 --pool-root labmon_pool --user alice \
     --src labmon_pool/users/alice/projects/demo-paper --dst /content/work \
     --ckpt-remote labmon_pool/users/alice/projects/demo-paper/checkpoints --ckpt-dir /content/work/checkpoints --extract
   # 2) 启动统一 worker（开启 --ckpt-dir 时用 --keep-vm 待命交棒，待 push-out 确认后再释放；自动化确认交付场景可用 --unassign）
   labmon colab launch -s session-1 --cwd /content/work worker --project demo-paper --host-id colab-l4-01 \
     --root /content/work --jobs /content/work/jobs.txt --ckpt-dir /content/work/checkpoints \
     --artifact-dir gdrive:labmon_pool/users/alice/projects/demo-paper/runs/exp1_s0 --keep-vm --handover-grace 600
   # 3) 独立放后台两条（不嵌套）：会话/连接保活 + wait
   labmon colab keepalive -s session-1 --pid <launch 打出的 PID> --project demo-paper --host-id colab-l4-01
   labmon wait --project demo-paper --job exp1_s0
   ```
   - **必须跑会话/连接保活**：脱离 kernel 后若长时间无 `colab exec`，GPU 满载也会被 Colab 回收。`labmon colab keepalive` 默认每 5 分钟发一次短 exec 维持会话/连接保活，并每 15 分钟顺带 `labmon colab sync`，远端进程退出即自行结束；`wait` 返回后确认其已退出。
   - **断点推送与产物收尾（4-Pass Seqlock + 16 MiB 308 续传）**：
     ```bash
     # 推送断点（遇 *.tmp 或奇代次 .seq 自动等稳定偶数代次；中途崩溃旧代仍可读，同代幂等）
     labmon colab drive push-ckpt -s session-1 --pool-root labmon_pool --user alice \
       --ckpt-dir /content/work/checkpoints --ckpt-remote labmon_pool/users/alice/projects/demo-paper/checkpoints
     # 任务结束回传最终产物与日志（--run-id 绑定本次实例；传载荷核 MD5 后提交最终清单），确认交付后立刻止损释卡
     labmon colab drive push-out -s session-1 --pool-root labmon_pool --user alice --run-id <instance_id> \
       --base-dir /content/work --ckpt-dir /content/work/checkpoints --dst-remote labmon_pool/users/alice/projects/demo-paper/runs/exp1_s0
     labmon colab stop -s session-1 --host-id colab-l4-01 --instance-id <instance_id>
     ```
   - **Colab worker 独有开关**：状态与队列锁留容器 `/tmp/labmon/<host-id>`（绝不放 Drive FUSE）；高抢卡成本加 `--fail-grace 900`（失败留盘 15 分钟原地修 bug 并 `queue retry`）；跑完还要加任务或手工执行 `push-out` 收尾时加 `--keep-vm`（可选 `--handover-grace 600`）待命交棒；传 `--ckpt-dir`（或设置 `LABMON_CKPT_DIR`）时，自动释卡严格要求**当前 `.sync_token` 已提交确认 + 本次运行 `run_id` 的最终产物清单 `final_ok=True` + 无同步错误**（等待上限 `--sync-wait`，默认 60s），未完成交付或同步失败绝不盲目释卡。
   - **混合任务收尾防 `gpu_idle` 误报**：GPU 训练结束转多核 CPU 核验或打大包前，在日志行首打印 `PHASE postprocess`（豁免 `gpu_idle` 最多 20 分钟并暂停 `noprogress`，切回训练打 `PHASE running`；绝不因高 CPU 或 `PROGRESS` 自动压制 `gpu_idle`）。
   - **兜底模式（非常规，优先主力 `worker`）**：
     - 补挂单进程：`export LABMON_TOKEN="$(cat ~/.config/labmon/client.token)"` 后跑 `labmon colab launch -s <会话> attach --pid <PID> --log /tmp/train.log --project <id> --host-id <hid> --job <名> [--unassign]`（自然退出报 `rc=0`，成败核产物/日志，无队列/暂停）。
     - 纯内网无公网入口兜底：`labmon colab launch -s <会话> -- <裸命令>` 后本机后台跑 `labmon colab relay --pid <PID> --log /tmp/train.log --project <id> --host-id <hid> --job <名> --stop-vm`（自带短 exec 无需 `keepalive`；不提供留盘宽限或多任务队列）。
     - `--log` 只追读单个主日志：自写并发包装脚本须定期向主日志汇总打印累计 `PROGRESS k/N`（及 `PHASE`）并 flush，避免静默误报。
5. **收尾、远程停机与排查**：
   - 24h 上限前（满 22h 报 `host_expiring:`）：确认 `push-ckpt` 已完成且 `.sync_state.json` 处于 `ok`，脚本可调 `labmon_ephemeral.remaining_seconds(max_hours=24.0)` 提前换实例。
   - 网页「停止实例」会自动优雅停任务并等待断点/产物收敛后释放；**每次收尾必跑 `labmon colab stop -s <会话>`** 核对活跃数，清理旧记录用 `labmon colab cleanup <host_id> | --project <id> | --all`。
   - `colab exec` 因 `wss://` 被代理拦截报 403/断连时，立刻 `labmon colab stop` 止损，换支持 WebSocket 的代理节点或回退实验室队列 / 附录 B。

## 2. 双层共享目录、4-Pass Seqlock 断点与成员本机双向取放

- **Drive 双层共享目录规范**（面向任意多位互信成员，无人数硬上限，推荐池主使用专用共享 Google 账号）：
  - **共用资产层**：`<pool_root>/shared/{datasets,weights,envs}/` — 池内成员共用读取、一份复用（单包 `.tar`/`.parquet` 或 wheel/安装脚本，避免多人重复存大数据集；默认只读，仅显式 `--allow-shared-write` 才允许写入共享层）。
  - **个人隔离层**：`<pool_root>/users/<user>/projects/<proj>/` — 各成员各自实验代码、断点（`checkpoints/`）与最终产物（`runs/<job_id>/`）；本机与 VM 双端严格按 `<pool_root>/users/<user>/` 前缀围栏校验，防误读误写他人目录（个人目录围栏校验到 `users/<user>/` 层，推荐其下按 `projects/<proj>/` 组织；`pull` 拉取项目目录默认排除 `checkpoints/`、`runs/` 与 `generations/` 子树，显式拉取某次运行产物目录时按 `_out_manifest.json` 精准恢复）。
  - 个人单用场景仍兼容传统 `labmon/{datasets,weights,envs,cache,tmp-transfer}/` 与 `labmon/projects/<proj>/`。
- **纯 Python Drive v3 同步与零 `refresh_token` 出本机**：
  - 本机复用 `~/.config/rclone/rclone.conf` 与 `~/.config/labmon/rclone-gdrive.env`：配置了自建 `client_id` / `client_secret` 时直接刷新 Google OAuth2 令牌端点；未自配 `client_id`（含仅配 `rclone-gdrive.env` 走 `rclone` 公共客户端）时自动生成权限 `0600` 的临时 `rclone.conf`、剔除旧环境变量后执行 `rclone --config <tmp> about` 刷新并严格校验真实到期时间，用后即删临时文件。高频读写时，`rclone` 公共 `client_id` 容易触发 Google Drive 共享配额 `403 rateLimitExceeded`，建议在 Google Cloud Console 免费自建个人 `client_id` / `client_secret` 填入配置。
  - 每次仅把短寿命 `access_token` 经一次性环境文件安全通道（读后即删、不进命令行与源码、日志全脱敏）送入 VM 内存，并按 SHA-256 校验按需懒下发独立单文件 `/tmp/labmon/drive_sync.py`（绝不进 `worker_zipapp`）。
  - 4 MiB 以下小文件走 `multipart/related`，4 MiB 以上大文件走 `uploadType=resumable` 16 MiB 分块 HTTP 308 断点续传（失败自动对账已确认字节偏移、404/410 重建会话防重名）；MD5 与大小一致自动跳过。
- **4-Pass Seqlock 断点写法（训练脚本约定）**：
  - 写断点前先向槽位目录 `.seq` 写入奇数（如 `1`），全部写 `.tmp` 后 `os.replace` 原地替换 `ckpt.pt`、`ckpt_log.jsonl` 与 `ckpt_meta.json`（含 `ckpt_size`、`log_size` 与偶数 `seq`），再向 `.seq` 写入偶数（如 `2`），最后原子更新顶层 `$LABMON_CKPT_DIR/.sync_token`。
  - `push-ckpt` 按 Pass 0（`.purge_remote` 清旧槽位）→ 稳定偶数代次硬链快照 → Pass 1（载荷上传至不可变 `generations/<gen_id>/` 并复核）→ Pass 2（最后提交 `_manifest.json` 与 `.sync_token`）→ Pass 3（按 `.prune_ckpt`/`.complete` 裁剪已完结大权重）执行；中途崩溃时 `_manifest.json` 仍指完整旧代，同代重复提交幂等。
- **成员本机双向取放指引（Google Drive 原生文件夹共享，不破 OAuth 边界）**：
  - **池主 OAuth 凭据永不离池主本机**，绝不把池主的 `rclone.conf`、`rclone-gdrive.env` 或 `refresh_token` 分发给成员。
  - **池主授权与成员目录映射**：池主在 Google Drive 网页端将 `<pool_root>`（或分别将 `<pool_root>/shared/` 设为查看/编辑者、将 `<pool_root>/users/<member>/` 设为编辑者）原生共享给各位成员各自的 Google 账号。成员接受共享后，用以下任一方式将共享目录映射给 CLI：
    1. **快捷方式映射（推荐）**：在 Google Drive 网页端「与我共享」中右键 `<pool_root>` →「整理」→「添加快捷方式」到自己的「我的云端硬盘」根目录下（`labmon colab drive` 会自动跟随 `shortcutDetails.targetId` 解析目标目录）；
    2. **直接传共享文件夹 ID**：复制共享文件夹网页链接末尾的 ID，运行 CLI 时传 `--root-folder-id <共享目录ID>`（此时路径相对该共享目录书写，例如 `--src users/bob/projects/exp2/runs/run1`）。
  - **成员本机取放**：成员在自己电脑用**自己的 Google 账号**直接通过浏览器 Drive 网页端，或用自己账号配置本机 `rclone` 后运行 `labmon colab drive --local` 双向传数据集、取产物：
    ```bash
    # 方式 A（已添加快捷方式到个人盘根目录）
    labmon colab drive push-out --local --pool-root labmon_pool --user bob \
      --base-dir ./local_exp --dst-remote labmon_pool/users/bob/projects/exp2/input
    labmon colab drive pull --local --pool-root labmon_pool --user bob \
      --src labmon_pool/users/bob/projects/exp2/runs/run1 --dst ./downloaded_run1

    # 方式 B（直接通过共享文件夹 ID 访问）
    labmon colab drive pull --local --root-folder-id <共享目录ID> \
      --src users/bob/projects/exp2/runs/run1 --dst ./downloaded_run1
    ```
  - **池供给侧常驻守护（`labmon colab host`）与手工热卡一键收编**：
    - 池主在本机安装 `labmon colab host`（`labmon colab host token --pool colab:<账号> --save` 后 `labmon colab host install --pool colab:<账号> [--drive-remote gdrive --pool-root labmon_pool]`；macOS 自动用 `launchd` + `caffeinate -s`，Linux 用 `systemd --user`），Google OAuth 凭据全程不离池主本机。
    - 守护在线后，池内有排队任务、无规格匹配热卡且未满并发上限时会自动按多档位顺延抢卡、下发统一 worker 并自动同步 CU 余额与 Drive 摘要、执行低频 kernel 保活与两阶段停卡确权，巡检发现失联空卡自动止损，但**绝不触碰外部未纳管的个人手工会话**。
    - 本账号已有手工 `colab launch` 热卡时，池主与任意授权成员可通过 `POST /api/colab/pools/colab:<账号>/adopt` 将其一键收编为池热卡，立即接管排队任务并取消原抢卡意图。
  - **互信热卡连续复用、Colab 池环境变量与超时/CU 预算保护（#1171）**：
    - **任意多位互信成员接力复用**：解除「至多 2 人」硬上限，单张热卡跑完一单后必须经 `pool_lease_reset`（进程组彻底退出 → 若启用 Drive 同步则确认断点/产物同步收敛 → GPU 任务 `nvidia-smi` `0 MiB` 显存归零核查，纯 CPU 任务跳过 → 核对清理独立租约目录）并经四元组确认后才回到 `warm_idle`；每次预约与派发前均动态核验池成员授权、项目与冻结状态，并在切换项目时刷新 `allowed_projects`；若同步失败会阻断复用、保留本地目录并发告警，若显存未归零或清理异常则转入两阶段释卡；空闲超过 `idle_release_s` 且无兼容任务自动排空释卡（Agent 离线或超时确需止损强停时会记录异常释放证据并告警）。
    - **Colab 池扩展只读环境变量**：除全主机统一的 `LABMON_PROJ`/`LABMON_SHARED`/`LABMON_GPU_TYPE`/`LABMON_VRAM_GIB`/`LABMON_RAM_GIB`（不会被项目 `.env` 覆盖）外，Colab 池额外注入 `LABMON_COLAB_POOL`、`LABMON_HIGH_MEM`、`LABMON_WORK_DIR`、`LABMON_OUT_DIR`、`LABMON_CKPT_DIR`。
    - **运行超时保护（`timeout_min=`）与 CU 预算保护（`max_cu=`）**：行尾 `#` 注释支持 `gpu=`、`high_mem=`、`timeout_min=`、`max_cu=`（识别引号与转义空白，不误解析命令正文；Colab 池单卡上限不支持 `gpus>1`）。`timeout_min=` 由 worker 用单调时钟跟踪并在发信号前先持久化超时意图；`max_cu=` 在抢卡/绑定前做并发 CU 余额预留（含在途抢卡与未对账暂估占用），运行期结合实例实测/同规格观测速率提前触发保卡止损并做最终对账（明确为**预算保护**机制，依赖可用速率或账本采样，非绝对零超支）。
    - **保卡停单 / 停止并释卡双语义与在线尾日志**：`labmon queue kill colab:<owner> <job>` 默认「仅停此单（保卡续跑）」（热卡重置确认回 `warm_idle` 接下一兼容单；Agent 离线回 409 不会静默销毁实例），显式加 `--release` 才「停止并释卡」（先等排空确认再执行两阶段停卡，异常强停会记录告警），返回 4 态反馈（停止已受理 / 进程已退 / 收尾完成 / 释卡已确认）；`labmon queue log colab:<owner> <jobs> <job> [--attempt-id <ID>]`（`GET /api/queue/log`，限 64 KiB / 1000 行）优先按实际物化路径（含嵌套清单）向在线实例实时拉取尾日志，仅传输离线时回落 SQLite 留存尾日志或返回离线提示，目录围栏/权限拒绝直接返回 403（看板不做长期日志归档）。

## 附录 A：本机定时自动刷新 CU 摘要（须经用户同意）

实例在跑时 `keepalive`/`relay` 已每 15 分钟同步；用户同意开启空闲 15 分钟定时 `labmon colab sync` 后按系统配齐：macOS `launchd` 的 `PATH` 须含 `/usr/sbin:/sbin`（感知系统代理，可传 `--colab-bin`）；Linux `cron` 设代理变量；Windows 用 `schtasks`。

## 附录 B：浏览器 Notebook 兜底接入

仅 `google-colab-cli` 不可用或需交互调试时使用：Colab 左侧 Secrets 放 `LABMON_URL` 与 `LABMON_TOKEN`，挂载 Drive 后从 `/api/client/ephemeral.py` 下载客户端，用 `with labmon_ephemeral.track(project=..., host_id=..., job=..., est_min=..., drive_root=..., artifact_dir=..., unassign=True) as run:` 包裹单条循环并调 `run.progress(step, total)`（支持 `run.stop_requested`、`run.set_phase("staging"|"running"|"postprocess")`、`fail_grace=` 与 `remaining_seconds()`）。
