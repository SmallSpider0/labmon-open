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
  quick: {get label() { return t("help.deep_quick"); }, ids: ["quick-visuals"]},
  board: {get label() { return t("help.deep_board"); }, ids: ["board"]},
  arch: {get label() { return t("help.deep_arch"); }, ids: ["what", "parts"]},
  algo: {get label() { return t("help.deep_algo"); }, ids: ["algos"], algoToc: true},
  colab: {get label() { return t("help.deep_colab"); }, ids: ["colab-guide"]},
  push: {get label() { return t("help.deep_push"); }, ids: ["push-guide"]},
  full: {get label() { return t("help.deep_full"); }, full: true},
};

const HELP_SECTIONS = [
  {
    id: "quickstart",
    get title() { return t("help.sec_quickstart_title"); },
    get short() { return t("help.sec_quickstart_short"); },
    admin: false,
    pages: ["home", "p"],
    get intro() { return t("help.sec_quickstart_intro"); },
    get blocks() {
      const rulePair = langResolved() === "en" ? `${ONBOARD.projectRule} ${ONBOARD.projectReuse}` : `${ONBOARD.projectRule}${ONBOARD.projectReuse}`;
      return [
        {h: t("help.sec_quickstart_b1_h"), items: [ONBOARD.account, ONBOARD.hosts, ONBOARD.ssh]},
        {h: t("help.sec_quickstart_b2_h"), items: [...ONBOARD.ai, rulePair, ONBOARD.never, ONBOARD.manual]},
        {
          h: t("help.sec_quickstart_b3_h"),
          items: [
            t("help.sec_quickstart_b3_1"),
            ONBOARD.projectGroups,
            t("help.sec_quickstart_b3_3"),
          ],
        },
      ];
    },
    deeps: ["quick"],
    get links() { return [[t("help.link_overview"), "#/"], [t("help.link_me"), "#/me"]]; },
  },
  {
    id: "overview",
    get title() { return t("help.sec_overview_title"); },
    get short() { return t("help.sec_overview_short"); },
    admin: false,
    pages: ["home", "log", "host", "hosts:all"],
    get intro() { return t("help.sec_overview_intro"); },
    get blocks() {
      return [
        {
          h: t("help.sec_overview_b1_h"),
          items: [
            t("help.sec_overview_b1_1"),
            t("help.sec_overview_b1_2"),
            t("help.sec_overview_b1_3"),
          ],
        },
        {
          h: t("help.sec_overview_b2_h"),
          items: [
            t("help.sec_overview_b2_1"),
            t("help.sec_overview_b2_2"),
          ],
        },
        {
          h: t("help.sec_overview_b3_h"),
          items: [
            t("help.sec_overview_b3_1"),
            t("help.sec_overview_b3_2"),
            t("help.sec_overview_b3_3"),
            t("help.sec_overview_b3_4"),
            t("help.sec_overview_b3_5"),
            t("help.sec_overview_b3_6"),
          ],
        },
      ];
    },
    deeps: ["board", "arch", "algo"],
    get links() { return [[t("help.link_overview"), "#/"], [t("help.link_report"), "#/log?view=report"], [t("help.link_log"), "#/log"]]; },
  },
  {
    id: "standalone",
    get title() { return t("help.sec_standalone_title"); },
    get short() { return t("help.sec_standalone_short"); },
    admin: false,
    pages: ["hosts:custom", "colab"],
    get intro() { return t("help.sec_standalone_intro"); },
    get blocks() {
      return [
        {
          h: t("help.sec_standalone_b1_h"),
          items: [
            t("help.sec_standalone_b1_1"),
            t("help.sec_standalone_b1_2"),
          ],
        },
        {
          h: t("help.sec_standalone_b2_h"),
          items: [
            t("help.sec_standalone_b2_1"),
            t("help.sec_standalone_b2_2"),
          ],
        },
        {
          h: t("help.sec_standalone_b3_h"),
          items: [
            t("help.sec_standalone_b3_1"),
            t("help.sec_standalone_b3_2"),
            t("help.sec_standalone_b3_3"),
          ],
        },
      ];
    },
    deeps: ["colab"],
    get links() { return [[t("help.link_hosts"), "#/hosts"], [t("help.link_custom"), "#/hosts/custom"], [t("help.link_colab"), "#/colab"], [t("help.link_add_host"), "#/ext/new"]]; },
  },
  {
    id: "faq",
    get title() { return t("help.sec_faq_title"); },
    get short() { return t("help.sec_faq_short"); },
    admin: false,
    pages: ["me"],
    get intro() { return t("help.sec_faq_intro"); },
    get blocks() {
      return [
        {
          h: t("help.sec_faq_b1_h"),
          items: [
            t("help.sec_faq_b1_1"),
            t("help.sec_faq_b1_2"),
          ],
        },
        {
          h: t("help.sec_faq_b2_h"),
          items: [
            t("help.sec_faq_b2_1"),
            t("help.sec_faq_b2_2"),
            t("help.sec_faq_b2_3"),
          ],
        },
      ];
    },
    deeps: ["push"],
    get links() { return [[t("help.link_me"), "#/me"], [t("help.link_overview"), "#/"]]; },
  },
  {
    id: "scm",
    get title() { return t("help.sec_scm_title"); },
    get short() { return t("help.sec_scm_short"); },
    admin: true,
    pages: ["hosts:scm", "disk"],
    get intro() { return t("help.sec_scm_intro"); },
    get blocks() {
      return [
        {
          h: t("help.sec_scm_b1_h"),
          items: [
            t("help.sec_scm_b1_1"),
            t("help.sec_scm_b1_2"),
            t("help.sec_scm_b1_3"),
          ],
        },
        {
          h: t("help.sec_scm_b2_h"),
          items: [
            t("help.sec_scm_b2_1"),
            t("help.sec_scm_b2_2"),
            t("help.sec_scm_b2_3"),
            t("help.sec_scm_b2_4"),
            t("help.sec_scm_b2_5"),
            t("help.sec_scm_b2_6"),
            t("help.sec_scm_b2_7"),
          ],
        },
      ];
    },
    deeps: ["board", "algo"],
    get links() { return [[t("help.link_scm"), "#/hosts/scm"], [t("help.link_auto_grab"), "#/hosts/scm/grab"], [t("help.link_auto_ops"), "#/hosts/scm/auto"], [t("help.link_batch_renew"), "#/hosts/scm/renew"], [t("help.link_disk"), "#/disk"]]; },
  },
  {
    id: "pool",
    get title() { return t("help.sec_pool_title"); },
    get short() { return t("help.sec_pool_short"); },
    admin: true,
    pages: ["pool"],
    get intro() { return t("help.sec_pool_intro"); },
    get blocks() {
      return [
        {
          h: t("help.sec_pool_b1_h"),
          items: [
            t("help.sec_pool_b1_1"),
            t("help.sec_pool_b1_2"),
            t("help.sec_pool_b1_3"),
            t("help.sec_pool_b1_4"),
          ],
        },
        {
          h: t("help.sec_pool_b2_h"),
          items: [
            t("help.sec_pool_b2_1"),
            t("help.sec_pool_b2_2"),
            t("help.sec_pool_b2_3"),
          ],
        },
      ];
    },
    deeps: ["board", "algo"],
    get links() { return [[t("help.link_pool"), "#/pool"], [t("help.link_pool_new"), "#/pool/new"]]; },
  },
  {
    id: "people",
    get title() { return t("help.sec_people_title"); },
    get short() { return t("help.sec_people_short"); },
    admin: true,
    pages: ["people"],
    get intro() { return t("help.sec_people_intro"); },
    get blocks() {
      return [
        {
          h: t("help.sec_people_b1_h"),
          items: [
            t("help.sec_people_b1_1"),
            t("help.sec_people_b1_2"),
            t("help.sec_people_b1_3"),
          ],
        },
        {
          h: t("help.sec_people_b2_h"),
          items: [
            t("help.sec_people_b2_1"),
            t("help.sec_people_b2_2"),
          ],
        },
      ];
    },
    get links() { return [[t("help.link_people"), "#/people"], [t("help.link_announcements"), "#/announcements"], [t("help.link_report"), "#/log?view=report"], [t("help.link_log"), "#/log"]]; },
  },
];

