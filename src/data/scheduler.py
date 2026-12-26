"""Automated data collection scheduler using APScheduler.

Runs scraping jobs on configurable intervals to keep the database
continuously up-to-date with the latest demand and weather data.

Usage:
    python -m src.data.scheduler          # Run scheduler (blocking)
    python -m src.data.scheduler --once   # Run all scrapers once and exit
"""

import sys
import logging
from datetime import date, datetime, timedelta

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from config import settings
from src.data.db.session import get_session, create_tables
from src.data.db.models import (
    DemandRecord, WeatherRecord, AQIRecord, StateDemandRecord, StatePSPDaily,
)
from src.data.scrapers.sldc import SLDCScraper
from src.data.scrapers.open_meteo import OpenMeteoScraper
from src.data.scrapers.holidays import HolidayScraper
from src.data.scrapers.aqi import AQIScraper
from src.data.scrapers.state_sldc import HISTORICAL_STATES, HISTORY_SCRAPERS, STATE_SCRAPERS
from src.data.scrapers.state_fallback import NLDC_STATES, EnergymapPSPScraper, NLDCReportScraper
from sqlalchemy import func

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger("scheduler")

PSP_LOOKBACK_DAYS = 4       # always re-read: reports arrive 1-2 days late
PSP_MAX_CATCHUP_DAYS = 90   # cap on how far a run reaches back after downtime
GAP_DAYS = 14               # how far back to look for days with missing readings
DELHI_FULL_DAY = 282        # of 288 readings; a complete day usually has 286-288
BIHAR_FULL_DAY = 90         # its feed has 100 or more a day, at uneven times
NATIONAL_FULL_DAY = 90      # of 96 readings


def short_days(session, column, full_day: int, *where, back: int = GAP_DAYS) -> list[date]:
    """Days within the last `back` that have fewer than `full_day` readings."""
    today = date.today()
    # A day extra: SQLite sorts a plain date before midnight of that same date.
    since = datetime.combine(today - timedelta(days=back + 1), datetime.min.time())
    rows = session.query(func.date(column), func.count()).filter(
        column >= since, *where).group_by(func.date(column))
    readings = {str(day): n for day, n in rows}
    days = [today - timedelta(days=i) for i in range(back, 0, -1)]
    return [d for d in days if readings.get(d.isoformat(), 0) < full_day]


def scrape_demand_latest():
    """Scrape Delhi demand for today, yesterday and any recent day with gaps.

    Yesterday is always read again because SLDC sometimes publishes late. The
    gaps come from this PC being asleep or offline, or the site being down.
    """
    logger.info("Starting demand scrape job")
    scraper = SLDCScraper()
    today = date.today()
    with get_session() as session:
        gaps = short_days(session, DemandRecord.timestamp, DELHI_FULL_DAY)
    count = 0
    for day in sorted({*gaps, today - timedelta(days=1), today}):
        try:
            with get_session() as session:
                count += scraper.run(day, day, session)
        except Exception as e:
            logger.error(f"Demand scrape failed for {day}: {e}")
    logger.info(f"Demand scrape complete: {count} new rows")


def scrape_states_latest(days_back: int = 0):
    """Collect demand for all non-Delhi states (Bihar, Punjab, UP).

    days_back=0 → today only (frequent snapshot poll; Bihar's current feed is
    rolling so dedupe handles repeats). days_back>0 → backfill the window for
    history-capable states (Bihar); snapshot states ignore the range.
    """
    logger.info(f"Starting multi-state demand scrape (days_back={days_back})")
    end = date.today()
    start = end - timedelta(days=days_back)
    for code, scraper_cls in STATE_SCRAPERS.items():
        s_start = start if code in HISTORICAL_STATES else end
        try:
            scraper = scraper_cls()
            with get_session() as session:
                count = scraper.run(s_start, end, session)
                logger.info(f"[{code}] {count} new rows")
        except Exception as e:
            logger.error(f"State scrape failed for {code}: {e}")


def scrape_states_backfill():
    """Re-read states that publish complete past days, from the first gap on.

    Bihar's live feed has its history: 3 days are always read again. Karnataka
    and Himachal Pradesh publish theirs separately.
    """
    with get_session() as session:
        gaps = short_days(session, StateDemandRecord.timestamp, BIHAR_FULL_DAY,
                          StateDemandRecord.state_code == "bihar")
    first = min(gaps, default=date.today())
    scrape_states_latest(days_back=max(3, (date.today() - first).days))

    for code, (scraper_cls, full_day) in HISTORY_SCRAPERS.items():
        try:
            with get_session() as session:
                scraper = scraper_cls()
                gaps = short_days(session, StateDemandRecord.timestamp, full_day,
                                  StateDemandRecord.state_code == code, StateDemandRecord.source == scraper.SOURCE)
                count = scraper.run(min(gaps, default=date.today()), date.today(), session)
                logger.info(f"[{code}] {count} new rows of complete days")
        except Exception as e:
            logger.error(f"History of {code} failed: {e}")


