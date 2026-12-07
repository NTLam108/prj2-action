/* Dashboard chất lượng không khí — dữ liệu tĩnh từ data/*.json, tự làm mới mỗi 60 giây. */
"use strict";

const REFRESH_MS = 60_000;
const TZ = "Asia/Ho_Chi_Minh";
const REGION_ORDER = ["Miền Bắc", "Miền Trung – Tây Nguyên", "Miền Nam"]; // màu theo thực thể, cố định
const AQI_LEVELS = [
  { max: 50, label: "Tốt", color: "#00e400", ink: "#0b3d12" },
  { max: 100, label: "Trung bình", color: "#ffff00", ink: "#3d3a00" },
  { max: 150, label: "Kém (nhóm nhạy cảm)", color: "#ff7e00", ink: "#3d1e00" },
  { max: 200, label: "Xấu", color: "#ff0000", ink: "#ffffff" },
  { max: 300, label: "Rất xấu", color: "#8f3f97", ink: "#ffffff" },
  { max: 9999, label: "Nguy hại", color: "#7e0023", ink: "#ffffff" },
];
const STATE_LABEL = { live: "Trực tuyến", delayed: "Trễ", offline: "Mất kết nối" };
const KIND_LABEL = { daily: "Phân tích ngày", weekly_patterns: "Quy luật tuần" };

const S = {
  dash: null, log: [], patterns: null, reports: {},
  view: "overview", region: "all", search: "", selected: null, patternArea: null,
  charts: {}, map: null, tiles: null, markers: null, lastGenerated: null,
};

/* ---------------- tiện ích ---------------- */
const $ = (sel, root = document) => root.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const cssVar = (n) => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const fmtNum = (v, d = 0) => (v === null || v === undefined || Number.isNaN(v) ? "—" : Number(v).toLocaleString("vi-VN", { maximumFractionDigits: d }));
const parseVN = (s) => (s ? new Date(/[zZ]|[+-]\d\d:\d\d$/.test(s) ? s : s + "+07:00") : null);
const fmtTime = (d, opt = { hour: "2-digit", minute: "2-digit", day: "2-digit", month: "2-digit" }) =>
  d ? d.toLocaleString("vi-VN", { timeZone: TZ, ...opt }) : "—";
function ago(d) {
  if (!d) return "";
  const m = Math.round((Date.now() - d.getTime()) / 60000);
  if (m < 1) return "vừa xong";
  if (m < 60) return `${m} phút trước`;
  const h = Math.round(m / 60);
  return h < 48 ? `${h} giờ trước` : `${Math.round(h / 24)} ngày trước`;
}
function level(aqi) {
  if (aqi === null || aqi === undefined || Number.isNaN(aqi)) return { label: "Không xác định", color: "#bdbdbd", ink: "#333" };
  return AQI_LEVELS.find((l) => aqi <= l.max);
}
function levelByLabel(label) {
  return AQI_LEVELS.find((l) => label && label.startsWith(l.label.split(" ")[0])) || { label: label || "—", color: "#bdbdbd", ink: "#333" };
}
const chip = (lv) => `<span class="chip" style="background:${lv.color};color:${lv.ink}"><span class="sw" style="background:${lv.ink}"></span>${esc(lv.label)}</span>`;
const badge = (aqi) => { const l = level(aqi); return `<span class="aqi-badge" style="background:${l.color};color:${l.ink}">${fmtNum(aqi)}</span>`; };
const stateTag = (s) => `<span class="state ${esc(s)}">${esc(STATE_LABEL[s] || s)}</span>`;
const regionColor = (r) => cssVar(`--series-${REGION_ORDER.indexOf(r) + 1}`) || cssVar("--series-1");
const md = (text) => DOMPurify.sanitize(marked.parse(text || ""));
function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.classList.add("show");
  clearTimeout(toast._t); toast._t = setTimeout(() => t.classList.remove("show"), 3500);
}
function prioClass(p) { p = (p || "").toLowerCase(); return p.startsWith("cao") ? "high" : p.startsWith("trung") ? "mid" : "low"; }

/* ---------------- biểu đồ (ECharts) ---------------- */
function baseOpt() {
  const text = cssVar("--text-2"), grid = cssVar("--grid");
  return {
    backgroundColor: "transparent",
    textStyle: { color: text, fontFamily: cssVar("--font") },
    grid: { left: 44, right: 16, top: 36, bottom: 32, containLabel: false },
    tooltip: { trigger: "axis", backgroundColor: cssVar("--surface"), borderColor: cssVar("--border"),
      textStyle: { color: cssVar("--text") }, axisPointer: { type: "line", lineStyle: { color: cssVar("--text-3") } } },
    legend: { top: 0, left: 0, textStyle: { color: text }, itemWidth: 14, itemHeight: 3, icon: "rect" },
    xAxis: { axisLine: { lineStyle: { color: grid } }, axisTick: { show: false }, axisLabel: { color: text },
      splitLine: { show: false } },
    yAxis: { axisLine: { show: false }, axisLabel: { color: text }, splitLine: { lineStyle: { color: grid } } },
  };
}
function chart(id, option) {
  const el = document.getElementById(id);
  if (!el) return null;
  if (S.charts[id]) S.charts[id].dispose();
  const c = echarts.init(el, null, { renderer: "svg" });
  c.setOption(option);
  S.charts[id] = c;
  return c;
}
const thresholdLines = (vals = [50, 100]) => ({
  silent: true, symbol: "none",
  lineStyle: { type: "dashed", width: 1, color: cssVar("--text-3") },
  label: { color: cssVar("--text-3"), fontSize: 10, position: "insideEndTop", formatter: (p) => `AQI ${p.value}` },
  data: vals.map((v) => ({ yAxis: v })),
});
function seriesTimes(t0, n) {
  const start = parseVN(t0).getTime();
  return Array.from({ length: n }, (_, i) => start + i * 3600_000);
}
const timeAxis = () => ({ ...baseOpt().xAxis, type: "time",
  axisLabel: { color: cssVar("--text-2"), formatter: (v) => fmtTime(new Date(v), { day: "2-digit", month: "2-digit" }) } });
