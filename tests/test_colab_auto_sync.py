"""Colab 自动同步从签租到交付的离线回归。"""
import io
import json
import sys
import tarfile
import time
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from labmon import agent as AG, colabpool as CLP, projects as PJ, serve, store as DB, users as U, waits
from labmon import colab_drive as CD, colab_drive_sync as DS, colab_vm_guard as G, colab_relay as CR, workerctl
from labmon.colab_pool import budgets, drive_plan as DP, guard, leases, model, queue, sessions, sync
from tests._worker_bundle import worker_bundle
from tests.sizes import SmallTest, MediumTest
from tests.test_colab_drive import FakeDriveState, _make_drive_opener
from tests.test_colab_warm_reuse import _register_online_pool_card, _setup_pool_env


@contextmanager
def cold_kernels(case, host, job):
    """只替换外部传输和远端执行，按真实入口分类、租用、创建和退役。"""
    from labmon import colab_cli as cli, colab_host, colab_kernel as kernel, colab_kernel_runtime as runtime
    from tests.test_colab_kernel_runtime import response

    events = []
    info = SimpleNamespace(url="https://demo.invalid", token="synthetic")
    row = SimpleNamespace(endpoint=job["endpoint"], runtime_proxy_info=info)
    native = SimpleNamespace(endpoint=row.endpoint, kernel_id="notebook")
    state = SimpleNamespace(store=SimpleNamespace(list=lambda: {"original": native}))

    def fetch(method, kid="", **kwargs):
        if method == "POST":
            events.append(method)
            return response(201, "control-" + str(events.count(method)))
        events.append(method + " " + kid)
        return response(204)

    def execute(source, idle):
        case.assertNotIn("tok-valid-1", source)
        if "_labmon_drive_exec" in source:
            case.assertIn(CD.sync_script_info()[1], source)
            case.assertIn(".labmon_env_", source)
            events.append("drive_sync")
            result = dict(ok=True, marker="SYNC_IN_OK", cwd_rel=".")
        else:
            case.assertIn("launch_detached", source)
            events.append("launch_detached")
            result = dict(pid=43, guard_version=1, guard_pid=44)
        return CR._BEGIN_MARK + json.dumps(result) + CR._END_MARK

    def call(runner, interp, request, deadline, env):
        case.assertEqual(request["endpoint"], row.endpoint)
        case.assertFalse(request["reuse"])
        if request["action"] == "upload_env":
            return 0, json.dumps(["ok", ""]), ""
        case.assertEqual(request["action"], "exec")
        value = kernel._run(dict(request, budget=60), None)
        return 0, json.dumps(["ok", value]), ""

    sessions = [dict(name=case.live[0][0], endpoint=row.endpoint, accel="T4")]
    with patch.object(host, "runner", cli.transport), patch.object(cli, "_assignment_call", call), \
            patch.object(cli, "assignment_python", return_value=Path("synthetic")), \
            patch.object(CD.EP, "find_colab_bin", return_value="colab"), \
            patch.object(colab_host, "list_colab_sessions", return_value=(sessions, None, None)), \
            patch.object(runtime, "assignments", return_value=(state, [row])), \
            patch.object(runtime.Runtime, "_fetch", side_effect=fetch), patch.object(runtime.Runtime, "connect") as connect, \
            patch.object(runtime.Runtime, "execute", side_effect=execute):
        yield events
    case.assertEqual([c.args[0] for c in connect.call_args_list], ["control-1", "control-2"])
    case.assertEqual(native.kernel_id, "notebook")


class SyncContract(SmallTest):
    def test_cancel_diagnostics_rotation_and_unknown_fallback(self):
        from labmon import colab_auto_sync as auto
        engine = auto.AutoSync(None)
        self.addCleanup(engine.pool.shutdown)
        for i in range(35):
            engine.current[i] = dict(attempt_id=str(i), lease_gen=2, drive_stage="cancel_prepare")
            engine.retry[i] = (24, time.monotonic()+500, "guard_timeout")
        sent = set()
        for _ in range(3):
            batch = engine.cancel_errors()
            self.assertEqual(len(batch), 16)
            self.assertTrue(all(item["delay"] <= 300 for item in batch))
            sent.update(item["attempt_id"] for item in batch)
        self.assertEqual(len(sent), 35)
        self.assertEqual(auto._guard_failure(RuntimeError(), "guard_lock"), "remote_error")

    def test_hints(self):
        parse = queue._parse_and_validate_line
        self.assertTrue(model._pool_requires_drive_sync_from_ps(dict(drive_share_ready=True)))
        hints = parse('a | echo " # drive=none" # gpu=CPU,drive=projects/a pull=none')["hints"]
        self.assertEqual((hints["drive"], hints["pull"]), ("projects/a", "none"))
        for tail in ("drive=a//b", "pull=yes", "drive=a drive=b", "drive=", "drive=/a", "drive=../a", "drive=r:a"):
            with self.assertRaises(model.ColabPoolError):
                parse("a | echo 1 # " + tail)

    def test_public_hints(self):
        parse = queue._parse_and_validate_line
        hints = parse("demo|echo ok # needs=local drive=projects/maple,public=datasets/flowers-v1,weights/orbit-v2 pull=none")["hints"]
        self.assertEqual(hints["public"], ["datasets/flowers-v1", "weights/orbit-v2"])
        self.assertEqual((hints["drive"], hints["pull"]), ("projects/maple", "none"))
        self.assertNotIn("public", parse('demo|echo "# public=weights/other"')["hints"])
        for item in ("", "none", "weights/none", "weights/..", "datasets//demo", "cache/demo", "weights/demo,",
                     "weights/demo,weights/demo", "envs/demo public=weights/demo", "weights/demo drive=none",
                     "envs/a/b", "weights/*", "/weights/name", "weights/a:b", "weights/a\\b", "weights/$name"):
            with self.subTest(item=item), self.assertRaises(model.ColabPoolError):
                parse("demo|echo ok # public=" + item)

    def test_native_controlled(self):
        # 超宽非 Drive-only 权限（含 cloud-platform）严禁下发至远端 VM
        wide = CD.DriveAuthProvider(clock=lambda: 1, credential_source=lambda: dict(
            expires_at=3200, access_token="宽权限", scope="https://www.googleapis.com/auth/drive https://www.googleapis.com/auth/cloud-platform"))
        with self.assertRaises(CD.DriveAuthError):
            wide.export_vm_auth()
        # 纯 Drive-only 短寿命令牌允许安全导出与受管执行
        p = CD.DriveAuthProvider(clock=lambda: 1, credential_source=lambda: dict(
            expires_at=3200, access_token="合成", scope="https://www.googleapis.com/auth/drive"))
        self.assertEqual(p.export_vm_auth()["access_token"], "合成")
        self.assertEqual(p.run_with_auth(lambda a: a["access_token"], managed_check=lambda a: True), "合成")

    def test_off(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / ".sync_token").touch()
            reader = type("读取器", (), dict(ckpt_dir=td))()
            self.assertEqual(G.delivery(dict(sync_mode="off"), reader), "not_required")

    def test_failed_control_disables_replay(self):
        with patch.object(CR, "exec_source_with_env") as execute:
            for action, entry in (("failed", ""), ("pushing_out", "guard_status")):
                CR.exec_remote(None, "colab", "guard_status", dict(drive_action=action))
                self.assertEqual(execute.call_args.kwargs["entry"], entry)

    def test_compat_does_not_replay_in_cli(self):
        with patch.object(CR, "exec_source_with_env") as execute:
            CR.exec_remote(None, "colab", "guard_status", dict(compat_cancel=True, drive_action="cancel_prepare"))
            self.assertEqual(execute.call_args.kwargs["entry"], "")

    def test_normal_then_rescue(self):
        state = dict(sync_mode="auto", guard_state="active")
        self.assertFalse(G.decide_release(state, ("ended", "pending"), now_mono=1))
        self.assertNotEqual(state["guard_state"], "rescuing")
        self.assertFalse(G.decide_release(state, ("ended", "failed"), now_mono=120))
        self.assertEqual(state["guard_state"], "rescuing")
        self.assertFalse(G.decide_release(state, ("ended", "failed"), now_mono=1801))
        self.assertTrue(state["delivery_expired"])

    def test_prepare_and_log(self):
        from labmon.colab_pool import drive_plan
        p = {"line": "a | echo ok # gpu=CPU", "cmd": "echo ok # gpu=CPU"}
        drive_plan.materialize(p, "目录")
        self.assertIn("cd --", p["line"])
        self.assertIn("PIP_CACHE_DIR", p["env"])
        self.assertIn("QUEUE_LOGS", drive_plan.queue_env("/tmp/work"))

    def test_pending(self):
        from labmon.colab_pool import drive_plan
        self.assertTrue(drive_plan.waiting(dict(state="finalizing")))
        self.assertFalse(drive_plan.waiting(dict(state="confirmed")))


class ZipappContract(MediumTest):
    def test_size(self):
        data = worker_bundle()
        self.assertLessEqual(len(data), workerctl.WORKER_ZIPAPP_MAX_BYTES)
        self.assertFalse(any("colab_" in n for n in zipfile.ZipFile(io.BytesIO(data)).namelist()))


class DriveFlow(MediumTest):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fake = FakeDriveState(valid_tokens={"test"})
        self.opener = _make_drive_opener(self.fake)
        self.home = self.fake.add_folder("root", "本人")
        self.provider = CD.DriveAuthProvider(credential_source=lambda: dict(
            access_token="test", expires_at=3200, scope="https://www.googleapis.com/auth/drive"),
            clock=lambda: 1)
        self.client = DS.DriveV3Client("test", self.home, opener=self.opener, strict_paths=True)
        self.cfg = dict(automatic=True, run_id="vm", job_id=17, attempt_id="att-1", assigned_at=1,
                        base_dir=str(self.tmp), log_file=str(self.tmp / "a.log"), out_dir=str(self.tmp / "out"),
                        ckpt_dir=str(self.tmp / "ckpt"), dest_remote_spec="projects/p/runs/17")
        for name in ("out", "ckpt"):
            (self.tmp / name).mkdir()
        self.pool = dict(pool_id="colab:a", my_drive=dict(state="shared", folder_id=self.home))

    def cli(self, args, replies):
        with patch("labmon.client.call", side_effect=replies) as call:
            rc = CD.drive_cli(args, auth_provider=self.provider, opener=self.opener)
        self.assertTrue(all(c.args[0] == "GET" for c in call.call_args_list))
        return rc

    def test_public_listing_uses_bound_pool(self):
        root = self.fake.add_folder("root", "demo")
        binding = DS.bind_public(self.client, root, {}, setup=True)
        ids = binding["shared_category_ids"]
        self.fake.add_folder(ids["datasets"], "flowers-v1")
        self.fake.add_file(ids["weights"], "orbit-v2", b"123")
        doc = self.fake.add_file(ids["weights"], "demo", b"")
        self.fake.items[doc]["mimeType"] = "application/vnd.google-apps.document"
        self.fake.add_folder(self.fake.add_folder(binding["shared_id"], "cache"), "other")
        self.fake.add_folder(self.fake.add_folder(self.home, "weights"), "other")
        args = ["ls", self.pool["pool_id"], "--public", "--json"]
        with redirect_stderr(io.StringIO()):
            for denied in ([], [self.pool]):
                self.assertEqual(self.cli(args, [dict(pools=denied)]), 1)
        row = dict(self.pool, drive_public_ready=True, public_drive=binding)
        for extra, expected in (([], ["datasets/flowers-v1", "weights/orbit-v2"]), (["--category", "weights"], ["weights/orbit-v2"])):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(self.cli(args+extra, [dict(pools=[row])]), 0)
            self.assertEqual([r["name"] for r in json.loads(output.getvalue())["entries"]], expected)
        self.fake.add_folder(binding["shared_id"], "weights")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.cli(args, [dict(pools=[row])]), 1)

    def test_push_and_queue_input_path(self):
        src = self.tmp / "atlas"
        src.mkdir()
        (src / "train.py").touch()
        args = ["push", "colab:a", "--project", "atlas", str(src), "--drive"]
        parse = queue._parse_and_validate_line
        for path in ("", "a b", "a,b", "a//b", "../a", "/a", "x/.", "r:a", "none"):
            with self.subTest(path=path), redirect_stderr(io.StringIO()):
                self.assertEqual(self.cli(args + [path], [dict(pools=[self.pool])]), 1)
                if path == "none":
                    self.assertEqual(parse("train|echo ok # drive=none")["hints"]["drive"], "none")
                else:
                    with self.assertRaises(model.ColabPoolError):
                        parse("train|echo ok # drive=" + path)
        path = "projects/atlas"
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.cli(args + [path], [dict(pools=[self.pool])]), 0)
        self.assertIn("drive=" + path, output.getvalue())
        self.assertIn("复用", output.getvalue())
        hints = parse("train|echo ok # drive=" + path + ",pull=none")["hints"]
        self.assertEqual((hints["drive"], hints["pull"]), (path, "none"))

    def test_cli_and_history(self):
        src = self.tmp / "src"
        src.mkdir()
        (src / "run.py").write_text("print(1)", encoding="utf-8")
        (src / ".env").write_text("本机配置", encoding="utf-8")
        self.assertEqual(self.cli(["push", "colab:a", "--project", "p", str(src)], [dict(pools=[self.pool])]), 0)
        dst = self.tmp / "work"
        result = DS.action_pull(self.client, dict(automatic=True, dest_dir=str(dst), remote_spec="projects/p"))
        self.assertEqual(result["cwd_rel"], ".")
        self.assertEqual([p.name for p in dst.iterdir()], ["run.py"])
        (self.tmp / "a.log").write_text("首行\n失败\n", encoding="utf-8")
        first = DS.action_push_out(self.client, self.cfg)
        self.assertTrue(first["final_ok"])
        self.assertEqual(first["final_gen"], first["generation"])
        (self.tmp / "a.log").write_text("重试", encoding="utf-8")
        DS.action_push_out(self.client, dict(self.cfg, attempt_id="att-2", assigned_at=2))
        result = dict(state="confirmed", relative_dir="projects/p/runs/17", **first)
        args = ["fetch", "colab:a", "--project", "p", "--job", "17", "--attempt-id", "att-1", "--dst", str(dst)]
        self.assertEqual(self.cli(args, [dict(pools=[self.pool]), dict(drive_result=result)]), 0)
        self.assertEqual((dst / "a.log").read_text(encoding="utf-8"), "首行\n失败\n")
        self.assertTrue((dst / "run.py").is_file())

    def test_offline_archives(self):
        for suffix in (".zip", ".tgz", ".tar.gz", ".tar"):
            data = io.BytesIO()
            if suffix == ".zip":
                with zipfile.ZipFile(data, "w") as archive:
                    archive.writestr("one/run", "ok")
            else:
                with tarfile.open(fileobj=data, mode="w" if suffix == ".tar" else "w:gz") as archive:
                    item = tarfile.TarInfo("one/run")
                    item.size, item.mode = 2, 0o755
                    archive.addfile(item, io.BytesIO(b"ok"))
            name = "dir" + suffix
            fid = self.fake.add_folder(self.home, name)
            self.fake.add_file(fid, "source"+suffix, data.getvalue())
            self.fake.add_folder(fid, "runs")
            dest = self.tmp / name
            row = DS.action_pull(self.client, dict(automatic=True, dest_dir=str(dest), remote_spec=name))
            self.assertEqual(row["cwd_rel"], "one")
            self.assertEqual((dest / "one/run").read_bytes(), b"ok")

    def test_unsafe_members_and_output(self):
        path = self.tmp / "bad.zip"
        for name in ("../escape", "/abs", "C:/file", "a/../../escape", "a/./b", "a"):
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("a/b", b"ok")
                archive.writestr(name, b"bad")
            with self.assertRaises(DS.DriveSyncError):
                DS.safe_extract_archive(path, self.tmp / "test")
            self.assertFalse((self.tmp / "test/a").exists())
        with self.assertRaises(DS.DriveSyncError):
            DS.action_push_out(self.client, self.cfg)
        (self.tmp / "a.log").touch()
        (self.tmp / "out/file").symlink_to(path)
        with self.assertRaises(DS.DriveSyncError):
            DS.action_push_out(self.client, self.cfg)

    def test_missing_and_fence(self):
        dest = self.tmp / "project"
        row = DS.action_pull(self.client, dict(automatic=True, dest_dir=str(dest), remote_spec="absent"))
        self.assertEqual(row["input_state"], "missing")
        self.fake.add_shortcut(self.home, "link", "root")
        with self.assertRaises(DS.DriveSyncError):
            DS.action_pull(self.client, dict(automatic=True, dest_dir=str(dest), remote_spec="link"))
        with self.assertRaises(DS.DriveSyncError):
            CD._check_payload_fence("prepare", dict(automatic=True, user="a", pool_root="pool",
                                                     remote_spec="pool/users/b/projects/p"))
        with self.assertRaises(DS.DriveSyncError):
            DS._verify_manifest_tree(self.client, self.home, dict(files={"run":dict(
                generation="gen", id="foreign", md5="0"*32, size=1)}))

    def test_incremental(self):
        ckpt = self.tmp / "ckpt"
        (ckpt / ".seq").write_text("2", encoding="utf-8")
        (ckpt / "weights").write_bytes(b"123")
        cfg = dict(self.cfg, ckpt_remote_spec=DS.remote_ckpt_dir("projects/p", self.cfg["job_id"]), ckpt_src_dir=str(ckpt))
        for token in ("one", "two"):
            (ckpt / ".sync_token").write_text(token, encoding="utf-8")
            (ckpt / "meta").write_text(token, encoding="utf-8")
            self.assertEqual(DS.action_push_ckpt(self.client, cfg)["token"], token)
        self.assertEqual(len(self.fake.live_files_named("weights")), 1)
        (self.tmp / "a.log").touch()
        result = DS.action_push_out(self.client, self.cfg)
        self.assertTrue(result["final_ok"])
        state = G.drive_status(dict(sync_mode="auto", ckpt_dir=str(ckpt), instance_id="vm", attempt_id="att-1"))
        self.assertEqual(state["receipt"]["generation"], result["generation"])
        (ckpt / ".sync_token").write_text("three", encoding="utf-8")
        self.assertFalse(DS.action_push_out(self.client, self.cfg)["final_ok"])

    def test_archive_limits_and_multiple_roots(self):
        folder = self.fake.add_folder(self.home, "multi")
        arc = self.tmp / "multi.zip"
        with zipfile.ZipFile(arc, "w") as archive:
            archive.writestr("a/run", b"a")
            archive.writestr("b/run", b"b")
        self.fake.add_file(folder, arc.name, arc.read_bytes())
        result = DS.action_pull(self.client, dict(automatic=True, dest_dir=str(self.tmp / "multi"), remote_spec="multi"))
        self.assertEqual(result["cwd_rel"], ".")
        with patch.object(DS.shutil, "disk_usage", return_value=SimpleNamespace(free=128 << 20)):
            with self.assertRaises(DS.DriveSyncError):
                DS.safe_extract_archive(arc, self.tmp / "multi")
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE):
            arc = self.tmp / "input.tar"
            with tarfile.open(arc, "w") as archive:
                item = tarfile.TarInfo("a/run")
                item.type = kind
                archive.addfile(item)
            with self.assertRaises(DS.DriveSyncError):
                DS.safe_extract_archive(arc, self.tmp / "multi")
        self.assertEqual((self.tmp / "multi/a/run").read_bytes(), b"a")

    def test_conflicting_checkpoints(self):
        for name in ("ckpt", "other"):
            root = self.tmp / name
            root.mkdir(exist_ok=True)
            (root / "data").write_bytes(name.encode())
            (root / ".sync_token").write_bytes(name.encode())
        cfg = dict(self.cfg, ckpt_src_dir=str(self.tmp / "ckpt"), ckpt_remote_spec=DS.remote_ckpt_dir("run", self.cfg["job_id"]))
        DS.action_push_ckpt(self.client, cfg)
        other = dict(cfg, ckpt_src_dir=str(self.tmp / "other"), attempt_id="other")
        with self.assertRaises(DS.DriveSyncError) as err:
            DS.action_push_ckpt(self.client, other)
        self.assertEqual(err.exception.kind, "conflict")
        latest = DS.action_push_ckpt(self.client, dict(other, pull=False, assigned_at=2))
        self.assertEqual(latest["token"], "other")

    def test_scope(self):
        with redirect_stderr(io.StringIO()) as stream:
            rc = self.cli(["push", "colab:a", "--project", "p", str(self.tmp)], [
                dict(pools=[dict(self.pool, drive_scope_level="app_only")])])
        self.assertEqual(rc, 1)
        for text in ("drive-login", "授权范围不足", "网页"):
            self.assertIn(text, stream.getvalue())


def _cancel_client(case, plan, root):
    """给合成收编卡补齐本机凭证，经真实对账取得撤销任务，测试控制执行时机。"""
    from labmon.colab_host import ColabHostDaemon
    host = ColabHostDaemon(pool_id=plan["pool_id"], urls=["https://board.invalid"], token="合成",
                           state_path=root / "provider.json")
    case.addCleanup(host.auto_sync.pool.shutdown)
    name, endpoint = plan["session_name"], plan.get("endpoint") or "ep-demo"
    host.state.note_managed_session(name, dict(adopted=True, endpoint=endpoint, instance_id=plan["instance_id"],
                                               launch_op_id=plan["vm_launch_op_id"]))
    host.reconciled = True
    with patch.object(host.auto_sync.pool, "submit") as submit:
        job = dict(plan, adopted=True, attach_by="name", endpoint=endpoint)
        host.auto_sync.reconcile([job], [dict(name=name, endpoint=endpoint)])
        submit.assert_called_once()
        return host, submit.call_args.args[-1]


def cancel_receipt(plan):
    vm = dict(vm_launch_op_id=plan["vm_launch_op_id"], cancelled_prepares={plan["attempt_id"]: plan["lease_gen"]})
    return dict(plan, state="prepare_cancelled", **G.prepare_summary(vm))


def cancel_idle_sample(pid, card, now, **fields):
    """生成同一代的双端清理快照，经租约白名单落到实例文件。"""
    from labmon import ephemeral
    hid, iid = card["host_id"], card["instance_id"]
    aid, gen = card.get("cleaned_attempt_id") or fields.get("attempt_id"), card["lease_gen"]
    report = dict(pool_id=pid, instance_id=iid, lease_id=card["lease_id"], attempt_id=aid, lease_gen=gen,
                  warm_state="warm_idle", keepalive_idle=True, stage="cleaned", active_slots=[],
                  guard_version=1, sync_protocol=1, guard_state="idle", result_state="not_required")
    report.update(fields)
    path = ephemeral._file(hid)
    rec = json.loads(path.read_text())
    rec.update(last_seen=now, pool_lease=guard.norm_pool_lease_meta(report), drained=False)
    ephemeral.save_json(path, rec)
    ephemeral.save_json(AG._state_file(hid), dict(last_sync=now, meta=dict(os="linux")))
    item = dict(host_id=hid, instance_id=iid, endpoint=card.get("endpoint", "test"), name=card["session_name"],
                lease_gen=gen, attempt_id=aid, guard_state="idle", local_busy=False, status="ACTIVE")
    return dict(sessions=[item], observed_at=now, sync_protocol=1, prepare_cancel_protocol=2, guard_version=1, provider_epoch=1,
                reconciled=True, sessions_ok=True, sessions_complete=True, sessions_ambiguous=False, has_sample_identity=True)