def scrape_state_psp_latest():
    """Daily figures for every state, and national demand every 15 minutes.

    From Grid-India's daily report, which comes out a day or two later. The last
    few days are always read again, and so is any earlier day that lacks a state
    or national readings. Days whose report cannot be read come from energymap's
    copy of it, which leaves out some states.
    """
    logger.info("Starting daily state report scrape")
    end = date.today() - timedelta(days=1)
    back = {"back": PSP_MAX_CATCHUP_DAYS}
    with get_session() as session:
        gaps = {
            *short_days(session, StatePSPDaily.date, len(NLDC_STATES), StatePSPDaily.state_code.in_(NLDC_STATES), **back),
            *short_days(session, StateDemandRecord.timestamp, NATIONAL_FULL_DAY,
                        StateDemandRecord.state_code == "all_india", **back),
        }
    recent = {end - timedelta(days=i) for i in range(PSP_LOOKBACK_DAYS + 1)}
    report, count = NLDCReportScraper(), 0
    for day in sorted(gaps | recent):
        try:
            with get_session() as session:
                count += report.run(day, day, session)
        except Exception as e:
            logger.error(f"Daily state report for {day} failed: {e}")
    unread = sorted((gaps | recent) - report.days_read)
    if unread:
        try:
            with get_session() as session:
                count += EnergymapPSPScraper().run(unread[0], unread[-1], session)
        except Exception as e:
            logger.error(f"Copy of the daily state report failed: {e}")
    logger.info(f"Daily state report scrape complete: {count} new rows, {len(unread)} days without a report")


def scrape_weather_latest():
    """Replace past forecasts with actual weather, up to yesterday."""
    logger.info("Starting weather scrape job")
    try:
        with get_session() as session:
            count = OpenMeteoScraper().update_actuals(session)
            logger.info(f"Weather scrape complete: {count} rows written")
    except Exception as e:
        logger.error(f"Weather scrape failed: {e}")


def scrape_weather_forecast():
    """Fetch 7-day weather forecast for predictions."""
    logger.info("Starting weather forecast fetch")
    try:
        with get_session() as session:
            count = OpenMeteoScraper().update_forecast(session, days=7)
            logger.info(f"Weather forecast: {count} rows written")
    except Exception as e:
        logger.error(f"Weather forecast failed: {e}")


def scrape_aqi_latest():
    """Scrape the last 7 days of AQI data from Open-Meteo Air Quality API.

    AQI data may have a 1-2 day delay, so we fetch 7 days to ensure
    we backfill any gaps. The upsert logic handles duplicates by
    updating existing records with newer data.
    """
    logger.info("Starting AQI scrape job")
    scraper = AQIScraper()
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=6)  # 7 days total

    try:
        with get_session() as session:
            count = scraper.run(start, end, session)
            logger.info(f"AQI scrape complete: {count} new rows")
    except Exception as e:
        logger.error(f"AQI scrape failed: {e}")


def update_holidays():
    """Update holidays for current and next year."""
    logger.info("Updating holiday calendar")
    scraper = HolidayScraper()
    try:
        with get_session() as session:
            count = scraper.run(
                date(date.today().year, 1, 1),
                date(date.today().year + 1, 12, 31),
                session,
            )
            logger.info(f"Holidays updated: {count} new entries")
    except Exception as e:
        logger.error(f"Holiday update failed: {e}")


def run_prediction_tracker():
    """Daily job: predict tomorrow, fill in past actuals, check drift.

    Fetches demand and the weather forecast first: they are otherwise hours old,
    or days old when the PC has been asleep.
    """
    logger.info("Running prediction tracker")
    scrape_demand_latest()
    scrape_weather_forecast()
    try:
        from src.api.model_registry import load_models
        from src.forecasting.tracker import daily_prediction_job
        load_models()
        with get_session() as session:
            daily_prediction_job(session)
            logger.info("Prediction tracker complete")

            # Drift check on the prediction log
            from src.data.db.models import PredictionLog
            from src.training.alerts import check_and_alert_drift
            from datetime import timedelta
            cutoff = date.today() - timedelta(days=7)
            recent = session.query(PredictionLog).filter(
                PredictionLog.mape_pct.isnot(None),
                PredictionLog.target_date >= cutoff,
            ).all()
            if recent:
                mapes = [r.mape_pct for r in recent if r.mape_pct is not None]
                if mapes:
                    rolling = sum(mapes) / len(mapes)
                    check_and_alert_drift(rolling)
    except Exception as e:
        logger.error(f"Prediction tracker failed: {e}")