const tooltipTime = (params) => {
  const ps = Array.isArray(params) ? params : [params];
  const head = fmtTime(new Date(ps[0].value[0]), { weekday: "short", day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
  return `<b>${head}</b><br>` + ps.filter((p) => !p.seriesName.startsWith("_"))
    .map((p) => `${p.marker} ${esc(p.seriesName)}: <b>${fmtNum(p.value[1])}</b>`).join("<br>");
};

/* ---------------- tải dữ liệu ---------------- */
async function getJSON(url) {
  const r = await fetch(`${url}?t=${Date.now()}`, { cache: "no-store" });
  if (!r.ok) throw new Error(`${url}: HTTP ${r.status}`);
  return r.json();
}
async function load(manual = false) {
  try {
    const [dash, log, patterns] = await Promise.all([
      getJSON("data/dashboard.json"), getJSON("data/llm_log.json").catch(() => []), getJSON("data/patterns.json").catch(() => null),
    ]);
    const changed = dash.generated_at !== S.lastGenerated;
    S.dash = dash; S.log = log; S.patterns = patterns;
    if (changed || manual) {
      if (S.lastGenerated && changed) toast("Đã có dữ liệu mới");
      S.lastGenerated = dash.generated_at;
      renderAll();
    }
    renderClock();
  } catch (e) {
    console.error(e);
    toast("Không tải được dữ liệu — sẽ thử lại sau 60 giây");
  }
}
async function report(entry) {
  if (!entry || !entry.report_url) return null;
  if (!S.reports[entry.id]) S.reports[entry.id] = await getJSON(entry.report_url);
  return S.reports[entry.id];
}

/* ---------------- header / đồng hồ ---------------- */
function renderClock() {
  if (!S.dash) return;
  const g = parseVN(S.dash.generated_at);
  $("#updated-at").textContent = fmtTime(g);
  $("#updated-ago").textContent = `(${ago(g)})`;
  const stale = Date.now() - g.getTime() > 90 * 60000;
  $("#live-dot").classList.toggle("stale", stale);
  const next = new Date(); next.setMinutes(12, 0, 0); if (next <= new Date()) next.setHours(next.getHours() + 1);
  $("#next-update").textContent = stale ? "· pipeline chưa cập nhật >90 phút" : `· lần cập nhật kế tiếp ~${fmtTime(next, { hour: "2-digit", minute: "2-digit" })}`;
}

/* ---------------- render ---------------- */
function renderAll() {
  renderOverview(); renderStations(); renderAI(); renderPatterns(); renderLog(); renderQuality();
}

function renderOverview() {
  const d = S.dash, k = d.kpis;
  const lv = level(k.network_mean);
  $("#kpis").innerHTML = `
    <div class="card kpi"><div class="label">AQI trung bình mạng lưới</div>
      <div class="value">${fmtNum(k.network_mean)}</div><div class="sub">${chip(lv)}</div></div>
    <div class="card kpi"><div class="label">Trạm đang trực tuyến</div>
      <div class="value">${k.n_live}<span class="muted" style="font-size:18px"> / ${k.n_total}</span></div>
      <div class="sub">${stateTag("delayed")} ${k.n_delayed} · ${stateTag("offline")} ${k.n_offline}</div></div>
    <div class="card kpi"><div class="label">Trạm vượt AQI 100</div>
      <div class="value">${k.n_gt100}</div><div class="sub">Không tốt cho nhóm nhạy cảm trở lên</div></div>
    <div class="card kpi"><div class="label">Ô nhiễm nhất hiện tại</div>
      <div class="value">${k.worst ? fmtNum(k.worst.aqi) : "—"}</div>
      <div class="sub">${k.worst ? esc(k.worst.name) : "Chưa có dữ liệu"}</div></div>`;
  $("#aqi-legend").innerHTML = AQI_LEVELS.map((l, i) =>
    `<span style="background:${l.color};color:${l.ink}">${i ? AQI_LEVELS[i - 1].max + 1 : 0}–${l.max < 9999 ? l.max : "500"} · ${esc(l.label)}</span>`).join("");

  const ranked = d.stations.filter((s) => s.aqi !== null && s.aqi !== undefined).sort((a, b) => b.aqi - a.aqi);
  const maxA = Math.max(150, ...ranked.map((s) => s.aqi));
  $("#ranking").innerHTML = ranked.map((s) => { const l = level(s.aqi); return `
    <li data-uid="${s.uid}" title="${esc(s.name)}">
      <span class="name">${esc(s.name)} ${s.state !== "live" ? stateTag(s.state) : ""}</span>
      <span>${badge(s.aqi)}</span>
      <span class="bar"><i style="width:${(s.aqi / maxA) * 100}%;background:${l.color}"></i></span>
    </li>`; }).join("") || `<li class="muted">Chưa có dữ liệu</li>`;
  $("#ranking").querySelectorAll("li[data-uid]").forEach((li) => li.addEventListener("click", () => openStation(+li.dataset.uid)));

  renderMap();
  renderBrief();

  const times = seriesTimes(d.series.t0, d.series.hours);
  const regions = REGION_ORDER.filter((r) => d.series.regions[r]);
  chart("chart-regions", { ...baseOpt(),
    tooltip: { ...baseOpt().tooltip, formatter: tooltipTime },
    legend: { ...baseOpt().legend, data: regions },
    xAxis: timeAxis(), yAxis: { ...baseOpt().yAxis, type: "value", min: 0 },
    series: regions.map((r, i) => ({ name: r, type: "line", showSymbol: false, connectNulls: false,
      lineStyle: { width: 2, color: regionColor(r) }, itemStyle: { color: regionColor(r) },
      data: times.map((t, j) => [t, d.series.regions[r][j]]),
      ...(i === 0 ? { markLine: thresholdLines() } : {}) })),
  });
  const pr = REGION_ORDER.filter((r) => d.profiles[r]);
  chart("chart-profile", { ...baseOpt(),
    legend: { ...baseOpt().legend, data: pr },
    tooltip: { ...baseOpt().tooltip, valueFormatter: (v) => fmtNum(v, 1) },
    xAxis: { ...baseOpt().xAxis, type: "category", data: [...Array(24).keys()].map((h) => `${h}h`), boundaryGap: false },
    yAxis: { ...baseOpt().yAxis, type: "value", min: 0 },
    series: pr.map((r) => ({ name: r, type: "line", symbolSize: 6, lineStyle: { width: 2, color: regionColor(r) },
      itemStyle: { color: regionColor(r) }, data: d.profiles[r] })),
  });
}

function renderMap() {
  const d = S.dash;
  if (!S.map) {
    S.map = L.map("map", { zoomControl: true, attributionControl: true }).setView([16.0, 106.3], 5);
    S.markers = L.layerGroup().addTo(S.map);
  }
  const dark = document.documentElement.dataset.theme === "dark";
  if (S.tiles) S.map.removeLayer(S.tiles);
  // Nền OpenStreetMap (không cần API key); chế độ tối đảo màu nền bằng CSS (.dark-tiles)
  S.tiles = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
    maxZoom: 18, className: dark ? "dark-tiles" : "" }).addTo(S.map);
  S.markers.clearLayers();
  d.stations.filter((s) => s.lat && s.lon).forEach((s) => {
    const l = level(s.aqi);
    const icon = L.divIcon({ className: "", iconSize: [30, 30], iconAnchor: [15, 15],
      html: `<div class="aqi-marker ${s.state === "offline" ? "off" : ""}" style="background:${l.color};color:${l.ink}">${s.aqi ?? "–"}</div>` });
    L.marker([s.lat, s.lon], { icon, title: s.name, zIndexOffset: (s.aqi || 0) * 10 }).addTo(S.markers)
      .bindPopup(`<b>${esc(s.name)}</b><br>AQI <b>${fmtNum(s.aqi)}</b> — ${esc(l.label)}<br>
        ${stateTag(s.state)} · đo lúc ${fmtTime(parseVN(s.last_measured))}<br>
        <a href="#" data-open="${s.uid}">Xem chi tiết →</a>`);
  });
  S.map.off("popupopen").on("popupopen", (e) => {
    const a = e.popup.getElement().querySelector("[data-open]");
    if (a) a.addEventListener("click", (ev) => { ev.preventDefault(); openStation(+a.dataset.open); });
  });
}

