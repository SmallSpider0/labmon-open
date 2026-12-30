import type {
  Language,
  RecordRow,
  ReportTriage,
  ReportsSummary,
} from "../../../labmon/types/api.generated";
import type { RecordsApiClient } from "../api/client";

export type TranslateFn = (key: string, params?: Readonly<Record<string, unknown>>) => string;

/** 记录页 URL 查询参数字典（保持与路由解析一致）。 */
export type RecordsFilter = Readonly<Record<string, string>>;

/** 宿主提供的轻元数据项，避免强绑定旧快照全量结构。 */
export interface HostOptionItem {
  readonly id: string;
  readonly label: string;
}

export interface ProjectOptionItem {
  readonly id: string;
  readonly title: string;
}

export interface AccountOptionItem {
  readonly name: string;
  readonly person?: string;
}

export interface PushCatOption {
  readonly id: string;
  readonly label: string;
}

/** 宿主同步给记录页的只读上下文快照（每次 render/poll 更新）。 */
export interface RecordsHostContext {
  readonly live: boolean;
  readonly isAdmin: boolean;
  readonly canFullScope: boolean;
  readonly generated: number;
  readonly currentHash: string;
  readonly reportsSummary: ReportsSummary | null;
  readonly hosts: ReadonlyArray<HostOptionItem>;
  readonly hostIds: ReadonlyArray<string>;
  readonly serverIds: ReadonlyArray<string>;
  readonly hostLabels: Readonly<Record<string, string>>;
  readonly hostHolders: Readonly<Record<string, string>>;
  readonly eventCats: ReadonlyArray<readonly [string, string]>;
  readonly projects: ReadonlyArray<ProjectOptionItem>;
  readonly visibleProjectIds: ReadonlyArray<string>;
  readonly projectColors: Readonly<Record<string, string>>;
  readonly accounts: ReadonlyArray<AccountOptionItem>;
  readonly people: ReadonlyArray<string>;
  readonly opNames: Readonly<Record<string, string>>;
}

export interface RecordsPageProps {
  readonly lang: Language;
  readonly filter: RecordsFilter;
  readonly context: RecordsHostContext;
  readonly reloadToken?: number;
}

export interface EventKindMeta {
  readonly label: string;
  readonly tone: string;
  readonly cat: string;
}

export interface MaintenanceMeta {
  readonly title: string;
  readonly label: string;
  readonly tone: string;
}

export interface ReportMeta {
  readonly label: string;
  readonly tone: string;
}

export interface OpGroup {
  readonly start: RecordRow;
  readonly end: RecordRow | null;
  readonly rows: RecordRow[];
}

export type SharedRecGroup =
  | { readonly op: OpGroup; readonly k?: undefined; readonly rows?: undefined }
  | { readonly k: string; readonly rows: RecordRow[]; readonly op?: undefined };

export interface SplitDetail {
  readonly full: string;
  readonly preview: string;
  readonly collapsible: boolean;
}

export interface OverviewHostBridge {
  readonly t: TranslateFn;
  readonly lang: () => Language;
  readonly nav: (href: string) => void;
  readonly selecting?: () => boolean;
  readonly fitPops?: () => void;
  readonly hideTip?: () => void;
  readonly syncTopHeight?: () => void;
  readonly groupRecords?: (
    rows: ReadonlyArray<RecordRow>,
    catOf?: (kind: string) => string,
  ) => ReadonlyArray<SharedRecGroup>;
  readonly rowKey?: (row: RecordRow) => string;
  readonly hostsOf?: (row: RecordRow) => ReadonlyArray<string>;
  readonly logPending?: (f: RecordsFilter) => boolean;
  readonly logHref?: (f: RecordsFilter) => string;
  readonly recName?: (id: string, row: RecordRow | null) => string;
  readonly recText?: (row: RecordRow) => string;
  readonly recDest?: (row: RecordRow) => string | null;
  readonly splitNotifyDetail?: (bodyDet: string) => SplitDetail;
  readonly apiClient?: RecordsApiClient;
  readonly iconSvg?: (name: string) => string;
  readonly helpTipHtml?: (key: string) => string;
  readonly ts?: (sec: number) => string;
  readonly tsHM?: (sec: number) => string;
  readonly tsMD?: (sec: number) => string;
  readonly eventKind?: (kind: string) => EventKindMeta;
  readonly eventCatLabel?: (cat: string, fallback?: string) => string;
  readonly fleetOpLabel?: (name: string, names?: Readonly<Record<string, string>>) => string;
  readonly pushCats?: (isAdmin: boolean) => ReadonlyArray<PushCatOption>;
  readonly pushCatLabel?: (id: string) => string;
  readonly notifyChanLabel?: (channel: string) => string;
  readonly notifyResEntries?: () => ReadonlyArray<readonly [string, string]>;
  readonly notifyResLabel?: (id: string) => string;
  readonly notifyCategoryOf?: (row: Readonly<Record<string, unknown>>) => string;
  readonly notifyResultMeta?: (row: Readonly<Record<string, unknown>>) => readonly [string, string];
  readonly notifySummaryText?: (row: Readonly<Record<string, unknown>>) => string;
  readonly notifyReasonText?: (row: Readonly<Record<string, unknown>>) => string;
  readonly reportKindMeta?: (kind: string) => ReportMeta | null;
  readonly reportTriageMeta?: (status: string) => ReportMeta | null;
  readonly reportTriageLabel?: (status: string) => string;
  readonly reportTriagePendingLabel?: () => string;
  readonly reportTriageEntries?: () => ReadonlyArray<readonly [string, string, string]>;
  readonly maintenanceMeta?: (row: Readonly<Record<string, unknown>>) => MaintenanceMeta;
  readonly maintenanceText?: (row: Readonly<Record<string, unknown>>) => string;
  readonly maintenanceDetail?: (row: Readonly<Record<string, unknown>>) => string;
  readonly patchReportsSummary?: (summary: ReportsSummary) => void;
  readonly patchReportTriage?: (rid: string, triage: ReportTriage, summary: ReportsSummary) => void;
  readonly onUnauthorized?: () => void;
}

