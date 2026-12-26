"""Backtest, train and save the day-ahead hourly model.

    python scripts/train_day_ahead.py [--backtest-days 356] [--jobs 2]

The last year is forecast quarter by quarter with models trained only on earlier
data, from what was known at 23:00 the evening before: demand up to 22:00 and the
weather forecast issued at the time. Five-minute values and the day's peak, which
are read off the hourly forecast, are scored on the same days. The model is saved only if it beats copying
the latest known day.
"""

import argparse
import json
import logging
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import timedelta
from functools import partial
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.data.db.session import get_session
from src.data.loaders import load_holidays, load_weather
from src.data.scrapers.open_meteo import OpenMeteoScraper
from src.features.day_ahead import build_features
from src.features.holiday_effects import past_effects
from src.forecasting.day_ahead import five_minute_curve, hourly_means, load_readings
from src.models.day_ahead_model import PEAK_BANDS, DayAheadForecaster

logger = logging.getLogger(__name__)

MODEL_DIR = Path(__file__).resolve().parent.parent / "models/hourly/day_ahead"
LEAD_DAYS = [1, 2, 4, 7]
FOLDS = 4
FULL_DAY = 270         # of 288 readings, for a day's peak to count
HALF_LIFE_DAYS = 550   # a year and a half ago counts half as much as today
DAY = pd.Timedelta(days=1)
HOUR = pd.Timedelta(hours=1)


def training_set(demand, weather, holidays, until: pd.Timestamp, effects=None, per_hour: int = 2, seed: int = 0):
    """Every known hour before `until`, each seen from a few random origins.

    Most origins are within two days, the rest up to eight. Returns (X, y, weight).
    """
    demand = demand[demand.index < until]
    targets = demand.index.repeat(per_hour)
    rng = np.random.default_rng(seed)
    near = rng.random(len(targets)) < 0.7
    ahead = np.where(near, rng.integers(1, 49, len(targets)), rng.integers(49, 193, len(targets)))
    origins = targets - pd.to_timedelta(ahead, unit="h")
    known = origins.isin(demand.index)
    X = build_features(demand, weather, holidays, targets[known], origins[known], effects)
    X = X[X["base_mw"].notna()]
    age = (until - X.index) / DAY
    return X, demand[X.index].to_numpy(), 0.5 ** (np.asarray(age) / HALF_LIFE_DAYS)


def evaluation_set(demand, weather, holidays, days, lead_days: int, forecast: pd.DataFrame, effects=None):
    """Whole days forecast at 23:00, `lead_days` evenings earlier. Returns (X, actual)."""
    targets = pd.DatetimeIndex(np.concatenate([pd.date_range(d, periods=24, freq="h").values for d in days]))
    origins = targets.normalize() - (lead_days - 1) * DAY - 2 * HOUR
    known = origins.isin(demand.index) & targets.isin(demand.index)
    X = build_features(demand, weather, holidays, targets[known], origins[known], effects, target_weather=forecast)
    X = X[X["base_mw"].notna()]
    return X, demand[X.index]


def _run_fold(fold, demand, weather, holidays, forecasts, params, rounds):
    start, end = fold
    model = DayAheadForecaster(params=params, rounds=rounds)
    model.holiday_effects = past_effects(demand[demand.index < start], holidays)
    X, y, weight = training_set(demand, weather, holidays, start, model.holiday_effects)
    model.fit(X, y, sample_weight=weight)
    parts = []
    for lead, forecast in forecasts.items():
        X, actual = evaluation_set(demand, weather, holidays, pd.date_range(start, end - DAY), lead, forecast,
                                   model.holiday_effects)
        hours = X.index
        parts.append(pd.DataFrame({
            "fold": str(start.date()), "lead_days": lead, "hours_ahead": X["hours_ahead"],
            "actual": actual, "predicted": model.predict(X),
            "copy_latest_day": demand.reindex(hours - lead * DAY).to_numpy(),
            "copy_last_week": demand.reindex(hours - 7 * DAY).to_numpy(),
            "miss": model.interval_misses(X, actual),
        }, index=hours))
    logger.info(f"Backtested {start.date()} to {(end - DAY).date()}")
    return pd.concat(parts)


