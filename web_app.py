# -*- coding: utf-8 -*-
"""
本地 Web 界面服务：GEOcolor 产品生成器。

启动：
    双击 启动网页界面.bat
    或 python web_app.py

浏览器打开 http://127.0.0.1:8765/
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import logging
import os
import re
import socket
import sys
import threading
import time
import traceback
import uuid
import webbrowser
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import quote, urlparse

import requests
from flask import Flask, abort, jsonify, request, send_from_directory

BASE_DIR = Path(__file__).resolve().parent
STATIC_BASE = os.environ.get("GEO_STATIC_BASE", "").rstrip("/")
LIBS = BASE_DIR / "libs"
if LIBS.is_dir():
    sys.path.insert(0, str(LIBS))
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from geo_night.core import (  # noqa: E402
    PROJECTIONS,
    PROJECTION_ORDER,
    VERSION,
    Options,
    Region,
    load_config,
    parse_time,
    resolve_path,
    time_range,
    utcnow,
)

WEB_DIR = BASE_DIR / "web"
SAMPLE_DIR = BASE_DIR / "示例图"
CFG = load_config()
OUT_DIR = Path(CFG["output_dir"])
DATA_DIR = Path(CFG["data_dir"])

app = Flask(__name__, static_folder=None)
try:
    app.json.ensure_ascii = False
except Exception:
    pass

# --------------------------------------------------------------------------
# 轻量反爬/防盗链（应用层；生产环境仍建议 Nginx/Cloudflare 限流）
# --------------------------------------------------------------------------
ANTI_SCRAPE = os.environ.get("GEO_ANTI_SCRAPE", "1") != "0"
TRUST_PROXY = os.environ.get("GEO_TRUST_PROXY", "").lower() in ("1", "true", "yes")
API_LIMIT = 180       # 每分钟每个 IP 的 API 请求数
IMAGE_LIMIT = 150     # 每分钟每个 IP 的图片/缩略图请求数
_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[str, deque] = {}
_BAD_UA = re.compile(
    r"(python-requests|python-urllib|scrapy|curl/|wget/|httpclient|"
    r"bot|spider|crawler|headlesschrome|phantomjs)",
    re.I,
)
_IMAGE_PREFIXES = ("/image/", "/thumb/", "/sample_thumb/", "/sample/")


def _client_ip() -> str:
    if TRUST_PROXY:
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
        cf = request.headers.get("CF-Connecting-IP", "").strip()
        if cf:
            return cf
    return request.remote_addr or "unknown"


def _is_local(ip: str) -> bool:
    return ip in ("127.0.0.1", "::1", "localhost")


def _rate_limited(key: str, limit: int) -> bool:
    now = time.time()
    with _RATE_LOCK:
        bucket = _RATE_BUCKETS.setdefault(key, deque())
        while bucket and bucket[0] < now - 60:
            bucket.popleft()
        if len(bucket) >= limit:
            return True
        bucket.append(now)
        if len(_RATE_BUCKETS) > 4096:
            for old_key, old_bucket in list(_RATE_BUCKETS.items()):
                if not old_bucket or old_bucket[-1] < now - 120:
                    _RATE_BUCKETS.pop(old_key, None)
    return False


def _same_origin(referer: str) -> bool:
    try:
        host = urlparse(referer).netloc.lower()
    except Exception:
        return False
    return not host or host == request.host.lower()


@app.before_request
def _anti_scrape_guard():
    if not ANTI_SCRAPE or request.method == "OPTIONS":
        return None
    path = request.path
    if path == "/api/health":
        return None

    ip = _client_ip()
    local = _is_local(ip)
    ua = request.headers.get("User-Agent", "")

    if not local and _BAD_UA.search(ua or ""):
        return jsonify({"ok": False, "error": "forbidden"}), 403

    if path.startswith("/api/"):
        # 新版页面会带 X-Requested-With；旧缓存页面用同源 Referer / Sec-Fetch-Site 兼容
        xrw = request.headers.get("X-Requested-With") == "XMLHttpRequest"
        sec_same = request.headers.get("Sec-Fetch-Site", "").lower() == "same-origin"
        ref = request.headers.get("Referer", "")
        ref_same = bool(ref) and _same_origin(ref)
        if not (xrw or sec_same or ref_same):
            return jsonify({"ok": False, "error": "forbidden"}), 403
        if not local and _rate_limited(f"api:{ip}", API_LIMIT):
            return jsonify({"ok": False, "error": "too many requests"}), 429
        return None

    if path.startswith(_IMAGE_PREFIXES):
        ref = request.headers.get("Referer", "")
        if ref and not _same_origin(ref):
            return "forbidden", 403
        if not local and _rate_limited(f"img:{ip}", IMAGE_LIMIT):
            resp = jsonify({"ok": False, "error": "too many requests"})
            resp.status_code = 429
            resp.headers["Retry-After"] = "60"
            return resp
    return None

_JOB_LOCK = threading.Lock()
_JOB: dict | None = None
_TQDM_OLD = None

OK_STATUS = {"running", "stopping"}


# --------------------------------------------------------------------------
# 日志
# --------------------------------------------------------------------------
_SKIP_PREFIXES = (
    "shape found from radius",
    "Rounding shape",
    "Warning:",
    "  proj =",
    "  return self.func",
    "  self.nc =",
    "Don't know how to open",
)


class JobWriter(io.TextIOBase):
    def __init__(self, job: dict):
        self.job = job

    def write(self, s):  # type: ignore[override]
        if not s:
            return 0
        for line in s.replace("\r", "\n").splitlines():
            line = line.strip()
            if not line:
                continue
            if any(line.startswith(p) for p in _SKIP_PREFIXES):
                continue
            if line.startswith("C:\\") and "site-packages" in line:
                continue
            with _JOB_LOCK:
                self.job["log"].append(line)
                self.job["updated"] = time.time()
        return len(s)

    def flush(self):  # type: ignore[override]
        pass

    def isatty(self):  # type: ignore[override]
        return False


def _public_job(job: dict | None) -> dict:
    if not job:
        return {"status": "idle", "products": [], "message": ""}
    with _JOB_LOCK:
        last = job["log"][-1].strip() if job["log"] else ""
        out = {
            "id": job["id"],
            "status": job["status"],
            "code": job.get("code"),
            "kind": job.get("kind", "generate"),
            "started": job.get("started"),
            "ended": job.get("ended"),
            "elapsed": round((job.get("ended") or time.time()) - job["started"], 1),
            # 只回最后一行，避免每秒把整段日志塞给浏览器
            "message": job.get("error") or last,
            "output_dir": job.get("output_dir", str(OUT_DIR)),
        }
    return out


# --------------------------------------------------------------------------
# 产品扫描
# --------------------------------------------------------------------------
def _image_url(rel: str) -> str:
    if STATIC_BASE:
        return f"{STATIC_BASE}/{quote(rel)}"
    return "/image/" + quote(rel)


def _thumb_url(rel: str, mtime: float = 0) -> str:
    url = "/thumb/" + quote(rel)
    return f"{url}?v={int(mtime)}" if mtime else url


def _sample_url() -> str:
    for name in ("Himawari9_MERC_样例.png",):
        p = SAMPLE_DIR / name
        if p.is_file():
            return "/sample/" + quote(name)
    return ""


def _sample_thumb_url() -> str:
    for name in ("Himawari9_MERC_样例.png",):
        p = SAMPLE_DIR / name
        if p.is_file():
            return "/sample_thumb/" + quote(name) + f"?v={int(p.stat().st_mtime)}"
    return ""


def _parse_name(name: str) -> tuple[str, str, str, str]:
    sat = name.split("_", 1)[0]
    parts = name.split("_")
    product = parts[1] if len(parts) > 1 else ""
    if "EQC-COS" in name:
        proj = "EQC-COS"
    elif "_EQC_" in name:
        proj = "EQC"
    elif "MERC" in name:
        proj = "MERC"
    else:
        proj = "—"
    m = re.search(r"_(\d{8})_(\d{4})_", name)
    if m:
        d, hm = m.group(1), m.group(2)
        t = f"{d[:4]}-{d[4:6]}-{d[6:]} {hm[:2]}:{hm[2:]} UTC"
    else:
        t = ""
    return sat, proj, t, product


def scan_products(limit: int = 400) -> list[dict]:
    root = OUT_DIR
    if not root.is_dir():
        return []
    items: list[dict] = []
    try:
        for p in root.rglob("*.png"):
            if p.name.startswith(("GUI_", "COMPARE_", "ANIM_", "_")):
                continue
            try:
                st = p.stat()
                rel = p.relative_to(root).as_posix()
            except Exception:
                continue
            # 夜间真彩/可见光的全黑图通常只有几 KB～几十 KB，不放进预览列表
            if st.st_size < 10_000:
                continue
            if "_RGB_" in p.name and st.st_size < 200_000:
                continue
            # 同一帧有带标注版时，时间轴只显示带标注版，避免重复
            if p.name.endswith("_nolabel.png"):
                labeled = p.with_name(p.name[: -len("_nolabel.png")] + "_label.png")
                if labeled.is_file():
                    continue
            sat, proj, t, product = _parse_name(p.name)
            items.append(
                {
                    "name": p.name,
                    "rel": rel,
                    "url": _image_url(rel),
                    "thumb_url": _thumb_url(rel, st.st_mtime),
                    "mtime": st.st_mtime,
                    "size": st.st_size,
                    "time": t,
                    "satellite": sat,
                    "projection": proj,
                    "product": product,
                    "is_sample": False,
                }
            )
    except Exception:
        return []
    items.sort(key=lambda x: (x["mtime"], x["name"]))
    return items[-limit:]


def _deps() -> dict:
    out = {}
    for mod in ("rasterio", "cartopy", "satpy", "pyresample"):
        try:
            out[mod] = bool(importlib.util.find_spec(mod))
        except Exception:
            out[mod] = False
    return out


# --------------------------------------------------------------------------
# 参数
# --------------------------------------------------------------------------
def _bool(data: dict, key: str, default: bool) -> bool:
    v = data.get(key, default)
    return bool(v)


def build_options(data: dict) -> Options:
    region_data = data.get("region") or [15, 25, 105, 120]
    if not isinstance(region_data, (list, tuple)) or len(region_data) != 4:
        raise ValueError("区域参数应为 [lat_min, lat_max, lon_min, lon_max]")
    region = Region(
        lat_min=float(region_data[0]),
        lat_max=float(region_data[1]),
        lon_min=float(region_data[2]),
        lon_max=float(region_data[3]),
    )
    region.validate()

    sats = data.get("satellites") or ["h9"]
    sats = [str(s).lower() for s in sats]
    if not sats:
        raise ValueError("至少选择一颗卫星")

    projs = data.get("projections") or list(PROJECTION_ORDER)
    projs = [str(p) for p in projs]
    if not projs:
        raise ValueError("至少选择一种投影")
    for p in projs:
        if p not in PROJECTIONS:
            raise ValueError(f"未知投影：{p}")

    mode = str(data.get("time_mode", "latest"))
    latest = False
    times = []
    product_type = str(data.get("product_type", "night"))
    if product_type not in ("night", "truecolor"):
        raise ValueError(f"未知产品类型：{product_type}")
    if mode == "latest":
        latest = True
    elif mode == "manual":
        s = str(data.get("time", "")).strip()
        if not s:
            raise ValueError("请填写 UTC 时次，例如 2026-11-14 18:20")
        times = [parse_time(s)]
    elif mode == "batch":
        s1 = str(data.get("start", "")).strip()
        s2 = str(data.get("end", "")).strip()
        if not s1 or not s2:
            raise ValueError("批量模式需要填写起止时次")
        try:
            step = int(float(data.get("step", 10)))
        except Exception as e:  # noqa: BLE001
            raise ValueError("批量间隔必须是整数分钟") from e
        times = time_range(parse_time(s1), parse_time(s2), step)
        if len(times) > 240:
            raise ValueError(f"批量时次过多（{len(times)} 个），请缩小范围或增大间隔")
    else:
        raise ValueError("未知时次模式")

    try:
        default_zoom = 2 if product_type == "night" else 1
        default_res_m = 2000 if product_type == "night" else 1000
        default_res_deg = 0.02 if product_type == "night" else 0.01
        zoom = int(float(data.get("zoom", default_zoom)))
        res_m = int(float(data.get("res_m", default_res_m)))
        res_deg = float(data.get("res_deg", default_res_deg))
    except Exception as e:  # noqa: BLE001
        raise ValueError("放大倍数/分辨率必须是数字") from e

    basemap = ""
    if product_type == "night" and _bool(data, "basemap", True):
        basemap = str(data.get("basemap_path") or CFG.get("basemap") or "").strip()
        if basemap:
            basemap = str(resolve_path(basemap))

    out_dir = OUT_DIR
    data_dir = DATA_DIR

    opts = Options(
        satellites=sats,
        projections=projs,
        region=region,
        times=times,
        latest=latest,
        product_type=product_type,
        zoom=zoom,
        color=_bool(data, "color", True) and product_type == "night",
        basemap=basemap,
        coastline=_bool(data, "coast", True),
        grid=_bool(data, "grid", True),
        label=_bool(data, "label", True),
        jpg=_bool(data, "jpg", False),
        output_dir=out_dir,
        data_dir=data_dir,
        workers=int(CFG.get("workers", 16)),
        delay=int(CFG.get("delay_minutes", 20)),
        lookback=int(CFG.get("lookback_minutes", 180)),
        force_night_style=False,
        compare=_bool(data, "compare", False),
        gif=_bool(data, "gif", False),
        clean=_bool(data, "clean", False),
        open_folder=False,
        res_m=res_m,
        res_deg=res_deg,
        cancel_event=threading.Event(),
    )
    opts.validate()
    return opts


# --------------------------------------------------------------------------
# 任务
# --------------------------------------------------------------------------
def _run_job(job: dict, opts: Options) -> None:
    global _TQDM_OLD
    from geo_night import pipeline, sources  # 延迟导入：网页启动不再加载 numpy/PIL

    writer = JobWriter(job)
    try:
        _TQDM_OLD = getattr(sources, "tqdm", None)
        sources.tqdm = None
        with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
            code = pipeline.run(opts)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        code = 2
    finally:
        try:
            sources.tqdm = _TQDM_OLD
        except Exception:
            pass
        with _JOB_LOCK:
            job["code"] = code
            job["ended"] = time.time()
            if code == 130:
                job["status"] = "stopped"
            elif code == 0:
                job["status"] = "done"
            else:
                job["status"] = "error"
            job["log"].append(
                f"[完成] 状态={job['status']}，退出码={code}，用时={job['ended'] - job['started']:.1f}s"
            )


def _run_selftest_job(job: dict) -> None:
    from geo_night.selftest import run_selftest  # 延迟导入

    writer = JobWriter(job)
    try:
        with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
            ok = run_selftest()
        code = 0 if ok else 1
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        code = 2
    finally:
        with _JOB_LOCK:
            job["code"] = code
            job["ended"] = time.time()
            job["status"] = "done" if code == 0 else "error"
            job["log"].append(f"[完成] 自检退出码={code}")


def _new_job(kind: str = "generate", output_dir: str | None = None) -> dict:
    global _JOB
    with _JOB_LOCK:
        if _JOB and _JOB["status"] in OK_STATUS:
            raise RuntimeError("已有任务在运行，请先等待或停止")
        _JOB = {
            "id": uuid.uuid4().hex[:10],
            "kind": kind,
            "status": "running",
            "code": None,
            "started": time.time(),
            "ended": None,
            "updated": time.time(),
            "log": deque(maxlen=1200),
            "output_dir": output_dir or str(OUT_DIR),
        }
        return _JOB


# --------------------------------------------------------------------------
# 路由
# --------------------------------------------------------------------------
@app.get("/")
def index():
    return send_from_directory(WEB_DIR, "index.html")


@app.get("/assets/<path:name>")
def assets(name: str):
    return send_from_directory(WEB_DIR, name, conditional=True)


@app.get("/api/config")
def api_config():
    return jsonify(
        {
            "version": VERSION,
            "region": [
                CFG["region"]["lat_min"],
                CFG["region"]["lat_max"],
                CFG["region"]["lon_min"],
                CFG["region"]["lon_max"],
            ],
            "satellites": CFG.get("satellites") or ["h9"],
            "projections": CFG.get("projections") or list(PROJECTION_ORDER),
            "product_type": CFG.get("product_type", "night"),
            "zoom": CFG.get("zoom", 2),
            "color": CFG.get("color", True),
            "coastline": CFG.get("coastline", True),
            "grid": CFG.get("grid", True),
            "label": CFG.get("label", True),
            "jpg": CFG.get("jpg", False),
            "compare": CFG.get("compare", False),
            "gif": CFG.get("gif", False),
            "clean": CFG.get("clean", False),
            "res_m": CFG.get("resolution_m", 2000),
            "res_deg": CFG.get("resolution_deg", 0.02),
            "basemap": CFG.get("basemap", ""),
            "basemap_ok": bool(CFG.get("basemap")) and Path(CFG["basemap"]).is_file(),
            "output_dir": str(OUT_DIR),
            "data_dir": str(DATA_DIR),
            "sample_url": _sample_url(),
            "deps": _deps(),
        }
    )


@app.get("/api/products")
def api_products():
    items = scan_products()
    return jsonify(
        {
            "products": items,
            "output_dir": str(OUT_DIR),
            "sample_url": _sample_url(),
            "sample_thumb_url": _sample_thumb_url(),
        }
    )


@app.get("/api/job")
def api_job():
    with _JOB_LOCK:
        job = _JOB
    return jsonify(_public_job(job))


@app.post("/api/generate")
def api_generate():
    data = request.get_json(silent=True) or {}
    try:
        opts = build_options(data)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 400
    try:
        job = _new_job("generate", str(opts.output_dir))
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 409
    try:
        opts.output_dir.mkdir(parents=True, exist_ok=True)
        opts.data_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:  # noqa: BLE001
        with _JOB_LOCK:
            job["status"] = "error"
            job["code"] = 2
            job["ended"] = time.time()
            job["log"].append(f"[错误] 无法创建目录：{e}")
        return jsonify({"error": f"无法创建目录：{e}"}), 500
    with _JOB_LOCK:
        job["cancel_event"] = opts.cancel_event
    threading.Thread(target=_run_job, args=(job, opts), daemon=True).start()
    return jsonify({"job": _public_job(job)}), 202


@app.post("/api/stop")
def api_stop():
    global _JOB
    with _JOB_LOCK:
        job = _JOB
        if not job or job["status"] not in OK_STATUS:
            return jsonify({"error": "当前没有运行中的任务"}), 400
        # cancel_event 存在 Options 里，通过 job 保存的引用设置
        ev = job.get("cancel_event")
        if ev is not None:
            ev.set()
        job["status"] = "stopping"
        job["log"].append("[停止] 已收到停止请求，当前步骤结束后停止。")
    return jsonify({"ok": True})


@app.post("/api/selftest")
def api_selftest():
    try:
        job = _new_job("selftest")
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 409
    threading.Thread(target=_run_selftest_job, args=(job,), daemon=True).start()
    return jsonify({"job": _public_job(job)}), 202


@app.post("/api/open-output")
def api_open_output():
    try:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(OUT_DIR))  # type: ignore[attr-defined]
        return jsonify({"ok": True})
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 500


@app.get("/image/<path:rel>")
def image(rel: str):
    root = OUT_DIR.resolve()
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except Exception:
        abort(404)
    return send_from_directory(str(root), rel, conditional=True)


def _send_thumb_file(directory: Path, name: str):
    resp = send_from_directory(str(directory), name, conditional=True, max_age=86400)
    resp.headers["Vary"] = "Accept"
    return resp


def _serve_thumb(root: Path, rel: str):
    root = root.resolve()
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except Exception:
        abort(404)
    if not target.is_file():
        abort(404)
    try:
        width = int(request.args.get("w", "1200"))
    except Exception:
        width = 1200
    width = max(320, min(1600, width))
    accept = request.headers.get("Accept") or ""
    if "image/webp" in accept:
        fmt, ext = "WEBP", ".webp"
    else:
        fmt, ext = "JPEG", ".jpg"

    # 出图时已生成 800 px 预览的，直接静态返回，不再解码大 PNG
    if 750 <= width <= 800:
        suffixes = [".preview.jpg"]
        if "image/webp" in accept:
            suffixes.append(".preview.webp")
        candidates = []
        for suffix in suffixes:
            side = target.with_suffix(suffix)
            try:
                if side.is_file() and side.stat().st_mtime >= target.stat().st_mtime:
                    candidates.append(side)
            except Exception:
                pass
        if candidates:
            best = min(candidates, key=lambda p: p.stat().st_size)
            return _send_thumb_file(best.parent, best.name)

    cache = root / ".thumbs" / Path(rel).with_suffix(f".{width}{ext}")
    try:
        if not cache.is_file() or cache.stat().st_mtime < target.stat().st_mtime:
            from PIL import Image

            cache.parent.mkdir(parents=True, exist_ok=True)
            with Image.open(target) as im:
                im.thumbnail((width, width), Image.Resampling.LANCZOS)
                if im.mode not in ("RGB", "L"):
                    im = im.convert("RGB")
                try:
                    if fmt == "AVIF":
                        im.save(cache, "AVIF", quality=60, speed=6)
                    elif fmt == "WEBP":
                        im.save(cache, "WEBP", quality=78, method=4)
                    else:
                        im.save(cache, "JPEG", quality=82, optimize=True)
                except Exception:
                    cache = cache.with_suffix(".jpg")
                    im.save(cache, "JPEG", quality=82, optimize=True)
        return _send_thumb_file(cache.parent, cache.name)
    except Exception:
        # 缩略图失败就退回原图，不影响使用
        return send_from_directory(str(root), rel, conditional=True)


@app.get("/thumb/<path:rel>")
def thumb(rel: str):
    return _serve_thumb(OUT_DIR, rel)


@app.get("/sample_thumb/<path:rel>")
def sample_thumb(rel: str):
    return _serve_thumb(SAMPLE_DIR, rel)


@app.get("/sample/<path:rel>")
def sample(rel: str):
    root = SAMPLE_DIR.resolve()
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except Exception:
        abort(404)
    return send_from_directory(str(root), rel, conditional=True)


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "version": VERSION})


@app.get("/robots.txt")
def robots():
    return "User-agent: *\nDisallow: /\n", 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.after_request
def _security_headers(resp):
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    resp.headers.setdefault("X-Robots-Tag", "noindex, nofollow, noarchive")
    resp.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    return resp


# --------------------------------------------------------------------------
# 启动
# --------------------------------------------------------------------------
def _port_open(port: int, timeout: float = 0.15) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except Exception:
        return False


def _health_ok(port: int) -> bool:
    if not _port_open(port):
        return False
    try:
        r = requests.get(
            f"http://127.0.0.1:{port}/api/health",
            timeout=0.8,
            proxies={"http": None, "https": None},
        )
        return r.status_code == 200 and bool((r.json() or {}).get("ok"))
    except Exception:
        return False


def _existing_port(start: int) -> int | None:
    # 只检查主端口：逐个探测 10 个端口会在没服务时白等 8–9 秒
    return start if _health_ok(start) else None


def _free_port(start: int) -> int:
    for port in range(start, start + 30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("找不到空闲端口")


def _open_when_ready(port: int, url: str) -> None:
    # 等 Flask 真正开始监听后再开浏览器，避免“打不开”
    for _ in range(80):
        if _health_ok(port):
            break
        time.sleep(0.2)
    try:
        if webbrowser.open(url):
            return
    except Exception:
        pass
    try:
        os.startfile(url)  # type: ignore[attr-defined]
    except Exception:
        pass


def main() -> int:
    global STATIC_BASE, OUT_DIR, DATA_DIR
    parser = argparse.ArgumentParser(description="GEOcolor 产品生成器 Web 界面")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--static-base", default=STATIC_BASE,
                        help="可选：Nginx/CDN 静态图根地址，例如 https://data.example.com/geo")
    parser.add_argument("--output", default="", help="可选：产品输出目录（服务器/NAS）")
    parser.add_argument("--data-dir", default="", help="可选：原始数据缓存目录")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    STATIC_BASE = (args.static_base or "").rstrip("/")
    if args.output:
        OUT_DIR = resolve_path(args.output)
        OUT_DIR.mkdir(parents=True, exist_ok=True)
    if args.data_dir:
        DATA_DIR = resolve_path(args.data_dir)
        DATA_DIR.mkdir(parents=True, exist_ok=True)

    if not (WEB_DIR / "index.html").is_file():
        print("Missing web/index.html; please keep the program folder complete.")
        return 1

    # 如果已经有一个实例在运行，直接打开它，不再启动第二个
    existing = _existing_port(args.port)
    if existing is not None:
        url = f"http://127.0.0.1:{existing}/"
        print("=" * 64)
        print("  GEOcolor web UI is already running.")
        print(f"  URL: {url}")
        print("  Open it in the browser; do not start a second copy.")
        print("=" * 64)
        if not args.no_browser:
            try:
                webbrowser.open(url)
            except Exception:
                try:
                    os.startfile(url)  # type: ignore[attr-defined]
                except Exception:
                    pass
        return 0

    port = _free_port(args.port)
    url = f"http://127.0.0.1:{port}/"
    print("=" * 64)
    print("  GEOcolor local web UI")
    print(f"  URL: {url}")
    print("  The browser will open automatically. If not, copy the URL above.")
    print("  Keep this window open; closing it stops the server.")
    print("=" * 64)
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    if not args.no_browser:
        threading.Thread(target=_open_when_ready, args=(port, url), daemon=True).start()
    try:
        app.run(host="127.0.0.1", port=port, threaded=True, debug=False, use_reloader=False)
    except KeyboardInterrupt:
        print("\nServer stopped.")
    except OSError as e:
        print(f"\nStartup failed: {e}")
        print("If 8765 is busy, run: python web_app.py --port 8770")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
