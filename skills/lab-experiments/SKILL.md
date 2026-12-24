---
name: lab-experiments
description: Unified workflow for running formal research experiments on labmon-managed compute (shared-drive lab hosts, GPU Pools, standalone SSH or outbound agent hosts, personal machines, and Colab ephemeral instances). Covers onboarding projects, auditing existing projects, writing queue lists, pausing and reordering, watching alerts with labmon wait, waiting for completion, and fetching results. Read this before launching, resuming, pausing, or stopping long training, evaluation, or batch jobs, inspecting hosts, GPUs, queues, or disk usage, estimating finish times, or handling labmon alerts. Short local commands (unit tests, lint, quick checks) can run directly.
---

> **Always reply in the language the user is using in the conversation. Follow any explicit language preference from the user.**

# Unified Lab Compute Experiment Guide

The CLI tool is `labmon` (configured via `~/.config/labmon/client.toml`). A project's own `AGENTS.md` takes precedence over this guide.

Skip snapshot hashing and step-by-step confirmations.

- **GPU idle keepalive** prevents cluster reclamation. Never touch it, kill it or run `ka.sh start/stop`.
- **Session/connection keepalive** is automatic via the owner's local `labmon colab host`. Only running legacy instances need local background `labmon colab keepalive` exec pings.

## Non-negotiable rules

