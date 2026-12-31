# 快照结构（schema 2）

项目输出目录里的 `snapshot.json`（位于登记目录 `<状态根>/projects/<id>/out/`），也内联在 `index.html` 中。时刻一律为 Unix 秒（`*_ts`、`generated`、`t`、`t0`/`t1`、`last_ok`、`frozen_at`、`returned`），时长为分钟（`*_min`），容量为 GiB（`*_gb`，存储与本地盘扫描除外，使用字节）。不再成立或取不到的字段为 `null` 或缺省；改字段含义时递增 `collect.SCHEMA`。

`projects[].compute` 的 `pool_groups` 按盘列出有权池，`joint_groups` 仅含可联合子集。默认入口看 [`pool_auto`](api.md)。`pool` 与选盘的 `pool:<id>` 都覆盖同盘有权池。新单池登记文件与 `regs[].queues[]` 均记录 `"auto_expand":true`，供主节点采集时自动扩池。缺此标志的历史登记可由管理员逐份确认。联合登记沿用 `joint`。

`overview/pool_expand.json` 保存配置代次 `epochs`、自动检查签名 `seen` 和逐份软排空 `drains`。排空项绑定原登记、主人、共享盘、目标范围与本次暂停标记。`overview/joint.json` 中扩池产生的登记用 `expansion` 标明批准版本，未确认时保留 `recovery` 供对账。

worker 的 `plan.aggregate` 沿用 `schema=1`。参与推演的联合清单按登记标识写入 `joint`，含仅在远景出现的清单。值为 `[代次, digest(排序后的待办名), 控制凭据]`，计入 `plan_version` 和 192 KiB 上限。待办和代理车道的 `ctl` 含控制头及逐行累积摘要。远景只保留长度、控制头和末段，按原长度核对前缀。同代完工、认领或尾部追加保留远景桶。清单追加、待办超量或同数换行时，整项目 ETA 留空，等待新推演。`projects[项目].joint_counts` 记录有控制凭据的各联合清单计入的待办数，合计覆盖整项目且当前待办均可核对时，才按最新任务名复核估时。换代、控制版本变更、撤权或确认清空时撤下摘要，记 `joint_generation`。任一端缺控制版本时按旧二元格式核对完整待办或剔除运行、认领、冻结和待核验行后的集合。缺 `joint` 时沿用近景校验。

联合清单只生成一条逻辑车道。`lanes[].joint` 标识登记，`plan_version` 标记推演版本。响应按查看者补 `pools/joint_state/joint_hint`，不公开原始登记或 `plan_meta`。`jobs[].exec_pool` 与 `host` 记录实际执行位置，未知或不可见时省略。`nofit_reason` 与 `blocked_why` 见[接口](api.md)。