export interface PeopleSlotItem {
  readonly id: string;
  readonly href: string;
  readonly dot: string;
  readonly caption: string;
  readonly tip: string;
  readonly borrowed: boolean;
}

export interface PeopleUsageInfo {
  readonly tip: string;
  readonly caption: string;
  readonly barHtml: string;
}

export interface PeopleDiskInfo {
  readonly tip: string;
  readonly total: string;
  readonly over: boolean;
  readonly heatHtml: string;
}

export interface PeopleCardItem {
  readonly name: string;
  readonly href: string;
  readonly selected: boolean;
  readonly isMe: boolean;
  readonly avatarHtml: string;
  readonly nameTip: string;
  readonly accountHtml: string;
  readonly slots: ReadonlyArray<PeopleSlotItem>;
  readonly usage: PeopleUsageInfo | null;
  readonly disk: PeopleDiskInfo | null;
}

export interface PeopleGoneItem {
  readonly name: string;
  readonly href: string;
  readonly tip: string;
}

export interface PeopleHostContext {
  readonly live: boolean;
  readonly isAdmin: boolean;
  readonly canOps: boolean;
  readonly hasFleet: boolean;
  readonly fleetError: boolean;
  readonly alertsHtml: string;
  readonly opStripHtml: string;
  readonly panelHtml: string;
  readonly ferr: string;
  readonly defaultImage: string;
  readonly defaultRunCmd: string;
  readonly defaultPopHtml: string;
  readonly feedbackHtml: string;
  readonly missingNames: ReadonlyArray<string>;
  readonly listSep: string;
  readonly usageHelpHtml: string;
  readonly cards: ReadonlyArray<PeopleCardItem>;
  readonly gone: ReadonlyArray<PeopleGoneItem>;
}

export interface PeoplePageProps {
  readonly lang: Language;
  readonly context: PeopleHostContext;
}

export interface DiskTabItem {
  readonly key: "all" | "drive";
  readonly label: string;
  readonly href: string;
  readonly active: boolean;
  readonly badgeText: string;
  readonly badgeBad: boolean;
}

export interface DiskDomainOption {
  readonly id: string;
  readonly label: string;
}

export interface DiskWideRowItem {
  readonly key: string;
  readonly name: string;
  readonly label: string;
  readonly href: string;
  readonly dot: string;
  readonly isPublic: boolean;
  readonly isPerson: boolean;
  readonly pending: number;
  readonly pendingText: string;
  readonly pendingTip: string;
  readonly scannedText: string;
  readonly heatLv: string;
  readonly heatTagHtml: string;
  readonly highlightKey: string;
  readonly pubTip: string;
  readonly pubDirsAll: string;
  readonly pubDirsSub: string;
  readonly over: boolean;
  readonly overTip: string;
  readonly usedBytes: number;
  readonly usedText: string;
  readonly usedBarHtml: string;
  readonly d24Text: string;
  readonly d24HeatHtml: string;
  readonly d7Text: string;
  readonly d7HeatHtml: string;
  readonly sparkHtml: string;
  readonly coldText: string;
  readonly filesText: string;
  readonly modifiedText: string;
  readonly notScanned: boolean;
}

export type DiskSortCol = "b" | "d24" | "d7" | "cold";

export interface DiskWideTableContext {
  readonly sortCol: DiskSortCol;
  readonly sortDir: 1 | -1;
  readonly highlightedKey: string;
  readonly rows: ReadonlyArray<DiskWideRowItem>;
}

export interface DiskHostContext {
  readonly live: boolean;
  readonly activeTab: "all" | "drive";
  readonly tabs: ReadonlyArray<DiskTabItem>;
  readonly hasDisk: boolean;
  readonly isAdmin: boolean;
  readonly domains: ReadonlyArray<DiskDomainOption>;
  readonly activeDomainId: string;
  readonly activeDomainLabel: string;
  readonly overviewHtml: string;
  readonly publicHtml: string;
  readonly workspaceMode: "table" | "legacy";
  readonly workspaceBodyHtml: string;
  readonly workspaceZoomHtml: string;
  readonly workspaceErrHtml: string;
  readonly workspaceTitle: string;
  readonly workspaceHelpHtml: string;
  readonly workspaceCtrlHtml: string;
  readonly workspaceDepth: number;
  readonly workspaceColorMode: string;
  readonly wideTable: DiskWideTableContext | null;
  readonly driveHtml: string;
  readonly focusDrivePool?: string;
  readonly focusToken?: number;
}

export interface DiskPageProps {
  readonly lang: Language;
  readonly context: DiskHostContext;
}

export interface DiskHostBridge {
  readonly t: TranslateFn;
  readonly lang: () => Language;
  readonly nav: (href: string) => void;
  readonly selectDomain: (id: string) => void;
  readonly setSort: (col: DiskSortCol) => void;
  readonly syncTopHeight?: () => void;
  readonly fitPops?: () => void;
  readonly hideTip?: () => void;
  readonly iconSvg?: (name: string) => string;
  readonly morphHtml?: (el: HTMLElement, html: string) => void;
  readonly onFlush?: () => void;
}

