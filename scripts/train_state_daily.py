"""Backtest, train and save the model for every state's daily peak.

    python scripts/train_state_daily.py [--backtest-days 356] [--jobs 2]

The last year is forecast quarter by quarter with a model trained only on earlier
data, from what is known on the evening before: peaks up to the day before that,
because Grid-India reports a day late, and the weather forecast issued at the time.
The model is saved only if it beats copying the latest known day.

Weather is kept in data/state_weather/, so later runs only fetch what is new. The
first run takes about an hour, to stay within the weather service's limits.
"""

import argparse
import json
import logging
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from functools import lru_cache, partial
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.train_day_ahead import save_if_better
from src.data.db.session import get_session
from src.data.scrapers.holidays import state_holidays
from src.data.scrapers.open_meteo import OpenMeteoScraper
from src.data.scrapers.state_fallback import NLDC_STATES
from src.data.scrapers.states import WEATHER_POINTS
from src.features.holiday_effects import day_effects, expected_effects
from src.features.state_daily import build_features, daily_weather
from src.forecasting.state_daily import load_peaks
from src.models.state_daily_model import StateDailyForecaster

logger = logging.getLogger(__name__)

STATES = [s for s in NLDC_STATES if s != "delhi"]   # Delhi has its own model
MODEL_DIR = ROOT / "models/states_daily"
WEATHER_DIR = ROOT / "data/state_weather"
START = pd.Timestamp("2021-05-09")   # every state has a figure for nearly every day from here on
DAYS_FROM_TODAY = [1, 2, 4, 7]
# Days between the latest figure and the target in training; two is the usual case for tomorrow.
STEPS = [1, 2, 2, 2, 3, 3, 4, 5, 6, 7, 8]
FOLDS = 4
HALF_LIFE_DAYS = 600
LARGEST_CHANGE = 0.5   # log; anything beyond is a mistake in the data
DAY = pd.Timedelta(days=1)

calendar = lru_cache(maxsize=None)(state_holidays)


def holiday_table(peaks: pd.DataFrame, states: list[str], last_year: int) -> pd.DataFrame:
    """Expected effect of every holiday in every state, learned from `peaks`."""
    tables = []
    for state in states:
        holidays = calendar(state, peaks.index[0].year, last_year)
        past = day_effects(np.log(peaks[[state]]).set_axis(["effect"], axis=1).dropna(), holidays)
        expected = expected_effects(past, holidays).rename_axis("date").reset_index()
        tables.append(expected.assign(state=state)[["state", "date", "effect"]])
    return pd.concat(tables, ignore_index=True)


def training_set(peaks: pd.DataFrame, weather: dict, model, until: pd.Timestamp, per_day: int = 2, seed: int = 0):
    """Every known day of every state before `until`, seen from different distances. Returns (X, y, weight)."""
    rng = np.random.default_rng(seed)
    X, y = [], []
    for i, state in enumerate(model.states):
        known = peaks[state][:until - DAY].dropna()
        targets = known.index.repeat(per_day)
        origins = targets - pd.to_timedelta(rng.choice(STEPS, len(targets)), unit="D")
        rows = build_features(known, weather[state], model.effect(state), targets, origins, i)
        actual = known[targets].to_numpy()
        keep = (np.log(actual / rows["base_mw"]).abs() < LARGEST_CHANGE).to_numpy()
        X.append(rows[keep]), y.append(actual[keep])
    X = pd.concat(X)
    return X, np.concatenate(y), 0.5 ** (np.asarray((until - X.index) / DAY) / HALF_LIFE_DAYS)


def _run_fold(fold, peaks, weather, forecasts, states, rounds):
    start, end = fold
    model = StateDailyForecaster(rounds=rounds, states=states)
    model.holiday_effects = holiday_table(peaks[:start - DAY], states, end.year)
    X, y, weight = training_set(peaks, weather, model, start)
    model.fit(X, y, sample_weight=weight)
    parts = []
    for i, state in enumerate(states):
        known = peaks[state].dropna()
        targets = known[start:end - DAY].index
        for ahead, forecast in forecasts[state].items():
            if len(targets) == 0:
                continue
            X = build_features(known, weather[state], model.effect(state), targets, targets - (ahead + 1) * DAY, i,
                               target_weather=forecast)
            X, actual = X[X["base_mw"].notna()], known[targets][X["base_mw"].notna()].to_numpy()
            parts.append(pd.DataFrame({
                "fold": str(start.date()), "state": state, "from_today": ahead, "days_ahead": X["days_ahead"],
                "holiday": X["holiday"], "actual": actual, "predicted": model.predict(X),
                "copy_latest_day": X["base_mw"], "miss": model.interval_misses(X, actual)}))
    logger.info(f"Backtested {start.date()} to {(end - DAY).date()}")
    return pd.concat(parts)


def _score(r: pd.DataFrame) -> dict:
    error = (r["predicted"] / r["actual"] - 1).abs() * 100
    copy = (r["copy_latest_day"] / r["actual"] - 1).abs() * 100
    return {
        "days": int(r.index.nunique()), "forecasts": len(r),
        "mape": round(float(error.mean()), 2), "mape_copy_latest_day": round(float(copy.mean()), 2),
        "days_better_than_copy_latest_day": int((error < copy).sum()),
        "interval_90_coverage_pct": round(float(r["inside"].mean() * 100), 1),
    }


