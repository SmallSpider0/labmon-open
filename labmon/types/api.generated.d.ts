// 由 tools/gen_openapi.py 生成，请修改 labmon/http_contract.py。

export type ApiError = {
  error: string;
};

export type BoardUrls = {
  lan: string | null;
  public: string | null;
  public_exact: boolean;
};

export type Channel = "bark" | "ntfy";

export type ClientOutdated = {
  error: string;
  reason: "client_outdated";
  minimum: string;
  commit: string | null;
};

/** 个人额度状态由既有构造器投影，内部字段未冻结。 */
export type ColabState = Readonly<Record<string, unknown>>;

export type Entry = "lan" | "public";

export type GeneralRecord = {
  t: number;
  msg: string;
  host?: string | null;
  hosts?: ReadonlyArray<string>;
  project?: string | null;
  who?: string | null;
  detail?: string;
  kind: string;
  [key: string]: unknown;
};

export type Language = "zh-CN" | "en";

export type MeParams = {
  primary?: string;
};

export type MeResp = {
  name: string;
  role_name: string;
  entry_name: string;
  role: Role;
  via: "session" | "token";
  entry: Entry;
  scopes: ReadonlyArray<TokenScope>;
  admin: boolean;
  ops: boolean;
  write: boolean;
  account: boolean;
  maintenance_retry: boolean;
  ssh_setup: boolean;
  pool_member: boolean;
  push_configured: boolean;
  has_ca: boolean;
  lang: "auto" | "zh-CN" | "en";
  resolved_lang: Language;
  detected_lang: Language | null;
  avatar_v: string | null;
  fleet_person: string | null;
  commit: string | null;
  drive_auth_at: number | null;
  started: number | null;
  pools: ReadonlyArray<string>;
  pool_info: ReadonlyArray<PoolInfo>;
  ssh_hosts: ReadonlyArray<SshHost>;
  colab: ColabState;
  ephemeral_urls: ReadonlyArray<string>;
  board_urls: BoardUrls;
  own?: ReadonlyArray<string>;
  hosts?: ReadonlyArray<string>;
  fleet_person_error?: string | null;
  sessions?: ReadonlyArray<SessionView>;
  tokens?: ReadonlyArray<MeToken>;
  token_scopes?: ReadonlyArray<TokenScope>;
  scope_info?: Readonly<Record<string, readonly [string, string]>>;
  push?: PushView;
  skill_changes?: ReadonlyArray<string>;
} & (
  | { role: "admin"; admin: true; fleet_person_error: string | null; own?: never; hosts?: never }
  | { role: "user"; admin: false; own: ReadonlyArray<string>; hosts: ReadonlyArray<string>; fleet_person_error?: never }
) & (
  | { via: "session"; account: true; sessions: ReadonlyArray<SessionView>; tokens: ReadonlyArray<MeToken>; token_scopes: ReadonlyArray<TokenScope>; scope_info: Readonly<Record<string, readonly [string, string]>>; push: PushView }
  | { via: "token"; account: false; sessions?: never; tokens?: never; token_scopes?: never; scope_info?: never; push?: never }
);

export type MeToken = {
  id: string;
  name: string;
  scopes: ReadonlyArray<TokenScope>;
  t: number;
  seen: number | null;
  until: number | null;
  client_commit: string | null;
  client_seen: number | null;
  client_status: string | null;
};

/** 总览快照尚未生成。 */
export type MissingSnapshot = Readonly<Record<string, never>>;

export type NotifyKind = "notify" | "session_notify";

/** 普通用户仅收到投递回执，历史记录可能缺少规范的投递结果。 */
export type NotifyReceipt = {
  t: number;
  msg: string;
  kind: NotifyKind;
  to: string;
  category?: string;
  result?: NotifyResult;
  reason_code?: string;
  reason_cat?: string;
  channel?: Channel;
  severity?: Severity;
  count?: number;
};

/** 管理员可见审计详情，个人回执仅含 NotifyReceipt 字段。 */
export type NotifyRecord = {
  t: number;
  msg: string;
  kind: NotifyKind;
  to: string;
  category?: string;
  result?: NotifyResult;
  reason_code?: string;
  reason_cat?: string;
  channel?: Channel;
  severity?: Severity;
  count?: number;
  host?: string | null;
  hosts?: ReadonlyArray<string>;
  project?: string | null;
  who?: string | null;
  detail?: string;
  nid?: string;
  sent?: boolean;
  suppressed?: boolean;
  code?: string;
  reason?: string;
  error?: string;
  title?: string;
  [key: string]: unknown;
};

export type NotifyResult = "sent" | "suppressed" | "failed";

export type OverviewAccess = {
  own: ReadonlyArray<string>;
  hosts: ReadonlyArray<string>;
  pools: ReadonlyArray<string>;
};

