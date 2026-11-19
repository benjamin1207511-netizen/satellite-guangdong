# -*- coding: utf-8 -*-
"""Run the Chinese-named dependency installer from an ASCII path."""

import runpy
from pathlib import Path

BASE = Path(__file__).resolve().parent
runpy.run_path(str(BASE / "依赖库安装.py"), run_name="__main__")
