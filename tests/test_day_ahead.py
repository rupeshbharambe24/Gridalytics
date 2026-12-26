"""Day-ahead model: only data from before the forecast is made, end to end."""

import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from scripts.train_state_hourly import STATES as HOURLY_STATES
from src.data.db.models import (
    Base, DemandRecord, HolidayRecord, PredictionLog, PredictionLogHourly, WeatherRecord,
)
from src.features.day_ahead import build_features
from src.models.day_ahead_model import DayAheadForecaster

START = pd.Timestamp("2026-06-01")
HOURS = 24 * 60
NO_HOLIDAYS = pd.DataFrame(columns=["date", "type", "category"])


def temperature(ts):
    """Daily cycle on a level that moves from day to day."""
    return 28 + 6 * np.sin((ts.hour - 9) * np.pi / 12) + 4 * np.sin(ts.dayofyear * 1.3)


def make_weather(periods=HOURS + 24 * 10):
    idx = pd.date_range(START, periods=periods, freq="h")
    return pd.DataFrame({
        "temperature_2m": temperature(idx), "relative_humidity_2m": 50.0, "dew_point_2m": 15.0,
        "precipitation_mm": 0.0, "cloud_cover_pct": 20.0, "wind_speed_10m": 8.0,
        "shortwave_radiation": 200.0,
    }, index=idx)


def make_demand(periods=HOURS):
    """3000 MW, +20% in the afternoon, and 3% per degree."""
    idx = pd.date_range(START, periods=periods, freq="h")
    shape = 1 + 0.2 * np.sin((idx.hour - 9) * np.pi / 12)
    return pd.Series(3000 * shape * np.exp(0.03 * (temperature(idx) - 28)), index=idx)


def feats(demand, weather, target, origin, **kw):
    return build_features(demand, weather, kw.pop("holidays", NO_HOLIDAYS),
                          pd.DatetimeIndex([target]), pd.DatetimeIndex([origin]), **kw).iloc[0]


class TestFeatures:
    TARGET = pd.Timestamp("2026-07-20 18:00")
    ORIGIN = pd.Timestamp("2026-07-19 22:00")

    def test_nothing_after_the_origin_is_used(self):
        demand, weather = make_demand(), make_weather()
        before = feats(demand, weather, self.TARGET, self.ORIGIN)
        demand[demand.index > self.ORIGIN] = 9999.0
        after = feats(demand, weather, self.TARGET, self.ORIGIN)
        pd.testing.assert_series_equal(before, after)

    def test_base_is_yesterday_when_that_hour_has_passed(self):
        demand = make_demand()
        demand[pd.Timestamp("2026-07-19 18:00")] = 4321.0
        assert feats(demand, make_weather(), self.TARGET, self.ORIGIN).base_mw == pytest.approx(4321.0)

    def test_base_is_two_days_back_when_yesterday_is_not_over(self):
        demand = make_demand()
        demand[pd.Timestamp("2026-07-18 18:00")] = 4321.0
        origin = pd.Timestamp("2026-07-19 09:00")
        assert feats(demand, make_weather(), self.TARGET, origin).base_mw == pytest.approx(4321.0)

    def test_missing_reading_falls_back_a_day(self):
        demand = make_demand().drop(pd.Timestamp("2026-07-19 18:00"))
        demand[pd.Timestamp("2026-07-18 18:00")] = 4321.0
        assert feats(demand, make_weather(), self.TARGET, self.ORIGIN).base_mw == pytest.approx(4321.0)

    def test_same_features_in_training_and_live(self):
        """Training sees years at once, a live forecast sees a few weeks.

        Exactly the same: a difference in the last digit can tip a tree split.
        """
        demand, weather = make_demand(), make_weather().round(1)  # as Open-Meteo reports it
        targets = pd.date_range("2026-07-12", periods=240, freq="h")
        origins = targets - pd.Timedelta(hours=20)
        bulk = build_features(demand, weather, NO_HOLIDAYS, targets, origins)
        recent = pd.Timestamp("2026-06-07")
        live = build_features(demand[recent:], weather[recent:], NO_HOLIDAYS, targets, origins)
        assert bulk.notna().all().all()
        pd.testing.assert_frame_equal(bulk, live, check_exact=True)

    def test_holiday_can_be_forced_on_and_off(self):
        hol = pd.DataFrame({"date": [date(2026, 7, 20)], "type": ["national"], "category": ["government"]})
        args = (make_demand(), make_weather(), self.TARGET, self.ORIGIN)
        assert feats(*args, holidays=hol).is_national == 1
        assert feats(*args, holidays=hol, is_holiday=False).is_national == 0
        assert feats(*args, is_holiday=True).is_national == 1


