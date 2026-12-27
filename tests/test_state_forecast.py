"""Daily peak forecasts for every state, from one model."""

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.data.db.models import Base, StatePSPDaily
from src.data.scrapers.holidays import state_holidays
from src.data.scrapers.states import WEATHER_POINTS
from src.data.scrapers.state_fallback import NLDC_STATES
from src.features.holiday_effects import day_effects, expected_effects
from src.features.state_daily import build_features, daily_weather
from src.forecasting import state_daily as live
from src.models.state_daily_model import StateDailyForecaster
from scripts.train_state_daily import STATES, backtest, holiday_table, training_set

DAY = pd.Timedelta(days=1)
D = pd.Timestamp


@pytest.fixture(scope="module")
def world():
    """Two years of two states whose peak follows the weekday and the temperature."""
    days = pd.date_range("2024-01-01", "2026-01-31")
    rng = np.random.default_rng(0)
    peaks, weather = {}, {}
    for i, state in enumerate(("haryana", "kerala")):
        temp = 25 + 8 * np.sin(np.arange(len(days)) / 58) + rng.normal(0, 2, len(days))
        hours = pd.date_range(days[0], periods=24 * len(days), freq="h")
        weather[state] = pd.DataFrame({
            "temperature_2m": np.repeat(temp, 24) + np.tile(np.sin(np.arange(24) / 4), len(days)),
            "relative_humidity_2m": 60.0, "dew_point_2m": 15.0, "precipitation_mm": 0.1, "cloud_cover_pct": 20.0,
            "wind_speed_10m": 5.0, "shortwave_radiation": 200.0}, index=hours)
        peaks[state] = (4000 + 5000 * i) * (1 + 0.02 * (temp - 25)) * np.where(days.dayofweek == 6, 0.9, 1.0)
    return pd.DataFrame(peaks, index=days), weather


NO_HOLIDAYS = pd.Series(dtype=float, index=pd.DatetimeIndex([]))


def features(world, targets, origins, state="haryana", peaks=None, **kwargs):
    p, w = world
    return build_features((p if peaks is None else peaks)[state], daily_weather(w[state]), NO_HOLIDAYS,
                          pd.DatetimeIndex(targets), pd.DatetimeIndex(origins), **kwargs)


class TestCalendar:
    def test_each_state_has_its_own_festivals(self):
        names = {s: set(state_holidays(s, 2026, 2026)["name"]) for s in ("tamil_nadu", "kerala", "assam", "haryana")}
        assert "Pongal" in names["tamil_nadu"] and "Pongal" not in names["haryana"]
        assert any("Onam" in n for n in names["kerala"])
        assert "Magh Bihu" in names["assam"]
        assert all({"Diwali", "Holi", "Republic Day"} <= n for n in names.values())

    def test_a_holiday_is_listed_once_a_day(self):
        h = state_holidays("tamil_nadu", 2025, 2026)
        assert not h.duplicated(["date", "name"]).any()

    def test_every_state_has_a_place_for_its_weather(self):
        assert set(NLDC_STATES) <= set(WEATHER_POINTS) | {"delhi"}
        assert set(STATES) == set(NLDC_STATES) - {"delhi"}


def test_a_festivals_effect_is_learned_from_other_years():
    days = pd.date_range("2023-01-01", "2026-03-01")
    peaks = pd.Series(100.0, index=days)
    holidays = pd.DataFrame({"date": [D(f"{y}-01-14") for y in (2023, 2024, 2025, 2026)], "name": "Pongal",
                             "type": "state", "category": "festival"})
    peaks[holidays["date"][:3]] = 80.0
    past = day_effects(np.log(peaks[:"2025-12-31"]).to_frame("peak"), holidays)
    expected = expected_effects(past, holidays)["peak"]
    # three earlier examples of log(0.8), pulled towards zero: 3/4 of it
    assert expected[D("2026-01-14")] == pytest.approx(np.log(0.8) * 3 / 4)


