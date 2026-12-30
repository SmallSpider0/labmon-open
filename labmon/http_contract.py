"""看板 HTTP 契约。只在请求入口解析查询，响应形状供离线生成和测试核对。"""
import math
from dataclasses import dataclass
from types import UnionType
from typing import Annotated, Literal, Never, NotRequired, TypedDict, cast, get_args
from urllib.parse import parse_qs, urlsplit

# 本模块不依赖业务模块。生成时逐项与记录、账号、推送和语言模块核对。
RecordView = Literal["key", "alerts", "ops", "report", "all"]
ReportStatus = Literal["accepted", "fixed", "deployed", "closed", "duplicate", "out_of_scope", "wontfix", "need_info"]
ReportKind = Literal["bug", "friction", "idea"]
NotifyKind = Literal["notify", "session_notify"]
NotifyResult = Literal["sent", "suppressed", "failed"]
Severity = Literal["info", "warn", "urgent"]
Channel = Literal["bark", "ntfy"]
TokenScope = Literal["read", "project", "deploy", "backup", "reports", "admin"]
Language = Literal["zh-CN", "en"]
Role = Literal["admin", "user"]
Entry = Literal["lan", "public"]
RECORD_VIEWS = get_args(RecordView)
DEFAULT_LIMIT = 200
MAX_LIMIT = 1000
MAX_DAYS = 365
_SWITCH = "去首尾空白，忽略大小写，1 或 true 开启，0、false 或空白关闭。"


class ScopeParams(TypedDict, total=False):
    scope: Annotated[str, "仅管理员可用 all 查看全景。"]


class RecordsParams(ScopeParams, total=False):
    view: Annotated[RecordView, "缺省用 key，指定 cat 时用 all，cat=report 时用 report。"]
    cat: Annotated[str, "事件分类。"]
    host: Annotated[str, "主机标识。"]
    project: Annotated[str, "项目标识，去首尾空白。"]
    who: Annotated[str, "相关人物。"]
    q: Annotated[str, "按空白分词，全部匹配，忽略大小写。"]
    to: Annotated[str, "通知收件人，忽略大小写。"]
    ncat: Annotated[str, "推送类别。"]
    nres: Annotated[str, "推送结果。"]
    pending: Annotated[str, "只看待处理报告。" + _SWITCH]
    limit: Annotated[int, f"超过 {MAX_LIMIT} 时截断，0 返回空列表。", {"minimum": 0, "default": DEFAULT_LIMIT}]
    before: Annotated[float, "严格早于该有限时间戳。"]
    since: Annotated[float, "从该有限时间戳起，优先于 days。", {"minimum": 0}]
    days: Annotated[float, "按当前整分钟回溯，须为有限数，同时给出 since 仍校验。", {"exclusiveMinimum": 0, "maximum": MAX_DAYS}]
    cats: Annotated[str, "任意非空值（含 0）开启计数。"]
    cats_only: Annotated[str, "只返回计数，仍校验分页和筛选参数。" + _SWITCH]


class MeParams(TypedDict, total=False):
    primary: Annotated[str, "唯一非空值为 1 时要求主节点，备用节点返回 409。"]


@dataclass(frozen=True)
class RecordsQuery:
    view: RecordView
    cat: str | None
    host: str | None
    project: str | None
    who: str | None
    q: str | None
    scope: str
    to: str | None
    ncat: str | None
    nres: str | None
    pending: bool
    limit: int
    before: float | None
    since: float
    since_key: tuple
    cats: bool
    cats_only: bool


