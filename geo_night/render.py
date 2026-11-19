# -*- coding: utf-8 -*-
"""
PIL 渲染：无标注图、海岸线、经纬网、标题、对比图、GIF。
不依赖 matplotlib，输出尺寸与数组严格一致。
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .core import BASE_DIR, PROJECTIONS, Region, log, warn
from .process import AreaInfo

_FONT_CACHE: dict[tuple[int, bool], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}
_COAST_CACHE: dict[tuple, list[np.ndarray]] = {}
_COAST_LAYER_CACHE: dict[tuple, Image.Image] = {}
_COAST_WARNED = False
_CARTOPY_DATA_READY = False


# --------------------------------------------------------------------------
# 字体
# --------------------------------------------------------------------------
def _font_candidates(bold: bool) -> list[Path]:
    win = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    names = (
        ["msyhbd.ttc", "msyh.ttc", "arialbd.ttf", "arial.ttf", "segoeuib.ttf", "segoeui.ttf"]
        if bold
        else ["msyh.ttc", "arial.ttf", "segoeui.ttf", "DejaVuSans.ttf"]
    )
    out = [win / n for n in names]
    out += [BASE_DIR / "fonts" / n for n in names]
    return out


def get_font(size: int, bold: bool = False):
    size = max(6, int(size))
    key = (size, bold)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    font = None
    for p in _font_candidates(bold):
        try:
            if p.is_file():
                try:
                    font = ImageFont.truetype(str(p), size, index=0)
                except Exception:
                    font = ImageFont.truetype(str(p), size)
                break
        except Exception:
            continue
    if font is None:
        try:
            font = ImageFont.load_default(size=size)
        except Exception:
            font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


def _text_bbox(draw: ImageDraw.ImageDraw, text: str, font, stroke: int = 0) -> tuple[int, int]:
    try:
        box = draw.textbbox((0, 0), text, font=font, stroke_width=stroke)
        return box[2] - box[0], box[3] - box[1]
    except Exception:
        try:
            return draw.textsize(text, font=font)
        except Exception:
            return len(text) * 8, 12


# --------------------------------------------------------------------------
# 坐标映射
# --------------------------------------------------------------------------
def geo_to_px(area_info: AreaInfo, width: int, height: int):
    """返回 (lon, lat) -> (px, py) 的函数。px 从左到右，py 从上到下。"""
    x0, y0, x1, y1 = area_info.extent
    if area_info.kind == "merc":
        tr = area_info.transformer

        def fn(lon, lat):
            x, y = tr.transform(lon, lat)
            px = (np.asarray(x) - x0) / (x1 - x0) * width
            py = (y1 - np.asarray(y)) / (y1 - y0) * height
            return px, py

        return fn

    def fn_eqc(lon, lat):
        px = (np.asarray(lon) - x0) / (x1 - x0) * width
        py = (y1 - np.asarray(lat)) / (y1 - y0) * height
        return px, py

    return fn_eqc


# --------------------------------------------------------------------------
# 海岸线
# --------------------------------------------------------------------------
def _ensure_cartopy_data():
    global _CARTOPY_DATA_READY
    if _CARTOPY_DATA_READY:
        return True
    try:
        import cartopy

        data_dir = BASE_DIR / "cartopy_data"
        data_dir.mkdir(parents=True, exist_ok=True)
        cartopy.config["data_dir"] = str(data_dir)
        _CARTOPY_DATA_READY = True
        return True
    except Exception as e:  # noqa: BLE001
        warn(f"cartopy 不可用，将跳过海岸线：{e}")
        return False


def _coast_shapefile():
    if not _ensure_cartopy_data():
        return None
    try:
        from cartopy.io import shapereader
    except Exception as e:  # noqa: BLE001
        warn(f"无法导入 cartopy.io.shapereader：{e}")
        return None

    # 第一次下载时给个提示
    data_dir = BASE_DIR / "cartopy_data" / "shapefiles" / "natural_earth" / "physical"
    if not data_dir.exists():
        log("首次绘制海岸线：正在下载 Natural Earth 10m 海岸线（约 10 MB，仅一次）...")

    for res in ("10m", "50m", "110m"):
        try:
            return shapereader.natural_earth(
                resolution=res, category="physical", name="coastline"
            )
        except Exception as e:  # noqa: BLE001
            warn(f"获取 {res} 海岸线失败：{e}")
    return None


def coastline_polylines(
    area_info: AreaInfo, width: int, height: int
) -> list[np.ndarray]:
    """读取 Natural Earth 海岸线并投影为像素折线；结果按网格缓存。"""
    global _COAST_WARNED
    key = (
        area_info.proj.key,
        area_info.region.tag,
        area_info.width,
        area_info.height,
        width,
        height,
    )
    if key in _COAST_CACHE:
        return _COAST_CACHE[key]

    shp = _coast_shapefile()
    if not shp:
        if not _COAST_WARNED:
            warn("没有可用的海岸线数据，标注图将不绘制海岸线。")
            _COAST_WARNED = True
        _COAST_CACHE[key] = []
        return []

    try:
        import shapefile  # pyshp
    except Exception as e:  # noqa: BLE001
        warn(f"缺少 pyshp，无法绘制海岸线：{e}")
        _COAST_CACHE[key] = []
        return []

    fn = geo_to_px(area_info, width, height)
    region = area_info.region
    margin = 1.5
    out: list[np.ndarray] = []
    try:
        reader = shapefile.Reader(str(shp))
        for shape in reader.shapes():
            bb = shape.bbox
            if (
                bb[2] < region.lon_min - margin
                or bb[0] > region.lon_max + margin
                or bb[3] < region.lat_min - margin
                or bb[1] > region.lat_max + margin
            ):
                continue
            pts = shape.points
            if not pts:
                continue
            parts = list(shape.parts) + [len(pts)]
            for i in range(len(parts) - 1):
                seg = pts[parts[i] : parts[i + 1]]
                if len(seg) < 2:
                    continue
                lons = np.array([p[0] for p in seg], dtype=np.float64)
                lats = np.array([p[1] for p in seg], dtype=np.float64)
                px, py = fn(lons, lats)
                px = np.asarray(px, dtype=np.float64)
                py = np.asarray(py, dtype=np.float64)
                ok = np.isfinite(px) & np.isfinite(py)
                if ok.sum() < 2:
                    continue
                arr = np.column_stack([px[ok], py[ok]])
                # 完全在画面外则跳过（留一点余量给跨边界线段）
                if (
                    arr[:, 0].max() < -20
                    or arr[:, 0].min() > width + 20
                    or arr[:, 1].max() < -20
                    or arr[:, 1].min() > height + 20
                ):
                    continue
                out.append(arr)
    except Exception as e:  # noqa: BLE001
        warn(f"读取海岸线失败：{e}")
        out = []

    _COAST_CACHE[key] = out
    log(f"  海岸线：{len(out)} 条折线（{area_info.proj.tag} {width}×{height}）")
    return out


def draw_coastlines(
    overlay: Image.Image, polylines: Sequence[np.ndarray], zoom: int
) -> None:
    if not polylines:
        return
    draw = ImageDraw.Draw(overlay)
    width = max(1, int(round(1.2 * zoom)))
    for arr in polylines:
        if len(arr) < 2:
            continue
        pts = [(float(x), float(y)) for x, y in arr]
        try:
            draw.line(pts, fill=(0, 0, 0, 150), width=width + 2, joint="curve")
            draw.line(pts, fill=(255, 255, 255, 238), width=width, joint="curve")
        except Exception:
            continue


def coastline_layer(
    area_info: AreaInfo, width: int, height: int, zoom: int
) -> Image.Image:
    """把海岸线渲染成透明图层并缓存，批量出图时避免重复绘制。"""
    key = (
        area_info.proj.key,
        area_info.region.tag,
        area_info.width,
        area_info.height,
        width,
        height,
        zoom,
    )
    if key in _COAST_LAYER_CACHE:
        return _COAST_LAYER_CACHE[key]
    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    try:
        polylines = coastline_polylines(area_info, width, height)
        draw_coastlines(layer, polylines, zoom)
    except Exception as e:  # noqa: BLE001
        warn(f"绘制海岸线失败，已跳过：{e}")
    _COAST_LAYER_CACHE[key] = layer
    return layer


# --------------------------------------------------------------------------
# 经纬网
# --------------------------------------------------------------------------
def _nice_step(span: float, target: int = 5) -> float:
    if span <= 0:
        return 1.0
    raw = span / max(1, target)
    choices = [0.1, 0.2, 0.25, 0.5, 1.0, 2.0, 2.5, 5.0, 10.0, 15.0, 20.0, 30.0, 45.0, 60.0]
    for c in choices:
        if c >= raw * 1.001:
            return c
    return choices[-1]


def nice_ticks(lo: float, hi: float, target: int = 5) -> list[float]:
    step = _nice_step(hi - lo, target)
    start = math.ceil(lo / step) * step
    out = []
    v = start
    while v <= hi + 1e-9:
        if v >= lo - 1e-9:
            out.append(round(v, 6))
        v += step
    return out


def _dashed_line(
    draw: ImageDraw.ImageDraw,
    p0: tuple[float, float],
    p1: tuple[float, float],
    fill,
    width: int,
    dash: float,
    gap: float,
) -> None:
    x0, y0 = p0
    x1, y1 = p1
    length = math.hypot(x1 - x0, y1 - y0)
    if length <= 0:
        return
    step = dash + gap
    n = int(length / step) + 1
    for i in range(n):
        t0 = min(1.0, i * step / length)
        t1 = min(1.0, (i * step + dash) / length)
        if t1 <= t0:
            continue
        draw.line(
            [
                (x0 + (x1 - x0) * t0, y0 + (y1 - y0) * t0),
                (x0 + (x1 - x0) * t1, y0 + (y1 - y0) * t1),
            ],
            fill=fill,
            width=width,
        )


def _fmt_lon(v: float) -> str:
    if abs(v) < 1e-9:
        return "0°"
    return f"{abs(v):g}°{'E' if v > 0 else 'W'}"


def _fmt_lat(v: float) -> str:
    if abs(v) < 1e-9:
        return "0°"
    return f"{abs(v):g}°{'N' if v > 0 else 'S'}"


def draw_grid(
    overlay: Image.Image,
    area_info: AreaInfo,
    width: int,
    height: int,
    zoom: int,
) -> None:
    draw = ImageDraw.Draw(overlay)
    fn = geo_to_px(area_info, width, height)
    region = area_info.region
    lon_ticks = nice_ticks(region.lon_min, region.lon_max, 5)
    lat_ticks = nice_ticks(region.lat_min, region.lat_max, 5)
    line_w = max(1, zoom // 2)
    dash, gap = 8.0 * zoom, 7.0 * zoom
    grid_color = (235, 240, 250, 95)

    for lon in lon_ticks:
        px, _ = fn(lon, region.lat_min)
        _, py0 = fn(lon, region.lat_min)
        _, py1 = fn(lon, region.lat_max)
        _dashed_line(draw, (float(px), float(py0)), (float(px), float(py1)),
                     grid_color, line_w, dash, gap)

    for lat in lat_ticks:
        px0, _ = fn(region.lon_min, lat)
        px1, _ = fn(region.lon_max, lat)
        _, py = fn(region.lon_min, lat)
        _dashed_line(draw, (float(px0), float(py)), (float(px1), float(py)),
                     grid_color, line_w, dash, gap)

    fs = max(12, int(height / 58))
    font = get_font(fs, bold=True)
    label_fill = (255, 255, 255, 235)
    for lon in lon_ticks:
        px, _ = fn(lon, region.lat_min)
        text = _fmt_lon(lon)
        tw, th = _text_bbox(draw, text, font, 2)
        tx = min(max(float(px), tw / 2 + 12), width - tw / 2 - 12)
        ty = height - 8
        draw.text(
            (tx, ty),
            text,
            font=font,
            fill=label_fill,
            anchor="ms",
            stroke_width=2,
            stroke_fill=(0, 0, 0, 190),
        )
    for lat in lat_ticks:
        _, py = fn(region.lon_min, lat)
        # 最上/最下边缘的纬度标签容易与标题、经度标签重叠，直接省略
        if py < 26 or py > height - 30:
            continue
        text = _fmt_lat(lat)
        tw, th = _text_bbox(draw, text, font, 2)
        tx = max(8, int(height / 200))
        ty = min(max(float(py), th / 2 + 8), height - th / 2 - 8)
        draw.text(
            (tx, ty),
            text,
            font=font,
            fill=label_fill,
            anchor="lm",
            stroke_width=2,
            stroke_fill=(0, 0, 0, 190),
        )


# --------------------------------------------------------------------------
# 标题 / 边框 / 署名
# --------------------------------------------------------------------------
def draw_title(
    overlay: Image.Image,
    width: int,
    height: int,
    satellite: str,
    product: str,
    style: str,
    obs_time: datetime,
    region: Region,
    proj_tag: str,
    res_text: str,
) -> None:
    draw = ImageDraw.Draw(overlay)
    fs1 = max(18, int(height / 40))
    fs2 = max(13, int(height / 62))
    line1 = f"{satellite}   {product}   {style}"
    line2 = (
        f"{obs_time:%Y-%m-%d %H:%M} UTC   |   {region.desc}   |   "
        f"{proj_tag}  {res_text}"
    )

    # 自动缩小，避免超出画面
    for _ in range(8):
        f1 = get_font(fs1, bold=True)
        f2 = get_font(fs2, bold=False)
        w1, h1 = _text_bbox(draw, line1, f1, 1)
        w2, h2 = _text_bbox(draw, line2, f2, 1)
        if max(w1, w2) <= width - 40:
            break
        fs1 = max(12, int(fs1 * 0.9))
        fs2 = max(10, int(fs2 * 0.9))

    pad = max(8, int(height / 90))
    margin = max(8, int(height / 110))
    box_w = max(w1, w2) + pad * 2
    box_h = h1 + h2 + pad * 2 + max(3, int(height / 220)) + 2
    x0, y0 = margin, margin
    x1, y1 = min(width - margin, x0 + box_w), min(height - margin, y0 + box_h)
    try:
        draw.rounded_rectangle(
            [x0, y0, x1, y1],
            radius=max(3, int(height / 180)),
            fill=(0, 0, 0, 145),
            outline=(255, 255, 255, 38),
            width=1,
        )
    except Exception:
        draw.rectangle([x0, y0, x1, y1], fill=(0, 0, 0, 145))

    tx = x0 + pad
    ty = y0 + pad
    draw.text((tx, ty), line1, font=f1, fill=(255, 255, 255, 245),
              stroke_width=1, stroke_fill=(0, 0, 0, 160))
    ty2 = ty + h1 + max(3, int(height / 220))
    draw.text((tx, ty2), line2, font=f2, fill=(215, 228, 242, 235),
              stroke_width=1, stroke_fill=(0, 0, 0, 160))


def draw_attribution(overlay: Image.Image, width: int, height: int) -> None:
    draw = ImageDraw.Draw(overlay)
    fs = max(9, int(height / 100))
    font = get_font(fs, bold=False)
    draw.text(
        (width - 6, 5),
        "NOAA/JMA via AWS  |  Black Marble 2016",
        font=font,
        fill=(225, 230, 238, 120),
        anchor="rt",
        stroke_width=1,
        stroke_fill=(0, 0, 0, 120),
    )


def draw_border(overlay: Image.Image, width: int, height: int) -> None:
    draw = ImageDraw.Draw(overlay)
    draw.rectangle([0, 0, width - 1, height - 1], outline=(255, 255, 255, 55), width=1)


# --------------------------------------------------------------------------
# 保存
# --------------------------------------------------------------------------
def _to_image(rgb: np.ndarray) -> Image.Image:
    arr = np.clip(rgb, 0.0, 1.0)
    img8 = (arr * 255.0 + 0.5).astype(np.uint8)
    return Image.fromarray(img8, mode="RGB")


def _atomic_save(img: Image.Image, path: Path, fmt: str, **kwargs) -> None:
    """先写 .part 再原子替换，避免滚动更新时网页读到半张图。"""
    tmp = path.with_name(path.name + ".part")
    try:
        img.save(tmp, format=fmt, **kwargs)
        tmp.replace(path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def save_clean(rgb: np.ndarray, path: Path, jpg: bool = False) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    img = _to_image(rgb)
    _atomic_save(img, path, "PNG", compress_level=6)
    if jpg:
        img.save(path.with_suffix(".jpg"), format="JPEG", quality=92, subsampling=0)
    return path


def save_web_preview(path: Path, width: int = 800) -> list[Path]:
    """出图时顺手生成 800 px WebP/AVIF 预览，网页端直接静态读取，不再现场转码。"""
    path = Path(path)
    if not path.is_file():
        return []
    made: list[Path] = []
    try:
        with Image.open(path) as im:
            im = im.convert("RGB")
            im.thumbnail((width, width), Image.Resampling.LANCZOS)
            for fmt, suffix, kwargs in (
                ("WEBP", ".preview.webp", {"quality": 78, "method": 4}),
                ("AVIF", ".preview.avif", {"quality": 60, "speed": 6}),
                ("JPEG", ".preview.jpg", {"quality": 82, "optimize": True}),
            ):
                dst = path.with_suffix(suffix)
                try:
                    _atomic_save(im, dst, fmt, **kwargs)
                    made.append(dst)
                except Exception:
                    # AVIF 插件不可用时继续保留 WebP
                    try:
                        dst.unlink(missing_ok=True)
                    except Exception:
                        pass
    except Exception as e:  # noqa: BLE001
        warn(f"  预览图生成失败（不影响原图）：{e}")
    return made


def save_labeled(
    rgb: np.ndarray,
    path: Path,
    area_info: AreaInfo,
    satellite: str,
    product: str,
    style: str,
    obs_time: datetime,
    coastline: bool,
    grid: bool,
    jpg: bool = False,
    zoom: int = 2,
) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    base = _to_image(rgb).convert("RGBA")
    width, height = base.size
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))

    if coastline:
        layer = coastline_layer(area_info, width, height, zoom)
        overlay = Image.alpha_composite(overlay, layer)

    if grid:
        try:
            draw_grid(overlay, area_info, width, height, zoom)
        except Exception as e:  # noqa: BLE001
            warn(f"绘制经纬网失败，已跳过：{e}")

    draw_title(
        overlay,
        width,
        height,
        satellite,
        product,
        style,
        obs_time,
        area_info.region,
        area_info.proj.tag,
        area_info.res_text,
    )
    draw_attribution(overlay, width, height)
    draw_border(overlay, width, height)

    out = Image.alpha_composite(base, overlay).convert("RGB")
    _atomic_save(out, path, "PNG", compress_level=6)
    if jpg:
        out.save(path.with_suffix(".jpg"), format="JPEG", quality=92, subsampling=0)
    return path


# --------------------------------------------------------------------------
# 对比图 / GIF
# --------------------------------------------------------------------------
def make_compare(panels: Sequence[tuple[str, Path]], out_path: Path) -> Path | None:
    """把两张或多张图横向拼成对比图。"""
    items = []
    for title, p in panels:
        p = Path(p)
        if p.is_file():
            items.append((title, Image.open(p).convert("RGB")))
    if len(items) < 2:
        for _, im in items:
            im.close()
        return None

    target_h = min(im.height for _, im in items)
    scaled = []
    for title, im in items:
        w = max(1, int(im.width * target_h / im.height))
        scaled.append((title, im.resize((w, target_h), Image.Resampling.LANCZOS)))
        im.close()

    gap = 14
    header = max(36, int(target_h * 0.05))
    total_w = sum(im.width for _, im in scaled) + gap * (len(scaled) + 1)
    total_h = target_h + header + gap * 2
    canvas = Image.new("RGB", (total_w, total_h), (4, 7, 12))
    draw = ImageDraw.Draw(canvas)
    font = get_font(max(18, int(header * 0.55)), bold=True)

    x = gap
    for title, im in scaled:
        canvas.paste(im, (x, header + gap))
        draw.text(
            (x + im.width / 2, header * 0.55 + gap * 0.3),
            title,
            font=font,
            fill=(240, 245, 255),
            anchor="mm",
            stroke_width=1,
            stroke_fill=(0, 0, 0),
        )
        x += im.width + gap

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="PNG", compress_level=6)
    for _, im in scaled:
        im.close()
    return out_path


def make_gif(
    files: Sequence[Path],
    out_path: Path,
    max_width: int = 1100,
    duration_ms: int = 500,
) -> Path | None:
    paths = [Path(p) for p in files if Path(p).is_file()]
    if len(paths) < 2:
        return None
    paths.sort(key=lambda p: p.name)

    frames: list[Image.Image] = []
    for p in paths:
        im = Image.open(p).convert("RGB")
        if im.width > max_width:
            h = max(1, int(im.height * max_width / im.width))
            im = im.resize((max_width, h), Image.Resampling.LANCZOS)
        frames.append(im)
    if not frames:
        return None

    w = min(f.width for f in frames)
    h = min(f.height for f in frames)
    fixed = []
    for f in frames:
        if f.size != (w, h):
            fixed.append(f.resize((w, h), Image.Resampling.LANCZOS))
            f.close()
        else:
            fixed.append(f)

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    first, rest = fixed[0], fixed[1:]
    first.save(
        out_path,
        format="GIF",
        save_all=True,
        append_images=rest,
        duration=duration_ms,
        loop=0,
        optimize=True,
        disposal=2,
    )
    for f in fixed:
        f.close()
    return out_path
