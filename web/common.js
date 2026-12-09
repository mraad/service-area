// Code that the county page (app.js) and the national page (national_app.js) share. No SDK imports: the caller
// passes the SDK classes it has already loaded.

// Dark basemap after ArcGIS sign-in (server env ARCGIS_PORTAL_URL / ARCGIS_CLIENT_ID); OSM until then.
// Returns the server's /config (null when the server has none).
export async function signIn(viewElement, signin, { esriConfig, OAuthInfo, esriId }) {
  try {
    const config = await (await fetch("config")).json();
    const { portalUrl, clientId } = config;
    if (portalUrl && clientId) {
      esriConfig.portalUrl = portalUrl;
      esriId.registerOAuthInfos([new OAuthInfo({ appId: clientId, portalUrl, popup: false })]);
      const sharing = `${portalUrl.replace(/\/$/, "")}/sharing`;
      const useDark = () => { viewElement.basemap = "dark-gray-vector"; signin.hidden = true; };
      esriId.checkSignInStatus(sharing).then(useDark).catch(() => {
        signin.hidden = false;
        signin.onclick = () => esriId.getCredential(sharing).then(useDark);  // redirects to the portal, returns here
      });
    }
    return config;
  } catch (err) {
    console.warn("No ArcGIS sign-in config; staying on OSM", err);
    return null;
  }
}

// GeoJSON Polygon or MultiPolygon (WGS84) -> SDK Polygon.
export function toPolygon(Polygon, geojson) {
  const rings = geojson.type === "Polygon" ? geojson.coordinates
    : geojson.type === "MultiPolygon" ? geojson.coordinates.flat() : [];
  return new Polygon({ rings, spatialReference: { wkid: 4326 } });
}

// Calls solve(map point) while the mouse moves and isHover() is true: at most one call per animation frame.
export function onHover(viewElement, isHover, solve) {
  let rafPoint = null;
  viewElement.addEventListener("arcgisViewPointerMove", (event) => {
    if (!isHover()) return;
    const { x, y } = event.detail;
    if (rafPoint === null) {
      requestAnimationFrame(() => {
        const mp = viewElement.toMap(rafPoint);
        rafPoint = null;
        if (mp) solve(mp);
      });
    }
    rafPoint = { x, y };
  });
}