export interface PeopleHostBridge {
  readonly t: TranslateFn;
  readonly lang: () => Language;
  readonly nav: (href: string) => void;
  readonly iconSvg?: (name: string) => string;
  readonly syncTopHeight?: () => void;
  readonly morphHtml?: (el: HTMLElement, html: string) => void;
  readonly onFlush?: () => void;
}

export type OverviewModId = "kpi" | "projects" | "tasks" | "hosts" | "svc" | "rec";

export interface OverviewAlertItem {
  readonly html: string;
  readonly hasAct: boolean;
  readonly tier: "top" | "dsk" | "more";
}

export interface OverviewSvcHiddenAlert {
  readonly title: string;
  readonly parts: string;
}

export interface OverviewAlertsContext {
  readonly na: number;
  readonly expanded: boolean;
  readonly items: ReadonlyArray<OverviewAlertItem>;
  readonly toggleMode: "" | "mob" | "dsk" | "all";
  readonly toggleMoreN: number;
  readonly toggleMobN: number;
  readonly ackErr: string;
  readonly platformFaultHtml: string;
  readonly reportPending: number;
  readonly reportHref: string;
  readonly svcHidden: OverviewSvcHiddenAlert | null;
}

export interface OverviewKpiCardItem {
  readonly id: string;
  readonly title: string;
  readonly valHtml: string;
  readonly valStyle: string;
  readonly subHtml: string;
  readonly tip: string;
  readonly href: string;
  readonly active: boolean;
}

export interface OverviewKpisContext {
  readonly colsCls: "k3" | "k4";
  readonly cards: ReadonlyArray<OverviewKpiCardItem>;
}

export interface OverviewSvcTileItem {
  readonly key: string;
  readonly kHtml: string;
  readonly vHtml: string;
  readonly sHtml: string;
  readonly hit: boolean;
  readonly cls: string;
  readonly tip: string;
}

export interface OverviewSvcCardContext {
  readonly state: "empty" | "ready";
  readonly title: string;
  readonly roleLabel: string;
  readonly sumBitsHtml: string;
  readonly howTip: string;
  readonly badgeText: string;
  readonly badgeCls: string;
  readonly expand: boolean;
  readonly inMaint: boolean;
  readonly maintText: string;
  readonly tiles: ReadonlyArray<OverviewSvcTileItem>;
  readonly warns: ReadonlyArray<string>;
  readonly errs: ReadonlyArray<string>;
}

export interface OverviewTlPoolGroup {
  readonly key: string;
  readonly label: string;
}

export interface OverviewTlCtlContext {
  readonly sig: string;
  readonly showHost: boolean;
  readonly showPoolFilter: boolean;
  readonly poolGroups: ReadonlyArray<OverviewTlPoolGroup>;
  readonly pool: string;
  readonly hasFarPlan: boolean;
  readonly tlFar: "agg" | "detail";
  readonly canHideIdle: boolean;
  readonly hideIdle: boolean;
  readonly idleCount: number;
  readonly hiddenIdle: number;
  readonly occHintHtml: string;
}

export interface OverviewTasksContext {
  readonly visible: boolean;
  readonly title: string;
  readonly helpHtml: string;
  readonly headHtml: string;
  readonly hasTl: boolean;
  readonly tlOpen: boolean;
  readonly listOpen: boolean;
  readonly tlKeyOpen: boolean;
  readonly dispMenuHtml: string;
  readonly listHtml: string;
  readonly showNoTlEmpty: boolean;
  readonly tlCtl: OverviewTlCtlContext | null;
}

export interface OverviewPoolStripItem {
  readonly kind: "pool" | "colab";
  readonly key: string;
  readonly href: string;
  readonly tip: string;
  readonly label: string;
  readonly iconName: string;
  readonly badgesHtml: string;
  readonly valHtml: string;
  readonly maxFreeHtml: string;
  readonly barHtml: string;
  readonly metaHtml: string;
}

export interface OverviewPoolStripContext {
  readonly label: string;
  readonly helpHtml: string;
  readonly items: ReadonlyArray<OverviewPoolStripItem>;
  readonly moreKind: "both" | "colab" | "pool";
}

export interface OverviewProjectRowItem {
  readonly id: string;
  readonly href: string;
  readonly title: string;
  readonly color: string;
  readonly pinned: boolean;
  readonly dense: boolean;
  readonly pinBtnHtml: string;
  readonly ctlHtml: string;
  readonly badgesHtml: string;
  readonly actHtml: string;
  readonly etaHtml: string;
  readonly mkHtml: string;
  readonly wtHtml: string;
  readonly totHtml: string;
  readonly shareHtml: string;
}

export interface OverviewProjectsContext {
  readonly title: string;
  readonly helpHtml: string;
  readonly showNewBtn: boolean;
  readonly hdSubHtml: string;
  readonly smsg: string;
  readonly myCompHtml: string;
  readonly rows: ReadonlyArray<OverviewProjectRowItem>;
}

export interface OverviewHostGroupItem {
  readonly key: string;
  readonly label: string;
  readonly metaText: string;
  readonly folded: boolean;
  readonly listHtml: string;
}

export interface OverviewHostsContext {
  readonly title: string;
  readonly helpHtml: string;
  readonly sumText: string;
  readonly scopeSegHtml: string;
  readonly showModeSeg: boolean;
  readonly mode: "compact" | "card";
  readonly poolStrip: OverviewPoolStripContext | null;
  readonly hasHosts: boolean;
  readonly hasPoolGroup: boolean;
  readonly flatListHtml: string;
  readonly groups: ReadonlyArray<OverviewHostGroupItem>;
  readonly moreMode: "" | "expand" | "collapse";
  readonly moreCount: number;
  readonly emptyHtml: string;
  readonly endedOpen: boolean;
  readonly endedTitle: string;
  readonly endedHint: string;
  readonly endedBodyHtml: string;
}

