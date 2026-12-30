"""只读检查生成漂移、权限快照、枚举来源与前端声明入口。"""
import contextlib
import io
import json
import re
from typing import Any, get_args
from unittest import mock

from labmon import http_contract as contract, records, serve, users
from tests.sizes import SmallTest
from tools import gen_openapi as gen


class OpenApiRatchetTest(SmallTest):
    def test_check_is_read_only_and_detects_drift(self):
        with mock.patch.object(gen.Path, "write_bytes", side_effect=AssertionError("检查时不应写文件")):
            self.assertEqual(gen.main(["--check"]), 0)
            errors = io.StringIO()
            with mock.patch.object(gen, "outputs", return_value={"docs/openapi.json": "示例\n"}), contextlib.redirect_stderr(errors):
                self.assertEqual(gen.main(["--check"]), 1)
            self.assertIn("docs/openapi.json", errors.getvalue())

    def test_routes_and_authoritative_enums(self):
        gen.check_sources()
        self.assertEqual(len(serve.ROUTES), 197)
        for op in contract.OPERATIONS:
            route = serve.route_of(op.method, op.path)
            for key in ("method", "handler", "scope", "admin", "lan", "own", "ops"):
                self.assertEqual(getattr(route, key), getattr(op, key))
            self.assertEqual(route.path.pattern, re.escape(op.path))
        self.assertEqual(contract.RECORD_VIEWS, records.RECORD_VIEWS)
        self.assertEqual(get_args(contract.ReportStatus), records.REPORT_TRIAGE_STATUSES)
        self.assertEqual(get_args(contract.TokenScope), tuple(users.SCOPES))
        with mock.patch.object(records, "RECORD_VIEWS", ("all",)), self.assertRaisesRegex(ValueError, "RecordView"):
            gen.check_sources()
        with mock.patch.object(serve, "ROUTES", list(reversed(serve.ROUTES))), self.assertRaisesRegex(ValueError, "顺序"):
            gen.check_sources()
        route = serve.route_of("GET", "/records.json")
        routes = [r._replace(handler="_get_api_me") if r is route else r for r in serve.ROUTES]
        with mock.patch.object(serve, "ROUTES", routes), self.assertRaisesRegex(ValueError, "处理函数"):
            gen.check_sources()

    def test_openapi_structure_and_public_content(self):
        raw = (gen.ROOT / "docs/openapi.json").read_bytes().decode()
        self.assertTrue(raw.endswith("\n"))
        self.assertNotIn("\r", raw)
        self.assertNotIn(str(gen.ROOT), raw)
        self.assertNotIn(str(gen.Path.home()), raw)
        self.assertNotRegex(raw, r"\d{4}-\d\d-\d\d|\b\d{10,}\b|[A-Za-z]:\\\\|/(?:Users|home|private|tmp|var)/|https?://|@|BEGIN .* KEY")
        doc = json.loads(raw)
        self.assertEqual(doc["openapi"], "3.1.0")
        self.assertTrue(doc["info"]["version"] and doc["info"]["title"])
        self.assertEqual(doc["x-coverage"], {"frozenRoutes": 197, "full": 3, "projection": 1, "unmigrated": 193})
        self.assertEqual(set(doc["paths"]), {"/records.json", "/api/me", "/overview.json", "/api/report/triage"})
        self.assertEqual(set(doc["components"]["securitySchemes"]), {"session", "bearer"})
        schemas = doc["components"]["schemas"]
        for ref in re.findall(r'"\$ref": "([^"]+)"', raw):
            self.assertTrue(ref.startswith("#/components/schemas/"))
            self.assertIn(ref.split("/")[-1], schemas)
        for path, item in doc["paths"].items():
            method = "post" if path == "/api/report/triage" else "get"
            self.assertEqual(list(item), [method])
            self.assertEqual(item[method]["x-coverage"], "projection" if path == "/overview.json" else "full")
            self.assertIn("200", item[method]["responses"])
        op = doc["paths"]["/records.json"]["get"]
        self.assertEqual(set(op["responses"]), {"200", "304", "400", "401", "403", "426", "503"})
        self.assertNotIn("content", op["responses"]["304"])
        params = {p["name"]: p["schema"] for p in op["parameters"] if p["in"] == "query"}
        self.assertEqual(set(params), set(contract.RecordsParams.__annotations__))
        self.assertEqual(params["limit"], {"type": "integer", "minimum": 0, "default": 200})
        self.assertEqual(params["days"]["exclusiveMinimum"], 0)
        self.assertEqual(len(schemas["RecordsResp"]["oneOf"]), 2)

    def test_report_triage_post(self):
        doc = gen.document()
        op = doc["paths"]["/api/report/triage"]["post"]
        self.assertEqual(op["parameters"], [])
        self.assertNotIn("HEAD", op["description"])
        self.assertTrue(op["requestBody"]["required"])
        self.assertEqual(op["requestBody"]["content"]["application/json"]["schema"], {"$ref": "#/components/schemas/ReportTriageReq"})
        responses = op["responses"]
        self.assertEqual(set(responses), {"200", "400", "401", "403", "404", "409", "415", "426"})
        self.assertEqual(responses["200"]["content"]["application/json"]["schema"], {"$ref": "#/components/schemas/ReportTriageResp"})
        schemas = doc["components"]["schemas"]
        for name, key in (("ReportTriageSingle", "report_id"), ("ReportTriageBatch", "report_ids")):
            self.assertEqual(set(schemas[name]["required"]), {"status", key})
            self.assertEqual(schemas[name]["properties"]["status"], {"$ref": "#/components/schemas/ReportStatus"})
        ids = schemas["ReportTriageBatch"]["properties"]["report_ids"]
        self.assertEqual((ids["minItems"], ids["maxItems"]), (1, records.REPORT_BATCH))
        self.assertEqual(schemas["ReportTriageResp"]["properties"]["rc"]["const"], 0)

    def test_unsupported_annotations_fail(self):
        for unsupported in (Any, set[str], dict[int, str], tuple[str, ...], bytes):
            with self.subTest(tp=unsupported), self.assertRaisesRegex(TypeError, "demo"):
                gen.Schemas().schema(unsupported, "demo")
        with self.assertRaises(TypeError):
            gen.ts_type({"type": "other"})

    def test_types_have_one_owner(self):
        types = gen.ROOT / "labmon/types"
        api = (types / "api.d.ts").read_text(encoding="utf-8")
        generated = (types / "api.generated.d.ts").read_text(encoding="utf-8")
        self.assertNotRegex(generated, r"\bany\b")
        self.assertIn("[key: string]: unknown", generated)
        for name in ("MeResp", "RecordsResp"):
            self.assertNotRegex(api, rf"\b(?:interface|type)\s+{name}\b")
            self.assertRegex(api, rf'export type \{{[^}}]*\b{name}\b[^}}]*\}} from "./api.generated"')
            self.assertEqual(generated.count("export type " + name + " ="), 1)
        self.assertIn("OverviewSnap as OverviewProjection", api)
        view = api.split("interface OverviewSnap extends OverviewProjection {", 1)[1].split("\n}", 1)[0]
        for key in contract.OverviewSnap.__annotations__:
            self.assertNotRegex(view, rf"(?m)^  {key}\??:")
