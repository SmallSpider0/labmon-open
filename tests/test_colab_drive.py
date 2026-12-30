"""Issue #1172 纯 Python Google Drive v3 同步、短时 OAuth、4-Pass Seqlock、双层目录围栏与 Agent 交付握手全离线单测。"""
from __future__ import annotations

import ast
import email.message
import hashlib
import io
import json
import ntpath
import os
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from unittest import mock

from labmon import colab_cli as CC
from labmon import colab_drive as CD
from labmon import colab_drive_sync as CDS
from labmon import colab_relay as CR
from labmon import drive_oauth as DO
from labmon import ephemeral as EP
from labmon import labmon_agent as LA
from labmon import workerctl as WCTL
from tests._worker_bundle import worker_bundle
from tests.sizes import LargeTest, MediumTest, SmallTest


def _http_resp(url: str, code: int, body: bytes, headers: Optional[Dict[str, str]] = None) -> Any:
    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    if code >= 300:
        raise urllib.error.HTTPError(url, code, f"HTTP {code}", msg, io.BytesIO(body))
    return urllib.response.addinfourl(io.BytesIO(body), msg, url, code)


class FakeDriveState:
    """内存假 Google Drive v3 服务：支持个人盘/Shared Drive、快捷方式、分页、multipart、308 续传、重名与故障注入。"""

    def __init__(
        self,
        *,
        valid_tokens: Optional[set] = None,
        team_drive: str = "",
        root_folder_id: str = "",
        deny_hard_delete: bool = False,
        page_limit: int = 1000,
    ) -> None:
        self.lock = threading.RLock()
        self.permission_id = "demo-account"
        self.valid_tokens = set(valid_tokens or {"tok-valid-1"})
        self.team_drive = team_drive
        self.deny_hard_delete = deny_hard_delete
        self.page_limit = max(1, int(page_limit))
        self.seq = 0
        self.mod_seq = 0
        self.items: Dict[str, Dict[str, Any]] = {}
        for rid in {x for x in ("root", team_drive, root_folder_id) if x}:
            self.items[rid] = {
                "id": rid, "name": "", "mimeType": CDS.FOLDER_MIME,
                "parents": [], "trashed": False, "data": b"",
            }
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.faults: List[Callable[[str, str, Dict[str, str], bytes], Optional[Tuple[int, bytes, Dict[str, str]]]]] = []
        self.post_faults: List[Callable[[str, str, Dict[str, str], bytes], Optional[Exception]]] = []
        self.requests: List[Tuple[str, str, Dict[str, str]]] = []
        self.upload_calls = 0

    def _new_id(self, prefix: str = "f") -> str:
        self.seq += 1
        return f"{prefix}_{self.seq}"

    def _next_mtime(self) -> str:
        self.mod_seq += 1
        return f"2026-12-15T12:00:{self.mod_seq:02d}.000Z"

    def meta_of(self, item: Dict[str, Any]) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "id": item["id"],
            "name": item["name"],
            "mimeType": item["mimeType"],
            "parents": list(item.get("parents") or []),
            "modifiedTime": item.get("modifiedTime") or self._next_mtime(),
        }
        if item.get("shortcutDetails"):
            out["shortcutDetails"] = dict(item["shortcutDetails"])
        elif item["mimeType"] != CDS.FOLDER_MIME:
            data = item.get("data", b"")
            out["size"] = str(len(data))
            out["md5Checksum"] = hashlib.md5(data).hexdigest()
        return out

    def add_folder(self, parent_id: str, name: str, *, owner: str = "me") -> str:
        with self.lock:
            fid = self._new_id("dir")
            self.items[fid] = {
                "id": fid, "name": name, "mimeType": CDS.FOLDER_MIME,
                "parents": [parent_id] if parent_id else [], "trashed": False,
                "modifiedTime": self._next_mtime(), "data": b"", "owner": owner,
            }
            return fid

    def add_shortcut(self, parent_id: str, name: str, target_id: str, target_mime: str = CDS.FOLDER_MIME) -> str:
        with self.lock:
            fid = self._new_id("sc")
            self.items[fid] = {
                "id": fid, "name": name, "mimeType": CDS.SHORTCUT_MIME,
                "shortcutDetails": {"targetId": target_id, "targetMimeType": target_mime},
                "parents": [parent_id], "trashed": False, "modifiedTime": self._next_mtime(), "data": b"",
            }
            return fid

    def add_file(self, parent_id: str, name: str, data: bytes, *, mtime: Optional[str] = None, owner: str = "me") -> str:
        with self.lock:
            fid = self._new_id("file")
            self.items[fid] = {
                "id": fid, "name": name, "mimeType": "application/octet-stream",
                "parents": [parent_id] if parent_id else [], "trashed": False,
                "modifiedTime": mtime or self._next_mtime(), "data": data, "owner": owner,
            }
            return fid

    def children_named(self, parent_id: str, name: str) -> List[Dict[str, Any]]:
        return [
            it for it in self.items.values()
            if not it.get("trashed") and parent_id in (it.get("parents") or []) and it.get("name") == name
        ]

    def live_files_named(self, name: str) -> List[Dict[str, Any]]:
        return [
            it for it in self.items.values()
            if not it.get("trashed") and it.get("mimeType") != CDS.FOLDER_MIME and it.get("name") == name
        ]

    def _check_auth(self, headers: Dict[str, str]) -> Optional[Tuple[int, bytes, Dict[str, str]]]:
        auth = headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return 401, b'{"error":"missing bearer"}', {}
        tok = auth.split(" ", 1)[1].strip()
        if tok not in self.valid_tokens:
            return 401, f'{{"error":"invalid token {tok}"}}'.encode("utf-8"), {}
        return None

    def _parse_multipart(self, content_type: str, body: bytes) -> Tuple[Dict[str, Any], bytes]:
        m = re.search(r"boundary=([^\s;]+)", content_type)
        assert m, f"missing boundary: {content_type}"
        bnd = ("--" + m.group(1)).encode("utf-8")
        parts = [p for p in body.split(bnd) if p and p not in (b"--\r\n", b"--")]
        meta_raw = parts[0].split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n")
        data_raw = parts[1].split(b"\r\n\r\n", 1)[1]
        if data_raw.endswith(b"\r\n"):
            data_raw = data_raw[:-2]
        return json.loads(meta_raw.decode("utf-8")), data_raw

    def handle(self, method: str, url: str, headers: Dict[str, str], body: bytes) -> Tuple[int, bytes, Dict[str, str]]:
        hdrs = {k.lower(): v for k, v in headers.items()}
        with self.lock:
            self.requests.append((method, url, hdrs))
            auth_err = self._check_auth(hdrs)
            if auth_err is not None:
                return auth_err
            for hook in list(self.faults):
                res = hook(method, url, hdrs, body)
                if res is not None:
                    return res
            parsed = urllib.parse.urlparse(url)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path.startswith("/upload-session/"):
                out = self._handle_resumable_put(parsed.path, hdrs, body)
            elif parsed.path.startswith("/upload/drive/v3/files"):
                out = self._handle_upload(method, parsed.path, qs, hdrs, body)
            elif parsed.path == "/drive/v3/about":
                out = self._handle_about()
            elif parsed.path == "/drive/v3/files/trash" and method == "DELETE":
                for fid in [k for k, v in self.items.items() if v.get("trashed")]:
                    del self.items[fid]
                out = (204, b"", {})
            elif parsed.path.startswith("/drive/v3/files"):
                out = self._handle_files(method, parsed.path, qs, body)
            else:
                out = (404, b'{"error":"unknown path"}', {})
            for phook in list(self.post_faults):
                err = phook(method, url, hdrs, body)
                if err is not None:
                    raise err
            return out

    def _handle_about(self) -> Tuple[int, bytes, Dict[str, str]]:
        in_drive = sum(len(it.get("data", b"")) for it in self.items.values() if not it.get("trashed"))
        in_trash = sum(len(it.get("data", b"")) for it in self.items.values() if it.get("trashed"))
        payload = {
            "user": {"permissionId": self.permission_id},
            "storageQuota": {
                "limit": str(15 * 1024 ** 3),
                "usage": str(in_drive + in_trash),
                "usageInDrive": str(in_drive),
                "usageInDriveTrash": str(in_trash),
            }
        }
        return 200, json.dumps(payload).encode("utf-8"), {}

    def _handle_files(self, method: str, path: str, qs: Dict[str, List[str]], body: bytes) -> Tuple[int, bytes, Dict[str, str]]:
        tail = path[len("/drive/v3/files"):].strip("/")
        if method == "GET" and not tail:
            q = (qs.get("q") or [""])[0]
            m_p = re.search(r"'([^']+)' in parents", q)
            names = re.findall(r"name = '([^']+)'", q)
            only_me = "'me' in owners" in q
            pid = m_p.group(1) if m_p else ""
            all_rows = [
                self.meta_of(it) for it in self.items.values()
                if not it.get("trashed")
                and (not only_me or it.get("owner", "me") == "me")
                and (not pid or pid in (it.get("parents") or []))
                and (not names or it.get("name") in names)
            ]
            start = int((qs.get("pageToken") or ["0"])[0] or "0")
            chunk = all_rows[start:start + self.page_limit]
            resp: Dict[str, Any] = {"files": chunk}
            if start + self.page_limit < len(all_rows):
                resp["nextPageToken"] = str(start + self.page_limit)
            return 200, json.dumps(resp).encode("utf-8"), {}
        if method == "POST" and not tail:
            meta = json.loads(body.decode("utf-8"))
            fid = self._new_id("dir" if meta.get("mimeType") == CDS.FOLDER_MIME else "file")
            it = {
                "id": fid, "name": meta["name"], "mimeType": meta.get("mimeType") or "application/octet-stream",
                "parents": list(meta.get("parents") or []), "trashed": False, "modifiedTime": self._next_mtime(), "data": b"",
            }
            self.items[fid] = it
            return 200, json.dumps(self.meta_of(it)).encode("utf-8"), {}
        if not tail or tail not in self.items:
            return 404, b'{"error":"not found"}', {}
        it = self.items[tail]
        if method == "GET" and (qs.get("alt") or [""])[0] == "media":
            return 200, it.get("data", b""), {}
        if method == "GET":
            return 200, json.dumps(self.meta_of(it)).encode("utf-8"), {}
        if method == "DELETE":
            if self.deny_hard_delete:
                return 403, b'{"error":"insufficientFilePermissions"}', {}
            del self.items[tail]
            return 204, b"", {}
        if method == "PATCH":
            patch = json.loads(body.decode("utf-8"))
            if patch.get("trashed"):
                it["trashed"] = True
            return 200, json.dumps(self.meta_of(it)).encode("utf-8"), {}
        return 405, b'{"error":"method"}', {}

    def _handle_upload(
        self, method: str, path: str, qs: Dict[str, List[str]], hdrs: Dict[str, str], body: bytes,
    ) -> Tuple[int, bytes, Dict[str, str]]:
        self.upload_calls += 1
        utype = (qs.get("uploadType") or [""])[0]
        tail = path[len("/upload/drive/v3/files"):].strip("/")
        if utype == "multipart":
            meta, data = self._parse_multipart(hdrs.get("content-type", ""), body)
            return self._commit_item(tail if method == "PATCH" else None, meta, data)
        if utype == "resumable":
            meta = json.loads(body.decode("utf-8")) if body else {}
            total = int(hdrs.get("x-upload-content-length") or "0")
            sid = self._new_id("sess")
            self.sessions[sid] = {
                "existing_id": tail if method == "PATCH" else None,
                "meta": meta, "total": total, "buf": bytearray(), "committed": None,
            }
            return 200, b"", {"Location": f"https://www.googleapis.com/upload-session/{sid}"}
        return 400, b'{"error":"bad uploadType"}', {}

    def _handle_resumable_put(self, path: str, hdrs: Dict[str, str], body: bytes) -> Tuple[int, bytes, Dict[str, str]]:
        sid = path[len("/upload-session/"):].strip("/")
        sess = self.sessions.get(sid)
        if sess is None:
            return 410, b'{"error":"session gone"}', {}
        if sess["committed"] is not None:
            return 200, json.dumps(sess["committed"]).encode("utf-8"), {}
        cr = hdrs.get("content-range", "")
        if cr.startswith("bytes */"):
            got = len(sess["buf"])
            return (308, b"", {}) if got == 0 else (308, b"", {"Range": f"bytes=0-{got - 1}"})
        m = re.match(r"bytes (\d+)-(\d+)/(\d+)", cr)
        if not m:
            return 400, b'{"error":"bad Content-Range"}', {}
        start, end, total = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if start != len(sess["buf"]) or (end - start + 1) != len(body) or total != sess["total"]:
            return 400, b'{"error":"range mismatch"}', {}
        sess["buf"].extend(body)
        if len(sess["buf"]) >= total:
            code, rbody, rh = self._commit_item(sess["existing_id"], sess["meta"], bytes(sess["buf"]))
            sess["committed"] = json.loads(rbody.decode("utf-8"))
            return code, rbody, rh
        return 308, b"", {"Range": f"bytes=0-{len(sess['buf']) - 1}"}

    def _commit_item(self, existing_id: Optional[str], meta: Dict[str, Any], data: bytes) -> Tuple[int, bytes, Dict[str, str]]:
        if existing_id and existing_id in self.items:
            it = self.items[existing_id]
            it["data"] = data
            it["modifiedTime"] = self._next_mtime()
            return 200, json.dumps(self.meta_of(it)).encode("utf-8"), {}
        fid = self._new_id("file")
        it = {
            "id": fid, "name": meta["name"], "mimeType": "application/octet-stream",
            "parents": list(meta.get("parents") or []), "trashed": False, "modifiedTime": self._next_mtime(), "data": data,
        }
        self.items[fid] = it
        return 200, json.dumps(self.meta_of(it)).encode("utf-8"), {}


def _make_memory_opener(handler_fn: Callable[[urllib.request.Request], Any]) -> urllib.request.OpenerDirector:
    """纯内存 OpenerDirector，彻底绕过系统代理与真实 socket。"""
    class _Handler(urllib.request.BaseHandler):
        def https_open(self, req: urllib.request.Request) -> Any:
            return handler_fn(req)

    opener = urllib.request.OpenerDirector()
    opener.add_handler(_Handler())
    return opener


def _make_drive_opener(state: FakeDriveState) -> urllib.request.OpenerDirector:
    def _dispatch(req: urllib.request.Request) -> Any:
        data = req.data.read() if hasattr(req.data, "read") else (req.data or b"")
        hdrs = dict(req.header_items())
        code, rbody, rh = state.handle(req.get_method(), req.full_url, hdrs, data)
        return _http_resp(req.full_url, code, rbody, rh)

    return _make_memory_opener(_dispatch)


