# labmon

[中文](README.md)

labmon schedules and monitors GPU experiments across a research lab. The [visual guide](docs/intro.html) can be downloaded for offline reading or expanded from Help inside the dashboard.

- **Project view** (`#/p/<id>`) displays timelines, progress, wait reasons, and estimated finish times per project.
- **Overview** (`#/`) aggregates alerts, projects, and scheduling. Click **Hosts**, **GPU Pool**, **Storage**, or **Activity** for details; **GPU Pool** switches between shared pools and pool hosts.
- **Server-side worker** (`labmon/worker/`) schedules queues per host with resource checks, fair-share admission, and GPU idle keepalive.
- **Lab fleet management** provides role-gated monitoring, platform renewals, and host borrowing. Long SCM jobs show lease-risk warnings at submission, while queued, and while running. Member hosts default to personal scheduling once an account is created and can switch back to monitor-only.

The dashboard service runs persistently on Linux (including WSL2 via systemd user units) or macOS (launchd). The CLI talks to the dashboard API; see [deployment docs](docs/deploy.md) for remote deployment, HTTPS, public reverse proxies, and cold backups. All hosts, people, addresses, and projects in this repository are synthetic examples.

Licensed under the [MIT License](LICENSE), Copyright (c) 2026 SmallSpider0.

