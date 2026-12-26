"""Live hour-by-hour forecasts for states with readings within the day."""

from datetime import date, datetime, timedelta

import pandas as pd
from sqlalchemy.orm import Session

from src.data.db.models import StateDemandRecord
from src.data.scrapers.holidays import state_holidays
from src.data.scrapers.state_sldc import OFFICIAL_SOURCE
from src.features.day_ahead import build_features
from src.forecasting.state_daily import live_weather

HISTORY_DAYS = 60   # features look back five weeks from the latest reading
OLDEST_DATA = 4     # days


def load_hours(session: Session, state: str, start: datetime | None = None, before: datetime | None = None) -> pd.Series:
    """Hourly mean demand (MW)."""
    q = session.query(StateDemandRecord.timestamp, StateDemandRecord.demand_mw).filter(
        StateDemandRecord.state_code == state, StateDemandRecord.demand_mw > 0)
    if state in OFFICIAL_SOURCE:
        q = q.filter(StateDemandRecord.source == OFFICIAL_SOURCE[state])
    if start is not None:
        q = q.filter(StateDemandRecord.timestamp >= start)
    if before is not None:
        q = q.filter(StateDemandRecord.timestamp < before)
    rows = pd.DataFrame(q.all(), columns=["timestamp", "mw"])
    return rows.set_index(pd.DatetimeIndex(rows["timestamp"]))["mw"].resample("1h").mean().dropna()


def forecast_hours(model, session: Session, state: str, today: date | None = None, days: int = 1) -> dict:
    """Every hour from tomorrow on, using readings up to the end of `today`."""
    today = pd.Timestamp(today or date.today())
    demand = load_hours(session, state, (today - timedelta(days=HISTORY_DAYS)).to_pydatetime(),
                        (today + timedelta(days=1)).to_pydatetime())
    if demand.empty or (today - demand.index[-1]).days >= OLDEST_DATA:
        latest = f"from {demand.index[-1]}" if len(demand) else f"over {HISTORY_DAYS} days old"
        raise ValueError(f"The latest reading for {state} is {latest}, too old to forecast from")
    latest = demand.index[-1]
    targets = pd.date_range(today + timedelta(days=1), periods=24 * days, freq="h")
    weather = live_weather(state, (latest - timedelta(days=16)).date(), targets[-1].date())
    if weather["temperature_2m"].reindex(targets).isna().any():
        raise ValueError(f"The weather forecast for {state} is not available right now")
    holidays = state_holidays(state, today.year - 1, today.year + 1)
    X = build_features(demand, weather, holidays, targets, pd.DatetimeIndex([latest] * len(targets)),
                       model.holiday_effects)
    if X["base_mw"].isna().any():
        raise ValueError(f"The recent readings for {state} have gaps too large to forecast from")
    point, lower, upper = (v.round(1).tolist() for v in model.predict_interval(X))
    return {
        "state": state, "resolution": "hourly", "timestamps": [str(t) for t in targets],
        "predicted_mw": point, "lower_bound_mw": lower, "upper_bound_mw": upper, "latest_data": str(latest),
    }
