# -*- coding: utf-8 -*-
"""
命令行入口与交互菜单。
"""
from __future__ import annotations

import argparse
import logging
import sys
import traceback
import warnings
from datetime import datetime, timedelta
from pathlib import Path

from .core import (
    APP_NAME,
    BASE_DIR,
    CONFIG_PATH,
    DEFAULT_CONFIG,
    PROJECTIONS,
    PROJECTION_ORDER,
    VERSION,
    Options,
    Region,
    config_to_options,
    error,
    format_local_utc8,
    format_time,
    is_latest,
    load_config,
    log,
    options_to_config,
    parse_time,
    parse_time_list,
    resolve_path,
    round_down_10,
    save_config,
    time_range,
    utcnow,
    warn,
)
from .pipeline import run
from .sources import SATELLITES, get_satellite


# --------------------------------------------------------------------------
# 命令行
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="GEOcolor产品生成器",
        description=(
            "生成 Himawari-9 的夜间红外 GEOcolor 和白天真彩 RGB。\n"
            "默认区域 15–25°N、105–120°E；默认墨卡托+两种等经纬。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  交互菜单：python run.py\n"
            "  最新夜间全部投影：python run.py --sat h9 --time latest\n"
            "  白天真彩：python run.py --sat h9 --product truecolor --time 2026-11-15T04:50 --proj eqc\n"
            "  批量时段并做 GIF：python run.py --sat h9 --product night --start 2026-11-14T18:00 --end 2026-11-14T20:00 --gif\n"
        ),
    )
    p.add_argument("--sat", choices=["h9"], default=None, help="卫星：Himawari-9")
    p.add_argument("--time", default=None,
                   help="单个时次（UTC）：latest 或 2026-11-14 18:20 / 202611141820")
    p.add_argument("--times", default=None,
                   help="多个时次，逗号分隔，例如 '2026-11-14 18:00,2026-11-14 18:10'")
    p.add_argument("--start", default=None, help="批量起始时次（UTC）")
    p.add_argument("--end", default=None, help="批量结束时次（UTC）")
    p.add_argument("--step", type=int, default=10, help="批量步长（分钟，默认 10）")
    p.add_argument("--proj", choices=["merc", "eqc", "eqc-cos", "all"], default=None,
                   help="投影：merc / eqc / eqc-cos / all")
    p.add_argument("--product", choices=["night", "truecolor"], default=None,
                   help="产品：night 夜间红外 / truecolor 白天真彩")
    p.add_argument("--region", nargs=4, type=float,
                   metavar=("LAT_MIN", "LAT_MAX", "LON_MIN", "LON_MAX"),
                   default=None, help="自定义范围，默认 15 25 105 120")
    p.add_argument("--zoom", type=int, choices=[1, 2, 3, 4], default=None,
                   help="放大倍数（默认 2）")
    p.add_argument("--res", type=int, default=None, help="墨卡托分辨率（米，默认 2000）")
    p.add_argument("--res-deg", type=float, default=None,
                   help="等经纬基础分辨率（度，默认 0.02）")
    p.add_argument("--basemap", default=None, help="BlackMarble TIFF 路径")
    p.add_argument("--no-basemap", action="store_true", help="不叠加夜间灯光底图")
    p.add_argument("--color", action=argparse.BooleanOptionalAction, default=None,
                   help="低云蓝白着色（默认开）")
    p.add_argument("--coast", action=argparse.BooleanOptionalAction, default=None,
                   help="海岸线（默认开）")
    p.add_argument("--grid", action=argparse.BooleanOptionalAction, default=None,
                   help="经纬网（默认开）")
    p.add_argument("--label", action=argparse.BooleanOptionalAction, default=None,
                   help="时间/区域标注图（默认开；关掉只出无标注图）")
    p.add_argument("--jpg", action="store_true", help="同时输出 JPG")
    p.add_argument("--gif", action="store_true", help="批量时生成 GIF 动画")
    p.add_argument("--clean", action="store_true", help="处理完删除该时次原始数据")
    p.add_argument("--open", action="store_true", help="完成后打开输出文件夹")
    p.add_argument("--out", default=None, help="输出目录")
    p.add_argument("--data-dir", default=None, help="数据缓存目录")
    p.add_argument("--config", default=None, help="配置文件路径")
    p.add_argument("--workers", type=int, default=None, help="下载线程数（默认 16）")
    p.add_argument("--delay", type=int, default=None, help="自动探测延迟分钟（默认 20）")
    p.add_argument("--lookback", type=int, default=None,
                   help="自动探测回溯分钟（默认 180）")
    p.add_argument("--force-night-style", action="store_true",
                   help="白天也强制使用夜间着色/灯光底图（一般不需要）")
    p.add_argument("--yes", "-y", action="store_true",
                   help="不进入交互菜单，使用默认/配置参数直接运行")
    p.add_argument("--selftest", action="store_true", help="离线自检并生成示例图")
    p.add_argument("--debug", action="store_true", help="异常时打印完整堆栈")
    p.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return p


