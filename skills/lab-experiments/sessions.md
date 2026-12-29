# Waiting continuously across clients

> **Always reply in the language the user is using in the conversation. Follow any explicit language preference from the user.**

Shared workflow and rules live in [SKILL.md](SKILL.md). Only the way each client attaches `labmon wait` differs:

When you receive a long-queue idle-GPU hint or non-blocking notes (informational `deploy`/`report` broadcasts or a leftover `no_work:` while watched jobs are still running/queued), keep `wait` running. For idle-GPU hints, check the environment and data on the target host or pool first; if it is ready and worth switching, confirm the original job is still queued, cancel it cleanly, and only then resubmit. Otherwise ignore the hint and keep waiting.

Even if `labmon status` shows all jobs finished, **never kill the background `labmon wait`**. Let it receive `no_work` or confirm the watched jobs and exit on its own. Stopping it between collections can falsely alert the owner that the AI session missed completion.

## Antigravity

1. In the project directory, run `labmon wait -c monitor.toml` (add `--job <name>` to wait for specific jobs) using `run_command` with `WaitMsBeforeAsync` so it runs in the background; record the task ID.
2. The system wakes you automatically when it finishes — do not poll. Read the output and exit code on notification.

## Codex

1. In the project directory, start `labmon wait -c monitor.toml [--job <name>]` via `exec_command` and record `session_id`.
2. Wait on the same process using `write_stdin` with an empty string (e.g., 30–60s). Do not spawn new processes or SSH to check status.
3. If wrapped in `functions.exec`, use `functions.wait` for the outer cell ID and `write_stdin` for the inner `session_id` without mixing them.

## Claude Code

Launch `labmon wait` as a background task, record its task ID, and read the output and exit code when notified.

## What to do after wait exits

- **Exit 1 (new alerts)**: if output contains `archived`, the project is archived — stop waiting. Otherwise **re-attach `wait` with the exact same command (preserving `--job`) first, then resolve every alert in [alerts.md](alerts.md) during the same turn** (for `skill_updated`, re-attach `wait` first, then re-read every changed file by full path before doing anything else).
- **Exit 0 / 4 (awaited jobs finished)**: `0` means all succeeded, `4` means at least one failed or exited abnormally. Check logs and outputs, then finish waiting.
- **Exit 3 (config, auth, or conflict)**: if another session already owns `wait`, stop attaching and use read-only `labmon status` instead; pass `--take` only when intentionally taking over.
- **Exit 5 (client update required)**: run `labmon update` directly. If it reports skill changes, re-attach `wait` and re-read all changed files by full path before continuing. Source (git) installs exit 3 on `labmon update` — pull in the git repo instead. Notify the user only if updating fails. You may also run `labmon update` when any `labmon` stderr warns that the CLI or skill is behind.

> **Never pipe `labmon wait` output**: pipes (such as `2>&1 | grep`) hide the real exit code and can trigger `SIGPIPE`. Read output directly or redirect to a file.

> **Do not spawn `labmon wait` from non-shell wrappers**: launching it inside `python`/`node` subprocesses can drop session env vars and trigger false 409 conflicts on re-attach. Run it directly as a client background command (keep **session/connection keepalive** `labmon colab keepalive` as a separate background task). If scripting is unavoidable, pass a fixed `LABMON_SESSION`.

- Keep only one `wait` session per project. Discussion/writing/review sessions use read-only `labmon status`. During handoff, start the new watcher with `--take` before stopping the old one.
- Network drops back off automatically and report `server_back` on recovery. After 1 hour unreachable, `wait` emits `server_unreachable` and exits — notify the user and re-attach.

## Compaction, resumption, and handoff

Record the project directory, full `wait` command (including `--job`), unhandled events, and task ID in handoff notes. On resume, check running background processes to avoid duplicate watchers, and catch up with `labmon status` and `labmon check`.
