# Handling alerts one by one

> **Always reply in the language the user is using in the conversation. Follow any explicit language preference from the user.**

Expansion of [SKILL.md](SKILL.md) [Unified experiment workflow](SKILL.md#unified-experiment-workflow). Full trigger rules live in [docs/workbench.md](../../docs/workbench.md#告警).

When `labmon wait` exits with code 1, **re-attach `wait` with the exact same command first, then resolve every alert in the same turn**. Never kill running jobs, rename tasks, or change tags to bypass alerts. When an alert is caused by a tool defect, missing flag, or forced manual workaround, also file `labmon report` ([SKILL.md](SKILL.md#reporting-labmon-issues-and-suggestions)).

> **Per-key deduplication**: `labmon wait` deduplicates by alert key and will not wake you again within the window just because a value changes. Verify and close each alert when received.

## 联合清单

- 无池能接或范围缩小，查 `labmon host list --project P` 与 `labmon queue ls domain --project P`。确认项目算力、池成员资格、共同项目目录和环境来源。旧版本请管理员升级共享盘程序与池内 worker。剩余池继续领，在跑任务按原机收尾。
- 规格不足，运行 `labmon worker fit domain <dir> <list> --list --project P`，核对单机 `gpus` 和每卡 `vram`。离线、排空或规格未知时等状态恢复。不要靠提高 `par` 或复制任务解决。
- `job_limit:<清单>`：已确认有任务暂无符合时长要求的执行池。先查原清单、`est_min=`、同项目同族及同 `tag` 近期成功实测，再用 `labmon worker fit domain <dir> <list> --list --project P` 核对各池。仅本池跳过且有其他合规池时继续等待，不要重投。全部受阻时按[共有池单格时长](lists.md#共有池单格时长)处理；若为提交 409 整批未提交，则须修正后重提。禁止低报、改名、换 `tag`、假拆段或清历史绕限。
- 登记待确认，按原项目、清单与池范围重试原命令。若已登记但授权待确认，等同步后查一次列表。冻结或待核验先查 `queue log` 与产物，核实原执行机已收尾再重试。不要强收认领或改共享盘状态文件。

## 人工介入

仅当下一步必须由人处理时登记。进度汇报、常规完工、可自愈报错和已有原生告警覆盖的情况禁用。不要填写凭据或原始日志。

| 判断 | reason |
|---|---|
| 需本人授权、登录或操作外部系统 | `auth_or_external` |
| 有多种可行方案，需负责人决定 | `decision_gate` |
| 已尝试可行的恢复办法，仍无进展且需要人排障 | `stalled` |
| 继续会越权或造成不可逆损失，已安全暂停 | `safety_stop` |

全线受阻用 `blocked`，还有工作能继续用 `partial`。同一问题复用同一键，摘要限 80 字，确认事项限 120 字。处理后立即关闭。

```sh
labmon escalate open --project demo --reason decision_gate --key eval:scope --holding blocked --summary "评估范围待定" --ask "是否加入对照组？"
labmon escalate list --project demo --open
labmon escalate resolve --project demo --key eval:scope
```

默认只记看板待办。项目主人在「我的账号 → 推送」开启「人工介入提醒」后才可能收到手机通知。`partial` 还需开启常规回执。免打扰期间挂起，处理后或 24 小时未更新则取消补推。

## Changes made on the dashboard

收到 `maintenance` 唤醒，先重新挂起 `labmon wait`，再核对操作者、时间、原因、任务与输出。已经重新排队的任务继续跟踪。结果不明时核对清单、日志和产物，请管理员按原操作编号查单，不要再发一次重跑。

- `page:…`: a maintainer updated project state on the dashboard.
  - `deploy` without `skills/` changes and `report` receipts print as non-blocking notes without exiting `wait`; `deploy` with `skills/` changes still exits 1 so you re-read the updated skill files;
  - `compute`: rerun `labmon host list --project <id>` to re-check allowed compute;
  - `move`: register new lists on the target host; `rm`/`restore`: re-register as needed; `pause`: wait for resume without altering lists;
  - `config`: `wait` already pulled the updated `monitor.toml` locally — commit it with your project instead of reverting.
- `sync_conflict:…`: both sides edited `monitor.toml`. Run `labmon project pull -c monitor.toml` (your local copy is saved to `.labmon/monitor.toml.mine`), merge, and let `wait` push it back.
- `sync_error:…`: syntax error in local `monitor.toml`; fix what the error reports.

## Jobs

- `failed:<job>`: inspect exit code and tail logs with `labmon status`:
  - **OOM kill**: the worker automatically raises the estimate for this class. Once you confirm it is not a code bug, run `labmon queue retry` without altering `vram=` or changing `tag`.
  - **Instant crash after renewal/container reset missing `$LABMON_CACHE`**: add `needs=` or idempotent rebuild at the start of the command per [lists.md](lists.md#where-files-go), then `queue retry`.
  - **任务瘦身后仍被旧峰值拦住**。用 `labmon worker reset-hist <host|pool|all> --project <id> (--tag <tag> [--name <prefix>] | --name <prefix> | --all-tags)` 重置资源峰值与 OOM 下限。旧耗时也影响估时或截止准入时加 `--dur`。`--dur` 会同时重置共有池单格时长准入历史，仅在真实工作量改变且旧实测失真时使用，禁止为绕过池上限而重置。仅需重置整个项目时才用 `--all-tags`。两种重置都保留 `usage.jsonl`、历史曲线和公平份额。
  - **Colab ephemeral failure**: check where outputs were written (Google Drive survives release; container local disk is wiped on teardown) and decide whether to sync back before releasing.
- `cpu_low:<source>:<class>`: under-provisioned cores. Raise `cpus=` on queued jobs in this class and confirm code respects `$LABMON_CPUS`; if single-threaded is intended, setting `OMP_NUM_THREADS=1` suppresses the alert.
- `cpu_high:<source>:<class>`: declared `cpus=` far exceeds usage. The worker converges automatically; to free cores immediately, lower `cpus=` on queued rows (no need to split train-then-CPU-summary rows).
- `ram_high:<source>:<class>`: manual `ram=` far exceeds steady-state usage. Leave running jobs alone and lower or remove `ram=` on queued rows in this class.
- `vram_high:<来源>:<类>` 表示手写单卡显存明显高于实测。先核对后续阶段和同族历史的最高用量，确认有余量再调低未开跑同类变体的 `vram=`。在跑任务不必停，记账不变。独用期间利用率低只是一条排查线索。
- `est_low:<清单>:<类>` 提醒手写估时偏低。在跑任务不必停。先用 `labmon status` 核对进度，按实跑耗时调高同清单未开跑同类任务的 `est_min`，或拆短任务。没有待跑同类时，复核下次提单的估时。同轮有 `task_lease:` 时先处理租期风险。
- `noprogress:<job>:…`: past estimate with no real progress (`k > 0`); silence wakes again on a backoff ladder. Check `labmon status`: if running fine, do not kill — add real `PROGRESS k/N` to queued scripts (no fake shell progress). If stuck, run `labmon queue kill`.
- `progress_skew:<lane>:<class>`: progress ticks are severely skewed against wall time. Leave running jobs alone; fold lightweight validation/export/packaging into 1–2 steps per [lists.md](lists.md#progress-lines-required) instead of 1:1 with heavy training.
- `log_silent:<job>:…`: no log output for a long stretch. Kill stuck jobs with `labmon queue kill`; for legitimate quiet phases, add progress lines or raise `log_silent_min`.
- `void:…`: exclusive run was disturbed or preempted by a borrower; the worker automatically requeued it. Do not delete `.failed` manually.

## Lanes and queue head

- `gpu_idle:<host>:…`: on persistent hosts, check for stalls and dependencies. Multi-GPU jobs are evaluated as a group; advancing `PROGRESS` within the same segment suppresses the alert (initial sample or repeated lines do not). On **CU/hr-billed Colab ephemeral instances**, the window is tighter, the alert also pushes to the user, and it fires even with step progress — inspect for CPU fallback or I/O wait (`PHASE postprocess` exemption rules are in [colab.md](colab.md)). If stuck or no longer needed, verify output location (sync container local disk to Drive first) and stop immediately with `labmon colab stop -s <session>` to cut burn.
- `lock_dead:<lane>:…`: worker process is gone (often after container restart). Check `labmon records --host <host>` and restart with `labmon worker start <host>` if needed.
- `cpu:<lane>`: queue head blocked on CPU quota. Wait if the message says accounted exceeds measured; otherwise lower `cpus=` or switch hosts. Never set `cpus=0`.
- `dep:<lane>:…`: if upstream failed, fix and `labmon queue retry`; if cyclic or misspelled, fix `after=`.
- `state_dir_dup:<state-dir>`: two active lists share the same `QUEUE_STATE`. Remove the redundant registration with `labmon worker rm` or assign a separate state directory.
- Simulation reports “cannot place / no start time”: adjust resource hints or move to an available host without interfering with other projects.

## Hosts (unified alert keys)

- `host_down:<host>` (persistent SSH / outbound Agent) or `host_down:<host>:<instance>` (push-mode ephemeral instance lost contact; wakes both session and user):
  - **SSH host**: check `labmon records` for reboot or renewal. On port timeout follow [SSH port timeout](#ssh-port-timeout) below; escalate other sustained outages to the user.
  - **Outbound Agent host**: do not bare-SSH; inspect `labmon records` or ask the user to check network connectivity and the `labmon-agent` service.
  - **Push-mode ephemeral instance**: leftover `running` state was transitioned to `failed`. Check whether checkpoints reached cloud storage (anything on container local disk is lost), mount storage on a fresh instance, and `--resume` ([colab.md](colab.md)).
- `host_expiring:<host>:…`: approaching expiry or runtime cap:
  - **Borrowed host**: stop adding jobs once time is up or agreed work finishes.
  - **Short-term rented host**: pull and verify outputs immediately, do not queue jobs that cannot finish, and ask the user to renew externally and run `labmon host edit --until` (or `host return` when releasing).
  - **Push-mode ephemeral instance**: nearing the 24h cap or projected to overrun. Confirm checkpoints synced atomically to Drive, stop starting new jobs, and prepare a fresh instance.
- `task_lease:`: re-attach `labmon wait` first, then inspect list, progress, ETA, and current lease deadline via `labmon status`. If ETA is unknown, check the last two real progress increments. If a verified resumable checkpoint exists on the Shared Drive, keep monitoring; otherwise warn the user about interruption risk and agree on splitting or rescheduling. Never stop jobs or operate the platform on your own.
- `host_cut:<lane>:<host>:…`: queue head cannot finish before the cutoff and will not be dispatched. Move queued jobs to another host (or a shared list), or ask the user to extend the agreement/lease.
- `drain:<host>:…`: host is draining; wait for renewal/return to finish or switch hosts.
- `renew_ready:<host>:<time>`: renewal finished and drain cleared. Re-attach `wait` and resume queueing.
- `disk_low:<host>:<path>`: low disk/Drive space or local-disk gate triggered:
  1. Run `labmon disk` to locate usage (never run `du`/`find` on a Shared Drive or Drive);
  2. On local disk, preview `labmon worker clean <host> [--project <id>]`, then rerun with `--yes`; on cloud Drive, remove stale checkpoints selectively;
  3. If still short, list large `projects/` paths for user confirmation before deleting anything.
- `disk:<project>` / `disk_person:<project>` / `bigwrite:<job>:<time>`: Shared Drive growth spike on this project, personal cross-directory spike synced to active project sessions, or excessive Shared Drive writes by one job. Close out every occurrence immediately — **never ignore these alerts and let the Shared Drive fill up**:
  1. Run `labmon disk` and `labmon disk --me` to pinpoint large directories/files (never run `du`/`find` on a Shared Drive);
  2. Pause or remove queued large-write jobs (`labmon pause` or `labmon queue rm`) to halt further growth;
  3. Fix by source: move **open-source base weights / public datasets** into public `weights/`/`datasets/` (check duplicates first and use non-nesting atomic rename); move **recomputable caches** into `$LABMON_CACHE` (with `needs=`); move **run-then-evaluate large intermediate weights / probes / ablation checkpoints** to local `$LABMON_SCRATCH` (evaluate in-job, write back only metrics and representative weights, and clean up); add an `after=<downstream>` `gpus=0` cleanup row for large cross-host staging files;
     - 仿真或评测若把 GB 级逐 step 轨迹（`trace.csv`、全量策略调用 JSON）或冗长调试 `.log` 裸写到共享盘 `results/`，立即改为先写本机 `$LABMON_SCRATCH`，汇总后只回写紧凑指标。轨迹留档须压缩（`.csv.gz`、`.parquet`、`.json.gz`），禁止跨实验重复拷贝基线轨迹。
  4. **List paths and sizes for user confirmation before deleting old results or checkpoints**; never delete user artifacts unprompted.
- `idle:<host>:<check>`: GPU stays idle and the **GPU idle keepalive** check failed. Check blocked jobs, worker status, and stale host checks in `monitor.toml`.
- `throttle:<host>:<start>`: sustained container CPU throttling. Find hardcoded oversized thread counts and switch to `$LABMON_CPUS`.
- `shm_small:<host>`: `/dev/shm < 2 GiB` risks `SIGBUS` in multi-GPU jobs. Increase `--shm-size` or set `NCCL_SHM_DISABLE=1`.
- `returned_unfinished:<lane>:…`: host was returned with unfinished queued jobs. Re-register the list on another available host.

### SSH port timeout

1. On Windows or Git Bash, `getsockname ... Not a socket` or `Failed to connect to new control master` is a **local ControlMaster incompatibility**, not remote rate limiting. Check local `~/.ssh/config` and command flags, drop multiplexing, and switch to single-connection `tar` per [onboarding.md](onboarding.md). Also verify non-interactive `ssh` calls pass `-o BatchMode=yes -o ConnectTimeout=10` and lowercase `-p <port>` (OpenSSH 9.x `-P` sets `Tag` and silently connects to port 22; only `scp` uses `-P`). Apply the cooldown below only when real TCP connects time out or drop packets.
2. When `ping` works but SSH TCP connects time out or drop packets, assume rate limiting from too many recent connections first. Lab and platform port mappings commonly throttle by source IP and recover after ~10 minutes. **Stop all SSH retries to that endpoint for 10–15 minutes**, then test once per the [SSH transfer rule](SKILL.md#non-negotiable-rules). Do not jump straight to blaming firewall allowlists or requesting a jump host.
3. When only one entry host of a GPU Pool is throttled, check `labmon host list` for another authorized online SSH entry in the same pool. After confirming the Shared Drive path matches, upload to the original project directory via that peer with one SSH `tar` transfer instead of waiting.
4. Ask an admin to inspect ACLs or port mappings only if a single check after 15 quiet minutes still times out, or if a fresh network/terminal that never burst-connected also fails.

## Borrowed and ephemeral instance alerts

- `borrow:<host>:<time>`: host borrowed successfully (same-drive shared lists claim automatically — just raise `par`).
- `borrow_back:<host>:…`: owner is actively using the host; no new jobs will dispatch, running jobs finish normally.
- `borrow_done:<host>:<time>`: borrow ended; move remaining work to other available hosts.
- `ephemeral_unmonitored:<account>:<time>`: more active Colab instances than online dashboard records. Audit sessions: if owned by this session, attach with `labmon colab relay -s <session> --pid <PID> --project <project> --job <job>` rather than stopping immediately; if not yours, ask the user first. Finish with `labmon colab sync`.
- `colab_budget:<account>:<short|low|short+low>`: CU balance cannot cover running jobs or is low. Checkpoint to Drive, stop adding jobs, read the quota section of `labmon status`, ask the user to top up or stop non-urgent instances, then run `labmon colab sync`.
- `ephemeral_dup:<project>:<job>`: two ephemeral instances run the same `job_id`. Stop the extra instance immediately to prevent overwriting outputs.

## Parallelism and multi-host execution

- `dep_blocked:<project>:<upstream-host>:<upstream-job>`: upstream is stuck while another usable host sits idle. Move the upstream into a shared list (`domain` or `pool[:<id>]`) using the suggested command; if it will clear shortly or data transfer is prohibitive, leave it and explain why to the user.
- `par:<project>:<lane>:<current-par>`: window is full while hosts still have room. Raise parallelism with the suggested `labmon queue par` command.
- `no_work:<start>`: the project has no work left. Let `labmon wait` exit on its own. Killing it after a `labmon status` check can leave completion unacknowledged and trigger an owner alert after the grace period. When re-attaching `labmon wait --job` while watched jobs are still running/queued, a leftover `no_work:<start>` prints as a non-blocking note and clears automatically without exiting 1.

## Dashboard itself

- `collector_stale`: dashboard collection stopped; notify the maintainer.
- `skill_updated`: CLI and bundled skill were updated. Close out in order: (1) re-attach `labmon wait`; (2) **before doing anything else, re-read every changed file by full path (especially `SKILL.md` [Non-negotiable rules](SKILL.md#non-negotiable-rules))**; (3) check running and queued lists against the new rules.
- `server_unreachable`: dashboard unreachable for 1 hour. Notify the user and immediately re-attach `wait`.
- `server_back`: connection restored. Re-attach `wait`, then verify state with `labmon status` and `labmon check`.
