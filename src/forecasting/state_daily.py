"""Live forecasts of a state's daily peak, from tomorrow to a week ahead."""

import logging
from datetime import date, datetime, timedelta
from functools import lru_cache

import pandas as pd
from sqlalchemy.orm import Session

from src.data.db.models import StatePSPDaily
from src.data.scrapers.open_meteo import COLUMNS, OpenMeteoScraper
from src.data.scrapers.states import WEATHER_POINTS
from src.features.state_daily import build_features, daily_weather

logger = logging.getLogger(__name__)

HISTORY_DAYS = 800    # features look back a year and two months at most
OLDEST_DATA = 7       # days; figures normally arrive one or two days late
DAY = pd.Timedelta(days=1)


def load_peaks(session: Session, states: list[str], start: date | None = None,
               before: date | None = None) -> pd.DataFrame:
    """Daily peak demand met (MW), one column per state."""
    q = session.query(StatePSPDaily.date, StatePSPDaily.state_code, StatePSPDaily.peak_demand_met_mw).filter(
        StatePSPDaily.state_code.in_(states), StatePSPDaily.peak_demand_met_mw > 0)
    if start is not None:
        q = q.filter(StatePSPDaily.date >= start)
    if before is not None:
        q = q.filter(StatePSPDaily.date < before)
    rows = pd.DataFrame(q.all(), columns=["date", "state", "mw"])
    rows["date"] = pd.to_datetime(rows["date"])
    return rows.pivot(index="date", columns="state", values="mw").reindex(columns=states).sort_index()


def live_weather(state: str, start: date, end: date) -> pd.DataFrame:
    """Hourly weather in [start, end]: what happened as far as known, then the forecast."""
    return _weather_this_hour(state, start, end, datetime.now().strftime("%Y-%m-%d %H"))


@lru_cache(maxsize=128)
def _weather_this_hour(state: str, start: date, end: date, hour: str) -> pd.DataFrame:
    scraper, today = OpenMeteoScraper(WEATHER_POINTS[state]), date.today()
    parts = [scraper.scrape(start, min(end, today - timedelta(days=1)))]
    if end >= today:
        parts.append(scraper.scrape_forecast(days=(end - today).days + 1, past_days=3))
    weather = pd.DataFrame(columns=COLUMNS, dtype=float)
    for part in parts:
        if not part.empty:
            weather = weather.combine_first(part.set_index("timestamp")[COLUMNS])
    return weather


def forecast_peaks(model, session: Session, state: str, today: date | None = None, days: int = 7) -> dict:
    """Daily peaks from the day after `today`, using only figures from before `today`."""
    today = today or date.today()
    peaks = load_peaks(session, [state], today - timedelta(days=HISTORY_DAYS), today)[state].dropna()
    if peaks.empty:
        raise ValueError(f"No daily figures for {state}")
    latest = peaks.index[-1]
    if (pd.Timestamp(today) - latest).days > OLDEST_DATA:
        raise ValueError(f"The latest daily figure for {state} is from {latest.date()}, too old to forecast from")

    targets = pd.date_range(pd.Timestamp(today) + DAY, periods=days)
    weather = daily_weather(live_weather(state, (latest - 10 * DAY).date(), targets[-1].date()))
    needed = weather.reindex(targets.union([latest]))[["temp_max", "dew"]]
    if needed.isna().any(axis=None):
        raise ValueError(f"The weather forecast for {state} is not available right now")
    X = build_features(peaks, weather, model.effect(state), targets, pd.DatetimeIndex([latest] * days),
                       model.states.index(state))
    point, lower, upper = (v.round(1).tolist() for v in model.predict_interval(X))
    return {
        "state": state, "resolution": "daily", "timestamps": [str(t) for t in targets],
        "predicted_mw": point, "lower_bound_mw": lower, "upper_bound_mw": upper,
        "latest_data": str(latest.date()),
    }
