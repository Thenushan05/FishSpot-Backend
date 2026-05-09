"""Depth lookup service.

By default this module queries an online bathymetry/elevation service
(`OpenTopoData` with the GEBCO dataset) to resolve elevations for a
list of points and converts elevations to bathymetric depth for ocean
points. If the online query fails the implementation falls back to the
local GEBCO NetCDF file (keeps backward compatibility).

Exposed functions:
- `get_depth(lat, lon)` -> dict
- `get_depths(lats, lons)` -> list[dict]

Returned dict format (per-point):
  { 'value': float|None, 'var': str, 'lat': float, 'lon': float }

`value` is the bathymetric depth in metres (positive for ocean depth,
0.0 for land or coastline)."""

from pathlib import Path
from typing import Tuple, Any, Optional, List
import math
import json
import requests

try:
    import numpy as np
    import xarray as xr
except Exception:
    # Lazy imports are handled when falling back to NetCDF
    np = None
    xr = None

DATA_PATH = Path(__file__).resolve().parents[2] / "data" / "depth" / "GEBCO_2025_sub_ice.nc"

# OpenTopoData GEBCO endpoint (no auth, free but rate-limited)
OPENTOPODATA_URL = "https://api.opentopodata.org/v1/gebco"


def _parse_opentopo_result_item(item: dict) -> dict:
    # OpenTopoData returns 'elevation' in metres (positive above sea level,
    # negative for underwater). Convert to depth (positive metres) for ocean.
    elev = item.get("elevation")
    lat = item.get("latitude")
    lon = item.get("longitude")
    try:
        if elev is None:
            return {"value": None, "var": "gebco_opentopodata", "lat": lat, "lon": lon}
        elev = float(elev)
        if elev >= 0:
            depth = 0.0
        else:
            depth = -elev
        return {"value": depth, "var": "gebco_opentopodata", "lat": lat, "lon": lon}
    except Exception:
        return {"value": None, "var": "gebco_opentopodata", "lat": lat, "lon": lon}


def _query_opentopodata_batch(locations: List[Tuple[float, float]], timeout: int = 10) -> Optional[List[dict]]:
    """Query OpenTopoData with a list of (lat, lon) tuples.

    Returns a list of parsed result dicts on success or None on failure.
    """
    if not locations:
        return []
    # Build locations parameter: lat,lon|lat2,lon2
    loc_str = "|".join(f"{lat},{lon}" for lat, lon in locations)
    try:
        r = requests.get(OPENTOPODATA_URL, params={"locations": loc_str}, timeout=timeout)
        r.raise_for_status()
        payload = r.json()
        results = payload.get("results") or []
        parsed = [_parse_opentopo_result_item(it) for it in results]
        # If API returned fewer results than requested, pad with None entries
        if len(parsed) < len(locations):
            parsed.extend({"value": None, "var": "gebco_opentopodata", "lat": lat, "lon": lon} for lat, lon in locations[len(parsed):])
        return parsed
    except Exception:
        return None