const HELP_TIPS = {
  home_hosts: {
    get title() { return t("common.htip_t_home_hosts"); },
    get def() { return t("help.tip_home_hosts_def"); },
    get pts() { return [t("help.tip_home_hosts_p1")]; },
    sec: "overview",
    deep: "board",
  },
  home_tl: {
    get title() { return t("common.htip_t_home_tl"); },
    get def() { return t("help.tip_home_tl_def"); },
    get pts() { return [t("help.tip_home_tl_p1"), t("help.tip_home_tl_p2")]; },
    sec: "overview",
    deep: "board",
  },
  home_custom: {
    get title() { return t("common.htip_t_home_custom"); },
    get def() { return t("help.tip_home_custom_def"); },
    get pts() { return [t("help.tip_home_custom_p1"), t("help.tip_home_custom_p2")]; },
    sec: "overview",
    deep: "board",
  },
  sched: {
    get title() { return t("common.htip_t_sched"); },
    get def() { return t("help.tip_sched_def"); },
    get pts() { return [t("help.tip_sched_p1"), t("help.tip_sched_p2")]; },
    sec: "overview",
    deep: "algo",
  },
  disk_overview: {
    get title() { return t("common.htip_t_disk_overview"); },
    get def() { return t("help.tip_disk_overview_def"); },
    get pts() { return [t("help.tip_disk_overview_p1"), t("help.tip_disk_overview_p2")]; },
    sec: "scm",
    userSec: "overview",
    deep: "board",
  },
  host_caps: {
    get title() { return t("common.htip_t_host_caps"); },
    get def() { return t("help.tip_host_caps_def"); },
    get pts() { return [t("help.tip_host_caps_p1")]; },
    sec: "quickstart",
  },
  host_local_disk: {
    get title() { return t("common.htip_t_host_local_disk"); },
    get def() { return t("help.tip_host_local_disk_def"); },
    get pts() { return [t("help.tip_host_local_disk_p1")]; },
    sec: "overview",
  },
  pool_mode: {
    get title() { return t("common.htip_t_pool_mode"); },
    get def() { return t("help.tip_pool_mode_def"); },
    get pts() { return [t("help.tip_pool_mode_p1"), t("help.tip_pool_mode_p2")]; },
    sec: "pool",
    userSec: "overview",
    deep: "algo",
  },
  pool_weight: {
    get title() { return t("common.htip_t_pool_weight"); },
    get def() { return t("help.tip_pool_weight_def"); },
    get pts() { return [t("help.tip_pool_weight_p1"), t("help.tip_pool_weight_p2")]; },
    sec: "pool",
    userSec: "overview",
  },
  pool_edit: {
    get title() { return t("common.htip_t_pool_edit"); },
    get def() { return t("help.tip_pool_edit_def"); },
    get pts() { return [t("help.tip_pool_edit_p1"), t("help.tip_pool_edit_p2")]; },
    sec: "pool",
    userSec: "overview",
  },
  pool_hist_usage: {
    get title() { return t("common.htip_t_pool_hist_usage"); },
    get def() { return t("help.tip_pool_hist_usage_def"); },
    get pts() { return [t("help.tip_pool_hist_usage_p1")]; },
    sec: "pool",
    userSec: "overview",
  },
  scm_renew: {
    get title() { return t("common.htip_t_scm_renew"); },
    get def() { return t("help.tip_scm_renew_def"); },
    get pts() { return [t("help.tip_scm_renew_p1")]; },
    sec: "scm",
    userSec: "overview",
    deep: "board",
  },
  proj_queues: {
    get title() { return t("common.htip_t_proj_queues"); },
    get def() { return t("help.tip_proj_queues_def"); },
    get pts() { return [t("help.tip_proj_queues_p1")]; },
    sec: "overview",
    deep: "board",
  },
  proj_config: {
    get title() { return t("common.htip_t_proj_config"); },
    get def() { return t("help.tip_proj_config_def"); },
    get pts() { return [t("help.tip_proj_config_p1")]; },
    sec: "quickstart",
  },
  proj_owner: {
    get title() { return t("common.htip_t_proj_owner"); },
    get def() { return t("help.tip_proj_owner_def"); },
    get pts() { return [t("help.tip_proj_owner_p1"), t("help.tip_proj_owner_p2")]; },
    sec: "people",
    userSec: "overview",
  },
  ext_transport: {
    get title() { return t("common.htip_t_ext_transport"); },
    get def() { return t("help.tip_ext_transport_def"); },
    get pts() { return [t("help.tip_ext_transport_p1")]; },
    sec: "standalone",
  },
  ext_quota: {
    get title() { return t("common.htip_t_ext_quota"); },
    get def() { return t("help.tip_ext_quota_def"); },
    get pts() { return [t("help.tip_ext_quota_p1")]; },
    sec: "standalone",
  },
  ext_outside: {
    get title() { return t("common.htip_t_ext_outside"); },
    get def() { return t("help.tip_ext_outside_def"); },
    get pts() { return [t("help.tip_ext_outside_p1")]; },
    sec: "standalone",
  },
  ext_lease: {
    get title() { return t("common.htip_t_ext_lease"); },
    get def() { return t("help.tip_ext_lease_def"); },
    get pts() { return [t("help.tip_ext_lease_p1")]; },
    sec: "standalone",
  },
  ai_onboard: {
    get title() { return t("common.htip_t_ai_onboard"); },
    get def() { return t("help.tip_ai_onboard_def"); },
    get pts() { return [t("help.tip_ai_onboard_p1"), t("help.tip_ai_onboard_p2")]; },
    sec: "quickstart",
    deep: "quick",
  },
  colab_overview: {
    get title() { return t("common.htip_t_colab_overview"); },
    get def() { return t("help.tip_colab_overview_def"); },
    get pts() { return [t("help.tip_colab_overview_p1"), t("help.tip_colab_overview_p2")]; },
    sec: "standalone",
    deep: "colab",
  },
  colab_invite_drive: {
    get title() { return t("common.htip_t_colab_invite_drive"); },
    get def() { return t("help.tip_colab_invite_drive_def"); },
    get pts() { return [t("help.tip_colab_invite_drive_p1"), t("help.tip_colab_invite_drive_p2")]; },
    sec: "standalone",
    deep: "colab",
  },
  colab_auto_sync: {
    get title() { return t("common.htip_t_colab_auto_sync"); },
    get def() { return t("help.tip_colab_auto_sync_def"); },
    get pts() { return [t("help.tip_colab_auto_sync_p1"), t("help.tip_colab_auto_sync_p2")]; },
    sec: "standalone",
    deep: "colab",
  },
  colab_grab_progress: {
    get title() { return t("common.htip_t_colab_grab_progress"); },
    get def() { return t("help.tip_colab_grab_progress_def"); },
    get pts() { return [t("help.tip_colab_grab_progress_p1"), t("help.tip_colab_grab_progress_p2")]; },
    sec: "standalone",
    deep: "colab",
  },
  colab_queue: {
    get title() { return t("common.htip_t_colab_queue"); },
    get def() { return t("help.tip_colab_queue_def"); },
    get pts() { return [t("help.tip_colab_queue_p1")]; },
    sec: "standalone",
    deep: "colab",
  },
  colab_weights: {
    get title() { return t("common.htip_t_colab_weights"); },
    get def() { return t("help.tip_colab_weights_def"); },
    get pts() { return [t("help.tip_colab_weights_p1")]; },
    sec: "standalone",
    deep: "colab",
  },
  colab_cap: {
    get title() { return t("common.htip_t_colab_cap"); },
    get def() { return t("help.tip_colab_cap_def"); },
    get pts() { return [t("help.tip_colab_cap_p1")]; },
    sec: "standalone",
    deep: "colab",
  },
  colab_queue_grab: {
    get title() { return t("common.htip_t_colab_queue_grab"); },
    get def() { return t("help.tip_colab_queue_grab_def"); },
    get pts() { return [t("help.tip_colab_queue_grab_p1")]; },
    sec: "standalone",
    deep: "colab",
  },
  colab_guard: {
    get title() { return t("common.htip_t_colab_guard"); },
    get def() { return t("help.tip_colab_guard_def"); },
    get pts() { return [t("help.tip_colab_guard_p1"), t("help.tip_colab_guard_p2"), t("help.tip_colab_guard_p3")]; },
    sec: "standalone",
    deep: "colab",
  },
  colab_policy: {
    get title() { return t("common.htip_t_colab_policy"); },
    get def() { return t("help.tip_colab_policy_def"); },
    get pts() { return [t("help.tip_colab_policy_p1"), t("help.tip_colab_policy_p2")]; },
    sec: "standalone",
    deep: "colab",
  },
  colab_cu_guard: {
    get title() { return t("common.htip_t_colab_cu_guard"); },
    get def() { return t("help.tip_colab_cu_guard_def"); },
    get pts() { return [t("help.tip_colab_cu_guard_p1"), t("help.tip_colab_cu_guard_p2"), t("help.tip_colab_cu_guard_p3")]; },
    sec: "standalone",
    deep: "colab",
  },
  colab_cu: {
    get title() { return t("common.htip_t_colab_cu"); },
    get def() { return t("help.tip_colab_cu_def"); },
    get pts() { return [t("help.tip_colab_cu_p1"), t("help.tip_colab_cu_p2")]; },
    sec: "standalone",
    deep: "colab",
  },
  colab_drive: {
    get title() { return t("common.htip_t_colab_drive"); },
    get def() { return t("help.tip_colab_drive_def"); },
    get pts() { return [t("help.tip_colab_drive_p1"), t("help.tip_colab_drive_p2")]; },
    sec: "standalone",
    deep: "colab",
  },
  colab_instances: {
    get title() { return t("common.htip_t_colab_instances"); },
    get def() { return t("help.tip_colab_instances_def"); },
    get pts() { return [t("help.tip_colab_instances_p1"), t("help.tip_colab_instances_p2")]; },
    sec: "standalone",
    deep: "colab",
  },
  colab_usage: {
    get title() { return t("common.htip_t_colab_usage"); },
    get def() { return t("help.tip_colab_usage_def"); },
    get pts() { return [t("help.tip_colab_usage_p1"), t("help.tip_colab_usage_p2")]; },
    sec: "standalone",
    deep: "colab",
  },
  colab_timeline: {
    get title() { return t("common.htip_t_colab_timeline"); },
    get def() { return t("help.tip_colab_timeline_def"); },
    get pts() { return [t("help.tip_colab_timeline_p1"), t("help.tip_colab_timeline_p2")]; },
    sec: "standalone",
    deep: "colab",
  },
  scm_ops: {
    get title() { return t("common.htip_t_scm_ops"); },
    get def() { return t("help.tip_scm_ops_def"); },
    get pts() { return [t("help.tip_scm_ops_p1"), t("help.tip_scm_ops_p2")]; },
    sec: "scm",
  },
  scm_borrow: {
    get title() { return t("common.htip_t_scm_borrow"); },
    get def() { return t("help.tip_scm_borrow_def"); },
    get pts() { return [t("help.tip_scm_borrow_p1")]; },
    sec: "scm",
  },
  scm_auto: {
    get title() { return t("common.htip_t_scm_auto"); },
    get def() { return t("help.tip_scm_auto_def"); },
    get pts() { return [t("help.tip_scm_auto_p1"), t("help.tip_scm_auto_p2")]; },
    sec: "scm",
  },
  scm_recover: {
    get title() { return t("common.htip_t_scm_recover"); },
    get def() { return t("help.tip_scm_recover_def"); },
    get pts() { return [t("help.tip_scm_recover_p1"), t("help.tip_scm_recover_p2")]; },
    sec: "scm",
  },
  scm_grab: {
    get title() { return t("common.htip_t_scm_grab"); },
    get def() { return t("help.tip_scm_grab_def"); },
    get pts() { return [t("help.tip_scm_grab_p1"), t("help.tip_scm_grab_p2")]; },
    sec: "scm",
    deep: "algo",
  },
  host_maint: {
    get title() { return t("common.htip_t_host_maint"); },
    get def() { return t("help.tip_host_maint_def"); },
    get pts() { return [t("help.tip_host_maint_p1"), t("help.tip_host_maint_p2")]; },
    sec: "scm",
  },
  acc_tokens: {
    get title() { return t("common.htip_t_acc_tokens"); },
    get def() { return t("help.tip_acc_tokens_def"); },
    get pts() { return [t("help.tip_acc_tokens_p1"), t("help.tip_acc_tokens_p2")]; },
    sec: "faq",
  },
  acc_push: {
    get title() { return t("common.htip_t_acc_push"); },
    get def() { return t("help.tip_acc_push_def"); },
    get pts() { return [t("help.tip_acc_push_p1")]; },
    sec: "faq",
    deep: "push",
  },
  acc_sess_push: {
    get title() { return t("common.htip_t_acc_sess_push"); },
    get def() { return t("help.tip_acc_sess_push_def"); },
    get pts() { return [t("help.tip_acc_sess_push_p1")]; },
    sec: "faq",
    deep: "push",
  },
  acc_sessions: {
    get title() { return t("common.htip_t_acc_sessions"); },
    get def() { return t("help.tip_acc_sessions_def"); },
    get pts() { return [t("help.tip_acc_sessions_p1")]; },
    sec: "faq",
  },
  acc_cli: {
    get title() { return t("common.htip_t_acc_cli"); },
    get def() { return t("help.tip_acc_cli_def"); },
    get pts() { return [t("help.tip_acc_cli_p1")]; },
    sec: "quickstart",
    deep: "quick",
  },
  log_keep: {
    get title() { return t("common.htip_t_log_keep"); },
    get def() { return t("help.tip_log_keep_def"); },
    get pts() { return [t("help.tip_log_keep_p1"), t("help.tip_log_keep_p2")]; },
    sec: "overview",
    deep: "board",
  },
  usage_scopes: {
    get title() { return t("common.htip_t_usage_scopes"); },
    get def() { return t("help.tip_usage_scopes_def"); },
    get pts() { return [t("help.tip_usage_scopes_p1")]; },
    sec: "people",
    userSec: "overview",
  },
  announcements: {
    get title() { return t("common.htip_t_announcements"); },
    get def() { return t("help.tip_announcements_def"); },
    get pts() { return [t("help.tip_announcements_p1"), t("help.tip_announcements_p2")]; },
    sec: "people",
    userSec: "overview",
  },
};

