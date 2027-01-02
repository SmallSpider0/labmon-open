/* ---------- Colab 独立一级页（#/colab）、全站任务实时日志抽屉、编辑 Colab 池抽屉与抢卡恢复抽屉（#1173） ---------- */
// 1:1 复刻最新版算力池 .card.pool-card 视觉与 #1167 趋势交互：单人池（1 人）vs 多人共享池（≥2 人，不设人数上限）

/** @type {Record<string, {data: any, busy: boolean, err: string | null, at: number, seq?: number}>} */
const COLAB_SER = {};          // key: `${pid}:${range}` -> {data, busy, err, at, seq}
let COLAB_SER_SEQ = 0;
/** @type {Record<string, any>} */
const COLAB_SER_PREWARM = {};  // pid -> prewarm timer id
/** @type {Record<string, {tab: string, range: string, focus: string | null, metric: "cu" | "gpu_h"}>} */
const COLAB_HIST_UI = {};      // pid -> {tab, range, focus, metric}
/** @type {Record<string, "live" | "history">} */
const COLAB_RACKS_TAB = {};    // pid -> 实例区当前视图（"live" | "history"）
const COLAB_LEDGER_PAGE = 50;
const COLAB_LEDGER_MAX = 1000;
/** @type {Record<string, {win: "24h" | "7d" | "30d" | "all", limit: number, data: any | null, busy: boolean, err: string | null, reqId: number, loaded: boolean, snapGen: any, syncErrGen: any}>} */
const COLAB_LEDGER = {};       // pid -> 账本分页与时间窗状态
const COLAB_Q_PAGE = 50;
/** @type {Record<string, {items: any[], fullFromZero: boolean, snapGen: any, total: number, hasMore: boolean, wantCount: number, loading: boolean, err: string | null, req: number, prom: Promise<boolean> | null, syncErrGen: any}>} */
const COLAB_Q_MORE = Object.create(null);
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
/** @type {Record<string, any>} */
const COLAB_UNFREEZE_HOST = {}; // pid -> 整池解冻确认前临时读取的 /host 摘要
const COLAB_WEB_URL = "https://colab.research.google.com/#create=true";
/** @type {Record<string, boolean>} */
const COLAB_ADOPTING = {};     // adoptKey -> 正在收编手工会话
/** @type {Record<string, "sending" | {afterSeq: number, refD: any}>} */
const COLAB_MANUAL_STOPPING = {}; // manualKey -> 手工实例停止在途（sending=HTTP 请求中，对象=已受理待新权威快照接管）
/** @type {string | null} */
let COLAB_MANUAL_STOP_ASK = null; // 当前展开内联二次确认的手工实例 key
/** @type {any} */
let COLAB_GRAB_CLOCK = null;
/** @type {(() => void) | null} */
let COLAB_GRAB_CLOCK_VIS = null;
/** 零池双路径引导卡当前展开的角色（null=默认收起，"member"|"owner"=展开对应分步骤清单）。 @type {"member" | "owner" | null} */
let COLAB_GUIDE_ROLE = null;
/** 就地 Google 邮箱微表单状态（供零池引导卡与池内成员清单共用，退登/切号随 colabClearSensitive 清空）。 @type {{editingKey: string | null, drafts: Record<string, string>, touched: Record<string, boolean>}} */
const COLAB_GE_INLINE = {editingKey: null, drafts: {}, touched: {}};

// Colab Drive 共享与体检白名单错误码唯一中文映射（严禁渲染底层异常或 OAuth 原文）
const COLAB_DRIVE_ERROR_KEYS = {
  network: "colab.drive_err_network",
  rate_limit: "colab.drive_err_rate_limit",
  recipient_invalid: "colab.drive_err_recipient_invalid",
  policy: "colab.drive_err_policy",
  binding_conflict: "colab.drive_err_binding_conflict",
  permission_conflict: "colab.drive_err_permission_conflict",
  external_access: "colab.drive_err_external_access",
  scope_unknown: "colab.drive_err_scope_unknown",
  scope_insufficient: "colab.drive_err_scope_insufficient",
  login_required: "colab.drive_err_login_required",
  oauth_client_missing: "colab.drive_err_oauth_client_missing",
  token_expired: "colab.drive_err_token_expired",
  setup_required: "colab.drive_err_setup_required",
  unknown: "colab.drive_err_unknown",
  ready: "colab.drive_err_ready",
  pending: "colab.drive_err_pending",
  upgrade_required: "colab.drive_err_upgrade_required",
  no_project: "colab.drive_err_no_project",
  api_disabled: "colab.drive_err_api_disabled",
  project_denied: "colab.drive_err_project_denied",
  scan_incomplete: "colab.drive_err_scan_incomplete",
  enable_pending: "colab.drive_err_enable_pending",
  dependencies_missing: "colab.drive_err_dependencies_missing",
  quota_denied: "colab.drive_err_quota_denied",
};

/**
 * 将后端 Drive 共享/体检错误码映射为固定脱敏中文提示（未知码统一收敛）。
 * @param {string | null | undefined} code
 * @returns {string}
 */
function colabDriveErrorText(code) {
  const k = String(code || "").trim();
  if (!k) return "";
  const key = Object.prototype.hasOwnProperty.call(COLAB_DRIVE_ERROR_KEYS, k)
    ? COLAB_DRIVE_ERROR_KEYS[k]
    : COLAB_DRIVE_ERROR_KEYS.unknown;
  return t(key);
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
      badge: t("colab.drive_badge_upgrade"),
      label: colabDriveErrorText("upgrade_required"),
      canBidirectional: false, upgradeRequired: true, checkedAt,
    };
  }
  if (autoSyncReady) {
    return {
      known: true, ready: true, protocol: 1, syncProtocol: 1, autoSyncReady: true, scope: "full", code: "ready",
      level: /** @type {"ok" | "warn" | "bad" | "mute"} */ ("ok"),
      badge: t("colab.drive_badge_autosync_ready"),
      label: t("colab.drive_label_autosync_ready"),
      canBidirectional: true, upgradeRequired: false, checkedAt,
    };
  }
  if (ready && scope === "full") {
    return {
      known: true, ready: true, protocol: 1, syncProtocol, autoSyncReady: false, scope: "full", code: "ready",
      level: /** @type {"ok" | "warn" | "bad" | "mute"} */ ("ok"),
      badge: t("colab.drive_badge_full"),
      label: t("colab.drive_label_full"),
      canBidirectional: true, upgradeRequired: false, checkedAt,
    };
  }
  if (ready && scope === "app_only") {
    return {
      known: true, ready: true, protocol: 1, syncProtocol, autoSyncReady: false, scope: "app_only", code: "ready",
      level: /** @type {"ok" | "warn" | "bad" | "mute"} */ ("ok"),
      badge: t("colab.drive_badge_ready"),
      label: t("colab.drive_label_app_only"),
      canBidirectional: false, upgradeRequired: false, checkedAt,
    };
  }
  const isPend = code === "pending" || code === "enable_pending";
  const transient = rawCode === "network" || rawCode === "rate_limit";
  const relogin = code === "token_expired";
  return {
    known: true, ready: false, protocol: 1, syncProtocol, autoSyncReady: false, scope, code,
    level: /** @type {"ok" | "warn" | "bad" | "mute"} */ (isPend ? "mute" : "warn"),
    badge: isPend
      ? t("colab.drive_badge_checking")
      : transient
        ? t("colab.drive_badge_flaky")
        : relogin
          ? t("colab.drive_badge_relogin")
          : t("colab.drive_badge_setup_needed"),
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
      badge: t("colab.share_ext_badge"), text: t("colab.share_ext_text"), reason,
      canRetry: false, webViewLink: null, folderId: null, needsEmail: false, externalAccess: true, errorCode: errCode,
    };
  }
  const waitingSetup = () => {
    if (errCode === "network" || errCode === "rate_limit") {
      return {level: "warn", badge: t("colab.share_wait_flaky_badge"), text: reason};
    }
    if (errCode === "token_expired") {
      return {level: "warn", badge: t("colab.share_wait_relogin_badge"), text: reason};
    }
    if (errCode === "login_required") {
      return {level: "warn", badge: t("colab.share_wait_login_badge"), text: reason};
    }
    if (errCode === "pending" || errCode === "enable_pending") {
      return {level: "mute", badge: t("colab.share_wait_checking_badge"), text: reason};
    }
    if (errCode === "upgrade_required") {
      return {level: "warn", badge: t("colab.drive_badge_upgrade"), text: reason};
    }
    if (errCode === "binding_conflict" || errCode === "permission_conflict" || errCode === "policy") {
      return {level: "warn", badge: t("colab.share_wait_blocked_badge"), text: reason};
    }
    return {level: "mute", badge: t("colab.share_waiting_setup_badge"), text: t("colab.share_waiting_setup_text")};
  };
  const map = {
    needs_email:      {level: "warn", badge: t("colab.share_needs_email_badge"), text: t("colab.share_needs_email_text"), needsEmail: true},
    waiting_provider: {level: "mute", badge: t("colab.share_waiting_provider_badge"), text: t("colab.share_waiting_provider_text")},
    waiting_setup:    waitingSetup(),
    grant_pending:    {level: "acc",  badge: t("colab.share_grant_pending_badge"), text: t("colab.share_grant_pending_text")},
    granting:         {level: "acc",  badge: t("colab.share_granting_badge"), text: t("colab.share_granting_text")},
    shared:           {level: "ok",   badge: t("colab.share_shared_badge"), text: t("colab.share_shared_text")},
    grant_failed:     {level: "bad",  badge: t("colab.share_grant_failed_badge"), text: t("colab.share_grant_failed_text")},
    revoke_pending:   {level: "warn", badge: t("colab.share_revoke_pending_badge"), text: t("colab.share_revoke_pending_text")},
    revoking:         {level: "warn", badge: t("colab.share_revoking_badge"), text: t("colab.share_revoking_text")},
    revoke_failed:    {level: "bad",  badge: t("colab.share_revoke_failed_badge"), text: t("colab.share_revoke_failed_text")},
    revoked:          {level: "mute", badge: t("colab.share_revoked_badge"), text: t("colab.share_revoked_text")},
  };
  const base = map[st] || {level: "mute", badge: st || t("colab.share_unknown_badge"), text: t("colab.share_unknown_text")};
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
  COLAB_LIVE.scope = "";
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
  for (const k of Object.keys(COLAB_SER_PREWARM)) { clearTimeout(COLAB_SER_PREWARM[k]); delete COLAB_SER_PREWARM[k]; }
  for (const k of Object.keys(COLAB_SER)) { delete COLAB_SER[k]; if (typeof etagClear === "function") etagClear(`cser:${k}`); }
  for (const k of Object.keys(COLAB_HIST_UI)) delete COLAB_HIST_UI[k];
  for (const k of Object.keys(COLAB_RACKS_TAB)) delete COLAB_RACKS_TAB[k];
  for (const k of Object.keys(COLAB_UNFREEZE_HOST)) delete COLAB_UNFREEZE_HOST[k];
  for (const k of Object.keys(COLAB_LEDGER)) delete COLAB_LEDGER[k];
  if (typeof colabTimelineClearAll === "function") colabTimelineClearAll();
  for (const k of Object.keys(COLAB_Q_MORE)) delete COLAB_Q_MORE[k];
  for (const k of Object.keys(COLAB_ADOPTING)) delete COLAB_ADOPTING[k];
  for (const k of Object.keys(COLAB_MANUAL_STOPPING)) delete COLAB_MANUAL_STOPPING[k];
  COLAB_MANUAL_STOP_ASK = null;
  if (POP && (POP.k === "colab-inv-accept" || POP.k === "colab")) popClose();
}

/** 清理单个池的前端缓存（退出或被移出该池后调用）。 @param {string} pid */
function colabClearPoolCache(pid) {
  if (!pid) return;
  delete COLAB_LIVE.myDriveByPool[pid];
  if (typeof CED !== "undefined" && CED && CED.pid === pid) colabEditLeave();
  if (typeof CGRAB !== "undefined" && CGRAB && CGRAB.pid === pid) colabGrabLeave();
  if (COLAB_SER_PREWARM[pid]) { clearTimeout(COLAB_SER_PREWARM[pid]); delete COLAB_SER_PREWARM[pid]; }
  for (const key of Object.keys(COLAB_SER)) {
    if (key.slice(0, key.lastIndexOf(":")) === pid) {
      delete COLAB_SER[key];
      if (typeof etagClear === "function") etagClear(`cser:${key}`);
    }
  }
  delete COLAB_HIST_UI[pid];
  delete COLAB_RACKS_TAB[pid];
  delete COLAB_LEDGER[pid];
  delete COLAB_Q_MORE[pid];
  for (const k of Object.keys(COLAB_MANUAL_STOPPING)) {
    if (k.startsWith(`${pid}:`)) delete COLAB_MANUAL_STOPPING[k];
  }
  if (COLAB_MANUAL_STOP_ASK && COLAB_MANUAL_STOP_ASK.startsWith(`${pid}:`)) COLAB_MANUAL_STOP_ASK = null;
  if (typeof colabTimelineClearPool === "function") colabTimelineClearPool(pid);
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
  const reqUser = ME.name, reqScope = viewScope();
  if ((COLAB_LIVE.user && COLAB_LIVE.user !== reqUser) || (COLAB_LIVE.scope && COLAB_LIVE.scope !== reqScope)) {
    COLAB_LIVE.invitations = null;
    COLAB_LIVE.myDriveByPool = {};
    COLAB_LIVE.loaded = false;
    COLAB_LIVE.at = 0;
    COLAB_LIVE.snapCount = null;
  }
  const now = Date.now();
  const snapCnt = colabSnapInvitationCount();
  if (!force) {
    if (COLAB_LIVE.loading && COLAB_LIVE.user === reqUser && COLAB_LIVE.scope === reqScope) return;
    const snapFresh = snapCnt === null || COLAB_LIVE.snapCount === snapCnt;
    if ((COLAB_LIVE.loaded || COLAB_LIVE.at > 0) && COLAB_LIVE.user === reqUser && COLAB_LIVE.scope === reqScope && snapFresh && now - COLAB_LIVE.at < 15000) return;
  }
  const reqId = ++COLAB_LIVE.reqId;
  COLAB_LIVE.user = reqUser;
  COLAB_LIVE.scope = reqScope;
  COLAB_LIVE.loading = true;
  COLAB_LIVE.err = null;
  try {
    let r = await api(withScope("api/colab/pools", reqScope), {cache: "no-store"});
    let j = await r.json().catch(() => ({}));
    if (COLAB_LIVE.reqId !== reqId || ME?.name !== reqUser || viewScope() !== reqScope) return;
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
    COLAB_LIVE.err = colabFriendlyErr(e?.message || e, t("colab.err_load_inv_drive"));
    COLAB_LIVE.at = Date.now();
    COLAB_LIVE.snapCount = snapCnt;
  }
  if (COLAB_LIVE.reqId === reqId && ME?.name === reqUser) {
    COLAB_LIVE.loading = false;
    render(false);
  }
}

// 仅用于翻译和徽标配色。终态、关注和操作资格由服务端提供。
const COLAB_GRAB_STATUS = {
  waiting:         {key: "colab.grab_st_waiting", cls: "b-acc"},
  submitting:      {key: "colab.grab_st_submitting", cls: "b-warn"},
  running:         {key: "colab.grab_st_running", cls: "b-warn"},
  paused:          {key: "colab.grab_st_paused", cls: "b-mute"},
  tripped:         {key: "colab.grab_st_tripped", cls: "b-bad"},
  needs_reconcile: {key: "colab.grab_st_needs_reconcile", cls: "b-bad"},
  cleanup_failed:  {key: "colab.grab_st_cleanup_failed", cls: "b-bad"},
  handoff:         {key: "colab.grab_st_handoff", cls: "b-warn"},
  done:            {key: "colab.grab_st_done", cls: "b-ok"},
  cancelled:       {key: "colab.grab_st_cancelled", cls: "b-mute"},
  expired:         {key: "colab.grab_st_expired", cls: "b-mute"},
  failed:          {key: "colab.grab_st_failed", cls: "b-bad"},
};
const COLAB_TRIP_KIND_KEY = {
  auth: "colab.trip_kind_auth",
  account_disabled: "colab.trip_kind_account_disabled",
  forbidden: "colab.trip_kind_forbidden",
  config: "colab.trip_kind_config",
  ineligible_400: "colab.trip_kind_ineligible_400",
};

/** 唯一提取抢卡任务原始说明（硬故障/暂停时优先透出结构化 trip_kind）。 @param {any} task @param {any} reasonMeta */
function colabGrabTaskNoteRaw(task, reasonMeta) {
  const tripTxt = colabGrabTripKindText(task);
  const raw = task?.last_err || task?.last_note || task?.reason || (reasonMeta ? reasonMeta.note : "");
  if ((task?.status === "tripped" || task?.status === "paused") && tripTxt) {
    return task.last_err && task.last_err !== tripTxt ? `${tripTxt} · ${task.last_err}` : tripTxt;
  }
  return raw;
}

/** 服务端只为退避中的任务给出正档位，供徽标和倒计时显示。 @param {any} task */
function colabGrabIsAutoBackoff(task) {
  return Number(task?.backoff_stage || 0) > 0;
}

/** 唯一提取抢卡硬故障/暂停原因文案（优先认结构化 trip_kind）。 @param {any} task */
function colabGrabTripKindText(task) {
  const k = String(task?.trip_kind || "");
  return Object.prototype.hasOwnProperty.call(COLAB_TRIP_KIND_KEY, k) ? t(COLAB_TRIP_KIND_KEY[k]) : "";
}

/** @param {string} st @param {any} [task] */
function colabGrabStatusMeta(st, task = null) {
  if (task?.project_paused) return {label: t("colab.grab_st_paused"), cls: "b-mute"};
  if (st === "needs_reconcile" && task?.reconciling_quiet) {
    return {label: t("colab.grab_st_reconciling_quiet"), cls: "b-mute"};
  }
  if (st === "waiting" && colabGrabIsAutoBackoff(task)) {
    return {label: t("colab.grab_st_auto_backoff"), cls: "b-warn"};
  }
  const hit = COLAB_GRAB_STATUS[String(st || "")];
  return hit ? {label: t(hit.key), cls: hit.cls} : {label: String(st || t("colab.share_unknown_badge")), cls: "b-mute"};
}

const colabGrabWaiting = task => task?.status === "waiting" && !task.project_paused;

function colabGrabTaskNeedsAttention(task) {
  return task?.attention?.required === true;
}

// Colab 自动抢卡失败/等待原因唯一中文映射（主卡进度区与抢卡抽屉共用）
const COLAB_GRAB_REASON = {
  session_cap:    {lKey: "colab.grab_rsn_session_cap", cls: "b-warn", nKey: "colab.grab_rsn_session_cap_note"},
  capacity_412:   {lKey: "colab.grab_rsn_capacity_412", cls: "b-mute", nKey: "colab.grab_rsn_capacity_412_note"},
  limited_429:    {lKey: "colab.grab_rsn_limited_429", cls: "b-warn", nKey: "colab.grab_rsn_limited_429_note"},
  ineligible_400: {lKey: "colab.grab_rsn_ineligible_400", cls: "b-bad", nKey: "colab.grab_rsn_ineligible_400_note"},
};

/** @param {string | null | undefined} reason */
function colabGrabReasonMeta(reason) {
  if (!reason || !Object.prototype.hasOwnProperty.call(COLAB_GRAB_REASON, reason)) return null;
  const hit = COLAB_GRAB_REASON[reason];
  return {label: t(hit.lKey), cls: hit.cls, note: t(hit.nKey)};
}

// Colab 实例保护与结果抢救原因唯一中文映射（主卡横幅、机架卡与抢卡抽屉共用）
const COLAB_GUARD_REASON = {
  result_unconfirmed: "colab.guard_rsn_result_unconfirmed",
  drive_auth_expired: "colab.guard_rsn_drive_auth_expired",
  missing_target: "colab.guard_rsn_missing_target",
  runtime_limit: "colab.guard_rsn_runtime_limit",
  release_failed: "colab.guard_rsn_release_failed",
};

/** @param {string | null | undefined} reason */
function colabGuardReasonText(reason) {
  return reason && Object.prototype.hasOwnProperty.call(COLAB_GUARD_REASON, reason)
    ? t(COLAB_GUARD_REASON[reason])
    : "";
}

const COLAB_PROBE_STAGE_KEY = {
  sessions: "colab.rack_probe_stage_sessions",
  ownership: "colab.rack_probe_stage_ownership",
  upload_env: "colab.rack_probe_stage_upload_env",
  kernel_budget: "colab.rack_probe_stage_kernel_budget",
  kernel_create: "colab.rack_probe_stage_kernel_create",
  kernel_attach: "colab.rack_probe_stage_kernel_attach",
  ws_connect: "colab.rack_probe_stage_ws_connect",
  execute: "colab.rack_probe_stage_execute",
  guard_status: "colab.rack_probe_stage_guard_status",
  launch_check: "colab.rack_probe_stage_launch_check",
  parse_reply: "colab.rack_probe_stage_parse_reply",
};

const COLAB_PROBE_CAUSE_KEY = {
  create_limit_60s: "colab.rack_probe_cause_create_limit_60s",
  create_limit_600s: "colab.rack_probe_cause_create_limit_600s",
  cooldown: "colab.rack_probe_cause_cooldown",
  busy: "colab.rack_probe_cause_busy",
  create_unknown: "colab.rack_probe_cause_create_unknown",
  delete_pending: "colab.rack_probe_cause_delete_pending",
  corrupt: "colab.rack_probe_cause_corrupt",
  transient: "colab.rack_probe_cause_transient",
  stale: "colab.rack_probe_cause_stale",
  endpoint: "colab.rack_probe_cause_endpoint",
  kernel_blocked: "colab.rack_probe_cause_kernel_blocked",
  timeout: "colab.rack_probe_cause_timeout",
  connection_failed: "colab.rack_probe_cause_connection_failed",
  execution_error: "colab.rack_probe_cause_execution_error",
  identity_conflict: "colab.rack_probe_cause_identity_conflict",
  invalid_reply: "colab.rack_probe_cause_invalid_reply",
  missing_record: "colab.rack_probe_cause_missing_record",
  unverified: "colab.rack_probe_cause_unverified",
  auth: "colab.rack_probe_cause_auth",
  proxy: "colab.rack_probe_cause_proxy",
  offline: "colab.rack_probe_cause_offline",
  limited: "colab.rack_probe_cause_limited",
  reclaimed: "colab.rack_probe_cause_reclaimed",
  other: "colab.rack_probe_cause_other",
};

const COLAB_PROBE_EXEC_KEY = {
  not_sent: "colab.rack_probe_exec_not_sent",
  submitted_unknown: "colab.rack_probe_exec_submitted_unknown",
  reply_received: "colab.rack_probe_exec_reply_received",
};

/**
 * 格式化池主冷启动诊断字段；未知枚举安全忽略，不将 not_sent 解释为可重试。
 * @param {any} map
 * @param {unknown} val
 * @returns {string}
 */
function colabProbeLabel(map, val) {
  return typeof val === "string" && Object.prototype.hasOwnProperty.call(map, val) ? t(map[val]) : "";
}

/**
 * 构建冷启动隔离条的脱敏摘要与悬停明细（仅池主调用）。
 * @param {any} wc
 * @param {number} now
 * @returns {{parts: string[], tip: string}}
 */
function colabLaunchHoldDiag(wc, now) {
  const parts = [t(wc.launch_hold_billing === true ? "colab.rack_launch_hold_billing" : "colab.rack_launch_hold_unknown")];
  if (typeof wc.launch_probe_hold_at === "number" && Number.isFinite(wc.launch_probe_hold_at)) {
    parts.push(dur(Math.max(0, Math.round(now - wc.launch_probe_hold_at))));
  }
  const hasSplit = (typeof wc.launch_lost_count === "number" && wc.launch_lost_count > 0)
    || (typeof wc.probe_error_count === "number" && wc.probe_error_count > 0);
  if (typeof wc.launch_probe_count === "number" && wc.launch_probe_count > 0) {
    parts.push(t("colab.rack_launch_probe_cnt", {n: wc.launch_probe_count}));
  }
  if (hasSplit && typeof wc.probe_error_count === "number" && wc.probe_error_count > 0) {
    parts.push(t("colab.rack_launch_err_cnt", {n: wc.probe_error_count}));
  }
  if (typeof wc.launch_lost_count === "number" && wc.launch_lost_count > 0) {
    parts.push(t("colab.rack_launch_lost_cnt", {n: wc.launch_lost_count}));
  }
  const causeText = colabProbeLabel(COLAB_PROBE_CAUSE_KEY, wc.probe_cause);
  if (causeText) {
    const winTag = wc.probe_cause === "create_limit_60s" && typeof wc.create_count_60s === "number"
      ? `（${wc.create_count_60s}/2）`
      : (wc.probe_cause === "create_limit_600s" && typeof wc.create_count_600s === "number" ? `（${wc.create_count_600s}/4）` : "");
    parts.push(`${causeText}${winTag}`);
  } else if (wc.launch_probe_code) {
    parts.push(String(wc.launch_probe_code));
  }
  if (typeof wc.launch_probe_next_at === "number" && wc.launch_probe_next_at > now) {
    parts.push(t("colab.rack_launch_probe_next", {rem: dur(Math.ceil(wc.launch_probe_next_at - now))}));
  }
  const tipLines = [];
  const firstCause = colabProbeLabel(COLAB_PROBE_CAUSE_KEY, wc.launch_probe_first_cause);
  const firstStage = colabProbeLabel(COLAB_PROBE_STAGE_KEY, wc.launch_probe_first_stage);
  const firstLabel = [firstStage, firstCause].filter(Boolean).join(" / ") || (wc.launch_probe_first_error_code ? String(wc.launch_probe_first_error_code) : "");
  if (firstLabel) {
    tipLines.push(t("colab.rack_launch_first_err", {
      code: firstLabel,
      at: typeof wc.launch_probe_first_error_at === "number" ? ts(wc.launch_probe_first_error_at) : "-",
    }));
  }
  const lastStage = colabProbeLabel(COLAB_PROBE_STAGE_KEY, wc.probe_stage);
  const lastExec = colabProbeLabel(COLAB_PROBE_EXEC_KEY, wc.exec_state);
  const lastDetail = [lastStage, causeText, lastExec].filter(Boolean).join(" / ");
  if (lastDetail) tipLines.push(t("colab.rack_launch_last_diag", {detail: lastDetail}));
  const cntParts = [];
  if (typeof wc.create_count_60s === "number") cntParts.push(`60s: ${wc.create_count_60s}/2`);
  if (typeof wc.create_count_600s === "number") cntParts.push(`600s: ${wc.create_count_600s}/4`);
  if (cntParts.length) tipLines.push(t("colab.rack_launch_create_cnt", {detail: cntParts.join(" · ")}));
  tipLines.push(t("colab.rack_launch_hold_tip"));
  return {parts, tip: tipLines.join("\n")};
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
    ? `<span class="colab-supply-cd sm num" data-cgrab-cd="${esc(String(sm.until))}" data-cgrab-lbl="${esc(t("colab.cd_lbl_rescue"))}" data-cgrab-kind="rescue">${esc(colabGrabCountdownText(t("colab.cd_lbl_rescue"), sm.until, now, "rescue"))}</span>`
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
 * 池主空池历史非零速率过期风险提示（复用 colabSyncStale，仅展示历史观测并提醒核对网页，不推送手机）。
 * @param {any} pool
 * @param {any} sm
 * @param {any} stale
 */
function colabStaleRateRiskBanner(pool, sm, stale) {
  if (!pool?.is_owner || colabIsObserver(pool) || !stale) return "";
  if (["offline_risk", "rescuing", "release_unconfirmed"].includes(sm?.kind)) return "";
  if (typeof pool.managed_unconfirmed === "number" && pool.managed_unconfirmed > 0) return "";
  const histRate = typeof pool.rate === "number" && Number.isFinite(pool.rate) && pool.rate > 0 ? pool.rate : 0;
  const histActive = typeof pool.active === "number" && Number.isFinite(pool.active) && pool.active > 0 ? Math.round(pool.active) : 0;
  if (!histRate && !histActive) return "";
  const ts = tsNear(Number(pool.updated));
  const msg = histActive && histRate
    ? t("colab.stale_risk_msg_both", {n: histActive, rate: fmtCu(histRate), ts})
    : histRate
      ? t("colab.stale_risk_msg_rate", {rate: fmtCu(histRate), ts})
      : t("colab.stale_risk_msg_act", {n: histActive, ts});
  return `<div class="colab-supply-banner is-warn" data-colab-stale-risk="${esc(pool?.pool_id || "")}">
    <div class="colab-supply-hd">
      <b>${esc(t("colab.stale_risk_title"))}</b>
      <span class="badge b-warn tag-sm">${esc(t("colab.stale_risk_badge"))}</span>
      ${helpTip("colab_cu")}
    </div>
    <div class="colab-supply-msg sm">${esc(msg)}</div>
  </div>`;
}

/**
 * 唯一统计健康横幅（主卡与设置抽屉共用，复用 .colab-supply-banner 样式；仅池主可见、不改变在线态）。
 * @param {any} pool
 * @param {{hasStaleRisk?: boolean}} [opts]
 */
function colabStatsHealthBanner(pool, opts = {}) {
  const st = colabStatsHealthMeta(pool, opts);
  if (!st) return "";
  const tip = st.issue === "drive" ? "colab_drive" : "colab_cu";
  return `<div class="colab-supply-banner is-warn" data-colab-stats-health="${esc(pool?.pool_id || "")}" data-stats-status="${esc(st.kind)}" data-stats-issue="${esc(st.issue)}">
    <div class="colab-supply-hd">
      <b>${esc(st.title)}</b>
      <span class="badge b-warn tag-sm">${esc(st.badge)}</span>
      ${helpTip(tip)}
    </div>
    <div class="colab-supply-msg sm">${esc(st.message)}</div>
    ${st.extra ? `<div class="colab-supply-sub sm mut">${esc(st.extra)}</div>` : ""}
  </div>`;
}


/**
 * 统一生成 Colab 池自动探测并发摘要（主卡、编辑抽屉与只读详情共用唯一实现）。
 * 严格使用空值判断区分 detected_cap === 0 与 null/undefined。
 * @param {any} p
 * @param {number} [now]
 */
function colabConcurrencySummary(p, now = (D?.generated || Date.now() / 1000)) {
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
      probeHint = t("colab.cap_probe_in", {min: remMin});
    } else {
      probeHint = t("colab.cap_probe_ready");
    }
  }
  const atSuffix = detectedAt !== null ? t("colab.cap_confirmed_at", {ts: tsNear(detectedAt)}) : "";
  if (hasDetected && detected === 0) {
    return {
      maxC, effCap, detected: 0, hasDetected: true, detectedAt, nextProbeAt, probeHint,
      tone: "warn",
      badge: t("colab.cap_full_badge"),
      text: t("colab.cap_full_text"),
      tip: t("colab.cap_full_tip", {at: atSuffix}),
    };
  }
  if (!hasDetected) {
    return {
      maxC, effCap, detected: null, hasDetected: false, detectedAt, nextProbeAt, probeHint: "",
      tone: "mute",
      badge: t("colab.cap_auto_badge"),
      text: t("colab.cap_auto_text", {max: maxC}),
      tip: t("colab.cap_auto_tip", {max: maxC}),
    };
  }
  const text = t("colab.cap_auto_det_text", {det: detected, probe: probeHint ? ` · ${probeHint}` : ""});
  return {
    maxC, effCap, detected, hasDetected: true, detectedAt, nextProbeAt, probeHint,
    tone: detected < maxC ? "acc" : "ok",
    badge: t("colab.cap_auto_det_badge", {det: detected}),
    text,
    tip: t("colab.cap_auto_det_tip", {max: maxC, det: detected, at: atSuffix, probe: probeHint ? `${t("colab.sep_semi")}${probeHint}` : ""}),
  };
}

// Colab 池排队排位理由唯一中文映射（主卡排队表与悬停提示共用）
const COLAB_RANK_REASON = {
  direct:           {lKey: "colab.rank_direct_lbl", tone: "ok",   dKey: "colab.rank_direct_desc"},
  fair:             {lKey: "colab.rank_fair_lbl", tone: "acc",  dKey: "colab.rank_fair_desc"},
  fifo:             {lKey: "colab.rank_fifo_lbl", tone: "mute", dKey: "colab.rank_fifo_desc"},
  starvation_guard: {lKey: "colab.rank_starvation_lbl", tone: "warn", dKey: "colab.rank_starvation_desc"},
};

/** @param {string | null | undefined} reason */
function colabRankReasonMeta(reason) {
  if (!reason || !Object.prototype.hasOwnProperty.call(COLAB_RANK_REASON, reason)) return null;
  const hit = COLAB_RANK_REASON[reason];
  return {label: t(hit.lKey), tone: hit.tone, desc: t(hit.dKey)};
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

function colabIsObserver(p) {
  return (p?.viewer_role ?? p?.role) === "observer";
}

/**
 * 统一解析 Colab 池余额与低余额保护线命中状态（资源卡 CU 行与卡头副行共用）。
 * @param {any} p
 */
function colabBalanceFloorState(p) {
  const bal = typeof p?.balance === "number" && Number.isFinite(p.balance) ? p.balance : null;
  const minBal = typeof p?.min_balance_cu === "number" && Number.isFinite(p.min_balance_cu) && p.min_balance_cu > 0 ? p.min_balance_cu : null;
  return {bal, minBal, hit: bal != null && minBal != null && bal <= minBal};
}

// 页面只处理离线、请求在途和确认交互。旧快照缺结论时一律只读。
function colabAllowed(item, name) {
  return LIVE && item?.actions?.[name]?.allowed === true;
}

function colabCanManageWeights(p) {
  return colabAllowed(p, "edit_config");
}

function colabHasMembersEntry(p) {
  return colabAllowed(p, "manage_members");
}

/**
 * Colab 池排队行状态徽标唯一映射（waitingTable 与 rankTip 共用）。
 * @param {any} x
 */
function colabWaitStateMeta(x) {
  const rs = x?.reservation_state;
  if (rs === "cancel_pending") {
    return {code: "cancel_pending", label: t("colab.wait_cancel_pending_lbl"), tone: "warn", why: x.reservation_reason || x.why || t("colab.wait_cancel_pending_why")};
  }
  if (rs === "reconcile_hold") {
    return {code: "reconcile_hold", label: t("colab.wait_hold_lbl"), tone: "warn", why: x.reservation_reason || x.why || t("colab.wait_hold_why")};
  }
  if (rs === "running_confirmed") {
    return {code: "running_confirmed", label: t("colab.wait_running_lbl"), tone: "acc", why: x.reservation_reason || x.why || t("colab.wait_running_why")};
  }
  if (x?.drive_stage === "preparing") {
    return {code: "preparing", label: t("colab.wait_prep_lbl"), tone: "acc", why: x.why || t("colab.wait_prep_why")};
  }
  const dbm = typeof colabDriveBlockMeta === "function" ? colabDriveBlockMeta(x?.drive_block_reason) : null;
  if (dbm) {
    return {code: dbm.code, label: dbm.label, tone: dbm.tone, why: dbm.text};
  }
  if (rs === "launching") {
    return {code: "launching", label: t("colab.wait_launching_lbl"), tone: "warn", why: x.reservation_reason || x.lock_reason || x.why || t("colab.wait_launching_why")};
  }
  if (rs === "reserved" || x?.locked) return {code: rs === "reserved" ? "reserved" : "launching", label: t("colab.wait_lock_lbl"), tone: "warn", why: x.reservation_reason || x.lock_reason || x.why || t("colab.wait_lock_why")};
  if (x?.status === "launching") return {code: "launching", label: t("colab.wait_launch_lbl"), tone: "warn", why: x.why || t("colab.wait_launch_why")};
  if (!x?.other && x?.budget_block_reason) return {code: "budget", label: t("colab.wait_budget_lbl"), tone: "bad", why: x.budget_block_reason};
  if (x?.eta_state === "blocked") return {code: "blocked", label: t("colab.wait_blocked_lbl"), tone: "mute", why: x.why || t("colab.wait_blocked_why")};
  if (x?.idle_model_mismatch) return {code: "waiting_grab", label: t("colab.wait_match_short"), tone: "info", why: t("colab.wait_match_tip")};
  if (x?.eta_state === "waiting_grab") return {code: "waiting_grab", label: t("colab.wait_grab_lbl"), tone: "info", why: x.why || t("colab.wait_grab_why")};
  if (x?.eta_state === "estimated") return {code: "estimated", label: t("colab.wait_grab_lbl"), tone: "info", why: x.why || t("colab.wait_est_why")};
  return waitStateMeta(x);
}

/**
 * Colab 池排队行第 1 列（排位 + 大白话理由徽标）唯一渲染。
 * @param {any} x
 */
function colabWaitingRankHtml(x) {
  const rs = x?.reservation_state;
  if (rs === "cancel_pending") return `<span class="badge b-warn tag-sm">${esc(t("colab.wait_cancel_pending_short"))}</span>`;
  if (rs === "reconcile_hold") return `<span class="badge b-warn tag-sm">${esc(t("colab.wait_hold_short"))}</span>`;
  if (rs === "running_confirmed") return `<span class="badge b-acc tag-sm">${esc(t("colab.wait_running_short"))}</span>`;
  if (x?.drive_stage === "preparing") return `<span class="badge b-acc tag-sm">${esc(t("colab.wait_prep_short"))}</span>`;
  if (x?.drive_block_reason) return `<span class="badge b-warn tag-sm">${esc(t("colab.wait_sync_block_short"))}</span>`;
  if (rs === "launching" || rs === "reserved" || x?.locked) return `<span class="badge b-warn tag-sm">${esc(t("colab.wait_lock_short"))}</span>`;
  if (typeof x?.fair_rank === "number" && Number.isFinite(x.fair_rank)) {
    const rm = colabRankReasonMeta(x.rank_reason);
    return `<span class="colab-rank-cell"><b class="num">#${x.fair_rank}</b>${rm ? `<span class="badge b-${rm.tone} tag-sm colab-rank-tag">${esc(rm.label)}</span>` : ""}</span>`;
  }
  if (x?.eta_state === "blocked") return `<span class="badge b-mute tag-sm">${esc(t("colab.wait_blocked_lbl"))}</span>`;
  return x?.pool_rank != null ? `<span class="num">#${x.pool_rank}</span>` : `<span class="mut">—</span>`;
}

/**
 * 渲染 Colab「排队与申请中」行目标卡型紧凑短标（单档如 A100、多档如 A100/L4；完整顺位与高内存放悬停提示）。
 * 仅消费后端下发的纯硬件字段 targets / accel / high_mem（匿名他人行同样可用，不泄露隐私）。
 * @param {any} x
 * @returns {string}
 */
function colabWaitingGpuBadge(x) {
  if (!x) return "";
  if (Array.isArray(x.targets)) {
    if (!x.targets.length) {
      return `<span class="badge b-warn w-cap colab-wait-gpu" ${tip(t("colab.targets_none"))}>${esc(t("colab.targets_none"))}</span>`;
    }
    /** @type {string[]} */
    const uniq = [];
    for (const item of x.targets) {
      const name = String(item?.accel || "").trim();
      if (name && !uniq.includes(name)) uniq.push(name);
    }
    if (!uniq.length) return "";
    const shortTxt = uniq.length <= 2 ? uniq.join("/") : `${uniq.slice(0, 2).join("/")}+${uniq.length - 2}`;
    return `<span class="badge b-mute w-cap colab-wait-gpu num" ${tip(colabGrabTargetsText(x.targets))}>${esc(shortTxt)}</span>`;
  }
  const accel = String(x.accel || "").trim();
  if (!accel) return "";
  const tipTxt = `${accel}${x.high_mem ? t("colab.targets_hm_sp") : ""}`;
  return `<span class="badge b-mute w-cap colab-wait-gpu num" ${tip(tipTxt)}>${esc(accel)}</span>`;
}

/**
 * @param {ColabDeadline & {other?: boolean}} x
 */
function colabDeadlineHtml(x) {
  if (!x || x.other) return "";
  const parts = [];
  if (x.budget_block_reason) parts.push(`<span class="bad">${esc(x.budget_block_reason)}</span>`);
  if (x.lifetime_warning) parts.push(`<span class="warn">${esc(x.lifetime_warning)}</span>`);
  if (x.est_switch_ts) parts.push(`<span class="warn">${esc(t("colab.ddl_est_switch", {ts: ts(x.est_switch_ts)}))}</span>`);
  if (x.est_cu != null && !x.budget_block_reason) {
    const cost = t("colab.ddl_est_cu", {cu: fmtCu(x.est_cu)});
    parts.push(x.budget_ddl && x.available_cu != null
      ? `<span class="bad">${esc(t("colab.ddl_budget_low", {cost, avail: fmtCu(x.available_cu)}))}</span>`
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
  const rs = x?.reservation_state;
  if (rs === "cancel_pending") {
    return `<td class="sm nw num" ${tip(x.reservation_reason || x.why || t("colab.wait_cancel_pending_why"))}><span class="badge b-warn tag-sm">${esc(t("colab.wait_cancel_pending_lbl"))}</span></td>`;
  }
  if (rs === "reconcile_hold") {
    return `<td class="sm nw num" ${tip(x.reservation_reason || x.why || t("colab.wait_hold_why"))}><span class="badge b-warn tag-sm">${esc(t("colab.wait_hold_eta"))}</span></td>`;
  }
  if (rs === "running_confirmed") {
    return `<td class="sm nw num" ${tip(x.reservation_reason || x.why || t("colab.wait_running_why"))}><span class="badge b-acc tag-sm">${esc(t("colab.wait_running_lbl"))}</span></td>`;
  }
  if (x?.drive_stage === "preparing") {
    return `<td class="sm nw num" ${tip(x.why || t("colab.wait_prep_why"))}><span class="badge b-acc tag-sm">${esc(t("colab.wait_prep_lbl"))}</span></td>`;
  }
  const dbm = typeof colabDriveBlockMeta === "function" ? colabDriveBlockMeta(x?.drive_block_reason) : null;
  if (dbm) {
    return `<td class="sm nw num" ${tip(dbm.text)}><span class="mut">${esc(t("colab.wait_sync_wait"))}</span></td>`;
  }
  if (rs === "launching") {
    return `<td class="sm nw num" ${tip(x.reservation_reason || x.lock_reason || x.why || t("colab.wait_launching_why"))}><span class="badge b-warn tag-sm">${esc(t("colab.wait_launching_lbl"))}</span></td>`;
  }
  if (rs === "reserved" || x?.locked) {
    return `<td class="sm nw num" ${tip(x.reservation_reason || x.lock_reason || t("colab.wait_lock_why"))}><span class="badge b-warn tag-sm">${esc(t("colab.wait_lock_soon"))}</span></td>`;
  }
  if (!x?.other && x?.budget_block_reason) return `<td class="sm num">${risk}</td>`;
  if (x?.eta_state === "estimated" && typeof x.est_start_ts === "number" && Number.isFinite(x.est_start_ts)) {
    const sameDay = (a, b) => new Date(a * 1000).toDateString() === new Date(b * 1000).toDateString();
    const sTs = x.est_start_ts;
    const eTs = typeof x.est_end_ts === "number" && Number.isFinite(x.est_end_ts) ? x.est_end_ts : null;
    const sTxt = sTs <= now + 60 ? t("colab.eta_now") : (sameDay(sTs, now) ? tsHM(sTs) : ts(sTs));
    const eTxt = eTs != null ? (sameDay(eTs, sTs) ? tsHM(eTs) : ts(eTs)) : "";
    const roughPrefix = x.eta_rough ? t("colab.eta_rough_pfx") : "";
    const rangeTxt = eTxt ? `${roughPrefix}${sTxt} → ${eTxt}` : `${roughPrefix}${sTxt}`;
    const accHtml = x.est_accel ? `<span class="mut colab-eta-acc"> · ${esc(x.est_accel)}</span>` : "";
    const tips = [
      t("colab.eta_tip_start", {rough: roughPrefix, ts: ts(sTs)}),
      eTs != null ? t("colab.eta_tip_end", {rough: roughPrefix, ts: ts(eTs)}) : t("colab.eta_tip_end_unk"),
      x.est_slot_host_id || x.est_accel ? t("colab.eta_tip_gpu", {gpu: [x.est_accel, x.est_slot_host_id].filter(Boolean).join(" · ")}) : "",
      x.eta_rough ? t("colab.eta_tip_rough") : "",
    ].filter(Boolean);
    return `<td class="sm nw num colab-eta-cell" ${tip(tips.join("\n"))}><span>${esc(rangeTxt)}</span>${accHtml}${risk}</td>`;
  }
  if (x?.eta_state === "waiting_grab") {
    const hint = x.idle_model_mismatch ? t("colab.wait_match_tip") : t("colab.wait_grab_tip");
    const label = x.idle_model_mismatch ? t("colab.wait_match_short") : t("colab.wait_grab_short");
    return `<td class="sm nw num" ${tip(hint)}><span class="badge b-acc tag-sm">${esc(label)}</span>${risk}</td>`;
  }
  if (x?.eta_state === "blocked") {
    return `<td class="sm nw num" ${tip(x.why || t("colab.wait_blocked_why"))}><span class="mut">${esc(t("colab.wait_blocked_eta"))}</span>${risk}</td>`;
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
  const rs = x?.reservation_state;
  if (rs === "cancel_pending") {
    lines.push(t("colab.rank_tip_cancel_pending", {rank: x.pool_rank ?? 1}));
  } else if (rs === "reconcile_hold") {
    lines.push(t("colab.rank_tip_hold", {rank: x.pool_rank ?? 1}));
  } else if (rs === "running_confirmed") {
    lines.push(t("colab.rank_tip_running"));
  } else if (rs === "launching") {
    lines.push(t("colab.rank_tip_launching", {rank: x.pool_rank ?? 1}));
  } else if (rs === "reserved" || x?.locked) {
    lines.push(t("colab.rank_tip_lock", {rank: x.pool_rank ?? 1}));
  } else if (typeof x?.fair_rank === "number" && Number.isFinite(x.fair_rank)) {
    lines.push(t("colab.rank_tip_fair", {rank: x.fair_rank, lbl: rm ? ` · ${rm.label}` : ""}));
    if (rm) lines.push(rm.desc);
  } else if (x?.eta_state === "blocked") {
    lines.push(t("colab.rank_tip_blocked"));
  } else if (x?.pool_rank != null) {
    lines.push(t("colab.rank_tip_pool", {rank: x.pool_rank}));
  }
  const hasCu = typeof x?.member_cu_7d === "number" && Number.isFinite(x.member_cu_7d);
  const hasW = typeof x?.member_weight === "number" && Number.isFinite(x.member_weight) && x.member_weight > 0;
  if (hasCu || hasW) {
    const whoPrefix = isOtherJob(x) ? (otherPersonName(x) ? `${otherPersonName(x)}` : t("colab.rank_tip_other")) : (x.user || t("colab.rank_tip_submitter"));
    const bits = [];
    if (hasCu) bits.push(t("colab.rank_tip_cu7d", {cu: fmtCu(x.member_cu_7d)}));
    if (hasW) bits.push(t("colab.rank_tip_weight", {w: colabWeightText(x.member_weight)}));
    lines.push(t("colab.rank_tip_who", {who: whoPrefix, bits: bits.join(" · ")}));
  }
  const waitSec = typeof x?.wait_s === "number" && Number.isFinite(x.wait_s)
    ? x.wait_s
    : (x?.since ? Math.max(0, Math.round(now - x.since)) : null);
  if (waitSec != null) lines.push(t("colab.rank_tip_waited", {dur: dur(waitSec)}));
  const dbm = typeof colabDriveBlockMeta === "function" ? colabDriveBlockMeta(x?.drive_block_reason) : null;
  if (dbm) lines.push(t("colab.rank_tip_sync_block", {text: dbm.text}));
  else if (x?.drive_stage === "preparing") lines.push(t("colab.rank_tip_sync_prep"));
  if (x?.why) lines.push(t("colab.rank_tip_why", {why: x.why}));
  return lines.join("\n");
}

/**
 * 格式化 Colab 抢卡目标档位序列（主卡进度区与抽屉共用唯一实现）。
 * @param {Array<{accel?: string, high_mem?: boolean}> | null | undefined} targets
 * @param {{accel?: string, high_mem?: boolean, tier?: number} | null | undefined} [matched]
 */
function colabGrabTargetsText(targets, matched = null) {
  if (matched && matched.accel) {
    const single = Array.isArray(targets) && targets.length === 1;
    const tPrefix = !single && matched.tier ? t("colab.targets_matched_tier", {tier: matched.tier}) : "";
    return `${tPrefix}${matched.accel}${matched.high_mem ? t("colab.targets_hm_sp") : ""}`;
  }
  const list = Array.isArray(targets) ? targets : [];
  if (!list.length) return t("colab.targets_default");
  return list.map(item => `${item.accel || "GPU"}${item.high_mem ? t("colab.targets_hm") : ""}`).join(" → ");
}

/** @param {number} sec */
function colabGrabCountdownStr(sec) {
  const s = Math.max(0, Math.round(sec));
  if (s <= 0) return t("colab.cd_soon");
  if (s >= 3600) {
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
    return m > 0 ? t("colab.cd_hm", {h, m}) : t("colab.cd_h", {h});
  }
  const m = Math.floor(s / 60), r = s % 60;
  return m > 0 ? t("colab.cd_ms", {m, s: r < 10 ? "0" + r : r}) : t("colab.cd_s", {s: r});
}

/**
 * 统一生成自动抢卡倒计时文案（colabGrabNextInfo 与 colabGrabClockSync 共用唯一实现）。
 * @param {string} label
 * @param {number} targetAt
 * @param {number} now
 * @param {string} [kind]
 */
function colabGrabCountdownText(label, targetAt, now, kind = "") {
  const rem = Math.max(0, Math.round(targetAt - now));
  if (kind === "cool_item") {
    if (rem <= 0) return t("colab.gp_cool_item_done", {tier: label});
    return t("colab.gp_cool_item", {tier: label, rem: colabGrabCountdownStr(rem)});
  }
  if (rem <= 0) {
    if (kind === "rescue" || label === t("colab.cd_lbl_rescue") || label === "剩余抢救") return t("colab.cd_rescue_expired");
    if (kind === "wait" || label === t("colab.cd_lbl_retry") || label === "下次试抢") return t("colab.cd_retry_soon");
    if (kind === "probe" || label === t("colab.cd_lbl_probe") || label === "下次探测") return t("colab.cd_probe_due");
    return t("colab.cd_cool_done");
  }
  return t("colab.cd_fmt", {label, rem: colabGrabCountdownStr(rem)});
}

/**
 * 规范化档位键（与后端 model.colab_tier_key 及 _colabTierAllCoolUntil 一致）。
 * @param {{accel?: string, high_mem?: boolean} | null | undefined} item
 * @returns {string}
 */
function _colabTargetKey(item) {
  return `${item?.accel || "CPU"}:${item?.high_mem ? "hm" : "std"}`;
}

/**
 * 过滤 ineligible_tiers（400 不可用）后的实际有效目标档位列表；
 * 若传入列表非空但全部不可用，则回退原列表（不返回空串掩盖配置）。
 * @param {any} targets
 * @param {any} [ineligibleTiers]
 * @returns {Array<{accel?: string, high_mem?: boolean}>}
 */
function _colabEffectiveTargets(targets, ineligibleTiers) {
  const list = Array.isArray(targets) ? targets : [];
  if (!list.length) return [];
  const inelig = _colabIneligibleSet(ineligibleTiers);
  if (!inelig.size) return list;
  const filtered = list.filter(item => !inelig.has(_colabTargetKey(item)));
  return filtered.length ? filtered : list;
}

/**
 * 解析单条抢卡任务的实际目标顺位文案（唯一实现）：
 * - 仅当 !Array.isArray(task.targets)（字段缺失/旧快照兼容）时才回退 fallbackTargets；
 * - 显式空数组 targets: [] 表示无匹配档位（已阻塞），绝不回退成池默认。
 * @param {any} task
 * @param {any} fallbackTargets
 * @param {any} [ineligibleTiers]
 * @param {{useMatched?: boolean}} [opts]
 * @returns {string}
 */
function _colabTaskTargetsText(task, fallbackTargets, ineligibleTiers, opts = {}) {
  const hasExplicit = Array.isArray(task?.targets);
  if (hasExplicit && !task.targets.length) return t("colab.targets_none");
  const raw = hasExplicit ? task.targets : fallbackTargets;
  const effList = _colabEffectiveTargets(raw, ineligibleTiers);
  if (opts.useMatched && task?.matched_target?.accel) {
    return colabGrabTargetsText(effList, task.matched_target);
  }
  return colabGrabTargetsText(effList);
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

/** 仅填充渲染需要的空值，旧摘要不推算进度、关注或操作资格。 @param {any} p */
function colabGrabProgressOf(p) {
  const gp = p?.grab_progress;
  return {
    active: false, tasks: [], targets: [], tier_cool: {}, ineligible_tiers: {},
    settings: {...COLAB_GRAB_DEFAULT_SETTINGS},
    ...gp,
    provider_frozen: p?.provider_frozen,
    provider_status: p?.provider_status,
  };
}

/**
 * 唯一解析池主 20 分钟连续未抢到卡的网页开卡轻引导（严禁前端重算 20 分钟或目标档位判定）。
 * @param {any} p
 * @param {any} [gp]
 */
function colabWebGuideOf(p, gp = null) {
  if (!p?.is_owner) return null;
  const raw = gp && Object.prototype.hasOwnProperty.call(gp, "web_guide")
    ? gp.web_guide
    : p?.grab_progress?.web_guide;
  if (!raw || typeof raw !== "object" || raw.active !== true) return null;
  const waitedS = typeof raw.waited_s === "number" && Number.isFinite(raw.waited_s) && raw.waited_s >= 0 ? raw.waited_s : 0;
  const targets = Array.isArray(raw.targets) ? raw.targets.map(x => String(x || "").trim()).filter(Boolean) : [];
  const rawText = typeof raw.targets_text === "string" ? raw.targets_text.trim() : "";
  return {
    active: true,
    waited_s: waitedS,
    minutes: Math.max(20, Math.floor(waitedS / 60)),
    since: typeof raw.since === "number" && Number.isFinite(raw.since) ? raw.since : 0,
    targets,
    targets_text: rawText || targets.join(" / ") || t("colab.gp_web_guide_target_fb"),
  };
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

/** 主卡和抽屉仅共享按钮顺序、样式和文案。 */
function colabGrabActions(task, ctx) {
  if (!LIVE) return [];
  const list = [];
  for (const id of ["try_now", "resume", "pause", "cancel"]) {
    const action = task?.actions?.[id];
    if (!action || action.visible === false) continue;
    const danger = id === "cancel";
    const disabled = !!ctx.busy || !colabAllowed(task, id);
    list.push({
      id, cardAct: id === "try_now" ? "grab-try" : "grab-" + id, drawerAct: id,
      label: t("colab.gact_" + id), cls: "btn mini-btn" + (danger ? " dz" : id === "pause" ? "" : " pri"),
      confirm: action.confirm === true, danger,
      impact: action.confirm ? t("colab.gact_" + id + "_impact") : "",
      enabled: !disabled, disabled, reason: action.reason || "",
    });
  }
  return list;
}

/**
 * 基于共享动作规格渲染主卡或抽屉抢卡按钮组（唯一按钮渲染入口；红字危险项统一经 popMenu + subPops 收进「更多 ▾」）。
 * @param {string} pid
 * @param {any} task
 * @param {{busy?: boolean}} ctx
 * @param {"card" | "drawer"} surface
 */
function colabGrabActionBtns(pid, task, ctx, surface) {
  const actions = colabGrabActions(task, ctx);
  if (!actions.length) return "";
  const isCard = surface === "card";
  const primary = actions.filter(a => !a.danger);
  const dangerous = actions.filter(a => a.danger);
  const primaryHtml = primary.map(a => {
    const actName = isCard ? a.cardAct : a.drawerAct;
    const baseAttrs = isCard
      ? `data-cp-act="${actName}" data-cpid="${esc(pid)}" data-tid="${esc(task.id)}"`
      : `data-cgrab="${actName}" data-tid="${esc(task.id)}"`;
    const disAttr = a.disabled ? " disabled" : "";
    const tipAttr = a.reason ? ` ${tip(a.reason)}` : "";
    if (a.confirm) {
      return colabConfirmBtn(
        JSON.stringify([actName, pid, task.id]),
        `${baseAttrs}${disAttr}${tipAttr}`,
        a.label,
        `${task.job_name || task.id} · ${a.impact}`,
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
      const popKey = JSON.stringify([actName, pid, task.id]);
      const baseAttrs = isCard
        ? `data-cp-act="${actName}" data-cpid="${esc(pid)}" data-tid="${esc(task.id)}"`
        : `data-cgrab="${actName}" data-tid="${esc(task.id)}"`;
      const impactTxt = `${task.job_name || task.id} · ${a.impact}`;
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
          body: () => `<b>${esc(a.label)}${esc(t("colab.qmark"))}</b><div class="rn-note">${esc(impactTxt)}</div>`,
          go: () => `<button type="button" class="btn pri dz" ${baseAttrs} data-cp-yes="1">${esc(t("colab.btn_confirm_pfx", {label: a.label}))}</button>`,
        });
      }
    }
    moreHtml = popMenu(
      "colab-grab-more",
      `${surface}:${pid}:${task.id}`,
      {label: t("colab.btn_more"), cls: "mini-btn", disabled: !!ctx?.busy, ariaLabel: t("colab.grab_more_aria", {name: task.job_name || task.id})},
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
    const tk = _colabTargetKey(t);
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
      label: t("colab.gnext_frozen_lbl"),
      text: provFrozen ? t("colab.gnext_frozen_both") : t("colab.gnext_frozen_txt"),
      kind: "frozen",
    };
  }
  if (provFrozen) {
    return {targetAt: null, label: t("colab.gnext_prov_frozen_lbl"), text: t("colab.gnext_prov_frozen_txt"), kind: "provider_frozen"};
  }
  if (provStatus === "reconcile_failed") {
    return {targetAt: null, label: t("colab.supply_rec_fail_badge"), text: t("colab.gnext_rec_fail_txt"), kind: "reconcile_failed"};
  }
  if (provStatus === "reconciling") {
    return {targetAt: null, label: t("colab.supply_reconciling_badge"), text: t("colab.gnext_reconciling_txt"), kind: "reconciling"};
  }
  if (provStatus === "stale") {
    const provInfo = pool?.provider_info || pool?.provider || null;
    const isUnconf = provInfo && provInfo.configured === false && provInfo.last_seen == null;
    if (!isUnconf) {
      return {targetAt: null, label: t("colab.gnext_stale_lbl"), text: t("colab.gnext_stale_txt"), kind: "stale"};
    }
  }
  const tasks = Array.isArray(gp.tasks) ? gp.tasks : [];
  const hasReconcileBlock = gp.has_reconcile_block;
  if (hasReconcileBlock) {
    if (gp.has_reconcile_attention) {
      return {targetAt: null, label: t("colab.grab_st_reconcile_lbl"), text: t("colab.gnext_reconcile_txt"), kind: "reconcile"};
    }
    return {targetAt: null, label: t("colab.supply_reconciling_badge"), text: t("colab.gnext_reconciling_txt"), kind: "reconciling"};
  }
  const rlAt = colabGrabInRateLimit(gp, now) ? Number(gp.rate_limit_until) : null;
  const tierCool = gp.tier_cool && typeof gp.tier_cool === "object" ? gp.tier_cool : {};
  const ineligSet = _colabIneligibleSet(gp.ineligible_tiers);
  const waitingTasks = tasks.filter(colabGrabWaiting);
  if (tasks.length && !waitingTasks.length) return null;
  const coolVals = Object.entries(tierCool)
    .filter(([tk, v]) => !ineligSet.has(tk) && typeof v === "number" && Number.isFinite(v) && v > now)
    .map(([, v]) => v);
  if (waitingTasks.length) {
    if (pool && pool.provider_online === false) {
      if (rlAt != null) {
        return {targetAt: rlAt, label: t("colab.cd_lbl_rl"), text: colabGrabCountdownText(t("colab.cd_lbl_rl"), rlAt, now, "rl"), kind: "rl"};
      }
      if (provStatus === "online") return {targetAt: null, label: t("colab.gnext_waiting_lbl"), text: t("colab.gnext_waiting_txt"), kind: "waiting"};
      return {targetAt: null, label: t("colab.gnext_offline_lbl"), text: t("colab.gnext_offline_txt"), kind: "offline"};
    }
    const hasExplicitNextCheck = typeof gp.next_check_at === "number" && Number.isFinite(gp.next_check_at);
    const nextCheckReady = (hasExplicitNextCheck && gp.next_check_at > now) ? gp.next_check_at : now;
    /** @type {Array<{taskReadyAt: number, coolDriven: boolean}>} */
    const readyEntries = [];
    let hasFreshImmediate = false;
    let allCool = true;
    /** @type {number | null} */
    let maxCool = null;
    for (const t of waitingTasks) {
      if (t.parked) continue;
      const expAt = typeof t.expires_at === "number" && Number.isFinite(t.expires_at) ? t.expires_at : null;
      if (expAt != null && expAt <= now) continue;
      const r = t.next_retry_at;
      const retryReady = (typeof r === "number" && Number.isFinite(r) && r > now) ? r : now;
      if (Array.isArray(t.targets) && !t.targets.length) continue;
      const tTargets = Array.isArray(t.targets) ? t.targets : gp.targets;
      const coolReady = _colabTierAllCoolUntil(tTargets, tierCool, now, ineligSet);
      if (coolReady === "all_ineligible") continue;
      const taskReadyAt = coolReady != null ? Math.max(retryReady, coolReady) : retryReady;
      if (expAt != null && expAt <= taskReadyAt) continue;
      if (Number.isFinite(taskReadyAt)) {
        const taskIsCooling = coolReady != null && coolReady > now;
        if (!taskIsCooling) {
          allCool = false;
        } else {
          maxCool = maxCool == null ? coolReady : Math.max(maxCool, coolReady);
        }
        readyEntries.push({taskReadyAt, coolDriven: taskIsCooling && coolReady >= retryReady});
        if (t.try_count === 0 && taskReadyAt <= now) hasFreshImmediate = true;
      }
    }
    if (readyEntries.length) {
      if (hasFreshImmediate && rlAt == null && hasExplicitNextCheck && gp.next_check_at <= now) {
        return {targetAt: null, label: t("colab.gnext_imm_lbl"), text: t("colab.gnext_imm_txt"), kind: "immediate"};
      }
      const minTaskReady = Math.min(...readyEntries.map(e => e.taskReadyAt));
      const minCoolDriven = readyEntries.some(e => e.taskReadyAt === minTaskReady && e.coolDriven);
      if (!hasExplicitNextCheck && pool) {
        if (rlAt != null) {
          return {targetAt: rlAt, label: t("colab.cd_lbl_rl"), text: colabGrabCountdownText(t("colab.cd_lbl_rl"), rlAt, now, "rl"), kind: "rl"};
        }
        const capBlocked = waitingTasks.some(t => t.last_reason === "session_cap")
          || (pool.detected_cap !== null && pool.detected_cap !== undefined && Number(pool.detected_cap) === 0);
        if (capBlocked) {
          const probeAt = typeof pool.next_probe_at === "number" && Number.isFinite(pool.next_probe_at) ? pool.next_probe_at : null;
          if (probeAt != null && probeAt > now) {
            return {targetAt: probeAt, label: t("colab.cd_lbl_probe"), text: colabGrabCountdownText(t("colab.cd_lbl_probe"), probeAt, now, "probe"), kind: "probe"};
          }
          return {targetAt: null, label: t("colab.gnext_cap_lbl"), text: t("colab.gnext_cap_txt"), kind: "cap"};
        }
        if (minTaskReady > now) {
          const isTier = allCool && maxCool != null && minTaskReady <= maxCool + 1 && minCoolDriven;
          const lbl = isTier ? t("colab.cd_lbl_tier_cool") : t("colab.cd_lbl_retry");
          const kind = isTier ? "tier" : "wait";
          return {targetAt: minTaskReady, label: lbl, text: colabGrabCountdownText(lbl, minTaskReady, now, kind), kind};
        }
        return null;
      }
      let targetAt = Math.max(nextCheckReady, minTaskReady);
      if (rlAt != null) targetAt = Math.max(targetAt, rlAt);
      if (rlAt != null && targetAt === rlAt) {
        return {
          targetAt,
          label: t("colab.cd_lbl_rl"),
          text: colabGrabCountdownText(t("colab.cd_lbl_rl"), targetAt, now, "rl"),
          kind: "rl",
        };
      }
      const isTier = rlAt == null && ((targetAt > nextCheckReady && minCoolDriven) || (allCool && maxCool != null && targetAt <= maxCool + 1 && minCoolDriven));
      if (isTier) {
        return {
          targetAt,
          label: t("colab.cd_lbl_tier_cool"),
          text: colabGrabCountdownText(t("colab.cd_lbl_tier_cool"), targetAt, now, "tier"),
          kind: "tier",
        };
      }
      return {
        targetAt,
        label: t("colab.cd_lbl_retry"),
        text: colabGrabCountdownText(t("colab.cd_lbl_retry"), targetAt, now, "wait"),
        kind: rlAt != null ? "rl" : "wait",
      };
    }
  }
  if (rlAt != null) {
    return {
      targetAt: rlAt,
      label: t("colab.cd_lbl_rl"),
      text: colabGrabCountdownText(t("colab.cd_lbl_rl"), rlAt, now, "rl"),
      kind: "rl",
    };
  }
  if (coolVals.length) {
    const targetAt = Math.min(...coolVals);
    return {
      targetAt,
      label: t("colab.cd_lbl_tier_cool"),
      text: colabGrabCountdownText(t("colab.cd_lbl_tier_cool"), targetAt, now, "tier"),
      kind: "tier",
    };
  }
  return null;
}

const colabGrabFollow = grabFollowClock();
function colabGrabClockClearTimer() {
  if (COLAB_GRAB_CLOCK) { clearInterval(COLAB_GRAB_CLOCK); COLAB_GRAB_CLOCK = null; }
}

function colabGrabClockStop() {
  colabGrabFollow();
  colabGrabClockClearTimer();
  if (COLAB_GRAB_CLOCK_VIS) {
    document.removeEventListener?.("visibilitychange", COLAB_GRAB_CLOCK_VIS);
    COLAB_GRAB_CLOCK_VIS = null;
  }
}

/** @param {boolean} [doFollow] */
function colabGrabClockTick(doFollow = true) {
  const r = route();
  if (r.kind !== "colab" && !DKEY?.startsWith("colabgrab:")) { colabGrabClockStop(); return; }
  const els = document.querySelectorAll("[data-cgrab-cd]");
  if (!els.length) { colabGrabClockStop(); return; }
  const nowSec = Date.now() / 1000;
  let due = false, hasActive = false;
  els.forEach(el => {
    const at = Number(el.getAttribute("data-cgrab-cd"));
    const lbl = el.getAttribute("data-cgrab-lbl") || t("colab.cd_lbl_retry");
    const kind = el.getAttribute("data-cgrab-kind") || "";
    const rem = Math.round(at - nowSec);
    if (el.hasAttribute("data-cgrab-wait") && rem <= 0) due = true;
    if (!Number.isFinite(at) || at <= 0) return;
    if (rem > 0) hasActive = true;
    el.textContent = colabGrabCountdownText(lbl, at, nowSec, kind);
  });
  if (doFollow && colabGrabFollow(due && !OFFLINE, overviewReads > 0 || PENDING || !!TL.d)) return poll(undefined, true);
  if (!hasActive && !due) colabGrabClockStop();
}

function colabGrabClockOnVis() {
  if (document.hidden) { colabGrabClockClearTimer(); return; }
  colabGrabClockSync();
}

function colabGrabClockSync() {
  const onColab = route().kind === "colab" || DKEY?.startsWith("colabgrab:");
  const hasEls = onColab && LIVE && !!document.querySelector("[data-cgrab-cd]");
  if (!hasEls) { colabGrabClockStop(); return; }
  if (!COLAB_GRAB_CLOCK_VIS && typeof document.addEventListener === "function") {
    COLAB_GRAB_CLOCK_VIS = colabGrabClockOnVis;
    document.addEventListener("visibilitychange", COLAB_GRAB_CLOCK_VIS);
  }
  if (document.hidden) { colabGrabClockClearTimer(); return; }
  if (!COLAB_GRAB_CLOCK) {
    COLAB_GRAB_CLOCK = setInterval(() => colabGrabClockTick(true), 1000);
    colabGrabClockTick(false);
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
  const go = `<button type="button" class="btn pri dz" ${attrs} data-cp-yes="1">${esc(t("colab.btn_confirm_pfx", {label}))}</button>`;
  return popConfirm(btn, open, `<b>${esc(label)}${esc(t("colab.qmark"))}</b><div class="rn-note">${esc(impact)}</div>`, go);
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

/** @param {any} hostView @param {any} [gpFallback] */
function colabUnfreezeImpact(hostView, gpFallback) {
  const po = hostView?.provider?.pending_ops;
  const tasks = Array.isArray(hostView?.grab?.tasks)
    ? hostView.grab.tasks
    : (Array.isArray(gpFallback?.tasks) ? gpFallback.tasks : []);
  const rec = tasks.filter(x => x?.status === "needs_reconcile").length;
  if (po && typeof po === "object") {
    return t("colab.unfreeze_impact_counts", {
      inflight: Number(po.inflight || 0),
      outbox: Number(po.outbox || 0),
      stops: Number(po.manual_stops || 0),
      rec,
    });
  }
  return hostView?.provider
    ? t("colab.unfreeze_impact")
    : t("colab.unfreeze_impact_unverified");
}

/** @param {string} pid */
async function colabFetchHostForUnfreeze(pid) {
  const pre = D?._colab_host?.[pid] || null;
  if (pre) {
    COLAB_UNFREEZE_HOST[pid] = pre;
    return pre;
  }
  if (!LIVE) {
    delete COLAB_UNFREEZE_HOST[pid];
    return null;
  }
  const deadline = grabReadDeadline();
  try {
    const r = await api(withScope(colabPoolApi(pid, "/host")), {cache: "no-store"}, {signal: deadline.signal});
    const j = await r.json().catch(() => null);
    if (r.ok && j) {
      COLAB_UNFREEZE_HOST[pid] = j;
      return j;
    }
  } catch {} finally {
    deadline.clear();
  }
  delete COLAB_UNFREEZE_HOST[pid];
  return null;
}

function colabJobKey(act, pid, project, jobs, job, aid = "") {
  return JSON.stringify([act, pid, project, jobs, job, aid]);
}

/**
 * 取消保卡重接阻塞短码到本地化说明的唯一映射。
 * @param {any} rec
 */
function colabRecoveryCancelReason(rec) {
  const code = String(rec?.blocked_by || "");
  if (code === "awaiting_probe") return t("colab.rec_blk_awaiting_probe");
  if (code === "result_unconfirmed") return t("colab.rec_blk_result_unconfirmed");
  if (code === "provider_upgrade") return t("colab.rec_blk_provider_upgrade");
  if (code === "vm_upgrade") return t("colab.rec_blk_vm_upgrade");
  if (code === "provider_unverified") return t("colab.rec_blk_provider_unverified");
  if (code === "identity_conflict") return t("colab.rec_blk_identity_conflict");
  if (code === "channel_busy") return t("colab.rec_blk_channel_busy");
  if (code === "occupied") return t("colab.rec_blk_occupied");
  if (code === "unverified") return t("colab.rec_blk_unverified");
  if (code === "timeout") return t("colab.rec_blk_timeout");
  if (code === "stale") return t("colab.rec_blk_stale");
  return String(rec?.blocked_reason || "");
}

/**
 * 空闲热卡（warm_idle）或已核实取消重接卡「立即释卡」唯一操作规格（popMenu「更多 ▾」菜单项与 subPops 原地 popConfirm 共用）。
 * @param {any} p
 * @param {any} wc
 * @param {string} hid
 * @param {string} label
 */
function colabWarmReleaseSpec(p, wc, hid, label) {
  if (!p?.actions || !colabAllowed(wc, "release") || !wc.actions.release.confirm) return null;
  const sname = String(wc.session_name || "").trim();
  const safeHid = String(hid || wc.host_id || "").trim();
  const keyId = sname || safeHid;
  if (!keyId) return null;
  const relAct = wc.actions.release;
  const cancelRec = !!relAct.confirm_recovery_cancel;
  const recGen = cancelRec && typeof relAct.recovery_generation === "number" && Number.isFinite(relAct.recovery_generation)
    ? relAct.recovery_generation : null;
  const iid = String(wc.instance_id || "").trim();
  const resultRisk = !cancelRec && !!relAct.result_risk;
  const popKey = JSON.stringify(["release-warm", p.pool_id, keyId]);
  const attrs = `data-cp-act="release-warm" data-cpid="${esc(p.pool_id)}" data-sname="${esc(sname)}" data-hid="${esc(safeHid)}"`
    + (iid ? ` data-iid="${esc(iid)}"` : "")
    + (cancelRec ? ` data-rec-cancel="1"${recGen !== null ? ` data-rec-gen="${esc(String(recGen))}"` : ""}` : "");
  const title = cancelRec ? t("colab.warm_rel_cancel_title") : t("colab.warm_rel_title");
  const impact = cancelRec
    ? t("colab.warm_rel_cancel_impact", {name: sname || label || keyId})
    : (resultRisk
      ? t("colab.warm_rel_impact_risk", {name: sname || label || keyId})
      : t("colab.warm_rel_impact", {name: sname || label || keyId}));
  const sub = cancelRec
    ? t("colab.warm_rel_cancel_sub")
    : (resultRisk ? t("colab.warm_rel_sub_risk") : t("colab.warm_rel_sub"));
  return {
    keyId,
    popKey,
    menuItem: {
      label: title,
      sub,
      ico: "power",
      danger: true,
      attrs,
      tip: impact,
    },
    subPop: {
      open: popIs("colab", popKey),
      keep: false,
      body: () => `<b>${esc(title)}${esc(t("colab.qmark"))}</b><div class="rn-note">${esc(impact)}</div>`,
      go: () => `<button type="button" class="btn pri dz" ${attrs} data-cp-yes="1">${esc(t("colab.btn_confirm_pfx", {label: title}))}</button>`,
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
  return m[2] === "hm" ? t("colab.tier_hm_lbl", {accel: m[1]}) : m[1];
}

function colabGrabAttTitle(att) {
  if (!att) return "";
  const partial = !!(att.waiting_count > 0 && (att.tripped || att.paused));
  if (att.frozen) return t("colab.gp_att_frozen");
  if (partial && att.needs_reconcile) return t("colab.gp_att_partial_rec");
  if (partial) return t("colab.gp_att_partial");
  if (att.tripped && att.needs_reconcile) return t("colab.gp_att_trip_rec");
  if (att.tripped) return t("colab.gp_att_tripped");
  if (att.needs_reconcile) return t("colab.gp_att_reconcile");
  if (att.paused_only) return t("colab.gp_att_paused");
  return att.title || "";
}





// 分页结果也按原任务身份复核，换池或刷新后不沿用旧按钮。
function colabWaitingAction(p, d, op) {
  const row = colabQueueView(p).items.find(x => x.project === d.proj && x.queue === d.jobs && x.name === d.job);
  return colabAllowed(row, op) && (op !== "remove" || (row.actions.remove.confirm && String(row.job_id) === d.jid));
}

// 撤单预约按钮唯一实现：等待行与热卡共用，必须携带原 job_id，且以服务端 actions.cancel_reservation 为准。
function colabCancelResBtn(pid, item, src = "wait") {
  const act = item?.actions?.cancel_reservation;
  if (!LIVE || !act?.visible) return "";
  const proj = String(item.project || (src === "card" ? item.current_project : "") || "");
  const jobs = String((src === "card" ? (item.jobs_name || item.current_jobs) : item.queue) || "");
  const job = String((src === "card" ? (item.job_name || item.current_job) : item.name) || "");
  const jid = item.job_id != null && Number.isInteger(Number(item.job_id)) && Number(item.job_id) > 0 ? String(item.job_id) : "";
  if (!pid || !proj || !jobs || !job || !jid) return "";
  const isPending = act.reason_code === "cancel_pending" || item.reservation_state === "cancel_pending";
  if (colabAllowed(item, "cancel_reservation") && act.confirm) {
    const attrs = `data-cp-act="q-cancel-res" data-cp-src="${esc(src)}" data-cpid="${esc(pid)}" data-proj="${esc(proj)}" data-jobs="${esc(jobs)}" data-job="${esc(job)}" data-jid="${esc(jid)}"`;
    return colabConfirmBtn(
      colabJobKey("q-cancel-res", pid, proj, jobs, job, `${src}:${jid}`),
      attrs,
      t("colab.act_cancel_res"),
      t("colab.act_cancel_res_confirm", {proj, name: job}),
    );
  }
  const lbl = t(isPending ? "colab.act_cancel_pending" : "colab.act_cancel_res");
  const rsn = act.reason || (isPending ? t("colab.wait_cancel_pending_why") : "");
  return `<button type="button" class="btn mini-btn"${isPending ? "" : " dz"} disabled${rsn ? ` ${tip(rsn)}` : ""}>${esc(lbl)}</button>`;
}

// 撤单提交前复核等待行或热卡上的原任务编号与最新资格。
function colabCancelResTarget(p, d) {
  const qHit = colabQueueView(p).items.find(x =>
    x.project === d.proj && x.queue === d.jobs && x.name === d.job && String(x.job_id) === d.jid);
  const cHit = (p.warm_cards || []).find(c =>
    (c.project || c.current_project) === d.proj
    && (c.jobs_name || c.current_jobs) === d.jobs
    && (c.job_name || c.current_job) === d.job
    && String(c.job_id) === d.jid);
  const row = qHit && colabAllowed(qHit, "cancel_reservation") && qHit.actions?.cancel_reservation?.confirm
    ? qHit
    : (cHit && colabAllowed(cHit, "cancel_reservation") && cHit.actions?.cancel_reservation?.confirm ? cHit : null);
  return row;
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
    const rest = key.replace(/^(?:default|all):/, "");
    if (!colabPoolVisible(rest.slice(0, rest.lastIndexOf(":")))) {
      delete COLAB_SER[key];
      if (typeof etagClear === "function") etagClear(`cser:${key}`);
    }
  }
  for (const pid of Object.keys(COLAB_HIST_UI)) {
    if (colabPoolVisible(pid)) continue;
    if (COLAB_SER_PREWARM[pid]) { clearTimeout(COLAB_SER_PREWARM[pid]); delete COLAB_SER_PREWARM[pid]; }
    delete COLAB_HIST_UI[pid];
    delete COLAB_RACKS_TAB[pid];
    delete COLAB_LEDGER[pid];
    delete COLAB_Q_MORE[pid];
  for (const k of Object.keys(COLAB_MANUAL_STOPPING)) {
    if (k.startsWith(`${pid}:`)) delete COLAB_MANUAL_STOPPING[k];
  }
  if (COLAB_MANUAL_STOP_ASK && COLAB_MANUAL_STOP_ASK.startsWith(`${pid}:`)) COLAB_MANUAL_STOP_ASK = null;
    for (const key of Object.keys(PHKG)) if (key.startsWith(`ch:${pid}:`)) delete PHKG[key];
  }
  for (const pid of new Set([...Object.keys(COLAB_TL_VIEW), ...Object.keys(COLAB_TL_HIST), ...Object.keys(COLAB_TL_GEOM)])) {
    if (!colabPoolVisible(pid)) colabTimelineClearPool(pid);
  }
}

/** @param {any} p */
function colabHistState(p) {
  const pid = p.pool_id;
  const shared = colabIsShared(p);
  const defTab = shared ? "usage" : "cu";
  if (!COLAB_HIST_UI[pid]) COLAB_HIST_UI[pid] = {tab: defTab, range: "24h", focus: null, metric: "cu"};
  const st = COLAB_HIST_UI[pid];
  if (!shared && st.tab === "usage") st.tab = "cu";
  if (st.metric !== "gpu_h") st.metric = "cu";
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
  const e = COLAB_SER[`${viewScope()}:${pid}:${range}`];
  return e ? {data: e.data, busy: !!e.busy, err: e.err} : {data: null, busy: false, err: null};
}
/**
 * 24h 曲线就绪后静默预热 7d（对齐 sched.js:schedulePoolSeriesPrewarm）。
 * @param {string} pid
 */
function scheduleColabSeriesPrewarm(pid) {
  if (!LIVE || !pid || D?._colab_series?.[pid]?.["7d"]) return;
  const k7 = `${viewScope()}:${pid}:7d`, cur7 = COLAB_SER[k7];
  if (cur7 && (cur7.busy || (cur7.data && Date.now() - cur7.at < 60000))) return;
  if (COLAB_SER_PREWARM[pid]) clearTimeout(COLAB_SER_PREWARM[pid]);
  const delay = typeof PSER_PREWARM_DELAY_MS === "number" ? PSER_PREWARM_DELAY_MS : 180;
  COLAB_SER_PREWARM[pid] = setTimeout(() => {
    delete COLAB_SER_PREWARM[pid];
    if (!LIVE || route().kind !== "colab" || !colabPoolVisible(pid)) return;
    ensureColabSeries(pid, "7d", false, {silent: true});
  }, delay);
}
/**
 * @param {string} pid
 * @param {string} range
 * @param {boolean} [force]
 * @param {{silent?: boolean}} [opts]
 */
function ensureColabSeries(pid, range, force = false, opts = {}) {
  if (D?._colab_series?.[pid]?.[range]) return;
  if (!LIVE) return;
  const sc = viewScope(), key = `${sc}:${pid}:${range}`, etagKey = `cser:${key}`, now = Date.now(), cur = COLAB_SER[key];
  if (!force && cur) {
    if (cur.busy) return;
    if (cur.data && now - cur.at < 60000) return;
    if (cur.err && now - cur.at < 15000) return;
  }
  if (!cur?.data || force) etagClear(etagKey);
  const prevData = cur?.data || null;
  const seq = ++COLAB_SER_SEQ;
  const request = {data: prevData, busy: true, err: null, at: now, seq};
  COLAB_SER[key] = request;
  const url = withScope(`${colabPoolApi(pid, "/series")}?range=${encodeURIComponent(range)}`, sc);
  etagFetch(url, etagKey, {retry: true}).then(res => {
    if (COLAB_SER[key] !== request) return;
    COLAB_SER[key] = {data: res.notModified ? prevData : (res.body || null), busy: false, err: null, at: Date.now(), seq};
    if (route().kind === "colab" && !opts.silent) render(false);
    if (range === "24h" && !opts.silent) scheduleColabSeriesPrewarm(pid);
  }).catch(e => {
    if (COLAB_SER[key] !== request) return;
    const msg = String(e?.message || e || "");
    const is403 = /\b403\b/.test(msg);
    if (is403) etagClear(etagKey);
    COLAB_SER[key] = {data: is403 ? null : prevData, busy: false, err: colabFriendlyErr(msg, t("colab.err_load_series")), at: Date.now(), seq};
    if (route().kind === "colab" && !opts.silent) render(false);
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
    if (!["usage", "cu", "gpu", "vram", "cpu", "mem"].includes(val)) return;
    if (!colabIsShared(p) && val === "usage") return;
    st.tab = val;
  } else if (act === "range") {
    if (!["24h", "7d", "30d"].includes(val)) return;
    st.range = val;
    ensureColabSeries(pid, val);
  } else if (act === "metric") {
    if (val !== "cu" && val !== "gpu_h") return;
    st.metric = val;
  } else if (act === "focus") {
    st.focus = !val || st.focus === val ? null : val;
  } else if (act === "retry") {
    ensureColabSeries(pid, st.range, true);
  }
  render(false);
}

function colabHistCovOpts() {
  return {
    steps: {"24h": t("colab.hist_step_24h"), "7d": t("colab.hist_step_7d"), "30d": t("colab.hist_step_30d")},
    showPct: false,
    noDataText: t("colab.hist_no_data"),
  };
}

/**
 * 成员占用指标分段开关（CU / 占卡时长，对齐 sched.js:poolHistUsageCtrl）。
 * @param {any} p
 * @param {{metric: "cu" | "gpu_h"}} st
 */
function colabHistUsageCtrl(p, st) {
  const btns = [["cu", t("colab.hist_metric_cu")], ["gpu_h", t("colab.hist_metric_gpu_h")]].map(([k, lbl]) =>
    `<button type="button" class="${st.metric === k ? "on" : ""}" aria-pressed="${st.metric === k}" data-ch-metric="${k}" data-cpid="${esc(p.pool_id)}">${esc(lbl)}</button>`
  ).join("");
  return `<div class="ph-u-ctrl"><div class="seg colab-hist-mseg" role="group" aria-label="${esc(t("colab.hist_metric_aria"))}">${btns}</div>${helpTip("colab_usage")}</div>`;
}

/**
 * Colab 池趋势图：多人成员占用堆叠/单成员独看（复用 sched.js 唯一 poolHistStackedChart，支持 CU / 占卡时长切换）。
 * @param {any} p
 * @param {any} ser
 * @param {{tab: string, range: string, focus: string | null, metric: "cu" | "gpu_h"}} st
 */
function colabHistUsageSvg(p, ser, st) {
  const tsArr = Array.isArray(ser.ts) ? ser.ts : [];
  const n = tsArr.length;
  const rawMems = Array.isArray(ser.members) ? ser.members : [];
  const curMemSet = new Set((p.members || []).map(x => String(x).toLowerCase()));
  const met = st.metric === "gpu_h" ? "gpu_h" : "cu";
  const isGh = met === "gpu_h";
  const ctrlHtml = colabHistUsageCtrl(p, st);
  /** @type {Array<{key: string, label: string, vals: number[], tot: number, color: string, fill: string, hatch: boolean}>} */
  const series = [];
  rawMems.forEach((m, idx) => {
    const vals = Array.isArray(m[met]) ? m[met] : [];
    const tot = Number(isGh ? m.total_gpu_h : m.total_cu) || 0;
    const key = String(m.key || m.label || "");
    const inPool = m.in_pool !== undefined ? !!m.in_pool : curMemSet.has(key.toLowerCase());
    if (tot <= 0 && !vals.some(v => v > 0) && !inPool) return;
    const col = poolMemColor(m.label || key, idx);
    series.push({key, label: String(m.label || key), vals, tot, color: col, fill: col, hatch: false});
  });
  const rngLbl = st.range === "30d" ? t("colab.hist_rng_30d") : st.range === "7d" ? t("colab.hist_rng_7d") : t("colab.hist_rng_24h");
  const hasAnyData = series.some(sr => sr.tot > 0 || sr.vals.some(v => v > 0));
  if (!n || !series.length || !hasAnyData) {
    if (st.focus && !series.some(sr => sr.key === st.focus)) st.focus = null;
    return {
      svg: `<div class="ph-empty sm mut">${esc(t(isGh ? "colab.hist_empty_usage_gh" : "colab.hist_empty_usage", {rng: rngLbl}))}</div>`,
      foot: `<div class="ph-foot ph-foot-usage sm mut"><span class="ph-stat">${esc(poolHistCovText(ser.covered_buckets, n, st.range, colabHistCovOpts()))}</span><span class="sp"></span>${ctrlHtml}</div>`,
    };
  }
  if (st.focus && !series.some(sr => sr.key === st.focus)) st.focus = null;
  const ghUnit = t("colab.hist_unit_gh");
  return poolHistStackedChart({
    tsArr,
    series,
    focus: st.focus,
    range: st.range,
    tipRange: st.range === "24h" ? "24h" : "7d",
    tickFmt: poolHistTickFmt,
    bucketS: Number(ser.bucket_s || (st.range === "30d" ? 86400 : st.range === "7d" ? 21600 : 3600)),
    endCap: typeof ser.end === "number" && Number.isFinite(ser.end) ? ser.end : null,
    soloMinMax: isGh ? 0.5 : 0.2,
    stackMinMax: 1,
    grpPrefix: `ch:${p.pool_id}:${st.range}:usage:${met}`,
    ariaTitle: p.label,
    yLabelFmt: v => isGh ? `${Number.isInteger(v) ? v : g1(v)}h` : `${Number.isInteger(v) ? v : g1(v)} CU`,
    totUnit: isGh ? ghUnit : "CU",
    focusAttr: "data-ch-focus",
    idAttr: "data-cpid",
    poolId: p.pool_id,
    withTips: false,
    footRightHtml: ctrlHtml,
    soloTipFn: (head, focused, v) => isGh
      ? `${head}\n${v <= 0.005 ? t("colab.hist_tip_no_usage", {who: focused.label}) : t("colab.hist_tip_who_gh", {who: focused.label, gh: g1(v)})}\n${t("colab.hist_tip_cum_gh", {rng: rngLbl, gh: g1(focused.tot)})}`
      : `${head}\n${v <= 0.005 ? t("colab.hist_tip_no_usage", {who: focused.label}) : t("colab.hist_tip_who_cu", {who: focused.label, cu: fmtCu(v)})}\n${t("colab.hist_tip_cum", {rng: rngLbl, cu: fmtCu(focused.tot)})}`,
    stackTipFn: (head, tot, parts) => {
      if (tot <= 0.005) return `${head}\n${t(isGh ? "colab.hist_tip_stack_empty_gh" : "colab.hist_tip_stack_empty")}`;
      if (isGh) return `${t("colab.hist_tip_stack_tot_gh", {head, gh: g1(tot)})}\n${parts.map(x => `· ${t("colab.hist_tip_who_gh", {who: x.label, gh: g1(x.v)})}`).join("\n")}`;
      return `${t("colab.hist_tip_stack_tot", {head, cu: fmtCu(tot)})}\n${parts.map(x => `· ${t("colab.hist_tip_who_cu", {who: x.label, cu: fmtCu(x.v)})}`).join("\n")}`;
    },
  });
}

/**
 * Colab 池单维趋势图（CU 消耗 / GPU / 显存 / CPU / 内存），复用 sched.js 的 poolHistLinePaths 与 poolHistChartHtml。
 * CPU 缺核数上限导致 cpu_pct 为 null 时优雅退化绘制绝对核数，严禁出现 NaN / null%。
 * @param {any} p
 * @param {any} ser
 * @param {{tab: string, range: string, focus: string | null, metric?: string}} st
 */
function colabHistLineSvg(p, ser, st) {
  const PW = 500, PH = 160;
  const tsArr = Array.isArray(ser.ts) ? ser.ts : [];
  const n = tsArr.length;
  const rngLbl = st.range === "30d" ? t("colab.hist_rng_30d") : st.range === "7d" ? t("colab.hist_rng_7d") : t("colab.hist_rng_24h");
  if (!n) return {svg: `<div class="ph-empty sm mut">${esc(t("colab.hist_empty_hist"))}</div>`, foot: `<div class="ph-foot sm mut"><span class="ph-stat">${esc(t("colab.hist_empty_hist"))}</span></div>`};
  const m = ser.metrics || {}, sum = ser.summary || {}, tab = st.tab;
  const isFin = v => typeof v === "number" && Number.isFinite(v);
  const cpuPctArr = Array.isArray(m.cpu_pct) ? m.cpu_pct : [];
  const cpuUsedArr = Array.isArray(m.cpu_used) ? m.cpu_used : [];
  const cpuAllHavePct = cpuPctArr.some(isFin) && !cpuUsedArr.some((v, i) => isFin(v) && !isFin(cpuPctArr[i]));
  const rawVals = tab === "cu" ? (m.cu || [])
    : tab === "gpu" ? (m.gpu || [])
    : tab === "vram" ? (m.vram_pct || [])
    : tab === "cpu" ? (cpuAllHavePct ? cpuPctArr : cpuUsedArr)
    : (m.mem_pct || []);
  const validVals = rawVals.filter(isFin);
  if (!validVals.length) {
    return {
      svg: `<div class="ph-empty sm mut">${esc(t("colab.hist_empty_dim", {rng: rngLbl}))}</div>`,
      foot: `<div class="ph-foot sm mut"><span class="ph-stat">${esc(poolHistCovText(ser.covered_buckets, n, st.range, colabHistCovOpts()))}</span></div>`,
    };
  }
  const isPct = tab !== "cu" && (tab !== "cpu" || cpuAllHavePct), isBar = tab === "cu";
  const rawMax = Math.max(...validVals);
  const yMax = isPct ? (rawMax > 100 ? poolHistNiceMax(rawMax, 100) : 100) : poolHistNiceMax(rawMax, tab === "cpu" ? 4 : 0.5);
  const stroke = tab === "cu" ? "var(--accent)" : tab === "gpu" ? "var(--ok)" : tab === "vram" ? "#7C4DFF" : tab === "cpu" ? "var(--ok)" : "var(--warn)";
  const X = i => +(isBar ? PW * (i + 0.5) / n : (n > 1 ? PW * i / (n - 1) : PW / 2)).toFixed(1);
  const Y = v => +(PH * (1 - Math.max(0, Math.min(yMax, v)) / yMax)).toFixed(1);
  const xPct = i => +(isBar ? 100 * (i + 0.5) / n : (n > 1 ? 100 * i / (n - 1) : 50)).toFixed(2);
  const yPct = v => +(100 * (1 - Math.max(0, Math.min(yMax, v)) / yMax)).toFixed(2);
  const {linePaths, areaPaths, soloDots} = isBar
    ? {linePaths: [], areaPaths: [], soloDots: []}
    : poolHistLinePaths(rawVals, n, X, Y, xPct, yPct, PH, stroke);
  const barW = Math.max(1.6, Math.min(68 / Math.max(1, n), 12)).toFixed(2);
  const barsHtml = isBar ? rawVals.map((v, i) => {
    if (!isFin(v) || v <= 0) return "";
    const hPct = Math.max(0, Math.min(100, 100 * v / yMax)).toFixed(2);
    return `<i class="ph-bar" style="left:${xPct(i)}%;width:${barW}%;height:${hPct}%;background:${stroke}" aria-hidden="true"></i>`;
  }).join("") : "";
  const coreS = t("colab.hist_unit_core_short");
  const yTicks = isPct && yMax === 100 ? [100, 50, 0] : [yMax, +(yMax / 2).toFixed(1), 0];
  const yLabels = yTicks.map(v => isPct ? `${v}%` : tab === "cpu" ? `${v}${coreS}` : `${Number.isInteger(v) ? v : g1(v)} CU`);
  const gridHtml = yTicks.map(v => `<line x1="0" x2="${PW}" y1="${Y(v)}" y2="${Y(v)}" stroke="var(--line)" stroke-dasharray="${v === 0 ? "" : "3 3"}" stroke-width="1" vector-effect="non-scaling-stroke"/>`).join("");
  const ref90 = tab === "mem" && yMax >= 90
    ? `<line x1="0" x2="${PW}" y1="${Y(90)}" y2="${Y(90)}" stroke="var(--bad)" stroke-dasharray="3 3" stroke-width="1" opacity=".55" vector-effect="non-scaling-stroke"/>` : "";
  const xTickIdxs = n <= 1 ? [0] : [0, Math.round((n - 1) * 0.25), Math.round((n - 1) * 0.5), Math.round((n - 1) * 0.75), n - 1];
  const xLabels = [...new Set(xTickIdxs)].map(ix => poolHistTickFmt(tsArr[ix], st.range));
  const grp = `ch:${p.pool_id}:${st.range}:${tab}`;
  const bucketS = Number(ser.bucket_s || (st.range === "30d" ? 86400 : st.range === "7d" ? 21600 : 3600));
  const endCap = isFin(ser.end) ? ser.end : null;
  PHKG[grp] = {
    n, bar: isBar, xOf: i => X(i), xPct: i => xPct(i),
    yPct: i => { const v = rawVals[i]; return isFin(v) ? yPct(v) : null; },
    at: i => {
      if (i < 0 || i >= n) return "";
      const head = poolHistRangeTip(tsArr[i], bucketS, st.range === "24h" ? "24h" : "7d", endCap);
      const v = rawVals[i];
      if (!isFin(v)) return `${head}\n${t("colab.hist_tip_empty_bucket")}`;
      if (tab === "cu") return `${head}\n${t("colab.hist_tip_cu", {cu: fmtCu(v)})}`;
      if (tab === "gpu") return `${head}\n${t("colab.hist_tip_gpu", {pct: g1(v)})}`;
      if (tab === "vram") return `${head}\n${t("colab.hist_tip_vram", {pct: g1(v)})}`;
      if (tab === "cpu") {
        const cu = m.cpu_used?.[i], ct = m.cpu_total?.[i], cp = m.cpu_pct?.[i];
        return `${head}\n${t("colab.hist_tip_cpu", {used: isFin(cu) ? g1(cu) : "—", tot: isFin(ct) ? ` / ${g1(ct)}` : "", pct: isFin(cp) ? (langResolved() === "en" ? ` (${g1(cp)}%)` : `（${g1(cp)}%）`) : ""})}`;
      }
      const mu = m.mem_used?.[i], mt = m.mem_total?.[i];
      return `${head}\n${isFin(mu) && isFin(mt) ? t("colab.hist_tip_mem_pair", {used: g1(mu), tot: g1(mt), pct: g1(v)}) : t("colab.hist_tip_mem_pct", {pct: g1(v)})}`;
    },
  };
  const pkTsFmt = ts => isFin(ts) && ts > 0 ? t("colab.hist_foot_peak_ts", {ts: poolHistTickFmt(ts, st.range)}) : "";
  let footL = "";
  if (tab === "cu" && sum.cu) {
    footL = t("colab.hist_foot_cu_tot", {val: `<b class="num">${fmtCu(sum.cu.total)}</b>`})
      + (isFin(sum.cu.avg) ? t("colab.hist_foot_cu_avg", {val: `<b class="num">${fmtCu(sum.cu.avg)}</b>`}) : "")
      + (isFin(sum.cu.peak) ? t("colab.hist_foot_cu_peak", {val: `<b class="num">${fmtCu(sum.cu.peak)}</b>`}) + esc(pkTsFmt(sum.cu.peak_ts)) : "");
  } else if (tab === "gpu" && isFin(sum.gpu?.avg)) {
    footL = t("colab.hist_foot_avg_peak", {avg: `<b class="num">${g1(sum.gpu.avg)}%</b>`, peak: `<b class="num">${isFin(sum.gpu.peak) ? g1(sum.gpu.peak) : "—"}%</b>`}) + esc(pkTsFmt(sum.gpu.peak_ts));
  } else if (tab === "vram" && isFin(sum.vram?.avg_pct)) {
    footL = t("colab.hist_foot_avg_peak", {avg: `<b class="num">${g1(sum.vram.avg_pct)}%</b>`, peak: `<b class="num">${isFin(sum.vram.peak_pct) ? g1(sum.vram.peak_pct) : "—"}%</b>`}) + esc(pkTsFmt(sum.vram.peak_ts));
  } else if (tab === "cpu" && isFin(sum.cpu?.avg_used)) {
    const pkPct = sum.cpu.peak_pct, pkPctTs = sum.cpu.peak_pct_ts ?? sum.cpu.peak_ts, pkPctUsed = sum.cpu.peak_pct_used ?? sum.cpu.peak_abs ?? sum.cpu.peak_used;
    const pkUsed = sum.cpu.peak_used ?? sum.cpu.peak_abs, pkUsedTs = sum.cpu.peak_used_ts ?? sum.cpu.peak_ts;
    if (cpuAllHavePct && isFin(sum.cpu.avg_pct) && isFin(pkPct)) {
      footL = t("colab.hist_foot_cpu_pct", {
        avg: `<b class="num">${g1(sum.cpu.avg_pct)}</b>`, avg_u: g1(sum.cpu.avg_used),
        peak: `<b class="num">${g1(pkPct)}</b>`, pk_u: isFin(pkPctUsed) ? g1(pkPctUsed) : "—",
        unit: esc(coreS), ts: esc(pkTsFmt(pkPctTs)),
      });
    } else if (isFin(pkUsed)) {
      footL = t("colab.hist_foot_cpu_abs", {
        avg: `<b class="num">${g1(sum.cpu.avg_used)}</b>`, peak: `<b class="num">${g1(pkUsed)}</b>`,
        unit: esc(t("colab.hist_unit_core")), ts: esc(pkTsFmt(pkUsedTs)),
      });
    }
  } else if (tab === "mem" && isFin(sum.mem?.avg_pct)) {
    const pkUsed = sum.mem.peak_used ?? sum.mem.peak_abs, pkTot = sum.mem.peak_total;
    const absExt = isFin(pkUsed) && isFin(pkTot) ? esc(t("colab.hist_foot_mem_abs", {used: g1(pkUsed), tot: g1(pkTot)})) : "";
    footL = t("colab.hist_foot_avg_peak", {avg: `<b class="num">${g1(sum.mem.avg_pct)}%</b>`, peak: `<b class="num">${isFin(sum.mem.peak_pct) ? g1(sum.mem.peak_pct) : "—"}%</b>`}) + absExt + esc(pkTsFmt(sum.mem.peak_ts));
  }
  const foot = `<div class="ph-foot sm mut"><span class="ph-stat">${footL || esc(t("colab.hist_foot_no_sum"))}</span><span class="sp"></span><span class="ph-cov num">${esc(poolHistCovText(ser.covered_buckets, n, st.range, colabHistCovOpts()))}</span></div>`;
  const svgHtml = `<svg class="ph-svg" viewBox="0 0 ${PW} ${PH}" preserveAspectRatio="none" data-phg="${esc(grp)}" role="img" aria-label="${esc(t("colab.hist_svg_aria", {label: p.label}))}">
    ${gridHtml}${ref90}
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
    ? [["usage", t("colab.hist_tab_usage")], ["cu", t("colab.hist_tab_cu")], ["gpu", t("colab.hist_tab_gpu")], ["vram", t("colab.hist_tab_vram")], ["cpu", t("colab.hist_tab_cpu")], ["mem", t("colab.hist_tab_mem")]]
    : [["cu", t("colab.hist_tab_cu")], ["gpu", t("colab.hist_tab_gpu")], ["vram", t("colab.hist_tab_vram")], ["cpu", t("colab.hist_tab_cpu")], ["mem", t("colab.hist_tab_mem")]];
  const tabBtns = tabs.map(([k, lbl]) =>
    `<button type="button" class="ph-tab${st.tab === k ? " on" : ""}" role="tab" aria-selected="${st.tab === k}" data-ch-tab="${k}" data-cpid="${esc(p.pool_id)}">${esc(lbl)}</button>`
  ).join("");
  const rngBtns = [["24h", "24h"], ["7d", t("colab.hist_rng_short_7d")], ["30d", t("colab.hist_rng_short_30d")]].map(([k, lbl]) =>
    `<button type="button" class="ph-rng${st.range === k ? " on" : ""}" aria-pressed="${st.range === k}" data-ch-range="${k}" data-cpid="${esc(p.pool_id)}">${lbl}</button>`
  ).join("");
  let bodyHtml = "", footHtml = "", errNote = "";
  if (ser) {
    const out = st.tab === "usage" ? colabHistUsageSvg(p, ser, st) : colabHistLineSvg(p, ser, st);
    bodyHtml = `<div class="ph-svg-wrap${busy ? " is-busy" : ""}">${out.svg}</div>`;
    footHtml = out.foot;
    if (err) {
      errNote = `<div class="ph-err sm"><span>${esc(t("colab.hist_refresh_err", {err}))}</span><button type="button" class="btn mini-btn" data-ch-retry="1" data-cpid="${esc(p.pool_id)}">${esc(t("colab.hist_retry"))}</button></div>`;
    }
  } else {
    const emptyMsg = busy ? esc(t("colab.hist_loading"))
      : err ? `${esc(t("colab.hist_load_err", {err}))}<button type="button" class="btn mini-btn" style="margin-left:6px" data-ch-retry="1" data-cpid="${esc(p.pool_id)}">${esc(t("colab.hist_retry"))}</button>`
      : esc(LIVE ? t("colab.hist_preparing") : t("colab.hist_offline_empty"));
    bodyHtml = `<div class="ph-svg-wrap"><div class="ph-empty sm mut">${emptyMsg}</div></div>`;
    footHtml = st.tab === "usage"
      ? `<div class="ph-foot ph-foot-usage sm mut"><span class="ph-stat">${busy ? esc(t("colab.hist_loading_short")) : ""}</span><span class="sp"></span>${colabHistUsageCtrl(p, st)}</div>`
      : `<div class="ph-foot sm mut"><span class="ph-stat">${busy ? esc(t("colab.hist_loading_short")) : ""}</span></div>`;
  }
  return `<div class="pool-hist-panel colab-hist-panel" data-ch-pool="${esc(p.pool_id)}">
    <div class="ph-hd">
      <div class="ph-tabs" role="tablist" aria-label="${esc(t("colab.hist_tabs_aria"))}">${tabBtns}</div>
      <span class="sp"></span>
      <div class="ph-rngs" role="group" aria-label="${esc(t("colab.hist_rngs_aria"))}">${rngBtns}</div>
    </div>
    ${errNote}${bodyHtml}${footHtml}
  </div>`;
}


/**
 * 精简网页会话端点尾部短标识（用于卡片标题区分多张网页实例，避免超长字符串撑爆窄屏）。
 * @param {string} ep
 */
function colabShortEndpoint(ep) {
  const clean = String(ep || "").trim();
  if (!clean) return "";
  if (clean.length <= 12) return clean;
  const parts = clean.split(/[-_:]/).filter(Boolean);
  const last = parts.length > 1 ? parts[parts.length - 1] : "";
  return last.length >= 4 && last.length <= 10 ? last : clean.slice(-8);
}

/**
 * 返回参数列表中首个含手工会话数组的数据源（优先新字段 manual_sessions，旧接口回退 adoptable_sessions）。
 * @param {...any} sources
 */
function colabManualSourceOf(...sources) {
  for (const src of sources) {
    if (src && (Array.isArray(src.manual_sessions) || Array.isArray(src.adoptable_sessions))) return src;
  }
  return null;
}


/**
 * 构造手工会话收编防重键。
 * @param {string} pid
 * @param {{source: "cli" | "web", endpoint: string, session_name: string, name: string, host_id: string, instance_id: string}} s
 */
function colabManualKey(pid, s) {
  return s.source === "web"
    ? `${pid}:web:${s.endpoint}`
    : `${pid}:cli:${s.session_name || s.name}:${s.endpoint || s.instance_id || s.host_id}`;
}

/**
 * 渲染池主可见的核对冲突卡型与短码对照标签（非池主视角严格返回空串，且不暴露内部字段名）。
 * @param {string} accel
 * @param {string} shortCode
 * @param {boolean} isOwner
 */
function _colabManualMatchTagHtml(accel, shortCode, isOwner) {
  if (!isOwner) return "";
  const a = typeof accel === "string" ? accel.trim() : "";
  const sc = typeof shortCode === "string" ? shortCode.trim() : "";
  const lbl = [a, sc].filter(Boolean).join(" · ");
  if (!lbl) return "";
  const dataAttr = sc ? ` data-colab-short="${esc(sc)}"` : "";
  const tipAttr = sc ? ` ${tip(t("colab.manual_short_tip"))}` : "";
  return `<span class="badge b-mute tag-sm num colab-short-tag"${dataAttr}${tipAttr}>${esc(lbl)}</span>`;
}

/**
 * 统一解析抢卡任务对应的核对卡型与短码（抽屉任务缺少顶层字段时按 task.id 回查 grab_progress.tasks）。
 * @param {any} task
 * @param {any[]} [gpTasks]
 * @returns {{accel: string, shortCode: string}}
 */
function _colabGrabTaskMatchMeta(task, gpTasks = []) {
  const ownA = typeof task?.manual_accel === "string" ? task.manual_accel.trim() : "";
  const ownS = typeof task?.manual_endpoint_short === "string" ? task.manual_endpoint_short.trim() : "";
  if (ownA || ownS) return {accel: ownA, shortCode: ownS};
  if (task?.id && Array.isArray(gpTasks) && gpTasks.length) {
    const hit = gpTasks.find(x => x && x.id === task.id);
    if (hit) {
      return {
        accel: typeof hit.manual_accel === "string" ? hit.manual_accel.trim() : "",
        shortCode: typeof hit.manual_endpoint_short === "string" ? hit.manual_endpoint_short.trim() : "",
      };
    }
  }
  return {accel: "", shortCode: ""};
}

/**
 * 唯一手工会话展示文案生成器（网页卡绝不把 "?" 当标题展示，且不暴露内部字段名）。
 * @param {{source: "cli" | "web", endpoint?: string, endpoint_short?: string, session_name?: string, name?: string, accel?: string, high_mem?: boolean, adoptable?: boolean, hasIdent?: boolean}} s
 * @param {boolean} [showShort]
 */
function colabManualDisplay(s, showShort = true) {
  const isWeb = s.source === "web";
  const specTxt = [s.accel || "GPU", s.high_mem ? t("colab.rack_hm") : ""].filter(Boolean).join(" · ");
  const shortCode = showShort && typeof s.endpoint_short === "string" ? s.endpoint_short.trim() : "";
  if (isWeb) {
    const shortId = shortCode || colabShortEndpoint(s.endpoint || "");
    const title = shortId ? t("colab.rack_web_title_id", {id: shortId}) : t("colab.rack_web_title");
    const tipTitle = s.endpoint ? t("colab.rack_web_title_id", {id: s.endpoint}) : title;
    const unavail = s.adoptable === false
      ? t(s.hasIdent === false ? "colab.rack_adopt_missing_tip" : "colab.rack_adopt_unavail_tip")
      : "";
    return {
      isWeb: true,
      shortId,
      title,
      tipTitle,
      specTxt,
      badge: t("colab.rack_web_badge"),
      badgeTip: t("colab.rack_web_src_tip"),
      unavail,
    };
  }
  const title = s.name || s.session_name || t("colab.rack_manual_title");
  const unavail = s.adoptable === false
    ? t(s.hasIdent === false ? "colab.rack_adopt_missing_tip" : "colab.rack_adopt_unavail_tip")
    : "";
  return {
    isWeb: false,
    shortId: shortCode,
    title,
    tipTitle: title,
    specTxt,
    badge: t("colab.rack_manual_badge"),
    badgeTip: "",
    unavail,
  };
}

/**
 * 构造手工会话收编按钮的 data-* 属性（网页卡严格只带 data-msrc="web" 与 data-ep，不含 sname/hid/iid）。
 * @param {string} pid
 * @param {{source: "cli" | "web", endpoint: string, session_name: string, name: string, host_id: string, instance_id: string}} s
 */
function colabManualAdoptAttrs(pid, s) {
  if (s.source === "web") {
    return `data-cp-act="adopt" data-cpid="${esc(pid)}" data-msrc="web" data-ep="${esc(s.endpoint)}"`;
  }
  return `data-cp-act="adopt" data-cpid="${esc(pid)}" data-msrc="cli" data-sname="${esc(s.session_name || s.name)}"`
    + (s.endpoint ? ` data-ep="${esc(s.endpoint)}"` : "")
    + (s.host_id ? ` data-hid="${esc(s.host_id)}"` : "")
    + (s.instance_id ? ` data-iid="${esc(s.instance_id)}"` : "");
}

/**
 * 唯一构造 POST /api/colab/pools/<pid>/adopt 请求体函数。
 * 网页手工卡严格只传 {endpoint}；CLI 手工卡保持 {session_name, endpoint?, host_id?, instance_id?}。
 * @param {{source: "cli" | "web", endpoint: string, session_name: string, name: string, host_id: string, instance_id: string}} s
 */
function colabAdoptPayload(s) {
  if (s.source === "web") {
    return {endpoint: s.endpoint};
  }
  return {
    session_name: s.session_name || s.name,
    ...(s.endpoint ? {endpoint: s.endpoint} : {}),
    ...(s.host_id ? {host_id: s.host_id} : {}),
    ...(s.instance_id ? {instance_id: s.instance_id} : {}),
  };
}

/**
 * 构造手工会话停止按钮的 data-* 属性（网页卡严格只带 data-msrc="web" 与 data-ep）。
 * @param {string} pid
 * @param {{source: "cli" | "web", endpoint: string, session_name: string, name: string}} s
 * @param {string} act
 */
function colabManualStopAttrs(pid, s, act) {
  if (s.source === "web") {
    return `data-cp-act="${esc(act)}" data-cpid="${esc(pid)}" data-msrc="web" data-ep="${esc(s.endpoint)}"`;
  }
  return `data-cp-act="${esc(act)}" data-cpid="${esc(pid)}" data-msrc="cli" data-sname="${esc(s.session_name || s.name)}"`
    + (s.endpoint ? ` data-ep="${esc(s.endpoint)}"` : "");
}

/**
 * 唯一构造 POST /api/colab/pools/<pid>/manual/stop 请求体函数。
 * 网页手工卡严格只传 {endpoint}；CLI 手工卡传 {session_name, endpoint?}。
 * @param {{source: "cli" | "web", endpoint: string, session_name: string, name: string}} s
 */
function colabManualStopPayload(s) {
  if (s.source === "web") {
    return {endpoint: s.endpoint};
  }
  return {
    session_name: s.session_name || s.name,
    ...(s.endpoint ? {endpoint: s.endpoint} : {}),
  };
}

/**
 * 判断某条手工实例当前是否处于停止在途态（兼容后端 stop_pending 与本会话请求中/等待新权威快照接管的过渡态）。
 * @param {string} pid
 * @param {{source: "cli" | "web", endpoint: string, session_name: string, name: string, host_id: string, instance_id: string, stop_pending?: boolean}} s
 */
function colabManualIsStopping(pid, s) {
  return s.stop_pending === true || !!COLAB_MANUAL_STOPPING[colabManualKey(pid, s)];
}

/**
 * 生成唯一的手工会话「收编入池」按钮（仅池主可写态渲染；含防重加载态、供给暂停、型号不匹配降级与停止中互斥禁用）。
 * @param {string} pid
 * @param {{source: "cli" | "web", name: string, session_name: string, endpoint: string, adoptable: boolean, hasIdent: boolean, accel: string, high_mem: boolean, status: string, host_id: string, instance_id: string, queue_match?: boolean | null, actions?: any, stop_pending?: boolean}} s
 * @param {{blocked?: boolean, title?: string}} sm
 * @param {boolean} [canAct]
 */
function colabManualAdoptBtnHtml(pid, s, sm, canAct = false) {
  if (!canAct || !s.actions?.adopt || s.actions.adopt.visible === false) return "";
  const busy = !!COLAB_ADOPTING[colabManualKey(pid, s)];
  const stopping = colabManualIsStopping(pid, s);
  const mismatch = s.queue_match === false;
  const disReason = busy ? "" : stopping ? t("colab.manual_stopping_tip")
    : colabAllowed(s, "adopt") ? "" : s.actions.adopt.reason || t("colab.actions_missing");
  const disAttr = busy ? " disabled" : (disReason ? ` disabled ${tip(disReason)}` : "");
  const btnCls = mismatch ? "btn mini-btn" : "btn mini-btn pri";
  const mismatchTitle = !busy && !disReason && mismatch ? ` title="${esc(t("colab.manual_adopt_mismatch_tip"))}"` : "";
  const btnLbl = busy ? t("colab.rack_adopting_btn") : t("colab.rack_adopt_btn");
  return `<button type="button" class="${btnCls}" ${colabManualAdoptAttrs(pid, s)}${disAttr}${mismatchTitle}>${esc(btnLbl)}</button>`;
}

/**
 * 生成顶部手工实例「停止」按钮与就地内联二次确认组（按服务端动作和本次请求进度渲染）。
 * @param {string} pid
 * @param {{source: "cli" | "web", name: string, session_name: string, endpoint: string, adoptable: boolean, hasIdent: boolean, accel: string, high_mem: boolean, status: string, host_id: string, instance_id: string, queue_match?: boolean | null, actions?: any, stoppable?: boolean, stop_pending?: boolean}} s
 * @param {boolean} [canAct]
 */
function colabManualStopBtnHtml(pid, s, canAct = false) {
  if (!LIVE) return "";
  const key = colabManualKey(pid, s);
  const stopping = colabManualIsStopping(pid, s);
  if (stopping) {
    return canAct
      ? `<button type="button" class="btn mini-btn" disabled>${esc(t("colab.manual_stopping_btn"))}</button>`
      : `<span class="badge b-mute tag-sm">${esc(t("colab.manual_stopping_btn"))}</span>`;
  }
  if (!canAct || !colabAllowed(s, "stop") || !s.actions?.stop.confirm) return "";
  const adopting = !!COLAB_ADOPTING[key];
  if (COLAB_MANUAL_STOP_ASK === key && !adopting) {
    return `<span class="colab-manual-stop-confirm" data-colab-manual-stop-confirm="1"><span class="sm colab-manual-stop-q">${esc(t("colab.manual_stop_confirm_q"))}</span><button type="button" class="btn mini-btn pri dz" ${colabManualStopAttrs(pid, s, "manual-stop-go")}>${esc(t("colab.manual_stop_confirm_go"))}</button><button type="button" class="btn mini-btn" data-cp-act="manual-stop-cancel" data-cpid="${esc(pid)}">${esc(t("common.cancel"))}</button></span>`;
  }
  const mismatch = s.queue_match === false;
  const cls = mismatch ? "btn mini-btn danger" : "btn mini-btn";
  const lbl = mismatch ? t("colab.manual_stop_mismatch_btn") : t("colab.manual_stop_btn");
  return `<button type="button" class="${cls}" ${colabManualStopAttrs(pid, s, "manual-stop-ask")}${adopting ? " disabled" : ""}>${esc(lbl)}</button>`;
}

/**
 * 清理当前池中已消失或已不再可停的手工停止内存态。
 * @param {string} pid
 * @param {ReturnType<typeof colabManualSessions>} list
 * @param {boolean} hasSnapshot
 */
function _colabPruneManualStopState(pid, list, hasSnapshot) {
  const byKey = new Map(list.map(s => [colabManualKey(pid, s), s]));
  const pfx = `${pid}:`;
  for (const k of Object.keys(COLAB_MANUAL_STOPPING)) {
    if (!k.startsWith(pfx)) continue;
    const st = COLAB_MANUAL_STOPPING[k];
    if (st === "sending") continue;
    const cur = byKey.get(k);
    const snapUpdated = typeof st === "object" && st !== null && overviewApplied > st.afterSeq && D !== st.refD;
    if (!cur || cur.stop_pending === true || snapUpdated) {
      delete COLAB_MANUAL_STOPPING[k];
    }
  }
  if (COLAB_MANUAL_STOP_ASK && COLAB_MANUAL_STOP_ASK.startsWith(pfx)) {
    const cur = byKey.get(COLAB_MANUAL_STOP_ASK);
    if (!cur || !hasSnapshot || !colabAllowed(cur, "stop") || colabManualIsStopping(pid, cur) || COLAB_ADOPTING[COLAB_MANUAL_STOP_ASK]) {
      COLAB_MANUAL_STOP_ASK = null;
    }
  }
}

/**
 * 渲染池主卡顶部直达行动条内的紧凑手工会话列表（为空时返回空串，避免空态噪音）。
 * @param {any} src
 * @param {string} pid
 * @param {{blocked?: boolean, title?: string}} sm
 * @param {boolean} [hasSnapshot]
 * @param {boolean} [isOwner]
 */
function colabManualRowsHtml(src, pid, sm, hasSnapshot = false, isOwner = !!src?.is_owner) {
  const list = colabManualSessions(src);
  _colabPruneManualStopState(pid, list, hasSnapshot);
  if (!list.length) return "";
  const showShort = isOwner;
  const rows = list.map(s => {
    const key = colabManualKey(pid, s);
    const disp = colabManualDisplay(s, showShort);
    const adopt = s.actions?.adopt;
    const descTxt = adopt?.reason_code === "owner_only" ? t("colab.rack_adopt_owner_only") : adopt?.reason || disp.unavail || "";
    const asking = hasSnapshot && colabAllowed(s, "stop") && !colabManualIsStopping(pid, s) && !COLAB_ADOPTING[key] && COLAB_MANUAL_STOP_ASK === key;
    const stopBtn = colabManualStopBtnHtml(pid, s, hasSnapshot);
    const adoptBtn = asking ? "" : colabManualAdoptBtnHtml(pid, s, sm, hasSnapshot);
    const actsHtml = adoptBtn + stopBtn;
    const badgeAttr = disp.badgeTip ? ` ${tip(disp.badgeTip)}` : "";
    const sc = showShort ? s.endpoint_short : "";
    const titleHasShort = disp.isWeb && !!sc && disp.shortId === sc;
    const nmShortAttr = titleHasShort ? ` data-colab-short="${esc(sc)}"` : "";
    const shortTagHtml = sc && !titleHasShort ? _colabManualMatchTagHtml("", sc, true) : "";
    const mismatchHtml = s.queue_match === false
      ? `<span class="badge b-warn tag-sm colab-manual-mismatch" data-colab-manual-mismatch="1">${esc(t("colab.manual_mismatch_badge", {targets: s.queue_targets_text || t("colab.gp_web_guide_target_fb")}))}</span>`
      : "";
    return `<div class="colab-manual-row" data-colab-manual-src="${esc(s.source)}">
      <div class="colab-manual-info">
        <div class="colab-manual-hd"><span class="badge b-mute tag-sm"${badgeAttr}>${esc(disp.badge)}</span><b class="colab-manual-nm"${nmShortAttr} title="${esc(disp.tipTitle)}">${esc(disp.title)}</b><span class="prc-sp num">${esc(disp.specTxt)}</span>${shortTagHtml}${mismatchHtml}</div>
        ${descTxt ? `<div class="sm mut colab-manual-desc">${esc(descTxt)}</div>` : ""}
      </div>
      ${actsHtml ? `<div class="colab-manual-act">${actsHtml}</div>` : ""}
    </div>`;
  }).join("");
  return `<div class="colab-manual-list" data-colab-manual-list="1">${rows}</div>`;
}

/**
 * 池主卡顶部「待收编手工实例」直达行动条（全站唯一展示入口；仅存在未收编网页/CLI 会话时渲染，平时 0 高度）。
 * @param {any} p
 * @param {number} [now]
 */
function colabManualAdoptBanner(p, now = (D?.generated || Date.now() / 1000)) {
  if (colabIsObserver(p)) return "";
  const list = colabManualSessions(p);
  const hasSnapshot = LIVE && !!p?.actions;
  if (!list.length) {
    _colabPruneManualStopState(p.pool_id, list, hasSnapshot);
    return "";
  }
  const sm = colabSupplyMeta(p, now);
  const adoptableN = list.filter(s => s.adoptable).length;
  const rowsHtml = colabManualRowsHtml(p, p.pool_id, sm, hasSnapshot, !!p.is_owner);
  const subCnt = adoptableN < list.length
    ? `<span class="sm mut num">${esc(t("colab.rack_sum_adopt", {n: adoptableN}))}</span>`
    : "";
  return `<div class="colab-manual-banner" data-colab-manual-banner="${esc(p.pool_id)}">
    <div class="colab-manual-banner-hd">
      <b>${esc(t("colab.manual_adopt_bar_title", {n: list.length}))}</b>
      ${subCnt}
    </div>
    ${rowsHtml}
  </div>`;
}

/**
 * 提取主机实时物理资源水位（显存 MiB、内存 GiB、CPU 核数）。
 * 优先读取 host.status.info；host 缺失或尚无有效硬件数据时，回退读取 fallback.metrics（warm_cards / manual_online 脱敏水位）。
 * 严格区分真实零值 0 与 null/undefined，不把 0 误判为空也不把 null 伪造为 0。
 * @param {any} h
 * @param {any} [fallback]
 * @returns {{mUsed: number | null, mTot: number | null, cUsed: number | null, cTot: number | null, gpus: Array<{used: number | null, total: number | null, util: number | null, name?: string}>}}
 */
function colabHostMetrics(h, fallback = null) {
  /** @param {any} v @returns {number | null} */
  const num = v => (typeof v === "number" && Number.isFinite(v) && v >= 0 ? v : null);
  /** @param {any} v @returns {number | null} */
  const pos = v => { const n = num(v); return n !== null && n > 0 ? n : null; };
  /** @param {any} raw @param {boolean} keepName */
  const normGpus = (raw, keepName) => (Array.isArray(raw) ? raw : [])
    .filter(g => g && typeof g === "object")
    .map(g => {
      const uRaw = num(g.util);
      const util = uRaw !== null && uRaw <= 100 ? uRaw : null;
      /** @type {{used: number | null, total: number | null, util: number | null, name?: string}} */
      const row = {used: num(g.used), total: pos(g.total) ?? num(g.total), util};
      if (keepName && typeof g.name === "string" && g.name) row.name = g.name;
      return row;
    })
    .filter(g => (g.total !== null && g.total > 0) || g.used !== null || g.util !== null);
  /** @param {number | null} mUsed @param {number | null} mTot @param {number | null} cUsed @param {number | null} cTot @param {Array<{used: number | null, total: number | null, util: number | null, name?: string}>} gpus */
  const pack = (mUsed, mTot, cUsed, cTot, gpus) => (
    gpus.length > 0 || cUsed !== null || cTot !== null || mUsed !== null || mTot !== null
      ? {mUsed, mTot, cUsed, cTot, gpus}
      : null
  );

  const info = h?.status?.info || null;
  if (info && typeof info === "object") {
    const mem = info.mem && typeof info.mem === "object" ? info.mem : null;
    const cpuObj = info.cpu && typeof info.cpu === "object" ? info.cpu : null;
    const res = pack(
      num(mem?.used),
      pos(mem?.limit) ?? pos(mem?.total),
      num(info.cpu_used) ?? num(cpuObj?.used),
      pos(info.cpu_quota) ?? pos(info.nproc) ?? pos(cpuObj?.total),
      normGpus(info.gpus, true),
    );
    if (res) return res;
  }

  const fb = fallback?.metrics || null;
  if (fb && typeof fb === "object") {
    const res = pack(
      num(fb.mem_used),
      pos(fb.mem_total),
      num(fb.cpu_used),
      pos(fb.cpu_total),
      normGpus(fb.gpus, false),
    );
    if (res) return res;
  }
  return {mUsed: null, mTot: null, cUsed: null, cTot: null, gpus: []};
}

/**
 * 提取非池主成员最快预计开跑提示（复用 colabQueueView 分页缓存，避免前 50 项外误判无排队）。
 * @param {any} p
 * @param {number} [now]
 * @returns {{text: string, tip: string} | null}
 */
function colabMyQueueEtaInfo(p, now = (D?.generated || Date.now() / 1000)) {
  if (!p || p.is_owner || !ME?.name) return null;
  const meLow = String(ME.name).toLowerCase();
  const stats = Array.isArray(p.member_stats) ? p.member_stats : [];
  const meStat = stats.find(m => String(m?.user || "").toLowerCase() === meLow) || null;
  const qv = colabQueueView(p);
  const myWaitRows = qv.items.filter(w =>
    w && (w.is_mine || (w.user && String(w.user).toLowerCase() === meLow))
  );
  const qN = meStat ? Number(meStat.queued || 0) : myWaitRows.length;
  if (!myWaitRows.length && qN <= 0) return null;
  if (myWaitRows.length) {
    const estStarts = myWaitRows.map(w => w.est_start_ts).filter(v => typeof v === "number" && Number.isFinite(v));
    if (estStarts.length) {
      const soonest = Math.min(...estStarts);
      const sameDay = new Date(soonest * 1000).toDateString() === new Date(now * 1000).toDateString();
      return {text: soonest <= now + 60 ? t("colab.mem_me_eta_soon") : (sameDay ? tsHM(soonest) : ts(soonest)), tip: ""};
    }
    if (myWaitRows.every(w => w.idle_model_mismatch)) return {text: t("colab.wait_match_short"), tip: t("colab.wait_match_tip")};
    if (myWaitRows.some(w => w.eta_state === "waiting_grab")) {
      return {text: t("colab.mem_me_eta_grab"), tip: ""};
    }
    return {text: "—", tip: ""};
  }
  if (qv.hasMore) {
    return qv.items.length > 0
      ? {text: t("colab.mem_me_eta_beyond", {n: qv.items.length}), tip: t("colab.mem_me_eta_beyond_tip")}
      : {text: t("colab.mem_me_eta_unknown"), tip: ""};
  }
  return {text: t("colab.mem_me_eta_unknown"), tip: ""};
}

/**
 * 54:46 左栏上方 .pm-sec（单人池精简 3 格态势；多人池复用 core.js 唯一 poolMemberRankingsHtml，严格按近 7 天 CU 同口径展示）。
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
      <div class="pm-hd"><span class="sub" style="margin:0">${esc(t("colab.mem_solo_title"))}</span><span class="sp"></span><span class="badge ${provCls}">${esc(sm.label)}</span></div>
      <div class="colab-solo-grid sm">
        <div class="colab-solo-cell"><span class="mut">${esc(t("colab.mem_solo_cards"))}</span><b class="num">${esc(t("colab.mem_solo_cards_val", {used: liveEntries.length, cap: effCap}))}</b></div>
        <div class="colab-solo-cell"><span class="mut">${esc(t("colab.mem_solo_run_q"))}</span><b class="num">${runN} / ${qN}</b></div>
        <div class="colab-solo-cell"><span class="mut">${esc(t("colab.mem_solo_cu"))}</span><b class="num" ${tip(`${fmtCuFull(cuTot)} CU`)}>${fmtCu(cuTot)}</b></div>
      </div>
    </div>`;
  }
  const meLow = String(ME?.name || "").toLowerCase();
  const memberView = !p.is_owner;
  const totCu = stats.reduce((a, x) => a + (Number(x.cu_total) || 0), 0);
  const cu7dOf = m => (typeof m.cu_7d === "number" && Number.isFinite(m.cu_7d) ? m.cu_7d : colabMemberLookup(p.member_cu_7d, m.user, 0));
  const wOf = m => (typeof m.weight === "number" && Number.isFinite(m.weight) && m.weight > 0 ? m.weight : colabMemberLookup(p.member_weights, m.user, 1));
  const totCu7d = stats.reduce((a, x) => a + cu7dOf(x), 0);
  const hasFair = stats.some(m => typeof m.due_share === "number" && Number.isFinite(m.due_share));
  const poolCuLim = typeof p.member_cu_limit === "number" && Number.isFinite(p.member_cu_limit) && p.member_cu_limit > 0 ? p.member_cu_limit : null;
  const isRowActive = m => {
    const cu = Number(m.cu_total) || 0;
    const cu7d = cu7dOf(m);
    const mw = wOf(m);
    const isSelf = !!meLow && String(m.user || "").toLowerCase() === meLow;
    return Number(m.running || 0) > 0 || Number(m.queued || 0) > 0 || cu7d > 0 || cu > 0 || Math.abs(mw - 1) >= 1e-6 || (memberView && isSelf);
  };
  const anyActive = stats.some(isRowActive);
  const activeStats = stats.filter(m => isRowActive(m) || (memberView && !!meLow && String(m.user || "").toLowerCase() === meLow && anyActive));
  const idleStats = stats.filter(m => !activeStats.includes(m));
  const rows = activeStats.map((m, idx) => {
    const cu = Number(m.cu_total) || 0;
    const cu7d = cu7dOf(m);
    const mw = wOf(m);
    const hasCustomW = Math.abs(mw - 1) >= 1e-6;
    const isSelf = !!meLow && String(m.user || "").toLowerCase() === meLow;
    const col = poolMemColor(m.user, idx);
    const roleTag = m.role === "owner" ? `<span class="badge b-mute tag-sm">${esc(t("colab.role_owner"))}</span>` : "";
    const meTag = isSelf ? `<span class="badge b-ok pm-me">${esc(t("member.sh_you"))}</span>` : "";
    const rk = typeof m.fair_rank === "number" && Number.isFinite(m.fair_rank) ? m.fair_rank : null;
    const rkTag = rk != null
      ? `<span class="badge ${rk === 1 ? "b-ok" : "b-mute"} num fair-rk pm-rk" ${tip(t("colab.mem_rk_tip", {rk, cu: fmtCu(cu7d), w: colabWeightText(mw)}))}>#${rk}</span>`
      : "";
    const wTag = hasCustomW
      ? `<span class="badge b-ok pm-w num" ${tip(t("colab.mem_w_tip", {w: colabWeightText(mw), cu: fmtCu(cu7d)}))}>×${colabWeightText(mw)}</span>`
      : "";
    const dueShare = typeof m.due_share === "number" && Number.isFinite(m.due_share) ? m.due_share : null;
    const actShare = typeof m.actual_share === "number" && Number.isFinite(m.actual_share) ? m.actual_share : null;
    const duePct = dueShare != null ? Math.max(0, Math.min(100, 100 * dueShare)) : 0;
    const actPct = totCu7d > 0
      ? (actShare != null ? Math.max(0, Math.min(100, 100 * actShare)) : Math.max(0, Math.min(100, 100 * cu7d / totCu7d)))
      : 0;
    // 严格以后端 fair_state === "over"（已含近 7 天总用量 < 1.0 CU 门槛）为超用唯一判定，绝不误画斜纹或误标超用
    const isOver = m.fair_state === "over";
    /** @type {Array<{w: number, bg: string, cls?: string}>} */
    const barSegs = [];
    if (totCu7d > 0 && actPct > 0) {
      if (isOver && dueShare != null && actPct > duePct) {
        if (duePct > 0) barSegs.push({w: duePct, bg: col});
        barSegs.push({w: actPct - duePct, bg: col, cls: "pm-over"});
      } else {
        barSegs.push({w: Math.max(actPct, 1.5), bg: col});
      }
    }
    const shareInt = Math.round(actPct);
    const dueInt = Math.round(duePct);
    const devBadge = isOver
      ? `<span class="badge b-warn pm-dev" ${tip(t("colab.mem_fair_over_tip", {act: shareInt, due: dueInt}))}>${esc(t("admin.pool_dev_over"))}</span>`
      : "";
    const memLim = typeof m.member_cu_limit === "number" && Number.isFinite(m.member_cu_limit) && m.member_cu_limit > 0 ? m.member_cu_limit : poolCuLim;
    const limTone = memLim ? (cu7d >= memLim ? " is-bad" : cu7d >= memLim * 0.8 ? " is-warn" : "") : "";
    const limHtml = memLim && cu7d > 0
      ? `<span class="colab-mem-lim sm num${limTone}" ${tip(t("colab.mem_cu_lim_tip", {used: fmtCu(cu7d), lim: fmtCu(memLim)}))}>${esc(t("colab.mem_cu_lim", {used: fmtCu(cu7d), lim: fmtCu(memLim)}))}</span>`
      : "";
    const pctTxt = totCu7d > 0 ? ` (${shareInt}%)` : "";
    const actTxt = [m.running ? t("colab.mem_act_run", {n: m.running}) : "", m.queued ? t("colab.mem_act_q", {n: m.queued}) : ""].filter(Boolean).join(" · ") || t("colab.mem_act_idle");
    const rowTip = hasFair && dueShare != null
      ? t("colab.mem_row_tip_fair", {user: m.user, cu: fmtCuFull(cu), cu7d: fmtCu(cu7d), due: dueInt, act: shareInt, w: colabWeightText(mw)})
      : t("colab.mem_row_tip", {user: m.user, cu: fmtCuFull(cu), cu7d: fmtCu(cu7d), w: colabWeightText(mw)});
    const statMainHtml = `<span class="nw"><b class="num">${fmtCu(cu7d)} CU</b>${pctTxt ? `<span class="mut num">${pctTxt}</span>` : ""}</span>`;
    const statSubHtml = `<span class="mut nw">${esc(actTxt)}</span>${limHtml}`;
    return {
      name: m.user,
      user: m.user,
      bg: col,
      isSelf,
      rowTip,
      rankHtml: rkTag,
      badgesHtml: meTag + roleTag + wTag,
      barSegs,
      duePct: hasFair && dueShare != null ? duePct : 0,
      statMainHtml,
      statSubHtml,
      badgeHtml: devBadge,
    };
  });
  let idleCfg = null;
  if (idleStats.length) {
    const fKey = `colab-idle:${p.pool_id}`;
    idleCfg = {
      foldKey: fKey,
      foldOpen: POOL_FOLDS.has(fKey),
      summary: activeStats.length ? t("colab.mem_idle_sum", {n: idleStats.length}) : t("colab.mem_idle_all", {n: idleStats.length}),
      chips: idleStats.map((m, i) => {
        const col = poolMemColor(m.user, activeStats.length + i);
        const rk = typeof m.fair_rank === "number" && Number.isFinite(m.fair_rank) ? m.fair_rank : null;
        const rkChip = rk != null ? ` <span class="badge ${rk === 1 ? "b-ok" : "b-mute"} num fair-rk">#${rk}</span>` : "";
        return {
          name: m.user,
          bg: col,
          tipText: t("colab.mem_row_tip", {user: m.user, cu: fmtCuFull(0), cu7d: fmtCu(cu7dOf(m)), w: colabWeightText(wOf(m))}),
          extraHtml: rkChip,
        };
      }),
    };
  }
  return poolMemberRankingsHtml({
    title: t("colab.mem_shared_title", {n: stats.length}),
    subtitle: t("colab.mem_shared_leg"),
    rightHtml: esc(t("colab.mem_shared_tot_7d", {cu: fmtCu(totCu7d)})),
    rightTip: t("colab.mem_shared_tot_tip", {cu7d: fmtCuFull(totCu7d), cu: fmtCuFull(totCu)}),
    emptyHtml: esc(t("colab.mem_act_idle")),
    rows,
    highlightSelf: false,
    idle: idleCfg,
  });
}

/**
 * 54:46 左栏下方紧凑实时资源水位（对齐算力池模板：显存 / CPU / 内存等宽进度条 + 卡底独立 CU 摘要行，不画无意义假进度条）。
 * @param {any} p
 * @param {Array<{host: any, wc: any, id: string}>} liveEntries
 * @param {number} now
 */
function colabCompactResBars(p, liveEntries, now) {
  let vUsed = 0, vTot = 0, mUsed = 0, mTot = 0, cUsed = 0, cTot = 0;
  let hasVramUsed = false, hasMemUsed = false, hasCpuUsed = false, hasGpuInst = false;
  /** @type {number[]} */
  const uVals = [];
  for (const item of liveEntries) {
    const hm = colabHostMetrics(item.host, item.wc || item.host);
    const accel = item.wc?.accel || item.host?.accel;
    if (hm.gpus.length > 0 || (accel && String(accel).toUpperCase() !== "CPU")) hasGpuInst = true;
    for (const g of hm.gpus) {
      if (g.total !== null && g.total > 0) vTot += g.total;
      if (g.used !== null) {
        hasVramUsed = true;
        vUsed += g.used;
      }
      if (typeof g.util === "number" && Number.isFinite(g.util)) uVals.push(Math.max(0, Math.min(100, g.util)));
    }
    if (hm.cTot !== null && hm.cTot > 0) {
      cTot += hm.cTot;
      if (hm.cUsed !== null) {
        hasCpuUsed = true;
        cUsed += hm.cUsed;
      }
    }
    if (hm.mTot !== null && hm.mTot > 0) {
      mTot += hm.mTot;
      if (hm.mUsed !== null) {
        hasMemUsed = true;
        mUsed += hm.mUsed;
      }
    }
  }
  const hasInst = liveEntries.length > 0;
  const tone = v => v == null ? "" : v >= 95 ? " bad" : v >= 85 ? " warn" : "";
  const vPct = vTot > 0 && hasVramUsed ? Math.min(100, Math.round(100 * vUsed / vTot)) : null;
  const cPct = cTot > 0 && hasCpuUsed ? Math.min(100, Math.round(100 * cUsed / cTot)) : null;
  const mPct = mTot > 0 && hasMemUsed ? Math.min(100, Math.round(100 * mUsed / mTot)) : null;
  const uAvg = uVals.length ? Math.round(uVals.reduce((a, b) => a + b, 0) / uVals.length) : null;
  const utilChip = uAvg != null ? `<span class="pres-chip${tone(uAvg)}">${t("colab.res_util_chip", {pct: `<b class="num">${uAvg}%</b>`})}</span>` : "";
  const {bal, minBal, hit: cuFloorHit} = colabBalanceFloorState(p);
  const stale = colabSyncStale(
    {updated: p.updated, sync_stale: p.sync_stale, rate: p.rate, active: p.active},
    {managed: !p._legacy_fallback, isOwner: !!p.is_owner, providerOnline: !!p.provider_online},
  );
  const rate = !stale && typeof p.rate === "number" && Number.isFinite(p.rate) && p.rate > 0 ? p.rate : null;
  const nextLot = p.next_lot || (Array.isArray(p.lots) ? p.lots[0] : null) || null;
  const exp = colabExpireFor({expire_at: p.expire_at, effective_expire_at: p.effective_expire_at, lots: p.lots, next_lot: p.next_lot, pre_open: p.pre_open}, now);
  const cuLow = bal != null && (bal < 10 || cuFloorHit || (rate && bal / rate < 24));
  const cuExpTxt = nextLot?.exp_date ? t(nextLot.expiry_mode === "monthly" ? "colab.res_reset_date" : "colab.res_exp_date", {date: nextLot.exp_date}) : (exp ? exp.text : "");
  const cuShort = bal != null
    ? `${fmtCu(bal)} CU${rate ? ` · ${fmtCu(rate)}/h` : ""}${stale ? t("colab.res_stale") : (cuExpTxt ? ` · ${cuExpTxt}` : "")}${cuFloorHit ? ` · ${t("colab.res_cu_floor_short")}` : ""}`
    : t("colab.res_unsynced");
  const unsyncedCuTip = !p.is_owner
    ? t("colab.res_unsynced_tip_mem")
    : p._legacy_fallback
      ? t("colab.res_unsynced_tip_legacy")
      : (p.provider_online ? t("colab.res_unsynced_tip_on") : t("colab.res_unsynced_tip_off"));
  const unsyncedCuHtml = !p.is_owner
    ? esc(t("colab.res_unsynced_html_mem"))
    : p._legacy_fallback
      ? t("colab.res_unsynced_html_legacy", {cmd: "<code>labmon colab sync</code>"})
      : esc(p.provider_online ? t("colab.res_unsynced_html_on") : t("colab.res_unsynced_html_off"));
  const cuTipParts = [
    bal != null ? t("colab.res_cu_tip_bal", {cu: fmtCu(bal)}) : unsyncedCuTip,
    rate ? t("colab.res_cu_tip_rate", {rate: fmtCu(rate)}) : "",
    cuFloorHit && minBal != null ? t("colab.res_cu_tip_floor", {cu: fmtCu(minBal)}) : "",
    stale ? stale.tip : "",
    exp ? exp.text : "",
  ].filter(Boolean);
  /** @type {Array<{label: string, barHtml?: string, valCls?: string, valHtml?: string, msgHtml?: string}>} */
  const rows = [];
  if (hasInst && vTot > 0) {
    rows.push(hasVramUsed
      ? {label: t("colab.res_lbl_vram"), barHtml: segBar([{w: vPct ?? 0, bg: "#7C4DFF"}], {cls: "bar pres-bar"}), valCls: `num${tone(vPct)}`, valHtml: `${mb2g(vUsed)}/${mb2g(vTot)}G<b>${vPct}%</b>`}
      : {label: t("colab.res_lbl_vram"), barHtml: `<div class="bar pres-bar empty-bar"></div>`, valCls: "sm mut num", valHtml: `—/${mb2g(vTot)}G`});
  } else {
    rows.push({label: t("colab.res_lbl_vram"), msgHtml: `<span class="sm mut">${esc(!hasInst ? t("colab.res_vram_none") : (hasGpuInst ? t("colab.res_vram_wait") : t("colab.res_vram_cpu")))}</span>`});
  }
  if (hasInst && cTot > 0) {
    rows.push(hasCpuUsed
      ? {label: "CPU", barHtml: segBar([{w: cPct ?? 0, bg: "var(--ok)"}], {cls: "bar pres-bar"}), valCls: `num${tone(cPct)}`, valHtml: `${g1(cUsed)}/${g1(cTot)}${esc(t("colab.res_cpu_unit"))}<b>${cPct}%</b>`}
      : {label: "CPU", barHtml: `<div class="bar pres-bar empty-bar"></div>`, valCls: "sm mut num", valHtml: esc(t("colab.res_cpu_total", {n: g1(cTot)}))});
  } else {
    rows.push({label: "CPU", msgHtml: `<span class="sm mut">${esc(hasInst ? t("colab.res_cpu_wait") : t("colab.res_cpu_none"))}</span>`});
  }
  if (hasInst && mTot > 0) {
    rows.push(hasMemUsed
      ? {label: t("colab.res_lbl_mem"), barHtml: segBar([{w: mPct ?? 0, bg: "var(--warn)"}], {cls: "bar pres-bar"}), valCls: `num${tone(mPct)}`, valHtml: `${g1(mUsed)}/${g1(mTot)}G<b>${mPct}%</b>`}
      : {label: t("colab.res_lbl_mem"), barHtml: `<div class="bar pres-bar empty-bar"></div>`, valCls: "sm mut num", valHtml: `—/${g1(mTot)}G`});
  } else {
    rows.push({label: t("colab.res_lbl_mem"), msgHtml: `<span class="sm mut">${esc(hasInst ? t("colab.res_mem_wait") : t("colab.res_mem_none"))}</span>`});
  }
  const pid = p.pool_id;
  const cuHref = DH.colabCu(pid);
  const cuLink = `<a class="colab-res-lnk sm nw" href="${esc(cuHref)}" data-drw="${esc(cuHref)}">${esc(t("colab.res_detail_link"))}</a>`;
  const cuStrip = `<div class="colab-cu-strip${cuLow ? " is-low" : ""}"><span class="pres-lbl">CU</span><span class="colab-cu-val sm num${cuLow ? " bad" : bal == null ? " mut" : ""}"${cuTipParts.length ? " " + tip(cuTipParts.join("\n")) : ""}>${bal != null ? esc(cuShort) : unsyncedCuHtml}${helpTip("colab_cu")}</span><span class="colab-res-acts">${cuLink}</span></div>`;
  const driveStrip = colabDriveResRow(p);
  const syncing = !!COLAB_SYNCING[pid];
  const needSyncBtn = !!(p.actions?.sync?.visible && (stale || bal == null || syncing));
  const canSync = colabAllowed(p, "sync") && !syncing;
  const syncBtn = needSyncBtn
    ? `<button type="button" class="btn mini-btn colab-sync-btn" data-cp-act="sync-provider" data-cpid="${esc(pid)}"${canSync ? "" : " disabled"} ${tip(p.actions?.sync?.reason || t("colab.res_sync_tip"))}>${esc(syncing ? t("colab.res_syncing") : t("colab.res_sync_now"))}</button>`
    : "";
  const rightHtml = `${utilChip}${p.updated ? `<span class="sm mut">${esc(t("colab.res_synced_at", {ts: tsNear(p.updated)}))}</span>` : ""}${syncBtn}`;
  return resWaterBox({rightHtml, rows, footerHtml: cuStrip + driveStrip});
}

/** 同卡各任务的日志与停单都按尝试编号定位，整机释卡只给单任务。
 * @param {any} p
 * @param {string} hid
 * @param {any} task
 */
function colabRackActions(p, hid, task) {
  const {qProj, qJobs, qJob, qAid, isManaged, curJ, h} = task;
  const hasTaskId = !!(qProj && qJobs && qJob);
  const canPoolKill = !!p.actions && colabAllowed(task, "stop") && task.actions.stop.confirm;
  const ltBtn = hasTaskId && canReadPoolJobLog({project: qProj})
    ? logTailBtn({project: qProj, host: isManaged ? p.pool_id : logTailHostForJob(curJ, h), root: curJ?.root || "", jobs: qJobs, job: qJob, attempt_id: qAid, artifact_dir: curJ?.artifact_dir || ""}, {withLabel: true})
    : "";

  const taskBtn = (act, label, impact, cls) => colabConfirmBtn(
    colabJobKey(act, p.pool_id, qProj, qJobs, qJob, qAid),
    `data-cp-act="${act}" data-cpid="${esc(p.pool_id)}" data-hid="${esc(hid)}" data-managed="1" data-proj="${esc(qProj)}" data-jobs="${esc(qJobs)}" data-job="${esc(qJob)}" data-aid="${esc(qAid)}"`,
    label, `${qProj} / ${qJob} · ${impact}`, cls);
  const stopKeepBtn = canPoolKill
    ? taskBtn("kill-keep", t("colab.rack_stop_keep"), t("colab.rack_stop_keep_impact"), "btn mini-btn") : "";
  let relBtn = "";
  if (p.actions && colabAllowed(task, "stop_release") && task.actions.stop_release.confirm) {
    relBtn = taskBtn("release", t("colab.rack_release"), t("colab.rack_release_impact"), "btn mini-btn dz");
  }
  return {ltBtn, stopKeepBtn, relBtn, canPoolKill};
}

/** @param {any} wc */
function colabReservedParts(wc) {
  const numPos = v => (typeof v === "number" && Number.isFinite(v) && v > 0 ? v : null);
  const slots = Array.isArray(wc?.slots) ? wc.slots : [];
  const sumField = key => {
    let s = 0, any = false;
    for (const sl of slots) {
      const v = numPos(sl?.[key]);
      if (v != null) { s += v; any = true; }
    }
    return any ? s : null;
  };
  const vram = numPos(wc?.reserved_vram_gb) ?? sumField("vram_gb");
  const ram = numPos(wc?.reserved_ram_gb) ?? sumField("ram_gb");
  const cpus = numPos(wc?.reserved_cpus) ?? sumField("cpus");
  const parts = [];
  if (vram != null) parts.push(t("colab.rack_rsv_vram_gb", {gb: g1(vram)}));
  if (ram != null) parts.push(t("colab.rack_slot_ram_rsv", {n: g1(ram)}));
  if (cpus != null) parts.push(t("colab.rack_slot_cpu_rsv", {n: g1(cpus)}));
  return parts;
}

/** @param {any} p @param {string} hid @param {ColabSlot[]} slots @param {number} [now] */
function colabRackSlots(p, hid, slots, now = (D?.generated || Date.now() / 1000)) {
  return `<div class="colab-slots">${slots.map(s => {
    const visible = s.project && s.job_name && s.attempt_id;
    const title = visible ? `${s.project}/${s.job_name}` : t("colab.rack_slot_other");
    const mem = s.used_vram_gb != null ? t("colab.rack_slot_vram_used", {gb: g1(s.used_vram_gb)}) : t("colab.rack_slot_vram_rsv", {gb: g1(s.vram_gb)});
    const state = s.state === "start_pending" ? t("colab.rack_slot_starting") : s.state === "running" ? t("colab.rack_slot_running") : t("colab.rack_slot_finishing");
    const prog = visible && s.progress ? ` · ${s.progress[0]}/${s.progress[1]}` : "";
    const metaParts = [state + prog, mem];
    if (s.owner) metaParts.push(t("colab.rack_slot_owner", {owner: s.owner}));
    if (typeof s.cpus === "number" && Number.isFinite(s.cpus) && s.cpus > 0) metaParts.push(t("colab.rack_slot_cpu_rsv", {n: g1(s.cpus)}));
    if (typeof s.ram_gb === "number" && Number.isFinite(s.ram_gb) && s.ram_gb > 0) metaParts.push(t("colab.rack_slot_ram_rsv", {n: g1(s.ram_gb)}));
    if (typeof s.started_at === "number" && Number.isFinite(s.started_at) && s.started_at > 0 && now > s.started_at) {
      metaParts.push(t("colab.rack_slot_ran", {dur: dur(now - s.started_at)}));
    }
    const actions = visible ? colabRackActions(p, hid, {
      isManaged: true, actions: s.actions,
      qProj: s.project, qJobs: s.jobs_name, qJob: s.job_name, qAid: s.attempt_id,
    }) : null;
    const actBtns = actions ? `${actions.ltBtn}${actions.stopKeepBtn}` : "";
    return `<div class="colab-slot"><div class="colab-slot-info">
        <b title="${esc(title)}">${esc(title)}</b>
        <span class="sm mut num">${esc(metaParts.join(" · "))}</span>
        ${visible ? colabDeadlineHtml(s) : ""}
      </div>${actBtns ? `<span class="prc-acts">${actBtns}</span>` : ""}</div>`;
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
    return {text: t("colab.ended_cu_est", {cu: fmtCu(est)}), tip: t("colab.ended_cu_est_tip", {rate: fmtCu(rate), dur: dur(span)})};
  }
  return {text: t("colab.ended_cu_rate", {rate: fmtCu(rate)}), tip: t("colab.ended_cu_rate_tip")};
}

/**
 * 生成已结束临时实例的紧凑任务摘要 HTML（仅消费后端已按权限裁剪的 done / lost_jobs；项目名移至卡片底栏）。
 * @param {any} e
 * @returns {string}
 */
function colabEndedTaskSummary(e) {
  const lost = Array.isArray(e?.lost_jobs) ? e.lost_jobs.filter(j => j && j.id) : [];
  const lostIds = new Set(lost.map(j => String(j.id)));
  const done = (Array.isArray(e?.done) ? e.done : []).filter(r => r && !lostIds.has(String(r.name || "")));
  /** @type {string[]} */
  const parts = [];
  if (done.length) {
    const names = done.slice(0, 2).map(r => String(r.name || t("colab.ended_task_fallback"))).join(t("colab.sep_comma"));
    const more = done.length > 2 ? t("colab.ended_task_more", {n: done.length}) : "";
    const failN = done.filter(r => r.rc != null && String(r.rc) !== "0").length;
    parts.push(`<span>${esc(t("colab.ended_task_done", {names, more, fail: failN ? t("colab.ended_task_fail", {n: failN}) : ""}))}</span>`);
  }
  if (lost.length) {
    parts.push(`<span class="colab-ended-lost">${esc(t("colab.ended_task_lost", {ids: lost.map(j => j.id).join(t("colab.sep_comma"))}))}</span>`);
  }
  if (!parts.length) return "";
  return `<div class="colab-ended-tasks">${parts.join('<span class="mut">·</span>')}</div>`;
}

/**
 * 渲染 Colab 池近期已结束历史实例卡片网格（复用 .pracks 自适应列宽，整卡与「详情 ›」点击复用 hostDrawer）。
 * @param {any[]} endedEntries
 * @param {number} now
 * @returns {string}
 */
function colabEndedListHtml(endedEntries, now) {
  if (!endedEntries.length) return `<div class="empty">${esc(t("colab.ended_empty"))}</div>`;
  return `<div class="pracks colab-ended-list">${endedEntries.map(e => {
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
    const proj = e?.project ? String(e.project) : "";
    return `<div class="colab-ended-row link" tabindex="0" role="button" data-drw="${esc(dh)}" data-colab-ended="${esc(e.id)}" aria-label="${esc(t("colab.ended_aria", {spec}))}">
      <div class="colab-ended-hd">
        <div class="colab-ended-title">
          <span class="colab-ended-spec">${icon("cloud")}<b>${esc(spec)}</b></span>
          <span class="badge ${m.badgeCls} tag-sm" ${tip(m.tip)}>${esc(m.badgeLabel)}</span>
        </div>
        ${cuMeta ? `<span class="colab-ended-cu sm num" ${tip(cuMeta.tip)}>${esc(cuMeta.text)}</span>` : ""}
      </div>
      <div class="colab-ended-body sm mut">
        <div class="colab-ended-meta num" ${tip(up.tip)}>${timeHtml}</div>
        ${m.note ? `<div class="colab-ended-reason" ${tip(m.note)}>${esc(m.note)}</div>` : ""}
        ${taskHtml}
      </div>
      <div class="colab-ended-ft sm">
        ${proj ? `<span class="colab-ended-proj mut" title="${esc(proj)}">${esc(proj)}</span>` : `<span class="colab-ended-proj"></span>`}
        <span class="colab-ended-go mut" aria-hidden="true">${esc(t("colab.ended_go"))}</span>
      </div>
    </div>`;
  }).join("")}</div>`;
}

/**
 * Colab 池底部第 2 块：常驻展开的「Colab 实例」区，复用 .pracks 机架卡展示已纳管在线实例，并支持切换查看本池近期历史实例。
 * 未收编手工会话由池主卡顶部直达行动条 colabManualAdoptBanner 承载，此处不重复渲染。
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
    const wcSname = typeof wc?.session_name === "string" && wc.session_name.trim() && wc.session_name.trim() !== "?"
      ? wc.session_name.trim()
      : "";
    const webLabel = wc?.attach_by === "endpoint"
      ? colabManualDisplay({source: "web", endpoint: wc?.endpoint || ""}).title
      : "";
    const label = h?.label || webLabel || wcSname || hid;
    const reuseN = Number(wc?.reuse_count || h?.reuse_count || 0);
    const js = h ? jobsOf(h) : [];
    const shared = wc?.slots?.length > 1;
    const curJ = wc?.slots?.length
      ? (!shared && wc.attempt_id && js.find(j => j.attempt_id === wc.attempt_id)) || null
      : js[0] || null;
    const hm = colabHostMetrics(h, wc || h);
    const gpus = hm.gpus;
    const accel = wc?.accel || h?.accel;
    const specTxt = [wc?.accel || h?.accel || h?.spec || (gpus[0]?.name ? gpuModelSummary([gpus[0].name]) : "Colab"), (wc?.high_mem || h?.high_mem) ? t("colab.rack_hm") : ""].filter(Boolean).join(" · ");
    const webTag = wc?.attach_by === "endpoint"
      ? `<span class="badge b-mute tag-sm" ${tip(t("colab.rack_web_src_tip"))}>${esc(t("colab.rack_web_badge"))}</span>`
      : "";
    const reuseBadge = shared ? `<span class="badge b-acc tag-sm num">${esc(t("colab.rack_parallel", {n: wc.slots.length}))}</span>` : reuseN > 1 ? `<span class="badge b-ok tag-sm num">${esc(t("colab.rack_reused", {n: reuseN}))}</span>` : "";
    const dStage = p.is_owner && typeof colabDriveStageMeta === "function" ? colabDriveStageMeta(wc?.drive_stage) : null;
    const rec = wc?.recovery || null;
    const isRecCancel = !!(rec && (rec.phase === "cancel_pending" || rec.phase === "cancel_verified"));
    const isDriveExpired = !!(wc?.delivery_unconfirmed || (p.is_owner && wc?.drive_stage === "expired"));
    const isRescuing = !!(!isDriveExpired && (wc?.rescuing || (p.is_owner && (wc?.guard_state === "rescuing" || wc?.rescue_until != null || wc?.drive_stage === "rescuing"))));
    const isResetting = !!(!isDriveExpired && !isRescuing && wc?.state === "resetting");
    const isHold = isManaged && (isDriveExpired || isRescuing || isResetting);
    const holdLbl = isDriveExpired ? t("colab.rack_expired_lbl") : isRescuing ? t("colab.supply_rescuing_lbl") : isResetting ? t("colab.rack_st_resetting") : "";
    const holdTip = isDriveExpired
      ? ((p.is_owner && colabGuardReasonText(wc?.guard_reason)) || t("colab.rack_expired_tip"))
      : isRescuing
      ? ((p.is_owner && colabGuardReasonText(wc?.guard_reason)) || t("colab.rack_rescue_fallback"))
      : isResetting ? t("colab.rack_resetting_tip") : "";
    const rUntilRaw = isRescuing
      ? (p.is_owner
          ? ((typeof wc?.rescue_until === "number" && Number.isFinite(wc.rescue_until) && wc.rescue_until > now)
              ? wc.rescue_until
              : (typeof wc?.rescue_hard_until === "number" && Number.isFinite(wc.rescue_hard_until) ? wc.rescue_hard_until : wc?.rescue_until))
          : wc?.rescue_eta)
      : null;
    const rUntil = typeof rUntilRaw === "number" && Number.isFinite(rUntilRaw) ? rUntilRaw : null;
    const phaseBadge = h && typeof ephemeralPhaseBadge === "function" ? ephemeralPhaseBadge(h) : "";
    const stBadge = isDriveExpired
      ? `<span class="badge b-bad tag-sm" ${tip(dStage?.tip || t("colab.rack_expired_tip"))}>${esc(t("colab.rack_expired_lbl"))}</span>`
      : isRescuing
      ? `<span class="badge b-bad tag-sm">${esc(t("colab.supply_rescuing_lbl"))}</span>`
      : wc?.kill_stage
      ? `<span class="badge b-warn tag-sm">${esc(colabKillStageLabel(wc.kill_stage))}</span>`
      : dStage && ["preparing", "ready", "pushing_ckpt", "finalizing", "pushing_out", "confirmed", "not_started"].includes(dStage.code)
      ? `<span class="badge b-${dStage.tone} tag-sm" data-colab-drive-stage="${esc(dStage.code)}" ${tip(dStage.tip)}>${esc(dStage.label)}</span>`
      : phaseBadge
      ? phaseBadge
      : wc?.state === "launching"
      ? `<span class="badge b-warn tag-sm">${esc(t("colab.rack_slot_starting"))}</span>`
      : wc?.state === "start_pending"
      ? `<span class="badge b-warn tag-sm">${esc(t("colab.rack_st_accepting"))}</span>`
      : isRecCancel
      ? `<span class="badge b-warn tag-sm">${esc(t("colab.rack_rec_cancel_badge"))}</span>`
      : wc?.reservation_state === "cancel_pending"
      ? `<span class="badge b-warn tag-sm">${esc(t("colab.wait_cancel_pending_short"))}</span>`
      : wc?.reservation_state === "running_confirmed"
      ? `<span class="badge b-acc tag-sm">${esc(t("colab.wait_running_short"))}</span>`
      : wc?.reservation_state === "reconcile_hold"
      ? `<span class="badge b-warn tag-sm">${esc(t("colab.wait_hold_short"))}</span>`
      : wc?.state === "reconcile_hold"
      ? `<span class="badge b-warn tag-sm">${esc(t("colab.supply_reconciling_badge"))}</span>`
      : wc?.state === "resetting"
      ? `<span class="badge b-warn tag-sm">${esc(t("colab.rack_st_resetting"))}</span>`
      : wc?.state === "stopping"
      ? `<span class="badge b-warn tag-sm">${esc(t("colab.rack_st_stopping"))}</span>`
      : wc?.state === "draining_release"
      ? `<span class="badge b-warn tag-sm">${esc(t("colab.rack_st_draining"))}</span>`
      : wc?.state === "releasing"
      ? `<span class="badge b-warn tag-sm">${esc(t("colab.rack_st_releasing"))}</span>`
      : wc?.state === "warm_idle"
      ? `<span class="badge b-ok tag-sm">${esc(t("colab.rack_st_warm_idle"))}</span>`
      : curJ || wc?.state === "busy" || wc?.state === "running" ? `<span class="badge b-acc tag-sm">${esc(t("colab.rack_slot_running"))}</span>`
      : `<span class="badge b-mute tag-sm">${esc(t("colab.rack_st_online"))}</span>`;

    const wcIdle = isManaged && wc?.state === "warm_idle" && !isRescuing && !isDriveExpired;
    const wcActive = isManaged && ["busy", "running", "stopping"].includes(wc?.state || "");
    const qProj = wcIdle ? "" : (wc?.project || wc?.current_project || curJ?.project || (!isManaged ? h?.project : "") || "");
    const qJobs = wcIdle ? "" : (wc?.jobs_name || wc?.current_jobs || curJ?.queue || "");
    const qJob = wcIdle ? "" : (wc?.job_name || wc?.current_job || curJ?.name || "");
    const qUser = wcIdle ? "" : (wc?.submitted_by || wc?.current_user || "");
    const qAid = wcIdle ? "" : (wc?.attempt_id || curJ?.attempt_id || "");
    const isOtherBusy = !shared && !isHold && wcActive && !(qProj && qJob);
    const activeJobLabel = shared
      ? t("colab.rack_shared_lbl")
      : wcIdle
      ? ""
      : (qProj && qJob
          ? `${qProj}/${qJob}`
          : (isOtherBusy
              ? t("colab.rack_other_busy_lbl")
              : (!isManaged && curJ ? `${curJ.project || ""}/${curJ.name || t("colab.ended_task_fallback")}` : "")));
    const rsvParts = shared ? colabReservedParts(wc) : [];
    const pslotTip = shared
      ? [
          t("colab.rack_pslot_shared_tip", {
            n: wc.slots.length,
            items: wc.slots.map(s => (s.project && s.job_name ? `${s.project}/${s.job_name}${s.owner ? ` (${s.owner})` : ""}` : (s.owner || t("colab.rack_slot_other")))).join(t("colab.sep_comma")),
          }),
          rsvParts.length ? t("colab.rack_pslot_rsv_tip", {parts: rsvParts.join(" · ")}) : "",
        ].filter(Boolean).join("\n")
      : "";
    const slotHtml = gpus.length
      ? `<div class="pslots c2">${gpus.map((g, i) => {
          if (isHold) {
            const holdCls = (isDriveExpired || isRescuing) ? "hold bad" : "hold";
            const holdEta = rUntil != null ? `<span class="ps-eta num">${esc(tsHM(rUntil))}</span>` : "";
            const holdFullTip = [holdTip, t("colab.rack_hold_no_new"), rUntil != null ? colabGrabCountdownText(t("colab.cd_lbl_rescue"), rUntil, now, "rescue") : ""].filter(Boolean).join("\n");
            return `<div class="pslot ${holdCls}" ${tip(holdFullTip)}>
              <div class="ps-top"><span class="ps-id num">#${i}</span><span class="ps-nm">${esc(holdLbl)}</span>${holdEta}</div>
              <div class="ps-hsub ell">${esc(t("colab.rack_hold_no_new"))}</div>
            </div>`;
          }
          const uPct = g.util !== null ? Math.max(0, Math.min(100, g.util)) : 0;
          const hasTotal = g.total !== null && g.total > 0;
          const vPct = hasTotal && g.used !== null ? Math.max(0, Math.min(100, 100 * g.used / g.total)) : 0;
          const vTxt = hasTotal ? `${g.used !== null ? Math.round(g.used / 1024) : "—"}/${Math.round(g.total / 1024)}G` : "—";
          const lbl = activeJobLabel || (wcIdle ? t("colab.rack_st_warm_idle") : t("colab.mem_act_idle"));
          const isBusy = !!activeJobLabel;
          const slotCls = isOtherBusy ? "other" : (isBusy ? "run" : "free");
          const bg = isOtherBusy ? "var(--faint)" : (isBusy ? color(qProj || curJ?.project) : "var(--ok)");
          return `<div class="pslot ${slotCls}"${isBusy && !isOtherBusy ? ` style="--sc:${bg}"` : ""}${pslotTip ? ` ${tip(pslotTip)}` : ""}>
            <div class="ps-top"><span class="ps-id num">#${i}</span><span class="ps-nm">${esc(lbl)}</span></div>
            <div class="ps-bars">
              <div class="ps-brow"><span class="ps-blbl">${esc(t("colab.rack_bar_compute"))}</span>${segBar([{w: uPct, bg}], {cls: "bar ps-bar ps-bar-u"})}<span class="ps-bval num">${g.util !== null ? `${Math.round(uPct)}%` : "—"}</span></div>
              <div class="ps-brow"><span class="ps-blbl">${esc(t("colab.rack_bar_vram"))}</span>${segBar([{w: vPct, bg, op: 0.52}], {cls: "bar ps-bar"})}<span class="ps-bval num">${vTxt}</span></div>
            </div>
          </div>`;
        }).join("")}</div>`
      : isHold
      ? `<div class="prc-empty sm mut" ${tip(holdTip)}>${esc(t("colab.rack_empty_hold", {st: holdLbl}))}</div>`
      : `<div class="prc-empty sm mut">${activeJobLabel ? esc(t("colab.rack_empty_run", {lbl: activeJobLabel})) : (accel && String(accel).toUpperCase() !== "CPU" ? esc(t("colab.rack_empty_warm", {accel, st: wc?.state === "warm_idle" ? t("colab.rack_empty_standby") : t("colab.rack_empty_wait_host")})) : esc(t("colab.rack_empty_cpu")))}</div>`;
    const resRows = [];
    if (hm.cTot !== null && hm.cTot > 0) {
      const cPct = hm.cUsed !== null ? Math.min(100, 100 * hm.cUsed / hm.cTot) : 0;
      resRows.push(`<div class="prc-cpu-row"><span class="prc-cpu-lbl">CPU</span>${segBar([{w: cPct, bg: "var(--ok)"}], {cls: "bar prc-cpu-bar"})}<span class="prc-cpu-val num">${hm.cUsed !== null ? g1(hm.cUsed) : "—"}/${g1(hm.cTot)}${esc(t("colab.res_cpu_unit"))}</span></div>`);
    }
    if (hm.mTot !== null && hm.mTot > 0) {
      const mPct = hm.mUsed !== null ? Math.min(100, 100 * hm.mUsed / hm.mTot) : 0;
      resRows.push(`<div class="prc-cpu-row"><span class="prc-cpu-lbl">${esc(t("colab.res_lbl_mem"))}</span>${segBar([{w: mPct, bg: "var(--warn)"}], {cls: "bar prc-cpu-bar"})}<span class="prc-cpu-val num">${hm.mUsed !== null ? g1(hm.mUsed) : "—"}/${g1(hm.mTot)} G</span></div>`);
    }
    const {ltBtn, stopKeepBtn, canPoolKill, relBtn: taskRelease} = colabRackActions(p, hid,
      {qProj, qJobs, qJob, qAid, isManaged, actions: wc?.actions, curJ, h});
    const cancelResBtn = !shared && isManaged ? colabCancelResBtn(p.pool_id, {...wc, project: qProj, jobs_name: qJobs, job_name: qJob}, "card") : "";
    let relBtn = taskRelease;
    const wSpec = colabWarmReleaseSpec(p, wc, hid, label);
    if (wSpec) {
      relBtn = popMenu(
        "colab-warm-more",
        `${p.pool_id}:${wSpec.keyId}`,
        {label: t("colab.btn_more"), cls: "mini-btn", ariaLabel: t("colab.rack_warm_more_aria", {label})},
        [wSpec.menuItem],
        {subPops: [wSpec.subPop]},
      );
    } else if (!relBtn && !canPoolKill && !cancelResBtn && LIVE && wc?.actions?.release?.visible && wc.actions.release.reason) {
      // 禁用结论来自服务端，徽标与按钮沿用同一种状态配色。
      const muted = isResetting || wc.state === "draining_release";
      const key = isDriveExpired ? "rack_expired_lbl" : isRescuing ? "rack_rescuing_btn"
        : isResetting ? "rack_st_resetting" : muted ? "rack_st_draining" : "rack_release";
      const relTip = (isRecCancel && rec?.blocked_by ? colabRecoveryCancelReason(rec) : "") || wc.actions.release.reason;
      relBtn = `<button type="button" class="btn mini-btn${muted && !isDriveExpired && !isRescuing ? "" : " dz"}" disabled ${tip(relTip)}>${esc(t("colab." + key))}</button>`;
    } else if (!isManaged && p.actions && !colabIsObserver(p) && h && !h.colab_pool && !isReadonlyHost(h) && D.hosts?.includes(h)) {
      relBtn = ephStopPop(h, "colab", t("colab.rack_release"));
    }
    // 运行中热卡：直接展示估算单价 CU/h 与 max_cu / timeout_min 保护余量；空闲热卡展示参考单价与空闲自动释卡余量；池主附加实例离线兜底与抢救状态
    const guardParts = [];
    if (wc?.result_retained) guardParts.push(`<span class="colab-guard-item is-warn">${esc(t("colab.rack_retained"))}</span>`);
    if (wc?.disk_block) guardParts.push(`<span class="colab-guard-item is-warn">${esc(t(wc.disk_block === "low" ? "colab.rack_disk_low" : "colab.rack_disk_unknown"))}</span>`);
    if (wc?.budget_block_reason) guardParts.push(`<span class="colab-guard-item is-warn">${esc(t("colab.rack_budget_pause", {reason: wc.budget_block_reason}))}</span>`);
    if (!shared && wc?.slots?.length) {
      const risk = colabDeadlineHtml(wc.slots[0]);
      if (risk) guardParts.push(risk);
    }
    if (wc?.card_deadline) {
      const hint = wc.draining ? t("colab.rack_deadline_drain") : t("colab.rack_deadline");
      guardParts.push(`<span class="colab-guard-item${wc.draining ? " is-warn" : ""}">${hint} ${esc(ts(wc.card_deadline))}</span>`);
    }
    const cuRate = typeof wc?.cu_rate === "number" && Number.isFinite(wc.cu_rate) && wc.cu_rate > 0
      ? wc.cu_rate
      : (typeof h?.cu_rate === "number" && Number.isFinite(h.cu_rate) && h.cu_rate > 0 ? h.cu_rate : null);
    if (cuRate != null) guardParts.push(`<span class="colab-guard-item">${t("colab.rack_cu_rate", {rate: `<b>${fmtCu(cuRate)}</b>`})}</span>`);
    if (isManaged) {
      if (p.is_owner) {
        const provHasGuard = typeof p?.provider_info?.guard_version === "number"
          && Number.isFinite(p.provider_info.guard_version)
          && p.provider_info.guard_version >= 1;
        const wcLaunching = wc?.state === "launching" || wc?.state === "start_pending";
        if (typeof wc?.guard_version === "number" && Number.isFinite(wc.guard_version) && wc.guard_version >= 1) {
          guardParts.push(`<span class="colab-guard-item is-ok" ${tip(t("colab.rack_guard_ok_tip"))}>${esc(t("colab.rack_guard_ok"))}</span>`);
        } else if (wc && Object.prototype.hasOwnProperty.call(wc, "guard_version") && !(wcLaunching && wc.guard_version == null && provHasGuard)) {
          guardParts.push(`<span class="colab-guard-item is-warn" ${tip(t("colab.rack_guard_old_tip"))}>${esc(t("colab.rack_guard_old"))}</span>`);
        }
      }
      if (isDriveExpired) {
        guardParts.push(`<span class="colab-guard-item is-bad" ${tip(holdTip)}>${esc(holdTip)}</span>`);
      } else if (isRescuing) {
        guardParts.push(`<span class="colab-guard-item is-bad" ${tip(holdTip)}>${esc(holdTip)}</span>`);
        if (rUntil != null) {
          guardParts.push(`<span class="colab-guard-item is-bad" data-cgrab-cd="${esc(String(rUntil))}" data-cgrab-lbl="${esc(t("colab.cd_lbl_rescue"))}" data-cgrab-kind="rescue">${esc(colabGrabCountdownText(t("colab.cd_lbl_rescue"), rUntil, now, "rescue"))}</span>`);
        }
      } else if (p.is_owner && dStage && ["preparing", "ready", "pushing_ckpt", "finalizing", "pushing_out", "confirmed"].includes(dStage.code)) {
        const cls = dStage.tone === "ok" ? " is-ok" : " is-acc";
        guardParts.push(`<span class="colab-guard-item${cls}" ${tip(dStage.tip)}>${esc(dStage.label)}</span>`);
      } else if (isResetting) {
        guardParts.push(`<span class="colab-guard-item is-warn">${esc(t("colab.rack_resetting_tip"))}</span>`);
      }
      if (p.is_owner && wc && Object.prototype.hasOwnProperty.call(wc, "launch_hold_billing")) {
        const diag = colabLaunchHoldDiag(wc, now);
        guardParts.push(`<span class="colab-guard-item ${wc.launch_hold_billing === true ? "is-bad" : "is-warn"}" ${tip(diag.tip)}>${esc(diag.parts.join(" · "))}</span>`);
      }
      if ((wc?.reservation_state === "cancel_pending" || wc?.reservation_state === "running_confirmed") && wc?.reservation_reason) {
        guardParts.push(`<span class="colab-guard-item ${wc.reservation_state === "running_confirmed" ? "is-acc" : "is-warn"}">${esc(wc.reservation_reason)}</span>`);
      }
      if (isRecCancel && !isDriveExpired && !isRescuing) {
        const ready = rec.phase === "cancel_verified" && !rec.blocked_by;
        const recMsg = ready ? t("colab.rack_rec_cancel_ready") : t("colab.rack_rec_cancel_wait");
        guardParts.push(`<span class="colab-guard-item is-warn">${esc(recMsg)}</span>`);
        if (rec.blocked_by && rec.blocked_by !== "awaiting_probe") {
          const blkTxt = colabRecoveryCancelReason(rec);
          if (blkTxt && blkTxt !== recMsg) guardParts.push(`<span class="colab-guard-item is-warn">${esc(blkTxt)}</span>`);
        }
      }
    }
    if (!wcIdle && !shared) {
      const maxCu = typeof wc?.max_cu === "number" && Number.isFinite(wc.max_cu) && wc.max_cu > 0 ? wc.max_cu : null;
      const estCu = typeof wc?.est_cu === "number" && Number.isFinite(wc.est_cu) ? wc.est_cu : null;
      if (maxCu != null) {
        const usedCu = estCu != null ? estCu : 0;
        const cuRatio = usedCu / maxCu;
        const cuRem = Math.max(0, maxCu - usedCu);
        guardParts.push(`<span class="colab-guard-item${cuRatio >= 0.8 ? " is-warn" : ""}" ${tip(t("colab.rack_cu_budget_tip", {used: fmtCu(usedCu), max: fmtCu(maxCu), rem: fmtCu(cuRem)}))}>${t("colab.rack_cu_budget_lbl", {used: `<b>${fmtCu(usedCu)}`, max: `${fmtCu(maxCu)}</b>`})}</span>`);
      }
      const tmMin = typeof wc?.timeout_min === "number" && Number.isFinite(wc.timeout_min) && wc.timeout_min > 0 ? wc.timeout_min : null;
      const elS = typeof wc?.elapsed_s === "number" && Number.isFinite(wc.elapsed_s)
        ? wc.elapsed_s
        : (wc?.started_at ? Math.max(0, Math.round(now - Number(wc.started_at))) : (curJ?.t0 ? Math.max(0, Math.round(now - Number(curJ.t0))) : null));
      if (tmMin != null && elS != null) {
        const elMin = Math.round(elS / 60);
        const tmRatio = elMin / tmMin;
        const remMin = Math.max(0, Math.round(tmMin - elMin));
        guardParts.push(`<span class="colab-guard-item${tmRatio >= 0.85 ? " is-warn" : ""}" ${tip(t("colab.rack_tm_tip", {el: elMin, max: Math.round(tmMin), rem: remMin}))}>${t("colab.rack_tm_lbl", {el: `<b>${elMin}`, max: `${Math.round(tmMin)}</b>`})}</span>`);
      }
    } else if (!isRecCancel && !wc?.cancel_message && !wc?.result_retained && !wc?.draining && wc?.idle_since && (wc?.idle_release_s ?? p.idle_release_s) != null) {
      const limS = Number(wc.idle_release_s ?? p.idle_release_s);
      const idleS = Math.max(0, Math.round(now - Number(wc.idle_since)));
      if (limS > 0) {
        const remS = Math.max(0, limS - idleS);
        guardParts.push(`<span class="colab-guard-item">${esc(t("colab.rack_idle_release", {idle: dur(idleS), rem: dur(remS)}))}</span>`);
      }
    }
    if (wc?.cancel_message) guardParts.push(esc(wc.cancel_message));
    const guardHtml = guardParts.length ? `<div class="colab-card-guard sm num">${guardParts.join('<span class="mut">·</span>')}</div>` : "";
    const cardDrHtml = typeof colabDriveResultHtml === "function" && curJ?.drive_result ? colabDriveResultHtml(curJ, {compact: true}) : "";
    const isTransWarn = isResetting || ["launching", "start_pending", "reconcile_hold", "stopping", "releasing", "draining_release"].includes(wc?.state || "");
    const dotBg = (isRescuing || isDriveExpired) ? "var(--bad)" : (isTransWarn ? "var(--warn)" : (h ? hostDot(h) : "var(--ok)"));
    const canOpenHost = !!(h && Array.isArray(D.hosts) && D.hosts.includes(h));
    const dhHost = canOpenHost ? DH.host(hid) : "";
    const hdAttrs = canOpenHost
      ? ` class="prc-hd link" data-drw="${esc(dhHost)}" tabindex="0" role="button" aria-label="${esc(t("colab.rack_open_host_aria", {label}))}"`
      : ` class="prc-hd"`;
    const ftLeftTxt = shared
      ? (rsvParts.length ? t("colab.rack_shared_rsv_lbl", {parts: rsvParts.join(" · ")}) : t("colab.rack_shared_ft_fallback", {hid}))
      : (qUser ? t("colab.rack_user_lbl", {user: qUser}) : hid);
    const ftActs = shared
      ? (canOpenHost ? `<a class="sm colab-host-det" href="${esc(dhHost)}" data-drw="${esc(dhHost)}">${esc(t("colab.rack_detail_link"))}</a>` : "")
      : `${ltBtn}${cancelResBtn}${stopKeepBtn}${relBtn}`;
    cards.push(`<div class="prc">
      <div${hdAttrs}><span class="prc-title"><span class="cdot" style="background:${dotBg}"></span><b class="prc-nm" title="${esc(label)}">${esc(label)}</b></span><span class="prc-meta"><span class="prc-sp num">${esc(specTxt)}</span>${webTag}${reuseBadge}${stBadge}</span></div>
      ${slotHtml}
      ${shared ? colabRackSlots(p, hid, wc.slots, now) : ""}
      ${resRows.length ? `<div class="prc-cpu">${resRows.join("")}</div>` : ""}
      ${guardHtml}
      ${cardDrHtml}
      <div class="prc-ft"><span class="prc-ft-l sm mut" title="${esc(ftLeftTxt)}">${esc(ftLeftTxt)}</span>${ftActs ? `<span class="prc-acts">${ftActs}</span>` : ""}</div>
    </div>`);
  }
  const endedEntries = colabPoolEndedEntries(p);
  const hasEnded = endedEntries.length > 0;
  const activeTab = !hasEnded ? "live" : (COLAB_RACKS_TAB[p.pool_id] || (cards.length > 0 ? "live" : "history"));
  const tabSeg = hasEnded
    ? `<div class="seg colab-racks-seg" role="tablist" aria-label="${esc(t("colab.rack_tab_aria"))}">
        <button type="button" role="tab" class="${activeTab === "live" ? "on" : ""}" aria-selected="${activeTab === "live"}" data-cp-act="racks-tab" data-cpid="${esc(p.pool_id)}" data-tab="live">${esc(t("colab.rack_tab_live", {n: cards.length}))}</button>
        <button type="button" role="tab" class="${activeTab === "history" ? "on" : ""}" aria-selected="${activeTab === "history"}" data-cp-act="racks-tab" data-cpid="${esc(p.pool_id)}" data-tab="history">${esc(t("colab.rack_tab_history", {n: endedEntries.length}))}</button>
      </div>`
    : "";
  const liveBody = cards.length
    ? `<div class="pracks">${cards.join("")}</div>`
    : `<div class="empty">${t("colab.rack_empty_live", {pid: `<code>${esc(p.pool_id)}</code>`})}</div>`;
  const body = activeTab === "history" ? colabEndedListHtml(endedEntries, now) : liveBody;
  const sumMeta = hasEnded
    ? ""
    : `<span class="sm mut num">${esc(t("colab.rack_sum_live", {n: liveEntries.length}))}</span>`;
  return `<section class="colab-racks-sec" data-colab-racks="${esc(p.pool_id)}">
    <div class="colab-racks-hd">
      <span class="colab-racks-hd-l"><b>${esc(t("colab.rack_title"))}</b>${helpTip("colab_instances")}${sumMeta}</span>
      ${tabSeg}
    </div>
    <div class="colab-racks-body">${body}</div>
  </section>`;
}

/** @param {string} stage */
function colabKillStageLabel(stage) {
  const m = {accepted: "colab.kill_accepted", exited: "colab.kill_exited", cleaned: "colab.kill_cleaned", released: "colab.kill_released"};
  const k = m[String(stage || "")];
  return k ? t(k) : String(stage || t("colab.kill_default"));
}

const COLAB_LEDGER_WINS = [
  ["24h", 86400, "colab.cu_win_24h"],
  ["7d", 7 * 86400, "colab.cu_win_7d"],
  ["30d", 30 * 86400, "colab.cu_win_30d"],
  ["all", 0, "colab.cu_win_all"],
];
/** @param {string} pid */
function colabLedgerState(pid) {
  if (!COLAB_LEDGER[pid]) {
    COLAB_LEDGER[pid] = {win: "all", limit: COLAB_LEDGER_PAGE, data: null, busy: false, err: null, reqId: 0, loaded: false, snapGen: null, syncErrGen: null};
  }
  return COLAB_LEDGER[pid];
}
/**
 * 按时间窗与条数拉取 Colab 池 CU 账本（GET /api/colab/pools/<pid>/ledger）。
 * @param {string} pid
 * @param {{win?: "24h" | "7d" | "30d" | "all", limit?: number, silent?: boolean}} [opts]
 */
async function loadColabLedger(pid, opts = {}) {
  if (!LIVE || !pid) return;
  const st = colabLedgerState(pid);
  const win = opts.win || st.win;
  const limit = Math.max(1, Math.min(COLAB_LEDGER_MAX, Number(opts.limit ?? st.limit) || COLAB_LEDGER_PAGE));
  const silent = !!opts.silent;
  const gen = D.generated;
  st.win = win;
  st.limit = limit;
  const reqId = ++st.reqId;
  st.busy = true;
  if (!silent) {
    st.err = null;
    render(false);
  }
  const meta = COLAB_LEDGER_WINS.find(x => x[0] === win);
  const winSec = meta ? Number(meta[1]) : 0;
  const now = gen || Date.now() / 1000;
  const qs = new URLSearchParams({limit: String(limit)});
  if (winSec > 0) qs.set("since", String(Math.floor(now - winSec)));
  try {
    const r = await api(withScope(`${colabPoolApi(pid, "/ledger")}?${qs.toString()}`), {cache: "no-store"});
    const j = await r.json().catch(() => ({}));
    if (COLAB_LEDGER[pid] !== st || st.reqId !== reqId) return;
    if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
    st.data = j;
    st.loaded = true;
    st.err = null;
    st.snapGen = gen;
    st.syncErrGen = null;
  } catch (e) {
    if (COLAB_LEDGER[pid] !== st || st.reqId !== reqId) return;
    st.syncErrGen = gen;
    if (!silent) st.err = colabFriendlyErr(e?.message || e, t("colab.cu_load_err", {err: ""}).replace(/[()（）]/g, "").trim());
  } finally {
    if (COLAB_LEDGER[pid] === st && st.reqId === reqId) {
      st.busy = false;
      render(false);
    }
  }
}

/**
 * 独立侧滑抽屉「CU 额度与扣费明细」（#/colab/cu/<pool_id>）：池主展示 90 天 FIFO 批次 + 拆账表，支持分类空烧汇总、时间窗与分页加载更多。
 * @param {string} pid
 */
function colabCuDrawer(pid) {
  const p = colabPoolsList().find(x => x.pool_id === pid);
  if (!p) {
    return dHead(`<span class="fav">${icon("dash")}</span>`, esc(t("colab.hd_cu_detail")), esc(pid))
      + `<div class="db"><div class="card empty">${esc(t("colab.cu_drw_empty"))}</div></div>`
      + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>${esc(t("common.close"))}</button></div></footer>`;
  }
  const isOwner = !!p.is_owner;
  const now = D.generated || Date.now() / 1000;
  const isFreshOpen = DKEY !== `colabcu:${pid}`;
  const st = COLAB_LEDGER[pid] || null;
  if (LIVE && !st?.busy && (isFreshOpen || !st?.loaded || st.snapGen !== D.generated) && (isFreshOpen || st?.syncErrGen !== D.generated)) {
    const nextWin = st?.win || "all";
    const nextLim = st?.limit || COLAB_LEDGER_PAGE;
    const silent = !!st?.loaded;
    Promise.resolve().then(() => {
      if (DKEY !== `colabcu:${pid}`) return;
      const cur = COLAB_LEDGER[pid];
      if (cur?.busy) return;
      if (!isFreshOpen && cur?.loaded && cur.snapGen === D.generated) return;
      if (!isFreshOpen && cur?.syncErrGen === D.generated) return;
      loadColabLedger(pid, {win: nextWin, limit: nextLim, silent});
    });
  }
  const lots = isOwner && Array.isArray(p.lots) ? p.lots : [];
  const lotsSec = isOwner
    ? `<section class="card"><div class="chd wrap"><b>${esc(t("colab.cu_lots_title"))}</b><span class="sp"></span><span class="sm mut num">${esc(lots.length ? t("colab.cu_lots_cnt", {n: lots.length}) : t("colab.cu_lots_none"))}</span></div>${lots.length ? colabLotsHtml({lots, subscription: p.subscription, showSingle: true}, now) : `<div class="sm mut">${esc(t("colab.cu_lots_empty"))}</div>`}</section>`
    : "";
  const curWin = st?.win || "all";
  const ledger = st?.data || D?._colab_ledger?.[pid] || p.cu_summary || {};
  const rows = Array.isArray(ledger.rows) ? ledger.rows : [];
  const kindMeta = {
    pool_job: {lbl: t("colab.cu_kind_pool_job"), bg: "var(--accent)", badge: "b-mute"},
    pool_idle: {lbl: t("colab.cu_kind_pool_idle"), bg: "var(--warn)", badge: "b-warn"},
    personal: {lbl: t("colab.cu_kind_personal"), bg: "var(--ok)", badge: "b-mute"},
    external: {lbl: t("colab.cu_kind_external"), bg: "var(--muted)", badge: "b-mute"},
  };
  const kindInfo = k => kindMeta[k] || {lbl: k || "—", bg: "var(--muted)", badge: "b-mute"};
  const totCuVal = Number(ledger.total_cu || 0);
  let byKind = ledger.by_kind && typeof ledger.by_kind === "object" ? ledger.by_kind : null;
  if (!byKind && rows.length) {
    byKind = {pool_job: 0, pool_idle: 0, personal: 0, external: 0};
    for (const r of rows) {
      if (r?.kind && Object.prototype.hasOwnProperty.call(byKind, r.kind)) byKind[r.kind] += Number(r.cu || 0);
    }
  }
  const winSeg = `<div class="seg colab-cu-win" role="group" aria-label="${esc(t("colab.cu_win_aria"))}">${COLAB_LEDGER_WINS.map(([k, , lblKey]) =>
    `<button type="button" class="${curWin === k ? "on" : ""}" aria-pressed="${curWin === k}" data-cp-act="cu-win" data-cpid="${esc(pid)}" data-win="${k}"${!LIVE ? " disabled" : ""}>${esc(t(String(lblKey)))}</button>`
  ).join("")}</div>`;
  let kindBarHtml = "";
  if (byKind) {
    const order = ["pool_job", "pool_idle", "personal", "external"];
    const sumKind = order.reduce((a, k) => a + Math.max(0, Number(byKind[k] || 0)), 0);
    const denom = Math.max(totCuVal, sumKind);
    const segs = denom > 0
      ? order.filter(k => Number(byKind[k] || 0) > 0).map(k => ({w: 100 * Number(byKind[k]) / denom, bg: kindInfo(k).bg, tip: t("colab.cu_kind_item", {lbl: kindInfo(k).lbl, cu: fmtCu(byKind[k])})}))
      : [];
    const idleCu = Math.max(0, Number(byKind.pool_idle || 0));
    const idlePct = denom > 0 ? Math.round(1000 * idleCu / denom) / 10 : 0;
    const idleCls = idlePct >= 30 ? "b-bad" : idlePct >= 15 ? "b-warn" : "b-mute";
    const chips = order.filter(k => k !== "pool_idle" && (Number(byKind[k] || 0) > 0 || k === "pool_job")).map(k =>
      `<span class="colab-cu-kchip sm num"><i class="dot" style="background:${kindInfo(k).bg}"></i>${esc(t("colab.cu_kind_item", {lbl: kindInfo(k).lbl, cu: fmtCu(byKind[k] || 0)}))}</span>`
    );
    if (idleCu > 0 || denom > 0) {
      chips.push(`<span class="badge ${idleCls} tag-sm num">${esc(t("colab.cu_idle_sum", {cu: fmtCu(idleCu), pct: idlePct}))}</span>`);
    }
    kindBarHtml = `<div class="colab-cu-kinds" data-colab-cu-kinds="${esc(pid)}">
      ${segs.length ? segBar(segs, {cls: "bar xs colab-cu-kbar"}) : ""}
      <div class="colab-cu-kleg">${chips.join("")}</div>
    </div>`;
  }
  const headRow = `<div class="colab-cu-hd">
    <div class="sub" style="margin:0" ${tip(`${fmtCuFull(totCuVal)} CU`)}>${esc(t("colab.cu_tbl_sum", {title: colabIsShared(p) ? t("colab.cu_tbl_shared") : t("colab.cu_tbl_solo"), cu: fmtCu(totCuVal)}))}</div>
    <span class="sp"></span>
    ${winSeg}
  </div>`;
  const errLine = st?.err ? `<div class="rn-err sm" style="margin-top:6px">${esc(t("colab.cu_load_err", {err: st.err}))}</div>` : "";
  const loadingLine = st?.busy && !rows.length ? `<div class="sm mut" style="margin-top:6px">${esc(t("colab.cu_loading"))}</div>` : "";
  let tblHtml = "";
  if (rows.length) {
    const trs = rows.map(r => {
      const span = typeof r.t0 === "number" && typeof r.t1 === "number" && r.t1 > r.t0 ? dur(r.t1 - r.t0) : "—";
      const rateVal = typeof r.rate_est === "number" && Number.isFinite(r.rate_est) && r.rate_est > 0 ? t("colab.cu_rate_val", {rate: fmtCu(r.rate_est)}) : "—";
      const ki = kindInfo(r.kind);
      const estMark = r.estimated ? ` <span class="mut colab-cu-est" ${tip(t("colab.cu_est_tip", {cu: fmtCuFull(r.cu)}))}>${esc(t("colab.cu_est_mark"))}</span>` : "";
      return `<tr>
      <td class="sm nw num" data-label="${esc(t("colab.cu_col_time"))}">${tsNear(r.t1 || r.t0)}</td>
      <td class="sm nw num" data-label="${esc(t("colab.cu_col_dur"))}">${esc(span)}</td>
      <td class="sm nw" data-label="${esc(t("colab.cu_col_member"))}"><b>${esc(r.user || "—")}</b></td>
      <td class="sm" data-label="${esc(t("colab.cu_col_job"))}">${r.project ? `<b>${esc(r.project)}</b>` : "—"}${r.job_name ? ` / <span class="mono">${esc(r.job_name)}</span>` : ""}</td>
      <td class="sm nw" data-label="${esc(t("colab.cu_col_kind"))}"><span class="badge ${ki.badge} tag-sm">${esc(ki.lbl)}</span></td>
      <td class="r sm num nw" data-label="${esc(t("colab.cu_col_rate"))}">${esc(rateVal)}</td>
      <td class="r sm num nw" data-label="${esc(t("colab.cu_col_cu"))}" ${tip(`${fmtCuFull(r.cu)} CU`)}>${fmtCu(r.cu)} CU${estMark}</td>
    </tr>`;
    }).join("");
    const canMore = LIVE && (
      st?.loaded
        ? rows.length >= st.limit && st.limit < COLAB_LEDGER_MAX
        : rows.length >= 30
    );
    const moreBtn = canMore
      ? `<div class="colab-cu-more"><button type="button" class="lnk sm" data-cp-act="cu-more" data-cpid="${esc(pid)}"${st?.busy ? " disabled" : ""}>${esc(st?.busy ? t("colab.cu_loading") : t("colab.cu_load_more", {shown: rows.length}))}</button></div>`
      : "";
    tblHtml = `<div class="scroll"><table class="colab-ledger-tbl"><tr><th>${esc(t("colab.cu_col_time"))}</th><th>${esc(t("colab.cu_col_dur"))}</th><th>${esc(t("colab.cu_col_member"))}</th><th>${esc(t("colab.cu_col_job"))}</th><th>${esc(t("colab.cu_col_kind"))}</th><th class="r">${esc(t("colab.cu_col_rate"))}</th><th class="r">${esc(t("colab.cu_col_cu"))}</th></tr>${trs}</table></div>${moreBtn}`;
  } else if (!st?.busy) {
    tblHtml = `<div class="sm mut" style="margin-top:6px">${esc(curWin !== "all" ? t("colab.cu_empty_win") : t("colab.cu_tbl_empty"))}</div>`;
  }
  const titleTxt = isOwner ? t("colab.hd_cu_detail") : t("colab.cu_drw_mem");
  const ledgerSec = `<section class="card">${headRow}${kindBarHtml}${errLine}${loadingLine}${tblHtml}</section>`;
  return dHead(`<span class="fav">${icon("dash")}</span>`, esc(titleTxt), esc(`${p.label || pid} · ${pid}`), "", helpTip("colab_cu"))
    + `<div class="db">${lotsSec}${ledgerSec}</div>`
    + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>${esc(t("common.close"))}</button></div></footer>`;
}

/**
 * 独立侧滑轻抽屉「池事件」（#/colab/events/<pool_id>）：复用 recSlice 拉取本池近期审计记录，顶部直达 #/log?host=<pid>。
 * @param {string} pid
 */
function colabEventsDrawer(pid) {
  const p = colabPoolsList().find(x => x.pool_id === pid);
  const logHref = `#/log?host=${encodeURIComponent(pid)}`;
  const allLink = `<a class="btn mini-btn" href="${esc(logHref)}">${esc(t("colab.ev_all_link"))}</a>`;
  const body = p
    ? `<section class="card"><div class="chd wrap"><b>${esc(t("colab.ev_recent_title"))}</b><span class="sp"></span>${allLink}</div>${recSlice({host: pid}, 20, t("colab.ev_empty"), {hideHost: true, hideMore: true, moreHref: logHref})}</section>`
    : `<div class="empty">${esc(t("colab.ev_empty"))}</div>`;
  return dHead(`<span class="fav">${icon("clock")}</span>`, esc(t("colab.ev_drw_title")), esc(p ? `${p.label || pid} · ${pid}` : pid))
    + `<div class="db">${body}</div>`
    + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>${esc(t("common.close"))}</button></div></footer>`;
}

/**
 * 解析 Colab 池排队分页视图（首屏沿用 p.waiting，加载更多经 /api/colab/pools/<pid>/queue 增量追加或跨代次重建）。
 * @param {any} p
 */
function colabQueueView(p) {
  const baseItems = Array.isArray(p?.waiting) ? p.waiting : [];
  const rawTotal = Number(p?.waiting_total ?? p?.job_counts?.queued);
  const baseTotal = Number.isFinite(rawTotal) && rawTotal > baseItems.length ? rawTotal : baseItems.length;
  const baseTrunc = baseTotal > baseItems.length;
  const pid = p?.pool_id;
  const st = pid ? COLAB_Q_MORE[pid] : null;
  if (!st) return {items: baseItems, total: baseTotal, hasMore: baseTrunc, loading: false, err: null};
  const gen = D.generated;
  if (!baseTrunc && !st.loading && !st.fullFromZero) {
    delete COLAB_Q_MORE[pid];
    return {items: baseItems, total: baseTotal, hasMore: false, loading: false, err: null};
  }
  const items = st.fullFromZero ? st.items : (st.items.length ? [...baseItems, ...st.items] : baseItems);
  const total = Math.max(st.total || baseTotal, baseTotal, items.length);
  const hasMore = items.length < total && st.hasMore !== false;
  if (LIVE && st.snapGen !== gen && st.wantCount > baseItems.length && !st.loading && st.syncErrGen !== gen) {
    Promise.resolve().then(() => loadColabQueueMore(pid, {sync: true}));
  }
  return {items, total, hasMore, loading: !!st.loading, err: st.err || null};
}

/** @param {string} pid @param {{foldKey?: string, sync?: boolean}} [opts] */
function loadColabQueueMore(pid, {foldKey = "", sync = false} = {}) {
  if (!LIVE || !pid) return Promise.resolve(false);
  const p = colabPoolsList().find(x => x && x.pool_id === pid);
  if (!p) return Promise.resolve(false);
  const baseItems = Array.isArray(p.waiting) ? p.waiting : [];
  const baseLen = baseItems.length;
  const gen = D.generated;
  let st = COLAB_Q_MORE[pid];
  if (!st) {
    st = COLAB_Q_MORE[pid] = {
      items: [], fullFromZero: false, snapGen: gen,
      total: Number(p.waiting_total ?? p.job_counts?.queued) || baseLen, hasMore: true,
      wantCount: baseLen, loading: false, err: null, req: 0, prom: null, syncErrGen: null,
    };
  }
  if (foldKey && !sync) {
    const f = ST.get("cardOpen", {});
    f["tk:" + foldKey] = true;
    ST.set("cardOpen", f);
  }
  if (st.loading && st.prom && (sync || st.snapGen === gen)) return st.prom;
  const seq = ++st.req;
  st.loading = true;
  st.err = null;
  if (!sync) render(false);
  const prom = (async () => {
    try {
      const curShown = st.items.length ? (st.fullFromZero ? st.items.length : baseLen + st.items.length) : baseLen;
      const targetCount = sync
        ? Math.max(baseLen + COLAB_Q_PAGE, st.wantCount || baseLen + COLAB_Q_PAGE)
        : Math.max(st.wantCount || baseLen, curShown + COLAB_Q_PAGE);
      if (!sync) st.wantCount = targetCount;
      const fetchJson = async (off, lim) => {
        const r = await api(withScope(`${colabPoolApi(pid, "/queue")}?offset=${off}&limit=${lim}`), {cache: "no-store"});
        const j = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
        return j;
      };
      if (!sync && (st.fullFromZero || st.snapGen === gen)) {
        const body = await fetchJson(curShown, COLAB_Q_PAGE);
        if (COLAB_Q_MORE[pid] !== st || seq !== st.req) return false;
        const got = Array.isArray(body.items) ? body.items : [];
        const seen = new Set((st.fullFromZero ? st.items : [...baseItems, ...st.items]).map(it => it?.job_id ?? `${it?.project}:${it?.name}:${it?.pool_rank}`));
        const next = [];
        for (const row of got) {
          const k = row?.job_id ?? `${row?.project}:${row?.name}:${row?.pool_rank}`;
          if (!seen.has(k)) { seen.add(k); next.push(row); }
        }
        if (next.length) st.items = [...st.items, ...next];
        if (Number.isFinite(Number(body.total))) st.total = Number(body.total);
        st.hasMore = !!body.has_more;
        st.snapGen = gen;
        st.syncErrGen = null;
        return true;
      }
      const collected = [];
      let off = 0, total = Number(p.waiting_total ?? p.job_counts?.queued) || baseLen, hasMore = false;
      while (collected.length < targetCount) {
        const lim = Math.min(200, targetCount - collected.length);
        const body = await fetchJson(off, lim);
        if (COLAB_Q_MORE[pid] !== st || seq !== st.req) return false;
        const got = Array.isArray(body.items) ? body.items : [];
        collected.push(...got);
        if (Number.isFinite(Number(body.total))) total = Number(body.total);
        hasMore = !!body.has_more;
        if (!got.length || !hasMore) break;
        off += got.length;
      }
      st.items = collected;
      st.fullFromZero = true;
      st.total = total;
      st.hasMore = hasMore;
      st.snapGen = gen;
      st.syncErrGen = null;
      return true;
    } catch (e) {
      if (COLAB_Q_MORE[pid] === st && seq === st.req) {
        st.err = colabFriendlyErr(e?.message || e, t("member.home_pq_retry_err"));
        if (sync) st.syncErrGen = gen;
      }
      return false;
    } finally {
      if (COLAB_Q_MORE[pid] === st && seq === st.req) {
        st.loading = false;
        st.prom = null;
        render(false);
      }
    }
  })();
  st.prom = prom;
  return prom;
}

/* ---------- Colab 池内可拖动时间线（复用 common.js 的 TL_WIN / TL_FIT / TL_MIN / TL_MAX / TL_MAX_FUTURE / TL_AWAY_MS / TL_EMPTY_H / tlFitRange / tlSegHtml / tlSpan / tlClampViewRange / tlBindPanZoom / tlEmptyOverlayHtml / tlPack / tlRowLayout / tlBuildRowLayout / tlTicks / jobBar / tlSw / tlMoreBar / etagFetch） ---------- */
const COLAB_TL_LAY = {...OCC_CARD_LAY, base: 34, step: 18, hi: 3, softH: 72, maxH: 112, pad: 8, minStep: 14, minLabelW: 48, minLabelTh: 13};
const COLAB_TL_DEFAULT_W = 860;
const COLAB_TL_MIN_W = 300;
const COLAB_TL_DEF_SPAN = 24 * 3600;
const COLAB_TL_NEAR_EMPTY_W = 6 * 3600;
const COLAB_TL_FUTURE_MIN = 2 * 3600;
const COLAB_TL_FUTURE_MAX = 6 * 3600;
const COLAB_TL_FUTURE_PAD = 1800;
const COLAB_TL_DAYS_STEPS = [7, 30, 60];
const COLAB_TL_MAX_DAYS = COLAB_TL_DAYS_STEPS[COLAB_TL_DAYS_STEPS.length - 1];
/** @type {Record<string, "near" | "day" | "week" | "all">} */
const COLAB_TL_MODE = Object.create(null);
/** @type {Record<string, number>} */
const COLAB_TL_FIT_W = Object.create(null);
/** @type {Record<string, {a: number, b: number}>} */
const COLAB_TL_VIEW = Object.create(null);
/** @type {Record<string, {data: any | null, loadedDays: number, reqDays: number, busy: boolean, err: string | null, req: number, snapGen: any, loadedGen: any, at: number, failedDays: number | null, failedAt: number, failedGen: any, scope: string}>} */
const COLAB_TL_HIST = Object.create(null);
/** @type {Record<string, {L: number, PW: number, W: number, t0: number, t1: number}>} */
const COLAB_TL_GEOM = Object.create(null);
/** @type {string | null} */
let COLAB_TL_LAST_PID = null;
/** @type {any} */
let COLAB_TL_DRAG = null;
/** @type {{cancel: () => void, getDrag: () => any} | null} */
let COLAB_TL_PZ = null;
let COLAB_TL_BOUND = false;
/** @type {any} */
let COLAB_TL_RAF = 0;
/** @type {string | null} */
let COLAB_TL_PENDING_PID = null;
let COLAB_TL_FETCH_SEQ = 0;
let COLAB_TL_HID_AT = 0;

/** @param {boolean} [keepView] */
function colabTimelineEndDrag(keepView = true) {
  void keepView;
  COLAB_TL_PZ?.cancel();
  COLAB_TL_DRAG = null;
}

/** @param {string} pid */
function colabTimelineClearPool(pid) {
  if (!pid) return;
  if (COLAB_TL_DRAG?.pid === pid) colabTimelineEndDrag(false);
  delete COLAB_TL_VIEW[pid];
  delete COLAB_TL_MODE[pid];
  delete COLAB_TL_FIT_W[pid];
  delete COLAB_TL_HIST[pid];
  delete COLAB_TL_GEOM[pid];
  if (COLAB_TL_PENDING_PID === pid) COLAB_TL_PENDING_PID = null;
  if (typeof etagClear === "function") {
    for (const d of COLAB_TL_DAYS_STEPS) etagClear(`ctl:${pid}:${d}`);
  }
}

function colabTimelineClearAll() {
  colabTimelineEndDrag(false);
  if (COLAB_TL_RAF && typeof cancelAnimationFrame === "function") cancelAnimationFrame(COLAB_TL_RAF);
  COLAB_TL_RAF = 0;
  COLAB_TL_PENDING_PID = null;
  COLAB_TL_LAST_PID = null;
  const pids = new Set([...Object.keys(COLAB_TL_VIEW), ...Object.keys(COLAB_TL_MODE), ...Object.keys(COLAB_TL_FIT_W), ...Object.keys(COLAB_TL_HIST), ...Object.keys(COLAB_TL_GEOM)]);
  for (const pid of pids) colabTimelineClearPool(pid);
}

function colabTimelineResetErrs() {
  for (const st of Object.values(COLAB_TL_HIST)) {
    st.failedDays = null;
    st.failedAt = 0;
    st.failedGen = null;
  }
}

/** @param {any} p @param {number} now */
function colabTimelineBaseTl(p, now) {
  const raw = p?.timeline;
  if (raw && typeof raw === "object") return raw;
  return {now, win_start: now - 86400, win_end: now, days: 1, truncated: false, lanes: [], items: []};
}

/** @param {any} baseTl */
function colabTimelineBaseDays(baseTl) {
  const d = Number(baseTl?.days);
  return Number.isFinite(d) && d >= 1 ? Math.floor(d) : 1;
}

/** @param {string | null | undefined} pid @returns {"near" | "day" | "week" | "all"} */
function colabTimelineMode(pid) {
  const m = pid ? COLAB_TL_MODE[pid] : null;
  return m && TL_WIN[m] ? m : "near";
}

/** 计算 Colab 池时间线「近景」窗口（复用 common.js 的 tlFitRange，不污染全局 TL.fw；不含热卡收尾红线以免长截止线拉宽短任务视口）。
 * 无在跑/排队时优先包住近 6h 内完成的任务（总宽保持 < 24h），完全空池回落 6h 窗口。
 * @param {any} tl
 * @param {number} tlNow
 * @param {string} [pid]
 */
function colabTimelineNearRange(tl, tlNow, pid) {
  const items = Array.isArray(tl?.items) ? tl.items : [];
  /** @type {Array<[number | null, number | null, boolean]>} */
  const xs = [];
  for (const it of items) {
    if (!it || (it.kind !== "running" && it.kind !== "queued")) continue;
    const s = tlNum(it.start_ts);
    const rawE = tlNum(it.end_ts);
    const e = rawE != null && s != null ? Math.max(s, rawE) : rawE;
    if (e != null) xs.push([s, e, true]);
  }
  const prevW = pid ? (COLAB_TL_FIT_W[pid] || 0) : 0;
  const fit = tlFitRange(tlNow, xs, prevW, {emptyW: COLAB_TL_NEAR_EMPTY_W});
  if (pid) COLAB_TL_FIT_W[pid] = fit.w;
  if (fit.hasLive) return {t0: fit.t0, t1: fit.t1};
  let earliestRecent = null;
  for (const it of items) {
    if (!it || (it.kind !== "done" && it.kind !== "failed")) continue;
    const s = tlNum(it.start_ts);
    const e = tlNum(it.end_ts);
    const endTs = e != null && s != null ? Math.max(s, e) : (e ?? s);
    if (endTs == null || endTs <= tlNow - COLAB_TL_NEAR_EMPTY_W || endTs > tlNow + 60) continue;
    const startTs = s != null ? Math.min(s, endTs) : endTs;
    if (earliestRecent == null || startTs < earliestRecent) earliestRecent = startTs;
  }
  if (earliestRecent != null) {
    const needLeft = Math.max(TL_FIT.now * COLAB_TL_NEAR_EMPTY_W, Math.min(6 * 3600, tlNow - earliestRecent + 1800));
    const needW = needLeft / TL_FIT.now;
    const W = TL_FIT.lad.find(w => w >= needW && w < COLAB_TL_DEF_SPAN) || (20 * 3600);
    return {t0: tlNow - TL_FIT.now * W, t1: tlNow + (1 - TL_FIT.now) * W};
  }
  return {t0: fit.t0, t1: fit.t1};
}

/** 计算 Colab 池时间线「24 小时」窗口（沿用含近期预测与收尾红线的 24h 口径）。
 * @param {any} tl @param {number} now
 */
function colabTimelineDayRange(tl, now) {
  const tlNow = tlNum(tl?.now) ?? now;
  let futureEnd = tlNow;
  const lanes = Array.isArray(tl?.lanes) ? tl.lanes : [];
  const items = Array.isArray(tl?.items) ? tl.items : [];
  for (const l of lanes) {
    const dl = tlNum(l?.card_deadline);
    if (dl != null && dl > futureEnd) futureEnd = dl;
  }
  for (const it of items) {
    if (!it || (it.kind !== "queued" && it.kind !== "running")) continue;
    const e = tlNum(it.end_ts);
    if (e != null && e > futureEnd) futureEnd = e;
  }
  const right = futureEnd > tlNow
    ? Math.max(COLAB_TL_FUTURE_MIN, Math.min(COLAB_TL_FUTURE_MAX, futureEnd - tlNow + COLAB_TL_FUTURE_PAD))
    : COLAB_TL_FUTURE_MIN;
  const left = COLAB_TL_DEF_SPAN - right;
  return {t0: tlNow - left, t1: tlNow + right};
}

/** 计算 Colab 池时间线「全部」窗口（覆盖已加载历史最早记录至当前/最晚预测；空池落回紧凑 6h 窗口）。
 * @param {any} tl @param {number} tlNow
 */
function colabTimelineAllRange(tl, tlNow) {
  const lanes = Array.isArray(tl?.lanes) ? tl.lanes : [];
  const items = Array.isArray(tl?.items) ? tl.items : [];
  const starts = [];
  const ends = [];
  for (const it of items) {
    if (!it) continue;
    const s = tlNum(it.start_ts);
    const e = tlNum(it.end_ts);
    if (s != null) { starts.push(s); ends.push(e != null ? Math.max(s, e) : s); }
    else if (e != null) { starts.push(e); ends.push(e); }
  }
  for (const l of lanes) {
    const dl = tlNum(l?.card_deadline);
    if (dl != null) ends.push(dl);
  }
  const [s, e] = tlSpan(starts, ends);
  if (s == null && e == null) {
    const fit = tlFitRange(tlNow, [], 0, {emptyW: COLAB_TL_NEAR_EMPTY_W});
    return {t0: fit.t0, t1: fit.t1};
  }
  const rawT0 = Math.min(tlNow - TL_MIN, s ?? tlNow);
  const rawT1 = Math.max(tlNow + TL_MIN, e ?? tlNow);
  const pad = Math.max(600, (rawT1 - rawT0) * 0.02);
  return {
    t0: Math.max(tlNow - TL_MAX, rawT0 - pad),
    t1: Math.min(tlNow + TL_MAX_FUTURE, rawT1 + pad),
  };
}

/** @param {any} tl @param {number} tlNow @param {"near" | "day" | "week" | "all"} mode @param {string} [pid] */
function colabTimelinePresetRange(tl, tlNow, mode, pid) {
  if (mode === "day") return colabTimelineDayRange(tl, tlNow);
  if (mode === "week") {
    const [b, a] = TL_WIN.week;
    return {t0: tlNow + b * 3600, t1: tlNow + a * 3600};
  }
  if (mode === "all") return colabTimelineAllRange(tl, tlNow);
  return colabTimelineNearRange(tl, tlNow, pid);
}

/** @param {string} pid @param {number} t0 @param {number} t1 @param {number} now */
function colabTimelineSetView(pid, t0, t1, now) {
  if (!pid) return null;
  const v = tlClampViewRange(t0, t1, now);
  if (!v) return null;
  COLAB_TL_VIEW[pid] = {a: v.a, b: v.b};
  return {t0: v.t0, t1: v.t1, custom: true, now};
}

/** @param {number} t0 @param {number} now @param {number} baseDays */
function colabTimelineNeedDays(t0, now, baseDays) {
  const backDays = Math.max(0, (now - t0) / 86400);
  if (backDays <= baseDays + 0.01) return baseDays;
  for (const tier of COLAB_TL_DAYS_STEPS) {
    if (backDays <= tier) return tier;
  }
  return COLAB_TL_MAX_DAYS;
}

/** @param {any} p @param {number} now */
function colabTimelineSource(p, now) {
  const pid = p?.pool_id || "";
  const baseTl = colabTimelineBaseTl(p, now);
  const baseDays = colabTimelineBaseDays(baseTl);
  const tlNow = tlNum(baseTl?.now) ?? now;
  const mode = colabTimelineMode(pid);
  const v = pid ? COLAB_TL_VIEW[pid] : null;
  const hasView = !!(v && Number.isFinite(v.a) && Number.isFinite(v.b) && v.b > v.a);
  const st = pid ? COLAB_TL_HIST[pid] : null;
  let roughNeedDays = baseDays;
  if (hasView) {
    roughNeedDays = colabTimelineNeedDays(tlNow + v.a, tlNow, baseDays);
  } else if (mode === "all") {
    roughNeedDays = COLAB_TL_MAX_DAYS;
  } else if (TL_WIN[mode]?.[0] != null) {
    roughNeedDays = colabTimelineNeedDays(tlNow + TL_WIN[mode][0] * 3600, tlNow, baseDays);
  }
  const useHist = !!(st?.data && roughNeedDays > baseDays && st.loadedDays > baseDays);
  const tl = useHist ? st.data : baseTl;
  const range = hasView
    ? {t0: tlNow + v.a, t1: tlNow + v.b, custom: true, now: tlNow}
    : {...colabTimelinePresetRange(tl, tlNow, mode, pid), custom: false, now: tlNow};
  const needDays = hasView
    ? roughNeedDays
    : mode === "all"
      ? COLAB_TL_MAX_DAYS
      : Math.max(roughNeedDays, colabTimelineNeedDays(range.t0, tlNow, baseDays));
  return {tl, baseTl, baseDays, needDays, st, useHist, range, mode};
}

/** @param {any} p @param {number} needDays @param {boolean} [force] */
function ensureColabTimeline(p, needDays, force = false) {
  const pid = p?.pool_id || "";
  if (!LIVE || !pid) return;
  const baseDays = colabTimelineBaseDays(p?.timeline);
  if (!force && needDays <= baseDays) return;
  const tier = COLAB_TL_DAYS_STEPS.find(d => d >= needDays) || COLAB_TL_MAX_DAYS;
  const gen = D?.generated ?? null;
  const nowMs = Date.now();
  let st = COLAB_TL_HIST[pid];
  if (!st) {
    st = COLAB_TL_HIST[pid] = {
      data: null, loadedDays: 0, reqDays: 0, busy: false, err: null, req: 0,
      snapGen: null, loadedGen: null, at: 0,
      failedDays: null, failedAt: 0, failedGen: null, scope: "",
    };
  }
  if (!force) {
    if (st.busy && st.reqDays >= tier && st.snapGen === gen) return;
    if (st.data && st.loadedDays >= tier && st.snapGen === gen) return;
    if (st.failedDays === tier && st.failedGen === gen && nowMs - st.failedAt < 15000) return;
  }
  const sc = viewScope(), etagKey = `ctl:${sc}:${pid}:${tier}`;
  if (force || !st.data || st.loadedDays !== tier || st.scope !== sc) etagClear(etagKey);
  const req = ++COLAB_TL_FETCH_SEQ;
  st.req = req;
  st.reqDays = tier;
  st.scope = sc;
  st.busy = true;
  st.err = null;
  st.snapGen = gen;
  const prevData = st.data;
  const prevLoaded = st.loadedDays;
  const prevLoadedGen = st.loadedGen;
  const url = withScope(`${colabPoolApi(pid, "/timeline")}?days=${encodeURIComponent(String(tier))}`, sc);
  etagFetch(url, etagKey, {retry: true}).then(res => {
    if (COLAB_TL_HIST[pid] !== st || st.req !== req || !colabPoolVisible(pid)) return;
    st.busy = false;
    st.err = null;
    st.failedDays = null;
    st.failedAt = 0;
    st.failedGen = null;
    st.at = Date.now();
    if (res.notModified && prevData && prevLoaded === tier) {
      st.data = prevData;
      st.loadedDays = prevLoaded;
      st.loadedGen = prevLoadedGen;
    } else if (res.body && typeof res.body === "object") {
      st.data = res.body;
      st.loadedDays = tier;
      st.loadedGen = gen;
    }
    colabTimelineRefreshDom(pid);
  }).catch(e => {
    if (COLAB_TL_HIST[pid] !== st || st.req !== req) return;
    const msg = String(e?.message || e || "");
    if (/\b403\b/.test(msg)) {
      colabTimelineClearPool(pid);
      if (route().kind === "colab") render(false);
      return;
    }
    st.busy = false;
    st.failedDays = tier;
    st.failedAt = Date.now();
    st.failedGen = gen;
    st.err = colabFriendlyErr(msg, t("colab.tl_hist_err"));
    colabTimelineRefreshDom(pid);
  });
}

/** @param {string} attr @param {string} pid */
function colabTimelineFindEl(attr, pid) {
  if (typeof document === "undefined" || !pid) return null;
  const list = document.querySelectorAll?.(`[${attr}]`);
  if (!list) return null;
  for (const el of list) {
    if (el?.getAttribute?.(attr) === pid) return el;
  }
  return null;
}

/** @param {string} pid */
function colabTimelineRefreshDom(pid) {
  if (route().kind !== "colab") return;
  const sec = colabTimelineFindEl("data-colab-timeline", pid);
  if (!sec) { render(false); return; }
  const p = colabPoolsList().find(x => x && x.pool_id === pid);
  if (!p) { render(false); return; }
  /** @type {Map<string, any>} */
  const hostsById = new Map();
  for (const h of D?.hosts || []) hostsById.set(h.id, h);
  const now = D?.generated || Date.now() / 1000;
  const parts = colabTimelineParts(p, hostsById, now, colabTimelineWidth(pid));
  const scroll = colabTimelineFindEl("data-colab-tl-scroll", pid);
  if (scroll) {
    scroll.innerHTML = parts.canvasHtml;
    scroll.setAttribute?.("data-tl-w", String(parts.width));
  }
  const statusEl = sec.querySelector?.("[data-colab-tl-status]");
  if (statusEl) statusEl.innerHTML = parts.statusHtml;
  const ctrlEl = sec.querySelector?.("[data-colab-tl-ctrl]");
  if (ctrlEl) ctrlEl.innerHTML = parts.ctrlHtml;
  const legEl = sec.querySelector?.("[data-colab-tl-leg]");
  if (legEl) legEl.innerHTML = parts.legHtml;
}

/** @param {string} pid */
function colabTimelineFlush(pid) {
  if (COLAB_TL_RAF && typeof cancelAnimationFrame === "function") cancelAnimationFrame(COLAB_TL_RAF);
  COLAB_TL_RAF = 0;
  COLAB_TL_PENDING_PID = null;
  if (!pid) return;
  colabTimelineRefreshDom(pid);
}

/** @param {string} pid */
function colabTimelineReqFrame(pid) {
  COLAB_TL_PENDING_PID = pid;
  if (typeof requestAnimationFrame === "function" && !document?.hidden) {
    if (COLAB_TL_RAF) return;
    COLAB_TL_RAF = requestAnimationFrame(() => {
      COLAB_TL_RAF = 0;
      const next = COLAB_TL_PENDING_PID;
      COLAB_TL_PENDING_PID = null;
      if (next) colabTimelineRefreshDom(next);
    });
    return;
  }
  colabTimelineFlush(pid);
}

/** @param {string | null | undefined} pid @param {string | null | undefined} mode */
function colabTimelineSetMode(pid, mode) {
  if (!pid || !mode || !TL_WIN[mode]) return;
  COLAB_TL_MODE[pid] = /** @type {"near" | "day" | "week" | "all"} */ (mode);
  delete COLAB_TL_VIEW[pid];
  if (mode === "near") delete COLAB_TL_FIT_W[pid];
  colabTimelineFlush(pid);
}

/** @param {string | null | undefined} pid */
function colabTimelineReset(pid) {
  if (!pid) return;
  COLAB_TL_MODE[pid] = "near";
  delete COLAB_TL_VIEW[pid];
  delete COLAB_TL_FIT_W[pid];
  colabTimelineFlush(pid);
}

/** @param {string | null | undefined} pid */
function colabTimelineRetry(pid) {
  if (!pid) return;
  const p = colabPoolsList().find(x => x && x.pool_id === pid);
  if (!p) return;
  const now = D?.generated || Date.now() / 1000;
  const {needDays} = colabTimelineSource(p, now);
  ensureColabTimeline(p, needDays, true);
  colabTimelineFlush(pid);
}

/** 绑定全局一次性的 Colab 时间线拖拽平移、双指横滑/捏合、⌘/Ctrl 滚轮与双击缩放事件（复用 common.js 的 tlBindPanZoom）。 */
function colabTimelineBind() {
  if (COLAB_TL_BOUND || typeof document === "undefined" || !document.addEventListener) return;
  COLAB_TL_BOUND = true;
  COLAB_TL_PZ = tlBindPanZoom(document, {
    boxSelector: "[data-colab-tl-scroll]",
    ignoreDown: ".colab-tl-lane-link, a, button, [data-colab-tl-now], [data-colab-tl-retry]",
    ignoreDbl: ".colab-tl-lane-link, a, button, [data-tl-item], [data-colab-tl-now], [data-colab-tl-retry]",
    resetSwOnDown: true,
    getCtx: box => {
      const pid = box?.getAttribute?.("data-colab-tl-scroll");
      const geom = pid ? COLAB_TL_GEOM[pid] : null;
      if (!pid || !geom || geom.PW <= 0) return null;
      const p = colabPoolsList().find(x => x && x.pool_id === pid);
      if (!p) return null;
      const now = D?.generated || Date.now() / 1000;
      const {range} = colabTimelineSource(p, now);
      return {id: pid, geom, range};
    },
    onDragChange: dr => { COLAB_TL_DRAG = dr ? {pid: dr.ctx.id, ...dr} : null; },
    onView: (ctx, next, mode) => {
      colabTimelineSetView(ctx.id, next.t0, next.t1, ctx.range.now);
      if (mode === "drag") colabTimelineReqFrame(ctx.id);
      else colabTimelineFlush(ctx.id);
    },
    onEnd: (ctx, moved) => { if (moved) colabTimelineFlush(ctx.id); },
  });
  document.addEventListener("click", e => {
    const target = /** @type {any} */ (e.target);
    if (!target?.closest) return;
    const winBtn = target.closest("[data-colab-tl-win]");
    if (winBtn) {
      e.preventDefault?.();
      e.stopPropagation?.();
      const mode = winBtn.getAttribute?.("data-colab-tl-win") || winBtn.dataset?.colabTlWin;
      const pid = winBtn.getAttribute?.("data-colab-tl-pid") || winBtn.dataset?.colabTlPid
        || winBtn.closest?.("[data-colab-timeline]")?.getAttribute?.("data-colab-timeline");
      colabTimelineSetMode(pid, mode);
      return;
    }
    const nowBtn = target.closest("[data-colab-tl-now]");
    if (nowBtn) {
      e.preventDefault?.();
      e.stopPropagation?.();
      colabTimelineReset(nowBtn.getAttribute?.("data-colab-tl-now") || nowBtn.dataset?.colabTlNow);
      return;
    }
    const retryBtn = target.closest("[data-colab-tl-retry]");
    if (retryBtn) {
      e.preventDefault?.();
      e.stopPropagation?.();
      colabTimelineRetry(retryBtn.getAttribute?.("data-colab-tl-retry") || retryBtn.dataset?.colabTlRetry);
    }
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) { COLAB_TL_HID_AT = Date.now(); return; }
    const hidAt = COLAB_TL_HID_AT;
    COLAB_TL_HID_AT = 0;
    if (hidAt && Date.now() - hidAt >= TL_AWAY_MS) {
      const pids = Object.keys(COLAB_TL_VIEW);
      if (pids.length) {
        for (const pid of pids) delete COLAB_TL_VIEW[pid];
        if (route().kind === "colab") render(false);
      }
    }
  });
}

/** @param {any} it @param {string} rowKey @param {number} now */
function colabTimelineItemToTask(it, rowKey, now) {
  const kind = String(it?.kind || "done");
  const isQueued = kind === "queued";
  const isRun = kind === "running";
  const isDone = !isQueued && !isRun;
  // queued 使用 pool_plan 语义以直接复用首页时间线虚线推演样式
  const state = isQueued ? "pool_plan" : isRun ? "running" : kind === "failed" ? "failed" : "done";
  const rawStart = tlNum(it?.start_ts);
  const rawEnd = tlNum(it?.end_ts);
  const start = rawStart;
  const end = rawEnd != null && rawStart != null ? Math.max(rawStart, rawEnd) : rawEnd;
  const redacted = !!it?.redacted;
  const owner = String(it?.owner || "").trim();
  const project = redacted ? null : (it?.project ? String(it.project) : null);
  const job = redacted ? "" : String(it?.job || "");
  const id = String(it?.id || `${kind}-${start ?? 0}-${end ?? 0}`);
  return makeTimelineTask({
    key: `${rowKey}\0${id}`,
    id,
    project,
    lane: rowKey,
    host: String(it?.lane_id || ""),
    name: job || owner,
    state,
    start: isQueued ? null : start,
    actualEnd: isDone ? end : null,
    estimatedEnd: isRun ? end : null,
    plannedStart: isQueued ? start : null,
    plannedEnd: isQueued ? end : null,
    source: "occ",
    generatedAt: now,
    item: {...it, kind, owner, project: redacted ? "" : String(it?.project || ""), job, redacted},
  });
}

/** @param {any} it */
function colabTimelineItemTitle(it) {
  if (it.redacted) {
    return it.owner ? t("colab.tl_redacted_who", {who: it.owner}) : t("colab.tl_redacted_job");
  }
  const parts = [];
  if (it.project) parts.push(it.project);
  if (it.job) parts.push(it.job);
  if (parts.length) return parts.join(" / ");
  return it.owner ? t("colab.tl_redacted_who", {who: it.owner}) : t("colab.tl_untitled_job");
}

/** @param {any} it */
function colabTimelineBarLabel(it) {
  if (it.redacted) return it.owner || t("colab.tl_redacted_short");
  return it.job || it.project || it.owner || t("colab.tl_untitled_short");
}

/** @param {any} it @param {string} laneAccel */
function colabTimelineItemTip(it, laneAccel) {
  const kindKey = ["done", "failed", "running", "queued"].includes(it.kind) ? it.kind : "done";
  const lines = [colabTimelineItemTitle(it)];
  const meta = [t(`colab.tl_kind_${kindKey}`)];
  if (it.owner) meta.push(t("colab.tl_tip_owner", {who: it.owner}));
  const accel = String(it.accel || laneAccel || "").trim();
  if (accel) meta.push(accel);
  lines.push(meta.join(" · "));
  const sTs = tlNum(it.start_ts), rawEnd = tlNum(it.end_ts);
  if (sTs != null && rawEnd != null) {
    const eTs = Math.max(sTs, rawEnd);
    lines.push(t("colab.tl_tip_span", {t0: ts(sTs), t1: ts(eTs), dur: dur(eTs - sTs)}));
  } else if (sTs != null) {
    lines.push(ts(sTs));
  }
  if (!it.redacted) {
    const sw = tlNum(it.est_switch_ts);
    if (sw != null) lines.push(t("colab.tl_switch_tip", {ts: ts(sw)}));
    if (it.over_budget) lines.push(t("colab.tl_over_budget_tip"));
  }
  return lines.join("\n");
}

/** @param {any} lane @param {any} hostObj @param {number} vIdx */
function colabTimelineLaneLabel(lane, hostObj, vIdx) {
  const raw = String(lane?.label || lane?.host_id || "").trim();
  if (lane?.is_virtual || !lane?.host_id) {
    if (!raw || /^\u9884\u8ba1\u69fd\u4f4d\s*\d+$/.test(raw) || /^planned\s+slot\s*\d+$/i.test(raw)) {
      const m = raw.match(/(\d+)$/);
      return t("colab.tl_virtual_slot", {n: m ? Number(m[1]) : vIdx});
    }
    return raw;
  }
  if (hostObj && (!raw || raw === lane.host_id)) return hostShort(hostObj);
  return raw || lane.host_id;
}

/** @param {string} pid */
function colabTimelineWidth(pid) {
  if (typeof document === "undefined" || !pid) return COLAB_TL_DEFAULT_W;
  const el = colabTimelineFindEl("data-colab-tl-scroll", pid);
  if (!el) return COLAB_TL_DEFAULT_W;
  const cw = typeof el.clientWidth === "number" ? Math.round(el.clientWidth) : 0;
  if (cw <= 0) return COLAB_TL_DEFAULT_W;
  return cw < COLAB_TL_MIN_W ? COLAB_TL_MIN_W : Math.min(1200, cw);
}

/** @param {any} task @param {number} tlNow */
function colabTimelineTaskBounds(task, tlNow) {
  if (task.state === "pool_plan") return [task.plannedStart, task.plannedEnd];
  if (task.state === "running") return [task.start, task.estimatedEnd ?? tlNow];
  return [task.start, task.actualEnd ?? task.start];
}

/** 构造 Colab 池内时间线 SVG（完全复用 common.js 公共几何与绘制原语，支持任意视口与裁剪）。
 * @param {any} p
 * @param {any} tl
 * @param {Map<string, any>} hostsById
 * @param {number} now
 * @param {number} targetW
 * @param {{t0: number, t1: number, custom?: boolean, now?: number}} [range]
 */
function colabTimelineSvgHtml(p, tl, hostsById, now, targetW, range) {
  const lanesIn = Array.isArray(tl?.lanes) ? tl.lanes : [];
  const itemsIn = Array.isArray(tl?.items) ? tl.items : [];
  const tlNow = range?.now ?? (tlNum(tl?.now) ?? now);
  const effRange = range || colabTimelineNearRange(tl, tlNow, p?.pool_id || "");
  const winStart = effRange.t0;
  const winEnd = effRange.t1 > effRange.t0 ? effRange.t1 : effRange.t0 + TL_MIN;
  const W = Math.max(COLAB_TL_MIN_W, Math.min(1200, Math.round(targetW || COLAB_TL_DEFAULT_W)));
  const xnarrow = W < 440;
  const narrow = W < 680;
  const L = xnarrow ? 96 : narrow ? 120 : 152;
  const R = xnarrow ? 8 : narrow ? 12 : 16;
  const PW = Math.max(160, W - L - R);
  if (p?.pool_id) COLAB_TL_GEOM[p.pool_id] = {L, PW, W, t0: winStart, t1: winEnd};
  const X = tVal => L + PW * (tVal - winStart) / (winEnd - winStart);
  const cl = tVal => Math.max(L, Math.min(L + PW, X(tVal)));
  const winVis = (a, b) => a != null && b != null && (b > winStart && a < winEnd || (a === b && a >= winStart && a <= winEnd));
  /** @type {Set<string>} */
  const seen = new Set();
  const c = {t0: winStart, t1: winEnd, vt0: winStart, vt1: winEnd, W, L, R, PW, narrow, X, cl, win: winVis, vwin: winVis, seen};

  // 成员颜色顺序与上方 colabMemberSec / colabHistUsageSvg 严格一致
  /** @type {Map<string, number>} */
  const memIdx = new Map();
  const statList = Array.isArray(p?.member_stats) && p.member_stats.length
    ? p.member_stats
    : (Array.isArray(p?.members) ? p.members.map(u => ({user: u})) : []);
  statList.forEach((m, i) => {
    const low = String(m?.user || "").toLowerCase();
    if (low && !memIdx.has(low)) memIdx.set(low, i);
  });

  // 按 lane_id 分组并兜底补齐只出现在 items 中的轨道
  /** @type {any[]} */
  const lanes = lanesIn.filter(Boolean).map(l => ({...l}));
  /** @type {Map<string, any>} */
  const laneMap = new Map();
  for (const l of lanes) if (l.id != null) laneMap.set(String(l.id), l);
  /** @type {Map<string, any[]>} */
  const byLane = new Map();
  for (const raw of itemsIn) {
    if (!raw || typeof raw !== "object") continue;
    const lid = String(raw.lane_id ?? "");
    if (!lid) continue;
    if (!laneMap.has(lid)) {
      const fb = {id: lid, host_id: "", label: "", accel: raw.accel || "", state: raw.kind === "running" ? "running" : "planned", card_deadline: null, is_virtual: true};
      lanes.push(fb);
      laneMap.set(lid, fb);
    }
    let arr = byLane.get(lid);
    if (!arr) byLane.set(lid, arr = []);
    arr.push(colabTimelineItemToTask(raw, `colab:${p.pool_id}:${lid}`, tlNow));
  }

  // 先固定虚拟槽位编号，再按视口裁剪空轨与视口外任务，避免拖动时槽位序号跳动
  let vSeq = 0;
  const nowVisible = tlNow >= winStart && tlNow <= winEnd;
  let totalVisTasks = 0;
  const rows = [];
  for (let i = 0; i < lanes.length; i++) {
    const lane = lanes[i];
    const lid = String(lane.id ?? `lane-${i}`);
    const isVirt = !!lane.is_virtual || !lane.host_id;
    if (isVirt) vSeq += 1;
    const allTasks = byLane.get(lid) || [];
    const visTasks = allTasks.filter(task => {
      const [a, b] = colabTimelineTaskBounds(task, tlNow);
      return winVis(a, b);
    });
    const dl = tlNum(lane.card_deadline);
    const dlVisible = dl != null && dl >= winStart && dl <= winEnd;
    const liveLane = !isVirt && (lane.state === "running" || lane.state === "idle") && nowVisible;
    if (!visTasks.length && !liveLane && !dlVisible) continue;
    totalVisTasks += visTasks.length;
    const nTracks = visTasks.length ? tlPack(visTasks, {keyOf: x => x.key}) : 1;
    const lay = tlRowLayout(nTracks, COLAB_TL_LAY);
    const hostObj = !isVirt && hostsById ? hostsById.get(lane.host_id) : null;
    rows.push({lane, lid, tasks: visTasks, lay, isVirt, hostObj, vIdx: vSeq});
  }

  const top = 18;
  const rowGap = 4;
  let curY = top;
  const ys = [];
  if (rows.length) {
    for (let i = 0; i < rows.length; i++) {
      if (i > 0) curY += rowGap;
      ys.push(curY);
      curY += rows[i].lay.h;
    }
  } else {
    curY = top + TL_EMPTY_H;
  }
  const plotBottom = curY + 4;
  const H = plotBottom + 18;

  // 时间刻度复用 tlTicks
  const tickGap = xnarrow ? 64 : 84;
  const tk = tlTicks(winStart, winEnd, Math.min(9, Math.max(3, Math.floor(PW / tickGap))));
  let ax = "";
  for (const tv of tk.out) {
    const x = X(tv);
    const d = new Date(tv * 1000);
    const mid = !d.getHours() && !d.getMinutes();
    const lbl = mid || tk.st >= 1440 ? tsMD(tv) : tsHM(tv);
    const fill = mid && tk.st < 1440 ? "fill:var(--fg)" : "";
    ax += `<line x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${top - 2}" y2="${plotBottom}" stroke="var(--line)"/>`
      + `<text class="tl-tick tl-tick-bot" x="${x.toFixed(1)}" y="${H - 4}" text-anchor="middle" style="${fill}">${esc(lbl)}</text>`;
  }

  let labs = "", plots = "", deadlines = "";
  let hasMine = false, hasSwitch = false, hasOver = false;
  rows.forEach((row, i) => {
    const {lane, lid, tasks, lay, isVirt, hostObj, vIdx} = row;
    const y = ys[i], h = lay.h;
    const dispLabel = colabTimelineLaneLabel(lane, hostObj, vIdx);
    const stCode = ["running", "idle", "planned", "ended"].includes(lane.state) ? lane.state : (isVirt ? "planned" : "ended");
    const stLbl = t(`colab.tl_lane_${stCode}`);
    const isEnded = stCode === "ended";
    const accel = String(lane.accel || "").trim();
    const canDrill = !isVirt && !!lane.host_id && !!hostObj;
    const dl = tlNum(lane.card_deadline);
    const tipLines = [accel ? t("colab.tl_lane_tip", {label: dispLabel, accel, state: stLbl}) : t("colab.tl_lane_tip_no_accel", {label: dispLabel, state: stLbl})];
    if (dl != null) tipLines.push(t("colab.tl_lane_tip_deadline", {ts: ts(dl)}));
    if (canDrill) tipLines.push(t("colab.tl_lane_tip_open"));
    const laneTip = tipLines.join("\n");

    const bgCls = i % 2 ? "colab-tl-rbg alt" : "colab-tl-rbg";
    labs += `<rect class="${bgCls}" x="0" y="${y}" width="${W}" height="${h}" rx="4"/>`;
    const nameFit = fit(dispLabel, Math.max(32, L - 22));
    const pillText = accel ? fit(accel, Math.max(20, xnarrow ? 34 : narrow ? 38 : 48)) : "";
    const pillW = pillText ? Math.max(22, Math.ceil(textW(pillText) + 9)) : 0;
    const showStLbl = !xnarrow || !pillText || (17 + pillW + 5 + textW(stLbl) <= L - 4);
    const l1Y = y + h / 2 - 3.5;
    const l2Y = y + h / 2 + 10.5;
    const dotHtml = isEnded
      ? `<circle class="colab-tl-dot is-ended" cx="9" cy="${l1Y - 3.2}" r="2.8" fill="none" stroke="var(--muted)" stroke-width="1.2" opacity=".75"/>`
      : `<circle class="colab-tl-dot" cx="9" cy="${l1Y - 3.2}" r="3" fill="${stCode === "running" ? "var(--accent)" : stCode === "idle" ? "var(--ok)" : "var(--muted)"}"/>`;
    const laneInner = dotHtml
      + `<text class="colab-tl-row-nm" x="17" y="${l1Y}">${esc(nameFit)}</text>`
      + (pillText
        ? `<rect class="colab-tl-accel-bg" x="17" y="${l2Y - 9.5}" width="${pillW}" height="12.5" rx="3"/>`
          + `<text class="colab-tl-accel" x="${17 + pillW / 2}" y="${l2Y}">${esc(pillText)}</text>`
        : "")
      + (showStLbl ? `<text class="colab-tl-lstate" x="${pillText ? 17 + pillW + 5 : 17}" y="${l2Y}">${esc(stLbl)}</text>` : "");
    const endCls = isEnded ? " is-ended" : "";
    if (canDrill) {
      const dh = DH.host(lane.host_id);
      labs += `<a class="colab-tl-lane-link${endCls}" href="${esc(dh)}" data-drw="${esc(dh)}" data-tl-lane-state="${stCode}" aria-label="${esc(t("colab.rack_open_host_aria", {label: dispLabel}))}" ${tip(laneTip)}>${laneInner}</a>`;
    } else {
      labs += `<g class="colab-tl-lane-lbl${endCls}" data-colab-tl-lane="${esc(lid)}" data-tl-lane-state="${stCode}" ${tip(laneTip)}>${laneInner}</g>`;
    }

    // 轨道中线
    plots += `<line x1="${L}" x2="${L + PW}" y1="${y + h / 2}" y2="${y + h / 2}" stroke="var(--line)" stroke-opacity=".75"/>`;

    // 复用 tlBuildRowLayout 输出子轨几何与碰撞聚合
    const rowLay = tlBuildRowLayout({rowKey: `colab:${p.pool_id}:${lid}`, tasks, y, h, layout: lay, c, now: tlNow});
    for (const bar of rowLay.bars) {
      if (bar.cluster) {
        const lines = bar.members.map(task => {
          const it = task.item || {};
          const sTs = tlNum(it.start_ts), eTs = tlNum(it.end_ts);
          const spanTxt = sTs != null && eTs != null ? `${tsHM(sTs)}–${tsHM(Math.max(sTs, eTs))}` : "—";
          if (!it.redacted) {
            if (tlNum(it.est_switch_ts) != null) hasSwitch = true;
            if (it.over_budget) hasOver = true;
          }
          if (it.is_mine) hasMine = true;
          return `${colabTimelineItemTitle(it)} · ${t(`colab.tl_kind_${it.kind || "done"}`)} · ${spanTxt}`;
        });
        plots += tlMoreBar(bar.x, bar.y, bar.width, bar.height, lines);
        continue;
      }
      const task = bar.item;
      const it = task.item || {};
      const st = task.state;
      const isMine = !!it.is_mine;
      if (isMine) hasMine = true;
      const anonHatch = !!it.redacted && !it.owner;
      const ownerLow = String(it.owner || "").toLowerCase();
      const memCol = it.owner
        ? poolMemColor(it.owner, memIdx.get(ownerLow) ?? 0)
        : (it.project ? color(it.project) : "var(--muted)");
      const barCol = st === "failed" ? "var(--bad)" : anonHatch ? "var(--muted)" : memCol;
      const rawFrac = st === "running" && bar.width > 0 ? (cl(tlNow) - bar.x) / bar.width : 0;
      const frac = Math.max(0, Math.min(1, Number.isFinite(rawFrac) ? rawFrac : 0));
      const over = !it.redacted && !!it.over_budget;
      const swTs = !it.redacted ? tlNum(it.est_switch_ts) : null;
      if (over) hasOver = true;
      if (swTs != null && swTs >= winStart && swTs <= winEnd) hasSwitch = true;
      const itemTip = colabTimelineItemTip(it, accel);
      const attrs = `class="colab-tl-bar" data-tl-item="${esc(it.id)}" data-tl-kind="${esc(it.kind)}"${it.redacted ? ' data-tl-redacted="1"' : ""}${over ? ` data-tl-over-budget="${esc(it.id)}"` : ""}${isMine ? ' data-tl-mine="1"' : ""} ${tip(itemTip)}`;
      plots += jobBar(st, false, bar.x, bar.y, bar.width, bar.height, barCol, frac, attrs, anonHatch, isMine);
      if (over) {
        plots += `<rect class="colab-tl-over" x="${bar.x.toFixed(1)}" y="${bar.y.toFixed(1)}" width="${bar.width.toFixed(1)}" height="${bar.height.toFixed(1)}" rx="3" fill="none" stroke="var(--bad)" stroke-width="1.5" stroke-dasharray="3 2" style="pointer-events:none"/>`;
      }
      if (bar.showLabel) {
        const padL = st === "failed" ? 6 : isMine ? 7 : 5;
        const padR = over ? 11 : 4;
        const stPre = !anonHatch && st === "failed" ? "✕ " : "";
        const txtCol = !anonHatch && st === "done" ? inkOn(barCol) : "var(--fg)";
        const rawLbl = colabTimelineBarLabel(it);
        const fitLbl = fit(rawLbl, Math.max(8, bar.width - padL - padR), stPre || true);
        plots += `<text class="colab-tl-blbl" x="${(bar.x + padL).toFixed(1)}" y="${(bar.y + bar.height / 2 + 3.5).toFixed(1)}" style="fill:${txtCol}">${esc(fitLbl)}</text>`;
      }
      if (over && bar.width >= 14) {
        const bx = bar.x + bar.width - 7, by = bar.y + bar.height / 2;
        plots += `<text class="colab-tl-over-ico" x="${bx.toFixed(1)}" y="${(by + 3.5).toFixed(1)}" text-anchor="middle" style="pointer-events:none">!</text>`;
      }
      if (swTs != null && swTs >= winStart && swTs <= winEnd) {
        const sx = cl(swTs), sy = bar.y + bar.height / 2;
        const swTip = t("colab.tl_switch_tip", {ts: ts(swTs)});
        plots += `<line class="colab-tl-switch-ln" x1="${sx.toFixed(1)}" x2="${sx.toFixed(1)}" y1="${(bar.y - 1.5).toFixed(1)}" y2="${(bar.y + bar.height + 1.5).toFixed(1)}" stroke="var(--warn)" stroke-width="1.5" style="pointer-events:none"/>`
          + `<polygon class="colab-tl-switch" data-tl-switch="${esc(it.id)}" points="${sx.toFixed(1)},${(sy - 4.2).toFixed(1)} ${(sx + 4.2).toFixed(1)},${sy.toFixed(1)} ${sx.toFixed(1)},${(sy + 4.2).toFixed(1)} ${(sx - 4.2).toFixed(1)},${sy.toFixed(1)}" fill="var(--warn)" stroke="var(--card)" stroke-width="1" ${tip(swTip)}/>`;
      }
    }

    // 对应轨道的收尾红线（复用 .tl-expiry / .tl-expiry-hit 视觉与交互语言）
    if (dl != null && dl >= winStart && dl <= winEnd) {
      const dx = X(dl);
      const dlTip = t("colab.tl_deadline_tip", {label: dispLabel, ts: ts(dl)});
      deadlines += `<line class="tl-expiry colab-tl-deadline" data-deadline-lane="${esc(lid)}" x1="${dx.toFixed(1)}" x2="${dx.toFixed(1)}" y1="${y}" y2="${y + h}" stroke="var(--bad)" stroke-dasharray="4 3" stroke-width="1.5"/>`
        + `<rect class="tl-expiry-hit" x="${(dx - 4).toFixed(1)}" y="${y}" width="8" height="${h}" fill="transparent" ${tip(dlTip)}/>`;
    }
  });

  // 当前时刻竖线
  let nowLine = "";
  if (nowVisible) {
    const nx = X(tlNow);
    const anchor = nx < L + 28 ? "start" : nx > L + PW - 28 ? "end" : "middle";
    nowLine = `<line class="colab-tl-now" x1="${nx.toFixed(1)}" x2="${nx.toFixed(1)}" y1="${top - 2}" y2="${plotBottom}" stroke="var(--bad)" stroke-width="1.5"/>`
      + `<text class="colab-tl-now-lbl" x="${nx.toFixed(1)}" y="11" text-anchor="${anchor}">${esc(t("common.tl_now"))}</text>`;
  }

  const clipId = `colab-tl-clip-${String(p.pool_id || "p").replace(/[^a-zA-Z0-9_-]/g, "_")}`;
  const svg = `<svg class="colab-tl-svg" viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="${esc(t("colab.tl_aria", {label: p.label || p.pool_id}))}">`
    + `${TL_DEFS}<defs><clipPath id="${clipId}"><rect x="${L}" y="0" width="${PW}" height="${H}"/></clipPath></defs>`
    + `${labs}${ax}<g clip-path="url(#${clipId})">${plots}${deadlines}</g>${nowLine}</svg>`;
  const emptyOverlay = !rows.length
    ? tlEmptyOverlayHtml(t("colab.tl_empty_hint"), L, R, W, {top: 18, bottom: 22, attrs: 'data-colab-tl-empty="1"'})
    : "";
  return {svg, emptyOverlay, width: W, hasMine, hasSwitch, hasOver, empty: !rows.length, hasTasks: totalVisTasks > 0};
}

/** 计算并组装 Colab 池内时间线的各局部 HTML（供首屏渲染、拖拽原地更新与 resize 共用唯一实现）。
 * @param {any} p
 * @param {Map<string, any>} hostsById
 * @param {number} now
 * @param {number} targetW
 */
function colabTimelineParts(p, hostsById, now, targetW) {
  const pid = p.pool_id;
  const src = colabTimelineSource(p, now);
  if (LIVE && src.needDays > src.baseDays) ensureColabTimeline(p, src.needDays);
  const st = COLAB_TL_HIST[pid] || null;
  const useHist = !!(st?.data && src.needDays > src.baseDays && st.loadedDays > src.baseDays);
  const tl = useHist ? st.data : src.baseTl;
  const rendered = colabTimelineSvgHtml(p, tl, hostsById, now, targetW, src.range);
  const legendItems = [
    [t("colab.tl_leg_running"), tlSw(jobBar("running", false, 0, 1, 22, 10, "var(--accent)", 0.5))],
    [t("colab.tl_leg_queued"), tlSw(jobBar("pool_plan", false, 0, 1, 22, 10, "var(--accent)"))],
    [t("colab.tl_leg_done"), tlSw(jobBar("done", false, 0, 1, 22, 10, "var(--accent)"))],
    [t("colab.tl_leg_failed"), tlSw(jobBar("failed", false, 0, 1, 22, 10, "var(--bad)"))],
    [t("colab.tl_leg_deadline"), tlSw('<line x1="6" x2="6" y1="0" y2="12" stroke="var(--bad)" stroke-dasharray="4 3" stroke-width="1.5"/>', 12)],
    [t("common.tl_now"), tlSw('<line x1="6" x2="6" y1="0" y2="12" stroke="var(--bad)" stroke-width="1.5"/>', 12)],
  ];
  if (rendered.hasMine) legendItems.push([t("colab.tl_leg_mine"), tlSw(jobBar("pool_plan", false, 0, 1, 22, 10, "var(--accent)", 0, "", false, true))]);
  if (rendered.hasSwitch) legendItems.push([t("colab.tl_leg_switch"), tlSw('<polygon points="6,1.5 10.5,6 6,10.5 1.5,6" fill="var(--warn)" stroke="var(--card)" stroke-width="1"/>', 12)]);
  if (rendered.hasOver) legendItems.push([t("colab.tl_leg_over_budget"), tlSw('<rect x="1" y="1" width="20" height="10" rx="2" fill="none" stroke="var(--bad)" stroke-width="1.5" stroke-dasharray="3 2"/>')]);
  const legHtml = legendItems.map(([lbl, sw]) => `<span>${sw}${esc(lbl)}</span>`).join("");
  const statusHtml = st?.busy
    ? `<span class="colab-tl-status sm mut" data-colab-tl-loading="${esc(pid)}">${esc(t("colab.tl_loading_hist"))}</span>`
    : st?.err && src.needDays > src.baseDays
      ? `<span class="colab-tl-status sm colab-tl-err" data-colab-tl-err="${esc(pid)}">${esc(st.err)} <button type="button" class="btn-lnk colab-tl-retry" data-colab-tl-retry="${esc(pid)}">${esc(t("colab.tl_retry"))}</button></span>`
      : tl?.truncated
        ? `<span class="colab-tl-status sm mut" data-colab-tl-truncated="1">${esc(t("colab.tl_truncated"))}</span>`
        : "";
  const segHtml = tlSegHtml(src.mode, src.range.custom, {
    cls: "colab-tl-seg",
    btnAttr: "data-colab-tl-win",
    extraAttr: `data-colab-tl-pid="${esc(pid)}"`,
    ariaLabel: t("colab.tl_win_aria"),
  });
  const ctrlHtml = (src.range.custom
    ? `<span class="sm mut nw hide-sm colab-tl-rng" data-colab-tl-rng="${esc(pid)}">${esc(ts(src.range.t0))} – ${esc(ts(src.range.t1))}</span>`
      + `<button type="button" class="btn mini-btn colab-tl-now-btn" data-colab-tl-now="${esc(pid)}">${esc(t("common.tl_back_now"))}</button>`
    : "") + segHtml;
  const inlineEmpty = !rendered.empty && !rendered.hasTasks
    ? `<div class="tl-empty-note sm mut" data-colab-tl-empty="1">${esc(t("colab.tl_empty_hint"))}</div>`
    : "";
  const canvasHtml = rendered.svg + rendered.emptyOverlay + inlineEmpty;
  return {canvasHtml, statusHtml, ctrlHtml, legHtml, width: rendered.width, range: src.range, needDays: src.needDays};
}

/** 窗口宽度变化或首帧挂载后原地刷新 Colab 时间线 SVG 至 1:1 原生像素宽度。 */
function colabTimelineResize() {
  if (typeof document === "undefined") return;
  colabTimelineBind();
  const boxes = document.querySelectorAll?.("[data-colab-tl-scroll]");
  if (!boxes || !boxes.length) return;
  /** @type {Map<string, any>} */
  const hostsById = new Map();
  for (const h of D?.hosts || []) hostsById.set(h.id, h);
  const pools = colabPoolsList();
  const now = D?.generated || Date.now() / 1000;
  for (const box of boxes) {
    const pid = box.getAttribute?.("data-colab-tl-scroll");
    if (!pid) continue;
    const cw = Math.round(box.clientWidth || 0);
    if (cw <= 0) continue;
    const nextW = cw < COLAB_TL_MIN_W ? COLAB_TL_MIN_W : Math.min(1200, cw);
    const prevW = Number(box.getAttribute?.("data-tl-w") || 0);
    if (Math.abs(nextW - prevW) < 24) continue;
    const p = pools.find(x => x && x.pool_id === pid);
    if (!p) continue;
    const parts = colabTimelineParts(p, hostsById, now, nextW);
    box.innerHTML = parts.canvasHtml;
    box.setAttribute("data-tl-w", String(parts.width));
  }
}

/** 渲染 Colab 池内可拖动时间线（正常池卡片常驻展示，默认近景并支持 近景 / 24 小时 / 7 天 / 全部 分段切换，空池保留画布与空态提示）。
 * @param {any} p
 * @param {Map<string, any>} hostsById
 * @param {number} [now]
 */
function colabTimelineSec(p, hostsById, now = (D?.generated || Date.now() / 1000)) {
  colabTimelineBind();
  const targetW = colabTimelineWidth(p.pool_id);
  const parts = colabTimelineParts(p, hostsById, now, targetW);
  return `<section class="colab-tl-sec" data-colab-timeline="${esc(p.pool_id)}">
    <div class="colab-tl-hd">
      <div class="colab-tl-hd-l"><span class="sub" style="margin:0">${esc(t("colab.tl_title"))}</span>${helpTip("colab_timeline")}<span class="colab-tl-stwrap" data-colab-tl-status="${esc(p.pool_id)}">${parts.statusHtml}</span></div>
      <div class="colab-tl-ctrl" data-colab-tl-ctrl="${esc(p.pool_id)}" role="group" aria-label="${esc(t("colab.tl_ctrl_aria"))}">${parts.ctrlHtml}</div>
    </div>
    <div class="colab-tl-scroll" data-colab-tl-scroll="${esc(p.pool_id)}" data-tl-w="${parts.width}">${parts.canvasHtml}</div>
    <div class="tlkey-l colab-tl-leg" data-colab-tl-leg="${esc(p.pool_id)}">${parts.legHtml}</div>
    <div class="colab-tl-ops sm mut">${esc(t("common.tl_ops_hint"))}</div>
  </section>`;
}

/**
 * 渲染 Colab 池排队与抢卡中区块（复用 waitingTable 并支持分页加载更多、本人最快开跑提示及置顶 / 取消 / 日志动作）。
 * @param {any} p
 * @param {Map<string, any>} hostsById
 * @param {number} [now]
 */
function colabQueueSec(p, hostsById, now = (D?.generated || Date.now() / 1000)) {
  const qv = colabQueueView(p);
  const items = qv.items;
  const total = qv.total;
  const etaInfo = colabMyQueueEtaInfo(p, now);
  const etaTipAttr = etaInfo?.tip ? ` ${tip(etaInfo.tip)}` : "";
  const etaChip = etaInfo
    ? `<span class="colab-q-myeta sm mut num"${etaTipAttr}>${esc(t("colab.mem_me_eta"))} <b>${esc(etaInfo.text)}</b></span>`
    : "";
  if (!items.length) {
    const emptyTxt = esc(total ? t("colab.q_empty_n", {n: total}) : t("colab.q_empty"));
    return etaChip
      ? `<div class="pq-empty colab-queue-empty sm mut has-myeta"><span>${emptyTxt}</span>${etaChip}</div>`
      : `<div class="pq-empty colab-queue-empty sm mut">${emptyTxt}</div>`;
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
      colab_actions: !!p.actions,
      is_pool_owner: !!p.is_owner,
    };
  });
  const qMeta = qv.hasMore || total > items.length
    ? {truncatedPools: [{id: p.pool_id, label: p.label, shown: items.length, total, canLoadMore: LIVE, loading: qv.loading, err: qv.err, pageSize: COLAB_Q_PAGE}]}
    : null;
  const launchingN = items.filter(x =>
    ["reserved", "launching", "reconcile_hold", "cancel_pending"].includes(x.reservation_state)
    || (!x.reservation_state && x.status === "launching")).length;
  const cntTxt = launchingN ? t("colab.q_cnt_launch", {total, launch: launchingN}) : t("colab.q_cnt", {total});
  return `<div class="pq-sec">
    <div class="pq-hd"><span class="sub" style="margin:0">${esc(t("colab.q_title"))}</span>${helpTip("colab_queue")}<span class="badge b-mute pq-cnt num">${esc(cntTxt)}</span>${etaChip ? `<span class="sp"></span>${etaChip}` : ""}</div>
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
function colabOwnerOnboardPrompt(pid, p = null, opts = {}) {
  const me = (typeof ACC !== "undefined" && ACC.me) || ME;
  const urls = guideBoardUrls(null, {me});
  const {poolRoot} = colabPoolDriveMeta(p);
  const cliReady = typeof opts?.cliReady === "boolean" ? opts.cliReady : hasActiveCliToken(me);
  return aiOnboardPrompt(urls.primary, ME?.entry, {
    kind: "colab",
    poolId: pid,
    poolLabel: p?.label || "",
    poolRoot,
    cliReady,
    hasCa: urls.hasCa,
    lanUrl: urls.lanUrl,
    publicUrl: urls.pubUrl,
    lang: opts?.lang || langResolved(),
  });
}

/**
 * 共享池非池主成员的唯一 AI 使用提示词入口（复用 account.js:aiOnboardPrompt，零池主凭据/供给端命令）。
 * @param {any} p
 * @param {{lang?: string, cliReady?: boolean}} [opts]
 */
function colabMemberOnboardPrompt(p, opts = {}) {
  const me = (typeof ACC !== "undefined" && ACC.me) || ME;
  const urls = guideBoardUrls(null, {me});
  const {poolRoot, hasDrive, driveShareReady, autoSyncReady} = colabPoolDriveMeta(p);
  const cliReady = typeof opts?.cliReady === "boolean" ? opts.cliReady : hasActiveCliToken(me);
  return aiOnboardPrompt(urls.primary, ME?.entry, {
    kind: "colab_member",
    poolId: p?.pool_id || "",
    poolLabel: p?.label || "",
    member: ME?.name || "",
    poolRoot,
    hasDrive,
    driveShareReady,
    autoSyncReady,
    cliReady,
    hasCa: urls.hasCa,
    lanUrl: urls.lanUrl,
    publicUrl: urls.pubUrl,
    lang: opts?.lang || langResolved(),
  });
}

/**
 * 池主 Drive 体检与自动同步配置的唯一 AI 提示词入口（复用 account.js:aiOnboardPrompt）。
 * @param {string} pid
 * @param {any} [p]
 * @param {{lang?: string, cliReady?: boolean}} [opts]
 */
function colabOwnerDrivePrompt(pid, p = null, opts = {}) {
  const me = (typeof ACC !== "undefined" && ACC.me) || ME;
  const urls = guideBoardUrls(null, {me});
  const {poolRoot, driveShareReady, autoSyncReady, setupMeta} = colabPoolDriveMeta(p);
  const up = colabProviderUpgradeState(p, setupMeta);
  const cliReady = typeof opts?.cliReady === "boolean" ? opts.cliReady : hasActiveCliToken(me);
  return aiOnboardPrompt(urls.primary, ME?.entry, {
    kind: "colab_drive_setup",
    poolId: pid,
    poolLabel: p?.label || "",
    poolRoot,
    shareReady: driveShareReady,
    autoSyncReady,
    upgradeRequired: up.needed,
    cliReady,
    hasCa: urls.hasCa,
    lanUrl: urls.lanUrl,
    publicUrl: urls.pubUrl,
    lang: opts?.lang || langResolved(),
  });
}

/** 截取 SVG 线框内短应用名（完整名称已在上方安心说明中展示，防止窄框溢出）。 @param {string} appName */
function _colabShortAppName(appName) {
  const s = String(appName || "").trim();
  if (!s) return t("colab.dauth_app_fallback");
  return s.length > 14 ? `${s.slice(0, 13)}…` : s;
}

/**
 * Google Drive 首次授权安心说明与纯 SVG 2 步线框示意图（全站唯一组件，池主手动折叠与成员清单共用）。
 * @param {string} [appName]
 * @param {{compact?: boolean}} [opts]
 */
function colabDriveAuthGuideBox(appName = "", opts = {}) {
  const fullApp = String(appName || "").trim() || t("colab.dauth_app_fallback");
  const shortApp = _colabShortAppName(appName);
  const goShort = t("colab.dauth_svg_go", {app: shortApp});
  const goFull = t("colab.dauth_svg_go", {app: fullApp});
  const advLabel = t("colab.dauth_svg_adv");
  const contLabel = t("colab.dauth_svg_cont");
  const svgHtml = `<svg class="colab-dauth-svg" viewBox="0 0 560 162" role="img" aria-label="${esc(t("colab.dauth_svg_aria", {app: fullApp}))}">
    <g transform="translate(4,6)">
      <rect x="0" y="0" width="248" height="150" rx="10" fill="var(--card)" stroke="var(--line)" stroke-width="1.2"/>
      <text x="12" y="18" class="is-hdr">${esc(t("colab.dauth_svg_s1"))}</text>
      <path d="M22,34 L31,50 L13,50 Z" fill="none" stroke="var(--bad)" stroke-width="1.8" stroke-linejoin="round"/>
      <line x1="22" y1="39.5" x2="22" y2="44.5" stroke="var(--bad)" stroke-width="1.6" stroke-linecap="round"/>
      <circle cx="22" cy="47.5" r="1" fill="var(--bad)"/>
      <text x="38" y="47" class="is-warn">${esc(t("colab.dauth_svg_warn"))}</text>
      <rect x="14" y="62" width="196" height="6" rx="3" fill="var(--line)"/>
      <rect x="14" y="74" width="164" height="6" rx="3" fill="var(--line)"/>
      <rect x="14" y="86" width="128" height="6" rx="3" fill="var(--line)"/>
      <rect x="144" y="114" width="90" height="22" rx="5" fill="var(--soft)" stroke="var(--line)" stroke-width="1"/>
      <text x="189" y="129" text-anchor="middle" class="is-back">${esc(t("colab.dauth_svg_back"))}</text>
      <rect x="12" y="112" width="80" height="26" rx="6" fill="var(--card)" stroke="var(--accent)" stroke-width="1.8" stroke-dasharray="4 2"/>
      <text x="52" y="129" text-anchor="middle" class="is-accent">${esc(advLabel)}</text>
      <circle cx="92" cy="112" r="8" fill="var(--accent)"/>
      <text x="92" y="115.5" text-anchor="middle" class="is-on-accent is-step">1</text>
    </g>
    <path d="M258,81 L294,81 M288,76 L295,81 L288,86" fill="none" stroke="var(--muted)" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
    <g transform="translate(302,6)">
      <rect x="0" y="0" width="254" height="150" rx="10" fill="var(--card)" stroke="var(--line)" stroke-width="1.2"/>
      <text x="12" y="18" class="is-hdr">${esc(t("colab.dauth_svg_s2"))}</text>
      <text x="14" y="42" class="is-muted">${esc(advLabel)} ▾</text>
      <line x1="14" y1="50" x2="240" y2="50" stroke="var(--line)" stroke-width="1"/>
      <rect x="12" y="62" width="228" height="30" rx="6" fill="var(--soft)" stroke="var(--accent)" stroke-width="1.8"/>
      <text x="20" y="81" class="is-go">${esc(goShort)}</text>
      <circle cx="240" cy="62" r="8" fill="var(--accent)"/>
      <text x="240" y="65.5" text-anchor="middle" class="is-on-accent is-step">2</text>
      <path d="M198,96 L198,110 M194,106 L198,111 L202,106" fill="none" stroke="var(--muted)" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/>
      <rect x="14" y="116" width="112" height="6" rx="3" fill="var(--line)"/>
      <rect x="14" y="128" width="82" height="6" rx="3" fill="var(--line)"/>
      <rect x="156" y="114" width="84" height="24" rx="5" fill="var(--accent)"/>
      <text x="198" y="130" text-anchor="middle" class="is-on-accent is-btn">${esc(contLabel)}</text>
      <circle cx="240" cy="114" r="8" fill="var(--fg)"/>
      <text x="240" y="117.5" text-anchor="middle" class="is-on-fg is-step">3</text>
    </g>
  </svg>`;
  const cls = opts.compact ? "colab-dauth-guide is-compact" : "colab-dauth-guide";
  return `<div class="${cls}" data-colab-drive-auth-guide="1">
    <ul class="colab-dauth-pts sm">
      <li><b>${esc(t("colab.dauth_p1_k"))}</b>${esc(t("colab.dauth_p1_v"))}</li>
      <li><b>${esc(t("colab.dauth_p2_k"))}</b>${t("colab.dauth_p2_v", {mode: "<code>0600</code>"})}</li>
      <li><b>${esc(t("colab.dauth_p3_k"))}</b>${t("colab.dauth_p3_v", {app: `<b>${esc(fullApp)}</b>`, adv: `<b>${esc(advLabel)}</b>`, go: `<b>${esc(goFull)}</b>`, cont: `<b>${esc(contLabel)}</b>`})}</li>
    </ul>
    <div class="colab-dauth-svg-wrap">${svgHtml}</div>
  </div>`;
}

/** 判断当前账号是否已完成全站一次性 Google Drive 授权（唯一来源：服务端脱敏时间戳 ME.drive_auth_at）。 */
function colabDriveAuthDone() {
  const v = ME?.drive_auth_at;
  return typeof v === "number" && Number.isFinite(v) && v > 0;
}

/** 判断当前 `#/colab` 是否处于尚未完成 Drive 授权、需随 `mePushRefreshIfDue` 定时同步 `ME.drive_auth_at` 的引导态。 */
function colabDriveAuthRefreshNeeded() {
  if (!LIVE || !ME?.account || colabDriveAuthDone()) return false;
  if (typeof colabPoolsList === "function" && colabPoolsList().length > 0) return true;
  return COLAB_GUIDE_ROLE === "owner" || COLAB_GUIDE_ROLE === "member";
}

/** 标记或清空当前账号脱敏 Drive 授权状态（POST /api/account/drive-auth，绝不上传任何凭据字段）。 @param {boolean} authorized */
async function colabDriveAuthMark(authorized) {
  if (!LIVE || (!ME?.account && !ME?.write)) return false;
  if (COLAB_LIVE.busyKey === "drive-auth") return false;
  COLAB_LIVE.busyKey = "drive-auth";
  render(false);
  try {
    const r = await postJSON("api/account/drive-auth", {authorized: !!authorized});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || t("colab.err_action_http", {desc: t("colab.ck_mem_auth_done_btn"), status: r.status}));
    if (typeof syncMyDriveAuth === "function") syncMyDriveAuth(j.drive_auth_at);
    else if (ME) ME = {...ME, drive_auth_at: j.drive_auth_at ?? null};
    if (j.drive_auth_at) cmsg(t("colab.ck_mem_auth_marked"));
    poll();
    return true;
  } catch (e) {
    cmsg(t("colab.msg_op_failed", {msg: colabFriendlyErr(e?.message || e)}));
    return false;
  } finally {
    if (COLAB_LIVE.busyKey === "drive-auth") COLAB_LIVE.busyKey = null;
    render(false);
  }
}

/**
 * 登录用户尚未连接 labmon CLI 时，在 Colab 零池引导与上手步骤卡片内渲染一行克制轻提示（已有未过期令牌则不渲染）。
 */
function colabCliHintLine() {
  if (!LIVE || !ME?.account || hasActiveCliToken((typeof ACC !== "undefined" && ACC.me) || ME)) return "";
  return `<div class="colab-cli-note sm mut" data-colab-cli-note="1">${esc(t("colab.cli_not_connected"))} <a class="lnk nw" href="#/me/tokens">${esc(t("member.home_ck_tok_go"))}</a></div>`;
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
    ? `<div class="sm mut" style="margin-top:8px">${esc(t("colab.man_debug_lbl"))}</div><div class="storage-note-cmd" style="margin-top:4px"><code>${esc(`labmon colab host run --pool ${pid}`)}</code><button type="button" class="btn mini-btn" data-copy="${esc(`labmon colab host run --pool ${pid}`)}">${esc(t("colab.man_debug_copy"))}</button></div>`
    : "";
  const cls = opts.cls ? `dfold ${opts.cls}` : "dfold colab-manual-fold";
  return `<details class="${cls}"${opts.open ? " open" : ""}>
    <summary class="sm mut">${esc(opts.summary || t("colab.man_summary"))}</summary>
    <div class="colab-manual-body">
      <div class="row wrap" style="justify-content:space-between;align-items:center;gap:6px;margin-bottom:6px">
        <span class="sm mut">${t("colab.man_intro_cli", {min: "<code>google-colab-cli &gt;= 0.8.0</code>", cmd: "<code>pip install -U google-colab-cli</code>", login: "<code>colab usage</code>"})}</span>
        <button type="button" class="btn mini-btn" data-copy="${esc(manualCmdAll)}">${esc(t("colab.man_copy_all"))}</button>
      </div>
      <ol class="colab-manual-ol sm">
        <li><code>${esc(manualSteps[0])}</code> <span class="mut">${esc(t("colab.man_step1"))}</span></li>
        <li><code>${esc(manualSteps[1])}</code> <span class="mut">${esc(t("colab.man_step2"))}</span></li>
        <li><code>${esc(manualSteps[2])}</code> <span class="mut">${esc(t("colab.man_step3"))}</span></li>
        <li><code>${esc(manualSteps[3])}</code> <span class="mut">${esc(t("colab.man_step4"))}</span></li>
        <li><code>${esc(manualSteps[4])}</code> <span class="mut">${t("colab.man_step5", {cmd: `<code>labmon colab host status --pool ${esc(pid)} --json</code>`})}</span></li>
      </ol>
      <div style="margin-top:8px">${colabDriveAuthGuideBox(colabDriveOauthAppName(), {compact: true})}</div>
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
      intro: t("colab.dman_up_intro"),
      steps: [
        {cmd: "labmon update", note: t("colab.dman_up_s1")},
        {cmd: `labmon colab host install --pool ${pid}`, note: t("colab.dman_up_s2")},
      ],
    };
  }
  const isSyncOnly = !!(ds?.ready && ds?.syncProtocol === 1 && !ds?.autoSyncReady);
  if (isSyncOnly) {
    return {
      intro: t("colab.dman_sync_intro"),
      steps: [
        {cmd: "labmon colab drive-login", note: t("colab.dman_sync_s1")},
        {cmd: `labmon colab drive-setup --pool ${pid} --json`, note: t("colab.dman_sync_s2")},
        {cmd: `labmon colab host install --pool ${pid}`, note: t("colab.dman_sync_s3")},
      ],
    };
  }
  return {
    intro: t("colab.dman_def_intro"),
    steps: [
      {cmd: "labmon colab drive-login", note: t("colab.dman_def_s1")},
      {cmd: `labmon colab drive-setup --pool ${pid} --json`, note: t("colab.dman_def_s2")},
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
    ? `<div class="storage-note-cmd"><code>${esc(steps[0].cmd)}</code><button type="button" class="btn mini-btn" data-copy="${esc(steps[0].cmd)}">${esc(t("colab.dman_copy_one"))}</button></div>`
    : `<div class="row wrap" style="justify-content:space-between;align-items:center;gap:6px;margin-bottom:6px">
        <span class="sm mut">${esc(intro)}</span>
        <button type="button" class="btn mini-btn" data-copy="${esc(allCmd)}">${esc(t("colab.man_copy_all"))}</button>
      </div>
      <ol class="colab-manual-ol sm">${steps.map(s => `<li><code>${esc(s.cmd)}</code> <span class="mut">${esc(s.note)}</span></li>`).join("")}</ol>`;
  const guideHtml = ds?.upgradeRequired
    ? ""
    : `<div style="margin-top:8px">${colabDriveAuthGuideBox(colabDriveOauthAppName(), {compact: true})}</div>`;
  return `<details class="${cls}">
    <summary class="sm mut">${esc(opts.summary || t("colab.man_summary"))}</summary>
    <div class="colab-manual-body">${bodyHtml}${guideHtml}</div>
  </details>`;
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
    ? `<div class="rn-err">${esc(ACC.loadError.googleEmail)} <button type="button" class="lnk" data-acc="gemail-reload">${esc(t("colab.hist_retry"))}</button></div>`
    : "";
  const needAttr = opts.needEmailPid ? ` data-colab-need-email="${esc(opts.needEmailPid)}"` : "";
  if (knownGe && !isEditing) {
    const savedMsg = typeof ACC !== "undefined" && ACC.msg?.k === msgKey ? String(ACC.msg.m || "") : "";
    const savedInline = savedMsg
      ? `<span class="colab-ge-saved sm">${esc(/同步更新|syncing/i.test(savedMsg) ? t("colab.ge_saved_sync") : t("colab.ge_saved"))}</span>`
      : "";
    const errInline = typeof ACC !== "undefined" && ACC.err?.k === msgKey
      ? `<div class="rn-err">${esc(ACC.err.m)}</div>`
      : "";
    return `<div class="colab-ge-wrap" data-colab-ge-box="${esc(scopeKey)}" data-colab-ge-state="bound"${needAttr}>
      <div class="colab-ge-bound">
        <span class="colab-ge-pill"><span class="colab-ge-dot" aria-hidden="true"></span>${esc(t("colab.ge_bound"))} <code class="sm">${esc(knownGe)}</code></span>
        ${opts.boundText ? `<span class="sm mut">${esc(opts.boundText)}</span>` : ""}
        <button type="button" class="btn mini-btn" data-cp-act="ge-edit" data-ge-key="${esc(scopeKey)}"${!canWrite || busy ? " disabled" : ""}${!canWrite ? ` ${tip(t("colab.ge_ro_edit_tip"))}` : ""}>${esc(t("colab.ge_edit"))}</button>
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
    ? `<button type="button" class="btn mini-btn" data-cp-act="ge-cancel" data-ge-key="${esc(scopeKey)}"${busy ? " disabled" : ""}>${esc(t("common.cancel"))}</button>`
    : "";
  const roHint = !canWrite ? `<div class="sm mut colab-ge-ro">${esc(t("colab.ge_ro_save_msg"))}</div>` : "";
  return `<div class="colab-ge-wrap" data-colab-ge-box="${esc(scopeKey)}" data-colab-ge-state="edit"${needAttr}>
    <div class="colab-ge-form">
      <input class="ain colab-ge-in" id="${esc(inputId)}" type="email" inputmode="email" autocomplete="email"
        data-colab-ge-in="${esc(scopeKey)}" value="${esc(draftVal)}"
        placeholder="${esc(opts.placeholder || "name@gmail.com")}"
        aria-label="${esc(t("colab.ge_aria"))}"${!canWrite || busy ? " disabled" : ""}>
      <button type="button" class="btn pri mini-btn colab-ge-save" data-cp-act="ge-save" data-ge-key="${esc(scopeKey)}"${!canWrite || busy ? " disabled" : ""}${!canWrite ? ` ${tip(t("colab.ge_ro_save_tip"))}` : ""}>${esc(busy ? t("common.saving") : (opts.saveLabel || t("colab.ge_save")))}</button>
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
    <summary class="sm mut">${esc(t("colab.own_preview_prompt"))}</summary>
    <div class="colab-lite-body">
      <p class="sm mut colab-lite-safe">${esc(t("colab.own_prompt_safe"))}</p>
      <pre class="account-ai-pre">${esc(ownerPrompt)}</pre>
    </div>
  </details>`;
  const manualFold = colabOwnerManualFold(pid, {summary: t("colab.man_summary"), cls: "colab-lite-fold"});

  const s1Desc = isEmptyGuide
    ? (p
        ? t("colab.own_s1_empty_pre", {pid: `<code>${esc(pid)}</code>`})
        : t("colab.own_s1_empty_new", {pid: `<code>${esc(pid)}</code>`}))
    : t("colab.own_s1_created", {pid: `<code>${esc(pid)}</code>`});

  const s2Label = t("colab.own_s2_copy_ai");
  const s2Acts = step2Ok
    ? ""
    : `<button type="button" class="btn pri mini-btn" data-copy="${esc(ownerPrompt)}">${esc(s2Label)}</button>`;
  const s2Extra = step2Ok
    ? ""
    : `<div class="colab-ob-extra"><div class="colab-role-links">${previewFold}${manualFold}</div></div>`;

  const s3Locked = isEmptyGuide || (!step2Ok && !step3Ok);
  const s3SyncOnly = !isEmptyGuide && step2Ok && ds.ready && ds.syncProtocol === 1 && !ds.autoSyncReady;
  const s3Badge = step3Ok ? {cls: "b-ok", text: t("colab.own_s3_done")}
    : s3SyncOnly ? {cls: "b-warn", text: t("colab.own_s3_sync_todo")}
    : {cls: "b-mute", text: t("colab.own_s3_todo")};
  const s3Desc = step3Ok
    ? (ds.autoSyncReady ? t("colab.own_s3_desc_auto") : t("colab.own_s3_desc_share"))
    : s3Locked
      ? t("colab.own_s3_desc_locked")
      : t("colab.own_s3_queue_ok", {msg: ds.ready ? t("colab.own_s3_desc_sync") : (ds.label || t("colab.own_s3_desc_check"))});
  const drivePrompt = !isEmptyGuide && p ? colabOwnerDrivePrompt(pid, p) : "";
  const s3Acts = step3Ok || s3Locked
    ? ""
    : `<button type="button" class="btn pri mini-btn" data-copy="${esc(drivePrompt)}" data-colab-drive-ai="${esc(pid)}">${esc(t("colab.own_s3_copy_ai"))}</button>`;
  const s3Extra = step3Ok || s3Locked
    ? ""
    : `<div class="colab-ob-extra">${colabDriveManualFold(pid, ds)}</div>`;

  const s4Locked = isEmptyGuide;
  const pushNeed = !isEmptyGuide && colabIsShared(p) && isPushConfigured((typeof ACC !== "undefined" && ACC.me) || ME) === false;
  const s4Desc = step4Ok
    ? (pushNeed ? t("colab.own_s4_done_push") : t("colab.own_s4_done"))
    : (isEmptyGuide
        ? t("colab.own_s4_todo_empty")
        : t("colab.own_s4_todo"));
  const s4Acts = isEmptyGuide
    ? ""
    : (step4Ok
        ? (pushNeed ? `<a class="btn mini-btn" href="#/me/push">${esc(t("colab.own_s4_push_btn"))}</a>` : "")
        : `<button type="button" class="btn mini-btn" data-drw="${esc(DH.colabEdit(pid, "members"))}">${esc(t("colab.own_s4_inv_btn"))}</button>`);

  const s2Desc = step2Ok
    ? (step2Online
        ? t("colab.own_s2_desc_on")
        : t("colab.own_s2_desc_off"))
    : t("colab.own_s2_desc_todo");
  const steps = [
    {n: 1, ok: step1Ok, title: t("colab.own_s1_title"), desc: s1Desc, acts: "", extra: "", badge: null},
    {n: 2, ok: step2Ok, title: t("colab.own_s2_title"), desc: esc(s2Desc), acts: s2Acts, extra: s2Extra, badge: null},
    {n: 3, ok: step3Ok, locked: s3Locked, title: t("colab.own_s3_title"), desc: esc(s3Desc), acts: s3Acts, extra: s3Extra, badge: s3Badge},
    {n: 4, ok: step4Ok, locked: s4Locked, title: t("colab.own_s4_title"), desc: esc(s4Desc), acts: s4Acts, extra: "", badge: null},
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
    ? `<span class="badge b-acc tag-sm">${esc(t("colab.eg_mem_inv_badge", {n: invCnt}))}</span>`
    : (knownGe
        ? `<span class="colab-role-meta sm num is-ok">${esc(t("colab.eg_mem_meta_1"))}</span>`
        : `<span class="colab-role-meta sm">${esc(t("colab.eg_mem_meta_0"))}</span>`);
  const ownMeta = `<span class="colab-role-meta sm">${esc(t("colab.eg_own_meta"))}</span>`;

  const memHint = invCnt > 0
    ? t("colab.eg_mem_hint_inv", {n: invCnt})
    : (knownGe ? t("colab.eg_mem_hint_bound", {email: knownGe}) : t("colab.eg_mem_hint_step1"));
  const ownHint = shellPool ? t("colab.eg_own_hint_pre", {pid}) : t("colab.eg_own_hint_id", {pid});

  let panelHtml = "";
  if (activeRole === "member") {
    const step1Ok = !!knownGe;
    const memSteps = [
      {
        n: 1,
        ok: step1Ok,
        title: t("colab.eg_ms1_title"),
        desc: step1Ok
          ? esc(invCnt > 0 ? t("colab.eg_ms1_done_inv") : t("colab.eg_ms1_done"))
          : (invCnt > 0
              ? t("colab.eg_ms1_todo_inv", {n: `<b>${invCnt}</b>`})
              : esc(t("colab.eg_ms1_todo"))),
        acts: !step1Ok && invCnt > 0
          ? `<button type="button" class="btn pri mini-btn" data-cp-act="focus-invites">${esc(t("colab.eg_go_accept"))}</button>`
          : "",
        extra: (invCnt === 0 || step1Ok)
          ? `<div class="colab-ob-extra">${colabInlineGoogleEmail("guide", {boundText: invCnt > 0 ? t("colab.eg_bound_inv") : t("colab.eg_bound_wait")})}</div>`
          : "",
      },
      {
        n: 2,
        ok: false,
        title: t("colab.eg_ms2_title"),
        badge: invCnt > 0 ? {cls: "b-acc", text: t("colab.eg_ms2_badge", {n: invCnt})} : null,
        desc: invCnt > 0
          ? (step1Ok
              ? t("colab.eg_ms2_inv_bound", {n: `<b>${invCnt}</b>`})
              : esc(t("colab.eg_ms2_inv")))
          : esc(t("colab.eg_ms2_todo")),
        acts: invCnt > 0 && step1Ok
          ? `<button type="button" class="btn pri mini-btn" data-cp-act="focus-invites">${esc(t("colab.eg_go_accept"))}</button>`
          : "",
      },
      {
        n: 3,
        ok: false,
        locked: true,
        title: t("colab.eg_ms3_title"),
        desc: esc(t("colab.eg_ms3_desc")),
      },
    ];
    const doneN = memSteps.filter(s => s.ok).length;
    panelHtml = `<div class="colab-guide-panel" data-colab-guide-panel="member">
      <div class="chd wrap colab-guide-panel-hd">
        <span class="colab-guide-panel-ico" aria-hidden="true">${icon("users")}</span>
        <b class="colab-guide-panel-title">${esc(t("colab.eg_mem_panel_title"))}</b>
        <span class="sm mut num">${doneN} / 3</span>
        <span class="sp"></span>
        <span class="sm mut colab-guide-panel-hint">${esc(t("colab.eg_mem_panel_hint"))}</span>
        <button type="button" class="btn mini-btn" data-cp-act="guide-role" data-role="none">${esc(t("colab.eg_collapse"))}</button>
      </div>
      ${colabRenderSteps(memSteps)}
    </div>`;
  } else if (activeRole === "owner") {
    const own = colabOwnerSteps(pid, shellPool, {isEmptyGuide: true});
    panelHtml = `<div class="colab-guide-panel" data-colab-guide-panel="owner">
      <div class="chd wrap colab-guide-panel-hd">
        <span class="colab-guide-panel-ico" aria-hidden="true">${icon("cloud")}</span>
        <b class="colab-guide-panel-title">${esc(t("colab.eg_own_panel_title"))}</b>
        <span class="sm mut num">${own.doneN} / 4</span>
        <span class="sp"></span>
        <span class="sm mut colab-guide-panel-hint">${esc(t("colab.eg_own_panel_hint"))}</span>
        <button type="button" class="btn mini-btn" data-cp-act="guide-role" data-role="none">${esc(t("colab.eg_collapse"))}</button>
      </div>
      ${colabRenderSteps(own.steps)}
    </div>`;
  }

  return `<section class="card colab-empty-guide" data-colab-empty-guide="1" data-colab-onboard="${esc(pid)}" data-colab-guide-role="${esc(activeRole || "")}">
    <div class="chd wrap colab-empty-hd">
      <b>${esc(t("colab.eg_hd"))}</b>${helpTip("colab_overview")}
      <span class="sp"></span>
      <span class="sm mut colab-empty-sub">${esc(t("colab.eg_sub"))}</span>
    </div>
    ${colabCliHintLine()}
    <div class="colab-role-grid">
      <button type="button" class="colab-role-card${memOpen ? " is-active" : ""}" data-colab-role="member" data-cp-act="guide-role" data-role="member" aria-expanded="${memOpen}" aria-label="${esc(t("colab.eg_mem_aria"))}">
        <span class="colab-role-top">
          <span class="colab-role-ico" aria-hidden="true">${icon("users")}</span>
          ${memMeta}
        </span>
        <span class="colab-role-head">
          <span class="colab-role-title">${esc(t("colab.eg_mem_panel_title"))}</span>
          <span class="sm mut colab-role-desc">${esc(t("colab.eg_mem_desc"))}</span>
        </span>
        <ul class="colab-role-pts">
          <li>${esc(t("colab.eg_mem_pt1"))}</li>
          <li>${esc(t("colab.eg_mem_pt2"))}</li>
          <li>${esc(t("colab.eg_mem_pt3"))}</li>
        </ul>
        <span class="colab-role-cta">
          <span class="sm mut colab-role-hint">${esc(memHint)}</span>
          <span class="colab-role-act">${esc(memOpen ? t("colab.eg_act_hide") : t("colab.eg_act_show"))}</span>
        </span>
      </button>
      <button type="button" class="colab-role-card${ownOpen ? " is-active" : ""}" data-colab-role="owner" data-cp-act="guide-role" data-role="owner" aria-expanded="${ownOpen}" aria-label="${esc(t("colab.eg_own_aria"))}">
        <span class="colab-role-top">
          <span class="colab-role-ico" aria-hidden="true">${icon("cloud")}</span>
          ${ownMeta}
        </span>
        <span class="colab-role-head">
          <span class="colab-role-title">${esc(t("colab.eg_own_panel_title"))}</span>
          <span class="sm mut colab-role-desc">${esc(t("colab.eg_own_desc"))}</span>
        </span>
        <ul class="colab-role-pts">
          <li>${esc(t("colab.eg_own_pt1"))}</li>
          <li>${esc(t("colab.eg_own_pt2"))}</li>
          <li>${esc(t("colab.eg_own_pt3"))}</li>
        </ul>
        <span class="colab-role-cta">
          <span class="sm mut colab-role-hint">${esc(ownHint)}</span>
          <span class="colab-role-act">${esc(ownOpen ? t("colab.eg_act_hide") : t("colab.eg_act_show"))}</span>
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
      ${icon("cloud")}<b>${esc(mode === "empty" ? t("colab.ghost_empty") : t("colab.ghost_invite"))}</b>
      <span class="sm mut">${esc(t("colab.ghost_desc"))}</span>
    </div>
  </aside>`;
  const pid = shellPool?.pool_id || `colab:${shellPool?.owner || ME?.name || "me"}`;
  const own = colabOwnerSteps(pid, shellPool, {isEmptyGuide: true});
  return `<section class="card colab-multi-ghost">
    <div class="colab-ghost-row"><b>${esc(t("colab.ghost_mine_title"))}</b></div>
    <div class="colab-ghost-body" data-colab-shell-steps="${esc(pid)}">${colabCliHintLine()}${colabRenderSteps(own.steps)}</div>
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
      <b>${esc(t("colab.ck_owner_title"))}</b>${helpTip("colab_overview")}<span class="sm mut num">${esc(t("colab.ck_progress", {done: doneN, total: 4}))}</span>
      <span class="sp"></span>
      <span class="sm mut">${esc(t("colab.ck_owner_hide"))}</span>
    </div>
    ${colabCliHintLine()}
    ${colabRenderSteps(steps)}
  </div>`;
}

/**
 * 新入池成员上手清单（含全站仅需一次的本机 Drive 授权步，跑过首单且目录正常后自动收起）。
 * @param {any} p
 * @param {Array<{host: any, wc: any, id: string}>} liveEntries
 */
function colabMemberChecklistSec(p, liveEntries) {
  if (!p || p.is_owner || colabIsObserver(p)) return "";
  const myDrive = colabMyDriveOf(p);
  const dm = myDrive ? colabDriveShareMeta(myDrive) : null;
  const hasAct = colabMemberHasActivity(p, liveEntries);
  const hasAnyAct = hasAct || colabPoolsList().some(q => q && q.pool_id !== p.pool_id && colabMemberHasActivity(q, []));
  // 跑过首单且无待补邮箱/授权失败，自动收起
  if (hasAct && (!dm || (!dm.needsEmail && dm.state !== "grant_failed"))) return "";
  // 老快照或未登录状态下若既无 myDrive 又已有池用量且无法定位当前用户，避免误弹
  if (!LIVE && !myDrive && !ME?.name) return "";

  const step1Ok = !dm || !dm.needsEmail;
  const step2Ok = dm?.state === "shared";
  const driveAuthOk = colabDriveAuthDone();
  const showAuthStep = !hasAnyAct || !driveAuthOk;
  const step3Ok = driveAuthOk;
  const step4Ok = hasAct;
  if (step1Ok && step2Ok && (!showAuthStep || step3Ok) && step4Ok) return "";
  const pid = p.pool_id;
  const needFixEmail = dm?.state === "grant_failed" && dm?.errorCode === "recipient_invalid";
  if ((!step1Ok || needFixEmail) && LIVE && ME?.account && typeof accLoad === "function" && (!ACC.at?.googleEmail || ACC.googleEmailUser !== ME.name)) {
    accLoad("googleEmail");
  }

  const s1Desc = step1Ok
    ? t("colab.ck_mem_s1_ok")
    : t("colab.ck_mem_s1_todo");
  const s1Extra = step1Ok
    ? ""
    : `<div class="colab-ob-extra">${colabInlineGoogleEmail(`mem:${pid}`, {forceEdit: true, saveLabel: t("colab.ge_save"), needEmailPid: pid})}</div>`;

  let s2Desc = t("colab.ck_mem_s2_wait");
  let s2Acts = "";
  let s2Extra = "";
  if (dm) {
    if (step2Ok) {
      s2Desc = t("colab.ck_mem_s2_ok");
      if (dm.webViewLink) {
        s2Acts = `<a class="btn mini-btn" href="${esc(dm.webViewLink)}" target="_blank" rel="noopener noreferrer" data-colab-drive-link="${esc(pid)}">${esc(t("colab.ck_open_drive"))}</a>`;
      }
    } else if (dm.state === "grant_failed") {
      s2Desc = dm.reason ? t("colab.ck_mem_s2_fail_r", {reason: dm.reason}) : t("colab.ck_mem_s2_fail");
      if (needFixEmail) {
        s2Extra = `<div class="colab-ob-extra">${colabInlineGoogleEmail(`mem-fix:${pid}`, {forceEdit: true, saveLabel: t("colab.ck_update_email")})}</div>`;
      }
    } else {
      s2Desc = dm.reason ? t("colab.ck_mem_s2_other_r", {text: dm.text, reason: dm.reason}) : t("colab.ck_mem_s2_other", {text: dm.text});
    }
  }
  const canMarkAuth = LIVE && (!!ME?.account || !!ME?.write);
  const authBusy = COLAB_LIVE.busyKey === "drive-auth";
  const authStep = {
    n: 3,
    ok: step3Ok,
    title: t("colab.ck_mem_auth_t"),
    desc: esc(step3Ok ? t("colab.ck_mem_auth_ok") : t("colab.ck_mem_auth_todo")),
    acts: step3Ok
      ? ""
      : `<button type="button" class="btn mini-btn" data-copy="labmon colab drive-login" data-colab-auth-copy="${esc(pid)}">${esc(t("colab.ck_mem_auth_copy"))}</button>`
        + (canMarkAuth ? `<button type="button" class="btn mini-btn" data-cp-act="drive-auth-done"${authBusy ? " disabled" : ""}>${esc(t("colab.ck_mem_auth_done_btn"))}</button>` : ""),
    extra: step3Ok
      ? ""
      : `<div class="colab-ob-extra"><div class="storage-note-cmd colab-dauth-cmd"><code>labmon colab drive-login</code></div>${colabDriveAuthGuideBox(colabDriveOauthAppName())}</div>`,
  };
  const aiStepN = showAuthStep ? 4 : 3;
  const sAiDesc = step4Ok
    ? t("colab.ck_mem_s3_ok")
    : t("colab.ck_mem_s3_todo");
  const sAiActs = step4Ok
    ? ""
    : `<button type="button" class="btn ${step1Ok && (!showAuthStep || step3Ok) ? "pri " : ""}mini-btn" data-copy="${esc(colabMemberOnboardPrompt(p))}" data-colab-member-ai="${esc(pid)}">${esc(t("colab.ck_mem_ai_btn"))}</button>`;

  const steps = [
    {n: 1, ok: step1Ok, title: t("colab.ck_mem_s1_t"), desc: esc(s1Desc), acts: "", extra: s1Extra},
    {n: 2, ok: step2Ok, title: t("colab.ck_mem_s2_t"), desc: esc(s2Desc), acts: s2Acts, extra: s2Extra},
    ...(showAuthStep ? [authStep] : []),
    {n: aiStepN, ok: step4Ok, title: t("colab.ck_mem_s3_t"), desc: esc(sAiDesc), acts: sAiActs},
  ];
  const doneN = steps.filter(s => s.ok).length;
  return `<div class="colab-onboard-box" data-colab-checklist="member" data-colab-mydrive="${esc(pid)}" data-share-state="${esc(dm?.state || "")}">
    <div class="chd wrap colab-onboard-hd">
      <b>${esc(t("colab.ck_mem_title"))}</b>${helpTip("colab_invite_drive")}<span class="sm mut num">${esc(t("colab.ck_progress", {done: doneN, total: steps.length}))}</span>
      <span class="sp"></span>
      <span class="sm mut">${esc(t("colab.ck_mem_hide"))}</span>
    </div>
    ${colabCliHintLine()}
    ${colabRenderSteps(steps)}
  </div>`;
}

/**
 * 池卡顶栏操作区唯一渲染（池主「邀请成员/成员 + 抢卡策略 + 更多 ▾」；非池主管理员「成员 + 抢卡策略 + 更多 ▾」；普通成员「抢卡策略 + 更多 ▾」）。
 * @param {any} p
 */
function colabPoolHeaderActs(p) {
  if (colabIsObserver(p)) {
    const pid = p.pool_id;
    const obsItems = [
      {
        label: t("colab.obs_details_only"),
        sub: t("colab.hd_pool_details_sub"),
        ico: "list",
        drw: DH.colabEdit(pid),
      },
      {
        label: t("colab.hd_cu_detail"),
        sub: t("colab.hd_cu_detail_sub_mem"),
        ico: "list",
        drw: DH.colabCu(pid),
      },
      {
        label: t("colab.ev_drw_title"),
        sub: t("colab.hd_events_sub"),
        ico: "clock",
        drw: DH.colabEvents(pid),
      },
    ];
    return popMenu("colab-pool-more", pid, {label: t("colab.btn_more"), cls: "mini-btn", ariaLabel: t("colab.hd_pool_more_aria", {label: p.label || pid})}, obsItems);
  }
  const shared = colabIsShared(p);
  const pid = p.pool_id;
  const grabBtn = `<button type="button" class="btn mini-btn" data-drw="${esc(DH.colabGrab(pid))}">${icon("zap")}${esc(t("colab.hd_grab_policy"))}</button>`;
  if (p.is_owner) {
    const syncing = !!COLAB_SYNCING[pid];
    const canSync = colabAllowed(p, "sync") && !syncing;
    const liveMem = CED && CED.pid === pid && CED.membersData ? CED : null;
    const pendCnt = liveMem ? (liveMem.pendingInvites || []).length : Number(p.pending_invites_count || 0);
    const revCnt = liveMem ? (liveMem.revocations || []).length : Number(p.revocations_count || 0);
    const memLabel = shared || pendCnt > 0 || revCnt > 0 ? t("colab.hd_members") : t("colab.hd_invite");
    const memTip = pendCnt > 0 && revCnt > 0
      ? t("colab.hd_mem_tip_both", {pend: pendCnt, rev: revCnt})
      : pendCnt > 0
        ? t("colab.hd_mem_tip_pend", {pend: pendCnt})
        : revCnt > 0
          ? t("colab.hd_mem_tip_rev", {rev: revCnt})
          : "";
    const memBtn = `<button type="button" class="btn mini-btn" data-drw="${esc(DH.colabEdit(pid, "members"))}"${memTip ? " " + tip(memTip) : ""}>${icon("users")}${esc(memLabel)}</button>`;
    const items = [
      {
        label: t("colab.hd_settings"),
        sub: t("colab.hd_settings_sub"),
        ico: "gear",
        drw: DH.colabEdit(pid),
      },
      {
        label: t("colab.hd_cu_detail"),
        sub: t("colab.hd_cu_detail_sub_owner"),
        ico: "list",
        drw: DH.colabCu(pid),
      },
      {
        label: t("colab.ev_drw_title"),
        sub: t("colab.hd_events_sub"),
        ico: "clock",
        drw: DH.colabEvents(pid),
      },
      {
        label: syncing ? t("colab.res_syncing") : t("colab.hd_sync_now"),
        sub: p.actions?.sync?.reason || (p.actions ? t("colab.hd_sync_sub_on") : t("colab.actions_missing")),
        ico: "renew",
        disabled: !canSync,
        attrs: `data-cp-act="sync-provider" data-cpid="${esc(pid)}"`,
      },
      {
        label: t("colab.hd_copy_owner_ai"),
        sub: t("colab.hd_copy_owner_ai_sub"),
        ico: "cloud",
        attrs: `data-copy="${esc(colabOwnerOnboardPrompt(pid, p))}"`,
      },
    ];
    const moreBtn = popMenu("colab-pool-more", pid, {label: t("colab.btn_more"), cls: "mini-btn", ariaLabel: t("colab.hd_pool_more_aria", {label: p.label || pid})}, items);
    return `${colabHasMembersEntry(p) ? memBtn : ""}${grabBtn}${moreBtn}`;
  }
  const hasMemEntry = colabHasMembersEntry(p);
  const memBtn = hasMemEntry
    ? `<button type="button" class="btn mini-btn" data-drw="${esc(DH.colabEdit(pid, "members"))}">${icon("users")}${esc(t("colab.hd_members"))}</button>`
    : "";
  const myDrive = colabMyDriveOf(p);
  const dm = myDrive ? colabDriveShareMeta(myDrive) : null;
  const setup = colabDriveSetupMeta(p);
  const leaveSpec = colabLeavePoolSpec(p);
  /** @type {Array<Record<string, any>>} */
  const items = [
    {
      label: t("colab.hd_pool_details"),
      sub: t("colab.hd_pool_details_sub"),
      ico: "gear",
      drw: DH.colabEdit(pid),
    },
    {
      label: t("colab.hd_cu_detail"),
      sub: t("colab.hd_cu_detail_sub_mem"),
      ico: "list",
      drw: DH.colabCu(pid),
    },
    {
      label: t("colab.ev_drw_title"),
      sub: t("colab.hd_events_sub"),
      ico: "clock",
      drw: DH.colabEvents(pid),
    },
  ];
  if (dm?.state === "shared" && setup.autoSyncReady) {
    const pushCmd = `labmon colab drive push ${pid} --project <proj> ./src`;
    items.push({
      label: t("colab.hd_copy_push"),
      sub: t("colab.hd_copy_push_sub"),
      ico: "list",
      attrs: `data-copy="${esc(pushCmd)}"`,
    });
  }
  const subPops = [];
  if (leaveSpec) {
    items.push({sep: true}, leaveSpec.menuItem);
    subPops.push(leaveSpec.subPop);
  }
  const moreBtn = popMenu(
    "colab-pool-more",
    pid,
    {label: t("colab.btn_more"), cls: "mini-btn", ariaLabel: t("colab.hd_pool_more_aria", {label: p.label || pid})},
    items,
    {subPops},
  );
  return `${memBtn}${grabBtn}${moreBtn}`;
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
  const isOwner = !!p.is_owner;
  const isObs = colabIsObserver(p);
  if (!hasRichProgress && att) {
    const attBtn = isObs
      ? ""
      : isOwner
        ? `<button type="button" class="btn mini-btn pri" data-drw="${esc(DH.colabGrab(p.pool_id))}">${esc(t("colab.gp_view_recover"))}</button>`
        : `<button type="button" class="btn mini-btn" data-drw="${esc(DH.colabGrab(p.pool_id))}">${esc(t("colab.gp_view_detail"))}</button>`;
    const attMsg = colabFriendlyErr(att.msg, t(isOwner ? "colab.gp_fallback_tip" : "colab.gp_fallback_tip_mem"));
    return `<div class="lanbar${att.tripped ? " bad" : ""} colab-att-bar"><b>${esc(colabGrabAttTitle(att))}</b><span>${esc(attMsg)}</span><span class="sp"></span>${attBtn}</div>`;
  }
  const activeTasks = Array.isArray(gp.tasks) ? gp.tasks : [];
  const partialAtt = !!(att && att.waiting_count > 0 && (att.tripped || att.paused));
  const tripCount = Number(att?.tripped_count || 0);
  const hasAutoBackoff = activeTasks.some(colabGrabIsAutoBackoff);
  const allAutoBackoff = activeTasks.length > 0 && activeTasks.every(colabGrabIsAutoBackoff);
  const canWriteGrab = colabAllowed(p, "grab_settings");
  const busy = !!COLAB_GRAB_BUSY[p.pool_id];
  const rawNextInfo = att?.account_blocked ? null : colabGrabNextInfo(gp, now, p);
  const nextInfo = rawNextInfo && partialAtt && ["wait", "tier", "rl", "probe"].includes(rawNextInfo.kind)
    ? {
        ...rawNextInfo,
        label: t("colab.cd_lbl_other_retry"),
        text: rawNextInfo.targetAt != null
          ? colabGrabCountdownText(t("colab.cd_lbl_other_retry"), rawNextInfo.targetAt, now, rawNextInfo.kind)
          : rawNextInfo.text,
      }
    : rawNextInfo;
  const hasAtt = !!(att && !att.paused_only) || gp.lease_frozen || gp.has_reconcile_attention;
  const hasSessionCap = activeTasks.some(t => t && t.last_reason === "session_cap");
  const hasTaskAtt = activeTasks.some(colabGrabTaskNeedsAttention);
  const hasWarn = hasAtt || inRateLimit || hasSessionCap || hasTaskAtt || hasAutoBackoff;
  const titleTxt = colabGrabAttTitle(att) || (
    gp.lease_frozen ? t("colab.supply_lease_frozen_title")
      : gp.has_reconcile_attention ? t("colab.gp_title_reconcile")
      : gp.has_reconcile_block ? t("colab.supply_reconciling_lbl")
      : (inRateLimit ? t("colab.gp_title_rl") : t("colab.gp_title_default"))
  );
  const badgeCls = att?.tripped || gp.lease_frozen || gp.has_reconcile_attention || hasTaskAtt
    ? "b-bad" : (inRateLimit || hasSessionCap || hasAutoBackoff ? "b-warn" : (gp.has_reconcile_block ? "b-mute" : "b-acc"));
  const badgeTxt = gp.lease_frozen ? t("colab.supply_lease_frozen_lbl")
    : (att?.tripped && partialAtt && tripCount > 0)
      ? t(isOwner ? "colab.gp_badge_pending_owner" : "colab.gp_badge_pending_mem", {n: tripCount})
    : att?.tripped ? t(isOwner ? "colab.gp_badge_recover" : "colab.gp_badge_await_owner")
    : (gp.has_reconcile_attention || att?.needs_reconcile) ? t("colab.grab_st_reconcile_lbl")
    : gp.has_reconcile_block ? t("colab.supply_reconciling_badge")
    : inRateLimit ? t("colab.cd_lbl_rl")
    : (hasSessionCap ? t("colab.grab_rsn_session_cap")
      : (allAutoBackoff ? t("colab.grab_st_auto_backoff") : t("colab.gp_badge_active", {n: activeTasks.length || 1})));
  const poolEffTxt = colabGrabTargetsText(_colabEffectiveTargets(gp.targets, gp.ineligible_tiers));
  let headTargetTxt = t("colab.gp_pool_default_targets", {targets: poolEffTxt});
  let headTargetTip = t("colab.gp_pool_default_targets_tip");
  if (activeTasks.length) {
    const uniqTargets = [...new Set(activeTasks.map(task => _colabTaskTargetsText(task, gp.targets, gp.ineligible_tiers)))];
    if (uniqTargets.length === 1) {
      headTargetTxt = uniqTargets[0];
      headTargetTip = uniqTargets[0] === t("colab.targets_none")
        ? t("colab.gp_targets_none_tip", {pool: poolEffTxt})
        : (uniqTargets[0] !== poolEffTxt
          ? t("colab.gp_actual_targets_diff_tip", {pool: poolEffTxt})
          : t("colab.gp_actual_targets_tip"));
    } else {
      headTargetTxt = t("colab.gp_multi_targets");
      headTargetTip = t("colab.gp_multi_targets_tip", {pool: poolEffTxt});
    }
  }
  // 首枪就绪也要启用秒钟，保留原文案。抢救窗与无任务的冷却不触发补读。
  const waiting = activeTasks.some(colabGrabWaiting) && p.provider_online !== false;
  const timed = nextInfo?.targetAt || nextInfo?.kind === "immediate";
  const clock = timed ? ` data-cgrab-cd="${esc(String(nextInfo.targetAt ?? 0))}" data-cgrab-lbl="${esc(nextInfo.label)}"${nextInfo.kind ? ` data-cgrab-kind="${esc(nextInfo.kind)}"` : ""}${waiting ? " data-cgrab-wait" : ""}` : "";
  const cdHtml = nextInfo
    ? `<span class="colab-grab-cd sm${nextInfo.targetAt ? " num" : ""}"${clock}>${esc(nextInfo.text)}</span>`
    : "";
  const coolLive = !att?.account_blocked && !gp.lease_frozen && !p?.provider_frozen;
  const coolWaitAttr = coolLive && waiting ? " data-cgrab-wait" : "";
  const coolHtml = coolEntries.length
    ? (() => {
        const [coolPre, coolPost = ""] = t("colab.gp_cool_row", {items: "\x00"}).split("\x00");
        const items = coolEntries.map(([k, u]) => {
          const tierLbl = colabTierKeyLabel(k);
          const until = Number(u);
          const text = esc(colabGrabCountdownText(tierLbl, until, now, "cool_item"));
          if (!coolLive) return `<span class="num">${text}</span>`;
          return `<span class="num" data-cgrab-cd="${esc(String(until))}" data-cgrab-lbl="${esc(tierLbl)}" data-cgrab-kind="cool_item"${coolWaitAttr}>${text}</span>`;
        }).join(" · ");
        return `<div class="colab-grab-cool sm mut">${esc(coolPre)}${items}${esc(coolPost)}</div>`;
      })()
    : "";
  const unfreezeView = COLAB_UNFREEZE_HOST[p.pool_id] || (CGRAB && CGRAB.pid === p.pool_id ? CGRAB.data : null);
  const unfreezeBtn = colabAllowed(p, "unfreeze") && p.actions.unfreeze.visible && p.actions.unfreeze.confirm
    ? colabConfirmBtn(
      JSON.stringify(["grab-unfreeze", p.pool_id]),
      `data-cp-act="grab-unfreeze" data-cpid="${esc(p.pool_id)}"${busy ? " disabled" : ""}`,
      t("colab.gp_unfreeze"),
      colabUnfreezeImpact(unfreezeView, gp),
      "btn mini-btn pri",
    )
    : "";
  const drawerBtn = isObs ? "" : `<button type="button" class="btn mini-btn" data-drw="${esc(DH.colabGrab(p.pool_id))}">${isOwner ? `${icon("zap")}${esc(t("colab.hd_grab_policy"))}` : esc(t("colab.gp_view_detail"))}</button>`;
  const actCtx = {busy};
  const taskRows = (gp.tasks || []).map(task => {
    const stMeta = colabGrabStatusMeta(task.status, task);
    const reasonMeta = colabGrabReasonMeta(task.last_reason);
    const reasonTag = reasonMeta && task.last_reason === "session_cap"
      ? `<span class="badge ${reasonMeta.cls} tag-sm">${esc(reasonMeta.label)}</span>`
      : "";
    const tTargets = _colabTaskTargetsText(task, gp.targets, gp.ineligible_tiers, {useMatched: true});
    const tryTxt = task.try_count > 0 ? t("colab.gp_try_n", {n: task.try_count}) : t("colab.gp_try_0");
    const errRaw = colabGrabTaskNoteRaw(task, reasonMeta);
    const noteTxt = colabFriendlyErr(errRaw, "");
    const retryTxt = task.next_retry_at && task.next_retry_at > now
      ? t(colabGrabIsAutoBackoff(task) ? "colab.gp_auto_retry_at" : "colab.gp_next_retry", {ts: tsHM(task.next_retry_at)})
      : "";
    const actsHtml = p.actions ? colabGrabActionBtns(p.pool_id, task, actCtx, "card") : "";
    const titleItem = task.project && task.job_name ? `${task.project} / ${task.job_name}` : (task.job_name || task.id);
    const matchMeta = _colabGrabTaskMatchMeta(task);
    const matchTagHtml = _colabManualMatchTagHtml(matchMeta.accel, matchMeta.shortCode, isOwner);
    return `<div class="colab-grab-task" data-cgrab-tid="${esc(task.id)}">
      <div class="colab-grab-task-main">
        <div class="colab-grab-task-top">
          <b>${esc(titleItem)}</b>
          <span class="badge ${stMeta.cls} tag-sm">${esc(stMeta.label)}</span>
          ${reasonTag}
          ${matchTagHtml}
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
    ? `<div class="colab-grab-fallback sm mut">${esc(colabFriendlyErr(att.msg, t("colab.gp_fallback_drawer")))}</div>`
    : "";
  const roHint = !canWriteGrab ? `<span class="badge b-mute tag-sm">${esc(t("colab.gp_readonly"))}</span>` : "";
  const wg = colabWebGuideOf(p, gp);
  const webGuideHtml = wg
    ? `<div class="colab-grab-guide" data-colab-web-guide="${esc(p.pool_id)}"><span class="colab-grab-guide-txt sm">${esc(t("colab.gp_web_guide_msg", {min: wg.minutes, targets: wg.targets_text}))}</span><a class="btn mini-btn colab-grab-guide-link" href="${esc(COLAB_WEB_URL)}" target="_blank" rel="noopener noreferrer">${esc(t("colab.gp_web_guide_btn"))}</a></div>`
    : "";

  return `<div class="colab-grab-panel${hasWarn ? " is-warn" : ""}${att?.tripped || gp.lease_frozen ? " is-bad" : ""}" data-colab-grab-panel="${esc(p.pool_id)}">
    <div class="colab-grab-hd">
      <span class="colab-grab-ico">${icon("zap")}</span>
      <b>${esc(titleTxt)}</b>
      ${helpTip("colab_grab_progress")}
      <span class="badge ${badgeCls} tag-sm">${esc(badgeTxt)}</span>
      <span class="badge b-mute tag-sm" ${tip(headTargetTip)}>${esc(headTargetTxt)}</span>
      ${roHint}
      ${cdHtml}
      <span class="sp"></span>
      <div class="colab-grab-hd-acts">${unfreezeBtn}${drawerBtn}</div>
    </div>
    ${coolHtml}
    ${taskRows ? `<div class="colab-grab-tasks">${taskRows}</div>` : fallbackMsg}
    ${webGuideHtml}
  </div>`;
}

/**
 * 渲染 #/colab 顶部的「待接受 Colab 池邀请」区块（即使当前无任何可用池也必须可见）。
 * 接受弹窗预填本人已有 Google 邮箱（按需从 GET /api/account/google-email 读取），首次必填，允许顺手修改；拒绝无需邮箱。
 */
function colabInvitationsSec() {
  const list = colabInvitationsList();
  const loadErr = LIVE && COLAB_LIVE.err && !list.length
    ? `<div class="rn-err" style="margin-bottom:10px">${esc(COLAB_LIVE.err)} <button type="button" class="lnk" data-cp-act="inv-reload">${esc(t("colab.hist_retry"))}</button></div>`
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
    const accBtn = `<button type="button" class="btn mini-btn pri" data-cp-act="inv-accept-open" data-cpid="${esc(pid)}" data-iid="${esc(iid)}" aria-haspopup="dialog" aria-expanded="${accOpen}"${!canAct || busy ? " disabled" : ""}${!canAct ? ` ${tip(t("colab.inv_accept_tip_ro"))}` : ""}>${esc(t("colab.inv_accept_btn"))}</button>`;
    const accForm = accOpen ? `<div class="aform acc-pop-form colab-inv-form" data-cbinvf="accept" data-cpid="${esc(pid)}" data-iid="${esc(iid)}">
      <b>${esc(t("colab.inv_confirm_title", {label: lbl}))}</b>
      <label>${esc(t("colab.inv_ge_lbl"))}<input class="ain" id="cbinv-ge" type="email" data-pop-field="ge" value="${esc(draftGe)}" placeholder="${esc(t("colab.inv_ge_ph"))}" autocomplete="email" required></label>
      <div class="sm mut">${esc(t("colab.inv_ge_desc"))}</div>
      ${POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}
      <div class="pop-b"><button type="button" class="btn pri" data-cp-act="inv-accept-go" data-cpid="${esc(pid)}" data-iid="${esc(iid)}" ${busy ? "disabled" : ""}>${esc(busy ? t("colab.inv_submitting") : t("colab.inv_confirm_join"))}</button>${popXBtn()}</div>
    </div>` : "";
    const accPop = popConfirm(accBtn, accOpen, accForm, null, true);
    const decPop = canAct
      ? colabConfirmBtn(
          JSON.stringify(["inv-decline", pid, iid]),
          `data-cp-act="inv-decline" data-cpid="${esc(pid)}" data-iid="${esc(iid)}"${busy ? " disabled" : ""}`,
          t("colab.inv_decline_btn"),
          t("colab.inv_decline_impact", {label: lbl, pid}),
          "btn mini-btn",
        )
      : `<button type="button" class="btn mini-btn" disabled ${tip(t("colab.inv_decline_tip_ro"))}>${esc(t("colab.inv_decline_btn"))}</button>`;
    return `<div class="colab-inv-row" data-colab-invite="${esc(iid)}" data-colab-invite-pool="${esc(pid)}">
      <div class="colab-inv-main">
        <div class="colab-inv-top">
          <b>${esc(lbl)}</b>
          <code class="sm">${esc(pid)}</code>
          <span class="badge b-acc tag-sm">${esc(t("colab.inv_status_pending"))}</span>
        </div>
        <div class="sm mut">${esc(t("colab.inv_meta", {ts: inv.invited_at ? tsNear(inv.invited_at) : t("colab.inv_just_now")}))}</div>
      </div>
      <div class="colab-inv-acts">${accPop}${decPop}</div>
    </div>`;
  }).join("");
  return `${loadErr}<section class="card colab-inv-sec" data-colab-inv-sec="1" data-colab-invitations="${list.length}">
    <div class="chd wrap"><b>${esc(t("colab.inv_sec_title"))}</b>${helpTip("colab_invite_drive")}<span class="badge b-acc num">${list.length}</span><span class="sp"></span><span class="sm mut">${esc(t("colab.inv_sec_hint"))}</span></div>
    <div class="colab-inv-list">${rows}</div>
  </section>`;
}

/**
 * 渲染非池主成员的本人 Drive 目录异常/待补邮箱提示条（正常 shared 已就绪态收编至底部 Google Drive 行，此处仅非就绪态渲染）。
 * @param {any} p
 */
function colabMyDriveStrip(p) {
  if (!p || p.is_owner || colabIsObserver(p)) return "";
  const myDrive = colabMyDriveOf(p);
  if (!myDrive) return "";
  const dm = colabDriveShareMeta(myDrive);
  if (dm.state === "shared" && !dm.externalAccess) return "";
  const reasonHtml = dm.reason && !dm.externalAccess ? `<span class="sm mut">· ${esc(dm.reason)}</span>` : "";
  let actHtml = "";
  if (dm.needsEmail) {
    actHtml = colabInlineGoogleEmail(`strip:${p.pool_id}`, {forceEdit: true, saveLabel: t("colab.ge_save"), needEmailPid: p.pool_id});
  } else if (dm.state === "grant_failed" && dm.errorCode === "recipient_invalid") {
    actHtml = colabInlineGoogleEmail(`strip-fix:${p.pool_id}`, {forceEdit: true, saveLabel: t("colab.ck_update_email")});
  }
  return `<div class="colab-mydrive-bar is-${dm.level}" data-colab-mydrive="${esc(p.pool_id)}" data-share-state="${esc(dm.state)}">
    <span class="colab-strip-lbl is-${dm.level} sm">${esc(dm.badge)}</span>
    ${helpTip("colab_auto_sync")}
    <span class="sm mut">${esc(dm.text)}</span>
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
  const tipTxt = t("colab.cli_tip");
  if (outdated) {
    const verPart = version
      ? (latest ? t("colab.cli_outdated_full", {ver: version, min: minVersion, latest}) : t("colab.cli_outdated_min", {ver: version, min: minVersion}))
      : t("colab.cli_min_only", {min: minVersion});
    return {
      kind: "outdated",
      level: "warn",
      badge: t("colab.cli_badge_outdated"),
      text: t("colab.cli_text_outdated", {part: verPart}),
      cmd: COLAB_CLI_UPGRADE_CMD,
      tip: tipTxt,
    };
  }
  const verPart = version ? `${version} → ${latest}` : latest;
  return {
    kind: "update",
    level: "acc",
    badge: t("colab.cli_badge_update"),
    text: t("colab.cli_text_update", {part: verPart}),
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
      <button type="button" class="btn mini-btn" data-copy="${esc(meta.cmd)}" ${tip(meta.tip)}>${esc(t("colab.cli_copy_btn"))}</button>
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
    ? t("colab.up_feat_both")
    : up.driveUpgrade
      ? t("colab.up_feat_drive")
      : t("colab.up_feat_guard");
  const offNote = up.online ? t("colab.up_off_on") : t("colab.up_off_off");
  const msgTxt = t("colab.up_msg", {feat: featTxt, note: offNote});
  return `<div class="colab-supply-banner is-warn colab-upgrade-banner" data-colab-upgrade-banner="${esc(p.pool_id)}">
    <div class="colab-supply-hd">
      <b>${esc(t("colab.up_title"))}</b>
      <span class="badge b-warn tag-sm">${esc(t("colab.drive_badge_upgrade"))}</span>
      ${helpTip("colab_auto_sync")}
      <span class="sp"></span>
      <button type="button" class="btn mini-btn pri" data-copy="${esc(aiPrompt)}" data-colab-upgrade-ai="${esc(p.pool_id)}">${esc(t("colab.up_ai_btn"))}</button>
    </div>
    <div class="colab-supply-msg sm">${esc(msgTxt)}</div>
    ${colabDriveManualFold(p.pool_id, {...ds, upgradeRequired: true}, {cls: "colab-manual-inline", summary: t("colab.up_man_sum")})}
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
  const badge = isSyncOnly ? t("colab.own_s3_sync_todo") : ds.badge;
  const level = isSyncOnly ? "warn" : ds.level;
  const setupCode = isSyncOnly ? "sync_not_ready" : ds.code;
  const desc = isSyncOnly
    ? t("colab.dset_sync_desc")
    : ds.label;
  return `<div class="colab-mydrive-bar colab-drive-setup-bar is-${level}" data-colab-drive-setup="${esc(p.pool_id)}" data-setup-code="${esc(setupCode)}">
    <div class="colab-drive-setup-top">
      <span class="colab-strip-lbl is-${level} sm">${esc(badge)}</span>
      ${helpTip("colab_auto_sync")}
      <span class="sm mut">${esc(t("colab.dset_queue_ok", {desc}))}</span>
      <span class="sp"></span>
      <span class="colab-mydrive-acts"><button type="button" class="btn mini-btn pri" data-copy="${esc(aiPrompt)}" data-colab-drive-ai="${esc(p.pool_id)}">${esc(t("colab.own_s3_copy_ai"))}</button></span>
    </div>
    ${colabDriveManualFold(p.pool_id, ds, {cls: "colab-manual-inline"})}
  </div>`;
}

/**
 * 构造非池主正式成员的「退出该池」操作规格（主卡「更多 ▾」与详情抽屉共用）。
 * @param {any} p
 */
function colabLeavePoolSpec(p) {
  if (!p || p.is_owner || colabIsObserver(p)) return null;
  const canLeave = colabAllowed(p, "leave") && p.actions.leave.confirm;
  const popKey = JSON.stringify(["leave-pool", p.pool_id]);
  const attrs = `data-cp-act="leave-pool" data-cpid="${esc(p.pool_id)}"`;
  const impact = t("colab.leave_impact", {label: p.label || p.pool_id});
  return {
    popKey,
    canLeave,
    attrs,
    impact,
    menuItem: {
      label: t("colab.leave_btn"),
      sub: t("colab.leave_sub"),
      ico: "x",
      danger: true,
      disabled: !canLeave,
      attrs,
      tip: canLeave ? impact : p.actions?.leave?.reason || t("colab.leave_tip_ro"),
    },
    subPop: {
      open: popIs("colab", popKey),
      keep: false,
      body: () => `<b>${esc(t("colab.leave_confirm_title", {label: p.label || p.pool_id}))}</b><div class="rn-note">${esc(impact)}</div>`,
      go: () => `<button type="button" class="btn pri dz" ${attrs} data-cp-yes="1">${esc(t("colab.leave_confirm_go"))}</button>`,
    },
  };
}

/**
 * 将含单个哨兵包裹片段的文案拆为结构化纯文本段（零 HTML 拼接、保留各语言词序）。
 * @param {string} key
 * @param {string} raw
 */
function colabSplitMarkedPart(key, raw) {
  const s = String(raw ?? "");
  const i = s.indexOf("\u0001");
  const j = i >= 0 ? s.indexOf("\u0002", i + 1) : -1;
  if (i < 0 || j < 0) return {key, before: s.replace(/[\u0001\u0002]/g, ""), bold: "", after: ""};
  return {key, before: s.slice(0, i), bold: s.slice(i + 1, j), after: s.slice(j + 1)};
}

/**
 * 构造单张 Colab 池主卡的容量细分条模型（供 Vue 原生渲染与离线 segBar 共用）。
 * @param {any} p
 * @param {Array<any>} liveEntries
 * @param {number} effCap
 */
function colabPoolSlimBarModel(p, liveEntries, effCap) {
  const runSlots = liveEntries.filter(x => (x.host && jobsOf(x.host).length > 0) || ["busy", "running", "start_pending"].includes(x.wc?.state || "")).length;
  const warmIdleSlots = Math.max(0, liveEntries.length - runSlots);
  const grabSub = Number(p.grab_summary?.submitting || 0);
  const manualList = colabManualSessions(p);
  const extCnt = manualList.length;
  const extAdoptCnt = manualList.filter(s => s.adoptable).length;
  const barDenom = Math.max(effCap, runSlots + warmIdleSlots + grabSub + extCnt, 1);
  const segs = [];
  if (runSlots > 0) segs.push({key: "run", w: 100 * runSlots / barDenom, bg: "var(--accent)", tip: t("colab.pc_seg_run", {n: runSlots})});
  if (warmIdleSlots > 0) segs.push({key: "warm", w: 100 * warmIdleSlots / barDenom, bg: "var(--ok)", op: 0.65, tip: t("colab.pc_seg_warm", {n: warmIdleSlots})});
  if (grabSub > 0) segs.push({key: "sub", w: 100 * grabSub / barDenom, bg: "var(--warn)", tip: t("colab.pc_seg_sub", {n: grabSub})});
  if (extCnt > 0) {
    const extTip = extAdoptCnt === extCnt
      ? t("colab.pc_seg_ext", {n: extCnt})
      : t("colab.pc_seg_ext_partial", {n: extCnt, a: extAdoptCnt});
    segs.push({key: "ext", w: 100 * extCnt / barDenom, bg: "var(--muted)", cls: "hatch", tip: extTip});
  }
  return {segs, runSlots, warmIdleSlots, grabSub, extCnt, effCap};
}

/**
 * 构造主卡顶栏唯一关键标识徽标模型。
 * @param {any} p
 * @param {boolean} isObs
 * @param {boolean} shared
 * @param {string} modeTxt
 * @param {any} driveSetup
 * @param {boolean} ownerUpgradeTop
 * @param {boolean} driveNeedsTop
 */
function colabPoolTopTagModel(p, isObs, shared, modeTxt, driveSetup, ownerUpgradeTop, driveNeedsTop) {
  if (isObs) return {text: t("colab.obs_ro_badge"), cls: "badge b-mute tag-sm", ro: true, driveBadgePid: "", tip: ""};
  if (ownerUpgradeTop) {
    return {
      text: t("colab.drive_badge_upgrade"),
      cls: "badge b-warn tag-sm",
      ro: false,
      driveBadgePid: p.pool_id,
      tip: driveSetup.upgradeRequired ? driveSetup.label : t("colab.supply_upgrade_old"),
    };
  }
  if (driveNeedsTop) {
    return {text: driveSetup.badge, cls: `badge b-${driveSetup.level} tag-sm`, ro: false, driveBadgePid: p.pool_id, tip: driveSetup.label};
  }
  return {text: modeTxt, cls: `badge ${shared ? "b-acc" : "b-mute"} tag-sm`, ro: false, driveBadgePid: "", tip: ""};
}

/**
 * 构造主卡顶栏副行结构化片段（零 HTML 拼接）。
 * @param {any} p
 * @param {boolean} shared
 * @param {string} modeTxt
 * @param {any} driveSetup
 * @param {any} upgradeSt
 * @param {boolean} ownerUpgradeTop
 * @param {boolean} driveNeedsTop
 * @param {any} capInfo
 * @param {Array<any>} gpuOrder
 * @param {any} sm
 * @param {any} stale
 * @param {any} exp
 */
function colabPoolSubPartsModel(p, shared, modeTxt, driveSetup, upgradeSt, ownerUpgradeTop, driveNeedsTop, capInfo, gpuOrder, sm, stale, exp) {
  const parts = [];
  if (driveNeedsTop) {
    parts.push({key: "mode", kind: "text", text: modeTxt});
  } else if (!p.is_owner && upgradeSt.needed) {
    parts.push({key: "prov-up", kind: "span", cls: "colab-sub-status is-mute", text: t("colab.pc_sub_prov_up")});
  } else if (!p.is_owner && driveSetup.known && !(driveSetup.ready && (!colabPoolRequiresDriveSync(p) || driveSetup.autoSyncReady))) {
    parts.push({key: "drive-wait", kind: "span", cls: "colab-sub-status is-mute", text: t(driveSetup.ready ? "colab.pc_sub_autosync_wait" : "colab.pc_sub_drive_wait")});
  } else if (driveSetup.known) {
    parts.push({key: "drive-badge", kind: "span", cls: `colab-sub-status is-${driveSetup.level}`, text: driveSetup.badge, driveBadgePid: p.pool_id, tip: driveSetup.label});
  }
  const capCls = capInfo.tone === "warn" ? " is-warn" : capInfo.tone === "acc" ? " is-acc" : "";
  parts.push({key: "cap", kind: "span", cls: `colab-cap-hint${capCls}`, text: capInfo.text, capPid: p.pool_id, tip: capInfo.tip});
  if (gpuOrder.length) parts.push({key: "gpu-order", kind: "text", text: colabGrabTargetsText(gpuOrder)});
  if (shared) parts.push({key: "members", kind: "text", text: t("colab.pc_sub_members", {list: p.members.join(t("colab.sep_comma"))})});
  if (sm.kind !== "ok") parts.push({key: "supply", kind: "text", text: sm.label});
  else if (sm.sessionHint) parts.push({key: "supply", kind: "text", text: sm.sessionHint});
  if (sm.upgradeHint && p.is_owner && !ownerUpgradeTop) parts.push({key: "upgrade-hint", kind: "span", cls: "colab-exp-warn", text: sm.upgradeHint});
  if (stale) {
    if (!p.is_owner) parts.push({key: "stale", kind: "text", text: t("colab.pc_stale_mem")});
    else if (p._legacy_fallback) {
      const sp = colabSplitMarkedPart("stale", t("colab.pc_stale_legacy", {cmd: "\u0001labmon colab sync\u0002"}));
      parts.push({key: "stale", kind: "code-tpl", before: sp.before, code: sp.bold, after: sp.after});
    } else {
      parts.push({key: "stale", kind: "text", text: p.provider_online ? t("colab.pc_stale_on") : t("colab.pc_stale_off")});
    }
  }
  const cuFloor = colabBalanceFloorState(p);
  if (cuFloor.hit && cuFloor.minBal != null) {
    parts.push({key: "cu-floor", kind: "span", cls: "colab-exp-warn", text: t("colab.pc_sub_cu_floor", {cu: fmtCu(cuFloor.minBal)})});
  }
  if (exp && (exp.level === "warn" || exp.level === "bad")) {
    parts.push({key: "exp", kind: "span", cls: `colab-exp-${exp.level}`, text: exp.text});
  }
  return parts;
}

/**
 * 单张 Colab 池主卡唯一视图模型（供在线 v2-colab 与离线单文件共用）。
 * @param {any} p
 * @param {Map<string, any>} hostsById
 * @param {number} now
 */
function colabPoolCardModel(p, hostsById, now) {
  const shared = colabIsShared(p);
  const liveEntries = colabPoolLiveEntries(p, hostsById);
  const effCap = colabEffectiveCap(p);
  const capInfo = colabConcurrencySummary(p, now);
  const slimBar = colabPoolSlimBarModel(p, liveEntries, effCap);
  const modeTxt = shared ? t("colab.pc_mode_shared", {n: p.members.length}) : t("colab.pc_mode_solo");
  const driveSetup = colabDriveSetupMeta(p);
  const upgradeSt = colabProviderUpgradeState(p, driveSetup);
  const isObs = colabIsObserver(p);
  const ownerUpgradeTop = !isObs && !!p.is_owner && upgradeSt.needed;
  const driveNeedsTop = !isObs && !!p.is_owner && (ownerUpgradeTop || (driveSetup.known && !driveSetup.ready));
  const topKeyTag = colabPoolTopTagModel(p, isObs, shared, modeTxt, driveSetup, ownerUpgradeTop, driveNeedsTop);
  const gpuOrder = colabGrabProgressOf(p).targets;
  const stale = colabSyncStale(
    {updated: p.updated, sync_stale: p.sync_stale, rate: p.rate, active: p.active},
    {managed: !p._legacy_fallback, isOwner: !!p.is_owner, providerOnline: !!p.provider_online},
  );
  const checklistHtml = p.is_owner ? colabOwnerChecklistSec(p, liveEntries, now) : colabMemberChecklistSec(p, liveEntries);
  const sm = colabSupplyMeta(p, now);
  const exp = colabExpireFor({expire_at: p.expire_at, effective_expire_at: p.effective_expire_at, lots: p.lots, next_lot: p.next_lot, pre_open: p.pre_open}, now);
  const subParts = colabPoolSubPartsModel(p, shared, modeTxt, driveSetup, upgradeSt, ownerUpgradeTop, driveNeedsTop, capInfo, gpuOrder, sm, stale, exp);
  const bottomHtml = colabTimelineSec(p, hostsById, now) + colabQueueSec(p, hostsById, now) + colabRacksSec(p, liveEntries, now);
  const staleRiskHtml = isObs ? "" : colabStaleRateRiskBanner(p, sm, stale);
  const statsHealthHtml = isObs ? "" : colabStatsHealthBanner(p, {hasStaleRisk: !!staleRiskHtml});
  return {
    poolId: p.pool_id,
    label: p.label,
    helpHtml: helpTip("colab_overview"),
    topKeyTag,
    topActsHtml: colabPoolHeaderActs(p),
    subParts,
    slimBar,
    manualBannerHtml: colabManualAdoptBanner(p, now),
    showActionsMissing: !p.actions || !LIVE,
    obsRoNote: isObs ? t("colab.obs_ro_note") : "",
    supplyBannerHtml: isObs ? "" : colabSupplyBanner(p, now, {surface: "card"}) + staleRiskHtml + statsHealthHtml,
    upgradeBannerHtml: !isObs && p.is_owner ? colabProviderUpgradeBanner(p, driveSetup) : "",
    driveStripHtml: isObs || checklistHtml ? "" : (p.is_owner ? colabDriveSetupStrip(p) : colabMyDriveStrip(p)),
    cliHintHtml: !isObs && p.is_owner ? colabCliVersionStrip(p) : "",
    grabPanelHtml: colabGrabProgressSec(p, now),
    checklistHtml,
    leftBodyHtml: colabMemberSec(p, liveEntries) + colabCompactResBars(p, liveEntries, now),
    rightHistHtml: colabHistPanel(p),
    bottomHtml,
  };
}

/**
 * 从主卡视图模型渲染离线单文件 HTML（1:1 复用同一份数据）。
 * @param {any} m
 */
function colabPoolCardFromModel(m) {
  const sb = m.slimBar;
  const slimLeg = `<div class="pbar-leg colab-slim-leg sm mut">
    <span class="${sb.runSlots ? "" : "is-zero"}"><i class="dot" style="background:var(--accent)"></i>${esc(t("colab.pc_leg_run", {n: sb.runSlots}))}</span>
    <span class="${sb.warmIdleSlots ? "" : "is-zero"}"><i class="dot" style="background:var(--ok);opacity:.72"></i>${esc(t("colab.pc_leg_warm", {n: sb.warmIdleSlots}))}</span>
    <span class="${sb.grabSub ? "" : "is-zero"}"><i class="dot" style="background:var(--warn)"></i>${esc(t("colab.pc_leg_sub", {n: sb.grabSub}))}</span>
    <span class="${sb.extCnt ? "" : "is-zero"}"><i class="dot hatch" style="background:var(--muted)"></i>${esc(t("colab.pc_leg_ext", {n: sb.extCnt}))}</span>
    <span class="sp"></span>
    <span class="num">${esc(t("colab.pc_leg_cap", {cap: sb.effCap}))}</span>
  </div>`;
  const slimBarHtml = `<div class="pool-slim-bar">${segBar(sb.segs, {cls: "bar sm"})}${slimLeg}</div>`;
  const tk = m.topKeyTag;
  const tkAttrs = (tk.ro ? ' data-colab-ro="1"' : "")
    + (tk.driveBadgePid ? ` data-colab-drive-badge="${esc(tk.driveBadgePid)}"` : "")
    + (tk.tip ? ` ${tip(tk.tip)}` : "");
  const topKeyHtml = `<span class="${esc(tk.cls)}"${tkAttrs}>${esc(tk.text)}</span>`;
  const subHtml = `<div class="pool-top-sub colab-pool-sub sm mut">${m.subParts.map(part => {
    if (part.kind === "code-tpl") return `${esc(part.before || "")}${part.code ? `<code>${esc(part.code)}</code>` : ""}${esc(part.after || "")}`;
    if (part.kind === "span") {
      const attrs = (part.driveBadgePid ? ` data-colab-drive-badge="${esc(part.driveBadgePid)}"` : "")
        + (part.capPid ? ` data-colab-cap="${esc(part.capPid)}"` : "")
        + (part.tip ? ` ${tip(part.tip)}` : "");
      return `<span class="${esc(part.cls || "")}"${attrs}>${esc(part.text || "")}</span>`;
    }
    return esc(part.text || "");
  }).join(" · ")}</div>`;
  const supplyBannerHtml = m.obsRoNote
    ? `<div class="lanbar ro-notice" style="margin:8px 14px 0" data-colab-ro-note="1">${esc(m.obsRoNote)}</div>`
    : m.supplyBannerHtml;
  return `<div class="card pool-card colab-pool-card" data-colab-pool="${esc(m.poolId)}">
    <div class="pool-top">
      <div class="chd wrap pool-top-hd">
        <span class="pool-top-l"><b>${esc(m.label)}</b>${m.helpHtml}${copyIdCode(m.poolId, "sm")}${topKeyHtml}</span>
        <span class="pool-top-r"><span class="colab-top-acts">${m.topActsHtml}</span></span>
      </div>
      ${subHtml}
      ${slimBarHtml}
    </div>
    ${m.manualBannerHtml}
    ${m.showActionsMissing ? `<div class="lanbar ro-notice">${esc(t("colab.actions_missing"))}</div>` : ""}
    ${supplyBannerHtml}
    ${m.upgradeBannerHtml}
    ${m.driveStripHtml}
    ${m.cliHintHtml}
    ${m.grabPanelHtml}
    ${m.checklistHtml}
    <div class="pool-ws-grid">
      <div class="pool-ws-left">${m.leftBodyHtml}</div>
      <div class="pool-ws-right">${m.rightHistHtml}</div>
    </div>
    <div class="pool-bottom">${m.bottomHtml}</div>
  </div>`;
}

/** 唯一 Colab 池当前选项卡解析：默认落「我的池」，未开通个人池但有共享池时自动落「共享池」。 */
function colabPageTab(r = route(), model = colabPageModel()) {
  if (r?.tab === "mine" || r?.tab === "shared") return r.tab;
  if (isFullView() && model.sharedByOthers.some(colabIsObserver)) return "shared";
  return !model.mine.length && model.sharedByOthers.length ? "shared" : "mine";
}

/** 构造 Colab 池顶部单选切换条唯一视图模型（≥ 2 个池时展示，结构化片段零 HTML 拼接）。 */
function colabMultiSwitcherModel(realPools, activeId, tab, hostsById, now = (D?.generated || Date.now() / 1000)) {
  if (realPools.length < 2) return null;
  const totSlots = realPools.reduce((a, p) => a + colabPoolLiveEntries(p, hostsById).length, 0);
  const totMax = realPools.reduce((a, p) => a + colabEffectiveCap(p), 0);
  const totQ = realPools.reduce((a, p) => a + (p.waiting_total ?? p.job_counts?.queued ?? 0), 0);
  const totBal = realPools.reduce((a, p) => a + (typeof p.balance === "number" ? p.balance : 0), 0);
  const headParts = [
    colabSplitMarkedPart("active", t("colab.sw_head_active", {used: `\u0001${totSlots}`, max: `${totMax}\u0002`})),
    colabSplitMarkedPart("q", t("colab.sw_head_q", {n: `\u0001${totQ}\u0002`})),
    colabSplitMarkedPart("bal", t("colab.sw_head_bal", {cu: `\u0001${fmtCu(totBal)}\u0002`})),
  ];
  const supplyShort = {
    rescuing: t("colab.supply_rescuing_lbl"),
    release_unconfirmed: t("colab.supply_rel_unconf_lbl"),
    offline_risk: t("colab.sw_short_offline_risk"),
    lease_frozen: t("colab.supply_lease_frozen_lbl"),
    reconciling: t("colab.supply_reconciling_badge"),
    reconcile_failed: t("colab.supply_rec_fail_badge"),
    offline_frozen: t("colab.sw_short_offline"),
    offline_member: t("colab.sw_short_offline"),
    offline: t("colab.sw_short_offline"),
    stale: t("colab.gnext_stale_lbl"),
  };
  const items = realPools.map(p => {
    const liveN = colabPoolLiveEntries(p, hostsById).length;
    const effCap = colabEffectiveCap(p);
    const qN = p.waiting_total ?? p.job_counts?.queued ?? 0;
    const sm = colabSupplyMeta(p, now);
    const hasBal = typeof p.balance === "number" && Number.isFinite(p.balance);
    const balTxt = hasBal ? `${p.balance >= 10 ? Math.round(p.balance) : fmtCu(p.balance)} CU` : "";
    /** @type {"ok"|"warn"|"bad"|"off"|"acc"} */
    let dot = "ok";
    if (sm.level === "bad" || (p.grab_attention && !p.grab_attention.paused_only)) dot = "bad";
    else if (sm.level === "warn" || p.grab_attention?.paused_only) dot = "warn";
    else if (sm.kind !== "ok") dot = liveN > 0 ? "warn" : "off";
    else if (qN > 0 && liveN >= effCap) dot = "warn";
    let meta = "";
    if (sm.kind !== "ok") {
      meta = (Object.prototype.hasOwnProperty.call(supplyShort, sm.kind) ? supplyShort[sm.kind] : "") || sm.label || t("colab.sw_short_offline");
    } else {
      const busy = liveN > 0 || qN > 0 ? t("colab.sw_busy", {live: liveN, q: qN > 0 ? t("colab.sw_busy_q", {n: qN}) : ""}) : "";
      meta = [busy, balTxt].filter(Boolean).join(" · ") || t("colab.mem_act_idle");
    }
    const lbl = p.label || p.pool_id;
    const tipParts = [sm.kind !== "ok" ? sm.label : "", t("colab.sw_head_active", {used: liveN, max: effCap}), t("colab.sw_head_q", {n: qN}), hasBal ? t("colab.sw_tip_bal", {cu: fmtCu(p.balance)}) : ""].filter(Boolean);
    return {
      id: p.pool_id,
      label: lbl,
      href: `#/colab/${tab}/${encodeURIComponent(p.pool_id)}`,
      dot,
      meta,
      tip: t("colab.sw_tip_fmt", {label: lbl, parts: tipParts.join(t("colab.sep_comma"))}),
      active: p.pool_id === activeId,
    };
  });
  return {
    ariaLabel: t("colab.sw_aria"),
    headCountText: t("colab.sw_head_cnt", {n: realPools.length}),
    headHelpHtml: helpTip("colab_overview"),
    headParts,
    items,
  };
}

/**
 * 从切换条视图模型渲染离线 HTML（复用 entitySwitcher）。
 * @param {any} m
 */
function colabMultiSwitcherFromModel(m) {
  if (!m || !m.items || m.items.length < 2) return "";
  const headHtml = `<b>${esc(m.headCountText)}</b>${m.headHelpHtml}`
    + m.headParts.map(pt => `<span class="mut">·</span><span>${esc(pt.before)}${pt.bold ? `<b>${esc(pt.bold)}</b>` : ""}${esc(pt.after)}</span>`).join("");
  const activeId = m.items.find(x => x.active)?.id || "";
  return entitySwitcher({ariaLabel: m.ariaLabel, headHtml, items: m.items, activeId});
}

/**
 * 构造 Colab 一级页（#/colab）唯一视图模型（无副作用；供在线 v2-colab 与离线单文件共用）。
 * 注意：不覆盖 core.js 的纯分组函数 colabPageModel()。
 * @param {any} [r]
 * @param {any} [model]
 */
function colabPageViewModel(r = route(), model = colabPageModel()) {
  const now = D.generated || Date.now() / 1000;
  const {hostsById, shellPool, mine, sharedByOthers} = model;
  const curDrw = r.drw;
  const tab = colabPageTab(r, model);
  const realPools = tab === "shared" ? sharedByOthers : mine;
  const hideBgMsg = (curDrw?.k === "colabedit" && !!(CED?.note || CED?.err))
    || (curDrw?.k === "colabgrab" && !!(CGRAB?.note || CGRAB?.err));
  const msgText = CMSG && !hideBgMsg ? CMSG : "";
  const invHtml = colabInvitationsSec();
  const curPre = realPools.length ? pickEntityItem(realPools, r.item, p => p.pool_id) : null;
  const hideOauthForObs = isFullView() || !!(curPre && colabIsObserver(curPre));
  const oauthAdminHtml = hideOauthForObs ? "" : colabDriveOauthAdminBar();
  if (!realPools.length) {
    let emptyHtml = "";
    let shouldLoadGoogleEmail = false;
    if (tab === "shared") emptyHtml = colabMultiPoolGhostCard(null, "empty");
    else if (sharedByOthers.length) emptyHtml = colabMultiPoolGhostCard(shellPool, "mine");
    else {
      shouldLoadGoogleEmail = !!(LIVE && ME?.account && typeof accLoad === "function" && (!ACC.at?.googleEmail || ACC.googleEmailUser !== ME.name));
      const owner = shellPool?.owner || ME?.name || "me";
      const pid = shellPool?.pool_id || `colab:${owner}`;
      emptyHtml = colabEmptyGuide(pid, shellPool);
    }
    return {
      context: {tab, activePoolId: "", msgText, invHtml, oauthAdminHtml, emptyHtml, pushBannerHtml: "", switcher: null, card: null, sharedGhostHtml: ""},
      shouldLoadGoogleEmail,
      hasPools: false,
    };
  }
  const pushBannerHtml = realPools.some(p => !!p?.is_owner && colabIsShared(p))
    ? pushRecommendBanner({scene: "colab_shared_owner", reason: t("colab.page_push_reason")})
    : "";
  const cur = pickEntityItem(realPools, r.item, p => p.pool_id);
  return {
    context: {
      tab,
      activePoolId: cur.pool_id,
      msgText,
      invHtml,
      oauthAdminHtml,
      emptyHtml: "",
      pushBannerHtml,
      switcher: colabMultiSwitcherModel(realPools, cur.pool_id, tab, hostsById, now),
      card: colabPoolCardModel(cur, hostsById, now),
      sharedGhostHtml: tab === "shared" ? colabMultiPoolGhostCard(null, "invite") : "",
    },
    shouldLoadGoogleEmail: false,
    hasPools: true,
  };
}

/**
 * 执行 Colab 页面渲染时的既有生命周期副作用（离线 colabPage 与在线 buildOverviewColabContext 共用）。
 * @param {any} vm
 * @param {boolean} [resizeTl]
 */
function colabApplyPageEffects(vm, resizeTl = false) {
  if (LIVE && ME?.name) colabEnsureLive(false);
  if (!vm.hasPools) {
    if (COLAB_TL_LAST_PID) {
      delete COLAB_TL_VIEW[COLAB_TL_LAST_PID];
      delete COLAB_TL_MODE[COLAB_TL_LAST_PID];
      delete COLAB_TL_FIT_W[COLAB_TL_LAST_PID];
      COLAB_TL_LAST_PID = null;
    }
    colabGrabClockStop();
    if (vm.shouldLoadGoogleEmail) accLoad("googleEmail");
    return;
  }
  const pid = vm.context.activePoolId;
  if (COLAB_TL_LAST_PID && COLAB_TL_LAST_PID !== pid) {
    delete COLAB_TL_VIEW[COLAB_TL_LAST_PID];
    delete COLAB_TL_MODE[COLAB_TL_LAST_PID];
    delete COLAB_TL_FIT_W[COLAB_TL_LAST_PID];
    if (COLAB_TL_DRAG?.pid === COLAB_TL_LAST_PID) colabTimelineEndDrag(false);
  }
  COLAB_TL_LAST_PID = pid;
  if (LIVE) setTimeout(colabGrabClockSync, 0);
  if (resizeTl && typeof requestAnimationFrame === "function") requestAnimationFrame(() => colabTimelineResize());
}

/**
 * 从页面视图模型渲染离线 HTML。
 * @param {any} ctx
 */
function colabPageFromModel(ctx) {
  const msg = ctx.msgText ? `<div class="rn-state" style="margin-bottom:12px">${esc(ctx.msgText)}</div>` : "";
  const head = msg + ctx.invHtml + ctx.oauthAdminHtml;
  if (ctx.emptyHtml) return head + ctx.emptyHtml;
  return head + ctx.pushBannerHtml + colabMultiSwitcherFromModel(ctx.switcher) + colabPoolCardFromModel(ctx.card) + ctx.sharedGhostHtml;
}

function buildOverviewColabContext(r = route(), model = colabPageModel()) {
  colabHistClear();
  const vm = colabPageViewModel(r, model);
  colabApplyPageEffects(vm, false);
  return vm.context;
}

// 可删：仅离线单文件（无 v2-colab）回退使用，待离线导出迁移至独立静态产物后一并移除。
function colabPage(model = colabPageModel()) {
  colabHistClear();
  const vm = colabPageViewModel(route(), model);
  colabApplyPageEffects(vm, true);
  return colabPageFromModel(vm.context);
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
  const sub = `${q.project || t("colab.lt_proj_fb")} · ${q.host || t("colab.lt_host_fb")}`;
  return dHead(`<span class="fav">${logTermIcon()}</span>`, esc(t("colab.lt_title", {job: q.job || "—"})), esc(sub))
    + `<div class="db"><section class="card">${logTailRenderBody(WLT)}</section></div>`
    + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>${esc(t("common.close"))}</button></div></footer>`;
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
    pool_id: pid, owner: pid.replace(/^colab:/, ""), label: t("colab.default_pool_label", {owner: pid.replace(/^colab:/, "")}),
    members: [pid.replace(/^colab:/, "")], is_owner: true,
    max_concurrent: 5, effective_cap: 5,
    detected_cap: null, detected_cap_at: null, next_probe_at: null,
    default_timeout_min: 360, default_max_cu: null, idle_release_s: COLAB_POOL_DEFAULTS.idle_release_s, require_drive_sync: false,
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
  const initIdleNum = Number(p.idle_release_s ?? COLAB_POOL_DEFAULTS.idle_release_s);
  const initKeep = colabKeepToUnit(Number.isFinite(initIdleNum) ? initIdleNum : COLAB_POOL_DEFAULTS.idle_release_s);
  const initForm = {
    label: String(p.label || ""),
    pack_policy: p.pack_policy ?? COLAB_POOL_DEFAULTS.pack_policy,
    max_concurrent: String(p.max_concurrent ?? 5),
    default_timeout_min: String(p.default_timeout_min ?? 360),
    min_balance_cu: String(p.min_balance_cu ?? ""),
    member_cu_limit: String(p.member_cu_limit ?? ""),
    default_max_cu: p.default_max_cu != null ? String(p.default_max_cu) : "",
    idle_release_s: String(p.idle_release_s ?? COLAB_POOL_DEFAULTS.idle_release_s),
    require_drive_sync: effDriveSync,
    weights: initWeights,
    editW: null,
    expire_at: rawExpStr,
    sub_grant_day: sub.grant_day != null ? String(sub.grant_day) : "",
    sub_monthly_cu: sub.monthly_cu != null ? String(sub.monthly_cu) : "",
    sub_start_date: String(sub.start_date || ""),
    sub_expiry_mode: sub.expiry_mode === "90d" ? "90d" : "monthly",
  };
  const preMembers = D?._colab_members?.[pid] || null;
  const isObs = colabIsObserver(p);
  const isOwner = !isObs && !!p.is_owner;
  const canManageW = colabCanManageWeights(p);
  const needMembers = !isObs && (mode === "members" || !isOwner);
  const needHost = !isObs && mode === "settings";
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
    cuGuardOpen: false,
    advOpen: false,
    idleCustomOpen: !(Number.isFinite(initIdleNum) && COLAB_KEEP_PRESETS.includes(initIdleNum)),
    idleUnit: initKeep.unit,
    idleCustomVal: initKeep.val,
    pickQ: "",
    tokenOnce: null,
    hostView: null,
    hostLoading: LIVE && needHost,
    activeMembers: initActive,
    pendingInvites: Array.isArray(preMembers?.pending) ? [...preMembers.pending] : [],
    revocations: Array.isArray(preMembers?.revocations) ? [...preMembers.revocations] : [],
    inviteDraft: [],
    membersData: preMembers,
    membersLoading: ME?.account && colabHasMembersEntry(p) && needMembers && !preMembers,
    membersErr: null,
    membersReqId: 0,
    memberBusy: {},
    origWeights,
    origForm: {...initForm, weights: {...initWeights}},
    form: initForm,
  };
  if (colabHasMembersEntry(p) && mode === "members") extCandsNeed();
  if (LIVE && needHost) colabLoadHostView(CED);
  if (ME?.account && colabHasMembersEntry(p) && needMembers) colabLoadMembers(CED);
}
async function colabLoadHostView(st) {
  try {
    const r = await api(withScope(colabPoolApi(st.pid, "/host")), {cache: "no-store"});
    const j = await r.json();
    if (CED !== st) return;
    if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
    st.hostView = j;
  } catch (e) {
    st.err = colabFriendlyErr(e.message, t("colab.err_load_host"));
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
    st.membersErr = colabFriendlyErr(e?.message || e, t("colab.err_load_members"));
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
    if (low) map[low] = t("colab.inv_status_pending");
  }
  return map;
}

/** @type {Record<ColabPackPolicy, string>} */
/** @type {Record<string, string>} */
const COLAB_PUB_POLICY_LABELS = {auto_append: "colab.pub_pol_auto_append", submit: "colab.pub_pol_submit", owner_only: "colab.pub_pol_owner_only"};
/** @type {Record<string, string>} */
const COLAB_PUB_POLICY_HINTS = {
  auto_append: "colab.pub_hint_auto_append",
  submit: "colab.pub_hint_submit",
  owner_only: "colab.pub_hint_owner_only",
};
/** @type {Record<string, [string, string]>} */
const COLAB_PUB_STATE_META = {
  pending: ["colab.pub_st_pending", "b-acc"],
  approved: ["colab.pub_st_approved", "b-ok"],
  copying: ["colab.pub_st_copying", "b-acc"],
  finalizing: ["colab.pub_st_finalizing", "b-acc"],
  failed: ["colab.pub_st_failed", "b-bad"],
  uncertain: ["colab.pub_st_uncertain", "b-warn"],
  published: ["colab.pub_st_published", "b-ok"],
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
  const srvPolicyRaw = String(p?.public_policy || "auto_append");
  if (st?.publicPolicyOverride && srvPolicyRaw !== st.publicPolicyOverride.snapVal) {
    st.publicPolicyOverride = null;
  }
  const curPolicyRaw = String(st?.publicPolicyOverride?.value || srvPolicyRaw);
  const curPolicy = Object.prototype.hasOwnProperty.call(COLAB_PUB_POLICY_LABELS, curPolicyRaw) ? curPolicyRaw : "auto_append";
  const rawSubs = Array.isArray(p?.public_submissions) ? p.public_submissions : [];
  const curSig = colabPubSubsSig(rawSubs);
  if (st?.publicDrop && curSig !== st.publicDrop.snapSig) {
    st.publicDrop = null;
  }
  if (st?.publicApprove && curSig !== st.publicApprove.snapSig) {
    st.publicApprove = null;
  }
  const dropSet = st?.publicDrop ? new Set(st.publicDrop.keys) : null;
  const apvSet = st?.publicApprove ? new Set(st.publicApprove.keys) : null;
  const subs = rawSubs
    .filter((/** @type {any} */ r) => !dropSet || !dropSet.has(`${String(r?.user || "").toLowerCase()}\0${String(r?.resource || "")}`))
    .map((/** @type {any} */ r) => (apvSet && apvSet.has(`${String(r?.user || "").toLowerCase()}\0${String(r?.resource || "")}`) ? {...r, state: "approved", error: null} : r));
  const shouldShow = isOwner || canEditPolicy || subs.length > 0 || p?.public_policy != null || !!p?.public_drive;
  if (!shouldShow) return "";
  const dis = !LIVE || !canEditPolicy || st.busy || !!st.pubBusy ? " disabled" : "";
  const policyCtrl = canEditPolicy
    ? `<div class="seg form-seg colab-pub-seg" role="radiogroup" aria-label="${esc(t("colab.pub_aria"))}">${Object.entries(COLAB_PUB_POLICY_LABELS).map(([k, key]) => {
        const on = curPolicy === k;
        return `<button type="button" role="radio" aria-checked="${on}" class="${on ? "on" : ""}" data-ced="public-policy" data-v="${k}"${dis}>${esc(t(key))}</button>`;
      }).join("")}</div>`
    : `<span class="badge b-mute">${esc(t(COLAB_PUB_POLICY_LABELS[curPolicy]))}</span>`;
  const usage = isOwner && p?.public_drive?.usage ? p.public_drive.usage : null;
  const usageLine = usage ? `<div class="sm mut">${esc(t("colab.pub_usage", {n: Number(usage.active) || 0, last: usage.last_used_at ? t("colab.pub_usage_last", {ts: tsNear(usage.last_used_at)}) : ""}))}</div>` : "";
  const subRows = subs.map((/** @type {any} */ row) => {
    const u = String(row?.user || "");
    const res = String(row?.resource || "");
    const stKey = String(row?.state || "pending");
    const hit = COLAB_PUB_STATE_META[stKey];
    const [stLbl, stCls] = hit ? [t(hit[0]), hit[1]] : [stKey, "b-mute"];
    const canApprove = !!p.actions && colabAllowed(row, "approve") && !apvSet?.has(`${u.toLowerCase()}\0${res}`);
    const busyDis = st.busy || st.pubBusy ? " disabled" : "";
    const acts = [];
    if (canApprove) {
      const apvDis = st.busy || st.pubBusy || st.publicPolicyOverride ? " disabled" : "";
      const apvTip = curPolicy === "owner_only" ? ` ${tip(t("colab.pub_hint_owner_only"))}` : "";
      acts.push(`<button type="button" class="btn pri mini-btn" data-ced="pub-approve" data-u="${esc(u)}" data-res="${esc(res)}"${apvDis}${apvTip}>${esc(t("colab.pub_approve_btn"))}</button>`);
    }
    if (p.actions && colabAllowed(row, "reject") && row.actions.reject.confirm) {
      acts.push(colabConfirmBtn(
        JSON.stringify(["pub-reject", st.pid, u, res]),
        `data-ced="pub-reject" data-u="${esc(u)}" data-res="${esc(res)}"${busyDis}`,
        t("colab.pub_reject_btn"),
        t("colab.pub_reject_impact", {user: u, res}),
        "btn mini-btn dz",
      ));
    } else if (p.actions && colabAllowed(row, "withdraw") && row.actions.withdraw.confirm) {
      acts.push(colabConfirmBtn(
        JSON.stringify(["pub-withdraw", st.pid, res]),
        `data-ced="pub-withdraw" data-res="${esc(res)}"${busyDis}`,
        t("colab.pub_withdraw_btn"),
        t("colab.pub_withdraw_impact", {res}),
        "btn mini-btn",
      ));
    }
    const actHtml = acts.join("");
    return `<div class="colab-pub-row" data-colab-pub-sub="${esc(res)}">
      <div class="colab-pub-info">
        <div class="colab-pub-top"><code class="sm">${esc(res)}</code><span class="badge ${stCls} tag-sm">${esc(stLbl)}</span></div>
        <div class="sm mut">${esc(t("colab.pub_submitter", {user: u || owner}))}${row?.updated_at ? ` · ${esc(tsNear(row.updated_at))}` : ""}${row?.error ? ` · ${esc(row.error)}` : ""}</div>
      </div>
      ${actHtml ? `<div class="colab-pub-acts">${actHtml}</div>` : ""}
    </div>`;
  }).join("");
  const subEmpty = `<div class="sm mut">${esc(t("colab.pub_empty"))}</div>`;
  const hasWaitingPub = subs.some((/** @type {any} */ x) => x?.state === "pending" || x?.state === "approved" || x?.state === "failed");
  const pubProviderReady = p?.provider_online === true && p?.drive_public_ready === true;
  const ownerPubTip = isOwner && curPolicy !== "owner_only" && hasWaitingPub
    ? `<div class="sm mut" style="margin-top:6px">${pubProviderReady
        ? esc(t("colab.pub_owner_tip_online"))
        : t("colab.pub_owner_tip_offline", {cmd: `<code>labmon colab drive publish ${esc(st.pid)}</code>`})}</div>`
    : "";
  return `<section class="card" data-colab-pub-sec="1">
    <div class="chd wrap"><b>${esc(t("colab.pub_sec_title"))}</b>${subs.length ? `<span class="badge b-acc tag-sm num">${subs.length}</span>` : ""}</div>
    <div class="colab-adv-sec">
      <div class="colab-adv-sec-hd"><span class="colab-field-lbl">${esc(t("colab.pub_policy_lbl"))}</span>${policyCtrl}</div>
      <span class="sm mut">${esc(COLAB_PUB_POLICY_HINTS[curPolicy] ? t(COLAB_PUB_POLICY_HINTS[curPolicy]) : "")}</span>
      ${usageLine}
    </div>
    <div class="colab-pub-list">${subRows || subEmpty}</div>
    ${ownerPubTip}
  </section>`;
}

/** @type {Record<string, string>} */
const COLAB_PACK_LABELS = {pool: "colab.pack_pool", same_user: "colab.pack_same_user", off: "colab.pack_off"};
/** @type {Record<ColabPackPolicy, string>} */
const COLAB_PACK_HINTS = {
  pool: "colab.pack_hint_pool",
  same_user: "colab.pack_hint_same_user",
  off: "colab.pack_hint_off",
};
/** @param {string} k */
function colabPackHintHtml(k) {
  const key = COLAB_PACK_HINTS[/** @type {ColabPackPolicy} */ (k)];
  return key ? esc(t(key, {flag: "\0FLAG\0"})).replace("\0FLAG\0", "<code>excl=gpu</code>") : "";
}

/** @param {any} raw */
function colabFmtCuLimit(raw) {
  const n = Number(raw);
  return Number.isFinite(n) && n > 0 ? String(+(n.toFixed(2))) : String(raw ?? "").trim();
}

/** @param {any} f */
function colabCuGuardSummary(f) {
  const parts = [];
  const floor = String(f.min_balance_cu ?? "").trim();
  if (floor !== "" && Number(floor) > 0) parts.push(t("colab.cu_guard_sum_floor", {v: colabFmtCuLimit(floor)}));
  const member = String(f.member_cu_limit ?? "").trim();
  if (member !== "" && Number(member) > 0) parts.push(t("colab.cu_guard_sum_member", {v: colabFmtCuLimit(member)}));
  const legacy = String(f.default_max_cu ?? "").trim();
  if (legacy !== "" && Number(legacy) > 0) parts.push(t("colab.cu_guard_sum_legacy", {v: colabFmtCuLimit(legacy)}));
  return parts.length ? parts.join(" · ") : t("colab.cu_guard_sum_none");
}

/** @type {ReadonlyArray<number>} */
const COLAB_KEEP_PRESETS = [600, 3600, 21600, 86400];
const COLAB_KEEP_PRESET_KEYS = {
  600: "colab.keep_p_10m",
  3600: "colab.keep_p_1h",
  21600: "colab.keep_p_6h",
  86400: "colab.keep_p_24h",
};
/**
 * 统一格式化 Colab 热卡保留时长（预设、自定义精确回显与只读展示共用）。
 * @param {number | string | null | undefined} raw
 */
function colabKeepDurText(raw) {
  const s = Number(raw);
  if (!Number.isFinite(s) || s < 0) return "—";
  const sec = Math.round(s);
  if (sec === 0) return t("colab.keep_val_zero");
  if (Object.prototype.hasOwnProperty.call(COLAB_KEEP_PRESET_KEYS, sec)) {
    return t(COLAB_KEEP_PRESET_KEYS[/** @type {keyof typeof COLAB_KEEP_PRESET_KEYS} */ (sec)]);
  }
  if (sec % 3600 === 0) return t("colab.keep_val_h", {n: sec / 3600});
  if (sec % 60 === 0) return t("colab.keep_val_m", {n: sec / 60});
  return t("colab.keep_val_s", {n: sec});
}
/**
 * 根据秒数推导自定义热卡保留输入的单位与显示值（不改写原秒数）。
 * @param {number} sec
 * @param {"m" | "h"} [forceUnit]
 * @returns {{unit: "m" | "h", val: string}}
 */
function colabKeepToUnit(sec, forceUnit) {
  if (!Number.isFinite(sec) || sec < 0) return {unit: forceUnit || "m", val: ""};
  const clean = Math.round(sec);
  const unit = forceUnit || (clean > 0 && clean % 3600 === 0 ? "h" : "m");
  const mult = unit === "h" ? 3600 : 60;
  if (clean === 0) return {unit, val: "0"};
  const exact = clean / mult;
  if (clean % mult === 0) return {unit, val: String(exact)};
  const rounded = +(exact.toFixed(2));
  return {unit, val: String(rounded > 0 ? rounded : +(exact.toFixed(4)))};
}
/**
 * 将自定义输入与单位换算为后端 idle_release_s 整数秒字符串（空串保留供校验）。
 * @param {string} rawVal
 * @param {"m" | "h"} unit
 * @returns {string}
 */
function colabKeepFromUnit(rawVal, unit) {
  const s = String(rawVal ?? "").trim();
  if (s === "") return "";
  const n = Number(s);
  if (!Number.isFinite(n)) return s;
  return String(Math.round(n * (unit === "h" ? 3600 : 60)));
}
/** @param {string} rawIdle */
function colabKeepZeroWarnHtml(rawIdle) {
  return rawIdle === "0"
    ? `<div class="colab-keep-warn sm" data-colab-keep-zero="1">${esc(t("colab.ed_keep_zero_warn"))}</div>`
    : "";
}
/**
 * @param {string} rawVal
 * @param {"m" | "h"} unit
 * @param {string} rawIdle
 */
function colabKeepExactText(rawVal, unit, rawIdle) {
  const s = String(rawVal ?? "").trim();
  const secStr = String(rawIdle ?? "").trim();
  if (!s || !/^\d+$/.test(secStr)) return "";
  const sec = Number(secStr);
  if (sec <= 0 || sec > 86400) return "";
  const mult = unit === "h" ? 3600 : 60;
  return Math.abs(Number(s) * mult - sec) > 0.5 ? ` · ${t("colab.ed_keep_exact", {dur: colabKeepDurText(sec)})}` : "";
}
/** @param {any} f */
function colabAdvSummary(f) {
  return t("colab.adv_summary", {tm: f.default_timeout_min || 360});
}
function colabCanEdit(pid) {
  const p = colabPoolsList().find(x => x.pool_id === pid);
  return colabAllowed(p, "edit_config");
}
/**
 * 统一解析编辑抽屉当前正式成员权重行与均分状态（严禁把待接受邀请或邀请草稿计入权重）。
 * previewEdit=true 时用正在输入的内联 editW.val 仅做预览计算，不改写正式草稿 form.weights。
 * @param {any} st
 * @param {any} p
 * @param {string} owner
 * @param {{previewEdit?: boolean}} [opts]
 */
function colabWeightRows(st, p, owner, opts = {}) {
  const f = st.form;
  const members = [owner, ...(st.activeMembers || [])];
  const wMap = f.weights || {};
  const editW = opts.previewEdit ? f.editW : null;
  const rows = members.map(u => {
    const low = u.toLowerCase();
    const rawVal = editW?.user === low ? editW.val : (wMap[low] ?? "1");
    const raw = String(rawVal).trim();
    const num = raw === "" ? 1 : Number(raw);
    const effW = Number.isFinite(num) && num > 0 && num <= 1000 ? +(num.toFixed(3)) : 1;
    const cu7d = colabMemberLookup(p?.member_cu_7d, u, 0);
    return {user: u, name: u, weight: effW, raw: rawVal, cu7d, isOwner: low === owner.toLowerCase()};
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
        formulaTip: t("colab.w_formula_tip"),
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
    ? `<button type="button" class="btn mini-btn" data-ced="w-reset"${!LIVE || st.busy || !anyCustom ? " disabled" : ""} ${tip(anyCustom ? t("colab.w_reset_tip_on") : t("colab.w_reset_tip_off"))}>${esc(t("colab.w_reset_btn"))}</button>`
    : "";
  const listHtml = rows.map((r, idx) => {
    const col = poolMemColor(r.user, idx);
    const pct = totW > 0 ? Math.round(100 * r.weight / totW) : 0;
    const roleTag = r.isOwner ? `<span class="badge b-mute tag-sm">${esc(t("colab.role_owner"))}</span>` : "";
    const low = r.user.toLowerCase();
    const editing = st.form?.editW?.user === low;
    const dnTo = wStep(r.weight, -1), upTo = wStep(r.weight, 1);
    const mid = editing
      ? `<input type="text" inputmode="decimal" class="num win" data-cedwin="${esc(r.user)}" value="${esc(st.form.editW.val)}" aria-label="${esc(t("colab.w_input_aria", {user: r.user}))}" autocomplete="off">`
      : `<button type="button" class="num wval" data-ced="pwe" data-u="${esc(r.user)}" aria-label="${esc(t("colab.w_edit_aria", {user: r.user}))}"${wDis} ${tip(t("member.sh_weight_edit_tip"))}>×${wtxt(r.weight)}</button>`;
    const cap = `<span class="flag wcap pw-cap"><button type="button" class="btn wb" data-ced="pwd" data-u="${esc(r.user)}" aria-label="${esc(t("colab.w_step_down"))}"${!LIVE || !canEditWeights || st.busy || dnTo == null ? " disabled" : ""} ${tip(dnTo == null ? t("colab.w_step_min") : t("member.sh_weight_to", {what: t("colab.w_step_down"), to: wtxt(dnTo)}))}>−</button>${mid}<button type="button" class="btn wb" data-ced="pwu" data-u="${esc(r.user)}" aria-label="${esc(t("colab.w_step_up"))}"${!LIVE || !canEditWeights || st.busy || upTo == null ? " disabled" : ""} ${tip(upTo == null ? t("colab.w_step_max") : t("member.sh_weight_to", {what: t("colab.w_step_up"), to: wtxt(upTo)}))}>+</button></span>`;
    return `<div class="colab-w-row">
      <div class="colab-w-who">
        <span class="colab-w-nm"><i class="dot" style="background:${col}"></i><b>${esc(r.user)}</b>${roleTag}</span>
        <span class="colab-w-cu sm mut num">${esc(t("colab.w_cu7d", {cu: fmtCu(r.cu7d)}))}</span>
      </div>
      <div class="colab-w-ctl">
        <span class="colab-w-pct sm mut num" data-cedw-pct="${esc(r.user)}">${pct}%</span>
        ${cap}
      </div>
    </div>`;
  }).join("");
  const roleBadge = !isOwner && canEditWeights ? `<span class="badge b-ok tag-sm">${esc(t("colab.w_admin_badge"))}</span>` : "";
  return `<section class="card" data-colab-weights="1">
    <div class="chd wrap"><b>${esc(t("colab.w_sec_title"))}</b>${helpTip("colab_weights")}<span class="badge ${anyCustom ? "b-ok" : "b-mute"}" data-cedw-badge="1">${esc(anyCustom ? t("colab.w_badge_custom") : t("colab.w_badge_equal"))}</span>${roleBadge}<span class="sp"></span>${resetBtn}</div>
    <div class="sm mut" style="margin-bottom:8px">${esc(t("colab.w_desc"))}</div>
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
      return {err: t("colab.w_err_range", {m})};
    }
    const rounded = +(n.toFixed(3));
    if (rounded <= 0) {
      return {err: t("colab.w_err_round", {m})};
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
 * 渲染编辑抽屉基础配置内的安全并发上限区块：池主可设置上限，非池主仅只读展示并发摘要。
 * @param {any} st
 * @param {any} p
 * @param {boolean} isOwner
 * @param {string} dis
 * @param {number} now
 */
function colabEditCapSec(st, p, isOwner, dis, now) {
  const f = st.form, orig = st.origForm;
  const capInfo = colabConcurrencySummary(p || {
    max_concurrent: Number(f.max_concurrent || 1),
    effective_cap: Number(f.max_concurrent || 1),
    detected_cap: null,
  }, now);
  if (!isOwner) {
    return `<div class="colab-cap-sec is-ro" data-colab-cap-ro="1">
      <div class="colab-cap-hd"><b class="sm">${esc(t("colab.cap_ro_title"))}</b>${helpTip("colab_cap")}<span class="badge b-mute tag-sm num">${esc(t("colab.cap_ro_eff", {n: capInfo.effCap}))}</span></div>
      <div class="sm mut">${esc(capInfo.text)}</div>
    </div>`;
  }
  const capDirty = String(f.max_concurrent ?? "").trim() !== String(orig.max_concurrent ?? "").trim();
  const probeLine = capInfo.hasDetected
    ? `<div class="colab-cap-probe sm${capInfo.tone === "warn" ? " is-warn" : ""}" data-colab-cap-probe="1">
        <span>${esc(capInfo.text)}</span>${capDirty ? `<span class="mut">${esc(t("colab.cap_probe_dirty"))}</span>` : ""}
      </div>`
    : "";
  return `<div class="colab-cap-sec" data-colab-cap-edit="1">
    <div class="colab-cap-hd"><b class="sm">${esc(t("colab.cap_ro_title"))}</b>${helpTip("colab_cap")}</div>
    <div class="colab-cap-row">
      <label class="colab-cap-in-lbl">
        <span data-colab-cap-lbl="1">${esc(t("colab.cap_lbl_auto"))}</span>
        <input class="ain num" type="number" min="1" max="16" step="1" data-cedf="max_concurrent" value="${esc(f.max_concurrent)}"${dis}>
      </label>
      <div class="colab-cap-desc sm mut">${esc(t("colab.cap_desc_auto"))}</div>
    </div>
    ${probeLine}
  </div>`;
}
/**
 * 渲染编辑抽屉主区「热卡保留」区块：池主可选预设/自定义（分钟/小时换算），非池主只读复用同一时长格式。
 * @param {any} st
 * @param {boolean} isOwner
 * @param {string} dis
 */
function colabEditKeepSec(st, isOwner, dis) {
  const f = st.form;
  const rawIdle = String(f.idle_release_s ?? "").trim();
  if (!isOwner) {
    return `<div class="colab-cap-sec colab-keep-sec is-ro" data-colab-keep-ro="1">
      <div class="colab-cap-hd"><b class="sm">${esc(t("colab.ed_keep_title"))}</b><span class="badge b-mute tag-sm num">${esc(colabKeepDurText(rawIdle))}</span></div>
      <div class="colab-keep-note">${esc(t("colab.ed_keep_note"))}</div>
    </div>`;
  }
  const idleNum = /^\d+$/.test(rawIdle) ? Number(rawIdle) : NaN;
  const isPreset = Number.isInteger(idleNum) && COLAB_KEEP_PRESETS.includes(idleNum);
  const customOpen = !!st.idleCustomOpen || (rawIdle !== "" && !isPreset);
  const unit = st.idleUnit === "h" ? "h" : "m";
  const customVal = st.idleCustomVal != null ? String(st.idleCustomVal) : colabKeepToUnit(idleNum, unit).val;
  const segBtns = [
    ...COLAB_KEEP_PRESETS.map(sec => [String(sec), t(COLAB_KEEP_PRESET_KEYS[/** @type {keyof typeof COLAB_KEEP_PRESET_KEYS} */ (sec)])]),
    ["custom", t("colab.ed_keep_custom")],
  ].map(([val, lbl]) => {
    const on = val === "custom" ? customOpen : (!customOpen && idleNum === Number(val));
    return `<button type="button" role="radio" aria-checked="${on}" class="${on ? "on" : ""}" data-ced="idle_preset" data-v="${val}"${dis}>${esc(lbl)}</button>`;
  }).join("");
  const rangeKey = unit === "h" ? "colab.ed_keep_range_h" : "colab.ed_keep_range_m";
  const customRow = customOpen
    ? `<div class="colab-keep-custom" data-colab-keep-custom="1">
        <div class="seg colab-keep-unit" role="radiogroup" aria-label="${esc(t("colab.ed_keep_unit_aria"))}">
          <button type="button" role="radio" aria-checked="${unit === "m"}" class="${unit === "m" ? "on" : ""}" data-ced="idle_unit" data-v="m"${dis}>${esc(t("colab.ed_keep_unit_m"))}</button>
          <button type="button" role="radio" aria-checked="${unit === "h"}" class="${unit === "h" ? "on" : ""}" data-ced="idle_unit" data-v="h"${dis}>${esc(t("colab.ed_keep_unit_h"))}</button>
        </div>
        <input class="ain num colab-keep-in" type="number" min="0" max="${unit === "h" ? 24 : 1440}" step="any" data-cedf="idle_custom" value="${esc(customVal)}" aria-label="${esc(t("colab.ed_keep_in_aria"))}"${dis}>
        <span class="colab-field-hint" id="ced-keep-range">${esc(t(rangeKey))}${esc(colabKeepExactText(customVal, unit, rawIdle))}</span>
      </div>`
    : "";
  return `<div class="colab-cap-sec colab-keep-sec" data-colab-keep-edit="1">
    <div class="colab-cap-hd"><b class="sm">${esc(t("colab.ed_keep_title"))}</b></div>
    <div class="seg form-seg colab-keep-seg" role="radiogroup" aria-label="${esc(t("colab.ed_keep_aria"))}">${segBtns}</div>
    ${customRow}
    <div id="ced-keep-warn" class="colab-keep-warn-slot">${colabKeepZeroWarnHtml(rawIdle)}</div>
    <div class="colab-keep-note">${esc(t("colab.ed_keep_note"))}</div>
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
  const canWrite = colabAllowed(p, "manage_members") && !st.busy;
  const canShare = colabAllowed(p, "manage_sharing") && !st.busy;

  if (!canViewAdminMembers) {
    const myDrive = colabMyDriveOf(p);
    const myDriveHtml = myDrive ? (() => {
      const dm = colabDriveShareMeta(myDrive);
      const linkBtn = dm.webViewLink
        ? `<a class="btn mini-btn" href="${esc(dm.webViewLink)}" target="_blank" rel="noopener noreferrer">${esc(t("colab.mem_open_drive"))}</a>`
        : (dm.needsEmail ? `<a class="btn mini-btn pri" href="#/me">${esc(t("colab.mem_go_me"))}</a>` : "");
      return `<div class="colab-mem-row" data-colab-self-drive="1">
        <div class="colab-mem-info"><b>${esc(t("colab.mem_my_dir"))}</b><span class="badge b-${dm.level} tag-sm">${esc(dm.badge)}</span><span class="sm mut">${esc(dm.reason || dm.text)}</span></div>
        ${linkBtn ? `<div class="colab-mem-acts">${linkBtn}</div>` : ""}
      </div>`;
    })() : "";
    const leaveSpec = colabLeavePoolSpec(p);
    const leaveHtml = leaveSpec ? `<div class="colab-leave-row">
      <div class="sm mut">${esc(t("colab.mem_leave_desc"))}</div>
      ${leaveSpec.canLeave
        ? colabConfirmBtn(
            leaveSpec.popKey,
            `data-ced="leave-pool"`,
            t("colab.leave_btn"),
            leaveSpec.impact,
            "btn mini-btn dz",
          )
        : `<button type="button" class="btn mini-btn dz" disabled ${tip(t("colab.leave_tip_ro"))}>${esc(t("colab.leave_btn"))}</button>`}
    </div>` : "";
    return `<section class="card" data-colab-members-ro="1" data-colab-mem-sec="1">
      <div class="chd"><b>${esc(t("colab.mem_ro_title"))}</b>${helpTip("colab_invite_drive")}<span class="badge ${activeCount > 1 ? "b-acc" : "b-mute"}">${esc(t("colab.mem_ro_cnt", {n: activeCount}))}</span></div>
      <div class="sm">${t("colab.mem_ro_list", {list: `<b>${esc((p?.members || [owner]).join(t("colab.sep_comma")))}</b>`})}</div>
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
      : (isOwnRow ? "" : `<span class="sm mut">${esc(t("colab.mem_no_email"))}</span>`);
    let shareHtml = "";
    let pubShareHtml = "";
    let retryBtn = "";
    if (!isOwnRow && m.drive_share) {
      const dm = colabDriveShareMeta(m.drive_share);
      shareHtml = `<span class="badge b-${dm.level} tag-sm">${esc(dm.badge)}</span>`;
      if (dm.reason) shareHtml += `<span class="colab-mem-reason sm mut">${esc(dm.reason)}</span>`;
      if (isOwner && dm.canRetry) {
        retryBtn = `<button type="button" class="btn mini-btn" data-ced="retry-share" data-u="${esc(u)}"${!canShare || rowBusy ? " disabled" : ""}>${esc(rowBusy ? t("colab.mem_processing") : t("colab.mem_retry_share"))}</button>`;
      }
    }
    if (!isOwnRow && m.public_share) {
      const pm = colabDriveShareMeta(m.public_share);
      pubShareHtml = `<span class="badge b-${pm.level} tag-sm" data-colab-pub-share="${esc(u)}"${pm.reason || pm.text ? ` ${tip(pm.reason || pm.text)}` : ""}>${esc(t("colab.mem_pub_share_pfx", {badge: pm.badge}))}</span>`;
    }
    const rmBtn = !isOwnRow && isOwner
      ? colabConfirmBtn(
          JSON.stringify(["remove-member", st.pid, u]),
          `data-ced="remove-member" data-u="${esc(u)}"${!canWrite || rowBusy ? " disabled" : ""}`,
          t("colab.mem_remove_btn"),
          t("colab.mem_remove_impact", {u}),
          "btn mini-btn dz",
        )
      : "";
    return `<div class="colab-mem-row" data-colab-active-member="${esc(u)}">
      <div class="colab-mem-info">
        <div class="colab-mem-top"><b>${esc(u)}</b>${isOwnRow ? `<span class="badge b-mute tag-sm">${esc(t("colab.role_owner"))}</span>` : ""}${emailTxt}${shareHtml}${pubShareHtml}</div>
      </div>
      ${retryBtn || rmBtn ? `<div class="colab-mem-acts">${retryBtn}${rmBtn}</div>` : ""}
    </div>`;
  }).join("");

  const pendHtml = pendList.length ? `<div class="colab-mem-sub" data-colab-pending-sec="1">
    <div class="colab-mem-sub-hd"><b class="sm">${esc(t("colab.mem_pend_title"))}</b><span class="badge b-acc tag-sm num">${pendList.length}</span><span class="sm mut">${esc(t("colab.mem_pend_hint"))}</span></div>
    <div class="colab-mem-list">${pendList.map(inv => {
      const u = String(inv.user || "");
      const iid = String(inv.invite_id || "");
      const rowBusy = !!st.memberBusy?.[iid];
      const wdBtn = isOwner
        ? colabConfirmBtn(
            JSON.stringify(["withdraw-invite", st.pid, iid]),
            `data-ced="withdraw-invite" data-iid="${esc(iid)}" data-u="${esc(u)}"${!canWrite || rowBusy ? " disabled" : ""}`,
            t("colab.mem_withdraw_btn"),
            t("colab.mem_withdraw_impact", {u}),
            "btn mini-btn",
          )
        : "";
      return `<div class="colab-mem-row" data-colab-pending-invite="${esc(iid)}">
        <div class="colab-mem-info"><div class="colab-mem-top"><b>${esc(u)}</b><span class="badge b-acc tag-sm">${esc(t("colab.inv_status_pending"))}</span><span class="sm mut">${esc(t("colab.mem_invited_at", {ts: inv.invited_at ? tsNear(inv.invited_at) : t("colab.inv_just_now")}))}</span></div></div>
        ${wdBtn ? `<div class="colab-mem-acts">${wdBtn}</div>` : ""}
      </div>`;
    }).join("")}</div>
  </div>` : "";

  const revHtml = revList.length ? `<div class="colab-mem-sub" data-colab-revocations-sec="1">
    <div class="colab-mem-sub-hd"><b class="sm">${esc(t("colab.mem_rev_title"))}</b><span class="badge b-warn tag-sm num">${revList.length}</span><span class="sm mut">${esc(t("colab.mem_rev_hint"))}</span></div>
    <div class="colab-mem-list">${revList.map(rv => {
      const u = String(rv.user || "");
      const dm = colabDriveShareMeta(rv.drive_share);
      const rowBusy = !!st.memberBusy?.[u];
      const retryBtn = isOwner && dm.canRetry
        ? `<button type="button" class="btn mini-btn" data-ced="retry-share" data-u="${esc(u)}"${!canShare || rowBusy ? " disabled" : ""}>${esc(rowBusy ? t("colab.mem_processing") : t("colab.mem_retry_revoke"))}</button>`
        : "";
      return `<div class="colab-mem-row" data-colab-revocation="${esc(u)}">
        <div class="colab-mem-info"><div class="colab-mem-top"><b>${esc(u)}</b><span class="badge b-${dm.level} tag-sm">${esc(dm.badge)}</span><span class="colab-mem-reason sm mut">${esc(dm.reason || dm.text)}</span></div></div>
        ${retryBtn ? `<div class="colab-mem-acts">${retryBtn}</div>` : ""}
      </div>`;
    }).join("")}</div>
  </div>` : "";

  const invitePickerHtml = isOwner ? `<div class="colab-mem-sub colab-invite-box" data-colab-invite-picker="1">
    <div class="colab-mem-sub-hd"><b class="sm">${esc(t("colab.mem_inv_new_title"))}</b><span class="sm mut">${esc(t("colab.mem_inv_new_hint"))}</span></div>
    ${renderUserPicker({
      key: "colab_members",
      mode: "multi",
      selected: st.inviteDraft || [],
      exclude: owner,
      excludeList: st.activeMembers || [],
      lockedBadges: colabInviteLockedBadges(st),
      query: st.pickQ,
      disabled: !LIVE || st.busy,
      emptyText: t("colab.mem_inv_empty"),
    })}
    <div class="row wrap" style="margin-top:8px;gap:8px;align-items:center">
      <button type="button" class="btn pri mini-btn" data-ced="send-invites"${!canWrite || !(st.inviteDraft || []).length ? " disabled" : ""}>${esc(st.busy ? t("colab.mem_inv_sending") : t("colab.mem_inv_send", {cnt: (st.inviteDraft || []).length ? t("colab.mem_inv_send_cnt", {n: st.inviteDraft.length}) : ""}))}</button>
      <span class="sm mut">${esc(t("colab.mem_inv_locked_hint"))}</span>
    </div>
  </div>` : `<div class="sm mut" style="margin-top:8px">${esc(t("colab.mem_admin_ro_hint"))}</div>`;

  const loadLine = st.membersLoading
    ? `<div class="sm mut" style="margin-bottom:6px">${esc(t("colab.mem_loading"))}</div>`
    : st.membersErr
      ? `<div class="rn-err" style="margin-bottom:6px">${esc(st.membersErr)} <button type="button" class="lnk" data-ced="reload-members">${esc(t("colab.hist_retry"))}</button></div>`
      : "";

  return `<section class="card" data-colab-members-sec="1" data-colab-mem-sec="1">
    <div class="chd wrap"><b>${esc(t("colab.mem_sec_title"))}</b>${helpTip("colab_invite_drive")}<span class="badge ${activeCount > 1 ? "b-acc" : "b-mute"}">${esc(activeCount > 1 ? t("colab.mem_badge_active", {n: activeCount}) : t("colab.mem_badge_solo"))}</span>${pendList.length ? `<span class="badge b-acc tag-sm">${esc(t("colab.mem_badge_pend", {n: pendList.length}))}</span>` : ""}${revList.length ? `<span class="badge b-warn tag-sm">${esc(t("colab.mem_badge_rev", {n: revList.length}))}</span>` : ""}</div>
    ${loadLine}
    <div class="colab-mem-sub" data-colab-active-sec="1">
      <div class="colab-mem-sub-hd"><b class="sm">${esc(t("colab.mem_active_title"))}</b><span class="sm mut num">${esc(t("colab.mem_active_hint", {n: activeCount}))}</span></div>
      <div class="colab-mem-list">${activeHtml}</div>
    </div>
    ${pendHtml}
    ${revHtml}
    ${invitePickerHtml}
  </section>`;
}

const COLAB_CU_LIMITS = [
  ["min_balance_cu", "colab.cu_lim_min_bal", "colab.cu_lim_min_bal_hint"],
  ["member_cu_limit", "colab.cu_lim_mem", "colab.cu_lim_mem_hint"],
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
  if (colabIsObserver(p)) {
    const roInfo = [
      [esc(t("colab.ed_basic_title")), `<code>${esc(pid)}</code>`],
      [esc(t("member.proj_owner_lbl")), esc(owner)],
    ];
    return dHead(`<span class="fav">${icon("cloud")}</span>`, `${esc(t("colab.obs_details_only"))} · ${esc(f.label || pid)}`, esc(t("colab.obs_ro_badge")))
      + `<div class="db"><div class="lanbar ro-notice" data-colab-ro-note="1">${esc(t("colab.obs_drw_ro"))}</div>${dSec(esc(t("colab.ed_basic_title")), kvHtml(roInfo))}</div>`
      + `<footer class="dft"><div class="rn"><button type="button" class="btn" data-dclose>${esc(t("common.close"))}</button></div></footer>`;
  }
  const isOwner = colabCanEdit(pid);
  const canEditWeights = colabCanManageWeights(p);
  const canViewAdminMembers = colabAllowed(p, "manage_members");
  const isMulti = (st.activeMembers || []).length >= 1;
  const dis = !LIVE || !isOwner || st.busy ? " disabled" : "";
  const errHtml = st.err ? `<div class="rn-err">${esc(st.err)}</div>` : "";
  const noteHtml = st.note ? `<div class="rn-state">${esc(st.note)}</div>` : "";

  if (mode === "members") {
    const memSec = colabMembersManageSec(st, p, owner, isOwner, canViewAdminMembers);
    const weightSec = colabWeightSec(st, p, owner, isOwner, canEditWeights);
    const saveWBtn = canEditWeights && isMulti
      ? `<button type="button" class="btn pri" data-ced="save"${!LIVE || st.busy ? " disabled" : ""}>${esc(st.busy ? t("common.saving") : t("colab.ed_save_weights"))}</button>`
      : "";
    const footBtns = saveWBtn
      ? `${saveWBtn}<button type="button" class="btn" data-dclose>${esc(t("common.close"))}</button>`
      : `<button type="button" class="btn" data-dclose>${esc(t("common.close"))}</button>`;
    return dHead(`<span class="fav">${icon("users")}</span>`, esc(t("colab.ed_mem_title", {name: f.label || pid})), esc(t("colab.ed_sub_owner", {pid, owner})))
      + `<div class="db">${errHtml}${noteHtml}${memSec}${weightSec}</div>`
      + `<footer class="dft"><div class="rn">${footBtns}</div></footer>`;
  }

  const targets = colabConfiguredTargets(st.hostView, p);
  const legacyCuStr = String(f.default_max_cu ?? "").trim();
  const legacyCuHtml = legacyCuStr !== "" && Number(legacyCuStr) > 0
    ? `<div class="colab-legacy-note sm" data-colab-legacy-cu="1">
        <span class="mut">${esc(t("colab.cu_guard_legacy_note", {v: colabFmtCuLimit(legacyCuStr)}))}</span>
        ${isOwner ? `<button type="button" class="btn mini-btn" data-ced="clear-legacy-max-cu"${dis}>${esc(t("colab.cu_guard_legacy_clear"))}</button>` : ""}
      </div>`
    : "";
  const cuGuardSec = `<details class="dfold pl-adv" data-cedfold="cu_guard"${st.cuGuardOpen ? " open" : ""}>
      <summary><b>${esc(t("colab.ed_cu_guard_title"))}</b>${helpTip("colab_cu_guard")}<span class="sm mut">${esc(colabCuGuardSummary(f))}</span></summary>
      <div class="pl-adv-body colab-adv-body">
        <div class="sm mut">${esc(t("colab.cu_guard_soft_note"))}</div>
        <div class="colab-adv-num-grid is-two">
          ${COLAB_CU_LIMITS.map(([key, labelKey, hintKey]) => `<label class="colab-num-field">
            <span class="colab-field-lbl">${esc(t(labelKey))}</span>
            ${isOwner ? `<input class="ain" type="number" min="0" step="any" data-cedf="${key}" value="${esc(f[key])}" placeholder="${esc(t("colab.ed_limit_ph"))}"${dis}>`
              : `<b>${f[key] ? esc(f[key]) + " CU" : esc(t("colab.ed_unlimited"))}</b>`}
            <span class="colab-field-hint">${esc(t(hintKey))}</span>
          </label>`).join("")}
        </div>
        ${legacyCuHtml}
      </div>
    </details>`;
  const basicSec = `<section class="card"><div class="chd wrap"><b>${esc(t("colab.ed_basic_title"))}</b><code class="sm">${esc(pid)}</code></div>
    <div class="aform">
      <label>${esc(t("colab.ed_label_lbl"))}<input class="ain" data-cedf="label" value="${esc(f.label)}" maxlength="60" autocomplete="off"${dis}></label>
    </div>
    ${colabEditCapSec(st, p, isOwner, dis, now)}
    ${colabEditKeepSec(st, isOwner, dis)}
    ${cuGuardSec}
    <details class="dfold pl-adv" data-cedfold="adv"${st.advOpen ? " open" : ""}>
      <summary><b>${esc(t("colab.ed_adv_title"))}</b>${helpTip("colab_policy")}<span class="sm mut">${esc(colabAdvSummary(f))}</span></summary>
      <div class="pl-adv-body colab-adv-body">
        <div class="colab-eff-targets sm"><span class="mut">${esc(t("colab.ed_targets_lbl"))}</span><b>${esc(colabGrabTargetsText(targets))}</b>
          ${isOwner ? `<button type="button" class="btn mini-btn" data-drw="${esc(DH.colabGrab(pid))}"${dis}>${icon("zap")}${esc(t("colab.ed_go_grab"))}</button><span class="mut">${esc(t("colab.ed_save_first"))}</span>` : ""}
        </div>
        <div class="colab-adv-sec">
          <div class="colab-adv-sec-hd"><span class="colab-field-lbl">${esc(t("colab.ed_pack_lbl"))}</span>${isOwner ? "" : `<b>${esc(t(COLAB_PACK_LABELS[f.pack_policy]))}</b>`}</div>
          ${isOwner ? `<div class="seg form-seg colab-pack-seg" role="radiogroup" aria-label="${esc(t("colab.ed_pack_lbl"))}">${Object.entries(COLAB_PACK_LABELS).map(([k, key]) => {
            const on = f.pack_policy === k;
            return `<button type="button" role="radio" aria-checked="${on}" class="${on ? "on" : ""}" data-ced="pack_policy" data-v="${k}"${dis}>${esc(t(key))}</button>`;
          }).join("")}</div>` : ""}
          <span id="ced-pack-hint" class="sm mut">${colabPackHintHtml(f.pack_policy)}</span>
        </div>
        <div class="colab-adv-sec colab-adv-nums">
          <div class="colab-adv-num-grid is-one">
            <label class="colab-num-field">
              <span class="colab-field-lbl">${esc(t("colab.ed_timeout_lbl"))}</span>
              <input class="ain" type="number" min="1" max="1440" step="1" data-cedf="default_timeout_min" value="${esc(f.default_timeout_min)}" placeholder="${esc(t("colab.ed_timeout_ph"))}"${dis}>
              <span class="colab-field-hint">1–1440</span>
            </label>
          </div>
        </div>
        <div class="colab-adv-sec colab-adv-toggles">
            <label class="colab-toggle-card${f.require_drive_sync ? " is-on" : ""}${dis ? " is-dis" : ""}">
              <span class="colab-toggle-copy">
                <span class="colab-toggle-title">${esc(t("colab.ed_drive_sync_title"))}</span>
                <span class="colab-toggle-desc">${esc(t("colab.ed_drive_sync_desc"))}</span>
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

  const hasMemEntry = colabHasMembersEntry(p);
  const memSec = hasMemEntry || !canViewAdminMembers ? "" : colabMembersManageSec(st, p, owner, isOwner, canViewAdminMembers);
  const weightSec = hasMemEntry || colabIsObserver(p) || (p?.viewer_role === "admin") ? "" : colabWeightSec(st, p, owner, isOwner, canEditWeights);
  const pubSec = colabPublicSec(st, p, owner, isOwner, colabAllowed(p, "save_policy"));

  const showManualExp = p?.pre_open !== false;
  const subMode = f.sub_expiry_mode === "90d" ? "90d" : "monthly";
  const subSec = isOwner ? `<section class="card"><div class="chd wrap"><b>${esc(t("colab.ed_sub_title"))}</b><span class="sp"></span>
      <span class="colab-sub-presets sm"><span class="mut">${esc(t("colab.ed_sub_quick"))}</span><button type="button" class="btn mini-btn" data-ced="sub-preset" data-cu="100"${dis}>Pro 100 CU</button><button type="button" class="btn mini-btn" data-ced="sub-preset" data-cu="500"${dis}>Pro+ 500 CU</button><button type="button" class="btn mini-btn" data-ced="sub-preset" data-cu="2000" data-expiry-mode="monthly"${dis}>Ultra 2000 CU</button></span>
    </div>
    <div class="sm mut">${esc(t("colab.ed_sub_hint"))}</div>
    <div class="colab-adv-sec" style="margin-top:8px">
      <div class="colab-adv-sec-hd"><span class="colab-field-lbl">${esc(t("colab.ed_sub_mode_lbl"))}</span></div>
      <div class="seg form-seg" role="radiogroup" aria-label="${esc(t("colab.ed_sub_mode_lbl"))}">${[["monthly", "colab.ed_sub_mode_monthly"], ["90d", "colab.ed_sub_mode_90d"]].map(([k, key]) => {
        const on = subMode === k;
        return `<button type="button" role="radio" aria-checked="${on}" class="${on ? "on" : ""}" data-ced="sub-expiry-mode" data-v="${k}"${dis}>${esc(t(key))}</button>`;
      }).join("")}</div>
      <span class="sm mut">${esc(t(subMode === "monthly" ? "colab.ed_sub_mode_monthly_hint" : "colab.ed_sub_mode_90d_hint"))}</span>
    </div>
    <div class="aform">
      <label>${esc(t("colab.ed_sub_day_lbl"))}<input class="ain" type="number" min="1" max="31" step="1" data-cedf="sub_grant_day" value="${esc(f.sub_grant_day)}" placeholder="${esc(t("colab.ed_sub_day_ph"))}"${dis}></label>
      <label>${esc(t(subMode === "monthly" ? "colab.ed_sub_cu_lbl_opt" : "colab.ed_sub_cu_lbl"))}<input class="ain" type="number" min="0.01" max="100000" step="any" data-cedf="sub_monthly_cu" value="${esc(f.sub_monthly_cu)}" placeholder="${esc(t("colab.ed_sub_cu_ph"))}"${dis}></label>
      <label>${esc(t("colab.ed_sub_start_lbl"))}<input class="ain" type="date" data-cedf="sub_start_date" value="${esc(f.sub_start_date)}"${dis}></label>
      ${showManualExp ? `<label>${esc(p?.subscription ? t("colab.ed_sub_exp_extra") : t("colab.ed_sub_exp_pre"))}<input class="ain" type="date" data-cedf="expire_at" value="${esc(f.expire_at)}"${dis}></label>` : ""}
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
  const tokenDis = colabAllowed(p, "provider_token") ? actionDis : " disabled";
  const tokenBtn = (act, label) => colabConfirmBtn(JSON.stringify([act, pid]), `data-ced="${act}"${tokenDis}`, label,
    t("colab.ed_tok_impact"));
  const ownerAiPrompt = isOwner
    ? (provUp.needed || (provPool.provider_online && provDriveMeta.known && !provDriveMeta.autoSyncReady)
        ? colabOwnerDrivePrompt(pid, provPool)
        : colabOwnerOnboardPrompt(pid, provPool))
    : "";
  const tokenActsHtml = `<div class="rn" style="margin-top:8px">
      ${provConfigured ? tokenBtn("tok-issue", t("colab.ed_tok_rotate")) + tokenBtn("tok-revoke", t("colab.ed_tok_revoke"))
        : `<button type="button" class="btn mini-btn" data-ced="tok-issue"${tokenDis}>${esc(t("colab.ed_tok_issue"))}</button>`}
    </div>`;
  const provSyncOnly = !!(provPool.provider_online && provDriveMeta.ready && provDriveMeta.syncProtocol === 1 && !provDriveMeta.autoSyncReady);
  const provSyncExtraHtml = provSyncOnly ? (() => {
    const {intro, steps} = colabDriveManualSteps(pid, provDriveMeta);
    const allCmd = steps.map(s => s.cmd).join("\n");
    return `<div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--line)">
      <div class="row wrap" style="justify-content:space-between;align-items:center;gap:6px;margin-bottom:6px">
        <span class="sm mut">${esc(intro)}</span>
        <button type="button" class="btn mini-btn" data-copy="${esc(allCmd)}">${esc(t("colab.ed_copy_sync_cmd"))}</button>
      </div>
      <ol class="colab-manual-ol sm">${steps.map(s => `<li><code>${esc(s.cmd)}</code> <span class="mut">${esc(s.note)}</span></li>`).join("")}</ol>
    </div>`;
  })() : "";
  const provDiag = colabProviderDiagHtml(st.hostView?.provider || p?.provider_info, st.hostView?.grab || null, now, isOwner);
  const provSec = isOwner ? `<section class="card" data-colab-prov-sec="1"><div class="chd wrap"><b>${esc(t("colab.ed_prov_title"))}</b>${helpTip("colab_guard")}<span class="badge ${provBadgeCls}">${esc(provMeta.label)}</span>${provDriveMeta.known ? `<span class="badge b-${provDriveMeta.level} tag-sm">${esc(provDriveMeta.badge)}</span>` : ""}</div>
    <div class="sm mut">${esc(t("colab.ed_prov_desc"))}</div>
    ${provDiag}
    ${colabStatsHealthBanner(provPool)}
    ${provDriveMeta.known ? `<div class="sm ${provDriveMeta.ready ? "mut" : "colab-exp-warn"}" style="margin-top:4px">${esc(provDriveMeta.label)}</div>` : ""}
    ${provMeta.sessionHint ? `<div class="sm mut">${esc(provMeta.sessionHint)}</div>` : ""}
    ${provMeta.upgradeHint ? `<div class="rn-state sm colab-supply-hint">${esc(provMeta.upgradeHint)}</div>` : ""}
    ${colabCliVersionStrip(provPool)}
    <div style="margin-top:8px">${aiPromptBox({
      prompt: ownerAiPrompt,
      copyLabel: t("colab.ed_prov_copy_ai"),
      previewLabel: t("colab.ed_prov_preview_ai"),
      previewOpen: false,
      showNever: false,
      footHtml: colabOwnerManualFold(pid, {
        summary: t("colab.ed_prov_manual_sum"),
        includeDebug: true,
        extraHtml: provSyncExtraHtml + tokenActsHtml,
        open: popIs("colab", JSON.stringify(["tok-issue", pid])) || popIs("colab", JSON.stringify(["tok-revoke", pid])),
      }),
    })}</div>
    ${st.tokenOnce ? `<div class="rn-state secret" style="margin-top:8px"><div><b>${esc(t("colab.ed_tok_once_title"))}</b></div><code class="v">${esc(st.tokenOnce)}</code><button type="button" class="btn mini-btn" data-copy="${esc(st.tokenOnce)}">${esc(t("colab.ed_tok_copy"))}</button></div>` : ""}
  </section>` : "";

  const memberAiSec = !isOwner && p ? dSec(esc(t("colab.ed_mem_ai_title")), aiPromptBox({
    prompt: colabMemberOnboardPrompt(p),
    copyLabel: t("colab.ck_mem_ai_btn"),
    previewLabel: t("colab.ed_mem_ai_preview"),
    desc: t("colab.ed_mem_ai_desc"),
    previewOpen: false,
    showNever: false,
  })) : "";

  const saveBtn = `<button type="button" class="btn pri" data-ced="save"${actionDis}>${esc(st.busy ? t("common.saving") : t("colab.ed_save_settings"))}</button>`;
  const footBtns = isOwner
    ? `${saveBtn}<button type="button" class="btn" data-dclose>${esc(t("common.close"))}</button>`
    : `<button type="button" class="btn" data-dclose>${esc(t("common.close"))}</button>`;
  const drwTitle = isOwner ? t("colab.ed_title_edit") : t("colab.ed_title_view");

  return dHead(`<span class="fav">${icon("cloud")}</span>`, `${esc(drwTitle)} · ${esc(f.label || pid)}`, esc(t("colab.ed_sub_owner", {pid, owner})))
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
  if (k === "idle_custom") {
    const unit = CED.idleUnit === "h" ? "h" : "m";
    CED.idleCustomVal = el.value;
    CED.form.idle_release_s = colabKeepFromUnit(el.value, unit);
    const warn = document.getElementById("ced-keep-warn");
    if (warn) warn.innerHTML = colabKeepZeroWarnHtml(String(CED.form.idle_release_s ?? "").trim());
    const rng = document.getElementById("ced-keep-range");
    if (rng) {
      const rangeKey = unit === "h" ? "colab.ed_keep_range_h" : "colab.ed_keep_range_m";
      rng.textContent = t(rangeKey) + colabKeepExactText(el.value, unit, String(CED.form.idle_release_s ?? "").trim());
    }
    return;
  }
  CED.form[k] = el.value;
  if (k === "pack_policy") {
    const hint = document.getElementById("ced-pack-hint");
    if (hint) hint.innerHTML = colabPackHintHtml(el.value);
  }
}
/**
 * 供给端元信息与连续报错/限流轻量诊断行（仅池主看主机/系统/版本，无报错时保持安静不喧宾夺主）。
 * @param {any} prov
 * @param {any} grab
 * @param {number} now
 * @param {boolean} isOwner
 */
function colabProviderDiagHtml(prov, grab, now, isOwner) {
  const parts = [];
  if (isOwner && prov && typeof prov === "object") {
    if (prov.host_label) parts.push(esc(t("colab.prov_diag_host", {host: prov.host_label})));
    if (prov.os) parts.push(esc(String(prov.os)));
    if (prov.version) parts.push(esc(t("colab.prov_diag_ver", {ver: prov.version})));
    if (typeof prov.age_s === "number" && Number.isFinite(prov.age_s) && prov.age_s >= 0) {
      parts.push(esc(t("colab.prov_diag_hb", {age: dur(Math.round(prov.age_s))})));
    }
    if (typeof prov.last_reconciled_at === "number" && Number.isFinite(prov.last_reconciled_at) && prov.last_reconciled_at > 0) {
      parts.push(esc(t("colab.prov_diag_rec", {ts: tsNear(prov.last_reconciled_at)})));
    }
  }
  const lc = grab?.last_check;
  const lcRaw = typeof lc === "number" ? lc : (typeof lc?.t === "number" ? lc.t : (typeof lc?.at === "number" ? lc.at : null));
  const lcTs = lcRaw != null && Number.isFinite(lcRaw) && lcRaw > 0 && lcRaw <= now + 86400 ? lcRaw : null;
  if (lcTs != null) {
    parts.push(esc(t("colab.prov_diag_check", {ts: tsNear(lcTs)})));
  }
  const errN = Number(grab?.error_streak || 0);
  const rlN = Number(grab?.rate_limit_streak || 0);
  const badges = [];
  if (errN > 0) badges.push(`<span class="badge b-bad tag-sm num">${esc(t("colab.prov_diag_err", {n: errN}))}</span>`);
  if (rlN > 0) badges.push(`<span class="badge b-warn tag-sm num">${esc(t("colab.prov_diag_rl", {n: rlN}))}</span>`);
  if (!parts.length && !badges.length) return "";
  return `<div class="colab-prov-diag sm mut num" data-colab-prov-diag="1">${parts.length ? `<span>${parts.join(" · ")}</span>` : ""}${badges.join("")}</div>`;
}

/**
 * 成员权重输入处理：input 时仅更新编辑草稿 editW.val 与实时预览占比/份额条/徽标/重置按钮（不改写正式 form.weights，Escape 取消即可完整回滚）。
 * @param {HTMLInputElement} el
 * @param {boolean} [rerender]
 */
function colabEditWeightInput(el, rerender = false) {
  if (!CED || CED.busy) return;
  const user = el.dataset.cedwin || el.dataset.cedw;
  if (!user) return;
  CED.err = null;
  const low = user.toLowerCase();
  if (!CED.form.editW || CED.form.editW.user !== low) CED.form.editW = {user: low, val: el.value};
  else CED.form.editW.val = el.value;
  if (rerender) {
    render(false);
    return;
  }
  const owner = CED.owner || CED.pid.replace(/^colab:/, "");
  const p = colabPoolsList().find(x => x.pool_id === CED.pid);
  const {rows, totW, anyCustom} = colabWeightRows(CED, p, owner, {previewEdit: true});
  for (const r of rows) {
    const escU = typeof CSS !== "undefined" && CSS.escape ? CSS.escape(r.user) : r.user;
    const pctEl = document.querySelector?.(`[data-cedw-pct="${escU}"]`);
    if (pctEl) pctEl.textContent = `${totW > 0 ? Math.round(100 * r.weight / totW) : 0}%`;
  }
  const barWrap = document.querySelector?.('[data-colab-wbar="1"]');
  if (barWrap) barWrap.innerHTML = colabWeightBarHtml(rows);
  const badgeEl = document.querySelector?.('[data-cedw-badge="1"]');
  if (badgeEl) {
    badgeEl.textContent = anyCustom ? t("colab.w_badge_custom") : t("colab.w_badge_equal");
    badgeEl.className = `badge ${anyCustom ? "b-ok" : "b-mute"}`;
  }
  const resetEl = /** @type {HTMLButtonElement | null} */ (document.querySelector?.('[data-ced="w-reset"]') || null);
  if (resetEl) {
    resetEl.disabled = !LIVE || CED.busy || !anyCustom;
    resetEl.setAttribute("data-tip", anyCustom ? t("colab.w_reset_tip_on") : t("colab.w_reset_tip_off"));
  }
}
function colabWeightCancel() {
  if (!CED?.form?.editW) return;
  CED.form.editW = null;
  render(false);
}
/** @param {string} user @param {string} raw */
function colabWeightCommit(user, raw) {
  const low = String(user || "").toLowerCase();
  if (!CED?.form?.editW || CED.form.editW.user !== low) return;
  CED.form.editW = null;
  const s = String(raw ?? "").trim().replace(/^[×xX]\s*/, "");
  if (!s) return render(false);
  const v = Number(s);
  if (!Number.isFinite(v) || v <= 0 || v > 1000) {
    CED.err = t("colab.w_err_range_short");
    return render(false);
  }
  const rounded = +(v.toFixed(3));
  if (rounded <= 0) {
    CED.err = t("colab.w_err_round", {m: user});
    return render(false);
  }
  CED.err = null;
  CED.form.weights[low] = String(rounded);
  render(false);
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
  if (labelStr.length > 60) return {err: t("colab.val_label_len")};
  const maxCStr = String(f.max_concurrent ?? "").trim();
  if (!/^\d+$/.test(maxCStr) || Number(maxCStr) < 1 || Number(maxCStr) > 16) return {err: t("colab.val_max_c")};
  const toStr = String(f.default_timeout_min ?? "").trim();
  if (!/^\d+$/.test(toStr) || Number(toStr) < 1 || Number(toStr) > 1440) return {err: t("colab.val_timeout")};
  const idleStr = String(f.idle_release_s ?? "").trim();
  if (!/^\d+$/.test(idleStr) || Number(idleStr) < 0 || Number(idleStr) > 86400) return {err: t("colab.val_idle")};

  const gdStr = String(f.sub_grant_day ?? "").trim();
  const mcuStr = String(f.sub_monthly_cu ?? "").trim();
  const startStr = String(f.sub_start_date ?? "").trim();
  const expMode = f.sub_expiry_mode === "90d" ? "90d" : "monthly";
  const origExpMode = orig.sub_expiry_mode === "90d" ? "90d" : "monthly";
  if (expMode === "monthly") {
    if ((mcuStr || startStr) && !gdStr) return {err: t("colab.val_sub_day_req")};
  } else if ((gdStr || mcuStr || startStr) && !(gdStr && mcuStr)) {
    return {err: t("colab.val_sub_pair")};
  }
  /** @type {Record<string, any>} */
  const subPatch = {};
  if (gdStr && (mcuStr || expMode === "monthly")) {
    const gd = Number(gdStr);
    if (!/^\d+$/.test(gdStr) || !Number.isInteger(gd) || gd < 1 || gd > 31) return {err: t("colab.val_sub_day")};
    let mcu = null;
    if (mcuStr) {
      mcu = Number(mcuStr);
      if (!Number.isFinite(mcu) || mcu < 0.01 || mcu > 100000) return {err: t("colab.val_sub_cu")};
    }
    if (startStr && !/^\d{4}-\d{2}-\d{2}$/.test(startStr)) return {err: t("colab.val_sub_start")};
    if (gdStr !== orig.sub_grant_day || mcuStr !== orig.sub_monthly_cu || startStr !== orig.sub_start_date || expMode !== origExpMode) {
      subPatch.subscription = {grant_day: gd, monthly_cu: mcu, start_date: startStr || null, expiry_mode: expMode};
    }
  } else if (orig.sub_grant_day) {
    subPatch.subscription = null;
  }
  const expStr = String(f.expire_at ?? "").trim();
  if (expStr && !/^\d{4}-\d{2}-\d{2}$/.test(expStr)) return {err: t("colab.val_exp_fmt")};
  if (expStr !== String(orig.expire_at || "")) {
    subPatch.expire_at = expStr || null;
  }

  /** @type {Record<string, any>} */
  const cfgPatch = {};
  for (const [key, labelKey] of COLAB_CU_LIMITS) {
    const val = String(f[key] ?? "").trim();
    if (!Number.isFinite(Number(val)) || Number(val) < 0) return {err: t("colab.val_cu_limit", {label: t(labelKey)})};
    if (val !== String(orig[key] ?? "")) cfgPatch[key] = Number(val) || null;
  }
  if (labelStr !== String(orig.label || "").trim()) cfgPatch.label = labelStr;
  if (f.pack_policy !== orig.pack_policy) cfgPatch.pack_policy = f.pack_policy;
  if (Number(maxCStr) !== Number(orig.max_concurrent)) cfgPatch.max_concurrent = Number(maxCStr);
  if (Number(toStr) !== Number(orig.default_timeout_min)) cfgPatch.default_timeout_min = Number(toStr);
  if (Number(idleStr) !== Number(orig.idle_release_s)) cfgPatch.idle_release_s = Number(idleStr);
  if (!!f.require_drive_sync !== !!orig.require_drive_sync) cfgPatch.require_drive_sync = !!f.require_drive_sync;

  return {err: null, cfgPatch, subPatch};
}

async function colabPost(url, body, desc, opts = {}) {
  const r = await postJSON(url, body);
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || t("colab.err_action_http", {desc, status: r.status}, opts));
  return j;
}

// 仅保存成员调度权重（成员抽屉池主与非池主管理员共用）：仅提交 {"member_weights": ...}，不碰池基础配置。
async function colabSaveWeightsOnly(st) {
  const owner = st.owner || st.pid.replace(/^colab:/, "");
  const members = [owner, ...(st.activeMembers || [])];
  if (members.length < 2) { st.note = t("colab.msg_w_solo"); return render(false); }
  const wv = colabValidateWeights(st, members);
  if (wv.err) { st.err = wv.err; return render(false); }
  if (!wv.changed) { st.note = t("colab.msg_w_unchanged"); return render(false); }
  st.busy = true;
  render(false);
  try {
    await colabPost(colabPoolApi(st.pid, "/config"), {member_weights: wv.payload}, t("colab.act_save_weights"));
    st.origWeights = {...wv.normCur};
    st.note = t("colab.msg_w_saved");
    if (CED === st) cmsg(t("colab.msg_w_updated"));
    poll();
  } catch (e) {
    st.err = colabFriendlyErr(e.message, t("colab.err_w_save"));
  } finally {
    st.busy = false;
    if (CED === st) render(false);
  }
}

/** 批量发送邀请草稿（逐项推进：成功入 pendingInvites、绝不入正式成员；失败保留在 inviteDraft 便于重试）。 @param {any} st */
async function colabSendInviteDraft(st, opts = {}) {
  const users = [...(st.inviteDraft || [])];
  if (!users.length) return [];
  const url = colabPoolApi(st.pid, "/members/add");
  /** @type {string[]} */
  const sent = [];
  for (const user of users) {
    const j = await colabPost(url, {user}, t("colab.act_invite_user", {user}, opts), opts);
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
    if (colabCanManageWeights(p)) return colabSaveWeightsOnly(st);
    return;
  }
  if (!isOwner) return;
  const v = colabValidateEditForm(st);
  if (!("cfgPatch" in v)) { st.err = v.err; return render(false); }
  const {cfgPatch, subPatch} = v;
  const cfgKeys = Object.keys(cfgPatch);
  const hasSub = Object.keys(subPatch).length > 0;
  if (!cfgKeys.length && !hasSub) {
    st.note = t("colab.msg_cfg_unchanged");
    return render(false);
  }
  const form = {...st.form}, done = [];
  const url = suffix => colabPoolApi(st.pid, suffix);
  st.busy = true;
  render(false);
  try {
    if (cfgKeys.length) {
      await colabPost(url("/config"), cfgPatch, t("colab.act_save_cfg"));
      for (const key of cfgKeys) st.origForm[key] = form[key];
      done.push(t("colab.done_cfg"));
    }
    if (hasSub) {
      await colabPost("api/ephemeral/colab", subPatch, t("colab.act_save_sub"));
      for (const key of ["sub_grant_day", "sub_monthly_cu", "sub_start_date", "sub_expiry_mode", "expire_at"]) st.origForm[key] = form[key];
      done.push(t("colab.done_sub"));
    }
    st.note = t("colab.msg_cfg_saved");
    if (CED === st) cmsg(st.note);
  } catch (e) {
    const prefix = done.length ? t("colab.err_cfg_partial", {done: done.join(t("colab.sep_comma"))}) : "";
    st.err = prefix + colabFriendlyErr(e.message, t("colab.err_cfg_save"));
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
  const canEditW = colabCanManageWeights(p);
  st.err = null;
  if (act === "reload-members") {
    if (ME?.account && colabHasMembersEntry(p)) colabLoadMembers(st);
    return;
  }
  if (act === "leave-pool") {
    if (!colabAllowed(p, "leave") || !p.actions.leave.confirm) return;
    if (!colabConfirmed(JSON.stringify(["leave-pool", st.pid]), d.cpYes)) return;
    st.busy = true; st.note = null; render(false);
    try {
      await colabPost(colabPoolApi(st.pid, "/members/leave"), {}, t("colab.act_leave"));
      const leftLabel = p?.label || st.pid;
      colabClearPoolCache(st.pid);
      cmsg(t("colab.msg_left", {label: leftLabel}));
      colabEnsureLive(true);
      poll();
      if (route().drw?.k === "colabedit") closeDrw();
    } catch (e) {
      if (CED === st) { st.err = colabFriendlyErr(e?.message || e, t("colab.err_leave")); st.busy = false; }
    }
    render(false);
    return;
  }
  if (act === "pack_policy" && d.v && Object.prototype.hasOwnProperty.call(COLAB_PACK_LABELS, d.v)) {
    if (!LIVE || !isOwner) return;
    f.pack_policy = /** @type {ColabPackPolicy} */ (d.v);
    return render(false);
  }
  if (act === "sub-expiry-mode" && (d.v === "90d" || d.v === "monthly")) {
    if (!LIVE || !isOwner) return;
    f.sub_expiry_mode = d.v;
    return render(false);
  }
  if (act === "idle_preset" && d.v) {
    if (!LIVE || !isOwner) return;
    if (d.v === "custom") {
      st.idleCustomOpen = true;
      const curStr = String(f.idle_release_s ?? "").trim();
      if (/^\d+$/.test(curStr)) {
        const u = colabKeepToUnit(Number(curStr));
        st.idleUnit = u.unit;
        st.idleCustomVal = u.val;
      }
      return render(false);
    }
    const sec = Number(d.v);
    if (!COLAB_KEEP_PRESETS.includes(sec)) return;
    st.idleCustomOpen = false;
    f.idle_release_s = String(sec);
    const u = colabKeepToUnit(sec);
    st.idleUnit = u.unit;
    st.idleCustomVal = u.val;
    return render(false);
  }
  if (act === "idle_unit" && (d.v === "m" || d.v === "h")) {
    if (!LIVE || !isOwner) return;
    const unit = d.v === "h" ? "h" : "m";
    st.idleUnit = unit;
    const curStr = String(f.idle_release_s ?? "").trim();
    if (/^\d+$/.test(curStr)) {
      st.idleCustomVal = colabKeepToUnit(Number(curStr), unit).val;
    }
    return render(false);
  }
  if (act === "sub-preset" && d.cu) {
    f.sub_monthly_cu = String(d.cu);
    if (d.expiryMode === "monthly" || d.expiryMode === "90d") f.sub_expiry_mode = d.expiryMode;
    return render(false);
  }
  if (act === "pwe" && d.u) {
    if (!LIVE || !canEditW) return;
    const low = String(d.u).toLowerCase();
    const curRaw = Number(f.weights?.[low] ?? 1);
    const cur = Number.isFinite(curRaw) && curRaw > 0 ? curRaw : 1;
    f.editW = {user: low, val: wtxt(cur)};
    render(false);
    const escU = typeof CSS !== "undefined" && CSS.escape ? CSS.escape(d.u) : d.u;
    const inp = /** @type {HTMLInputElement | null} */ (document.querySelector?.(`input[data-cedwin="${escU}"]`) || null);
    if (inp) { inp.focus?.(); inp.select?.(); }
    return;
  }
  if ((act === "pwd" || act === "pwu") && d.u) {
    if (!LIVE || !canEditW) return;
    const low = String(d.u).toLowerCase();
    const curRaw = Number(f.weights?.[low] ?? 1);
    const cur = Number.isFinite(curRaw) && curRaw > 0 ? curRaw : 1;
    f.editW = null;
    const to = wStep(cur, act === "pwd" ? -1 : 1);
    if (to != null) f.weights[low] = String(to);
    return render(false);
  }
  if (act === "w-reset") {
    if (!LIVE || !canEditW) return;
    const owner = st.owner || st.pid.replace(/^colab:/, "");
    const members = [owner, ...(st.activeMembers || [])];
    /** @type {Record<string, string>} */
    const nextW = {};
    for (const m of members) nextW[m.toLowerCase()] = "1";
    f.editW = null;
    f.weights = nextW;
    return render(false);
  }
  if (!LIVE || !p?.actions) return;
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
  if (act === "clear-legacy-max-cu") {
    if (!isOwner) return;
    st.busy = true; render(false);
    try {
      await colabPost(colabPoolApi(st.pid, "/config"), {default_max_cu: null}, t("colab.act_clear_legacy_cu"));
      f.default_max_cu = "";
      st.origForm.default_max_cu = "";
      st.note = t("colab.msg_legacy_cu_cleared");
      if (CED === st) cmsg(st.note);
      poll();
    } catch (e) {
      if (CED === st) st.err = colabFriendlyErr(/** @type {any} */ (e)?.message || e, t("colab.err_cfg_save"));
    } finally {
      if (CED === st) { st.busy = false; render(false); }
    }
    return;
  }
  if (act === "public-policy" && d.v && Object.prototype.hasOwnProperty.call(COLAB_PUB_POLICY_LABELS, d.v)) {
    if (!colabAllowed(p, "save_policy") || st.pubBusy) return;
    st.pubBusy = true; render(false);
    try {
      await colabPost(colabPoolApi(st.pid, "/public-policy"), {public_policy: d.v}, t("colab.act_pub_policy"));
      st.publicPolicyOverride = {value: d.v, snapVal: String(p?.public_policy || "auto_append")};
      st.note = t("colab.msg_pub_policy_set", {label: t(COLAB_PUB_POLICY_LABELS[d.v])});
      if (CED === st) cmsg(st.note);
      poll();
    } catch (e) {
      if (CED === st) st.err = colabFriendlyErr(/** @type {any} */ (e)?.message || e, t("colab.err_pub_policy"));
    } finally {
      if (CED === st) { st.pubBusy = false; render(false); }
    }
    return;
  }
  if (act.startsWith("pub-")) {
    const op = act.slice(4);
    const u = op === "withdraw" ? ME?.name : d.u;
    const row = p.public_submissions?.find(x => x.user === u && x.resource === d.res);
    if (st.pubBusy || !colabAllowed(row, op) || (op !== "approve" && !row.actions[op].confirm)) return;
  }
  if (act === "pub-withdraw" && d.res) {
    const res = String(d.res);
    if (!colabConfirmed(JSON.stringify(["pub-withdraw", st.pid, res]), d.cpYes)) return;
    st.pubBusy = true; render(false);
    try {
      await colabPost(colabPoolApi(st.pid, "/public"), {action: "withdraw", resource: res}, t("colab.act_pub_withdraw"));
      const rawSubs = Array.isArray(p?.public_submissions) ? p.public_submissions : [];
      const meLow = String(ME?.name || "").toLowerCase();
      const prevKeys = st.publicDrop && st.publicDrop.snapSig === colabPubSubsSig(rawSubs) ? st.publicDrop.keys : [];
      st.publicDrop = {keys: [...new Set([...prevKeys, `${meLow}\0${res}`])], snapSig: colabPubSubsSig(rawSubs)};
      st.note = t("colab.msg_pub_withdrawn", {res});
      if (CED === st) cmsg(st.note);
      poll();
    } catch (e) {
      if (CED === st) st.err = colabFriendlyErr(/** @type {any} */ (e)?.message || e, t("colab.err_pub_withdraw"));
    } finally {
      if (CED === st) { st.pubBusy = false; render(false); }
    }
    return;
  }
  if (act === "pub-approve" && d.res && d.u) {
    const res = String(d.res), u = String(d.u);
    st.pubBusy = true; render(false);
    try {
      await colabPost(colabPoolApi(st.pid, "/public"), {action: "approve", user: u, resource: res}, t("colab.act_pub_approve"));
      const rawSubs = Array.isArray(p?.public_submissions) ? p.public_submissions : [];
      const prevKeys = st.publicApprove && st.publicApprove.snapSig === colabPubSubsSig(rawSubs) ? st.publicApprove.keys : [];
      st.publicApprove = {keys: [...new Set([...prevKeys, `${u.toLowerCase()}\0${res}`])], snapSig: colabPubSubsSig(rawSubs)};
      st.note = t("colab.msg_pub_approved", {user: u, res});
      if (CED === st) cmsg(st.note);
      poll();
    } catch (e) {
      if (CED === st) st.err = colabFriendlyErr(/** @type {any} */ (e)?.message || e, t("colab.err_pub_approve"));
    } finally {
      if (CED === st) { st.pubBusy = false; render(false); }
    }
    return;
  }
  if (act === "pub-reject" && d.res && d.u) {
    const res = String(d.res), u = String(d.u);
    if (!colabConfirmed(JSON.stringify(["pub-reject", st.pid, u, res]), d.cpYes)) return;
    st.pubBusy = true; render(false);
    try {
      await colabPost(colabPoolApi(st.pid, "/public"), {action: "reject", user: u, resource: res}, t("colab.act_pub_reject"));
      const rawSubs = Array.isArray(p?.public_submissions) ? p.public_submissions : [];
      const prevKeys = st.publicDrop && st.publicDrop.snapSig === colabPubSubsSig(rawSubs) ? st.publicDrop.keys : [];
      st.publicDrop = {keys: [...new Set([...prevKeys, `${u.toLowerCase()}\0${res}`])], snapSig: colabPubSubsSig(rawSubs)};
      st.note = t("colab.msg_pub_rejected", {user: u, res});
      if (CED === st) cmsg(st.note);
      poll();
    } catch (e) {
      if (CED === st) st.err = colabFriendlyErr(/** @type {any} */ (e)?.message || e, t("colab.err_pub_reject"));
    } finally {
      if (CED === st) { st.pubBusy = false; render(false); }
    }
    return;
  }
  if (act === "retry-share" && !colabAllowed(p, "manage_sharing")) return;
  if (["send-invites", "remove-member", "withdraw-invite"].includes(act) && !colabAllowed(p, "manage_members")) return;
  if (act === "send-invites") {
    if (!(st.inviteDraft || []).length) return;
    st.busy = true; render(false);
    try {
      const sent = await colabSendInviteDraft(st);
      st.note = t("colab.msg_inv_sent", {users: sent.join(t("colab.sep_comma"))});
      if (CED === st) cmsg(st.note);
    } catch (e) {
      st.err = colabFriendlyErr(e?.message || e, t("colab.err_inv_send"));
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
      await colabPost(colabPoolApi(st.pid, "/members/withdraw"), {invite_id: iid}, t("colab.act_withdraw_inv"));
      st.pendingInvites = (st.pendingInvites || []).filter(inv => String(inv.invite_id) !== iid);
      st.note = u ? t("colab.msg_inv_withdrawn_u", {u}) : t("colab.msg_inv_withdrawn");
      if (CED === st) cmsg(st.note);
      if (CED === st && ME?.account) colabLoadMembers(st);
      poll();
    } catch (e) {
      if (CED === st) st.err = colabFriendlyErr(e?.message || e, t("colab.err_inv_withdraw"));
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
      await colabPost(colabPoolApi(st.pid, "/members/remove"), {user: u}, t("colab.act_rm_mem", {u}));
      st.activeMembers = (st.activeMembers || []).filter(x => String(x).toLowerCase() !== u.toLowerCase());
      if (st.origWeights) delete st.origWeights[u.toLowerCase()];
      st.note = t("colab.msg_mem_removed", {u});
      if (CED === st) cmsg(st.note);
      if (CED === st && ME?.account) colabLoadMembers(st);
      poll();
    } catch (e) {
      if (CED === st) st.err = colabFriendlyErr(e?.message || e, t("colab.err_mem_remove"));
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
      await colabPost(colabPoolApi(st.pid, "/members/retry-share"), {user: u}, t("colab.act_retry_share", {u}));
      st.note = t("colab.msg_retry_share", {u});
      if (CED === st) cmsg(st.note);
      if (CED === st && ME?.account) colabLoadMembers(st);
      poll();
    } catch (e) {
      if (CED === st) st.err = colabFriendlyErr(e?.message || e, t("colab.err_retry_share"));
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
    if (!colabAllowed(p, "provider_token")) return;
    const configured = st.hostView?.provider?.configured ?? p?.provider_info?.configured;
    const action = act === "tok-revoke" ? "revoke" : (configured ? "rotate" : "issue");
    if (action !== "issue" && (!p.actions.provider_token.confirm || !colabConfirmed(JSON.stringify([act, st.pid]), d.cpYes))) return;
    st.busy = true; render(false);
    try {
      const j = await colabPost(colabPoolApi(st.pid, "/provider/token"), {action}, t("colab.act_tok_update"));
      st.tokenOnce = j.token || null;
      st.hostView = {...st.hostView, provider: {...st.hostView?.provider, configured: action !== "revoke"}};
      st.note = action === "revoke" ? t("colab.msg_tok_revoked") : t("colab.msg_tok_issued");
      poll();
    } catch (e) { st.err = colabFriendlyErr(e.message, t("colab.err_tok_update")); }
    if (CED === st) { st.busy = false; render(false); }
  }
}

/* ---------- Colab 自动抢卡调频、状态与记录抽屉（#/colab/grab/<pool_id>，复用 common.js 单端点时间轴） ---------- */
const COLAB_GRAB_MAX_TARGETS = 8;
const COLAB_GRAB_DEFAULT_SETTINGS = {interval_s: 30, default_wait_h: null};
/** @type {{pid: string, loading: boolean, refreshing?: boolean, pendingReload?: boolean, busy: boolean, err: string | null, note: string | null, data: any, cfg: ReturnType<typeof colabGrabSyncCfg> | null} | null} */
let CGRAB = null;
function colabGrabLeave() { CGRAB = null; colabGrabClockSync(); }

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
    const d = CGRAB.data;
    const cfg = CGRAB.cfg || colabGrabSyncCfg(d);
    return {
      mode: "single",
      stops: GRAB_INTERVAL_STOPS,
      val: colabGrabCfgSec(cfg),
      snap: grabIntervalSnapSec,
      step: grabIntervalStepSec,
      disabled: !colabAllowed(d, "grab_settings") || CGRAB.busy || CGRAB.loading,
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
    const r = await api(withScope(colabPoolApi(pid, "/host")), {cache: "no-store"}, {signal: deadline.signal});
    const j = await r.json();
    if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
    if (background && (st.busy || st.loading || st.data !== before)) return;
    if (CGRAB === st) {
      st.data = j;
      if (!background) st.cfg = colabGrabSyncCfg(j);
    }
  } catch (e) {
    if (background) return;
    if (CGRAB === st) st.err = colabFriendlyErr(e?.message || e, t("colab.err_grab_load"));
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
  if (!CGRAB || CGRAB.loading || CGRAB.busy || !LIVE || !CGRAB.data?.actions) return;
  const st = CGRAB;
  if (action.startsWith("gpu-") || action === "save-cfg") {
    if (!colabAllowed(st.data, "grab_settings") || !st.cfg) return;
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
  if (action === "unfreeze") {
    if (!colabAllowed(st.data, "unfreeze") || !st.data.actions.unfreeze.confirm) return;
    const key = JSON.stringify(["unfreeze", st.pid]);
    if (yes !== "1") {
      if (!popIs("colab", key)) {
        const hv = await colabFetchHostForUnfreeze(st.pid);
        if (CGRAB !== st) return;
        if (hv) st.data = hv;
      }
      colabConfirmed(key, yes);
      return;
    }
    if (!colabConfirmed(key, yes)) return;
  }
  if (action !== "unfreeze" && action !== "save-cfg") {
    const task = st.data.grab?.tasks?.find(x => x.id === tid);
    if (!colabAllowed(task, action)) return;
    if (task.actions[action].confirm && !colabConfirmed(JSON.stringify([action, st.pid, tid]), yes)) return;
  }
  st.busy = true; st.err = null; st.note = null; render(false);
  try {
    if (action === "save-cfg") {
      const c = st.cfg || colabGrabSyncCfg(st.data);
      const sec = grabIntervalParseSec(c.interval_s);
      const whStr = String(c.default_wait_h ?? "").trim();
      const wh = whStr === "" ? 0 : (/^\d+$/.test(whStr) ? Number(whStr) : NaN);
      if (!Number.isFinite(sec)) {
        throw new Error(t("colab.val_grab_interval", {min: GRAB_INTERVAL_MIN_S, max: GRAB_INTERVAL_MAX_S}));
      }
      if (!Number.isInteger(wh) || wh < 0 || wh > 720) {
        throw new Error(t("colab.val_grab_wait_h"));
      }
      const pool = colabPoolsList().find(p => p.pool_id === st.pid);
      const specs = st.data.accel_specs;
      const targets = c.targets.length ? colabGrabDraftTargets(c.targets, specs) : null;
      // 显式档位直接供调度和抢卡共用。恢复默认前先清旧回退，避免解除覆盖后旧顺位复活。
      if (specs && !targets && colabHasFallback(pool)) {
        await colabPost(colabPoolApi(st.pid, "/config"), {gpu_order: [], high_mem: false}, t("colab.act_clear_legacy_order"));
      }
      await colabPost(colabPoolApi(st.pid, "/grab/settings"),
        {targets: specs ? targets : undefined, interval_s: sec, default_wait_h: wh === 0 ? null : wh}, t("colab.act_save_grab_cfg"));
      st.note = t("colab.msg_grab_cfg_saved", {sec: axisFmtSec(sec)});
      cmsg(t("colab.msg_grab_cfg_updated"));
    } else {
      const isUnfreeze = action === "unfreeze";
      const suffix = isUnfreeze ? "/grab/settings" : `/grab/${encodeURIComponent(action)}`;
      const j = await colabPost(colabPoolApi(st.pid, suffix), isUnfreeze ? {unfreeze: true} : {id: tid}, isUnfreeze ? t("colab.act_unfreeze") : t("colab.act_generic"));
      if (isUnfreeze) delete COLAB_UNFREEZE_HOST[st.pid];
      const msgTxt = isUnfreeze ? t("colab.msg_unfrozen")
        : action === "try_now" ? (j.dispatched?.length ? t("colab.msg_try_dispatched") : t("colab.msg_try_checked"))
        : action === "resume" ? (j?.lease_frozen ? t("colab.msg_grab_resumed_frozen") : t("colab.msg_grab_resumed"))
        : t("colab.msg_grab_updated");
      st.note = msgTxt;
      cmsg(msgTxt);
    }
    if (CGRAB === st) await colabGrabLoad(st.pid);
    poll();
  } catch (e) {
    if (CGRAB === st) st.err = colabFriendlyErr(e?.message || e, t("colab.err_grab_update"));
  }
  if (CGRAB === st) { st.busy = false; colabGrabDrain(st); render(false); }
}
/** @param {ColabAccelSpec} spec @param {boolean} high @param {{vramMax: number, tflopsMax: number, cuMax: number}} scales */
function colabGrabSpecStrip(spec, high, scales) {
  const isCpu = spec.type === "CPU";
  const capacity = spec.vram_label || `${spec.vram_gb} GB`;
  const vramTxt = isCpu ? t("colab.spec_no_gpu") : `${capacity} ${spec.type === "TPU" ? "HBM" : t("colab.spec_vram")}`;
  const vramVal = Number(spec.vram_max_gb ?? spec.vram_gb ?? 0);
  const vramBar = !isCpu && vramVal > 0 && scales.vramMax > 0
    ? `<span class="colab-sbar is-vram" style="width:${Math.min(100, Math.max(8, 100 * vramVal / scales.vramMax)).toFixed(1)}%" aria-hidden="true"></span>` : "";
  const tflops = Number(spec.tflops || 0);
  const tfTxt = spec.tflops_label || (tflops > 0 ? `${tflops} TFLOPS` : t("colab.spec_cpu_only"));
  const tfBar = !isCpu && tflops > 0 && scales.tflopsMax > 0
    ? `<span class="colab-sbar is-tflops" style="width:${Math.min(100, Math.max(10, 100 * Math.sqrt(tflops / scales.tflopsMax))).toFixed(1)}%" aria-hidden="true"></span>` : "";
  const ram = high && spec.high_ram_gb ? spec.high_ram_gb : spec.ram_gb;
  const ramMain = ram ? `~${esc(ram)} GB` : esc(t("colab.spec_fixed_ram"));
  const ramHint = !high && spec.high_ram_gb
    ? `<span class="colab-spec-sep" aria-hidden="true"> · </span><small class="colab-spec-hm">${esc(t("colab.spec_high_ram", {gb: spec.high_ram_gb}))}</small>`
    : "";
  const cuRef = Number(spec.cu_rate_ref || 0);
  const cuLv = spec.cu_level || 1;
  const cuBar = cuRef > 0 && scales.cuMax > 0
    ? `<span class="colab-sbar is-cu lv-${cuLv}" style="width:${Math.min(100, Math.max(8, 100 * Math.sqrt(cuRef / scales.cuMax))).toFixed(1)}%" aria-hidden="true"></span>` : "";
  return `<div class="colab-spec num">
    <div class="colab-spec-cell colab-spec-vram" data-lbl="${esc(t("colab.spec_vram"))}"><span class="colab-spec-val">${esc(vramTxt)}</span>${vramBar}</div>
    <div class="colab-spec-cell colab-spec-compute" data-lbl="${esc(t("colab.spec_compute"))}"><span class="colab-spec-val">${esc(tfTxt)}</span>${tfBar}</div>
    <div class="colab-spec-cell colab-spec-ram${high ? " is-high" : ""}" data-lbl="${esc(t("colab.spec_ram"))}" aria-live="polite"><span class="colab-spec-val">${ramMain}</span>${ramHint}</div>
    <div class="colab-spec-cell colab-spec-cu" data-lbl="${esc(t("colab.spec_rate"))}" title="${esc(t("colab.spec_rate_tip"))}"><span class="colab-spec-val">${esc(spec.cu_label)}</span>${cuBar}</div>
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
  if (!specs) return `<div class="sm">${esc(t("colab.gd_allow_ro", {text: colabGrabTargetsText(list)}))}</div>`;
  const vals = Object.values(specs);
  const scales = {
    vramMax: Math.max(...vals.map(s => Number(s.vram_max_gb ?? s.vram_gb ?? 0)), 1),
    tflopsMax: Math.max(...vals.map(s => Number(s.tflops || 0)), 1),
    cuMax: Math.max(...vals.map(s => Number(s.cu_rate_ref || 0)), 1),
  };
  const available = Object.keys(specs).filter(a => !list.some(item => item.accel === a));
  const totalRows = list.length + available.length;
  const renderRow = (item, i, selected) => {
    const name = esc(item.accel), spec = specs[item.accel];
    const paired = list.some(other => other !== item && other.accel === item.accel);
    const choose = selected ? `data-cgrab="gpu-rm" data-tid="${i}" checked` : `data-cgrab="gpu-add" data-tid="${name}"`;
    const full = !selected && list.length >= COLAB_GRAB_MAX_TARGETS;
    const canDrag = !dis && totalRows > 1 && (selected || !full);
    const handleTip = selected ? t("colab.gd_drag_sel") : t("colab.gd_drag_add");
    const handle = `<span class="colab-gpu-hd${canDrag ? "" : " is-disabled"}"${canDrag ? ` data-cgrab-sort ${tip(handleTip)}` : ""} aria-hidden="true">${icon("grip")}</span>`;
    const move = (dir, label, arrow, edge) => `<button type="button" class="btn mini-btn" data-cgrab="gpu-${dir}" data-tid="${i}" aria-label="${esc(label)}${name}" title="${esc(label)}"${edge ? " disabled" : dis}>${arrow}</button>`;
    const order = selected ? `<span class="colab-gpu-move">${move("up", t("colab.gd_move_up"), "↑", i === 0)}${move("down", t("colab.gd_move_down"), "↓", i === list.length - 1)}</span>` : "";
    const lock = paired ? ` disabled title="${esc(t("colab.gd_lock_paired"))}"` : !selected ? ` disabled title="${esc(t("colab.gd_lock_unsel"))}"` : dis;
    const memory = spec?.fixed_high_mem
      ? `<span class="colab-gpu-fixed" title="${esc(t("colab.gd_fixed_hm_tip"))}">${esc(t("colab.gd_fixed_hm"))}</span>`
      : spec?.supports_high_mem ? `<label class="colab-gpu-mem"><input type="checkbox" aria-label="${esc(t("colab.gd_hm_aria", {name: item.accel}))}" data-cgrab="gpu-mem" data-tid="${i}"${item.high_mem ? " checked" : ""}${lock}>${esc(t("colab.rack_hm"))}</label>` : "";
    const rankTxt = selected ? t("colab.gd_rank_n", {n: i + 1}) : "–";
    const rowAttr = selected ? ` data-cgrab-idx="${i}"` : ` data-cgrab-accel="${name}"`;
    return `<div class="colab-gpu-row${selected ? " is-selected" : ""}" data-cgrab-row${rowAttr} data-mk="accel-${name}${paired ? "-" + item.high_mem : ""}">
      <div class="colab-gpu-head">
        ${handle}<label class="colab-gpu-name"><input type="checkbox" ${choose}${full ? " disabled" : dis}>
          <span class="colab-gpu-rank num">${esc(rankTxt)}</span><b>${name}</b>${spec ? `<small>${esc(spec.type)}</small>` : ""}</label>
        ${order}${spec?.model ? `<span class="colab-gpu-model sm mut">${esc(spec.model)}</span>` : ""}
        ${memory}
      </div>
      ${spec ? colabGrabSpecStrip(spec, item.high_mem, scales) : ""}
    </div>`;
  };
  const allRows = [
    ...list.map((item, i) => renderRow(item, i, true)),
    ...available.map((accel, j) => renderRow({accel, high_mem: false}, list.length + j, false)),
  ].join("");
  const rowsWrap = allRows ? `<div class="colab-gpu-rows">${allRows}</div>` : "";
  const specHead = `<div class="colab-spec-hd" aria-hidden="true"><span>${esc(t("colab.spec_vram"))}</span><span>${esc(t("colab.gd_hd_compute"))}</span><span>${esc(t("colab.spec_ram"))}</span><span>${esc(t("colab.gd_hd_rate"))}</span></div>`;
  const canReorder = !dis && totalRows > 1;
  const subHint = !list.length
    ? (canReorder ? t("colab.gd_sub_def_drag") : t("colab.gd_sub_def"))
    : canReorder ? t("colab.gd_sub_drag") : t("colab.gd_sub_cnt", {n: list.length});
  return `<div class="colab-adv-sec-hd"><b>${esc(t("colab.gd_sec_title"))}</b><span class="sm mut">${esc(subHint)}</span><span class="sp"></span>
    <button type="button" class="btn mini-btn" data-cgrab="gpu-reset" data-tid=""${list.length ? dis : " disabled"}>${esc(t("colab.gd_reset_btn"))}</button></div>
    <p class="colab-gpu-desc sm mut">${t("colab.gd_desc", {gpu: "<code># gpu=L4,A100</code>", vram: "<code># vram=</code>"})}</p>
    <div class="colab-gpu-list">${specHead}${rowsWrap}</div>
    <p class="colab-spec-note sm mut">${esc(t("colab.gd_note"))}</p>`;
}

// Colab 抢卡策略允许机型拖拽排顺位（复用 common.js 的 sortBind；键盘与触控亦支持 ↑↓ 按钮）
sortBind({handle: ".colab-gpu-hd[data-cgrab-sort]", row: ".colab-gpu-row[data-cgrab-row]", drop(row, from, to) {
  if (!CGRAB || CGRAB.busy || CGRAB.loading || !colabAllowed(CGRAB.data, "grab_settings") || !CGRAB.cfg) return;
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
  const pSnapPre = colabPoolsList().find(x => x.pool_id === pid);
  if (colabIsObserver(pSnapPre)) {
    return dHead(`<span class="fav">${icon("zap")}</span>`, esc(t("common.auto_grab")), esc(t("colab.obs_ro_badge")))
      + `<div class="db"><div class="lanbar ro-notice" data-colab-ro-note="1">${esc(t("colab.obs_drw_ro"))}</div></div>`
      + `<footer class="dft"><div class="rn"><button type="button" class="btn" data-dclose>${esc(t("common.close"))}</button></div></footer>`;
  }
  if (!CGRAB || CGRAB.pid !== pid) {
    const pre = D?._colab_host?.[pid] || null;
    CGRAB = {pid, loading: !pre, busy: false, err: null, note: null, data: pre, cfg: pre ? colabGrabSyncCfg(pre) : null};
    const opened = CGRAB;
    Promise.resolve().then(() => { if (CGRAB === opened) colabGrabLoad(pid); });
  }
  const st = CGRAB, d = st.data, grab = d?.grab || {}, tasks = grab.tasks || [], history = grab.history || [];
  const pSnap = colabPoolsList().find(x => x.pool_id === pid);
  if (colabIsObserver(pSnap) || colabIsObserver(d)) {
    return dHead(`<span class="fav">${icon("zap")}</span>`, esc(t("common.auto_grab")), esc(t("colab.obs_ro_badge")))
      + `<div class="db"><div class="lanbar ro-notice" data-colab-ro-note="1">${esc(t("colab.obs_drw_ro"))}</div></div>`
      + `<footer class="dft"><div class="rn"><button type="button" class="btn" data-dclose>${esc(t("common.close"))}</button></div></footer>`;
  }
  const isOwner = !!(d?.is_owner ?? pSnap?.is_owner);
  const canWriteGrab = colabAllowed(d, "grab_settings");
  const provObj = d?.provider;
  const provOnline = !!(provObj?.online ?? pSnap?.provider_online);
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
  const frozenDesc = provFrozen
    ? t("colab.gd_frozen_both")
    : t("colab.gd_frozen_only");
  const frozenBar = isFrozen
    ? `<div class="lanbar bad" style="margin-bottom:8px"><b>${esc(t("colab.gd_frozen_title"))}</b><span>${esc(frozenDesc)}</span><span class="sp"></span>${colabAllowed(d, "unfreeze") && d.actions.unfreeze.confirm ? colabConfirmBtn(JSON.stringify(["unfreeze", st.pid]), `data-cgrab="unfreeze" data-tid=""${st.busy ? " disabled" : ""}`, t("colab.gp_unfreeze"), colabUnfreezeImpact(d || COLAB_UNFREEZE_HOST[st.pid], pSnap?.grab_progress), "btn mini-btn pri") : ""}</div>`
    : "";
  const cfg = st.cfg || colabGrabSyncCfg(d);
  const axSec = colabGrabCfgSec(cfg);
  const disCfg = !canWriteGrab || st.busy || st.loading ? " disabled" : "";
  const axisHtml = renderGrabIntervalAxis({
    kind: "colab-grab",
    id: `cgrab-ax-${pid}`,
    val: axSec,
    headerLeft: t("colab.gd_axis_hdr"),
    ariaLabel: t("colab.gd_axis_aria"),
    disabled: !!disCfg,
    meta: {pid},
  });
  const cfgSec = `<section class="card">
    <div class="chd wrap"><b>${esc(t("colab.gd_cfg_title"))}</b></div>
    ${canWriteGrab ? colabGrabTargetEditor(cfg.targets, disCfg, d.accel_specs) : `<div class="sm">${esc(t("colab.gd_cfg_ro", {targets: colabGrabTargetsText(d?.targets || pSnap?.grab_progress?.targets), sec: axisFmtSec(axSec), wait: Number(cfg.default_wait_h) ? t("colab.gd_wait_h", {h: cfg.default_wait_h}) : t("colab.ed_unlimited")}))}</div>`}
    ${canWriteGrab ? `
    ${axisHtml}
    <div class="sm mut grab-axis-note">${esc(t("colab.gd_axis_note"))}</div>
    <div class="colab-grab-cfg">
      <label class="colab-num-field">
        <span class="colab-field-lbl">${esc(t("colab.gd_int_lbl"))}</span>
        <input class="ain" type="number" inputmode="numeric" min="15" max="3600" step="1" data-cgrabf="interval_s" value="${esc(cfg.interval_s)}"${disCfg}>
        <span class="colab-field-hint">${esc(t("colab.gd_int_hint"))}</span>
      </label>
      <label class="colab-num-field">
        <span class="colab-field-lbl">${esc(t("colab.gd_wait_lbl"))}</span>
        <input class="ain" type="number" min="0" max="720" step="1" data-cgrabf="default_wait_h" value="${esc(cfg.default_wait_h)}"${disCfg}>
        <span class="colab-field-hint">${esc(t("colab.gd_wait_hint"))}</span>
      </label>
    </div>
    <div class="rn" style="margin-top:8px"><button type="button" class="btn mini-btn pri" data-cgrab="save-cfg" data-tid=""${disCfg}>${esc(t("colab.gd_save_btn"))}</button></div>` : ""}
  </section>`;

  const actCtx = {busy: st.busy};
  const gpTasks = Array.isArray(d?.grab_progress?.tasks)
    ? d.grab_progress.tasks
    : (Array.isArray(pSnap?.grab_progress?.tasks) ? pSnap.grab_progress.tasks : []);
  const rows = tasks.length ? tasks.map(task => {
    const stMeta = colabGrabStatusMeta(task.status, task);
    const reasonMeta = colabGrabReasonMeta(task.last_reason);
    const reasonTag = reasonMeta && task.last_reason === "session_cap"
      ? `<span class="badge ${reasonMeta.cls} tag-sm">${esc(reasonMeta.label)}</span>`
      : "";
    const matchMeta = _colabGrabTaskMatchMeta(task, gpTasks);
    const matchTagHtml = _colabManualMatchTagHtml(matchMeta.accel, matchMeta.shortCode, isOwner);
    const att = colabGrabTaskNeedsAttention(task);
    const acts = d?.actions ? colabGrabActionBtns(pid, task, actCtx, "drawer") : "";
    const noteTxt = colabFriendlyErr(colabGrabTaskNoteRaw(task, reasonMeta), "");
    const tryN = Number(task.try_count || 0);
    const drawerInelig = d?.ineligible_tiers || d?.grab?.ineligible_tiers || pSnap?.grab_progress?.ineligible_tiers;
    const metaBits = [
      _colabTaskTargetsText(task, d?.targets || pSnap?.grab_progress?.targets, drawerInelig, {useMatched: true}),
      tryN > 0 ? t("colab.gp_try_n", {n: tryN}) : t("colab.gd_try_none"),
      task.next_retry_at && Number(task.next_retry_at) > now
        ? t(colabGrabIsAutoBackoff(task) ? "colab.gp_auto_retry_at" : "colab.gp_next_retry", {ts: tsHM(Number(task.next_retry_at))})
        : "",
    ].filter(Boolean).join(" · ");
    return `<div class="grab-card${att ? " grab-att" : ""}">
      <div class="chd wrap"><b>${esc(task.job_name || task.accel || task.id)}</b><span class="badge ${stMeta.cls}">${esc(stMeta.label)}</span>${reasonTag}${matchTagHtml}<span class="sp"></span>${acts}</div>
      <div class="sm mut num" style="margin-top:3px">${esc(metaBits)}</div>
      ${noteTxt ? `<div class="sm mut" style="margin-top:4px">${esc(noteTxt)}</div>` : ""}
    </div>`;
  }).join("") : `<div class="empty colab-queue-empty">${esc(st.loading ? t("colab.gd_empty_loading") : t("colab.gd_empty"))}</div>`;

  const histHtml = history.length ? history.map(h => {
    const hm = colabGrabStatusMeta(h.status);
    const note = colabFriendlyErr((h.cancel_reason && h.last_note) || h.last_err || h.last_note || "", "");
    return `<div class="colab-grab-hist-row sm">
      <div class="colab-grab-hist-top"><b>${esc(h.job_name || h.id)}</b><span class="badge ${hm.cls} tag-sm">${esc(hm.label)}${h.collapse_count > 1 ? " ×" + esc(h.collapse_count) : ""}</span><span class="sp"></span><span class="mut num">${esc(tsNear(h.done_at || h.updated_at))}</span></div>
      ${note ? `<div class="mut">${esc(note)}</div>` : ""}
    </div>`;
  }).join("") : `<div class="sm mut">${esc(t("colab.gd_hist_empty"))}</div>`;

  const grabProvDiag = colabProviderDiagHtml(provObj || pSnap?.provider_info, grab, now, isOwner);
  const grabProvSec = grabProvDiag
    ? `<section class="card"><div class="chd wrap"><b>${esc(t("colab.gd_prov_title"))}</b></div>${grabProvDiag}</section>`
    : "";
  if (LIVE) setTimeout(colabGrabClockSync, 0);
  return dHead(`<span class="fav">${icon("zap")}</span>`, esc(t("colab.gd_title", {pid})), esc(t("colab.gd_subtitle")), "", helpTip("colab_queue_grab"))
    + `<div class="db">${st.err ? `<div class="rn-err">${esc(st.err)}</div>` : ""}${st.note ? `<div class="rn-state">${esc(st.note)}</div>` : ""}${!d?.actions || !LIVE ? '<div class="lanbar ro-notice">' + esc(t("colab.actions_missing")) + "</div>" : ""}${supplyBanner}${frozenBar}${grabProvSec}${cfgSec}<section class="card"><div class="chd"><b>${esc(t("colab.gd_tasks_title"))}</b></div>${rows}</section><section class="card"><div class="chd"><b>${esc(t("colab.gd_hist_title"))}</b></div><div class="colab-grab-hist">${histHtml}</div></section></div>`
    + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>${esc(t("common.close"))}</button></div></footer>`;
}

/** 提交「接受邀请」弹窗表单（校验必填 Google 邮箱并调用 POST /members/accept）。 @param {string} pid @param {string} iid */
async function colabInvAcceptSubmit(pid, iid) {
  if (!LIVE || !ME?.account || !pid || !iid || !popIs("colab-inv-accept", iid)) return;
  if (COLAB_LIVE.busyKey === iid) return;
  const inputEl = /** @type {HTMLInputElement | null} */ (document.getElementById("cbinv-ge"));
  const rawEmail = String(POP?.draft?.ge ?? inputEl?.value ?? "").trim();
  if (!rawEmail) {
    POP.err = t("colab.inv_ge_required");
    return render(false);
  }
  const invObj = colabInvitationsList().find(x => String(x.invite_id) === iid);
  COLAB_LIVE.busyKey = iid;
  POP.err = null;
  render(false);
  try {
    await colabPost(colabPoolApi(pid, "/members/accept"), {invite_id: iid, google_email: rawEmail}, t("colab.inv_accept_btn"));
    popClose();
    colabDropLocalInvitation(iid);
    if (typeof accLoad === "function") accLoad("googleEmail");
    cmsg(t("colab.msg_inv_joined", {label: invObj?.label || pid}));
    await colabEnsureLive(true);
    poll();
  } catch (e) {
    const msg = colabFriendlyErr(e?.message || e, t("colab.err_inv_accept"));
    if (popIs("colab-inv-accept", iid)) POP.err = msg;
    else cmsg(t("colab.msg_op_failed", {msg}));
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
    const pid = String(d.cpid);
    COLAB_RACKS_TAB[pid] = d.tab === "history" ? "history" : "live";
    render(false);
    return;
  }
  if (act === "cu-win" && d.cpid && d.win) {
    if (["24h", "7d", "30d", "all"].includes(d.win)) {
      loadColabLedger(String(d.cpid), {win: /** @type {"24h" | "7d" | "30d" | "all"} */ (d.win), limit: COLAB_LEDGER_PAGE});
    }
    return;
  }
  if (act === "cu-more" && d.cpid) {
    const pid = String(d.cpid);
    const cur = colabLedgerState(pid);
    const nextLim = cur.loaded ? Math.min(COLAB_LEDGER_MAX, cur.limit + COLAB_LEDGER_PAGE) : 100;
    loadColabLedger(pid, {win: cur.win, limit: nextLim});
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
  if (act === "drive-auth-done") {
    return colabDriveAuthMark(true);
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
      await colabPost(colabPoolApi(pid, "/members/decline"), {invite_id: iid}, t("colab.inv_decline_btn"));
      colabDropLocalInvitation(iid);
      cmsg(t("colab.msg_inv_declined"));
      await colabEnsureLive(true);
      poll();
    } catch (e) {
      cmsg(t("colab.msg_op_failed", {msg: colabFriendlyErr(e?.message || e)}));
      colabEnsureLive(true);
    } finally {
      if (COLAB_LIVE.busyKey === iid) COLAB_LIVE.busyKey = null;
      render(false);
    }
    return;
  }
  if (act === "leave-pool") {
    const poolObj = colabPoolsList().find(x => x.pool_id === pid);
    if (!colabAllowed(poolObj, "leave") || !poolObj.actions.leave.confirm) return;
    if (!colabConfirmed(JSON.stringify(["leave-pool", pid]), d.cpYes)) return;
    COLAB_LIVE.busyKey = pid;
    render(false);
    try {
      await colabPost(colabPoolApi(pid, "/members/leave"), {}, t("colab.act_leave"));
      const leftLabel = poolObj?.label || pid;
      colabClearPoolCache(pid);
      cmsg(t("colab.msg_left", {label: leftLabel}));
      await colabEnsureLive(true);
      poll();
    } catch (e) {
      cmsg(t("colab.msg_op_failed", {msg: colabFriendlyErr(e?.message || e)}));
    } finally {
      if (COLAB_LIVE.busyKey === pid) COLAB_LIVE.busyKey = null;
      render(false);
    }
    return;
  }
  const poolObj = colabPoolsList().find(x => x.pool_id === pid);
  if (!LIVE || !poolObj?.actions) return;
  try {
    if (["kill-keep", "release", "q-rm", "q-cancel-res"].includes(act)) {
      if (!d.proj || !d.jobs || !d.job) return;
      if (act === "q-rm") {
        if (!colabWaitingAction(poolObj, d, "remove")) return;
      } else if (act === "q-cancel-res") {
        if (!colabCancelResTarget(poolObj, d)) return;
      } else {
        const op = act === "release" ? "stop_release" : "stop";
        const job = (poolObj.warm_cards || []).flatMap(c => [...(c.slots || []), c]).find(c =>
          c.attempt_id === d.aid && c.project === d.proj && c.jobs_name === d.jobs && c.job_name === d.job
          && c.actions?.[op]);
        if (!colabAllowed(job, op) || !job.actions[op].confirm) return;
      }
      const id = act === "q-cancel-res"
        ? `${d.cpSrc === "card" ? "card" : "wait"}:${d.jid}`
        : (act === "q-rm" ? d.jid : d.managed === "1" && d.aid);
      if (!id) return;
      if (!colabConfirmed(colabJobKey(act, pid, d.proj, d.jobs, d.job, id), d.cpYes)) return;
      render(false);
    }
    if (act === "release-warm") {
      const keyId = d.sname || d.hid || "";
      if (!keyId) return;
      const matchWc = (poolObj.warm_cards || []).find(c =>
        c && (d.sname ? String(c.session_name || "") === d.sname : String(c.host_id || "") === d.hid)
        && (!d.hid || !c.host_id || String(c.host_id) === d.hid),
      );
      if (!colabAllowed(matchWc, "release") || !matchWc.actions.release.confirm) return;
      if (!colabConfirmed(JSON.stringify(["release-warm", pid, keyId]), d.cpYes)) return;
      render(false);
      /** @type {Record<string, any>} */
      const relBody = {session_name: d.sname || undefined, host_id: d.hid || undefined};
      if (matchWc.actions.release.confirm_recovery_cancel || d.recCancel === "1") {
        relBody.instance_id = d.iid || matchWc.instance_id || undefined;
        relBody.confirm_recovery_cancel = true;
        const rawGen = d.recGen !== undefined && d.recGen !== "" ? Number(d.recGen) : matchWc.actions.release.recovery_generation;
        if (typeof rawGen === "number" && Number.isFinite(rawGen)) relBody.recovery_generation = rawGen;
      }
      const j = await colabPost(colabPoolApi(pid, "/cards/release"), relBody, t("colab.act_rel_warm"));
      cmsg(j.result_held
        ? t("colab.msg_rel_held")
        : (j.already_releasing ? t("colab.msg_rel_already") : t("colab.msg_rel_sent", {id: j.session_name || keyId})));
    } else if (act === "sync-provider") {
      if (!colabAllowed(poolObj, "sync") || COLAB_SYNCING[pid]) return;
      COLAB_SYNCING[pid] = true;
      render(false);
      try {
        const j = await colabPost(colabPoolApi(pid, "/sync"), {}, t("colab.act_sync"));
        cmsg(j.msg || t("colab.msg_sync_sent"));
      } finally {
        COLAB_SYNCING[pid] = false;
      }
    } else if (act.startsWith("grab-")) {
      if (COLAB_GRAB_BUSY[pid]) return;
      const sub = act.slice(5);
      const tid = d.tid || "";
      if (sub === "unfreeze") {
        if (!colabAllowed(poolObj, "unfreeze") || !poolObj.actions.unfreeze.confirm) return;
        const key = JSON.stringify(["grab-unfreeze", pid]);
        if (d.cpYes !== "1") {
          if (!popIs("colab", key)) {
            COLAB_GRAB_BUSY[pid] = true;
            try {
              await colabFetchHostForUnfreeze(pid);
            } finally {
              COLAB_GRAB_BUSY[pid] = false;
            }
          }
          colabConfirmed(key, d.cpYes);
          return;
        }
        if (!colabConfirmed(key, d.cpYes)) return;
      } else {
        const task = poolObj.grab_progress?.tasks?.find(x => x.id === tid);
        const op = sub === "try" ? "try_now" : sub;
        if (!tid || !colabAllowed(task, op)) return;
        if (task.actions[op].confirm && !colabConfirmed(JSON.stringify([act, pid, tid]), d.cpYes)) return;
      }
      COLAB_GRAB_BUSY[pid] = true;
      render(false);
      try {
        if (sub === "unfreeze") {
          await colabPost(colabPoolApi(pid, "/grab/settings"), {unfreeze: true}, t("colab.act_unfreeze"));
          delete COLAB_UNFREEZE_HOST[pid];
          cmsg(t("colab.msg_unfrozen"));
        } else {
          const apiSub = sub === "try" ? "try_now" : sub;
          const j = await colabPost(colabPoolApi(pid, `/grab/${encodeURIComponent(apiSub)}`), {id: tid}, t("colab.act_grab_op"));
          cmsg(apiSub === "try_now"
            ? (j.dispatched?.length ? t("colab.msg_try_dispatched") : t("colab.msg_try_checked"))
            : apiSub === "pause" ? t("colab.msg_grab_paused")
            : apiSub === "resume" ? (j?.lease_frozen ? t("colab.msg_grab_resumed_frozen") : t("colab.msg_grab_resumed"))
            : apiSub === "cancel" ? t("colab.msg_grab_cancelled")
            : t("colab.msg_grab_updated"));
        }
      } finally {
        COLAB_GRAB_BUSY[pid] = false;
      }
    } else if (act === "adopt") {
      const isWeb = d.msrc === "web";
      const ep = String(d.ep || "").trim();
      const sname = String(d.sname || "").trim();
      if (isWeb ? !ep : !sname) return;
      /** @type {{source: "cli" | "web", endpoint: string, session_name: string, name: string, host_id: string, instance_id: string}} */
      const item = {
        source: isWeb ? "web" : "cli",
        endpoint: ep,
        session_name: isWeb ? "" : sname,
        name: isWeb ? "" : sname,
        host_id: isWeb ? "" : String(d.hid || "").trim(),
        instance_id: isWeb ? "" : String(d.iid || "").trim(),
      };
      const authSrc = colabManualSourceOf(
        CGRAB && CGRAB.pid === pid ? CGRAB.data : null,
        CED && CED.pid === pid ? CED.hostView : null,
        poolObj,
      );
      const matched = authSrc
        ? colabManualSessions(authSrc).find(x => isWeb
          ? (x.source === "web" && x.endpoint === ep)
          : (x.source !== "web" && (x.session_name === sname || x.name === sname) && (!ep || !x.endpoint || x.endpoint === ep)))
        : null;
      const adoptKey = matched ? colabManualKey(pid, matched) : colabManualKey(pid, item);
      if (!colabAllowed(matched, "adopt")) return;
      if (COLAB_ADOPTING[adoptKey] || COLAB_MANUAL_STOPPING[adoptKey]) return;
      if (COLAB_MANUAL_STOP_ASK === adoptKey) COLAB_MANUAL_STOP_ASK = null;
      const dispName = isWeb ? colabManualDisplay(item).title : sname;
      COLAB_ADOPTING[adoptKey] = true;
      render(false);
      try {
        const res = await colabPost(colabPoolApi(pid, "/adopt"), colabAdoptPayload(item), t("colab.act_adopt"));
        const msg = res?.already_adopted
          ? t("colab.msg_already_adopted", {name: dispName, pid})
          : t("colab.msg_adopted", {name: dispName, pid});
        cmsg(msg);
        if (CED && CED.pid === pid) { CED.note = msg; CED.err = null; }
        if (CGRAB && CGRAB.pid === pid) { CGRAB.note = msg; CGRAB.err = null; }
        if (CED && CED.pid === pid && !CED.hostLoading) colabLoadHostView(CED);
        if (CGRAB && CGRAB.pid === pid) colabGrabLoad(pid, true);
      } catch (e) {
        const errMsg = t("colab.msg_op_failed", {msg: colabFriendlyErr(e?.message || e)});
        cmsg(errMsg);
        if (CED && CED.pid === pid) { CED.err = errMsg; CED.note = null; }
        if (CGRAB && CGRAB.pid === pid) { CGRAB.err = errMsg; CGRAB.note = null; }
      } finally {
        delete COLAB_ADOPTING[adoptKey];
      }
      poll();
      render(false);
      return;
    } else if (act === "manual-stop-cancel") {
      COLAB_MANUAL_STOP_ASK = null;
      render(false);
      return;
    } else if (act === "manual-stop-ask" || act === "manual-stop-go") {
      const isWeb = d.msrc === "web";
      const ep = String(d.ep || "").trim();
      const sname = String(d.sname || "").trim();
      if (isWeb ? !ep : !sname) return;
      /** @type {{source: "cli" | "web", endpoint: string, session_name: string, name: string, host_id: string, instance_id: string}} */
      const item = {
        source: isWeb ? "web" : "cli",
        endpoint: ep,
        session_name: isWeb ? "" : sname,
        name: isWeb ? "" : sname,
        host_id: "",
        instance_id: "",
      };
      const authSrc = colabManualSourceOf(
        CGRAB && CGRAB.pid === pid ? CGRAB.data : null,
        CED && CED.pid === pid ? CED.hostView : null,
        poolObj,
      );
      const matched = authSrc
        ? colabManualSessions(authSrc).find(x => isWeb
          ? (x.source === "web" && x.endpoint === ep)
          : (x.source !== "web" && (x.session_name === sname || x.name === sname) && (!ep || !x.endpoint || x.endpoint === ep)))
        : null;
      const stopKey = matched ? colabManualKey(pid, matched) : colabManualKey(pid, item);
      if (!colabAllowed(matched, "stop") || !matched?.actions.stop.confirm) {
        if (COLAB_MANUAL_STOP_ASK === stopKey) COLAB_MANUAL_STOP_ASK = null;
        render(false);
        return;
      }
      if (COLAB_MANUAL_STOPPING[stopKey] || COLAB_ADOPTING[stopKey]) return;
      if (act === "manual-stop-ask") {
        COLAB_MANUAL_STOP_ASK = stopKey;
        render(false);
        return;
      }
      if (COLAB_MANUAL_STOP_ASK !== stopKey) return;
      const dispName = isWeb ? colabManualDisplay(item).title : sname;
      COLAB_MANUAL_STOP_ASK = null;
      COLAB_MANUAL_STOPPING[stopKey] = "sending";
      render(false);
      try {
        const res = await colabPost(colabPoolApi(pid, "/manual/stop"), colabManualStopPayload(item), t("colab.act_manual_stop"));
        cmsg(res?.msg || t("colab.msg_manual_stopping", {name: dispName}));
        if (res?.pending === false) delete COLAB_MANUAL_STOPPING[stopKey];
        else if (COLAB_MANUAL_STOPPING[stopKey] === "sending") COLAB_MANUAL_STOPPING[stopKey] = {afterSeq: overviewSeq, refD: D};
        if (CED && CED.pid === pid && !CED.hostLoading) colabLoadHostView(CED);
        if (CGRAB && CGRAB.pid === pid) colabGrabLoad(pid, true);
      } catch (e) {
        delete COLAB_MANUAL_STOPPING[stopKey];
        cmsg(t("colab.msg_op_failed", {msg: colabFriendlyErr(e?.message || e)}));
      }
      poll();
      render(false);
      return;
    } else if (act === "kill-keep" || act === "release") {
      await colabPost("api/queue/kill", {
        project: d.proj, host: `${pid}:${d.jobs}`, job: d.job, attempt_id: d.aid, release: act === "release",
      }, t("colab.act_stop"));
      cmsg(act === "release" ? t("colab.msg_released") : t("colab.msg_kill_keep"));
    } else if (act === "q-top") {
      if (!colabWaitingAction(poolObj, d, "move")) return;
      if (!d.before || d.before === d.job) return;
      await colabPost("api/queue/move", {
        project: d.proj,
        from_host: pid,
        from_jobs: d.jobs,
        to_host: pid,
        to_jobs: d.jobs,
        job: d.job,
        before: d.before,
      }, t("colab.act_top"));
      cmsg(t("colab.msg_topped", {job: d.job}));
    } else if (act === "q-rm") {
      await colabPost("api/queue/rm", {project: d.proj, host: pid, jobs: d.jobs, job: d.job, job_id: Number(d.jid)}, t("colab.act_cancel_q"));
      cmsg(t("colab.msg_q_cancelled", {job: d.job}));
    } else if (act === "q-cancel-res") {
      const res = await colabPost("api/queue/rm", {
        project: d.proj,
        host: pid,
        jobs: d.jobs,
        names: [d.job],
        job_id: Number(d.jid),
        cancel_reservation: true,
      }, t("colab.act_cancel_res"));
      const fallback = res?.result === "removed"
        ? t("colab.msg_res_removed", {job: d.job})
        : res?.result === "cancel_pending"
        ? t("colab.msg_res_pending")
        : res?.result === "running_confirmed"
        ? t("colab.msg_res_running")
        : t("colab.msg_res_review");
      cmsg(res?.reason || fallback);
    }
    poll();
  } catch (e) {
    cmsg(t("colab.msg_op_failed", {msg: colabFriendlyErr(e?.message || e)}));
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
  if (!LIVE || !ME?.name) return;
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
      COLAB_OAUTH.data = D?._colab_drive_oauth_client || {configured: false, can_manage: ME?.role === "admin" && ME?.entry !== "public"};
      COLAB_OAUTH.loaded = true;
      COLAB_OAUTH.err = null;
      return;
    }
    if (!r.ok) {
      COLAB_OAUTH.err = (typeof j?.error === "string" && j.error.trim())
        ? j.error.trim()
        : t("colab.err_oauth_load");
      return;
    }
    COLAB_OAUTH.data = j;
    COLAB_OAUTH.loaded = true;
    COLAB_OAUTH.err = null;
  } catch (e) {
    if (COLAB_OAUTH.reqId !== reqId || ME?.name !== user) return;
    const msg = String(e?.message || "");
    COLAB_OAUTH.err = /^HTTP\s+\d+/i.test(msg)
      ? t("colab.err_oauth_load")
      : colabFriendlyErr(msg || e, t("colab.err_oauth_load_short"));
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
    colabDriveOauthFormError(t("colab.err_oauth_size"));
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
    colabDriveOauthFormError(t("colab.err_oauth_read"));
  };
  reader.readAsText(file, "utf-8");
}

/**
 * 解析脱敏的团队 Google Drive OAuth 应用名（所有已登录成员可读，绝不暴露 secret）。
 * 仅在需要展示授权引导框时按需拉取一次并复用 COLAB_OAUTH 缓存。
 * @returns {string}
 */
function colabDriveOauthAppName() {
  if (!LIVE) {
    return String(D?._colab_drive_oauth_client?.app_name || D?._drive_oauth_app_name || "").trim();
  }
  if (!ME?.name) return "";
  if (COLAB_OAUTH.user !== ME.name) {
    colabDriveOauthReset();
    COLAB_OAUTH.user = ME.name;
  }
  if (!COLAB_OAUTH.loaded && !COLAB_OAUTH.loading && !COLAB_OAUTH.err) {
    setTimeout(() => colabDriveOauthLoad(false), 0);
  }
  return COLAB_OAUTH.loaded && typeof COLAB_OAUTH.data?.app_name === "string"
    ? COLAB_OAUTH.data.app_name.trim()
    : "";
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
function colabDriveOauthTopBtn(model = null, activeTab = "", r = null) {
  if (isFullView()) return "";
  if (model && activeTab === "shared") {
    const cur = pickEntityItem(model.sharedByOthers || [], r?.item, p => p.pool_id);
    if (cur && colabIsObserver(cur)) return "";
  }
  const info = colabDriveOauthInfo();
  if (!info?.configured) return "";
  const masked = String(info.client_id_masked || "");
  const appNm = String(info.app_name || "");
  const tipTxt = t("colab.oauth_top_tip", {app: appNm ? t("colab.paren_sp", {text: appNm}) : "", mask: masked ? ` · ${masked}` : ""});
  return `<button type="button" class="btn" data-colab-oauth-btn="1" data-drw="${DH.colaboauth()}" aria-label="${esc(t("colab.oauth_top_btn"))}"${COLAB_OAUTH.busy ? " disabled" : ""} ${tip(tipTxt)}>${icon("cloud")}<span class="dsk">${esc(t("colab.oauth_top_btn"))}</span></button>`;
}

function colabDriveOauthWritable(info) {
  return !LIVE || (ME?.entry !== "public" && ME?.write !== false && info.can_manage !== false);
}

function colabDriveOauthAdminBar() {
  const info = colabDriveOauthInfo();
  if (!info || info.configured) return "";
  if (LIVE && !COLAB_OAUTH.loaded && COLAB_OAUTH.err) return `<div class="lanbar bad">${esc(COLAB_OAUTH.err)}</div>`;
  const action = colabDriveOauthWritable(info)
    ? `<button type="button" class="btn mini-btn pri" data-drw="${DH.colaboauth()}">${esc(t("colab.oauth_cfg_btn"))}</button>`
    : esc(t("colab.oauth_lan_only"));
  return `<section class="lanbar wrap sm" data-colab-oauth-admin="1" data-configured="0">
    <b>${esc(t("colab.oauth_bar_title"))}</b><span>${t("colab.oauth_bar_desc", {cmd: "<code>labmon colab drive-login</code>"})}</span>
    <span class="sp"></span>${action}</section>`;
}

function colabDriveOauthDrawer() {
  if (ME?.role !== "admin") return "";
  const info = colabDriveOauthInfo(), st = COLAB_OAUTH;
  const head = dHead(`<span class="fav">${icon("cloud")}</span>`, esc(t("colab.oauth_drw_title")), esc(t("colab.oauth_drw_sub")));
  if (!info) return head + `<div class="db mut">${esc(t("colab.oauth_drw_loading"))}</div>`;
  if (!st.loaded && st.err && LIVE) return head + `<div class="db"><div class="rn-err">${esc(st.err)}</div></div>`;
  const summary = info.configured ? `<section class="coauth-summary sm">
    <div class="row wrap"><span class="badge b-ok tag-sm">${esc(t("colab.oauth_configured"))}</span><b>${esc(info.app_name || t("colab.oauth_unnamed"))}</b></div>
    <code>Client ID · ${esc(info.client_id_masked || "—")}</code></section>` : "";
  const start = head + `<div class="db coauth">${summary}`;
  if (!colabDriveOauthWritable(info)) return start + `<div class="sm mut">${esc(t("colab.oauth_lan_edit"))}</div></div>`;
  const json = st.mode === "json", dis = st.busy ? " disabled" : "";
  const fields = json
    ? `<div class="field">
        <div class="row wrap"><label for="coauth-json">${esc(t("colab.oauth_json_lbl"))}</label><span class="sp"></span>
          <button type="button" class="btn mini-btn" data-cp-act="oauth-file"${dis}>${esc(t("colab.oauth_pick_file"))}</button>
          <input id="coauth-file" type="file" accept=".json,application/json" data-coauth-file="1" hidden${dis}>
        </div>
        <textarea id="coauth-json" class="ain mono" rows="4" spellcheck="false" autocomplete="off" data-coauth="raw_json" placeholder="${esc(t("colab.oauth_json_ph"))}"${dis}>${esc(st.rawJson)}</textarea>
      </div>`
    : `<label>Client ID<input class="ain mono" autocomplete="off" data-coauth="client_id" value="${esc(st.clientId)}" placeholder="123456-xxxx.apps.googleusercontent.com"${dis}></label>
       <label>Client Secret<input class="ain mono" type="password" autocomplete="new-password" data-coauth="client_secret" value="${esc(st.clientSecret)}"${dis}></label>`;
  const clear = info.configured ? colabConfirmBtn(JSON.stringify(["oauth-clear"]), `data-cp-act="oauth-clear"${dis}`,
    t("colab.oauth_clear_btn"), t("colab.oauth_clear_impact")) : "";
  return start + `
    <div class="seg form-seg" role="group" aria-label="${esc(t("colab.oauth_mode_aria"))}">
      <button type="button" class="${json ? "on" : ""}" aria-pressed="${json}" data-cp-act="oauth-mode" data-mode="json"${dis}>${esc(t("colab.oauth_mode_json"))}</button>
      <button type="button" class="${json ? "" : "on"}" aria-pressed="${!json}" data-cp-act="oauth-mode" data-mode="manual"${dis}>${esc(t("colab.oauth_mode_manual"))}</button>
    </div>
    <div class="aform" data-colab-oauth-form="1">
      ${fields}
      <label>${esc(t("colab.oauth_app_lbl"))}<input class="ain" maxlength="80" data-coauth="app_name" value="${esc(st.appName)}" placeholder="${esc(t("colab.oauth_app_ph"))}"${dis}></label>
      <div id="coauth-error" role="alert" class="rn-err"${st.err ? "" : " hidden"}>${esc(st.err)}</div>
      <button type="button" class="btn pri" data-cp-act="oauth-save"${dis}>${esc(st.busy ? t("colab.mem_processing") : t("colab.oauth_save_btn"))}</button>
    </div>
    <details class="dfold"><summary>${esc(t("colab.oauth_help_sum"))}</summary>
      <ol class="sm mut">
        <li>${t("colab.oauth_help_1", {api: "<b>Google Drive API</b>"})}</li>
        <li>${t("colab.oauth_help_2", {path: `<b>${esc(t("colab.oauth_help_2_path"))}</b>`, kind: `<b>${esc(t("colab.oauth_help_2_kind"))}</b>`})}</li>
        <li>${t("colab.oauth_help_3", {path: `<b>${esc(t("colab.oauth_help_3_path"))}</b>`, btn: `<b>${esc(t("colab.oauth_help_3_btn"))}</b>`})}</li>
        <li>${t("colab.oauth_help_4", {path: `<b>${esc(t("colab.man_oauth_path"))}</b>`})}</li>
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
    st.err = st.mode === "manual" ? t("colab.oauth_err_manual") : t("colab.oauth_err_json");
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
      if (r.status === 404) throw new Error(t("colab.oauth_err_404"));
      if (!r.ok) throw new Error(summary.error || t("colab.oauth_err_clear"));
    } else {
      summary = await colabPost(url, body, t("colab.oauth_act_save"));
    }
    if (reqId !== st.reqId) return;
    st.data = summary;
    st.loaded = true;
    cmsg(clear ? t("colab.oauth_msg_cleared") : t("colab.oauth_msg_saved", {mask: summary.client_id_masked || t("colab.oauth_msg_ready")}));
    if (draftId === st.draftId) closeDrw();
  } catch (e) {
    if (draftId === st.draftId) st.err = colabFriendlyErr(e?.message || e, clear ? t("colab.oauth_err_clear_short") : t("colab.oauth_err_save_short"));
  } finally {
    if (reqId === st.reqId) {
      st.busy = false;
      render(false);
    }
  }
}