def parse_records_query(path: str, now: float) -> RecordsQuery:
    """传入请求路径和当前秒数。作用域仍由分派入口统一应用。"""
    q = {k: v[0] for k, v in parse_qs(urlsplit(path).query).items()}

    def switch(key: str) -> bool:
        raw = q.get(key, "").strip().lower()
        if raw not in ("", "0", "1", "true", "false"):
            raise ValueError(f"{key} 只能是 1 或 0")
        return raw in ("1", "true")

    try:
        limit = min(int(q.get("limit", DEFAULT_LIMIT)), MAX_LIMIT)
        before = float(q["before"]) if "before" in q else None
        since = float(q["since"]) if "since" in q else None
        days = float(q["days"]) if "days" in q else None
    except ValueError:
        raise ValueError("limit、before、since、days 要写数字") from None
    if limit < 0:
        raise ValueError("limit 不能为负数")
    if any(x is not None and not math.isfinite(x) for x in (before, since, days)):
        raise ValueError("before、since、days 要写有限数字")
    if since is not None and since < 0:
        raise ValueError("since 不能为负数")
    if days is not None and not 0 < days <= MAX_DAYS:
        raise ValueError(f"days 要在 0 到 {MAX_DAYS} 之间")
    cat = q.get("cat")
    view = q.get("view") or ("report" if cat == "report" else "all" if cat else "key")
    if view not in RECORD_VIEWS:
        raise ValueError(f"view 只能是 {'、'.join(RECORD_VIEWS)}")
    if since is not None:
        key: tuple = ("s", since)
    elif days is not None:
        minute = int(now) // 60 * 60
        since, key = max(0.0, minute - days * 86400), ("d", days, minute)
    else:
        since, key = 0.0, ("all",)
    return RecordsQuery(
        view=cast(RecordView, view), cat=cat, host=q.get("host"), project=q.get("project", "").strip() or None,
        who=q.get("who"), q=q.get("q"), scope=q.get("scope", "default"), to=q.get("to"), ncat=q.get("ncat"),
        nres=q.get("nres"), pending=switch("pending"), limit=limit, before=before, since=since,
        since_key=key, cats="cats" in q, cats_only=switch("cats_only"),
    )


class _Event(TypedDict):
    t: float
    msg: str


class _Details(TypedDict):
    host: NotRequired[str | None]
    hosts: NotRequired[list[str]]
    project: NotRequired[str | None]
    who: NotRequired[str | None]
    detail: NotRequired[str]


class RecordBase(_Event, _Details):
    kind: str


class GeneralRecord(_Event, _Details):
    # 允许新增 worker 事件。已定型的事件只走各自分支。
    kind: Annotated[str, "通用事件", {"not": {"enum": ["report", *get_args(NotifyKind)]}}]


class ReportTriage(TypedDict):
    status: ReportStatus
    by: str
    t: float
    note: NotRequired[str]
    issue: NotRequired[int]


class ReportRecord(_Event, _Details):
    kind: Literal["report"]
    report_id: str
    reporter: str
    report_kind: NotRequired[ReportKind]
    occurred: NotRequired[float]
    triage: NotRequired[ReportTriage]


class NotifyReceipt(_Event):
    """普通用户仅收到投递回执，历史记录可能缺少规范的投递结果。"""
    kind: NotifyKind
    to: str
    category: NotRequired[str]
    result: NotRequired[NotifyResult]
    reason_code: NotRequired[str]
    reason_cat: NotRequired[str]
    channel: NotRequired[Channel]
    severity: NotRequired[Severity]
    count: NotRequired[int]


class NotifyRecord(NotifyReceipt, _Details):
    """管理员可见审计详情，个人回执仅含 NotifyReceipt 字段。"""
    nid: NotRequired[str]
    sent: NotRequired[bool]
    suppressed: NotRequired[bool]
    code: NotRequired[str]
    reason: NotRequired[str]
    error: NotRequired[str]
    title: NotRequired[str]


RecordRow = GeneralRecord | ReportRecord | NotifyRecord
RecordCounts = dict[str, int]


class RecordList(TypedDict):
    view: RecordView
    rows: list[RecordRow]
    more: bool
    cats: RecordCounts | None
    views: RecordCounts | None
    since: NotRequired[float]


class RecordFacets(TypedDict):
    view: RecordView
    cats: RecordCounts
    views: RecordCounts
    since: NotRequired[float]
    rows: NotRequired[Never]
    more: NotRequired[Never]


RecordsResp = RecordList | RecordFacets


class BoardUrls(TypedDict):
    lan: str | None
    public: str | None
    public_exact: bool


class PoolInfo(TypedDict):
    host_id: str
    label: str
    user_root: str | None


class SshHost(TypedDict):
    id: str
    label: str
    short: NotRequired[str]
    ssh: str
    port: int
    pool: str | None
    tier: int
    tag: str


