"use strict";

const root = document.getElementById("node");
const PK = root.dataset.pk, LAT = Number(root.dataset.lat), LON = Number(root.dataset.lon);
const HAS_SITE = root.dataset.lat !== "" && root.dataset.lon !== "";   // night shading needs a rough location
const ADMIN = root.dataset.admin === "1", MANAGE = root.dataset.manage === "1", CSRF = root.dataset.csrf;
let ROUTE_MODE = "auto";
let RANGE = localStorage.getItem("mt-range") || "24h";
const charts = {};

const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const C = () => ({
  blue: css("--c-blue") || "#3b6fd8", orange: css("--c-orange") || "#e07b28",
  green: css("--c-green") || "#2f9e6b", purple: css("--c-purple") || "#8a5cd1",
  red: css("--c-red") || "#d64545", night: css("--c-night") || "rgba(80,110,220,0.08)",
  grid: css("--c-grid") || "rgba(0,0,0,0.07)", text: css("--c-muted") || "#666",
});

// Insert nulls where polls were missed so lines break instead of bridging gaps.
function withGaps(xs, series, intervalS) {
  const gap = Math.max(intervalS * 2.5, 300);
  const X = [], S = series.map(() => []);
  for (let i = 0; i < xs.length; i++) {
    if (i && xs[i] - xs[i - 1] > gap) {
      X.push(xs[i - 1] + 1);
      S.forEach(s => s.push(null));
    }
    X.push(xs[i]);
    series.forEach((s, j) => S[j].push(s[i]));
  }
  return [X, ...S];
}

function plugins(reboots, routeChanges) {
  return [{
    hooks: {
      drawClear: [u => {
        if (!HAS_SITE) return;
        const ctx = u.ctx, { left, top, width, height } = u.bbox;
        const [x0, x1] = [u.scales.x.min, u.scales.x.max];
        ctx.save();
        ctx.fillStyle = C().night;
        for (const [a, b] of Sun.nights(x0, x1, LAT, LON)) {
          const p0 = Math.max(left, u.valToPos(a, "x", true)), p1 = Math.min(left + width, u.valToPos(b, "x", true));
          if (p1 > p0) ctx.fillRect(p0, top, p1 - p0, height);
        }
        ctx.restore();
      }],
      draw: [u => {
        const ctx = u.ctx, { top, height } = u.bbox;
        if (routeChanges && routeChanges.length) {
          ctx.save();
          ctx.strokeStyle = C().purple; ctx.setLineDash([2 * devicePixelRatio, 3 * devicePixelRatio]);
          ctx.lineWidth = 1.5 * devicePixelRatio;
          for (const t of routeChanges) {
            const x = u.valToPos(t, "x", true);
            ctx.beginPath(); ctx.moveTo(x, top); ctx.lineTo(x, top + height); ctx.stroke();
          }
          ctx.restore();
        }
        if (!reboots || !reboots.length) return;
        ctx.save();
        ctx.strokeStyle = C().red; ctx.setLineDash([5 * devicePixelRatio, 4 * devicePixelRatio]);
        ctx.lineWidth = 1.5 * devicePixelRatio;
        for (const t of reboots) {
          const x = u.valToPos(t, "x", true);
          ctx.beginPath(); ctx.moveTo(x, top); ctx.lineTo(x, top + height); ctx.stroke();
        }
        ctx.restore();
      }],
    },
  }];
}

function makeChart(id, data, series, opts = {}) {
  const host = typeof id === "string" ? document.getElementById(id) : id;
  if (charts[host.id]) { charts[host.id].destroy(); delete charts[host.id]; }
  host.replaceChildren();
  const hasData = data.length > 1 && data.slice(1).some(s => s.some(v => v !== null && v !== undefined));
  if (!hasData) { host.append(el("p", { class: "muted small", text: "No data in this range." })); return; }
  const c = C();
  const axis = { stroke: c.text, grid: { stroke: c.grid }, ticks: { stroke: c.grid } };
  const u = new uPlot({
    width: host.clientWidth || 600,
    height: opts.height || 220,
    plugins: plugins(opts.reboots, opts.routeChanges),
    cursor: { drag: { x: true, y: false } },
    scales: { x: { time: true } },
    axes: [Object.assign({}, axis, { values: (u, splits) => splits.map(v => {
      const d = new Date(v * 1000);
      return (d.getHours() === 0 && d.getMinutes() === 0)
        ? d.toLocaleDateString(undefined, { day: "numeric", month: "short" })
        : d.toLocaleTimeString(undefined, { hour: "numeric", minute: d.getMinutes() ? "2-digit" : undefined });
    }) }), Object.assign({}, axis, { size: 50 })],
    legend: { live: true },
    series: [{}, ...series.map(s => Object.assign({ width: 2, points: { show: true, size: 4 }, spanGaps: false }, s))],
  }, data, host);
  charts[host.id] = u;
}

function statCard(label, value, unit, cls) {
  return el("div", { class: "stat" + (cls ? " " + cls : "") },
    el("div", { class: "stat-label", text: label }),
    el("div", { class: "stat-value" }, value, unit ? el("small", {}, " " + unit) : null));
}

