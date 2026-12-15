"""Issue #1172 纯 Python Google Drive v3 同步、短时 OAuth、4-Pass Seqlock、双层目录围栏与 Agent 心跳全离线单测。"""
from __future__ import annotations

import ast
import email.message
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from labmon import colab_drive as CD
from labmon import colab_drive_sync as CDS
from labmon import colab_relay as CR
from labmon import ephemeral as EP
from labmon import labmon_agent as LA
from labmon import workerctl as WCTL
from tests.sizes import LargeTest, MediumTest, SmallTest


def _http_resp(url: str, code: int, body: bytes, headers: Optional[Dict[str, str]] = None) -> Any:
    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    if code >= 300:
        raise urllib.error.HTTPError(url, code, f"HTTP {code}", msg, io.BytesIO(body))
    return urllib.response.addinfourl(io.BytesIO(body), msg, url, code)


class FakeDriveState:
    """内存假 Google Drive v3 服务：支持个人盘/Shared Drive、multipart、308 分块续传、重名与故障注入。"""

    def __init__(self, *, valid_tokens: Optional[set] = None, team_drive: str = "", deny_hard_delete: bool = False) -> None:
        self.lock = threading.RLock()
        self.valid_tokens = set(valid_tokens or {"tok-valid-1"})
        self.team_drive = team_drive
        self.deny_hard_delete = deny_hard_delete
        self.seq = 0
        self.mod_seq = 0
        root_id = team_drive or "root"
        self.items: Dict[str, Dict[str, Any]] = {
            root_id: {"id": root_id, "name": "", "mimeType": CDS.FOLDER_MIME, "parents": [], "trashed": False, "data": b""},
        }
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.faults: List[Callable[[str, str, Dict[str, str], bytes], Optional[Tuple[int, bytes, Dict[str, str]]]]] = []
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
            "modifiedTime": item.get("modifiedTime") or self._next_mtime(),
        }
        if item["mimeType"] != CDS.FOLDER_MIME:
            data = item.get("data", b"")
            out["size"] = str(len(data))
            out["md5Checksum"] = hashlib.md5(data).hexdigest()
        return out

    def add_folder(self, parent_id: str, name: str) -> str:
        with self.lock:
            fid = self._new_id("dir")
            self.items[fid] = {
                "id": fid, "name": name, "mimeType": CDS.FOLDER_MIME,
                "parents": [parent_id], "trashed": False, "modifiedTime": self._next_mtime(), "data": b"",
            }
            return fid

    def add_file(self, parent_id: str, name: str, data: bytes, *, mtime: Optional[str] = None) -> str:
        with self.lock:
            fid = self._new_id("file")
            self.items[fid] = {
                "id": fid, "name": name, "mimeType": "application/octet-stream",
                "parents": [parent_id], "trashed": False, "modifiedTime": mtime or self._next_mtime(), "data": data,
            }
            return fid

    def children_named(self, parent_id: str, name: str) -> List[Dict[str, Any]]:
        return [
            it for it in self.items.values()
            if not it.get("trashed") and parent_id in (it.get("parents") or []) and it.get("name") == name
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
            for i, hook in enumerate(list(self.faults)):
                res = hook(method, url, hdrs, body)
                if res is not None:
                    return res
            parsed = urllib.parse.urlparse(url)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path.startswith("/upload-session/"):
                return self._handle_resumable_put(parsed.path, hdrs, body)
            if parsed.path.startswith("/upload/drive/v3/files"):
                return self._handle_upload(method, parsed.path, qs, hdrs, body)
            if parsed.path.startswith("/drive/v3/files"):
                return self._handle_files(method, parsed.path, qs, body)
            return 404, b'{"error":"unknown path"}', {}

    def _handle_files(self, method: str, path: str, qs: Dict[str, List[str]], body: bytes) -> Tuple[int, bytes, Dict[str, str]]:
        tail = path[len("/drive/v3/files"):].strip("/")
        if method == "GET" and not tail:
            q = (qs.get("q") or [""])[0]
            m_p = re.search(r"'([^']+)' in parents", q)
            m_n = re.search(r"name = '([^']+)'", q)
            pid = m_p.group(1) if m_p else ""
            want_name = m_n.group(1) if m_n else None
            out = []
            for it in self.items.values():
                if it.get("trashed"):
                    continue
                if pid and pid not in (it.get("parents") or []):
                    continue
                if want_name is not None and it.get("name") != want_name:
                    continue
                out.append(self.meta_of(it))
            return 200, json.dumps({"files": out}).encode("utf-8"), {}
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
            if got == 0:
                return 308, b"", {}
            return 308, b"", {"Range": f"bytes=0-{got - 1}"}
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
    """纯内存 OpenerDirector，彻底绕过系统代理与真实 socket，适合 SmallTest 全离线运行。"""
    class _Handler(urllib.request.BaseHandler):
        def https_open(self, req: urllib.request.Request) -> Any:
            return handler_fn(req)

    opener = urllib.request.OpenerDirector()
    opener.add_handler(_Handler())
    return opener


def _make_drive_opener(state: FakeDriveState) -> urllib.request.OpenerDirector:
    def _dispatch(req: urllib.request.Request) -> Any:
        data = req.data if isinstance(req.data, bytes) else b""
        hdrs = dict(req.header_items())
        code, rbody, rh = state.handle(req.get_method(), req.full_url, hdrs, data)
        return _http_resp(req.full_url, code, rbody, rh)

    return _make_memory_opener(_dispatch)


class DriveV3ClientTest(SmallTest):
    """DriveV3Client：multipart、308 分块续传、故障注入、401 刷新、Shared Drive 与脱敏。"""

    def _client(self, state: FakeDriveState, **kw: Any) -> CDS.DriveV3Client:
        kw.setdefault("access_token", "tok-valid-1")
        kw.setdefault("opener", _make_drive_opener(state))
        kw.setdefault("sleep", lambda _s: None)
        kw.setdefault("max_workers", 1)
        return CDS.DriveV3Client(**kw)

    def test_multipart_upload_and_md5_incremental_skip(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "small.bin"
            fp.write_bytes(b"hello-drive-v3")
            pid = cli.ensure_dir_path(["pool", "u1"])
            r1 = cli.upload_file(fp, pid)
            calls_after_first = state.upload_calls
            r2 = cli.upload_file(fp, pid)
            self.assertEqual(r1["id"], r2["id"])
            self.assertEqual(state.upload_calls, calls_after_first)
            out_p = Path(td) / "dl.bin"
            cli.download_file(r2, out_p)
            self.assertEqual(out_p.read_bytes(), b"hello-drive-v3")

    def test_resumable_308_chunk_resume_after_503_reconcile(self) -> None:
        state = FakeDriveState()
        injected = {"done": False}

        def _fail_second_chunk(method: str, url: str, hdrs: Dict[str, str], _body: bytes) -> Optional[Tuple[int, bytes, Dict[str, str]]]:
            if method == "PUT" and "/upload-session/" in url and hdrs.get("content-range", "").startswith("bytes 512-") and not injected["done"]:
                injected["done"] = True
                return 503, b'{"error":"backendError"}', {}
            return None

        state.faults.append(_fail_second_chunk)
        cli = self._client(state, multipart_max_bytes=100, resumable_chunk_bytes=512)
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "weights.pt"
            payload = os.urandom(1400)
            fp.write_bytes(payload)
            pid = cli.ensure_dir_path(["ckpt"])
            res = cli.upload_file(fp, pid)
            self.assertTrue(injected["done"])
            self.assertEqual(state.items[res["id"]]["data"], payload)
            self.assertEqual(len(state.children_named(pid, "weights.pt")), 1)

    def test_resumable_410_rebuilds_session_without_duplicate(self) -> None:
        state = FakeDriveState()
        killed = {"done": False}

        def _expire_session(method: str, url: str, hdrs: Dict[str, str], _body: bytes) -> Optional[Tuple[int, bytes, Dict[str, str]]]:
            if method == "PUT" and "/upload-session/" in url and hdrs.get("content-range", "").startswith("bytes 256-") and not killed["done"]:
                killed["done"] = True
                return 410, b'{"error":"expired"}', {}
            return None

        state.faults.append(_expire_session)
        cli = self._client(state, multipart_max_bytes=64, resumable_chunk_bytes=256)
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "big.bin"
            payload = b"A" * 700
            fp.write_bytes(payload)
            pid = cli.ensure_dir_path(["runs"])
            res = cli.upload_file(fp, pid)
            self.assertTrue(killed["done"])
            self.assertEqual(state.items[res["id"]]["data"], payload)
            self.assertEqual(len(state.children_named(pid, "big.bin")), 1)

    def test_rate_limit_429_and_403_retry_and_401_token_refresh(self) -> None:
        state = FakeDriveState(valid_tokens={"tok-fresh-2"})
        seq_faults = iter([
            (429, b'{"error":"tooManyRequests"}', {"Retry-After": "0.1"}),
            (403, b'{"error":"userRateLimitExceeded"}', {}),
        ])

        def _inject(method: str, url: str, _hdrs: Dict[str, str], _body: bytes) -> Optional[Tuple[int, bytes, Dict[str, str]]]:
            if method == "GET" and "/drive/v3/files" in url:
                return next(seq_faults, None)
            return None

        state.faults.append(_inject)
        refreshes = {"n": 0}

        def _provider(force: bool) -> str:
            if force:
                refreshes["n"] += 1
            return "tok-fresh-2"

        cli = self._client(state, access_token="tok-expired-1", token_provider=_provider)
        fid = cli.ensure_folder("root", "shared")
        self.assertTrue(fid)
        self.assertEqual(refreshes["n"], 1)

    def test_error_redacts_token_and_shared_drive_trash_fallback(self) -> None:
        state = FakeDriveState(valid_tokens={"tok-secret-999"}, team_drive="td_01", deny_hard_delete=True)
        cli = self._client(state, access_token="tok-secret-999", team_drive="td_01")
        fid = state.add_file("td_01", "old.pt", b"123")
        listed = cli.list_children("td_01", use_cache=False)
        self.assertIn("old.pt", listed)
        cli.delete_item(fid, parent_id="td_01", name="old.pt")
        self.assertTrue(state.items[fid]["trashed"])
        self.assertTrue(any("driveId=td_01" in u and "corpora=drive" in u for m, u, _ in state.requests if m == "GET"))

        bad_cli = self._client(state, access_token="tok-secret-leak-xyz")
        with self.assertRaises(CDS.DriveSyncError) as ctx:
            bad_cli.list_children("td_01", use_cache=False)
        self.assertEqual(ctx.exception.kind, "auth")
        self.assertNotIn("tok-secret-leak-xyz", str(ctx.exception))


class SeqlockAndManifestTest(SmallTest):
    """4-Pass Seqlock、中途崩溃保旧代、同代幂等、Pass 0/3、最终清单与单包防穿越解压。"""

    def _client(self, state: FakeDriveState) -> CDS.DriveV3Client:
        return CDS.DriveV3Client(
            access_token="tok-valid-1", opener=_make_drive_opener(state), sleep=lambda _s: None, max_workers=1,
        )

    def _write_slot(self, slot: Path, *, weight: bytes, log: bytes, seq: int, token: str) -> None:
        slot.mkdir(parents=True, exist_ok=True)
        (slot / "ckpt.pt").write_bytes(weight)
        (slot / "ckpt_log.jsonl").write_bytes(log)
        (slot / ".seq").write_text(f"{seq}\n", encoding="utf-8")
        meta = {"seq": seq, "ckpt_size": len(weight), "log_size": len(log)}
        (slot / "ckpt_meta.json").write_text(json.dumps(meta), encoding="utf-8")
        (slot.parent / ".sync_token").write_text(token + "\n", encoding="utf-8")

    def test_seqlock_waits_for_even_seq_and_no_tmp(self) -> None:
        state = FakeDriveState()
        with tempfile.TemporaryDirectory() as td:
            ckpt = Path(td) / "ckpts"
            slot = ckpt / "s0"
            self._write_slot(slot, weight=b"w2", log=b"l2\n", seq=1, token="step-2")
            (slot / "ckpt.pt.tmp").write_bytes(b"half")
            ticks = {"n": 0}

            def _fake_sleep(_s: float) -> None:
                ticks["n"] += 1
                if ticks["n"] == 1:
                    (slot / "ckpt.pt.tmp").unlink(missing_ok=True)
                    (slot / ".seq").write_text("2\n", encoding="utf-8")
                    meta = json.loads((slot / "ckpt_meta.json").read_text(encoding="utf-8"))
                    meta["seq"] = 2
                    (slot / "ckpt_meta.json").write_text(json.dumps(meta), encoding="utf-8")

            cli = CDS.DriveV3Client(access_token="tok-valid-1", opener=_make_drive_opener(state), sleep=_fake_sleep, max_workers=1)
            res = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ckpt), "ckpt_remote_spec": "pool/users/alice/projects/p1/ckpts"})
            self.assertEqual(res["marker"], "CKPT_SYNC_OK")
            self.assertEqual(ticks["n"], 1)

    def test_crash_mid_pass1_preserves_previous_generation_and_idempotent_retry(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        remote = "pool/users/alice/projects/p1/ckpts"
        with tempfile.TemporaryDirectory() as td:
            ckpt = Path(td) / "ckpts"
            self._write_slot(ckpt / "s0", weight=b"gen1-weight", log=b"g1\n", seq=2, token="tok-gen1")
            r1 = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ckpt), "ckpt_remote_spec": remote})
            calls_1 = state.upload_calls
            r1_dup = CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ckpt), "ckpt_remote_spec": remote})
            self.assertTrue(r1_dup["idempotent"])
            self.assertEqual(state.upload_calls, calls_1)

            self._write_slot(ckpt / "s0", weight=b"gen2-weight-broken", log=b"g2\n", seq=4, token="tok-gen2")
            state.faults.append(lambda m, u, _h, b: (500, b'{"error":"boom"}', {}) if (m in ("POST", "PATCH") and b"gen2-weight-broken" in b) else None)
            with self.assertRaises(CDS.DriveSyncError):
                CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ckpt), "ckpt_remote_spec": remote})

            state.faults.clear()
            restore_dir = Path(td) / "restored"
            pulled = CDS.action_pull(cli, {"ckpt_remote_spec": remote, "ckpt_dest_dir": str(restore_dir)})
            self.assertEqual(pulled["generation"], r1["generation"])
            self.assertEqual((restore_dir / "s0" / "ckpt.pt").read_bytes(), b"gen1-weight")

    def test_pass0_purge_and_pass3_prune_remote_weights(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        remote = "pool/users/alice/projects/p1/ckpts"
        with tempfile.TemporaryDirectory() as td:
            ckpt = Path(td) / "ckpts"
            self._write_slot(ckpt / "s0", weight=b"heavy-weight", log=b"line1\n", seq=2, token="tok-1")
            CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ckpt), "ckpt_remote_spec": remote})
            (ckpt / "s0" / "ckpt.pt").unlink()
            (ckpt / "s0" / ".prune_ckpt").write_text("", encoding="utf-8")
            (ckpt / ".sync_token").write_text("tok-2\n", encoding="utf-8")
            CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ckpt), "ckpt_remote_spec": remote})
            restore_dir = Path(td) / "restored"
            CDS.action_pull(cli, {"ckpt_remote_spec": remote, "ckpt_dest_dir": str(restore_dir)})
            self.assertFalse((restore_dir / "s0" / "ckpt.pt").exists())
            self.assertTrue((restore_dir / "s0" / "ckpt_meta.json").is_file())
            (ckpt / "s0" / ".purge_remote").write_text("", encoding="utf-8")
            CDS.action_push_ckpt(cli, {"ckpt_src_dir": str(ckpt), "ckpt_remote_spec": remote})
            self.assertFalse((ckpt / "s0" / ".purge_remote").exists())

    def test_push_out_manifest_failure_marks_error_not_success(self) -> None:
        state = FakeDriveState()
        cli = self._client(state)
        state.faults.append(lambda m, u, _h, b: (500, b'{"error":"manifest fail"}', {}) if (m == "POST" and CDS.OUT_MANIFEST_NAME.encode() in b) else None)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "work"
            (base / "output").mkdir(parents=True)
            (base / "output" / "metrics.json").write_text('{"acc":0.9}', encoding="utf-8")
            (base / "job.log").write_text("done\n", encoding="utf-8")
            ckpt = Path(td) / "ckpts"
            ckpt.mkdir()
            with self.assertRaises(CDS.DriveSyncError) as ctx:
                CDS.action_push_out(cli, {
                    "dest_remote_spec": "pool/users/alice/projects/p1/runs/r1",
                    "base_dir": str(base), "ckpt_dir": str(ckpt),
                })
            self.assertEqual(ctx.exception.kind, "manifest")
            st = json.loads((ckpt / CDS.SYNC_STATE_FILE).read_text(encoding="utf-8"))
            self.assertEqual(st["stage"], "error")
            self.assertIs(st["final_ok"], False)

    def test_safe_extract_archive_blocks_traversal_and_escape_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good_tar = root / "good.tar.gz"
            with tarfile.open(good_tar, "w:gz") as tf:
                ti = tarfile.TarInfo("sub/ok.txt")
                data = b"ok-data"
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
            out_ok = root / "out_ok"
            self.assertEqual(CDS.safe_extract_archive(good_tar, out_ok), 1)
            self.assertEqual((out_ok / "sub" / "ok.txt").read_bytes(), b"ok-data")

            evil_tar = root / "evil.tar"
            with tarfile.open(evil_tar, "w") as tf:
                ti = tarfile.TarInfo("../escape.txt")
                ti.size = 3
                tf.addfile(ti, io.BytesIO(b"bad"))
            with self.assertRaises(CDS.DriveSyncError):
                CDS.safe_extract_archive(evil_tar, root / "out_bad")
            self.assertFalse((root / "escape.txt").exists())

            sym_tar = root / "sym.tar"
            with tarfile.open(sym_tar, "w") as tf:
                ti = tarfile.TarInfo("link_out")
                ti.type = tarfile.SYMTYPE
                ti.linkname = "../../etc/passwd"
                tf.addfile(ti)
            with self.assertRaises(CDS.DriveSyncError):
                CDS.safe_extract_archive(sym_tar, root / "out_sym")

            evil_zip = root / "evil.zip"
            with zipfile.ZipFile(evil_zip, "w") as zf:
                zf.writestr("../zip_escape.txt", "bad")
            with self.assertRaises(CDS.DriveSyncError):
                CDS.safe_extract_archive(evil_zip, root / "out_zbad")
            self.assertFalse((root / "zip_escape.txt").exists())