/** 记录页和首屏所需的部分投影，旧快照可能缺事件字典。 */
export type OverviewSnap = {
  generated: number;
  event_kinds?: Readonly<Record<string, readonly [string, string, string]>>;
  event_cats?: ReadonlyArray<readonly [string, string]>;
  reports_summary: ReportsSummary;
  access?: OverviewAccess;
  [key: string]: unknown;
};

export type OverviewUnavailable = ApiError | MissingSnapshot;

export type PoolInfo = {
  host_id: string;
  label: string;
  user_root: string | null;
};

export type PushCategory = {
  id: string;
  label: string;
  desc: string;
};

export type PushTarget = {
  kind: Channel;
  server: string;
  key_preview: string;
  topic_preview: string;
  encrypted: boolean;
  has_token: boolean;
};

export type PushView = {
  set: boolean;
  target?: string;
  target_meta?: PushTarget;
  kind?: Channel;
  server?: string;
  encrypted?: boolean;
  token?: boolean;
  mute: ReadonlyArray<string>;
  escalate_push: boolean;
  include_info: boolean;
  dnd_enabled: boolean;
  dnd_start: string;
  dnd_end: string;
  dnd_active: boolean;
  cats: ReadonlyArray<PushCategory>;
  error?: string;
};

export type RecordBase = {
  t: number;
  msg: string;
  host?: string | null;
  hosts?: ReadonlyArray<string>;
  project?: string | null;
  who?: string | null;
  detail?: string;
  kind: string;
  [key: string]: unknown;
};

export type RecordCounts = Readonly<Record<string, number>>;

export type RecordFacets = {
  view: RecordView;
  cats: RecordCounts;
  views: RecordCounts;
  since?: number;
  rows?: never;
  more?: never;
};

export type RecordList = {
  view: RecordView;
  rows: ReadonlyArray<RecordRow>;
  more: boolean;
  cats: RecordCounts | null;
  views: RecordCounts | null;
  since?: number;
};

export type RecordRow = GeneralRecord | ReportRecord | NotifyRecord;

export type RecordView = "key" | "alerts" | "ops" | "report" | "all";

export type RecordsParams = {
  scope?: string;
  view?: RecordView;
  cat?: string;
  host?: string;
  project?: string;
  who?: string;
  q?: string;
  to?: string;
  ncat?: string;
  nres?: string;
  pending?: string;
  limit?: number;
  before?: number;
  since?: number;
  days?: number;
  cats?: string;
  cats_only?: string;
};

export type RecordsResp = RecordList | RecordFacets;

export type ReportKind = "bug" | "friction" | "idea";

export type ReportRecord = {
  t: number;
  msg: string;
  host?: string | null;
  hosts?: ReadonlyArray<string>;
  project?: string | null;
  who?: string | null;
  detail?: string;
  kind: "report";
  report_id: string;
  reporter: string;
  report_kind?: ReportKind;
  occurred?: number;
  triage?: ReportTriage;
  [key: string]: unknown;
};

export type ReportStatus = "accepted" | "fixed" | "deployed" | "closed" | "duplicate" | "out_of_scope" | "wontfix" | "need_info";

export type ReportTriage = {
  status: ReportStatus;
  by: string;
  t: number;
  note?: string;
  issue?: number;
};

export type ReportTriageBatch = {
  status: ReportStatus;
  note?: string | null;
  issue?: number | null;
  report_ids: ReadonlyArray<string>;
  [key: string]: unknown;
};

export type ReportTriageReq = ReportTriageSingle | ReportTriageBatch;

export type ReportTriageResp = {
  rc: 0;
  out: string;
  report_id: string;
  report_ids: ReadonlyArray<string>;
  triage: ReportTriage;
  reports_summary: ReportsSummary;
};

export type ReportTriageSingle = {
  status: ReportStatus;
  note?: string | null;
  issue?: number | null;
  report_id: string;
  report_ids?: null;
  [key: string]: unknown;
};

export type ReportsSummary = {
  pending: number;
  total: number;
};

export type Role = "admin" | "user";

export type ScopeParams = {
  scope?: string;
};

export type SessionView = {
  id: string;
  t: number;
  seen: number;
  until: number;
  entry: Entry;
  entry_name: string;
  ua: string;
  this: boolean;
};

export type Severity = "info" | "warn" | "urgent";

export type SshHost = {
  id: string;
  label: string;
  short?: string;
  ssh: string;
  port: number;
  pool: string | null;
  tier: number;
  tag: string;
};

export type Standby = {
  error: string;
  standby: true;
};

export type TokenScope = "read" | "project" | "deploy" | "backup" | "reports" | "admin";
