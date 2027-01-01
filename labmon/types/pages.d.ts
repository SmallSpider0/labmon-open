// 模板注入的全局值。登录页没有快照，项目页没有工作台登记表。
import type {ColabActions, AnnouncementItem, AnnouncementLevel, Language, MeLangReq, MeResp, OverviewSnap, ProjectEvents, ProjectSnap} from "./api";

declare global {
  let ME: MeResp | null;
  let D: Partial<Pick<OverviewSnap | ProjectSnap, "generated" | "hosts"> & Pick<OverviewSnap, "regs" | "person_colors">> & {jobs_done_complete?: boolean, jobs_done_ts?: number | null} & Record<string, any>;
  let EV: ProjectEvents & Record<string, any>;
  interface OccFarMeta {
    plan_state?: string;
    plan_t?: number;
    near_end?: number;
    far_agg?: boolean;
    far_slots?: string[];
    far_join?: number;
  }
  interface OccFarBucket {
    st: "far";
    t0: number;
    t1: number;
    count?: number;
    scope?: string;
    pool_plan?: boolean;
    p?: string | null;
    person?: string;
    other?: boolean;
  }
  interface OccFarProjection extends OccFarBucket {
    farSource: OccFarBucket;
    farSlot?: string;
    farPrimary: boolean;
    farShared: boolean;
    farCovered: boolean;
    farJoin?: number;
  }
  interface TimelineStoreHistoryLayer {
    byHost: Record<string, any[]>;
    byKey: Map<string, any>;
    days: number;
    gen: any;
    dataGen: any;
    lastAt: number;
  }
  interface TimelineStoreRunningLayer {
    byHost: Record<string, any[]>;
    gen: any;
    lastAt: number;
  }
  interface TimelineStoreForecastLayer {
    chunks: any[];
    untilH: number;
    until: number;
    more: boolean;
    end: any;
    gen: any;
    dataGen: any;
    planVersion: any;
    planComplete: boolean;
    lastAt: number;
    lastView: {occ: any; farKey: string; gen: any; planVersion: any; untilH: number; until: number; more: boolean; meta?: Record<string, any> | null; metaOwner?: string} | null;
    person_colors: Readonly<Record<string, string>> | null;
  }
  interface TlIvIndex {
    shortItems: any[];
    t0s: number[];
    t1s: number[];
    maxSpan: number;
    longItems: any[];
    longT0s: number[];
    longT1s: number[];
  }
  interface TlVpCache {
    key: string;
    rows: Map<string, any>;
  }
  interface TlCache {
    data: any;
    dataRev: number;
    vpRev: number;
    dataHits: number;
    vpHits: number;
    sigChecks: number;
    vp: TlVpCache;
  }
  interface TimelineStore {
    revision: number;
    visibilityVersion: number;
    history: TimelineStoreHistoryLayer;
    running: TimelineStoreRunningLayer;
    forecast: TimelineStoreForecastLayer;
    fullOcc: Record<string, any[]> | null;
    fullMeta: Record<string, any> | null;
    fullColors: Readonly<Record<string, string>> | null;
    planMeta: Record<string, any> | null;
    metaOwner: string;
    coverage: {baseDays: number; fullDays: number; basePlanH: number; untilH: number; until: number; more: boolean; end: any; planComplete: boolean};
    inFlight: {fullDays: number; fullReq: number; fullReqGen: any; fullProm: any; planH: number; planReq: number; planReqGen: any; planProm: any};
    error: {full: any; fullGen: any; fullDays: number; plan: any; planGen: any};
    person_colors: Readonly<Record<string, string>> | null;
    rowCache: Map<string, any>;
    hostIndexCache: Map<string, any>;
    tlCache: TlCache;
    entryRev: number;
    _view: {key: string; baseOcc: any; baseSnap: any[]; occ: Record<string, any[]>; hostRefs: Record<string, any[]>} | null;
  }
  let TIMELINE_STORE: TimelineStore;
  let TL_FAR: "agg" | "detail";
  interface TlClampRangeOpts {
    minSpan?: number;
    maxSpan?: number;
    maxPast?: number;
    maxFuture?: number;
  }
  interface TlClampedRange {
    t0: number;
    t1: number;
    a: number;
    b: number;
    span: number;
  }
  interface TlPanZoomCtx {
    id?: string;
    geom: {L: number; PW: number; W: number};
    range: {t0: number; t1: number; now?: number};
    scale?: number;
  }
  interface TlPanZoomAdapter {
    boxSelector?: string;
    ignoreDown?: string;
    ignoreDbl?: string;
    touchVerticalYield?: boolean;
    resetSwOnDown?: boolean;
    getCtx: (box: any, target?: any) => TlPanZoomCtx | null;
    timeAt?: (box: any, ctx: TlPanZoomCtx, clientX: number) => number;
    onMoveStart?: (ctx: TlPanZoomCtx, box: any) => void;
    onView: (ctx: TlPanZoomCtx, next: {t0: number; t1: number}, mode: "drag" | "wheel-zoom" | "wheel-pan" | "dblclick") => void;
    onEnd?: (ctx: TlPanZoomCtx, moved: boolean) => void;
    onDragChange?: (dr: any) => void;
    onSwChange?: (sw: boolean) => void;
  }
  type TimelineTaskState = "done" | "running" | "queued" | "pool_plan" | "failed" | "stopped" | "unknown";
  interface TimelineTask {
    key: string;
    id: string;
    project: string | null;
    lane: string;
    host: string;
    name: string;
    state: TimelineTaskState;
    start: number | null;
    actualEnd: number | null;
    estimatedEnd: number | null;
    plannedStart: number | null;
    plannedEnd: number | null;
    gpus: number[];
    dependencies: Array<[string, string]>;
    after: Array<[string | null, string | null]>;
    estKind: "" | "overrun" | "rough";
    staleAt?: number | null;
    source: "project_job" | "occ";
    generatedAt: number | null;
    k?: number;
    item?: any;
  }
  interface TimelineBarLayout {
    key: string;
    track: number;
    x: number;
    y: number;
    width: number;
    height: number;
    showLabel: boolean;
    members: TimelineTask[];
    item: TimelineTask | null;
    cluster: boolean;
    vis: boolean;
    rawX0: number;
    rawX1: number;
  }
  interface TimelineRowLayout {
    rowKey: string;
    height: number;
    tracks: number;
    trackH: number;
    barH: number;
    bars: TimelineBarLayout[];
    byKey: Map<string, TimelineBarLayout>;
  }
  interface OccCollectSeenOpts {
    now?: number;
    vwin?: ((t0: number, t1: number) => boolean) | null;
    isSelf?: ((raw: any) => boolean) | null;
  }

  // 工作台脚本提供的自动刷新互斥状态与跨脚本共用助手，其他页面由 typeof 守卫。
  const SWB: Map<string, {timer?: number; post?: boolean}>;
  let POP: any;
  let FFOCUS: string | null;
  const popX: string;
  function popXBtn(): string;
  function popIs(k: string, id: string): boolean;
  function popToggle(k: string, id: string, extra?: object): void;
  function popClose(): void;
  function popConfirm(btn: string, open: boolean, body: string, go: string | null, keep?: boolean): string;
  function popMenu(menuKey: string, id: string, triggerOpts: Record<string, any>, items: Array<Record<string, any> | null | undefined>, opts?: {subPops?: Array<Record<string, any> | null | undefined>}): string;
  function ephStopPop(h: any, where?: string, label?: string): string;
  function ephEndedLost(e: any): boolean;
  function ephEndedMeta(e: any, now?: number): {st: any; lostRun: boolean; releasing: boolean; released: boolean; badgeCls: string; badgeLabel: string; tip: string; note: string; endVerb: string};
  function closeDrw(): void;
  function accLoad(k: string): Promise<void>;
  function accClearSensitive(): void;
  function accGoogleEmail(): string;
  function accSaveGoogleEmail(rawEmail: string | null, opts?: {msgKey?: string; errKey?: string; allowEmptyClearHint?: boolean; onSuccess?: (j: any) => void}): Promise<boolean>;
  function accLine(k: string): string;
  let DKEY: string | null;
  let MORE: boolean;
  let PROJ_POP: boolean;
  const frameWin: (id?: string | null) => Window | null;
  const ACC: Record<string, any>;
  const ST: {get: (k: string, def?: any) => any; set: (k: string, v: any) => void};
  const DH: Record<string, (...args: any[]) => string>;
  const PHKG: Record<string, any>;
  function render(mode?: any): void;
  function route(h?: string, bg?: any): any;
  function pickEntityItem<T>(items: T[], reqId: string | null | undefined, getId: (item: T) => string): T | null;
  function entitySwitcher(cfg: {ariaLabel: string; headHtml?: string; items: Array<{id: string; label: string; href: string; dot: "ok" | "warn" | "bad" | "off" | "acc"; meta?: string; tip?: string}>; activeId: string}): string;
  function poolClipSegs(raw: Array<{w: number; bg: string; cls?: string; tip?: string; label?: string}>): Array<{w: number; bg: string; cls?: string; tip?: string; label?: string}>;
  function poolMemberRankingsHtml(cfg: {title: string; titleTip?: string; subtitle?: string; rightHtml?: string; rightTip?: string; emptyHtml?: string; rows?: Array<{name: string; user?: string; bg: string; isSelf?: boolean; isAnon?: boolean; anonSeq?: number; other?: boolean; rowTip?: string; rankHtml?: string; badgesHtml?: string; barSegs?: Array<{w: number; bg: string; cls?: string; tip?: string; label?: string}>; barTip?: string; duePct?: number; barEmptyHtml?: string | null; statMainHtml: string; statSubHtml?: string; badgeHtml?: string}>; highlightSelf?: boolean; idle?: {foldKey: string; foldOpen: boolean; summary: string; chips: Array<{name: string; bg: string; tipText: string; extraHtml?: string}>} | null; anonIdleText?: string}): string;
  function syncEntitySwitcherScroll(): void;
  function scrollDrawerTo(pane: any, target: any, pad?: number, opts?: {block?: "start" | "nearest"}): boolean;
  function poll(signal?: any, grabOnly?: boolean): any;
  let overviewReads: number;
  let overviewSeq: number;
  let overviewApplied: number;
  let PENDING: boolean;
  function grabReadDeadline(): {signal: AbortSignal, clear: () => void};
  function grabFollowClock(): (due?: boolean, busy?: boolean) => boolean;
  function jobsOf(h: any): any[];
  function isOtherJob(j: any): boolean;
  function g1(x: any): string;
  function mb2g(x: any): string;
  function color(p: any): string;
  function hostDot(h: any): string;
  function buildPersonColorFallback(names: Iterable<string>, existing?: Record<string, string> | null, reserved?: Iterable<string>): Record<string, string>;
  function knownPersonColor(name: unknown): string | null;
  function personColor(name: string, idx?: number): string;
  function otherPersonColor(x: any, fallback?: string): string;
  function otherProgSteps(j: any): [number, number] | null;
  function poolMemColor(name: string, idx?: number): string;
  function poolWeightBar(rows: Array<Record<string, any>>, gpus: number, opts?: {compact?: boolean; meName?: string; actionHtml?: string; id?: string; formulaTip?: string}): string;
  function resWaterBox(opts?: {title?: string; rightHtml?: string; rows?: Array<{label: string; barHtml?: string; valHtml?: string; valCls?: string; msgHtml?: string; tipText?: string}>; footerHtml?: string; emptyText?: string}): string;
  function poolFoldSec(cfg: {cls?: string; attrs?: string; open?: boolean; title: string; metaHtml?: string; badgeHtml?: string; rightHtml?: string; hintText?: string; bodyCls?: string; bodyHtml?: string}): string;
  function poolHistTickFmt(t: number, range: string): string;
  function poolHistCovText(covered: number, total: number, range: string, opts?: {steps?: Record<string, string>; showPct?: boolean; emptyText?: string; noDataText?: string} | null): string;
  function poolHistNiceMax(v: number, floor?: number): number;
  function poolHistRangeTip(t: number, bucketS: number, range: string, endCap?: number | null): string;
  function poolHistChartHtml(yLabels: string[], xLabels: string[], svgHtml: string, overlayHtml?: string): string;
  function poolHistLinePaths(rawVals: any[], n: number, X: (i: number) => number, Y: (v: number) => number, xPct: (i: number) => number, yPct: (v: number) => number, PH: number, stroke: string): {linePaths: string[]; areaPaths: string[]; soloDots: string[]};
  function poolHistStackedChart(cfg: Record<string, any>): {svg: string; foot: string};
  function helpTip(key: string): string;
  function dHead(iconHtml: string, title: string, sub?: string, right?: string, mark?: string, status?: string): string;
  function dSec(title: string, body: string, headRight?: string): string;
  function kvHtml(kv: ReadonlyArray<ReadonlyArray<string>>): string;
  function guideBoardUrls(base?: string | null, opts?: Record<string, any>): {lanUrl: string; pubUrl: string; pubExact: boolean; primary: string; hasCa: boolean; dual: boolean};
  function aiOnboardPrompt(base: string, entry?: string, opts?: Record<string, any>): string;
  function activeCliTokens(me?: any): any[];
  function hasActiveCliToken(me?: any): boolean;
  function computeHostHwSummary(h: any): string;
  function aiPromptBox(opts?: Record<string, any>): string;
  function waitingTable(w: any[], showHost: boolean, opts?: any): string;
  function poolQueueView(p: any): {items: any[]; total: number; hasMore: boolean; loading: boolean; err: string | null; needSync: boolean};
  function syncPoolQueueMore(pid: string): void;
  function loadPoolQueueMore(pid: string, opts?: {foldKey?: string; sync?: boolean}): Promise<boolean>;
  const POOL_Q_MORE: Record<string, any>;
  const POOL_FOLDS: Set<string>;
  const PSER_PREWARM_DELAY_MS: number;
  function wStep(w: number, d: number): number | undefined;
  function wtxt(w: number): string;
  function recNote(f: Record<string, any>, n: number): string;
  function recSlice(f: Record<string, any>, n: number, empty?: string, o?: Record<string, any>): string;
  function colabWeightCommit(user: string, raw: string): void;
  function colabWeightCancel(): void;
  function loadColabQueueMore(pid: string, opts?: {foldKey?: string; sync?: boolean}): Promise<boolean>;
  type ColabPackPolicy = "pool" | "same_user" | "off";
  interface ColabAccelSpec {
    type: "CPU" | "GPU" | "TPU";
    model?: string;
    vram_gb: number;
    vram_max_gb?: number;
    vram_label?: string;
    tflops?: number;
    tflops_label?: string;
    ram_gb: number | null;
    high_ram_gb: number | null;
    cu_label: string;
    cu_level: 0 | 1 | 2 | 3 | 4;
    cu_rate_ref?: number;
    supports_high_mem: boolean;
    fixed_high_mem: boolean;
  }
  interface ColabGrabHostView {
    readonly accel_specs?: Readonly<Record<string, Readonly<ColabAccelSpec>>>;
    targets: {accel: string; high_mem: boolean}[];
  }
  interface ColabDeadline {
    min_balance_cu?: number | null;
    member_cu_limit?: number | null;
    card_deadline?: number | null;
    draining?: boolean;
    lifetime_warning?: string;
    est_switch_ts?: number;
    budget_block_reason?: string;
    est_cu?: number;
    available_cu?: number | null;
    budget_ddl?: boolean;
  }
  interface ColabSlot extends Pick<ColabDeadline, "lifetime_warning" | "budget_block_reason"> {
    actions?: ColabActions<"stop">;
    owner?: string;
    state: string;
    project?: string | null;
    jobs_name?: string | null;
    job_name?: string | null;
    job_id?: number;
    attempt_id?: string;
    vram_gb: number;
    used_vram_gb?: number | null;
    ram_gb: number;
    cpus: number;
    excl?: "gpu" | "host" | null;
    progress?: [number, number] | null;
    started_at?: number | null;
  }
  function colabPoolDriveSec(pool: any, opts?: any): string;
  function colabEditWeightInput(el: HTMLInputElement, rerender?: boolean): void;
  function colabRankReasonMeta(reason: string | null | undefined): {label: string; tone: string; desc: string} | null;
  function colabWaitStateMeta(x: any): {code?: string; label: string; tone: string; why: string};
  function colabWaitingRankHtml(x: any): string;
  function colabWaitingGpuBadge(x: any): string;
  function colabWaitingEtaCell(x: any, now: number): string;
  function colabRankTip(x: any, now: number): string;
  function colabEffectiveCap(p: any): number;
  function colabConcurrencySummary(p: any, now?: number): {
    maxC: number;
    effCap: number;
    detected: number | null;
    hasDetected: boolean;
    detectedAt: number | null;
    nextProbeAt: number | null;
    probeHint: string;
    tone: string;
    badge: string;
    text: string;
    tip: string;
  };
  function colabGrabReasonMeta(reason: string | null | undefined): {label: string; cls: string; note: string} | null;
  function colabSupplyMeta(pool: any, now?: number): {
    kind: string;
    level: "ok" | "warn" | "bad" | "mute";
    label: string;
    bannerBadge: string;
    title: string;
    message: string;
    extra: string;
    sessionHint: string;
    upgradeHint: string;
    attention: boolean;
    blocked: boolean;
    showBanner: boolean;
    providerOnline: boolean;
    providerFrozen: boolean;
    leaseFrozen: boolean;
    providerStatus: string;
    until: number | null;
    hardUntil: number | null;
  };
  function colabSupplyBanner(pool: any, now?: number, opts?: {surface?: "card" | "drawer"}): string;
  function colabStatsHealthMeta(pool: any, opts?: {hasStaleRisk?: boolean}): {
    kind: string;
    issue: "usage" | "drive";
    level: "warn";
    title: string;
    badge: string;
    message: string;
    extra: string;
    streak: number;
    lastSuccessAt: number | null;
  } | null;
  function colabStatsHealthBanner(pool: any, opts?: {hasStaleRisk?: boolean}): string;
  function colabGuardReasonText(reason: string | null | undefined): string;
  function colabDriveErrorText(code: string | null | undefined): string;
  function colabDriveSetupMeta(pool: any): {
    known: boolean;
    ready: boolean;
    protocol: number | null;
    syncProtocol: number | null;
    autoSyncReady: boolean;
    scope: string;
    code: string;
    level: "ok" | "warn" | "bad" | "mute";
    badge: string;
    label: string;
    canBidirectional: boolean;
    upgradeRequired: boolean;
    checkedAt: number;
  };
  function colabProviderUpgradeState(pool: any, driveMeta?: ReturnType<typeof colabDriveSetupMeta>): {
    needed: boolean;
    driveUpgrade: boolean;
    guardUpgrade: boolean;
    online: boolean;
  };
  function colabProviderUpgradeBanner(pool: any, ds?: ReturnType<typeof colabDriveSetupMeta>): string;
  function colabDriveBlockMeta(reason: string | null | undefined): {
    code: string;
    label: string;
    text: string;
    tone: "warn" | "bad" | "mute";
  } | null;
  function colabDriveStageMeta(stage: string | null | undefined): {
    code: string;
    label: string;
    tone: "ok" | "warn" | "bad" | "mute" | "acc";
    tip: string;
    waiting: boolean;
  } | null;
  function colabDriveResultMeta(dr: any): {
    state: string;
    level: "ok" | "warn" | "bad" | "mute" | "acc";
    badge: string;
    text: string;
    waiting: boolean;
    errorCode: string | null;
    errorText: string;
    confirmedAt: number | null;
    relativeDir: string | null;
    folderId: string | null;
    webViewLink: string | null;
    fetchCommand: string | null;
    generation: string | null;
    runId: string | null;
    hasActions: boolean;
  } | null;
  function colabDriveResultHtml(j: any, opts?: {compact?: boolean; showCmdText?: boolean}): string;
  function colabDriveShareMeta(ds: any): {
    state: string;
    level: "ok" | "warn" | "bad" | "mute" | "acc";
    badge: string;
    text: string;
    reason: string;
    canRetry: boolean;
    webViewLink: string | null;
    folderId: string | null;
    needsEmail: boolean;
    externalAccess: boolean;
    errorCode: string | null;
  };
  function colabInvitationCount(): number;
  function colabInvitationsList(): any[];
  function colabProviderEverConnected(p: any): boolean;
  const COLAB_LIVE: {user: string | null; scope: string; invitations: any[] | null; myDriveByPool: Record<string, any>; loading: boolean; loaded: boolean; err: string | null; at: number; reqId: number; busyKey: string | null; snapCount: number | null};
  const COLAB_POOL_DEFAULTS: {pack_policy: string; max_concurrent: number; default_timeout_min: number; idle_release_s: number};
  function colabFriendlyErr(raw: unknown, fallback?: string): string;
  function colabPoolsList(): any[];
  function colabIsShared(p: any): boolean;
  function colabPoolLiveEntries(p: any, hostsById?: Record<string, any> | Map<string, any> | null): Array<{host: any; wc: any; id: string}>;
  function colabManualSessions(src: any): any[];
  function colabPageModel(): {hostsById: Map<string, any>; realPools: any[]; shellPool: any | null; mine: any[]; sharedByOthers: any[]};
  function colabHasFallback(pool: any): boolean;
  function colabPoolIsUsable(p: any): boolean;
  function colabIsUnactivatedShell(p: any, liveEntries?: any[]): boolean;
  function colabClearSensitive(): void;
  function colabClearPoolCache(pid: string): void;
  function colabSnapInvitationCount(): number | null;
  function colabSyncInvitationsFromSnap(prevSnapCount?: number | null): void;
  function colabEnsureLive(force?: boolean): Promise<void>;
  function colabInvAcceptSubmit(pid: string, iid: string): Promise<void>;
  function colabGuideEmailInput(el: HTMLInputElement): void;
  function colabGuideEmailSave(scopeKey: string, inputEl?: HTMLInputElement | null): Promise<boolean>;
  function colabPoolAct(act: string, d?: Record<string, any>): Promise<any>;
  function colabInviteLockedBadges(st: any): Record<string, string>;
  function colabGrabInput(el: HTMLInputElement): void;
  function colabGrabClockStop(): void;
  function colabDriveOauthDrawer(): string;
  function colabDriveOauthLeave(): void;
  function colabDriveOauthDrop(e: DragEvent): void;
  function colabDriveOauthReset(): void;
  function colabDriveOauthInfo(): any;
  function colabDriveOauthTopBtn(): string;
  function colabDriveOauthInput(el: HTMLInputElement | HTMLTextAreaElement): void;
  function colabDriveOauthPickFile(file: File): void;
  function colabDriveOauthAdminBar(): string;
  function colabDriveOauthAppName(): string;
  function colabDriveAuthDone(): boolean;
  function colabDriveAuthMark(authorized: boolean): Promise<boolean>;
  function colabDriveAuthGuideBox(appName?: string, opts?: {compact?: boolean}): string;
  function syncMyDriveAuth(ts: number | null): void;
  function axisFmtSec(s: number): string;
  function grabIntervalSnapSec(raw: number): number;
  function grabIntervalStepSec(val: number, dir: number, big: boolean): number;
  function grabIntervalNormSec(settings: any, fallbackS?: number): number;
  function grabIntervalParseSec(raw: any): number;
  function axisScaleToPct(val: number, stops: readonly number[]): number;
  function axisPctToScale(pct: number, stops: readonly number[], snap?: number | ((v: number) => number)): number;
  function axisStepVal(val: number, dir: number, stops: readonly number[], step?: number | ((v: number, d: number, big: boolean, key?: string) => number), big?: boolean, key?: string): number;
  function renderAxisSlider(opts: Record<string, any>): string;
  function renderGrabIntervalAxis(opts: Record<string, any>): string;
  function syncAxisSingle(root: Element | null | undefined, val: number, stops?: readonly number[], formatVal?: (v: number) => string): void;
  function bindAxisSlider(kind: string, handler: Record<string, any>): void;
  function colabAllowed(item: any, name: string): boolean;
  function canReadPoolJobLog(item: any): boolean;
  function colabLotsHtml(C: any, now: number): string;
  function extCandsNeed(): void;
  function extCandsList(): any[];
  function renderUserPicker(opts: any): string;
  function userPickerFiltered(list: any[], opts: any): any[];
  function ephemeralPhaseBadge(h: any): string;
  function reportsSummary(): {pending: number; total: number};
  function logPending(f: any): boolean;
  function tokAdminOptSync(scope: string): void;
  function helpSyncDeepThemes(): void;
  function helpRefreshMountedIntros(lang?: Language): void;
  function icon(name: string): string;
  function langNormPref(raw: unknown): MeLangReq["lang"];
  function langSystemMatch(): {lang: Language; raw: string} | null;
  function langSystemResolve(): Language | null;
  function langPref(): MeLangReq["lang"];
  function langResolved(pref?: unknown): Language;
  function langBind(fn: (pref: MeLangReq["lang"], resolved: Language, opts?: {reload?: boolean}) => void): void;
  function langSyncDom(): Language;
  function setLangPref(pref: unknown): Language;
  function t(key: string, params?: Record<string, unknown>, opts?: {lang?: string}): string;
  function langToggleHtml(opts?: {variant?: "side" | "more" | "login"}): string;
  function langPopClose(refocus?: boolean): void;
  function langPopPlace(): void;
  function langSyncBtns(): void;
  function announceLevelMeta(level: unknown): {key: AnnouncementLevel; label: string; cls: string; badgeCls: string; svg: string};
  function safeAnnounceLink(raw: unknown): {href: string; external: boolean} | null;
  function resolveAnnounceHref(lk: {href: string; external: boolean}, inProjectPage?: boolean): string;
  function announceScopeLabel(scope: unknown, snap?: Record<string, any> | null): string;
  function announceIsDismissible(item: unknown): boolean;
  function announceDismissKey(acct?: string): string;
  function announceDismissedSet(acct?: string): Set<string>;
  function dismissAnnouncement(id: string, acct?: string): void;
  function visibleAnnouncements(rawList: unknown, acct?: string): AnnouncementItem[];
  function announceBannerHtml(rawList: unknown, opts?: {snap?: Record<string, any> | null; manageHref?: string; inProjectPage?: boolean; acct?: string}): string;
  function announceBind(repaint: () => void): void;
  interface DriveStorageSubdir {
    name: string;
    bytes: number;
    files?: number;
  }
  interface DriveStorageDir {
    name: string;
    bytes: number;
    files?: number;
    subdirs?: DriveStorageSubdir[];
  }
  interface DriveStorageMember {
    user: string;
    bytes: number;
    in_pool?: boolean;
  }
  interface DriveStorageView {
    total_bytes?: number | null;
    used_bytes?: number | null;
    projects_bytes?: number;
    members_bytes?: number;
    shared_bytes?: number;
    trash_bytes?: number;
    other_bytes?: number | null;
    history?: Array<{t: number; used_gb?: number; total_gb?: number; free_gb?: number; trash_gb?: number}>;
    space_low?: boolean;
    truncated?: boolean;
    projects?: DriveStorageDir[];
    shared_dirs?: DriveStorageDir[];
    members?: DriveStorageMember[];
  }
  function driveDirToggle(key: string): void;
  function driveDirClear(): void;
  function driveStoragePools(): {mine: any[]; sharedByOthers: any[]; all: any[]};
  function hasDriveDisk(): boolean;
  function diskTabsModel(r?: any): {hasPlatform: boolean; hasDrive: boolean; tabs: [string, string, string][]; activeTab: string};
  function diskTabsHtml(r?: any): string;
  function driveStorageForPool(pool: any): DriveStorageView | null;
  function driveTab(targetPoolId?: string): string;
  function colabDriveResRow(pool: any): string;
  function colabDriveDrawer(pid: string): string;
  function colabIsObserver(p: any): boolean;
  function canUseFullScope(): boolean;
  function viewScope(): "default" | "all";
  function isFullView(): boolean;
  function withScope(url: string, scope?: string): string;
  function setViewScope(next: string): void;
  function viewScopeSegHtml(allLabelKey?: string, opts?: Record<string, any>): string;
  function ownProjects(): any[];
  const OTHER_PROJS: {items: any[]; loaded: boolean; busy: boolean; err: string | null; at: number; gen: any; reqId: number};
  function otherProjOf(id: string): any | null;
  function otherProjsNeed(force?: boolean): void;
  function otherProjsLeave(): void;
  function otherProjsInput(el: any): void;
  function otherProjsAct(act: string, d?: Record<string, any>): void;
  function otherProjsDrawer(): string;
  function inkOn(hex: string): string;
  interface Window {
    uiVerSeen?: (version: string) => boolean;
    uiReloadBusy?: () => boolean;
    themeSync?: () => "dark" | "light";
  }
  interface HTMLElement {
    _tlh?: string | null;
  }
}
