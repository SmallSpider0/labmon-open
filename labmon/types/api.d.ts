// 页面消费的 JSON 字段。工作台摘要与项目详情、worker 任务与项目任务分别建模。
// 时间戳以秒计。只读数组既可接收 JSON 数组，也可校验测试生成的字面量快照。
import type {Language, MeToken, OverviewSnap as OverviewProjection, TokenScope} from "./api.generated";
export type {Language, MeResp, NotifyReceipt, NotifyRecord, RecordBase, RecordCounts, RecordFacets, RecordList,
  RecordRow, RecordsParams, RecordsResp, RecordView, ReportRecord, TokenScope} from "./api.generated";

export interface AgentSyncResponse {
  readonly completed_slot_acks?: readonly {
    readonly instance_id: string;
    readonly lease_id: string;
    readonly attempt_id: string;
    readonly lease_gen: number;
  }[];
}

export interface HostCaps {
  source: "hosts" | "member" | "guest" | "ephemeral";
  link: "ssh" | "agent" | "push";
  ops: readonly string[];
  runner: "worker" | "external";
  home: readonly ["shared" | "local" | "ephemeral", string];
  disk_scan: "shared" | "work" | "none";
  claim: boolean;
  lifetime: "owned" | "leased" | "ttl";
  deadline: boolean;
  billing: "none" | "hourly";
  platform_ops: "scm" | "remind" | "none";
  tenancy: "public" | "personal" | "owner_shared" | "member_auto" | "borrowed" | "ephemeral";
  keepalive: "own" | "none";
  pool: string | null;
}

export interface HostMaintenance {
  state: "idle" | "scheduled" | "draining" | "watchdog_wait" | "executing" | "rebooting" | "verifying" | "failed" | "blocked" | "foreign";
  reason?: string;
  window_start?: number;
  window_end?: number;
  deadline?: number;
  running?: number;
  reboot_risk?: boolean;
  blocked?: boolean;
  source?: "manual" | "pause_expiry" | "security_update";
  action?: "manual" | "install_and_reboot" | "refresh_pause";
  phase?: string;
  deferred?: number;
  failures?: number;
  last_error?: string | null;
  completed_at?: number;
  watchdog_ready_at?: number;
  updated_at?: number;
  result?: "success" | "cancel" | "failed";
  pause_until?: number | null;
  can_cancel?: boolean;
  can_finish?: boolean;
  can_reset?: boolean;
}

interface HostDisplay {
  /** 机主或有管理权的管理员可设置。仅独立机静默掉线与恢复，仍记录离线状态。 */
  quiet_offline?: boolean;
  id: string;
  label: string;
  short?: string | null;
  pool_id?: string | null;
  pool_label?: string | null;
  all_users?: boolean;
  can_share?: boolean;
  default_weight_pool?: string | null;
  maintenance?: HostMaintenance | null;
  shared_board?: PoolItem["hosts"][number] & Partial<Omit<PoolItem, "online" | "hosts">> & {
    weight_pool?: string | null;
    weight_pool_label?: string | null;
    custom_weights?: boolean;
    all_users?: boolean;
    member_count?: number;
  };
  weight_pool?: string | null;
  weight_pool_label?: string | null;
  member_weights?: Readonly<Record<string, number>>;
  caps?: HostCaps;
  unsupported?: Readonly<Record<string, string>>;
  tags?: readonly {k: string; text: string; tip?: string}[];
}

/** 只读展示字段。联合标识在匿名行中仅为 true，允许池已按查看者裁剪。 */
export interface JointList {
  joint?: string;
  pools?: readonly string[];
  joint_state?: "active" | "reduced" | "blocked";
  joint_hint?: string;
  no_consumer_confirmed?: boolean;
  par?: number;
  plan_version?: string;
}
export interface JointCompute {
  pools?: readonly string[];
  pool_groups?: readonly (readonly string[])[];
  pool_job_limits?: Readonly<Record<string, number>>;
  joint_groups?: readonly (readonly string[])[];
  pool_auto?: "none" | "single" | "joint" | "choose" | "upgrade";
}
export interface JointRegistration {
  host: "domain";
  project: string;
  pools: "auto" | string | readonly string[];
  par?: number;
}
export type ExpandStatus = "ready" | "running" | "blocked" | "skipped" | "draining" | "pending" | "expanded" | "cancelled";
export interface ExpandIdentity {
  project: string;
  pool: string;
  root: string;
  jobs: string;
  target_pools: readonly string[];
  revision: string | null;
}
export interface ExpandPreviewItem extends ExpandIdentity {
  auto_expand: boolean;
  status: ExpandStatus;
  reason: string;
  limits?: Readonly<Record<string, number>>;
}
export interface ExpandPreviewResp {
  limit: number;
  items: readonly ExpandPreviewItem[];
}
export interface ExpandApplyResp {
  items: readonly ExpandPreviewItem[];
}
export interface PoolRegQueue {
  project?: string;
  root?: string;
  jobs?: string;
  auto_expand?: boolean;
}
export interface JointQueue extends JointList {
  host: "domain";
  project: string;
  jobs: string;
  root: string;
  rows: readonly {
    name: string;
    status: "pending" | "running" | "done" | "failed" | "verify";
    pending_start?: boolean;
    line: string;
    host?: string;
    exec_pool?: string;
    generation?: number;
  }[];
}
export interface DomainFitRow {
  name: string;
  gpu_n: number;
  vram: number;
  fit: Readonly<Record<string, "ok" | "nofit" | "vram" | "model" | "profile" | "unknown" | "offline" | "drain">>;
}
interface WorkerJob {
  joint?: string | true;
  generation?: number;
  wait_pool?: string | null;
  pool?: string | boolean;
  plan_version?: string;
  nofit_reason?: string;
  joint_status?: "expected" | "shared" | "eligible" | "nofit" | "skipped";
  other?: boolean;
  person?: string | null;
  t1?: number;
  prog_pct?: number;
  prog_steps?: readonly [number, number];
  t0?: number | null;
  run?: boolean;
  pos?: {
    n?: number;
    barrier?: boolean;
    behind?: readonly (string | null)[];
    behind_person?: string | null;
    behind_gpu_n?: number;
    behind_until?: number;
  } | null;
  name?: string | null;
  project?: string | null;
  hold?: boolean;
  gpu_n?: number | null;
  gpus?: readonly string[];
  cards?: number;
  cpu_s?: number;
}

export interface DiskMount {
  path: string;
  total: number;
  used: number;
  free: number;
}

export interface DiskDomain {
  domain_id: string;
  kind: "local" | "shared";
  host?: string | null;
  df?: {total?: number | null; used?: number | null; free?: number | null} | null;
  work_b?: number | null;
  ext_mounts?: readonly DiskMount[] | null;
  [key: string]: unknown;
}

export interface DiskChild {
  name: string;
  b: number | null;
  m: number | null;
  n: number | null;
  cold: number | null;
  is_dir?: boolean | null;
  external?: boolean;
  symlink?: boolean;
  partial?: boolean;
}

