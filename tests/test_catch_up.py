"""The collector runs on a PC that sleeps: it has to fetch what it missed."""

from contextlib import contextmanager
from datetime import date, datetime, time, timedelta

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.data import scheduler
from src.data.db.models import Base, DemandRecord, PredictionLog, StateDemandRecord
from src.forecasting import tracker

TODAY = date.today()


def ago(days):
    return TODAY - timedelta(days=days)


@pytest.fixture
def session(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()

    @contextmanager
    def get_session():
        yield s
        s.commit()

    monkeypatch.setattr(scheduler, "get_session", get_session)
    yield s
    s.close()


def store_delhi(session, day, readings=288):
    start = datetime.combine(day, time())
    session.add_all(DemandRecord(timestamp=start + timedelta(minutes=5 * i), delhi_mw=3000.0)
                    for i in range(readings))
    session.commit()


def store_bihar(session, day, readings=120):
    start = datetime.combine(day, time())
    session.add_all(StateDemandRecord(state_code="bihar", timestamp=start + timedelta(minutes=10 * i),
                                      demand_mw=5000.0) for i in range(readings))
    session.commit()


class FakeScraper:
    """Records which days were asked for."""

    def __init__(self):
        self.days = []

    def __call__(self):
        return self

    def run(self, start, end, session):
        self.days += [d.date() for d in pd.date_range(start, end)]
        return 0


@pytest.fixture
def delhi(monkeypatch):
    fake = FakeScraper()
    monkeypatch.setattr(scheduler, "SLDCScraper", fake)
    return fake


@pytest.fixture
def bihar(monkeypatch):
    fake = FakeScraper()
    monkeypatch.setattr(scheduler, "STATE_SCRAPERS", {"bihar": fake})
    monkeypatch.setattr(scheduler, "HISTORY_SCRAPERS", {})
    return fake


def test_delhi_reads_only_two_days_when_nothing_is_missing(session, delhi):
    for i in range(1, 20):
        store_delhi(session, ago(i))
    scheduler.scrape_demand_latest()
    assert delhi.days == [ago(1), TODAY]


def test_delhi_fetches_days_missed_while_the_pc_was_off(session, delhi):
    for i in range(1, 20):
        if i not in (4, 5):
            store_delhi(session, ago(i), readings=200 if i == 6 else 288)
    scheduler.scrape_demand_latest()
    assert delhi.days == [ago(6), ago(5), ago(4), ago(1), TODAY]


def test_delhi_fetches_a_day_that_stops_an_hour_early(session, delhi):
    for i in range(1, 20):
        store_delhi(session, ago(i), readings=274 if i == 2 else 288)
    scheduler.scrape_demand_latest()
    assert delhi.days == [ago(2), ago(1), TODAY]


def test_one_failed_day_does_not_stop_the_others(session, delhi):
    store_delhi(session, ago(1))
    run = delhi.run

    def fails_once(start, end, s):
        run(start, end, s)
        if start == ago(3):
            raise RuntimeError("site down")
        return 0

    delhi.run = fails_once
    scheduler.scrape_demand_latest()
    assert delhi.days[-1] == TODAY


def test_bihar_backfill_reaches_back_to_the_first_missing_day(session, bihar):
    for i in range(1, 20):
        if i != 7:
            store_bihar(session, ago(i))
    scheduler.scrape_states_backfill()
    assert min(bihar.days) == ago(7) and max(bihar.days) == TODAY


def test_bihar_backfill_reads_three_days_when_nothing_is_missing(session, bihar):
    for i in range(1, 20):
        store_bihar(session, ago(i))
    scheduler.scrape_states_backfill()
    assert bihar.days == [ago(3), ago(2), ago(1), TODAY]


def test_karnataka_and_himachal_history_is_read_from_the_first_missing_day(session, monkeypatch, bihar):
    """Their live pages only show the current value; complete days are published elsewhere."""
    karnataka, himachal = FakeScraper(), FakeScraper()
    monkeypatch.setattr(scheduler, "HISTORY_SCRAPERS", {"karnataka": (karnataka, 20), "himachal_pradesh": (himachal, 90)})
    karnataka.SOURCE, himachal.SOURCE = "ksldc_loadcurve", "hpsldc_15min"
    for i in range(1, 20):
        start = datetime.combine(ago(i), time())
        if i not in (2, 3):
            session.add_all(StateDemandRecord(state_code="karnataka", demand_mw=9000.0, source="ksldc_loadcurve",
                                              timestamp=start + timedelta(hours=h)) for h in range(24))
        # live readings do not make a day complete
        session.add_all(StateDemandRecord(state_code="karnataka", demand_mw=9000.0, source="ksldc",
                                          timestamp=start + timedelta(hours=h, minutes=7)) for h in range(24))
        session.add_all(StateDemandRecord(state_code="himachal_pradesh", demand_mw=1500.0, source="hpsldc_15min",
                                          timestamp=start + timedelta(minutes=15 * k)) for k in range(96))
    session.commit()
    scheduler.scrape_states_backfill()
    assert karnataka.days == [ago(3), ago(2), ago(1), TODAY]
    assert himachal.days == [TODAY]


@pytest.fixture
def started(monkeypatch):
    """start_scheduler() with the clock and every scraper replaced."""
    calls, made = [], []

    class Paused(scheduler.BlockingScheduler):
        def start(self):
            made.append(self)
            super().start(paused=True)

        def _main_loop(self):
            pass

    monkeypatch.setattr(scheduler, "BlockingScheduler", Paused)
    for name in ("create_tables", "scrape_demand_latest", "scrape_states_latest", "scrape_states_backfill",
                 "scrape_state_psp_latest", "scrape_weather_latest", "scrape_weather_forecast",
                 "scrape_aqi_latest", "print_status"):
        monkeypatch.setattr(scheduler, name, lambda *a, name=name: calls.append(name))
    scheduler.start_scheduler()
    yield made[0], calls
    made[0].shutdown(wait=False)


def test_jobs_missed_while_asleep_run_on_waking(started):
    jobs = {j.id: j for j in started[0].get_jobs()}
    assert {"prediction_tracker", "states_backfill", "weather_archive"} <= set(jobs)
    assert all(j.misfire_grace_time is None and j.coalesce for j in jobs.values())


def test_jobs_run_one_at_a_time(started):
    """On waking everything is due at once, and SQLite takes one writer."""
    assert started[0]._executors["default"]._pool._max_workers == 1


def test_starting_up_fills_gaps_in_states_with_history(started):
    assert "scrape_states_backfill" in started[1]


def test_forecast_is_made_from_fresh_data(monkeypatch, session):
    """Demand is only collected every few hours, so the 23:00 job fetches first."""
    calls = []
    monkeypatch.setattr(scheduler, "scrape_demand_latest", lambda: calls.append("demand"))
    monkeypatch.setattr(scheduler, "scrape_weather_forecast", lambda: calls.append("weather"))
    monkeypatch.setattr("src.api.model_registry.load_models", lambda: None)
    monkeypatch.setattr(tracker, "daily_prediction_job", lambda s: calls.append("forecast"))
    scheduler.run_prediction_tracker()
    assert calls == ["demand", "weather", "forecast"]


class FlatModel:
    name = "day_ahead"
    mw = 4000.0


@pytest.fixture
def model(monkeypatch):
    m = FlatModel()
    monkeypatch.setattr(tracker, "get_model", lambda resolution: m)

    def predict(target_date, model, session, resolution):
        hours = pd.date_range(target_date, periods=24, freq="h")
        return {"timestamps": [str(h) for h in hours], "predicted_mw": [m.mw] * 24,
                "lower_bound_mw": [m.mw - 100] * 24, "upper_bound_mw": [m.mw + 100] * 24}

    monkeypatch.setattr(tracker, "_predict_for_date", predict)
    return m


def logged(session):
    return {r.target_date: r.predicted_peak_mw for r in session.query(PredictionLog)}


def at_hour(hour):
    return datetime.combine(TODAY, time(hour))


def test_evening_job_forecasts_tomorrow_only(session, model):
    tracker.daily_prediction_job(session, now=at_hour(23))
    assert set(logged(session)) == {TODAY + timedelta(days=1)}


def test_job_run_the_next_morning_still_forecasts_the_day_it_missed(session, model):
    tracker.daily_prediction_job(session, now=at_hour(8))
    assert TODAY in logged(session)


def test_forecast_for_a_day_not_begun_is_replaced_by_a_newer_one(session, model):
    tracker.daily_prediction_job(session, now=at_hour(8))
    model.mw = 4500.0
    tracker.daily_prediction_job(session, now=at_hour(23))
    assert logged(session) == {TODAY: 4000.0, TODAY + timedelta(days=1): 4500.0}


def test_every_unscored_forecast_is_scored_after_downtime(session, model):
    for i in (3, 5):
        store_delhi(session, ago(i))
        tracker.record_prediction(ago(i), session)
    tracker.daily_prediction_job(session, now=at_hour(23))
    scored = {r.target_date for r in session.query(PredictionLog) if r.actual_peak_mw is not None}
    assert scored == {ago(3), ago(5)}


def test_unfinished_day_is_not_scored(session, model):
    """Scoring it at 23:00 would fix the actual peak before the day is over."""
    tracker.record_prediction(TODAY, session)
    store_delhi(session, TODAY, readings=120)
    tracker.daily_prediction_job(session, now=at_hour(23))
    assert session.query(PredictionLog).filter_by(target_date=TODAY).one().actual_peak_mw is None


def test_writing_waits_for_a_long_read_to_finish():
    """Training reads the whole demand history; polls in that time failed as "database is locked"."""
    from sqlalchemy import text

    from src.data.db.session import engine

    with engine.connect() as connection:
        assert connection.execute(text("pragma busy_timeout")).scalar() >= 60_000
