// 页面消费的 JSON 字段。工作台摘要与项目详情、worker 任务与项目任务分别建模。
// 时间戳以秒计。只读数组既可接收 JSON 数组，也可校验测试生成的字面量快照。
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

interface HostDisplay {
  id: string;
  label: string;
  pool_id?: string | null;
  pool_label?: string | null;
  caps?: HostCaps;
  unsupported?: Readonly<Record<string, string>>;
  tags?: readonly {k: string; text: string; tip?: string}[];
}

interface WorkerJob {
  other?: boolean;
  person?: string | null;
  t1?: number;
  prog_pct?: number;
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

export interface HostEntry extends HostDisplay {
  error?: string | null;
  lan_off?: boolean;
  worker_alive?: boolean | null;
  series_omitted?: boolean;
  status?: {
    t?: number;
    plan?: {lanes?: readonly {
      other?: boolean; person?: string | null; project?: string | null; end?: number; jobs?: readonly WorkerJob[];
    }[]} | null;
    running?: readonly WorkerJob[];
    external?: readonly WorkerJob[];
    waiting?: readonly (WorkerJob & {state?: string; why?: string})[];
  } | null;
}

export interface PoolNamedUserStat {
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

export type PoolUserStat = PoolNamedUserStat | {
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
  crank?: number;
  crank_n?: number;
}

export interface PoolItem {
  id: string;
  host_id: string;
  label: string;
  exclusive: boolean;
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
  next_free_ts?: number | null;
  util_24h?: number | null;
  util_24h_cov?: number;
  running: number;
  queued: number;
  queue?: {
    lists: number;
    claims: Readonly<Record<string, number>>;
    backlog: number;
    queued_total?: number;
    aid?: {n: number; rows: number};
    items?: readonly Record<string, unknown>[];
    items_total?: number;
    items_truncated?: boolean;
  };
}

export interface PoolSnap {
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
  range: "24h" | "7d";
  generated: number | null;
  start: number;
  end: number;
  bucket_s: number;
  ts: readonly number[];
  hosts_total: number;
  covered_buckets: number;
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

export interface OverviewSnap {
  generated: number;
  disk?: {by_person?: readonly {name: string; b: number}[]; [key: string]: unknown} | null;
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
    lanes: readonly Pick<LaneSnap, "host" | "label" | "queue">[];
    totals?: ProjectTotals;
  }[];
  archived?: readonly ArchivedProject[];
  sched?: SchedSnap | null;
  colors: Readonly<Record<string, string>>;
  notices: readonly string[];
  regs: readonly {host: string; queues: readonly {project?: string | null}[] | null}[];
  lan: {ok: boolean; since: number | null};
  fleet: FleetView | null;
  pool?: PoolSnap | null;
  reports_summary?: {pending: number; total: number};
}

export interface ProjectSnap {
  schema: number;
  id: string;
  title: string;
  generated: number;
  refresh: number;
  interval: number;
  hosts: readonly (HostDisplay & {ok: boolean; error?: string | null; pool?: boolean})[];
  lanes: readonly LaneSnap[];
  jobs: readonly JobSnap[];
  groups: readonly {id: string; label: string; total: number; done: number; running: number; queued: number; failed: number}[];
  alerts: readonly {key: string; to: string; msg: string; page?: string}[];
  totals?: ProjectTotals;
  thresholds: {stale_s: number};
}

export interface LaneSnap {
  id: string;
  host: string;
  label: string;
  type: "gpu_queue" | "ephemeral";
  queue?: string | null;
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
  id: string;
  lane: string;
  host?: string;
  group: string | null;
  hold: boolean;
  status: "queued" | "running" | "done" | "failed";
  progress?: readonly [number, number];
  gpu_n?: number;
  gpus?: readonly number[];
  start_ts?: number | null;
  end_ts?: number | null;
  dur_min?: number | null;
  eta_ts?: number | null;
  eta_hi?: number | null;
}

export type TokenScope = "read" | "project" | "deploy" | "backup" | "reports" | "admin";

export interface TokenView {
  id: string;
  name: string;
  scopes: readonly TokenScope[];
  t: number;
  seen: number | null;
  until: number | null;
  client_commit?: string | null;
  client_seen?: number | null;
  client_status?: string | null;
}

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

export interface MeResp {
  name: string;
  role: "admin" | "user";
  role_name: string;
  via: "session" | "token";
  entry: "lan" | "public";
  entry_name: string;
  scopes: readonly TokenScope[];
  admin: boolean;
  ops: boolean;
  write: boolean;
  account: boolean;
  own?: readonly string[];
  hosts?: readonly string[];
  pools: readonly string[];
  pool_member: boolean;
  avatar_v: string | null;
  ssh_setup: boolean;
  fleet_person: string | null;
  commit: string | null;
  started: number | null;
  tokens?: readonly TokenView[];
  token_scopes?: readonly TokenScope[];
  scope_info?: Readonly<Record<string, readonly [string, string]>>;
  push_configured?: boolean;
  push?: {
    set: boolean;
    target?: string;
    kind?: "bark" | "ntfy";
    server?: string;
    encrypted?: boolean;
    token?: boolean;
    mute?: readonly string[];
    cats?: readonly {id: string; label: string; desc: string; configurable?: boolean; admin?: boolean}[];
    session?: Record<string, unknown>;
    session_status?: Record<string, unknown>;
    session_quota?: Record<string, unknown>;
    error?: string;
  };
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
      ops?: {boot?: Readonly<Record<string, {needs_ka?: boolean}>>} | null;
      servers: readonly FleetServer[];
      mine: readonly FleetServer[];
      holders: readonly {holder: string; servers: readonly string[]}[];
      interval: number;
      quota: {private: number; private_max: number; public: number; public_max: number} | null;
    };

export interface RecordsResp {
  rows: readonly {t: number; kind: string; msg: string; host?: string | null; project?: string | null}[];
  more: boolean;
  view: "all" | "key" | "alerts" | "ops";
  cats: Readonly<Record<string, number>> | null;
  views: Readonly<Record<string, number>> | null;
  since?: number;
}

export interface GrabTarget {
  pool: string;
  spec: string;
}

export interface GrabSettings {
  min_min: number;
  max_min: number;
  default_wait_h: number | null;
}

export interface GrabTask {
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
  min_min?: number;
  max_min?: number;
  settings_rev?: number;
}

export interface GrabEditResp {
  task: GrabTask;
  settings: GrabSettings;
  rev: number;
  settings_rev: number;
  msg: string;
  grab: GrabView;
}