async function renderBrief() {
  const el = $("#ai-brief");
  const entry = S.dash.llm_latest && S.dash.llm_latest.daily;
  if (!entry) {
    el.innerHTML = `<div class="card-h"><h2>Nhận định của AI</h2></div><div class="muted">Chưa có bản phân tích AI nào. Phân tích chạy tự động mỗi ngày lúc 08:30.</div>`;
    return;
  }
  const r = await report(entry).catch(() => null);
  if (!r) { el.innerHTML = `<div class="muted">Không tải được bản phân tích AI.</div>`; return; }
  el.innerHTML = `
    <div class="card-h"><h2>Nhận định của AI</h2><span class="muted">${esc(entry.model)} · ${fmtTime(parseVN(entry.created_at))}</span></div>
    <div class="ai-head">${riskBox(r.risk_score, r.overall_level)}
      <div style="flex:1;min-width:0"><p class="headline">${esc(r.headline)}</p><p class="muted" style="margin:0 0 8px">${esc(r.summary)}</p>
      ${r.forecast_alerts.slice(0, 2).map((a) => `<div class="alert"><b>${esc(a.area)}</b> · ${esc(a.time_window)} — ${esc(a.expected_level)}<br><span class="muted">${esc(a.detail)}</span></div>`).join("")}
      <a href="#" id="brief-more">Xem phân tích đầy đủ và khuyến nghị →</a></div></div>`;
  $("#brief-more").addEventListener("click", (e) => { e.preventDefault(); switchView("ai"); });
}
function riskBox(score, lvl) {
  const c = score >= 70 ? cssVar("--critical") : score >= 40 ? cssVar("--serious") : score >= 20 ? cssVar("--warning") : cssVar("--good");
  return `<div class="risk"><div class="muted small">Điểm rủi ro</div><div class="value">${fmtNum(score)}</div>
    <div class="muted small">/100 · ${esc(lvl)}</div><div class="bar"><i style="width:${score}%;background:${c}"></i></div></div>`;
}

