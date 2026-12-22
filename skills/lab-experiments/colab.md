# Colab pools and ephemeral instances

> **Always reply in the language the user is using in the conversation. Follow any explicit language preference from the user.**

Colab-only differences expanding the `Metered`, `Temp disk`, and `Push link` tags in [SKILL.md](SKILL.md). Shared workflow, `$LABMON_PROJ`/`$LABMON_SHARED`, progress lines, and alert handling live in [SKILL.md](SKILL.md), [lists.md](lists.md), and [alerts.md](alerts.md); API fields are in [docs/api.md](../../docs/api.md#推模式临时主机与个人-colab-额度213281).

> **Keep the two kinds of keepalive distinct**: Colab never uses cluster **GPU idle keepalive** (`ka.sh`). Managed pools handle **session/connection keepalive** automatically via `labmon colab host`. Only legacy instances in Section 3 use a local background `labmon colab keepalive`.

## Colab-specific non-negotiable rules

- **Tool and credential boundaries**: `google-colab-cli` handles Colab compute only (start, keepalive, stop). All Google Drive features (folder sharing/revocation, 3-stage VM auto-sync, local `drive ls/push/fetch`) use **pure-Python zero-dependency** Drive-only OAuth (`https://www.googleapis.com/auth/drive` only, never Colab control). Admins may store a shared desktop OAuth Client ID on the dashboard, **never any `refresh_token`/`access_token`**, and the dashboard never proxies large files. Personal `refresh_token` files stay local at `~/.config/labmon/drive_oauth.json` (`0600`); **VMs consume only 15–55 min `access_token` values in memory (never `refresh_token`)**. Never write credentials into repos, `monitor.toml`, logs, chat, or Drive.
- **Register before launching; ask before downgrading**: run `labmon project push` and verify `labmon login` before formal submission. Ask the user (with `labmon notify send`) before downgrading GPUs (e.g., `A100` → `L4`) or falling back to lab queues.
- **Short exec only; do not burn CU**: use `labmon colab host` / `keepalive` / `drive` / `relay` / `stop` (all enforce hard outer timeouts); **never run bare untimed `colab exec`** (no `--timeout 0`). Confirm outputs are delivered before stopping legacy instances with `labmon colab stop -s <session>`.
- **Train on VM hot disk; push code only; pull large assets inside the VM**: `labmon colab drive push --project` uploads lightweight source and config only (`source.tar.gz`, skipping `.git/`, venvs, caches, secrets, and large files). **Download or build datasets, base weights, and large prebuilt archives onto Drive via a lightweight CPU/low-cost job inside the Colab VM.** Never mmap Drive FUSE or run `du`/`find` on Drive. Isolate incremental deps with `python3 -m venv --system-site-packages --without-pip .venv` (see [Other trailing hints](#other-trailing-hints) for the install command); do not modify global Python.

## 1. Managed Colab pools (`colab:<owner>` + local `labmon colab host`)

Submit jobs with standard `labmon queue` to `colab:<owner>` (queuing works with 0 online instances). The pool owner's local `labmon colab host` daemon provisions instances on demand, deploys unified `labmon/worker/`, maintains **session/connection keepalive**, reuses warm instances, and releases idle ones via two-phase confirmation.

### Managed job directories

Managed pools skip `project init`. Check your folder and sync state with `labmon colab pools --json`; never pass a Drive path to `--root`.

| Variable | Purpose |
|---|---|
| `$LABMON_PROJ`, `$LABMON_WORK_DIR` | Personal project workspace root holding source and inputs |
| `$PWD` | Command working dir; descends into a single top-level extracted folder while root stays unchanged |
| `$LABMON_CACHE` | `.cache` inside the workspace, shared per instance/user/project |
| `$QUEUE_ROOT`, `$LABMON_SCRATCH` | Attempt queue root and temp dir (`$LABMON_SCRATCH` cleaned on success) |
| `$LABMON_SHARED` | Empty by default; Drive sync is not a filesystem mount |
| `$LABMON_CKPT_DIR` | Attempt checkpoints; auto-sync restores by job ID |
| `$LABMON_OUT_DIR` | Final outputs delivered with full logs when auto-sync is enabled; other files are ignored |

Same-instance, same-submitter, same-project jobs reuse the workspace and fetch identical inputs once. Re-running `drive push` does not refresh a live workspace; wait for lease release and pass the new receipt via `drive=`. Cross-pool moves are allowed only for your own jobs between pools you belong to; the target pool prepares inputs separately and does not migrate checkpoints.

### 1.0 Multi-pool discovery and transparent routing

When the user asks to run on Colab without specifying `colab:<owner>`, follow these 5 steps:

1. **Discover silently**: run `labmon colab pools --json` (humans: `labmon colab pools`; `labmon host list` / `labmon hosts` shows the same summary) to read `pools`, `invitations`, and `my_drive`. If `invitations` is non-empty without a matching pool, remind the user to confirm their Google email and accept at `#/colab` (then rerun to discover `folder_id` — never ask them to copy IDs). With neither pools nor invites, ask whether to host their own Provider (1.1) or request an invite; never install software or touch credentials unprompted.
2. **Only 1 available pool → submit directly**: create/append directly and note `pool_id`/name, Provider status, and CU balance (flag offline or low balance).
3. **Multiple pools with a clue in the prompt → match uniquely**: match owner name, pool name, or GPU tier (`A100`, `L4`, `T4`, high-mem). Submit directly if unique; if ambiguous, go to step 5.
4. **Multiple pools and this project already queues on one → reuse it**: check `labmon queue ls --project <id>`. If one available `colab:<owner>` pool already holds a queue for this project, append there and mention switching is available.
5. **Multiple pools and first Colab use for this project → list once and recommend**: in one message list each pool's ID/name, role, online status, CU balance, active warm instances/cap, queue depth, and `effective_targets`, recommending by **online → sufficient CU → shortest queue** (prefer clickable choice tools such as `ask_question`, `AskUserQuestion`, or `request_user_input` with the recommended pool first).

### 1.1 Pool owner initial setup

1. **Ask once up front**: never silently install packages, register scheduled tasks, or touch OAuth credentials. Confirm in **one message** (preferring clickable choice tools per [SKILL.md](SKILL.md)): (1) check `colab version` and install/check `google-colab-cli >= 0.8.0` (latest recommended; ask before upgrading via `pip install -U google-colab-cli` or `pipx upgrade google-colab-cli`, then pause for the user to run `colab usage` personally; if using ADC only, pass `--colab-auth adc` to `host`/`relay`/`stop`/`sync`/`drive`); (2) run `labmon colab drive-login` and `labmon colab drive-setup --pool colab:<owner> [--pool-root <pool-root>] --json` (auto-discovers `~/.config/labmon/drive_oauth_client.json` or the team client configured at `#/colab`; if neither exists, remind an admin to configure it once at `#/colab` or pass `--client-file <JSON>`); (3) install the local daemon `labmon colab host install`.
2. **Update, authorize, verify Drive, and store a scoped token (`0600`, never read or paste plaintext tokens)**:
   ```bash
   labmon colab drive-login [--client-file <desktop-oauth.json>] [--no-browser]
   labmon colab drive-setup --pool colab:<owner> --json
   labmon colab host token --pool colab:<owner> --save
   labmon colab host install --pool colab:<owner> [--pool-root labmon_pool] [--colab-auth oauth2|adc] [--offline-stop-s 1500]
   labmon colab host status --pool colab:<owner> --json
   ```
   - **First browser consent**: before asking the user to run `labmon colab drive-login`, explain in 2 short sentences that the self-hosted desktop app hasn't gone through Google commercial review (so the red "unverified app" warning is expected), the token stays local at mode `0600` (never uploaded to the dashboard, inaccessible to owners/admins, and revocable anytime in Google Account permissions), and they just verify the app name then click **Advanced → Go to <app> (unsafe) → Continue** once. The CLI prints this reminder and waits for Enter on interactive terminals before opening the browser, and records only a credential-free completion timestamp on the dashboard so users aren't asked again on later pools.
   - **Expired grant (`invalid_grant` / `token_expired`)**: rerun `labmon colab drive-login`. If it expires every 7 days, remind the admin/owner to click **Publish app** (skip paid verification) in Google Auth Platform or use an Internal Workspace app.
   - **Daemon behavior**: `drive-setup` verifies Drive-only OAuth and binds `<pool_root>/users/<owner>`, enabling `drive_share_ready=true` and `drive_sync_ready=true` together (missing Drive never blocks compute queueing). macOS uses `launchd` with on-demand `caffeinate -i -s -w` during active instances/ops (reclaimed when idle, retries exit 5/EIO); Linux/WSL uses `systemd --user`; native Windows uses `schtasks` login tasks running hidden immediately (disable old manual tasks first; inspect `autostart`, `running`, `pid`, `log` in `status --json`). `--offline-stop-s` (default 1500s / 25m) bounds half-offline burn; debug with `host run --once`, remove with `uninstall`. Offline daemons freeze new dispatches after 3 min and alert the owner; full disconnects fall back to the VM watchdog without touching unmanaged personal sessions.
3. **Verify 3-stage auto-sync**: with `drive_sync_ready: true` and shared folders active, `effective_require_drive_sync` defaults to `true` (toggle "Require confirmed Google Drive sync before switching or release" in the pool edit drawer or via `POST /api/colab/pools/<owner>/config`). Confirm `drive_scope_level`, `drive_share_ready`, `drive_sync_ready`, and `effective_require_drive_sync` via `labmon colab host status --pool colab:<owner> --json`, `labmon colab pools --json`, and `labmon colab sync --scan-drive --pool-root <pool-root>`.

### 1.2 Shared pool member invites and auto-discovery

- After an owner invites a member under `#/colab` → Edit → Members & invites, the member **does not install `google-colab-cli` or run a Provider**. The member **signs into `#/colab` personally**, confirms their Google email, and clicks Accept (project tokens cannot substitute). The Provider asynchronously shares `<pool_root>/users/<member>/` and grants read-only `shared/` access (leaving or clearing email revokes access while preserving files).
- Run `labmon update` and `labmon colab drive-login` once (auto-fetches the team OAuth client; before asking the user to run it, explain in 2 short sentences that the self-hosted app hasn't gone through Google commercial review so the red unverified-app warning is expected, the token stays local at mode `0600` — never uploaded to the dashboard and revocable anytime — and they just verify the app name then click **Advanced → Go to <app> (unsafe) → Continue** once), then check `labmon colab pools --json` to read `invitations` and `my_drive` (`folder_id`, `webViewLink` — never copy IDs manually).

### 1.3 Default AI workflow: push code, queue, wait, fetch

Do not ask users to upload manually, copy folder IDs, or move artifacts by hand:
```bash
labmon colab drive push colab:<owner> --project <id> ./src                                            # 1) Lightweight code & config only
labmon queue new colab:<owner> colab.txt --project <id>                                                # 2) Create queue & submit
labmon queue add colab:<owner> colab.txt --project <id> --json --line 'train_s0 | python3 train.py  # gpu=A100 high_mem=1 timeout_min=240'
labmon wait -c monitor.toml --job train_s0                                                             # 3) Wait for compute & delivery
labmon colab drive fetch colab:<owner> --project <id> --job <id> --attempt-id <attempt> --dst ./results  # 4) Run returned fetch_command
```

#### Selecting a GPU per job

Read `effective_targets` from `labmon colab pools --json` and check `worker_vram_mib`, `ram_gb`, and `cu_rate_ref` (CU/h) in `accel_specs`. Request only allowed targets; never edit pool settings for the owner.
- “Prefer L4, fall back to A100” → `# gpu=L4,A100`. L4 only → `# gpu=L4`. New instances follow the preference order; any ready compatible warm instance can be reused.
- “At least 20 GiB VRAM” → `# vram=20` (`G`/`GiB` accepted; worker reserves 1 GiB, matching `(vram + 1) * 1024 <= worker_vram_mib`, so T4/L4/A100 accept up to 14/21/38 GiB). Combine `gpu=` and `vram=` when both apply.
- Precedence: line trailing hint > queue default (`queue new --gpu L4,A100`) > pool default. Cross-queue moves recompute against the target queue. CPU-only: `# gpu=CPU` or `# gpus=0`.
- Pass `--json` to `queue add` and `queue move`. Report `target_blocks` to the user only when non-empty; blocked jobs are already queued — do not resubmit them.

#### Other trailing hints

- `high_mem=1` requests high RAM; `timeout_min=` bounds runtime (one GPU per instance). **Do not set `max_cu=` for routine jobs** — pool-level low-balance floor and 7-day per-member caps (soft limits that never stop running jobs) plus `timeout_min=` handle normal protection, and premature stop caps waste CU by killing runs near completion. Only pass `max_cu=` as a generous anomaly ceiling when the user explicitly sets a per-run budget cap (warns at 80%; tries to save checkpoints and stops at 100%, split evenly across shared-GPU jobs).
- Auto-sync unpacks a single `.tar/.tar.gz/.tgz/.zip` safely (single top-level dir becomes `cwd`; confirmed missing dir starts empty). `pull=none` skips input pre-pull and checkpoint restore while still reusing files, uploading new checkpoints, and delivering outputs. `drive=none` disables sync entirely (takes precedence). `drive=<subdir>` is relative to your folder (no `none`, whitespace, commas, leading `/`, remote prefixes, `..`, or `\`).
- **Large assets and warm-instance venvs**: keep datasets, base weights, and big archives out of `drive push --project` (≤ 50k files / 100 MiB); fetch/build them onto Drive inside a `# gpu=CPU pull=none` VM job. On warm instances, isolate deps without modifying global Python (do not omit `--without-pip` when `ensurepip` is missing; `--prefix "$VIRTUAL_ENV"` puts `console_scripts` in `.venv/bin/` and replaces outdated versions cleanly while skipping satisfied system packages; `--no-deps` avoids pulling preinstalled deps like `torch`/`numpy` — list needed light sub-deps explicitly, add `--upgrade` only for specific packages you want bumped, or use `uv pip install --python .venv/bin/python`):
  ```bash
  python3 -m venv --system-site-packages --without-pip .venv && . .venv/bin/activate
  PIP_CACHE_DIR=/tmp/labmon/pip-cache python3 -m pip install --no-deps --prefix "$VIRTUAL_ENV" -r requirements.txt
  ```
- **Delivery confirmation, checkpoints, and tail logs**: after completion, dual-side confirmation plus `pool_lease_reset` (exit → delivery verified → GPU `0 MiB` → lease wiped) returns instances to `warm_idle`. Normal uploads do not trigger rescue; during timed rescue (25m/30m), do not delete dirs, resubmit, or force-release. `labmon wait` waits for delivery (including full logs on failure/stop; exits 1 on timeout). Long jobs (> 30m) should write even-generation `.seq` checkpoints every 25m and update `$LABMON_CKPT_DIR/.sync_token`. `queue kill` keeps the warm instance (`--release` releases it); `queue log` shows 64 KiB / 1000 tail lines; emit `PHASE postprocess` (back to `PHASE running`) during postprocessing; `host_expiring:` fires at 22h.

## 2. Two-layer shared folders, seqlock checkpoints, and local transfers

- **Public asset submissions**: inspect policy via `labmon colab drive submissions colab:bay --json`, then upload shareable assets raw (no source filter) via `labmon colab drive push colab:bay --public weights/halo-7b-v1 ./halo-7b-v1`. Owners confirm via `labmon colab drive publish colab:bay weights/halo-7b-v1 --from mira` (auto mode waits for Provider; admin-only requires owner action). Never reference before published or overwrite via output push-out.
- **Two-layer Drive layout**: list shared assets with `labmon colab drive ls colab:maple --public --json` (`shared/{datasets,weights,envs}/`) and mount via `# public=datasets/flowers-v1,weights/orbit-v2` (read-only cache per pool; `pull=none` still prepares public assets; `drive=none` cannot combine with `public=`). Personal space lives under `<pool_root>/users/<user>/projects/<proj>/` (`checkpoints/<job_id>/`, `runs/<job_id>/`).
- **Pure-Python Drive v3 & credential isolation**: local sharing, revocation, quota/trash cleanup, transfers, and lazy-deployed `/tmp/labmon/drive_sync.py` (≥ 4 MiB uses 16 MiB HTTP 308 resume) all use `drive-login` (`0600`) and short-lived in-memory `access_token`s.
- **4-Pass Seqlock checkpoints**: set `.seq` odd before writing, atomically replace weights/logs/metadata, then set `.seq` even and update `$LABMON_CKPT_DIR/.sync_token`; `push-ckpt` writes immutable `generations/<gen_id>/` and commits `_manifest.json`.
- **Local member commands**: `labmon colab drive ls colab:<owner> [--project <proj>] [--path <subdir>]`, `labmon colab drive push colab:<owner> --project <proj> ./src [--drive projects/variant]`, `labmon colab drive fetch colab:<owner> --project <proj> --job <id> [--attempt-id <attempt>] --dst ./results` (also `labmon colab drive pull --local --pool colab:<owner> --src projects/<proj>/runs/<run> --dst ./results`).

## 3. Legacy instance keepalive and shutdown

Mount Drive before passing `--drive-root` to a manual ephemeral Agent (invalid mounts abort startup; omitted leaves `$LABMON_SHARED` empty). Legacy `labmon colab launch` is retired — run `labmon update` then `labmon colab host install --pool colab:<you>`. For existing instances, check logs and session/instance IDs before shutting down.

For emergency `push-out`, managed-pool `LABMON_OUT_DIR` is `out/` beside `work/` rather than `<base-dir>/output` — always pass explicit `--out-dir <lease-out-dir>`, `--log <log-path>`, and `--attempt-id <attempt_id>`:
```bash
labmon colab keepalive -s session-1 --pid <PID> --project demo-paper --host-id colab-l4-01   # 5m session keepalive + 15m CU sync
labmon wait --project demo-paper --job exp1_s0
labmon colab drive push-out -s session-1 --pool-root labmon_pool --user alice --run-id <instance_id> --attempt-id <attempt_id> --base-dir <work-dir> --out-dir <lease-out-dir> --log <log-path> --ckpt-dir <ckpt-dir> --dst-remote labmon_pool/users/alice/projects/demo-paper/runs/exp1_s0
labmon colab stop -s session-1 --host-id colab-l4-01 --instance-id <instance_id>
```
Clean finished records with `labmon colab cleanup <host_id>`; attach a single process with `labmon colab relay -s <session> --pid <PID> --project <id> --job <name>`.

## Appendix A: Idle CU refresh (only without `colab host`)

`labmon colab host` syncs CU and Drive automatically. Only during legacy teardown (with user consent) schedule a 15-minute idle timer running `labmon colab sync`: macOS `launchd` needs `/usr/sbin:/sbin` in `PATH` (supports `--colab-bin`); Linux `cron` sets proxy vars; Windows uses `schtasks`.

## Appendix B: Browser notebook fallback

Use only when `google-colab-cli` is unavailable or interactive debugging is needed: put `LABMON_URL` and `LABMON_TOKEN` in Colab Secrets, mount Drive, download `/api/client/ephemeral.py`, wrap the loop in `with labmon_ephemeral.track(project=..., host_id=..., job=..., est_min=..., drive_root=..., artifact_dir=..., unassign=True) as run:`, and call `run.progress(step, total)` (`run.stop_requested`, `run.set_phase("staging"|"running"|"postprocess")`, `fail_grace=`, `remaining_seconds()`).
