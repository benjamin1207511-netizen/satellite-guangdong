# -*- coding: utf-8 -*-
"""
依赖库安装助手。

双击运行，按提示选择：
  1. 安装到当前 Python（推荐，简单）
  2. 安装到程序目录 libs/（便携，不修改系统环境；启动器会自动加载）
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
REQ = BASE / "requirements.txt"
LIBS = BASE / "libs"

MIRROR = "https://pypi.tuna.tsinghua.edu.cn/simple"


def run(cmd: list[str]) -> int:
    print("\n执行：")
    print("  " + " ".join(cmd))
    print("-" * 60)
    try:
        return subprocess.call(cmd)
    except Exception as e:  # noqa: BLE001
        print(f"无法执行：{e}")
        return 1


def check() -> list[str]:
    import importlib.util

    mods = {
        "numpy": "numpy",
        "scipy": "scipy",
        "satpy": "satpy",
        "pyresample": "pyresample",
        "pyproj": "pyproj",
        "netCDF4": "netCDF4",
        "dask": "dask",
        "requests": "requests",
        "tqdm": "tqdm",
        "Pillow": "PIL",
        "rasterio": "rasterio",
        "cartopy": "cartopy",
        "pyshp": "shapefile",
        "h5py": "h5py",
        "python-geotiepoints": "geotiepoints",
        "platformdirs": "platformdirs",
        "pyyaml": "yaml",
        "pyorbital": "pyorbital",
        "flask": "flask",
    }
    missing = []
    for name, mod in mods.items():
        try:
            ok = importlib.util.find_spec(mod) is not None
        except Exception:
            ok = False
        if not ok:
            missing.append(name)
    return missing


def main() -> int:
    print("=" * 62)
    print("  夜间 GEOcolor 产品生成器 —— 依赖库安装")
    print("=" * 62)
    print(f"Python：{sys.version.split()[0]}  ({sys.executable})")
    print(f"程序目录：{BASE}")
    print(f"依赖清单：{REQ}")

    if not REQ.is_file():
        print(f"\n找不到 {REQ}，请确认文件完整。")
        return 1

    missing = check()
    print("\n当前缺失：")
    if missing:
        for m in missing:
            print(f"  - {m}")
    else:
        print("  （无，环境看起来已经齐全）")

    print("\n安装位置：")
    print("  1. 当前 Python 环境（推荐）")
    print("  2. 程序目录 libs/（便携；不修改系统环境）")
    choice = input("请选择 (1/2，默认 1)：").strip() or "1"
    target = None
    if choice == "2":
        target = LIBS
        target.mkdir(exist_ok=True)

    use_mirror = input("是否使用清华镜像加速？(y/N，默认 N)：").strip().lower() == "y"

    cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "-r", str(REQ)]
    if target is not None:
        cmd += ["--target", str(target)]
    if use_mirror:
        cmd += ["-i", MIRROR]

    code = run(cmd)
    if code != 0:
        print("\n安装未成功。可以尝试：")
        print(f"  {sys.executable} -m pip install -r \"{REQ}\"")
        print("如果是个别库编译失败，请优先使用 64 位 Python 3.11/3.12。")
        return code

    # 重新检查
    if target is not None:
        sys.path.insert(0, str(target))
    missing2 = check()
    print("\n" + "-" * 60)
    if missing2:
        print("安装完成，但仍缺少：")
        for m in missing2:
            print(f"  - {m}")
        print("请查看上面的报错，或手动安装这些库。")
        return 1
    print("✅ 所有依赖已就绪。")
    print("接下来双击“一键运行.bat”或运行“夜间GEO产品生成器.py”。")
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    except KeyboardInterrupt:
        print("\n已取消。")
        rc = 130
    except Exception as e:  # noqa: BLE001
        print(f"\n出错：{e}")
        rc = 1
    print("\n按回车键退出...")
    input()
    raise SystemExit(rc)