export interface OverviewChecklistRowItem {
  readonly key: string;
  readonly ok: boolean;
  readonly pri: boolean;
  readonly opt: boolean;
  readonly title: string;
  readonly badgeHtml: string;
  readonly descHtml: string;
  readonly actHtml: string;
}

export interface OverviewChecklistContext {
  readonly title: string;
  readonly pushOk: boolean;
  readonly doneN: number;
  readonly pctDone: number;
  readonly scene: string;
  readonly ttlMs: number;
  readonly dismissLabel: string;
  readonly rows: ReadonlyArray<OverviewChecklistRowItem>;
}

export interface OverviewOnboardStepItem {
  readonly n: number;
  readonly ok: boolean;
  readonly locked: boolean;
  readonly title: string;
  readonly descHtml: string;
  readonly actsHtml: string;
}

export interface OverviewOnboardContext {
  readonly title: string;
  readonly doneN: number;
  readonly steps: ReadonlyArray<OverviewOnboardStepItem>;
  readonly neverText: string;
}

export interface OverviewRecTabItem {
  readonly id: string;
  readonly name: string;
  readonly noteHtml: string;
}

export interface OverviewRecContext {
  readonly key: string;
  readonly open: boolean;
  readonly activeId: string;
  readonly tabs: ReadonlyArray<OverviewRecTabItem>;
  readonly bodyHtml: string;
}

export interface OverviewHostContext {
  readonly live: boolean;
  readonly isAdmin: boolean;
  readonly emptyOnboardOnly: boolean;
  readonly onboard: OverviewOnboardContext | null;
  readonly checklist: OverviewChecklistContext | null;
  readonly personalHintHtml: string;
  readonly alerts: OverviewAlertsContext;
  readonly activeOrder: ReadonlyArray<OverviewModId>;
  readonly alertsAfterKpi: boolean;
  readonly allHidden: boolean;
  readonly customHref: string;
  readonly kpis: OverviewKpisContext;
  readonly svc: OverviewSvcCardContext | null;
  readonly projects: OverviewProjectsContext | null;
  readonly hosts: OverviewHostsContext | null;
  readonly rec: OverviewRecContext | null;
  readonly tasks: OverviewTasksContext;
}

export interface OverviewPageProps {
  readonly lang: Language;
  readonly context: OverviewHostContext;
}

export interface OverviewHomeBridge {
  readonly t: TranslateFn;
  readonly lang: () => Language;
  readonly nav: (href: string) => void;
  readonly toggleAlerts: () => void;
  readonly runHomeAction: (act: string) => void;
  readonly selectTlPool: (key: string) => void;
  readonly setTlFarMode: (mode: "agg" | "detail") => void;
  readonly toggleTlIdle: () => void;
  readonly drawTimeline: () => void;
  readonly registerTlCtl?: (cb: ((next: OverviewTlCtlContext) => void) | null) => void;
  readonly syncTopHeight?: () => void;
  readonly fitPops?: () => void;
  readonly hideTip?: () => void;
  readonly iconSvg?: (name: string) => string;
  readonly morphHtml?: (el: HTMLElement, html: string) => void;
  readonly onFlush?: () => void;
}

export interface ProjectEscalationItem {
  readonly key: string;
  readonly holdingCls: string;
  readonly holdingLabel: string;
  readonly isBlocked: boolean;
  readonly reasonLabel: string;
  readonly relTime: string;
  readonly updatedTip: string;
  readonly summary: string;
  readonly ask: string;
  readonly busy: boolean;
}

export interface ProjectEscalationsContext {
  readonly projectId: string;
  readonly items: ReadonlyArray<ProjectEscalationItem>;
  readonly folded: boolean;
  readonly hasBlocked: boolean;
  readonly writable: boolean;
  readonly msg: string;
  readonly err: string;
}

export interface ProjectToplineContext {
  readonly embed: boolean;
  readonly live: boolean;
  readonly projectId: string;
  readonly title: string;
  readonly colorDotHtml: string;
  readonly roBadgeText: string;
  readonly themeBtnHtml: string;
  readonly canCollect: boolean;
  readonly busy: boolean;
  readonly canMaint: boolean;
  readonly maintHref: string;
  readonly canManage: boolean;
  readonly manageHref: string;
  readonly updatedText: string;
  readonly stale: boolean;
  readonly hostsHtml: string;
  readonly badgesHtml: string;
  readonly alertCount: number;
  readonly feedbackHtml: string;
  readonly alertsHtml: string;
  readonly ackErr: string;
  readonly escalations: ProjectEscalationsContext;
  readonly platformFaultHtml: string;
}

export interface ProjectKpiCardItem {
  readonly id: string;
  readonly titleHtml: string;
  readonly valHtml: string;
  readonly valStyle: string;
  readonly midHtml: string;
  readonly subHtml: string;
  readonly tip: string;
  readonly open: boolean;
}

export interface ProjectKpisContext {
  readonly cards: ReadonlyArray<ProjectKpiCardItem>;
}

export interface ProjectTimelineContext {
  readonly helpHtml: string;
}

export interface ProjectGroupRowItem {
  readonly id: string;
  readonly label: string;
  readonly color: string;
  readonly active: boolean;
  readonly barHtml: string;
  readonly countText: string;
  readonly statusHtml: string;
  readonly tip: string;
}

export interface ProjectGroupSquareItem {
  readonly id: string;
  readonly color: string;
  readonly tip: string;
}

