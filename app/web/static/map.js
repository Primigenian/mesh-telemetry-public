"use strict";

const md = document.getElementById("mapdata");
const HAS_SITE = md.dataset.lat !== "" && md.dataset.lon !== "";
const HOME = HAS_SITE ? [Number(md.dataset.lat), Number(md.dataset.lon)] : [0, 0];
let RANGE = "7d";
try { RANGE = localStorage.getItem("mt-map-range") || "7d"; } catch (e) {}

const map = L.map("map", { zoomControl: true }).setView(HOME, HAS_SITE ? 10 : 2);
L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 17,
  attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
}).addTo(map);
const layer = L.layerGroup().addTo(map);
let fitted = false;

const TYPE_COLOUR = { me: "#2f9e6b", repeater: "#e07b28", room: "#8a5cd1", companion: "#3b6fd8", sensor: "#d64545", unknown: "#9aa1ab" };

function ageClass(last, now) {
  const a = now - (last || 0);
  if (a < 3600) return ["#2f9e6b", "1h"];
  if (a < 86400) return ["#3b6fd8", "1d"];
  if (a < 7 * 86400) return ["#7d8fb3", "7d"];
  return ["#b8bec8", "old"];
}

function edgePopup(e, byId, now) {
  const A = byId[e.a], B = byId[e.b];
  const rows = [
    ["Packets", `${e.n} total`],
    [`${A.name} → ${B.name}`, String(e.ab)],
    [`${B.name} → ${A.name}`, String(e.ba)],
    ["First seen", fmtTime(e.first)],
    ["Last seen", ago(e.last, now)],
  ];
  if (e.snr !== null) rows.push(["Into this radio", `SNR ${e.snr} dB · RSSI ${e.rssi} dBm (average)`]);
  rows.push(["Codes", e.codes.join(", ") || "—"]);
  return el("div", { class: "map-pop" },
    el("b", { text: `${A.name} ↔ ${B.name}` }),
    el("table", {}, rows.map(([k, v]) => el("tr", {}, el("td", { class: "muted", text: k }), el("td", { text: v })))),
    e.ambiguous ? el("p", { class: "warn-text small", text: "One end is a repeater code shared by more than one repeater, so this link is uncertain." }) : null);
}

function nodePopup(n, links) {
  const parts = [el("b", { text: n.name }), el("div", { class: "muted small", text: n.type + " · " + n.packets + " packets through it" })];
  if (n.candidates && n.candidates.length) parts.push(el("div", { class: "small", text: "Could be: " + n.candidates.join(", ") }));
  if (n.id !== "me" && !n.id.startsWith("?")) parts.push(el("a", { href: "/node/" + n.id }, "Open node page"));
  parts.push(el("div", { class: "small muted", text: links + " link" + (links === 1 ? "" : "s") }));
  return el("div", { class: "map-pop" }, ...parts);
}

async function load() {
  const r = await fetch("/api/map?range=" + RANGE, { credentials: "same-origin" });
  if (r.status === 401) { location.href = "/login"; return; }
  const d = await r.json();
  const byId = Object.fromEntries(d.nodes.map(n => [n.id, n]));
  const placed = n => n && n.lat !== null && n.lon !== null && !(n.lat === 0 && n.lon === 0);
  layer.clearLayers();
  document.getElementById("heard").textContent =
    d.heard_1h === undefined || d.heard_1h === null ? "" : `Packets heard in the last hour: ${d.heard_1h}.`;

  const linkCount = {};
  for (const e of d.edges) { linkCount[e.a] = (linkCount[e.a] || 0) + 1; linkCount[e.b] = (linkCount[e.b] || 0) + 1; }

  const bounds = [];
  const edges = d.edges.slice().sort((x, y) => x.n - y.n);
  for (const e of edges) {
    const A = byId[e.a], B = byId[e.b];
    if (!placed(A) || !placed(B)) continue;
    const [colour] = e.ambiguous ? ["#c9a227"] : ageClass(e.last, d.now);
    const w = Math.min(9, 1.5 + Math.log2(1 + e.n) * 0.9);
    L.polyline([[A.lat, A.lon], [B.lat, B.lon]], {
      color: colour, weight: w, opacity: 0.85, dashArray: e.ambiguous ? "6 6" : null,
    }).bindPopup(edgePopup(e, byId, d.now)).addTo(layer);
  }
  const unplaced = [];
  for (const n of d.nodes) {
    if (!placed(n)) { unplaced.push(n); continue; }
    bounds.push([n.lat, n.lon]);
    L.circleMarker([n.lat, n.lon], {
      radius: n.id === "me" ? 8 : Math.min(11, 4 + Math.log2(1 + n.packets) * 0.7),
      color: "#fff", weight: 1.5, fillColor: TYPE_COLOUR[n.type] || TYPE_COLOUR.unknown, fillOpacity: 0.95,
    }).bindTooltip(n.name).bindPopup(nodePopup(n, linkCount[n.id] || 0)).addTo(layer);
  }
  if (!fitted && bounds.length > (HAS_SITE ? 1 : 0)) { map.fitBounds(bounds, { padding: [30, 30], maxZoom: 12 }); fitted = true; }

  // link table, busiest first
  const t = document.getElementById("linktable");
  const rows = d.edges.slice().sort((x, y) => y.n - x.n).slice(0, 200);
  t.replaceChildren(el("tr", {}, ["Link", "Packets", "Each way", "SNR into radio", "Last seen", ""].map(h => el("th", { text: h }))),
    ...(rows.length ? rows.map(e => {
      const A = byId[e.a], B = byId[e.b];
      return el("tr", {},
        el("td", {}, el("b", { text: A.name }), " ↔ ", el("b", { text: B.name })),
        el("td", { text: String(e.n) }),
        el("td", { class: "muted", text: `${e.ab} / ${e.ba}` }),
        el("td", { text: e.snr === null ? "—" : `${e.snr} dB` }),
        el("td", { text: ago(e.last, d.now) }),
        el("td", { class: "small" }, e.ambiguous ? el("span", { class: "pill warn", text: "uncertain" }) : null,
          !placed(A) || !placed(B) ? el("span", { class: "pill", text: "not on map" }) : null));
    }) : [el("tr", {}, el("td", { class: "muted", text: "No links heard in this range yet. Give it time to listen." }))]));

  const u = document.getElementById("unplaced");
  u.replaceChildren(...(unplaced.length ? unplaced.sort((x, y) => y.packets - x.packets).map(n =>
    el("div", { class: "unplaced" },
      el("b", { text: n.name }), " ",
      el("span", { class: "muted small", text: `${n.type} · ${n.packets} packets · ${linkCount[n.id] || 0} link${(linkCount[n.id] || 0) === 1 ? "" : "s"}` }),
      n.candidates && n.candidates.length ? el("span", { class: "small", text: " · could be " + n.candidates.join(", ") } ) : null))
    : [el("p", { class: "muted small", text: "Everything heard has a location." })]));
}

function setRange(r) {
  RANGE = r;
  try { localStorage.setItem("mt-map-range", r); } catch (e) {}
  document.querySelectorAll("#ranges button").forEach(b => b.classList.toggle("active", b.dataset.r === r));
  load();
}
document.querySelectorAll("#ranges button").forEach(b => b.addEventListener("click", () => setRange(b.dataset.r)));
setRange(RANGE);
setInterval(load, 120000);
