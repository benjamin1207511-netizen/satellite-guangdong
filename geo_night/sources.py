# -*- coding: utf-8 -*-
"""
卫星数据源：AWS S3 探测/下载、断点续传、解压、satpy 读取。
支持 Himawari-9（AHI HSD）。
"""
from __future__ import annotations

import bz2
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import requests

from .core import (
    UTC,
    format_bytes,
    log,
    round_down_10,
    utcnow,
    warn,
    error,
)

try:
    from tqdm import tqdm
except Exception:  # pragma: no cover
    tqdm = None

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36 "
    "GEO-Night-Product/1.0"
)
MIN_HIMAWARI_DAT = 100_000  # 小于 100 KB 的 .DAT 视为残缺

_HEAD_OK: dict[str, bool] = {}
_HEAD_SIZE: dict[str, int] = {}
_TEMP_LINK_DIRS: set[Path] = set()


class DataUnavailable(RuntimeError):
    pass


class DownloadError(RuntimeError):
    pass


class RangeNotSupported(RuntimeError):
    pass


# --------------------------------------------------------------------------
# 卫星定义
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Satellite:
    key: str
    display: str
    tag: str
    num: str
    family: str          # himawari
    bucket: str
    reader: str
    main_band: str
    color_band: str
    main_res: str
    color_res: str
    wavelength: str
    color_wavelength: str
    rgb_bands: tuple[str, str, str]

    def bands_for(self, product_type: str = "night", color: bool = True) -> list[str]:
        if product_type == "truecolor":
            return list(self.rgb_bands)
        return [self.main_band] + ([self.color_band] if color else [])

    def band_res(self, band: str) -> str:
        if band == "B03":
            return "R05"
        if band in ("B01", "B02", "B04"):
            return "R10"
        return "R20"


SATELLITES: dict[str, Satellite] = {
    "h9": Satellite(
        key="h9",
        display="Himawari-9",
        tag="Himawari9",
        num="9",
        family="himawari",
        bucket="noaa-himawari9",
        reader="ahi_hsd",
        main_band="B14",
        color_band="B07",
        main_res="R20",
        color_res="R20",
        wavelength="11.2 µm",
        color_wavelength="3.9 µm",
        rgb_bands=("B03", "B02", "B01"),
    ),
}


def get_satellite(key: str) -> Satellite:
    if key not in SATELLITES:
        raise ValueError(f"未知卫星：{key}")
    return SATELLITES[key]


def product_tag(sat: Satellite, product_type: str = "night", color: bool = True) -> str:
    if product_type == "truecolor":
        return "RGB"
    return f"{sat.main_band}-{sat.color_band}" if color else sat.main_band


# --------------------------------------------------------------------------
# HTTP 基础
# --------------------------------------------------------------------------
def _head(url: str, timeout: int = 15) -> requests.Response:
    return requests.head(
        url, headers={"User-Agent": USER_AGENT}, timeout=timeout, allow_redirects=True
    )


def head_ok(url: str) -> bool:
    if url in _HEAD_OK:
        return _HEAD_OK[url]
    try:
        r = _head(url)
        ok = r.status_code == 200
    except Exception:
        ok = False
    if ok:
        _HEAD_OK[url] = True
    return ok


def head_size(url: str) -> int:
    if url in _HEAD_SIZE:
        return _HEAD_SIZE[url]
    r = _head(url)
    if r.status_code != 200:
        raise DataUnavailable(f"HTTP {r.status_code}: {url}")
    size = int(r.headers.get("content-length", 0))
    if size <= 0:
        raise DataUnavailable(f"服务器未返回文件大小：{url}")
    _HEAD_SIZE[url] = size
    return size