/* ---------------- Trạm ---------------- */
function sparkline(vals) {
  const v = (vals || []).slice(-24);
  const nums = v.filter((x) => x !== null);
  if (nums.length < 2) return `<span class="muted small">—</span>`;
  const w = 90, h = 24, max = Math.max(...nums, 60), min = 0;
  const pts = v.map((x, i) => (x === null ? null : [(i / (v.length - 1)) * w, h - ((x - min) / (max - min)) * (h - 4) - 2]));
  let dPath = "", pen = false;
  pts.forEach((p) => { if (!p) { pen = false; return; } dPath += `${pen ? "L" : "M"}${p[0].toFixed(1)},${p[1].toFixed(1)}`; pen = true; });
  const last = pts.filter(Boolean).pop(), lv = level(nums[nums.length - 1]);
  return `<svg class="spark" width="${w}" height="${h}" aria-hidden="true"><path d="${dPath}" fill="none" stroke="${cssVar("--text-3")}" stroke-width="1.5"/>
    <circle cx="${last[0]}" cy="${last[1]}" r="3" fill="${lv.color}" stroke="${cssVar("--surface")}" stroke-width="1.5"/></svg>`;
}
function renderStations() {
  const d = S.dash;
  const regs = ["all", ...REGION_ORDER];
  $("#region-filter").innerHTML = regs.map((r) => `<button class="${S.region === r ? "on" : ""}" data-r="${esc(r)}">${r === "all" ? "Tất cả" : esc(r)}</button>`).join("");
  $("#region-filter").querySelectorAll("button").forEach((b) => b.addEventListener("click", () => { S.region = b.dataset.r; renderStations(); }));
  const q = S.search.toLowerCase();
  const rows = d.stations
    .filter((s) => (S.region === "all" || s.region === S.region) && (!q || (s.name + s.province).toLowerCase().includes(q)))
    .sort((a, b) => (b.aqi ?? -1) - (a.aqi ?? -1));
  $("#station-table tbody").innerHTML = rows.map((s) => {
    const ch = s.change_24h;
    const delta = ch === null || ch === undefined ? "—" : `${ch > 0 ? "▲" : ch < 0 ? "▼" : "■"} ${fmtNum(Math.abs(ch))}`;
    return `<tr class="clickable ${S.selected === s.uid ? "selected" : ""}" data-uid="${s.uid}">
      <td><div>${esc(s.name)}</div><div class="muted small">${esc(s.province)}</div></td>
      <td>${stateTag(s.state)}</td><td class="r">${s.aqi != null ? badge(s.aqi) : "—"}</td>
      <td>${s.aqi != null ? chip(level(s.aqi)) : '<span class="muted">—</span>'}</td>
      <td>${sparkline(d.series.stations[s.uid])}</td>
      <td class="r num" title="So với 24 giờ trước (▲ = xấu đi)">${delta}</td>
      <td>${esc((s.dominant || "—").toUpperCase())}</td></tr>`;
  }).join("") || `<tr><td colspan="7" class="muted">Không có trạm phù hợp</td></tr>`;
  $("#station-table tbody").querySelectorAll("tr[data-uid]").forEach((tr) => tr.addEventListener("click", () => { S.selected = +tr.dataset.uid; renderStations(); }));
  if (S.selected === null && rows.length) S.selected = rows[0].uid;
  renderStationDetail();
}
function renderStationDetail() {
  const d = S.dash, s = d.stations.find((x) => x.uid === S.selected), el = $("#station-detail");
  if (!s) { el.innerHTML = `<div class="empty">Chọn một trạm để xem chi tiết</div>`; return; }
  const p = s.pollutants || {}, w = s.weather || {}, fc = d.forecast[s.uid];
  el.innerHTML = `
    <div class="card-h"><h2>${esc(s.name)}</h2>${stateTag(s.state)}</div>
    <div class="muted small">${esc(s.province)} · ${esc(s.region)} · đo lúc ${fmtTime(parseVN(s.last_measured))}${s.lag_hours != null ? ` (trễ ${fmtNum(s.lag_hours, 1)} giờ)` : ""}</div>
    <div class="metric-grid mt">
      <div class="metric"><div class="label">AQI hiện tại</div><div class="value">${fmtNum(s.aqi)}</div>${s.aqi != null ? chip(level(s.aqi)) : ""}</div>
      <div class="metric"><div class="label">TB / cao nhất 24h</div><div class="value">${fmtNum(s.mean_24h)} / ${fmtNum(s.max_24h)}</div></div>
      <div class="metric"><div class="label">Dự báo đỉnh 24h</div><div class="value">${fc ? fmtNum(fc.peak) : "—"}</div>
        <div class="muted small">${fc ? "lúc " + fmtTime(parseVN(fc.peak_time), { hour: "2-digit", minute: "2-digit", day: "2-digit", month: "2-digit" }) : "cần ≥ 72 giờ dữ liệu"}</div></div>
      <div class="metric"><div class="label">Thời tiết</div><div class="value" style="font-size:15px">${fmtNum(w.temperature, 1)}°C · ${fmtNum(w.humidity)}% · ${fmtNum(w.wind, 1)} m/s</div></div>
    </div>
    <div class="chart tall mt" id="chart-station"></div>
    <div class="muted small">Chỉ số thành phần hiện tại (AQI thành phần): ${Object.entries(p).map(([k, v]) => `${k} <b>${fmtNum(v)}</b>`).join(" · ")}
      ${fc ? `<br>Độ tin cậy dự báo: sai số TB ${fmtNum(fc.mae_model, 1)} (mô hình) so với ${fmtNum(fc.mae_naive, 1)} (giữ nguyên giá trị) khi kiểm tra 7 ngày.` : ""}</div>
    ${s.last_error ? `<div class="alert mt">Lỗi gần nhất: ${esc(s.last_error)}</div>` : ""}`;
  const times = seriesTimes(d.series.t0, d.series.hours);
  const hist = (d.series.stations[s.uid] || []).map((v, i) => [times[i], v]);
  const series = [{ name: "Quan trắc", type: "line", showSymbol: false, data: hist,
    lineStyle: { width: 2, color: cssVar("--series-1") }, itemStyle: { color: cssVar("--series-1") }, markLine: thresholdLines() }];
  if (fc) {
    const ft = seriesTimes(fc.t0, fc.values.length);
    series.push(
      { name: "_lower", type: "line", data: ft.map((t, i) => [t, fc.lower[i]]), stack: "band", showSymbol: false, lineStyle: { opacity: 0 }, tooltip: { show: false } },
      { name: "Khoảng tin cậy 80%", type: "line", data: ft.map((t, i) => [t, fc.upper[i] - fc.lower[i]]), stack: "band", showSymbol: false,
        lineStyle: { opacity: 0 }, areaStyle: { color: cssVar("--series-2"), opacity: 0.15 }, itemStyle: { color: cssVar("--series-2") } },
      { name: "Dự báo", type: "line", data: ft.map((t, i) => [t, fc.values[i]]), showSymbol: false,
        lineStyle: { width: 2, type: "dashed", color: cssVar("--series-2") }, itemStyle: { color: cssVar("--series-2") } });
  }
  chart("chart-station", { ...baseOpt(),
    legend: { ...baseOpt().legend, data: ["Quan trắc", ...(fc ? ["Dự báo", "Khoảng tin cậy 80%"] : [])] },
    tooltip: { ...baseOpt().tooltip, formatter: (ps) => tooltipTime(ps.filter((p) => p.seriesName !== "Khoảng tin cậy 80%")) },
    xAxis: timeAxis(), yAxis: { ...baseOpt().yAxis, type: "value", min: 0 }, series });
}
function openStation(uid) { S.selected = uid; S.region = "all"; switchView("stations"); renderStations(); }

