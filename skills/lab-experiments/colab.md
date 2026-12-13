# Colab 临时实例独有差异与 Drive 规范

[SKILL.md](SKILL.md)「看到某个标签时多做一步」中 `临时盘`/`限时计费`/`仅出站`/`推模式` 的展开，只写 **Colab 独有差异**；通用流程、环境变量 `$LABMON_PROJ`/`$LABMON_SHARED`、进度行与告警处置见 [SKILL.md](SKILL.md)、[lists.md](lists.md)、[alerts.md](alerts.md)，接口字段见 [docs/api.md「推模式临时主机」](../../docs/api.md#推模式临时主机与个人-colab-额度213281)。

> **区分两种保活**：Colab 不使用集群 **GPU 空载保活**（`ka.sh`）。本文 `labmon colab keepalive` 是**会话/连接保活**——定时发短 exec 防 Colab 判 kernel 闲置回收实例。

## Colab 独有红线

- **职责与凭据边界**：labmon 只负责监控调度、唤醒 `labmon wait` 与个人 CU 摘要，不代抢卡、不管文件传输、不收 Google OAuth 凭据。主力 `labmon colab launch ... worker` 自动用本机 `labmon login` 预换单实例短寿命 `agent_token`，长期 `client.token` 不离本机（无需手动导出 `LABMON_TOKEN`）；兜底 `attach`/Notebook 的 `LABMON_TOKEN` 与 rclone OAuth token 只放本机 `chmod 600` 文件、运行期临时环境变量或 Colab Secrets，绝不写入仓库、`monitor.toml`、日志或 Drive。
- **开卡前已登记、降级先问用户**：开卡前先 `labmon project push` 并确认已 `labmon login`；无货降级（如 `A100` → `L4`）或回退实验室队列先问用户并同步 `labmon notify send`。
- **只用短 exec，不空烧 CU**：统一走 `labmon colab launch / keepalive / relay / stop`（均带外层硬超时），**勿裸跑无超时上游 `colab exec`**（禁 `colab exec --timeout 0`）。队列收尾带 `--unassign`（短跑带 `--unassign-delay`）；结束、放弃或失败立刻 `labmon colab stop -s <会话>`；后台抢卡进程每会话最多一个，不用即停。
- **Drive 两层存储与单包中转**：训练读写在容器热盘 `/content/work/`；Drive 只放打包资产、checkpoint 与最终产物，不放 `.git/`、碎文件与高频日志，不直接 mmap Drive FUSE，不对 Drive 跑 `du`/`find`，多小文件打单 `.tar` 中转。

## 1. 无头 CLI 工作流（`google-colab-cli` + 统一 worker）

首选官方 `google-colab-cli` 搭配主力 **`labmon colab launch -s <会话> worker`**（临时 Agent 运行统一 `labmon/worker/`，完整支持 `labmon queue *`、`par=N`、跨机 `after=`/`afterany=`；旧用 `colab relay` 的项目更新后新实例直接切回 `worker`，仅无公网入口无法回连时才退回 `relay`；浏览器 Notebook 见[附录 B](#附录-b浏览器-notebook-兜底接入)）：

0. **首次接入一次问清与准备**：
   - 沿用同课题已有的 `--project <id>`。
   - 未经同意绝不静默装软件、写定时任务或碰 OAuth 凭据。首次接入 Colab 在**一条消息**里一次问清用户（同 [SKILL.md](SKILL.md) 优先调用可点击选择题工具），**默认推荐配齐** `google-colab-cli`、`rclone`（Drive 免弹窗同步）与空闲 15 分钟定时 `labmon colab sync`（附录 A）。
   - 获同意后按当前系统自动装好并配定时任务，仅把浏览器 OAuth 授权留给用户本人。
1. **查额度与抢卡**：
   - 跑 `labmon colab sync` 刷新 CU（配了 rclone 顺带刷 Drive 额度），看 `labmon status`「Colab 额度」规划。
   - 无货时可在本机起单个独立后台探测脚本：每 30 秒先查 `colab usage`（`Active assignments = 0` 才试）再带超时 `colab new`，分配成功打 `ALLOCATED` 即退；取消或会话结束前必须终止。
2. **多实例隔离**：多台并发须隔离 `--config <状态.json>` + `-s <session>`、`--host-id`（单项目最多 5 台）、任务名与 `--artifact-dir`。单台吃不满卡用 `# labmon: par=N`，不拆假 `host_id`；见 `ephemeral_dup:` 立刻停多余实例。
3. **存储选型与落盘提示**（看板与 CLI 按 `--artifact-dir` 自动标明 Google Drive 保留 vs 容器本地盘销毁即丢失）：

   | 场景 | 存储方式 | `--drive-root` | 释放方式 |
   |---|---|---|---|
   | 几小时短跑、不跨 VM | 仅热盘 `/content/work/`（0 弹窗） | 不写 | `--unassign-delay 300`，宽限期内 `colab download` 后 `colab stop` |
   | 多实例、跨 VM 续跑、大产物 | **首选** rclone 运行期环境变量注入（0 弹窗） | 不写 | 结束后 `rclone copy` 回传再 `--unassign` |
   | 单台 VM 临时挂载 Drive | `colab drivemount` 挂 `/content/drive/MyDrive`（每台需确认一次） | `/content/drive/MyDrive/labmon` | `--unassign` |

4. **启动统一 worker、会话/连接保活与盯**：
   ```bash
   labmon colab launch -s session-1 --cwd /content/work worker \
     --project demo-paper --host-id colab-l4-01 \
     --root /content/work --jobs /content/work/jobs.txt \
     --drive-root /content/drive/MyDrive/labmon \
     --artifact-dir /content/drive/MyDrive/labmon/projects/demo-paper/runs/exp1_s0 \
     --unassign

   # 独立放后台两条（不嵌套）：会话/连接保活 + wait
   labmon colab keepalive -s session-1 --pid <launch 打出的 PID> --project demo-paper --host-id colab-l4-01
   labmon wait --project demo-paper --job exp1_s0
   ```
   - **必须跑会话/连接保活**：脱离 kernel 后若长时间无 `colab exec`，GPU 满载也会被 Colab 回收。`labmon colab keepalive` 默认每 5 分钟发一次短 exec 维持会话/连接保活，并每 15 分钟顺带 `labmon colab sync`，远端进程退出即自行结束；`wait` 返回后确认其已退出。
   - **Colab worker 独有开关**：状态与队列锁留容器 `/tmp/labmon/<host-id>`（绝不放 Drive FUSE）；高抢卡成本加 `--fail-grace 900`（失败留盘 15 分钟原地修 bug 并 `queue retry`）；跑完还要加任务加 `--keep-vm`（可选 `--handover-grace 600`）待命交棒。
   - **混合任务收尾防 `gpu_idle` 误报**：GPU 训练结束转多核 CPU 核验或打大包前，在日志行首打印 `PHASE postprocess`（豁免 `gpu_idle` 最多 20 分钟并暂停 `noprogress`，切回训练打 `PHASE running`；绝不因高 CPU 或 `PROGRESS` 自动压制 `gpu_idle`）。
   - **兜底模式（非常规，优先主力 `worker`）**：
     - 补挂单进程：`export LABMON_TOKEN="$(cat ~/.config/labmon/client.token)"` 后跑 `labmon colab launch -s <会话> attach --pid <PID> --log /tmp/train.log --project <id> --host-id <hid> --job <名> [--unassign]`（自然退出报 `rc=0`，成败核产物/日志，无队列/暂停）。
     - 纯内网无公网入口兜底：`labmon colab launch -s <会话> -- <裸命令>` 后本机后台跑 `labmon colab relay --pid <PID> --log /tmp/train.log --project <id> --host-id <hid> --job <名> --stop-vm`（自带短 exec 无需 `keepalive`；不提供留盘宽限或多任务队列）。
     - `--log` 只追读单个主日志：自写并发包装脚本须定期向主日志汇总打印累计 `PROGRESS k/N`（及 `PHASE`）并 flush，避免静默误报。
5. **收尾、远程停机与排查**：
   - 24h 上限前（满 22h 报 `host_expiring:`）：确认 checkpoint 已原子同步 Drive，脚本可调 `labmon_ephemeral.remaining_seconds(max_hours=24.0)` 提前换实例。
   - 网页「停止实例」会自动优雅停任务并 `runtime.unassign()`；**每次收尾必跑 `labmon colab stop -s <会话>`** 核对活跃数，清理旧记录用 `labmon colab cleanup <host_id> | --project <id> | --all`。
   - `colab exec` 因 `wss://` 被代理拦截报 403/断连时，立刻 `labmon colab stop` 止损，换支持 WebSocket 的代理节点或回退实验室队列 / 附录 B。

## 2. Drive 目录、单包中转与 rclone 免交互同步

- **Drive 规范目录（`labmon/`）**：共享层 `datasets/`（单包 `.tar`/`.parquet`）、`weights/`、`envs/`（仅放 wheel/安装脚本，不放解开的 venv）、`cache/`、`tmp-transfer/`（用完即删）；项目隔离层 `projects/<project_id>/runs/<job_id>/`（`ckpt.pt`、`metrics.jsonl`、`DONE`）。公开资产先 `rclone lsf` 查重并在云端直下，不绕本机。
- **Drive 单包中转**：按批 `tar cf` 打单包传 `tmp-transfer/<proj>/`，实例拉到 `/content/work/` 解包，算第 k 包时后台预取第 k+1 包，用完删本地目录并 `rclone deletefile` 删整包。
- **rclone 免交互注入（0 弹窗）**：本机 `rclone authorize "drive"` 拿到 token 存 `chmod 600` 文件；实例内存注入 `RCLONE_CONFIG_GDRIVE_TYPE=drive`、`RCLONE_CONFIG_GDRIVE_SCOPE=drive`、`RCLONE_CONFIG_GDRIVE_TOKEN='...'`（可选 `RCLONE_CONFIG_GDRIVE_ROOT_FOLDER_ID` 缩权；S3 用 `RCLONE_CONFIG_STORE_*`）。坚持「热盘训练 + `rclone copy` 回传」，不对 `rclone mount` 做随机 I/O。
- **原子回写 checkpoint**：写 `.tmp` 后 `os.replace(tmp, path)` 同挂载点原子替换。

## 附录 A：本机定时自动刷新 CU 摘要（须经用户同意）

实例在跑时 `keepalive`/`relay` 已每 15 分钟同步；用户同意开启空闲 15 分钟定时 `labmon colab sync` 后按系统配齐：macOS `launchd` 的 `PATH` 须含 `/usr/sbin:/sbin`（感知系统代理，可传 `--colab-bin`）；Linux `cron` 设代理变量；Windows 用 `schtasks`。

## 附录 B：浏览器 Notebook 兜底接入

仅 `google-colab-cli` 不可用或需交互调试时使用：Colab 左侧 Secrets 放 `LABMON_URL` 与 `LABMON_TOKEN`，挂载 Drive 后从 `/api/client/ephemeral.py` 下载客户端，用 `with labmon_ephemeral.track(project=..., host_id=..., job=..., est_min=..., drive_root=..., artifact_dir=..., unassign=True) as run:` 包裹单条循环并调 `run.progress(step, total)`（支持 `run.stop_requested`、`run.set_phase("staging"|"running"|"postprocess")`、`fail_grace=` 与 `remaining_seconds()`）。
