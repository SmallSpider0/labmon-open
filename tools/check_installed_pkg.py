"""安装包（pip install / wheel 安装后）子包与静态资产完整导入校验（Issue #971 / Astra P1-06）。

必须在仓库源码目录之外以已安装环境运行（配合 --expect-not-under <repo_root>），
确保验证的是真正打进发行包的 labmon 及其全部子包与 package-data，而非源码树本身。
"""
from __future__ import annotations

import argparse
import importlib
import pkgutil
import sys
import tomllib
from pathlib import Path


def verify_installed(repo_root: Path) -> None:
    pyproj = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    declared_pkgs = list(pyproj["tool"]["setuptools"]["packages"])
    pkg_data = list(pyproj["tool"]["setuptools"]["package-data"]["labmon"])

    import labmon

    installed_pkg_dir = Path(labmon.__file__).resolve().parent
    repo_labmon_dir = (repo_root / "labmon").resolve()
    if installed_pkg_dir == repo_labmon_dir or repo_root.resolve() in installed_pkg_dir.parents:
        raise RuntimeError(
            f"导入命中源码目录而非已安装包：{installed_pkg_dir}（repo={repo_root.resolve()}）"
        )

    # 1. 所有声明包均可导入
    for pkg_name in declared_pkgs:
        mod = importlib.import_module(pkg_name)
        mod_path = Path(mod.__file__).resolve()
        if repo_root.resolve() in mod_path.parents:
            raise RuntimeError(f"包 {pkg_name} 仍来自源码目录：{mod_path}")

    # 2. 源码 labmon/ 下的每个 .py 模块在已安装包中都存在且可发现（校验无遗漏子包）
    src_mods: set[str] = set()
    for py_file in sorted(repo_labmon_dir.rglob("*.py")):
        if "__pycache__" in py_file.parts:
            continue
        rel = py_file.relative_to(repo_labmon_dir).with_suffix("")
        parts = ["labmon", *rel.parts]
        if parts[-1] == "__init__":
            parts = parts[:-1]
        src_mods.add(".".join(parts))

    installed_mods: set[str] = {"labmon"}
    for info in pkgutil.walk_packages([str(installed_pkg_dir)], prefix="labmon."):
        installed_mods.add(info.name)

    missing_mods = sorted(src_mods - installed_mods)
    if missing_mods:
        raise RuntimeError(f"已安装包缺少以下源码模块：{missing_mods}")

    # 3. package-data 全部落进安装目录
    for pattern in pkg_data:
        matched = list(installed_pkg_dir.glob(pattern))
        if not matched:
            raise RuntimeError(f"已安装包缺少 package-data：{pattern}（目录：{installed_pkg_dir}）")

    # 4. 核验 CLI 主入口模块可正常导入
    importlib.import_module("labmon.__main__")
    print(
        f"check_installed_pkg OK: {len(declared_pkgs)} packages, "
        f"{len(installed_mods)} modules, dir={installed_pkg_dir}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验已安装 labmon 包的子包与静态资产完整性")
    parser.add_argument("--repo-root", required=True, help="源码仓库根目录（用于比对清单并确保未误导源码）")
    args = parser.parse_args(argv)
    verify_installed(Path(args.repo_root).resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
