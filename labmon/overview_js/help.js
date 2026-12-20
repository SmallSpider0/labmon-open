/* ---------- 问号微提示、按角色显示的使用说明、按需展开的图文导览 ---------- */
// 单一真相源（docs/concepts.md 第 200 条），由 CI 校验零死 key / 零孤儿 key、路由有效及权限隔离。
const helpIsAdmin = () => isAdminView();

// 新用户上手说法：首页「开始使用」、接入指引与帮助「快速开始」共用此对象。
const ONBOARD_KEYS = {
  account: "onboard.account",
  hosts: "onboard.hosts",
  ssh: "onboard.ssh",
  projectRule: "onboard.project_rule",
  projectReuse: "onboard.project_reuse",
  projectGroups: "onboard.project_groups",
  never: "onboard.never",
  manual: "onboard.manual",
};
function onboardText(field, opts) {
  const key = Object.prototype.hasOwnProperty.call(ONBOARD_KEYS, field) ? ONBOARD_KEYS[field] : `onboard.${field}`;
  return t(key, undefined, opts);
}
function onboardAiItems(opts) {
  return [
    t("onboard.ai_1", undefined, opts),
    t("onboard.ai_2", undefined, opts),
    t("onboard.ai_3", undefined, opts),
  ];
}
const ONBOARD = {
  get account() { return onboardText("account"); },
  get hosts() { return onboardText("hosts"); },
  get ssh() { return onboardText("ssh"); },
  get projectRule() { return onboardText("projectRule"); },
  get projectReuse() { return onboardText("projectReuse"); },
  get projectGroups() { return onboardText("projectGroups"); },
  get ai() { return onboardAiItems(); },
  get never() { return onboardText("never"); },
  get manual() { return onboardText("manual"); },
};

// 页面上列出 ONBOARD 条目（首页「开始使用」用）；labmon login 按命令样式显示
const onboardList = (items, tag = "ul") => `<${tag} class="onboard-list">${items.map(x => `<li>${esc(x).replace("labmon login", "<code>labmon login</code>")}</li>`).join("")}</${tag}>`;

const HELP_INTRO_URL = "intro.html";
const HELP_SEC_ALIAS = {colab: "standalone", account: "faq"};

// 抽屉内原地按需展开的图文教程与架构/算法小节（首次展开时经 api() 拉取 intro.html 并内存缓存，Shadow DOM 隔离）
const HELP_DEEP_SPECS = {
  quick: {label: "图文：AI 3 步上手与时间线色块图例", ids: ["quick-visuals"]},
  board: {label: "图文：看板上看到什么", ids: ["board"]},
  arch: {label: "图文：整体架构与各部分配合", ids: ["what", "parts"]},
  algo: {label: "图文：调度与算法原理（20 节详解）", ids: ["algos"], algoToc: true},
  colab: {label: "图文：Google Colab 是什么、怎么配合用", ids: ["colab-guide"]},
  push: {label: "图文：手机推送怎么配（Bark / ntfy 手把手图解）", ids: ["push-guide"]},
  full: {label: "展开完整架构、算法与全套图文指南", full: true},
};