def _apply_cli(opts: Options, args: argparse.Namespace, cfg: dict) -> Options:
    if args.region:
        opts.region = Region(
            lat_min=args.region[0],
            lat_max=args.region[1],
            lon_min=args.region[2],
            lon_max=args.region[3],
        )
    if args.sat:
        opts.satellites = ["h9"]
    if args.proj:
        opts.projections = (
            list(PROJECTION_ORDER) if args.proj == "all" else [args.proj]
        )
    if args.product:
        opts.product_type = args.product
        # 真彩默认用 1 km、单倍放大
        if args.res is None and args.product == "truecolor":
            opts.res_m = 1000
        if args.res_deg is None and args.product == "truecolor":
            opts.res_deg = 0.01
        if args.zoom is None:
            opts.zoom = 1
    if opts.product_type != "night":
        opts.color = False
        opts.basemap = ""

    # 时次
    if args.times:
        opts.times = parse_time_list(args.times)
        opts.latest = False
    elif args.start or args.end:
        if not (args.start and args.end):
            raise ValueError("批量模式需要同时提供 --start 和 --end")
        start = parse_time(args.start)
        end = parse_time(args.end)
        opts.times = time_range(start, end, args.step)
        opts.latest = False
    elif args.time:
        if is_latest(args.time):
            opts.latest = True
            opts.times = []
        else:
            opts.times = [parse_time(args.time)]
            opts.latest = False
    else:
        opts.latest = True
        opts.times = []

    if args.zoom is not None:
        opts.zoom = args.zoom
    if args.res is not None:
        opts.res_m = args.res
    if args.res_deg is not None:
        opts.res_deg = args.res_deg
    if args.no_basemap:
        opts.basemap = ""
    elif args.basemap is not None:
        opts.basemap = str(resolve_path(args.basemap))
    if args.color is not None:
        opts.color = bool(args.color)
    if args.coast is not None:
        opts.coastline = bool(args.coast)
    if args.grid is not None:
        opts.grid = bool(args.grid)
    if args.label is not None:
        opts.label = bool(args.label)
    if args.jpg:
        opts.jpg = True
    if args.out:
        opts.output_dir = resolve_path(args.out)
    if args.data_dir:
        opts.data_dir = resolve_path(args.data_dir)
    if args.workers is not None:
        opts.workers = args.workers
    if args.delay is not None:
        opts.delay = args.delay
    if args.lookback is not None:
        opts.lookback = args.lookback
    if args.gif:
        opts.gif = True
    if args.clean:
        opts.clean = True
    if args.open:
        opts.open_folder = True
    if args.force_night_style:
        opts.force_night_style = True
    return opts


def options_from_args(args: argparse.Namespace) -> Options:
    cfg = load_config(args.config)
    opts = config_to_options(cfg)
    opts = _apply_cli(opts, args, cfg)
    opts.validate()
    return opts


# --------------------------------------------------------------------------
# 交互菜单
# --------------------------------------------------------------------------
def _ask(prompt: str, default: str = "") -> str:
    s = input(prompt).strip()
    return s if s else default


def _ask_yes(prompt: str, default: bool = True) -> bool:
    s = input(prompt).strip().lower()
    if not s:
        return default
    return s in {"y", "yes", "是", "1", "true", "好", "要"}


