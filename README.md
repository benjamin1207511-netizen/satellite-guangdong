# Himawari-9 区域云图生成器

面向 **15–25°N、105–120°E（南海北部）** 的 Himawari-9 静止卫星产品生成器，带本地网页、夜间红外/白天真彩、6 帧滚动更新。

## 功能

- **夜间红外 GEOcolor**：B14−B07，低云蓝白 + 夜间城市灯光
- **白天真彩 RGB**：B03+B02+B01，区域简化真彩
- **最近 6 帧**：每小时 :00 / :30 各一张，覆盖 3 个整点小时段
- **自动更新器**：每 5 分钟检查，缺要素时回退前一个 10 分钟时次
- **低内存**：只读区域 HSD 分段、B03 先降 1 km、单波段流水线、nearest 重采样
- **本地网页**：只保留时次选择，底部时间条切换/播放
- **轻量反爬/防盗链**：API 校验 `X-Requested-With`、图片校验 Referer、按 IP 限流、`robots.txt` 禁止收录
- **投影**：等经纬（EQC），输出 1500×1000

## 快速开始

```bat
依赖库安装.bat
启动网页界面.bat
```

浏览器打开：<http://127.0.0.1:8765/>

## 反爬/防盗链

应用层默认开启：

- `/api/*` 需要页面同源的 `X-Requested-With: XMLHttpRequest`
- 图片/缩略图校验同源 `Referer`
- 非本机 IP 按分钟限流（API 180 次、图片 150 次）
- 拦截常见脚本 UA
- `robots.txt` 全站禁止收录，响应带 `noindex`

关闭：`set GEO_ANTI_SCRAPE=0`
反向代理后取真实 IP：`set GEO_TRUST_PROXY=1`

这只是轻量防护；公开部署建议在前面加 **Nginx limit_req + Cloudflare WAF**。

也可以用命令行生成单个时次：

```bat
python run.py --sat h9 --product night --time latest --proj eqc
python run.py --sat h9 --product truecolor --time "2026-11-19 07:00" --proj eqc
```

## 目录

| 路径 | 说明 |
|---|---|
| `geo_night/` | 下载、读取、投影、合成、渲染 |
| `web/` + `web_app.py` | 本地网页界面 |
| `prewarm.py` / `auto_update.bat` | 滚动自动更新器 |
| `run.py` | 命令行入口 |
| `配置.json` | 区域、投影、分辨率等配置 |
| `cartopy_data/` | 离线海岸线数据 |
| `示例图/` | 界面和产品样例 |

## 数据来源

JMA Himawari-9 AHI L1B，经 NOAA NODD 公开 AWS S3（`noaa-himawari9`）获取。

## 说明

- 本项目只做 Himawari-9，不包含 GK-2A。
- 不提供 B03 单波段产品；B03 只作为真彩红色通道。
- 夜间灯光底图 Black Marble 需自行准备 GeoTIFF，并在 `配置.json` 的 `basemap` 中填写路径；没有底图时会自动跳过城市灯光。
- 详细说明见 [使用说明.md](使用说明.md)。
