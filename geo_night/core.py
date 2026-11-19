# -*- coding: utf-8 -*-
"""
基础模块：版本、区域、投影、运行选项、配置文件、UTC 时次解析。
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

VERSION = "1.0.0"
APP_NAME = "静止气象卫星 GEOcolor 产品生成器"
PKG_DIR = Path(__file__).resolve().parent
BASE_DIR = PKG_DIR.parent
CONFIG_PATH = BASE_DIR / "配置.json"
UTC = timezone.utc


# --------------------------------------------------------------------------
# 控制台输出
# --------------------------------------------------------------------------
def utcnow() -> datetime:
    """当前 UTC 时间（naive，避免 datetime.utcnow 的弃用警告）。"""
    return datetime.now(UTC).replace(tzinfo=None)


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def warn(msg: str) -> None:
    print(f"[!] {msg}", flush=True)


def error(msg: str) -> None:
    print(f"[错误] {msg}", flush=True)


def format_bytes(n: float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


# --------------------------------------------------------------------------
# 区域
# --------------------------------------------------------------------------
def _span_tag(a: float, b: float, pos: str, neg: str) -> str:
    if a >= 0 and b >= 0:
        return f"{a:g}-{b:g}{pos}"
    if a < 0 and b < 0:
        return f"{abs(b):g}-{abs(a):g}{neg}"
    return f"{abs(a):g}{neg}-{b:g}{pos}"


@dataclass
class Region:
    """经纬度范围（度，东经/北纬为正）。"""

    lat_min: float = 15.0
    lat_max: float = 25.0
    lon_min: float = 105.0
    lon_max: float = 120.0
    name: str = "南海北部"

    def validate(self) -> None:
        if not (-89.0 <= self.lat_min < self.lat_max <= 89.0):
            raise ValueError(
                f"纬度范围无效：{self.lat_min} ~ {self.lat_max}，"
                "要求 -89 <= lat_min < lat_max <= 89（墨卡托不能到极点）"
            )
        if self.lon_min >= self.lon_max:
            raise ValueError(f"经度范围无效：{self.lon_min} ~ {self.lon_max}")
        if self.lon_max - self.lon_min > 350:
            raise ValueError("经度跨度过大，请缩小范围")

    @property
    def tag(self) -> str:
        return f"{_span_tag(self.lat_min, self.lat_max, 'N', 'S')}_{_span_tag(self.lon_min, self.lon_max, 'E', 'W')}"

    @property
    def desc(self) -> str:
        lat = f"{abs(self.lat_min):g}–{abs(self.lat_max):g}°{'N' if self.lat_max >= 0 else 'S'}"
        lon = f"{abs(self.lon_min):g}–{abs(self.lon_max):g}°{'E' if self.lon_max >= 0 else 'W'}"
        return f"{lat}, {lon}"

    @property
    def center_lat(self) -> float:
        return (self.lat_min + self.lat_max) / 2.0

    def as_dict(self) -> dict:
        return {
            "lat_min": self.lat_min,
            "lat_max": self.lat_max,
            "lon_min": self.lon_min,
            "lon_max": self.lon_max,
            "name": self.name,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Region":
        return cls(
            lat_min=float(d.get("lat_min", 15.0)),
            lat_max=float(d.get("lat_max", 25.0)),
            lon_min=float(d.get("lon_min", 105.0)),
            lon_max=float(d.get("lon_max", 120.0)),
            name=str(d.get("name", "自定义区域")),
        )


# --------------------------------------------------------------------------
# 投影
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Projection:
    key: str
    label: str
    tag: str
    desc: str


PROJECTIONS: dict[str, Projection] = {
    "merc": Projection(
        "merc", "墨卡托", "MERC", "墨卡托投影（等角，形状最自然）"
    ),
    "eqc": Projection(
        "eqc", "等经纬（无修正）", "EQC", "等经纬投影，经纬度分辨率相同"
    ),
    "eqc-cos": Projection(
        "eqc-cos", "等经纬（余弦修正）", "EQC-COS", "等经纬投影，按中心纬度做余弦修正，像素近似正方"
    ),
}
PROJECTION_ORDER = ["merc", "eqc", "eqc-cos"]


# --------------------------------------------------------------------------
# 卫星
# --------------------------------------------------------------------------
SATELLITE_KEYS = ["h9"]


# --------------------------------------------------------------------------
# 运行选项
# --------------------------------------------------------------------------
@dataclass
class Options:
    satellites: list[str] = field(default_factory=lambda: ["h9"])
    projections: list[str] = field(default_factory=lambda: list(PROJECTION_ORDER))
    region: Region = field(default_factory=Region)
    times: list[datetime] = field(default_factory=list)
    latest: bool = True
    product_type: str = "night"
    zoom: int = 2
    color: bool = True
    basemap: str = ""
    coastline: bool = True
    grid: bool = True
    label: bool = True
    jpg: bool = False
    output_dir: Path = field(default_factory=lambda: BASE_DIR / "输出")
    data_dir: Path = field(default_factory=lambda: BASE_DIR / "数据缓存")
    workers: int = 16
    delay: int = 20
    lookback: int = 180
    force_night_style: bool = False
    compare: bool = False
    gif: bool = False
    clean: bool = False
    open_folder: bool = False
    res_m: int = 2000
    res_deg: float = 0.02
    # GUI/批处理用：threading.Event，置位后在下一个投影/时次前停止
    cancel_event: Any = field(default=None, repr=False, compare=False)

    def validate(self) -> None:
        self.region.validate()
        if not self.satellites:
            raise ValueError("至少选择一颗卫星")
        for s in self.satellites:
            if s not in SATELLITE_KEYS:
                raise ValueError(f"未知卫星：{s}")
        if not self.projections:
            raise ValueError("至少选择一种投影")
        for p in self.projections:
            if p not in PROJECTIONS:
                raise ValueError(f"未知投影：{p}")
        if self.product_type not in ("night", "truecolor"):
            raise ValueError(f"未知产品类型：{self.product_type}")
        if self.zoom not in (1, 2, 3, 4):
            raise ValueError("放大倍数只能是 1/2/3/4")
        if self.res_m <= 0:
            raise ValueError("墨卡托分辨率必须大于 0")
        if self.res_deg <= 0 or self.res_deg > 1:
            raise ValueError("等经纬分辨率应在 (0, 1] 度之间")
        if self.workers < 1:
            raise ValueError("下载线程数必须 >= 1")
        if not self.latest and not self.times:
            raise ValueError("没有指定时次")


# --------------------------------------------------------------------------
# 配置文件
# --------------------------------------------------------------------------
DEFAULT_CONFIG: dict[str, Any] = {
    "region": {
        "lat_min": 15.0,
        "lat_max": 25.0,
        "lon_min": 105.0,
        "lon_max": 120.0,
        "name": "南海北部",
    },
    "satellite": "h9",
    "projections": list(PROJECTION_ORDER),
    "product_type": "night",
    "resolution_m": 2000,
    "resolution_deg": 0.02,
    "zoom": 2,
    "color": True,
    "basemap": "",
    "coastline": True,
    "grid": True,
    "label": True,
    "jpg": False,
    "output_dir": "输出",
    "data_dir": "数据缓存",
    "workers": 16,
    "delay_minutes": 20,
    "lookback_minutes": 180,
    "force_night_style": False,
    "compare": False,
    "gif": False,
    "clean": False,
}

BASEMAP_NAMES = [
    "BlackMarble_2016_500m_global.tif",
    "BlackMarble_2016_3km_geo.tif",
]


def detect_basemap() -> str:
    """在常见位置寻找 BlackMarble 底图。"""
    roots = [
        BASE_DIR,
        BASE_DIR / "底图",
        BASE_DIR / "GEOcolor底图",
        BASE_DIR.parent / "GEOcolor定稿（H8H9）26.11.5" / "GEOcolor底图",
        Path.home() / "Downloads" / "GEOcolor定稿（H8H9）26.11.5" / "GEOcolor底图",
        Path(r"C:\Users\lenovo\Downloads\GEOcolor定稿（H8H9）26.11.5\GEOcolor底图"),
        Path.home() / "Desktop" / "GEOcolor底图",
    ]
    for root in roots:
        for name in BASEMAP_NAMES:
            p = root / name
            try:
                if p.is_file() and p.stat().st_size > 1024:
                    return str(p)
            except OSError:
                continue
    return ""


def resolve_path(value: str | os.PathLike | None) -> Path:
    """相对路径按程序目录解析；空值返回程序目录。"""
    if value is None or str(value).strip() == "":
        return BASE_DIR
    p = Path(str(value).strip().strip('"').strip("'")).expanduser()
    if not p.is_absolute():
        p = BASE_DIR / p
    return p


def _deep_update(base: dict, extra: dict) -> dict:
    for k, v in extra.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_update(base[k], v)
        else:
            base[k] = v
    return base


def load_config(path: str | os.PathLike | None = None) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    p = Path(path).expanduser() if path else CONFIG_PATH
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                _deep_update(cfg, data)
        except Exception as e:
            warn(f"读取配置文件失败，将使用默认配置：{p} ({e})")

    # 规范化路径
    cfg["basemap"] = str(resolve_path(cfg.get("basemap", ""))) if str(cfg.get("basemap", "")).strip() else ""
    if not cfg["basemap"] or not Path(cfg["basemap"]).is_file():
        detected = detect_basemap()
        if detected:
            cfg["basemap"] = detected
    cfg["output_dir"] = str(resolve_path(cfg.get("output_dir", "输出")))
    cfg["data_dir"] = str(resolve_path(cfg.get("data_dir", "数据缓存")))
    return cfg


def save_config(cfg: dict[str, Any], path: str | os.PathLike | None = None) -> None:
    p = Path(path).expanduser() if path else CONFIG_PATH
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        data = copy.deepcopy(cfg)
        # 保存为相对程序目录的短路径，便于迁移
        for key in ("output_dir", "data_dir"):
            try:
                rel = Path(data[key]).resolve().relative_to(BASE_DIR.resolve())
                data[key] = str(rel)
            except Exception:
                pass
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        warn(f"保存配置失败：{e}")


def config_to_options(cfg: dict[str, Any]) -> Options:
    region = Region.from_dict(cfg.get("region", {}))
    sat_list = cfg.get("satellites")
    if isinstance(sat_list, list) and sat_list:
        sats = [str(s).lower() for s in sat_list if str(s).lower() in SATELLITE_KEYS]
    else:
        sats = ["h9"]
    if not sats:
        sats = ["h9"]
    projs = cfg.get("projections") or list(PROJECTION_ORDER)
    return Options(
        satellites=[s for s in sats if s in SATELLITE_KEYS],
        projections=[p for p in projs if p in PROJECTIONS] or list(PROJECTION_ORDER),
        region=region,
        product_type=str(cfg.get("product_type", "night")),
        zoom=int(cfg.get("zoom", 2)),
        color=bool(cfg.get("color", True)),
        basemap=str(cfg.get("basemap", "")),
        coastline=bool(cfg.get("coastline", True)),
        grid=bool(cfg.get("grid", True)),
        label=bool(cfg.get("label", True)),
        jpg=bool(cfg.get("jpg", False)),
        output_dir=Path(cfg.get("output_dir", BASE_DIR / "输出")),
        data_dir=Path(cfg.get("data_dir", BASE_DIR / "数据缓存")),
        workers=int(cfg.get("workers", 16)),
        delay=int(cfg.get("delay_minutes", 20)),
        lookback=int(cfg.get("lookback_minutes", 180)),
        force_night_style=bool(cfg.get("force_night_style", False)),
        compare=bool(cfg.get("compare", False)),
        gif=bool(cfg.get("gif", False)),
        clean=bool(cfg.get("clean", False)),
        res_m=int(cfg.get("resolution_m", 2000)),
        res_deg=float(cfg.get("resolution_deg", 0.02)),
    )


def options_to_config(opts: Options, base: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = copy.deepcopy(base if base is not None else DEFAULT_CONFIG)
    cfg["region"] = opts.region.as_dict()
    cfg["satellite"] = "h9"
    cfg["satellites"] = list(opts.satellites)
    cfg["projections"] = list(opts.projections)
    cfg["product_type"] = opts.product_type
    cfg["resolution_m"] = opts.res_m
    cfg["resolution_deg"] = opts.res_deg
    cfg["zoom"] = opts.zoom
    cfg["color"] = opts.color
    cfg["basemap"] = opts.basemap
    cfg["coastline"] = opts.coastline
    cfg["grid"] = opts.grid
    cfg["label"] = opts.label
    cfg["jpg"] = opts.jpg
    cfg["output_dir"] = str(opts.output_dir)
    cfg["data_dir"] = str(opts.data_dir)
    cfg["workers"] = opts.workers
    cfg["delay_minutes"] = opts.delay
    cfg["lookback_minutes"] = opts.lookback
    cfg["force_night_style"] = opts.force_night_style
    cfg["compare"] = opts.compare
    cfg["gif"] = opts.gif
    cfg["clean"] = opts.clean
    return cfg


# --------------------------------------------------------------------------
# 时次
# --------------------------------------------------------------------------
_TIME_FORMATS = [
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d %H",
    "%Y-%m-%d",
    "%Y%m%d%H%M%S",
    "%Y%m%d%H%M",
    "%Y%m%d%H",
    "%Y%m%d",
    "%Y%m%d %H%M",
    "%Y-%m-%dT%H:%M:%S",
]


def parse_time(value: str | datetime) -> datetime:
    """解析 UTC 时次。支持 2026-11-14 18:20 / 202611141820 / 2026/11/14 18:20 等。"""
    if isinstance(value, datetime):
        return value.replace(tzinfo=None, second=0, microsecond=0)
    s = str(value).strip()
    if not s:
        raise ValueError("时次为空")
    s = s.replace("T", " ").replace("/", "-").replace("_", " ")
    s = re.sub(r"\s+", " ", s)

    # 纯数字紧凑格式先按长度精确匹配，避免 %Y%m%d%H%M%S 误吃 12 位字符串
    if s.isdigit():
        compact = {
            8: "%Y%m%d",
            10: "%Y%m%d%H",
            12: "%Y%m%d%H%M",
            14: "%Y%m%d%H%M%S",
        }
        fmt = compact.get(len(s))
        if fmt:
            try:
                return datetime.strptime(s, fmt)
            except ValueError:
                pass
        raise ValueError(
            f"无法识别时次：{value!r}。紧凑格式应为 8/10/12/14 位，"
            "例如 202611141820"
        )

    for fmt in _TIME_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    raise ValueError(
        f"无法识别时次：{value!r}。示例：2026-11-14 18:20、202611141820、latest"
    )


def is_latest(value: str | None) -> bool:
    if value is None:
        return True
    return str(value).strip().lower() in {"latest", "auto", "now", "最新", "自动"}


def parse_time_list(text: str) -> list[datetime]:
    parts = [p.strip() for p in re.split(r"[,;]+", text) if p.strip()]
    if not parts:
        raise ValueError("没有解析到任何时次")
    return [parse_time(p) for p in parts]


def time_range(start: datetime, end: datetime, step_minutes: int) -> list[datetime]:
    if step_minutes <= 0:
        raise ValueError("步长必须大于 0 分钟")
    if end < start:
        raise ValueError("结束时次早于起始时次")
    out: list[datetime] = []
    t = start
    delta = timedelta(minutes=step_minutes)
    while t <= end + timedelta(seconds=1):
        out.append(t)
        t += delta
    return out


def round_down_10(t: datetime) -> datetime:
    return t.replace(minute=(t.minute // 10) * 10, second=0, microsecond=0)


def format_time(t: datetime) -> str:
    return t.strftime("%Y-%m-%d %H:%M")


def format_time_compact(t: datetime) -> str:
    return t.strftime("%Y%m%d_%H%M")


def format_local_utc8(t: datetime) -> str:
    return (t + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")


def season_ok(sat_key: str, t: datetime) -> tuple[bool, str]:
    """粗略检查卫星数据年代，返回 (是否合理, 提示)。"""
    if sat_key == "h9" and t < datetime(2023, 1, 1):
        return False, "Himawari-9 从 2023-01 起才有数据"
    if t > utcnow() + timedelta(hours=2):
        return False, "时次在未来，数据通常尚未生成"
    return True, ""