export interface ProjectGroupsContext {
  readonly cntWidth: string;
  readonly helpHtml: string;
  readonly activeRows: ReadonlyArray<ProjectGroupRowItem>;
  readonly doneCount: number;
  readonly doneJobs: number;
  readonly doneMany: boolean;
  readonly doneOpen: boolean;
  readonly doneTip: string;
  readonly doneCut: number;
  readonly doneCutTip: string;
  readonly doneSquares: ReadonlyArray<ProjectGroupSquareItem>;
  readonly doneRows: ReadonlyArray<ProjectGroupRowItem>;
  readonly calHtml: string;
  readonly calTip: string;
}

export interface ProjectRunCompactRow {
  readonly id: string;
  readonly name: string;
  readonly lane: string;
  readonly barHtml: string;
  readonly rightHtml: string;
  readonly mgTag: string;
  readonly unbalLabel: string;
  readonly ltBtnHtml: string;
  readonly tip: string;
}

export interface ProjectRunCompactGroup {
  readonly key: string;
  readonly label: string;
  readonly color: string;
  readonly open: boolean;
  readonly metaText: string;
  readonly tip: string;
  readonly rows: ReadonlyArray<ProjectRunCompactRow>;
}

export interface ProjectRunningContext {
  readonly helpHtml: string;
  readonly many: boolean;
  readonly runCount: number;
  readonly compact: boolean;
  readonly compactHintsHtml: string;
  readonly groups: ReadonlyArray<ProjectRunCompactGroup>;
  readonly idleText: string;
  readonly idleBad: boolean;
  readonly idleTip: string;
  readonly fullHtml: string;
}

export interface ProjectResourcesTileModel {
  readonly labelHtml: string;
  readonly valHtml: string;
  readonly chartHtml: string;
  readonly tip: string;
}

export interface ProjectResourcesHostModel {
  readonly key: string;
  readonly pool: string;
  readonly returned: boolean;
  readonly headHtml: string;
  readonly retNote: string;
  readonly chipsHtml: string;
  readonly tiles: ReadonlyArray<ProjectResourcesTileModel>;
}

export interface ProjectResourcesCardModel {
  readonly hrs: number;
  readonly helpHtml: string;
  readonly bannerKind: "" | "err" | "loading";
  readonly bannerErr: string;
  readonly hosts: ReadonlyArray<ProjectResourcesHostModel>;
}

export interface ProjectResourcesContext {
  readonly folded: boolean;
  readonly open: boolean;
  readonly foldEmbed: boolean;
  readonly hostCount: number;
  readonly warnHtml: string;
  readonly card: ProjectResourcesCardModel | null;
}

export interface ProjectJobStatusTab {
  readonly key: string;
  readonly label: string;
  readonly active: boolean;
}

export interface ProjectJobFilterOption {
  readonly value: string;
  readonly label: string;
  readonly dot: string;
  readonly search: string;
}

export interface ProjectJobNetRowModel {
  readonly domId: string;
  readonly idx: number;
  readonly lane: string;
  readonly id: string;
  readonly running: boolean;
  readonly hl: boolean;
  readonly color: string;
  readonly gpuBadge: string;
  readonly ltBtnHtml: string;
  readonly laneSub: string;
  readonly vramHtml: string;
  readonly drHtml: string;
  readonly blkHtml: string;
  readonly artText: string;
  readonly artTip: string;
  readonly statusBadgeHtml: string;
  readonly migBadgeHtml: string;
  readonly prog: string;
  readonly execTxt: string;
  readonly execPool: boolean;
  readonly estHtml: string;
  readonly usedText: string;
  readonly startText: string;
  readonly endText: string;
  readonly outCls: string;
  readonly outTxt: string;
  readonly outTip: string;
}

export interface ProjectJobsNetBodyModel {
  readonly focusNote: string;
  readonly err: string;
  readonly loading: boolean;
  readonly loaded: boolean;
  readonly emptyText: string;
  readonly showZeroPrev: boolean;
  readonly rows: ReadonlyArray<ProjectJobNetRowModel>;
  readonly rangeText: string;
  readonly pageText: string;
  readonly canPrev: boolean;
  readonly canNext: boolean;
}

export interface ProjectJobsInnerModel {
  readonly isLite: boolean;
  readonly statuses: ReadonlyArray<ProjectJobStatusTab>;
  readonly q: string;
  readonly laneValue: string;
  readonly laneUseMenu: boolean;
  readonly laneOptions: ReadonlyArray<ProjectJobFilterOption>;
  readonly groupValue: string;
  readonly groupUseMenu: boolean;
  readonly groupOptions: ReadonlyArray<ProjectJobFilterOption>;
  readonly net: ProjectJobsNetBodyModel | null;
  readonly legacyBodyHtml: string;
}

export interface ProjectJobsContext {
  readonly total: number;
  readonly open: boolean;
  readonly inner: ProjectJobsInnerModel | null;
}

export interface ProjectHostContext {
  readonly mode: "ready" | "empty" | "loading" | "error";
  readonly switchTitle: string;
  readonly switchMsg: string;
  readonly switchErr: string;
  readonly annHtml: string;
  readonly topline: ProjectToplineContext | null;
  readonly pushHtml: string;
  readonly kpis: ProjectKpisContext | null;
  readonly timeline: ProjectTimelineContext | null;
  readonly colsStack: boolean;
  readonly groups: ProjectGroupsContext | null;
  readonly running: ProjectRunningContext | null;
  readonly resources: ProjectResourcesContext | null;
  readonly jobs: ProjectJobsContext | null;
  readonly footText: string;
}

export interface ProjectPageProps {
  readonly lang: Language;
  readonly context: ProjectHostContext;
}