@pytest.fixture(scope="module")
def model():
    demand, weather = make_demand(), make_weather()
    targets = pd.DatetimeIndex(np.repeat(demand.index[24 * 20:].values, 2))
    lead = np.tile([10, 30], len(targets) // 2)
    X = build_features(demand, weather, NO_HOLIDAYS, targets, targets - pd.to_timedelta(lead, unit="h"))
    m = DayAheadForecaster(params={"min_child_samples": 5}, rounds=150)
    m.fit(X, pd.Series(demand[targets].values, index=targets))
    return m


class TestModel:
    def _day(self):
        demand, weather = make_demand(), make_weather()
        t = pd.date_range("2026-07-30", periods=24, freq="h")
        origin = pd.DatetimeIndex([pd.Timestamp("2026-07-29 23:00")] * 24)
        return build_features(demand[:origin[0]], weather, NO_HOLIDAYS, t, origin), demand[t].values

    def test_learns_the_effect_of_temperature(self, model):
        """Copying the base is wrong here because the temperature level moved."""
        X, actual = self._day()
        model_error = np.abs(model.predict(X) / actual - 1).mean()
        copy_error = np.abs(X.base_mw.values / actual - 1).mean()
        assert copy_error > 0.03
        assert model_error < copy_error / 3

    def test_save_and_load_give_the_same_forecast(self, model, tmp_path, monkeypatch):
        X, _ = self._day()
        monkeypatch.setattr(model, "peak_factor", 1.013)
        monkeypatch.setattr(model, "peak_widths", [0.05, 0.08, 0.10, 0.20])
        model.save(tmp_path / "m")
        loaded = DayAheadForecaster.load(tmp_path / "m")
        assert (loaded.peak_factor, loaded.peak_widths) == (model.peak_factor, model.peak_widths)
        for a, b in zip(model.predict_interval(X), loaded.predict_interval(X)):
            np.testing.assert_allclose(a, b)
        assert loaded.feature_names == model.feature_names

    def test_calibration_makes_the_band_cover_90_percent(self, model):
        X, _ = self._day()
        rng = np.random.default_rng(1)
        X = pd.concat([X] * 50)
        y = model.predict(X) * np.exp(rng.normal(0, 0.05, len(X)))  # far noisier than training
        m = DayAheadForecaster.__new__(DayAheadForecaster)
        m.__dict__.update(model.__dict__)
        m.band_offsets = list(model.band_offsets)
        _, lo, hi = m.predict_interval(X)
        assert ((y >= lo) & (y <= hi)).mean() < 0.6
        m.calibrate(X, y)
        _, lo, hi = m.predict_interval(X)
        assert ((y >= lo) & (y <= hi)).mean() == pytest.approx(0.90, abs=0.02)


@pytest.fixture
def session():
    engine = create_engine(
        "sqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    s.bulk_insert_mappings(DemandRecord, [
        {"timestamp": (ts + timedelta(minutes=5 * i)).to_pydatetime(), "delhi_mw": mw}
        for ts, mw in make_demand().items() for i in range(12)
    ])
    s.bulk_insert_mappings(WeatherRecord, [
        {"timestamp": ts.to_pydatetime(), "created_at": datetime(2026, 12, 1), **row}
        for ts, row in make_weather().to_dict("index").items()
    ])
    s.commit()
    yield s
    s.close()