function helpVisibleSections() {
  const adm = helpIsAdmin();
  return HELP_SECTIONS.filter(s => !s.admin || adm);
}

function helpSecFor(key) {
  const spec = HELP_TIPS[key];
  if (!spec) return null;
  const vis = helpVisibleSections();
  const pick = id => id && vis.some(s => s.id === id) ? id : null;
  if (!helpIsAdmin() && spec.userSec) return pick(spec.userSec);
  return pick(spec.sec) || pick(spec.userSec);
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
  moreHtml: (key, spec) => {
    const sec = helpSecFor(key);
    if (!sec) return "";
    const hasDeep = helpSecHasDeep(sec, spec.deep);
    const deep = hasDeep ? ` data-help-deep="${esc(spec.deep)}"` : "";
    const lbl = hasDeep ? t("help.tip_more_deep") : t("help.tip_more_detail");
    return `<div class="htip-ft"><a class="htip-more" href="${esc(DH.help(sec))}" data-help-go="${esc(sec)}"${deep}>${esc(lbl)}</a></div>`;
  },
});

/* ---------- 抽屉内原地按需展开图文教程与架构/算法 ---------- */
let HELP_INTRO_PROM = null;        // fetch + 解析 Promise 缓存（单会话只拉取一次）
let HELP_INTRO_DOC = null;         // 解析后的 {css, wrap, html, i18n}
let HELP_AUTO_DEEP = "";           // 从微提示跳转进帮助抽屉时自动展开的图文块 id
const HELP_SHADOWS = new Set();    // 已挂载的 ShadowRoot 内嵌容器（用于同步深浅色与语言）
const HELP_I18N_ORIG = new WeakMap();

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