class TestFeatures:
    def test_nothing_after_the_origin_is_used(self, world):
        peaks = world[0].copy()
        before = features(world, ["2025-06-10"], ["2025-06-08"])
        peaks.loc["2025-06-09":] = 1.0
        pd.testing.assert_frame_equal(before, features(world, ["2025-06-10"], ["2025-06-08"], peaks=peaks))

    def test_base_is_the_latest_known_day(self, world):
        peaks = world[0].copy()
        peaks.loc["2025-06-08"] = np.nan
        row = features(world, ["2025-06-10"], ["2025-06-08"], peaks=peaks).iloc[0]
        assert row["base_mw"] == pytest.approx(peaks.loc["2025-06-07", "haryana"])
        assert row["days_ahead"] == 3

    def test_only_the_target_uses_the_weather_forecast(self, world):
        forecast = daily_weather(world[1]["haryana"]) + 5
        a = features(world, ["2025-06-10"], ["2025-06-08"]).iloc[0]
        b = features(world, ["2025-06-10"], ["2025-06-08"], target_weather=forecast).iloc[0]
        assert b["temp_max"] - a["temp_max"] == pytest.approx(5)
        assert b["temp_max_vs_base"] - a["temp_max_vs_base"] == pytest.approx(5)

    def test_history_length_does_not_change_a_forecast(self, world):
        """Live forecasts load less history than training does."""
        full = features(world, ["2026-01-20"], ["2026-01-18"])
        short = features(world, ["2026-01-20"], ["2026-01-18"], peaks=world[0]["2024-10-01":])
        pd.testing.assert_frame_equal(full, short)


@pytest.fixture(scope="module")
def model(world):
    peaks, weather = world
    until = D("2025-12-01")
    daily = {s: daily_weather(w) for s, w in weather.items()}
    m = StateDailyForecaster(states=["haryana", "kerala"], rounds=60)
    m.holiday_effects = holiday_table(peaks[:until - DAY], ["haryana", "kerala"], 2026)
    X, y, weight = training_set(peaks, daily, m, until)
    assert X.index.max() < until
    m.fit(X, y, sample_weight=weight)
    m.metrics = {"states": {"haryana": {"mape": 2.0}}}
    return m


class TestModel:
    def test_learns_weekday_and_temperature(self, world, model):
        targets = pd.date_range("2025-12-03", "2026-01-30")
        X = features(world, targets, targets - 2 * DAY)
        actual = world[0]["haryana"][targets].to_numpy()
        error = np.abs(model.predict(X) / actual - 1).mean()
        assert error < 0.6 * np.abs(X["base_mw"].to_numpy() / actual - 1).mean()

    def test_saved_model_gives_the_same_forecast(self, world, model, tmp_path):
        model.save(tmp_path)
        loaded = StateDailyForecaster.load(tmp_path)
        X = features(world, ["2026-01-20", "2026-01-25"], ["2026-01-18", "2026-01-18"])
        for a, b in zip(model.predict_interval(X), loaded.predict_interval(X)):
            np.testing.assert_allclose(a, b)
        assert loaded.states == ["haryana", "kerala"]
        assert loaded.effect("haryana").equals(model.effect("haryana").round(5))


@pytest.fixture
def session(world):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    for state, series in world[0].items():
        s.add_all(StatePSPDaily(state_code=state, date=d.date(), peak_demand_met_mw=v)
                  for d, v in series[:"2026-01-18"].items())
    s.commit()
    return s


class TestLiveForecast:
    TODAY = date(2026, 1, 19)

    @pytest.fixture(autouse=True)
    def weather(self, monkeypatch, world):
        monkeypatch.setattr(live, "live_weather", lambda state, start, end: world[1][state][str(start):str(end)])

    def test_a_week_from_tomorrow_matches_the_backtest(self, session, world, model):
        out = live.forecast_peaks(model, session, "haryana", today=self.TODAY, days=7)
        targets = pd.date_range("2026-01-20", periods=7)
        assert out["timestamps"] == [str(t) for t in targets]
        assert out["latest_data"] == "2026-01-18"
        X = features(world, targets, [D("2026-01-18")] * 7)
        np.testing.assert_allclose(out["predicted_mw"], model.predict(X).round(1))
        assert all(lo <= p <= hi for lo, p, hi in zip(out["lower_bound_mw"], out["predicted_mw"], out["upper_bound_mw"]))

    def test_old_data_is_refused(self, session, model):
        with pytest.raises(ValueError, match="2026-01-18"):
            live.forecast_peaks(model, session, "haryana", today=self.TODAY + timedelta(days=20))

    def test_a_past_day_is_forecast_from_what_was_known(self, session, world, model):
        out = live.forecast_peaks(model, session, "haryana", today=date(2026, 1, 9), days=1)
        assert out["timestamps"] == ["2026-01-10 00:00:00"] and out["latest_data"] == "2026-01-08"


def test_backtest_scores_each_state_against_copying(world):
    peaks, weather = world
    daily = {s: daily_weather(w) for s, w in weather.items()}
    forecasts = {s: {ahead: w for ahead in (1, 2)} for s, w in daily.items()}
    edges = [D("2025-11-01"), D("2025-12-01"), D("2026-01-01")]
    metrics, widths = backtest(peaks, daily, forecasts, ["haryana", "kerala"], list(zip(edges, edges[1:])), rounds=40)
    tomorrow = metrics["1"]
    assert tomorrow["forecasts"] == 2 * 61
    assert tomorrow["mape"] < tomorrow["mape_copy_latest_day"]
    assert set(metrics["states"]) == {"haryana", "kerala"}
    assert metrics["states"]["kerala"]["days"] == 61
    assert len(widths) == 4


