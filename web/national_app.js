// National service area: click (or hover) anywhere in the lower 48 states. The server (cuda/server_smp.py) keeps
// the whole street graph on the GPU and makes the polygon from cached tiles. The panel shows the server time
// of each stage and the time the browser waited.
import { onHover, signIn, toPolygon as geojsonPolygon } from "./common.js";

const [esriConfig, OAuthInfo, esriId, Graphic, GraphicsLayer, Polygon, Point, webMercatorUtils] = await $arcgis.import([
  "@arcgis/core/config.js",
  "@arcgis/core/identity/OAuthInfo.js",
  "@arcgis/core/identity/IdentityManager.js",
  "@arcgis/core/Graphic.js",
  "@arcgis/core/layers/GraphicsLayer.js",
  "@arcgis/core/geometry/Polygon.js",
  "@arcgis/core/geometry/Point.js",
  "@arcgis/core/geometry/support/webMercatorUtils.js",
]);

const viewElement = document.querySelector("arcgis-map");
const hud = document.getElementById("hud");
await viewElement.viewOnReady();

const config = await signIn(viewElement, document.getElementById("signin"), { esriConfig, OAuthInfo, esriId });
if (config?.national) {
  const n = config.national;
  document.getElementById("net").textContent =
    `${n.streets.toLocaleString()} streets, ${n.nodes.toLocaleString()} junctions\n${n.states - 1} states and DC, on one GPU`;
}

const areaLayer = new GraphicsLayer();
const area = new Graphic({ symbol: { type: "simple-fill", color: [0, 110, 200, 0.25], outline: { color: [0, 80, 160, 0.9], width: 1.5 } } });
const start = new Graphic({ symbol: { type: "simple-marker", size: 7, color: [235, 104, 52, 1], outline: { color: [255, 255, 255, 1], width: 1 } } });
areaLayer.addMany([area, start]);
viewElement.map.add(areaLayer);

const minutes = () => document.querySelector("input[name=min]:checked").value;
const mode = () => document.querySelector("input[name=mode]:checked").value;

const toPolygon = (geojson) => geojsonPolygon(Polygon, geojson);

// One request in flight; the newest pending point is sent as soon as it returns (latest wins).
let inFlight = null;
let pending = null;
let lastPoint = null;

async function solve(point) {
  lastPoint = point;
  if (inFlight) {
    pending = point;
    return;
  }
  const ctrl = new AbortController();
  inFlight = ctrl;
  try {
    const t0 = performance.now();
    const res = await fetch(`sa?lon=${point.longitude.toFixed(6)}&lat=${point.latitude.toFixed(6)}&minutes=${minutes()}`, { signal: ctrl.signal });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const f = await res.json();
    if (inFlight !== ctrl) return;
    const p = f.properties;
    area.geometry = toPolygon(f.geometry);
    start.geometry = point;
    hud.textContent = p.streets === undefined ? `No street within 5 km (${(p.snap_m / 1000).toFixed(1)} km).`
      : `${p.streets.toLocaleString()} streets reached\nsolve (GPU) ${p.solve_ms.toFixed(1)} ms\npolygon ${p.polygon_ms.toFixed(1)} ms`
        + ` (${p.tiles} tiles, ${p.cold} new, ${p.fast} fast)\nserver total ${p.total_ms.toFixed(1)} ms\nbrowser wait ${(performance.now() - t0).toFixed(0)} ms`;
  } catch (err) {
    if (inFlight === ctrl && err.name !== "AbortError") { area.geometry = null; hud.textContent = `Error: ${err.message}`; }  // no stale polygon
  } finally {
    if (inFlight === ctrl) {
      inFlight = null;
      if (pending) {
        const next = pending;
        pending = null;
        solve(next);
      }
    }
  }
}

onHover(viewElement, () => mode() === "hover", solve);

viewElement.addEventListener("arcgisViewClick", (event) => {
  if (mode() === "click") solve(event.detail.mapPoint);
});

// A minutes change re-solves the last point at once instead of waiting for a stale answer.
document.getElementById("minutes").addEventListener("change", () => {
  inFlight?.abort();
  inFlight = null;
  pending = null;
  if (lastPoint) solve(lastPoint);
});

// Deep link: ?minutes=10&mode=hover&at=-83.0,39.96&zoom=12
const params = new URLSearchParams(location.search);
for (const name of ["min", "mode"]) {
  const value = params.get(name === "min" ? "minutes" : name);
  const input = value && document.querySelector(`input[name=${name}][value="${CSS.escape(value)}"]`);
  if (input) input.checked = true;
}
const [longitude, latitude] = (params.get("at") ?? "").split(",").map((v) => parseFloat(v));  // "" -> NaN, not 0
if (Number.isFinite(longitude) && Math.abs(longitude) <= 180 && Number.isFinite(latitude) && Math.abs(latitude) <= 90) {
  await viewElement.goTo({ center: [longitude, latitude], zoom: Number(params.get("zoom")) || 12 }, { animate: false });
  solve(webMercatorUtils.geographicToWebMercator(new Point({ longitude, latitude })));
}
