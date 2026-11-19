# -*- coding: utf-8 -*-
"""
流水线：时次解析 -> 下载 -> 读取 -> 重采样 -> 合成 -> 成图 -> 清单/对比/GIF。
"""
from __future__ import annotations

import csv
import gc
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from .core import (
    Options,
    PROJECTIONS,
    Region,
    format_time,
    log,
    warn,
    error,
    utcnow,
)
from .process import (
    AreaInfo,
    apply_basemap,
    build_area,
    composite,
    composite_truecolor,
    compute_sza,
    night_mask,
    projection_note,
    resample_scene,
    sample_basemap,
    stats,
    stats_visible,
    zoom_rgb,
)
from .render import make_compare, make_gif, save_clean, save_labeled, save_web_preview
from .sources import (
    DataUnavailable,
    Satellite,
    download_time,
    get_satellite,
    load_scene,
    cleanup_dir,
    cleanup_ascii_links,
    product_tag,
    region_segments,
    resolve_time,
    find_latest,
)


@dataclass
class OutputRecord:
    sat_key: str
    satellite: str
    time: datetime
    proj_key: str
    proj_tag: str
    style: str
    label: str
    path: Path
    width: int
    height: int
    stats: dict[str, float] = field(default_factory=dict)
    product_type: str = "night"
    product_name: str = ""


def _cancelled(opts: Options) -> bool:
    ev = getattr(opts, "cancel_event", None)
    return bool(ev is not None and ev.is_set())


def _base_name(
    sat: Satellite,
    t: datetime,
    area: AreaInfo,
    opts: Options,
    style: str,
    product_name: str,
) -> str:
    return (
        f"{sat.tag}_{product_name}_{opts.region.tag}_"
        f"{t:%Y%m%d}_{t:%H%M}_{area.proj.tag}_{style}_zoom{opts.zoom}x"
    )


def _stats_text(st: dict[str, float], product_type: str, color: bool) -> str:
    if product_type == "night":
        parts = [f"BT {st['bt_min_k']:.1f}–{st['bt_max_k']:.1f} K"]
        if color:
            parts.append(f"蓝白权重 {st['cloud_fraction']:.1f}%")
        if np.isfinite(st.get("sza_min_deg", np.nan)):
            parts.append(f"SZA {st['sza_min_deg']:.0f}–{st['sza_max_deg']:.0f}°")
        parts.append(f"夜区 {st.get('night_fraction', 0):.0f}%")
        return " | ".join(parts)
    parts = [
        f"反射率 {st.get('value_min', 0):.0f}–{st.get('value_max', 0):.0f}%",
        f"均值 {st.get('value_mean', 0):.0f}%",
    ]
    if np.isfinite(st.get("sza_min_deg", np.nan)):
        parts.append(f"SZA {st['sza_min_deg']:.0f}–{st['sza_max_deg']:.0f}°")
    return " | ".join(parts)


def _mem_debug(tag: str) -> None:
    if not os.environ.get("GEO_DEBUG_MEM"):
        return
    try:
        import psutil

        rss = psutil.Process().memory_info().rss / 1024**2
        log(f"  [mem] {tag}: {rss:.0f} MB")
    except Exception:
        pass


_MEM_PEAK = {"rss": 0.0, "thread": None}


def _start_memwatch() -> None:
    if not os.environ.get("GEO_DEBUG_MEM") or _MEM_PEAK["thread"] is not None:
        return
    import threading

    try:
        import psutil

        proc = psutil.Process()
    except Exception:
        return

    def run() -> None:
        while True:
            try:
                rss = proc.memory_info().rss / 1024**2
                if rss > _MEM_PEAK["rss"]:
                    _MEM_PEAK["rss"] = rss
            except Exception:
                pass
            import time as _time

            _time.sleep(0.05)

    th = threading.Thread(target=run, daemon=True)
    th.start()
    _MEM_PEAK["thread"] = th


def _files_for_band(files: list[Path], band: str) -> list[Path]:
    token = f"_{band}_"
    return [p for p in files if token in p.name]


def _crop_scene(scn, opts: Options):
    """在重采样前把 Scene 裁到区域附近，避免整段参与插值。"""
    r = opts.region
    pad = 0.5
    try:
        return scn.crop(
            ll_bbox=(r.lon_min - pad, r.lat_min - pad, r.lon_max + pad, r.lat_max + pad)
        )
    except Exception:
        return scn