class SessionView(TypedDict):
    id: str
    t: float
    seen: float
    until: float
    entry: Entry
    entry_name: str
    ua: str
    this: bool


class MeToken(TypedDict):
    id: str
    name: str
    scopes: list[TokenScope]
    t: float
    seen: float | None
    until: float | None
    client_commit: str | None
    client_seen: float | None
    client_status: str | None


class PushTarget(TypedDict):
    kind: Channel
    server: str
    key_preview: str
    topic_preview: str
    encrypted: bool
    has_token: bool


class PushCategory(TypedDict):
    id: str
    label: str
    desc: str


class PushView(TypedDict):
    set: bool
    target: NotRequired[str]
    target_meta: NotRequired[PushTarget]
    kind: NotRequired[Channel]
    server: NotRequired[str]
    encrypted: NotRequired[bool]
    token: NotRequired[bool]
    mute: list[str]
    escalate_push: bool
    include_info: bool
    dnd_enabled: bool
    dnd_start: str
    dnd_end: str
    dnd_active: bool
    cats: list[PushCategory]
    error: NotRequired[str]


class ColabState(TypedDict):
    """个人额度状态由既有构造器投影，内部字段未冻结。"""


class MeResp(TypedDict):
    name: str
    role_name: str
    entry_name: str
    role: Role
    via: Literal["session", "token"]
    entry: Entry
    scopes: list[TokenScope]
    admin: bool
    ops: bool
    write: bool
    account: bool
    maintenance_retry: bool
    ssh_setup: bool
    pool_member: bool
    push_configured: bool
    has_ca: bool
    lang: Literal["auto", "zh-CN", "en"]
    resolved_lang: Language
    detected_lang: Language | None
    avatar_v: str | None
    fleet_person: str | None
    commit: str | None
    drive_auth_at: float | None
    started: float | None
    pools: list[str]
    pool_info: list[PoolInfo]
    ssh_hosts: list[SshHost]
    colab: ColabState
    ephemeral_urls: list[str]
    board_urls: BoardUrls
    own: NotRequired[list[str]]
    hosts: NotRequired[list[str]]
    fleet_person_error: NotRequired[str | None]
    sessions: NotRequired[list[SessionView]]
    tokens: NotRequired[list[MeToken]]
    token_scopes: NotRequired[list[TokenScope]]
    scope_info: NotRequired[dict[str, tuple[str, str]]]
    push: NotRequired[PushView]
    skill_changes: NotRequired[list[str]]


# 每组恰好命中一个分支。分支列出的字段必须存在，同组另一分支的字段必须缺失。
ME_BRANCHES = (
    (({"role": "admin", "admin": True}, ("fleet_person_error",)),
     ({"role": "user", "admin": False}, ("own", "hosts"))),
    (({"via": "session", "account": True}, ("sessions", "tokens", "token_scopes", "scope_info", "push")),
     ({"via": "token", "account": False}, ())),
)


class ReportsSummary(TypedDict):
    pending: int
    total: int


_REPORT_TEXT = r"^(?![\s\S]*[\u0000-\u001f\ud800-\udfff])"
_REPORT_ID = Annotated[str, "去首尾空白前最多 80 字，不能全为空白。",
                       {"minLength": 1, "maxLength": 80, "pattern": _REPORT_TEXT, "not": {"pattern": r"^\s*$"}}]
_BATCH_ID = Annotated[str, "不能含空字符，去首尾空白后为 1 到 80 字。",
                      {"pattern": r"^(?![\s\S]*\u0000)\s*\S(?:[\s\S]{0,78}\S)?\s*$"}]
_RETURNED_ID = Annotated[str, "已去首尾空白的报告编号。",
                         {"minLength": 1, "maxLength": 80, "pattern": r"^(?![\s\S]*\u0000)\S(?:[\s\S]*\S)?$"}]


class _TriageFields(TypedDict):
    status: ReportStatus
    note: NotRequired[Annotated[str | None, "空串或 null 表示无说明，非空时不能全为空白。",
                                {"maxLength": 200, "pattern": _REPORT_TEXT, "not": {"type": "string", "pattern": r"^\s+$"}}]]
    issue: NotRequired[Annotated[int | None, "关联单号，须用整数写法。", {"minimum": 1, "maximum": 10**7}]]


