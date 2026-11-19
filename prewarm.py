# -*- coding: utf-8 -*-
"""滚动预热最近 N 小时的 10 分钟云图，并自动清理过期帧。

默认：最近 3 小时、每 10 分钟一帧、每 5 分钟检查一次；只补缺失帧。
用法：
    python prewarm.py
    python prewarm.py --hours 3 --step 10 --interval 5
    python prewarm.py --once --sat h9 --product night --proj eqc
"""
from __future__ import annotations

import argparse
import re
import shutil
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

# 控制台不支持 ▶ 等字符时替换，不要让预热进程因编码崩掉
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except Exception:
        pass

from geo_night import pipeline  # noqa: E402
from geo_night.core import (  # noqa: E402
    PROJECTIONS,
    config_to_options,
    load_config,
    resolve_path,
    utcnow,
)
from geo_night.process import compute_sza  # noqa: E402
from geo_night.sources import (  # noqa: E402
    get_satellite,
    product_tag,
    remote_exists,
)

TS_RE = re.compile(r"_(\d{8})_(\d{4})_")


def _floor_time(t: datetime, step: int) -> datetime:
    t = t.replace(second=0, microsecond=0)
    return t.replace(minute=t.minute - t.minute % step)


def desired_times(hours: int, step: int, delay: int, count: int = 0) -> list[datetime]:
    end = _floor_time(utcnow() - timedelta(minutes=delay), step)
    n = max(1, count) if count else max(1, hours * 60 // step + 1)
    return [end - timedelta(minutes=step * i) for i in range(n)]


def _product_name(sat, product: str) -> str:
    return product_tag(sat, product, color=(product == "night"))


def _file_hour(name: str) -> datetime | None:
    m = TS_RE.search(name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M")
    except Exception:
        return None


def has_output(out_dir: Path, sat, product: str, proj: str, t: datetime) -> bool:
    prod = _product_name(sat, product)
    proj_tag = PROJECTIONS[proj].tag
    date = f"{t:%Y%m%d}"
    hm = f"{t:%H%M}"
    day_dir = out_dir / date
    if not day_dir.is_dir():
        return False
    pattern = f"*{sat.tag}_{prod}_*{date}_{hm}_{proj_tag}_*_nolabel.png"
    return any(day_dir.glob(pattern))


def missing_times(
    opts, sat, product: str, proj: str, times: list[datetime]
) -> list[datetime]:
    bands = sat.bands_for(product, color=(product == "night"))
    lon0 = (opts.region.lon_min + opts.region.lon_max) / 2.0
    lat0 = opts.region.center_lat
    out: list[datetime] = []
    seen: set[datetime] = set()
    for t in times:
        if has_output(opts.output_dir, sat, product, proj, t):
            continue
        # 当前时次要素不全时，最多回退 3 个 10 分钟时次
        for k in range(4):
            cand = t - timedelta(minutes=10 * k)
            if k and has_output(opts.output_dir, sat, product, proj, cand):
                break
            sza = compute_sza(
                cand,
                np.asarray([[lon0]], dtype=np.float64),
                np.asarray([[lat0]], dtype=np.float64),
            )
            if sza is not None:
                sza_mean = float(np.nanmean(sza))
                if product == "night" and sza_mean < 90:
                    break
                if product != "night" and sza_mean > 95:
                    break
            if has_output(opts.output_dir, sat, product, proj, cand):
                break
            if remote_exists(sat, cand, bands):
                if cand not in seen:
                    out.append(cand)
                    seen.add(cand)
                break
    return out


def prune(opts, product: str, proj: str, keep_minutes: int) -> int:
    """删除滚动窗口外的产品帧、预览 sidecar、缩略图缓存和原始数据。"""
    cutoff = utcnow() - timedelta(minutes=keep_minutes)
    proj_tag = PROJECTIONS[proj].tag
    removed = 0
    out_dir = opts.output_dir
    sats = [get_satellite(k) for k in opts.satellites]
    for sat in sats:
        prod = _product_name(sat, product)
        for p in list(out_dir.rglob("*.png")):
            t = _file_hour(p.name)
            if t is None or t >= cutoff:
                continue
            if not p.name.startswith(f"{sat.tag}_{prod}_"):
                continue
            if f"_{proj_tag}_" not in p.name:
                continue
            for extra in (
                p,
                p.with_suffix(".preview.webp"),
                p.with_suffix(".preview.avif"),
                p.with_suffix(".preview.jpg"),
                p.with_suffix(".jpg"),
            ):
                try:
                    if extra.is_file():
                        extra.unlink()
                        removed += 1
                except Exception:
                    pass
        # 原始数据：只清理当前卫星
        sat_data = opts.data_dir / sat.key
        if sat_data.is_dir():
            for d in sat_data.glob("*/*"):
                if not d.is_dir():
                    continue
                try:
                    t = datetime.strptime(d.parent.name + d.name, "%Y%m%d%H%M")
                except Exception:
                    continue
                if t >= cutoff:
                    continue
                try:
                    shutil.rmtree(d)
                    removed += 1
                except Exception:
                    pass
    # 缩略图缓存按修改时间清理
    thumb_dir = out_dir / ".thumbs"
    if thumb_dir.is_dir():
        for p in thumb_dir.rglob("*"):
            try:
                if p.is_file() and datetime.fromtimestamp(p.stat().st_mtime) < cutoff:
                    p.unlink()
            except Exception:
                pass
    # 中断留下的临时文件
    for p in out_dir.rglob("*.part"):
        try:
            if p.is_file() and datetime.fromtimestamp(p.stat().st_mtime) < cutoff:
                p.unlink()
        except Exception:
            pass
    return removed


def build_opts(args):
    opts = config_to_options(load_config())
    opts.latest = True
    opts.times = []
    opts.product_type = args.products_list[0]
    opts.satellites = ["h9"]
    opts.projections = [args.proj]
    opts.label = True
    opts.compare = False
    opts.gif = False
    # 多个产品共用同一份原始数据；本轮结束后统一清理
    opts.clean = False
    opts.color = args.products_list[0] == "night"
    if args.products_list[0] == "truecolor":
        opts.res_m, opts.res_deg, opts.zoom = 1000, 0.01, 1
        opts.basemap = ""
    else:
        opts.res_m, opts.res_deg, opts.zoom = 2000, 0.02, 2
    if args.output:
        opts.output_dir = resolve_path(args.output)
    if args.data_dir:
        opts.data_dir = resolve_path(args.data_dir)
    opts.validate()
    opts.latest = False
    return opts


def configure_product(opts, product: str, base_basemap: str) -> None:
    opts.product_type = product
    opts.color = product == "night"
    if product == "truecolor":
        opts.res_m, opts.res_deg, opts.zoom = 1000, 0.01, 1
        opts.basemap = ""
    else:
        opts.res_m, opts.res_deg, opts.zoom = 2000, 0.02, 2
        opts.basemap = base_basemap


def purge_raw(opts, times: list[datetime]) -> int:
    """本轮多产品共享完后删除当前窗口的原始数据。"""
    removed = 0
    for sat_key in opts.satellites:
        for t in times:
            d = opts.data_dir / sat_key / f"{t:%Y%m%d}" / f"{t:%H%M}"
            if d.is_dir():
                try:
                    shutil.rmtree(d)
                    removed += 1
                except Exception:
                    pass
    return removed


def one_pass(opts, args) -> None:
    times = desired_times(args.hours, args.step, args.delay, args.count)
    all_sats = list(opts.satellites)
    base_basemap = opts.basemap
    products = list(args.products_list)
    # 同一个滚动窗口只保留一种产品：最新时次是夜间就夜间红外，否则真彩
    if len(products) > 1:
        lon0 = (opts.region.lon_min + opts.region.lon_max) / 2.0
        lat0 = opts.region.center_lat
        sza_latest = compute_sza(
            times[0],
            np.asarray([[lon0]], dtype=np.float64),
            np.asarray([[lat0]], dtype=np.float64),
        )
        chosen = "night"
        if sza_latest is not None and float(np.nanmean(sza_latest)) <= 95:
            chosen = "truecolor"
        products = [chosen]
    print(
        f"[预热] 窗口 {times[-1]:%H:%M}–{times[0]:%H:%M} UTC，"
        f"{len(times)} 帧 / {args.step} 分钟；产品={','.join(products)}"
    )
    for product in products:
        configure_product(opts, product, base_basemap)
        print(f"[预热] 产品 {product}")
        for sat_key in all_sats:
            sat = get_satellite(sat_key)
            missing = missing_times(opts, sat, product, args.proj, times)
            if not missing:
                print(f"  {sat.display}：已完整")
                continue
            print(f"  {sat.display}：缺 {len(missing)} 帧")
            if args.dry_run:
                print("    " + "、".join(f"{t:%H:%M}" for t in missing))
                continue
            opts.satellites = [sat_key]
            opts.times = missing
            try:
                code = pipeline.run(opts)
                print(f"  {sat.display} 退出码={code}")
            except Exception as e:  # noqa: BLE001
                print(f"  {sat.display} 失败：{e}")
        opts.satellites = all_sats
    if args.dry_run:
        return
    if not args.keep_raw:
        purged = purge_raw(opts, times)
        if purged:
            print(f"[预热] 清理本轮原始数据 {purged} 个目录")
    for product in args.products_list:
        removed = prune(opts, product, args.proj, args.keep_minutes)
        if removed:
            print(f"[预热] 清理 {product} 过期文件 {removed} 个")


def main() -> int:
    parser = argparse.ArgumentParser(description="滚动预热最近 N 帧云图")
    parser.add_argument("--hours", type=int, default=3, help="按小时计算帧数（--count 为 0 时）")
    parser.add_argument("--step", type=int, default=30, help="帧间隔（分钟）")
    parser.add_argument("--count", type=int, default=6, help="总帧数；默认 6")
    parser.add_argument("--interval", type=int, default=5, help="检查间隔（分钟）")
    parser.add_argument("--once", action="store_true", help="只跑一轮")
    parser.add_argument("--products", default="night,truecolor",
                        help="逗号分隔：night,truecolor")
    parser.add_argument("--product", choices=["night", "truecolor"], default="",
                        help="只做单个产品（兼容旧参数）")
    parser.add_argument("--sat", choices=["h9"], default="h9")
    parser.add_argument("--proj", choices=["merc", "eqc", "eqc-cos"], default="eqc")
    parser.add_argument("--delay", type=int, default=20, help="数据延迟（分钟）")
    parser.add_argument("--keep-minutes", type=int, default=200, help="清理阈值（分钟）")
    parser.add_argument("--output", default="", help="产品输出目录（默认读配置）")
    parser.add_argument("--data-dir", default="", help="原始数据目录（默认读配置）")
    parser.add_argument("--keep-raw", action="store_true", help="保留原始数据")
    parser.add_argument("--dry-run", action="store_true", help="只列出缺帧，不下载/出图")
    args = parser.parse_args()

    products = [p.strip() for p in args.products.split(",") if p.strip()]
    if args.product:
        products = [args.product]
    bad = [p for p in products if p not in ("night", "truecolor")]
    if not products or bad:
        parser.error(f"产品无效：{bad or products}")
    args.products_list = products

    opts = build_opts(args)
    opts.output_dir.mkdir(parents=True, exist_ok=True)
    lock_file = None
    try:
        import msvcrt  # Windows 文件锁，防止自动更新器重复启动

        lock_file = open(opts.output_dir / ".prewarm.lock", "a+")
        lock_file.seek(0, 2)
        if lock_file.tell() == 0:
            lock_file.write(" ")
            lock_file.flush()
        lock_file.seek(0)
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
    except Exception:
        print("[预热] 已有一个自动更新器在运行，本次退出")
        return 0
    print(
        f"[预热] 卫星={args.sat} 投影={args.proj} 每 {args.step} 分钟 × {args.count} 帧，"
        f"检查间隔={args.interval}min 输出={opts.output_dir}"
    )
    while True:
        try:
            one_pass(opts, args)
        except KeyboardInterrupt:
            print("\n[预热] 已停止")
            return 0
        except Exception as e:  # noqa: BLE001
            print(f"[预热] 本轮失败：{e}")
        if args.once:
            return 0
        try:
            time.sleep(max(1, args.interval) * 60)
        except KeyboardInterrupt:
            print("\n[预热] 已停止")
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
