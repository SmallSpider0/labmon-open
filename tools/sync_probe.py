"""从 worker 的唯一实现生成独立探针内嵌代码。运行 python3 tools/sync_probe.py 更新。"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1] / "labmon"
PROBE = ROOT / "probe.py"
BEGIN = "# 以下由 tools/sync_probe.py 从 worker/osutil.py 生成，请勿手改"
END = "# 探针共享段结束"


def _bounds(text: str, begin: str, end: str) -> tuple[int, int]:
    starts, stops = ([m.start() for m in re.finditer("^" + re.escape(tag) + "$", text, re.MULTILINE)]
                     for tag in (begin, end))
    if len(starts) != 1 or len(stops) != 1 or starts[0] >= stops[0]:
        raise ValueError(f"探针生成标记缺失、重复或顺序错误：{begin}、{end}")
    return starts[0], stops[0]


def render() -> str:
    source = (ROOT / "worker/osutil.py").read_text(encoding="utf-8")
    probe = PROBE.read_text(encoding="utf-8")
    start, stop = _bounds(source, "def is_windows():", "def win_probe_ok(proc_dir=None):")
    marker = "# 探针共享段开始"
    left, right = _bounds(source, marker, END)
    if stop > left:
        raise ValueError("探针平台段与共享段顺序或边界错误")
    before, after = _bounds(probe, BEGIN, END)
    return probe[:before] + BEGIN + "\n" + source[start:stop] + source[left + len(marker) + 1:right] + probe[after:]


if __name__ == "__main__":
    PROBE.write_text(render(), encoding="utf-8")