export interface ProjectHostBridge {
  readonly t: TranslateFn;
  readonly lang: () => Language;
  readonly morphHtml: (el: HTMLElement, html: string) => void;
  readonly onToggleDetails: (kind: "res" | "jobs" | "gdone" | "rgrp", open: boolean, key?: string) => void;
  readonly onJobFilter?: (kind: "lane" | "group", val: string) => void;
  readonly onFitMenu?: (key: string) => void;
  readonly onMenuState?: (openKey: "jlane" | "gfilt" | null) => void;
  readonly hideTip?: () => void;
  readonly onFlush: () => void;
}

export interface OpsSummaryItem {
  readonly key: string;
  readonly label: string;
  readonly valueText?: string;
  readonly valueHtml?: string;
  readonly tip?: string;
  readonly tone?: "" | "warn" | "bad";
}

export interface OpsEmptyAction {
  readonly key: string;
  readonly kind: "link" | "button";
  readonly label: string;
  readonly cls: string;
  readonly href?: string;
  readonly drw?: string;
  readonly tip?: string;
}

export interface OpsEmptyStateModel {
  readonly title: string;
  readonly desc: string;
  readonly actions: ReadonlyArray<OpsEmptyAction>;
}

export interface OpsAlertLine {
  readonly key: string;
  readonly text: string;
  readonly prefixLink?: { readonly label: string; readonly href: string };
  readonly sep?: string;
}

export interface OpsHostPoolGroup {
  readonly key: string;
  readonly label: string;
  readonly metaText: string;
  readonly folded: boolean;
  readonly wallHtml: string;
}

export interface OpsUnknownRow {
  readonly key: string;
  readonly drwHref: string;
  readonly holder: string;
  readonly id: string;
  readonly label: string;
  readonly chainTip: string;
  readonly namesText: string;
  readonly namesTip: string;
  readonly vramText: string;
  readonly cwd: string;
}

export interface OpsHostsAllModel {
  readonly summary: ReadonlyArray<OpsSummaryItem>;
  readonly alerts: ReadonlyArray<OpsAlertLine>;
  readonly personalBannerHtml: string;
  readonly helpHtml: string;
  readonly sessionPillHtml: string;
  readonly hasPoolGroup: boolean;
  readonly flatWallHtml: string;
  readonly groups: ReadonlyArray<OpsHostPoolGroup>;
  readonly empty: OpsEmptyStateModel | null;
  readonly endedCount: number;
  readonly endedOpen: boolean;
  readonly endedSummary: string;
  readonly endedHint: string;
  readonly endedBodyHtml: string;
}

export interface OpsHostsCustomModel {
  readonly summary: ReadonlyArray<OpsSummaryItem>;
  readonly alerts: ReadonlyArray<string>;
  readonly metaErr: string;
  readonly personalBannerHtml: string;
  readonly helpHtml: string;
  readonly wallHtml: string;
  readonly empty: OpsEmptyStateModel | null;
}

export interface OpsHostsScmModel {
  readonly mode: "self-empty" | "self" | "unconfigured" | "error" | "admin";
  readonly summary: ReadonlyArray<OpsSummaryItem>;
  readonly alertBoxHtml: string;
  readonly faultNotesHtml: string;
  readonly opStripHtml: string;
  readonly panelHtml: string;
  readonly ferr: string;
  readonly helpHtml: string;
  readonly syncHtml: string;
  readonly canOps: boolean;
  readonly opActive: boolean;
  readonly renewHref: string;
  readonly opsNoteHtml: string;
  readonly grabOpsHtml: string;
  readonly moreMenuHtml: string;
  readonly poolsHtml: string;
  readonly poolsEmpty: OpsEmptyStateModel | null;
  readonly legendHtml: string;
  readonly unlistedHtml: string;
  readonly unknownSub: string;
  readonly unknownRows: ReadonlyArray<OpsUnknownRow>;
  readonly empty: OpsEmptyStateModel | null;
}

export interface HostsHostContext {
  readonly tab: "all" | "custom" | "scm";
  readonly all: OpsHostsAllModel | null;
  readonly custom: OpsHostsCustomModel | null;
  readonly scm: OpsHostsScmModel | null;
}

export interface HostsPageProps {
  readonly lang: Language;
  readonly context: HostsHostContext;
}

export interface OpsMissingLink {
  readonly before: string;
  readonly href: string;
  readonly linkText: string;
  readonly after: string;
}

export interface HostDetailContext {
  readonly id: string;
  readonly state: "missing" | "ended" | "ok";
  readonly missing: OpsMissingLink | null;
  readonly endedHtml: string;
  readonly roTone: "" | "personal" | "host";
  readonly alertHtml: string;
  readonly hostCardHtml: string;
  readonly renewHtml: string;
  readonly waitText: string;
  readonly adoptHtml: string;
  readonly resHtml: string;
  readonly tasksHtml: string;
  readonly recHtml: string;
}

export interface HostDetailPageProps {
  readonly lang: Language;
  readonly context: HostDetailContext;
}

export interface OpsSwitcherItem {
  readonly id: string;
  readonly label: string;
  readonly href: string;
  readonly dot: "ok" | "warn" | "bad" | "off" | "acc";
  readonly meta: string;
  readonly tip: string;
  readonly active: boolean;
}

export interface OpsSwitcherModel {
  readonly ariaLabel: string;
  readonly headHtml: string;
  readonly items: ReadonlyArray<OpsSwitcherItem>;
}

export interface OpsPoolUserSummaryCard {
  readonly key: string;
  readonly label: string;
  readonly labelTip: string;
  readonly labelBadgesHtml: string;
  readonly valueText: string;
  readonly valueBadgesHtml: string;
  readonly subText: string;
  readonly subTip: string;
  readonly numValue: boolean;
  readonly numSub: boolean;
}