def backtest(demand, weather, holidays, forecasts, folds, params=None, rounds: int = 300, jobs: int = 1):
    """Forecast each fold with a model trained on what came before it.

    Returns the hourly results, and a model-shaped holder of the interval widths
    learned from all of them. Each fold's interval is judged with the widths
    learned from the folds before it, so the first fold's is not judged.
    """
    run = partial(_run_fold, demand=demand, weather=weather, holidays=holidays,
                  forecasts=forecasts, params=params, rounds=rounds)
    if jobs > 1:
        with ProcessPoolExecutor(jobs) as pool:
            results = list(pool.map(run, folds))
    else:
        results = [run(f) for f in folds]

    widths = DayAheadForecaster()
    for i, res in enumerate(results):
        res["inside"] = np.nan
        if i:
            earlier = pd.concat(results[:i])
            widths.set_widths(earlier, earlier["miss"].to_numpy())
            allowed = np.asarray(widths.band_offsets)[widths._band(res)]
            res["inside"] = (res["miss"].to_numpy() <= allowed).astype(float)
    everything = pd.concat(results)
    widths.set_widths(everything, everything["miss"].to_numpy())
    return everything, widths.band_offsets


def summarise(results: pd.DataFrame) -> dict:
    """Mean hourly error per lead time, on hours where every method has a value."""
    out = {}
    for lead, r in results.dropna(subset=["copy_latest_day", "copy_last_week"]).groupby("lead_days"):
        error = pd.DataFrame({c: (r[c] / r["actual"] - 1).abs() * 100
                              for c in ("predicted", "copy_latest_day", "copy_last_week")})
        daily = error.groupby(error.index.normalize()).mean()
        out[str(lead)] = {
            "days": len(daily),
            "mape": round(float(error["predicted"].mean()), 2),
            "mape_copy_latest_day": round(float(error["copy_latest_day"].mean()), 2),
            "mape_copy_last_week": round(float(error["copy_last_week"].mean()), 2),
            "days_better_than_copy_latest_day": int((daily["predicted"] < daily["copy_latest_day"]).sum()),
            "interval_90_coverage_pct": round(float(r["inside"].mean() * 100), 1),
        }
    return out


def daily_peaks(readings: pd.Series) -> pd.Series:
    """Highest 5-minute reading of each day with few readings missing."""
    days = readings.resample("1D").agg(["max", "count"])
    return days["max"][days["count"] >= FULL_DAY]


def peak_factor(demand: pd.Series, peaks: pd.Series) -> float:
    """How far the highest 5-minute reading usually is above the highest hourly mean."""
    return float((peaks / demand.resample("1D").max()).median())


def _full_days(results: pd.DataFrame):
    """(lead_days, day, hourly results) for each day forecast in full."""
    for (lead, day), r in results.groupby(["lead_days", results.index.normalize()]):
        if len(r) == 24:
            yield lead, day, r


def score_peaks(results: pd.DataFrame, peaks: pd.Series, factor: float) -> tuple[dict, list[float]]:
    """Score the day's peak per lead time. Returns that and the interval widths.

    As for the hours, each period is judged with widths learned from earlier ones.
    """
    rows = pd.DataFrame([
        {"fold": r["fold"].iloc[0], "lead": lead, "predicted": r["predicted"].max() * factor,
         "actual": peaks.get(day), "copy": peaks.get(day - lead * DAY)}
        for lead, day, r in _full_days(results)
    ]).dropna()
    rows["band"] = np.searchsorted(PEAK_BANDS, rows["lead"])
    rows["miss"] = np.log(rows["predicted"] / rows["actual"]).abs()

    def widths(r):
        out = []
        for band in range(len(PEAK_BANDS) + 1):
            miss = r["miss"][r["band"] == band]
            out.append(float(miss.quantile(0.90)) if len(miss) else out[-1])
        return out

    folds = list(rows["fold"].unique())
    rows["inside"] = np.nan
    for i, fold in enumerate(folds[1:], start=1):
        allowed = np.asarray(widths(rows[rows["fold"].isin(folds[:i])]))
        here = rows["fold"] == fold
        rows.loc[here, "inside"] = (rows["miss"] <= allowed[rows["band"]] + 1e-9)[here].astype(float)

    out = {}
    for lead, r in rows.groupby("lead"):
        error = (r["predicted"] / r["actual"] - 1).abs() * 100
        copy = (r["copy"] / r["actual"] - 1).abs() * 100
        out[str(lead)] = {
            "days": len(r), "mape": round(float(error.mean()), 2),
            "mape_copy_latest_day": round(float(copy.mean()), 2),
            "days_better_than_copy_latest_day": int((error < copy).sum()),
            "interval_90_coverage_pct": round(float(r["inside"].mean() * 100), 1),
        }
    return out, widths(rows)


