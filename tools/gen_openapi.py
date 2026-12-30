"""从看板契约生成 OpenAPI 和 TypeScript，--check 只比对已提交产物。"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from types import NoneType, UnionType
from typing import Annotated, Any, Literal, Never, NotRequired, Union, get_args, get_origin, get_type_hints, is_typeddict

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from labmon import client, http_contract as C, i18n, push, records, serve, users  # noqa: E402


def check_sources() -> None:
    """路由快照只读。顺序、字段类型及首个实际匹配的处理函数都要核对。"""
    header, *rows = json.loads((ROOT / "tests/route_contracts.json").read_bytes())
    if header != ["method", "pattern", "scope", "admin", "lan", "own", "ops"]:
        raise ValueError("路由权限表头变化")
    if len(serve.ROUTES) != len(rows) or len(rows) != 196:
        raise ValueError("路由权限冻结数变化，请逐项核对")
    for index, (route, row) in enumerate(zip(serve.ROUTES, rows), 1):
        scope = list(route.scope) if isinstance(route.scope, tuple) else route.scope
        actual = [route.method, route.path.pattern, scope, route.admin, route.lan, route.own, route.ops]
        if (route.path.flags != re.UNICODE or any(type(flag) is not bool for flag in (route.admin, route.lan, route.ops))
                or json.dumps(actual) != json.dumps(row)):
            raise ValueError(f"第 {index} 条路由权限或顺序变化")
    for op in C.OPERATIONS:
        route = serve.route_of(op.method, op.path)
        expected = serve.Route(op.method, re.compile(re.escape(op.path)), op.scope, op.admin, op.lan, op.own, op.ops, op.handler)
        if route != expected or not callable(getattr(serve.Handler, op.handler, None)):
            raise ValueError(f"{op.path} 处理函数或权限绑定变化")
    enums = {
        "RecordView": records.RECORD_VIEWS, "ReportStatus": records.REPORT_TRIAGE_STATUSES,
        "ReportKind": records.REPORT_KINDS, "NotifyKind": records.NOTIFY_KINDS,
        "NotifyResult": tuple(sorted(records.NOTIFY_RESULTS)), "Severity": push.SEVERITIES,
        "Channel": tuple(push.KINDS), "TokenScope": tuple(users.SCOPES), "Language": i18n.SUPPORTED_LANGS,
        "Role": tuple(users.ROLES), "Entry": tuple(users.ENTRIES),
    }
    for name, values in enums.items():
        actual = get_args(C.ALIASES[name])
        if (tuple(sorted(actual)) if name == "NotifyResult" else actual) != values:
            raise ValueError(f"{name} 枚举与业务定义不一致")
    if get_args(C.MeResp.__annotations__["lang"]) != ("auto", *i18n.SUPPORTED_LANGS):
        raise ValueError("语言偏好变化")
    if client.CLIENT_OUTDATED != 426 or get_args(C.ClientOutdated.__annotations__["reason"]) != (client.CLIENT_OUTDATED_REASON,):
        raise ValueError("客户端版本错误契约变化")


def me_conditions() -> list[dict]:
    result = []
    for group in C.ME_BRANCHES:
        keys = [name for _, fields in group for name in fields]
        choices = []
        for constants, fields in group:
            props: dict = {key: {"const": value} for key, value in constants.items()}
            props.update({key: False for key in keys if key not in fields})
            choices.append({"properties": props, "required": [*constants, *fields]})
        result.append({"oneOf": choices})
    return result


class Schemas:
    """只处理契约使用的类型。先生成受限的 JSON Schema，再由同一结构导出 TS。"""

    def __init__(self) -> None:
        self.definitions: dict[str, dict] = {}

    def schema(self, tp: Any, where: str, *, inline: bool = False) -> dict:
        args = get_args(tp)
        origin = get_origin(tp)
        if origin is NotRequired:
            return self.schema(args[0], where)
        if origin is Annotated:
            base, desc, *extra = args
            return {**self.schema(base, where), "description": desc, **(extra[0] if extra else {})}
        if not inline:
            name = tp.__name__ if is_typeddict(tp) else next((n for n, t in C.ALIASES.items() if tp == t), None)
            if name:
                if name not in self.definitions:
                    self.definitions[name] = self.schema(tp, name, inline=True)
                return {"$ref": "#/components/schemas/" + name}
        if is_typeddict(tp):
            fields = get_type_hints(tp, include_extras=True)
            props = {k: self.schema(t, f"{where}.{k}") for k, t in fields.items()}
            out: dict = {"type": "object", "properties": props, "additionalProperties": tp in C.OPEN_OBJECTS}
            if tp.__required_keys__:
                out["required"] = [k for k in props if k in tp.__required_keys__]
            if tp in (C.ReportTriageBatch, C.ReportTriageResp):
                props["report_ids"]["maxItems"] = records.REPORT_BATCH
            if tp is C.MeResp:
                out["allOf"] = me_conditions()
            if tp.__doc__:
                out["description"] = tp.__doc__
            return out
        if origin is Literal and all(type(v) is str for v in args):
            return {"type": "string", "enum": list(args)}
        if origin is Literal and len(args) == 1 and type(args[0]) is bool:
            return {"type": "boolean", "const": args[0]}
        if origin is Literal and len(args) == 1 and type(args[0]) is int:
            return {"type": "integer", "const": args[0]}
        if origin in (Union, UnionType):
            return {"oneOf": [self.schema(t, where) for t in args]}
        if origin is list and len(args) == 1:
            return {"type": "array", "items": self.schema(args[0], where)}
        if origin is tuple and args and Ellipsis not in args:
            return {"type": "array", "prefixItems": [self.schema(t, where) for t in args],
                    "minItems": len(args), "maxItems": len(args)}
        if origin is dict and len(args) == 2 and args[0] is str:
            return {"type": "object", "additionalProperties": self.schema(args[1], where)}
        if tp is Never:
            return {"not": {}}
        for kind, name in ((int, "integer"), (float, "number"), (str, "string"), (bool, "boolean"), (NoneType, "null")):
            if tp is kind:
                return {"type": name}
        raise TypeError(f"{where} 不支持类型 {tp!r}")

    def operation(self, op: C.Operation) -> dict:
        params = []
        request = self.schema(op.params, op.path)
        summary = op.description
        if op.method == "GET":
            summary += "支持 HEAD，无响应体。"
            fields = self.definitions[request["$ref"].split("/")[-1]]["properties"]
            for name, field in fields.items():
                params.append({"in": "query", "name": name, "description": field["description"],
                               "schema": {k: v for k, v in field.items() if k != "description"}})
        if op.cached:
            params.append({"in": "header", "name": "If-None-Match", "schema": {"type": "string"}})
        responses = {}
        for status, tp in ((200, op.response), *op.errors):
            cached = op.cached and status == 200
            headers: dict = {"Cache-Control": {"schema": {"type": "string", "const": "private, no-cache" if cached else "no-store"}}}
            if cached:
                headers.update({"ETag": {"description": "普通和 gzip 表示分别计算。", "schema": {"type": "string"}},
                                "Vary": {"schema": {"type": "string", "const": "Accept-Encoding"}}})
            description = "请求体或长度不合法" if status == 400 and op.method == "POST" else STATUS[status]
            if tp is C.OverviewUnavailable:
                description += "，快照尚未生成时返回空对象"
            responses[str(status)] = {
                "description": description, "headers": headers,
                "content": {"application/json": {"schema": self.schema(tp, op.path)}},
            }
            if cached:
                responses["304"] = {"description": "ETag 命中，无响应体。", "headers": headers}
        result = {
            "operationId": op.handler.lstrip("_"), "description": summary,
            "x-coverage": op.coverage, "x-route": {k: getattr(op, k) for k in ("handler", "scope", "admin", "lan", "own", "ops")},
            "parameters": params, "responses": responses,
        }
        if op.method == "POST":
            result["requestBody"] = {"required": True, "content": {"application/json": {"schema": request}}}
        return result


STATUS = {200: "成功", 400: "查询参数不合法", 401: "未登录或凭据失效", 403: "权限或入口检查未通过",
          404: "找不到问题报告", 409: "当前为备用节点", 415: "请求须使用 application/json", 426: "客户端低于最低版本", 503: "权限或配置持续变化"}


def document() -> dict:
    check_sources()
    schemas = Schemas()
    paths: dict = {}
    for op in C.OPERATIONS:
        paths.setdefault(op.path, {})[op.method.lower()] = schemas.operation(op)
    for base in (C.RecordBase, C.NotifyReceipt):
        schemas.schema(base, base.__name__)
    return {
        "openapi": "3.1.0",
        "info": {"title": "labmon 看板接口", "version": "1.0.0"},
        "x-coverage": {
            "frozenRoutes": len(serve.ROUTES),
            "full": sum(op.coverage == "full" for op in C.OPERATIONS),
            "projection": sum(op.coverage == "projection" for op in C.OPERATIONS),
            "unmigrated": len(serve.ROUTES) - len(C.OPERATIONS),
        },
        "security": [{"session": []}, {"bearer": []}],
        "paths": paths,
        "components": {
            "securitySchemes": {"session": {"type": "apiKey", "in": "cookie", "name": users.COOKIE},
                                "bearer": {"type": "http", "scheme": "bearer"}},
            "schemas": schemas.definitions,
        },
    }


def ts_type(schema: dict) -> str:
    if "$ref" in schema:
        return schema["$ref"].split("/")[-1]
    if "const" in schema:
        return json.dumps(schema["const"])
    if "enum" in schema:
        return " | ".join(json.dumps(v, ensure_ascii=False) for v in schema["enum"])
    if "oneOf" in schema:
        return " | ".join(ts_type(item) for item in schema["oneOf"])
    if schema == {"not": {}}:
        return "never"
    kind = schema.get("type")
    if kind == "array":
        if "prefixItems" in schema:
            return "readonly [" + ", ".join(map(ts_type, schema["prefixItems"])) + "]"
        return f"ReadonlyArray<{ts_type(schema['items'])}>"
    if kind == "object":
        extra = schema["additionalProperties"]
        if isinstance(extra, dict):
            return f"Readonly<Record<string, {ts_type(extra)}>>"
        props = schema["properties"]
        if not props:
            return "Readonly<Record<string, " + ("unknown" if extra else "never") + ">>"
        lines = ["{"]
        for name, prop in props.items():
            mark = "" if name in schema.get("required", ()) else "?"
            lines.append(f"  {name}{mark}: {ts_type(prop)};")
        if extra:
            lines.append("  [key: string]: unknown;")
        lines.append("}")
        for group in schema.get("allOf", []):
            options = []
            for choice in group["oneOf"]:
                fields = choice["properties"]
                parts = [f"{k}: {ts_type(fields.get(k, props[k]))}" for k in choice["required"]]
                parts.extend(f"{k}?: never" for k, v in fields.items() if v is False)
                options.append("{ " + "; ".join(parts) + " }")
            lines[-1] += " & (\n  | " + "\n  | ".join(options) + "\n)"
        return "\n".join(lines)
    if kind in ("integer", "number", "string", "boolean", "null"):
        return "number" if kind == "integer" else kind
    raise TypeError(f"无法生成 TypeScript 类型 {schema!r}")


def outputs() -> dict[str, str]:
    doc = document()
    declarations = ["// 由 tools/gen_openapi.py 生成，请修改 labmon/http_contract.py。"]
    for name, schema in sorted(doc["components"]["schemas"].items()):
        desc = f"/** {schema['description']} */\n" if "description" in schema else ""
        declarations.append(f"{desc}export type {name} = {ts_type(schema)};")
    return {
        "docs/openapi.json": json.dumps(doc, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        "labmon/types/api.generated.d.ts": "\n\n".join(declarations) + "\n",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只核对，不写文件")
    args = parser.parse_args(argv)
    failed = False
    for name, content in outputs().items():
        path = ROOT / name
        old = path.read_bytes() if path.exists() else b""
        data = content.encode("utf-8")
        if old == data:
            continue
        if args.check:
            start = next((i for i, (a, b) in enumerate(zip(old, data)) if a != b), min(len(old), len(data)))
            line = data[:start].count(b"\n") + 1
            print(f"{name} 缺失或从第 {line} 行开始不一致，请运行生成命令", file=sys.stderr)
            failed = True
        else:
            path.write_bytes(data)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
