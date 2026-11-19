# -*- coding: utf-8 -*-
"""
投影网格、重采样、太阳天顶角、夜间 GEOcolor 合成、BlackMarble 底图采样。
合成公式与参考脚本保持一致（B14-B07）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from .core import PROJECTIONS, Projection, Region, log, warn

# ---------- 与参考脚本一致的合成参数 ----------
EXPOSURE_GAIN = 1.05
HIGHLIGHT_COMPRESS = 0.05
HIGHLIGHT_POWER = 4

DIFF_VMIN, DIFF_VMAX = -5.0, 5.0
BLUE_THRESHOLD = 0.5
LOW_CLOUD_COLOR = (0.72, 0.88, 1.00)
WEIGHT_GAMMA = 1.5

COLD_W_T_MIN = 220.0
COLD_W_T_MAX = 260.0
COLD_W_MIN_FACTOR = 0.2

NIGHT_SZA_START = 85.0   # 开始视为夜间的太阳天顶角
NIGHT_SZA_FULL = 100.0   # 完全夜间
BASEMAP_GAIN = 0.88      # 城市灯光略压暗，避免核心过曝

PNG_COMPRESS = 6


class BasemapUnavailable(RuntimeError):
    pass


@dataclass
class AreaInfo:
    proj: Projection
    region: Region
    area: Any
    extent: tuple[float, float, float, float]  # (x_min, y_min, x_max, y_max)
    width: int
    height: int
    kind: str            # merc / eqc
    res_text: str
    transformer: Any = None


def build_area(
    proj_key: str,
    region: Region,
    res_m: int = 2000,
    res_deg: float = 0.02,
) -> AreaInfo:
    """按投影创建 pyresample AreaDefinition。"""
    from pyproj import Transformer
    from pyresample import create_area_def

    proj = PROJECTIONS[proj_key]
    region.validate()

    if proj_key == "merc":
        proj_dict = {"proj": "merc", "datum": "WGS84", "lat_ts": 0}
        tr = Transformer.from_crs("EPSG:4326", proj_dict, always_xy=True)
        x0, y0 = tr.transform(region.lon_min, region.lat_min)
        x1, y1 = tr.transform(region.lon_max, region.lat_max)
        area = create_area_def(
            "geo_night",
            proj_dict,
            resolution=res_m,
            area_extent=(x0, y0, x1, y1),
            units="m",
        )
        kind = "merc"
        res_text = f"{res_m / 1000:g} km"
        transformer = tr
    else:
        proj_dict = {"proj": "longlat", "datum": "WGS84"}
        lat_c = region.center_lat
        cos_lat = max(0.05, math.cos(math.radians(lat_c)))
        lon_res = res_deg if proj_key == "eqc" else res_deg / cos_lat
        area = create_area_def(
            "geo_night",
            proj_dict,
            resolution=(lon_res, res_deg),
            area_extent=(
                region.lon_min,
                region.lat_min,
                region.lon_max,
                region.lat_max,
            ),
            units="degrees",
        )
        kind = "eqc"
        res_text = f"{lon_res:.4f}° × {res_deg:.4f}°"
        transformer = None

    extent = tuple(float(v) for v in area.area_extent)
    return AreaInfo(
        proj=proj,
        region=region,
        area=area,
        extent=extent,  # type: ignore[arg-type]
        width=int(area.width),
        height=int(area.height),
        kind=kind,
        res_text=res_text,
        transformer=transformer,
    )


def projection_note(proj_key: str, region: Region, res_deg: float) -> str:
    """返回投影说明文字（用于日志）。"""
    if proj_key == "eqc-cos":
        lat_span = region.lat_max - region.lat_min
        lat_c = region.center_lat
        cos_lat = math.cos(math.radians(lat_c))
        if lat_span <= 25:
            tip = "跨度较小，余弦修正效果好，图像基本不会形变。"
        elif lat_span <= 40:
            tip = "跨度中等，中心修正效果良好，边缘可能略有拉伸。"
        else:
            tip = "跨度很大，建议改用墨卡托投影。"
        return (
            f"中心纬度 {lat_c:.1f}°，余弦系数 {cos_lat:.4f}，"
            f"经度分辨率 {res_deg / cos_lat:.4f}°、纬度分辨率 {res_deg:.4f}°。{tip}"
        )
    if proj_key == "merc":
        return "墨卡托投影：等角，区域形状最自然。"
    return "等经纬投影：经纬度分辨率相同，标准矩形网格。"


def resample_scene(
    scn,
    area_info: AreaInfo,
    bands: list[str],
    radius_of_influence: float = 10000,
    resampler: str = "bilinear",
    neighbours: int = 8,
    need_lonlat: bool = True,
):
    """把 satpy Scene 重采样到目标网格，返回 (数组字典, lons, lats)。

    need_lonlat=False 时只返回数组，由调用方复用同一投影的经纬度。
    """
    kwargs = {}
    if resampler == "bilinear":
        # 默认 32 邻域在 0.5 km 大区域会占用 >1 GB；8 邻域足够平滑且省内存
        kwargs["neighbours"] = max(4, int(neighbours))
    new_scn = scn.resample(
        area_info.area,
        resampler=resampler,
        radius_of_influence=radius_of_influence,
        **kwargs,
    )
    arrays: dict[str, np.ndarray] = {}
    try:
        for band in bands:
            data = new_scn[band].data.compute()
            if np.ma.isMaskedArray(data):
                data = data.filled(np.nan)
            arrays[band] = np.asarray(data, dtype=np.float32)
    finally:
        try:
            new_scn.unload()
        except Exception:
            pass
        del new_scn
        import gc as _gc

        _gc.collect()
    if need_lonlat:
        lons, lats = area_info.area.get_lonlats()
        return arrays, np.asarray(lons), np.asarray(lats)
    return arrays, None, None


def compute_sza(obs_time: datetime, lons: np.ndarray, lats: np.ndarray) -> np.ndarray | None:
    """计算太阳天顶角（度）。缺少 pyorbital 时返回 None。"""
    try:
        from pyorbital.astronomy import sun_zenith_angle
    except Exception:
        return None
    try:
        flat = sun_zenith_angle(obs_time, lons.ravel(), lats.ravel())
        if np.ma.isMaskedArray(flat):
            flat = flat.filled(np.nan)
        return np.asarray(flat, dtype=np.float64).reshape(lons.shape)
    except Exception as e:  # noqa: BLE001
        warn(f"太阳天顶角计算失败，将按全夜间处理：{e}")
        return None


def night_mask(sza: np.ndarray | None, force_night: bool = False) -> np.ndarray:
    """太阳天顶角 -> 夜间权重（0=白天，1=夜间）。"""
    if force_night or sza is None:
        return np.ones((1, 1), dtype=np.float64)
    return np.clip(
        (sza - NIGHT_SZA_START) / (NIGHT_SZA_FULL - NIGHT_SZA_START), 0.0, 1.0
    )


def _fill_nan(arr: np.ndarray, fill: float) -> np.ndarray:
    return np.nan_to_num(arr, nan=fill, posinf=fill, neginf=fill)


def composite(
    main: np.ndarray,
    color: np.ndarray | None,
    night: np.ndarray,
    enable_color: bool = True,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    生成夜间 GEOcolor RGB。

    main : 长波红外亮温（K）
    color: 3.9 µm 亮温（K），可为 None
    night: 与 main 同形状的夜间权重
    返回 (rgb, g, w)
    """
    main = np.asarray(main, dtype=np.float64)
    if main.ndim != 2:
        raise ValueError(f"主波段应为二维数组，实际 {main.shape}")

    finite = np.isfinite(main)
    if not finite.any():
        raise ValueError("主波段没有有效像元")
    main_max_pre = float(np.nanmax(main))
    main = _fill_nan(main, main_max_pre)

    mn = float(np.nanmin(main))
    mx = float(np.nanmax(main))
    if not np.isfinite(mn) or not np.isfinite(mx) or mx - mn < 1e-6:
        mx = mn + 1.0

    # 亮温反转：越冷越白
    g = np.clip((mx - main) / (mx - mn), 0.0, 1.0)
    g = g * EXPOSURE_GAIN
    g = g - HIGHLIGHT_COMPRESS * np.power(np.clip(g, 0.0, 1.0), HIGHLIGHT_POWER)
    g = np.clip(g, 0.0, 1.0)

    if enable_color and color is not None:
        color = np.asarray(color, dtype=np.float64)
        color_max = float(np.nanmax(color)) if np.isfinite(color).any() else 0.0
        color = _fill_nan(color, color_max)
        diff = main - color
        diff_norm = np.clip((diff - DIFF_VMIN) / (DIFF_VMAX - DIFF_VMIN), 0.0, 1.0)
        w = np.clip(
            (diff_norm - BLUE_THRESHOLD) / (1.0 - BLUE_THRESHOLD), 0.0, 1.0
        )
        w = np.power(w, WEIGHT_GAMMA)
        t_factor = np.clip(
            (main - COLD_W_T_MIN) / (COLD_W_T_MAX - COLD_W_T_MIN), 0.0, 1.0
        )
        t_factor = COLD_W_MIN_FACTOR + (1.0 - COLD_W_MIN_FACTOR) * t_factor
        w = w * t_factor

        # 夜间权重：白天 3.9 µm 含反射太阳光，蓝白着色会失真
        if night is not None and night.size > 1:
            w = w * night
    else:
        w = np.zeros_like(main)

    r = g * (1.0 - w) + LOW_CLOUD_COLOR[0] * w
    gg = g * (1.0 - w) + LOW_CLOUD_COLOR[1] * w
    b = g * (1.0 - w) + LOW_CLOUD_COLOR[2] * w
    rgb = np.stack([r, gg, b], axis=-1)
    return np.clip(rgb, 0.0, 1.0), g, w


