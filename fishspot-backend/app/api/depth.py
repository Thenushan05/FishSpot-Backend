from fastapi import APIRouter, Query, HTTPException
from typing import Optional

from app.services.depth_service import get_depth

router = APIRouter()


@router.get("/")
def depth(lat: float = Query(...), lon: float = Query(...)):
    """Return GEBCO elevation + derived depth for a point.

    Notes:
    - `elevation_m` is metres relative to sea level (positive on land, negative in ocean).
    - `depth_m` is bathymetric depth in metres (positive in ocean, 0.0 on land/coastline).

    Backward compatibility:
    - `value` is returned as `elevation_m` (this is commonly what clients use for land/ocean checks).

    Query params: `lat` and `lon` (floats).
    """
    try:
        res = get_depth(lat=float(lat), lon=float(lon))
        depth_m = res.get("value")
        elevation_m = res.get("elevation")

        is_ocean = None
        try:
            if elevation_m is not None:
                is_ocean = float(elevation_m) < 0
            elif depth_m is not None:
                is_ocean = float(depth_m) > 0
        except Exception:
            is_ocean = None

        out = dict(res)
        out["depth_m"] = depth_m
        out["elevation_m"] = elevation_m
        out["is_ocean"] = is_ocean
        out["value"] = elevation_m
        out["value_kind"] = "elevation_m"
        return out
    except FileNotFoundError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