/* ---------------- AI ---------------- */
function recBlock(recs) {
  const groups = {};
  recs.forEach((r) => (groups[r.audience] = groups[r.audience] || []).push(r));
  return Object.entries(groups).map(([aud, list]) => `<h3 style="font-size:14px;margin:14px 0 8px">${esc(aud)}</h3>` +
    list.map((r) => `<div class="rec"><div class="meta"><span class="prio ${prioClass(r.priority)}">${esc(r.priority)}</span><span>⏱ ${esc(r.when)}</span></div>
      <div><b>${esc(r.action)}</b></div><div class="muted small">Căn cứ: ${esc(r.reason)}</div></div>`).join("")).join("");
}
function dailyHTML(r, entry) {
  return `
  <div class="card"><div class="ai-head">${riskBox(r.risk_score, r.overall_level)}
    <div style="flex:1;min-width:0"><div class="muted small">${esc(KIND_LABEL[entry.kind] || entry.kind)} · ${esc(entry.model)} · ${fmtTime(parseVN(entry.created_at))}
      · dữ liệu ${esc((entry.data_range || []).join(" → "))}</div>
      <p class="headline">${esc(r.headline)}</p><p style="margin:0">${esc(r.summary)}</p></div></div></div>
  <div class="grid halves mt">
    <div class="card"><div class="card-h"><h3>Phát hiện chính</h3></div><ul class="findings">${r.key_findings.map((f) => `<li>${esc(f)}</li>`).join("")}</ul></div>
    <div class="card"><div class="card-h"><h3>Cảnh báo 24 giờ tới</h3></div>
      ${r.forecast_alerts.length ? r.forecast_alerts.map((a) => `<div class="alert"><b>${esc(a.area)}</b> · ${esc(a.time_window)} — ${esc(a.expected_level)}<br><span class="muted">${esc(a.detail)}</span></div>`).join("") : '<div class="muted">Không có cảnh báo.</div>'}</div>
  </div>
  <div class="card mt"><div class="card-h"><h3>Đánh giá theo khu vực</h3></div><div class="table-wrap"><table>
    <thead><tr><th>Khu vực</th><th>Mức</th><th>Xu hướng</th><th>Nhận xét</th></tr></thead>
    <tbody>${r.areas.map((a) => `<tr><td>${esc(a.area)}</td><td>${chip(levelByLabel(a.level))}</td><td>${esc(a.trend)}</td><td>${esc(a.comment)}</td></tr>`).join("")}</tbody></table></div></div>
  <div class="grid two mt">
    <div class="card"><div class="card-h"><h3>Khuyến nghị & giải pháp</h3></div>${recBlock(r.recommendations)}</div>
    <div class="card"><div class="card-h"><h3>Ghi chú chất lượng dữ liệu</h3></div><ul class="findings">${r.data_quality_notes.map((f) => `<li>${esc(f)}</li>`).join("")}</ul></div>
  </div>
  <div class="card mt"><details><summary>Báo cáo đầy đủ</summary><div class="markdown">${md(r.report_markdown)}</div></details></div>`;
}
function weeklyHTML(r, entry) {
  return `
  <div class="card"><div class="muted small">${esc(KIND_LABEL[entry.kind])} · ${esc(entry.model)} · ${fmtTime(parseVN(entry.created_at))}</div>
    <p class="headline">${esc(r.headline)}</p><p style="margin:0">${esc(r.overview)}</p></div>
  <div class="card mt"><div class="card-h"><h3>Quy luật theo khu vực</h3></div><div class="table-wrap"><table>
    <thead><tr><th>Khu vực</th><th>Kiểu chu kỳ</th><th>Giờ ô nhiễm cao</th><th>Giờ sạch nhất</th><th>Diễn giải</th><th>Khuyến nghị</th></tr></thead>
    <tbody>${r.area_insights.map((a) => `<tr><td><b>${esc(a.area)}</b></td><td>${esc(a.cycle_type)}</td><td>${esc(a.peak_hours)}</td><td>${esc(a.safest_hours)}</td><td>${esc(a.insight)}</td><td>${esc(a.recommendation)}</td></tr>`).join("")}</tbody></table></div></div>
  <div class="grid two mt"><div class="card"><div class="card-h"><h3>Khuyến nghị</h3></div>${recBlock(r.recommendations)}</div>
    <div class="card"><div class="card-h"><h3>So sánh vùng miền</h3></div><p style="margin-top:0">${esc(r.cross_region_comparison)}</p>
      <ul class="findings">${r.data_quality_notes.map((f) => `<li>${esc(f)}</li>`).join("")}</ul></div></div>
  <div class="card mt"><details><summary>Báo cáo đầy đủ</summary><div class="markdown">${md(r.report_markdown)}</div></details></div>`;
}
async function renderAI() {
  const el = $("#ai-full"), entry = S.dash.llm_latest && S.dash.llm_latest.daily;
  if (!entry) { el.innerHTML = `<div class="card empty"><div class="big">Chưa có bản phân tích AI</div>Pipeline phân tích bằng Gemini chạy mỗi ngày lúc 08:30 (giờ Việt Nam).</div>`; return; }
  const r = await report(entry).catch(() => null);
  el.innerHTML = r ? dailyHTML(r, entry) : `<div class="card empty">Không tải được bản phân tích.</div>`;
}