export interface DiskTreeNode extends DiskChild {
  node_id: string;
  kind: "root" | "person" | "public" | "misc" | "projects" | "project" | "directory" | "files" | "category" | "resource" | "other";
  owner?: string;
  ext_b?: number;
  ext_partial?: boolean;
  d24: number | null;
  d7: number | null;
  t: number | null;
  pending: number;
  coverage: "complete" | "partial" | "pending" | "stale";
  has_children: boolean;
}

export interface WorkDiskUser {
  b: number;
  m: number | null;
  top?: readonly (readonly [string, number, number | null])[];
  ext_b?: number;
  ext_partial?: boolean;
  ext?: readonly {name: string; b: number; m: number | null; is_dir: boolean; partial: boolean}[];
}

export interface DiskPublicResource extends DiskChild {
  domain_id: string;
  category: "datasets" | "weights" | "envs";
  relative_path: string;
  path: string;
  node_id: string;
}

export interface HostEntry extends HostDisplay {
  error?: string | null;
  lan_off?: boolean;
  worker_alive?: boolean | null;
  series_omitted?: boolean;
  status?: {
    t?: number;
    storage?: {
      work?: {
        users?: Readonly<Record<string, WorkDiskUser>>;
        ext_mounts?: readonly DiskMount[] | null;
        public_units?: readonly {u: string; b?: number | null; ext_b?: number | null; children?: readonly DiskChild[] | null}[] | null;
      } | null;
    } | null;
    plan?: {lanes?: readonly {
      other?: boolean; person?: string | null; project?: string | null; end?: number; jobs?: readonly WorkerJob[];
    }[]} | null;
    running?: readonly WorkerJob[];
    external?: readonly WorkerJob[];
    waiting?: readonly (WorkerJob & {state?: string; why?: string; held?: string | null; held_at?: number})[];
    gpu_procs?: readonly {uuid?: string; mb?: number; owner?: string; person?: string | null; job?: string; project?: string; pid?: number; hpid?: number; comm?: string; ka?: boolean; t0?: number}[];
  } | null;
}

interface PoolMemberUsage {
  admin_priority?: boolean;
  fair_exempt?: boolean;
  gpu_h?: number;
  cpu_h?: number;
  avg_wait_s?: number | null;
  local_puse?: number | null;
  cuse_sum?: number;
  used_pct?: number;
  deserved_pct?: number;
}

export interface PoolNamedUserStat extends PoolMemberUsage {
  projects?: Readonly<Record<string, {running: number; queued: number}>>;
  self?: boolean;
  anon?: false;
  user: string;
  name: string;
  pk?: string;
  gpus: number;
  running: number;
  queued: number;
  weight: number;
  deserved: number;
  active?: boolean;
  admin?: boolean;
  puse?: number;
  crank?: number | null;
}

export type PoolUserStat = PoolNamedUserStat | PoolMemberUsage & {
  other: true;
  name: string;
  gpus: number;
  running: number;
  queued: number;
  weight: number;
  deserved?: number;
  active: boolean;
  puse?: number;
  crank?: number;
};

export interface PoolMyStat {
  gpus: number;
  running: number;
  queued: number;
  weight: number;
  deserved_all: number;
  deserved_active: number;
  puse?: number;
  local_puse?: number;
  used_pct?: number;
  deserved_pct?: number;
  cuse_sum?: number;
  crank?: number;
  crank_n?: number;
}

export interface PoolWeightResp {
  id: string;
  user: string;
  weight: number;
  member_weights: Readonly<Record<string, number>>;
  changed: boolean;
  share_state?: PoolShareState;
  msg: string;
}

export type PoolShareState = "independent" | "single" | "active" | "pending" | "unsupported" | "unavailable";

export interface PoolItem {
  id: string;
  host_id: string;
  label: string;
  exclusive: boolean;
  admin_priority: boolean;
  share_group?: string | null;
  share_state?: PoolShareState;
  share_pools?: readonly string[];
  share_pool_count?: number;
  max_job_min?: number;
  job_limit_status?: "pending" | "active" | "error" | "upgrade";
  auto_renew?: boolean | null;
  members?: readonly string[];
  member_weights?: Readonly<Record<string, number>>;
  shares?: readonly {user: string; name: string; weight: number; pct: number; admin?: boolean}[];
  active_w?: number;
  total_w?: number;
  contended?: boolean;
  crank_n?: number;
  hl_h?: number | null;
  user_stats?: readonly PoolUserStat[];
  idle_other_count?: number;
  my_stat?: PoolMyStat;
  hosts: readonly {
    id: string;
    label: string;
    short?: string | null;
    returned?: boolean;
    online: boolean;
    down?: boolean;
    drain?: boolean;
    deadline?: boolean;
    lease_end?: number | null;
    gpus: number;
    free_gpus: number;
    running: number;
    queued: number;
    until?: number | null;
    util?: number | null;
    vram_used_mb?: number;
    vram_total_mb?: number;
    gpu_names?: readonly string[];
  }[];
  online: number;
  total: number;
  gpus: number;
  free_gpus: number;
  sched_free_gpus?: number;
  max_free_gpus?: number;
  gpu_specs?: readonly {
    gpus: number;
    total: number;
    online: number;
    sched: number;
    drain: number;
    offline: number;
    free_hosts: number;
    max_free: number;
  }[];
  gpu_models?: readonly {name: string; total_mb: number; count: number}[];
  max_card_free_mb?: number | null;
  shareable_cards?: number;
  shareable_max_free_mb?: number | null;
  next_free_ts?: number | null;
  drain_ts?: number | null;
  drain_prep?: boolean;
  alloc_24h?: number | null;
  alloc_24h_cov?: number;
  util_24h?: number | null;
  util_24h_cov?: number;
  running: number;
  queued: number;
  queue?: {
    lists: number;
    claims: Readonly<Record<string, number>>;
    backlog: number;
    queued_total?: number;
    joint_eligible?: number;
    joint_waiting?: number;
    aid?: {n: number; rows: number};
    items?: readonly (Record<string, unknown> & WorkerJob)[];
    items_total?: number;
    items_truncated?: boolean;
  };
}

export interface PoolSnap {
  /** 可见池内本人项目的普通排队与联合待领，分页前跨池去重。 */
  my_unique_queued?: number;
  unique_queued?: number;
  error?: string;
  pools: readonly PoolItem[];
}

export interface PoolSeriesAdminMember {
  key: string;
  label: string;
  other?: boolean;
  gpu_h: number;
  cpu_h: number;
  gpu: readonly number[];
  cpu: readonly number[];
}

export interface PoolSeriesUserBucket {
  gpu_h: number;
  cpu_h: number;
  gpu: readonly number[];
  cpu: readonly number[];
}

