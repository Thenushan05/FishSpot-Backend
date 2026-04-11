"""
Local-ground spot predictor.

POST /api/v1/localground/predict

Supports both:
1) New pipeline model (hotspot_v5.joblib) with 27 features
2) Legacy localground model (xgb_model.joblib) with 8 features

The endpoint accepts minimal coordinates and auto-derives weather/date inputs,
while also allowing callers to provide richer optional inputs.
"""

from __future__ import annotations

import math
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import joblib
import pandas as pd
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

# ── Model loading ─────────────────────────────────────────────────────────────
_ML_DIR = Path(__file__).resolve().parents[2] / "ml" / "localground"
_MODEL_PATHS = [
    _ML_DIR / "hotspot_v5.joblib",  # new pipeline model
    _ML_DIR / "xgb_model.joblib",   # legacy model fallback
]
_SCALER_PATH = _ML_DIR / "lstm_scaler.joblib"

_model  = None
_scaler = None   # MinMaxScaler: [total_kg, wind_speed, pressure] → [0,1]

_LEGACY_FEATURE_COLS = [
    "wind_speed",
    "pressure",
    "precip",
    "day_of_year_sin",
    "day_of_year_cos",
    "month_sin",
    "month_cos",
    "lstm_pred_kg",
]

def _get_model():
    global _model
    if _model is None:
        model_path = None
        for candidate in _MODEL_PATHS:
            if candidate.exists():
                model_path = candidate
                break
        if model_path is None:
            raise RuntimeError(
                f"Local-ground model not found. Tried: {', '.join(str(p) for p in _MODEL_PATHS)}"
            )
        print(f"[LocalGround] 📦 Loading XGBoost model from disk ...")
        print(f"[LocalGround]    Path: {model_path}")
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore")
            _model = joblib.load(model_path)
        print(f"[LocalGround] ✅ Model loaded  type={type(_model).__name__}")
        print(f"[LocalGround]    Expected features: {_resolve_feature_columns(_model)}")
    else:
        print(f"[LocalGround] ♻️  Model already in memory (cached)")
    return _model

def _get_scaler():
    global _scaler
    if _scaler is None:
        if not _SCALER_PATH.exists():
            print(f"[LocalGround] ⚠️  LSTM scaler not found — lstm_pred_kg will use raw kg value")
            return None
        print(f"[LocalGround] 📦 Loading LSTM scaler from disk ...")
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore")
            _scaler = joblib.load(_SCALER_PATH)
        print(f"[LocalGround] ✅ LSTM scaler loaded  features={list(getattr(_scaler,'feature_names_in_',[]))}")
        print(f"[LocalGround]    total_kg range: [{_scaler.data_min_[0]:.1f}, {_scaler.data_max_[0]:.1f}] kg → [0, 1]")
    return _scaler

def _scale_lstm_pred_kg(total_kg: float, wind_speed: float, pressure: float) -> float:
    """
    Normalise total_kg to [0,1] using the LSTM scaler so that lstm_pred_kg
    is on the same scale the XGBoost was trained with (LSTM output was [0,1]).
    Falls back to a simple min-max clamp if the scaler is unavailable.
    """
    scaler = _get_scaler()
    if scaler is None:
        # Fallback: simple min-max using constants from training
        kg_min, kg_max = 5.5, 710.9
        return float(max(0.0, min(1.0, (total_kg - kg_min) / (kg_max - kg_min))))
    try:
        import numpy as np
        row = [[total_kg, wind_speed, pressure]]
        scaled = scaler.transform(row)
        return float(max(0.0, min(1.0, scaled[0][0])))   # index 0 = total_kg
    except Exception as exc:
        print(f"[LocalGround] ⚠️  Scaler transform failed: {exc} — using raw fallback")
        kg_min, kg_max = 5.5, 710.9
        return float(max(0.0, min(1.0, (total_kg - kg_min) / (kg_max - kg_min))))

def _resolve_feature_columns(model: Any) -> List[str]:
    if hasattr(model, "feature_names_in_"):
        return [str(x) for x in list(model.feature_names_in_)]
    return _LEGACY_FEATURE_COLS


def _clamp(value: float, lo: float, hi: float) -> float:
    return float(max(lo, min(hi, value)))