/* ---------------- Quy luật & chu kỳ ---------------- */
function renderPatterns() {
  const el = $("#patterns"), p = S.patterns;
  if (!p || p.status !== "ok") {
    const have = p ? p.days_available || 0 : 0, need = p ? p.days_required || 7 : 7;
    el.innerHTML = `<div class="card empty"><div class="big">Đang tích lũy dữ liệu để tìm quy luật</div>
      Cần tối thiểu ${need} ngày dữ liệu đầy đủ (≥ 12 giờ/ngày) cho mỗi khu vực.
      <div class="progress"><i style="width:${Math.min(100, (have / need) * 100)}%"></i></div>
      <div class="num"><b>${have}</b> / ${need} ngày</div></div>`;
    return;
  }
  const areas = Object.entries(p.areas).filter(([, a]) => a.status === "ok");
  const order = (a) => ({ national: 0, region: 1, province: 2 }[a.type] ?? 3);
  areas.sort((a, b) => order(a[1]) - order(b[1]) || a[0].localeCompare(b[0], "vi"));
  if (!S.patternArea || !p.areas[S.patternArea] || p.areas[S.patternArea].status !== "ok") S.patternArea = areas[0][0];
  const a = p.areas[S.patternArea];
  const pct = (v) => (v == null ? "—" : fmtNum(v, 0) + "%");
  el.innerHTML = `
    <div class="filters"><label class="muted small" for="area-select">Khu vực</label>
      <select id="area-select">${areas.map(([n, x]) => `<option ${n === S.patternArea ? "selected" : ""}>${esc(n)}</option>`).join("")}</select>
      <span class="muted small">Cửa sổ ${esc(p.window_days || "—")} ngày · ${esc((p.data_range || []).join(" → "))} · ${a.stations.length} trạm</span></div>
    <div class="card"><div class="card-h"><h2>${esc(S.patternArea)} — ${esc(a.cycle_type)}</h2><span class="muted">${a.days_covered} ngày dữ liệu</span></div>
      <div class="metric-grid">
        <div class="metric"><div class="label">Giờ đỉnh điển hình</div><div class="value">${a.peak_hour}h</div><div class="muted small">AQI TB ${fmtNum(a.peak_value, 1)}</div></div>
        <div class="metric"><div class="label">Giờ sạch nhất</div><div class="value">${a.cleanest_hour}h</div><div class="muted small">AQI TB ${fmtNum(a.cleanest_value, 1)}</div></div>
        <div class="metric"><div class="label">Biên độ trong ngày</div><div class="value">${fmtNum(a.daily_amplitude, 1)}</div><div class="muted small">${pct(a.relative_amplitude_pct)} so với TB</div></div>
        <div class="metric"><div class="label">Độ ổn định giờ đỉnh</div><div class="value">${pct(a.peak_hour_consistency_pct)}</div><div class="muted small">số ngày đỉnh trong ±2h</div></div>
        <div class="metric"><div class="label">Chu kỳ 24h</div><div class="value" style="text-transform:capitalize">${esc(a.cycle_strength)}</div><div class="muted small">tự tương quan ${fmtNum(a.cycle_24h_autocorr, 2)}</div></div>
        <div class="metric"><div class="label">Chu kỳ trội</div><div class="value">${fmtNum(a.dominant_period_hours, 0)}h</div><div class="muted small">${pct(a.share_of_variance_near_24h_pct)} phương sai quanh 24h</div></div>
        <div class="metric"><div class="label">Cuối tuần − ngày thường</div><div class="value">${a.weekend_minus_weekday > 0 ? "+" : ""}${fmtNum(a.weekend_minus_weekday, 1)}</div><div class="muted small">AQI</div></div>
        <div class="metric"><div class="label">Xu hướng theo ngày</div><div class="value">${a.daily_trend_aqi_per_day > 0 ? "+" : ""}${fmtNum(a.daily_trend_aqi_per_day, 2)}</div><div class="muted small">AQI/ngày</div></div>
      </div>
      ${a.peaks.length ? `<div class="mt small">Các đỉnh trong ngày: ${a.peaks.map((x) => `<b>${x.hour}h</b> (${esc(x.period)}, AQI ${fmtNum(x.value, 1)})`).join(" · ")}</div>` : ""}
      ${a.risky_hours_p100_ge_25pct.length ? `<div class="alert mt">Giờ có ≥ 25% khả năng AQI vượt 100: <b>${a.risky_hours_p100_ge_25pct.map((h) => h + "h").join(", ")}</b></div>` : ""}
    </div>
    <div class="grid halves mt">
      <div class="card"><div class="card-h"><h3>Hồ sơ AQI theo giờ</h3><span class="muted">trung bình và P90</span></div><div class="chart" id="chart-pat-profile"></div></div>
      <div class="card"><div class="card-h"><h3>AQI theo ngày × giờ</h3><span class="muted">14 ngày gần nhất</span></div><div class="chart tall" id="chart-pat-heat"></div></div>
    </div>
    <div class="card mt"><div class="card-h"><h3>So sánh các khu vực</h3><span class="muted">bấm vào dòng để xem chi tiết</span></div><div class="table-wrap"><table>
      <thead><tr><th>Khu vực</th><th>Kiểu chu kỳ</th><th class="r">Giờ đỉnh</th><th class="r">Giờ sạch</th><th class="r">Biên độ</th><th class="r">Ổn định</th><th>Chu kỳ 24h</th><th class="r">AQI TB</th></tr></thead>
      <tbody>${areas.map(([n, x]) => `<tr class="clickable ${n === S.patternArea ? "selected" : ""}" data-area="${esc(n)}"><td>${esc(n)}</td><td>${esc(x.cycle_type)}</td>
        <td class="r num">${x.peak_hour}h</td><td class="r num">${x.cleanest_hour}h</td><td class="r num">${fmtNum(x.daily_amplitude, 1)}</td>
        <td class="r num">${pct(x.peak_hour_consistency_pct)}</td><td>${esc(x.cycle_strength)}</td><td class="r">${badge(x.mean)}</td></tr>`).join("")}</tbody></table></div></div>
    <div id="pat-llm" class="mt"></div>`;
  $("#area-select").addEventListener("change", (e) => { S.patternArea = e.target.value; renderPatterns(); });
  el.querySelectorAll("tr[data-area]").forEach((tr) => tr.addEventListener("click", () => { S.patternArea = tr.dataset.area; renderPatterns(); window.scrollTo({ top: 0, behavior: "smooth" }); }));

  const hours = [...Array(24).keys()].map((h) => `${h}h`);
  chart("chart-pat-profile", { ...baseOpt(),
    legend: { ...baseOpt().legend, data: ["Trung bình", "P90 (ngày xấu)"] },
    tooltip: { ...baseOpt().tooltip, valueFormatter: (v) => fmtNum(v, 1) },
    xAxis: { ...baseOpt().xAxis, type: "category", data: hours, boundaryGap: false },
    yAxis: { ...baseOpt().yAxis, type: "value", min: 0 },
    series: [
      { name: "Trung bình", type: "line", data: a.profile_mean, symbolSize: 6, lineStyle: { width: 2, color: cssVar("--series-1") }, itemStyle: { color: cssVar("--series-1") }, markLine: thresholdLines() },
      { name: "P90 (ngày xấu)", type: "line", data: a.profile_p90, symbolSize: 6, lineStyle: { width: 2, color: cssVar("--series-2") }, itemStyle: { color: cssVar("--series-2") } },
    ] });
  const hm = a.heatmap, data = [];
  hm.values.forEach((row, yi) => row.forEach((v, xi) => v !== null && data.push([xi, yi, v])));
  chart("chart-pat-heat", { ...baseOpt(),
    grid: { left: 54, right: 12, top: 10, bottom: 66 },
    tooltip: { trigger: "item", backgroundColor: cssVar("--surface"), borderColor: cssVar("--border"), textStyle: { color: cssVar("--text") },
      formatter: (p) => `${esc(hm.dates[p.value[1]])} · ${p.value[0]}h<br>AQI <b>${fmtNum(p.value[2], 1)}</b> — ${esc(level(p.value[2]).label)}` },
    xAxis: { ...baseOpt().xAxis, type: "category", data: hours, splitArea: { show: false } },
    yAxis: { ...baseOpt().yAxis, type: "category", data: hm.dates.map((d) => d.slice(8, 10) + "/" + d.slice(5, 7)), splitLine: { show: false } },
    visualMap: { type: "piecewise", orient: "horizontal", left: "center", bottom: 0, textStyle: { color: cssVar("--text-2"), fontSize: 10 },
      pieces: AQI_LEVELS.map((l, i) => ({ gt: i ? AQI_LEVELS[i - 1].max : -1, lte: l.max, color: l.color, label: l.label })) },
    series: [{ type: "heatmap", data, itemStyle: { borderColor: cssVar("--surface"), borderWidth: 1 } }] });

  const wk = S.dash.llm_latest && S.dash.llm_latest.weekly_patterns;
  if (wk) report(wk).then((r) => { if (r) $("#pat-llm").innerHTML = `<h2 style="font-size:16px">Diễn giải của AI (hằng tuần)</h2>` + weeklyHTML(r, wk); }).catch(() => {});
  else $("#pat-llm").innerHTML = `<div class="card muted">Diễn giải quy luật bằng AI chạy mỗi tuần (thứ Hai, 08:45) khi đã đủ dữ liệu.</div>`;
}