@pytest.fixture
def registry(monkeypatch, model):
    from src.api import model_registry
    monkeypatch.setattr(model_registry, "_models", {"hourly_day_ahead": model})
    return model_registry


# Demand in the fixture ends 2026-07-30 23:00.
TOMORROW, PAST = date(2026, 7, 31), date(2026, 7, 25)


class TestForecast:
    def test_tomorrow(self, session, model):
        from src.forecasting.future import forecast_future

        out = forecast_future("hourly", TOMORROW, model, session)
        truth = make_demand(HOURS + 24)[-24:].values
        assert out["timestamps"][0] == "2026-07-31 00:00:00" and len(out["timestamps"]) == 24
        assert np.abs(np.array(out["predicted_mw"]) / truth - 1).mean() < 0.03
        assert all(lo <= p <= hi for lo, p, hi in
                   zip(out["lower_bound_mw"], out["predicted_mw"], out["upper_bound_mw"]))

    def test_unfinished_hour_is_ignored(self, session, model):
        """Three early readings are not that hour's average."""
        from src.forecasting.future import forecast_future

        before = forecast_future("hourly", TOMORROW, model, session)
        for i in range(3):
            session.add(DemandRecord(timestamp=datetime(2026, 7, 31, 0, 5 * i), delhi_mw=9000.0))
        session.flush()
        assert forecast_future("hourly", TOMORROW, model, session)["predicted_mw"] == before["predicted_mw"]

    def test_as_of_hides_later_demand(self, session, model):
        from src.forecasting.future import forecast_future

        before = forecast_future("hourly", PAST, model, session, as_of=PAST)
        session.query(DemandRecord).filter(DemandRecord.timestamp >= datetime(2026, 7, 25)).update(
            {"delhi_mw": 9000.0})
        after = forecast_future("hourly", PAST, model, session, as_of=PAST)
        assert before["predicted_mw"] == after["predicted_mw"]

    def test_hotter_what_if_raises_demand(self, session, model):
        from src.forecasting.future import forecast_future

        base = forecast_future("hourly", TOMORROW, model, session)
        hot = forecast_future("hourly", TOMORROW, model, session, overrides={"temperature": 38.0})
        assert np.mean(hot["predicted_mw"]) > np.mean(base["predicted_mw"]) * 1.02

    def test_festival_what_if_reaches_the_model(self, session, model, monkeypatch):
        from src.forecasting import day_ahead

        asked = []

        def spy(*args, **kw):
            asked.append(kw["is_holiday"])
            return build_features(*args, **{**kw, "is_holiday": None})

        monkeypatch.setattr(day_ahead, "build_features", spy)
        for overrides in ({"festival": "Holi", "is_holiday": True}, {"festival": None, "is_holiday": True},
                          {"is_holiday": False}, {}):
            day_ahead.forecast_days(model, session, [TOMORROW], overrides)
        assert asked == ["Holi", True, False, None]

    def test_no_history_is_an_error(self, session, model):
        from src.forecasting.future import forecast_future

        session.query(DemandRecord).delete()
        with pytest.raises(ValueError, match="No historical demand"):
            forecast_future("hourly", TOMORROW, model, session)


class TestApi:
    def test_past_day_shows_what_was_forecast_the_evening_before(self, session, registry):
        from src.api.routers.forecast import _build_forecast

        before = _build_forecast("hourly", str(PAST), None, session)
        session.query(DemandRecord).filter(DemandRecord.timestamp >= datetime(2026, 7, 25)).update(
            {"delhi_mw": 9000.0})
        after = _build_forecast("hourly", str(PAST), None, session)
        assert before.model_name == "day_ahead" and before.metadata["mode"] == "historical"
        assert before.predicted_mw == after.predicted_mw

    def test_range_matches_single_days(self, session, registry):
        from src.api.routers.forecast import _build_forecast, get_forecast_range

        whole = get_forecast_range("hourly", "2026-07-28", "2026-08-01", None, session)
        single = [v for d in pd.date_range("2026-07-28", "2026-08-01")
                  for v in _build_forecast("hourly", str(d.date()), None, session).predicted_mw]
        assert whole.predicted_mw == single