class TestApi:
    @pytest.fixture
    def client(self, session, model, monkeypatch, world):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.api.routers import states
        from src.data.db.session import get_db

        class Today(date):
            @classmethod
            def today(cls):
                return TestLiveForecast.TODAY

        score = {"days": 356, "mape": 3.1, "mape_copy_latest_day": 5.2, "days_better_than_copy_latest_day": 240,
                 "interval_90_coverage_pct": 89.0}
        monkeypatch.setattr(model, "metrics", {
            "states": {"haryana": score, "kerala": score}, "backtest_from": "2026-01-03", "backtest_to": "2026-12-24",
            "trained_from": "2021-05-09", "trained_through": "2026-12-24"})
        monkeypatch.setattr(states, "_daily_model", lambda: model)
        hourly = SimpleNamespace(delay=0, feature_names=["hour"], metrics={
            "1": score, "backtest_from": "2026-01-03", "backtest_to": "2026-12-24",
            "trained_from": "2021-05-09", "trained_through": "2026-12-24"})
        monkeypatch.setattr(states, "_hourly_model", lambda code: hourly if code in ("kerala", "all_india") else None)
        monkeypatch.setattr(states, "forecast_hours", lambda m, db, code, today=None: {
            "resolution": "hourly", "state": code, "today": str(today)})
        monkeypatch.setattr(live, "date", Today)
        monkeypatch.setattr(live, "live_weather", lambda state, start, end: world[1][state][str(start):str(end)])
        app.dependency_overrides[get_db] = lambda: session
        yield TestClient(app)
        app.dependency_overrides.clear()

    def test_a_state_gets_a_week_of_daily_peaks(self, client):
        out = client.get("/api/v1/states/haryana/forecast").json()
        assert out["resolution"] == "daily" and out["latest_data"] == "2026-01-18"
        assert out["timestamps"][0] == "2026-01-20 00:00:00" and len(out["predicted_mw"]) == 7
        assert out["tested"]["mape"] == 3.1

    def test_a_given_day_is_forecast_from_the_evening_before(self, client):
        out = client.get("/api/v1/states/haryana/forecast?target=2026-01-10").json()
        assert out["timestamps"] == ["2026-01-10 00:00:00"] and out["latest_data"] == "2026-01-08"

    def test_a_state_without_recent_figures_says_so(self, client, session):
        session.query(StatePSPDaily).filter(StatePSPDaily.state_code == "kerala",
                                            StatePSPDaily.date > date(2025, 12, 1)).delete()
        r = client.get("/api/v1/states/kerala/forecast")
        assert r.status_code == 422 and "2025-12-01" in r.json()["detail"]

    def test_a_state_the_model_does_not_cover_has_no_forecast(self, client):
        assert client.get("/api/v1/states/lakshadweep/forecast").status_code == 404

    def test_model_card_shows_the_test_against_copying(self, client):
        card = client.get("/api/v1/states/haryana").json()["model"]
        assert card["resolution"] == "daily"
        assert card["tested"] == {"mape": 3.1, "mape_copy_latest_day": 5.2, "days": 356,
                                  "days_better_than_copy_latest_day": 240, "interval_90_coverage_pct": 89.0,
                                  "from": "2026-01-03", "to": "2026-12-24"}

    def test_hours_are_offered_where_there_is_a_model(self, client):
        out = client.get("/api/v1/states/kerala/forecast?resolution=hourly").json()
        assert out["resolution"] == "hourly" and out["today"] == "None" and out["tested"]["mape"] == 3.1
        assert client.get("/api/v1/states/kerala/forecast?resolution=hourly&target=2026-01-10").json()["today"] == "2026-01-09"
        assert client.get("/api/v1/states/haryana/forecast?resolution=hourly").status_code == 404
        assert [m["resolution"] for m in client.get("/api/v1/states/kerala").json()["models"]] == ["daily", "hourly"]

    def test_all_india_is_forecast_by_the_hour(self, client):
        assert client.get("/api/v1/states/all_india/forecast").json()["resolution"] == "hourly"

    def test_daily_figures_count_as_data(self, client):
        states = {s["code"]: s for s in client.get("/api/v1/states").json()["states"]}
        assert states["haryana"]["has_data"] and states["haryana"]["rows_stored"] == 0
        assert states["haryana"]["days_stored"] == 749
        assert not states["goa"]["has_data"]

    def test_karnataka_shows_its_official_curve_only(self, client, session):
        """Its live page repeats an old figure when it breaks, and differs from the curve when it works."""
        from src.data.db.models import StateDemandRecord
        session.add_all([
            StateDemandRecord(state_code="karnataka", timestamp=datetime(2026, 1, 17, 23), demand_mw=9000.0,
                              source="ksldc_loadcurve"),
            StateDemandRecord(state_code="karnataka", timestamp=datetime(2026, 1, 18, 9, 3), demand_mw=16483.0,
                              source="ksldc")])
        session.commit()
        out = client.get("/api/v1/states/karnataka/demand").json()
        assert out["latest"] == "2026-01-17 23:00:00" and [p["mw"] for p in out["series"]] == [9000.0]

    def test_demand_falls_back_to_daily_peaks(self, client, world):
        out = client.get("/api/v1/states/haryana/demand?days=30").json()
        assert out["resolution"] == "daily" and out["n"] == 31
        assert out["series"][-1] == {"t": "2026-01-18 00:00:00", "mw": round(world[0].loc["2026-01-18", "haryana"], 1)}


