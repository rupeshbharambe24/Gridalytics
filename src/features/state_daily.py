"""Features for forecasting a state's daily peak demand days ahead.

Each row pairs a target day with an origin: the last day whose peak is known when
the forecast is made. No peak after the origin is used. Training, backtests and
live forecasts all call build_features(). As in day_ahead.py, the forecast is
relative to `base_mw`, the latest known peak.
"""

import numpy as np
import pandas as pd

DAY = pd.Timedelta(days=1)
WEATHER = ["temp_max", "temp_min", "temp_mean", "dew", "rain", "sun", "cloud", "wind"]


def daily_weather(hourly: pd.DataFrame) -> pd.DataFrame:
    """One row per day from hourly weather with weather_hourly column names."""
    by_day = hourly.groupby(hourly.index.normalize())
    temp = by_day["temperature_2m"]
    return pd.DataFrame({
        "temp_max": temp.max(), "temp_min": temp.min(), "temp_mean": temp.mean(),
        "dew": by_day["dew_point_2m"].mean(), "rain": by_day["precipitation_mm"].sum(min_count=1),
        "sun": by_day["shortwave_radiation"].mean(), "cloud": by_day["cloud_cover_pct"].mean(),
        "wind": by_day["wind_speed_10m"].mean(),
    })


def build_features(
    peaks: pd.Series,
    weather: pd.DataFrame,
    effect: pd.Series,
    targets: pd.DatetimeIndex,
    origins: pd.DatetimeIndex,
    state: int = 0,
    target_weather: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """One row per (target, origin) pair of one state, indexed by target.

    Args:
        peaks: daily peak demand (MW) by day; missing days may be absent.
        weather: from daily_weather(), covering the history and, as a forecast, the targets.
        effect: expected effect (log change) of every holiday, by date.
        state: number of the state, for a model that serves several.
        target_weather: weather to use at the target instead of `weather`.
            Backtests pass the forecast that was available at the time.
    """
    grid = pd.date_range(min(peaks.index[0], targets.min()), max(peaks.index[-1], targets.max()))
    n = len(grid)
    t, o = grid.get_indexer(targets), grid.get_indexer(origins)

    def at(values: np.ndarray, pos: np.ndarray) -> np.ndarray:
        ok = (pos >= 0) & (pos < n)
        return np.where(ok, values[np.where(ok, pos, 0)], np.nan)

    def mean(values: np.ndarray, days: int, need: int) -> np.ndarray:
        """Mean over the `days` ending at each day."""
        return pd.Series(values).rolling(days, min_periods=need).mean().to_numpy()

    log = np.log(peaks.reindex(grid).to_numpy(dtype=float))
    base = o
    for _ in range(4):  # the latest day known, going further back over gaps
        base = np.where(np.isnan(at(log, base)), base - 1, base)
    ahead = t - base
    week = t - 7 * np.ceil(ahead / 7).astype(int)  # same weekday in the latest known week
    level = at(log, base)
    week_mean, month_mean = mean(log, 7, 4), mean(log, 28, 15)
    change = np.abs(np.diff(log, prepend=np.nan))
    dow = grid.dayofweek.to_numpy(dtype=float)

    f = {
        "base_mw": np.exp(level),
        "days_ahead": ahead,
        "state": np.full(len(t), state),
        "day_before": at(log, base - 1) - level,
        "two_days_before": at(log, base - 2) - level,
        "week_mean": at(week_mean, base) - level,
        "month_mean": at(month_mean, base) - level,
        "last_week": at(log, week) - level,
        "two_weeks_ago": at(log, week - 7) - level,
        "three_weeks_ago": at(log, week - 14) - level,
        # how demand moved over the same step one and two weeks earlier
        "last_week_change": at(log, week) - at(log, week - ahead),
        "two_weeks_ago_change": at(log, week - 7) - at(log, week - 7 - ahead),
        # where this time of year stood last year, against the base day then
        "last_year": at(week_mean, t - 361) - at(week_mean, base - 364),
        "usual_change": at(mean(change, 60, 20), base),
        "dayofweek": at(dow, t),
        "base_dayofweek": at(dow, base),
        "dayofyear": targets.dayofyear.to_numpy(),
    }

    # What each holiday usually does here, on the target day and the days compared with.
    def effect_on(days: pd.DatetimeIndex) -> np.ndarray:
        return effect.reindex(days).fillna(0.0).to_numpy()

    base_days, week_days = targets - ahead * DAY, targets - (t - week) * DAY
    for name, days in (("", targets), ("base_", base_days), ("week_", week_days)):
        f[f"{name}holiday"] = days.isin(effect.index)
        f[f"{name}effect"] = effect_on(days)
    f["effect_yesterday"], f["effect_tomorrow"] = effect_on(targets - DAY), effect_on(targets + DAY)

    past = weather.reindex(grid)
    future = past if target_weather is None else target_weather.reindex(grid)
    for name in WEATHER:
        p, x = past[name].to_numpy(dtype=float), future[name].to_numpy(dtype=float)
        f[name] = at(x, t)
        f[f"{name}_vs_base"] = f[name] - at(p, base)
        if name in ("temp_max", "temp_min", "dew"):
            f[f"{name}_vs_week"] = f[name] - at(p, week)
            f[f"{name}_vs_week_mean"] = f[name] - at(mean(p, 7, 4), base)
    # heat builds up in buildings from one day to the next
    p, x = past["temp_mean"].to_numpy(dtype=float), future["temp_mean"].to_numpy(dtype=float)
    f["temp_2d"] = (at(x, t) + at(x, t - 1)) / 2
    f["temp_2d_vs_base"] = f["temp_2d"] - (at(p, base) + at(p, base - 1)) / 2

    # Rounded because running means depend, in the last digits, on where the data starts.
    return pd.DataFrame(f, index=targets).astype(float).round(8)