def _safe_weather_label(weather_code: int, precip_mm: float) -> str:
    if precip_mm > 0:
        return "Rain"
    if weather_code in {0, 1}:
        return "Clear"
    if weather_code in {2, 3}:
        return "Cloudy"
    return "Other"


def _wind_category(wind_speed_10m: float) -> str:
    if wind_speed_10m < 4.0:
        return "low"
    if wind_speed_10m < 8.0:
        return "medium"
    return "high"


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_km = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(d_lon / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1 - a)))
    return float(r_km * c)

# ── Router ────────────────────────────────────────────────────────────────────
router = APIRouter()


class SpotPredictRequest(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)
    name: Optional[str] = Field(None, max_length=120)
    departure_port: str = Field("Unknown", max_length=80)
    trip_duration_days: float = Field(1.0, ge=0.0)
    total_kg_latest: float = Field(
        0.0, ge=0,
        description="Most recent catch (kg). Used in legacy lstm_pred_kg fallback and as default grid_avg_catch."
    )
    port_avg_catch: Optional[float] = Field(None, ge=0.0)
    grid_avg_catch: Optional[float] = Field(None, ge=0.0)
    weather_code: Optional[int] = None
    cloud_cover: Optional[float] = Field(None, ge=0.0, le=100.0)
    precipitation: Optional[float] = Field(None, ge=0.0)
    wind_speed_10m: Optional[float] = Field(None, ge=0.0)
    wind_direction_10m: Optional[float] = Field(None, ge=0.0, le=360.0)
    surface_pressure: Optional[float] = None
    temperature_2m: Optional[float] = None
    relative_humidity_2m: Optional[float] = Field(None, ge=0.0, le=100.0)
    weather_condition_label: Optional[str] = Field(None, max_length=30)
    wind_category: Optional[str] = Field(None, max_length=20)


class WeatherData(BaseModel):
    weather_code: int
    wind_speed: float
    wind_direction_10m: float
    pressure: float
    precip: float
    cloud_cover: float
    temperature_2m: float
    relative_humidity_2m: float


class SpotPredictResponse(BaseModel):
    name: Optional[str]
    lat: float
    lng: float
    score: float          # 0-100
    p_hotspot: float      # 0-1
    level: str            # High | Moderate | Low
    weather: WeatherData
    features_used: dict


async def _fetch_weather(lat: float, lng: float) -> WeatherData:
    """Fetch current weather from Open-Meteo for a given coordinate."""
    url = (
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={lat}&longitude={lng}"
        "&current=weather_code,cloud_cover,precipitation,wind_speed_10m,"
        "wind_direction_10m,surface_pressure,temperature_2m,relative_humidity_2m"
        "&wind_speed_unit=ms"  # m/s consistent with training
    )
    print(f"\n[LocalGround] 🌐 Fetching weather from Open-Meteo ...")
    print(f"[LocalGround]    URL: {url}")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
        current = data.get("current", {})
        weather = WeatherData(
            weather_code=int(current.get("weather_code", 0)),
            wind_speed=float(current.get("wind_speed_10m", 5.0)),
            wind_direction_10m=float(current.get("wind_direction_10m", 0.0)),
            pressure=float(current.get("surface_pressure", 1010.0)),
            precip=float(current.get("precipitation", 0.0)),
            cloud_cover=float(current.get("cloud_cover", 0.0)),
            temperature_2m=float(current.get("temperature_2m", 28.0)),
            relative_humidity_2m=float(current.get("relative_humidity_2m", 75.0)),
        )
        print(f"[LocalGround] ✅ Weather received:")
        print(f"[LocalGround]    weather_code          = {weather.weather_code}")
        print(f"[LocalGround]    cloud_cover           = {weather.cloud_cover} %")
        print(f"[LocalGround]    precipitation         = {weather.precip} mm")
        print(f"[LocalGround]    wind_speed_10m        = {weather.wind_speed} m/s")
        print(f"[LocalGround]    wind_direction_10m    = {weather.wind_direction_10m} deg")
        print(f"[LocalGround]    surface_pressure      = {weather.pressure} hPa")
        print(f"[LocalGround]    temperature_2m        = {weather.temperature_2m} C")
        print(f"[LocalGround]    relative_humidity_2m  = {weather.relative_humidity_2m} %")
        return weather
    except Exception as exc:
        print(f"[LocalGround] ❌ Weather fetch failed: {exc}")
        raise HTTPException(
            status_code=502,
            detail=f"Weather fetch failed: {exc}",
        )


