// 由 tools/gen_web_meta.py 生成，请勿手改。
const LABMON_WEB_META = {
  "feature_meta": [
    {
      "desc": "预约截止并等待任务自然排空",
      "k": "host_maint",
      "label": "主机维护"
    },
    {
      "desc": "本地看板宿主的独立维护任务",
      "k": "win_maint_task",
      "label": "Windows 自动更新"
    },
    {
      "desc": "在算力池页汇总多人共享的独立主机",
      "k": "shared_board",
      "label": "共享主机看板"
    },
    {
      "desc": "记录 SCM 主机的故障待修状态，暂停普通掉线提醒",
      "k": "platform_fault",
      "label": "平台故障待修"
    },
    {
      "desc": "通过 worker 登记清单文件并按 par 并行调度",
      "k": "queue",
      "label": "清单排队与多车道"
    },
    {
      "desc": "按清单限制每台主机同时认领的行数，执行端须声明 per_host1",
      "k": "per_host1",
      "label": "清单单机并发上限"
    },
    {
      "desc": "在同一台主机上按 after= 依赖自动顺序放行",
      "k": "deps_local",
      "label": "同机任务依赖（after=）"
    },
    {
      "desc": "跨多台主机（含共享盘、独立 SSH、出站 Agent 与临时实例上游）经共享盘或看板中转 deps_board 追踪 after= 前置任务状态",
      "k": "deps_cross_host",
      "label": "跨主机任务依赖（after=）"
    },
    {
      "desc": "开跑前将大文件拷贝到本地盘并校验完整性",
      "k": "needs_local",
      "label": "本地依赖缓存（needs=）"
    },
    {
      "desc": "同机多任务按 gang= 预留资源并同步起跑",
      "k": "gang_local",
      "label": "同机成组起跑（gang=）"
    },
    {
      "desc": "跨多台共享盘主机同步起跑与联动终止",
      "k": "gang_cross_host",
      "label": "跨主机成组起跑（gang=）"
    },
    {
      "desc": "共有池成员可接收清单级授权，另需 worker 声明联合协议",
      "k": "joint_claim",
      "label": "联合清单授权"
    },
    {
      "desc": "共有池成员可互通公平用量，另需组内在用 worker 均声明互通协议",
      "k": "pool_fair_scope",
      "label": "同盘公平份额互通"
    },
    {
      "desc": "联合清单在起步期确认严重低估且有合规长时池时自动停下重排",
      "k": "pool_auto_migrate",
      "label": "短时池自动移池"
    },
    {
      "desc": "共有池成员和代领主机按执行池限长，同类先试跑一条，超限后拦截后续同类",
      "k": "pool_job_limit",
      "label": "单格任务时长上限"
    },
    {
      "desc": "从算力池或同盘域（domain）共享队列自动逐行认领任务",
      "k": "pool_claim",
      "label": "共享清单逐行认领"
    },
    {
      "desc": "保留离线状态，关闭掉线和恢复提醒",
      "k": "quiet_offline",
      "label": "离线静默"
    },
    {
      "desc": "作为常驻共享盘节点加入 [pools.*] 共有算力池",
      "k": "pool_join",
      "label": "加入共有算力池"
    },
    {
      "desc": "按项目或主机下发 pause / focus / drain 调度指令",
      "k": "pause",
      "label": "暂停 / 优先 / drain 临时指令"
    },
    {
      "desc": "按主机或所属算力池暂停新任务，可指定放行项目",
      "k": "target_pause",
      "label": "管理员暂停放行"
    },
    {
      "desc": "在失败主机延长或提前释放多卡、整机独占任务的修复预约",
      "k": "crash_hold",
      "label": "修复缓冲期"
    },
    {
      "desc": "通过看板或 CLI 终止单个运行中任务",
      "k": "job_kill",
      "label": "单任务受控终止（queue kill）"
    },
    {
      "desc": "清除失败/冻结标记使任务重新进入排队",
      "k": "job_retry",
      "label": "失败任务受控重跑（queue retry）"
    },
    {
      "desc": "内网管理员代为重跑公共资源上的单条失败任务",
      "k": "maintenance_retry",
      "label": "运维代操作"
    },
    {
      "desc": "内网管理员代为终止公共资源上的单条在跑任务",
      "k": "maintenance_kill",
      "label": "运维代终止"
    },
    {
      "desc": "远程读取指定任务的完整或尾部日志",
      "k": "job_log",
      "label": "在线查看任务日志（queue log）"
    },
    {
      "desc": "按历史用量估计与实时余量决定是否放行",
      "k": "admit_resource",
      "label": "显存 / 内存 / CPU 自动准入"
    },
    {
      "desc": "在租期或借用截止前自动拦截预计跑不完的任务",
      "k": "deadline_admit",
      "label": "到期前截止准入"
    },
    {
      "desc": "按项目与人员权重跨主机衰减累计卡时并公平排位",
      "k": "fair_share",
      "label": "跨主机公平份额"
    },
    {
      "desc": "经看板对 SCM 平台服务器执行续租、开关机与换人",
      "k": "platform_renew",
      "label": "平台续租与开关机"
    },
    {
      "desc": "对 SCM 非借用、非共有算力池主机创建一次性跨池先开后停抢卡任务",
      "k": "platform_grab",
      "label": "目标池自动抢卡"
    },
    {
      "desc": "按周期租期提醒项目主人和实验会话核查任务断点",
      "k": "task_lease",
      "label": "SCM 长任务提醒"
    },
    {
      "desc": "在到期前按阈值推送续租或保存产物提醒",
      "k": "lease_remind",
      "label": "租期 / 时长到期提醒"
    },
    {
      "desc": "通过 AMD SMI 核实显存和进程后按物理卡放行",
      "k": "rocm_gpu",
      "label": "AMD GPU 调度"
    },
    {
      "desc": "空闲时自动启保活、任务要卡时自动停保活",
      "k": "keepalive",
      "label": "worker 自动 GPU 保活"
    },
    {
      "desc": "按项目与人员周期扫描集群共享盘目录与增长告警",
      "k": "disk_scan_shared",
      "label": "共享盘用量扫描"
    },
    {
      "desc": "扫描独立主机工作目录并在余量过低时暂停放行",
      "k": "disk_scan_work",
      "label": "本机工作盘扫描与闸门"
    },
    {
      "desc": "按 scratch= 声明和临时盘有效余量放行，需新版 worker 和可用的临时盘采样",
      "k": "scratch1",
      "label": "任务暂存预算"
    },
    {
      "desc": "持久独立机每小时后台检查 .tmp/jobs，仅回收目录与内容均超过 7 天未改且无活跃引用的单格残留（临时实例与共享盘主机不启用）",
      "k": "scratch_expire",
      "label": "过期单格临时目录自动回收"
    },
    {
      "desc": "经看板或 CLI 部署、重启、停止或按 tag 限流 worker",
      "k": "worker_ctrl",
      "label": "远程启停 / 限流 worker"
    },
    {
      "desc": "worker 异常、资源停止放行、GPU 采样失败或反复 OOM 时通知管理员或机主",
      "k": "worker_alert",
      "label": "worker 持续异常推送"
    },
    {
      "desc": "在项目「可用算力」中勾选或排除目标主机",
      "k": "compute_scope",
      "label": "项目可用算力范围管控"
    },
    {
      "desc": "按小时采样记录整机与按人实验占比进组内使用记录（仅公共固定机与 SCM 自用机，严格排除个人机与临时实例）",
      "k": "fleet_usage",
      "label": "纳入组内使用记录"
    },
    {
      "desc": "统一 worker 执行端为任务注入只读项目、公共资源和共享盘路径及硬件自省变量（LABMON_GPU_TYPE / LABMON_VRAM_GIB / LABMON_RAM_GIB；推模式 Notebook track / attach 不拉起子进程）",
      "k": "task_env",
      "label": "统一任务环境变量（$LABMON_PROJ / $LABMON_PUBLIC / $LABMON_SHARED / 硬件自省）"
    },
    {
      "desc": "由池主供给端按实际授权范围执行",
      "k": "colab_drive_share",
      "label": "Colab 池个人目录授权"
    },
    {
      "desc": "按清单在本机复用本池只读缓存，需供给端和公共授权就绪",
      "k": "colab_drive_public",
      "label": "Colab 池公共资源"
    },
    {
      "desc": "受管租约按供给端能力、成员绑定和本次计划执行",
      "k": "colab_drive_sync",
      "label": "Colab 池自动同步"
    },
    {
      "desc": "按物理卡寿命、池余额和成员近七天用量检查新申请与派单",
      "k": "colab_pool_admission",
      "label": "Colab 池寿命与 CU 准入"
    },
    {
      "desc": "仅受管实例上报槽位协议后可用，调度仍按单任务派发",
      "k": "colab_vm_slots",
      "label": "Colab 同卡任务隔离"
    },
    {
      "desc": "常驻 Agent 通过 HTTPS 更新控制进程，保留在跑的实验",
      "k": "agent_auto_update",
      "label": "Agent 自动更新"
    },
    {
      "desc": "供给端和看门狗均支持无凭据核验后才可手动释卡",
      "k": "recovery_cancel_protocol",
      "label": "Colab 取消保卡重接"
    },
    {
      "desc": "供给端和实例均支持恢复协议时，可重接受限通道核对原租约",
      "k": "colab_agent_recovery",
      "label": "Colab 热卡保卡重接"
    },
    {
      "desc": "供给端和受管实例均确认隔离协议后才可保留本地结果并复用",
      "k": "colab_result_isolation",
      "label": "Colab 未交付产物隔离"
    },
    {
      "desc": "按启动号和代次核验撤销记录，已核实的旧版单槽可限次兼容撤销",
      "k": "colab_prepare_cancel",
      "label": "Colab 输入准备撤销"
    },
    {
      "desc": "托管实例按租约代次保护结果并限时释放，实际启用以实例上报为准",
      "k": "colab_runtime_guard",
      "label": "Colab 池独立看门狗"
    },
    {
      "desc": "仅对 Colab 池托管临时 Agent 实例开放 pool_lease_start / pool_lease_reset，支持单卡连跑池内多成员任务并做显存/目录/断点重置",
      "k": "colab_warm_reuse",
      "label": "Colab 池互信热卡连续复用"
    },
    {
      "desc": "按时/按 CU 计费临时实例启用收紧版 gpu_idle 门槛并附止损释放建议",
      "k": "gpu_idle_tight",
      "label": "按 CU 速率收紧 GPU 空转告警"
    }
  ],
  "push_cats": [
    {
      "admin": false,
      "configurable": true,
      "desc": "项目任务、磁盘、等待会话等给用户的告警",
      "id": "project_alert",
      "label": "项目异常与告警"
    },
    {
      "admin": false,
      "configurable": true,
      "desc": "主机掉线、恢复、维护、租期与保卡提醒，个人机 worker 与资源异常及恢复",
      "id": "host_lease",
      "label": "主机掉线与租期"
    },
    {
      "admin": true,
      "configurable": true,
      "desc": "公共机 worker 与资源异常及恢复、续租、开关机、换节点、借用、保活守护与共享盘告警",
      "id": "fleet_ops",
      "label": "组内运维与平台操作"
    },
    {
      "admin": true,
      "configurable": true,
      "desc": "后台采集、维护异常、看板宿主机体检与主备服务租约切换",
      "id": "service",
      "label": "看板服务与主备"
    },
    {
      "admin": false,
      "configurable": false,
      "desc": "手动触发的推送连通性测试（不受类别开关静音影响）",
      "id": "test",
      "label": "测试推送"
    }
  ],
  "report_triage": {
    "pending": "待处理",
    "statuses": [
      [
        "accepted",
        "已采纳",
        "ok"
      ],
      [
        "fixed",
        "已修复",
        "ok"
      ],
      [
        "deployed",
        "已部署",
        "ok"
      ],
      [
        "closed",
        "已完成",
        "mute"
      ],
      [
        "duplicate",
        "重复",
        "mute"
      ],
      [
        "out_of_scope",
        "超出范围",
        "mute"
      ],
      [
        "wontfix",
        "暂不做",
        "mute"
      ],
      [
        "need_info",
        "待补充",
        "warn"
      ]
    ]
  },
  "wait_states": [
    [
      "per_host",
      "本机并发已满",
      "info",
      "等本机这条清单的任务收尾，其他主机仍可接单"
    ],
    [
      "job_time_unknown",
      "缺少时长",
      "bad",
      "缺少 est_min，且无同项目同基础名、同 tag 或同用户同脚本的近期成功实测时长或超限记录。请填写 est_min 或选择不限时长的授权池。"
    ],
    [
      "job_canary_wait",
      "等待同类试跑",
      "mute",
      "本池已有同类任务试跑，等它成功后再并行。其他合规池仍可认领。"
    ],
    [
      "job_too_long",
      "超过时长上限",
      "bad",
      "超过本池单格时长上限。单格准入取声明的 est_min 与同项目同基础名、同 tag 或同用户同脚本的近期成功实测时长或超限记录的最大值。运行中达到上限时继续运行，本池拦截后续同类。禁止调低 est_min、改名、换 tag 或假拆段绕限。超限请拆短任务或改投其他授权池。确属不可拆分的长单步，请联系管理员。"
    ],
    [
      "dep_fail",
      "依赖失败",
      "bad",
      "前置依赖失败或成环"
    ],
    [
      "miss",
      "缺文件",
      "bad",
      "缺少依赖文件"
    ],
    [
      "lease",
      "超租期",
      "bad",
      "截止前跑不完"
    ],
    [
      "nofit",
      "规格不符",
      "bad",
      "当前主机资源规格不足"
    ],
    [
      "paused",
      "已暂停",
      "mute",
      "已暂停或停止放行"
    ],
    [
      "dep",
      "等依赖",
      "warn",
      "等待前置依赖完成"
    ],
    [
      "excl",
      "等独占排空",
      "warn",
      "等待独占资源排空"
    ],
    [
      "gang",
      "等成组齐备",
      "info",
      "等待成组任务齐备"
    ],
    [
      "tag",
      "等并发上限",
      "info",
      "等待同类任务并发配额"
    ],
    [
      "vram",
      "等显存",
      "info",
      "等待可用显存"
    ],
    [
      "cpu",
      "等 CPU",
      "info",
      "等待可用 CPU"
    ],
    [
      "scratch",
      "等暂存空间",
      "info",
      "等待在跑任务释放暂存空间"
    ],
    [
      "nofit_scratch",
      "暂存空间不足",
      "bad",
      "本机暂存空间不足或余量未知"
    ],
    [
      "ram",
      "等内存",
      "info",
      "等待可用内存"
    ],
    [
      "fair",
      "公平排位",
      "info",
      "按公平份额排队等待"
    ],
    [
      "backlog",
      "待认领",
      "mute",
      "共享队列待认领排队"
    ],
    [
      "other",
      "资源等待",
      "info",
      "等待可用资源"
    ]
  ]
};
