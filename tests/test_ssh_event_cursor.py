"""SSH 事件第五段（#943）：进程内执行同一段远端 Python，真实 SQLite 与权限投影。"""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from unittest import mock

from labmon import api, borrow, lease, overview as O, records as R, store as DB, users as U
from tests import fixtures as FX
from tests.sizes import LargeTest, MediumTest


class SshEventCursorTest(MediumTest):
    def setUp(self):
        super().setUp()
        self.root = FX.isolated(self, primary=True, reset_overview=True)
        self.hosts = FX.Hosts(self.root / "share", case=self)
        self.worker = self.hosts.worker("t")
        self.path = Path(self.worker.p.events)
        self.h = {"id": "t", "worker_home": str(self.hosts.home), "ssh": "demo.invalid"}
        self.t = self.hosts.now()

    def cursor(self):
        return DB.get_cursor("t", "events")

    def line(self, msg, kind="qend", project="pa"):
        row = dict(t=self.t, kind=kind, project=project, msg=msg)
        return (json.dumps(row, ensure_ascii=False) + "\n").encode()

    def segment(self):
        cmd = O._event_sh(self.h, shlex.quote(str(self.path.parent)))
        args = shlex.split(cmd)
        i = args.index("-c") - 1
        py, flag, code, path, saved, limit = args[i:i + 6]
        self.assertEqual((py, flag, path), ("python3", "-c", str(self.path)))
        out = io.StringIO()
        with mock.patch.object(sys, "argv", [flag, path, saved, limit]), redirect_stdout(out):
            exec(code, {})
        self.assertLess(len(out.getvalue()), O._EVENT_BYTES * 4 // 3 + 320)
        return out.getvalue()

    def pull(self, segment=None):
        segment = self.segment() if segment is None else segment
        O._keep_ssh_events(O.state_dir(), "t", segment, self.t)

    def rows(self, **kw):
        return R.records(host="t", **kw)

    def test_burst_and_stale_reply(self):
        self.path.write_bytes(b"")
        self.pull()
        noise = [self.line(str(i), "wait", "pb") for i in range(1120)]
        self.path.write_bytes(b"".join(noise[:1000] + [self.line("队列结束")] + noise[1000:]))
        first = self.segment()
        self.pull(first)
        self.assertLess(self.cursor()["offset"], self.path.stat().st_size)
        for _ in range(4):
            self.pull()
        self.assertEqual(self.cursor()["offset"], self.path.stat().st_size)
        saved = self.cursor()
        with mock.patch.object(DB, "set_cursor", wraps=DB.set_cursor) as write:
            self.pull(first)
            self.pull()
            write.assert_not_called()
        self.assertEqual(self.cursor(), saved)
        self.assertEqual(len(self.rows()), 1121)
        member = U.Ident("demo", "user", frozenset(), "token", "")
        see = U.visible(member, U.Access({"pa"}, set(), {"t"}))
        self.assertEqual([r["kind"] for r in self.rows(see=see)], ["qend"])
        self.assertEqual([r["kind"] for r in self.rows(view="key")], ["qend"])

    def test_failure_after_writes_rolls_back_and_retry_is_idempotent(self):
        self.path.write_bytes(self.line("第一条"))
        self.pull()
        old = self.cursor()
        self.path.rename(self.path.with_suffix(".old"))
        self.path.write_bytes(self.line("第一条") + self.line("第二条"))
        real = DB.set_cursor

        def fail(*args, **kw):
            real(*args, **kw)
            raise RuntimeError("模拟提交前中断")

        with mock.patch.object(DB, "set_cursor", side_effect=fail), self.assertRaises(RuntimeError):
            self.pull()
        self.assertEqual(self.cursor(), old)
        self.assertEqual([r["msg"] for r in self.rows()], ["第一条"])
        with mock.patch.object(DB, "keep_hostlog", side_effect=OSError), self.assertRaises(OSError):
            self.pull()
        self.assertEqual(self.cursor(), old)
        self.pull()
        self.pull()
        self.assertCountEqual([r["kind"] for r in self.rows()], ["qend", "qend", "event_gap"])
        self.assertEqual(self.cursor()["offset"], self.path.stat().st_size)

    def test_same_inode_truncated_marker_visible_only_with_host_access(self):
        self.path.write_bytes(self.line("旧记录" * 20))
        self.pull()
        old = self.cursor()
        self.path.write_bytes(self.line("新记录"))
        self.pull()
        self.assertEqual(self.cursor()["inode"], old["inode"])
        self.assertLess(self.cursor()["offset"], old["offset"])
        self.assertIn("新记录", [e["msg"] for e in self.rows()])
        member = U.Ident("demo", "user", frozenset(), "token", "")
        admin = U.Ident("owner", "admin", frozenset(), "token", "")
        for view in ("key", "alerts"):
            for see in (U.visible(member, U.Access(set(), set(), {"t"})), U.visible(admin)):
                rows = self.rows(view=view, see=see, q="事件缺口")
                self.assertEqual([r["kind"] for r in rows], ["event_gap"])
                self.assertIn("截短", rows[0]["msg"])
        self.assertFalse(self.rows(view="key", see=U.visible(member, U.Access(set(), set(), set()))))
        with mock.patch.object(U, "_host_visibility", return_value=({"t"}, set())):
            self.assertFalse(self.rows(view="key", see=U.visible(admin)))

    def test_real_worker_start_replaces_4001_lines_with_last_2000(self):
        self.path.write_bytes(self.line("已读"))
        self.pull()
        old = self.cursor()
        with self.path.open("ab") as f:
            f.write(self.line("已超出保留窗", "wait") * 2000 + self.line("保留", "wait") * 1999 + self.line("末条"))
        self.worker.info = {"os": "linux"}
        with mock.patch("signal.signal"), mock.patch.object(self.worker, "tick"), \
                mock.patch.object(self.hosts.m.osutil, "parent_guard_reason", return_value="测试结束"):
            self.worker.run()
        self.assertEqual(len(self.path.read_bytes().splitlines()), 2001)  # 另有 worker 启动事件
        self.worker.event("qend", "新事件", project="pa")
        for _ in range(5):
            self.pull()
        self.assertNotEqual(self.cursor()["inode"], old["inode"])
        self.assertEqual(self.cursor()["offset"], self.path.stat().st_size)
        rows = self.rows()
        self.assertEqual(sum(e["kind"] == "event_gap" for e in rows), 1)
        self.assertCountEqual([e["msg"] for e in rows if e["kind"] == "qend"], ["已读", "末条", "新事件"])
        self.assertEqual([e["msg"] for e in rows if e["kind"] == "wait"], ["保留"])

    def test_partial_utf8_and_newline_at_byte_limit(self):
        first, last = self.line("甲"), self.line("乙")
        cut = last.index("乙".encode()) + 1
        self.path.write_bytes(first + last[:cut])
        self.pull()
        self.assertEqual(self.cursor()["offset"], len(first))
        self.assertEqual([r["msg"] for r in self.rows()], ["甲"])
        self.path.write_bytes(first + last[:-1])
        self.pull()
        self.assertEqual(self.cursor()["offset"], len(first))
        self.path.write_bytes(first + last)
        self.pull()
        self.assertCountEqual([r["msg"] for r in self.rows()], ["甲", "乙"])
        exact = self.line("x" * (O._EVENT_BYTES - len(self.line(""))))
        with self.path.open("ab") as f:
            f.write(exact + self.line("丙"))
        self.pull()
        self.assertEqual(self.cursor()["offset"], len(first + last) + len(exact))
        self.pull()
        self.assertEqual(len(self.rows()), 4)

    def test_long_line_never_confirms_mid_line_or_parses_suffix(self):
        self.path.write_bytes(b"")
        self.pull()
        cap = O._EVENT_BYTES
        self.path.write_bytes(b"x" * (2 * cap) + self.line("伪后缀") + self.line("有效"))
        for i in (1, 2):
            self.pull()
            self.assertEqual(self.cursor()["offset"], 0)
            self.assertEqual(self.cursor()["meta"]["scan"], i * cap)
            self.assertEqual([e["kind"] for e in self.rows()], ["event_gap"])
            DB.close_all()
        self.pull()
        self.assertEqual(self.cursor()["offset"], self.path.stat().st_size)
        self.assertNotIn("scan", self.cursor()["meta"])
        self.assertEqual([e["msg"] for e in self.rows() if e["kind"] == "qend"], ["有效"])
        self.assertEqual(len(self.rows(q="超长")), 1)

    def test_standby_lan_off_failure_takeover_and_return(self):
        self.worker.event("qend", "接管前")
        self.pull()
        old = self.cursor()
        self.worker.event("qend", "接管后")
        segment = self.segment()
        lease.set_marker(False, "交接")
        with self.assertRaises(O.ConfigError):
            self.pull(segment)
        O.reset_sent()
        DB.close_all()
        lease.set_marker(True, "接管")
        with mock.patch.dict(O.L._cache), mock.patch.object(O.L, "ssh_run") as ssh:
            O.L.check(self.t, force=True)
            lan, got = O.L.gather({"t": self.h}, O.fetch, lambda _: True, self.t)
            self.assertFalse(lan["ok"])
            ssh.assert_not_called()
            O._host_entry(self.h, *got["t"], True, None, O.state_dir(), self.t)
        for bad in ("", segment[:-4], "[]"):
            self.pull(bad)
        self.assertEqual(self.cursor(), old)
        self.pull()
        self.assertCountEqual([e["msg"] for e in self.rows()], ["接管前", "接管后"])
        self.worker.event("qend", "过期回包")
        late = self.segment()
        # 真归还入口只走合成的已停机分支，隔离配置写入与远程清理。
        with mock.patch.object(borrow, "_server", return_value=({}, {"id": "t", "holder": "demo"})), \
                mock.patch.object(borrow, "host_conf", return_value=dict(self.h, python="python3")), \
                mock.patch.object(borrow, "set_fleet_keys"):
            borrow.finish("t", gone="stopped", clear_ovr=lambda *a, **kw: (True, ""))
        self.pull(late)
        self.assertIsNone(self.cursor())
        self.assertEqual(sum(e["kind"] == "qend" for e in self.rows()), 2)

    def test_failed_ssh_with_partial_output_does_not_acknowledge(self):
        self.worker.event("wait", "等候")
        self.pull()
        old = self.cursor()
        self.worker.event("qend", "等待重试")
        partial = (O.SEP + "\n").join([""] * 4 + [self.segment()] + [""] * 5)
        failure = subprocess.CompletedProcess([], 255, stdout=partial, stderr="连接中断")
        with mock.patch.object(O.L, "host_ssh_argv", return_value=["ssh"]), \
                mock.patch.object(O.L, "ssh_run", return_value=failure) as ssh:
            raw, err = O.fetch(self.h)
            ssh.assert_called_once()
        self.assertEqual((raw, err), (None, "连接中断"))
        O._host_entry(self.h, raw, err, False, None, O.state_dir(), self.t)
        self.assertEqual(self.cursor(), old)
        self.pull()
        self.assertEqual([e["msg"] for e in self.rows(view="key")], ["等待重试"])

    def test_invalid_cursor_and_damaged_complete_line(self):
        DB.set_cursor("t", "events", inode="' ; echo bad", offset=-3)
        self.assertNotIn("echo bad", O._event_sh(self.h, "demo"))
        self.path.write_bytes(b"not-json\n" + self.line("末条"))
        self.pull()
        self.assertCountEqual([r["kind"] for r in self.rows()], ["event_gap", "qend"])
        self.assertEqual(self.cursor()["offset"], self.path.stat().st_size)

    def check_rewrite(self, extra):
        self.path.write_bytes(self.line("旧事件"))
        self.pull()
        old = self.cursor()
        self.path.write_bytes(self.line("新事件") + extra)
        self.assertEqual(str(self.path.stat().st_ino), old["inode"])
        self.assertEqual(self.path.stat().st_size, old["offset"] + len(extra))
        self.pull()
        self.pull()
        self.assertEqual(self.cursor()["offset"], self.path.stat().st_size)
        self.assertEqual([e["kind"] for e in self.rows(q="新事件")], ["qend"])
        self.assertEqual(len(self.rows(q="事件缺口")), 1)

    def test_same_inode_equal_length_rewrite(self):
        self.check_rewrite(b"")

    def test_same_inode_truncate_and_regrow(self):
        self.check_rewrite(self.line("新增", "wait"))

    def test_rewrite_during_long_line_scan(self):
        for change_confirmed in (False, True):
            with self.subTest(change_confirmed=change_confirmed):
                O.clear_sent("t")
                self.path.write_bytes(self.line("原始"))
                self.pull()
                with self.path.open("ab") as f:
                    f.write(b"x" * (O._EVENT_BYTES + 10))
                self.pull()
                old = self.cursor()
                self.assertGreater(old["meta"]["scan"], old["offset"])
                expected = "确认区更新" if change_confirmed else "扫描区更新"
                if change_confirmed:
                    data = self.line(expected) + b"x" * (O._EVENT_BYTES + 10)
                else:
                    data = self.line("原始") + self.line(expected) + b"y" * O._EVENT_BYTES
                self.path.write_bytes(data)
                self.pull()
                self.assertEqual([r["kind"] for r in self.rows(q=expected)], ["qend"])

    def test_unstorable_rows_do_not_block_next_event(self):
        bad = [json.dumps({"kind": "wait", "t": self.t, "msg": "\ud800"}).encode()]
        bad.extend(b'{"kind":"wait","t":' + n + b'}' for n in (b'9' * 400, b'NaN', b'1e999', b'1e100'))
        for i, line in enumerate(bad):
            with self.subTest(i=i):
                self.t = self.hosts.advance(1)
                with self.path.open("ab") as f:
                    f.write((line + b"\n") * 2 + self.line(f"有效{i}"))
                self.pull()
                self.pull()
                self.assertEqual(self.cursor()["offset"], self.path.stat().st_size)
                self.assertCountEqual([r["kind"] for r in self.rows()], ["qend", "event_gap"] * (i + 1))

    def test_first_pull_reads_latest_qend_in_large_file(self):
        self.path.write_bytes(b"".join(self.line(str(i) + "等" * 80, "wait") for i in range(4000)) + self.line("最新"))
        self.assertGreater(self.path.stat().st_size, 1024 * 1024)
        self.pull()
        self.assertEqual([r["msg"] for r in self.rows(view="key")], ["最新"])
        self.assertEqual(self.cursor()["offset"], self.path.stat().st_size)

    def test_first_window_starts_exactly_at_line_boundary(self):
        first = self.line("窗口首条")
        last = self.line("末条")
        filler = self.line("x" * (O._EVENT_BYTES - len(first + last + self.line("", "wait"))), "wait")
        self.path.write_bytes(self.line("窗外") + first + filler + last)
        self.pull()
        self.pull()
        self.assertCountEqual([r["msg"] for r in self.rows(view="key")], ["窗口首条", "末条"])

    def test_first_reply_after_return_cannot_revive_host(self):
        self.path.write_bytes(self.line("迟到"))
        late = self.segment()
        O.clear_sent("t")
        self.pull(late)
        self.assertIsNone(self.cursor())
        self.assertFalse(self.rows())
        self.path.write_bytes(self.line("重新加入"))
        self.pull()
        self.assertEqual([r["msg"] for r in self.rows()], ["重新加入"])

    def test_normal_return_clears_only_after_success(self):
        self.path.write_bytes(self.line("保留"))
        self.pull()
        old = self.cursor()
        with mock.patch.object(api, "user_hosts", return_value=[self.h]), mock.patch.object(api, "set_returned") as mark:
            mark.side_effect = O.ConfigError("归还失败")
            self.assertEqual(api.host("return", "t")["rc"], 3)
            self.assertEqual(self.cursor(), old)
            mark.side_effect = None
            self.assertEqual(api.host("return", "t")["rc"], 0)
        self.assertIsNone(self.cursor())
        self.assertEqual([r["msg"] for r in self.rows()], ["保留"])

    def test_idle_prunes_after_retention_without_rewriting_cursor(self):
        self.path.write_bytes(self.line("过期"))
        self.pull()
        old = self.cursor()
        with mock.patch.object(DB, "write_transaction", wraps=DB.write_transaction) as write:
            self.t = self.hosts.advance(60)
            self.pull()
            write.assert_not_called()
            self.t = self.hosts.advance(31 * 86400)
            self.pull()
            self.pull()
            write.assert_called_once()
        self.assertEqual(self.cursor(), old)
        self.assertEqual(DB.stats()["rows"]["hostlog"], 0)


class SshFallbackTest(LargeTest):
    REQUIRES = ("bash",)

    def test_missing_python_uses_same_connection_and_keeps_cursor(self):
        root = FX.isolated(self, primary=True, reset_overview=True)
        hosts = FX.Hosts(root / "share", case=self)
        worker = hosts.worker("t")
        for i in range(105):
            worker.event("wait", str(i))
        worker.event("qend", "末条" + O.SEP)
        path = Path(worker.p.events)
        (path.parent / "stopped").write_text("已停", encoding="utf-8")
        (path.parent / "worker.log").write_text("日志\n", encoding="utf-8")
        # 只提供采集所需的基础命令，模拟缺少 python3 的远端。
        bin_dir = root / "bin"
        bin_dir.mkdir()
        for name in ("cat", "tail", "date", "stat", "base64"):
            (bin_dir / name).symlink_to(shutil.which(name))
        h = dict(id="t", worker_home=str(hosts.home), ssh="demo.invalid")
        with mock.patch.object(O.L, "host_ssh_argv", return_value=[shutil.which("bash"), "-c"]), \
                mock.patch.object(O.L, "ssh_run", side_effect=lambda *a, retry_mux, purpose, **kw: subprocess.run(
                    *a, env={"PATH": str(bin_dir)}, **kw)) as ssh:
            raw, err = O.fetch(h)
            ssh.assert_called_once()
            self.assertEqual(ssh.call_args.kwargs["purpose"], "core")
        self.assertIsNone(err)
        parts = raw.split(O.SEP + "\n")
        self.assertEqual(len(parts), 9)
        self.assertTrue(parts[4].startswith("FALLBACK"))
        entry = O._host_entry(h, raw, err, False, None, O.state_dir(), hosts.now())
        self.assertEqual((entry["log"], entry["stopped"]), (["日志"], "已停"))
        self.assertIsNone(DB.get_cursor("t", "events"))
        self.assertCountEqual([r["msg"] for r in R.records(host="t")], [str(i) for i in range(6, 105)] + ["末条" + O.SEP])
        DB.set_cursor("t", "events", inode="42", offset=77)
        old = DB.get_cursor("t", "events")
        O._keep_ssh_events(O.state_dir(), "t", parts[4], hosts.now())
        self.assertEqual(DB.get_cursor("t", "events"), old)