const HELP_SECTIONS = [
  {
    id: "quickstart",
    title: "快速开始",
    short: "快速开始",
    admin: false,
    pages: ["home", "p"],
    intro: "你和 AI 管代码与数据，labmon 管排队、分卡和盯进度。",
    blocks: [
      {h: "1. 准备账号和算力", items: [ONBOARD.account, ONBOARD.hosts, ONBOARD.ssh]},
      {h: "2. 让 AI 帮接项目", items: [...ONBOARD.ai, ONBOARD.projectRule + ONBOARD.projectReuse, ONBOARD.never, ONBOARD.manual]},
      {
        h: "3. 看进度与加项目",
        items: [
          "在总览看告警，点项目看时间线。新课题可点「+ 新项目」复制接入指令。",
          ONBOARD.projectGroups,
          "用「主机 → + 接入主机」添加电脑或外部机，点主机卡看「这台能做什么」。",
        ],
      },
    ],
    deeps: ["quick"],
    links: [["总览", "#/"], ["我的账号", "#/me"]],
  },
  {
    id: "overview",
    title: "看懂排队与状态",
    short: "排队与状态",
    admin: false,
    pages: ["home", "log", "host", "hosts:all"],
    intro: "大家怎么轮流用卡、任务为什么在等，以及主机状态怎么看。",
    blocks: [
      {
        h: "怎么轮流用卡",
        items: [
          "多人争卡时不抢占、分两层排：先比人（竞争期衰减卡·时 ÷ 人员权重，默认 24 小时减半），再比同人项目；单人独用不记人层竞争账。",
          "总览和算力池的池名旁看负载灯，悬停看排队和预计空卡时间。池卡右上看近 24 小时占卡与算力，点图例看个人用量。",
          "想先跑某个项目，到「项目与调度」点「调度 ▾」选「优先」。「暂停」只拦新任务。",
        ],
      },
      {
        h: "为什么在等",
        items: [
          "在「排队中」看等待原因和预计开跑时间。缺文件或前置任务失败时，先修上游。",
          "点项目页「全部完成」看预计区间。外部占卡或任务时长不明时，完成时间可能推迟。",
        ],
      },
      {
        h: "主机状态与告警",
        items: [
          "顶栏横幅同步展示全站公告、计划维护与暂停提醒；多条可展开，常规通知关闭后仅在本机当前账号隐藏。",
          "点总览顶部指标卡可展开算力、运行/排队、租期或配额与告警明细抽屉；满卡时自动提示最快空卡与可拼显存。",
          "未挂 labmon wait 且正常在跑时仅显示灰色「未挂会话」徽章；若实验跑完或出异常且会话未领走会立即告警推送。",
          "点运行中任务旁的终端图标（>_）看实时日志，任务结束后可在项目页看快照；点主机看逐卡显存、归属与暂停原因（进程不可见时显示中性灰块，不算外部占卡），点「自定义」可分别调整手机和电脑的总览。",
          "项目页点「立即采集」后可以继续浏览，完成时自动刷新。管理员也能在总览采集。",
          "历史告警到「记录」搜。查每次排队等待选「全部原始」，记录不连续时搜「事件缺口」。",
        ],
      },
    ],
    deeps: ["board", "arch", "algo"],
    links: [["总览", "#/"], ["问题报告", "#/log?view=report"], ["记录", "#/log"]],
  },
  {
    id: "standalone",
    title: "接自己的电脑和服务器",
    short: "接入主机",
    admin: false,
    pages: ["hosts:custom", "colab"],
    intro: "接入个人电脑或外部服务器一起排队，以及 Google Colab 用法。",
    blocks: [
      {
        h: "接入个人电脑或外部服务器",
        items: [
          "在「主机」点「+ 接入主机」，选类型后复制指令给 AI，也可手动填写。",
          "个人电脑可主动连看板，适合分流数据预处理、出图、轻评测与小模型实验；外部机也可用专用 SSH 公钥授权，无需交出私钥。",
        ],
      },
      {
        h: "防卡顿、共享与成员权重",
        items: [
          "编辑主机时可限制 CPU、内存和显存。勾「原地直跑」可沿用现有代码目录。",
          "个人机点「共享给…」选成员，机主项目优先。公共固定机到「算力池 → 共享主机」配置。",
        ],
      },
      {
        h: "外租机与 Google Colab",
        items: [
          "外租机填好到期时间，看板会拦住预计跑不完的新任务。续费需自己办理。",
          "去侧栏「Colab池」接入个人池或接受共享邀请：用他人共享池只需确认 Google 邮箱，不用装 Colab 工具；池主可复制指令给 AI 接入。Windows 守护登录自启，看板安装版空闲时自动升级。",
          "配好云盘自动同步后，开跑前拉输入、运行中存断点、结束后自动回传产物与日志，一键复制给 AI 即可取回；断网时实例会自动收尾停机避免空烧额度。",
        ],
      },
    ],
    deeps: ["colab"],
    links: [["主机", "#/hosts"], ["独立主机", "#/hosts/custom"], ["Colab池", "#/colab"], ["接入主机", "#/ext/new"]],
  },
  {
    id: "faq",
    title: "常见问题",
    short: "常见问题",
    admin: false,
    pages: ["me"],
    intro: "排查排队、控制任务、开通知和更新命令行的速查。",
    blocks: [
      {
        h: "排队不动 / 暂停与重跑",
        items: [
          "进项目页看等待原因。修好后用 labmon queue retry 重跑，有修复缓冲期时可优先续跑。再失败会再提醒。回执异常时命令不会自动重发，请先核对清单。",
          "要让在跑任务自然结束，点「暂停」。需要中断时先确认任务名，再用 labmon queue kill（Colab 池默认仅停此单保卡续跑，加 --release 才停止并释卡；若清理或同步异常可能转为异常释卡并告警）。",
        ],
      },
      {
        h: "手机通知、外观与更新",
        items: [
          "在「我的账号 → 通知推送」配好 Bark 或 ntfy，点「测试推送」。私人机 worker、资源阻塞和 Colab 池提醒请开启「主机掉线与租期」。管理员在「组内运维与平台操作」收公共机和共享盘告警，在「看板服务与主备」收采集与维护告警。",
          "点账号行右侧的太阳或月亮（手机在「更多」底部，独立项目页在顶栏）可切跟随系统、昼夜定时、浅色或深色；Windows/Linux 默认昼夜定时（19:00–07:00 深色，可自定起止小时）。",
          "「安全与令牌」可改口令或吊销登录。命令行提示版本过旧时运行 labmon update。",
        ],
      },
    ],
    deeps: ["push"],
    links: [["我的账号", "#/me"], ["总览", "#/"]],
  },
  {
    id: "scm",
    title: "平台服务器与自动运维",
    short: "平台与运维",
    admin: true,
    pages: ["hosts:scm", "disk"],
    intro: "组内平台服务器的巡检、保活守护、借用、自动续租与异常拉起。",
    blocks: [
      {
        h: "巡检与平台操作",
        items: [
          "在「更多 ▾」点「与平台核对」刷新作业列表；确认「平台已停」的旧登记不计入配额，可在告警条或详情「更多 ▾」移除登记。",
          "「+ 开新的」按 GPU 卡数核算配额；满卡池尾部可直接点「满卡 · 挂自动抢卡」。",
        ],
      },
      {
        h: "保活、借用与自动运维",
        items: [
          "内网用 labmon pool pause pool:lab --minutes 30 暂停新放行。加 --allow proj-a 只放行指定项目，用 labmon pool resume pool:lab 提前恢复。",
          "借用或操作组员正在跑实验的主机前，先与机主说好。保活按卡让路。",
          "续租会清空容器本地盘。先保存结果，单台可在详情「更多 ▾」选「本期不续」。",
          "新作业已运行但 worker 没起来时，自用与升格常驻主机点「继续恢复」。借用机等采集恢复。",
          "若显示「待恢复放行」，补好文件或改清单后点「恢复放行」。「取消预备」不能解除保护。",
          "「自动抢卡」支持迁移或补开。命中即提交，空卡被抢完就等下轮。新机就绪后再复核、停旧。",
          "支持维护的常驻主机在详情抽屉「主机维护」区可安排维护、取消、完成核验或恢复自动维护（仅内网管理员）。",
        ],
      },
    ],
    deeps: ["board", "algo"],
    links: [["平台服务器", "#/hosts/scm"], ["自动抢卡", "#/hosts/scm/grab"], ["自动运维", "#/hosts/scm/auto"], ["批量续租", "#/hosts/scm/renew"], ["存储", "#/disk"]],
  },
  {
    id: "pool",
    title: "算力池与成员权重",
    short: "算力池",
    admin: true,
    pages: ["pool"],
    intro: "顶栏切换共有池与共享主机，多项时用顶部切换条单选查看。",
    blocks: [
      {
        h: "模式与共享队列",
        items: [
          "独占池只接受池入口，开放池也能直投单机。主动连接的 Agent 主机不能入池。",
          "单条多卡任务（gpus=N）只在同一台物理机运行，不跨机拼卡。",
          "认领主机失联满 10 分钟会冻结任务。核对后，重跑用 labmon queue retry --force，移除用 labmon queue rm --force。",
          "内网管理员可在主机详情「撤回常驻」。先把主机移出池，等任务跑完。",
        ],
      },
      {
        h: "权重、水位与历史",
        items: [
          "在「共享主机」点「+ 添加共享主机」，选机器和开放成员。点「编辑」可改权重或收回共享，机器仍保留。",
          "公平份额表按池或单机显示竞争顺位、权重、平均等待和累计用量。",
          "右栏默认看成员历史占用（24h/7天，可点图例独看并切占卡/占核），支持切 GPU/显存/CPU/内存曲线；每卡明细默认折叠按池记忆。",
        ],
      },
    ],
    deeps: ["board", "algo"],
    links: [["算力池", "#/pool"], ["新建算力池", "#/pool/new"]],
  },
  {
    id: "people",
    title: "人员与公网权限",
    short: "人员与权限",
    admin: true,
    pages: ["people"],
    intro: "管理组内人员名册、账号绑定、用量口径与公网操作许可。",
    blocks: [
      {
        h: "账号绑定、接入指引与用量口径",
        items: [
          "先登记人员再开账号。提示历史引用时，按清单清理后重试。换人请用新账号名，以免看到旧报告和推送回执。",
          "还没配好连服务器 SSH 的成员，在「账号与权限」开启「连服务器 SSH」。私下发固定私钥，接入指引不含私钥和设置码。",
          "近 30 天使用记录不含个人电脑和 Colab。公平份额只比较竞争期间的用量。",
        ],
      },
      {
        h: "公网操作许可与全站公告",
        items: [
          "日常在实验室用内网入口；公网入口默认仅在实验室外用手机看进度（建议添加到主屏幕存为网页 App）。公网平台操作须先在内网开许可，算力池、全站公告、部署和账号管理仍限内网。",
          "在内网打开「全站公告」，填正文即可向全员发布，默认立即生效 24 小时。展开「高级选项」可选快捷模板、限定池或主机、设置时间和推送。",
        ],
      },
    ],
    links: [["人员与账号", "#/people"], ["全站公告", "#/announcements"], ["问题报告", "#/log?view=report"], ["记录", "#/log"]],
  },
];