class PoolFixture:
    pid = "colab:alice"
    proj = "proj-b"
    name = "card-1"
    now = 1796000000.

    def setUp(self):
        self.setup_pool()

    def setup_pool(self, *, accel="A100"):
        _, self.owner, self.member, self.other, _ = _setup_pool_env(self, now=self.now)
        self.rec = _register_online_pool_card(self.name, "inst-1", accel=accel, high_mem=accel == "A100", now=self.now)
        self.hb = dict(sessions=[], sample_id="同步", observed_at=self.now+1, prepare_cancel_protocol=2, sync_protocol=1, drive_sync_ready=True,
                       drive_scope_level="full", drive_share_protocol=1, drive_share_ready=True, drive_setup_code="ready")
        AG.provider_record_heartbeat(self.pid, self.hb, provider_id="p1", t=self.now+1)
        with DB.colab_write_tx("合成成员目录绑定") as conn:
            conn.execute("""INSERT OR REPLACE INTO colab_drive_shares(pool_id,user,binding_id,state,updated_at,folder_id)
                          VALUES(?,?,?,'shared',?,?)""", (self.pid, self.member.name, "bind", self.now, "home"))
        CLP.queue_new(self.member, self.proj, self.pid, "jobs.txt", t=self.now)
        self.ids = CLP.queue_add(self.member, self.proj, self.pid, "jobs.txt",
                                 [f"train|echo 1 # gpu={accel} drive=alt", "clone|echo 2 # pull=none",
                                  "skip|echo 3 # drive=none"], t=self.now)["job_ids"]
        self.now += 2

    def transaction(self, fn):
        with DB.colab_write_tx("受管热卡同步") as conn:
            row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (self.pid,)).fetchone()
            ps = json.loads(row[0])
            grab = CLP._norm_colab_grab(ps["grab"])
            card = grab["warm_cards"][self.name]
            card.update(sync_protocol=1, endpoint="test")
            card.setdefault("vm_launch_op_id", "launch")
            card.setdefault("lease_gen", 2)
            result = fn(conn, grab, card)
            CLP._save_grab_in_tx(conn, self.pid, ps, grab, self.now)
            return result

    def reserve(self, name="train", hot=True):
        def bind(conn, grab, card):
            job = CLP._job_schedulable_in_conn(conn, self.pid, self.ids[name], grab=grab, now=self.now)
            self.assertTrue(job)
            if hot and not card.get("lease_id"):
                card.update(lease_id="prev", cleaned_attempt_id="prev", guard_version=1, guard_state="idle")
            reserve = leases._reserve_online_warm_card_reuse_in_tx if hot else leases._reserve_warm_card_launch_in_tx
            result = reserve(conn, self.pid, card, job, grab, self.now)
            self.assertTrue(result["bound"])
            self.assertFalse(grab["pending_outbox"])
            return result
        return self.transaction(bind)

    def exchange(self, *receipts):
        def send(conn, grab, card):
            jobs = []
            hb = self.hb
            if card.get("cancel_prepare") and any(r["state"] == "prepare_cancelled" for r in receipts):
                self.now += 1
                hb = dict(hb, **cancel_idle_sample(self.pid, card, self.now))
            sync.exchange(conn, self.pid, grab, hb, dict(sync_receipts=list(receipts)), self.now, jobs)
            return jobs
        return self.transaction(send)

    def saved_card(self):
        with DB.colab_read_conn() as conn:
            return json.loads(model._provider_row(conn, self.pid)[0])["grab"]["warm_cards"][self.name]


    def reserve_on_vm(self, cancel):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "guard" / cancel["instance_id"]
        root.mkdir(parents=True)
        script = root / "guard.py"
        script.write_bytes(CR.guard_script_bytes())
        prev = dict(instance_id=cancel["instance_id"], vm_launch_op_id=cancel["vm_launch_op_id"],
                    lease_gen=cancel["previous_gen"], lease_id="prev", attempt_id="prev", guard_version=1,
                    cleaned=True, guard_state="idle", compute_state="ended", idle_release_s=600)
        G.publish_guard_state(root, prev)
        old = dict(prev, prepare=cancel["attempt_id"], next_gen=cancel["lease_gen"])
        origin = time.monotonic() - 20
        self.assertTrue(G.update_control(root, old, origin+10))
        self.assertGreater(G.read_guard_state(root)["prepare_until"], time.monotonic())
        return root, prev, old, origin

    def cancel_on_vm(self, cancel, reservation=None):
        from labmon import colab_relay, labmon_ephemeral
        root, prev, old, origin = reservation or self.reserve_on_vm(cancel)
        script = root / "guard.py"
        host, cancel = _cancel_client(self, cancel, root)
        engine = host.auto_sync
        def remote(runner, binary, entry, args, **kwargs):
            self.assertEqual(entry, "guard_status")
            return labmon_ephemeral.guard_status(args)
        with patch.object(labmon_ephemeral, "_guard_script", return_value=str(script)), \
                patch.object(colab_relay, "exec_remote", side_effect=remote):
            engine.step(cancel)
            engine.step(cancel)
        if reservation:
            return engine.receipts()[0]
        self.assertTrue(G.update_control(root, dict(old, prepare="next"), origin+20))
        return engine.receipts()[0]


    def inspect_cards(self, now):
        return self.transaction(lambda conn, grab, card: sessions._inspect_orphaned_and_idle_cards_in_tx(
            conn, self.pid, self.owner.name, -1, grab, now, events=[]))


