"""Stored weather must end up as what happened, not as what was once forecast."""

from datetime import date, datetime, timedelta

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.data.db.models import Base, WeatherRecord
from src.data.scrapers.open_meteo import OpenMeteoScraper

IST = timedelta(hours=5, minutes=30)


@pytest.fixture
def session():
    engine = create_engine(
        "sqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def frame(ts, temp):
    return pd.DataFrame({"timestamp": [pd.Timestamp(ts)], "temperature_2m": [temp]})


def store(session, ts, temp, fetched_ist):
    """A row as an earlier fetch would have left it."""
    session.add(WeatherRecord(timestamp=ts, temperature_2m=temp, created_at=fetched_ist - IST))
    session.commit()


def temps(session):
    return {r.timestamp: r.temperature_2m for r in session.query(WeatherRecord)}


def test_weather_beyond_the_forecast_is_the_usual_for_that_hour_in_one_query(session):
    """One query per hour made a forecast three months out take minutes."""
    from sqlalchemy import event

    from src.forecasting.future import _get_weather_for_range

    for year, temp in ((2024, 10.0), (2025, 14.0)):
        store(session, datetime(year, 7, 5, 6), temp, datetime(2026, 1, 1))
        store(session, datetime(year, 7, 5, 15), temp + 20, datetime(2026, 1, 1))
    queries = []
    event.listen(session.get_bind(), "before_cursor_execute", lambda *a: queries.append(a[2]))
    start = date(date.today().year + 1, 7, 1)
    weather = _get_weather_for_range(session, start, start + timedelta(days=40))
    assert len(weather) == 41 * 24
    assert weather.temperature_2m[datetime(start.year, 7, 20, 6)] == 12.0
    assert weather.temperature_2m[datetime(start.year, 7, 20, 15)] == 32.0
    assert weather.temperature_2m[datetime(start.year, 7, 20, 7)] == 25.0    # never seen: a default
    assert len(queries) == 2


class FakeOpenMeteo:
    """Stands in for the HTTP call and records the dates asked for."""

    def __init__(self, temp=20.0):
        self.temp, self.requests = temp, []

    def __call__(self, url, params, timeout):
        self.requests.append(params)
        if "start_date" in params:
            start, end = pd.Timestamp(params["start_date"]), pd.Timestamp(params["end_date"])
        else:
            start = pd.Timestamp(date.today())
            end = start + timedelta(days=params["forecast_days"] - 1)
        hours = pd.date_range(start, end + timedelta(hours=23), freq="h")
        body = {"time": [t.strftime("%Y-%m-%dT%H:%M") for t in hours]}
        for name in params["hourly"].split(","):
            body[name] = [self.temp] * len(hours)

        class Response:
            status_code = 200
            text = ""

            def json(self):
                return {"hourly": body}

        return Response()


@pytest.fixture
def api(monkeypatch):
    fake = FakeOpenMeteo()
    monkeypatch.setattr("src.data.scrapers.open_meteo.httpx.get", fake)
    return fake


class TestUpsert:
    def test_actual_replaces_stored_forecast(self, session):
        ts = datetime(2026, 12, 1, 14)
        store(session, ts, 30.0, fetched_ist=ts - timedelta(days=3))
        OpenMeteoScraper().upsert(frame(ts, 22.5), session)
        assert temps(session) == {ts: 22.5}

    def test_newer_forecast_replaces_older_forecast(self, session):
        ts = datetime.now().replace(minute=0, second=0, microsecond=0) + timedelta(days=3)
        store(session, ts, 30.0, fetched_ist=datetime.now() - timedelta(days=2))
        OpenMeteoScraper().upsert(frame(ts, 24.0), session, forecast=True)
        assert temps(session) == {ts: 24.0}

    def test_forecast_never_replaces_actual(self, session):
        ts = datetime(2026, 12, 1, 14)
        store(session, ts, 22.5, fetched_ist=ts + timedelta(days=1))
        OpenMeteoScraper().upsert(frame(ts, 99.0), session, forecast=True)
        assert temps(session) == {ts: 22.5}

    def test_missing_actual_keeps_the_forecast(self, session):
        ts = datetime(2026, 12, 1, 14)
        store(session, ts, 30.0, fetched_ist=ts - timedelta(days=3))
        OpenMeteoScraper().upsert(frame(ts, None), session)
        assert temps(session) == {ts: 30.0}

    def test_replaced_row_is_no_longer_a_forecast(self, session, api):
        """Otherwise every run would download the same old days again."""
        ts = datetime(2026, 11, 1, 14)
        store(session, ts, 30.0, fetched_ist=ts - timedelta(days=3))
        scraper = OpenMeteoScraper()
        scraper.update_actuals(session, today=date(2026, 12, 24))
        scraper.update_actuals(session, today=date(2026, 12, 24))
        assert api.requests[0]["start_date"] == "2026-11-01"
        assert api.requests[1]["start_date"] == "2026-12-19"

    def test_wind_is_stored(self, session, api):
        OpenMeteoScraper().run(date(2026, 12, 1), date(2026, 12, 1), session)
        assert session.query(WeatherRecord).first().wind_speed_10m == 20.0


class TestUpdateActuals:
    TODAY = date(2026, 12, 24)

    def test_runs_even_when_forecasts_reach_past_today(self, session, api):
        """The stored forecasts used to make the archive look up to date for good."""
        fetched = datetime(2026, 12, 22, 9)
        for h in range(24 * 7):
            ts = datetime(2026, 12, 22) + timedelta(hours=h)
            session.add(WeatherRecord(timestamp=ts, temperature_2m=5.0, created_at=fetched - IST))
        session.commit()
        OpenMeteoScraper().update_actuals(session, today=self.TODAY)
        got = temps(session)
        assert got[datetime(2026, 12, 23, 23)] == 20.0
        assert got[datetime(2026, 12, 24, 0)] == 5.0  # today is not over yet
        assert api.requests[0]["end_date"] == "2026-12-23"

    def test_catches_up_after_downtime(self, session, api):
        ts = datetime(2026, 11, 10, 23)
        store(session, ts, 15.0, fetched_ist=ts + timedelta(days=1))
        OpenMeteoScraper().update_actuals(session, today=self.TODAY)
        assert api.requests[0]["start_date"] == "2026-11-10"

    def test_empty_database_starts_a_month_back(self, session, api):
        OpenMeteoScraper().update_actuals(session, today=self.TODAY)
        assert api.requests[0]["start_date"] == "2026-11-24"


class TestForecastWeather:
    def test_hours_missing_from_the_database_are_fetched(self, session, api):
        """Six stored hours used to be stretched over the whole target day."""
        from src.forecasting.future import _get_weather_for_range

        target = date.today() + timedelta(days=1)
        midnight = datetime.combine(target, datetime.min.time())
        for h in range(6):
            store(session, midnight + timedelta(hours=h), 8.0, fetched_ist=datetime.now())
        got = _get_weather_for_range(session, target, target)
        assert len(got) == 24
        assert got.temperature_2m.tolist() == [8.0] * 6 + [20.0] * 18
        assert got.wind_speed_10m.iloc[-1] == 20.0


class TestLiveDashboard:
    def test_current_weather_is_not_a_forecast(self, session):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.data.db.session import get_db

        now = (datetime.utcnow() + IST).replace(minute=0, second=0, microsecond=0)
        store(session, now, 12.0, fetched_ist=now)
        store(session, now + timedelta(days=6), 33.0, fetched_ist=now)
        app.dependency_overrides[get_db] = lambda: session
        try:
            body = TestClient(app).get("/api/v1/dashboard/live").json()
        finally:
            app.dependency_overrides.pop(get_db)
        assert body["weather"]["temperature"] == 12.0