class TestHourly:
    """Hour-by-hour forecasts for states with readings within the day."""

    @pytest.fixture(scope="class")
    def hourly(self):
        hours = pd.date_range("2025-06-01", "2026-01-31 23:00", freq="h")
        rng = np.random.default_rng(1)
        temp = pd.Series(25 + 6 * np.sin(np.arange(len(hours)) / 900) + 4 * np.sin((hours.hour - 9) / 3.8), hours)
        weather = pd.DataFrame({
            "temperature_2m": temp, "relative_humidity_2m": 60.0, "dew_point_2m": 15.0, "precipitation_mm": 0.0,
            "cloud_cover_pct": 20.0, "wind_speed_10m": 5.0, "shortwave_radiation": 200.0})
        demand = 9000 * (1 + 0.02 * (temp - 25)) * np.where(hours.dayofweek == 6, 0.92, 1) * rng.normal(1, 0.004, len(hours))
        return demand, weather

    @pytest.fixture(scope="class")
    def trained(self, hourly):
        from scripts.train_state_hourly import train_hourly
        demand, weather = hourly
        return train_hourly("karnataka", demand[:"2026-01-18"], weather, {a: weather for a in (1, 2, 4, 7)}, delay=1,
                            backtest_days=60, folds=2, rounds=40)

    def test_scores_are_by_days_from_today(self, trained):
        assert set(trained.metrics) >= {"1", "2", "4", "7", "backtest_from", "backtest_to", "trained_through"}
        assert trained.metrics["1"]["mape"] < trained.metrics["1"]["mape_copy_latest_day"]
        # figures arrive a day late, so tomorrow is copied from two days before it
        assert trained.delay == 1

    def test_tomorrow_uses_only_readings_already_there(self, trained, hourly, session, monkeypatch):
        from src.data.db.models import StateDemandRecord
        from src.forecasting import state_hourly
        demand, weather = hourly
        session.add_all(StateDemandRecord(state_code="karnataka", timestamp=t, demand_mw=v, source="ksldc_loadcurve")
                        for t, v in demand["2025-11-01":"2026-01-18 17:00"].items())
        # the live page, stuck on one figure
        session.add_all(StateDemandRecord(state_code="karnataka", timestamp=t, demand_mw=16483.0, source="ksldc")
                        for t in pd.date_range("2026-01-17 00:07", "2026-01-18 22:07", freq="h"))
        session.commit()
        monkeypatch.setattr(state_hourly, "live_weather", lambda state, start, end: weather[str(start):str(end)])
        out = state_hourly.forecast_hours(trained, session, "karnataka", today=date(2026, 1, 18), days=2)
        assert out["timestamps"][0] == "2026-01-19 00:00:00" and len(out["predicted_mw"]) == 48
        assert out["latest_data"] == "2026-01-18 17:00:00"
        actual = demand["2026-01-19":"2026-01-20"].to_numpy()
        assert np.abs(np.array(out["predicted_mw"]) / actual - 1).mean() < 0.05
        with pytest.raises(ValueError, match="2026-01-18"):
            state_hourly.forecast_hours(trained, session, "karnataka", today=date(2026, 1, 30))

    def test_saved_models_were_tested_with_the_real_delay(self):
        from scripts.train_state_hourly import MODEL_DIR, STATES
        from src.models.day_ahead_model import DayAheadForecaster
        saved = {state: DayAheadForecaster.load(MODEL_DIR / state / "hourly").delay for state in STATES}
        assert saved == {"karnataka": 1, "bihar": 0, "himachal_pradesh": 0, "all_india": 1}
        assert saved == {state: options["delay"] for state, options in STATES.items()}