```jsonc
{
  "schema": 2, "id": "demo-paper", "title": "示例论文课题", "generated": 1793776260.1,
  "content_rev": "2bcb35be22be17aa",
  "revisions": {"summary": "fbde40427a2d836c", "jobs": "87066b12d5acc30e", "timeline": "59d23768e9a2e172", "resources": "76e434616f98cf5a"},
  "project_color": "#7F77DD",                  // 可选：项目全站主色（优先 monitor.toml 顶层 color，否则取工作台 24 色纯彩分配；禁止低饱和中性灰；单组未显式配色时沿用）
  "refresh": 60, "interval": 120,
  "all_done_ts": 1793970791.0,                 // 项目预计完成时间，含同版远景摘要。溢出或临时主机准备中时为 null
  "eta_hi": 1793985191,                        // 可选：项目保守完成时刻上界（整型 Unix 秒，严格 > all_done_ts 时输出）
  "eta_reasons": [{"k": "host_cut", "n": 1, "at": 1793960000}],   // 可选：主导最晚车道的 Top 3 瓶颈归因（k ∈ ext_busy|unknown_run|host_cut|fair_share|static_cap）
  "no_work_since": null,                       // 暂时没实验的起点（最后一个任务结束时刻）；此时不报常驻主机 host_down/host_expiring/disk_low/idle
  "wait_gone_since": null,                     // 仅当曾挂过 labmon wait、有活跃非暂停任务且满 15 分钟无活跃 wait 时为上次 wait_t，供前端温和灰标展示（不进 alerts）
  "lan": {"ok": false, "since": 1793776000, "checked": 1793776260},   // 仅本机不在内网时存在：暂不报 SSH 掉线/静默/空转告警
  "quiet": [{"host": "29", "root": "/data/demo/projects/demo-paper", "queue": "jobs/old.txt", "last": 1793500000, "sleeping": true}],
                                               // 收起的仅登记车道（跑完久了/已休眠/空清单/已归还/已摘登记）；sleeping 表示空满 2 天已休眠

  "hosts": [{
    "id": "29", "label": "29（A6000）", "ok": true, "error": null,   // 掉线按连续失败 ≥ 2 次且持续 150 秒判；在途平台操作期间暂停计数并透传 op_kind / op_label
    "stale": false, "last_ok": null,           // 复用上次数据时 stale=true，last_ok 为其时刻。本地 SSH 繁忙时保留上次 ok 与 error
    "returned": null,                           // 已归还时为归还时刻：不再连接，ok=false、error="已归还"
    "lease_end": 1794200000.0,                  // 可选：有平台租期的自用/池内主机到期时刻
    "borrow": null,                             // 借来主机状态：{holder, since, until, for, light, away, swap, cutoff, why, returning, now, back, tight, overdue, keep, other {vram, ram, cpu}, late, late_do}
    "gpus": [{"index": 0, "name": "NVIDIA RTX A6000", "util": 99, "mem_used": 30720, "mem_total": 46068,
              "temp": 84, "power": 284, "power_limit": 300}],          // 显存单位 MiB，Apple Silicon 带 backend="mps"，AMD 带 backend="rocm"，未知利用率为 null。逐卡归属与工作台同源，见下文。
    "busy": [{"i": 0, "now": 0, "m10": 12.5, "h1": 40.2, "cov": 3600, "ka": 99, "d1": 55.0, "d1cov": 86400, "alloc10": 90.0, "alloc_d1": 85.0, "alloc_d1cov": 86400}],
                                                // 各卡吃满程度（排除纯保活）；worker 不在时缺省，页面回退 gpus[].util
    "gpu_procs": [{"pid": 92352, "mem": 21197, "cmd": "…"}],
    "cgroup": {"cpu_usage_ns": 0, "cpu_quota": 17, "mem_used": 0, "mem_limit": 0, "mem_rss": 0},
    "cpu": {"used": 12.4, "quota": 17.0, "cpus": 144, "pct": 72.9, "thr": 28.5, "throttled": true, "throttle_alert": false, "throttle_for": 240},
    "cpu_pct": 72.9, "loadavg": [14.8, 15.4, 15.9],
    "mounts": [{"path": "/tmp", "label": "容器 /tmp", "total_gb": 1024.0, "avail_gb": 24.9, "used_pct": 97.6,
                "min_gb": 10, "kind": "cloud|local"}],   // 容量单位 GiB；临时主机带 kind（cloud|local）
    "ephemeral": false, "instance_id": null,    // 临时主机另带 colab_pool?（所属 Colab 池 ID，tenancy="colab_pool"）、ttl_end、spec、grace_until、handover_until、phase（provisioning/staging/running/grace）
    "out_of_scope": true,                       // 可选：已不在项目可用算力范围、但仍有活跃任务时临时保留
    "pool_id": "a6000", "pool_label": "A6000 共有池",   // 可选：归属可见算力池时写入
    "caps": {"source": "hosts", "link": "ssh", "ops": ["..."], "runner": "worker", "home": ["shared", "/data/labmon/labmon"], "disk_scan": "shared", "claim": true, "lifetime": "leased", "deadline": false, "billing": "none", "platform_ops": "scm", "tenancy": "public", "keepalive": "own", "pool": "a6000"},
    "tags": [{"k": "tenancy", "text": "池·A6000 共有池", "tip": "..."}],   // 服务端统一生成的静态展示标签（至多 4 个）
    "worker_up": true, "worker_slow": false, "worker_none": false, "running_n": 2, "draining": false, "mem_gate": false, "disk_gate": false, "want_stop": false, "age": 12.0,
                                                // 可选脱敏运行态摘要（纯布尔/数字），供项目页与工作台共用唯一状态判定
    "checks": [{"id": "keepalive", "label": "GPU 保活在跑", "state": "ok|fail|na", "out": "…", "detail": ["…"]}]
  }],                                           // 池清单另有伪主机项 {"id": "pool"|"pool:<id>", "label": "算力池", "pool": true, "ok", "error"}

  "lanes": [{                                   // 一条车道 = 一条清单（支持 # labmon: par=N 并行窗口）；临时主机为 type="ephemeral"，Colab 池原生队列为 type="colab_pool"
    "id": "r9_a6000", "label": "车道 2", "host": "29", "type": "gpu_queue",
    "state_id": "0123456789abcdef01234567-0123456789abcdef0123456789abcdef", // 可选，文件队列状态目录的生命周期标识
    "marker_identity": true,                     // 可选，目录缺少创建时刻，零代按标记身份区分
    "initial_ids": {},                           // 可选，任务名到零代标识的映射
    "retry_seq": 3,                             // 可选，该目录已预留的重跑序号。失败键取目标行的实际代次
    "jobs_err": false,                          // 可选，清单正文读取失败时为 true
    "sync_cached": true,                        // 可选，Agent 同步缓存可能早于即时探针，同代缺席不清账
    "alive": true, "pid": 6341, "missing": false, "stale": false, "started": true,
    "paused": null,                              // 暂停原因；非空时 eta_ts 为 null
    "managed": true, "waiting": null,            // worker 在管；waiting 为等待原因
    "held": null, "held_t": null,                // 临时指令拦截类型（drain/pause/deadline/guest）及最新下发时刻
    "dep": null, "head": null,                   // 队首依赖状态（wait/failed/missing/cycle）及任务名
    "stuck": null, "cpu_wait": null,             // 推演排不上原因；因 CPU 被挡满 10 分钟的累计秒数
    "par": 1, "per_host": null, "running_n": 1,  // 总并发、每机上限和当前在跑行数
    "bad": {}, "cycles": [],                     // 不可自愈死依赖 {任务: 原因}；可选死锁成员排序列表
    "win_deadlock": true, "active_wait": true,   // 可选：成组无法共同入窗或旧版位置死锁标记；跳过死依赖后仍有活跃等待标记
    "holding": false, "has_hold": false, "prep": false,   // 占位运行中 / 含占位 / 临时主机非 running 阶段
    "state_dir": "/root/…/results/_queue", "logs_dir": "/root/…/results/_logs",
    "returned": null, "read_via": null,          // 所在主机归还时刻与代读主机
    "pool": false, "shared": null,               // 是否池清单；共享清单写池 id 或 "domain"
    "consumers": ["srv-a", "srv-b"],             // 仅共享车道：真实消费主机列表
    "consumer_spans": {"srv-b": [1793884791, 1793920000]},   // 仅共享车道有借入/归还区间时下发
    "frozen_at": null, "fs_skew": null,          // 无代读时的冻结时刻；共享盘与主机时钟差（秒，盘快为正）
    "root": "/root/data1/alice/project-a/a1_r9", "queue": "jobs/r9_a6000w.txt",
    "overrun": false, "total": 22, "done": 8, "failed": 0, "unfinished": 14, "no_gpu": 0,
    "eta_reasons": [{"k": "static_cap", "sub": "ram", "n": 3}],   // 可选：Top 3 瓶颈归因
    "eta_hi": 1793985191, "eta_ts": 1793970791.0
  }],

  "jobs": [{
    "attempt_id": "trial-a",     // 可选，随本次尝试写入 usage.payload，旧库与常驻机可省略
    "id": "x4_s146_seed0", "lane": "r9_a6000", "group": "E4",
    "status": "done|failed|running|queued|unknown",
    "host": null,                                // 实际执行主机（清单搬走后在原机收尾或共享清单跨机认领时写入）
    "hold": false, "killed": null, "suspended": false,   // 占位 / 信号退出码(130/137/143) / SIGSTOP 挂起
    "verify": false, "frozen": false,            // 共享清单待核验行(.verify) / 认领主机失联满 10 分钟冻结行
    "est_min": 216, "dur_min": 170, "dur_src": "同类近 3 次 实际/估时 ×0.79",
    "start_ts": 1793775456, "end_ts": null,
    "failure_mtime": null,                       // 文件失败标记时刻，旧探针为校时还原值，独立于日志 end_ts
    "actual_min": null, "elapsed_min": 13.9, "remaining_min": 541.7,
    "progress": [50, 2000], "eta_source": "近期速度|进度|进度（停了一阵）|进度（按历史校验）|估时（进度刚开始）|剩余按已用的 20%（进度刚开始）|估时（…）|<dur_src>|已超估时|无估时",
    "overrun_min": null, "rate_per_min": 4.2, "speed": [[1793777311, 4.18]],
    "plan_start_ts": null, "after": null,        // 推演预计开始时刻；推演中要等腾资源的任务 [[项目, 任务]]
    "deps": null, "wait": null,                  // 声明依赖 [[项目, 任务(, "any")]] 与此刻未满足部分
    "eta_ts": 1793808791, "artifact_dir": null,  // 预计结束；临时主机产物目录
    "gpus": [0, 1], "gpu_n": 2,                  // 可选：多卡任务占用卡列表与卡数
    "vram": 36864, "vram_by": {"0": 22528, "1": 14336},   // 可选：合计与逐卡实时显存（MiB）
    "vram_peak": 38912, "vram_card_peak": 23552, // 可选：合计与最重单卡显存峰值（MiB）
    "last_line": "PROGRESS 50/2000 …", "log_mtime": 1793775964.9
  }],

  "groups": [{"id": "E4", "label": "E4 多种子多步", "color": "#D85A30", "auto": false,
              "status": "完成|运行中|排队中|结果待确认|跑完待汇总|有失败|未排队",
              "total": 14, "done": 0, "failed": 0, "running": 1, "queued": 13, "unknown": 0, "eta_ts": 1793970791,
              "ratios": [{"cls": "x4_s146", "k": 0.79, "src": "同类近 3 次 实际/估时 ×0.79", "open": true}],
              "done_when": {"file": "tasks.md", "pattern": "^\\s*- \\[x\\] E4"}}],

  "alerts": [{"key": "lock_dead:r9_a6000:6341", "to": "agent", "msg": "…"}],   // to: user|agent|both；both 时另带给用户的 page 人话

  "history": [{"t": 0, "host": "29", "ok": true, "util": [99], "busy": [12.5], "mem": [30720], "cpu_pct": 12.3, "ram": 0,
               "disk": {"/tmp": 24.9}}],         // 近 24 小时采样（单机超 360 点自动保真降采样并保留最新原始点）
  "history_step": 240,                           // 可选：发生降采样时的分桶步长（秒）
  "markers": [{"date": "2026-11-17", "label": "截稿", "ts": 1794931199}],
  "spans": [[1793780000, 1793857000]],           // 近 30 天连续采集区间
  "util_hourly": {"29": [[1793775600, 99.0]]},   // 近 30 天每小时平均 GPU 利用率（按 busy）
  "cpu_hourly": {"29": [[1793775600, 52.0]]},    // 近 30 天每小时平均 CPU 占用率
  "gpu_mine": {"util": 63.2, "card_s": 52200, "n": 4},   // 本项目近 24h 加权平均 GPU 利用率
  "attempts": [{"name": "x4_s20_seed1", "lane": "r9_a6000", "t0": 1793850748, "t1": 1793850780}],   // 近 30 天失败尝试（取 SQLite usage 表）
  "thresholds": {"stale_s": 420},                // 数据过期门槛（与 labmon wait 的 collector_stale 一致）

  "storage": {                                   // 本项目存储占用（单位字节，时刻 epoch 秒）
    "roots": ["/data/demo/projects/demo-paper"],
    "b": 61203283968, "d24": 35433480192, "d7": 44023414784, "pending": 0, "burst": true,
    "dirs": [{"path": "/data/demo/projects/demo-paper/cache", "name": "cache",
              "b": 45097156608, "d24": 33285996544, "d7": 41875931136,
              "n": 1203, "m": 1793776000, "t": 1793775000,
              "top": [["feats", 42949672960, 1793776000]]}],
    "gone": [{"path": "…/demo-paper/tmp_old", "name": "tmp_old", "d24": 0, "d7": -5368709120}],
    "jobs": [{"name": "x4_s146_seed0", "host": "29", "t0": 1793770000, "t1": 1793774000, "st": "done",
              "b": 7408566272, "top": [["cache", 6979321856]], "from": 1793769000, "to": 1793775000,
              "with": 0, "pending": 0, "wait": false, "big": true, "grp": "x4_s146_seed0:1793774000"}],
    "at": 1793775000, "free": 236223201280, "total": 1181116006400,
    "eta": 6.3, "eta7": 9.1, "warn_gb": 30, "burst_gb": 30, "bigwrite_gb": 5,
    "local": {"29": {"cache": 1.5e10, "scratch": 2e9}},
    "standalone": {}                             // 独立主机项目工作盘占用摘要（按主机 id 键控）
  }
}
```