def _print_header() -> None:
    print("=" * 68)
    print(f"  {APP_NAME}  v{VERSION}")
    print("  区域：15–25°N，105–120°E（可在配置/命令行修改）")
    print("  产品：夜间红外 / 白天真彩")
    print("=" * 68)


def _choose_product() -> str:
    print("\n[1/6] 产品类型")
    print("  1. 夜间红外 GEOcolor（B14−B07）")
    print("  2. 白天真彩 RGB（区域简化版）")
    ch = _ask("请选择 (1/2，默认 1)：", "1")
    if ch == "2":
        return "truecolor"
    return "night"


def _choose_times() -> tuple[bool, list[datetime]]:
    print("\n[2/6] 时次（全部为 UTC；北京时间 = UTC + 8 小时）")
    print("  1. 自动探测最新时次")
    print("  2. 手动指定单个时次")
    print("  3. 批量时段")
    ch = _ask("请选择 (1/2/3，默认 1)：", "1")

    if ch == "2":
        default = format_time(round_down_10(utcnow() - timedelta(minutes=30)))
        print(f"  提示：现在 UTC {utcnow():%Y-%m-%d %H:%M}，"
              f"北京时间 {format_local_utc8(utcnow())}")
        s = _ask(f"  请输入 UTC 时次（如 {default}）：", default)
        t = parse_time(s)
        return False, [t]

    if ch == "3":
        end_default = round_down_10(utcnow() - timedelta(minutes=30))
        start_default = end_default - timedelta(hours=3)
        print(f"  提示：现在 UTC {utcnow():%Y-%m-%d %H:%M}")
        s1 = _ask(f"  起始 UTC 时次（默认 {format_time(start_default)}）：",
                  format_time(start_default))
        s2 = _ask(f"  结束 UTC 时次（默认 {format_time(end_default)}）：",
                  format_time(end_default))
        step = _ask("  间隔分钟（默认 10）：", "10")
        try:
            step_i = int(step)
        except ValueError:
            step_i = 10
        times = time_range(parse_time(s1), parse_time(s2), step_i)
        print(f"  共 {len(times)} 个时次。")
        return False, times

    return True, []


def _choose_projections() -> list[str]:
    print("\n[3/6] 投影")
    print("  1. 墨卡托（等角，形状最自然）")
    print("  2. 等经纬（无修正，标准矩形网格）")
    print("  3. 等经纬（余弦修正，像素近似正方）")
    print("  4. 全部生成（推荐）")
    ch = _ask("请选择 (1/2/3/4，默认 4)：", "4")
    if ch == "1":
        return ["merc"]
    if ch == "2":
        return ["eqc"]
    if ch == "3":
        return ["eqc-cos"]
    return list(PROJECTION_ORDER)


def _choose_basemap(cfg: dict) -> str:
    current = str(cfg.get("basemap", "") or "")
    print("\n  夜间灯光底图（BlackMarble）")
    if current and Path(current).is_file():
        print(f"  当前：{current}")
        if not _ask_yes("  是否修改底图路径？(y/N)：", False):
            return current
        p = _ask("  新的 TIFF 路径（回车跳过底图）：", "")
    else:
        print("  未找到默认底图。可输入 BlackMarble TIFF 路径，或直接回车跳过。")
        p = _ask("  底图路径（回车跳过）：", "")
    p = p.strip().strip('"').strip("'")
    if not p:
        return ""
    if not Path(p).is_file():
        warn(f"文件不存在，已跳过底图：{p}")
        return ""
    return p


def _choose_options(opts: Options, cfg: dict) -> Options:
    print("\n[4/6] 出图选项（直接回车使用括号内默认值）")
    if opts.product_type == "night":
        opts.color = _ask_yes("  低云蓝白着色？(Y/n)：", True)
        opts.basemap = _choose_basemap(cfg)
    else:
        opts.color = False
        opts.basemap = ""
        print("  白天产品：跳过低云蓝白着色和夜间灯光底图。")
    opts.coastline = _ask_yes("  绘制海岸线？(Y/n)：", True)
    opts.grid = _ask_yes("  绘制经纬网？(Y/n)：", True)
    opts.label = _ask_yes("  添加时间/区域标注？(Y/n)：", True)
    z = _ask(f"  放大倍数 1/2/3/4（默认 {opts.zoom}）：", str(opts.zoom))
    try:
        opts.zoom = int(z)
        if opts.zoom not in (1, 2, 3, 4):
            opts.zoom = 2
    except ValueError:
        opts.zoom = 2
    opts.jpg = _ask_yes("  同时输出 JPG？(y/N)：", False)
    opts.gif = _ask_yes("  批量时生成 GIF 动画？(y/N)：", False)
    return opts


