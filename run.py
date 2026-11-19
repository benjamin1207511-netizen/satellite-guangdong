# -*- coding: utf-8 -*-
"""
ASCII 启动器：供 .bat 调用，避免 Windows 批处理解析中文路径/文件名。

双击“夜间GEO产品生成器.py”或“一键运行.bat”都可以。
"""
from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
LIBS = BASE_DIR / "libs"
if LIBS.is_dir():
    sys.path.insert(0, str(LIBS))
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

if sys.version_info < (3, 10):
    print("Python 3.10 or newer is required. Current:", sys.version)
    input("Press Enter to exit...")
    raise SystemExit(1)

try:
    from geo_night.cli import main  # noqa: E402
except ImportError as e:
    print("程序启动失败，可能缺少依赖库：", e)
    print("请先双击“依赖库安装.bat”，或运行：python install.py")
    input("按回车键退出...")
    raise SystemExit(1)

if __name__ == "__main__":
    raise SystemExit(main())