def download_stream(
    url: str,
    path: Path,
    retries: int = 4,
    show_progress: bool = False,
    desc: str | None = None,
) -> Path:
    """带 Range 断点续传的流式下载。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            local = path.stat().st_size if path.is_file() else 0
            headers = {"User-Agent": USER_AGENT}
            if local > 0:
                headers["Range"] = f"bytes={local}-"
            with requests.get(
                url, headers=headers, stream=True, timeout=(15, 30), allow_redirects=True
            ) as r:
                if local > 0 and r.status_code == 416:
                    return path
                r.raise_for_status()
                if r.status_code == 200:
                    mode = "wb"
                    local = 0
                elif r.status_code == 206:
                    mode = "ab"
                else:
                    raise DownloadError(f"HTTP {r.status_code}: {url}")
                total = int(r.headers.get("content-length", 0)) + local
                bar = None
                if show_progress and tqdm is not None:
                    bar = tqdm(
                        total=total or None,
                        initial=local,
                        unit="B",
                        unit_scale=True,
                        desc=desc or path.name,
                        leave=False,
                    )
                with open(path, mode) as f:
                    for chunk in r.iter_content(1024 * 512):
                        if chunk:
                            f.write(chunk)
                            if bar is not None:
                                bar.update(len(chunk))
                if bar is not None:
                    bar.close()
            return path
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < retries:
                wait = min(2 ** attempt, 10)
                if show_progress:
                    print(f"      重试 {attempt}/{retries}（{wait}s）：{e}")
                time.sleep(wait)
    raise DownloadError(f"下载失败：{url}\n{last_err}")


def decompress_bz2(src: Path, dst: Path) -> Path:
    """流式解压 .bz2，写临时文件后原子替换。"""
    src, dst = Path(src), Path(dst)
    tmp = dst.with_name(dst.name + ".part")
    try:
        with bz2.BZ2File(src, "rb") as fi, open(tmp, "wb") as fo:
            shutil.copyfileobj(fi, fo, length=1024 * 1024)
        if tmp.stat().st_size <= 0:
            raise OSError("解压后文件为空")
        tmp.replace(dst)
        return dst
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def download_ranges(url: str, path: Path, workers: int = 8) -> Path:
    """大文件多线程分块下载（Himawari B03 等）。失败时回退为单流。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    size = head_size(url)
    if path.is_file() and path.stat().st_size == size:
        return path
    tmp = path.with_name(path.name + ".part")
    # 不信任已有 .part：进程中断时它可能已被预分配成完整大小但内容残缺
    tmp.unlink(missing_ok=True)

    chunk_size = 2 * 1024 * 1024
    chunks = [(i, min(i + chunk_size - 1, size - 1)) for i in range(0, size, chunk_size)]
    bar = (
        tqdm(total=size, unit="B", unit_scale=True, desc=f"  {path.name}", leave=False)
        if tqdm is not None
        else None
    )
    lock = threading.Lock()
    range_error = False

    with open(tmp, "wb") as f:
        f.truncate(size)
    fh = open(tmp, "r+b")

    def work(start: int, end: int) -> None:
        last: Exception | None = None
        for attempt in range(1, 4):
            try:
                r = requests.get(
                    url,
                    headers={"User-Agent": USER_AGENT, "Range": f"bytes={start}-{end}"},
                    timeout=(15, 45),
                )
                if r.status_code == 200:
                    raise RangeNotSupported("服务器不支持 Range")
                r.raise_for_status()
                data = r.content
                if len(data) != end - start + 1:
                    raise IOError(f"分块长度不符：{len(data)}")
                with lock:
                    fh.seek(start)
                    fh.write(data)
                    if bar is not None:
                        bar.update(len(data))
                return
            except RangeNotSupported:
                raise
            except Exception as e:  # noqa: BLE001
                last = e
                if attempt < 3:
                    time.sleep(attempt)
        raise DownloadError(f"分块 {start}-{end} 失败：{last}")

    try:
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(chunks)))) as ex:
            futs = {ex.submit(work, a, b): (a, b) for a, b in chunks}
            for fut in as_completed(futs):
                try:
                    fut.result()
                except RangeNotSupported:
                    range_error = True
                except Exception as e:  # noqa: BLE001
                    raise DownloadError(str(e)) from e
    except Exception:
        fh.close()
        if bar is not None:
            bar.close()
        tmp.unlink(missing_ok=True)
        raise
    finally:
        try:
            fh.close()
        except Exception:
            pass
        if bar is not None:
            bar.close()

    if range_error:
        warn(f"  {path.name} 不支持 Range，回退单流下载")
        tmp.unlink(missing_ok=True)
        download_stream(url, path, retries=4, show_progress=True, desc=path.name)
        return path

    if tmp.stat().st_size != size:
        tmp.unlink(missing_ok=True)
        raise DownloadError(f"文件大小不符：{path.name}")
    tmp.replace(path)
    return path


# --------------------------------------------------------------------------
# 文件命名与 URL
# --------------------------------------------------------------------------
def himawari_segments(sat: Satellite, t: datetime) -> list[str]:
    """H8 在 2020-01-01 前为单分段，其余为 10 分段。"""
    if sat.key == "h8" and t < datetime(2020, 1, 1):
        return ["S0101"]
    return [f"S{i:02d}10" for i in range(1, 11)]


