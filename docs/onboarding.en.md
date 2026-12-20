# New member onboarding and AI setup guide

[中文](onboarding.md)

This guide is for lab members using labmon for the first time (no need to clone this repository) and admins creating accounts. All URLs, hostnames, and usernames shown here are synthetic examples.

## 1. What new members need from an admin

The dashboard copy (Overview **Getting started**, **Copy setup guide** beside the setup code, and Help **Quick start**) comes from `ONBOARD` in `overview_js/help.js` and matches the list below:

1. **Dashboard URL, username, and one-time setup code**: use the **LAN URL** for daily lab work (desktop dashboard, activation, sign-in, and CLI setup). Use the **public URL** only outside the lab on mobile devices to view progress, and add it to your Home Screen as a web app (iOS Safari: **Share → Add to Home Screen**; Android browser: menu → **Add to Home Screen / Install app**). The setup code is a single-use activation code (not your password), valid for 24 hours. Activate your account on the login page under **Activate with setup code** to set your personal password, then use that password for both browser sign-in and `labmon login`.
2. **Assigned servers or GPU Pools**: granted by an admin on the dashboard.
3. **SSH login for uploading code**: lab servers use a fixed SSH private key. If you do not have server SSH configured yet, an admin enables **Server SSH** (`Required — fixed key`) on your account and shares the key file privately. If SSH already works on your machine (default: `Not required — already configured`), keep using your existing connection.

Keep passwords, setup codes, tokens, and SSH private key contents to yourself — never paste them to an AI assistant (for SSH setup, provide only the local key file path and never let the AI read the key contents) or share them with others.

## 2. New member onboarding steps