def _date_features(dt: datetime) -> dict:
    """Return cyclical day-of-year and month features."""
    doy = dt.timetuple().tm_yday
    month = dt.month
    return {
        "day_of_year": doy,
        "month": month,
        "day_of_week": dt.weekday(),
        "is_weekend": 1 if dt.weekday() >= 5 else 0,
        "day_of_year_sin": math.sin(2 * math.pi * doy / 365),
        "day_of_year_cos": math.cos(2 * math.pi * doy / 365),
        "month_sin": math.sin(2 * math.pi * month / 12),
        "month_cos": math.cos(2 * math.pi * month / 12),
    }


def _build_all_features(req: SpotPredictRequest, weather: WeatherData, now: datetime) -> Dict[str, Any]:
    date_feats = _date_features(now)

    weather_code = req.weather_code if req.weather_code is not None else weather.weather_code
    cloud_cover = req.cloud_cover if req.cloud_cover is not None else weather.cloud_cover
    precipitation = req.precipitation if req.precipitation is not None else weather.precip
    wind_speed_10m = req.wind_speed_10m if req.wind_speed_10m is not None else weather.wind_speed
    wind_direction_10m = (
        req.wind_direction_10m if req.wind_direction_10m is not None else weather.wind_direction_10m
    )
    surface_pressure = req.surface_pressure if req.surface_pressure is not None else weather.pressure
    temperature_2m = req.temperature_2m if req.temperature_2m is not None else weather.temperature_2m
    relative_humidity_2m = (
        req.relative_humidity_2m
        if req.relative_humidity_2m is not None
        else weather.relative_humidity_2m
    )

    wind_speed_10m = _clamp(float(wind_speed_10m), 0.0, 80.0)
    wind_direction_10m = _clamp(float(wind_direction_10m), 0.0, 360.0)
    cloud_cover = _clamp(float(cloud_cover), 0.0, 100.0)
    relative_humidity_2m = _clamp(float(relative_humidity_2m), 0.0, 100.0)
    precipitation = max(0.0, float(precipitation))
    surface_pressure = float(surface_pressure)
    temperature_2m = float(temperature_2m)

    rainfall_flag = 1 if precipitation > 0 else 0
    cloudy_flag = 1 if cloud_cover >= 60.0 else 0
    weather_condition_label = req.weather_condition_label or _safe_weather_label(weather_code, precipitation)
    wind_category = req.wind_category or _wind_category(wind_speed_10m)
    dist_jaffna = _haversine_km(req.lat, req.lng, 9.6615, 80.0255)
    pressure_dev = surface_pressure - 1013.25
    temp_x_wind = temperature_2m * wind_speed_10m
    port_avg_catch = float(req.port_avg_catch) if req.port_avg_catch is not None else 0.0
    grid_avg_catch = (
        float(req.grid_avg_catch)
        if req.grid_avg_catch is not None
        else float(req.total_kg_latest)
    )

    lstm_pred_kg = _scale_lstm_pred_kg(req.total_kg_latest, wind_speed_10m, surface_pressure)

    return {
        # New model fields
        "departure_port": req.departure_port,
        "latitude": req.lat,
        "longitude": req.lng,
        "trip_duration_days": float(req.trip_duration_days),
        "weather_code": int(weather_code),
        "cloud_cover": cloud_cover,
        "precipitation": precipitation,
        "wind_speed_10m": wind_speed_10m,
        "wind_direction_10m": wind_direction_10m,
        "surface_pressure": surface_pressure,
        "temperature_2m": temperature_2m,
        "relative_humidity_2m": relative_humidity_2m,
        "weather_condition_label": weather_condition_label,
        "wind_category": wind_category,
        "rainfall_flag": rainfall_flag,
        "cloudy_flag": cloudy_flag,
        "month": date_feats["month"],
        "day_of_year": date_feats["day_of_year"],
        "day_of_week": date_feats["day_of_week"],
        "is_weekend": date_feats["is_weekend"],
        "month_sin": date_feats["month_sin"],
        "month_cos": date_feats["month_cos"],
        "dist_jaffna": dist_jaffna,
        "temp_x_wind": temp_x_wind,
        "pressure_dev": pressure_dev,
        "port_avg_catch": port_avg_catch,
        "grid_avg_catch": grid_avg_catch,
        # Legacy aliases/fields
        "wind_speed": wind_speed_10m,
        "pressure": surface_pressure,
        "precip": precipitation,
        "day_of_year_sin": date_feats["day_of_year_sin"],
        "day_of_year_cos": date_feats["day_of_year_cos"],
        "lstm_pred_kg": lstm_pred_kg,
    }


