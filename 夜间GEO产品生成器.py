# -*- coding: utf-8 -*-
"""
静止气象卫星夜间 GEOcolor 产品生成器 —— 中文名启动入口。

真正的启动逻辑在 run.py（ASCII 文件名），这样 .bat 里不需要出现中文路径。
"""
from __future__ import annotations

from run import main

if __name__ == "__main__":
    raise SystemExit(main())
