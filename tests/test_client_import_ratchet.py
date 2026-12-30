"""在全新的解释器中验证客户端冷启动与本机运维分派。"""
import inspect
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from tests.sizes import LargeTest, SmallTest
from tests.test_arch_ratchet import SERVER_ONLY, is_server_only


def import_guard() -> str:
    """源码、离线 wheel 和安装后的解释器共用同一份禁入清单。"""
    return f"SERVER_ONLY = {sorted(SERVER_ONLY)!r}\n" + inspect.getsource(is_server_only) + """
import sys
from importlib.abc import MetaPathFinder
class BlockServer(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if is_server_only(fullname):
            raise AssertionError(fullname)

guard = BlockServer()
sys.meta_path.insert(0, guard)
"""


class ClientImportTest(LargeTest):
    def run_child(self, code):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, HOME=tmp, USERPROFILE=tmp, LABMON_STATE=tmp, LABMON_HOSTS=str(Path(tmp) / "hosts.toml"),
                       LABMON_LANG="zh-CN", LABMON_NO_NOTIFY="1", LABMON_NO_KEYCHAIN="1", LABMON_LAN="off",
                       PYTHONPATH=str(Path(__file__).resolve().parents[1]))
            result = subprocess.run([sys.executable, "-BS", "-c", import_guard() + code],
                                    cwd=tmp, env=env, text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_imports(self):
        for module in ("labmon", "labmon.client", "labmon.__main__"):
            with self.subTest(module=module):
                self.run_child(f"import {module}")

    def test_help_and_version(self):
        self.run_child("""
from labmon.__main__ import main
for cmd in ("--help", "--version", "-V", "--lang en --help", "queue --help", "pool --help"):
    try:
        rc = main(cmd.split())
    except SystemExit as exc:
        rc = exc.code
    assert rc == 0, cmd
""")

    def test_responses(self):
        self.run_child("""
import io
from contextlib import redirect_stderr
from unittest.mock import patch
from labmon import client
from labmon.__main__ import main
from labmon.reply_contract import RETRY_UNCERTAIN
from labmon.caps import caps_to_dict, host_caps
host = dict(id="h", lease_end=1800000000, borrow=dict(holder="demo"))
host["caps"] = caps_to_dict(host_caps(host, pool_map={}, fleet_servers=[]))
notice = dict(id="n", level="warn", body="合成公告")
with patch.object(client, "call") as call, redirect_stderr(io.StringIO()) as err:
    call.return_value = dict(rc=0, out="完成", err="", maintenance={"reason": "测试"}, hosts=[host], colab_pools=[dict(pool_id="colab:demo", virtual=True)], announcements=[notice])
    for cmd in ("status demo", "queue ls --project demo", "queue move --project demo --from pool:jobs.txt --to pool:a:new.txt --job a",
                "project list", "report 测试 --evidence 合成",
                "host list", "host list --json", "worker status demo", "host maint h", "escalate list --project demo", "diag bundle"):
        call.reset_mock()
        assert main(cmd.split()) == 0, cmd
        call.assert_called_once()
    assert err.getvalue().count("合成公告") == 1, err.getvalue()
    args = "queue retry h jobs.txt --project demo --job a".split()
    call.return_value = dict(ok=True, retried=["a"], out="完成")
    assert main(args) == 0
    assert call.call_args.args[1] == "/api/queue/retry"
    call.return_value["retried"] = ["b"]
    assert main(args) == 3 and RETRY_UNCERTAIN in err.getvalue()
""")

    def test_maintenance_preview(self):
        self.run_child("""
import io
from unittest.mock import patch
from labmon import client
from labmon.__main__ import main
args = "queue retry h jobs.txt --project demo --job a --root /example --as-maintainer --confirm-maintenance --admin-reason".split()
with patch.object(client, "maintenance_primary", return_value="https://board.invalid"), patch.object(
        client, "call", return_value={"ok": False}) as call, patch.object(sys, "stdin", io.StringIO()):
    assert main([*args, "故障已排除"]) == 3
    call.assert_called_once()
    assert call.call_args.args[1] == "/api/maintenance/preview"
    try:
        main([*args, "太短"])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("应拒绝过短原因")
    call.assert_called_once()
    kill = "queue kill h a --project demo --jobs jobs.txt --root /example --requeue --as-maintainer --confirm-maintenance --admin-reason".split()
    assert main([*kill, "主机需要维护"]) == 3
    assert call.call_args.args[1] == "/api/maintenance/preview"
    assert call.call_args.args[2]["action"] == "kill" and call.call_args.args[2]["requeue"] is True
""")

    def test_project_conflict(self):
        self.run_child("""
import io
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch
from labmon import client
from labmon.__main__ import main
p = Path("monitor.toml")
original = 'id = "demo"'
p.write_text(original, encoding="utf-8")
with patch.object(client, "call") as call, redirect_stderr(io.StringIO()) as err:
    call.side_effect = client.Failed(412, "版本冲突", {"ver": "other"})
    assert main(["project", "push"]) == 3 and "版本冲突" in err.getvalue()
    call.side_effect = None
    call.return_value = dict(text="changed", ver="bad")
    assert main(["project", "pull"]) == 3 and "版本不符" in err.getvalue()
    assert [c.args[:2] for c in call.call_args_list] == [(m, "/api/project/demo/config") for m in ("PUT", "GET")]
    assert p.read_text(encoding="utf-8") == original
""")

    def test_operations(self):
        self.run_child("""
from importlib.util import spec_from_loader
from unittest.mock import Mock
from labmon.__main__ import main

class Stub(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == selected or (fullname == "labmon.platform" and selected == "labmon.fleetview"):
            return spec_from_loader(fullname, self)

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        if module.__name__ == "labmon.platform":
            module.PlatformError = Exception
            return
        setattr(module, method, action)
        if method == "status":
            module.restart = module.stop = Mock()
        if method == "listing":
            module.local_ok = Mock()
            module.SCOPES = {}

sys.meta_path.insert(0, Stub())
for cmd, name, method, args, kw in (
    ("serve --port 8080 --interval 60 --public-port 8081", "serve", "serve", (8080, 60, 8081), {}),
    ("service status", "service", "status", (), {}),
    ("backup list", "backup", "cli", (["list"],), {}),
    ("server lease --release", "lease", "cli", (["--release"],), {}),
    ("fleet status h", "fleetview", "show", ("h",), {"probe": False}),
    ("user list", "users", "listing", (), {}),
):
    selected = "labmon." + name
    assert selected not in sys.modules
    action = Mock(return_value={"users": []} if name == "users" else 2)
    assert main(cmd.split()) == (0 if name == "users" else 2), cmd
    action.assert_called_once_with(*args, **kw)
    assert selected in sys.modules
""")


class ContractIdentityTest(SmallTest):
    def test_exports(self):
        from labmon import announcements, api, caps, cli_contract, cli_format, cli_notice, link
        from labmon import project_contract, projects, queuectl, reply_contract, waits
        from labmon import diag, escalate, hostmaint, maintenance, users
        self.assertIs(diag.SECTIONS, cli_contract.DIAG_SECTIONS)
        self.assertIs(hostmaint.ACTIONS, cli_contract.HOST_MAINT_ACTIONS)
        self.assertIs(escalate.REASONS, cli_contract.ESCALATE_REASONS)
        self.assertIs(escalate.HOLDINGS, cli_contract.ESCALATE_HOLDINGS)
        self.assertIs(maintenance.ID, cli_contract.MAINTENANCE_ID)
        self.assertIs(maintenance.validate_reason, cli_contract.validate_reason)
        self.assertIs(users.Denied, cli_contract.Denied)
        for old, new, names in (
            (projects, project_contract, "Refused ver_of ProjectFiles RemoteConfig PushResult"),
            (link, reply_contract, "RETRY_UNCERTAIN unique_reply_fields valid_retry_success _valid_retry_identity"),
            (announcements, cli_notice, "hint LEVELS"),
            (queuectl, cli_contract, "parse_queue_target"),
            (api, cli_format, "disp_width pad_cell render_table filter_available_colab_pools is_colab_pool_available"),
            (api, caps, "lease_text borrow_text"),
            (api, cli_contract, "OVR WORKER_ACTS"),
            (waits, cli_contract, "JOB_BAD_RC HOLD_MAX"),
        ):
            for name in names.split():
                self.assertIs(getattr(old, name), getattr(new, name))
