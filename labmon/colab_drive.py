"""本机 Google Drive OAuth 短寿命令牌刷新、双层共享目录与 `labmon colab drive` CLI（#1172）。

职责边界：
- 本模块仅在本机（或共享池供给侧主机）运行，绝不打进 worker_zipapp，也绝不在看板服务端持久化 Google OAuth 凭据；
- `refresh_token`、`client_secret` 永不离开本机：`DriveAuthProvider` 复用 `~/.config/labmon/rclone-gdrive.env`
  与 `rclone.conf`，按真实过期时间在内存刷新短寿命 `access_token`（真 Singleflight 合并普通与强制刷新并共享失败、
  无自配 `client_id` 时写入权限 `0600` 临时 `rclone.conf` 并剔除 `RCLONE_CONFIG_<REMOTE>_*` 执行 `rclone --config` 刷新、
  严格校验真实到期时间与最小剩余寿命、`finally` 立即删除临时文件）；
- 按需懒下发独立单文件 `labmon/colab_drive_sync.py` 至远端 `/tmp/labmon/drive_sync.py` 并按 SHA-256 校验缓存；
- 维护池双层目录规范（`<pool_root>/shared/{datasets,weights,envs}/` 与 `<pool_root>/users/<user>/projects/<proj>/`），
  支持任意多位互信成员（无人数硬上限）、支持成员侧 `--root-folder-id` 与快捷方式映射，提供按人 + 共用资产空间汇总及
  8 KiB 请求体预算裁剪（绝不连带阻断 CU 同步，对齐 #1169/#1173）。
"""
from __future__ import annotations

import argparse
import base64
import configparser
import datetime
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple, TypeVar

from . import colab_cli as CC
from . import colab_drive_sync as CDS
from . import colab_launch as CL
from . import colab_relay as CR
from . import ephemeral as EP
from . import util
from .state import state_root, write_atomic, load_json

OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
REMOTE_SYNC_SCRIPT = "/tmp/labmon/drive_sync.py"
DEFAULT_MIN_TTL_S = 600.0
DEFAULT_SYNC_TIMEOUT_S = 300.0
DEFAULT_OAUTH_TIMEOUT_S = 20.0
POOL_USERS_MAX = 256
POOL_PROJECTS_PER_USER_MAX = 128

_T = TypeVar("_T")
_FRAC_SEC_RE = re.compile(r"(\.\d{6})\d+")
_RCLONE_TYPE_KEY_RE = re.compile(r"^RCLONE_CONFIG_([A-Z0-9_]+)_TYPE$")

RcloneRunner = Callable[[List[str], float, Optional[Dict[str, str]]], subprocess.CompletedProcess]


class DriveAuthError(RuntimeError):
    """本机 Google Drive OAuth 凭据或刷新失败。"""


class _InflightRefresh:
    """单次在途刷新状态，供并发普通刷新与强制刷新共享结果与异常（真 Singleflight）。"""

    def __init__(self, base_gen: int, *, forced: bool = False) -> None:
        self.base_gen = base_gen
        self.forced = forced
        self.done = threading.Event()
        self.result: Optional[Dict[str, Any]] = None
        self.error: Optional[BaseException] = None