def score_readings(results: pd.DataFrame, readings: pd.Series) -> dict:
    """Score the 5-minute curve per lead time, on readings that also exist in the day copied."""
    rows = []
    for lead, day, r in _full_days(results):
        times = pd.date_range(day, periods=288, freq="5min")
        actual = readings.reindex(times).to_numpy()
        copy = readings.reindex(times - lead * DAY).to_numpy()
        known = ~np.isnan(actual) & ~np.isnan(copy)
        if known.any():
            curve = five_minute_curve(r["predicted"].to_numpy())
            rows.append((lead, *(np.abs(v[known] / actual[known] - 1).mean() * 100 for v in (curve, copy))))
    rows = pd.DataFrame(rows, columns=["lead", "error", "copy"])
    return {
        str(lead): {
            "days": len(r), "mape": round(float(r["error"].mean()), 2),
            "mape_copy_latest_day": round(float(r["copy"].mean()), 2),
            "days_better_than_copy_latest_day": int((r["error"] < r["copy"]).sum()),
        } for lead, r in rows.groupby("lead")
    }


def save_if_better(model, path: Path) -> bool:
    tomorrow = model.metrics["1"]
    if tomorrow["mape"] >= tomorrow["mape_copy_latest_day"]:
        logger.error(f"Not saved: {tomorrow['mape']}% is no better than copying the latest day "
                     f"({tomorrow['mape_copy_latest_day']}%)")
        return False
    model.save(path)
    logger.info(f"Saved to {path}")
    return True


def train_day_ahead(backtest_days: int = 356, jobs: int = 1, path: Path = MODEL_DIR,
                    results_path: Path | None = None) -> bool:
    """Backtest on the last `backtest_days`, then train on everything and save."""
    with get_session() as session:
        readings = load_readings(session)
        weather = load_weather(session)
        holidays = load_holidays(session)
    demand = hourly_means(readings)
    peaks = daily_peaks(readings)
    last_day = demand.index[-1].normalize()   # today is unfinished, so it is left out
    logger.info(f"{len(demand)} hours of demand, {demand.index[0]} to {demand.index[-1]}")

    edges = pd.date_range(last_day - backtest_days * DAY, last_day, periods=FOLDS + 1).normalize()
    forecasts = OpenMeteoScraper().scrape_past_forecasts(
        (edges[0] - timedelta(days=2)).date(), (last_day - DAY).date(), LEAD_DAYS)
    results, widths = backtest(demand, weather, holidays, forecasts,
                               list(zip(edges[:-1], edges[1:])), jobs=jobs)
    if results_path:
        results.to_csv(results_path)

    model = DayAheadForecaster()
    model.holiday_effects = past_effects(demand[demand.index < last_day], holidays)
    X, y, weight = training_set(demand, weather, holidays, last_day, model.holiday_effects)
    model.fit(X, y, sample_weight=weight)
    model.band_offsets = widths
    factor = peak_factor(demand[:edges[0] - HOUR], peaks)
    peak_scores, model.peak_widths = score_peaks(results, peaks, factor)
    model.peak_factor = peak_factor(demand, peaks)
    model.metrics = summarise(results) | {
        "daily_peak": peak_scores, "five_minute": score_readings(results, readings),
        "backtest_from": str(edges[0].date()), "backtest_to": str((last_day - DAY).date()),
        "trained_through": str((last_day - DAY).date()), "n_train": len(X),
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
    ap.add_argument("--results", type=Path, help="write the hourly backtest results to this CSV")
    args = ap.parse_args()
    raise SystemExit(0 if train_day_ahead(args.backtest_days, args.jobs, args.out, args.results) else 1)