class TestOtherResolutions:
    """5-minute and daily forecasts are read off the hourly one."""

    def test_daily_is_the_days_peak(self, session, model, monkeypatch):
        from src.forecasting.future import forecast_future

        monkeypatch.setattr(model, "peak_factor", 1.02)
        hourly = forecast_future("hourly", TOMORROW, model, session)
        daily = forecast_future("daily", TOMORROW, model, session)
        assert daily["timestamps"] == ["2026-07-31 00:00:00"]
        assert daily["predicted_mw"] == [pytest.approx(max(hourly["predicted_mw"]) * 1.02, abs=0.1)]

    def test_daily_interval_widens_with_lead_time(self, session, model, monkeypatch):
        from src.forecasting.future import forecast_future

        monkeypatch.setattr(model, "peak_widths", [0.05, 0.08, 0.10, 0.20])

        def width(days_ahead):
            out = forecast_future("daily", date(2026, 7, 30) + timedelta(days=days_ahead), model, session)
            return np.log(out["upper_bound_mw"][0] / out["predicted_mw"][0])

        assert [width(n) for n in (1, 2, 3, 4, 7)] == pytest.approx([0.05, 0.08, 0.10, 0.10, 0.20], abs=1e-3)

    def test_five_minute_follows_the_hourly_curve(self, session, model):
        from src.forecasting.future import forecast_future

        hourly = np.array(forecast_future("hourly", TOMORROW, model, session)["predicted_mw"])
        out = forecast_future("5min", TOMORROW, model, session)
        points = np.array(out["predicted_mw"])
        assert len(points) == 288 and out["timestamps"][1] == "2026-07-31 00:05:00"
        assert points.reshape(24, 12).mean(axis=1) == pytest.approx(hourly, rel=0.01)
        assert np.abs(np.diff(points)).max() < np.abs(np.diff(hourly)).max() / 4   # no steps
        assert all(lo <= p <= hi for lo, p, hi in zip(out["lower_bound_mw"], points, out["upper_bound_mw"]))

    def test_what_if_reaches_the_daily_forecast(self, session, model):
        from src.forecasting.future import forecast_future

        base = forecast_future("daily", TOMORROW, model, session)
        hot = forecast_future("daily", TOMORROW, model, session, overrides={"temperature": 38.0})
        assert hot["predicted_mw"][0] > base["predicted_mw"][0] * 1.02

    @pytest.mark.parametrize("resolution, per_day", [("daily", 1), ("5min", 288)])
    def test_api_range_matches_single_days(self, session, registry, resolution, per_day):
        from src.api.routers.forecast import _build_forecast, get_forecast_range

        whole = get_forecast_range(resolution, "2026-07-29", "2026-08-01", None, session)
        single = [v for d in pd.date_range("2026-07-29", "2026-08-01")
                  for v in _build_forecast(resolution, str(d.date()), None, session).predicted_mw]
        assert whole.resolution == resolution and len(whole.predicted_mw) == 4 * per_day
        assert whole.predicted_mw == single


class TestRegistry:
    @pytest.mark.parametrize("resolution", ["5min", "hourly", "daily"])
    def test_every_resolution_prefers_day_ahead(self, registry, monkeypatch, resolution):
        monkeypatch.setitem(registry._models, f"{resolution}_lightgbm", object())
        assert registry.get_model(resolution).name == "day_ahead"
        assert registry.get_model(resolution, "day_ahead").name == "day_ahead"
        assert registry.get_model(resolution, "lightgbm") is registry._models[f"{resolution}_lightgbm"]

    def test_not_mixed_into_the_one_step_ensemble(self, model, tmp_path, monkeypatch, sample_features_df):
        from src.api import model_registry
        from src.models.lightgbm_model import LightGBMForecaster

        X, y = sample_features_df.drop(columns="delhi_mw"), sample_features_df["delhi_mw"]
        one_step = LightGBMForecaster("hourly", params={"n_estimators": 5})
        one_step.fit(X, y)
        one_step.save(tmp_path / "models/hourly/lightgbm")
        model.save(tmp_path / "models/hourly/day_ahead")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(model_registry, "_models", {})
        model_registry.load_models()
        assert set(model_registry._models) == {"hourly_lightgbm", "hourly_day_ahead"}


