"""Open-Meteo weather data scraper.

Archive: https://archive-api.open-meteo.com/v1/archive (historical)
Forecast: https://api.open-meteo.com/v1/forecast (7-day ahead)
FREE - no API key required.
Provides hourly weather data for Delhi (28.7041, 77.1025).
"""

from datetime import date, datetime, timedelta

import httpx
import pandas as pd
from sqlalchemy.orm import Session

from config import settings
from src.data.db.models import WeatherRecord
from .base import BaseScraper

# Weather timestamps are IST; WeatherRecord.created_at is UTC.
IST_OFFSET = timedelta(hours=5, minutes=30)

# The archive revises its most recent days, so they are always read again.
RECHECK_DAYS = 5

# Parameters to fetch from Open-Meteo
HOURLY_PARAMS = [
    "temperature_2m",
    "relative_humidity_2m",
    "dew_point_2m",
    "precipitation",
    "cloudcover",
    "windspeed_10m",
    "shortwave_radiation",
]

# Open-Meteo name -> weather_hourly column, where they differ
RENAMES = {
    "precipitation": "precipitation_mm",
    "cloudcover": "cloud_cover_pct",
    "windspeed_10m": "wind_speed_10m",
    "cloud_cover": "cloud_cover_pct",
}

# Forecasts as they were issued on earlier days
PREVIOUS_RUNS_URL = "https://previous-runs-api.open-meteo.com/v1/forecast"

COLUMNS = [
    "temperature_2m", "relative_humidity_2m", "dew_point_2m", "precipitation_mm",
    "cloud_cover_pct", "wind_speed_10m", "shortwave_radiation",
]


def is_forecast(timestamp: datetime, fetched_at_utc: datetime | None) -> bool:
    """True if a stored row was fetched before its hour had finished."""
    if fetched_at_utc is None:
        return False
    return fetched_at_utc + IST_OFFSET < timestamp + timedelta(hours=1)