export interface OpsPoolUserSummaryModel {
  readonly ariaLabel: string;
  readonly cards: ReadonlyArray<OpsPoolUserSummaryCard>;
}

export interface OpsPoolQueueFilterOption {
  readonly key: "all" | "local" | "joint";
  readonly label: string;
}

export interface OpsPoolCandChip {
  readonly key: string;
  readonly href: string;
  readonly dot: string;
  readonly label: string;
  readonly meta: string;
}

export interface OpsPoolCandCountPart {
  readonly key: string;
  readonly before: string;
  readonly bold: string;
  readonly after: string;
}

export interface OpsPoolCandModel {
  readonly inline: boolean;
  readonly countParts: ReadonlyArray<OpsPoolCandCountPart>;
  readonly title: string;
  readonly expandText: string;
  readonly collapseText: string;
  readonly hostsLabel: string;
  readonly fleetLabel: string;
  readonly hostChips: ReadonlyArray<OpsPoolCandChip>;
  readonly fleetChips: ReadonlyArray<OpsPoolCandChip>;
  readonly newBtnHtml: string;
  readonly goScmLabel: string;
}

export interface OpsPoolDetailsModel {
  readonly mode: "shared" | "public";
  readonly sharedHtml: string;
  readonly showQueueSection: boolean;
  readonly queueHeading: string;
  readonly queueBadgesHtml: string;
  readonly queueSummary: string;
  readonly queueFilter: "all" | "local" | "joint";
  readonly queueFilterAria: string;
  readonly queueFilters: ReadonlyArray<OpsPoolQueueFilterOption>;
  readonly queueBodyHtml: string;
  readonly queueEmptyText: string;
  readonly queueLoadMore: {
    readonly pid: string;
    readonly key: string;
    readonly label: string;
  } | null;
  readonly fallbackEmptyHtml: string;
  readonly racksFoldKey: string;
  readonly racksOpen: boolean;
  readonly racksTitle: string;
  readonly racksMeta: string;
  readonly racksBodyHtml: string;
  readonly candHtml: string;
  readonly candModel: OpsPoolCandModel | null;
}

export interface OpsPoolCardModel {
  readonly id: string;
  readonly label: string;
  readonly adminView: boolean;
  readonly loadBadgeHtml: string;
  readonly kindHtml: string;
  readonly tagsHtml: string;
  readonly topRightStat: string;
  readonly u24Html: string;
  readonly actionHtml: string;
  readonly roNoteText: string;
  readonly memTagText: string;
  readonly hostMaintHtml: string;
  readonly slimBarHtml: string;
  readonly userSummary: OpsPoolUserSummaryModel | null;
  readonly leftRestHtml: string;
  readonly rightHistHtml: string;
  readonly details: OpsPoolDetailsModel;
}

export interface PoolHostContext {
  readonly mode: "empty-user" | "empty-admin" | "error" | "ok";
  readonly sharedEmpty?: boolean;
  readonly msgText: string;
  readonly msgAct: { readonly label: string; readonly href: string } | null;
  readonly newBtnHtml: string;
  readonly lanTip: string;
  readonly candHtml: string;
  readonly candModel: OpsPoolCandModel | null;
  readonly errorText: string;
  readonly canPoolManage: boolean;
  readonly fixLanText: string;
  readonly switcher: OpsSwitcherModel | null;
  readonly card: OpsPoolCardModel | null;
  readonly schedHtml: string;
}

export interface PoolPageProps {
  readonly lang: Language;
  readonly context: PoolHostContext;
}

export interface MeAvatarPreview {
  readonly src: string;
  readonly label: string;
  readonly saveLabel: string;
  readonly busy: boolean;
}

export interface MeTokFold {
  readonly open: boolean;
  readonly summary: string;
  readonly meta: string;
  readonly headHtml: string;
  readonly bodyHtml: string;
}

export interface MeHostContext {
  readonly mode: "offline" | "token-ro" | "ok";
  readonly tab: string;
  readonly name: string;
  readonly isAdmin: boolean;
  readonly isAccount: boolean;
  readonly roleLabel: string;
  readonly entryLabel: string;
  readonly canText: string;
  readonly summaryText: string;
  readonly avHtml: string;
  readonly avPick: boolean;
  readonly avBusy: boolean;
  readonly avPreview: MeAvatarPreview | null;
  readonly actionsMenuHtml: string;
  readonly logoutIconHtml: string;
  readonly feedbackHtml: string;
  readonly loadErr: string;
  readonly sections: ReadonlyArray<string>;
  readonly tokFold: MeTokFold | null;
}

export interface MePageProps {
  readonly lang: Language;
  readonly context: MeHostContext;
}

export interface OpsHostBridge {
  readonly t: TranslateFn;
  readonly lang: () => Language;
  readonly nav: (href: string) => void;
  readonly iconSvg?: (name: string) => string;
  readonly morphHtml?: (el: HTMLElement, html: string) => void;
  readonly syncTopHeight?: () => void;
  readonly fitPops?: () => void;
  readonly hideTip?: () => void;
  readonly onFlush?: () => void;
  readonly togglePoolFold?: (scope: string, key: string) => void;
  readonly setPoolQueueFilter?: (pid: string, val: "all" | "local" | "joint") => void;
  readonly setPoolRacksOpen?: (pid: string, open: boolean) => void;
  readonly syncPoolSwitcherScroll?: () => void;
}

export interface ColabSwitcherHeadPart {
  readonly key: string;
  readonly before: string;
  readonly bold: string;
  readonly after: string;
}