1. **Sign in to the dashboard**: in the lab, open the **LAN URL** direct link sent by your admin (`/login?setup&name=<username>`, which selects **Activate with setup code** and prefills your username; on first visit to self-signed LAN HTTPS, click **Advanced → Proceed**). Enter the one-time setup code and choose a password (entering the setup code on the regular sign-in form or `labmon login` shows a hint instead of counting as a failed attempt). Outside the lab, use the **public URL** on mobile and add it to your Home Screen. Overview **Getting started** tracks 4 steps (compute assigned, CLI signed in, push notifications configured, first project registered) alongside your assigned pools and directory scope.
2. **Use an AI assistant (recommended)**:
   - After signing in, click **Copy AI onboarding prompt** on the Overview 4-step card or under **My account → Account & setup**, and paste it into your coding assistant (Claude Code, Codex, Antigravity, etc.).
   - The AI installs `labmon` and the bundled skill for your OS, then pauses so you can run `labmon login` yourself in a terminal (the CLI issues its own token — no need to create one on the Tokens page).
   - **Interactive SSH setup (included automatically only when an admin enabled Server SSH and assigned lab SSH hosts)**: the AI checks first whether the suggested alias or your existing SSH config already connects passwordlessly (skipping key setup if so). Otherwise it asks only for the local path to the fixed private key sent privately by your admin (**never generate a new key, paste key contents, or let the AI read/print the key file**). Existing keys under `~/.ssh/` stay in place (only dedicated keys in Downloads/temp move into `~/.ssh/`). It applies user-only permissions (`chmod 700/600` on macOS/Linux; `icacls` removing inheritance with read-only grant for you on native Windows PowerShell), writes `~/.ssh/config` (`ControlMaster` enabled on macOS/Linux; **never** on native Windows), and tests `ssh <alias> "echo ok"` (running `ssh-keygen -R` if a container renewal rotated the host key). When Server SSH is not required, this step is omitted.
   - One paper or research topic equals one project. The AI checks existing projects first per the [lab-experiments skill](../skills/lab-experiments/SKILL.md#first-time-setup-and-project-onboarding) and appends new experiments to the same project.
3. **Manual install without AI**: under **My account → Account & setup**, pick your OS and copy the one-line installer (dual-entry deployments include `--public-url` / `-PublicUrl` automatically; with self-signed LAN HTTPS, click **Download LAN CA certificate (ca.crt)** first and then run the command that already includes `--ca-file` / `-CaFile`). When Server SSH is enabled for lab SSH hosts, expand **Manual SSH commands** for platform-specific permission and `~/.ssh/config` commands. Without GitHub access, expand the offline fallback (`labmon-install.sh` on macOS/Linux, `powershell -ExecutionPolicy Bypass -File .\install.ps1 ...` on Windows). After installing, run `labmon login`; after installing a new AI client (including Cursor), run `labmon skill sync`.
4. **Configure mobile push notifications (optional)**: open **My account → Push notifications** and click **Set up push**:
   - **Bark (iOS)**: install Bark from the App Store and enter only the device key segment after the host (not the full URL). Optionally enter a 16/24/32-character AES encryption key matching the app's encryption setting.
   - **ntfy (Android / multi-platform)**: install ntfy, subscribe to a hard-to-guess topic name, and enter it (public `ntfy.sh` needs no access token).
   - **Per-category toggles and proactive session pushes**: choose only the categories you care about (toggles update without re-entering secrets). Click **Test push** to verify delivery (bypasses mute switches). Once configured, the page offers a one-click option to enable proactive pushes from agent sessions across all your projects.

## 3. What admins need to do

1. **Create accounts and grant access**: under **People & accounts**, register the member, create their account, choose **Server SSH** (`Not required — already configured` by default, or `Required — fixed key` if they still need the key), and issue a one-time setup code. Assign available hosts or GPU Pools (adjustable anytime under the member's **Access** section). Both the setup-code panel (reminding that setup codes are not passwords, and to send the fixed key privately when Server SSH is enabled) and the persistent **Setup guide** section in the member drawer offer a compact copy button containing the LAN (daily) and public (mobile outside the lab) direct activation links (`/login?setup&name=<username>`), assigned compute, `user_root_prefix` directory scope, AI prompt pointer, and security note. **Neither the persistent panel nor the guide text ever includes the setup code or private key**, so they can be shared separately or copied again anytime.
2. **Hand over the fixed SSH private key**: lab servers share a fixed SSH private key (members do not generate new keys). Send the file privately only to members marked `Required — fixed key` and remind them to save it locally and give the AI only its file path. **Never store private keys in the dashboard, setup guide, AI chats, Shared Drives, or cloud storage.**
3. **Dashboard entries and certificates** (see [deploy.md](deploy.md#看板服务的两个入口server)):
   - **Automatic dual-entry distribution**: once `[server]` sets both `lan_hosts` (e.g., `["192.0.2.10:8443"]`) and `public_url` (full URL, optionally with a reverse-proxy prefix like `"https://board.example.com/prefix"`; falls back to `public_hosts`), all AI prompts, setup guides, one-line installers, and offline `labmon-install.sh` include both LAN and public entries (`client.toml` lists LAN first, falling back to public).
   - **Certificate-free public entry**: intended for mobile progress checks outside the lab (add to Home Screen as a web app). Uses HTTPS + random path prefix + account sign-in with no client certificates required.
   - **LAN private CA certificate**: when `[server].ca_cert` is configured, signed-in LAN users click **Download LAN CA certificate (ca.crt)** (`GET /api/client/ca.crt`, ~1 KiB, no private key), and the one-line installer already passes `--ca-file "~/Downloads/labmon-ca.crt"` (Windows: `-CaFile "~\Downloads\labmon-ca.crt"`). Trust the same `ca.crt` in browsers visiting the LAN HTTPS entry.
   - **Public reverse-proxy prefix**: setting `public_url = "https://board.example.com/prefix"` eliminates manual prefix instructions; without it, download from the public entry or append the prefix to the public URL manually.

## 4. Prompt to paste to your AI assistant

The dashboard's **Copy AI onboarding prompt** button copies the text below (built by `aiOnboardPrompt` in `overview_js/account.js`; contains no password, setup code, or token; LAN entries also note downloading the local CA certificate when needed):

```text
Please install labmon on this computer and connect my current research topic (dashboard URL: <your-dashboard-url>):

1. Install: for this OS (macOS / Linux / Windows), install labmon from https://github.com/SmallSpider0/labmon-open into an isolated virtual environment, configure the dashboard URL above, and sync the lab-experiments skill. Verify `labmon --version` and `labmon skill status`.
2. Pause for my sign-in: ask me to run `labmon login` myself in a terminal. Never ask for dashboard passwords, setup codes, tokens, or SSH private key contents — I will not share them.
3. Connect project: after I sign in, read `SKILL.md` in the `lab-experiments` skill and run `labmon host list` to see my servers and GPU Pools, then connect the current topic per the skill. One paper or research topic equals one project — do not create a separate project for every experiment. First check whether I already have a project for this topic and reuse it with `--project <existing-id>` if so. Follow the skill for code upload and queueing; use my existing local SSH setup (never ask for or read private key contents). When asking me to confirm options, if this client has a clickable choice tool (e.g., Antigravity `ask_question`, Claude Code `AskUserQuestion`, Codex `request_user_input`), call it with the recommended option first instead of sending a long text list; fall back to brief numbered text only in plain-terminal CLIs.
4. Use labmon exclusively going forward: clean up old direct-SSH job scripts, `nohup`/`tmux` background runners, custom GPU keepalive scripts, and outdated docs in the project. Queue all future experiments via labmon per the skill instead of launching on GPUs directly. Run `labmon update` whenever the CLI or skill reports being outdated.
```

## 5. Common issues

- **Existing `client.toml`**: the installer never overwrites `~/.config/labmon/client.toml`; it writes `~/.config/labmon/client.toml.new` so you can merge dual entries and `ca` fields manually.
- **LAN certificate errors**: check that the LAN `[[servers]]` entry in `client.toml` points `ca` to `~/.config/labmon/ca/labmon-ca-*.crt`. If the server has no `[server].ca_cert` configured, ask an admin for `ca.crt` and follow the error message.
- **Route all runs through labmon**: after onboarding, stop launching jobs with `ssh <host> "nohup python train.py &"`, `tmux`, or custom GPU keepalive scripts so they do not conflict with worker fair-share scheduling and Auto-Grab guards. Manage queues via `labmon queue add/rm/move/par/new` and watch progress via `labmon wait`.
