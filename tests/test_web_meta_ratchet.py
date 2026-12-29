"""页面元数据与 Python 规范表、静态资源指纹保持一致。"""
import io
import json
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from labmon import caps, push, records, web_assets
from labmon.worker import pure
from tests.sizes import SmallTest
from tools import gen_web_meta as gen


class GeneratedMetadataTest(SmallTest):
    def test_check(self):
        self.assertEqual(gen.main(["--check"]), 0)

    def test_no_slots(self):
        for path in gen.OUTPUT.parent.rglob("*"):
            if path.suffix in (".js", ".html"):
                self.assertNotIn("/*__PY:", path.read_text(encoding="utf-8"), path)

    def test_generated_tables(self):
        script = gen.OUTPUT.read_text(encoding="utf-8")
        payload = script.split("const LABMON_WEB_META = ", 1)[1].removesuffix(";\n")
        self.assertEqual(json.loads(payload), {
            "feature_meta": caps.feature_meta(),
            "report_triage": {"statuses": [list(row) for row in records.REPORT_TRIAGE], "pending": records.REPORT_PENDING_LABEL},
            "push_cats": push.all_cats_meta(),
            "wait_states": pure.wait_states_meta(),
        })

    def test_drift_is_read_only(self):
        for module, key, value in (
            (caps, "feature_meta", lambda: []),
            (records, "REPORT_TRIAGE", ()),
            (records, "REPORT_PENDING_LABEL", "</script>"),
            (push, "all_cats_meta", lambda: []),
            (pure, "wait_states_meta", lambda: []),
        ):
            with self.subTest(key=key), mock.patch.object(module, key, value), redirect_stderr(io.StringIO()) as err, \
                    mock.patch.object(Path, "write_bytes", side_effect=AssertionError("检查不应写文件")):
                self.assertNotEqual(gen.main(["--check"]), 0)
                self.assertIn(gen.OUTPUT.name, err.getvalue())
                if key == "REPORT_PENDING_LABEL":
                    self.assertIn(r"\u003c/script>", gen.render())

    def test_ui_version_tracks_generated_bytes(self):
        pages = web_assets.WebAssets(mock.Mock(), mock.Mock())
        original = Path.read_bytes
        version = pages._compute_ui_version()

        def changed(path):
            return original(path) + (b"\n" if path == gen.OUTPUT else b"")

        with mock.patch.object(Path, "read_bytes", changed):
            self.assertNotEqual(pages._compute_ui_version(), version)
