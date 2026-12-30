# 部署到常驻机

本文使用 `dashboard-host` 和 `TX` 表示常驻看板主机与反向代理主机，均为示例名称。按自己的主机与网络配置部署。

## 装看板服务（Linux：systemd）

`labmon service` 在 Linux 上写 systemd 用户单元 `~/.config/systemd/user/labmon.service`（macOS 上为 launchd），命令与参数一致：

- 单元：`Restart=always`、`RestartSec=30`（挂了 30 秒后拉起），标准输出与错误追加到服务日志 `<状态根>/labmon.log`（缺省 `~/.local/state/labmon/labmon.log`，要 systemd ≥ 240），`WantedBy=default.target`。默认写入 `Environment=MALLOC_ARENA_MAX=2`，限制 Linux glibc `ptmalloc2` 多线程 arena 上限，防止看板长跑后匿名内存碎片膨胀；已有 Linux 部署升级后跑一次 `labmon service install`（不带参数即保留原端口与采集间隔重写单元并重启；旧单元缺失时 `labmon service status` 会提示），如需自定义值建议用 `systemctl --user edit labmon.service` 写 drop-in 覆盖。此外，看板进程在 Linux glibc 环境下会在工作台采集空闲间隔自动按 300 秒节流调用 `malloc_trim(0)` 归还空页（`VmRSS ≥ 256 MiB` 时先做一次 `gc.collect()`；非 Linux / musl 静默跳过）。
- 装时 `daemon-reload`、`enable`、`restart`；`labmon service stop` 是 `disable --now` 再删单元。服务参数（端口、公网端口、采集间隔）就存在单元的 `ExecStart=` 里，`labmon service status` 读回来；项目不在参数里，看板服务按登记加载（[workbench.md「项目登记与配置」](workbench.md#项目登记与配置)）。
- 开机自启要这个账号开了 linger（没人登录时用户的 systemd 也起）：`service install` 先看、没开就试 `loginctl enable-linger`，没权限时打一句让维护者跑 `sudo loginctl enable-linger <账号>`。

端口不用缺省的 8765（原因与配置见下文[「看板服务的两个入口」](#看板服务的两个入口server)）。项目在各自目录里通过 `labmon project push` 登记：

```bash
labmon service install --port 8443 --public-port <没人占的端口>
labmon service status            # 状态、登记的项目、入口、日志位置；没开 linger 的会提示
```

## 平台密码

平台密码与平台登录令牌是“秘密”（`platform.secret`）：macOS 存钥匙串（服务名 `labmon-platform`、`labmon-platform-token`，已有的条目接着用），Linux 存 600 权限的文件 `~/.config/labmon/secrets/<种类>/<账号>`（目录 700）。

密码只由维护者在看板服务那台机器上亲手放一次，输入不回显、不进命令行参数：

```bash
labmon secret set platform [--user 账号]   # 账号缺省取主机清单里的平台账号；输两遍
labmon secret rm platform [--user 账号]    # 删掉（连同存着的平台登录令牌）
```

代码只经 `platform.password` 取（平台操作登录时，RSA 加密后只发给平台），不打印、不写日志；没放过时平台操作停在登录那一步，说清要跑这条命令。

## 部署

部署脚本 `tools/deploy.py` 在笔记本的主 checkout 里跑，两种模式（[AGENTS.md「部署到本机看板」](../AGENTS.md#部署到本机看板)）：

- **本机模式**（缺省，搬家前一直用它；现在只在主回退到笔记本时用：没有 `deploy.toml`、不给 `--to`）：看板服务就在这台，拉取主 checkout，重启前通过内网部署接口登记意图，再调用服务管理器并核对日志。登记未获确认时不发重启命令。
- **远端模式**：写了 `~/.config/labmon/deploy.toml` 或给了 `--to` 时。脚本不 ssh：确认本地 main 与 `origin/main` 一致，按服务端 checkout 现在的提交打增量 git bundle（服务端的提交本地没有就打整份），经 `POST /api/admin/deploy` 传过去；服务端校验、快进，改了代码的等平台操作做完后自己重启（[api.md「部署接口」](api.md#部署接口)）。脚本等 `GET /api/me` 报出新提交，采集两次（响应体未收全时，该次采集重试一次），改了 worker 的逐台 `POST /api/worker/start`，核对与本机模式同一套（平台操作与日志摘要 读 `GET /api/admin/deploy`）。

上次已拉取代码但重启失败时，两种模式都按在跑的提交补上重启。重启未确认时保留待更新的 worker，暂缓拉起。

两种模式核对前都先等结果落地：最后一次采集后，快照早于采集请求（采集超时）、或拉起成功的主机状态不晚于各自拉起时刻（新 worker 还没写出第一份），就每 10 秒再带 `fresh` 采一次，最多等 2 分钟（`SETTLE_S`）；等不到照样核对，由核对报没过。

服务核对通过且本次有 `labmon/` 或 `skills/` 改动时（纯文档、测试、工具变动不打扰），脚本会自动调用 `POST /api/deploy/tell` 经 `records.tell` 向所有未归档的活跃项目发一条简短部署提示（含目标 commit、最多 5 条提交摘要、是否重启看板/更新 worker/更新 skill 或 CLI）。不含 `skills/` 改动的广播标记为 `quiet=true`，在 `labmon wait` 中直接打印并继续等待而不触发退出码 1；含 `skills/` 改动时（`skills/lab-experiments/` 会列出具体变更相对文件并提醒重读）仍立即以退出码 1 唤醒。支持 `--no-notify` 关闭或 `--tell <项目>` 定向通知，通知失败仅打警告、不影响已成功的部署退出码。

服务核对通过后（不论有没有新提交、带不带 `--no-notify`），脚本另调 `POST /api/report/deployed`，把拉代码之前已标为已修复的问题报告推进为已部署并静默通知项目会话，结论里多一行「问题报告」写推进了几份、还有几份待处理、其中超过 2 天几份；未分诊报告列出编号和挂起分钟数。超过 15 分钟退出 1，不影响本次会话通知。先执行 `labmon report triage` 再核对，或用 `--allow-pending-reports` 单独放行。已推进的回执不回退。接口失败只写一行、不改退出码（[api.md「问题报告」](api.md#问题报告)）。

```toml
# ~/.config/labmon/deploy.toml（笔记本上，远端部署配置）
url = "https://<dashboard-host 内网 IP>:8443/"
ca = "~/.config/labmon/ca.crt"     # 内网入口证书的 CA（下面「看板服务的两个入口」那个小 CA 的 ca.crt）：只信它，不看主机名
```

部署令牌照旧是 `~/.config/labmon/deploy.token`（看板服务那台上的管理员建的 `deploy` 令牌）。

常驻机上那份 checkout 只放 main、不 pull GitHub（它没有 GitHub 的凭据）：第一次从笔记本带过去的 bundle 克隆，之后只收部署脚本传来的 bundle。

```bash
# 笔记本：
git -C <主 checkout> bundle create /tmp/labmon-main.bundle main
# 拷到常驻机后：
git clone -b main /tmp/labmon-main.bundle ~/labmon && git -C ~/labmon remote remove origin
```

### 手工部署（脚本跑不了时）

部署脚本本身出错、跑不了时，部署 agent 照这里手工走七步（谁做、怎么派见 [AGENTS.md「部署到本机看板」](../AGENTS.md#部署到本机看板)）。脚本做的是同一件事（第 1–5、7 步），判断（哪些文件不用重启、核对的门槛）照这里写的。
看板需要登录：下面的 `curl` 都带部署令牌（`-H "Authorization: Bearer $(cat ~/.config/labmon/deploy.token)"`）。

看板服务那份 checkout 前进本身就是部署的一部分（远端模式是 dashboard-host 上的 `~/labmon` 快进：它只放 main、不连 GitHub，只收部署传来的 bundle；本机模式是主 checkout 的 `git pull`）：
后台导出与 HTTP 渲染共用 `web_assets` 的资源快照，2 秒复检窗口到期后首次访问时检查源文件，有变化才重建。续租收尾、借用、看板自动拉起与 `POST /api/worker/start` 推送新 worker（`workerctl.committed` 读取该 checkout 的 main）。
所以前进之前先确认没有平台操作，前进之后紧接着重启，中间不停（远端模式下服务端收 bundle 时自己查、自己等）。下面的命令先设好这两个（本机模式括号里写了不同处）：

```bash
URL=https://<dashboard-host 内网 IP>:8443   # deploy.toml 的 url，不带末尾的 /（本机模式：http://127.0.0.1:8765）
C=(--cacert ~/.config/labmon/ca.crt -H "Authorization: Bearer $(cat ~/.config/labmon/deploy.token)")   # 本机模式不要 --cacert 那一项
```

1. 确认没有进行中的平台操作：`curl -s "${C[@]}" "$URL/api/admin/deploy"` 的 `busy` 为空（本机模式：`fleetops.busy()`，或 `"$URL/fleet/op.json"` 的 `op.active`），有就等它结束再更新代码。
2. 更新代码：主 checkout 里 `git pull --ff-only`，确认 `main` 与 `origin/main` 一致（只部署推到 GitHub 的 main）；再从第 1 步回话的 `head`（dashboard-host 那份 checkout 现在的提交）到 main 打 bundle 传上去。
   回话的 `commits`、`files`、`restart` 是这次带上去的提交、改了哪些文件、要不要重启；不部署时回 409 与原因（不是快进、它那份 checkout 有改动、平台操作在做）。本机模式只做 `git pull --ff-only`。
   ```bash
   git bundle create /tmp/labmon-deploy.bundle <head>..main
   python3 -c 'import base64,json,sys; print(json.dumps({"bundle": base64.b64encode(open(sys.argv[1],"rb").read()).decode()}))' /tmp/labmon-deploy.bundle > /tmp/labmon-deploy.json
   curl -s "${C[@]}" -X POST -H 'Content-Type: application/json' --data-binary @/tmp/labmon-deploy.json "$URL/api/admin/deploy"
   ```
3. 重启服务。只动了文档、测试或工具时不重启：改的文件全在 `*.md`、`docs/`、`skills/`、`.github/`、`tests/`、`tools/` 里才算（`deploy.is_doc`；看板服务与 worker 都不 import 这些；`labmon/*.html`、`labmon/*.js`、`labmon/overview_js/*.js` 与 `labmon/page_js/*.js` 是页面模板，不算）。
   这时第 3、4 步跳过，第 1、6、7 步照做（核对清单里“快照时刻晚于第 4、5 步”这条不用看），在部署报告里写明。
   远端模式由服务端自己重启（等平台操作做完再交给 systemd）：等 `curl -s "${C[@]}" "$URL/api/me"` 的 `commit` 是新提交、`started` 变了。本机模式：`git diff --stat ORIG_HEAD HEAD` 看改了哪些文件，要重启的 `labmon service restart`。
4. `curl -s "${C[@]}" -X POST -H 'Content-Type: application/json' -d '{}' "$URL/collect?fresh"` 两次（看板只认带 JSON 类型与登录态的 POST）。页面在采集时才按模板重新生成；带 `fresh` 才不被 10 秒的节流挡掉，等请求之后开始的那一轮做完。
5. 改了 worker（`labmon/labmon_worker.py` 或 `labmon/worker/`）时，跳过已停用和临时主机。共用同一 `worker_home` 的主机按清单顺序逐台推送、交接和验收。不同共享域和独立机最多并行四组，独立机路径相同也分组。共享域不明时，所有可能共享的主机串行。`--serial-workers` 让全部主机按原顺序串行。逐台记录拉起时刻，单机失败继续，留待下次补推。随后再 `POST /collect?fresh`，核对成功主机各自的新状态。
   部署的是看板那份 checkout 里 main 上已提交的版本（`workerctl.committed` / `worker_bundle`），分支上没合并的、工作区里没提交的都不会带上去。
6. 这次带上去的提交改了 `docs/workflow.html` 或 `docs/intro.html` 的，按[流程总览](../AGENTS.md#流程总览)、[项目介绍页](../AGENTS.md#项目介绍页)核对随源码分发的 HTML 文档（脚本不做，结论里点名）。
7. 按下面的清单核对。

### 部署后的核对

脚本核对通过返回 0，动手前停止返回 2。发版后核对失败返回 1，不发成功通知、不推进报告。若重启涉及新提交，脚本会提示在回退分支执行 `git revert --no-edit <旧提交>..<新提交>`。核准范围并合入 `origin/main` 后，在主 checkout 重跑 `python3.11 -I tools/deploy.py`，沿用原远端参数。脚本不会自动回退。

- 没有进行中的平台操作。本机从重启前的日志偏移读起，未重启时从拉取前读起。远端比对 `GET /api/admin/deploy` 的 `started`、`tracebacks` 和 `crash_errors`。同一进程按次数扣除旧记录，重启后只看新进程。旧服务仅能核对 Traceback。新增 Traceback 即失败。
- **推演**。从 `/overview.json` 的 `hosts[].status.todo[].n` 扣除在跑、已认领、冻结和待核验的任务，结合等待行、池队列、项目车道、分组及调度计数核对。全部因暂停、无消费池、规格或时长限制等受阻时允许没有排期。仍有未受阻任务时，`occ` 须有尚未结束的 `st=plan` 块，或由 `occ_plan_more` 和 `occ_plan_end` 确认窗口外还有排期。远景也认 `hosts[].status.plan.aggregate` 中有完成量的桶或有完成时刻的项目。运行块、空车道和全部溢出的积压不算排期。
- **新增异常**。按看板时钟从拉取前查 `GET /records.json?scope=all&view=all&since=…`，只计晚于起点的记录，同秒不计。排除人工提醒、报告、推送正文和命令回显。事件或服务日志出现 `NameError`、`ImportError`、`SyntaxError` 等异常，或任意 60 秒内新增至少 3 条 `reconcile_hold`，核对失败。记录最多读 4 页，读取不全也报失败。只输出异常类型和计数。

- 各主机的 worker 在写状态：按 `overview.json` 看，不只看拉起命令的输出（避免远端拉起退出码为 0 但 worker 启动即崩被漏掉）。
  ```bash
  curl -s "${C[@]}" "$URL/overview.json" | python3 -c 'import json,sys,time; d=json.load(sys.stdin); hm=lambda t: time.strftime("%H:%M:%S", time.localtime(t)) if t else "—"; print("快照", hm(d.get("generated"))); [print(h["id"], "ephemeral" if h.get("ephemeral") else "", h.get("worker_up"), round(h.get("age") or -1), hm((h.get("status") or {}).get("t")), h.get("stopped") or ("released" if h.get("released") else ""), h.get("error") or "") for h in d["hosts"]]'
  ```
  快照时刻晚于第 4、5 步；在用的常驻主机 `worker_up` 为真、`age`（距状态里的 `t`）不超过 90 秒；`worker stop` 过、已归还的除外。推模式临时主机（`ephemeral`）短生命周期且不由看板拉起，若已释放（`released`）或心跳超时/未在线仅提示、不阻断常驻部署验收与 `deploy/tell` 广播（在线的正常显示）。
  跑了 `worker start` 的，打印出的 `t` 要晚于拉起的时刻。
- 页面渲染不报错：脚本把看板上的工作台（`/`、`overview.json`、`records.json`）、各项目页及其外链的带哈希静态资源（`/assets/<name>`）下载下来，用 `tests/pages/smoke.js`（同时兼容离线单文件内联与 HTTP 外链静态资源）在 node 里装进 `tests/pages` 的 DOM 桩，
  按路由渲染（`#/`、`#/hosts` 及其选项卡、每台主机、`#/disk`、`#/people`、`#/log`、每台组内服务器的抽屉、每个项目页），不抛异常、文字里不漏 NaN/undefined/Infinity
  （任务日志原文里本来就有的不算，看结论附的上下文判断）。手工时在内置浏览器里打开 `#/`、`#/hosts`、`#/hosts/scm`、`#/hosts/custom`、`#/hosts/colab`、`#/disk`、`#/people`、`#/host/<id>`、`#/p/<id>`，`read_console_messages` 没有报错。
- 改了页面模板（`labmon/*.html`、`labmon/*.js`、`labmon/overview_js/*.js` 与 `labmon/page_js/*.js`，`deploy.is_page`）的，另在内置浏览器里打开真看板核对改动处，按[清理规则](../AGENTS.md#怎么测)关掉自己开的标签，并在部署报告里写明结果。没改页面的批不用开浏览器。
  内网入口用的是 labmon 自签 CA 签的证书：桌面应用所在的电脑要先信任这个 CA（`~/.config/labmon/ca.crt`），否则内置浏览器打不开；没信任时在部署报告里写明没看，以部署脚本的冒烟检查（上一条）为准。

## 看板服务所在机的体检

体检本身怎么判、页面上怎么显示见 [workbench.md「看板服务所在机的体检」](workbench.md#看板服务所在机的体检)。服务跑在 WSL 里就自动启用，不用配置。装好服务后由维护者在 dashboard-host 上核对：

1. 以服务账号在 WSL 里跑 `labmon hostcheck`，看“待装更新”一行：
   - 写着“N 个（安全更新 M 个），离线搜索 …”：服务账号能做离线搜索，不用做第 2 步；
   - 写着“读不了”、出错是拒绝访问一类：服务账号做不了离线搜索，做第 2 步。
   - “开机”“Windows 内存”读不了的，多半是 interop 没开或 `powershell.exe` 不在缺省位置（`/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe`），原因写在“出错”一行。
2. （只在第 1 步读不出更新时）在 Windows 上用“以管理员身份运行”的 PowerShell 跑仓库里的 `tools/win/install-wu-task.ps1`（与 `labmon-wu.ps1` 放在同一目录）：
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File install-wu-task.ps1
   ```
   它把 `labmon-wu.ps1` 拷到 `C:\ProgramData\labmon\`（只许 SYSTEM 与管理员改、普通用户只读），建计划任务 `labmon-wu`（SYSTEM，开机时与每 6 小时，写 `C:\ProgramData\labmon\wu.json`）并马上跑一次。
   那个目录已经在、却不是 SYSTEM 或管理员建的（或里面有别人的文件、子目录、链接）时它报错停下：普通用户先建的目录，所有者能把权限改回来、换掉 SYSTEM 要跑的脚本。照提示看清里面是什么、删掉再跑。
   一两分钟后再跑 `labmon hostcheck`，“待装更新”一行写“来自计划任务”。改了 `labmon-wu.ps1` 后再跑一次安装脚本就是更新；卸载是 `Unregister-ScheduledTask labmon-wu` 并删掉那个目录。
3. 把 Windows 更新改成通知后手动装以后，卡上“更新方式”一格写“手动装”；还是“自动装”（标黄）说明组策略没生效。
4. 隧道单元 `labmon-tunnel.service` 装好（[下文](#tx公网入口与看门狗)）之前，“隧道”一格写“没装”，不报。

装更新、重启都在白天做的话会收到体检提醒（如隧道断了 15 分钟以上）：先开[计划维护](#计划维护)。

## 命名存储域

在 `hosts.toml` 集中声明已经挂载的共享盘。项目的 `monitor.toml` 只按主机 ID 引用。

```toml
[storage.shared01]
root = "/data/shared"
worker_home = "/data/shared/meta"  # 可省略，默认用 /data/shared/labmon

[storage.archive]
root = "/data/archive"

[[hosts]]
id = "gpu01"
ssh = "gpu01"
storage = "shared01"
read_storage = ["archive"]
local_dir = "/tmp/jobs"

[[hosts]]
id = "gpu02"
ssh = "gpu02"
storage = "shared01"
```

两台主机的工作根都是 `/data/shared`，共用 `/data/shared/meta`。只有 `gpu01` 还可读 `/data/archive`。按以下规则检查配置。

- 域 ID 用英文字母开头，最多 32 位，可含英文字母、数字、下划线和短横线。`root` 必填，和 `worker_home` 一样须为绝对路径，禁用 `..`、系统根目录和敏感目录。
- `storage` 指向主域，自动设为共享主机。省略 `data_root`、`shared` 和 `standalone`。主机若保留 `worker_home`，须与域设置一致。一个算力池内不能引用多个主域。
- `read_storage` 填已定义的附加域 ID 列表。主根在前，附加根按声明顺序去重。`local_dir` 不能等于或位于任一挂载点内。只读权限由系统挂载保证，labmon 不更改挂载。
- 旧主机可继续使用 `shared` 和 `data_root`，独立机和 Colab 无需改动。写回主机清单时先校验，推导字段不写入文件。项目热加载失败会保留上次有效配置，修正后自动重读。

### 迁移前只读核查

`labmon disk migrate-preview` 读取本机主机清单和成员绑定，列出配置诊断、新增域的 TOML 片段和逐机对照。指定 `--hosts PATH` 后只读该清单，可用 `--owners PATH` 补充离线绑定副本。加 `--json` 输出结构化结果。命令不联网、不改配置、不移动文件。

旧式 `shared` 挂载优先，顶层 `shared_root` 只作缺少挂载时的线索。逐机确认同路径是否同盘、附加挂载、工作目录与租约。共用容器账号不能证明项目归属，绑定仅检查记录结构和冲突，账号代次另行核对。

加 `--scan-root PATH` 才检查本地共享盘副本，多域时用 `--domain ID` 选盘。跳过公共资源、当前和建议的 `worker_home` 所在的一级目录，以及成员的标准 `projects` 子树。成员主目录和别名也不能占用这些 worker 保留目录。对裸目录、旧工作区和成员目录下的其他目录递归检查元数据，不跟随链接。发现虚拟环境或绝对路径链接时禁止直接 mv，建议只读保留或重建。其余目录仍须人工核对归属和依赖。

### 成员目录绑定

`overview/fleet/disk/owners.json` 中的 `storage.<域 ID>.members.<账号>` 保存个人目录。账号键用小写，目录保留原始大小写。每条记录含主目录 `primary`、可省略的历史目录列表 `aliases` 和账号代次 `uid`。新账号建号时生成代次，旧账号首次绑定时补齐。重置口令不换代次。

内部维护入口要求主节点租约和已登录的管理员身份 `who`（含 `admin` 作用域），没有新增 HTTP 接口。以下操作只改绑定记录，不移动或删除磁盘上的文件。

```python
# 确认或整组替换。更换主目录时，把需要继续访问的旧目录列入别名。
disk.set_member_dirs("alice", "shared01", "AliceLab", ["AliceOld"], who=who)
# 解绑整组目录。删号或移除域配置后仍可按原账号和域 ID 解绑。
disk.set_member_dirs("alice", "shared01", None, who=who)
```

- 主目录和别名都须为单个非隐藏目录名。拒绝首尾空白、尾点、连续两点、路径分隔符、Windows 设备名和非法字符。保留 `envs`、`datasets`、`weights`、`labmon`、`users`、`projects`、`archive` 及本域工作程序目录所在的一级目录。同域内忽略大小写和 Unicode 等价写法检查重名。
- `disk.member_dirs("alice", "shared01")` 也接受主机配置或快照。返回的 `primary` 是新建首选，`allowed` 是已确认目录元组。上例绑定后分别为 `AliceLab` 和 `("AliceLab", "AliceOld")`，来源 `source` 为 `bound`。附加只读域不参与主域解析。
- 无绑定时，唯一候选标为 `discovered`。只采信根路径匹配且扫描主机在当前配置中以该域为主存储域的快照。旧计量表没有域 ID，多域下须由同域扫描确认目录存在。没有候选且无冲突时，以小写账号名作为候选，标为 `new`。这两种来源的 `allowed` 均为空。多候选、目录冲突、代次缺失或不符的绑定会报错，请管理员重新确认。
- `disk.settings(domain_id="shared01")` 用有效绑定补齐目录的计量归属，显式计量设置优先。修改归属或提醒线会保留绑定。计量归属不会扩展已绑定账号的访问范围。
- 删号保留目录绑定。建同名账号前，先核对提示中的域和目录，完成迁移或解绑。即使同秒建号，新账号也不能使用前一代的绑定。

### 项目目录

标准布局无需填写 `user_root_prefix`。新建项目和清单时，管理员也要使用本人目录。管理员在命名共享盘或公共独立机上代管已登记的清单时，按项目主人的目录校验。个人机的共享权限不变。

| 主机 | 新项目目录 | 已有项目 |
|---|---|---|
| 命名共享盘 | `<主域根>/<primary>/projects/<项目>` | 已确认的别名可继续操作旧清单。新建清单和新登记使用主目录 |
| 公共独立机 | `<data_root>/users/<小写账号>/projects/<项目>` | 本人项目在本机仍有有效登记的旧 `<data_root>/projects/<项目>` 可原地使用 |
| 个人独立机 | 与公共独立机相同 | 机主可用已登记的旧根，开启 `allow_outside_root` 后还可原地运行已有工作区。访客只能用自己的目录 |

切换共享盘前先核实每人的主目录、历史别名与账号代次。切换后不再允许用共享根、公共资源目录、个人根或 `projects` 本身作为清单根。旧式共享盘仍按[旧配置规则](fleet.md#算力池)解析。配置变更不会搬动文件。

## 向普通用户开放主机

可选的 `[server].min_client_commit` 设定最低客户端版本。默认不开启。启用时填完整的 40 位小写提交号，且必须是看板运行提交或其祖先，重启后生效。先在人员详情的「账号与权限」确认客户端已更新，再抬高门槛。看板仍提供登录和下载更新入口。

普通用户通过远端 SSH 主机登记任务。升级后，管理员在开放的主机上用 `labmon worker start <主机>` 更新 worker，再开放普通用户的登记操作。旧 worker 无法核对登记归属，普通用户的登记增删、搬动和归档会被拒绝。

## 看板服务的两个入口（`[server]`）

内网入口绑哪、HTTPS 证书、两个入口各认哪些 `Host` 写在用户级主机清单的 `[server]` 段，写法与校验见 [api.md「`[server]` 段」](api.md#server-段)。
端口只在命令行给（`labmon service install --port P --public-port Q`）：dashboard-host 上 Windows 的 `127.0.0.1:8765` 被别的程序占着、WSL 是 mirrored 网络绑不上，内网入口用 8443（防火墙只放入站 TCP 8443、来源 192.0.2.0/24），公网入口另挑一个没人占的端口、只绑回环。
下文的 `LABMON_PORT` 都指公网入口的端口。

```toml
[server]
lan_bind = "0.0.0.0"
tls_cert = "tls/dashboard-host.crt"
tls_key  = "tls/dashboard-host.key"
ca_cert  = "tls/ca.crt"            # dashboard-host 的私有 CA 公钥，内网客户端安装包随附
lan_hosts = ["<dashboard-host 内网 IP>:8443"]
public_hosts = ["<TX 公网 IP>"]
public_url = "https://board.example.com/prefix"   # 可选：完整公网访问基地址（可含反向代理子路径前缀）；配置后全站接入提示词、管理员指引与安装命令自动带上完整公网路径前缀
# ephemeral_urls = ["https://edge.example.com"]   # 可选：海外推模式边缘入口，经 /api/me 下发给 labmon url 自动拼接 Colab LABMON_URL
```

内网入口的服务器证书用小 CA 签（维护者的机器上做，CA 私钥不离开那台）；**公网入口现行主流程为零客户端证书直连**（随机路径前缀 + HTTPS + 账号口令/令牌登录，公网平台操作按管理员账号 `public_ops` 开关控制），不再需要给新成员签发客户端证书：

```bash
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3650 -subj "/CN=labmon CA" -keyout ca.key -out ca.crt
# dashboard-host 内网入口的服务器证书（IP 写进 subjectAltName，浏览器按它核对）
openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj "/CN=dashboard-host" -keyout dashboard-host.key -out dashboard-host.csr
openssl x509 -req -in dashboard-host.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 825 -out dashboard-host.crt -extfile <(printf "subjectAltName=IP:<dashboard-host 内网 IP>\nextendedKeyUsage=serverAuth")
```

`ca.crt` 装进各设备的信任列表（内网入口的 HTTPS 才不报警）；`dashboard-host.crt`、`dashboard-host.key` 放到 dashboard-host 上 `[server]` 指的位置（私钥 600、属服务账号）。仅在公网反代启用下方可选 mTLS 加固时，才需要把 `ca.crt` 同步拷到 TX 的 `/etc/nginx/labmon-ca.crt`。

dashboard-host 还需将同一份 `ca.crt` 公钥复制到 `[server].ca_cert` 指定的位置，确保看板服务用户可读。相对路径以运行用户的主机清单目录为准。安装下载接口每次请求都读取该项，只补这项及其文件无需重启。CA 私钥仍只留在签发机器上。当 `[server]` 同时配置了 `lan_hosts` 与 `public_url`（或 `public_hosts`）时，无论组员从内网还是公网访问，全站 AI 接入提示词、手动一键安装命令与离线 `labmon-install.sh` 都会自动把内网入口（带 `ca`）排前、完整公网入口（含路径前缀、不钉内网自签 CA）排后写入 `client.toml`（新组员接入与 AI 一键上手见 [onboarding.md](onboarding.md)）。

核对时从生产内网「我的 → 账号与安装」重新下载安装脚本，在干净的用户目录运行。确认生成的 `client.toml` 已填 `ca`，对应文件与现有 CA 公钥一致，再用这次安装的命令运行 `labmon login` 和 `labmon host list`。可以先用未登录的 `labmon host list` 验证能收到看板的登录提示，随后使用获授权的验收账号验证成功。浏览器信任与命令行信任分别核对。管理员个人常用可信本机经内网入口运维时，可显式运行 `labmon login --admin --never-expire` 签发长期有效管理员令牌（写入 600 权限 `admin.token`；公网入口禁止签发，需随时可在「我的账号 → 安全与令牌」吊销）。

### 可选加固：公网 mTLS 客户端证书

公网入口默认零客户端证书直连（见 [onboarding.md](onboarding.md#3-管理员要做的)）。仅当团队需要在公网 nginx 网关层叠加双向证书（mTLS）加固时，再按以下方式用同一小 CA 为设备签发 `clientAuth` 证书：

```bash
openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj "/CN=<设备名>" -keyout dev.key -out dev.csr
openssl x509 -req -in dev.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 825 -out dev.crt -extfile <(printf "extendedKeyUsage=clientAuth")
openssl pkcs12 -export -inkey dev.key -in dev.crt -certfile ca.crt -out dev.p12
```

CN 可用看板账号和设备名（例如 `alice-laptop`），通过可信渠道交付带口令的 `p12` 供浏览器或手机导入；命令行访问启用了 mTLS 的公网入口时，再在 `client.toml` 对应公网条目的 `cert` 和 `key` 填入 PEM 证书与权限 600 的私钥路径。

要撤销某张证书，若 CA 维护了签发数据库，用原 CA 配置执行 `openssl ca -config <CA配置> -revoke <客户端证书.pem>`，再用 `openssl ca -config <CA配置> -gencrl -out labmon-ca.crl` 生成吊销清单。把清单放到 TX，在对应 nginx 的 `server` 块加 `ssl_crl /etc/nginx/labmon-ca.crl;`，通过 `nginx -t` 后 reload。若原先只用上面的 `openssl x509 -req` 签发且没有 CA 数据库，可更换 CA，并为仍获准的设备和内网入口重新签发证书。

## TX：公网入口与看门狗

公网访问走 `https://<TX>/<前缀>/` → TX 的 nginx（随机路径前缀 + HTTPS + 限速；默认零客户端证书直连，由看板核验账号口令/令牌，公网平台操作按管理员账号 `public_ops` 开关控制）→ TX 本机 `127.0.0.1:LABMON_PORT` → 反向隧道 → dashboard-host 公网入口 `127.0.0.1:LABMON_PORT`。
模板都在仓库里，装的时候把占位 sed 换掉：`LABMON_PREFIX`（随机前缀，`openssl rand -hex 12`）、`LABMON_PORT`、`LABMON_TUNNEL_USER`（TX 上的隧道账号）、`TX_HOST`。
隧道两头必须是同一个端口：看门狗探 `/healthz` 带的 `Host` 是 `127.0.0.1:<TX 那头的端口>`，公网入口只认自己的端口。

1. **隧道账号**（TX）：`useradd -m -s /usr/sbin/nologin LABMON_TUNNEL_USER`，不设口令；`tools/tx/sshd-labmon.conf` 放进 `/etc/ssh/sshd_config.d/labmon.conf`，`authorized_keys` 照它注释里那行写（`restrict,port-forwarding,permitlisten=…`），`sshd -t` 后 reload。
2. **隧道单元**（dashboard-host 的 WSL，服务账号）：`ssh-keygen -t ed25519 -N '' -f ~/.ssh/labmon-tunnel`，公钥给第 1 步；`ssh-keyscan TX_HOST > ~/.ssh/labmon-tunnel.known_hosts` 后核对指纹；
   `tools/wsl/labmon-tunnel.service` 拷到 `~/.config/systemd/user/`，`systemctl --user enable --now labmon-tunnel`（要 `loginctl enable-linger` 才开机即起）。名字不要改：体检按它看隧道断没断（总览「看板服务」小卡的“隧道”一格）。
3. **nginx**（TX）：`tools/tx/nginx-labmon.conf` 包含限速区（http 级 `limit_req_zone`）、可选 mTLS 段与各 `location` 片段（`limit_req_status 429` 写在 labmon 的 `location` 里，不放 http 级以免影响同机其他站点）。
   - **默认零客户端证书部署（主流程）**：配置 http 级限速区并在 443 `server` 块 `include` 去掉 `$ssl_client_verify` 403 判断的 `location` 片段，无需在 `server` 块添加 `ssl_client_certificate` / `ssl_verify_client`。`nginx -t` 后 reload，浏览器打开 `https://<TX>/<前缀>/` 直接进入登录页。`[server]` 的 `public_hosts` 写 TX 的 IP 或域名（nginx 原样传 `Host`），并推荐配置 `public_url = "https://<TX>/<前缀>"` 供安装脚本与接入指引自动下发。
   - **可选 mTLS 加固与 Colab / Agent 边界**：若需要网关层双向证书加固，按模板在 443 `server` 块保留 `ssl_client_certificate`、`ssl_verify_client optional` 与 `location` 内的 `$ssl_client_verify != SUCCESS`（无客户端证书回 403，有证书跳登录页）。启用 mTLS 时**绝不要把客户端私钥上传到 Colab 或 Google Drive**；模板已默认对推模式 3 条与出站 Agent 6 条精确路径（完整路径与协议细则见 [api.md「出站 HTTPS Agent 主机通道」](api.md#出站-https-agent-主机通道) 及 [api.md「推模式临时主机」](api.md#推模式临时主机与个人-colab-额度213281)，其中 `/api/agent/sync` 需 `client_max_body_size 16m`）跳过 mTLS 校验，仅凭 `Authorization: Bearer <令牌>` 由看板鉴权；若反代使用自签名服务端 CA，在 Colab 侧通过 `--ca` 或 `LABMON_CA` 传入公开 CA 证书即可。
   - **可选：海外边缘反代 / Cloudflare Tunnel（仅放行临时实例与出站 Agent 精确路径）**：当海外临时实例（如 Colab）直连国内 TX 公网入口存在跨境丢包或连接超时时，可另配海外 443 边缘反代或 Cloudflare Tunnel 回源 `http://127.0.0.1:LABMON_PORT`，并在客户端传多 `--url`（或逗号分隔 `LABMON_URL`）实现自动回退。安全边界：
     1. **精准路径白名单，其余一律拦截**：边缘层只放行 `/api/ephemeral/(push|colab|register)`、`/api/agent/(sync|poll|ack|bundle|source)` 与 `/api/client/ephemeral.py`（带前缀时精确匹配），其余路径（网页、登录、平台操作、管理接口等）在边缘层直接回 `404`/`403`；
     2. **不削弱鉴权与 Host 校验**：看板仍强制校验 Bearer 令牌与 `[server].public_hosts`（需加入边缘域名或由反代改写 `Host`），并保留速率限制；不上传 mTLS 客户端私钥。
     3. **Cloudflare Tunnel `ingress` 脱敏示例**（`cloudflared` 跑在看板常驻机，回源本机公网回环端口）：
        ```yaml
        ingress:
          - hostname: edge.example.com
            path: ^/api/ephemeral/(push|colab|register)$
            service: http://127.0.0.1:LABMON_PORT
          - hostname: edge.example.com
            path: ^/api/agent/(sync|poll|ack|bundle|source)$
            service: http://127.0.0.1:LABMON_PORT
          - hostname: edge.example.com
            path: ^/api/client/ephemeral\.py$
            service: http://127.0.0.1:LABMON_PORT
          - service: http_status:404
        ```
     4. **自动下发边缘入口**：在 `[server]` 配置 `ephemeral_urls = ["https://edge.example.com"]`（勿写入 `client.toml` 的 `[[servers]]`），重启后经 `GET /api/me` 下发，`labmon url` 自动按「边缘入口在前、原公网入口在后」拼接 `LABMON_URL`。
4. **fail2ban**（TX）：`tools/tx/fail2ban-labmon.conf` 拆成 filter 与 jail 两个文件（注释里写着放哪），日志路径按 TX 的 nginx 改（jail 里的 `backend = auto` 不能删：Debian/Ubuntu 缺省读 journal）；10 分钟里同一 IP 被拒 10 次封 1 小时。
5. **看门狗**（TX，要 Python 3.11 起，TX 自带 3.12）：
   ```bash
   install -d /opt/labmon-watch /etc/labmon-watch
   install -m 644 tools/tx/labmon-watch.py labmon/push.py /opt/labmon-watch/
   install -m 600 notify.toml /etc/labmon-watch/notify.toml       # 独立看门狗配置文件（Bark 或 ntfy，格式见 docs/workbench.md「系统通知与推送」）
   sed 's/LABMON_PORT/<端口>/' tools/tx/labmon-watch.service > /etc/systemd/system/labmon-watch.service
   install -m 644 tools/tx/labmon-watch.timer /etc/systemd/system/
   systemctl daemon-reload && systemctl enable --now labmon-watch.timer
   systemctl start labmon-watch.service && journalctl -u labmon-watch -n 5     # 立即探一次：应写“正常”
   ```
   每 5 分钟探一次 `/healthz`：连不上、`primary` 为 `false`、最后一次采集超过 15 分钟，持续 15 分钟推一条（哪一种、从几点起），恢复再推一条；异常中途换了种类不重推；推送失败下一轮再推。
   - **可选：公网 443 TLS 证书临期/过期巡检**：看门狗默认只探本机明文隧道 `/healthz`，推荐在 `labmon-watch.service` 的 `ExecStart` 中追加 `--tls-target 127.0.0.1:443 --tls-sni <TX 公网域名或公网 IP> [--tls-warn-hours 36] [--tls-ca <CA 公钥>]`（`tools/tx/labmon-watch.service` 已附注释示例）。开启后每轮另用纯标准库 `ssl` + `socket` 对 443 做只读 TLS 握手并解析服务端证书 `notAfter`（不接触私钥或 ACME 签发；`ssl_verify_client optional` 下无需客户端证书）：剩余有效期不足 `--tls-warn-hours`（缺省 36 小时，兼容 6 天短周期 IP 证书）推临期提醒并按同证书 12 小时防刷屏去重，证书已过期或握手/校验失败立即推紧急告警（同类不刷屏），续期并 reload nginx 恢复后推恢复通知；同样尊重 `maint_until` 计划维护静默。未配 `--tls-target` 时保持原行为不变。
   这台还是备用时（`/healthz` 的 `primary` 为 `false`）先不启用定时器：上面 `enable --now` 那句先不跑（手动探一次照样可以，写的是“不是主”），否则 15 分钟后就推“不是主”；当上主那天再 `systemctl enable --now labmon-watch.timer`。
   改了仓库里的 `labmon-watch.py` 或 `push.py`，重拷这两个文件即可（下一轮就用新的）。
6. **核对**：dashboard-host 上 `systemctl --user stop labmon-tunnel`，15 分钟后手机收到“连不上”，再 start 收到“已恢复”；先开计划维护（下节）、等看门狗探到再停，就不推。

## 在看板主机上手工操作

平常部署走 `tools/deploy.py` 的远端模式，不用 ssh（[部署](#部署)）。ssh 只用于部署接口做不了的维护，比如挪走状态目录里的旧文件。

- dashboard-host 是组里共用的一台 Windows 机。看板服务跑在专用 Windows 账号（`<服务账号>`）自己的 WSL 里：systemd 用户单元 `labmon`，状态根是这个 WSL 里的 `~/.local/state/labmon`，代码在 `~/labmon`。
- WSL 每个 Windows 账号各有一套。用别的账号 ssh 进去再执行 `wsl`，进的是那个账号自己的 WSL：看不到看板服务，那套 WSL 没在跑的话还会被这次连接拉起来。要进服务的 WSL，必须以 `<服务账号>` 的身份 ssh 登录。
- `<服务账号>` 不是管理员，公钥放在 `C:\Users\<服务账号>\.ssh\authorized_keys`；`<管理员账号>` 的公钥放在 `C:\ProgramData\ssh\administrators_authorized_keys`。
- Windows 的 ssh 外壳是 cmd，引号很难写对，输出还是 GBK。远程跑 bash 时把脚本从标准输入喂进去：`ssh <服务账号>@dashboard-host 'wsl -e bash -s' < 脚本.sh`；跑 PowerShell 用 `powershell -NoProfile -EncodedCommand <UTF-16LE 的 base64>`。
- 排查端口时，mirrored 网络下 WSL 里监听的 8443 在 Windows 的 `netstat` 与 `Get-NetTCPConnection` 里都看不到；Windows 回环上的 8765 是别的程序占着的（见[「看板服务的两个入口」](#看板服务的两个入口server)），别把它当成看板。探活用 `/healthz`。
- 要改状态目录里的文件，先挪进状态根外面带日期的备份目录，不直接删，也不留在状态根里：冷备会把状态根整个打包（[冷备与恢复](#冷备与恢复)）。

## 计划维护

装更新、重启 dashboard-host、改隧道之前：`labmon server maint 30m`（或 `2h`、`18:30`、`明天 9:00`；最长 1 天，到期自动结束；`labmon server maint off` 提前结束，不给参数看现在）。
**开了以后等 5 分钟再停服务、断隧道或重启**：TX 的看门狗每 5 分钟探一次 `/healthz` 才知道在维护；在 TX 上 `journalctl -u labmon-watch -n 1` 写着“计划维护到 …（不报）”就是知道了。
期间体检不推、TX 的看门狗不报；维护结束后还异常的，看门狗从结束起再算 15 分钟（[workbench.md「看板服务所在机的体检」](workbench.md#看板服务所在机的体检)）。

## Windows 维护任务

只在维护者确认可无人值守重启的 Windows 宿主上启用。看板和目标 worker 都要运行在同一台 Windows 的 WSL2 中。远程主机、原生 Windows worker 或无法核对绑定时不出票。先验证无人登录时 WSL、用户级 systemd、`labmon.service` 和 worker 能随 Windows 冷启动恢复。确认重启不会中断桌面工作、其他 WSL 实例或未受管任务。无法保证时只用[手动维护](workbench.md#主机维护)。

在已有的 `[[hosts]]` 条目内配置。以下是默认值。

```toml
maint_dashboard = false
maint_auto = false
maint_security = false
maint_win_task = false
maint_window = "02:00-07:00"
maint_before_days = 5
```

- 只给本机的一条记录设 `maint_dashboard=true`。自动预约和执行器仅允许公共常驻受管主机，个人机、借用机和临时机禁用。
- `maint_auto` 按绑定宿主的体检数据预约。暂停剩余天数不超过 `maint_before_days`（1–14）时触发。`maint_security` 另外允许新鲜的安全更新触发。窗口用看板本地时间，可跨午夜。取消后同一触发条件不再预约。
- 单开 `maint_auto` 只预约、排空并提醒，管理员完成操作后申请恢复。`maint_win_task` 允许出票，须另行安装任务。只开执行器时由内网管理员用 `labmon host maint a start --action install_and_reboot` 或 `--action refresh_pause` 发起。前者按需重启，后者只刷新暂停。

### 安装与权限

使用专用的非管理员 Windows 服务账号运行 WSL 看板，该账号下不得运行不受信任的代码。确认 WSL 访问挂载盘使用的 Windows SID。脚本须来自可信目录，并符合本机脚本签名策略。在管理员 PowerShell 中运行，换成实际主机 ID 和服务账号 SID。

```powershell
.\tools\win\install-win-maint-task.ps1 -HostId a -ServiceSid 'S-1-5-21-111111111-222222222-333333333-1001'
```

物理机兼用于日常打印或共用桌面时，管理员可在安装命令中加 `-AllowConsoleUser printer`，指定一个自动登录的本地普通账号。仅填用户名，不带域名或主机名。看板不能读取或修改此设置。键鼠空闲满 30 分钟即可重启，离开前请保存文档。

若 worker 在另一个 Windows 账号下运行，先确认该账号能从 WSL 读取 `/mnt/c/ProgramData/labmon-maint/outbox/capability.json`。需要授权时，安装命令加 `-WorkerSid 'S-1-5-21-111111111-222222222-333333333-1002'`，换成 worker 账号的 SID。该参数只授予 `outbox` 及其内容读取和执行权限，省略时权限不变。

安装器拒绝已有目录或同名任务。执行脚本以带 BOM 的 UTF-8 写入，供 Windows PowerShell 5.1 识别中文。计划任务仅为本次 PowerShell 进程指定 `-ExecutionPolicy Bypass`，不改系统执行策略。检查 `C:\ProgramData\labmon-maint\` 的 NTFS 权限。仅 SYSTEM 与管理员可改 `bin`、`state`、`outbox`，服务账号不能读私有 `state`，仅能在 `inbox` 交票和确认停服。与只读体检任务 `labmon-wu` 分开。不要共用可写脚本、创建链接或向普通用户开放目录。

### 执行与核验

SYSTEM 在开机和每分钟检查一次，空闲时只更新能力信息。看板核对本机三分钟内的心跳、主机 ID、计算机名和 Windows 开机时间。同一 WSL2 虚拟机可直接核对 `boot_id`。跨账号的虚拟机可能有不同的 `boot_id`，此时 worker 必须回报与本机心跳一致的主机 ID、计算机名、开机时间和随机探针。SYSTEM 在私有 `state/boot_probe.json` 中保存探针，Windows 重启后更换。请同步更新执行器和 worker，勿跨主机共享 `outbox` 或转发探针。

看板自动开启 45 分钟计划维护，完成后提前解除。先等 6 分钟给看门狗轮询，再核对排空回显、本机心跳、当前配置和主租约。票据有效五分钟，先登记消费再执行。开机恢复只核验已登记的重启，不重做安装。

执行器在开始安装流程、实际安装和重启前检查登录状态。有关联进程的 RDP 会话一律阻止维护，注销后残留的空会话忽略。默认有控制台用户或 `explorer.exe` 就停止。指定账号后，已登录的控制台用户和所有 `explorer.exe` 的所有者都须与该账号同名，且控制台空闲满 30 分钟。自动登录后从未输入时从登录算起。身份或空闲时间无法核实时停止，回报 `interactive`。

按 [WUA 接口](https://learn.microsoft.com/en-us/windows/win32/wua_sdk/searching--downloading--and-installing-updates)搜索软件更新，跳过驱动、预览和功能升级，需接受许可或交互时停止。需要重启时，看板按票号启动独立用户单元运行 `tools/wsl/maint-stop.py`。受理结果不明时先核对同名单元，未受理才重试。确认看板已停才签回同笔确认。确认有效一分钟，缺失或过期禁止重启。每笔最多重启一次，三分钟后仍未重启则尝试恢复服务。

执行器不改组织策略或 `AUOptions`。是否使用通知下载模式（支持时设为 2）由维护者按[更新策略](https://learn.microsoft.com/en-us/windows/client-management/mdm/policy-csp-update)决定。开机或无需重启后尝试暂停 35 天，核对七项设置的值和类型、有效暂停状态与体检到期时间。注册表回读无法单独证明生效。策略冲突或未能核实会报 `policy_managed` 或 `pause_unverified`，健康核验通过后允许接单。

### 隔离验收与回退

在隔离 Windows 环境核对账号权限、无人登录启动、驱动过滤、部分安装、策略覆盖和暂停实际到期日。分别模拟旧票、停服失败、服务中断和切主。确认旧票不会再装，未停服不会重启，重启后须有新启动时间、待重启清零和新鲜 worker 回显。执行跨窗时继续排空。核验不明时保留记录和排空，核对原主节点与 SYSTEM 回执，禁止直接删锁或补发票据。

回退时先关自动预约，取消尚未执行的计划，等在途交易核验收尾，再关执行器开关。在管理员 PowerShell 运行 `.\tools\win\uninstall-win-maint-task.ps1`。卸载保留目录和消费记录，不撤回已安装更新或已写入的暂停设置。

## 主与备用（服务租约）

同一时间只能有一个看板服务动 worker 的输入、平台与组内服务器（`labmon/lease.py`）。每个 `worker_home` 下有一份服务租约 `labmon_server.json`：`{holder 持有的看板服务, renew 最后续约, ttl 600 秒}`，时刻按共享盘的时钟（改锁文件的修改时刻再读回：同一个 `worker_home` 下几台的时钟未必一样）。

- **续约**夹在工作台每轮采集的那条 ssh 里（`overview.fetch`）：先在 `flock` 里读改写租约，这一刻是自己的才写 `eta.json`、`sched.json`、`returned.json`。没人持有、释放了、或过了 ttl 没续的就拿下。
- **排他锁**。续约、抢占、释放和人工接管都要先取得租约文件旁的 `.lock` 排他锁。加锁失败时不改该租约，不向该主机下发 worker 输入。只读查询仍可查看持有人，读数不能授权写入。`--take` 和 `--release` 遇到锁失败会提示并以 4 退出。请检查共享盘锁服务，恢复后再试。
- **主**：每个 `worker_home` 的租约都是自己的。**备用**：本轮仲裁任一处加锁失败、租约在别人手里或文件写坏了。读不到的（主机都连不上、本机不在内网）照本机标记（`server.json` 的 `primary`），不因为超过 ttl 没续上就降为备用：只有一台主机、它租期到了停机时，降成备用就续不了租。
- 备用时什么都不动，每轮只读一次租约、能拿就拿：不采集（不写快照）、不探组内服务器、不做平台操作（不登录平台）、不改 worker（`worker start|stop|add|rm|limit`、临时指令、借用）、不发通知、不推体检提醒；这台上的命令行同样（`labmon collect`、`labmon fleet probe`、改 worker 与临时指令的命令都说一句主是谁、不做）；看板上除登录、账号与部署外的写请求（POST、推项目配置的 PUT）回 409，说明备用原因。页面顶上一条“备用”横幅，`/healthz` 的 `primary` 为 `false`（TX 的看门狗按它报“不是主”）。
- **启动与备用仲裁**。每轮 `lease.tick()` 共用 30 秒。两台分持不同共享域时，实例 ID 较大的一方用剩余时间让出自己的租约。到期即停止尝试，未访问的域按读不到处理。
- **仲裁与停机的时间分配**。内网探测最多用掉当次剩余时间的一半。余下时间先由待试共享域平分，域内再由待试主机平分，提前完成的余量留给后面。读到本机持有的租约后，给可能的释放留一份时间。每个域先试上次读通的主机，全部失败则下次从下一台开始。
- **停机**。收到信号后，唤醒等待请求、关闭离线导出、等全局采集结束、复核和释放租约共用 10 秒，按单调时钟计时。日志用一行列出各阶段耗时和结果。采集未停时不交接、不释放，预算用尽后不再联系其他候选节点。已释放的租约可在备用下一轮接管，未释放且不再续约的租约在最后续约满 600 秒后可接管。手动 `labmon service restart` 同样处理，`labmon service stop` 另将本机标记置为备用。
- **部署重启**。远端部署最多等 30 分钟让平台操作和 worker 启停结束。本机和远端部署共用 90 秒的进程内重启登记，阻止新操作，取消或安排失败时撤销。收到 SIGTERM 后，只有采集已停、进程和实例匹配、所有仲裁点按各自盘上时钟确认主租约仍有效、无联合撤权待完成时，才保留原租约。复核失败时用停机剩余时间尝试释放。重启登记不续租、不授权，新进程仍先仲裁。
- 已生效的联合授权仍受原到期时间和盘上校验约束。每轮刷新后，对比本轮生成的 `sched.json.joint`，仅向授权变化的主机补发调度文件。
- 租约文件写坏了：两边都不自动抢，备用推一条通知。确认没有别的看板服务在跑后，在要当主的那台上 `labmon server lease --take`。

```bash
labmon server lease              # 这台是主还是备用；各 worker_home 的租约谁持有、最后续约
labmon server lease --take       # 强制拿到（写坏了、或确认另一台已经停了）；本机标记置为主
labmon server lease --release    # 释放（是这台的才清空）；本机标记不动
```

## 冷备与恢复

笔记本只当冷备（`labmon/backup.py`）：每天经 API 取一份看板服务那台的状态，留 14 份，需要时一条命令在笔记本（或新机器）上恢复成看板服务。

- **包里有**：状态根下的全部（内置 SQLite 数据库 `state/labmon.db`（服务端需 SQLite ≥ 3.24 以支持 WAL 与 UPSERT）、快照、组内服务器状态、账号库 `users.json`、`projects.json`、项目配置等）、主机清单 `hosts.toml`，与 `manifest.json`（何时、哪台、哪个提交、`storage: "sqlite-wal"`、服务里的项目配置路径）。其中 `state/labmon.db` 经标准库 `sqlite3.backup()` 在线一致导出并转为单文件自包含副本，不阻断服务写入，自动跳过 `-wal`/`-shm`/`-journal` 附属文件、`labmon.db.tmp*`、`labmon.db.stage*`、`labmon.db.copy*` 暂存文件、`*.db.bak` 与 `*.db.*.bak` 升级快照和历史 `*.migrated` 迁移归档副本。主节点打包前先把还没迁的旧 JSONL（`events.jsonl`、`hostlog/`、`usage/`、项目 `history.jsonl`）迁进库，这些旧文件不再进包，恢复后不会重复导入。备用节点若仍有待迁 JSONL，会拒绝打包并保留原文件。请在主节点打包或等本机接管后再试。
- 备份文件与笔记本上的备份目录只给自己读（600、700）：里面有账号库的哈希。
- **不含秘密**：平台密码与登录令牌、推送配置 `notify.d/`、ssh 私钥、证书私钥都不在状态根里，不进包；账号库只有口令与令牌的哈希。本机身份 `server.json`、服务日志、锁与临时文件也不进。每台机器的秘密各自放一份（[平台密码](#平台密码)）。
- **取**：经内网入口取（`GET /api/admin/backup` 只在内网入口，公网入口回 404）。看板服务那台的管理员建一个 `backup` 令牌，拷到笔记本：

```bash
# 看板服务那台：
labmon user token <管理员名字> --scope backup --out /tmp/backup.token
# 笔记本（令牌放 ~/.config/labmon/backup.token，600 权限；LABMON_TOKEN 优先）：
labmon backup pull --to https://<dashboard-host 内网 IP>:8443/ --ca ~/.config/labmon/ca.crt     # 取一份试试；连不上就跳过、退出码 0
labmon backup schedule --to https://<dashboard-host 内网 IP>:8443/ --ca ~/.config/labmon/ca.crt  # 每天 12:30 取一次（--at 改；睡着错过的醒来补）；--off 去掉
labmon backup list                                                                    # 存着的几份（~/Library/Application Support/labmon/backups/）
labmon backup make --out <目录>                                                        # 在看板服务那台本机直接打一份
```

- **恢复**：先停这台的服务（装着的拒绝）。解包前先校验包内 `state/labmon.db`（`PRAGMA quick_check`；损坏则直接报错且不挪动现有状态目录）；校验通过后将状态根与主机清单原来的整个挪到旁边 `<原名>.before-restore-<时刻>`（不删），解出备份（文件照包里的权限，账号库仍是 600；`state/labmon.db` 经 `sqlite3.backup()` 恢复并重开 WAL 模式与 600 权限；若恢复的是升级前的纯 JSONL 冷备包，则自动一次性无损迁入 SQLite），`server.json` 保留这台原来的身份、本机标记置为备用；主机清单照备份，只有 `[server]` 段（[两个入口](#看板服务的两个入口server)：绑哪、证书、认哪些 `Host`，每台各一份）留这台原来的：这台原来没有就不带备份里的（那是打包那台的入口，证书路径指着那台的文件），这台原来的写坏了、合不出能解析的就在挪动任何东西之前停下；接着装上服务（同 `labmon service install`：项目的登记与配置在状态根的 `projects/` 下，随备份一起回来）。服务起来先读一次租约、定了主备才起各线程：原来的主还在续约，这台就以备用待着，它停了（释放或过 ttl）才接管；读不到租约（没有在用主机、不在内网）时一直是备用，确认原来那台已经停了再 `labmon server lease --take`。

```bash
labmon server restore ~/Library/Application\ Support/labmon/backups/labmon-backup-<时刻>.tar.gz --port 8765 [--public-port Q]   # 恢复完接着装服务
```

- **交接**（把主换到另一台）：新的那台恢复最近一份备份、装服务（备用待着）→ 旧的那台 `labmon service stop` → 租约释放或到期后，新服务下一轮接管。回退同样：在旧的那台再恢复、装服务，停新的那台（两头的 `[server]` 各留各的，不用手工改主机清单）。
- **SQLite v2 回退到 v1**：停服务后切回使用 SQLite v1 的代码，保留当前状态目录、`labmon.db` 和相邻的 WAL、SHM 文件，再启动服务。v2 只增加 `host_cursors`，v1 继续读写原表，升级后已提交的审计仍在。无需改版本号、删表或用旧快照覆盖活库。恢复 v1 冷备时保留源版本。恢复纯 JSONL 冷备时先写回本机身份并标记为备用，再把历史导入 v1。两种情况都在接管后首次写入时升级。
- **升级回退（降级回旧版 JSONL）**：首次升级迁入 SQLite 后，原 JSONL 文件以 `*.migrated` 原地保留在状态根与各项目 `.labmon/` 下（不进冷备）。如升级后需紧急回退至纯 JSONL 版本：先 `labmon service stop` 停服务 → 将状态根下的 `overview/events.jsonl.migrated`、`overview/hostlog/*.jsonl.migrated`、`overview/usage/*.jsonl.migrated` 与各 `projects/<id>/out/.labmon/history.jsonl.migrated` 去掉 `.migrated` 后缀还原为原文件名 → 将 `labmon.db`（连同旁边的 `labmon.db-wal`、`labmon.db-shm`）移出状态根另行留存 → 切回旧版代码并 `labmon service start`。回退后恢复至升级前的完整历史快照，升级运行期间新写入的记录留在已移出的 `labmon.db` 中。

## 公版部署路径

主机清单中的 `data_root` 指定获授权的共享目录，缺省 `/data/labmon`；`worker_home` 缺省为其下 `labmon/`。已有安装升级前，应显式写入实际使用的 `data_root` 与 `worker_home`，避免依赖曾经的站点默认值。

可选 `ka_bin` 指定现有 `ka.env`（保活的配置）所在目录；它经 `KA_BIN` 传给 worker，借来的主机继承既有主机模板中的这一项。未配置时 worker 查找自身目录下的 `keepalive/bin`；没有 `ka.env` 时 worker 不管保活，也不会替部署方创建保活。停启保活的 `ka.sh` 由 labmon 随 worker 发到 `worker_home`（[fleet.md「ka.sh」](fleet.md#kash)），`ka_bin` 里原有的那份不再由 worker 调用。既有 `ka.env` 的 `AGRI_ROOT`、`AGRI_KA_DIR`、`AGRI_KA_SCRIPT` 接口仍受支持。

仓库等待默认指向公开仓库，可用 `python3.11 -I tools/issue_watch.py --repo owner/name wait` 覆盖。各仓库的已见编号分别放在 `<状态根>/issue_watch/<owner>--<name>.json`，不会把旧库的同号 Issue 当成已见；新空库可直接启动等待。

## 常驻 Agent 自动更新

旧版首次迁移需在目标机运行 `labmon update` 或重新下载独立脚本，再启动新版 Agent。看到「Agent 待升级」或 HTTP 426 时，先核对是否已完成迁移。该提示只反映 worker 包兼容性。

常驻 `run` 默认开启自动更新。直接运行、计划任务、launchd 和 systemd 都保留启动器及其 PID，只交接控制进程。仅在近期仲裁确认主节点后，才从本次心跳的 HTTPS 入口下载[已提交的独立脚本](api.md#出站-https-agent-主机通道)。`--once` 和临时实例不参与。

- 控制副本位于 `~/.local/share/labmon/agent/<主机id>/labmon_agent.py`。独立自检通过后保留同目录 `.bak`，原子发布。旧进程最多用 120 秒排空在途请求、指令和回执，超时延期。新版接管后须在 30 秒内完成正常同步且连续存活 20 秒，失败则回滚。未完成的事务下次启动时优先恢复。
- `~/.local/state/labmon/agent-<主机id>.update.json` 记录状态和最近 8 个失败版本。同一摘要按 1、5、30、120 分钟退避，另加最多 20% 随机延迟，第 5 次失败停试，自检失败或启动崩溃可提前至第 3 次。30 分钟最多切换 3 次，回滚不限。账本损坏、目录不可信或 Windows 高权限进程无法确认目录安全时，使用安装入口并暂停更新。
- 将 `LABMON_AGENT_AUTO_UPDATE=0` 写入启动环境，下次启动生效。仍恢复未完成事务，保留备份和失败记录。普通同步、轮询和 worker 包管理照常。

## 常驻 Agent 卸载

删除个人机后，已绑定的常驻 Agent 在线时由长轮询唤醒，离线时下次启动先检查删除回执。验签通过后停止接单，取消更新和回滚，退出码为 78。关闭自动更新不影响卸载。worker、实验和本地队列继续运行。

**可信安装**。安装方独立核验主机代次，为本次安装随机生成 16 字节安装编号，在看板本机调用 [`agent.provision_revocation`](api.md#常驻-agent-永久删除回执)。两项编号均用 32 位小写十六进制。通过独立保密通道交付返回的 64 位小写十六进制密钥，写入仅当前用户可读的文件。向原 HTTPS 安装命令同时传入 `--host-gen <代次> --install-id <安装编号> --revocation-key-file <文件路径>`。令牌另用 `--token-file`。安装器将密钥与确认所需的连接设置保存到 `~/.config/labmon/agent-<主机id>.revocation`（POSIX 0600，Windows 仅当前用户），原交付文件由安装方收回。轮换令牌后可继续同步，恢复自动卸载须重新可信绑定。

**永久删除与切主**。删机和删号级联共用主节点事务。主机锁内先在 `agent_tokens.json` 的 `deleted_hosts` 写入 `prepared`，再原子删除配置并留下事务标记，最后同次撤销令牌和提交墓碑。主节点启动和巡检时复核未完成事务。配置仍在就取消准备，配置已删须同时核对事务标记、令牌和代次，证据不全不签发。主节点清理到期记录。

已绑定安装在首次删除后 180 天内可取[签名回执](api.md#常驻-agent-永久删除回执)，确认完成再留 7 天。反代须透传协议头、410 和原始 JSON。现有公开路径不变。离线超期、旧安装或没有可信交付通道时，在目标机运行 `labmon agent uninstall --host <主机id>`。独立脚本改用 `python3 labmon_agent.py`，Windows 用 `python`。普通认证失败只降频重试。

`<state_root>/agent_revocation.key` 是仅本机保存的 32 字节随机根密钥（0600），不进冷备。令牌表只记录安装密钥的随机引用和校验值。切主时核对同一批主机清单、令牌表和墓碑，经独立保密渠道恢复对应根密钥，重新确认租约。缺少密钥、校验不符或存储损坏时不签发。保护安装渠道、本机用户权限和更新源码同样重要，控制这些环节的一方可绕过回执校验。

每次安装使用新编号。写入 plist、unit 或注册计划任务后，即使启动失败，也能按该编号核验并卸载。`~/.local/state/labmon/agent-<主机id>.install.json` 记录服务名、专属文件的身份摘要、卸载进度和错误码。卸载只清理核验通过的服务、专属凭据、启动器、进程标记和更新副本。共享入口、另存的脚本、原始令牌文件、证书、日志、CLI、worker 和实验数据保留。旧安装没有清单时仍照常运行，卸载时会保留文件并报告 `manifest_missing`。

启动器优先续办未完成的卸载。保护退出时保留凭据，可用同一卸载命令收尾。服务清理成功后，用旧令牌和独立密钥发送完成确认，最多两次。确认失败仍删除专属凭据，未收到确认的看板保留原墓碑至到期。

- Windows 核对用户 SID 和计划任务入口。外部卸载先停 Agent，自卸载只注销任务。专属文件被锁时，辅助进程等待原进程退出，按 2、5、15、60、300 秒退避，最多重试五次。S4U 权限不足时不会自动提权。
- macOS 先禁用当前用户的 LaunchAgent。自身无法安全执行 `bootout` 时记录 `bootout_pending`，需在终端执行卸载命令。若服务已卸载或从未加载，可直接收尾。重装会重新启用服务。
- Linux 先禁用用户服务。worker 同组、组内还有其他进程或无法核实隔离时，保留 unit 并停在 `autostart_disabled`。新 unit 只向主进程发停止信号，退出码 78 阻止自动重启。等同组任务自然结束后可再次卸载。若删除 unit 后刷新失败，重试会核实主进程和控制组已清空，再刷新配置。

## 原生 Windows Worker 常驻计划任务（不依赖 WSL2）

仅面向被控端 Windows Worker / Agent（看板服务端 `labmon serve` 仍部署于 Linux / WSL2 / macOS）。原生 Windows 提供两条按场景互补的常驻安装路径（出站 Agent 协议细则见 [api.md「出站 HTTPS Agent 主机通道」](api.md#出站-https-agent-主机通道)）：

### 方式一：出站 Agent 常驻安装（推荐）

已装 CLI 的目标机直接运行以下命令。旧客户端若没有 `agent` 子命令，先运行 `labmon update`。

```powershell
$env:LABMON_AGENT_TOKEN='<主机Agent令牌>'
labmon agent install --url 'https://<看板地址>' --host '<主机id>'
```

macOS / Linux 把第一行换成 `export LABMON_AGENT_TOKEN='<主机Agent令牌>'`。安装器将 `launchd` / `systemd --user` 服务指向客户端固定入口 `bin/labmon agent run`，更新后下次启动使用新版。旧服务若仍指向 `versions/<commit>/`，需重新执行一次安装。用 `labmon agent status --host '<主机id>'` 查询本机服务。

**未装 CLI** 时，准备 Python 3.8+。将看板只读令牌设为 `LABMON_TOKEN`，复制 `labmon host add` 或轮换令牌时给出的对应系统下载与安装命令。也可登录看板，从 `/api/client/agent.py` 下载并保存到 `~/.local/share/labmon/labmon_agent.py`。设置上面的主机令牌后，将安装命令中的 `labmon agent` 换成 Windows 的 `python "$HOME\.local\share\labmon\labmon_agent.py"` 或 macOS / Linux 的 `python3 ~/.local/share/labmon/labmon_agent.py`。保留独立脚本作为稳定启动入口。

Windows 服务细节如下。

- **默认免提权登录自启**：自动注册 Task Scheduler 计划任务 `labmon-agent-<主机id>`（`AtLogOn` / `InteractiveToken` / `LeastPrivilege`，普通用户无需管理员权限即可安装）；若需无人登录开机自启，以管理员身份运行并加 `--at-startup`（当前用户 `BootTrigger` + `S4U` + `HighestAvailable`）。
- **零黑框与跨 `labmon update` 复用**：直接由 `pythonw.exe`（缺省回退 `python.exe`）承载运行，避免弹窗；客户端 `versions/<commit>/` 安装场景下自动选基础 Python（`sys.base_prefix`）并落位极薄稳定启动器 `%LOCALAPPDATA%\labmon\agent-launcher-<主机id>.py`，启动时动态解析 `%LOCALAPPDATA%\labmon\bin\` 固定命令入口（`labmon.exe` / `.labmon-target`，兼容历史 `labmon.cmd`）指向的最新版本（不锁旧版本目录、`labmon update` 清理旧版后照常生效）；独立单文件场景落位稳定路径 `~/.local/share/labmon/labmon_agent.py`。
- **稳定性、日志与安全边界**：Task Scheduler XML 强制配置 `ExecutionTimeLimit = PT0S`、异常退出每 1 分钟重试最多 999 次、电池供电不中断、`MultipleInstances = IgnoreNew`；自动附带 `--log-file ~/.local/state/labmon/agent-<主机id>.log`（单份 5 MiB 自动 `.1` 轮转，解决 `pythonw.exe` `sys.stderr is None` 丢日志问题）；`--python` 与 `--worker-home` 全平台完整透传；令牌写入 `~/.config/labmon/agent-<主机id>.token` 并调用 `icacls` 移除继承仅保留当前用户访问，绝不进命令行或 XML。

### 方式二：高级 PowerShell 脚本（纯本地 Worker 或固定服务器 `MachineBoot` SYSTEM 模式）

仓库在 `tools/win/` 下提供安装与卸载脚本（沿用 `install-wu-task.ps1` 的安全规范与 SID ACL 校验），适用于需要 `SYSTEM` / 独立服务账号开机常驻或无出站 Agent 的纯本地 Worker 场景：

1. **个人机登录自启（`-Mode UserLogon`，默认，免管理员权限）**：
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File tools\win\install-worker-task.ps1 -HostId win-pc
   ```
   - 缺省工作目录 `%LOCALAPPDATA%\labmon\work`（`worker_home` 为 `<DataRoot>\labmon`，包装脚本在 `%LOCALAPPDATA%\labmon\service\run-worker-<HostId>.ps1`）；
   - 当前用户通过 `[System.Security.Principal.WindowsIdentity]::GetCurrent().Name` 解析（兼容非域控机器 OpenSSH 会话），登录 Windows 后隐藏后台常驻运行，默认开启 `LABMON_LOW_PRIORITY=1`（进程优先级 `BELOW_NORMAL_PRIORITY_CLASS`）避免实验影响桌面交互；可传 `-CpuQuota <核数>` 进一步限制 CPU 记账上限，或传 `-LowPriority:$false` 关闭；
   - 无桌面登录会话的固定 Windows 机可在 `UserLogon` 下加 `-AtStartupS4U`，以当前账号注册 `AtStartup` + `S4U`（`-RunLevel Highest`）开机常驻任务，复用当前账号的 Python/CUDA 环境。
2. **实验室固定 Windows GPU 服务器开机自启（`-Mode MachineBoot`，需“以管理员身份运行”）**：
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File tools\win\install-worker-task.ps1 -HostId lab-win-01 -Mode MachineBoot
   ```
   - 包装脚本落在 `C:\ProgramData\labmon\worker`，实际执行的代码目录（缺省 `C:\ProgramData\labmon\runtime`，与工作区 `DataRoot` 分离）及入口脚本/令牌目录链一并接受严格校验与 ACL 加固（拒绝重解析点、仅允许 `SYSTEM` 与 `Administrators` 写入、普通用户只读）；默认以 `SYSTEM`（可用 `-RunAsUser` 指定服务账号）在开机时自启，默认不开启低优先级以满速利用 GPU/CPU。
3. **通用稳定性与出站 Agent 参数**：
   - 计划任务强制设置 `ExecutionTimeLimit = 0`（避免 Windows 计划任务默认 72 小时强杀长训练）、异常退出每 1 分钟自动重试（最多 999 次）、笔记本插拔电源不中断；
   - 如需接入出站 HTTPS Agent，可传入 `-AgentScript <labmon_agent.py 路径> -ServerUrl <看板 URL> -TokenFile <主机令牌文件路径> [-CaCert <CA 证书路径>] [-TlsServerName <证书 SAN 主机名或 IP>]`（令牌仅经受保护文件读取，绝不写入计划任务命令行；`-TlsServerName` 透传给 `labmon_agent.py --tls-server-name`，适用于同机经 `https://127.0.0.1:<端口>` 访问证书 SAN 为局域网 IP 的 WSL2 看板，严格保持 CA 与 `check_hostname=True` 全开）。
4. **更新与卸载**：
   - 再次运行 `install-worker-task.ps1` 即幂等更新包装脚本与计划任务；
   - 卸载运行 `tools\win\uninstall-worker-task.ps1 -HostId <主机id> [-Mode UserLogon|MachineBoot]`，会先触发 worker 优雅退出（保留在跑任务）、注销计划任务并可选清理包装脚本，**绝不删除用户实验数据目录与历史状态**。

## Colab 池供给侧本机常驻守护（`labmon colab host`）

为保持 Google OAuth 凭据（`colab usage` 与本机 Google Drive OAuth）绝不离开池主本机，Colab 池采用**池主本机常驻守护 + 出站 HTTPS 长轮询**模式（无需暴露公网端口，支持内网/公网多看板入口自动切主）：

1. **颁发并保存受限供给侧令牌（仅池主，文件仅当前用户可读）**：
   ```bash
   labmon colab host token --pool colab:<你的账号> --save
   ```
   - 看板服务端仅存令牌的 SHA-256 哈希（`lmcp_` 前缀），与用户会话及主机 Agent 令牌彻底隔离；随时可用 `--rotate` 轮换或 `--revoke` 撤销。
2. **安装为本机常驻服务**：
   ```bash
   labmon colab host install --pool colab:<你的账号> \
     [--url https://内网看板 --url https://公网看板] \
     [--pool-root labmon_pool] \
     [--colab-auth oauth2|adc] \
     [--offline-stop-s 3600]
   ```
   - **macOS**：写入 `~/Library/LaunchAgents/com.labmon.colab-host.<slug>.plist`，直接运行守护进程（不再永久外包 `caffeinate -s`）；守护内部仅在存在活跃托管会话或在途动作期间按需拉起 `/usr/bin/caffeinate -i -s -w <守护PID>`，确认无活跃卡后立即回收；安装重载 `launchctl bootstrap` 遇 exit 5/EIO 短暂竞态自动按 0.25/0.5/1/2 秒重试并核对已加载；守护按 5 秒缓存动态刷新系统代理并将看板入口并入 `NO_PROXY`；日志在 `~/Library/Logs/labmon-colab-host-<slug>.log`。
   - **Linux / WSL**：写入 `~/.config/systemd/user/labmon-colab-host-<slug>.service`（开机自启需开启 `loginctl enable-linger`）；日志在 `<状态根>/colab-host-<slug>.log`。
   - **原生 Windows** 使用当前用户的 `pythonw.exe` 和 `schtasks` 注册 `labmon-colab-host-<slug>`，立即启动，以后在该用户登录时无窗口自启。若遇拒绝访问，请以管理员身份打开 PowerShell 后重试。重复安装会停止本池旧任务并替换配置。启动器和日志在 `~/.local/state/labmon/colab_host/<slug>.pyw` 与同目录的 `<slug>.log`。守护按 5 秒缓存动态读取注册表系统代理与 `ProxyOverride`，并将看板入口并入 `NO_PROXY`。若登录环境找不到 Colab，请在安装时传 `--colab-bin` 绝对路径。
   - 看板安装版支持[空闲自动升级与旧服务迁移](colab-pool.md)。
   - **仅配 ADC 时**：安装或前台运行时追加 `--colab-auth adc`（透传给 `colab --auth adc` 并写入 launchd / systemd / Windows 服务启动参数，重启后自动保留；未传时走上游默认）。
   - `run` 与 `install` 的 `--offline-stop-s` 默认和最低均为 3600 秒。仅供给端与看板失联不会停卡。全部控制链路失效满阈值后，仍需确认平台可达、没有在途操作、各槽已结束且交付安全。旧看门狗缺少控制间隔时保留实例。
   - **Drive 授权与参数边界**：`google-colab-cli` 只负责 Colab 算力运行时，Google Drive 全部能力（池目录共享/撤权、远端 VM 全自动三段同步与池空间摘要）统一走纯 Python `labmon colab drive-login`（两级桌面 OAuth Client ID：优先本机 `~/.config/labmon/drive_oauth_client.json`，缺失则自动拉取管理员在看板 `#/colab` 配置的团队桌面 OAuth 客户端，个人 `refresh_token` 仅以 `0600` 保存在 `~/.config/labmon/drive_oauth.json`，绝不上传看板、绝不下发 VM）+ `labmon colab drive-setup --pool colab:<你的账号>` 一步到位；`--pool-root` 指定共享池 Drive 根目录（默认 `labmon_pool`）。若旧端需手动兼容收尾保护，也可在看板 `#/colab` 本池「编辑」→「高级策略」勾选「切单/释卡前要求确认 Google Drive 同步完成」（或调用 `POST /api/colab/pools/colab:<你的账号>/config` 传入 `{"require_drive_sync": true}`）；仅应急补传时使用 `labmon colab drive push-out`（统一池租约 `LABMON_OUT_DIR` 是与 `work/` 平级的 `out/` 而非默认 `<base-dir>/output`，须显式传 `--out-dir <租约out目录>`、`--log <日志路径>`、`--ckpt-dir <租约ckpt目录>`、`--run-id <instance_id>` 与 `--attempt-id <attempt_id>`）。
   - 托管命令仅传 `--token-file` 路径。令牌文件在 POSIX 使用 `0600`，Windows 用 `icacls` 限当前用户访问，任务 XML 和启动器均不含令牌。
3. **查看状态、前台调试与卸载**：
   ```bash
   labmon colab host status --pool colab:<你的账号>
   labmon colab host run --pool colab:<你的账号> --once
   labmon colab host uninstall --pool colab:<你的账号>
   ```
   - Windows 的 `status --json` 通过系统 PowerShell 查询任务名 `task_name`、注册状态 `installed`、登录自启 `autostart` 和任务状态 `state`。守护的 `pid` 和 `running` 另行核验，换版期间任务仍在运行，守护 PID 会短暂为空。卸载停止本池进程树，移除任务与启动器，保留令牌、日志和对账记录。
   - 同一池只能运行一个守护。调试前确认该池的常驻服务已停，`--once` 不自动升级。
   - 守护休眠唤醒、网络恢复或重启后先打断旧长轮询、冲刷未确认 ACK 并轻量只读核对 `colab sessions`（不顺带扫 Drive）再恢复领单，定期同步 `colab usage` 与可选池 Drive 空间摘要，执行低频 kernel 保活与两阶段 `colab stop` 确权释放，且绝不触碰非托管、其他池或未收编的个人手工会话。