export interface PoolSeriesResp {
  id: string;
  range: "24h" | "7d" | "30d";
  generated: number | null;
  start: number;
  end: number;
  bucket_s: number;
  ts: readonly number[];
  hosts_total: number;
  covered_buckets: number;
  person_colors?: Readonly<Record<string, string>>;
  metrics: {
    gpu: readonly (number | null)[];
    vram_pct: readonly (number | null)[];
    vram_used: readonly (number | null)[];
    vram_total: readonly (number | null)[];
    cpu_pct: readonly (number | null)[];
    cpu_used: readonly (number | null)[];
    cpu_total: readonly (number | null)[];
    mem_pct: readonly (number | null)[];
    mem_used: readonly (number | null)[];
    mem_total: readonly (number | null)[];
    hosts_n: readonly number[];
  };
  summary: {
    gpu: {avg: number | null; peak: number | null; peak_ts: number | null};
    vram: {avg_pct: number | null; peak_pct: number | null; peak_used: number | null; peak_total: number | null; peak_ts: number | null};
    cpu: {
      avg_used: number | null;
      avg_pct: number | null;
      peak_used: number | null;
      peak_used_ts?: number | null;
      peak_pct: number | null;
      peak_pct_ts?: number | null;
      peak_pct_used?: number | null;
      peak_ts: number | null;
    };
    mem: {avg_pct: number | null; peak_pct: number | null; peak_used: number | null; peak_total: number | null; peak_ts: number | null};
  };
  usage:
    | {scope: "admin"; members: readonly PoolSeriesAdminMember[]}
    | {scope: "user"; mine: PoolSeriesUserBucket; others: PoolSeriesUserBucket; members: readonly (PoolSeriesUserBucket & {label: string})[]};
}

export interface ProjectTotals {
  gpu_h: number;
  cpu_h: number;
  jobs: number;
  gpu_since?: number;
  cpu_since?: number;
  by_gpu?: readonly {gpu: string; gpu_h: number}[];
}

// GET /api/projects 的 data 项。管理员全景另含权限和归档信息。
export interface ProjectListItem {
  id: string;
  title: string;
  owner: string | null;
  state: string;
  alerts: number;
  readonly?: boolean;
  can_manage?: boolean;
  archived?: boolean;
  revision?: string;
}

export interface ProjectAlertItem {
  key: string;
  msg: string;
  wait_escalated?: boolean;
}

export interface ProjectAckNoWorkResponse {
  ok: boolean;
  key: string;
}

export interface SchedFlag {
  until?: number | null;
  hosts?: readonly string[] | null;
  by?: string | Readonly<Record<string, string | null>> | null;
}

export interface SchedProject {
  id: string;
  person?: string | null;
  pk?: string | null;
  puse: number;
  pw?: number;
  w: number;
  use: number;
  cards: number;
  queued: number;
  waiting: number;
  gpu_active?: boolean;
  crank?: number | null;
  wait_avg: number | null;
  wait_n: number;
  focus: SchedFlag | null;
  paused: SchedFlag | null;
  totals?: ProjectTotals;
}

export interface SchedSnap {
  unique_queued?: number;
  cap_min: number;
  hl_h: number;
  use_sum: number;
  cuse_sum?: number;
  contended?: boolean;
  crank_n?: number;
  pool_only?: boolean;
  redacted?: boolean;
  people_n?: number;
  people_w?: number;
  cpeople_n?: number;
  cpeople_w?: number;
  projects: readonly SchedProject[];
}

export interface ArchivedProject {
  id: string;
  title?: string;
  t: number;
  revision?: string;
  by?: string | null;
  regs?: readonly {host: string; root: string; jobs: string}[];
  skipped?: readonly string[];
  totals?: ProjectTotals;
}

export type ColabRankReason = "direct" | "fair" | "fifo" | "starvation_guard";
export type ColabEtaState = "estimated" | "waiting_grab" | "blocked";
export type ColabGrabReason = "session_cap" | "capacity_412" | "limited_429" | "ineligible_400" | string;
export type ColabProviderStatus = "online" | "stale" | "offline" | "reconciling" | "reconcile_failed";
export type ColabSupplyBlock = "rescuing" | "release_unconfirmed";
export type ColabSupplyAlert = ColabSupplyBlock | Exclude<ColabProviderStatus, "online">;
export type ColabSyncStale = Readonly<{reason: "age" | "ended"; age_s: number}>;
export type ColabGuardState = "active" | "idle" | "rescuing" | "releasing" | "fallback";
export type ColabResultState = "not_required" | "pending" | "confirmed" | "failed" | "unknown";
export type ColabGuardReason = "result_unconfirmed" | "drive_auth_expired" | "missing_target" | "runtime_limit" | "release_failed";
export type ColabDriveScopeLevel = "full" | "app_only" | "none";
export type ColabDriveStage =
  | "preparing"
  | "ready"
  | "running"
  | "pushing_ckpt"
  | "finalizing"
  | "pushing_out"
  | "confirmed"
  | "rescuing"
  | "expired"
  | "not_started";
export type ColabDriveBlockReason =
  | "invalid_drive"
  | "drive_auth_upgrade_required"
  | "drive_binding_pending"
  | "drive_not_ready";
export type ColabDriveResultState =
  | "off"
  | "preparing"
  | "running"
  | "pushing_ckpt"
  | "finalizing"
  | "pushing_out"
  | "rescuing"
  | "expired"
  | "not_started"
  | "confirmed";

export interface ColabDriveResult {
  readonly state: ColabDriveResultState;
  readonly error_code?: string | null;
  readonly confirmed_at?: number | null;
  readonly relative_dir?: string | null;
  readonly folder_id?: string | null;
  readonly webViewLink?: string | null;
  readonly web_url?: string | null;
  readonly generation?: string | null;
  readonly run_id?: string | null;
  readonly fetch_command?: string | null;
}

export interface ColabPoolResultResp {
  readonly job_id: number;
  readonly attempt_id: string;
  readonly pool_id: string;
  readonly drive_result: ColabDriveResult;
}
export type ColabDriveShareState =
  | "needs_email"
  | "waiting_provider"
  | "waiting_setup"
  | "grant_pending"
  | "granting"
  | "shared"
  | "grant_failed"
  | "revoke_pending"
  | "revoking"
  | "revoke_failed"
  | "revoked";

export type ColabPublicPolicy = "auto_append" | "submit" | "owner_only";
export type ColabPublicSubmissionState = "pending" | "approved" | "copying" | "finalizing" | "failed" | "uncertain" | "published";

export interface ColabPublicSubmission {
  readonly actions?: ColabActions<"approve" | "reject" | "withdraw">;
  readonly user: string;
  readonly resource: string;
  readonly state: ColabPublicSubmissionState;
  readonly updated_at?: number | null;
  readonly error?: string | null;
}

export interface ColabDriveShareView {
  readonly state: ColabDriveShareState;
  readonly error_code: string | null;
  readonly can_retry: boolean;
  readonly folder_id?: string | null;
  readonly webViewLink?: string | null;
  readonly can_fetch?: boolean | null;
}

export interface ColabInvitationItem {
  readonly invite_id: string;
  readonly pool_id: string;
  readonly label: string;
  readonly invited_at: number;
  readonly status: "pending";
}