const HELP_TIPS = {
  home_hosts: {
    title: "主机状态与显存条怎么看",
    def: "点主机看逐卡显存和「这台能做什么」。",
    pts: [
      "管理员可暂停整池或单机的新任务。查看等待原因和恢复时间，获准项目仍按正常顺序排队。",
    ],
    sec: "overview",
    deep: "board",
  },
  home_tl: {
    title: "总览时间线与推演排队",
    def: "红线是现在，左实右推演；本人条左端带实色竖杠。",
    pts: [
      "图例本人置顶标「我」，悬停高亮、点击锁定聚焦（再点或 Esc 取消）。",
      "虚线为池预计，拖/切长窗流式加载；纯彩分人/项目，红✕失败、黄⊘停下。",
    ],
    sec: "overview",
    deep: "board",
  },
  home_custom: {
    title: "自定义总览与多端布局",
    def: "按桌面端与手机端分别保存模块顺序和显隐，实时生效。",
    pts: [
      "拖拽或点上下键调序，告警与系统横幅固定置顶不可隐藏。",
      "星标置顶跨端共用，手机折叠主机时置顶项优先露出。",
    ],
    sec: "overview",
    deep: "board",
  },
  sched: {
    title: "公平份额怎么决定谁先跑",
    def: "两层排序不抢占：先比人（竞争衰减卡·时÷权重，默认24h减半），再比项目。",
    pts: [
      "单人独用不记人账；同人「优先」先，其余按全量衰减卡·时÷项目权重。",
      "队首满 30 分立屏障，短任务预计提前完可插空放行。",
    ],
    sec: "overview",
    deep: "algo",
  },
  disk_overview: {
    title: "存储与 Google Drive 怎么看",
    def: "分容量带、公共资源与空间分布三块。",
    pts: [
      "公共固定机按人看热盘，独享机按项目看；外挂盘单列不占本盘容量、面积与告警。",
      "单击图联动右表，双击或点 ⤢ 放大；点 ↗ 开明细。",
    ],
    sec: "scm",
    userSec: "overview",
    deep: "board",
  },
  host_caps: {
    title: "这台能做什么（机型差异）",
    def: "连接方式、共享盘和平台类型决定能用哪些功能。",
    pts: [
      "独立主机和主动连接的 Agent 不能入池。不支持的项目旁边会列出原因。",
    ],
    sec: "quickstart",
  },
  host_local_disk: {
    title: "容器本地盘：续租会清空什么",
    def: "平台续租、关机或换节点会清空容器本地盘。",
    pts: [
      "缓存留在本地盘，重要模型和日志先存到共享盘，再确认清空。",
    ],
    sec: "overview",
  },
  pool_mode: {
    title: "算力池「独占 / 开放」怎么选",
    def: "独占池统一从池入口交清单，开放池还可直投单台。",
    pts: [
      "池内主机逐行认领，par 限制这份清单在全池同时运行的行数。",
      "单条多卡任务只在同一台物理机运行，不跨机拼卡。",
    ],
    sec: "pool",
    userSec: "overview",
    deep: "algo",
  },
  pool_weight: {
    title: "成员调度权重怎么调",
    def: "多人争卡时按权重分配份额，默认权重为 1。",
    pts: [
      "权重 2 的目标卡·时是权重 1 的两倍，调整不打断在跑任务。",
      "共享主机默认同步主共有池权重，竞争账仅计本机。选「本机单独配置」可改权重或恢复均分。",
    ],
    sec: "pool",
    userSec: "overview",
  },
  pool_edit: {
    title: "算力池主机、目录与权限设置",
    def: "同池常驻主机须共用共享调度目录，独占模式统一从池入口排队。",
    pts: [
      "新项目默认用本人目录。普通成员不能提交到已归他人的共享盘目录。",
      "移出主机或调权重不打断在跑任务，新任务立即按新规则排。",
    ],
    sec: "pool",
    userSec: "overview",
  },
  pool_hist_usage: {
    title: "成员历史占用怎么看",
    def: "按时段展示平均占卡或占核。让卡尾段不计卡，同卡超一张时按占比分摊。",
    pts: [
      "点击下方图例可独看单人趋势，再点还原；同池成员可看各人占用，退池余量并入「其他/已退池」。",
    ],
    sec: "pool",
    userSec: "overview",
  },
  scm_renew: {
    title: "续租提醒与续租后恢复",
    def: "常规自动续租仅显温和徽章不弹红警；遇阻塞、报错或「待恢复放行」才告警。",
    pts: [
      "新作业已运行但 worker 未启，自用/升格机点「继续恢复」，借用机等采集；待放行先补文件再放行。",
    ],
    sec: "scm",
    userSec: "overview",
    deep: "board",
  },
  proj_queues: {
    title: "可用算力范围与已登记清单",
    def: "上方选项目能用的主机或池，下方查看已登记清单。",
    pts: [
      "在「管理」选「不用这台」可撤掉登记。共享盘主机失联时可由同盘主机代办。",
    ],
    sec: "overview",
    deep: "board",
  },
  proj_config: {
    title: "网页改项目配置会写去哪",
    def: "保存会更新看板上的 monitor.toml，实验会话同步时取回。",
    pts: [
      "里程碑可在时间轴拖动改日期或点空白处新增，只读字段请改配置文件。",
    ],
    sec: "quickstart",
  },
  proj_owner: {
    title: "项目归属影响哪些统计与权限",
    def: "项目归属决定成员能看到的项目，也影响公平份额。",
    pts: [
      "同一人名下的项目合计用量，多开项目不会多分卡。",
      "卡·时和核·时永久保留。同卡拼跑合计最多算一张卡，让卡或挂起后停计卡时。",
    ],
    sec: "people",
    userSec: "overview",
  },
  ext_transport: {
    title: "主动连和 SSH 怎么选",
    def: "个人电脑或内网机选「主动连」，无需开放 SSH。",
    pts: [
      "看板能直接连到主机时也可选 SSH，只需在目标机授权看板生成的公钥。",
    ],
    sec: "standalone",
  },
  ext_quota: {
    title: "防卡顿上限填多少合适",
    def: "给桌面应用留出资源，避免训练拖慢电脑。",
    pts: [
      "建议至少留 2 核 CPU 和 4 GiB 内存。显存也可单独设上限。",
    ],
    sec: "standalone",
  },
  ext_outside: {
    title: "何时需要勾选「原地直跑」",
    def: "代码已经在电脑上，想沿用现有目录时勾选。",
    pts: [
      "实验从原目录运行，状态和日志另存到工作目录的 runs/。",
    ],
    sec: "standalone",
  },
  ext_lease: {
    title: "外租机到期保护怎么用",
    def: "填到期时间后，看板会提醒你，并拦住预计跑不完的新任务。",
    pts: [
      "外租机需自行续费。到期前先把重要结果转存出去。",
    ],
    sec: "standalone",
  },
  ai_onboard: {
    title: "怎样让 AI 帮忙接入",
    def: "复制指令交给 AI，本人按提示在终端运行 labmon login。",
    pts: [
      "按论文或课题建一个项目，同课题新实验直接追加到原项目。",
      "口令、设置码、令牌和私钥内容别贴给 AI。配 SSH 只提供私钥文件路径。",
    ],
    sec: "quickstart",
    deep: "quick",
  },
  colab_overview: {
    title: "怎么用这个池",
    def: "不用在网页手动抢卡。任务进队自动抢卡，跑完空闲后释卡。",
    pts: [
      "装好 labmon skill，实验 AI 用 labmon colab pools 自动查可用池。",
      "项目限制算力范围时才需在项目设置勾选此池。",
    ],
    sec: "standalone",
    deep: "colab",
  },
  colab_invite_drive: {
    title: "成员邀请与个人共享云盘目录",
    def: "接受邀请并填 Google 邮箱后，才开通算力并自动共享个人目录。",
    pts: [
      "退出或被移出后自动撤销托管授权，已保存的历史结果仍会保留。",
      "成员可写本人目录，公共资源只读。",
    ],
    sec: "standalone",
    deep: "colab",
  },
  colab_auto_sync: {
    title: "自动同步、推代码与结果取回",
    def: "开跑前拉输入、运行中存断点、结束后自动回传产物和日志到云盘。",
    pts: [
      "用 --project 传源码，--public 投放资源。",
      "云盘凭据留在本机。",
    ],
    sec: "standalone",
    deep: "colab",
  },
  colab_queue_grab: {
    title: "抢卡策略",
    def: "限定允许自动开启的机型与默认顺位，未勾选不会开启。",
    pts: [
      "拖拽手柄或点 ↑↓ 调序，未选可直接拖入；# gpu=/# vram= 优先匹配。",
      "多人按近 7 天用量除以权重排队，等满 30 分钟优先。",
    ],
    sec: "standalone",
    deep: "colab",
  },
  colab_guard: {
    title: "供给端防休眠与离线停机保护",
    def: "托管卡运行自动防休眠，短断网续连，超 3 分钟暂停派新单。",
    pts: [
      "避让未命名会话（?），冲突时暂停派单，池主可见原因。",
      "久断网先确认同步再停机，防空烧额度。",
      "自动同步临时失败两次或满 60 秒提醒。",
    ],
    sec: "standalone",
    deep: "colab",
  },
  colab_policy: {
    title: "同卡并行与释卡",
    def: "按资源余量和 par= 并行。同用户同项目共享输入，日志和断点按任务分开。",
    pts: [
      "写 vram= 或有峰值才拼卡，excl=gpu 独占。",
      "可设超时和 CU 上限，空闲设 0 立即释卡。",
    ],
    sec: "standalone",
    deep: "colab",
  },
  colab_cu: {
    title: "Colab 额度、共享池与按人拆账",
    def: "额度由池主账号提供，共享时按成员实际占卡时长自动拆账。",
    pts: [
      "池主配置本机供给端后即可自动开卡；成员接邀请填邮箱就能排队。",
      "额度仅在本池结算，不计入实验室固定算力池的公平份额。",
    ],
    sec: "standalone",
    deep: "colab",
  },
  colab_drive: {
    title: "Google Drive 两区空间与回收站",
    def: "个人盘与共享池目录两区隔离，点白名单目录原地展开子目录。",
    pts: [
      "仅池主看总配额、30 天走势、成员汇总与回收站清理；成员仅看本人与公共目录。",
      "用 public= 声明，从 $LABMON_PUBLIC 读取。",
    ],
    sec: "standalone",
    deep: "colab",
  },
  colab_instances: {
    title: "Colab 实例、近期历史与释卡",
    def: "满 22 小时不接新单，手工卡年龄未知时只接无估时任务。",
    pts: [
      "可切到「近期历史」回看已结束实例并点开详情。",
      "「停单保卡」仅停任务，「释卡」停机清空本地盘；异常留限时抢救窗。",
    ],
    sec: "standalone",
    deep: "colab",
  },
  colab_usage: {
    title: "Colab 趋势与按人 CU 用量怎么算",
    def: "按额度差分与成员运行时长权重守恒拆账，不计入实验室公平份额。",
    pts: [
      "多人池点击下方图例可独看一人趋势，再点一次恢复堆叠。",
      "GPU 与显存利用率按时段汇总，无运行记录的时段留空不补零。",
    ],
    sec: "standalone",
    deep: "colab",
  },
  scm_ops: {
    title: "「与平台核对」会做什么",
    def: "「与平台核对」更新作业列表，不打断实验。",
    pts: [
      "异常见告警；内网管理员可登记或纳管未登记作业。",
      "确认「平台已停」的旧登记不计入配额，可一键「移除登记」。",
    ],
    sec: "scm",
  },
  scm_borrow: {
    title: "借用组内服务器怎么用、怎么还",
    def: "先和机主约好时间和用量，再选项目借入。",
    pts: [
      "选「跑完就还」可以等任务结束。「现在停」会中断任务。",
    ],
    sec: "scm",
  },
  scm_auto: {
    title: "自动运维的触发条件与安全边界",
    def: "受管池主机默认自动续租，单台可选「本期不续」。",
    pts: [
      "强续可能中断长任务。收到提醒请拆分或核查共享盘断点。",
      "故障待修开启拉起时约每分钟巡检。提交前可重试或候补，提交后停用自动重试。解除待修即唤醒。",
    ],
    sec: "scm",
  },
  scm_grab: {
    title: "目标池自动抢卡怎么工作",
    def: "按序检查最多 5 档，命中即提交。被抢完不计错，次优档可续挂更优档。",
    pts: [
      "外部换作业撤销强停授权，空闲即迁移。源机身份变更时暂停核对。",
      "静止态任务可在线改目标池与固定间隔（最低 15 秒）。",
    ],
    sec: "scm",
    deep: "algo",
  },
  host_maint: {
    title: "主机优雅维护",
    def: "预约窗口并等待在跑任务自然结束后再维护或重启。",
    pts: [
      "主机卡与共享主机卡展示待重启风险、维护窗口、排空进度与异常暂停状态。",
      "内网管理员在主机详情抽屉「主机维护」区发起维护、取消、完成核验或恢复自动维护。",
    ],
    sec: "scm",
  },
  acc_tokens: {
    title: "访问令牌什么时候需要手动创建",
    def: "日常用 labmon login 获取令牌。",
    pts: [
      "独立脚本按需创建最小权限令牌。原文只显示一次，怀疑泄露就点「吊销」。",
      "管理员令牌默认 1 小时过期；内网可显式签发长期有效（可随时吊销）。",
    ],
    sec: "faq",
  },
  acc_push: {
    title: "Bark / ntfy 推送密钥怎么拿",
    def: "Bark 填设备 Key，ntfy 填已订阅的随机主题名。",
    pts: [
      "Bark 只复制域名后那一段。保存后点「测试推送」，确认手机收到了消息。",
    ],
    sec: "faq",
    deep: "push",
  },
  acc_sess_push: {
    title: "设置免打扰会影响系统告警吗",
    def: "这里的时段只影响实验会话主动发来的提醒。",
    pts: [
      "可以选择下班后或周末接收，掉线和租期等系统告警不受影响。",
    ],
    sec: "faq",
    deep: "push",
  },
  acc_sessions: {
    title: "浏览器登录态有效期与远程下线",
    def: "浏览器默认 30 天内免重复登录。",
    pts: [
      "发现陌生设备或忘记退出公用电脑时，点对应行的「吊销」让该设备下线。",
    ],
    sec: "faq",
  },
  acc_cli: {
    title: "命令行怎么一次性配好",
    def: "按下方命令安装，再由本人在终端运行 labmon login。",
    pts: [
      "升级用 labmon update。新装 AI 客户端后用 labmon skill sync。",
    ],
    sec: "quickstart",
    deep: "quick",
  },
  log_keep: {
    title: "如何查完整记录",
    def: "「关键动态」隐藏高频等待，查完整队列记录选「全部原始」。",
    pts: [
      "问题报告等重要记录留一年，可在「记录 → 问题报告」按待处理筛选；队列和推送留 30 天。",
      "记录不连贯时搜「事件缺口」。",
    ],
    sec: "overview",
    deep: "board",
  },
  usage_scopes: {
    title: "三套按人用量为什么不能直接相加",
    def: "近 30 天使用记录统计实验室主机，不含个人电脑和 Colab。",
    pts: [
      "公平份额看竞争期卡·时，Colab 看个人消耗。三处统计范围不同，不能直接相加。",
    ],
    sec: "people",
    userSec: "overview",
  },
  announcements: {
    title: "全站公告与可见范围",
    def: "向全员或指定池、主机的成员同步展示顶栏横幅。",
    pts: [
      "注意与紧急级别会在命令行首次运行时提示一次；紧急公告不可关闭、最长 24 小时。",
      "勾选同步手机推送后，按可见范围沿用告警通道发送。",
    ],
    sec: "people",
    userSec: "overview",
  },
};