/* ---------------- Nhật ký AI ---------------- */
function renderLog() {
  const log = S.log || [];
  $("#log-count").textContent = `${log.length} lần chạy`;
  $("#log-table tbody").innerHTML = log.map((e, i) => `
    <tr class="${e.report_url ? "clickable" : ""}" data-i="${i}">
      <td class="num">${fmtTime(parseVN(e.created_at), { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" })}</td>
      <td>${esc(KIND_LABEL[e.kind] || e.kind)}</td>
      <td>${e.status === "ok" ? '<span class="state live">Thành công</span>' : '<span class="state offline">Lỗi</span>'}</td>
      <td>${esc(e.model || "—")}</td><td class="r num">${e.duration_s != null ? fmtNum(e.duration_s, 0) + " s" : "—"}</td>
      <td class="r num">${e.input_tokens != null ? fmtNum(e.input_tokens) + " / " + fmtNum(e.output_tokens) : "—"}</td>
      <td>${e.status === "ok" ? esc(e.headline || "") : `<span class="muted">${esc(e.error || "")}</span>`}</td></tr>`).join("")
    || `<tr><td colspan="7" class="muted">Chưa có lần chạy nào.</td></tr>`;
  $("#log-table tbody").querySelectorAll("tr.clickable").forEach((tr) => tr.addEventListener("click", async () => {
    const e = log[+tr.dataset.i], r = await report(e).catch(() => null);
    if (!r) return toast("Không tải được báo cáo");
    $("#modal-box").innerHTML = `<div class="card-h"><h2>${esc(KIND_LABEL[e.kind] || e.kind)} — ${fmtTime(parseVN(e.created_at))}</h2>
      <button class="icon-btn" id="modal-close">Đóng ✕</button></div>` + (e.kind === "weekly_patterns" ? weeklyHTML(r, e) : dailyHTML(r, e));
    $("#modal").classList.add("open");
    $("#modal-close").addEventListener("click", () => $("#modal").classList.remove("open"));
  }));
}

