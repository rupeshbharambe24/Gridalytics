"""How much each holiday moved demand in earlier years, hour by hour.

"It is a holiday" says little: Holi cuts Delhi's demand by a quarter and Good
Friday hardly at all. Effects are log changes against the same weekday in the
two weeks before and after, which cancels most of the season's trend.
"""

import numpy as np
import pandas as pd

HOURS = list(range(24))
DAY = pd.Timedelta(days=1)
SAME_SEASON = 60   # days; two dates this close are one celebration, not two years


def named_holidays(holidays: pd.DataFrame) -> pd.DataFrame:
    """One row per (date, name), without sporting seasons that last for weeks."""
    if holidays.empty or "name" not in holidays:
        return pd.DataFrame({"date": pd.DatetimeIndex([]), "name": [], "type": []})
    h = holidays[holidays["category"] != "sporting"][["date", "name", "type"]].copy()
    h["date"] = pd.to_datetime(h["date"])
    return h.drop_duplicates(["date", "name"]).sort_values(["date", "name"], ignore_index=True)


def past_effects(demand: pd.Series, holidays: pd.DataFrame) -> pd.DataFrame:
    """Measured effect of each past holiday: name, type, date and columns 0 to 23."""
    if demand.empty:
        return pd.DataFrame(columns=["name", "type", "date", *HOURS])
    grid = pd.date_range(demand.index[0].normalize(), demand.index[-1].normalize() + 23 * pd.Timedelta(hours=1), freq="h")
    days = pd.DataFrame(np.log(demand.reindex(grid).to_numpy(dtype=float)).reshape(-1, 24), index=grid[::24])
    past = day_effects(days, holidays)
    past[HOURS] = past[HOURS].astype(float).T.rolling(3, center=True, min_periods=1).mean().T
    return past.dropna(ignore_index=True)


def day_effects(days: pd.DataFrame, holidays: pd.DataFrame) -> pd.DataFrame:
    """Measured effect of each past holiday on `days`: log demand, one row per day.

    Returns name, type and date, followed by the columns of `days`.
    """
    named = named_holidays(holidays)
    ordinary = days[~days.index.isin(named["date"])].dropna(how="all")
    rows = []
    for h in named[named["date"].isin(days.index)].itertuples():
        before, after = ([d for d in (h.date + k * 7 * DAY for k in weeks) if d in ordinary.index]
                         for weeks in ((-2, -1), (1, 2)))
        if before and after:
            rows.append([h.name, h.type, h.date, *(days.loc[h.date] - ordinary.loc[before + after].mean())])
    return pd.DataFrame(rows, columns=["name", "type", "date", *days.columns])


def _values(past: pd.DataFrame) -> np.ndarray:
    return past.drop(columns=["name", "type", "date"]).to_numpy(dtype=float)


def _average(examples: np.ndarray) -> np.ndarray:
    """Mean effect, pulled towards zero when there are few examples."""
    return examples.sum(axis=0) / (len(examples) + 1)


def expected_effects(past: pd.DataFrame, holidays: pd.DataFrame) -> pd.DataFrame:
    """Expected effect per holiday date (rows) and column of `past`.

    Comes from the same holiday in other years. A holiday is never an example for itself, so the training rows
    get the same kind of estimate as a holiday that is still to come.
    """
    values, dates = _values(past), past["date"].to_numpy()
    examples = past.groupby("name").indices
    out = {}
    for h in named_holidays(holidays).itertuples():
        i = examples.get(h.name, np.array([], dtype=int))
        i = i[np.abs(dates[i] - np.datetime64(h.date)) > SAME_SEASON * DAY] if len(i) else i
        effect = _average(values[i])
        # two holidays on one date: the one that matters more
        if h.date not in out or np.abs(effect).sum() > np.abs(out[h.date]).sum():
            out[h.date] = effect
    return pd.DataFrame(out.values(), index=pd.DatetimeIndex(out.keys()), columns=past.columns[3:], dtype=float)


def festival_effect(past: pd.DataFrame, name: str) -> np.ndarray:
    """Expected effect of a festival moved to another date, for a what-if."""
    examples = past[past["name"] == name]
    if examples.empty:
        raise ValueError(f"No past demand is known for the festival {name!r}")
    return _average(_values(examples))


def typical_effect(past: pd.DataFrame) -> np.ndarray:
    """Mean effect of a national holiday, for a what-if holiday on an ordinary day."""
    national = past[past["type"] == "national"][HOURS]
    return national.to_numpy(dtype=float).mean(axis=0) if len(national) else np.zeros(24)