function helpParseIntroI18n(raw) {
  if (!raw || typeof raw !== "string") return null;
  try {
    const obj = JSON.parse(raw);
    return obj && typeof obj === "object" ? obj : null;
  } catch (e) {
    return null;
  }
}

function helpParseIntro(html) {
  let css = "", wrap = null, i18n = null;
  if (typeof DOMParser === "function") {
    const doc = new DOMParser().parseFromString(html, "text/html");
    css = [...doc.querySelectorAll("style")].map(s => s.textContent || "").join("\n");
    wrap = doc.querySelector(".wrap") || doc.body;
    const dataEl = doc.getElementById("intro-i18n");
    if (dataEl?.textContent) i18n = helpParseIntroI18n(dataEl.textContent);
  } else {
    const sm = html.match(/<style[^>]*>([\s\S]*?)<\/style>/i);
    css = sm ? sm[1] : "";
    const dm = html.match(/\x3cscript[^>]*id="intro-i18n"[^>]*>([\s\S]*?)\x3c\/script>/i);
    if (dm) i18n = helpParseIntroI18n(dm[1]);
    wrap = {innerHTML: html};
  }
  return {css, wrap, html, i18n};
}

function helpIntroOrig(el) {
  let rec = HELP_I18N_ORIG.get(el);
  if (!rec) {
    rec = {};
    HELP_I18N_ORIG.set(el, rec);
  }
  return rec;
}

