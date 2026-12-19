/* ---------- Colab 独立一级页（#/colab）、全站任务实时日志抽屉、编辑 Colab 池抽屉与抢卡恢复抽屉（#1173） ---------- */
// 1:1 复刻最新版算力池 .card.pool-card 视觉与 #1167 趋势交互：单人池（1 人）vs 多人共享池（≥2 人，不设人数上限）

/** @type {Record<string, {data: any, busy: boolean, err: string | null, at: number}>} */
const COLAB_SER = {};          // key: `${pid}:${range}` -> {data, busy, err, at}
/** @type {Record<string, {tab: string, range: string, focus: string | null}>} */
const COLAB_HIST_UI = {};      // pid -> {tab, range, focus}
/** @type {Record<string, "live" | "history">} */
const COLAB_RACKS_TAB = {};    // pid -> 实例折叠区当前视图（"live" | "history"）
/** @type {string | null} */
let CMSG = null;
/** @type {any} */
let CMT = 0;                   // 顶部操作反馈消息
/** @param {string} m */
const cmsg = m => { CMSG = m; clearTimeout(CMT); CMT = setTimeout(() => { CMSG = null; render(false); }, 25000); };
/** @type {Record<string, boolean>} */
const COLAB_SYNCING = {};      // pid -> 正在触发供给端即时同步
/** @type {Record<string, boolean>} */
const COLAB_GRAB_BUSY = {};    // pid -> 正在执行主卡抢卡写操作
/** @type {any} */
let COLAB_GRAB_CLOCK = null;
/** @type {{user: string | null, invitations: any[] | null, myDriveByPool: Record<string, any>, loading: boolean, loaded: boolean, err: string | null, at: number, reqId: number, busyKey: string | null, snapCount: number | null}} */
const COLAB_LIVE = {user: null, invitations: null, myDriveByPool: {}, loading: false, loaded: false, err: null, at: 0, reqId: 0, busyKey: null, snapCount: null};
/** 零池双路径引导卡当前展开的角色（null=默认收起，"member"|"owner"=展开对应分步骤清单）。 @type {"member" | "owner" | null} */
let COLAB_GUIDE_ROLE = null;
/** 就地 Google 邮箱微表单状态（供零池引导卡与池内成员清单共用，退登/切号随 colabClearSensitive 清空）。 @type {{editingKey: string | null, drafts: Record<string, string>, touched: Record<string, boolean>}} */
const COLAB_GE_INLINE = {editingKey: null, drafts: {}, touched: {}};

// Colab Drive 共享与体检白名单错误码唯一中文映射（严禁渲染底层异常或 OAuth 原文）
const COLAB_DRIVE_ERROR_TEXT = {
  network:              "网络连接异常，稍后自动重试",
  rate_limit:           "Google Drive 请求较频，稍后自动重试",
  recipient_invalid:    "邮箱无效或未关联可用 Google 账号，请核对后重试",
  policy:               "Google 组织共享策略限制了外部目录授权",
  binding_conflict:     "目录绑定冲突（可能存在同名历史目录），请池主核对移走历史目录后重试",
  permission_conflict:  "目录权限冲突（如已有不兼容权限），请池主核对后重试",
  external_access:      "托管授权已撤销，仍存在其他访问来源",
  scope_unknown:        "无法确认当前云盘授权范围，请运行 labmon colab drive-login 重新授权",
  scope_insufficient:   "需要完整 Google Drive 读写权限，请运行 labmon colab drive-login 重新授权",
  login_required:       "本机尚未登录 Google Drive，请运行 labmon colab drive-login 完成授权",
  oauth_client_missing: "未配置桌面 OAuth 客户端，请管理员在 #/colab 顶部配置一次或自建后导入",
  token_expired:        "Google Drive 授权已过期（invalid_grant），请运行 labmon colab drive-login 重登；管理员发布应用可免 7 天过期",
  setup_required:       "池主本机尚未配好云盘共享，算力排队不受影响",
  unknown:              "操作未能完成，请稍后重试或检查供给端状态",
  ready:                "Drive 共享已就绪",
  pending:              "正在检查本机云盘共享配置",
  upgrade_required:     "本机供给端版本较旧，请升级后启用自动目录共享",
  no_project:           "未找到可用的 Google 云项目，需先创建或指定一个项目",
  api_disabled:         "所选项目尚未开启 Google Drive API，开启后即可自动共享",
  project_denied:       "当前 Google 账号无权使用该项目，请更换项目后重试",
  scan_incomplete:      "未能列出全部 Google 云项目，可手动指定已有项目",
  enable_pending:       "已提交开启 Drive API，生效后将自动复检",
  dependencies_missing: "本机缺少云盘体检所需依赖，请先补齐环境",
  quota_denied:         "所选项目缺少启用接口所需权限，请更换项目或补充权限",
};

/**
 * 将后端 Drive 共享/体检错误码映射为固定脱敏中文提示（未知码统一收敛）。
 * @param {string | null | undefined} code
 * @returns {string}
 */
function colabDriveErrorText(code) {
  const k = String(code || "").trim();
  if (!k) return "";
  return Object.prototype.hasOwnProperty.call(COLAB_DRIVE_ERROR_TEXT, k)
    ? COLAB_DRIVE_ERROR_TEXT[k]
    : COLAB_DRIVE_ERROR_TEXT.unknown;
}

/**
 * 统一解析 Colab 池 Drive 共享分级体检能力（主卡、编辑抽屉与 AI 引导共用唯一实现）。
 * 严格区分算力在线、受控共享就绪（app_only）、完整双向同步（full）与旧协议待升级（protocol === 0）。
 * @param {any} pool
 */
function colabDriveSetupMeta(pool) {
  const info = pool?.provider_info || pool?.provider || null;
  const hasProto = pool?.drive_share_protocol !== undefined || info?.drive_share_protocol !== undefined;
  const hasScope = pool?.drive_scope_level !== undefined || info?.drive_scope_level !== undefined;
  const hasCode = pool?.drive_setup_code !== undefined || info?.drive_setup_code !== undefined;
  const hasReady = pool?.drive_share_ready !== undefined || info?.drive_share_ready !== undefined;
  const hasSyncProto = pool?.sync_protocol !== undefined || info?.sync_protocol !== undefined;
  const hasSyncReady = pool?.drive_sync_ready !== undefined || info?.drive_sync_ready !== undefined;
  if (!hasProto && !hasScope && !hasCode && !hasReady && !hasSyncProto && !hasSyncReady) {
    return {
      known: false, ready: false, protocol: null, syncProtocol: null, autoSyncReady: false, scope: "none", code: "",
      level: /** @type {"ok" | "warn" | "bad" | "mute"} */ ("mute"),
      badge: "", label: "", canBidirectional: false, upgradeRequired: false, checkedAt: 0,
    };
  }
  const rawProto = pool?.drive_share_protocol ?? info?.drive_share_protocol;
  const protocol = Number(rawProto) === 1 ? 1 : 0;
  const rawSyncProto = pool?.sync_protocol ?? info?.sync_protocol;
  const syncProtocol = rawSyncProto === undefined || rawSyncProto === null ? null : (Number(rawSyncProto) === 1 ? 1 : 0);
  const rawScope = String(pool?.drive_scope_level ?? info?.drive_scope_level ?? "none");
  const scope = (rawScope === "full" || rawScope === "app_only") ? rawScope : "none";
  const ready = (pool?.drive_share_ready ?? info?.drive_share_ready) === true && protocol === 1 && scope !== "none";
  const autoSyncReady = ready && scope === "full" && syncProtocol === 1
    && (pool?.drive_sync_ready ?? info?.drive_sync_ready) === true;
  const rawCode = String(pool?.drive_setup_code ?? info?.drive_setup_code ?? "");
  const checkedAt = Number(pool?.drive_checked_at ?? info?.drive_checked_at ?? 0) || 0;
  // 区分「从未接入供给端」与「曾接入的旧版待升级」：未在线、无 last_seen 且无旧版 guard_version 时绝不误挂「待升级供给端」
  const providerOnline = pool?.provider_online === true || info?.online === true;
  const hasKnownOffline = pool?.provider_online === false || info?.online === false;
  const lastSeen = info && typeof info.last_seen === "number" && Number.isFinite(info.last_seen) ? info.last_seen : null;
  const hasLegacyGuard = !!(info && typeof info.guard_version === "number" && Number.isFinite(info.guard_version) && info.guard_version < 1);
  const neverConnected = !providerOnline && hasKnownOffline && lastSeen === null && !hasLegacyGuard && !checkedAt;
  if (neverConnected && (protocol === 0 || rawCode === "upgrade_required" || rawCode === "setup_required" || !rawCode)) {
    return {
      known: false, ready: false, protocol: null, syncProtocol: null, autoSyncReady: false, scope: "none", code: "",
      level: /** @type {"ok" | "warn" | "bad" | "mute"} */ ("mute"),
      badge: "", label: "", canBidirectional: false, upgradeRequired: false, checkedAt: 0,
    };
  }
  const code = rawCode || (protocol === 0 ? "upgrade_required" : (ready ? "ready" : "unknown"));
  if (protocol === 0 || code === "upgrade_required") {
    return {
      known: true, ready: false, protocol: 0, syncProtocol, autoSyncReady: false, scope: "none", code: "upgrade_required",
      level: /** @type {"ok" | "warn" | "bad" | "mute"} */ ("warn"),
      badge: "待升级供给端",
      label: colabDriveErrorText("upgrade_required"),
      canBidirectional: false, upgradeRequired: true, checkedAt,
    };
  }
  if (autoSyncReady) {
    return {
      known: true, ready: true, protocol: 1, syncProtocol: 1, autoSyncReady: true, scope: "full", code: "ready",
      level: /** @type {"ok" | "warn" | "bad" | "mute"} */ ("ok"),
      badge: "自动同步已就绪",
      label: "云盘自动同步已就绪：开跑前拉输入、运行中存断点、结束后自动回传产物和日志",
      canBidirectional: true, upgradeRequired: false, checkedAt,
    };
  }
  if (ready && scope === "full") {
    return {
      known: true, ready: true, protocol: 1, syncProtocol, autoSyncReady: false, scope: "full", code: "ready",
      level: /** @type {"ok" | "warn" | "bad" | "mute"} */ ("ok"),
      badge: "Drive 完整授权",
      label: "云盘共享已就绪；如需全自动同步，请运行 labmon colab drive-login 并复检",
      canBidirectional: true, upgradeRequired: false, checkedAt,
    };
  }
  if (ready && scope === "app_only") {
    return {
      known: true, ready: true, protocol: 1, syncProtocol, autoSyncReady: false, scope: "app_only", code: "ready",
      level: /** @type {"ok" | "warn" | "bad" | "mute"} */ ("ok"),
      badge: "Drive 已就绪",
      label: "云盘共享已就绪；如需全自动同步，请运行 labmon colab drive-login 升级完整 Drive 授权",
      canBidirectional: false, upgradeRequired: false, checkedAt,
    };
  }
  const isPend = code === "pending" || code === "enable_pending";
  const transient = rawCode === "network" || rawCode === "rate_limit";
  return {
    known: true, ready: false, protocol: 1, syncProtocol, autoSyncReady: false, scope, code,
    level: /** @type {"ok" | "warn" | "bad" | "mute"} */ (isPend ? "mute" : "warn"),
    badge: isPend ? "Drive 体检中" : transient ? "Drive 网络波动" : "Drive 待配置",
    label: colabDriveErrorText(code),
    canBidirectional: false, upgradeRequired: false, checkedAt,
  };
}

/**
 * 统一判定 Colab 池本机供给端是否属于「曾接入的旧版待升级」（排除从未接入的新池；顶栏、黄色升级横幅、4 步清单避让与抽屉共用唯一实现）。
 * @param {any} pool
 * @param {ReturnType<typeof colabDriveSetupMeta>} [driveMeta]
 */
function colabProviderUpgradeState(pool, driveMeta = colabDriveSetupMeta(pool)) {
  const info = pool?.provider_info || pool?.provider || null;
  const online = pool?.provider_online === true || info?.online === true;
  const lastSeen = info && typeof info.last_seen === "number" && Number.isFinite(info.last_seen) ? info.last_seen : null;
  const hasLegacyGuard = !!(info && typeof info.guard_version === "number" && Number.isFinite(info.guard_version) && info.guard_version < 1);
  const seenBefore = online || lastSeen !== null || hasLegacyGuard;
  const driveUpgrade = !!driveMeta?.upgradeRequired;
  const guardUpgrade = seenBefore && hasLegacyGuard;
  return {needed: driveUpgrade || guardUpgrade, driveUpgrade, guardUpgrade, online};
}

/**
 * 统一解析成员个人 Drive 目录共享状态（池卡本人条、编辑抽屉正式成员与离池撤权区共用唯一实现）。
 * 严禁将 external_access 展示为全部访问均已取消；仅放行安全的 https://drive.google.com/ 链接。
 * @param {any} ds
 */
function colabDriveShareMeta(ds) {
  const st = String(ds?.state || "needs_email");
  const errCode = ds?.error_code ? String(ds.error_code) : null;
  const reason = errCode ? colabDriveErrorText(errCode) : "";
  const canRetry = !!ds?.can_retry;
  const rawLink = typeof ds?.webViewLink === "string" ? ds.webViewLink.trim() : "";
  const webViewLink = /^https:\/\/drive\.google\.com\//i.test(rawLink) ? rawLink : null;
  const folderId = typeof ds?.folder_id === "string" && ds.folder_id ? ds.folder_id : null;
  const extAccess = errCode === "external_access";
  if (extAccess && (st === "revoked" || st === "needs_email")) {
    return {
      state: st, level: /** @type {"ok" | "warn" | "bad" | "mute" | "acc"} */ ("warn"),
      badge: "外部访问提醒", text: "托管授权已撤，仍存在其他访问来源", reason,
      canRetry: false, webViewLink: null, folderId: null, needsEmail: false, externalAccess: true, errorCode: errCode,
    };
  }
  const map = {
    needs_email:      {level: "warn", badge: "待补邮箱",   text: "补充 Google 邮箱后自动共享", needsEmail: true},
    waiting_provider: {level: "mute", badge: "等供给端",   text: "等待池主供给端上线后自动共享"},
    waiting_setup:    {level: "mute", badge: "等池主配置", text: "Drive 尚未配置，算力可正常使用"},
    grant_pending:    {level: "acc",  badge: "等待共享",   text: "正在排队共享个人目录"},
    granting:         {level: "acc",  badge: "共享中",     text: "正在创建并共享个人目录"},
    shared:           {level: "ok",   badge: "已共享",     text: "个人目录已共享"},
    grant_failed:     {level: "bad",  badge: "共享失败",   text: "目录共享失败"},
    revoke_pending:   {level: "warn", badge: "待撤权",     text: "等待撤销目录访问权限"},
    revoking:         {level: "warn", badge: "撤权中",     text: "正在撤销目录访问权限"},
    revoke_failed:    {level: "bad",  badge: "撤权失败",   text: "撤权未完成"},
    revoked:          {level: "mute", badge: "已撤权",     text: "托管目录权限已撤销"},
  };
  const base = map[st] || {level: "mute", badge: st || "未知", text: "目录状态同步中"};
  return {
    state: st,
    level: /** @type {"ok" | "warn" | "bad" | "mute" | "acc"} */ (base.level),
    badge: base.badge,
    text: base.text,
    reason,
    canRetry,
    webViewLink: st === "shared" ? webViewLink : null,
    folderId: st === "shared" ? folderId : null,
    needsEmail: !!base.needsEmail,
    externalAccess: extAccess,
    errorCode: errCode,
  };
}

/** 清理全部 Colab 敏感前端缓存（退登、切号、权限变更或离池时调用，严防跨账号脏展示）。 */
function colabClearSensitive() {
  COLAB_LIVE.reqId += 1;
  COLAB_LIVE.user = null;
  COLAB_LIVE.invitations = null;
  COLAB_LIVE.myDriveByPool = {};
  COLAB_LIVE.loading = false;
  COLAB_LIVE.loaded = false;
  COLAB_LIVE.err = null;
  COLAB_LIVE.at = 0;
  if (typeof colabDriveOauthReset === "function") colabDriveOauthReset();
  if (typeof driveDirClear === "function") driveDirClear();
  COLAB_LIVE.busyKey = null;
  COLAB_LIVE.snapCount = null;
  COLAB_GUIDE_ROLE = null;
  COLAB_GE_INLINE.editingKey = null;
  COLAB_GE_INLINE.drafts = {};
  COLAB_GE_INLINE.touched = {};
  if (typeof CED !== "undefined" && CED) colabEditLeave();
  if (typeof CGRAB !== "undefined" && CGRAB) colabGrabLeave();
  for (const k of Object.keys(COLAB_SER)) delete COLAB_SER[k];
  for (const k of Object.keys(COLAB_HIST_UI)) delete COLAB_HIST_UI[k];
  for (const k of Object.keys(COLAB_RACKS_TAB)) delete COLAB_RACKS_TAB[k];
  if (POP && (POP.k === "colab-inv-accept" || POP.k === "colab")) popClose();
}

/** 清理单个池的前端缓存（退出或被移出该池后调用）。 @param {string} pid */
function colabClearPoolCache(pid) {
  if (!pid) return;
  delete COLAB_LIVE.myDriveByPool[pid];
  if (typeof CED !== "undefined" && CED && CED.pid === pid) colabEditLeave();
  if (typeof CGRAB !== "undefined" && CGRAB && CGRAB.pid === pid) colabGrabLeave();
  for (const key of Object.keys(COLAB_SER)) {
    if (key.slice(0, key.lastIndexOf(":")) === pid) delete COLAB_SER[key];
  }
  delete COLAB_HIST_UI[pid];
  delete COLAB_RACKS_TAB[pid];
}

/** 读取 `/overview.json` 快照中的待接受邀请数（未提供时返回 null）。 */
function colabSnapInvitationCount() {
  return typeof D?.colab_invitation_count === "number" && Number.isFinite(D.colab_invitation_count)
    ? Math.max(0, Math.floor(D.colab_invitation_count))
    : null;
}

/**
 * `/overview.json` 快照更新后同步邀请缓存与导航红点：
 * - 无论当前是否在 `#/colab`，只要快照邀请数变化或与实时缓存不一致，立即作废陈旧 `COLAB_LIVE.invitations`；
 * - 若当前正处于 `#/colab` 则立即强制重拉实时列表；若在其他页面则让 `colabInvitationCount()` 立即采用最新快照数，
 *   并在用户切回 `#/colab` 时跳过 15 秒节流立刻重新拉取。
 * @param {number | null} [prevSnapCount]
 */
function colabSyncInvitationsFromSnap(prevSnapCount = null) {
  if (!LIVE || !ME?.name) return;
  const nextSnap = colabSnapInvitationCount();
  if (nextSnap === null) return;
  const liveActive = COLAB_LIVE.user === ME.name && Array.isArray(COLAB_LIVE.invitations);
  const changedFromPrev = prevSnapCount !== null && nextSnap !== prevSnapCount;
  const divergedFromLive = liveActive && (COLAB_LIVE.snapCount !== nextSnap || COLAB_LIVE.invitations.length !== nextSnap);
  if (!changedFromPrev && !divergedFromLive) return;
  COLAB_LIVE.invitations = null;
  COLAB_LIVE.loaded = false;
  COLAB_LIVE.at = 0;
  COLAB_LIVE.snapCount = nextSnap;
  if (route().kind === "colab") colabEnsureLive(true);
}

/** 本地接受/拒绝邀请成功后即时同步内存列表与快照计数，避免等待 poll 期间旧快照倒退闪烁。 @param {string} iid */
function colabDropLocalInvitation(iid) {
  if (Array.isArray(COLAB_LIVE.invitations)) {
    COLAB_LIVE.invitations = COLAB_LIVE.invitations.filter(x => String(x?.invite_id) !== iid);
    const n = COLAB_LIVE.invitations.length;
    if (D && typeof D.colab_invitation_count === "number") D.colab_invitation_count = n;
    COLAB_LIVE.snapCount = n;
  } else if (D && typeof D.colab_invitation_count === "number") {
    const n = Math.max(0, Math.floor(D.colab_invitation_count) - 1);
    D.colab_invitation_count = n;
    COLAB_LIVE.snapCount = n;
  }
}

/** 获取当前用户待接受邀请列表（优先实时拉取，离线回退 D._colab_invitations）。 */
function colabInvitationsList() {
  if (LIVE && ME?.name && COLAB_LIVE.user === ME.name && Array.isArray(COLAB_LIVE.invitations)) {
    return COLAB_LIVE.invitations;
  }
  if (!LIVE && Array.isArray(D?._colab_invitations)) return D._colab_invitations;
  if (Array.isArray(D?._colab_invitations) && colabSnapInvitationCount() === null) return D._colab_invitations;
  return [];
}

/** 获取当前用户待接受邀请数量（用于导航红点与提示；若快照计数已变动则立即以最新快照为准，不被旧缓存遮蔽）。 */
function colabInvitationCount() {
  const snapCnt = colabSnapInvitationCount();
  if (LIVE && ME?.name && COLAB_LIVE.user === ME.name && Array.isArray(COLAB_LIVE.invitations)) {
    if (snapCnt === null || COLAB_LIVE.snapCount === snapCnt) {
      return COLAB_LIVE.invitations.length;
    }
    return snapCnt;
  }
  if (snapCnt !== null) return snapCnt;
  if (Array.isArray(D?._colab_invitations)) return D._colab_invitations.length;
  return 0;
}

/** 获取非池主成员当前池的本人 Drive 共享状态（合并 /api/colab/pools 返回的链接）。 @param {any} p */
function colabMyDriveOf(p) {
  if (!p || p.is_owner) return null;
  if (LIVE && ME?.name && COLAB_LIVE.user === ME.name && Object.prototype.hasOwnProperty.call(COLAB_LIVE.myDriveByPool, p.pool_id)) {
    return COLAB_LIVE.myDriveByPool[p.pool_id];
  }
  return p.my_drive || null;
}

/** 在 #/colab 按需拉取实时邀请与本人目录链接（GET /api/colab/pools，失败回落 /api/colab/invitations）。 @param {boolean} [force] */
async function colabEnsureLive(force = false) {
  if (!LIVE || !ME?.name) return;
  const reqUser = ME.name;
  if (COLAB_LIVE.user && COLAB_LIVE.user !== reqUser) {
    COLAB_LIVE.invitations = null;
    COLAB_LIVE.myDriveByPool = {};
    COLAB_LIVE.loaded = false;
    COLAB_LIVE.at = 0;
    COLAB_LIVE.snapCount = null;
  }
  const now = Date.now();
  const snapCnt = colabSnapInvitationCount();
  if (!force) {
    if (COLAB_LIVE.loading && COLAB_LIVE.user === reqUser) return;
    const snapFresh = snapCnt === null || COLAB_LIVE.snapCount === snapCnt;
    if ((COLAB_LIVE.loaded || COLAB_LIVE.at > 0) && COLAB_LIVE.user === reqUser && snapFresh && now - COLAB_LIVE.at < 15000) return;
  }
  const reqId = ++COLAB_LIVE.reqId;
  COLAB_LIVE.user = reqUser;
  COLAB_LIVE.loading = true;
  COLAB_LIVE.err = null;
  try {
    let r = await api("api/colab/pools", {cache: "no-store"});
    let j = await r.json().catch(() => ({}));
    if (COLAB_LIVE.reqId !== reqId || ME?.name !== reqUser) return;
    if (!r.ok && r.status !== 409 && r.status !== 401) {
      r = await api("api/colab/invitations", {cache: "no-store"});
      j = await r.json().catch(() => ({}));
      if (COLAB_LIVE.reqId !== reqId || ME?.name !== reqUser) return;
    }
    if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
    COLAB_LIVE.invitations = Array.isArray(j.invitations) ? j.invitations : [];
    const liveN = COLAB_LIVE.invitations.length;
    if (D && typeof D.colab_invitation_count === "number") D.colab_invitation_count = liveN;
    COLAB_LIVE.snapCount = liveN;
    if (Array.isArray(j.pools)) {
      /** @type {Record<string, any>} */
      const map = {};
      for (const p of j.pools) {
        if (p && p.pool_id && !p.is_owner) map[p.pool_id] = p.my_drive || null;
      }
      COLAB_LIVE.myDriveByPool = map;
    }
    COLAB_LIVE.loaded = true;
    COLAB_LIVE.at = Date.now();
    COLAB_LIVE.err = null;
  } catch (e) {
    if (COLAB_LIVE.reqId !== reqId || ME?.name !== reqUser) return;
    COLAB_LIVE.err = colabFriendlyErr(e?.message || e, "读取邀请与目录状态失败");
    COLAB_LIVE.at = Date.now();
    COLAB_LIVE.snapCount = snapCnt;
  }
  if (COLAB_LIVE.reqId === reqId && ME?.name === reqUser) {
    COLAB_LIVE.loading = false;
    render(false);
  }
}

// Colab 自动抢卡唯一中文状态映射（主卡进度区与抽屉共用）
const COLAB_GRAB_STATUS = {
  waiting:         {label: "排队申请中", cls: "b-acc"},
  submitting:      {label: "申请中",     cls: "b-warn"},
  running:         {label: "启动中",     cls: "b-warn"},
  paused:          {label: "已暂停",     cls: "b-mute"},
  tripped:         {label: "已自动暂停", cls: "b-bad"},
  needs_reconcile: {label: "待核对实例", cls: "b-bad"},
  cleanup_failed:  {label: "清理待核对", cls: "b-bad"},
  handoff:         {label: "交接中",     cls: "b-warn"},
  done:            {label: "已完成",     cls: "b-ok"},
  cancelled:       {label: "已取消",     cls: "b-mute"},
  expired:         {label: "守候到期",   cls: "b-mute"},
  failed:          {label: "已失败",     cls: "b-bad"},
};
const COLAB_GRAB_TERM = new Set(["done", "cancelled", "failed", "expired"]);
const COLAB_GRAB_NOCANCEL = new Set(["submitting", "running", "handoff", "needs_reconcile", "cleanup_failed"]);

/** @param {string} st */
function colabGrabStatusMeta(st) {
  return COLAB_GRAB_STATUS[String(st || "")] || {label: String(st || "未知"), cls: "b-mute"};
}

// Colab 自动抢卡失败/等待原因唯一中文映射（主卡进度区与抢卡抽屉共用）
const COLAB_GRAB_REASON = {
  session_cap:    {label: "账号并发已满", cls: "b-warn", note: "账号并发会话已满，已自动收敛上限"},
  capacity_412:   {label: "暂时满卡",     cls: "b-mute", note: "谷歌该型号暂时满卡，稍后自动重试"},
  limited_429:    {label: "请求过频",     cls: "b-warn", note: "触发谷歌限流，稍后自动重试"},
  ineligible_400: {label: "无订阅资格",   cls: "b-bad",  note: "当前账号没有该型号的使用资格"},
};

/** @param {string | null | undefined} reason */
function colabGrabReasonMeta(reason) {
  return reason && Object.prototype.hasOwnProperty.call(COLAB_GRAB_REASON, reason)
    ? COLAB_GRAB_REASON[reason]
    : null;
}

// Colab 实例保护与结果抢救原因唯一中文映射（主卡横幅、机架卡与抢卡抽屉共用）
const COLAB_GUARD_REASON = {
  result_unconfirmed: "结果尚未确认同步",
  drive_auth_expired: "Drive 短期授权已过期，恢复供给端后可自动续签补传",
  missing_target:     "缺少已登记的交付目标，请用原执行身份补传结果",
  runtime_limit:      "持续失联已达运行止损上限，等待结果确认后释卡",
  release_failed:     "远端释卡尚未确认，请核对实例是否已停止计费",
};

/** @param {string | null | undefined} reason */
function colabGuardReasonText(reason) {
  return reason && Object.prototype.hasOwnProperty.call(COLAB_GUARD_REASON, reason)
    ? COLAB_GUARD_REASON[reason]
    : "";
}

/**
 * 统一解析 Colab 池供给健康、冻结与结果抢救状态（唯一前端判定入口）：
 * - 严格直接消费后端字段，不在前端重算阈值，也不为普通成员补齐池主专属字段；
 * - 优先级：结果抢救 → 释放未确认且有计费风险 → 供给端离线且有托管卡 → 主备切换冻结 → 恢复核对中/离线无卡/短时异常 → 正常。
 * @param {any} pool
 * @param {number} [now]
 */
function colabSupplyMeta(pool, now = (D?.generated || Date.now() / 1000)) {
  const isOwner = !!pool?.is_owner;
  const provInfo = pool?.provider_info || pool?.provider || null;
  const providerOnline = pool?.provider_online === true;
  const providerFrozen = pool?.provider_frozen === true;
  const leaseFrozen = !!(pool?.lease_frozen ?? pool?.grab_progress?.lease_frozen ?? pool?.grab?.lease_frozen);
  const rawStatus = typeof pool?.provider_status === "string" ? pool.provider_status : "";
  const hasExplicitStatus = ["online", "stale", "offline", "reconciling"].includes(rawStatus);
  const providerStatus = hasExplicitStatus ? rawStatus : (providerFrozen ? "offline" : (providerOnline ? "online" : "offline"));
  const configured = provInfo && typeof provInfo.configured === "boolean" ? provInfo.configured : null;
  const lastSeen = provInfo && typeof provInfo.last_seen === "number" && Number.isFinite(provInfo.last_seen) ? provInfo.last_seen : null;
  const isUnconfigured = !providerOnline && !providerFrozen && configured === false && lastSeen == null;

  // 普通成员严格不读池主风险字段，绝不从其他缓存推断或补齐
  const supplyAlert = isOwner && typeof pool?.supply_alert === "string" ? pool.supply_alert : null;
  const managedUnconfirmed = isOwner && typeof pool?.managed_unconfirmed === "number" && Number.isFinite(pool.managed_unconfirmed)
    ? Math.max(0, Math.round(pool.managed_unconfirmed))
    : 0;
  const guardedCount = isOwner && typeof pool?.guarded_count === "number" && Number.isFinite(pool.guarded_count)
    ? Math.max(0, Math.round(pool.guarded_count))
    : 0;
  const rescueCount = isOwner && typeof pool?.rescue_count === "number" && Number.isFinite(pool.rescue_count)
    ? Math.max(0, Math.round(pool.rescue_count))
    : 0;
  const rescueUntil = isOwner && typeof pool?.rescue_until === "number" && Number.isFinite(pool.rescue_until) ? pool.rescue_until : null;
  const rescueHardUntil = isOwner && typeof pool?.rescue_hard_until === "number" && Number.isFinite(pool.rescue_hard_until) ? pool.rescue_hard_until : null;

  const hasProvVer = !!(provInfo && Object.prototype.hasOwnProperty.call(provInfo, "guard_version"));
  const provGuardVer = hasProvVer && typeof provInfo.guard_version === "number" && Number.isFinite(provInfo.guard_version)
    ? provInfo.guard_version
    : null;
  let upgradeHint = "";
  if (isOwner && providerOnline && hasProvVer && (provGuardVer == null || provGuardVer < 1)) {
    upgradeHint = "本机供给端版本较旧，建议升级以启用按需防休眠与断网兜底保护";
  } else if (isOwner && managedUnconfirmed > 0 && guardedCount > 0 && guardedCount < managedUnconfirmed) {
    upgradeHint = `其中 ${managedUnconfirmed - guardedCount} 张旧实例未启用离线兜底`;
  }

  const unnamed = isOwner ? Number(provInfo?.unnamed_session_count) || 0 : 0;
  let sessionHint = "";
  const reconciling = providerStatus === "reconciling" || supplyAlert === "reconciling";
  if (isOwner && reconciling) {
    if (provInfo?.sessions_error) sessionHint = `会话列表查询失败：${String(provInfo.sessions_error).slice(0, 100)}。暂停新派单，查询成功后自动核对。`;
    else if (provInfo?.sessions_ambiguous) sessionHint = unnamed
      ? "检测到未命名会话（?），尚无法核实全部托管卡。暂停新派单，待旧会话结束或核实后自动恢复。"
      : "会话列表不完整或身份冲突，暂停新派单，待列表恢复后自动核对。";
  } else if (unnamed && providerOnline && providerStatus === "online" && !provInfo?.sessions_ambiguous) {
    sessionHint = `已跳过 ${unnamed} 个未命名个人会话`;
  }
  const blocked = !providerOnline || providerFrozen || leaseFrozen || providerStatus !== "online";
  /** @param {Record<string, any>} fields */
  const mk = fields => ({
    kind: "ok",
    level: /** @type {"ok" | "warn" | "bad" | "mute"} */ ("ok"),
    label: "本机供给端在线",
    bannerBadge: "",
    title: "本机供给端在线",
    message: "",
    extra: "",
    sessionHint,
    upgradeHint,
    attention: false,
    blocked,
    showBanner: false,
    providerOnline,
    providerFrozen,
    leaseFrozen,
    providerStatus,
    until: /** @type {number | null} */ (null),
    hardUntil: /** @type {number | null} */ (null),
    ...fields,
  });

  /** @type {string[]} */
  const extraParts = [];
  if (providerFrozen) extraParts.push("供给端离线超过 3 分钟已自动冻结新派单");
  else if (reconciling) extraParts.push(sessionHint || "供给端已重连，正在核对会话");
  else if (providerStatus === "stale" && !isUnconfigured) extraParts.push("供给端连接短暂异常，已暂缓新派单");
  if (leaseFrozen) extraParts.push("主备切换同时冻结了自动申请");

  // 1. 结果抢救（仅池主）
  if (isOwner && (supplyAlert === "rescuing" || rescueCount > 0)) {
    const until = (rescueUntil != null && rescueUntil > now) ? rescueUntil : (rescueHardUntil ?? rescueUntil);
    const msg = rescueCount > 1
      ? `有 ${rescueCount} 张托管实例结果尚未确认，已保留实例并暂停复用。请尽快恢复供给端完成补传。`
      : "实例已保留，暂不接新任务。请尽快恢复供给端连接，完成结果补传。";
    return mk({
      kind: "rescuing",
      level: "bad",
      label: "结果抢救中",
      title: "实验结果尚未同步",
      message: msg,
      extra: extraParts.join("；"),
      attention: true,
      showBanner: true,
      until,
      hardUntil: rescueHardUntil,
    });
  }

  // 2. 释放未确认且有计费风险（仅池主）
  if (isOwner && supplyAlert === "release_unconfirmed") {
    const msg = managedUnconfirmed > 0
      ? `仍有 ${managedUnconfirmed} 张托管卡尚未确认消失，请核对对应会话是否已停止计费。`
      : "存在尚未确认消失的托管实例，请核对是否已停止计费。";
    return mk({
      kind: "release_unconfirmed",
      level: "bad",
      label: "释放待确认",
      bannerBadge: "计费风险",
      title: "实例释放尚未确认，仍可能计费",
      message: msg,
      extra: extraParts.join("；"),
      attention: true,
      showBanner: true,
    });
  }

  // 3. 供给端离线且有托管卡（仅池主）
  if (isOwner && (supplyAlert === "offline" || providerFrozen) && managedUnconfirmed > 0) {
    /** @type {string[]} */
    const offExtra = [];
    if (leaseFrozen) offExtra.push("主备切换同时冻结了自动申请，核实解冻并恢复供给端后才可派新单");
    if (guardedCount < managedUnconfirmed) {
      offExtra.push(guardedCount > 0
        ? `仅 ${guardedCount}/${managedUnconfirmed} 张实例启用了离线兜底，其余旧实例请尽快核对`
        : "当前实例未启用离线兜底，请尽快恢复连接或核对计费");
    }
    return mk({
      kind: "offline_risk",
      level: "bad",
      label: "供给端离线",
      bannerBadge: "计费风险",
      title: "供给端离线超过 3 分钟",
      message: `仍有 ${managedUnconfirmed} 张托管卡可能计费，已暂停新派单。恢复供给端连接后会自动核对。`,
      extra: offExtra.join("；"),
      attention: true,
      showBanner: true,
    });
  }

  // 4. 主备切换冻结（由切主冻结条带人工解冻按钮承载，此处不重复出第二条红栏）
  if (leaseFrozen) {
    return mk({
      kind: "lease_frozen",
      level: "bad",
      label: "切主冻结",
      title: "主备切换已冻结自动申请",
      message: providerFrozen
        ? "主备切换已冻结自动申请，且供给端离线超过 3 分钟；核实解冻并待供给端恢复后才可派新单。"
        : "请核实已开会话状态后再手动解冻恢复。",
      extra: providerFrozen ? "供给端同时离线超过 3 分钟（自动冻结，恢复连接后自动解除）" : "",
      attention: true,
      showBanner: false,
    });
  }

  // 5a. 恢复核对中
  if (reconciling) {
    return mk({
      kind: "reconciling",
      level: "warn",
      label: "正在核对会话",
      bannerBadge: "核对中",
      title: sessionHint ? "供给端暂缓派单" : "供给端已重新连接，正在核对会话",
      message: isOwner
        ? sessionHint || "完成会话核对后会自动恢复新派单，期间暂停新申请。"
        : "供给端正在核对会话，新任务暂停派发，当前排队记录已保留。",
      attention: false,
      showBanner: true,
    });
  }

  // 5b. 供给端离线冻结（池主无托管卡，或普通成员）
  if (providerFrozen) {
    return mk({
      kind: "offline_frozen",
      level: "warn",
      label: isOwner ? "供给端离线（已冻结）" : "供给端暂时离线",
      bannerBadge: isOwner ? "已自动冻结" : "暂停派单",
      title: isOwner ? "供给端离线超过 3 分钟" : "供给端暂时离线",
      message: isOwner
        ? "当前无计费中托管卡，已自动冻结新派单；恢复供给端连接并核对后自动解除。"
        : "新任务暂停派发，当前排队记录已保留。",
      attention: false,
      showBanner: true,
    });
  }

  // 5c. 短时连接异常（排除尚未配置供给端的新池）
  if (!isUnconfigured && (providerStatus === "stale" || supplyAlert === "stale")) {
    return mk({
      kind: "stale",
      level: "warn",
      label: "连接短暂异常",
      bannerBadge: "暂缓派单",
      title: "供给端连接短暂异常",
      message: isOwner
        ? "已暂缓新派单，正在等待供给端恢复连接；在跑任务不受影响。"
        : "供给端连接波动，新任务暂缓派发，当前排队记录已保留。",
      attention: false,
      showBanner: true,
    });
  }

  // 5d. 普通离线/未连入
  if (!providerOnline && providerStatus !== "online") {
    if (!isOwner && !isUnconfigured && hasExplicitStatus && providerStatus === "offline") {
      return mk({
        kind: "offline_member",
        level: "warn",
        label: "供给端暂时离线",
        bannerBadge: "暂停派单",
        title: "供给端暂时离线",
        message: "新任务暂停派发，当前排队记录已保留。",
        attention: false,
        showBanner: true,
      });
    }
    return mk({
      kind: isUnconfigured ? "unconfigured" : "offline_idle",
      level: "mute",
      label: "本机供给端未连入",
      title: "本机供给端未连入",
      message: isOwner ? "请先在池主本机启动供给端守护。" : "新任务暂停派发，当前排队记录已保留。",
      attention: false,
      showBanner: false,
    });
  }

  // 6. 正常在线
  return mk({});
}

/**
 * 唯一供给风险与结果抢救横幅渲染（主卡与抢卡抽屉共用；自动恢复型供给冻结绝不展示人工解冻按钮）。
 * @param {any} pool
 * @param {number} [now]
 * @param {{surface?: "card" | "drawer"}} [opts]
 */
function colabSupplyBanner(pool, now = (D?.generated || Date.now() / 1000), opts = {}) {
  const sm = colabSupplyMeta(pool, now);
  if (!sm.showBanner) return "";
  const badgeCls = sm.level === "bad" ? "b-bad" : "b-warn";
  const badgeTxt = sm.bannerBadge || sm.label;
  const cdHtml = sm.kind === "rescuing" && sm.until != null
    ? `<span class="colab-supply-cd sm num" data-cgrab-cd="${esc(String(sm.until))}" data-cgrab-lbl="剩余抢救">${esc(colabGrabCountdownText("剩余抢救", sm.until, now))}</span>`
    : "";
  const extraTxt = [sm.extra, opts.surface === "drawer" ? sm.upgradeHint : ""].filter(Boolean).join(" · ");
  return `<div class="colab-supply-banner is-${sm.level}" data-colab-supply="${esc(pool?.pool_id || "")}" data-supply-kind="${esc(sm.kind)}">
    <div class="colab-supply-hd">
      <b>${esc(sm.title)}</b>
      <span class="badge ${badgeCls} tag-sm">${esc(badgeTxt)}</span>
      ${helpTip("colab_guard")}
      ${cdHtml}
    </div>
    <div class="colab-supply-msg sm">${esc(sm.message)}</div>
    ${extraTxt ? `<div class="colab-supply-sub sm mut">${esc(extraTxt)}</div>` : ""}
  </div>`;
}

/**
 * 读取 Colab 池当前有效并发上限唯一入口（严格消费后端 effective_cap，绝不在前端重算）。
 * @param {any} p
 * @returns {number}
 */
function colabEffectiveCap(p) {
  const eff = p?.effective_cap;
  if (typeof eff === "number" && Number.isFinite(eff) && eff >= 1) return Math.round(eff);
  const cfg = p?.max_concurrent;
  if (typeof cfg === "number" && Number.isFinite(cfg) && cfg >= 1) return Math.round(cfg);
  return 1;
}

/**
 * 统一生成 Colab 池并发模式与探测现状大白话摘要（主卡、编辑抽屉与只读详情共用唯一实现）。
 * 严格使用空值判断区分 detected_cap === 0 与 null/undefined。
 * @param {any} p
 * @param {number} [now]
 */
function colabConcurrencySummary(p, now = (D?.generated || Date.now() / 1000)) {
  const mode = p?.concurrency_mode === "auto" ? "auto" : "manual";
  const maxC = Math.max(1, Math.round(Number(p?.max_concurrent || 1)));
  const effCap = colabEffectiveCap(p);
  const hasDetected = p?.detected_cap !== null && p?.detected_cap !== undefined
    && typeof p.detected_cap === "number" && Number.isFinite(p.detected_cap);
  const detected = hasDetected ? Math.max(0, Math.round(p.detected_cap)) : null;
  const detectedAt = typeof p?.detected_cap_at === "number" && Number.isFinite(p.detected_cap_at) ? p.detected_cap_at : null;
  const nextProbeAt = typeof p?.next_probe_at === "number" && Number.isFinite(p.next_probe_at) ? p.next_probe_at : null;
  let probeHint = "";
  if (nextProbeAt !== null) {
    if (nextProbeAt > now) {
      const remMin = Math.max(1, Math.ceil((nextProbeAt - now) / 60));
      probeHint = `最早约 ${remMin} 分钟后再探`;
    } else {
      probeHint = "有额外排队时再探";
    }
  }
  const atSuffix = detectedAt !== null ? `（确认于 ${tsNear(detectedAt)}）` : "";
  if (hasDetected && detected === 0) {
    return {
      mode, maxC, effCap, detected: 0, hasDetected: true, detectedAt, nextProbeAt, probeHint,
      tone: "warn",
      badge: "账号会话已满",
      text: "账号会话已满，可能有池外会话占用，稍后重试",
      tip: `最近一次申请返回账号并发会话已满，且池内当前没有占用显卡${atSuffix}；可能有池外会话占用名额，冷却后自动重试`,
    };
  }
  if (mode === "auto") {
    if (!hasDetected) {
      return {
        mode, maxC, effCap, detected: null, hasDetected: false, detectedAt, nextProbeAt, probeHint: "",
        tone: "mute",
        badge: "自动探测",
        text: `自动探测 · 安全上限 ${maxC} 张`,
        tip: `自动探测模式：按需申请并自动收敛到账号实际并发上限，最高不超过安全上限 ${maxC} 张`,
      };
    }
    const text = `当前探测账号并发上限约 ${detected} 张${probeHint ? ` · ${probeHint}` : ""}`;
    return {
      mode, maxC, effCap, detected, hasDetected: true, detectedAt, nextProbeAt, probeHint,
      tone: detected < maxC ? "acc" : "ok",
      badge: `自动 · 约 ${detected} 张`,
      text,
      tip: `自动探测模式（安全上限 ${maxC} 张）：最近确认账号约可开 ${detected} 张${atSuffix}${probeHint ? `；${probeHint}` : ""}`,
    };
  }
  if (hasDetected && detected !== null && detected > 0 && detected < maxC) {
    const text = `手动封顶 ${maxC} 张 · 账号当前约可开 ${detected} 张`;
    return {
      mode, maxC, effCap, detected, hasDetected: true, detectedAt, nextProbeAt, probeHint,
      tone: "warn",
      badge: `手动 ${maxC} 张`,
      text,
      tip: `手动封顶模式：固定最大并发 ${maxC} 张，最近探测账号实际约可开 ${detected} 张${atSuffix}；已暂停超额开卡${probeHint ? `（${probeHint}）` : ""}`,
    };
  }
  return {
    mode, maxC, effCap, detected, hasDetected, detectedAt, nextProbeAt, probeHint: "",
    tone: "mute",
    badge: `手动 ${maxC} 张`,
    text: `手动封顶 ${maxC} 张`,
    tip: `手动封顶模式：固定最大并发 ${maxC} 张`,
  };
}

// Colab 池排队排位理由唯一中文映射（主卡排队表与悬停提示共用）
const COLAB_RANK_REASON = {
  direct:           {label: "空闲直跑", tone: "ok",   desc: "当前唯一候选，满足条件即可直接上卡"},
  fair:             {label: "公平排位", tone: "acc",  desc: "多人竞争中，按近 7 天池任务 CU ÷ 权重升序排位"},
  fifo:             {label: "同额先到", tone: "mute", desc: "成员份额相同或单人多单，按提交先后排位"},
  starvation_guard: {label: "久等保护", tone: "warn", desc: "等待满 30 分钟触发防饿死保护，优先放行"},
};

/** @param {string | null | undefined} reason */
function colabRankReasonMeta(reason) {
  return reason && Object.prototype.hasOwnProperty.call(COLAB_RANK_REASON, reason)
    ? COLAB_RANK_REASON[reason]
    : null;
}

/**
 * 格式化 Colab 成员权重（最多保留 3 位小数去尾零，与后端 check_member_weights 精度对齐）。
 * @param {any} w
 */
function colabWeightText(w) {
  const n = Number(w);
  if (!Number.isFinite(n) || n <= 0) return "1";
  return String(+(n.toFixed(3)));
}

/**
 * 在池级成员映射（member_weights / member_cu_7d）中大小写容错取值。
 * @param {Record<string, any> | null | undefined} map
 * @param {string} user
 * @param {number} [fallback]
 * @returns {number}
 */
function colabMemberLookup(map, user, fallback = 0) {
  if (!map || typeof map !== "object" || !user) return fallback;
  if (Object.prototype.hasOwnProperty.call(map, user)) {
    const v = Number(map[user]);
    return Number.isFinite(v) ? v : fallback;
  }
  const low = String(user).toLowerCase();
  for (const [k, raw] of Object.entries(map)) {
    if (String(k).toLowerCase() === low) {
      const v = Number(raw);
      return Number.isFinite(v) ? v : fallback;
    }
  }
  return fallback;
}

/**
 * 统一判定当前登录用户是否有权修改 Colab 池成员权重（对齐后端 pools.can_manage_weights）。
 * @param {any} p
 */
function colabCanManageWeights(p) {
  if (!p) return false;
  if (p.is_owner) return true;
  if (!LIVE || !ME || ME.write === false) return false;
  return ME.role === "admin" && Array.isArray(ME.scopes) && ME.scopes.includes("admin");
}

/**
 * Colab 池排队行状态徽标唯一映射（waitingTable 与 rankTip 共用）。
 * @param {any} x
 */
function colabWaitStateMeta(x) {
  if (x?.drive_stage === "preparing") {
    return {code: "preparing", label: "准备输入中", tone: "acc", why: x.why || "正在准备本次输入与断点，完成后自动启动"};
  }
  const dbm = typeof colabDriveBlockMeta === "function" ? colabDriveBlockMeta(x?.drive_block_reason) : null;
  if (dbm) {
    return {code: dbm.code, label: dbm.label, tone: dbm.tone, why: dbm.text};
  }
  if (x?.locked) return {code: "launching", label: "启动预留", tone: "warn", why: x.lock_reason || x.why || "任务正在启动预留中，即将上卡"};
  if (x?.status === "launching") return {code: "launching", label: "申请中", tone: "warn", why: x.why || "正在申请新 Colab 实例"};
  if (!x?.other && x?.budget_block_reason) return {code: "budget", label: "预算暂停", tone: "bad", why: x.budget_block_reason};
  if (x?.eta_state === "blocked") return {code: "blocked", label: "受阻", tone: "mute", why: x.why || "暂未满足调度条件"};
  if (x?.eta_state === "waiting_grab") return {code: "waiting_grab", label: "排队中", tone: "info", why: x.why || "当前无可用兼容热卡，等待自动抢卡或成员释放热卡"};
  if (x?.eta_state === "estimated") return {code: "estimated", label: "排队中", tone: "info", why: x.why || "已按现有热卡顺延排期"};
  return waitStateMeta(x);
}

/**
 * Colab 池排队行第 1 列（排位 + 大白话理由徽标）唯一渲染。
 * @param {any} x
 */
function colabWaitingRankHtml(x) {
  if (x?.drive_stage === "preparing") return `<span class="badge b-acc tag-sm">准备输入</span>`;
  if (x?.drive_block_reason) return `<span class="badge b-warn tag-sm">同步受阻</span>`;
  if (x?.locked) return `<span class="badge b-warn tag-sm">启动中</span>`;
  if (typeof x?.fair_rank === "number" && Number.isFinite(x.fair_rank)) {
    const rm = colabRankReasonMeta(x.rank_reason);
    return `<span class="colab-rank-cell"><b class="num">#${x.fair_rank}</b>${rm ? `<span class="badge b-${rm.tone} tag-sm colab-rank-tag">${esc(rm.label)}</span>` : ""}</span>`;
  }
  if (x?.eta_state === "blocked") return `<span class="badge b-mute tag-sm">受阻</span>`;
  return x?.pool_rank != null ? `<span class="num">#${x.pool_rank}</span>` : `<span class="mut">—</span>`;
}

/**
 * @param {ColabDeadline & {other?: boolean}} x
 */
function colabDeadlineHtml(x) {
  if (!x || x.other) return "";
  const parts = [];
  if (x.budget_block_reason) parts.push(`<span class="bad">${esc(x.budget_block_reason)}</span>`);
  if (x.lifetime_warning) parts.push(`<span class="warn">${esc(x.lifetime_warning)}</span>`);
  if (x.est_switch_ts) parts.push(`<span class="warn">${esc(ts(x.est_switch_ts))} 预计换卡</span>`);
  if (x.est_cu != null && !x.budget_block_reason) {
    const cost = `预计 ${g1(x.est_cu)} CU`;
    parts.push(x.budget_ddl && x.available_cu != null
      ? `<span class="bad">预算不足 · ${cost}，可用 ${g1(x.available_cu)} CU</span>`
      : `<span class="mut">${cost}</span>`);
  }
  return parts.length ? `<span class="colab-deadline">${parts.join("")}</span>` : "";
}

/**
 * Colab 池排队行预计开跑/结束列唯一渲染（严格区分 preparing / drive_block / locked / estimated / waiting_grab / blocked）。
 * @param {any} x
 * @param {number} now
 */
function colabWaitingEtaCell(x, now) {
  const risk = colabDeadlineHtml(x);
  if (x?.drive_stage === "preparing") {
    return `<td class="sm nw num" ${tip(x.why || "正在准备本次输入与断点，完成后自动启动")}><span class="badge b-acc tag-sm">准备输入中</span></td>`;
  }
  const dbm = typeof colabDriveBlockMeta === "function" ? colabDriveBlockMeta(x?.drive_block_reason) : null;
  if (dbm) {
    return `<td class="sm nw num" ${tip(dbm.text)}><span class="mut">等待同步就绪</span></td>`;
  }
  if (x?.locked) {
    return `<td class="sm nw num" ${tip(x.lock_reason || "任务正在启动预留中，即将上卡")}><span class="badge b-warn tag-sm">即将上卡</span></td>`;
  }
  if (!x?.other && x?.budget_block_reason) return `<td class="sm num">${risk}</td>`;
  if (x?.eta_state === "estimated" && typeof x.est_start_ts === "number" && Number.isFinite(x.est_start_ts)) {
    const sameDay = (a, b) => new Date(a * 1000).toDateString() === new Date(b * 1000).toDateString();
    const sTs = x.est_start_ts;
    const eTs = typeof x.est_end_ts === "number" && Number.isFinite(x.est_end_ts) ? x.est_end_ts : null;
    const sTxt = sTs <= now + 60 ? "马上" : (sameDay(sTs, now) ? tsHM(sTs) : ts(sTs));
    const eTxt = eTs != null ? (sameDay(eTs, sTs) ? tsHM(eTs) : ts(eTs)) : "";
    const roughPrefix = x.eta_rough ? "约 " : "";
    const rangeTxt = eTxt ? `${roughPrefix}${sTxt} → ${eTxt}` : `${roughPrefix}${sTxt}`;
    const accHtml = x.est_accel ? `<span class="mut colab-eta-acc"> · ${esc(x.est_accel)}</span>` : "";
    const tips = [
      `预计开始：${x.eta_rough ? "约 " : ""}${ts(sTs)}`,
      eTs != null ? `预计结束：${x.eta_rough ? "约 " : ""}${ts(eTs)}` : "预计结束时间暂不确定",
      x.est_slot_host_id || x.est_accel ? `预计用卡：${[x.est_accel, x.est_slot_host_id].filter(Boolean).join(" · ")}` : "",
      x.eta_rough ? "粗估提示：本单或前序任务无精确估时/已超估，时间仅供参考" : "",
    ].filter(Boolean);
    return `<td class="sm nw num colab-eta-cell" ${tip(tips.join("\n"))}><span>${esc(rangeTxt)}</span>${accHtml}${risk}</td>`;
  }
  if (x?.eta_state === "waiting_grab") {
    return `<td class="sm nw num" ${tip("当前无可用兼容热卡，待自动抢卡或热卡空闲后重新推算")}><span class="badge b-acc tag-sm">等抢卡</span>${risk}</td>`;
  }
  if (x?.eta_state === "blocked") {
    return `<td class="sm nw num" ${tip(x.why || "暂未满足调度条件")}><span class="mut">暂不推演</span>${risk}</td>`;
  }
  return `<td class="sm nw num"><span class="mut">—</span></td>`;
}

/**
 * Colab 池排队行排位悬停解释唯一生成。
 * @param {any} x
 * @param {number} now
 */
function colabRankTip(x, now) {
  const lines = [];
  const rm = colabRankReasonMeta(x?.rank_reason);
  if (x?.locked) {
    lines.push(`启动预留中（池内顺序 #${x.pool_rank ?? 1}，即将上卡）`);
  } else if (typeof x?.fair_rank === "number" && Number.isFinite(x.fair_rank)) {
    lines.push(`候选顺位 #${x.fair_rank}${rm ? ` · ${rm.label}` : ""}`);
    if (rm) lines.push(rm.desc);
  } else if (x?.eta_state === "blocked") {
    lines.push("暂未参与排位（受阻）");
  } else if (x?.pool_rank != null) {
    lines.push(`池内排队 #${x.pool_rank}`);
  }
  const hasCu = typeof x?.member_cu_7d === "number" && Number.isFinite(x.member_cu_7d);
  const hasW = typeof x?.member_weight === "number" && Number.isFinite(x.member_weight) && x.member_weight > 0;
  if (hasCu || hasW) {
    const whoPrefix = isOtherJob(x) ? (otherPersonName(x) ? `${otherPersonName(x)}` : "该成员") : (x.user || "提交者");
    const bits = [];
    if (hasCu) bits.push(`近 7 天池任务 ${g1(x.member_cu_7d)} CU`);
    if (hasW) bits.push(`权重 ×${colabWeightText(x.member_weight)}`);
    lines.push(`${whoPrefix}：${bits.join(" · ")}`);
  }
  const waitSec = typeof x?.wait_s === "number" && Number.isFinite(x.wait_s)
    ? x.wait_s
    : (x?.since ? Math.max(0, Math.round(now - x.since)) : null);
  if (waitSec != null) lines.push(`已等待 ${dur(waitSec)}`);
  const dbm = typeof colabDriveBlockMeta === "function" ? colabDriveBlockMeta(x?.drive_block_reason) : null;
  if (dbm) lines.push(`同步阻塞：${dbm.text}`);
  else if (x?.drive_stage === "preparing") lines.push("同步阶段：正在准备本次输入与断点");
  if (x?.why) lines.push(`状态：${x.why}`);
  return lines.join("\n");
}

/**
 * 格式化 Colab 抢卡目标档位序列（主卡进度区与抽屉共用唯一实现）。
 * @param {Array<{accel?: string, high_mem?: boolean}> | null | undefined} targets
 * @param {{accel?: string, high_mem?: boolean, tier?: number} | null | undefined} [matched]
 */
function colabGrabTargetsText(targets, matched = null) {
  if (matched && matched.accel) {
    const tPrefix = matched.tier ? `命中 #${matched.tier} · ` : "";
    return `${tPrefix}${matched.accel}${matched.high_mem ? " (高内存)" : ""}`;
  }
  const list = Array.isArray(targets) ? targets : [];
  if (!list.length) return "系统默认顺位";
  return list.map(t => `${t.accel || "GPU"}${t.high_mem ? "(高内存)" : ""}`).join(" → ");
}

/** @param {number} sec */
function colabGrabCountdownStr(sec) {
  const s = Math.max(0, Math.round(sec));
  if (s <= 0) return "即将试抢";
  if (s >= 3600) {
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
    return m > 0 ? `${h} 小时 ${m} 分` : `${h} 小时`;
  }
  const m = Math.floor(s / 60), r = s % 60;
  return m > 0 ? `${m} 分 ${r < 10 ? "0" + r : r} 秒` : `${r} 秒`;
}

/**
 * 统一生成自动抢卡倒计时文案（colabGrabNextInfo 与 colabGrabClockSync 共用唯一实现）。
 * @param {string} label
 * @param {number} targetAt
 * @param {number} now
 */
function colabGrabCountdownText(label, targetAt, now) {
  const rem = Math.max(0, Math.round(targetAt - now));
  if (rem <= 0) {
    if (label === "剩余抢救") return "抢救窗已到期，等待最终确认";
    if (label === "下次试抢") return "下次试抢：即将执行";
    if (label === "下次探测") return "探测窗口已到，有额外排队时再探";
    return "冷却已结束，即将试抢";
  }
  return `${label}：${colabGrabCountdownStr(rem)}（${tsHM(targetAt)}）`;
}

/**
 * 归一化不可用档位键集合（兼容后端 dict / 数组 / Set）。
 * @param {any} raw
 * @returns {Set<string>}
 */
function _colabIneligibleSet(raw) {
  /** @type {Set<string>} */
  const out = new Set();
  if (!raw) return out;
  if (raw instanceof Set) {
    raw.forEach(k => { if (k) out.add(String(k)); });
    return out;
  }
  if (Array.isArray(raw)) {
    raw.forEach(k => { if (k) out.add(String(k)); });
    return out;
  }
  if (typeof raw === "object") {
    for (const [k, v] of Object.entries(raw)) {
      if (k && v !== false && v != null) out.add(String(k));
    }
  }
  return out;
}

/**
 * 归一化主卡直显的自动抢卡进度对象（兼容离线旧快照无 grab_progress 时从 grab_summary/grab_attention 降级）。
 * @param {any} p
 */
function colabGrabProgressOf(p) {
  const provFrozen = p?.provider_frozen === true;
  const provStatus = typeof p?.provider_status === "string" ? p.provider_status : null;
  const gp = p?.grab_progress;
  if (gp && typeof gp === "object") {
    const tasks = Array.isArray(gp.tasks) ? gp.tasks : [];
    const tierCool = gp.tier_cool && typeof gp.tier_cool === "object" ? gp.tier_cool : {};
    const inelig = gp.ineligible_tiers && typeof gp.ineligible_tiers === "object" ? gp.ineligible_tiers : {};
    const rl = typeof gp.rate_limit_until === "number" && Number.isFinite(gp.rate_limit_until) ? gp.rate_limit_until : null;
    const leaseFrozen = !!(gp.lease_frozen ?? p?.lease_frozen);
    const hasReconcileBlock = !!gp.has_reconcile_block || tasks.some(t => t && t.status === "needs_reconcile");
    const active = !!gp.active || leaseFrozen || hasReconcileBlock || tasks.length > 0 || rl != null || Object.keys(tierCool).length > 0;
    return {
      active,
      lease_frozen: leaseFrozen,
      provider_frozen: provFrozen,
      provider_status: provStatus,
      has_reconcile_block: hasReconcileBlock,
      settings: gp.settings || {...COLAB_GRAB_DEFAULT_SETTINGS},
      targets: Array.isArray(gp.targets) ? gp.targets : [],
      next_check_at: typeof gp.next_check_at === "number" && Number.isFinite(gp.next_check_at) ? gp.next_check_at : null,
      rate_limit_until: rl,
      rate_limit_streak: Number(gp.rate_limit_streak || 0),
      tier_cool: tierCool,
      ineligible_tiers: inelig,
      last_check: gp.last_check || null,
      tasks,
      history_count: Number(gp.history_count || 0),
    };
  }
  const att = p?.grab_attention || null;
  const gs = p?.grab_summary || {};
  const leaseFrozen = !!(p?.lease_frozen ?? att?.frozen);
  const hasAny = !!att || leaseFrozen || (Number(gs.waiting || 0) + Number(gs.submitting || 0) + Number(gs.paused || 0) + Number(gs.attention || 0)) > 0;
  return {
    active: hasAny,
    lease_frozen: leaseFrozen,
    provider_frozen: provFrozen,
    provider_status: provStatus,
    has_reconcile_block: !!att?.needs_reconcile,
    settings: {...COLAB_GRAB_DEFAULT_SETTINGS},
    targets: (Array.isArray(p?.gpu_order) ? p.gpu_order : []).map(a => ({accel: a, high_mem: !!p?.high_mem})),
    next_check_at: null,
    rate_limit_until: null,
    rate_limit_streak: 0,
    tier_cool: {},
    ineligible_tiers: {},
    last_check: null,
    tasks: [],
    history_count: 0,
  };
}

/**
 * 统一判定抢卡任务是否已发出未拒绝的在途提交（兼容主卡摘要 submit_sent 与抽屉完整 attempt 对象）。
 * @param {any} t
 * @returns {boolean}
 */
function colabGrabTaskSent(t) {
  if (typeof t?.submit_sent === "boolean") return t.submit_sent;
  return !!(t?.attempt && t.attempt.submit_sent && !t.attempt.refused);
}

/**
 * 统一判定 Colab 自动抢卡是否处于限流冷却中（主卡进度区与抽屉共用唯一口径）。
 * @param {any} grab
 * @param {number} now
 * @returns {boolean}
 */
function colabGrabInRateLimit(grab, now) {
  const rl = Number(grab?.rate_limit_until);
  return Number.isFinite(rl) && rl > now;
}

/**
 * 统一计算单条 Colab 自动抢卡任务可执行动作规格（主卡进度区与抢卡抽屉共用唯一实现，杜绝行为分叉）。
 * @param {any} t
 * @param {{canManage: boolean, leaseFrozen?: boolean, providerFrozen?: boolean, providerStatus?: string | null, rateLimitUntil?: number | null, providerOnline?: boolean, providerReconciled?: boolean, busy?: boolean, now: number}} ctx
 * @returns {Array<{id: string, cardAct: string, drawerAct: string, label: string, cls: string, confirm: boolean, danger: boolean, impact: string, enabled: boolean, disabled: boolean, reason: string}>}
 */
function colabGrabActions(t, ctx) {
  if (!ctx?.canManage || !t) return [];
  const st = String(t.status || "");
  const sent = colabGrabTaskSent(t);
  const frozen = !!ctx.leaseFrozen;
  const busy = !!ctx.busy;
  const inRateLimit = colabGrabInRateLimit({rate_limit_until: ctx.rateLimitUntil}, ctx.now);
  const tryReason = ctx.providerFrozen
    ? "供给端离线超过 3 分钟已自动冻结，恢复核对后自动解除"
    : (ctx.providerStatus === "reconciling" || ctx.providerReconciled === false
      ? (ctx.providerStatus === "online" ? "暂缓新申请" : "本机供给端尚未完成启动核对")
      : (ctx.providerStatus === "stale"
        ? "供给端连接短暂异常，已暂缓新申请"
        : (!ctx.providerOnline
          ? "本机供给端未连入"
          : (inRateLimit ? "处于 Colab 限流冷却中" : ""))));
  /** @type {Array<{id: string, cardAct: string, drawerAct: string, label: string, cls: string, confirm: boolean, danger: boolean, impact: string, enabled: boolean, disabled: boolean, reason: string}>} */
  const list = [];
  if (st === "waiting" && !sent && !frozen) {
    const disabled = busy || !!tryReason;
    list.push({
      id: "try_now", cardAct: "grab-try", drawerAct: "try_now",
      label: "立即试抢", cls: "btn mini-btn pri", confirm: false, danger: false, impact: "",
      enabled: !disabled, disabled, reason: tryReason,
    });
  }
  if ((st === "paused" || st === "tripped") && !sent) {
    list.push({
      id: "resume", cardAct: "grab-resume", drawerAct: "resume",
      label: "恢复", cls: "btn mini-btn pri", confirm: false, danger: false, impact: "",
      enabled: !busy, disabled: busy, reason: "",
    });
  }
  if (st === "needs_reconcile" || st === "submitting" || (st === "paused" && sent)) {
    list.push({
      id: "reconcile", cardAct: "grab-reconcile", drawerAct: "reconcile",
      label: "发起只读核对", cls: "btn mini-btn pri", confirm: false, danger: false, impact: "",
      enabled: !busy, disabled: busy, reason: "",
    });
  }
  if (!COLAB_GRAB_TERM.has(st) && st !== "paused" && !COLAB_GRAB_NOCANCEL.has(st) && !sent) {
    list.push({
      id: "pause", cardAct: "grab-pause", drawerAct: "pause",
      label: "暂停", cls: "btn mini-btn", confirm: true, danger: false,
      impact: "暂停自动抢卡，恢复后继续按节奏申请。",
      enabled: !busy, disabled: busy, reason: "",
    });
  }
  if (!COLAB_GRAB_TERM.has(st) && !COLAB_GRAB_NOCANCEL.has(st) && !sent) {
    list.push({
      id: "cancel", cardAct: "grab-cancel", drawerAct: "cancel",
      label: "取消本次申请", cls: "btn mini-btn dz", confirm: true, danger: true,
      impact: "取消本次自动抢卡申请（保留排队任务）。",
      enabled: !busy, disabled: busy, reason: "",
    });
  }
  return list;
}

/**
 * 基于共享动作规格渲染主卡或抽屉抢卡按钮组（唯一按钮渲染入口；红字危险项统一经 popMenu + subPops 收进「更多 ▾」）。
 * @param {string} pid
 * @param {any} t
 * @param {{canManage: boolean, leaseFrozen?: boolean, providerFrozen?: boolean, providerStatus?: string | null, rateLimitUntil?: number | null, providerOnline?: boolean, providerReconciled?: boolean, busy?: boolean, now: number}} ctx
 * @param {"card" | "drawer"} surface
 */
function colabGrabActionBtns(pid, t, ctx, surface) {
  const actions = colabGrabActions(t, ctx);
  if (!actions.length) return "";
  const isCard = surface === "card";
  const primary = actions.filter(a => !a.danger);
  const dangerous = actions.filter(a => a.danger);
  const primaryHtml = primary.map(a => {
    const actName = isCard ? a.cardAct : a.drawerAct;
    const baseAttrs = isCard
      ? `data-cp-act="${actName}" data-cpid="${esc(pid)}" data-tid="${esc(t.id)}"`
      : `data-cgrab="${actName}" data-tid="${esc(t.id)}"`;
    const disAttr = a.disabled ? " disabled" : "";
    const tipAttr = a.reason ? ` ${tip(a.reason)}` : "";
    if (a.confirm) {
      return colabConfirmBtn(
        JSON.stringify([actName, pid, t.id]),
        `${baseAttrs}${disAttr}`,
        a.label,
        `${t.job_name || t.id} · ${a.impact}`,
        a.cls,
      );
    }
    return `<button type="button" class="${a.cls}" ${baseAttrs}${disAttr}${tipAttr}>${esc(a.label)}</button>`;
  }).join("");
  let moreHtml = "";
  if (dangerous.length) {
    /** @type {Array<Record<string, any>>} */
    const menuItems = [];
    /** @type {Array<Record<string, any>>} */
    const subPops = [];
    for (const a of dangerous) {
      const actName = isCard ? a.cardAct : a.drawerAct;
      const popKey = JSON.stringify([actName, pid, t.id]);
      const baseAttrs = isCard
        ? `data-cp-act="${actName}" data-cpid="${esc(pid)}" data-tid="${esc(t.id)}"`
        : `data-cgrab="${actName}" data-tid="${esc(t.id)}"`;
      const impactTxt = `${t.job_name || t.id} · ${a.impact}`;
      menuItems.push({
        label: a.label,
        sub: a.impact,
        ico: "x",
        danger: true,
        disabled: a.disabled,
        attrs: baseAttrs,
        tip: a.reason || impactTxt,
      });
      if (a.confirm) {
        subPops.push({
          open: popIs("colab", popKey),
          keep: false,
          body: () => `<b>${esc(a.label)}？</b><div class="rn-note">${esc(impactTxt)}</div>`,
          go: () => `<button type="button" class="btn pri dz" ${baseAttrs} data-cp-yes="1">确认${esc(a.label)}</button>`,
        });
      }
    }
    moreHtml = popMenu(
      "colab-grab-more",
      `${surface}:${pid}:${t.id}`,
      {label: "更多", cls: "mini-btn", disabled: !!ctx?.busy, ariaLabel: `自动抢卡任务 ${t.job_name || t.id} 更多操作`},
      menuItems,
      {subPops},
    );
  }
  return primaryHtml + moreHtml;
}

/**
 * 计算单条待抢任务的档位冷却最早解除时刻（严格对齐后端 grab._select_next_colab_tier）：
 * - 先跳过 ineligibleTiers 中不可用档位；
 * - 若过滤后无剩余可用档位，返回 "all_ineligible"；
 * - 若存在任一未冷却的可用档位，返回 null；
 * - 若剩余可用档位全在冷却中，返回最早解除时刻。
 * @param {any} targets
 * @param {Record<string, any>} tierCool
 * @param {number} now
 * @param {any} [ineligibleTiers]
 * @returns {number | "all_ineligible" | null}
 */
function _colabTierAllCoolUntil(targets, tierCool, now, ineligibleTiers) {
  const list = Array.isArray(targets) ? targets : [];
  if (!list.length) return null;
  const inelig = _colabIneligibleSet(ineligibleTiers);
  const cool = tierCool && typeof tierCool === "object" ? tierCool : {};
  let eligibleExists = false;
  /** @type {number | null} */
  let earliest = null;
  for (const t of list) {
    const tk = `${t?.accel || "CPU"}:${t?.high_mem ? "hm" : "std"}`;
    if (inelig.has(tk)) continue;
    eligibleExists = true;
    const u = cool[tk];
    if (typeof u !== "number" || !Number.isFinite(u) || u <= now) return null;
    if (earliest == null || u < earliest) earliest = u;
  }
  if (!eligibleExists) return "all_ineligible";
  return earliest;
}

/**
 * 计算自动抢卡下次重试/冷却解除时刻（唯一口径：与后端 grab._visible_next_check / _plan_new / _select_next_colab_tier 严格对齐）。
 * - 先判切主冻结，再判待核对阻断（不显示倒计时）；
 * - 过滤掉已过期（expires_at <= now 或 <= taskReadyAt）与全档不可用（all_ineligible）的 waiting 任务；
 * - 存在 try_count === 0 的就绪新意图且后端 next_check_at <= now 时，直出「即将立即申请」（零假倒计时）；
 * - 传入 pool 且后端 next_check_at === null（如离线、达账号并发上限等无法确定放行时刻）时，不编造假倒计时；
 * - 过滤后无有效可派单 waiting 任务时，严禁 Math.min(...[])，忽略残留 next_check_at，安全回落到限流冷却 / 档位冷却 / null。
 * @param {any} gp
 * @param {number} now
 * @param {any} [pool]
 */
function colabGrabNextInfo(gp, now, pool = null) {
  if (!gp) return null;
  const provFrozen = !!(pool?.provider_frozen || gp.provider_frozen);
  const provStatus = typeof pool?.provider_status === "string"
    ? pool.provider_status
    : (typeof gp.provider_status === "string" ? gp.provider_status : null);
  if (gp.lease_frozen || pool?.lease_frozen) {
    return {
      targetAt: null,
      label: "已冻结",
      text: provFrozen ? "切主冻结且供给端离线，核实解冻并恢复连接后继续" : "切主冻结，需核实后解冻",
      kind: "frozen",
    };
  }
  if (provFrozen) {
    return {targetAt: null, label: "供给已冻结", text: "供给端离线超过 3 分钟已暂停新派单，恢复核对后自动继续", kind: "provider_frozen"};
  }
  if (provStatus === "reconciling") {
    return {targetAt: null, label: "核对中", text: "供给端正在核对会话，完成后自动继续", kind: "reconciling"};
  }
  if (provStatus === "stale") {
    const provInfo = pool?.provider_info || pool?.provider || null;
    const isUnconf = provInfo && provInfo.configured === false && provInfo.last_seen == null;
    if (!isUnconf) {
      return {targetAt: null, label: "连接异常", text: "供给端连接短暂异常，恢复后自动继续", kind: "stale"};
    }
  }
  const tasks = Array.isArray(gp.tasks) ? gp.tasks : [];
  const hasReconcileBlock = !!gp.has_reconcile_block || tasks.some(t => t && t.status === "needs_reconcile");
  if (hasReconcileBlock) {
    return {targetAt: null, label: "待核对", text: "存在待核对实例，已暂缓新申请", kind: "reconcile"};
  }
  const rlAt = colabGrabInRateLimit(gp, now) ? Number(gp.rate_limit_until) : null;
  const tierCool = gp.tier_cool && typeof gp.tier_cool === "object" ? gp.tier_cool : {};
  const ineligSet = _colabIneligibleSet(gp.ineligible_tiers);
  const waitingTasks = tasks.filter(t => t && t.status === "waiting");
  const coolVals = Object.entries(tierCool)
    .filter(([tk, v]) => !ineligSet.has(tk) && typeof v === "number" && Number.isFinite(v) && v > now)
    .map(([, v]) => v);
  if (waitingTasks.length) {
    if (pool && pool.provider_online === false) {
      if (rlAt != null) {
        return {targetAt: rlAt, label: "限流冷却", text: colabGrabCountdownText("限流冷却", rlAt, now), kind: "rl"};
      }
      if (provStatus === "online") return {targetAt: null, label: "等待中", text: "稍后自动申请", kind: "waiting"};
      return {targetAt: null, label: "等待供给端", text: "本机供给端未连入，连入后自动申请", kind: "offline"};
    }
    const hasExplicitNextCheck = typeof gp.next_check_at === "number" && Number.isFinite(gp.next_check_at);
    const nextCheckReady = (hasExplicitNextCheck && gp.next_check_at > now) ? gp.next_check_at : now;
    /** @type {number[]} */
    const readyTimes = [];
    let hasFreshImmediate = false;
    for (const t of waitingTasks) {
      const expAt = typeof t.expires_at === "number" && Number.isFinite(t.expires_at) ? t.expires_at : null;
      if (expAt != null && expAt <= now) continue;
      const r = t.next_retry_at;
      const retryReady = (typeof r === "number" && Number.isFinite(r) && r > now) ? r : now;
      const tTargets = Array.isArray(t.targets) && t.targets.length ? t.targets : gp.targets;
      const coolReady = _colabTierAllCoolUntil(tTargets, tierCool, now, ineligSet);
      if (coolReady === "all_ineligible") continue;
      const taskReadyAt = coolReady != null ? Math.max(retryReady, coolReady) : retryReady;
      if (expAt != null && expAt <= taskReadyAt) continue;
      if (Number.isFinite(taskReadyAt)) {
        readyTimes.push(taskReadyAt);
        if (t.try_count === 0 && taskReadyAt <= now) hasFreshImmediate = true;
      }
    }
    if (readyTimes.length) {
      if (hasFreshImmediate && rlAt == null && hasExplicitNextCheck && gp.next_check_at <= now) {
        return {targetAt: null, label: "首枪就绪", text: "即将立即申请", kind: "immediate"};
      }
      const minTaskReady = Math.min(...readyTimes);
      if (!hasExplicitNextCheck && pool) {
        if (rlAt != null) {
          return {targetAt: rlAt, label: "限流冷却", text: colabGrabCountdownText("限流冷却", rlAt, now), kind: "rl"};
        }
        const capBlocked = waitingTasks.some(t => t.last_reason === "session_cap")
          || (pool.detected_cap !== null && pool.detected_cap !== undefined && Number(pool.detected_cap) === 0);
        if (capBlocked) {
          const probeAt = typeof pool.next_probe_at === "number" && Number.isFinite(pool.next_probe_at) ? pool.next_probe_at : null;
          if (probeAt != null && probeAt > now) {
            return {targetAt: probeAt, label: "下次探测", text: colabGrabCountdownText("下次探测", probeAt, now), kind: "probe"};
          }
          return {targetAt: null, label: "等待空位", text: "账号并发会话已满，等待空位", kind: "cap"};
        }
        if (minTaskReady > now) {
          return {targetAt: minTaskReady, label: "下次试抢", text: colabGrabCountdownText("下次试抢", minTaskReady, now), kind: "wait"};
        }
        return null;
      }
      let targetAt = Math.max(nextCheckReady, minTaskReady);
      if (rlAt != null) targetAt = Math.max(targetAt, rlAt);
      if (rlAt != null && targetAt === rlAt) {
        return {
          targetAt,
          label: "限流冷却",
          text: colabGrabCountdownText("限流冷却", targetAt, now),
          kind: "rl",
        };
      }
      return {
        targetAt,
        label: "下次试抢",
        text: colabGrabCountdownText("下次试抢", targetAt, now),
        kind: rlAt != null ? "rl" : "wait",
      };
    }
  }
  if (rlAt != null) {
    return {
      targetAt: rlAt,
      label: "限流冷却",
      text: colabGrabCountdownText("限流冷却", rlAt, now),
      kind: "rl",
    };
  }
  if (coolVals.length) {
    const targetAt = Math.min(...coolVals);
    return {
      targetAt,
      label: "档位冷却",
      text: colabGrabCountdownText("档位冷却", targetAt, now),
      kind: "wait",
    };
  }
  return null;
}

const colabGrabFollow = grabFollowClock();
function colabGrabClockStop() {
  colabGrabFollow();
  if (COLAB_GRAB_CLOCK) { clearInterval(COLAB_GRAB_CLOCK); COLAB_GRAB_CLOCK = null; }
}

function colabGrabClockSync() {
  const onColab = route().kind === "colab" || DKEY?.startsWith("colabgrab:");
  const hasEls = onColab && LIVE && !!document.querySelector("[data-cgrab-cd]");
  if (hasEls && !COLAB_GRAB_CLOCK) {
    COLAB_GRAB_CLOCK = setInterval(() => {
      const r = route();
      if (r.kind !== "colab" && !DKEY?.startsWith("colabgrab:")) { colabGrabClockStop(); return; }
      const els = document.querySelectorAll("[data-cgrab-cd]");
      if (!els.length) { colabGrabClockStop(); return; }
      const nowSec = Date.now() / 1000;
      let due = false;
      els.forEach(el => {
        const at = Number(el.getAttribute("data-cgrab-cd"));
        const lbl = el.getAttribute("data-cgrab-lbl") || "下次试抢";
        if (el.hasAttribute("data-cgrab-wait") && Math.round(at - nowSec) <= 0) due = true;
        if (!Number.isFinite(at) || at <= 0) return;
        el.textContent = colabGrabCountdownText(lbl, at, nowSec);
      });
      if (colabGrabFollow(due && !OFFLINE, overviewReads > 0 || PENDING || !!TL.d)) return poll(undefined, true);
    }, 1000);
  } else if (!hasEls && COLAB_GRAB_CLOCK) {
    colabGrabClockStop();
  }
}

/**
 * 统一构造 Colab 池后端 API 路径：保留字面 `colab:` 前缀，仅对 owner 部分做百分号编码（匹配 serve.py 路由正则）。
 * @param {string} pid
 * @param {string} [suffix]
 * @returns {string}
 */
function colabPoolApi(pid, suffix = "") {
  const s = String(pid || "").trim();
  if (s.startsWith("colab:")) return `api/colab/pools/colab:${encodeURIComponent(s.slice(6))}${suffix}`;
  return `api/colab/pools/${encodeURIComponent(s)}${suffix}`;
}

// 弹窗和提交共用同一目标标识。快照刷新换单、改选成员或切页后，旧确认失效。
function colabConfirmBtn(key, attrs, label, impact, cls = "btn mini-btn dz") {
  const open = popIs("colab", key);
  const btn = `<button type="button" class="${cls}" ${attrs} aria-haspopup="dialog" aria-expanded="${open}">${esc(label)}</button>`;
  const go = `<button type="button" class="btn pri dz" ${attrs} data-cp-yes="1">确认${esc(label)}</button>`;
  return popConfirm(btn, open, `<b>${esc(label)}？</b><div class="rn-note">${esc(impact)}</div>`, go);
}

function colabConfirmed(key, yes) {
  if (yes === "1") {
    if (!popIs("colab", key)) return false;
    popClose();
    return true;
  }
  popToggle("colab", key, {route: location.hash});
  render(false);
  return false;
}

function colabJobKey(act, pid, project, jobs, job, aid = "") {
  return JSON.stringify([act, pid, project, jobs, job, aid]);
}

/**
 * 空闲热卡（warm_idle）「立即释卡」唯一操作规格（popMenu「更多 ▾」菜单项与 subPops 原地 popConfirm 共用）。
 * @param {any} p
 * @param {any} wc
 * @param {string} hid
 * @param {string} label
 */
function colabWarmReleaseSpec(p, wc, hid, label) {
  if (!wc || wc.state !== "warm_idle" || wc.guard_state === "rescuing" || !LIVE || !p?.is_owner || ME?.write === false) return null;
  const sname = String(wc.session_name || "").trim();
  const safeHid = String(hid || wc.host_id || "").trim();
  const keyId = sname || safeHid;
  if (!keyId) return null;
  const resultRisk = wc.result_state === "pending" || wc.result_state === "failed" || wc.rescue_until != null;
  const popKey = JSON.stringify(["release-warm", p.pool_id, keyId]);
  const attrs = `data-cp-act="release-warm" data-cpid="${esc(p.pool_id)}" data-sname="${esc(sname)}" data-hid="${esc(safeHid)}"`;
  const title = "立即释卡（省 CU）";
  const impact = resultRisk
    ? `当前检测到 ${sname || label || keyId} 仍有未确认的实验结果；继续操作将先保留实例进入结果抢救，交付确认前不会强行停止。`
    : `立即释放空闲待命热卡 ${sname || label || keyId}，停止继续消耗 CU。`;
  return {
    keyId,
    popKey,
    menuItem: {
      label: title,
      sub: resultRisk ? "结果未确认，将先保留抢救" : "停止空闲待命并停计 CU",
      ico: "power",
      danger: true,
      attrs,
      tip: impact,
    },
    subPop: {
      open: popIs("colab", popKey),
      keep: false,
      body: () => `<b>${esc(title)}？</b><div class="rn-note">${esc(impact)}</div>`,
      go: () => `<button type="button" class="btn pri dz" ${attrs} data-cp-yes="1">确认${esc(title)}</button>`,
    },
  };
}

/**
 * 将内部档位键（如 `A100:hm` / `L4:std`）格式化为面向用户的中文规格名。
 * @param {string} k
 */
function colabTierKeyLabel(k) {
  const s = String(k || "").trim();
  const m = s.match(/^([A-Za-z0-9_-]+):(hm|std)$/);
  if (!m) return s;
  return m[2] === "hm" ? `${m[1]} 高内存` : m[1];
}

/**
 * 将后端错误消息温和包装为面向用户的中文表达，避免透出底层实现词与裸 HTTP 状态码。
 * @param {any} raw
 * @param {string} [fallback]
 * @returns {string}
 */
function colabFriendlyErr(raw, fallback = "操作失败，请稍后重试") {
  const s = String(raw || "").trim();
  if (!s) return fallback;
  return s
    .replace(/\bprovider\b/gi, "本机供给端")
    .replace(/\bseqlock\b/gi, "状态同步")
    .replace(/\battempt(_id)?\b/gi, "本次执行")
    .replace(/\boutbox\b/gi, "待下发队列")
    .replace(/探针/g, "状态检查")
    .replace(/看门狗/g, "超时与预算保护")
    .replace(/租约/g, "用卡记录")
    .replace(/\b([A-Za-z0-9_-]+):hm\b/g, "$1 高内存")
    .replace(/\b([A-Za-z0-9_-]+):std\b/g, "$1")
    .replace(/\s*[（(]\s*(?:HTTP\s*)?(?:412|429|400)\s*[）)]/gi, "")
    .replace(/满卡\/无余量/g, "暂时满卡")
    .replace(/冷却后顺延\/重试/g, "稍后自动顺延重试");
}

/** 归一化 Colab 池列表：优先读 D.colab_pools，旧离线快照自动从 D.my_colab 适配为单人池。 */
function colabPoolsList() {
  if (Array.isArray(D.colab_pools) && D.colab_pools.length) return D.colab_pools;
  const mc = D.my_colab || (ACC.me || ME)?.colab;
  const allHosts = /** @type {any[]} */ (D.hosts || []);
  const ephHosts = allHosts.filter(h => isEphemeralHost(h) && (h.kind === "colab" || h.colab_pool || !h.kind));
  if (!mc && !ephHosts.length) return [];
  const owner = String(ME?.name || "me");
  const pid = `colab:${owner}`;
  return [{
    pool_id: pid,
    _legacy_fallback: true,
    owner,
    label: `${owner} 的 Colab 池`,
    members: [owner],
    shared: false,
    is_owner: true,
    member_weights: {[owner]: 1},
    member_cu_7d: {[owner]: 0},
    concurrency_mode: "manual",
    max_concurrent: Math.max(1, ephHosts.filter(h => h.worker_up).length || 1),
    effective_cap: Math.max(1, ephHosts.filter(h => h.worker_up).length || 1),
    detected_cap: null,
    detected_cap_at: null,
    next_probe_at: null,
    gpu_order: [],
    high_mem: false,
    default_timeout_min: 360,
    default_max_cu: null,
    idle_release_s: 300,
    require_drive_sync: false,
    queues_count: 0,
    job_counts: {queued: 0, running: ephHosts.reduce((a, h) => a + jobsOf(h).length, 0), stopping: 0, done: 0, failed: 0, verify: 0},
    active_leases: ephHosts.filter(h => h.worker_up).length,
    drive_summary: {},
    drive: mc?.drive || null,
    cu_summary: {total_cu: 0, by_user: {}, rows: []},
    balance: mc?.balance ?? null,
    rate: mc?.rate ?? null,
    active: mc?.active ?? ephHosts.filter(h => h.worker_up).length,
    updated: mc?.updated ?? null,
    sync_stale: mc?.sync_stale ?? null,
    expire_at: mc?.expire_at ?? null,
    next_lot: mc?.next_lot ?? null,
    pre_open: mc?.pre_open ?? null,
    lots: mc?.lots || [],
    subscription: mc?.subscription || null,
    provider_online: false,
    provider_info: null,
    warm_cards_count: 0,
    warm_cards: [],
    adoptable_sessions_count: 0,
    adoptable_sessions: [],
    grab_summary: {waiting: 0, submitting: 0, paused: 0, attention: 0},
    grab_attention: null,
    waiting: [],
    waiting_total: 0,
    member_stats: [{user: owner, role: "owner", cu_total: 0, running: ephHosts.filter(h => h.worker_up).length, queued: 0}],
  }];
}

/** 聚合侧边栏 Colab 入口红点数（待接受邀请、池主供给高优故障、余额过低、到期提醒、24h 内将耗尽、自动抢卡暂停或待核对实例）。 */
function colabNavAlerts() {
  const pools = colabPoolsList();
  const now = D.generated || Date.now() / 1000;
  let bad = colabInvitationCount();
  for (const p of pools) {
    const grabAtt = !!(p.grab_attention && !p.grab_attention.paused_only);
    if (grabAtt) bad += Math.max(1, Number(p.grab_attention.count) || 1);
    const sm = colabSupplyMeta(p, now);
    if (p.is_owner && sm.attention && !(sm.kind === "lease_frozen" && grabAtt && p.grab_attention.frozen)) {
      bad += 1;
    }
    const bal = typeof p.balance === "number" && Number.isFinite(p.balance) ? p.balance : null;
    const stale = colabSyncStale({updated: p.updated, sync_stale: p.sync_stale, rate: p.rate, active: p.active});
    const rate = !stale && typeof p.rate === "number" && Number.isFinite(p.rate) && p.rate > 0 ? p.rate : null;
    if (bal !== null && (bal < 10 || (rate && (bal / rate) < 24))) bad += 1;
    const exp = colabExpireFor({expire_at: p.expire_at, effective_expire_at: p.effective_expire_at, lots: p.lots, next_lot: p.next_lot, pre_open: p.pre_open}, now);
    if (exp && (exp.level === "bad" || exp.level === "warn")) bad += 1;
  }
  return bad;
}

/** @param {any} p */
function colabIsShared(p) {
  return !!(p?.shared || (Array.isArray(p?.members) && p.members.length >= 2));
}

/**
 * 统一判定当前登录用户是否有权对 Colab 池内某条任务执行队列/停单/释卡写操作（严格对齐 serve._own_queue 与 ephemeral/stop）：
 * 仅在在线且具备写权限时，管理员（且已为本池成员）或该项目归属人（ME.own 含 project）可操作；
 * 非管理员池主不得对其他成员独立项目的任务展示必定 403 的队列/停单按钮。
 * @param {any} item
 */
function canControlPoolJob(item) {
  return !!item?.project && canWrite(item.project);
}

/**
 * 统一判定当前登录用户是否有权读取某条 Colab 池任务的实时日志（对齐 GET /api/queue/log 的 own="queue" 授权）。
 * @param {any} item
 */
function canReadPoolJobLog(item) {
  if (!LIVE || !ME) return true;
  if (ME.admin) return true;
  const proj = String(item?.project || "").trim();
  if (!proj) return false;
  return Array.isArray(ME.own) && ME.own.includes(proj);
}

function colabPoolVisible(pid) {
  return !LIVE || colabPoolsList().some(x => x.pool_id === pid);
}
function logTailVisible(q) {
  return canReadPoolJobLog(q) && (!q.host.startsWith("colab:") || colabPoolVisible(q.host));
}
// 覆盖从抽屉进入帮助、后台刷新时被移出池、切号或权限切换等场景。
function colabPruneAccess() {
  if (LIVE && COLAB_LIVE.user && ME?.name && COLAB_LIVE.user !== ME.name) {
    colabClearSensitive();
    return;
  }
  const list = colabPoolsList();
  for (const pid of Object.keys(COLAB_LIVE.myDriveByPool)) {
    const pHit = list.find(x => x.pool_id === pid);
    if (!pHit || pHit.is_owner) delete COLAB_LIVE.myDriveByPool[pid];
  }
  if (CED) {
    const pEd = list.find(x => x.pool_id === CED.pid);
    if (!colabPoolVisible(CED.pid) && !colabCanEdit(CED.pid)) colabEditLeave();
    else if (pEd) {
      if (CED.hostView && Boolean(CED.hostView.is_owner) !== Boolean(pEd.is_owner)) CED.hostView = null;
      if (Boolean(CED.wasOwner) !== Boolean(pEd.is_owner) || Boolean(CED.wasCanManageWeights) !== Boolean(colabCanManageWeights(pEd))) {
        CED.membersData = null;
        CED.pendingInvites = [];
        CED.revocations = [];
        CED.wasOwner = !!pEd.is_owner;
        CED.wasCanManageWeights = colabCanManageWeights(pEd);
      }
    }
  }
  if (CGRAB) {
    const pGr = list.find(x => x.pool_id === CGRAB.pid);
    if (!colabPoolVisible(CGRAB.pid) || (pGr && CGRAB.data && Boolean(CGRAB.data.is_owner) !== Boolean(pGr.is_owner))) {
      colabGrabLeave();
    }
  }
  if (WLT && !logTailVisible(WLT.q)) logTailLeave();
  for (const key of Object.keys(COLAB_SER)) {
    if (!colabPoolVisible(key.slice(0, key.lastIndexOf(":")))) delete COLAB_SER[key];
  }
  for (const pid of Object.keys(COLAB_HIST_UI)) {
    if (colabPoolVisible(pid)) continue;
    delete COLAB_HIST_UI[pid];
  delete COLAB_RACKS_TAB[pid];
    for (const key of Object.keys(PHKG)) if (key.startsWith(`ch:${pid}:`)) delete PHKG[key];
  }
}

/** @param {any} p */
function colabHistState(p) {
  const pid = p.pool_id;
  const shared = colabIsShared(p);
  const defTab = shared ? "usage" : "cu";
  if (!COLAB_HIST_UI[pid]) COLAB_HIST_UI[pid] = {tab: defTab, range: "24h", focus: null};
  const st = COLAB_HIST_UI[pid];
  if (!shared && st.tab === "usage") st.tab = "cu";
  return st;
}
function colabHistClear(resetFocus = false) {
  for (const k of Object.keys(PHKG)) {
    if (k.startsWith("ch:")) delete PHKG[k];
  }
  if (resetFocus) {
    for (const st of Object.values(COLAB_HIST_UI)) st.focus = null;
  }
}
/**
 * @param {string} pid
 * @param {string} range
 */
function colabSeriesData(pid, range) {
  const offline = D?._colab_series?.[pid]?.[range];
  if (offline) return {data: offline, busy: false, err: null};
  const e = COLAB_SER[`${pid}:${range}`];
  return e ? {data: e.data, busy: !!e.busy, err: e.err} : {data: null, busy: false, err: null};
}
/**
 * @param {string} pid
 * @param {string} range
 * @param {boolean} [force]
 */
function ensureColabSeries(pid, range, force = false) {
  if (D?._colab_series?.[pid]?.[range]) return;
  if (!LIVE) return;
  const key = `${pid}:${range}`, now = Date.now(), cur = COLAB_SER[key];
  if (!force && cur) {
    if (cur.busy) return;
    if (cur.data && now - cur.at < 60000) return;
    if (cur.err && now - cur.at < 15000) return;
  }
  const request = {data: cur?.data || null, busy: true, err: null, at: now};
  COLAB_SER[key] = request;
  const url = `${colabPoolApi(pid, "/series")}?range=${encodeURIComponent(range)}`;
  api(url, {cache: "no-store"}).then(async r => {
    const j = await r.json().catch(() => ({}));
    if (COLAB_SER[key] !== request) return;
    if (!r.ok) {
      if (r.status === 403) request.data = null;
      throw new Error(j.error || `HTTP ${r.status}`);
    }
    COLAB_SER[key] = {data: j, busy: false, err: null, at: Date.now()};
    if (route().kind === "colab") render(false);
  }).catch(e => {
    if (COLAB_SER[key] !== request) return;
    COLAB_SER[key] = {data: request.data, busy: false, err: colabFriendlyErr(e?.message || e, "读取历史趋势失败"), at: Date.now()};
    if (route().kind === "colab") render(false);
  });
}
/**
 * @param {string} act
 * @param {string} pid
 * @param {string} val
 */
function colabHistAct(act, pid, val) {
  const p = colabPoolsList().find(x => x.pool_id === pid);
  if (!p) return;
  const st = colabHistState(p);
  if (act === "tab") {
    if (!["usage", "cu", "gpu", "vram"].includes(val)) return;
    if (!colabIsShared(p) && val === "usage") return;
    st.tab = val;
  } else if (act === "range") {
    if (!["24h", "7d", "30d"].includes(val)) return;
    st.range = val;
    ensureColabSeries(pid, val);
  } else if (act === "focus") {
    st.focus = !val || st.focus === val ? null : val;
  } else if (act === "retry") {
    ensureColabSeries(pid, st.range, true);
  }
  render(false);
}

const COLAB_HIST_COV_OPTS = {
  steps: {"24h": "每小时汇总", "7d": "每 6 小时汇总", "30d": "按日汇总"},
  showPct: false,
  noDataText: "暂无记录",
};

/**
 * Colab 池趋势图：多人成员占用堆叠/单成员独看（复用 sched.js 唯一 poolHistStackedChart，严守 #1162 SVG 双门禁）。
 * @param {any} p
 * @param {any} ser
 * @param {{tab: string, range: string, focus: string | null}} st
 */
function colabHistUsageSvg(p, ser, st) {
  const tsArr = Array.isArray(ser.ts) ? ser.ts : [];
  const n = tsArr.length;
  const rawMems = Array.isArray(ser.members) ? ser.members : [];
  const curMemSet = new Set((p.members || []).map(x => String(x).toLowerCase()));
  /** @type {Array<{key: string, label: string, vals: number[], tot: number, color: string, fill: string, hatch: boolean}>} */
  const series = [];
  rawMems.forEach((m, idx) => {
    const vals = Array.isArray(m.cu) ? m.cu : [];
    const tot = Number(m.total_cu) || 0;
    const key = String(m.key || m.label || "");
    const inPool = m.in_pool !== undefined ? !!m.in_pool : curMemSet.has(key.toLowerCase());
    if (tot <= 0 && !vals.some(v => v > 0) && !inPool) return;
    const col = poolMemColor(m.label || key, idx);
    series.push({key, label: String(m.label || key), vals, tot, color: col, fill: col, hatch: false});
  });
  const rngLbl = st.range === "30d" ? "近 30 天" : st.range === "7d" ? "近 7 天" : "近 24 小时";
  const hasAnyData = series.some(sr => sr.tot > 0 || sr.vals.some(v => v > 0));
  if (!n || !series.length || !hasAnyData) {
    if (st.focus && !series.some(sr => sr.key === st.focus)) st.focus = null;
    return {
      svg: `<div class="ph-empty sm mut">${rngLbl}暂无成员 CU 消耗记录</div>`,
      foot: `<div class="ph-foot ph-foot-usage sm mut"><span class="ph-stat">${esc(poolHistCovText(ser.covered_buckets, n, st.range, COLAB_HIST_COV_OPTS))}</span></div>`,
    };
  }
  if (st.focus && !series.some(sr => sr.key === st.focus)) st.focus = null;
  return poolHistStackedChart({
    tsArr,
    series,
    focus: st.focus,
    range: st.range,
    tipRange: st.range === "24h" ? "24h" : "7d",
    tickFmt: poolHistTickFmt,
    bucketS: Number(ser.bucket_s || (st.range === "30d" ? 86400 : st.range === "7d" ? 21600 : 3600)),
    endCap: typeof ser.end === "number" && Number.isFinite(ser.end) ? ser.end : null,
    soloMinMax: 0.2,
    stackMinMax: 1,
    grpPrefix: `ch:${p.pool_id}:${st.range}:usage`,
    ariaTitle: p.label,
    yLabelFmt: v => `${Number.isInteger(v) ? v : g1(v)} CU`,
    totUnit: "CU",
    focusAttr: "data-ch-focus",
    idAttr: "data-cpid",
    poolId: p.pool_id,
    withTips: false,
    soloTipFn: (head, focused, v) => `${head}\n${v <= 0.005 ? `${focused.label}：该时段无消耗` : `${focused.label}：${g1(v)} CU`}\n${rngLbl}累计：${g1(focused.tot)} CU`,
    stackTipFn: (head, tot, parts) => {
      if (tot <= 0.005) return `${head}\n该时段无成员消耗记录`;
      return `${head} · 合计 ${g1(tot)} CU\n${parts.map(x => `· ${x.label}：${g1(x.v)} CU`).join("\n")}`;
    },
  });
}

/**
 * Colab 池单维折线图（CU 消耗 / GPU / 显存），复用 sched.js 的 poolHistLinePaths 与 poolHistChartHtml。
 * @param {any} p
 * @param {any} ser
 * @param {{tab: string, range: string, focus: string | null}} st
 */
function colabHistLineSvg(p, ser, st) {
  const PW = 500, PH = 160;
  const tsArr = Array.isArray(ser.ts) ? ser.ts : [];
  const n = tsArr.length;
  const rngLbl = st.range === "30d" ? "近 30 天" : st.range === "7d" ? "近 7 天" : "近 24 小时";
  if (!n) return {svg: `<div class="ph-empty sm mut">暂无历史记录</div>`, foot: `<div class="ph-foot sm mut"><span class="ph-stat">暂无历史记录</span></div>`};
  const m = ser.metrics || {}, sum = ser.summary || {}, tab = st.tab;
  const rawVals = tab === "cu" ? (m.cu || []) : tab === "gpu" ? (m.gpu || []) : (m.vram_pct || []);
  const validVals = rawVals.filter(v => typeof v === "number" && Number.isFinite(v));
  if (!validVals.length) {
    return {
      svg: `<div class="ph-empty sm mut">${rngLbl}暂无该维度记录</div>`,
      foot: `<div class="ph-foot sm mut"><span class="ph-stat">${esc(poolHistCovText(ser.covered_buckets, n, st.range, COLAB_HIST_COV_OPTS))}</span></div>`,
    };
  }
  const isPct = tab !== "cu", isBar = tab === "cu";
  const rawMax = Math.max(...validVals);
  const yMax = isPct ? (rawMax > 100 ? poolHistNiceMax(rawMax, 100) : 100) : poolHistNiceMax(rawMax, 0.5);
  const stroke = tab === "cu" ? "var(--accent)" : tab === "gpu" ? "var(--ok)" : "#7C4DFF";
  const X = i => +(isBar ? PW * (i + 0.5) / n : (n > 1 ? PW * i / (n - 1) : PW / 2)).toFixed(1);
  const Y = v => +(PH * (1 - Math.max(0, Math.min(yMax, v)) / yMax)).toFixed(1);
  const xPct = i => +(isBar ? 100 * (i + 0.5) / n : (n > 1 ? 100 * i / (n - 1) : 50)).toFixed(2);
  const yPct = v => +(100 * (1 - Math.max(0, Math.min(yMax, v)) / yMax)).toFixed(2);
  const {linePaths, areaPaths, soloDots} = isBar
    ? {linePaths: [], areaPaths: [], soloDots: []}
    : poolHistLinePaths(rawVals, n, X, Y, xPct, yPct, PH, stroke);
  const barW = Math.max(1.6, Math.min(68 / Math.max(1, n), 12)).toFixed(2);
  const barsHtml = isBar ? rawVals.map((v, i) => {
    if (typeof v !== "number" || !Number.isFinite(v) || v <= 0) return "";
    const hPct = Math.max(0, Math.min(100, 100 * v / yMax)).toFixed(2);
    return `<i class="ph-bar" style="left:${xPct(i)}%;width:${barW}%;height:${hPct}%;background:${stroke}" aria-hidden="true"></i>`;
  }).join("") : "";
  const yTicks = isPct && yMax === 100 ? [100, 50, 0] : [yMax, +(yMax / 2).toFixed(1), 0];
  const yLabels = yTicks.map(v => isPct ? `${v}%` : `${Number.isInteger(v) ? v : g1(v)} CU`);
  const gridHtml = yTicks.map(v => `<line x1="0" x2="${PW}" y1="${Y(v)}" y2="${Y(v)}" stroke="var(--line)" stroke-dasharray="${v === 0 ? "" : "3 3"}" stroke-width="1" vector-effect="non-scaling-stroke"/>`).join("");
  const xTickIdxs = n <= 1 ? [0] : [0, Math.round((n - 1) * 0.25), Math.round((n - 1) * 0.5), Math.round((n - 1) * 0.75), n - 1];
  const xLabels = [...new Set(xTickIdxs)].map(ix => poolHistTickFmt(tsArr[ix], st.range));
  const grp = `ch:${p.pool_id}:${st.range}:${tab}`;
  const bucketS = Number(ser.bucket_s || (st.range === "30d" ? 86400 : st.range === "7d" ? 21600 : 3600));
  const endCap = typeof ser.end === "number" && Number.isFinite(ser.end) ? ser.end : null;
  PHKG[grp] = {
    n, bar: isBar, xOf: i => X(i), xPct: i => xPct(i),
    yPct: i => { const v = rawVals[i]; return typeof v === "number" && Number.isFinite(v) ? yPct(v) : null; },
    at: i => {
      if (i < 0 || i >= n) return "";
      const head = poolHistRangeTip(tsArr[i], bucketS, st.range === "24h" ? "24h" : "7d", endCap);
      const v = rawVals[i];
      if (v == null) return `${head}\n该时段无记录`;
      if (tab === "cu") return `${head}\nCU 消耗：${g1(v)} CU`;
      if (tab === "gpu") return `${head}\nGPU 利用率：${g1(v)}%`;
      return `${head}\n显存占用：${g1(v)}%`;
    },
  };
  let footL = "";
  if (tab === "cu" && sum.cu) {
    footL = `累计 <b class="num">${g1(sum.cu.total)}</b> CU${sum.cu.peak != null ? ` · 峰值 <b class="num">${g1(sum.cu.peak)}</b> CU` : ""}`;
  } else if (tab === "gpu" && sum.gpu?.avg != null) {
    footL = `均值 <b class="num">${g1(sum.gpu.avg)}%</b> · 峰值 <b class="num">${g1(sum.gpu.peak)}%</b>`;
  } else if (tab === "vram" && sum.vram?.avg_pct != null) {
    footL = `均值 <b class="num">${g1(sum.vram.avg_pct)}%</b> · 峰值 <b class="num">${g1(sum.vram.peak_pct)}%</b>`;
  }
  const foot = `<div class="ph-foot sm mut"><span class="ph-stat">${footL || "暂无汇总"}</span><span class="sp"></span><span class="ph-cov num">${esc(poolHistCovText(ser.covered_buckets, n, st.range, COLAB_HIST_COV_OPTS))}</span></div>`;
  const svgHtml = `<svg class="ph-svg" viewBox="0 0 ${PW} ${PH}" preserveAspectRatio="none" data-phg="${esc(grp)}" role="img" aria-label="${esc(p.label)} 历史趋势">
    ${gridHtml}
    ${areaPaths.map(d => `<path d="${d}" fill="${stroke}" fill-opacity="0.16" stroke="none"/>`).join("")}
    ${linePaths.map(d => `<path d="${d}" fill="none" stroke="${stroke}" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>`).join("")}
    <line class="ph-xh" x1="0" x2="0" y1="0" y2="${PH}" stroke="var(--muted)" stroke-width="1" stroke-dasharray="2 2" vector-effect="non-scaling-stroke" visibility="hidden"/>
  </svg>`;
  const overlayHtml = `${barsHtml}${soloDots.join("")}<i class="ph-dot" style="--dot-c:${stroke}" hidden aria-hidden="true"></i>`;
  return {svg: poolHistChartHtml(yLabels, xLabels, svgHtml, overlayHtml), foot};
}

/**
 * 54:46 右栏趋势面板（切 Tab 零高度跳动：不放图表上方长文字占位副栏，口径收进顶栏 ? 微提示）。
 * @param {any} p
 */
function colabHistPanel(p) {
  const shared = colabIsShared(p);
  const st = colabHistState(p);
  ensureColabSeries(p.pool_id, st.range);
  const {data: ser, busy, err} = colabSeriesData(p.pool_id, st.range);
  const tabs = shared
    ? [["usage", "成员占用"], ["cu", "CU 消耗"], ["gpu", "GPU"], ["vram", "显存"]]
    : [["cu", "CU 消耗"], ["gpu", "GPU"], ["vram", "显存"]];
  const tabBtns = tabs.map(([k, lbl]) =>
    `<button type="button" class="ph-tab${st.tab === k ? " on" : ""}" role="tab" aria-selected="${st.tab === k}" data-ch-tab="${k}" data-cpid="${esc(p.pool_id)}">${lbl}</button>`
  ).join("");
  const rngBtns = [["24h", "24h"], ["7d", "7天"], ["30d", "30天"]].map(([k, lbl]) =>
    `<button type="button" class="ph-rng${st.range === k ? " on" : ""}" aria-pressed="${st.range === k}" data-ch-range="${k}" data-cpid="${esc(p.pool_id)}">${lbl}</button>`
  ).join("");
  let bodyHtml = "", footHtml = "", errNote = "";
  if (ser) {
    const out = st.tab === "usage" ? colabHistUsageSvg(p, ser, st) : colabHistLineSvg(p, ser, st);
    bodyHtml = `<div class="ph-svg-wrap${busy ? " is-busy" : ""}">${out.svg}</div>`;
    footHtml = out.foot;
    if (err) {
      errNote = `<div class="ph-err sm"><span>刷新失败（${esc(err)}），当前显示旧数据</span><button type="button" class="btn mini-btn" data-ch-retry="1" data-cpid="${esc(p.pool_id)}">重试</button></div>`;
    }
  } else {
    const emptyMsg = busy ? "历史趋势加载中…"
      : err ? `历史趋势加载失败（${esc(err)}）<button type="button" class="btn mini-btn" style="margin-left:6px" data-ch-retry="1" data-cpid="${esc(p.pool_id)}">重试</button>`
      : (LIVE ? "正在准备历史趋势…" : "离线预览未包含该时间窗数据");
    bodyHtml = `<div class="ph-svg-wrap"><div class="ph-empty sm mut">${emptyMsg}</div></div>`;
    footHtml = `<div class="ph-foot sm mut"><span class="ph-stat">${busy ? "正在加载…" : ""}</span></div>`;
  }
  return `<div class="pool-hist-panel colab-hist-panel" data-ch-pool="${esc(p.pool_id)}">
    <div class="ph-hd">
      <div class="ph-tabs" role="tablist" aria-label="Colab 历史趋势维度">${tabBtns}</div>
      <span class="sp"></span>
      ${helpTip("colab_usage")}
      <div class="ph-rngs" role="group" aria-label="历史时间范围">${rngBtns}</div>
    </div>
    ${errNote}${bodyHtml}${footHtml}
  </div>`;
}

/**
 * 合并属于该 Colab 池的在线实例（同时覆盖 D.hosts 快照与尚未出现在 D.hosts 里的受管 warm_cards）。
 * @param {any} p
 * @param {Map<string, any>} hostsById
 */
function colabPoolLiveEntries(p, hostsById) {
  /** @type {Array<{host: any, wc: any, id: string}>} */
  const out = [];
  const seenHids = new Set();
  const seenSessions = new Set();
  const warmByHost = new Map();
  for (const wc of p.warm_cards || []) {
    if (wc?.host_id) warmByHost.set(wc.host_id, wc);
  }
  const warmMatchesHost = (wc, h) => {
    if (!wc || !h) return false;
    if (wc.instance_id && h.instance_id && String(wc.instance_id) !== String(h.instance_id)) return false;
    return true;
  };
  for (const h of /** @type {any[]} */ (D.hosts || [])) {
    if (!isEphemeralHost(h)) continue;
    const boundPool = h.colab_pool || h.personal_pool || "";
    const wcCand = warmByHost.get(h.id) || null;
    const wc = warmMatchesHost(wcCand, h) ? wcCand : null;
    const matchPool = boundPool === p.pool_id || !!wc || (!!p._legacy_fallback && !boundPool && (h.kind === "colab" || !h.kind));
    if (!matchPool || seenHids.has(h.id)) continue;
    seenHids.add(h.id);
    if (wc?.session_name) seenSessions.add(wc.session_name);
    out.push({host: h, wc, id: h.id});
  }
  for (const wc of p.warm_cards || []) {
    const hid = wc?.host_id || "";
    const sname = wc?.session_name || "";
    if (hid && seenHids.has(hid)) continue;
    if (sname && seenSessions.has(sname)) continue;
    const hCand = hid ? (hostsById.get(hid) || null) : null;
    const h = warmMatchesHost(wc, hCand) ? hCand : null;
    if (hid) seenHids.add(hid);
    if (sname) seenSessions.add(sname);
    out.push({host: h, wc, id: hid || sname || "colab-card"});
  }
  // 受邀成员看不到池主私有项目的 D.hosts 时，展示池级脱敏手工在线实例摘要（不扩大跨项目权限）
  for (const mo of p.manual_online || []) {
    const hid = String(mo?.host_id || "").trim();
    if (!hid || seenHids.has(hid)) continue;
    seenHids.add(hid);
    out.push({
      host: {
        id: hid,
        label: mo.label || hid,
        ephemeral: true,
        kind: "colab",
        personal_pool: p.pool_id,
        accel: mo.accel,
        spec: mo.spec,
        cu_rate: mo.cu_rate,
        instance_id: mo.instance_id,
        started_at: mo.started_at,
        worker_up: true,
        status: null,
      },
      wc: null,
      id: hid,
    });
  }
  return out;
}

/**
 * 提取主机实时内存（limit 优先）与 CPU（cpu_used + cpu_quota/nproc 优先，兼容 cpu.used/cpu.total）。
 * @param {any} h
 */
function colabHostMetrics(h) {
  const info = h?.status?.info || null;
  const mem = info?.mem || null;
  const mTot = mem ? Number(mem.limit ?? mem.total ?? 0) : 0;
  const mUsed = mem ? Number(mem.used ?? 0) : 0;
  const cpuObj = info?.cpu || null;
  const cUsed = info?.cpu_used != null ? Number(info.cpu_used) : (cpuObj?.used != null ? Number(cpuObj.used) : null);
  const cTot = Number(info?.cpu_quota ?? info?.nproc ?? cpuObj?.total ?? 0);
  const gpus = Array.isArray(info?.gpus) ? info.gpus : [];
  return {mUsed, mTot, cUsed, cTot, gpus};
}

/**
 * 54:46 左栏上方 .pm-sec（单人池精简态势；多人池每人一行 CU 占比条与占卡/排队，不限人数）。
 * @param {any} p
 * @param {Array<{host: any, wc: any, id: string}>} liveEntries
 */
function colabMemberSec(p, liveEntries) {
  const shared = colabIsShared(p);
  const stats = Array.isArray(p.member_stats) && p.member_stats.length
    ? p.member_stats
    : (p.members || [p.owner]).map(u => ({user: u, role: u === p.owner ? "owner" : "member", cu_total: 0, running: 0, queued: 0}));
  if (!shared) {
    const runN = liveEntries.filter(x => (x.host && jobsOf(x.host).length > 0) || ["busy", "running", "start_pending"].includes(x.wc?.state || "")).length || p.job_counts?.running || 0;
    const qN = p.waiting_total ?? p.job_counts?.queued ?? 0;
    const cuTot = Number(p.cu_summary?.total_cu || 0);
    const sm = colabSupplyMeta(p);
    const provCls = sm.level === "ok" ? "b-ok" : (sm.level === "bad" ? "b-bad" : (sm.level === "warn" ? "b-warn" : "b-mute"));
    const effCap = colabEffectiveCap(p);
    return `<div class="pm-sec colab-solo-sec">
      <div class="pm-hd"><span class="sub" style="margin:0">单人池态势</span><span class="sp"></span><span class="badge ${provCls}">${esc(sm.label)}</span></div>
      <div class="colab-solo-grid sm">
        <div class="colab-solo-cell"><span class="mut">占用卡数</span><b class="num">${liveEntries.length} / ${effCap} 张</b></div>
        <div class="colab-solo-cell"><span class="mut">运行 / 排队</span><b class="num">${runN} / ${qN}</b></div>
        <div class="colab-solo-cell"><span class="mut">累计拆分 CU</span><b class="num">${g1(cuTot)}</b></div>
      </div>
    </div>`;
  }
  const totCu = stats.reduce((a, x) => a + (Number(x.cu_total) || 0), 0);
  const rows = stats.map((m, idx) => {
    const cu = Number(m.cu_total) || 0;
    const cu7d = colabMemberLookup(p.member_cu_7d, m.user, 0);
    const mw = colabMemberLookup(p.member_weights, m.user, 1);
    const hasCustomW = Math.abs(mw - 1) >= 1e-6;
    const sharePct = totCu > 0 ? Math.round(100 * cu / totCu) : 0;
    const col = poolMemColor(m.user, idx);
    const roleTag = m.role === "owner" ? `<span class="badge b-mute tag-sm">池主</span>` : "";
    const wTag = hasCustomW
      ? `<span class="badge b-ok tag-sm num" ${tip(`调度权重 ×${colabWeightText(mw)} · 近 7 天池任务 ${g1(cu7d)} CU（争用时按近 7 天 CU ÷ 权重排位）`)}>×${colabWeightText(mw)}</span>`
      : "";
    const bar = segBar([{w: totCu > 0 ? Math.max(cu > 0 ? 3 : 0, 100 * cu / totCu) : 0, bg: col}], {cls: "bar xs pm-bar"});
    const actTxt = [m.running ? `占 ${m.running} 卡` : "", m.queued ? `排 ${m.queued}` : ""].filter(Boolean).join(" · ") || "空闲";
    const rowTip = `${m.user}：累计拆分 ${g1(cu)} CU · 近 7 天池任务 ${g1(cu7d)} CU · 权重 ×${colabWeightText(mw)}`;
    return `<div class="pm-row" ${tip(rowTip)}>
      <div class="pm-who"><i class="dot" style="background:${col}"></i><span class="pm-nm">${esc(m.user)}</span>${roleTag}${wTag}</div>
      <div class="pm-bar-wrap">${bar}</div>
      <div class="pm-stat sm num"><b class="nw">${g1(cu)} CU${totCu > 0 ? ` (${sharePct}%)` : ""}</b><span class="mut nw">${esc(actTxt)}</span></div>
    </div>`;
  }).join("");
  return `<div class="pm-sec">
    <div class="pm-hd"><span class="sub" style="margin:0">成员用量（${stats.length} 人共享）</span><span class="sp"></span><span class="sm mut num">合计 ${g1(totCu)} CU</span></div>
    <div class="pm-list">${rows}</div>
  </div>`;
}

/**
 * 54:46 左栏下方紧凑实时资源水位（对齐算力池模板：显存 / CPU / 内存等宽进度条 + 卡底独立 CU 摘要行，不画无意义假进度条）。
 * @param {any} p
 * @param {Array<{host: any, wc: any, id: string}>} liveEntries
 * @param {number} now
 */
function colabCompactResBars(p, liveEntries, now) {
  let vUsed = 0, vTot = 0, mUsed = 0, mTot = 0, cUsed = 0, cTot = 0, hasCpuUsed = false, hasGpuInst = false;
  /** @type {number[]} */
  const uVals = [];
  for (const item of liveEntries) {
    const hm = colabHostMetrics(item.host);
    if (hm.gpus.length > 0 || (item.wc?.accel && String(item.wc.accel).toUpperCase() !== "CPU")) hasGpuInst = true;
    for (const g of hm.gpus) {
      vUsed += Number(g.used || 0);
      vTot += Number(g.total || 0);
      if (typeof g.util === "number" && Number.isFinite(g.util)) uVals.push(Math.max(0, Math.min(100, g.util)));
    }
    if (hm.cTot > 0) {
      cTot += hm.cTot;
      if (hm.cUsed != null && Number.isFinite(hm.cUsed)) {
        hasCpuUsed = true;
        cUsed += Math.max(0, hm.cUsed);
      }
    }
    if (hm.mTot > 0) {
      mUsed += hm.mUsed;
      mTot += hm.mTot;
    }
  }
  const hasInst = liveEntries.length > 0;
  const tone = v => v == null ? "" : v >= 95 ? " bad" : v >= 85 ? " warn" : "";
  const vPct = vTot > 0 ? Math.min(100, Math.round(100 * vUsed / vTot)) : 0;
  const cPct = cTot > 0 && hasCpuUsed ? Math.min(100, Math.round(100 * cUsed / cTot)) : null;
  const mPct = mTot > 0 ? Math.min(100, Math.round(100 * mUsed / mTot)) : 0;
  const uAvg = uVals.length ? Math.round(uVals.reduce((a, b) => a + b, 0) / uVals.length) : null;
  const utilChip = uAvg != null ? `<span class="pres-chip${tone(uAvg)}">算力 <b class="num">${uAvg}%</b></span>` : "";
  const bal = typeof p.balance === "number" && Number.isFinite(p.balance) ? p.balance : null;
  const stale = colabSyncStale(
    {updated: p.updated, sync_stale: p.sync_stale, rate: p.rate, active: p.active},
    {managed: !p._legacy_fallback, isOwner: !!p.is_owner, providerOnline: !!p.provider_online},
  );
  const rate = !stale && typeof p.rate === "number" && Number.isFinite(p.rate) && p.rate > 0 ? p.rate : null;
  const nextLot = p.next_lot || (Array.isArray(p.lots) ? p.lots[0] : null) || null;
  const exp = colabExpireFor({expire_at: p.expire_at, effective_expire_at: p.effective_expire_at, lots: p.lots, next_lot: p.next_lot, pre_open: p.pre_open}, now);
  const cuLow = bal != null && (bal < 10 || (rate && bal / rate < 24));
  const cuExpTxt = nextLot?.exp_date ? `${nextLot.exp_date} 到期` : (exp ? exp.text : "");
  const cuShort = bal != null
    ? `${g1(bal)} CU${rate ? ` · ${g1(rate)}/h` : ""}${stale ? " · 已过时" : (cuExpTxt ? ` · ${cuExpTxt}` : "")}`
    : "未同步";
  const unsyncedCuTip = !p.is_owner
    ? "尚未同步 CU 余额（等待池主供给端同步）"
    : p._legacy_fallback
      ? "尚未同步 CU 余额（运行 labmon colab sync）"
      : (p.provider_online ? "尚未同步 CU 余额（可点击「立即同步」）" : "尚未同步 CU 余额（接通本机供给端后自动刷新）");
  const unsyncedCuHtml = !p.is_owner
    ? "未同步（等待池主供给端同步）"
    : p._legacy_fallback
      ? "未同步（运行 <code>labmon colab sync</code>）"
      : (p.provider_online ? "未同步（可点击「立即同步」）" : "未同步（接通本机供给端后自动刷新）");
  const cuTipParts = [
    bal != null ? `当前余额：${g1(bal)} CU` : unsyncedCuTip,
    rate ? `消耗速率：${g1(rate)} CU/h` : "",
    stale ? stale.tip : "",
    exp ? exp.text : "",
  ].filter(Boolean);
  /** @type {Array<{label: string, barHtml?: string, valCls?: string, valHtml?: string, msgHtml?: string}>} */
  const rows = [];
  if (hasInst && vTot > 0) {
    rows.push({label: "显存", barHtml: segBar([{w: vPct, bg: "#7C4DFF"}], {cls: "bar pres-bar"}), valCls: `num${tone(vPct)}`, valHtml: `${mb2g(vUsed)}/${mb2g(vTot)}G<b>${vPct}%</b>`});
  } else {
    rows.push({label: "显存", msgHtml: `<span class="sm mut">${!hasInst ? "当前无在线实例（未占用池内名额）" : (hasGpuInst ? "等待实例上报显存" : "在线实例为纯 CPU（无 GPU）")}</span>`});
  }
  if (hasInst && cTot > 0) {
    rows.push(hasCpuUsed
      ? {label: "CPU", barHtml: segBar([{w: cPct ?? 0, bg: "var(--ok)"}], {cls: "bar pres-bar"}), valCls: `num${tone(cPct)}`, valHtml: `${g1(cUsed)}/${g1(cTot)}核<b>${cPct}%</b>`}
      : {label: "CPU", barHtml: `<div class="bar pres-bar empty-bar"></div>`, valCls: "sm mut num", valHtml: `共 ${g1(cTot)} 核`});
  } else {
    rows.push({label: "CPU", msgHtml: `<span class="sm mut">${hasInst ? "等待实例上报 CPU" : "0 实例 · 暂无 CPU 占用"}</span>`});
  }
  if (hasInst && mTot > 0) {
    rows.push({label: "内存", barHtml: segBar([{w: mPct, bg: "var(--warn)"}], {cls: "bar pres-bar"}), valCls: `num${tone(mPct)}`, valHtml: `${g1(mUsed)}/${g1(mTot)}G<b>${mPct}%</b>`});
  } else {
    rows.push({label: "内存", msgHtml: `<span class="sm mut">${hasInst ? "等待实例上报内存" : "0 实例 · 无池内运行任务"}</span>`});
  }
  const cuStrip = `<div class="colab-cu-strip${cuLow ? " is-low" : ""}" ${cuTipParts.length ? tip(cuTipParts.join("\n")) : ""}><span class="pres-lbl">CU</span><span class="colab-cu-val sm num${cuLow ? " bad" : bal == null ? " mut" : ""}">${bal != null ? esc(cuShort) : unsyncedCuHtml}${helpTip("colab_cu")}</span></div>`;
  const syncing = !!COLAB_SYNCING[p.pool_id];
  const needSyncBtn = !!(p.is_owner && p.provider_online && (stale || bal == null || syncing));
  const canSync = !!(needSyncBtn && LIVE && ME?.write !== false && !syncing);
  const syncBtn = needSyncBtn
    ? `<button type="button" class="btn mini-btn colab-sync-btn" data-cp-act="sync-provider" data-cpid="${esc(p.pool_id)}"${canSync ? "" : " disabled"} ${tip("立即刷新 CU 余额与在线实例列表")}>${syncing ? "同步中…" : "立即同步"}</button>`
    : "";
  const rightHtml = `${utilChip}${p.updated ? `<span class="sm mut">同步于 ${esc(tsNear(p.updated))}</span>` : ""}${syncBtn}`;
  return resWaterBox({rightHtml, rows, footerHtml: cuStrip});
}

/** 同卡各任务的日志与停单都按尝试编号定位，整机释卡只给单任务。
 * @param {any} p
 * @param {string} hid
 * @param {any} task
 */
function colabRackActions(p, hid, task) {
  const {qProj, qJobs, qJob, qAid, isManaged, wcActive, curJ, h, shared} = task;
  const hasTaskId = !!(qProj && qJobs && qJob);
  const canPoolKill = isManaged && wcActive && hasTaskId && !!qAid;
  const ltBtn = hasTaskId && canReadPoolJobLog({project: qProj})
    ? logTailBtn({project: qProj, host: isManaged ? p.pool_id : logTailHostForJob(curJ, h), root: curJ?.root || "", jobs: qJobs, job: qJob, attempt_id: qAid, artifact_dir: curJ?.artifact_dir || ""}, {withLabel: true})
    : "";
  const canCtl = canControlPoolJob({project: qProj || h?.project || ""});
  const taskBtn = (act, label, impact, cls) => colabConfirmBtn(
    colabJobKey(act, p.pool_id, qProj, qJobs, qJob, qAid),
    `data-cp-act="${act}" data-cpid="${esc(p.pool_id)}" data-hid="${esc(hid)}" data-managed="1" data-proj="${esc(qProj)}" data-jobs="${esc(qJobs)}" data-job="${esc(qJob)}" data-aid="${esc(qAid)}"`,
    label, `${qProj} / ${qJob} · ${impact}`, cls);
  const stopKeepBtn = canCtl && canPoolKill
    ? taskBtn("kill-keep", "停单保卡", "仅停止当前任务，保留实例供后续任务复用。", "btn mini-btn") : "";
  let relBtn = "";
  if (!shared && canPoolKill && canCtl) {
    relBtn = taskBtn("release", "释卡", "停止当前任务并释放 Colab 实例。", "btn mini-btn dz");
  }
  return {ltBtn, stopKeepBtn, relBtn, canPoolKill};
}

/** @param {any} p @param {string} hid @param {ColabSlot[]} slots */
function colabRackSlots(p, hid, slots) {
  return `<div class="colab-slots">${slots.map(s => {
    const visible = s.project && s.job_name && s.attempt_id;
    const title = visible ? `${s.project}/${s.job_name}` : "其他成员任务";
    const mem = s.used_vram_gb != null ? `显存 ${g1(s.used_vram_gb)} GiB` : `预留 ${g1(s.vram_gb)} GiB`;
    const state = s.state === "start_pending" ? "启动中" : s.state === "running" ? "运行中" : "收尾中";
    const prog = visible && s.progress ? ` · ${s.progress[0]}/${s.progress[1]}` : "";
    const actions = visible && colabRackActions(p, hid, {
      isManaged: true, shared: true, wcActive: s.state === "running",
      qProj: s.project, qJobs: s.jobs_name, qJob: s.job_name, qAid: s.attempt_id,
    });
    return `<div class="colab-slot"><div class="colab-slot-info">
        <b title="${esc(title)}">${esc(title)}</b>
        <span class="sm mut num">${esc(state + prog)} · ${esc(mem)}</span>
        ${visible ? colabDeadlineHtml(s) : ""}
      </div>${actions ? `<span class="prc-acts">${actions.ltBtn}${actions.stopKeepBtn}</span>` : ""}</div>`;
  }).join("")}</div>`;
}

/**
 * 筛选属于该 Colab 池的近期已结束临时实例（复用 D.ephemeral_ended，后端已按项目与池成员权限投影）。
 * @param {any} p
 * @returns {any[]}
 */
function colabPoolEndedEntries(p) {
  const pid = String(p?.pool_id || "");
  if (!pid) return [];
  /** @type {any[]} */
  const out = [];
  const seen = new Set();
  for (const e of /** @type {any[]} */ (D.ephemeral_ended || [])) {
    if (!e || typeof e !== "object" || !e.id) continue;
    const boundPool = e.colab_pool || e.personal_pool || "";
    const matchPool = boundPool === pid || (!!p._legacy_fallback && !boundPool && (e.kind === "colab" || !e.kind));
    if (!matchPool) continue;
    const key = `${e.id}:${e.instance_id || ""}`;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(e);
  }
  out.sort((a, b) => Number(b.down_at || b.started_at || 0) - Number(a.down_at || a.started_at || 0));
  return out;
}

/**
 * 估算已结束临时实例的耗用 CU（有起止时刻按单价乘时长估算，否则回落参考单价）。
 * @param {any} e
 * @returns {{text: string, tip: string} | null}
 */
function colabEndedCuMeta(e) {
  const rate = typeof e?.cu_rate === "number" && Number.isFinite(e.cu_rate) && e.cu_rate > 0 ? e.cu_rate : null;
  if (rate == null) return null;
  const s = Number(e.started_at || 0), d = Number(e.down_at || 0);
  if (s > 0 && d > s) {
    const span = d - s;
    const est = rate * span / 3600;
    return {text: `约 ${g1(est)} CU`, tip: `按 ${g1(rate)} CU/h × ${dur(span)} 估算`};
  }
  return {text: `约 ${g1(rate)} CU/h`, tip: "实例上报参考消耗速率"};
}

/**
 * 生成已结束临时实例的紧凑任务摘要 HTML（仅消费后端已按权限裁剪的 done / lost_jobs / project）。
 * @param {any} e
 * @returns {string}
 */
function colabEndedTaskSummary(e) {
  const lost = Array.isArray(e?.lost_jobs) ? e.lost_jobs.filter(j => j && j.id) : [];
  const lostIds = new Set(lost.map(j => String(j.id)));
  const done = (Array.isArray(e?.done) ? e.done : []).filter(r => r && !lostIds.has(String(r.name || "")));
  /** @type {string[]} */
  const parts = [];
  if (e?.project) parts.push(`<span>${esc(e.project)}</span>`);
  if (done.length) {
    const names = done.slice(0, 2).map(r => String(r.name || "任务")).join("、");
    const more = done.length > 2 ? ` 等 ${done.length} 项` : "";
    const failN = done.filter(r => r.rc != null && String(r.rc) !== "0").length;
    parts.push(`<span>完成 ${esc(names)}${more}${failN ? `（${failN} 项失败）` : ""}</span>`);
  }
  if (lost.length) {
    parts.push(`<span class="colab-ended-lost">中断：${esc(lost.map(j => j.id).join("、"))}</span>`);
  }
  if (!done.length && !lost.length && !e?.project) return "";
  return `<div class="colab-ended-tasks sm mut">${parts.join('<span class="mut">·</span>')}</div>`;
}

/**
 * 渲染 Colab 池近期已结束历史实例列表（点击行复用 hostDrawer 的 ephemeral_ended 详情抽屉）。
 * @param {any[]} endedEntries
 * @param {number} now
 * @returns {string}
 */
function colabEndedListHtml(endedEntries, now) {
  if (!endedEntries.length) return `<div class="empty">暂无近期已结束历史实例。</div>`;
  return `<div class="colab-ended-list">${endedEntries.map(e => {
    const spec = ephemeralSpec(e);
    const m = ephEndedMeta(e, now);
    const up = ephemeralUptime(e, now);
    const cuMeta = colabEndedCuMeta(e);
    let timeHtml = up.html;
    if (e.started_at && e.down_at) {
      const endTxt = tsMD(e.started_at) === tsMD(e.down_at) ? tsHM(e.down_at) : tsNear(e.down_at);
      timeHtml = `${esc(tsNear(e.started_at))} → ${esc(endTxt)} · ${up.html}`;
    } else if (e.down_at) {
      timeHtml = `${up.html} · ${esc(tsNear(e.down_at))} ${m.endVerb}`;
    }
    const taskHtml = colabEndedTaskSummary(e);
    const dh = DH.host(e.id);
    return `<div class="colab-ended-row link" tabindex="0" role="button" data-drw="${esc(dh)}" data-colab-ended="${esc(e.id)}" aria-label="${esc(`查看已结束实例 ${spec} 详情`)}">
      <div class="colab-ended-main">
        <div class="colab-ended-hd">
          <span class="colab-ended-spec">${icon("cloud")}<b>${esc(spec)}</b></span>
          <span class="badge ${m.badgeCls} tag-sm" ${tip(m.tip)}>${esc(m.badgeLabel)}</span>
          ${cuMeta ? `<span class="colab-ended-cu sm num" ${tip(cuMeta.tip)}>${esc(cuMeta.text)}</span>` : ""}
        </div>
        <div class="colab-ended-meta sm mut">
          <span class="num" ${tip(up.tip)}>${timeHtml}</span>
          <span>${esc(m.note)}</span>
        </div>
        ${taskHtml}
      </div>
      <span class="colab-ended-go sm mut" aria-hidden="true">详情 ›</span>
    </div>`;
  }).join("")}</div>`;
}

/**
 * Colab 池底部第 2 块：复用 .pool-racks-fold + .pracks 机架卡展示在线实例与可收编手工会话，并支持切换查看本池近期历史实例。
 * @param {any} p
 * @param {Array<{host: any, wc: any, id: string}>} liveEntries
 * @param {number} now
 */
function colabRacksSec(p, liveEntries, now) {
  const cards = [];
  for (const item of liveEntries) {
    const h = item.host, wc = item.wc;
    const isManaged = !!wc;
    const hid = h?.id || wc?.host_id || item.id;
    const label = h?.label || wc?.session_name || hid;
    const reuseN = Number(wc?.reuse_count || h?.reuse_count || 0);
    const js = h ? jobsOf(h) : [];
    const shared = wc?.slots?.length > 1;
    const curJ = wc?.slots?.length
      ? (!shared && wc.attempt_id && js.find(j => j.attempt_id === wc.attempt_id)) || null
      : js[0] || null;
    const hm = colabHostMetrics(h);
    const gpus = hm.gpus;
    const specTxt = [wc?.accel || h?.accel || h?.spec || (gpus[0]?.name ? gpuModelSummary([gpus[0].name]) : "Colab"), (wc?.high_mem || h?.high_mem) ? "高内存" : ""].filter(Boolean).join(" · ");
    const reuseBadge = shared ? `<span class="badge b-acc tag-sm num">${wc.slots.length} 项并行</span>` : reuseN > 1 ? `<span class="badge b-ok tag-sm num">⚡ 连跑 ${reuseN} 单</span>` : "";
    const dStage = p.is_owner && typeof colabDriveStageMeta === "function" ? colabDriveStageMeta(wc?.drive_stage) : null;
    const isDriveExpired = !!(p.is_owner && wc?.drive_stage === "expired");
    const isRescuing = !!(p.is_owner && !isDriveExpired && (wc?.guard_state === "rescuing" || wc?.rescue_until != null || wc?.drive_stage === "rescuing"));
    const phaseBadge = h && typeof ephemeralPhaseBadge === "function" ? ephemeralPhaseBadge(h) : "";
    const stBadge = isDriveExpired
      ? `<span class="badge b-bad tag-sm" ${tip(dStage?.tip || "抢救窗口到期，交付未确认")}>交付未确认</span>`
      : isRescuing
      ? `<span class="badge b-bad tag-sm">结果抢救中</span>`
      : wc?.kill_stage
      ? `<span class="badge b-warn tag-sm">${esc(colabKillStageLabel(wc.kill_stage))}</span>`
      : dStage && ["preparing", "ready", "pushing_ckpt", "finalizing", "pushing_out", "confirmed", "not_started"].includes(dStage.code)
      ? `<span class="badge b-${dStage.tone} tag-sm" data-colab-drive-stage="${esc(dStage.code)}" ${tip(dStage.tip)}>${esc(dStage.label)}</span>`
      : phaseBadge
      ? phaseBadge
      : wc?.state === "launching"
      ? `<span class="badge b-warn tag-sm">启动中</span>`
      : wc?.state === "start_pending"
      ? `<span class="badge b-warn tag-sm">接单中</span>`
      : wc?.state === "reconcile_hold"
      ? `<span class="badge b-warn tag-sm">核对中</span>`
      : wc?.state === "draining_release"
      ? `<span class="badge b-warn tag-sm">等待收尾</span>`
      : wc?.state === "releasing"
      ? `<span class="badge b-warn tag-sm">释放待确认</span>`
      : wc?.state === "warm_idle"
      ? `<span class="badge b-ok tag-sm">热卡待命</span>`
      : curJ || wc?.state === "busy" ? `<span class="badge b-acc tag-sm">运行中</span>`
      : `<span class="badge b-mute tag-sm">在线</span>`;

    const wcIdle = isManaged && (wc?.state === "warm_idle" || wc?.state === "resetting");
    const wcActive = isManaged && ["busy", "running", "stopping"].includes(wc?.state || "");
    const qProj = wcIdle ? "" : (wc?.project || wc?.current_project || curJ?.project || (!isManaged ? h?.project : "") || "");
    const qJobs = wcIdle ? "" : (wc?.jobs_name || wc?.current_jobs || curJ?.queue || "");
    const qJob = wcIdle ? "" : (wc?.job_name || wc?.current_job || curJ?.name || "");
    const qUser = wcIdle ? "" : (wc?.submitted_by || wc?.current_user || "");
    const qAid = wcIdle ? "" : (wc?.attempt_id || curJ?.attempt_id || "");
    const activeJobLabel = shared ? "同卡拼跑" : wcIdle ? "" : (qProj && qJob ? `${qProj}/${qJob}` : (!isManaged && curJ ? `${curJ.project || ""}/${curJ.name || "任务"}` : ""));
    const slotHtml = gpus.length
      ? `<div class="pslots c2">${gpus.map((g, i) => {
          const uPct = g.util != null ? Math.max(0, Math.min(100, Number(g.util))) : 0;
          const vPct = g.total > 0 ? Math.max(0, Math.min(100, 100 * Number(g.used || 0) / Number(g.total))) : 0;
          const lbl = activeJobLabel || (wcIdle ? "热卡待命" : "空闲");
          const isBusy = !!activeJobLabel;
          const bg = isBusy ? color(qProj || curJ?.project) : "var(--ok)";
          return `<div class="pslot ${isBusy ? "run" : "free"}"${isBusy ? ` style="--sc:${bg}"` : ""}>
            <div class="ps-top"><span class="ps-id num">#${i}</span><span class="ps-nm">${esc(lbl)}</span></div>
            <div class="ps-bars">
              <div class="ps-brow"><span class="ps-blbl">算</span>${segBar([{w: uPct, bg}], {cls: "bar ps-bar ps-bar-u"})}<span class="ps-bval num">${g.util != null ? `${Math.round(uPct)}%` : "—"}</span></div>
              <div class="ps-brow"><span class="ps-blbl">存</span>${segBar([{w: vPct, bg, op: 0.52}], {cls: "bar ps-bar"})}<span class="ps-bval num">${g.total ? `${Math.round((g.used || 0) / 1024)}/${Math.round(g.total / 1024)}G` : "—"}</span></div>
            </div>
          </div>`;
        }).join("")}</div>`
      : `<div class="prc-empty sm mut">${activeJobLabel ? `运行中：${esc(activeJobLabel)}` : (wc?.accel && String(wc.accel).toUpperCase() !== "CPU" ? `${esc(wc.accel)} 热卡 · ${wc.state === "warm_idle" ? "待命" : "等待主机上报"}` : "纯 CPU 实例 · 在线")}</div>`;
    const resRows = [];
    if (hm.cTot > 0) {
      const cPct = hm.cUsed != null ? Math.min(100, 100 * hm.cUsed / hm.cTot) : 0;
      resRows.push(`<div class="prc-cpu-row"><span class="prc-cpu-lbl">CPU</span>${segBar([{w: cPct, bg: "var(--ok)"}], {cls: "bar prc-cpu-bar"})}<span class="prc-cpu-val num">${hm.cUsed != null ? g1(hm.cUsed) : "—"}/${g1(hm.cTot)} 核</span></div>`);
    }
    if (hm.mTot > 0) {
      const mPct = Math.min(100, 100 * hm.mUsed / hm.mTot);
      resRows.push(`<div class="prc-cpu-row"><span class="prc-cpu-lbl">内存</span>${segBar([{w: mPct, bg: "var(--warn)"}], {cls: "bar prc-cpu-bar"})}<span class="prc-cpu-val num">${g1(hm.mUsed)}/${g1(hm.mTot)} G</span></div>`);
    }
    const {ltBtn, stopKeepBtn, canPoolKill, relBtn: taskRelease} = colabRackActions(p, hid,
      {qProj, qJobs, qJob, qAid, isManaged, wcActive, curJ, h, shared});
    let relBtn = taskRelease;
    if (isManaged && wc?.state === "warm_idle" && LIVE && p.is_owner && ME?.write !== false) {
      const wSpec = colabWarmReleaseSpec(p, wc, hid, label);
      if (wSpec) {
        relBtn = popMenu(
          "colab-warm-more",
          `${p.pool_id}:${wSpec.keyId}`,
          {label: "更多", cls: "mini-btn", ariaLabel: `空闲热卡 ${label} 更多操作`},
          [wSpec.menuItem],
          {subPops: [wSpec.subPop]},
        );
      }
    } else if (isManaged && isDriveExpired && LIVE && p.is_owner) {
      relBtn = `<button type="button" class="btn mini-btn dz" disabled ${tip("抢救窗口到期，交付未确认，请先核对结果或等后端止损")}>交付未确认</button>`;
    } else if (isManaged && isRescuing && LIVE && p.is_owner) {
      relBtn = `<button type="button" class="btn mini-btn dz" disabled ${tip("结果尚未确认同步，抢救期间已暂停复用与强制释卡")}>抢救保护中</button>`;
    } else if (isManaged && wc?.state === "draining_release" && LIVE && p.is_owner) {
      relBtn = `<button type="button" class="btn mini-btn" disabled ${tip("正在等待任务收尾与同步完成，完成后自动释放")}>等待收尾</button>`;
    } else if (isManaged && !canPoolKill && wc?.state !== "warm_idle" && LIVE && p.is_owner) {
      relBtn = `<button type="button" class="btn mini-btn dz" disabled ${tip("尚未确认池内运行任务身份，暂不可直接释卡")}>释卡</button>`;
    } else if (!isManaged && h && !h.colab_pool && D.hosts?.includes(h)) {
      relBtn = ephStopPop(h, "colab", "释卡");
    }
    // 运行中热卡：直接展示估算单价 CU/h 与 max_cu / timeout_min 保护余量；空闲热卡展示参考单价与空闲自动释卡余量；池主附加实例离线兜底与抢救状态
    const guardParts = [];
    if (wc?.budget_block_reason) guardParts.push(`<span class="colab-guard-item is-warn">暂停新单 · ${esc(wc.budget_block_reason)}</span>`);
    if (!shared && wc?.slots?.length) {
      const risk = colabDeadlineHtml(wc.slots[0]);
      if (risk) guardParts.push(risk);
    }
    if (wc?.card_deadline) {
      const hint = wc.draining ? "临期排空 · 不再接单 · 收尾截止" : "收尾截止";
      guardParts.push(`<span class="colab-guard-item${wc.draining ? " is-warn" : ""}">${hint} ${esc(ts(wc.card_deadline))}</span>`);
    }
    const cuRate = typeof wc?.cu_rate === "number" && Number.isFinite(wc.cu_rate) && wc.cu_rate > 0
      ? wc.cu_rate
      : (typeof h?.cu_rate === "number" && Number.isFinite(h.cu_rate) && h.cu_rate > 0 ? h.cu_rate : null);
    if (cuRate != null) guardParts.push(`<span class="colab-guard-item">约 <b>${g1(cuRate)}</b> CU/h</span>`);
    if (isManaged && p.is_owner) {
      const provHasGuard = typeof p?.provider_info?.guard_version === "number"
        && Number.isFinite(p.provider_info.guard_version)
        && p.provider_info.guard_version >= 1;
      const wcLaunching = wc?.state === "launching" || wc?.state === "start_pending";
      if (typeof wc?.guard_version === "number" && Number.isFinite(wc.guard_version) && wc.guard_version >= 1) {
        guardParts.push(`<span class="colab-guard-item is-ok" ${tip("该实例已启用独立离线兜底保护（本机断网后可自动核验结果并止损）")}>离线保护已启用</span>`);
      } else if (wc && Object.prototype.hasOwnProperty.call(wc, "guard_version") && !(wcLaunching && wc.guard_version == null && provHasGuard)) {
        guardParts.push(`<span class="colab-guard-item is-warn" ${tip("该实例未安装独立离线兜底保护，池主本机断网后无法自动止损")}>旧实例无离线兜底</span>`);
      }
      if (isDriveExpired) {
        const gReason = colabGuardReasonText(wc?.guard_reason) || "抢救窗口到期，交付未确认";
        guardParts.push(`<span class="colab-guard-item is-bad" ${tip(gReason)}>${esc(gReason)}</span>`);
      } else if (isRescuing) {
        const gReason = colabGuardReasonText(wc?.guard_reason) || "结果尚未确认同步，已暂停复用";
        const rUntil = (typeof wc?.rescue_until === "number" && Number.isFinite(wc.rescue_until) && wc.rescue_until > now)
          ? wc.rescue_until
          : (typeof wc?.rescue_hard_until === "number" && Number.isFinite(wc.rescue_hard_until) ? wc.rescue_hard_until : wc?.rescue_until);
        guardParts.push(`<span class="colab-guard-item is-bad" ${tip(gReason)}>${esc(gReason)}</span>`);
        if (typeof rUntil === "number" && Number.isFinite(rUntil)) {
          guardParts.push(`<span class="colab-guard-item is-bad" data-cgrab-cd="${esc(String(rUntil))}" data-cgrab-lbl="剩余抢救">${esc(colabGrabCountdownText("剩余抢救", rUntil, now))}</span>`);
        }
      } else if (dStage && ["preparing", "ready", "pushing_ckpt", "finalizing", "pushing_out", "confirmed"].includes(dStage.code)) {
        const cls = dStage.tone === "ok" ? " is-ok" : " is-acc";
        guardParts.push(`<span class="colab-guard-item${cls}" ${tip(dStage.tip)}>${esc(dStage.label)}</span>`);
      }
    }
    if (!wcIdle && !shared) {
      const maxCu = typeof wc?.max_cu === "number" && Number.isFinite(wc.max_cu) && wc.max_cu > 0 ? wc.max_cu : null;
      const estCu = typeof wc?.est_cu === "number" && Number.isFinite(wc.est_cu) ? wc.est_cu : null;
      if (maxCu != null) {
        const usedCu = estCu != null ? estCu : 0;
        const cuRatio = usedCu / maxCu;
        const cuRem = Math.max(0, maxCu - usedCu);
        guardParts.push(`<span class="colab-guard-item${cuRatio >= 0.85 ? " is-warn" : ""}" ${tip(`单任务 CU 预算保护：已用约 ${g1(usedCu)} / ${g1(maxCu)} CU，剩余约 ${g1(cuRem)} CU`)}>预算 <b>${g1(usedCu)}/${g1(maxCu)}</b> CU</span>`);
      }
      const tmMin = typeof wc?.timeout_min === "number" && Number.isFinite(wc.timeout_min) && wc.timeout_min > 0 ? wc.timeout_min : null;
      const elS = typeof wc?.elapsed_s === "number" && Number.isFinite(wc.elapsed_s)
        ? wc.elapsed_s
        : (wc?.started_at ? Math.max(0, Math.round(now - Number(wc.started_at))) : (curJ?.t0 ? Math.max(0, Math.round(now - Number(curJ.t0))) : null));
      if (tmMin != null && elS != null) {
        const elMin = Math.round(elS / 60);
        const tmRatio = elMin / tmMin;
        const remMin = Math.max(0, Math.round(tmMin - elMin));
        guardParts.push(`<span class="colab-guard-item${tmRatio >= 0.85 ? " is-warn" : ""}" ${tip(`单任务超时保护：已运行 ${elMin} 分钟，上限 ${Math.round(tmMin)} 分钟，剩余约 ${remMin} 分钟`)}>时长 <b>${elMin}/${Math.round(tmMin)}</b> 分</span>`);
      }
    } else if (!wc?.draining && wc?.idle_since && (wc?.idle_release_s ?? p.idle_release_s) != null) {
      const limS = Number(wc.idle_release_s ?? p.idle_release_s);
      const idleS = Math.max(0, Math.round(now - Number(wc.idle_since)));
      if (limS > 0) {
        const remS = Math.max(0, limS - idleS);
        guardParts.push(`<span class="colab-guard-item">空闲 ${Math.floor(idleS / 60)}m · 约 ${Math.ceil(remS / 60)}m 后自动释卡</span>`);
      }
    }
    const guardHtml = guardParts.length ? `<div class="colab-card-guard sm num">${guardParts.join('<span class="mut">·</span>')}</div>` : "";
    const cardDrHtml = typeof colabDriveResultHtml === "function" && curJ?.drive_result ? colabDriveResultHtml(curJ, {compact: true}) : "";
    const dotBg = (isRescuing || isDriveExpired) ? "var(--bad)" : (h ? hostDot(h) : (wc?.state === "releasing" || wc?.state === "draining_release" ? "var(--warn)" : "var(--ok)"));
    const ftLeftTxt = qUser ? `使用人：${qUser}` : hid;
    cards.push(`<div class="prc">
      <div class="prc-hd"><span class="prc-title"><span class="cdot" style="background:${dotBg}"></span><b class="prc-nm" title="${esc(label)}">${esc(label)}</b></span><span class="prc-meta"><span class="prc-sp num">${esc(specTxt)}</span>${reuseBadge}${stBadge}</span></div>
      ${slotHtml}
      ${shared ? colabRackSlots(p, hid, wc.slots) : ""}
      ${resRows.length ? `<div class="prc-cpu">${resRows.join("")}</div>` : ""}
      ${guardHtml}
      ${cardDrHtml}
      ${shared ? "" : `<div class="prc-ft"><span class="prc-ft-l sm mut" title="${esc(ftLeftTxt)}">${esc(ftLeftTxt)}</span><span class="prc-acts">${ltBtn}${stopKeepBtn}${relBtn}</span></div>`}
    </div>`);
  }
  const sm = colabSupplyMeta(p, now);
  for (const s of p.adoptable_sessions || []) {
    const specTxt = [s.accel || "GPU", s.high_mem ? "高内存" : ""].filter(Boolean).join(" · ");
    const adoptDis = sm.blocked ? ` disabled ${tip(sm.title || "供给端已暂停新派单")}` : "";
    const adoptBtn = LIVE && ME?.write !== false
      ? `<button type="button" class="btn mini-btn pri" data-cp-act="adopt" data-cpid="${esc(p.pool_id)}" data-sname="${esc(s.name)}" data-hid="${esc(s.host_id || "")}" data-iid="${esc(s.instance_id || "")}"${adoptDis}>收编</button>`
      : "";
    cards.push(`<div class="prc">
      <div class="prc-hd"><span class="prc-title"><span class="cdot" style="background:var(--muted)"></span><b class="prc-nm" title="${esc(s.name)}">${esc(s.name)}</b></span><span class="prc-meta"><span class="prc-sp num">${esc(specTxt)}</span><span class="badge b-mute tag-sm">手工会话</span></span></div>
      <div class="pslots c2"><div class="pslot ext"><div class="ps-top"><span class="ps-id num">#1</span><span class="ps-nm">外部</span></div><div class="ps-hsub sm mut">手动开启的 Colab 会话，可一键收编入池复用</div></div></div>
      <div class="prc-ft"><span class="prc-ft-l sm mut" title="未纳管外部会话">未纳管外部会话</span><span class="prc-acts">${adoptBtn}</span></div>
    </div>`);
  }
  const endedEntries = colabPoolEndedEntries(p);
  const hasEnded = endedEntries.length > 0;
  const activeTab = !hasEnded ? "live" : (COLAB_RACKS_TAB[p.pool_id] || (cards.length > 0 ? "live" : "history"));
  const tabBar = hasEnded
    ? `<div class="colab-racks-bar"><div class="seg colab-racks-seg" role="tablist" aria-label="Colab 实例视图切换">
        <button type="button" role="tab" class="${activeTab === "live" ? "on" : ""}" aria-selected="${activeTab === "live"}" data-cp-act="racks-tab" data-cpid="${esc(p.pool_id)}" data-tab="live">在线 (${cards.length})</button>
        <button type="button" role="tab" class="${activeTab === "history" ? "on" : ""}" aria-selected="${activeTab === "history"}" data-cp-act="racks-tab" data-cpid="${esc(p.pool_id)}" data-tab="history">近期历史 (${endedEntries.length})</button>
      </div></div>`
    : "";
  const fKey = `colab-racks:${p.pool_id}`;
  const savedFold = ST.get("cardOpen", {})[fKey];
  const isOpen = savedFold !== undefined ? !!savedFold : (cards.length > 0 || hasEnded);
  const liveBody = cards.length
    ? `<div class="pracks">${cards.join("")}</div>`
    : `<div class="empty">当前没有在线 Colab 实例；向 <code>${esc(p.pool_id)}</code> 提交任务后会自动按需申请并在空闲超时后释放。</div>`;
  const body = tabBar + (activeTab === "history" ? colabEndedListHtml(endedEntries, now) : liveBody);
  const sumParts = [`在线 ${liveEntries.length} 台`];
  if ((p.adoptable_sessions || []).length) sumParts.push(`可收编 ${p.adoptable_sessions.length} 台`);
  if (hasEnded) sumParts.push(`近期历史 ${endedEntries.length} 台`);
  return poolFoldSec({
    attrs: ` data-cfold="${esc(fKey)}"`,
    open: isOpen,
    title: "Colab 实例",
    metaHtml: `${helpTip("colab_instances")}<span class="sm mut num">${esc(sumParts.join(" · "))}</span>`,
    bodyHtml: body,
  });
}

/** @param {string} stage */
function colabKillStageLabel(stage) {
  const m = {accepted: "已受理停止", exited: "任务已退出", cleaned: "卡已清空待命", released: "已释卡"};
  return m[String(stage || "")] || String(stage || "停止中");
}

/**
 * 底部第 3 块之二：默认折叠「CU 额度批次与扣费明细」（池主展示 90 天 FIFO 批次 + 拆账表；非池主仅展示脱敏拆账表）。
 * @param {any} p
 * @param {number} now
 */
function colabCuFoldSec(p, now) {
  const isOwner = !!p.is_owner;
  const lots = isOwner && Array.isArray(p.lots) ? p.lots : [];
  const lotsHtml = isOwner
    ? (lots.length ? colabLotsHtml({lots, subscription: p.subscription, showSingle: true}, now) : `<div class="sm mut">暂无 90 天有效期批次记录；同步余额或填写月度订阅后自动展示。</div>`)
    : "";
  const ledger = p.cu_summary || {};
  const rows = Array.isArray(ledger.rows) ? ledger.rows : [];
  const kindLabel = k => ({pool_job: "池任务", pool_idle: "热卡待命", personal: "池主自用", external: "手工外部"})[k] || k || "—";
  let tblHtml = "";
  if (rows.length) {
    const trs = rows.slice(0, 30).map(r => `<tr>
      <td class="sm nw num" data-label="结算时间">${tsNear(r.t1 || r.t0)}</td>
      <td class="sm nw" data-label="成员"><b>${esc(r.user || "—")}</b></td>
      <td class="sm" data-label="项目 / 任务">${r.project ? `<b>${esc(r.project)}</b>` : "—"}${r.job_name ? ` / <span class="mono">${esc(r.job_name)}</span>` : ""}</td>
      <td class="sm nw" data-label="类型"><span class="badge b-mute tag-sm">${esc(kindLabel(r.kind))}</span></td>
      <td class="r sm num nw" data-label="分摊 CU">${g1(r.cu)} CU</td>
    </tr>`).join("");
    tblHtml = `<div class="sub" style="margin-top:${isOwner ? "10px" : "2px"}">${colabIsShared(p) ? "按人按笔自动拆账明细" : "近期 CU 扣费明细"}（估算汇总 ${g1(ledger.total_cu || 0)} CU）</div>
      <div class="scroll"><table class="colab-ledger-tbl"><tr><th>结算时间</th><th>成员</th><th>项目 / 任务</th><th>类型</th><th class="r">分摊 CU</th></tr>${trs}</table></div>`;
  } else {
    tblHtml = `<div class="sm mut" style="margin-top:${isOwner ? "8px" : "2px"}">暂无已结算的 CU 拆账记录。</div>`;
  }
  const fKey = `colab-cu:${p.pool_id}`;
  const isOpen = !!ST.get("cardOpen", {})[fKey];
  const titleTxt = isOwner ? "CU 额度批次与扣费明细" : "CU 扣费与按人拆账明细";
  const sumNote = isOwner
    ? `${lots.length ? `${lots.length} 个有效批次` : "无批次"}${rows.length ? ` · 近期 ${rows.length} 笔` : ""}`
    : (rows.length ? `近期 ${rows.length} 笔` : "暂无扣费记录");
  return poolFoldSec({
    cls: "colab-cu-fold",
    attrs: ` data-cfold="${esc(fKey)}"`,
    open: isOpen,
    title: titleTxt,
    metaHtml: `<span class="sm mut num">${esc(sumNote)}</span>`,
    bodyCls: "pool-racks-body colab-cu-body",
    bodyHtml: `${lotsHtml}${tblHtml}`,
  });
}

/**
 * 渲染 Colab 池排队与抢卡中区块（复用 waitingTable 并附加置顶 / 取消 / 日志动作）。
 * @param {any} p
 * @param {Map<string, any>} hostsById
 */
function colabQueueSec(p, hostsById) {
  const items = Array.isArray(p.waiting) ? p.waiting : [];
  const total = p.waiting_total ?? p.job_counts?.queued ?? items.length;
  if (!items.length) {
    return `<div class="pq-empty colab-queue-empty sm mut">${total ? `排队 ${esc(total)} 项` : "当前无排队任务"}</div>`;
  }
  const qRows = items.map(it => {
    const isAnon = !it.name || !it.project;
    return {
      ...it,
      h: it.host ? (hostsById.get(it.host) || {id: it.host, label: it.host}) : {id: p.pool_id, label: p.label},
      pool_id: p.pool_id,
      pool_label: p.label,
      colab_wait: true,
      other: isAnon || !!it.other,
      person: isAnon ? String(it.user || "") : it.person,
      project: isAnon ? null : it.project,
      queue: isAnon ? null : it.queue,
      name: isAnon ? null : it.name,
      colab_actions: !isAnon,
      is_pool_owner: !!p.is_owner,
    };
  });
  const qMeta = total > items.length ? {truncatedPools: [{id: p.pool_id, label: p.label, shown: items.length, total}]} : null;
  const launchingN = items.filter(x => x.status === "launching").length;
  const cntTxt = launchingN ? `共 ${total}（申请中 ${launchingN}）` : `共 ${total}`;
  return `<div class="pq-sec">
    <div class="pq-hd"><span class="sub" style="margin:0">排队与申请中</span>${helpTip("colab_queue_grab")}<span class="badge b-mute pq-cnt num">${esc(cntTxt)}</span></div>
    ${waitingTable(qRows, false, {fold: true, limit: 5, keyPrefix: "cpq:" + p.pool_id, flat: true, poolRank: true, waitMeta: qMeta, colabActions: true})}
  </div>`;
}

/**
 * 判定 Colab 池是否启用 Google Drive 同步（严格读取服务端唯一判定 effective_require_drive_sync，旧快照缺失该字段时仅回退 require_drive_sync）。
 * @param {any} p
 */
function colabPoolRequiresDriveSync(p) {
  return typeof p?.effective_require_drive_sync === "boolean"
    ? p.effective_require_drive_sync
    : p?.require_drive_sync === true;
}

/**
 * 提取 Colab 池共享 Drive 配置与分级就绪摘要（唯一实现，供池卡、抽屉与 AI 提示词共用）。
 * @param {any} p
 */
function colabPoolDriveMeta(p) {
  const poolRoot = String(p?.pool_root || p?.drive_summary?.pool_root || p?.drive?.pool_root || "").trim();
  const requiresDriveSync = colabPoolRequiresDriveSync(p);
  const setupMeta = colabDriveSetupMeta(p);
  const myDrive = colabMyDriveOf(p);
  const shareMeta = myDrive ? colabDriveShareMeta(myDrive) : null;
  return {
    poolRoot,
    hasDrive: requiresDriveSync,
    requiresDriveSync,
    driveScopeLevel: setupMeta.scope,
    driveShareReady: setupMeta.ready,
    autoSyncReady: setupMeta.autoSyncReady,
    syncProtocol: setupMeta.syncProtocol,
    driveSetupCode: setupMeta.code,
    driveShareProtocol: setupMeta.protocol,
    setupMeta,
    myDrive,
    shareState: shareMeta?.state || null,
    hasFolderLink: !!shareMeta?.webViewLink,
  };
}

/**
 * 池主接入个人 Colab 供给端的唯一 AI 提示词入口（复用 account.js:aiOnboardPrompt）。
 * @param {string} pid
 * @param {any} [p]
 */
function colabOwnerOnboardPrompt(pid, p = null) {
  const urls = guideBoardUrls(null, {me: (typeof ACC !== "undefined" && ACC.me) || ME});
  const {poolRoot} = colabPoolDriveMeta(p);
  return aiOnboardPrompt(urls.primary, ME?.entry, {
    kind: "colab",
    poolId: pid,
    poolLabel: p?.label || "",
    poolRoot,
    hasCa: urls.hasCa,
    lanUrl: urls.lanUrl,
    publicUrl: urls.pubUrl,
  });
}

/**
 * 共享池非池主成员的唯一 AI 使用提示词入口（复用 account.js:aiOnboardPrompt，零池主凭据/供给端命令）。
 * @param {any} p
 */
function colabMemberOnboardPrompt(p) {
  const urls = guideBoardUrls(null, {me: (typeof ACC !== "undefined" && ACC.me) || ME});
  const {poolRoot, hasDrive, driveShareReady, autoSyncReady} = colabPoolDriveMeta(p);
  return aiOnboardPrompt(urls.primary, ME?.entry, {
    kind: "colab_member",
    poolId: p?.pool_id || "",
    poolLabel: p?.label || "",
    member: ME?.name || "",
    poolRoot,
    hasDrive,
    driveShareReady,
    autoSyncReady,
    hasCa: urls.hasCa,
    lanUrl: urls.lanUrl,
    publicUrl: urls.pubUrl,
  });
}

/**
 * 池主 Drive 体检与自动同步配置的唯一 AI 提示词入口（复用 account.js:aiOnboardPrompt）。
 * @param {string} pid
 * @param {any} [p]
 */
function colabOwnerDrivePrompt(pid, p = null) {
  const urls = guideBoardUrls(null, {me: (typeof ACC !== "undefined" && ACC.me) || ME});
  const {poolRoot, driveShareReady, autoSyncReady, setupMeta} = colabPoolDriveMeta(p);
  const up = colabProviderUpgradeState(p, setupMeta);
  return aiOnboardPrompt(urls.primary, ME?.entry, {
    kind: "colab_drive_setup",
    poolId: pid,
    poolLabel: p?.label || "",
    poolRoot,
    shareReady: driveShareReady,
    autoSyncReady,
    upgradeRequired: up.needed,
    hasCa: urls.hasCa,
    lanUrl: urls.lanUrl,
    publicUrl: urls.pubUrl,
  });
}

/**
 * 池主手动 CLI 命令折叠框唯一实现（零池引导、池主上手清单与编辑抽屉共用，默认折叠）。
 * @param {string} pid
 * @param {{summary?: string, includeDebug?: boolean, extraHtml?: string, open?: boolean, cls?: string}} [opts]
 */
function colabOwnerManualFold(pid, opts = {}) {
  const manualSteps = [
    "labmon update",
    "labmon colab drive-login",
    `labmon colab drive-setup --pool ${pid} --json`,
    `labmon colab host token --pool ${pid} --save`,
    `labmon colab host install --pool ${pid}`,
  ];
  const manualCmdAll = manualSteps.join("\n");
  const debugLine = opts.includeDebug
    ? `<div class="sm mut" style="margin-top:8px">前台调试运行：</div><div class="storage-note-cmd" style="margin-top:4px"><code>${esc(`labmon colab host run --pool ${pid}`)}</code><button type="button" class="btn mini-btn" data-copy="${esc(`labmon colab host run --pool ${pid}`)}">复制调试命令</button></div>`
    : "";
  const cls = opts.cls ? `dfold ${opts.cls}` : "dfold colab-manual-fold";
  return `<details class="${cls}"${opts.open ? " open" : ""}>
    <summary class="sm mut">${esc(opts.summary || "不用 AI，手动命令")}</summary>
    <div class="colab-manual-body">
      <div class="row wrap" style="justify-content:space-between;align-items:center;gap:6px;margin-bottom:6px">
        <span class="sm mut">首次使用请先在本机装好 <code>google-colab-cli &gt;= 0.8.0</code>（推荐最新，升级用 <code>pip install -U google-colab-cli</code>）并登录一次 Colab 算力账号（<code>colab login</code>）：</span>
        <button type="button" class="btn mini-btn" data-copy="${esc(manualCmdAll)}">复制全部命令</button>
      </div>
      <ol class="colab-manual-ol sm">
        <li><code>${esc(manualSteps[0])}</code> <span class="mut">更新命令行与 skill</span></li>
        <li><code>${esc(manualSteps[1])}</code> <span class="mut">完成纯 Python Google Drive 登录（仅申请 Drive 读写权，凭据 0600 留本机；未配好也不影响排队）</span></li>
        <li><code>${esc(manualSteps[2])}</code> <span class="mut">体检目录共享与全自动同步（一次就绪）</span></li>
        <li><code>${esc(manualSteps[3])}</code> <span class="mut">领取供给端令牌并安全保存到本机</span></li>
        <li><code>${esc(manualSteps[4])}</code> <span class="mut">安装本机常驻守护（随后跑 <code>labmon colab host status --pool ${esc(pid)} --json</code> 验证）</span></li>
      </ol>
      <div class="sm mut" style="margin-top:6px">首次浏览器授权如出现 Google 未验证应用警告，点左下角 <b>高级 → 转至应用（不安全）→ 继续</b> 即可，仅首次需要，后续长期免重复确认。</div>
      ${debugLine}
      ${opts.extraHtml || ""}
    </div>
  </details>`;
}

/**
 * 生成补配纯 Python Drive OAuth 或升级供给端的手动命令列表（池主上手清单、状态提示条与编辑抽屉唯一共用）。
 * @param {string} pid
 * @param {any} ds
 */
function colabDriveManualSteps(pid, ds) {
  if (ds?.upgradeRequired) {
    return {
      intro: "升级本机命令行并重装供给端守护即可启用新版云盘授权与体检：",
      steps: [
        {cmd: "labmon update", note: "更新本机命令行与 skill"},
        {cmd: `labmon colab host install --pool ${pid}`, note: "重装常驻守护使新版生效"},
      ],
    };
  }
  const isSyncOnly = !!(ds?.ready && ds?.syncProtocol === 1 && !ds?.autoSyncReady);
  if (isSyncOnly) {
    return {
      intro: "完成一次本机纯 Python Google Drive 登录并复检，即可一步开启目录共享与全自动三段同步（首次浏览器授权如出现 Google 未验证应用警告，点左下角「高级 → 转至应用（不安全）→ 继续」即可，仅首次需要，后续长期免重复确认）：",
      steps: [
        {cmd: "labmon colab drive-login", note: "纯 Python 本地浏览器完成 Drive-only 授权（凭据 0600 保存在本机，绝不上传看板）"},
        {cmd: `labmon colab drive-setup --pool ${pid} --json`, note: "复查目录共享与全自动同步就绪状态"},
        {cmd: `labmon colab host install --pool ${pid}`, note: "重装常驻守护使新版授权立即生效（前台调试可改用 host run）"},
      ],
    };
  }
  return {
    intro: "在本机完成 Google Drive 登录并体检（首次浏览器授权如出现 Google 未验证应用警告，点左下角「高级 → 转至应用（不安全）→ 继续」即可，仅首次需要，后续长期免重复确认）：",
    steps: [
      {cmd: "labmon colab drive-login", note: "完成纯 Python Drive-only 授权（本机未配客户端时自动拉取看板团队配置）"},
      {cmd: `labmon colab drive-setup --pool ${pid} --json`, note: "校验池目录共享权限并开启全自动同步"},
    ],
  };
}

/**
 * 云盘共享/自动同步手动 CLI 命令折叠框唯一实现（池主上手清单第 3 步与主卡提示条共用）。
 * @param {string} pid
 * @param {any} ds
 * @param {{cls?: string, summary?: string}} [opts]
 */
function colabDriveManualFold(pid, ds, opts = {}) {
  const {intro, steps} = colabDriveManualSteps(pid, ds);
  const allCmd = steps.map(s => s.cmd).join("\n");
  const cls = opts.cls ? `dfold ${opts.cls}` : "dfold colab-manual-fold";
  const bodyHtml = steps.length === 1
    ? `<div class="storage-note-cmd"><code>${esc(steps[0].cmd)}</code><button type="button" class="btn mini-btn" data-copy="${esc(steps[0].cmd)}">复制命令</button></div>`
    : `<div class="row wrap" style="justify-content:space-between;align-items:center;gap:6px;margin-bottom:6px">
        <span class="sm mut">${esc(intro)}</span>
        <button type="button" class="btn mini-btn" data-copy="${esc(allCmd)}">复制全部命令</button>
      </div>
      <ol class="colab-manual-ol sm">${steps.map(s => `<li><code>${esc(s.cmd)}</code> <span class="mut">${esc(s.note)}</span></li>`).join("")}</ol>`;
  return `<details class="${cls}">
    <summary class="sm mut">${esc(opts.summary || "不用 AI，手动命令")}</summary>
    <div class="colab-manual-body">${bodyHtml}</div>
  </details>`;
}

/** 与后端 labmon/colab_pool/model.py 对齐的 Colab 池默认策略常量（仅作离线/合成快照缺 has_custom_config 时的兜底比对）。 */
const COLAB_POOL_DEFAULTS = {
  pack_policy: "pool",
  concurrency_mode: "auto",
  max_concurrent: 5,
  default_timeout_min: 360,
  idle_release_s: 300,
};

/**
 * 判定 Colab 池本机供给端是否当前在线或曾成功接通过（唯一实现）：
 * 仅认真实在线、历史心跳、已上报 guard_version 或云盘体检时间戳，
 * 不将「仅签发令牌（configured=true）但从未上线」误判为已接通。
 * @param {any} p
 */
function colabProviderEverConnected(p) {
  if (!p || typeof p !== "object") return false;
  const pi = p.provider_info || p.provider || null;
  if (p.provider_online === true || pi?.online === true) return true;
  if (pi && typeof pi.last_seen === "number" && Number.isFinite(pi.last_seen) && pi.last_seen > 0) return true;
  if (pi && typeof pi.guard_version === "number" && Number.isFinite(pi.guard_version)) return true;
  if (Number(pi?.drive_checked_at || 0) > 0) return true;
  if (pi) return false;
  return Number(p.drive_checked_at || 0) > 0;
}

/**
 * 判定 Colab 池是否属于「已激活/可用算力」（唯一实现，供首页首屏联动与 #/colab 空壳分流共用）：
 * 区分后端为新账号默认预建的未激活空壳个人池，与真实可用/已配置/已加入的共享池。
 * @param {any} p
 */
function colabPoolIsUsable(p) {
  if (!p) return false;
  if (!p.is_owner) return true;
  const pi = p.provider_info || null;
  const jc = p.job_counts || {};
  const hasJobs = Number(jc.queued || 0) > 0
    || Number(jc.running || 0) > 0
    || Number(jc.stopping || 0) > 0
    || Number(jc.done || 0) > 0
    || Number(jc.failed || 0) > 0
    || Number(jc.verify || 0) > 0
    || Number(p.waiting_total || 0) > 0
    || (Array.isArray(p.waiting) && p.waiting.length > 0);
  const dr = p.drive || null;
  const ds = p.drive_summary || null;
  const hasDriveData = !!(
    (dr && (dr.total_gb != null || dr.used_gb != null || dr.trash_gb != null || dr.free_gb != null || dr.updated_at != null))
    || (ds && (ds.at != null || Number(ds.shared || 0) > 0 || Number(ds.trash || 0) > 0 || (ds.by_user && Object.keys(ds.by_user).length > 0)))
    || p.drive_share_ready === true
    || p.drive_sync_ready === true
  );
  const hasCuOrSub = p.balance != null
    || Number(p.cu_summary?.total_cu || 0) > 0
    || !!p.subscription
    || !!p.expire_at
    || (Array.isArray(p.lots) && p.lots.length > 0);
  const defaultLabel = p.owner ? `${p.owner} 的 Colab 池` : "";
  const cleanLabel = String(p.label || "").trim();
  const hasManualCfg = p.has_custom_config === true
    || (p.pack_policy && p.pack_policy !== COLAB_POOL_DEFAULTS.pack_policy)
    || (typeof p.concurrency_mode === "string" && p.concurrency_mode !== COLAB_POOL_DEFAULTS.concurrency_mode)
    || (typeof p.max_concurrent === "number" && p.max_concurrent !== COLAB_POOL_DEFAULTS.max_concurrent)
    || (typeof p.default_timeout_min === "number" && p.default_timeout_min !== COLAB_POOL_DEFAULTS.default_timeout_min)
    || (typeof p.idle_release_s === "number" && p.idle_release_s !== COLAB_POOL_DEFAULTS.idle_release_s)
    || p.default_max_cu != null || p.min_balance_cu > 0 || p.member_cu_limit > 0
    || colabHasFallback(p)
    || typeof p.require_drive_sync === "boolean"
    || !!(defaultLabel && cleanLabel && cleanLabel !== defaultLabel);
  const hasGrabOrAlerts = !!(
    p.grab_progress?.active
    || p.grab_attention
    || p.lease_frozen
    || p.provider_frozen
    || Number(p.rescue_count || 0) > 0
    || Number(p.managed_unconfirmed || 0) > 0
  );
  const hasInvites = Number(p.pending_invites_count || 0) > 0 || Number(p.revocations_count || 0) > 0;
  return !!(
    colabProviderEverConnected(p)
    || pi?.configured
    || Number(p.active_leases || 0) > 0
    || Number(p.warm_cards_count || 0) > 0
    || (Array.isArray(p.manual_online) && p.manual_online.length > 0)
    || (Array.isArray(p.adoptable_sessions) && p.adoptable_sessions.length > 0)
    || hasJobs
    || hasDriveData
    || hasCuOrSub
    || hasManualCfg
    || hasGrabOrAlerts
    || hasInvites
    || colabIsShared(p)
  );
}

/**
 * 判定 Colab 池是否为后端为当前用户预建、尚未激活的个人空壳池（唯一实现，供 #/colab 零池分流与多池空壳屏蔽共用）。
 * 复用 colabPoolIsUsable，并附加 liveEntries 兜底确保有活跃会话时不误判。
 * @param {any} p
 * @param {Array<{host: any, wc: any, id: string}>} [liveEntries]
 */
function colabIsUnactivatedShell(p, liveEntries = []) {
  if (!p || !p.is_owner) return false;
  if (Array.isArray(liveEntries) && liveEntries.length > 0) return false;
  return !colabPoolIsUsable(p);
}

/**
 * 判定 Colab 池是否已有使用记录（用于池主 4 步上手清单第 4 步自动打勾与收起）。
 * @param {any} p
 * @param {Array<{host: any, wc: any, id: string}>} liveEntries
 */
function colabPoolHasActivity(p, liveEntries) {
  if (!p) return false;
  const jc = p.job_counts || {};
  return liveEntries.length > 0
    || Number(p.active_leases || 0) > 0
    || Number(jc.running || 0) > 0
    || Number(jc.queued || 0) > 0
    || Number(jc.done || 0) > 0
    || Number(jc.failed || 0) > 0
    || Number(p.cu_summary?.total_cu || 0) > 0
    || colabIsShared(p);
}

/**
 * 判定非池主成员是否已在本池跑过首单（用于成员极简 3 步上手清单自动收起，零新增后端接口）。
 * @param {any} p
 * @param {Array<{host: any, wc: any, id: string}>} liveEntries
 */
function colabMemberHasActivity(p, liveEntries) {
  const meLow = String(ME?.name || "").trim().toLowerCase();
  if (!p || !meLow) return false;
  const stats = Array.isArray(p.member_stats) ? p.member_stats : [];
  const meStat = stats.find(m => String(m?.user || "").trim().toLowerCase() === meLow);
  if (meStat && (Number(meStat.cu_total || 0) > 0 || Number(meStat.running || 0) > 0 || Number(meStat.queued || 0) > 0)) {
    return true;
  }
  const byUser = p.cu_summary?.by_user;
  if (byUser && colabMemberLookup(byUser, meLow, 0) > 0) return true;
  if (Array.isArray(p.waiting) && p.waiting.some(w => w && !w.other && String(w.user || "").trim().toLowerCase() === meLow)) {
    return true;
  }
  if (liveEntries.some(x => String(x?.wc?.submitted_by || x?.wc?.current_user || "").trim().toLowerCase() === meLow)) {
    return true;
  }
  return false;
}

/**
 * Colab 上手分步骤列表唯一渲染器（复用首页同款 .ob-mark / .colab-ob-list / .colab-ob-step，供零池展开清单、池主 4 步清单与成员 3 步清单共用）。
 * @param {Array<{n: number, ok?: boolean, locked?: boolean, title: string, desc: string, acts?: string, extra?: string, badge?: {cls: string, text: string} | null}>} steps
 */
function colabRenderSteps(steps) {
  const rowsHtml = steps.map(s => {
    const tagHtml = !s.ok && s.badge && s.badge.cls === "b-warn"
      ? `<span class="colab-step-warn sm">${esc(s.badge.text)}</span>`
      : (!s.ok && s.badge && s.badge.cls === "b-acc"
        ? `<span class="badge b-acc tag-sm">${esc(s.badge.text)}</span>`
        : "");
    return `<div class="colab-ob-step${s.ok ? " done" : ""}${s.locked ? " locked" : ""}" data-colab-step="${s.n}">
    <span class="ob-mark" aria-hidden="true">${s.ok ? "✓" : s.n}</span>
    <div class="colab-ob-body">
      <div class="colab-ob-title"><b>${esc(s.title)}</b>${tagHtml}</div>
      <div class="colab-ob-desc sm mut">${s.desc}</div>
    </div>
    ${s.acts ? `<div class="colab-ob-acts">${s.acts}</div>` : ""}
    ${s.extra || ""}
  </div>`;
  }).join("");
  return `<div class="colab-ob-list">${rowsHtml}</div>`;
}

/** 生成就地 Google 邮箱输入框 DOM id。 @param {string} scopeKey */
function colabGeInputId(scopeKey) {
  return `colab-ge-in-${String(scopeKey || "guide").replace(/[^a-zA-Z0-9_-]+/g, "-")}`;
}

/**
 * 唯一就地填写/修改本人 Google 邮箱微表单（复用 account.js 的 accGoogleEmail / accSaveGoogleEmail，
 * 供零池引导卡成员步骤 1、池内成员清单与目录提示条共用，不再硬跳 #/me）。
 * @param {string} scopeKey
 * @param {{forceEdit?: boolean, placeholder?: string, saveLabel?: string, boundText?: string, needEmailPid?: string}} [opts]
 */
function colabInlineGoogleEmail(scopeKey, opts = {}) {
  const knownGe = typeof accGoogleEmail === "function" ? accGoogleEmail() : "";
  const canWrite = !!(LIVE && ME?.account);
  const busy = !!(typeof ACC !== "undefined" && ACC.busy);
  const isEditing = !knownGe || !!opts.forceEdit || COLAB_GE_INLINE.editingKey === scopeKey;
  const msgKey = `colab-ge:${scopeKey}`;
  const lineHtml = typeof accLine === "function" ? accLine(msgKey) : "";
  const loadErr = typeof ACC !== "undefined" && ACC.loadError?.googleEmail
    ? `<div class="rn-err">${esc(ACC.loadError.googleEmail)} <button type="button" class="lnk" data-acc="gemail-reload">重试</button></div>`
    : "";
  const needAttr = opts.needEmailPid ? ` data-colab-need-email="${esc(opts.needEmailPid)}"` : "";
  if (knownGe && !isEditing) {
    const savedMsg = typeof ACC !== "undefined" && ACC.msg?.k === msgKey ? String(ACC.msg.m || "") : "";
    const savedInline = savedMsg
      ? `<span class="colab-ge-saved sm">${esc(/同步更新/.test(savedMsg) ? "已保存，正在同步目录" : "已保存")}</span>`
      : "";
    const errInline = typeof ACC !== "undefined" && ACC.err?.k === msgKey
      ? `<div class="rn-err">${esc(ACC.err.m)}</div>`
      : "";
    return `<div class="colab-ge-wrap" data-colab-ge-box="${esc(scopeKey)}" data-colab-ge-state="bound"${needAttr}>
      <div class="colab-ge-bound">
        <span class="colab-ge-pill"><span class="colab-ge-dot" aria-hidden="true"></span>已绑定 <code class="sm">${esc(knownGe)}</code></span>
        ${opts.boundText ? `<span class="sm mut">${esc(opts.boundText)}</span>` : ""}
        <button type="button" class="btn mini-btn" data-cp-act="ge-edit" data-ge-key="${esc(scopeKey)}"${!canWrite || busy ? " disabled" : ""}${!canWrite ? ` ${tip("离线预览为只读，在线看板可直接修改")}` : ""}>修改</button>
        ${savedInline}
      </div>
      ${errInline}
    </div>`;
  }
  const draftVal = COLAB_GE_INLINE.touched[scopeKey]
    ? (COLAB_GE_INLINE.drafts[scopeKey] ?? "")
    : (COLAB_GE_INLINE.drafts[scopeKey] ?? knownGe ?? "");
  const inputId = colabGeInputId(scopeKey);
  const cancelBtn = knownGe && !opts.forceEdit
    ? `<button type="button" class="btn mini-btn" data-cp-act="ge-cancel" data-ge-key="${esc(scopeKey)}"${busy ? " disabled" : ""}>取消</button>`
    : "";
  const roHint = !canWrite ? `<div class="sm mut colab-ge-ro">离线预览为只读，在线看板可直接保存。</div>` : "";
  return `<div class="colab-ge-wrap" data-colab-ge-box="${esc(scopeKey)}" data-colab-ge-state="edit"${needAttr}>
    <div class="colab-ge-form">
      <input class="ain colab-ge-in" id="${esc(inputId)}" type="email" inputmode="email" autocomplete="email"
        data-colab-ge-in="${esc(scopeKey)}" value="${esc(draftVal)}"
        placeholder="${esc(opts.placeholder || "name@gmail.com")}"
        aria-label="Google 邮箱"${!canWrite || busy ? " disabled" : ""}>
      <button type="button" class="btn pri mini-btn colab-ge-save" data-cp-act="ge-save" data-ge-key="${esc(scopeKey)}"${!canWrite || busy ? " disabled" : ""}${!canWrite ? ` ${tip("离线预览为只读，在线看板可直接保存")}` : ""}>${busy ? "保存中…" : esc(opts.saveLabel || "保存邮箱")}</button>
      ${cancelBtn}
    </div>
    ${roHint}${loadErr}${lineHtml}
  </div>`;
}

/** 记录就地 Google 邮箱输入草稿（输入时不强制重绘以免打断输入法）。 @param {HTMLInputElement} el */
function colabGuideEmailInput(el) {
  const k = el?.dataset?.colabGeIn;
  if (!k) return;
  COLAB_GE_INLINE.drafts[k] = el.value;
  COLAB_GE_INLINE.touched[k] = true;
  if (typeof ACC !== "undefined" && ACC.err?.k === `colab-ge:${k}`) ACC.err = null;
}

/** 提交就地 Google 邮箱表单（唯一委托 accSaveGoogleEmail）。 @param {string} scopeKey @param {HTMLInputElement | null} [inputEl] */
async function colabGuideEmailSave(scopeKey, inputEl = null) {
  const k = String(scopeKey || "guide");
  const el = inputEl || /** @type {HTMLInputElement | null} */ (document.getElementById(colabGeInputId(k)));
  const raw = String(COLAB_GE_INLINE.touched[k] ? (COLAB_GE_INLINE.drafts[k] ?? "") : (el?.value ?? COLAB_GE_INLINE.drafts[k] ?? "")).trim();
  if (typeof accSaveGoogleEmail !== "function") return false;
  return accSaveGoogleEmail(raw, {
    msgKey: `colab-ge:${k}`,
    errKey: `colab-ge:${k}`,
    onSuccess: () => {
      if (COLAB_GE_INLINE.editingKey === k) COLAB_GE_INLINE.editingKey = null;
      delete COLAB_GE_INLINE.drafts[k];
      delete COLAB_GE_INLINE.touched[k];
    },
  });
}

/**
 * 池主 4 步实时打勾清单步骤构造唯一实现（零池引导卡展开与池内上手清单同源）。
 * @param {string} pid
 * @param {any} p
 * @param {{liveEntries?: Array<{host: any, wc: any, id: string}>, isEmptyGuide?: boolean}} [opts]
 */
function colabOwnerSteps(pid, p, opts = {}) {
  const isEmptyGuide = !!opts.isEmptyGuide;
  const liveEntries = opts.liveEntries || [];
  const ds = p ? colabDriveSetupMeta(p) : {known: false, ready: false, syncProtocol: null, autoSyncReady: false, label: ""};
  const step1Ok = isEmptyGuide ? !!p : !p?._legacy_fallback;
  const step2Online = !isEmptyGuide && !!p?.provider_online;
  const step2Ok = !isEmptyGuide && colabProviderEverConnected(p);
  const step3Ok = !isEmptyGuide && (ds.known ? (ds.autoSyncReady || (ds.ready && ds.syncProtocol !== 1)) : step2Ok);
  const step4Ok = !isEmptyGuide && colabPoolHasActivity(p, liveEntries);

  const ownerPrompt = colabOwnerOnboardPrompt(pid, p);
  const previewFold = `<details class="dfold colab-lite-fold">
    <summary class="sm mut">预览指令</summary>
    <div class="colab-lite-body">
      <p class="sm mut colab-lite-safe">指令不含令牌与账号凭据。</p>
      <pre class="account-ai-pre">${esc(ownerPrompt)}</pre>
    </div>
  </details>`;
  const manualFold = colabOwnerManualFold(pid, {summary: "不用 AI，手动命令", cls: "colab-lite-fold"});

  const s1Desc = isEmptyGuide
    ? (p
        ? `已预建个人池 <code>${esc(pid)}</code>，接通本机供给端后自动激活，可在「抢卡策略」调整机型顺位，在「设置」调整上限。`
        : `个人池 <code>${esc(pid)}</code> 将在接通本机供给端后自动创建并激活，无需手动建池。`)
    : `已创建 <code>${esc(pid)}</code>，可在「抢卡策略」调整机型顺位，在「设置」调整上限。`;

  const s2Label = "复制给 AI 自动接入";
  const s2Acts = step2Ok
    ? ""
    : `<button type="button" class="btn pri mini-btn" data-copy="${esc(ownerPrompt)}">${s2Label}</button>`;
  const s2Extra = step2Ok
    ? ""
    : `<div class="colab-ob-extra"><div class="colab-role-links">${previewFold}${manualFold}</div></div>`;

  const s3Locked = isEmptyGuide || (!step2Ok && !step3Ok);
  const s3SyncOnly = !isEmptyGuide && step2Ok && ds.ready && ds.syncProtocol === 1 && !ds.autoSyncReady;
  const s3Badge = step3Ok ? {cls: "b-ok", text: "已完成"}
    : s3SyncOnly ? {cls: "b-warn", text: "自动同步待配置"}
    : {cls: "b-mute", text: "待完成"};
  const s3Desc = step3Ok
    ? (ds.autoSyncReady ? "云盘自动同步已就绪，开跑前自动拉输入，结束后自动回传产物与日志。" : "云盘目录共享已就绪。")
    : s3Locked
      ? "接通本机供给端后即可一键体检云盘共享与自动同步（未配好也不影响先排队跑实验）。"
      : `${ds.ready ? "本机目录共享已就绪；补齐独立云盘同步授权后可开启全自动同步。" : (ds.label || "检查本机云盘共享配置。")} 算力排队不受影响。`;
  const drivePrompt = !isEmptyGuide && p ? colabOwnerDrivePrompt(pid, p) : "";
  const s3Acts = step3Ok || s3Locked
    ? ""
    : `<button type="button" class="btn pri mini-btn" data-copy="${esc(drivePrompt)}" data-colab-drive-ai="${esc(pid)}">复制给 AI 自动处理</button>`;
  const s3Extra = step3Ok || s3Locked
    ? ""
    : `<div class="colab-ob-extra">${colabDriveManualFold(pid, ds)}</div>`;

  const s4Locked = isEmptyGuide;
  const pushNeed = !isEmptyGuide && colabIsShared(p) && isPushConfigured((typeof ACC !== "undefined" && ACC.me) || ME) === false;
  const s4Desc = step4Ok
    ? (pushNeed ? "已投入使用；建议顺手配好手机推送，掉线或异常时第一时间提醒。" : "池已投入使用。")
    : (isEmptyGuide
        ? "激活池后向本池提交第一条实验任务，或在「邀请成员」里邀请队友一起共享使用。"
        : "向本池提交第一条实验任务，或在「邀请成员」里邀请队友一起共享使用。");
  const s4Acts = isEmptyGuide
    ? ""
    : (step4Ok
        ? (pushNeed ? `<a class="btn mini-btn" href="#/me/push">配手机推送</a>` : "")
        : `<button type="button" class="btn mini-btn" data-drw="${esc(DH.colabEdit(pid, "members"))}">邀请队友</button>`);

  const s2Desc = step2Ok
    ? (step2Online
        ? "本机供给端已在线，有任务时自动开卡并防休眠。"
        : "本机供给端已配置，当前短暂离线或正在重连，恢复后自动继续。")
    : "复制提示词发给 AI，自动完成安装、Google 登录与常驻守护（Google 凭据只留本机）。";
  const steps = [
    {n: 1, ok: step1Ok, title: "启用个人 Colab 池", desc: s1Desc, acts: "", extra: "", badge: null},
    {n: 2, ok: step2Ok, title: "接通本机供给端", desc: s2Desc, acts: s2Acts, extra: s2Extra, badge: null},
    {n: 3, ok: step3Ok, locked: s3Locked, title: "云盘共享与自动同步就绪", desc: esc(s3Desc), acts: s3Acts, extra: s3Extra, badge: s3Badge},
    {n: 4, ok: step4Ok, locked: s4Locked, title: "跑第一条实验或邀队友", desc: esc(s4Desc), acts: s4Acts, extra: "", badge: null},
  ];
  const doneN = steps.filter(s => s.ok).length;
  return {steps, doneN, allDone: step1Ok && step2Ok && step3Ok && step4Ok};
}

/**
 * 零池空态（或仅剩后端预建未激活空壳个人池时）双路径选项卡引导：
 * 上方两张对称选项卡片，点击任一张在下方平滑放大展开对应角色分步骤实时打勾清单；
 * 若已有待接受邀请（invCnt > 0），默认保持紧凑收起不与顶部邀请卡抢焦点，点开成员路径也不重复渲染填邮箱框。
 * @param {string} pid
 * @param {any} [shellPool]
 */
function colabEmptyGuide(pid, shellPool = null) {
  const invCnt = colabInvitationCount();
  const knownGe = typeof accGoogleEmail === "function" ? accGoogleEmail() : "";
  const activeRole = COLAB_GUIDE_ROLE === "member" || COLAB_GUIDE_ROLE === "owner" ? COLAB_GUIDE_ROLE : null;
  const memOpen = activeRole === "member";
  const ownOpen = activeRole === "owner";

  const memMeta = invCnt > 0
    ? `<span class="badge b-acc tag-sm">有 ${invCnt} 份邀请待接受</span>`
    : (knownGe
        ? `<span class="colab-role-meta sm num is-ok">3 步 · 已完成 1 / 3</span>`
        : `<span class="colab-role-meta sm">3 步 · 免安装</span>`);
  const ownMeta = `<span class="colab-role-meta sm">4 步 · 本机供给</span>`;

  const memHint = invCnt > 0
    ? `已有 ${invCnt} 份待接受邀请`
    : (knownGe ? `已绑 ${knownGe}` : "第 1 步：绑定 Google 邮箱");
  const ownHint = shellPool ? `已预建 ${pid}，待连供给端` : `池 ID：${pid}`;

  let panelHtml = "";
  if (activeRole === "member") {
    const step1Ok = !!knownGe;
    const memSteps = [
      {
        n: 1,
        ok: step1Ok,
        title: "绑定 Google 邮箱",
        desc: step1Ok
          ? (invCnt > 0 ? "已绑定本人 Google 邮箱，接受上方邀请时会自动预填。" : "已绑定本人 Google 邮箱，入池后将自动创建并共享你的个人云盘目录。")
          : (invCnt > 0
              ? `你已有 <b>${invCnt}</b> 份待接受邀请，点上方「接受邀请」填入 Google 邮箱即可一步完成绑定并加入。`
              : "填写本人 Google 邮箱，用于入池后自动接收个人云盘目录共享（随时可修改）。"),
        acts: !step1Ok && invCnt > 0
          ? `<button type="button" class="btn pri mini-btn" data-cp-act="focus-invites">去上方接受邀请 ↑</button>`
          : "",
        extra: (invCnt === 0 || step1Ok)
          ? `<div class="colab-ob-extra">${colabInlineGoogleEmail("guide", {boundText: invCnt > 0 ? "接受邀请时自动预填" : "等待池主邀请即可"})}</div>`
          : "",
      },
      {
        n: 2,
        ok: false,
        title: "接受池主邀请",
        badge: invCnt > 0 ? {cls: "b-acc", text: `${invCnt} 份待接受`} : null,
        desc: invCnt > 0
          ? (step1Ok
              ? `你已有 <b>${invCnt}</b> 份待接受邀请，点上方「接受邀请」即可加入并自动共享个人目录。`
              : "在页面顶部「待接受的 Colab 池邀请」点「接受邀请」并确认邮箱，即可立即获得算力资格。")
          : "告知池主你的看板账号名，请池主在池「设置」里邀请你；收到邀请后会出现在本页顶部。",
        acts: invCnt > 0 && step1Ok
          ? `<button type="button" class="btn pri mini-btn" data-cp-act="focus-invites">去上方接受邀请 ↑</button>`
          : "",
      },
      {
        n: 3,
        ok: false,
        locked: true,
        title: "用 AI 排队跑实验",
        desc: "入池后本页自动切到对应 Colab 池卡片，复制一句给实验 AI 即可自动发现本池、排队跑实验并取回云盘结果。",
      },
    ];
    const doneN = memSteps.filter(s => s.ok).length;
    panelHtml = `<div class="colab-guide-panel" data-colab-guide-panel="member">
      <div class="chd wrap colab-guide-panel-hd">
        <span class="colab-guide-panel-ico" aria-hidden="true">${icon("users")}</span>
        <b class="colab-guide-panel-title">用别人共享的 Colab</b>
        <span class="sm mut num">${doneN} / 3</span>
        <span class="sp"></span>
        <span class="sm mut colab-guide-panel-hint">入池后自动同步进度</span>
        <button type="button" class="btn mini-btn" data-cp-act="guide-role" data-role="none">收起</button>
      </div>
      ${colabRenderSteps(memSteps)}
    </div>`;
  } else if (activeRole === "owner") {
    const own = colabOwnerSteps(pid, shellPool, {isEmptyGuide: true});
    panelHtml = `<div class="colab-guide-panel" data-colab-guide-panel="owner">
      <div class="chd wrap colab-guide-panel-hd">
        <span class="colab-guide-panel-ico" aria-hidden="true">${icon("cloud")}</span>
        <b class="colab-guide-panel-title">接入自己的 Colab</b>
        <span class="sm mut num">${own.doneN} / 4</span>
        <span class="sp"></span>
        <span class="sm mut colab-guide-panel-hint">接通供给端后自动激活池卡</span>
        <button type="button" class="btn mini-btn" data-cp-act="guide-role" data-role="none">收起</button>
      </div>
      ${colabRenderSteps(own.steps)}
    </div>`;
  }

  return `<section class="card colab-empty-guide" data-colab-empty-guide="1" data-colab-onboard="${esc(pid)}" data-colab-guide-role="${esc(activeRole || "")}">
    <div class="chd wrap colab-empty-hd">
      <b>开始使用 Colab 池</b>${helpTip("colab_overview")}
      <span class="sp"></span>
      <span class="sm mut colab-empty-sub">选一种方式点开查看步骤（两种方式互不冲突）</span>
    </div>
    <div class="colab-role-grid">
      <button type="button" class="colab-role-card${memOpen ? " is-active" : ""}" data-colab-role="member" data-cp-act="guide-role" data-role="member" aria-expanded="${memOpen}" aria-label="用别人共享的 Colab（展开或收起步骤）">
        <span class="colab-role-top">
          <span class="colab-role-ico" aria-hidden="true">${icon("users")}</span>
          ${memMeta}
        </span>
        <span class="colab-role-head">
          <span class="colab-role-title">用别人共享的 Colab</span>
          <span class="sm mut colab-role-desc">让池主邀请你并确认 Google 邮箱即可排队跑实验，本机不用安装任何工具。</span>
        </span>
        <ul class="colab-role-pts">
          <li>就地填好 Google 邮箱即可等待邀请</li>
          <li>个人云盘目录由池主供给端自动共享</li>
          <li>适合直接使用队友共享池的成员</li>
        </ul>
        <span class="colab-role-cta">
          <span class="sm mut colab-role-hint">${esc(memHint)}</span>
          <span class="colab-role-act">${memOpen ? "收起步骤 ▴" : "展开步骤 ▾"}</span>
        </span>
      </button>
      <button type="button" class="colab-role-card${ownOpen ? " is-active" : ""}" data-colab-role="owner" data-cp-act="guide-role" data-role="owner" aria-expanded="${ownOpen}" aria-label="接入自己的 Colab（展开或收起步骤）">
        <span class="colab-role-top">
          <span class="colab-role-ico" aria-hidden="true">${icon("cloud")}</span>
          ${ownMeta}
        </span>
        <span class="colab-role-head">
          <span class="colab-role-title">接入自己的 Colab</span>
          <span class="sm mut colab-role-desc">把自己的 Colab 算力池接进看板，自用排队或邀队友共享。</span>
        </span>
        <ul class="colab-role-pts">
          <li>复制指令给 AI 装好本机常驻守护</li>
          <li>Google 凭据只留本机，不上传看板</li>
          <li>适合自用或邀队友共享的 Colab 池主</li>
        </ul>
        <span class="colab-role-cta">
          <span class="sm mut colab-role-hint">${esc(ownHint)}</span>
          <span class="colab-role-act">${ownOpen ? "收起步骤 ▴" : "展开步骤 ▾"}</span>
        </span>
      </button>
    </div>
    ${panelHtml}
  </section>`;
}

/**
 * 「我的池」未开通时展示接入步骤；「共享池」展示邀请说明或空态。
 * @param {"invite"|"empty"|"mine"} mode
 * @param {any} shellPool
 */
function colabMultiPoolGhostCard(shellPool, mode) {
  if (mode === "invite" || mode === "empty") return `<aside class="card colab-multi-ghost">
    <div class="colab-ghost-row">
      ${icon("cloud")}<b>${mode === "empty" ? "暂未加入他人共享的 Colab 池" : "支持加入多个共享 Colab 池"}</b>
      <span class="sm mut">池主在「邀请成员」里邀请你的账号后，接受邀请就会显示在这里</span>
    </div>
  </aside>`;
  const pid = shellPool?.pool_id || `colab:${shellPool?.owner || ME?.name || "me"}`;
  const own = colabOwnerSteps(pid, shellPool, {isEmptyGuide: true});
  return `<section class="card colab-multi-ghost">
    <div class="colab-ghost-row"><b>接入我的 Colab 池</b></div>
    <div class="colab-ghost-body" data-colab-shell-steps="${esc(pid)}">${colabRenderSteps(own.steps)}</div>
  </section>`;
}

/**
 * 池主实时打勾 4 步上手清单（复用 colabOwnerSteps 与 colabRenderSteps，零新增后端接口，4 步全完自动收起）。
 * @param {any} p
 * @param {Array<{host: any, wc: any, id: string}>} liveEntries
 * @param {number} now
 */
function colabOwnerChecklistSec(p, liveEntries, now) {
  if (!p?.is_owner) return "";
  const sm = colabSupplyMeta(p, now);
  // 正在展示离线风险/抢救/核对等高优告警横幅，或老供给端需直接展示紧凑黄色升级横幅时，不回弹 4 步新手清单
  if (sm.showBanner) return "";
  if (colabProviderUpgradeState(p).needed) return "";
  const pid = p.pool_id;
  const {steps, doneN, allDone} = colabOwnerSteps(pid, p, {liveEntries, isEmptyGuide: false});
  if (allDone) return "";
  return `<div class="colab-onboard-box" data-colab-onboard="${esc(pid)}" data-colab-checklist="owner">
    <div class="chd wrap colab-onboard-hd">
      <b>池主上手进度</b>${helpTip("colab_overview")}<span class="sm mut num">进度 ${doneN} / 4</span>
      <span class="sp"></span>
      <span class="sm mut">全部完成后自动收起</span>
    </div>
    ${colabRenderSteps(steps)}
  </div>`;
}

/**
 * 新入池成员极简 3 步上手清单（跑过首单且目录正常后自动收起，复用就地 Google 邮箱表单与唯一步骤渲染器）。
 * @param {any} p
 * @param {Array<{host: any, wc: any, id: string}>} liveEntries
 */
function colabMemberChecklistSec(p, liveEntries) {
  if (!p || p.is_owner) return "";
  const myDrive = colabMyDriveOf(p);
  const dm = myDrive ? colabDriveShareMeta(myDrive) : null;
  const hasAct = colabMemberHasActivity(p, liveEntries);
  // 跑过首单且无待补邮箱/授权失败，自动收起
  if (hasAct && (!dm || (!dm.needsEmail && dm.state !== "grant_failed"))) return "";
  // 老快照或未登录状态下若既无 myDrive 又已有池用量且无法定位当前用户，避免误弹
  if (!LIVE && !myDrive && !ME?.name) return "";

  const step1Ok = !dm || !dm.needsEmail;
  const step2Ok = dm?.state === "shared";
  const step3Ok = hasAct;
  if (step1Ok && step2Ok && step3Ok) return "";
  const doneN = [step1Ok, step2Ok, step3Ok].filter(Boolean).length;
  const pid = p.pool_id;
  const needFixEmail = dm?.state === "grant_failed" && dm?.errorCode === "recipient_invalid";
  if ((!step1Ok || needFixEmail) && LIVE && ME?.account && typeof accLoad === "function" && (!ACC.at?.googleEmail || ACC.googleEmailUser !== ME.name)) {
    accLoad("googleEmail");
  }

  const s1Desc = step1Ok
    ? "已确认 Google 邮箱入池，当前可直接使用本池算力。"
    : "请先补充本人 Google 邮箱，才能自动创建并共享你的个人云盘目录。";
  const s1Extra = step1Ok
    ? ""
    : `<div class="colab-ob-extra">${colabInlineGoogleEmail(`mem:${pid}`, {forceEdit: true, saveLabel: "保存邮箱", needEmailPid: pid})}</div>`;

  let s2Desc = "等待池主供给端自动共享个人云盘目录（算力可先排队）。";
  let s2Acts = "";
  let s2Extra = "";
  if (dm) {
    if (step2Ok) {
      s2Desc = "个人共享目录已就绪，实验 AI 会自动发现目录并同步结果。";
      if (dm.webViewLink) {
        s2Acts = `<a class="btn mini-btn" href="${esc(dm.webViewLink)}" target="_blank" rel="noopener noreferrer" data-colab-drive-link="${esc(pid)}">打开 Drive ↗</a>`;
      }
    } else if (dm.state === "grant_failed") {
      s2Desc = dm.reason ? `目录共享失败：${dm.reason}` : "目录共享失败，请核对邮箱或联系池主重试。";
      if (needFixEmail) {
        s2Extra = `<div class="colab-ob-extra">${colabInlineGoogleEmail(`mem-fix:${pid}`, {forceEdit: true, saveLabel: "更新邮箱"})}</div>`;
      }
    } else {
      s2Desc = dm.reason ? `${dm.text}（${dm.reason}）` : `${dm.text}，算力排队不受影响。`;
    }
  }
  const s3Desc = step3Ok
    ? "你已在本池提交过实验，后续继续交由实验 AI 排队与取回结果即可。"
    : "复制一句发给实验 AI，即可自动推轻量代码、排队并在结束后取回结果。";
  const s3Acts = step3Ok
    ? ""
    : `<button type="button" class="btn ${step1Ok ? "pri " : ""}mini-btn" data-copy="${esc(colabMemberOnboardPrompt(p))}" data-colab-member-ai="${esc(pid)}">复制给 AI 使用此池</button>`;

  const steps = [
    {n: 1, ok: step1Ok, title: "确认 Google 邮箱入池", desc: esc(s1Desc), acts: "", extra: s1Extra},
    {n: 2, ok: step2Ok, title: "个人共享目录就绪", desc: esc(s2Desc), acts: s2Acts, extra: s2Extra},
    {n: 3, ok: step3Ok, title: "发给实验 AI 跑第一条实验", desc: esc(s3Desc), acts: s3Acts},
  ];
  return `<div class="colab-onboard-box" data-colab-checklist="member" data-colab-mydrive="${esc(pid)}" data-share-state="${esc(dm?.state || "")}">
    <div class="chd wrap colab-onboard-hd">
      <b>成员上手进度</b>${helpTip("colab_invite_drive")}<span class="sm mut num">进度 ${doneN} / 3</span>
      <span class="sp"></span>
      <span class="sm mut">跑过首单自动收起</span>
    </div>
    ${colabRenderSteps(steps)}
  </div>`;
}

/**
 * 池卡顶栏操作区唯一渲染（池主「邀请成员/成员 + 抢卡策略 + 更多 ▾」，设置收进「更多 ▾」；成员「更多 ▾」）。
 * @param {any} p
 */
function colabPoolHeaderActs(p) {
  const shared = colabIsShared(p);
  const pid = p.pool_id;
  if (p.is_owner) {
    const syncing = !!COLAB_SYNCING[pid];
    const canSync = !!(LIVE && ME?.write !== false && p.provider_online && !syncing);
    const liveMem = CED && CED.pid === pid && CED.membersData ? CED : null;
    const pendCnt = liveMem ? (liveMem.pendingInvites || []).length : Number(p.pending_invites_count || 0);
    const revCnt = liveMem ? (liveMem.revocations || []).length : Number(p.revocations_count || 0);
    const memLabel = shared || pendCnt > 0 || revCnt > 0 ? "成员" : "邀请成员";
    const memTip = pendCnt > 0 && revCnt > 0
      ? `有 ${pendCnt} 条待接受邀请、${revCnt} 条撤权记录`
      : pendCnt > 0
        ? `有 ${pendCnt} 条待接受邀请`
        : revCnt > 0
          ? `有 ${revCnt} 条撤权记录`
          : "";
    const memBtn = `<button type="button" class="btn mini-btn" data-drw="${esc(DH.colabEdit(pid, "members"))}"${memTip ? " " + tip(memTip) : ""}>${icon("users")}${memLabel}</button>`;
    const items = [
      {
        label: "设置",
        sub: "订阅、云盘同步与本机供给端",
        ico: "gear",
        drw: DH.colabEdit(pid),
      },
      {
        label: syncing ? "同步中…" : "立即同步余额与会话",
        sub: p.provider_online ? "刷新余额与在线实例列表" : "本机供给端未连入",
        ico: "renew",
        disabled: !canSync,
        attrs: `data-cp-act="sync-provider" data-cpid="${esc(pid)}"`,
      },
      {
        label: "复制给 AI 配好供给端",
        sub: "体检云盘或重装本机供给端",
        ico: "cloud",
        attrs: `data-copy="${esc(colabOwnerOnboardPrompt(pid, p))}"`,
      },
    ];
    const moreBtn = popMenu("colab-pool-more", pid, {label: "更多", cls: "mini-btn", ariaLabel: `${p.label || pid} 更多操作`}, items);
    return `${memBtn}<button type="button" class="btn mini-btn" data-drw="${esc(DH.colabGrab(pid))}">${icon("zap")}抢卡策略</button>${moreBtn}`;
  }
  const canEditW = colabCanManageWeights(p) && shared;
  const myDrive = colabMyDriveOf(p);
  const dm = myDrive ? colabDriveShareMeta(myDrive) : null;
  const setup = colabDriveSetupMeta(p);
  const leaveSpec = colabLeavePoolSpec(p);
  /** @type {Array<Record<string, any>>} */
  const items = [
    {
      label: canEditW ? "编辑权重" : "池详情",
      sub: canEditW ? "调整本池成员调度权重" : "查看成员名单与目录状态",
      ico: canEditW ? "sliders" : "gear",
      drw: DH.colabEdit(pid),
    },
    {label: "抢卡策略", sub: "查看机型顺位与近期记录", ico: "zap", drw: DH.colabGrab(pid)},
  ];
  if (dm?.state === "shared" && setup.autoSyncReady) {
    const pushCmd = `labmon colab drive push ${pid} --project <proj> ./src`;
    items.push({
      label: "复制推代码命令",
      sub: "向个人云盘推送轻量源码",
      ico: "list",
      attrs: `data-copy="${esc(pushCmd)}"`,
    });
  }
  const subPops = [];
  if (leaveSpec) {
    items.push({sep: true}, leaveSpec.menuItem);
    subPops.push(leaveSpec.subPop);
  }
  return popMenu(
    "colab-pool-more",
    pid,
    {label: "更多", cls: "mini-btn", ariaLabel: `${p.label || pid} 更多操作`},
    items,
    {subPops},
  );
}

/**
 * #/colab 主卡自动抢卡进度直显区：
 * - 无活跃抢卡、无冷却等待、无切主冻结时返回空串（零空噪声，池主在池头直接点「自动抢卡」，成员在「更多 ▾」只读查看）；
 * - 有活跃抢卡、冷却等待或切主冻结时展开紧凑面板：目标档位、尝试次数、最近结果/失败原因、冷却倒计时与下次重试时刻；
 * - 池主直接控制（立即试抢 / 暂停 / 恢复 / 取消本次申请 / 解除冻结 / 自动抢卡）；共享成员只读可见，无写按钮。
 * @param {any} p
 * @param {number} now
 */
function colabGrabProgressSec(p, now) {
  const gp = colabGrabProgressOf(p);
  const att = p.grab_attention || null;
  if (!gp.active && !att) return "";
  const inRateLimit = colabGrabInRateLimit(gp, now);
  const ineligSet = _colabIneligibleSet(gp.ineligible_tiers);
  const coolEntries = Object.entries(gp.tier_cool || {}).filter(([tk, until]) => !ineligSet.has(tk) && Number(until) > now);
  const hasRichProgress = (gp.tasks || []).length > 0 || gp.lease_frozen || gp.has_reconcile_block || inRateLimit || coolEntries.length > 0;
  if (!hasRichProgress && att) {
    return `<div class="lanbar${att.tripped ? " bad" : ""} colab-att-bar"><b>${esc(att.title)}</b><span>${esc(colabFriendlyErr(att.msg, "请打开抢卡状态抽屉查看详情并恢复"))}</span><span class="sp"></span><button type="button" class="btn mini-btn pri" data-drw="${esc(DH.colabGrab(p.pool_id))}">查看与恢复</button></div>`;
  }
  const isOwner = !!p.is_owner;
  const canWriteGrab = isOwner && LIVE && ME?.write !== false;
  const busy = !!COLAB_GRAB_BUSY[p.pool_id];
  const nextInfo = colabGrabNextInfo(gp, now, p);
  const hasAtt = !!(att && !att.paused_only) || gp.lease_frozen || gp.has_reconcile_block;
  const hasSessionCap = (gp.tasks || []).some(t => t && t.last_reason === "session_cap");
  const hasWarn = hasAtt || inRateLimit || hasSessionCap || (gp.tasks || []).some(t => ["tripped", "needs_reconcile", "cleanup_failed"].includes(t.status));
  const titleTxt = att?.title || (gp.lease_frozen ? "主备切换已冻结自动申请" : (gp.has_reconcile_block ? "有待核对的 Colab 实例" : (inRateLimit ? "自动抢卡限流冷却中" : "自动抢卡进度")));
  const badgeCls = att?.tripped || gp.lease_frozen || gp.has_reconcile_block || (gp.tasks || []).some(t => ["tripped", "needs_reconcile", "cleanup_failed"].includes(t.status))
    ? "b-bad" : (inRateLimit || hasSessionCap ? "b-warn" : "b-acc");
  const badgeTxt = gp.lease_frozen ? "切主冻结"
    : att?.tripped ? "需恢复"
    : (gp.has_reconcile_block || att?.needs_reconcile) ? "待核对"
    : inRateLimit ? "限流冷却"
    : (hasSessionCap ? "账号并发已满" : `${gp.tasks.length || 1} 项活跃`);
  const targetTxt = colabGrabTargetsText(gp.targets);
  // 首枪就绪也要启用秒钟，保留原文案。抢救窗与无任务的冷却不触发补读。
  const waiting = gp.tasks.some(t => t?.status === "waiting") && p.provider_online !== false;
  const timed = nextInfo?.targetAt || nextInfo?.kind === "immediate";
  const clock = timed ? ` data-cgrab-cd="${esc(String(nextInfo.targetAt ?? 0))}" data-cgrab-lbl="${esc(nextInfo.label)}"${waiting ? " data-cgrab-wait" : ""}` : "";
  const cdHtml = nextInfo
    ? `<span class="colab-grab-cd sm${nextInfo.targetAt ? " num" : ""}"${clock}>${esc(nextInfo.text)}</span>`
    : "";
  const coolHtml = coolEntries.length
    ? `<div class="colab-grab-cool sm mut">档位冷却：${coolEntries.map(([k, u]) => `${esc(colabTierKeyLabel(k))}（剩 ${esc(colabGrabCountdownStr(Number(u) - now))}，${esc(tsHM(Number(u)))} 解除）`).join(" · ")}</div>`
    : "";
  const unfreezeBtn = gp.lease_frozen && canWriteGrab
    ? `<button type="button" class="btn mini-btn pri" data-cp-act="grab-unfreeze" data-cpid="${esc(p.pool_id)}"${busy ? " disabled" : ""}>解除冻结</button>`
    : "";
  const drawerBtn = `<button type="button" class="btn mini-btn" data-drw="${esc(DH.colabGrab(p.pool_id))}">${isOwner ? `${icon("zap")}抢卡策略` : "查看详情"}</button>`;
  const sm = colabSupplyMeta(p, now);
  const actCtx = {
    canManage: canWriteGrab,
    leaseFrozen: gp.lease_frozen,
    providerFrozen: gp.provider_frozen,
    providerStatus: sm.kind === "unconfigured" ? null : gp.provider_status,
    rateLimitUntil: gp.rate_limit_until,
    providerOnline: !!p.provider_online,
    providerReconciled: p.provider_info && Object.prototype.hasOwnProperty.call(p.provider_info, "reconciled") ? !!p.provider_info.reconciled : true,
    busy,
    now,
  };

  const taskRows = (gp.tasks || []).map(t => {
    const stMeta = colabGrabStatusMeta(t.status);
    const reasonMeta = colabGrabReasonMeta(t.last_reason);
    const reasonTag = reasonMeta && t.last_reason === "session_cap"
      ? `<span class="badge ${reasonMeta.cls} tag-sm">${esc(reasonMeta.label)}</span>`
      : "";
    const tTargets = colabGrabTargetsText(t.targets, t.matched_target);
    const tryTxt = t.try_count > 0 ? `第 ${t.try_count} 次尝试` : "等待首次尝试";
    const errRaw = t.last_err || t.last_note || (reasonMeta ? reasonMeta.note : "");
    const noteTxt = colabFriendlyErr(errRaw, "");
    const retryTxt = t.next_retry_at && t.next_retry_at > now
      ? `下次重试 ${tsHM(t.next_retry_at)}`
      : "";
    const actsHtml = colabGrabActionBtns(p.pool_id, t, actCtx, "card");
    const titleItem = t.project && t.job_name ? `${t.project} / ${t.job_name}` : (t.job_name || t.id);
    return `<div class="colab-grab-task" data-cgrab-tid="${esc(t.id)}">
      <div class="colab-grab-task-main">
        <div class="colab-grab-task-top">
          <b>${esc(titleItem)}</b>
          <span class="badge ${stMeta.cls} tag-sm">${esc(stMeta.label)}</span>
          ${reasonTag}
          <span class="sm mut num">${esc(tTargets)}</span>
          <span class="sm mut num">· ${esc(tryTxt)}</span>
          ${retryTxt ? `<span class="sm mut num">· ${esc(retryTxt)}</span>` : ""}
        </div>
        ${noteTxt ? `<div class="colab-grab-task-note sm mut">${esc(noteTxt)}</div>` : ""}
      </div>
      ${actsHtml ? `<div class="colab-grab-task-acts">${actsHtml}</div>` : ""}
    </div>`;
  }).join("");

  const fallbackMsg = !taskRows && att?.msg
    ? `<div class="colab-grab-fallback sm mut">${esc(colabFriendlyErr(att.msg, "请打开抽屉查看详情并恢复"))}</div>`
    : "";
  const roHint = !isOwner ? `<span class="badge b-mute tag-sm">只读进度</span>` : "";

  return `<div class="colab-grab-panel${hasWarn ? " is-warn" : ""}${att?.tripped || gp.lease_frozen ? " is-bad" : ""}" data-colab-grab-panel="${esc(p.pool_id)}">
    <div class="colab-grab-hd">
      <span class="colab-grab-ico">${icon("zap")}</span>
      <b>${esc(titleTxt)}</b>
      ${helpTip("colab_queue_grab")}
      <span class="badge ${badgeCls} tag-sm">${esc(badgeTxt)}</span>
      <span class="badge b-mute tag-sm">${esc(targetTxt)}</span>
      ${roHint}
      ${cdHtml}
      <span class="sp"></span>
      <div class="colab-grab-hd-acts">${unfreezeBtn}${drawerBtn}</div>
    </div>
    ${coolHtml}
    ${taskRows ? `<div class="colab-grab-tasks">${taskRows}</div>` : fallbackMsg}
  </div>`;
}

/**
 * 渲染 #/colab 顶部的「待接受 Colab 池邀请」区块（即使当前无任何可用池也必须可见）。
 * 接受弹窗预填本人已有 Google 邮箱（按需从 GET /api/account/google-email 读取），首次必填，允许顺手修改；拒绝无需邮箱。
 */
function colabInvitationsSec() {
  const list = colabInvitationsList();
  const loadErr = LIVE && COLAB_LIVE.err && !list.length
    ? `<div class="rn-err" style="margin-bottom:10px">${esc(COLAB_LIVE.err)} <button type="button" class="lnk" data-cp-act="inv-reload">重试</button></div>`
    : "";
  if (!list.length) return loadErr;
  const canAct = !LIVE || !!ME?.account;
  const knownGe = typeof accGoogleEmail === "function" ? accGoogleEmail() : "";
  const rows = list.map(inv => {
    const iid = String(inv.invite_id || "");
    const pid = String(inv.pool_id || "");
    const lbl = String(inv.label || pid);
    const busy = COLAB_LIVE.busyKey === iid;
    const accOpen = popIs("colab-inv-accept", iid);
    const draftGe = accOpen
      ? (POP.touched ? String(POP.draft?.ge ?? "") : String(POP.draft?.ge || knownGe || ""))
      : knownGe;
    const accBtn = `<button type="button" class="btn mini-btn pri" data-cp-act="inv-accept-open" data-cpid="${esc(pid)}" data-iid="${esc(iid)}" aria-haspopup="dialog" aria-expanded="${accOpen}"${!canAct || busy ? " disabled" : ""}${!canAct ? ` ${tip("请使用本人账号在浏览器登录后接受邀请")}` : ""}>接受邀请</button>`;
    const accForm = accOpen ? `<div class="aform acc-pop-form colab-inv-form" data-cbinvf="accept" data-cpid="${esc(pid)}" data-iid="${esc(iid)}">
      <b>确认加入 ${esc(lbl)}</b>
      <label>Google 邮箱（必填）<input class="ain" id="cbinv-ge" type="email" data-pop-field="ge" value="${esc(draftGe)}" placeholder="输入接收个人目录共享的 Google 邮箱" autocomplete="email" required></label>
      <div class="sm mut">加入后立即获得算力使用资格，池主供给端会自动创建并共享你的个人 Drive 目录；此处修改邮箱也会同步更新你已加入的其他 Colab 池。</div>
      ${POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}
      <div class="pop-b"><button type="button" class="btn pri" data-cp-act="inv-accept-go" data-cpid="${esc(pid)}" data-iid="${esc(iid)}" ${busy ? "disabled" : ""}>${busy ? "提交中…" : "确认加入"}</button>${popX}</div>
    </div>` : "";
    const accPop = popConfirm(accBtn, accOpen, accForm, null, true);
    const decPop = canAct
      ? colabConfirmBtn(
          JSON.stringify(["inv-decline", pid, iid]),
          `data-cp-act="inv-decline" data-cpid="${esc(pid)}" data-iid="${esc(iid)}"${busy ? " disabled" : ""}`,
          "拒绝",
          `拒绝加入 ${lbl}（${pid}）后，该邀请将被移除；之后如需加入可请池主重新邀请。`,
          "btn mini-btn",
        )
      : `<button type="button" class="btn mini-btn" disabled ${tip("请使用本人账号在浏览器登录后拒绝邀请")}>拒绝</button>`;
    return `<div class="colab-inv-row" data-colab-invite="${esc(iid)}" data-colab-invite-pool="${esc(pid)}">
      <div class="colab-inv-main">
        <div class="colab-inv-top">
          <b>${esc(lbl)}</b>
          <code class="sm">${esc(pid)}</code>
          <span class="badge b-acc tag-sm">待接受</span>
        </div>
        <div class="sm mut">邀请于 ${inv.invited_at ? esc(tsNear(inv.invited_at)) : "刚刚"} · 确认 Google 邮箱后即可投单并自动共享个人 Drive 目录</div>
      </div>
      <div class="colab-inv-acts">${accPop}${decPop}</div>
    </div>`;
  }).join("");
  return `${loadErr}<section class="card colab-inv-sec" data-colab-inv-sec="1" data-colab-invitations="${list.length}">
    <div class="chd wrap"><b>待接受的 Colab 池邀请</b>${helpTip("colab_invite_drive")}<span class="badge b-acc num">${list.length}</span><span class="sp"></span><span class="sm mut">确认前不开通算力，也不共享目录</span></div>
    <div class="colab-inv-list">${rows}</div>
  </section>`;
}

/**
 * 渲染非池主成员的本人 Drive 目录共享状态条（健康态极简零多余主按钮，仅异常/待补邮箱浮现 1 个主动作）。
 * @param {any} p
 */
function colabMyDriveStrip(p) {
  if (!p || p.is_owner) return "";
  const myDrive = colabMyDriveOf(p);
  if (!myDrive) return "";
  const dm = colabDriveShareMeta(myDrive);
  const setup = colabDriveSetupMeta(p);
  const bCls = `b-${dm.level}`;
  const reasonHtml = dm.reason && !dm.externalAccess ? `<span class="sm mut">· ${esc(dm.reason)}</span>` : "";
  let descTxt = dm.text;
  let actHtml = "";
  if (dm.state === "shared") {
    descTxt = setup.autoSyncReady
      ? "个人云盘已就绪，跑完后可在任务行一键复制给 AI 取回结果"
      : "个人云盘已共享，实验 AI 会自动发现你的目录";
    if (dm.webViewLink) {
      actHtml = `<a class="btn mini-btn" href="${esc(dm.webViewLink)}" target="_blank" rel="noopener noreferrer" data-colab-drive-link="${esc(p.pool_id)}">打开 Drive ↗</a>`;
    }
  } else if (dm.needsEmail) {
    actHtml = colabInlineGoogleEmail(`strip:${p.pool_id}`, {forceEdit: true, saveLabel: "保存邮箱", needEmailPid: p.pool_id});
  } else if (dm.state === "grant_failed" && dm.errorCode === "recipient_invalid") {
    actHtml = colabInlineGoogleEmail(`strip-fix:${p.pool_id}`, {forceEdit: true, saveLabel: "更新邮箱"});
  }
  return `<div class="colab-mydrive-bar is-${dm.level}" data-colab-mydrive="${esc(p.pool_id)}" data-share-state="${esc(dm.state)}">
    <span class="colab-strip-lbl is-${dm.level} sm">${esc(dm.badge)}</span>
    ${helpTip("colab_auto_sync")}
    <span class="sm mut">${esc(descTxt)}</span>
    ${reasonHtml}
    <span class="sp"></span>
    ${actHtml ? `<span class="colab-mydrive-acts">${actHtml}</span>` : ""}
  </div>`;
}

const COLAB_CLI_UPGRADE_CMD = "pip install -U google-colab-cli";

/**
 * 仅池主可见的本机 google-colab-cli 版本温和升级提示元数据（唯一实现；非池主一律返回 null，绝不计入侧边栏红点）。
 * @param {any} pool
 * @returns {{kind: "outdated" | "update", level: "warn" | "acc", badge: string, text: string, cmd: string, tip: string} | null}
 */
function colabCliVersionMeta(pool) {
  if (!pool?.is_owner) return null;
  const cli = pool?.provider_info?.colab_cli || pool?.provider?.colab_cli || null;
  if (!cli || typeof cli !== "object") return null;
  const version = typeof cli.version === "string" ? cli.version.trim() : "";
  const latest = typeof cli.latest === "string" ? cli.latest.trim() : "";
  const minVersion = typeof cli.min_version === "string" && cli.min_version.trim() ? cli.min_version.trim() : "0.8.0";
  const outdated = !!cli.outdated;
  const updateAvailable = !!cli.update_available && !!latest;
  if (!outdated && !updateAvailable) return null;
  const tipTxt = "不会自动静默升级第三方 CLI；若通过 pipx 安装，请运行 pipx upgrade google-colab-cli";
  if (outdated) {
    const verPart = version
      ? (latest ? `当前 ${version}，最低要求 ${minVersion}，已有新版 ${latest}` : `当前 ${version}，最低要求 ${minVersion}`)
      : `最低要求 ${minVersion}`;
    return {
      kind: "outdated",
      level: "warn",
      badge: "CLI 建议升级",
      text: `本机 google-colab-cli 版本过旧（${verPart}），建议在本机升级`,
      cmd: COLAB_CLI_UPGRADE_CMD,
      tip: tipTxt,
    };
  }
  const verPart = version ? `${version} → ${latest}` : latest;
  return {
    kind: "update",
    level: "acc",
    badge: "CLI 有新版",
    text: `检测到本机 google-colab-cli 新版（${verPart}），可按需升级`,
    cmd: COLAB_CLI_UPGRADE_CMD,
    tip: tipTxt,
  };
}

/**
 * 仅池主可见的温和非告警 CLI 升级提示条（池主主卡与设置抽屉共用，复用 .colab-mydrive-bar 与 data-copy）。
 * @param {any} pool
 */
function colabCliVersionStrip(pool) {
  const meta = colabCliVersionMeta(pool);
  if (!meta) return "";
  return `<div class="colab-mydrive-bar colab-cli-hint is-${meta.level}" data-colab-cli-hint="${esc(pool.pool_id)}" data-cli-kind="${esc(meta.kind)}">
    <span class="colab-strip-lbl is-${meta.level} sm">${esc(meta.badge)}</span>
    <span class="sm mut colab-cli-hint-txt">${esc(meta.text)}</span>
    <span class="sp"></span>
    <span class="colab-cli-hint-acts">
      <code class="sm">${esc(meta.cmd)}</code>
      <button type="button" class="btn mini-btn" data-copy="${esc(meta.cmd)}" ${tip(meta.tip)}>复制升级命令</button>
    </span>
  </div>`;
}

/**
 * 池主旧版供给端待升级醒目黄色操作横幅（无论供给端当前是否在线均展示，复用 .colab-supply-banner.is-warn 与 AI/手动升级入口）。
 * 非池主成员与从未接入供给端的新池一律返回空串。
 * @param {any} p
 * @param {ReturnType<typeof colabDriveSetupMeta>} [ds]
 */
function colabProviderUpgradeBanner(p, ds = colabDriveSetupMeta(p)) {
  if (!p?.is_owner) return "";
  const up = colabProviderUpgradeState(p, ds);
  if (!up.needed) return "";
  const aiPrompt = colabOwnerDrivePrompt(p.pool_id, p);
  const featTxt = up.driveUpgrade && up.guardUpgrade
    ? "自动目录共享、三段同步与离线兜底保护"
    : up.driveUpgrade
      ? "自动目录共享与云盘三段同步"
      : "按需防休眠与断网兜底保护";
  const offNote = up.online ? "；算力排队不受影响。" : "，升级重装后守护将自动重连上线；算力排队不受影响。";
  const msgTxt = `当前本机供给端版本较旧，请升级命令行并重装常驻守护以启用${featTxt}${offNote}`;
  return `<div class="colab-supply-banner is-warn colab-upgrade-banner" data-colab-upgrade-banner="${esc(p.pool_id)}">
    <div class="colab-supply-hd">
      <b>本机供给端版本较旧，需要升级</b>
      <span class="badge b-warn tag-sm">待升级供给端</span>
      ${helpTip("colab_auto_sync")}
      <span class="sp"></span>
      <button type="button" class="btn mini-btn pri" data-copy="${esc(aiPrompt)}" data-colab-upgrade-ai="${esc(p.pool_id)}">复制给 AI 自动升级</button>
    </div>
    <div class="colab-supply-msg sm">${esc(msgTxt)}</div>
    ${colabDriveManualFold(p.pool_id, {...ds, upgradeRequired: true}, {cls: "colab-manual-inline", summary: "不用 AI，手动升级命令"})}
  </div>`;
}

/**
 * 池主本机供给端在线但云盘共享或自动同步尚未就绪时的紧凑提示条（AI 提示词优先 + 折叠手动命令，不影响算力排队）。
 * @param {any} p
 */
function colabDriveSetupStrip(p) {
  if (!p?.is_owner || !p.provider_online) return "";
  const ds = colabDriveSetupMeta(p);
  if (colabProviderUpgradeState(p, ds).needed) return "";
  if (!ds.known || ds.autoSyncReady) return "";
  if (ds.ready && ds.syncProtocol !== 1) return "";
  const aiPrompt = colabOwnerDrivePrompt(p.pool_id, p);
  const isSyncOnly = ds.ready && ds.syncProtocol === 1 && !ds.autoSyncReady;
  const badge = isSyncOnly ? "自动同步待配置" : ds.badge;
  const level = isSyncOnly ? "warn" : ds.level;
  const setupCode = isSyncOnly ? "sync_not_ready" : ds.code;
  const desc = isSyncOnly
    ? "本机目录共享已就绪；运行 labmon colab drive-login 完成 Drive 授权后即可开启全自动同步"
    : ds.label;
  return `<div class="colab-mydrive-bar colab-drive-setup-bar is-${level}" data-colab-drive-setup="${esc(p.pool_id)}" data-setup-code="${esc(setupCode)}">
    <div class="colab-drive-setup-top">
      <span class="colab-strip-lbl is-${level} sm">${esc(badge)}</span>
      ${helpTip("colab_auto_sync")}
      <span class="sm mut">${esc(desc)} · 算力排队不受影响</span>
      <span class="sp"></span>
      <span class="colab-mydrive-acts"><button type="button" class="btn mini-btn pri" data-copy="${esc(aiPrompt)}" data-colab-drive-ai="${esc(p.pool_id)}">复制给 AI 自动处理</button></span>
    </div>
    ${colabDriveManualFold(p.pool_id, ds, {cls: "colab-manual-inline"})}
  </div>`;
}

/**
 * 构造非池主正式成员的「退出该池」操作规格（主卡「更多 ▾」与详情抽屉共用）。
 * @param {any} p
 */
function colabLeavePoolSpec(p) {
  if (!p || p.is_owner) return null;
  const canLeave = !LIVE || !!ME?.account;
  const popKey = JSON.stringify(["leave-pool", p.pool_id]);
  const attrs = `data-cp-act="leave-pool" data-cpid="${esc(p.pool_id)}"`;
  const impact = `退出 ${p.label || p.pool_id} 后，将立即取消本池算力使用资格与待跑任务，并由供给端自动撤销你的托管 Drive 目录权限；历史结果文件会保留。`;
  return {
    popKey,
    canLeave,
    attrs,
    impact,
    menuItem: {
      label: "退出该池",
      sub: "立即取消算力资格并自动撤权，保留历史文件",
      ico: "x",
      danger: true,
      disabled: !canLeave,
      attrs,
      tip: canLeave ? impact : "请使用本人账号在浏览器登录后退出该池",
    },
    subPop: {
      open: popIs("colab", popKey),
      keep: false,
      body: () => `<b>退出 ${esc(p.label || p.pool_id)}？</b><div class="rn-note">${esc(impact)}</div>`,
      go: () => `<button type="button" class="btn pri dz" ${attrs} data-cp-yes="1">确认退出该池</button>`,
    },
  };
}

/**
 * 单张 Colab 池主卡（1:1 复刻新版算力池 .card.pool-card）。
 * @param {any} p
 * @param {Map<string, any>} hostsById
 * @param {number} now
 */
function colabPoolCard(p, hostsById, now) {
  const shared = colabIsShared(p);
  const liveEntries = colabPoolLiveEntries(p, hostsById);
  const effCap = colabEffectiveCap(p);
  const capInfo = colabConcurrencySummary(p, now);
  const runSlots = liveEntries.filter(x => (x.host && jobsOf(x.host).length > 0) || ["busy", "running", "start_pending"].includes(x.wc?.state || "")).length;
  const warmIdleSlots = Math.max(0, liveEntries.length - runSlots);
  const grabSub = Number(p.grab_summary?.submitting || 0);
  const extCnt = (p.adoptable_sessions || []).length;
  const barDenom = Math.max(effCap, runSlots + warmIdleSlots + grabSub + extCnt, 1);
  const segs = [];
  if (runSlots > 0) segs.push({w: 100 * runSlots / barDenom, bg: "var(--accent)", tip: `运行中：${runSlots} 项任务`});
  if (warmIdleSlots > 0) segs.push({w: 100 * warmIdleSlots / barDenom, bg: "var(--ok)", op: 0.65, tip: `热卡待命：${warmIdleSlots} 台`});
  if (grabSub > 0) segs.push({w: 100 * grabSub / barDenom, bg: "var(--warn)", tip: `正在申请实例：${grabSub}`});
  if (extCnt > 0) segs.push({w: 100 * extCnt / barDenom, bg: "var(--muted)", cls: "hatch", tip: `外部手工会话：${extCnt} 台（可一键收编）`});
  const slimBarHtml = `<div class="pool-slim-bar">${segBar(segs, {cls: "bar sm"})}</div>`;

  const modeTxt = shared ? `多人共享 · ${p.members.length} 人` : "单人池";
  const driveSetup = colabDriveSetupMeta(p);
  const upgradeSt = colabProviderUpgradeState(p, driveSetup);
  const ownerUpgradeTop = !!p.is_owner && upgradeSt.needed;
  const driveNeedsTop = !!p.is_owner && (ownerUpgradeTop || (driveSetup.known && !driveSetup.ready));
  // 顶栏严格仅留 1 个最关键标识（池主待升级/未就绪云盘优先；普通成员/非池主管理员不展示不可操作的技术黄标，安静展示池类型）
  const topKeyTag = ownerUpgradeTop
    ? `<span class="badge b-warn tag-sm" data-colab-drive-badge="${esc(p.pool_id)}" ${tip(driveSetup.upgradeRequired ? driveSetup.label : "本机供给端版本较旧，建议升级以启用按需防休眠与断网兜底保护")}>待升级供给端</span>`
    : driveNeedsTop
      ? `<span class="badge b-${driveSetup.level} tag-sm" data-colab-drive-badge="${esc(p.pool_id)}" ${tip(driveSetup.label)}>${esc(driveSetup.badge)}</span>`
      : `<span class="badge ${shared ? "b-acc" : "b-mute"} tag-sm">${esc(modeTxt)}</span>`;
  const gpuOrder = colabGrabProgressOf(p).targets;
  const stale = colabSyncStale(
    {updated: p.updated, sync_stale: p.sync_stale, rate: p.rate, active: p.active},
    {managed: !p._legacy_fallback, isOwner: !!p.is_owner, providerOnline: !!p.provider_online},
  );
  // 分角色实时分步上手清单（全完/跑过首单自动收起；展示时合并云盘与供给引导，杜绝重复条与双蓝色主按钮）
  const checklistHtml = p.is_owner
    ? colabOwnerChecklistSec(p, liveEntries, now)
    : colabMemberChecklistSec(p, liveEntries);
  const topActsHtml = colabPoolHeaderActs(p);

  const sm = colabSupplyMeta(p, now);
  const exp = colabExpireFor({expire_at: p.expire_at, effective_expire_at: p.effective_expire_at, lots: p.lots, next_lot: p.next_lot, pre_open: p.pre_open}, now);
  const capCls = capInfo.tone === "warn" ? " is-warn" : capInfo.tone === "acc" ? " is-acc" : "";
  // 卡头副行仅留卡内未重复的高价值元信息与高优警示；常规远期到期日与 CU 余额/速率只在卡内 CU 摘要行唯一展示
  const subParts = [];
  if (driveNeedsTop) subParts.push(esc(modeTxt));
  else if (!p.is_owner && upgradeSt.needed) {
    subParts.push(`<span class="colab-sub-status is-mute">池主供给端待升级（不影响算力排队）</span>`);
  } else if (!p.is_owner && driveSetup.known && !driveSetup.ready) {
    subParts.push(`<span class="colab-sub-status is-mute">云盘共享待池主配置</span>`);
  } else if (driveSetup.known) {
    subParts.push(`<span class="colab-sub-status is-${driveSetup.level}" data-colab-drive-badge="${esc(p.pool_id)}" ${tip(driveSetup.label)}>${esc(driveSetup.badge)}</span>`);
  }
  subParts.push(`<span class="colab-cap-hint${capCls}" data-colab-cap="${esc(p.pool_id)}" ${tip(capInfo.tip)}>${esc(capInfo.text)}</span>`);
  if (gpuOrder.length) subParts.push(esc(colabGrabTargetsText(gpuOrder)));
  if (shared) subParts.push(`成员：${p.members.map(esc).join("、")}`);
  if (sm.kind !== "ok") subParts.push(esc(sm.label));
  else if (sm.sessionHint) subParts.push(esc(sm.sessionHint));
  if (sm.upgradeHint && p.is_owner && !ownerUpgradeTop) subParts.push(`<span class="colab-exp-warn">${esc(sm.upgradeHint)}</span>`);
  if (stale) {
    subParts.push(
      !p.is_owner
        ? "余额数据已过时（等待池主供给端同步）"
        : p._legacy_fallback
          ? `数据已过时 · 运行 <code>labmon colab sync</code> 刷新`
          : (p.provider_online ? "余额数据已过时" : "余额数据已过时 · 恢复本机供给端后自动刷新"),
    );
  }
  if (exp && (exp.level === "warn" || exp.level === "bad")) {
    subParts.push(`<span class="colab-exp-${esc(exp.level)}">${esc(exp.text)}</span>`);
  }
  const subHtml = `<div class="pool-top-sub colab-pool-sub sm mut">${subParts.join(" · ")}</div>`;

  // 供给健康 / 离线冻结 / 结果抢救高优横幅，以及池主旧版供给端黄色操作横幅（绝不被新手清单吞掉）
  const supplyBannerHtml = colabSupplyBanner(p, now, {surface: "card"});
  const upgradeBannerHtml = p.is_owner ? colabProviderUpgradeBanner(p, driveSetup) : "";
  const driveStripHtml = checklistHtml
    ? ""
    : (p.is_owner ? colabDriveSetupStrip(p) : colabMyDriveStrip(p));
  const cliHintHtml = p.is_owner ? colabCliVersionStrip(p) : "";

  // 自动抢卡进度直显面板（无活跃抢卡/冷却/冻结时不渲染，零空噪声）
  const grabPanelHtml = colabGrabProgressSec(p, now);

  const leftBodyHtml = colabMemberSec(p, liveEntries) + colabCompactResBars(p, liveEntries, now);
  const rightHistHtml = colabHistPanel(p);
  const bottomHtml = colabQueueSec(p, hostsById)
    + colabRacksSec(p, liveEntries, now)
    + colabPoolDriveStrip(p)
    + colabCuFoldSec(p, now);

  return `<div class="card pool-card colab-pool-card" data-colab-pool="${esc(p.pool_id)}">
    <div class="pool-top">
      <div class="chd wrap pool-top-hd">
        <span class="pool-top-l"><b>${esc(p.label)}</b>${helpTip("colab_overview")}${copyIdCode(p.pool_id, "sm")}${topKeyTag}</span>
        <span class="pool-top-r"><span class="colab-top-acts">${topActsHtml}</span></span>
      </div>
      ${subHtml}
      ${slimBarHtml}
    </div>
    ${supplyBannerHtml}
    ${upgradeBannerHtml}
    ${driveStripHtml}
    ${cliHintHtml}
    ${grabPanelHtml}
    ${checklistHtml}
    <div class="pool-ws-grid">
      <div class="pool-ws-left">${leftBodyHtml}</div>
      <div class="pool-ws-right">${rightHistHtml}</div>
    </div>
    <div class="pool-bottom">${bottomHtml}</div>
  </div>`;
}

// 顶栏计数与池卡共用同一份已激活池列表，按池主身份分组。
function colabPageModel() {
  /** @type {Map<string, any>} */
  const hostsById = new Map();
  for (const h of D.hosts || []) hostsById.set(h.id, h);
  const realPools = [];
  let shellPool = null;
  for (const p of colabPoolsList()) {
    if (colabIsUnactivatedShell(p, colabPoolLiveEntries(p, hostsById))) shellPool = p;
    else realPools.push(p);
  }
  return {hostsById, realPools, shellPool, mine: realPools.filter(p => p.is_owner), sharedByOthers: realPools.filter(p => !p.is_owner)};
}

/** 唯一 Colab 池当前选项卡解析：默认落「我的池」，未开通个人池但有共享池时自动落「共享池」。 */
function colabPageTab(r = route(), model = colabPageModel()) {
  if (r?.tab === "mine" || r?.tab === "shared") return r.tab;
  return !model.mine.length && model.sharedByOthers.length ? "shared" : "mine";
}

/** 构造 Colab 池顶部单选切换条（复用 entitySwitcher 与 colabSupplyMeta，≥ 2 个池时展示）。 */
function colabMultiSwitcher(realPools, activeId, tab, hostsById, now = (D?.generated || Date.now() / 1000)) {
  if (realPools.length < 2) return "";
  const totSlots = realPools.reduce((a, p) => a + colabPoolLiveEntries(p, hostsById).length, 0);
  const totMax = realPools.reduce((a, p) => a + colabEffectiveCap(p), 0);
  const totQ = realPools.reduce((a, p) => a + (p.waiting_total ?? p.job_counts?.queued ?? 0), 0);
  const totBal = realPools.reduce((a, p) => a + (typeof p.balance === "number" ? p.balance : 0), 0);
  const headHtml = `<b>共 ${realPools.length} 个 Colab 池</b>${helpTip("colab_overview")}`
    + `<span class="mut">·</span><span>活跃 <b>${totSlots}/${totMax}</b> 张</span>`
    + `<span class="mut">·</span><span>排队 <b>${totQ}</b></span>`
    + `<span class="mut">·</span><span>余额合计 <b>${g1(totBal)} CU</b></span>`;
  const supplyShort = {
    rescuing: "结果抢救中",
    release_unconfirmed: "释放待确认",
    offline_risk: "离线 · 计费风险",
    lease_frozen: "切主冻结",
    reconciling: "核对中",
    offline_frozen: "离线",
    offline_member: "离线",
    offline: "离线",
    stale: "连接异常",
  };
  const items = realPools.map(p => {
    const liveN = colabPoolLiveEntries(p, hostsById).length;
    const effCap = colabEffectiveCap(p);
    const qN = p.waiting_total ?? p.job_counts?.queued ?? 0;
    const sm = colabSupplyMeta(p, now);
    const hasBal = typeof p.balance === "number" && Number.isFinite(p.balance);
    const balTxt = hasBal ? `${p.balance >= 10 ? Math.round(p.balance) : g1(p.balance)} CU` : "";
    /** @type {"ok"|"warn"|"bad"|"off"|"acc"} */
    let dot = "ok";
    if (sm.level === "bad" || (p.grab_attention && !p.grab_attention.paused_only)) dot = "bad";
    else if (sm.level === "warn" || p.grab_attention?.paused_only) dot = "warn";
    else if (sm.kind !== "ok") dot = liveN > 0 ? "warn" : "off";
    else if (qN > 0 && liveN >= effCap) dot = "warn";
    let meta = "";
    if (sm.kind !== "ok") {
      meta = (Object.prototype.hasOwnProperty.call(supplyShort, sm.kind) ? supplyShort[sm.kind] : "") || sm.label || "离线";
    } else {
      const busy = liveN > 0 || qN > 0 ? `${liveN}卡${qN > 0 ? ` ${qN}等` : ""}` : "";
      meta = [busy, balTxt].filter(Boolean).join(" · ") || "空闲";
    }
    const lbl = p.label || p.pool_id;
    const tipParts = [sm.kind !== "ok" ? sm.label : "", `活跃 ${liveN}/${effCap} 张`, `排队 ${qN}`, hasBal ? `余额 ${g1(p.balance)} CU` : ""].filter(Boolean);
    return {
      id: p.pool_id,
      label: lbl,
      href: `#/colab/${tab}/${encodeURIComponent(p.pool_id)}`,
      dot,
      meta,
      tip: `${lbl}：${tipParts.join("，")}`,
    };
  });
  return entitySwitcher({ariaLabel: "切换 Colab 池", headHtml, items, activeId});
}

function colabPage(model = colabPageModel()) {
  colabHistClear();
  if (LIVE && ME?.name) colabEnsureLive(false);
  const now = D.generated || Date.now() / 1000;
  const {hostsById, shellPool, mine, sharedByOthers} = model;
  const r = route();
  const curDrw = r.drw;
  const tab = colabPageTab(r, model);
  const realPools = tab === "shared" ? sharedByOthers : mine;
  const hideBgMsg = (curDrw?.k === "colabedit" && !!(CED?.note || CED?.err))
    || (curDrw?.k === "colabgrab" && !!(CGRAB?.note || CGRAB?.err));
  const msg = CMSG && !hideBgMsg ? `<div class="rn-state" style="margin-bottom:12px">${esc(CMSG)}</div>` : "";
  const invSec = colabInvitationsSec();
  const oauthAdminSec = colabDriveOauthAdminBar();
  let s = msg + invSec + oauthAdminSec;
  if (!realPools.length) {
    colabGrabClockStop();
    if (tab === "shared") return s + colabMultiPoolGhostCard(null, "empty");
    if (sharedByOthers.length) return s + colabMultiPoolGhostCard(shellPool, "mine");
    if (LIVE && ME?.account && typeof accLoad === "function" && (!ACC.at?.googleEmail || ACC.googleEmailUser !== ME.name)) {
      accLoad("googleEmail");
    }
    const owner = shellPool?.owner || ME?.name || "me";
    const pid = shellPool?.pool_id || `colab:${owner}`;
    return s + colabEmptyGuide(pid, shellPool);
  }
  if (realPools.some(p => !!p?.is_owner && colabIsShared(p))) {
    s += pushRecommendBanner({
      scene: "colab_shared_owner",
      reason: "你开启了多人共享 Colab 池；配置手机推送后，供给端离线、实例异常释卡或抢卡需人工恢复时会第一时间通知你。",
    });
  }
  const cur = pickEntityItem(realPools, r.item, p => p.pool_id);
  s += colabMultiSwitcher(realPools, cur.pool_id, tab, hostsById, now);
  s += colabPoolCard(cur, hostsById, now);
  if (tab === "shared") s += colabMultiPoolGhostCard(null, "invite");
  if (LIVE) setTimeout(colabGrabClockSync, 0);
  return s;
}

/* ---------- 工作台全站统一「任务实时日志」右侧抽屉（#/log-tail?...） ---------- */
/** @type {{key: string, q: any, loading: boolean, data: any, err: string | null, autoScroll: boolean, fetchedAt: number | null, reqId: number, _ac?: AbortController | null} | null} */
let WLT = null;
function logTailLeave() {
  logTailAbort(WLT);
  WLT = null;
}
/** @param {Record<string, any>} q */
function logTailOpenHash(q) {
  const n = logTailNorm(q);
  const p = logTailParams(n);
  if (n.artifact_dir) p.set("artifact_dir", n.artifact_dir);
  return DH.logtail(p.toString());
}
async function logTailRefreshWork() {
  if (!WLT) return;
  const st = WLT;
  await logTailRefresh(st, () => WLT === st, () => render(false));
}
/** @param {string} rawQuery */
function logTailDrawer(rawQuery) {
  const qs = Object.fromEntries(new URLSearchParams(rawQuery || ""));
  const q = logTailNorm(qs);
  const key = logTailKey(q);
  if (!WLT || WLT.key !== key) {
    logTailAbort(WLT);
    WLT = {key, q, loading: true, data: null, err: null, autoScroll: true, fetchedAt: null, reqId: 0, _ac: null};
    const opened = WLT;
    Promise.resolve().then(() => { if (WLT === opened) logTailRefreshWork(); });
  }
  const sub = `${q.project || "项目"} · ${q.host || "算力"}`;
  return dHead(`<span class="fav">${logTermIcon()}</span>`, `任务日志 · ${esc(q.job || "—")}`, esc(sub))
    + `<div class="db"><section class="card">${logTailRenderBody(WLT)}</section></div>`
    + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>关闭</button></div></footer>`;
}

/* ---------- 「编辑 Colab 池 / 成员与邀请」右侧抽屉（#/colab/edit/<pool_id> 与 #/colab/edit/<pool_id>/members） ---------- */
/** @type {any} */
let CED = null;
function colabEditLeave() { CED = null; }
/**
 * @param {string} pid
 * @param {string} [section]
 */
function colabEditInit(pid, section = "") {
  const mode = section === "members" ? "members" : "settings";
  const existing = colabPoolsList().find(x => x.pool_id === pid);
  const p = existing || {
    pool_id: pid, owner: pid.replace(/^colab:/, ""), label: `${pid.replace(/^colab:/, "")} 的 Colab 池`,
    members: [pid.replace(/^colab:/, "")], is_owner: true,
    concurrency_mode: "auto", max_concurrent: 5, effective_cap: 5,
    detected_cap: null, detected_cap_at: null, next_probe_at: null,
    default_timeout_min: 360, default_max_cu: null, idle_release_s: 300, require_drive_sync: false,
    subscription: null, expire_at: null, pre_open: true, provider_online: false, provider_info: null,
    member_weights: {}, member_cu_7d: {},
  };
  const owner = String(p.owner || pid.replace(/^colab:/, ""));
  const ownerLow = owner.toLowerCase();
  const extraMems = (p.members || []).filter(m => String(m).toLowerCase() !== ownerLow);
  const allMems = [owner, ...extraMems];
  // 表单权重统一按小写账号作键（与候选排除、成员列表一致），避免大小写变体丢失自定义权重
  /** @type {Record<string, string>} */
  const initWeights = {};
  /** @type {Record<string, number>} */
  const origWeights = {};
  for (const m of allMems) {
    const w = colabMemberLookup(p.member_weights, m, 1);
    const cleanW = w > 0 && w <= 1000 ? +(w.toFixed(3)) : 1;
    initWeights[m.toLowerCase()] = colabWeightText(cleanW);
    if (Math.abs(cleanW - 1) >= 1e-9) origWeights[m.toLowerCase()] = cleanW;
  }
  const sub = p.subscription || {};
  const effDriveSync = colabPoolRequiresDriveSync(p);
  const rawExpStr = typeof p.expire_at === "string" && /^\d{4}-\d{2}-\d{2}$/.test(p.expire_at.trim()) ? p.expire_at.trim() : "";
  const initMode = p.concurrency_mode === "auto" ? "auto" : "manual";
  const initForm = {
    label: String(p.label || ""),
    concurrency_mode: initMode,
    pack_policy: p.pack_policy ?? COLAB_POOL_DEFAULTS.pack_policy,
    max_concurrent: String(p.max_concurrent ?? (initMode === "auto" ? 5 : 1)),
    default_timeout_min: String(p.default_timeout_min ?? 360),
    min_balance_cu: String(p.min_balance_cu ?? ""),
    member_cu_limit: String(p.member_cu_limit ?? ""),
    default_max_cu: p.default_max_cu != null ? String(p.default_max_cu) : "",
    idle_release_s: String(p.idle_release_s ?? 300),
    require_drive_sync: effDriveSync,
    weights: initWeights,
    expire_at: rawExpStr,
    sub_grant_day: sub.grant_day != null ? String(sub.grant_day) : "",
    sub_monthly_cu: sub.monthly_cu != null ? String(sub.monthly_cu) : "",
    sub_start_date: String(sub.start_date || ""),
  };
  const preMembers = D?._colab_members?.[pid] || null;
  const isOwner = !!p.is_owner;
  const canManageW = colabCanManageWeights(p);
  const needMembers = mode === "members" || !isOwner;
  const needHost = mode === "settings";
  const initActive = Array.isArray(preMembers?.active)
    ? preMembers.active.filter(m => m && m.role !== "owner" && String(m.user || "").toLowerCase() !== ownerLow).map(m => String(m.user))
    : [...extraMems];
  CED = {
    pid,
    mode,
    owner,
    wasOwner: isOwner,
    wasCanManageWeights: canManageW,
    busy: false,
    err: null,
    note: null,
    advOpen: false,
    pickQ: "",
    tokenOnce: null,
    hostView: null,
    hostLoading: LIVE && needHost,
    activeMembers: initActive,
    pendingInvites: Array.isArray(preMembers?.pending) ? [...preMembers.pending] : [],
    revocations: Array.isArray(preMembers?.revocations) ? [...preMembers.revocations] : [],
    inviteDraft: [],
    membersData: preMembers,
    membersLoading: LIVE && !!ME?.account && (isOwner || canManageW) && needMembers && !preMembers,
    membersErr: null,
    membersReqId: 0,
    memberBusy: {},
    origWeights,
    origForm: {...initForm, weights: {...initWeights}},
    form: initForm,
  };
  if (LIVE && isOwner && mode === "members") extCandsNeed();
  if (LIVE && needHost) colabLoadHostView(CED);
  if (LIVE && ME?.account && (isOwner || canManageW) && needMembers) colabLoadMembers(CED);
}
async function colabLoadHostView(st) {
  try {
    const r = await api(colabPoolApi(st.pid, "/host"), {cache: "no-store"});
    const j = await r.json();
    if (CED !== st) return;
    if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
    st.hostView = j;
  } catch (e) {
    st.err = colabFriendlyErr(e.message, "读取抢卡档位失败，请重新打开抽屉");
  }
  if (CED === st) { st.hostLoading = false; render(false); }
}

/** 按需加载池成员管理三分区（正式成员 + 待接受邀请 + 离池撤权；仅池主与同池授权管理员调用）。 @param {any} st */
async function colabLoadMembers(st) {
  if (!st || !LIVE || !ME?.account) return;
  const reqId = ++st.membersReqId;
  const reqUser = ME?.name || null;
  st.membersLoading = true;
  st.membersErr = null;
  try {
    const r = await api(colabPoolApi(st.pid, "/members"), {cache: "no-store"});
    const j = await r.json().catch(() => ({}));
    if (CED !== st || st.membersReqId !== reqId || ME?.name !== reqUser) return;
    if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
    if (!Array.isArray(j.active)) {
      st.membersErr = null;
      return;
    }
    const ownerLow = String(st.owner || st.pid.replace(/^colab:/, "")).toLowerCase();
    const activeRows = Array.isArray(j.active) ? j.active : [];
    const pendRows = Array.isArray(j.pending) ? j.pending : [];
    const revRows = Array.isArray(j.revocations) ? j.revocations : [];
    st.membersData = {active: activeRows, pending: pendRows, revocations: revRows};
    st.activeMembers = activeRows
      .filter(m => m && m.role !== "owner" && String(m.user || "").toLowerCase() !== ownerLow)
      .map(m => String(m.user));
    st.pendingInvites = pendRows;
    st.revocations = revRows;
    // 清理草稿中已入池或已发出邀请的账号
    const blockLow = new Set([
      ownerLow,
      ...st.activeMembers.map(u => u.toLowerCase()),
      ...pendRows.map(inv => String(inv.user || "").toLowerCase()),
    ]);
    st.inviteDraft = (st.inviteDraft || []).filter(u => !blockLow.has(String(u).toLowerCase()));
    if (!st.form.weights || typeof st.form.weights !== "object") st.form.weights = {};
    for (const u of [st.owner, ...st.activeMembers]) {
      const k = String(u || "").toLowerCase();
      if (k && !Object.prototype.hasOwnProperty.call(st.form.weights, k)) st.form.weights[k] = "1";
    }
    st.membersErr = null;
  } catch (e) {
    if (CED !== st || st.membersReqId !== reqId || ME?.name !== reqUser) return;
    st.membersErr = colabFriendlyErr(e?.message || e, "读取成员管理状态失败");
  }
  if (CED === st && st.membersReqId === reqId && ME?.name === reqUser) {
    st.membersLoading = false;
    render(false);
  }
}

/** 构造邀请选择器中的锁定标签（已发出待接受邀请的账号禁用，防止重复提交）。 @param {any} st */
function colabInviteLockedBadges(st) {
  /** @type {Record<string, string>} */
  const map = {};
  for (const inv of st?.pendingInvites || []) {
    const low = String(inv?.user || "").trim().toLowerCase();
    if (low) map[low] = "待接受";
  }
  return map;
}

/** @type {Record<ColabPackPolicy, string>} */
/** @type {Record<string, string>} */
const COLAB_PUB_POLICY_LABELS = {submit: "审核发布", auto_append: "自动追加", owner_only: "仅池主"};
/** @type {Record<string, string>} */
const COLAB_PUB_POLICY_HINTS = {
  submit: "成员投放到个人目录后，等池主确认发布。",
  auto_append: "成员投放后由本机供给端自动追加新版本（不覆写）。",
  owner_only: "仅池主可添加正式公共资源。",
};
/** @type {Record<string, [string, string]>} */
const COLAB_PUB_STATE_META = {
  pending: ["待审核", "b-acc"],
  copying: ["复制中", "b-acc"],
  finalizing: ["发布中", "b-acc"],
  failed: ["失败", "b-bad"],
  uncertain: ["待核对", "b-warn"],
  published: ["已发布", "b-ok"],
};

/**
 * 计算待审投放列表快照签名，轮询变更后自动清理乐观移除覆盖，绝不永久冻结。
 * @param {any[]} list
 */
function colabPubSubsSig(list) {
  return JSON.stringify((Array.isArray(list) ? list : []).map(r => [String(r?.user || ""), String(r?.resource || ""), String(r?.state || ""), r?.updated_at ?? null, r?.error ?? null]));
}

/**
 * Colab 池公共资源协作策略（三档 .seg）与待审核投放列表。
 * @param {any} st
 * @param {any} p
 * @param {string} owner
 * @param {boolean} isOwner
 * @param {boolean} canEditPolicy
 */
function colabPublicSec(st, p, owner, isOwner, canEditPolicy) {
  const srvPolicyRaw = String(p?.public_policy || "submit");
  if (st?.publicPolicyOverride && srvPolicyRaw !== st.publicPolicyOverride.snapVal) {
    st.publicPolicyOverride = null;
  }
  const curPolicyRaw = String(st?.publicPolicyOverride?.value || srvPolicyRaw);
  const curPolicy = Object.prototype.hasOwnProperty.call(COLAB_PUB_POLICY_LABELS, curPolicyRaw) ? curPolicyRaw : "submit";
  const rawSubs = Array.isArray(p?.public_submissions) ? p.public_submissions : [];
  const curSig = colabPubSubsSig(rawSubs);
  if (st?.publicDrop && curSig !== st.publicDrop.snapSig) {
    st.publicDrop = null;
  }
  const dropSet = st?.publicDrop ? new Set(st.publicDrop.keys) : null;
  const subs = dropSet
    ? rawSubs.filter((/** @type {any} */ r) => !dropSet.has(`${String(r?.user || "").toLowerCase()}\0${String(r?.resource || "")}`))
    : rawSubs;
  const shouldShow = isOwner || canEditPolicy || subs.length > 0 || p?.public_policy != null || !!p?.public_drive;
  if (!shouldShow) return "";
  const dis = !LIVE || !canEditPolicy || st.busy || !!st.pubBusy ? " disabled" : "";
  const policyCtrl = canEditPolicy
    ? `<div class="seg form-seg colab-pub-seg" role="radiogroup" aria-label="公共资源协作策略">${Object.entries(COLAB_PUB_POLICY_LABELS).map(([k, text]) => {
        const on = curPolicy === k;
        return `<button type="button" role="radio" aria-checked="${on}" class="${on ? "on" : ""}" data-ced="public-policy" data-v="${k}"${dis}>${esc(text)}</button>`;
      }).join("")}</div>`
    : `<span class="badge b-mute">${esc(COLAB_PUB_POLICY_LABELS[curPolicy])}</span>`;
  const usage = isOwner && p?.public_drive?.usage ? p.public_drive.usage : null;
  const usageLine = usage ? `<div class="sm mut">公共资源引用：活跃租约 ${Number(usage.active) || 0}${usage.last_used_at ? ` · 最近引用 ${esc(tsNear(usage.last_used_at))}` : ""}</div>` : "";
  const meLow = String(ME?.name || "").toLowerCase();
  const subRows = subs.map((/** @type {any} */ row) => {
    const u = String(row?.user || "");
    const res = String(row?.resource || "");
    const stKey = String(row?.state || "pending");
    const [stLbl, stCls] = COLAB_PUB_STATE_META[stKey] || [stKey, "b-mute"];
    const canDrop = stKey === "pending" || stKey === "failed" || stKey === "copying";
    let actHtml = "";
    if (canDrop && isOwner && LIVE) {
      actHtml = colabConfirmBtn(
        JSON.stringify(["pub-reject", st.pid, u, res]),
        `data-ced="pub-reject" data-u="${esc(u)}" data-res="${esc(res)}"${st.busy || st.pubBusy ? " disabled" : ""}`,
        "拒绝",
        `拒绝 ${u} 投放的 ${res} 并移出待审队列（不删其个人目录文件）。`,
        "btn mini-btn dz",
      );
    } else if (canDrop && !isOwner && meLow && u.toLowerCase() === meLow && LIVE) {
      actHtml = colabConfirmBtn(
        JSON.stringify(["pub-withdraw", st.pid, res]),
        `data-ced="pub-withdraw" data-res="${esc(res)}"${st.busy || st.pubBusy ? " disabled" : ""}`,
        "撤回",
        `撤回 ${res} 的公共资源投放申请。`,
        "btn mini-btn",
      );
    }
    return `<div class="colab-pub-row" data-colab-pub-sub="${esc(res)}">
      <div class="colab-pub-info">
        <div class="colab-pub-top"><code class="sm">${esc(res)}</code><span class="badge ${stCls} tag-sm">${esc(stLbl)}</span></div>
        <div class="sm mut">投放人 ${esc(u || owner)}${row?.updated_at ? ` · ${esc(tsNear(row.updated_at))}` : ""}${row?.error ? ` · ${esc(row.error)}` : ""}</div>
      </div>
      ${actHtml ? `<div class="colab-pub-acts">${actHtml}</div>` : ""}
    </div>`;
  }).join("");
  const subEmpty = `<div class="sm mut">暂无待审或进行中的公共资源投放。</div>`;
  const ownerPubTip = isOwner && subs.some((/** @type {any} */ x) => x?.state === "pending" || x?.state === "failed")
    ? `<div class="sm mut" style="margin-top:6px">确认发布请在本机运行 <code>labmon colab drive publish ${esc(st.pid)}</code>。</div>`
    : "";
  return `<section class="card" data-colab-pub-sec="1">
    <div class="chd wrap"><b>公共资源协作</b>${subs.length ? `<span class="badge b-acc tag-sm num">${subs.length}</span>` : ""}</div>
    <div class="colab-adv-sec">
      <div class="colab-adv-sec-hd"><span class="colab-field-lbl">成员投放策略</span>${policyCtrl}</div>
      <span class="sm mut">${esc(COLAB_PUB_POLICY_HINTS[curPolicy] || "")}</span>
      ${usageLine}
    </div>
    <div class="colab-pub-list">${subRows || subEmpty}</div>
    ${ownerPubTip}
  </section>`;
}

/** @type {Record<string, string>} */
const COLAB_PACK_LABELS = {pool: "允许同池拼卡（默认）", same_user: "仅同用户拼卡", off: "单卡独占"};
/** @type {Record<ColabPackPolicy, string>} */
const COLAB_PACK_HINTS = {
  pool: "同池成员共享容器，按资源余量并行。同用户同项目共享输入，日志独立。写 <code>excl=gpu</code> 独占。",
  same_user: "仅同一用户的任务按资源余量共享容器，不同成员自动隔离。写 <code>excl=gpu</code> 独占。",
  off: "每张卡一次只跑一个任务，不与其他任务拼卡。",
};

/** @param {any} f */
function colabAdvSummary(f) {
  const idleM = Math.round((Number(f.idle_release_s) || 0) / 60);
  return `超时 ${f.default_timeout_min || 360}m · 空闲 ${idleM}m 释卡`;
}
function colabCanEdit(pid) {
  const p = colabPoolsList().find(x => x.pool_id === pid);
  return p ? !!p.is_owner : !LIVE || pid.toLowerCase() === `colab:${ME?.name}`.toLowerCase();
}
/**
 * 统一解析编辑抽屉当前正式成员权重行与均分状态（严禁把待接受邀请或邀请草稿计入权重）。
 * @param {any} st
 * @param {any} p
 * @param {string} owner
 */
function colabWeightRows(st, p, owner) {
  const f = st.form;
  const members = [owner, ...(st.activeMembers || [])];
  const wMap = f.weights || {};
  const rows = members.map(u => {
    const raw = String(wMap[u.toLowerCase()] ?? "1").trim();
    const num = raw === "" ? 1 : Number(raw);
    const effW = Number.isFinite(num) && num > 0 && num <= 1000 ? +(num.toFixed(3)) : 1;
    const cu7d = colabMemberLookup(p?.member_cu_7d, u, 0);
    return {user: u, name: u, weight: effW, raw: wMap[u.toLowerCase()] ?? "1", cu7d, isOwner: u.toLowerCase() === owner.toLowerCase()};
  });
  const totW = rows.reduce((a, r) => a + r.weight, 0);
  const anyCustom = rows.some(r => Math.abs(r.weight - 1) >= 1e-6 || (String(r.raw).trim() !== "" && String(r.raw).trim() !== "1"));
  return {members, rows, totW, anyCustom};
}

/** @param {Array<Record<string, any>>} rows */
function colabWeightBarHtml(rows) {
  return typeof poolWeightBar === "function"
    ? poolWeightBar(rows, 0, {
        compact: true,
        meName: ME?.name || "",
        id: "colabwbar",
        formulaTip: "Colab 池公平排位：近 7 天池任务 CU ÷ 权重，越小越先排（等满 30 分钟优先）",
      })
    : "";
}

/**
 * 渲染 Colab 编辑抽屉中的「成员调度权重」区块（单人池隐藏；多人池展示成员权重输入与近 7 天窗口 CU，复用 poolWeightBar）。
 * @param {any} st
 * @param {any} p
 * @param {string} owner
 * @param {boolean} isOwner
 * @param {boolean} canEditWeights
 */
function colabWeightSec(st, p, owner, isOwner, canEditWeights) {
  const {members, rows, totW, anyCustom} = colabWeightRows(st, p, owner);
  if (members.length < 2) return "";
  const wDis = !LIVE || !canEditWeights || st.busy ? " disabled" : "";
  const barHtml = colabWeightBarHtml(rows);
  const resetBtn = canEditWeights
    ? `<button type="button" class="btn mini-btn" data-ced="w-reset"${!LIVE || st.busy || !anyCustom ? " disabled" : ""} ${tip(anyCustom ? "将本池所有成员权重恢复为默认 ×1（均分）" : "当前已全部均分")}>恢复均分</button>`
    : "";
  const listHtml = rows.map((r, idx) => {
    const col = poolMemColor(r.user, idx);
    const pct = totW > 0 ? Math.round(100 * r.weight / totW) : 0;
    const roleTag = r.isOwner ? `<span class="badge b-mute tag-sm">池主</span>` : "";
    return `<div class="colab-w-row">
      <div class="colab-w-who">
        <span class="colab-w-nm"><i class="dot" style="background:${col}"></i><b>${esc(r.user)}</b>${roleTag}</span>
        <span class="colab-w-cu sm mut num">近 7 天 ${g1(r.cu7d)} CU</span>
      </div>
      <div class="colab-w-ctl">
        <span class="colab-w-pct sm mut num" data-cedw-pct="${esc(r.user)}">${pct}%</span>
        <input class="ain colab-w-in num" type="number" min="0.001" max="1000" step="any" data-cedw="${esc(r.user)}" value="${esc(r.raw)}" placeholder="1" aria-label="${esc(r.user)} 调度权重（0.001–1000，留空默认 1）"${wDis}>
      </div>
    </div>`;
  }).join("");
  const roleBadge = !isOwner && canEditWeights ? `<span class="badge b-ok tag-sm">管理员可调</span>` : "";
  return `<section class="card" data-colab-weights="1">
    <div class="chd wrap"><b>成员调度权重</b>${helpTip("colab_queue_grab")}<span class="badge ${anyCustom ? "b-ok" : "b-mute"}" data-cedw-badge="1">${anyCustom ? "加权分配" : "均分"}</span>${roleBadge}<span class="sp"></span>${resetBtn}</div>
    <div class="sm mut" style="margin-bottom:8px">多人同时排队时按「近 7 天池任务 CU ÷ 权重」升序排位，等满 30 分钟优先保护；有空卡时直接开跑。留空默认 ×1，范围 0.001–1000。</div>
    <div data-colab-wbar="1">${barHtml}</div>
    <div class="colab-w-list">${listHtml}</div>
  </section>`;
}

/**
 * 校验并提取 Colab 成员权重补丁（严格对齐后端 pools._checked_weights：(0, 1000] 且保留 3 位小数后 > 0）。
 * @param {any} st
 * @param {string[]} members
 */
function colabValidateWeights(st, members) {
  const wMap = st.form?.weights || {};
  /** @type {Record<string, number>} */
  const payload = {};
  /** @type {Record<string, number>} */
  const normCur = {};
  for (const m of members) {
    const raw = String(wMap[m.toLowerCase()] ?? "").trim();
    if (raw === "") continue;
    const n = Number(raw);
    if (!Number.isFinite(n) || n <= 0 || n > 1000) {
      return {err: `成员 ${m} 的权重须为大于 0 且不超过 1000 的数字`};
    }
    const rounded = +(n.toFixed(3));
    if (rounded <= 0) {
      return {err: `成员 ${m} 的权重保留三位小数后须大于 0`};
    }
    if (Math.abs(rounded - 1) >= 1e-9) {
      payload[m] = rounded;
      normCur[m.toLowerCase()] = rounded;
    }
  }
  const keepSet = new Set(members.map(m => m.toLowerCase()));
  /** @type {Record<string, number>} */
  const normOrig = {};
  for (const [k, v] of Object.entries(st.origWeights || {})) {
    const low = String(k).toLowerCase();
    if (keepSet.has(low) && Number.isFinite(Number(v)) && Math.abs(Number(v) - 1) >= 1e-9) {
      normOrig[low] = +(Number(v).toFixed(3));
    }
  }
  const sortObj = obj => Object.fromEntries(Object.keys(obj).sort().map(k => [k, obj[k]]));
  const changed = JSON.stringify(sortObj(normCur)) !== JSON.stringify(sortObj(normOrig));
  return {err: null, changed, payload, normCur};
}

/**
 * 渲染编辑抽屉基础配置内的并发上限区块：池主可切换自动探测/手动封顶并配置上限，非池主仅只读展示并发摘要。
 * @param {any} st
 * @param {any} p
 * @param {boolean} isOwner
 * @param {string} dis
 * @param {number} now
 */
function colabEditCapSec(st, p, isOwner, dis, now) {
  const f = st.form, orig = st.origForm;
  const capInfo = colabConcurrencySummary(p || {
    concurrency_mode: f.concurrency_mode,
    max_concurrent: Number(f.max_concurrent || 1),
    effective_cap: Number(f.max_concurrent || 1),
    detected_cap: null,
  }, now);
  if (!isOwner) {
    return `<div class="colab-cap-sec is-ro" data-colab-cap-ro="1">
      <div class="colab-cap-hd"><b class="sm">并发上限</b>${helpTip("colab_policy")}<span class="badge b-mute tag-sm num">有效 ${capInfo.effCap} 张</span></div>
      <div class="sm mut">${esc(capInfo.text)}</div>
    </div>`;
  }
  const isAuto = f.concurrency_mode === "auto";
  const capLbl = isAuto ? "安全并发上限（1–16）" : "固定最大并发（1–16）";
  const capDesc = isAuto
    ? "按需逐张申请并自动探测账号实际并发上限，最高不超过此值。"
    : "按此固定上限同时开卡；遇账号并发会话已满会自动暂停多开。";
  const capDirty = f.concurrency_mode !== orig.concurrency_mode
    || String(f.max_concurrent ?? "").trim() !== String(orig.max_concurrent ?? "").trim();
  const probeLine = capInfo.hasDetected
    ? `<div class="colab-cap-probe sm${capInfo.tone === "warn" ? " is-warn" : ""}" data-colab-cap-probe="1">
        <span>${esc(capInfo.text)}</span>${capDirty ? `<span class="mut"> · 保存并发改动后会清空当前探测记录</span>` : ""}
      </div>`
    : "";
  return `<div class="colab-cap-sec" data-colab-cap-edit="1">
    <div class="colab-cap-hd"><b class="sm">并发策略</b>${helpTip("colab_policy")}<span class="sm mut">切换模式保留原上限数字</span></div>
    <div class="colab-cap-seg" role="radiogroup" aria-label="并发上限模式">
      <button type="button" class="btn colab-cap-opt${isAuto ? " on" : ""}" role="radio" aria-checked="${isAuto}" data-ced="cap-mode" data-v="auto"${dis}>自动探测（推荐）</button>
      <button type="button" class="btn colab-cap-opt${!isAuto ? " on" : ""}" role="radio" aria-checked="${!isAuto}" data-ced="cap-mode" data-v="manual"${dis}>手动封顶</button>
    </div>
    <div class="colab-cap-row">
      <label class="colab-cap-in-lbl">
        <span data-colab-cap-lbl="1">${esc(capLbl)}</span>
        <input class="ain num" type="number" min="1" max="16" step="1" data-cedf="max_concurrent" value="${esc(f.max_concurrent)}"${dis}>
      </label>
      <div class="colab-cap-desc sm mut">${esc(capDesc)}</div>
    </div>
    ${probeLine}
  </div>`;
}

/**
 * 渲染编辑/详情抽屉中的「成员与邀请管理」三分区（正式成员 / 待接受邀请 / 离池撤权进度 + 邀请选择器）。
 * 严守脱敏边界：邮箱仅在池主或授权管理员的管理视图以纯文本展示，不放 data-* 属性或悬停提示；普通成员仅见成员名单与本人状态。
 * @param {any} st
 * @param {any} p
 * @param {string} owner
 * @param {boolean} isOwner
 * @param {boolean} canViewAdminMembers
 */
function colabMembersManageSec(st, p, owner, isOwner, canViewAdminMembers) {
  const activeCount = (st.activeMembers || []).length + 1;
  const pendList = st.pendingInvites || [];
  const revList = st.revocations || [];
  const canWrite = LIVE && isOwner && ME?.write !== false && !st.busy;

  if (!canViewAdminMembers) {
    const myDrive = colabMyDriveOf(p);
    const myDriveHtml = myDrive ? (() => {
      const dm = colabDriveShareMeta(myDrive);
      const linkBtn = dm.webViewLink
        ? `<a class="btn mini-btn" href="${esc(dm.webViewLink)}" target="_blank" rel="noopener noreferrer">打开 Drive 目录</a>`
        : (dm.needsEmail ? `<a class="btn mini-btn pri" href="#/me">去账号页填邮箱</a>` : "");
      return `<div class="colab-mem-row" data-colab-self-drive="1">
        <div class="colab-mem-info"><b>我的个人目录</b><span class="badge b-${dm.level} tag-sm">${esc(dm.badge)}</span><span class="sm mut">${esc(dm.reason || dm.text)}</span></div>
        ${linkBtn ? `<div class="colab-mem-acts">${linkBtn}</div>` : ""}
      </div>`;
    })() : "";
    const leaveSpec = colabLeavePoolSpec(p);
    const leaveHtml = leaveSpec ? `<div class="colab-leave-row">
      <div class="sm mut">退出后立即取消本池算力资格与待跑任务，自动撤销托管 Drive 目录权限，历史结果文件会保留。</div>
      ${leaveSpec.canLeave
        ? colabConfirmBtn(
            leaveSpec.popKey,
            `data-ced="leave-pool"`,
            "退出该池",
            leaveSpec.impact,
            "btn mini-btn dz",
          )
        : `<button type="button" class="btn mini-btn dz" disabled ${tip("请使用本人账号在浏览器登录后退出该池")}>退出该池</button>`}
    </div>` : "";
    return `<section class="card" data-colab-members-ro="1" data-colab-mem-sec="1">
      <div class="chd"><b>池成员与本人目录</b>${helpTip("colab_invite_drive")}<span class="badge ${activeCount > 1 ? "b-acc" : "b-mute"}">共 ${activeCount} 人</span></div>
      <div class="sm">当前正式成员：<b>${esc((p?.members || [owner]).join("、"))}</b></div>
      ${myDriveHtml}
      ${leaveHtml}
    </section>`;
  }

  const activeRows = Array.isArray(st.membersData?.active) && st.membersData.active.length
    ? st.membersData.active
    : [owner, ...(st.activeMembers || [])].map(u => ({
        user: u, role: String(u).toLowerCase() === owner.toLowerCase() ? "owner" : "member", google_email: null, drive_share: null,
      }));

  const activeHtml = activeRows.map(m => {
    const u = String(m.user || "");
    const isOwnRow = m.role === "owner" || u.toLowerCase() === owner.toLowerCase();
    const rowBusy = !!st.memberBusy?.[u];
    const emailTxt = m.google_email
      ? `<span class="colab-mem-email mono sm">${esc(m.google_email)}</span>`
      : (isOwnRow ? "" : `<span class="sm mut">未设邮箱</span>`);
    let shareHtml = "";
    let retryBtn = "";
    if (!isOwnRow && m.drive_share) {
      const dm = colabDriveShareMeta(m.drive_share);
      shareHtml = `<span class="badge b-${dm.level} tag-sm">${esc(dm.badge)}</span>`;
      if (dm.reason) shareHtml += `<span class="colab-mem-reason sm mut">${esc(dm.reason)}</span>`;
      if (isOwner && dm.canRetry) {
        retryBtn = `<button type="button" class="btn mini-btn" data-ced="retry-share" data-u="${esc(u)}"${!canWrite || rowBusy ? " disabled" : ""}>${rowBusy ? "处理中…" : "重试共享"}</button>`;
      }
    }
    const rmBtn = !isOwnRow && isOwner
      ? colabConfirmBtn(
          JSON.stringify(["remove-member", st.pid, u]),
          `data-ced="remove-member" data-u="${esc(u)}"${!canWrite || rowBusy ? " disabled" : ""}`,
          "移出",
          `确认将 ${u} 移出本池？将立即取消其在本池的排队任务、停止在跑任务并收回看板权限，同时自动撤销托管 Drive 目录权限，历史结果文件会保留。`,
          "btn mini-btn dz",
        )
      : "";
    return `<div class="colab-mem-row" data-colab-active-member="${esc(u)}">
      <div class="colab-mem-info">
        <div class="colab-mem-top"><b>${esc(u)}</b>${isOwnRow ? `<span class="badge b-mute tag-sm">池主</span>` : ""}${emailTxt}${shareHtml}</div>
      </div>
      ${retryBtn || rmBtn ? `<div class="colab-mem-acts">${retryBtn}${rmBtn}</div>` : ""}
    </div>`;
  }).join("");

  const pendHtml = pendList.length ? `<div class="colab-mem-sub" data-colab-pending-sec="1">
    <div class="colab-mem-sub-hd"><b class="sm">待接受邀请</b><span class="badge b-acc tag-sm num">${pendList.length}</span><span class="sm mut">接受前不授予算力资格、不计入公平权重</span></div>
    <div class="colab-mem-list">${pendList.map(inv => {
      const u = String(inv.user || "");
      const iid = String(inv.invite_id || "");
      const rowBusy = !!st.memberBusy?.[iid];
      const wdBtn = isOwner
        ? colabConfirmBtn(
            JSON.stringify(["withdraw-invite", st.pid, iid]),
            `data-ced="withdraw-invite" data-iid="${esc(iid)}" data-u="${esc(u)}"${!canWrite || rowBusy ? " disabled" : ""}`,
            "撤回邀请",
            `撤回发给 ${u} 的 Colab 池邀请后，对方将无法通过该邀请加入本池。`,
            "btn mini-btn",
          )
        : "";
      return `<div class="colab-mem-row" data-colab-pending-invite="${esc(iid)}">
        <div class="colab-mem-info"><div class="colab-mem-top"><b>${esc(u)}</b><span class="badge b-acc tag-sm">待接受</span><span class="sm mut">邀请于 ${inv.invited_at ? esc(tsNear(inv.invited_at)) : "刚刚"}</span></div></div>
        ${wdBtn ? `<div class="colab-mem-acts">${wdBtn}</div>` : ""}
      </div>`;
    }).join("")}</div>
  </div>` : "";

  const revHtml = revList.length ? `<div class="colab-mem-sub" data-colab-revocations-sec="1">
    <div class="colab-mem-sub-hd"><b class="sm">离池撤权进度</b><span class="badge b-warn tag-sm num">${revList.length}</span><span class="sm mut">不计入正式成员、权重或算力配额</span></div>
    <div class="colab-mem-list">${revList.map(rv => {
      const u = String(rv.user || "");
      const dm = colabDriveShareMeta(rv.drive_share);
      const rowBusy = !!st.memberBusy?.[u];
      const retryBtn = isOwner && dm.canRetry
        ? `<button type="button" class="btn mini-btn" data-ced="retry-share" data-u="${esc(u)}"${!canWrite || rowBusy ? " disabled" : ""}>${rowBusy ? "处理中…" : "重试撤权"}</button>`
        : "";
      return `<div class="colab-mem-row" data-colab-revocation="${esc(u)}">
        <div class="colab-mem-info"><div class="colab-mem-top"><b>${esc(u)}</b><span class="badge b-${dm.level} tag-sm">${esc(dm.badge)}</span><span class="colab-mem-reason sm mut">${esc(dm.reason || dm.text)}</span></div></div>
        ${retryBtn ? `<div class="colab-mem-acts">${retryBtn}</div>` : ""}
      </div>`;
    }).join("")}</div>
  </div>` : "";

  const invitePickerHtml = isOwner ? `<div class="colab-mem-sub colab-invite-box" data-colab-invite-picker="1">
    <div class="colab-mem-sub-hd"><b class="sm">邀请新成员</b><span class="sm mut">发邀请后等待对方确认本人 Google 邮箱，自动创建并共享个人 Drive 目录</span></div>
    ${renderUserPicker({
      key: "colab_members",
      mode: "multi",
      selected: st.inviteDraft || [],
      exclude: owner,
      excludeList: st.activeMembers || [],
      lockedBadges: colabInviteLockedBadges(st),
      query: st.pickQ,
      disabled: !LIVE || st.busy,
      emptyText: "没有可邀请的其他账号",
    })}
    <div class="row wrap" style="margin-top:8px;gap:8px;align-items:center">
      <button type="button" class="btn pri mini-btn" data-ced="send-invites"${!canWrite || !(st.inviteDraft || []).length ? " disabled" : ""}>${st.busy ? "发送中…" : `发送邀请${(st.inviteDraft || []).length ? `（${st.inviteDraft.length} 人）` : ""}`}</button>
      <span class="sm mut">已发出待接受邀请的账号已锁定，防止重复发送。</span>
    </div>
  </div>` : `<div class="sm mut" style="margin-top:8px">管理员可只读查看正式成员邮箱与 Drive 共享状态，并调整下方成员调度权重；邀请、撤回、移出与重试共享仅池主可操作。</div>`;

  const loadLine = st.membersLoading
    ? `<div class="sm mut" style="margin-bottom:6px">正在读取成员邮箱与 Drive 共享状态…</div>`
    : st.membersErr
      ? `<div class="rn-err" style="margin-bottom:6px">${esc(st.membersErr)} <button type="button" class="lnk" data-ced="reload-members">重试</button></div>`
      : "";

  return `<section class="card" data-colab-members-sec="1" data-colab-mem-sec="1">
    <div class="chd wrap"><b>成员与邀请管理</b>${helpTip("colab_invite_drive")}<span class="badge ${activeCount > 1 ? "b-acc" : "b-mute"}">${activeCount > 1 ? `正式成员 ${activeCount} 人` : "当前单人池"}</span>${pendList.length ? `<span class="badge b-acc tag-sm">待接受 ${pendList.length}</span>` : ""}${revList.length ? `<span class="badge b-warn tag-sm">撤权 ${revList.length}</span>` : ""}</div>
    ${loadLine}
    <div class="colab-mem-sub" data-colab-active-sec="1">
      <div class="colab-mem-sub-hd"><b class="sm">正式成员</b><span class="sm mut num">${activeCount} 人 · 享有算力资格与公平权重</span></div>
      <div class="colab-mem-list">${activeHtml}</div>
    </div>
    ${pendHtml}
    ${revHtml}
    ${invitePickerHtml}
  </section>`;
}

const COLAB_CU_LIMITS = [
  ["min_balance_cu", "低余额保护线（CU）", "扣除并发预留后低于此值，暂停新抢卡和派单"],
  ["member_cu_limit", "成员 CU 上限（CU）", "每人近 7 天用量达到上限，只暂停这人的新单"],
];

/**
 * @param {string} pid
 * @param {string} [section]
 */
function colabEditDrawer(pid, section = "") {
  const mode = section === "members" ? "members" : "settings";
  if (!CED || CED.pid !== pid || CED.mode !== mode) colabEditInit(pid, mode);
  const st = CED, f = st.form;
  const p = colabPoolsList().find(x => x.pool_id === pid);
  const now = D.generated || Date.now() / 1000;
  const owner = st.owner || p?.owner || pid.replace(/^colab:/, "");
  const isOwner = colabCanEdit(pid);
  const canEditWeights = isOwner || colabCanManageWeights(p);
  const canViewAdminMembers = isOwner || colabCanManageWeights(p);
  const isMulti = (st.activeMembers || []).length >= 1;
  const dis = !LIVE || !isOwner || st.busy ? " disabled" : "";
  const errHtml = st.err ? `<div class="rn-err">${esc(st.err)}</div>` : "";
  const noteHtml = st.note ? `<div class="rn-state">${esc(st.note)}</div>` : "";

  if (mode === "members") {
    const memSec = colabMembersManageSec(st, p, owner, isOwner, canViewAdminMembers);
    const weightSec = colabWeightSec(st, p, owner, isOwner, canEditWeights);
    const saveWBtn = canEditWeights && isMulti
      ? `<button type="button" class="btn pri" data-ced="save"${!LIVE || st.busy ? " disabled" : ""}>${st.busy ? "保存中…" : "保存成员权重"}</button>`
      : "";
    const footBtns = saveWBtn
      ? `${saveWBtn}<button type="button" class="btn" data-dclose>关闭</button>`
      : `<button type="button" class="btn" data-dclose>关闭</button>`;
    return dHead(`<span class="fav">${icon("users")}</span>`, `成员与邀请 · ${esc(f.label || pid)}`, `${esc(pid)} · 池主 ${esc(owner)}`)
      + `<div class="db">${errHtml}${noteHtml}${memSec}${weightSec}</div>`
      + `<footer class="dft"><div class="rn">${footBtns}</div></footer>`;
  }

  const targets = colabConfiguredTargets(st.hostView, p);
  const basicSec = `<section class="card"><div class="chd wrap"><b>基础配置</b><code class="sm">${esc(pid)}</code></div>
    <div class="aform">
      <label>池显示名称<input class="ain" data-cedf="label" value="${esc(f.label)}" maxlength="60" autocomplete="off"${dis}></label>
    </div>
    ${colabEditCapSec(st, p, isOwner, dis, now)}
    <details class="dfold pl-adv" data-cedfold="adv"${st.advOpen ? " open" : ""}>
      <summary><b>高级策略</b><span class="sm mut">${esc(colabAdvSummary(f))}</span></summary>
      <div class="pl-adv-body colab-adv-body">
        <div class="colab-eff-targets sm"><span class="mut">目标显卡</span><b>${esc(colabGrabTargetsText(targets))}</b>
          ${isOwner ? `<button type="button" class="btn mini-btn" data-drw="${esc(DH.colabGrab(pid))}"${dis}>${icon("zap")}去「抢卡策略」调整</button><span class="mut">切换前请先保存改动</span>` : ""}
        </div>
        <div class="colab-adv-sec">
          <div class="colab-adv-sec-hd"><span class="colab-field-lbl">同卡并行策略</span>${isOwner ? "" : `<b>${esc(COLAB_PACK_LABELS[f.pack_policy])}</b>`}</div>
          ${isOwner ? `<div class="seg form-seg colab-pack-seg" role="radiogroup" aria-label="同卡并行策略">${Object.entries(COLAB_PACK_LABELS).map(([k, text]) => {
            const on = f.pack_policy === k;
            return `<button type="button" role="radio" aria-checked="${on}" class="${on ? "on" : ""}" data-ced="pack_policy" data-v="${k}"${dis}>${esc(text)}</button>`;
          }).join("")}</div>` : ""}
          <span id="ced-pack-hint" class="sm mut">${COLAB_PACK_HINTS[f.pack_policy] || ""}</span>
        </div>
        <div class="colab-adv-sec colab-adv-nums">
          <div class="colab-adv-num-grid">
            <label class="colab-num-field">
              <span class="colab-field-lbl">单任务超时（分）</span>
              <input class="ain" type="number" min="1" max="1440" step="1" data-cedf="default_timeout_min" value="${esc(f.default_timeout_min)}" placeholder="默认 360"${dis}>
              <span class="colab-field-hint">1–1440</span>
            </label>
            <label class="colab-num-field">
              <span class="colab-field-lbl">CU 预算上限</span>
              <input class="ain" type="number" min="0.1" max="100000" step="0.5" data-cedf="default_max_cu" value="${esc(f.default_max_cu)}" placeholder="如 25，留空不限"${dis}>
              <span class="colab-field-hint">0.1–100000，留空不限</span>
            </label>
            <label class="colab-num-field">
              <span class="colab-field-lbl">热卡空闲释卡（秒）</span>
              <input class="ain" type="number" min="0" max="3600" step="30" data-cedf="idle_release_s" value="${esc(f.idle_release_s)}" placeholder="默认 300"${dis}>
              <span class="colab-field-hint">0–3600，0 立即释卡</span>
            </label>
            ${COLAB_CU_LIMITS.map(([key, label, hint]) => `<label class="colab-num-field">
              <span class="colab-field-lbl">${label}</span>
              ${isOwner ? `<input class="ain" type="number" min="0" step="any" data-cedf="${key}" value="${esc(f[key])}" placeholder="非负数，留空不限"${dis}>`
                : `<b>${f[key] ? esc(f[key]) + " CU" : "不限"}</b>`}
              <span class="colab-field-hint">${hint}</span>
            </label>`).join("")}
          </div>
        </div>
        <div class="colab-adv-sec colab-adv-toggles">
            <label class="colab-toggle-card${f.require_drive_sync ? " is-on" : ""}${dis ? " is-dis" : ""}">
              <span class="colab-toggle-copy">
                <span class="colab-toggle-title">切单/释卡前要求确认 Google Drive 同步完成</span>
                <span class="colab-toggle-desc">关闭后新任务默认不同步，已签发的任务仍按原计划交付</span>
              </span>
              <span class="colab-switch">
                <input type="checkbox" data-cedf="require_drive_sync"${f.require_drive_sync ? " checked" : ""}${dis}>
                <span class="colab-switch-track" aria-hidden="true"></span>
              </span>
            </label>
        </div>
      </div>
    </details>
  </section>`;

  const memSec = isOwner ? "" : colabMembersManageSec(st, p, owner, isOwner, canViewAdminMembers);
  const weightSec = isOwner ? "" : colabWeightSec(st, p, owner, isOwner, canEditWeights);
  const pubSec = colabPublicSec(st, p, owner, isOwner, canEditWeights);

  const showManualExp = p?.pre_open !== false;
  const subSec = isOwner ? `<section class="card"><div class="chd wrap"><b>月度订阅与到期提醒</b><span class="sp"></span>
      <span class="colab-sub-presets sm"><span class="mut">快捷填入：</span><button type="button" class="btn mini-btn" data-ced="sub-preset" data-cu="100"${dis}>Pro 100 CU</button><button type="button" class="btn mini-btn" data-ced="sub-preset" data-cu="500"${dis}>Pro+ 500 CU</button></span>
    </div>
    <div class="aform">
      <label>每月发放日（1–31，留空不设订阅）<input class="ain" type="number" min="1" max="31" step="1" data-cedf="sub_grant_day" value="${esc(f.sub_grant_day)}" placeholder="如 15"${dis}></label>
      <label>每期月度赠额（CU，留空不设订阅）<input class="ain" type="number" min="0.01" max="100000" step="any" data-cedf="sub_monthly_cu" value="${esc(f.sub_monthly_cu)}" placeholder="如 100 或 500"${dis}></label>
      <label>首期订阅日（可选 YYYY-MM-DD）<input class="ain" type="date" data-cedf="sub_start_date" value="${esc(f.sub_start_date)}"${dis}></label>
      ${showManualExp ? `<label>${p?.subscription ? "额外余额到期日（可选）" : "记账前余额到期日（可选）"}<input class="ain" type="date" data-cedf="expire_at" value="${esc(f.expire_at)}"${dis}></label>` : ""}
    </div>
  </section>` : "";

  const provPool = {
    ...(p || {}),
    ...(st.hostView || {}),
    is_owner: isOwner,
    provider_online: st.hostView?.provider_online ?? st.hostView?.provider?.online ?? p?.provider_online,
    provider_info: st.hostView?.provider || p?.provider_info || null,
  };
  const provMeta = colabSupplyMeta(provPool, now);
  const provDriveMeta = colabDriveSetupMeta(provPool);
  const provUp = colabProviderUpgradeState(provPool, provDriveMeta);
  const provBadgeCls = provMeta.level === "ok" ? "b-ok" : (provMeta.level === "bad" ? "b-bad" : (provMeta.level === "warn" ? "b-warn" : "b-mute"));
  const provConfigured = !!(st.hostView?.provider?.configured ?? p?.provider_info?.configured);
  const actionDis = st.hostLoading ? " disabled" : dis;
  const tokenBtn = (act, label) => colabConfirmBtn(JSON.stringify([act, pid]), `data-ced="${act}"${actionDis}`, label,
    "旧令牌将立即失效，本机供给端需要新令牌才能继续连接。");
  const ownerAiPrompt = isOwner
    ? (provUp.needed || (provPool.provider_online && provDriveMeta.known && !provDriveMeta.autoSyncReady)
        ? colabOwnerDrivePrompt(pid, provPool)
        : colabOwnerOnboardPrompt(pid, provPool))
    : "";
  const tokenActsHtml = `<div class="rn" style="margin-top:8px">
      ${provConfigured ? tokenBtn("tok-issue", "轮换供给端令牌") + tokenBtn("tok-revoke", "撤销令牌")
        : `<button type="button" class="btn mini-btn" data-ced="tok-issue"${actionDis}>生成供给端令牌</button>`}
    </div>`;
  const provSyncOnly = !!(provPool.provider_online && provDriveMeta.ready && provDriveMeta.syncProtocol === 1 && !provDriveMeta.autoSyncReady);
  const provSyncExtraHtml = provSyncOnly ? (() => {
    const {intro, steps} = colabDriveManualSteps(pid, provDriveMeta);
    const allCmd = steps.map(s => s.cmd).join("\n");
    return `<div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--line)">
      <div class="row wrap" style="justify-content:space-between;align-items:center;gap:6px;margin-bottom:6px">
        <span class="sm mut">${esc(intro)}</span>
        <button type="button" class="btn mini-btn" data-copy="${esc(allCmd)}">复制同步配置命令</button>
      </div>
      <ol class="colab-manual-ol sm">${steps.map(s => `<li><code>${esc(s.cmd)}</code> <span class="mut">${esc(s.note)}</span></li>`).join("")}</ol>
    </div>`;
  })() : "";
  const provSec = isOwner ? `<section class="card" data-colab-prov-sec="1"><div class="chd wrap"><b>本机供给端与 Drive 体检</b>${helpTip("colab_guard")}${helpTip("colab_auto_sync")}<span class="badge ${provBadgeCls}">${esc(provMeta.label)}</span>${provDriveMeta.known ? `<span class="badge b-${provDriveMeta.level} tag-sm">${esc(provDriveMeta.badge)}</span>` : ""}</div>
    <div class="sm mut">自动抢卡、收编手工实例与成员云盘目录共享均由池主本机供给端完成（Google 账号凭据只留在本机）。</div>
    ${provDriveMeta.known ? `<div class="sm ${provDriveMeta.ready ? "mut" : "colab-exp-warn"}" style="margin-top:4px">${esc(provDriveMeta.label)}</div>` : ""}
    ${provMeta.sessionHint ? `<div class="sm mut">${esc(provMeta.sessionHint)}</div>` : ""}
    ${provMeta.upgradeHint ? `<div class="rn-state sm colab-supply-hint">${esc(provMeta.upgradeHint)}</div>` : ""}
    ${colabCliVersionStrip(provPool)}
    <div style="margin-top:8px">${aiPromptBox({
      prompt: ownerAiPrompt,
      copyLabel: "复制给 AI 自动处理",
      previewLabel: "预览发给 AI 的处理指令（不含明文令牌或凭据）",
      previewOpen: false,
      showNever: false,
      footHtml: colabOwnerManualFold(pid, {
        summary: "不用 AI，手动命令与令牌管理",
        includeDebug: true,
        extraHtml: provSyncExtraHtml + tokenActsHtml,
        open: popIs("colab", JSON.stringify(["tok-issue", pid])) || popIs("colab", JSON.stringify(["tok-revoke", pid])),
      }),
    })}</div>
    ${st.tokenOnce ? `<div class="rn-state secret" style="margin-top:8px"><div><b>一次性供给端令牌（仅本次展示）：</b></div><code class="v">${esc(st.tokenOnce)}</code><button type="button" class="btn mini-btn" data-copy="${esc(st.tokenOnce)}">复制令牌</button></div>` : ""}
  </section>` : "";

  const memberAiSec = !isOwner && p ? dSec("让 AI 使用此共享池", aiPromptBox({
    prompt: colabMemberOnboardPrompt(p),
    copyLabel: "复制给 AI 使用此池",
    previewLabel: "预览发给 AI 的使用指令（不含令牌与账号凭据）",
    desc: "你是本共享池成员，不用装任何 Colab 工具；确认本人 Google 邮箱后，把提示词发给实验 AI 即可自动发现本池与个人共享目录并排队取回结果。",
    previewOpen: false,
    showNever: false,
  })) : "";

  const saveBtn = `<button type="button" class="btn pri" data-ced="save"${actionDis}>${st.busy ? "保存中…" : "保存设置"}</button>`;
  const adminWBtn = !isOwner && canEditWeights && isMulti
    ? `<button type="button" class="btn pri" data-ced="save"${!LIVE || st.busy ? " disabled" : ""}>${st.busy ? "保存中…" : "保存成员权重"}</button>`
    : "";
  const footBtns = isOwner
    ? `${saveBtn}<button type="button" class="btn" data-dclose>关闭</button>`
    : adminWBtn
      ? `${adminWBtn}<button type="button" class="btn" data-dclose>关闭</button>`
      : `<button type="button" class="btn" data-dclose>关闭</button>`;
  const drwTitle = isOwner ? "编辑 Colab 池" : (canEditWeights && isMulti ? "编辑 Colab 池权重" : "查看 Colab 池");

  return dHead(`<span class="fav">${icon("cloud")}</span>`, `${drwTitle} · ${esc(f.label || pid)}`, `${esc(pid)} · 池主 ${esc(owner)}`)
    + `<div class="db">${errHtml}${noteHtml}${basicSec}${pubSec}${memSec}${weightSec}${memberAiSec}${subSec}${provSec}</div>`
    + `<footer class="dft"><div class="rn">${footBtns}</div></footer>`;
}

/** @param {HTMLInputElement} el */
function colabEditInput(el) {
  if (!CED || CED.busy) return;
  const k = el.dataset.cedf;
  if (!k) return;
  CED.err = null;
  if (el.type === "checkbox") {
    CED.form[k] = !!el.checked;
    render(false);
    return;
  }
  CED.form[k] = el.value;
  if (k === "pack_policy") {
    const hint = document.getElementById("ced-pack-hint");
    if (hint) hint.innerHTML = COLAB_PACK_HINTS[/** @type {ColabPackPolicy} */ (el.value)] || "";
  }
}
/**
 * 成员权重输入处理：input 时仅更新草稿与实时占比、份额条图例、均分徽标及恢复均分按钮（不重绘防失焦），change 时完整同步。
 * @param {HTMLInputElement} el
 * @param {boolean} [rerender]
 */
function colabEditWeightInput(el, rerender = false) {
  if (!CED || CED.busy) return;
  const user = el.dataset.cedw;
  if (!user) return;
  CED.err = null;
  if (!CED.form.weights || typeof CED.form.weights !== "object") CED.form.weights = {};
  CED.form.weights[user.toLowerCase()] = el.value;
  if (rerender) {
    render(false);
    return;
  }
  const owner = CED.owner || CED.pid.replace(/^colab:/, "");
  const p = colabPoolsList().find(x => x.pool_id === CED.pid);
  const {rows, totW, anyCustom} = colabWeightRows(CED, p, owner);
  for (const r of rows) {
    const escU = typeof CSS !== "undefined" && CSS.escape ? CSS.escape(r.user) : r.user;
    const pctEl = document.querySelector?.(`[data-cedw-pct="${escU}"]`);
    if (pctEl) pctEl.textContent = `${totW > 0 ? Math.round(100 * r.weight / totW) : 0}%`;
  }
  const barWrap = document.querySelector?.('[data-colab-wbar="1"]');
  if (barWrap) barWrap.innerHTML = colabWeightBarHtml(rows);
  const badgeEl = document.querySelector?.('[data-cedw-badge="1"]');
  if (badgeEl) {
    badgeEl.textContent = anyCustom ? "加权分配" : "均分";
    badgeEl.className = `badge ${anyCustom ? "b-ok" : "b-mute"}`;
  }
  const resetEl = /** @type {HTMLButtonElement | null} */ (document.querySelector?.('[data-ced="w-reset"]') || null);
  if (resetEl) {
    resetEl.disabled = !LIVE || CED.busy || !anyCustom;
    resetEl.setAttribute("data-tip", anyCustom ? "将本池所有成员权重恢复为默认 ×1（均分）" : "当前已全部均分");
  }
}
/**
 * 邀请成员选择器交互：仅更新 CED.inviteDraft（严禁写入正式成员或权重表）。
 * @param {string} act
 * @param {string} u
 */
function colabEditUserPick(act, u) {
  if (!CED || CED.busy) return;
  const owner = CED.owner || CED.pid.replace(/^colab:/, "");
  const blocked = new Set([
    owner.toLowerCase(),
    ...(CED.activeMembers || []).map(x => String(x).toLowerCase()),
    ...(CED.pendingInvites || []).map(inv => String(inv?.user || "").toLowerCase()),
  ]);
  const low = String(u || "").toLowerCase();
  if (act === "toggle") {
    if (!low || blocked.has(low)) return;
    const cur = [...(CED.inviteDraft || [])];
    const i = cur.findIndex(x => String(x).toLowerCase() === low);
    if (i >= 0) cur.splice(i, 1);
    else cur.push(u);
    CED.inviteDraft = cur;
    render(false);
  } else if (act === "clear") {
    CED.inviteDraft = [];
    render(false);
  } else if (act === "all") {
    const list = userPickerFiltered(extCandsList() || [], {
      exclude: owner,
      excludeList: CED.activeMembers || [],
      query: CED.pickQ || "",
      selected: CED.inviteDraft || [],
    });
    const seen = new Set((CED.inviteDraft || []).map(x => String(x).toLowerCase()));
    const merged = [...(CED.inviteDraft || [])];
    for (const item of list) {
      const k = String(item.name || "").toLowerCase();
      if (k && !blocked.has(k) && !seen.has(k)) { seen.add(k); merged.push(item.name); }
    }
    CED.inviteDraft = merged;
    render(false);
  }
}

/**
 * 校验并提取待提交的脏配置项与订阅变更，返回 {err, cfgPatch, subPatch, weightNorm}。
 * @param {any} st
 */
function colabValidateEditForm(st) {
  const f = st.form, orig = st.origForm;
  const labelStr = String(f.label || "").trim();
  if (labelStr.length > 60) return {err: "池显示名称最多 60 个字符"};
  const capMode = f.concurrency_mode === "auto" ? "auto" : (f.concurrency_mode === "manual" ? "manual" : "");
  if (!capMode) return {err: "并发模式仅支持自动探测或手动封顶"};
  const maxCStr = String(f.max_concurrent ?? "").trim();
  if (!/^\d+$/.test(maxCStr) || Number(maxCStr) < 1 || Number(maxCStr) > 16) return {err: "并发上限须为 1–16 的整数"};
  const toStr = String(f.default_timeout_min ?? "").trim();
  if (!/^\d+$/.test(toStr) || Number(toStr) < 1 || Number(toStr) > 1440) return {err: "默认超时须为 1–1440 的整数分钟"};
  const idleStr = String(f.idle_release_s ?? "").trim();
  if (!/^\d+$/.test(idleStr) || Number(idleStr) < 0 || Number(idleStr) > 3600) return {err: "空闲释卡时长须为 0–3600 的整数秒"};
  const maxCuStr = String(f.default_max_cu ?? "").trim();
  const maxCu = maxCuStr === "" ? null : Number(maxCuStr);
  if (maxCu !== null && (!Number.isFinite(maxCu) || maxCu < 0.1 || maxCu > 100000)) return {err: "单任务 CU 预算上限须为 0.1–100000 的正数"};

  const gdStr = String(f.sub_grant_day ?? "").trim();
  const mcuStr = String(f.sub_monthly_cu ?? "").trim();
  const startStr = String(f.sub_start_date ?? "").trim();
  if ((gdStr || mcuStr || startStr) && !(gdStr && mcuStr)) {
    return {err: "请同时填写每月发放日和每期月度赠额，或全部留空以清除订阅"};
  }
  /** @type {Record<string, any>} */
  const subPatch = {};
  if (gdStr && mcuStr) {
    const gd = Number(gdStr), mcu = Number(mcuStr);
    if (!/^\d+$/.test(gdStr) || !Number.isInteger(gd) || gd < 1 || gd > 31) return {err: "每月发放日须为 1–31 的整数"};
    if (!Number.isFinite(mcu) || mcu < 0.01 || mcu > 100000) return {err: "每期月度赠额须大于 0 且不超过 100000 CU"};
    if (startStr && !/^\d{4}-\d{2}-\d{2}$/.test(startStr)) return {err: "首期订阅日须为 YYYY-MM-DD 格式"};
    if (gdStr !== orig.sub_grant_day || mcuStr !== orig.sub_monthly_cu || startStr !== orig.sub_start_date) {
      subPatch.subscription = {grant_day: gd, monthly_cu: mcu, start_date: startStr || null};
    }
  } else if (orig.sub_grant_day) {
    subPatch.subscription = null;
  }
  const expStr = String(f.expire_at ?? "").trim();
  if (expStr && !/^\d{4}-\d{2}-\d{2}$/.test(expStr)) return {err: "手动余额到期日须为 YYYY-MM-DD 格式"};
  if (expStr !== String(orig.expire_at || "")) {
    subPatch.expire_at = expStr || null;
  }

  /** @type {Record<string, any>} */
  const cfgPatch = {};
  for (const [key, label] of COLAB_CU_LIMITS) {
    const val = String(f[key] ?? "").trim();
    if (!Number.isFinite(Number(val)) || Number(val) < 0) return {err: label + "须为非负数，留空不限"};
    if (val !== String(orig[key] ?? "")) cfgPatch[key] = Number(val) || null;
  }
  if (labelStr !== String(orig.label || "").trim()) cfgPatch.label = labelStr;
  if (f.pack_policy !== orig.pack_policy) cfgPatch.pack_policy = f.pack_policy;
  if (capMode !== orig.concurrency_mode) cfgPatch.concurrency_mode = capMode;
  if (Number(maxCStr) !== Number(orig.max_concurrent)) cfgPatch.max_concurrent = Number(maxCStr);
  if (Number(toStr) !== Number(orig.default_timeout_min)) cfgPatch.default_timeout_min = Number(toStr);
  if (maxCuStr !== String(orig.default_max_cu ?? "").trim()) cfgPatch.default_max_cu = maxCu;
  if (Number(idleStr) !== Number(orig.idle_release_s)) cfgPatch.idle_release_s = Number(idleStr);
  if (!!f.require_drive_sync !== !!orig.require_drive_sync) cfgPatch.require_drive_sync = !!f.require_drive_sync;

  return {err: null, cfgPatch, subPatch};
}

async function colabPost(url, body, desc) {
  const r = await postJSON(url, body);
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || `${desc}失败（HTTP ${r.status}）`);
  return j;
}

// 仅保存成员调度权重（成员抽屉池主与非池主管理员共用）：仅提交 {"member_weights": ...}，不碰池基础配置。
async function colabSaveWeightsOnly(st) {
  const owner = st.owner || st.pid.replace(/^colab:/, "");
  const members = [owner, ...(st.activeMembers || [])];
  if (members.length < 2) { st.note = "单人池无需设置成员权重"; return render(false); }
  const wv = colabValidateWeights(st, members);
  if (wv.err) { st.err = wv.err; return render(false); }
  if (!wv.changed) { st.note = "成员权重没有改动"; return render(false); }
  st.busy = true;
  render(false);
  try {
    await colabPost(colabPoolApi(st.pid, "/config"), {member_weights: wv.payload}, "保存成员权重");
    st.origWeights = {...wv.normCur};
    st.note = "已保存成员权重";
    if (CED === st) cmsg("已更新 Colab 池成员权重");
    poll();
  } catch (e) {
    st.err = colabFriendlyErr(e.message, "保存成员权重失败");
  } finally {
    st.busy = false;
    if (CED === st) render(false);
  }
}

/** 批量发送邀请草稿（逐项推进：成功入 pendingInvites、绝不入正式成员；失败保留在 inviteDraft 便于重试）。 @param {any} st */
async function colabSendInviteDraft(st) {
  const users = [...(st.inviteDraft || [])];
  if (!users.length) return [];
  const url = colabPoolApi(st.pid, "/members/add");
  /** @type {string[]} */
  const sent = [];
  for (const user of users) {
    const j = await colabPost(url, {user}, `邀请 ${user}`);
    st.inviteDraft = (st.inviteDraft || []).filter(x => String(x).toLowerCase() !== String(user).toLowerCase());
    if (!(st.pendingInvites || []).some(inv => String(inv.user || "").toLowerCase() === String(user).toLowerCase())) {
      st.pendingInvites = [...(st.pendingInvites || []), {
        user: j.user || user,
        invite_id: j.invite_id || "",
        invited_at: Date.now() / 1000,
        status: "pending",
      }];
    }
    sent.push(user);
  }
  return sent;
}

// 同一次保存固定提交内容。每个请求只推进自己已经落库的字段，失败时可从剩余差异继续。
async function colabSave(st) {
  const p = colabPoolsList().find(x => x.pool_id === st.pid);
  const isOwner = colabCanEdit(st.pid);
  if (st.mode === "members") {
    if (isOwner || colabCanManageWeights(p)) return colabSaveWeightsOnly(st);
    return;
  }
  if (!isOwner) {
    if (colabCanManageWeights(p)) return colabSaveWeightsOnly(st);
    return;
  }
  const v = colabValidateEditForm(st);
  if (!("cfgPatch" in v)) { st.err = v.err; return render(false); }
  const {cfgPatch, subPatch} = v;
  const cfgKeys = Object.keys(cfgPatch);
  const hasSub = Object.keys(subPatch).length > 0;
  if (!cfgKeys.length && !hasSub) {
    st.note = "当前配置没有改动";
    return render(false);
  }
  const form = {...st.form}, done = [];
  const url = suffix => colabPoolApi(st.pid, suffix);
  st.busy = true;
  render(false);
  try {
    if (cfgKeys.length) {
      await colabPost(url("/config"), cfgPatch, "保存池配置");
      for (const key of cfgKeys) st.origForm[key] = form[key];
      done.push("基础与策略配置");
    }
    if (hasSub) {
      await colabPost("api/ephemeral/colab", subPatch, "保存订阅与到期日");
      for (const key of ["sub_grant_day", "sub_monthly_cu", "sub_start_date", "expire_at"]) st.origForm[key] = form[key];
      done.push("订阅与到期日");
    }
    st.note = "已保存 Colab 池配置";
    if (CED === st) cmsg(st.note);
  } catch (e) {
    const prefix = done.length ? `已完成：${done.join("、")}；后续步骤失败：` : "";
    st.err = prefix + colabFriendlyErr(e.message, "保存配置失败");
  } finally {
    st.busy = false;
    if (done.length) poll();
    if (CED === st) render(false);
  }
}

/**
 * @param {string} act
 * @param {Record<string, any>} [d]
 */
async function colabEditAct(act, d = {}) {
  if (!CED || CED.busy) return;
  const st = CED, f = st.form;
  const p = colabPoolsList().find(x => x.pool_id === st.pid);
  const isOwner = colabCanEdit(st.pid);
  const canEditW = isOwner || colabCanManageWeights(p);
  st.err = null;
  if (act === "reload-members") {
    if (LIVE && ME?.account && (isOwner || canEditW)) colabLoadMembers(st);
    return;
  }
  if (act === "leave-pool") {
    if (!LIVE || !ME?.account || isOwner) return;
    if (!colabConfirmed(JSON.stringify(["leave-pool", st.pid]), d.cpYes)) return;
    st.busy = true; st.note = null; render(false);
    try {
      await colabPost(colabPoolApi(st.pid, "/members/leave"), {}, "退出该池");
      const leftLabel = p?.label || st.pid;
      colabClearPoolCache(st.pid);
      cmsg(`已退出 ${leftLabel}，算力资格已取消且正在撤销托管目录权限`);
      colabEnsureLive(true);
      poll();
      if (route().drw?.k === "colabedit") closeDrw();
    } catch (e) {
      if (CED === st) { st.err = colabFriendlyErr(e?.message || e, "退出该池失败"); st.busy = false; }
    }
    render(false);
    return;
  }
  if (act === "cap-mode" && (d.v === "auto" || d.v === "manual")) {
    if (!LIVE || !isOwner) return;
    f.concurrency_mode = d.v;
    return render(false);
  }
  if (act === "pack_policy" && d.v && Object.prototype.hasOwnProperty.call(COLAB_PACK_LABELS, d.v)) {
    if (!LIVE || !isOwner) return;
    f.pack_policy = /** @type {ColabPackPolicy} */ (d.v);
    return render(false);
  }
  if (act === "sub-preset" && d.cu) {
    f.sub_monthly_cu = String(d.cu);
    return render(false);
  }
  if (act === "w-reset") {
    if (!LIVE || !canEditW) return;
    const owner = st.owner || st.pid.replace(/^colab:/, "");
    const members = [owner, ...(st.activeMembers || [])];
    /** @type {Record<string, string>} */
    const nextW = {};
    for (const m of members) nextW[m.toLowerCase()] = "1";
    f.weights = nextW;
    return render(false);
  }
  if (!LIVE || ME?.write === false) return;
  st.note = null;
  if (act === "save") {
    if (st.mode === "members") {
      if (canEditW) return colabSaveWeightsOnly(st);
      return;
    }
    if (isOwner) {
      if (st.hostLoading) return;
      return colabSave(st);
    }
    if (canEditW) return colabSaveWeightsOnly(st);
    return;
  }
  if (act === "public-policy" && d.v && Object.prototype.hasOwnProperty.call(COLAB_PUB_POLICY_LABELS, d.v)) {
    if (!canEditW || st.pubBusy) return;
    st.pubBusy = true; render(false);
    try {
      await colabPost(colabPoolApi(st.pid, "/public-policy"), {public_policy: d.v}, "更新公共资源策略");
      st.publicPolicyOverride = {value: d.v, snapVal: String(p?.public_policy || "submit")};
      st.note = `已将公共资源策略设为「${COLAB_PUB_POLICY_LABELS[d.v]}」`;
      if (CED === st) cmsg(st.note);
      poll();
    } catch (e) {
      if (CED === st) st.err = colabFriendlyErr(/** @type {any} */ (e)?.message || e, "更新公共资源策略失败");
    } finally {
      if (CED === st) { st.pubBusy = false; render(false); }
    }
    return;
  }
  if (act === "pub-withdraw" && d.res) {
    const res = String(d.res);
    if (!colabConfirmed(JSON.stringify(["pub-withdraw", st.pid, res]), d.cpYes)) return;
    st.pubBusy = true; render(false);
    try {
      await colabPost(colabPoolApi(st.pid, "/public"), {action: "withdraw", resource: res}, "撤回投放");
      const rawSubs = Array.isArray(p?.public_submissions) ? p.public_submissions : [];
      const meLow = String(ME?.name || "").toLowerCase();
      const prevKeys = st.publicDrop && st.publicDrop.snapSig === colabPubSubsSig(rawSubs) ? st.publicDrop.keys : [];
      st.publicDrop = {keys: [...new Set([...prevKeys, `${meLow}\0${res}`])], snapSig: colabPubSubsSig(rawSubs)};
      st.note = `已撤回 ${res}`;
      if (CED === st) cmsg(st.note);
      poll();
    } catch (e) {
      if (CED === st) st.err = colabFriendlyErr(/** @type {any} */ (e)?.message || e, "撤回投放失败");
    } finally {
      if (CED === st) { st.pubBusy = false; render(false); }
    }
    return;
  }
  if (act === "pub-reject" && d.res && d.u) {
    if (!isOwner) return;
    const res = String(d.res), u = String(d.u);
    if (!colabConfirmed(JSON.stringify(["pub-reject", st.pid, u, res]), d.cpYes)) return;
    st.pubBusy = true; render(false);
    try {
      await colabPost(colabPoolApi(st.pid, "/public"), {action: "reject", user: u, resource: res}, "拒绝投放");
      const rawSubs = Array.isArray(p?.public_submissions) ? p.public_submissions : [];
      const prevKeys = st.publicDrop && st.publicDrop.snapSig === colabPubSubsSig(rawSubs) ? st.publicDrop.keys : [];
      st.publicDrop = {keys: [...new Set([...prevKeys, `${u.toLowerCase()}\0${res}`])], snapSig: colabPubSubsSig(rawSubs)};
      st.note = `已拒绝 ${u} 投放的 ${res}`;
      if (CED === st) cmsg(st.note);
      poll();
    } catch (e) {
      if (CED === st) st.err = colabFriendlyErr(/** @type {any} */ (e)?.message || e, "拒绝投放失败");
    } finally {
      if (CED === st) { st.pubBusy = false; render(false); }
    }
    return;
  }
  if (!isOwner) return;
  if (act === "send-invites") {
    if (!(st.inviteDraft || []).length) return;
    st.busy = true; render(false);
    try {
      const sent = await colabSendInviteDraft(st);
      st.note = `已向 ${sent.join("、")} 发送邀请，等待对方在看板确认 Google 邮箱`;
      if (CED === st) cmsg(st.note);
    } catch (e) {
      st.err = colabFriendlyErr(e?.message || e, "发送邀请失败");
    } finally {
      st.busy = false;
      if (CED === st && ME?.account) colabLoadMembers(st);
      poll();
      if (CED === st) render(false);
    }
    return;
  }
  if (act === "withdraw-invite" && d.iid) {
    const iid = String(d.iid), u = String(d.u || "");
    if (!colabConfirmed(JSON.stringify(["withdraw-invite", st.pid, iid]), d.cpYes)) return;
    st.memberBusy = {...(st.memberBusy || {}), [iid]: true};
    render(false);
    try {
      await colabPost(colabPoolApi(st.pid, "/members/withdraw"), {invite_id: iid}, "撤回邀请");
      st.pendingInvites = (st.pendingInvites || []).filter(inv => String(inv.invite_id) !== iid);
      st.note = u ? `已撤回发给 ${u} 的邀请` : "已撤回邀请";
      if (CED === st) cmsg(st.note);
      if (CED === st && ME?.account) colabLoadMembers(st);
      poll();
    } catch (e) {
      if (CED === st) st.err = colabFriendlyErr(e?.message || e, "撤回邀请失败");
    } finally {
      if (CED === st) {
        delete st.memberBusy[iid];
        render(false);
      }
    }
    return;
  }
  if (act === "remove-member" && d.u) {
    const u = String(d.u);
    if (!colabConfirmed(JSON.stringify(["remove-member", st.pid, u]), d.cpYes)) return;
    st.memberBusy = {...(st.memberBusy || {}), [u]: true};
    render(false);
    try {
      await colabPost(colabPoolApi(st.pid, "/members/remove"), {user: u}, `移出 ${u}`);
      st.activeMembers = (st.activeMembers || []).filter(x => String(x).toLowerCase() !== u.toLowerCase());
      if (st.origWeights) delete st.origWeights[u.toLowerCase()];
      st.note = `已将 ${u} 移出本池，正在自动撤销其托管 Drive 目录权限`;
      if (CED === st) cmsg(st.note);
      if (CED === st && ME?.account) colabLoadMembers(st);
      poll();
    } catch (e) {
      if (CED === st) st.err = colabFriendlyErr(e?.message || e, "移出成员失败");
    } finally {
      if (CED === st) {
        delete st.memberBusy[u];
        render(false);
      }
    }
    return;
  }
  if (act === "retry-share" && d.u) {
    const u = String(d.u);
    st.memberBusy = {...(st.memberBusy || {}), [u]: true};
    render(false);
    try {
      await colabPost(colabPoolApi(st.pid, "/members/retry-share"), {user: u}, `重试 ${u} 的目录操作`);
      st.note = `已提交 ${u} 的目录权限重试，等待供给端处理`;
      if (CED === st) cmsg(st.note);
      if (CED === st && ME?.account) colabLoadMembers(st);
      poll();
    } catch (e) {
      if (CED === st) st.err = colabFriendlyErr(e?.message || e, "提交目录重试失败");
    } finally {
      if (CED === st) {
        delete st.memberBusy[u];
        render(false);
      }
    }
    return;
  }
  if (st.hostLoading) return;
  if (act === "tok-issue" || act === "tok-revoke") {
    const configured = st.hostView?.provider?.configured ?? p?.provider_info?.configured;
    const action = act === "tok-revoke" ? "revoke" : (configured ? "rotate" : "issue");
    if (action !== "issue" && !colabConfirmed(JSON.stringify([act, st.pid]), d.cpYes)) return;
    st.busy = true; render(false);
    try {
      const j = await colabPost(colabPoolApi(st.pid, "/provider/token"), {action}, "更新令牌");
      st.tokenOnce = j.token || null;
      st.hostView = {...st.hostView, provider: {...st.hostView?.provider, configured: action !== "revoke"}};
      st.note = action === "revoke" ? "已撤销供给端令牌" : "已生成新的供给端令牌，请立即复制保存";
      poll();
    } catch (e) { st.err = colabFriendlyErr(e.message, "更新令牌失败"); }
    if (CED === st) { st.busy = false; render(false); }
  }
}

/* ---------- Colab 自动抢卡调频、状态与记录抽屉（#/colab/grab/<pool_id>，复用 common.js 单端点时间轴） ---------- */
const COLAB_GRAB_MAX_TARGETS = 8;
const COLAB_GRAB_DEFAULT_SETTINGS = {interval_s: 30, default_wait_h: null};
/** @type {{pid: string, loading: boolean, refreshing?: boolean, pendingReload?: boolean, busy: boolean, err: string | null, note: string | null, data: any, cfg: ReturnType<typeof colabGrabSyncCfg> | null} | null} */
let CGRAB = null;
function colabGrabLeave() { CGRAB = null; colabGrabClockSync(); }
// /host 返回生效值。只有没有显式档位、也没有旧池回退时，默认 T4 才表示未限定。
function colabHasFallback(pool) {
  return !!(pool?.gpu_order?.length || pool?.high_mem);
}

function colabConfiguredTargets(data, pool) {
  if (data?.grab?.explicit_targets === false && !colabHasFallback(pool) && data.targets?.length === 1
      && data.targets[0].accel === "T4" && !data.targets[0].high_mem) return [];
  return data?.targets || colabGrabProgressOf(pool).targets;
}

/** @param {ColabGrabHostView["targets"]} targets @param {ColabGrabHostView["accel_specs"]} specs */
function colabGrabDraftTargets(targets, specs) {
  return targets.map(({accel, high_mem}) => ({accel, high_mem: !!high_mem && specs?.[accel]?.supports_high_mem !== false}));
}

/** @param {any} data */
function colabGrabSyncCfg(data) {
  const pool = colabPoolsList().find(p => p.pool_id === data?.pool_id);
  const targets = colabConfiguredTargets(data, pool);
  const s = data?.grab?.settings || {};
  const intervalS = grabIntervalNormSec(s, COLAB_GRAB_DEFAULT_SETTINGS.interval_s);
  const rawDw = s.default_wait_h;
  const dw = (rawDw === null || rawDw === undefined || rawDw === "") ? 0 : Number(rawDw);
  return {
    targets: colabGrabDraftTargets(targets, data?.accel_specs),
    interval_s: String(intervalS),
    default_wait_h: String(Number.isFinite(dw) ? dw : 0),
  };
}
/** @param {any} cfg @returns {number} */
function colabGrabCfgSec(cfg) {
  const parsed = grabIntervalParseSec(cfg?.interval_s);
  return Number.isFinite(parsed) ? parsed : COLAB_GRAB_DEFAULT_SETTINGS.interval_s;
}
/** @param {Element | null} root @param {number} sec */
function colabGrabApplyAxis(root, sec) {
  if (!CGRAB) return;
  if (!CGRAB.cfg) CGRAB.cfg = colabGrabSyncCfg(CGRAB.data);
  CGRAB.cfg.interval_s = String(sec);
  CGRAB.err = null;
  const card = root?.closest?.(".card") || document.getElementById("drwp");
  const inSec = /** @type {HTMLInputElement | null} */ (card?.querySelector?.('input[data-cgrabf="interval_s"]'));
  if (inSec && inSec.value !== CGRAB.cfg.interval_s) inSec.value = CGRAB.cfg.interval_s;
}
bindAxisSlider("colab-grab", {
  read(root) {
    if (!CGRAB || CGRAB.busy || CGRAB.loading) return null;
    const pid = root.getAttribute("data-pid") || "";
    if (pid && CGRAB.pid !== pid) return null;
    const d = CGRAB.data, pSnap = colabPoolsList().find(x => x.pool_id === CGRAB.pid);
    const isOwner = !!(d?.is_owner ?? pSnap?.is_owner);
    const cfg = CGRAB.cfg || colabGrabSyncCfg(d);
    return {
      mode: "single",
      stops: GRAB_INTERVAL_STOPS,
      val: colabGrabCfgSec(cfg),
      snap: grabIntervalSnapSec,
      step: grabIntervalStepSec,
      disabled: !(isOwner && LIVE && ME?.write !== false) || CGRAB.busy || CGRAB.loading,
      formatVal: axisFmtSec,
    };
  },
  preview(root, ch) { colabGrabApplyAxis(root, ch.val); },
  commit(root, ch) { colabGrabApplyAxis(root, ch.val); },
});
// 概览进度变化时补读本地任务与历史。操作、切池或关闭后丢弃旧响应。
function colabDrawerProgress() {
  return CGRAB && JSON.stringify(colabPoolsList().find(p => p.pool_id === CGRAB.pid)?.grab_progress);
}
function colabGrabDrain(st) {
  if (CGRAB === st && st.pendingReload && !st.loading && !st.refreshing && !st.busy) {
    st.pendingReload = false;
    colabGrabLoad(st.pid, true);
  }
}
/** @param {string} pid */
async function colabGrabLoad(pid, background = false) {
  if (!CGRAB || CGRAB.pid !== pid) {
    const pre = D?._colab_host?.[pid] || null;
    CGRAB = {pid, loading: !pre, busy: false, err: null, note: null, data: pre, cfg: pre ? colabGrabSyncCfg(pre) : null};
  }
  const st = CGRAB;
  if (D?._colab_host?.[pid]) {
    st.loading = false;
    st.data = D._colab_host[pid];
    if (!st.cfg) st.cfg = colabGrabSyncCfg(st.data);
    return;
  }
  if (!LIVE) { st.loading = false; return; }
  const before = st.data;
  if (background) {
    if (st.refreshing || st.loading || st.busy) {
      st.pendingReload = true;
      return;
    }
    st.refreshing = true;
  } else { st.loading = true; st.err = null; }
  st.pendingReload = false;
  const deadline = grabReadDeadline();
  try {
    const r = await api(colabPoolApi(pid, "/host"), {cache: "no-store"}, {signal: deadline.signal});
    const j = await r.json();
    if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
    if (background && (st.busy || st.loading || st.data !== before)) return;
    if (CGRAB === st) {
      st.data = j;
      if (!background) st.cfg = colabGrabSyncCfg(j);
    }
  } catch (e) {
    if (background) return;
    if (CGRAB === st) st.err = colabFriendlyErr(e?.message || e, "读取抢卡状态失败");
  } finally {
    deadline.clear();
    if (background) st.refreshing = false;
    else st.loading = false;
    colabGrabDrain(st);
  }
  if (CGRAB === st) render(false);
}
/** @param {HTMLInputElement} el */
function colabGrabInput(el) {
  if (!CGRAB || CGRAB.busy) return;
  const k = el.dataset.cgrabf;
  if (!k) return;
  if (!CGRAB.cfg) CGRAB.cfg = colabGrabSyncCfg(CGRAB.data);
  CGRAB.cfg[k] = el.value;
  CGRAB.err = null;
  if (k === "interval_s") {
    const sec = grabIntervalParseSec(el.value);
    if (Number.isFinite(sec)) {
      const root = el.closest?.(".card")?.querySelector?.('[data-ax="colab-grab"]') || document.querySelector?.('[data-ax="colab-grab"]');
      syncAxisSingle(root, sec);
    }
  }
}
/**
 * @param {string} action
 * @param {string} tid
 * @param {string} [yes]
 */
async function colabGrabAct(action, tid, yes = "") {
  if (!CGRAB || CGRAB.loading || CGRAB.busy || !LIVE || ME?.write === false) return;
  const st = CGRAB;
  if (action.startsWith("gpu-") || action === "save-cfg") {
    if (!st.data?.is_owner || !st.cfg) return;
    if (action.startsWith("gpu-")) {
      const list = st.cfg.targets, i = Number(tid), specs = st.data.accel_specs;
      if (action === "gpu-reset") list.length = 0;
      else if (action === "gpu-add") colabGrabInsertTarget(list, specs, tid);
      else if (action === "gpu-up" || action === "gpu-down") {
        const dest = i + (action === "gpu-up" ? -1 : 1);
        if (list[i] && list[dest]) [list[i], list[dest]] = [list[dest], list[i]];
      } else if (action === "gpu-rm" && list[i]) list.splice(i, 1);
      else if (action === "gpu-mem" && specs?.[list[i]?.accel]?.supports_high_mem) list[i].high_mem = !list[i].high_mem;
      st.note = st.err = null;
      return render(false);
    }
  }
  if (["pause", "cancel"].includes(action) && !colabConfirmed(JSON.stringify([action, st.pid, tid]), yes)) return;
  st.busy = true; st.err = null; st.note = null; render(false);
  try {
    if (action === "save-cfg") {
      const c = st.cfg || colabGrabSyncCfg(st.data);
      const sec = grabIntervalParseSec(c.interval_s);
      const whStr = String(c.default_wait_h ?? "").trim();
      const wh = whStr === "" ? 0 : (/^\d+$/.test(whStr) ? Number(whStr) : NaN);
      if (!Number.isFinite(sec)) {
        throw new Error(`巡检间隔须为 ${GRAB_INTERVAL_MIN_S}–${GRAB_INTERVAL_MAX_S} 的整数秒（15 秒 – 60 分钟）`);
      }
      if (!Number.isInteger(wh) || wh < 0 || wh > 720) {
        throw new Error("默认守候时长须为 0–720 的整数小时（0 表示不限）");
      }
      const pool = colabPoolsList().find(p => p.pool_id === st.pid);
      const specs = st.data.accel_specs;
      const targets = c.targets.length ? colabGrabDraftTargets(c.targets, specs) : null;
      // 显式档位直接供调度和抢卡共用。恢复默认前先清旧回退，避免解除覆盖后旧顺位复活。
      if (specs && !targets && colabHasFallback(pool)) {
        await colabPost(colabPoolApi(st.pid, "/config"), {gpu_order: [], high_mem: false}, "清除旧池顺位");
      }
      await colabPost(colabPoolApi(st.pid, "/grab/settings"),
        {targets: specs ? targets : undefined, interval_s: sec, default_wait_h: wh === 0 ? null : wh}, "保存自动抢卡配置");
      st.note = `已保存自动抢卡配置（巡检间隔 ${axisFmtSec(sec)}）`;
      cmsg("已更新自动抢卡配置");
    } else {
      const isUnfreeze = action === "unfreeze";
      const suffix = isUnfreeze ? "/grab/settings" : `/grab/${encodeURIComponent(action)}`;
      const j = await colabPost(colabPoolApi(st.pid, suffix), isUnfreeze ? {unfreeze: true} : {id: tid}, "操作");
      const msgTxt = isUnfreeze ? "已解除自动申请冻结"
        : action === "try_now" ? (j.dispatched?.length ? "已触发立即试抢并下发申请" : "已触发立即试抢检查")
        : "已更新自动抢卡状态";
      st.note = msgTxt;
      cmsg(msgTxt);
    }
    if (CGRAB === st) await colabGrabLoad(st.pid);
    poll();
  } catch (e) {
    if (CGRAB === st) st.err = colabFriendlyErr(e?.message || e, "更新抢卡状态失败");
  }
  if (CGRAB === st) { st.busy = false; colabGrabDrain(st); render(false); }
}
/** @param {ColabAccelSpec} spec @param {boolean} high @param {{vramMax: number, tflopsMax: number, cuMax: number}} scales */
function colabGrabSpecStrip(spec, high, scales) {
  const isCpu = spec.type === "CPU";
  const capacity = spec.vram_label || `${spec.vram_gb} GB`;
  const vramTxt = isCpu ? "无 GPU" : `${capacity} ${spec.type === "TPU" ? "HBM" : "显存"}`;
  const vramVal = Number(spec.vram_max_gb ?? spec.vram_gb ?? 0);
  const vramBar = !isCpu && vramVal > 0 && scales.vramMax > 0
    ? `<span class="colab-sbar is-vram" style="width:${Math.min(100, Math.max(8, 100 * vramVal / scales.vramMax)).toFixed(1)}%" aria-hidden="true"></span>` : "";
  const tflops = Number(spec.tflops || 0);
  const tfTxt = spec.tflops_label || (tflops > 0 ? `${tflops} TFLOPS` : "纯 CPU");
  const tfBar = !isCpu && tflops > 0 && scales.tflopsMax > 0
    ? `<span class="colab-sbar is-tflops" style="width:${Math.min(100, Math.max(10, 100 * Math.sqrt(tflops / scales.tflopsMax))).toFixed(1)}%" aria-hidden="true"></span>` : "";
  const ram = high && spec.high_ram_gb ? spec.high_ram_gb : spec.ram_gb;
  const ramMain = ram ? `~${esc(ram)} GB` : "固定规格";
  const ramHint = !high && spec.high_ram_gb
    ? `<span class="colab-spec-sep" aria-hidden="true"> · </span><small class="colab-spec-hm">高内存 ~${esc(spec.high_ram_gb)} GB</small>`
    : "";
  const cuRef = Number(spec.cu_rate_ref || 0);
  const cuLv = spec.cu_level || 1;
  const cuBar = cuRef > 0 && scales.cuMax > 0
    ? `<span class="colab-sbar is-cu lv-${cuLv}" style="width:${Math.min(100, Math.max(8, 100 * Math.sqrt(cuRef / scales.cuMax))).toFixed(1)}%" aria-hidden="true"></span>` : "";
  return `<div class="colab-spec num">
    <div class="colab-spec-cell colab-spec-vram" data-lbl="显存"><span class="colab-spec-val">${esc(vramTxt)}</span>${vramBar}</div>
    <div class="colab-spec-cell colab-spec-compute" data-lbl="算力"><span class="colab-spec-val">${esc(tfTxt)}</span>${tfBar}</div>
    <div class="colab-spec-cell colab-spec-ram${high ? " is-high" : ""}" data-lbl="内存" aria-live="polite"><span class="colab-spec-val">${ramMain}</span>${ramHint}</div>
    <div class="colab-spec-cell colab-spec-cu" data-lbl="费率" title="参考消耗"><span class="colab-spec-val">${esc(spec.cu_label)}</span>${cuBar}</div>
  </div>`;
}

/** @param {ColabGrabHostView["targets"]} list @param {ColabGrabHostView["accel_specs"]} specs @param {string} accel @param {number} [idx] */
function colabGrabInsertTarget(list, specs, accel, idx = list.length) {
  if (!accel || !specs?.[accel] || list.length >= COLAB_GRAB_MAX_TARGETS || list.some(t => t.accel === accel)) return false;
  const pos = Math.max(0, Math.min(idx, list.length));
  list.splice(pos, 0, {accel, high_mem: false});
  return true;
}

/** @param {ColabGrabHostView["targets"]} list @param {string} dis @param {ColabGrabHostView["accel_specs"]} specs */
function colabGrabTargetEditor(list, dis, specs) {
  // 旧离线快照没有规格表，只展示已有顺位，不猜测可切换的型号。
  if (!specs) return `<div class="sm">允许机型：${esc(colabGrabTargetsText(list))}</div>`;
  const vals = Object.values(specs);
  const scales = {
    vramMax: Math.max(...vals.map(s => Number(s.vram_max_gb ?? s.vram_gb ?? 0)), 1),
    tflopsMax: Math.max(...vals.map(s => Number(s.tflops || 0)), 1),
    cuMax: Math.max(...vals.map(s => Number(s.cu_rate_ref || 0)), 1),
  };
  const available = Object.keys(specs).filter(a => !list.some(t => t.accel === a));
  const totalRows = list.length + available.length;
  const renderRow = (t, i, selected) => {
    const name = esc(t.accel), spec = specs[t.accel];
    const paired = list.some(other => other !== t && other.accel === t.accel);
    const choose = selected ? `data-cgrab="gpu-rm" data-tid="${i}" checked` : `data-cgrab="gpu-add" data-tid="${name}"`;
    const full = !selected && list.length >= COLAB_GRAB_MAX_TARGETS;
    const canDrag = !dis && totalRows > 1 && (selected || !full);
    const handleTip = selected ? "按住拖动调顺位" : "按住拖入即可勾选并排顺位";
    const handle = `<span class="colab-gpu-hd${canDrag ? "" : " is-disabled"}"${canDrag ? ` data-cgrab-sort ${tip(handleTip)}` : ""} aria-hidden="true">${icon("grip")}</span>`;
    const move = (dir, label, arrow, edge) => `<button type="button" class="btn mini-btn" data-cgrab="gpu-${dir}" data-tid="${i}" aria-label="${label}${name}" title="${label}"${edge ? " disabled" : dis}>${arrow}</button>`;
    const order = selected ? `<span class="colab-gpu-move">${move("up", "上移", "↑", i === 0)}${move("down", "下移", "↓", i === list.length - 1)}</span>` : "";
    const lock = paired ? ' disabled title="请先取消同型号的另一档"' : !selected ? ' disabled title="请先勾选此实例"' : dis;
    const memory = spec?.fixed_high_mem
      ? '<span class="colab-gpu-fixed" title="Colab 仅提供单一高内存规格，无需额外勾选">固定高内存</span>'
      : spec?.supports_high_mem ? `<label class="colab-gpu-mem"><input type="checkbox" aria-label="${name} 高内存" data-cgrab="gpu-mem" data-tid="${i}"${t.high_mem ? " checked" : ""}${lock}>高内存</label>` : "";
    const rankTxt = selected ? `第 ${i + 1} 顺位` : "–";
    const rowAttr = selected ? ` data-cgrab-idx="${i}"` : ` data-cgrab-accel="${name}"`;
    return `<div class="colab-gpu-row${selected ? " is-selected" : ""}" data-cgrab-row${rowAttr} data-mk="accel-${name}${paired ? "-" + t.high_mem : ""}">
      <div class="colab-gpu-head">
        ${handle}<label class="colab-gpu-name"><input type="checkbox" ${choose}${full ? " disabled" : dis}>
          <span class="colab-gpu-rank num">${rankTxt}</span><b>${name}</b>${spec ? `<small>${esc(spec.type)}</small>` : ""}</label>
        ${order}${spec?.model ? `<span class="colab-gpu-model sm mut">${esc(spec.model)}</span>` : ""}
        ${memory}
      </div>
      ${spec ? colabGrabSpecStrip(spec, t.high_mem, scales) : ""}
    </div>`;
  };
  const allRows = [
    ...list.map((t, i) => renderRow(t, i, true)),
    ...available.map((accel, j) => renderRow({accel, high_mem: false}, list.length + j, false)),
  ].join("");
  const rowsWrap = allRows ? `<div class="colab-gpu-rows">${allRows}</div>` : "";
  const specHead = `<div class="colab-spec-hd" aria-hidden="true"><span>显存</span><span>算力 (FP16/BF16)</span><span>内存</span><span>参考费率</span></div>`;
  const canReorder = !dis && totalRows > 1;
  const subHint = !list.length
    ? (canReorder ? "系统默认顺位（T4），可勾选或拖入" : "系统默认顺位（T4）")
    : canReorder ? "拖拽左侧手柄或点 ↑↓ 调顺位，未选机型可直接拖入" : `已选 ${list.length} 档`;
  return `<div class="colab-adv-sec-hd"><b>允许机型与默认顺位</b><span class="sm mut">${subHint}</span><span class="sp"></span>
    <button type="button" class="btn mini-btn" data-cgrab="gpu-reset" data-tid=""${list.length ? dis : " disabled"}>恢复默认顺位</button></div>
    <p class="colab-gpu-desc sm mut">限定本池可自动开启的机型与默认顺位；未勾选的机型不会自动开启。任务行写 <code># gpu=L4,A100</code> 或 <code># vram=</code> 时，会在此范围内优先匹配。</p>
    <div class="colab-gpu-list">${specHead}${rowsWrap}</div>
    <p class="colab-spec-note sm mut">参数与 CU 消耗为参考值；高内存仅扩展系统 RAM（不增显存），以 Colab 实时分配为准。</p>`;
}

// Colab 抢卡策略允许机型拖拽排顺位（复用 common.js 的 sortBind；键盘与触控亦支持 ↑↓ 按钮）
sortBind({handle: ".colab-gpu-hd[data-cgrab-sort]", row: ".colab-gpu-row[data-cgrab-row]", drop(row, from, to) {
  if (!CGRAB || CGRAB.busy || CGRAB.loading || !CGRAB.data?.is_owner || !CGRAB.cfg || !LIVE || ME?.write === false) return;
  const list = CGRAB.cfg.targets, specs = CGRAB.data.accel_specs, selLen = list.length;
  let changed = false;
  if (from >= 0 && from < selLen) {
    const dest = Math.max(0, Math.min(to, selLen - 1));
    if (dest !== from) {
      const [moved] = list.splice(from, 1);
      list.splice(dest, 0, moved);
      changed = true;
    }
  } else if (from >= selLen && to !== from && (to <= selLen || to < from)) {
    const accel = /** @type {HTMLElement} */ (row)?.dataset?.cgrabAccel || "";
    const dest = Math.max(0, Math.min(to, selLen));
    changed = colabGrabInsertTarget(list, specs, accel, dest);
  }
  if (changed) CGRAB.note = CGRAB.err = null;
  if (changed || PENDING) render(false);
}});

/** @param {string} pid */
function colabGrabDrawer(pid) {
  if (!CGRAB || CGRAB.pid !== pid) {
    const pre = D?._colab_host?.[pid] || null;
    CGRAB = {pid, loading: !pre, busy: false, err: null, note: null, data: pre, cfg: pre ? colabGrabSyncCfg(pre) : null};
    const opened = CGRAB;
    Promise.resolve().then(() => { if (CGRAB === opened) colabGrabLoad(pid); });
  }
  const st = CGRAB, d = st.data, grab = d?.grab || {}, tasks = grab.tasks || [], history = grab.history || [];
  const pSnap = colabPoolsList().find(x => x.pool_id === pid);
  const isOwner = !!(d?.is_owner ?? pSnap?.is_owner);
  const canWriteGrab = !!d?.is_owner && LIVE && ME?.write !== false;
  const provObj = d?.provider;
  const provOnline = !!(provObj?.online ?? pSnap?.provider_online);
  const provReconciled = provObj && Object.prototype.hasOwnProperty.call(provObj, "reconciled") ? !!provObj.reconciled : true;
  const now = D.generated || Date.now() / 1000;
  const isFrozen = !!(d?.lease_frozen ?? grab.lease_frozen ?? pSnap?.lease_frozen);
  const provFrozen = !!(d?.provider_frozen ?? pSnap?.provider_frozen);
  const provStatus = typeof d?.provider_status === "string"
    ? d.provider_status
    : (typeof pSnap?.provider_status === "string" ? pSnap.provider_status : null);
  // 严格按调用者角色投影：普通成员绝不从旧缓存补齐池主专属风险字段
  const drawerPool = {
    pool_id: pid,
    is_owner: isOwner,
    provider_online: d && Object.prototype.hasOwnProperty.call(d, "provider_online") ? !!d.provider_online : provOnline,
    provider_status: provStatus || undefined,
    provider_frozen: provFrozen,
    lease_frozen: isFrozen,
    provider_info: provObj || pSnap?.provider_info || null,
    ...(isOwner ? {
      supply_alert: d && Object.prototype.hasOwnProperty.call(d, "supply_alert") ? d.supply_alert : pSnap?.supply_alert,
      managed_unconfirmed: d && Object.prototype.hasOwnProperty.call(d, "managed_unconfirmed") ? d.managed_unconfirmed : pSnap?.managed_unconfirmed,
      guarded_count: d && Object.prototype.hasOwnProperty.call(d, "guarded_count") ? d.guarded_count : pSnap?.guarded_count,
      rescue_count: d && Object.prototype.hasOwnProperty.call(d, "rescue_count") ? d.rescue_count : pSnap?.rescue_count,
      rescue_until: d && Object.prototype.hasOwnProperty.call(d, "rescue_until") ? d.rescue_until : pSnap?.rescue_until,
      rescue_hard_until: d && Object.prototype.hasOwnProperty.call(d, "rescue_hard_until") ? d.rescue_hard_until : pSnap?.rescue_hard_until,
    } : {}),
  };
  const supplyBanner = colabSupplyBanner(drawerPool, now, {surface: "drawer"});
  const rlUntil = d?.grab && Object.prototype.hasOwnProperty.call(d.grab, "rate_limit_until")
    ? d.grab.rate_limit_until
    : pSnap?.grab_progress?.rate_limit_until;
  const frozenDesc = provFrozen
    ? "请核实已开会话状态后再解冻恢复；供给端同时离线冻结，解冻后仍需等待供给端恢复核对。"
    : "请核实已开会话状态后再解冻恢复。";
  const frozenBar = isFrozen
    ? `<div class="lanbar bad" style="margin-bottom:8px"><b>主备切换已冻结本池自动申请</b><span>${esc(frozenDesc)}</span><span class="sp"></span>${canWriteGrab ? `<button type="button" class="btn mini-btn pri" data-cgrab="unfreeze" data-tid=""${st.busy ? " disabled" : ""}>解除冻结</button>` : ""}</div>`
    : "";
  const cfg = st.cfg || colabGrabSyncCfg(d);
  const axSec = colabGrabCfgSec(cfg);
  const disCfg = !canWriteGrab || st.busy || st.loading ? " disabled" : "";
  const axisHtml = renderGrabIntervalAxis({
    kind: "colab-grab",
    id: `cgrab-ax-${pid}`,
    val: axSec,
    headerLeft: "固定巡检间隔",
    ariaLabel: "Colab 自动抢卡固定巡检间隔调节",
    disabled: !!disCfg,
    meta: {pid},
  });
  const cfgSec = `<section class="card">
    <div class="chd wrap"><b>机型与巡检</b></div>
    ${canWriteGrab ? colabGrabTargetEditor(cfg.targets, disCfg, d.accel_specs) : `<div class="sm">允许机型：${esc(colabGrabTargetsText(d?.targets || pSnap?.grab_progress?.targets))} · 巡检间隔 ${axisFmtSec(axSec)} · 默认守候 ${Number(cfg.default_wait_h) ? esc(cfg.default_wait_h) + " 小时" : "不限"}</div>`}
    ${canWriteGrab ? `
    ${axisHtml}
    <div class="sm mut grab-axis-note">默认 30 秒，最低 15 秒（再低可能触发官方限流）</div>
    <div class="colab-grab-cfg">
      <label class="colab-num-field">
        <span class="colab-field-lbl">巡检间隔（秒）</span>
        <input class="ain" type="number" inputmode="numeric" min="15" max="3600" step="1" data-cgrabf="interval_s" value="${esc(cfg.interval_s)}"${disCfg}>
        <span class="colab-field-hint">15–3600 秒（可拖动时间轴或微调）</span>
      </label>
      <label class="colab-num-field">
        <span class="colab-field-lbl">默认守候（时）</span>
        <input class="ain" type="number" min="0" max="720" step="1" data-cgrabf="default_wait_h" value="${esc(cfg.default_wait_h)}"${disCfg}>
        <span class="colab-field-hint">0 表示不限</span>
      </label>
    </div>
    <div class="rn" style="margin-top:8px"><button type="button" class="btn mini-btn pri" data-cgrab="save-cfg" data-tid=""${disCfg}>保存抢卡策略</button></div>` : ""}
  </section>`;

  const drawerSupply = colabSupplyMeta(drawerPool, now);
  const actCtx = {
    canManage: canWriteGrab,
    leaseFrozen: isFrozen,
    providerFrozen: provFrozen,
    providerStatus: drawerSupply.kind === "unconfigured" ? null : provStatus,
    rateLimitUntil: rlUntil,
    providerOnline: provOnline,
    providerReconciled: provReconciled,
    busy: st.busy,
    now,
  };
  const rows = tasks.length ? tasks.map(t => {
    const stMeta = colabGrabStatusMeta(t.status);
    const reasonMeta = colabGrabReasonMeta(t.last_reason);
    const reasonTag = reasonMeta && t.last_reason === "session_cap"
      ? `<span class="badge ${reasonMeta.cls} tag-sm">${esc(reasonMeta.label)}</span>`
      : "";
    const att = ["tripped", "needs_reconcile", "cleanup_failed"].includes(t.status);
    const acts = colabGrabActionBtns(pid, t, actCtx, "drawer");
    const noteTxt = colabFriendlyErr(t.last_err || t.last_note || t.reason || (reasonMeta ? reasonMeta.note : ""), "");
    const tryN = Math.max(Number(t.try_count || 0), Number(t.err_count || 0) + (t.attempt ? 1 : 0));
    const metaBits = [
      colabGrabTargetsText(t.targets || d?.targets, t.matched_target),
      tryN > 0 ? `第 ${tryN} 次尝试` : "尚未尝试",
      t.next_retry_at && Number(t.next_retry_at) > now ? `下次重试 ${tsHM(Number(t.next_retry_at))}` : "",
    ].filter(Boolean).join(" · ");
    return `<div class="grab-card${att ? " grab-att" : ""}">
      <div class="chd wrap"><b>${esc(t.job_name || t.accel || t.id)}</b><span class="badge ${stMeta.cls}">${esc(stMeta.label)}</span>${reasonTag}<span class="sp"></span>${acts}</div>
      <div class="sm mut num" style="margin-top:3px">${esc(metaBits)}</div>
      ${noteTxt ? `<div class="sm mut" style="margin-top:4px">${esc(noteTxt)}</div>` : ""}
    </div>`;
  }).join("") : `<div class="empty colab-queue-empty">${st.loading ? "正在读取抢卡状态…" : "当前没有活跃或异常的自动抢卡任务。"}</div>`;

  const histHtml = history.length ? history.slice(0, 15).map(h => {
    const hm = colabGrabStatusMeta(h.status);
    const note = colabFriendlyErr(h.last_err || h.last_note || "", "");
    return `<div class="colab-grab-hist-row sm">
      <div class="colab-grab-hist-top"><b>${esc(h.job_name || h.id)}</b><span class="badge ${hm.cls} tag-sm">${esc(hm.label)}</span><span class="sp"></span><span class="mut num">${esc(tsNear(h.done_at || h.updated_at))}</span></div>
      ${note ? `<div class="mut">${esc(note)}</div>` : ""}
    </div>`;
  }).join("") : `<div class="sm mut">暂无近期申请记录。</div>`;

  if (LIVE) setTimeout(colabGrabClockSync, 0);
  return dHead(`<span class="fav">${icon("zap")}</span>`, `Colab 抢卡策略 · ${esc(pid)}`, "限定允许开启的机型与默认顺位，有排队自动按需申请", "", helpTip("colab_queue_grab"))
    + `<div class="db">${st.err ? `<div class="rn-err">${esc(st.err)}</div>` : ""}${st.note ? `<div class="rn-state">${esc(st.note)}</div>` : ""}${supplyBanner}${frozenBar}${cfgSec}<section class="card"><div class="chd"><b>当前抢卡任务</b></div>${rows}</section><section class="card"><div class="chd"><b>近期抢卡记录</b></div><div class="colab-grab-hist">${histHtml}</div></section></div>`
    + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>关闭</button></div></footer>`;
}

/** 提交「接受邀请」弹窗表单（校验必填 Google 邮箱并调用 POST /members/accept）。 @param {string} pid @param {string} iid */
async function colabInvAcceptSubmit(pid, iid) {
  if (!LIVE || !ME?.account || !pid || !iid || !popIs("colab-inv-accept", iid)) return;
  if (COLAB_LIVE.busyKey === iid) return;
  const inputEl = /** @type {HTMLInputElement | null} */ (document.getElementById("cbinv-ge"));
  const rawEmail = String(POP?.draft?.ge ?? inputEl?.value ?? "").trim();
  if (!rawEmail) {
    POP.err = "接受邀请须填写本人 Google 邮箱";
    return render(false);
  }
  const invObj = colabInvitationsList().find(x => String(x.invite_id) === iid);
  COLAB_LIVE.busyKey = iid;
  POP.err = null;
  render(false);
  try {
    await colabPost(colabPoolApi(pid, "/members/accept"), {invite_id: iid, google_email: rawEmail}, "接受邀请");
    popClose();
    colabDropLocalInvitation(iid);
    if (typeof accLoad === "function") accLoad("googleEmail");
    cmsg(`已加入 ${invObj?.label || pid}，立即具备算力使用资格，个人 Drive 目录正在自动共享`);
    await colabEnsureLive(true);
    poll();
  } catch (e) {
    const msg = colabFriendlyErr(e?.message || e, "接受邀请失败");
    if (popIs("colab-inv-accept", iid)) POP.err = msg;
    else cmsg(`操作失败：${msg}`);
    if (/已结束|不存在|失效|已入池/.test(msg)) colabEnsureLive(true);
  } finally {
    if (COLAB_LIVE.busyKey === iid) COLAB_LIVE.busyKey = null;
    render(false);
  }
}

/* ---------- 主屏队列、抢卡、热卡与供给端轻量写动作 ---------- */
/**
 * @param {string} act
 * @param {Record<string, any>} [d]
 */
async function colabPoolAct(act, d = {}) {
  if (act === "racks-tab" && d.cpid) {
    COLAB_RACKS_TAB[String(d.cpid)] = d.tab === "history" ? "history" : "live";
    render(false);
    return;
  }
  if (act === "guide-role") {
    const r = d.role === "member" || d.role === "owner" ? d.role : null;
    COLAB_GUIDE_ROLE = !r || COLAB_GUIDE_ROLE === r ? null : r;
    render(false);
    return;
  }
  if (act === "focus-invites") {
    const sec = document.querySelector('[data-colab-inv-sec="1"]');
    if (sec && typeof sec.scrollIntoView === "function") sec.scrollIntoView({behavior: "smooth", block: "nearest"});
    return;
  }
  if (act === "ge-edit") {
    const k = String(d.geKey || "guide");
    COLAB_GE_INLINE.editingKey = k;
    COLAB_GE_INLINE.drafts[k] = typeof accGoogleEmail === "function" ? accGoogleEmail() : "";
    COLAB_GE_INLINE.touched[k] = false;
    if (typeof ACC !== "undefined") { ACC.err = null; ACC.msg = null; }
    FFOCUS = colabGeInputId(k);
    render(false);
    return;
  }
  if (act === "ge-cancel") {
    const k = String(d.geKey || "guide");
    if (COLAB_GE_INLINE.editingKey === k) COLAB_GE_INLINE.editingKey = null;
    delete COLAB_GE_INLINE.drafts[k];
    delete COLAB_GE_INLINE.touched[k];
    if (typeof ACC !== "undefined" && ACC.err?.k === `colab-ge:${k}`) ACC.err = null;
    render(false);
    return;
  }
  if (act === "ge-save") {
    return colabGuideEmailSave(String(d.geKey || "guide"));
  }
  if (act.startsWith("oauth-")) return colabDriveOauthAct(act, d);
  if (!LIVE) return;
  const pid = d.cpid || "";
  if (act === "inv-reload") {
    return colabEnsureLive(true);
  }
  if (act === "inv-accept-open") {
    if (!ME?.account || !d.iid) return;
    const iid = String(d.iid);
    const knownGe = typeof accGoogleEmail === "function" ? accGoogleEmail() : "";
    popToggle("colab-inv-accept", iid, {route: location.hash, pid, draft: {ge: knownGe}, touched: false, err: null});
    if (POP && typeof accLoad === "function" && (!ACC.at?.googleEmail || ACC.googleEmailUser !== ME.name)) {
      accLoad("googleEmail");
    }
    if (POP) FFOCUS = "cbinv-ge";
    return render(false);
  }
  if (act === "inv-accept-go") {
    return colabInvAcceptSubmit(pid, String(d.iid || ""));
  }
  if (act === "inv-decline") {
    if (!ME?.account || !pid || !d.iid) return;
    const iid = String(d.iid);
    if (!colabConfirmed(JSON.stringify(["inv-decline", pid, iid]), d.cpYes)) return;
    COLAB_LIVE.busyKey = iid;
    render(false);
    try {
      await colabPost(colabPoolApi(pid, "/members/decline"), {invite_id: iid}, "拒绝邀请");
      colabDropLocalInvitation(iid);
      cmsg("已拒绝该 Colab 池邀请");
      await colabEnsureLive(true);
      poll();
    } catch (e) {
      cmsg(`操作失败：${colabFriendlyErr(e?.message || e)}`);
      colabEnsureLive(true);
    } finally {
      if (COLAB_LIVE.busyKey === iid) COLAB_LIVE.busyKey = null;
      render(false);
    }
    return;
  }
  if (act === "leave-pool") {
    const poolObj = colabPoolsList().find(x => x.pool_id === pid);
    if (!ME?.account || !pid || poolObj?.is_owner) return;
    if (!colabConfirmed(JSON.stringify(["leave-pool", pid]), d.cpYes)) return;
    COLAB_LIVE.busyKey = pid;
    render(false);
    try {
      await colabPost(colabPoolApi(pid, "/members/leave"), {}, "退出该池");
      const leftLabel = poolObj?.label || pid;
      colabClearPoolCache(pid);
      cmsg(`已退出 ${leftLabel}，算力资格已取消且正在撤销托管目录权限`);
      await colabEnsureLive(true);
      poll();
    } catch (e) {
      cmsg(`操作失败：${colabFriendlyErr(e?.message || e)}`);
    } finally {
      if (COLAB_LIVE.busyKey === pid) COLAB_LIVE.busyKey = null;
      render(false);
    }
    return;
  }
  if (!ME?.write) return;
  const poolObj = colabPoolsList().find(x => x.pool_id === pid);
  try {
    if (["kill-keep", "release", "q-rm"].includes(act)) {
      if (!canControlPoolJob({project: d.proj}) || !d.proj || !d.jobs || !d.job) return;
      const id = act === "q-rm" ? d.jid : d.managed === "1" && d.aid;
      if (!id) return;
      if (!colabConfirmed(colabJobKey(act, pid, d.proj, d.jobs, d.job, id), d.cpYes)) return;
      render(false);
    }
    if (act === "release-warm") {
      if (!poolObj?.is_owner) return;
      const keyId = d.sname || d.hid || "";
      if (!keyId) return;
      const matchWc = (poolObj.warm_cards || []).find(c =>
        c && c.state === "warm_idle"
        && (d.sname ? String(c.session_name || "") === d.sname : String(c.host_id || "") === d.hid)
        && (!d.hid || !c.host_id || String(c.host_id) === d.hid),
      );
      if (!matchWc) return;
      if (!colabConfirmed(JSON.stringify(["release-warm", pid, keyId]), d.cpYes)) return;
      render(false);
      const j = await colabPost(colabPoolApi(pid, "/cards/release"), {session_name: d.sname || undefined, host_id: d.hid || undefined}, "立即释卡");
      cmsg(j.result_held
        ? "当前实例有未确认的实验结果，已转入结果抢救保护，暂未停止实例"
        : (j.already_releasing ? "该热卡已在释放中" : `已下发立即释卡指令（${j.session_name || keyId}）`));
    } else if (act === "sync-provider") {
      if (!poolObj?.is_owner || COLAB_SYNCING[pid]) return;
      COLAB_SYNCING[pid] = true;
      render(false);
      try {
        const j = await colabPost(colabPoolApi(pid, "/sync"), {}, "同步余额与会话");
        cmsg(j.msg || "已通知本机供给端立即同步余额与会话");
      } finally {
        COLAB_SYNCING[pid] = false;
      }
    } else if (act.startsWith("grab-")) {
      if (!poolObj?.is_owner || COLAB_GRAB_BUSY[pid]) return;
      const sub = act.slice(5);
      const tid = d.tid || "";
      if (["pause", "cancel"].includes(sub)) {
        if (!tid || !colabConfirmed(JSON.stringify([act, pid, tid]), d.cpYes)) return;
      }
      COLAB_GRAB_BUSY[pid] = true;
      render(false);
      try {
        if (sub === "unfreeze") {
          await colabPost(colabPoolApi(pid, "/grab/settings"), {unfreeze: true}, "解除冻结");
          cmsg("已解除自动申请冻结");
        } else {
          const apiSub = sub === "try" ? "try_now" : sub;
          const j = await colabPost(colabPoolApi(pid, `/grab/${encodeURIComponent(apiSub)}`), {id: tid}, "自动抢卡操作");
          cmsg(apiSub === "try_now"
            ? (j.dispatched?.length ? "已触发立即试抢并下发申请" : "已触发立即试抢检查")
            : apiSub === "pause" ? "已暂停该项自动抢卡"
            : apiSub === "resume" ? "已恢复自动抢卡"
            : apiSub === "cancel" ? "已取消本次自动抢卡申请"
            : "已向本机供给端下发只读核对");
        }
      } finally {
        COLAB_GRAB_BUSY[pid] = false;
      }
    } else if (act === "adopt") {
      await colabPost(colabPoolApi(pid, "/adopt"), {session_name: d.sname, host_id: d.hid || undefined, instance_id: d.iid || undefined}, "收编");
      cmsg(`已将手工会话 ${d.sname} 收编入 ${pid}`);
    } else if (act === "kill-keep" || act === "release") {
      await colabPost("api/queue/kill", {
        project: d.proj, host: `${pid}:${d.jobs}`, job: d.job, attempt_id: d.aid, release: act === "release",
      }, "停止");
      cmsg(act === "release" ? "已下发停止并释放实例" : "已下发停单保卡，等待热卡复位");
    } else if (act === "q-top") {
      if (!d.before || d.before === d.job) return;
      await colabPost("api/queue/move", {
        project: d.proj,
        from_host: pid,
        from_jobs: d.jobs,
        to_host: pid,
        to_jobs: d.jobs,
        job: d.job,
        before: d.before,
      }, "置顶");
      cmsg(`已将 ${d.job} 置顶`);
    } else if (act === "q-rm") {
      await colabPost("api/queue/rm", {project: d.proj, host: pid, jobs: d.jobs, job: d.job, job_id: Number(d.jid)}, "取消");
      cmsg(`已取消排队任务 ${d.job}`);
    }
    poll();
  } catch (e) {
    cmsg(`操作失败：${colabFriendlyErr(e?.message || e)}`);
  }
  render(false);
}

/* ---------- 管理员团队 Google Drive OAuth 客户端配置（#1239，仅管理员可见，绝不回显明文 secret） ---------- */
/** @type {{user: string | null, data: any, loading: boolean, loaded: boolean, draftId: number, mode: "json" | "manual", rawJson: string, clientId: string, clientSecret: string, appName: string, busy: boolean, err: string | null, reqId: number}} */
const COLAB_OAUTH = {
  user: null, data: null, loading: false, loaded: false, draftId: 0,
  mode: "json", rawJson: "", clientId: "", clientSecret: "", appName: "",
  busy: false, err: null, reqId: 0,
};

function colabDriveOauthReset() {
  COLAB_OAUTH.reqId += 1;
  COLAB_OAUTH.user = null;
  COLAB_OAUTH.data = null;
  COLAB_OAUTH.loading = false;
  COLAB_OAUTH.loaded = false;
  COLAB_OAUTH.busy = false;
  colabDriveOauthLeave();
}

// 摘要跨抽屉保留，表单内容与异步文件读取只属于本次打开。
function colabDriveOauthLeave() {
  COLAB_OAUTH.draftId += 1;
  oauthReader = null;
  COLAB_OAUTH.mode = "json";
  COLAB_OAUTH.rawJson = "";
  COLAB_OAUTH.clientId = "";
  COLAB_OAUTH.clientSecret = "";
  COLAB_OAUTH.appName = "";
  COLAB_OAUTH.err = null;
}

/** @param {boolean} [force] */
async function colabDriveOauthLoad(force = false) {
  if (!LIVE || ME?.role !== "admin") return;
  const user = ME?.name || null;
  if (COLAB_OAUTH.user !== user) {
    colabDriveOauthReset();
    COLAB_OAUTH.user = user;
  }
  if (!force && (COLAB_OAUTH.loading || COLAB_OAUTH.loaded)) return;
  const reqId = ++COLAB_OAUTH.reqId;
  COLAB_OAUTH.loading = true;
  COLAB_OAUTH.err = null;
  try {
    const r = await api("api/colab/drive-oauth-client", {cache: "no-store"});
    const j = await r.json().catch(() => ({}));
    if (COLAB_OAUTH.reqId !== reqId || ME?.name !== user) return;
    if (r.status === 404) {
      // 静态离线预览或旧版看板无该接口时静默退回未配置/只读摘要，绝不裸吐原始 HTTP 404
      COLAB_OAUTH.data = D?._colab_drive_oauth_client || {configured: false, can_manage: ME?.entry !== "public"};
      COLAB_OAUTH.loaded = true;
      COLAB_OAUTH.err = null;
      return;
    }
    if (!r.ok) {
      COLAB_OAUTH.err = (typeof j?.error === "string" && j.error.trim())
        ? j.error.trim()
        : "读取团队 OAuth 客户端状态失败，请稍后重试";
      return;
    }
    COLAB_OAUTH.data = j;
    COLAB_OAUTH.loaded = true;
    COLAB_OAUTH.err = null;
  } catch (e) {
    if (COLAB_OAUTH.reqId !== reqId || ME?.name !== user) return;
    const msg = String(e?.message || "");
    COLAB_OAUTH.err = /^HTTP\s+\d+/i.test(msg)
      ? "读取团队 OAuth 客户端状态失败，请稍后重试"
      : colabFriendlyErr(msg || e, "读取团队 OAuth 客户端状态失败");
  } finally {
    if (COLAB_OAUTH.reqId === reqId && ME?.name === user) {
      COLAB_OAUTH.loading = false;
      render(false);
    }
  }
}

/** @param {HTMLInputElement | HTMLTextAreaElement} el */
function colabDriveOauthInput(el) {
  const k = el.dataset?.coauth || "";
  if (k === "raw_json") { oauthReader = null; COLAB_OAUTH.rawJson = el.value; }
  else if (k === "client_id") COLAB_OAUTH.clientId = el.value;
  else if (k === "client_secret") COLAB_OAUTH.clientSecret = el.value;
  else if (k === "app_name") COLAB_OAUTH.appName = el.value;
  if (COLAB_OAUTH.err) colabDriveOauthFormError(null);
}

/** @param {string | null} message */
function colabDriveOauthFormError(message) {
  COLAB_OAUTH.err = message;
  const alert = document.getElementById("coauth-error");
  if (alert) {
    alert.textContent = message || "";
    alert.hidden = !message;
  }
}

/** @type {FileReader | null} */
let oauthReader = null;

/** @param {DragEvent} e */
function colabDriveOauthDrop(e) {
  const t = /** @type {HTMLTextAreaElement} */ (e.target);
  if (t?.dataset?.coauth !== "raw_json" || !e.dataTransfer?.types.includes("Files")) return;
  e.preventDefault();
  if (e.type === "drop" && !t.disabled) colabDriveOauthPickFile(e.dataTransfer.files[0]);
}

/** @param {File} file */
function colabDriveOauthPickFile(file) {
  if (!file || DKEY !== "colaboauth:" || COLAB_OAUTH.busy) return;
  oauthReader = null;
  if (file.size > 65536) {
    colabDriveOauthFormError("所选 JSON 文件过大（须不超过 64 KiB）");
    return;
  }
  const reader = oauthReader = new FileReader();
  reader.onload = () => {
    if (oauthReader !== reader) return;
    oauthReader = null;
    COLAB_OAUTH.rawJson = String(reader.result || "");
    // 编辑中 render(false) 会延后，直接更新当前文本框，保留焦点。
    const box = /** @type {HTMLTextAreaElement | null} */ (document.getElementById("coauth-json"));
    if (box) box.value = COLAB_OAUTH.rawJson;
    colabDriveOauthFormError(null);
  };
  reader.onerror = () => {
    if (oauthReader !== reader) return;
    oauthReader = null;
    colabDriveOauthFormError("读取本地 JSON 文件失败");
  };
  reader.readAsText(file, "utf-8");
}

/**
 * 解析管理员团队 Google Drive OAuth 配置状态（仅管理员可见；在线态首次异步拉取未返回前暂返 null 防顶部闪烁）。
 * @returns {any}
 */
function colabDriveOauthInfo() {
  if (ME?.role !== "admin") return null;
  if (LIVE && !COLAB_OAUTH.loaded && !COLAB_OAUTH.loading && !COLAB_OAUTH.err) {
    setTimeout(() => colabDriveOauthLoad(false), 0);
  }
  if (LIVE) {
    if (!COLAB_OAUTH.data && !COLAB_OAUTH.loaded && !COLAB_OAUTH.err) return null;
    return COLAB_OAUTH.data || {configured: false, can_manage: ME?.entry !== "public"};
  }
  return D?._colab_drive_oauth_client || COLAB_OAUTH.data || {configured: false, can_manage: true};
}

/**
 * Colab 页顶栏右侧二级按钮（仅管理员且已配置时渲染，紧邻「立即采集」，点击打开抽屉）。
 * @returns {string}
 */
function colabDriveOauthTopBtn() {
  const info = colabDriveOauthInfo();
  if (!info?.configured) return "";
  const masked = String(info.client_id_masked || "");
  const appNm = String(info.app_name || "");
  const tipTxt = `团队 Drive OAuth 已配置${appNm ? `（${appNm}）` : ""}${masked ? ` · ${masked}` : ""}`;
  return `<button type="button" class="btn" data-colab-oauth-btn="1" data-drw="${DH.colaboauth()}" aria-label="Drive 设置"${COLAB_OAUTH.busy ? " disabled" : ""} ${tip(tipTxt)}>${icon("cloud")}<span class="dsk">Drive 设置</span></button>`;
}

function colabDriveOauthWritable(info) {
  return !LIVE || (ME?.entry !== "public" && ME?.write !== false && info.can_manage !== false);
}

function colabDriveOauthAdminBar() {
  const info = colabDriveOauthInfo();
  if (!info || info.configured) return "";
  if (LIVE && !COLAB_OAUTH.loaded && COLAB_OAUTH.err) return `<div class="lanbar bad">${esc(COLAB_OAUTH.err)}</div>`;
  const action = colabDriveOauthWritable(info)
    ? `<button type="button" class="btn mini-btn pri" data-drw="${DH.colaboauth()}">配置 OAuth 客户端</button>`
    : "请从内网管理员入口配置";
  return `<section class="lanbar wrap sm" data-colab-oauth-admin="1" data-configured="0">
    <b>团队 Google Drive OAuth 未配置</b><span>配置桌面应用 OAuth Client ID 后，成员即可直接运行 <code>labmon colab drive-login</code></span>
    <span class="sp"></span>${action}</section>`;
}

function colabDriveOauthDrawer() {
  if (ME?.role !== "admin") return "";
  const info = colabDriveOauthInfo(), st = COLAB_OAUTH;
  const head = dHead(`<span class="fav">${icon("cloud")}</span>`, "团队 Google Drive OAuth", "桌面应用客户端");
  if (!info) return head + '<div class="db mut">正在读取配置…</div>';
  if (!st.loaded && st.err && LIVE) return head + `<div class="db"><div class="rn-err">${esc(st.err)}</div></div>`;
  const summary = info.configured ? `<section class="coauth-summary sm">
    <div class="row wrap"><span class="badge b-ok tag-sm">已配置</span><b>${esc(info.app_name || "未命名应用")}</b></div>
    <code>Client ID · ${esc(info.client_id_masked || "—")}</code></section>` : "";
  const start = head + `<div class="db coauth">${summary}`;
  if (!colabDriveOauthWritable(info)) return start + '<div class="sm mut">请使用有写权限的管理员账号从内网修改配置</div></div>';
  const json = st.mode === "json", dis = st.busy ? " disabled" : "";
  const fields = json
    ? `<div class="field">
        <div class="row wrap"><label for="coauth-json">桌面应用 JSON</label><span class="sp"></span>
          <button type="button" class="btn mini-btn" data-cp-act="oauth-file"${dis}>从文件导入…</button>
          <input id="coauth-file" type="file" accept=".json,application/json" data-coauth-file="1" hidden${dis}>
        </div>
        <textarea id="coauth-json" class="ain mono" rows="4" spellcheck="false" autocomplete="off" data-coauth="raw_json" placeholder="粘贴 JSON 内容，或将 JSON 文件拖到这里"${dis}>${esc(st.rawJson)}</textarea>
      </div>`
    : `<label>Client ID<input class="ain mono" autocomplete="off" data-coauth="client_id" value="${esc(st.clientId)}" placeholder="123456-xxxx.apps.googleusercontent.com"${dis}></label>
       <label>Client Secret<input class="ain mono" type="password" autocomplete="new-password" data-coauth="client_secret" value="${esc(st.clientSecret)}"${dis}></label>`;
  const clear = info.configured ? colabConfirmBtn(JSON.stringify(["oauth-clear"]), `data-cp-act="oauth-clear"${dis}`,
    "清除 OAuth 配置", "清除后，本机未单独配置客户端的成员将无法新登录（已登录凭据不受影响）。") : "";
  return start + `
    <div class="seg form-seg" role="group" aria-label="填写方式">
      <button type="button" class="${json ? "on" : ""}" aria-pressed="${json}" data-cp-act="oauth-mode" data-mode="json"${dis}>JSON 导入</button>
      <button type="button" class="${json ? "" : "on"}" aria-pressed="${!json}" data-cp-act="oauth-mode" data-mode="manual"${dis}>手动填写</button>
    </div>
    <div class="aform" data-colab-oauth-form="1">
      ${fields}
      <label>应用名（可选）<input class="ain" maxlength="80" data-coauth="app_name" value="${esc(st.appName)}" placeholder="如 LabMon Drive"${dis}></label>
      <div id="coauth-error" role="alert" class="rn-err"${st.err ? "" : " hidden"}>${esc(st.err)}</div>
      <button type="button" class="btn pri" data-cp-act="oauth-save"${dis}>${st.busy ? "处理中…" : "保存配置"}</button>
    </div>
    <details class="dfold"><summary>如何获取 Google Cloud 桌面应用 JSON？</summary>
      <ol class="sm mut">
        <li>在 Google Cloud 启用 <b>Google Drive API</b>；</li>
        <li>在 <b>Google Auth Platform → 客户端</b> 创建「<b>桌面应用（Desktop app）</b>」并下载 JSON；</li>
        <li>在 <b>目标对象</b> 点击「<b>发布应用（Publish app）</b>」，避免测试态 7 天过期与手动加名单；</li>
        <li>首次浏览器授权若提示未验证应用，点击 <b>高级 → 转至应用（不安全）→ 继续</b>。</li>
      </ol>
    </details>
    ${clear ? `<div class="coauth-danger">${clear}</div>` : ""}
  </div>`;
}

/** @param {string} act @param {Record<string, any>} [d] */
async function colabDriveOauthAct(act, d = {}) {
  const st = COLAB_OAUTH, info = colabDriveOauthInfo();
  if (DKEY !== "colaboauth:" || !info || !colabDriveOauthWritable(info) || st.busy) return;
  if (act === "oauth-file") return document.getElementById("coauth-file")?.click();
  oauthReader = null;
  if (act === "oauth-mode") {
    st.mode = d.mode === "manual" ? "manual" : "json";
    st.err = null;
    return render(false);
  }
  if (!LIVE) return;
  const clear = act === "oauth-clear";
  if (clear) {
    if (!info.configured || !colabConfirmed(JSON.stringify(["oauth-clear"]), d.cpYes)) return;
  } else if (act !== "oauth-save") return;
  const body = st.mode === "manual"
    ? {client_id: st.clientId.trim(), client_secret: st.clientSecret.trim(), app_name: st.appName.trim()}
    : {raw_json: st.rawJson.trim(), app_name: st.appName.trim()};
  if (!clear && (st.mode === "manual" ? !body.client_id || !body.client_secret : !body.raw_json)) {
    st.err = st.mode === "manual" ? "请同时填写 Client ID 与 Client Secret" : "请先粘贴或选择从 Google Cloud 下载的桌面应用 JSON";
    return render(false);
  }
  const {reqId, draftId} = st;
  st.busy = true;
  st.err = null;
  render(false);
  try {
    const url = "api/colab/drive-oauth-client";
    let summary;
    if (clear) {
      const r = await api(url, {method: "DELETE", headers: {"Content-Type": "application/json", "X-Labmon-Req": "1"}, body: "{}"});
      summary = await r.json().catch(() => ({}));
      if (r.status === 404) throw new Error("当前入口不支持修改团队 OAuth 配置，请从内网入口操作");
      if (!r.ok) throw new Error(summary.error || "清除团队 OAuth 配置失败，请稍后重试");
    } else {
      summary = await colabPost(url, body, "保存团队 OAuth 配置");
    }
    if (reqId !== st.reqId) return;
    st.data = summary;
    st.loaded = true;
    cmsg(clear ? "已清除团队 Google Drive OAuth 客户端配置" : `已保存团队 Google Drive OAuth 客户端配置（${summary.client_id_masked || "已就绪"}）`);
    if (draftId === st.draftId) closeDrw();
  } catch (e) {
    if (draftId === st.draftId) st.err = colabFriendlyErr(e?.message || e, clear ? "清除团队 OAuth 配置失败" : "保存团队 OAuth 配置失败");
  } finally {
    if (reqId === st.reqId) {
      st.busy = false;
      render(false);
    }
  }
}
