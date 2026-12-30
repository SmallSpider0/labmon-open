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
}

declare global {
  interface Window {
    __LABMON_V2__?: LabmonV2Registry;
  }
}