class TestTracker:
    def test_mape_is_the_mean_hourly_error(self, session, registry):
        """Every hour 10% off, half high and half low: the daily average looks perfect."""
        from src.forecasting.tracker import fill_actuals

        session.query(DemandRecord).filter(DemandRecord.timestamp >= datetime(2026, 7, 25),
                                           DemandRecord.timestamp < datetime(2026, 7, 26)).update(
            {"delhi_mw": 4000.0})
        for h in range(24):
            session.add(PredictionLogHourly(target_date=PAST, target_hour=h, model_name="day_ahead",
                                            predicted_mw=4400.0 if h % 2 else 3600.0,
                                            predicted_lower_mw=3500.0, predicted_upper_mw=3900.0))
        session.add(PredictionLog(target_date=PAST, model_name="day_ahead",
                                  predicted_peak_mw=4400.0, predicted_avg_mw=4000.0))
        session.flush()
        log = fill_actuals(PAST, session)
        assert log.mape_pct == pytest.approx(10.0)
        assert log.mae_mw == pytest.approx(400.0)
        hour = session.query(PredictionLogHourly).filter_by(target_hour=1).one()
        assert (hour.actual_mw, hour.pct_error, hour.in_interval) == (4000.0, pytest.approx(10.0), False)

    def test_prediction_is_stored_hour_by_hour(self, session, registry):
        from src.forecasting.tracker import record_prediction

        record_prediction(TOMORROW, session)
        rows = session.query(PredictionLogHourly).order_by(PredictionLogHourly.target_hour).all()
        assert [r.target_hour for r in rows] == list(range(24))
        assert all(r.predicted_lower_mw <= r.predicted_mw <= r.predicted_upper_mw for r in rows)

    def test_every_model_logged_for_a_day_gets_actuals(self, session, registry):
        from src.forecasting.tracker import fill_actuals

        for name in ("lightgbm", "day_ahead"):
            session.add(PredictionLog(target_date=PAST, model_name=name,
                                      predicted_peak_mw=3500.0, predicted_avg_mw=3000.0))
        session.flush()
        fill_actuals(PAST, session)
        assert session.query(PredictionLog).filter(PredictionLog.actual_peak_mw.is_(None)).count() == 0