class DriveV3ClientTest(SmallTest):
    """DriveV3Client：边界大小、308 缺失/重复 Range、递增退避、POST 防重名、Shared Drive 根目录与快捷方式。"""

    def _client(self, state: FakeDriveState, **kw: Any) -> CDS.DriveV3Client:
        kw.setdefault("access_token", "tok-valid-1")
        kw.setdefault("opener", _make_drive_opener(state))
        kw.setdefault("sleep", lambda _s: None)
        kw.setdefault("max_workers", 1)
        return CDS.DriveV3Client(**kw)

    def test_win_long_paths(self) -> None:
        for raw, bare in (
            ("C:/src/./old/../a", r"C:\src\a"),
            ("C:\\", "C:\\"),
            (r"\\?\D:\old\..\new", r"D:\new"),
            (r"\??\C:\src", r"C:\src"),
            (r"\\server\share\a\..\b", r"\\server\share\b"),
            (r"\\?\UNC\server\share\b", r"\\server\share\b"),
            (r"\??\UNC\server\share\b", r"\\server\share\b"),
        ):
            with self.subTest(raw=raw):
                path = Path(raw)
                self.assertIs(CDS.win_long_path(path, win=False), path)
                long = CDS.win_long_path(path, win=True)
                expected = "\\\\?\\" + ("UNC\\" + bare[2:] if bare.startswith("\\\\") else bare)
                self.assertEqual(str(long), expected)
                self.assertEqual(CDS.win_long_path(long, win=True), long)
                self.assertEqual(CDS.strip_win_long_prefix(expected), bare)
                self.assertEqual(CDS.strip_win_long_prefix(bare), bare)
        # C: 指该盘当前目录，非 Windows 环境没有对应的盘符工作目录。
        current = os.path.abspath("C:") if os.name == "nt" else "C:"
        self.assertEqual(CDS.strip_win_long_prefix(str(CDS.win_long_path(Path("C:"), win=True))), current)

    def test_path_under_mixed_prefixes(self) -> None:
        for base, child, ok in (
            (r"\\?\C:\root", r"C:\root\file", True),
            (r"C:\root", r"\\?\C:\root2\file", False),
            (r"C:\root", r"\\?\D:\root\file", False),
            (r"\\server\share\root", r"\\?\UNC\server\share\root\file", True),
        ):
            with mock.patch.object(os.path, "realpath", side_effect=[base, child]), \
                    mock.patch.object(os.path, "commonpath", ntpath.commonpath):
                self.assertEqual(CDS._path_under(Path(base), Path(child)), ok)

    def test_win_io_and_errors(self) -> None:
        path = Path("D:/" + "nested/" * 40 + "input.bin")
        long = CDS.win_long_path(path, win=True)
        convert = CDS.win_long_path
        with mock.patch.object(CDS, "win_long_path", lambda p: convert(p, win=True)), \
                mock.patch.object(CDS, "open", create=True, return_value=io.BytesIO(b"ok")) as read:
            self.assertEqual(CDS.compute_file_md5_and_size(path)[1], 2)
            read.assert_called_once_with(long, "rb")
        self.assertTrue(str(long).startswith("\\\\?\\D:\\"))
        error = FileNotFoundError(2, "缺少文件", str(long))
        self.assertNotIn("?", str(CDS.DriveSyncError(f"{long}：{error}")))
        self.assertNotIn("?", CDS.redact_secrets(str(error)))

    def test_download_local_missing_path_does_not_retry(self) -> None:
        state = FakeDriveState()
        fid = state.add_file("root", "data", b"ok")
        cli = self._client(state, sleep=lambda _: self.fail("本地路径错误不应重试"))

        def missing(path, mode):
            raise FileNotFoundError(2, "缺少目录", str(path))

        with tempfile.TemporaryDirectory() as td, mock.patch.object(CDS, "open", missing, create=True):
            with self.assertRaises(CDS.DriveSyncError) as caught:
                cli.download_file(state.items[fid], Path(td) / "data")
            self.assertEqual(caught.exception.kind, "io")

    def test_long_path_package_pull_and_restore(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        with tempfile.TemporaryDirectory() as td:
            root = CDS.win_long_path(Path(td)) / Path(*(["nested" * 8] * 6))
            self.assertGreater(len(str(root)), 260)
            src, tmp, dst = root / "src", root / "tmp", root / "dst"
            (src / "code").mkdir(parents=True)
            (src / "code/main.py").write_bytes(b"pass")
            tmp.mkdir()
            package = CD._package_input(src, tmp)
            with tarfile.open(package) as archive:
                self.assertEqual(archive.getnames(), ["code/main.py"])
            folder = state.add_folder("root", "input")
            state.add_file(folder, package.name, package.read_bytes())
            result = CDS.action_pull(cli, dict(remote_spec="input", dest_dir=str(dst), automatic=True))
            self.assertEqual(result["cwd_rel"], "code")
            self.assertEqual((dst / "code/main.py").read_bytes(), b"pass")
            self.assertFalse((dst / package.name).exists())
            data = b"result"
            fid = state.add_file(folder, "result", data)
            entry = dict(id=fid, size=len(data), md5=hashlib.md5(data).hexdigest())
            CDS._restore_from_manifest(cli, {"files": {"out/result": entry}}, dst, atomic_replace=False)
            self.assertEqual((dst / "out/result").read_bytes(), data)
            self.assertTrue((dst / "code/main.py").is_file())
            with zipfile.ZipFile(tmp / "extra.zip", "w") as archive:
                archive.writestr("code/extra.py", b"pass")
            CDS.safe_extract_archive(tmp / "extra.zip", dst)
            self.assertEqual((dst / "code/extra.py").read_bytes(), b"pass")
            self.assertCountEqual(root.iterdir(), [src, tmp, dst])

    def test_zero_byte_multipart_and_colon_filename_preserved(self) -> None:
        self.assertEqual(CDS.strip_remote_prefix("pool/exp/12:30.ckpt"), ["pool", "exp", "12:30.ckpt"])
        self.assertEqual(CDS.strip_remote_prefix("gdrive:pool/exp/12:30.ckpt"), ["pool", "exp", "12:30.ckpt"])
        state = FakeDriveState()
        cli = self._client(state)
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "12:30.ckpt"
            fp.write_bytes(b"")
            pid = cli.ensure_dir_path(["pool", "exp"])
            r1 = cli.upload_file(fp, pid)
            calls_1 = state.upload_calls
            r2 = cli.upload_file(fp, pid)
            self.assertEqual(r1["id"], r2["id"])
            self.assertEqual(state.upload_calls, calls_1)

    def test_308_missing_range_and_stalled_repeat_bounded_with_backoff(self) -> None:
        state = FakeDriveState()
        delays: List[float] = []
        sent_ranges: List[str] = []

        def _stall_308(method: str, url: str, hdrs: Dict[str, str], _b: bytes) -> Optional[Tuple[int, bytes, Dict[str, str]]]:
            if method == "PUT" and "/upload-session/" in url:
                sent_ranges.append(hdrs.get("content-range", ""))
                # 首次缺少 Range（必须回退偏移 0 而非跳过第一块），随后重复停滞
                return 308, b"", {}
            return None

        state.faults.append(_stall_308)
        cli = self._client(state, multipart_max_bytes=2, resumable_chunk_bytes=4, sleep=delays.append)
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "f.bin"
            fp.write_bytes(b"12345678")
            pid = cli.ensure_dir_path(["u"])
            with self.assertRaises(CDS.DriveSyncError):
                cli.upload_file(fp, pid)
        self.assertTrue(all(r == "bytes 0-3/8" for r in sent_ranges))
        self.assertEqual(len(sent_ranges), CDS.MAX_RETRIES + 1)
        self.assertEqual(len(delays), CDS.MAX_RETRIES)

    def test_resumable_503_reconcile_and_404_rebuild_no_duplicate(self) -> None:
        state = FakeDriveState()
        step = {"503": False, "404": False}

        def _inject(method: str, url: str, hdrs: Dict[str, str], _b: bytes) -> Optional[Tuple[int, bytes, Dict[str, str]]]:
            if method == "PUT" and "/upload-session/" in url and hdrs.get("content-range", "").startswith("bytes 256-"):
                if not step["503"]:
                    step["503"] = True
                    return 503, b'{"error":"backendError"}', {"Retry-After": "0.2"}
                if not step["404"]:
                    step["404"] = True
                    return 404, b'{"error":"gone"}', {}
            return None

        state.faults.append(_inject)
        cli = self._client(state, multipart_max_bytes=64, resumable_chunk_bytes=256)
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "weights.pt"
            payload = os.urandom(600)
            fp.write_bytes(payload)
            pid = cli.ensure_dir_path(["ckpt"])
            res = cli.upload_file(fp, pid)
            self.assertEqual(state.items[res["id"]]["data"], payload)
            self.assertEqual(len(state.children_named(pid, "weights.pt")), 1)

    def test_post_response_lost_reconciles_without_duplicate_and_paginated_find(self) -> None:
        state = FakeDriveState(page_limit=1)
        lost = {"file": False, "dir": False}

        def _drop_after_commit(method: str, url: str, _h: Dict[str, str], _b: bytes) -> Optional[Exception]:
            if method == "POST" and "/upload/drive/v3/files" in url and not lost["file"]:
                lost["file"] = True
                return TimeoutError("response lost")
            if method == "POST" and "/drive/v3/files" in url and not lost["dir"]:
                lost["dir"] = True
                return TimeoutError("dir response lost")
            return None

        state.post_faults.append(_drop_after_commit)
        cli = self._client(state)
        pid = cli.ensure_folder("root", "sub")
        self.assertEqual(len(state.children_named("root", "sub")), 1)
        state.add_file(pid, "dup.txt", b"older", mtime="2026-01-01T00:00:00Z")
        newest_id = state.add_file(pid, "dup.txt", b"newer", mtime="2026-12-01T00:00:00Z")
        found = cli.find_child(pid, "dup.txt", use_cache=False)
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found["id"], newest_id)
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "once.bin"
            fp.write_bytes(b"payload-once")
            res = cli.upload_file(fp, pid)
            self.assertTrue(res["id"])
            self.assertEqual(len(state.children_named(pid, "once.bin")), 1)

    def test_shared_drive_root_folder_precedence_shortcut_and_delete_403_distinction(self) -> None:
        state = FakeDriveState(team_drive="td_01", root_folder_id="sub_root", deny_hard_delete=True)
        cli = self._client(state, team_drive="td_01", root_folder_id="sub_root")
        self.assertEqual(cli.root_id, "sub_root")
        real_pool = state.add_folder("root", "real_pool")
        real_f = state.add_file(real_pool, "a.txt", b"hi")
        state.add_shortcut("sub_root", "pool_link", real_pool, CDS.FOLDER_MIME)
        resolved = cli.resolve_path(["pool_link", "a.txt"], use_cache=False)
        self.assertIsNotNone(resolved)
        assert resolved is not None
        self.assertEqual(resolved["id"], real_f)

        # 限流 403 先重试，权限 403 才降级移入回收站
        rl_once = {"done": False}
        state.faults.append(lambda m, u, _h, _b: (
            rl_once.__setitem__("done", True) or (403, b'{"error":"userRateLimitExceeded"}', {})
        ) if (m == "DELETE" and not rl_once["done"]) else None)
        cli.delete_item(real_f)
        self.assertTrue(rl_once["done"])
        self.assertTrue(state.items[real_f]["trashed"])

    def test_308_oscillating_range_and_meta_backfill_p1_1_4(self) -> None:
        # P1-1：308 返回 Range 在 4 <-> 0 间来回振荡，必须在 MAX_RETRIES 内有界终止
        state = FakeDriveState()
        cli = self._client(state, resumable_chunk_bytes=8, multipart_max_bytes=4)
        flip = {"n": 0}
        state.faults.append(lambda m, u, _h, _b: (
            (308, b"", {"Range": "bytes=0-3"} if (flip.__setitem__("n", flip["n"] + 1) or flip["n"] % 2 == 1) else {})
            if (m == "PUT" and "/upload-session/" in u) else None
        ))
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "osc.bin"
            fp.write_bytes(b"0123456789ABCDEF")
            with self.assertRaises(CDS.DriveSyncError) as ctx:
                cli.upload_file(fp, "root", "osc.bin")
            self.assertEqual(ctx.exception.kind, "network")
            self.assertLessEqual(flip["n"], CDS.MAX_RETRIES + 2)

        # P1-4：上传响应缺失 size/md5Checksum 时通过 get_file_meta 回查补验；回查仍缺则判 manifest 失败
        state2 = FakeDriveState()
        cli2 = self._client(state2)
        orig_meta = state2.meta_of
        drop_on_upload = {"on": True}
        drop_on_get = {"on": False}

        def _meta_hook(it: Dict[str, Any]) -> Dict[str, Any]:
            m = orig_meta(it)
            if drop_on_upload["on"] or drop_on_get["on"]:
                m.pop("md5Checksum", None)
                m.pop("size", None)
            return m

        state2.meta_of = _meta_hook  # type: ignore[method-assign]
        orig_handle_files = state2._handle_files

        def _files_restore(method: str, path: str, qs: Dict[str, List[str]], body: bytes) -> Tuple[int, bytes, Dict[str, str]]:
            prev_u = drop_on_upload["on"]
            if method == "GET" and path.strip("/") != "drive/v3/files":
                drop_on_upload["on"] = False
            try:
                return orig_handle_files(method, path, qs, body)
            finally:
                drop_on_upload["on"] = prev_u

        state2._handle_files = _files_restore  # type: ignore[method-assign]
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "w"
            ckpt = Path(td) / "ck"
            (work / "output").mkdir(parents=True)
            ckpt.mkdir()
            (work / "output" / "res.txt").write_text("ok", encoding="utf-8")
            # 1) get_file_meta 补全有效 md5/size -> 成功交付
            res = CDS.action_push_out(cli2, {"dest_remote_spec": "pool/users/alice/projects/p1/runs/r1", "base_dir": str(work), "ckpt_dir": str(ckpt), "run_id": "inst-1"})
            self.assertEqual(res["marker"], "SYNC_OUT_OK")
            # 2) get_file_meta 仍缺 md5/size -> 判 manifest 错误且 final_ok=False
            drop_on_get["on"] = True
            with self.assertRaises(CDS.DriveSyncError) as ctx2:
                CDS.action_push_out(cli2, {"dest_remote_spec": "pool/users/alice/projects/p1/runs/r2", "base_dir": str(work), "ckpt_dir": str(ckpt), "run_id": "inst-1"})
            self.assertEqual(ctx2.exception.kind, "manifest")
            st_doc = json.loads((ckpt / CDS.SYNC_STATE_FILE).read_text(encoding="utf-8"))
            self.assertFalse(st_doc["final_ok"])

    def test_shortcut_cycle_guard_p2_2(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        root_a = state.add_folder("root", "a")
        sub_b = state.add_folder(root_a, "b")
        state.add_file(sub_b, "ok.txt", b"hello")
        state.add_shortcut(sub_b, "loop_back", root_a, CDS.FOLDER_MIME)
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "dl"
            files = cli.download_tree(root_a, dst)
            self.assertEqual(len(files), 1)
            self.assertEqual((dst / "b" / "ok.txt").read_bytes(), b"hello")
        # 构造 generations/ 下的快捷方式祖先回路，验证 _find_generation_file_ids 不死循环且准确找回目标文件 ID
        gens = state.add_folder(root_a, CDS.GENERATIONS_DIR)
        g1 = state.add_folder(gens, "g1")
        s0 = state.add_folder(g1, "s0")
        f_ckpt = state.add_file(s0, "ckpt.pt", b"W")
        state.add_shortcut(s0, "loop_g1", g1, CDS.FOLDER_MIME)
        ids = CDS._find_generation_file_ids(cli, root_a, rel_files={"s0/ckpt.pt"}, rel_prefixes=(), protected_ids=set())
        self.assertEqual(ids, [f_ckpt])


class SeqlockAndManifestTest(SmallTest):
    """P0-01 不可变 generation、P1-07/08/09/10/11/12/13/15 与 P2-21/26 完整协议测试。"""

    def _client(self, state: FakeDriveState) -> CDS.DriveV3Client:
        return CDS.DriveV3Client(
            access_token="tok-valid-1", opener=_make_drive_opener(state), sleep=lambda _s: None, max_workers=1,
        )

    def _write_slot(self, slot: Path, *, weight: Optional[bytes], log: bytes, seq: int, token: str) -> None:
        slot.mkdir(parents=True, exist_ok=True)
        meta: Dict[str, Any] = {"seq": seq, "log_size": len(log)}
        if weight is not None:
            (slot / "ckpt.pt").write_bytes(weight)
            meta["ckpt_size"] = len(weight)
        (slot / "ckpt_log.jsonl").write_bytes(log)
        (slot / ".seq").write_text(f"{seq}\n", encoding="utf-8")
        (slot / "ckpt_meta.json").write_text(json.dumps(meta), encoding="utf-8")
        (slot.parent / ".sync_token").write_text(token + "\n", encoding="utf-8")

    def test_p0_01_same_token_different_content_creates_new_gen_and_preserves_old(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        remote = "pool/users/alice/projects/p1/checkpoints"
        with tempfile.TemporaryDirectory() as td:
            ckpt = Path(td) / "ckpts"
            self._write_slot(ckpt / "s0", weight=b"OLD_WEIGHT", log=b"l1\n", seq=2, token="same-tok")
            r1 = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ckpt), "ckpt_remote_spec": remote})

            # 同 token、同长度不同内容，并注入 Manifest PATCH 提交失败
            m_item = cli.resolve_path(CDS.strip_remote_prefix(remote) + [CDS.MANIFEST_NAME], use_cache=False)
            assert m_item is not None
            self._write_slot(ckpt / "s0", weight=b"NEW_WEIGHT", log=b"l1\n", seq=4, token="same-tok")
            state.faults.append(lambda m, u, _h, _b: (500, b'{"error":"mfail"}', {}) if (m == "PATCH" and m_item["id"] in u) else None)
            with self.assertRaises(CDS.DriveSyncError):
                CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ckpt), "ckpt_remote_spec": remote})

            state.faults.clear()
            restore = Path(td) / "restore"
            pulled = CDS.action_pull(cli, {"ckpt_remote_spec": remote, "ckpt_dest_dir": str(restore)})
            self.assertEqual(pulled["generation"], r1["generation"])
            self.assertEqual((restore / "s0" / "ckpt.pt").read_bytes(), b"OLD_WEIGHT")

    def test_p1_07_08_manifest_error_propagates_and_token_retry_heals(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        remote = "pool/users/alice/projects/p1/checkpoints"
        with tempfile.TemporaryDirectory() as td:
            ckpt = Path(td) / "ckpts"
            self._write_slot(ckpt / "s0", weight=b"w1", log=b"l1\n", seq=2, token="t1")
            CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ckpt), "ckpt_remote_spec": remote})

            # P1-08：t2 清单提交成功但 .sync_token 失败，二次推送幂等补齐远端 .sync_token
            tok_item0 = cli.resolve_path(CDS.strip_remote_prefix(remote) + [".sync_token"], use_cache=False)
            assert tok_item0 is not None
            self._write_slot(ckpt / "s0", weight=b"w2", log=b"l2\n", seq=4, token="t2")
            fail_tok = {"on": True}
            state.faults.append(lambda m, u, _h, _b: (500, b'{"error":"tf"}', {}) if (fail_tok["on"] and m == "PATCH" and tok_item0["id"] in u) else None)
            with self.assertRaises(CDS.DriveSyncError):
                CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ckpt), "ckpt_remote_spec": remote})
            fail_tok["on"] = False
            r_heal = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ckpt), "ckpt_remote_spec": remote})
            self.assertTrue(r_heal["idempotent"])
            tok_item = cli.resolve_path(CDS.strip_remote_prefix(remote) + [".sync_token"], use_cache=False)
            assert tok_item is not None
            self.assertEqual(cli.download_bytes(str(tok_item["id"])).decode("utf-8").strip(), "t2")

            # P1-07：Manifest 下载网络失败必须传播，绝不降级 download_tree 返回 SYNC_IN_OK
            m_item = cli.resolve_path(CDS.strip_remote_prefix(remote) + [CDS.MANIFEST_NAME], use_cache=False)
            assert m_item is not None
            state.faults.append(lambda m, u, _h, _b: (500, b'{"error":"down"}', {}) if (m == "GET" and m_item["id"] in u) else None)
            with self.assertRaises(CDS.DriveSyncError):
                CDS.action_pull(cli, {"ckpt_remote_spec": remote, "ckpt_dest_dir": str(Path(td) / "bad_r")})

    def test_p1_10_physical_reclaim_of_history_weights_and_purge(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        remote = "pool/users/alice/projects/p1/checkpoints"
        with tempfile.TemporaryDirectory() as td:
            ckpt = Path(td) / "ckpts"
            self._write_slot(ckpt / "s0", weight=b"A" * 500, log=b"l1\n", seq=2, token="t1")
            CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ckpt), "ckpt_remote_spec": remote})
            self._write_slot(ckpt / "s0", weight=b"B" * 600, log=b"l2\n", seq=4, token="t2")
            CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ckpt), "ckpt_remote_spec": remote})
            self.assertEqual(len(state.live_files_named("ckpt.pt")), 2)

            (ckpt / "s0" / "ckpt.pt").unlink()
            (ckpt / "s0" / ".prune_ckpt").write_text("", encoding="utf-8")
            (ckpt / ".sync_token").write_text("t3\n", encoding="utf-8")
            res = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ckpt), "ckpt_remote_spec": remote})
            self.assertEqual(res["prune_errors"], [])
            # 两代历史 ckpt.pt 均已被真实物理回收
            self.assertEqual(len(state.live_files_named("ckpt.pt")), 0)

    def test_p1_11_12_seqlock_strict_checks_and_download_md5_guard(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            slot = root / "s0"
            slot.mkdir()
            # 空 .seq 与声明存在但实际缺失的 ckpt.pt 必须拒绝快照
            (slot / ".seq").write_text("", encoding="utf-8")
            (slot / "ckpt_meta.json").write_text(json.dumps({"seq": 2, "ckpt_size": 20, "log_size": 5}), encoding="utf-8")
            self.assertIsNone(CDS._snapshot_ckpt_dir(slot, root / "snap", max_tries=2, retry_delay=0.0, sleep=lambda _s: None))
            (slot / ".seq").write_text("2\n", encoding="utf-8")
            self.assertIsNone(CDS._snapshot_ckpt_dir(slot, root / "snap", max_tries=2, retry_delay=0.0, sleep=lambda _s: None))

            # P1-12：下载同长度不同 MD5 内容必须报错且不替换正式文件
            fid = state.add_file("root", "w.bin", b"AAAA")
            dst = root / "w.bin"
            dst.write_bytes(b"ORIG")
            bad_item = {"id": fid, "name": "w.bin", "size": "4", "md5Checksum": hashlib.md5(b"BBBB").hexdigest()}
            with self.assertRaises(CDS.DriveSyncError) as ctx:
                cli.download_file(bad_item, dst)
            self.assertEqual(ctx.exception.kind, "manifest")
            self.assertEqual(dst.read_bytes(), b"ORIG")

    def test_p1_13_15_p2_21_26_push_out_empty_excluded_dirs_and_exec_perms(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            empty_base = root / "empty_work"
            empty_base.mkdir()
            with self.assertRaises(CDS.DriveSyncError):
                CDS.action_push_out(cli, {"dest_remote_spec": "pool/users/alice/projects/p1/runs/r0", "base_dir": str(empty_base)})
            with self.assertRaises(CDS.DriveSyncError):
                CDS.action_pull(cli, {"ckpt_remote_spec": "pool/users/alice/projects/p1/checkpoints"})

            # P1-15：pull 项目根排除 checkpoints/ 与 runs/
            proj_id = cli.ensure_dir_path(["pool", "users", "alice", "projects", "p1"])
            state.add_file(proj_id, "train.py", b"print(1)")
            ck_id = cli.ensure_folder(proj_id, "checkpoints")
            state.add_file(ck_id, "huge.pt", b"X" * 100)
            dl_proj = root / "dl_proj"
            CDS.action_pull(cli, {"remote_spec": "pool/users/alice/projects/p1", "dest_dir": str(dl_proj)})
            self.assertTrue((dl_proj / "train.py").is_file())
            self.assertFalse((dl_proj / "checkpoints").exists())

            # P2-26：安全解压恢复可执行位，失败不在目标目录残留
            tar_p = root / "pkg.tar.gz"
            with tarfile.open(tar_p, "w:gz") as tf:
                ti = tarfile.TarInfo("run.sh")
                ti.mode = 0o755
                ti.size = 6
                tf.addfile(ti, io.BytesIO(b"#!/sh\n"))
            out_dir = root / "extracted"
            CDS.safe_extract_archive(tar_p, out_dir)
            self.assertTrue(bool(os.stat(out_dir / "run.sh").st_mode & stat.S_IXUSR))

    def test_manifest_incomplete_and_pull_non_destructive_atomic_p0_2(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1) 缺 md5 的 _manifest.json 必判 manifest 错误，且不清空已有目录
            bad_dir_id = cli.ensure_dir_path(["pool", "users", "alice", "projects", "p1", "bad_ckpt"])
            fid = state.add_file(bad_dir_id, "x.pt", b"DATA")
            bad_m = {"version": 2, "complete": True, "generation": "g1", "files": {"s0/ckpt.pt": {"id": fid, "size": 4}}}
            state.add_file(bad_dir_id, CDS.MANIFEST_NAME, json.dumps(bad_m).encode("utf-8"))
            keep_ck = root / "keep_ck"
            keep_ck.mkdir()
            (keep_ck / "local_old.pt").write_bytes(b"KEEP")
            with self.assertRaises(CDS.DriveSyncError) as ctx:
                CDS.action_pull(cli, {"ckpt_remote_spec": "pool/users/alice/projects/p1/bad_ckpt", "ckpt_dest_dir": str(keep_ck)})
            self.assertEqual(ctx.exception.kind, "manifest")
            self.assertEqual((keep_ck / "local_old.pt").read_bytes(), b"KEEP")

            # 2) _out_manifest.json 拉取到已有代码和 checkpoints 的目录时仅合入产物，绝不清空无关目录
            work_src = root / "work_src"
            (work_src / "output").mkdir(parents=True)
            (work_src / "output" / "metrics.json").write_text('{"acc":0.9}', encoding="utf-8")
            CDS.action_push_out(cli, {"dest_remote_spec": "pool/users/alice/projects/p1/runs/r1", "base_dir": str(work_src), "run_id": "i1"})
            work_dst = root / "work_dst"
            (work_dst / "checkpoints").mkdir(parents=True)
            (work_dst / "train.py").write_text("print('keep')", encoding="utf-8")
            (work_dst / "checkpoints" / "c.pt").write_bytes(b"OLD_CKPT")
            CDS.action_pull(cli, {"remote_spec": "pool/users/alice/projects/p1/runs/r1", "dest_dir": str(work_dst)})
            self.assertEqual((work_dst / "train.py").read_text(encoding="utf-8"), "print('keep')")
            self.assertEqual((work_dst / "checkpoints" / "c.pt").read_bytes(), b"OLD_CKPT")
            self.assertEqual((work_dst / "output" / "metrics.json").read_text(encoding="utf-8"), '{"acc":0.9}')

            # 3) 断点目录原子切换：中途下载失败保旧目录；正常恢复原子替换且无残留 staging/bak
            ck_src = root / "ck_src"
            self._write_slot(ck_src / "s0", weight=b"NEW_W", log=b"nl\n", seq=2, token="t-new")
            CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck_src), "ckpt_remote_spec": "pool/users/alice/projects/p1/ck"})
            ck_dst = root / "ck_dst"
            ck_dst.mkdir()
            (ck_dst / "prev.pt").write_bytes(b"PREV")
            state.faults.append(lambda m, u, _h, _b: (503, b"{}", {}) if (m == "GET" and "alt=media" in u) else None)
            with self.assertRaises(CDS.DriveSyncError):
                CDS.action_pull(cli, {"ckpt_remote_spec": "pool/users/alice/projects/p1/ck", "ckpt_dest_dir": str(ck_dst)})
            self.assertEqual((ck_dst / "prev.pt").read_bytes(), b"PREV")
            state.faults.clear()
            CDS.action_pull(cli, {"ckpt_remote_spec": "pool/users/alice/projects/p1/ck", "ckpt_dest_dir": str(ck_dst)})
            self.assertEqual((ck_dst / "s0" / "ckpt.pt").read_bytes(), b"NEW_W")
            self.assertFalse((ck_dst / "prev.pt").exists())
            leftovers = [p.name for p in root.iterdir() if p.name.startswith("._drive_restore_") or p.name.startswith("._drive_bak_")]
            self.assertEqual(leftovers, [])

    def test_push_out_immutable_gen_and_token_collision_p0_3_p1_2(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        out_remote = "pool/users/alice/projects/p1/runs/exp_immut"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            w1 = root / "w1"
            (w1 / "output").mkdir(parents=True)
            (w1 / "output" / "summary.txt").write_text("VERSION_1", encoding="utf-8")
            r1 = CDS.action_push_out(cli, {"dest_remote_spec": out_remote, "base_dir": str(w1), "run_id": "inst-1"})
            dest_id = cli.resolve_path(CDS.strip_remote_prefix(out_remote), use_cache=False)["id"]  # type: ignore[index]
            om_id = state.children_named(dest_id, CDS.OUT_MANIFEST_NAME)[0]["id"]
            om1 = json.loads(state.items[om_id]["data"].decode("utf-8"))
            old_fid = om1["files"]["output/summary.txt"]["id"]

            # P0-3：第二次 push-out 更新 _out_manifest.json 失败时，旧清单及旧载荷文件必须完好无损
            (w1 / "output" / "summary.txt").write_text("VERSION_2_NEW", encoding="utf-8")
            state.faults.append(lambda m, u, _h, _b: (503, b"{}", {}) if (m == "PATCH" and om_id in u) else None)
            with self.assertRaises(CDS.DriveSyncError):
                CDS.action_push_out(cli, {"dest_remote_spec": out_remote, "base_dir": str(w1), "run_id": "inst-2"})
            state.faults.clear()
            self.assertEqual(state.items[old_fid]["data"], b"VERSION_1")
            dl = root / "dl_v1"
            CDS.action_pull(cli, {"remote_spec": out_remote, "dest_dir": str(dl)})
            self.assertEqual((dl / "output" / "summary.txt").read_text(encoding="utf-8"), "VERSION_1")
            self.assertEqual(r1["marker"], "SYNC_OUT_OK")

            # P1-2：原始 token "a:b" 与 "a-b" 内容相同但 token 不同，不可发生 generation 碰撞误判幂等
            ck = root / "ck_tok"
            ck_remote = "pool/users/alice/projects/p1/ck_tok"
            self._write_slot(ck / "s0", weight=b"SAME_BYTES", log=b"l\n", seq=2, token="a:b")
            p1 = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck), "ckpt_remote_spec": ck_remote})
            (ck / ".sync_token").write_text("a-b\n", encoding="utf-8")
            p2 = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck), "ckpt_remote_spec": ck_remote})
            self.assertNotEqual(p1["generation"], p2["generation"])
            self.assertFalse(p2.get("idempotent"))

    def test_prune_restore_repush_roundtrip_p1_3(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        ck_remote = "pool/users/alice/projects/p1/ck_prune"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ck = root / "ck_src"
            self._write_slot(ck / "s0", weight=b"BIG_WEIGHT_DATA", log=b"log1\n", seq=2, token="tok-1")
            CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck), "ckpt_remote_spec": ck_remote})
            # 裁剪权重：删本地 ckpt.pt 并写 .prune_ckpt -> 推送后远端记录 pruned_slots
            (ck / "s0" / "ckpt.pt").unlink()
            (ck / "s0" / ".prune_ckpt").write_text("done\n", encoding="utf-8")
            (ck / ".sync_token").write_text("tok-2\n", encoding="utf-8")
            r2 = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck), "ckpt_remote_spec": ck_remote})
            self.assertEqual(r2["marker"], "CKPT_SYNC_OK")
            dest_id = cli.resolve_path(CDS.strip_remote_prefix(ck_remote), use_cache=False)["id"]  # type: ignore[index]
            m_id = state.children_named(dest_id, CDS.MANIFEST_NAME)[0]["id"]
            m_doc = json.loads(state.items[m_id]["data"].decode("utf-8"))
            self.assertIn("s0", m_doc.get("pruned_slots") or [])
            # 恢复到新目录 -> 自动重建 s0/.prune_ckpt，且再次 push-ckpt 不会因缺 ckpt.pt 被 Seqlock 拒绝
            ck_restored = root / "ck_restored"
            CDS.action_pull(cli, {"ckpt_remote_spec": ck_remote, "ckpt_dest_dir": str(ck_restored)})
            self.assertTrue((ck_restored / "s0" / ".prune_ckpt").is_file())
            self.assertFalse((ck_restored / "s0" / "ckpt.pt").exists())
            (ck_restored / ".sync_token").write_text("tok-3\n", encoding="utf-8")
            r3 = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck_restored), "ckpt_remote_spec": ck_remote})
            self.assertEqual(r3["marker"], "CKPT_SYNC_OK")

    def test_p0_2_reject_control_tmp_names_and_empty_ckpt_manifest(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ck_dst = root / "ck_existing"
            ck_dst.mkdir()
            (ck_dst / "keep.pt").write_bytes(b"KEEP_LOCAL")
            fid = state.add_file("root", "junk", b"1234")
            md5 = hashlib.md5(b"1234").hexdigest()
            for bad_rel in ("s0/x.tmp", ".purge_remote", "s0/.prune_ckpt", CDS.SYNC_STATE_FILE):
                bad_m = {"version": 1, "generation": "g1", "files": {bad_rel: {"id": fid, "size": 4, "md5": md5}}}
                with self.assertRaises(CDS.DriveSyncError) as ctx:
                    CDS._restore_from_manifest(cli, bad_m, ck_dst, atomic_replace=True)
                self.assertEqual(ctx.exception.kind, "manifest")
                self.assertEqual((ck_dst / "keep.pt").read_bytes(), b"KEEP_LOCAL")
            empty_m = {"version": 1, "generation": "g2", "files": {}}
            with self.assertRaises(CDS.DriveSyncError) as ctx2:
                CDS._restore_from_manifest(cli, empty_m, ck_dst, atomic_replace=True)
            self.assertEqual(ctx2.exception.kind, "manifest")
            self.assertEqual((ck_dst / "keep.pt").read_bytes(), b"KEEP_LOCAL")

    def test_p1_1_root_slot_prune_restore_repush_roundtrip(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        ck_remote = "pool/users/alice/projects/p1/ck_root_slot"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ck = root / "ck_root"
            ck.mkdir()
            (ck / "ckpt.pt").write_bytes(b"ROOT_WEIGHT")
            (ck / "ckpt_log.jsonl").write_bytes(b"rl1\n")
            (ck / ".seq").write_text("2\n", encoding="utf-8")
            (ck / "ckpt_meta.json").write_text(json.dumps({"seq": 2, "ckpt_size": 11, "log_size": 4}), encoding="utf-8")
            (ck / ".sync_token").write_text("rt-1\n", encoding="utf-8")
            CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck), "ckpt_remote_spec": ck_remote})
            # 裁剪根目录槽位权重并再次推送 -> pruned_slots 必须记录 "."
            (ck / "ckpt.pt").unlink()
            (ck / ".prune_ckpt").write_text("pruned\n", encoding="utf-8")
            (ck / ".sync_token").write_text("rt-2\n", encoding="utf-8")
            r2 = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck), "ckpt_remote_spec": ck_remote})
            self.assertEqual(r2["marker"], "CKPT_SYNC_OK")
            dest_id = cli.resolve_path(CDS.strip_remote_prefix(ck_remote), use_cache=False)["id"]  # type: ignore[index]
            m_doc = json.loads(state.items[state.children_named(dest_id, CDS.MANIFEST_NAME)[0]["id"]]["data"].decode("utf-8"))
            self.assertEqual(m_doc.get("pruned_slots"), ["."])
            # 恢复到新目录 -> 重建根 .prune_ckpt，且再次推送成功
            ck_restored = root / "ck_root_restored"
            CDS.action_pull(cli, {"ckpt_remote_spec": ck_remote, "ckpt_dest_dir": str(ck_restored)})
            self.assertTrue((ck_restored / ".prune_ckpt").is_file())
            (ck_restored / ".sync_token").write_text("rt-3\n", encoding="utf-8")
            r3 = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck_restored), "ckpt_remote_spec": ck_remote})
            self.assertEqual(r3["marker"], "CKPT_SYNC_OK")

    def test_p1_2_pull_uncommitted_out_generations_errors(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        out_remote = "pool/users/alice/projects/p1/runs/crashed_first"
        dest_id = cli.ensure_dir_path(CDS.strip_remote_prefix(out_remote))
        gens_id = cli.ensure_folder(dest_id, CDS.GENERATIONS_DIR)
        g1_id = cli.ensure_folder(gens_id, "g1")
        state.add_file(g1_id, "job.log", b"partial")
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(CDS.DriveSyncError) as ctx:
                CDS.action_pull(cli, {"remote_spec": out_remote, "dest_dir": str(Path(td) / "out")})
            self.assertEqual(ctx.exception.kind, "manifest")

    def test_p1_3_p2_1_incomplete_manifest_not_idempotent_and_no_extra_patch(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        ck_remote = "pool/users/alice/projects/p1/ck_idemp"
        with tempfile.TemporaryDirectory() as td:
            ck = Path(td) / "ck"
            self._write_slot(ck / "s0", weight=b"W_IDEMP", log=b"l\n", seq=2, token="t-1")
            CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck), "ckpt_remote_spec": ck_remote})
            dest_id = cli.resolve_path(CDS.strip_remote_prefix(ck_remote), use_cache=False)["id"]  # type: ignore[index]
            m_id = state.children_named(dest_id, CDS.MANIFEST_NAME)[0]["id"]
            # P1-3：人为删除清单条目 md5 -> 再次推送不得判幂等，必须重写修复
            broken = json.loads(state.items[m_id]["data"].decode("utf-8"))
            broken["files"]["s0/ckpt.pt"].pop("md5", None)
            state.items[m_id]["data"] = json.dumps(broken).encode("utf-8")
            r_heal = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck), "ckpt_remote_spec": ck_remote})
            self.assertFalse(r_heal.get("idempotent"))
            healed = json.loads(state.items[m_id]["data"].decode("utf-8"))
            self.assertEqual(len(healed["files"]["s0/ckpt.pt"]["md5"]), 32)
            # P2-1：清单完整且无裁剪时再次幂等推送，不得再向 _manifest.json 发任何 PATCH
            state.requests.clear()
            r_idemp = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck), "ckpt_remote_spec": ck_remote})
            self.assertTrue(r_idemp.get("idempotent"))
            manifest_patches = [req for req in state.requests if req[0] == "PATCH" and m_id in req[1]]
            self.assertEqual(manifest_patches, [])

    def test_r1_p1_seq_and_small_meta_copied_not_hardlinked(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        ck_remote = "pool/users/alice/projects/p1/ck_seq_copy"
        with tempfile.TemporaryDirectory() as td:
            ck = Path(td) / "ck"
            self._write_slot(ck / "s0", weight=b"WEIGHT_V2", log=b"log2\n", seq=2, token="tok-seq2")
            mutated = {"done": False}

            def _overwrite_src_mid_upload(m: str, u: str, _h: Dict[str, str], _b: bytes) -> None:
                # 快照已构建完成正准备上传首个文件时，模拟训练脚本原地覆写源 .seq 为奇数 3 及 meta 为 3
                if not mutated["done"] and m == "POST" and "/upload/drive/v3/files" in u:
                    mutated["done"] = True
                    with open(ck / "s0" / ".seq", "w", encoding="utf-8") as fh:
                        fh.write("3\n")
                    with open(ck / "s0" / "ckpt_meta.json", "w", encoding="utf-8") as fh:
                        fh.write(json.dumps({"seq": 3, "ckpt_size": 9, "log_size": 5}))
                return None

            state.faults.append(_overwrite_src_mid_upload)
            r = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck), "ckpt_remote_spec": ck_remote})
            self.assertEqual(r["marker"], "CKPT_SYNC_OK")
            self.assertTrue(mutated["done"])
            dest_id = cli.resolve_path(CDS.strip_remote_prefix(ck_remote), use_cache=False)["id"]  # type: ignore[index]
            m_doc = json.loads(state.items[state.children_named(dest_id, CDS.MANIFEST_NAME)[0]["id"]]["data"].decode("utf-8"))
            seq_id = m_doc["files"]["s0/.seq"]["id"]
            meta_id = m_doc["files"]["s0/ckpt_meta.json"]["id"]
            self.assertEqual(state.items[seq_id]["data"].decode("utf-8").strip(), "2")
            self.assertEqual(json.loads(state.items[meta_id]["data"].decode("utf-8"))["seq"], 2)

    def test_r1_p2_push_out_when_out_dir_is_base_or_ancestor(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        with tempfile.TemporaryDirectory() as td:
            parent = Path(td) / "workspace"
            sub = parent / "sub"
            sub.mkdir(parents=True)
            (parent / "top.txt").write_text("top", encoding="utf-8")
            (sub / "res.txt").write_text("sub", encoding="utf-8")

            # 1) --out-dir == --base-dir 不得递归复制暂存目录
            r1 = CDS.action_push_out(cli, {
                "dest_remote_spec": "pool/users/alice/projects/p1/runs/same_dir",
                "base_dir": str(sub), "out_dir": str(sub), "run_id": "inst-1",
            })
            self.assertEqual(r1["marker"], "SYNC_OUT_OK")
            d1 = cli.resolve_path(["pool", "users", "alice", "projects", "p1", "runs", "same_dir"], use_cache=False)["id"]  # type: ignore[index]
            om1 = json.loads(state.items[state.children_named(d1, CDS.OUT_MANIFEST_NAME)[0]["id"]]["data"].decode("utf-8"))
            self.assertEqual(sorted(om1["files"].keys()), ["output/res.txt"])

            # 2) --out-dir 为 --base-dir 的祖先目录同样不递归复制暂存目录
            r2 = CDS.action_push_out(cli, {
                "dest_remote_spec": "pool/users/alice/projects/p1/runs/anc_dir",
                "base_dir": str(sub), "out_dir": str(parent), "run_id": "inst-2",
            })
            self.assertEqual(r2["marker"], "SYNC_OUT_OK")
            d2 = cli.resolve_path(["pool", "users", "alice", "projects", "p1", "runs", "anc_dir"], use_cache=False)["id"]  # type: ignore[index]
            om2 = json.loads(state.items[state.children_named(d2, CDS.OUT_MANIFEST_NAME)[0]["id"]]["data"].decode("utf-8"))
            self.assertEqual(sorted(om2["files"].keys()), ["output/sub/res.txt", "output/top.txt"])
            for k in om2["files"]:
                self.assertNotIn("labmon_drive_out_", k)
                self.assertNotIn("._drive_out_stage_", k)

    def test_r2_p1_push_out_preserves_ckpt_error_until_recovered_and_allows_out_retry(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        ck_remote = "pool/users/alice/projects/p1/ck_err_guard"
        out_remote = "pool/users/alice/projects/p1/runs/r_err_guard"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ck, work = root / "ck", root / "work"
            (work / "output").mkdir(parents=True)
            (work / "output" / "a.txt").write_text("out-ok", encoding="utf-8")
            # 1) 旧断点成功提交
            self._write_slot(ck / "s0", weight=b"OLD_W", log=b"l1\n", seq=2, token="tok-same")
            CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck), "ckpt_remote_spec": ck_remote, "run_id": "inst-1"})
            # 2) 同 token 新权重上传 500 失败 -> 写入 ckpt_err_kind="network"
            self._write_slot(ck / "s0", weight=b"NEW_WEIGHT_V2", log=b"l2\n", seq=4, token="tok-same")
            state.faults.append(lambda m, u, _h, _b: (500, b"{}", {}) if "/upload/drive/v3/files" in u else None)
            with self.assertRaises(CDS.DriveSyncError):
                CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck), "ckpt_remote_spec": ck_remote, "run_id": "inst-1"})
            state.faults.clear()
            # 2.5) pull 指向不存在的远端断点目录时未实际恢复断点，严禁清除既有 ckpt_err_kind
            CDS.action_pull(cli, {"ckpt_remote_spec": "pool/users/alice/projects/p1/ck_missing_remote", "ckpt_dest_dir": str(ck)})
            st_after_miss = json.loads((ck / CDS.SYNC_STATE_FILE).read_text(encoding="utf-8"))
            self.assertEqual(st_after_miss.get("ckpt_err_kind"), "network")
            self.assertEqual(st_after_miss.get("stage"), "error")
            # 3) 此时执行 push-out 严禁覆盖未恢复断点错误或置 final_ok=True，Agent 必须阻断释卡
            r_out = CDS.action_push_out(cli, {"dest_remote_spec": out_remote, "base_dir": str(work), "ckpt_dir": str(ck), "run_id": "inst-1"})
            self.assertFalse(r_out["final_ok"])
            ag = LA.EphemeralAgent(
                urls=["https://board.invalid"], project="p1", host_id="colab-t4-1", token="tok",
                agent_token="lma_tok", instance_id="inst-1", worker_dir=td, ckpt_dir=str(ck), sync_wait=0.05,
            )
            ok1, err1 = ag._wait_drive_sync_converged()
            self.assertFalse(ok1)
            self.assertIn("network", err1)
            # 4) 重跑 push-ckpt 恢复成功 -> 清除 ckpt_err_kind；push-out 先败后重试成功 -> Agent 放行
            CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck), "ckpt_remote_spec": ck_remote, "run_id": "inst-1"})
            state.faults.append(lambda m, u, _h, _b: (503, b"{}", {}) if "/upload/drive/v3/files" in u else None)
            with self.assertRaises(CDS.DriveSyncError):
                CDS.action_push_out(cli, {"dest_remote_spec": out_remote, "base_dir": str(work), "ckpt_dir": str(ck), "run_id": "inst-1"})
            state.faults.clear()
            r_out2 = CDS.action_push_out(cli, {"dest_remote_spec": out_remote, "base_dir": str(work), "ckpt_dir": str(ck), "run_id": "inst-1"})
            self.assertTrue(r_out2["final_ok"])
            ok2, _ = ag._wait_drive_sync_converged()
            self.assertTrue(ok2)

    def test_r2_p2_1_push_out_filters_control_tmp_and_rejects_tmp_only(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1) 目录混有 .tmp 文件 / .sync_state.json / .seq、results.tmp/ 目录内合法文件与 ok.txt
            w1 = root / "w1"
            (w1 / "checkpoints").mkdir(parents=True)
            (w1 / "results.tmp").mkdir(parents=True)
            (w1 / "ok.txt").write_text("good", encoding="utf-8")
            (w1 / "results.tmp" / "ok.txt").write_text("in-tmp-dir", encoding="utf-8")
            (w1 / "result.tmp").write_text("temp", encoding="utf-8")
            (w1 / "checkpoints" / CDS.SYNC_STATE_FILE).write_text("{}", encoding="utf-8")
            (w1 / "checkpoints" / ".seq").write_text("2\n", encoding="utf-8")
            out_r1 = "pool/users/alice/projects/p1/runs/filter_ok"
            r1 = CDS.action_push_out(cli, {"dest_remote_spec": out_r1, "base_dir": str(w1), "out_dir": str(w1), "run_id": "i1"})
            self.assertEqual(r1["files"], 2)
            dl1 = root / "dl1"
            CDS.action_pull(cli, {"remote_spec": out_r1, "dest_dir": str(dl1)})
            self.assertEqual((dl1 / "output" / "ok.txt").read_text(encoding="utf-8"), "good")
            self.assertEqual((dl1 / "output" / "results.tmp" / "ok.txt").read_text(encoding="utf-8"), "in-tmp-dir")
            self.assertFalse((dl1 / "output" / "result.tmp").exists())
            # 2) 仅含控制/临时文件 -> 过滤后按空产物拒交
            w2 = root / "w2"
            (w2 / "output").mkdir(parents=True)
            (w2 / "output" / "only.tmp").write_text("temp", encoding="utf-8")
            with self.assertRaises(CDS.DriveSyncError) as ctx:
                CDS.action_push_out(cli, {"dest_remote_spec": "pool/users/alice/projects/p1/runs/tmp_only", "base_dir": str(w2), "run_id": "i2"})
            self.assertEqual(ctx.exception.kind, "io")

    def test_r2_p2_2_root_slot_purge_remote_reclaims_old_weight_and_consumes_marker(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        ck_remote = "pool/users/alice/projects/p1/ck_root_purge"
        with tempfile.TemporaryDirectory() as td:
            ck = Path(td) / "ck_root"
            ck.mkdir()
            (ck / "ckpt.pt").write_bytes(b"ROOT_OLD_WEIGHT")
            (ck / "ckpt_log.jsonl").write_bytes(b"rl1\n")
            (ck / ".seq").write_text("2\n", encoding="utf-8")
            (ck / "ckpt_meta.json").write_text(json.dumps({"seq": 2, "ckpt_size": 15, "log_size": 4}), encoding="utf-8")
            (ck / ".sync_token").write_text("rp-1\n", encoding="utf-8")
            CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck), "ckpt_remote_spec": ck_remote})
            dest_id = cli.resolve_path(CDS.strip_remote_prefix(ck_remote), use_cache=False)["id"]  # type: ignore[index]
            m_id = state.children_named(dest_id, CDS.MANIFEST_NAME)[0]["id"]
            old_w_id = json.loads(state.items[m_id]["data"].decode("utf-8"))["files"]["ckpt.pt"]["id"]
            self.assertIn(old_w_id, state.items)
            # 删根级权重并写根级 .purge_remote -> 再次推送必须物理删除旧权重、保护新清单文件并消耗标记
            (ck / "ckpt.pt").unlink()
            (ck / ".purge_remote").write_text("purge\n", encoding="utf-8")
            (ck / ".sync_token").write_text("rp-2\n", encoding="utf-8")
            r2 = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck), "ckpt_remote_spec": ck_remote})
            self.assertEqual(r2["marker"], "CKPT_SYNC_OK")
            self.assertEqual(r2["prune_errors"], [])
            self.assertNotIn(old_w_id, state.items)
            self.assertFalse((ck / ".purge_remote").exists())
            self.assertTrue((ck / ".prune_ckpt").is_file())
            new_m = json.loads(state.items[m_id]["data"].decode("utf-8"))
            self.assertNotIn("ckpt.pt", new_m["files"])
            self.assertEqual(new_m.get("pruned_slots"), ["."])
            self.assertIn(new_m["files"]["ckpt_log.jsonl"]["id"], state.items)
            # 连续二次推送与恢复到新目录后再推均不报 seqlock
            (ck / ".sync_token").write_text("rp-3\n", encoding="utf-8")
            r3 = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck), "ckpt_remote_spec": ck_remote})
            self.assertEqual(r3["marker"], "CKPT_SYNC_OK")
            ck_pull = Path(td) / "ck_root_pull"
            CDS.action_pull(cli, {"ckpt_remote_spec": ck_remote, "ckpt_dest_dir": str(ck_pull)})
            self.assertTrue((ck_pull / ".prune_ckpt").is_file())
            (ck_pull / ".sync_token").write_text("rp-4\n", encoding="utf-8")
            r4 = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ck_pull), "ckpt_remote_spec": ck_remote})
            self.assertEqual(r4["marker"], "CKPT_SYNC_OK")

    def test_r3_p1_1_dest_dir_symlink_escape_rejected_for_extract_and_pull(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root / "outside"
            outside.mkdir()
            dst = root / "dst"
            dst.mkdir()
            os.symlink(str(outside), str(dst / "sub"))
            os.symlink(str(outside), str(dst / "output"))

            # 1) safe_extract_archive 遇到目标目录内已有外部目录 symlink 必须拒绝且零写入
            tar_p = root / "pkg.tar"
            with tarfile.open(tar_p, "w") as tf:
                ti = tarfile.TarInfo("sub/pwn.txt")
                ti.size = 4
                tf.addfile(ti, io.BytesIO(b"PWN!"))
            with self.assertRaises(CDS.DriveSyncError) as ctx1:
                CDS.safe_extract_archive(tar_p, dst)
            self.assertEqual(ctx1.exception.kind, "io")
            self.assertEqual(list(outside.iterdir()), [])

            # 2) action_pull 产物清单（_out_manifest.json）合入遇到外部目录 symlink 必须拒绝且零写入
            src_w = root / "src_w"
            (src_w / "output").mkdir(parents=True)
            (src_w / "output" / "pwn.txt").write_text("PWN!", encoding="utf-8")
            CDS.action_push_out(cli, {"dest_remote_spec": "pool/users/alice/projects/p1/runs/sym_out", "base_dir": str(src_w), "run_id": "i1"})
            with self.assertRaises(CDS.DriveSyncError) as ctx2:
                CDS.action_pull(cli, {"remote_spec": "pool/users/alice/projects/p1/runs/sym_out", "dest_dir": str(dst)})
            self.assertEqual(ctx2.exception.kind, "io")
            self.assertEqual(list(outside.iterdir()), [])

            # 3) action_pull 普通目录 download_tree 遇到外部目录 symlink 同样拒绝且零写入
            proj_id = cli.ensure_dir_path(["pool", "users", "alice", "projects", "p1_sym"])
            sub_id = cli.ensure_folder(proj_id, "sub")
            state.add_file(sub_id, "pwn.txt", b"PWN!")
            with self.assertRaises(CDS.DriveSyncError) as ctx3:
                CDS.action_pull(cli, {"remote_spec": "pool/users/alice/projects/p1_sym", "dest_dir": str(dst)})
            self.assertEqual(ctx3.exception.kind, "io")
            self.assertEqual(list(outside.iterdir()), [])

    def test_r3_p1_2_legacy_ckpt_pull_uses_atomic_stage_and_preserves_old_on_failure(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        leg_remote = "pool/users/alice/projects/p1/legacy_ck"
        leg_id = cli.ensure_dir_path(CDS.strip_remote_prefix(leg_remote))
        f1 = state.add_file(leg_id, "a_ckpt.pt", b"NEW_WEIGHT_DATA")
        f2 = state.add_file(leg_id, "z_meta.json", b'{"seq":2}')
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ck_dst = root / "ck_dst"
            ck_dst.mkdir()
            (ck_dst / "orig.pt").write_bytes(b"OLD_INTACT")
            # 第 1 个文件下载成功、第 2 个文件下载 503 失败 -> 报错且原断点目录 100% 完好无残留
            state.faults.append(lambda m, u, _h, _b: (503, b"{}", {}) if (m == "GET" and f2 in u and "alt=media" in u) else None)
            with self.assertRaises(CDS.DriveSyncError):
                CDS.action_pull(cli, {"ckpt_remote_spec": leg_remote, "ckpt_dest_dir": str(ck_dst)})
            self.assertEqual((ck_dst / "orig.pt").read_bytes(), b"OLD_INTACT")
            self.assertFalse((ck_dst / "a_ckpt.pt").exists())
            leftovers = [p.name for p in root.iterdir() if ".restore_" in p.name or ".bak_" in p.name]
            self.assertEqual(leftovers, [])
            # 清除故障后再次拉取 -> 原子切换为完整旧格式断点
            state.faults.clear()
            CDS.action_pull(cli, {"ckpt_remote_spec": leg_remote, "ckpt_dest_dir": str(ck_dst)})
            self.assertEqual((ck_dst / "a_ckpt.pt").read_bytes(), b"NEW_WEIGHT_DATA")
            self.assertEqual((ck_dst / "z_meta.json").read_bytes(), b'{"seq":2}')
            self.assertFalse((ck_dst / "orig.pt").exists())
            self.assertTrue(f1 in state.items)


class DriveAuthAndBudgetTest(SmallTest):
    """P1-03 临时 0600 conf 刷新、P1-09 清单 401 穿透、P1-16 8KiB 预算、P2-22/23/24 汇总与缓存。"""

    def test_p1_03_pure_python_oauth_refresh_and_ttl_guard(self) -> None:
        now_box = [1_700_000_000.0]
        seen: Dict[str, Any] = {}

        def _oauth(req: urllib.request.Request) -> Any:
            seen["url"] = req.full_url
            seen["body"] = (req.data or b"").decode("utf-8")
            return _http_resp(
                req.full_url,
                200,
                json.dumps({
                    "access_token": "ya29.fresh-oauth",
                    "expires_in": 3600,
                    "scope": "https://www.googleapis.com/auth/drive",
                }).encode("utf-8"),
                {},
            )

        with tempfile.TemporaryDirectory() as td:
            tok_p = Path(td) / "drive_oauth.json"
            tok_p.write_text(json.dumps({
                "access_token": "ya29.expired",
                "refresh_token": "1//rt-local",
                "expires_at": 1_600_000_000.0,
                "scope": "https://www.googleapis.com/auth/drive",
                "client_id": "12345678-demo.apps.googleusercontent.com",
                "client_secret": "GOCSPX-demo-secret",
            }), encoding="utf-8")
            prov = CD.DriveAuthProvider(
                token_path=tok_p, opener=_make_memory_opener(_oauth), clock=lambda: now_box[0], sleep=lambda _s: None,
            )
            auth = prov.export_vm_auth()
            self.assertEqual(auth["access_token"], "ya29.fresh-oauth")
            self.assertNotIn("refresh_token", auth)
            self.assertNotIn("client_secret", auth)
            self.assertIn("grant_type=refresh_token", seen["body"])
            saved = json.loads(tok_p.read_text(encoding="utf-8"))
            self.assertEqual(saved["access_token"], "ya29.fresh-oauth")
            self.assertEqual(os.stat(tok_p).st_mode & 0o777, 0o600)

    def test_p1_09_manifest_401_preserves_auth_kind_and_triggers_outer_refresh(self) -> None:
        now_box = [1_700_000_000.0]
        oauth_n = {"n": 0}

        def _oauth(req: urllib.request.Request) -> Any:
            oauth_n["n"] += 1
            return _http_resp(
                req.full_url,
                200,
                json.dumps({
                    "access_token": f"ya29.t{oauth_n['n']}",
                    "expires_in": 3600,
                    "scope": "https://www.googleapis.com/auth/drive",
                }).encode(),
                {},
            )

        state = FakeDriveState(valid_tokens={"ya29.t1", "ya29.t2"})
        expired_once = {"done": False}

        def _expire_on_manifest(m: str, u: str, h: Dict[str, str], b: bytes) -> Optional[Tuple[int, bytes, Dict[str, str]]]:
            if m == "POST" and CDS.OUT_MANIFEST_NAME.encode() in b and not expired_once["done"]:
                expired_once["done"] = True
                state.valid_tokens.discard("ya29.t1")
                return 401, b'{"error":"expired"}', {}
            return None

        state.faults.append(_expire_on_manifest)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tok_p = root / "drive_oauth.json"
            tok_p.write_text(json.dumps({
                "access_token": "ya29.old",
                "refresh_token": "1//rt",
                "expires_at": 1_600_000_000.0,
                "scope": "https://www.googleapis.com/auth/drive",
                "client_id": "12345678-c1.apps.googleusercontent.com",
                "client_secret": "GOCSPX-s1",
            }), encoding="utf-8")
            prov = CD.DriveAuthProvider(token_path=tok_p, env={}, opener=_make_memory_opener(_oauth), clock=lambda: now_box[0], sleep=lambda _s: None)
            base = root / "work"
            (base / "output").mkdir(parents=True)
            (base / "output" / "a.txt").write_text("ok", encoding="utf-8")
            res = CD.run_local_drive_action(
                "push_out", {"dest_remote_spec": "pool/users/alice/projects/p1/runs/r1", "base_dir": str(base), "max_workers": 1},
                auth_provider=prov, opener=_make_drive_opener(state),
            )
            self.assertEqual(res["marker"], "SYNC_OUT_OK")
            self.assertEqual(oauth_n["n"], 2)

    def test_p1_16_8kib_budget_and_p2_22_23_24_pool_summary_edge_cases(self) -> None:
        # P1-16：4 成员 × 128 项目经裁剪后 <= 8192 B，保留 CU 与核心按人字节数
        entries = [
            {"Path": f"pool/users/u{u}/projects/proj_{p:03d}/out.bin", "Size": 100 + p, "IsDir": False}
            for u in range(4) for p in range(128)
        ]
        entries.append({"Path": "pool/users/empty_ex_member", "Size": -1, "IsDir": True})
        ps = CD.aggregate_pool_drive_usage(entries, pool_root="pool", members=["u0", "u1", "u2", "u3"], trashed_bytes=99)
        assert ps is not None
        self.assertEqual(ps["by_user"]["empty_ex_member"]["bytes"], 0)
        self.assertFalse(ps["by_user"]["empty_ex_member"]["in_pool"])
        # 显式空成员列表：全部标 in_pool=False
        ps_empty = CD.aggregate_pool_drive_usage(entries, pool_root="pool", members=[], trashed_bytes=0)
        assert ps_empty is not None
        self.assertTrue(all(not v["in_pool"] for v in ps_empty["by_user"].values()))

        payload = {"balance": 50.0, "rate": 2.0, "active": 1, "drive": {"remote": "gdrive", "total_gb": 100.0, "scan": {"at": 1.0, "scope": "full", "projects": {}, "shared": {}, "pool_summary": ps}}}
        fitted = CD.fit_colab_payload_budget(payload, max_bytes=EP.COLAB_MAX_BYTES)
        self.assertLessEqual(len(json.dumps(fitted, ensure_ascii=False).encode("utf-8")), EP.COLAB_MAX_BYTES)
        self.assertEqual(fitted["balance"], 50.0)
        self.assertIn("u0", fitted["drive"]["scan"]["pool_summary"]["by_user"])

        # P2-22：labmon_only 降级扫描正确处理嵌套 labmon/p 且不给未覆盖的顶层 pool 伪造全零
        nested = EP.aggregate_drive_entries([{"Path": "p/users/a/projects/b/f", "Size": 20, "IsDir": False}], scope="labmon_only", at=1.0, pool_root="labmon/p", pool_members=["a"])
        self.assertEqual(nested["pool_summary"]["by_user"]["a"]["bytes"], 20)
        uncovered = EP.aggregate_drive_entries([{"Path": "projects/x/f", "Size": 20, "IsDir": False}], scope="labmon_only", at=1.0, pool_root="labmon_pool", pool_members=["a"])
        self.assertNotIn("pool_summary", uncovered)
        # P2-23：缓存命中时重算成员资格 in_pool 并刷新 trash
        updated = CD.apply_pool_membership(ps, ["u0", "u1"], trashed_bytes=555)
        self.assertEqual(updated["trash"], 555)
        self.assertTrue(updated["by_user"]["u0"]["in_pool"])
        self.assertFalse(updated["by_user"]["u2"]["in_pool"])


class DriveAuthorizationLifecycleTest(MediumTest):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "auth.json"
        self.original = dict(access_token="synthetic-first", refresh_token="synthetic-refresh",
                             client_id="synthetic-client", client_secret="synthetic-secret",
                             scope=DO.DRIVE_SCOPE, expires_at=3200)
        # 无代次的存量授权也必须支持并发刷新。
        self.path.write_text(json.dumps(self.original), encoding="utf-8")
        self.next_login = dict(self.original, access_token="synthetic-next", refresh_token="synthetic-other")
        self.entered, self.release = threading.Event(), threading.Event()
        self.provider = self.make_provider(self.delayed)
        self.provider.local_auth()

    def make_provider(self, handler):
        return CD.DriveAuthProvider(token_path=self.path, clock=lambda: 100, env={},
                                    opener=_make_memory_opener(handler), board_fetcher=lambda: None)

    def response(self, req, token):
        data = dict(access_token=token, expires_in=3000, scope=DO.DRIVE_SCOPE)
        return _http_resp(req.full_url, 200, json.dumps(data).encode(), {})

    def delayed(self, req):
        self.entered.set()
        if not self.release.wait(5):
            raise AssertionError("等待刷新期间的授权操作超时")
        return self.response(req, "synthetic-late")

    def while_refreshing(self, operation, code):
        with ThreadPoolExecutor(max_workers=1) as pool, self.assertNoLogs(level="DEBUG"):
            late = pool.submit(self.provider.local_auth, force_refresh=True)
            try:
                self.assertTrue(self.entered.wait(5))
                operation()
            finally:
                self.release.set()
            with self.assertRaises(CD.DriveAuthError) as ctx:
                late.result(timeout=5)
        self.assertFalse("synthetic-" in str(ctx.exception))
        self.assertEqual(ctx.exception.code, code)
        self.assertTrue(self.provider._cached is None)
        self.assertIsNone(self.provider.granted_scopes)
        self.assertEqual(self.provider.scope_level, "none")

    def test_logout_during_refresh(self):
        self.while_refreshing(lambda: DO.clear_local_token(token_path=self.path), "login_required")
        self.assertFalse(self.path.exists())
        with self.assertRaises(CD.DriveAuthError):
            self.provider.local_auth()

    def test_switch_during_refresh(self):
        self.while_refreshing(lambda: DO.save_local_token(self.next_login, token_path=self.path), "binding_conflict")
        saved = DO.load_local_token(self.path)
        self.assertTrue(all(saved[k] == v for k, v in self.next_login.items()))
        self.assertTrue(self.provider.export_vm_auth()["access_token"] == self.next_login["access_token"])

    def test_two_providers_keep_first_committed_refresh(self):
        other = self.make_provider(lambda req: self.response(req, "synthetic-winner"))
        self.while_refreshing(lambda: other.local_auth(force_refresh=True), "binding_conflict")
        self.assertTrue(DO.load_local_token(self.path)["access_token"] == "synthetic-winner")
        self.assertTrue(self.provider.local_auth() == other.local_auth())
        DO.clear_local_token(token_path=self.path)
        for provider in (self.provider, other):
            self.assertEqual(provider.scope_level, "none")
            self.assertTrue(provider._cached is None)

    def test_401_failed_refresh_cannot_reuse_disk_token_or_hide_switch(self):
        def unauthorized(auth):
            raise CDS.DriveSyncError("模拟拒绝", kind="auth", status=401)

        error = DO.DriveOAuthError(" ".join(self.original[k] for k in ("access_token", "refresh_token", "client_secret")))
        with mock.patch.object(DO, "refresh_access_token", side_effect=error) as refresh, self.assertNoLogs(level="DEBUG"):
            with self.assertRaises(CD.DriveAuthError) as ctx:
                self.provider.run_with_auth(unauthorized)
            self.assertFalse("synthetic-" in str(ctx.exception))
            self.assertTrue(self.provider._cached is None)
            with self.assertRaises(CD.DriveAuthError):
                self.provider.local_auth()
            self.assertEqual(refresh.call_count, 2)
            DO.save_local_token(self.next_login, token_path=self.path)
            self.assertTrue(self.provider.local_auth()["access_token"] == self.next_login["access_token"])

    def test_late_401_does_not_force_refresh_new_login(self):
        provide = self.provider.make_token_provider()
        DO.save_local_token(self.next_login, token_path=self.path)
        with mock.patch.object(DO, "refresh_access_token") as refresh:
            self.assertTrue(provide(True) == self.next_login["access_token"])
            self.assertEqual(refresh.call_count, 0)

    def test_failed_write_does_not_publish_fresh_token(self):
        before = self.path.read_bytes()
        self.release.set()
        with mock.patch.object(DO, "write_atomic", side_effect=PermissionError(str(self.original))):
            with self.assertRaises(CD.DriveAuthError) as ctx:
                self.provider.export_vm_auth(force_refresh=True)
        self.assertFalse("synthetic-" in str(ctx.exception))
        self.assertTrue(self.path.read_bytes() == before)
        self.assertTrue(self.provider._cached is None)
        self.assertFalse(self.provider.managed_scope())

    def test_waiter_rechecks_login_after_wakeup(self):
        def switch():
            flight = self.provider._inflight
            waiting = threading.Event()
            original_wait = flight.done.wait

            def wake(timeout):
                waiting.set()
                ok = original_wait(timeout)
                DO.save_local_token(self.next_login, token_path=self.path)
                return ok

            with mock.patch.object(flight.done, "wait", side_effect=wake):
                follower = pool.submit(self.provider.local_auth)
                self.assertTrue(waiting.wait(5))
                self.release.set()
                return follower.result(timeout=5)

        with ThreadPoolExecutor(max_workers=2) as pool:
            leader = pool.submit(self.provider.local_auth, force_refresh=True)
            self.assertTrue(self.entered.wait(5))
            result = switch()
            leader.result(timeout=5)
        self.assertTrue(result["access_token"] == self.next_login["access_token"])


class ConcurrencyAndAgentHandshakeTest(MediumTest):
    """P1-17 并发强制刷新 Singleflight（含失败共享）+ P0-02 释卡交付握手 + 远端 stub 实测 + zipapp 门禁。"""

    def _run_overlap(
        self,
        prov: CD.DriveAuthProvider,
        entered: threading.Event,
        release: threading.Event,
        fn1: Callable[[], None],
        fn2: Callable[[], None],
    ) -> None:
        entered.clear()
        release.clear()
        t1 = threading.Thread(target=fn1)
        t1.start()
        self.assertTrue(entered.wait(3.0))
        flight = prov._inflight
        assert flight is not None
        orig_wait = flight.done.wait
        follower_waiting = threading.Event()

        def _spy_wait(*a: Any, **kw: Any) -> bool:
            follower_waiting.set()
            return orig_wait(*a, **kw)

        flight.done.wait = _spy_wait  # type: ignore[method-assign]
        t2 = threading.Thread(target=fn2)
        t2.start()
        self.assertTrue(follower_waiting.wait(3.0))
        release.set()
        t1.join(3.0)
        t2.join(3.0)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())

    def test_p1_17_concurrent_force_refresh_singleflight_and_shared_error(self) -> None:
        now_box = [1_700_000_000.0]
        hits = {"n": 0}
        entered = threading.Event()
        release = threading.Event()
        fail_mode = {"fail": False}

        def _oauth(req: urllib.request.Request) -> Any:
            hits["n"] += 1
            entered.set()
            release.wait(timeout=3.0)
            if fail_mode["fail"]:
                return _http_resp(req.full_url, 400, b'{"error":"invalid_grant"}', {})
            return _http_resp(
                req.full_url,
                200,
                json.dumps({
                    "access_token": f"ya29.sf-{hits['n']}",
                    "expires_in": 3600,
                    "scope": "https://www.googleapis.com/auth/drive",
                }).encode(),
                {},
            )

        with tempfile.TemporaryDirectory() as td:
            tok_p = Path(td) / "drive_oauth.json"
            tok_p.write_text(json.dumps({
                "access_token": "ya29.init",
                "refresh_token": "1//rt",
                "expires_at": now_box[0] + 1800,
                "scope": "https://www.googleapis.com/auth/drive",
                "client_id": "12345678-c.apps.googleusercontent.com",
                "client_secret": "GOCSPX-s",
            }), encoding="utf-8")
            prov = CD.DriveAuthProvider(token_path=tok_p, env={}, opener=_make_memory_opener(_oauth), clock=lambda: now_box[0], sleep=lambda _s: None)
            out: List[Any] = []
            self._run_overlap(
                prov, entered, release,
                lambda: out.append(prov.export_vm_auth(force_refresh=True)),
                lambda: out.append(prov.export_vm_auth(force_refresh=True)),
            )
            self.assertEqual(hits["n"], 1)
            self.assertEqual(len(out), 2)
            self.assertEqual(out[0]["access_token"], out[1]["access_token"])

            # 失败共享：两个重叠并发强制刷新遇到 OAuth 400 只发 1 次底层请求，双双收到同一失败
            fail_mode["fail"] = True
            errs: List[BaseException] = []

            def _fail_call() -> None:
                try:
                    prov.export_vm_auth(force_refresh=True)
                except BaseException as exc:
                    errs.append(exc)

            self._run_overlap(prov, entered, release, _fail_call, _fail_call)
            self.assertEqual(hits["n"], 2)
            self.assertEqual(len(errs), 2)
            self.assertIs(errs[0], errs[1])

    def test_p0_02_agent_shutdown_blocks_unassign_until_current_run_final_ok(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ckpt = Path(td) / "ckpts"
            ckpt.mkdir()
            unassigned = {"n": 0}

            def _make_agent(iid: str) -> LA.EphemeralAgent:
                ag = LA.EphemeralAgent(
                    urls=["https://board.invalid"], project="p1", host_id="colab-t4-1", token="tok",
                    agent_token="lma_tok", instance_id=iid, worker_dir=td, ckpt_dir=str(ckpt), sync_wait=0.05,
                    unassign=True, unassign_fn=lambda: unassigned.__setitem__("n", unassigned["n"] + 1) or True,
                )
                ag._op_worker_stop = lambda _p: {"ok": True, "out": "worker 未安装"}  # type: ignore[method-assign]
                ag._flush_pending_tails = lambda **_k: True  # type: ignore[method-assign]
                ag._sync_closing = lambda: True  # type: ignore[method-assign]
                ag._want_unassign = True
                return ag

            # 1) 未开始上传（空目录）禁止释卡
            ag1 = _make_agent("inst-A")
            ag1._shutdown(remote_stop=False, auth_failed=False)
            self.assertFalse(ag1._drained)
            self.assertEqual(unassigned["n"], 0)

            # 2) 上一任务残留 final_ok=True 或新 token 未提交确认均禁止释卡
            CDS.write_sync_state(ckpt / CDS.SYNC_STATE_FILE, stage="ok", last_gen="g1", committed_token="t1", run_id="inst-OLD", final_ok=True)
            (ckpt / ".sync_token").write_text("t2\n", encoding="utf-8")
            ag2 = _make_agent("inst-A")
            ag2._shutdown(remote_stop=False, auth_failed=False)
            self.assertFalse(ag2._drained)
            self.assertEqual(unassigned["n"], 0)

            # 3) 当前 run_id 匹配 + 当前 token 已提交且 final_token/final_gen 匹配 + final_ok=True 放行释卡
            CDS.write_sync_state(
                ckpt / CDS.SYNC_STATE_FILE, stage="ok", last_gen="g2",
                committed_token="t2", run_id="inst-A", final_ok=True, final_token="t2", final_gen="g2",
            )
            ag3 = _make_agent("inst-A")
            ag3._shutdown(remote_stop=False, auth_failed=False)
            self.assertTrue(ag3._drained)
            self.assertEqual(unassigned["n"], 1)

    def test_push_out_needs_committed_token_and_durable_receipt(self):
        state = FakeDriveState()
        cli = CDS.DriveV3Client(access_token="tok-valid-1", opener=_make_drive_opener(state), sleep=lambda _: None, max_workers=1)
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            (work / "output").mkdir()
            (work / "output" / "a.txt").write_text("结果", encoding="utf-8")
            ckpt = work / "ckpt"
            ckpt.mkdir()
            data = dict(dest_remote_spec="pool/users/alice/projects/p1/runs/demo", base_dir=td,
                        ckpt_dir=str(ckpt), run_id="vm", attempt_id="a")
            (ckpt / ".sync_token").write_text("v2", encoding="utf-8")
            path = ckpt / CDS.SYNC_STATE_FILE
            CDS.write_sync_state(path, stage="ok", last_gen="g1", committed_token="v1")
            with self.subTest("断点尚未提交"):
                self.assertFalse(CDS.action_push_out(cli, data)["final_ok"])
            CDS.write_sync_state(path, stage="ok", last_gen="g2", committed_token="v2")
            with mock.patch.object(CDS, "_atomic_write_json", side_effect=OSError("写盘失败")):
                with self.assertRaises(CDS.DriveSyncError):
                    CDS.action_push_out(cli, data)
            self.assertTrue(CDS.action_push_out(cli, data)["final_ok"])

    def test_p0_1_push_out_midflight_ckpt_advance_and_final_gen_mismatch(self) -> None:
        state = FakeDriveState()
        cli = CDS.DriveV3Client(access_token="tok-valid-1", opener=_make_drive_opener(state), sleep=lambda _s: None, max_workers=1)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ckpt = root / "ckpts"
            work = root / "work"
            (work / "output").mkdir(parents=True)
            (work / "output" / "a.txt").write_text("out-v1", encoding="utf-8")
            ckpt.mkdir()
            (ckpt / ".sync_token").write_text("t1\n", encoding="utf-8")
            CDS.write_sync_state(ckpt / CDS.SYNC_STATE_FILE, stage="ok", last_gen="g1", committed_token="t1", run_id="inst-A", final_ok=False)

            # 模拟 push-out 上传期间后台推进了新断点 (g2, t2)
            mutated = {"done": False}

            def _midflight(m: str, u: str, _h: Dict[str, str], _b: bytes) -> None:
                if not mutated["done"] and m == "POST" and "/upload/drive/v3/files" in u:
                    mutated["done"] = True
                    (ckpt / ".sync_token").write_text("t2\n", encoding="utf-8")
                    CDS.write_sync_state(ckpt / CDS.SYNC_STATE_FILE, stage="ok", last_gen="g2", committed_token="t2", run_id="inst-A", final_ok=False)
                return None

            state.faults.append(_midflight)
            res = CDS.action_push_out(cli, {"dest_remote_spec": "pool/users/alice/projects/p1/runs/r_mid", "base_dir": str(work), "ckpt_dir": str(ckpt), "run_id": "inst-A"})
            self.assertFalse(res["final_ok"])
            st = json.loads((ckpt / CDS.SYNC_STATE_FILE).read_text(encoding="utf-8"))
            self.assertFalse(st["final_ok"])
            self.assertEqual(st["final_token"], "")
            self.assertEqual(st["final_gen"], "")
            self.assertEqual(st["last_gen"], "g2")

            # Agent 校验 final_gen == last_gen：token 一致但 final_gen 滞后时仍阻断释卡
            unassigned = {"n": 0}
            CDS.write_sync_state(ckpt / CDS.SYNC_STATE_FILE, stage="ok", last_gen="g2", committed_token="t2", run_id="inst-A", final_ok=True, final_token="t2", final_gen="g1")
            ag = LA.EphemeralAgent(
                urls=["https://board.invalid"], project="p1", host_id="colab-t4-1", token="tok",
                agent_token="lma_tok", instance_id="inst-A", worker_dir=td, ckpt_dir=str(ckpt), sync_wait=0.05,
                unassign=True, unassign_fn=lambda: unassigned.__setitem__("n", unassigned["n"] + 1) or True,
            )
            ag._op_worker_stop = lambda _p: {"ok": True, "out": "worker 未安装"}  # type: ignore[method-assign]
            ag._flush_pending_tails = lambda **_k: True  # type: ignore[method-assign]
            ag._sync_closing = lambda: True  # type: ignore[method-assign]
            ag._want_unassign = True
            ag._shutdown(remote_stop=False, auth_failed=False)
            self.assertEqual(unassigned["n"], 0)
            self.assertIsNotNone(EP._norm_drive_sync({"stage": "ok", "final_ok": True, "final_gen": "g2"}))

    def test_p0_1_stale_final_ok_and_no_run_id_inheritance(self) -> None:
        state = FakeDriveState()
        cli = CDS.DriveV3Client(access_token="tok-valid-1", opener=_make_drive_opener(state), sleep=lambda _s: None, max_workers=1)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ckpt = root / "ckpts"
            work = root / "work"
            (work / "output").mkdir(parents=True)
            (work / "output" / "a.txt").write_text("v1", encoding="utf-8")
            slot = ckpt / "s0"
            slot.mkdir(parents=True)
            (slot / "ckpt.pt").write_bytes(b"W1")
            (slot / "ckpt_log.jsonl").write_bytes(b"l1\n")
            (slot / ".seq").write_text("2\n", encoding="utf-8")
            (slot / "ckpt_meta.json").write_text(json.dumps({"seq": 2, "ckpt_size": 2, "log_size": 3}), encoding="utf-8")
            (ckpt / ".sync_token").write_text("tok-1\n", encoding="utf-8")

            # 先 push-ckpt 再 push-out（inst-A）-> final_ok=True 且 final_token="tok-1"
            CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ckpt), "ckpt_remote_spec": "pool/users/alice/projects/p1/ck", "run_id": "inst-A"})
            CDS.action_push_out(cli, {"dest_remote_spec": "pool/users/alice/projects/p1/runs/r1", "base_dir": str(work), "ckpt_dir": str(ckpt), "run_id": "inst-A"})
            doc1 = json.loads((ckpt / CDS.SYNC_STATE_FILE).read_text(encoding="utf-8"))
            self.assertTrue(doc1["final_ok"])
            self.assertEqual(doc1["final_token"], "tok-1")

            # 同 run_id 随后产生新断点并 push-ckpt -> final_ok 必须复位为 False，禁止靠旧 final_ok 放行释卡
            (ckpt / ".sync_token").write_text("tok-2\n", encoding="utf-8")
            CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ckpt), "ckpt_remote_spec": "pool/users/alice/projects/p1/ck", "run_id": "inst-A"})
            doc2 = json.loads((ckpt / CDS.SYNC_STATE_FILE).read_text(encoding="utf-8"))
            self.assertFalse(doc2["final_ok"])
            self.assertEqual(doc2["final_token"], "")
            unassigned = {"n": 0}
            ag = LA.EphemeralAgent(
                urls=["https://board.invalid"], project="p1", host_id="colab-t4-1", token="tok",
                agent_token="lma_tok", instance_id="inst-A", worker_dir=td, ckpt_dir=str(ckpt), sync_wait=0.05,
                unassign=True, unassign_fn=lambda: unassigned.__setitem__("n", unassigned["n"] + 1) or True,
            )
            ag._op_worker_stop = lambda _p: {"ok": True, "out": "worker 未安装"}  # type: ignore[method-assign]
            ag._flush_pending_tails = lambda **_k: True  # type: ignore[method-assign]
            ag._sync_closing = lambda: True  # type: ignore[method-assign]
            ag._want_unassign = True
            ag._shutdown(remote_stop=False, auth_failed=False)
            self.assertEqual(unassigned["n"], 0)

            # 不传 run_id 的 push-out 绝不继承之前保存的 inst-A
            CDS.action_push_out(cli, {"dest_remote_spec": "pool/users/alice/projects/p1/runs/r2", "base_dir": str(work), "ckpt_dir": str(ckpt)})
            doc3 = json.loads((ckpt / CDS.SYNC_STATE_FILE).read_text(encoding="utf-8"))
            self.assertEqual(doc3["run_id"], "")
            self.assertIsNotNone(EP._norm_drive_sync({"stage": "ok", "final_ok": True, "final_token": "tok-2"}))

    def test_p2_1_singleflight_rechecks_min_ttl_for_follower(self) -> None:
        now_box = [1_700_000_000.0]
        hits = {"n": 0}
        entered = threading.Event()
        release = threading.Event()

        def _oauth(req: urllib.request.Request) -> Any:
            hits["n"] += 1
            if hits["n"] == 1:
                entered.set()
                release.wait(timeout=3.0)
                return _http_resp(
                    req.full_url, 200,
                    json.dumps({"access_token": "ya29.short-1200", "expires_in": 1200, "scope": "https://www.googleapis.com/auth/drive"}).encode(), {},
                )
            return _http_resp(
                req.full_url, 200,
                json.dumps({"access_token": "ya29.long-3600", "expires_in": 3600, "scope": "https://www.googleapis.com/auth/drive"}).encode(), {},
            )

        with tempfile.TemporaryDirectory() as td:
            tok_p = Path(td) / "drive_oauth.json"
            tok_p.write_text(json.dumps({
                "access_token": "ya29.old",
                "refresh_token": "1//rt",
                "expires_at": 1_600_000_000.0,
                "scope": "https://www.googleapis.com/auth/drive",
                "client_id": "12345678-c.apps.googleusercontent.com",
                "client_secret": "GOCSPX-s",
            }), encoding="utf-8")
            prov = CD.DriveAuthProvider(token_path=tok_p, env={}, opener=_make_memory_opener(_oauth), clock=lambda: now_box[0], sleep=lambda _s: None)
            res: Dict[str, Any] = {}
            self._run_overlap(
                prov, entered, release,
                lambda: res.update({"t1": prov.export_vm_auth(min_ttl_s=600)}),
                lambda: res.update({"t2": prov.export_vm_auth(min_ttl_s=3000)}),
            )
            self.assertEqual(hits["n"], 2)
            self.assertEqual(res["t1"]["access_token"], "ya29.short-1200")
            self.assertEqual(res["t2"]["access_token"], "ya29.long-3600")
            self.assertGreaterEqual(res["t2"]["expires_at"] - now_box[0], 3000.0)

    def test_worker_zipapp_excludes_drive_sync_and_ast_py38(self) -> None:
        raw = worker_bundle()
        self.assertLessEqual(len(raw), WCTL.WORKER_ZIPAPP_MAX_BYTES, f"worker_zipapp 超出安全上限：{len(raw)} B")
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            names = set(zf.namelist())
        self.assertNotIn("colab_drive_sync.py", names)
        self.assertNotIn("colab_drive.py", names)
        repo_root = Path(__file__).resolve().parents[1]
        for rel in ("labmon/colab_drive_sync.py", "labmon/colab_drive.py", "labmon/labmon_agent.py"):
            src = (repo_root / rel).read_text(encoding="utf-8")
            ast.parse(src, filename=rel, feature_version=(3, 8))

    def test_p1_push_out_cli_attempt_id_no_ckpt_converges_strict_aid(self) -> None:
        state = FakeDriveState()
        state.valid_tokens.add("ya29.ok")
        now_box = [1_700_000_000.0]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tok_p = root / "drive_oauth.json"
            tok_p.write_text(json.dumps({
                "access_token": "ya29.ok",
                "refresh_token": "1//rt",
                "expires_at": now_box[0] + 3000.0,
                "scope": "https://www.googleapis.com/auth/drive",
            }), encoding="utf-8")
            prov = CD.DriveAuthProvider(token_path=tok_p, env={}, clock=lambda: now_box[0], sleep=lambda _s: None)
            work, ckpt = root / "work", root / "ckpt"
            (work / "output").mkdir(parents=True)
            (work / "output" / "metrics.json").write_text('{"acc":0.95}\n', encoding="utf-8")
            ckpt.mkdir()
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = CD.drive_cli(
                    [
                        "push-out", "--local", "--pool-root", "pool", "--user", "alice",
                        "--run-id", "inst-strict-1", "--attempt-id", "att-strict-1",
                        "--base-dir", str(work), "--ckpt-dir", str(ckpt),
                        "--dst-remote", "pool/users/alice/projects/p1/runs/r1", "--workers", "1",
                    ],
                    auth_provider=prov, opener=_make_drive_opener(state),
                )
            self.assertEqual(rc, 0)
            out_res = json.loads(buf.getvalue().strip())
            st = json.loads((ckpt / CDS.SYNC_STATE_FILE).read_text(encoding="utf-8"))
            self.assertEqual(st["stage"], "ok")
            self.assertTrue(st["final_ok"])
            self.assertEqual(st["run_id"], "inst-strict-1")
            self.assertEqual(st["attempt_id"], "att-strict-1")
            for key in ("stage", "final_ok", "run_id", "attempt_id"):
                self.assertEqual(out_res[key], st[key])
            self.assertEqual(st["final_gen"], out_res["generation"])
            self.assertEqual(st["ckpt_err_kind"], "")
            ag = LA.EphemeralAgent(
                urls=["https://board.invalid"], project="p1", host_id="colab-a100-1", token="tok",
                agent_token="lma_tok", instance_id="inst-strict-1", worker_dir=td, ckpt_dir=str(ckpt), sync_wait=0.05,
            )
            ok_same, err_same = ag._wait_drive_sync_converged(expected_aid="att-strict-1", strict_aid=True)
            self.assertTrue(ok_same, err_same)
            ok_other, _ = ag._wait_drive_sync_converged(expected_aid="att-other", strict_aid=True)
            self.assertFalse(ok_other)

    def test_p1_push_ckpt_and_push_out_attempt_id_preserves_seqlock(self) -> None:
        state = FakeDriveState()
        state.valid_tokens.add("ya29.ok")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tok_p = root / "drive_oauth.json"
            tok_p.write_text(json.dumps({
                "access_token": "ya29.ok",
                "refresh_token": "1//rt",
                "expires_at": 1_700_003_000.0,
                "scope": "https://www.googleapis.com/auth/drive",
            }), encoding="utf-8")
            prov = CD.DriveAuthProvider(token_path=tok_p, env={}, clock=lambda: 1_700_000_000.0, sleep=lambda _s: None)
            work, ckpt = root / "work", root / "ckpt"
            (work / "output").mkdir(parents=True)
            (work / "output" / "res.txt").write_text("done", encoding="utf-8")
            slot = ckpt / "s0"
            slot.mkdir(parents=True)
            (slot / "ckpt.pt").write_bytes(b"W1")
            (slot / "ckpt_log.jsonl").write_bytes(b"l1\n")
            (slot / ".seq").write_text("2\n", encoding="utf-8")
            (slot / "ckpt_meta.json").write_text(json.dumps({"seq": 2, "ckpt_size": 2, "log_size": 3}), encoding="utf-8")
            (ckpt / ".sync_token").write_text("tok-s1\n", encoding="utf-8")
            opener = _make_drive_opener(state)
            with mock.patch("sys.stdout", io.StringIO()):
                rc1 = CD.drive_cli(
                    [
                        "push-ckpt", "--local", "--pool-root", "pool", "--user", "alice",
                        "--run-id", "inst-ck-1", "--attempt-id", "att-ck-1",
                        "--ckpt-dir", str(ckpt), "--ckpt-remote", "pool/users/alice/projects/p1/ck", "--workers", "1",
                    ],
                    auth_provider=prov, opener=opener,
                )
                rc2 = CD.drive_cli(
                    [
                        "push-out", "--local", "--pool-root", "pool", "--user", "alice",
                        "--run-id", "inst-ck-1", "--attempt-id", "att-ck-1",
                        "--base-dir", str(work), "--ckpt-dir", str(ckpt),
                        "--dst-remote", "pool/users/alice/projects/p1/runs/r1", "--workers", "1",
                    ],
                    auth_provider=prov, opener=opener,
                )
            self.assertEqual((rc1, rc2), (0, 0))
            st = json.loads((ckpt / CDS.SYNC_STATE_FILE).read_text(encoding="utf-8"))
            self.assertEqual(st["attempt_id"], "att-ck-1")
            self.assertEqual(st["final_gen"], st["last_gen"])
            self.assertEqual(st["final_token"], "tok-s1")
            ag = LA.EphemeralAgent(
                urls=["https://board.invalid"], project="p1", host_id="colab-a100-1", token="tok",
                agent_token="lma_tok", instance_id="inst-ck-1", worker_dir=td, ckpt_dir=str(ckpt), sync_wait=0.05,
            )
            self.assertEqual(ag._wait_drive_sync_converged(expected_aid="att-ck-1", strict_aid=True), (True, ""))

    def test_p1_drive_attempt_id_env_fallback_and_remote_payload(self) -> None:
        state = FakeDriveState()
        state.valid_tokens.add("ya29.ok")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tok_p = root / "drive_oauth.json"
            tok_p.write_text(json.dumps({
                "access_token": "ya29.ok",
                "refresh_token": "1//rt",
                "expires_at": 1_700_003_000.0,
                "scope": "https://www.googleapis.com/auth/drive",
            }), encoding="utf-8")
            prov = CD.DriveAuthProvider(token_path=tok_p, env={}, clock=lambda: 1_700_000_000.0, sleep=lambda _s: None)
            work, ckpt = root / "work", root / "ckpt"
            (work / "output").mkdir(parents=True)
            (work / "output" / "res.txt").write_text("done", encoding="utf-8")
            ckpt.mkdir()
            cli = CDS.DriveV3Client(access_token="ya29.ok", opener=_make_drive_opener(state), sleep=lambda _s: None, max_workers=1)
            with mock.patch.dict(os.environ, {"LABMON_ATTEMPT_ID": "att-env-2"}, clear=False):
                CDS.action_push_out(cli, {"dest_remote_spec": "pool/users/alice/projects/p1/runs/r2", "base_dir": str(work), "ckpt_dir": str(ckpt), "run_id": "inst-e1"})
            self.assertEqual(json.loads((ckpt / CDS.SYNC_STATE_FILE).read_text(encoding="utf-8"))["attempt_id"], "att-env-2")
            with mock.patch.dict(os.environ, {"LABMON_ATTEMPT_ID": ""}, clear=False):
                CDS.action_push_out(cli, {"dest_remote_spec": "pool/users/alice/projects/p1/runs/r3", "base_dir": str(work), "ckpt_dir": str(ckpt), "run_id": "inst-e1"})
            self.assertNotIn("attempt_id", json.loads((ckpt / CDS.SYNC_STATE_FILE).read_text(encoding="utf-8")))
            seen: List[Dict[str, Any]] = []
            with mock.patch.object(CD, "run_remote_drive_action", side_effect=lambda a, p, **_k: seen.append({"a": a, "p": p}) or {"ok": True}):
                with mock.patch("sys.stdout", io.StringIO()):
                    self.assertEqual(CD.drive_cli(["push-ckpt", "--ckpt-dir", str(ckpt), "--ckpt-remote", "pool/ck", "--attempt-id", "att-rem-1"], auth_provider=prov), 0)
                    self.assertEqual(CD.drive_cli(["push-out", "--dst-remote", "pool/out", "--attempt-id", "att-rem-2"], auth_provider=prov), 0)
                    self.assertEqual(CD.drive_cli(["push-out", "--dst-remote", "pool/out"], auth_provider=prov), 0)
            self.assertEqual([x["p"]["attempt_id"] for x in seen], ["att-rem-1", "att-rem-2", ""])

    def test_drive_cli_help_has_ls_and_no_legacy_remote_flag(self) -> None:
        """#1239：labmon colab drive 提供 ls/push/fetch/pull/push-ckpt/push-out，彻底移除旧 --remote 选项。"""
        import argparse
        ap = CD.build_drive_parser()
        sub_actions = [a for a in ap._actions if isinstance(a, argparse._SubParsersAction)]
        self.assertTrue(sub_actions)
        choices = sub_actions[0].choices
        self.assertIn("ls", choices)
        for sub_name in ("ls", "push", "fetch", "pull", "push-ckpt", "push-out"):
            h = choices[sub_name].format_help()
            self.assertNotIn("--remote", h, sub_name)

    def test_local_drive_opener_uses_shared_helper_and_isolates_env(self) -> None:
        self.assertFalse(hasattr(CD, "_oauth_opener_for_env"))
        seen_proxies: List[Dict[str, str]] = []
        real_opener = DO.oauth_opener_for_env

        def _spy(penv: Mapping[str, str]):
            op = real_opener(penv)
            found = [h for h in op.handlers if isinstance(h, urllib.request.ProxyHandler)]
            seen_proxies.append(dict(found[0].proxies) if found else {})
            return _make_memory_opener(lambda _req: (200, b"{}", {}))

        prov = CD.DriveAuthProvider(env={}, clock=lambda: 1_700_000_000.0, sleep=lambda _s: None)
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://host.example:9999", "HTTPS_PROXY": "http://host.example:9999"}, clear=False), \
             mock.patch.object(urllib.request, "getproxies", side_effect=AssertionError("不应穿透宿主机 getproxies")), \
             mock.patch.object(DO, "oauth_opener_for_env", side_effect=_spy), \
             mock.patch.object(CC, "_platform", return_value="win32"), \
             mock.patch.object(CC, "_proxy_cache", (0, {})), \
             mock.patch.object(CC, "_proxy_known", False):
            with mock.patch.object(urllib.request, "getproxies_registry", return_value={}, create=True):
                CD._LocalDriveOpener(prov).open("https://www.googleapis.com/drive/v3/about", timeout=5.0)
            CC._proxy_cache = (0, {})
            reg = {"http": "http://reg.example:7890", "https": "http://reg.example:7890"}
            with mock.patch.object(urllib.request, "getproxies_registry", return_value=reg, create=True):
                CD._LocalDriveOpener(prov).open("https://www.googleapis.com/drive/v3/about", timeout=5.0)
        self.assertEqual(seen_proxies, [{}, {"http": "http://reg.example:7890", "https": "http://reg.example:7890"}])