class PoolFlow(PoolFixture, MediumTest):
    def test_protocol_without_drive_auth_blocks_plan_and_prepare(self):
        from labmon.colab_pool import sharing
        self.reserve()
        ready = self.hb
        self.hb = dict(ready, **sharing.capabilities(dict(ready, drive_setup_code="token_expired")))
        self.assertEqual(self.hb["sync_protocol"], 1)
        job = dict(submitted_by=self.member.name, hints={"drive": "alt"})
        shares = dict(self.transaction(lambda conn, grab, card: DP.bindings(conn, self.pid)))
        self.assertIsNone(DP.plan_for(job, (self.hb, shares, True)))
        self.assertEqual(job["drive_block_reason"], "drive_not_ready")
        self.assertEqual(self.exchange(), [])
        self.hb = ready
        self.assertEqual(self.exchange()[0]["drive_stage"], "preparing")

    def test_public_queue_reservation_and_release(self):
        from labmon.colab_pool import sharing
        root = dict(shared_id="demo", shared_category_ids={c: "demo-"+c for c in DS.SYNC_ASSETS})
        resources = ["datasets/flowers-v1", "weights/orbit-v2"]
        self.ids.update(CLP.queue_add(self.member, self.proj, self.pid, "jobs.txt", [
            "demo|echo ok # gpu=A100 pull=none public=" + ",".join(resources)], t=self.now)["job_ids"])
        with DB.colab_write_tx("合成公共授权") as conn:
            sharing.bind_root(conn, self.pid, root, self.now)
            conn.execute("UPDATE colab_public_shares SET state='shared',desired_email='demo',granted_email='demo'")
            job = dict(submitted_by=self.member.name, project=self.proj, hints=dict(public=resources))
            self.assertIsNone(DP.plan_for(job, DP.policy(conn, self.pid, self.now)))
        self.hb.update(drive_public_protocol=1, drive_public_ready=True, public_binding=root, sample_id="公共", observed_at=self.now)
        AG.provider_record_heartbeat(self.pid, self.hb, provider_id="p1", t=self.now)
        self.reserve("demo")
        job, = self.exchange()
        self.assertEqual(job["public"], resources)
        self.assertEqual(job["public_binding"], root)
        self.assertFalse(job["pull"])
        self.assertGreater(job["remaining_s"], 300)
        with DB.colab_read_conn() as conn:
            self.assertEqual(set(DP.public_usage(conn, self.pid, root)), set(resources))
            self.assertEqual(DP.public_usage(conn, self.pid, root)[resources[0]]["active"], 1)
        key = DS.public_key(self.pid, root)
        self.exchange(dict(job, state="ready", cwd_rel=".", public_key=key))
        self.assertEqual(self.saved_card()["start_op_payload"]["public_key"], key)
        self.now += 10
        self.transaction(lambda conn, grab, card: grab["warm_cards"].clear())
        with DB.colab_read_conn() as conn:
            self.assertEqual(DP.public_usage(conn, self.pid, root)[resources[1]], dict(active=0, last_used_at=self.now))

    def test_unnamed_sessions_keep_warm_sync(self):
        self.reserve()
        live = [dict(name="?", endpoint=e) for e in ("private-a", "private-b")]
        live.append(dict(name=self.name, endpoint="test", instance_id="inst-1", accel="A100", high_mem=True))
        hb = dict(self.hb, sessions=live, sample_id="复用", observed_at=self.now, reconciled=True)
        reply = CLP.handle_provider_heartbeat(self.pid, hb, provider_id="p1", t=self.now)
        self.assertTrue(reply["reconcile_accepted"])
        job, = reply["sync_assignments"]
        self.assertEqual((job["session_name"], job["drive_stage"]), (self.name, "preparing"))

    def assert_origin(self, job):
        with DB.colab_read_conn() as conn:
            raw, = conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id=?", (job["attempt_id"],)).fetchone()
        meta = json.loads(raw)
        self.assertEqual((meta["origin_job_id"], meta["origin_lease_id"]), (job["job_id"], job["lease_id"]))

    def test_direct_attempt_origin(self):
        job = CLP.record_attempt_start(self.pid, self.proj, "jobs.txt", "train", host_id="test-host", t=self.now)
        self.assert_origin(job)

    def test_cold(self):
        self.reserve(hot=False)
        job, = self.exchange()
        self.assertEqual(job["relative_dir"], "alt")
        self.assertTrue(job["pull"])
        self.assertEqual(job["drive_stage"], "preparing")
        self.assertFalse(self.exchange(dict(job, state="ready", cwd_rel="code")))
        def launch(conn, grab, card):
            payload = grab["pending_outbox"][0]["payload"]
            self.assertIn("cd --", payload["line"])
            self.assertNotIn("cd --", card["pending_job"]["line"])
            self.assertTrue(DP.valid_start(conn, self.pid, card))
            result = leases._commit_launching_card_running_in_tx(conn, self.pid, self.owner.name,
                        self.name, card, grab, card["launch_op_id"], self.now)
            self.assertTrue(result["launched"])
        self.transaction(launch)
        active, = self.exchange()
        self.assertEqual(active["drive_stage"], "running")
        self.assertEqual(active["attempt_id"], job["attempt_id"])
        self.assert_origin(active)

    def test_ready_deadline_only_allows_bounded_launch_probes(self):
        from labmon.colab_pool import provider
        self.reserve(hot=False)
        job, = self.exchange()
        self.now += 20
        self.exchange(dict(job, state="ready", cwd_rel="code"))
        deadline = self.now + 240
        self.assertEqual(self.saved_card()["launch_deadline"], deadline)
        cmd, = AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"]
        pl = cmd["payload"]
        self.assertIn("agent_token", pl)
        ack = dict(op=cmd["op"], op_id=cmd["op_id"], ok=False, error_kind="probe_error", retryable=False,
                   session_name=self.name, instance_id=pl["instance_id"], endpoint=pl["endpoint"])
        CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now + 19)
        self.assertEqual(self.saved_card()["last_probe_error_at"], self.now + 19)
        self.now = deadline
        self.hb.update(sample_id="复核", observed_at=self.now)
        AG.provider_record_heartbeat(self.pid, self.hb, provider_id="p1", t=self.now)
        self.inspect_cards(self.now)
        card = self.saved_card()
        self.assertEqual((card["launch_deadline"], card["hold_from"]), (deadline, "launch_timeout"))
        with patch("labmon.ephemeral.register_agent", side_effect=AssertionError("禁止重签")):
            probe, = AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"]
            self.assertTrue(probe["payload"]["probe_only"])
            self.assertNotIn("agent_token", probe["payload"])
            late = CLP.materialize_provider_command(self.pid, cmd, t=self.now)
            self.assertTrue(late is None or late["payload"]["probe_only"])
            self.assertIsNone(CLP.materialize_provider_command(self.pid, probe, t=deadline+provider.LAUNCH_PROBE_GRACE_S))
        self.assertEqual(self.saved_card()["pending_job"]["attempt_id"], job["attempt_id"])

    def _cold_drive_proof(self):
        from tests.test_colab_relay import launch_probe_vm
        self.reserve(hot=False)
        job, = self.exchange()
        self.exchange(dict(job, state="ready", cwd_rel="."))
        cmd, = AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"]
        pl = cmd["payload"]
        self.now = self.saved_card()["launch_deadline"] + 1
        live = dict(name=self.name, endpoint="test", status="ACTIVE", local_busy=False)
        self.hb.update(sample_id="核对", observed_at=self.now, sessions=[live], reconciled=True, sessions_complete=True)
        AG.provider_record_heartbeat(self.pid, self.hb, provider_id="p1", t=self.now)
        # 用输入准备实际写出的空同步元数据。只有工作区输入，不存在训练产出。
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ckpt = tmp / "leases" / pl["attempt_id"] / "ckpt"
        ckpt.mkdir(parents=True)
        DS.write_sync_state(ckpt / DS.SYNC_STATE_FILE, stage="ok", run_id=pl["instance_id"], attempt_id=pl["attempt_id"])
        args = dict(probe_launch=True, verify_unstarted=True, vm_launch_op_id=cmd["op_id"],
                    **{k: pl[k] for k in ("instance_id", "lease_id", "lease_gen", "attempt_id")})
        evidence = launch_probe_vm(tmp)(args)
        ack = dict(op="launch_worker", op_id=cmd["op_id"], ok=False, error_kind="lost", control_gen=cmd["control_gen"],
                   launch_retry=0, launch_probe_seq=1, reconciled=True, pool_id=self.pid, session_name=self.name,
                   endpoint=pl["endpoint"], host_id=pl["host_id"], **evidence)
        def seed(conn, grab, card):
            conn.execute("""INSERT INTO colab_public_refs(pool_id,shared_id,resource,job_id,attempt_id,lease_id,lease_gen,last_used_at)
                VALUES(?,?,?,?,?,?,?,?)""", (self.pid, "demo", "weights/test", pl["job_id"], pl["attempt_id"],
                                              pl["lease_id"], pl["lease_gen"], self.now))
        self.transaction(seed)
        return pl, ack

    def test_unstarted_drive_binding_changes_during_wait(self):
        pl, ack = self._cold_drive_proof()
        self.now += 1
        self.hb.update(sample_id="在途", observed_at=self.now, inflight_ops=["other"])
        AG.provider_record_heartbeat(self.pid, self.hb, provider_id="p1", t=self.now)
        CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)
        self.assertTrue(self.saved_card()["launch_probe_pending"])
        self.transaction(lambda conn, g, c: conn.execute("UPDATE colab_drive_shares SET generation=generation+1"))
        self.now += 1
        self.hb.update(sample_id="空闲", observed_at=self.now, inflight_ops=[])
        AG.provider_record_heartbeat(self.pid, self.hb, provider_id="p1", t=self.now)
        CLP.colab_grab_tick(self.pid, t=self.now)
        self.assertNotIn("launch_probe_pending", self.saved_card())
        self.transaction(lambda conn, g, c: conn.execute("UPDATE colab_drive_shares SET generation=generation-1"))
        detail = CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)["detail"]
        self.assertEqual(detail["action"], "held")
        self.assertTrue(DB.launch_reserved(self.saved_card()))
        with DB.colab_read_conn() as conn:
            self.assertEqual(conn.execute("SELECT active FROM colab_public_refs WHERE attempt_id=?", (pl["attempt_id"],)).fetchone()[0], 1)

    def test_unstarted_cold_drive_reservation(self):
        pl, ack = self._cold_drive_proof()
        self.transaction(lambda conn, g, c: conn.execute("UPDATE colab_drive_shares SET generation=generation+1"))
        detail = CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)["detail"]
        self.assertEqual(detail["action"], "held")
        self.assertTrue(DB.launch_reserved(self.saved_card()))
        self.transaction(lambda conn, g, c: conn.execute("UPDATE colab_drive_shares SET generation=generation-1"))
        ack["launch_probe_seq"] += 1
        detail = CLP.handle_provider_ack(self.pid, ack, provider_id="p1", t=self.now)["detail"]
        self.assertEqual(detail["action"], "requeued")
        card = self.saved_card()
        self.assertEqual((card["state"], card["result_state"]), ("warm_idle", "not_required"))
        self.assertFalse(any(k in card for k in ("pending_job", "lease_id", "prepared_launch", "drive_stage", "sync_mode")))
        with DB.colab_read_conn() as conn:
            self.assertEqual(conn.execute("SELECT active FROM colab_public_refs WHERE attempt_id=?", (pl["attempt_id"],)).fetchone()[0], 0)
            self.assertIsNotNone(CLP._job_schedulable_in_conn(conn, self.pid, pl["job_id"], now=self.now,
                                grab=CLP.get_pool(self.pid)["provider_state"]["grab"]))

    def test_shrink_after_cold_input_ready(self):
        self.reserve(hot=False)
        job, = self.exchange()
        self.exchange(dict(job, state="ready", cwd_rel="code"))
        cmd, = self.transaction(lambda conn, grab, card: grab["pending_outbox"])
        self.assertEqual(cmd["op"], "launch_worker")
        CLP.update_pool_config(self.pid, {"targets": ["L4"]}, who=self.owner, t=self.now)
        self.assertIsNone(CLP.materialize_provider_command(self.pid, cmd, t=self.now+1, delivery={}))

        def check(conn, grab, card):
            self.assertEqual((card["state"], card["hold_from"]), ("reconcile_hold", "target_revoked"))
            self.assertNotIn("stop_op_id", card)
            self.assertEqual(conn.execute("SELECT status FROM colab_jobs WHERE job_id=?",
                                          (self.ids["train"],)).fetchone()[0], "queued")
        self.transaction(check)

    def test_skip(self):
        res = self.reserve("skip")
        self.assertEqual(res["payload"]["sync_mode"], "off")
        self.assertFalse(res["payload"]["require_drive_sync"])
        self.assertFalse(self.exchange())

    def test_missing_capability_cannot_downgrade(self):
        self.reserve()
        job, = self.exchange()
        self.exchange(dict(job, state="ready", cwd_rel="."))
        with patch.object(AG, "provider_status", return_value={}):
            with DB.colab_read_conn() as conn:
                policy = DP.policy(conn, self.pid, self.now)
                pending = dict(project=self.proj, submitted_by=self.member.name)
                self.assertIsNone(DP.plan_for(pending, policy))
                self.assertEqual(pending["drive_block_reason"], "drive_not_ready")
                pending["hints"] = {"drive": "none"}
                self.assertEqual(DP.plan_for(pending, policy)["mode"], "off")
            self.assertFalse(self.transaction(lambda conn, grab, card: DP.valid_start(conn, self.pid, card)))

    def test_batch_projection_one_query(self):
        from contextlib import nullcontext
        self.reserve()
        job, = self.exchange()
        attempts = [job["attempt_id"]] + [f"att-{i}" for i in range(999)]
        with DB.colab_read_conn() as conn, patch.object(DB, "colab_read_conn", return_value=nullcontext(conn)):
            seen = []
            conn.set_trace_callback(seen.append)
            rows = DP.results(self.proj, self.member.name, attempts=attempts)
        self.assertIn(job["attempt_id"], rows)
        self.assertEqual(sum("FROM colab_attempts" in sql for sql in seen), 1)

    def test_receipt_replay(self):
        self.reserve()
        job, = self.exchange()
        self.exchange(dict(job, state="ready", cwd_rel="."))
        self.report(job, warm_state="busy", stage="running", guard_state="active", drive_stage="running")
        receipt = dict(job, state="verified", folder_id="result", generation="g", final_gen="g")

        def verify(conn, grab, card):
            self.assertTrue(sync._verified(conn, card, receipt, self.now))
            before = conn.total_changes
            self.assertFalse(sync._verified(conn, card, receipt, self.now+1))
            self.assertEqual(before, conn.total_changes)
        self.transaction(verify)

    def test_assignment_until_double_confirmation(self):
        _, job = self.prepared()
        self.assertFalse(self.exchange())
        self.report(job, warm_state="busy", stage="running", guard_state="active", drive_stage="running")
        verified, = self.exchange(dict(job, state="verified", folder_id="result", generation="g", final_gen="f"))
        self.assertEqual(verified["verified"], DS.delivery_proof("result", "g", "f"))
        self.assertEqual(self.exchange(), [verified])
        self.report(job, warm_state="resetting", stage="exited", guard_state="idle",
                    result_state="confirmed", drive_stage="confirmed")
        self.assertEqual(self.transaction(lambda conn, g, c: c["result_state"]), "confirmed")
        self.assertFalse(self.exchange())

    def test_lost_start_ack_keeps_lease(self):
        res = self.reserve()
        job, = self.exchange()
        self.exchange(dict(job, state="ready", cwd_rel="."))
        self.transaction(lambda conn, grab, card: card.update(drive_stage="running"))
        ack = leases._dispatch_reserved_pool_lease_start(self.pid, res, self.now,
                                                        dispatch_fn=lambda *args: self.fail("不得重复派发"))
        self.assertFalse(ack["ok"])
        self.assertEqual(self.transaction(lambda conn, grab, card: card["state"]), "start_pending")
        self.assertEqual(self.exchange()[0]["attempt_id"], job["attempt_id"])

    def test_custom_drive_targets_follow_current_binding(self):
        self.reserve()
        self.transaction(lambda conn, g, c: sync._owner_binding(conn, self.pid, "owner", self.now))
        self.assertEqual(DP.scan_targets(self.pid, "wrong"), {})
        request = dict(self.hb, sample_id="targets", observed_at=self.now, owner_folder_id="owner", want_drive_targets=True)
        reply = CLP.handle_provider_heartbeat(self.pid, request, provider_id="p1", t=self.now)
        self.assertEqual(reply["drive_targets"], {"home": ["alt"]})
        self.transaction(lambda conn, g, c: conn.execute("UPDATE colab_drive_shares SET generation=generation+1"))
        self.assertEqual(DP.scan_targets(self.pid, "owner"), {})

    def test_hot_and_revoke(self):
        res = self.reserve("clone")
        self.assertFalse(leases._dispatch_reserved_pool_lease_start(self.pid, res, self.now,
                         dispatch_fn=lambda *args: self.fail("输入未准备"))["ok"])
        job, = self.exchange()
        self.assertFalse(job["pull"])
        self.assertEqual(job["previous_gen"], 2)
        self.assertEqual(job["relative_dir"], "projects/proj-b")
        self.transaction(lambda conn, g, c: conn.execute("UPDATE colab_drive_shares SET generation=generation+1"))
        self.assertFalse(self.exchange(dict(job, state="ready", cwd_rel=".")))
        self.assertFalse(self.transaction(lambda conn, g, c: DP.valid_start(conn, self.pid, c)))

        self.transaction(lambda conn, g, c: sync.inspect_delivery(conn, self.pid, c, self.now))
        self.assert_cancelled(job)

    def report(self, job, **fields):
        pl = {k: job[k] for k in G.IDENTITY}
        pl.update(guard_version=1, sync_protocol=1, **fields)
        return leases._reconcile_pool_lease_sync(self.pid, self.name, job["instance_id"], {"pool_lease": pl}, self.now)

    def prepared(self):
        res = self.reserve()
        job, = self.exchange()
        self.exchange(dict(job, state="ready", cwd_rel="."))
        return res, job

    def result_state(self, job):
        path = "/api/colab/pools/" + self.pid + "/result"
        url = f"{path}?project={self.proj}&job_id={self.ids['train']}&attempt_id={job['attempt_id']}"
        handler = SimpleNamespace(path=url, _json=lambda code, value, **kw: (code, value))
        code, row = serve.Handler._get_colab_result(handler, self.member, path)
        self.assertEqual(code, 200)
        return row["drive_result"]["state"]

    def test_safe_start_failure(self):
        _, job = self.prepared()
        self.report(job, warm_state="start_failed", start_safe=True)
        self.assertEqual(self.transaction(lambda conn, g, c: c["state"]), "warm_idle")
        self.assertEqual(self.result_state(job), "not_started")

        self.reserve("clone")
        self.assertEqual(self.exchange()[0]["previous_gen"], job["lease_gen"])

    def test_budget_before_start(self):
        self.reserve()
        job, = self.exchange()
        cand = dict(job, host_id=self.name, max_cu=1, est_cu=1)
        _, gen, _ = budgets._claim_budget_stop(cand, self.now)
        self.assertEqual(gen, 0)
        self.assert_cancelled(job)
        self.assertEqual(self.result_state(job), "not_started")

    def assert_cancelled(self, job):
        self.assertEqual(self.transaction(lambda conn, g, c: c["state"]), "reconcile_hold")
        self.hb["drive_sync_ready"] = False
        cancel, = self.exchange()
        self.assertEqual(cancel["drive_stage"], "cancel_prepare")
        self.assertEqual(cancel["attempt_id"], job["attempt_id"])
        self.assertNotIn("folder_id", cancel)
        self.hb["sessions_ambiguous"] = True
        self.assertFalse(self.exchange())
        self.hb["sessions_ambiguous"] = False
        self.assertEqual(self.exchange(), [cancel])
        ack = self.cancel_on_vm(cancel)
        self.assertEqual(ack["state"], "prepare_cancelled")
        self.assertEqual(self.exchange(dict(ack, lease_id="stale")), [cancel])
        self.assertFalse(self.exchange(ack))
        self.assertEqual(self.transaction(lambda conn, g, c: c["state"]), "warm_idle")
        self.hb["drive_sync_ready"] = True

    def test_release_survives_late_refusal(self):
        res, job = self.prepared()

        def reject(*args, **kw):
            CLP.queue_kill(self.owner, self.proj, self.pid, "train", release=True, t=self.now+1,
                           dispatch_fn=lambda *_: dict(ok=True, data=dict(stage="accepted")))
            self.assertEqual(self.saved_card()["state"], "draining_release")
            return dict(ok=False, rc=2, data=dict(unexecuted=True))

        result = leases._dispatch_reserved_pool_lease_start(self.pid, res, self.now, dispatch_fn=reject)
        self.assertTrue(result["rolled_back"])
        self.assertEqual(self.result_state(job), "not_started")
        self.assertTrue(self.saved_card().get("release_after_cancel"))
        cancel, = self.exchange()
        self.assertEqual(cancel["drive_stage"], "cancel_prepare")
        self.transaction(lambda conn, grab, card: card.update(start_fail_count=3, hold_after_cancel=True))
        with patch.object(sync.attempts, "_enter_releasing_in_tx", return_value=None):
            self.assertFalse(self.exchange(cancel_receipt(cancel)))
        card = self.saved_card()
        self.assertTrue(card["release_after_cancel"])
        self.assertEqual(card["cancel_progress"]["last_error_code"], "release_pending")
        self.assertEqual(card["state"], "reconcile_hold")
        self.assertFalse(self.exchange(cancel_receipt(cancel)))
        card = self.saved_card()
        self.assertNotIn("release_after_cancel", card)
        self.assertEqual(card["state"], "releasing")
        self.assertTrue(card["stop_op_id"])

    def test_rejected_before_execution(self):
        res, job = self.prepared()
        leases._dispatch_reserved_pool_lease_start(self.pid, res, self.now,
            dispatch_fn=lambda *a, **kw: dict(ok=False, rc=2, data=dict(unexecuted=True)))
        self.assert_cancelled(job)
        self.assertEqual(self.result_state(job), "not_started")
        self.reserve("clone")
        self.assertEqual(self.exchange()[0]["previous_gen"], job["previous_gen"])

    def test_three_prepared_refusals_hold_after_cancel(self):
        calls = []

        def refuse(host, op, payload):
            calls.append(payload["attempt_id"])
            return dict(ok=False, rc=2, data=dict(unexecuted=True))

        for count in range(1, 4):
            res, job = self.prepared()
            result = leases._dispatch_reserved_pool_lease_start(self.pid, res, self.now, dispatch_fn=refuse)
            self.assertTrue(result["rolled_back"])
            self.assertEqual(self.result_state(job), "not_started")
            leases._dispatch_reserved_pool_lease_start(self.pid, res, self.now, dispatch_fn=refuse)
            cancel, = self.exchange()
            self.assertEqual(cancel["attempt_id"], job["attempt_id"])
            self.assertEqual(cancel["drive_stage"], "cancel_prepare")
            card = self.saved_card()
            self.assertEqual(card["state"], "reconcile_hold")
            self.assertEqual(card.get("start_fail_count"), count)
            self.assertNotIn("stop_op_id", card)
            self.assertFalse(card.get("release_after_cancel"))
            ack = cancel_receipt(cancel)
            self.assertEqual(self.exchange(dict(ack, attempt_id="old")), [cancel])
            self.assertFalse(self.exchange(ack))
            self.assertFalse(self.exchange(ack))
            self.assertEqual(self.saved_card()["state"], "warm_idle" if count < 3 else "reconcile_hold")
            self.now += 1
        self.assertEqual(self.saved_card()["hold_from"], "start_failed")
        self.assertNotIn("stop_op_id", self.saved_card())
        with self.assertRaises(CLP.ColabPoolError):
            CLP.dispatch_pool_lease_start(self.pid, self.name, self.ids["train"], t=self.now, dispatch_fn=refuse)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(set(calls)), 3)
        self.name = "card-2"
        _register_online_pool_card(self.name, "inst-2", now=self.now)
        self.transaction(lambda conn, grab, card: card.update(vm_launch_op_id="launch-2"))
        res = CLP.dispatch_pool_lease_start(self.pid, self.name, self.ids["train"], t=self.now, dispatch_fn=refuse)
        self.assertEqual(res["reason"], "preparing")
        job, = self.exchange()
        self.assertEqual(job["job_id"], self.ids["train"])
        self.assertEqual(job["instance_id"], "inst-2")
        self.assertNotIn(job["attempt_id"], calls)
        self.exchange(dict(job, state="ready", cwd_rel="."))
        card = self.saved_card()
        reservation = dict(card, gen=job["lease_gen"], payload=card["start_op_payload"])
        started = leases._dispatch_reserved_pool_lease_start(self.pid, reservation, self.now,
            dispatch_fn=lambda *_: dict(ok=True, data=dict(warm_state="busy", stage="running")))
        self.assertTrue(started["confirmed_running"])

    def test_invalid_input_reuse(self):
        self.reserve()
        job, = self.exchange()
        self.exchange(dict(job, state="invalid_input"))
        self.transaction(lambda conn, g, c: sync.inspect_delivery(conn, self.pid, c, self.now))
        self.assert_cancelled(job)
        self.now += 10
        self.reserve("clone")
        self.assertEqual(self.exchange()[0]["remaining_s"], 300)

    def test_missing_start_proof(self):
        _, job = self.prepared()
        self.report(job, warm_state="start_failed")
        self.assertEqual(self.transaction(lambda conn, g, c: c["state"]), "reconcile_hold")
        self.assertNotEqual(self.result_state(job), "not_started")

    def test_uncertain_start(self):
        _, job = self.prepared()
        self.report(job, warm_state="start_failed", start_safe=False)
        self.assertNotEqual(self.result_state(job), "not_started")
        self.assertEqual(self.transaction(lambda conn, g, c: c["attempt_id"]), job["attempt_id"])

    def test_budget_cleanup_keeps_delivery(self):
        _, job = self.prepared()
        self.report(job, warm_state="busy", stage="running", guard_state="active", drive_stage="running")
        aid = job["attempt_id"]
        lid, gen, _ = budgets._claim_budget_stop(dict(job, host_id=self.name, max_cu=1, est_cu=1), self.now)
        payload = dict(pool_id=self.pid, attempt_id=aid, instance_id=job["instance_id"], lease_id=lid, gen=gen, release=False)
        leases.reconcile_reset_ack(self.name, payload, dict(stage="cleaned", warm_state="warm_idle"), self.now)
        self.assertEqual(self.transaction(lambda conn, g, c: c["attempt_id"]), aid)
        self.assertNotEqual(self.result_state(job), "not_started")

    def test_reset_during_preparation(self):
        self.reserve()
        job, = self.exchange()
        def reset(conn, grab, card):
            leases._mark_card_resetting_in_tx(conn, card, hid=self.name, now=self.now)
            self.assertTrue(sync.inspect_delivery(conn, self.pid, card, self.now))
        self.transaction(reset)
        card = self.saved_card()
        self.assertEqual(card["vm_launch_op_id"], job["vm_launch_op_id"])
        self.assertNotIn("reset_gen", card)
        self.assertEqual(card["cancel_prepare"]["lease_gen"], job["lease_gen"])
        self.assert_cancelled(job)

    def test_lost_preparing(self):
        self.reserve()
        job, = self.exchange()
        self.transaction(lambda conn, grab, card: sync.record_lost(conn, card, self.now))
        self.assertEqual(self.result_state(job), "not_started")
        self.assertFalse(DP.delivery_alerts(self.proj, self.member.name))

    def test_missing_session_delivery(self):
        _, job = self.prepared()
        self.report(job, warm_state="busy", stage="running", guard_state="active", drive_stage="running")
        def missing(conn, grab, card):
            for seq in (1, 2):
                _, _, gone = sessions._sync_warm_cards_from_sessions(
                    grab, [], self.now+seq, pid=self.pid, conn=conn, sample_key=f"empty-{seq}",
                    observed_at=self.now+seq, has_sample_identity=True, provider_id="p1")
                self.assertEqual(len(gone), seq-1)
        self.transaction(missing)
        self.assertEqual(self.result_state(job), "expired")

    def test_reclaimed_delivery(self):
        from labmon.colab_pool import grab
        _, job = self.prepared()
        self.report(job, warm_state="busy", stage="running", guard_state="active", drive_stage="running")
        body = dict(status="reclaimed", session_name=self.name, instance_id=job["instance_id"],
                    launch_op_id="launch", attempt_id=job["attempt_id"])
        ack = grab._handle_keepalive_ack(self.pid, "lost", body, self.now)
        self.assertEqual(ack["action"], "reclaimed_cleaned")
        self.assertEqual(self.result_state(job), "expired")

    def overview_snapshot(self):
        from labmon import caps, ephemeral as ep, overview
        _, job = self.prepared()
        aid = job["attempt_id"]
        self.confirm_delivery(job)
        rec = dict(self.rec, project=self.proj, last_seen=self.now,
                   jobs=[dict(id="train", attempt_id=aid, status="failed", rc=7)])
        cfg = ep._agent_host_cfg(rec)
        ended = ep._ended_entry(rec, {self.proj})
        host = overview._host_entry(cfg, dict(usage=ended["done"]), None, False, None, serve.state_dir(), self.now)
        host.update(ephemeral=True, project=self.proj, instance_id=rec["instance_id"])
        ep._attach_colab_pool(host, rec)
        self.assertEqual(caps.host_caps(cfg), caps.caps_of_entry(host))
        snap = dict(hosts=[host], ephemeral_ended=[ended], projects=[dict(id=self.proj)])
        return snap

    def test_overview_delivery(self):
        snap = self.overview_snapshot()
        def read(who):
            return U.view(who, snap, lite=True)
        admin = U.Ident(self.owner.name, "admin", frozenset({"read"}), "session", "h")
        for who in (admin, self.other):
            projected = DP.attach_history(json.loads(json.dumps(snap)), who)
            self.assertEqual(projected["hosts"][0]["done"][0]["drive_result"]["state"], "confirmed")
            self.assertNotIn("fetch_command", json.dumps(projected))
            self.assertNotIn("private-folder", json.dumps(projected))
        for who in (admin, self.member, self.other, self.member, admin):
            view = read(who)
            if who == self.member:
                for key in ("hosts", "ephemeral_ended"):
                    result = view[key][0]["done"][0]["drive_result"]
                    self.assertIn("fetch", result["fetch_command"])
                    self.assertIn("private-folder", result["web_url"])
            else:
                self.assertNotIn("private-folder", json.dumps(view))
                self.assertNotIn("fetch_command", json.dumps(view))
            self.assertNotIn("drive_result", json.dumps(snap))
        self.assertNotIn("drive_result", json.dumps(DP.attach_history(json.loads(json.dumps(snap)), None)))
        for group in ("hosts", "ephemeral_ended"):
            snap[group][0].pop("colab_pool")
        self.assertNotIn("drive_result", json.dumps(read(self.member)))

    def test_overview_batch_identity(self):
        from contextlib import nullcontext
        snap = self.overview_snapshot()
        row = snap["hosts"][0]["done"][0]
        snap["hosts"][0]["done"].extend([dict(row, project="another"), dict(row, name="other")])
        with DB.colab_read_conn() as conn, patch.object(DB, "colab_read_conn", return_value=nullcontext(conn)):
            seen = []
            conn.set_trace_callback(seen.append)
            DP.attach_history(snap, self.member)
        self.assertEqual(sum("FROM colab_attempts" in sql for sql in seen), 1)
        self.assertEqual(["drive_result" in r for r in snap["hosts"][0]["done"]], [True, False, False])
        self.assertIn("drive_result", snap["ephemeral_ended"][0]["done"][0])

    def test_overview_cache_permissions(self):
        from labmon.colab_pool import sharing
        snap = self.overview_snapshot()
        path = serve.state_dir() / "snapshot.json"
        path.write_text(json.dumps(snap), encoding="utf-8")
        def read():
            return serve._packed_raw(serve._overview_packed(self.member))
        self.assertIn(b"private-folder", read())
        self.transaction(lambda conn, g, c: sharing.set_share_target_in_tx(
            conn, self.pid, self.member.name, "new@example.org", self.now))
        self.assertNotIn(b"private-folder", read())
        self.assertNotIn(b"fetch_command", read())
        self.assertNotIn("drive_result", path.read_text(encoding="utf-8"))

    def test_overview_revoked_share(self):
        snap = self.overview_snapshot()
        self.transaction(lambda conn, g, c: conn.execute("UPDATE colab_drive_shares SET state='revoked'"))
        view = U.view(self.member, snap)
        self.assertNotIn("private-folder", json.dumps(view))
        self.assertNotIn("fetch_command", json.dumps(view))

    def test_overview_membership(self):
        snap = self.overview_snapshot()
        self.transaction(lambda conn, g, c: conn.execute("DELETE FROM colab_pool_members WHERE user=?", (self.member.name,)))
        self.assertNotIn("fetch_command", json.dumps(U.view(self.member, snap)))
        self.assertNotIn("private-folder", json.dumps(DP.attach_history(snap, self.member)))

    def pushing_delivery(self):
        _, job = self.prepared()
        self.report(job, warm_state="busy", stage="running", guard_state="active", drive_stage="running")
        self.now += 3
        CLP.record_attempt_finish(job["attempt_id"], status="failed", rc=7, t=self.now)
        self.transaction(lambda conn, g, card: leases._mark_card_resetting_in_tx(conn, card, hid=self.name, now=self.now))
        job, = self.exchange()
        for stage in ("finalizing", "pushing_out"):
            self.report(job, warm_state="resetting", stage="exited", result_state="pending", drive_stage=stage)
            job, = self.exchange()
            self.assertEqual(job["drive_stage"], stage)
        return job

    def remove_and_readd(self, job):
        CLP.queue_rm(self.member, self.proj, self.pid, "jobs.txt", ["train"], t=self.now)
        with DB.colab_read_conn() as conn:
            self.assertIsNone(conn.execute("SELECT job_id FROM colab_attempts WHERE attempt_id=?",
                                           (job["attempt_id"],)).fetchone()[0])
        new = CLP.queue_add(self.member, self.proj, self.pid, "jobs.txt", ["train|echo new"], t=self.now)
        self.assertNotEqual(new["job_ids"]["train"], job["job_id"])
        return new["job_ids"]["train"]

    def test_removed_delivery(self):
        from labmon.colab_auto_sync import AutoSync
        job = self.pushing_delivery()
        local = dict(instance_id=job["instance_id"], launch_op_id=job["vm_launch_op_id"])
        host = SimpleNamespace(reconciled=True, stop_ev=Event(), pool_id=self.pid, sharing=SimpleNamespace(runtime=None),
                               _session_cards=lambda: {}, _is_owned_locally=lambda *args: True,
                               state=SimpleNamespace(managed_sessions=lambda: {self.name: local},
                                                     note_managed_session=lambda name, fields: local.update(fields)))
        engine = AutoSync(host)
        self.addCleanup(engine.pool.shutdown)
        live = [dict(name=self.name, endpoint=job["endpoint"])]
        engine.reconcile([job], live)
        active = engine.current[self.name]
        new_id = self.remove_and_readd(job)
        self.assert_origin(job)
        engine.reconcile(self.exchange(), live)
        self.assertTrue(engine._authorized(active))
        self.report(job, warm_state="resetting", stage="exited", guard_state="rescuing",
                    drive_stage="rescuing", rescue_hard_rem_s=100, result_state="failed")
        retry, = self.exchange()
        self.assertEqual(retry["drive_stage"], "rescuing")
        self.assertEqual(retry["job_id"], job["job_id"])
        engine.reconcile([retry], live)
        self.assertTrue(engine._authorized(active))
        result = dict(active, final_ok=True, marker="SYNC_OUT_OK", stage="ok", run_id=active["instance_id"],
                      member_folder_id=active["folder_id"], folder_id="result", generation="g", final_gen="f")
        engine._save_output(active, result, self.fail)
        receipt, = engine.receipts()
        self.assertEqual(receipt["state"], "verified")
        verified, = self.exchange(receipt)
        self.assertEqual(verified["verified"], engine.proof(receipt))
        self.assertNotEqual(self.result_state(job), "confirmed")
        self.report(job, warm_state="warm_idle", stage="cleaned", guard_state="idle",
                    result_state="confirmed", drive_stage="confirmed")
        self.assertEqual(self.result_state(job), "confirmed")
        rows = DP.results(self.proj, self.member, pool=self.pid, job_id=job["job_id"])
        row = rows[job["attempt_id"]]
        self.assertEqual(row["job_id"], job["job_id"])
        self.assertIn(f"--job {job['job_id']} ", row["drive_result"]["fetch_command"])
        self.assertFalse(DP.results(self.proj, self.member, pool=self.pid, job_id=new_id))
        with DB.colab_read_conn() as conn:
            self.assertEqual(tuple(conn.execute("SELECT status,current_attempt_id FROM colab_jobs WHERE job_id=?",
                                                (new_id,)).fetchone()), ("queued", None))

    def assert_denied(self, reason):
        with self.assertLogs(sync.__name__, level="DEBUG") as logs:
            self.assertFalse(self.exchange())
        self.assertEqual(logs.records[-1].getMessage(), "同步未授权 reason=" + reason)

    def test_legacy_delivery_keeps_link_before_delete(self):
        job = self.pushing_delivery()
        def legacy(meta):
            meta.pop("origin_job_id")
            meta.pop("origin_lease_id")
            meta["drive_plan"].pop("folder_id")
            return True
        with DB.colab_write_tx("还原旧同步计划") as conn:
            sync._update_attempt_meta_in_tx(conn, job["attempt_id"], legacy)
        self.remove_and_readd(job)
        self.assertEqual(self.exchange(), [job])
        with DB.colab_write_tx("旧租约不再指向本次尝试") as conn:
            conn.execute("UPDATE colab_leases SET attempt_id=NULL WHERE lease_id=?", (job["lease_id"],))
        self.assert_denied("identity_mismatch")

    def test_removed_delivery_permissions(self):
        self.remove_and_readd(self.pushing_delivery())
        for change in ("generation=generation+1", "binding_id='other'", "folder_id='other'", "state='revoked'"):
            with self.subTest(change=change):
                with DB.colab_write_tx("更换目录绑定") as conn:
                    conn.execute(f"UPDATE colab_drive_shares SET {change} WHERE user=?", (self.member.name,))
                self.assert_denied("binding_changed")
                with DB.colab_write_tx("还原目录绑定") as conn:
                    conn.execute("""UPDATE colab_drive_shares SET generation=1,binding_id='bind',folder_id='home',
                                    state='shared' WHERE user=?""", (self.member.name,))
                self.assertTrue(self.exchange())
        with DB.colab_write_tx("撤销成员") as conn:
            conn.execute("DELETE FROM colab_pool_members WHERE pool_id=? AND user=?", (self.pid, self.member.name))
        self.assert_denied("member_revoked")

    def test_removed_delivery_requires_origin_and_exit(self):
        job = self.pushing_delivery()
        new_id = self.remove_and_readd(job)
        self.transaction(lambda db, grab, card: card.update(compute_state="running"))
        self.assert_denied("job_deleted")
        self.transaction(lambda db, grab, card: card.update(compute_state="ended", job_id=new_id))
        self.assert_denied("identity_mismatch")
        self.transaction(lambda db, grab, card: card.update(job_id=job["job_id"]))
        with DB.colab_write_tx("模拟旧尝试缺少原编号") as conn:
            sync._update_attempt_meta_in_tx(conn, job["attempt_id"], lambda meta: bool(meta.pop("origin_job_id")))
        self.assert_denied("origin_job_missing")
        self.assertFalse(DP.results(self.proj, self.member, pool=self.pid, job_id=job["job_id"]))

    def test_removed_delivery_fences(self):
        job = self.pushing_delivery()
        self.remove_and_readd(job)
        card = self.saved_card()
        for field, wrong in (("reset_attempt_id", "other"), ("reset_lease_id", "other"),
                             ("instance_id", "other"), ("project", "other"), ("host_id", "other")):
            with self.subTest(field=field):
                self.transaction(lambda db, grab, slot: slot.update({field: wrong}))
                self.assert_denied("identity_mismatch")
                self.transaction(lambda db, grab, slot: slot.update({field: card[field]}))
        self.assertTrue(self.exchange())
        self.now = guard.delivery_deadline(card)
        self.assert_denied("deadline_expired")

    def test_preparing_requires_queue_row(self):
        for hot in (True, False):
            if not hot:
                self.setup_pool()
            self.reserve(hot=hot)
            job, = self.exchange()
            with self.assertRaises(CLP.ColabPoolError):
                CLP.queue_rm(self.member, self.proj, self.pid, "jobs.txt", ["train"], t=self.now)
            # 正常删队会拒绝启动中的任务，直接制造外键置空验证同步层自己的门禁。
            with DB.colab_write_tx("模拟启动中队列行丢失") as conn:
                conn.execute("DELETE FROM colab_jobs WHERE job_id=?", (job["job_id"],))
            self.assert_denied("job_deleted")

    def test_running_requires_current_attempt(self):
        _, job = self.prepared()
        self.report(job, warm_state="busy", stage="running", guard_state="active", drive_stage="running")
        with DB.colab_write_tx("模拟任务状态错位") as conn:
            conn.execute("UPDATE colab_jobs SET status='failed' WHERE job_id=?", (job["job_id"],))
        self.assert_denied("job_state_ineligible")
        with DB.colab_write_tx("模拟当前尝试错位") as conn:
            conn.execute("UPDATE colab_jobs SET status='running',current_attempt_id=NULL WHERE job_id=?", (job["job_id"],))
        self.assert_denied("identity_mismatch")

    def confirm_delivery(self, job):
        aid = job["attempt_id"]
        self.report(job, warm_state="busy", stage="running", guard_state="active", drive_stage="running")
        self.now += 3
        CLP.record_attempt_finish(aid, status="failed", rc=7, t=self.now)
        self.transaction(lambda conn, g, card: leases._mark_card_resetting_in_tx(conn, card, hid=self.name, now=self.now))
        job, = self.exchange()
        self.report(job, warm_state="resetting", stage="exited", result_state="pending", drive_stage="finalizing")
        out = PJ.out_dir(self.proj)
        watch = waits.JobWatch(dict(id=self.proj), out, ["train"], viewer=self.member.name)
        key = (self.proj, "train")
        self.assertFalse(watch.check()[key]["final"])
        recv = dict(job, state="verified", folder_id="private-folder", generation="g", final_gen="g")
        old, = self.exchange(dict(recv, lease_gen=1))
        self.assertFalse(old["verified"])
        verified, = self.exchange(recv)
        self.assertTrue(verified["verified"])
        self.report(job, warm_state="warm_idle", stage="cleaned", guard_state="idle",
                    result_state="confirmed", drive_stage="confirmed")
        return watch, key, out

    def test_wait_and_private_cache(self):
        self.reserve()
        job, = self.exchange()
        aid = job["attempt_id"]
        self.exchange(dict(job, state="ready", cwd_rel="src"))
        watch, key, out = self.confirm_delivery(job)
        row = watch.check()[key]
        self.assertTrue(row["final"])
        self.assertEqual(row["st"], "failed")
        self.assertIn("fetch", row["drive_result"]["fetch_command"])
        self.assertNotIn("private-folder", json.dumps(watch.state()))
        self.assertEqual(row["attempt_id"], aid)
        from labmon.__main__ import _print_wait_jobs
        group = [dict(name=str(i), st="done", text="完成") for i in range(6)]
        with redirect_stdout(io.StringIO()) as stream:
            _print_wait_jobs([*group, dict(row, name="train")], {}, done=True)
        self.assertIn(row["drive_result"]["fetch_command"], stream.getvalue())
        self.check_result_route(aid)
        self.check_cache(aid, out)

    def check_result_route(self, aid):
        path = "/api/colab/pools/" + self.pid + "/result"
        url = f"{path}?project={self.proj}&job_id={self.ids['train']}"
        def read(who, suffix=""):
            handler = SimpleNamespace(path=url+suffix, _json=lambda code, value, **kw: (code, value))
            return serve.Handler._get_colab_result(handler, who, path)
        admin = U.Ident(self.owner.name, "admin", frozenset({"read"}), "session", "h")
        self.assertEqual(read(admin)[0], 404)
        outsider = U.Ident("outside", "admin", frozenset({"read"}), "session", "h")
        self.assertEqual(read(U.read_viewer(outsider, "all"))[0], 403)
        self.assertEqual(read(self.member)[1]["attempt_id"], aid)
        self.assertEqual(read(self.member, "&attempt_id=unknown")[0], 404)
        self.assertEqual(read(self.member, "&attempt_id="+aid)[1]["drive_result"]["folder_id"], "private-folder")
        self.assertEqual(read(admin)[0], 404)
        rows = CLP.queue_ls(self.member, self.proj, pool_id=self.pid)
        self.assertIn("private-folder", json.dumps(rows))
        self.assertNotIn("private-folder", json.dumps(CLP.queue_ls(admin, self.proj, pool_id=self.pid)))

    def check_cache(self, aid, out):
        admin = U.Ident(self.owner.name, "admin", frozenset({"read"}), "session", "h")
        lanes, jobs, _ = CLP.waits_project_snapshot_overlay(self.proj)
        snap = dict(id=self.proj, jobs=jobs, lanes=lanes, hosts=[], generated=self.now)
        out.mkdir(parents=True, exist_ok=True)
        (out / "snapshot.json").write_text(json.dumps(snap), encoding="utf-8")
        proj = serve.Project(self.proj)
        def read(who):
            return serve._packed_raw(serve._proj_snap_entry(proj, who)[1])
        for first, second in ((admin, self.member), (self.member, admin)):
            serve._PROJ_SNAP_CACHE.clear()
            for who in (first, second):
                self.assertEqual(b"private-folder" in read(who), who == self.member)
            with self.assertRaises(U.Denied):
                read(self.other)
            self.assertNotIn("private-folder", json.dumps(serve._project_projection(snap, self.other, self.proj)))
        self.assertNotIn("private-folder", json.dumps(snap))
        self.transaction(lambda conn, g, c: conn.execute("UPDATE colab_drive_shares SET generation=generation+1"))
        self.assertNotIn(b"private-folder", read(self.member))

    def test_revoke_preparing(self):
        for action in ("remove", "leave", "delete"):
            with self.subTest(action=action), patch("labmon.ephemeral.request_stop_for_attempt") as stop:
                if action != "remove":
                    self.setup_pool()
                self.reserve()
                job, = self.exchange()
                if action == "remove":
                    CLP.remove_member(self.pid, self.member.name, who=self.owner, t=self.now)
                elif action == "leave":
                    CLP.leave_pool(self.pid, who=self.member)
                else:
                    CLP.remove_user_memberships(self.member.name)
                stop.assert_not_called()
                card = self.saved_card()
                self.assertEqual(card["vm_launch_op_id"], job["vm_launch_op_id"])
                self.assertEqual(card["lease_gen"], job["previous_gen"])
                with DB.colab_write_tx("核对未执行终态") as conn:
                    row = conn.execute("""SELECT j.status,a.status,l.state,a.meta_json FROM colab_attempts a
                        JOIN colab_jobs j ON j.job_id=a.job_id JOIN colab_leases l ON l.attempt_id=a.attempt_id
                        WHERE a.attempt_id=?""", (job["attempt_id"],)).fetchone()
                    self.assertEqual(tuple(row[:3]), ("killed", "killed", "released"))
                    self.assertEqual(json.loads(row[3])["drive_result"]["state"], "not_started")
                self.assert_cancelled(job)

    def test_release_preparing(self):
        self.reserve()
        job, = self.exchange()
        reservation = self.reserve_on_vm(job)
        CLP.queue_kill(self.owner, self.proj, self.pid, "train", release=True, t=self.now,
                       dispatch_fn=lambda *a: self.fail("未启动不能重置"))
        card = self.saved_card()
        self.assertEqual(card["state"], "reconcile_hold")
        self.assertNotIn("stop_op_id", card)
        cancel, = self.exchange()
        self.assertEqual(cancel["drive_stage"], "cancel_prepare")
        self.assertEqual(cancel["attempt_id"], job["attempt_id"])
        ack = self.cancel_on_vm(cancel, reservation)
        root, prev, _, _ = reservation
        self.assertEqual(self.exchange(dict(ack, lease_id="old")), [cancel])
        self.assertFalse(self.exchange(ack))
        card = self.saved_card()
        self.assertEqual(card["state"], "releasing")
        self.assertTrue(card["stop_op_id"])
        self.assertNotIn("release_after_cancel", card)
        self.assertTrue(G.claim_release(root, G.identity(prev), now_mono=time.monotonic(), immediate=True,
                                        inspect=lambda state: ("ended", "not_required")))

    def assert_delivery_expires(self, job):
        end = self.now + 1800
        card = self.saved_card()
        self.assertEqual(card.get("delivery_until"), end)
        self.inspect_cards(end-1)
        self.assertEqual(self.saved_card()["state"], card["state"])
        self.assertTrue(guard.delivery_expired(card, now=end))
        self.assertEqual(guard.result_release_decision(card, now=end), "hold")
        self.assertTrue(self.inspect_cards(end))
        held = self.saved_card()
        self.assertEqual((held["state"], held["hold_from"]), ("reconcile_hold", "result_unconfirmed"))
        self.assertNotIn("stop_op_id", held)
        with DB.colab_write_tx("核对交付超时") as conn:
            meta, = conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id=?", (job["attempt_id"],)).fetchone()
            self.assertEqual(json.loads(meta)["drive_result"]["state"], "expired")

    def isolate_expired(self, rc, vram=None):
        from tests.test_colab_isolation import IsolationVM
        _, job = self.prepared()
        vm = IsolationVM(self, job, vram)
        self.report(job, stage="running", warm_state="busy", guard_state="active", drive_stage="running")
        CLP.record_attempt_finish(job["attempt_id"], status="failed" if rc else "done", rc=rc, t=self.now)
        self.transaction(lambda conn, g, c: leases._mark_card_resetting_in_tx(conn, c, hid=self.name, now=self.now))
        reset, = self.exchange()
        vm.expire(reset)
        self.now += 1801
        self.receive(vm)
        self.assertEqual(self.saved_card()["state"], "reconcile_hold")
        self.assertFalse(self.exchange())
        self.hb.update(guard_version=1, isolation_protocol=1)
        revoke, = self.exchange()
        self.assertEqual(revoke["drive_stage"], "revoke")
        self.assertNotIn("folder_id", revoke)
        self.assertEqual(revoke["execution_gen"], job["lease_gen"])
        vm.revoke(self, reset, revoke)
        return vm

    def receive(self, vm):
        pl = vm.report()
        return leases._reconcile_pool_lease_sync(self.pid, self.name, pl["instance_id"], dict(pool_lease=pl), self.now)

    def test_local_results_survive_reuse_for_any_exit_code(self):
        for rc in (0, 7):
            if rc:
                self.setup_pool()
            vm = self.isolate_expired(rc)
            with G._drive_lock(vm.root, vm.report()["instance_id"]):
                vm.run_reset()
                self.receive(vm)
                self.assertEqual(self.saved_card()["state"], "reconcile_hold")
                self.assertFalse(vm.dest.exists())
            with patch("shutil.rmtree", side_effect=AssertionError("禁止删除未确认结果")):
                vm.run_reset()
            manifest = json.loads((vm.dest / "manifest.json").read_text())
            self.assertEqual(manifest["rc"], rc)
            self.assertEqual(manifest["execution_gen"] + 1, manifest["reset_gen"])
            self.assertEqual((vm.dest / "work/.logs/job.log").read_text(), "输出")
            self.assertTrue((vm.dest / "ckpt/.sync_token").exists())
            self.assertFalse(vm.source.exists())
            pl = vm.report()
            for k in ("job_id", "isolated_gen", "vm_launch_op_id", "isolation_protocol"):
                bad = dict(pl)
                bad.pop(k)
                leases._reconcile_pool_lease_sync(self.pid, self.name, pl["instance_id"], dict(pool_lease=bad), self.now)
                self.assertEqual(self.saved_card()["state"], "reconcile_hold")
            with patch.object(leases, "finish_cleanup", wraps=leases.finish_cleanup) as finish:
                self.receive(vm)
                self.receive(vm)
                finish.assert_called_once()
            card = self.saved_card()
            self.assertEqual((card["state"], card["result_state"]), ("warm_idle", "isolated"))
            self.assertEqual(self.result_state(pl), "expired")
            self.assertIsNone(guard.release_permit(card, {}, self.now+9000, idle_s=0))
            self.assertIsNone(guard.release_permit(card, {}, self.now, manual=True))
            self.assertFalse(G.claim_release(vm.root, G.identity(pl), now_mono=10000, immediate=True,
                                             inspect=lambda _: ("ended", "confirmed")))
            self.assertFalse(guard.release_permit(dict(card, result_state="confirmed"), {}, self.now+9000, idle_s=0))
            self.hb.update(sample_id="接单", observed_at=self.now)
            AG.provider_record_heartbeat(self.pid, self.hb, provider_id="p1", t=self.now)
            self.assertFalse(guard.accepts_submitter(card, dict(submitted_by="another")))
            self.assertFalse(vm.agent._enqueue_pool_op("pool_lease_start", dict(submitted_by="another"))["ok"])
            self.reserve("clone")
            job, = self.exchange()
            vm.launch(job)
            state = G.read_guard_state(vm.root)
            self.assertEqual(state["rescue_owner"], job["submitted_by"])
            self.assertFalse({"sync_revoked", "isolated_gen", "rescue_started"} & state.keys())
            self.assertNotEqual(vm.agent.ckpt_dir, str(vm.source / "ckpt"))
            self.assertEqual(vm.report()["stage"], "running")
            self.assertEqual((vm.dest / "out/result").read_text(), "唯一结果")

    def test_low_disk_pauses_dispatch_and_recovers(self):
        from labmon.colab_pool import views, schedule
        vm = self.isolate_expired(0)
        vm.run_reset()
        vm.disk.f_bavail = 9
        self.receive(vm)
        card = self.saved_card()
        self.assertEqual((card["state"], card["disk_block"]), ("warm_idle", "low"))
        self.assertFalse(schedule._job_matches_card(dict(submitted_by=self.member.name), card))
        self.assertTrue(guard._vm_stopping(card))
        with DB.colab_read_conn() as conn:
            row, = views._pool_warm_cards_preview(conn, self.pid, dict(warm_cards={self.name: card}), now=self.now)
        self.assertEqual(row["disk_block"], "low")
        self.assertTrue(row["result_retained"])
        self.assertNotIn("rescue_owner", row)
        self.assertFalse(vm.agent._enqueue_pool_op("pool_lease_start", dict(submitted_by=self.member.name))["ok"])
        vm.disk.f_bavail = 10
        self.receive(vm)
        self.assertFalse(self.saved_card()["disk_block"])
        self.assertTrue((vm.dest / "out/result").exists())

    def test_failed_isolation_or_gpu_check_stays_held(self):
        from labmon import labmon_agent
        for error in ("显存残留", "查询失败", "写入失败"):
            if error != "显存残留":
                self.setup_pool()
            vm = self.isolate_expired(7, None if error == "写入失败" else labmon_agent._check_vram_zero)
            if error == "写入失败":
                with patch.object(G, "_sync_dir", side_effect=OSError()):
                    vm.run_reset()
                self.assertTrue((vm.source / "out/result").exists())
            else:
                query = ["", "0, 128"] if error == "显存残留" else OSError()
                with patch("shutil.which", return_value="nvidia-smi"), patch.object(labmon_agent, "_gpu_output", side_effect=query):
                    vm.run_reset()
                self.assertTrue((vm.dest / "out/result").exists())
            self.assertEqual(vm.report()["warm_state"], "reset_blocked")
            self.receive(vm)
            self.assertEqual(self.saved_card()["state"], "reconcile_hold")

    def test_negotiated_isolation_in_host_view(self):
        from labmon import caps, ephemeral
        vm = self.isolate_expired(7)
        vm.run_reset()
        self.receive(vm)
        profile = caps.host_caps(ephemeral._agent_host_cfg(self.rec))
        for i, protocol in enumerate((None, True, 1, 0)):
            self.now += 1
            hb = dict(self.hb, sample_id=str(i), observed_at=self.now, isolation_protocol=protocol)
            AG.provider_record_heartbeat(self.pid, hb, provider_id="p1", t=self.now)
            view = CLP.get_pool_host_view(self.pid, who=self.owner, t=self.now)
            row, = view["warm_cards"]
            self.assertNotIn("rescue_owner", row)
            self.assertTrue(row["result_retained"])
            self.assertIs(row["isolation_ready"], i == 2)
            ok, _ = caps.supports(profile, "colab_result_isolation", runtime=caps.host_runtime(row))
            self.assertEqual(ok, row["isolation_ready"])

    def test_recovery_waits_for_restricted_sync_before_revoking(self):
        job = self.pushing_delivery()
        self.hb.update(guard_version=1, isolation_protocol=1)
        self.assert_delivery_expires(job)
        for phase in ("probe_pending", "probe_verified", "agent_pending"):
            self.transaction(lambda conn, grab, card: card.update(isolation_protocol=1, recovery=dict(phase=phase)))
            self.assertFalse(self.exchange())
            self.assertNotIn("isolation_gen", self.saved_card())

    def test_new_provider_old_vm_cannot_isolate(self):
        job = self.pushing_delivery()
        self.hb.update(guard_version=1, isolation_protocol=1)
        self.assert_delivery_expires(job)
        self.assertFalse(self.exchange())
        self.assertNotIn("isolation_gen", self.saved_card())

    def test_expiry_preserves_compute_and_upstream_reason(self):
        for i, (idle, rc, prior) in enumerate(((86400, 0, "resetting"), (3600, 7, "resetting"),
                                               (3600, 0, "draining_release"), (86400, 7, "reconcile_hold"))):
            with self.subTest(idle=idle, rc=rc, prior=prior):
                if i:
                    self.setup_pool()
                _, job = self.prepared()
                self.report(job, warm_state="busy", stage="running", guard_state="active", drive_stage="running")
                status = "failed" if rc else "done"
                aid = job["attempt_id"]
                CLP.record_attempt_finish(aid, status=status, rc=rc, t=self.now)

                def inspect(conn, grab, card):
                    if card["state"] == "busy":
                        leases._mark_card_resetting_in_tx(conn, card, hid=self.name, now=self.now)
                    card.update(state=prior, compute_state="ended", result_state="failed", guard_reason="missing_target")
                    if prior == "reconcile_hold":
                        card["hold_from"] = "reset_timeout"
                    if prior != "resetting":
                        guard.enter_result_rescue(card, now=self.now, reason="missing_target")
                    for dt in (90, 1799, 1800, 1861):
                        sessions._inspect_orphaned_and_idle_cards_in_tx(
                            conn, self.pid, self.owner.name, idle, grab, self.now+dt, events=[])
                        self.assertFalse(any(c["op"] == "stop" for c in grab["pending_outbox"]))
                        if dt >= 1800:
                            self.assertEqual((card["state"], card["hold_from"]), ("reconcile_hold", "result_unconfirmed"))
                            self.assertEqual(card["drive_stage"], "expired")
                            self.assertEqual(card["guard_reason"], "missing_target")
                    row = conn.execute("SELECT status,rc,meta_json FROM colab_attempts WHERE attempt_id=?", (aid,)).fetchone()
                    self.assertEqual(tuple(row[:2]), (status, rc))
                    result = json.loads(row[2])["drive_result"]
                    self.assertEqual((result["state"], result["error_code"]), ("expired", "missing_target"))
                self.transaction(inspect)

    def test_expired_report_holds_before_retry_and_keeps_specific_reason(self):
        _, job = self.prepared()
        self.report(job, warm_state="busy", stage="running", guard_state="active")
        self.transaction(lambda conn, grab, card: leases._mark_card_resetting_in_tx(conn, card, hid=self.name, now=self.now))
        job["lease_gen"] += 1
        self.report(job, stage="exited", guard_state="rescuing", result_state="failed",
                    guard_reason="drive_auth_expired", rescue_hard_rem_s=60)
        self.now += 60
        for stage in ("expired", "rescuing"):
            self.report(job, warm_state="reset_blocked", stage="sync_failed", guard_state="rescuing",
                        result_state="failed", drive_stage=stage, guard_reason="result_unconfirmed", rescue_hard_rem_s=0)
            card = self.saved_card()
            self.assertEqual((card["state"], card["drive_stage"]), ("reconcile_hold", "expired"))
            self.assertEqual(card["guard_reason"], "drive_auth_expired")
            self.assertFalse(self.exchange())
        self.assertEqual(self.result_state(job), "expired")

    def test_expired_cleanup_requires_provider_proof_and_current_guard_confirmation(self):
        for verified in (False, True):
            with self.subTest(verified=verified):
                if verified:
                    self.setup_pool()
                _, job = self.prepared()
                self.report(job, warm_state="busy", stage="running", guard_state="active")
                budgets._claim_budget_stop(dict(job, host_id=self.name, max_cu=1, est_cu=1), self.now)
                reset, = self.exchange()
                if verified:
                    receipt = dict(reset, state="verified", folder_id="result", generation="g", final_gen="f")
                    accepted, = self.exchange(receipt)
                    self.assertEqual(accepted["verified"], DS.delivery_proof("result", "g", "f"))
                self.assert_delivery_expires(reset)
                self.now += 1801
                clean = dict(warm_state="warm_idle", stage="cleaned", drive_stage="confirmed", result_state="confirmed")
                if not verified:
                    out = self.report(reset, **clean, drive_verified="untrusted")
                    self.assertTrue(out["sync_failed_held"])
                    card = self.saved_card()
                    self.assertEqual((card["state"], card["drive_stage"]), ("reconcile_hold", "expired"))
                    self.assertNotIn("drive_verified", card)
                    self.assertEqual(self.result_state(reset), "expired")
                    self.assertEqual(guard.result_release_decision(dict(card, result_state="confirmed"), now=self.now), "hold")
                    continue
                self.assertTrue(self.report(job, **clean)["ignored_identity_mismatch"])
                self.assertTrue(self.report(reset, **dict(clean, result_state="pending"))["sync_failed_held"])
                self.report(reset, stage="exited", warm_state="resetting", result_state="confirmed")
                self.assertEqual(self.saved_card()["state"], "reconcile_hold")
                out = self.report(reset, warm_state="warm_idle", stage="cleaned", drive_stage="expired")
                self.assertFalse(out.get("sync_failed_held"))
                self.assertEqual(self.saved_card()["state"], "warm_idle")
                self.assertEqual(self.result_state(reset), "confirmed")

    def test_reset_delivery_deadline(self):
        for action in ("budget", "remove"):
            with self.subTest(action=action):
                if action == "remove":
                    self.setup_pool()
                res, job = self.prepared()
                if action == "budget":
                    self.report(job, warm_state="busy", stage="running", guard_state="active", drive_stage="running")
                    budgets._claim_budget_stop(dict(job, host_id=self.name, max_cu=1, est_cu=1), self.now)
                else:
                    ack = leases._dispatch_reserved_pool_lease_start(self.pid, res, self.now,
                        dispatch_fn=lambda *_: dict(ok=True, data=dict(stage="accepted")))
                    self.assertTrue(ack["ok"])
                    with patch("labmon.ephemeral.request_stop_for_attempt"):
                        CLP.remove_member(self.pid, self.member.name, who=self.owner, t=self.now)
                card = self.saved_card()
                self.assertEqual(card["state"], "resetting")
                self.assert_delivery_expires(job)
                del card["delivery_until"]
                for state in ("resetting", "draining_release"):
                    self.assertTrue(guard.delivery_expired(dict(card, state=state), now=self.now+1800))

    def test_busy_delivery_deadline(self):
        for reason in ("down", "401", "want_stop"):
            with self.subTest(reason=reason):
                if reason != "down":
                    self.setup_pool()
                _, job = self.prepared()
                self.report(job, warm_state="busy", stage="running", guard_state="active", drive_stage="running")
                self.now += model.GRAB_LAUNCH_GRACE_S + 1
                rec = dict(instance_id=job["instance_id"], state=reason, want_stop=reason == "want_stop")
                with patch.object(sessions, "load_json", return_value=rec), patch.object(
                        AG, "token_info", return_value=None if reason == "401" else {}):
                    self.assertTrue(self.inspect_cards(self.now))
                    self.assertEqual(self.saved_card()["state"], "reconcile_hold")
                    self.assertNotIn("delivery_until", self.saved_card())
                    self.assertNotIn("stop_op_id", self.saved_card())

    def test_stop_before_start(self):
        self.reserve()
        job, = self.exchange()
        result = CLP.queue_kill(self.member, self.proj, self.pid, "train", t=self.now,
                                dispatch_fn=lambda *a: self.fail("不能重置上一单"))
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["status"], "killed")
        self.assert_cancelled(job)

    def beat(self, seq, receipts, *, wakeup=None, names=None):
        names = names or [self.name]
        live = [dict(name=n, endpoint="test" if n == self.name else "other", instance_id=f"inst-{i}",
                     accel="A100", high_mem=True) for i, n in enumerate(names, 1)]
        body = dict(self.hb, sessions=live, sample_id=str(seq), observed_at=self.now+seq, sync_receipts=receipts)
        return CLP.handle_provider_heartbeat(self.pid, body, provider_id="p1", t=self.now+seq, wakeup=wakeup)

    def scheduler(self):
        return serve._GrabScheduler(Event(), now_fn=lambda: self.now+3, scm_due_fn=lambda now: None)

    def test_commit_then_restart_drains_exact_start_once(self):
        self.reserve()
        job, = self.exchange()
        ready = dict(job, state="ready", cwd_rel="src")
        wrong = dict(ready, binding_generation=job["binding_generation"]+1)
        old = self.scheduler()
        with patch("labmon.link.link_for") as link:
            first = self.beat(1, [wrong], wakeup=old.wake_pool)
            self.assertEqual(first["sync_assignments"][0]["drive_stage"], "preparing")
            reply = self.beat(2, [ready, ready], wakeup=old.wake_pool)
            self.assertEqual(reply["sync_ack_indices"], [0])
            self.assertTrue(old.wake.is_set())
            self.assertIsNone(reply["tick"])
            link.assert_not_called()
            self.assertEqual(self.saved_card()["drive_stage"], "ready")
            restarted = self.scheduler()
            send = link.return_value.op
            send.return_value = dict(ok=True, data=dict(stage="accepted"))
            restarted.step()
            old.step()
            CLP.colab_grab_tick(self.pid, t=self.now+4)
            send.assert_called_once()
            op, payload = send.call_args.args
            self.assertEqual((op, payload["instance_id"], payload["attempt_id"], payload["gen"]),
                             ("pool_lease_start", job["instance_id"], job["attempt_id"], job["lease_gen"]))
            self.assertEqual(list(self.saved_card()["start_requests"].values()), ["accepted"])

    def test_restart_and_slow_reset_leave_heartbeat_available(self):
        _, job = self.prepared()
        self.report(job, warm_state="busy", stage="running", guard_state="active", drive_stage="running")
        self.transaction(lambda db, g, c: leases._mark_card_resetting_in_tx(db, c, hid=self.name, now=self.now))
        entered, finish = Event(), Event()
        def slow(op, payload, **kwargs):
            entered.set()
            finish.wait(5)
            raise TimeoutError()
        sched = self.scheduler()
        with patch("labmon.link.link_for") as link, ThreadPoolExecutor(max_workers=1) as worker:
            send = link.return_value.op
            send.side_effect = slow
            future = worker.submit(sched.step)
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(sched._lock.locked())
                before = time.monotonic()
                reply = self.beat(4, [], wakeup=sched.wake_pool)
                self.assertLess(time.monotonic() - before, 1)
                self.assertTrue(reply["sync_exchange_ok"])
                self.assertFalse(future.done())
                send.assert_called_once()
            finally:
                finish.set()
            future.result(timeout=2)
            send.side_effect = None
            send.return_value = dict(ok=True)
            CLP.colab_grab_tick(self.pid, t=self.now+5)
            CLP.colab_grab_tick(self.pid, t=self.now+6)
            self.assertEqual(send.call_count, 2)
            first, second = send.call_args_list
            self.assertEqual(first.args[0], "pool_lease_reset")
            self.assertEqual(first.args, second.args)
            self.assertEqual(self.saved_card()["reset_accepted_gen"], first.args[1]["gen"])

    def reserve_pair(self):
        CLP.update_pool_config(self.pid, {"max_concurrent": 2}, who=self.owner, t=self.now)
        CLP.queue_par(self.member, self.proj, self.pid, "jobs.txt", 2, t=self.now)
        self.reserve()
        first, = self.exchange()
        _register_online_pool_card("card-2", "inst-2", now=self.now)
        with patch.object(self, "name", "card-2"):
            self.reserve("clone")
            self.transaction(lambda conn, g, c: c.update(endpoint="other"))
        return first

    def test_deferred_receipt_cannot_hide_another_ready_attempt(self):
        first = self.reserve_pair()
        second, = [j for j in self.exchange() if j["attempt_id"] != first["attempt_id"]]
        def deliver(db, grab, card):
            card["missing_count"] = 1
            batch = [dict(j, state="ready", cwd_rel="src") for j in (first, second, second)]
            deferred, acknowledged = set(), []
            sync.exchange(db, self.pid, grab, self.hb, dict(sync_receipts=batch), self.now, [],
                          deferred=deferred, acknowledged=acknowledged)
            self.assertEqual(deferred, {first["attempt_id"]})
            self.assertEqual(acknowledged, [1])
            self.assertEqual(card["drive_stage"], "preparing")
            self.assertEqual(grab["warm_cards"]["card-2"]["drive_stage"], "ready")
        self.transaction(deliver)

    def test_slow_start_does_not_block_another_assignment(self):
        first = self.reserve_pair()
        names = [self.name, "card-2"]
        sched = self.scheduler()
        entered, finish = Event(), Event()
        def slow(op, payload):
            entered.set()
            finish.wait(5)
            raise TimeoutError()
        with patch("labmon.link.link_for") as link, ThreadPoolExecutor(max_workers=1) as worker:
            link.return_value.op.side_effect = slow
            self.beat(1, [dict(first, state="ready", cwd_rel="src")], names=names, wakeup=sched.wake_pool)
            link.assert_not_called()
            future = worker.submit(sched.step)
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(sched._lock.locked())
                start = time.monotonic()
                reply = self.beat(4, [], names=names, wakeup=sched.wake_pool)
                self.assertLess(time.monotonic()-start, 1)
                self.assertTrue(reply["sync_exchange_ok"])
                self.assertEqual([j["job_name"] for j in reply["sync_assignments"]], ["clone"])
                self.assertFalse(future.done())
                CLP.colab_grab_tick(self.pid, t=self.now+4)
                link.return_value.op.assert_called_once()
            finally:
                finish.set()
            future.result(timeout=2)
        self.assertEqual(self.saved_card()["state"], "start_pending")

    def test_exchange_confirms_ready_only_after_commit(self):
        self.reserve()
        live = [dict(name=self.name, endpoint="test", instance_id="inst-1", accel="A100", high_mem=True)]
        def beat(n, **fields):
            body = dict(self.hb, sessions=live, sample_id=str(n), observed_at=self.now+n, **fields)
            return CLP.handle_provider_heartbeat(self.pid, body, provider_id="p1", t=self.now+n)
        self.assertFalse(beat(1, sync_protocol=0).get("sync_exchange_ok"))
        offer = beat(2)
        self.assertIs(offer["sync_exchange_ok"], True)
        job, = offer["sync_assignments"]
        receipt = dict(job, state="ready", cwd_rel="src")
        paused = beat(3, drive_sync_ready=False, sync_receipts=[receipt])
        self.assertEqual(paused["sync_deferred"], [job["attempt_id"]])
        self.assertEqual(self.transaction(lambda conn, grab, card: card["drive_stage"]), "preparing")
        reply = beat(4, sync_receipts=[receipt])
        self.assertIs(reply["sync_exchange_ok"], True)
        self.assertEqual(reply["sync_assignments"], [])
        self.assertEqual(reply["sync_deferred"], [])
        self.assertEqual(self.transaction(lambda conn, grab, card: card["drive_stage"]), "ready")

    def test_delayed_transaction_cannot_consume_ready_from_superseded_sample(self):
        self.reserve()
        job, = self.exchange()
        live = [dict(name=self.name, endpoint="test", instance_id="inst-1", accel="A100", high_mem=True)]
        paused, resume = Event(), Event()
        from labmon.colab_pool import grab as grab_module
        save = grab_module._save_heartbeat_metrics

        def delay(pid, owner, now, body):
            if body["sample_seq"] == 2:
                paused.set()
                self.assertTrue(resume.wait(5))
            return save(pid, owner, now, body)

        def beat(seq, receipts):
            body = dict(self.hb, sessions=live, sample_id=str(seq), observed_at=self.now+seq,
                        sample_seq=seq, boot_id="a", sync_receipts=receipts)
            return CLP.handle_provider_heartbeat(self.pid, body, provider_id="p1", t=self.now+seq)

        with patch.object(grab_module, "_save_heartbeat_metrics", delay), ThreadPoolExecutor(max_workers=1) as pool:
            old = pool.submit(beat, 2, [dict(job, state="ready", cwd_rel="src")])
            try:
                self.assertTrue(paused.wait(3))
                self.assertTrue(beat(3, [])["sync_exchange_ok"])
            finally:
                resume.set()
            late = old.result()
        self.assertTrue(late["stale_sample"])
        self.assertFalse(late["sync_exchange_ok"])
        self.assertEqual(self.transaction(lambda conn, grab, card: card["drive_stage"]), "preparing")

    def test_heartbeat(self):
        self.reserve(hot=False)
        body = dict(self.hb, observed_at=self.now+1, sample_id="新样本", reconciled=True, sessions_complete=True,
                    sessions=[dict(name=self.name, endpoint="test", accel="A100")], owner_folder_id="owner-home")
        reply = CLP.handle_provider_heartbeat(self.pid, body, provider_id="p1", t=self.now+1)
        job, = reply["sync_assignments"]
        self.assertEqual(job["folder_id"], "home")
        self.assertTrue(self.transaction(lambda conn, g, c: model._pool_requires_drive_sync_in_conn(conn, self.pid)))
        handler = SimpleNamespace(_json=lambda code, value, **kw: value)
        for viewer, expected in ((self.owner, "owner-home"), (self.member, "home")):
            pools = serve.Handler._get_colab_pools(handler, viewer, "")["pools"]
            row = next(p for p in pools if p["pool_id"] == self.pid)
            self.assertTrue(row["drive_sync_ready"])
            self.assertEqual(row["my_drive"]["folder_id"], expected)

    def test_cancel_prepare(self):
        for hot, task in ((True, "train"), (False, "clone")):
            self.reserve(task, hot)
            job, = self.exchange()
            self.now += 301
            def invalidate(conn, grab, card):
                self.assertTrue(sync.inspect_delivery(conn, self.pid, card, self.now))
                self.assertEqual(card["state"], "reconcile_hold" if hot else "warm_idle")
                self.assertFalse(grab["pending_outbox"])
                row = conn.execute("SELECT status FROM colab_jobs WHERE job_id=?", (job["job_id"],)).fetchone()
                self.assertEqual(row[0], "failed")
            self.transaction(invalidate)
            if hot:
                self.assert_cancelled(job)
                self.assertTrue(self.saved_card()["warm_agent_ready"])
                self.now += AG.AGENT_STALE_S + 1
                self.hb["sessions"] = [dict(name=self.name, endpoint="test", local_busy=False)]
            AG.provider_record_heartbeat(self.pid, dict(self.hb, sample_id="恢复", observed_at=self.now), provider_id="p1", t=self.now)

    def test_timeout_rescue(self):
        self.reserve()
        job, = self.exchange()
        self.exchange(dict(job, state="ready", cwd_rel="."))
        self.report(job, warm_state="busy", stage="running", guard_state="active")
        job["lease_gen"] += 1
        info = self.report(job, warm_state="resetting", stage="exited", guard_state="active",
                           drive_stage="pushing_out", autonomous_timeout=True, result_state="pending")
        self.assertTrue(info["autonomous_timeout_reconciled"])
        self.assertFalse(DP.delivery_alerts(self.proj, self.member.name))
        self.report(job, warm_state="resetting", stage="exited", guard_state="rescuing",
                    drive_stage="rescuing", rescue_hard_rem_s=100, result_state="failed")
        self.assertTrue(DP.delivery_alerts(self.proj, self.member.name))
        self.assertFalse(DP.delivery_alerts(self.proj, self.owner.name))
        self.now += 101
        self.transaction(lambda conn, g, c: sync.inspect_delivery(conn, self.pid, c, self.now))
        res = DP.results(self.proj, self.member, pool=self.pid, job_id=job["job_id"])
        self.assertEqual(res[job["attempt_id"]]["drive_result"]["state"], "expired")

    def test_verified_delivery_dispatches_accept_without_drive_sync_ready(self):
        _, job = self.prepared()
        self.report(job, warm_state="busy", stage="running", guard_state="active", drive_stage="running")
        proof = dict(job, state="verified", folder_id="private-folder", generation="gen1", final_gen="g1")
        verified, = self.exchange(proof)
        self.assertTrue(verified["verified"])
        self.hb["drive_sync_ready"] = False
        try:
            # 已 drive_verified 的收尾任务即使 drive_sync_ready=False 也继续下发 accept
            again, = self.exchange()
            self.assertEqual(again["verified"], verified["verified"])
            self.assertEqual(again["attempt_id"], job["attempt_id"])
            # 不可借 drive_sync_ready=False 期间的 sync_receipts 篡改 drive_verified
            alt = dict(proof, generation="gen2", final_gen="g2")
            still, = self.exchange(alt)
            self.assertEqual(still["verified"], verified["verified"])
            # 尚未 drive_verified 的任务仍受 drive_sync_ready 门禁阻断
            self.transaction(lambda conn, g, c: c.pop("drive_verified", None))
            self.assertFalse(self.exchange())
        finally:
            self.hb["drive_sync_ready"] = True

    def test_auto_sync_cleanup_race_warm_idle_and_reuse_second_job(self):
        from labmon import labmon_agent
        _, job = self.prepared()
        aid, iid, lid = job["attempt_id"], job["instance_id"], job["lease_id"]
        self.report(job, warm_state="busy", stage="running", guard_state="active", drive_stage="running")
        self.now += 3
        CLP.record_attempt_finish(aid, status="done", rc=0, t=self.now)
        self.transaction(lambda conn, g, c: leases._mark_card_resetting_in_tx(conn, c, hid=self.name, now=self.now))
        rjob, = self.exchange()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        gdir, ldir = root / "guard" / iid, root / "leases" / aid
        ckpt, work = ldir / "ckpt", ldir / "work"
        for d in (gdir, ckpt, work, root / "agent/labmon"):
            d.mkdir(parents=True, exist_ok=True)
        (ckpt / ".sync_token").write_text("tok1", encoding="utf-8")
        (ckpt / ".sync_state.json").write_text(json.dumps(dict(
            stage="ok", run_id=iid, attempt_id=aid, final_ok=True, committed_token="tok1", final_token="tok1",
            last_gen="g1", final_gen="g1", receipt=dict(generation="gen1", folder_id="private-folder", job_id=rjob["job_id"]),
        )), encoding="utf-8")
        G.publish_guard_state(gdir, dict(
            instance_id=iid, attempt_id=aid, lease_id=lid, lease_gen=rjob["lease_gen"], vm_launch_op_id=rjob["vm_launch_op_id"],
            host_id=self.name, worker_home=str(root / "agent/labmon"), ckpt_dir=str(ckpt), idle_release_s=120,
            sync_mode="auto", require_drive_sync=True, guard_version=1, guard_state="active", compute_state="ended", result_state="pending",
        ))
        verified, = self.exchange(dict(rjob, state="verified", folder_id="private-folder", generation="gen1", final_gen="g1"))
        self.assertTrue(verified["verified"])
        self.assertTrue(G.update_control(gdir, dict(G.read_guard_state(gdir), drive_action="accept",
                        final_gen="g1", generation="gen1", folder_id="private-folder"), 50.0))
        ag = G.guarded_class(labmon_agent.EphemeralAgent, gdir)(
            urls=["https://board.invalid"], project=self.proj, host_id=self.name, token="", agent_token="合成",
            instance_id=iid, colab_pool=self.pid, lease_id=lid, attempt_id=aid, lease_gen=rjob["lease_gen"],
            worker_dir=str(root / "agent"), worker_home=str(root / "agent/labmon"), leases_root=str(root / "leases"),
            ckpt_dir=str(ckpt), work_dir=str(work), lease_dir=str(ldir), require_drive_sync=True,
            is_cpu_only=True, mono_clock=lambda: 60.0, started_at=1.0,
        )
        ag._worker_running = lambda: False  # type: ignore[method-assign]
        ag._op_override = lambda _p: {"ok": True}  # type: ignore[method-assign]
        ag._active_lease = dict(lease_id=lid, attempt_id=aid, lease_gen=rjob["lease_gen"], project=self.proj,
                                work_dir=str(work), ckpt_dir=str(ckpt), lease_dir=str(ldir), is_cpu_only=True, require_drive_sync=True)
        orig_clean = ag._cleanup_lease_dir
        def _clean_with_watchdog_race(ld, work_dir=None, *, expected):
            res = orig_clean(ld, work_dir=work_dir, expected=expected)
            G.claim_release(gdir, G.identity(G.read_guard_state(gdir)), now_mono=65.0)
            return res
        ag._cleanup_lease_dir = _clean_with_watchdog_race  # type: ignore[method-assign]
        with patch.dict(sys.modules, labmon_agent=labmon_agent):
            ag._run_pool_lease_reset(dict(lease_id=lid, attempt_id=aid, gen=rjob["lease_gen"], release=False))
            G.claim_release(gdir, G.identity(G.read_guard_state(gdir)), now_mono=70.0)
            pl = ag._build_ephemeral_meta()["pool_lease"]
        self.assertEqual((pl["warm_state"], pl["stage"], pl["result_state"], pl["drive_stage"]),
                         ("warm_idle", "cleaned", "confirmed", "confirmed"))
        leases._reconcile_pool_lease_sync(self.pid, self.name, iid, {"pool_lease": pl}, self.now + 5)
        self.assertEqual(self.result_state(rjob), "confirmed")
        self.assertEqual(self.saved_card()["state"], "warm_idle")
        # 立即承接第 2 条热复用任务
        res2 = self.reserve("clone")
        self.assertTrue(res2["bound"])
        self.assertEqual(self.exchange()[0]["previous_gen"], rjob["lease_gen"])

    def test_board_confirmed_monotonic_and_unconfirmed_release_hold(self):
        _, job = self.prepared()
        self.report(job, warm_state="busy", stage="running", guard_state="active", drive_stage="running")
        self.now += 3
        CLP.record_attempt_finish(job["attempt_id"], status="done", rc=0, t=self.now)
        self.transaction(lambda conn, g, c: leases._mark_card_resetting_in_tx(conn, c, hid=self.name, now=self.now))
        rjob, = self.exchange()
        # 1) 未确认交付时即使 Agent 上报 ws="releasing", drained=True 也禁止提前转 releasing 或误写 agent_drained
        out_rel = self.report(rjob, warm_state="releasing", stage="cleaned", drained=True, result_state="pending", drive_stage="finalizing")
        self.assertFalse(out_rel.get("drained_releasing"))
        self.assertEqual(self.saved_card()["state"], "resetting")
        self.assertFalse(self.saved_card().get("agent_drained"))
        # 2) 看板侧对已 confirmed 的热卡收到迟到 pending/rescuing 心跳绝不倒退或重入抢救，且清理残留 RESCUE_KEYS 并恢复 warm_idle
        card = dict(sync_mode="auto", state="resetting", result_state="confirmed", drive_stage="confirmed",
                    guard_state="idle", guard_version=1, drive_verified="proof")
        guard.reconcile_guard_report_in_tx(
            card, dict(stage="exited", result_state="pending", drive_stage="rescuing",
                       guard_state="rescuing", guard_reason="result_unconfirmed", rescue_hard_rem_s=1200),
            now=self.now,
        )
        self.assertEqual((card["result_state"], card["drive_stage"], card["guard_state"]), ("confirmed", "confirmed", "idle"))
        self.assertFalse(any(k in card for k in guard.RESCUE_KEYS))
        self.assertEqual(guard.result_release_decision(card, now=self.now), "allow")
        self.assertFalse(guard.enter_result_rescue(card, now=self.now, reason="result_unconfirmed"))
        # 即使已有残留 RESCUE_KEYS，再收同代 cleaned+confirmed 也能清净并经 _reconcile_pool_lease_sync 转回 warm_idle
        self.transaction(lambda conn, g, c: c.update(
            result_state="confirmed", drive_stage="confirmed", drive_verified="proof", guard_state="idle",
            sync_failed=True, rescue_started_at=self.now - 10, rescue_hard_until=self.now + 1790,
        ))
        out_clean = self.report(rjob, warm_state="warm_idle", stage="cleaned", guard_state="idle",
                                result_state="confirmed", drive_stage="confirmed")
        self.assertFalse(out_clean.get("sync_failed_held"))
        self.assertEqual(self.saved_card()["state"], "warm_idle")
        self.assertFalse(any(k in self.saved_card() for k in guard.RESCUE_KEYS))