export interface ColabPoolMembersResp {
  readonly active: readonly {
    readonly user: string;
    readonly role: "owner" | "member" | string;
    readonly google_email: string | null;
    readonly drive_share: ColabDriveShareView | null;
    readonly public_share?: ColabDriveShareView;
  }[];
  readonly pending: readonly {
    readonly user: string;
    readonly invite_id: string;
    readonly invited_at: number;
    readonly status: "pending";
  }[];
  readonly revocations: readonly {
    readonly user: string;
    readonly drive_share: ColabDriveShareView;
  }[];
}

export interface AccountGoogleEmailResp {
  readonly ok: boolean;
  readonly google_email: string | null;
  readonly revision: number;
  readonly affected_pools?: number;
}

export interface AccountDriveAuthResp {
  readonly ok: boolean;
  readonly drive_auth_at: number | null;
}

export interface ColabCliVersionInfo {
  readonly version?: string | null;
  readonly latest?: string | null;
  readonly min_version?: string;
  readonly outdated?: boolean;
  readonly update_available?: boolean;
  readonly checked_at?: number;
}

export type ColabStatsHealthErrorKind = "auth" | "proxy" | "offline" | "transient" | "limited" | "other";
export type ColabStatsHealthStatus = "ok" | "retrying" | "auth" | "proxy" | "failed" | "stale";
export type ColabStatsHealthIssue = "usage" | "drive";

export interface ColabStatsHealthSample {
  readonly status: ColabStatsHealthStatus;
  readonly error_kind: ColabStatsHealthErrorKind | null;
  readonly fail_streak: number;
  readonly last_attempt_at: number;
  readonly last_success_at: number | null;
}

/** 仅池主可见。空通道表示尚未采样，issue 为空时无需提示。 */
export interface ColabStatsHealth {
  readonly status: ColabStatsHealthStatus;
  readonly issue: ColabStatsHealthIssue | null;
  readonly usage: ColabStatsHealthSample | null;
  readonly drive: ColabStatsHealthSample | null;
}

export interface ColabPoolProviderInfo {
  /** 仅池主可见，旧供给端未上报时为 null。 */
  readonly stats_health?: ColabStatsHealth | null;
  readonly online?: boolean;
  readonly reconciled?: boolean;
  readonly last_seen?: number | null;
  readonly configured?: boolean;
  readonly colab_cli?: ColabCliVersionInfo | null;
  readonly guard_version?: number | null;
  readonly sessions_complete?: boolean;
  readonly age_s?: number | null;
  readonly drive_available?: boolean;
  readonly sync_protocol?: 0 | 1 | number;
  readonly drive_sync_ready?: boolean;
  readonly drive_scope_level?: ColabDriveScopeLevel;
  readonly drive_share_ready?: boolean;
  readonly drive_setup_code?: string;
  readonly drive_checked_at?: number | null;
  readonly drive_share_protocol?: 0 | 1 | number;
  readonly drive_public_protocol?: 0 | 1 | number;
  readonly drive_public_ready?: boolean;
  readonly drive_public_code?: string;
  readonly host_label?: string | null;
  readonly version?: string | null;
  readonly os?: string | null;
  readonly sessions_ok?: boolean;
  readonly sessions_ambiguous?: boolean;
  readonly last_valid_heartbeat_at?: number | null;
  readonly last_reconciled_at?: number | null;
  /** 仅池主可见。连续未对账的看板起点，完整对账后清空。 */
  readonly unreconciled_since?: number | null;
  readonly offline_latched?: boolean | null;
  readonly recovery_gen?: number;
  readonly control_gen?: number;
  readonly [key: string]: unknown;
}

export interface ColabLiveMetrics {
  readonly gpus?: readonly Readonly<{used?: number | null; total?: number | null; util?: number | null}>[];
  readonly cpu_used?: number | null;
  readonly cpu_total?: number | null;
  readonly mem_used?: number | null;
  readonly mem_total?: number | null;
}

export interface ColabWebGuide {
  readonly active: true;
  readonly waited_s: number;
  readonly since: number;
  readonly targets: readonly string[];
  readonly targets_text: string;
}

export type ColabManualStopRequest =
  | { endpoint: string; session_name?: never }
  | { session_name: string; endpoint?: string };

export interface ColabManualStopResponse {
  ok: true;
  pool_id: string;
  op_id: string;
  pending: true;
  idempotent_replay: boolean;
  msg: string;
}

/** 实时视图提供动作。离线旧快照缺失时只读。 */
export interface ColabAction {
  readonly reason_code?: "owner_only" | "reserved" | "forbidden" | "cancel_pending" | "has_dependents";
  readonly allowed: boolean;
  readonly reason: string | null;
  readonly confirm: boolean;
  readonly visible: boolean;
  readonly result_risk?: boolean;
}
export type ColabActions<K extends string> = Readonly<Partial<Record<K, ColabAction>>>;
export type ColabPoolActions = ColabActions<"edit_config" | "save_policy" | "manage_members" | "manage_sharing" |
  "provider_token" | "grab_settings" | "unfreeze" | "sync" | "leave">;
export type ColabViewerRole = "owner" | "admin" | "member" | "observer";

export interface ColabManualSessionItem {
  readonly actions?: ColabActions<"adopt" | "stop">;
  readonly queue_match: boolean | null;
  readonly queue_targets_text: string;
  readonly stoppable?: boolean;
  readonly stop_pending?: boolean;
  readonly source?: "cli" | "web" | string;
  readonly name?: string;
  readonly session_name?: string;
  readonly endpoint?: string;
  readonly endpoint_short?: string | null;
  readonly adoptable?: boolean;
  readonly accel?: string;
  readonly high_mem?: boolean;
  readonly status?: string;
  readonly host_id?: string | null;
  readonly instance_id?: string | null;
  readonly [key: string]: unknown;
}

export type ColabProbeStage = "sessions" | "ownership" | "upload_env" | "kernel_budget" | "kernel_create"
  | "kernel_attach" | "ws_connect" | "execute" | "guard_status" | "launch_check" | "parse_reply";
export type ColabProbeCause = "cooldown" | "busy" | "create_unknown" | "delete_pending" | "corrupt"
  | "transient" | "stale" | "endpoint" | "create_limit_60s" | "create_limit_600s" | "kernel_blocked"
  | "timeout" | "connection_failed" | "execution_error" | "identity_conflict" | "invalid_reply"
  | "missing_record" | "unverified" | "auth" | "proxy" | "offline" | "limited" | "reclaimed" | "other";

/** 预约仍占用队列名额。仅首次同步成功后进入 running_confirmed。 */
export type ColabReservationState = "queued" | "reserved" | "launching" | "reconcile_hold" | "cancel_pending" | "running_confirmed";
export interface ColabReservationFields {
  readonly reservation_state?: ColabReservationState;
  readonly reservation_reason?: string | null;
}
export type ColabWaitingActions = ColabActions<"move" | "remove" | "cancel_reservation">;
export interface ColabQueueRow extends ColabReservationFields {
  readonly job_id: number;
  readonly name: string;
  readonly submitted_by: string;
  readonly status: "pending" | "running" | "done" | "failed" | "verify";
  readonly raw_status: "queued" | "running" | "stopping" | "done" | "failed" | "killed" | "verify";
  readonly attempt_id: string | null;
  readonly actions?: ColabWaitingActions;
}