class Py38RuntimeAndStubTest(LargeTest):
    """真实 python3.8 编译与核心协议运行 + 远端 stub 实际执行校验。"""

    def test_real_python38_compile_import_and_core_protocol(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        sync_py = repo_root / "labmon" / "colab_drive_sync.py"
        py38 = subprocess.run(["which", "python3.8"], capture_output=True, text=True)
        if py38.returncode != 0 or not py38.stdout.strip():
            self.skipTest("当前环境未安装 python3.8")
        exe = py38.stdout.strip()
        r1 = subprocess.run([exe, "-m", "py_compile", str(sync_py)], capture_output=True, text=True)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        probe = (
            "import importlib.util, io, sys, tarfile, tempfile; from pathlib import Path; "
            "spec = importlib.util.spec_from_file_location('cds', sys.argv[1]); "
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
            "assert m.RESUMABLE_CHUNK_BYTES == 16 * 1024 * 1024; "
            "assert m.parse_308_range({}, 100) == (0, True); "
            "assert m.parse_308_range({'range': 'bytes=0-15'}, 100) == (16, True); "
            "assert m.strip_remote_prefix('pool/exp/12:30.ckpt') == ['pool', 'exp', '12:30.ckpt']; "
            "td = Path(tempfile.mkdtemp()); tp = td / 'a.tar'; "
            "tf = tarfile.open(tp, 'w'); ti = tarfile.TarInfo('x.sh'); ti.mode = 0o755; ti.size = 2; tf.addfile(ti, io.BytesIO(b'ok')); tf.close(); "
            "assert m.safe_extract_archive(tp, td / 'out') == 1"
        )
        r2 = subprocess.run([exe, "-c", probe, str(sync_py)], cwd=str(repo_root), capture_output=True, text=True)
        self.assertEqual(r2.returncode, 0, r2.stderr)

    def test_remote_stub_actually_executes_and_validates_sha_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script_path = root / "drive_sync.py"
            env_file = root / "env.json"
            env_file.write_text(json.dumps({CDS.TOKEN_ENV_KEY: "ya29.secret-stub"}), encoding="utf-8")
            script_bytes, sha = CD.sync_script_info()
            # 首次无脚本 -> 返回 need_script=True 且删除一次性 env_file
            src1 = CD._build_remote_stub(
                env_path=str(env_file), payload={"action": "unknown"},
                script_path=str(script_path), expected_sha=sha, script_zb64=None,
            )
            p1 = subprocess.run([sys.executable, "-c", src1], capture_output=True, text=True)
            self.assertEqual(p1.returncode, 0, p1.stderr)
            self.assertFalse(env_file.exists())
            res1 = CR.parse_marked_json(p1.stdout)
            self.assertTrue(res1.get("need_script"))
            # 携带压缩源码执行 -> 原子写入 script_path 且 SHA-256 精确匹配
            import base64, zlib
            zb64 = base64.b64encode(zlib.compress(script_bytes, 9)).decode("ascii")
            env_file.write_text(json.dumps({CDS.TOKEN_ENV_KEY: "ya29.secret-stub"}), encoding="utf-8")
            src2 = CD._build_remote_stub(
                env_path=str(env_file), payload={"action": "unknown"},
                script_path=str(script_path), expected_sha=sha, script_zb64=zb64,
            )
            p2 = subprocess.run([sys.executable, "-c", src2], capture_output=True, text=True)
            self.assertEqual(p2.returncode, 0, p2.stderr)
            self.assertEqual(hashlib.sha256(script_path.read_bytes()).hexdigest(), sha)
            self.assertNotIn("ya29.secret-stub", p2.stdout + p2.stderr)

    def test_remote_drive_helpers_and_cli_passthrough_colab_auth(self) -> None:
        prov = mock.Mock()
        prov.run_with_auth.side_effect = lambda fn, **_kw: fn({"access_token": "tok"})
        prov.redact.side_effect = lambda s: s
        seen_auth: list[str | None] = []

        def fake_exec(_run, _exe, _build, **kw):
            seen_auth.append(kw.get("colab_auth"))
            return {"ok": True}

        with mock.patch.object(CD.EP, "find_colab_bin", return_value="colab"), \
                mock.patch.object(CD.CR, "exec_source_with_env", side_effect=fake_exec):
            CD.sync_remote_pull(auth_provider=prov, remote_spec="p/in", colab_auth="ADC", server="s1")
            CD.sync_remote_push_ckpt(auth_provider=prov, ckpt_src_dir="/c", ckpt_remote_spec="p/ck", colab_auth="oauth2", server="s1")
            CD.sync_remote_push_out(auth_provider=prov, dest_remote_spec="p/out", colab_auth="adc", server="s1")
            CD.run_remote_drive_action("prepare", {"automatic": True}, auth_provider=prov, colab_auth="adc",
                                       server="s1", managed_check=lambda _a: True)
            with mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(CD.drive_cli(["push-out", "--dst-remote", "p/out", "--colab-auth", "ADC"], auth_provider=prov), 0)
        self.assertEqual(seen_auth, ["ADC", "oauth2", "adc", "adc", "adc", "adc"])