def region_segments(region) -> list[str]:
    """覆盖 15–25°N/105–120°E 的 HSD 分段。

    全圆盘 10 段；该区域落在第 3–5 段，取 3 段留出边缘余量。
    其他区域暂时回退到全部 10 段，保证不会缺数据。
    """
    try:
        lat0, lat1 = float(region.lat_min), float(region.lat_max)
        lon0, lon1 = float(region.lon_min), float(region.lon_max)
    except Exception:
        return [f"S{i:02d}10" for i in range(1, 11)]
    if 5.0 <= lat0 and lat1 <= 32.0 and 95.0 <= lon0 and lon1 <= 135.0:
        return ["S0310", "S0410", "S0510"]
    return [f"S{i:02d}10" for i in range(1, 11)]


def himawari_filename(
    sat: Satellite, t: datetime, band: str, res: str, seg: str
) -> str:
    return f"HS_H0{sat.num}_{t:%Y%m%d}_{t:%H%M}_{band}_FLDK_{res}_{seg}.DAT"


def himawari_url(sat: Satellite, t: datetime, filename: str) -> str:
    return (
        f"https://{sat.bucket}.s3.amazonaws.com/"
        f"AHI-L1b-FLDK/{t:%Y/%m/%d}/{t:%H%M}/{filename}.bz2"
    )


# --------------------------------------------------------------------------
# 可用性探测
# --------------------------------------------------------------------------
def remote_exists(sat: Satellite, t: datetime, bands: list[str] | None = None) -> bool:
    """用 HEAD 判断某时次是否可用。Himawari 只查最后一个分段（认为齐全）。"""
    bands = bands or [sat.main_band]
    seg = himawari_segments(sat, t)[-1]
    for band in bands:
        res = sat.band_res(band)
        fn = himawari_filename(sat, t, band, res, seg)
        if not head_ok(himawari_url(sat, t, fn)):
            return False
    return True


def find_latest(
    sat: Satellite,
    delay_minutes: int = 20,
    lookback_minutes: int = 180,
    quiet: bool = False,
) -> datetime | None:
    """从当前 UTC 往前回溯，每 10 分钟探测一次。"""
    now = utcnow()
    t = round_down_10(now - timedelta(minutes=delay_minutes))
    steps = max(1, int(lookback_minutes / 10) + 1)
    for i in range(steps):
        if remote_exists(sat, t, [sat.main_band]):
            log(f"{sat.display} 最新可用时次：{t:%Y-%m-%d %H:%M} UTC")
            return t
        if not quiet and i < 3:
            log(f"  {sat.display} {t:%H:%M} 尚未就绪，继续向前探测...")
        t -= timedelta(minutes=10)
    return None


def find_nearest(
    sat: Satellite,
    target: datetime,
    window_minutes: int = 60,
    quiet: bool = False,
) -> datetime | None:
    """在目标时次附近找最近可用时次（优先更早，再更晚）。"""
    target = round_down_10(target)
    offsets: list[int] = [0]
    for k in range(10, window_minutes + 1, 10):
        offsets.extend([-k, k])
    for off in offsets:
        t = target + timedelta(minutes=off)
        if remote_exists(sat, t, [sat.main_band]):
            if off != 0 and not quiet:
                warn(
                    f"{sat.display} {target:%m-%d %H:%M} 无数据，"
                    f"改用最近时次 {t:%m-%d %H:%M} UTC"
                )
            return t
    return None


def resolve_time(
    sat: Satellite,
    target: datetime,
    window_minutes: int = 30,
    quiet: bool = False,
) -> datetime | None:
    target = round_down_10(target)
    if remote_exists(sat, target, [sat.main_band]):
        return target
    return find_nearest(sat, target, window_minutes=window_minutes, quiet=quiet)


# --------------------------------------------------------------------------
# Himawari 下载
# --------------------------------------------------------------------------
def _himawari_task(
    sat: Satellite, t: datetime, band: str, res: str, seg: str, out_dir: Path
) -> tuple[Path, Path, Path, str] | None:
    fn = himawari_filename(sat, t, band, res, seg)
    dat = out_dir / fn
    if dat.is_file() and dat.stat().st_size >= MIN_HIMAWARI_DAT:
        return None
    bz2 = out_dir / (fn + ".bz2")
    url = himawari_url(sat, t, fn)
    return url, bz2, dat, fn