class TestTraining:
    UNTIL = pd.Timestamp("2026-07-15")

    def test_training_rows_end_before_the_cutoff(self):
        from scripts.train_day_ahead import training_set

        demand, weather = make_demand(), make_weather()
        X, y, _ = training_set(demand, weather, NO_HOLIDAYS, self.UNTIL)
        assert X.index.max() == pd.Timestamp("2026-07-14 23:00")
        assert X.hours_ahead.min() == 1 and X.hours_ahead.max() > 48
        demand[demand.index >= self.UNTIL] = 9999.0
        X2, y2, _ = training_set(demand, weather, NO_HOLIDAYS, self.UNTIL)
        pd.testing.assert_frame_equal(X, X2)
        np.testing.assert_array_equal(y, y2)

    def test_evaluation_starts_from_ten_at_night(self):
        """The nightly job runs at 23:00, when 22:00 is the last finished hour."""
        from scripts.train_day_ahead import evaluation_set

        X, actual = evaluation_set(make_demand(), make_weather(), NO_HOLIDAYS,
                                   [pd.Timestamp("2026-07-20")], 2, make_weather())
        assert X.hours_ahead.tolist() == list(range(26, 50))
        assert actual.iloc[0] == make_demand()[pd.Timestamp("2026-07-20")]

    def test_backtest_scores_the_model_against_copying(self):
        from scripts.train_day_ahead import backtest, summarise

        weather = make_weather()
        res, _ = backtest(make_demand(), weather, NO_HOLIDAYS, {1: weather},
                          [(pd.Timestamp("2026-07-10"), pd.Timestamp("2026-07-20")),
                           (pd.Timestamp("2026-07-20"), pd.Timestamp("2026-07-30"))],
                          params={"min_child_samples": 5}, rounds=100)
        day = summarise(res)["1"]
        assert day["days"] == 20
        assert day["mape"] < day["mape_copy_latest_day"]
        # the first period has no earlier errors to set its interval from
        assert res[res.index < "2026-07-20"].inside.isna().all()
        assert res[res.index >= "2026-07-20"].inside.notna().all()

    def test_peaks_and_five_minute_values_are_scored(self):
        from scripts.train_day_ahead import score_peaks, score_readings

        hours = pd.date_range("2026-07-10", periods=24 * 20, freq="h")
        readings = pd.Series(3000.0, index=pd.date_range("2026-07-09", periods=288 * 21, freq="5min"))
        readings[readings.index.hour == 15] = 5000.0
        readings["2026-07-09 15:00":"2026-07-09 15:55"] = 4000.0   # copying it: 20% low on the first day
        results = pd.DataFrame({"fold": ["a"] * 240 + ["b"] * 240, "lead_days": 1, "predicted": 3000.0}, index=hours)
        results.loc[hours.hour == 15, "predicted"] = 5500.0
        peaks = readings.resample("1D").max()

        score, widths = score_peaks(results, peaks, factor=1.0)
        assert score["1"]["mape"] == 10.0 and score["1"]["mape_copy_latest_day"] == 1.0
        assert score["1"]["days"] == 20 and score["1"]["days_better_than_copy_latest_day"] == 1
        assert score["1"]["interval_90_coverage_pct"] == 100.0
        assert widths == pytest.approx([np.log(1.1)] * 4)

        score = score_readings(results, readings)
        assert score["1"]["days"] == 20 and 0 < score["1"]["mape"] < 3

    def test_five_minute_peak_is_above_the_hourly_mean(self):
        from scripts.train_day_ahead import daily_peaks, peak_factor

        readings = pd.Series(3000.0, index=pd.date_range("2026-07-09", periods=288 * 3, freq="5min"))
        readings["2026-07-09 15:30"] = 3300.0
        readings["2026-07-10 15:30"] = 3300.0
        readings = readings[:-100]   # the last day is unfinished
        peaks = daily_peaks(readings)
        assert peaks.tolist() == [3300.0, 3300.0]
        hourly = readings.resample("1h").mean()
        assert peak_factor(hourly, peaks) == pytest.approx(3300 / 3025)

    def test_worse_than_copying_is_not_saved(self, tmp_path):
        from scripts.train_day_ahead import save_if_better

        class Model:
            metrics = {"1": {"mape": 4.0, "mape_copy_latest_day": 3.5}}

            def save(self, path):
                raise AssertionError("saved")

        assert save_if_better(Model(), tmp_path) is False


def test_the_repository_has_every_file_the_served_models_need():
    """A file that is only on the PC that trained the model passes every other test."""
    root = Path(__file__).resolve().parent.parent
    tracked = set(subprocess.run(["git", "ls-files", "models"], cwd=root, capture_output=True, text=True,
                                 check=True).stdout.splitlines())
    folders = ["models/hourly/day_ahead", "models/states_daily",
               *(f"models/states/{state}/hourly" for state in HOURLY_STATES)]
    needed = [*DayAheadForecaster.FILES.values(), DayAheadForecaster.EFFECTS_FILE, "meta.json"]
    assert [f"{folder}/{file}" for folder in folders for file in needed if f"{folder}/{file}" not in tracked] == []
