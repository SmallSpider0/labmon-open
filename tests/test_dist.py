"""看板客户端分发与安装的离线测试。"""
import errno
import io
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PureWindowsPath
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import no_git_env, skip_on_windows  # noqa: E402
from tests.sizes import LargeTest, MediumTest, SmallTest, check_requires  # noqa: E402
from labmon import dist  # noqa: E402


SKILL_MD = """---
name: lab-experiments
---
# 实验
## 红线
不扫盘。
## 跑和盯
挂 wait。
```sh
# 不是标题
```
"""


class UpdateTempTest(SmallTest):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                                     XDG_DATA_HOME=str(self.home), LABMON_LANG="zh-CN"))
        self.root = self.home / "labmon"
        self.commit = "a" * 40
        self.name = "labmon-0.1.0+gaaaaaaa-py3-none-any.whl"

    def test_default_temp_does_not_retry_body(self):
        with patch.object(tempfile, "tempdir", str(self.home)), self.assertRaisesRegex(OSError, "probe"):
            with dist.update_temp_dir() as tmp:
                self.assertEqual(tmp.parent, self.home)
                raise OSError("probe")
        self.assertFalse(tmp.exists())
        self.assertFalse(self.root.exists())

    def test_win_access_denied_and_cleanup(self):
        denied = PermissionError(errno.EACCES, "[WinError 5]")
        denied.winerror = 5
        make = tempfile.TemporaryDirectory

        def create(**kwargs):
            if "dir" not in kwargs:
                raise denied
            return make(**kwargs)

        with patch.object(tempfile, "TemporaryDirectory", create), dist.update_temp_dir() as tmp:
            self.assertEqual(tmp.parent, self.root / ".tmp")
            (tmp / "probe").touch()
        self.assertFalse(tmp.exists())

    def test_bootstrap_child_temp(self):
        blocked = self.home / "blocked"
        blocked.touch()
        calls = []

        def run(args, *, env, **kwargs):
            tmp = Path(env["TEMP"])
            self.assertEqual({env[k] for k in ("TMP", "TEMP", "TMPDIR")}, {str(tmp)})
            self.assertEqual(tmp.parent, self.root / ".tmp")
            (tmp / args[2]).touch()
            calls.append(args[2])
            if args[2] == "pip":
                self.assertEqual(Path(args[-1]).read_bytes(), b"wheel")
                raise subprocess.CalledProcessError(1, args)

        with (patch.object(tempfile, "tempdir", str(blocked)),
              patch.object(dist, "wheel", return_value=(self.name, b"wheel", self.commit)),
              patch.object(subprocess, "run", run), self.assertRaises(subprocess.CalledProcessError)):
            dist.bootstrap_install(self.commit)
        self.assertEqual(calls, ["venv", "pip"])
        self.assertEqual(list((self.root / ".tmp").iterdir()), [])

    def test_unwritable_data_root(self):
        from labmon import client
        self.root.touch()
        with (patch.object(tempfile, "tempdir", str(self.root)),
              self.assertRaisesRegex(dist.Unavailable, "XDG_DATA_HOME.*非受限终端.*labmon update")):
            with dist.update_temp_dir():
                self.fail("不应切换安装根目录")
        with (patch.dict(os.environ, LABMON_LANG="en"),
              patch.object(client, "_download_wheel", return_value=(self.name, b"wheel", self.commit)),
              patch.object(dist, "version", return_value="dev"),
              self.assertRaisesRegex(dist.Unavailable, "XDG_DATA_HOME.*unrestricted terminal")):
            client.install_update()


class GitEnvTest(LargeTest):
    def test_setup_ignores_inherited_git_env(self):
        """带着 GIT_DIR、GIT_WORK_TREE 跑整套测试（在 worktree 里 export 过）：建临时仓库的 git 不能改到那个仓库。诱饵是临时仓库，不拿真仓库试。"""
        with tempfile.TemporaryDirectory() as td:
            decoy = Path(td) / "decoy"
            decoy.mkdir()
            clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            git = lambda *a: subprocess.run(["git", "-C", str(decoy), "-c", "user.name=d", "-c", "user.email=d@x", *a],  # noqa: E731
                                            env=clean, capture_output=True, text=True, check=True).stdout.strip()
            git("init", "-q", "-b", "main")
            (decoy / "a.txt").write_text("诱饵\n")
            git("add", ".")
            git("commit", "-qm", "诱饵")
            (decoy / "untracked.txt").write_text("没跟踪\n")
            before = ((decoy / ".git/config").read_text(), git("rev-parse", "HEAD"), git("status", "--porcelain"))
            case = ClientDistTest("test_client_status_uses_history")
            with patch.dict(os.environ, {"GIT_DIR": str(decoy / ".git"), "GIT_WORK_TREE": str(decoy)}):
                try:
                    case.setUp()
                    log = subprocess.run(["git", "-C", str(case.repo), "log", "--format=%s"], env=clean, capture_output=True, text=True).stdout
                    self.assertEqual(log.strip(), "初版")
                finally:
                    case.doCleanups()
            self.assertEqual(before, ((decoy / ".git/config").read_text(), git("rev-parse", "HEAD"), git("status", "--porcelain")))

    def test_setup_class_ignores_inherited_git_env(self):
        """带着 GIT_DIR、GIT_WORK_TREE 执行 ClientDistTest.setUpClass() 同样不能失败或污染外部仓库（#969 复审回归）。"""
        with tempfile.TemporaryDirectory() as td:
            decoy = Path(td) / "decoy"
            decoy.mkdir()
            clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            git = lambda *a: subprocess.run(["git", "-C", str(decoy), "-c", "user.name=d", "-c", "user.email=d@x", *a],  # noqa: E731
                                            env=clean, capture_output=True, text=True, check=True).stdout.strip()
            git("init", "-q", "-b", "main")
            (decoy / "a.txt").write_text("诱饵\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-qm", "诱饵")
            before = ((decoy / ".git/config").read_text(encoding="utf-8"), git("rev-parse", "HEAD"), git("status", "--porcelain"))
            saved = (
                ClientDistTest._tpl_tmp, ClientDistTest._tpl_root, ClientDistTest._tpl_repo,
                ClientDistTest._tpl_commit, ClientDistTest._tpl_certs, ClientDistTest._tpl_venv,
            )
            ClientDistTest._tpl_tmp = ClientDistTest._tpl_root = ClientDistTest._tpl_repo = None
            ClientDistTest._tpl_commit = ClientDistTest._tpl_certs = ClientDistTest._tpl_venv = None
            try:
                with patch.dict(os.environ, {"GIT_DIR": str(decoy / ".git"), "GIT_WORK_TREE": str(decoy)}):
                    with patch.object(dist, "install_wheel") as m_inst:
                        ClientDistTest.setUpClass()
                        try:
                            self.assertTrue(ClientDistTest._tpl_commit)
                            m_inst.assert_called_once()
                            log = subprocess.run(["git", "-C", str(ClientDistTest._tpl_repo), "log", "--format=%s"],
                                                 env=clean, capture_output=True, text=True, check=True).stdout
                            self.assertEqual(log.strip(), "初版")
                        finally:
                            ClientDistTest.tearDownClass()
            finally:
                (
                    ClientDistTest._tpl_tmp, ClientDistTest._tpl_root, ClientDistTest._tpl_repo,
                    ClientDistTest._tpl_commit, ClientDistTest._tpl_certs, ClientDistTest._tpl_venv,
                ) = saved
            self.assertEqual(before, ((decoy / ".git/config").read_text(encoding="utf-8"), git("rev-parse", "HEAD"), git("status", "--porcelain")))


class WorkerBundleTest(MediumTest):
    def test_worker_zipapp_excludes_scripts(self):
        from labmon import workerctl
        with zipfile.ZipFile(io.BytesIO(workerctl.worker_zipapp_bytes())) as archive:
            self.assertEqual([p for p in archive.namelist() if p.endswith(".js")], [])
            expected = {"__main__.py", "labmon_worker.py", "probe.py", "labmon_agent.py", "ka.sh"}
            expected.update("worker/" + p.name for p in (workerctl.HERE / "worker").glob("*.py"))
            self.assertCountEqual(archive.namelist(), expected)