/** POST /api/queue/rm 单任务预约撤单。 */
export interface ColabCancelReservationRequest {
  readonly project: string;
  readonly host: string;
  readonly jobs: string;
  readonly names: readonly [string];
  readonly job_id: number;
  readonly cancel_reservation: true;
  readonly root?: string;
}
export type ColabCancelReservationResult = {
  readonly ok: true;
  readonly backend: "colab_pool";
  readonly project: string;
  readonly host: string;
  readonly jobs: string;
  readonly root: string;
  readonly job_id: number;
  readonly cascaded: readonly [];
  readonly dry_run: false;
  readonly remaining: number;
  readonly reason: string;
  readonly out: string;
} & (
  | { readonly result: "removed"; readonly reason_code: "removed"; readonly removed: readonly [string] }
  | { readonly result: "cancel_pending"; readonly reason_code: "cancel_pending" | "provider_offline"; readonly removed: readonly [] }
  | { readonly result: "running_confirmed"; readonly reason_code: "running_confirmed"; readonly removed: readonly [] }
  | { readonly result: "review_required"; readonly reason_code: "review_required" | "lease_frozen" | "identity_conflict" | "launch_unverified" | "result_protected"; readonly removed: readonly [] }
);

export interface ColabWarmCardItem extends ColabReservationFields {
  readonly job_id?: number | null;
  /** 仅池主可见。执行状态只描述本次调用，不能单独授权重试。 */
  readonly probe_stage?: ColabProbeStage | null;
  readonly probe_cause?: ColabProbeCause | null;
  readonly exec_state?: "not_sent" | "submitted_unknown" | "reply_received" | null;
  readonly create_count_60s?: number | null;
  readonly create_count_600s?: number | null;
  readonly launch_probe_first_stage?: ColabProbeStage | null;
  readonly launch_probe_first_cause?: ColabProbeCause | null;
  /** 下次启动核验或只读复核的 Unix 秒。 */
  readonly launch_probe_next_at?: number | null;
  /** 有效回执数，含发送前等待内核额度的回执。 */
  readonly launch_probe_count?: number | null;
  readonly launch_lost_count?: number | null;
  readonly probe_error_count?: number | null;
  readonly actions?: ColabActions<"release" | "stop" | "stop_release" | "cancel_reservation">;
  readonly host_id?: string | null;
  readonly instance_id?: string | null;
  readonly metrics?: ColabLiveMetrics | null;
  readonly session_name?: string | null;
  readonly adopted?: boolean;
  readonly attach_by?: "name" | "endpoint" | string;
  readonly endpoint?: string | null;
  readonly accel?: string;
  readonly high_mem?: boolean;
  readonly state?: string;
  readonly reuse_count?: number;
  readonly project?: string | null;
  readonly jobs_name?: string | null;
  readonly job_name?: string | null;
  readonly submitted_by?: string | null;
  readonly current_project?: string | null;
  readonly current_jobs?: string | null;
  readonly current_job?: string | null;
  readonly current_user?: string | null;
  readonly attempt_id?: string | null;
  readonly attempt_status?: string | null;
  readonly kill_stage?: string | null;
  readonly started_at?: number | null;
  readonly idle_since?: number | null;
  readonly idle_release_s?: number | null;
  readonly cu_rate?: number | null;
  readonly timeout_min?: number | null;
  readonly max_cu?: number | null;
  readonly est_cu?: number | null;
  readonly elapsed_s?: number | null;
  readonly guard_version?: number | null;
  readonly guard_state?: ColabGuardState | null;
  readonly result_state?: ColabResultState | null;
  readonly drive_stage?: ColabDriveStage | string | null;
  readonly guard_reason?: ColabGuardReason | null;
  readonly rescue_started_at?: number | null;
  readonly rescue_until?: number | null;
  readonly rescue_hard_until?: number | null;
  readonly [key: string]: unknown;
}

export interface ColabWaitingItem extends ColabReservationFields {
  readonly actions?: ColabWaitingActions;
  /** 他人的隐藏任务不提供编号。 */
  job_id?: number;
  project: string | null;
  queue: string | null;
  name: string | null;
  user: string;
  status: string;
  state: string;
  locked: boolean;
  lock_reason?: string | null;
  pool_id: string;
  pool_label: string;
  pool_rank: number;
  fair_rank?: number | null;
  rank_reason?: ColabRankReason | null;
  member_cu_7d?: number;
  member_weight?: number;
  wait_s?: number;
  eta_state?: ColabEtaState;
  est_start_ts?: number | null;
  est_end_ts?: number | null;
  est_slot_host_id?: string | null;
  est_accel?: string | null;
  eta_rough?: boolean;
  host?: string | null;
  attempt_id?: string | null;
  gpu_n?: number | null;
  accel?: string | null;
  high_mem?: boolean;
  targets?: readonly {accel?: string; high_mem?: boolean}[] | null;
  since?: number | null;
  why?: string;
  drive_stage?: ColabDriveStage | string | null;
  drive_block_reason?: ColabDriveBlockReason | string | null;
}

export interface ColabPoolMemberStat {
  user: string;
  role: "owner" | "member" | string;
  cu_total: number;
  running: number;
  queued: number;
}

export interface ColabGrabProgressTask {
  readonly actions?: ColabActions<"try_now" | "pause" | "resume" | "cancel" | "reconcile">;
  readonly attention?: Readonly<{required: boolean; reason: string | null}>;
  readonly terminal?: boolean;
  readonly backoff_stage?: number | null;
  readonly trip_kind?: string | null;
  readonly id?: string;
  readonly status?: string;
  readonly job_name?: string | null;
  readonly project?: string | null;
  readonly targets?: readonly Readonly<{accel?: string; high_mem?: boolean; tier?: string | null}>[];
  readonly matched_target?: Readonly<{accel?: string; high_mem?: boolean; tier?: string | null}> | null;
  readonly try_count?: number;
  readonly err_count?: number;
  readonly next_retry_at?: number | null;
  readonly expires_at?: number | null;
  readonly last_reason?: string | null;
  readonly last_err?: string | null;
  readonly last_note?: string | null;
  readonly manual_accel?: string | null;
  readonly manual_endpoint_short?: string | null;
  readonly updated_at?: number | null;
  readonly submit_sent?: boolean;
  readonly reconciling_quiet?: boolean;
  readonly [key: string]: unknown;
}

