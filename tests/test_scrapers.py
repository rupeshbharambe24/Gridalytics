"""Tests for data scrapers."""

import pandas as pd
import pytest
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

from src.data.scrapers.sldc import SLDCScraper
from src.data.scrapers.open_meteo import OpenMeteoScraper
from src.data.scrapers.aqi import AQIScraper
from src.data.scrapers.holidays import HolidayScraper


class TestSLDCScraper:
    def test_init(self):
        scraper = SLDCScraper()
        assert scraper.name == "sldc"
        assert scraper.rate_limit_delay == 1.0

    def test_validate_drops_nulls(self):
        import pandas as pd
        scraper = SLDCScraper()
        df = pd.DataFrame({
            "timestamp": [pd.Timestamp("2024-01-01"), pd.Timestamp("2024-01-02"), pd.Timestamp("2024-01-03")],
            "delhi_mw": [3000.0, None, 4000.0],
            "brpl_mw": [1000, 1000, 1000],
            "bypl_mw": [500, 500, 500],
            "ndpl_mw": [800, 800, 800],
            "ndmc_mw": [100, 100, 100],
            "mes_mw": [50, 50, 50],
        })
        result = scraper.validate(df)
        assert len(result) == 2  # null row dropped

    def test_validate_drops_unreasonable(self):
        import pandas as pd
        scraper = SLDCScraper()
        df = pd.DataFrame({
            "timestamp": [pd.Timestamp("2024-01-01"), pd.Timestamp("2024-01-02")],
            "delhi_mw": [3000.0, 50000.0],  # 50000 is too high
            "brpl_mw": [1000, 1000],
            "bypl_mw": [500, 500],
            "ndpl_mw": [800, 800],
            "ndmc_mw": [100, 100],
            "mes_mw": [50, 50],
        })
        result = scraper.validate(df)
        assert len(result) == 1


class TestOpenMeteoScraper:
    def test_init(self):
        scraper = OpenMeteoScraper()
        assert scraper.name == "open_meteo"

    def test_validate_clamps_humidity(self):
        import pandas as pd
        scraper = OpenMeteoScraper()
        df = pd.DataFrame({
            "timestamp": [pd.Timestamp("2024-01-01")],
            "temperature_2m": [25.0],
            "relative_humidity_2m": [120.0],  # > 100
        })
        result = scraper.validate(df)
        assert result["relative_humidity_2m"].iloc[0] == 100


class TestAQIScraper:
    def test_init(self):
        scraper = AQIScraper()
        assert scraper.name == "aqi"


class TestHolidayScraper:
    def test_generates_holidays(self):
        scraper = HolidayScraper()
        df = scraper.scrape(date(2024, 1, 1), date(2024, 12, 31))
        assert len(df) > 10  # should have many holidays
        assert "name" in df.columns
        assert "date" in df.columns

    def test_includes_republic_day(self):
        scraper = HolidayScraper()
        df = scraper.scrape(date(2024, 1, 1), date(2024, 2, 28))
        names = df["name"].str.lower().tolist()
        assert any("republic" in n for n in names)

    def test_holi_and_diwali_week_every_year(self):
        """Holi (~-31% peak) was missing before 2024; Diwali spans 3 days."""
        scraper = HolidayScraper()
        df = scraper.validate(scraper.scrape(date(2015, 1, 1), date(2023, 12, 31)))
        years = lambda n: set(pd.to_datetime(df[df["name"] == n]["date"]).dt.year)
        for name in ["Holi", "Diwali", "Govardhan Puja", "Bhai Duj"]:
            assert years(name) == set(range(2015, 2024)), name
        assert (df[df["name"] == "Holi"]["category"] == "festival").all()

    def test_canonical_names(self):
        scraper = HolidayScraper()
        df = scraper.validate(scraper.scrape(date(2015, 1, 1), date(2027, 12, 31)))
        names = set(df["name"])
        assert not any(";" in n or "/" in n or "(estimated)" in n for n in names)
        assert "Diwali (Deepavali)" not in names and "Eid ul-Fitr" not in names

    def test_diwali_2026_date(self):
        scraper = HolidayScraper()
        df = scraper.scrape(date(2026, 1, 1), date(2026, 12, 31))
        assert set(df[df["name"] == "Diwali"]["date"]) == {date(2026, 11, 8)}


def test_himachal_month_is_split_into_quarter_hours(monkeypatch):
    from datetime import datetime
    from src.data.scrapers import state_sldc

    blocks = [f"{h:02d}:{m:02d} - {h:02d}:{m + 14:02d}" for h in range(24) for m in (0, 15, 30, 45)]
    table = pd.DataFrame({"No": range(96), "Time Block": blocks, "24-12-2026": range(1500, 1596),
                          "25-12-2026": [1600] * 78 + ["-"] * 18})
    asked = []

    class Reply:
        status_code, text = 200, table.to_html(index=False)

    monkeypatch.setattr(state_sldc.requests, "post", lambda url, data, **kw: asked.append(
        (data["seldatagetyr"], data["seldatagetmonth"])) or Reply())
    df = state_sldc.HimachalSLDCScraper().scrape(date(2026, 11, 29), date(2026, 12, 25))
    assert asked == [(2026, 11), (2026, 12)]
    assert len(df.drop_duplicates("timestamp")) == 96 + 78
    first = df.iloc[0]
    assert (first["timestamp"], first["demand_mw"], first["state_code"]) == (
        datetime(2026, 12, 24), 1500.0, "himachal_pradesh")


class TestKarnatakaPage:
    PAGE = ("<span id='Label6'>26/12/2026 23:28</span><span id='Label5'>16483</span><span id='Label1'>{hz}</span>"
            "<span id='Label3'>{drawal}</span><span id='Label7'>{discom}</span>")

    def read(self, monkeypatch, **values):
        from src.data.scrapers import state_sldc
        page = SimpleNamespace(status_code=200, text=self.PAGE.format(**values))
        monkeypatch.setattr(state_sldc.requests, "get", lambda *a, **k: page)
        return state_sldc.KarnatakaSLDCScraper().scrape(date(2026, 12, 26), date(2026, 12, 26))

    def test_a_dead_page_gives_no_reading(self, monkeypatch):
        """Since December 2026 the page keeps its clock going, with an old demand figure and zeros elsewhere."""
        assert self.read(monkeypatch, hz="0.000", drawal="0", discom="0").empty

    def test_a_working_page_is_read(self, monkeypatch):
        row = self.read(monkeypatch, hz="49.98", drawal="6352", discom="7012").iloc[0]
        assert (row["demand_mw"], row["frequency_hz"], row["d__BESCOM"]) == (16483.0, 49.98, 7012.0)


def test_himachal_is_read_during_the_day():
    """Its forecast for tomorrow is tested with today's readings, so the nightly run alone is too late."""
    from src.data.scrapers.state_sldc import STATE_SCRAPERS, HimachalSLDCScraper
    assert STATE_SCRAPERS["himachal_pradesh"] is HimachalSLDCScraper
