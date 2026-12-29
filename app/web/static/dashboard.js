"use strict";

function sparkline(points) {
  const W = 220, H = 44, P = 3;
  const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, class: "spark", preserveAspectRatio: "none" });
  if (points.length < 2) return svg;
  const xs = points.map(p => p[0]), ys = points.map(p => p[1]);
  const x0 = Math.min(...xs), x1 = Math.max(...xs);
  let y0 = Math.min(...ys), y1 = Math.max(...ys);
  if (y1 - y0 < 0.05) { const mid = (y0 + y1) / 2; y0 = mid - 0.025; y1 = mid + 0.025; }
  const px = x => P + (W - 2 * P) * (x - x0) / Math.max(1, x1 - x0);
  const py = y => H - P - (H - 2 * P) * (y - y0) / (y1 - y0);
  const d = points.map((p, i) => (i ? "L" : "M") + px(p[0]).toFixed(1) + " " + py(p[1]).toFixed(1)).join(" ");
  svg.append(svgEl("path", { d: d + ` L${px(x1)} ${H} L${px(x0)} ${H} Z`, class: "spark-fill" }));
  svg.append(svgEl("path", { d, class: "spark-line" }));
  return svg;
}

function statusOf(t) {
  if (t.state === "paused") return ["bad", "Paused"];
  if (t.state === "not monitored") return ["idle", "Not polled"];
  if (t.retrying) return ["warn", "Retrying"];
  if (t.missed_last) return ["warn", "Missed last poll"];
  if (!t.last) return ["idle", "Waiting for first poll"];
  return ["ok", "OK"];
}

function tile(t, now, admin) {
  const [cls, label] = statusOf(t);
  const temp = t.sensors.find(s => s.kind === "temperature");
  const a = el("a", { class: "tile tile-" + cls, href: "/node/" + t.pubkey },
    el("div", { class: "tile-head" },
      el("span", { class: "dot " + cls, title: label }),
      el("span", { class: "tile-name", text: t.name }),
      t.clock_warn ? el("span", { class: "pill warn", text: "clock off" }) : null,
      t.manage ? el("span", { class: "pill ok", text: "you manage" }) : null,
      t.route_mode && t.route_mode !== "auto" ? el("span", { class: "pill ok", text: t.route_mode === "static" ? "static path" : "flood" }) : null,
      el("span", { class: "pill", text: t.type })),
    el("div", { class: "tile-main" },
      el("div", { class: "big" }, t.last && t.last.bat_v != null ? fmtNum(t.last.bat_v, 3) : "—", el("small", {}, " V")),
      temp ? el("div", { class: "big secondary" }, fmtNum(temp.value, 1), el("small", {}, " °C")) : null),
    el("div", { class: "tile-stats" },
      el("span", {}, "SNR ", el("b", {}, t.last ? fmtNum(t.last.snr_pc, 1) : "—"), " / ",
         el("b", {}, t.last ? fmtNum(t.last.snr_rpt, 1) : "—"), " dB"),
      el("span", {}, "Up ", el("b", {}, t.last ? fmtUptime(t.last.uptime_s) : "—"))),
    sparkline(t.spark),
    el("div", { class: "tile-foot" },
      t.state === "paused"
        ? el("span", { class: "warn-text", text: t.paused_reason || "Paused" })
        : el("span", {}, label + " · polled " + ago(t.last_success, now)),
      admin && t.heard_again ? el("span", { class: "pill ok", text: "heard again" }) : null));
  return a;
}

function nearbyTile(n, now) {
  return el("div", { class: "tile small-tile" },
    el("div", { class: "tile-head" },
      el("span", { class: "tile-name", text: n.name || n.pubkey.slice(0, 8) }),
      el("span", { class: "pill", text: n.type })),
    el("div", { class: "tile-stats" },
      el("span", {}, "Heard ", el("b", {}, ago(n.last_heard, now))),
      el("span", {}, "SNR ", el("b", {}, fmtNum(n.last_snr, 1))),
      n.last_path_len != null ? el("span", {}, el("b", {}, n.last_path_len), " hops") : null),
    el("div", { class: "tile-foot" },
      el("a", { href: "/node/" + n.pubkey }, "History"),
      el("a", { href: "/admin?add=" + n.pubkey + "#add", class: "button small" }, "Monitor")));
}

async function load() {
  const box = document.getElementById("tiles");
  const admin = box.dataset.admin === "1";
  let data;
  try {
    const r = await fetch("/api/tiles", { credentials: "same-origin" });
    if (r.status === 401) { location.href = "/login"; return; }
    data = await r.json();
  } catch (e) { return; }
  box.replaceChildren(...(data.tiles.length ? data.tiles.map(t => tile(t, data.now, admin))
    : [el("p", { class: "muted" }, admin ? "Nothing monitored yet. Add nodes from Heard nearby or Admin." : "No nodes shared.")]));
  if (admin) {
    const nb = document.getElementById("nearby");
    nb.replaceChildren(...(data.nearby.length ? data.nearby.map(n => nearbyTile(n, data.now))
      : [el("p", { class: "muted" }, "Nothing heard yet.")]));
    const c = data.collector || {};
    const strip = document.getElementById("collector");
    const fresh = c.ts && (data.now - c.ts) < 60;
    strip.replaceChildren(
      el("span", { class: "dot " + (fresh && c.connected ? "ok" : "bad") }),
      !fresh ? "Collector not running"
        : c.connected ? `Radio: ${c.radio_name || "connected"} · ${c.contacts ?? "?"} contacts`
        : "Radio not connected" + (c.error ? ": " + c.error : ""));
  }
  document.getElementById("updated").textContent = "Updated " + new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

load();
setInterval(load, 60000);