def parse_iso_expiry(raw: str) -> Optional[float]:
    """解析 rclone / OAuth2 的 RFC3339 / RFC3339Nano 过期时间戳为 UTC Unix 秒。"""
    text = (raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = _FRAC_SEC_RE.sub(r"\1", text)
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def default_rclone_conf(env: Optional[Dict[str, str]] = None) -> Path:
    src = os.environ if env is None else env
    raw = (src.get("RCLONE_CONFIG") or "").strip()
    if raw:
        return Path(raw).expanduser()
    xdg = (src.get("XDG_CONFIG_HOME") or "").strip()
    if xdg:
        return Path(xdg).expanduser() / "rclone" / "rclone.conf"
    return Path.home() / ".config" / "rclone" / "rclone.conf"


def _read_rclone_conf_sections(conf_path: Path) -> Dict[str, Dict[str, str]]:
    if not conf_path.is_file():
        return {}
    cp = configparser.RawConfigParser()
    try:
        cp.read(str(conf_path), encoding="utf-8")
    except (OSError, configparser.Error):
        return {}
    out: Dict[str, Dict[str, str]] = {}
    for sec in cp.sections():
        out[sec] = {k.lower(): str(v) for k, v in cp.items(sec)}
    return out


def _remote_env_prefix(remote: str) -> str:
    norm = re.sub(r"[^A-Za-z0-9_]", "_", remote).upper()
    return f"RCLONE_CONFIG_{norm}_"


def _env_remote_overrides(remote: str, env: Dict[str, str]) -> Dict[str, str]:
    """按 rclone 约定提取 `RCLONE_CONFIG_<UPPER_REMOTE>_<KEY>`（连字符转下划线）。"""
    prefix = _remote_env_prefix(remote)
    out: Dict[str, str] = {}
    for k, v in env.items():
        if k.startswith(prefix) and len(k) > len(prefix):
            out[k[len(prefix):].lower()] = v
    return out


def env_drive_remotes(env: Dict[str, str]) -> List[str]:
    """唯一实现：从环境变量字典提取 `RCLONE_CONFIG_<NAME>_TYPE=drive` 远端名（ephemeral 与 colab_drive 共用）。"""
    out: List[str] = []
    seen: set = set()
    for k, v in sorted(env.items()):
        m = _RCLONE_TYPE_KEY_RE.fullmatch(k)
        if m and str(v).strip().lower() == "drive":
            n = m.group(1).lower()
            if n not in seen:
                seen.add(n)
                out.append(n)
    return out


def discover_drive_remotes(
    *,
    env_path: Optional[Path] = None,
    rclone_conf: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
) -> List[str]:
    """纯本地发现配置中的 Google Drive 远端名（零网络请求、复用 env_drive_remotes）。"""
    proc_env = EP._rclone_subprocess_env(env_path) if env is None else dict(env)
    conf_p = rclone_conf if rclone_conf is not None else default_rclone_conf(proc_env)
    out: List[str] = []
    seen: set = set()
    for name, sec in _read_rclone_conf_sections(conf_p).items():
        if (sec.get("type") or "").strip().lower() == "drive":
            low = name.lower()
            if low not in seen:
                seen.add(low)
                out.append(name)
    for name in env_drive_remotes(proc_env):
        if name not in seen:
            seen.add(name)
            out.append(name)
    return out


def _default_rclone_runner(argv: List[str], timeout: float, env: Optional[Dict[str, str]]) -> subprocess.CompletedProcess:
    return CC.run(argv, timeout=timeout, env=env)


def _oauth_opener_for_env(proc_env: Dict[str, str]) -> urllib.request.OpenerDirector:
    penv = CC.process_env(proc_env)
    proxies: Dict[str, str] = {}
    if penv.get("HTTPS_PROXY") or penv.get("https_proxy"):
        proxies["https"] = penv.get("HTTPS_PROXY") or penv.get("https_proxy") or ""
    if penv.get("HTTP_PROXY") or penv.get("http_proxy"):
        proxies["http"] = penv.get("HTTP_PROXY") or penv.get("http_proxy") or ""
    return urllib.request.build_opener(urllib.request.ProxyHandler(proxies), CDS._No308RedirectHandler())


class _LocalDriveOpener:
    """本机每次请求读取短缓存代理，VM 继续使用自身网络。"""

    def __init__(self, provider):
        self.provider = provider

    def open(self, *args, **kwargs):
        return _oauth_opener_for_env(self.provider._proc_env()).open(*args, **kwargs)


def drive_scope_level(scopes):
    granted = set(scopes.split() if isinstance(scopes, str) else scopes or ())
    base = "https://www.googleapis.com/auth/drive"
    if base in granted:
        return "full"
    return "app_only" if base + ".file" in granted else "none"


class ColabCredentialSource:
    """在 Colab CLI 的 Python 环境内非交互刷新，仅通过本机匿名管道取得短期结果。"""
    def __init__(self, colab_bin=None, auth=None):
        self.colab_bin = colab_bin
        self.auth = auth or os.environ.get("COLAB_AUTH", "oauth2")

    def __call__(self):
        if os.environ.get("LABMON_NO_KEYCHAIN") == "1":
            raise DriveAuthError("login_required")
        try:
            cli = Path(EP.find_colab_bin(self.colab_bin)).resolve()
            python = cli.with_name("python.exe" if os.name == "nt" else "python")
            # pipx/uv 的入口和解释器同目录，普通安装回到当前解释器。
            result = subprocess.run([str(python) if python.is_file() else sys.executable, "-I", "-c", _COLAB_REFRESH, self.auth],
                                    capture_output=True, timeout=45, env=CC.process_env(), stdin=subprocess.DEVNULL)
            if result.returncode == 2:
                raise DriveAuthError("dependencies_missing")
            if result.returncode == 0:
                return json.loads(result.stdout)
        except (ValueError, OSError, subprocess.SubprocessError):
            pass
        raise DriveAuthError("login_required")


_COLAB_REFRESH = r"""
import datetime, json, sys
try:
    from colab_cli import auth
    from google.auth.transport.requests import Request
except ImportError:
    sys.exit(2)
if sys.argv[1] == "adc":
    creds = auth._get_adc_credentials()
elif sys.argv[1] == "oauth2":
    saved = auth._get_token_from_keyring()
    if not saved:
        sys.exit(1)
    creds = auth.Credentials.from_authorized_user_info(json.loads(saved))
else:
    sys.exit(1)
class RefreshRequest(Request):
    scope = None

    def __call__(self, *args, **kwargs):
        result = super().__call__(*args, **kwargs)
        if result.status == 200:
            data = json.loads(result.data)
            if isinstance(data, dict) and "scope" in data:
                self.scope = data["scope"]
        return result

request = RefreshRequest()
creds.refresh(request)
expiry = creds.expiry.replace(tzinfo=datetime.timezone.utc).timestamp()
json.dump(dict(access_token=creds.token, expires_at=expiry, granted_scopes=request.scope or getattr(creds, "granted_scopes", None),
               quota_project=creds.quota_project_id), sys.stdout)
"""


class DriveAuthProvider:
    """本机 Google Drive 短寿命 access_token 提供者（零 refresh_token 出本机）。

    特性：
    - 缺省复用 Colab 登录（仅限本机目录共享/撤权、体检与 `--local` 本机操作；`export_vm_auth` 拒绝向远端 VM 下发宽权限 Colab 登录令牌，远端 VM 同步须显式指定独立 Drive-only `rclone` 远端）；
    - 按真实到期时间与 min_ttl_s 校验复用，绝不伪造有效期，绝不返回过期令牌；
    - 真 Singleflight：普通刷新与并发强制刷新均共享同一在途刷新结果与失败；
    - 有自配 `client_id` + `client_secret` + `refresh_token` 时直刷 Google OAuth2 token 端点；
    - 无自配 `client_id`（含纯 env-only `rclone-gdrive.env`）时创建 `0600` 临时 `rclone.conf`，
      从子进程 env 剔除 `RCLONE_CONFIG_<REMOTE>_*` 与 `RCLONE_CONFIG` 后调用 `rclone --config <tmp> about <remote>:`，
      读回被 rclone 原位回写的新 token 并校验真实 expiry，finally 立即 unlink 临时文件。
    """

    def __init__(
        self,
        remote: Optional[str] = None,
        *,
        credential_source: Optional[Callable[[], Dict[str, Any]]] = None,
        quota_project: str = "",
        env_path: Optional[Path] = None,
        rclone_conf: Optional[Path] = None,
        rclone_bin: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        root_folder_id: Optional[str] = None,
        min_ttl_s: float = DEFAULT_MIN_TTL_S,
        oauth_timeout_s: float = DEFAULT_OAUTH_TIMEOUT_S,
        opener: Optional[urllib.request.OpenerDirector] = None,
        rclone_runner: Optional[RcloneRunner] = None,
        clock: Callable[[], float] = util.now,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.credential_source = credential_source or ColabCredentialSource()
        self.quota_project = quota_project
        self.granted_scopes = None
        self._explicit_remote = remote.strip().rstrip(":") if remote else None
        self.env_path = env_path
        self.rclone_conf = rclone_conf
        self.rclone_bin = rclone_bin
        self._explicit_env = dict(env) if env is not None else None
        self._override_root_folder_id = (root_folder_id or "").strip()
        self.min_ttl_s = max(0.0, float(min_ttl_s))
        self.oauth_timeout_s = max(1.0, float(oauth_timeout_s))
        self._opener = opener
        self._rclone_runner = rclone_runner or _default_rclone_runner
        self._clock = clock
        self._sleep = sleep

        self._lock = threading.Lock()
        self._cached: Optional[Dict[str, Any]] = None
        self._gen = 0
        self._inflight: Optional[_InflightRefresh] = None
        self._secrets: List[str] = []

    def _proc_env(self) -> Dict[str, str]:
        if not self._explicit_remote:
            return CC.process_env(self._explicit_env)
        env = self._explicit_env if self._explicit_env is not None else EP._rclone_subprocess_env(self.env_path)
        return CC.process_env(env) if CC._board_hosts else dict(env)

    def _read_remote_section(self, proc_env: Dict[str, str]) -> Tuple[str, Dict[str, str]]:
        remote = self._explicit_remote
        assert remote
        conf_p = self.rclone_conf if self.rclone_conf is not None else default_rclone_conf(proc_env)
        sections = _read_rclone_conf_sections(conf_p)
        sec: Dict[str, str] = {}
        for k, v in sections.items():
            if k == remote or k.lower() == remote.lower():
                sec = dict(v)
                break
        sec.update(_env_remote_overrides(remote, proc_env))
        if not sec:
            raise DriveAuthError(f"本机未找到 rclone 远端配置：{remote!r}")
        rtype = (sec.get("type") or "").strip().lower()
        if rtype and rtype != "drive":
            raise DriveAuthError(f"远端 {remote!r} 不是 Google Drive 类型（type={rtype!r}）")
        return remote, sec

    def _note_secrets(self, *vals: str) -> None:
        with self._lock:
            for v in vals:
                s = (v or "").strip()
                if s and len(s) >= 6 and s not in self._secrets:
                    self._secrets.append(s)

    def redact(self, text: str) -> str:
        with self._lock:
            secs = tuple(self._secrets)
        return CDS.redact_secrets(text, secs)

    def _parse_token_fields(self, sec: Dict[str, str]) -> Tuple[str, str, Optional[float]]:
        raw_tok = sec.get("token") or ""
        tok_obj: Dict[str, Any] = {}
        if isinstance(raw_tok, str) and raw_tok.strip():
            try:
                loaded = json.loads(raw_tok)
                if isinstance(loaded, dict):
                    tok_obj = loaded
            except ValueError:
                tok_obj = {}
        access_token = str(tok_obj.get("access_token") or "").strip()
        refresh_token = str(tok_obj.get("refresh_token") or "").strip()
        expiry_ts = parse_iso_expiry(str(tok_obj.get("expiry") or ""))
        self._note_secrets(access_token, refresh_token, sec.get("client_secret") or "")
        return access_token, refresh_token, expiry_ts

    def _refresh_direct_oauth(
        self,
        *,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        proc_env: Dict[str, str],
    ) -> Tuple[str, float]:
        opener = self._opener or _oauth_opener_for_env(proc_env)
        body = urllib.parse.urlencode({
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }).encode("utf-8")
        last_err = ""
        for attempt in range(3):
            req = urllib.request.Request(
                OAUTH_TOKEN_URL,
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": CDS.USER_AGENT},
                method="POST",
            )
            try:
                with opener.open(req, timeout=self.oauth_timeout_s) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                tok = str(data.get("access_token") or "").strip()
                exp_in_raw = data.get("expires_in")
                if tok and isinstance(exp_in_raw, (int, float)) and not isinstance(exp_in_raw, bool) and exp_in_raw > 0:
                    self._note_secrets(tok)
                    self.granted_scopes = data.get("scope")
                    return tok, self._clock() + float(exp_in_raw)
                raise DriveAuthError("OAuth 响应缺少合法 access_token 或 expires_in")
            except urllib.error.HTTPError as exc:
                code = int(exc.code)
                try:
                    detail = (exc.read() or b"").decode("utf-8", errors="replace")[:300]
                except Exception:
                    detail = ""
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass
                last_err = f"HTTP {code}: {detail}"
                if code in (400, 401, 403):
                    raise DriveAuthError(self.redact(f"OAuth 刷新失败（{last_err}）")) from None
                if attempt < 2:
                    self._sleep(1.0 * (attempt + 1))
            except DriveAuthError:
                raise
            except Exception as exc:
                last_err = str(exc)
                if attempt < 2:
                    self._sleep(1.0 * (attempt + 1))
        raise DriveAuthError(self.redact(f"OAuth 直刷短寿命令牌失败：{last_err or '未知错误'}"))

    def _refresh_via_temp_rclone_conf(
        self,
        remote: str,
        sec: Dict[str, str],
        proc_env: Dict[str, str],
        *,
        force_expire: bool,
    ) -> Tuple[str, float]:
        """无自配 client_id 时写入权限 0600 临时 rclone.conf 并剔除旧环境变量后调 rclone 刷新。

        - 同时彻底解决 env-only `rclone-gdrive.env` 不被 rclone 写回、以及环境变量旧值覆盖配置文件的问题；
        - 强制刷新时将临时文件中的 expiry 置为过去时刻，强制 rclone 立即向 Google 换发新短寿命令牌；
        - 严格校验回写后的真实 expiry，绝不伪造有效期；finally 无条件删除临时文件。
        """
        exe = self.rclone_bin or shutil.which("rclone")
        if not exe:
            raise DriveAuthError(
                f"本机未安装 rclone 且远端 {remote}: 未配置自建 OAuth client_id/client_secret，无法刷新短寿命 access_token"
            )
        sec_to_write = dict(sec)
        sec_to_write.setdefault("type", "drive")
        if force_expire and sec_to_write.get("token"):
            try:
                tok_obj = json.loads(sec_to_write["token"])
                if isinstance(tok_obj, dict):
                    tok_obj = dict(tok_obj)
                    tok_obj["expiry"] = "2000-01-01T00:00:00Z"
                    sec_to_write["token"] = json.dumps(tok_obj, separators=(",", ":"))
            except ValueError:
                pass

        cp = configparser.RawConfigParser()
        cp.add_section(remote)
        for k, v in sec_to_write.items():
            cp.set(remote, str(k), str(v))

        prefix = _remote_env_prefix(remote)
        clean_env = {
            k: v for k, v in proc_env.items()
            if k != "RCLONE_CONFIG" and not k.startswith(prefix)
        }

        fd, tmp_path = tempfile.mkstemp(prefix=".labmon_rc_", suffix=".conf")
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                cp.write(fh)
            try:
                proc = self._rclone_runner(
                    [exe, "--config", tmp_path, "about", f"{remote}:", "--json"],
                    45.0,
                    clean_env,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise DriveAuthError(self.redact(f"回退本机 rclone 刷新令牌失败：{exc}")) from None
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()[:240]
                raise DriveAuthError(
                    self.redact(f"回退本机 rclone 刷新令牌失败（退出码 {proc.returncode}）：{detail}；请运行 `rclone config reconnect {remote}:`")
                )
            refreshed_sections = _read_rclone_conf_sections(Path(tmp_path))
            refreshed_sec = refreshed_sections.get(remote) or next(
                (v for k, v in refreshed_sections.items() if k.lower() == remote.lower()),
                {},
            )
            tok2, _, exp2 = self._parse_token_fields(refreshed_sec)
            if not tok2 or exp2 is None:
                raise DriveAuthError(
                    f"本机 rclone 执行完成但未回写合法的短寿命 access_token 或真实到期时间（远端 {remote}:），"
                    f"请运行 `rclone config reconnect {remote}:`"
                )
            self.granted_scopes = json.loads(refreshed_sec["token"]).get("scope")
            return tok2, exp2
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def _is_fresh(self, auth: Optional[Dict[str, Any]], now: float, min_ttl: float) -> bool:
        if not auth or not auth.get("access_token"):
            return False
        exp = auth.get("expires_at")
        return isinstance(exp, (int, float)) and (float(exp) - now) >= min_ttl

    def _do_refresh(self, *, force_refresh: bool, need_ttl: float) -> Dict[str, Any]:
        now = self._clock()
        if not self._explicit_remote:
            try:
                data = self.credential_source()
                tok = data["access_token"]
                if not tok or data["expires_at"] - now < need_ttl:
                    raise DriveAuthError("login_required")
                self._note_secrets(tok)
                self.quota_project = self.quota_project or data.get("quota_project") or ""
                self.granted_scopes = data.get("scope", data.get("granted_scopes"))
                return dict(access_token=tok, expires_at=data["expires_at"],
                            root_folder_id=self._override_root_folder_id, team_drive="")
            except DriveAuthError:
                raise
            except Exception:
                raise DriveAuthError("login_required") from None
        proc_env = self._proc_env()
        remote, sec = self._read_remote_section(proc_env)
        self.granted_scopes = None
        access_token, refresh_token, expiry_ts = self._parse_token_fields(sec)
        root_folder_id = self._override_root_folder_id or (sec.get("root_folder_id") or "").strip()
        team_drive = (sec.get("team_drive") or "").strip()

        valid_disk = bool(access_token) and expiry_ts is not None and (expiry_ts - now) >= need_ttl
        if not force_refresh and valid_disk:
            assert expiry_ts is not None
            fresh_tok, fresh_exp = access_token, expiry_ts
            self.granted_scopes = json.loads(sec["token"]).get("scope")
        else:
            client_id = (sec.get("client_id") or "").strip()
            client_secret = (sec.get("client_secret") or "").strip()
            if client_id and client_secret and refresh_token:
                fresh_tok, fresh_exp = self._refresh_direct_oauth(
                    client_id=client_id,
                    client_secret=client_secret,
                    refresh_token=refresh_token,
                    proc_env=proc_env,
                )
            else:
                fresh_tok, fresh_exp = self._refresh_via_temp_rclone_conf(
                    remote, sec, proc_env, force_expire=bool(force_refresh or (expiry_ts is not None and (expiry_ts - now) < need_ttl)),
                )

        # 返回前严格复验真实到期时间与最小剩余有效期，绝不向 VM 传过期或临期令牌
        now_after = self._clock()
        if not fresh_tok or (fresh_exp - now_after) < need_ttl:
            rem = round(fresh_exp - now_after, 1)
            raise DriveAuthError(
                f"刷新后的 Google Drive access_token 剩余有效期不足（剩 {rem}s < 要求 {need_ttl:g}s），拒绝下发至 VM"
            )
        return {
            "access_token": fresh_tok,
            "root_folder_id": root_folder_id,
            "team_drive": team_drive,
            "expires_at": round(float(fresh_exp), 3),
        }

    @property
    def scope_level(self):
        if not self._cached or self._cached["expires_at"] <= self._clock():
            return "none"
        return drive_scope_level(self.granted_scopes)

    def export_vm_auth(self, **kwargs):
        if not self._explicit_remote:
            raise DriveAuthError("Colab 登录仅用于本机 Drive 操作，远端同步请显式指定独立 rclone 远端")
        return self.local_auth(**kwargs)

    def local_auth(
        self,
        *,
        force_refresh: bool = False,
        min_ttl_s: Optional[float] = None,
        stale_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """获取本机短寿命凭据（真 Singleflight + 严格白名单零 refresh_token/client_secret）。"""
        need_ttl = self.min_ttl_s if min_ttl_s is None else max(0.0, float(min_ttl_s))
        while True:
            with self._lock:
                now = self._clock()
                if self._cached is not None and self._is_fresh(self._cached, now, need_ttl):
                    if not force_refresh:
                        return dict(self._cached)
                    if stale_token and self._cached.get("access_token") != stale_token:
                        return dict(self._cached)
                if self._inflight is not None:
                    flight = self._inflight
                    is_leader = False
                else:
                    flight = _InflightRefresh(self._gen, forced=force_refresh)
                    self._inflight = flight
                    is_leader = True

            if not is_leader:
                flight.done.wait()
                if flight.error is not None:
                    raise flight.error
                if flight.result is not None and self._is_fresh(flight.result, self._clock(), need_ttl):
                    if not force_refresh or flight.forced or (stale_token and flight.result.get("access_token") != stale_token):
                        return dict(flight.result)
                continue

            try:
                vm_auth = self._do_refresh(force_refresh=force_refresh, need_ttl=need_ttl)
                with self._lock:
                    self._cached = vm_auth
                    self._gen += 1
                    flight.result = vm_auth
                    self._inflight = None
                    flight.done.set()
                return dict(vm_auth)
            except BaseException as exc:
                with self._lock:
                    flight.error = exc
                    self._inflight = None
                    flight.done.set()
                raise

    def checked_auth(self):
        auth = self.local_auth()
        if self._explicit_remote and not self.granted_scopes:
            auth = self.local_auth(force_refresh=True)
        return auth

    def make_token_provider(self) -> CDS.TokenProvider:
        last_tok = [""]

        def _provide(force_refresh: bool) -> str:
            auth = self.local_auth(force_refresh=force_refresh, stale_token=last_tok[0] if force_refresh else None)
            tok = str(auth["access_token"])
            last_tok[0] = tok
            return tok

        return _provide

    def managed_scope(self):
        scopes = self.granted_scopes or ()
        scopes = scopes.split() if isinstance(scopes, str) else scopes
        base = "https://www.googleapis.com/auth/"
        return self.scope_level == "full" and set(scopes) <= {
            base+"drive", base+"drive.file", base+"drive.readonly", base+"userinfo.email",
            base+"userinfo.profile", "openid", "email", "profile",
        }

    def run_with_auth(self, fn: Callable[[Dict[str, Any]], _T], *, managed_check=None) -> _T:
        """执行依赖短寿命令牌的操作；遇 401（kind='auth'）自动强制刷新一次并重试。"""
        def authorize(**kw):
            if managed_check is None:
                return self.export_vm_auth(**kw)
            auth = self.local_auth(**kw)
            if (not self.managed_scope() or auth["expires_at"] - self._clock() > 3700
                    or not managed_check(auth)):
                raise DriveAuthError("drive_auth_upgrade_required")
            return auth

        auth = authorize(force_refresh=False)
        try:
            return fn(auth)
        except CDS.DriveSyncError as exc:
            if exc.kind != "auth":
                raise
            fresh = authorize(force_refresh=True, stale_token=str(auth.get("access_token") or ""))
            return fn(fresh)


# ---------------------------------------------------------------------------
# 双层共享目录规范、按人 + 共用资产空间汇总与 8 KiB 请求预算控制（对齐 #1169/#1173）
# ---------------------------------------------------------------------------

def pool_shared_path(pool_root: str, category: str, *rest: str) -> str:
    """构造池共用资产层路径：`<pool_root>/shared/{datasets,weights,envs}/...`。"""
    root = CDS.sanitize_rel_path(pool_root)
    if not root:
        raise CDS.DriveSyncError("pool_root 不能为空", kind="fence")
    cat = (category or "").strip()
    if cat not in CDS.SHARED_ASSET_CATEGORIES:
        raise CDS.DriveSyncError(
            f"共享资产目录仅支持 {'/'.join(CDS.SHARED_ASSET_CATEGORIES)}，收到：{category!r}",
            kind="fence",
        )
    parts = [root, "shared", cat]
    for seg in rest:
        s = CDS.sanitize_rel_path(seg, allow_remote_prefix=False)
        if s:
            parts.append(s)
    return "/".join(parts)


def pool_user_project_path(pool_root: str, user: str, project: str, *rest: str) -> str:
    """构造池个人隔离层路径：`<pool_root>/users/<user>/projects/<proj>/...`（支持任意多位成员）。"""
    return pool_user_path(pool_root, user, "projects", CDS.validate_ident(project, "项目名"), *rest)


def pool_user_path(pool_root, user, *rest):
    root = CDS.sanitize_rel_path(pool_root)
    if not root:
        raise CDS.DriveSyncError("pool_root 不能为空", kind="fence")
    parts = [root, "users", CDS.validate_ident(user, "成员用户名")]
    for seg in rest:
        s = CDS.sanitize_rel_path(seg, allow_remote_prefix=False)
        if s:
            parts.append(s)
    return "/".join(parts)


def _entry_size_bytes(item: Dict[str, Any]) -> int:
    raw_sz = item.get("Size") if "Size" in item else item.get("size")
    if isinstance(raw_sz, bool) or raw_sz is None:
        return 0
    try:
        v = float(raw_sz)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(v) or v < 0:
        return 0
    return int(round(v))


def _entry_is_dir(item: Dict[str, Any]) -> bool:
    if item.get("IsDir") is True:
        return True
    return str(item.get("mimeType") or "") == CDS.FOLDER_MIME


def apply_pool_membership(
    pool_summary: Dict[str, Any],
    members: Optional[Iterable[str]],
    *,
    trashed_bytes: Optional[int] = None,
) -> Dict[str, Any]:
    """根据最新成员列表重算缓存命中池摘要的 in_pool 离池标记并刷新 trash 字节数。"""
    out = dict(pool_summary)
    if trashed_bytes is not None:
        out["trash"] = int(trashed_bytes)
    raw_users = out.get("by_user")
    if isinstance(raw_users, dict) and members is not None:
        member_set = {CDS.validate_ident(m, "成员用户名") for m in members if str(m or "").strip()}
        rebuilt: Dict[str, Dict[str, Any]] = {}
        for uname, uobj in raw_users.items():
            if isinstance(uobj, dict):
                rebuilt[uname] = dict(uobj, in_pool=(uname in member_set))
        out["by_user"] = rebuilt
    return out


def aggregate_pool_drive_usage(
    entries: Sequence[Dict[str, Any]],
    *,
    pool_root: str,
    members: Optional[Iterable[str]] = None,
    trashed_bytes: Optional[int] = None,
    scan_root: str = "",
    entries_relative_to_root: bool = False,
) -> Optional[Dict[str, Any]]:
    """沿用现有 Drive 文件列表按双层目录汇总池空间占用（零新增慢递归，支持任意多位成员，对齐 #1169/#1173）。

    - 统一按 `scan_root`（如全盘 `""` 或降级 `"labmon"`）计算相对路径；若 `scan_root` 未覆盖 `pool_root`，
      返回 `None`（绝不生成虚假全零汇总）；
    - 识别 `<pool_root>/users/<user>` 空目录保留 0 字节记录，确保离池残留空目录可见；
    - 严格区分 `members=None`（未知成员集合，默认 `in_pool=True`）与 `members=[]`（显式空集合，全部 `in_pool=False`）；
    - 超出 `POOL_USERS_MAX` 的长尾用户并入 `other` 与 `by_user_truncated=True`，与服务端上限对齐。
    """
    norm_root = CDS.sanitize_rel_path(pool_root)
    norm_scan = CDS.sanitize_rel_path(scan_root) if scan_root else ""
    root_segs = norm_root.split("/") if norm_root else []
    scan_segs = norm_scan.split("/") if norm_scan else []

    if entries_relative_to_root:
        rel_root_segs: List[str] = []
    elif scan_segs:
        if len(root_segs) < len(scan_segs) or root_segs[:len(scan_segs)] != scan_segs:
            return None
        rel_root_segs = root_segs[len(scan_segs):]
    else:
        rel_root_segs = root_segs

    member_set: Optional[set] = None
    if members is not None:
        member_set = {CDS.validate_ident(m, "成员用户名") for m in members if str(m or "").strip()}

    shared_by_cat: Dict[str, int] = {k: 0 for k in CDS.SHARED_ASSET_CATEGORIES}
    shared_by_cat["other"] = 0
    by_user_bytes: Dict[str, int] = {}
    by_user_projs: Dict[str, Dict[str, int]] = {}
    other_bytes = 0

    for item in entries:
        if not isinstance(item, dict):
            continue
        raw_path = item.get("Path") if isinstance(item.get("Path"), str) else (
            item.get("path") if isinstance(item.get("path"), str) else item.get("Name") or item.get("name") or ""
        )
        parts = [p for p in str(raw_path).replace("\\", "/").strip("/").split("/") if p]
        if rel_root_segs:
            if len(parts) < len(rel_root_segs) or parts[:len(rel_root_segs)] != rel_root_segs:
                continue
            sub = parts[len(rel_root_segs):]
        else:
            sub = parts
        if not sub:
            continue

        if _entry_is_dir(item):
            # 保留 users/<user> 目录的零字节记录，避免空目录或离池残留目录被吞掉
            if len(sub) >= 2 and sub[0] == "users" and CDS._IDENT_RE.fullmatch(sub[1]):
                by_user_bytes.setdefault(sub[1], 0)
                if len(sub) >= 4 and sub[2] == "projects" and CDS._IDENT_RE.fullmatch(sub[3]):
                    by_user_projs.setdefault(sub[1], {}).setdefault(sub[3], 0)
            continue

        sz = _entry_size_bytes(item)
        if sub[0] == "shared" and len(sub) >= 2:
            if sub[1] in CDS.SHARED_ASSET_CATEGORIES and len(sub) >= 3:
                shared_by_cat[sub[1]] += sz
            else:
                shared_by_cat["other"] += sz
        elif sub[0] == "users" and len(sub) >= 3 and CDS._IDENT_RE.fullmatch(sub[1]):
            uname = sub[1]
            by_user_bytes[uname] = by_user_bytes.get(uname, 0) + sz
            if len(sub) >= 5 and sub[2] == "projects" and CDS._IDENT_RE.fullmatch(sub[3]):
                pmap = by_user_projs.setdefault(uname, {})
                pmap[sub[3]] = pmap.get(sub[3], 0) + sz
        else:
            other_bytes += sz

    sorted_users = sorted(by_user_bytes.keys(), key=lambda u: (-by_user_bytes[u], u))
    kept_users = sorted_users[:POOL_USERS_MAX]
    overflow_users = sorted_users[POOL_USERS_MAX:]
    overflow_bytes = sum(by_user_bytes[u] for u in overflow_users)

    by_user: Dict[str, Dict[str, Any]] = {}
    for uname in kept_users:
        projs = by_user_projs.get(uname, {})
        sorted_projs = dict(sorted(projs.items(), key=lambda kv: (-kv[1], kv[0]))[:POOL_PROJECTS_PER_USER_MAX])
        in_pool = True if member_set is None else (uname in member_set)
        by_user[uname] = {
            "bytes": int(by_user_bytes[uname]),
            "in_pool": in_pool,
            "projects": sorted_projs,
        }
    shared_total = sum(shared_by_cat.values())
    users_total = sum(u["bytes"] for u in by_user.values())
    total_other = int(other_bytes + overflow_bytes)
    trash_val = int(trashed_bytes) if isinstance(trashed_bytes, int) and not isinstance(trashed_bytes, bool) and trashed_bytes >= 0 else None
    res: Dict[str, Any] = {
        "pool_root": norm_root,
        "shared": int(shared_total),
        "shared_by_cat": shared_by_cat,
        "by_user": by_user,
        "trash": trash_val,
        "other": total_other,
        "total": int(shared_total + users_total + total_other),
    }
    if overflow_users:
        res["by_user_truncated"] = True
    return res


def fit_colab_payload_budget(payload: Dict[str, Any], *, max_bytes: int = EP.COLAB_MAX_BYTES) -> Dict[str, Any]:
    """按 client.py 实际 UTF-8 JSON 编码字节数裁剪可选 Drive 明细，严格守住 8 KiB 上限，绝不阻断 CU 主摘要。"""
    def _encoded_len(obj: Dict[str, Any]) -> int:
        return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    budget = max(512, int(max_bytes) - 64)
    if _encoded_len(payload) <= budget:
        return payload

    out = json.loads(json.dumps(payload, ensure_ascii=False))
    drive = out.get("drive")
    if not isinstance(drive, dict):
        return out
    scan = drive.get("scan")
    if not isinstance(scan, dict):
        return out

    ps = scan.get("pool_summary")
    if isinstance(ps, dict) and isinstance(ps.get("by_user"), dict):
        # 1. 优先省略每个成员的 projects 明细，保留核心 shared / by_user.bytes / in_pool / trash
        for uobj in ps["by_user"].values():
            if isinstance(uobj, dict):
                uobj.pop("projects", None)
        if _encoded_len(out) <= budget:
            return out
        # 2. 仍超限则按字节数降序保留头部成员并将长尾归入 other
        items = sorted(
            ps["by_user"].items(),
            key=lambda kv: (-int(kv[1].get("bytes", 0)) if isinstance(kv[1], dict) else 0, kv[0]),
        )
        while items and _encoded_len(out) > budget:
            _, dropped = items.pop()
            if isinstance(dropped, dict):
                ps["other"] = int(ps.get("other") or 0) + int(dropped.get("bytes") or 0)
            ps["by_user"] = dict(items)
            ps["by_user_truncated"] = True
        if _encoded_len(out) <= budget:
            return out

    # 3. 仍超限则裁剪旧版 scan.projects 列表
    if isinstance(scan.get("projects"), dict):
        p_items = sorted(scan["projects"].items(), key=lambda kv: (-float(kv[1]), kv[0]))
        while p_items and _encoded_len(out) > budget:
            p_items.pop()
            scan["projects"] = dict(p_items)
        if _encoded_len(out) <= budget:
            return out

    # 4. 极端情况下省略可选 scan 保留 Drive 总额与 CU 主摘要
    if _encoded_len(out) > budget:
        drive.pop("scan", None)
    return out


def normalize_pool_drive_summary(raw: object) -> Optional[Dict[str, Any]]:
    """服务端白名单校验池 Drive 按人 + 共用资产汇总（供 ephemeral._norm_drive_scan 复用，对齐 #1169/#1173）。"""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("pool_summary 须为对象")

    def _nonneg_int(val: object, label: str, *, allow_none: bool = False) -> Optional[int]:
        if val is None:
            if allow_none:
                return None
            raise ValueError(f"{label} 不能为空")
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or val < 0:
            raise ValueError(f"{label} 须为非负整数")
        return int(round(float(val)))

    shared = _nonneg_int(raw.get("shared", 0), "pool_summary.shared")
    assert shared is not None
    trash = _nonneg_int(raw.get("trash"), "pool_summary.trash", allow_none=True)
    other = _nonneg_int(raw.get("other", 0), "pool_summary.other")
    assert other is not None
    raw_users = raw.get("by_user")
    if raw_users is None:
        raw_users = {}
    if not isinstance(raw_users, dict):
        raise ValueError("pool_summary.by_user 须为对象")
    if len(raw_users) > POOL_USERS_MAX:
        raise ValueError(f"pool_summary.by_user 最多 {POOL_USERS_MAX} 项")
    by_user: Dict[str, Dict[str, Any]] = {}
    for uname, uobj in raw_users.items():
        if not isinstance(uname, str) or not CDS._IDENT_RE.fullmatch(uname):
            raise ValueError(f"pool_summary.by_user 用户名不合法：{uname!r}")
        if not isinstance(uobj, dict):
            raise ValueError(f"pool_summary.by_user.{uname} 须为对象")
        ub = _nonneg_int(uobj.get("bytes", 0), f"pool_summary.by_user.{uname}.bytes")
        assert ub is not None
        in_pool = uobj.get("in_pool", True)
        if not isinstance(in_pool, bool):
            raise ValueError(f"pool_summary.by_user.{uname}.in_pool 须为布尔值")
        entry: Dict[str, Any] = {"bytes": ub, "in_pool": in_pool}
        if isinstance(uobj.get("projects"), dict):
            projs: Dict[str, int] = {}
            for pname, pval in list(uobj["projects"].items())[:POOL_PROJECTS_PER_USER_MAX]:
                if isinstance(pname, str) and CDS._IDENT_RE.fullmatch(pname):
                    pb = _nonneg_int(pval, f"pool_summary.by_user.{uname}.projects.{pname}")
                    assert pb is not None
                    projs[pname] = pb
            entry["projects"] = projs
        by_user[uname] = entry

    out: Dict[str, Any] = {
        "shared": shared,
        "by_user": by_user,
        "trash": trash,
        "other": other,
        "total": shared + other + sum(u["bytes"] for u in by_user.values()),
    }
    if raw.get("by_user_truncated") is True:
        out["by_user_truncated"] = True
    if isinstance(raw.get("pool_root"), str) and raw["pool_root"].strip():
        out["pool_root"] = CDS.sanitize_rel_path(raw["pool_root"])[:128]
    return out


# ---------------------------------------------------------------------------
# 按需懒下发 colab_drive_sync.py（SHA-256 校验缓存）与远端安全执行
# ---------------------------------------------------------------------------

def sync_script_info() -> Tuple[bytes, str]:
    """读取独立单文件 labmon/colab_drive_sync.py 原文及 SHA-256 校验值。"""
    return CR.script_info(CDS.__file__)


def _build_remote_stub(
    *,
    env_path: Optional[str],
    payload: Dict[str, Any],
    script_path: str,
    expected_sha: str,
    script_zb64: Optional[str],
) -> str:
    """构造送进远端 kernel 的轻量执行片段：
    - 绝不包含 access_token 明文，仅从一次性 env_path 读入内存后立刻 unlink；
    - 核对 script_path 的 SHA-256：若缺失或不匹配且本次未携带源码，返回 need_script=True 由本机懒下发；
    - 通过子进程 stdin 传非敏感 payload，内存 env 传 LABMON_DRIVE_ACCESS_TOKEN。
    """
    return (
        "exec(%r)\n"
        "def _labmon_drive_exec(env_path, payload_json, script_path, expected_sha, script_zb64):\n"
        "    import base64, hashlib, json, os, subprocess, sys, zlib\n"
        "    env = dict(os.environ)\n"
        "    if env_path:\n"
        "        try:\n"
        "            with open(env_path, 'r', encoding='utf-8') as fh:\n"
        "                env.update(json.load(fh))\n"
        "        finally:\n"
        "            try:\n"
        "                os.unlink(env_path)\n"
        "            except OSError:\n"
        "                pass\n"
        "    if not install_verified_script(script_path, expected_sha, script_zb64):\n"
        "        out = {'ok': False, 'need_script': True}\n"
        "        print(%r); print(json.dumps(out, ensure_ascii=True)); print(%r)\n"
        "        return\n"
        "    proc = subprocess.run(\n"
        "        [sys.executable, script_path],\n"
        "        input=payload_json,\n"
        "        capture_output=True,\n"
        "        text=True,\n"
        "        encoding='utf-8',\n"
        "        errors='replace',\n"
        "        env=env,\n"
        "    )\n"
        "    lines = [ln.strip() for ln in (proc.stdout or '').splitlines() if ln.strip()]\n"
        "    res = None\n"
        "    for ln in reversed(lines):\n"
        "        try:\n"
        "            obj = json.loads(ln)\n"
        "            if isinstance(obj, dict):\n"
        "                res = obj\n"
        "                break\n"
        "        except Exception:\n"
        "            pass\n"
        "    if res is None:\n"
        "        res = {'ok': False, 'error': (proc.stderr or proc.stdout or 'drive_sync 无输出')[-400:], 'kind': 'other'}\n"
        "    res['rc'] = proc.returncode\n"
        "    print(%r); print(json.dumps(res, ensure_ascii=True)); print(%r)\n"
        "_labmon_drive_exec(%s, %s, %s, %s, %s)\n"
        "del _labmon_drive_exec\n"
    ) % (
        CR.remote_source(("install_verified_script",)),
        CR._BEGIN_MARK, CR._END_MARK,
        CR._BEGIN_MARK, CR._END_MARK,
        ascii(env_path),
        ascii(json.dumps(payload, ensure_ascii=True)),
        ascii(script_path),
        ascii(expected_sha),
        ascii(script_zb64),
    )


def _check_payload_fence(action: str, payload: Dict[str, Any]) -> None:
    """本机侧第一道双层目录围栏校验（与 VM 侧 enforce_user_fence 形成双端围栏）。"""
    pool_root = str(payload.get("pool_root") or "")
    user = str(payload.get("user") or "")
    if payload.get("automatic"):
        for key in ("remote_spec", "ckpt_remote_spec", "dest_remote_spec"):
            if payload.get(key):
                CDS.enforce_user_fence(payload[key], pool_root=pool_root, user=user, write=True)
    if action in ("pull", "prepare"):
        if payload.get("ckpt_remote_spec") and not str(payload.get("ckpt_dest_dir") or "").strip():
            raise CDS.DriveSyncError("指定了 --ckpt-remote 时必须同时提供 --ckpt-dir", kind="io")
        if payload.get("remote_spec"):
            CDS.enforce_user_fence(str(payload["remote_spec"]), pool_root=pool_root, user=user, write=False)
        if payload.get("ckpt_remote_spec"):
            CDS.enforce_user_fence(str(payload["ckpt_remote_spec"]), pool_root=pool_root, user=user, write=False)
    elif action == "push_ckpt":
        CDS.enforce_user_fence(str(payload.get("ckpt_remote_spec") or ""), pool_root=pool_root, user=user, write=True)
    elif action == "push_out":
        CDS.enforce_user_fence(
            str(payload.get("dest_remote_spec") or ""),
            pool_root=pool_root,
            user=user,
            write=True,
            allow_shared_write=bool(payload.get("allow_shared_write", False)),
        )


def _retry_path(config, server, iid, aid):
    key = json.dumps([config or "", server, iid, aid]).encode()
    return state_root() / "colab_host" / "retry" / hashlib.sha256(key).hexdigest()


def _push_description(payload):
    """只允许原尝试目录和用户项目下的明确目标。不得保存凭据或任意上传参数。"""
    keys = ("dest_remote_spec", "base_dir", "out_dir", "ckpt_dir", "log_file", "run_id", "attempt_id", "pool_root", "user")
    data = {k: payload[k] for k in keys if isinstance(payload.get(k), str) and payload[k]}
    aid = data.get("attempt_id", "")
    if (payload.get("allow_shared_write") or payload.get("root_folder_id") or not data.get("run_id")
            or not re.fullmatch(r"[a-zA-Z0-9_-]+", aid) or not data.get("user") or not data.get("pool_root")):
        return None
    root = Path("/tmp/labmon/leases") / aid
    if data.get("ckpt_dir") != str(root / "ckpt") or data.get("out_dir") != str(root / "out"):
        return None
    for k in ("base_dir", "log_file"):
        if k in data and (".." in Path(data[k]).parts or root not in Path(data[k]).parents):
            return None
    if not data.get("base_dir") or not data.get("dest_remote_spec"):
        return None
    _check_payload_fence("push_out", data)
    return data


def pending_push(config, server, status, pool_root, members, remote):
    path = _retry_path(config, server, status["instance_id"], status["attempt_id"])
    rec = load_json(path, None)
    if not rec or rec.get("remote") != (remote or "").rstrip(":"):
        return None
    data = _push_description(rec["upload"])
    if not data or data["run_id"] != status["instance_id"] or data["attempt_id"] != status["attempt_id"]:
        return None
    if (data["pool_root"] != pool_root or data["user"] != status.get("submitted_by")
            or data["user"] not in members or not status.get("project")):
        return None
    prefix = pool_user_project_path(pool_root, data["user"], status["project"])
    dst = CDS.sanitize_rel_path(data["dest_remote_spec"])
    if dst == prefix or dst.startswith(prefix + "/"):
        return data
    return None


def run_remote_drive_action(
    action: str,
    payload: Dict[str, Any],
    *,
    auth_provider: DriveAuthProvider,
    colab_bin: Optional[str] = None,
    colab_config: Optional[str] = None,
    server: Optional[str] = None,
    runner: Optional[CR.Runner] = None,
    timeout: float = DEFAULT_SYNC_TIMEOUT_S,
    script_path: str = REMOTE_SYNC_SCRIPT,
    managed_check=None,
) -> Dict[str, Any]:
    """经 #1168 安全通道在远端 Colab VM 执行 Drive 同步动作（按需懒下发 + SHA-256 缓存 + 401 刷新重试）。"""
    _check_payload_fence(action, payload)
    exe = EP.find_colab_bin(colab_bin)
    run = CR._default_runner if runner is None else runner
    script_bytes, sha = sync_script_info()
    script_zb64: Optional[str] = None

    def _invoke(auth: Dict[str, Any]) -> Dict[str, Any]:
        nonlocal script_zb64
        safe_payload = dict(payload)
        safe_payload["action"] = action
        safe_payload.pop("access_token", None)
        if not safe_payload.get("root_folder_id"):
            safe_payload["root_folder_id"] = str(auth.get("root_folder_id") or "")
        safe_payload["team_drive"] = str(auth.get("team_drive") or "")
        env = {CDS.TOKEN_ENV_KEY: str(auth["access_token"])}

        for attempt in range(2):
            cur_zb64 = script_zb64
            res = CR.exec_source_with_env(
                run,
                exe,
                lambda ep: _build_remote_stub(
                    env_path=ep,
                    payload=safe_payload,
                    script_path=script_path,
                    expected_sha=sha,
                    script_zb64=cur_zb64,
                ),
                env=env,
                entry="drive_sync",
                colab_config=colab_config,
                server=server,
                timeout=timeout,
            )
            if res.get("need_script") and attempt == 0:
                script_zb64 = base64.b64encode(zlib.compress(script_bytes, 9)).decode("ascii")
                continue
            if not res.get("ok"):
                err_msg = auth_provider.redact(str(res.get("error") or "远端 Drive 同步失败"))
                raise CDS.DriveSyncError(err_msg, kind=str(res.get("kind") or "other"))
            return res
        raise CDS.DriveSyncError("懒下发 drive_sync.py 后仍未完成执行", kind="other")

    if managed_check is not None:
        if not payload.get("automatic") or not server:
            raise DriveAuthError("缺少受管租约")
        return auth_provider.run_with_auth(_invoke, managed_check=managed_check)
    retry = _push_description(payload) if server and action == "push_out" else None
    if not retry:
        return auth_provider.run_with_auth(_invoke)
    path = _retry_path(colab_config, server, retry["run_id"], retry["attempt_id"])
    with CC.session_guard(colab_config, server, deadline=time.monotonic() + timeout):
        write_atomic(path, json.dumps({"remote": auth_provider._explicit_remote or "", "upload": retry}), mode=0o600)
        result = auth_provider.run_with_auth(_invoke)
        # 传输完成时断点可能已推进，只有原尝试的最终回执才能撤销补传。
        if (result.get("ok") is True and result.get("final_ok") is True and result.get("stage") == "ok"
                and all(result.get(k) == retry[k] for k in ("run_id", "attempt_id"))):
            path.unlink(missing_ok=True)
        return result


def run_local_drive_action(
    action: str,
    payload: Dict[str, Any],
    *,
    auth_provider: DriveAuthProvider,
    opener: Optional[urllib.request.OpenerDirector] = None,
) -> Dict[str, Any]:
    """在本机直接运行纯 Python Drive v3 同步（支持成员本机双向取放共享文件夹资产/产物）。"""
    _check_payload_fence(action, payload)
    auth = auth_provider.local_auth(force_refresh=False)
    root_fid = str(payload.get("root_folder_id") or auth.get("root_folder_id") or "")
    client = CDS.DriveV3Client(
        access_token=str(auth["access_token"]),
        quota_project=auth_provider.quota_project,
        strict_paths=bool(payload.get("personal_root")),
        root_folder_id=root_fid,
        team_drive=str(auth.get("team_drive") or ""),
        token_provider=auth_provider.make_token_provider(),
        opener=opener or _LocalDriveOpener(auth_provider),
        max_workers=int(payload.get("max_workers") or CDS.DEFAULT_WORKERS),
    )
    if not auth_provider._explicit_remote and not client.quota_project:
        from .colab_drive_setup import select_project
        quota, _, _ = select_project(client)
        if not quota:
            raise DriveAuthError("请先运行 labmon colab drive-setup 检查配额项目")
    if payload.get("personal_root") and action in ("push_input", "pull") and (action == "push_input" or payload.get("fetch")):
        client.get_folder_capabilities(root_fid)
    if action == "push_input":
        return CDS.action_push_input(client, payload)
    if action == "pull":
        return CDS.action_pull(client, payload)
    if action == "push_ckpt":
        return CDS.action_push_ckpt(client, payload)
    if action == "push_out":
        return CDS.action_push_out(client, payload)
    raise CDS.DriveSyncError(f"未知同步动作：{action!r}", kind="other")


# 供共享池供给侧 `labmon colab host`（#1170/#1171）调用的同步钩子契约
def sync_remote_pull(
    *,
    auth_provider: DriveAuthProvider,
    remote_spec: str,
    dest_dir: str = "/content/work",
    ckpt_remote_spec: str = "",
    ckpt_dest_dir: str = "",
    pool_root: str = "",
    user: str = "",
    root_folder_id: str = "",
    auto_extract: bool = False,
    colab_bin: Optional[str] = None,
    colab_config: Optional[str] = None,
    server: Optional[str] = None,
    runner: Optional[CR.Runner] = None,
    timeout: float = DEFAULT_SYNC_TIMEOUT_S,
) -> Dict[str, Any]:
    return run_remote_drive_action(
        "pull",
        {
            "remote_spec": remote_spec,
            "dest_dir": dest_dir,
            "ckpt_remote_spec": ckpt_remote_spec,
            "ckpt_dest_dir": ckpt_dest_dir,
            "pool_root": pool_root,
            "user": user,
            "root_folder_id": root_folder_id,
            "auto_extract": auto_extract,
        },
        auth_provider=auth_provider,
        colab_bin=colab_bin,
        colab_config=colab_config,
        server=server,
        runner=runner,
        timeout=timeout,
    )


def sync_remote_push_ckpt(
    *,
    auth_provider: DriveAuthProvider,
    ckpt_src_dir: str,
    ckpt_remote_spec: str,
    pool_root: str = "",
    user: str = "",
    run_id: str = "",
    attempt_id: str = "",
    root_folder_id: str = "",
    colab_bin: Optional[str] = None,
    colab_config: Optional[str] = None,
    server: Optional[str] = None,
    runner: Optional[CR.Runner] = None,
    timeout: float = DEFAULT_SYNC_TIMEOUT_S,
) -> Dict[str, Any]:
    return run_remote_drive_action(
        "push_ckpt",
        {
            "ckpt_src_dir": ckpt_src_dir,
            "ckpt_remote_spec": ckpt_remote_spec,
            "pool_root": pool_root,
            "user": user,
            "run_id": run_id,
            "attempt_id": attempt_id,
            "root_folder_id": root_folder_id,
        },
        auth_provider=auth_provider,
        colab_bin=colab_bin,
        colab_config=colab_config,
        server=server,
        runner=runner,
        timeout=timeout,
    )


def sync_remote_push_out(
    *,
    auth_provider: DriveAuthProvider,
    dest_remote_spec: str,
    base_dir: str = "/content/work",
    out_dir: Optional[str] = None,
    log_file: Optional[str] = None,
    ckpt_dir: Optional[str] = None,
    run_id: str = "",
    attempt_id: str = "",
    pool_root: str = "",
    user: str = "",
    root_folder_id: str = "",
    allow_shared_write: bool = False,
    colab_bin: Optional[str] = None,
    colab_config: Optional[str] = None,
    server: Optional[str] = None,
    runner: Optional[CR.Runner] = None,
    timeout: float = DEFAULT_SYNC_TIMEOUT_S,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "dest_remote_spec": dest_remote_spec,
        "base_dir": base_dir,
        "pool_root": pool_root,
        "user": user,
        "run_id": run_id,
        "attempt_id": attempt_id,
        "root_folder_id": root_folder_id,
        "allow_shared_write": allow_shared_write,
    }
    if out_dir:
        payload["out_dir"] = out_dir
    if log_file:
        payload["log_file"] = log_file
    if ckpt_dir:
        payload["ckpt_dir"] = ckpt_dir
    return run_remote_drive_action(
        "push_out",
        payload,
        auth_provider=auth_provider,
        colab_bin=colab_bin,
        colab_config=colab_config,
        server=server,
        runner=runner,
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# 客户端 CLI：`labmon colab drive {pull, push-ckpt, push-out}`
# ---------------------------------------------------------------------------

def _add_common_drive_args(ap: argparse.ArgumentParser) -> None:
    CL.add_colab_args(ap)
    ap.add_argument(
        "--remote",
        default=None,
        help="本机独立 Drive-only rclone 远端名（远端 VM 同步必填，绝不向 VM 下发 Colab 登录令牌；仅 --local 本机操作省略时复用 Colab 登录）",
    )
    ap.add_argument("--root-folder-id", default="", help="可选：覆盖 Drive 根目录文件夹 ID（用于访问原生共享文件夹）")
    ap.add_argument("--pool-root", default="", help="可选：共享池 Drive 根目录（与 --user 成对启用双端路径围栏）")
    ap.add_argument("--user", default="", help="可选：成员用户名（与 --pool-root 成对启用双端路径围栏）")
    ap.add_argument("--run-id", default="", help="可选：当前实例运行标识（与临时 Agent instance_id 对齐，用于释卡握手确认）")
    ap.add_argument("--local", action="store_true", help="在本机直接同步（不经 Colab VM，供成员本机双向取放）")
    ap.add_argument("--workers", type=int, default=CDS.DEFAULT_WORKERS, help="并发传输线程数（默认 4）")
    ap.add_argument("--timeout", type=float, default=DEFAULT_SYNC_TIMEOUT_S, help="单次远端同步超时秒数（默认 300）")


def build_drive_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="labmon colab drive",
        description="纯 Python Google Drive v3 同步与 4-Pass Seqlock 断点协议（短寿命 access_token 仅驻留内存，零 refresh_token 出本机）",
    )
    sub = ap.add_subparsers(dest="action", required=True)

    for action in ("push", "fetch"):
        personal = sub.add_parser(action, help="直传本人项目轻量输入" if action == "push" else "取回本次产物和完整日志")
        personal.add_argument("pool_id")
        personal.add_argument("--project", required=True)
        personal.add_argument("--remote")
        personal.add_argument("--json", action="store_true")
        if action == "push":
            personal.add_argument("source", type=Path)
            personal.add_argument("--drive")
        else:
            personal.add_argument("--job", type=int, required=True)
            personal.add_argument("--attempt-id")
            personal.add_argument("--dst", type=Path, required=True)
    p_pull = sub.add_parser("pull", help="从 Drive 拉取工作目录/资产并按 manifest 恢复最新完整断点")
    _add_common_drive_args(p_pull)
    p_pull.add_argument("--pool", help="本机拉取时自动定位本人共享目录")
    p_pull.add_argument("--src", default="", help="Drive 源路径（如 pool/users/alice/projects/p1 或 pool/shared/datasets/ds.tar）")
    p_pull.add_argument("--dst", default="/content/work", help="目标工作目录（默认 /content/work）")
    p_pull.add_argument("--ckpt-remote", default="", help="可选：Drive 断点目录路径（须同时指定 --ckpt-dir）")
    p_pull.add_argument("--ckpt-dir", default="", help="可选：本地/VM 断点目录路径")
    p_pull.add_argument("--extract", action="store_true", help="拉取单包（.tar/.tar.gz/.zip）后安全自动解压（严格防路径穿越）")

    p_ckpt = sub.add_parser("push-ckpt", help="按 4-Pass Seqlock + Manifest 一致性协议推送断点至 Drive")
    _add_common_drive_args(p_ckpt)
    p_ckpt.add_argument("--ckpt-dir", required=True, help="本地/VM 断点源目录（含 ckpt_meta.json / .sync_token）")
    p_ckpt.add_argument("--ckpt-remote", required=True, help="Drive 目标断点目录路径")
    p_ckpt.add_argument("--attempt-id", default="", help="可选：当前池租约 attempt_id（开启 require_drive_sync 时写入 .sync_state.json 用于收敛校验）")

    p_out = sub.add_parser("push-out", help="上传最终产物与日志并原子提交最终清单（清单失败或空产物不误报成功）")
    _add_common_drive_args(p_out)
    p_out.add_argument("--dst-remote", required=True, help="Drive 目标产物目录路径")
    p_out.add_argument("--base-dir", default="/content/work", help="作业根目录（默认 /content/work）")
    p_out.add_argument("--out-dir", default=None, help="可选：输出产物目录（默认 <base-dir>/output）")
    p_out.add_argument("--log", dest="log_file", default=None, help="可选：作业日志路径（默认 <base-dir>/job.log）")
    p_out.add_argument("--ckpt-dir", default=None, help="可选：断点目录（用于写入 .sync_state.json 随 Agent 上报与释卡握手）")
    p_out.add_argument("--attempt-id", default="", help="可选：当前池租约 attempt_id（开启 require_drive_sync 时写入 .sync_state.json 用于收敛校验）")
    p_out.add_argument("--allow-shared-write", action="store_true", help="显式允许向 <pool_root>/shared/{datasets,weights,envs}/ 写入共享资产")
    return ap


_UPGRADE = ("当前 app_only 授权无法确认跨账号文件。请使用已获完整 Drive 授权的本人后端（--remote），"
            "池主也须完成完整授权。可通过本人共享目录的桌面同步盘或网页应急取回。")


def resolve_personal_drive(pid, provider, *, push=False):
    from . import client
    try:
        rows = client.call("GET", "/api/colab/pools", timeout=30)["pools"]
    except (client.Failed, client.Unreachable):
        raise DriveAuthError("无法获取本人目录，请检查看板登录") from None
    pool = next((p for p in rows if p["pool_id"] == pid), {})
    drive = pool.get("my_drive") or {}
    if drive.get("state") != "shared" or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", drive.get("folder_id") or ""):
        raise DriveAuthError("个人目录尚未共享，请运行 labmon colab pools")
    provider.checked_auth()
    if provider.scope_level != "full" or push and pool.get("drive_scope_level") == "app_only":
        raise DriveAuthError(_UPGRADE)
    return drive


def _package_input(source, tmp):
    limit = 100 << 20
    if source.is_symlink():
        raise DriveAuthError("源码不能是链接")
    if source.is_file() and source.name.lower().endswith((".tar", ".tar.gz", ".tgz", ".zip")):
        if source.stat().st_size > limit:
            raise DriveAuthError("源码包超过 100 MiB，大资产请在 VM 内下载")
        CDS.safe_extract_archive(source, tmp / "src")
        source = tmp / "src"
    if not source.is_dir():
        raise DriveAuthError("请指定源码目录或单个 tar、tgz、tar.gz、zip 包")
    skip = {"jobs.txt", "jobs.env", ".state", ".logs", ".git", ".venv", "venv", "__pycache__", ".env", ".cache", ".ssh", ".aws", ".config",
            ".pytest_cache", ".mypy_cache", "node_modules", "output", "outputs", "results", "data", "datasets",
            "weights", "credentials.json", "token.json", ".netrc", "id_rsa", "id_ed25519", *CDS.MANAGED_TOP_DIRS}
    package = tmp / "source.tar.gz"
    count = total = 0
    with tarfile.open(package, "w:gz", dereference=True) as archive:
        for base, dirs, files in os.walk(source):
            root = Path(base)
            dirs[:] = sorted(d for d in dirs if d not in skip and root / d != tmp and not (root / d).is_symlink())
            for name in sorted(files):
                fp = root / name
                if (name in skip or name.startswith(".env.") or fp.is_symlink() or not fp.is_file()
                        or name.lower().endswith((".key", ".pem", ".p12", ".pt", ".pth", ".safetensors", ".whl", ".pyc"))):
                    continue
                total += fp.stat().st_size
                count += 1
                if total > limit or count > 50000:
                    raise DriveAuthError("轻量源码限 100 MiB 和 5 万个文件，大资产请在 VM 内下载或构建")
                archive.add(fp, arcname=fp.relative_to(source).as_posix(), recursive=False)
    if not count or package.stat().st_size > limit:
        raise DriveAuthError("没有可上传源码或压缩包超过 100 MiB")
    print(f"将直传 {count} 个文件，共 {total} 字节", file=sys.stderr)
    return package


def _personal_command(a, provider, opener):
    from . import client
    try:
        drive = resolve_personal_drive(a.pool_id, provider, push=a.action == "push")
        payload = dict(personal_root=True, root_folder_id=drive["folder_id"])
        project = CDS.validate_ident(a.project, "项目名")
        with tempfile.TemporaryDirectory() as tmp:
            if a.action == "push":
                rel = CDS.strict_relative(a.drive if a.drive is not None else "projects/" + project)
                payload.update(relative_dir=rel, package=str(_package_input(a.source, Path(tmp))))
                action = "push_input"
            else:
                query = dict(project=project, job_id=str(a.job))
                if a.attempt_id:
                    query["attempt_id"] = a.attempt_id
                url = "/api/colab/pools/" + urllib.parse.quote(a.pool_id, safe=":") + "/result?"
                row = client.call("GET", url + urllib.parse.urlencode(query), timeout=30)
                result = row["drive_result"]
                if result["state"] != "confirmed":
                    raise DriveAuthError("本次产物尚未确认交付，状态为 " + result["state"])
                payload.update(fetch=True, remote_spec=CDS.strict_relative(result["relative_dir"]),
                               job_id=a.job, attempt_id=a.attempt_id or row["attempt_id"], dest_dir=str(a.dst),
                               generation=result["generation"], folder_id=result["folder_id"], run_id=result["run_id"])
                action = "pull"
            out = run_local_drive_action(action, payload, auth_provider=provider, opener=opener)
            print(json.dumps(out, ensure_ascii=False) if a.json else
                  ("已直传本人项目源码" if a.action == "push" else "已取回本次产物与完整日志"))
            return 0
    except (OSError, DriveAuthError, CDS.DriveSyncError, client.Failed, client.Unreachable) as exc:
        print(provider.redact(str(exc)), file=sys.stderr)
        return 1


def _personal_pull(pid, payload, provider):
    drive = resolve_personal_drive(pid, provider)
    for key in ("remote_spec", "ckpt_remote_spec"):
        raw = payload[key]
        if not raw:
            continue
        rel = CDS.sanitize_rel_path(raw, allow_remote_prefix=False)
        if not rel or raw.startswith(("/", "\\")) or CDS.strip_remote_name(raw) != raw:
            raise CDS.DriveSyncError("请使用个人目录下的相对路径", kind="fence")
        path = pool_user_path("pool", "self", rel)
        payload[key] = "/".join(CDS.enforce_user_fence(path, pool_root="pool", user="self", write=False)[3:])
    payload.update(personal_root=True, root_folder_id=drive["folder_id"])


def drive_cli(
    argv: Sequence[str],
    *,
    auth_provider: Optional[DriveAuthProvider] = None,
    runner: Optional[CR.Runner] = None,
    opener: Optional[urllib.request.OpenerDirector] = None,
) -> int:
    """成员直传与显式同步命令的统一入口。"""
    ap = build_drive_parser()
    a = ap.parse_args(list(argv))
    if a.action in ("push", "fetch"):
        return _personal_command(a, auth_provider or DriveAuthProvider(remote=a.remote), opener)
    provider = auth_provider or DriveAuthProvider(remote=a.remote, root_folder_id=a.root_folder_id or None,
                                                  credential_source=ColabCredentialSource(a.colab_bin))

    if a.action == "pull":
        if not a.src and not a.ckpt_remote:
            ap.error("pull 至少须提供 --src 或 --ckpt-remote 之一")
        if a.ckpt_remote and not a.ckpt_dir:
            ap.error("指定 --ckpt-remote 时必须同时提供 --ckpt-dir")
        act = "pull"
        payload: Dict[str, Any] = {
            "remote_spec": a.src,
            "dest_dir": a.dst,
            "ckpt_remote_spec": a.ckpt_remote,
            "ckpt_dest_dir": a.ckpt_dir,
            "auto_extract": bool(a.extract),
            "pool_root": a.pool_root,
            "user": a.user,
            "root_folder_id": a.root_folder_id,
            "max_workers": a.workers,
        }
    elif a.action == "push-ckpt":
        act = "push_ckpt"
        payload = {
            "ckpt_src_dir": a.ckpt_dir,
            "ckpt_remote_spec": a.ckpt_remote,
            "pool_root": a.pool_root,
            "user": a.user,
            "run_id": a.run_id,
            "attempt_id": a.attempt_id,
            "root_folder_id": a.root_folder_id,
            "max_workers": a.workers,
        }
    else:
        act = "push_out"
        payload = {
            "dest_remote_spec": a.dst_remote,
            "base_dir": a.base_dir,
            "out_dir": a.out_dir,
            "log_file": a.log_file,
            "ckpt_dir": a.ckpt_dir,
            "run_id": a.run_id,
            "attempt_id": a.attempt_id,
            "root_folder_id": a.root_folder_id,
            "allow_shared_write": bool(a.allow_shared_write),
            "pool_root": a.pool_root,
            "user": a.user,
            "max_workers": a.workers,
        }

    try:
        if act == "pull" and a.pool:
            if not a.local or a.root_folder_id or a.pool_root or a.user:
                ap.error("--pool 仅配合 --local 使用，由看板提供本人根目录")
            _personal_pull(a.pool, payload, provider)
        if a.local:
            res = run_local_drive_action(act, payload, auth_provider=provider, opener=opener)
        else:
            res = run_remote_drive_action(
                act,
                payload,
                auth_provider=provider,
                colab_bin=a.colab_bin,
                colab_config=a.colab_config,
                server=a.server,
                runner=runner,
                timeout=a.timeout,
            )
    except (DriveAuthError, CDS.DriveSyncError) as exc:
        print(f"[labmon] {provider.redact(str(exc))}", file=sys.stderr)
        return 2 if isinstance(exc, CDS.DriveSyncError) and exc.kind in ("fence", "io") else 3
    except (CR.ProbeError, FileNotFoundError) as exc:
        print(f"[labmon] {provider.redact(str(exc))}", file=sys.stderr)
        return 3

    print(json.dumps(res, ensure_ascii=False))
    return 0