async function load() {
  const r = await fetch(`/api/node/${PK}?range=${RANGE}`, { credentials: "same-origin" });
  if (r.status === 401) { location.href = "/login"; return; }
  const d = await r.json();
  const col = name => d.columns.indexOf(name);
  const get = name => d.rows.map(row => row[col(name)]);
  const xs = get("ts");
  const iv = (d.node.interval || 30) * 60;
  const c = C();

  document.getElementById("interval").textContent = d.node.monitored
    ? (d.node.state === "paused" ? "polling paused" : `polled every ${d.node.interval} min`)
    : "not polled (adverts only)";

  // reboots = uptime went down
  const up = get("uptime_s"), reboots = [];
  for (let i = 1; i < up.length; i++) if (up[i] != null && up[i - 1] != null && up[i] < up[i - 1]) reboots.push(xs[i]);

  // route changes = the path used for the reading differs from the previous one
  const rt = get("route"), rp = get("path_hex"), routeChanges = [];
  let prevKey = null;
  for (let i = 0; i < xs.length; i++) {
    if (rt[i] == null) continue;
    const k = rt[i] + ":" + (rp[i] ?? "");
    if (prevKey !== null && k !== prevKey) routeChanges.push(xs[i]);
    prevKey = k;
  }

  // ---- stat cards
  const bat = get("bat_v").filter(v => v != null);
  const lastRow = d.rows[d.rows.length - 1];
  const cards = [
    statCard("Latest", bat.length ? fmtNum(bat[bat.length - 1], 3) : "—", "V"),
    statCard("Min (range)", bat.length ? fmtNum(Math.min(...bat), 3) : "—", "V"),
    statCard("Max (range)", bat.length ? fmtNum(Math.max(...bat), 3) : "—", "V"),
    el("div", { class: "stat" }, el("div", { class: "stat-label", text: "Readings / missed" }),
      el("div", { class: "stat-value" }, String(d.readings), el("small", {}, " / "),
        el("span", { class: d.missed ? "missed" : "", text: String(d.missed) }))),
    statCard("Uptime", lastRow ? fmtUptime(lastRow[col("uptime_s")]) : "—"),
  ];
  for (const [key, pts] of Object.entries(d.sensors)) {
    const [kind] = key.split("|");
    if (key === "voltage|1") continue;  // channel 1 voltage = battery, already shown
    const [label, unit, dp] = sensorLabel(kind);
    cards.push(statCard(label, fmtNum(pts[pts.length - 1][1], dp), unit));
  }
  cards.push(statCard("Last heard", ago(Math.max(d.node.last_heard || 0, lastRow ? lastRow[0] : 0), d.now)));
  document.getElementById("stats").replaceChildren(...cards);

  // ---- charts
  makeChart("ch-bat", withGaps(xs, [get("bat_v")], iv),
    [{ label: "Battery (V)", stroke: c.blue, value: (u, v) => v == null ? "—" : v.toFixed(3) }], { reboots, routeChanges });

  if (d.rows.length) {
    makeChart("ch-snr", withGaps(xs, [get("snr_pc"), get("snr_rpt")], iv), [
      { label: "last hop → this radio", stroke: c.blue }, { label: "node's last packet heard", stroke: c.orange }],
      { reboots, routeChanges });
  } else {
    const ax = d.adverts.map(a => a[0]);
    makeChart("ch-snr", [ax, d.adverts.map(a => a[1])], [{ label: "advert SNR at radio", stroke: c.blue }]);
  }

  makeChart("ch-noise", withGaps(xs, [get("noise_floor"), get("rssi_pc"), get("rssi_rpt")], iv), [
    { label: "noise floor", stroke: c.purple }, { label: "RSSI at radio", stroke: c.blue },
    { label: "RSSI at repeater", stroke: c.orange }], { reboots });

  const delta = arr => arr.map((v, i) => (i && v != null && arr[i - 1] != null && v >= arr[i - 1]) ? v - arr[i - 1] : null);
  makeChart("ch-pkts", withGaps(xs, [delta(get("nb_recv")), delta(get("nb_sent"))], iv), [
    { label: "received", stroke: c.green }, { label: "sent", stroke: c.orange }], { reboots, height: 180 });

  // sensor charts (temperature etc.), one card per sensor
  const box = document.getElementById("sensor-charts");
  const wanted = Object.keys(d.sensors).filter(k => k !== "voltage|1");
  for (const id of Object.keys(charts)) if (id.startsWith("ch-s-")) { charts[id].destroy(); delete charts[id]; }
  box.replaceChildren();
  for (const key of wanted) {
    const [kind, ch] = key.split("|");
    const [label, unit] = sensorLabel(kind);
    const id = "ch-s-" + kind + "_" + ch;
    const host = el("div", { id, class: "chart" });
    box.append(el("div", { class: "card chart-card" }, el("h3", { text: `${label}${unit ? " (" + unit + ")" : ""} · channel ${ch}` }), host));
    const pts = d.sensors[key];
    makeChart(host, withGaps(pts.map(p => p[0]), [pts.map(p => p[1])], iv), [{ label, stroke: c.red }], { reboots });
  }

  // ---- tables
  const tbl = document.getElementById("table");
  const show = ["ts", "bat_v", "uptime_s", "snr_pc", "snr_rpt", "rssi_pc", "rssi_rpt", "noise_floor", "nb_recv", "nb_sent", "airtime_s"];
  const heads = { ts: "Time", bat_v: "Battery V", uptime_s: "Uptime", snr_pc: "SNR radio", snr_rpt: "SNR rpt",
    rssi_pc: "RSSI radio", rssi_rpt: "RSSI rpt", noise_floor: "Noise", nb_recv: "Rx pkts", nb_sent: "Tx pkts", airtime_s: "Airtime s" };
  tbl.replaceChildren(el("tr", {}, show.map(h => el("th", { text: heads[h] }))),
    ...d.rows.slice().reverse().slice(0, 500).map(row => el("tr", {}, show.map(h => {
      const v = row[col(h)];
      return el("td", { text: h === "ts" ? fmtTime(v) : h === "uptime_s" ? fmtUptime(v) : (v ?? "—") });
    }))));
  const pt = document.getElementById("polls");
  pt.replaceChildren(el("tr", {}, ["Time", "Attempt", "Route", "Result"].map(h => el("th", { text: h }))),
    ...d.polls.map(p => el("tr", { class: p.ok ? "" : "fail" },
      el("td", { text: fmtTime(p.ts) }), el("td", { text: String(p.attempt) }),
      el("td", { class: "route-cell", text: p.route_label || "—" }),
      el("td", { text: p.ok ? "ok" : (p.error || "failed") + (p.final ? " (gave up until next cycle)" : "") }))));

  ROUTE_MODE = (d.routing || {}).mode || "auto";
  renderRoutes(d.routes || []);

  document.getElementById("updated").textContent = "Updated " + new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

function hopChain(r) {
  if (r.path === null) return el("span", { class: "muted", text: "Flood, no reply (no route learnt)" });
  const parts = [el("span", { class: "muted", text: "This radio" })];
  for (const h of r.hops) {
    parts.push(" → ");
    parts.push(el("b", { title: h.hex + (h.ambiguous ? " (code shared by more than one repeater)" : "") },
      (h.name || h.hex) + (h.name ? "" : "")));
  }
  parts.push(" → ", el("span", { class: "muted", text: "node" }));
  return el("span", { class: "route-chain" }, ...parts);
}

function renderRoutes(routes) {
  const t = document.getElementById("routes");
  if (!routes.length) {
    t.replaceChildren(el("tr", {}, el("td", { class: "muted", text: "No routed polls in this range yet." })));
    return;
  }
  const head = ["Route", "Type", "Hops", "Share", "Success", "SNR radio / rpt", "Last"];
  if (MANAGE) head.push("");
  t.replaceChildren(el("tr", {}, head.map(h => el("th", { text: h }))),
    ...routes.map(r => {
      const bar = el("div", { class: "bar" }, el("span", { class: "bar-fill" }), el("em", { text: r.share + "%" }));
      bar.firstChild.style.width = r.share + "%";
      const cells = [
        el("td", {}, hopChain(r)),
        el("td", {}, el("span", { class: "pill" + (r.kind === "static" ? " ok" : ""), text: r.kind })),
        el("td", { text: r.hop_count === null ? "—" : String(r.hop_count) }),
        el("td", {}, bar),
        el("td", { class: r.success < 50 ? "warn-text" : "", text: `${r.success}% (${r.ok}/${r.tries})` }),
        el("td", { text: `${r.snr_pc ?? "—"} / ${r.snr_rpt ?? "—"}` }),
        el("td", { text: ago(r.last) }),
      ];
      if (MANAGE) {
        const btn = (target, label, title) => el("form", { method: "post", action: `/admin/node/${PK}/route`, class: "inline" },
          el("input", { type: "hidden", name: "csrf", value: CSRF }),
          el("input", { type: "hidden", name: "use_path", value: r.path }),
          el("input", { type: "hidden", name: "size", value: String(r.size || 1) }),
          el("input", { type: "hidden", name: "target", value: target }),
          el("button", { class: "small", title }, label));
        cells.push(el("td", { class: "route-btns" }, r.path === null ? null : [
          btn("primary", "Use this path", "Always send polls along exactly this route"),
          ROUTE_MODE === "static" ? btn("backup", "Use as backup", "Try this route when the primary gets no reply") : null]));
      }
      return el("tr", {}, cells);
    }));
}

function setRange(r) {
  RANGE = r;
  try { localStorage.setItem("mt-range", r); } catch (e) {}
  document.querySelectorAll("#ranges button").forEach(b => b.classList.toggle("active", b.dataset.r === r));
  load();
}
document.querySelectorAll("#ranges button").forEach(b => b.addEventListener("click", () => setRange(b.dataset.r)));
window.addEventListener("resize", () => {
  for (const [id, u] of Object.entries(charts)) {
    const host = document.getElementById(id);
    if (host) u.setSize({ width: host.clientWidth, height: u.height });
  }
});
setRange(RANGE);
setInterval(load, 60000);