def sample_basemap(
    tif_path: str | Path,
    lons: np.ndarray,
    lats: np.ndarray,
) -> np.ndarray | None:
    """
    按需读取 BlackMarble GeoTIFF，并用双线性插值采样到目标网格。
    返回 (3, H, W) float32；失败返回 None。
    """
    if not tif_path:
        return None
    path = Path(tif_path)
    if not path.is_file():
        warn(f"夜间底图不存在，跳过叠加：{path}")
        return None
    try:
        import rasterio
        from rasterio.windows import Window, from_bounds
        from scipy.ndimage import map_coordinates
    except ImportError:
        warn(
            "缺少 rasterio/scipy，无法叠加夜间底图。"
            "请运行 依赖库安装.py 安装 rasterio。"
        )
        return None

    lons = np.asarray(lons, dtype=np.float64)
    lats = np.asarray(lats, dtype=np.float64)
    # 统一到 [-180, 180]
    lons_w = ((lons + 180.0) % 360.0) - 180.0
    min_lon, max_lon = float(np.nanmin(lons_w)), float(np.nanmax(lons_w))
    min_lat, max_lat = float(np.nanmin(lats)), float(np.nanmax(lats))
    if not all(np.isfinite([min_lon, max_lon, min_lat, max_lat])):
        return None

    try:
        with rasterio.open(path) as src:
            b = src.bounds
            left, right = max(min_lon, b.left), min(max_lon, b.right)
            bottom, top = max(min_lat, b.bottom), min(max_lat, b.top)
            if left >= right or bottom >= top:
                return None
            win = from_bounds(left, bottom, right, top, src.transform)
            col0 = max(0, int(round(win.col_off)))
            row0 = max(0, int(round(win.row_off)))
            col1 = min(src.width, int(round(win.col_off + win.width)))
            row1 = min(src.height, int(round(win.row_off + win.height)))
            if col1 - col0 < 2 or row1 - row0 < 2:
                return None
            window = Window(col0, row0, col1 - col0, row1 - row0)
            data = src.read(window=window)
            if data.size == 0:
                return None
            if src.nodata is not None:
                data = np.where(data == src.nodata, 0, data)
            data = np.clip(data, 0, None)
            transform = src.window_transform(window)
            count = data.shape[0]
    except Exception as e:  # noqa: BLE001
        warn(f"读取夜间底图失败，跳过叠加：{e}")
        return None

    h, w = data.shape[1], data.shape[2]
    xs = (lons_w - transform.c) / transform.a
    ys = (lats - transform.f) / transform.e
    valid = (
        (xs >= 0)
        & (xs < w - 1)
        & (ys >= 0)
        & (ys < h - 1)
        & np.isfinite(lons_w)
        & np.isfinite(lats)
    )
    if not valid.any():
        return None
    coords = np.array(
        [
            np.clip(ys, 0, h - 1)[valid],
            np.clip(xs, 0, w - 1)[valid],
        ]
    )

    out = np.zeros((3, lons.shape[0], lons.shape[1]), dtype=np.float32)
    for i in range(3):
        bi = i if i < count else 0
        sampled = map_coordinates(
            data[bi].astype(np.float32), coords, order=1, mode="constant", cval=0.0
        )
        out[i][valid] = sampled
    return out