export interface ColabPoolHostView {
  /** 仅池主可见，旧供给端未上报时为 null。 */
  readonly stats_health?: ColabStatsHealth | null;
  readonly pool_id: string;
  readonly is_owner: boolean;
  readonly provider: ColabPoolProviderInfo;
  readonly provider_online: boolean;
  readonly provider_status: ColabProviderStatus;
  readonly provider_frozen: boolean;
  readonly lease_frozen: boolean;
  readonly supply_block?: ColabSupplyBlock;
  readonly managed_unconfirmed?: number;
  readonly supply_alert?: ColabSupplyAlert | null;
  readonly rate?: number | null;
  readonly active?: number | null;
  readonly updated?: number | null;
  readonly sync_stale?: ColabSyncStale | null;
  readonly viewer_role: ColabViewerRole;
  readonly actions: ColabPoolActions;
  readonly manual_sessions: readonly ColabManualSessionItem[];
  readonly warm_cards: readonly ColabWarmCardItem[];
  readonly grab: Readonly<{tasks: readonly ColabGrabProgressTask[]; history: readonly ColabGrabProgressTask[]}>;
  readonly grab_progress: NonNullable<ColabPoolItem["grab_progress"]>;
}

export interface ColabPoolItem {
  /** 仅池主可见，旧供给端未上报时为 null。 */
  readonly stats_health?: ColabStatsHealth | null;
  readonly actions?: ColabPoolActions;
  readonly viewer_role?: ColabViewerRole;
  readonly role?: "owner" | "member" | "observer";
  pool_id: string;
  owner: string;
  label: string;
  members: readonly string[];
  members_ver?: number;
  shared: boolean;
  is_owner: boolean;
  pending_invites_count?: number;
  revocations_count?: number;
  has_custom_config?: boolean;
  member_weights?: Readonly<Record<string, number>>;
  member_cu_7d?: Readonly<Record<string, number>>;
  /** 已统一自动探测，固定 "auto" 仅保留只读兼容。 */
  concurrency_mode?: "auto";
  max_concurrent?: number;
  effective_cap?: number;
  detected_cap?: number | null;
  detected_cap_at?: number | null;
  next_probe_at?: number | null;
  gpu_order?: readonly string[];
  high_mem?: boolean;
  default_timeout_min?: number;
  default_max_cu?: number | null;
  idle_release_s?: number;
  public_policy?: ColabPublicPolicy;
  public_submissions?: readonly ColabPublicSubmission[];
  public_drive?: Readonly<Record<string, unknown>> | null;
  require_drive_sync?: boolean | null;
  effective_require_drive_sync?: boolean;
  queues_count?: number;
  job_counts?: Readonly<Record<string, number>>;
  active_leases?: number;
  balance?: number | null;
  rate?: number | null;
  active?: number | null;
  updated?: number | null;
  sync_stale?: ColabSyncStale | null;
  expire_at?: string | number | null;
  effective_expire_at?: string | number | null;
  pre_open?: boolean | null;
  subscription?: Readonly<{grant_day?: number; monthly_cu?: number | null; expiry_mode?: "90d" | "monthly"; start_date?: string | null}> | null;
  lots?: readonly Readonly<Record<string, unknown>>[];
  next_lot?: Readonly<Record<string, unknown>> | null;
  provider_online?: boolean;
  provider_status?: ColabProviderStatus;
  provider_frozen?: boolean;
  lease_frozen?: boolean;
  managed_unconfirmed?: number;
  guarded_count?: number;
  rescue_count?: number;
  rescue_until?: number | null;
  rescue_hard_until?: number | null;
  supply_alert?: ColabSupplyAlert | null;
  supply_block?: ColabSupplyBlock;
  sync_protocol?: 0 | 1 | number;
  drive_sync_ready?: boolean;
  drive_scope_level?: ColabDriveScopeLevel;
  drive_share_ready?: boolean;
  drive_setup_code?: string;
  drive_checked_at?: number | null;
  drive_share_protocol?: 0 | 1 | number;
  drive_public_protocol?: 0 | 1 | number;
  drive_public_ready?: boolean;
  drive_public_code?: string;
  my_drive?: ColabDriveShareView | null;
  provider_info?: ColabPoolProviderInfo | null;
  warm_cards_count?: number;
  warm_cards?: readonly ColabWarmCardItem[];
  manual_sessions?: readonly ColabManualSessionItem[];
  adoptable_sessions_count?: number;
  adoptable_sessions?: readonly Readonly<Record<string, unknown>>[];
  manual_online?: readonly Readonly<{host_id?: string; metrics?: ColabLiveMetrics | null; [key: string]: unknown}>[];
  grab_summary?: Readonly<Record<string, number>>;
  grab_attention?: Readonly<Record<string, unknown>> | null;
  grab_progress?: Readonly<Record<string, unknown> & { active?: boolean; has_reconcile_block?: boolean; has_reconcile_attention?: boolean; tasks?: readonly ColabGrabProgressTask[]; web_guide?: ColabWebGuide | null }> | null;
  waiting?: readonly ColabWaitingItem[];
  waiting_total?: number;
  member_stats?: readonly ColabPoolMemberStat[];
  drive?: Readonly<Record<string, unknown>> | null;
  drive_summary?: Readonly<Record<string, unknown>> | null;
  cu_summary?: Readonly<Record<string, unknown>> | null;
}

// 记录页投影以生成契约为准，其他工作台字段沿用现有声明。
export interface OverviewSnap extends OverviewProjection {
  disk?: {domains?: readonly DiskDomain[]; public_resources?: readonly DiskPublicResource[]; by_person?: readonly {name: string; b: number}[]; [key: string]: unknown} | null;
  occ?: Readonly<Record<string, readonly {
    other?: boolean; person?: string | null; p?: string | null; n?: string | null;
    t0?: number | null; t1?: number | null; st?: string;
  }[]>>;
  hosts: readonly HostEntry[];
  projects: readonly {
    id: string;
    title: string;
    owner?: string | null;
    generated: number | null;
    alerts: number;
    compute?: JointCompute;
    lanes: readonly (Pick<LaneSnap, "host" | "label" | "queue"> & JointList)[];
    totals?: ProjectTotals;
  }[];
  archived?: readonly ArchivedProject[];
  sched?: SchedSnap | null;
  colors: Readonly<Record<string, string>>;
  person_colors?: Readonly<Record<string, string>>;
  notices: readonly string[];
  regs: readonly {host: string; short?: string | null; queues: readonly (JointList & {project?: string | null; root?: string; jobs?: string})[] | null}[];
  lan: {ok: boolean; since: number | null};
  fleet: FleetView | null;
  pool?: PoolSnap | null;
  colab_pools?: readonly ColabPoolItem[];
  colab_invitation_count?: number;
  announcements?: readonly AnnouncementItem[];
  announcements_all?: readonly AnnouncementManualRow[];
}

export type AnnouncementLevel = "urgent" | "warn" | "info";
export type AnnouncementSource = "manual" | "maint" | "target_pause";

export interface AnnouncementItem {
  id: string;
  level: AnnouncementLevel;
  title: string;
  body: string;
  starts_at: number | null;
  ends_at: number | null;
  scope: string;
  link: string;
  created_at: number;
  dismissible: boolean;
  source?: AnnouncementSource;
  by?: string;
}