/* ---------------- Chất lượng dữ liệu ---------------- */
function renderQuality() {
  const q = S.dash.quality || {}, st = S.dash.stations;
  const c = q.status_counts || {};
  $("#quality").innerHTML = `
    <div class="grid kpis">
      <div class="card kpi"><div class="label">Tỷ lệ gọi trạm thành công (24h)</div><div class="value">${q.success_rate_pct != null ? fmtNum(q.success_rate_pct, 1) + "%" : "—"}</div><div class="sub">${fmtNum(q.attempts)} lượt gọi</div></div>
      <div class="card kpi"><div class="label">Số lần crawl (24h)</div><div class="value">${fmtNum(q.n_runs)}</div><div class="sub">mục tiêu: 24 lần/ngày</div></div>
      <div class="card kpi"><div class="label">Bản ghi mới (24h)</div><div class="value">${fmtNum(c.new || 0)}</div><div class="sub">trùng (bỏ qua): ${fmtNum(c.duplicate || 0)}</div></div>
      <div class="card kpi"><div class="label">Bản ghi gắn cờ QC (24h)</div><div class="value">${fmtNum(q.flagged_records_24h || 0)}</div><div class="sub">lỗi: ${fmtNum(c.error || 0)} · cũ: ${fmtNum(c.stale || 0)}</div></div>
    </div>
    <div class="grid two mt">
      <div class="card"><div class="card-h"><h3>Bản ghi mới theo từng lần crawl</h3><span class="muted">24 giờ qua</span></div><div class="chart short" id="chart-runs"></div></div>
      <div class="card"><div class="card-h"><h3>Chuỗi bị loại khỏi phân tích</h3></div>
        ${(q.excluded_series || []).length ? `<table><thead><tr><th>Trạm</th><th>Chất</th><th class="r">% > AQI</th></tr></thead><tbody>${q.excluded_series.map((x) => `<tr><td>${esc(x.station)}</td><td>${esc(x.pollutant)}</td><td class="r">${fmtNum(x.share_gt_aqi_pct, 0)}%</td></tr>`).join("")}</tbody></table>
          <p class="muted small">Giá trị thành phần lớn hơn AQI tổng ở > 20% bản ghi → trạm trả nồng độ thô, không cùng thang AQI. Dữ liệu gốc vẫn được lưu.</p>` : '<div class="muted">Không có.</div>'}</div>
    </div>
    <div class="card mt"><div class="card-h"><h3>Trạng thái các trạm</h3></div><div class="table-wrap"><table>
      <thead><tr><th>Trạm</th><th>Miền</th><th>Trạng thái</th><th class="r">Độ trễ</th><th>Đo lần cuối</th><th>Lỗi gần nhất</th></tr></thead>
      <tbody>${[...st].sort((a, b) => ["offline", "delayed", "live"].indexOf(a.state) - ["offline", "delayed", "live"].indexOf(b.state)).map((s) => `<tr>
        <td>${esc(s.name)}</td><td>${esc(s.region)}</td><td>${stateTag(s.state)}</td><td class="r num">${s.lag_hours != null ? fmtNum(s.lag_hours, 1) + " h" : "—"}</td>
        <td class="num">${fmtTime(parseVN(s.last_measured))}</td><td class="muted small">${esc(s.last_error || "")}</td></tr>`).join("")}</tbody></table></div>
      <p class="muted small">Trực tuyến: trễ ≤ 3 giờ · Trễ: 3–24 giờ · Mất kết nối: > 24 giờ hoặc lỗi ≥ 6 lần liên tiếp.</p></div>`;
  const runs = q.runs || [];
  chart("chart-runs", { ...baseOpt(), legend: { show: false },
    tooltip: { ...baseOpt().tooltip, trigger: "axis", formatter: (ps) => { const r = runs[ps[0].dataIndex]; return `<b>${fmtTime(parseVN(r.t))}</b><br>Bản ghi mới: <b>${r.new}</b><br>Gọi thành công: ${r.ok}/${r.n}`; } },
    xAxis: { ...baseOpt().xAxis, type: "category", data: runs.map((r) => fmtTime(parseVN(r.t), { hour: "2-digit", minute: "2-digit" })) },
    yAxis: { ...baseOpt().yAxis, type: "value", min: 0 },
    series: [{ name: "Bản ghi mới", type: "bar", data: runs.map((r) => r.new), barMaxWidth: 18,
      itemStyle: { color: cssVar("--series-1"), borderRadius: [4, 4, 0, 0] } }] });
}

/* ---------------- điều hướng ---------------- */
function switchView(v) {
  S.view = v;
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.view === v));
  document.querySelectorAll(".view").forEach((s) => s.classList.toggle("active", s.id === `view-${v}`));
  history.replaceState(null, "", `#${v}`);
  requestAnimationFrame(() => { Object.values(S.charts).forEach((c) => c.resize()); if (S.map) S.map.invalidateSize(); });
}
document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => switchView(t.dataset.view)));
$("#station-search").addEventListener("input", (e) => { S.search = e.target.value; renderStations(); });
$("#btn-refresh").addEventListener("click", () => load(true));
$("#btn-theme").addEventListener("click", () => {
  const t = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = t; localStorage.setItem("theme", t);
  if (S.dash) renderAll();
});
$("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") e.currentTarget.classList.remove("open"); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("#modal").classList.remove("open"); });
window.addEventListener("resize", () => Object.values(S.charts).forEach((c) => c.resize()));

const initial = location.hash.slice(1);
if (initial && document.getElementById(`view-${initial}`)) switchView(initial);
load(true);
setInterval(load, REFRESH_MS);
setInterval(renderClock, 30_000);