class OpenMeteoScraper(BaseScraper):
    """Scrapes hourly weather data from Open-Meteo API (free, no key). For Delhi unless given another place."""

    def __init__(self, place: tuple[float, float] = (settings.DELHI_LAT, settings.DELHI_LON)):
        super().__init__(name="open_meteo", max_retries=3, retry_delay=2.0)
        self.lat, self.lon = place

    def scrape(self, start_date: date, end_date: date) -> pd.DataFrame:
        """Fetch historical hourly weather data."""
        params = {
            "latitude": self.lat,
            "longitude": self.lon,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "hourly": ",".join(HOURLY_PARAMS),
            "timezone": "Asia/Kolkata",
        }

        self.logger.info(f"Fetching weather from {start_date} to {end_date}")

        response = self._retry_request(
            httpx.get,
            settings.OPEN_METEO_ARCHIVE_URL,
            params=params,
            timeout=60.0,
        )

        if response.status_code != 200:
            self.logger.error(f"Open-Meteo API returned {response.status_code}: {response.text}")
            return pd.DataFrame()

        data = response.json()
        if "hourly" not in data:
            self.logger.error("No 'hourly' key in API response")
            return pd.DataFrame()

        df = pd.DataFrame(data["hourly"])
        df["timestamp"] = pd.to_datetime(df["time"])
        df = df.drop(columns=["time"])

        df = df.rename(columns=RENAMES)

        return df

    def scrape_forecast(self, days: int = 7, past_days: int = 0) -> pd.DataFrame:
        """Fetch weather forecast for the next N days, and what was forecast for the last few."""
        params = {
            "latitude": self.lat,
            "longitude": self.lon,
            "hourly": ",".join(HOURLY_PARAMS),
            "forecast_days": days,
            "past_days": past_days,
            "timezone": "Asia/Kolkata",
        }

        self.logger.info(f"Fetching {days}-day weather forecast")

        response = self._retry_request(
            httpx.get,
            settings.OPEN_METEO_FORECAST_URL,
            params=params,
            timeout=60.0,
        )

        if response.status_code != 200:
            self.logger.error(f"Forecast API returned {response.status_code}")
            return pd.DataFrame()

        data = response.json()
        if "hourly" not in data:
            return pd.DataFrame()

        df = pd.DataFrame(data["hourly"])
        df["timestamp"] = pd.to_datetime(df["time"])
        df = df.drop(columns=["time"])
        df = df.rename(columns=RENAMES)

        return df

    def scrape_past_forecasts(self, start: date, end: date, lead_days: list[int]) -> dict[int, pd.DataFrame]:
        """Weather forecasts issued 1-7 days ahead, for backtests.

        Returns {lead_days: hourly weather indexed by timestamp}. Fetched a month
        at a time: longer requests time out.
        """
        names = ["temperature_2m", "relative_humidity_2m", "dew_point_2m", "precipitation",
                 "cloud_cover", "wind_speed_10m", "shortwave_radiation"]

        def fetch(params):
            response = httpx.get(PREVIOUS_RUNS_URL, params=params, timeout=60.0)
            response.raise_for_status()
            return response.json()["hourly"]

        months = []
        for month in pd.period_range(start, end, freq="M"):
            body = self._retry_request(fetch, {
                "latitude": self.lat,
                "longitude": self.lon,
                "start_date": max(month.start_time.date(), start).isoformat(),
                "end_date": min(month.end_time.date(), end).isoformat(),
                "hourly": ",".join(f"{n}_previous_day{d}" for d in lead_days for n in names),
                "timezone": "Asia/Kolkata",
            })
            months.append(pd.DataFrame(body))
        df = pd.concat(months)
        df.index = pd.to_datetime(df.pop("time"))
        return {
            d: df[[f"{n}_previous_day{d}" for n in names]].set_axis([RENAMES.get(n, n) for n in names], axis=1)
            for d in lead_days
        }

    def validate(self, df: pd.DataFrame) -> pd.DataFrame:
        """Validate weather data quality."""
        initial_len = len(df)

        # Drop rows with no timestamp
        df = df.dropna(subset=["timestamp"])

        # Temperature sanity check for Delhi (-5 to 55 C)
        if "temperature_2m" in df.columns:
            df = df[
                (df["temperature_2m"] >= -5) & (df["temperature_2m"] <= 55)
                | df["temperature_2m"].isna()
            ]

        # Humidity 0-100%
        if "relative_humidity_2m" in df.columns:
            df.loc[df["relative_humidity_2m"] > 100, "relative_humidity_2m"] = 100
            df.loc[df["relative_humidity_2m"] < 0, "relative_humidity_2m"] = 0

        # Drop duplicate timestamps
        df = df.drop_duplicates(subset=["timestamp"], keep="last")

        dropped = initial_len - len(df)
        if dropped > 0:
            self.logger.warning(f"Dropped {dropped} invalid weather rows")

        return df.reset_index(drop=True)

    def upsert(self, df: pd.DataFrame, session: Session, forecast: bool = False) -> int:
        """Store weather and return the number of rows written.

        What happened replaces whatever is stored. A forecast (`forecast=True`)
        replaces an older forecast, never something that already happened.
        """
        # An hour the archive has not filled in yet must not blank out a forecast.
        df = df.dropna(subset=["temperature_2m"])
        if df.empty:
            return 0

        stored = {
            r.timestamp: r
            for r in session.query(WeatherRecord).filter(
                WeatherRecord.timestamp >= df["timestamp"].min().to_pydatetime(),
                WeatherRecord.timestamp <= df["timestamp"].max().to_pydatetime(),
            )
        }
        now = datetime.utcnow()
        count = 0
        for row in df.to_dict("records"):
            ts = row["timestamp"].to_pydatetime()
            record = stored.get(ts)
            if record is None:
                record = WeatherRecord(timestamp=ts, source="open_meteo")
                session.add(record)
            elif forecast and not is_forecast(ts, record.created_at):
                continue
            for col in COLUMNS:
                value = row.get(col)
                if pd.notna(value):
                    setattr(record, col, float(value))
            record.created_at = now
            count += 1

        session.flush()
        return count

    def update_actuals(self, session: Session, today: date | None = None) -> int:
        """Bring stored weather up to yesterday from the archive.

        Starts at the oldest day that still holds a forecast, or where the data
        stops, whichever is earlier. It cannot start at the newest stored row:
        forecasts always reach past today.
        """
        today = today or date.today()
        midnight = datetime.combine(today, datetime.min.time())
        past = (
            session.query(WeatherRecord.timestamp, WeatherRecord.created_at)
            .filter(WeatherRecord.timestamp < midnight)
            .all()
        )
        if past:
            forecasts = [ts for ts, fetched in past if is_forecast(ts, fetched)]
            start = min([max(ts for ts, _ in past)] + forecasts).date()
            start = min(start, today - timedelta(days=RECHECK_DAYS))
        else:
            start = today - timedelta(days=30)
        return self.run(start, today - timedelta(days=1), session)

    def update_forecast(self, session: Session, days: int = 7) -> int:
        """Store the latest forecast for the coming days."""
        df = self.scrape_forecast(days=days)
        if df.empty:
            return 0
        return self.upsert(self.validate(df), session, forecast=True)