class ManagedSession(MediumTest):
    """只替换 VM 执行边界与网络，走真实原生授权、供给端重启、独立脚本和 guard 控制。"""

    def setUp(self):
        from tests.test_colab_drive_setup import MemoryDrive
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.guard = self.root / "guard/vm"
        self.guard.mkdir(parents=True)
        self.enterContext(patch.object(DS, "VM_ROOT", self.root))
        self.enterContext(patch.object(CD, "run_remote_drive_action", self.remote))
        self.drive = MemoryDrive()
        self.provider = CD.DriveAuthProvider(credential_source=lambda: dict(
            access_token="tok-valid-1", expires_at=3200, granted_scopes=["https://www.googleapis.com/auth/drive"]),
            opener=_make_drive_opener(self.drive), clock=lambda: 1)
        self.actions = []
        self.name = "card-1"
        self.job = dict(instance_id="vm", attempt_id="att-1", lease_id="lease", lease_gen=1, session_name=self.name,
                        pool_id="colab:alpha", mode="auto", adopted=True, endpoint="ep-demo", vm_launch_op_id="launch",
                        job_name="train", jobs_name="jobs.txt", job_id=17, assigned_at=1, submitted_by="member",
                        project="proj", relative_dir="projects/proj", drive_stage="preparing", pull=True)
        self.restart()
        self.home = self.drive.add_folder(self.host.sharing.users_id, "member")
        self.job["folder_id"] = self.home
        self.folder = self.drive.add_folder(self.drive.add_folder(self.home, "projects"), "proj")
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("src/start.py", "print(1)")
        self.drive.add_file(self.folder, "src.zip", data.getvalue())
        self.host.state.note_managed_session(self.name, dict(adopted=True, endpoint="ep-demo"))

    def restart(self):
        from labmon.colab_host import ColabHostDaemon
        self.host = ColabHostDaemon(pool_id=self.job["pool_id"], urls=["https://board.invalid"], token="合成",
                                    drive_auth=self.provider, state_path=self.root / "provider.json")
        self.host.sharing.path = self.root / "config.json"
        self.assertTrue(self.host.sharing.probe()["drive_sync_ready"])
        self.engine = self.host.auto_sync
        self.addCleanup(self.engine.pool.shutdown)
        self.host._vm_status = self.status

    def remote(self, action, cfg, *, auth_provider, managed_check, **kwargs):
        CD._check_payload_fence(action, cfg)
        if action != "prepare":
            self.assertFalse({"public", "public_binding", "public_key"} & cfg.keys())
        self.actions.append(action)
        def run(auth):
            payload = json.loads(json.dumps(cfg).replace("/tmp/labmon", str(self.root)))
            payload.update(action=action, access_token=auth["access_token"])
            return DS.run_action(payload, opener=self.provider._opener)
        return auth_provider.run_with_auth(run, managed_check=managed_check)

    def status(self, name, local, *, inspect_drive=False, deadline=None, **control):
        ok = bool(control.get("drive_action") or control.get("prepare")) and G.update_control(self.guard, dict(local, vm_launch_op_id="launch", **control), time.monotonic())
        state = G.read_guard_state(self.guard)
        if inspect_drive:
            state.update(G.drive_status(state))
        return dict(state, accepted=ok, drive_public_protocol=1, prepare_cancel_capability="native", **G.prepare_summary(state))

    def step(self):
        self.host.reconciled = True
        # 本线程执行该槽，不向线程池重复派发。
        self.engine.active.add(self.name)
        try:
            self.engine.reconcile([self.job], [dict(name=self.name, endpoint="ep-demo")])
            self.engine.step(self.engine.current[self.name])
        finally:
            self.engine.active.discard(self.name)

    def launch(self):
        self.step()
        receipt, = self.engine.receipts()
        self.assertEqual(receipt["cwd_rel"], "src" if self.job["pull"] else ".")
        self.lease = self.root / "leases" / self.job["attempt_id"]
        self.ckpt = self.lease / "ckpt"
        self.assertEqual((self.lease / "work/src/start.py").exists(), self.job["pull"])
        self.job["drive_stage"] = "running"
        state = dict(self.job, sync_mode="auto", compute_state="running", ckpt_dir=str(self.ckpt),
                     require_drive_sync=True, idle_release_s=120)
        G.publish_guard_state(self.guard, state)
        self.host.state.note_managed_session(self.name, dict(launch_op_id="launch", instance_id="vm"))

    def public_input(self):
        binding = self.host.sharing.public
        self.job.update(public_binding=binding, public=["weights/orbit-v2"], pull=False)
        self.drive.add_file(binding["shared_category_ids"]["weights"], "orbit-v2", b"demo")
        self.key = DS.public_key(self.job["pool_id"], binding)
        return self.root / "public" / self.key

    def test_public_cold_environment_and_delivery(self):
        import os
        from labmon import labmon_agent
        from labmon.worker import queue as worker_queue
        root = self.public_input()
        dataset = self.drive.add_folder(self.job["public_binding"]["shared_category_ids"]["datasets"], "flowers-v1")
        self.drive.add_file(dataset, "raw.tar.gz", b"demo")
        self.job["public"].append("datasets/flowers-v1")
        self.launch()
        receipt, = self.engine.receipts()
        self.assertEqual(receipt["public_key"], self.key)
        work = str(self.lease / "work")
        with patch.dict(os.environ, LABMON_WORKSPACE_OWNER="maple", LABMON_PREPARED_PUBLIC=self.key):
            ag = labmon_agent.EphemeralAgent(
                urls=["https://board.invalid"], project="demo", host_id="demo", instance_id="vm",
                token="", agent_token="demo", worker_dir=str(self.root/"worker"), worker_home=str(self.root/"home"),
                leases_root=str(self.root/"leases"), colab_pool=self.job["pool_id"], jobs_file="jobs.txt", lease_id="lease",
                attempt_id="att-1", lease_gen=1, work_dir=work, root_dir=work, lease_dir=str(self.lease))
        self.addCleanup(ag.stop)
        env_file = self.lease/"work/jobs.env"
        env_file.write_text("LABMON_PUBLIC=/wrong\nLABMON_PUBLIC_ROOT=/wrong\n", encoding="utf-8")
        slot = worker_queue.task_lease(ag._build_worker_env())
        q = dict(root=work, lease=slot, env=str(env_file), project="demo")
        self.enterContext(patch.object(worker_queue.shutil, "which", return_value=None))
        env = worker_queue.env_of(q, public_root="/wrong")
        self.assertEqual(env["LABMON_PUBLIC_ROOT"], str(root.resolve()))
        self.assertEqual((Path(env["LABMON_PUBLIC"])/"datasets/flowers-v1/raw.tar.gz").read_bytes(), b"demo")
        for path in (root, root/"weights", root/"weights/orbit-v2"):
            self.assertFalse(path.stat().st_mode & 0o222)
        self.assertFalse((root/"datasets/flowers-v1").stat().st_mode & 0o222)
        q["lease"] = dict(slot, LABMON_PUBLIC_ROOT="")
        self.assertEqual(worker_queue.env_of(q, public_root=str(root))["LABMON_PUBLIC"], "")
        self.job.pop("public")
        self.job.pop("public_binding")
        (self.ckpt / ".sync_token").write_bytes(b"one")
        (self.ckpt / "data").write_bytes(b"123")
        self.step()
        self.end(0)
        self.assertEqual(self.actions, ["prepare", "push_ckpt", "push_out"])
        self.assertEqual(len(self.drive.live_files_named("raw.tar.gz")), 1)

    def test_public_hot_registration_and_append(self):
        from tests.test_colab_warm_reuse import TestEphemeralAgentWarmReuse
        root = self.public_input()
        self.launch()
        ag, _ = TestEphemeralAgentWarmReuse._mk_agent(self, str(self.root), colab_pool=self.job["pool_id"], settle=False)
        self.addCleanup(ag.stop)
        args = dict(lease_id="lease", attempt_id="att-1", gen=1, instance_id=ag.instance_id,
                    submitted_by="maple", project="demo", job_name="demo", line="demo|echo ok", sync_wait=True)
        with patch.object(ag, "_register_lease_queue", return_value=SimpleNamespace(returncode=0)) as register:
            first = ag.execute_op("pool_lease_start", dict(args, public_key=self.key))
            self.assertTrue(first["ok"], first)
            self.assertEqual(register.call_args.args[-1]["LABMON_PUBLIC_ROOT"], str(root.resolve()))
            second = ag.execute_op("pool_lease_start", dict(args, attempt_id="att-2", gen=2, append_slot=True))
            self.assertTrue(second["ok"], second)
            self.assertEqual(register.call_count, 2)
            self.assertEqual(register.call_args.args[-1]["LABMON_PUBLIC_ROOT"], "")

    def test_public_append_cancel_releases_only_this_generation(self):
        self.public_input()
        self.launch()
        first = G.read_guard_state(self.guard)
        first.update(workspace_protocol=1, guard_state="active", board_seen=1, guard_version=1,
                     host_id="demo", worker_home="worker")
        G.publish_guard_state(self.guard, first)
        self.job.update(previous_gen=1, attempt_id="att-2", append_slot=True, lease_gen=2, drive_stage="preparing")
        self.step()
        ref = self.root / "leases/att-2/public.json"
        self.assertEqual(ref.stat().st_nlink, 2)
        state = G.read_guard_state(self.guard)
        self.assertFalse(G._cancel_prepare(self.guard, state, "att-2", 1))
        self.assertTrue(ref.exists())
        self.assertTrue(G._cancel_prepare(self.guard, state, "att-2", 2))
        self.assertFalse(ref.exists())
        self.assertEqual((self.lease / "public.json").stat().st_nlink, 2)

    def test_public_parallel_cache_and_eviction(self):
        import concurrent.futures
        import shutil
        root = self.public_input()
        cfg = dict(self.job, run_id="vm", pool_folder_id=self.host.sharing.folder_id)
        def prepare(i, **changes):
            args = dict(cfg, attempt_id="demo-"+str(i), lease_id="lease-"+str(i), run_id="vm-"+str(i))
            args.update(changes)
            client = DS.DriveV3Client("tok-valid-1", opener=self.provider._opener, strict_paths=True)
            return DS._prepare(client, args)["public_key"]
        original = DS.DriveV3Client.download_file
        def fetch(client, item, path):
            if item["name"] == "orbit-v2" and path.is_relative_to(self.root/"public-state"/self.key):
                self.assertFalse((root/"weights/orbit-v2").exists())
            original(client, item, path)
        with patch.object(DS.DriveV3Client, "download_file", autospec=True, side_effect=fetch) as download:
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                self.assertEqual(set(pool.map(prepare, range(4))), {self.key})
            self.assertEqual(download.call_count, 1)
            self.assertNotEqual(prepare(4, pool_id="colab:river"), self.key)
            self.assertEqual(download.call_count, 2)
        for i in range(3):
            shutil.rmtree(self.root/"leases"/("demo-"+str(i)))
        for i in range(5, 8):
            self.drive.add_file(cfg["public_binding"]["shared_category_ids"]["weights"], str(i), b"test")
        with patch.object(DS.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
            with self.assertRaises(DS.DriveSyncError):
                prepare(5, public=["weights/5"])
        self.assertTrue((root/"weights/orbit-v2").exists())
        for i in (5, 6):
            prepare(i, public=["weights/"+str(i)])
            shutil.rmtree(self.root/"leases"/("demo-"+str(i)))
        with patch.object(DS.shutil, "disk_usage", side_effect=[SimpleNamespace(free=0), SimpleNamespace(free=1 << 30)]):
            prepare(7, public=["weights/7"])
        self.assertFalse((root/"weights/5").exists())
        self.assertTrue((root/"weights/6").exists())
        self.assertTrue((root/"weights/orbit-v2").exists())

    def test_public_incomplete_and_changed_binding(self):
        root = self.public_input()
        with patch.object(DS.DriveV3Client, "download_file", side_effect=OSError("模拟中断")), self.assertRaises(OSError):
            self.step()
        self.assertFalse((root/"weights/orbit-v2").exists())
        self.assertFalse(self.engine.receipts())
        self.step()
        self.assertTrue((root/"weights/orbit-v2").exists())
        self.job["attempt_id"] = "other"
        parent = self.job["public_binding"]["shared_category_ids"]["weights"]
        self.drive.add_shortcut(parent, "orbit-v2", self.home, DS.FOLDER_MIME)
        with self.assertRaises(DS.DriveSyncError):
            self.step()
        self.drive.add_folder(self.job["public_binding"]["shared_id"], "weights")
        with self.assertRaises(DS.DriveSyncError):
            self.step()

    def test_third_prepare_reuses_project_input_and_checks_max_generation(self):
        self.launch()
        first = G.read_guard_state(self.guard)
        first.update(workspace_protocol=1, guard_state="active", board_seen=1, guard_version=1,
                     host_id="host", worker_home="worker")
        second = dict(first, attempt_id="att-2", lease_gen=2)
        first["slot_states"] = {"att-1": dict(first), "att-2": second}
        G.publish_guard_state(self.guard, first)
        self.job.update(previous_gen=2, attempt_id="att-3", append_slot=True, lease_gen=3, drive_stage="preparing")
        with patch.object(DS, "action_pull", wraps=DS.action_pull) as pull:
            self.step()
        self.assertEqual(pull.call_args.args[1]["remote_spec"], "")
        receipt, = self.engine.receipts()
        self.assertEqual(receipt["cwd_rel"], "src")
        self.assertTrue((self.root/"leases/att-3/ckpt").is_dir())
        self.assertFalse((self.root/"leases/att-3/work/src").exists())
        with self.assertRaises(DS.DriveSyncError):
            DS._check_prepare_identity(dict(self.job, run_id="vm", previous_gen=1))

    def end(self, rc):
        from labmon import labmon_agent
        logs = self.lease / "work/.logs"
        logs.mkdir()
        log = ("完整首行\n" + "进度\n"*2000 + f"退出码 {rc}").encode()
        (logs / "train.log").write_bytes(log)
        (self.lease / "out/result").write_text("结果", encoding="utf-8")
        state = G.read_guard_state(self.guard)
        G.decide_release(state, ("ended", "pending"), now_mono=time.monotonic())
        G.publish_guard_state(self.guard, state)
        self.restart()
        self.step()
        receipt, = self.engine.receipts()
        self.assertEqual(receipt["state"], "verified")
        self.assertTrue(any(item["data"] == log for item in self.drive.items.values() if "data" in item))
        reader = object.__new__(labmon_agent.EphemeralAgent)
        reader.ckpt_dir, reader.instance_id, reader.interval, reader.sync_wait = str(self.ckpt), "vm", 1, 0
        self.assertEqual(G.delivery(G.read_guard_state(self.guard), reader), "pending")
        self.restart()
        self.assertEqual(self.engine.receipts(), [receipt])
        self.job["verified"] = self.engine.proof(receipt)
        self.step()
        self.assertEqual(G.delivery(G.read_guard_state(self.guard), reader), "confirmed")

    def finish_upload(self, *, shared=False):
        self.launch()
        self.report_delivery(time.monotonic())
        logs = self.lease / "work/.logs"
        logs.mkdir()
        (logs / "train.log").write_text("完成")
        self.job.update(drive_stage="finalizing", shared_slot=shared)
        self.host.reconciled = True
        self.enterContext(patch("labmon.colab_cli.session_guard"))
        self.enterContext(patch.object(self.engine.pool, "submit"))
        self.messages = self.enterContext(patch("labmon.colab_host._host_log"))
        self.probe = self.enterContext(patch.object(self.host, "_vm_status", wraps=self.status))
        self.tick_delivery()

    def tick_delivery(self):
        self.engine.reconcile([self.job], [dict(name=self.name, endpoint="ep-demo")])
        key, = self.engine.current
        if key in self.engine.active:
            self.engine._work(key, self.engine.current[key])

    def test_unknown_exchange_and_revocation_invalidate_old_workers(self):
        live = [dict(name=self.name, endpoint="ep-demo")]
        self.host.reconciled = True
        with patch.object(self.engine.pool, "submit") as submit:
            self.engine.reconcile([self.job], live)
            old = self.engine.current[self.name]
            self.assertTrue(self.engine._authorized(old))
            self.engine._receipt(old, "ready", cwd_rel="src")
            saved = self.engine.receipts()
            self.engine.reconcile(None, [])
            self.assertFalse(self.engine._authorized(old))
            self.assertEqual(self.engine.receipts(), saved)
            self.engine.reconcile([self.job], live)
            resumed = self.engine.current[self.name]
            self.assertTrue(self.engine._authorized(resumed))
            self.assertFalse(self.engine._authorized(old))
            self.engine.reconcile([], live)
            self.assertFalse(self.engine.receipts())
            self.engine.reconcile([self.job], live)
            self.assertFalse(self.engine._authorized(resumed))
            self.assertFalse(self.engine._receipt(resumed, "ready", cwd_rel="late"))
            self.assertFalse(self.engine.receipts())
            submit.assert_called_once()

    def test_unreconciled_host_keeps_verified_receipt(self):
        self.finish_upload(shared=True)
        saved = self.engine.receipts()
        self.assertEqual(saved[0]["state"], "verified")
        self.host.reconciled = False
        self.engine.reconcile([self.job], [dict(name=self.name, endpoint="ep-demo")])
        self.assertFalse(self.engine.current)
        self.engine.reconcile([], [])
        self.assertEqual(self.engine.receipts(), saved)
        self.host.reconciled = True
        self.engine.reconcile([], [])
        self.assertFalse(self.engine.receipts())

    def test_direct_delivery(self):
        self.finish_upload()
        receipt, = self.engine.receipts()
        self.assertEqual(receipt["state"], "verified")
        self.assertNotIn("assignment", receipt)
        self.assertEqual([c.kwargs.get("drive_action") for c in self.probe.call_args_list], [None, "pushing_out"])
        self.assertTrue(self.probe.call_args_list[0].kwargs["inspect_drive"])
        self.probe.reset_mock()
        self.engine.retry.clear()
        self.tick_delivery()
        self.job.update(verified="old")
        self.tick_delivery()
        self.probe.assert_not_called()
        self.job.update(verified=self.engine.proof(receipt))
        self.tick_delivery()
        self.probe.assert_called_once()
        self.assertEqual(self.probe.call_args.kwargs["drive_action"], "accept")
        self.assertEqual(G.read_guard_state(self.guard)["delivery_accepted"], receipt["final_gen"])
        self.assertEqual(self.actions, ["prepare", "push_out"])
        messages = str(self.messages.call_args_list)
        for step in ("guard_inspect", "guard_progress", "guard_accept"):
            self.assertIn("step=" + step, messages)
        for private in ("guard_verify", self.name, "member", "tok-valid-1", str(self.root)):
            self.assertNotIn(private, messages)
        self.engine.reconcile([], [])
        self.assertFalse(self.engine.receipts())

    def check_rejected_accept(self, shared):
        self.finish_upload(shared=shared)
        old, = self.engine.receipts()
        self.job.update(verified=self.engine.proof(old))
        (self.ckpt / "data").write_bytes(b"111")
        (self.ckpt / ".seq").write_text("2")
        (self.ckpt / ".sync_token").write_text("new")
        self.tick_delivery()
        self.assertEqual(self.probe.call_args.kwargs["drive_action"], "accept")
        self.assertFalse(self.engine.receipts())
        state = G.read_guard_state(self.guard)
        self.assertNotIn("delivery_accepted", state)
        self.assertFalse(G.decide_release(state, ("ended", "pending"), now_mono=time.monotonic()))
        self.probe.reset_mock()
        self.engine.retry.clear()
        self.tick_delivery()
        self.assertTrue(self.probe.call_args_list[0].kwargs["inspect_drive"])
        self.assertEqual(self.actions, ["prepare", "push_out", "push_ckpt", "push_out"])
        new, = self.engine.receipts()
        self.job.update(verified=self.engine.proof(new))
        self.engine.retry.clear()
        self.tick_delivery()
        self.assertEqual(G.read_guard_state(self.guard)["delivery_accepted"], new["final_gen"])

    def test_rejected_accept_reuploads(self):
        self.check_rejected_accept(False)

    def test_shared_rejected_accept_reuploads(self):
        self.check_rejected_accept(True)

    def test_rejection_preserves_replaced_receipt(self):
        self.finish_upload(shared=True)
        old, = self.engine.receipts()
        self.job.update(verified=self.engine.proof(old))

        def replace(*args, **kwargs):
            job, = self.engine.current.values()
            self.engine._receipt(job, "verified", folder_id=old["folder_id"], generation="new", final_gen="new")
            return dict(accepted=False)

        with patch.object(self.host, "_vm_status", side_effect=replace):
            self.tick_delivery()
        saved, = self.engine.receipts()
        self.assertEqual(saved["generation"], "new")

    def test_accept_timeout_keeps_receipt(self):
        self.finish_upload()
        receipt, = self.engine.receipts()
        self.job.update(verified=self.engine.proof(receipt))
        with patch.object(self.host, "_vm_status", side_effect=CR.ProbeError("timeout", "transient")):
            self.tick_delivery()
        self.assertEqual(self.engine.receipts(), [receipt])
        self.engine.retry.clear()
        self.tick_delivery()
        self.assertEqual(G.read_guard_state(self.guard)["delivery_accepted"], receipt["final_gen"])
        self.assertEqual(self.actions, ["prepare", "push_out"])

    def test_shared_receipt_and_binding_change(self):
        self.finish_upload(shared=True)
        receipt, = self.engine.receipts()
        self.assertTrue(self.engine.has_slot(self.name, self.job["attempt_id"]))
        self.probe.reset_mock()
        self.job.update(verified=self.engine.proof(receipt))
        self.tick_delivery()
        self.probe.assert_called_once()
        self.assertEqual(self.probe.call_args.kwargs["drive_action"], "accept")
        self.job.update(binding_generation=2)
        self.engine.reconcile([self.job], [dict(name=self.name, endpoint="ep-demo")])
        self.assertFalse(self.engine.receipts())

    def test_old_upload_rechecks_manifest(self):
        def old(action, cfg, **kwargs):
            result = self.remote(action, cfg, **kwargs)
            result.pop("final_gen", None)
            return result

        with patch.object(CD, "run_remote_drive_action", old):
            self.finish_upload()
        receipt, = self.engine.receipts()
        self.assertIn("step=guard_verify", str(self.messages.call_args_list))
        self.assertEqual(sum(bool(c.kwargs.get("inspect_drive")) for c in self.probe.call_args_list), 2)
        self.job.update(verified=self.engine.proof(receipt))
        self.tick_delivery()
        self.assertEqual(G.read_guard_state(self.guard)["delivery_accepted"], receipt["final_gen"])
        self.assertEqual(self.actions.count("push_out"), 1)

    def test_mismatched_output_requires_matching_vm_evidence(self):
        def mismatch(action, cfg, **kwargs):
            result = self.remote(action, cfg, **kwargs)
            if action == "push_out":
                result.update(lease_gen=2, generation="unrelated")
            return result

        with patch.object(CD, "run_remote_drive_action", mismatch):
            self.finish_upload()
        self.assertIn("step=guard_verify", str(self.messages.call_args_list))
        self.assertFalse(self.engine.receipts())
        self.assertNotIn("delivery_accepted", G.read_guard_state(self.guard))

    def test_output_authorization_reasons(self):
        from labmon.colab_auto_sync import _SyncLog
        job = dict(self.job, drive_stage="pushing_out", _grant=object(), deadline=time.monotonic()+60)
        result = dict(final_ok=True, folder_id="result", generation="g")
        fresh = dict(job, sync_mode="auto", compute_state="ended", final_gen="f",
                     receipt=dict(result, job_id=job["job_id"]))
        log = _SyncLog(job, 1)
        for reason, change in (
            ("unreconciled", lambda: setattr(self.host, "reconciled", False)),
            ("provider_stopping", self.host.stop_ev.set),
            ("grant_missing", self.engine.current.clear),
            ("deadline_expired", lambda: self.engine.current[self.name].update(deadline=0)),
            ("grant_replaced", lambda: self.engine.current[self.name].update(_grant=object())),
            ("grant_changed", lambda: self.engine.current[self.name].update(binding_id="changed")),
        ):
            def revoke_during_probe(*args, **kwargs):
                change()
                return fresh

            with self.subTest(reason=reason), patch("labmon.colab_host._host_log") as messages:
                self.host.reconciled = True
                self.host.stop_ev.clear()
                self.engine.current[self.name] = dict(job)
                self.assertTrue(self.engine._authorized(job))
                self.engine._save_output(job, result, revoke_during_probe, log)
                self.assertFalse(self.engine._authorized(job))
                self.assertEqual(self.engine._authorization_failure(job), reason)
                self.engine._save_output(job, result, self.fail, log)
                self.assertFalse(self.engine._receipt(job, "verified", log=log))
                self.assertFalse(self.engine.receipts())
                self.assertEqual(messages.call_count, 3)
                for call in messages.call_args_list:
                    self.assertIn("step=verify_skip", call.args[0])
                    self.assertTrue(call.args[0].endswith("reason=" + reason))

    def test_revoked_after_upload(self):
        def revoked(action, cfg, **kwargs):
            result = self.remote(action, cfg, **kwargs)
            if action == "push_out":
                self.engine.current.clear()
            return result

        with patch.object(CD, "run_remote_drive_action", revoked):
            self.finish_upload()
        self.assertFalse(self.engine.receipts())
        self.assertEqual(self.probe.call_count, 2)

    def test_delivery_probe_exclusions(self):
        host = self.host
        local = dict(instance_id="vm", launch_op_id="launch", lease_gen=1)
        host.state.note_managed_session(self.name, local)
        local = host.state.managed_sessions()[self.name]
        with patch("labmon.colab_cli.session_guard"), patch.object(host, "_vm_status", return_value={}) as probe:
            for key in (self.name, (self.name, "att-1")):
                self.engine.active.add(key)
                host._check_delivery(self.name, local)
                self.engine.active.clear()
            host.state.mark_inflight("stop", dict(op="stop", instance_id="vm", session_name=self.name))
            host._check_delivery(self.name, local)
            probe.assert_not_called()
            host.state.mark_inflight("stop", dict(op="stop", instance_id="old", session_name=self.name))
            for mode in (None, "manual", "legacy", "auto", "off"):
                host.state.note_managed_session(self.name, dict(sync_mode=mode))
                host._check_delivery(self.name, host.state.managed_sessions()[self.name])
            self.assertEqual(probe.call_count, 5)

    def test_delivery_rescues_legacy_slot_alongside_auto(self):
        host = self.host
        host.state.note_managed_session(self.name, dict(instance_id="vm", launch_op_id="launch", lease_gen=1))
        local = host.state.managed_sessions()[self.name]
        auto = dict(attempt_id="att-auto", sync_mode="auto", guard_state="active")
        legacy = dict(attempt_id="att-legacy", sync_mode="legacy", guard_state="rescuing")
        key = (self.name, "att-auto")
        self.engine.current[key] = dict(self.job, attempt_id="att-auto", shared_slot=True, drive_stage="running")
        with patch("labmon.colab_cli.session_guard") as lock, patch.object(host, "_vm_status",
                return_value=dict(slots=[auto, legacy])) as probe, patch.object(host, "_rescue_slot") as rescue:
            host._check_delivery(self.name, local)
            rescue.assert_called_once_with(self.name, local, legacy)
            self.engine.active.add(key)
            host._check_delivery(self.name, local)
            self.engine.active.clear()
            self.engine.current = {self.name: self.job}
            host._check_delivery(self.name, local)
            lock.assert_called_once()
            probe.assert_called_once()

    def test_hot_reuse_rescues_after_sync_off(self):
        self.host.reconciled = True
        self.host.state.note_managed_session(self.name, dict(instance_id="vm", launch_op_id="launch",
                                                            lease_gen=1, attempt_id="old", sync_mode="off"))
        local = self.host.state.managed_sessions()[self.name]
        status = dict(local, lease_gen=2, attempt_id="new", sync_mode="unavailable", guard_state="rescuing")
        with patch("labmon.colab_cli.session_guard"), patch.object(self.host, "_vm_status",
                side_effect=[status, dict(accepted=True)]) as probe, patch.object(CD, "pending_push",
                return_value={"run_id": "vm"}) as pending, patch.object(CD, "sync_remote_push_out") as push:
            self.host._check_delivery(self.name, local)
        pending.assert_called_once()
        self.assertEqual(pending.call_args.args[2], status)
        self.assertTrue(probe.call_args.kwargs["takeover"])
        self.assertEqual(probe.call_args.args[1]["lease_gen"], 2)
        push.assert_called_once()

    def test_delivery_probe_rechecks_after_lock(self):
        state = self.host.state
        local = dict(instance_id="vm", launch_op_id="launch", lease_gen=1)
        with patch("labmon.colab_cli.session_guard") as lock, patch.object(self.host, "_vm_status") as probe:
            for change in (dict(launch_op_id="new"), dict(lease_gen=2), None):
                state.note_managed_session(self.name, local)
                def swap():
                    if change:
                        state.note_managed_session(self.name, change)
                    else:
                        state.drop_managed_session(self.name)
                lock.return_value.__enter__.side_effect = swap
                self.host._check_delivery(self.name, state.managed_sessions()[self.name])
            self.assertEqual(lock.call_count, 3)
            probe.assert_not_called()

    def test_delivery_error_log(self):
        self.host.reconciled = True
        self.host.state.note_managed_session(self.name, dict(guard_version=1))
        error = CR.ProbeError("private@example.invalid /home/member/token", "timeout")
        with patch.object(self.host.stop_ev, "wait", side_effect=[False, True]), patch.object(
                self.host, "keepalive_due_sessions") as regular, patch.object(
                self.host, "_check_delivery", side_effect=error), patch("labmon.colab_host._host_log") as log:
            self.host._keepalive_loop()
        regular.assert_called_once()
        self.assertIn("error=ProbeError kind=timeout", str(log.call_args))
        self.assertNotIn("private", str(log.call_args))
        self.assertNotIn("/home", str(log.call_args))

    def test_verified_accept_runs_without_drive_runtime(self):
        self.finish_upload()
        receipt, = self.engine.receipts()
        self.job.update(verified=self.engine.proof(receipt))
        self.probe.reset_mock()
        self.engine.retry.clear()
        self.host.sharing.runtime = None
        self.host.sharing.report = dict(self.host.sharing.report, drive_sync_ready=True)
        self.tick_delivery()
        self.probe.assert_called_once()
        self.assertEqual(self.probe.call_args.kwargs["drive_action"], "accept")
        self.assertEqual(G.read_guard_state(self.guard)["delivery_accepted"], receipt["final_gen"])
        self.assertEqual(self.actions, ["prepare", "push_out"])

    def test_board_verified_without_local_receipt_skips_transfer_when_runtime_none(self):
        self.finish_upload()
        receipt, = self.engine.receipts()
        self.host.state.note_managed_session(self.name, dict(sync_receipt=None))
        self.host.sharing.runtime = None
        self.job.update(verified="unmatched-proof")
        self.probe.reset_mock()
        self.engine.retry.clear()
        self.tick_delivery()
        self.probe.assert_called_once()
        self.assertNotEqual(self.probe.call_args.kwargs.get("drive_action"), "pushing_out")
        self.assertEqual(self.actions, ["prepare", "push_out"])

    def test_blocks_delivery_check_shared_slot_finishing(self):
        self.finish_upload(shared=True)
        key = (self.name, self.job["attempt_id"])
        self.engine.current = {key: dict(self.job, drive_stage="finalizing")}
        self.assertTrue(self.engine.blocks_delivery_check(self.name))
        self.host.state.note_managed_session(self.name, dict(slot_receipts={}))
        self.engine.current = {key: dict(self.job, drive_stage="running")}
        self.assertFalse(self.engine.blocks_delivery_check(self.name))

    def test_delivery_check_skips_confirmed_auto_and_backs_off_probe_error(self):
        host = self.host
        local = dict(instance_id="vm", launch_op_id="launch", lease_gen=1, sync_mode="auto")
        host.state.note_managed_session(self.name, local)
        local = host.state.managed_sessions()[self.name]
        auto_status = dict(sync_mode="auto", guard_state="active", attempt_id="a1", lease_gen=1, lease_id="l1")
        clock = [100.0]
        mono = lambda: clock[0]
        with (patch("labmon.colab_cli.session_guard"),
              patch.object(host, "_vm_status", return_value=auto_status) as probe):
            host._check_delivery(self.name, local, mono=mono)
            cur = host.state.managed_sessions()[self.name]
            clock[0] += 30.0
            host._check_delivery(self.name, cur, mono=mono)
            self.assertEqual(probe.call_count, 1)
            clock[0] += 100.0
            host._check_delivery(self.name, cur, mono=mono)
            self.assertEqual(probe.call_count, 2)
        clock[0] = 500.0
        with (patch("labmon.colab_cli.session_guard"),
              patch.object(host, "_vm_status", side_effect=CR.ProbeError("net", "transient")) as probe):
            cur = host.state.managed_sessions()[self.name]
            for expected_delay in (30.0, 60.0, 120.0, 300.0):
                with self.assertRaises(CR.ProbeError):
                    host._check_delivery(self.name, cur, mono=mono)
                prev_calls = probe.call_count
                clock[0] += expected_delay - 1.0
                host._check_delivery(self.name, cur, mono=mono)
                self.assertEqual(probe.call_count, prev_calls)
                clock[0] += 1.0
        with (patch("labmon.colab_cli.session_guard"),
              patch.object(host, "_vm_status", return_value={}) as probe):
            host._check_delivery(self.name, cur, mono=mono)
            self.assertEqual(probe.call_count, 1)
            self.assertNotIn(self.name, host._delivery_check_state)

    def test_push_out_final_ok_false_logs_verify_skip(self):
        def incomplete(action, cfg, **kwargs):
            result = self.remote(action, cfg, **kwargs)
            if action == "push_out":
                result["final_ok"] = False
            return result

        with patch.object(CD, "run_remote_drive_action", incomplete):
            self.finish_upload()
        self.assertFalse(self.engine.receipts())
        messages = "\n".join(str(c) for c in self.messages.call_args_list)
        self.assertIn("step=transfer_done", messages)
        self.assertIn("step=verify_skip", messages)
        self.assertIn("reason=final_ok_false", messages)
        self.assertNotIn("step=verified", messages)
        self.assertNotIn("step=done", messages)

    def test_restart_checkpoint_and_failure(self):
        self.launch()
        self.step()
        (self.ckpt / "data").write_bytes(b"111")
        (self.ckpt / ".seq").write_bytes(b"2")
        (self.ckpt / ".sync_token").write_bytes(b"one")
        self.restart()
        self.step()
        self.step()
        self.assertEqual(self.actions, ["prepare", "push_ckpt"])
        (self.ckpt / ".sync_token").write_bytes(b"two")
        self.end(7)
        self.assertEqual(self.actions, ["prepare", "push_ckpt", "push_ckpt", "push_out"])

    def work(self, stage="finalizing"):
        from contextlib import nullcontext
        self.host.reconciled = True
        job = dict(self.job, drive_stage=stage, deadline=time.monotonic()+60)
        self.engine.current[self.name] = job
        with patch("labmon.colab_cli.session_guard", return_value=nullcontext()):
            self.engine._work(self.name, job)
        self.assertGreater(self.engine.retry[self.name][0], 0)

    def report_delivery(self, now, rescuing=False, reason=None, stage="finalizing"):
        from labmon import labmon_agent
        state = G.read_guard_state(self.guard)
        reader = object.__new__(labmon_agent.EphemeralAgent)
        reader.ckpt_dir, reader.instance_id, reader.interval, reader.sync_wait = str(self.ckpt), "vm", 1, 0
        result = G.delivery(state, reader)
        self.assertFalse(G.decide_release(state, ("ended", result), now_mono=now))
        G.publish_guard_state(self.guard, state)
        card = dict(sync_mode="auto", state="busy")
        guard.reconcile_guard_report_in_tx(card, G.guard_report(state, now), now=now)
        self.assertEqual(bool(card.get("sync_failed")), rescuing)
        self.assertEqual(card["guard_state"], "rescuing" if rescuing else "active")
        self.assertEqual(card["drive_stage"], "rescuing" if rescuing else stage)
        if not rescuing:
            self.assertEqual(card["result_state"], "pending")
        self.assertEqual(guard.result_release_decision(card, now=now), "hold")
        if reason:
            self.assertEqual(card["guard_reason"], reason)
            if reason == "drive_auth_expired":
                self.assertTrue(guard.rescue_notice(card, now=now))
            else:
                self.assertIsNone(guard.rescue_notice(card, now=now))
                # 单调时钟带小数，跨过宽限期 10 毫秒，避免相减时向下舍入。
                self.assertTrue(guard.rescue_notice(card, now=now + guard.RESCUE_NOTIFY_GRACE_S + 0.01))
        return state

    def check_final_failure(self, reason):
        self.report_delivery(time.monotonic())
        with patch.object(self.host, "_vm_status", wraps=self.status) as status:
            self.work()
        self.assertEqual(status.call_args.kwargs.get("drive_action"), "failed")
        self.assertEqual(status.call_args.kwargs.get("guard_reason"), reason)
        self.report_delivery(time.monotonic(), rescuing=True, reason=reason)

    def test_identity_changed_stops_transfer_and_alerts(self):
        self.launch()
        with patch.object(CD, "drive_identity", return_value="other"), patch.object(DS, "run_action") as run:
            self.check_final_failure("drive_auth_expired")
            run.assert_not_called()

    def test_invalid_checkpoint_token_enters_rescue(self):
        self.launch()
        (self.ckpt / ".sync_token").write_text("bad/token")
        self.check_final_failure("result_unconfirmed")

    def test_invalid_utf8_checkpoint_token_enters_rescue(self):
        self.launch()
        (self.ckpt / ".sync_token").write_bytes(b"one\xff")
        self.check_final_failure("result_unconfirmed")

    def test_probe_timeout_holds_without_failure(self):
        self.launch()
        with patch.object(self.host, "_vm_status", side_effect=CR.ProbeError("timeout", "transient")) as status:
            self.work()
            status.assert_called_once()
            self.assertTrue(status.call_args.kwargs["inspect_drive"])
        self.report_delivery(time.monotonic())

    def test_session_timeout_and_revocation_during_report(self):
        from contextlib import nullcontext
        job = dict(self.job, drive_stage="finalizing", deadline=time.monotonic()+60)
        self.host.reconciled = True
        self.engine.current[self.name] = job
        with patch("labmon.colab_cli.session_guard", side_effect=TimeoutError), patch.object(self.host, "_vm_status") as status:
            self.engine._work(self.name, job)
            status.assert_not_called()
            self.assertEqual(self.engine.retry[self.name][0], 1)

        def switch(*args, **kwargs):
            if lock.call_count == 2:
                self.engine.current[self.name] = dict(job, lease_gen=2)
            return nullcontext()

        error = DS.DriveSyncError("合成失败", kind="auth")
        with patch("labmon.colab_cli.session_guard", side_effect=switch) as lock, patch.object(
                self.host, "_vm_status") as status, patch.object(self.engine, "step", side_effect=error):
            self.engine._work(self.name, job)
            self.assertEqual(lock.call_count, 2)
            status.assert_not_called()
            self.assertNotIn(self.name, self.engine.retry)

    def test_checkpoint_probe_interrupted(self):
        self.launch()
        (self.ckpt / ".sync_token").write_text("one")
        def probe(*args, **kw):
            if kw.get("drive_action") == "pushing_ckpt":
                raise CR.ProbeError("timeout", "transient")
            return self.status(*args, **kw)
        with patch.object(self.host, "_vm_status", side_effect=probe):
            self.work("running")
        self.assertNotIn("drive_error", self.report_delivery(time.monotonic()))
        (self.ckpt / ".seq").write_text("2")
        self.end(0)

    def test_sync_error_reason(self):
        self.launch()
        initial = G.read_guard_state(self.guard)
        for kind, reason in (("auth", "drive_auth_expired"), ("binding_conflict", "missing_target"),
                             ("network", "result_unconfirmed"), ("rate_limit", None)):
            G.publish_guard_state(self.guard, initial)
            error = DS.DriveSyncError("合成失败", kind=kind, status=403 if kind == "rate_limit" else None,
                                      retryable=kind == "rate_limit")
            with patch.object(self.engine, "step", side_effect=error), patch.object(
                    self.host, "_vm_status", wraps=self.status) as status:
                self.work()
                if reason is None:
                    status.assert_not_called()
                    continue
                self.assertEqual(status.call_args.kwargs["drive_action"], "failed")
                self.assertEqual(status.call_args.kwargs["guard_reason"], reason)
                state = self.report_delivery(time.monotonic(), rescuing=True)
                self.assertEqual(state["guard_reason"], reason)

    def test_checkpoint_http_403_quota_and_rate_limit(self):
        from urllib.error import HTTPError
        from labmon import colab_auto_sync as auto

        self.launch()
        (self.ckpt / ".sync_token").write_text("one")
        (self.ckpt / ".seq").write_text("2")
        load = DS._load_remote_manifest

        def reject(req, **kwargs):
            body = json.dumps({"error": {"errors": [{"reason": reason}]}}).encode()
            raise HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(body))

        def manifest(client, folder):
            client.sleep = delays.append
            with patch.object(client.opener, "open", side_effect=reject):
                return load(client, folder)

        for reason, kind, retryable in (("userRateLimitExceeded", "rate_limit", True),
                                        ("storageQuotaExceeded", "other", False)):
            delays = []
            with self.subTest(reason=reason), patch.object(DS, "_load_remote_manifest", manifest), patch.object(
                    auto, "_failure_reason", wraps=auto._failure_reason) as failure:
                self.work("running")
                error, = failure.call_args.args
                self.assertEqual((error.status, error.kind, error.retryable), (403, kind, retryable))
                self.assertEqual(bool(delays), retryable)
                doc = json.loads((self.ckpt / DS.SYNC_STATE_FILE).read_text())
                self.assertEqual(doc["ckpt_err_kind"], kind)
                self.assertIs(doc["ckpt_err_retryable"], retryable)
                self.assertIs(doc["err_retryable"], retryable)
                expected = None if retryable else "drive_auth_expired"
                self.assertEqual(auto._failure_reason(error), expected)
                self.report_delivery(time.monotonic(), rescuing=not retryable, reason=expected)

    def test_retryable_checkpoint_state_and_old_error(self):
        self.launch()
        (self.ckpt / ".sync_token").write_text("one")
        (self.ckpt / ".seq").write_text("2")
        error = DS.DriveSyncError("合成失败", kind="network", retryable=True)
        with patch.object(DS, "_load_remote_manifest", side_effect=error):
            self.work("running")
        path = self.ckpt / DS.SYNC_STATE_FILE
        doc = json.loads(path.read_text())
        self.assertEqual(doc["ckpt_err_kind"], "network")
        self.assertTrue(doc["ckpt_err_retryable"])
        self.report_delivery(100)
        self.report_delivery(279)
        self.report_delivery(280, rescuing=True)
        doc.pop("err_retryable")
        doc.pop("ckpt_err_retryable")
        path.write_text(json.dumps(doc))
        G.publish_guard_state(self.guard, dict(self.job, sync_mode="auto", ckpt_dir=str(self.ckpt)))
        self.report_delivery(100, rescuing=True)

    def test_fatal_checkpoint_blocks_retryable_output(self):
        self.launch()
        path = self.ckpt / DS.SYNC_STATE_FILE
        ids = dict(run_id="vm", attempt_id=self.job["attempt_id"])
        DS.write_sync_state(path, stage="error", err_kind="io", ckpt_err_kind="io", err_retryable=False, **ids)
        DS.write_sync_state(path, stage="error", err_kind="network", err_retryable=True, **ids)
        doc = json.loads(path.read_text())
        self.assertTrue(doc["err_retryable"])
        self.assertFalse(doc["ckpt_err_retryable"])
        self.assertEqual(doc["ckpt_err_kind"], "io")
        self.report_delivery(100, rescuing=True)

    def test_retry_then_accept_and_rebind(self):
        self.launch()
        now = time.monotonic()
        self.report_delivery(now)
        self.assertTrue(G.update_control(self.guard, dict(self.job, drive_action="pushing_out"), now))
        path = self.ckpt / DS.SYNC_STATE_FILE
        DS.write_sync_state(path, stage="error", err_kind="network", err_retryable=True,
                            run_id="vm", attempt_id=self.job["attempt_id"])
        self.report_delivery(now + 1)
        self.end(0)
        doc = json.loads(path.read_text())
        self.assertEqual(doc["err_kind"], "")
        self.assertNotIn("err_retryable", doc)
        state = G.read_guard_state(self.guard)
        self.assertEqual(state["delivery_accepted"], doc["final_gen"])
        G.decide_release(state, ("ended", "confirmed"), now_mono=now + 2)
        self.assertNotIn("progress_until", state)
        G._bind(state, dict(state, attempt_id="att-2", lease_gen=2), now + 3)
        self.assertNotIn("delivery_accepted", state)
        self.assertNotIn("rescue_started", state)
        self.assertNotIn("drive_error", state)

    def test_running_checkpoint_budget_starts_at_compute_end(self):
        self.launch()
        request = dict(self.job, drive_action="pushing_ckpt")
        self.assertTrue(G.update_control(self.guard, request, 10))
        self.report_delivery(100, stage="pushing_ckpt")
        for now in (281, 459):
            state = self.report_delivery(now, stage="pushing_ckpt")
            self.assertEqual(state["progress_action"], "pushing_ckpt")
            self.assertEqual(state["progress_until"], 460)
            self.assertTrue(G.update_control(self.guard, request, now))
        self.report_delivery(460, rescuing=True)
        self.assertTrue(G.update_control(self.guard, request, 461))
        self.report_delivery(461, rescuing=True)

    def test_output_retry_budget_and_cutoff(self):
        self.launch()
        self.report_delivery(100)
        request = dict(self.job, drive_action="pushing_out")
        for now in (110, 260, 469, 470, 1599):
            self.assertTrue(G.update_control(self.guard, request, now))
            DS.write_sync_state(self.ckpt / DS.SYNC_STATE_FILE, stage="error", err_kind="network",
                                err_retryable=True, run_id="vm", attempt_id=self.job["attempt_id"])
            state = self.report_delivery(now, rescuing=now >= 470)
            self.assertEqual(state["progress_until"], 470)
            self.assertEqual(state["rescue_started"], 100)
        self.assertFalse(G.update_control(self.guard, request, 1900))
        self.assertFalse(G.decide_release(state, ("ended", "pending"), now_mono=1900))
        self.assertTrue(state["delivery_expired"])

    def test_cancel_during_prepare_work(self):
        from contextlib import nullcontext
        self.host.reconciled = True
        job = dict(self.job, deadline=time.monotonic()+60)
        self.engine.current[self.name] = job
        def cancel(current, log):
            self.engine.current[self.name] = dict(current, drive_stage="cancel_prepare")
        with patch("labmon.colab_cli.session_guard", return_value=nullcontext()), patch.object(
                self.engine, "step", side_effect=cancel) as step:
            self.engine._work(self.name, job)
            step.assert_called_once()
            self.assertEqual(step.call_args.args[0], job)
        self.assertNotIn(self.name, self.engine.retry)

    def test_cancel_receipt_write_and_authorization_failures(self):
        self.job.update(previous_gen=2, lease_gen=3, drive_stage="cancel_prepare")
        self.host.reconciled = True
        self.engine.current[self.name] = job = dict(self.job, deadline=time.monotonic()+60)
        reply = cancel_receipt(job)
        with patch.object(self.engine, "_receipt", return_value=False):
            self.assertEqual(self.engine._save_cancel(job, reply, None), "receipt_store_failed")
            self.host.reconciled = False
            self.assertEqual(self.engine._save_cancel(job, reply, None), "grant_changed")
        self.host.reconciled = True
        with patch.object(self.host.state, "_save_unlocked", side_effect=OSError):
            self.assertEqual(self.engine._save_cancel(job, reply, None), "receipt_store_failed")
        self.assertFalse(self.engine.receipts())

    def test_cancel_guard(self):
        import fcntl
        prev = dict(instance_id="vm", vm_launch_op_id="launch", lease_gen=2, lease_id="prev", attempt_id="att-0",
                    cleaned=True, guard_state="idle", compute_state="ended")
        G.publish_guard_state(self.guard, prev)
        self.host.state.note_managed_session(self.name, dict(launch_op_id="launch", instance_id="vm"))
        old = dict(prev, prepare="att-1", next_gen=3)
        new = dict(old, prepare="att-2")
        self.assertTrue(G.update_control(self.guard, old, 10))
        self.assertFalse(G.update_control(self.guard, new, 20))
        self.assertFalse(G.update_control(self.guard, new, 320))
        self.job.update(previous_gen=2, lease_gen=3, drive_stage="cancel_prepare")
        with patch.object(self.host, "_vm_status", side_effect=ConnectionError), self.assertRaises(ConnectionError):
            self.step()
        self.assertFalse(self.engine.receipts())
        with (self.root / "drive-vm.lock").open("a", encoding="utf-8") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            self.step()
            self.assertFalse(self.engine.receipts())
            self.assertEqual(G.read_guard_state(self.guard)["prepare"], "att-1")
        self.restart()
        self.step()
        self.assertEqual(self.engine.receipts()[0]["state"], "prepare_cancelled")
        self.assertFalse(G.update_control(self.guard, old, 20))
        self.assertTrue(G.update_control(self.guard, new, 20))
        self.step()
        self.assertEqual(G.read_guard_state(self.guard)["prepare"], "att-2")
        self.assertFalse(G.update_control(self.guard, dict(old, prepare="att-3"), 21))

    def test_bound_prepare(self):
        state = dict(instance_id="vm", vm_launch_op_id="launch", lease_gen=2, lease_id="prev", attempt_id="att-0",
                     cleaned=True, guard_state="idle", compute_state="ended")
        G.publish_guard_state(self.guard, state)
        self.assertTrue(G.update_control(self.guard, dict(state, prepare="att-1", next_gen=3), 10))
        state = G.read_guard_state(self.guard)
        G._bind(state, dict(self.job, lease_gen=3, ckpt_dir="ckpt"), 11)
        self.assertNotIn("prepare", state)
        self.assertNotIn("prepare_until", state)
        G.publish_guard_state(self.guard, state)
        cancel = dict(state, drive_action="cancel_prepare", cancel_attempt_id="att-1", next_gen=4)
        self.assertFalse(G.update_control(self.guard, cancel, 12))
        state.update(cleaned=True, guard_state="idle", compute_state="ended")
        G.publish_guard_state(self.guard, state)
        self.assertTrue(G.update_control(self.guard, dict(state, prepare="att-2", next_gen=4), 20))

    def test_hot_skip_and_stop(self):
        state = dict(instance_id="vm", vm_launch_op_id="launch", lease_gen=2, lease_id="prev", attempt_id="att-0",
                     cleaned=True, guard_state="idle", compute_state="ended")
        G.publish_guard_state(self.guard, state)
        self.host.state.note_managed_session(self.name, dict(launch_op_id="launch", instance_id="vm"))
        self.job.update(pull=False, previous_gen=2, lease_gen=3)
        self.launch()
        self.end(143)
        self.assertEqual(self.actions, ["prepare", "push_out"])

    def test_success_and_stale_identity(self):
        self.launch()
        self.job["lease_id"] = "old"
        self.step()
        self.assertEqual(self.actions, ["prepare"])
        self.job["lease_id"] = "lease"
        self.end(0)

    def test_runtime_environment(self):
        from labmon.worker import osutil
        env = osutil.parse_dotenv(DP.queue_env("/tmp/work"))
        self.assertEqual(env["PIP_CACHE_DIR"], "/tmp/labmon/pip-cache")
        self.assertEqual(env["QUEUE_LOGS"], "/tmp/work/.logs")
        self.assertEqual(env["QUEUE_STATE"], "/tmp/work/.state")
        from labmon import labmon_agent
        agent = object.__new__(G.guarded_class(labmon_agent.EphemeralAgent, self.guard))
        G.publish_guard_state(self.guard, dict(sync_mode="off", attempt_id="off"))
        self.assertTrue(agent._wait_drive_sync_converged("off", strict_aid=True)[0])

    def test_checkpoint_restore(self):
        self.launch()
        (self.ckpt / ".sync_token").write_bytes(b"one")
        (self.ckpt / "data").write_bytes(b"123")
        self.step()
        state = G.read_guard_state(self.guard)
        state.update(lease_gen=2, guard_state="idle", cleaned=True, compute_state="ended")
        G.publish_guard_state(self.guard, state)
        self.job.update(attempt_id="att-2", lease_id="new", drive_stage="preparing", previous_gen=2, lease_gen=3)
        self.launch()
        self.assertEqual((self.ckpt / "data").read_bytes(), b"123")
        self.step()
        self.assertEqual(self.actions, ["prepare", "push_ckpt", "prepare"])

    def test_mismatched_checkpoint_partition(self):
        def wrong_job(action, cfg, **kwargs):
            cfg["ckpt_remote_spec"] = DS.remote_ckpt_dir(cfg["remote_spec"], cfg["job_id"]+1)
            return self.remote(action, cfg, **kwargs)

        with patch.object(CD, "run_remote_drive_action", wrong_job), self.assertRaises(DS.DriveSyncError) as err:
            self.step()
        self.assertEqual(err.exception.kind, "fence")
        self.assertFalse((self.root/"leases").exists())

    def test_auto_purge_preserves_legacy_direct_weights(self):
        self.job["job_id"] = 18
        slot = self.drive.add_folder(self.drive.add_folder(self.folder, "checkpoints"), "18")
        self.drive.add_file(slot, "weights", b"old")
        self.launch()
        (self.ckpt/".sync_token").write_bytes(b"new")
        (self.ckpt/".purge_remote").touch()
        self.step()
        self.assertFalse((self.ckpt/".purge_remote").exists())
        self.assertEqual([f["data"] for f in self.drive.children_named(slot, "weights")], [b"old"])

    def test_unpartitioned_checkpoint_requires_explicit_pull(self):
        legacy = self.root/"legacy"
        legacy.mkdir()
        (legacy/"weights").write_bytes(b"old")
        (legacy/".sync_token").write_bytes(b"legacy")
        client = DS.DriveV3Client("tok-valid-1", self.home, opener=self.provider._opener, strict_paths=True)
        spec = "projects/proj/checkpoints"
        DS.action_push_ckpt(client, dict(ckpt_remote_spec=spec, ckpt_src_dir=str(legacy)))
        self.launch()
        self.assertFalse((self.ckpt/"weights").exists())
        (self.ckpt/"weights").write_bytes(b"new")
        (self.ckpt/".sync_token").write_bytes(b"new")
        self.step()
        restored = self.root/"manual"
        DS.action_pull(client, dict(ckpt_remote_spec=spec, ckpt_dest_dir=str(restored)))
        self.assertEqual((restored/"weights").read_bytes(), b"old")

    def test_parallel_checkpoint_delivery_and_retry(self):
        self.launch()
        first = G.read_guard_state(self.guard)
        first.update(workspace_protocol=1, guard_state="active", board_seen=1, guard_version=1,
                     host_id="host", worker_home="worker")
        G.publish_guard_state(self.guard, first)
        a = self.job
        b = dict(a, job_id=18, attempt_id="att-b", previous_gen=1, append_slot=True, lease_gen=2, drive_stage="preparing")

        def transfer(job, action):
            current = dict(job, deadline=time.monotonic()+60)
            self.engine.current[self.name] = current
            return self.engine._transfer(current, action)

        def push(job, data):
            ckpt = self.root/"leases"/job["attempt_id"]/"ckpt"
            (ckpt/"weights").write_bytes(data)
            (ckpt/".sync_token").write_bytes(data)
            self.assertEqual(transfer(job, "push_ckpt")["token"], data.decode())

        push(a, b"a1")
        self.job = b
        self.step()
        lease_b = self.root/"leases"/b["attempt_id"]
        self.assertFalse((lease_b/"work/src").exists())
        self.assertFalse((lease_b/"ckpt/weights").exists())
        b["drive_stage"] = "running"
        slots = {a["attempt_id"]: dict(first), b["attempt_id"]: dict(b, sync_mode="auto", compute_state="running")}
        G.publish_guard_state(self.guard, dict(first, slot_states=slots))
        push(b, b"b1")
        (self.ckpt/".purge_remote").touch()
        push(a, b"a2")
        self.assertFalse((self.ckpt/".purge_remote").exists())
        push(b, b"b2")
        for job in (a, b):
            lease = self.root/"leases"/job["attempt_id"]
            (lease/"work/.logs").mkdir()
            (lease/"work/.logs/train.log").write_bytes(b"done")
            slots[job["attempt_id"]]["compute_state"] = "ended"
            G.publish_guard_state(self.guard, dict(first, slot_states=slots))
            self.assertTrue(transfer(job, "push_out")["final_ok"])
        for job, data in ((b, b"b2"), (a, b"a2")):
            retry = dict(a, job_id=job["job_id"], instance_id="new", attempt_id=job["attempt_id"]+"-retry",
                         drive_stage="preparing")
            self.assertEqual(transfer(retry, "prepare")["token"], data.decode())
            self.assertEqual((self.root/"leases"/retry["attempt_id"]/"ckpt/weights").read_bytes(), data)

    def test_idle_fleet_does_not_scan(self):
        self.launch()
        jobs = [dict(self.job, session_name=f"card-{i}", instance_id=f"vm-{i}") for i in range(16)]
        def inspect(name, local, **kw):
            job = jobs[int(name.split("-")[-1])]
            return dict(job, compute_state="running", sync_mode="auto", observed_token="same", committed_token="same")
        self.host._vm_status = inspect
        with patch("os.walk", side_effect=AssertionError("未变化不得扫描断点目录")):
            for job in jobs:
                self.engine.step(job)
        self.assertEqual(self.actions, ["prepare"])

    def test_no_parallel_writer(self):
        import fcntl
        with (self.root / "drive-vm.lock").open("a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(DS.DriveSyncError) as err:
                self.step()
            self.assertEqual(err.exception.kind, "busy")
        self.assertFalse(self.engine.receipts())

    def test_wrong_member(self):
        self.job["folder_id"] = self.drive.add_folder(self.host.sharing.users_id, "other")
        with self.assertRaises(DS.DriveSyncError):
            self.step()
        self.assertFalse((self.root / "leases").exists())

    def test_confirmed_monotonic_across_lease_cleanup_race(self):
        from labmon import labmon_agent
        self.launch()
        self.end(0)
        st0 = G.read_guard_state(self.guard)
        st0.update(host_id="demo", worker_home=str(self.root / "agent/labmon"))
        G.publish_guard_state(self.guard, st0)
        cls = G.guarded_class(labmon_agent.EphemeralAgent, self.guard)
        ag = cls(urls=["https://board.invalid"], project="proj", host_id="demo", token="", agent_token="合成",
                 instance_id="vm", colab_pool="colab:alpha", lease_id="lease", attempt_id="att-1", lease_gen=1,
                 worker_dir=str(self.root / "agent"), worker_home=str(self.root / "agent/labmon"),
                 leases_root=str(self.root / "leases"), ckpt_dir=str(self.ckpt), mono_clock=lambda: 100.0, started_at=1.0)
        ag._lease_stage = "exited"
        ag._active_lease = dict(lease_id="lease", attempt_id="att-1", lease_gen=1, project="proj")
        self.enterContext(patch.dict(sys.modules, labmon_agent=labmon_agent))
        self.assertEqual(ag._wait_drive_sync_converged("att-1", strict_aid=True), (True, ""))
        self.assertEqual(G.read_guard_state(self.guard)["result_state"], "confirmed")
        # 复现 P0 竞态：先删 .sync_state.json，再在 cleaned=True 写入前后并发跑看门狗巡检与迟到控制
        for fn in (".sync_state.json", ".sync_token"):
            (self.ckpt / fn).unlink(missing_ok=True)
        for t in (105.0, 300.0):
            self.assertFalse(G.claim_release(self.guard, G.identity(G.read_guard_state(self.guard)), now_mono=t))
            cur = G.read_guard_state(self.guard)
            self.assertEqual((cur["result_state"], cur["drive_stage"], cur["guard_state"]), ("confirmed", "confirmed", "idle"))
        self.assertFalse(G.update_control(self.guard, dict(G.read_guard_state(self.guard), drive_action="failed"), 305.0))
        # 验证 _cleanup_lease_dir 在真正删除目录前已持锁原子持久化 cleaned=True 与 result_state="confirmed"
        seen_before_rm = {}
        orig_rm = labmon_agent.EphemeralAgent._cleanup_lease_dir
        def _probe_rm(agent_self, ldir, work_dir=None):
            seen_before_rm.update(G.read_guard_state(self.guard))
            return orig_rm(agent_self, ldir, work_dir=work_dir)
        with patch.object(labmon_agent.EphemeralAgent, "_cleanup_lease_dir", _probe_rm):
            self.assertEqual(ag._cleanup_lease_dir(str(self.lease), work_dir=str(self.lease / "work"), expected=("vm", "att-1", "lease", 1)), (True, ""))
        self.assertTrue(seen_before_rm.get("cleaned"))
        self.assertEqual(seen_before_rm.get("result_state"), "confirmed")
        self.assertFalse(G.claim_release(self.guard, G.identity(G.read_guard_state(self.guard)), now_mono=310.0))
        self.assertEqual(G.read_guard_state(self.guard)["result_state"], "confirmed")
        # 仅在绑定新租约时重置 result_state
        st_new = G.read_guard_state(self.guard)
        G._bind(st_new, dict(self.job, attempt_id="att-2", lease_id="lease-2", lease_gen=2, ckpt_dir=str(self.ckpt)), 320.0)
        self.assertEqual(st_new["result_state"], "unknown")

    def test_guarded_unconfirmed_blocks_early_exit(self):
        from labmon import labmon_agent
        self.launch()
        cls = G.guarded_class(labmon_agent.EphemeralAgent, self.guard)
        now = [500.0]
        ag = cls(urls=["https://board.invalid"], project="proj", host_id="demo", token="", agent_token="合成",
                 instance_id="vm", colab_pool="colab:alpha", lease_id="lease", attempt_id="att-1", lease_gen=1,
                 worker_dir=str(self.root / "agent"), worker_home=str(self.root / "agent/labmon"),
                 leases_root=str(self.root / "leases"), ckpt_dir=str(self.ckpt), idle_release_s=60.0,
                 mono_clock=lambda: now[0], started_at=1.0)
        st = G.read_guard_state(self.guard)
        st.update(host_id="demo", worker_home=str(self.root / "agent/labmon"),
                  compute_state="ended", result_state="pending", guard_state="rescuing", rescue_started=100.0)
        G.publish_guard_state(self.guard, st)
        self.enterContext(patch.dict(sys.modules, labmon_agent=labmon_agent))
        ag._last_lease_identity = dict(lease_id="lease", attempt_id="att-1", lease_gen=1, project="proj")
        for seconds in (600, 86400):
            ag._on_sync_response(dict(idle_release_s=seconds, idle_elapsed_s=120))
            self.assertEqual(ag.idle_release_s, seconds)
            vm = G.read_guard_state(self.guard)
            self.assertEqual((vm["idle_release_s"], vm["idle_since"]), (seconds, now[0]-120))
        now[0] += 1
        ag._on_poll_response({})
        self.assertEqual(G.read_guard_state(self.guard)["board_seen"], now[0])
        # 1) 未确认/抢救期间不得被 idle_deadline 或 release_confirm_deadline 提前切 releasing / 退出，且拒删目录
        ag._warm_state, ag._idle_deadline, ag._release_confirm_deadline = "warm_idle", 100.0, 200.0
        self.assertFalse(ag._check_pool_deadlines())
        self.assertEqual(ag._warm_state, "warm_idle")
        self.assertFalse(ag._cleanup_lease_dir(str(self.lease), work_dir=str(self.lease / "work"), expected=("vm", "att-1", "lease", 1))[0])
        self.assertTrue(self.lease.is_dir())
        # 2) _build_ephemeral_meta 在未确认态不得把 guard_state="rescuing" 覆写回 "idle"
        ag._lease_stage = "cleaned"
        pl = ag._build_ephemeral_meta()["pool_lease"]
        self.assertEqual(pl["guard_state"], "rescuing")
        self.assertEqual(G.read_guard_state(self.guard)["guard_state"], "rescuing")
        # 3) busy 态任务超时不受影响
        ag._warm_state, ag._task_deadline, ag._release_confirm_deadline = "busy", 100.0, None
        ag._active_lease = dict(lease_id="lease", attempt_id="att-1", lease_gen=1, project="proj")
        # 只验收截止触发真实入队，隔离异步执行器，避免它覆盖下一场景的空闲态。
        with patch.object(ag, "_ensure_lease_executor"):
            self.assertFalse(ag._check_pool_deadlines())
        self.assertEqual(ag._lease_q[-1][0], "pool_lease_reset")
        self.assertTrue(ag._lease_q[-1][1]["autonomous_timeout"])
        self.assertEqual(ag._warm_state, "resetting")
        # 4) 确认交付后仍由看板裁决空闲释放
        st = G.read_guard_state(self.guard)
        st.update(result_state="confirmed", guard_state="idle")
        G.publish_guard_state(self.guard, st)
        ag._warm_state, ag._idle_deadline, ag._release_confirm_deadline = "warm_idle", 100.0, None
        ag._managed_release = True
        self.assertFalse(ag._check_pool_deadlines())
        self.assertEqual(ag._warm_state, "warm_idle")
        ag.stop()
        with ag._lease_cv:
            ag._lease_cv.notify_all()

    def test_three_sources_resume_only_the_bound_transfer(self):
        for i, name in enumerate((model.managed_session_prefix("alpha") + "demo", "manual", model.web_session_key("ep-2"))):
            with self.subTest(name=name):
                ep = f"ep-{i}"
                job = dict(self.job, session_name=name, adopted=i != 0, attach_by="endpoint" if i == 2 else "name",
                           endpoint=ep, drive_stage="running", origin_op_id=None if i else "create")
                self.host.state.note_managed_session(name, dict(job, launch_op_id="launch"))
                self.restart()
                self.host.reconciled = True
                self.engine.active.add(name)
                live = [dict(name="?", endpoint=ep), dict(name="?", endpoint="external")]
                self.engine.reconcile([job], live)
                self.assertEqual(set(self.engine.current), {name})
                if i != 2:
                    self.assertEqual(self.host._recovered_endpoints[name], ep)
                for bad in (dict(job, endpoint="external"), dict(job, pool_id="colab:other"),
                            dict(job, instance_id="other"), dict(job, vm_launch_op_id="old")):
                    self.engine.reconcile([bad], live)
                    self.assertFalse(self.engine.current)
                for conflict in ([dict(name=name, endpoint="changed")], live + [dict(name="copy", endpoint=ep)],
                                 [dict(live[0], instance_id="other")]):
                    self.engine.reconcile([job], conflict)
                    self.assertFalse(self.engine.current)

    def test_auto_sync_recovers_managed_endpoint(self):
        from labmon import colab_cli as cli
        name = "labmon-pool-alpha-demo"
        job = dict(self.job, session_name=name, adopted=False, endpoint="synthetic", deadline=time.monotonic() + 120)
        self.host.state.note_managed_session(name, dict(endpoint="synthetic", origin_op_id="new", adopted=False))
        self.host.reconciled = True
        self.engine.current[name] = job
        live = [dict(name="?", endpoint="synthetic")]
        self.assertFalse(self.host._verify_reclaimed_via_sessions(name, "synthetic", sessions=live))
        with patch.object(cli, "endpoint_runner") as route, patch.object(CD, "run_remote_drive_action", return_value={}) as run:
            self.engine._transfer(job, "prepare")
        route.assert_called_once_with(self.host.runner, "synthetic")
        self.assertIs(run.call_args.kwargs["runner"], route.return_value)

    def test_auto_sync_transfer_passthrough_colab_auth(self):
        from labmon.colab_auto_sync import AutoSync
        host = SimpleNamespace(
            colab_bin="colab", colab_config="/c.json", colab_auth="adc", pool_id="colab:alpha",
            runner=None, stop_ev=SimpleNamespace(is_set=lambda: False), reconciled=True,
            sharing=SimpleNamespace(runtime=(self.provider, dict(pool_root="labmon_pool", quota_project="",
                                    users_id=self.host.sharing.users_id, root_folder_id=self.host.sharing.folder_id,
                                    identity="id")), report={}),
        )
        engine = AutoSync(host)
        self.addCleanup(engine.pool.shutdown)
        job = dict(self.job, deadline=time.monotonic() + 120, drive_stage="preparing")
        engine.current[self.name] = job
        with patch.object(DS.DriveV3Client, "_request_json", return_value={"user": {"permissionId": "id"}}), \
                patch.object(CD, "drive_identity", return_value="id"), \
                patch.object(CD, "run_remote_drive_action", return_value={"ok": True}) as m_run:
            engine._transfer(job, "prepare")
        self.assertEqual(m_run.call_args.kwargs["colab_auth"], "adc")


class WebRelaunch(MediumTest):
    """网页收编卡换代时，供给端仍只认识上一代。"""
    pid, proj, name, now = PoolFlow.pid, PoolFlow.proj, PoolFlow.name, PoolFlow.now
    transaction = PoolFlow.transaction
    reserve = PoolFlow.reserve
    saved_card = PoolFlow.saved_card

    def setUp(self):
        from labmon import ephemeral
        PoolFlow.setup_pool(self)
        key = model.web_session_key("test")
        def adopt(conn, grab, card):
            grab["warm_cards"][key] = grab["warm_cards"].pop(self.name)
            card.update(session_name=key, adopted=True, attach_by="endpoint")
            grab["adopted_sessions"][key] = dict(grab["adopted_sessions"].pop(self.name),
                                                  session_name=key, attach_by="endpoint", endpoint="test")
        self.transaction(adopt)
        self.name = key
        ephemeral.save_json(ephemeral._file(self.rec["host_id"]), dict(self.rec, state="down"))
        self.idle = dict(name="?", endpoint="test", accel="A100", high_mem=True, host_id=self.rec["host_id"],
                         instance_id=self.rec["instance_id"], adopted=True, local_busy=False, guard_state="")
        self.beat()

    def beat(self, *receipts, **fields):
        self.now += 1
        body = dict(self.hb, sessions=[dict(self.idle, **fields)], sample_id=str(self.now), observed_at=self.now,
                    reconciled=True, sessions_complete=True, sync_receipts=list(receipts))
        return CLP.handle_provider_heartbeat(self.pid, body, provider_id="p1", t=self.now)

    def test_busy_before_reservation(self):
        self.beat(local_busy=True)
        CLP.colab_grab_tick(self.pid, t=self.now)
        self.assertEqual(self.saved_card()["instance_id"], self.idle["instance_id"])
        self.assertFalse(self.saved_card().get("pending_job"))

    def test_stale_ready_dispatch(self):
        self.transaction(lambda conn, grab, card: card.update(warm_agent_ready=True, agent_launched=True))
        CLP.colab_grab_tick(self.pid, t=self.now)
        card = self.saved_card()
        self.assertEqual((card["state"], card.get("drive_stage")), ("launching", "preparing"))
        self.assertFalse(card["warm_agent_ready"])
        self.assertFalse(card.get("agent_launched"))
        self.assertNotEqual(card["instance_id"], self.idle["instance_id"])
        self.assertTrue(self.beat()["sync_assignments"])

    def test_stale_ready_without_agent_record(self):
        from labmon import ephemeral
        ephemeral._file(self.rec["host_id"]).unlink()
        self.transaction(lambda conn, grab, card: card.update(warm_agent_ready=True))
        CLP.colab_grab_tick(self.pid, t=self.now)
        self.assertEqual(self.saved_card()["state"], "launching")
        self.assertTrue(self.beat()["sync_assignments"])

    def test_offline_hold_waits_for_idle_proof(self):
        self.transaction(lambda conn, grab, card: card.update(state="reconcile_hold", hold_from="agent_offline",
                                                             warm_agent_ready=True, agent_launched=True))
        for change in (dict(local_busy=True), dict(attempt_id="busy"), dict(guard_state="active")):
            self.beat(**change)
            CLP.colab_grab_tick(self.pid, t=self.now)
            self.assertEqual(self.saved_card()["state"], "reconcile_hold")
        self.beat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        self.assertEqual(self.saved_card()["state"], "launching")
        self.assertFalse(self.saved_card()["warm_agent_ready"])

    def test_recovery_handoff_timeout_keeps_card_until_dispatch(self):
        from labmon.colab_pool import recovery
        self.transaction(lambda conn, grab, card: card.update(recovery_keep=True, idle_since=self.now,
                                                             agent_launched=True, warm_agent_ready=True))
        CLP.colab_grab_tick(self.pid, t=self.now)
        card = self.saved_card()
        self.assertEqual(card["state"], "warm_idle")
        self.assertFalse(card["warm_agent_ready"])
        self.assertIsNone(guard.release_permit(card, {}, self.now, manual=True))
        self.now += recovery.RECOVERY_TTL
        self.beat()
        CLP.colab_grab_tick(self.pid, t=self.now)
        self.assertEqual(self.saved_card()["state"], "launching")
        self.assertTrue(self.saved_card()["recovery_keep"])
        self.assertTrue(self.beat()["sync_assignments"])

    def test_cancel_unclaimed_launch_restores_predecessor(self):
        self.reserve(hot=False)
        job, = self.beat()["sync_assignments"]
        self.beat(dict(job, state="invalid_input"))
        self.transaction(lambda conn, grab, card: sync.cancel_preparation(conn, self.pid, card, self.now))
        card = self.saved_card()
        self.assertEqual((card["state"], card["instance_id"]), ("warm_idle", self.idle["instance_id"]))
        self.assertNotIn("prev_instance_id", card)
        self.assertTrue(self.beat()["reconcile_accepted"])
        self.reserve("clone", hot=False)
        self.assertTrue(self.beat()["sync_assignments"])

    def test_prepare_then_launch(self):
        reserved = self.reserve(hot=False)
        card = self.saved_card()
        self.assertEqual((card["state"], card["drive_stage"]), ("launching", "preparing"))
        self.assertFalse(model.session_conflict(card, self.idle))
        self.assertEqual(model.session_key(self.idle, {self.name: card}), self.name)
        reply = self.beat()
        self.assertTrue(reply["reconcile_accepted"] and reply["sync_exchange_ok"])
        status = AG.provider_status(self.pid, t=self.now)
        self.assertTrue(status["reconciled"])
        self.assertFalse(status["sessions_ambiguous"] or status["unnamed_session_count"])
        job, = reply["sync_assignments"]
        self.assertEqual(job["drive_stage"], "preparing")
        self.assertEqual(job["instance_id"], reserved["instance_id"])
        self.assertNotEqual(job["instance_id"], self.idle["instance_id"])
        self.assertEqual(job["prev_instance_id"], self.idle["instance_id"])
        self.assertTrue(self.beat(dict(job, state="ready", cwd_rel="."))["reconcile_accepted"])
        cmd, = self.transaction(lambda conn, grab, card: grab["pending_outbox"])
        self.assertEqual(cmd["op"], "launch_worker")
        self.assertEqual(cmd["payload"]["instance_id"], job["instance_id"])
        self.assertTrue(self.beat()["reconcile_accepted"])
        self.assertFalse(self.beat(local_busy=True)["reconcile_accepted"])
        self.assertFalse(AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"])
        self.assertTrue(self.beat()["reconcile_accepted"])
        launch, = AG.provider_poll(self.pid, timeout=0, t=self.now)["commands"]
        self.assertEqual(launch["op_id"], reserved["launch_op_id"])
        self.assertEqual(launch["payload"]["prev_instance_id"], self.idle["instance_id"])
        claimed = self.saved_card()
        self.assertFalse(model.session_conflict(claimed, self.idle))
        self.assertTrue(model.session_conflict(claimed, dict(self.idle, local_busy=True)))
        self.assertTrue(model.session_conflict(claimed, dict(self.idle, name=self.name)))
        self.assertTrue(model.session_conflict(dict(claimed, process_started=True), self.idle))
        self.assertTrue(self.beat(instance_id=job["instance_id"], local_busy=True)["reconcile_accepted"])

    def test_conflicting_heartbeat(self):
        self.reserve(hot=False)
        card = self.saved_card()
        for change in (dict(local_busy=True), dict(local_busy=None), dict(attempt_id="busy"), dict(guard_state="active"),
                       dict(instance_id="third"), dict(host_id="other"), dict(remote_pid=123), dict(origin_op_id="other")):
            with self.subTest(change=change):
                item = dict(self.idle, **change)
                self.assertTrue(model.session_conflict(card, item))
                self.assertEqual(model.session_key(item, {self.name: card}), "?")
                reply = self.beat(**change)
                self.assertFalse(reply["reconcile_accepted"] or reply["sync_assignments"])
        for change in (dict(state="busy"), dict(process_started=True), dict(prev_instance_id=None),
                       dict(attach_by="name"), dict(endpoint="other")):
            self.assertTrue(model.session_conflict(dict(card, **change), self.idle))
