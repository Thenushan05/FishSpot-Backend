"""Depth lookup service.

This module queries an online bathymetry/elevation service
(`OpenTopoData` with the GEBCO dataset) to resolve elevations for a
list of points and converts elevations to bathymetric depth for ocean
points. No local depth files are used.

Exposed functions:
- `get_depth(lat, lon)` -> dict
- `get_depths(lats, lons)` -> list[dict]

Returned dict format (per-point):
  { 'value': float|None, 'var': str, 'lat': float, 'lon': float, 'elevation': float|None }

`value` is the bathymetric depth in metres (positive for ocean depth,
0.0 for land or coastline)."""

from typing import Tuple, Optional, List
import sys
import requests

# Ensure stdout/stderr can handle Unicode (emojis) on Windows consoles.
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# OpenTopoData GEBCO endpoint (no auth, free but rate-limited)
# Public API dataset name is "gebco2020" (global bathymetry + elevation).
OPENTOPODATA_URL = "https://api.opentopodata.org/v1/gebco2020"


def _parse_opentopo_result_item(item: dict) -> dict:
    # OpenTopoData returns 'elevation' in metres (positive above sea level,
    # negative for underwater). Convert to depth (positive metres) for ocean.
    elev = item.get("elevation")
    lat = item.get("latitude") or item.get("lat")
    lon = item.get("longitude") or item.get("lon") or item.get("lng")
    loc = item.get("location")
    if isinstance(loc, dict):
        lat = lat if lat is not None else (loc.get("lat") or loc.get("latitude"))
        lon = lon if lon is not None else (loc.get("lon") or loc.get("lng") or loc.get("longitude"))
    try:
        if elev is None:
            return {"value": None, "var": "gebco_opentopodata", "lat": lat, "lon": lon, "elevation": None}
        elev = float(elev)
        if elev >= 0:
            depth = 0.0
        else:
            depth = -elev
        return {"value": depth, "var": "gebco_opentopodata", "lat": lat, "lon": lon, "elevation": elev}
    except Exception:
        return {"value": None, "var": "gebco_opentopodata", "lat": lat, "lon": lon, "elevation": None}


def _query_opentopodata_batch(locations: List[Tuple[float, float]], timeout: int = 10) -> Optional[List[dict]]:
    """Query OpenTopoData with a list of (lat, lon) tuples.

    Returns a list of parsed result dicts on success or None on failure.
    """
    if not locations:
        return []
    # Build locations parameter: lat,lon|lat2,lon2
    loc_str = "|".join(f"{lat},{lon}" for lat, lon in locations)
    print(f"   🌊 [DEPTH] Fetching GEBCO bathymetry for {len(locations)} point(s) via OpenTopoData...", flush=True)
    try:
        r = requests.get(
            OPENTOPODATA_URL,
            params={"locations": loc_str},
            headers={"User-Agent": "FishSpot/1.0", "Accept": "application/json"},
            timeout=timeout,
        )
        r.raise_for_status()
        payload = r.json()
        status = str(payload.get("status", "")).upper()
        if status and status != "OK":
            msg = f"   ❌ [DEPTH] OpenTopoData API error: {status}"
            print(msg, flush=True)
            return None
        results = payload.get("results") or []
        if not results:
            msg = f"   ❌ [DEPTH] OpenTopoData returned no results"
            print(msg, flush=True)
            return None
        parsed = [_parse_opentopo_result_item(it) for it in results]
        # If API returned fewer results than requested, pad with None entries
        if len(parsed) < len(locations):
            parsed.extend(
                {"value": None, "var": "gebco_opentopodata", "lat": lat, "lon": lon, "elevation": None}
                for lat, lon in locations[len(parsed):]
            )
        # Log successful fetch
        ocean_count = sum(1 for p in parsed if p.get("value") and p.get("value") > 0)
        land_count = sum(1 for p in parsed if p.get("value") == 0)
        msg = f"   ✅ [DEPTH] GEBCO: {ocean_count} ocean ({ocean_count * 100 // len(parsed) if parsed else 0}%), {land_count} land, {len(parsed)} total"
        print(msg, flush=True)
        return parsed
    except Exception as e:
        msg = f"   ❌ [DEPTH] OpenTopoData fetch failed: {e}"
        print(msg, flush=True)
        return None


def get_depth(lat: float, lon: float) -> dict:
    """Return depth (metres) for a single point.

    Uses the OpenTopoData GEBCO API. Returns None value if the online
    request fails or the service is unavailable.
    """
    msg = f"   📍 [DEPTH] Checking depth for ({lat:.4f}, {lon:.4f})..."
    print(msg, flush=True)
    res = _query_opentopodata_batch([(lat, lon)])
    if res is not None and len(res) > 0:
        result = res[0]
        depth = result.get("value")
        elev = result.get("elevation")
        if depth is None:
            msg = f"   ⚠️  [DEPTH] No data returned for ({lat:.4f}, {lon:.4f})"
            print(msg, flush=True)
        elif depth == 0:
            msg = f"   🏝️  [DEPTH] Land detected at ({lat:.4f}, {lon:.4f}): {elev:.0f}m above sea level"
            print(msg, flush=True)
        else:
            msg = f"   🌊 [DEPTH] Ocean depth: {depth:.1f}m at ({lat:.4f}, {lon:.4f})"
            print(msg, flush=True)
        return result
    msg = f"   ❌ [DEPTH] Failed to fetch depth for ({lat:.4f}, {lon:.4f})"
    print(msg, flush=True)
    return {"value": None, "var": "opentopodata_unavailable", "lat": lat, "lon": lon, "elevation": None}


def get_depths(lats, lons):
    """Resolve depths for lists/arrays of lat/lon.

    Attempts batched OpenTopoData queries (chunked). If the online
    request fails, returns None values for those points.
    """
    coords = list(zip(lats, lons))
    msg = f"📍 [DEPTH] Fetching depths for {len(coords)} point(s)..."
    print(msg, flush=True)
    # chunk to avoid too-long URL param; keep chunks modest (e.g. 40)
    CHUNK = 40
    results = []
    for i in range(0, len(coords), CHUNK):
        batch = coords[i : i + CHUNK]
        parsed = _query_opentopodata_batch(batch)
        if parsed is None:
            results.extend(
                {"value": None, "var": "opentopodata_unavailable", "lat": lat, "lon": lon, "elevation": None}
                for lat, lon in batch
            )
            continue
        results.extend(parsed)

    return results
