"""供给端本机 Google Drive 目录绑定及纯 Python OAuth 非交互体检（#1239）。"""
from __future__ import annotations

import argparse
import json
import re

from . import colab_drive as CD
from . import colab_drive_sync as DS
from . import drive_oauth as DO
from . import util
from .colab_pool.sharing import capabilities
from .state import load_json, load_json_strict, write_atomic

_HINT = {
    "ready": "Google Drive 共享与全自动同步已就绪",
    "oauth_client_missing": (
        "未配置 Google Drive 桌面 OAuth 客户端；管理员可在看板 #/colab 顶部配置一次供全组免配使用，"
        "个人自建请运行 `labmon colab drive-login --client-file <下载的JSON路径>`"
    ),
    "login_required": "本机尚未登录 Google Drive，请运行 `labmon colab drive-login` 完成授权",
    "token_expired": DO.INVALID_GRANT_GUIDE,
    "scope_unknown": "未取得实际授权范围，请运行 `labmon colab drive-login` 重新授权",
    "scope_insufficient": "需要完整 Drive 读写权限（Drive-only），请运行 `labmon colab drive-login` 并勾选权限",
    "binding_conflict": "目录或账号绑定有变化，请核对原目录",
    "policy": "请检查目录创建与共享权限",
    "network": "网络暂时不可用，请稍后重试",
    "rate_limit": "请求过于频繁，请稍后重试",
}


def config_path(pid):
    from .colab_host import default_host_token_path
    return default_host_token_path(pid).with_suffix(".json")


def scan_binding(root):
    """手工 sync 只有根名。仅在本机池配置唯一匹配时交给配额入口复核身份和目录。"""
    from .colab_pool.ownership import is_colab_pool_id
    matches = []
    for path in config_path("").parent.glob("*.json"):
        cfg = load_json(path, {})
        if (isinstance(cfg, dict) and cfg.get("schema") == 2 and cfg.get("backend") == "drive_oauth"
                and is_colab_pool_id(cfg.get("pool_id")) and path == config_path(cfg["pool_id"])
                and cfg.get("pool_root") == root):
            matches.append(cfg)
    return matches[0] if len(matches) == 1 else None


_POLICY_REASONS = frozenset({
    "domainpolicy",
    "sharingoutofdomainnotallowed",
    "sharingoutsidedomainnotallowed",
    "cannotshareexternally",
    "externalsharingdisabled",
    "domainpolicyrestriction",
})
_POLICY_MARKERS = (
    "domain policy",
    "domainpolicy",
    "sharingoutofdomainnotallowed",
    "sharingoutsidedomainnotallowed",
    "cannotshareexternally",
    "externalsharingdisabled",
    "outside your organization",
    "outside the organization",
)
_NON_GOOGLE_REASONS = frozenset({
    "cannotsharewithnongoogleaccount",
    "invalidsharingrequest",
    "invalidemail",
    "emailaddressnotfound",
})
_NON_GOOGLE_MARKERS = (
    "no google account",
    "does not have a google account",
    "not associated with a google account",
    "not a valid google account",
    "non-google account",
    "cannot share with non-google",
    "cannot share with this email",
    "sendnotificationemail",
    "notify people",
)


def _classify_http_4xx(status, text):
    """区分 Drive 共享 HTTP 400/403 中的组织策略限制（policy）与非 Google 账号/无效邮箱（recipient_invalid）。"""
    low = (text or "").lower()
    reasons = {m.group(1) for m in re.finditer(r'"reason"\s*:\s*"([a-z0-9_]+)"', low)}
    if (reasons & _POLICY_REASONS) or any(k in low for k in _POLICY_MARKERS):
        return "policy"
    if (reasons & _NON_GOOGLE_REASONS) or any(k in low for k in _NON_GOOGLE_MARKERS):
        return "recipient_invalid"
    return "policy" if status == 403 else "recipient_invalid"