@router.post("/predict", response_model=SpotPredictResponse)
async def predict_spot(req: SpotPredictRequest):
    now_ts = datetime.now(timezone.utc)
    print(f"\n[LocalGround] {'='*50}")
    print(f"[LocalGround] 🎣 SCAN REQUEST  [{now_ts.strftime('%Y-%m-%d %H:%M:%S UTC')}]")
    print(f"[LocalGround] {'='*50}")
    print(f"[LocalGround]    Spot        : {req.name or 'Unnamed'}")
    print(f"[LocalGround]    Coordinates : lat={req.lat}, lng={req.lng}")
    print(f"[LocalGround]    Total kg    : {req.total_kg_latest} kg  (legacy fallback)")
    print(f"[LocalGround]    Port        : {req.departure_port}")
    print(f"[LocalGround]    Trip days   : {req.trip_duration_days}")

    print(f"[LocalGround] ")
    print(f"[LocalGround] ── STEP 1: Weather Fetch ──────────────────────")
    weather = await _fetch_weather(req.lat, req.lng)

    print(f"[LocalGround] ")
    print(f"[LocalGround] ── STEP 2: Feature Engineering ─────────────────")
    now = datetime.now(timezone.utc)
    all_features = _build_all_features(req, weather, now)

    print(f"[LocalGround] ")
    print(f"[LocalGround] ── STEP 3: Model Inference ────────────────────")
    print(f"[LocalGround] 🧮 Running model ...")

    model = _get_model()
    feature_cols = _resolve_feature_columns(model)
    missing = [c for c in feature_cols if c not in all_features]
    if missing:
        raise HTTPException(
            status_code=500,
            detail=f"Missing required feature(s) for model: {missing}",
        )

    row = {col: all_features[col] for col in feature_cols}
    print(f"[LocalGround]    Using {len(feature_cols)} feature columns")
    for k, v in row.items():
        print(f"[LocalGround]      {k:<22} = {v:.6f}" if isinstance(v, float) else f"[LocalGround]      {k:<22} = {v}")

    X = pd.DataFrame([row], columns=feature_cols)

    try:
        if hasattr(model, "predict_proba"):
            p = float(model.predict_proba(X)[0, 1])
        elif hasattr(model, "predict"):
            p = float(model.predict(X)[0])
        else:
            raise RuntimeError("Loaded model has neither predict_proba nor predict")
        p = _clamp(p, 0.0, 1.0)
    except Exception as exc:
        print(f"[LocalGround] ❌ Model prediction failed: {exc}")
        raise HTTPException(status_code=500, detail=f"Model prediction failed: {exc}")

    level = "High" if p >= 0.7 else "Moderate" if p >= 0.4 else "Low"
    print(f"[LocalGround] ")
    print(f"[LocalGround] ── RESULT ────────────────────────────────────")
    print(f"[LocalGround] ✅ p_hotspot  = {p:.4f}")
    print(f"[LocalGround] ✅ score      = {round(p*100,1)}%")
    print(f"[LocalGround] ✅ level      = {level}")
    print(f"[LocalGround] ")
    print(f"[LocalGround] ── Model Note ────────────────────────────────")
    print(f"[LocalGround]    model_features = {feature_cols}")
    print(f"[LocalGround] {'='*50}\n")

    return SpotPredictResponse(
        name=req.name,
        lat=req.lat,
        lng=req.lng,
        score=round(p * 100, 1),
        p_hotspot=round(p, 4),
        level=level,
        weather=weather,
        features_used={**row, "date_utc": now.date().isoformat()},
    )