def backtest(peaks, weather, forecasts, states, folds, rounds: int = 400, jobs: int = 1,
             results_path: Path | None = None) -> tuple[dict, list[float]]:
    """Score forecasts of each fold by a model trained on what came before it.

    Returns the scores and the interval widths learned from all folds. Each fold's
    interval is judged with the widths learned from earlier folds, so the first
    fold's is not judged.
    """
    run = partial(_run_fold, peaks=peaks, weather=weather, forecasts=forecasts, states=states, rounds=rounds)
    if jobs > 1:
        with ProcessPoolExecutor(jobs) as pool:
            results = list(pool.map(run, folds))
    else:
        results = [run(f) for f in folds]
    widths = StateDailyForecaster()
    for i, r in enumerate(results):
        r["inside"] = np.nan
        if i:
            earlier = pd.concat(results[:i])
            widths.set_widths(earlier, earlier["miss"].to_numpy())
            r["inside"] = (r["miss"].to_numpy() <= np.asarray(widths.band_offsets)[widths._band(r)]).astype(float)
    r = pd.concat(results)
    widths.set_widths(r, r["miss"].to_numpy())
    if results_path:
        r.to_csv(results_path)

    metrics = {str(ahead): _score(rows) for ahead, rows in r.groupby("from_today")}
    tomorrow = r[r["from_today"] == 1]
    metrics["holidays"] = _score(tomorrow[tomorrow["holiday"] == 1]) if tomorrow["holiday"].any() else {}
    metrics["states"] = {state: _score(rows) for state, rows in tomorrow.groupby("state")}
    return metrics, widths.band_offsets


def _cached(path: Path, start: pd.Timestamp, end: pd.Timestamp, fetch) -> pd.DataFrame:
    """Hourly data in [start, end], fetching only what follows the stored part."""
    stored = pd.read_pickle(path) if path.exists() else None
    if stored is not None and stored.index[0] <= start:
        if stored.index[-1] >= end + 23 * pd.Timedelta(hours=1):
            return stored[start:end + DAY - pd.Timedelta(hours=1)]
        since = stored.index[-1].normalize() - 5 * DAY   # the archive revises its latest days
        stored = pd.concat([stored[:since - pd.Timedelta(hours=1)], fetch(since.date(), end.date())])
    else:
        stored = fetch(start.date(), end.date())
        time.sleep(100)   # years of hourly weather use up much of the hourly limit
    path.parent.mkdir(parents=True, exist_ok=True)
    stored.to_pickle(path)
    return stored[start:]


def hourly_weather(state: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """Hourly weather as it happened."""
    def fetch(a, b):
        return OpenMeteoScraper(WEATHER_POINTS[state]).scrape(a, b).set_index("timestamp")
    return _cached(WEATHER_DIR / f"{state}.pkl", start, end, fetch)


def hourly_forecasts(state: str, start: pd.Timestamp, end: pd.Timestamp) -> dict[int, pd.DataFrame]:
    """Hourly weather as it was forecast, by how many days ahead."""
    def fetch(a, b):
        by_lead = OpenMeteoScraper(WEATHER_POINTS[state]).scrape_past_forecasts(a, b, DAYS_FROM_TODAY)
        return pd.concat(by_lead, axis=1)
    hourly = _cached(WEATHER_DIR / f"{state}_forecasts.pkl", start, end, fetch)
    return {ahead: hourly[ahead] for ahead in DAYS_FROM_TODAY}


def train_state_daily(backtest_days: int = 356, jobs: int = 1, path: Path = MODEL_DIR,
                      results_path: Path | None = None) -> bool:
    with get_session() as session:
        peaks = load_peaks(session, STATES, START.date(), date.today())
    last_day = peaks.dropna(thresh=len(STATES) - 5).index[-1]
    peaks = peaks[:last_day]
    logger.info(f"{int(peaks.notna().sum().sum())} daily peaks of {len(STATES)} states, to {last_day.date()}")
    edges = pd.date_range(last_day + DAY - backtest_days * DAY, last_day + DAY, periods=FOLDS + 1).normalize()
    weather, forecasts = {}, {}
    for state in STATES:
        weather[state] = daily_weather(hourly_weather(state, START, last_day))
        forecasts[state] = {ahead: daily_weather(hourly) for ahead, hourly in
                            hourly_forecasts(state, edges[0] - 2 * DAY, last_day).items()}
    logger.info("Weather loaded")

    metrics, widths = backtest(peaks, weather, forecasts, STATES, list(zip(edges, edges[1:])), jobs=jobs,
                               results_path=results_path)
    model = StateDailyForecaster(states=STATES)
    model.holiday_effects = holiday_table(peaks, STATES, last_day.year + 1)
    X, y, weight = training_set(peaks, weather, model, last_day + DAY)
    model.fit(X, y, sample_weight=weight)
    model.band_offsets = widths
    model.metrics = metrics | {
        "backtest_from": str(edges[0].date()), "backtest_to": str(last_day.date()),
        "trained_from": str(START.date()), "trained_through": str(last_day.date()), "n_train": len(X),
    }
    logger.info(json.dumps(model.metrics, indent=2))
    return save_if_better(model, path)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--backtest-days", type=int, default=356)
    ap.add_argument("--jobs", type=int, default=1, help="backtest periods to run at once")
    ap.add_argument("--out", type=Path, default=MODEL_DIR)
    ap.add_argument("--results", type=Path, help="write the backtest results to this CSV")
    args = ap.parse_args()
    raise SystemExit(0 if train_state_daily(args.backtest_days, args.jobs, args.out, args.results) else 1)