- Queue all formal training, evaluation and batches via `labmon queue` and watch with `labmon wait`, including personal, non-SSH and Colab compute. Only seconds-long checks may run directly. Never bypass errors silently. If a tool defect forces a workaround, report it in the same turn [here](#reporting-labmon-issues-and-suggestions).
- Respect `$LABMON_CPUS` for threads and workers. Reserve `cpus=0` for near-idle watchers.
- Stop jobs only via `labmon queue kill`, never SSH. Manage lists, `.env` and frozen shared claims (`--force`) via [queue commands](lists.md#commands). Never edit `.txt`/`.env` or delete `.failed` manually.
- Never rename jobs, change tags or split lists to evade estimates, OOM, stale peaks or alerts. Follow [alerts.md](alerts.md). After slimming jobs run `labmon worker reset-hist`; add `--dur` only for stale durations.
- Every job prints [real progress](lists.md#progress-lines-required) (`PROGRESS k/N`, advancing k > 0). No fake shell 0/1 or 1/1.
- One `labmon wait` per project. Never pipe it. Follow [sessions.md](sessions.md).
- **Isolate environments and paths** on all hosts. Never modify system Python or conda base. Set `PY=` to an isolated environment. Keep queues and outputs under `projects/<project>/`, never a personal `--root`. Use `$LABMON_PROJ` and `$LABMON_PUBLIC`, never hardcoded paths or another member's directory.
- **Read [Where files go](lists.md#where-files-go) before writing.** Existing subdirectories in public `envs/`, `datasets/`, `weights/` are shared read-only. Reuse public datasets and open-source pretrained base weights. Create atomically; never overwrite an existing directory. Keep heavy I/O and large intermediates on local `$LABMON_SCRATCH`. Limit sweeps to 15% of free Shared Drive space. Never scan Shared Drive or Google Drive with `du`/`find`; use `labmon disk`. Act immediately on `disk:`, `disk_person:`, `bigwrite:`.
- Reuse SSH per host: pass `-o ControlMaster=auto -o ControlPersist=10m -o ControlPath=~/.ssh/ssh-%C` to every `ssh`/`scp`. Tar files together. No per-file uploads, bursts or polling. [Timeout](alerts.md#ssh-port-timeout): stop immediately without retrying.
- [SCM runs over 6–8h](lists.md#long-scm-jobs): chain 2–6h chunks with `after=` and Shared Drive checkpoints. For indivisible steps first verify remaining lease and tested checkpoint.
- Leave platform operations, leases, borrowing, weights and priority to users. Never edit `[sched]`. After reboot the dashboard restarts `worker = "auto"`; otherwise run `labmon worker start <host>`.

## First-time setup and project onboarding
For installation, sign-in, registration, smoke tests, cleanup or an existing project audit, read [onboarding.md](onboarding.md).
Reuse one project per topic across runs, ablations and sweeps. Check for it first; never duplicate it or copy `monitor.toml`.

## Unified experiment workflow

1. Run `labmon host list [--project <id>]` (alias `labmon hosts`). Respect project scope, recheck after `page:compute:` and apply tags below. SCM “Lease until” means periodic renewal (default 7 days). Container and local disk reset; Shared Drive persists. Restore with `needs=`.
2. Read [lists.md](lists.md) before writing scripts. Check roots and `$LABMON_SHARED`. Shared lists require `needs=` or rebuild guards for local dependencies. Pin unique files to one host.
   - `gpus=N` stays on one host. For multiple Shared Drive hosts use `pool[:<id>]` or `domain`. Scale via `labmon worker fit … --list` then `labmon queue par` without splitting lists. Keep CPU summaries with training.
   - Order across workers via `after=`/`afterany=` (push instances may be upstream); use `gang=group:count` for multi-host DDP.
3. Tar-sync code, then `labmon queue new / add / rm / par / retry`. See [queue move and worker add](lists.md#advanced-and-appendix).
4. Background `labmon wait -c monitor.toml [--job <name>]`. Exit 1: **reattach first, resolve every [alert](alerts.md) this turn**. 0/4 finishes; 5: `labmon update` (source install exits 3: git pull).
5. Use `labmon status [project]` for simulated ETA, never extrapolate `est_min`. Inspect with `labmon worker status`, `labmon disk [--me]` and `labmon records [--full]`. Yield with `labmon pause/resume`. Clean via `labmon worker clean`.
6. Tar-fetch to an agreed new directory without overwriting. Remove stale single-host registrations on offline Shared Drive hosts via `labmon worker rm` on a same-drive peer.

## Heterogeneous compute routing

Check `labmon host list` and `labmon status` before submission:
- CPU work: personal machine or idle CPU host first.
- Small/medium GPU checks and ablations when pools are busy: personal GPU/MPS or idle standalone GPU. Verify local assets, code and data first.
- Large VRAM, multi-GPU or Shared Drive training: GPU Pool or high-spec shared host. Chain local prep/analysis via [cross-host dependencies](lists.md#dependencies-gangs-and-placeholders).

## Extra steps by host tag

| Tag in `labmon host list` | Extra step / difference |
|---|---|
| (none) | Default persistent Shared Drive lab host; **GPU idle keepalive** is managed by the worker — do not touch it. |
| `Pool · <name>` (exclusive / open) | Register and operate via `pool[:<id>]` (exclusive pools disallow direct single-host submission). `par=N` covers the whole pool; `--gpus` and `gang=` are disallowed. Sync code via the entry SSH host. |
| `From <who>` / `Borrowed` | Borrowing/returning is controlled on the dashboard. When on the same Shared Drive with no special hardware or multi-GPU needs, **submit to `pool[:<id>]` and raise `par` instead of adding a direct borrowed-host list** (the borrowed host claims jobs automatically and returns cleanly). Use a direct list only for different storage, unique hardware, or `gang=`/`--gpus`. The worker handles the owner's **GPU idle keepalive**. |
| `Personal` / `Personal · Shared` | Available to the owner and invited members; owner has non-preemptive priority. Optional `--cpu-quota`/`--mem-quota`/`--vram-quota` prevent desktop lag. Running in place on a private local machine requires `--allow-outside-root`. |
| `Timed return` / `External · Timed` / `External` | Always set `est_min=` for deadline admission. Pull and verify artifacts early before expiry. Renew with `labmon host edit --until`; before returning, run `worker rm` then `host return`. |
| `Metered` | Hourly/CU billing, 24h cap. Run `labmon colab pools --json` silently and follow [pool selection](colab.md#10-multi-pool-discovery-and-transparent-routing). Submit only to `colab:<owner>`. |
| `Local disk` | Standalone work disk, `$LABMON_SHARED=""`. Run `labmon project init` first (use native ext4 on WSL2). Supports cross-host `after=`/`afterany=`, not `gang=`, `domain`, GPU Pools, or cross-disk registration moves. On `disk_low:`, run `worker clean` first. |
| `Temp disk` | Local disk is wiped on release. With Colab auto-sync ready, the Provider watches `.sync_token` to incrementally upload checkpoints (long jobs > 30m should write stable even-generation checkpoints every 25m) and uploads outputs plus full logs on completion. Normal uploads do not trigger rescue; during timed rescue after a sync failure, do not delete directories or resubmit ([colab.md](colab.md)). |
| `Agent link` | Client connects outbound to the dashboard (no inbound SSH port needed). View logs with `labmon queue log`, rotate tokens with `labmon host token --rotate`, and transfer files through the existing sync path. |
| `Push link` | Fallback push-monitoring mode (Notebook `track()` / `attach` / `relay`), no worker. New Colab jobs use managed pool `colab:<owner>` (`labmon queue` + pool owner's `labmon colab host`). Handle legacy instances per [colab.md](colab.md). |
| `Windows` | Run natively in PowerShell via `labmon queue` (do not switch to WSL2). In Python `subprocess`, call `shutil.which("labmon")` first. Avoid `&&` in PowerShell 5.1 ([lists.md](lists.md#queue-lines)). |
| `Mac MPS` / `macOS` | Reserves 2 cores for the desktop by default; Apple Silicon is exclusive per job and exports `LABMON_ACCEL=mps`. Use `git worktree add --detach` or `cp -cR` for isolated copies. |
| `TPU` / `CPU only` | `CPU only` runs `gpus=0` only; `TPU` selects its device per framework. Both obey `$LABMON_CPUS`. |

**Metered jobs**: check `drive_sync_ready`, invites and `my_drive` (never copy folder IDs). Members use Drive login → lightweight code/config push → queue → wait for delivery → fetch. No member Provider or `google-colab-cli`.
Follow [Colab setup](colab.md) and [GPU, environment and release rules](colab.md#other-trailing-hints). Owners run `labmon colab drive-login` and `labmon colab drive-setup`. Never send broad Colab tokens to VMs or stop legacy instances before delivery.

*Add external hosts with `labmon host add <id> --ssh user@host` (zero private-key upload; authorizes the dashboard public key only) or `--transport agent`. For personal machines not kept on 24/7, add `--quiet-offline` to mute offline/recovery push alerts (toggle later with `labmon host edit <id> --quiet-offline|--no-quiet-offline`). Never read or upload a user's private key.*

## Notifying the user

Always send a short notification **when and only when the user must act or decide personally before work can proceed** (sign-in, initial questions, CAPTCHA, Drive OAuth, fallback approval, adding compute, borrowing, renewal, deleting large files, or fully blocked critical path). Exempt only during initial onboarding before `monitor.toml` is created and registered:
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
