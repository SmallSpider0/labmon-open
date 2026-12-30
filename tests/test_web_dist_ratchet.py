"""预构建岛的发布内容、体积与源码边界。"""
import gzip
import hashlib
import io
import json
import re
import zipfile
from pathlib import Path

from labmon import web_assets, workerctl
from tests.sizes import MediumTest, SmallTest

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "labmon" / "web_dist"
WEB = ROOT / "web"


RUNTIME_BUDGET = 32 * 1024
ISLAND_BUDGET = 20 * 1024


class WebDistRatchetTest(SmallTest):
    def test_manifest_and_size(self):
        manifest = json.loads((DIST / "manifest.json").read_text(encoding="utf-8"))
        expected = {}
        self.assertEqual(web_assets._V2_ISLAND_MODULES[0], "v2-runtime")
        for mod in web_assets._V2_ISLAND_MODULES:
            name = f"{mod}.js"
            raw = (DIST / name).read_bytes()
            self.assertTrue(raw, name)
            budget = RUNTIME_BUDGET if mod == "v2-runtime" else ISLAND_BUDGET
            self.assertLessEqual(len(gzip.compress(raw, compresslevel=9, mtime=0)), budget, name)
            if mod != "v2-runtime":
                self.assertIn(b"__LABMON_VUE__", raw, f"{name} 必须外部引用共享 Vue runtime")
            expected[mod] = {"file": name, "sha256": hashlib.sha256(raw).hexdigest()}
        self.assertEqual(manifest, {"entries": expected, "format": "iife", "schema_version": 1})
        self.assertEqual(set(DIST.rglob("*.js")), {DIST / entry["file"] for entry in expected.values()})

    def test_public_artifacts(self):
        # 失败时只报文件名，不把匹配到的本机信息写进 CI 日志。
        forbidden = re.compile(
            r"sourceMappingURL=|file:///|[A-Za-z]:\\\\|[A-Za-z]:/[^/]"
            r"""|["'`]/[\w.-]+/"""
            r"|/(?:Users|home|root|private|tmp|var|opt|workspace|builds|Volumes|mnt|usr)/"
            r"|(?<!\d)20\d{2}-\d{2}-\d{2}[T ]\d{2}:\d{2}"
            r"|\b1[6-9]\d{8}(?:\d{3})?\b"
        )
        for path in DIST.rglob("*"):
            self.assertNotEqual(path.suffix.lower(), ".map", path.name)
            if path.is_file():
                content = path.read_text(encoding="utf-8")
                self.assertFalse(forbidden.search(content) or str(ROOT) in content, path.name)

    def test_source_boundaries(self):
        for folder in (WEB / "src", WEB / "tests"):
            for path in folder.rglob("*"):
                if path.suffix in {".ts", ".vue"}:
                    self.assertNotRegex(path.read_text(encoding="utf-8"), r"\bany\b", str(path.relative_to(ROOT)))
        for path in (ROOT / "labmon").rglob("*"):
            if path.suffix in {".ts", ".vue"}:
                self.assertTrue(path.name.endswith(".d.ts"), str(path.relative_to(ROOT)))

    def test_strict_configs(self):
        for name in ("tsconfig.json", "tsconfig.api.json", "tsconfig.node.json"):
            config = json.loads((WEB / name).read_text(encoding="utf-8"))
            self.assertIs(config["compilerOptions"]["strict"], True, name)

    def test_dev_preview_style_and_proxy_host_rewrite(self):
        index_html = (WEB / "index.html").read_text(encoding="utf-8")
        dev_main = (WEB / "src" / "dev-main.ts").read_text(encoding="utf-8")
        vite_cfg = (WEB / "vite.config.ts").read_text(encoding="utf-8")
        self.assertNotIn("../labmon/overview.css", index_html)
        self.assertIn('import "../../labmon/overview.css";', dev_main)
        self.assertIn("allow: [REPO_ROOT]", vite_cfg)
        self.assertNotIn("changeOrigin: false", vite_cfg)
        self.assertGreaterEqual(vite_cfg.count("changeOrigin: true"), 7)


class WorkerZipappIsolationTest(MediumTest):
    def test_worker_zipapp(self):
        data = workerctl.worker_zipapp_bytes()
        self.assertLessEqual(len(data), workerctl.WORKER_ZIPAPP_MAX_BYTES)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for member in archive.namelist():
                self.assertNotIn("web_dist", member.lower())
                self.assertFalse(member.lower().endswith((".js", ".css", ".vue", ".map")), member)
