// Shared helpers. Everything is built with DOM calls (never innerHTML with data)
// because node names come off the radio and can't be trusted.
"use strict";

function el(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") e.className = v;
    else if (k === "text") e.textContent = v;
    else e.setAttribute(k, v);
  }
  for (const k of kids.flat()) {
    if (k === null || k === undefined || k === false) continue;
    e.append(k instanceof Node ? k : document.createTextNode(String(k)));
  }
  return e;
}

function svgEl(tag, attrs) {
  const e = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v);
  return e;
}

function fmtTime(ts) {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  return d.toLocaleString(undefined, { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });
}

function ago(ts, now) {
  if (!ts) return "never";
  const s = Math.max(0, (now || Date.now() / 1000) - ts);
  if (s < 90) return "just now";
  if (s < 3600) return Math.round(s / 60) + " min ago";
  if (s < 86400 * 2) return Math.round(s / 3600) + " h ago";
  return Math.round(s / 86400) + " days ago";
}

function fmtUptime(s) {
  if (s === null || s === undefined) return "—";
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  return (d ? d + "d " : "") + (d || h ? h + "h " : "") + m + "m";
}

function fmtNum(v, dp) {
  return (v === null || v === undefined || isNaN(v)) ? "—" : Number(v).toFixed(dp);
}

const SENSOR_UNITS = {
  temperature: ["Temperature", "°C", 1], humidity: ["Humidity", "%", 0], barometer: ["Pressure", "hPa", 1],
  voltage: ["Voltage", "V", 2], current: ["Current", "A", 3], illuminance: ["Light", "lux", 0],
  percentage: ["Percent", "%", 0], altitude: ["Altitude", "m", 0], power: ["Power", "W", 2],
};
function sensorLabel(kind) {
  const u = SENSOR_UNITS[kind];
  return u ? u : [kind.charAt(0).toUpperCase() + kind.slice(1), "", 2];
}

// --- Sunrise / sunset (adapted from the SunCalc formulas, accurate to a minute or two)
const Sun = (() => {
  const rad = Math.PI / 180, dayMs = 864e5, J1970 = 2440588, J2000 = 2451545, e = rad * 23.4397, J0 = 0.0009;
  const toDays = ms => ms / dayMs - 0.5 + J1970 - J2000;
  const fromJulian = j => (j + 0.5 - J1970) * dayMs;
  const M = d => rad * (357.5291 + 0.98560028 * d);
  const L = m => m + rad * (1.9148 * Math.sin(m) + 0.02 * Math.sin(2 * m) + 0.0003 * Math.sin(3 * m)) + rad * 102.9372 + Math.PI;
  const dec = l => Math.asin(Math.sin(e) * Math.sin(l));
  const transitJ = (ds, m, l) => J2000 + ds + 0.0053 * Math.sin(m) - 0.0069 * Math.sin(2 * l);
  const approx = (ht, lw, n) => J0 + (ht + lw) / (2 * Math.PI) + n;
  function times(ms, lat, lng) {
    const lw = rad * -lng, phi = rad * lat, d = toDays(ms);
    const n = Math.round(d - J0 - lw / (2 * Math.PI));
    const ds = approx(0, lw, n), m = M(ds), l = L(m), dc = dec(l);
    const noon = transitJ(ds, m, l);
    const w = Math.acos((Math.sin(-0.833 * rad) - Math.sin(phi) * Math.sin(dc)) / (Math.cos(phi) * Math.cos(dc)));
    const set = transitJ(approx(w, lw, n), m, l);
    return { rise: fromJulian(noon - (set - noon)) / 1000, set: fromJulian(set) / 1000 };
  }
  // Night intervals [start, end] (unix seconds) covering t0..t1
  function nights(t0, t1, lat, lng) {
    const out = [];
    for (let t = t0 - 86400; t < t1 + 86400; t += 86400) {
      const a = times(t * 1000, lat, lng), b = times((t + 86400) * 1000, lat, lng);
      if (a.set < t1 && b.rise > t0) out.push([a.set, b.rise]);
    }
    // merge duplicates from day stepping
    return out.filter((n, i) => i === 0 || Math.abs(n[0] - out[i - 1][0]) > 3600);
  }
  return { times, nights };
})();

// Fill any <span class="ts" data-ts="..."> with a local time.
function fillTimes(root) {
  (root || document).querySelectorAll(".ts[data-ts]").forEach(s => {
    s.textContent = fmtTime(Number(s.dataset.ts));
  });
}
document.addEventListener("DOMContentLoaded", () => fillTimes());
