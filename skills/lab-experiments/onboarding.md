# First-time setup and project onboarding

> **Always reply in the language the user is using in the conversation. Follow any explicit language preference from the user.**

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