def apply_basemap(
    rgb: np.ndarray,
    g: np.ndarray,
    night: np.ndarray,
    surface: np.ndarray | None,
) -> np.ndarray:
    """按 '只在暗处叠加城市灯光' 的规则叠加底图。"""
    if surface is None:
        return rgb
    s = np.asarray(surface, dtype=np.float64)
    smax = float(np.nanmax(s)) if np.isfinite(s).any() else 0.0
    if smax > 1.0:
        s = s / (65535.0 if smax > 255.0 else 255.0)
    s = np.nan_to_num(s, nan=0.0)
    if s.ndim == 3 and s.shape[0] == 3:
        s = np.moveaxis(s, 0, -1)
    s = np.clip(s, 0.0, None)
    weight = np.clip(1.0 - g, 0.0, 1.0)
    if night is not None and night.shape == g.shape:
        weight = weight * night
    rgb = rgb + s * weight[..., None] * BASEMAP_GAIN
    return np.clip(rgb, 0.0, 1.0)


def zoom_rgb(rgb: np.ndarray, factor: int) -> np.ndarray:
    if factor <= 1:
        return rgb
    return np.repeat(np.repeat(rgb, factor, axis=0), factor, axis=1)


def _reflectance(data: np.ndarray) -> np.ndarray:
    """把 satpy 反射率统一成 0–1（兼容 0–100 与 0–1 两种标定）。"""
    arr = np.asarray(data, dtype=np.float64)
    arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
    finite = arr[np.isfinite(arr)]
    if finite.size and float(np.nanmax(finite)) > 1.5:
        arr = arr / 100.0
    return np.clip(arr, 0.0, 1.2)