export interface AnnouncementManualRow {
  id: string;
  by?: string;
  created_at: number;
  starts_at: number;
  ends_at: number | null;
  level: AnnouncementLevel;
  title: string;
  body: string;
  link: string;
  scope: string;
  dismissible: boolean;
}

export interface ProjectRevisions {
  summary: string;
  jobs: string;
  timeline: string;
  resources: string;
}

type ProjectJobCounts = Readonly<Record<JobSnap["status"] | "total", number>>;
type ProjectHourly = Readonly<Record<string, readonly (readonly [number, number])[]>>;

export interface ProjectHistoryPoint {
  t: number;
  host: string;
  ok?: boolean;
  util?: readonly number[];
  busy?: readonly (number | null)[];
  mem?: readonly number[];
  cpu_pct?: number | null;
  ram?: number | null;
  disk?: Readonly<Record<string, number>>;
}

export type EscalationReason = "auth_or_external" | "decision_gate" | "stalled" | "safety_stop";
export type EscalationHolding = "blocked" | "partial";
export type EscalationStatus = "open" | "resolved" | "expired";

export interface EscalationItem {
  id: string;
  key: string;
  project: string;
  reason: EscalationReason;
  holding: EscalationHolding;
  severity: "warn" | "info";
  summary: string;
  ask: string;
  status: EscalationStatus;
  created_at: number;
  updated_at: number;
  resolved_at: number | null;
  resolved_by: string | null;
  last_pushed_at: number | null;
  pending_push: boolean;
  delivery_result: string;
  suppressed_reason: string | null;
}

export interface NotifyPrefsResp {
  ok: boolean;
  escalate_push: boolean;
  include_info: boolean;
  dnd_enabled: boolean;
  dnd_start: string;
  dnd_end: string;
  dnd_active: boolean;
}

export interface ProjectSnap {
  schema: number;
  id: string;
  title: string;
  generated: number;
  content_rev?: string;
  revisions?: ProjectRevisions;
  refresh: number;
  interval: number;
  hosts: readonly (HostDisplay & {ok: boolean; error?: string | null; pool?: boolean})[];
  lanes: readonly LaneSnap[];
  jobs: readonly JobSnap[];
  groups: readonly (Omit<ProjectJobCounts, "unknown"> & {id: string; label: string; color: string; status: string; unknown?: number})[];
  history?: readonly ProjectHistoryPoint[];
  history_step?: number | null;
  util_hourly?: ProjectHourly;
  cpu_hourly?: ProjectHourly;
  alerts: readonly {key: string; to: string; msg: string; page?: string}[];
  escalations?: readonly EscalationItem[];
  totals?: ProjectTotals;
  thresholds: {stale_s: number};
  announcements?: readonly AnnouncementItem[];
  announcements_all?: readonly AnnouncementManualRow[];
}

export interface ProjectLiteSnap extends Omit<ProjectSnap, "groups" | "history" | "util_hourly" | "cpu_hourly"> {
  content_rev: string;
  revisions: ProjectRevisions;
  lite: true;
  groups: readonly (ProjectSnap["groups"][number] & {unknown: number; fin_ts: number})[];
  lite_meta: {
    window_s: number;
    timeline_since: number;
    jobs_total: number;
    jobs_included: number;
    jobs_omitted: number;
    history_omitted: boolean;
    lane_job_counts: Readonly<Record<string, {total: number; done: number; active: number}>>;
    kpi_jobs: ProjectJobCounts;
  };
}

export type ProjectJobsQuery = {
  lane?: string;
  status?: JobSnap["status"] | "active" | "all";
  group?: string;
  q?: string;
  offset?: number;
  limit?: number;
  rev?: string;
} & ({focus_lane: string; focus_id: string} | {focus_lane?: never; focus_id?: never});

export interface ProjectJobsResponse extends Pick<ProjectSnap, "id" | "generated"> {
  content_rev: string;
  jobs_rev: string;
  total: number;
  offset: number;
  limit: number;
  has_more: boolean;
  items: readonly JobSnap[];
  focus_index: number | null;
  rev_mismatch: boolean;
}

export interface ProjectResourcesResponse extends Pick<ProjectSnap, "id" | "generated"> {
  content_rev: string;
  resources_rev: string;
  history: readonly ProjectHistoryPoint[];
  history_step: number | null;
  util_hourly: ProjectHourly;
  cpu_hourly: ProjectHourly;
  hosts: readonly {id: string; label?: string}[];
}

export interface ProjectEvent extends Record<string, unknown> {
  dt?: readonly number[];
  n?: number;
  glob?: boolean;
}

export interface ProjectEvents {
  events: Readonly<Record<string, readonly ProjectEvent[]>>;
  global_events?: readonly ProjectEvent[];
  occ: Readonly<Record<string, readonly Record<string, unknown>[]>>;
  colors: Readonly<Record<string, string>>;
  person_colors?: Readonly<Record<string, string>>;
}

export interface LaneSnap extends JointList {
  root?: string;
  consumers?: readonly string[];
  id: string;
  host: string;
  label: string;
  type: "gpu_queue" | "ephemeral" | "colab_pool";
  queue?: string | null;
  state_id?: string | null;
  retry_seq?: number;
  marker_identity?: boolean;
  initial_ids?: Record<string, string>;
  jobs_err?: boolean;
  sync_cached?: boolean;
  stale: boolean;
  alive: boolean;
  missing?: boolean;
  managed?: boolean;
  pool?: boolean;
  shared?: string;
  total: number;
  done: number;
  failed?: number;
  unfinished: number;
  running_n?: number;
  eta_ts?: number | null;
  eta_hi?: number | null;
}

export interface JobSnap {
  exec_pool?: string;
  generation?: number;
  blocked_why?: string;
  nofit_reason?: string;
  vram_floor?: number;
  id: string;
  job_id?: number;
  attempt_id?: string | null;
  pool_id?: string | null;
  lane: string;
  host?: string;
  group: string | null;
  hold: boolean;
  status: "queued" | "running" | "done" | "failed" | "unknown";
  dep_ref?: true;
  deps?: readonly (readonly [string, string, "any"?])[] | null;
  wait?: readonly (readonly [string, string])[] | null;
  progress?: readonly [number, number];
  gpu_n?: number;
  gpus?: readonly number[];
  start_ts?: number | null;
  end_ts?: number | null;
  failure_mtime?: number | null;
  dur_min?: number | null;
  eta_ts?: number | null;
  eta_hi?: number | null;
  drive_result?: ColabDriveResult | null;
}

// 签发令牌的响应可省略客户端状态。
type ClientFields = "client_commit" | "client_seen" | "client_status";
export type TokenView = Omit<MeToken, ClientFields> & Partial<Pick<MeToken, ClientFields>>;

export interface TokenAddRequest {
  name?: string;
  scopes: readonly TokenScope[];
  never_expire?: boolean;
}

export interface TokenAddResp extends TokenView {
  token: string;
  commit: string | null;
  msg: string;
}

export interface MeLangReq {
  /** 账号偏好，auto 跟随浏览器。 */
  lang: "auto" | Language;
}