class ClientDistTest(LargeTest):
    _tpl_tmp: tempfile.TemporaryDirectory | None = None
    _tpl_root: Path | None = None
    _tpl_repo: Path | None = None
    _tpl_commit: str | None = None
    _tpl_certs: Path | None = None
    _tpl_venv: Path | None = None

    @classmethod
    def _build_repo_at(cls, repo: Path) -> str:
        repo.mkdir(parents=True, exist_ok=True)
        package = repo / "labmon"
        package.mkdir()
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        def git(*args: str) -> str:
            return subprocess.check_output(["git", "-C", str(repo), *args], env=clean_env, text=True).strip()
        git("init", "-q", "-b", "main")
        git("config", "user.name", "测试")
        git("config", "user.email", "test@example.invalid")
        (repo / "pyproject.toml").write_text('[project]\nversion = "0.1.0"\n', encoding="utf-8")
        source = dist.HERE
        for p in (*source.glob("*.py"), *source.glob("*.html"), *source.glob("*.js"), *source.glob("*.css")):
            shutil.copy(p, package / p.name)
        shutil.copytree(source / "domain", package / "domain", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(source / "worker", package / "worker", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(source / "colab_pool", package / "colab_pool", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(source / "locales", package / "locales")
        shutil.copytree(source / "types", package / "types")
        shutil.copytree(source / "overview_js", package / "overview_js")
        shutil.copytree(source / "page_js", package / "page_js")
        skill = repo / "skills/lab-experiments"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
        (repo / "docs/sub").mkdir(parents=True)
        (repo / "docs/api.md").write_text("# 接口\n", encoding="utf-8")
        (repo / "docs/intro.html").write_text("<p>页面</p>", encoding="utf-8")
        (repo / "docs/sub/deep.md").write_text("# 子目录\n", encoding="utf-8")
        (repo / "README.en.md").write_text("# Guide", encoding="utf-8")
        (repo / "docs/onboarding.en.md").write_text("# Setup", encoding="utf-8")
        (repo / "README.md").write_text("# labmon\n", encoding="utf-8")
        (repo / "examples").mkdir()
        (repo / "examples/monitor.toml").write_text('title = "例子"\n', encoding="utf-8")
        (repo / "skills/other").mkdir()
        (repo / "skills/other/SKILL.md").write_text("别的 skill\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-qm", "初版")
        return git("rev-parse", "HEAD")

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        with patch.dict(os.environ, clean_env, clear=True):
            cls._tpl_tmp = tempfile.TemporaryDirectory()
            cls._tpl_root = Path(cls._tpl_tmp.name).resolve()
            cls._tpl_repo = cls._tpl_root / "repo"
            cls._tpl_commit = cls._build_repo_at(cls._tpl_repo)
            # 预建一次性只读 CA/TLS 证书夹具与单份初始 venv 夹具，供不修改它们的用例安全复用
            if shutil.which("openssl"):
                certs = cls._tpl_root / "certs"
                certs.mkdir()
                def openssl(*args: str) -> None:
                    subprocess.run(["openssl", *args], cwd=certs, check=True, capture_output=True)
                for ca in ("ca", "other"):
                    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-subj", f"/CN={ca}", "-keyout", f"{ca}.key", "-out", f"{ca}.crt",
                            "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                            "-addext", "subjectKeyIdentifier=hash")
                openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
                        "-keyout", "board.key", "-out", "board.csr")
                (certs / "board.ext").write_text(
                    "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
                    "authorityKeyIdentifier=keyid:always\nsubjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\n",
                    encoding="utf-8",
                )
                openssl("x509", "-req", "-in", "board.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
                        "-CAcreateserial", "-days", "1", "-extfile", "board.ext", "-out", "board.crt")
                cls._tpl_certs = certs
            else:
                cls._tpl_certs = None
            cls._tpl_venv = None
            with patch.object(dist, "HERE", cls._tpl_repo / "labmon"), patch.object(dist, "_CACHE", {}):
                wname, wdata, _ = dist.wheel(cls._tpl_commit)
                wpath = cls._tpl_root / wname
                wpath.write_bytes(wdata)
                tpl_home = cls._tpl_root / "tpl_home"
                tpl_home.mkdir()
                tpl_data = cls._tpl_root / "tpl_data"
                with patch.dict(os.environ, {"HOME": str(tpl_home), "XDG_DATA_HOME": str(tpl_data)}):
                    dist.install_wheel(wpath, cls._tpl_commit)
                cls._tpl_venv = tpl_data / "labmon/versions" / cls._tpl_commit

    @classmethod
    def tearDownClass(cls):
        if cls._tpl_tmp is not None:
            cls._tpl_tmp.cleanup()
        cls._tpl_tmp = cls._tpl_root = cls._tpl_repo = cls._tpl_commit = cls._tpl_certs = cls._tpl_venv = None
        super().tearDownClass()

    def setUp(self):
        no_git_env(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        if self._tpl_repo is None or self._tpl_commit is None:
            # 供 GitEnvTest 直接调用 setUp() 独立验证忽略继承的 GIT_* 变量
            self.repo = self.root / "repo"
            self.package = self.repo / "labmon"
            self.skill = self.repo / "skills/lab-experiments"
            self.commit = self._build_repo_at(self.repo)
        else:
            self.repo = self._tpl_repo
            self.package = self.repo / "labmon"
            self.skill = self.repo / "skills/lab-experiments"
            self.commit = self._tpl_commit
        self._loc_patch = patch.object(dist, "HERE", self.package)
        self._loc_patch.start()
        self.addCleanup(self._loc_patch.stop)
        cache = patch.object(dist, "_CACHE", {})
        cache.start()
        self.addCleanup(cache.stop)

    def _use_writable_repo(self) -> None:
        """需要向测试仓库新增提交或切分支的用例，按需拷贝只读模板仓库。"""
        if self.repo != self._tpl_repo:
            return
        self._loc_patch.stop()
        dst = self.root / "repo"
        shutil.copytree(self._tpl_repo, dst)
        self.repo = dst
        self.package = dst / "labmon"
        self.skill = dst / "skills/lab-experiments"
        self._loc_patch = patch.object(dist, "HERE", self.package)
        self._loc_patch.start()
        self.addCleanup(self._loc_patch.stop)

    def _seed_readonly_venv(self, xdg_data_home: Path) -> None:
        """软链类级只读初始 venv 至目标 versions/<commit>，跳过重复建 venv 开销。"""
        if self._tpl_venv is None or not self._tpl_venv.is_dir():
            return
        dst = xdg_data_home / "labmon/versions" / self.commit
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.exists() and not dst.is_symlink():
            dst.symlink_to(self._tpl_venv)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def save(self, msg):
        self.git("add", ".")
        self.git("commit", "-qm", msg)
        return self.git("rev-parse", "HEAD")

    def test_builds_running_commit_even_after_main_moves(self):
        self._use_writable_repo()
        (self.package / "later.txt").write_text("新提交")
        later = self.save("更新")
        (self.package / "uncommitted.txt").write_text("未提交")
        name, data, commit = dist.wheel(self.commit)
        self.assertEqual(self.commit, commit)
        self.assertTrue(dist.wheel_name_ok(name, commit))
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            # #57：skill 与它链接到的文档照仓库的相对位置放进包目录（../../docs/… 打得开），别的 skill、网页、子目录不带
            names = set(z.namelist())
            self.assertLessEqual({"labmon/skills/lab-experiments/SKILL.md", "labmon/docs/api.md", "labmon/README.md",
                                  "labmon/README.en.md", "labmon/docs/onboarding.en.md",
                                  "labmon/examples/monitor.toml", "labmon/domain/__init__.py", "labmon/domain/host_access.py", "labmon/domain/project_view.py",
                                  "labmon/domain/fleet_renew.py", "labmon/domain/fleet_recovery.py", "labmon/domain/fleet_quota.py",
                                  "labmon/domain/fleet_jobs.py", "labmon/domain/fleet_lifecycle.py", "labmon/domain/user_view.py",
                                  "labmon/worker/__init__.py", "labmon/worker/pure.py", "labmon/worker/core.py",
                                  "labmon/colab_pool/__init__.py",
                                  "labmon/http_contract.py", "labmon/types/api.generated.d.ts",
                                  "labmon/http_views.py", "labmon/http_project_views.py",
                                  "labmon/web_assets.py", "labmon/overview.css", "labmon/page.css", "labmon/page_js/core.js", "labmon/page_js/app.js", "labmon/types/api.d.ts",
                                  "labmon/page.html", "labmon/overview.html", "labmon/web_meta.generated.js", "labmon/common.js", "labmon/web_boot.js", "labmon/overview_js/core.js", "labmon/overview_js/app.js"}, names)
            self.assertFalse({"labmon/docs/intro.html", "labmon/docs/sub/deep.md", "labmon/skills/other/SKILL.md"} & names)
            self.assertEqual(SKILL_MD.encode(), z.read("labmon/skills/lab-experiments/SKILL.md"))
            self.assertIn("labmon/skills/lab-experiments/SKILL.md,sha256=", z.read(next(n for n in names if n.endswith("RECORD"))).decode())
            self.assertNotIn("labmon/later.txt", z.namelist())
            self.assertNotIn("labmon/uncommitted.txt", z.namelist())
            self.assertIn(commit.encode(), z.read("labmon/_build.py"))
        self.assertNotEqual(data, dist.wheel(later)[1])
        self.git("switch", "-qc", "dev")
        (self.package / "dev.txt").touch()
        branch = self.save("开发版")
        with self.assertRaises(dist.Unavailable):
            dist.wheel(branch)

    def test_offline_client_boundary(self):
        from configparser import ConfigParser
        from email.parser import BytesParser
        from tests.test_client_import_ratchet import import_guard

        project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertEqual(project["name"], "labmon")
        self.assertEqual(project["dependencies"], [])
        self.assertEqual(project["scripts"], {"labmon": "labmon.__main__:main"})
        wheel, = self._tpl_root.glob("*.whl")
        with zipfile.ZipFile(wheel) as archive:
            metadata = BytesParser().parsebytes(archive.read(next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))))
            self.assertFalse(metadata.get_all("Requires-Dist"))
            entries = ConfigParser()
            entries.read_string(archive.read(next(n for n in archive.namelist() if n.endswith(".dist-info/entry_points.txt"))).decode())
            self.assertEqual(dict(entries["console_scripts"]), project["scripts"])
        python = self._tpl_venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        script = import_guard() + """
if len(sys.argv) > 1:
    sys.path.insert(0, sys.argv[1])
from labmon.__main__ import main
from unittest.mock import patch
with patch("labmon.client.call", return_value=dict(out="完成", rc=0)):
    assert main(["status", "demo"]) == 0
assert main(["--version"]) == 0
"""
        for args in ([sys.executable, "-IBS", "-c", script, str(wheel)], [str(python), "-IB", "-c", script]):
            result = subprocess.run(args, cwd=self.root, capture_output=True, text=True,
                                    env=dict(os.environ, HOME=str(self.root), USERPROFILE=str(self.root), LABMON_STATE=str(self.root)))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("完成", result.stdout)

    def test_standalone_client_locales(self):
        name, data, _ = dist.wheel(self.commit)
        wheel = self.root / name
        wheel.write_bytes(data)
        installed = self.root / "installed"
        expected = {p.relative_to(self.repo).as_posix() for p in (self.package / "locales").rglob("*") if p.is_file()}
        with zipfile.ZipFile(wheel) as archive:
            self.assertEqual({n for n in archive.namelist() if n.startswith("labmon/locales/")}, expected)
            archive.extractall(installed)
        script = """
import sys
sys.path.insert(0, sys.argv[1])
from unittest.mock import patch
from labmon import client, i18n, probe_source
from labmon.__main__ import main
src = probe_source.standalone("probe.py")
assert "types.ModuleType('amd')" in src
compile(src, "probe.py", "exec")
with patch.object(client, "servers", return_value=[{"url": "https://board.invalid"}]), patch.object(
        client, "_once", side_effect=client._Down(False, "CERTIFICATE_VERIFY_FAILED")):
    try:
        client.call("GET", "/api/hosts", patience=0, auth_token="")
    except client.Unreachable as exc:
        print(exc)
print(i18n.error_text("要先登录", i18n.cli_lang()))
main(["login", "--help"])
"""
        for path in (installed, wheel):
            for lang, help_text, error in (("zh-CN", "输看板账号", "要先登录"), ("en", "Sign in and save", "Sign in first.")):
                with self.subTest(package=path.name, lang=lang):
                    output = subprocess.check_output([sys.executable, "-IS", "-c", script, str(path)], cwd=self.root,
                                                     env={**os.environ, "LABMON_LANG": lang}, text=True)
                    self.assertIn(help_text, output)
                    self.assertIn(error, output)
                    self.assertIn("CERTIFICATE_VERIFY_FAILED", output)
                    self.assertIn("证书校验没过" if lang == "zh-CN" else "Certificate verification failed", output)
                    self.assertNotIn("cli.", output)

    def test_client_status_uses_history(self):
        self._use_writable_repo()
        (self.package / "middle.txt").touch()
        minimum = self.save("最低版")
        (self.package / "latest.txt").touch()
        current = self.save("当前版")
        self.assertEqual(dist.client_status(self.commit, current, minimum), "below_minimum")
        self.assertEqual(dist.client_status(minimum, current, minimum), "outdated")
        self.assertEqual(dist.client_status(current, current, minimum), "current")
        self.assertEqual(dist.client_status(self.commit, current, None), "outdated")
        self.assertEqual(dist.client_status("0" * 40, current, minimum), "unknown")

    def test_install_update_and_failed_install(self):
        config, env, entry, claude, fixed, original = self._install_initial_client()
        (self.package / "next.txt").touch()
        (self.skill / "SKILL.md").write_text(SKILL_MD.replace("挂 wait。", "挂 wait，换版本后重读。"))
        (self.skill / "alerts.md").write_text("# 告警\n")
        next_commit = self.save("下一版")
        wheel_name, wheel, _ = dist.wheel(next_commit)
        wheel_file = self.root / wheel_name
        wheel_file.write_bytes("无效包".encode())
        requests = []
        response = {"data": wheel_file.read_bytes(), "redirect": True}

        class Board(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get("X-Labmon-Client"), self.headers.get("Authorization")))
                if response["redirect"]:
                    self.send_response(302)
                    self.send_header("Location", "/unexpected")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Disposition", f'attachment; filename="{wheel_name}"')
                self.send_header("X-Labmon-Commit", next_commit)
                self.end_headers()
                self.wfile.write(response["data"])

            def log_message(self, *_args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Board) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()
            try:
                local_config = config / "test.toml"
                local_config.write_text(f'[[servers]]\nurl = "http://127.0.0.1:{server.server_port}"\n')
                env.update(LABMON_CLIENT=str(local_config), LABMON_TOKEN="test-token")
                def update():
                    return subprocess.run([str(fixed), "update"], env=env, capture_output=True, text=True)

                refused = update()
                self.assertEqual(3, refused.returncode, refused.stderr)
                self.assertEqual([("/api/client/wheel", self.commit, "Bearer test-token")], requests)
                response["redirect"] = False
                failed = update()
                self.assertEqual(3, failed.returncode, failed.stderr)
                self.assertEqual(original, fixed.resolve())
                response["data"] = wheel
                self._assert_updated_skill(claude, update, entry)
            finally:
                server.shutdown()
                thread.join()
        self.assertIn(next_commit, str(fixed.resolve()))
        self.assertIn(next_commit, str(entry.resolve()))
        self.assertEqual(entry, claude.readlink())
        self.assertTrue(original.is_file())

    def _install_initial_client(self):
        self._use_writable_repo()
        home = self.root / "home with spaces"
        config = home / ".config/labmon"
        config.mkdir(parents=True)
        (config / "client.toml").write_text("# 保留\n")
        env = dict(os.environ, HOME=str(home), XDG_DATA_HOME=str(home / "data"), PYTHON=sys.executable)
        fixed, old = home / "data/labmon/bin/labmon", home / ".local/bin/labmon"
        old.parent.mkdir(parents=True)
        old.write_text("旧安装")
        (home / ".claude").mkdir()                     # 装了 Claude Code：建 skill 入口
        codex = home / ".agents/skills/lab-experiments"
        codex.parent.mkdir(parents=True)
        codex.symlink_to(self.skill)                   # 指向仓库的软链：不覆盖、只提示
        name, script = dist.install_sh("https://tx.example/labmon/", b"private", True, self.commit)
        f = self.root / name
        f.write_text(script)
        out = subprocess.run(["sh", str(f)], env=env, capture_output=True, check=True, text=True).stdout
        claude = home / ".claude/skills/lab-experiments"
        entry = home / "data/labmon/skills/lab-experiments"
        self.assertEqual(entry, claude.readlink())
        self.assertEqual(SKILL_MD, (claude / "SKILL.md").read_text())
        self.assertTrue(str(entry.resolve()).startswith(str(home / "data/labmon/versions" / self.commit)))
        self.assertTrue((claude / "../../docs/api.md").resolve().is_file())   # SKILL 里的相对链接打得开
        self.assertEqual(self.skill, codex.readlink())
        self.assertIn(f"已把 skill 装到 {claude}", out)
        self.assertIn(f"{codex} 已有（指向 {self.skill}），没改", out)
        self.assertEqual("# 保留\n", (config / "client.toml").read_text())
        new_config = (config / "client.toml.new").read_text()
        self.assertIn('url = "https://tx.example/labmon"', new_config)
        self.assertIn("# cert =", new_config)
        self.assertNotIn("ca =", new_config)
        self.assertEqual("旧安装", old.read_text())
        self.assertTrue(fixed.is_symlink())
        original = fixed.resolve()
        return config, env, entry, claude, fixed, original

    def _assert_updated_skill(self, claude, update, entry):
        self.assertEqual(SKILL_MD, (claude / "SKILL.md").read_text())    # 没装成：skill 也留在原来那版
        succeeded = update()
        self.assertEqual(0, succeeded.returncode, succeeded.stderr)
        self.assertIn("skill 已更新", succeeded.stdout)
        self.assertIn("改了 SKILL.md「跑和盯」、新增 alerts.md", succeeded.stdout)
        self.assertIn(str(entry / "SKILL.md"), succeeded.stdout)
        self.assertIn(str(entry / "alerts.md"), succeeded.stdout)
        self.assertIn("精简变更摘要", succeeded.stdout)
        self.assertIn("[SKILL.md「跑和盯」] + 挂 wait，换版本后重读。", succeeded.stdout)
        self.assertNotIn("「红线」", succeeded.stdout)
        self.assertIn("换版本后重读", (claude / "SKILL.md").read_text())

    def test_install_prunes_old_versions(self):
        # 装好新版、切换入口后删掉没有入口指着的旧版本目录（#18）；切换前那版（别的会话里还在跑的旧 wait 要跑完这一轮）与当前进程这版留着
        home, data = self.root / "home", self.root / "data"
        versions = data / "labmon/versions"
        def version(c, ready=True):
            venv = versions / c
            pkg = venv / "lib/python3.11/site-packages/labmon"
            pkg.mkdir(parents=True)
            (venv / "bin").mkdir()
            for f in ("python", "labmon"):
                (venv / "bin" / f).touch()
            if ready:
                (venv / "ready").touch()
            return venv, pkg
        old, mine, prev, new = "1" * 40, "2" * 40, "3" * 40, "4" * 40
        version(old)
        _, pkg = version(mine)
        version(prev)
        version(new)
        version("5" * 40, ready=False)                  # 装到一半断了的
        fixed = data / "labmon/bin/labmon"
        fixed.parent.mkdir(parents=True)
        fixed.symlink_to(versions / prev / "bin/labmon")
        running = "6" * 40                              # 别的会话里还在跑的更旧一版（不是切换前那版）：它一起来就持着共享锁
        _, run_pkg = version(running)
        shutil.copytree(Path(dist.__file__).parent, run_pkg, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "_build.py"))
        (run_pkg / "_build.py").write_text(f'COMMIT = "{running}"\n')
        holder = subprocess.Popen([sys.executable, "-c", "import sys\nfrom labmon import dist\ndist.hold_version()\nprint('held', flush=True)\nsys.stdin.read()\n"],
                                  cwd=str(self.root), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                  env=dict(os.environ, PYTHONPATH=str(run_pkg.parent), XDG_DATA_HOME=str(data)))
        self.addCleanup(holder.wait)
        self.addCleanup(holder.stdin.close)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.kill)
        self.assertEqual("held", holder.stdout.readline().strip())
        with patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": str(data)}), patch.object(dist, "HERE", pkg):
            dist.install_wheel(self.root / f"labmon-0.1.0+g{new[:7]}-py3-none-any.whl", new)
        self.assertEqual(versions / new / "bin/labmon", fixed.readlink())
        self.assertEqual(sorted(p.name for p in versions.iterdir()), [mine, prev, new, running])
        holder.kill()
        holder.wait()
        holder.stdout.close()
        with patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": str(data)}), patch.object(dist, "HERE", pkg):
            dist.install_wheel(self.root / f"labmon-0.1.0+g{new[:7]}-py3-none-any.whl", new)
        self.assertNotIn(running, [p.name for p in versions.iterdir()])        # 那个进程退出了：下一次更新就删

    def test_auto_update_backs_off_after_failed_install(self):
        # 装不上（venv、pip 出错，装出来的版本不对）：自动更新（wait）同一个提交过一阵才再试、不先下载（#18；以前每 5 分钟重下一次）；
        # 手动 labmon update 照常试，装成了清掉标记
        from labmon import client
        data = self.root / "data"
        new = "4" * 40
        name = f"labmon-0.1.0+g{new[:7]}-py3-none-any.whl"
        got = []
        def download():
            got.append(1)
            return name, b"wheel", new
        broken = patch.object(dist, "install_wheel", side_effect=dist.Unavailable("安装后的客户端版本不对"))
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(data)}), patch.object(client, "_download_wheel", download), \
                patch.object(dist, "version", lambda: "0" * 40):
            with broken, self.assertRaises(dist.Unavailable):
                client.install_update(new, auto=True)
            self.assertEqual(len(got), 1)
            with self.assertRaises(dist.Unavailable) as e:
                client.install_update(new, auto=True)
            self.assertEqual(len(got), 1)                                     # 没再下载
            self.assertIn("安装后的客户端版本不对", str(e.exception))
            self.assertIn("labmon update", str(e.exception))
            t0 = dist._failed()["t"]
            with broken, patch("labmon.dist.time.time", return_value=t0 + 3700), self.assertRaises(dist.Unavailable):
                client.install_update(new, auto=True)                       # 过了 1 小时再试一次，又没装成：下一次要等 2 小时
            self.assertEqual((len(got), dist._failed()["n"]), (2, 2))
            with patch("labmon.dist.time.time", return_value=t0 + 3700 + 3600), self.assertRaises(dist.Unavailable):
                client.install_update(new, auto=True)
            self.assertEqual(len(got), 2)
            ok = dist.Installed(Path("/x"), Path("/x"), None, [])
            with patch.object(dist, "install_wheel", return_value=ok):
                self.assertEqual(client.install_update(), (new, ok))            # 手动不看标记
            self.assertEqual(len(got), 3)
            self.assertIsNone(dist._failed())

    def test_skill_changes_by_section(self):
        old, new = self.root / "old", self.root / "new"
        for d in (old, new):
            d.mkdir()
        (old / "SKILL.md").write_text(SKILL_MD + "## 结束\n归档。\n")
        (new / "SKILL.md").write_text(SKILL_MD.replace("# 不是标题", "# 代码块里的改动") + "## 新节\n新的。\n")
        (old / "lists.md").write_text("# 清单\n")
        (new / "lists.md").write_text("# 清单\n")
        (old / "gone.md").write_text("# 删掉的\n")
        (new / "alerts.md").write_text("# 告警\n")
        self.assertEqual(["SKILL.md「跑和盯」「新节」（删了「结束」）", "新增 alerts.md", "删了 gone.md"], dist.skill_changes(old, new))
        self.assertEqual([], dist.skill_changes(old, old))
        note = dist.skill_note(["SKILL.md「跑和盯」"], "a" * 40, "b" * 40, "先重挂 labmon wait")
        self.assertIn("skill 已更新（aaaaaaa → bbbbbbb）：改了 SKILL.md「跑和盯」；先重挂 labmon wait，在继续任何实验或队列操作前立即重读以下文件", note)

    def test_skill_read_paths_and_note_format(self):
        # #888：展开待重读完整路径（SKILL.md 优先、去重、跳过已删除文件）、强前置闭环指令与无目录优雅降级
        entry = self.root / "data/labmon/skills/lab-experiments"
        with patch.object(dist, "skill_entry", return_value=entry):
            paths = dist.skill_read_paths([
                "alerts.md「看板自身」", "SKILL.md「红线」", "SKILL.md「跑和盯」",
                "新增 colab.md", "删了 gone.md", "../escape.md", r"..\win.md", "C:/evil.md",
                "/etc/passwd", r"\win\abs.md", r"\\unc\share\a.md", "//unc/share/b.md",
                "删了 ", "新增 ", "  删了  ",
            ])
            self.assertEqual([str(entry / "SKILL.md"), str(entry / "alerts.md"), str(entry / "colab.md")], paths)
            # 非法绝对路径（含带删了前缀）不洗白、也不把 has_any 误置为 True
            self.assertEqual([], dist.skill_read_paths(["/etc/passwd", r"\\unc\share\a.md", "删了 /etc/passwd", "删了 ", "新增 "]))
            # 含全角括号/引号的文件名在新增、修改（带节名/无节名）、删除与响应头编解码下均保持完整不误截
            self.assertEqual(
                [str(entry / "指南（旧）.md"), str(entry / "notes（v1）.txt"), str(entry / "「笔记」.md")],
                dist.skill_read_paths(["新增 指南（旧）.md", "notes（v1）.txt", "「笔记」.md「红线」（删了「旧节」）"]),
            )
            self.assertEqual(
                ["指南（旧）.md", "删了 指南（旧）.md"],
                dist.decode_skill_header(dist.encode_skill_header(["指南（旧）.md「红线」"]) + "," + dist.encode_skill_header(["删了 指南（旧）.md"])),
            )
            # 仅删除文件时回退到 SKILL.md，不指向已不存在的文件
            self.assertEqual([str(entry / "SKILL.md")], dist.skill_read_paths(["删了 gone.md"]))
            self.assertEqual(["SKILL.md", "alerts.md"], dist.skill_read_paths(["alerts.md「任务」", "SKILL.md「红线」"], include_base=False))
            self.assertEqual([], dist.skill_read_paths([]))

            note = dist.skill_note(["SKILL.md「红线」", "新增 alerts.md", "删了 gone.md"], "a" * 40, "b" * 40, "先重挂 labmon wait")
            self.assertIn("在继续任何实验或队列操作前立即重读以下文件，并核对当前在跑/待提交清单是否需按新规调整", note)
            self.assertIn(str(entry / "SKILL.md"), note)
            self.assertIn(str(entry / "alerts.md"), note)
            self.assertNotIn(str(entry / "gone.md"), note)
            self.assertNotIn("精简变更摘要", note)

            # 传入不存在的旧目录时优雅降级不抛错
            note_missing = dist.skill_note(
                ["SKILL.md「红线」"], "a" * 40, "b" * 40, "先重挂 labmon wait",
                old_dir=self.root / "no-such-old", new_dir=self.root / "no-such-new",
            )
            self.assertIn(str(entry / "SKILL.md"), note_missing)
            self.assertNotIn("精简变更摘要", note_missing)

            # 超过 SKILL_PATHS_MAX 时截断并提示查阅目录
            many = [f"新增 f{i:02d}.md" for i in range(dist.SKILL_PATHS_MAX + 3)]
            note_many = dist.skill_note(many, "a" * 40, "b" * 40, "先重挂 labmon wait")
            self.assertIn("其余 3 个变更文件请查阅", note_many)

    def test_skill_diff_summary_priority_truncation_and_edges(self):
        # #888：本地新旧目录精简变更摘要——SKILL.md 及「红线」优先、行/字符上限截断、增删改与优雅降级
        old, new = self.root / "sum-old", self.root / "sum-new"
        for d in (old, new):
            d.mkdir()
        (old / "SKILL.md").write_text(
            "# 规范\n旧简介行。\n\n## 未改节\n保持不变。\n\n## 红线\n- 旧红线一\n- 保留红线\n\n## 结束\n旧收尾。\n",
            encoding="utf-8",
        )
        (new / "SKILL.md").write_text(
            "# 规范\n新简介行。\n\n## 未改节\n保持不变。\n\n## 红线\n- 新红线一：严禁绕过重读闭环直接沿用旧上下文记忆继续提交清单\n- 保留红线\n- 新红线二：核对在跑与待提交清单\n\n## 新节\n新增节内容。\n",
            encoding="utf-8",
        )
        (old / "alerts.md").write_text("# 告警\n## 看板自身\n- 旧告警说明\n", encoding="utf-8")
        (new / "alerts.md").write_text("# 告警\n## 看板自身\n- 新告警说明：重读完毕前勿操作\n", encoding="utf-8")
        (old / "gone.md").write_text("# 旧文档\n将被删除\n", encoding="utf-8")
        (new / "colab.md").write_text("# Colab\n## 使用红线\n- Colab 红线要点\n## 常规\n- 常规步骤\n", encoding="utf-8")
        (old / "blob.bin").write_bytes(b"\x00\x01old")
        (new / "blob.bin").write_bytes(b"\x00\x02new")

        summary = dist.skill_diff_summary(old, new)
        self.assertTrue(summary)
        # SKILL.md「红线」排在所有改动最前面（甚至优先于 SKILL.md 里位置更靠前的「规范」）
        self.assertTrue(summary[0].startswith("[SKILL.md「红线」] + 新红线一"), summary)
        self.assertTrue(summary[1].startswith("[SKILL.md「红线」] + 新红线二"), summary)
        joined = "\n".join(summary)
        self.assertNotIn("未改节", joined)
        self.assertIn("[SKILL.md「规范」] + 新简介行。", joined)
        self.assertIn("[SKILL.md「新节」] + 新增节内容。", joined)
        self.assertIn("[SKILL.md「结束」] - 整节已删除", joined)
        self.assertIn("[alerts.md「看板自身」] + 新告警说明", joined)
        self.assertIn("[新增 colab.md「使用红线」] + Colab 红线要点", joined)
        self.assertIn("[删了 gone.md] - 文件已移除", joined)
        self.assertIn("[blob.bin] ~ 二进制文件已变更", joined)

        # 行数上限截断并提示重读全文
        cut_lines = dist.skill_diff_summary(old, new, max_lines=3)
        self.assertEqual(len(cut_lines), 4)
        self.assertTrue(cut_lines[0].startswith("[SKILL.md「红线」]"))
        self.assertIn("已省略，请重读上述文件全文", cut_lines[-1])

        # 字符上限截断与单行长度截断
        cut_chars = dist.skill_diff_summary(old, new, max_lines=20, max_chars=80, line_chars=24)
        self.assertTrue(cut_chars[0].endswith("…"), cut_chars)
        self.assertIn("已省略，请重读上述文件全文", cut_chars[-1])

        self._assert_indent_and_missing_dirs(old, new)

    def _assert_indent_and_missing_dirs(self, old, new):
        # 仅改缩进并伴随删行时，精准报删除行、不误报未改行
        ind_old, ind_new = self.root / "ind-old", self.root / "ind-new"
        for d in (ind_old, ind_new):
            d.mkdir()
        (ind_old / "SKILL.md").write_text("## 红线\n- 保留条目\n- 待删条目\n", encoding="utf-8")
        (ind_new / "SKILL.md").write_text("## 红线\n  -   保留条目\n", encoding="utf-8")
        self.assertEqual(["[SKILL.md「红线」] - 待删条目"], dist.skill_diff_summary(ind_old, ind_new))

        # 无差异与缺失目录均优雅降级为空列表
        self.assertEqual([], dist.skill_diff_summary(old, old))
        self.assertEqual([], dist.skill_diff_summary(None, new))
        self.assertEqual([], dist.skill_diff_summary(old, None))
        self.assertEqual([], dist.skill_diff_summary(self.root / "missing-a", new))
        self.assertEqual([], dist.skill_diff_summary(old, self.root / "missing-b"))
        self.assertEqual([], dist.skill_diff_summary(old, new, line_chars=0))

    def test_skill_diff_summary_long_line_tail_and_mid_edit(self):
        # #888 复审回归：超过 line_chars（140 字）的长规则在尾部或中后段改动，须先基于未截断规范化文本比对，
        # 绝不误报“格式或空白调整”，并在展示截断时保留围绕变化点的片段。
        old, new = self.root / "long-old", self.root / "long-new"
        for d in (old, new):
            d.mkdir()
        prefix = "**正式实验一律经 labmon 排队**：" + "耗时训练评测批处理务必遵守统一规范与配额检查" * 7  # > 150 字
        self.assertGreater(len(prefix), dist.SKILL_SUMMARY_LINE_CHARS)
        mid_tail = "后续仍有大量补充说明用于验证超长行中段改动时不会溢出展示长度上限" * 5
        (old / "SKILL.md").write_text(
            "## 红线\n"
            f"- {prefix}，旧规允许直接提交。\n"
            f"- {prefix}，第二条规则保持不变。\n"
            f"- {prefix}，中段旧词放行，{mid_tail}\n",
            encoding="utf-8",
        )
        (new / "SKILL.md").write_text(
            "## 红线\n"
            f"- {prefix}，新规禁止直接提交。\n"
            f"- {prefix}，第二条规则保持不变。\n"
            f"- {prefix}，中段新词拦截，{mid_tail}\n",
            encoding="utf-8",
        )

        summary = dist.skill_diff_summary(old, new)
        self.assertEqual(len(summary), 2, summary)
        joined = "\n".join(summary)
        self.assertNotIn("格式或空白调整", joined)
        self.assertIn("新规禁止直接提交。", summary[0])
        self.assertIn("中段新词拦截", summary[1])
        # 每条展示内容部分长度不超过 SKILL_SUMMARY_LINE_CHARS，且不把未改的第二条规则混入
        self.assertNotIn("第二条规则保持不变", joined)
        for line in summary:
            body = line.split("] + ", 1)[1]
            self.assertLessEqual(len(body), dist.SKILL_SUMMARY_LINE_CHARS, body)

        self._assert_adjacent_edits(prefix)

    def _assert_adjacent_edits(self, prefix):
        # 紧邻多行 replace hunk 中两条同前缀超长规则同时尾部修改（防集合截断碰撞吞并）
        adj_old, adj_new = self.root / "long-adj-old", self.root / "long-adj-new"
        for d in (adj_old, adj_new):
            d.mkdir()
        (adj_old / "SKILL.md").write_text(
            f"## 红线\n- {prefix}，规则甲旧尾。\n- {prefix}，规则乙旧尾。\n", encoding="utf-8"
        )
        (adj_new / "SKILL.md").write_text(
            f"## 红线\n- {prefix}，规则甲新尾。\n- {prefix}，规则乙新尾。\n", encoding="utf-8"
        )
        adj_sum = dist.skill_diff_summary(adj_old, adj_new)
        self.assertEqual(len(adj_sum), 2, adj_sum)
        self.assertIn("规则甲新尾。", adj_sum[0])
        self.assertIn("规则乙新尾。", adj_sum[1])
        # 同 hunk 内两条不同前缀超长规则换序并同时改尾，均按最长公共前缀对齐 focus_pos 保留尾部改动
        swap_old, swap_new = self.root / "long-swap-old", self.root / "long-swap-new"
        for d in (swap_old, swap_new):
            d.mkdir()
        pref_a = "**规则甲前缀**：" + "长期执行实验任务与队列调度须遵守统一隔离约定与核查步骤" * 6
        pref_b = "**规则乙前缀**：" + "共享盘读写缓存与远端临时实例回收须遵循标准化落盘与校验流程" * 6
        self.assertGreater(len(pref_a), dist.SKILL_SUMMARY_LINE_CHARS)
        self.assertGreater(len(pref_b), dist.SKILL_SUMMARY_LINE_CHARS)
        (swap_old / "SKILL.md").write_text(f"## 红线\n- {pref_a}，甲旧尾。\n- {pref_b}，乙旧尾。\n", encoding="utf-8")
        (swap_new / "SKILL.md").write_text(f"## 红线\n- {pref_b}，乙新尾。\n- {pref_a}，甲新尾。\n", encoding="utf-8")
        swap_sum = dist.skill_diff_summary(swap_old, swap_new)
        self.assertEqual(len(swap_sum), 2, swap_sum)
        self.assertIn("乙新尾。", swap_sum[0])
        self.assertIn("甲新尾。", swap_sum[1])
        for line in swap_sum:
            body = line.split("] + ", 1)[1]
            self.assertLessEqual(len(body), dist.SKILL_SUMMARY_LINE_CHARS, body)

        # 极小 line_chars 同样严守长度上限不越界
        for lim in (2, 10, 24):
            tiny = dist.skill_diff_summary(adj_old, adj_new, line_chars=lim)
            self.assertEqual(len(tiny), 2, tiny)
            for line in tiny:
                body = line.split("] + ", 1)[1]
                self.assertLessEqual(len(body), lim, (lim, body))

    def test_update_and_stale_hint_with_skill_summary(self):
        # #888：labmon update 输出完整待重读路径、强前置指令与精简摘要；stale_hint 同口径展开多文件
        from labmon import __main__ as M, client

        old_pkg, new_pkg = self.root / "upd-old-pkg", self.root / "upd-new-pkg"
        (old_pkg / "skills/lab-experiments").mkdir(parents=True)
        (new_pkg / "skills/lab-experiments").mkdir(parents=True)
        (old_pkg / "skills/lab-experiments/SKILL.md").write_text("# 实验\n## 红线\n- 旧规则\n", encoding="utf-8")
        (new_pkg / "skills/lab-experiments/SKILL.md").write_text("# 实验\n## 红线\n- 新规则：先重读再建清单\n", encoding="utf-8")
        (new_pkg / "skills/lab-experiments/alerts.md").write_text("# 告警\n- skill_updated 闭环\n", encoding="utf-8")
        entry = self.root / "upd-data/labmon/skills/lab-experiments"
        fixed = self.root / "upd-data/labmon/bin/labmon"
        got = dist.Installed(fixed, fixed, new_pkg / "skills/lab-experiments", [])

        buf = io.StringIO()
        with patch.object(dist, "HERE", old_pkg), \
                patch.object(dist, "installed", return_value=True), \
                patch.object(dist, "version", return_value="a" * 40), \
                patch.object(dist, "skill_entry", return_value=entry), \
                patch.object(dist, "skill_status_lines", return_value=[]), \
                patch.object(client, "install_update", return_value=("b" * 40, got)), \
                patch.object(client, "sync_public_server_from_board", return_value=None), \
                patch("sys.stdout", buf):
            rc = M.main(["update"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("在继续任何实验或队列操作前立即重读以下文件，并核对当前在跑/待提交清单是否需按新规调整", out)
        self.assertIn(str(entry / "SKILL.md"), out)
        self.assertIn(str(entry / "alerts.md"), out)
        self.assertIn("精简变更摘要", out)
        self.assertIn("[SKILL.md「红线」] + 新规则：先重读再建清单", out)

        # stale_hint 复用 skill_read_paths，单行展开完整路径/相对路径
        with patch.object(dist, "version", return_value="a" * 40), \
                patch.object(dist, "skill_entry", return_value=entry):
            with patch.object(dist, "installed", return_value=True):
                h1 = client.stale_hint("b" * 40, ["SKILL.md「红线」", "新增 alerts.md"])
            self.assertIn(str(entry / "SKILL.md"), h1)
            self.assertIn(str(entry / "alerts.md"), h1)
            self.assertNotIn("\n", h1)
            with patch.object(dist, "installed", return_value=False):
                h2 = client.stale_hint("b" * 40, ["SKILL.md「红线」", "新增 alerts.md"])
            self.assertIn("SKILL.md、alerts.md", h2)
            self.assertNotIn("\n", h2)

    def test_ensure_skill_only_for_current_version(self):
        # 旧版本的代码换上这一版时没建 skill 入口：这一版的命令补上；固定命令已指着别的版本时不动（skill 与命令不分家）
        home, data = self.root / "home", self.root / "data"
        (home / ".claude").mkdir(parents=True)
        def version(c):
            venv = data / "labmon/versions" / c
            pkg = venv / "lib/python3.11/site-packages/labmon"
            (pkg / "skills/lab-experiments").mkdir(parents=True)
            (pkg / "_build.py").write_text(f'COMMIT = "{c}"\n')
            (pkg / "skills/lab-experiments/SKILL.md").write_text(SKILL_MD)
            (venv / "bin").mkdir()
            (venv / "bin/labmon").touch()
            return venv, pkg
        mine, pkg = version("a" * 40)
        other, _ = version("b" * 40)
        fixed = data / "labmon/bin/labmon"
        fixed.parent.mkdir(parents=True)
        fixed.symlink_to(other / "bin/labmon")
        entry = data / "labmon/skills/lab-experiments"
        with patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": str(data)}), patch.object(dist, "HERE", pkg):
            self.assertEqual([], dist.ensure_skill())
            self.assertFalse(os.path.lexists(entry))
            fixed.unlink()
            fixed.symlink_to(mine / "bin/labmon")
            self.assertEqual([f"已把 skill 装到 {home / '.claude/skills/lab-experiments'}（指向 {entry}，随命令行更新）"], dist.ensure_skill())
            self.assertEqual(pkg / "skills/lab-experiments", entry.readlink())
            self.assertEqual([], dist.ensure_skill())       # 第二次：都已就位，不再提示
            # 智能体的入口建不了（skills 是个文件）：只提示，固定入口照样切换，不让已切换好的命令被报成装失败
            (entry.parent / "x").mkdir()
            (entry.parent / "x/SKILL.md").write_text(SKILL_MD)
            claude = home / ".claude/skills"
            (claude / "lab-experiments").unlink()
            claude.rmdir()
            claude.write_text("")
            with patch.object(dist, "_skill_entries", lambda: [claude / "lab-experiments"]):
                notes = dist._link_skill(entry.parent / "x")
            self.assertEqual(entry.parent / "x", entry.readlink())
            self.assertEqual(1, len(notes))
            self.assertIn(f"{claude / 'lab-experiments'} 建不了", notes[0])

    def test_multi_client_skill_status_broken_autofix_and_force_overwrite(self):
        """#335：无本地仓库用户客户端——多客户端（含 ~/.gemini/config/skills）检测、断链自动修复、旧副本告警与 --force-skill / skill sync --force 一键覆盖。"""
        from labmon import __main__ as M

        home, data = self.root / "no-repo-home", self.root / "no-repo-data"
        (home / ".claude").mkdir(parents=True)
        (home / ".agents").mkdir(parents=True)
        (home / ".gemini").mkdir(parents=True)

        c = "a" * 40
        venv = data / "labmon/versions" / c
        pkg = venv / "lib/python3.11/site-packages/labmon"
        (pkg / "skills/lab-experiments").mkdir(parents=True)
        (pkg / "_build.py").write_text(f'COMMIT = "{c}"\n')
        (pkg / "skills/lab-experiments/SKILL.md").write_text(SKILL_MD)
        (venv / "bin").mkdir()
        (venv / "bin/labmon").touch()
        fixed_bin = data / "labmon/bin/labmon"
        fixed_bin.parent.mkdir(parents=True)
        fixed_bin.symlink_to(venv / "bin/labmon")
        entry = data / "labmon/skills/lab-experiments"

        # 构造各种异常状态：
        # 1) claude 缺失
        # 2) agents 是断链（指向已清理的旧版本目录）
        agents = home / ".agents/skills/lab-experiments"
        agents.parent.mkdir(parents=True)
        agents.symlink_to(self.root / "deleted-old-version/skills/lab-experiments")
        # 3) gemini 是旧静态副本目录
        gemini = home / ".gemini/config/skills/lab-experiments"
        gemini.mkdir(parents=True)
        (gemini / "SKILL.md").write_text("# 旧静态副本\n")

        with patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": str(data)}), patch.object(dist, "HERE", pkg):
            st0 = dist.skill_status()
            self.assertFalse(st0["ok"])
            self.assertEqual(st0["fixed"]["status"], "missing")
            by_path = {x["path"]: x["status"] for x in st0["entries"]}
            self.assertEqual(by_path[str(home / ".claude/skills/lab-experiments")], "missing")
            self.assertEqual(by_path[str(agents)], "broken")
            self.assertEqual(by_path[str(gemini)], "stale_copy")
            hint0 = dist.skill_problem_hint(st0)
            self.assertIsNotNone(hint0)
            self.assertIn("--force-skill", hint0)

            self._assert_skill_repairs(entry, home, agents, gemini, M)

    def _assert_skill_repairs(self, entry, home, agents, gemini, M):
        # 默认 ensure_skill：自动补建 claude、自动修复 agents 断链；gemini 旧副本不覆盖并输出醒目告警
        notes = dist.ensure_skill()
        self.assertEqual(entry, (home / ".claude/skills/lab-experiments").readlink())
        self.assertEqual(entry, agents.readlink())
        self.assertTrue(any("已自动修复断链" in n and str(agents) in n for n in notes))
        self.assertTrue(any("告警" in n and str(gemini) in n and "--force-skill" in n for n in notes))
        self.assertFalse(gemini.is_symlink())

        st1 = dist.skill_status()
        self.assertFalse(st1["ok"])
        self.assertEqual(st1["fixed"]["status"], "ok")
        by_path1 = {x["path"]: x["status"] for x in st1["entries"]}
        self.assertEqual(by_path1[str(home / ".claude/skills/lab-experiments")], "ok")
        self.assertEqual(by_path1[str(agents)], "ok")
        self.assertEqual(by_path1[str(gemini)], "stale_copy")

        # labmon skill sync --force：一键覆盖旧静态副本指向当前固定入口
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = M.main(["skill", "sync", "--force"])
        self.assertEqual(rc, 0)
        self.assertIn("已强制覆盖", buf.getvalue())
        self.assertTrue(gemini.is_symlink())
        self.assertEqual(entry, gemini.readlink())
        self.assertEqual(SKILL_MD, (gemini / "SKILL.md").read_text())

        st2 = dist.skill_status()
        self.assertTrue(st2["ok"])
        self.assertIsNone(dist.skill_problem_hint(st2))

        # 固定入口目标缺少 SKILL.md 时体检为 no_skill
        empty_dir = self.root / "empty-skill"
        empty_dir.mkdir()
        entry.unlink()
        entry.symlink_to(empty_dir)
        st3 = dist.skill_status()
        self.assertEqual(st3["fixed"]["status"], "no_skill")

    def test_update_prints_skill_status_and_force_skill_flag(self):
        """#335：labmon update 结尾显式打印各客户端 skill 入口体检结果，并支持 --force-skill。"""
        from labmon import __main__ as M, client

        home, data = self.root / "upd-home", self.root / "upd-data"
        (home / ".gemini").mkdir(parents=True)
        gemini = home / ".gemini/config/skills/lab-experiments"
        gemini.mkdir(parents=True)
        (gemini / "SKILL.md").write_text("# 旧副本\n")

        c = "c" * 40
        venv = data / "labmon/versions" / c
        pkg = venv / "lib/python3.11/site-packages/labmon"
        (pkg / "skills/lab-experiments").mkdir(parents=True)
        (pkg / "_build.py").write_text(f'COMMIT = "{c}"\n')
        (pkg / "skills/lab-experiments/SKILL.md").write_text(SKILL_MD)
        (venv / "bin").mkdir()
        (venv / "bin/labmon").touch()
        fixed_bin = data / "labmon/bin/labmon"
        fixed_bin.parent.mkdir(parents=True)
        fixed_bin.symlink_to(venv / "bin/labmon")
        entry = data / "labmon/skills/lab-experiments"

        with patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": str(data)}), \
                patch.object(dist, "HERE", pkg), \
                patch.object(client, "install_update", return_value=(c, None)):
            buf1 = io.StringIO()
            with patch("sys.stdout", buf1):
                rc1 = M.main(["update"])
            self.assertEqual(rc1, 0)
            out1 = buf1.getvalue()
            self.assertIn("skill 固定入口", out1)
            self.assertIn(str(gemini), out1)
            self.assertIn("旧副本/外部软链", out1)
            self.assertIn("--force-skill", out1)

            buf2 = io.StringIO()
            with patch("sys.stdout", buf2):
                rc2 = M.main(["update", "--force-skill"])
            self.assertEqual(rc2, 0)
            out2 = buf2.getvalue()
            self.assertIn("已强制覆盖", out2)
            self.assertIn("[正常]", out2)
            self.assertTrue(gemini.is_symlink())
            self.assertEqual(entry, gemini.readlink())

    def test_skill_diff_commits_and_drift_hint(self):
        """#335：服务端按 commit 比对 skill 变更（复用 skill_changes），客户端 stale_hint / wait 给出防刷屏提醒。"""
        self._use_writable_repo()
        from labmon import __main__ as M, client

        # 仅改普通文件：skill_diff_commits 返回空
        (self.package / "unrelated.txt").write_text("无 skill 改动\n")
        c_no_skill = self.save("无 skill 改动")
        self.assertEqual([], dist.skill_diff_commits(self.commit, c_no_skill))

        # 改 SKILL.md 某一节：精确返回该节
        (self.skill / "SKILL.md").write_text(SKILL_MD.replace("挂 wait。", "挂 wait 并重读。"))
        c_skill = self.save("更新 skill 跑和盯")
        changes = dist.skill_diff_commits(self.commit, c_skill)
        self.assertEqual(["SKILL.md「跑和盯」"], changes)

        # stale_hint 在有 skill_changes 时点出变更并提醒重读 SKILL.md
        with patch.object(dist, "installed", return_value=True), patch.object(dist, "version", return_value=self.commit):
            hint = client.stale_hint(c_skill, changes)
            self.assertIsNotNone(hint)
            self.assertIn("SKILL.md「跑和盯」", hint)
            self.assertIn("labmon update", hint)
            self.assertIn("SKILL.md", hint)

        # wait 在未能自动更新但收到 skill_changes 时防刷屏（同一 commit 仅提醒一次）
        cfg = self.root / "m.toml"
        cfg.write_text('id = "demo"\ninterval = 60\n')
        calls = [
            {"watch": None, "new": {}, "jobs": [], "done": False, "commit": c_skill, "client_status": "outdated", "skill_changes": changes},
            {"watch": None, "new": {}, "jobs": [], "done": False, "commit": c_skill, "client_status": "outdated", "skill_changes": changes},
            {"watch": None, "new": {"a": "测试告警"}, "jobs": [], "done": False, "commit": c_skill, "client_status": "outdated", "skill_changes": changes},
        ]
        err = io.StringIO()
        out = io.StringIO()
        with patch.object(M, "_sync", return_value={"act": "ok"}), \
                patch.object(client, "call", side_effect=calls), \
                patch.object(dist, "installed", return_value=False), \
                patch.object(dist, "version", return_value=self.commit), \
                patch.object(dist, "skill_problem_hint", return_value=None), \
                patch.object(M, "GAP", 0), \
                patch("sys.stderr", err), patch("sys.stdout", out):
            rc = M.cmd_wait(str(cfg))
        self.assertEqual(rc, 1)
        self.assertEqual(err.getvalue().count("含 skill 变更"), 1)

    def test_install_address_and_secret(self):
        for base in ("https://user@example.com/", "https://example.com/a/../b", "https://example.com/?a=b",
                     "https://example.com:99999", "https://example.com:0", "https://example.com/\""):
            with self.subTest(base=base):
                self.assertIsNone(dist.parse_base(base))
        self.assertEqual(("https", "dashboard-host:8443"), dist.parse_base("https://dashboard-host:8443/"))
        self.assertEqual(("https", "[2001:db8::1]:443"), dist.parse_base("https://[2001:db8::1]:443/path/"))
        with self.assertRaises(dist.Unavailable):
            dist.install_sh("https://dashboard-host:8443/", b"-----BEGIN PRIVATE KEY-----", False, self.commit)

    @unittest.skipUnless(shutil.which("openssl"), "要 openssl 生成测试 CA 和入口证书")
    def test_lan_install_first_connection(self):
        certs = self._tpl_certs
        assert certs is not None

        requests = []

        Board = self._host_list_server(requests)

        home = self.root / "home"
        home.mkdir()
        self._seed_readonly_venv(home / "data")
        env = dict(os.environ, HOME=str(home), XDG_DATA_HOME=str(home / "data"), PYTHON=sys.executable)
        env.pop("LABMON_TOKEN", None)
        env.pop("LABMON_CLIENT", None)
        config = home / ".config/labmon/client.toml"
        cli = home / ".local/bin/labmon"
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certs / "board.crt", certs / "board.key")
        with ThreadingHTTPServer(("127.0.0.1", 0), Board) as server:
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()
            try:
                url = f"https://127.0.0.1:{server.server_port}/"

                def install(pem):
                    name, script = dist.install_sh(url, pem, False, self.commit)
                    installer = self.root / name
                    installer.write_text(script)
                    return subprocess.run(["sh", str(installer)], env=env, capture_output=True, text=True, check=True).stdout

                def connect(fast_fail: bool = False):
                    if not fast_fail:
                        return subprocess.run([str(cli), "host", "list"], env=env, capture_output=True, text=True, timeout=25)
                    python = cli.resolve().with_name("python")
                    cmd = "import functools; from labmon import client; client.call = functools.partial(client.call, patience=0); from labmon.__main__ import main; raise SystemExit(main(['host', 'list']))"
                    return subprocess.run([str(python), "-Ic", cmd], env=env, capture_output=True, text=True, timeout=25)

                def strict_connect():
                    python = cli.resolve().with_name("python")
                    command = """import ssl
from labmon.__main__ import main
default_context = ssl.create_default_context
def strict_context(*args, **kwargs):
    ctx = default_context(*args, **kwargs)
    ctx.verify_flags |= ssl.VERIFY_X509_STRICT
    return ctx
ssl.create_default_context = strict_context
raise SystemExit(main(["host", "list"]))
"""
                    return subprocess.run([str(python), "-Ic", command], env=env, capture_output=True, text=True, timeout=25)

                self._assert_first_connection(install, config, connect, requests, certs, home, strict_connect)
            finally:
                server.shutdown()
                thread.join()

    def _assert_first_connection(self, install, config, connect, requests, certs, home, strict_connect):
        hint = install(None)
        self.assertIn("未附 CA", hint)
        self.assertIn("向看板管理员领取", hint)
        self.assertIn(str(config), hint)
        self.assertNotIn("ca", tomllib.loads(config.read_text())["servers"][0])
        failed = connect(fast_fail=True)
        self.assertEqual(2, failed.returncode, failed.stderr)
        self.assertIn("CERTIFICATE_VERIFY_FAILED", failed.stderr)
        self.assertIn("向看板管理员要签发内网入口证书的 CA 公钥", failed.stderr)    # 装好以后连不上时也说清向谁要哪张、写到哪（#96）
        self.assertIn(str(config), failed.stderr)
        self.assertEqual([], requests)

        hint = install(None)
        self.assertIn(str(config.with_suffix(".toml.new")), hint)
        self.assertIn("合并", hint)
        config.unlink()
        pem = (certs / "ca.crt").read_bytes()
        self.assertNotIn("未附 CA", install(pem))
        cert = tomllib.loads(config.read_text())["servers"][0]["ca"]
        saved = home / cert.removeprefix("~/")
        self.assertEqual(pem, saved.read_bytes())
        unauthenticated = connect()
        self.assertEqual(3, unauthenticated.returncode, unauthenticated.stderr)
        self.assertIn("labmon login", unauthenticated.stderr)
        self.assertEqual(["/api/hosts"], requests)
        config.with_name("client.token").write_text("test-token\n")
        authenticated = strict_connect()
        self.assertEqual(0, authenticated.returncode, authenticated.stderr)
        self.assertEqual(["/api/hosts"] * 2, requests)

        saved.write_bytes((certs / "other.crt").read_bytes())
        failed = connect(fast_fail=True)
        self.assertEqual(2, failed.returncode, failed.stderr)
        self.assertIn("CERTIFICATE_VERIFY_FAILED", failed.stderr)
        self.assertEqual(["/api/hosts"] * 2, requests)

    def _host_list_server(self, requests):
        class Board(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                authorized = self.headers.get("Authorization") == "Bearer test-token"
                self.send_response(200 if authorized else 401)
                self.end_headers()
                if authorized:
                    self.wfile.write(b'{"hosts": []}')

            def log_message(self, *_args):
                pass
        return Board

    @unittest.skipUnless(shutil.which("openssl"), "要 openssl 生成测试 CA")
    def test_dual_entry_order_ca_and_validation(self):
        assert self._tpl_certs is not None
        pem = (self._tpl_certs / "ca.crt").read_bytes()

        def extract_toml(script: str) -> str:
            head = "cat > \"$D/client.toml\" <<'LABMON_TOML'\n"
            body = script.split(head, 1)[1].split("LABMON_TOML\n", 1)[0]
            return body

        # 从公网下载，带内网 peer_base：内网排前且绑定 CA，公网排后不钉内网 CA
        _, pub_sh = dist.install_sh(
            "https://tx.example/labmon/", pem, True, self.commit,
            peer_base="https://192.0.2.10:8443",
        )
        self.assertIn("<<'LABMON_CA'", pub_sh)
        pub_toml = extract_toml(pub_sh)
        pub_servers = tomllib.loads(pub_toml)["servers"]
        self.assertEqual(
            ["https://192.0.2.10:8443", "https://tx.example/labmon"],
            [s["url"] for s in pub_servers],
        )
        self.assertTrue(pub_servers[0]["ca"].startswith("~/.config/labmon/ca/labmon-ca-"))
        self.assertNotIn("ca", pub_servers[1])
        self.assertIn("# cert =", pub_toml)

        # 从内网下载，带公网 peer_base：同样内网排前带 CA，公网排后不带 CA
        _, lan_sh = dist.install_sh(
            "https://192.0.2.10:8443/", pem, False, self.commit,
            peer_base="https://tx.example",
        )
        self.assertIn("<<'LABMON_CA'", lan_sh)
        lan_servers = tomllib.loads(extract_toml(lan_sh))["servers"]
        self.assertEqual(
            ["https://192.0.2.10:8443", "https://tx.example"],
            [s["url"] for s in lan_servers],
        )
        self.assertTrue(lan_servers[0]["ca"].startswith("~/.config/labmon/ca/labmon-ca-"))
        self.assertNotIn("ca", lan_servers[1])

        # 去重：规范化后同地址只写一条
        _, dedup_sh = dist.install_sh(
            "https://tx.example/", pem, True, self.commit,
            peer_base="https://TX.EXAMPLE",
        )
        dedup_servers = tomllib.loads(extract_toml(dedup_sh))["servers"]
        self.assertEqual(["https://tx.example"], [s["url"] for s in dedup_servers])
        self.assertNotIn("<<'LABMON_CA'", dedup_sh)

        # 单入口回退：公网单入口不附内网 CA
        _, single_pub = dist.install_sh("https://tx.example/labmon/", pem, True, self.commit)
        self.assertEqual(["https://tx.example/labmon"], [s["url"] for s in tomllib.loads(extract_toml(single_pub))["servers"]])
        self.assertNotIn("<<'LABMON_CA'", single_pub)

        self._assert_invalid_peers()

    def _assert_invalid_peers(self):
        # peer_base 校验：公网必须 https、路径不能含 ..
        for bad_peer, is_pub in (
            ("http://tx.example", False),
            ("https://tx.example/a/../b", False),
            ("https://192.0.2.10:8443/\"", True),
        ):
            with self.subTest(bad_peer=bad_peer, is_pub=is_pub):
                with self.assertRaises(dist.Unavailable):
                    dist.install_sh("https://192.0.2.10:8443/" if not is_pub else "https://tx.example/",
                                    None, is_pub, self.commit, peer_base=bad_peer)

    def test_cli_version_flag(self):
        import contextlib
        import io
        from unittest import mock
        from labmon import __main__ as cli_main

        with mock.patch.object(dist, "version", return_value=self.commit):
            for flag in ("--version", "-V"):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli_main.main([flag])
                self.assertEqual(0, rc)
                self.assertEqual(f"labmon {self.commit}\n", buf.getvalue())

    def test_skill_header_codec_and_limit(self):
        """#432：X-Labmon-Skill-Changed 头只含 ASCII 安全、去重保序的相对文件名且受长度上限保护。"""
        changes = [
            "SKILL.md「排任务」「告警」",
            "新增 colab.md",
            "删了 old.md",
            "SKILL.md（删了「旧节」）",
            "docs/中文,名.md「一节」",
        ]
        encoded = dist.encode_skill_header(changes)
        encoded.encode("ascii")
        self.assertEqual("SKILL.md,colab.md,-old.md,docs/%E4%B8%AD%E6%96%87%2C%E5%90%8D.md", encoded)
        self.assertEqual(["SKILL.md", "colab.md", "删了 old.md", "docs/中文,名.md"], dist.decode_skill_header(encoded))
        self.assertEqual([], dist.decode_skill_header(""))
        self.assertEqual([], dist.decode_skill_header(None))

        # 超过上限时按项截断，不产生超长头
        many = [f"file_{i:03d}.md" for i in range(200)]
        capped = dist.encode_skill_header(many, limit=64)
        self.assertLessEqual(len(capped), 64)
        self.assertTrue(capped.startswith("file_000.md,"))
        self.assertEqual(dist.decode_skill_header(capped)[0], "file_000.md")

    def test_skill_header_preserves_deleted_state_end_to_end(self):
        # #888 复审回归：X-Labmon-Skill-Changed 响应头编码/解码须保留删除状态，串联 stale_hint 绝不要求重读已删文件
        from labmon import client

        entry = self.root / "hdr-data/labmon/skills/lab-experiments"
        with patch.object(dist, "version", return_value="a" * 40), \
                patch.object(dist, "skill_entry", return_value=entry):
            # 1) 仅删除文件：编码带 '-' 前缀，解码还原 '删了 ...'，stale_hint 回退 SKILL.md，绝不指向已删文件路径
            enc_del = dist.encode_skill_header(["删了 retired.md"])
            self.assertEqual("-retired.md", enc_del)
            dec_del = dist.decode_skill_header(enc_del)
            self.assertEqual(["删了 retired.md"], dec_del)
            with patch.object(dist, "installed", return_value=True):
                h_del = client.stale_hint("b" * 40, dec_del)
            self.assertIn("删了 retired.md", h_del)
            self.assertIn(f"重读 {entry / 'SKILL.md'}", h_del)
            self.assertNotIn(str(entry / "retired.md"), h_del)
            with patch.object(dist, "installed", return_value=False):
                h_del_src = client.stale_hint("b" * 40, dec_del)
            self.assertTrue(h_del_src.endswith("重读 SKILL.md"), h_del_src)

            # 2) 删除 + 新增/修改混合：跳过已删文件，仅列出仍存在文件
            enc_mix = dist.encode_skill_header(["SKILL.md「红线」", "删了 retired.md", "新增 alerts.md"])
            self.assertEqual("SKILL.md,-retired.md,alerts.md", enc_mix)
            dec_mix = dist.decode_skill_header(enc_mix)
            with patch.object(dist, "installed", return_value=True):
                h_mix = client.stale_hint("b" * 40, dec_mix)
            self.assertIn(str(entry / "SKILL.md"), h_mix)
            self.assertIn(str(entry / "alerts.md"), h_mix)
            self.assertNotIn(str(entry / "retired.md"), h_mix)

            # 3) 以 '-' 开头的普通文件首字节转义为 %2D，不与删除前缀冲突；删除 '-lead.md' 编码为 '--lead.md'
            enc_lead = dist.encode_skill_header(["-lead.md「一节」"])
            self.assertEqual("%2Dlead.md", enc_lead)
            dec_lead = dist.decode_skill_header(enc_lead)
            self.assertEqual(["-lead.md"], dec_lead)
            with patch.object(dist, "installed", return_value=True):
                h_lead = client.stale_hint("b" * 40, dec_lead)
            self.assertIn(str(entry / "-lead.md"), h_lead)

            enc_lead_del = dist.encode_skill_header(["删了 -lead.md"])
            self.assertEqual("--lead.md", enc_lead_del)
            self.assertEqual(["删了 -lead.md"], dist.decode_skill_header(enc_lead_del))

            # 4) 旧服务端无前缀头向后兼容；孤立 '-' 与非法路径不泄漏
            self.assertEqual(["SKILL.md", "colab.md"], dist.decode_skill_header("SKILL.md,colab.md"))
            self.assertEqual(["SKILL.md"], dist.decode_skill_header("-,SKILL.md"))
            with patch.object(dist, "installed", return_value=True):
                h_bad = client.stale_hint("b" * 40, dist.decode_skill_header("-../escape.md"))
            self.assertIn(f"重读 {entry / 'SKILL.md'}", h_bad)
            self.assertNotIn("escape.md", h_bad.split("重读 ", 1)[1])

    def _check_root_install_scripts_contract(self, repo_root: Path) -> Path:
        sh_path = repo_root / "install.sh"
        ps_path = repo_root / "install.ps1"
        self.assertTrue(sh_path.is_file(), "缺少根目录 install.sh")
        self.assertTrue(ps_path.is_file(), "缺少根目录 install.ps1")
        # bash -n 语法检查与 --help 参数解析
        subprocess.run(["bash", "-n", str(sh_path)], check=True, capture_output=True)
        h = subprocess.run(["bash", str(sh_path), "--help"], check=True, capture_output=True, text=True)
        self.assertIn("--url", h.stdout)
        self.assertIn("--ca-file", h.stdout)
        bad = subprocess.run(["bash", str(sh_path), "--unknown-flag"], capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2)
        # install.ps1 关键跨平台契约核对（保留 UTF-8 BOM 兼容 powershell -File，一键命令剥离 BOM 兼容 PS 5.1，JSON 传参并复用唯一 labmon.dist --bootstrap-json）
        ps_raw = ps_path.read_bytes()
        self.assertTrue(ps_raw.startswith(b"\xef\xbb\xbf"), "install.ps1 必须保留 UTF-8 BOM 以兼容 PS 5.1 powershell -File 中文读取")
        ps_text = ps_raw.decode("utf-8-sig")
        for kw in ("[string]$Url", "[string]$CaFile", "ConvertTo-Json", "--bootstrap-json", "labmon.dist", "labmon login", ".TrimStart([char]0xFEFF)", '@("py", "-3")', "-ExecutionPolicy Bypass"):
            self.assertIn(kw, ps_text)
        sh_text = sh_path.read_text(encoding="utf-8")
        self.assertIn("python3.14", sh_text)
        self.assertIn("import venv, ensurepip", sh_text)
        # #818：全仓 [scriptblock]::Create 一键命令均须剥离 UTF-8 BOM
        for rel in ("install.ps1", "labmon/overview_js/account.js", "docs/api.md"):
            txt = (repo_root / rel).read_text(encoding="utf-8-sig")
            self.assertIn("[scriptblock]::Create((irm ", txt, rel)
            self.assertIn(".TrimStart([char]0xFEFF)))", txt, rel)
            self.assertNotIn("install.ps1)))", txt, f"{rel} 存在未剥离 BOM 的旧版一键安装命令")
        return sh_path

    def _check_install_sh_e2e(self, sh_path: Path) -> dict[str, str]:
        # 端到端执行 install.sh：验证复用 dist.wheel + dist.install_wheel 后 installed() == True、version() == commit、skill sync 成功、已有 client.toml 不被覆盖
        home = self.root / "sh_home"
        (home / ".claude").mkdir(parents=True)
        (home / ".cursor").mkdir(parents=True)
        self._seed_readonly_venv(home / ".local/share")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update({"HOME": str(home), "XDG_DATA_HOME": str(home / ".local/share"),
                    "SHELL": "/bin/zsh", "PATH": "/usr/bin:/bin",
                    "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "PYTHON": sys.executable})
        env.pop("LABMON_CLIENT", None)
        res = subprocess.run(
            ["bash", str(sh_path), "--repo", str(self.repo), "--url", "https://192.0.2.10:8443/"],
            env=env, capture_output=True, text=True, check=True,
        )
        self.assertIn(f"labmon {self.commit}", res.stdout)
        # #824：PATH 不含 ~/.local/bin 时按 $SHELL 输出可复制写入 ~/.zshrc 命令与绝对路径登录兜底
        self.assertIn(">> $HOME/.zshrc && source $HOME/.zshrc", res.stdout)
        self.assertIn("~/.local/bin/labmon login", res.stdout)
        # #824：缺 python3-venv（ensurepip）时输出清晰中文安装提示而非 traceback
        fake_py = self.root / "no_venv_py.sh"
        fake_py.write_text(
            f'#!/bin/sh\nif [ "$1" = "-Ic" ]; then exit 1; fi\nexec "{sys.executable}" "$@"\n',
            encoding="utf-8",
        )
        fake_py.chmod(0o755)
        no_venv = subprocess.run(
            ["bash", str(sh_path), "--repo", str(self.repo), "--url", "https://192.0.2.10:8443/"],
            env={**env, "PYTHON": str(fake_py)}, capture_output=True, text=True,
        )
        self.assertEqual(no_venv.returncode, 1)
        self.assertIn("python3-venv", no_venv.stderr)
        self.assertNotIn("Traceback", no_venv.stderr)
        cli = home / ".local/bin/labmon"
        self.assertTrue(cli.is_symlink())
        chk = subprocess.run(
            [str(cli.resolve().parent / "python"), "-Ic",
             "from labmon import dist; print(dist.installed(), dist.version())"],
            env=env, capture_output=True, text=True, check=True,
        )
        self.assertEqual(chk.stdout.strip(), f"True {self.commit}")
        self.assertTrue((home / ".claude/skills/lab-experiments/SKILL.md").is_file())
        self.assertTrue((home / ".cursor/skills/lab-experiments/SKILL.md").is_file())
        conf = home / ".config/labmon/client.toml"
        self.assertIn('url = "https://192.0.2.10:8443"', conf.read_text(encoding="utf-8"))
        # 已有证书配置时二次运行增量保留，绝不覆盖
        conf.write_text('[[servers]]\nurl = "https://192.0.2.10:8443"\ncert = "/tmp/my.crt"\nkey = "/tmp/my.key"\n', encoding="utf-8")
        subprocess.run(
            ["bash", str(sh_path), "--repo", str(self.repo), "--url", "https://192.0.2.10:8443/", "--public-url", "https://board.example/pfx/"],
            env=env, capture_output=True, text=True, check=True,
        )
        merged = tomllib.loads(conf.read_text(encoding="utf-8"))
        self.assertEqual(len(merged["servers"]), 2)
        self.assertEqual(merged["servers"][0]["cert"], "/tmp/my.crt")
        self.assertEqual(merged["servers"][1]["url"], "https://board.example/pfx")
        return env

    def _check_win_entry_and_skill_fallback(self, repo_root: Path, env: dict[str, str]) -> None:
        # 模拟 Windows 无 fcntl 环境：labmon.__main__ 可导入且 --version 正常返回 0
        win_probe = subprocess.run(
            [sys.executable, "-c",
             "import builtins, io, contextlib\n"
             "orig = builtins.__import__\n"
             "def hook(name, *a, **kw):\n"
             "    if name == 'fcntl': raise ImportError('no fcntl on win')\n"
             "    return orig(name, *a, **kw)\n"
             "builtins.__import__ = hook\n"
             "import labmon.__main__ as m\n"
             "buf = io.StringIO()\n"
             "with contextlib.redirect_stdout(buf): rc = m.main(['--version'])\n"
             "assert rc == 0 and buf.getvalue().startswith('labmon ')\n"],
            env={**env, "PYTHONPATH": str(repo_root)}, capture_output=True, text=True, check=True,
        )
        self.assertEqual(win_probe.returncode, 0)
        self._check_win_launchers()
        self._check_win_config()

    def _check_win_launchers(self):
        # dist.resolve_fixed 解析 Windows 历史 .cmd 与新版原生 .exe 固定入口均返回实际版本可执行文件
        fake_exe = self.root / "versions" / self.commit / "Scripts" / "labmon.exe"
        fake_exe.parent.mkdir(parents=True, exist_ok=True)
        fake_exe.write_text("exe", encoding="utf-8")
        bin_dir = self.root / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        fake_cmd = bin_dir / "labmon.cmd"
        fake_cmd.write_text(f'@echo off\r\n"{fake_exe}" %*\r\n', encoding="utf-8")
        resolved = dist.resolve_fixed(fake_cmd)
        self.assertEqual(resolved, fake_exe.resolve())
        self.assertEqual(resolved.parent.parent.name, self.commit)
        # #824：Windows 优先放置原生 labmon.exe（清理旧 labmon.cmd），无软链权限时走硬链/复制并经 .labmon-target 精确定位
        with patch.object(Path, "symlink_to", side_effect=OSError("no symlink privilege")):
            win_fixed = dist._install_win_entry(bin_dir, fake_exe)
        self.assertEqual(win_fixed, bin_dir / "labmon.exe")
        self.assertTrue(win_fixed.is_file())
        self.assertFalse(fake_cmd.exists())
        self.assertEqual(dist.resolve_fixed(win_fixed), fake_exe.resolve())
        self.assertTrue(dist.path_entry_points_to_fixed(win_fixed, win_fixed))
        # 原生 .exe 无法放置时回退加固后的 labmon.cmd（含 DisableDelayedExpansion）
        fb_dir = self.root / "bin_fb"
        fb_dir.mkdir(parents=True, exist_ok=True)
        with (patch.object(Path, "symlink_to", side_effect=OSError("no symlink")),
              patch.object(os, "link", side_effect=OSError("no hardlink")),
              patch.object(shutil, "copy2", side_effect=OSError("blocked exe copy"))):
            fb_fixed = dist._install_win_entry(fb_dir, fake_exe)
        self.assertEqual(fb_fixed, fb_dir / "labmon.cmd")
        self.assertIn("setlocal DisableDelayedExpansion", fb_fixed.read_text(encoding="utf-8"))
        self.assertEqual(dist.resolve_fixed(fb_fixed), fake_exe.resolve())
        # 已有旧 labmon.exe 且替换与改名均报 PermissionError 时，明确抛 Unavailable 而不静默写 labmon.cmd 假报成功
        locked_dir = self.root / "bin_locked"
        locked_dir.mkdir(parents=True, exist_ok=True)
        old_exe = self.root / "versions" / ("0" * 40) / "Scripts" / "labmon.exe"
        old_exe.parent.mkdir(parents=True, exist_ok=True)
        old_exe.write_text("old-exe", encoding="utf-8")
        with patch.object(Path, "symlink_to", side_effect=OSError("no symlink")):
            dist._install_win_entry(locked_dir, old_exe)
        with (patch.object(Path, "symlink_to", side_effect=OSError("no symlink")),
              patch.object(Path, "replace", side_effect=PermissionError("locked by running process"))):
            with self.assertRaises(dist.Unavailable):
                dist._install_win_entry(locked_dir, fake_exe)
        self.assertFalse((locked_dir / "labmon.cmd").exists(), "旧 exe 仍在时不应写入被遮蔽的 labmon.cmd")
        self.assertEqual(dist.resolve_fixed(locked_dir / "labmon.exe"), old_exe.resolve())

    def _check_win_config(self):
        # 模拟 Windows 无 os.fchmod：write_atomic(..., mode=0o600) 与 upsert_client_toml 正常写入
        import types
        from labmon import state as ST
        win_conf = self.root / "win_conf/client.toml"
        fake_os = types.SimpleNamespace(**{k: getattr(os, k) for k in dir(os) if k != "fchmod"})
        with patch.object(ST, "os", fake_os):
            dist.upsert_client_toml(url="https://board.example/pfx/", conf_path=win_conf, source="install.ps1")
        self.assertIn('url = "https://board.example/pfx"', win_conf.read_text(encoding="utf-8"))
        # client.servers() 显式按 UTF-8 读取含中文注释的 client.toml（即使默认 locale 非 UTF-8）
        from labmon import client as CL
        with patch.dict(os.environ, {"LABMON_CLIENT": str(win_conf)}):
            self.assertEqual([s["url"] for s in CL.servers()], ["https://board.example/pfx"])

    def _check_ca_cert_and_rel_ca_file(self, sh_path: Path, env: dict[str, str]) -> None:
        # dist.ca_cert 拒绝私钥与非法内容
        with self.assertRaises(dist.Unavailable):
            dist.ca_cert(b"-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n")
        if shutil.which("openssl") and self._tpl_certs is not None:
            ca_crt = self.root / "ca_only.crt"
            shutil.copy2(self._tpl_certs / "ca.crt", ca_crt)
            pem = ca_crt.read_bytes()
            self.assertEqual(dist.ca_cert(pem), pem)
            # 相对路径 --ca-file ./ca_only.crt 在切换目录前正确解析
            rel_home = self.root / "rel_ca_home"
            self._seed_readonly_venv(rel_home / ".local/share")
            rel_env = {**env, "HOME": str(rel_home), "XDG_DATA_HOME": str(rel_home / ".local/share")}
            subprocess.run(
                ["bash", str(sh_path), "--repo", str(self.repo), "--url", "https://192.0.2.10:8443/", "--ca-file", "./ca_only.crt"],
                cwd=str(self.root), env=rel_env, capture_output=True, text=True, check=True,
            )
            rel_conf = tomllib.loads((rel_home / ".config/labmon/client.toml").read_text(encoding="utf-8"))
            self.assertTrue(Path(rel_conf["servers"][0]["ca"]).is_file())

    @skip_on_windows("依赖 POSIX bash 客户端安装脚本")
    def test_ca_cert_validation_and_root_install_scripts(self):
        """#477：dist.ca_cert 仅放行纯 PEM 公钥；根目录 install.sh 语法与参数解析正确，install.ps1 与 client.toml 路径一致。"""
        reason = check_requires(("bash", "posix"))
        if reason:
            self.skipTest(reason)
        repo_root = Path(__file__).resolve().parent.parent
        sh_path = self._check_root_install_scripts_contract(repo_root)
        env = self._check_install_sh_e2e(sh_path)
        self._check_win_entry_and_skill_fallback(repo_root, env)
        self._check_ca_cert_and_rel_ca_file(sh_path, env)

    def test_skill_probe_handles_untrusted_mount_oserror(self):
        """#499：Windows 下遇到不受信任装入点（如 WinError 448）或 EACCES OSError 时，skill 体检与同步不中断主命令。"""
        import errno

        home, data = self.root / "win448-home", self.root / "win448-data"
        (home / ".claude/skills").mkdir(parents=True)
        (home / ".agents/skills").mkdir(parents=True)
        (home / ".gemini/config/skills").mkdir(parents=True)

        c = "d" * 40
        venv = data / "labmon/versions" / c
        pkg = venv / "lib/python3.11/site-packages/labmon"
        src = pkg / "skills/lab-experiments"
        src.mkdir(parents=True)
        (pkg / "_build.py").write_text(f'COMMIT = "{c}"\n', encoding="utf-8")
        (src / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
        fixed = data / "labmon/skills/lab-experiments"
        fixed.parent.mkdir(parents=True)
        fixed.symlink_to(src)

        err_448 = OSError(errno.EACCES, "无法遍历不受信任的装入点")
        err_perm = OSError(errno.EACCES, "权限不足")

        # 1) _entry_state：软链 exists() 抛 OSError -> broken + error
        claude_link = home / ".claude/skills/lab-experiments"
        claude_link.symlink_to(fixed)
        orig_exists = Path.exists

        self._assert_broken_links(claude_link, fixed, err_448, orig_exists, err_perm)
        # 3) _entry_state：非软链 NTFS Junction（is_symlink=False）上 is_dir() 抛 OSError -> broken + error
        bad_junc = home / ".agents/skills/lab-experiments"
        bad_junc.mkdir()
        orig_is_dir = Path.is_dir

        def bad_junc_is_dir(p):
            if p == bad_junc:
                raise err_448
            return orig_is_dir(p)

        win_copy = self._assert_unreadable_dirs(bad_junc_is_dir, bad_junc, fixed, home, err_perm, claude_link, err_448, orig_is_dir)
        self._assert_link_repair(win_copy, claude_link, home, data, bad_junc_is_dir, src, fixed, err_448, orig_exists, bad_junc)
        self._assert_probe_errors(fixed, src, bad_junc, err_448)

    def _assert_broken_links(self, claude_link, fixed, err_448, orig_exists, err_perm):
        def bad_exists(p):
            if p == claude_link:
                raise err_448
            return orig_exists(p)

        with patch.object(Path, "exists", bad_exists):
            st = dist._entry_state(claude_link, fixed)
        self.assertEqual(st["status"], "broken")
        self.assertEqual(st["target"], str(fixed))
        self.assertIn("无法遍历不受信任的装入点", st["error"])

        # 2) _entry_state：软链子文件 SKILL.md 的 is_file() 抛 OSError -> broken + error
        orig_is_file = Path.is_file

        def bad_skill_is_file(p):
            if p == claude_link / "SKILL.md":
                raise err_perm
            return orig_is_file(p)

        with patch.object(Path, "is_file", bad_skill_is_file):
            st = dist._entry_state(claude_link, fixed)
        self.assertEqual(st["status"], "broken")
        self.assertIn("权限不足", st["error"])

    def _assert_unreadable_dirs(self, bad_junc_is_dir, bad_junc, fixed, home, err_perm, claude_link, err_448, orig_is_dir):
        with patch.object(Path, "is_dir", bad_junc_is_dir):
            st = dist._entry_state(bad_junc, fixed)
        self.assertEqual(st["status"], "broken")
        self.assertIsNone(st["target"])
        self.assertIn("无法遍历不受信任的装入点", st["error"])

        # 4) _entry_state：Windows 托管副本在 _managed_sig() 读取/遍历抛 OSError -> broken + error
        win_copy = home / ".gemini/config/skills/lab-experiments"
        win_copy.mkdir()
        (win_copy / dist.MANAGED_SKILL_MARK).write_text("sig\n", encoding="utf-8")
        (win_copy / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
        with patch.object(dist, "_is_win", return_value=True), \
                patch.object(dist, "_managed_sig", side_effect=err_perm):
            st = dist._entry_state(win_copy, fixed)
        self.assertEqual(st["status"], "broken")
        self.assertEqual(st["target"], str(fixed))
        self.assertIn("权限不足", st["error"])

        # 5) _skill_entries：单个客户端目录 is_dir() 抛 OSError 时跳过，不影响其余客户端
        def bad_claude_root(p):
            if p == home / ".claude":
                raise err_448
            return orig_is_dir(p)

        with patch.object(Path, "home", return_value=home), patch.object(Path, "is_dir", bad_claude_root):
            found = dist._skill_entries()
        self.assertNotIn(claude_link, found)
        self.assertIn(win_copy, found)
        return win_copy

    def _assert_link_repair(self, win_copy, claude_link, home, data, bad_junc_is_dir, src, fixed, err_448, orig_exists, bad_junc):
        # 6) _link_skill：单入口 OSError 隔离——软链 exists() 抛 OSError 按断链自动修复，非软链坏装入点输出可读提示并继续同步其余入口
        shutil.rmtree(win_copy)
        claude_link.unlink()
        claude_link.symlink_to(self.root / "untrusted-target")
        repaired = {"done": False}

        def bad_link_exists(p):
            if p == claude_link and not repaired["done"]:
                raise err_448
            return orig_exists(p)

        orig_sync_dir = dist._sync_dir

        def track_sync(dst, s):
            if dst == claude_link:
                repaired["done"] = True
            return orig_sync_dir(dst, s)

        with patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": str(data)}), \
                patch.object(Path, "home", return_value=home), \
                patch.object(Path, "exists", bad_link_exists), \
                patch.object(Path, "is_dir", bad_junc_is_dir), \
                patch.object(dist, "_sync_dir", track_sync):
            notes = dist._link_skill(src)
        self.assertEqual(claude_link.readlink(), fixed)
        self.assertTrue(any("已自动修复断链" in n and str(claude_link) in n and "无法遍历不受信任的装入点" in n for n in notes))
        self.assertTrue(any("无法访问" in n and str(bad_junc) in n and "无法遍历不受信任的装入点" in n for n in notes))
        self.assertEqual(win_copy.readlink(), fixed)

    def _assert_probe_errors(self, fixed, src, bad_junc, err_448):
        # 7) skill_status_lines / skill_problem_hint 透出简短 error 原因，且外层对意外 OSError 兜底不抛出
        sample = {
            "fixed": {"path": str(fixed), "status": "ok", "target": str(src)},
            "entries": [{"path": str(bad_junc), "status": "broken", "target": None, "error": "无法遍历不受信任的装入点"}],
            "ok": False,
        }
        lines = dist.skill_status_lines(sample)
        self.assertTrue(any("断链：无法遍历不受信任的装入点" in line for line in lines))
        with patch.object(dist, "installed", return_value=True):
            hint_inst = dist.skill_problem_hint(sample)
        self.assertIn("断链：无法遍历不受信任的装入点", hint_inst)
        with patch.object(dist, "installed", return_value=False):
            hint_dev = dist.skill_problem_hint(sample)
        self.assertIn("无法遍历不受信任的装入点", hint_dev)

        with patch.object(dist, "skill_status", side_effect=err_448):
            fb_lines = dist.skill_status_lines()
            fb_hint = dist.skill_problem_hint()
        self.assertTrue(any("体检失败" in line and "无法遍历不受信任的装入点" in line for line in fb_lines))
        self.assertIn("无法遍历不受信任的装入点", fb_hint)


class SkillBilingualTest(SmallTest):
    def test_empty_skill_home_hint(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # 未检测到任何 AI 客户端时，skill_status_lines 列出 ~/.cursor 并提醒 labmon skill sync
        empty_home = root / "empty_ai_home"
        empty_home.mkdir()
        with patch.object(Path, "home", return_value=empty_home), patch.dict(os.environ, {"XDG_DATA_HOME": str(empty_home / "data")}):
            empty_lines = "\n".join(dist.skill_status_lines())
        self.assertIn("~/.cursor", empty_lines)
        self.assertIn("labmon skill sync", empty_lines)

    def test_win_skill_copy(self):
        self.assertIn("skills/lab-experiments", dist.MIRROR)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # Windows 无软链权限回退复制：托管副本随版本自动更新、保留相对文档引用、不覆盖非托管固定入口，且漂移时 skill_status 报 stale_copy
        win_home = root / "win_home"
        (win_home / ".claude").mkdir(parents=True)
        pkg1 = root / "pkg_v1"
        pkg2 = root / "pkg_v2"
        for pkg, tag in ((pkg1, "v1"), (pkg2, "v2")):
            (pkg / "skills/lab-experiments").mkdir(parents=True)
            (pkg / "docs").mkdir(parents=True)
            for rel in ("README.en.md", "docs/onboarding.en.md"):
                (pkg / rel).write_text(tag, encoding="utf-8")
            (pkg / "README.md").write_text(f"# README {tag}\n", encoding="utf-8")
            (pkg / "docs/api.md").write_text(f"# API {tag}\n", encoding="utf-8")
            (pkg / "skills/lab-experiments/onboarding.md").write_text(tag, encoding="utf-8")
            (pkg / "skills/lab-experiments/SKILL.md").write_text(
                f"# {tag}\n参见 [接口](../../docs/api.md) 与 [总览](../../README.md) [Guide](../../README.en.md) [Setup](../../docs/onboarding.en.md)\n", encoding="utf-8"
            )
        v1 = pkg1 / "skills/lab-experiments"
        v2 = pkg2 / "skills/lab-experiments"
        with (patch.object(dist, "_is_win", return_value=True),
              patch.object(Path, "home", return_value=win_home),
              patch.dict(os.environ, {"XDG_DATA_HOME": str(win_home / "data")}),
              patch.object(Path, "symlink_to", side_effect=OSError("no symlink privilege"))):
            # 非托管固定入口在未传 force 时绝不被覆盖
            fixed_dir = win_home / "data/labmon/skills/lab-experiments"
            fixed_dir.mkdir(parents=True)
            (fixed_dir / "custom.txt").write_text("user-owned", encoding="utf-8")
            warn_notes = dist._link_skill(v1)
            self.assertTrue(any("已被占用" in n for n in warn_notes))
            self.assertTrue((fixed_dir / "custom.txt").is_file())
            shutil.rmtree(fixed_dir)
            # 正常安装与自动更新
            dist._link_skill(v1)
            client_skill = win_home / ".claude/skills/lab-experiments"
            self.assertIn("_refs/docs/api.md", (client_skill / "SKILL.md").read_text(encoding="utf-8"))
            self.assertTrue((client_skill / "_refs/docs/api.md").is_file())
            self.assertTrue((client_skill / "_refs/README.md").is_file())
            for rel in ("README.en.md", "docs/onboarding.en.md"):
                self.assertIn(f"(_refs/{rel})", (client_skill / "SKILL.md").read_text(encoding="utf-8"))
                self.assertEqual((client_skill / "_refs" / rel).read_text(encoding="utf-8"), "v1")
            self.assertTrue(dist.skill_status()["ok"])
            # 更新为 v2：无需 force 自动同步刷新固定入口与客户端托管副本
            dist._link_skill(v2)
            self.assertIn("# v2", (client_skill / "SKILL.md").read_text(encoding="utf-8"))
            for rel in ("README.en.md", "docs/onboarding.en.md"):
                self.assertEqual((client_skill / "_refs" / rel).read_text(encoding="utf-8"), "v2")
            self.assertEqual((client_skill / "onboarding.md").read_text(encoding="utf-8"), "v2")
            self.assertIn("# API v2", (client_skill / "_refs/docs/api.md").read_text(encoding="utf-8"))
            self.assertTrue(dist.skill_status()["ok"])
            # 若客户端副本停留在旧版本，skill_status 报告 stale_copy
            (client_skill / dist.MANAGED_SKILL_MARK).write_text("outdated-sig\n", encoding="utf-8")
            st_drift = dist.skill_status()
            self.assertFalse(st_drift["ok"])
            self.assertEqual(st_drift["entries"][0]["status"], "stale_copy")

    def test_skill_diff_summary_bilingual_priority(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old, new = root / "before", root / "after"
        old.mkdir()
        new.mkdir()
        en = "Non-negotiable rules"
        for before, after in ((None, en), ("普通", en), (en, en), (en, None), ("红线", en), (en, "红线")):
            with self.subTest(before=before, after=after):
                if before:
                    (old / "SKILL.md").write_text(f"## Intro\nold\n## {before}\nprevious", encoding="utf-8")
                (new / "SKILL.md").write_text("## Intro\nnew" + (f"\n## {after}\nupdated" if after else ""), encoding="utf-8")
                lines = dist.skill_diff_summary(old, new)
                self.assertIn(f"「{after or before}」", lines[0])
                self.assertTrue(lines[0].endswith("+ updated" if after else "- 整节已删除"))
                if before in (en, "红线") and after and before != after:
                    self.assertIn(f"「{before}」] - 整节已删除", lines[1])


class WinLinkNormalizationTest(SmallTest):
    """#1299：Windows 长路径前缀（\\\\?\\ / \\\\?\\UNC\\）、相对软链与 NTFS Junction 的统一识别与安全移除。"""

    def test_strip_prefix_normalize_and_same_path(self):
        fixed_w = PureWindowsPath(r"C:\Users\Alice\AppData\Local\labmon\skills\lab-experiments")
        link_w = PureWindowsPath(r"C:\Users\Alice\.claude\skills\lab-experiments")
        unc_w = PureWindowsPath(r"\\Server\Share\labmon\skills\lab-experiments")

        self.assertEqual(dist.strip_win_long_prefix(r"\\?\C:\Users\Alice\dir"), r"C:\Users\Alice\dir")
        self.assertEqual(dist.strip_win_long_prefix(r"\??\d:\foo"), r"d:\foo")
        self.assertEqual(dist.strip_win_long_prefix(r"\\?\UNC\Server\Share\dir"), r"\\Server\Share\dir")
        self.assertEqual(dist.strip_win_long_prefix(r"\??\unc\Server\Share\dir"), r"\\Server\Share\dir")
        vol = r"\\?\Volume{01234567-89ab-cdef-0123-456789abcdef}\foo"
        self.assertEqual(dist.strip_win_long_prefix(vol), vol)

        norm_drive = dist.normalize_link_target(link_w, r"\\?\c:\users\alice\AppData\Local\labmon\skills\lab-experiments")
        self.assertFalse(norm_drive.startswith(r"\\?"))
        self.assertTrue(dist.same_path(norm_drive, fixed_w))

        norm_unc = dist.normalize_link_target(link_w, r"\\?\UNC\server\share\labmon\skills\lab-experiments\\")
        self.assertEqual(norm_unc, r"\\server\share\labmon\skills\lab-experiments")
        self.assertTrue(dist.same_path(norm_unc, unc_w))

        norm_rel = dist.normalize_link_target(link_w, r"..\..\AppData\Local\labmon\skills\lab-experiments")
        self.assertTrue(dist.same_path(norm_rel, fixed_w))
        self.assertFalse(dist.same_path("/tmp/A/b", "/tmp/a/b", win=False))
        self.assertTrue(dist.same_path("/tmp/A/x/../b/", "/tmp/A/b", win=False))

        ver = "a" * 40
        v_dir = PureWindowsPath(r"c:/users/alice/appdata/local/labmon/versions")
        exe_p = PureWindowsPath(rf"\\?\C:\Users\Alice\AppData\Local\labmon\versions\{ver}\Scripts\labmon.exe")
        self.assertEqual(dist._version_dir(exe_p, v_dir), ver)
        self.assertIsNone(dist._version_dir(PureWindowsPath(r"C:\Users\Alice\other\versions2\abc"), v_dir))

    def test_entry_state_win_extended_prefix_unc_and_relative_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fixed = root / "fixed"
            fixed.mkdir()
            (fixed / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
            link = root / "clients" / ".claude" / "skills" / "lab-experiments"
            link.parent.mkdir(parents=True)
            link.symlink_to(os.path.relpath(fixed, link.parent))

            # POSIX 相对软链：自动按 link.parent 展开并与 fixed 判定等价
            st_rel = dist._entry_state(link, fixed)
            self.assertEqual(st_rel["status"], "ok")

            # Windows 软链：os.readlink 返回 \\?\C:\... 与 \\?\UNC\... 均正常识别且展示 target 剥离 \\?\
            win_fixed = PureWindowsPath(r"C:\Users\Alice\AppData\Local\labmon\skills\lab-experiments")
            with patch.object(dist, "_is_win", return_value=True), \
                    patch.object(os, "readlink", return_value=r"\\?\c:\users\alice\AppData\Local\labmon\skills\lab-experiments"):
                st_win = dist._entry_state(link, win_fixed)  # type: ignore[arg-type]
            self.assertEqual(st_win["status"], "ok")
            self.assertEqual(st_win["target"], r"c:\users\alice\AppData\Local\labmon\skills\lab-experiments")

            unc_fixed = PureWindowsPath(r"\\Filesrv\Lab\labmon\skills\lab-experiments")
            with patch.object(dist, "_is_win", return_value=True), \
                    patch.object(os, "readlink", return_value=r"\\?\UNC\filesrv\lab\labmon\skills\lab-experiments"):
                st_unc = dist._entry_state(link, unc_fixed)  # type: ignore[arg-type]
            self.assertEqual(st_unc["status"], "ok")
            self.assertEqual(st_unc["target"], r"\\filesrv\lab\labmon\skills\lab-experiments")

            with patch.object(dist, "_is_win", return_value=True), \
                    patch.object(os, "readlink", return_value=r"\\?\C:\Other\lab-experiments"):
                st_ext = dist._entry_state(link, win_fixed)  # type: ignore[arg-type]
            self.assertEqual(st_ext["status"], "stale_copy")
            self.assertEqual(st_ext["target"], r"C:\Other\lab-experiments")

    def test_win_junction_matching_fixed_ok(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, data = root / "home", root / "data"
            src = root / "src"
            src.mkdir()
            (src / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
            fixed = data / "labmon" / "skills" / "lab-experiments"
            fixed.parent.mkdir(parents=True)
            fixed.symlink_to(src)
            junc = home / ".claude" / "skills" / "lab-experiments"
            junc.mkdir(parents=True)
            (junc / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
            orig_readlink = os.readlink

            def fake_readlink_match(p):
                return str(fixed) if Path(p) == junc else orig_readlink(p)

            # Python 3.11 路径（无 os.path.isjunction）：靠 os.readlink 兜底识别指向 fixed 的 NTFS Junction
            with patch.object(dist, "_is_win", return_value=True), \
                    patch.object(os.path, "isjunction", None, create=True), \
                    patch.object(os, "readlink", side_effect=fake_readlink_match), \
                    patch.object(Path, "home", return_value=home), \
                    patch.dict(os.environ, {"XDG_DATA_HOME": str(data)}):
                self.assertTrue(dist.is_junction(junc))
                st_ok = dist._entry_state(junc, fixed)
                self.assertEqual(st_ok["status"], "ok")
                self.assertFalse((st_ok["target"] or "").startswith(r"\\?"))
                self.assertEqual(dist._link_skill(src), [])

    def test_win_external_junction_force_overwrite_uses_rmdir(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, data = root / "home", root / "data"
            src = root / "src"
            src.mkdir()
            (src / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
            fixed = data / "labmon" / "skills" / "lab-experiments"
            fixed.parent.mkdir(parents=True)
            fixed.symlink_to(src)
            junc = home / ".claude" / "skills" / "lab-experiments"
            junc.mkdir(parents=True)
            (junc / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
            other = root / "external_skill"
            other.mkdir()
            (other / "precious.txt").write_text("keep-me", encoding="utf-8")
            orig_readlink, real_rmdir = os.readlink, os.rmdir
            rmdir_calls: list[Path] = []

            def fake_rmdir(p):
                rmdir_calls.append(Path(p))
                if Path(p) == junc:
                    (junc / "SKILL.md").unlink(missing_ok=True)
                real_rmdir(p)

            def fake_readlink_ext(p):
                return str(other) if Path(p) == junc else orig_readlink(p)

            with patch.object(dist, "_is_win", return_value=True), \
                    patch.object(os.path, "isjunction", side_effect=lambda p: Path(p) == junc, create=True), \
                    patch.object(os, "readlink", side_effect=fake_readlink_ext), \
                    patch.object(os, "rmdir", side_effect=fake_rmdir), \
                    patch.object(shutil, "rmtree", side_effect=AssertionError("绝不能对 Junction 调用 shutil.rmtree")), \
                    patch.object(Path, "home", return_value=home), \
                    patch.dict(os.environ, {"XDG_DATA_HOME": str(data)}):
                self.assertEqual(dist._entry_state(junc, fixed)["status"], "stale_copy")
                warn = dist._link_skill(src, force=False)
                self.assertTrue(any("已有" in n and "没改" in n for n in warn))
                forced = dist._link_skill(src, force=True)
                self.assertIn(junc, rmdir_calls)
                self.assertTrue(any("已强制覆盖" in n for n in forced))
                self.assertTrue((other / "precious.txt").is_file())

    def test_remove_path_junction_uses_rmdir_never_rmtree(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            junc = root / "junc_dir"
            junc.mkdir()
            (junc / "inside.txt").write_text("do-not-recurse", encoding="utf-8")
            plain = root / "plain_dir"
            plain.mkdir()
            (plain / "f.txt").write_text("plain", encoding="utf-8")
            removed: list[Path] = []

            def fake_readlink(p):
                if Path(p) == junc:
                    return r"\\?\C:\target\dir"
                raise OSError(errno.EINVAL, "not a link")

            # Python 3.11 兜底与断链 Junction（is_dir=False）均走 os.rmdir，不走 shutil.rmtree / unlink
            with patch.object(dist, "_is_win", return_value=True), \
                    patch.object(os.path, "isjunction", None, create=True), \
                    patch.object(os, "readlink", side_effect=fake_readlink), \
                    patch.object(os, "rmdir", side_effect=lambda p: removed.append(Path(p))), \
                    patch.object(shutil, "rmtree", side_effect=AssertionError("Junction 禁止走 rmtree")):
                dist._remove_path(junc)
                with patch.object(Path, "is_dir", return_value=False):
                    dist._remove_path(junc)
            self.assertEqual(removed, [junc, junc])
            self.assertTrue((junc / "inside.txt").is_file())

            # 普通目录仍正常走 shutil.rmtree
            with patch.object(dist, "_is_win", return_value=True), \
                    patch.object(os.path, "isjunction", return_value=False, create=True), \
                    patch.object(os, "readlink", side_effect=OSError(errno.EINVAL, "not a link")):
                dist._remove_path(plain)
            self.assertFalse(plain.exists())

    def test_path_entry_points_to_fixed_and_ensure_skill_win_prefix(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fixed = root / "bin" / "labmon"
            fixed.parent.mkdir(parents=True)
            fixed.write_text("bin", encoding="utf-8")
            entry = root / "path" / "labmon"
            entry.parent.mkdir(parents=True)
            entry.symlink_to(os.path.relpath(fixed, entry.parent))
            self.assertTrue(dist.path_entry_points_to_fixed(entry, fixed))

            win_fixed = PureWindowsPath(r"C:\Users\Alice\AppData\Local\labmon\bin\labmon.exe")
            with patch.object(dist, "_is_win", return_value=True), \
                    patch.object(os, "readlink", return_value=r"\\?\c:\users\alice\AppData\Local\labmon\bin\labmon.exe"):
                self.assertTrue(dist.path_entry_points_to_fixed(entry, win_fixed))  # type: ignore[arg-type]
            with patch.object(dist, "_is_win", return_value=True), \
                    patch.object(os, "readlink", return_value=r"\\?\UNC\srv\share\labmon.exe"):
                self.assertTrue(dist.path_entry_points_to_fixed(entry, PureWindowsPath(r"\\SRV\Share\labmon.exe")))  # type: ignore[arg-type]
                self.assertFalse(dist.path_entry_points_to_fixed(entry, win_fixed))  # type: ignore[arg-type]

            # ensure_skill 在 Windows 下遇到 resolve_fixed 与 _venv_root 大小写/\\?\ 差异时仍正确触发 _link_skill
            v_root = PureWindowsPath(r"C:\Users\Alice\AppData\Local\labmon\versions\aaaa")
            exe_with_prefix = PureWindowsPath(r"\\?\c:\users\alice\appdata\local\labmon\versions\aaaa\Scripts\labmon.exe")
            with patch.object(dist, "installed", return_value=True), \
                    patch.object(dist, "_is_win", return_value=True), \
                    patch.object(dist, "_data_root", return_value=root), \
                    patch.object(dist, "_venv_root", return_value=v_root), \
                    patch.object(dist, "_win_fixed_entry", return_value=fixed), \
                    patch.object(dist, "resolve_fixed", return_value=exe_with_prefix), \
                    patch.object(dist, "_link_skill", return_value=["ok"]) as link_mock:
                self.assertEqual(dist.ensure_skill(), ["ok"])
                link_mock.assert_called_once()
