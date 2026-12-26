"""Hourly forecasts from the day-ahead model: load inputs, build features, predict."""

import logging
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
from sqlalchemy import func
from sqlalchemy.orm import Session

from src.data.db.models import DemandRecord
from src.data.loaders import load_holidays
from src.features.day_ahead import build_features

logger = logging.getLogger(__name__)

HOUR = pd.Timedelta(hours=1)
MIN_READINGS = 6       # of 12 five-minute readings, for an hour to count
HISTORY_DAYS = 45      # features look back at most five weeks from the origin


def load_hourly_demand(session: Session, start: datetime | None = None, end: datetime | None = None) -> pd.Series:
    """Hourly mean demand in [start, end), without hours that are mostly missing."""
    q = session.query(DemandRecord.timestamp, DemandRecord.delhi_mw).filter(DemandRecord.delhi_mw > 0)
    if start is not None:
        q = q.filter(DemandRecord.timestamp >= start)
    if end is not None:
        q = q.filter(DemandRecord.timestamp < end)
    rows = q.order_by(DemandRecord.timestamp).all()
    if not rows:
        return pd.Series(dtype=float)
    readings = pd.Series([r.delhi_mw for r in rows], index=pd.DatetimeIndex([r.timestamp for r in rows]))
    hourly = readings.resample("1h").agg(["mean", "count"])
    return hourly["mean"][hourly["count"] >= MIN_READINGS]


def _apply_what_if(weather: pd.DataFrame, hours: pd.DatetimeIndex, overrides: dict) -> pd.DataFrame:
    """Weather with the user's scenario on the forecast hours.

    The temperature given is the day's high: the whole day moves with it, so
    nights stay cooler than afternoons.
    """
    if "temperature" not in overrides and "humidity" not in overrides:
        return weather
    weather = weather.copy()
    temp = weather.loc[hours, "temperature_2m"]
    if "temperature" in overrides:
        high = temp.groupby(temp.index.normalize()).transform("max")
        temp = temp + float(overrides["temperature"]) - high
        weather.loc[hours, "temperature_2m"] = temp
    if "humidity" in overrides:
        weather.loc[hours, "relative_humidity_2m"] = float(overrides["humidity"])
    # Magnus formula: dew point follows from temperature and humidity
    humidity = weather.loc[hours, "relative_humidity_2m"].clip(lower=1)
    g = np.log(humidity / 100) + 17.625 * temp / (243.04 + temp)
    weather.loc[hours, "dew_point_2m"] = 243.04 * g / (17.625 - g)
    return weather


def forecast_days(
    model,
    session: Session,
    days: list[date],
    overrides: dict | None = None,
    as_of: date | None = None,
    evening_before: bool = False,
) -> dict[date, dict]:
    """Forecast every hour of each day.

    Uses all demand known now, or only demand before `as_of`. With
    `evening_before`, each day is forecast from the demand known when that day
    began, which is what a past day should be judged on.
    """
    # imported here because future.py hands day-ahead models over to this module
    from src.forecasting.future import _get_weather_for_range, reject_collapsed

    last = session.query(func.max(DemandRecord.timestamp)).scalar()
    if last is None:
        raise ValueError("No historical demand data available")
    first_day, last_day = pd.Timestamp(min(days)), pd.Timestamp(max(days))
    end = pd.Timestamp(last) + pd.Timedelta(minutes=5)
    if as_of is not None:
        end = min(end, pd.Timestamp(as_of))
    # Long lead times look further back, by the lead time once more.
    known_until = min(end, first_day)
    lead_days = max((last_day - end).days + 1, 0)
    demand = load_hourly_demand(
        session, (known_until - timedelta(days=HISTORY_DAYS + 2 * lead_days)).to_pydatetime(), end.to_pydatetime())
    if demand.empty:
        raise ValueError("No historical demand data available")

    targets = pd.DatetimeIndex(np.concatenate(
        [pd.date_range(d, periods=24, freq="h").values for d in days]))
    cutoff = targets.normalize() - HOUR if evening_before else targets - HOUR
    # the latest hour with data at or before each cutoff
    pos = demand.index.searchsorted(cutoff, side="right") - 1
    if (pos < 0).any():
        raise ValueError("No historical demand data available")
    origins = demand.index[pos]

    weather = _get_weather_for_range(
        session, (origins.min() - timedelta(days=16)).date(), last_day.date())
    weather = _apply_what_if(weather, targets, overrides or {})
    holidays = load_holidays(session)
    if holidays.empty:
        holidays = pd.DataFrame(columns=["date", "type", "category"])
    forced = None if not overrides or "is_holiday" not in overrides else bool(overrides["is_holiday"])
    X = build_features(demand, weather, holidays, targets, origins, is_holiday=forced)
    if X["base_mw"].isna().any():
        raise ValueError("Recent demand history has gaps too large to forecast from")

    point, lower, upper = (np.clip(v, 500, 12000).round(1) for v in model.predict_interval(X))
    out = {}
    for i, d in enumerate(days):
        s = slice(24 * i, 24 * (i + 1))
        reject_collapsed(point[s].tolist(), demand[:origins[24 * i]].tail(7 * 24), model, "hourly", d)
        out[d] = {
            "timestamps": [str(ts) for ts in targets[s]],
            "predicted_mw": point[s].tolist(),
            "lower_bound_mw": lower[s].tolist(),
            "upper_bound_mw": upper[s].tolist(),
        }
    return out