Check [host maintenance](docs/workbench.md#主机维护) with `labmon host maint <host>`, and add `start` to drain. Optional [Windows maintenance tasks](docs/deploy.md#windows-维护任务) default to off.

## Documentation

| Topic | Where to look |
|---|---|
| Visual overview: what labmon is, how components fit together, dashboard cards, alert actions, and algorithm diagrams (summary only) | [docs/intro.html](docs/intro.html); maintenance rules in [AGENTS.md](AGENTS.md#项目介绍页) |
| New member onboarding and AI setup guide (what to get from an admin, steps, admin tasks, copy-paste AI prompt) | [docs/onboarding.en.md](docs/onboarding.en.md) |
| Onboarding a project, queueing, pausing, handling alerts, and fetching results (operating guide for agent sessions) | [skills/lab-experiments/SKILL.md](skills/lab-experiments/SKILL.md) |
| Dashboard service & CLI, overview/project views, alert catalog, offline & lease handling, renewal prep, borrowing | [docs/workbench.md](docs/workbench.md) (alerts [here](docs/workbench.md#告警)) |
| Worker: commands, queue syntax, resource hints, placeholders, dependencies, exclusivity, crash backoff, fair-share, ETAs, simulation, overrides, slot requests | [docs/worker.md](docs/worker.md) |
| Cross-project scheduling design, phases, and change log | [docs/scheduler.md](docs/scheduler.md) |
| Lab fleet: config, probing & classification, keepalive guard, platform ops (check, renew, power, reassign), faults, borrowing, shared drive | [docs/fleet.md](docs/fleet.md) |
| Snapshot and state file schemas | [docs/schema.md](docs/schema.md) |
| Auth, accounts & tokens, dual entries, per-route permissions, and account API | [docs/api.md](docs/api.md) |
| Hosting the dashboard: service install, platform password, remote deploy, health checks, LAN CA, public entry & watchdog, maintenance, primary/standby lease, backup & restore | [docs/deploy.md](docs/deploy.md) |
| SCM platform API notes | [docs/platform_scm.md](docs/platform_scm.md) |
| Field-by-field config examples | [examples/monitor.toml](examples/monitor.toml), [examples/hosts.toml](examples/hosts.toml) |
| Contributing (PR-only guide for collaborators: fork/branch flow, local offline checks, 5 rules, Codex review tips) | [CONTRIBUTING.md](CONTRIBUTING.md) |
| Repository rules (hard rules, tiers, review & rework breaker, single-implementation rule, testing, deploy) | [AGENTS.md](AGENTS.md); full handbook in [docs/dev-workflow.md](docs/dev-workflow.md); concept table in [docs/concepts.md](docs/concepts.md) |
| 17-dimension impact checklist and design template | [docs/interactions.md](docs/interactions.md) |
| Development workflow diagram (from Issue to deploy, roles, breaker, how sessions report bugs) | [docs/workflow.html](docs/workflow.html); maintenance rules in [AGENTS.md](AGENTS.md#流程总览) |

## Installation

Self-hosting a new dashboard: clone this repository, run `python -m pip install -e .` on Python 3.11+, copy and edit `examples/hosts.toml`, run `labmon user person <name>` and `labmon user add <username> --person <name> --admin`, then run `labmon service install`. Fill in your own hosts, shared paths, and optional platform endpoints; plain SSH scheduling does not require SCM.

Client machines need Python ≥ 3.11 (for stdlib `tomllib`) with zero third-party dependencies. Target hosts only need system `python3` (≥ 3.8).

For full new-member onboarding (account, one-time setup code, AI install, optional server SSH, mobile push notifications), see [docs/onboarding.en.md](docs/onboarding.en.md). The public entry connects directly over HTTPS without client certificates; the LAN entry prompts you to trust the dashboard CA when using self-signed HTTPS. Client versioning and `labmon update` / `labmon skill sync` are documented in [api.md](docs/api.md#客户端分发).

Quick install: after signing in, open **My account → Account & setup** to copy the AI onboarding prompt or the platform one-line installer (expand the offline fallback if GitHub is unavailable). Run `labmon login` yourself in a terminal and verify permissions with `labmon host list`. Run `labmon update` whenever prompted. Maintainers developing locally can run `python3 -m pip install -e .`.

Run `labmon host list --json` to view your `public_root` and `project_root`. `labmon project init <host-or-pool> demo` returns the actual project directory. Jobs read project files from `$LABMON_PROJ` and shared assets from `$LABMON_PUBLIC/{datasets,weights,envs}`. Check `$LABMON_SHARED` only for cross-host sharing (empty on standalone hosts). See [job directories](docs/worker.md#共享盘).

**Bundled skill**: [skills/lab-experiments](skills/lab-experiments/SKILL.md) is the unified operating guide for coding agents.

- **Installed via install script**: bundled with the CLI and kept in sync by `labmon update` (links Claude Code, Codex, Antigravity, and Cursor without overwriting custom directories or symlinks; run `labmon skill sync` after installing a new AI client; details in [api.md](docs/api.md#客户端分发)). `labmon wait` wakes the session once with `skill_updated` when the skill changes.
- **Symlinked from a checkout**:

```bash
mkdir -p ~/.agents/skills    # Codex
ln -s /path/to/labmon/skills/lab-experiments ~/.agents/skills/lab-experiments
mkdir -p ~/.claude/skills    # Claude Code
ln -s /path/to/labmon/skills/lab-experiments ~/.claude/skills/lab-experiments
```

Verify `lab-experiments` appears in your new session's skill list (Codex can invoke `$lab-experiments`). Client-specific waiting instructions live in [sessions.md](skills/lab-experiments/sessions.md).

## Usage

Hosts live in `~/.config/labmon/hosts.toml` ([example](examples/hosts.toml); override via `LABMON_HOSTS`). For multi-pool sharing on one drive, use `labmon queue new pool <list> --project P` (or `domain --pools A,B` across drives; [docs](docs/worker.md#同盘联合清单)).
Use one project per topic with `monitor.toml` ([example](examples/monitor.toml)); lanes register via `labmon worker add --project <id>` (or `queue new`), and `[[hosts]] id = "…"` overrides merge with `hosts.toml`.

```bash
labmon update                           # Download and install the current CLI version from the dashboard
labmon login                            # Sign in and issue a project token (--admin requests a 1h admin token)
labmon check   -c monitor.toml [--probe]   # Validate config on the dashboard and print a summary (--probe prints probe spec JSON)
labmon status | disk | records          # Inspect project status, disk usage, or activity (--json for raw output)
labmon announce ls [--all] [--json]    # View active announcements (--all shows all manual items for admins)
labmon announce add --level warn --body "Shared drive cleanup tonight" --duration 4h --scope pool:lab  # LAN admin
labmon announce rm <id>                 # Withdraw a manual announcement early (LAN admin)
labmon collect -c monitor.toml          # Run collection and wait for results in CLI
labmon render  -c monitor.toml          # Re-render page.html from the last snapshot.json on the dashboard host
labmon project list [--json]           # List visible project IDs, titles, owners, and status (including archived)
labmon project push -c monitor.toml     # Register or push monitor.toml changes (pull first if edited on dashboard; --admin for [[hosts]]/[[queues]])
labmon service install                  # Install persistent dashboard service
labmon wait    -c monitor.toml          # Sync config and long-poll for new alerts or stalled collection (exits 1 to wake agent)
labmon wait    -c monitor.toml --job job1  # Also wait for jobs (queries dashboard; exits 0 if all succeed, 4 otherwise)
labmon wait    -c monitor.toml --take   # Only one wait session per project (conflicts exit 3; --take hands over)

labmon worker start srv-a               # Deploy and start worker (self-service for private standalone hosts; admin for cluster hosts)
labmon worker add srv-a ROOT JOBS --project <id>   # Register a queue; edit via labmon queue afterwards
labmon worker add pool[:<pool-id>] ROOT JOBS --project <id>  # Submit to a GPU Pool (bare pool auto-joins same-drive pools; docs/fleet.md)
labmon worker status srv-a | fit srv-a job1… | fit srv-a ROOT JOBS --list --project P | limit srv-a heavy=2 | rm srv-a ROOT JOBS | stop srv-a
labmon pool expand --preview              # LAN admin preview for expanding legacy single-pool lists (docs/api.md)
labmon pool pause pool:lab --minutes 30 --allow proj-a --reason "Free 4 GPUs"  # LAN admin (omit --allow to block all; accepts host ID)
labmon pool resume pool:lab                    # Resume target early without interrupting running jobs
labmon pause <project> [--until 11-10] [--now] [--host srv-a] | resume | focus <project> --until … | unfocus | drain srv-a | undrain srv-a
labmon disk migrate-preview               # Read-only preview of named storage domain migration (docs/deploy.md)
labmon disk public --json                  # Query public resources and pending-cleanup flags across visible domains
labmon project init shared01 [topic]       # Create personal project directory and list public resources
labmon project archive|restore <project-id>  # Archive (requires no active jobs; keeps data) or restore a project

labmon host list | return <id> [--now] | restore <id>    # List active, borrowed, and returned hosts
labmon borrow <fleet-host> [--until "18:30"] [--for a1]   # Borrow a lab host (admin token; omit args to list current borrows)
labmon fleet [status <id>] | probe <id> | boot [id] | import <id> <file.json>   # Lab fleet commands (on dashboard host)
labmon notify test [--user acct] [text] # Test personal Bark/ntfy push notifications on the dashboard host
labmon host maint <id> [start|schedule|cancel|finish|reset]  # Host drain and maintenance (LAN admin)
labmon server maint 30m | 18:30 | off   # Scheduled dashboard maintenance (silences watchdog/health alerts up to 1d)
labmon server lease [--take | --release]   # Show, take, or release primary/standby dashboard lease (docs/deploy.md)
labmon backup pull --to <url> [--ca cert] | schedule --to … | list | make   # Cold backup (daily via API, retains 14, no secrets)
labmon server restore <backup>              # Restore dashboard state from a cold backup
labmon secret set|rm platform [--user acct]   # Store or remove platform password (macOS Keychain, Linux mode 600 file)

labmon colab pools [--json]                                  # List available Colab pools, pending invites, and your shared Drive folder
labmon colab drive-login [--client-file <JSON>] [--no-browser] [--logout|--status]  # Pure-Python Drive-only OAuth login (0600 local creds)
labmon colab drive-setup --pool colab:<owner> [--pool-root <dir>] [--json]          # Verify folder sharing and 3-stage VM auto-sync
labmon colab host token --pool colab:<owner> --save | install | status | uninstall | run    # Managed Colab pool local Provider daemon
labmon colab drive ls colab:maple --public --category datasets --json         # List pool public assets (use public=datasets/flowers-v1)
labmon colab drive push colab:bay --public datasets/orbit-v2 ./orbit-v2      # Submit public asset (owner uploads publish directly)
labmon colab drive submissions colab:bay --json                              # View submissions and pool policy
labmon colab drive publish colab:bay datasets/orbit-v2 --from mira            # Publish a submitted asset (pool owner)
labmon colab drive ls|push|fetch colab:<owner> …                                # Browse, push lightweight source, or fetch outputs/logs
labmon update                                                # Legacy labmon colab launch is retired; upgrade and install daemon
labmon colab host install --pool colab:<your-user>
labmon queue new colab:<your-user> jobs.txt                     # Or append via labmon queue add colab:<your-user> jobs.txt
labmon colab keepalive -s <session> --pid N [--project P --host-id H] | stop -s <session> | sync | drive-cleanup | cleanup <host_id> | relay …
```

Run `labmon --help` to list all subcommands; see the documentation table above for full details.

## Structure

```
labmon/__main__.py      CLI entrypoint: collect, render, check, serve, wait, service, host, worker, project, fleet, colab, overrides, borrow
labmon/config.py        Load/fill monitor.toml and hosts.toml (including [sched]); time formatting/parsing; locked host writes; PORT, STALE_S
labmon/storage.py       Validate named storage domains, host/pool refs, member dir bindings, work roots, shared mounts, and public roots
labmon/caps.py          Single host capability model (host_caps / caps_of_entry / host_runtime), FEATURE_NEEDS / supports, host_tags, CAP_PROFILES
labmon/link.py          Unified transport adapter (Link / SSHLink / AgentLink / PushLink / link_for / needs_lan / ensure_lan) calling worker/ops.py
labmon/util.py          Unified dashboard clock and offline test clock
labmon/state.py         State dir, JSON/JSONL I/O, and global snapshot
labmon/store.py         SQLite index, query, and backup for events, host logs, usage, and history
labmon/records.py       Write and query events, platform ops, and config changes (EVENT_KINDS / EVENT_CATS); dashboard-to-session tell/told
labmon/health.py        Alert hysteresis (alert_step), worker/resource alerts, link_step, container_step, lease_end, lease_due
labmon/lan.py           Persistent SSH helper and LAN check; parallel gather probing
labmon/probe.py         Project probe (stdlib only, Python 3.8+): GPU, cgroup, disk, custom checks, raw queue data
labmon/collect.py       Run probe -> unified snapshot (hosts/lanes/jobs/groups/alerts/history) -> render page.html
labmon/page.html        Project page template (page.css, page_js/*.js; standalone)
labmon/overview.py      Overview data (health, sched_view, occupancy); writes eta.json, sched.json, returned.json; renders overview.html
labmon/worker_history.py  Cross-host peak history and reset watermarks shared by standalone forwarding and Colab admission
labmon/overview.html    Overview template (asset: overview.css; exported standalone)
labmon/overview_js/     Frontend modules: core, app, account, colab, home, sched, project, storage, fleet, fleetops, fleetgrab
labmon/overview_js/help.js  Inline help tips and help drawer; lazy-loads docs/intro.html
labmon/types/           Type declarations for APIs and pages
labmon/common.js        Shared timeline, hints, requests, and background collection logic
labmon/serve.py         Dashboard HTTP server and collection loops; LAN & public entries with ROUTES permission table (docs/api.md)
labmon/users.py         Accounts, sessions, tokens, password hashing, rate limits, scopes, and filtered snapshots/records
labmon/deploy.py        In-server deploy receiver, active commit tracking, doc/traceback helpers
labmon/service.py       launchd (macOS) / systemd (Linux) management, service logging, desktop & mobile notifications
labmon/push.py          Bark/ntfy push notifications, personal URL allowlist validation (stdlib only; shared with watchdog)
labmon/announcements.py Manual announcements, maintenance/pause banners, scheduled push, and CLI notices
labmon/hostmaint.py     Host scheduling, draining, verification, and recovery (Windows tickets in winmaint.py and tools/win/)
labmon/maint.py         Scheduled dashboard maintenance (/healthz, health check, overview card)
labmon/projects.py      Project registration, config get/put/set, archive, and restore
labmon/projsync.py      Bidirectional monitor.toml sync (project push|pull, wait sync)
labmon/client.py        CLI transport, tokens, login, and updates (stops resending on ambiguous retry receipts)
labmon/dist.py          Build client wheel and install scripts from committed main files
labmon/api.py           Server-side handlers for CLI commands (borrow, return, overrides, worker, project init, check, read commands)
labmon/failures.py      Failed attempts, retry generations, legacy key migration, history cleanup, dual-channel receipts
labmon/waits.py         Server-side labmon wait: alerts, messages, job matching, long-poll /api/wait
labmon/lease.py         Primary/standby lease per worker_home (only primary triggers active ops; standby stays read-only)
labmon/backup.py        Cold backup/restore via sqlite3.backup() and hosts.toml (keeps 14, no secrets; migrates legacy JSONL backups)
labmon/hostcheck.py     WSL-hosted Windows health checks (updates, reboot, uptime, RAM, tunnel) and overview card
labmon/labmon_worker.py Server-side queue executor entrypoint (wraps labmon/worker/)
labmon/labmon_agent.py  Single-file outbound HTTPS agent (stdlib only, Python 3.8+) for NAT traversal without SSH ports
labmon/labmon_ephemeral.py  Thin HTTPS push client (stdlib only) for attach, Notebook track(), and colab relay
labmon/agent.py         Server-side outbound agent management (scoped tokens, heartbeats, long-poll ops, install commands)
labmon/exthost.py       Standalone external hosts (zero-private-key SSH / Agent, sharing, anti-lag limits, lease protection)
labmon/ephemeral.py     Colab and ephemeral host aggregation (registration, push heartbeats, 180s TTL, CU & Drive summaries)
labmon/colabpool.py     Compatibility facade for unified Colab pool imports
labmon/colab_pool/      Pool model, invite-confirmation membership, SQLite v9 queue, Drive sharing (sharing.py), auto-sync plans (drive_plan.py / sync.py), fair ordering, concurrency probe, rescue guard (guard.py), billing, Auto-Grab, warm leases, projection
labmon/queuectl.py      Unified queue CLI (new/ls/add/rm/move/par/kill/retry/log) and directory scope checks
labmon/worker/          Queue executor package (stdlib only, Python 3.8+): pure, osutil, ops, common, queue, disk, measure, keepalive, deps, sched, forecast, core, fit, cli
labmon/workerctl.py     Deploy, start, stop, register queues, and issue overrides over reused SSH connections
labmon/renew.py         Prepared renewal, auto-renewal, and post-renewal release
labmon/depchain.py      Downstream dependency stall notices (dep_blocked:)
labmon/borrow.py        Borrowing lab hosts: start worker, reserve headroom, deadline admission, auto-return
labmon/pool.py          GPU Pools: multi-pool isolation, shared queue stats, frozen offline claims, summaries, CLI layout
labmon/fleet.py         Lab fleet probing, classification, keepalive guard (fleet_guard.sh), and state files
labmon/fleetview.py     Fleet overview/detail data and labmon fleet status
labmon/fleetops.py      Background execution and progress for platform ops (check, renew, power, reassign, boot, borrow, Auto-Grab)
labmon/fleetgrab.py     Target-pool Auto-Grab state machine (grab.json), admission, standby pause, conflict checks
labmon/fleetboot.py     Boot parameters: people, resource pools, templates, ports
labmon/colab_auto_sync.py  Colab Provider auto 3-stage Drive sync, reconciliation, and rate limiting
labmon/colab_cli.py     Local Colab CLI wrapper with spacing, backoff retries, error classification, and system proxy
labmon/drive_oauth.py   Pure-Python Google Drive OAuth 2.0 (RFC 8252 + PKCE S256), client discovery, and dashboard team config
labmon/colab_drive.py   Short-lived Drive token provider, single-flight refresh, two-layer folder fence, quota & `labmon colab drive` CLI
labmon/colab_drive_setup.py Pure-Python Drive folder sharing & 3-stage auto-sync check (`drive-setup` and Provider checks)
labmon/colab_drive_sync.py Pure-stdlib Python 3.8+ Drive v3 sync, permissions, and 4-Pass Seqlock checkpoints (lazy-deployed)
labmon/colab_host.py    Local Colab Provider daemon (`labmon colab host`): long-poll, wake reconciliation, two-phase release, keepalive, caffeinate, idle upgrade, autostart
labmon/colab_host_guard.py  Connection generations, cancellation, wake/network supervision, on-demand caffeinate, half-offline stop
labmon/colab_vm_guard.py    Result-first dead-man watchdog (stdlib only, Python 3.8+, lazy-deployed)
labmon/colab_launch.py  Legacy Colab migration notices, session keepalive, and stop helpers
labmon/colab_relay.py   Local Colab relay for LAN-only dashboards without public entry
labmon/platform.py      SCM platform API wrapper (login, jobs, clone, stop, submit)
labmon/disk.py          Shared Drive: fetch worker scan indices, per-person usage/growth/cold data, low/burst alerts, owner attribution
labmon/fleet_probe.sh   Read-only lab fleet probe (bash, stdin)
labmon/fleet_guard.sh   Start/stop/restart registered keepalive guards on lab fleet hosts
tools/issue_watch.py    Coordinator watcher monitoring new Issues, reports, and untriaged triage nudges
tools/tx/               TX watchdog (labmon-watch.py), systemd unit, nginx, sshd, fail2ban templates
tools/wsl/              Reverse tunnel unit from dashboard host WSL to TX
tools/deploy.py         Deploy to dashboard and verify (local pull or remote git bundle via POST /api/admin/deploy)
```

Pages and alerts read only the unified snapshot ([docs/schema.md](docs/schema.md)) and stay project-agnostic.

**Adding a queue type** (e.g., pueue, task-spooler, Slurm) takes two steps:

1. Write `queue_<type>(spec) -> dict` in `probe.py` and register it in `QUEUE_ADAPTERS`.
2. Write `parse_<type>(raw, t) -> (lane, jobs)` in `collect.py` and register it in `QUEUE_PARSERS`.

ETAs, timelines, plan items, and alerts keep working unchanged.

**Existing queue type `gpu_queue`**: file-marker queue (`name|command` rows with trailing `est_min=N`; state dir holds `lock`, `current`, `<name>.done|.failed`, and `queue.log`; stdout prints `PROGRESS k/N` per [docs/worker.md](docs/worker.md#进度行)).

## Tests

```bash
python3.11 tests/run.py pre-pr        # Pre-PR check matching CI gates and ratchets (isolated env)
python3.11 tests/run.py --size all    # Full offline regression suite
```

Test layout is in [docs/workbench.md](docs/workbench.md#测试); contribution rules are in [AGENTS.md](AGENTS.md). CI runs the same suite on Linux.

## Contributing (PR only)

External contributors and lab collaborators participate via PR + Codex review — see [CONTRIBUTING.md](CONTRIBUTING.md) for fork/branch conventions, local offline checks, the 5 hard rules, review tips, and a prompt for your AI assistant. Maintainers handle merging and deployment. Internal maintainer workflows live in [AGENTS.md](AGENTS.md) and [docs/dev-workflow.md](docs/dev-workflow.md).