function helpApplyIntroAttrs(el, i18n, lang) {
  const key = el.getAttribute?.("data-i18n-attr");
  const spec = key && i18n?.attr?.[key];
  if (!spec || typeof spec !== "object") return;
  const rec = helpIntroOrig(el);
  if (!rec.attrs) {
    rec.attrs = {};
    for (const name of Object.keys(spec)) rec.attrs[name] = el.getAttribute(name);
  }
  if (lang === "en") {
    for (const [name, val] of Object.entries(spec)) {
      if (val === null || val === undefined) el.removeAttribute(name);
      else el.setAttribute(name, String(val));
    }
  } else {
    for (const [name, orig] of Object.entries(rec.attrs)) {
      if (orig === null || orig === undefined) el.removeAttribute(name);
      else el.setAttribute(name, orig);
    }
  }
}

function helpApplyIntroText(el, i18n, lang) {
  const key = el.getAttribute?.("data-i18n");
  if (!key) return;
  const rec = helpIntroOrig(el);
  if (rec.text === undefined) rec.text = el.textContent ?? "";
  if (lang === "en" && i18n?.text && Object.prototype.hasOwnProperty.call(i18n.text, key)) {
    el.textContent = i18n.text[key];
  } else {
    el.textContent = rec.text;
  }
}