def interactive() -> Options | None:
    _print_header()
    cfg = load_config()
    opts = config_to_options(cfg)

    opts.product_type = _choose_product()
    if opts.product_type == "truecolor":
        opts.res_m, opts.res_deg, opts.zoom = 1000, 0.01, 1

    opts.satellites = ["h9"]
    opts.latest, opts.times = _choose_times()
    opts.projections = _choose_projections()
    opts = _choose_options(opts, cfg)

    print("\n[5/6] 输出目录")
    default_out = str(opts.output_dir)
    out = _ask(f"  输出目录（默认 {default_out}）：", default_out)
    opts.output_dir = Path(out).expanduser()

    print("\n[6/6] 确认")
    print("-" * 68)
    print("即将生成：")
    print("  产品：" + {"night": "夜间红外 GEOcolor", "truecolor": "白天真彩 RGB"}.get(opts.product_type, opts.product_type))
    print("  卫星：" + "、".join(get_satellite(s).display for s in opts.satellites))
    if opts.latest:
        print("  时次：自动探测最新")
    elif len(opts.times) == 1:
        print(f"  时次：{format_time(opts.times[0])} UTC")
    else:
        print(
            f"  时次：{format_time(opts.times[0])} ~ "
            f"{format_time(opts.times[-1])} UTC，共 {len(opts.times)} 个"
        )
    print("  投影：" + "、".join(PROJECTIONS[p].label for p in opts.projections))
    print(f"  区域：{opts.region.desc}；放大 {opts.zoom}×")
    print(
        f"  着色：{'开' if opts.color else '关'}；"
        f"底图：{'开' if opts.basemap else '关'}；"
        f"海岸线：{'开' if opts.coastline else '关'}；"
        f"网格：{'开' if opts.grid else '关'}"
    )
    print(f"  输出：{opts.output_dir}")
    print("-" * 68)
    if not _ask_yes("开始生成？(Y/n)：", True):
        print("已取消。")
        return None

    # 保存本次配置，下次直接沿用
    try:
        save_config(options_to_config(opts, cfg))
    except Exception:
        pass
    return opts


# --------------------------------------------------------------------------
# 主入口
# --------------------------------------------------------------------------
def _setup_console() -> None:
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
            sys.stderr.reconfigure(encoding="utf-8")
        except Exception:
            pass
    # 过滤 satpy/pyresample/pyproj 的已知噪声，不影响真正报错
    warnings.filterwarnings("ignore", category=UserWarning, module="pyproj")
    warnings.filterwarnings("ignore", category=RuntimeWarning, module="dask")
    warnings.filterwarnings("ignore", message=".*The specified chunks.*")
    warnings.filterwarnings("ignore", message=".*chunks separate the stored chunks.*")
    logging.getLogger("pyresample").setLevel(logging.ERROR)


def main(argv: list[str] | None = None) -> int:
    _setup_console()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.selftest:
        from .selftest import run_selftest

        return 0 if run_selftest() else 1

    interactive_mode = (argv is None and len(sys.argv) == 1 and not args.yes)
    try:
        if interactive_mode:
            opts = interactive()
            if opts is None:
                return 0
        else:
            opts = options_from_args(args)
    except KeyboardInterrupt:
        print("\n已取消。")
        return 130
    except Exception as e:  # noqa: BLE001
        error(f"初始化失败：{e}")
        if args.debug:
            traceback.print_exc()
        return 2

    try:
        code = run(opts)
    except KeyboardInterrupt:
        print("\n已中断。")
        return 130
    except Exception as e:  # noqa: BLE001
        error(f"运行失败：{e}")
        if args.debug:
            traceback.print_exc()
        return 2

    if interactive_mode:
        try:
            input("\n按回车键退出...")
        except Exception:
            pass
    return code