function helpVisibleSections() {
  const adm = helpIsAdmin();
  return HELP_SECTIONS.filter(s => !s.admin || adm);
}

function helpSecFor(key) {
  const t = HELP_TIPS[key];
  if (!t) return null;
  const vis = helpVisibleSections();
  const pick = id => id && vis.some(s => s.id === id) ? id : null;
  if (!helpIsAdmin() && t.userSec) return pick(t.userSec);
  return pick(t.sec) || pick(t.userSec);
}

function helpDefaultSection(r) {
  const vis = helpVisibleSections();
  const key = r?.kind === "hosts" ? `hosts:${r.tab || "all"}` : (r?.kind || "home");
  if (key === "disk" && !helpIsAdmin()) return "overview";
  const hit = vis.find(s => (s.pages || []).includes(key));
  return hit ? hit.id : (vis[0]?.id || "quickstart");
}

function helpSecHasDeep(secId, deepKey) {
  if (!deepKey || !HELP_DEEP_SPECS[deepKey]) return false;
  if (deepKey === "full") return true;
  const s = HELP_SECTIONS.find(x => x.id === secId);
  return !!(s && (s.deeps || []).includes(deepKey));
}

// 注册到 common.js 唯一微提示引擎
helpTipConfig({
  tips: HELP_TIPS,
  closeIcon: () => icon("x"),
  moreHtml: (key, t) => {
    const sec = helpSecFor(key);
    if (!sec) return "";
    const hasDeep = helpSecHasDeep(sec, t.deep);
    const deep = hasDeep ? ` data-help-deep="${esc(t.deep)}"` : "";
    const lbl = hasDeep ? "查看图文步骤 →" : "查看详细说明 →";
    return `<div class="htip-ft"><a class="htip-more" href="${esc(DH.help(sec))}" data-help-go="${esc(sec)}"${deep}>${lbl}</a></div>`;
  },
});

