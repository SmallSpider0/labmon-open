"""供给端本机 Drive 配额项目发现、目录绑定及非交互体检。"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
import urllib.parse

from . import colab_drive as CD
from . import colab_drive_sync as DS
from . import util
from .colab_pool.sharing import capabilities
from .state import load_json_strict, write_atomic

_USAGE = "https://serviceusage.googleapis.com/v1/"
_SEARCH = "https://cloudresourcemanager.googleapis.com/v3/projects:search"
_CREATE = "https://console.cloud.google.com/projectcreate"
_ENABLE = "https://console.cloud.google.com/apis/library/drive.googleapis.com"
_PROJECT = re.compile(r"[a-zA-Z0-9][-a-zA-Z0-9.]{0,127}")
_HINT = {
    "ready": "Drive 已就绪",
    "login_required": "请在供给端重新执行 colab login，或指定 --auth adc",
    "dependencies_missing": "请检查 google-colab-cli 安装环境",
    "scope_unknown": "未取得实际授权范围，请重新授权或指定自建 OAuth 客户端的远端",
    "scope_insufficient": "请授予 drive.file 或完整 Drive 写权限",
    "no_project": "请创建项目并启用 Drive API",
    "api_disabled": "请为指定项目启用 Drive API，确认后可加 --project 项目ID --enable",
    "enable_pending": "正在启用 Drive API，请稍后复检",
    "project_denied": "无法枚举或检查项目，请用 --project 指定可用项目",
    "quota_denied": "请确认配额项目允许当前账号使用 Drive API",
    "scan_incomplete": "本轮未扫描完，请指定项目或重试",
    "binding_conflict": "目录或账号绑定有变化，请核对原目录",
    "policy": "请检查目录创建与共享权限",
    "network": "网络暂时不可用，请稍后重试",
    "rate_limit": "请求过于频繁，请稍后重试",
}


def config_path(pid):
    from .colab_host import default_host_token_path
    return default_host_token_path(pid).with_suffix(".json")


def classify(exc):
    if isinstance(exc, CD.DriveAuthError):
        return str(exc) if str(exc) in _HINT else "login_required"
    if isinstance(exc, DS.DriveSyncError):
        if exc.kind in ("binding_conflict", "permission_conflict", "rate_limit", "network"):
            return exc.kind
        if exc.status == 401:
            return "login_required"
        if exc.status == 403:
            return "policy"
        if exc.status == 400:
            return "recipient_invalid"
        if exc.status == 404:
            return "binding_conflict"
    return "unknown"


def _fail(code):
    raise CD.DriveAuthError(code)


def _projects(client, deadline):
    token = ""
    while True:
        if time.monotonic() > deadline:
            _fail("scan_incomplete")
        url = _SEARCH + ("?" + urllib.parse.urlencode(dict(pageToken=token)) if token else "")
        try:
            data = client._request_json("GET", url)
        except DS.DriveSyncError as exc:
            if exc.status == 403:
                _fail("project_denied")
            raise
        for p in data.get("projects", []):
            if p.get("state") == "ACTIVE":
                yield p["projectId"], p["name"]
        token = data.get("nextPageToken")
        if not token:
            return


def _enable(client, url):
    operation = client._request_json("POST", url+":enable", payload={})
    for _ in range(6):
        if operation.get("done"):
            if operation.get("error"):
                _fail("project_denied")
            return
        if not re.fullmatch(r"operations/[A-Za-z0-9._-]+", operation.get("name", "")):
            _fail("enable_pending")
        client.sleep(2)
        operation = client._request_json("GET", _USAGE+operation["name"])
    _fail("enable_pending")


def select_project(client, *, project=None, preferred=(), enable=False):
    """显式指定只验证该项目。发现过程中只在 Drive 请求上附加候选配额头。"""
    seen = set()
    deadline = time.monotonic()+45
    failed = "no_project"
    disabled = None

    def candidates():
        if project:
            yield project, "projects/"+project
            return
        for key in preferred:
            if key:
                yield key, "projects/"+key
        yield from _projects(client, deadline)

    for key, resource in candidates():
        if time.monotonic() > deadline:
            _fail("scan_incomplete")
        if key in seen or not _PROJECT.fullmatch(key):
            continue
        seen.add(key)
        client.quota_project = ""
        url = _USAGE + resource + "/services/drive.googleapis.com"
        try:
            if client._request_json("GET", url).get("state") != "ENABLED":
                if project and enable:
                    _enable(client, url)
                    if client._request_json("GET", url).get("state") != "ENABLED":
                        _fail("enable_pending")
                else:
                    disabled = disabled or key
                    continue
        except DS.DriveSyncError as exc:
            if exc.status not in (403, 404):
                raise
            # 缺少服务查看权时，仍可用实际 Drive 请求验证项目使用权。
            failed = "project_denied"
        client.quota_project = key
        try:
            info = client._request_json("GET", DS.DRIVE_API_BASE+"/about?fields=user(permissionId)")
            return key, None, info
        except DS.DriveSyncError as exc:
            if exc.status != 403:
                raise
            failed = "quota_denied"
            client.quota_project = ""
    if disabled:
        return None, disabled, None
    _fail(failed)


class DriveSetup:
    def __init__(self, pid, *, remote=None, root=None, provider=None, colab_bin=None, auth=None):
        self.pid = pid
        self.path = config_path(pid)
        self.remote = remote
        self.root = root
        self.provider = provider
        self.colab_bin = colab_bin
        self.auth = auth
        self.runtime = None
        self.client = None
        self.folder_id = ""
        self.users_id = ""
        self.report = capabilities(dict(drive_share_protocol=1, drive_setup_code="pending"))

    def probe(self, *, project=None, enable=False):
        report = dict(drive_share_protocol=1, drive_scope_level="none", drive_share_ready=False)
        try:
            cfg = load_json_strict(self.path, {})
            if not isinstance(cfg, dict) or cfg.get("pool_id", self.pid) != self.pid:
                _fail("binding_conflict")
            remote = self.remote or (None if project or self.auth else cfg.get("remote"))
            root = self.root or cfg.get("pool_root") or "labmon_pool"
            mode = self.auth or cfg.get("auth")
            provider = self.provider or CD.DriveAuthProvider(
                remote=remote, credential_source=CD.ColabCredentialSource(self.colab_bin, mode))
            auth = provider.checked_auth()
            report["drive_scope_level"] = provider.scope_level
            if provider.scope_level == "none":
                _fail("scope_insufficient" if provider.granted_scopes else "scope_unknown")
            client = DS.DriveV3Client(auth["access_token"], auth["root_folder_id"], auth["team_drive"],
                                      token_provider=provider.make_token_provider(), timeout=10, strict_paths=True,
                                      sleep=provider._sleep, opener=provider._opener or CD._LocalDriveOpener(provider))
            quota = ""
            if not remote:
                quota, disabled, info = select_project(client, project=project, enable=enable,
                                                  preferred=(cfg.get("quota_project"), provider.quota_project))
                if disabled:
                    report["project"] = disabled
                    _fail("api_disabled")
                report["project"] = quota
            else:
                info = client._request_json("GET", DS.DRIVE_API_BASE+"/about?fields=user(permissionId)")
            # 仅在本机校验原登录身份，不把 Google 账号标识送上看板。
            identity = hashlib.sha256(info["user"]["permissionId"].encode()).hexdigest()
            if cfg.get("identity", identity) != identity:
                _fail("binding_conflict")
            folder = client.root_id
            bound = cfg.get("users_id", "")
            segments = DS.strip_remote_prefix(root)
            if not segments:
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
            config = dict(owner_id=owner_id, schema=1, pool_id=self.pid, backend="rclone" if remote else "colab", remote=remote,
                          auth=mode, quota_project=quota, pool_root=root, root_folder_id=folder, users_id=users, identity=identity)
            if config != cfg:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                write_atomic(self.path, json.dumps(config, ensure_ascii=False), mode=0o600)
            self.client, self.users_id, self.folder_id = client, users, folder
            self.runtime = (provider, config)
            report.update(drive_setup_code="ready", drive_share_ready=True, sync_protocol=1,
                          drive_sync_ready=provider.managed_scope() and auth["expires_at"] - provider._clock() <= 3700)
        except Exception as exc:
            self.client = self.runtime = None
            report["drive_setup_code"] = classify(exc)
        report["drive_checked_at"] = round(util.now())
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
            email = normalize_google_email(payload["google_email"])
            if not email or op not in ("drive_grant", "drive_revoke"):
                _fail("policy")
            grant = op == "drive_grant"
            parent = client.get_folder_capabilities(self.users_id)
            if parent.get("parents") != [self.folder_id] or parent.get("name") != "users":
                _fail("binding_conflict")
            bound = payload.get("folder_id") or started
            fid = client.strict_folder(self.users_id, user, bound=bound, fresh=payload.get("fresh_only") and not started,
                                       create=grant and not payload.get("reconcile_only"))
            meta = client.get_folder_capabilities(fid)
            if meta.get("parents") != [self.users_id] or meta.get("name") != user or not meta["capabilities"].get("canShare"):
                _fail("binding_conflict")
            from .colab_pool.drive_plan import web_link
            ack.update(folder_id=fid, webViewLink=web_link(fid))
            if grant:
                ack.update(client.ensure_user_writer(fid, email, started=bool(started),
                           before_create=lambda: state.drive_attempt(oid, fid), reconcile_only=payload.get("reconcile_only")))
            else:
                perm = payload.get("permission_id")
                if not payload.get("folder_id"):
                    _fail("binding_conflict")
                # 个人盘可能省略继承标志，核对父目录上的直接用户授权。
                if any(p.get("type") == "user" and (p.get("id") == perm or
                       (p.get("emailAddress") or "").casefold() == email.casefold())
                       for p in client.list_permissions(self.users_id)):
                    raise DS.DriveSyncError("父目录存在同一访问来源", kind="permission_conflict")
                ack.update(permission_id=perm, **client.remove_user_permission(fid, perm, email=email,
                           managed=payload.get("managed_permission") is True))
            ack["ok"] = True
        except Exception as exc:
            ack["error_code"] = classify(exc)
            if state.drive_attempt(oid) and ack["error_code"] not in ("recipient_invalid", "policy"):
                ack["uncertain"] = True
        return ack


def setup_cli(argv):
    from . import colabpool
    parser = argparse.ArgumentParser(prog="labmon colab drive-setup", description="发现配额项目并体检 Drive 目录共享")
    parser.add_argument("--pool", required=True)
    parser.add_argument("--drive-remote")
    parser.add_argument("--pool-root")
    parser.add_argument("--auth", choices=("adc", "oauth2"))
    parser.add_argument("--colab-bin")
    parser.add_argument("--project")
    parser.add_argument("--enable", action="store_true", help="确认在指定项目启用 Drive API")
    parser.add_argument("--json", action="store_true")
    a = parser.parse_args(argv)
    if (a.enable and not a.project) or (a.project and (a.drive_remote or not _PROJECT.fullmatch(a.project))):
        parser.error("启用 API 须显式指定有效的 --project，不能与 --drive-remote 混用")
    try:
        pid = colabpool.canonical_pool_id(a.pool)
    except colabpool.ColabPoolError:
        parser.error("请指定合法的 Colab 池")
    setup = DriveSetup(pid, remote=a.drive_remote, root=a.pool_root, auth=a.auth, colab_bin=a.colab_bin)
    report = setup.probe(project=a.project, enable=a.enable)
    code = report["drive_setup_code"]
    report["message"] = _HINT.get(code, "请检查 Drive 配置后重新体检")
    if code == "no_project":
        report["links"] = [_CREATE, _ENABLE]
    if code == "api_disabled":
        report["links"] = [_ENABLE + "?project=" + report["project"]]
        report["command"] = f"labmon colab drive-setup --pool {pid} --project {report['project']} --enable"
    if a.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(report["message"], report["drive_scope_level"])
        for link in report.get("links", []):
            print(link)
        if report.get("command"):
            print(report["command"])
    return 0 if report["drive_share_ready"] else (2 if code in ("unknown", "dependencies_missing") else 1)
