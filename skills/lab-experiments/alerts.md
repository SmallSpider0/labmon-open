# 告警逐条怎么办

[SKILL.md](SKILL.md)「一套统一实验流程」的展开说明。完整触发条件见 [docs/workbench.md「告警」](../../docs/workbench.md#告警)。

收到 `labmon wait` 退出码 1 后，**先按原命令重新挂上 wait，再逐条当次闭环处置**。严禁通过 kill 在跑任务、改任务名或换 tag 绕开；凡属工具误报、参数缺口或被迫手动绕过，当次顺手补报 `labmon report`（[SKILL.md「主动提报」](SKILL.md#主动提报-labmon-问题与改进建议)）。

> **同键去重**：`labmon wait` 按告警键去重，窗口内不会因数值变化再次唤醒，收到即须当次核实闭环，勿跳过等下次。

## 看板页面上的改动

- `page:…`：维护者在看板改了项目状态。
  - `compute`：重跑 `labmon host list --project <id>` 核对可用算力；
  - `move`：新清单登记到指定主机；`rm`/`restore`：按需重登；`pause`：等恢复，勿乱改清单；
  - `config`：wait 已自动拉回本地 `monitor.toml`，随项目提交、不回滚。
- `sync_conflict:…`：两端均改了 `monitor.toml`。跑 `labmon project pull -c monitor.toml`（本地暂存 `.labmon/monitor.toml.mine`）合并后由 wait 自动推回。
- `sync_error:…`：本地 `monitor.toml` 语法错误，按报错修复。

## 任务

- `failed:<任务>`：先 `labmon status` 查退出码与日志尾行：
  - **OOM 被杀**：worker 已自动抬高同类估计，确认非程序错误后直接 `labmon queue retry` 重跑，不改 `vram=` 或换 tag。
  - **续租/换容器缺 `$LABMON_CACHE` 文件秒挂**：按 [lists.md](lists.md#文件放哪) 补 `needs=` 或命令开头幂等重建，再 `queue retry`。
  - **代码已瘦身但被旧峰值卡住**：执行 `labmon worker reset-hist <主机|pool|all> --project <id> (--tag <tag> | --name <前缀> | --all-tags)` 写水印（不删 `usage.jsonl`）。
  - **Colab 临时实例失败**：核对提示里的产物落盘位置（Google Drive 释放后保留 vs 容器本地盘销毁即丢失），确认是否先回传再释放。
- `cpu_low:<来源>:<类>`：核给少了。调大未开跑同类 `cpus=` 并确认代码读 `$LABMON_CPUS`；需锁单线程时显式设 `OMP_NUM_THREADS=1` 即可抑制。
- `cpu_high:<来源>:<类>`：声明 `cpus=` 远高于实测。worker 会随实测自动收敛；需立刻腾核可调小未开跑行 `cpus=`（前训练后 CPU 汇总不必拆行）。
- `ram_high:<来源>:<类>`：手写 `ram=` 远高于稳态实测。在跑任务不必停，及时下调或删去未开跑同类 `ram=`。
- `noprogress:<任务>:…`：超估时且无有效进度（`k > 0`），超时静默会按阶梯再次唤醒。查 `labmon status`：仍在跑则勿杀，给未开跑脚本补真实 `PROGRESS k/N`（禁假壳）；确认卡死则 `labmon queue kill`。
- `progress_skew:<车道>:<类>`：进度刻度与墙钟严重偏斜。在跑任务不必停，按 [lists.md「进度行」](lists.md#进度行必须) 将轻收尾/验证/导出折叠为 1–2 步，避免与重训练 1:1 拼接。
- `log_silent:<任务>:…`：日志长期无更新。确认卡死用 `labmon queue kill`；阶段性静默补进度行或调大 `log_silent_min`。
- `void:…`：独占被打扰作废或被借用方挤掉，worker 已自动重排，不手删 `.failed`。

## 车道与队首

- `gpu_idle:<主机>:…`：常驻机查停滞和依赖。多卡按任务整组判，窗口内同段 `PROGRESS` 步数增加可免报，首采或重复刷行不算。**按 CU/hr 计费的 Colab 临时实例**按费率收紧窗口并同步推给用户，有步进也报，先查 CPU 回退或 I/O 等待（`PHASE postprocess` 豁免细则见 [colab.md](colab.md)）；确认卡住或无需继续时，核对产物落盘位置（容器本地盘需先同步 Drive）后立即 `labmon colab stop -s <会话>` 止损。
- `lock_dead:<车道>:…`：worker 进程丢失（常为容器重启）。查 `labmon records --host <主机>`，按需执行 `labmon worker start <主机>` 拉起。
- `cpu:<车道>`：队首受 CPU 配额阻塞。提示“记账比实测多”时等回收；真不够则调小 `cpus=` 或换机，严禁填 `cpus=0`。
- `dep:<车道>:…`：前置失败则修好后 `labmon queue retry`；成环或写错则修 `after=`。
- `state_dir_dup:<状态目录>`：两条活跃清单共用同一 `QUEUE_STATE`，用 `labmon worker rm` 摘除多余登记或换独立状态目录。
- 推演提示“排不上/推不出开始时间”：调整资源参数或换可用主机，不干扰其他项目。

## 主机（统一告警键）

- `host_down:<主机>`（常驻 SSH / 仅出站 Agent）或 `host_down:<主机>:<实例>`（推模式临时实例失联，同时唤醒会话与用户）：
  - **SSH 主机**：查 `labmon records` 是否重启/续租；端口超时按[下方步骤](#ssh-端口超时)处理，其他持续失联交用户处理。
  - **仅出站 Agent 主机**：勿裸 SSH；查 `labmon records` 或请用户核对目标机网络与 `labmon-agent` 服务。
  - **推模式临时实例**：残留 `running` 已结转 `failed`。按提示核对云盘 checkpoint（若落在容器本地盘则已丢失），新实例挂载存储后 `--resume` 续跑（[colab.md](colab.md)）。
- `host_expiring:<主机>:…`：临近到期或时长上限：
  - **借来的主机**：借用到点或已点跑完就还，停止向该机追加任务。
  - **外租短租主机**：尽快回传核对产物，勿投跑不完的长任务，请用户外平台续租并 `labmon host edit --until`（退租则 `host return`）。
  - **推模式临时实例**：接近 24h 上限或预计越线，确认 checkpoint 原子同步至 Drive、勿开新任务并准备换实例。
- `task_lease:`：先重挂 `labmon wait`，再用 `labmon status` 核对清单、进度、预计剩余时间和本期截止。结束时间未知时查最近两次真实步进。核查共享盘最新有效断点，已验证能恢复就继续监控。尚不能恢复时及时告知用户中断风险，协商拆分或调整安排。不得擅自停任务或操作平台。
- `host_cut:<车道>:<主机>:…`：队首在截止前跑不完、不会放行。把未跑任务换到其他可用主机（或共享清单），或请用户延长约定/续租。
- `drain:<主机>:…`：主机排空中，等续租/归还完成或换机。
- `renew_ready:<主机>:<时刻>`：续租完成且排空解除，先重挂 wait 再恢复排任务。
- `disk_low:<主机>:<路径>`：磁盘/云盘余量低或触发本机盘磁盘闸门：
  1. 跑 `labmon disk` 查占用来源（严禁对共享盘或 Drive 跑 `du`/`find`）；
  2. 本机盘先 `labmon worker clean <主机> [--project <id>]` 预览，确认后 `--yes` 清理；云盘定向清旧 checkpoint；
  3. 仍不足则向用户列 `projects/` 大目录经确认后手动清理。
- `disk:<项目>` / `disk_person:<项目>` / `bigwrite:<任务>:<时刻>`：共享盘本项目增长过快、本人名下共享盘跨目录暴涨（同步至活跃项目会话）或单任务写共享盘过大。按以下标准动作当次闭环，**严禁无视告警继续把共享盘写满**：
  1. 先跑 `labmon disk` 与 `labmon disk --me` 定位大目录/大文件来源（严禁对共享盘跑 `du`/`find`）；
  2. 先暂停后续继续大写入的排队任务（`labmon pause` 或 `labmon queue rm` 未开跑大写入行），防共享盘继续恶化；
  3. 按来源给出可执行整改方案：**开源底座/公共数据集**迁至公共 `weights/`/`datasets/`（先查重、遵循防嵌套原子改名）；**可重算缓存**迁 `$LABMON_CACHE`（补 `needs=`）；**训完即评的大中间权重/probe/消融 checkpoint** 改写本机 `$LABMON_SCRATCH`（同任务评完仅回写指标与代表性权重并清理）；必须跨机中转的大数据补 `after=<下游>`、`gpus=0` 清理行；
  4. 清理旧结果或历史 checkpoint 前**先向用户列出路径与体积征询确认**，切勿私自删除用户产物。
- `idle:<主机>:<检查>`：GPU 持续空闲且 **GPU 空载保活**检查未通过。查阻塞任务、worker 状态与 `monitor.toml` 过时主机检查。
- `throttle:<主机>:<起点>`：容器 CPU 持续限流。排查写死超额线程数，改为遵循 `$LABMON_CPUS`。
- `shm_small:<主机>`：多卡任务容器 `/dev/shm < 2 GiB` 易 `SIGBUS`，调大 `--shm-size` 或设 `NCCL_SHM_DISABLE=1`。
- `returned_unfinished:<车道>:…`：主机已归还但队列未跑完，将清单重新登记到其他可用主机。

### SSH 端口超时

1. `ping` 通但 SSH 端口 TCP 连接超时、丢包时，先查是否短时间建连过密。实验室和平台容器的映射端口常按源 IP 限流，通常约 10 分钟自动恢复。**立即停止对该入口的一切 SSH 重试，静默 10–15 分钟**，再按[长连接规则](SKILL.md#红线)只连一次验证。先别断定缺防火墙白名单或索要跳板机。
2. 共有池只有一台入口受限时，冷却期间可用 `labmon host list` 查同池其他已获授权的在线 SSH 入口。确认共享盘目录互通后，经另一台用单条长连接打包上传到原项目目录，无需等原入口恢复。
3. 只有静默满 15 分钟后验证仍超时，或跨网段、未频繁建连的新终端也无法连通，才请管理员排查网络 ACL 或端口映射。

## 借用与临时实例专用告警

- `borrow:<主机>:<时刻>`：借卡成功，可按需使用（同盘共享清单自动代领，调大 `par` 即可）。
- `borrow_back:<主机>:…`：对方正在占用资源，暂不放新任务，在跑的照常跑完。
- `borrow_done:<主机>:<时刻>`：借用已归还，将未完成任务迁至其他可用主机。
- `ephemeral_unmonitored:<账号>:<时刻>`：Colab 活跃实例多于看板在线实例。核对各会话：本会话在跑用 `labmon colab relay -s <会话> --pid <PID> --project <项目> --job <任务>` 补挂，不用立刻 `labmon colab stop -s <会话>` 止损，非本会话先问用户；处理完跑 `labmon colab sync`。
- `colab_budget:<账号>:<short|low|short+low>`：CU 撑不到在跑结束或余额偏低。先落 checkpoint 到 Drive、停加任务、看 `labmon status` 额度段通知用户充值或停不急实例，充值后 `labmon colab sync`。
- `ephemeral_dup:<项目>:<任务>`：多台临时实例同时跑同一 `job_id`，立即停多余实例防互写覆盖。

## 并行与多台一起跑

- `dep_blocked:<项目>:<上游主机>:<上游任务>`：上游滞留而其他可用主机空着。照告警命令将上游拆进共享清单（`domain` 或 `pool[:<id>]`）；上游很快恢复或跨机拷数据太贵时可不挪并向用户说明。
- `par:<项目>:<车道>:<当前 par>`：窗口已满且主机还能放行，照提示命令 `labmon queue par` 调大并行数。
- `no_work:<起点>`：队列全部跑完，无待办任务（若此时未挂 `labmon wait` 且会话未领走，看板会立即升级推送项目主人；其余未领走会话告警亦同理升级）。

## 看板自身

- `collector_stale`：看板采集停止，通知维护者检查服务。
- `skill_updated`：客户端与配套 skill 已更新。闭环顺序：① 先重挂 `labmon wait`；② **继续任何操作前按告警完整路径立即重读全部变更文件（尤其 `SKILL.md`「红线」节）**；③ 对照新规核对在跑与待提交清单。
- `server_unreachable`：连看板持续失败 1 小时，通知用户并立即重挂 wait。
- `server_back`：连接恢复，重挂 wait 后用 `labmon status` 与 `labmon check` 核对断网期间状态。