### 项目内容版本

`generated` 是最近一次完整发布的采集时间，供新鲜度、过期告警、归档校验和 `wait` 使用。未发布的[空闲核对](api.md#项目快照新鲜度)不推进此字段。`content_rev` 和 `revisions` 的值为 16 位十六进制内容摘要，只比较相等性。连续采集只推进心跳时，版本保持不变。当前 `spans` 末段的延伸、从未运行时随采集推进的空闲起点也按心跳处理。

| 分区 | 影响版本的内容 |
|---|---|
| `jobs` | 任务、车道和计划项 |
| `summary` | 任务版本、项目和主机状态、告警、用量等其余展示字段 |
| `timeline` | 任务版本、历史尝试、里程碑、采集中断和快照内事件 |
| `resources` | `history`、`history_step`、`util_hourly`、`cpu_hourly` |

磁盘快照与离线单文件保存基础版本。在线页只对[当前查看者可见的内容](api.md#项目页与项目快照)计算分区版本，`content_rev` 还包含查看者权限、项目归属、池成员和共享授权代次、当前公告。旧快照缺少版本时在线读取会补算，磁盘文件保持原样。

项目页的 `/p/<id>/events.json` 提供时间线的主机事件、同机他人占用（经 `users.clean_occ` 脱敏）与配色，独立更新。

### 在线项目首屏

仅 [`snapshot.json?lite=1`](api.md#首屏与任务明细) 带 `lite: true` 和 `lite_meta`。项目摘要、车道、主机、告警、公告、历史尝试及各版本沿用当前查看者的完整视图。磁盘快照、离线页面和默认在线响应保持完整。

| `lite_meta` 字段 | 口径 |
|---|---|
| `window_s`、`timeline_since` | 固定 172800 秒，起点为 `generated - window_s`，含边界 |
| `jobs_total`、`jobs_included`、`jobs_omitted` | 全部可见任务数、返回行数（含依赖引用）、两者之差 |
| `lane_job_counts[车道 ID]` | 全部可见行的 `{total, done, active}`，含占位任务。`active` 为全部非 `done` 行 |
| `kpi_jobs` | 排除 `hold` 后的 `{total, done, failed, running, queued, unknown}`，供任务指标使用 |
| `history_omitted` | 省略的 `history`、`util_hourly`、`cpu_hourly` 中有任一非空时为真。`history_step` 原样保留，曲线从 [资源接口](api.md#资源曲线) 读取 |

`groups` 保持全部计划项及原状态。每组按裁剪前的可见任务统计 `total` 和五种状态计数，`fin_ts` 为组内全部正 `end_ts` 的最大值，没有时为 0。已完成计划项按此值升序排列。

`jobs` 依原序保留全部非 `done` 行及 `start_ts`、`end_ts` 或 `log_mtime` 落在起点及之后的完成行。上述任务的 `deps` 或 `wait` 直接引用本项目窗外已完成任务时，附带 `dep_ref: true` 的精简行，只保留原有的 `id`、`lane`、`host`、`group`、`hold`、`status`、`start_ts`、`end_ts`。任务明细使用 [分页接口](api.md#首屏与任务明细)。

## 工作台的全局快照与接口

工作台快照存于 `<状态根>/overview/snapshot.json`（页面经 `/overview.json` 获取），不计入项目 schema 号。公开字段不变，`generated` 仍是本轮采集开始时间。同目录的 `snapshot.owner.json` 仅用于[本机提交协调](concepts/core.md#c7)，不属于公开 schema，也不随接口下发。

- **`ephemeral_ended[]`**：刚结束的临时实例（不进 `hosts` 与 `occ`），含 `{id, label, project, ephemeral: true, spec, accel, instance_id, started_at, down_at, released, release_reason, error, lost_jobs, cu_rate, done}`；已结束记录统一保留 7 天。`hosts[]` 仅含在线临时主机。
- **`hosts[]`**：每台在用主机一条。
  - **连通与 worker 状态**：`error`（连通失败，入掉线判定）、`status_error`（状态文件损坏，不算掉线、不自动拉起）、`worker_up`（状态在 `STALE_S` 内新鲜）、`worker_alive`（核实进程在）、`worker_slow`（状态过期但进程在，不自动拉起）、`lan_off`、`borrow`。
  - **能力与标签**：每台主机统一携带 `caps`（静态能力结构）、`tags`（至多 4 个展示标签）与 `unsupported`（`{feature_key: 自然中文原因}`，仅含不支持项）；三字段均无时间戳不打穿 `ETag`/`304`，管理员与普通用户视图均保留。另带分类字段 `platform_kind`、`share`、`standalone`、`host_kind`（`public|personal|owner_shared`）、`shared_count`。
  - **续航与自动续租 `renew`**：含 `stage`（`deadline|draining|grace_stop|ready|renewing|held`）、`t`、`mode`、`state`、`deadline`、`drain_s`、`end`、`why`、`late`、`interrupt`；普通用户仅见脱敏阶段与安全短文案。
  - **本地盘与工作盘**：共享集群主机带看板计算的 `lw`（`{used, total, own, user, shm, ok, risk, scan}`，GiB）；独立主机带 `owner`、`data_root`、`disk_warn_gb`/`disk_stop_gb`/`disk_quota_gb` 与 `work_disk`（字节级扫描与可回收目录建议）。
  - **GPU 利用率 `busy`**：按 `info.gpus` 顺序汇总 `{i, now, m10, h1, cov, ka, d1, d1cov}`，占卡率对应 `alloc10, alloc_d1, alloc_d1cov`（纯保活时段记 0）。
  - **`status`（worker `status.json` 原样）**：
    - `info.rootfs` 中的余量均为 GiB。`tmp_free_gb` 是临时盘可用量，`host_total`、`host_free` 是与 overlay 写入层共用存储目录的绑定卷容量与余量。`tmp_total_gb`、`tmp_effective_free_gb` 是临时盘有效容量与余量。共用根卷且能识别宿主卷时，两项分别取临时盘与宿主卷的较小值，否则只用临时盘读数。未测得的字段省略，旧版可能缺失。
    - `caps[]`：协议能力（如 `shq1`、`shq2`、`dom1`、`deps1`、`deps2`、`gstop1`）。
    - `running[]` / `waiting[]` / `done[]`：`running[]` 带 `t0`、`est`（`vram`/`ram`/`cpus` 及来源）、`acct`（含 `ram_shrunk`、`vrel` 显存让出、`cpu_fit`、`ram_fit`、`io_sus`）、`use`（`vram_card_peak`、`rd`/`wr`、`cores_peak`、`conc`、`sus_s`、`c_spans` 等）、可选 `prog_min`、`attempt`、`shared`、`gang`/`gn`/`gang_with`/`gang_stop`；`waiting[]` 带 `start`、`est`、`code`（含 `ram_est`）、`pos`（含屏障 `until`、`owner_prio`、`hold_host`）、`miss`、`dep`、`win_deadlock`、`cpu_wait`、`elsewhere`；`done[]` 为最近 60 条用量，含 `t0`/`t1`/`min`/`sus`/`oom`/`vram_card_peak`/`v_back`/`v_tail`/`c_spans`/`gang`。
    - `queues[]` / `todo` / `dep_miss` / `reg_idle`：`queues[]` 与 `shared_lists[]` 均含 `par` 和 `per_host`（整数或 `null`，旧版可缺省）。等待码 `per_host` 级别为 `info`，不产生资源屏障。`queues[]` 另含 `sleeping`、`empty_since`、`more`（调 `par` 提示）；`todo` 供跨机依赖与成组感知；`dep_miss` 记录缺失起算时刻。
    - `shared_lists[]` / `shared_room` / `pool_holds` / `shared_pools` / `shared_scope` / `fc_since`：共享队列与积压推演协议字段（`shared_room` 与 `pool_holds` 不下发给普通用户视图）。`fc_since` 记录各来源连续健康的起始时间（Unix 秒），仅供选主。`shared_room.run_lanes` 按运行行序号记录清单身份，同项目和同盘内匹配，结束时间沿用原任务列。旧快照缺少身份时不为受限清单让步。`shared_room` 包含各卡容量与标记、CPU/内存余量、外部占用回归 `ext_reg`、运行中稳态回收 `reclaim`、PS 拼卡工作量与参考并发度 `ps_d0`/`ps_k`/`ps_cr`、在跑与计划行 `jobs`/`nrun`/`nkeep`/`plan_runs` 以及私有队列压缩摘要 `priv`。私有行标志 `m` 表示准入已确认缺文件，只传标志，不传路径。
    - `info.gpus[]` 中 `used`、`free` 是物理读数，`unacct_mb` 是过滤底噪后的未归因差额（MiB），可能包含自管任务占用。`unacct_kind` 取 `external`（确认外部活跃）、`unknown`（任务进程或归属不完整）、`card_only`（拼卡任务均可见，驱动不报逐进程显存）、`unavailable`（进程查询失败）或 `""`（无上述标记）。独用估算时标记为空，`vram_est_mb` 为整卡增量，`use.vram_estimated` 表示本次运行用过估算。旧快照可缺省。`unacct_why` 给出原因。仅 `external` 的 `unacct_busy` 可新增干扰证据，查询失败可沿用上轮暂停。`room.unacct` 只列因外部占卡暂停或沿用原暂停的卡 UUID。借用退让另见 `room.owner`。
    - 项目快照的 `hosts[].gpus[]` 按 UUID 对齐，探针缺 UUID 时按卡号匹配。透传 `unacct_kind`、`unacct_mb`、`unacct_busy`、`unacct_why`，卡在 `room.unacct` 中才带 `unacct_paused: true`。共享放行时可有外占而无暂停。普通成员项目中，无法核实属于本项目的 `gpu_procs[]` 只保留显存和卡标识，`pid` 为 `null`，`cmd` 为空串。
    - `room.gpus[uuid]` 是已扣在跑任务、借用预留并受显存配额限制的可分配余量（MiB）。自用卡的 `unknown` 差额已与任务记账合并，消费方不再扣 `unacct_mb` 或任务声明。`shared_room` 沿用原卡容量与任务记账行，卡标记 `v` 表示禁止提前让出显存。
    - `running[].use.vram` 不可测时为 `null`。`vram_peak` 和 `vram_card_peak` 沿用有效峰值，始终未测得时在运行状态和用量行均为 `null`。外部历史 `press.jsonl` 的 `ext.v` 只取本轮确认的外部显存。
    - `room`：按记账的实时可用量 `{ram, margin, gpus, cpu, cpu_cap, other_cpu, keep, owner, unacct, holds?, gholds?, hold_summary?, ram_shrink_off?}`；`hold_summary` 为视图层产出的排空留卡摘要，普通用户仅见脱敏文案与 `until`。
    - `info` / `throttle` / `storage` / `disk_gate`：`info.mem`（`limit`/`used`/`anon`/`peak`/`failcnt`/`oom_kill`）、`info.disk`、`info.rootfs`（含 `shm`/`shm_total`）、`info.press`（`thr`/`psi`/`nfs`/`disk`）、`throttle`（超核与限流持续时间）、`storage`（本地盘扫描）；独立主机另带 `standalone: true` 与 `disk_gate`。
    - `keepalive` / `kafight` / `ka_stop` / `ka_stop_gpus` / `gpu_procs` / `watchdogs`：保活与看门狗状态（详见 [worker.md「保活」](worker.md#保活)）。
    - `plan`：推演计划；`/overview.json` 轻量化视图仅下发汇总 `end`、在跑行、可选 `eta_reasons` / `eta_hi` 与 `over`（超预算标志），完整逐行计划留在 `snapshot.json`。
    - `plan_meta` 为只读版本元数据。`component_id` 是排序后成员集合的摘要，`planner_host` 为推演机标识或 `null`，`planner_epoch` 为递增整数代次，`input_versions` 为各输入主机到快照秒数的映射。`plan_version` 由分量、推演机、发布机、代次与输入版本计算。`computed_at` 和 `horizon_end` 为计算时刻和视界终点，单位秒。`complete` 表示本轮完整，`stale_reason` 正常为 `null`，其余取 `partial`、`hit`、`soft_throttled`、`budget`、`unavailable`、`no_fc`、`peer_stale`，读侧另可标 `legacy`、`stale`、`conflict`、`job_policy`。`aggregate_complete` 表示远景完整。投影撤桶时清除此标记，`aggregate_strip_reason` 只记原因码。请求进度见 [forecast_diag](worker.md#推演缓存诊断)。
    - worker 内部可选 `plan_index` 存私有车道信息和有序行名，`shared_room.priv_key` 仅存其摘要。`plan_peers` 按同伴记录摘要、阻塞原因和紧凑行 `[车道序号, 行序号, 开始秒, 结束秒, 卡号列表, 折叠行数?, 独占方式?]`，或引用固定预订的版本。看板投影后移除这两张表，主机接口不透传原始版本元数据。
    - 跨主机成组另写 `hosts/<主机>/gang.json`；跨不同 `worker_home` 依赖中转由看板写 `hosts/<主机>/deps_board.json`（超过 900s 未更新走 fail-closed）；每 5 分钟压力与外部占用采样写入 `hosts/<主机>/press.jsonl`（留 14 天）。
- **其他顶层字段**：
  - `lan`：内网连通检查结果。
  - `wake`：给 `labmon wait` 的全局唤醒事件 `[{key, msg, projects, host, job?}]`。
  - `sched`：调度卡汇总（`use_sum`、`cuse_sum`、`contended`、`pool_only`、`projects[]` 含 `person`/`pk`/`puse`/`pw`/`focus`/`paused`；普通用户仅保留本人项目及匿名活跃人数/总权重）。
  - `occ`：各卡与非占位纯 CPU 任务占用表。
  - 共有池的 `sched.json` 下发 `fair_exempt_projects`、可认旧账的 `fair_legacy_projects` 和代次 `fair_epoch`。先回显 `fair_ready`，再启用 `fair_scope = {pools, hosts, epochs, revision}`。`status.share` 回报生效范围与 `local_use`、`local_cuse`。运行和结束行带 `pool`、`fair_charge`、`fair_owner`、`fair_epoch` 和运行标识。沿用原 `usage.jsonl`。
  - `pool`：算力池汇总（`pools[]` 含 `share_group`/`share_pools`/`share_pool_count`/`share_state`/`id`/`host_id`/`label`/`exclusive`/`member_weights`/`shares`/`hosts`/`max_free_gpus`/`gpu_specs`/`queue`，`queue.items[]` 排不上时带 `nofit_reason`）；运行时失联状态存在 `overview/pool.json`。
  - `fleet`：组内服务器与按人 30 天统计（`holders[]`、`mine[]`、`servers[]`、`quota`、`ops`）。
  - `disk`：共享盘扫描汇总（`public_dirs`、`ours` 等，项目快照 `storage` 由此派生）。
  - `regs`：各主机登记清单全局视图（按在用、算力池、已归还、未列顺序排列）。
  - `projects[]` / `archived[]`：各项目摘要（含 `cfg`/`spec`/`stale`/`archive_block`）与已归档项目列表。
  - `hostcheck`：WSL 宿主机体检结果（非 WSL 为 `null`）。
  - `server`：主/备服务租约状态（`role: primary|standby` 等，备用时不落盘快照，请求时实时注入）。

所有写接口均需登录、校验 `Host` / `Sec-Fetch-Site` 与 `Content-Type: application/json`（防跨站见 [workbench.md「防跨站请求」](workbench.md#防跨站请求)）；完整路由表、请求体与权限矩阵见 [docs/api.md](api.md)。

### 状态目录文件

| 文件 | 内容 |
|---|---|
| `labmon.db`（权限 `600`） | 内置 SQLite（WAL 模式，Schema v13，需 SQLite ≥ 3.24），含热表、永久累计表、Colab 池底座表与 `store_meta`：<br>• **`events` + `event_hosts`**：看板事件与审计记录（留 1 年），按 `records.EVENT_KINDS` 动态分类；`relaunch` 原始输出仅管理员可见；`worker_slow` 记阶段耗时；`container_new` 带 `started`。<br>• **`maintenance_ops`** 保存[运维代操作](api.md#运维代操作)意图和回执。以 `operation_id` 为主键，`version` 防并发覆盖，`pending, updated` 索引待核实及待投递记录，`payload` 保存请求指纹、原主人代次、结果和投递状态。先提交意图，远端调用结束后同一事务写结果与 `project_maintenance` 事件。按项目和时间索引事件。已结单记录保留一年。旧版备机只读不建表，主节点接管后升级。<br>• **`hostlog`**：worker 事件续存（留 30 天，按 `(host, dedup)` 去重）。<br>• **`usage`**：worker 与临时主机用量历史（留 30 天，供时间线、平均等待、24h 利用率、失败尝试与写入归因共用）。<br>• **`history`**：各项目采样历史（按项目 `history_hours` 裁剪，删项目时自动清理）。<br>• **`project_totals` / `project_host_totals`**：项目永久累计卡·时与 CPU 核·时。<br>• **`colab_pools` / `colab_pool_members` / `colab_queues` / `colab_jobs` / `colab_attempts` / `colab_leases` / `colab_cu_ledger`**：统一 Colab 池（`colab:<owner>`，任意多成员与 `members_ver`）、0 VM 原生队列（含 `stopping` 停机确认态）、独立保留的执行尝试与按人万分之一 CU 整数守恒拆账（删队列行或空池定义不级联销毁历史尝试与账本；随 `backup.py` 一致冷备，旧备机只读不触发升级）。<br>升级首次读写自动按源指纹幂等无损迁入旧版 JSONL 与存量 `ephemeral/users/<账号>.json` 并改名为 `*.migrated`。 |
| `overview/series/<id>.jsonl` | 临时主机保留单文件，供 Colab 直接读取。常规主机旧单文件在首次追加时迁移，发布前读旧文件，发布后读分片。恢复时若已有独立分片，旧样本按日迁入同目录下的 `.legacy/`，随主分片一起裁剪。 |
| `overview/series/<id>/YYYYMMDD.jsonl` | 按采样时刻的 UTC 日期追加，保留 30 天。追加时删除整日过期分片，按整点裁剪边界日，余量不足 1 小时。兼容 `YYYYMMDD-HH.jsonl` 小时分片。每分钟一行：`{t, mem, lim, cpu, thr, nfs, busy, gpu [[已用, 总量, 瞬时利用率, 吃满程度 m10, 占卡率 alloc10]]}`。 |
| `overview/health.json` | 各主机连通与租期状态（`fails`/`down`/`since`/`warned`/`started`/`miss`/`lease_end`）。 |
| `overview/projects.json` | 已归档项目列表 `{"archived": {id: {id, title, t, revision, by, regs, skipped}}}`。 |
| `overview/hostcheck.json` | 看板宿主机体检状态与通知去重记录。 |
| `overview/maint.json` | 计划维护窗口 `{until, by, t}`。 |
| `overview/borrow.json` | 借用提醒与状态记忆。 |
| `overview/tell.jsonl` | 页面改动发往实验会话的消息（留 7 天，可选布尔字段 `quiet`），每轮并入 `wake`。 |
| `overview/ephemeral/<主机>.json` | 临时主机运行态（离线满 7 天连同曲线自动清理，保留 `usage` 表 30 天历史）。 |
| `overview/ephemeral/users/<账号>.json` | 旧版个人 Colab 额度文件（主节点升级至 Schema v5 时自动无损迁入 `labmon.db` `colab_pools` 并改名为 `*.migrated`；备机只读回退）。 |
| `overview/agent/<主机>.json` | 出站 HTTPS Agent 主机同步状态与两级哈希增量缓存。 |
| `server.json`（不进备份） | 本机服务租约视图；各共享盘 `worker_home/labmon_server.json` 为租约本体。 |
| `users.json`（权限 `600`） | 看板账号与令牌哈希（令牌可带 `client_commit` / `client_seen`）。 |
| `~/.config/labmon/notify.d/<账号>.toml`（权限 `600`） | 看板手机推送个人配置（唯一配置源，不进冷备）。 |

### 共有池单格时长

`[pools.<id>].max_job_min` 为可选正整数分钟。worker 在 `caps` 声明 `joblimit1`。`sched.json` 下发 `max_job_min`、`job_limit_exempt_projects`、`job_limit_revision` 和有效截止秒 `job_limit_until`。借用单池来源在 `claim[]` 携带对应上限和豁免集合。`sched.json.limit` 在重启后保留保护标记。

内部状态用 `job_limit_error` 表达策略不可用，`todo[].admission` 按任务存准入分钟，`plan_meta.job_limits` 用于校验参与推演的策略版本。对外只展示可见池上限、同步状态和等待短码，详见 [API](api.md)。

### 主机清单扩展字段（`hosts.toml`）

`[[hosts]]` 除基础 SSH 字段外，支持以下可选字段：

- `short`：可选短名（去首尾空白，非空时供 `hostShort` 优先展示，不改主键 `id` 与全名 `label`）。
- `users = ["账号名"]`：普通用户的主机授权列表。
- `platform_kind`：`scm` / `other`（外平台租机，只提醒租期不做平台操作）/ `none`（自有机器）。
- `share`：`pool` / `borrow` / `private`（独立机与非 SCM 机强制缺省 `private`）。
- `tmp_stop_gb`：POSIX 主机临时盘停止线，仅显式配置时随 `sched.json` 下发。默认停止线为 20 GiB，恢复增量为 2 GiB，两项分别以有效容量的 1/4 和 1/16 为上限。显式正值不封顶，恢复线高 2 GiB。设 0 仅关闭字节检查，仍检查 inode 和写入。
- `standalone`：独立主机开关（按 `("host", id, worker_home)` 隔离）；配套字段含 `data_root`（默认 `~/.local/share/labmon/work`）、`local_dir`、`disk_warn_gb`（20）、`disk_stop_gb`（10，0 关闭）、`disk_quota_gb`、`allow_outside_root`（默认 `false`，外部目录建清单时状态/日志外置至 `<data_root>/runs/`）与 `allow_shared_gpu`（默认 `false`）。
- `lease_until`：外平台租机绝对到期时刻。
- `auto_renew`：单机或 `[pools.<id>]` 级自动续租开关覆盖。
- `owner` 与 `ssh_key`（`"managed" | "system"`）：独立机归属与托管私钥模式（私钥存 `LABMON_SECRETS/ssh_keys/<owner>/<host_id>`，不进状态根与冷备）。
- `[server].ca_cert` / `[server].ephemeral_urls`：客户端安装脚本附带的 CA 证书与 Colab 接入公网 URL 列表。

普通用户经 `/overview.json` 仅拿到本人项目与脱敏后的可见主机数据：非本人运行任务匿名化为 `other: true` 占位，他人等待/清单/推演/日志/指令均裁剪，时间线 `occ` 同步脱敏，共享盘仅含总览与本人目录，算力池仅含所属池聚合（详见 [api.md「普通用户看到的」](api.md#普通用户看到的)）。

## 项目登记

看板上的项目登记位于状态根的 `projects/` 下（行为见 [workbench.md「项目登记与配置」](workbench.md#项目登记与配置)）：

| 文件 | 内容 |
|---|---|
| `projects/<id>/monitor.toml` | 项目配置权威源；版本号为文本 SHA-256 前 16 位。 |
| `projects/<id>/files/<位置>` | `done_when` 指向的文件（绝对路径或含 `..` 存 `_abs/<哈希>-<文件名>`）。 |
| `projects/<id>/out/` | 输出目录：`snapshot.json`、`index.html` 与 `.labmon/`（采样历史存于 `labmon.db`）。 |
| `projects/<id>/meta.json` | `{since, owner, by}`；为空或账号不存在时由管理员管理。 |
| `projects/registry.lock` | 登记目录读改写跨进程锁。 |

项目工作目录里另有 `.labmon/<配置文件名>.sync.json` 记录同步版本（`.labmon/.gitignore` 为 `*`），`pull` 冲突时本地改动备份至 `.labmon/<配置文件名>.mine`。

### 问题报告

记在 `labmon.db` 的 `events` 表中（`kind=report`，留 1 年），含 `report_id`、`reporter`、`t`、`msg`、`detail`，以及可选 `report_kind`（`bug|friction|idea`）、`project`、`host`、`occurred`。管理员标定处置时追加 `kind=report_triage` 审计事件，状态取自 `records.REPORT_TRIAGE`（`accepted`/`fixed`/`deployed`/`closed`/`duplicate`/`out_of_scope`/`wontfix`/`need_info`），附 `by`、`t`、`msg`、可选 `note`（≤200 字）与公开 `issue` 编号；查询时自动聚合最新一条挂载为报告的 `triage` 字段。管理员可见全部报告与审计行；普通用户仅可见本人提交的报告及聚合 `triage`。`fixed` 与 `deployed` 由总控与部署流程自动推进（详见 [api.md「问题报告」](api.md#问题报告)）。
