# 看板服务的账号、令牌与接口

看板服务（`labmon serve`）一律要登录：浏览器用账号口令换会话，命令行与脚本用令牌。没有“来自本机就放行”。
实现：账号、会话、令牌与作用域在 `labmon/users.py`；每条路由要什么权限只在 `serve.ROUTES` 里写，请求的身份和作用域经 `serve.Handler._allow` → `users.check` 核对，项目、主机与登记的对象权限经 `serve.Handler._own` 核对。
路由的全表（带请求体）在 `labmon/serve.py` 文件头部注释；防跨站的那几样（`Host`、JSON 类型、`Sec-Fetch-Site`）见 [workbench.md「防跨站请求」](workbench.md#防跨站请求)，先于登录查。

## 只读接口契约

[OpenAPI 3.1](openapi.json) 和 [TypeScript 声明](../labmon/types/api.generated.d.ts) 来自 `labmon/http_contract.py`。在仓库根目录运行 `python3.11 -I tools/gen_openapi.py` 更新，加 `--check` 只核对。生成器逐项比对 `serve.ROUTES` 与 `tests/route_contracts.json`，不写回权限快照。看板不提供规范页面。

197 条路由已冻结权限。`GET /records.json` 和 `GET /api/me` 覆盖完整响应分支，事件允许扩展，个人 Colab 状态保留开放对象。`GET /overview.json` 只声明首屏与记录页投影，包括事件字典、报告摘要和普通用户的授权范围。`POST /api/report/triage` 已声明完整响应。其余 193 条路由未迁移。响应结构只在离线测试核对。

## 全站公告

登录后用 `read` 读取。总览与独立项目页的 JSON、首屏数据都带 `announcements`，只有管理员另有 `announcements_all`。后者按创建时间倒序列出未撤下的全部手工公告，含定时和已到期项。系统公告由服务端实时合成，不进管理列表。

| 方法与路径 | 请求与响应 |
|---|---|
| `GET /api/announcements` | 返回 `{announcements}`，管理员另有 `all`，对应页面的 `announcements_all` |
| `POST /api/announcements` | 必填 `body`，可选 `level/title/starts_at/ends_at/scope/link/dismissible/notify` |
| `POST /api/announcements/update` | `id` 加要修改的字段，保留创建人和创建时间，不接受 `notify` |
| `POST /api/announcements/remove` | `{"id":"…"}`，立即撤下并取消待推送 |

写入仅限内网主节点，要求管理员身份和 `admin` 作用域，成功返回 `{ok:true,id}`。字段错误 400、权限不足 403、公网写入或找不到手工公告 404、备用节点或状态文件损坏 409。公告保存在 `state_dir()/announcements.json`，到期自动从生效列表消失。

- 正文 1–500 字，标题最多 80 字，均为纯文本。可选链接最多 2048 字，支持 `#/…`、单斜线开头的站内路径和 HTTP(S) 地址。范围默认为 `all`，也可填 `pool:<id>`（默认池为 `pool:pool`）或 `host:<id>`。普通用户只看可见目标的公告。管理员仍可管理全部公告，但他人个人主机的定向公告不显示横幅、不推送，即使该主机已共享给管理员。普通用户收不到 `by`。
- 时间为 Unix 秒，`starts_at` 默认立即，生效区间为左闭右开。`info`（默认）和 `warn` 默认可关闭，`ends_at` 为空表示长期有效。`urgent` 强制不可关，必须设置到期，距开始最多 24 小时。
- 生效列表含 `id/level/title/body/starts_at/ends_at/scope/link/created_at/dismissible/source`。按 `urgent > warn > info` 排序，同级系统优先，手工按创建时间倒序。`manual` 为手工公告。`maint` 和 `target_pause` 均为不可关的 `warn`，开始时间为空、创建时间为 0。宿主机自动维护的 `ends_at` 为 `null`，手动维护保留截止时间。维护结束即撤下公告，暂停随总览采集反映暂停或恢复，到期无须等待采集。系统横幅不带放行名单、原因或下达人。
- 发布时 `notify:true` 按可见范围向账号推送，沿用 `project_alert` 通道与个人静音设置。可连续发布。主节点每轮采集按当时权限推送所有已生效的待发公告，过期不补发。已交给通知通道的消息不重试。
- `labmon announce add --level warn --body "共享盘清理" --starts +1h --duration 4h --scope pool:lab --notify`。可选 `--title`、`--link`。时长可选 `1h/4h/24h/3d`，与 `--ends` 互斥，时刻写法同 `--until`。`labmon announce ls [--all] [--json]` 查看，`labmon announce rm <id>` 撤下。
- `status/check/wait` 的业务响应另带 `announcements`，不改 `data` 或退出码。CLI 将 `warn/urgent` 提示写到标准错误，在本机状态根目录 `announcement_seen.json` 按 ID 去重。`--json` 不提示也不记已读。

## 两个入口

| 入口 | 怎么开 | 绑在哪 | 能做的 |
|---|---|---|---|
| 内网入口 | `--port`（缺省 8765；dashboard-host 上 8765 被别的程序占着，用 8443） | 主机清单 `[server]` 的 `lan_bind`（缺省 `127.0.0.1`）；配了证书就是 HTTPS | 全部 |
| 公网入口 | `--public-port P`（`labmon service install --public-port P`，写 0 去掉） | 只绑 `127.0.0.1`，给隧道接（HTTPS 由 TX 的 nginx 做，挂在随机路径前缀下） | 除只在内网入口的（部署与拉起 worker、冷备、账号管理与公网平台操作许可的设置，下表标了“只在内网入口”）外的全部；平台操作要账号开了公网许可 |

- 两个入口共用同一份项目、采集线程与账号；各自认的 `Host` 见下面 [`[server]`](#server-段)。端口只在命令行给，哪台机器用哪个端口按那台的情况定。
- **POST 请求体**：通过入口、权限和主备检查后，服务端先读取 JSON 对象再执行操作。空请求体按空对象处理，非法长度或非法 JSON 返回 400。
- **平台操作按账号允许公网，部署仍限内网**：平台路由要求管理员、admin 作用域；公网还需账号开启 public_ops。部署与 worker 代码推送在公网仍回 404。设置入口见下文「管理员公网平台操作」。
- 公网入口经隧道来的请求源地址都是 `127.0.0.1`，所以两边都只认登录，不按来源地址放行。
- 页面、服务端的跳转与链接一律用相对地址：公网入口挂在反代的 `/<前缀>/` 下照样用，服务不用知道前缀。

### `[server]` 段

用户级主机清单（`~/.config/labmon/hosts.toml`）里可选的一段，`labmon serve` 启动时读一次（`config.server`），改了要重启服务。不写时与以前一样：只绑本机、明文、只认 `127.0.0.1` 与 `localhost`。

```toml
[server]
lan_bind = "0.0.0.0"                      # 内网入口绑哪（IPv4；缺省 127.0.0.1）。不是本机地址时必须配下面两行证书：口令不在内网上明文传
tls_cert = "tls/dashboard-host.crt"                 # 内网入口的 HTTPS 证书与私钥（PEM；相对路径按主机清单所在目录）；TLS 1.2 起
tls_key  = "tls/dashboard-host.key"
ca_cert  = "tls/ca.crt"                   # 可选，随命令行安装脚本附上的 CA 公钥证书
lan_hosts = ["dashboard-host.lab:8443", "192.0.2.2:8443"]   # 内网入口另认的 Host：浏览器地址栏里的主机与端口
public_hosts = ["203.0.113.7"]            # 公网入口另认的 Host：nginx 用 proxy_set_header Host $host 传进来的（TX 的 IP 或域名）
public_url = "https://board.example.com/prefix"             # 可选：完整公网入口 https:// URL（允许反向代理子路径前缀，去尾斜杠）；仅向已登录 /api/me、内网 /api/users 与安装脚本下发，绝不暴露给未登录接口
ephemeral_urls = ["https://edge.example.com"]               # 可选：海外推模式边缘入口列表（合法 https:// URL，去尾斜杠去重），经 /api/me 下发供 labmon url 拼接 Colab LABMON_URL
```

- 写错（不认识的键、证书只给了一半、`lan_bind` 不是 IPv4、绑到非本机地址却没证书）或证书读不了、端口占着：服务不起来，日志里一行原因（退出码 2），不退回明文、不只开一半。
- `Host`：每个入口认 `127.0.0.1:<自己的端口>`、`localhost:<自己的端口>` 与这里另认的；不带端口的按缺省端口算（有 TLS 的与公网入口 443，没 TLS 的 80）。
- 内网入口配了证书时，用 `http://` 打到这个端口的只会断开（不跳转、不进日志）；握手限时 10 秒，连上不说话的不挡别人。

### `GET /healthz`

不要登录（两个入口都有），给 TX 的看门狗探活，只回四项、不出任何主机、项目、人员（`serve.health`）：

```json
{"ok": true, "primary": true, "last_collect": 1762770000, "maint_until": null}
```

`ok` 服务在答；`primary` 是不是主（[服务租约](deploy.md#主与备用服务租约)，`lease.flag`：还没跑过租约的是 `null`，看门狗只把 `false` 当异常）；`last_collect` 工作台最近一次全量采集成功发布的时刻。局部登记、上限调整和告警确认不刷新这个时间。旧快照无协调记录时取文件修改时刻，没采集过为 `null`；`maint_until` 计划维护到何时（`labmon server maint`，不在维护为 `null`）。时刻是 epoch 秒。

## 账号与角色

| 角色 | 能做的 |
|---|---|
| 管理员 | 全部：项目的写操作、调度权重、组内服务器的一切（数据与平台操作，平台操作按账号允许公网）、账号管理（只在内网入口） |
| 普通用户 | 看自己的项目、获准使用的主机及自己项目所在的主机；能管理自己的项目与登记；可查看本人共享盘用量、自己持有的服务器状态与曲线；他人服务器、人员管理、全组明细与平台操作回 403 |

- 账号存在状态根目录下的 `users.json`（权限 600）：口令只存 PBKDF2-SHA256 加盐的哈希（`pbkdf2_sha256$轮数$盐$哈希`，60 万轮，比对用常数时间），设置码、会话、令牌只存 SHA-256。原文不落盘、不打印、不进日志与记录。
- 名字：字母开头，只用字母、数字与 `_ . -`，最多 32 个；不分大小写认。口令至少 8 个字符。
- **设置码**：加人、重置口令时给出（`XXXX-XXXX-XXXX`），是一次性激活码（不是登录口令），24 小时内有效、用一次作废。拿到的人在登录页「用设置码激活」里设口令，设好就登录。若误将真实未过期设置码当成口令提交给 `POST /api/login`，服务端在跑完锁定检查与完整 PBKDF2 后，仅当“真实登录名 + 60-bit 真实设置码”同时常数时间匹配（并在锁内复核未锁定且 `setup` 未变更）时返回 `409 {"error": "...", "need_setup": true}`（已过期返回 `400 {"error": "...", "setup_expired": true}`），不累加失败次数、不消耗设置码、不回传设置码原文；输错任意一方仍统一返回 `401 {"error": "登录名或口令不对"}` 并累加失败次数，零新增账号枚举面。
- **登录限速**：同一名字连着输错 5 次（口令与设置码一起算）锁 15 分钟，锁记在文件里、重启不清；同时发来的几次也算数：验完写之前按文件里最新的状态再查一次锁，已经锁上的对了也不收。不存在的名字同样计数、同样的回话、同样算一次 PBKDF2，试不出哪些名字存在。
- 最后一个管理员撤不掉、删不掉；页面上不能删自己、不能重置自己（改自己的口令在「我的账号」）。
- 每一笔账号改动（加人、改角色、重置、吊销、删除、建令牌、连着输错被锁）记进记录页「配置改动」（事件种类 `account`，只有管理员看得到）。

## 会话（浏览器）

- 登录成功种 Cookie `labmon_s`：32 字节随机，`Path=/; HttpOnly; SameSite=Strict`；经 HTTPS 的入口另加 `Secure`：公网入口、配了证书的内网入口（没 TLS 的内网入口不加：Safari 不在 `http://127.0.0.1` 上存带 `Secure` 的 Cookie）。
  反代加了前缀时由 nginx 的 `proxy_cookie_path` 把 `Path` 改成前缀，Cookie 不发给 TX 上别的服务。
- 30 天，滑动续期：用着就不过期（“最后用”至多每小时落盘一次，同时重发 Cookie）。看板服务重启不掉线。
- 重置口令、删账号时这人的会话与令牌立即失效（重置时本机命令行可加 `--keep-tokens` 留着令牌）；吊销会话、撤管理员都是下一次请求就生效（每次请求都查文件，按修改时刻缓存）。
- 没登录：页面（`/`、`/p/<id>/`）302 到 `login?next=<原路径>`（相对地址，浏览器带着 `#/…` 跳，登录后回到原处）；JSON 与 `/api/*` 回 401。页面定时取数据拿到 401 就回登录页。

## 令牌（命令行与脚本）

请求头带 `Authorization: Bearer <令牌>`。令牌是 `lm_` 开头的随机串，原文只在建时给一次（页面上显示一次、命令行写进文件），服务端只存 SHA-256。

| 作用域 | 能做的 |
|---|---|
| `read` 只读 | 看页面与数据（GET） |
| `project` 项目 | 项目的写操作：立即采集、调度的优先与暂停、搬与移除登记、项目配置、归档与恢复；含 `read` |
| `deploy` 部署 | 部署脚本：读数据、立即采集（`POST /collect`），管理员的另能部署与拉起 worker（[部署接口](#部署接口)）、核对通过后把问题报告推进为已部署（[问题报告](#问题报告)）；含 `read` |
| `reports` 问题报告 | 总控等待与分诊：读问题报告编号、报告人、提交时间与处置状态，写入分诊回执（`POST /api/report/triage`），按已关闭的公开单号把回执推进为已修复（`POST /api/report/fixed`）（[问题报告](#问题报告)）；不含 `read` 与任何高危运维权限 |
| `backup` 备份 | 备份脚本：读数据，管理员的另能取冷备（`GET /api/admin/backup`，[deploy.md「冷备与恢复」](deploy.md#冷备与恢复)）；含 `read` |
| `admin` 管理员 | 全部，含账号与平台操作；**默认 1 小时过期**（仅管理员在内网入口显式请求 `never_expire: true` / `labmon login --admin --never-expire` 时可签发长期有效令牌，公网入口一律 403 拒绝） |

- **实际权限 = 令牌的作用域 ∩ 角色能做的**：管理员全部，普通用户可建 `read`、`project` 令牌。角色变更后下一次请求重新计算交集，项目操作仍要核对对象。
- 浏览器会话另有一个 `account`：改自己的口令、建与吊销自己的令牌。令牌没有它：令牌不能再造令牌、不能改口令。
- 令牌不过期（`admin` 默认 1 小时过期，内网显式签发长期有效时 `until: null`），均可在「我的账号 → 安全与令牌」或侧栏底部「人员与账号（`#/people`）」里随时一键吊销。

```bash
curl -s -H "Authorization: Bearer $(cat ~/.config/labmon/deploy.token)" http://127.0.0.1:8765/overview.json
curl -s -X POST -H "Authorization: Bearer $(cat ~/.config/labmon/deploy.token)" -H 'Content-Type: application/json' -d '{}' 'http://127.0.0.1:8765/collect?fresh'
```

## 路由要的权限

照 `serve.ROUTES`（改权限只改它，这张表跟着改）：

| 路由 | 要什么 |
|---|---|
| `GET /login`、`GET /healthz`、`GET /manifest.webmanifest`、`GET /apple-touch-icon.png`、`POST /api/login`、`/api/setup`、`/api/logout` | 不要登录 |
| `GET /assets/<name>`（带内容哈希的静态 JS/CSS 白名单资源） | `read`（须登录，未登录回 401，不匿名暴露；仅查内存白名单，绝不访问任意文件系统路径） |
| `GET /intro.html`（按需图文版架构与算法介绍） | `read`（须登录，未登录照常跳转 `/login`；供帮助抽屉按需原地拉取并以 Shadow DOM 隔离渲染，按需读取仓库 `docs/intro.html`，绝不内联进主页，文件缺失返回 404） |
| `GET /`、`/overview.json`、`/records.json`、`/p/…`、`/api/me`、`/api/disk`、`/api/avatar/<name>`、`/api/project/<id>/config` | `read`（`/overview.json` 返回权限内作业最晚已知完成时间 `jobs_done_ts`（普通用户仅计本人项目含远景 ETA，管理员含可见公共主机与授权池项目）、项目摘要 `projects[].all_done_ts`（复走项目页口径，撤权裁车道时置 `null`）与时间轴最晚边界 `occ_plan_end`（含近景、`st="far"` 远景聚合桶与权限内有效聚合 ETA），并从投影主机 `status.plan` 剥离原始 `aggregate`；`/p/<id>/snapshot.json` 与 `/overview.json` 中推演瓶颈归因 `eta_reasons` 与可选保守完成上界 `eta_hi` 仅含纯枚举与数字且经 `clean_eta_reasons`/`clean_eta_hi` 白名单清洗，他人任务 `running[].prog_min` 由普通用户视图自动剥离，零隐私泄露；`/overview.json` 的 `projects[].totals`、`sched.projects[].totals`、`archived[].totals` 与 `/p/<id>/snapshot.json` 的 `totals` 统一导出项目永久累计用量 `{gpu_h, cpu_h, jobs, gpu_since?, cpu_since?, by_gpu?: [{gpu, gpu_h}]}`（全量持久化于 `labmon.db` 原表 `project_totals(project, gpu)`，按主机维度持久化于 `SCHEMA_VERSION=4` 新增独立正交表 `project_host_totals(project, host, gpu)` 并叠加在线主机在跑实时增量，保障平滑回退 v3 零报错；普通用户视角严格仅留本人项目完整累计；管理员视角经 `users._clean_sched` 对本人项目保留完整累计，对非本人项目严格仅按管理员可见主机 `detail_hosts` 从内部原始精度 `totals_by_host` 经 `store.merge_project_totals` 精确聚合并在终态统一舍入，绝不泄露当前或历史私有机卡型与用量，且投影结果一律剥离内部 `totals_by_host` 字段）；`/api/me` 另透出只读脱敏布尔字段 `push_configured: bool`（复用 `service.push_view` 唯一判定，浏览器与令牌会话均返回且绝不泄露推送密钥或地址）、内网/公网双入口根地址 `board_urls: {"lan", "public", "public_exact"}`、`has_ca`（优先采用 `[server].public_url` 完整公网地址）、管理员二选一开关 `ssh_setup: bool`（缺省 `false` 表示已配好，无需额外配 SSH）与轻量实验室 SSH 入口 `ssh_hosts: [{"id", "label", "ssh", "port", "pool", "tier", "tag"}]`（仅当 `ssh_setup == true` 时经 `users.accessible_ssh_hosts` 下发本人有权使用的活跃实验室 SSH 主机，`ssh_setup == false` 时直接返回 `[]`；严格排除他人机、个人电脑/个人独立机、借用机、已归还机、出站 Agent 机、临时机与回环/本机，普通用户不泄露无权池名，绝不含私钥路径或凭据且未登录 401 零泄露）；`/api/disk` 返回总盘概况与本人共享盘目录；`/api/avatar/<name>` 必须已登录，所有已登录用户共享已设头像并按账号名大小写不敏感解析，不存在或未设统一 `404`） |
| `GET /api/host/<id>/series.json`、`GET /api/pool/<id>/series.json?range=24h\|7d\|30d`、`GET /api/pool/<id>/queue.json?offset=0&limit=120`、`GET /api/overview/occ.json?days=N`、`GET /api/disk/detail.json`（总览重字段按需只读接口） | `read`（内外网登录态均可读，全部复走 `users.py` 唯一可见性与脱敏口径：`host/<id>/series.json` 默认返回原单机采样。带 `range=24h\|7d\|30d` 时限仍有使用权且有 `hosts[].shared_board` 的共享独立机，返回与池曲线同形的单机指标和占用。无明细权限时仅分本人和他人合计。范围非法回 `400`，无权或不存在回 `404`；`pool/<id>/series.json` 缺省 `range=24h`、非法回 `400`，复走 `pool.user_pools` 判定可见性且无权/不存在统一回 `404` 防枚举，零新增采集复用成员主机 `series/<hid>.jsonl`（保留 30 天，`24h` 按 10 分钟 144 桶、`7d` 按 1 小时 168 桶、`30d` 按 6 小时 120 桶，先单机单桶平均再整池汇总，去保活 GPU 均值、显存/CPU/内存空桶 `null` 断线）与 `store.usage_row_totals`/`running_job_totals`（跳过保活与代收）。两类分桶接口均按查看者、角色和窗口隔离缓存。时间戳 `ts` 为桶起点，尾桶截至 `end`，`summary` 各维度的 `peak_ts` 指向峰值桶起点。历史占卡把实计 `gpu_s` 均摊到让卡前的用卡区间，再取与查询窗口重叠的部分。缺 `gpu_s` 的旧行按完整墙钟均摊扣除挂起后的卡时，再截去让卡尾段。按主机和卡槽切分并发区间，优先用 `gi`，其次按 UUID 对应卡槽。同卡基础份额合计超过 1 时等比缩减，缺卡号时按整机卡数封顶。卡数依次取主机状态、池摘要和窗口内最近的非空采样，均无依据时只计占核。已结束任务仅扣除未回卡且短于全程的 `v_tail`，在跑任务计至有效 `vrel` 或采样截止时刻中较早者。每桶 `gpu` 用最大余额法按 0.1 卡分配，`others.gpu` 汇总已分配的他人份额，`gpu_h` 从舍入前的卡秒积分计算。占核和项目累计用量口径不变。管理员返回 Top-N 实名 + `其余合并`，普通用户返回 `mine`、`others`（全部他人合计，含未绑定或已退池历史）以及当前同池可解析显示名且有历史数据的 `members: [{label, gpu_h, cpu_h, gpu, cpu}]`（不含内部账号键或项目名，前端不把 `others` 与 `members` 重复相加）；`pool/<id>/queue.json` 复走 `pool.user_pools` 鉴权（无权/不存在统一回 `404`）与 `pool.pool_queue_all` 唯一排序及连续 `pool_rank`，支持 `offset`（`>=0`）、`limit`（`1..500`，缺省 120，非法回 `400`）及可选 `project`/`member` 筛选（严格先经 `users._waiting_rows`/`_anon_waiting` 脱敏后再筛选，普通用户传他人 `project` 恒返回空列表）。`member=account:alice` 按账号筛选，普通成员仅可查本人账号。`member=person:Alice` 按可见人员名筛选。省略前缀时，管理员优先匹配已有账号，普通成员优先匹配本人账号，其余按人员名。管理员按需补齐本页项目 `colors`/`proj_meta`，返回 `{pool_id, items, total, offset, limit, has_more, generated}`；`occ.json` 的 `days` 限于 `[1, 30]`，缺省 7。可加 `project=<id>` 查单项目历史与在跑任务。省略项目时默认返回全量未来推演（含混合推演近景之后的远景聚合桶 `st="far"`，带 `count`、池归属 `pool_plan` 或超限降级 `scope="component"`，原始池桶保留于 `occ["pool:<id>"]` 作为唯一计数来源；物理机 `occ_meta[hid]` 在授权裁剪后附 `far_agg`、`far_slots`（可承接的已授权池键）与 `far_join`（完整可见近景最晚结束与 `near_end` 的较大值），由前端在分片合并后衔接投影至物理机远景行），并支持 `plan_only=1` 搭配 `plan_from_h`/`plan_until_h`（或 `plan_from`/`plan_until`，按快照 `generated` 规整至整小时互斥桶）严格半开窗流式分段拉取未来推演与远景聚合桶（不含首屏窗外 `pinned` 保底行，取消 120 条上限，响应附 `plan_more`/`plan_end`，其中 `plan_end` 覆盖权限内完整近景与远景终点），经 `users.clean_occ` 脱敏他人项目（附成员显示名 `person` 与解析后的真实 `t1`；普通用户他人远景桶按 `(t0, t1, person, pool_plan)` 匿名合并 `count` 防泄露项目数）；`disk/detail.json` 管理员返回完整 `owners[].units` 与 30 天 `hist`，普通用户严格经 `disk.person_storage` 返回本人明细、脱敏后的「公共」资源分组只读明细（系统 `worker_home` 折叠为一级聚合体积并剥离 `top`），以及在具备同盘可用主机时经 `disk.member_totals` 附带同盘各成员只读总额 `by_person: [{name, b}]`；均走签名 LRU 缓存与强 `ETag`/`304`，快照缺失回 `503`） |
| `GET /fleet/<id>.json`（单台服务器 7 天曲线） | `read`；管理员全部可读，普通用户仅本人持有的服务器可读（`own="fleet_srv"`，核 `users.need_holder`；他人或不存在统一 403） |
| `GET /fleet/(op\|plan\|pools).json`、`GET /fleet/person/….json` 与下表未单列的 `GET /fleet/…` | `read`，只给管理员。`/fleet/op.json` 的 `boot[sid].needs_ka` 表示当前作业的 worker 待恢复，独立于 `op` 回执；`auto_recover` 另透出 `fault_recheck_s`（故障待修轻巡检周期，15 秒）、`retry`（提交前退避或全档满卡守候）、`tried`（含 `phase`/`submit_sent`）、`cooldown` 和下述 `progress`，不含策略。`platform.partial=true` 表示上次核对的作业总表首页截断，或有登记槽位因截断待确认，未登记作业和运行中 GPU 卡数统计可能不全。`platform.issues` 记录具体核对异常。`/fleet/plan.json` 支持可选查询参数 `gpus` 按卡数核算配额与规格余量，`/fleet/pools.json` 透出各池 `avail_gpus` 与 `exhausted`。 |
| `GET /fleet/recover.json`、`POST /fleet/recover/settings` | `admin`，仅限具备平台操作许可的管理员，公网另核 `public_ops`。读本地状态，写入须持主租约。见[故障恢复策略](#故障恢复策略)。 |
| `GET /fleet/grab.json` | `read`，只给管理员（`admin=True`）；返回目标池自动抢卡队列、倒计时、最近巡检摘要、`settings`（单一固定整数秒 `interval_s` 与 `default_wait_h`）、各任务多档位 `targets`/`matched_target`/`continue_upgrade`/`parent_task_id`/`followup_task_id`/`last_reason`/`actions`/`resolve_options` 与目标池规格候选摘要（零平台请求，支持 `ETag` / `304`）。 |
| `POST /fleet/grab/(preview\|create\|edit\|settings\|priority\|pause\|resume\|cancel\|reconcile\|resolve)` | `admin`，只给管理员且须具平台操作许可（`admin=True, ops=True`，公网另核 `public_ops`），写操作走 `lease.need`（备节点 409）。`preview` / `create` 同时兼容有序多档位数组 `targets: [{"pool", "spec"}, ...]`（去重保序、同池不可重复、1–5 档）与旧单池字段 `target_pool`/`target_spec`，以及 `continue_upgrade`（多档位默认 `true`，抢到次优档完成闭环后在单次原子锁事务内自动续挂更优档位 `targets[:matched_index]`，所有自动续挂子任务强制 `force_ack=false` 不继承强停授权）。`preview` 返回逐档 `target_checks`（`tier`/`pool`/`spec`/`resolved_spec`/`template_ok`/`free_gpus`/`unknown_free`/`quota`/`ok`/`reasons`/`reason_codes`，尚无余量快照时标 `unknown_free=true` 并提示余量待查）、`block_code` 与整体 `can_create`（至少一档有模板，或迁移已绑定源作业可在命中后补读模板），并按请求语言返回 `quota.note`/`reasons`/`block_reason`/`risks`；`create` 支持 `request_id` 幂等去重并允许满卡挂起（`migrate` 拒绝借用/升格常驻/共有池/多角色/目标含源池/重复源机，`open` 拒绝 `force_ack`）。源机身份变更暂停核对。受控续租或拉起同步更新 `source_job_id`，暂停期间的受控重开在 `resume` 时核验。外部换作业或缺少原绑定时，核实后更新作业 ID 并清除 `force_ack`、授权人和时间，本轮继续检查空闲。命中后按本地快照直发。明确容量拒绝回到 `waiting`，清除 `attempt` 与错误退避。结果不明转 `needs_reconcile`，不自动重提。`edit` 仅允许静止态（`waiting`/`paused`/`tripped`）任务在线修改（执行态与异常态返回 409），强制校验任务 `rev` 乐观锁（缺失/非整数 400、过期 409）并复用 `validate_task_spec(..., exclude_task_id=tid)` 与严格布尔解析，支持修改多档位 `targets`（兼容 `target_pool`/`target_spec`，变更时清除过期探测命中残留与非熔断错误退避）、`max_wait_h`（`0`/`null` 无限，正整数自当前时刻重算 `expires_at`）、`priority`（`0–9999`）、`force_stop`（兼容 `force_ack`，仅跨池迁移）、`continue_upgrade`、`note`，并可选通过独立 `settings_rev` 乐观锁原子更新队列固定巡检间隔 `interval_s`（`15..3600` 整数秒）且在存在 `waiting` 任务时重算 `next_check_at`，返回 `{task, settings, rev, settings_rev, msg, grab}`；`settings` 校验单一固定整数秒 `15 <= interval_s <= 3600`（默认 `60` 秒）、`default_wait_h`（`0`/`null` 无限或 `1..720`）与 `rev`/`settings_rev`；`priority` 支持 `order` 列表或单任务 `priority`（保留向后兼容）；`pause`/`resume`/`cancel` 拒绝在 `submitting`/`handoff`/`retiring`/`needs_reconcile`/`cleanup_failed` 期间草率取消并校验乐观版本 `rev`（冲突回 409）；`reconcile` 走 `op.json` 只读核对新旧作业状态绝不重提；`retire_old` 经 `op.json` 重新核对完整作业列表和原作业终态，排除同槽活跃替代作业后才清登记。`resolve` 支持 `retry_stop_old` / `retire_old` / `mark_cleaned` / `reset_waiting` 显式人工善后（仅 `cleanup_failed` 闭环且新机就绪/身份核验通过时触发阶梯续挂，`needs_reconcile` 不续挂）。 |
| `POST /fleet/pools/refresh`（只读刷新平台资源池余量） | `read`，只给管理员；仅主服务可写，公网入口另须开启账号许可（`users.can_ops`，命令行需 `admin` 令牌）；受 60 秒冷却节流与在途平台操作互斥，无有效会话时自动无感登录一次（确定性错误立即熔断，瞬态故障进入退避并返回错误，绝不连刷重试） |
| `POST /fleet/op/…`、`/fleet/probe/…`、`/renew/…`（平台操作） | `admin`，只给管理员；公网须开启账号许可（全链路无感自动登录，已移除 `/fleet/op/captcha` 与 `/fleet/op/login`；`POST /fleet/op/reconnect` 在在线态、退避态、熔断态、冷却态与手动退出态均可立即重置并单次自动重连；`POST /fleet/op/auto_config` 同步支持 `auto_relogin`/`auto_relogin_lead_h`/`auto_relogin_cool_min`；`POST /fleet/op/open` 另支持可选正整数 `gpus` 指定单容器 `allocatedQuantity` 且保持 `machineAmount=1`，提交前按 GPU 卡数核对池配额与平台余量） |
| `POST /renew/<id>/reserve`、`/cancel`、`/release` | 同上。预备和取消预备传 `{}`。取消预备不能解除续租后的 `held` 保护。核对文件后用 `release`，传 `{"t": 1794000000.125}`，其中 `t` 原样取自当前按钮对应的 `hosts[].renew.t`。取消遇到保护、放行时保护不存在或标识不符均返回 409，请刷新后核对。 |
| `POST /fleet/merge/preview`（同节点合并预览） | 仅具平台操作许可的管理员（`admin=True, ops=True`，公网另核 `public_ops`）。本地预览，不连平台。传 `ids` 列表，可选 `person`、`ack` 列表、`fallback_single`（单卡保底）和 `fallback_grab`（失败后自动抢卡）。两个开关均为布尔值，默认 `true`，类型不符回 400。至少选 2 台在用机，须同池同物理节点规格、具备克隆配置，无借用、托管常驻或活跃及待善后抢卡锁。缺规格、多角色或总卡数超单节点上限等冲突回 409。返回 `{ok, ids, pool, private, spec, spec_name, spec_max_gpus, gpus, holder, person, job, to_me, mine, port, port_why, nodes, image, image_src, run_cmd, fallback_single, fallback_grab, sources, need_ack_ids, unacked_ids, need_ack, items, warnings, can_merge, block_reason, after, checked_at}`。`sources` 逐台含 `id/holder/label/job/port/mine/gpus/state/work/lw/blocked/need_ack/acked/risk`。`warnings` 说明已开启的补救措施和抢卡目标。 |
| `POST /fleet/op/merge`（执行合并） | 权限和入参同预览，须主服务且内网连通。停旧前核对实时作业、逐台确认风险（`ack`）、准备两份提交配置和作业基线。并发停旧，每 0.2 秒查终态。全部确认后一次写入各机 `stopped=true` 和主选机 `submit_sent=true`，立即提交。仅明确容量拒绝时每 0.15 秒重试。开 `fallback_single` 时多卡窗口 1.5 秒，首次拒绝 0.3 秒后最多查 3 次原规格。单次超时取 0.4 秒与剩余时间的较小值，剩余不超过 0.05 秒时跳过查询。余量大于零且少于目标或窗口耗尽时立即切 1 卡。单卡或关闭单卡保底时的多卡窗口为 4 秒。结果见 `GET /fleet/op.json` 的 `op`，含两个开关。成功时 `op.conn` 含 `merged_from`、`target_gpus`、`fallback_single_used`，保底成功另含 `fallback_reason`。若 `fallback_grab=true`、旧机已全部停下且清理完毕、无新机登记、最终明确因容量被拒且 `submit_sent=false`，主节点在原池原规格创建 `mode=open`、`priority=0` 的补开任务，目标为开启单卡保底时的 1 卡，否则为合并目标卡数。合并仍记失败，仅建单成功时返回字符串 `op.fallback_grab_task_id`，可用它匹配抢卡队列的 `id`。`op.error` 和失败通知含任务编号与卡数，建单失败则附原因和手动补建提示。提交超时、结果不明、鉴权失败或其他拒绝均不重提、不切单卡、不建单。 |
| `POST /fleet/op/platform_fault`（`{"id":"srv-a","marked":true}`） | 仅内网管理员且持主服务租约。按平台登记 ID 标记或解除，成功返回 `{"ok":true}`；解除时同步清冷却与未提交失败标记并立即唤醒工作台复检（不清除已发提交硬熔断）。授权可见的主机和平台服务器快照以可选 `platform_fault` 对象提供 `since`、`t`（Unix 秒）、`src`（`auto` 或 `manual`）与 `reason`。 |
| `POST /fleet/op/remove`（`{"id":"srv-i"}`） | `admin`，只给管理员，公网须开启账号许可（`users.can_ops`）且仅主服务可写（备节点回 409）。经 `_platform_slot()` 与 `op.json` 原子互斥保护，仅放行已登记的非自用组内机、非托管常驻/非入池、非借用或归还中、无活跃/待善后自动抢卡任务、当前掉线、非故障待修且具备有效 `stopped_evidence.identity_ok` 停机证据的服务器；复用唯一 `_drop` 删登记链路清理 `hosts.toml` 与过期停机告警，不发平台停机请求，保留 `boot.json` 开机模板与历史曲线并写审计与事件。组内服务器快照同步以 `platform_stopped: true` 标记已停机、排除出 `quota` 运行中卡数并透出 `private_stopped`/`public_stopped` 与管理员态 `can_remove: true`；`/fleet/op.json` 的 `auto_recover.tried` 同步透出与 `_is_submit_hard_tripped` 同源的 `hard_tripped` 布尔标记。 |
| `POST /fleet/op/ka`（`{"ids":["srv-a"]}`） | 沿用平台操作权限。自用与升格常驻主机可[继续恢复](fleet.md#续租)，借用中禁止手动调用，普通组内机走保活脚本 |
| `POST /api/fleet/register`（一键将「与平台核对」发现的未登记运行中 SCM 作业登记为组内服务器） | `admin`，只给管理员，只在内网入口（`lan=True`，不随公网平台许可开放，仅主服务可写，备节点回 409 `standby`）；入参 `{"job_id", "holder"?, "id"?}`，与 `/api/fleet/adopt` 共用未登记复核与全量防重校验，原子写 `[[fleet.servers]]`（含多卡 `gpus` 与显式 `manage = false` 仅监控）+ `boot.json` + 自动补齐人员名册 + 清旧主机密钥并消除未登记告警（不装 worker），随后唤醒看板采集探活 |
| `POST /api/fleet/adopt`（一键纳管「与平台核对」发现的未登记运行中 SCM 作业为自用主机） | `admin`，只给管理员，只在内网入口（`lan=True`，不随公网平台许可开放，仅主服务可写，备节点回 409 `standby`）；入参 `{"job_id", "id"?, "label"?}`，要求当前管理员已绑定人员（`users.person_of`）并通过热/离线复核与全量防重校验，写 `[[hosts]]` + `boot.json` + 清旧主机密钥、共享盘遗留借用指令与本机旧状态并自动拉起 worker |
| `POST /sched/weight`（调度权重） | `project`，只给管理员 |
| `POST /sched/…`、`/project/…`、`/reg/…`、`/p/<id>/collect`、`GET /p/<id>/collect/status.json`；`PUT /api/project/<id>/config` | `project`（含 `POST /project/compute` 设置项目可用算力范围，按 `users.need_project` 核，仅主服务可写） |
| `POST /collect`、`GET /collect/status.json` | `project` 或 `deploy`，只给管理员（普通用户用 `POST /p/<id>/collect` 采自己的项目） |
| `GET /api/admin/deploy` | `deploy`，只给管理员，只在内网入口（支持可选 `?diag=1` 按需返回轻量只读进程自诊） |
| `GET /api/admin/backup`（冷备，回 `.tar.gz`） | `backup`，只给管理员，只在内网入口 |
| `POST /api/admin/deploy`、`/api/deploy/tell` | `deploy`，只给管理员，只在内网入口（`/api/deploy/tell` 仅主服务可写，备用看板回 409） |
| `POST /api/admin/tell` | `admin`，只给管理员（管理员令牌或管理员浏览器会话，仅主服务可写，备用看板回 409）；可向任意活跃项目的实验会话发送定向提醒 |
| `GET /api/reports`、`POST /api/report/triage`、`POST /api/report/fixed`（[问题报告](#问题报告)） | `reports`，只给管理员（`admin` 令牌与管理员浏览器会话兼容；仅主服务可用，备用看板回 409 `standby`） |
| `POST /api/report/deployed`（[问题报告](#问题报告)） | `deploy`，只给管理员，只在内网入口（仅主服务可写，备用看板回 409 `standby`） |
| `POST /api/worker/start` | 双路径鉴权（`own="worker_ctrl"`）：管理员须在内网入口且具 `deploy`（或 `admin`）作用域（公网回 404），且对个人主机经 `users.need_host_manage` 严格仅放行机主本人（被共享管理员同样 403）；普通用户可用 `project` 令牌或浏览器会话对本人名下独立外部主机（`users.need_external_host`）自助启动 worker（不限内网/公网入口），非本人主机/集群机/公共固定机一律 403；仅主服务可写（备用回 409） |
| `GET /api/hosts`、`GET /api/client/ca.crt`、`GET /api/client/install.sh`、`GET /api/client/ephemeral.py`、`GET /api/client/agent.py` | `read`，Agent 脚本须由近期仲裁确认的主节点提供 |
| `GET /api/agent/source` | 仅常驻 Agent 专用令牌，须由近期仲裁确认的主节点提供。禁止查询参数，源码上限 1 MiB |
| `POST /api/agent/sync`、`GET /api/agent/poll`、`POST /api/agent/ack`、`GET /api/agent/bundle`（出站 HTTPS Agent 主机通道） | 专用主机令牌（`lma_...`，常驻机绑定单台 `host_id`，临时 Agent 绑定 `(host_id, instance_id, project)` 且 25h 硬过期，与账号会话/用户令牌彻底隔离）；仅主服务可用，备用回 409 `standby`；`sync` 上限 16 MiB、`ack` 上限 512 KiB，均支持 `Content-Encoding: gzip` 限额解压（解压前后均不得超限，不支持编码回 415，损坏流回 400），`sync` 另支持两级内容哈希跳过、清单级增量合并与临时 Agent 的 `ephemeral_meta`；临时实例被请求停止时 `poll`/`sync` 秒级返回 `action: "stop"`，释卡待确认期间仅允许收尾 `sync`，确认后吊销临时令牌 |
| `POST /api/fleet/manage`（组员服务器切换接入本人调度 / 仅监控） | `project`；`own="fleet_manage"`：接入和退出均限持有人本人（`users.need_holder`，非持有人或不存在 403），管理员本人另须具平台操作许可（`users.can_ops`）；仅主服务可写 |
| `POST /api/ephemeral/register`（通用临时 Agent 注册） | `project`；`own="body"`，单请求 ≤ 128 KiB，仅主服务可写（备用回 409 `standby`）；校验 `project` 归属（`users.need_project`），非 Colab 须传非空 `kind`（如 `custom`、`ephemeral`）。旧版缺省 `kind`、`kind=colab` 或自填 `colab_pool` 返回 410（`code=colab_launch_retired`，`error` 含迁移命令）。托管池由供给端校验后在服务内注册。通用实例写临时记录并预置初始 `sched.json`（`standalone=true`、`allowed_projects=[project]`、`lease_deadline=ttl_end`），颁发 25h 有效、绑定 `(host_id, instance_id, project)` 的临时受限 `lma_` Agent 令牌（绝不写入 `hosts.toml`） |
| `POST /api/ephemeral/push`（推模式临时主机心跳上报） | `project`；校验 `project` 归属（`users.need_project`），单请求 ≤ 128 KiB，仅主服务可写 |
| `GET /api/ephemeral/colab`、`POST /api/ephemeral/colab`（个人 Colab 额度摘要） | `GET` 要 `read`，`POST` 要 `project` 或浏览器会话（`own="self"`，单请求 ≤ 8 KiB，仅主服务可写）；按登录用户严格隔离，仅本人可见；底层统一落盘至本人默认 1 人池 `colab:<user>`（SQLite v6） |
| `GET /api/account/google-email`、`POST /api/account/google-email`（本人 Google 邮箱） | 浏览器会话（`account`，`own="self"`，纳入 `CLI_READS`，备机读回 409 `standby`）；写仅接受 `{"google_email": string\|null}`（空字符串/null 清空），仅主服务可写，返回 `{ok, google_email, revision, affected_pools?}`；邮箱存于 SQLite v6 `account_google`，绝不进 `/overview.json`、`ME` 或通用账号列表 |
| `POST /api/account/drive-auth`（本人 Google Drive 首次授权完成态） | 浏览器会话或项目令牌（`("project", U.ACCOUNT)`，`own="self"`，仅主服务可写，备机回 409 `standby`）；严格仅接受 `{"authorized": true\|false}`（拒收任何多余/凭据字段，绝不存储 token），更新 SQLite v11 `account_google.drive_auth_at`（`float \| null` 秒时间戳，随 `GET /api/me` 与页面 `ME` 暴露），返回 `{ok, drive_auth_at}` |
| `GET /api/colab/invitations`（本人待接受 Colab 池邀请） | `read`，`own="self"`（纳入 `CLI_READS`，`Cache-Control: private, no-store`）；返回 `{invitations: [{invite_id, pool_id, label, invited_at, status: "pending"}]}`，不含池余额、成员、目录或他人邮箱 |
| `GET /api/colab/pools`、`GET /api/colab/pools/colab:<owner>`、`GET /api/colab/pools/colab:<owner>/ledger`、`GET /api/colab/pools/colab:<owner>/series?range=24h\|7d\|30d`（兼容 `?win=`）（统一 Colab 池列表、详情、按人 CU 拆账与历史趋势） | `read`；`own="colab_pool"`：默认仅正式池成员可见，管理员可显式全景只读；`GET /api/colab/pools` 返回 `{pools, invitations}`（两类数据分离，纳入 `serve.CLI_READS`，`private, no-store`，备机回 409 `standby`）；每条池记录透出 `is_owner`/`role`（`"owner"\|"member"`）、`virtual`、`effective_targets`、`host_summary.active_cards_count`、七项 Drive 同步与共享体检字段（`sync_protocol`/`drive_sync_ready`/`drive_scope_level`/`drive_share_ready`/`drive_setup_code`/`drive_checked_at`/`drive_share_protocol`）、`effective_require_drive_sync` 及本人 `my_drive`（在列表与详情处于 `shared` 时附服务端规范 `folder_id`/`webViewLink`/`can_fetch: null`）；池详情对池主返回完整状态（含 `lots`/`subscription`）、其他成员只读共享摘要和本人目录，见 [Drive 分区](#drive-分区)；`/ledger` 返回万分之一 CU 整数守恒估算拆账；`/series` 按本地时间对齐时段，按 10 秒对齐查询截止时间，见[历史与排队](#colab-池历史与排队) |
| `GET /api/colab/pools/colab:<owner>/timeline?days=<1..60>` | `read`，仅正式池成员。返回单池时间线，见[历史与排队](#colab-池历史与排队) |
| `GET /api/colab/pools/colab:<owner>/queue?offset=0&limit=50` | `read`，仅正式池成员。返回 `{items,total,offset,limit,has_more}`，见[历史与排队](#colab-池历史与排队) |
| `GET /api/colab/pools/colab:<owner>/result?project=<id>&job_id=<整数>[&attempt_id=<尝试>]`（Colab 池本人任务交付定位与取回命令） | `read`；校验项目权限（`users.need_project`）、当前正式池成员（`need_pool_member`）与任务提交者为本人，成功响应 `Cache-Control: private, no-store`，返回 `{job_id, attempt_id, pool_id, drive_result}`；任务编号非法回 400，权限不符、已撤权、目录绑定已变更或无可见交付记录按鉴权回 403/404；前端严禁自拼 Drive URL |
| `GET /api/colab/pools/colab:<owner>/members`（Colab 池成员管理三分区视图） | 浏览器会话（`account`），仅池主或同为本池正式成员且角色与实际作用域均为 `admin` 的管理员可读（`private, no-store`，纳入 `CLI_READS`）；单次快照事务返回 `{active, pending, revocations}`，**仅此管理接口返回其他正式成员的 Google 邮箱**，且不下发其他成员的 Drive 目录链接 |
| `POST /api/colab/pools/colab:<owner>/(config\|members/add\|members/withdraw\|members/remove\|members/retry-share)`、`POST /api/colab/pools/colab:<owner>/members/(accept\|decline\|leave)`、`POST /api/colab/pools/colab:<owner>/drive`（Colab 池配置、邀请确认制成员管理与 Drive 按人摘要上报） | 仅主服务可写（`lease.need`）。池主写操作（`config`/`members/add`/`members/withdraw`/`members/remove`/`members/retry-share`）需 `project` 或浏览器会话（`own="colab_pool_owner"`，含权重与公共资源策略）：`members/add`（`{user}`）发送待接受邀请并返回 `{ok, invite_id, pool_id, user, status: "pending"}`（不直接入池）；`members/withdraw`（`{invite_id}`）撤回邀请；`members/remove`（`{user}`）同事务取消待跑任务、停运行任务并登记 Drive 撤权意图；`members/retry-share`（`{user}`，含离池撤权失败用户）触发目录授权/撤权重试。受邀人/成员本人操作（`members/accept` `{invite_id, google_email?}`、`members/decline` `{invite_id}`、`members/leave` `{}`）严格要求浏览器账号会话（`account`，普通项目令牌不能代替确认），详见[邀请确认制与 Drive 自动共享](#colab-池成员邀请确认制google-邮箱与-drive-自动共享)。`drive` 仅池主可写（`own="colab_pool_owner"`） |
| `GET /api/colab/pools/colab:<owner>/host`、`POST /api/colab/pools/colab:<owner>/adopt`（Colab 池供给侧状态、托管/手工热卡与一键收编） | `host` 需 `read`（`provider` 附五项 Drive 体检字段）、`adopt` 需 `project` 或浏览器会话，均走 `own="colab_pool"`（成员可读，管理员可全景只读，收编仅池主）；[按名称或端点收编手工卡](#colab-池手工卡收编) |
| `POST /api/colab/pools/colab:<owner>/provider/token`、`POST /api/colab/pools/colab:<owner>/grab/(settings\|pause\|resume\|cancel\|reconcile\|try_now)`、`POST /api/colab/pools/colab:<owner>/manual/stop`、`POST /api/colab/pools/colab:<owner>/cards/release`、`POST /api/colab/pools/colab:<owner>/sync`（供给侧令牌、自动抢卡控制、空闲热卡释卡与即时同步） | `project` 或浏览器会话，`own="colab_pool_owner"`（仅池主，`cards/release` 也允许池内管理员，均受 `lease.need` 约束）；令牌仅存 SHA-256 哈希（`lmcp_` 前缀，与用户令牌及 `lma_` 主机令牌隔离），支持颁发、轮换与即时撤销；抢卡控制支持多档位 `targets=[{accel, high_mem}]`、单一固定巡检间隔 `interval_s`（`15 <= interval_s <= 3600` 整数秒，新池默认 `30` 秒、取消随机区间抖动，历史落盘 `min_s`/`min_min` 仅保留只读迁移兼容）、默认无限守候（`default_wait_h` 缺省 `null`，界面回显 `0`，显式正整数 1–720 小时生效，不影响 SCM 算力池默认 48 小时）、[按账号会话、档位和请求限流分别退避](#colab-池并发与抢卡)、`try_now` 立即试抢（供给端离线/自动冻结、切主冻结或 429 限流冷却期回 409）与异常任务只读对账，严禁跳过对账直接取消或恢复在途提交任务；单任务 `resume` 仅恢复当前任务状态并返回 `lease_frozen`，绝不隐式解除整池冻结，仅池主显式 `POST /grab/settings` `{unfreeze: true}` 可解除切主冻结；`cards/release` 释放 `warm_idle` 受管热卡（复用两阶段释卡；若检测到未确认实验结果，返回 `result_held: true` 并保留实例转入结果抢救，绝不误报已停），也支持对已通过无凭据安全核验的取消恢复卡传入 `instance_id`、`confirm_recovery_cancel: true` 与 `recovery_generation` 由池主或池内管理员确认释卡（无权回 403，缺确认、代次或实例变化、证据过期或交付未确认回 409，同代重复提交幂等返回）；`sync` 向在线供给端下发白名单 `sessions` + `usage` 只读同步指令（15 秒防连刷节流） |
| `GET /api/client/wheel` | `read` 或有效的 `PROVIDER` 令牌，仅主看板受理。供给令牌不授予其他客户端分发或用户接口权限。 |
| `GET /api/colab/provider/poll`、`POST /api/colab/provider/(heartbeat\|ack)`（Colab 供给侧本机守护出站 HTTPS 长轮询通道） | 专用 `PROVIDER` 作用域（`Authorization: Bearer lmcp_...`，与用户及普通主机 Agent 彻底隔离；仅主看板受理，备机返回 409 `standby` 触发多入口自动切流）；仅允许硬编码白名单操作（`ping`/`sessions`/`usage`/`new`/`launch_worker`/`keepalive`/`drive_sync`/`stop`/`adopt_check`/`drive_grant`/`drive_revoke`），非白名单操作统一 403 拒绝；心跳与回执含[供给健康与独立看门狗字段](#colab-池供给健康独立看门狗与结果抢救)及[Drive 共享体检与权限协议](#colab-池成员邀请确认制google-邮箱与-drive-自动共享) |
| `GET /api/ephemeral/usage`（临时主机近期用量汇总） | `read`；仅支持 `days=7\|30`（默认 7，非法回 400）；普通用户按 `users.access(who).projects`、管理员默认按本人和无主项目过滤，全景覆盖全部登记项目 |
| `POST /api/ephemeral/<host_id>/stop`（临时主机单向远程安全停机，可传 `instance_id`，实例已更换回 409） | `project` 或浏览器会话（`own="ephemeral_stop"`，仅主服务可写）；普通用户对不存在或含他人项目的实例统一回 403 防枚举，已离线回 409；管理员不存在回 404 |
| `POST /api/ephemeral/cleanup`（清理已结束临时主机记录） | `project` 或浏览器会话（`own="ephemeral_cleanup"`，上限 8 KiB，仅主服务可写）；普通用户按本人项目、管理员批量清理按 `users.admin_projects(who)` 过滤（不误删他人临时主机记录），活跃在线实例拦截回 409，仅删状态与曲线、保留 `usage.jsonl` |
| `GET /api/projects` | `read`，仅列工作台可见项目，含已归档项目 |
| `GET /api/project/<id>/(status\|disk\|records)`（实验会话的只读命令） | `read`；未登记返回 404，普通用户访问已登记的非本人项目返回 403（`users.need_project`） |
| `POST /project/owner`、`/project/delete` | `admin`，只给管理员 |
| `GET /api/queue/ls`、`GET /api/queue/log`（受控队列查看与受限任务日志尾部读取） | `read`；`own="queue"`：必传 `project`，普通用户仅可查本人项目与有权使用的主机/共有池/Colab 池（`colab:<owner>` 及消歧写法 `colab:<owner>:<jobs>` 仅池成员可查，0 台在线 VM 可用，非成员含非成员管理员一律回 403 防枚举），备用看板回 409 `standby`；`/api/queue/log` 强制校验已登记队列与日志路径围栏（最多 64 KiB / 1000 行，Colab 池支持 `?attempt_id=<本次执行ID>` 按租约实际路径读取运行日志，执行结束或实时通道不可用时读取本次快照，目录围栏/权限 403/400 透传原状态码，绝不让看板扛长期日志归档）；SSH 与 Agent 通道统一经 `link.link_for(h)` 调用唯一实现 `worker/ops.py`，主机不支持的操作统一返回 `caps.supports(caps, "queue_ops:<op>")` 的中文原因 |
| `POST /api/queue/(add\|rm\|move\|par\|new\|kill\|retry)`（受控队列原子增删挪行、调并行数、新建登记、终止与重跑失败任务） | `project`；`own="queue"`，仅主服务可写。单次 JSON 请求体最多 256 KiB，超限返回 HTTP 413、含实际字节数和上限的 JSON 错误及 `Connection: close`。强制核 `users.need_project`、`users.need_host`/池成员（`colab:<owner>` 与 `kill` 消歧目标 `colab:<owner>:<jobs>` 走 SQLite v5 原生队列，0 台在线 VM 可完整操作，复用 `worker.pure.after_closure`、`worker.ops.check_cycle` 与 `waits.board_deps_snapshot`，明确拒绝跨后端 `move`、`gang=` 与 `--env-from`；Colab 池 `kill` 默认 `release=false` 保卡停单、仅池主或池内管理员可显式 `release=true` 两阶段排空后释卡并支持 `requeue`，仅对带停止意图的任务维护 4 阶段反馈；`retry` 复验原提交者仍在池内；`rm` 不级联销毁 `colab_attempts` 历史）、目标登记/运行实例归属 `project` 与共享盘一级目录归属、池与主机目录围栏，远端编辑统一经 `link.link_for(h)` 调度 `worker/ops.py` 执行（不支持操作按 `caps.supports` 拦截），每次写入记入 `queue_edit` / `kill` 审计日志 |
| `POST /api/wait`、`/api/project/<id>/check`、`/api/project/<id>/ack-no-work`、`/api/project/init`、`/api/worker/(add\|rm\|status\|fit\|clean\|reset-hist)`、`/api/override/(pause\|resume\|unpause\|focus\|unfocus)`（[命令行](#命令行162)） | `project`；`ack-no-work` 按 `own="path"` 校验项目已登记且仅项目主人或管理员可操作（其余用户 403、备节点 409），`wait` 等权限规则不变；普通用户仅可操作本人名下项目的暂停与优先（`focus`/`unfocus` 仅在同一人名下多个项目间排前，不越过他人，带 `--host` 同 `pause` 校验可用主机）；暂停与恢复另核是不是本人下的，项目级的与带 `--host` 的同一条（`users.need_pause`），单机指令仅回显当前目标项目；`worker/status` 普通用户查具体单机（以及管理员查他人共享给自己的个人独立机）按本人项目集合脱敏并复用 `other_load` 匿名聚合他人负载；`worker/fit` 与 `worker/clean`（含共有池 `pool[:<id>]` 按池内在线主机汇总清理）普通用户以及在他人共享个人机上的管理员均必须指定本人名下 `--project`；`worker/reset-hist` 必传 `project`，且 `tag`/`name`/`all_tags` 至少传一项（`all_tags` 为布尔值且与 `tag`/`name` 互斥） |
| `GET /api/hosts/external/candidates` | `read`；所有已登录用户（普通成员与管理员）均可调，返回所有已登记账号的精简脱敏列表 `{"candidates": [{"name", "person", "avatar_v"}]}`（按账号名排序，零 `role`/令牌/口令/会话等敏感字段），供公共固定机与个人主机可视化选人芯片共用 |
| `POST /api/hosts`、`PATCH /api/hosts/<id>`、`POST /api/hosts/external`、`PUT /api/hosts/external/<id>`、`PATCH /api/hosts/external/<id>`、`DELETE /api/hosts/external/<id>`、`POST /api/hosts/external/<id>/(test\|key\|token)`（外部主机双入口） | `project`；支持 `transport = "ssh" \| "agent"` 与防卡顿软上限 `mem_quota_gb` / `vram_quota_gb`。公共固定独立机一律 `owner` 留空，凡填了 `owner` 的独立机均视为个人独立主机。管理员按 `users.can_ops`（内网或已开公网平台操作，命令行需 `admin` 令牌），仅可管理公共固定机（`owner` 留空）与本人名下个人独立机，**他人个人独立主机（即便已共享给该管理员）一律 403 不可修改、删除、测连通或轮换密钥/令牌**；公共独立机传 `users: ["*"]` 开放给全员，传名单仅开放给指定成员，传 `[]` 收回共享并保留接入。新建时开放或首次开放且未指定权重时，`weight_pool` 优先取 `pool`，否则取首个共有池，无池则均分。已有本机权重和显式均分保留。切换池只传 `weight_pool`，指定成员时仅授权成员及管理员的权重生效。传 `weight_pool: null` 解绑，省略 `member_weights` 沿用当前有效权重，传 `{}` 均分。删池同样沿用有效权重。绑定时同时提交变更的 `member_weights` 会写回池，仅限内网管理员，越权回 403。管理员 `GET /api/hosts` 可见 `can_share`、`default_weight_pool` 和当前生效的权重。普通用户仅可自助增删改测本人名下个人外部机（上限 `USER_EXT_HOSTS = 3` 台，强制 `standalone=true`、`share="private"`，`ssh` 模式强制 `ssh_key="managed"`、`agent` 模式自动颁发绑定单台的 `lma_` 令牌，禁 `ssh=""`、回环/链路本地与组内机冲突，`users.need_external_host`），且可经 `PUT`/`PATCH` 的 `users` 字段主动共享给指定成员（含管理员，自动校验存在性、规整大小写并置机主于首位，传空串或空列表清空共享）。撤回共享或从 `["*"]` 收紧为指定成员时默认温和收尾（立刻刷新该主机 `sched.json` 的 `allowed_projects` 停放新任务，在跑任务自然跑完，经 `records.tell(pid, "host_share", ...)` 通知被撤回者的受影响项目）；传 `force_stop_revoked: true` 时经 `queuectl.kill_job` 精准终止被撤回账号在本机的在跑任务（绝不误伤机主与其他成员），回执 `revoked_summary` 仅返脱敏计数 |
| `POST /api/worker/(stop\|limit)` | 双路径鉴权（`own="worker_ctrl"`）：管理员须具 `admin` 作用域，且对个人主机经 `users.need_host_manage` 严格仅放行机主本人（被共享管理员同样 403）；普通用户可用 `project` 令牌或浏览器会话对本人名下独立外部主机（`users.need_external_host`）及全部在用项目均归本人的在线临时 Agent 主机自助停止与限流 worker，非本人主机一律 403 |
| `POST /api/override/target-pause`、`/api/override/target-resume` | 内网管理员（`admin=True, lan=True`），写入前复核登录、主机管理权及主租约。普通用户 403，公网入口 404。 |
| `POST /api/override/(drain\|undrain)` | 双路径鉴权（`own="drain"`）：常驻主机仅给具备 `admin` 作用域的管理员（个人主机另核 `users.need_host_manage` 严格仅放行机主本人）；普通成员凭 `project` 令牌或浏览器会话可排空或恢复在线临时 Agent 主机，须拥有全部在用项目 |
| `POST /api/borrow`、`/api/host/(return\|restore)` | `admin`，只给管理员；公网须开启账号许可；`/api/host/(return\|restore)` 对个人主机经 `users.need_host_manage` 严格仅放行机主本人 |
| `GET /api/projects/<id>/escalations`、`POST /api/projects/<id>/escalations` 和 `POST /api/projects/<id>/escalations/resolve` | 项目主人或管理员可读，读需 `read`。写需项目写权、`project` 且限主服务 |
| `GET /api/notify/prefs`、`POST /api/notify/prefs` | 本人浏览器会话（`account`），仅主服务可写 |
| `POST /api/me/lang` | 本人浏览器会话（`account`），仅主服务可写，普通成员和管理员均可用 |
| `POST /api/password`、`/api/tokens/add`、`POST /api/revoke`、`/api/push`、`/api/push/test`、`POST /api/account/avatar`、`DELETE /api/account/avatar` | 浏览器会话（`account`；头像写操作另过 `lease.need`，仅主服务可写） |
| `GET /api/users`、`POST /api/users/…`（账号管理） | `admin`，只给管理员，只在内网入口；`POST /api/users/add` 接受可选布尔 `ssh_setup`（缺省 `false`），`POST /api/users/ssh-setup`（`{"name", "enabled"}`）切换「连服务器 SSH」开关并记入「配置改动」审计；`GET /api/users` 另透出看板双入口 `board: {"lan", "public", "public_exact", "has_ca"}`、各成员开关 `users[].ssh_setup` 与只读 `users[].has_lab_ssh`（复用 `users.accessible_ssh_hosts`，不暴露主机明细）、按 `queuectl.user_root_prefix_for` 展开的目录围栏摘要 `users[].root_prefixes` 与活跃池摘要 `pools`（供精简接入指引复用，绝不含设置码与私钥）；管理员从公网入口来时，人员页的「账号与权限」只说一句要从内网入口管理 |
| 没登记的路径 | GET 按 `read`，POST、PUT 按 `admin` 且只给管理员（新写路由忘了登记时从严） |

删账号涉及常驻 Agent 个人机时，备用节点在清理前返回 409 和 `"standby":true`。

备用的看板服务（[服务租约](deploy.md#主与备用服务租约)）上，除登录、账号（`/api/login|setup|logout|password|tokens/add|revoke`、`/api/users/…`）与部署（`POST /api/admin/deploy`）外的写请求一律回 409，说明备用原因（持有人与接管时间、租约损坏或加锁失败等），带 `"standby": true`（命令行据此接着试 `client.toml` 里的下一个地址，`serve.standby_ok`）；GET 照答（命令行读的 `GET /api/hosts`、`GET /api/projects`、`GET /api/disk`、`GET /api/colab/pools`、`GET /api/queue/(ls|log)`、`GET /api/project/<id>/config`、`GET /api/project/<id>/(status|disk|records)`、`GET /api/client/(wheel|agent.py)`、`GET /api/reports` 除外：同样回 409 `standby`，备用上的登记是旧的，`serve.CLI_READS`），`/` 与 `/overview.json` 的 `server` 换成此刻的主备。

不过时：没登录或凭据失效 401（页面拿到它就回登录页），没权限 403（改口令时原口令不对也是 403：会话还有效），锁着 429，回 `{"error": "一句人话"}`。

### 自动续租等待状态

管理员的 `/overview.json` 在 `fleet.ops.auto_renew` 中返回 `blocked`（槽位 ID 到本地化说明的映射）和 `blocked_quiet`（其中仅需展示说明的槽位 ID 数组）。旧快照缺少数组时，所有阻断仍告警。普通用户看不到运维字段。

### 故障恢复策略

`POST /fleet/recover/settings` 按登记 ID 整项替换。请求示例为合成数据。

```json
{"sid":"srv-e","enabled":true,"fallback_targets":[{"pool":"pool-private","spec":"s1"},{"pool":"pool-backup"}],"wait_s":180,"force_ack":false}
```

- 必填 `sid`、布尔值 `enabled`。第 1 档为原池原规格，不能提交或覆盖。启用时按优先级传 1–4 个不同的备选池，不含原池。`spec` 省略或空字符串时自动匹配。沿用抢卡迁移资格、规格和模板校验。禁用可省略备选，仅关闭后续回退，全局拉起、单机豁免与已挂任务不变。
- `wait_s` 为 0–1800 的整数，默认 180，从标为故障开始计时。原作业已停立即尝试原池，明确满卡可直接顺延。原作业仍活跃且绑定可靠，超时只尝试备选，保留原机。全满时按 `fault_recheck_s` 每 15 秒复查。提交结果未明时停止自动尝试。
- `force_ack` 默认 `false`，只能在启用时设为 `true`，仅允许首次迁往原池或更高优先级的备选池时强停保底机上的实验。后续迁移沿用 `continue_upgrade`，不继承强停权限。旧作业仍活跃或状态不明时暂缓回原池。
- 同池按原地拉起、回迁、普通抢卡排序。让路的抢卡单可命中其他档位，否则保持 `waiting`，`last_reason` 说明原因，`err_count` 不增加。

`GET /fleet/recover.json` 和写入成功均直接返回 `RecoverView`（HTTP 200，时间为 Unix 秒）。

| 字段 | 含义 |
|---|---|
| `enabled`、`fault_recheck_s`、`server_time` | 全局自动拉起开关、故障巡检周期（15 秒）、服务端当前时间 |
| `policies[sid]` | 含 `enabled`、`wait_s`、`force_ack` 和有序 `targets: [{pool,spec}]`。首项固定，回写时只发后续项 |
| `progress[sid].phase` | `detecting` 侦测、`paused` 暂停、`preflight` 准备、`submitting` 提交中、`submitted` 已收回执、`restoring` 恢复服务、`uncertain` 待核对、`blocked` 阻断、`refused` 明确拒收、`succeeded` 成功、`backoff` 瞬态退避、`watching` 满卡守候、`upgrading` 已挂回迁。无进度时省略该主机 |
| `progress[sid].reason` | 切主冻结时为 `lease_changed`，同时 `phase=paused`。其他情况省略。与 `/fleet/op.json` 的 `auto_recover.progress` 一致，不返回租约身份 |
| `progress[sid].remaining_s` | 等原节点恢复的剩余秒数，无需等待为 0 |
| `progress[sid].next_check_at`、`tier`、`new_sid`、`followup_task_id` | 下次检查时间、命中档位（从 1 开始）、新机 ID、回迁任务 ID，无值时分别为 `null`。原机移除后在新机下查回迁，按任务 ID 对应 `/fleet/grab.json` 的 `tasks` 或 `history` |

切主或首次接管缺少租约身份的旧备份时，受影响的主机暂停自动恢复。「与平台核对」不解冻。核实原池和备选池的作业后，可在详情抽屉或策略抽屉点「解除暂停」（调用 `POST /fleet/op/skip_recover` 传 `{"id": sid, "skip": false}`，保留原策略不变），或重新保存该机策略、人工解除故障待修。已有未决提交仍禁止重发。`/fleet/op.json` 的 `auto_recover.tried[sid]` 记录目标池 `target_pool`、卡数 `target_gpus`、端口 `target_port`、作业名 `job_name`（原字段 `target_job` 同值）和尝试标识 `attempt_id`。核实未登记的保底作业已停后，清除目标池、卡数和端口，保留原机防重提记录。

回迁任务附 `recovery`，含原 `sid`、保底档 `tier`、首次保底作业 `job_id`、保底时原作业是否活跃 `live_source` 和 `original_pool`。新单记录原作业 `original_job_id` 和原登记身份 `original_source`。旧单缺少这两项时，先核对当前登记和已绑定作业。原机查询失败只暂缓该单回原池，登录失效除外。保底时原作业已停就立即核对，历史未查完则在后续选档前续查。确认原作业已停且没有同槽替代作业才清理原登记。失败返回 `{"error":"…"}`。400 表示参数或档位格式错误，401 未登录，403 无权，404 表示写入时找不到配置或主机，409 表示备节点、操作忙或当前状态不允许迁移。

### Colab 池操作资格

池列表、详情、总览和 `/host` 按当前登录身份返回 `viewer_role`（`owner` 池主、`admin` 已入池管理员、`member` 成员、`observer` 观察者）和 `actions`。每项含 `allowed`、`reason`（禁用原因，允许时为 null）、`confirm`（是否需要确认）、`visible`（是否提供入口）。离线或缺少对应结论时只读。写请求仍重新鉴权并复核实时状态。已在停止或释放的实例不提供重复操作，原请求仍可幂等重放。

- 池级含 `edit_config`、`save_policy`、`manage_members`、`manage_sharing`、`provider_token`（轮换或撤销需确认）、`grab_settings`、`unfreeze`、`sync`、`leave`。公共资源提交逐条返回 `approve`、`reject`、`withdraw`。
- 排队行含 `move`、`remove`，按项目权限和启动预留判断。请求中的目标位置、依赖和任务身份在提交时复核。
- 手工实例含 `adopt`、`stop`。热卡含 `release`（`result_risk` 提示结果交付风险），运行任务按槽给出 `stop`，单槽另有 `stop_release`。
- 抢卡任务含 `try_now`、`pause`、`resume`、`cancel`、`reconcile`。主卡进度与供给抽屉共用 `terminal`、`submit_sent` 和 `attention`（`required` 为真时 `reason` 给出状态码，静默核对期不提醒）。

池写操作沿用各路由的项目或账号作用域及主租约。公网平台操作仍由 `can_ops` 校验，池内角色不能替代平台权限。总览缓存按身份、角色、令牌作用域与查看范围区分，成员变动使旧视图失效。

### Colab 池物理租约与任务槽位

池主通过 `POST /api/colab/pools/<pid>/config` 设置热卡空闲释卡时长 `idle_release_s`，取 0–86400 的整数秒，越界回 400。新池默认 3600 秒（1 小时），已有池保留原值，省略字段不修改。0 表示空闲即释卡，手工收编的卡在首次租约前至少保留 900 秒。看板从确认空闲的 `idle_since` 计时，最后一槽完成交付和清理后重新起算。调整配置沿用原起点。启动、重置及其重派带最新 `idle_release_s`，Agent 同步响应在空闲时另带 `idle_elapsed_s`，供给端心跳同步配置。在用热卡无需重启。空闲到期且没有合适任务时，看板复核实例、交付和停卡许可后才发停卡指令。排空窗口、单任务超时、CU 限额和清理异常均不缩短保卡时间。

池主通过 `POST /api/colab/pools/<pid>/config` 设置 `pack_policy`。新池和缺字段的旧池默认 `pool`，同池成员可共享容器和显卡。`same_user` 要求所有槽的提交者相同，`off` 限单卡单任务。省略保持原值，非法值回 400，非池主改动回 403。池列表、详情、配置响应、供给视图和总览在顶层返回该字段。只影响后续预约，不中断在跑任务，也不重置并发探测。

调度按公平排位先拼符合档位的在跑 VM，再用空卡，仍有需求才申请新卡。同卡并行受清单 `par=` 和实时余量限制，每追加一项须等全员确认在跑，32 项仅作失控保护。仅单 GPU 任务可拼，任一任务缺少正显存声明和有效同类历史，或写了 `excl=gpu|host`（亦可写 `exclusive=`），均独占。来源为 Agent 的新鲜 worker 状态，GPU 利用率须低于 90%，仅刚启动、显存全空且尚无进程样本时允许缺少利用率。可用显存扣除各任务尚未实占的预留后至少为新任务显存加 1 GiB。RAM 同样扣未实占预留并留出 worker 安全余量，CPU 按核数记账。冻结、停机、重置、抢救或租约未核实时不追加。

总览和 `GET /api/hosts` 按当前实例的槽位项目与池成员资格过滤。拼卡清空后原绑定不再授权。按项目查询时须命中本人槽位。管理员在可见临时机上可查看同卡各项目的占用、队列和 `worker status` 明细。普通成员的 `hosts` 和 `occ` 对同卡他人任务只保留匿名占用，`regs` 和 `worker status` 只显示本人项目明细，原绑定属于他人时顶层 `project` 为 `null`。未拼卡实例沿用单项目绑定。

并发上限按物理 VM 计数。热卡摘要保留单任务字段，另有 `slots`、`reserved_vram_gb`、`reserved_ram_gb`、`reserved_cpus`。空卡的 `slots` 为空。每项含 `attempt_id`、`job_id`、`owner`、`state`、`started_at`、`vram_gb`、`ram_gb`、`cpus` 和 `excl`。可见任务另有 `project`、`jobs_name`、`job_name`。拼卡时按实例和尝试关联实占 `used_vram_gb` 及进度 `progress`（当前步、总步数），缺采样为 `null`。普通成员在等待队列、热卡、槽位、抢卡任务和历史中均看不到其他任务的编号、尝试、项目、队列与失败说明，也看不到池主专属的同步阶段与交付凭据，但可见纯硬件机型顺位（`targets` / `accel`）。已加入该池的管理员可像算力池一样查看同池任务详情，但仍剥离池主供给端内部字段。

新受管实例按尝试独立拉取个人输入，在 `leases/<attempt_id>/work` 执行，`TMPDIR` 指向同租约的 `tmp`。旧协议按提交者和项目共用执行目录。`LABMON_PROJ` 与 `LABMON_WORK_DIR` 均指向工作区根，解压只有一个顶层目录时命令的 `PWD` 进入该子目录。再次上传不刷新已有输入。依赖检查、补齐、执行和写回共用工作区的 `.cache`（`LABMON_CACHE`）与独立队列根下的 `.scratch`（`LABMON_SCRATCH`，成功后删除）。协议 `work_dir` 仍指向 `leases/<attempt_id>/work`，存独立清单、环境、日志与退出记录。输出和断点各用本次的 `LABMON_OUT_DIR` 和 `LABMON_CKPT_DIR`。自动交付只收输出目录和日志。旧协议从受理到交付确认均计入引用，最后一项清理时回收共享区。保卡撤任务登记，复用前按 worker 文件锁清除旧版无署名无期限排空。释卡才整机排空，停止中的实例拒绝预约与投递。

受管 Agent 在 `pool_lease` 保留首任务摘要，同时声明 `slot_protocol=1`，上报 `active_slots`、`active_attempt_ids` 和 `completed_slots`。仅在当前实例按此协议确认在跑槽后，才可预约同租约的追加任务并下发 `append_slot=true`。旧 Agent 保留单槽绑定与上传权限。

`POST /api/agent/sync` 成功响应可带 `completed_slot_acks`，每项含 `instance_id`、`lease_id`、`attempt_id`、`lease_gen`。同一实例的槽位在一个事务内收敛，提交后仅确认已清理或已证实未启动并解绑的完成槽。回包丢失可按原身份补发。Agent 只停传四项完全匹配的记录，保留本机清理证据。部分确认、交付待核或旧看板缺少此字段时，未确认项继续随 `completed_slots` 重传。

首槽和追加槽持久化 `start_pending`、完整指令和 120 秒截止。每次投递都核验主节点、实例、租约、任务、代次与权限，按独立请求编号登记在途状态，离线未发不占在途。原执行代次、追加标记和请求结果保留至释放阶段。旧单槽预约按原指令核对身份，投递结果未知时仍须等待确证。未投递、全部请求明确拒收且未受理、或 Agent 以原执行身份确认安全启动失败，均按未执行结转。首槽退出使未投递追加预约失效。启动超时或实例消失时逐槽核对，未执行者回排，手动停止、预算、到期和撤权按已存意图本地完成，接口返回实际队列状态。首槽明确拒收或安全启动失败按尝试计一次，确认运行后清零。首槽连续三次安全启动失败后冻结复核，追加槽拒收不计入。人工排空等登记前拒绝在执行结果中标为 `start_failed`、`start_safe=true`、`unexecuted=true`、`uncertain=false`。调用 `worker add` 超时仍隔离对账。结果未明时禁止另起尝试。仍在线且有待撤销的 Drive 准备时，按原代次重发撤销，确认后继续执行已申请的释卡。撤销先到时，Guard 会拒绝同一尝试的迟到准备。`pool_lease_reset` 只回收目标槽，有邻槽时拒绝 `release=true`。到期后手动停止、预算重试与巡检均沿用已签发的物理租约编号和重置代次，同代参数冲突仍拒绝。

看板按实例、物理租约、尝试编号、项目和代次逐槽核验。用量按尝试核准项目，短字段 `p` 在分流前统一为 `project`。重置后，从原执行代次到当前指令代次的在途心跳、事件和用量仍可上传，仅最新指令代次可确认清理。手动停止与预算止损回执核对原派发身份和当前停止意图，按实际接收时间处理。释放期间首槽清理会原子移交停机目标并作废旧指令。即使末槽清理先到，停机仍以使整机空闲的槽为准，该身份只供停机核验。末槽已清理时，同租约紧邻下一代可凭清理和交付证据升级为释卡。Agent 在删除目录前持锁复核同一身份。切主时检查整卡和各槽，含启动未明的隔离槽。冻结期间禁止新启动和运行确认，持久化终态与原代安全失败证据后才确认上传游标。解冻后由心跳或巡检按原尝试结转。若冻结期间确认停机，立即按已存证据结转。确认 `cleaned` 后立即撤权，同次响应按剩余槽更新白名单、暂停、权重、历史、依赖和探针，保留邻槽的估时、进度来源、校验标记和原采样时间。末槽退出后下发空白名单，未拼卡的实例沿用单项目绑定。

worker 启动、失败用量和重启接管共用尝试编号，带编号的用量保留起止秒数的小数部分。尝试编号优先沿用落盘身份，再取槽位队列和进程环境。创建进程前独占写入启动标记，成功登记到 `current` 后移除。标记未交接时禁止重跑和目录清理。Agent 与看门狗按尝试撤登记，重试沿用首次撤登记时刻，发现重新登记才更新，合并 worker 快照与队列落盘的当前进程记录。整机停止按尝试核验每个进程组及所需的最终交付，任一槽未确认都不得声明 `drained=true`。缺少 `pstart` 时禁止发信号，后续空快照不能清除证据，须核实原进程组消失。历史等待项和本轮 `drain` 挡住的目标不再算可启动任务。在线 worker 须完成撤登记后开始的调度轮次，写完终态用量、队列结束事件后发布 `settled_through`。Agent 核对有效快照和退出证据，再捕获事件、用量游标，送达后才清理。证据不足时保留原槽，同代重试。看门狗在与接单共用的锁内终检身份并执行止损。

worker 在 `status.waiting[]` 以 `held="deadline"` 和 `held_at`（Unix 秒）报告截止，文字原因带时区偏移。按时计费临时机的受阻车道发 `host_cut`。池连续两次核实本代任务因截止等待且未运行后，登记停止和回排意图。重置指令带 `idle_only=true`，Agent 撤登记后若发现进程则等其退出。独占卡保留，拼卡只清理受阻槽。两者均下发 `release=false`。清理或排空回执按原租约身份和重置代次核验。

自主超时受理时只记停止意图和时间，任务进入 `stopping`。确认退出、收到可靠终态或实例确认消失后才结束计费和释放预留，超时原因与退出码分别保存。超时、清理或停机产生的推断终态标明来源，同尝试真实 worker 结果可纠正一次。停机推断触发的回排尚未改变时同步纠正任务，已有后继尝试则只修正旧尝试。重复终态保留最早可信截止，手动停止时将 `failed` 折算为 `killed` 后仍可提前截止。普通清理回执保留已有退出时间。共享卡仅在每个槽都已退出（`compute_state=ended`）且交付已确认或无需同步时允许整机释放。单槽交付过期不影响邻槽运行。重置的 90 秒清理预算不计等待交付的时间。超时冻结复核，重连后按原代次重试。单槽或全槽超时均不触发整机释放。整机释放前复查所有进程组、等待项、快照清单和实时登记。移除热卡或先收到停机确认时，同事务结转全部槽、撤销拼卡绑定并保留已确认交付。缺少真实退出记录时以确认停机时刻为截止，后续补偿不延长计费。

计算区间截止于已确认的退出时刻，冻结或等待交付期间不延长。明确未执行的尝试区间为零。截止提前时，按原采样、当时的租约起止与到期时间重建在线集合，以原整数总额重分，余额和购买批次不重复扣减。缺失原始采样的旧账不能重放。同事务重算受影响邻槽的未覆盖暂估。余额差额为零或某槽分摊为零时也按最新余额采样时间重算尾段。准入扣除当前预留和暂估。余额差分按实例活动区间切段。每段只计一份物理费率，在同段内按各槽声明显存比例拆分，有缺失或非正数时等分。空闲按租约扣除活动区间并集（租约空转归该租约提交者，池实例冷却待命尾段归该实例最近占用者，无归属记录或个人实例归池主，不跨 `instance_id` 串人），账本用万分之一 CU 整数及最大余数法守恒。并发和 CU 共用有效租约、释放中租约及运行中或停止中尝试的并集。租约过期后仍保留未确认退出的占用，同机按最大额度预留，追加只占增量。

### Colab 池并发与抢卡

**选卡**。池列表、详情、总览和 `labmon colab pools --json` 的 `effective_targets` 给出允许自动申请的档位及默认顺序。有可用池时，`colab pools --json` 在顶层只输出一份 `accel_specs`，HTTP 接口仍按池返回。按 `accel` 查 `accel_specs` 的显存、系统内存与参考 CU/h。未开启的 GPU 不可申请。

- `POST /api/queue/new` 仅对 `colab:<池主>` 接受可选字符串 `gpu`，例如 `"L4,A100"`，对应 `labmon queue new colab:<池主> jobs.txt --gpu L4,A100`。新建和列表返回队列 `gpu`，列表行另列 `gpu` 和 `vram`。跨队列移动按目标队列重算。
- 只解析真实行尾 `#` 注释，顺位为行尾机型 > 队列默认 > 池默认。新建、追加和移入时忽略机型大小写并按首次出现去重。候选之间用英文逗号，不留空格。未知机型、空项或混入 CPU 返回 400。纯 CPU（`gpu=CPU` 或 `gpus=0`）不继承 GPU 顺位，池未列 CPU 时可开普通 CPU。继承 CPU 默认值时显式要求正卡数会报错。清单保留原文，执行时补齐默认值。重试按原文重算。
- `vram=` 接受非负十进制数，可带 `G` 或 `GiB`，单位均为 GiB。未指定卡数时 `vram=0` 表示纯 CPU。正数按 worker 的 `need_mb(vram) = (vram + 1) × 1024` 筛选，须不超过 `accel_specs[机型].worker_vram_mib`。T4、L4、A100 的保守容量分别为 15、22、39 GiB，可申报上限为 14、21、38 GiB。标称 `vram_gb` 仅供展示，`vram=20` 可用 L4，`vram=24G` 会跳过 L4。
- 机型、显存和 `high_mem=1` 同时生效。同型号按池内内存档顺序，遇 412 跳过冷却档。领取、热卡复用、拼卡和启动前均按当前允许档位复核。缩池不打断已运行任务。已领取申请保留原规格对账，迟到的禁用实例保留待命，原任务继续排队。已预约但确认未发出的冷启撤销预约，记录档位变更事件并冻结实例复核。
- 追加和跨队列移动回执的 `target_blocks` 只列无交集任务及原因，空对象表示没有选卡阻塞。`waiting[]` 的纯硬件 `targets` 与 `accel` 对同池成员公开（避免前端回退成池默认顺位）；`target_block_reason`、详细 `why` 与其他实验隐私字段仅提交者和有读取权限的管理员可见。阻塞时 `eta_state=blocked`，其他任务可继续。开放匹配档位后自动重算。

`GET /api/colab/pools/colab:<owner>/host` 向池主和成员返回只读 `accel_specs`，按型号索引。每项含 `type`、可选的 `model`、`vram_gb` 与可选的 `vram_label`、系统内存 `ram_gb` 和 `high_ram_gb`（未单列的容量为 `null`）、参考消耗 `cu_label` 与 `cu_level`（1–4，0 表示未知）。参考消耗不参与计费。A100 条长按 40 GB，实际以分配为准。

池主在「自动抢卡」保存时向 `POST /api/colab/pools/colab:<owner>/grab/settings` 一起提交 `targets`、`interval_s` 和 `default_wait_h`。目标按顺位排列，最多 8 档。`supports_high_mem=true` 时型号与 `high_mem` 组合不能重复。L4、G4、H100、v5e1、v6e1 为固定高内存（`fixed_high_mem=true`），无需开关，仍满足高内存任务。旧请求和旧池顺位统一按 `high_mem=false` 读取和保存，同型号只保留首次顺位。显式档位优先，已投递的申请保留原规格供对账。`targets: null` 解除覆盖后先读池的 `gpu_order` 与 `high_mem`。恢复系统默认时，看板先通过 `/config` 清除已有回退值，再解除覆盖，回到普通 T4。

池主通过 `POST /api/colab/pools/colab:<owner>/config` 设置安全并发上限，例如 `{"max_concurrent":5}`。成功返回 `{"ok":true,"pool":{…}}`，非法值回 400。`concurrency_mode` 已废弃（传 `"manual"` 或其他非 `"auto"` 值回 400，省略或传 `"auto"` 等价）。非池主改并发或权重回 403。实际更改上限时清空探测记录，旧申请的迟到回执不能恢复旧上限。缩容不抢占已运行任务。

`GET /api/colab/pools` 的 `pools[]`、`GET /api/colab/pools/colab:<owner>` 的 `pool`、配置成功返回的 `pool`（池主）及 `/overview.json` 的 `colab_pools[]` 在池对象顶层提供同一组字段。成员可读摘要。

| 字段 | 类型和使用方式 |
|---|---|
| `concurrency_mode` | 固定为 `"auto"`（仅保留只读兼容，已移除手动封顶） |
| `max_concurrent` | 1–16 的整数，拒绝布尔值、浮点数和字符串。默认 5。自动探测的安全并发上限，编辑时回填此值 |
| `effective_cap` | 当前签租和现卡排队预估使用的整数上限。有正数探测值时取配置与探测值中的较小者，其余情况取配置值 |
| `detected_cap` | 整数或 `null`。正数表示当前估计可并发的卡数，0 表示首张也被拒，可能有池外会话占用。`null` 表示尚无记录 |
| `detected_cap_at`、`next_probe_at` | Unix 秒或 `null`。分别为最近确认探测值的时刻、最早可再试的时刻。后者还受安全上限、排队需求和供给端状态约束 |

仅在有可调度的排队需求时申请新卡，每池每轮至多发一个 `new`。申请窗口扣除实占、在途申请和手工守候后，按公平排位保留自动守候。清单并行度已满或档位冷却时保留 `waiting`、重试状态和截止时间。`parked=true` 表示已让出申请名额，恢复后按公平排位重新入选。缩容或公平替换可取消队尾守候，作业仍排队。空槽上的新意图（`waiting` 且 `try_count=0`）可在本轮跳过固定巡检等待。旧意图不能借此提前重试。供给端须在线且已对账，切主冻结、待对账、任务重试时间、清单并行度、依赖、预算、硬件要求、档位资格和冷却仍然生效。总览 `grab_progress.next_check_at` 与供给端详情 `grab.next_check_at` 使用同一派发计划。时间为 Unix 秒，可立即尝试时返回当前时刻，无确定时刻可为 `null`。无等待项时忽略残留的巡检时间。

详情用 `wait_reason` 区分 `queue_blocked`（清单满）、`tier_blocked`（档位不可用）、`admission_blocked`（其他准入条件）和 `standby`（等待申请名额）。自动取消的 `cancel_reason` 为 `capacity_shrink`（缩容）、`fair_preempted`（公平替换）或 `job_inactive`（无需抢卡）。决策记录含 `max_c`、`occupied`、`keep`、`old_rank` 和 `new_rank`，无排位时为 `null`。自动让位按作业和原因保留最新一条，`collapse_count` 含本条，旧版未分原因的让位记为 `legacy`。详情取合并后最近 20 条，总览只给活跃意图与 `history_count`。

| 供给端失败回执 | 调度与前端状态 |
|---|---|
| `error_kind=session_cap`，可带 412 | 账号并发会话已满，`last_reason=session_cap`。以已占槽数 k（排除在途申请）记录探测值，不冷却型号。暂停超额申请，撤销未领取指令并保留排队任务，已投递的等待回执或对账。k 为 0 时暂停新申请 60 秒，保留正数签租上限 |
| `error_kind=capacity` 或未明确会话上限的 412 | `last_reason=capacity_412`。仅该型号与高内存组合等待一个 `interval_s`，有可用档立即顺延，全冷却时等最早解冷 |
| `error_kind=limited` 或 429 | `last_reason=limited_429`。全池按 60 至 900 秒带抖动指数退避，见 `rate_limit_until`。同一申请连续第 3 次限流起另等 5、15、30 分钟，取较晚时刻。其他错误不累计限流次数 |
| `outcome: 5` 或 `DENYLISTED`（忽略大小写，包括外层 503） | 优先归为 `account_disabled`。任务立即 `tripped`，全池暂停新申请并撤回未领取指令，池主检查账号风控和黑名单后手动恢复 |
| 普通 HTTP 503 或 `Service Unavailable` | 供给端只读快查一次 `sessions`，总预算 5 秒。本次具名会话匹配唯一新端点和卡型时按原操作号返回成功。匿名或归属冲突立即带回核对。无新卡或快查失败返回 `error_kind=unavailable`、`http_code=503`，不挂 `needs_reconcile`。可选 `assign_ms` 为本次 `colab new` 调用耗时（整数毫秒，不含快查）。有其他可用档立即顺延，全部冷却则等最早解冷 |
| `error_kind=preflight` | 临时预检失败按池周期重试。参数错误或 CLI 缺失归 `config`，须池主处理 |
| `timeout`、`submit_timeout`、断连、其他结果未知 | 进入 `needs_reconcile`，保留预算与槽位。只读确认未开卡后按池周期重试，同档连续两次超时或瞬断后下轮优先试下一档。在线、未冻结且无身份冲突时，前 180 秒仅显示「确认中」。例行核对和恢复不记事件，保留丢回执、提交超时、发现新卡、滞留告警与熔断记录 |

控制端按池、型号和高内存组合累计 503，每个操作号只计一次。前两次按 `interval_s`，第 3 至 6 次依次按 30、60、120、180 秒，后续维持 180 秒。`0 ≤ assign_ms < 5000` 时仅本轮提前一档，最低 30 秒，最高 180 秒。各档再加 ±15% 均匀抖动（整秒向内取整）。沿用 `tier_cool`，不提升 `backoff_stage`。同档成功立即清除计数与 503 冷却，满卡等其他明确拒单中断连续计数。

`colab new` 强制设置子进程 `COLAB_CLI_ASSIGN_RETRIES=0`，由池统一安排重试。`COLAB_CLI_REQUEST_TIMEOUT` 默认 60 秒，可显式指定，进程超时为 90 秒。供给端仅回传脱敏诊断。旧供给端的 `unavailable` 或明确带 503 的 `transient` 回执沿用同一阶梯。缺少耗时不加速。

供给端心跳可带 `pending_create_ids`。看板在心跳响应的 `resolved_create_ids` 或只读 `sessions` 回执响应的 `detail.resolved_create_ids` 中返回已结案的原申请号。缺字段不清理。结果未知的 `new` 回执不能解除未决占用。缺少原操作凭证的同名会话记为 `identity_conflict`，[可能属于本次申请的未命名实例](concepts/colab.md#c228)记为 `anonymous_endpoint`，均立即提示。池主在 `grab_progress.tasks[]` 可读 `manual_accel` 与 `manual_endpoint_short`，未知值为 `null`。短码仅供辨认。成员省略两字段、手工卡端点与热卡 `endpoint`；非池主账本明细同时置空他人 `attempt_id`，总览池摘要透传 `role`（`owner`/`member`/`observer`），共享预算字段用 `effective_expire_at` 替代原始 `expire_at`。`grab_attention` 区分全池暂停与部分暂停，返回 `tripped_count`、`waiting_count`、`auto_backoff_count`、`account_blocked` 及按池主/非池主区分的 `msg`；`grab_progress.tasks[]` 另透传 `backoff_stage`（`0` 为无长退避，`1..3` 仅对应连续限流）与 `trip_kind`（`auth`/`account_disabled`/`config`/`forbidden`/`ineligible_400`/`paused`/`unknown`/`null`）。已离队且无在途提交的 `tripped` 申请由周期事务自动取消归档，`resume` 接口拒绝恢复离队申请（HTTP 409）。存量非限流任务长等待自动缩至一个巡检周期，保留档位 503 冷却、人工暂停、在途和硬故障保护。

k 为正时，已有卡释放后可按原探测值补位。30 分钟后仍需超过 k 张、配置允许且没有在途申请，才试探第 k+1 张。试探不提前扩大签租或预估窗口。成功回执或对账确认并发确有增加时上调一张，账号再次拒绝则按当时占用重估，两者都重新计时。型号和限流拒绝沿用各自退避。探测不跨池，重启后延续。旧供给端若只返回通用满卡摘要，需更新池主本机供给端才能识别账号限制。

### Colab 池成员权重与排队预估

`POST /api/colab/pools/colab:<owner>/config` 的 `member_weights` 是**整表替换**。例如 `{"member_weights":{"demo-a":2,"demo-b":0.5}}`。不传保留原值，空对象恢复全员等权。池主可与其他设置一起提交。非池主回 403。键按账号去首尾空白、忽略大小写，限池主与当前成员。重复账号、非成员、非有限正数、超过 1000、保留三位小数后为零均回 400，布尔、字符串及 `null` 也不接受。退池同步删除对应权重。

同一配置接口仅允许池主设置 `min_balance_cu` 和 `member_cu_limit`。传有限非负数字，省略保留原值，`null` 或 0 关闭，旧池默认关闭。非法值回 400，非池主写入回 403，供给端上报不能覆盖。池设置、供给视图和总览向成员只读返回两项策略。`default_max_cu` 仅保留兼容读取与置 `null` 能力，GUI 不再提供输入框。

- 低余额保护线从真实池余额扣除物理卡并发预留、在途申请和待对账暂估后判断。低于保护线或本次新增预留会穿线时，暂停抢卡和新派单。恰好等于保护线允许零增量派单。余额未知时不推定为零。
- 成员上限适用于每个人，含池主。按 `member_cu_7d` 达到上限时仅暂停此人的新单，滑动窗口用量回落后恢复。两项均为软上限，绝不终止已在跑的任务。
- 单任务显式 `max_cu=`（或历史遗留 `default_max_cu`）按拼卡并发数平摊估算：达到 80% 时单 attempt 原子去重向提交者发一次双语预警（`project_alert`），达到 100% 才触发保存断点并停单（无提前早停边距，直接达 100% 不再补发预警）。

池列表的 `pools[]`、详情的 `pool` 和 `/overview.json` 的 `colab_pools[]` 均返回以下字段。单人池同构，虚拟默认池权重为 1、消耗为 0。普通成员可见全池顺位、纯硬件 `targets`/`accel` 与预估，其他提交者的 `project`、`queue`、`name` 置空，热卡、抢卡和账本摘要同步隐藏对应名称；已加入该池的管理员可见同池任务详情（仍不含池主供给端私有字段）。

| 字段 | 类型与含义 |
|---|---|
| `member_weights`、`member_cu_7d` | 两个按 `members` 中账号原名索引的数字映射，含池主。缺省权重 1，缺省 CU 0。只计近 7 天账本内归属本人的 `pool_job` 拆账，不计预留、空闲、个人及外部会话 |
| `waiting_total`、`waiting[]` | 整数总数及最多 50 行预览。先列已锁定的启动预留，再按全池排位，末尾列受阻项。`pool_rank` 为从 1 开始的展示序号 |
| `waiting[].fair_rank`、`rank_reason` | 候选顺位从 1 开始，理由为 `direct`（唯一候选）、`starvation_guard`（等满 30 分钟优先）、`fair`（用量除以权重升序）、`fifo`（等份额或同人）。锁定和受阻行均为 `null` |
| `member_cu_7d`、`member_weight`、`wait_s` | 每行提交者的近 7 天 CU、有效权重与自提交起等待的非负整数秒 |
| `eta_state`、`eta_rough` | `estimated` 表示按现卡推演，`waiting_grab` 表示等抢卡，空闲卡型号均不符时附 `idle_model_mismatch=true`，`blocked` 表示暂不参与推演。布尔值 `eta_rough` 标出本单或前序时长使用了粗估 |
| `est_start_ts`、`est_end_ts`、`est_slot_host_id`、`est_accel` | 前两项为 Unix 秒，后两项为实例主机 ID 和加速器字符串。四项均可空，未推演时全为 `null`。任务无估时时只给开始时间及卡，结束时间留空，后续按有效超时顺延 |
| `waiting[].est_switch_ts`、`lifetime_warning` | 预计换卡时刻（Unix 秒）和超长任务提示。换卡后不沿用旧主机 ID |
| `waiting[].budget_block_reason`、`available_cu` | 停派原因和当前可用 CU。池余额扣预留与保护线后，和成员剩余额度取较小值，两者都未知或不限时为 `null` |
| `waiting[].est_cu`、`budget_ddl` | 未显式写 `max_cu` 且能估时，按预计卡或兼容目标的实测 CU/h 乘预计小时数计，超过当前可用预算时为 `true`。缺单价或估时时省略。只提示，不占用额度 |

以上三行可选明细仅对有读取权限的管理员和本人提供。托管卡摘要的 `card_deadline` 是物理卡出生后 24 小时减去 30 分钟收尾时间（Unix 秒），起点未知时为空。供给端启动后首份完整快照只建基线。后续完整快照中新出现的端点若缺少启动时间，以首次观测时间估算，完整快照确认消失后清除记录。收编时间不计。起点未知的手工卡可接无估时或含安全余量不超过 23.5 小时的任务，不因未知寿命提前释放。会话或 Agent 回报更早的启动时间后立即重算截止和排空状态。新申请卡的首单在预约和投递时都可越过收尾线。复用卡投递前按预约时含余量的时长复核，超界则延期，任务留在队列。满 22 小时 `draining=true`，空卡或拼卡都不再接单。排位用显式 `est_min` 或同项目同类成功历史。复用按 worker 的截止估时判定，纯清单乘 1.5，同类实测取中位数乘 1.2 与慢样本的较大值。越过收尾线就跳过该卡，没有能接的任务时沿用交付确认与空闲回收，容量允许后另抢。超过 23.5 小时的任务可在新卡首单尝试，可能中途需换卡或超时，不自动续跑。

排位保留同一提交者同一清单的显式位置，跨清单同分按提交时刻和入队编号排序。权重只决定顺序，兼容的空闲卡和剩余并发可直接使用，抢卡仍受供给端、冷却和预算约束。推演从符合生效档位与任务要求的现卡开始，卡窗截到收尾截止，每次换卡计入一次 5 分钟冷启动粗估，开跑时间取卡可用、清单并行名额和全池并发名额三者的最晚时刻。旧档位任务仍占并发。已有兼容卡但占满的名额无法推算释放时间时，返回 `blocked`，时间留空。运行进度优先，其次用开始时刻加估时，超估按现有延时规则顺延。预测不承诺新卡到达时间，权重、用量、卡和队列变化后重新计算。

### Colab 池手工卡收编

池主和正式成员可在 `GET /api/colab/pools/<pid>/host` 与总览池卡的 `manual_sessions[]` 查看手工实例。旧字段 `adoptable_sessions` 及其计数只列具名 CLI 会话。两个列表不相加。

| 字段 | 含义 |
| --- | --- |
| `source`、`name`、`session_name` | `cli` 的两个名称相同。网页卡为 `web`，原始名 `name="?"`，`session_name=""`。 |
| `endpoint`、`endpoint_short` | 仅池主可见。前者为完整实例标识，网页卡操作按此值区分，禁止传入 URL 或查询串。后者与核对提示的短码一致，仅供辨认。 |
| `accel`、`high_mem`、`status` | 供给端实报的卡型、内存档和状态。网页卡只列在线且型号可识别的 GPU。 |
| `adoptable`、`host_id`、`instance_id` | 当前可否请求收编。后两项在手工卡上可为空，网页卡由服务端分配身份。 |
| `queue_match`、`queue_targets_text` | 按全池排队任务的有效机型和内存档匹配。至少一条匹配为 `true`，无任务为 `null`，均返回空串。仅 `false` 时列出所需型号，如 `A100 / L4`。 |
| `stoppable` | 仅池主可见。供给端在线且完成对账、池未冻结、端点明确，实例空闲且无托管或在途冲突时为 `true`。 |
| `stop_pending` | 仅池主可见。手工停卡已受理、待供给端确认停止时为 `true`。 |

总览和供给详情仅对池主返回 `grab_progress.web_guide`，通常为 `null`。供给端在线且完成对账、池未冻结或熔断、余额及并发允许且没有待收编实例时，排除 `session_cap` 后最早的有效活跃申请连续等待满 20 分钟即返回 `{active:true,waited_s:1240,since:1700000000,targets:["A100"],targets_text:"A100"}`。`since` 为 Unix 秒。每轮只通知池主一次，抢到任一卡或活跃申请清空后重新计时。

`POST /api/colab/pools/<pid>/manual/stop` 仅池主本人可用，需 `project` 或网页会话。网页传 `{"endpoint":"demo-web"}`，CLI 传 `{"session_name":"demo-cli"}`，可附端点。若与未决申请同名且无归属凭证，池主核实后须同时传入核对记录中的完整端点。只凭名称不能停卡。停卡后仍须新鲜完整列表确认无冲突才解除占用。服务端从完整快照锁定端点，供给端再次核对名称和端点，按端点释放并复查。返回 `{ok:true,pool_id,op_id,pending:true,idempotent_replay,msg}` 表示已受理。在途重复请求沿用原指令并返回 `idempotent_replay:true`，期间禁止收编。参数无效回 400，非池主（含管理员）回 403，实例不存在回 404，冻结、快照不可信、已托管、身份不符或操作冲突回 409。停卡结果记入事件，不建托管卡或计入池 CU。

`POST /api/colab/pools/<pid>/adopt` 需 `project` 或网页会话权限。CLI 传 `{"session_name":"demo-cli"}`（保留 `session` 别名），可附 `endpoint` 核对同一实例。网页卡只传 `{"endpoint":"demo-web"}`，不要传问号、主机或实例编号。无有效标识或格式错误回 400，非池主回 403，最新列表中找不到实例回 404。供给端离线、对账不完整、切主冻结、身份冲突或操作在途回 409。若存在在途操作，仅当所有在途操作号都能逐笔对应带 `submit_sent` 且早于 `submit_at` 的可信 `baseline_at` 与 `baseline_endpoints` 的活跃开卡申请、且目标网页端点已存在于全部相关基线中时，才允许池主收编（否则仍回 409）。网页卡还要求带采样身份的新鲜完整心跳，收编前在事务内复核 `effective_cap`。若原申请已退出，晚于申请的完整采样无同名实例，唯一可疑端点正是池主指定的网页卡，收编可接替该申请的预留。其余占用照计，满额回 409。

成功回 `{ok:true,pool_id,card,absorbed}`。无匹配任务时 `card.state="warm_idle"`、`absorbed=null`。总览和供给详情的 `warm_cards[].idle_release_s` 为单卡生效值。手工收编后从收编时刻计空闲，首次分配租约前取池配置与 900 秒的较大值，之后按池配置。立即接单时卡进入 `launching`，`absorbed` 给出任务和预约信息，Agent 上线后才记运行。重复收编同一实例回 `already_adopted:true` 和现状，不重复预约。网页卡的 `card.session_name` 为看板生成的稳定托管键，沿用热卡、计费、时间线和清理流程。有未认领的匿名端点时暂停新开卡、托管停卡和替换。收编后待命占一个槽，复用时不重复占槽。

自动托管卡保持 `adopted=false`。具名 CLI 和网页收编卡均为 `adopted=true`，分别用 `attach_by="name"` 和 `attach_by="endpoint"`。三类卡丢名后都按唯一完整端点恢复原键，保留原租约。输入准备回执不替代收编绑定，也不授予控制权。启动、同步、保活和停卡仍核对本池归属、实例及适用的租约和逐槽保护。保活或在途启动探测报回收时复核列表，端点仍在线或列表不可信时按 `probe_error` 处理。供给端逐次查当前分配，代理地址和令牌只留在本次子进程内存，不写 CLI 会话文件。停卡先验身份与适用的看门狗许可，按端点释放，再从完整列表确认原端点消失。单次执行返回 `reclaimed` 不能替代停卡复核。

**受管控制内核**。具名与网页会话共用本机 `colab_host/kernels/` 台账。每个物理端点至多登记一个受管内核。探测复用，空闲 600 秒后退役。启动、正式传输和恢复先回收旧核，再独占新核，完成即退役。只删当前端点经本机 POST 登记的 ID，不碰原生会话 ID、笔记本或历史未知内核。临时凭据经管道送到隔离进程，补删远端文件走 Contents 接口。

- 创建并发上限 2。每端点 60 秒最多 2 次、10 分钟最多 4 次，发出请求前扣减。明确拒绝创建从 15 秒起退避，清理失败从 5 秒起退避，均按阶梯延长到约 300 秒。按 `next_retry_at` 重试。
- `create_intent` 收到 ID 先写 `starting` 再握手。执行中为 `leased`，可复用时为 `ready`。台账损坏报 `corrupt`，暂停创建与自动删除，保留原记录供核对。
- 创建响应不明转 `create_unknown`，按 60、120、240、300 秒退避，最长 300 秒。到期且有创建额度时只读探测 `GET /api/status`。仅原地址直接返回 200 才恢复到 `empty`，按原额度建核。探测失败继续退避，不发 POST。保留创建记录，执行成功才清零连续失败次数。未知内核不认领、不删除。
- 父进程传剩余秒数 `budget`。子进程用本地单调时钟计时，预算满 6 秒时给清理和回传预留 2 秒。工作超时先退役已登记内核，父进程超时按本次操作编号补偿。
- 异常退出、执行失败或退役后进入 `delete_pending`，阻止替换。DELETE 收到 204 或目标接口明确返回 404、410 才清账。清理失败保留业务结果，供给端启动、巡检和退出时补偿，不枚举远端内核。

### Colab 池供给健康、独立看门狗与结果抢救

冷启 `launch_worker` 在输入就绪后有 240 秒启动窗口。到达 `launch_deadline` 即停止签发和重试，保留原任务预约、预留租约与上报通道。

- 启动前未取得会话锁或未核准端点，守护暂缓，不发回执。上传阶段确认未发送，或原轮取得完整未启动证明且下次创建预算已知时，原指令最早 5 秒后重试。`launch_retry` 从 0 起最多重试两次。单独 `lost` 或 `guard_missing` 只隔离核验，不再预登记或启动。
- 原启动在发送前遇到内核冷却时，供给端返回 `probe_error`、`retryable=true`、`exec_state=not_sent` 和剩余秒数 `probe_wait_s`。看板按本地时钟计算 `retry_at`，保留启动编号和轮次，不发 `guard_status`。若能在原截止前继续，到期按下一回执序号重核身份、授权和剩余时间。若上轮已有完整未启动证明，本轮同身份、同代次确认发送前受阻，等到截止仍未重投或额度恢复已超截止时，合并两轮证据核验回排。前轮执行不明则保留预约。
- 执行已提交但结果未知时保留在途记录，只读复核。复核本身的 `not_sent`、旧端缺字段或仅有冷却文本均不能授权启动。看板与守护按 5、15、30、60 秒退避，此后每 120 秒核对一次，遵守控制内核冷却，最晚到启动截止后 15 分钟。只读 `probe_only` 绑定原池、会话、端点、主机、实例和启动编号，不带启动令牌。看板停投时守护仍按期核对。
- 同一启动轮次按 `launch_probe_seq` 和证据去重。主机详情的 `last_probe_error` 和 `last_probe_error_at` 保留脱敏短因与时间。原实例首次真实同步优先确认运行。回收结论与在线端点冲突时继续只读核对。
- 池主机详情和总览的 `warm_cards[]` 在冷启动与隔离期间仅向池主按已有证据返回首次回执 `launch_probe_since`、末次回执 `launch_probe_at` 与结论 `launch_probe_code`、累计有效回执数 `launch_probe_count`（含初次）、下次启动核验或只读复核 `launch_probe_next_at`（空或缺省表示未排定）、首错 `launch_probe_first_error_at` 与 `launch_probe_first_error_code`。时间均为 Unix 秒。
- 池主可见首错 `launch_probe_first_stage`、`launch_probe_first_cause` 和最近一次非 `lost` 失败的 `probe_stage`、`probe_cause`、`exec_state`、`create_count_60s`、`create_count_600s`。枚举见 [ColabWarmCardItem](../labmon/types/api.d.ts)，创建计数为 0–4 的整数。旧供给端缺项或非法值为 `null`。执行状态仅描述该次调用，单独使用不能授权重试。管理诊断同样只向池主返回这些字段。
- `launch_lost_count` 单计 `lost`，保留上次探测错误。原启动等待内核额度只计有效回执。`probe_error_count` 统计其余失败，沿用保活错误计数。旧快照的历史混合计数无法拆分，下一次冷启动重新累计。预登记事件表示等待首次同步。
- `reconcile_hold` 且 `hold_from` 为 `launch_timeout` 或 `launch_failed` 时，`launch_probe_hold_at` 为隔离起点，旧卡用启动截止时间估算。`launch_hold_billing=true` 表示已核对清单仍见原实例活跃，按持续计费提示，`null` 表示待核实。隔离外省略该字段。暂存证明和推送去重键不返回。
- 启动先建实例守护目录再打开一次性环境。执行回包丢失后，供给端须确认已删除该环境，复核原端点仍在线、守护目录从未创建、GPU 无计算进程且显存归零、本次输出与断点目录无产物，才可随 `lost` 返回原启动 `control_gen` 和 `unstarted`。其中 `no_entry`、`no_compute`、`no_output` 须均为真，`attempt_id`、`lease_id`、`lease_gen` 须匹配。旧端或证据不全继续隔离。
- 供给端用 `probe_wait_s` 返回下次可创建内核的剩余秒数。重试须同时满足创建预算和退避，赶不上原截止或重试已满时转入隔离。仅启动超时或失败隔离可凭证明解除预约。其他操作在途、切主冻结或供给清单暂未对账时，原卡保留证明，结束远端探测。巡检和同回执重放只在原复核窗口内重验，不增加探测次数。证明绑定原池、会话、端点、主机、实例、任务、启动编号、控制代次、启动轮次、探测序号、尝试和租约代次。
- 看板与首次同步互斥，重查同代身份、在线空闲清单、预注册和通道、排队行、独占预留及 Drive 绑定。出现执行、停机、撤权或交付风险即放弃该证明。仅输入准备时的初始 `unknown` 可免交付。通过后事务内释放预留、撤单、解除预约和公共输入引用，保留原排位，结果为 `requeued`，卡回待命。连续三次预约确认未执行或实例到期走受管停卡。领取时再查占用，停卡前供给端按原证明复探，确认停卡前仍计容量。

**预约撤单与队列动作契约**。`POST /api/queue/rm` 支持单任务冷启动预约撤单（CLI：`labmon queue rm <host> <jobs> --project <p> --job <name> --cancel-reservation`），请求带 `cancel_reservation: true`、`names: [<name>]` 与正整数 `job_id`（严禁与 `cascade_after`/`dry_run`/`force` 或多任务混用）。普通 `queue rm` 与 `queue kill` 遇预约任务均返回 HTTP 409 并提示改用 `queue rm --cancel-reservation`；普通无预约 `queued` 任务的 `queue kill` 仍提示改用 `queue rm`。HTTP 200 返回 `{ok:true, backend:"colab_pool", project, host, jobs, root, job_id, cascaded:[], dry_run:false, remaining, removed, result, reason_code, reason, out}`：

- `result="removed"`（`reason_code="removed"`，`removed=[name]`）：确定未投递或已通过完整未启动证明（复用 `leases.settle_unstarted_launch`）原子释放预约、租约、公共引用并删行；
- `result="cancel_pending"`（`reason_code` 为 `"cancel_pending"` 或 `"provider_offline"`，`removed=[]`）：已投递结果未知，写入持久撤单意图（绑定原 `job_id`、启动操作、实例、尝试与租约代次），停止后续执行性启动与重试，保留同号只读核验、原行与占槽；
- `result="running_confirmed"`（`reason_code="running_confirmed"`，`removed=[]`）：远端真实首次同步优先提交运行态并结束撤单意图，绝不静默杀进程，由用户另行确认 `queue kill`；
- `result="review_required"`（`reason_code` 为 `"review_required"` / `"lease_frozen"` / `"identity_conflict"` / `"launch_unverified"` / `"result_protected"`，`removed=[]`）：证据不足、冻结或结果受保护，保留撤单意图与隔离。

队列行、等待项与热卡统一透出 `reservation_state`（`"queued"` / `"reserved"` / `"launching"` / `"reconcile_hold"` / `"cancel_pending"` / `"running_confirmed"`）、`reservation_reason` 与 `actions.{move,remove,cancel_reservation}`（禁用原因码含 `reserved`/`forbidden`/`cancel_pending`/`has_dependents`；公共池缓存不保存用户动作）。类型见 `labmon/types/api.d.ts` 中的 `ColabCancelReservationRequest`、`ColabCancelReservationResult`、`ColabReservationState`、`ColabWaitingActions` 与 `ColabQueueRow`。退池、移出与删号共用撤权事务处理冷启动预约：确定未投递或已证明未启动即复用 `leases.settle_unstarted_launch` 结转为 `killed`，结果未知挂同构撤单意图（来源 `leave`/`revoked`）禁重试并保留只读核验，真同步先到按运行态保留不自动停机，Drive 已下发准备许可时先收回许可再等新空闲采样。

托管 Colab 池通过四层独立机制协同防断网空烧与保护未交付结果，沿用既有公开路由，不新增公开 HTTP 端点。主节点以 5 秒轻量节拍监督供给端健康；仅在状态摘要跃迁时写回并更新 `DB.colab_sig()` 使页面缓存失效。

- **阈值与默认参数**：
  - 有效心跳 `≤ 120s`（`PROVIDER_STALE_S`）视为在线；超过 `120s` 暂停普通新派发（`stale`）；达到 `180s`（`PROVIDER_OFFLINE_FREEZE_S`）进入供给端自动离线冻结（`provider_frozen: true`），冻结所有新派单入口（冷启、热复用、立即试抢、收编接单与发件箱物化延后），不阻断停止、对账与结果补传；仅新鲜且完整的重连对账（`sessions_complete: true`）自动解除供给端冻结，重复旧样本不刷新有效心跳时间。主备切换冻结 `lease_frozen` 保持独立，须人工核实解冻。
  - 原临时令牌缺失时，单槽停单保卡可协商 `recovery_protocol=1`。供给心跳以 `recovery_assignments` 下发探测或接管，以 `recovery_receipts` 上报探测证据，`recovery_ack_ids` 确认收到。旧端、切主冻结、撤权、项目归档或整机停止中均不重签。卡片只投影 `recovery_ready`、`recovery_cancel_protocol`、进度与重试信息。
  - `recovery` 在隔离态依次经过 `probe_pending`、`probe_verified`、`agent_pending`、`reconciling`。重试更换代次。短期凭据只经心跳响应与内存管道交给原实例，仅可向 `POST /api/agent/sync` 提交绑定主机、实例、项目、租约、尝试、执行代次、重置代次及 `recovery_op_id` 的 `recovery_receipt`。不重放任务。保卡期间，任务超时或控制面失联满一小时仍停止计算。恢复须核实任务退出和队列排空。仅冷启时同端点硬件与池卡均为 CPU、本代任务明确为纯 CPU 且未发现用卡记录时免验显存，其余须核实显存归零。确认交付或同代撤权隔离并完成清理后，随结算保存 `handoff_pending`。普通通道首次同步确认同代空闲后清除进度，刷新 `idle_since`。交接期间不派单，下一单接管前不释卡。回包丢失可凭有效授权重交相同回执。重启或超时后换代重探，确认原进程退出才替换本次交接的旧令牌，不重复清理或结算。
  - 原成员退池、被移出或删号时，撤权事务将进行中的 `recovery` 永久转入 `cancel_pending` 并递增代次（重新入池也不复活），清理受限及交接凭据；巡检按 180/300/600 秒推进诊断与无凭据 `cancel_probe` 核验（双端声明 `recovery_cancel_protocol=1`），确认计算退出、显存排空且交付安全后转 `cancel_verified`（证据 90 秒有效，超时不放宽交付保护）。池主或池内管理员经 `cards/release` 携带 `confirm_recovery_cancel` 与当前代次确认后，原子消费保护并登记停卡，VM 锁内二次终检通过后释放保卡锁；旧端保持保护不降级强停。`warm_cards[].recovery` 取消态投影 `generation`、`cancelled_at`、`cancel_from`、`cancel_reason`、`cancel_after`、`diagnostic`、`release_verified_at`、`message`、`blocked_by`、`blocked_reason`。
  - 断线空卡沿用原空闲计时。原 Agent 在线并核实空闲后可直接复用。普通通道未恢复时，须核实原端点空闲、无任务和租约占用、无停机或交付阻塞，才可冷启。受限恢复交接保留 180 秒，期间只等原通道。
  - 网页收编卡换代时，准备任务和 `launch_worker` 携带 `prev_instance_id`。仅在领取启动指令前，允许同端点的匿名心跳沿用该实例号。须明确报告 `local_busy=false`，无尝试、看门狗状态或远端进程。准备回执和启动指令始终核对新实例号。
  - 离线满 180s 且本池存在仍可能计费的托管卡（`managed_unconfirmed > 0`）时，事务内登记唯一事件并在事务外定向推送给池主（`service.notify(..., to=[owner], cat="host_lease")`），按离线周期、单代抢救与单次释放分别去重，无活跃托管卡不推手机。
  - `labmon colab host run / install --offline-stop-s <秒>` 默认和下限均为 3600 秒。供给端与看板失联、VM 上的看板同步和控制操作均中断满该时长，且能核实平台状态、没有在途操作、所有槽已结束并确认交付或无需交付时，本机守护才可自主停卡。缺少控制链路证据时保留。
  - 独立 VM 看门狗（`colab_vm_guard.py`）记录控制间隔，持锁复核停卡，不按本地空闲时间自主释放。自动交付在[正常等待窗](colab-pool.md#自动交付与抢救)内保持 `pending` 和 `active`。不可重试或等待超时才进入结果抢救，固定 `rescue_started_at`（后续报告只可缩短不顺延），常规抢救窗 `1500s`，交付截止 `1800s`。到期时 VM 在本地记 `delivery_expired=true` 并结束等待。自动交付记 `drive_stage=expired`，保留计算退出码和上游错误，缺少原因时用 `result_unconfirmed`。看板将对应槽置为 `reconcile_hold`（`hold_from=result_unconfirmed`），暂停复用。供给端和 VM 均上报 `isolation_protocol=1` 时，在线实例详情显示 `isolation_ready=true`。自动交付到期且协议就绪后可签发 `drive_stage=revoke`，携带原六项同步身份及 `execution_gen`。`cleaned` 必须回显当前重置代次及匹配的 `isolated_gen`、任务和物理启动身份。核验通过后可复用，原记录仍为 `expired`。交付到期和重置超时均不触发整机释放。同代交付确认后仍接收迟到的清理回执，按槽恢复复用或继续已申请的释放。自动模式须有供给端核验回执。同代租约一旦进入 `result_state="confirmed"` 即双端单调锁定（仅绑定新租约重置），清理租约目录前先持锁原子持久化终态与 `cleaned=True`（未确认拒绝删目录），且交付未确认或抢救窗内阻断 Agent 提前空闲/释卡超时退出。

- **内部协议增量（白名单可选字段，向后兼容旧客户端）**：
  - 供给端请求带 `X-Labmon-Client`（运行中的 labmon 提交号）。心跳成功响应附 `commit` 与 `client_status`，沿用 `wait` 的版本判断。只有 `outdated`、`below_minimum` 允许[空闲升级](colab-pool.md)，`current`、`unknown` 或缺少信号均跳过。最低版本不阻断供给端对账与回执。
  - `POST /api/colab/provider/heartbeat` 请求新增：`guard_version`（int，首版 `1`）、`recovery_gen`（int）、`sessions_complete`（bool，超过 64 条或身份有重复/歧义时为 `false`）、`guard_events`（单次最多 16 条未确认自主止损摘要，服务端保留最近 128 个去重编号，不含凭据/路径/原始异常，不参与 CU 记账）、可选 `colab_cli`（供给侧本机 `google-colab-cli` 版本摘要 `{version, latest, min_version, outdated, update_available, checked_at}`，服务端按唯一常量 `MIN_COLAB_CLI_VERSION = (0, 8, 0)` 重算 `outdated`/`update_available`）；`sessions[]` 新增 `origin_op_id`、`local_busy`、`guard_state`、`attempt_id`、`lease_gen`。响应含 `reconcile_accepted`、`accepted_guard_event_ids`。新鲜完整采样获准后，`guard_bindings[]` 仅回传本池已确认上线且端点匹配的受保护实例，含会话名、端点、创建编号、主机与实例标识、`vm_launch_op_id` 和 `guard_version`。供给端按本地创建、收编或在途启动凭证补记物理身份。重复、迟到、未核对的样本不补记。
  - **异步心跳与解耦派发**：`POST /api/colab/provider/heartbeat` 仅做采样验证、事务内对账、回执消费、持久化意图与授权投影（`sync_assignments`），提交后异步唤醒抢卡调度，不在心跳响应路径同步执行抢卡或远程派发；待发意图经 `flush_pool_side_effects` 与幂等键在重启后自动补派。
  - 看板按池串行提交心跳。每次签发令牌同时递增 `provider_epoch`，撤销和清理快照保留计数。旧令牌及旧水位属第 0 代。首帧和旧端可省略该字段，由看板按已鉴权的 `provider_id` 绑定。成功响应返回该整数，守护后续心跳回显。身份或代次不符时返回 `stale_sample=true`、`reconcile_accepted=false`，不更新文件。`sessions` 回执同样核对注册身份和代次，不符返回 403。已撤销令牌无法通过鉴权。
  - 带有效采样身份且查询成功才递增 `snapshot_seq`。文件、库和内存按 `(provider_epoch, snapshot_seq)` 比较，新代从 1 起算。相同 `provider_id`、`boot_id` 内复核 `sample_seq` 和 `observed_at`，重启允许新时钟，保留最近 64 个已退出的启动标识。同代重复或迟到采样只续 `last_seen`，不覆盖会话和在途记录。写事务内复核文件最新采样，已被取代的心跳不对账。
  - 新守护心跳带 `missing_sessions`，按会话键列出缺失记录的身份摘要，无缺失发空对象。摘要绑定端点、实例、创建与启动操作、租约及控制代次和首次缺失采样。完整清单首次漏报只暂停该卡操作，保留凭证，原实例再现即恢复。看板仅在同代连续两份已接受清单携带同一摘要且热卡已移除时，在 `confirmed_gone` 原样回传该项（每次最多 64 项，丢包可重发）。宿主机须再核对本次采样、代次和原记录，存在在途操作、未决创建或待发回执时保留。
  - 旧看板缺少 `confirmed_gone` 时新守护不据清单删除。旧守护（`guard_version=1` 且未带 `missing_sessions`）遇热卡疑似缺失或本轮刚移除释放中的卡时，看板暂回 `reconcile_accepted=false` 防止提前清理。重复或迟到心跳不下发消失确认。
  - 同一次请求切换入口只按最终结果判断连接恢复。供给端须收到新鲜完整心跳的确认，恢复代次不变且普通回执已清空才继续轮询。停卡指令携带已知的 `vm_launch_op_id` 和 `release_kind`（`manual` 手动、`automatic` 自动）。看板投递前复核交付与当前停卡编号。供给端重启后，仍在线的受管会话只重放明确手动的停卡指令。自动或无标记旧指令以 `confirmed=false`、`error_kind=stop_revalidate` 结清，交看板复核。若启动回执丢失，供给端先核对归属与端点，用物理启动编号和实例标识探测看门狗，按停卡指令核实当前租约。领取释放权后复核租约，再执行停卡。远端探测报告回收仍需列表确权。
  - 心跳与 `sessions` 回执拒绝查询失败、超过 64 条、空名称、具名重名、端点或实例标识重复、`?` 缺端点等异常快照。同名换端点或实例也拒收。心跳响应沿用 `web_bindings`，按原键返回两类收编卡的完整端点、收编标志和绑定方式。首次收编即使只有 Drive 回执，也可按本池唯一绑定报告 `local_busy`。身份不明保留未知。只有原启动独占在途且 `local_launch_op_id` 与在途清单、原预约一致，才可用本次证明核销忙碌。网页换代保存 `prev_instance_id` 供重启后只读核验，缓存和前代均不授予控卡权限。若具名卡消失且原有效端点不在列表中，其他端点的问号不妨碍确认消失。端点不明、身份冲突或有未决申请和对账任务时仍暂停确认。匿名端点与在途申请并存时，仍可核对已绑定卡在线及原进程存活，不累计缺失、不据此释放或重开。停卡须核实原端点已消失。
  - 临时 Agent `POST /api/agent/sync` 的 `ephemeral_meta.pool_lease` 保留租约四元组，增补 `guard_version`、`guard_state`（`active` / `idle` / `rescuing` / `releasing` / `fallback`）、`result_state`（`not_required` / `pending` / `confirmed` / `failed` / `unknown`）、`guard_reason`（`result_unconfirmed` / `drive_auth_expired` / `missing_target` / `runtime_limit` / `release_failed`）、`sync_fail_count`（自动模式可选，当前尝试连续上报的交付失败次数，探测瞬断、可重试传输错误和重复心跳不累加）、`rescue_rem_s`、`rescue_hard_rem_s`（VM 仅传非负剩余秒数，看板按本地时钟落截止，严禁传 VM 墙钟）。

#### Colab 池历史与排队

`GET /api/colab/pools/<pid>/series` 支持 `range=24h|7d|30d`，默认 24h，桶宽依次为 1 小时、6 小时、1 天。响应按查看者、权限和内容生成 ETag，`Cache-Control: private, no-cache`。携带匹配的 `If-None-Match` 返回 304。非成员即使携带旧标签也返回 403。

- `ts[]` 为桶起点（Unix 秒）。`metrics` 下各数组与之对齐，缺测为 `null`。保留 `cu`、`gpu`、`vram_pct` 和 `members[].cu/gpu_h`。CPU 用 `cpu_used/cpu_total`（核）、`cpu_pct`，内存用 `mem_used/mem_total`（GiB）、`mem_pct`。先按实例取桶内均值，再合计用量与容量。内存优先用匿名页，缺失时用工作集。核数上限不全时只给已用核数。
- `summary.cu/gpu` 给出 `avg/peak/peak_ts`，CU 另有 `total`。`summary.vram/cpu/mem` 给出 `avg_pct/peak_pct/peak_ts`。CPU 的 `peak_abs` 为最大已用核数，另有 `avg_used/peak_used/peak_used_ts/peak_pct_ts/peak_pct_used`。内存的 `peak_abs`、`peak_used` 和 `peak_total` 为利用率峰值桶的已用量与容量。CPU 无百分比时 `peak_ts` 取核数峰值桶。

`GET /api/colab/pools/<pid>/timeline?days=<1..60>` 直接返回下述 `timeline` 对象。省略 `days` 默认 1 天，重复、空值、非整数或超出范围返回 400。与总览共用快照时刻和排队推演，尚无快照时按当前时间向下取整到 10 秒。仅正式池成员可读，备机可答。与 `/series` 一样按查看者和权限隔离 ETag，返回 `Cache-Control: private, no-cache`。匹配 `If-None-Match` 返回 304，失去成员资格后返回 403。

`GET /api/colab/pools/<pid>/queue` 先按全池排位再分页。`offset` 从 0 起，负数按 0 处理。`limit` 默认 50，限制在 1–200，非整数返回 400。`items[]` 与 `waiting[]` 字段和权限一致，`pool_rank` 保留全池序号。`total` 是完整条数，`has_more` 表示是否还有下一页。

`/overview.json` 的 `colab_pools[]` 另有以下摘要。

- `member_stats[]` 保留账号、角色、累计 CU、占卡和排队数，增加 `weight/cu_7d/member_cu_limit`。`due_share` 为权重占比，`actual_share` 为近 7 天池任务 CU 的实际占比，总用量为零时为 0。多人池按 CU 除以权重升序给出 `fair_rank`，从 1 起，同分并列。是否超用以 `fair_state` 为准。近 7 天池总用量低于 1 CU 时全员为 `ok`；达到 1 CU 后，实际占比相对权重占比偏高或偏低超过 15% 时分别为 `over` 或 `under`，其余为 `ok`。单人池顺位为 `null`，状态为 `ok`。
- `timeline` 含 `now/win_start/win_end`（Unix 秒）、`days`（回溯天数）、`truncated`（历史是否截断）、`lanes[]`、`items[]`。总览以快照 `generated` 为 `now`，默认回溯 24 小时（`days=1`）。`win_start = now - days × 86400`，`win_end` 覆盖当前时刻、所有时间块和收尾线。空池两个数组均为空，`truncated=false`。
- 已完成和失败的尝试只要与历史窗相交就保留真实起止时间。总览最多保留最近开始的 400 条，单池接口最多 1500 条，有更早的记录被省略时 `truncated=true`。在跑和停止中的尝试不占历史名额。尝试按开始时间、尝试编号升序排列，再附排队推演。
- 每行含 `id/host_id/label/accel/state/card_deadline/is_virtual`，状态为 `running/idle/planned/ended`（`ended` 为已释放、当前不在线的历史实例）。虚槽的 `host_id` 为空串，未知截止时间为 `null`。拼卡任务共用一行。
- 时间块含 `id/lane_id/kind/start_ts/end_ts/owner/project/job/accel/est_switch_ts/over_budget/is_mine/redacted`。展示历史 `done/failed`、在跑或停止中的 `running` 和排队前 60 条中已排入槽位的 `queued`。无明确估时时按调度器的占槽终点画块。有读取权限的管理员和提交者可看明细，其他成员看到的 `project/job` 为空串、`redacted=true`，换卡时刻与预算提示隐藏。

- **总览 `colab_pools[]` 与 `GET /api/colab/pools/<pool>/host` 权限投影**

总览按可见池的业务、计费与供给状态刷新。同一健康状态下，仅心跳时间、采样序号变化可复用总览及 ETag，最新心跳见池详情。停卡重派沿用同一轮记录，只在首次进入和重试后确认停卡时记事件。

| 范围 | 字段 | 类型与语义 |
|---|---|---|
| 池主与成员共有（池顶层） | `provider_online`、`provider_status`、`provider_frozen`、`lease_frozen` | `provider_online` 为已对账可用布尔；`provider_status` 取 `online`/`stale`/`offline`/`reconciling`/`reconcile_failed`。同一在线进程上一轮已核对时，会话列表瞬断（含列表接口 404、410）在短时重对账期间也适用两轮防抖。首轮保留 `online`，但 `provider_online=false`，连续两轮失败才显示 `reconciling`，持续未完成对账满 180 秒转 `reconcile_failed`（通信仍在线、仍阻断派单，不伪造物理断线）；`provider_frozen` 为自动离线冻结（优先级高于 `reconciling`/`reconcile_failed`），`lease_frozen` 为切主冻结（可并存） |
| 池主与成员共有（`provider_info` / `provider`） | `guard_version`、`sessions_complete`、`online`、`reconciled`、`last_seen` | 旧供给端缺省或 `guard_version=0` 时前端提示升级，不虚报保护已启用；详情池主另含 `last_valid_heartbeat_at`、`last_reconciled_at`、`recovery_gen`、`control_gen`；`unreconciled_since`（Unix 秒或 `null`）与 `offline_latched`（布尔或 `null`）在总览 `provider_info` 与详情 `provider` 中均仅向池主返回；`colab_cli`（本机 `google-colab-cli` 版本与升级状态）严格仅池主可见，非池主成员视角彻底剥离 |
| 仅池主可见（`provider_info` / `provider`） | `unnamed_session_count`、`sessions_ambiguous`、`sessions_error`、`pending_ops` | 服务端按列表重算尚未收编的未命名会话数。身份无法核实时标记歧义，查询失败时提供脱敏短因。详情 `provider.pending_ops` 为 `{inflight, outbox, manual_stops}`（三项可能重叠，仅作整池解冻核对提示）。 |
| 仅池主可见（池顶层） | `managed_unconfirmed`、`guarded_count`、`rescue_count`、`rescue_until`、`rescue_hard_until`、`supply_alert` | 按受管实例去重计数；两项截止为最早看板 Unix 秒或 `null`；`supply_alert` 取 `rescuing`/`release_unconfirmed`/`offline`/`reconcile_failed`/`stale`/`reconciling`/`null`；任一托管卡停卡失败或待确认满 60 秒时优先显示 `release_unconfirmed`；普通成员响应不含上述字段 |
| 池主与成员差异（历史统计过期） | `sync_stale`、`rate`、`active`、`updated` | 总览池卡与详情顶层复用 `quota.colab_sync_stale()`：`sync_stale`（`{reason: "age" \| "ended", age_s}` 或 `null`）仅向池主返回，非池主隐藏过期历史 `rate`/`active`/`updated`（成员详情不返回，成员总览与项目预算不露出过期值） |
| 仅池主可见（池顶层、`provider_info` / `provider` 与详情顶层） | `stats_health` | `{status, issue, usage, drive}`，旧供给端未上报时为 `null`。`usage`/`drive` 各自记录 `{status, error_kind, fail_streak, last_attempt_at, last_success_at}`（`error_kind` 取 `auth`/`proxy`/`offline`/`transient`/`limited`/`other` 或 `null`，`status` 取 `ok`/`retrying`/`auth`/`proxy`/`failed`/`stale`；`issue` 取 `usage`/`drive`/`null`）。周期心跳与手动 `usage` 回执按采样时间合并，不改变 `provider_online` 或触发手机推送；总览缓存按状态、错误类别和阈值跃迁失效 |
| 仅池主可见（详情 `provider`） | `failures` | 按操作列出本进程累计失败次数 `count` 和最后错误 `last_error`（异常类型及可选系统错误码）。最多保留最近失败的 128 个池，重启清空 |
| 仅池主可见（`warm_cards[]`） | `last_stop_error` | 本轮最后一次停卡失败的脱敏短因。`stop_fail_count` 包含未收到回执的重派次数，`next_stop_retry_at` 为下次重派时间。无回执不计入通知阈值 |
| 仅池主可见（`warm_cards[]`） | `guard_version`、`guard_state`、`result_state`、`drive_stage`、`guard_reason`、`rescue_started_at`、`rescue_until`、`rescue_hard_until` | 未知或缺少 `guard_version` 时不可展示为已启用离线看门狗保护；`drive_stage` 展示供给端同步阶段（`preparing`/`ready`/`running`/`pushing_ckpt`/`finalizing`/`pushing_out`/`confirmed`/`rescuing`/`expired`），普通成员响应一律剥离 |
| 池主与成员共有（`warm_cards[]` 非池主脱敏摘要） | `state`、`rescuing`、`rescue_eta`、`delivery_unconfirmed`、`result_retained`、`disk_block` | 本地保留标记跨任务有效，磁盘余量不足为 `low`、无法核实为 `unknown`、正常为空。非池主仅见状态和截止秒，不含 `guard_reason`、他人任务名或控制按钮 |
| 非池主可选（池顶层） | `supply_block` | 仅在池内存在抢救保护（`rescuing`）或释放待确认（`release_unconfirmed`）实例时向非池主返回脱敏阻塞标识，不含计数与敏感诊断，不计入侧栏红点 |

### Colab 池成员邀请确认制、Google 邮箱与 Drive 自动共享

Schema v6 增量新增 `account_google`（本人 Google 邮箱与递增 `revision`）、`colab_pool_invites`（独立待接受邀请表，存在即 `pending`）与 `colab_drive_shares`（目录绑定、代次 `generation`、期望/已授权/待核实收件人、目录/权限标识与补偿重试状态）；Schema v11 在 `account_google` 增量补列 `drive_auth_at REAL`（仅记录本人首次本机 Google Drive 授权完成时间戳，不含任何凭据，随 `/api/me` 暴露）；既有 `colab_pool_members` 保持纯正式成员语义，迁移不改动存量正式成员。

Schema v9 增加 `colab_public_roots`、`colab_public_shares` 与 `colab_public_refs`。供给端心跳用 `drive_public_protocol=1`、`drive_public_ready`、`drive_public_code` 报告公共区体检结果，`public_binding` 包含 `shared_id` 和 `shared_category_ids`。当 `drive_public_protocol=1` 且基础 Drive 体检失败或尚在 `pending` 时，`drive_public_code` 继承真实基础错误码（服务端同步纠偏旧供给端误报的 `upgrade_required`；基础就绪但公共码缺失或残留升级码时回落 `unknown`），仅确认旧协议为 `0` 才报 `upgrade_required`，`*_ready` 仍严守真实授权与目录检查。`GET /api/colab/pools` 仅向本池池主及已获读权限的当前成员返回 `public_drive` 绑定。池主另可见按资源汇总的 `usage`，含活跃租约数 `active` 与末次引用时间 `last_used_at`（Unix 秒）。成员管理中的 `public_share` 单列授权状态（等待态同步透出真实 `error_code`）。

Schema v10 新增 `colab_public_submissions`。池配置的 `provider_state.public_policy` 缺省为 `auto_append`。列表、详情、供给视图和总览返回 `public_policy` 与 `public_submissions[]`（`user,resource,state,updated_at,error`），`state` 含 `pending`、`approved`、`copying`、`finalizing`、`failed`、`uncertain`、`published`。池主可见全池未完成提交，成员只见自己的。已发布项从列表移除，名称仍保留。用法见[公共资源](colab-pool.md#公共资源)。

| 主节点 POST 接口 | 权限和动作 |
|---|---|
| `/api/colab/pools/<pid>/public-policy` | 仅池主提交 `{"public_policy":"auto_append"}`。可选 `auto_append`、`submit`、`owner_only`。复用 `config` 的字段和校验。 |
| `/api/colab/pools/<pid>/public` | 当前成员的项目令牌或账号会话。请求带 `action` 和 `resource`。本人 `prepare` 取得投放目录及绑定摘要，`submit` 带回 `binding,source_id`，`withdraw` 撤回（含 `approved`）。仅池主可指定 `user` 批准（`approve`，`pending`/`failed` → `approved`）、拒绝（`reject`，含 `approved`）或发布。 |
| `/api/colab/provider/public` | 专用供给端令牌限定本池。供给端 `drive_public_ready` 为真时，心跳返回至多一条 `public_assignment`（`user,resource`）：`auto_append` 优先 `approved` 其次 `pending`，`submit` 仅取 `approved`，`owner_only` 不派发；领取和终检均复核策略及 `claim` 前缀（`apv:` / `auto:`）。 |

手动和自动发布都用 `begin` 领取单池互斥许可 `claim`（池主 `own:`、供给端批准项 `apv:`、供给端自动追加 `auto:`），复制后用 `commit` 携带许可和新副本 `target_id` 取得最终移动许可。`commit` 复核绑定与策略：非池主在 `submit` 下仅放行 `apv:`，防止中途从 `auto_append` 切回 `submit` 时静默发布未批准项；`owner_only` 一律拒绝。池主 CLI `publish` 兼容消费 `pending`、`approved`、`failed`。提交、领取和终检均核对成员资格、个人和公共授权、绑定代次。撤回、拒绝和撤权在终检前可取消复制或删除 `approved` 项。移动并核对目标后 `done` 确认，`fail` 只记录预定义原因。复制失败记为 `failed`。复制、校验失败或终检明确拒绝时尝试回收暂存副本。最后一步结果不明记为 `uncertain`，保留名称与副本供核对。文件与 Google 凭据不经过看板。

- **原子接受与离池撤权**：
  - `POST /api/colab/pools/<pid>/members/accept`（`{invite_id, google_email?}`，已有邮箱可省、首次必填）在账号互斥与单个 SQLite 写事务内校验邀请归属、规范化保存邮箱、消费邀请、写入正式成员、递增 `members_ver` 并登记本池及受邮箱修改影响池的授权意图；任一步失败整笔回滚。
  - 改邮箱按所有正式成员池先撤旧再授新；清空邮箱仅撤销托管 Drive 权限，保留算力资格与历史文件。退出（`leave`）、移出（`remove`）与删号统一走 `_revoke_member_in_tx`，立即失效看板资格、将进行中的热卡恢复转入永久取消态并持久化撤权意图（供给端离线期间保留直至确认完成），不删除历史结果文件。存在未清理托管权限或在途操作时阻断删除池主账号。
- **权限边界与投影隔离**：
  - `/overview.json` 顶层新增 `colab_invitation_count`（待接受邀请数）；`colab_pools[]` 默认仅含正式所属池，其 `my_drive` 仅含 `{state, error_code, can_retry}` 摘要、不含目录链接；仅池主视角附带 `pending_invites_count`（本池待接受邀请整数计数）、`revocations_count`（本池离池撤权记录整数计数，与 `GET /api/colab/pools/<pid>/members` 的 `revocations` 同口径）与 `has_custom_config`（是否保存过任意非默认池配置或抢卡策略，布尔值），非池主视角均剥离（`/api/colab/pools` 与 `/api/colab/pools/<pid>` 同口径）。
  - `GET /api/colab/pools` 与 `GET /api/colab/pools/<pid>` 在非池主成员 `my_drive.state === "shared"` 时附加规范 `folder_id`、`webViewLink`（严格校验 `https://drive.google.com/drive/folders/<id>`）与 `can_fetch: null`。
  - 仅 `GET /api/colab/pools/<pid>/members` 仅向池主返回其他正式成员邮箱（`active[]`），且不下发他人目录链接；`pending[]` 不含邮箱，`revocations[]` 用 `scope` 区分个人与公共撤权，不展示完整历史邮箱。
  - 失败响应读 `error`：`400` 参数或邮箱非法、`401` 未登录、`403` 无权限或资格失效、`404` 账号不存在、`409` 已入池/邀请已结束/不可重试/池主不可退出/备机 `standby`。
- **团队桌面 OAuth 客户端与纯 Python Drive-only 体检及 Provider `drive_grant` / `drive_revoke` 协议**：
  - `GET /api/colab/drive-oauth-client`（`read` 作用域，已登录成员可读，标 `Cache-Control: private, no-store`，备机回 409 `standby`）：返回团队桌面 Google Drive OAuth 客户端配置状态 `{configured, client_id_masked, app_name, updated_at, updated_by, can_manage}`，默认绝不返回 `client_secret`；仅本机 CLI 显式带 `?for=cli` 时在已登录态按需附带换 token 所需的 `client_id`、`client_secret`、`auth_uri`、`token_uri`。`POST /api/colab/drive-oauth-client` 与 `DELETE /api/colab/drive-oauth-client` 严控 `admin=True, lan=True` + 主备租约门控，接受 Google Cloud 下载的桌面应用 JSON（`{"installed": {...}}` 或 `{"raw_json": "..."}`）或显式 `{client_id, client_secret, app_name?}`（拒绝 Web 应用），以 `0600` 原子保存于 `state_root()/colab_drive_oauth_client.json`（已入 `backup.SKIP` 不进冷备），仅返脱敏摘要、绝不回显或打印 `client_secret`。看板绝不存储任何成员的 `refresh_token` / `access_token`。
  - `POST /api/colab/provider/heartbeat` 携带能力字段：`drive_scope_level`（`"full"|"app_only"|"none"`）、`drive_share_ready`（bool）、`drive_sync_ready`（bool）、`drive_setup_code`（白名单体检码）、`drive_checked_at`（Unix 秒，0 表示未知）与 `drive_share_protocol` / `drive_public_protocol` / `sync_protocol`（`0|1`）。协议声明与当前授权/网络就绪分离：新版 Host 即使在 `pending` 或体检失败时也稳定声明三项协议为 `1`，而 `drive_share_ready` / `drive_sync_ready` / `drive_public_ready` 保持 `false`；本机缓存、`service_status` 与心跳共用同一规范化入口。守护重启时，若本机绑定和授权仍匹配，首帧沿用上次共享与同步均就绪的结果和原体检时间，后台自动复检。已就绪时首次遇到 `network` 或 `rate_limit` 保留原结果和时间，30 秒后复检，连续失败两次才上报网络波动。其他错误当轮上报。池主完成一次 `labmon colab drive-login` 与 `labmon colab drive-setup --pool <pid>` 后，纯 Python Drive-only OAuth 一步同时就绪本机目录自动共享/撤权与远端 VM 全自动三段同步（`drive_scope_level="full"`、`drive_share_ready=true`、`drive_sync_ready=true`）。
  - 看板租约主节点接收有效心跳后按池串行投递（优先撤权、空闲零写），发件箱不存邮箱、出队实时组装 `binding_id`/`generation`/`user`/`google_email`/`folder_id`/`permission_id`/`managed_permission`/`fresh_only`/`previous_attempt`/`reconcile_only`；供给端用独立后台线程串行执行权限操作。`scope=personal` 仅在 `users/<成员>/` 授予 `writer`，`scope=public` 仅在 `shared/` 授予 `reader`，池根不授权。分页确认来源和角色，继承写权限冲突时不确认只读。换邮箱先撤旧权限，离池或删号同时撤两处受管权限。看板先提交数据库再确认发件箱，迟到授权若期望已变自动补撤。
  - `drive_share.state` 取 `needs_email`、`waiting_provider`、`waiting_setup`、`grant_pending`、`granting`、`shared`、`grant_failed`、`revoke_pending`、`revoking`、`revoke_failed`、`revoked`。脱敏错误码白名单：`network`、`rate_limit`、`recipient_invalid`、`policy`、`binding_conflict`、`permission_conflict`、`external_access`（托管已撤但仍存在外部/继承访问来源）、`scope_unknown`、`scope_insufficient`、`login_required`、`oauth_client_missing`、`token_expired`（刷新命中 `invalid_grant`）、`setup_required`、`unknown`；体检码另含 `ready`、`pending`、`upgrade_required`。

### Colab 池全自动三段 Drive 同步、行尾提示与本人交付投影

- **行尾同步提示与 `queue_add` 返回**：Colab 池队列行尾（`#` 注释，复用 `worker.pure.job_body` 边界）新增 `drive=<相对子目录>`、`drive=none`、`pull=none` 与 `public=`：
  - 池主未关闭同步且任务未指定目录，供给端具备自动同步（`drive_sync_ready=true`）且本人目录已共享：自动预拉 `<本人目录>/projects/<project_id>/`、运行中按 `.sync_token` 自动增量回传断点、结束后自动回传产物与完整日志（确认项目目录不存在时按空输入启动）；
  - 在默认项目目录或 `drive=` 指定目录下，自动同步只从 `checkpoints/<job_id>/` 恢复、增量写入和清理断点。同一任务重试沿用该分区，新任务即使同名也使用新分区。旧 `checkpoints/` 根下的断点保留供显式取回，自动同步不读取或迁移。
  - `public=datasets/flowers-v1,weights/orbit-v2` 声明 1 至 32 个互异的 `分类/名称`，分类限 `datasets`、`weights`、`envs`。禁止空段、保留名、子路径与重复键。与 `needs=` 独立，不能和 `drive=none` 同用。准备计划冻结目录绑定和授权代次，回执带 `public_key`。公共授权未就绪只阻止依赖它的任务。
  - `pull=none`：跳过个人输入与历史断点拉取，仍准备声明的公共资源并回传新断点与产物。新实例不继承上一单工作区。
  - `drive=none`：优先级最高，完全关闭本次三段同步与交付等待；
  - `drive=<相对子目录>`：相对本人目录，与 `drive push --drive` 共用校验。上传成功返回清单参数（JSON 的 `queue_hint`）和复用提示。目录名不可用 `none`，严格拦截空值、空白、逗号、重复键、绝对路径、远端前缀、反斜杠、`..`/`.` 段、重复分隔符与非法 `pull` 值（回 400）；
  - `POST /api/queue/add` 对 Colab 池新增返回 `job_ids`（任务名到数字 `job_id` 映射）；冷启与热卡复用统一注入共享下载缓存 `PIP_CACHE_DIR=/tmp/labmon/pip-cache`。
- **心跳协议与排队/热卡状态**：
  - `POST /api/colab/provider/heartbeat` 扩展 `sync_protocol`（`0|1`）、`drive_sync_ready`（仅 `sync_protocol=1`、`drive_share_ready=true`、`drive_scope_level="full"` 且供给端明确就绪时为 `true`）、`owner_folder_id` 与 `sync_receipts[]`（每次最多 16 条，按最久未发轮转并为临期准备回执预留槽位，服务端返回 `sync_ack_indices` 逐项确认；缺该字段的旧看板下供给端保留待确认回执）。`effective_require_drive_sync` 优先采用池主显式配置，未配置时按共享或同步能力判断。显式关闭后新任务默认不自动同步，明确指定 Drive 输入的任务与已签交付仍按各自计划执行。
  - 看板完成同步交换并提交事务后才返回 `sync_exchange_ok=true`，即使本轮没有写入也可确认。供给端只在完整采样获 `reconcile_accepted=true`、本机同代对账完成且交换获确认后采用 `sync_assignments[]`。可选 `sync_deferred[]` 列出本轮暂不能核对的尝试编号，这些回执留待补发。其余尝试以确认的计划为准，空列表撤销全部传输授权。只清理本次已发且已结清或被撤销的回执，保留传输期间新到的回执。
  - 仅收到 HTTP 200、会话查询失败、切主冻结、旧看板缺确认或计划不完整时，供给端暂停新动作，保留普通和共享槽回执，按原周期重发。撤销或暂停后即使再收到相同计划，旧任务也不能借新授权继续传输。
  - 自动上传核验清单后，`push_out` 随 `final_ok=true` 返回 `final_gen`、任务、租约、启动身份与成员目录 `member_folder_id`，`folder_id` 仍指产物目录。旧端字段不全时供给端用 `inspect_drive` 复核。供给端按完整计划保存 `verified` 回执，心跳重发至看板回显匹配摘要，再由 VM 在锁内核对本代身份、产物目录和两份代次并接受 `accept`。仅有摘要仍下发计划，双端确认后等待 `cleaned` 期间停发。热卡准备就绪、尚未开始计算时不派上传检查。
  - 自动准备、断点和产物回传共用心跳给出的 `remaining_s`，声明公共资源的准备阶段最多 1200 秒，其余每轮最多 300 秒。传输有进展时，VM 每隔至少 15 秒发一行固定心跳。连续 60 秒无输出即超时，首次瞬断约 5 秒后可在后续心跳重试。受管同步在同一独立内核中核对脚本 SHA-256、按需原子安装并执行。正常首次准备和启动各建一个内核。每次上传一次性凭据前重查租约，上传限 20 秒，异常补删限 15 秒。元数据和小文件请求最多 20 秒，分块传输单次最多 90 秒。供给端日志仅记池与会话摘要、阶段、尝试序号、步骤、耗时和错误分类。
  - 热卡首槽准备取消、失败或启动拒收后进入 `reconcile_hold`，追加槽只锁本次追加。供给端声明 `sync_protocol=1` 和 `prepare_cancel_protocol=2` 才接收 `cancel_prepare`。实例保留 `guard_version=1`，检查返回 `prepare_cancel_capability`。仅 `native` 与已审计的 `legacy_generation` 可写。实例心跳的 `cancel_guard` 限最近四条，供给端按目标查询。回执 `prepare_cancelled` 须带同启动号、同尝试及代次的持久记录，目标仍在准备、活跃或已声明释放时拒收。旧供给端可等待实例心跳证明。
  - `cancel_errors` 每批轮转 16 条，只报尝试身份、短码、能力、步骤、次数、授权序号和退避等状态。`cancel_progress` 持久化 `cancel_protocol`、`cancel_mode`、`compat_attempts`、`last_step`、时间基线和证明。`normal` 正常撤销，前代拒收后仅无释卡意图的空闲单槽可领 `compat` 授权，同一目标最多三次。协议未知、不支持、授权失效或耗尽次数改为 `probe_only`，每 300 秒只读复核。
  - 撤销后复核原尝试未执行、无竞争租约和任务、实例与供给端均确认空闲且结果安全。追加撤销不动邻槽。首槽先兑现释卡，登记停卡成功才清意图。否则连续三次启动失败保留 `reconcile_hold` 并标记 `start_failed`，其余恢复 `warm_idle`，沿用原空闲起点。断连期间下一单不计准备时间。
  - 可见排队预览行可带 `drive_stage="preparing"` 与 `drive_block_reason`（`invalid_drive`、`drive_auth_upgrade_required`、`drive_binding_pending`、`drive_not_ready`）；他人匿名行剥离上述明细。
- **本人交付投影（`drive_result`）与 `waits.py` 交付等待**：
  - 队列列表行（`GET /api/queue/ls`）、按查看者裁剪的总览 `hosts[].done` 与 `ephemeral_ended[].done`、项目快照 `jobs[]`、`/api/wait` `jobs[]` 与 `GET /api/colab/pools/<pool_id>/result` 共用同一 `drive_result` 结构：
    ```json
    {
      "job_id": 17,
      "attempt_id": "att-1",
      "pool_id": "colab:demo",
      "drive_result": {
        "state": "confirmed",
        "confirmed_at": 1796000000,
        "relative_dir": "projects/sample/runs/17",
        "folder_id": "demo-folder",
        "webViewLink": "https://drive.google.com/drive/folders/demo-folder",
        "generation": "g1",
        "run_id": "demo-instance",
        "fetch_command": "labmon colab drive fetch colab:demo --project sample --job 17 --attempt-id att-1 --dst ./results"
      }
    }
    ```
  - `drive_result.state` 取 `off`、`preparing`、`running`、`pushing_ckpt`、`finalizing`、`pushing_out`、`rescuing`、`expired`、`not_started`、`confirmed`；异常态附 `error_code`（默认 `prepare_failed` / `result_unconfirmed` / `drive_auth_expired` 等）。
  - 计算结束后，移除队列中的任务不取消正在回传或抢救的结果。用原 `job_id` 和 `attempt_id` 查询交付，同名重提会分配新编号。原编号已丢失的历史尝试无法续传。
  - **严格按查看者与绑定裁剪**：仅任务提交者本人且仍为当前正式池成员、目录绑定及代次一致且 `state === "confirmed"` 时，才附带 `relative_dir`/`folder_id`/`webViewLink`（同 `web_url`）/`generation`/`run_id`/`fetch_command`；其他有权查看任务的成员或管理员最多可见状态、时间或错误码；公共快照与等待游标绝不写入目录链接，`/api/wait` 去重键区分用户、项目与池/绑定签名。
  - `labmon wait --job` 独立保留计算状态 `st`（`done`/`failed`/`voided` 均可交付成功）：计算结束但交付处于 `preparing`/`pushing_ckpt`/`finalizing`/`pushing_out`/`rescuing` 时 `final=false` 继续等待；确认交付后直接打印 `fetch_command` 与 `webViewLink`；交付 `expired` 退出码返回 `1`；定向告警仅发给本人（`drive:<attempt_id>:<rescuing|expired>`）。
- **成员本机 AI 优先推拉 CLI（看板零文件中转，纯 Python Drive OAuth）**：
  - `labmon colab drive ls <pool_id> --public [--category datasets|weights|envs] [--json]` 使用本人凭据列出池内正式公共资源，禁止指定个人路径或项目。
  - `labmon colab drive ls <pool_id> [--project <id>] [--path <子路径>] [--json]`：经看板定位本人共享目录后列出远端文件与子目录；
  - `labmon colab drive push <pool_id> --project <id> <目录或包> [--drive <相对子目录>] [--json]`：经看板定位本人目录后从本机直传 Drive，默认规整为轻量源码包 `source.tar.gz`（跳过 `.git`/venv/缓存/密钥/大数据集与权重，限 5 万文件 / 100 MiB）；
  - `labmon colab drive fetch <pool_id> --project <id> --job <整数> [--attempt-id <尝试>] --dst <目录> [--json]`：核对目录、任务、尝试、实例与清单代次后取回 `output/` 与根下 `<任务名>.log`（未指定尝试查本人最新尝试，未确认不回退旧结果）。首次使用前在本机运行一次 `labmon colab drive-login`（授权范围不足或过期时提示重新运行 `drive-login`，也提供次级网页直链应急查看）。

## 立即采集

`POST /collect`（管理员）和 `POST /p/<id>/collect`（需项目写权）默认同步，发送 JSON 对象 `{}`。成功回 200 和快照，超时回 504 和 `error`，备用回 409 和 `standby: true`。默认最多等 45 秒。带 `fresh` 时内网最多等 90 秒，公网仍为 45 秒。部署脚本继续用 `POST /collect?fresh`，504 后轮询 `/overview.json` 核对生成时间。

两种模式都按同一规则选轮。带 `?fresh` 或 `?fresh=1` 时，目标是请求后才开始的一轮。普通请求可复用进行中的一轮，刚采完不到 10 秒可复用结果（`cached: true`）。已标记配置变更时，至少要完成一轮在变更后开始的采集。

仅显式指定 `async=1` 才异步。页面发 `POST /collect?async=1` 或 `POST /p/<id>/collect?async=1`，可追加 `&fresh=1`。服务立即回 202，不含快照。例如

```json
{"accepted":true,"cached":false,"generation":"a123456789abcdef","target_run":8,"done_run":7,"collecting":true,"state":"collecting"}
```

把返回的 `target_run` 和 `generation` 原样作为查询参数传给同一入口的 `GET /collect/status.json` 或 `GET /p/<id>/collect/status.json`。每次都按对应 POST 核验权限与主备。全局提交和查询均豁免最低客户端版本限制，项目级两者均受限。两个参数都只能出现一次，轮号为 1 至 16 位无前导零的正整数，实例标识为 16 位小写十六进制串，缺参、重复或格式错误回 400。只在 `state=collecting` 时继续查，命中缓存的 202 可直接给出终态。

| 响应 | 页面处理 |
|---|---|
| 200，`state=done` | `done_run >= target_run` 且目标轮成功。`finished_at` 是该轮结束的 Unix 秒数。立即条件读取 `/overview.json` 或 `/p/<id>/snapshot.json`，304 沿用原数据。项目页还会独立刷新时间线事件。 |
| 200，`state=error` | 目标轮失败或记录已过期，显示 `error` 摘要。每个采集线程只在内存中保存最近 64 轮的结果。 |
| 404，`state=removed` 或 403 | 项目已归档或移除、采集实例已更换（包括服务重启）或无权访问。未登录回 401。 |
| 409，`standby: true` | 本节点已转为备用，提示到主看板操作。 |

## 缓存、ETag/304、轻量化按需载荷、HTTP/1.1 Keep-Alive 与 gzip 压缩

- **HTTP/1.1 Keep-Alive**：`serve.Handler` 启用 `HTTP/1.1` 持久连接与 15 秒空闲读超时（`request_queue_size = 64`）；长轮询（`/api/agent/poll`、`/api/wait`）与立即采集等待期间不受空闲超时误杀；提前拒绝未读完请求体的写请求显式返回 `Connection: close`；`204`/`304`/`HEAD` 响应不携带多余消息体。
- **静态资源（`GET /assets/<name>`）**。工作台用 `assets/`，项目页用 `../../assets/`，兼容反代子路径。样式按页拆分，项目页按模板顺序用 `defer` 加载当前语言词典、`web-meta`、`common` 和 `pg-<模块>`；工作台首屏仅同步 `defer` 加载当前语言词典、`web-meta`、`common`、`ov-core`、`ov-home`、`ov-app`，其余 10 个非首屏重模块（`ov-help`、`ov-account`、`ov-sched`、`ov-storage`、`ov-fleet`、`ov-fleetops`、`ov-fleetgrab`、`ov-project`、`ov-colab`、`ov-announce`）经 `window.__LABMON_LAZY_MODULES__` 按路由/抽屉并发去重懒加载并在首屏绘制后空闲预热。构建时轻压缩 JS/CSS，按交付内容生成 12 位哈希文件名，缓存原文与 gzip 9 两种表示。强 `ETag` 复用文件名哈希，gzip 表示加 `-gzip`。需登录并具备 `read` 权限，未登录回 401，仅查内存白名单。响应带 `Cache-Control: private, max-age=31536000, immutable` 和 `Vary: Accept-Encoding`。
- **修复缓冲期**。worker 的 `status.json` 和总览 `hosts[].status.crash_hold` 提供活跃预约数组，缺省按空数组处理。每项含 `id`（完整预约标识）、`project`、`queue`、`name`、`ngpu`、`excl`、`start` 和 `until`（主机 epoch 秒）、`extensions`（0 或 1）、`remaining_s`（采样时向上取整）和 `can_extend`。按项目可见性过滤。等待项的 `code=crash_hold` 和 `why` 说明何时释放及如何回填，跨项目隐去归属。留卡摘要 `room.hold_summary[]` 用 `kind=crash_hold` 标记，其他项目只看匿名提示。控制接口用主机行的 `id` 与预约项的 `id`。
- **总览 HTTP 轻量化视图与按需只读拆分**：磁盘 `snapshot.json` 与 `file://` 离线单文件导出保持全量数据不变（`users.view(..., lite=False)`）。HTTP 服务模式下 `/`，`/overview.json` 与同步 `POST /collect` 调用 `users.view(..., lite=True)` 自动裁剪重字段：① 剥离 `hosts[].series`（原本非空时置 `series_omitted: true`）；② `occ` 裁剪为近 48 小时（保留进行中 `run`/`plan`、无 `t1` 及 `t1 >= generated - 48h` 条目）并在顶层附 `occ_days: 2`；③ 剥离 `disk.owners[].units` 与 30 天 `disk.hist`（保留 `df`/`ours`/按人摘要并置 `detail_omitted: true`）；④ `hosts[].status.plan.lanes[]` 保留全部车道级字段（含 `eta_hi`、`eta_reasons`、`more`、`fc`、`proxy` 等）并补充汇总 `end`（这条车道全部行最晚的 `t1`），`jobs` 只留在跑（`run`）的行，`hosts[].status.todo[]` 去掉逐行的 `jobs`、`deps`、`gang`，加 `n`（还会跑几行，在跑的在内）（`users._lite_plan_todo`）。逐行推演与依赖由 worker 状态与项目快照（项目页）给，CLI 与实验会话不经 `/overview.json` 取。完整明细拆为 3 个独立 `read` 只读接口按需拉取：`GET /api/host/<id>/series.json`（返回 `{"id", "series", "generated"}`）、`GET /api/overview/occ.json?days=<1..30>`（返回 `{"occ", "days", "generated"}`）、`GET /api/disk/detail.json`（返回 `{"disk", "generated"}`），全部复用 `users.py` 唯一可见性/脱敏投影与签名 LRU 缓存。
- **两页共用占用历史**。`GET /api/overview/occ.json?days=30` 以快照 `generated` 为基准，保留 `t1 >= generated - days * 86400` 的已结束任务和全部在跑任务。天数可带小数，缺省或非法取 7。总览 7 天内复用采集快照，超过 7 天或指定项目时按需读 SQLite `usage`，缓存随用量、快照和授权变化失效。首屏仍为 48 小时。
  - 项目页用 `GET /api/overview/occ.json?project=<id>&days=30` 补齐已收起清单。普通成员仅能查本人项目，越权返回 403。管理员直达他人项目无需加 `scope=all`，只返回该项目，附 `project/owner/readonly/can_manage`，他人项目只读。未登记项目对管理员返回 404。单项目不含未来推演，`plan_more=false`、`plan_end=null`，与 `plan_only=1` 同传返回 400。
  - `occ` 按主机 ID 分组。行内 `p/n/lane` 为项目、任务名和车道标签，`t0/t1` 为起止秒，`g` 是实际绑定卡号（纯 CPU 为空），`blocked_g` 是整机独占覆盖的其余卡号，`st` 为 `done/failed/stop/unknown/run`，总览另有 `plan`。单项目行另带 `root/queue`，旧记录可为空。按主机、项目、目录、清单、任务名和起跑秒合并，同次运行以结束记录为准。车道已收起时 `lane` 可为空。
  - 在跑块 `t1` 至少到采集时刻，未来估时保留。worker 慢或状态达到过期门槛时，`run` 行附 `stale_at`，表示校正主机时差后的最后状态时刻。匿名占用也保留此标记。两页以此提示数据停滞，不把它当作结束时间。
- **时间线估时与计划年龄**。登录后，`/overview.json` 与 `/api/overview/occ.json`（含 `plan_only=1`）共用以下可选字段。时刻均为 Unix 秒。
  - `occ[主机][]` 的 `run`、`plan` 行可带字符串 `est_kind`。`overrun` 表示已超估时，预计结束会随运行延后。`rough` 表示无可靠时长，按统计或缺省时长估计释放。两者同时成立时优先标超时。正常历史、进度、显式估时和未记录来源的旧计划省略该字段。准备阶段和历史行不标。匿名行保留枚举，沿用原有结束时间裁剪，缺少结束时间时不补造。
  - `occ_meta.plan_version` 是可见物理机所属分量的版本摘要（24 位十六进制）。单分量通常与项目车道、池排期和依赖预测共用版本，多分量按版本去重排序后汇总。整版拒绝或发布机远景撤销时，原因计入分量版本。恢复时同步换版。缓存命中和软节流沿用原版。无可见版本时省略。原始成员、推演机和输入版本不下发。
  - `occ_meta[主机]` 只列可见物理机。分量共用规划机校时后的 `plan_t`，年龄取 `max(0, generated - plan_t)`。近景边界 `near_end` 为起点加非负覆盖秒数。共享池远景只存于 `occ["pool:<id>"]`。直投或可承接远景的机器带 `far_agg: true`。可选的 `far_slots` 列当前获权且有活跃成员承接的池键，`far_join` 取可见近景最晚结束和边界的较大值，向上取整。首屏与分窗共用摘要。
  - `budget`、`no_fc`、`peer_stale` 时，整版缺排期可沿用原计划起点后 90 秒内仍待办且无冲突的行，保留原 `plan_t` 和版本，`reuse` 记原因。新近景不补旧行。上述中断或暂缺摘要时，若共享盘、分量、规划机、清单控制版本、资源与策略均未变，且规划机可见、池仍获权，可显示原 `computed_at` 校时后未满 120 秒的完整远景。连续回填不续期。隐藏未完车道时移除该项目的远景桶和整项目估时。换代、撤单、清空、替换、重试、换主、退池、撤权、冲突或已全量排完立即撤下。回填只供显示。联合待办以最新有效清单为准。开跑、认领或完工后，只有能核实原排期仍覆盖当前待排任务时才保留整项目估时。覆盖不明时，`jobs_done_complete: false` 表示 `jobs_done_ts` 只到已知任务，不能作为全部完成时间。
  - `plan_state` 在分窗前判定，`reason` 仅返回以下已知原因。
    - `invalid` 表示整版拒绝，原因是 `conflict` 或 `job_policy`。保留真实运行与待办。
    - `reused` 表示正常复用，原因是 `hit` 或 `soft_throttled`。
    - `incomplete` 表示 `peer_stale`、`budget`、`no_fc`、`stale` 或近景不足。零覆盖或近景未完成时仍可展示远景。
    - `ready` 表示有有效排期。分段推演须有正覆盖，`near_end > plan_t`，可包含整段正忙的机器。完整计划无未来排期时为 `empty`。
  - 可选的 `gap: {kind: "par_limited", t0, t1, par, cards, idle}` 说明计划起点至首次占卡变化间已证实的并行限制。区间为 `[t0, t1)`，整数 `par` 为其中一条受限清单的并行上限，`cards` 为主机卡数，`idle` 为原计划未占的卡数。仅当本机清单窗口已满、还有待跑单卡任务、调高并行数重推能提前完工且确实用到原计划空卡时返回。区间最晚止于重推新增任务结束。该原因只解释至少一张空卡，不能据此断定所有空卡都可用。共享清单、无重推证据或证据与当前占用不符时不标。摘要不含项目、队列、任务、路径、其他主机或重推明细。
- **联合清单排队**。`joint_status` 取 `expected`（预计本池）、`shared`（其他池也可接）、`eligible`（可承接）、`nofit`（本池规格不足）或 `skipped`（本池因单格时长上限或缺少依据跳过，由其他合规池承接）。每个池的 `queue.queued_total` 计本池专属排队，`backlog` 保留本池共享清单待领口径。`joint_eligible` 计本池可参与的联合行，`joint_waiting` 仅计等待归属本池的联合行。详情与分页包含两类任务，截断时 `items_total` 为完整条数。本人联合行带 `joint` 登记标识和 `generation`，`wait_pool` 受可见范围限制。匿名行只用 `joint=true` 标识联合。总览 `sched.unique_queued` 按可见项目去重，`pool.unique_queued` 在分页前按可见池取并集。`pool.my_unique_queued` 只计其中本人项目的普通排队与联合待领，跨池同一行只计一次，不含池外任务。旧快照缺字段时数量未知。`my_stat.queued` 仍按公平等待归属计数。
- **总览共享清单预计时段**（`/overview.json` 与 `/api/overview/occ.json`）共用 `occ`。算力池按清单去重后按时间窗返回有效时段。新增项带 `pool_plan: true`、`st: "plan"`、秒级 `t0 < t1` 和原有 `p/n/lane/g`。积压推演机（精确 DES 与流体）对共享清单输出目标主机具体物理卡号 `gpus`（纯 CPU 为 `[]`），已知目标与有效卡号的直接写入 `occ[主机 id]`（纯 CPU 在目标主机用 `g: []`）。仅缺目标或卡号缺失/无效时兜底写入 `occ[pool.pools[i].host_id]`（默认池 `pool`，命名池 `pool:<id>`），无待领项则省略该键。池行的 `g: []` 表示未定位，所需卡数 `gpu_n` 为非负整数，未知时省略。池行仅管理员和池成员可见，非本人明细沿用下文占用脱敏规则。预计块不参与主机负载、留卡或项目页事件。
- **快照、详情、记录与已登录页面（`/`、`/p/<id>/`、`/overview.json`、`/api/host/<id>/series.json`、`/api/pool/<id>/series.json`、`/api/overview/occ.json`、`/api/disk/detail.json`、`/p/<id>/snapshot.json`、`/p/<id>/events.json`、`/records.json`、`/fleet/<id>.json`、`/fleet/person/<name>.json`、`/api/hosts`）**：下发 `Cache-Control: private, no-cache` + 强 `ETag`（gzip 压缩版带 `-gzip` 后缀区分表示，严格符合 RFC 9110）+ `Vary: Accept-Encoding`；其中 `/`、`/index.html` 与 `/p/<id>/`、`/p/<id>/index.html` 在线均返回按语言共享的极轻静态壳（不含 `DATA`/`ME`，由 `web_boot.js` 并发拉取 `/api/me` 与 `/overview.json` 或 `snapshot.json?lite=1`，ETag 仅随语言与 UI 版本变化，仍要求登录与对应读权限）；请求带匹配 `If-None-Match`（支持 `*`、多值逗号分隔与 `W/` 弱比较）时返回 `304 Not Modified`（0 字节响应体，保留安全头与会话续期 `Set-Cookie`）。`/overview.json`、四个总览按需接口、`/p/<id>/snapshot.json` 与 `/api/avatar/*` 在内存签名命中时直接 304 短路，跳过投影、读盘、序列化与哈希计算。前端轮询带 `If-None-Match` 收到 `304` 直接跳过 `JSON.parse` 与重绘，切后台时经 `visibilitychange` 暂停 15 秒轮询，切回前台立即补拉并恢复。其中 `/p/<id>/events.json` 支持可选查询参数 `?days=<1..30>`（默认 30，支持整数或浮点并钳位到 `[1, 30]`，非法值回退 30），`days <= 7` 时直接复用全局快照 `occ` 切片；响应在 SQL 层仅按时间线白名单 `records.PROJECT_TIMELINE_KINDS` 过滤并剥离 `detail` 等无关大字段（有 `why` 的 `wait` 同步省去重复 `msg`），同队列同原因的 `wait` 相隔不超过 10 分钟就合并，`first_t`、`t` 是首末时刻，`n` 是记录次数，`sample_name` 是末条任务名，`reason_code` 是可选原因码。局部窗口按重叠时长估算次数，旧 `dt` 仍按偏移逐点裁剪，项目级全局指令（`glob: true`）通过顶层可选 `global_events` 单份下发不再按主机 N 倍复制（前端合并并兼容旧结构）。该接口缓存签名按本项目关联主机与全局指令代次（`store.project_events_sig`）隔离无关主机写入，且权限并发复核复用不含 `seen`/`client_seen` 续期噪声的语义签名（`users.perm_sig`）。`/records.json` 支持可选主视图 `view=key|alerts|ops|report|all`（无 `view` 且无 `cat` 时默认 `view=key` 排除高频常规 `wait` 噪音；指定 `cat=report` 时默认 `view=report`，指定其他非空分类时默认 `view=all`；显式 `view=all` 包含等待记录，主机等待明细保留约一天，满一天的整小时压缩为区间并保留至 30 天；非法值返回 400）、时间窗 `days=<(0,365]>` / `since=<>=0>`，两者同时传时以 `since` 为准，起点大于零时回传 `since`。列表响应含 `rows` 数组、`more` 布尔值、`view` 字符串及 `cats` / `views`（传非空 `cats` 时为计数对象，否则均为 `null`）。可选 `cats_only=1`（仅返回 `view`、`cats`、`views` 及可选 `since`，不返回 `rows` 与 `more`，供记录页与列表解耦异步刷新角标；保留 `cats=1` 向后兼容；非法值返回 400）；列表行、详情、各分类/视图 Facet 计数与 ETag 共用同一可见性函数 `users.visible`（含管理员对他人私有机的隐藏边界）并在写回缓存前完整复核记录与权限版本签名。
- **原生 `gzip` 压缩与紧凑 JSON**：`serve.Handler._send` 对 `Accept-Encoding` 支持 `gzip`（尊重 `q=0`）、状态码 200、原始体 `>= 1024` 字节且 `Content-Type` 为文本/HTML/JS/CSS/JSON/SVG 的响应自动压缩（或直发预压缩缓冲）并附 `Content-Encoding: gzip` + `Vary: Accept-Encoding`；不对 `application/gzip` 等二进制流重复压缩。JSON 接口采用紧凑序列化。
- **页面词典**。`i18n-overview-<语言>.<hash>.js` 含 `common`、`auth`、`member`、`disk`、`colab`、`onboard`、`admin`、`help`，`i18n-page-<语言>.<hash>.js` 只含 `common` 和 `member`。HTTP 壳按有效语言（`zh-CN` 或 `en`）缓存并计算 ETag，`Vary` 合并 `Cookie`、`Accept-Language`、`X-Labmon-Lang` 和 `Accept-Encoding`。首次切换按壳内相对地址加载另一语言，由 `registerI18n` 合并后重绘。词典变更只更新相关分包哈希和前端版本。离线单文件内联双语词典与脚本，登录页内联极简运行时及双语 `auth` 和必要的 `common` 键。`notify`、`errors` 和 `cli` 仅供后端使用。
- **前端版本指纹与安全自动刷新**：服务端按全部前端静态资源与页面模板内容计算 12 位短哈希（`collect.ui_version()`，每 2 秒按需检查变更，与静态资源和 HTML 壳同步更新，纯后端改动不变），在所有已登录响应（含 `304 Not Modified`）统一附带 `X-Labmon-UI-Version`（未登录请求不发送），并在 `/` 与 `/p/<id>/` 的 HTTP HTML 壳中写入 `<meta name="labmon-ui-version">` 锁定首屏基准。工作台、项目页与单机视图经 `common.js` 共享同一套逻辑：轮询发现响应头版本变化时，页面空闲（无打开弹窗/抽屉、焦点不在输入控件、无拖动、无待提交防抖写入与在途写请求）直接经带 `_ui` 缓存破坏参数的 `location.replace()` 绕缓存刷新（服务端对带 `_ui` 的 `/` 与 `/p/<id>/` 请求跳过 `304` 并下发 `Cache-Control: no-store`，加载后由 `uiReloadCleanUrl()` 静默清理地址栏中的 `_ui` 参数）；用户正在操作时不打断，顶部浮出温和提示条并在关闭弹窗、失焦或写入结束后自动刷新（若后续轮询回到当前版本则自动清除待刷新状态与提示条）；通过 `sessionStorage` 记录目标版本防止缓存异常引起刷新死循环，并在 `pageshow`（`event.persisted`）bfcache 恢复时通过轻量 `HEAD /api/me` 核对版本。
- **敏感接口严格不缓存**：`/login`、`/api/login|setup|logout|password|tokens/add|users/*`、`/api/me`、`/api/admin/backup` 等敏感与写接口及非 200 响应一律保持 `Cache-Control: no-store`。

### 项目页与项目快照

`GET /p/<id>/`、`/p/<id>/index.html` 与 `/p/<id>/snapshot.json` 共用当前查看者的完整项目视图。项目主人和管理员可读，无主项目限管理员。管理员查看成员项目时，`/p/<id>/events.json` 和 `/api/project/<id>/records` 返回该项目关联车道的事件和项目级暂停、优先指令，含个人主机和私人 Colab 池。快照缺失或无法解析时返回 503，等待页不含账号信息且带 5 秒自动刷新提示，JSON 返回 `{}`。在线请求不读取离线 `out/index.html`。采集完成时无需等待[后台导出](workbench.md)。`labmon render` 每次都同步读取最新的 `snapshot.json`，立即重写供 `file://` 打开的单文件。

#### 人工介入待办

项目页首屏、`GET /p/<id>/snapshot.json` 和 `?lite=1` 都带 `escalations`，仅含未关闭项，空时为 `[]`。待办变化会更新 `content_rev` 和 ETag，无需等采集。

| 请求 | 成功响应 |
|---|---|
| `GET /api/projects/<id>/escalations`，可加 `?open=1` 只看未关闭项 | `{ok, project, escalations, open_count}` |
| `POST /api/projects/<id>/escalations` 提交 `{key, reason, holding, summary, ask}` | `{ok, id, key, status, reason, holding, severity, delivery_result, suppressed_reason, escalation}` |
| `POST /api/projects/<id>/escalations/resolve` 提交 `{key}` | `{ok, key, status, already_resolved, escalation}`。不存在回 404，已关闭回 200 并保留原状态 |

`key` 匹配 `^[A-Za-z0-9._:-]{1,64}$`。事由限 `auth_or_external`、`decision_gate`、`stalled`、`safety_stop`。`summary`、`ask` 清理空白后分别限 1–80、1–120 字。仅服务端定级，`blocked` 对应 `warn`，`partial` 对应 `info`。传入 `severity` 或字段无效回 400。

每项含上述登记字段、`id/project/severity/status`、秒级 Unix 时间 `created_at/updated_at/resolved_at/last_pushed_at`、处理人 `resolved_by`、布尔值 `pending_push` 及投递回执。未处理或未发送的对应时间和处理人为空值。同项目同键只保留最新一项。`open` 满 24 小时未更新转 `expired`，处理后为 `resolved`，两者都取消补推。关闭后重新登记会换 ID。

手机只发给项目主人，沿用 `project_alert`。回执 `delivery_result` 与 `suppressed_reason` 的组合如下。

- `sent` 配空串。每项目滚动一小时最多成功两条，超限回 `suppressed/rate_limited`。
- `suppressed` 的原因包括默认关闭 `escalate_disabled`、未配通道 `no_push`、类别关闭 `muted`、未开常规回执 `info_muted`。仅 `dnd` 挂起，免打扰结束后项目巡检重新核对开关和额度并补推一次。
- 开关关闭时同键更新仍回 `suppressed/escalate_disabled` 并取消挂起。开启时同键更新回 `deduped/already_open`，保留原挂起状态。尚未送达的 `partial` 升为 `blocked` 可重新尝试。
- `failed` 配 `send_failed` 或 `bad_config`。投递失败不影响登记。

#### 项目快照新鲜度

项目快照的 `generated` 记录最近一次完整发布的采集时间。后台默认每 2 分钟核对一次。重启后已有快照的项目在首个间隔内错峰采集。无快照、归档恢复或收到立即采集请求时无需等待错峰。空闲且无变化时，成功核对计入采集线程的存活记录，磁盘沿用上次快照。下一次定时核对预计会超过 300 秒发布间隔，或逼近过期、归档门槛时，本轮提前发布。默认连续空闲时约每 4 分钟发布一次。跨进程读取仍按磁盘 `generated` 判断，默认超过 420 秒报过期，超过 600 秒阻止归档，工作台也须新鲜。手动唤醒、任务或状态变化触发完整采集，同一轮开始前的多次唤醒合并。

本地 SSH 通道繁忙、探针未发出时，该主机不计掉线或恢复，不追加采样历史。有同代有效缓存时，项目页保留上次连通状态和任务，标记 `stale` 与上次采样时间 `last_ok`。其他主机照常更新。

`content_rev` 和 [`revisions` 分区版本](schema.md#项目内容版本)只在同一项目和查看者下比较。权限、池成员或可见公告变化时，即使尚未再次采集，在线 `content_rev` 也会更新。下面三个 GET 同样要求 `read` 和项目查看权，先按当前权限投影。未登录返回 401，无权返回 403。均支持 `Cache-Control: private, no-cache` 与 `If-None-Match`，命中返回 304。

#### 首屏与任务明细

`/p/<id>/snapshot.json?lite=1` 返回 [48 小时首屏视图](schema.md#在线项目首屏)。完整快照、首屏和任务明细各自按响应字节生成强 ETag。按地址和查询参数分别保存响应。即使 `content_rev` 不变，采集时间推进也可能让任务移出窗口。收到 200 时同步更新 `generated`、`jobs` 和 `lite_meta`。

`/p/<id>/jobs.json` 查询全部可见任务，包括首屏省略的历史行。参数均可省略，筛选条件取交集。

| 参数 | 规则 |
|---|---|
| `lane`、`group` | 精确匹配车道和计划项 ID |
| `status` | 默认 `all`，支持 `running`、`failed`、`queued`、`unknown`、`done`。非 `done` 可合查为 `active` |
| `q` | 在 `id`、`cmd`、`command`、`reason`、`fail_reason`、`last_line`、`artifact_dir` 任一字段中查找子串，忽略大小写 |
| `offset`、`limit` | 十进制非负整数，从 0 起，默认分别为 0 和 12。`limit` 取 1–200。偏移越界返回空页 |
| `focus_lane`、`focus_id` | 成对提供非空值，按车道与任务 ID 联合定位。命中时返回目标所在整页，覆盖传入的偏移 |
| `rev` | 上一页的 `jobs_rev` 或首屏的 `revisions.jobs` |

重复参数、非法状态、无效分页或定位参数返回 400。返回 `{id, jobs_rev, content_rev, generated, total, offset, limit, has_more, items, focus_index, rev_mismatch}`。`total` 是筛选后条数。`items` 依次列出运行、失败、排队、其他未完成、完成任务，完成按 `end_ts` 降序，同序保留快照顺序。`focus_index` 是筛选排序后从 0 起的全局位置，未定位或未命中为 `null`，页内位置为 `focus_index - offset`。

提供的 `rev` 与当前任务版本不同时，仍返回最新页并标记 `rev_mismatch: true`。丢弃旧页，按最新版本从头加载或重新定位。未提供或相同时为 `false`。

#### 资源曲线

`/p/<id>/resources.json` 返回 `{id, resources_rev, content_rev, generated, history, history_step, util_hourly, cpu_hourly, hosts}`。`resources_rev` 等于 `revisions.resources`。曲线与完整视图同口径，缺省时 `history` 为 `[]`，两个小时序列为 `{}`，`history_step` 为 `null`。`hosts` 是只带 `id` 和可选 `label` 的数组。

弱 ETag 仅校验本项目资源分区和查看者权限范围。心跳、任务或公告变动时仍可返回 304。此时复用曲线，采集时间、总版本和主机信息以最新首屏为准。

## GPU 用量字段

- AMD 卡的 `backend="rocm"`，物理序号在 worker 中为 `i`，在项目探针中为 `index`。显存单位 MiB，`util=null` 表示利用率未知，进程 `mb=null` 表示只能确认 PID。旧卡表带 `info.gpus_stale=true`，仅供展示。进程不可核实时 `status.gpu_procs_ok=false`，暂停 GPU 和独占放行。
- `status.info.gpu_backend="rocm"` 可在首轮失败时标明后端。`gpu_error` 只传短码，分别为缺 CLI `cli_missing`、超时 `timeout`、无效输出 `invalid`、进程不可查 `process_unavailable`、身份未核实 `identity_unverified`、同机混插 `mixed_backend` 或不支持借用 `borrow_unsupported`。恢复后省略。能力 `rocm_gpu` 表示 AMD 采样满足调度要求，具体任务仍须通过准入。AMD 的 `keepalive` 不可用。

- `/overview.json` 的 `hosts[].status.info.gpus[]` 和 `/p/<id>/snapshot.json` 的 `hosts[].gpus[]` 共用 [逐卡归属字段](schema.md#工作台的全局快照与接口)。普通成员和池成员可读获准主机的归属、物理差额与暂停状态。总览中的他人任务保留匿名卡位，普通成员的项目快照只展示能核实属于本项目的 GPU 进程详情（`pid` 为 `null` 时页面显示「未核实归属进程」）。前端显存条统一消费 `unacct_kind` 区分外部占卡、仅整卡显存、进程不可见与查询失败。
- `labmon status`、`labmon worker status`、`labmon worker fit` 和 `labmon host list` 都按卡说明显存归属。驱动只报整卡用量时，独用按增量估算，拼卡提示无法拆分，查询失败时说明是否维持原暂停。主机清单通过可选的 `gpu_notes` 字符串列表返回这些说明，不含任务名或路径。
- worker 的 `status.json` 在首次推演后带 [`forecast_diag`](worker.md#推演缓存诊断)，同一请求各档沿用提交时的触发原因。异步精化时 `publish_ms` 只计当前帧装配与接纳，前序档和传输等待归入 `async_ms`。看板的主机状态白名单不下发该字段。
- worker 状态 `running[].cards` 表示当前分摊的卡数，`gpu_s` 是已累计卡秒。离卡或挂起后当前卡数为零，累计值保留。`shared_room.live_cards` 按运行行号给出推演用的即时卡数。
- worker 的 `running[].pool` 和 `usage.jsonl` 的 `pool` 记录开跑时的池 ID，池外为 `null`。`share.pool` 表示当前份额所属池，`share.run` 只列归属相符的在跑任务。主机换池不转移[历史份额](worker.md#准入)。
- `usage.jsonl` 的 `stop_reason` 记录本次运行的终止原因。`lease_stop` 表示续租前按声明停法发出请求并重排，`kill` 表示人工终止，`timeout` 表示硬超时，`oom` 由原字段 `oom` 细分显存和内存。正常退出、普通代码失败、作废、代收或证据不足时为 `null`，旧行缺键等同未知。未重排的单元沿用原无退出码口径，暂不标原因。
- `min` 是扣除挂起秒数 `sus` 后的实跑分钟数，保留一位小数。只有 `lease_stop` 可按实跑 `min` 提高[同变体截止下界](concepts/worker.md#c47)，受 `reset-hist --dur` 水印约束。中断行不计入成功估时或池 `max_job_min`，资源峰值和公平份额口径不变。独立主机仅收到授权项目的[裁剪历史](concepts/worker.md#c182)。
- `share.run` 保留前五项 `[项目, 当前卡数, 起点, 预计结束, c_spans]`，有积分时追加 `[gpu_s, 积分截止时刻, c_gpu_s]`。竞争卡秒缺测可为 `null`。新行再追加 `[fair_charge, fair_owner, pool, fair_epoch, 运行标识]`。兼容四、五、八项旧行。普通成员只收到本人项目的前八项。
- `status.share` 的 `use`、`cuse` 是当前比较范围的项目总量和竞争期用量，`local_use`、`local_cuse` 只含本池来源。互通时 `fair_scope` 含 `pools`、按池列出的 `hosts` 与 `epochs`、版本 `revision`。普通视图不返回原始范围、资格列表及运行身份。
- 完成记录 `usage.jsonl` 的 `cards` 是扣除挂起后每秒平均占卡数，保留三位小数。看板按 `gpu_s / 3600` 累计 `gpu_h`，旧记录沿用原卡数与时长。项目 `gpu_mine.card_s` 按任务在近 24 小时内的时长比例折算，利用率样本仍是整卡读数。详见[调度记账](scheduler.md#资源模型)。

## 普通用户看到的

- `/` 与 `/overview.json`：按白名单取（`users.view`），快照以后新加的字段默认不给普通用户。原样给 `generated`、`lan`、`event_kinds`；`projects`、`archived`、`regs` 按可见范围过滤；刚结束的临时实例记录 `ephemeral_ended`只留本人项目的（管理员按 `users.admin_projects`）；`sched`（`overview.sched_view` 在多算力池共存时聚合全部活跃池成员主机的全量 `use` 与竞争期 `cuse` 用量、占卡、排队与加权人员权重，不含池外/借用机，并经唯一入口 `fleet.fair_rank_state` + `worker.pure.fair_ranks` 按竞争期衰减卡·时 ÷ 人员权重计算同分并列顺位 `crank` 与参与竞争人数 `crank_n`，同时记录各项目 `gpu_active` 排除纯 CPU 排队误入 GPU 竞争者）仅留本人项目（含本人 `crank`）并附全站同口径活跃人数 `people_n`、竞争期总用量分母 `cuse_sum`、纯布尔竞争态 `contended`、参与竞争人数 `crank_n`、竞争期活跃人数 `cpeople_n` / 竞争期活跃总权重 `cpeople_w` 及脱敏标记 `redacted: true`（存在自定义全量人员权重时另附纯匿名 `people_w`，同查看者重复投影幂等保留原分母，跨查看者二次投影严格归零并剥离 `people_w` 防泄露上一人统计）；`colors` 只留自己的项目；`server` 只给 `role` 和一句通用的备用提示；
  - `overview.json` 的 `target_pause` 按规范池入口或主机 ID 索引有效配置，空对象表示无暂停。每项含 `scope`（`pool` 或 `host`）、`target`、`until`（Unix 秒或 null）、`reason`、`by`、`allow_projects`。各机 `status.overrides[]` 中 `kind="target_pause"` 表示已收到的规则。池外代领另带 `claim_only`（来源池 ID）。普通用户仅见可见目标，`by=null`，名单仅含本人项目，`allowed_for_me` 表示至少一个本人项目命中该条。判断具体项目须逐条核对。等待项 `held="pool_pause"`，`why` 提示范围与时刻。`GET /api/project/<id>/status` 的 `data.target_pause` 取已投影视图中与该项目主机相关的规则。
  - `hosts`（`users._clean_host`）：只保留可见主机。退池后仍可通过本人车道只读查看公共机，主机不再展示原池归属与标签。其他项目的明细按以下规则裁剪。`running`/`external` 中的非本人任务脱敏为资源占位（`other: true`、`person` 成员显示名或 `null`、`project: null`、`name: null`，经 `users._RunTimes` 解析真实预计结束 `t1`、纯数值进度 `prog_steps: [done, total]`（有限非负数值且 `total > 0`，绝不透出单位文案或日志文本）与进度百分比 `prog_pct`——无可用 ETA 时省略 `t1`、无有效进度时省略 `prog_pct`/`prog_steps` 且 `0` 为有效值，保留卡位、资源用量含纯数字 `use.vram_by`、记账（含显存让出时刻 `vrel`）、起跑时刻与独占/占位标记，剥离命令、路径、日志、链接、`ram_shrunk` 原提示明细、`ram_fit` 与 `vram_fit`）；`status.room` 由 `users._clean_room` / `room_hold_summary` 统一产出脱敏 `hold_summary`（如「为 4 卡独占任务排空留卡」+ 预计腾空时刻）并彻底剥离原始 `room.holds` 与 `room.gholds`，绝不经排空留卡泄漏他人任务名、项目名或路径；`waiting`（他人条目脱敏为占位并附 `person`，透传白名单 `nofit_reason` 与安全通用短文案，`ram_est` 统一映为短状态 `ram` / 「等待可用内存」并剥离 `tag`；本人条目遇他人屏障时保留 `pos.behind: [null, "他人任务"]` 并附安全兄弟字段 `pos.behind_person`、`pos.behind_gpu_n` 与 `pos.behind_until`）/`queues`（`dur` 仅保留当前在跑本人任务）/`todo`/`plan.lanes`（他人车道与 job 标 `other: true` 与 `person`，保留安全时间区间与卡位）/`voided`/`throttle.over`/`local.jobs`/`shared_lists`（算力池共享清单）/`overrides`（他人 `pause`/`focus`）仅留本人项目（本人条目的 `with_gpu`/`with_host`/`pos.behind`/`plan.lanes[].jobs[].after` 中的他人任务名同步脱敏）；前端零消费的后端内部字段 `status.reg_idle`/`status.dep_miss`/`status.shared_room`/`status.pool_holds`（均不在状态白名单 `users._STATUS_KEYS` 中）及 `status.room.ram_shrink_hi` / `status.room.ram_oom_until` 与顶层 `notice_groups` 在视图层彻底剔除（不改落盘快照）；`share`（含 `use`/`cuse`/`run`/`wait`）仅留本人项目并附匿名分母 `use_total`、`cuse_total` 与纯布尔 `contended`（管理员 `exclude_projs` 裁剪同步过滤 `cuse`/`wait` 及 `room.holds`/`gholds`/`hold_summary`）；`storage` 与 `work_disk` 仅留本人项目、公共目录与汇总数字；`log` 置空、`done` 仅留本人项目并截留最近 20 条、`status.disk.now` 置空、`watchdogs` 置空、`borrow` 裁剪他人项目与 `away`、`gpu_procs` 仅保留保活与本人任务进程（他人任务标 `other_job` 并按协作可见性附成员显示名 `person`，外部进程剥离进程名与 PID）；另附纯数字 `status.other_load` 供 `labmon status` 汇总他项负载；
  - 对直接授权或所属算力池内的共享主机，`hosts[]` 给出工作根 `data_root` 和有效挂载点 `shared`。[命名存储域](deploy.md#命名存储域)另给出主域 `storage_id`（配置中的 `storage`）和附加域 ID 列表 `read_storage`。旧配置没有域 ID。临时主机的 `storage` 仍是用量列表。仅因历史车道可见的共享主机不展示域和挂载路径。
  - `occ`（`users.clean_occ`）：`/overview.json` 与 `/p/<id>/events.json` 共用唯一脱敏入口，本人条目原样保留（`after` 中的他人前置任务脱敏），非本人条目仅保留时间区间（在跑取解析后 `t1`，无可用 ETA 时省略）、卡位与状态，附成员显示名 `person` 并将 `p`/`n`/`lane` 脱敏为 `null`/`"他人占用"`/`null`（`other: true`）且剥离 `after`；`/p/<id>/events.json` 在缓存前按当前查看者的可见主机筛选事件分组、顶层 `global_events`（仅放行 `glob` 且无主机且过 `visible` 的项目级指令）和占用，跨机事件涉及不可见主机时整条排除，普通用户的 `colors` 只含本人项目；
  - `disk`（`disk.person_storage` + `disk.member_totals`）：保留总盘概况、历史、提醒线、扫描进度与总盘告警（`low`、`soon`），并补充本人名下目录（`owners`，除匹配 `fleet_person` 外，在严格防撞名越权前提下兼顾匹配未被归属给他人、公共或管理员拆出默认公共目录的一级账号同名目录）、本人颜色、本人告警（`burst:<人>`、`over:<人>`）以及按严格白名单投影的唯一「公共」资源分组（仅放行 `public == True` 且归属 `PUBLIC` 的条目，只读且无提醒线；系统 `worker_home` 目录折叠为一级聚合体积并剥离 `top`，根目录散文件 `.` 剥离 `top`，`lite=True` 同步剥离公共分组 `units` 经 `/api/disk/detail.json` 按需拉取）；仅当查看者拥有同盘可用共享主机且存在人员数据时附带只读按人总额 `by_person: [{name, b}]`（按字节降序，不含任何他人目录明细）；`ours` 只留自己项目的目录与按项目的汇总（`ours.projects`），扫盘的主机可见时才给 `scanner`；严格屏蔽他人目录、未认领非公共目录、管理员拆出目录（`_is_split_public`）、他人告警、全组名单 `names`、归属表 `owners_set`、默认公共目录清单 `public_dirs` 与正在扫的路径 `now`；
  - `fleet`（`users._self_fleet`）：账号绑定了组内人员且名下持有服务器时，下发 `scope = "self"`、仅含本人持有的 `servers`（含每台 `manage` 接入状态）与 `mine`，`ops = None`、`holders = []`、`quota = None`；借出期间保留借用人名（`borrow.by`）及时间，屏蔽对方项目（`borrow.for`）、`away`、`reserve`、`using`、`lease_cut`，并脱敏借用方任务的进程命令行、路径与 PID；未绑人或名下无服务器时为 `null`；
  - `pool`（`pool.summary`）：账号属于至少一个共有型算力池时，按严格白名单下发所属池的聚合概况（在线主机/GPU、可调度空卡 `sched_free_gpus`、单机最大空卡 `max_free_gpus`、按卡数规格分布 `gpu_specs`、卡型显存汇总 `gpu_models: [{name, total_mb, count}]`、在线可调度卡最大单卡可用显存 `max_card_free_mb`（优先采用 worker 权威记账 `room.gpus` 加回可控保活显存后向下取整，排除独占/留卡/已占 MPS 卡，无法证实余量时为 `null`）、在跑非独占可拼卡张数 `shareable_cards` 与最高可拼单卡可用显存 `shareable_max_free_mb`（复用同一记账与可控保活回收口径，门槛 ≥ 4 GiB，无则 `0`/`null`）、满载时预计最早空出首卡时刻 `next_free_ts`（向上取整严格晚于当前时刻，无有效未来估计为 `null`）、全池推演清队参考时刻 `drain_ts` 与预备标记 `drain_prep`（汇总全池在线主机非 `prep` 车道与未截断共享清单推演含他人未认领队列，仅作拥挤度参考，无则 `null`/`false`）、近 24h 占卡率 `alloc_24h` 与去保活算力利用率 `util_24h`（百分比保留一位小数，各自仅平均在线未归还主机上覆盖 ≥1 小时的非 MPS 卡，`alloc_24h_cov`、`util_24h_cov` 取各自入选卡最短覆盖秒数，无合格卡时对应值为 `null`、覆盖为 0）、衰减半衰期 `hl_h`（无匹配本池 `share` 时为 `null`）、本池参与竞争排序人数 `crank_n`（经 `pick_share(..., strict_scope=True)` 与 `fleet.fair_rank_state` 严格限定本池口径）、运行排队与共享队列统计 `queue`（含非占位去重计数 `queued_total`）、匿名活跃成员权重总和 `active_w`、匿名总权重 `total_w` 与本池 GPU 竞争态 `contended`，主机摘要含只读聚合 `util`/`vram_used_mb`/`vram_total_mb`/`gpu_names`），**彻底剥离**具名账号清单 `members`、`shares` 与 `member_weights`，仅附本人单池统计 `my_stat: {gpus, running, queued, weight, deserved_all, deserved_active, puse?, crank?, crank_n?}`（仅从 `user_stats` 推导，绝不透传无主 `my_stat`）及经 `pool._member_stats` 逐次核对当前池成员名单投影的 `user_stats`（其中 `gpus` 与 `my_stat.gpus` 仅计本池在线主机、不含借用机，优先汇总 `status.running[].cards`，缺 `cards` 老快照过滤失效 UUID 后回退 `worker.pure.gpu_shares`，按显存与算力主瓶颈折算（独占或无外部占卡满载合计记 1 卡）并保留两位小数且不放大未满卡；本人行 `{self: true, user, name, gpus, running, queued, weight, deserved, active, puse?, crank?}` 无 `pk`/`admin`，同池其他已绑定实名成员行 `{other: true, name, gpus, running, queued, weight, deserved?, active, puse?, crank?}` 无 `user`/`pk`/`admin` 或他人项目明细。两种行均可附本池竞争账总量 `cuse_sum`、竞争者的 `used_pct` 与 `deserved_pct`、累计 `gpu_h`（卡·时）和 `cpu_h`（核·时）、近一天开始的任务平均等待秒数 `avg_wait_s`（无样本为 `null`）。累计和等待仅汇总当前池未归还主机，含在跑增量，按项目归属合并；未占用他人已含于实名行内，`idle_other_count` 仅作同口径计数不重复叠加；老快照缺 `user_stats` 时不下发）；他人排队经 `users._anon_waiting` 脱敏并附 `person` 与白名单 `nofit_reason`；管理员保留完整的 `user_stats`（含各人 `puse` 与 `crank`）、`shares`、`member_weights`、`active_w`、`total_w`、`contended` 与 `crank_n`；非池成员为 `null`；
    - 管理员按当前池 `pool.pools[].user_stats` 展开成员。退池后仍有运行、占卡或排队的成员保留到活动结束，权重为 0，不可调权。每行 `projects` 以项目 ID 为键，值为本池 `{running, queued}`。收录有效算力范围含本池或本池主机的项目，以及仍在本池运行或排队的项目。空闲项目两项均为 0，排队按本池完整清单去重。沿用调度视图的私有项目过滤，普通成员行不含此映射。
    - 用键匹配 `sched.projects[].id`，仅读取项目权重 `w`、优先 `focus`、暂停 `paused` 等操作状态。缺匹配时不提供操作。项目级 `/sched/weight`、`/sched/focus`、`/sched/unfocus`、`/sched/pause`、`/sched/resume` 影响所有主机。项目暂停期间，Colab 清单返回 `paused` 原因，未预约任务显示 `eta_state=blocked`，不估算开跑时间。等待重试的抢卡意图标记 `project_paused=true`。成员份额、用量与顺位直接取本池，禁止用全站调度行的 `pw` 或 `puse` 替代。
  - `notices`（给系统通知的提醒）、`wake`（给实验会话的消息）、`hostcheck`（看板服务所在机的体检）给空值。`/` 在线返回无用户数据的共享轻壳，数据统一经 `GET /api/me` 与 `GET /overview.json` 拉取，不发磁盘上带全量数据的 `index.html`。
- `/records.json`：可按 `host`、`project`、`who`、`q` 联合筛选，按时间倒序返回。查询丢弃空值后取首值。整数 `limit` 默认 200，超过 1000 截断，0 返回空列表。`before` 仅取严格早于该时间戳的记录。`since` 从指定时间戳起算，`days` 按当前整分钟回溯，允许小数且须满足 `0 < days ≤ 365`。两者都校验，优先用 `since`。负的 `limit`、负的 `since` 或非有限的 `before/since/days`（如 `NaN`、`inf`）返回 400 和 `{"error": …}`。`cat` 选分类，`to`、`ncat`、`nres` 筛选推送目标、类别与结果，`pending` 筛选待处理报告。这些筛选和分页不影响分类与视图计数。`pending`、`cats_only` 接受 `1/0` 或 `true/false`；仅查计数时仍校验分页参数和 `pending`，非法值返回 400。对普通用户，去掉平台操作、保活、借用、共享盘、账号、看板服务体检这几类，组内服务器的掉线与恢复，以及与组内某人有关（`who`）的（`users.visible`）；推送审计（含历史 `session_notify`）严格按 `to == 本人账号`（大小写不敏感）隔离。普通用户只见固定摘要「个人推送回执」和已有的 `kind, to, t, category, result, reason_code, reason_cat, channel, severity, count`。同批按最高严重度 `urgent > warn > info` 投递，`count` 为合并的去重条数，单条省略，历史缺失按 `warn` 和 1 读。拦截记 `result=suppressed`，`reason_code` 为 `no_push`、`cat_disabled`（附 `reason_cat`）、`info_muted` 或 `dnd`，其他原因可为空；在 `users._related` 中，凡带有非空项目归属（`project`、`schedule_project`、`projects`、`override` 的 `guest` 目标）的记录以及共有池事件（`kind = "pool"`），必须命中本人项目才放行，严禁仅凭共享主机放行他人的 `start`/`done`/`failed`/`kill`/`queue_edit`/`override` 等事件；无项目归属的纯主机事件（如 `host_down`/`host_up`/`container_new`/`gate`）按可见主机放行；两样都未标记的全局记录仅供管理员查看。管理员默认按关联资源过滤推送审计，指定项目或主机可查对应记录，`scope=all` 可查全部成员。只返回脱敏摘要与目标账号。
  - 缺省视图为 `key`，指定 `cat=report` 时为 `report`，其他非空分类为 `all`。`cats=0` 等非空值开启计数，`?cats` 和 `cats=` 不开启。未计数时列表的 `cats`、`views` 为 `null`。`cats_only=1` 只返回计数与视图，省略 `rows`、`more`。两种响应都只在起点大于 0 时附带 `since`。
  - 检测到 SSH 事件文件轮转、截短、重写或跳过超长、损坏行时，返回主机级 `kind=event_gap`（队列分类，`warn`），也可用 `view=alerts` 查询。按已有主机权限过滤，内容只说明缺口原因，不含原始行或路径。主机事件（`hostlog`，含 `event_gap`）与推送审计保留 30 天，看板常规事件与问题报告（`events`）保留一年，详见[工作台「记录」](workbench.md#记录log)。
- `/api/hosts`：返回 `host_kind`（`"public" | "personal" | "owner_shared"`）与脱敏 `shared_count`；仅对该机具管理权者（`users.can_manage_host`：个人主机仅机主本人、非个人主机仅管理员）返回 `users` 与 `ssh_key_fp`，非机主（含被共享管理员）一律脱敏；普通用户仅列获准使用与所属共有池的主机及所属池定义，且共享/借用主机的 `borrow` 按 `SELF_BORROW_KEYS` 裁剪（剔除 `for`/`away` 等他人明细）。
- 工作台只列自己的项目（含已归档的项目）和获准使用、所属共有池或自己的项目有车道的主机。登记视图只列自己的清单；调度卡仅列自己的项目（附匿名全站活跃人数 `people_n` 与竞争期活跃分母 `cpeople_n`/`cpeople_w` 计算本人竞争期份额，多人活跃/存在竞争时顶部紧凑露出「我的竞争期份额」，项目行仅多项目时展示本人内部分配，名下无调度项目时隐藏调度卡）；可见主机上的他人任务在时间线、任务表、资源分段条、GPU 卡格与项目页同机占用行中统一按成员稳定色与成员显示名呈现，在跑进度优先展示 `done/total` 明文与成员色进度条（缺 `prog_steps` 时回落 `prog_pct%`，无成员名时回退中性灰「他人占用 / 他人排队」），不暴露他人项目名、任务名、进度单位、命令与日志，也不提供项目链接或详情展开入口。

### 普通用户的对象权限

- 第一次推一个新项目时成为项目主人。已登记项目的读取、推送、等待、立即采集、项目级暂停与优先、配置、归档和恢复都要核对主人。没有有效主人账号的项目归管理员。管理员改主人后，下一次请求按新主人核对。
- 主机清单的自用主机项可写 `users = ["账号名"]`，按账号名授权。带主机的调度指令及 `worker status`、`fit`、`project init` 都要通过主机权限核对。只能开放经 SSH 访问的远端主机。本机执行型主机和回环 SSH 主机仅供管理员使用。同一台远端主机上的任务以共享的系统账号运行，只给可以相互信任的人开这台主机。获准的已归还主机可通过代办移除该账号自己项目的登记。在用共享盘主机 SSH 失联时，`POST /api/worker/rm` 与 `POST /reg/rm` 只尝试调用者有权使用的同盘在用主机。
- `POST /api/queue/new` 和 `POST /api/worker/add` 按项目主人可用范围与操作人权限的交集分盘。无可用池或指定无权池回 403。`host:"pool"` 要求只有一块盘，跨盘回 409。`host:"pool:<id>"` 选该池所在盘，包括 `pool:pool`。两种入口都覆盖该盘全部有权池。单池直接登记，多池自动联合。整池能力不齐或目录不合要求时拒绝提交。
- 新建成功看 `ok`，登记成功看 `rc=0`。两者均返回 `entry` 供后续管理。单池为 `pool:<id>`，`host` 沿用池伪主机标识，并返回 `auto_expand:true`。联合返回 `host=entry=domain` 及联合字段，省略 `auto_expand`。请求不得指定该标志。配置引用与旧清单管理仍由 `config.resolve_pool` 解析单池，见[算力池](fleet.md#算力池)。池成员同时获准只读查看所属池内主机（`status`/`fit` 与页面主机页），当池为 `exclusive = true`（缺省）时，`worker add <单台>`、`POST /reg/move` 与 `POST /project/compute` 勾选单台对所有人（含管理员）一律拦截并引导改用池入口。
- 显式联合用 `labmon queue new domain batch.txt --project P --pools auto --par 2`。`POST /api/queue/new` 示例为 `{"host":"domain","project":"P","jobs":"batch.txt","pools":["A","B"],"par":2}`。已有文件用 `labmon worker add domain <dir> batch.txt --project P --pools A,B`，对应 `POST /api/worker/add`，请求用 `args:[目录,清单]` 代替 `jobs`。登记成功即可操作清单，无需等待采集。只允许空闲转换。可选 `par` 与登记一起校验，显式环、`par=1` 顺序环、成组混合环或成组无法共同入窗时不登记。回执丢失后须按原操作和并发数重试。登记与撤销见[联合清单](worker.md#同盘联合清单)。
- 仅 `host:"domain"` 的新建和登记可传 `pools`，接受 `"auto"`、`"A,B"` 或字符串数组。显式选择须至少两个不同的同盘授权池。`auto` 在登记时确定上界，涉及多块盘需改传同盘子集。纯池成员可用。普通 `domain` 不变。后续 `add/ls/par/rm/retry/kill/log`、`worker rm` 和归档沿用已有登记。
- `GET /api/hosts?project=P` 的 `compute_scope`、`POST /project/compute` 的 `compute` 和总览 `projects[].compute` 共用选池字段。`pool_groups` 是按共享盘分组的有权池 ID 二维数组，保留单池盘与尚未就绪的池。`pool_auto` 取 `none`（无池）、`single`（自动单池）、`joint`（自动联合）、`choose`（跨盘须选）或 `upgrade`（同盘多池未全部就绪）。每组对应一个自动分配选项。`single/joint` 提交 `pool`，`choose` 选盘后用该组任一 `pool:<id>` 提交。多池组须全部就绪，禁止自动缩小范围。旧快照缺字段时刷新获取。
- 新建、登记与 `GET /api/queue/ls` 的清单、总览登记和项目车道共用 `joint`（登记标识）、`pools`（当前可见的允许池）、`joint_state`（`active/reduced/blocked`）和 `joint_hint`。`projects[].compute.joint_groups` 是按共享盘分组的候选池 ID 数组，分组内选至少两个，提交时再核对目录。任务的 `exec_pool` 和 `host` 表示可见的实际落点。`queue/ls` 中 `pending_start=true` 表示启动未决，仍计入 `running`，保留并发名额、本机资源和独占范围。人工确认旧进程已退出后才可点名提交 `queue/retry` 并传 `force=true`。`blocked_why` 是操作提示，`nofit_reason` 区分规格不足、离线、排空、未知和无可用池。
- 联合清单无可接单的池时，立即按当前授权裁剪 `pools`。待跑任务标记 `nofit_reason="no_consumer"`，车道 `no_consumer_confirmed=false` 时，`joint_hint` 和 `blocked_why` 提示正在核对，`wait --job` 仍为排队。下一份时间更新的全局快照仍无消费池，才置为 `true` 并报 `no_consumer:<登记标识>`。恢复即清除，重读、时刻缺失或倒退不升级。
- `labmon worker fit domain <dir> batch.txt --list --project P` 对应 `POST /api/worker/fit`，提交 `{"host":"domain","project":"P","args":["/shared/demo","batch.txt"],"list":true}`。按登记一次读清单，用已有快照核对待跑行。`rc/out/err` 外返回 `rows[]`，每项含 `name/gpu_n/vram/fit`。`fit` 以池 ID 为键，普通域用 `domain`，值为 `ok/nofit/vram/model/profile/offline/drain/unknown`。显存按物理容量和配额取小。联合任务的 `model` 表示不支持型号限制，`profile` 表示缺少显存画像，暂时核实不了报 `unknown`。联合预检先列规格匹配的池，按可承接主机卡数升序排列，同卡数按池 ID 排序。规格匹配不代表已有空卡。
- 普通同盘域入口 `domain`（[worker.md「共享队列」](worker.md#共享队列)）：`queue new|move|par|ls|add|rm|kill|retry`、`worker add|rm`、`reg/move` 的主机都可写 `domain`（`move` 的目标写 `domain:<清单>`），登记落在项目的域盘的 `hosts/domain/shared/`（`pool.domain_home`：已有域登记就是登记所在的那块盘，看、调已有清单与新建都只在这块盘上；还没有时按可用算力，要都在一块盘上。可用算力里已没有这块盘上的主机时新建被拒，定不了盘时回 409 或 `usage` 说明原因，[worker.md「共享队列」](worker.md#共享队列)）。鉴权按项目（`need_project` 与 `projects.check_compute_target`），不按主机；领它的主机由看板按项目可用算力写进各台的 `claim`。

## 主机维护

以下接口要求登录、内网入口、管理员身份与 `admin` 作用域。个人机还需本人是机主。POST 在主节点受理，锁内再次核对主机管理权。请求只接受表内字段，时间为 epoch 秒。

| 方法 | 路径 | 参数与结果 |
|---|---|---|
| GET | `/api/host/maint?id=a` | 管理详情，200 |
| POST | `/api/host/maint/start` | `id`，可选 `action`。从下一轮开始排空，窗口 5 小时 |
| POST | `/api/host/maint/schedule` | `id`、`at`、`until`，可选 `action`。开始时间在未来，最长一天 |
| POST | `/api/host/maint/cancel` | `id`。执行前撤销 |
| POST | `/api/host/maint/finish` | `id`。人工完成或已收到终态后申请核验 |
| POST | `/api/host/maint/reset` | `id`。已安全收尾后解除熔断，保留上次错误 |

`action` 默认为 `manual`。另有 `install_and_reboot` 和 `refresh_pause`，仅对开启本地执行器的绑定主机开放。POST 成功返回 202，后台按采集轮次推进。参数错误 400，未登录 401，权限不足 403，公网隐藏入口或无此主机 404，备用节点、交易冲突或状态不允许 409。

响应的 `maintenance` 与总览 `hosts[].maintenance` 共用下列字段。无计划且无宿主风险时可省略总览字段。PR2 负责页面入口。

```json
{"maintenance":{"state":"draining","window_start":1800000000,"window_end":1800018000,"deadline":1800000000,"running":2,"reboot_risk":false,"blocked":false,"reason":"等待排空"}}
```

- 状态依次为 `scheduled`、`draining`、看板宿主的 `watchdog_wait`、`executing`、按需 `rebooting`、`verifying`，核验和清理后回到 `idle`。异常状态有 `failed`、`blocked` 和 `foreign`。看板实例不匹配或本地阶段与排空、票据、回执冲突时进入 `foreign`，禁止自动撤锁和人工结束。出票前仍可取消。窗口和截止只在有计划时提供。
- 仅管理接口返回 `source`（`manual`、`pause_expiry`、`security_update`）、`action`、`phase`、`failures`、`deferred`、`pause_until`、`watchdog_ready_at`、`updated_at`、`completed_at`、`result`、`last_error` 和 `can_cancel/can_finish/can_reset`。结果为 `success/cancel/failed`。错误码包含 `expired`、`receipt_unknown`、`worker_offline`、`verification_timeout`、`pause_unverified` 和执行器错误。详情不返回票据、账号、路径和原始错误。
- 维护消息的 `wake` 同时限定 `host` 和 `projects`，无受影响项目时省略。推送范围见[系统通知与推送](workbench.md#系统通知与推送)。
- 成员只看授权主机的汇总。主机维护指令在普通视图中只保留来源标记 `target="maint"`、类型与时间。管理员体检字段新增 `win_sample_at`、`win_ok`、`boot_source`、`reboot_wu`、`reboot_cbs`、`reboot_pending`、`reboot_risk`。旧 `reboot` 仍是首次发现时间。两项明确为否时 `reboot_pending=false`，读取失败、缺项或样本超过两轮时为 `null`。

## 管理员工作台隔离与个人私有主机边界

### 读取范围与对象写权

GET 的 `scope` 只选数据范围。省略、未知值和普通成员传入的 `all` 都按 `default` 处理。令牌作用域、角色、内网入口、平台操作许可和主节点租约仍分别检查。写请求不解析此参数。

| 入口 | 默认 | 管理员 `?scope=all` |
|---|---|---|
| `/`、`/overview.json`、`/api/overview/occ.json`、`/api/hosts`、主机曲线 | 本人项目、无主项目、公共资源及已共享的使用视图 | 增加个人机、临时机、关联任务与占用。总览顶层 `scope` 为实际范围 |
| `/api/projects` | 本人项目，管理员另含无主项目，全景可见他人项目 | `data[]` 列出可见的登记项目，包括尚未采集的项目。每项含 `id,title,state,owner,alerts`。管理员全景另含 `readonly,can_manage,archived`，已归档项另有 `revision` |
| `/api/pool/<id>/{series,queue}.json`、`/api/pools/options` | 按归属、成员资格和入口限制 | 可查看其他团队池，管理候选接口仍限内网管理员 |
| `/api/colab/pools`、单池详情及 `host,ledger,series,queue,timeline` | 本人或已加入的池 | 可查看其他已登记池的运行、排队、历史与供给状态，未加入的池详情标记 `role="observer"`，不授予成员身份、邮箱管理或 Drive 授权 |
| `/records.json` | 隐藏其他项目和私人资源的事件 | 全部排障事件。单传 `host` 或 `project` 时仅扩展到指定对象，分类计数与行共用过滤条件 |

全景下 `projects[]`、`archived[]`、`hosts[]`、`pool.pools[]`、`colab_pools[]` 和对应列表项提供 `owner: string|null`、`can_manage: boolean`、`readonly: boolean`。后两者互为取反，只表示对象归属，不替代具体接口的令牌及入口要求。侧栏可单独请求全景项目索引，筛选 `readonly && !archived`。项目直达、指定项目的队列和日志读取自动按该项目排障，项目快照、时间线、任务分页和资源响应也提供上述三个字段。普通成员只能读取本人项目。匿名占用不含他人项目名、任务名、路径、命令和日志。

项目常规写入只认当前主人，无主项目由管理员负责。管理员对他人项目仅可 `POST /project/owner` 更改归属，或凭当前归档版本 `POST /project/delete` 永久清理。暂停、优先、权重、配置、登记、排队、终止、重跑、会话控制、归档与恢复均按常规写权处理。个人机和具名池的管理只认机主和池主，公共资产由管理员管理。公共机同步池权重时另核目标池管理权。临时机另核在用槽位与池归属。普通成员可在已获使用权的资源上处理本人任务。

凭据不进入观测响应。个人通知目标、私钥、口令、令牌和 OAuth 密钥不可借排障导出。新令牌仅在本人签发时交付一次。

`/overview.json` 中 `hosts[].health.deploy_grace=true` 仅表示[启动宽限](workbench.md)内暂缓展示 SSH 连接告警。此时 `health.state` 仍为 `suspect`，保留原始 `error`、`fails` 和 `since`，不沿用旧 worker 心跳。

- **管理员日常工作台防打扰边界（`/`、`/overview.json`、`/records.json`）**：按 `users.admin_projects(who)`（本人名下项目 + 历史无主项目）裁剪 `projects`、`archived`、`disk.ours`、`notices` 与 `wake`（且严禁写入 `access` 字段）；排除他人个人私有主机（`config.is_other_private_host`）与没有上述项目在用的临时主机，Colab 池另核成员资格；总览页时间线受阻提示条与任务卡受阻计数复用 `isSelfProject` 同守该边界（仅汇总本人及无主项目，单机详情与离线快照保持原范围）；`/` 在线返回无业务数据的共享轻壳，数据经 `/overview.json` 实时投影，不再回退读取磁盘上未过滤的静态 `index.html`。
- **管理员可见的资源占用明细**：在管理员可见的公共主机、算力池主机与临时主机上，`hosts`（`users._clean_host(..., admin=True)`）、`occ`（`users.clean_occ(..., keep_others=True)`，含 `/api/overview/occ.json` 与 `/p/<id>/events.json`）、`sched`（`users._clean_sched(..., keep_others=True)`）、`pool.pools[].queue.items`（`pool.summary`，池级去重排队明细）与 `regs` 保留各人各项目的真实在跑/排队/等待/推演/已完成/份额与待放清单明细；视图层补齐对应 `colors` 并仅向管理员下发轻量 `proj_meta`（`{pid: {"title", "person"}}`，普通用户快照绝不返回）。普通用户在 `hosts[].status.waiting` 与 `pool.pools[].queue.items` 中对非本人等待/排队任务经严格白名单 `users._anon_waiting` 脱敏为 `other: true` 匿名占位（仅保留排位/屏障、所需卡数与独占标记、安全通用短状态码/短文案、`since`、`start` 与可见主机落点，绝不泄露他人项目名、任务名、路径、原始 `why` 或不可见借用主机）。`/overview.json`、`/api/overview/occ.json`、`/api/pool/<id>/series.json` 与 `/p/<id>/events.json` 同步下发脱敏无碰撞 `person_colors`（`{人名: "#RRGGBB"}`，由 `config.resolve_person_colors` 基于与查看者无关的全组稳定基线池与 24 色感知高对比色板分配并自动避开手填项目色，活跃成员优先占据前 12 黄金主色、24 人以内全组严格 0 碰撞、超 24 人时优先复用休眠成员色，管理员与普通用户跨总览/算力池/Colab 池/项目页同人 100% 同色；未手填 `color` 的项目首项目默认继承所属人主色，其余项目自动避开全部人主色与已用项目色；输出键严格裁剪为当前响应合法可见的白名单人名，绝不泄露不可见成员或非白名单账号名）。所有视图缓存键（`_overview_cache_parts`、`_vis_cache_parts`）均严格包含 `(who.name, who.role)`，且所有投影路径绝不原地修改共享 `snap`，确保管理员与普通用户零缓存串味、零数据泄露。
- **完整保留管理员运维视图**：`fleet`（SCM 组内服务器全量）、`pool`（共有算力池管理、成员、权重、共享队列统计与池级去重排队明细 `queue.items`）、`disk`（共享盘全局，`#/disk`）、`hostcheck`、`server`、`avatars`、人员与账号管理（`GET /api/users`、`#/people`，含账号名下项目汇总与项目移交/删归档等后台操作）、问题报告与部署体检均完整保留。
- **组内使用记录与三套按人用量口径**：基于 `caps.host_caps(h)`（`tenancy == "public"` 且通过 `FEATURE_NEEDS["fleet_usage"]`），公共固定机（SSH / Agent / 外租公共机）随采集记入 `fleet/hours/<id>.jsonl` 与 `fleet/series/<id>.jsonl`，在 `fleet.holders`、`GET /fleet/person/<name>.json` 与 `GET /fleet/<id>.json`（仅管理员可见公共固定机曲线，普通用户经 `users.need_holder` 仍仅限本人持有的 SCM 服务器/自用主机）按实际在跑 GPU 任务的所属人员汇总；个人私有/个人共享机（`tenancy` 为 `personal` / `owner_shared`）与临时实例（`ephemeral`）在写入与读取两侧均严格排除出组内公开使用记录，仅本人可见。三套按人用量口径各自独立：组内使用记录（整机每小时采样，SCM 机 + 自用机 + 公共固定机）、SQLite 任务用量与公平份额（worker 放行任务卡·时与峰值，算力池只计池内成员主机）、Colab 个人用量（`my_colab` 按规格时长/卡·时/CU，仅本人可见）。
- **单格任务时长上限与防扩散**。池摘要和管理候选返回 `max_job_min`（分钟），项目可见目标在 `compute.pool_job_limits` 按池列出。未设置的池省略。保存时省略保留原值，新建默认不限，传 `null` 或整数 0 解除。负数、非整数、布尔值、超过安全整数范围或为个人池设置上限返回 400。启用、收紧或新增主机前须确认候选在线并支持 `joblimit1` 与 `jobguard1`，否则返回 409。保存回执给出上限与 `job_limit_status`，`pending` 表示待同步，`unchanged` 表示配置未变。池摘要用 `pending`、`active`、`error`、`upgrade` 区分待同步、已确认、策略异常和需升级。
- **时长等待、试跑与联锁改道**。真实管理员拥有且获授权的项目及占位任务豁免。普通任务缺依据返回 `job_time_unknown`，超限返回 `job_too_long`。限时池按归属人跨项目核对脚本。超时或维护重排只收紧未知试跑。一类时其他未知任务共用一个名额，两类或活跃超时时暂停。超时全部结束后，按近 48 小时次数冷却 6、12、24、48 小时封顶。长短池每次成功且等效满 2 分钟、不超限可抵一笔，详见[试跑恢复](concepts/pool.md)。试跑等待为 `job_canary_wait`，原因见 `why`。声明和标签只能收紧准入，合格成功实测按等效分钟，旧记录缺积分用实跑分钟。不限时池跳过这些限制。worker 在 `status.json.running[]` 实时上报 `pool_max_job_min`、`equiv_run_s`、`equiv_run_min`、`equiv_rate`（`[0.5, 1.0]`，可靠满载拼卡取 `1/k` 均值地板 `0.5`，其余按 `1.0`）与 `overrun_triggered`/`overrun_at`。等效实跑满 `max_job_min` 仍未结束时默认不强杀，立即在释放认领前写入 `kind="overrun"` 独立负样本（经 `hist_shared.json` 跨机转送，不污染成功估时/公平份额，不解锁 `after=`）并发出按启动身份去重的 `job_overrun` 提醒（`severity="info"`、`quiet=true`），后续同类标 `job_too_long`（`overrun=true`）由联合清单中其他合规池接手。推演保留自然 ETA 并补充 `overrun_at`/`overrun_risk`，不虚报强杀截断。用户显式 `timeout_min=` 仍按单调墙钟硬超时（`timeout_kind="task_wall"`）。联合任务只在所有允许目标都不合规时标全局阻塞。涉及限长池时，加行、移动、重试和扩池逐行检查，每行须有至少一台在线、策略就绪且同时满足硬件和时长的候选。写前在共享盘锁内核对实测时长，包含盘上退役主机的历史。拒绝时保留原行和标记。扩池预览的 `limits` 只列受限池，确认时逐行复核清单和策略。接口不返回豁免名单、准入样本或内部版本。
- **起步期自动移池（`jobmigrate1` / `pool_auto_migrate`）**。多池联合清单且全部获授权消费者上报 `jobmigrate1` 时，看板在 `grants[rid].migration_limits` 下发各池限长快照（`0` 表示不限）。任务须有本次运行内连续 3 段互不重叠（每段 300–600 等效秒、≥3 步）稳定 `PROGRESS k/N`（最快/最慢 ≤ 1.25），扣挂起后处于 `20–60` 等效分钟且进度 `< 25%`，以最快段保守外推 `projected_min ≥ 4 × limit_min`，且联合清单存在合规长时池候选（同型号 GPU、资源/排空/租期/时长达标；无合规池不触发）。先在 `<rid>.moves` 暂存预测。发送前若进度变化、观测超过 30 秒、目标或授权失效，撤回未执行记录，按自然退出码结算。调用 `SIGTERM` 前持久化停机意图，调用后发布零用量 `kind="overrun"` 证据。重启只撤回明确未发送的记录。信号可能已发时保留原池排除。重排意图按登记、项目、原授权代次、认领次数和任务行指纹核对，原池放宽仍排除，解除限时可接回。删除、剪行或正常终结在清单锁内清除意图，保留已发布的时长证据。停机后（10s 宽限后兜底 `SIGKILL`）旧日志改名为 `<name>.log.a<attempt>` 后重排回 `queued`（保留原入队排位，不写 `.failed`、不解锁 `after=`、不污染成功历史）。项目 `jobs[].migration`、概览 `queue.items[].migration`、`plan_view.QueueRows.pending[key].migration`、`queue ls` 与联合 `fit` 的 `rows[].migration` 返回 `{state, from_pool?, target_pool?, attempt, equiv_run_min, projected_min, intervals, step, total, limit_min}`（`state` 为 `stopping` / `queued`；池名按可见权限裁剪；`equiv_run_min` 为扣挂起后的等效分钟；`projected_min` 为预测总时长，不等同于已跑超限；`target_pool` 为触发时候选，最终执行池由联合调度决定）。首次触发按主机、项目与 `attempt_id` 去重的 `job_migrate` 事件（`evk_job_migrate`，`severity="info"`、`quiet=true`，不接手机推送）。
- **维护重排**。`/api/maintenance/kill` 的 `requeue=true` 仅对启动时和当前均受限的任务记一笔维护重排，实际发出终止信号后在 `kill` 信息事件中说明恢复条件，联合任务另排除原池。沿用同一移池日志和终结清理，`migration` 含 `maintenance=true`、`state`、`attempt` 和可见的 `from_pool`、`previous_pools`，不生成预测或超限事件。普通重试、单池或不限时任务不新增排除。
- **共有池公平份额**。管理视图返回 `share_group`，各视图返回 `share_pools`、`share_pool_count` 和 `share_state`。来源含本池，普通成员只见有权查看的池 ID，总数含不可见来源。状态依次为独立 `independent`、组内仅一池 `single`、互通 `active`、待同步 `pending`、需升级 `unsupported` 和缺快照 `unavailable`。后三种状态不发布排名。
- `user_stats[]` 和本人 `my_stat` 的 `local_puse` 为本池竞争卡·时，`puse` 为当前比较范围的竞争卡·时。`crank`、`used_pct` 和 `deserved_pct` 取同一批有目标池权限的有效竞争者，分别按用量除以目标权重升序、用量占比和权重占比计算。未开启优先且未显式设权的管理员行带 `fair_exempt: true`，`weight` 为 0，无公平用量和顺位。占卡、排队、等待与累计消耗始终只计本池。
- **共有池管理员优先**。管理员和普通成员都能在 `pool.pools[]` 读取布尔值 `admin_priority`。开启后，空卡优先放行管理员项目，在跑任务照常完成。该优先级只影响池内放行。可见的优先行在 `user_stats` 置顶，带 `admin_priority: true`，`weight`、`deserved`、`deserved_pct` 均为 0，无公平顺位。实际用量、占卡、运行和排队照常统计，普通成员仍看不到他人账号和项目明细。`shares`、`total_w`、`active_w` 和竞争顺位仅计公平分配者。`deserved` 和 `my_stat` 按扣除优先行占卡后的容量计算。
- **共享主机**在 `hosts[].shared_board` 返回本机负载、`weight_pool`、`weight_pool_label`、`custom_weights` 与 `user_stats`。同步权重不授予池权限。竞争期占比、顺位、占卡和排队按本机计算，`avg_wait_s` 取近一天在本机开始的任务，`gpu_h`、`cpu_h` 仅计本机累计。普通成员按当前授权查看与共有池相同的按人只读行，不含 `member_weights`、他人账号、项目和任务明细。撤权后仅有历史车道也看不到该表。
- **个人独立主机所有权与使用权正交解耦**：公共固定独立机一律要求 `owner` 留空（`config.is_public_standalone`）；凡填了 `owner` 的独立主机与 `member_auto` 均属个人主机（`config.is_personal_host`），经 `config.is_other_private_host(h, who)` 统一判定——未显式授权的普通成员不可见、不可用。管理员可全景只读，不能代写个人机。被机主显式列入 `users` 的普通成员仅具受目录围栏隔离的使用权与任务匿名脱敏视图，**零主机管理权**（`users.need_external_host` / `need_host_manage` 对 `hosts/external/*`、`worker start/stop/limit`、`override drain/undrain`、`host return/restore` 均 403；`worker clean` 限本人 `--project`；`worker status` 走脱敏 `_worker_status_text`；`queuectl.user_root_prefix_for` 在个人独立机按 `who != owner` 强围栏不豁免管理员且不受机主 `allow_outside_root` 豁免）；个人独立机统一开启 `LABMON_RESTRICT_PROJECTS=1` 并随 `sched.json` 下发全部授权账号项目集合 `allowed_projects`；`config.set_host_users(removing=False)` 一律跳过个人主机防误删他人共享（仅 `users.remove` 删号 `removing=True` 照常清理）。其掉线/恢复/租期提醒不进全局 `notices`，项目缺文件告警经 `per_user` 定向推给项目主人本人。
- 增加、搬动登记还要核对项目主人、目标主机及清单是否已登记在别的项目名下。移除登记要能在看板上查到这条登记属于自己的项目。刚登记的清单还未采集到时，等下一轮再试。增加、移除、搬动登记或归档时，远端 worker 也要核对登记归属。旧版 worker 会拒绝这些操作，请管理员更新。
- 个人主机由机主管理，公共主机和全局操作由管理员负责。

页面知道“我是谁”：总览与项目页轻壳均经 `web_boot.js` 并发拉取 `GET /api/me` 与首屏快照（`/overview.json` 或 `snapshot.json?lite=1`），页面上按它藏按钮（`common.js` 的 `canOps`、`canWrite`、`canWeight`、`canUseHost`）。

## 账号接口（JSON，都过防跨站检查）

页面 `ME`、`GET /api/me` 和 `POST /api/me/lang` 共用 `lang`、`resolved_lang` 两个语言字段；`GET /api/me` 另返回 `detected_lang`（`"zh-CN"`、`"en"` 或 `null`）。

- `lang` 是账号偏好，取 `auto`、`zh-CN` 或 `en`。旧账号没有这个字段时按 `auto` 读取。
- `resolved_lang` 是本次请求使用的语言，取 `zh-CN` 或 `en`。显式偏好优先。`auto` 按 `Accept-Language` 中的权重选择中文或英文，忽略零权重和无效项，同权按先后顺序。缺失或无匹配时用 `zh-CN`。例如请求头为 `en-US,zh;q=0.8` 时返回 `{"lang":"auto","resolved_lang":"en"}`。未登录时，`/login` 的 `D.resolved_lang` 也按请求头解析。
- 常见错误、命令行回话和系统公告依次采用有效的 `X-Labmon-Lang`、已认证账号显式偏好、`Accept-Language` 和 `zh-CN`。身份尚未确认时跳过账号偏好。专用头只接受 `en` 或 `zh-CN`，其他值忽略。它只影响本次展示，不改变权限、账号偏好、`ME` 或推送语言。
- 命令行在子命令前接受 `--lang en`、`--lang zh-CN` 或 `--lang auto`。省略或用 `auto` 时取 `LABMON_LANG`、`LC_ALL`、`LANG` 中首个非空值，`C`、`POSIX`、缺失或不支持的语言回退中文。每次请求和重试均发 `Accept-Language`，仅显式指定中英文时另发 `X-Labmon-Lang`。
- 英文错误只翻译顶层 `error` 的已知整句与模板，写操作 2xx 响应仅翻译顶层已知提示 `msg`（`ok_` 前缀或 `Notice`），未匹配的诊断与自由文本保留原文。状态码、`ver`、`extra` 和备用节点的 `{"standby":true,"error":"…"}` 形状不变。命令提示可翻译 `usage`、`out` 和 `err`，不改 `rc`、`data`、枚举或日志。
- 维护和暂停公告按请求生成标题与正文，标识、受众和有效期不变。总览与项目快照缓存区分语言，响应内容变化时 ETag 随之变化。手工公告与报告原文保留。后台通知按接收人最终推送语言（显式偏好优先，`auto` 取最近同步的 `detected_lang`、未同步时兜底中文）分组，范围见[工作台](workbench.md)。
- 登录或激活被锁定时回 `429`。设置码过期时，`400` 响应带 `setup_expired: true`。

| 请求 | 回 |
|---|---|
| `POST /api/login {"name", "password"}` | 种会话 Cookie，`{"name", "msg"}`；若口令未过但精确匹配该账号真实未过期设置码（锁内复核未锁定且 `setup` 未变更），回 `409 {"error", "need_setup": true}`（已过期回 `400 {"error", "setup_expired": true}`），不计错、不消耗码、不回传原文 |
| `POST /api/setup {"name", "code", "password"}` | 用设置码设口令并登录，同上 |
| `POST /api/logout` | 删掉这个会话、清 Cookie |
| `GET /api/me` | 当前身份、语言、入口、权限、池、SSH 主机和服务版本见 [MeResp](../labmon/types/api.generated.d.ts)。`pool_info[].user_root` 为本人默认前缀，未配置时为 `null`。`ephemeral_urls` 未配置时为 `[]`。普通用户另有 `own`、`hosts`，管理员另有 `fleet_person_error`。仅浏览器会话返回 `sessions`、`tokens`、`token_scopes`、`scope_info` 和脱敏的 `push`。响应为 `no-store`。默认允许备用节点读取，`?primary=1` 在备用节点返回 409。 |
| `POST /api/me/lang {"lang"?, "detected_lang"?}` | 保存本人偏好 `lang`（`auto`、`zh-CN`、`en`）、前端同步的浏览器实际语言 `detected_lang`（仅接受 `"zh-CN"`/`"en"`），或两者同传；返回保存后的 `{"lang", "resolved_lang"}`。传 `{"lang":"auto"}` 恢复跟随浏览器（可同传 `detected_lang`）。空对象、多余字段或非法值回 400，未登录回 401，令牌回 403，备用节点回 409。 |
| `POST /api/password {"old", "new"}` | 改口令：别的浏览器都要重新登录，这个不用；令牌不受影响 |
| `POST /api/account/avatar {"data"}` | 上传或更新本人自定义头像（仅浏览器会话且过 `lease.need`）：`data` 为 Base64（可带 `data:...;base64,` 前缀，服务端忽略客户端 MIME）；纯标准库校验体积 ≤ `128 KiB`、魔数仅放行静态 PNG / JPEG / WebP、解析真实帧头强制 `1 <= w, h <= 512`（严拒 SVG/HTML/GIF/动图/截断图）；原子落盘到状态目录 `avatars/<sha256>.<ext>`（权限 `600`），返回 `{"avatar_v", "ext", "width", "height", "msg"}` |
| `DELETE /api/account/avatar {}` | 清除本人自定义头像并恢复默认文字缩写（仅浏览器会话且过 `lease.need`）：同步删除磁盘文件并清空 `avatar_v`/`avatar_ext` |
| `GET /api/avatar/<name>` | 按账号名大小写不敏感读取自定义头像（必须已登录；`/overview.json` 的 `avatars` 显式区分 `users` 与 `people` 映射以消除账号名与人员名同名歧义，对所有已登录用户共享全站已设头像映射）：所有已登录用户均可读取任意已设头像账号的头像，未登录 `401`，不存在或未设头像统一 `404`；成功返回服务端识别真实 `Content-Type` 与 `X-Content-Type-Options: nosniff`、`Content-Security-Policy: default-src 'none'; sandbox`、`Cache-Control: private, max-age=86400`、`ETag`（支持 `304`） |
| `POST /api/tokens/add {"name", "scopes": [...], "never_expire"?: bool}` | `{"token"（原文，只这一次）, "id", "name", "scopes", "until", "msg", "commit"}`；`never_expire` 缺省 `false`（非布尔回 `400`），仅管理员且经内网入口（`lan=true`）请求含 `admin` 作用域时允许设为 `true`（返回 `until: null` 并记审计），经公网入口请求 `admin` 的 `never_expire: true` 一律回 `403` |
| `POST /api/revoke {"id"}` | 吊销自己的一个会话或令牌（`id` 是列表里给的前 12 位） |
| `GET /api/users` | 各账号：角色、口令设了没有、设置码到何时、锁到何时、最后用、会话与令牌（只有 id 与摘要）、项目、能用的主机、所属共有算力池 `pools`、推送是否已配置、组内人员对应 `fleet_person`（只认账号库的绑定，没关联的为 null）与对应错误 `fleet_person_error`（两个账号绑了同一人、名字不合法），以及名册与已匹配的当前人员 `people`、可开通账号的人员 `person_choices`。清单读取失败时返回 `people_error`，已有明确关联仍可管理 |
| `POST /api/users/add {"name", "admin", "person"}` | 必须给出已登记、尚未绑定的人员 `person`，成功时返回一次性设置码 `code` 和提示 `msg`。重名、重复绑定或账号名仍有历史引用时返回 409。去掉首尾空白、不分大小写，检查主机的归属、授权和权重，共有池的成员和权重，项目归属（含已归档）、[存储域成员目录](deploy.md#成员目录绑定)（含已移除的域），以及 Colab 池的池主、成员和待处理邀请。仅有全员授权 `*` 不阻止建号。`error` 列出命中的资源，清理后可重试 |
| `POST /api/users/role {"name", "admin"}` | 设为或撤销管理员 |
| `POST /api/users/reset {"name"}` | `{"code", "msg"}`：原口令与这人的会话、令牌立即失效 |
| `POST /api/users/revoke {"name", "id"?}` | 吊销这人的一个会话或令牌；不给 `id` 是全部 |
| `POST /api/users/remove {"name"}` | 删账号，同时撤销会话、令牌、人员绑定、推送与项目归属，移除个人主机及主机和池中的显式授权、权重。保留存储域目录绑定，同名重建将返回 409 并列出域、主目录和别名，须先解绑或迁移。历史报告、推送回执和已用额度仍按账号名关联。清理个人主机失败或无法定位待改的配置时返回错误，保留账号供重试。已完成的清理不会自动回滚 |
| `POST /api/users/hosts {"name", "hosts": [...]}` | 更新这名普通用户可用的主机。人员页传 `keep_standalone: true`，保留独立机当前授权 |
| `GET /api/pools/options` | 共有型算力池管理候选数据（仅内网管理员、`admin=True, lan=True`，不随公网平台许可开放）：最新池定义（含 `share_group`、`share_pools`、`admin_priority`、`user_root_prefix`、`member_weights` 与没跑完的清单条数 `lists`：共享队列里的加还没迁的整条清单，`pool.pool_activity`）、`[[hosts]]` 候选主机（含 `worker_home`、预填模板用的 `shared_root`、`gpus`、已属池、不可入池原因及是否源自组内服务器/可否撤回常驻 `from_fleet`/`can_demote`/`demote_why`）、尚未接入 `[[hosts]]` 的 `[[fleet.servers]]` 组内服务器只读摘要（`fleet_servers`，含持有人、平台池、状态、原因与可否登记常驻 `can_promote`，零 SSH）与已开通普通账号 `users` 及管理员列表 `admins`；绝不向普通用户下发 |
| `GET /api/pools/expand/preview` | 内网管理员只读[预览存量单池扩池](#存量单池扩池)，按原池管理权过滤。 |
| `POST /api/pools/expand/apply` | 按预览逐份确认，可选软排空。 |
| `POST /api/pools/expand/cancel` | 撤销尚未完成的软排空。 |
| `POST /api/pools/save {"id", "label"?, "hosts": [...], "members": [...], "share_group"?: str\|null, "admin_priority"?: bool, "max_job_min"?: int\|null, "member_weights"?: {user: weight}\|null, "exclusive": bool, "auto_renew"?: bool\|null, "user_root_prefix"?: str\|null, "create": bool}` | 新建或编辑 `hosts.toml` 的 `[pools.<id>]`（仅内网管理员、`admin=True, lan=True`，过服务租约 `lease.need`，备用机回 409）；复用 `config.pools` 强校验（含 `user_root_prefix` 绝对路径校验、`member_weights` 范围 `0 < w <= 1000` 校验，普通成员省略默认权重，共有池管理员保留显式 1、可选池级优雅自动续租 `auto_renew` 覆盖项 `true`/`false`/`null`（跟随全局 `[fleet].pool_auto_renew`），以及同 `worker_home` 提示）、核对成员账号存在并拦截仍有未完成清单时的跨 `worker_home` 切域；池只用共享队列，没有调度方式开关（`config.pools` 按 `POOL_KEYS` 严格校验，不再接受旧 `shared` 字段）；不支持入池的主机（独立/出站 Agent/借用机等）统一由 `caps.supports(..., "pool_join")` 返回自然中文拒绝原因（[workbench.md「主机能力对照表」](workbench.md#主机详情抽屉这台能做什么与主机能力对照表690-u4)），成功后若有实际变动则按权限隔离经 `records.tell(project, "pool", …)` 通知该池成员与管理员名下未归档项目（绝不向非成员普通用户项目泄露），唤醒全局采集并记 `config` 事件，回 `{"pool", "changed", "msg", "share_state"}`。互通组省略保持，空串或 `null` 退出，按[同盘约束](fleet.md)校验。保存后返回待同步，由采集批量下发。`admin_priority` 仅共有池可开启，新建默认关闭，编辑省略保持原值。开启时清除管理员旧权重并忽略同次提交的管理员权重。关闭后不恢复旧权重。移出成员导致自定义权重失效时，回执与配置记录列出已清理权重的账号 |
| `POST /api/pools/weight {"id", "user", "weight"}` | 仅内网主节点、有本池管理权的管理员可调。三个字段必填，`id` 为池 ID，`user` 为有效成员账号，`weight` 取 (0, 1000]，保留三位小数后须大于零。普通成员的 1 恢复默认，共有池管理员的 1 显式参与，`null` 移除权重。开启 `admin_priority` 后，对管理员设置或重置权重均回 400，普通成员照常调整。仅更新本池该成员，返回 `{id, user, weight, member_weights, changed, msg}`。账号转小写，`weight` 为生效值，`member_weights` 为本池有效显式项。互通组改动回 `share_state: pending` 并批量同步。其余池立即同步本池在用主机，部分失败仍回 200，`msg` 提示待同步台数。池不存在、成员无使用权或参数错误回 400，非管理员、无管理权或内网断开回 403，公网入口回 404，备用节点回 409 |
| `POST /api/pools/remove {"id", "force"?: bool}` | 删除 `hosts.toml` 的 `[pools.<id>]`（仅内网管理员、`admin=True, lan=True`，备用机回 409）；共享队列里仍有没跑完的清单时默认拒绝（409），`force=true` 可移除段落而不中断在跑任务（残留的在跑任务与清单仍可经 `pool:<id>` 入口在严格核验项目归属与 `shared == <id>` 后执行 `labmon queue kill / ls / log / rm / move --from`、`pause / resume --host pool:<id>` 与 `worker rm` 收尾，禁止新投/迁入），成功后经 `records.tell(project, "pool", …)` 仅通知原池成员或管理员名下未归档项目，唤醒全局采集并记 `config` 事件，回 `{"msg"}` |
| `POST /api/fleet/promote {"id", "confirmed": true}` | 将 `[[fleet.servers]]` 中未借用、尚未登记为常驻 `[[hosts]]` 的组内服务器一键登记为常驻主机（仅内网管理员、`admin=True, lan=True`，过服务租约 `lease.need` 与 `HOSTS_LOCK`，备用机回 409）；显式要求 `confirmed=true`（已与持有人说好），自动继承模板/`[fleet]`/`[[fleet.servers]]` 的 SSH、端口、显示名、`worker_home`、`ka_bin` 等字段与 `worker = "auto"`、`share = "pool"`，经 `config.add_host(..., allow_fleet_id=True)` 原子写入并记 `config` 审计事件、唤醒采集，回 `{"id", "msg", "host"}` |
| `POST /api/fleet/demote {"id"}` | 撤回源自 `[[fleet.servers]]` 的常驻 `[[hosts]]` 登记（仅内网管理员、`admin=True, lan=True`，过服务租约 `lease.need` 与 `HOSTS_LOCK`，备用机回 409）；要求目标同时属于 `[[fleet.servers]]` 与 `[[hosts]]`、已不在任何共有算力池且无活跃在跑/排队任务或未完成登记队列，经 `config.remove_host` 原子移除并记 `config` 审计事件、唤醒采集，回 `{"id", "msg"}` |
| `POST /project/owner {"project", "owner"}` | 换项目主人；`owner` 为空时归管理员 |
| `POST /api/push {"push"?, "bark" 或 "ntfy"?, "mute"?, "escalate_push"?, "include_info"?, "dnd_enabled"?, "dnd_start"?, "dnd_end"?, "keep_credentials"?, "clear_secret"?}` | 保存个人推送配置，回 `{msg, push}`；空表单或 `push` 为空时移除；省略 `push` 可单独修改偏好，换通道也保留未传偏好。`GET /api/me` 与保存响应的 `push` 均含布尔值 `include_info`（接收例行回执）、`dnd_enabled`（启用免打扰），默认均为 `false`，以及 `dnd_start`、`dnd_end`（默认 `23:00`、`08:00`）和只读布尔值 `dnd_active`。每日按北京时间取左闭右开区间，支持跨午夜，起止须为不同的 `HH:MM`（00:00–23:59）。免打扰拦截普通通知。`urgent` 穿透免打扰，仍受类别开关限制。试推始终放行。类别开关 `mute`（`project_alert`/`host_lease`，管理员另含 `fleet_ops`/`service`；[worker 与资源异常](workbench.md#系统通知与推送)按机主或管理员归入 `host_lease` 或 `fleet_ops`，共享盘采集失败归 `fleet_ops`，后台采集与维护异常归 `service`）。Bark 填 `key`（自动经 `push.normalize_bark_key` 提取设备 key）、可选 `server`/`encrypt_key`；ntfy 填 `topic`、可选 `server`/`token`。`keep_credentials: true` 保留原密钥与自建 `server`，`clear_secret: true` 仅清 `encrypt_key`/`token`，全程不回传密钥原文；`server` 限于官方地址或宿主机管理员 `notify.d/<管理员>.toml` 已配同渠道地址（页面交互与类别说明见 [workbench.md「系统通知与推送」](workbench.md#系统通知与推送)） |
| `GET /api/notify/prefs`、`POST /api/notify/prefs` | 回 `{ok, escalate_push, include_info, dnd_enabled, dnd_start, dnd_end, dnd_active}`。POST 只传要改的偏好，`dnd_active` 只读。未配通道也可保存。人工介入提醒 `escalate_push` 和常规回执 `include_info` 默认关闭。恢复和自动重试按 `info` 逐条过滤。正常完工、项目净增与调优建议即使开启回执也不推手机 |
| `POST /api/push/test {}` | 用自己的推送配置试发一条（不受类别和免打扰限制），回 `{msg}` |

## 运维代操作

仅限内网主看板、管理员账号和实际 `admin` 作用域。公网返回 404，权限不足返回 403，备用看板返回 409，沿用客户端最低版本检查。先读 `GET /api/me?primary=1`，仅在 `entry=lan` 且 `maintenance_retry=true` 时展示独立入口。项目权限和普通队列接口保持原样，普通接口拒绝代操作字段。

限有明确原主人的他人活跃项目，每次只操作登记清单中的一个任务。目标、实际认领来源和代办机都要符合实验室公共资源要求。支持公共受管主机、公共池、公共同盘域及其联合清单。公共独立机须能复核租约、登记和原主人目录。排除个人机及其共享、组员自动接入、私人池、借用、出站 Agent、临时机和 Colab。禁止批量、强制重跑、换主及其他写操作。

四条接口均返回 `Cache-Control: private, no-store`，不接受查询参数。POST 只收最多 8 KiB 的 JSON 对象，拒绝重复键和额外字段。

| 接口 | 请求与回执 |
|---|---|
| `POST /api/maintenance/preview` | 必填字符串 `action, project, host, root, jobs, job`。失败任务用 `retry`，在跑任务用 `kill`。仅 `kill` 可传布尔 `requeue`，默认 `false`。使用登记入口、规范目录、清单相对路径和一个任务名。成功返回 `ok, eligible, preview_id, expires_in, actor, owner, action, project, host, root, queue, job, status, effect, joint_state, active_pools, joint_hint`。其中 `queue` 对应 `jobs`，重跑返回 `status=failed`，终止返回 `status=running` 和下述实例字段。 |
| `POST /api/maintenance/retry` | 只传 `preview_id, operation_id, confirmed=true, reason`。客户端为每次确认生成唯一编号，使用 8–96 个英文字母、数字、下划线或短横线。原因去首尾空白后 4–200 字，禁止控制字符、换行和凭据。返回操作回执。 |
| `POST /api/maintenance/kill` | 与重跑提交相同的四个字段，必须使用终止预览。提交时不可改动重排选择。 |
| `GET /api/maintenance/operations/<id>` | 用操作编号只读查回执，找到返回 200，未找到返回 404。查不到也须先核对任务和输出。 |

预览仅在原管理员会话和主节点有效，保留 120 秒，最多 256 条。普通清单的 `joint_state=null`、`active_pools=[]`。联合清单显示 `active` 或 `reduced` 及实际生效池。后者必须展示「当前仅在剩余有效池运行」。剩余池必须非空且全是合格公共池。撤权中、换主中、账号代次不符、授权失效、路径有歧义或登记版本变化均停止操作。

终止预览绑定 `actual_host, pid, t0, root, queue, attempt, joint, generation` 和 `requeue`。只允许仍获授权的实际运行宿主，不含退池、孤儿池及收尾例外。拒绝成组、保活、非清单、启动未决和正在停止的任务。确认时在远端锁内复核登记、授权、运行状态与认领。默认请求终止，正常收尾记人工失败。选择重排时请求终止后重新排队。两种处置都由 worker 执行。

回执含 `operation_id, t, actor, owner, project, host, action, queue, job, reason, before, after, result, ok, maybe, notification, wake`。重跑成功另含 `retried, retry_seq, state_id`。保留并展示可选的 `error, audit_warning, state_warning`。重跑从 `failed` 开始，成功为 `queued`。终止从 `running` 开始，回执另含 `actual_host, requeue`。成功为 `kill_requested`，只确认请求写入或已存在（`dedup=true`），进程退出及重排结果须另查。拒绝为 `unchanged`，结果不明为 `unknown`。同一实例已有不同操作人或处置的请求时返回 409 `kill_pending`，保留原请求。同号同请求返回已有结果，跨动作复用编号、参数冲突或预览失效返回 409，`error_code` 分别为 `operation_conflict` 和 `stale_preview`。意图无法写入返回 503（`audit_unavailable`），不下发。成功为 `succeeded`。明确拒绝为 `rejected`，不推送、不唤醒。遇 `in_progress`、`unknown`（502，`maybe=true`）、断连或回执不完整，只按原编号查单，禁止自动重发。

已受理（`info`）或结果不明（`warn`）时，仅向原主人投递项目告警并唤醒该项目。重复命中待处理请求不再通知。个人推送遵守例行回执和勿扰设置。投递状态为 `pending/sent/failed/skipped`，个人推送还可能为 `suppressed`。项目时间线 `global_events[]` 和操作记录中的 `kind=project_maintenance` 带 `t, msg, actor, owner, project, operation_id, action, queue, job, reason, result, before, after`。终止事件另含 `actual_host, requeue`，成功时标明 `dedup`。普通成员须仍为原主人且账号代次一致。同池成员、接手人及重建的同名账号不可见。

```bash
labmon queue retry <入口> <清单> --project <项目> --root <目录> --job <任务> --as-maintainer --admin-reason "故障已排除"
labmon queue kill <入口> <任务> --project <项目> --root <目录> --jobs <清单> --as-maintainer --admin-reason "主机即将维护" [--requeue]
labmon maintenance status <操作编号> --json
```

代终止仅提供 CLI 和 API，禁止 `--release`。交互时先核对预览再确认。非交互时须显式加 `--confirm-maintenance`。命令锁定同一内网主看板，普通请求遇 403 不会改用管理员令牌。

## 存量单池扩池

三个接口均限内网主节点管理员，沿用原池管理权。目标范围取项目主人有权使用、在项目算力范围内的同盘池。先升级共享盘登记程序与池内 worker。主节点采集时只自动处理 `auto_expand:true` 的清单。其余历史单池登记均可预览并逐份确认。

- `GET /api/pools/expand/preview` 返回 `{items, limit: 20}`。每项含项目 `project`、原池 `pool`、目录 `root`、清单 `jobs`、含原池的目标数组 `target_pools`（池均用裸 ID）、自动扩池标志 `auto_expand`、不透明版本 `revision`、状态 `status` 和中文说明 `reason`。无法执行的项可能没有可用版本或目标。
- `ready` 可立即扩池。`running` 可选软排空。`blocked` 等待未决启动、冻结、核验或结算等问题消除。`skipped` 见具体原因。`draining` 已停补位，可取消。`pending` 等待共享盘确认。
- `POST /api/pools/expand/apply` 接收 `{"items":[...],"drain_running":false}`。每批选 1 至 20 份，不能重复。原样回传所选项，必填 `project,pool,root,jobs,target_pools,revision`。服务端重查原登记代次、主人、权限、目录、规格和认领。变更后重新预览。`drain_running` 可省略，默认保留在跑清单，设为 `true` 才停止其补位。批准只对本次所选登记有效。
- `POST /api/pools/expand/cancel` 接收 `{"items":[...]}`，原样回传要取消的排空项。只解除该次排空设置的暂停。转换完成后不能用取消退回单池。
- 两个写接口按请求顺序返回 `{items}`。逐项检查 `status`。`expanded` 表示扩池成功或已经完成，`cancelled` 表示已取消，其余状态同预览。`pending` 时等待下一轮采集。请求格式错误回 400，无权回 403，备用节点回 409。完成后刷新预览，已转换项从单池列表消失。

命令行用 `labmon pool expand --preview`。将所选项组成 JSON 数组或 `{"items":[...]}`，从标准输入传给 `labmon pool expand --apply [--drain-running]` 或 `labmon pool expand --cancel`。输出与接口一致。

## 客户端分发

客户端与看板服务共用一个 `labmon` 分发包和命令入口，均需 Python ≥ 3.11。客户端只用标准库，可离线安装 wheel。帮助、版本查询、状态、普通队列和项目同步命令不会加载看板服务。选中 `serve` 或本机运维命令后才加载相应实现。主机列表有可见 Colab 池时，摘要沿用看板的池策略。远端 worker 独立下发，需 Python ≥ 3.8。

- **GitHub 一键安装（主推）**：公开仓库根目录提供轻量跨平台引导脚本 `install.sh`（macOS / Linux / WSL2，支持 `curl -fsSL https://raw.githubusercontent.com/SmallSpider0/labmon-open/main/install.sh | bash -s -- --url <看板地址> [--public-url <地址>] [--ca-file <路径>]`，自动探测 `python3.14`–`3.11`，预检 `venv`/`ensurepip` 缺失时打印清晰中文安装指引，`$PATH` 未含 `~/.local/bin` 时按 `$SHELL` 打印可复制写入 rc 命令与 `~/.local/bin/labmon login` 兜底）与 `install.ps1`（Windows PowerShell，保留 UTF-8 BOM，优先通用 `py -3` 探测覆盖 Python 3.14+，远程支持 `& ([scriptblock]::Create((irm https://raw.githubusercontent.com/SmallSpider0/labmon-open/main/install.ps1).TrimStart([char]0xFEFF))) -Url <看板地址> [-PublicUrl <地址>] [-CaFile <路径>]`，本地下载后支持 `powershell -ExecutionPolicy Bypass -File .\install.ps1 ...`）；自动建立独立虚拟环境从 GitHub 安装 `labmon`（Windows 优先安装原生 `bin/labmon.exe` 绕开 `cmd.exe` 对 `|`/`&`/`%` 的二次转义，失败才回退 `labmon.cmd`）、按与 `client.conf_file()` 一致的路径安全增量更新 `client.toml`（不覆盖已有证书/私钥及其他入口）、同步 `lab-experiments` skill 并运行 `labmon --version` 自检，最后提示用户手动运行 `labmon login`。公网入口零证书直连；内网自签 HTTPS 入口在「我的 → 账号与安装」前置展示 `GET /api/client/ca.crt` 下载按钮并直接拼出带 `--ca-file` / `-CaFile` 的安装命令。
- `GET /api/client/ca.crt`（`read` 权限，未登录 401，免租约只读分发）：仅当看板配置了 `[server].ca_cert` 时，经 `dist.ca_cert` 校验为合法纯 PEM 公钥证书后返回（`application/x-pem-file`，文件名 `labmon-ca.crt`，约 1 KiB，绝不含私钥）；未配置时返回 404，配置了私钥或非法文件返回 503。`GET /api/me` 同步返回无敏感信息的布尔字段 `has_ca` 与双入口根地址 `board_urls`（`{lan, public, public_exact}`，由唯一 `serve.board_urls` 生成，优先取 `[server].public_url`，未配置时回退 `https://{public_hosts[0]}`）。
- `GET /api/client/install.sh?base=<看板根地址>` 下载离线大脚本 `labmon-install.sh`（作为无 GitHub / 离线环境备用，在「我的 → 账号与安装」中默认折叠）。页面传自己的根地址（含公网路径前缀）；服务端检查协议和当前入口的 Host 白名单。脚本内有 wheel 和入口配置：当 `[server]` 同时配置了 `lan_hosts` 与 `public_url`（或 `public_hosts`）时，无论从内网还是公网下载，生成的 `client.toml` 自动把**内网入口排前、完整公网入口排后**写入两条 `[[servers]]`（按规范化 URL 去重，仅配单入口时保持原单入口行为）；只要生成的配置含内网 HTTPS 入口且 `[server].ca_cert` 已配，即随包附带内网 CA 公钥证书并仅绑定到内网 `[[servers]]`（公网项不钉内网自签 CA）；未附时脚本说明私有 CA 的手动配置方式；装好后连内网入口证书校验没过时，命令行（各命令、`labmon login`、`labmon update`）在“连不上”那句后面同样说向谁要哪张 CA、写到 `client.toml` 的哪里（`client.ca_hint`）。脚本绝不包含任何口令、设置码或令牌原文。
- Windows 安装或更新时，系统临时目录不可写会自动改用客户端数据目录下的 `.tmp`。若数据目录也不可写，请在非受限终端重试，或设置 `XDG_DATA_HOME=<可写目录>` 后重试。该变量会改变客户端安装位置。
- `GET /api/client/wheel` 返回同版本的 wheel，响应头 `X-Labmon-Commit` 是完整提交号。`labmon update` 用命令行令牌，供给端用本池令牌和原有看板入口取包。自动更新要求响应头、包名与心跳或等待响应中的目标版本一致。包从看板启动时运行的 main 提交构建，版本带提交号。备用入口回 409，客户端接着试下一个入口。更新先验证新版本，再切换命令入口；切换后删掉没有入口指着、也没有进程在用的旧版本目录（看板装的命令行起来就对自己那版加共享锁 `dist.hold_version`，别的会话里还在跑、在退避的旧 `wait` 那版留着；切换前那版也留着）。
- 包里带着配套 skill（`skills/lab-experiments`），以及它链接到的 `README.md`、`docs/*.md`、`examples/`。这些文件按仓库里的相对位置放在包目录下。安装与更新时，skill 的固定入口跟着命令入口一起切换；多客户端入口覆盖 `~/.claude/skills`、`~/.codex/skills`（或 `~/.agents/skills`）、`~/.gemini/config/skills` 与 `~/.cursor/skills`，缺失与断链默认自动补修，已有旧副本或指向其他位置的软链默认输出告警不覆盖，可用 `labmon update --force-skill` 或 `labmon skill sync --force` 一键覆盖指向当前固定入口；后续新装 AI 客户端后运行 `labmon skill sync` 即可补齐入口；`labmon update` 结尾与 `labmon skill status` 均显式打印各客户端入口体检结果（[README「配套 skill」](../README.md#安装)）。
  `labmon wait` 换了版本时，旧进程把自己那份 skill 的位置交给新进程；新进程逐节比对两份，有改动就报一条 `skill_updated` 并退出 1，展开列出具体待重读文件的完整路径、附带基于本地新旧目录生成的受控长度精简变更摘要（优先展示 `SKILL.md` 与「红线」节的新增/修改行，超限时截断并提示重读全文），并明确要求先重挂 `labmon wait`、在继续任何实验或队列操作前立即重读并核对在跑/待提交清单；没改动就接着等。`labmon update` 也会打出同样提示与摘要。
- 已认证的命令行可用 `X-Labmon-Client` 报告完整的 40 位小写 Git 提交号。服务按令牌保存最近一次报告的 `client_commit` 与 `client_seen`，同版本的报告最多每小时落盘一次。账号详情的令牌摘要还带 `client_status`（`current`、`outdated`、`below_minimum`、`unknown`、`inactive` 或空）。
- `[server].min_client_commit` 可选，取运行版本或其祖先的完整提交号。配置后，带版本头的命令行确认低于最低版本时，操作前回 426，正文含 `reason: "client_outdated"`、`minimum`、在跑的提交 `commit` 和更新提示。比不出先后的（`unknown`：不在运行版本的祖先链上，如比看板新、从分支跑、冷备回退后）不拦，只在账号详情标“版本待确认”，`labmon wait` 在 stderr 提示一次。浏览器与没有版本头的旧脚本照常。登录、账号、更新包、部署与备份入口仍可用。主备切换先于最低版本判定。
- `POST /api/wait` 成功时追加 `commit`、`client_status` 与同源双入口 `board_urls`（`{lan, public, public_exact}`，与 `GET /api/me` 共用唯一 `serve.board_urls`），当客户端 commit 落后且其间存在 `skills/lab-experiments/` 变更时再追加 `skill_changes`（`GET /api/me` 与 `POST /api/project/<id>/check` 同样附加）。用看板安装的客户端发现自己在运行版本的祖先链上且可更新时，会在两次轮询间下载、安装并接着等。该轮有新告警或任务已有终态时，先照原规则退出。收到 426 时，用看板安装的 `labmon wait` 也先下载、安装一次（按 426 给的 `commit` 核对版本），装好接着等；装不成或不是看板安装的，以 5 退出，原因 `client_outdated`。若本地 skill 入口异常或未能立即换版但存在服务端 `skill_changes`，`labmon wait` 在 stderr 给出简短防刷屏提示引导更新并重读变更文件（默认 `SKILL.md`）。自动更新装不上的同一版（venv、pip 出错，装出来的版本不对）记在数据根的 `update_failed.json`，隔 1 小时再试、每再失败一次翻倍、最多隔 1 天，没到时候不下载、照报上次的原因；手动 `labmon update` 照常试，装成了清掉。
- **精确公网入口自动同步**：当看板配置了 `[server].public_url`（`board_urls.public_exact == true` 且通过公网 HTTPS 安全校验）且客户端本机已存在 `client.toml` 时，`labmon update`（收尾拉一次 `GET /api/me?primary=1`，跳过备用节点并绑定主看板）与 `labmon wait`（连上已认证主看板拿到 `POST /api/wait` 响应后进程内去重同步，旧看板响应不含 `board_urls` 时绑定刚响应 wait 的主看板最多兜底拉一次 `GET /api/me?primary=1`）经 `client.sync_public_server()` 复用唯一 `dist.merge_client_servers()` / `dist.server_url_key()` 自动无损同步精确公网入口到本地 `client.toml`（与 `install.sh`/`install.ps1` 完全同口径：已有等价地址跳过；存在同主机无路径前缀残缺公网条目时原地升级并保留其他字段与注释；否则末尾追加保持内网在前；双校验后 `0600` 原子写盘，写盘失败静默降级、不中断主流程，且绝不为无 `client.toml` 的宿主机新建文件）。
- 接口演进优先新增字段和路由。已有接口的删改留到各客户端都更新后进行，客户端应容忍附加字段。
- 命令行请求带 `X-Labmon-Client`，值为客户端提交号。服务端对已鉴权且带 `X-Labmon-Client` 的响应统一附带响应头 `X-Labmon-Commit: <running_commit>`，并在 `_client_skill_changes()` 返回非空变更时附带 `X-Labmon-Skill-Changed`（ASCII 安全编码、逗号分隔的相对文件名，已删除文件带 `-` 前缀保留删除态、以 `-` 开头的普通文件名首字节转义为 `%2D`，上限 512 字节；未鉴权与公开/静态端点不返回）。客户端在唯一 `client.call()` 收到响应头后复用 `client.stale_hint()`，落后时在 `stderr` 打印 1 行 `[labmon] ...`（同进程最多 1 次，不污染 `stdout` / `--json`）；`labmon wait`、`labmon check`、`labmon update` 等显式处理更新提示的入口通过 `client.suppress_stale_hint()` 避免重复输出。`labmon login` 和 `labmon check` 发现版本不同时照常提示运行 `labmon update`。

## 部署接口

部署脚本的远端模式用（[deploy.md「部署」](deploy.md#部署)）：看板服务那份 checkout 只放 main，由它自己快进、自己重启。判断在 `labmon/deploy.py`。

| 请求 | 回 |
|---|---|
| `GET /api/admin/diag` | 内网管理员（`admin`）。默认只回 `summary`、`anomalies`，含 `hosts_ok`、`pools_ok`。按需以逗号指定 `sections=process,caches,storage,hosts,forecast,colab,events`。含采集耗时、快照大小、全表行数排行、WAL 字节数与事件分类计数。`only_abnormal=0` 展开健康主机和池。`since_s=3600` 内的事件按类型、目标与原因折叠，回次数、首末时刻与样本。 |
| `GET /api/admin/diag/projection` | 内网管理员（`admin`）。`target=overview/records/project:<id>` 三选一，`as_user` 默认当前账号，`lite=1` 模拟首屏。仅回 `raw_counts`、`view_counts`、`omitted_by_reason`、`lite_meta` 与样本。 |
| `GET /api/admin/diag/host/<hid>` | 内网管理员（`admin`）。心跳年龄、探针代际、worker 与 GPU 状态、推演、实例回执和近一天折叠事件。三个诊断接口只读，`limit` 为 1–100（默认 20，投影 10）。列表放在 `items`，截断时带 `truncated=true` 和 `omitted`。错误末行只留故障词，`redact=1` 另将身份和路径换成响应内稳定代号。 |
| `GET /api/admin/deploy[?diag=1]` | `{"commit"（在跑的）, "started", "head"（checkout 现在的）, "busy"（正在做平台操作的服务器）, "tracebacks"（这次启动以来服务日志里每个 Traceback 的异常行）, "crash_errors"（本次启动以来各运行错误类型的出现次数，含无 Traceback 的单行异常，不含消息正文）}`；仅在内网入口可用（`admin=True, lan=True`）。仅传入 `?diag=1` 时额外附加只读自诊字段 `diag`（`rss_mb`、`rss_anon_mb`、`rss_file_mb`、`heap_mb`、`arena_count`、`arena_mb`、`arena_dirty_mb`（Linux 按需流式解析 `/proc/self/status` 与 `/proc/self/smaps` 的匿名内存、主堆 `[heap]` 与 64 MiB 对齐 arena 统计，全脱敏不含地址/路径，非 Linux 为 `null`）、`malloc_arena_max`（进程 `MALLOC_ARENA_MAX` 环境变量值，未设为 `null`）、`malloc_trim`（`supported`/`calls`/`trimmed`/`gc_runs`/`last_at`/`last_released` 运行态摘要）、`gc_counts`、`threads`（活跃线程名/ID/daemon/Linux 累计 CPU 秒数与最多 4 帧 `文件名:行号 函数名`，不含局部变量值）、`caches`（`rows`/`snap`/`sqlite`（内置 SQLite `labmon.db` 存在态、体积、WAL 模式、各表行数与事件分类计数）/`disk_view`/`serve` 各缓存与存储摘要）、`top_files`（状态根目录前 15 个最大文件的相对路径与 MiB，跳过符号链接与 `*.lock`，不读文件内容），绝不暴露任何密钥/凭据） |
| `POST /api/admin/deploy {"bundle": git bundle 的 base64}` | `{"old", "new", "commits", "files", "restart", "worker", "msg"}`；不部署回 409 与原因 |
| `POST /api/admin/deploy/restart {"action", "request_id"}` | 限内网管理员、`deploy` 作用域。用 `prepare` 登记本机部署重启，`cancel` 仅撤销匹配的请求。标识为 1–64 字符。成功回 `{"ok": true}`，操作冲突或参数无效回 409。接口本身不重启服务。 |
| `POST /api/deploy/tell {"commit", "commits"?, "files"?, "restart"?, "worker"?, "projects"?}` | `{"notified", "skipped", "text", "msg"}`：部署验收通过后经 `records.tell(pid, "deploy", text, src="部署")` 通知未归档活跃项目（`projects` 指定时仅发指定活跃项目）并唤醒全局采集；仅主服务可写，备用看板回 409 |
| `POST /api/admin/tell {"project", "msg"}` | `{"ok": true, "project", "msg"}`：管理员向指定活跃项目（未找到或已归档回 404）的实验会话发送定向提醒（`msg` 去首尾空白后 1..1000 字且不含 `\x00`，非法回 400），经 `records.tell(project, "admin", msg, src="管理员（<账号>）")` 落盘并立即唤醒目标项目与全局采集，同时记入 `admin_tell` 审计事件；仅主服务可写，备用看板回 409；对应命令行 `labmon tell <project> <msg...>` |
| `POST /api/report/deployed {"before"}` | `{"rc", "advanced", "pending", "stale", "unhandled", "out"}`：服务核对通过后把 `before` 之前已修复的问题报告推进为已部署并静默通知项目会话（[问题报告](#问题报告)）；仅主服务 |
| `POST /api/worker/start {"host"}` | `{"rc", "out", "err"}`：拉起这台的 worker（推上去的是 checkout 里 main 上已提交的版本）；`labmon worker start` 与部署脚本（本机、远端模式）都经它 |

- 收 bundle 前查：checkout 在 main、没有未提交的改动、没有进行中的平台操作、没有另一次部署在做。bundle 先 `git bundle verify`，`git fetch` 后要是快进（checkout 现在的提交在新提交的历史里），再 `merge --ff-only`；服务端的 main 有别处来的提交就拒绝，不覆盖。
- 改的文件不全在文档、测试、工具里（`deploy.is_doc`）就重启：收下后起一个线程，平台操作在做就等它做完（最多 30 分钟，等不到记一行日志、不重启），与本机部署共用[计划重启登记](deploy.md#主与备用服务租约)，90 秒内阻止新平台操作和 worker 启停，再交给服务管理（`service.restart_later`：Linux 上 `systemd-run` 起的临时单元，macOS 上脱离进程组的 `launchctl kickstart -k`）。
- 每次部署记一行服务日志（谁发起、快进到哪）。
- 改动按在跑的代码（`RUNNING`）算：上次快进了、重启没成的，再部署时补上重启；部署脚本远端模式比先后（快照、worker 状态）按回话的 `Date` 头换到服务端的时钟。

## 项目配置

看板上的项目配置（登记目录里那份，[workbench.md「项目登记与配置」](workbench.md#项目登记与配置)）。实验会话的 `labmon project push|pull`、`labmon wait` 每轮的同步经这两个接口（`projsync._get`、`_put`）。PUT 与 POST 一样过防跨站检查（要 JSON 类型）。

| 请求 | 回 |
|---|---|
| `GET /api/project/<id>/config` | `{"id", "ver", "text", "files": {位置: 版本}, "archived"}`，仅项目主人和负责无主项目的管理员可拉取。返回 `monitor.toml` 原文，`ver` 与 `ETag` 均按原文计算。只读排障他人项目回 403，没登记回 404 |
| `PUT /api/project/<id>/config {"text", "files": {done_when 的路径: 内容或 null}}`，头 `If-Match: "<上次同步的版本>"` | 成功 `{"id", "ver", "created", "changed", "archived", "msg"}`，头 `ETag` |

- `ver` 是 monitor.toml 文本的 SHA-256 前 16 位；`files` 的键是登记目录 `files/` 下的位置（`config.done_key`），值是内容的版本。
- 第一次推就是登记（不用 `If-Match`），`meta.json` 记下推的账号（`owner`）。普通用户名下的项目（含已归档的）最多 20 个（`users.USER_PROJECTS`），满了再登记新的回 409，已登记的照常推；管理员不受限。带 `If-Match` 但项目不存在时返回 412，旧会话的推送不能因此创建项目。已登记的：没带 `If-Match` 回 428，与看板上的版本对不上回 412（先 GET 或 `labmon project pull`），两者都带 `{"error", "ver" 看板上现在的版本}`；
  已登记又已归档的 409；配置按 `config.load` 校验不过、id 与地址里的不同、id 写法不对、done_when 的文件超过 1 MiB 或一个是另一个的上级目录回 400。都不写。
- `[[hosts]]` 与 `[[queues]]`（`projects.GUARDED`：连哪台主机、在主机或本机上跑什么检查与 Python、读主机上哪些文件）经接口改要平台操作的权限：管理员、`admin` 作用域、入口获准（`users.can_ops`），
  不然 403，第一次推就带着这两段的同样算改了；按 TOML 解析后比，只动了注释、空白的不算。别的项（标题、计划项、里程碑、告警……）`project` 作用域就能推。
  这是为了 `project` 令牌（不过期、会放在别的机器上）不能借推配置在看板那台机器或服务器上执行命令。命令行也经接口：改这两段要先 `labmon login --admin`，再 `labmon project push --admin` 从内网入口推（wait 每轮的同步只用 `client.token`，推不上当一条 `sync_error` 报）。
- `files` 里给 null 的删掉看板上那份，没给的不动；配置里不再用到的删掉。推成了当场对齐看板服务里的项目（新登记的开始采集，改了的下一轮按新配置采）。

### 永久删除归档项目

`POST /project/delete {"project": "<id>", "revision": "<归档版本>"}` 仅管理员可用，令牌须有 `admin` 作用域。确认值取自工作台 `archived` 条目的 `revision`，旧条目取 `t` 的字符串。成功返回 `{"msg"}`；项目未归档、归档版本改变、采集仍在收尾或有活动依赖时返回 409。该操作会写入看板审计记录。

## 命令行 `labmon user`

在跑看板服务的这台机器上直接改 `users.json`，只认看板服务的账号本人（文件属主不是自己就拒绝）。用来建第一个管理员、忘了口令时找回、给脚本建令牌；别的在页面「人员与账号（`#/people`）」里做。

```bash
labmon user person <人员名>            # 先登记人员，服务器设置可稍后补
labmon user add <账号> --person <人员名> [--admin]  # 开通并绑定，打出设置码；第一个必须 --admin
labmon user bind <账号> <人员名>       # 为未关联的存量账号补关联已登记人员
labmon user reset <名字> [--keep-tokens]   # 忘了口令：打出新的设置码（这人已登录的浏览器都要重新登录，令牌一并吊销；只是忘了口令的加 --keep-tokens 留着）
labmon user remove <名字>              # 删账号（连同会话与令牌；最后一个管理员删不掉）
labmon user list                       # 列出账号
labmon user token <名字> --scope deploy --name 部署 --out ~/.config/labmon/deploy.token   # 建令牌：原文只写进文件（600），不打到终端
```

## 命令行（#162）

会动东西的命令经看板接口由看板服务做：`wait`、`check`、`collect`、`worker`、`pause|resume|unpause|focus|unfocus|drain|undrain`、`project init|push|pull|archive|restore`、`borrow`、`host`；
实验会话要读的也都有命令（会话不开浏览器看页面、不自己 curl）：`project list`（项目清单）、`status`（项目现状）、`disk`（项目的磁盘）、`records`（项目的记录），见下面[只读命令](#只读命令52)。
在哪台电脑上跑都一样，不读写本机的状态、不直接写主机清单、不直接 ssh（客户端 `labmon/client.py`，看板那边的做法 `labmon/api.py`、`labmon/waits.py`）。
**输出与退出码与以前在本机做的一样**：看板回 `{"rc", "out", "err"}`，命令行原样打到标准输出、标准错误，按 `rc` 退出（`usage` 是参数错，退出码 2）。
另：连不上看板服务退出码 2（试了 15 秒），看板拒绝（没登录、令牌没这个权限、配置不对、项目没登记）打它说的原因、退出码 3。

只在看板服务那台机器上用、不经接口的（管的是那台机器上的状态与秘密）：`serve`、`service`、`user`、`secret`、`notify test`、`hostcheck`、`server maint|lease|restore`、`backup make`、`fleet`、`render`。

### 连哪个看板：`client.toml`

`~/.config/labmon/client.toml`（环境变量 `LABMON_CLIENT` 可改）。`[[servers]]` 依次试，内网入口写在前面；没有这个文件时连本机的内网入口（`config.lan_url`：看板服务就在这台时不用写）。

```toml
[[servers]]
url = "https://dashboard-host.lab:8443"             # 内网入口
ca = "~/.config/labmon/dashboard-host.crt"          # 内网入口的证书（钉住这一张，同部署脚本远端模式的 ca）

[[servers]]
url = "https://203.0.113.7/labmon/"        # 公网入口：零客户端证书直连，走账号口令/令牌登录
# cert = "~/.config/labmon/tx-client.crt"  # 可选：仅当公网反代额外启用 mTLS 加固时填写
# key  = "~/.config/labmon/tx-client.key"
```

- 队列操作等不到本地 SSH 通道时返回 429，提示本次请求未发出。读请求和带请求号的长轮询遇到连接错误或 502/503/504 时按 1、2、4 秒递增退避，最长 15 秒。非幂等写请求仅在明确未送达（如连接被拒、域名解析失败）或备用节点明确拒绝执行时换入口。写请求不跟随 HTTP 跳转。发送后断连或收到 502/503/504 时停止自动重发。重跑仅凭明确的备用节点 409 换入口。即使 HTTP 成功，重跑回执缺少成功标志、实际任务列表或非空输出，或身份字段互相矛盾时，CLI 也以 3 退出，请先核对清单。
- 若本机旧版 `client.toml` 仅写了内网入口或无路径前缀的残缺公网域名，只要看板配置了 `[server].public_url`，在任意一次 `labmon update` 或 `labmon wait` 连上主看板后会自动补齐/升级精确公网入口（保留原内网条目、`ca`、注释与 `600` 权限），切到校外断局域网即可自动回退公网。
- 备用的看板服务（[服务租约](deploy.md#主与备用服务租约)）回 409 `standby`：没做，接着试下一个地址；都是备用就照实打出主是谁、退出码 3。
- 一律直连，不走代理：环境变量 `HTTPS_PROXY`、`HTTP_PROXY`、`ALL_PROXY` 与 macOS 系统设置里的代理都不读（`client.opener`）。Claude 应用里 `HTTPS_PROXY` 指向本机的 Clash、`NO_PROXY` 不含 10.x 时，照它走连内网入口握手会被断。部署脚本（远端模式）与 `labmon backup pull` 连看板同样直连。

### 令牌：`labmon login`

```bash
labmon login                         # 问名字与口令（不回显），建一个 project 令牌（默认名 CLI (<主机名>)）存进 client.toml 旁边的 client.token（600）
labmon login --admin                 # 另建 1 小时的 admin 令牌存进 admin.token（不覆盖 client.token）
labmon login --admin --never-expire  # 仅内网入口可用：签发长期有效（无限期）admin 令牌存进 admin.token（600），可随时在看板吊销
labmon url [项目 id] [--json] # 看板入口链接（每个入口一行）；合并服务端 ephemeral_urls、本地公网入口与 board_urls.public 拼出 Colab LABMON_URL（board_urls.public_exact 为假且本地已有同主机带路径前缀公网入口时不拼残缺地址；连不上静默降级离线可用）
```

- 用哪个令牌：环境变量 `LABMON_TOKEN` › 要管理员的命令（与 `labmon project push --admin`）先用 `admin.token` › `client.token`。令牌只放在 `Authorization` 头里。
- 看板这台机器上不想输口令的：`labmon user token <名字> --scope project --out ~/.config/labmon/client.token`。
- 没带令牌、令牌不认（看板回 401）：命令行在看板说的原因后面接一句这两条路（交给用户做，路径按 `LABMON_CLIENT` 取；要管理员的命令指到 `labmon login --admin`；设了 `LABMON_TOKEN` 的说换掉或去掉它），退出码 3（`client.login_hint`）。
- `admin.token` 过期提示：`labmon login --admin` 会在同目录旁记 `admin.token.meta`（权限 600，仅记录到期时刻 `until` 与 `admin.token` 的修改时间，不存令牌原文；内网 `--never-expire` 写入 `until: null` 并覆写旧过期元数据，永不误报过期）；带到期时刻的令牌过期后，要管理员的命令直接提示过期时刻与重跑 `labmon login --admin`，不再先发一次请求拿到含糊的 401（设了 `LABMON_TOKEN` 或外部替换了 `admin.token` 时不拦截）。
- **`project` 令牌做不了的**（403，打一句“这类事要管理员在内网入口做（看板页面上，或 `labmon login --admin` 后再跑）”）：`borrow`、`host return|restore`、`drain|undrain`、对集群机/公共固定机/他人主机的 `worker start|stop|limit`，以及推改了 `[[hosts]]`、`[[queues]]` 的配置。普通用户对自己名下的个人/外租独立外部主机可直接用常规 `project` 令牌执行 `worker start|stop|limit`。

### 命令行用的接口

| 请求 | 回 |
|---|---|
| `POST /api/wait {"project", "jobs", "watch", "hold", "extra", "rid", "session", "wid", "take"}` | `{"new": {键: 文字}, "notes"?: {键: 文字}, "jobs": [{"name", "st", "text", "final"}], "watch", "done"}`（`waits.wait`；`notes` 为可选的非阻塞通知，仅非空时返回） |
| `POST /api/project/<id>/check {"text", "probe"?}` | `{"rc", "out"（默认紧凑校验摘要：几台主机、几条清单通过校验；`probe=true` / `--probe` 打印各主机完整探针规格 JSON）, "err", "after"（同步状态那行之后的几行）}`；配置不对 400。普通用户看到的 `out` 里，没开给他的主机只有一行“没开给你用”，不列连接信息与探针规格 |
| `POST /api/project/<id>/ack-no-work {"key"?}` | `{"ok": true, "key": "<已确认 key>"}`（`waits.ack_pending_no_work`）：仅有项目写权者可调（`project` + `own="path"`，非主人 403、未登记 404、备节点 409），`key` 留空默认匹配当前 `pending_no_work.key` 或快照中已升级的 `no_work:*`（非 `no_work:` 前缀返 400）。清除 `pending_no_work`、`escalated_pushed`（及 `escalated_blocked`）对应项并登记进 `reported`/`last`（不改 `wait_t`/`holder`），同一次 `no_work:<ts>` 不再反弹，下一轮新任务跑空仍正常提醒；同步剔除项目与全局快照中该条告警并清理响应缓存、唤醒刷新。另：存在已升级 `no_work:*` 时，`/overview.json` 的 `projects[]` 附带 `alert_items: [{"key", "msg", "wait_escalated"?}]` 供总览独立呈现与一键确认 |
| `POST /api/project/init {"host", "name"}` | `{"rc", "out", "err"}`（`api.project_init`）：`host` 支持单台主机或共有算力池入口 `pool` / `pool:<id>`（经 `resolve_pool(..., who=who)` 解析并由 `via_candidates` 选在线健康机，SSH `255` 自动回退同池下一台）；按[个人目录规则](fleet.md#算力池)在 `<个人前缀>/projects/<name>` 建目录，含管理员。共享盘个人目录模式不改公共 `README.md`。单机和池入口均列出任务 `$LABMON_PUBLIC` 对应的[公共资源目录](worker.md#共享盘)。公共和个人独立机默认前缀为 `<data_root>/users/<小写账号>`。成员目录绑定冲突时普通用户收到 403，管理员收到 409 |
| `GET /api/queue/ls?project=&host=&jobs=&root=&all=&full=` | `{"ok", "project", "queues": [{"host", "root", "jobs", "project", "pool", "par", "per_host", "rows": [{"name", "status", "line", "host"?, "why"?, "migration"?}], "counts"}], "out"}`（`queuectl.ls_queues`）待跑行的 `why` 只展示当前短时池的固定指导，其他池可接手时也保留。`out` 默认汇总已完成任务，命令行最多 160 字。`all=1` 展开已完成项，`full=1` 保留全文，对应 `queue ls --all` 和 `--full`。`queues` 始终完整。按共享域合并单条 SSH 读取已登记清单与状态；`status` 为 `pending`、`running`、`done`、`failed`、`verify`（算力池共享清单里结果未知、等显式重试的行），在跑的行带 `current` 里放行它的 `host`；已删孤儿池或移出成员的本项目残留共享登记支持经 `pool:<id>` 或省 `host` 只读查看（无本项目登记时普通用户回 403 防枚举） |
| `POST /api/queue/add {"project", "host", "jobs", "lines", "root"?, "before"?}` | `{"ok", "host", "root", "jobs", "project", "added", "before", "total", "out", "warnings"?}`（`queuectl.add_jobs`）：每次最多 500 条。命令行自动分块，每块独立校验和写入。复用 `worker/queue.py` 与 `worker/deps.py` 强校验（禁多行注入/空行/纯注释/非法名/共有池 `gang=`、禁重名返 409、禁成环返 400），远端 `.lock` 上 `flock` 原子替换并记 `queue_edit` 审计事件。SCM 超限时 `warnings[]` 按 `kind`（`long` 单期过长、`late` 所有候选机本期均不自动续租且预计赶不上最晚平台到期时间）合并，含 `count`、`message` 和 `tasks[]` 明细（任务名 `name`、秒数 `duration_s` / `limit_s`、预计结束 `eta_ts`、截止 `cutoff_ts`、平台到期 `lease_end`、是否按强续窗口计算 `force`）。`labmon queue add` 成功仍退 0，普通输出在标准错误显示提醒，`--json` 合并各块的 `added`、租期提醒和 Colab 的 `job_ids`、`target_blocks`，`total` 取最后一块写入后的清单总数 |
| `POST /api/queue/rm {"project", "host", "jobs", "names", "job_id"?, "cascade_after"?, "dry_run"?, "force"?, "root"?}` | `{"ok", "dry_run", "host", "root", "jobs", "project", "removed", "cascaded", "forced", "cleaned_marks", "remaining", "out"}`（`queuectl.rm_jobs`）：Colab 池取消单条排队任务时可带 `job_id`，在写事务内核对编号和排队状态，变化回 409。其他清单在远端锁内核对 `current`。受控删除可清理 `.failed`、`.verify`、`.rc` 与 `.a<N>.rc`，保留 `.done` 与 `attempts.json`。有同清单未完成的 `after=` 传递下游时须传 `cascade_after: true`（排除 `afterany=` 和已完成行）。`force: true` 仅用于共享清单，允许一并作废并移除由失联满 10 分钟或已归还主机认领的直接目标与级联下游，含项目有权收尾的孤儿池登记。普通删除命中认领行、强制删除命中在线主机认领行或用于非共享清单时整批回 409。在线任务可先用 `queue kill` 停止。`forced` 列出作废认领的 `name`、`host`、`attempt` 与可用的退出码 `rc`。实际移除记 `queue_edit`（有作废认领时为 `rm_force`，其余为 `rm`）。`dry_run: true` 执行同样的锁内检查并返回完整预览，清单、状态和审计均无写入。三个可选开关接受 JSON 布尔值或 `null`。 |
| `POST /api/queue/move {"project", "from_host", "from_jobs", "to_host", "to_jobs", "names", "from_root"?, "to_root"?, "before"?}` | `{"ok", "project", "from", "to", "moved", "before", "reordered"?, "changed"?, "out"}`（`queuectl.move_jobs`）：同项目跨清单安全挪行或同清单内原子重排。Colab 跨池移动仅限原提交者本人，事务内复核两池资格，保留 `submitted_by`。目标池须另备源码和输入，历史断点不迁移。文件队列跨清单先只读预检源（`queue_extract`）和目标（`queue_ls`），核对同名行和插前位置。固定与共享清单都先在源清单锁内按 `expect` 核对整行并剪下，已认领、已结束、待核验或正文变化均拒绝。源端启动在同一把锁内复核，已剪行不能开跑。再用 `queue_add` 原子写入目标，`same_ok` 允许整行相同的待排行幂等返回 `already`。明确写入失败时按原行和各自的后继位置写回源清单。回包丢失或切换代办主机后结果有疑问时，原样重发一次，再按整行只读核对。剪行结果不明时尝试写回源，目标写入结果不明时不再补写源。无法确认最终位置则回 502，报错带原行并记 `queue_edit`（`action="move_unresolved"`，含 `from_queue`、`to_queue` 和原行 `detail`）。当源/目标指向同一清单（或同共享盘域同一文件）时走单次远端 `flock` 原子重排（按传入 `names` 顺序插到 `before` 前或省 `before` 移至末尾，顺序未变时幂等返回 `changed: false` 不写盘）。两种路径均校验被操作任务未运行/未结束（409）、带未完 `after=`/`afterany=` 禁 `--before`（400，置尾不受限）并过 `worker.ops.check_cycle`（检查显式环、`par=1` 顺序环、成组混合环及成组共同入窗），变更记 `queue_edit` 审计；源为已删孤儿池/移出成员残留登记时允许按项目归属安全移出未跑行，目标严格禁止指向已删孤儿池 |
| `POST /api/queue/par {"project", "host", "jobs", "par"?, "per_host"?, "root"?}` | 项目写权限。至少传一项。总并发 `par` 为 1 到 32，每机上限 `per_host` 为 1 到 32 的 JSON 整数，传 0 删除，省略保持原值。拒绝显式 null、布尔、小数及字符串。两项在同一清单锁内校验并原子写回，依赖窗口只看总并发。每机上限小于已认领数时返回 409 和占用数。启用前全部候选执行端须支持 `per_host1`，清除无需该能力。原生非 worker 队列不支持该字段。回执和审计含 `old_par`、`par`、`old_per_host`、`per_host`，无限制读作 `null`。 |
| `POST /api/queue/new {"project", "host", "jobs", "par"?, "per_host"?, "root"?, "env_from"?, "stop"?, "gpu"?, "pools"?}` | `{"ok", "host", "root", "jobs", "env", "project", "par", "old_per_host", "per_host", "queue_state", "queue_logs", "env_from", "out", "entry"?, "auto_expand"?, "joint"?, "pools"?, "joint_state"?, "joint_hint"?}`（`queuectl.new_queue`）：未指定目录时优先复用同项目可新建的源目录或唯一登记目录，否则按 `project init` 推导。命名域的历史别名只供操作已有清单。新建和登记清单按操作人核对[项目目录](deploy.md#项目目录)。管理员查看或编辑成员已登记的清单按项目主人核对，越界返回 403。校验新 `.txt` 名与路径/主机/池/独立机 `data_root` 围栏（受控目录围栏新建与 `worker add` 新登记均要求落于 `<user_pref>/<项目>/` 子目录，禁止直接挂在个人根目录，同时保留对历史旧登记查询/摘除兼容；始终经 `worker.pure.sensitive_root_reason` 拦截敏感系统目录），防覆盖已有 `.txt`/`.env`（409），支持 `env_from` 复用同项目 `.env` 并自动隔离 `QUEUE_STATE`/`QUEUE_LOGS`——优先匹配当前已登记队列（命中他项目登记仍直接 403/409 拒绝），未命中登记时（如 `project restore` 或 `worker rm` 后）支持 `<host\|pool\|pool:<id>\|domain>:<jobs>` 及同主机无冒号 `<jobs>` 受控回退读盘：强校验 `.txt` 后缀、源主机/池/域使用权与能力（`caps.supports`）、项目可用算力范围（`projects.check_compute_target`）、个人机归属与目录围栏（`check_user_root_fence`，个人共享机非机主含被共享管理员不豁免）、独立机 `data_root` 围栏、跨项目占用（`check_cross_project`）与远端 `op_queue_read_env` `realpath` 实盘围栏，磁盘 `.env` 亦不存在时明确返 404（绝不静默生成空 `.env`）；当个人机主开启 `allow_outside_root` 且在规范项目目录外原地运行时，自动将 `.env` 中的 `QUEUE_STATE`/`QUEUE_LOGS` 外置至 `<data_root>/runs/<project>/<slug>/{state,logs}`（`~` 由远端展开为绝对路径，不污染源码仓，`queue logs` 同步放行 `<data_root>/runs/` 围栏），原子创建后自动调用既有 `worker add` 登记（登记锁最多等 15 秒，超时报锁文件路径，登记失败回滚新建文件）并记 `queue_edit` 审计 |
| `POST /api/queue/kill {"project", "host", "job", "attempt_id"?, "requeue"?, "release"?, "root"?}` | `{"ok", "host", "project", "job", "pid", "t0", "root", "queue", "requeue", "dedup", "out"}`（`queuectl.kill_job`）：校验主租约与项目/主机/池权限；Colab 池（`colab:<owner>[:<jobs>]`）可带 `attempt_id`，当前执行已更换回 409。`requeue`/`release` 经严格布尔解析，默认 `release: false`「仅停此单（保卡续跑）」（在线热卡经 `pool_lease_reset` 清理并核对后回到 `warm_idle` 接下一兼容单；Agent 离线回 409 严禁静默升级停机），普通成员仅可停止自己提交的任务。显式 `release: true`（CLI `--release`）仅限池主或池内管理员，权限不足回 403，不执行停单。获准后「停止并释卡」（先入 `draining_release` 等待匹配当前租约的排空确认再执行两阶段 `colab stop`；若 Agent 离线或超宽限确需止损强停则记录异常释放证据与告警），并返回 `mode` / `stage` / `stages` 4 态反馈（`accepted` 停止已受理 / `exited` 进程已退 / `cleaned` 收尾完成 / `released` 释卡已确认，仅对带停止意图的任务记录，同阶段保持原时间；非 Colab 池传 `release: true` 回 400）；常驻主机按当前快照定位运行中实例（传共有池 `pool[:<id>]` 时经唯一 `queuectl.resolve_pool_target` 自动纳入在用池主机与快照中仍在跑本项目 `shared == <id>` 任务的退池/借用收尾宿主机，仅认 worker 托管的 `running`，排队中回 409、未找到回 404）；经共用长连接向目标机 `hosts/<host>/kills.json` 原子写入终止请求并记 `kill` 审计事件；worker 核对 `project`/`name`/`pid`/`t0` 与进程身份后按进程组先发 `SIGTERM`、宽限 10s 未退再发 `SIGKILL`，默认记「人工终止」写 `.failed`，带 `requeue: true` 按作废重排不写 `.failed` |
| `POST /api/queue/retry {"project", "host", "jobs", "names"?, "all_failed"?, "force"?, "root"?}` | `{"ok", "host", "root", "jobs", "project", "retried", "out", "audit_warning"?, "state_warning"?}`，另有下列后端字段。`queuectl.retry_jobs` 校验主租约、项目与目标权限。`names` 与 `all_failed: true` 二选一，`force` 只配具体任务，两个开关均使用布尔值。按 `retried` 清理原尝试的领取与推送回执，唤醒项目和总览。空批次返回 200，只唤醒总览。已提交后若审计写入失败，返回 200 和 `audit_warning`，按提示补录。若本地告警账本读写失败，返回 200 和 `state_warning`，检查状态文件，勿重复提交。 |
| 文件清单（SSH、共有池、出站 Agent） | 返回 `all_failed`，非空另有 `forced`、`state_dir`、`state_id`、`retry_seq`、`initial_ids`（缺目录创建时刻时的零代身份）和 `previous_mtimes`（原失败标记时间，按任务名索引）。校验路径围栏，锁内核对任务存在（否则 404）、未完成、未运行且有 `.failed` 或 `.verify`（否则 409）。批量只取未完成、未运行的 `.failed`。共享清单可用 `force` 收回已归还或失联满 10 分钟的认领行，`forced` 列出 `name/host/attempt/rc`。经 `worker.ops.check_cycle` 排除依赖环（400），预留代次并唤醒，收回认领、原子移走失败标记、清理核验标记和旧退出码，退出时再次唤醒。 |
| Colab 原生池 | 返回 `backend="colab_pool"` 及按任务名索引的 `retried_attempts`，每项含原 `attempt_id` 和 `end_ts`，缺尝试号时按结束时间清账。事务内复核成员、未释放租约、在途尝试及依赖。批量取失败和终止任务，排除提交者已退池的行。`verify` 须点名并加 `force`。 |
| 重跑结果不明 | Agent 包未同步或版本无法核对时返回 409，不下发。SSH 仅在退出码为 0 且输出只有 `{"need_bundle":true}` 时补包一次。异常回执或传输故障返回 502，清理中断返回 503，SSH 超时返回 504。可能已放行时返回 `maybe: true`，唤醒采集，服务端和 CLI 都停止重发。先核对清单再决定是否重试。 |
| `POST /api/worker/<动作> {"host", "args", "gpus", "project", "stop", "par"?, "per_host"?, "pools"?, "cache"?, "scratch"?, "dry_run"?, "yes"?, "tag"?, "name"?, "all_tags"?, "dur"?}` | `{"rc", "out", "err"}`；`usage` 是参数错（如 `--project` 不是看板上的项目）；`add` 和 `queue/new` 支持与 `queue/par` 相同的两个并发参数。登记锁内先校验并写入清单头，再发布登记。联合登记未收到回执时按原参数重试。`fit` 与真放行、推演共用唯一资源估计 `estimate()`（含跨模型复用旧 tag 无自身实测时的显式 `vram=`/`ram=` 保守保护，见 [worker.md「准入」](worker.md#准入)）；`clean` 支持单机或 `pool[:<id>]`（按池内在用主机逐台执行并汇总输出，单台不可达跳过不阻塞其余在线机），仅作用于 `<LOCAL>/{cache,jobs}` 自管缓存，默认 `--dry-run`，加 `yes=true` 才删（经 `lease.need` 校验主服务），普通用户必须指定本人 `project`；`reset-hist` 支持 `host` 为单机/`pool`/`pool:<id>`/`all`，必传 `project` 和 `tag`、`name` 中至少一项（同时给出取交集），或单独指定 `all_tags=true` 覆盖整个项目。仅主服务可向 `worker_home/hist_reset.json` 原子写水印。布尔字段 `dur` 缺省或为 `false` 时只重置资源峰值与 OOM 下限，`true` 时同时重置[时长统计](worker.md#预计时长)。普通重置保留此前时长水印，两种操作都不动用量、历史曲线和公平份额。旧 Agent 不支持 `dur=true` 时返回升级提示与非零 `rc` |
| `POST /api/override/crash-hold/extend` 或 `POST /api/override/crash-hold/release` | 需项目写权，正文 `{"target":"demo","hosts":["node"],"id":"crash:示例"}`，指定一台实际运行主机。返回 `{"rc","out","err"}`，成功为 0，过期、已用、重复延长或预约不匹配为 2。权限不足返回 HTTP 403。延长从原截止加 600 秒，释放立即写入，worker 下一轮读到。 |
| `POST /api/override/target-pause {"target", "until"?, "reason"?, "allow_projects"?}` | 设置或整体替换。目标为 `pool`、`pool:<id>` 或常驻主机 ID。`until` 为未来 Unix 秒或 null，公开原因不超过 200 字，项目 ID 数组缺省或为空时全拦。成功返回 `{"rc":0,"out","err"}`，无效参数 400。 |
| `POST /api/override/target-resume {"target"}` | 幂等解除该目标，返回同上。保留项目级暂停和其他目标的限制。 |
| `POST /api/override/<动作> {"target", "hosts", "until", "now"}` | `{"rc", "out", "err"}`；`until` 是 epoch 秒（相对写法在命令行那台机器上解析）；`pause`、`resume`（别名 `unpause`）省略或传空 `hosts` 时作用于全项目，含 Colab。指定 `hosts: ["colab:<owner>"]` 只改已登记的该池，须有项目写权和池成员资格，普通用户只能改撤自己下的暂停，不能带 `now: true`。`hosts` 也支持共有池入口 `pool` / `pool:<id>`（经 `queuectl.expand_override_hosts` 展开：`pause`/`resume` 额外并入快照中仍在跑本项目 `shared == <id>` 任务的退池与孤儿池收尾宿主机并守住 `need_project`/`need_pause`/私有机边界，`focus`/`unfocus` 仅展开正常池 `active_hosts` 并逐台核 `need_host`）；普通用户无 `--host` 的 `pause --now` 仅对本人有权主机（`may_host`）下发即时停机 |
| `POST /api/borrow {"id", "until", "for", "from", "away"}` | `{"rc", "out", "err"}`（`api.borrow`） |
| `POST /api/host/(return\|restore) {"id", "at", "now"}` | `{"rc", "out", "err"}`（`api.host`；`at` 是 epoch 秒，清单里写带年份的） |
| `GET /api/hosts/external/candidates` | `{"candidates": [{"name", "person", "avatar_v"}]}`：返回已登记成员脱敏列表，供公共固定机与个人主机可视化带头像选人芯片共用（`users.share_candidates`） |
| `POST /api/hosts` / `PATCH /api/hosts/<id>` | 与下行外部主机新增、修改共用处理器及主节点写入限制。个人机限机主，公共独立机限有操作权的管理员。可选 `quiet_offline` 只收布尔值（否则 400），新增默认 `false`，修改省略则保留。SCM、共享盘池成员及其他非外部主机不可开启，按原鉴权返回 403 或 409。写响应 `host`、清单及工作台常驻主机条目返回该布尔值。个人独立机空载掉线默认不推手机，页面状态不变。开启静默后仍采集并记录 `host_down` / `host_up`，不推送掉线或恢复，不产生 `host_down:<id>` 项目告警。磁盘、OOM、任务失败和租期仍照常提醒。 |
| `POST /api/hosts/external` / `PUT /api/hosts/external/<id>` / `PATCH /api/hosts/external/<id>` | 新增或修改外部主机（`exthost.py`，零私钥上传；CLI `labmon host edit <id> --users <a,b> [--stop-revoked]` 走 `PATCH`）；托管密钥自动生成专用 Ed25519 密钥对，返回 `{"host", "pubkey", "fingerprint", "auth_cmd", "msg", "revoked_summary"?}`（绝不接受或回显私钥）；支持 `users`（共享/授权账号列表，空串或空列表清空）与撤回强停开关 `force_stop_revoked`（默认温和收尾并经 `records.tell` 通知受影响项目，返回脱敏计数 `revoked_summary`），以及受控布尔开关 `allow_outside_root`（私有个人主机允许本人或管理员开关，不豁免被共享成员目录围栏；公共多人共享主机默认关闭且仅管理员可配） |
| `DELETE /api/hosts/external/<id> {"force"?}` | `force` 缺省或 null 按 false，其余仅收布尔值，否则 400。有在跑或排队任务时仅 true 可删，否则 409。SSH 断开连接并清理专用密钥和主机记录。Agent 吊销令牌并清通道，保留 worker 和实验。返回 `id`、`key_removed`、`token_removed`、`msg` 和 `uninstall_pending`，后者仅表示等待受信安装确认[卸载](#常驻-agent-永久删除回执) |
| `POST /api/hosts/external/<id>/test` | 单次测试外部主机 SSH 连通性、OS/WSL/GPU、Python 版本与 `data_root` 可用空间（不重试） |
| `POST /api/hosts/external/<id>/key {"rotate"?}` | 查看或轮换外部主机专用 Ed25519 公钥（`rotate=true` 时断开旧连接），仅返回公钥、指纹与授权命令 |
| `GET /api/hosts[?project=<id>]` | `{"missing", "hosts": [{"id", "returned", "ssh", "port", "label", "borrow", "owner", "host_kind", "shared_count", "user_activity"?, "lease_until", "lease_end", "worker_home", "data_root", "public_root", "project_root", "user_root", "local_dir", "disk_warn_gb", "disk_stop_gb", "disk_quota_gb", "platform_kind", "share", "standalone", "ssh_key_mode", "ssh_key_fp", "home_with", "pool_id", "pool_host_id", "pool_exclusive", "caps", "tags", "state_text", "gpus_text", "gpu_notes"?}], "pools": [{"id", "host_id", "label", "hosts", "active_hosts", "exclusive", "worker_home", "data_root", "public_root", "project_root", "user_root", "online_hosts", "state_text", "gpus_text", "tags"}], "ephemeral_hosts": [{"id", "label", "public_root", "project_root", "project", "spec", "accel", "phase", "ttl_end", "cu_rate", "caps", "tags", "state_text", "gpus_text", "gpu_notes"?}], "colab_pools": [{"pool_id", "label", "public_root", "project_root", "owner", "role", "role_text", "shared", "provider_online", "provider_state_text", "balance", "balance_text", "active_cards", "warm_idle_cards", "max_concurrent", "running_jobs", "queued_jobs", "effective_targets", "targets_text", "require_drive_sync", "effective_require_drive_sync", "storage_text", "members_count", "drive_public_protocol", "drive_public_ready", "drive_public_code", "sync_protocol", "drive_sync_ready", "drive_scope_level", "drive_share_ready", "drive_setup_code", "drive_checked_at", "drive_share_protocol", "my_drive"?}], "project"?, "compute_scope"?}`：`labmon host list [--project <id>] [--json]`（兼容 `labmon hosts`，统一 4 列单表 `算力 \| 状态 \| 卡 \| 标签`，含共有算力池、当前可见在线临时实例与底部可用 Colab 池摘要）、`labmon borrow` 与外部机抽屉共用；`hosts[].tags` 与 `ephemeral_hosts[].tags` 直接复用唯一 `caps.host_tags`；`ephemeral_hosts` 经 `users.visible_ephemeral` 严格按管理员 `admin_projects` / 普通用户 `access.projects` 及可选 `project` 过滤；`colab_pools` 经 `colab_pool.pools.list_pools_for_user` + `api.filter_available_colab_pools` + `colab_pool.views.attach_my_drive(..., links=False)` + `api.colab_pool_summary`（透传 `sharing.FIELDS`，`my_drive` 不含 `folder_id`/`webViewLink`/`public_drive`）严格仅返回当前用户所属的已接入可用 Colab 池脱敏摘要（异常时温和降级为 `[]`，传 `project=<id>` 且项目限制范围时同步按 `compute_scope.colab_pools` 过滤）；`user_activity` 仅对拥有管理权（`users.can_manage_host`）的独立机附带脱敏纯数字 `{账号: {"running", "queued", "queues"}}` 供撤回共享确认框使用，绝不暴露他人项目名/任务名；`user_root` 保留原个人前缀，池与 `/api/me` 一致。`project_root` 是当前账号新项目的父目录，绑定冲突时为空。`public_root` 对应任务 `$LABMON_PUBLIC`。临时实例仅显示 worker 上报的公共根，Colab 池没有固定目录，未确定的路径为空串；传 `project=<id>` 时经 `projects.compute_scope` 三层动态求值过滤为该项目当前可用主机、共有算力池与借用机并附 `compute_scope` 摘要（普通用户须核 `users.need_project`） |
| `POST /project/compute {"project", "compute": null \| [主机或 pool:<id>, …]}` | `{"msg", "compute"}`：设置项目级可用算力范围（`null` 为不限；列表仅允许静态自用/外部主机 ID 与共有算力池逻辑引用 `pool:<id>`，借用机由 `borrow_for` 自动派生不入库），写 `projects/<id>/meta.json`、记 `config` 审计并经 `records.tell(project, "compute", …)` 通知实验会话（`projects.set_compute`，仅主服务可写）。同持有人自用 SCM 主机经跨池抢卡、阶梯升级、跨池恢复、换节点或合并多卡确认退役换新时，后台经 `projects.replace_compute_host` 按同一写盘与通知口径幂等替换显式列表中的旧主机 ID |
| `POST /api/fleet/manage {"id", "on"}` | `{"id", "on", "msg", "manage"}`：将已开账号的组员名下服务器切为「接入本人调度」（`on=true`，删 `manage` 键并清 `relaunch` 冷却，由主服务后台按共享盘已部署代码自动拉起）或「仅监控」（`on=false`，先停 worker 并记 `auto:monitor` 标记再写 `manage = false`，不杀在跑任务）；严格与 worker 代码部署分离（绝不推送或替换 worker 代码）；已在 `[[hosts]]` 配置、关机、借用中或未开账号回 409（`fleet.set_member_manage`） |

| `GET /api/disk/public` | 查询可见域的公共资源，响应沿用命令行信封，详见[存储查询](#存储查询) |
| `GET /api/disk/tree` | 查询当前节点和一页直接子项，可展开至三层 |
| `POST /api/disk/cleanup` | 主节点管理员标记待清理或撤销，只写标记 |
| `GET /api/disk` | `{"rc", "out", "err", "data"}`：`out` 是排好的总盘概况与本人共享盘用量，`data` 是 `disk.person_storage` 的脱敏结果（`api.my_disk`） |
| `GET /api/projects` | `{"rc", "out", "err", "data"}`，`data` 为按 ID 排序的 `{id, title, owner, state, alerts}` 数组，无项目时为 `[]`。`alerts` 为总览快照中的项目告警数（整数，无告警或无摘要时为 0）。普通用户仅见本人项目，管理员另见无主项目（`owner: null`），加 `?scope=all` 可见他人项目。按登记列出，状态取归档标记或最近一次总览摘要（在跑、等待、空闲、待采集）。备用返回 409 供客户端切换。 |
| `GET /api/project/<id>/status` | `{"rc", "out", "err", "data"}`：`out` 是排好的项目现状（失败任务的日志尾行压成一行，最多 160 字。共享池与跨机收尾在跑行同时标注实际物理宿主机 id 与实时 `CPU x.x 核`，已移除孤儿池伪主机明确标注仅余在跑/残留队列收尾，不改动快照契约），`data` 是项目快照原样（[schema.md](schema.md)；还没采集过为 null）（`api.status`） |
| `GET /api/project/<id>/disk` | 同上，`data` 是项目快照的 `storage`（`disk.project_storage`，`api.disk`；字段见 [schema.md](schema.md)） |
| `GET /api/project/<id>/records?host=&cat=&q=&limit=&full=` | `out` 每条详情最多显示前 3 行、200 字，`full=1` 显示全文。`data` 是完整记录行，新的在前（`api.records`；`limit` 缺省 30、最多 1000；允许主机集合并入 `projects.compute_scope` 的共有池入口，支持 `--host pool` / `pool:<id>`，`host` 不在项目所用主机与池内时 `rc` 3） |

`labmon collect` 用 `POST /p/<id>/collect`，`project archive|restore` 用 `POST /project/archive|restore`（命令行做的记成“经命令行（名字）”）。归档或恢复成功后，直接读 `GET /overview.json` 即可更新 `projects` 和 `archived`，无需触发全站采集。`project push|pull` 用上面[项目配置](#项目配置)的两个接口。
改东西的每条记一行服务日志（谁、做了什么、退出码）。

### 只读命令

实验会话要知道的都用命令拿，不看页面（内置浏览器不认看板的自签证书）、不自己拿 CA 与令牌去 curl。项目缺省取当前目录 `monitor.toml` 的 id（`-c` 指别的、或直接写项目 id）；`--json` 打原始数据给脚本用。都只读、不连服务器、不叫醒 `labmon wait`。

```bash
labmon project list [--json]          # 无需本地 monitor.toml，先核对可见项目 ID、标题、归属和状态
labmon host list [--project <id>] [--json]  # 统一 4 列算力单表（兼容别名 labmon hosts），底部自动附带可用 Colab 池摘要（复用 api.format_colab_pools，按 --project 可用算力范围同步过滤）
labmon colab pools [--json] [--all]   # 只读列出本人全部可用 Colab 池（池 ID、名称、角色、供给端状态、CU 余额、活跃热卡/并发上限、排队数、生效 GPU 档位；0 池给自建/入池指引；--json 脱敏结构化输出；--all 含未接入默认池）
labmon status  [项目 id] [--json]      # 项目现状：各主机（卡的利用率与显存、掉线、借用、平台租期到期时间、逐卡 GPU 保活状态与它在 nvidia-smi 里的 PID）、各车道（几个跑完、预计何时跑完、为什么不跑）、
                                       # 运行中（进度、已跑、预计结束与依据、此刻 CPU 核数、日志最后一行与多久没更新）、排队的预计开始、
                                       # 最近失败（退出码、最后一行、日志位置）、计划项（实际/估时）、此刻的告警；
                                       # 项目主人本人看、项目用过 Colab 时另有「Colab 额度」段（colab_pool.budgets.colab_budget）：余额与同步时刻、速率、
                                       # 临时实例的运行中/失败/已完成任务附产物落盘位置提示（ephemeral.artifact_vol：Google Drive 释放后保留 vs 容器本地盘销毁即丢失）
                                       # 按速率逐批（先用最早的一批、到期作废的不算）约还能撑多久与最近一批何时到期、本项目排队的 Colab 任务约要多花多少 CU（按整台计费：每台取推演里排队的最晚结束减
                                       # 在跑的最晚结束，乘所在实例或同规格最近 30 天观测到的 CU/hr，并行几路不重复计；推演不出的列名字）、过时提示、撑不到在跑任务结束的提示、Drive 额度（用量 ≥ 90% 时提示回收站占多少）
labmon disk public [--domain bay] [--category datasets] [--limit 50] [--offset 0] [--json]
labmon disk    [项目 id | --me] [--json]   # 传项目或目录内有 monitor.toml 时查该项目共享盘与本地盘用量；加 --me 或目录无 monitor.toml 时走 GET /api/disk 查本人共享盘与总盘概况
labmon records [项目 id] [--host H] [--cat C] [-q 词] [-n 30] [--full] [--json]   # 项目所用主机上与本项目有关的记录（拉起、掉线、续租、失败、临时指令……）
```

- `status` 首行写快照是几分钟前的；超过 `config.stale_limit` 的门槛（项目快照的 `thresholds.stale_s`）时写“看板没在采集”，会话告诉用户。正常且 worker 在跑的主机摘要行仅当存在其他项目在跑或排队时附极短聚合数（如 `他项 2 跑/8 排`，与 `fit --list` 共用 `worker.pure.other_load` 口径，不暴露他人项目名与任务名）。运行中任务的日志尾行（`last_line`）压成单行并截断至 100 字符（`--json` 仍返回原始快照）。当单机或算力池共享并行车道命中 `probe.par_dead_dep_stall`（窗口已被不可自愈依赖占满致 `0/par` 停摆）时，车道行明确写出停摆、连带堵死的后段行数及 `queue retry`（推模式临时实例提示重新拉起）/`queue rm --cascade-after --dry-run`/改 `after=` 指引。项目已归档时先写那句（`projects.archived_msg`）。
- `labmon host list` 的 Colab 摘要以 `storage_text` 标明临时盘和默认同步状态。托管任务默认 `LABMON_SHARED` 为空。手工临时 Agent 的 `--drive-root` 须为有效挂载内的目录，同时用于容量采集和任务共享根。未传时清除继承的共享根。
- `labmon status` 和 `labmon host list` 共用租期说明。SCM 常驻机显示「租期到 MM-DD HH:MM（续租重启容器，非收回）」，表示平台周期续租时会重置容器本地盘，保留共享盘。外租机显示「外租到期 MM-DD HH:MM」，需到外平台续租。借用机单列「主机租期到」和已约定的归还时间。未登记租期或已归还时不显示租期，`status --json` 中的 `lease_end` 仍为 Unix 秒。
- `disk` 与项目页「本项目占用」同一份数据（项目快照的 `storage`：项目根下的一级目录、删掉的目录、近来结束的任务写了多少；同一组扫描量得的几个任务合成一条，与 `bigwrite:` 告警同一句 `collect.write_text`）；别人的、组里的明细只给管理员。
- `records` 的“与本项目有关”与项目页时间线的事件同一规则（`records.project_mine`）：去掉同机别的项目的作废、被挤掉与对它的暂停、优先，加上对本项目下的项目级暂停与优先。普通用户再按 `users.visible` 筛。

### 存储查询

`/overview.json` 与 `/api/disk/detail.json` 的 `disk` 沿用默认共享盘字段，`disk.domains[]` 列出可见盘的 `domain_id`、`kind`、`df`、`at` 和 `pending`。命名域以配置 ID 标识，旧共享盘为 `@shared`，采样过的独立机工作盘为 `local:<主机>`。同一域只算一份，不跨盘相加。详情可用 `?domain=bay` 选共享盘。管理员通过原 `POST /fleet/op/disk` 设置归属或提醒线时，可在请求体中指定 `domain`。

清单尾注 `scratch=<GiB>` 可声明单任务暂存峰值。负数、非法值或重复声明返回 400。正需求加行或移动时，执行主机未报 `caps` 中的 `scratch1` 返回 409。等待码和短状态 `scratch` 表示等本机释放，`nofit_scratch` 表示空间不足或余量未知。原始 `room` 与 `shared_room` 的 `scratch_room`、`scratch_margin` 及按行号索引的 `scratch` 记账表仅供内部准入。共享行仍为 13 列，按同一行的 `t1` 或推演的 `est_t1` 释放。普通视图不返回旁表。

主机 `status.disk_gate.on` 表示暂停接新。`tmp: true` 指临时盘空间、inode 不足或不可写，此时 `work` 表示工作盘是否也受限。字节受限时闸门和项目主机摘要带 `tmp_space`，含有效余量 `free` 和停止线 `stop`，恢复增量小于 2 GiB 时另带恢复线 `recover`，宿主机余量更低时另带容器余量 `quota`（均为 GiB）。实时余量读 [`status.info.rootfs.tmp_effective_free_gb`](schema.md)。受限视图去掉 `why` 和 `work_gb`。项目主机摘要用 `disk_gate` 和 `disk_tmp` 两个布尔值表示暂停及临时盘原因。

独立机工作盘按以下口径计量。

- 有整机明细权限的管理员可在 `disk.domains[]` 和两种查询的 `domains[]` 查看 `ext_mounts[]`。后台合并公共目录与成员目录发现的挂点，按设备号保留最新样本，最多 8 块。每项含挂点 `path`（无法解析时用目标所在目录）和字节数 `total/used/free`。无样本时省略。外挂盘不计入本盘 `df`、`work_b`、配额或 `disk_gate`。
- 工作根有 `users/` 时，Worker 心跳增加 `storage.work.users`，以目录原名为键。各项的 `b/m/top` 只统计未登记热盘内容，`top` 最多 8 条 `[相对名称,字节,最后修改秒数或 null]`。已登记项目单列在 `work.projects`。`work.b` 等于项目、成员未登记内容、`work.common` 三项之和。`.tmp` 在心跳中计入 `common.tmp`，构树时把可归属部分移给项目。
- 成员目录仅扫描直属且指向工作根外其他设备的链接。可选的 `ext_b` 是所有外链的目标字节合计，`ext_partial` 表示采样或明细不完整。`ext[]` 按大小最多列 12 条 `{name,b,m,is_dir,partial}`，不传目标路径。后台每个目录预算 6 秒，各账号在 10 分钟内共用 18 秒。轮到后缓存 6 小时，链接变动可提前刷新。超时保留已扫或缓存字节，首次等待按零计。

两个查询接口都需要 `read`。支持 `domain`、`q`、`sort=name|size|modified`、`offset`（从 0 开始）和 `limit`（默认 50，最多 100）。先按当前账号和域裁剪，再搜索、排序和分页。结果含 `total`、`offset`、`remaining_count`。越权和不存在的域或节点都返回 404。可带 `If-None-Match`，权限或归属变动后重新获取。

- `GET /api/disk/tree?domain=bay` 默认从首个可见域根节点开始。将返回的 `children[].node_id` 作为 `node_id` 下钻，节点只能在原域使用。响应含 `domain_id`、`node` 和 `children`。节点有 `name/kind/b/n/m/t/cold/d24/d7/pending/has_children/coverage`。容量和增量为字节，`m` 是内容最后修改时间，`t` 是最早一次组成扫描的时间，均为 Unix 秒。`coverage` 为 `complete`、`partial`、`pending` 或 `stale`。统计不足返回 `null`。仅有子项摘要时不推断增长。按授权可见范围汇总，盘容量另看 `df`。
  - 公共固定机、心跳含 `users` 或有 `users/<账号>/projects/<项目>` 路径的独立机按人分组。根下按数据返回成员 `person`、公共资源 `public` 和系统与未归属 `misc`。成员的 `owner` 为账号库中的规范名，大小写不同的同账号目录合并。未知账号保留原目录名。项目优先按登记主人归组，无主人再按项目路径归组，仍无归属时进入 `misc`。个人独享机保留 `projects` 分组。
  - 成员下直接列项目 `project`、未登记目录和外挂盘外链。项目含 `.tmp 缓存` 与 `.tmp 临时`，非零时可下钻。缓存节点的 `m` 取 `storage.local[项目].cache_m`，缺失时沿用项目临时区合并时间 `m`。仅有缓存或临时文件的项目也按项目权限显示。成员的 `b` 只含热盘，`d24` 只相加已上报的项目增量。成员有外链时另给 `ext_b/ext_partial`，直属外链节点标 `external:true`，其 `b` 为目标字节，`partial` 表示采样未完成。子项求热盘合计须排除外链。按大小排序时纯外链成员排在有热盘占用的节点之后，按 `ext_b` 降序。
  - 仅具备该机管理权的管理员能查看全部成员。受限查看者只见本人获准项目、本人未登记目录和外链，以及公共资源。目录归属不授予项目权限。查询的 `work_b` 和根节点按可见范围汇总，域摘要不返回全机工作目录用量或外挂盘挂点。
  - `depth` 为 1–3 的整数，默认 1，此时不返回 `descendants`。`child_limit` 为 1–50 的整数，默认 20。两项填错均返回 400。
  - `depth=2` 展开本页每项的直接子项，`depth=3` 再展开一层。`descendants` 以父节点 `node_id` 为键，值含 `children`、直接子项总数 `total` 和未返回数 `remaining_count`。叶节点省略。`q`、`offset` 和 `limit` 只作用于顶层，各层沿用同一排序，每个父节点最多展开前 `child_limit` 项。
- `GET /api/disk/public?domain=bay&category=datasets` 返回 `{rc,out,err,data}`，命令行 `--json` 输出 `data`。省略域查全部可见盘，`category` 可选 `datasets`、`weights`、`envs`。`data.category_counts` 统计所选可见域内这三类资源在筛选和分页前的条目数，空分类为 0。`resources[]` 含节点统计、`domain_id`、`category`、`relative_path`、`path`（如 `$LABMON_PUBLIC/datasets/orbit-v1`）和 `cleanup`。执行时须选该域为主域的主机。上游摘要截断时 `partial=true`，搜索也只覆盖已采集项。
  - 公共目录直属链接指向其他设备或工作根外时，资源条目标 `external:true`，按目标统计 `b/m/n/cold/is_dir`。外链目录超时标 `partial:true`，保留已统计的部分。未轮到的目录沿用上次统计，首次等待时为零。树图中该条目占用为零，目标字节不计入本盘或停机闸门。指向同盘且在工作根内的直属链接记录 `symlink:true` 与准确的 `is_dir`，不递归统计字节（保持 `b:0` 防双计，不计入 `ext_b`/`ext_mounts`）；坏链按零计。独立机心跳 `storage.work.public_units[]` 的可选 `ext_b` 为该单位外链目标字节合计，`b` 只含本盘。
  - 公共资源画廊过滤公共根目录下的说明/清单元文件（隐藏点文件，及不区分大小写匹配 `README*`、`MANIFEST*`、`BACKUP-MANIFEST*`、`LICENSE*`、`CHANGELOG*` 等普通文件），`envs` 分类仅列出目录或软链环境；过滤后的项不计入 `category_counts` 与 `total`。为兼容未刷新的旧版快照，`envs` 下 `b:0` 且非文档/数据后缀（`.md`/`.txt`/`.json`/`.tsv`/`.csv`/`.yml`/`.yaml`/`.toml`/`.log`）的非目录非外链项按同盘软链兜底补 `symlink:true` 并保留。
- 每项附 `active_refs`、`recent_refs`（含活跃）、`last_ref_at`、`ref_projects`、`ref_users`（按当前登记主人，各最多 32 项）与 `coverage_note`。同一任务多次提到同一资源只计一次。近 90 天仅覆盖已登记任务的显式引用，不含代码硬编码与 SSH 直接读取。旧任务可能缺少记录。普通成员只看本人项目的线索。冷数据表示 90 天未改，不能据此判断读取情况。
- `POST /api/disk/cleanup` 需要管理员身份和 `admin` 权限。示例请求为 `{"action":"mark","domain":"bay","relative_path":"datasets/orbit-v1","reason":"已有新版本","retain_days":14}`。可选 `replacement` 填同域资源相对路径。缓冲期默认 14 天，允许 7–30 整天。用 `action=cancel` 和原域、原相对路径撤销。未标记时 `cleanup=null`，标记后含 `marked_at/retain_until/retain_days/marked_by/reason/replacement`，查询另给 `remaining_days`。到期保留标记，资源仍可读，看板不删除文件。

### `labmon wait` 的长轮询

- 运行快照 `running[].use` 的 `vram_pk0`、`vram_peak_t` 分别为连续可测与峰值稳定的起点（epoch 秒），`vram_peak_ref` 为单卡参考峰值（GiB）。命中时才给 `running[].vram_fit`，含 `by`、`cls`、手写单卡 `vram`、本次与相关历史取大的单卡 `peak`（均为 GiB），可选 `util_mean` 为独用期间平均 GPU 利用率（%）。`vram_high:<by>:<cls>` 按项目跨机合并，不改显存记账。
- `est_low:<queue_scope>:<class_identity>` 按项目、规范清单和任务类去重，耗时、倍率与待跑条数变化不换键。与 `ram_high:`、`vram_high:`、`cpu_high:` 一样始终为 `to="agent"`，未挂 `wait` 也不升级。同轮 `task_lease:` 仍单独发给两边。见[告警门槛](workbench.md#告警)。
- `POST /api/wait` 可附带 `alt_hint` 字符串与可选 `notes` 对象（`{键: 文字}`）。客户端收到 `notes` 时立即输出到 stdout 并继续等待（不计入 `new`、不触发退出码 1；若同轮 `done=True` 则先打印 `notes` 再按任务终态返回 0/4）；`notes` 对应的键照常在响应写出后经 `commit_delivery()` 记入 `reported`/`last` 并清理 `pending_no_work`，不重复投递、不留红框。归入 `notes` 的唯一判定（`waits.is_quiet_wake`）：不含 `skills/` 改动的 `page:deploy`、`page:report`（含升级前缺 `quiet` 字段的旧记录），以及 `--job` 盯跑仍有活跃 `running`/`queued` 任务时的遗留 `no_work:<起点>`；含 `skills/` 改动的 `page:deploy`、其余变更/呼叫类 `page:*` 及无活跃盯跑时的 `no_work:` 仍走 `new` 立即退出 1。当 `--job` 仍有未完成任务且因 `new` 以退出码 1 退出时，客户端在末尾追加重新挂载提示（`cli.wait_reattach_hint`）。`alt_hint` 同样仅打印一行并继续等待，判定见[工作台](workbench.md)。
- 每轮先与看板上的配置同步，再 `POST /api/wait`：第一次 `hold=0`（马上列出等的任务此刻的状态），之后 `hold=25`。看板那边有新告警、或等的任务都有了结果就回，
  否则挂着，相关文件（项目快照、全局快照、`projects.json`、被等的别的项目的快照）变了、或离上次判过 30 秒时再判一次，最多挂 25 秒（小于 TX 上 nginx 的 60 秒超时）。
- `--job` 批量输出：等待任务数 `≤ 5` 保持逐行打印；超过 5 个时，首轮与中间告警唤醒输出单行状态汇总（`X 排队、Y 运行、Z 成功…`）并仅逐行列出本轮状态变化或异常（`blocked`/`failed`/`missing`/`voided`）的任务；当单机或算力池共享并行车道窗口被不可自愈依赖（`failed`/`missing`/`cycle`）占满致 `0/par` 停摆时，后段被连带堵死的未跑任务亦判为 `blocked`；最终都有结果退出时，全成功只打汇总行，有非成功时打汇总并逐行列出全部非成功任务及日志位置。
- “报过没有”照旧记在看板上这个项目输出目录的 `.labmon/wait_state.json`（同一项目几个会话共用）；`--job` 的确认状态（见过它在跑、确认了几份快照……）在 `watch` 里，命令行每轮带回，看板不记会话、重启不丢。
- 请求号 `rid`：回话丢在半路时命令行带同一个号重试，看板 2 分钟内回上次那份，已记成报过的告警不会漏。同时挂着的最多 32 个，多了回 503、命令行退避；一个普通账号同时最多 8 个（`waits.ACCOUNT_SLOTS`），多了回 429，命令行打出原因、退出 3（先停掉用不着的会话里的 wait），管理员只受 32 个的限。
- 连不上看板退避重试、不退出：连续连不上超过 max(3×采集间隔, `stale_min`) + 1 分钟（`config.stale_limit`，与 `collector_stale` 同一门槛，按本地 monitor.toml）往 stderr 提示一次，接着按 `client.BACKOFF_MAX` 退避；请求号与 `watch` 照旧带着。连回来的那一轮多报一条 `server_back`（只给会话，写断了多久，提醒看 `labmon status`、`labmon check`；没过门槛的闪断不报），退出 1。连着满 1 小时（`__main__.WAIT_OFFLINE_MAX_S`）才以 `server_unreachable` 退出 1，消息写着马上重挂。
- 第一轮推配置就被看板拒（配置不对）照以前“配置错误”退出 3；之后各轮推不上当一条 `sync_error:` 报一次。
- 一个项目只让一个会话等（`waits._claim`）：命令行每轮带会话标识 `session`（`client.session_id`：`LABMON_SESSION`、`CLAUDE_CODE_SESSION_ID`、`CODEX_THREAD_ID` 依次取首个非空值，都没有时取跳过 shell、沙箱与命令包装后的第一个祖先进程，按主机名、PID、启动时刻算；只发 16 位哈希）。Windows 同样跳过 `labmon.exe`、`cmd.exe`、`powershell.exe`、`pwsh.exe` 等包装进程，共用同一宿主进程的终端视作同一会话。
  `wait_state.json` 的 `holder` 记着此刻等这个项目的会话；其他会话在领取告警前收到 409，命令行显示原因并退出 3。冲突不触发看板告警或手机推送。
  同一会话重挂、自动更新后、同时挂的 `wait` 与 `wait --job` 都是同一个标识，不挡。正在等的满 15 分钟（`waits.WAIT_GONE_S`，与快照 `wait_gone_since` 温和灰标同一门槛）没来就让出。
  同一会话内只留一个普通 `wait`（不带 `--job`）：命令行启动时生成实例标识 `wid`（断网重试保持不变，自动更新时通过 `WAIT_RESUME` 一并传递会话标识与 `wid`），`holder` 另记当前普通 `wait` 与已接替的旧 `wid`（`w`、`wt`、`old`）；新普通 `wait` 直接接替，旧的下一轮回 409「已由本会话的新 wait 接替」、退出 3，不领告警；`wait --job` 与不带 `wid` 的旧客户端不受影响、可并存。
  `labmon wait --take` 第一轮带 `take`，改由本会话等；原来那个正挂着的那次下一轮回 409「改由另一个会话等了」。不带 `session` 的（旧客户端）不挡也不占。

## 第一次用

1. 在看板服务主机运行 `labmon user person <人员名>`，再运行 `labmon user add <账号> --person <人员名> --admin`，记下设置码。
2. 打开 `http://127.0.0.1:8765/login?setup&name=<登录名>` → 登录页「用设置码激活」→ 登录名、设置码、新口令 → 进工作台（这个浏览器 30 天不用再登录）。
3. 部署脚本（`tools/deploy.py`）经 HTTP 核对看板，要一个 `deploy` 令牌（管理员的）：`labmon user token <你的名字> --scope deploy --name 部署 --out ~/.config/labmon/deploy.token`；环境变量 `LABMON_TOKEN` 优先。没有令牌、看板不认它时脚本不动手（退出码 2）。
4. 在「人员与账号（`#/people`）」先登记组内人员，再打开此人详情开通账号，把设置码交给这人。

## 问题报告

- `POST /api/report` 需要 `project` 作用域。JSON 字段 `title`（现象，最多 200 字）和 `evidence`（证据，最多 12000 字）必填，`kind`（可选问题分类：`bug` / `friction` / `idea`，缺省为空以兼容旧客户端与历史记录）、`project`、`host`、`occurred`（发生时刻，epoch 秒）可省略。报告人取登录身份，提交时间由看板记录。普通用户只能指定自己的项目和能看见的主机（含本人有权使用的算力池入口 `pool` / `pool:<id>`），24 小时内最多交 30 份（`records.REPORT_DAY`），多了回 429、写明多久后能再交；管理员不受限。成功回 201，含 `report_id` 及命令行输出。备用看板回 409 standby。
- 处置回执的状态只在 `records.REPORT_TRIAGE` 定义，看板、命令行与接口共用：没有回执算「待处理」；主线 `accepted`（已采纳，带公开单号）→ `fixed`（已修复）→ `deployed`（已部署）→ `closed`（已完成）；中途结束为 `duplicate`（重复）、`out_of_scope`（超出范围）、`wontfix`（暂不做）、`need_info`（待补充）。`fixed`、`deployed` 平时自动推进（下两条），管理员也能手工更正；`closed` 只由管理员标。
- `POST /api/report/triage` 需要管理员的 `reports` 作用域（`admin=True`，`admin` 令牌与管理员浏览器会话兼容），仅主节点可写（经 `_standby` 与 `lease.need` 保护，备用看板回 409 standby）。JSON 字段 `report_id`（目标报告编号）或 `report_ids`（一次标多份，1 到 200 个；先核对全部存在，缺一份回 404、一份不写）二选一，`status`（必填，上面 8 种之一）、`note`（可选一句话说明，最多 200 字，传空串可清空）、`issue`（可选关联公开 Issue 编号，正整数）。每份追加一条 `report_triage` 审计日志并返回 `{"rc":0,"out":"…","report_id":"R-…","report_ids":["R-…"],"triage":{"status":"…","by":"…","t":…},"reports_summary":{"pending":N,"total":M}}`。命令行复用同一接口：`labmon report triage <report_id>… <status> [--issue N] [--note "..."] [--token-file <报告令牌>]`，可给多个编号。`triage` 和 `report --list` 依次选用 `--token-file`、`LABMON_TOKEN`、`client.toml` 同目录的 `reports.token`。都没有时，`triage` 先找 `admin.token`，两者最终回退到 `client.token`。
- `POST /api/report/fixed` 需要管理员的 `reports` 作用域（总控的等待用，`admin` 也可），仅主节点。JSON 字段 `issues`：已关闭且为 completed 的公开单号列表。最新回执是 `accepted` 或 `duplicate`、关联单号在列表里的报告推进为 `fixed`；只回 `{"rc":0,"advanced":N,"pending":N,"stale":N}`，不回报告编号。重复调用不重复写，同时监听 Issue 和报告时每轮都交一次全部已关闭单号（报告可能事后才关联到早已关闭的单）。命令行：`labmon report fixed <单号…> --token-file <报告令牌>`（仅监听报告时，合并关单后按需手动执行）。
- `POST /api/report/deployed` 需要管理员的 `deploy` 作用域、只在内网入口，仅主节点。JSON 字段 `before`（epoch 秒）：部署脚本在服务核对通过后传入它拉代码之前的服务端时刻，最新回执是 `fixed`、标为已修复的时刻不晚于 `before` 的报告推进为 `deployed`并保留处置事件。项目仍登记时经 `records.tell(quiet=True)` 写入会话提示，不发个人推送。返回推进数 `advanced`、未分诊数 `pending` 及其中超过 2 天的份数 `stale`。`unhandled` 仅列 `status == ""` 的报告，每项只有 `report_id`、`reporter`、提交时间 `t`（epoch 秒），不含正文。
- `/overview.json` 经 `users.view()` 按当前查看者透出轻量 `reports_summary: {"pending": N, "total": M}`（管理员统计全站报告，普通用户经 `users.can_see_report` 严格仅统计本人提交的报告，绝不泄露全局或他人数量；缓存版本联动 `store.events_sig()`，提交与处置后实时生效）。`/records.json` 支持一等主视图 `view=report`（兼容旧 `cat=report`）与待处理子筛选 `pending=1`。管理员可在「记录 → 问题报告」或通过总览轻提示直达 `#/log?view=report&pending=1` 查原文、看分类徽标并在线「处置 / 改处置」；普通用户仅见本人提交的报告及最新处置回执。记录保留一年，随冷备保存。报告里的文字用于核实问题，提交前去掉口令、令牌及其他秘密。
- `GET /api/reports` 需要管理员的 `reports` 作用域，回 `{"reports":[{"report_id":"R-…","reporter":"账号","t":1794551400,"status":""}]}`（`status` 为无敏感信息的处置状态枚举，取值同 `records.REPORT_TRIAGE`，空串表示待处理）。`reports` 作用域严格隔离在问题报告领域（不含 `read`）：只可读报告元数据、经 `POST /api/report/triage` 写入分诊回执及经 `POST /api/report/fixed` 按已关闭单号推进已修复，看不到报告原文、不具备任何平台操作/账号管理/部署等高危权限，可长期用于开发总控；`admin` 令牌也可访问。备用看板回 409 standby。

总控的等待用已安装的 `labmon`，沿用本机的 `client.toml`。在看板以服务账号为维护者生成独立令牌，例如 `labmon user token <管理员> --scope reports --name 等待 --out ~/.config/labmon/reports.token`，或从「我的账号」生成同作用域的令牌。在总控所在电脑保存为权限 600 的 `~/.config/labmon/reports.token`，然后在仓库主 checkout 运行 `python3 -I tools/issue_watch.py wait --reports-token ~/.config/labmon/reports.token`。可用 `labmon report --list --token-file ~/.config/labmon/reports.token` 核对配置：退出码 0 成功；4 是令牌不认（看板回 401 无效、过期或吊销，403 作用域不够）或令牌文件读不了；3 是连不上看板或看板别的拒绝（如备用看板），原因都打在标准错误。等待遇到 4 不重试、以退出码 3 退出，说明原因与上面这条重建命令；令牌由维护者重建后再挂。不传 `--reports-token` 时只查 GitHub Issue。传令牌并加 `--reports-only` 时只监听看板报告与漏分诊催办。两种单独监听模式都不自动推进已修复。

### 管理员公网平台操作

账号详情「公网平台操作」可按管理员开启或关闭，设置本身从内网入口修改（POST `/api/users/public-ops`，`name`、布尔 `enabled`）。本机也可执行 `labmon user public-ops <账号> on|off`。其余账号默认关闭；降为普通用户会清除此许可，再升管理员仍需重新开启。旧会话及令牌下一次请求生效，令牌仍需 admin 作用域。公网获准操作包括续租、探测、开关机、换人、保活、借还；代码部署、worker代码推送、池管理与未登记作业登记/纳管（`POST /api/fleet/register`、`POST /api/fleet/adopt`）仍沿原入口限制，只在内网入口开放。维护者部署时按生产实际账号启用，不在代码中按名字自动赋权。

### 账号「连服务器 SSH」管理员开关

管理固定 SSH 私钥配发开关（仅内网管理员 `admin=True, lan=True`，记入 `config` 审计）：`POST /api/users/add` 可选布尔 `ssh_setup`（默认 `false`），`POST /api/users/ssh-setup` 传 `{"name", "enabled"}`，本机命令行支持 `labmon user add ... --ssh-setup` 与 `labmon user ssh-setup <账号> on|off`。`ssh_setup = false` 时 `GET /api/me` 返回 `ssh_setup: false, ssh_hosts: []`；`true` 时按权限下发 `ssh_hosts`（页面引导与接入步骤见 [onboarding.md](onboarding.md)）。

### 推模式临时主机与个人 Colab 额度（#213、#281）

面向 Google Colab 等无 SSH 入口、无实验室共享盘的短生命周期 GPU / TPU / CPU 实例。采用纯推模式监控上报，不另起远程队列调度、文件同步或源码版本服务，也绝不托管个人 Google OAuth 凭据。

- **在线实例水位**。同池成员可读 `/overview.json` 中 `colab_pools[].warm_cards[].metrics` 和 `manual_online[].metrics`。每张卡仅含 `gpus[].used/total`（MiB）、`util`（百分比），实例另含 `cpu_used/cpu_total`（核）与 `mem_used/mem_total`（GiB）。未知数值为 `null`，无有效上报时整个 `metrics` 为 `null`。在线卡仍绑定项目时，池主可只读查看主机和 `/api/host/<id>/series.json`。主副槽成员按本人绑定项目查看，普通未占槽成员只看池内水位。主机抽屉与 `/records.json?host=<id>` 仍按项目权限过滤明细，池主身份不授予他人项目操作权。
- **在线实例卡片**。总览、`warm_cards` 和 `manual_online` 的 `cu_rate` 优先使用实例实测，缺失时按同型号查池内观测和账本，再查近 30 天的用量实测。完整型号与简称共用计费键，保留卡数和高内存档。没有观测时单价为 `null`，展示估价不写回实例或用量。
- **临时 Agent 释卡**。主动停止先排空用量、事件和日志，再经 `ephemeral_meta` 发送 `closing=true, released=false`，进入 `releasing`。此时拒绝同名重注册与默认清理（含项目删除保留记录），保留告警和仅限收尾同步的令牌权限，原过期时间不变。手工模式仅在 `unassign()` 成功后再报 `released=true`；若 `unassign()` 失败或确认回执未送达而滞留 `releasing`，核实对应会话已停后可执行 `labmon colab cleanup <id> --confirm-released --instance-id <inst>`（`POST /api/ephemeral/cleanup` 带 `confirm_released: true` 与匹配的 `instance_id`）吊销旧令牌、确认释卡并解除同名占用（所有携带 `instance_id` 的定向清理均先校验实例身份）。托管模式由 `LABMON_MANAGED_RELEASE=1` 启用，已排空实例须由供给侧确认对应会话 `colab stop` 成功后调用 `ephemeral.confirm_managed_release`；若排空失败退出，供给侧可显式传 `force_undrained=True` 或人工核实后按 `instance_id` 清理恢复；托管池供给侧确认实例已停机、被回收或消失时传 `pool_id` 与 `provider_stopped=True`，会按 `(host_id, instance_id, pool_id)` 精确核对，将仍为 `online` 或未确认 `down` 的对应临时实例立即退役、剥离 `running` 任务、吊销令牌、清理 Agent 通道并唤醒工作台刷新。排空失败、停止 worker 失败、失联或交棒超时均不能证明已停费。兼容旧版直接发送已释放的关闭心跳。预注册回滚及中断退出可通过 `release_pending=false` 关闭通道，保留未释放标记。
- **任务尝试**。快照 `jobs[]` 与用量记录可带 `attempt_id`，推模式为最多 128 字符的字符串。`JobWatch` 见到活动任务后保存该标识，只认本次终态。旧记录可省略，`unknown` 继续等待，不能满足 `afterany`。
- **下载最薄兜底客户端**：`GET /api/client/ephemeral.py`（`read` 作用域，与 `install.sh` 同属免租约只读静态分发），返回动态内嵌同源 `labmon/worker/pure.py`（仅用于单点复用 `detect_started_at`）的单文件 `labmon_ephemeral.py`（Python 3.8+ 纯标准库，仅保留单进程兜底）：包含 `attach --pid <PID> [--log <PATH>]` 零中断补挂（Linux 校验 `/proc/<pid>/stat` 启动时钟与非僵尸态防 PID 复用，可选 `--log` 从同目录的 `<日志名>.labmon-tail.json` 恢复阶段、进度和完整行偏移，按设备号、inode 和文件长度校验。首次或失效时取末尾 32 KiB，跳过区间只查首尾各 64 KiB，窗口外标记可能遗漏。目录不可写时跳过保存，远程 `stop` 仅定向终止目标进程或其独立进程组不误杀宿主；非子进程无法获取真实退出码，目标自然退出后按监控收尾上报 `rc=0`）、Notebook 单任务上下文管理器 `track()`（支持 `phase`、`fail_grace`、`unassign`/`unassign_delay`、`stop_requested`、`remaining_seconds()`）以及 `unassign_runtime` / `launch_detached` / `launch_check` / `relay_probe` / `relay_signal` 胶水。Colab 新任务统一向托管池排队。
- **上报心跳与任务状态**：`POST /api/ephemeral/push`（`project` 作用域，`Authorization: Bearer <令牌>`，公网/内网入口均可用，备用看板回 409 `standby`）。
  - 请求体须为 JSON 对象，上限 **128 KiB**（超限回 413）：
    ```jsonc
    {
      "host_id": "colab-t4-01",        // 仅允许 [A-Za-z0-9._-]，最长 64 字符，不可与 hosts.toml 重名
      "label": "Colab T4 #1",          // 可选，最长 60 字符
      "instance_id": "inst-a1b2c3",    // 实例唯一标识（换实例即换 id），最长 64 字符
      "project": "proj-a",             // 须为已登记且未归档项目，且调用者有写权限
      "ttl_s": 180,                    // 心跳超时期限（秒），服务端钳制在 90–600
      "client_t": 1793776260.0,        // 可选，客户端时钟，用于对齐任务时间戳偏移
      "started_at": 1793772000.0,      // 可选，实例启动时刻（用于显示「已跑 Xh / 24h」，同 instance_id 锚定）
      "accel": "T4",                   // 可选，硬件规格标签（如 T4 / A100 / TPU v6e-1 / CPU，最长 32 字符）
      "cu_rate": 1.96,                 // 可选，估算 CU/hr 消耗速率
      "closing": false,                // true 表示优雅退出，立即标 down 且不报 host_down
      "phase": "running",              // 可选，实例当前阶段：provisioning（抢卡中）/ staging（准备中）/ running（运行中）/ postprocess（收尾中，20 分钟硬上限内豁免 gpu_idle，超时立即恢复告警）/ grace（保修中，仅由有效 grace_until 派生），缺省按 running；非 running 阶段暂停 noprogress 告警与 ETA 推演（保留 log_silent）；C4 统一 worker（labmon_agent.py）与最薄推模式共用 worker.pure 唯一解析任务日志行首 PHASE 行并透传
      "grace_until": 1793777160.0,     // 可选，失败热停保修截止 Unix 时间戳；仅当 closing=false 且任务已 failed（无 running）时生效，经 client_t 偏移校准，终态/重跑/超时自动清空
      "released": true,                // 可选，closing=true 时标记已正常释放（与心跳超时「已离线」区分）
      "release_reason": "任务完成并释放（--unassign）", // 可选，释放说明（最长 120 字符）
      "gpus": [{"index": 0, "name": "Tesla T4", "mem_used": 8192, "mem_total": 15360, "util": 88, "m10": 86.0, "h1": 84.0, "cov": 1800}], // m10/h1/cov 为客户端 10s 滑窗可选字段，缺省时服务端置 None/0
      "cpu_pct": 42.0, "cpu_count": 2, // 优先读容器 cgroup v2/v1 配额（支持小数核）
      "mem": {"used_gb": 5.4, "limit_gb": 12.7}, // 优先读容器 cgroup v2/v1 限额与工作集
      "storage": [                     // 可选，最多 4 项，仅 os.statvfs 元数据，绝不写入 disk.py
        {"path": "/content/drive/MyDrive", "label": "Google Drive", "kind": "cloud", "total_gb": 15.0, "avail_gb": 12.4},
        {"path": "/content", "label": "Colab 本地盘", "kind": "local", "total_gb": 78.2, "avail_gb": 52.0}
      ],
      "jobs": [{                       // 推模式单任务（status 仅允许 running / done / failed；排队队列统一走 托管池）
        "id": "colab_s1", "attempt_id": "trial-a", "status": "running", "gpus": [0],
        "start_ts": 1793774460.0, "end_ts": null, "rc": null, "est_min": 90.0,
        "progress": [30, 100], "last_line": "PROGRESS 30/100 loss=0.42", // 计费实例步进不豁免 gpu_idle，窗口内有步进时提示排查 CPU 回退或 I/O 等待
        "util_mean": 85.0, "vram_peak": 9216.0, "vram_card_peak": 9216.0, "ram_peak": 6.1, // 可选运行期累计均值与峰值（含多卡单卡最重峰值 vram_card_peak，finish 时冻结，防退出后 0.0 覆盖）
        "phase": "running",            // 可选，只对 running 行有意义（取值同顶层 phase，grace 不认），不带的随顶层 phase
        "artifact_dir": "/content/drive/MyDrive/labmon/projects/proj-a/runs/colab_s1"   // 可选，最长 256 字符
      }]
    }
    ```
  - **配额与限流**：单项目最多 **5 台**同时在线临时主机（超限回 429）；同一 `host_id` 两次上报至少间隔 **5 秒**（超限回 429，`closing: true`、包含任务终态跃迁、`running` 集合或阶段变化、`phase` 阶段切换或 `grace_until` 变更的心跳放行）；跨项目抢占在线 `host_id` 回 409；项目已归档回 409。
  - **响应**：`{"ok": true, "server_t": ..., "host_id": "...", "next_s": 30, "warnings": ["duplicate_job:<job_id>"], "project": "..."}`（若当前在线 `instance_id` 已被下发远程停止，另带 `"action": "stop"`）。当同项目存在 ≥ 2 台在线临时实例同时上报相同 `job_id` 为 `running` 时返回 `warnings`，并在项目快照中生成 `ephemeral_dup:` 告警。
  - **心跳单向远程安全停机**：`POST /api/ephemeral/<host_id>/stop`（`project` 作用域或浏览器会话，走 `lease.need`，普通用户对不存在或含他人项目的实例统一回 403 防枚举，已离线回 409；管理员不存在回 404）。在 `ephemeral/<host_id>.json` 记录 `want_stop: true`、`stop_by`、`stop_at` 并记入事件日志；临时 Agent 模式经长轮询通道秒级触发，推模式在下次同 `instance_id` 的心跳响应返回 `"action": "stop"`，客户端收到后触发优雅终止链路并自动尝试 `google.colab.runtime.unassign()` 释放实例止损；上报 `closing: true` 或换新 `instance_id` 时自动清除 `want_stop`。
  - **受权清理已结束记录**：`POST /api/ephemeral/cleanup`（`project` 作用域或浏览器会话，上限 8 KiB，走 `lease.need`）。请求体可传 `{"host_id": "<id>"}` 清理单台，或 `{"project": "<pid>"}` / `{}` 批量清理当前账号有权清理的已结束（已释放或已离线）临时主机；普通用户按所属项目校验 `users.need_project`（无权 403），活跃在线实例拦截不删（单台回 409、批量跳过），删除 `ephemeral/<id>.json` 与 `series/<id>.jsonl` 并明确保留内置 SQLite `usage` 表中的 30 天用量历史。本机 CLI 可用 `labmon colab cleanup [<host_id>] [--project <pid>] [--all]` 复用同一接口。
  - **Colab 开卡与收尾**。`labmon colab launch` 的 worker、attach、裸命令入口均以退出码 2 提示迁移。池主执行 `labmon update` 和 `labmon colab host install --pool colab:<你的账号>`，再用 `labmon queue new colab:<你的账号> jobs.txt` 建队列或 `labmon queue add colab:<你的账号> jobs.txt` 追加。独立于最低版本检查（426），注册限制不影响旧实例心跳、日志、保活、停止与清理。
  - **纯内网看板本机侧中继上报**：当看板仅部署在内网、未配置公网或海外边缘 `ephemeral_urls` 时，无需把 `LABMON_TOKEN` 下发到海外实例，可直接在本机执行 `labmon colab relay --project <id> --job <id> [--pid <PID>] [--log <PATH>] [--colab-config <PATH>] [--colab-auth <oauth2|adc>] [-s <SESSION>] [--stop-vm]`（`labmon/colab_relay.py`；`--project`、`--job`、`--phase`、`--grace`、`--drive-root`、`--pid`、`--log` 等与 `attach` 同一套参数定义）。中继每个 `--interval`（默认 30 秒）通过受管控制内核探测一次（`--probe-timeout` 默认 30 秒，首轮探活至少 45 秒，受管执行不自动重放；未显式传 `--ttl` 时由 `resolve_ttl_s` 按 `--interval` 与 `--probe-timeout` 自动保底 `max(180, min(600, ceil(3 * (interval + probe_timeout) + 30)))`，显式传 `--ttl` 时仍尊重用户值），经 stdin 把 `labmon_ephemeral.py` 里现成的采样、进程核对与日志增量读取函数（`relay_probe`，约 22 KB）送进远端 Jupyter kernel 跑一遍（每个远端入口只送它用到的那部分函数）；一轮新增日志超过 64 KiB 时只带回末尾 64 KiB，另从截掉的前段里带回最后一条 `PHASE` 行与最后一条 `PROGRESS` 行，只出现一次的阶段切换不丢（前提：远端训练须脱离 kernel 启动，避免同步占用 kernel 导致 `exec` 排队超时）；首轮同 `attach` 核对云盘挂载与目标进程，明确核对不过立即退出（退出码 2，不重试）；同时随首轮探活顺带读取远端内核 `/proc/sys/kernel/random/boot_id`，在同时具备 `boot_id` 与目标进程 `(pid, starttime)` 时派生稳定 `instance_id`（`boot-<boot_id>-p<pid>-<starttime>`，支持显式 `--instance-id` 覆盖；未传 `--pid` 或读不到 `boot_id`/`starttime` 时回退随机 ID），同台未重启 VM 重连同一在跑进程复用同一 `instance_id` 不把在跑任务误结转为 `failed`，切换新进程、重跑任务或重启/新开 VM 均自然获得新 `instance_id`。取回的结果交给同一个 `EphemeralTracker` 拼装标准 `POST /api/ephemeral/push` 载荷，经 `client.call` 内网直连上报（`client.toml` 的各入口交给 tracker 轮换，心跳墙钟上限同 `attach`，都走 `EphemeralTracker.heartbeat`），与 `labmon_ephemeral.py attach` 的载荷、进度解析与收尾完全一致。收到 `action: "stop"` 时经 `colab exec` 调远端 `relay_signal`（与 `attach` 同一套：核对启动时钟，只对独立进程组首进程 `killpg`，先 `SIGTERM` 等 `--grace` 再 `SIGKILL`），补拉一次日志增量再上报终态，之后一律在本机执行 `colab [--config <PATH>] [--auth <MODE>] stop [-s <SESSION>]` 释放实例（同 Colab 内客户端收到远程停止即释放）；`--stop-vm` 另让目标自然退出后也释放（相当于 `attach --unassign`）。`colab relay` 仅用于无法走公网推模式的轻量单进程附着，受限于非子进程无退出码且遵循单执行器原则，不提供 `--stop-vm-on-success` 或原地热切新 PID（多任务请投给托管 Colab 池）。本机离线等待恢复，会话已回收即退出。其他远端连续探测失败达到 `--max-probe-fails`（默认 10 次）时退出（退出码 3，不伪造 `closing`，交由看板按 `ttl_s` 告警）；本机 Ctrl+C 只脱离中继（哪怕同一轮刚探到目标退出，也不收尾、不释放）。绝不做文件传输/环境管理，绝不向远端传递看板令牌。
  - **超时结转、生命周期事件与清理**：在线超过有效截止（普通运行中为 `max(last_seen, RUNNING["started"]) + ttl_s`；临时 Agent 无 `running` 且处于 `--keep-vm` 交棒待命期时按 `handover_until` 延长至最多 1 小时）自动标 `down`：若存在残留 `running` 任务，标 `released: false`、结转为 `failed`（`rc=-1`），复用 `overview._keep_usage` 写入内置 SQLite `usage` 表（顺手补记可选 `accel` 与 `cu_rate`，向后兼容历史行）、写 `host_down` 事件（携带 `ephemeral: true`、`instance_id`）并生成 `host_down:<host_id>:<instance_id>` 告警（`to="both"`）；若确认正常释放关机（`closing: true` 且 `released: true`、无中断任务），补记轻量 `ephemeral_closed` 事件（`ephemeral: true`、`instance_id`）；恢复上线或新实例复用同名 `host_id` 上线写 `host_up`（携带 `ephemeral: true`、`instance_id`、`same_inst`），项目采集按 `host_id` 从 `usage` 表回填 `hide_done_hours` 窗口内历史 `done` 任务以对齐时间线；交棒超时标为未确认释放，`releasing` 持续告警并跳过自动清理。其余已结束实例统一在近期历史保留 7 天，满 7 天自动隐藏并清理状态文件与 `series`，保留 30 天用量历史。
  - **24h 参考上限、临期预警与客户端剩余时间辅助**：服务端统一以 `ephemeral.MAX_RUN_HOURS = 24.0` 与 `ephemeral.ttl_end(started_at)` 为在线临时主机计算参考释放时刻 `ttl_end`（写入全局与项目快照 `hosts[].ttl_end`，离线或已释放为 `null`）；项目页与工作台时间线经 `expiryOf`/`expiryLine` 统一绘制唯一到期截止线；在线且未释放实例连续运行满 22h 或在跑任务预计结束明显越过 24h 线（> 15 分钟）时，生成 `host_expiring:<host_id>:<instance_id>` 告警（`to="both"`）；客户端 `labmon_ephemeral.py` 提供模块级 `remaining_seconds(started_at=None, max_hours=24.0, now=None)` 与 `EphemeralTracker.remaining_seconds(max_hours=24.0, now=None)` 供循环脚本在开新任务前检查剩余窗口。
  - **近期用量汇总**：`GET /api/ephemeral/usage?days=7|30`（`read` 作用域，缺省 `days=7`，其他值回 400）。合并近 `days` 天（按本地自然日分桶）内 SQLite `usage` 表中 `queue == "ephemeral"` 的历史行与当前在线临时主机的 `running` 任务（跨天按每日交集切分）；普通用户严格按 `users.access(who).projects` 过滤，绝不泄露他人临时主机数据。返回 `{days, since, until, total_hours, total_gpu_hours, total_cu, unrated_hours, jobs_done, jobs_failed, jobs_running, daily: [{date, label, gpu_hours, cu, unrated_hours, jobs}], specs: [{spec, accel, hours, gpu_hours, cu, unrated_hours, jobs_done, jobs_failed, jobs_running, online, last_active, projects: [{id, hours, gpu_hours, cu, unrated_hours, jobs}]}]}`；历史无 `cu_rate` 的行单独累计到 `unrated_hours`，绝不瞎估 CU。明细按规格（`ephemeral.spec_of`：`accel`，实例内存上限 ≥ 40 GiB 时加「 高内存」，空为「未知规格」）分组，不按实例名：`hours` 与 `cu` 按同一实例同一项目的运行区间并集算（并发任务不重复计），`online` 是此刻在线的这种规格台数；早期不含 `mem_gb` 的历史用量行，若同一 `accel` 在窗口内报了内存的行全是高内存则并入高内存组，否则归不带后缀的组。按 CU、时长从多到少排。
- **个人 Colab 额度摘要、统一 Colab 池与本机同步**：统一持久化于 `<state_root>/labmon.db`（Schema v5 `colab_pools` 与 `colab_cu_ledger`，绝不写入 `hosts.toml`；主节点自动将历史 `ephemeral/users/<user>.json` 按源指纹幂等迁入对应 1 人池 `colab:<user>` 并改名 `*.migrated`，备机只读不触发升级）。
  - `GET /api/ephemeral/colab`（`read` 作用域）：读取当前登录用户本人 1 人/共享池的 `{balance, rate, active, updated, expire_at, subscription, last_ended_at, active_at, over_since, over_project, drive, drive_summary, sync_stale, lots, next_lot, pre_open}`（`GET /api/me` 同样带 `colab` 字段；历史落盘 JSON 中可能残留的 `enabled` 字段读取时安全忽略；`subscription` 为可选月度订阅配置 `{grant_day: 1–31, monthly_cu: >0 | null, start_date: YYYY-MM-DD | null, expiry_mode?: "90d" | "monthly"}` 或 `null`（缺省及历史未写 `expiry_mode` 的记录默认按 `"monthly"` 处理，`monthly_cu` 可留空；显式 `"90d"` 时 `monthly_cu` 必填）；`last_ended_at` 为只读派生字段，记录归属该用户的已结束 Colab 实例最大结束时间戳，在释机、心跳超时或清理时单调持久化并在无锁读路径合并现存记录，绝不擅自归零落盘 `rate`/`active`，供前端弱化过期快照；`sync_stale` 为只读派生字段，快照过时时是 `{reason: "ended"|"age", age_s}`、否则 `null`，判定唯一在 `colab_pool.quota.colab_sync_stale`。每次接受新活跃样本时，`active`、采样时刻 `active_at`、首次偏高时刻 `over_since` 和挂靠项目 `over_project` 一起更新。活跃数不再偏高时清空后两项。旧样本、同刻重放和只同步余额或速率的请求都不改这四项。只有新活跃样本会唤醒挂靠项目重采；`drive` 是本机纯 Python Drive v3 读到的 Drive 账号额度与脱敏占用分布 `{remote, total_gb, used_gb, trash_gb, free_gb, at, scan?, history?}`（GiB，`at` 是看板收到的时刻；`trash_gb` 读自 Drive API `storageQuota.usageInDriveTrash`；`scan` 为本机内存脱敏聚合结果 `{at, scope: "full"|"labmon_only", projects: {<proj>: gb}, shared: {datasets, weights, envs, cache, tmp-transfer}, other_drive_gb, trashed_gb, project_dirs?, shared_dirs?}`（`full` 仅见于历史快照，目录见 [Drive 分区](#drive-分区)）；临时 Agent 同步载荷 `ephemeral_meta.drive_sync` 可上报 `{stage, observed_token?, committed_token?, last_gen?, run_id?, err_kind?, final_ok?, updated_at?}` 或 `null` 清空，启用 `--ckpt-dir` 时仅当 `stage=="ok"`、当前 `observed_token` 已提交且本次运行 `run_id` 的 `final_ok==true` 才放行自动释卡；`history` 为服务端维护的近 30 天走势点 `[{t, used_gb, trash_gb, free_gb, total_gb}]`，最多 200 点），没推过为 `null`；`lots` 是 CU 各批 `[{cu, exp, exp_date, pre, sub?, grant_date?, expiry_mode?}]`（按 FIFO 先用顺序，已到期的不列）、`next_lot` 是其中最近到期的一批、`pre_open` 表示账里还有来源不明的记账前/超额余额，均为只读派生）。CU 到期日由 `colab_pool.quota.colab_lots` 按余额采样时刻推算。发放日不早于 `start_date`，短月对齐月末。默认 `"monthly"`（响应与紧凑落盘仅在原字段缺失时省略，显式 `"monthly"` / `"90d"` 均原样保留）只分配当期订阅额度（未填 `monthly_cu` 时整份余额按当期处理），下次发放日当地零点到期（批内附 `expiry_mode: "monthly"`），当天新采样归新一期；超额部分沿用 `ledger` / `expire_at`，加量包保留原到期日。显式 `"90d"` 按发放日加 90 天，到期日当天可用，余额从最新批往回分配。未配置订阅时沿用原批次账（`colab_pool.quota._ledger_apply`：两次同步之间余额上升超过 1 CU `CU_GRANT_TOL` 记一批发放，时刻取中点、发放 + 90 天到期，开始记账前已有的余额用手填 `expire_at`）。
  - 按月重置且已配置 `monthly_cu` 的池在发放日及随后 3 个自然日内，若新余额不超过月额度且降幅严格超过 5 CU、月额度的 10% 和区间估算消耗的 3 倍（三者取最大值，消耗按两端较高速率乘时长估算），每期仅首次按清零处理。该次差额只记池事件（带 `host`），不计入 `external` 或其他消费，批次账按新余额重建。其余变化（含未填 `monthly_cu`）照常结算。
  - `POST /api/ephemeral/colab`（`project` 作用域或浏览器会话，上限 8 KiB，走 `lease.need`）：在 SQLite 写事务内按字段增量合并保存本人字段（余额与 Drive 摘要互不覆盖；维护独立单调余额采样基准 `balance_updated` 与 `metrics_updated`，拒绝乱序旧余额与旧指标样本回写基准，同时间重复样本幂等，FIFO 批次账与 `colab_cu_ledger` 按人整数守恒拆账共享同一有效余额变化；支持 `balance` 剩余 CU、`rate` 当前 CU/hr、`active` 活跃实例数、`expire_at` 记账前/超额余额的到期日（手填补录，接受 `YYYY-MM-DD` 或 Unix 时间戳）、`subscription` 个人月度订阅配置（默认 `"monthly"`，可仅填 `grant_day` 且 `monthly_cu` 可选；显式 `"90d"` 必填 `grant_day` 与 `monthly_cu`；后续按字段合并并保留既有 `expiry_mode`，非法或 `null` 的 `expiry_mode` 返回 400）或 `null` 清除（只改它不动 `updated` 与 `ledger`，本机也可用 `labmon colab subscription [--grant-day N [--monthly-cu X] [--start-date YYYY-MM-DD] | --clear]` 查看或设置）、`drive` Drive 额度对象或 `null`，以及可选池级 `drive_summary`）；响应的 `online_count` 只统计本次观测中归本账号计费的在线 Colab 实例。匹配实例的租约优先，其次看托管池、登记的个人池、项目主人、上报人。普通临时机即使在同一项目或使用同款 GPU，也不抵扣活跃数。只有新采样同时携带 `active == 1` 和正 `rate`，提交后仍为同一台唯一在线 Colab 实例，才补写空缺的 `cu_rate`。本机命令行可直接跑 `labmon colab sync [--colab-bin PATH] [--colab-config PATH] [--colab-auth <oauth2|adc>] [--dry-run] [--scan-drive] [--pool-root 根] [--pool-members 成员列表]` 自动调用 `colab usage` 解析并推送（本机已完成 `labmon colab drive-login` 时顺带经纯 Python Drive v3 `GET /about?fields=storageQuota,user(permissionId)` 推 `drive`，未登录静默跳过不阻塞 CU 同步；每次核对账号与实际根目录 ID，身份不明或根目录变化时不复用旧缓存。无有效缓存、`|live - last_live| >= 64 MiB`（`live = used - trashed`）且满冷却（默认 45 分钟，`LABMON_DRIVE_SCAN_COOL_S` 可配）或显式 `--scan-drive` 时触发 1 次纯 Python Drive v3 列表扫描并在本机内存脱敏聚合，仅查白名单目录并标 `scope="labmon_only"`，超过 30 秒或 50000 条仅沿用同一账号和目录的缓存；`labmon colab keepalive` 与 `labmon colab relay` 每 15 分钟顺带同步一次），若 `active > online_count` 则在终端追加一行提示引导用 `labmon_ephemeral.py attach` 补挂监控。
  - **严格按池成员隔离与自动展示**：全局快照本身不含任何人的 `my_colab` 与私有池明细；`users.view` 仅为当前登录用户注入本人 `my_colab` 与本人所属 `colab_pools`——从未用过 Colab 则 `my_colab` 为 `None`（总览自动隐藏）；池详情接口对非池主成员仅返回明确共享字段清单（余额、速率、活跃数、到期日、更新时间、`drive_summary.at` 与按人裁剪的 `drive_storage`），不暴露池主个人订阅/账单/Drive 全盘明细；普通成员看不到未加入的私人池，管理员可按需只读，总览（含项目车道、`quiet` 与 `compute.stale`）、项目快照（含告警、主机、车道、任务及无主项目按查看者共享白名单实时重建）与普通/任务等待（`labmon wait`）统一按查看者实时成员集合过滤并在撤权后即时收敛；Colab 独立一级页（`#/colab`，旧路由 `#/hosts/colab` 自动重定向）在池卡左栏资源水位框内置紧凑 `Drive` 空间行（点 `明细 →` 打开 `#/colab/drive/<pool_id>` 独立侧滑抽屉，右上角附「前往存储页 →」次入口跳往 `#/disk/drive/<pool_id>`）；共享盘「Google Drive」页签复用 `storageOverviewCard`/`storageBar` 展示池主、各成员、`shared/` 公共资产、离池残留目录与回收站占比条，并附直达官方回收站与一键复制本机 `labmon colab drive-cleanup` 命令——看板绝不托管个人 Google OAuth 凭据；删除账号前预检自有池未完成任务与活跃/释放中租约（有则拒绝删账号），通过后撤权其在其他池的成员与任务并清理空池定义，历史 `colab_attempts` 与 `colab_cu_ledger` 独立保留不级联销毁。另注：工作台「+ 新项目」按钮仅打开前端引导抽屉 `#/project/new` 复制 AI 登记提示词，**不提供**页面直接创建项目的后端写接口（项目登记仍唯一走 `PUT /api/project/<id>/config` / `labmon project push`）。

### Drive 分区

`/overview.json` 的 `colab_pools[]` 与池列表、详情共用只读字段 `drive_storage`。按 `pool_id` 区分各盘，标题用同项的 `label`、`owner`。`my_drive` 仍表示授权状态。`/api/disk/detail.json` 只返回实验室共享盘。

- `is_owner=true` 对应「我的 Google Drive」。无个人额度和池摘要时为 `null`，跳过虚拟空池。有数据时返回 `total_bytes`、`used_bytes`、`projects_bytes`、`members_bytes`、`shared_bytes`、`trash_bytes`、`other_bytes`、近 30 天 `history`（沿用 `drive.history` 的 GiB 点）、`space_low`、`projects` 和 `shared_dirs`。有成员或离池残留时附 `members: [{user, bytes, in_pool}]`。个人与池内同名目录合计。其他占用按已用减去前述各项，最低为零，缺已用时为 `null`。他人项目与子目录不进入响应。
- `is_owner=false` 对应「共享给我的池目录」。每池只返回 `projects`（本人）、`shared_dirs`（本池公共目录）、`space_low`（配额使用率四舍五入达到 85%，未知为假）。`drive_summary` 只保留 `at`。成员共享完成且采样目录 ID 与当前绑定一致时才显示项目。遇到重名目录、历史绑定冲突或撤权时隐藏明细，离池后该池不可见。
- 两组目录均为 `[{name, bytes, files, subdirs: [{name, bytes, files}]}]`。父目录统计全部文件，先合计个人与池内同名目录，再按字节降序保留前 20 个直接子目录。其余子目录和含分隔符等不安全名称的目录归入「其他」，文件数和字节数照计。旧快照缺明细时返回空列表。没有文件名、绝对路径或可展开的其他占用。

固定层按父目录 ID 和名称查询个人 `labmon/projects/<项目>`、池内 `users/<账号>/projects/<项目>`、`users/<账号>/incoming/` 及各自公共分类。投放区 `incoming_bytes` 是个人用量的子集，含保留的原件，不计入正式公共资源。池主可看分人和合计值，成员只看本人绑定目录的值。自定义池根须通过登录身份和绑定根目录 ID 校验，不能与个人统计子树重叠。公共区展示 `cache`、`datasets` 明细，`weights`、`envs` 及个人区的 `tmp-transfer` 合计为「其他」，不展示子目录。跳过快捷方式，不列举个人盘根。供给端通过心跳 `want_drive_targets` 按需取得 `drive_targets`。看板核对池主目录后，只提供与当前成员绑定及代次一致的任务交付根。自定义 `drive=` 目录只计入成员用量，重复或重叠路径只计一次。`--dry-run` 只打印个人项目、公共目录和成员总量。

池主删号后保留已撤销的目录身份。同名新账号若仍指向旧目录，`my_drive.error_code=binding_conflict`，按 `message` 提示备份移走旧绑定配置，用新池根运行 `drive-setup`。供给端核验新目录后，看板重建绑定并递增代次。旧尝试保留，旧交付链接不再返回。

上报时个人目录在 `drive.scan.{project_dirs,shared_dirs}`，池目录在 `drive_summary.by_user.<账号>.project_dirs` 和 `drive_summary.shared_dirs`（CLI 随 `drive.scan.pool_summary` 提交）。个人 `projects_bytes`、`shared_bytes` 与池内 `users_bytes` 独立保存。8 KiB 预算不足时先省略子目录，再按体积从小到大逐行裁剪，`drive_storage.truncated=true` 表示明细不全。传 `drive.scan=null` 清除旧明细，省略该字段沿用同一远端的旧采样。


### 出站 HTTPS Agent 主机通道

面向无入站 SSH 条件的常驻算力主机（包括管理员接入并可按 `users = [...]` 共享的实验室固定服务器，以及普通用户自助接入的个人 macOS/Windows/Linux 私有主机）。与 `transport = "ssh"` 共用唯一主机模型（`hosts.toml` + `labmon/worker/`），上层调度、推演、权限、算力范围与看板 UI 零重复实现。

- **独立受限主机令牌**：每台 `transport = "agent"` 主机由服务端颁发绑定单台 `host_id` 的受限令牌（前缀 `lma_`），仅在 `<state_root>/agent_tokens.json`（权限 `0600`，随冷备备份）存 SHA-256 哈希，明文只在新增、切换为 Agent 或轮换（`POST /api/hosts/external/<id>/token {"rotate": true}`）时返回一次，绝不落盘、不进日志；与 `users.py` 的用户会话/令牌彻底隔离（`lma_` 令牌访问任何普通/管理路由回 401，用户令牌访问 `/api/agent/*` 回 401）。
- **严格白名单控制面（零任意 Shell）**：服务端与零依赖客户端 `labmon/labmon_agent.py`（`GET /api/client/agent.py`）双向硬编码动作白名单 `ALLOWED_OPS`（`ping`、`probe_now`、`worker_start`、`worker_stop`、`worker_cmd`、`override`、`clear_overrides`、`clear_stopped`、`reset_hist`、`project_init`、`queue_ls`、`queue_add`、`queue_rm`、`queue_move`、`queue_par`、`queue_new`、`queue_kill`、`job_log`），所有子进程调用强制 `shell=False`，绝不接受或执行任意命令或远程脚本。客户端 `install/uninstall` 原生支持 macOS `launchd`、Linux `systemd --user` 与 Windows Task Scheduler（`labmon-agent-<hid>`，默认免提权 `AtLogOn` + 可选 `--at-startup` S4U，`pythonw.exe` 无窗启动、极薄稳定入口跨 `labmon update` 复用、`icacls` 加固 token 文件、`--log-file` 5 MiB 单份轮转落盘，全平台透传 `--python`/`--worker-home`）。
- **接入命令**：新增主机或轮换令牌时，`agent_guide` 提供以下字符串。macOS / Linux 用表中字段，Windows PowerShell 在命令字段前加 `win_`。保留换行和引号，命令可能含一次性主机令牌，禁止记录或缓存。

  | 场景 | 字段 | 用法 |
  |---|---|---|
  | 已装 CLI（首选） | `cli_install_cmd`、`cli_run_cmd` | `labmon agent install` 常驻安装，`labmon agent run` 前台运行 |
  | 未装 CLI | `download_install_cmd` | 先设置看板只读令牌 `LABMON_TOKEN`，命令会创建目录、下载独立脚本并安装 |
  | 已保存独立脚本 | `install_cmd`、`run_cmd` | 沿用原命令，脚本需在 `~/.local/share/labmon/labmon_agent.py` |

  三端共用 `download_path`（`/api/client/agent.py`，GET 需 read 权限）。下载用看板令牌，接入用 `LABMON_AGENT_TOKEN`。安装与更新见[部署说明](deploy.md#方式一出站-agent-常驻安装推荐)。

- **主备租约门禁**：所有 `/api/agent/*` 路由均经过主备租约校验，备用看板统一回 `409 {"standby": true, ...}`，客户端按配置的多入口列表自动切换主看板。
- **五个协议端点**：
  - `POST /api/agent/sync`（上限 16 MiB，支持 `Content-Encoding: gzip` 流式限额解压与两级哈希增量同步）：客户端每 15 秒上报本地 `status.json`、探针摘要（复用 `probe.py`）、`queues/*.json` 与增量 `events.jsonl`/`usage.jsonl`/`worker.log`（超过 64 KiB 自动 gzip 压缩，遇旧服务端 400/415 自动回退明文；连续 413 缩批至 16 KiB 仍超限时自动降级跳过 `probe` 保心跳）；状态已过 `worker_stale` 时另带 `worker_alive`（用 `labmon_worker.py ls` 核实 worker 进程在不在，至多 60 秒一次；看板据此分清「worker 慢」与「worker 不在」，慢的不自动拉起）。为少传没变的正文，支持两级增量（请求字段全部可选，与旧版 Agent/服务端双向兼容；哈希只用 `worker/pure.py` 的 `sync_content_hash`/`probe_hashes`，Agent 本机还没有 `worker/pure.py` 或服务端没回过哈希时照旧全量发送）：
    - **Level 1 整份哈希跳过**：`status` 哈希含 `t`（防 `STALE_S` 误判，所以只在 worker 停着、状态文件不再刷新时命中）；`probe` 整份哈希不含顶层采集时刻 `t`，由顶层其余字段与各清单哈希合成（每条清单正文只序列化一次）。与上次服务端确认值一致时传 `status_unchanged: true, status_sha` 或 `probe_unchanged: true, probe_sha, probe_t` 跳过对应正文；服务端复用上次落盘（按 `probe_t` 刷新 `probe["t"]`）。整份状态与日志/事件/用量都没变时，`HEARTBEAT_PERSIST_S = 45` 秒内不重写落盘，只在内存里叠加最新心跳时刻（受 `file_sig` 守卫）。
    - **Level 2 清单级增量**：`probe` 变了但部分清单没变时，传 `probe_delta: true`、`probe`（顶层指标 + 只含变动/新增清单正文）、`probe_unchanged_queues: {queue_key: sha256}` 与合并后期望整份哈希 `probe_sha`；服务端合并后的键集严格等于 `probe.queues ∪ probe_unchanged_queues`（删掉的清单自然剔除），未变清单沿用落盘里已核对的哈希，只对变动清单算哈希，再核对整份哈希；合并后的 `probe` 也不得超过 `SYNC_MAX_BYTES`（16 MiB），超了拒收并要求全量。
    - **响应确认与补发**：响应除下发 `sched.json`/`eta.json`/`returned.json`/`hist_shared.json`/`deps_board.json`、`probe_specs`、主机软上限配置（`cpu_quota`/`mem_quota_gb`/`vram_quota_gb`/`mps_vram_gb`/`allow_shared_gpu`）、期望 `worker_bundle_sha` 与待执行指令外，另回 `status_sha`、`probe_sha`、`probe_queue_shas`、`need_full_status`、`need_full_probe`。服务端只信任本进程写下的落盘摘要（`file_sig` 一致），文件被外部改写或服务端重启后按正文重算；重启后首次收到增量/跳过、落盘缺失、清单基线缺失、缺 `status_sha`/`probe_sha` 或哈希失配时回 `need_full_*: true`（这一轮保留原落盘不清空），客户端清掉对应确认并立即全量补发。确认基线绑定实际回响应的那个入口：增量体只发给它、不随长轮询线程轮转；它没回 200（409 `standby`、网络错误等）就清掉确认，从下一个入口发全量。看板回退到不认这些字段的旧版本时，Agent 下一轮会因响应里没有哈希自动改回全量，之前那一轮的增量体会被旧版当作没有 `status`/部分 `probe` 写下（最多一轮）。临时 Agent 可在首份状态前用 `ephemeral_meta.gpus` 上报与注册相同的卡表，仅供展示。收到 `status=null` 且带 `status_error` 时，服务端保留上次状态与原时间戳，清除哈希确认，等下一次心跳全量补报。明确停止或 `worker_alive=false` 时不保留。离线恢复、首次探针、增量事件/用量和非指标状态跃迁按 `agent.sync_wakes` 唤醒相应采集线程。GPU 首次就绪或卡数变化唤醒总览，利用率变化不触发。超过 `AGENT_STALE_S = 90` 秒未同步判定为心跳超时（离线）。
  - `GET /api/agent/poll?timeout=25&put_sig=<sig>`：轻量长轮询，看板有控制指令或下发文件更新时立即唤醒客户端，保证网页与 CLI 控制低延迟送达。
  - `POST /api/agent/ack`（上限 512 KiB，支持 `Content-Encoding: gzip` 流式限额解压）：回报单条白名单指令的结构化结果，唤醒看板侧同步等待的 API/CLI 调用。
  - `GET /api/agent/source` 仅供常驻 Agent 更新。客户端在 `sync` 的 `meta` 上报 `agent_sha`、`agent_update_protocol: 1` 与 `agent_update_enabled`。主节点向已开启更新的兼容客户端返回 `agent_sha`、`agent_size` 和协议号。缺少这些字段时照常同步。`agent_ver` 仍表示原有协议能力。
    - 向本轮同步成功的 HTTPS 入口发送 `X-Labmon-Agent-Update: 1`、`X-Labmon-Agent-SHA256` 和 `Accept-Encoding: identity`。仅接受 200，禁止重定向。响应为不压缩的 `application/octet-stream`，禁止缓存。心跳、响应头和正文的长度与完整 SHA-256 必须一致。`HEAD` 复核身份与版本。
    - 参数或协议错误回 400，临时身份回 403，主资格未确认回 409，版本已变回 412，部署源码不可用回 503。初装和更新均从运行中的已提交版本组装。更新失败不改变 worker 的 426 退避与待升级提示。
  - `GET /api/agent/bundle`：复用 `workerctl.worker_bundle()` 与 `committed("probe.py")` 返回当前 `main` 已提交版本的压缩包与 SHA-256，供客户端原子更新本地 `labmon_worker.py`、`worker/`、`ka.sh` 与 `probe.py`。支持递归安装的 Agent 发送 `X-Labmon-Worker-Tree: 1`。包内有子目录且缺少该声明时返回 426，保留旧 worker。
    - 首次 426 按主机和 Agent 身份记日志，10 分钟内抑制重复日志，窗口后再次命中时汇总次数。期间 `sync` 省略 `worker_bundle_sha`，心跳、状态、文件、探针、命令和回执照常。到期重新下发摘要。
    - `/api/hosts` 的 `agent.upgrade_required` 和 `agent.upgrade_reason` 标明待升级状态和原因。带上述请求头拉包或在 `sync` 上报 `meta.worker_tree: true` 即可清除提示。安装版本仍以 Agent 上报的 `worker_sha` 为准。
- **远端只读队列的等待时间**。`GET /api/queue/ls` 每个主机或共享目录分组、`GET /api/queue/log` 每次远端读取各有 20 秒预算，单台最多 12 秒（含 SSH 补传）。总预算耗尽返回 504。多个分组依次读取，整次列表请求可能超过 20 秒。共享池日志优先经任务所在的在线机读取，再试池内、同盘其他在线机，响应中的 `host` 仍为登记入口。Colab 池沿用独立读取流程。
- **受限任务日志查看**：按换行分行，同一行的回车覆盖只保留最后一段非空内容，再取末尾指定行数。`GET /api/queue/log?project=<id>&host=<hid>&jobs=<清单>&job=<任务名>[&root=<目录>][&lines=200][&attempt_id=<尝试ID>]`（`read` 作用域，`own="queue"`，备用回 409），通过 `queuectl.read_job_log` 校验项目权限、目标队列已登记（含已删孤儿池的本项目残留登记收尾）与 `realpath` 路径围栏后返回日志尾部（最多 64 KiB / 1000 行；Colab 池严格按 `jobs + attempt_id` 定位，当前租约实时读取 `source="live"`，完结、切单或离线时读本次脱敏快照 `source="sqlite_cache"`（最多 200 行、16 KiB），无快照返回 `source="offline"`，`offline_notice` 说明来源），支持 SSH、Agent 与 Colab 池三通道，CLI 入口为 `labmon queue log [--attempt-id <ID>]`。

#### 常驻 Agent 永久删除回执

仅限外部常驻 Agent。创建、切入 Agent 或更换机主时随机分配 `host_gen`，同名重建换代。令牌轮换保留代次，旧令牌和安装绑定失效。轮换、精准吊销、归还、切 SSH 及临时机释放均不产生删除回执。

**可信绑定**。看板本机的受信安装流程独立核验目标和安装清单后，凭已认证的常驻身份调用 `agent.provision_revocation`。每枚令牌只能绑定一次。安装密钥由独立随机根密钥、每次绑定的新随机值及三个身份字段生成，须经普通反代不可见且双方认证的安装通道交付。Bearer、令牌哈希和普通 HTTPS 连接都不能替代此通道。普通 `sync` 可在顶层同时带 `revocation_protocol: 1`、`host_gen`、`install_id` 核验已有绑定，不能登记密钥或改绑。[安装器](deploy.md#常驻-agent-卸载)从专属文件读取独立密钥。未绑定时照常同步，删机后需手动卸载。

**获取回执**。客户端在 `poll`、`sync`、`bundle`、`ack` 用原 Bearer 和下列请求头。重试和入口轮转均换新挑战。`run` 启动时先用 `GET /api/agent/poll?revocation_probe=1&timeout=0` 探测。带协议头且鉴权通过时只返回 `{"ok":true}`，不取指令。`source` 不参与。

| 请求头 | 值 |
|---|---|
| `X-Labmon-Agent-Revocation` | `1` |
| `X-Labmon-Host-Id` | 原主机 ID |
| `X-Labmon-Host-Gen`、`X-Labmon-Install-Id` | 已绑定的主机代次和安装编号，各 32 位小写十六进制 |
| `X-Labmon-Agent-Nonce` | 16 字节随机数，编码为 32 位小写十六进制 |

主节点近期租约有效，原令牌哈希精确命中未过期的 `committed` 墓碑且身份和密钥均核对成功时，返回 **410 Gone**。已在等待的长轮询也会被唤醒。撤销校验失败统一回 401，备用入口仍回 409。墓碑不授予普通 Agent 身份。

- 签名对象含 `code="host_deleted"`、整数 `protocol=1`、`host_id`、`host_gen`、`install_id`、`deletion_id`、`nonce`、整数 Unix 秒 `issued_at` 和 `expires_at=issued_at+300`。按键排序，以 UTF-8 编码紧凑 JSON（`sort_keys=True, separators=(",", ":"), ensure_ascii=False`）。用十六进制解码后的 32 字节安装密钥计算 HMAC-SHA256，追加小写十六进制字段 `proof`。
- 客户端核验完整字段、当前安装、当次挑战、有效期和签名。签发时间最多领先本机 30 秒，到期即拒绝。启动器持久记录删除编号，按安装幂等收尾。任何状态码或错误文字单独出现都不能触发卸载。
- 仅清理完成后向 `POST /api/agent/ack` 发送同组请求头和新挑战。请求体只含 `code="uninstall_completed"`、`protocol=1`、三个身份字段、`deletion_id`、本次 `nonce` 及同规则计算的 `proof`。成功回 200 和 `{"ok":true}`。不执行普通指令确认，重复提交回 401。
- 未确认墓碑从首次删除起保留 180 天。确认后转为 `acknowledged`，立即停止签发并再留 7 天。查询、重试均不续期。到期后普通 401 无法判断删除原因。
