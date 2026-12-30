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
*Choose VRAM, RAM, [runtime estimates](lists.md#estimates-set-by-the-session), dependencies, progress lines, `cpus`, and `tag` yourself — do not ask the user.*

**Onboarding steps:**
1. Run `labmon project init <host|pool[:<id>]> <topic>` and upload code to the returned project directory (never construct paths from a host's `data_root`). Prefer a `~/.ssh/config` host alias (e.g., `gpu01`) and pack files into a single `tar | ssh -T` pipe (`mkdir -p` and `tar -xzf` together, replacing `<project-dir>` with the returned path); do not split into `tar → scp → ssh`. Pick the command by the actual `ssh` binary invoked (Git Bash or WSL may accidentally invoke Windows `ssh.exe`). On non-interactive `ssh` calls, always pass `-o BatchMode=yes -o ConnectTimeout=10` so auth prompts or unreachable endpoints fail fast instead of hanging. If a non-default port must be passed explicitly, **`ssh` uses lowercase `-p <port>`** (in OpenSSH 9.x, uppercase `-P` sets `Tag` and silently connects to port 22 without error; only `scp` uses `-P`). Downloads follow the same single-connection rule into a new directory without overwriting.
   - **macOS / Linux / WSL Linux `/usr/bin/ssh`**: may reuse connections with `-o ControlMaster=auto -o ControlPersist=10m -o ControlPath=~/.ssh/ssh-%C` (skip extra flags if `~/.ssh/config` already enables multiplexing):
     `set -o pipefail && tar -czf - src | ssh -T -o BatchMode=yes -o ConnectTimeout=10 gpu01 'mkdir -p "<project-dir>" && tar -xzf - -C "<project-dir>"'`
   - **Git Bash / MSYS2 SSH**: do **not** enable `ControlMaster` (socket fd passing can fail with `Failed to connect to new control master`). Run the Bash `tar -czf - src | ssh -T ...` command without multiplexing flags; if `~/.ssh/config` inherits multiplexing options, disable them for that call (only on clients that accept these options):
     `set -o pipefail && tar -czf - src | ssh -T -o BatchMode=yes -o ConnectTimeout=10 -o ControlMaster=no -o ControlPath=none -o ControlPersist=no gpu01 'mkdir -p "<project-dir>" && tar -xzf - -C "<project-dir>"'`
   - **Windows native OpenSSH (`C:\Windows\System32\OpenSSH\ssh.exe`)**: never pass `ControlMaster`, `ControlPath`, or `ControlPersist`. In **PowerShell 5.1** (and < 7.4), native pipes corrupt binary streams (`gzip: stdin: not in gzip format`); route the pipe through `cmd.exe` (PowerShell 7.4+ preserves binary pipes natively, still never merging `stderr` into `stdout`):
     ```powershell
     cmd.exe /d /c 'tar.exe -czf - src | C:\Windows\System32\OpenSSH\ssh.exe -T -o BatchMode=yes -o ConnectTimeout=10 gpu01 "mkdir -p <project-dir> && tar -xzf - -C <project-dir>"'
     ```
   - **Strict exit-code checking (cross-platform Python `subprocess`)**: avoids PowerShell pipe corruption and verifies both `tar` and `ssh` exit codes without creating a temp archive:
     ```python
     import shlex, subprocess
     proj = shlex.quote("<project-dir>")
     with subprocess.Popen(["tar", "-czf", "-", "src"], stdout=subprocess.PIPE) as arc:
         try:
             up = subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "gpu01", f"mkdir -p {proj} && tar -xzf - -C {proj}"], stdin=arc.stdout)
         finally:
             arc.stdout.close()
         rc_tar = arc.wait()
     if rc_tar or up.returncode:
         raise RuntimeError(f"upload failed: tar={rc_tar}, ssh={up.returncode}")
     ```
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
4. 用 `labmon queue new pool <list>` 新建清单。跨盘用 `pool:<id>` 选盘，同盘有权池自动联合。单机任务将 `pool` 换成主机标识。项目目录唯一时可省略 `--root`。把下方 `<entry>` 换成新建回执中的入口，跑一次 `gpus=0` 冒烟测试。
   ```bash
   labmon queue new pool jobs.txt --root <project-dir> --project <id>
   labmon queue add <entry> jobs.txt --project <id> --line 'smoke | python3 -c "import time; print(\"PROGRESS 1/2\", flush=True); time.sleep(2); print(\"PROGRESS 2/2\", flush=True)"  # gpus=0 est_min=1'
   ```

**Organizing multiple experiment groups in one project.** Keep remote lists and outputs under `projects/<topic>/`. Prefix job names with `main_`, `abl_`, etc. — `auto_groups` is enabled by default and groups them into plan items automatically, or keep multiple long-lived lists per resource class.

**Cleaning up overly fine-grained projects.** Wait for running jobs to finish, clear queued jobs, then run `labmon project archive <id>`. To remove the dashboard record entirely, ask an admin to permanently delete it under Archived.

**Auditing an already-onboarded project**: remove leftover `[[queues]]`, obsolete checks, legacy **GPU idle keepalive** blocks, returned `[[hosts]]`, old direct-run polling docs, and stale `.venv` paths pointing to container-local disk. Verify recomputable caches use `$LABMON_CACHE`, open-source base weights use `$LABMON_PUBLIC/weights/`, deadlines are in Beijing time, jobs print real `PROGRESS k/N`, and `labmon check` passes.