def print_status():
    """Print current data status."""
    with get_session() as session:
        d_max = session.query(func.max(DemandRecord.timestamp)).scalar()
        w_max = session.query(func.max(WeatherRecord.timestamp)).scalar()
        a_max = session.query(func.max(AQIRecord.date)).scalar()
        d_count = session.query(func.count(DemandRecord.id)).scalar()
        w_count = session.query(func.count(WeatherRecord.id)).scalar()
        a_count = session.query(func.count(AQIRecord.id)).scalar()

    logger.info(f"Status - Demand: {d_count:,} rows (latest: {d_max})")
    logger.info(f"Status - Weather: {w_count:,} rows (latest: {w_max})")
    logger.info(f"Status - AQI: {a_count:,} rows (latest: {a_max})")

    with get_session() as session:
        for code in STATE_SCRAPERS:
            s_count = session.query(func.count(StateDemandRecord.id)).filter(
                StateDemandRecord.state_code == code).scalar()
            s_max = session.query(func.max(StateDemandRecord.timestamp)).filter(
                StateDemandRecord.state_code == code).scalar()
            logger.info(f"Status - {code}: {s_count:,} rows (latest: {s_max})")


def run_all_once():
    """Run all scrapers once (for manual/CLI use)."""
    logger.info("Running all scrapers once...")
    create_tables()
    scrape_demand_latest()
    scrape_states_latest()
    scrape_state_psp_latest()
    scrape_weather_latest()
    scrape_weather_forecast()
    scrape_aqi_latest()
    update_holidays()
    run_prediction_tracker()
    print_status()
    logger.info("All scrapers complete")


def start_scheduler():
    """Start the continuous scheduler."""
    create_tables()
    # A PC that was asleep wakes with jobs hours overdue. Run each of them once,
    # however late, and one at a time because SQLite takes a single writer.
    scheduler = BlockingScheduler(
        executors={"default": ThreadPoolExecutor(1)},
        job_defaults={"misfire_grace_time": None, "coalesce": True},
    )

    # Demand: every 6 hours
    scheduler.add_job(
        scrape_demand_latest,
        IntervalTrigger(hours=settings.SCRAPE_INTERVAL_HOURS),
        id="demand_scrape",
        name="SLDC Demand Scrape",
    )

    # Multi-state demand snapshot poll: every 15 min (Punjab/UP are live
    # snapshots; Bihar's rolling feed dedupes). Builds the series for states
    # that have no history endpoint.
    scheduler.add_job(
        scrape_states_latest,
        IntervalTrigger(minutes=15),
        id="states_snapshot",
        name="Multi-State Demand Snapshot",
    )

    # Nightly, for states that publish complete past days.
    scheduler.add_job(
        scrape_states_backfill,
        CronTrigger(hour=1, minute=15),
        id="states_backfill",
        name="Multi-State Demand Backfill",
    )

    # Grid-India's daily report: every state, plus national demand every 15 minutes.
    # Three slots a day because the host may be asleep overnight; re-runs are idempotent.
    scheduler.add_job(
        scrape_state_psp_latest,
        CronTrigger(hour="4,12,20", minute=30),
        id="state_psp_fallback",
        name="State PSP Fallback (all-India daily)",
    )

    # Weather archive: daily at 2 AM
    scheduler.add_job(
        scrape_weather_latest,
        CronTrigger(hour=2, minute=0),
        id="weather_archive",
        name="Weather Archive Backfill",
    )

    # Weather forecast: every 6 hours
    scheduler.add_job(
        scrape_weather_forecast,
        IntervalTrigger(hours=6),
        id="weather_forecast",
        name="Weather Forecast Fetch",
    )

    # AQI: daily at 3 AM
    scheduler.add_job(
        scrape_aqi_latest,
        CronTrigger(hour=3, minute=0),
        id="aqi_scrape",
        name="AQI Daily Scrape",
    )

    # Holidays: weekly on Sunday
    scheduler.add_job(
        update_holidays,
        CronTrigger(day_of_week="sun", hour=3, minute=30),
        id="holidays",
        name="Holiday Calendar Update",
    )

    # Prediction tracker: daily at 23:00 (predict tomorrow, fill yesterday's actuals)
    scheduler.add_job(
        run_prediction_tracker,
        CronTrigger(hour=23, minute=0),
        id="prediction_tracker",
        name="Prediction Tracker (predict + evaluate)",
    )

    # Status log: every hour
    scheduler.add_job(
        print_status,
        IntervalTrigger(hours=1),
        id="status",
        name="Data Status Report",
    )

    # Jobs added before start() are still pending and have no next_run_time yet
    # (APScheduler 3.x raises AttributeError on it), so log the trigger instead.
    logger.info("Scheduler started with jobs:")
    for job in scheduler.get_jobs():
        logger.info(f"  - {job.name}: {job.trigger}")

    # Run scrapers immediately on startup
    scrape_demand_latest()
    scrape_states_backfill()   # polls every state too
    scrape_state_psp_latest()
    scrape_weather_latest()
    scrape_weather_forecast()
    scrape_aqi_latest()
    print_status()

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("Scheduler stopped")


if __name__ == "__main__":
    if "--once" in sys.argv:
        run_all_once()
    else:
        start_scheduler()