/* ---------- 抽屉内原地按需展开图文教程与架构/算法 ---------- */
let HELP_INTRO_PROM = null;        // fetch + 解析 Promise 缓存（单会话只拉取一次）
let HELP_INTRO_DOC = null;         // 解析后的 {css, wrap, sections}
let HELP_AUTO_DEEP = "";           // 从微提示跳转进帮助抽屉时自动展开的图文块 id
const HELP_SHADOWS = new Set();    // 已挂载的 ShadowRoot 内嵌容器（用于同步深浅色）

function helpCurrentTheme() {
  const dt = document.documentElement?.dataset?.theme;
  if (dt === "dark" || dt === "light") return dt;
  if (typeof themeEffective === "function") return themeEffective();
  try { return window.matchMedia?.("(prefers-color-scheme: dark)")?.matches ? "dark" : "light"; } catch (e) { return "light"; }
}

function helpPruneShadows() {
  for (const el of HELP_SHADOWS) {
    if (!el.isConnected) HELP_SHADOWS.delete(el);
  }
}

function helpSyncDeepThemes() {
  helpPruneShadows();
  const th = helpCurrentTheme();
  for (const el of HELP_SHADOWS) el.setAttribute("data-theme", th);
}

try {
  const mq = window.matchMedia?.("(prefers-color-scheme: dark)");
  mq?.addEventListener?.("change", helpSyncDeepThemes);
  if (typeof MutationObserver === "function" && document.documentElement) {
    new MutationObserver(helpSyncDeepThemes).observe(document.documentElement, {attributes: true, attributeFilter: ["data-theme"]});
  }
} catch (e) {}

