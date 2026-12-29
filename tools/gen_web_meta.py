"""从四份 Python 规范表生成两页共用的静态元数据。"""
from __future__ import annotations

import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from labmon import caps, push, records
from labmon.web_assets import _script_json
from labmon.worker import pure

OUTPUT = ROOT / "labmon" / "web_meta.generated.js"


def render() -> str:
    meta = {
        "feature_meta": caps.feature_meta(),
        "report_triage": {"statuses": records.REPORT_TRIAGE, "pending": records.REPORT_PENDING_LABEL},
        "push_cats": push.all_cats_meta(),
        "wait_states": pure.wait_states_meta(),
    }
    data = json.dumps(meta, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
    return f"// 由 tools/gen_web_meta.py 生成，请勿手改。\nconst LABMON_WEB_META = {_script_json(data)};\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只检查生成文件是否与规范表一致")
    args = parser.parse_args(argv)
    expected = render().encode("utf-8")
    actual = OUTPUT.read_bytes() if OUTPUT.is_file() else b""
    if actual == expected:
        return 0
    if args.check:
        print(f"{OUTPUT.name} 缺失或与 Python 规范表不一致，请运行 python3.11 -I tools/gen_web_meta.py", file=sys.stderr)
        return 1
    OUTPUT.write_bytes(expected)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
