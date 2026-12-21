---
name: lab-experiments
description: Unified workflow for running formal research experiments on labmon-managed compute (shared-drive lab hosts, GPU Pools, standalone SSH or outbound agent hosts, personal machines, and Colab ephemeral instances). Covers onboarding projects, auditing existing projects, writing queue lists, pausing and reordering, watching alerts with labmon wait, waiting for completion, and fetching results. Read this before launching, resuming, pausing, or stopping long training, evaluation, or batch jobs, inspecting hosts, GPUs, queues, or disk usage, estimating finish times, or handling labmon alerts. Short local commands (unit tests, lint, quick checks) can run directly.
---

> **Always reply in the language the user is using in the conversation. Follow any explicit language preference from the user.**

# Unified Lab Compute Experiment Guide

The CLI tool is `labmon` (configured via `~/.config/labmon/client.toml`). A project's own `AGENTS.md` takes precedence over this guide.

Keep the workflow **fast**: do not add snapshot hashing or step-by-step confirmations; enforce only the rules that prevent real failures. Details live alongside this file: queue lists and directories in [lists.md](lists.md), alert handling in [alerts.md](alerts.md), client-specific `labmon wait` usage in [sessions.md](sessions.md), and Colab-only differences in [colab.md](colab.md).

> **Keep the two kinds of keepalive distinct:**
> - **GPU idle keepalive**: CUDA idle placeholder run by the worker and `ka.sh` on cluster platforms to prevent idle reclamation. Experiment sessions must never touch it.
> - **Session/connection keepalive**: handled automatically by the pool owner's local `labmon colab host` daemon for managed Colab pools. Only still-running legacy instances need a local background `labmon colab keepalive` sending short exec pings to prevent kernel idle timeouts.

## Non-negotiable rules