def _b03_to_1km(scn, band: str) -> None:
    """B03 0.5 km 先 2×2 平均到 1 km，源数组直接少 4 倍。"""
    try:
        from pyresample.geometry import AreaDefinition

        da = scn[band]
        coarse = da.coarsen({"y": 2, "x": 2}, boundary="trim").mean()
        area = da.attrs["area"]
        new_area = AreaDefinition(
            f"{area.area_id}_1km",
            f"{area.description} 1km",
            area.proj_id,
            area.proj_dict,
            max(1, int(area.width) // 2),
            max(1, int(area.height) // 2),
            area.area_extent,
        )
        attrs = dict(da.attrs)
        attrs["area"] = new_area
        coarse.attrs = attrs
        scn[band] = coarse
    except Exception as e:  # noqa: BLE001
        warn(f"  B03 降到 1 km 失败，按原分辨率处理：{e}")


def _resample_one_band(
    sat: Satellite,
    files: list[Path],
    band: str,
    area: AreaInfo,
    opts: Options,
    product: str,
) -> np.ndarray:
    """单波段流水线：逐分段读 -> 裁剪 -> 重采样 -> 释放，避免同时驻留 3 段。"""
    bfiles = _files_for_band(files, band)
    if not bfiles:
        raise RuntimeError(f"缺少 {band} 文件")

    result: np.ndarray | None = None
    for fp in bfiles:
        scn = load_scene(sat, [fp], [band])
        _mem_debug(f"{band} {fp.name} loaded")
        try:
            scn = _crop_scene(scn, opts)
            _mem_debug(f"{band} {fp.name} cropped")
            if product == "truecolor" and band == sat.rgb_bands[0]:
                _b03_to_1km(scn, band)
                _mem_debug(f"{band} {fp.name} 1km")
            arrays, _, _ = resample_scene(
                scn,
                area,
                [band],
                radius_of_influence=6000,
                resampler="nearest",
                neighbours=1,
                need_lonlat=False,
            )
            _mem_debug(f"{band} {fp.name} resampled")
            piece = arrays[band]
            if result is None:
                result = piece
            else:
                result = np.where(np.isfinite(piece), piece, result)
        finally:
            try:
                scn.unload()
            except Exception:
                pass
            del scn
            gc.collect()
    if result is None:
        raise RuntimeError(f"{band} 没有任何有效分段")
    return result


def process_target(
    sat: Satellite,
    t: datetime,
    opts: Options,
    projections: list[str],
) -> tuple[list[OutputRecord], list[str]]:
    """处理一颗卫星的一个时次，生成所选投影的全部图片。"""
    _start_memwatch()
    records: list[OutputRecord] = []
    errors: list[str] = []
    t = t.replace(second=0, microsecond=0)
    product = opts.product_type
    product_name = product_tag(sat, product, opts.color)
    bands = sat.bands_for(product, opts.color)
    base_style = {
        "night": "bluewhite" if opts.color else "gray",
        "truecolor": "truecolor",
    }.get(product, "bluewhite")

    out_dir = opts.output_dir / f"{t:%Y%m%d}"
    data_dir = opts.data_dir / sat.key / f"{t:%Y%m%d}" / f"{t:%H%M}"
    out_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)

    log(f"{sat.display} {format_time(t)} UTC：准备数据（{', '.join(bands)}）")
    if product != "night":
        lon0 = (opts.region.lon_min + opts.region.lon_max) / 2.0
        lat0 = opts.region.center_lat
        sza0 = compute_sza(
            t,
            np.asarray([[lon0]], dtype=np.float64),
            np.asarray([[lat0]], dtype=np.float64),
        )
        if sza0 is not None and np.nanmean(sza0) > 95:
            msg = (
                f"{sat.display} {format_time(t)} UTC：区域中心是夜间，"
                "已跳过白天产品，不下载数据。"
            )
            warn("  " + msg)
            return records, [msg]
    try:
        files = download_time(
            sat,
            t,
            bands,
            data_dir,
            workers=opts.workers,
            segments=region_segments(opts.region),
        )
    except Exception as e:  # noqa: BLE001
        msg = f"{sat.display} {format_time(t)} 下载失败：{e}"
        error(msg)
        return records, [msg]
    _mem_debug("after download")

    log(f"  低内存模式：{len(files)} 个区域分段，按波段流水线处理")

    # 逐投影处理
    for proj_key in projections:
        if _cancelled(opts):
            warn("  收到停止请求，跳过剩余投影。")
            break
        try:
            area = build_area(proj_key, opts.region, opts.res_m, opts.res_deg)
            log(
                f"  [{area.proj.tag}] {area.width}×{area.height}，"
                f"{area.res_text}；{projection_note(proj_key, opts.region, opts.res_deg)}"
            )
            arrays = {}
            for band in bands:
                log(f"    读取 {band}（单波段，处理后释放）...")
                arrays[band] = _resample_one_band(
                    sat, files, band, area, opts, product
                )
                _mem_debug(f"after {band}")
            lons, lats = area.area.get_lonlats()
            sza = compute_sza(t, lons, lats)
            if product != "night" and sza is not None and np.nanmean(sza) > 95:
                msg = (
                    f"{sat.display} {format_time(t)} {area.proj.tag}：该区域是夜间，"
                    "已跳过白天产品；请选择当地白天时次。"
                )
                warn("  " + msg)
                errors.append(msg)
                continue
            main = color = night = None
            style_eff = base_style
            surface = None

            if product == "night":
                main = arrays[sat.main_band]
                color = arrays.get(sat.color_band) if opts.color else None

                night = night_mask(sza, opts.force_night_style)
                night_frac = 100.0
                if night.size > 1:
                    night_frac = float(np.mean(night > 0.9) * 100.0)
                    if night_frac < 5.0 and not opts.force_night_style:
                        warn(
                            f"  {t:%H:%M} UTC 该区域基本是白天，"
                            "已自动关闭蓝白着色/灯光底图的白天部分。"
                        )

                # 白天时着色实际不生效，文件名/标注改用 gray，避免误导
                if opts.color and night.size > 1 and night_frac < 5.0 and not opts.force_night_style:
                    style_eff = "gray"

                rgb, g, w = composite(main, color, night, opts.color)
                if opts.basemap:
                    surface = sample_basemap(opts.basemap, lons, lats)
                    rgb = apply_basemap(rgb, g, night, surface)
                st = stats(main, sza, w, night)
            else:
                r = arrays[sat.rgb_bands[0]]
                gg = arrays[sat.rgb_bands[1]]
                b = arrays[sat.rgb_bands[2]]
                rgb, g, w = composite_truecolor(r, gg, b, sza)
                st = stats_visible(
                    {
                        sat.rgb_bands[0]: r,
                        sat.rgb_bands[1]: gg,
                        sat.rgb_bands[2]: b,
                    },
                    sza,
                )
                if sza is not None and np.nanmean(sza) > 95:
                    warn(
                        f"  {t:%H:%M} UTC 该区域是夜间，真彩产品会接近全黑；"
                        "白天产品请选择当地白天时次。"
                    )

            rgb = zoom_rgb(rgb, opts.zoom)
            st["width"] = float(rgb.shape[1])
            st["height"] = float(rgb.shape[0])
            _mem_debug("after composite/zoom")

            base = _base_name(sat, t, area, opts, style_eff, product_name)
            clean_path = out_dir / f"{base}_nolabel.png"
            save_clean(rgb, clean_path, jpg=opts.jpg)
            _mem_debug("after save_clean")
            save_web_preview(clean_path)
            records.append(
                OutputRecord(
                    sat_key=sat.key,
                    satellite=sat.display,
                    time=t,
                    proj_key=proj_key,
                    proj_tag=area.proj.tag,
                    style=style_eff,
                    label="nolabel",
                    path=clean_path,
                    width=int(rgb.shape[1]),
                    height=int(rgb.shape[0]),
                    stats=dict(st),
                    product_type=product,
                    product_name=product_name,
                )
            )

            if opts.label:
                label_path = out_dir / f"{base}_label.png"
                save_labeled(
                    rgb,
                    label_path,
                    area,
                    sat.display,
                    product_name,
                    style_eff,
                    t,
                    coastline=opts.coastline,
                    grid=opts.grid,
                    jpg=opts.jpg,
                    zoom=opts.zoom,
                )
                _mem_debug("after save_labeled")
                save_web_preview(label_path)
                records.append(
                    OutputRecord(
                        sat_key=sat.key,
                        satellite=sat.display,
                        time=t,
                        proj_key=proj_key,
                        proj_tag=area.proj.tag,
                        style=style_eff,
                        label="label",
                        path=label_path,
                        width=int(rgb.shape[1]),
                        height=int(rgb.shape[0]),
                        stats=dict(st),
                        product_type=product,
                        product_name=product_name,
                    )
                )

            log(
                f"  [OK] {area.proj.tag} {rgb.shape[1]}×{rgb.shape[0]}："
                f"{clean_path.name}"
            )
            log(f"       {_stats_text(st, product, opts.color)}")
            del arrays, rgb, g, w, sza, main, color, night, surface
            gc.collect()
        except Exception as e:  # noqa: BLE001
            msg = f"{sat.display} {format_time(t)} {PROJECTIONS[proj_key].tag} 处理失败：{e}"
            error(msg)
            errors.append(msg)
            continue

    gc.collect()
    cleanup_ascii_links()
    if os.environ.get("GEO_DEBUG_MEM"):
        log(f"  [mem] peak RSS: {_MEM_PEAK['rss']:.0f} MB")

    if opts.clean:
        cleanup_dir(data_dir)

    return records, errors


def _resolve_jobs(opts: Options) -> tuple[list[tuple[Satellite, datetime]], list[str]]:
    jobs: list[tuple[Satellite, datetime]] = []
    errors: list[str] = []
    sats = [get_satellite(k) for k in opts.satellites]

    if opts.latest:
        for sat in sats:
            if _cancelled(opts):
                break
            t = find_latest(sat, opts.delay, opts.lookback)
            if t is None:
                msg = (
                    f"{sat.display} 在最近 {opts.lookback} 分钟内没有探测到可用数据"
                )
                error(msg)
                errors.append(msg)
                continue
            jobs.append((sat, t))
    else:
        for nominal in opts.times:
            for sat in sats:
                t = resolve_time(sat, nominal, window_minutes=30)
                if t is None:
                    msg = (
                        f"{sat.display} 在 {format_time(nominal)} 附近 30 分钟内无可用数据"
                    )
                    error(msg)
                    errors.append(msg)
                    continue
                jobs.append((sat, t))

    # 去重，按时间、卫星排序
    seen = set()
    unique = []
    for sat, t in jobs:
        key = (sat.key, t)
        if key in seen:
            continue
        seen.add(key)
        unique.append((sat, t))
    unique.sort(key=lambda x: (x[1], x[0].key))
    return unique, errors


def _write_manifest(opts: Options, records: list[OutputRecord]) -> Path | None:
    if not records:
        return None
    path = opts.output_dir / "manifest.csv"
    fields = [
        "created_utc",
        "time_utc",
        "satellite",
        "sat_key",
        "product_type",
        "product_name",
        "main_band",
        "color_band",
        "projection",
        "proj_tag",
        "style",
        "label",
        "width",
        "height",
        "bt_min_k",
        "bt_max_k",
        "value_min",
        "value_max",
        "value_mean",
        "cloud_fraction_pct",
        "sza_min_deg",
        "sza_max_deg",
        "night_fraction_pct",
        "region",
        "zoom",
        "basemap",
        "file",
    ]

    def key_of(row: dict) -> tuple:
        return (
            row.get("time_utc", ""),
            row.get("sat_key", ""),
            row.get("proj_tag", ""),
            row.get("style", ""),
            row.get("label", ""),
            row.get("file", ""),
        )

    existing: list[dict] = []
    existing_keys: set[tuple] = set()
    if path.is_file():
        try:
            with open(path, "r", newline="", encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    k = key_of(row)
                    if k not in existing_keys:
                        existing_keys.add(k)
                        existing.append(row)
        except Exception:
            existing, existing_keys = [], set()

    now = f"{utcnow():%Y-%m-%d %H:%M:%S}"
    new_rows: list[dict] = []
    for rec in records:
        sat = get_satellite(rec.sat_key)
        try:
            rel = rec.path.relative_to(opts.output_dir)
        except Exception:
            rel = rec.path.name
        if rec.product_type == "night":
            main_band = sat.main_band
            color_band = sat.color_band if opts.color else ""
        elif rec.product_type == "truecolor":
            main_band = "/".join(sat.rgb_bands)
            color_band = ""
        else:
            main_band = "/".join(sat.rgb_bands)
            color_band = ""
        row = {
            "created_utc": now,
            "time_utc": f"{rec.time:%Y-%m-%d %H:%M}",
            "satellite": rec.satellite,
            "sat_key": rec.sat_key,
            "product_type": rec.product_type,
            "product_name": rec.product_name,
            "main_band": main_band,
            "color_band": color_band,
            "projection": PROJECTIONS[rec.proj_key].label,
            "proj_tag": rec.proj_tag,
            "style": rec.style,
            "label": rec.label,
            "width": rec.width,
            "height": rec.height,
            "bt_min_k": f"{rec.stats.get('bt_min_k', float('nan')):.2f}",
            "bt_max_k": f"{rec.stats.get('bt_max_k', float('nan')):.2f}",
            "value_min": f"{rec.stats.get('value_min', float('nan')):.2f}",
            "value_max": f"{rec.stats.get('value_max', float('nan')):.2f}",
            "value_mean": f"{rec.stats.get('value_mean', float('nan')):.2f}",
            "cloud_fraction_pct": f"{rec.stats.get('cloud_fraction', 0):.2f}",
            "sza_min_deg": f"{rec.stats.get('sza_min_deg', float('nan')):.2f}",
            "sza_max_deg": f"{rec.stats.get('sza_max_deg', float('nan')):.2f}",
            "night_fraction_pct": f"{rec.stats.get('night_fraction', 0):.2f}",
            "region": opts.region.tag,
            "zoom": opts.zoom,
            "basemap": opts.basemap if rec.product_type == "night" else "",
            "file": str(rel),
        }
        k = key_of(row)
        if k not in existing_keys:
            existing_keys.add(k)
            new_rows.append(row)

    if not new_rows:
        # 没有新增也重写一次，顺便清掉历史重复行
        if not existing:
            return path
        log(f"清单无新增，保留 {len(existing)} 条记录：{path}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".csv.tmp")
        with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            for row in existing:
                writer.writerow(row)
            for row in new_rows:
                writer.writerow(row)
        tmp.replace(path)
        log(f"清单已更新：{path}")
        return path
    except Exception as e:  # noqa: BLE001
        warn(f"写清单失败：{e}")
        return None


def _make_compares(opts: Options, records: list[OutputRecord]) -> list[Path]:
    made: list[Path] = []
    if not opts.compare or not records:
        return made
    if not opts.latest and len(opts.times) != 1:
        warn("对比图只在单个时次下生成，已跳过。")
        return made
    sats = [get_satellite(k) for k in opts.satellites]
    if len(sats) < 2:
        warn("单星模式不支持双星对比，已跳过。")
        return made

    # 最新时次模式下两颗卫星的时次可能相差 10 分钟；
    # 每个卫星各取最新的一条记录即可。
    t = max(r.time for r in records)

    for proj_key in opts.projections:
        for label in ("label", "nolabel"):
            panels = []
            for sat in sats:
                candidates = [
                    r
                    for r in records
                    if r.sat_key == sat.key
                    and r.proj_key == proj_key
                    and r.label == label
                ]
                if candidates:
                    rec = max(candidates, key=lambda r: r.time)
                    panels.append(
                        (f"{sat.display}  {rec.time:%m-%d %H:%M} UTC", rec.path)
                    )
            if len(panels) < 2:
                continue
            out = (
                opts.output_dir
                / "对比"
                / f"COMPARE_{opts.region.tag}_{t:%Y%m%d_%H%M}_"
                f"{PROJECTIONS[proj_key].tag}_{label}.png"
            )
            p = make_compare(panels, out)
            if p:
                made.append(p)
                log(f"对比图：{p}")
    return made


def _make_gifs(opts: Options, records: list[OutputRecord]) -> list[Path]:
    made: list[Path] = []
    if not opts.gif:
        return made
    groups: dict[tuple[str, str, str, str], list[OutputRecord]] = {}
    for r in records:
        key = (r.sat_key, r.proj_key, r.style, r.label)
        groups.setdefault(key, []).append(r)

    for (sat_key, proj_key, style, label), recs in groups.items():
        # 有 label 就优先做 label 动画，避免重复
        if label == "nolabel" and (sat_key, proj_key, style, "label") in groups:
            continue
        recs = sorted(recs, key=lambda r: r.time)
        if len(recs) < 2:
            continue
        sat = get_satellite(sat_key)
        out = (
            opts.output_dir
            / "动画"
            / f"ANIM_{sat.tag}_{PROJECTIONS[proj_key].tag}_{style}_{label}_"
            f"{recs[0].time:%Y%m%d_%H%M}_{recs[-1].time:%Y%m%d_%H%M}.gif"
        )
        p = make_gif([r.path for r in recs], out)
        if p:
            made.append(p)
            log(f"动画：{p}")
    return made


def run(opts: Options) -> int:
    try:
        opts.validate()
    except Exception as e:  # noqa: BLE001
        error(f"参数错误：{e}")
        return 2

    opts.output_dir.mkdir(parents=True, exist_ok=True)
    opts.data_dir.mkdir(parents=True, exist_ok=True)

    if _cancelled(opts):
        warn("任务在开始前已取消。")
        return 130

    log("=" * 72)
    log(f"{'静止气象卫星 GEOcolor 产品生成器':^60}")
    log("=" * 72)
    log(f"区域：{opts.region.desc}（{opts.region.tag}）")
    log(
        "卫星："
        + "、".join(get_satellite(k).display for k in opts.satellites)
        + "；投影："
        + "、".join(PROJECTIONS[p].tag for p in opts.projections)
    )
    product_text = {
        "night": "夜间红外 GEOcolor",
        "truecolor": "白天真彩 RGB（区域简化版）",
    }.get(opts.product_type, opts.product_type)
    log(f"产品：{product_text}")
    if opts.product_type == "night":
        log(
            f"分辨率：墨卡托 {opts.res_m} m / 等经纬 {opts.res_deg}°；"
            f"放大 {opts.zoom}×；着色：{'开' if opts.color else '关'}；"
            f"底图：{'开' if opts.basemap else '关'}"
        )
    else:
        log(
            f"分辨率：墨卡托 {opts.res_m} m / 等经纬 {opts.res_deg}°；"
            f"放大 {opts.zoom}×"
        )
    if opts.times:
        log(f"时次：{'、'.join(format_time(t) for t in opts.times)} UTC")
    else:
        log("时次：自动探测最新")
    log(f"输出：{opts.output_dir}")
    log("-" * 72)

    jobs, failures = _resolve_jobs(opts)
    if not jobs:
        error("没有可处理的任务。请检查网络、时次或卫星选择。")
        return 1

    all_records: list[OutputRecord] = []
    cancelled = False
    for sat, t in jobs:
        if _cancelled(opts):
            cancelled = True
            warn("已收到停止请求，结束当前任务。")
            break
        log("")
        log(f"▶ {sat.display}  {format_time(t)} UTC")
        records, errs = process_target(sat, t, opts, opts.projections)
        all_records.extend(records)
        failures.extend(errs)

    if _cancelled(opts):
        cancelled = True

    if not all_records:
        if cancelled:
            warn("任务已停止，尚未生成图片。")
            return 130
        error("本次没有生成任何图片。")
        for f in failures:
            error(f)
        return 1

    if cancelled:
        # 已生成的图片仍然写清单，方便继续使用
        _write_manifest(opts, all_records)
        log("")
        log("=" * 72)
        log(f"任务已停止：已生成 {len(all_records)} 个图片文件")
        if failures:
            log(f"失败：{len(failures)} 项")
        log(f"输出目录：{opts.output_dir}")
        log("=" * 72)
        return 130

    compares = _make_compares(opts, all_records)
    gifs = _make_gifs(opts, all_records)
    manifest = _write_manifest(opts, all_records)

    log("")
    log("=" * 72)
    log(f"完成：{len(all_records)} 个图片文件")
    if compares:
        log(f"       {len(compares)} 张对比图")
    if gifs:
        log(f"       {len(gifs)} 个 GIF 动画")
    if manifest:
        log(f"       清单：{manifest}")
    if failures:
        log(f"失败：{len(failures)} 项")
        for f in failures[:10]:
            log(f"  - {f}")
    log(f"输出目录：{opts.output_dir}")
    log("=" * 72)

    if opts.open_folder:
        try:
            os.startfile(str(opts.output_dir))  # type: ignore[attr-defined]
        except Exception:
            pass

    return 2 if failures else 0