function helpParseIntro(html) {
  let css = "", wrap = null;
  if (typeof DOMParser === "function") {
    const doc = new DOMParser().parseFromString(html, "text/html");
    css = [...doc.querySelectorAll("style")].map(s => s.textContent || "").join("\n");
    wrap = doc.querySelector(".wrap") || doc.body;
  } else {
    const sm = html.match(/<style[^>]*>([\s\S]*?)<\/style>/i);
    css = sm ? sm[1] : "";
    wrap = {innerHTML: html};
  }
  return {css, wrap, html};
}

function helpIntroFetch({retry = false} = {}) {
  if (retry) { HELP_INTRO_PROM = null; HELP_INTRO_DOC = null; }
  if (HELP_INTRO_DOC) return Promise.resolve(HELP_INTRO_DOC);
  if (HELP_INTRO_PROM) return HELP_INTRO_PROM;
  HELP_INTRO_PROM = api(HELP_INTRO_URL, {credentials: "same-origin"}, {retry: true})
    .then(r => {
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      return r.text();
    })
    .then(html => {
      HELP_INTRO_DOC = helpParseIntro(html);
      return HELP_INTRO_DOC;
    })
    .catch(err => {
      HELP_INTRO_PROM = null;
      throw err;
    });
  return HELP_INTRO_PROM;
}