def classify(exc):
    if isinstance(exc, DO.DriveOAuthError):
        if exc.code in _HINT:
            return exc.code
        return str(exc) if str(exc) in _HINT else "login_required"
    if isinstance(exc, DS.DriveSyncError):
        if exc.kind == "timeout":
            return "network"
        if exc.kind in ("binding_conflict", "permission_conflict", "rate_limit", "network"):
            return exc.kind
        if exc.status == 401:
            return "login_required"
        if exc.status in (400, 403):
            return _classify_http_4xx(exc.status, str(exc))
        if exc.status == 404:
            return "binding_conflict"
    return "unknown"


def _fail(code):
    raise CD.DriveAuthError(code, code=code)


class _SetupClient(DS.DriveV3Client):
    """体检后长期复用，后续权限操作和 401 重试只能使用同一次登录。"""

    def __init__(self, provider, auth):
        self.provider = provider
        self.login = provider.managed_login(auth["access_token"])
        super().__init__(
            auth["access_token"], auth["root_folder_id"], auth["team_drive"],
            token_provider=provider.make_token_provider(), timeout=10, strict_paths=True,
            sleep=provider._sleep, opener=provider._opener or CD._LocalDriveOpener(provider),
        )

    def _current_token(self):
        with self._token_lock:
            token = self._token_provider(False)
            if self.provider.managed_login(token) != self.login:
                _fail("binding_conflict")
            self.access_token = token
            self._seen_tokens.add(token)
            return token