export interface ColabSwitcherItem {
  readonly id: string;
  readonly label: string;
  readonly href: string;
  readonly dot: "ok" | "warn" | "bad" | "off" | "acc";
  readonly meta: string;
  readonly tip: string;
  readonly active: boolean;
}

export interface ColabSwitcherModel {
  readonly ariaLabel: string;
  readonly headCountText: string;
  readonly headHelpHtml: string;
  readonly headParts: ReadonlyArray<ColabSwitcherHeadPart>;
  readonly items: ReadonlyArray<ColabSwitcherItem>;
}

export interface ColabSlimBarSeg {
  readonly key: string;
  readonly w: number;
  readonly bg: string;
  readonly op?: number;
  readonly cls?: string;
  readonly tip: string;
}

export interface ColabSlimBarModel {
  readonly segs: ReadonlyArray<ColabSlimBarSeg>;
  readonly runSlots: number;
  readonly warmIdleSlots: number;
  readonly grabSub: number;
  readonly extCnt: number;
  readonly effCap: number;
}

export interface ColabTopKeyTag {
  readonly text: string;
  readonly cls: string;
  readonly ro: boolean;
  readonly driveBadgePid: string;
  readonly tip: string;
}

export interface ColabSubPart {
  readonly key: string;
  readonly kind: "text" | "span" | "code-tpl";
  readonly text?: string;
  readonly cls?: string;
  readonly tip?: string;
  readonly driveBadgePid?: string;
  readonly capPid?: string;
  readonly before?: string;
  readonly code?: string;
  readonly after?: string;
}

export interface ColabPoolCardModel {
  readonly poolId: string;
  readonly label: string;
  readonly helpHtml: string;
  readonly topKeyTag: ColabTopKeyTag;
  readonly topActsHtml: string;
  readonly subParts: ReadonlyArray<ColabSubPart>;
  readonly slimBar: ColabSlimBarModel;
  readonly manualBannerHtml: string;
  readonly showActionsMissing: boolean;
  readonly obsRoNote: string;
  readonly supplyBannerHtml: string;
  readonly upgradeBannerHtml: string;
  readonly driveStripHtml: string;
  readonly cliHintHtml: string;
  readonly grabPanelHtml: string;
  readonly checklistHtml: string;
  readonly leftBodyHtml: string;
  readonly rightHistHtml: string;
  readonly bottomHtml: string;
}

export interface ColabHostContext {
  readonly tab: "mine" | "shared";
  readonly activePoolId: string;
  readonly msgText: string;
  readonly invHtml: string;
  readonly oauthAdminHtml: string;
  readonly emptyHtml: string;
  readonly pushBannerHtml: string;
  readonly switcher: ColabSwitcherModel | null;
  readonly card: ColabPoolCardModel | null;
  readonly sharedGhostHtml: string;
}

export interface ColabPageProps {
  readonly lang: Language;
  readonly context: ColabHostContext;
}

export interface ColabHostBridge {
  readonly t: TranslateFn;
  readonly lang: () => Language;
  readonly nav: (href: string) => void;
  readonly morphHtml?: (el: HTMLElement, html: string) => void;
  readonly syncTopHeight?: () => void;
  readonly fitPops?: () => void;
  readonly hideTip?: () => void;
  readonly onFlush?: () => void;
  readonly syncColabSwitcherScroll?: () => void;
}

export interface LogSmokeProps {
  readonly lang: Language;
  readonly title?: string;
  readonly count?: number;
}

export interface IslandHandle<P> {
  readonly update: (next: Partial<P>) => void;
  readonly onLangChange: (lang: Language, wantReload?: boolean) => void;
  readonly unmount: () => void;
}

export interface LabmonV2Registry {
  readonly version: number;
  mountLogSmoke?: (
    container: HTMLElement,
    bridge: OverviewHostBridge,
    initial?: Partial<LogSmokeProps>,
  ) => IslandHandle<LogSmokeProps>;
  mountLog?: (
    container: HTMLElement,
    bridge: OverviewHostBridge,
    initial: RecordsPageProps,
  ) => IslandHandle<RecordsPageProps>;
  mountPeople?: (
    container: HTMLElement,
    bridge: PeopleHostBridge,
    initial: PeoplePageProps,
  ) => IslandHandle<PeoplePageProps>;
  mountDisk?: (
    container: HTMLElement,
    bridge: DiskHostBridge,
    initial: DiskPageProps,
  ) => IslandHandle<DiskPageProps>;
  mountOverview?: (
    container: HTMLElement,
    bridge: OverviewHomeBridge,
    initial: OverviewPageProps,
  ) => IslandHandle<OverviewPageProps>;
  mountProject?: (
    container: HTMLElement,
    bridge: ProjectHostBridge,
    initial: ProjectPageProps,
  ) => IslandHandle<ProjectPageProps>;
  mountHosts?: (
    container: HTMLElement,
    bridge: OpsHostBridge,
    initial: HostsPageProps,
  ) => IslandHandle<HostsPageProps>;
  mountHost?: (
    container: HTMLElement,
    bridge: OpsHostBridge,
    initial: HostDetailPageProps,
  ) => IslandHandle<HostDetailPageProps>;
  mountPool?: (
    container: HTMLElement,
    bridge: OpsHostBridge,
    initial: PoolPageProps,
  ) => IslandHandle<PoolPageProps>;
  mountMe?: (
    container: HTMLElement,
    bridge: OpsHostBridge,
    initial: MePageProps,
  ) => IslandHandle<MePageProps>;
  mountColab?: (
    container: HTMLElement,
    bridge: ColabHostBridge,
    initial: ColabPageProps,
  ) => IslandHandle<ColabPageProps>;
}

declare global {
  interface Window {
    __LABMON_V2__?: LabmonV2Registry;
  }
}