function helpBuildAlgoToc(algoSec) {
  const items = [...algoSec.querySelectorAll(".algo[id]")].map(d => {
    const h = d.querySelector("h3");
    const txt = (h?.childNodes?.[0]?.textContent || h?.textContent || d.id).replace(/[：:].*$/, "").trim();
    return `<a href="#${esc(d.id)}">${esc(txt)}</a>`;
  });
  if (!items.length) return null;
  const nav = document.createElement("nav");
  nav.className = "algo-toc";
  nav.setAttribute("aria-label", "算法小节目录");
  nav.innerHTML = items.join("");
  return nav;
}

function helpMountIntro(bodyEl, specKey, parsed) {
  const spec = HELP_DEEP_SPECS[specKey];
  if (!spec || !bodyEl) return;
  bodyEl.dataset.loaded = "1";
  // 真实浏览器使用 open Shadow DOM 彻底隔离样式与 SVG id；DOM 桩环境优雅降级
  helpPruneShadows();
  if (typeof bodyEl.attachShadow === "function" && typeof document.createElement === "function" && parsed.wrap?.cloneNode) {
    const sr = bodyEl.shadowRoot || bodyEl.attachShadow({mode: "open"});
    const oldRoot = sr.querySelector?.(".intro-embed");
    if (oldRoot) HELP_SHADOWS.delete(oldRoot);
    sr.innerHTML = "";
    const styleEl = document.createElement("style");
    styleEl.textContent = parsed.css || "";
    const root = document.createElement("div");
    root.className = "intro-embed";
    root.setAttribute("data-theme", helpCurrentTheme());
    if (spec.full) {
      root.appendChild(parsed.wrap.cloneNode(true));
    } else {
      for (const id of spec.ids || []) {
        const node = parsed.wrap.querySelector?.(`#${id}`);
        if (node) {
          const clone = node.cloneNode(true);
          if (spec.algoToc && id === "algos") {
            const toc = helpBuildAlgoToc(clone);
            const p = clone.querySelector("p.prose");
            if (toc) (p ? p.after(toc) : clone.prepend(toc));
          }
          root.appendChild(clone);
        }
      }
    }
    // 外部链接新标签打开；内部 # 锚点在 ShadowRoot 内平滑滚动，绝不改主页面 hash
    for (const a of root.querySelectorAll("a[href]")) {
      const href = a.getAttribute("href") || "";
      if (/^https?:\/\//i.test(href)) { a.setAttribute("target", "_blank"); a.setAttribute("rel", "noopener"); }
    }
    root.addEventListener("click", e => {
      const a = e.target?.closest?.("a[href]");
      if (!a) return;
      const href = a.getAttribute("href") || "";
      if (!href.startsWith("#")) return;
      e.preventDefault();
      e.stopPropagation();
      const targetId = href.slice(1);
      if (!targetId) return;
      const tgt = sr.getElementById(targetId);
      if (tgt) scrollDrawerTo(document.getElementById("drwp") || bodyEl.closest?.(".db"), tgt, 8);
    });
    sr.appendChild(styleEl);
    sr.appendChild(root);
    HELP_SHADOWS.add(root);
    bodyEl.innerHTML = "";
  } else {
    // 非 Shadow DOM 降级（测试桩等）
    bodyEl.innerHTML = `<div class="intro-embed" data-theme="${esc(helpCurrentTheme())}">${parsed.html || ""}</div>`;
  }
}

function helpDeepLoad(det, {retry = false} = {}) {
  if (!det) return;
  const specKey = det.dataset?.helpDeep;
  const bodyEl = det.querySelector?.(".help-deep-body");
  if (!specKey || !HELP_DEEP_SPECS[specKey] || !bodyEl) return;
  if (!retry && bodyEl.dataset?.loaded === "1") return;
  if (!LIVE) {
    bodyEl.dataset.loaded = "1";
    bodyEl.innerHTML = `<div class="help-deep-msg sm mut">离线静态页面无法按需拉取图文指南；请经实时看板打开，或在仓库中直接查看 <code>docs/intro.html</code>。</div>`;
    return;
  }
  bodyEl.innerHTML = `<div class="help-deep-msg sm mut">正在加载图文说明…</div>`;
  return helpIntroFetch({retry}).then(parsed => {
    if (!det.isConnected) return;
    helpMountIntro(bodyEl, specKey, parsed);
  }).catch(err => {
    if (!det.isConnected) return;
    bodyEl.innerHTML = `<div class="help-deep-msg sm">加载图文说明失败（${esc(err?.message || "网络异常")}）。<button type="button" class="btn mini-btn" data-help-deep-retry="${esc(specKey)}">重试</button></div>`;
  });
}

function helpDeepOnToggle(det) {
  if (det?.open) helpDeepLoad(det);
}

function helpDrawerSync(pane) {
  if (!HELP_AUTO_DEEP || !pane) return;
  const key = HELP_AUTO_DEEP;
  HELP_AUTO_DEEP = "";
  const det = pane.querySelector?.(`details.help-deep[data-help-deep="${key}"]`);
  if (!det) return;
  det.open = true;
  helpDeepLoad(det);
  scrollDrawerTo(pane, det, 8, {block: "nearest"});
}

function helpDeepBlock(specKey, {foot = false} = {}) {
  const spec = HELP_DEEP_SPECS[specKey];
  if (!spec) return "";
  return `<details class="help-deep${foot ? " help-deep-foot" : ""}" data-help-deep="${esc(specKey)}">`
    + `<summary class="help-deep-sum">${icon("chev")}<span>${esc(spec.label)}</span></summary>`
    + `<div class="help-deep-body" data-own></div>`
    + `</details>`;
}

function helpDrawer(secId) {
  helpPruneShadows();
  const vis = helpVisibleSections();
  const target = HELP_SEC_ALIAS[secId] || secId;
  const cur = vis.find(s => s.id === target) || vis.find(s => s.id === helpDefaultSection(BG || route())) || vis[0];
  const adm = helpIsAdmin();
  const tabs = vis.map(s => {
    const on = s.id === cur.id;
    return `<a class="help-tab${on ? " on" : ""}" href="${esc(DH.help(s.id))}"${on ? ' aria-current="page"' : ""}>${esc(s.short || s.title)}</a>`;
  }).join("");
  const blocks = (cur.blocks || []).map(b => `<section class="help-blk"><h3>${esc(b.h)}</h3><ul>${b.items.map(x => `<li>${esc(x)}</li>`).join("")}</ul></section>`).join("");
  const deeps = (cur.deeps || []).length
    ? `<div class="help-deeps">${cur.deeps.map(k => helpDeepBlock(k)).join("")}</div>` : "";
  const secLinks = (cur.links || []).map(([lbl, href]) => `<a class="btn mini-btn" href="${esc(href)}">${esc(lbl)}</a>`);
  const links = secLinks.length ? `<div class="help-links">${secLinks.join("")}</div>` : "";
  const idx = vis.findIndex(s => s.id === cur.id);
  const prev = idx > 0 ? vis[idx - 1] : null, next = idx >= 0 && idx < vis.length - 1 ? vis[idx + 1] : null;
  const pager = (prev || next)
    ? `<div class="help-pager">${prev ? `<a class="btn mini-btn" href="${esc(DH.help(prev.id))}">← ${esc(prev.short || prev.title)}</a>` : ""}${next ? `<a class="btn mini-btn" href="${esc(DH.help(next.id))}">${esc(next.short || next.title)} →</a>` : ""}</div>`
    : "";
  const foot = `<div class="help-foot">${helpDeepBlock("full", {foot: true})}${pager}</div>`;
  return dHead(`<span class="fav">${icon("help")}</span>`, "使用说明", adm ? "常用指南、算力池与平台运维" : "快速上手、排队状态与常见问题")
    + `<div class="db help-db" id="help-drawer" data-help-sec="${esc(cur.id)}">`
    + `<nav class="help-tabs" aria-label="使用说明目录">${tabs}</nav>`
    + `<div class="card help-card"><div class="help-chd"><h2>${esc(cur.title)}</h2><p class="sm mut">${esc(cur.intro)}</p></div>${blocks}${deeps}${links}</div>`
    + foot
    + `</div>`;
}
