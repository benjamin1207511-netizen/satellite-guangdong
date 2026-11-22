/* Himawari-9 单产品时间选择器 */
const $ = (id) => document.getElementById(id);
const state = {
  all: [],
  frames: [],
  index: 0,
  selectedUrl: null,
  playing: false,
  playTimer: null,
  refreshTimer: null,
};

function pad(n) { return String(n).padStart(2, "0"); }

function updateClock() {
  const now = new Date();
  $("clockLocal").textContent =
    `北京时间 ${now.getFullYear()}年${pad(now.getMonth() + 1)}月${pad(now.getDate())}日 ` +
    `${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
  $("clockUtc").textContent = `UTC ${pad(now.getUTCHours())}:${pad(now.getUTCMinutes())}`;
}

function frameTime(p) {
  return p.time || p.name || "";
}

function withWidth(url, width) {
  if (!url) return url;
  return `${url}${url.includes("?") ? "&" : "?"}w=${width}`;
}

function pickFrames(products) {
  if (!products.length) return [];
  // 只展示 :00 / :30，一小时 2 张
  const slot = (p) => /\d{2}:(00|30)/.test(frameTime(p));
  const blue = products.filter((p) => slot(p) && p.name.includes("_bluewhite_"));
  const rgb = products.filter(
    (p) => slot(p) && (p.product === "RGB" || p.name.includes("_RGB_"))
  );
  if (!blue.length && !rgb.length) return [];
  const sortTime = (a, b) => String(a.time || "").localeCompare(String(b.time || ""));
  blue.sort(sortTime);
  rgb.sort(sortTime);
  if (!blue.length) return rgb.slice(-6);
  if (!rgb.length) return blue.slice(-6);
  // 两种都存在时，以时间更晚的那一种为准
  const blueTime = String(blue[blue.length - 1].time || "");
  const rgbTime = String(rgb[rgb.length - 1].time || "");
  return (rgbTime > blueTime ? rgb : blue).slice(-6);
}

function renderTrack() {
  const track = $("timeTrack");
  track.innerHTML = "";
  state.frames.forEach((item, i) => {
    const cell = document.createElement("button");
    cell.type = "button";
    cell.className = "time-cell" + (i === state.index ? " active" : "");
    const m = /(\d{2}):(\d{2})/.exec(frameTime(item));
    const h = m ? m[1] : "--";
    const mm = m ? m[2] : "--";
    cell.innerHTML = `<span class="h">${h}时</span><span class="m">${mm}</span>`;
    cell.title = frameTime(item);
    cell.addEventListener("click", () => {
      stopPlay();
      state.index = i;
      state.selectedUrl = item.url;
      render();
    });
    track.appendChild(cell);
  });
  const active = track.querySelector(".time-cell.active");
  if (active) active.scrollIntoView({ block: "nearest", inline: "center" });
}

function render() {
  const p = state.frames[state.index];
  renderTrack();
  if (!p) {
    $("mainImage").hidden = true;
    $("stageEmpty").hidden = false;
    $("viewerTitle").textContent = "等待云图";
    $("viewerSub").textContent = "自动更新器正在补齐最近 6 帧";
    $("loadPill").textContent = "等待中";
    $("loadPill").className = "pill pill-muted";
    $("metaLeft").textContent = "—";
    return;
  }
  const isNight = p.name.includes("_bluewhite_");
  $("viewerTitle").textContent = isNight ? "夜间红外 GEOcolor" : "白天可见光 · 真彩 RGB";
  $("viewerSub").textContent =
    `${p.satellite || "Himawari-9"} · 等经纬 · ${state.frames.length} 帧 · ${frameTime(p)}`;
  $("loadPill").textContent = "已更新";
  $("loadPill").className = "pill pill-green";
  $("metaLeft").textContent = `${p.satellite || "Himawari-9"} · ${p.projection || "EQC"}`;
  $("metaRight").textContent = frameTime(p);

  const img = $("mainImage");
  img.hidden = false;
  $("stageEmpty").hidden = true;
  img.onerror = () => {
    img.hidden = true;
    $("stageEmpty").hidden = false;
  };
  const thumb = p.thumb_url || p.url;
  if (p.thumb_url) {
    img.srcset = `${withWidth(thumb, 800)} 800w, ${withWidth(thumb, 1200)} 1200w`;
    img.sizes = "(max-width: 900px) 100vw, 960px";
  } else {
    img.removeAttribute("srcset");
    img.removeAttribute("sizes");
  }
  img.src = withWidth(thumb, 1200);
}

async function loadProducts() {
  try {
    const res = await fetch("/api/products", {
      cache: "no-store",
      headers: { "X-Requested-With": "XMLHttpRequest" },
    });
    const data = await res.json();
    state.all = data.products || [];
    const oldIndex = state.index;
    const oldLength = state.frames.length;
    const frames = pickFrames(state.all);
    const old = state.frames[state.index];
    const oldUrl = state.selectedUrl || (old && old.url);
    state.frames = frames;
    if (!frames.length) {
      state.index = 0;
      render();
      return;
    }
    let next = oldUrl ? frames.findIndex((p) => p.url === oldUrl) : -1;
    const wasLatest = oldIndex >= oldLength - 1;
    if (next < 0) next = wasLatest ? frames.length - 1 : 0;
    state.index = Math.max(0, Math.min(next, frames.length - 1));
    state.selectedUrl = frames[state.index].url;
    render();
  } catch (e) {
    $("loadPill").textContent = "连接失败";
    $("loadPill").className = "pill pill-red";
  }
}

function stopPlay() {
  state.playing = false;
  if (state.playTimer) clearInterval(state.playTimer);
  state.playTimer = null;
  $("playBtn").textContent = "▶";
}

function togglePlay() {
  if (state.frames.length < 2) return;
  if (state.playing) { stopPlay(); return; }
  state.playing = true;
  $("playBtn").textContent = "❚❚";
  state.playTimer = setInterval(() => {
    state.index = (state.index + 1) % state.frames.length;
    state.selectedUrl = state.frames[state.index].url;
    render();
  }, 900);
}

function stepFrame(delta) {
  if (state.frames.length < 2) return;
  stopPlay();
  state.index = (state.index + delta + state.frames.length) % state.frames.length;
  state.selectedUrl = state.frames[state.index].url;
  render();
}

function openLightbox() {
  const p = state.frames[state.index];
  if (!p || !p.url) return;
  $("lightboxImg").src = p.url;
  $("lightbox").hidden = false;
}

function bind() {
  $("prevFrame").addEventListener("click", () => stepFrame(-1));
  $("nextFrame").addEventListener("click", () => stepFrame(1));
  $("playBtn").addEventListener("click", togglePlay);
  $("mainImage").addEventListener("click", openLightbox);
  $("lightboxClose").addEventListener("click", () => { $("lightbox").hidden = true; });
  $("lightbox").addEventListener("click", (e) => {
    if (e.target === $("lightbox")) $("lightbox").hidden = true;
  });
}

async function init() {
  bind();
  updateClock();
  setInterval(updateClock, 1000);
  await loadProducts();
  state.refreshTimer = setInterval(loadProducts, 60000);
}

init();