function helpApplyIntroRich(el, i18n, lang) {
  const key = el.getAttribute?.("data-i18n-rich");
  if (!key) return;
  const rec = helpIntroOrig(el);
  if (!rec.nodes) {
    rec.nodes = [...el.childNodes];
    rec.slots = rec.nodes.filter(n => n.nodeType === 1);
  }
  const tpl = lang === "en" ? i18n?.rich?.[key] : null;
  if (typeof tpl === "string" && typeof document.createDocumentFragment === "function" && typeof document.createTextNode === "function") {
    const frag = document.createDocumentFragment();
    const parts = tpl.split(/(\{\d+\})/);
    for (const part of parts) {
      const m = part.match(/^\{(\d+)\}$/);
      if (m) {
        const slot = rec.slots[Number(m[1])];
        if (slot) frag.appendChild(slot);
      } else if (part) {
        frag.appendChild(document.createTextNode(part));
      }
    }
    el.textContent = "";
    el.appendChild(frag);
  } else {
    el.textContent = "";
    for (const n of rec.nodes) el.appendChild(n);
  }
}

function helpLocalizeIntroRoot(root, i18n, lang) {
  if (!root || !i18n || typeof root.querySelectorAll !== "function") return;
  const targetLang = lang === "en" ? "en" : "zh-CN";
  const applyRich = el => helpApplyIntroRich(el, i18n, targetLang);
  const applyText = el => helpApplyIntroText(el, i18n, targetLang);
  const applyAttr = el => helpApplyIntroAttrs(el, i18n, targetLang);
  if (root.hasAttribute?.("data-i18n-rich")) applyRich(root);
  for (const el of root.querySelectorAll("[data-i18n-rich]")) applyRich(el);
  if (root.hasAttribute?.("data-i18n")) applyText(root);
  for (const el of root.querySelectorAll("[data-i18n]")) applyText(el);
  if (root.hasAttribute?.("data-i18n-attr")) applyAttr(root);
  for (const el of root.querySelectorAll("[data-i18n-attr]")) applyAttr(el);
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

function helpAlgoTocLinks(algoSec) {
  return [...algoSec.querySelectorAll(".algo[id]")].map(d => {
    const h = d.querySelector("h3");
    const txt = (h?.childNodes?.[0]?.textContent || h?.textContent || d.id).replace(/[：:].*$/, "").trim();
    return `<a href="#${esc(d.id)}">${esc(txt)}</a>`;
  });
}

function helpBuildAlgoToc(algoSec) {
  const items = helpAlgoTocLinks(algoSec);
  if (!items.length) return null;
  const nav = document.createElement("nav");
  nav.className = "algo-toc";
  nav.setAttribute("aria-label", t("help.algo_toc_aria"));
  nav.innerHTML = items.join("");
  return nav;
}

function helpRefreshMountedIntros(lang) {
  helpPruneShadows();
  const targetLang = lang === "en" || lang === "zh-CN" ? lang : langResolved();
  const i18n = HELP_INTRO_DOC?.i18n || null;
  for (const root of HELP_SHADOWS) {
    root.setAttribute("data-lang", targetLang);
    if (!i18n || typeof root.querySelectorAll !== "function") continue;
    helpLocalizeIntroRoot(root, i18n, targetLang);
    const toc = root.querySelector("nav.algo-toc");
    if (toc) {
      const algoSec = root.querySelector("#algos") || toc.closest?.("section");
      if (algoSec) {
        toc.setAttribute("aria-label", t("help.algo_toc_aria", undefined, {lang: targetLang}));
        toc.innerHTML = helpAlgoTocLinks(algoSec).join("");
      }
    }
  }
}

function helpMountIntro(bodyEl, specKey, parsed) {
  const spec = HELP_DEEP_SPECS[specKey];
  if (!spec || !bodyEl) return;
  const lang = langResolved();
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
    root.setAttribute("data-lang", lang);
    if (spec.full) {
      const wrapClone = parsed.wrap.cloneNode(true);
      helpLocalizeIntroRoot(wrapClone, parsed.i18n, lang);
      root.appendChild(wrapClone);
    } else {
      for (const id of spec.ids || []) {
        const node = parsed.wrap.querySelector?.(`#${id}`);
        if (node) {
          const clone = node.cloneNode(true);
          helpLocalizeIntroRoot(clone, parsed.i18n, lang);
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
    bodyEl.innerHTML = `<div class="intro-embed" data-theme="${esc(helpCurrentTheme())}" data-lang="${esc(lang)}">${parsed.html || ""}</div>`;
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
    const msg = esc(t("help.guide_offline")).replace("{file}", "<code>docs/intro.html</code>");
    bodyEl.innerHTML = `<div class="help-deep-msg sm mut">${msg}</div>`;
    return;
  }
  bodyEl.innerHTML = `<div class="help-deep-msg sm mut">${esc(t("help.guide_loading"))}</div>`;
  return helpIntroFetch({retry}).then(parsed => {
    if (!det.isConnected) return;
    helpMountIntro(bodyEl, specKey, parsed);
  }).catch(err => {
    if (!det.isConnected) return;
    const msg = esc(t("help.guide_load_failed", {err: err?.message || t("help.guide_network_error")}));
    bodyEl.innerHTML = `<div class="help-deep-msg sm">${msg}<button type="button" class="btn mini-btn" data-help-deep-retry="${esc(specKey)}">${esc(t("help.guide_retry"))}</button></div>`;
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

function helpDeepBlock(specKey, {foot = false, open = false} = {}) {
  const spec = HELP_DEEP_SPECS[specKey];
  if (!spec) return "";
  return `<details class="help-deep${foot ? " help-deep-foot" : ""}" data-help-deep="${esc(specKey)}"${open ? " open" : ""}>`
    + `<summary class="help-deep-sum">${icon("chev")}<span>${esc(spec.label)}</span></summary>`
    + `<div class="help-deep-body" data-own></div>`
    + `</details>`;
}

function helpDrawer(secId) {
  helpPruneShadows();
  const vis = helpVisibleSections();
  const target = HELP_SEC_ALIAS[secId] || secId;
  const cur = vis.find(s => s.id === target) || vis.find(s => s.id === helpDefaultSection(BG || route())) || vis[0];
  const openDeeps = new Set();
  const liveDrawer = document.getElementById?.("help-drawer");
  if (liveDrawer?.dataset?.helpSec === cur.id) {
    for (const det of liveDrawer.querySelectorAll?.("details.help-deep[open]") || []) {
      if (det.dataset?.helpDeep) openDeeps.add(det.dataset.helpDeep);
    }
  }
  const adm = helpIsAdmin();
  const tabs = vis.map(s => {
    const on = s.id === cur.id;
    return `<a class="help-tab${on ? " on" : ""}" href="${esc(DH.help(s.id))}"${on ? ' aria-current="page"' : ""}>${esc(s.short || s.title)}</a>`;
  }).join("");
  const blocks = (cur.blocks || []).map(b => `<section class="help-blk"><h3>${esc(b.h)}</h3><ul>${b.items.map(x => `<li>${esc(x)}</li>`).join("")}</ul></section>`).join("");
  const deeps = (cur.deeps || []).length
    ? `<div class="help-deeps">${cur.deeps.map(k => helpDeepBlock(k, {open: openDeeps.has(k)})).join("")}</div>` : "";
  const secLinks = (cur.links || []).map(([lbl, href]) => `<a class="btn mini-btn" href="${esc(href)}">${esc(lbl)}</a>`);
  const links = secLinks.length ? `<div class="help-links">${secLinks.join("")}</div>` : "";
  const idx = vis.findIndex(s => s.id === cur.id);
  const prev = idx > 0 ? vis[idx - 1] : null, next = idx >= 0 && idx < vis.length - 1 ? vis[idx + 1] : null;
  const pager = (prev || next)
    ? `<div class="help-pager">${prev ? `<a class="btn mini-btn" href="${esc(DH.help(prev.id))}">← ${esc(prev.short || prev.title)}</a>` : ""}${next ? `<a class="btn mini-btn" href="${esc(DH.help(next.id))}">${esc(next.short || next.title)} →</a>` : ""}</div>`
    : "";
  const foot = `<div class="help-foot">${helpDeepBlock("full", {foot: true, open: openDeeps.has("full")})}${pager}</div>`;
  return dHead(`<span class="fav">${icon("help")}</span>`, t("common.nav_help"), adm ? t("help.drawer_sub_admin") : t("help.drawer_sub_user"))
    + `<div class="db help-db" id="help-drawer" data-help-sec="${esc(cur.id)}">`
    + `<nav class="help-tabs" aria-label="${esc(t("help.drawer_toc_aria"))}">${tabs}</nav>`
    + `<div class="card help-card"><div class="help-chd"><h2>${esc(cur.title)}</h2><p class="sm mut">${esc(cur.intro)}</p></div>${blocks}${deeps}${links}</div>`
    + foot
    + `</div>`;
}