- **Queue all formal experiments through labmon**: long training, evaluation, and batch runs must go through `labmon queue` (including managed Colab pools `colab:<owner>`) and be watched with `labmon wait` — this also applies to personal machines and non-SSH fixed hosts. Only seconds-long commands (unit tests, lint, quick checks) may run directly. Do not silently work around errors; if a tool defect forces a workaround, report it in the same turn via `labmon report` (see [Reporting labmon issues and suggestions](#reporting-labmon-issues-and-suggestions)).
- **Do not bypass CPU accounting**: never put `cpus=0` on CPU-heavy jobs (reserve it for near-idle watch or wait scripts). Limit thread and worker counts using `$LABMON_CPUS`.
- **Do not SSH-kill jobs or touch GPU idle keepalive**: stop running jobs only with `labmon queue kill`. Never run `ka.sh start/stop` or kill **GPU idle keepalive** processes.
- **Do not hand-edit queue files**: creating lists and `.env`, adjusting `par`, adding/removing rows, retrying failures, and `--force` handling of frozen claims on shared lists must all go through `labmon queue new / par / add / rm / retry` ([lists.md](lists.md#commands)). Never edit `.txt`/`.env` or delete `.failed` by hand.
- **Do not bypass estimates or alerts**: when blocked by OOM, stale peak history, or alerts, do not rename jobs, change tags, or split lists. Follow [alerts.md](alerts.md) (after shrinking a job, set a watermark with `labmon worker reset-hist`).
- **Emit real progress lines**: every job must print `PROGRESS k/N` advancing with actual steps (`k > 0` counts as real progress). Never wrap runs in fake shell `0/1` or `1/1` progress ([lists.md](lists.md#progress-lines-required)).
- **One `labmon wait` session per project**: never pipe its output (such as `2>&1 | grep`). See [sessions.md](sessions.md) for how to run it and handle exit codes.
- **Use isolated environment directories on every host**: on shared-drive hosts, standalone local-disk hosts, and personal machines, never run `pip install` into system Python or `conda base` or modify system environments. Check `envs/` listed by `labmon project init` first for shared environments; if missing, reserve it atomically with `mkdir envs/<name>` and create it directly at the final path. Only run `rm -rf envs/<name>` if this session created the placeholder directory and creation then failed. Put project-specific incremental dependencies in a project `.venv` or isolated conda/venv directory, and set `PY=` explicitly in the queue `.env`.
- **Respect directory isolation and safe shared-drive writes**: keep queues and outputs under `projects/<project>/` (never pass a personal root to `--root`). Use `$LABMON_PROJ` and `$LABMON_PUBLIC` in scripts, and never hard-depend on another member's personal directory. Existing subdirectories under public `envs/`, `datasets/`, and `weights/` are shared read-only — never overwrite an existing directory. Do not download public datasets or open-source pretrained base weights into a personal project by default; first query `labmon disk public --domain bay --category datasets --json` (omit `--domain` to list all domains, paginate via `--offset` using `remaining_count`) and reference the returned `$LABMON_PUBLIC/...` paths. Shared-drive collaboration creates new paths without overwriting. Resources marked pending cleanup remain readable; prefer replacements for new jobs. If a summary is missing an entry, check the public directory listed by `labmon project init`; if genuinely absent, follow [Where files go](lists.md#where-files-go) using `.tmp`, `mv -Tn`, and `test ! -e` to rename atomically without nesting. For run-then-evaluate intermediate weights, probes, mappers, or ablation checkpoints that are only kept for JSON/chart metrics (single run > 5–10 GiB or batch sweep > 30 GiB total), write them to local `$LABMON_SCRATCH`, evaluate inside the same job, copy back only metrics and a few representative weights to the Shared Drive, and clean up intermediates. Before starting a batch sweep, verify estimated total disk output is ≤ 15% of free Shared Drive space. Delete archives right after extracting and verifying. Never scan a Shared Drive or Google Drive with `du`/`find`; check usage with `labmon disk`.
- **Use one persistent SSH connection per host**: when checking directories, creating paths, or syncing code across multiple steps, pass `-o ControlMaster=auto -o ControlPersist=10m -o ControlPath=~/.ssh/ssh-%C` to every `ssh` / `scp` call. Pack multiple files into a single tar archive — never upload file by file, burst bare connections, or poll over SSH. On connection timeout, stop immediately without retry loops so you do not extend source-IP throttling. See [SSH port timeout](alerts.md#ssh-port-timeout).
- **Split long training into 2–6 hour chunks chained with `after=` rather than multi-day single jobs.** SCM servers reboot/renew every 7 days by default, and expiring hosts may stop jobs early. For runs over 6–8 hours, split by epoch/step with Shared Drive checkpoints so fair-share scheduling stays responsive, urgent renewals do not cut runs short, and faults or container resets resume cleanly. If a single step truly cannot be split, verify the remaining lease and a tested Shared Drive checkpoint first ([lists.md](lists.md#long-scm-jobs)).
- **Platform actions, leases, borrowing, weights, and priority belong to the user**: sessions never operate the cloud platform, borrow hosts on their own, or edit `[sched]`. A server reboot resets the container; hosts with `worker = "auto"` are restarted by the dashboard, otherwise run `labmon worker start <host>`.
- **Push notifications for user-required actions**: whenever you ask the user to act personally (sign-in, initial questions, fallback confirmation, Google Drive OAuth, etc.), also send `labmon notify send`. Exempt only during initial onboarding before `monitor.toml` is created and registered; once registered, notify as needed.

## First-time setup and project onboarding

**One paper or research topic = one project (`id`).** Reuse the same project (for example `paper-foo`) for main runs, ablations, reproductions, and sweeps; do not create separate projects like `exp1` or `abl-lr`.

First check `command -v labmon` (Windows PowerShell: `Get-Command labmon`) and `labmon host list` (exit 2 means unconfigured, exit 3 means not signed in). If the CLI is missing, ask the user to run the install script from the dashboard under **My account → Account & setup** (Python ≥ 3.11). If unreachable, check `client.toml` and certificates; if signed out, ask the user to run `labmon login`.

**Check existing projects first.** Look on the dashboard for a project covering the same topic; if unsure, ask the user. If one exists, add jobs with `--project <existing-id>` and skip registration below. Do not duplicate projects or copy `monitor.toml` across experiments.

**Step 0: Ask once up front.** Run `labmon host list` first. Managed Colab pools skip `project init` and SSH onboarding — follow [colab.md](colab.md). For fixed hosts and GPU Pools, run `labmon project init <compute>` to inspect your project root and public resources. Confirm all items in **one message** (if the client provides a clickable choice tool — such as Antigravity `ask_question`, Claude Code `AskUserQuestion`, or Codex `request_user_input` — call it directly with the recommended option first instead of sending a long text list; fall back to brief numbered text only in plain-terminal CLIs such as plain-terminal Gemini CLI):
1. Dashboard title and `id` (recommended: topic title and short lowercase `id`);
2. Target compute (from `labmon host list`; borrowing is always the user's call);
3. Deadlines and milestones (convert to Beijing time = AoE + 20h);
4. Local fetch path (recommended: a dated subdirectory inside the project);
5. Scheduling weight (recommended: `1`) and shared environment (prefer existing `envs/`).
*Choose VRAM, RAM, runtime estimates, dependencies, progress lines, `cpus`, and `tag` yourself — do not ask the user.*

**Onboarding steps:**
1. Run `labmon project init <host|pool[:<id>]> <topic>` and upload code to the returned project directory (never construct paths from a host's `data_root`). When uploading only, use one SSH command to create the directory and extract (replacing `<project-dir>` with the returned path):
   `tar -czf - src | ssh gpu01 'mkdir -p "<project-dir>" && tar -xzf - -C "<project-dir>"'`.
   All worker jobs reference `$LABMON_PUBLIC/{datasets,weights,envs}`. Confirm the root is non-empty before joining subpaths.
2. Create `monitor.toml` at the project root (see `examples/monitor.toml`; minimal regular-user template below — omit `out_dir`, `[[hosts]]`, and `[[queues]]`; lanes are registered automatically by `queue new`):
   ```toml
   id = "demo-paper"
   title = "Demo paper topic"
   [[markers]]
   label = "Milestone"
   date = "2026-12-20 20:00"   # Beijing time
   ```
3. Validate with `labmon check -c monitor.toml`, then register with `labmon project push -c monitor.toml`. The dashboard copy is authoritative; `labmon wait` syncs bidirectionally (on conflict, merge after `labmon project pull`).
4. Create the first queue and run a 10-second `gpus=0` smoke test (`--root` may be omitted when only one canonical `project init` directory exists):
   ```bash
   labmon queue new <pool[:<id>]|host> jobs.txt --root <project-dir> --project <id>
   labmon queue add <pool[:<id>]|host> jobs.txt --project <id> --line 'smoke | python3 -c "import time; print(\"PROGRESS 1/2\", flush=True); time.sleep(2); print(\"PROGRESS 2/2\", flush=True)"  # gpus=0 est_min=1'
   ```

**Organizing multiple experiment groups in one project.** Keep remote lists and outputs under `projects/<topic>/`. Prefix job names with `main_`, `abl_`, etc. — `auto_groups` is enabled by default and groups them into plan items automatically, or keep multiple long-lived lists per resource class.

**Cleaning up overly fine-grained projects.** Wait for running jobs to finish, clear queued jobs, then run `labmon project archive <id>`. To remove the dashboard record entirely, ask an admin to permanently delete it under Archived.

**Auditing an already-onboarded project**: remove leftover `[[queues]]`, obsolete checks, legacy **GPU idle keepalive** blocks, returned `[[hosts]]`, old direct-run polling docs, and stale `.venv` paths pointing to container-local disk. Verify recomputable caches use `$LABMON_CACHE`, open-source base weights use `$LABMON_PUBLIC/weights/`, deadlines are in Beijing time, jobs print real `PROGRESS k/N`, and `labmon check` passes.

## Unified experiment workflow

Every compute target shares one workflow; only when `labmon host list` shows specific tags in the Tag column do you add the extra step from the table below:

1. **Inspect available compute**: run `labmon host list [--project <id>]` (alias `labmon hosts`, 4 columns `Compute | Status | GPUs | Tags`, with a summary of available Colab pools at the bottom; use `labmon colab pools [--json]` to inspect all Colab pools). A project's configured compute scope is a hard constraint; rerun after `page:compute:`. On persistent SCM hosts, “Lease until” is a periodic renewal timestamp (container resets, Shared Drive stays, local disk wipes — not permanent reclaim); recover local dependencies with `needs=` and keep checkpoints on the Shared Drive.
2. **Write queue lists and scripts** ([lists.md](lists.md)):
   - Check `project_root` and `public_root` from `labmon host list --json`. Access your project via read-only `$LABMON_PROJ` and shared assets via `$LABMON_PUBLIC`. Inspect `$LABMON_SHARED` and mounts only when sharing across hosts. Standalone hosts and managed Colab pools leave `$LABMON_SHARED` empty by default; manual agents use only a verified `--drive-root`. Do not hardcode absolute paths.
   - **Shared-list local-disk guard**: when submitting to `pool[:<id>]` or `domain`, any dependency on local disk or `$LABMON_CACHE` must declare `needs=<local><primary-copy>` or start with `[ -f path ] || rebuild`. Bind jobs that depend strictly on one host's unique local files to a single-host list.
   - **Prevent Shared Drive thrashing and overflow**: check `$LABMON_PUBLIC/weights/` first for open-source pretrained base weights (if missing, add per [Where files go](lists.md#where-files-go); never store base weights in `$LABMON_CACHE` via `HF_HOME` or `TORCH_HOME`). Reuse public `datasets/` when available. Put high-frequency random I/O, data warmups, and large run-then-evaluate intermediate checkpoints (> 5–10 GiB per run or > 30 GiB per sweep) on local disk (`$LABMON_SCRATCH`/`$LABMON_CACHE` + `needs=`), confirm sweep output is ≤ 15% of free Shared Drive space, and keep only final metrics and a few representative weights on the Shared Drive. Act immediately on `disk:`/`disk_person:`/`bigwrite:` alerts ([alerts.md](alerts.md)); never ignore them and fill the disk.
   - **Concurrency and dependencies**: a multi-GPU job (`gpus=N`) runs on one physical host only. Route multi-host Shared Drive work to `pool[:<id>]` or `domain`; to scale up, run `labmon worker fit … --list` and then `labmon queue par` (do not split lists). Express ordering with `after=`/`afterany=` (all worker hosts support cross-host dependencies; push-mode ephemeral instances can act as upstreams) and multi-host DDP with `gang=group:count`. Do not split a training-then-CPU-summary line just to free VRAM.
3. **Create queues and launch**: after tar-syncing code, manage everything via `labmon queue new / add / rm / par / retry` ([lists.md](lists.md#commands); `queue move` and `worker add` are in [lists.md](lists.md#advanced-and-appendix)).
4. **Watch with `labmon wait` and handle alerts**: start `labmon wait -c monitor.toml [--job <name>]` in the background per [sessions.md](sessions.md). On exit 1, **re-attach `wait` first, then close out every alert in [alerts.md](alerts.md) during the same turn**. Exit 0/4 finishes; on exit 5 run `labmon update` (source installs exit 3 — pull in the git repo instead).
5. **Check status, stop, and wrap up**:
   - Check combined status and simulated ETAs with `labmon status [project]` (do not extrapolate from `est_min` by hand). Also use `labmon worker status`, `labmon disk [--me]`, `labmon worker clean`, and `labmon records`.
   - Yield temporarily with `labmon pause/resume`, stop one job with `labmon queue kill`, and clear stale peaks with `labmon worker reset-hist`.
   - When done, tar-fetch outputs into an agreed new local directory without overwriting existing results. Remove stale single-host list registrations of offline Shared Drive hosts via `labmon worker rm` through a peer sharing the same drive.

## Heterogeneous compute routing

When you have personal machines, standalone hosts, GPU Pools, and Colab pools at the same time, check `labmon host list` and `labmon status` before submitting and route by workload instead of piling everything onto one pool:

- **CPU-only jobs (cleaning, preprocessing, plots, stats, light scripts)**: route to a **personal machine** or idle CPU host first so you do not consume CPU quota on GPU hosts or pools.
- **Small/medium GPU or MPS jobs (memory checks, single-GPU small ablations, quick verification)**: when GPU Pools are congested, route to a **personal GPU / Mac MPS machine** or idle standalone GPU host. Before submitting to a `Local disk` host (`$LABMON_SHARED=""`), verify local public assets, code, and small data are ready.
- **Large-VRAM, multi-GPU, or heavy Shared Drive training**: submit to a **GPU Pool** (or high-spec Shared Drive host), chaining local pre/post-processing with cross-host `after=` ([lists.md](lists.md#dependencies-gangs-and-placeholders)).

## Extra steps by host tag

Check the Tags column of `labmon host list`; if no special tag applies, follow the unified workflow above:

| Tag in `labmon host list` | Extra step / difference |
|---|---|
| (none) | Default persistent Shared Drive lab host; **GPU idle keepalive** is managed by the worker — do not touch it. |
| `Pool · <name>` (exclusive / open) | Register and operate via `pool[:<id>]` (exclusive pools disallow direct single-host submission). `par=N` covers the whole pool; `--gpus` and `gang=` are disallowed. Sync code via the entry SSH host. |
| `From <who>` / `Borrowed` | Borrowing/returning is controlled on the dashboard. When on the same Shared Drive with no special hardware or multi-GPU needs, **submit to `pool[:<id>]` and raise `par` instead of adding a direct borrowed-host list** (the borrowed host claims jobs automatically and returns cleanly). Use a direct list only for different storage, unique hardware, or `gang=`/`--gpus`. The worker handles the owner's **GPU idle keepalive**. |
| `Personal` / `Personal · Shared` | Available to the owner and invited members; owner has non-preemptive priority. Optional `--cpu-quota`/`--mem-quota`/`--vram-quota` prevent desktop lag. Running in place on a private local machine requires `--allow-outside-root`. |
| `Timed return` / `External · Timed` / `External` | Always set `est_min=` for deadline admission. Pull and verify artifacts early before expiry. Renew with `labmon host edit --until`; before returning, run `worker rm` then `host return`. |
| `Metered` | Billed hourly / by CU with a 24h cap; **submit new jobs to a managed Colab pool `colab:<owner>`**. When the user says "run on Colab", silently run `labmon colab pools --json` (`labmon colab pools` for humans) to inspect `drive_sync_ready`, `my_drive`, allowed `effective_targets`, specs/rates (`accel_specs`), pending invites, and your shared folder (if an invite is pending, remind the user to confirm their Google email and accept at `#/colab`; `my_drive.folder_id` is discovered automatically — never copy folder IDs by hand). Single pool: submit directly and report status. Multiple pools: match any clue uniquely, or reuse this project's existing pool from `labmon queue ls` while noting switching is possible. First time with multiple pools: list statuses once and recommend the best online, funded, low-queue pool for confirmation ([colab.md](colab.md#10-multi-pool-discovery-and-transparent-routing)). Member workflow: run `labmon colab drive-login` once locally (pure Python Drive-only OAuth, auto-fetches the team desktop client, zero external sync dependencies) → `labmon colab drive push` (lightweight code/config only; download datasets/base weights onto Drive via a lightweight CPU/low-cost job inside the Colab VM; isolate incremental deps with `python3 -m venv --system-site-packages .venv` reusing `PIP_CACHE_DIR=/tmp/labmon/pip-cache` without altering global Python) → `labmon queue new/add colab:<owner> jobs.txt --project <id>` (write "prefer L4, fall back to A100" as `# gpu=L4,A100`, whole-queue default via `queue new --gpu L4,A100`, VRAM floor via `# vram=20`; also supports `high_mem=`, `timeout_min=`, `max_cu=`, `drive=<subdir>`, `drive=none`, `pull=none`; `queue kill` keeps the warm instance by default, add `--release` to stop and release) → `labmon wait` (waits for output and full log delivery and prints `fetch_command`) → `labmon colab drive fetch` (browse with `labmon colab drive ls`). Members do not install `google-colab-cli` or run a Provider; pool owners run `labmon colab drive-login` + `labmon colab drive-setup` to enable both folder sharing and 3-stage VM auto-sync (never send wide Colab tokens to remote VMs). Stop legacy instances with `labmon colab stop` only after confirming outputs are delivered ([colab.md](colab.md)). |
| `Local disk` | Standalone work disk, `$LABMON_SHARED=""`. Run `project init` first (use native ext4 on WSL2). Supports cross-host `after=`/`afterany=`, not `gang=`, `domain`, GPU Pools, or cross-disk registration moves. On `disk_low:`, run `worker clean` first. |
| `Temp disk` | Local disk is wiped on release. With Colab auto-sync ready, the Provider watches `.sync_token` to incrementally upload checkpoints (long jobs > 30m should write stable even-generation checkpoints every 25m) and uploads outputs plus full logs on completion. Normal uploads do not trigger rescue; during timed rescue after a sync failure, do not delete directories or resubmit ([colab.md](colab.md)). |
| `Agent link` | Client connects outbound to the dashboard (no inbound SSH port needed). View logs with `labmon queue log`, rotate tokens with `labmon host token --rotate`, and transfer files through the existing sync path. |
| `Push link` | Fallback push-monitoring mode (Notebook `track()` / `attach` / `relay`), no worker. New Colab jobs use managed pool `colab:<owner>` (`labmon queue` + pool owner's `labmon colab host`). Handle legacy instances per [colab.md](colab.md). |
| `Windows` | Run natively in PowerShell via `labmon queue` (do not switch to WSL2). In Python `subprocess`, call `shutil.which("labmon")` first. Avoid `&&` in PowerShell 5.1 ([lists.md](lists.md#queue-lines)). |
| `Mac MPS` / `macOS` | Reserves 2 cores for the desktop by default; Apple Silicon is exclusive per job and exports `LABMON_ACCEL=mps`. Use `git worktree add --detach` or `cp -cR` for isolated copies. |
| `TPU` / `CPU only` | `CPU only` runs `gpus=0` only; `TPU` selects its device per framework. Both obey `$LABMON_CPUS`. |

*Add external hosts with `labmon host add <id> --ssh user@host` (zero private-key upload; authorizes the dashboard public key only) or `--transport agent`. For personal machines not kept on 24/7, add `--quiet-offline` to mute offline/recovery push alerts (toggle later with `labmon host edit <id> --quiet-offline|--no-quiet-offline`). Never read or upload a user's private key.*

## Notifying the user

Send a short notification **only when the user must act or decide personally before work can proceed** (sign-in, CAPTCHA, authorization, fallback approval, adding compute, borrowing, renewal, deleting large files, or fully blocked critical path). Exempt during initial onboarding before `monitor.toml` is created and registered:
```bash
labmon notify send "One-line blocker summary and what the user needs to do" [--project <id>] [--title "Short title"]
```
Do not send routine progress, transient errors, or alerts already covered by `labmon wait`. On block or rate limit, do not retry in a loop or rename the project to bypass it.

## Reporting labmon issues and suggestions

Report scheduler, ETA, alert, or CLI bugs (`--kind bug`) and friction or doc gaps (`--kind friction` / `--kind idea`) **as soon as you encounter them, without asking first** — especially after working around an issue manually:
```bash
labmon report "One-line symptom or suggestion" --kind bug --host "<host-id>" --at "11-13 14:30" --evidence "Actual vs expected, impact, sanitized log snippet"
```
Sanitize all submissions (no passwords or tokens), mark hypotheses as hypotheses, and do not edit the labmon repo.

## Archiving a project

When a project wraps up, run `labmon project archive <id>` (removes registration and overrides, stops collection, preserves data). Restore later with `labmon project restore <id>`.

---

## 中文速查

- [红线（Non-negotiable rules）](#non-negotiable-rules)
- [首次接入与老项目体检](#first-time-setup-and-project-onboarding)
- [统一实验流程](#unified-experiment-workflow)
- [多算力异构选机与分流](#heterogeneous-compute-routing)
- [主机标签对照表](#extra-steps-by-host-tag)
- [主动通知用户](#notifying-the-user)
- [主动提报问题](#reporting-labmon-issues-and-suggestions)
- [结束与归档项目](#archiving-a-project)
- 附件：[清单与目录 lists.md](lists.md) · [告警处置 alerts.md](alerts.md) · [挂 wait sessions.md](sessions.md) · [Colab 细则 colab.md](colab.md)
