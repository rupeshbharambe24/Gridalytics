"""One model for the daily peak demand of every state."""

import pandas as pd

from .day_ahead_model import DayAheadForecaster


class StateDailyForecaster(DayAheadForecaster):
    """DayAheadForecaster on features from src.features.state_daily.build_features().

    All states are learned together, each known by its place in `states`, so states
    learn from each other what heat, weekends and holidays do. `holiday_effects`
    holds the expected effect of every holiday in every state: state, date, effect.
    """

    LEAD, BANDS = "days_ahead", (2, 3, 5)
    CATEGORICAL = ["state"]
    PARAMS = {"learning_rate": 0.05, "min_child_samples": 60}

    def __init__(self, resolution: str = "daily", params: dict | None = None, rounds: int = 400,
                 states: list[str] | None = None):
        super().__init__(resolution, {**self.PARAMS, **(params or {})}, rounds)
        self.name = "state_daily"
        self.states = list(states or [])
        self.holiday_effects = pd.DataFrame({"state": [], "date": pd.DatetimeIndex([]), "effect": []})

    def effect(self, state: str) -> pd.Series:
        """Expected effect of each of the state's holidays, by date."""
        rows = self.holiday_effects[self.holiday_effects["state"] == state]
        return rows.set_index("date")["effect"]

    def _extra_meta(self) -> dict:
        return {"states": self.states}

    def _read_extra(self, meta: dict) -> None:
        self.states = meta["states"]