class DriveAuthProviderTest(SmallTest):
    """本机独立 OAuth 短时 access_token 刷新：无 client_id 回退 rclone、401 重试与脱敏。"""

    def test_no_client_id_falls_back_to_local_rclone_refresh(self) -> None:
        now_box = [1_700_000_000.0]
        rclone_calls: List[List[str]] = []
        with tempfile.TemporaryDirectory() as td:
            conf = Path(td) / "rclone.conf"
            old_tok = json.dumps({"access_token": "ya29.expired", "refresh_token": "1//public-client-rt", "expiry": "2020-01-01T00:00:00Z"})
            conf.write_text(f"[gdrive]\ntype = drive\ntoken = {old_tok}\n", encoding="utf-8")

            def _fake_rclone(argv: List[str], _to: float, _env: Optional[Dict[str, str]]) -> subprocess.CompletedProcess:
                rclone_calls.append(argv)
                new_tok = json.dumps({"access_token": "ya29.rclone-refreshed", "refresh_token": "1//public-client-rt", "expiry": "2026-12-31T00:00:00.123456789Z"})
                conf.write_text(f"[gdrive]\ntype = drive\ntoken = {new_tok}\n", encoding="utf-8")
                return subprocess.CompletedProcess(argv, 0, '{"total":100}', "")

            prov = CD.DriveAuthProvider(
                remote="gdrive", rclone_conf=conf, rclone_bin="/usr/bin/rclone", env={},
                rclone_runner=_fake_rclone, clock=lambda: now_box[0], sleep=lambda _s: None,
            )
            auth = prov.export_vm_auth()
            self.assertEqual(len(rclone_calls), 1)
            self.assertEqual(rclone_calls[0][1:3], ["about", "gdrive:"])
            self.assertEqual(auth["access_token"], "ya29.rclone-refreshed")
            self.assertNotIn("refresh_token", auth)
            auth2 = prov.export_vm_auth()
            self.assertEqual(auth2["access_token"], "ya29.rclone-refreshed")
            self.assertEqual(len(rclone_calls), 1)

    def test_direct_oauth_401_retry_and_cli_local_roundtrip(self) -> None:
        now_box = [1_700_000_000.0]
        oauth_hits = {"n": 0}

        def _oauth_dispatch(req: urllib.request.Request) -> Any:
            oauth_hits["n"] += 1
            body = json.dumps({"access_token": f"ya29.tok-{oauth_hits['n']}", "expires_in": 3600}).encode("utf-8")
            return _http_resp(req.full_url, 200, body, {})

        state = FakeDriveState(valid_tokens={"ya29.tok-1", "ya29.tok-2"})
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conf = root / "rclone.conf"
            tok = json.dumps({"access_token": "ya29.old", "refresh_token": "1//rt-secret", "expiry": "2020-01-01T00:00:00Z"})
            conf.write_text(f"[gdrive]\ntype = drive\nclient_id = cid-1\nclient_secret = csec-1\ntoken = {tok}\n", encoding="utf-8")
            prov = CD.DriveAuthProvider(
                remote="gdrive", rclone_conf=conf, env={},
                opener=_make_memory_opener(_oauth_dispatch), clock=lambda: now_box[0], sleep=lambda _s: None,
            )
            base = root / "work"
            (base / "output").mkdir(parents=True)
            (base / "output" / "res.txt").write_text("ok", encoding="utf-8")
            rc = CD.drive_cli(
                ["push-out", "--local", "--workers", "1", "--pool-root", "labmon_pool", "--user", "alice",
                 "--base-dir", str(base), "--dst-remote", "labmon_pool/users/alice/projects/p1/runs/r1"],
                auth_provider=prov, opener=_make_drive_opener(state),
            )
            self.assertEqual(rc, 0)
            dl = root / "dl"
            rc2 = CD.drive_cli(
                ["pull", "--local", "--workers", "1", "--pool-root", "labmon_pool", "--user", "alice",
                 "--src", "labmon_pool/users/alice/projects/p1/runs/r1", "--dst", str(dl)],
                auth_provider=prov, opener=_make_drive_opener(state),
            )
            self.assertEqual(rc2, 0)
            self.assertEqual((dl / "output" / "res.txt").read_text(encoding="utf-8"), "ok")