class ReportTriageSingle(_TriageFields):
    report_id: _REPORT_ID
    report_ids: NotRequired[None]


class ReportTriageBatch(_TriageFields):
    report_ids: Annotated[list[_BATCH_ID], "优先于 report_id，按去重前的数量校验。", {"minItems": 1}]


ReportTriageReq = ReportTriageSingle | ReportTriageBatch


class ReportTriageResp(TypedDict):
    rc: Literal[0]
    out: str
    report_id: _RETURNED_ID
    report_ids: Annotated[list[_RETURNED_ID], "按首次出现顺序去重，首项为 report_id。", {"minItems": 1, "uniqueItems": True}]
    triage: ReportTriage
    reports_summary: ReportsSummary


class OverviewAccess(TypedDict):
    own: list[str]
    hosts: list[str]
    pools: list[str]


class OverviewSnap(TypedDict):
    """记录页和首屏所需的部分投影，旧快照可能缺事件字典。"""
    generated: float
    event_kinds: NotRequired[dict[str, tuple[str, str, str]]]
    event_cats: NotRequired[list[tuple[str, str]]]
    reports_summary: ReportsSummary
    access: NotRequired[OverviewAccess]


class ApiError(TypedDict):
    error: str


class ClientOutdated(ApiError):
    reason: Literal["client_outdated"]
    minimum: str
    commit: str | None


class Standby(ApiError):
    standby: Literal[True]


class MissingSnapshot(TypedDict):
    """总览快照尚未生成。"""


OverviewUnavailable = ApiError | MissingSnapshot
OPEN_OBJECTS = (RecordBase, GeneralRecord, ReportRecord, NotifyRecord, ColabState, OverviewSnap, ReportTriageSingle, ReportTriageBatch)
ALIASES = {
    "RecordView": RecordView, "ReportStatus": ReportStatus, "ReportKind": ReportKind,
    "NotifyKind": NotifyKind, "NotifyResult": NotifyResult, "Severity": Severity, "Channel": Channel,
    "RecordRow": RecordRow, "RecordCounts": RecordCounts, "RecordsResp": RecordsResp,
    "TokenScope": TokenScope, "Language": Language, "Role": Role, "Entry": Entry,
    "OverviewUnavailable": OverviewUnavailable, "ReportTriageReq": ReportTriageReq,
}


@dataclass(frozen=True)
class Operation:
    path: str
    handler: str
    params: type | UnionType
    response: object
    errors: tuple[tuple[int, object], ...]
    description: str
    coverage: Literal["full", "projection"] = "full"
    cached: bool = False
    method: str = "GET"
    scope: str = "read"
    admin: bool = False
    lan: bool = False
    own: str | None = None
    ops: bool = False


_AUTH = ((401, ApiError), (403, ApiError))
OPERATIONS = (
    Operation("/records.json", "_get_records_json", RecordsParams, RecordsResp,
              ((400, ApiError), *_AUTH, (426, ClientOutdated), (503, ApiError)),
              "记录倒序列表或纯计数。丢弃空值后取首值。views 统计各视图，cats 统计当前视图的分类。分页、分类和列表子筛选不改变计数。", cached=True),
    Operation("/api/me", "_get_api_me", MeParams, MeResp, (*_AUTH, (409, Standby)),
              "当前身份、权限和入口。个人 Colab 状态为开放对象。"),
    Operation("/overview.json", "_get_overview_json", ScopeParams, OverviewSnap,
              (*_AUTH, (426, ClientOutdated), (503, OverviewUnavailable)),
              "首屏和记录页的部分投影。仅普通用户有 access。", coverage="projection", cached=True),
    Operation("/api/report/triage", "_api_report_triage", ReportTriageReq, ReportTriageResp,
              ((400, ApiError), *_AUTH, (404, ApiError), (409, Standby | ApiError), (415, ApiError), (426, ClientOutdated)),
              "管理员在主节点标记报告处置状态。任一编号不存在时整批不写入。", method="POST", scope="reports", admin=True),
)
