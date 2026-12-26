"""Features for forecasting hourly demand hours or days ahead.

Each row pairs a target hour with an origin: the last hour whose demand is known
when the forecast is made. Demand after the origin is never used. Training,
backtests and live forecasts all call build_features(), so the model is not
served features that were computed differently from the ones it learned.

The forecast is expressed relative to `base_mw`, the most recent known demand at
the same hour of day. Predicting nothing but the base is "copy yesterday".
"""

import numpy as np
import pandas as pd

from src.features.holiday_effects import expected_effects, festival_effect, named_holidays, typical_effect

WEATHER = {
    "temp": "temperature_2m", "humidity": "relative_humidity_2m", "dew": "dew_point_2m",
    "cloud": "cloud_cover_pct", "wind": "wind_speed_10m", "solar": "shortwave_radiation",
}


def build_features(
    demand: pd.Series,
    weather: pd.DataFrame,
    holidays: pd.DataFrame,
    targets: pd.DatetimeIndex,
    origins: pd.DatetimeIndex,
    effects: pd.DataFrame | None = None,
    is_holiday: bool | str | None = None,
    target_weather: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """One row per (target, origin) pair, indexed by target.

    Args:
        demand: hourly mean demand (MW); missing hours may be absent.
        weather: hourly weather with weather_hourly column names, covering
            the history and, as a forecast, the targets.
        holidays: date, name, type and category columns, as from load_holidays().
        effects: what holidays did in the past, from past_effects(). Must not
            include anything from after the origins.
        is_holiday: what-if for the target day: True makes it a typical public
            holiday, a name ("Holi") makes it that festival, False an ordinary day.
        target_weather: weather to use at the target instead of `weather`.
            Backtests pass the forecast that was available at the time.
    """
    grid = pd.date_range(min(demand.index[0], targets.min()), max(demand.index[-1], targets.max()), freq="h")
    n = len(grid)
    t = grid.get_indexer(targets)
    o = grid.get_indexer(origins)

    def at(values: np.ndarray, pos: np.ndarray) -> np.ndarray:
        out = np.full(len(pos), np.nan)
        ok = (pos >= 0) & (pos < n)
        out[ok] = values[pos[ok]]
        return out

    def mean(values: np.ndarray, hours: int, need: int) -> np.ndarray:
        """Mean over the `hours` ending at each hour."""
        return pd.Series(values).rolling(hours, min_periods=need).mean().to_numpy()

    log = np.log(demand.reindex(grid).to_numpy(dtype=float))
    ahead = t - o

    # Same hour on the latest day already known, going further back over gaps.
    base = t - 24 * np.ceil(ahead / 24).astype(int)
    for _ in range(6):
        base = np.where(np.isnan(at(log, base)), base - 24, base)
    lag = t - base
    # Same hour and weekday in the latest known week.
    week = t - 168 * np.ceil(ahead / 168).astype(int)
    log_base = at(log, base)

    day_change = log - at(log, np.arange(n) - 24)
    last_day, last_week = mean(log, 24, 18), mean(log, 168, 100)

    f = {
        "base_mw": np.exp(log_base),
        "hours_ahead": ahead,
        "base_lag_days": lag // 24,
        "day_before_base": at(log, base - 24) - log_base,
        "last_week": at(log, week) - log_base,
        "two_weeks_ago": at(log, week - 168) - log_base,
        # how demand moved over the same step one and two weeks earlier
        "last_week_change": at(log, week) - at(log, week - lag),
        "two_weeks_ago_change": at(log, week - 168) - at(log, week - 168 - lag),
        # how the hours up to the origin compare with the day before
        "origin_change_1h": at(day_change, o),
        "origin_change_3h": at(mean(day_change, 3, 2), o),
        "origin_change_24h": at(mean(day_change, 24, 18), o),
        "day_vs_week": at(last_day, o) - at(last_week, o),
        "base_vs_day": log_base - at(last_day, o),
    }

    dow = grid.dayofweek.to_numpy()
    f["hour"] = targets.hour.to_numpy()
    f["dayofweek"] = targets.dayofweek.to_numpy()
    f["base_dayofweek"] = at(dow.astype(float), base)
    f["dayofyear"] = targets.dayofyear.to_numpy()

    festival = is_holiday if isinstance(is_holiday, str) else None
    dates = pd.to_datetime(holidays["date"])
    day = grid.normalize()
    for name, mask in (
        ("national", holidays["type"] == "national"),
        ("festival", holidays["category"] == "festival"),
    ):
        flag = day.isin(dates[mask]).astype(float)
        forced = is_holiday is False or (is_holiday and name == ("festival" if festival else "national"))
        f[f"is_{name}"] = np.full(len(t), float(bool(is_holiday))) if forced else at(flag, t)
        f[f"base_{name}"] = at(flag, base)
        f[f"week_{name}"] = at(flag, week)

    # What the holiday did in other years, there and on the days compared with.
    named = named_holidays(holidays)["date"]
    expected = np.zeros(n)
    if effects is not None:
        table = expected_effects(effects, holidays)
        row = table.index.get_indexer(day)
        expected = np.where(row >= 0, table.to_numpy()[row, grid.hour], 0.0) if len(table) else expected
    f["effect"] = at(expected, t)
    if is_holiday is False:
        f["effect"] = np.zeros(len(t))
    elif festival and effects is not None:
        f["effect"] = festival_effect(effects, festival)[targets.hour]
    elif is_holiday and effects is not None:
        f["effect"] = np.where(targets.normalize().isin(named), f["effect"], typical_effect(effects)[targets.hour])
    f["effect_base"], f["effect_week"] = at(expected, base), at(expected, week)
    f["effect_change"] = f["effect"] - f["effect_base"]
    for name, days in (("yesterday", -1), ("tomorrow", 1)):
        f[f"holiday_{name}"] = (targets.normalize() + pd.Timedelta(days=days)).isin(named)

    past = weather.reindex(grid)
    future = past if target_weather is None else target_weather.reindex(grid)
    for name, col in WEATHER.items():
        p, x = past[col].to_numpy(dtype=float), future[col].to_numpy(dtype=float)
        f[name] = at(x, t)
        f[f"{name}_vs_base"] = f[name] - at(p, base)
        if name in ("temp", "dew", "solar"):
            f[f"{name}_vs_week"] = f[name] - at(p, week)
        if name in ("temp", "dew"):  # heat builds up in buildings over hours
            for hours in (6, 24):
                f[f"{name}_{hours}h"] = at(mean(x, hours, hours // 2), t)
                f[f"{name}_{hours}h_vs_base"] = f[f"{name}_{hours}h"] - at(mean(p, hours, hours // 2), base)
    p, x = (w["precipitation_mm"].to_numpy(dtype=float) for w in (past, future))
    f["rain_6h"] = at(mean(x, 6, 3), t)
    f["rain_6h_vs_base"] = f["rain_6h"] - at(mean(p, 6, 3), base)

    # Running means depend on where the data starts, in the last digits. Without
    # rounding, that is enough to tip a tree split and change a forecast.
    return pd.DataFrame(f, index=targets).astype(float).round(8)