/** POST /api/me/lang 的返回值，也是 GET /api/me 与页面 ME 的一部分。 */
export interface MeLangResp extends MeLangReq {
  /** 按偏好与本次请求的 Accept-Language 解析。 */
  resolved_lang: Language;
}

// 提交和轮询共享轮次。实例更换、过期及备用节点响应没有完整轮次。
interface CollectRun {
  generation: string;
  target_run: number;
  done_run: number;
  accepted?: true;
  cached?: boolean;
}
type CollectStatus =
  | (CollectRun & {state: "collecting"; collecting: true})
  | (CollectRun & {state: "done"; collecting: false; finished_at: number})
  | (CollectRun & {state: "error"; collecting: false; finished_at: number; error: string})
  | {state: "error"; collecting: false; error: string}
  | {state: "removed"; error: string};

export type AsyncCollectResp =
  | (CollectStatus & {standby?: never; error?: string})
  | {state?: never; standby?: true; error: string};

interface FleetServer {
  id: string;
  holder: string;
  label?: string | null;
  state?: string | null;
  gpus?: number;
  lease_end?: number | null;
}
export type FleetView =
  | {error: string; servers: readonly []; mine: readonly []}
  | {
      scope?: "self";
      ops?: {boot?: Readonly<Record<string, {needs_ka?: boolean}>>; auto_recover?: RecoverSummary} | null;
      servers: readonly FleetServer[];
      mine: readonly FleetServer[];
      holders: readonly {holder: string; servers: readonly string[]}[];
      interval: number;
      quota: {private: number; private_max: number; public: number; public_max: number} | null;
    };

export interface GrabTarget {
  pool: string;
  spec: string;
}

/** POST /fleet/recover/settings 按台整项替换。第 1 档固定，启用时传 1–4 个备选池。 */
export interface RecoverSettingsRequest {
  sid: string;
  enabled: boolean;
  fallback_targets?: readonly {pool: string; spec?: string}[];
  wait_s?: number; // 0–1800 的整数，默认 180
  force_ack?: boolean; // 默认 false
}

export interface RecoverPolicy {
  enabled: boolean;
  wait_s: number;
  force_ack: boolean;
  targets: readonly GrabTarget[];
}

export interface RecoverProgress {
  phase: "detecting" | "paused" | "preflight" | "submitting" | "submitted" | "restoring"
    | "uncertain" | "blocked" | "refused" | "succeeded" | "backoff" | "watching" | "upgrading";
  reason?: "lease_changed";
  remaining_s: number;
  next_check_at: number | null;
  tier: number | null;
  new_sid: string | null;
  followup_task_id: string | null;
}

export interface RecoverSummary {
  enabled: boolean;
  fault_recheck_s: number;
  server_time: number;
  progress: Readonly<Record<string, RecoverProgress>>;
}

/** GET /fleet/recover.json 与 POST /fleet/recover/settings 成功时直接返回。 */
export interface RecoverView extends RecoverSummary {
  policies: Readonly<Record<string, RecoverPolicy>>;
}

export interface GrabSettings {
  interval_s: number;
  default_wait_h: number | null;
}

export interface ColabGrabSettings {
  interval_s: number;
  default_wait_h: number | null;
}

export interface GrabTask {
  recovery?: {sid: string; tier: number; job_id: string; live_source: boolean; original_pool: string};
  parent_task_id?: string | null;
  followup_task_id?: string | null;
  id: string;
  rev: number;
  mode: "migrate" | "open";
  priority: number;
  status: string;
  sid?: string | null;
  holder?: string | null;
  source_pool?: string | null;
  targets: readonly GrabTarget[];
  matched_target?: (GrabTarget & {tier: number}) | null;
  target_pool?: string | null;
  target_spec?: string | null;
  gpus: number;
  force_ack: boolean;
  continue_upgrade: boolean;
  note?: string | null;
  expires_at?: number | null;
  updated_at?: number;
  actions?: readonly string[];
}

export interface GrabView {
  schema: number;
  rev: number;
  settings_rev: number;
  server_time: number;
  settings: GrabSettings;
  lease_owner: string | null;
  next_check_at: number | null;
  countdown_s: number | null;
  last_check: Record<string, unknown> | null;
  error_streak: number;
  summary: {waiting: number; running: number; paused: number; attention: number};
  tasks: readonly GrabTask[];
  history: readonly GrabTask[];
  pools: Readonly<Record<string, Record<string, unknown>>>;
  corrupt_error?: string;
}

export interface GrabEditRequest {
  id: string;
  rev: number;
  targets?: readonly GrabTarget[];
  target_pool?: string;
  target_spec?: string | null;
  max_wait_h?: number | null;
  priority?: number;
  force_stop?: boolean;
  continue_upgrade?: boolean;
  note?: string | null;
  interval_s?: number;
  settings_rev?: number;
}

export interface FleetMergeSource {
  id: string;
  holder: string;
  label: string;
  job: string;
  port: number;
  mine: boolean;
  gpus: number;
  state: string | null;
  work: string;
  lw: Record<string, unknown> | null;
  blocked: boolean;
  need_ack: boolean;
  acked: boolean;
  risk: string | null;
}

export interface FleetMergeItem {
  code: string;
  item: string;
  ok: boolean | null;
  note: string;
}

export interface FleetMergePreview {
  ok: boolean;
  ids: readonly string[];
  pool: string;
  private: boolean;
  spec: string;
  spec_name: string;
  spec_max_gpus: number | null;
  gpus: number;
  holder: string;
  person: string;
  job: string;
  to_me: boolean;
  mine: boolean;
  port: number | null;
  port_why: string;
  nodes: readonly string[];
  image: string;
  image_src: string;
  run_cmd: string;
  fallback_single: boolean;
  fallback_grab: boolean;
  sources: readonly FleetMergeSource[];
  need_ack_ids: readonly string[];
  unacked_ids: readonly string[];
  need_ack: boolean;
  items: readonly FleetMergeItem[];
  warnings: readonly string[];
  can_merge: boolean;
  block_reason: string | null;
  after: string;
  checked_at: number | null;
}

export interface FleetOpConn {
  sid: string;
  holder: string;
  cmd: string;
  image?: string;
  spec?: string;
  gpus?: number;
  mine?: boolean;
  reused?: boolean;
  merged_from?: readonly string[];
  target_gpus?: number;
  fallback_single_used?: boolean;
  fallback_reason?: string | null;
}

export interface FleetOp {
  kind: string;
  active: boolean;
  error?: string | null;
  server?: string | null;
  ids?: readonly string[];
  person?: string | null;
  gpus?: number | null;
  t0?: number;
  steps?: readonly {name: string; state: string; note?: string | null}[];
  fallback_single?: boolean;
  fallback_grab?: boolean;
  fallback_grab_task_id?: string | null;
  conn?: FleetOpConn | null;
}

export interface GrabEditResp {
  task: GrabTask;
  settings: GrabSettings;
  rev: number;
  settings_rev: number;
  msg: string;
  grab: GrabView;
}