class DriveSetup:
    def __init__(self, pid, *, root=None, provider=None, previous=None):
        self.pid = pid
        self.path = config_path(pid)
        self.root = root
        self.provider = provider
        self.runtime = None
        self.client = None
        self.folder_id = ""
        self.users_id = ""
        self.public = {}
        self.report = self._initial_report(previous or {})

    def _initial_report(self, previous):
        # 仅沿用上次体检的心跳字段，客户端与目录操作仍等首轮真实体检。
        cached = capabilities(previous)
        pending = dict(drive_share_protocol=1, drive_setup_code="pending")
        if not cached["drive_sync_ready"] or not cached["drive_checked_at"]:
            return capabilities(pending)
        cfg = load_json(self.path, {})
        if (not isinstance(cfg, dict) or cfg.get("schema") != 2 or cfg.get("backend") != "drive_oauth"
                or cfg.get("pool_id") != self.pid or (self.root and self.root != cfg.get("pool_root"))
                or not all(cfg.get(k) for k in ("pool_root", "root_folder_id", "users_id", "owner_id", "identity"))):
            return capabilities(pending)
        token = DO.load_local_token(self.provider.token_path if self.provider else None)
        if not token or not str(token.get("refresh_token") or "").strip():
            pending["drive_setup_code"] = "login_required"
        elif not CD.DriveAuthProvider.managed_scopes(str(token.get("scope") or "")):
            pending["drive_setup_code"] = "scope_insufficient" if token.get("scope") else "scope_unknown"
        elif cfg.get("login_id") == DO.login_identity(token).hex():
            return cached
        return capabilities(pending)

    def probe(self, *, publish=True):
        self.public = {}
        report = dict(drive_share_protocol=1, drive_scope_level="none", drive_share_ready=False,
                      drive_public_protocol=1, drive_public_ready=False)
        try:
            cfg = load_json_strict(self.path, {})
            if not isinstance(cfg, dict) or cfg.get("pool_id", self.pid) != self.pid:
                _fail("binding_conflict")
            root = self.root or cfg.get("pool_root") or "labmon_pool"
            provider = self.provider or CD.DriveAuthProvider()
            auth = provider.checked_auth()
            report["drive_scope_level"] = provider.scope_level
            if not provider.granted_scopes:
                _fail("scope_unknown")
            client = _SetupClient(provider, auth)
            info = client._request_json("GET", DS.DRIVE_API_BASE + "/about?fields=user(permissionId)")
            # 仅在本机校验原登录身份，不把 Google 账号标识送上看板。
            identity = CD.drive_identity(info)
            if not identity or cfg.get("identity", identity) != identity:
                _fail("binding_conflict")
            folder = client.root_id
            bound = cfg.get("users_id", "")
            segments = DS.strip_remote_prefix(root)
            if not DS.scan_pool_root("/".join(segments), bound=True):
                _fail("binding_conflict")
            for segment in segments:
                folder = client.strict_folder(folder, segment, create=not bound)
            if cfg.get("root_folder_id", folder) != folder:
                _fail("binding_conflict")
            if not client.get_folder_capabilities(folder)["capabilities"].get("canAddChildren"):
                _fail("policy")
            users = client.strict_folder(folder, "users", bound=bound)
            caps = client.get_folder_capabilities(users)["capabilities"]
            if not caps.get("canShare") or not caps.get("canAddChildren"):
                _fail("policy")
            client.list_permissions(users)
            owner = self.pid.split(":", 1)[1]
            owner_id = client.strict_folder(users, owner, bound=cfg.get("owner_id", ""))
            config = dict(
                owner_id=owner_id,
                schema=2,
                pool_id=self.pid,
                backend="drive_oauth",
                quota_project="",
                pool_root=root,
                root_folder_id=folder,
                users_id=users,
                identity=identity,
                login_id=client.login.hex(),
            )
            # 体检失败也要保留上次绑定，避免下一次把替换目录当作首次初始化。
            config.update({k: cfg[k] for k in ("shared_id", "shared_category_ids") if k in cfg})
            try:
                binding = DS.bind_public(client, folder, config, setup=True)
                config.update(binding)
                if not client.get_folder_capabilities(binding["shared_id"])["capabilities"].get("canShare"):
                    _fail("policy")
                client.check_reader(client.list_permissions(binding["shared_id"]), None)
                self.public = binding
                report.update(drive_public_ready=True, drive_public_code="ready")
            except Exception as exc:
                report["drive_public_code"] = classify(exc)
            client._current_token()
            if config != cfg:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                write_atomic(self.path, json.dumps(config, ensure_ascii=False), mode=0o600)
            self.client, self.users_id, self.folder_id = client, users, folder
            self.runtime = (provider, config)
            report.update(
                drive_setup_code="ready",
                drive_share_ready=True,
                sync_protocol=1,
                drive_sync_ready=auth["expires_at"] - provider._clock() <= 3700,
            )
        except Exception as exc:
            self.public = {}
            self.client = self.runtime = None
            report["drive_public_ready"] = False
            report["drive_setup_code"] = classify(exc)
        report["drive_checked_at"] = round(util.now())
        if publish:
            self.report = capabilities(report)
        return report

    def execute(self, op, payload, state, oid):
        """记录首次尝试写入的目录，重启后同一操作可认领已经成功的写入。"""
        ack = dict(op=op, op_id=oid, generation=payload.get("generation"), binding_id=payload.get("binding_id"), ok=False)
        client = self.client
        if not client:
            return dict(ack, error_code="setup_required")
        started = state.drive_attempt(oid) or (payload.get("folder_id") if payload.get("previous_attempt") else "")
        try:
            from .users import normalize_google_email
            user = DS.validate_ident(payload["user"])
            email = normalize_google_email(payload["google_email"], check_typo=False)
            if not email or op not in ("drive_grant", "drive_revoke") or payload.get("scope", "personal") not in ("personal", "public"):
                _fail("policy")
            grant = op == "drive_grant"
            public = payload.get("scope", "personal") == "public"
            role = "reader" if public else "writer"
            parent_id, name = (self.folder_id, "shared") if public else (self.users_id, user)
            if public:
                if grant and (not self.public or payload.get("folder_id") != self.public["shared_id"]):
                    _fail("setup_required")
                if grant:
                    DS.bind_public(client, parent_id, self.public)
                    for fid in [parent_id, *self.public["shared_category_ids"].values()]:
                        client.check_reader(client.list_permissions(fid), email)
            else:
                parent = client.get_folder_capabilities(self.users_id)
                if parent.get("parents") != [self.folder_id] or parent.get("name") != "users":
                    _fail("binding_conflict")
            perm = payload.get("permission_id")
            if not grant:
                # 个人盘可能省略继承标志，核对父目录上的直接用户授权。
                if any(p.get("type") == "user" and (p.get("id") == perm or
                       (p.get("emailAddress") or "").casefold() == email.casefold())
                       for p in client.list_permissions(parent_id)):
                    raise DS.DriveSyncError("父目录存在同一访问来源", kind="permission_conflict")
                if not payload.get("folder_id"):
                    _fail("binding_conflict")
            bound = payload.get("folder_id") or started
            active_id = client.strict_folder(
                parent_id,
                name,
                bound=bound,
                fresh=payload.get("fresh_only") and not started,
                create=grant and not public and not payload.get("reconcile_only"),
                allow_missing_bound=not grant,
            )
            if not grant and not active_id:
                # 无同名项时只认原 ID。回收站目录仍须撤权，只有原目录本身的 404 可直接确认。
                fid = bound
                try:
                    meta = client.get_folder_capabilities(fid, require_trashed=True)
                except DS.DriveSyncError as exc:
                    if exc.status != 404:
                        raise
                    return dict(ack, ok=True, folder_id=fid, permission_id=perm)
            else:
                fid = active_id
                meta = client.get_folder_capabilities(fid)
            if meta.get("parents") != [parent_id] or meta.get("name") != name or not meta["capabilities"].get("canShare"):
                _fail("binding_conflict")
            from .colab_pool.drive_plan import web_link
            ack.update(folder_id=fid, webViewLink=web_link(fid))
            if grant:
                ack.update(client.ensure_user_permission(
                    fid,
                    email,
                    role=role, started=bool(started),
                    before_create=lambda: state.drive_attempt(oid, fid),
                    reconcile_only=payload.get("reconcile_only"),
                ))
            else:
                ack.update(permission_id=perm, **client.remove_user_permission(
                    fid, perm, email=email, role=role, managed=payload.get("managed_permission") is True,
                ))
            ack["ok"] = True
        except Exception as exc:
            ack["error_code"] = classify(exc)
            if state.drive_attempt(oid) and ack["error_code"] not in ("recipient_invalid", "policy"):
                ack["uncertain"] = True
        return ack


