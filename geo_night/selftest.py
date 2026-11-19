# -*- coding: utf-8 -*-
"""
离线自检：不联网、不依赖 satpy，用合成亮温生成一张示例图。
用于确认 Pillow / numpy / 字体 / 标注链路是否正常。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np

from .core import BASE_DIR, PROJECTIONS, Region, log, warn
from .process import AreaInfo, apply_basemap, build_area, composite, stats
from .render import save_clean, save_labeled


def run_selftest() -> bool:
    log("开始离线自检（不下载数据）...")
    try:
        import numpy as np  # noqa: F401
        from PIL import Image  # noqa: F401
    except Exception as e:  # noqa: BLE001
        warn(f"缺少 numpy/Pillow，自检失败：{e}")
        return False

    h, w = 500, 750
    yy, xx = np.mgrid[0:h, 0:w]
    # 合成一个冷云团 + 温度梯度
    cloud1 = np.exp(-(((xx - 430) / 105.0) ** 2 + ((yy - 220) / 75.0) ** 2))
    cloud2 = np.exp(-(((xx - 190) / 70.0) ** 2 + ((yy - 360) / 50.0) ** 2))
    main = 296.0 - 8.0 * (yy / (h - 1)) - 42.0 * cloud1 - 24.0 * cloud2
    # B14 - B07 对低云为正（与真实夜间场景一致）
    color = main - 6.5 * cloud1 - 3.0 * cloud2
    night = np.ones((h, w), dtype=np.float64)

    rgb, g, wgt = composite(main, color, night, enable_color=True)
    st = stats(main, None, wgt, night)

    region = Region()
    area = AreaInfo(
        proj=PROJECTIONS["eqc"],
        region=region,
        area=None,
        extent=(region.lon_min, region.lat_min, region.lon_max, region.lat_max),
        width=w,
        height=h,
        kind="eqc",
        res_text="0.0200° × 0.0200°",
        transformer=None,
    )

    out = BASE_DIR / "输出" / "_自检"
    out.mkdir(parents=True, exist_ok=True)
    p1 = save_clean(rgb, out / "selftest_nolabel.png", jpg=False)
    p2 = save_labeled(
        rgb,
        out / "selftest_label.png",
        area,
        "SELFTEST",
        "B14-B07",
        "bluewhite",
        datetime(2026, 11, 14, 18, 20),
        coastline=False,
        grid=True,
        jpg=True,
        zoom=1,
    )

    # 顺便验证三种投影的网格能否创建（需要 pyresample/pyproj）
    try:
        for key in ("merc", "eqc", "eqc-cos"):
            a = build_area(key, region, 2000, 0.02)
            log(f"  投影 {a.proj.tag}: {a.width}×{a.height}，{a.res_text}")
    except Exception as e:  # noqa: BLE001
        warn(f"投影自检跳过（pyresample/pyproj 未就绪）：{e}")

    log("")
    log("✅ 自检完成，示例图：")
    log(f"  {p1}")
    log(f"  {p2}")
    log(
        f"  合成统计：BT {st['bt_min_k']:.1f}–{st['bt_max_k']:.1f} K，"
        f"蓝白权重 {st['cloud_fraction']:.1f}%"
    )
    return True