class DriveAuthConcurrencyTest(MediumTest):
    """多线程并发 OAuth 刷新合并（Singleflight）与零 refresh_token 泄露。"""

    def test_direct_oauth_refresh_concurrent_singleflight_and_zero_leak(self) -> None:
        now_box = [1_700_000_000.0]
        oauth_hits = {"n": 0}
        gate = threading.Barrier(4)

        def _oauth_dispatch(req: urllib.request.Request) -> Any:
            oauth_hits["n"] += 1
            body = json.dumps({"access_token": f"ya29.fresh-{oauth_hits['n']}", "expires_in": 3600}).encode("utf-8")
            return _http_resp(req.full_url, 200, body, {})

        with tempfile.TemporaryDirectory() as td:
            conf = Path(td) / "rclone.conf"
            tok = json.dumps({"access_token": "ya29.old", "refresh_token": "1//secret-refresh", "expiry": "2020-01-01T00:00:00Z"})
            conf.write_text(f"[gdrive]\ntype = drive\nclient_id = cid-1\nclient_secret = csec-secret\ntoken = {tok}\nroot_folder_id = rf1\n", encoding="utf-8")
            prov = CD.DriveAuthProvider(
                remote="gdrive", rclone_conf=conf, env={},
                opener=_make_memory_opener(_oauth_dispatch),
                clock=lambda: now_box[0], sleep=lambda _s: None,
            )
            results: List[Dict[str, Any]] = []

            def _worker() -> None:
                gate.wait()
                results.append(prov.export_vm_auth())

            ts = [threading.Thread(target=_worker) for _ in range(4)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            self.assertEqual(oauth_hits["n"], 1)
            for auth in results:
                self.assertEqual(set(auth.keys()), {"access_token", "root_folder_id", "team_drive", "expires_at"})
                self.assertNotIn("refresh_token", auth)
                self.assertNotIn("1//secret-refresh", json.dumps(auth))
                self.assertNotIn("csec-secret", json.dumps(auth))


class PoolFenceAndUsageTest(SmallTest):
    """解除 2 人硬上限、双层共享目录围栏与按人 + 共用资产空间汇总（对齐 #1169/#1173）。"""

    def test_user_fence_supports_many_members_and_blocks_cross_user_access(self) -> None:
        members = ["alice", "bob", "carol", "dave", "erin"]
        for u in members:
            p = CD.pool_user_project_path("labmon_pool", u, "exp1", "checkpoints")
            self.assertEqual(CDS.enforce_user_fence(p, pool_root="labmon_pool", user=u, write=True), p.split("/"))
            sh = CD.pool_shared_path("labmon_pool", "datasets", "ds1.tar")
            self.assertEqual(CDS.enforce_user_fence(sh, pool_root="labmon_pool", user=u, write=False), sh.split("/"))
            with self.assertRaises(CDS.DriveSyncError):
                CDS.enforce_user_fence(sh, pool_root="labmon_pool", user=u, write=True)
            self.assertEqual(CDS.enforce_user_fence(sh, pool_root="labmon_pool", user=u, write=True, allow_shared_write=True), sh.split("/"))
        with self.assertRaises(CDS.DriveSyncError):
            CDS.enforce_user_fence("labmon_pool/users/bob/projects/exp1", pool_root="labmon_pool", user="alice", write=True)
        with self.assertRaises(CDS.DriveSyncError):
            CDS.enforce_user_fence("labmon_pool/users/bob/projects/exp1", pool_root="labmon_pool", user="alice", write=False)
        with self.assertRaises(CDS.DriveSyncError):
            CDS.enforce_user_fence("labmon_pool/users/alice/../bob/projects/exp1", pool_root="labmon_pool", user="alice", write=True)

    def test_pool_drive_usage_aggregation_and_ephemeral_contract(self) -> None:
        entries = [
            {"Path": "labmon_pool/shared/datasets/imagenet.tar", "Size": 1000, "IsDir": False},
            {"Path": "labmon_pool/shared/weights/base.pt", "Size": 500, "IsDir": False},
            {"Path": "labmon_pool/users/alice/projects/p1/ckpt.pt", "Size": 300, "IsDir": False},
            {"Path": "labmon_pool/users/bob/projects/p2/out.bin", "Size": 400, "IsDir": False},
            {"Path": "labmon_pool/users/carol/projects/p3/out.bin", "Size": 250, "IsDir": False},
            {"Path": "labmon_pool/users/former_member/projects/old/a.bin", "Size": 600, "IsDir": False},
            {"Path": "labmon_pool/users/former_member", "Size": -1, "IsDir": True},
        ]
        summary = CD.aggregate_pool_drive_usage(
            entries, pool_root="labmon_pool", members=["alice", "bob", "carol"], trashed_bytes=123,
        )
        self.assertEqual(summary["shared"], 1500)
        self.assertEqual(summary["trash"], 123)
        self.assertEqual(summary["by_user"]["alice"]["bytes"], 300)
        self.assertTrue(summary["by_user"]["alice"]["in_pool"])
        self.assertEqual(summary["by_user"]["carol"]["bytes"], 250)
        self.assertTrue(summary["by_user"]["carol"]["in_pool"])
        self.assertEqual(summary["by_user"]["former_member"]["bytes"], 600)
        self.assertFalse(summary["by_user"]["former_member"]["in_pool"])

        scan = EP.aggregate_drive_entries(
            entries, scope="full", at=1700000000.0, trashed_bytes=123,
            pool_root="labmon_pool", pool_members=["alice", "bob", "carol"],
        )
        normed = EP._norm_drive_scan(scan)
        self.assertIsNotNone(normed)
        assert normed is not None
        self.assertEqual(normed["pool_summary"]["shared"], 1500)
        self.assertFalse(normed["pool_summary"]["by_user"]["former_member"]["in_pool"])


class RemoteLazyDeployAndAgentTest(MediumTest):
    """懒下发缓存、#1168 令牌安全通道、EphemeralAgent 心跳/收尾收敛、zipapp 体积与 Python 3.8 门禁。"""

    def test_remote_lazy_deploy_sha_cache_and_token_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_script = root / "remote_drive_sync.py"
            uploaded_envs: List[Dict[str, str]] = []
            exec_sources: List[str] = []
            conf = root / "rclone.conf"
            tok = json.dumps({"access_token": "ya29.ephemeral-secret", "refresh_token": "1//never-send", "expiry": "2099-01-01T00:00:00Z"})
            conf.write_text(f"[gdrive]\ntype = drive\ntoken = {tok}\n", encoding="utf-8")
            prov = CD.DriveAuthProvider(remote="gdrive", rclone_conf=conf, env={}, sleep=lambda _s: None)

            def _fake_runner(argv: List[str], _to: float, stdin_text: Optional[str]) -> Tuple[int, str, str]:
                if "upload" in argv:
                    uploaded_envs.append(json.loads(Path(argv[-2]).read_text(encoding="utf-8")))
                    return 0, "", ""
                assert stdin_text is not None
                exec_sources.append(stdin_text)
                self.assertNotIn("ya29.ephemeral-secret", stdin_text)
                self.assertNotIn("1//never-send", stdin_text)
                if not fake_script.is_file():
                    if "script_zb64" in stdin_text and "None)" in stdin_text.splitlines()[-2]:
                        return 0, f"{CR._BEGIN_MARK}\n{json.dumps({'ok': False, 'need_script': True})}\n{CR._END_MARK}\n", ""
                    fake_script.write_bytes(CD.sync_script_info()[0])
                return 0, f"{CR._BEGIN_MARK}\n{json.dumps({'ok': True, 'marker': 'CKPT_SYNC_OK', 'generation': 'gen-1'})}\n{CR._END_MARK}\n", ""

            r1 = CD.run_remote_drive_action(
                "push_ckpt", {"ckpt_src_dir": "/tmp/c", "ckpt_remote_spec": "pool/users/alice/projects/p1/ckpts", "pool_root": "pool", "user": "alice"},
                auth_provider=prov, colab_bin="/bin/echo", runner=_fake_runner, script_path=str(fake_script),
            )
            self.assertEqual(r1["marker"], "CKPT_SYNC_OK")
            self.assertEqual(len(exec_sources), 2)  # 首次 probe need_script + 下发执行
            r2 = CD.run_remote_drive_action(
                "push_ckpt", {"ckpt_src_dir": "/tmp/c", "ckpt_remote_spec": "pool/users/alice/projects/p1/ckpts", "pool_root": "pool", "user": "alice"},
                auth_provider=prov, colab_bin="/bin/echo", runner=_fake_runner, script_path=str(fake_script),
            )
            self.assertEqual(r2["marker"], "CKPT_SYNC_OK")
            self.assertEqual(len(exec_sources), 3)  # 二次命中缓存单次完成
            for e in uploaded_envs:
                self.assertEqual(list(e.keys()), [CDS.TOKEN_ENV_KEY])

    def test_ephemeral_agent_heartbeat_sync_state_and_shutdown_convergence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ckpt = Path(td) / "ckpts"
            ckpt.mkdir()
            (ckpt / ".sync_token").write_text("tok-step-42\n", encoding="utf-8")
            CDS.write_sync_state(ckpt / CDS.SYNC_STATE_FILE, stage="ok", last_gen="gen-42", token="tok-step-42", final_ok=True)
            unassigned = {"called": False}
            ag = LA.EphemeralAgent(
                urls=["https://board.invalid"], project="p1", host_id="colab-t4-1", token="tok",
                agent_token="lma_tok", worker_dir=td, ckpt_dir=str(ckpt), sync_wait=0.05, unassign=True,
                unassign_fn=lambda: unassigned.__setitem__("called", True) or True,
            )
            extra = ag._extra_sync_fields()
            ds = extra["ephemeral_meta"]["drive_sync"]
            self.assertEqual(ds["token"], "tok-step-42")
            self.assertEqual(ds["last_gen"], "gen-42")
            self.assertEqual(ds["stage"], "ok")
            self.assertEqual(EP._norm_drive_sync(ds)["last_gen"], "gen-42")

            # 最终清单失败时 _wait_drive_sync_converged 返回 False，_shutdown 不误报交付成功且不调用 unassign
            CDS.write_sync_state(ckpt / CDS.SYNC_STATE_FILE, stage="error", err_kind="manifest", final_ok=False)
            ok, reason = ag._wait_drive_sync_converged()
            self.assertFalse(ok)
            self.assertIn("manifest", reason)
            ag._op_worker_stop = lambda _p: {"ok": True, "out": "worker 未安装"}  # type: ignore[method-assign]
            ag._flush_pending_tails = lambda **_k: True  # type: ignore[method-assign]
            ag._sync_closing = lambda: True  # type: ignore[method-assign]
            ag._want_unassign = True
            ag._shutdown(remote_stop=False, auth_failed=False)
            self.assertFalse(ag._drained)
            self.assertFalse(unassigned["called"])
            self.assertIn("manifest", ag._release_reason or "")

    def test_worker_zipapp_excludes_drive_sync_and_ast_py38(self) -> None:
        raw = WCTL.worker_zipapp_bytes()
        self.assertLessEqual(len(raw), 352_000, f"worker_zipapp 超出硬上限：{len(raw)} B")
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            names = set(zf.namelist())
        self.assertNotIn("colab_drive_sync.py", names)
        self.assertNotIn("colab_drive.py", names)
        repo_root = Path(__file__).resolve().parents[1]
        for rel in ("labmon/colab_drive_sync.py", "labmon/colab_drive.py", "labmon/labmon_agent.py"):
            src = (repo_root / rel).read_text(encoding="utf-8")
            ast.parse(src, filename=rel, feature_version=(3, 8))


class Py38RuntimeCompatTest(LargeTest):
    """使用宿主机真实 python3.8 验证独立单文件编译与导入。"""

    def test_real_python38_compile_and_import(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        sync_py = repo_root / "labmon" / "colab_drive_sync.py"
        py38 = subprocess.run(["which", "python3.8"], capture_output=True, text=True)
        if py38.returncode != 0 or not py38.stdout.strip():
            self.skipTest("当前环境未安装 python3.8")
        exe = py38.stdout.strip()
        r1 = subprocess.run([exe, "-m", "py_compile", str(sync_py)], capture_output=True, text=True)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        r2 = subprocess.run(
            [
                exe, "-c",
                "import importlib.util, sys; "
                "spec = importlib.util.spec_from_file_location('colab_drive_sync', sys.argv[1]); "
                "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); "
                "assert mod.RESUMABLE_CHUNK_BYTES == 16 * 1024 * 1024",
                str(sync_py),
            ],
            cwd=str(repo_root), capture_output=True, text=True,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