def _download_himawari(
    sat: Satellite,
    t: datetime,
    bands: list[str],
    out_dir: Path,
    workers: int,
    segments: list[str] | None = None,
) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    segments = segments or himawari_segments(sat, t)
    tasks: list[tuple[str, Path, Path, str]] = []
    for band in bands:
        res = sat.band_res(band)
        for seg in segments:
            task = _himawari_task(sat, t, band, res, seg, out_dir)
            if task:
                tasks.append(task)

    if tasks:
        log(
            f"  下载 {sat.display} {t:%m-%d %H:%M} UTC："
            f"{len(tasks)} 个缺失分段（{workers} 线程）"
        )
        failed: list[str] = []
        bar = (
            tqdm(total=len(tasks), unit="file", desc="  分段", leave=False)
            if tqdm is not None
            else None
        )

        def work(task: tuple[str, Path, Path, str]) -> Path:
            url, bz2, dat, fn = task

            def fetch() -> None:
                try:
                    size = head_size(url)
                except Exception:
                    size = 0
                if size >= 8 * 1024 * 1024:
                    # B03 等大分段：多连接分块，避免单流几十 KB/s
                    download_ranges(url, bz2, workers=4)
                else:
                    download_stream(url, bz2, retries=4)

            try:
                fetch()
                try:
                    decompress_bz2(bz2, dat)
                except Exception:
                    # .bz2 可能损坏：删除后重新下载一次
                    bz2.unlink(missing_ok=True)
                    dat.unlink(missing_ok=True)
                    fetch()
                    decompress_bz2(bz2, dat)
                if dat.stat().st_size < MIN_HIMAWARI_DAT:
                    raise OSError(f"解压后文件过小（{format_bytes(dat.stat().st_size)}）")
                bz2.unlink(missing_ok=True)
                return dat
            except Exception:
                # 保留 .bz2 以便下次断点续传；删除残缺 .DAT
                try:
                    if dat.exists() and dat.stat().st_size < MIN_HIMAWARI_DAT:
                        dat.unlink()
                except Exception:
                    pass
                raise

        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(tasks)))) as ex:
            futs = {ex.submit(work, task): task for task in tasks}
            for fut in as_completed(futs):
                task = futs[fut]
                try:
                    fut.result()
                except Exception as e:  # noqa: BLE001
                    failed.append(f"{task[3]}: {e}")
                if bar is not None:
                    bar.update(1)
        if bar is not None:
            bar.close()
        if failed:
            for item in failed[:5]:
                error(f"  {item}")
            raise DataUnavailable(
                f"{sat.display} {t:%m-%d %H:%M} 有 {len(failed)} 个分段下载失败"
            )

    files: list[Path] = []
    for band in bands:
        res = sat.band_res(band)
        for seg in segments:
            fn = himawari_filename(sat, t, band, res, seg)
            dat = out_dir / fn
            if not dat.is_file() or dat.stat().st_size < MIN_HIMAWARI_DAT:
                raise DataUnavailable(f"缺少文件：{dat}")
            files.append(dat)
    return files



# --------------------------------------------------------------------------
# 对外接口
# --------------------------------------------------------------------------
def download_time(
    sat: Satellite,
    t: datetime,
    bands: list[str],
    out_dir: Path,
    workers: int = 16,
    segments: list[str] | None = None,
) -> list[Path]:
    t = round_down_10(t)
    return _download_himawari(sat, t, bands, Path(out_dir), workers, segments=segments)


def load_scene(sat: Satellite, files: list[Path], bands: list[str]):
    """用 satpy 读取数据；返回 Scene。"""
    try:
        from satpy import Scene
    except ImportError as e:  # pragma: no cover
        raise RuntimeError(
            "缺少 satpy。请运行 依赖库安装.py，或 pip install satpy"
        ) from e

    try:
        scn = Scene(
            filenames=[str(p) for p in files],
            reader=sat.reader,
            reader_kwargs={"mask_space": False},
        )
        scn.load(list(bands))
    except ModuleNotFoundError as e:
        raise RuntimeError(f"satpy 读取失败：{e}") from e

    missing = [b for b in bands if b not in scn.available_dataset_names()]
    if missing:
        raise RuntimeError(f"satpy 未能加载波段：{', '.join(missing)}")
    return scn


def scene_time(scn, band: str, fallback: datetime) -> datetime:
    try:
        dt = scn[band].attrs.get("start_time")
        if isinstance(dt, datetime):
            return dt.replace(tzinfo=None)
        if isinstance(dt, str):
            from .core import parse_time

            return parse_time(dt)
    except Exception:
        pass
    return fallback


def cleanup_dir(path: Path) -> None:
    try:
        if Path(path).is_dir():
            shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass


def cleanup_ascii_links() -> None:
    """兼容旧调用；Himawari HSD 不需要 ASCII 临时路径。"""
    return
