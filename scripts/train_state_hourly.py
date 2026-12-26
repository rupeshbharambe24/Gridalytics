"""Backtest, train and save the hourly model of each state with readings within the day.

    python scripts/train_state_hourly.py [karnataka bihar ...]

The same model and backtest as Delhi's (scripts/train_day_ahead.py), on the state's
own readings, weather and holidays. Weather is kept in data/state_weather/. A model
is saved only if it beats copying the latest known day.
"""

import argparse
import json
import logging
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.train_day_ahead import backtest, save_if_better, summarise, training_set
from scripts.train_state_daily import DAYS_FROM_TODAY, hourly_forecasts, hourly_weather
from src.data.db.session import get_session
from src.data.scrapers.holidays import state_holidays
from src.features.holiday_effects import past_effects
from src.forecasting.state_hourly import load_hours
from src.models.day_ahead_model import DayAheadForecaster

logger = logging.getLogger(__name__)

MODEL_DIR = ROOT / "models/states"
START = pd.Timestamp("2021-05-09")
DAY = pd.Timedelta(days=1)
# delay: whole days between a reading and its publication. Bihar's readings have a
# gap from September 2025 to August 2026, so only the time after it can be tested.
STATES = {
    "karnataka": {"delay": 0, "backtest_days": 356},
    "bihar": {"delay": 0, "backtest_days": 120},
    "himachal_pradesh": {"delay": 0, "backtest_days": 356},
    "all_india": {"delay": 1, "backtest_days": 356},
}


def train_hourly(state: str, demand: pd.Series, weather: pd.DataFrame, forecasts: dict[int, pd.DataFrame],
                 delay: int, backtest_days: int, folds: int = 4, rounds: int = 300, jobs: int = 1) -> DayAheadForecaster:
    """Backtest on the last `backtest_days` and train on everything.

    `forecasts` holds the weather as forecast 1, 2, ... days ahead. With readings
    `delay` days late, tomorrow's demand is that many more days from the latest one.
    """
    last_day = demand.index[-1].normalize()   # it may be unfinished, so it is left out
    holidays = state_holidays(state, demand.index[0].year, last_day.year + 1)
    edges = pd.date_range(last_day - backtest_days * DAY, last_day, periods=folds + 1).normalize()
    by_step = {ahead + delay: forecast for ahead, forecast in forecasts.items()}
    results, widths = backtest(demand, weather, holidays, by_step, list(zip(edges, edges[1:])), rounds=rounds, jobs=jobs)

    model = DayAheadForecaster(rounds=rounds)
    model.delay = delay
    model.holiday_effects = past_effects(demand[demand.index < last_day], holidays)
    X, y, weight = training_set(demand, weather, holidays, last_day, model.holiday_effects)
    model.fit(X, y, sample_weight=weight)
    model.band_offsets = widths
    model.metrics = {str(int(step) - delay): score for step, score in summarise(results).items()} | {
        "backtest_from": str(edges[0].date()), "backtest_to": str((last_day - DAY).date()),
        "trained_from": str(demand.index[0].date()), "trained_through": str((last_day - DAY).date()), "n_train": len(X),
    }
    return model


def main(states: list[str], jobs: int = 1) -> bool:
    saved = []
    for state in states:
        with get_session() as session:
            demand = load_hours(session, state, START.to_pydatetime())
        last, options = demand.index[-1].normalize(), STATES[state]
        weather = hourly_weather(state, START, last)
        forecasts = hourly_forecasts(state, last - (options["backtest_days"] + 2) * DAY, last)
        model = train_hourly(state, demand, weather, forecasts, jobs=jobs, **options)
        logger.info(f"{state}: " + json.dumps({k: model.metrics[k] for k in map(str, DAYS_FROM_TODAY)}))
        saved.append(save_if_better(model, MODEL_DIR / state / "hourly"))
    return all(saved)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("states", nargs="*", default=list(STATES), help=", ".join(STATES))
    ap.add_argument("--jobs", type=int, default=1, help="backtest periods to run at once")
    args = ap.parse_args()
    raise SystemExit(0 if main(args.states, args.jobs) else 1)
