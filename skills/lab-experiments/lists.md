# Queue list reference

> **Always reply in the language the user is using in the conversation. Follow any explicit language preference from the user.**

Expansion of [SKILL.md](SKILL.md) [Unified experiment workflow](SKILL.md#unified-experiment-workflow). Scheduling and execution internals live in [docs/worker.md](../../docs/worker.md).

## Commands

每个课题一个项目，按资源类型复用清单。算力池用 `labmon queue new pool <list>` 新建并登记，自动生成独立的 `.env`。后续用回执中的 `entry`。

```bash
labmon project init <pool[:<id>]|host> <topic>                  # Create project dir and list shared resources
labmon queue new pool <list> [--env-from <existing>] [--par N] [--root <dir>] [--project <id>]
labmon queue ls --project <id> [--host <host|pool>] [--jobs <list>] [--all] [--full]  # Include completed jobs / show uncut commands
labmon queue par <pool[:<id>]|domain|host> <list> <N> [--project <id>] [--root <dir>]
labmon queue add <pool[:<id>]|domain|host> <list> --project <id> --line "name | cmd" [--before <job>]
labmon queue rm <pool[:<id>]|domain|host> <list> --project <id> --job <job> [--cascade-after] [--dry-run] [--force]
labmon queue kill <pool[:<id>]|domain|host> <job> [--project <id>] [--requeue]
labmon queue retry <pool[:<id>]|domain|host> <list> --project <id> (--job <job> [...] [--force] | --all-failed)
labmon queue log <pool[:<id>]|domain|host> <list> <job> --project <id>
labmon worker status <pool[:<id>]|host>
labmon worker fit <pool[:<id>]|host> <dir> <list> --list --project <id>   # Check how many lanes fit
labmon worker fit <host> <job>…                                            # Check whether jobs fit
labmon worker start <host> / labmon worker stop <host> / labmon worker limit <host> heavy=2
labmon worker clean <host> [--project <id>] [--cache|--scratch] [--yes]    # Defaults to --dry-run; managed caches only
labmon worker rm <pool[:<id>]|host> <dir> <list>                           # Remove stale registration
```

管理员代重跑后，继续用原入口和原清单核对任务。联合清单提示「当前仅在剩余有效池运行」时，只核对这些池的进度。不要改归属、重新登记或向其他池另投一份。

### 同盘多池

先用 `labmon host list --project P` 核对项目可用池，`labmon queue ls --project P` 找同类清单。已有联合清单只用 `domain` 和原清单名。没有自用机也能用。以下示例假设 `pool` 自动联合了同盘多池。若只选到单池，把后续命令的 `domain` 换成回执中的 `pool:<id>`。

```bash
labmon queue new pool batch.txt --project P --par 2
labmon queue add domain batch.txt --project P --line "train1 | python train.py # gpus=2 vram=24 est_min=180"
labmon queue ls domain --project P --jobs batch.txt
labmon worker fit domain <dir> batch.txt --list --project P
labmon queue par domain batch.txt 3 --project P
```

上例 `est_min=180` 仅为示例，提交前按实际工作量估算，禁止照抄池上限。

- 跨盘时用 `pool:<id>` 选盘。两种入口都自动联合该盘全部有权池，仅有一个池时后续可自动扩池。指定子集用 `domain --pools A,B`，至少两个同盘池。确保代码、数据、环境及状态目录在各池均可用，本机缓存用 `needs=` 准备。`gpus` 是单机卡数，`vram` 是每卡需求。`fit` 按待跑行列各池规格，不保证立即开跑。
- 登记已有文件用 `labmon worker add pool <dir> batch.txt --project P`。重试沿用原入口。把空闲的普通清单转成联合清单用 `labmon worker add domain <dir> batch.txt --project P --pools A,B`。有认领或待核验结果时先完成收尾。`worker rm domain <dir> batch.txt --project P` 仅撤登记。
- `add/par/rm/retry/kill/log` 沿用登记，不再传 `--pools`。用原项目的一条 `labmon wait` 接收提醒，不复制任务、不分池轮询。见[联合清单诊断](alerts.md#联合清单)。

- **Make all queue changes via `labmon queue *`**: validates syntax, duplicates, cycles (including `par=1` order cycles and gang window conflicts), enforces directory scope, wakes sleeping workers, and writes atomically under lock. Never edit `.txt`/`.env` or delete `.failed` manually. After `project restore` or `worker rm`, `queue new --env-from <src>:<old.txt>` reuses the on-disk `.env` inside the same project scope and isolates `QUEUE_STATE`/`QUEUE_LOGS` (404 if absent).
- **Failures and dropped rows**: failures leave `.failed` and are skipped; fix and run `labmon queue retry`. When dropping a row with `after=` downstreams, use `labmon queue rm ... --cascade-after` (preview with `--dry-run`) to remove transitive downstreams and stale markers while keeping `.done` and `afterany=` rows.
- **Frozen claims on shared lists (offline/returned host，联合清单除外)**: after verifying outputs, rerun with `labmon queue retry --force` or drop with `labmon queue rm --force` (supports `--cascade-after`/`--dry-run`). For active claims, run `labmon queue kill` first.
- For in-list reordering, legacy single-host migrations (`queue move`), and manual registration (`worker add`), see [Advanced and appendix](#advanced-and-appendix).

## Where files go

Query `project_root` and `public_root` via `labmon host list --json`. Reference `$LABMON_PUBLIC/{datasets,weights,envs}` in scripts, `.env`, and `needs=`; when empty, prepare dependencies first instead of joining paths. Check `$LABMON_SHARED` and mounts only for cross-host sharing. Standalone hosts and managed Colab pools default to empty; manual agents require a verified `--drive-root`.

| Category | Shared Drive (no disk tag: cluster / GPU Pool) | Local disk (`Local disk`: standalone SSH / Agent / personal) | Scratch/Temp disk (`Temp disk`: Colab and ephemeral) |
|---|---|---|---|
| Code, queues, long-term outputs | `<shared-root>/<my-dir>/projects/<project>/` (use `project init` output; do not derive from host root or mount personal root) | `<data_root>/users/<account>/projects/<project>/` (lowercase account; owners may enable `allow_outside_root`, guests stay in their own dir) | Runs in VM hot-disk workspace; auto-delivery reads `$LABMON_OUT_DIR` |
| Public root `$LABMON_PUBLIC` | Same as `$LABMON_SHARED`; work root may sit beneath it | Configured local work root, or empty if unset | Explicit public root or mounted Drive root, or empty if unset; managed pools follow [colab.md](colab.md) |
| Cross-job recomputable cache | `$LABMON_CACHE` (container `/tmp`, wiped on renewal — add `needs=`) | `$LABMON_CACHE` (`<data_root>/.tmp/cache`, persistent locally; review/clean manually) | `$LABMON_CACHE` (released with workspace) |
| Single-job temporary files | `$LABMON_SCRATCH` (`/tmp/labmon/jobs`) | `$LABMON_SCRATCH` (`<data_root>/.tmp/jobs`; worker auto-cleans unreferenced failed dirs > 7 days old) | `$LABMON_SCRATCH` (isolated per attempt) |
| Unified read-only env vars | `$LABMON_PROJ` = Shared Drive project dir<br>`$LABMON_SHARED` = Shared Drive root<br>`$LABMON_GPU_TYPE` / `$LABMON_VRAM_GIB` / `$LABMON_RAM_GIB` | `$LABMON_PROJ` = local project dir<br>`$LABMON_SHARED` = `""`<br>`$LABMON_GPU_TYPE` / `$LABMON_VRAM_GIB` / `$LABMON_RAM_GIB` | `$LABMON_PROJ` = workspace root<br>`$LABMON_SHARED` empty by default (manual Agent may pass mounted `--drive-root`)<br>`$LABMON_GPU_TYPE` / `$LABMON_VRAM_GIB` / `$LABMON_RAM_GIB` (plus 5 Colab vars) |

- **One script across compute and hardware introspection**: all unified workers (all 11 host classes) inject read-only env vars via `apply_task_env`: `$LABMON_PROJ`, `$LABMON_PUBLIC`, `$LABMON_SHARED` (check `[ -n "$LABMON_SHARED" ]` under `set -u`), `$LABMON_GPU_TYPE` (empty for CPU-only), `$LABMON_VRAM_GIB` (minimum single-card VRAM GiB, `""` if unknown — never faked as `0`), and `$LABMON_RAM_GIB` (available RAM GiB, `""` if unknown). Adapt `batch_size` from these instead of hardcoding GPU models. Put high-frequency random I/O, temp files, and large data/weight warmups in local `$LABMON_SCRATCH` / `$LABMON_CACHE` + `needs=` to avoid slowing down the shared drive.
- **Local-disk isolation**: initialize with `labmon project init <host> <project>`. On standalone Linux and WSL2, keep code, queues, logs, and venvs on native Linux filesystems (ext4 on WSL2) — never reuse environments from Windows or other OSes.
  - External large-disk `datasets/`, `weights/`, and `archive/` may be symlinked into `<data_root>/`; personal project dirs must pass scope checks. Cross-OS mounts (such as `/mnt/<drive>` on WSL2) are read-only sources or cold archives only — never pass them to `--root`. Warm up heavy small-file DataLoader reads onto native `$LABMON_CACHE` or `$LABMON_SCRATCH`.
- **Isolated environment directories on every host**: on shared-drive, standalone, and personal hosts, never run `pip install` into system Python or `conda base` or modify system environments. Check existing `envs/` first; create missing ones via atomic reservation below. Put private incremental dependencies in a project `.venv` or isolated conda/venv directory, and specify `PY=` in the queue `.env`.
- **Deduplicate public resources first**: fixed hosts and GPU Pools follow the public root reported by `labmon project init`. `needs=$LABMON_PUBLIC/datasets/demo` counts as local on standalone hosts and shared inside shared mounts. Never download public datasets or open-source pretrained base weights into personal projects by default, and never hard-depend on another member's personal directory. Existing subdirectories under `envs/`, `datasets/`, and `weights/` are shared read-only — never modify, delete, or overwrite an existing directory. Contact an admin if a shared drive is mounted read-only.
  - Query `labmon disk public --domain bay --category datasets --json` first (omit `--domain` for all domains; paginate with `--offset` and `remaining_count`). Use returned `$LABMON_PUBLIC/...` paths. Prefer replacements for resources pending cleanup, which remain readable. Check missing entries in the public directory from `labmon project init` before creating anything.
  - **Open-source pretrained base weights**: check `$LABMON_PUBLIC/weights/` first; if absent, place them in public `weights/` as below (on cold/hot dual-disk fixed hosts, write to cold disk and symlink `weights/` into the work root). Never point `HF_HOME` or `TORCH_HOME` at `$LABMON_CACHE` (`.tmp/cache`) to store base weights long term.
  - **`datasets/`, `weights/` (static assets)**: write into a sibling `<name>.tmp`, verify integrity, then rename atomically without nesting — on Linux run `mv -Tn <name>.tmp <name> && test ! -e <name>.tmp` (`-T` prevents nesting into an existing directory, `-n` prevents overwriting, and `test ! -e` fails immediately if the target already existed so `.tmp` stays for cleanup; on macOS without `-T`, verify the target does not exist before renaming).
  - **`envs/` (absolute install prefixes)**: **never** create `.tmp` and rename (shebangs and hardcoded prefixes bake `.tmp`). After checking duplicates, reserve atomically with `mkdir envs/<name>` (fails if it exists), build directly at that final path (`uv venv envs/<name>` / `python3 -m venv`), and smoke-test entrypoints. Only run `rm -rf envs/<name>` if this session created the placeholder and creation then failed (for `conda-pack`, extract to the final path and run `conda-unpack`).
- 仿真和评测的 GB 级逐 step 原始轨迹（`trace.csv`、全量策略调用 JSON）与冗长调试 `.log` 禁止裸写共享盘 `results/`。先写本机 `$LABMON_SCRATCH`，在任务内汇总，只回写紧凑指标。轨迹确需留档时用 `.csv.gz`、压缩的 `.parquet` 或 `.json.gz`。跨实验引用同一份基线轨迹，禁止重复拷贝。
- **Large intermediate weights on local disk; delete archives after extraction**: write run-then-evaluate intermediate weights, probes, mappers, or ablation checkpoints (> 5–10 GiB per run or > 30 GiB per sweep total) to local `$LABMON_SCRATCH`, evaluate in-job, copy back only metrics and a few representative weights to the Shared Drive, and clean up intermediates. Before launching a batch sweep, run `labmon disk` and verify estimated total output is ≤ 15% of free Shared Drive space. Delete `.tar`/`.zip` archives right after verifying extraction; for > 20 GiB cross-host staging, add an `after=<downstream>` `gpus=0` cleanup row in the same list.
- **Shared-list local-disk guard**: jobs sent to `pool[:<id>]`/`domain` may land on different physical hosts (and renewals wipe container local disk while `.done` remains on the Shared Drive). Any dependency on local disk or `$LABMON_CACHE` **must declare `needs=<local><primary-copy>` or start with `[ -f path ] || rebuild`**. Bind jobs requiring one machine's unique unrecomputable local files to a single-host list.

## Queue lines

- Format `name|command`, `#` for comments, resource hints after trailing ` # `:
  `x4_s20|{ [ -f $LABMON_CACHE/w0.pt ] || $PY $LABMON_PROJ/cap.py --out $LABMON_CACHE/w0.pt; } && $PY $LABMON_PROJ/e4.py --w0 $LABMON_CACHE/w0.pt --out $LABMON_PROJ/runs/x4_s20   # est_min=216 vram=20 ram=30 tag=x4 needs=$LABMON_CACHE/w0.pt`
- Common hints:
  - `gpus=`: card count (default 1; `gpus=0` or omitted `gpus=` with `vram=0` means CPU-only).
  - `vram=` / `ram=` / `est_min=` / `cpus=` 分别填写单卡显存（GiB）、内存（GiB）、单卡预计分钟数和 CPU 核数。
  - `tag=` 是任务分类。同一 `tag` 共享显存与时长准入历史，只有显存需求和耗时都在同一量级的任务才共用。长评测与短探针应分用不同的 `tag`。
  - `needs=`: local cache dependency (`needs=local` or `needs=local<primary`); `after=` / `afterany=`: job dependencies (cross-list/cross-project: `project/job`); `gang=group:count`: multi-host DDP gang.
  - `exclusive=gpu|host|none`: exclusivity (`gpus >= 2` implies `exclusive=gpu`; set `exclusive=none` explicitly to allow sharing); `io=heavy|light`: I/O hint.
  - `timeout_min=` (trailing `#` only, all hosts): monotonic hard timeout in minutes surviving worker restarts; gracefully kills the process group, records `.failed`, and logs a `timeout` event.
  - Colab: read `effective_targets` and `accel_specs` from `labmon colab pools --json`. Write `# gpu=L4,A100` for preference order, `# gpu=L4` for L4 only, or `# vram=20` for a VRAM floor. Set queue default via `labmon queue new colab:<owner> jobs.txt --gpu L4,A100` (trailing `gpu=` overrides; CPU-only: `# gpu=CPU`). Check add receipts before retrying — do not resubmit ([colab.md](colab.md#selecting-a-gpu-per-job)).
  - Colab `high_mem=1` requests high RAM; avoid `max_cu=` on routine jobs (use only as a generous ceiling when the user asks for a per-run CU cap — reserves balance before allocation, warns at 80%, tries to save checkpoints and stops at 100%, split evenly across shared-GPU jobs; pool floor and 7d member caps are soft limits that only pause new jobs).
- Matching `.env` declares `PY`, `QUEUE_STATE`, `QUEUE_LOGS`, `PYTHONPATH` (isolate `QUEUE_STATE` per list).
- **`Windows` hosts**: execute natively in PowerShell (do not switch to WSL2; override with `LABMON_WIN_SHELL=cmd`), referencing `$env:PY`. **PowerShell 5.1 lacks `&&`/`||`** — split steps with `after=`, wrap in Python, or write `; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }`. Setting `PY=<dir>\python.exe` prepends sibling `Scripts` and `Library\bin` to `Path`.
- **Single-container multi-GPU parallelism (TP / PP / FSDP / DeepSpeed / `device_map="auto"`)**:
  - Set `gpus=2`/`gpus=4` with accurate peak per-GPU `vram=` and total `cpus=`. The worker exports `LABMON_NGPUS` and `LABMON_MASTER_PORT` (respecting existing `MASTER_PORT`) and splits unset BLAS/OMP thread counts across GPUs (`$LABMON_CPUS` stays total).
  - Recommended: `torchrun --nproc_per_node=$LABMON_NGPUS --master_port=$LABMON_MASTER_PORT train.py ...   # gpus=4 vram=30 cpus=16 est_min=120`（`120` 仅为示例，按真实工作量填写，禁照抄池上限）。
  - **Keep UUIDs for single- and multi-GPU runs**: the worker sets `CUDA_VISIBLE_DEVICES` to `GPU-<UUID>` values to prevent mismatch between `FASTEST_FIRST` and physical indices. When splitting into subprocesses, split by comma and pass each full UUID; inside a process inheriting the whole group, logical IDs are `0..N-1`.
  - **Frameworks requiring integer IDs** (e.g., some vLLM 0.8.x paths calling `int()`): inside the same container, verify via `nvidia-smi --query-gpu=index,uuid,pci.bus_id --format=csv` that NVML indices match CUDA `PCI_BUS_ID` order and UUIDs 1-to-1 before running `test -n "$LABMON_GPU_INDICES" && CUDA_DEVICE_ORDER=PCI_BUS_ID CUDA_VISIBLE_DEVICES="$LABMON_GPU_INDICES" python infer.py`. Never substitute if empty (CPU, MPS, MIG, or missing index) or unverified.
  - **Never run `deepspeed --include localhost:0,1`** (overrides UUID `CUDA_VISIBLE_DEVICES` and risks colliding on wrong GPUs); inherit `CUDA_VISIBLE_DEVICES` or use `torchrun`.
  - `/dev/shm < 2 GiB` risks multi-GPU `SIGBUS` — increase `--shm-size` or set `NCCL_SHM_DISABLE=1`.

## Progress lines (required)

Every job must print `PROGRESS k/N` advancing with real steps inside its code (at least every epoch/phase; by step if > 10 min; flushed to stdout/stderr; do not rely on static `[[queues]].progress_re`). Progress counts only after `k > 0`:

- **Never use fake shell wrapper progress** (like `echo "PROGRESS 0/1" && train && echo "PROGRESS 1/1"`): it yields no ETA and still fires `noprogress:`.
- **Framework callbacks**:
  - Plain PyTorch: `print(f"PROGRESS {epoch}/{epochs} loss={loss:.4f}", flush=True)` (1-based `epoch`);
  - Ultralytics: `model.add_callback("on_train_epoch_end", lambda t: print(f"PROGRESS {t.epoch + 1}/{t.epochs}", flush=True))`;
  - PyTorch Lightning: print `PROGRESS {trainer.current_epoch + 1}/{trainer.max_epochs}` in `on_train_epoch_end` (or `on_train_batch_end` for long epochs);
  - HuggingFace `Trainer`: on `state.is_world_process_zero` only, print `PROGRESS {state.global_step}/{state.max_steps}`.
- **Multi-fold / multi-stage**: prefer separate rows chained with `after=`. Inside one job, emit a single monotonic counter across all stages (e.g., `PROGRESS 120/196 [fold=3]`), never resetting to 1.
- **Weight ticks roughly by wall time**: ETAs extrapolate linearly to `N`. Fold lightweight validation/export/packaging into **1–2 steps** instead of 1:1 with heavy training (avoiding tail ETA spikes and `progress_skew:`):
  - Good: 90 training epochs + 90 lightweight exports → `tot = 92` (train `1/92..90/92`, eval `91/92`, export `92/92`).
  - Bad: `tot = 182` (training finishes at `90/182`, then jumps to `182/182` in 2 minutes).

## Long SCM jobs

- **Default to 2–6 hour chunks for runs over 6–8 hours.** Split by epoch/step and chain rows with `after=`, passing checkpoints on the Shared Drive instead of submitting multi-day single jobs. Short chunks interleave with fair-share scheduling, avoid urgent-renewal cutoffs, and resume cleanly after faults or container resets.
- Check remaining lease with `labmon host list --project <id>` before submitting. Set `est_min` to actual run time including checkpointing and teardown (queue wait is separate). Default lease is 7 days with urgent renewal 30 min early (max 167h 30m per lease); verify the host's actual policy and cutoff.
- Only for truly indivisible long single-step jobs, check the remaining lease first and write required state to a sibling temp file on the Shared Drive before atomically replacing the checkpoint, keeping the previous valid checkpoint. Test restoring step, weights, and optimizer from a clean run on a small sample. Graceful stop does not substitute for a verified resumable checkpoint because local caches are wiped.

## Estimates: set by the session

- 任务行只认 `est_min=`（尾注 `#` 内），填正数分钟，可用小数；`est=`、`120m`、`2h`、`0` 等写法均无效。按独占单卡的完整运行分钟数估算，包括加载、训练、评测、检查点和收尾，不含排队时间。worker 会参考历史调整预计时长；缺少 `est_min` 时不回填。
- **保守估时方法**：先查同项目、相近模型和工作量的成功实测。新模型、大数据集或多步流程没有可靠依据时，先排队试跑代表性样本，按总步数和实测速率推算，留足余量。无法可靠估算时保守估高，禁止按短时池上限倒填或卡线申报。
- `vram=` 按单卡峰值如实填写。收到 `vram_high:` 后先核对后续阶段和同族历史，再下调未开跑同类变体的申报。联合清单还用它作为每卡准入下限，保留必要余量。
- `ram=` 按实际需求填写，收到 `ram_high:` 后及时调低待跑行的申报。换用更大的模型时，显存需求和耗时仍在原量级才沿用原 `tag`，并按实际需求调高估值。OOM 后 worker 会调高该类任务的估值，排除代码问题后运行 `labmon queue retry`。
- `cpus=`: follow `labmon worker status <host>` quota (not host `nproc`). Declare `cpus=` up front for multithreaded/DataLoader runs and read `$LABMON_CPUS` to prevent throttling. Prefer `$LABMON_ACCEL` (`cuda|mps|cpu`) for device selection. CPU-only jobs are capped and lowered in priority; never set `cpus=0`.

### 共有池单格时长

`max_job_min` 限单格准入。直投也查，单池代领按来源池，联合清单按执行池。不限时池跳过试跑、限长、超时记账和移池排除。管理员项目豁免。

不要压低 `est_min`、改名或跨项目挤进短时池。系统按归属人核对脚本，声明、同族（`base_name` 去掉末尾种子或重复编号）、同标签和脚本各组最近 5 次有效时长取最大值，超过就改道。声明只能收紧准入。成功按等效独跑分钟计，旧记录缺积分用实跑分钟。先在长时池用相同参数跑出实证最快。

看 `labmon queue ls` 的等待原因。超时或维护重排会收紧试跑，同族、同脚本删行重提仍受限。一类时每人跨项目只试跑一条，两类或仍有超时任务时暂停未知试跑（`job_canary_wait`）。已验证的短任务照常跑。联合清单有合规长池就等它接手，无需重提。

超时全部结束后，首次 6 小时恢复，近 48 小时内重复违规依次等 12、24、48 小时，最长 48 小时。也可在无上限长时池按真实参数跑通一次，等效不超限就能验证同类。长短池每次成功且等效满 2 分钟、不超限可抵一笔。`sleep 1`、`echo ok` 和超时期间的成功不抵扣。持续如实刷新 `PROGRESS k/N`。缺报、前快后停都按等效时长记超限，满限不强杀。只有起步期稳定外推严重超限且有合规长池才自动移池，无需重提。

同一 `tag` 共享显存与时长准入历史，只给显存需求和耗时都同量级的任务共用。禁止给同一长任务低报 `est_min`、照抄池上限、改名、换 `tag`、假拆段或重置真实历史绕限。若未开跑任务的真实 `est_min` 未超限，仅因与其他长任务混用粗粒度 `tag` 被其历史拦住，应按真实量级细分未开跑任务的 `tag`。同族历史仍计入准入。

- **真可恢复短段 vs 假拆段**：按 epoch/step 真正拆成可独立完成、保存可恢复状态并退出的短段（各段单独排队、如实估时、用 `after=` 串联）合规；仅改名/拆清单、名义拆段但单次仍跑完长任务、或对每段虚报耗时均禁止。
- **多池自动接单与阻塞/拒绝区分**：
  - 联合清单按执行池逐行判断。某池显示 `job_too_long` 或 `job_time_unknown` 时，先查 `labmon worker fit domain <dir> <list> --list --project P`。其他允许池同时满足硬件与时长时，原行标本池跳过并由合规池自动认领（忙时等待资源即可），不要重投、复制清单或调低估时。
  - 全部允许池均不合规时，已入队任务会标全局阻塞并触发 `job_limit:<清单>` 告警；需核对真实工作量、历史和允许池，缺依据则补真实 `est_min=`，确实超限则真拆短或改投能承接的授权池（不可拆且无合规池时联系管理员）。
  - 提交时若返回 `409` 整批未提交，说明新行未入队（写前已在共享盘锁内核对实测历史，含退役主机记录）；修正后重新提交，不能干等。
- `job_time_unknown`：缺少 `est_min=` 且无上述历史。补填真实 `est_min=`，或改投不限时长的授权池。
- `job_too_long`：先核对是否有其他合规允许池自动承接；全部不合规时真拆短任务或改投能承接的其他授权池。确属不可拆分的长单步且无其他能承接的授权池时，联系管理员。

## Placement and concurrency

- **Heterogeneous routing**: with personal machines, standalone hosts, GPU Pools, and Colab pools available, route by workload per [SKILL.md](SKILL.md#heterogeneous-compute-routing) (CPU-only and small GPU/MPS jobs during pool congestion go to personal/idle standalone hosts; large-VRAM/multi-GPU/heavy Shared Drive runs go to pools), chaining cross-host steps with `after=`.
- **Append to long-lived lists**: keep adding rows to the matching resource-class list using prefixes like `main_` and `abl_`. Remove obsolete lists with `labmon worker rm`.
- **用 `par` 控并发上限**：`par` 只是并发配额上限而非硬塞路数，防爆由显存账本与 GPU 利用率门控（`UTIL_FULL`）兜底。独立、无串行依赖的批次不要保守按“1 卡 1 路”设小，应按总卡数 × 单卡显存可容路数给足宽裕上限（多卡小显存池可设 `8–16` 交由 worker 动态收敛），仅在确需串行或限流时才设小值。新批次先跑 `labmon worker fit <compute> <dir> <list> --list --project <id>`，用 `labmon queue par` 调大而不拆清单；扩成多池或同盘加借用机时同步放大 `par`（不另建借用机清单），并按 `par:` 提示调整。
- **Check bottlenecks**: if GPUs stay underutilized with pegged cores, raise `cpus=`; if throttled, reduce code threads/workers.

## Dependencies, gangs, and placeholders

- **Dependencies**: trailing `after=upstream` (on success) or `afterany=upstream` (on exit); cross-list/cross-project uses `project/job`. All worker hosts (including standalone SSH/Agent and Colab workers) support cross-host dependencies via the dashboard; push-mode ephemeral instances can serve as upstreams. `par=1` stays strict FIFO; `par > 1` skips all unsatisfied dependency rows (including normal waits and unrecoverable dead deps, leaving a `dep:` alert for dead deps) to fill slots in list order without starting skipped rows early, and restores their original priority once met (holds, missing local files, gang waits, and resource waits still keep slots; acyclic reverse order no longer triggers a window deadlock). Never create explicit cycles, `par=1` order cycles, gang window conflicts, or sleep-poll inside GPU commands.
- **Gangs (multi-host DDP)**: add `gang=group:count` to each Shared Drive host's list and register with `--stop term` (unsupported on Local disk hosts and GPU Pools). If one member fails, the whole gang marks `.failed`; fix and run `queue retry`.
- **Placeholders**: insert a row whose word matches `hold`/`pause` (with `est_min=`) to wait for humans or external data; exit cleanly once ready instead of killing.
- **Slot requests**: external supervisors launching short jobs dynamically can use `labmon_worker.py slot` ([docs/worker.md](../../docs/worker.md#单元申请)).

## Advanced and appendix

Fallback operations only:

- **In-list reordering / legacy single-host migration (`labmon queue move`)**:
  ```bash
  labmon queue move --project <id> --from <pool|host>:<list> --to <pool|host>:<list> --job <job> [--before <target>]
  ```
  Using the same list for `--from` and `--to` reorders atomically under one lock (omitting `--before` moves to tail), checking cycles (`par=1` order and gang window conflicts).
- **Manual registration of an existing list (`labmon worker add`)**:
  ```bash
  labmon worker add <pool[:<id>]|domain|host> <dir> <list> --project <id> [--stop term] [--par N]
  ```
  Use only to re-register an existing list or change `--stop`. **labmon never reads `PAR` from `.env`** (concurrency lives strictly in `# labmon: par=N`). Non-shared lists belong to one host at a time; calling `worker add` on another host moves the list.
