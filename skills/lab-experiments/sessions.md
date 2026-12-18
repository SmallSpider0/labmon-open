# 在各客户端（Antigravity、Codex 与 Claude）中持续等实验

共用 [SKILL.md](SKILL.md) 流程与规则，各客户端挂 `labmon wait` 的方式差异如下：

收到长排队空卡提示时，保持 `wait` 运行。先核对目标主机或池的环境和数据。已就绪且值得改投时，确认原任务仍在排队，撤单成功后再改投。否则忽略提示，继续等。
## Antigravity

1. 项目目录执行 `labmon wait -c monitor.toml`（等指定任务加 `--job 名称`），用 `run_command` 设 `WaitMsBeforeAsync` 转后台并记任务 ID。
2. 后台运行时系统响应式唤醒，无需轮询；收到完成通知后读输出与退出码处理。

## Codex

1. 项目目录用 `exec_command` 跑 `labmon wait -c monitor.toml [--job 名称]`，记 `session_id`。
2. 用 `write_stdin` 向同一 session 发空串等待（如 30–60 秒），长轮询同一进程，不新建进程、不 SSH 查状态。
3. 若经 `functions.exec` 包装：外层 cell ID 用 `functions.wait`，内层 session ID 用 `write_stdin`，不混用。

## Claude Code

作为后台任务启动 `labmon wait` 并记任务 ID，收到完成通知后读输出与退出码处理。

## 退出后做什么

- **退出码 1（新告警）**：含 `archived` 说明项目已归档，结束监听即可。其余**先按原命令重挂 wait（保留 `--job`），再按 [alerts.md](alerts.md) 当次逐条闭环**（遇 `skill_updated` 先重挂 wait，继续操作前按路径重读全部变更文件再核对清单）。
- **退出码 0 / 4（所等任务结束）**：0 全成功，4 有失败或异常退出，核对日志与输出后结束等待。
- **退出码 3（配置、登录或冲突）**：提示已有其他会话持有 wait 时不再挂（改用 `labmon status` 只读查看）；确需接管才加 `--take`。
- **退出码 5（客户端需更新）**：由实验会话自主运行 `labmon update`；更新后若提示 skill 变更，先重挂 wait 并按完整路径重读变更文件后再继续。源码（git）安装 `labmon update` 退 3 属正常，在源码仓 git 更新；更新失败再通知用户。平时任意 `labmon` 命令 stderr 报版本/skill 落后也可择机 `labmon update`。

> **严禁管道过滤**：不得对 `labmon wait` 输出加管道（如 `2>&1 | grep`），否则掩盖真实退出码并可能触发 SIGPIPE；直接读输出或重定向到文件。

> **勿用非 shell 脚本嵌套启动**：不要用 `python`/`node` 等非 shell 进程嵌套拉起 `labmon wait`，否则未设 `LABMON_SESSION` 时每次重挂会被误判为另一会话触发 409 与 `wait_dup:`。直接以客户端后台命令独立运行（**会话/连接保活** `labmon colab keepalive` 另起独立后台任务）；确需脚本编排时透传固定 `LABMON_SESSION`。

- 一个项目仅一个会话挂 wait；主会话（讨论、写作、审查）只用 `labmon status` 查看；交接时接管方带 `--take` 启动后再停原会话。
- 断网自动退避，恢复报 `server_back`；失联满 1 小时报 `server_unreachable` 退出，通知用户并重挂。

## 压缩、续接与交接

交接记录里写清项目目录、wait 命令（含 `--job`）、未处理事件与任务 ID。续接先核后台进程避免双重监听，用 `labmon status` 和 `labmon check` 补看期间变更。
