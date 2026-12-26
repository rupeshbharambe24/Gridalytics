"""Hourly demand model for forecasts made hours or days in advance."""

import json
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from src.features.holiday_effects import HOURS, past_effects

from .base import BaseForecaster

DEFAULT_PARAMS = {
    "learning_rate": 0.08,
    "num_leaves": 31,
    "max_bin": 127,
    "min_child_samples": 100,
    "feature_fraction": 0.6,
    "bagging_fraction": 0.7,
    "bagging_freq": 1,
    "lambda_l2": 5.0,
    "seed": 42,
    "verbose": -1,
}

# The interval is widened separately for each of these lead times (hours).
BANDS = (24, 48, 120)
# Likewise the interval of the day's peak, for these lead times (days).
PEAK_BANDS = (1, 2, 4)


class DayAheadForecaster(BaseForecaster):
    """LightGBM on features from src.features.day_ahead.build_features().

    Learns the relative change from `base_mw`, the latest known demand at the
    same hour of day, so with nothing learned it repeats the latest known day.
    The 90% interval comes from 5% and 95% quantile models, widened by
    calibrate() to hold on forecasts the model was not trained on.
    """

    LEAD, BANDS = "hours_ahead", BANDS
    CATEGORICAL: list[str] = []
    FILES = {"point": "model.txt", "lower": "model_lower.txt", "upper": "model_upper.txt"}
    EFFECTS_FILE = "holiday_effects.csv"
    OBJECTIVES = {
        "point": {"objective": "regression_l1"},
        "lower": {"objective": "quantile", "alpha": 0.05},
        "upper": {"objective": "quantile", "alpha": 0.95},
    }

    def __init__(self, resolution: str = "hourly", params: dict | None = None, rounds: int = 300):
        super().__init__(resolution=resolution, name="day_ahead")
        self.params = {**DEFAULT_PARAMS, **(params or {})}
        self.rounds = rounds
        self.boosters: dict[str, lgb.Booster] = {}
        self.feature_names: list[str] = []
        self.band_offsets = [0.0] * (len(self.BANDS) + 1)
        self.peak_factor = 1.0    # highest 5-minute reading / highest hourly mean
        self.peak_widths = [0.0] * (len(PEAK_BANDS) + 1)
        self.delay = 0            # whole days between a reading and its publication
        self.metrics: dict = {}
        # What past holidays did to demand; build_features() needs it to forecast.
        self.holiday_effects = past_effects(pd.Series(dtype=float), pd.DataFrame())

    def fit(self, X_train, y_train, X_val=None, y_val=None, sample_weight=None) -> dict:
        self.feature_names = list(X_train.columns)
        change = np.log(np.asarray(y_train, dtype=float) / X_train["base_mw"].to_numpy())
        data = lgb.Dataset(X_train, change, weight=sample_weight,
                           categorical_feature=self.CATEGORICAL, params={"max_bin": self.params["max_bin"]})
        for part, objective in self.OBJECTIVES.items():
            self.boosters[part] = lgb.train({**self.params, **objective}, data, self.rounds)
        self.is_fitted = True
        if X_val is not None:
            self.calibrate(X_val, y_val)
        return {"n_train": len(X_train), "n_features": len(self.feature_names)}

    def _mw(self, part: str, X: pd.DataFrame, offset=0.0) -> np.ndarray:
        change = self.boosters[part].predict(X[self.feature_names])
        return X["base_mw"].to_numpy() * np.exp(change + offset)

    def _band(self, X: pd.DataFrame) -> np.ndarray:
        return np.searchsorted(self.BANDS, X[self.LEAD].to_numpy())

    def interval_misses(self, X: pd.DataFrame, y) -> np.ndarray:
        """How far each outcome fell outside the raw interval (negative: inside)."""
        change = np.log(np.asarray(y, dtype=float) / X["base_mw"].to_numpy())
        lower = self.boosters["lower"].predict(X[self.feature_names])
        upper = self.boosters["upper"].predict(X[self.feature_names])
        return np.maximum(lower - change, change - upper)

    def set_widths(self, X: pd.DataFrame, misses: np.ndarray) -> None:
        """Widen the interval so it would have held 90% of these outcomes.

        A lead time without outcomes takes the width of the next shorter one.
        """
        band = self._band(X)
        for i in range(len(self.band_offsets)):
            if (band == i).any():
                self.band_offsets[i] = float(np.quantile(misses[band == i], 0.90))
            elif i:
                self.band_offsets[i] = self.band_offsets[i - 1]

    def calibrate(self, X: pd.DataFrame, y) -> None:
        """Set the interval width from outcomes this model was not trained on."""
        self.set_widths(X, self.interval_misses(X, y))

    def predict(self, X: pd.DataFrame) -> np.ndarray:
        return self._mw("point", X)

    def predict_interval(self, X: pd.DataFrame, alpha: float = 0.10):
        point = self.predict(X)
        widen = np.asarray(self.band_offsets)[self._band(X)]
        lower = np.minimum(self._mw("lower", X, -widen), point)
        upper = np.maximum(self._mw("upper", X, widen), point)
        return point, lower, upper

    def predict_peak(self, hourly: np.ndarray, lead_days: int) -> tuple[float, float, float]:
        """The day's peak and its 90% interval, from that day's hourly forecast."""
        peak = float(np.max(hourly)) * self.peak_factor
        width = self.peak_widths[np.searchsorted(PEAK_BANDS, lead_days)]
        return peak, peak * np.exp(-width), peak * np.exp(width)

    def save(self, path: str | Path) -> None:
        path = Path(path)
        path.mkdir(parents=True, exist_ok=True)
        for part, file in self.FILES.items():
            self.boosters[part].save_model(str(path / file))
        meta = {
            "name": self.name, "resolution": self.resolution, "feature_names": self.feature_names,
            "params": self.params, "rounds": self.rounds, "band_offsets": self.band_offsets,
            "peak_factor": self.peak_factor, "peak_widths": self.peak_widths, "delay": self.delay, "metrics": self.metrics,
            **self._extra_meta(),
        }
        self.holiday_effects.round(5).to_csv(path / self.EFFECTS_FILE, index=False, lineterminator="\n")
        (path / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> "DayAheadForecaster":
        path = Path(path)
        meta = json.loads((path / "meta.json").read_text(encoding="utf-8"))
        model = cls(meta["resolution"], meta["params"], meta["rounds"])
        model.feature_names = meta["feature_names"]
        model.band_offsets = meta["band_offsets"]
        model.peak_factor, model.peak_widths = meta["peak_factor"], meta["peak_widths"]
        model.metrics, model.delay = meta["metrics"], meta.get("delay", 0)
        model.boosters = {p: lgb.Booster(model_file=str(path / f)) for p, f in cls.FILES.items()}
        effects = pd.read_csv(path / cls.EFFECTS_FILE, parse_dates=["date"])
        model.holiday_effects = effects.rename(columns={str(h): h for h in HOURS})
        model._read_extra(meta)
        model.is_fitted = True
        return model

    def _extra_meta(self) -> dict:
        """More to save, for subclasses."""
        return {}

    def _read_extra(self, meta: dict) -> None:
        pass

    def get_feature_importance(self) -> pd.Series:
        gain = self.boosters["point"].feature_importance("gain")
        return pd.Series(gain, index=self.feature_names).sort_values(ascending=False)

    def get_params(self) -> dict:
        return {"name": self.name, "resolution": self.resolution, "rounds": self.rounds, **self.params}