def setup_cli(argv):
    from . import colabpool
    parser = argparse.ArgumentParser(
        prog="labmon colab drive-setup",
        description="校验本机纯 Python Drive OAuth 授权并体检池目录共享与自动同步",
    )
    parser.add_argument("--pool", required=True)
    parser.add_argument("--pool-root")
    parser.add_argument("--json", action="store_true")
    a = parser.parse_args(argv)
    try:
        pid = colabpool.canonical_pool_id(a.pool)
    except colabpool.ColabPoolError:
        parser.error("请指定合法的 Colab 池")
    setup = DriveSetup(pid, root=a.pool_root)
    report = setup.probe()
    code = report["drive_setup_code"]
    report["message"] = _HINT.get(code, "请检查 Google Drive OAuth 配置后重新体检")
    if code == "ready" and not report.get("drive_public_ready"):
        report["message"] = "个人目录已就绪。公共区不可用，请核对 shared 及分类目录的绑定和权限"
    if code in ("login_required", "token_expired", "scope_unknown", "scope_insufficient"):
        report["command"] = "labmon colab drive-login"
    elif code == "oauth_client_missing":
        report["command"] = "labmon colab drive-login --client-file <下载的JSON路径>"
    if a.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(report["message"], report["drive_scope_level"])
        if report.get("command"):
            print(report["command"])
    return 0 if report["drive_share_ready"] else (2 if code == "unknown" else 1)