def _stretch01(arr: np.ndarray, lo_pct: float = 0.5, hi_pct: float = 99.5) -> np.ndarray:
    arr = np.clip(arr, 0.0, None)
    if arr.size == 0:
        return arr
    lo = float(np.nanpercentile(arr, lo_pct))
    hi = float(np.nanpercentile(arr, hi_pct))
    if not np.isfinite(lo) or not np.isfinite(hi) or hi - lo < 1e-4:
        return np.clip(arr, 0.0, 1.0)
    return np.clip((arr - lo) / (hi - lo), 0.0, 1.0)


def composite_truecolor(
    r: np.ndarray,
    g: np.ndarray,
    b: np.ndarray,
    sza: np.ndarray | None = None,
    saturation: float = 1.18,
    gamma: float = 0.55,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    白天真彩（区域简化版，参考全圆盘 GEO 的通道混合思路）。

    R/G/B 为 0–100 或 0–1 反射率；可选太阳天顶角做临边增亮抑制。
    没有做完整瑞利校正，但保留了对流云纹理与地表颜色，适合快速出图。
    """
    R = _reflectance(r)
    G = _reflectance(g)
    B = _reflectance(b)

    rgb = np.stack([R, G, B], axis=-1)
    if sza is not None and sza.shape == R.shape:
        cos_sza = np.cos(np.deg2rad(np.clip(sza, 0, 89.5)))
        cos_sza = np.clip(cos_sza, 0.10, 1.0)
        # 低太阳高度角时轻微提亮，随后用日光权重压暗晨昏线
        rgb = rgb / cos_sza[..., None]
        day = np.clip((95.0 - sza) / 15.0, 0.0, 1.0)
        rgb = rgb * day[..., None]

    # 逐通道拉伸，避免海面/云顶挤在窄区间
    for i in range(3):
        rgb[..., i] = _stretch01(rgb[..., i], 0.8, 99.4)

    # 大气路径项轻度扣除：蓝通道多扣一点，减少灰蓝雾感
    rgb[..., 0] = np.clip((rgb[..., 0] - 0.010) / 0.990, 0, 1)
    rgb[..., 1] = np.clip((rgb[..., 1] - 0.014) / 0.986, 0, 1)
    rgb[..., 2] = np.clip((rgb[..., 2] - 0.024) / 0.976, 0, 1)

    rgb = np.power(np.clip(rgb, 0, 1), gamma)
    lum = 0.299 * rgb[..., 0] + 0.587 * rgb[..., 1] + 0.114 * rgb[..., 2]
    rgb = lum[..., None] + saturation * (rgb - lum[..., None])
    rgb = np.clip(rgb, 0.0, 1.0)
    g = 0.299 * rgb[..., 0] + 0.587 * rgb[..., 1] + 0.114 * rgb[..., 2]
    return rgb, g, np.zeros_like(g)


def stats_visible(
    arrays: dict[str, np.ndarray], sza: np.ndarray | None
) -> dict[str, float]:
    vals = []
    for a in arrays.values():
        arr = _reflectance(a)
        vals.append(arr[np.isfinite(arr)])
    if vals:
        v = np.concatenate([x.ravel() for x in vals])
        vmin = float(np.nanpercentile(v, 1) * 100)
        vmax = float(np.nanpercentile(v, 99) * 100)
        vmean = float(np.nanmean(v) * 100)
    else:
        vmin = vmax = vmean = float("nan")
    out = {
        "value_min": vmin,
        "value_max": vmax,
        "value_mean": vmean,
    }
    if sza is not None:
        out["sza_min_deg"] = float(np.nanmin(sza))
        out["sza_max_deg"] = float(np.nanmax(sza))
    else:
        out["sza_min_deg"] = float("nan")
        out["sza_max_deg"] = float("nan")
    out["night_fraction"] = 0.0
    return out


def stats(
    main: np.ndarray,
    sza: np.ndarray | None,
    w: np.ndarray,
    night: np.ndarray,
) -> dict[str, float]:
    main = np.asarray(main, dtype=np.float64)
    out = {
        "bt_min_k": float(np.nanmin(main)),
        "bt_max_k": float(np.nanmax(main)),
        "cloud_fraction": float(np.mean(w > 0.1) * 100.0),
    }
    if sza is not None:
        out["sza_min_deg"] = float(np.nanmin(sza))
        out["sza_max_deg"] = float(np.nanmax(sza))
    else:
        out["sza_min_deg"] = float("nan")
        out["sza_max_deg"] = float("nan")
    if night.size > 1:
        out["night_fraction"] = float(np.mean(night > 0.9) * 100.0)
    else:
        out["night_fraction"] = 100.0 if float(night.ravel()[0]) > 0 else 0.0
    return out