def get_depth(lat: float, lon: float) -> dict:
    """Return depth (metres) for a single point.

    Tries the OpenTopoData GEBCO API first, falls back to local NetCDF if
    the online request fails or the service is unavailable.
    """
    res = _query_opentopodata_batch([(lat, lon)])
    if res is not None and len(res) > 0:
        return res[0]

    # Fallback: use local NetCDF (original behaviour)
    if not DATA_PATH.exists():
        return {"value": None, "var": "local_missing", "lat": lat, "lon": lon}

    global xr, np
    if xr is None:
        import xarray as _xr  # type: ignore
        xr = _xr
    if np is None:
        import numpy as _np  # type: ignore
        np = _np

    ds = xr.open_dataset(DATA_PATH)
    try:
        # detect coordinate names
        lat_name = None
        lon_name = None
        for candidate in ("lat", "latitude", "y"):
            if candidate in ds.coords or candidate in ds.dims:
                lat_name = candidate
                break
        for candidate in ("lon", "longitude", "x"):
            if candidate in ds.coords or candidate in ds.dims:
                lon_name = candidate
                break
        if lat_name is None or lon_name is None:
            return {"value": None, "var": "local_nc_error", "lat": None, "lon": None}

        # find numeric data var
        varname = None
        for n in ds.data_vars:
            if np.issubdtype(ds[n].dtype, np.number):
                varname = n
                break
        if varname is None:
            return {"value": None, "var": "local_nc_no_var", "lat": None, "lon": None}

        ds_lons = ds[lon_name].values
        lon_in = lon
        if ds_lons.max() > 180 and lon < 0:
            lon_in = lon % 360

        sel = ds[varname].sel({lat_name: lat, lon_name: lon_in}, method="nearest")
        val = sel.values
        grid_lat = float(sel.coords[lat_name].values)
        grid_lon = float(sel.coords[lon_name].values)
        if hasattr(val, "item"):
            val = val.item()
        try:
            elev = None if np.isnan(val) else float(val)
        except Exception:
            elev = None
        if elev is None:
            return {"value": None, "var": varname, "lat": grid_lat, "lon": grid_lon}
        # convert elevation -> depth
        if elev >= 0:
            depth = 0.0
        else:
            depth = -elev
        return {"value": depth, "var": varname, "lat": grid_lat, "lon": grid_lon}
    finally:
        try:
            ds.close()
        except Exception:
            pass


def get_depths(lats, lons):
    """Resolve depths for lists/arrays of lat/lon.

    Attempts a batched OpenTopoData query (chunked). On failure falls
    back to per-point NetCDF lookups using the local GEBCO file.
    """
    coords = list(zip(lats, lons))
    # chunk to avoid too-long URL param; keep chunks modest (e.g. 40)
    CHUNK = 40
    results = []
    for i in range(0, len(coords), CHUNK):
        batch = coords[i : i + CHUNK]
        parsed = _query_opentopodata_batch(batch)
        if parsed is None:
            results = None
            break
        results.extend(parsed)

    if results is not None:
        return results

    # Fallback: local NetCDF per-point
    if not DATA_PATH.exists():
        return [{"value": None, "var": "local_missing", "lat": lat, "lon": lon} for lat, lon in coords]

    global xr, np
    if xr is None:
        import xarray as _xr  # type: ignore
        xr = _xr
    if np is None:
        import numpy as _np  # type: ignore
        np = _np

    ds = xr.open_dataset(DATA_PATH)
    try:
        lat_name = None
        lon_name = None
        for candidate in ("lat", "latitude", "y"):
            if candidate in ds.coords or candidate in ds.dims:
                lat_name = candidate
                break
        for candidate in ("lon", "longitude", "x"):
            if candidate in ds.coords or candidate in ds.dims:
                lon_name = candidate
                break
        if lat_name is None or lon_name is None:
            return [{"value": None, "var": "local_nc_error", "lat": None, "lon": None} for _ in coords]

        varname = None
        for n in ds.data_vars:
            if np.issubdtype(ds[n].dtype, np.number):
                varname = n
                break
        if varname is None:
            return [{"value": None, "var": "local_nc_no_var", "lat": None, "lon": None} for _ in coords]

        results = []
        ds_lons = ds[lon_name].values
        for lat_val, lon_val in coords:
            lon_in = lon_val
            if ds_lons.max() > 180 and lon_val < 0:
                lon_in = lon_val % 360
            sel = ds[varname].sel({lat_name: lat_val, lon_name: lon_in}, method="nearest")
            val = sel.values
            grid_lat = float(sel.coords[lat_name].values)
            grid_lon = float(sel.coords[lon_name].values)
            if hasattr(val, "item"):
                val = val.item()
            try:
                elev = None if np.isnan(val) else float(val)
            except Exception:
                elev = None
            if elev is None:
                results.append({"value": None, "var": varname, "lat": grid_lat, "lon": grid_lon})
            else:
                depth = 0.0 if elev >= 0 else -elev
                results.append({"value": depth, "var": varname, "lat": grid_lat, "lon": grid_lon})
        return results
    finally:
        try:
            ds.close()
        except Exception:
            pass
