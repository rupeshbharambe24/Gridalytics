"""Daily figures for every state: right day, every state, no silent gaps."""

import sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import create_engine, insert
from sqlalchemy.orm import sessionmaker

from src.data import scheduler
from src.data.db.models import Base, StateDemandRecord, StatePSPDaily
from src.data.scrapers import state_fallback
from src.data.scrapers.state_fallback import (
    NLDC_STATES, EnergymapPSPScraper, NLDCReportScraper, energymap_psp_rows, nldc_national_rows, nldc_state_rows,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from fix_state_daily_dates import repair_daily, repair_national  # noqa: E402

FILES = "https://webcdn.grid-india.in/files/grdw/2026/12/"


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def item(label, file, pdf=None, xls=None, energy=None):
    return {"date": label, "source_url": FILES + file if file else None,
            "peak_demand_mw": pdf, "peak_demand_met_mw": xls, "energy_met_mu": energy}


class TestMirrorDates:
    """The mirror labels spreadsheet figures with the day the report came out."""

    def test_spreadsheet_figures_belong_to_the_day_in_the_file_name(self):
        rows = energymap_psp_rows([item("2026-12-25", "24.12.26_NLDC_PSP_274.xls", xls=10024.0, energy=180.96)], "haryana")
        assert [(r["date"], r["peak_demand_met_mw"]) for r in rows] == [(date(2026, 12, 24), 10024.0)]

    def test_one_days_figures_are_not_mixed_with_the_next_days(self):
        rows = energymap_psp_rows([
            item("2026-12-02", "02.12.26_NLDC_PSP_9.pdf", pdf=4295.0, energy=79.2),
            item("2026-12-02", "01.12.26_NLDC_PSP_8.xls", xls=4999.0, energy=99.0),
        ], "delhi")
        assert {r["date"].day: (r["peak_demand_met_mw"], r["energy_met_mu"]) for r in rows} == {
            1: (4999.0, 99.0), 2: (4295.0, 79.2)}

    def test_pdf_label_is_kept_when_its_file_is_misnamed(self):
        rows = energymap_psp_rows([item("2021-12-31", "01.01.21_NLDC_PSP.pdf", pdf=4634.0)], "delhi")
        assert rows[0]["date"] == date(2021, 12, 31)

    @pytest.mark.parametrize("file", ["1670387873wpdm_upload_332.xls", None])
    def test_label_is_kept_when_the_file_name_has_no_date(self, file):
        rows = energymap_psp_rows([item("2022-03-04", file, xls=4000.0)], "delhi")
        assert rows[0]["date"] == date(2022, 3, 4)


def state_sheet(reported="25-Dec-2026"):
    head = ["Report for previous day", None, None, None, None, None, "Date of Reporting:", None, reported]
    columns = ["Region\n", "States", "Met during the day (MW)", "Maximum Demand (MW)", "(MU)", "Schedule\n(MU)",
               "(MU)", "(MW)", "Shortage (MU)"]
    rows = [
        [None, "Haryana", 10024, 0, 180.96, 120.68, -2.31, "761/ -558", 0],
        ["NR", "UP", 21852, 12, 410.99, 88.05, -4.96, "1743/ -842", 0],
        [None, "HP", 2276, 0, 40.39, 31.49, -0.55, "430/ -126", 0],
        [None, "J&K(UT) & Ladakh(UT)", 3212, 0, 63.05, 59.23, -0.11, "299/ -374", 0],
        [None, "Bulk Consumer_NR ISTS", 307, 0, 5.86, 5.48, 0.39, "122/ -115", 0],
        [None, "MP", 20790, 0, 372.42, 244.01, -0.05, "2206/ -1637", 0],
        [None, "DNHDDPDCL", 1359, 0, 30.54, 30.43, 0.11, "0/ -228", 0],
        [None, "AMNSIL", 872, 0, 18.6, 8.8, 0.6, 269, 0],
        [None, "DVC", 3098, 0, 67.69, -40.68, 0.56, "312/ -495", 0],
    ]
    return pd.DataFrame([[None] * 9, head, columns, *rows])


def national_sheet(reported="25-Dec-2026", first=167871):
    rows = [["Date of Reporting:"] + [None] * 13 + [reported, None], ["TIME", "FREQUENCY\n(Hz)", "DEMAND\nMET"] + [None] * 13]
    for i in range(96):
        rows.append([f"{i // 4}:{i % 4 * 15:02d}", 50.01, first + i] + [None] * 13)
    rows.append(["Demand Met (Demand Met...) " ] + [None] * 15)
    return pd.DataFrame(rows)


class TestOfficialReport:
    def test_reads_every_state_for_the_day_before_the_report(self):
        rows = nldc_state_rows(state_sheet())
        assert {r["state_code"]: r["peak_demand_met_mw"] for r in rows} == {
            "haryana": 10024.0, "uttar_pradesh": 21852.0, "himachal_pradesh": 2276.0, "jammu_kashmir": 3212.0,
            "madhya_pradesh": 20790.0, "dnh_dd": 1359.0}
        assert {r["date"] for r in rows} == {date(2026, 12, 24)}
        up = next(r for r in rows if r["state_code"] == "uttar_pradesh")
        assert (up["energy_met_mu"], up["shortage_mw"]) == (410.99, 12.0)

    def test_reads_national_demand_every_15_minutes(self):
        rows = nldc_national_rows(national_sheet())
        assert len(rows) == 96
        assert rows[0] == (datetime(2026, 12, 24, 0, 0), 167871.0, 50.01)
        assert rows[-1][0] == datetime(2026, 12, 24, 23, 45)

    def test_a_sheet_without_a_date_is_not_guessed(self):
        assert nldc_state_rows(state_sheet(reported=None)) == []
        assert nldc_national_rows(national_sheet(reported=None)) == []


def test_the_mirror_does_not_replace_the_official_report(session):
    day = date(2026, 12, 24)
    session.add(StatePSPDaily(state_code="haryana", date=day, peak_demand_met_mw=10024.0, source="nldc_psp"))
    session.commit()
    EnergymapPSPScraper().upsert(pd.DataFrame([
        {"state_code": "haryana", "date": day, "peak_demand_met_mw": 1.0, "energy_met_mu": 2.0},
        {"state_code": "goa", "date": day, "peak_demand_met_mw": 800.0, "energy_met_mu": 14.8}]), session)
    assert {r.state_code: (r.peak_demand_met_mw, r.source) for r in session.query(StatePSPDaily)} == {
        "haryana": (10024.0, "nldc_psp"), "goa": (800.0, "energymap_posoco")}


class Reply:
    def __init__(self, items=None, content=b"", status=200):
        self.status_code, self.content, self._items = status, content, items

    def json(self):
        return {"items": self._items, "retData": self._items}


@pytest.fixture
def grid(monkeypatch):
    """The two sites: the mirror's list of reports, and the reports themselves."""
    reports = {}

    def get(url, **kwargs):
        if url == EnergymapPSPScraper.API:
            return Reply([item(str(d + timedelta(days=1)), f"{d:%d.%m.%y}_NLDC_PSP_{n}.xls", xls=1.0)
                          for d in reports for n in (110, 274)])
        name = url.rsplit("/", 1)[1]
        day = datetime.strptime(name[:8], "%d.%m.%y").date()
        assert "_274" in name, "the latest version of the report should be used"
        return Reply(content=str(day).encode()) if reports[day] else Reply(status=404)

    def sheets(content):
        day = date.fromisoformat(content.decode())
        reported = f"{day + timedelta(days=1):%d-%b-%Y}"
        return {"MOP_E": state_sheet(reported), "TimeSeries": national_sheet(reported)}

    monkeypatch.setattr(state_fallback.requests, "get", get)
    monkeypatch.setattr(state_fallback.requests, "post", lambda url, **kwargs: Reply(status=404))
    monkeypatch.setattr(state_fallback, "_sheets", sheets)
    return reports


@pytest.fixture
def listing(grid, monkeypatch):
    """Grid-India's own list of reports, by financial year. The mirror has none of these."""
    years, asked = {}, []

    def post(url, json, **kwargs):
        asked.append(json["_fileDate"])
        files = years.get(json["_fileDate"], [])
        return Reply([{"Id": i, "Title_": f"{d:%d.%m.%y}_NLDC_PSP", "FilePath": f"files/grdw/2026/12/{d:%d.%m.%y}_NLDC_PSP_{n}"}
                      for i, d, n in files])

    monkeypatch.setattr(state_fallback.requests, "post", post)
    monkeypatch.setattr(EnergymapPSPScraper, "API", "https://mirror.invalid")
    years["asked"] = asked
    return years


class TestOfficialScraper:
    DAY = date(2026, 12, 24)

    def test_replaces_a_figure_stored_under_the_wrong_day(self, session, grid):
        grid[self.DAY] = True
        session.add(StatePSPDaily(state_code="haryana", date=self.DAY, peak_demand_met_mw=9111.0,
                                  energy_met_mu=170.0, source="energymap_posoco"))
        session.commit()
        scraper = NLDCReportScraper()
        assert scraper.run(self.DAY, self.DAY, session) == 5 + 96
        row = session.query(StatePSPDaily).filter_by(state_code="haryana").one()
        assert (row.peak_demand_met_mw, row.energy_met_mu, row.source) == (10024.0, 180.96, "nldc_psp")
        assert scraper.days_read == {self.DAY}

    def test_national_demand_is_stored_once(self, session, grid):
        grid[self.DAY] = True
        session.add(StateDemandRecord(state_code="all_india", timestamp=datetime(2026, 12, 24), demand_mw=1.0))
        session.commit()
        for _ in range(2):
            NLDCReportScraper().run(self.DAY, self.DAY, session)
        rows = session.query(StateDemandRecord).filter_by(state_code="all_india").order_by(StateDemandRecord.timestamp).all()
        assert len(rows) == 96
        assert (rows[0].demand_mw, rows[0].frequency_hz, rows[0].source) == (167871.0, 50.01, "nldc_psp")

    def test_a_report_the_mirror_does_not_have_yet_is_read(self, session, grid, listing, monkeypatch):
        """The mirror lists a report about a day after Grid-India publishes it."""
        grid[self.DAY] = True
        # newest first, as the site gives them; the PDF and the earlier upload are not used
        listing["2026-27"] = [(9, self.DAY, "274.xls"), (8, self.DAY, "532.pdf"), (5, self.DAY, "999.xls")]
        get = state_fallback.requests.get
        monkeypatch.setattr(state_fallback.requests, "get", lambda url, **kwargs: Reply([])
                            if url == EnergymapPSPScraper.API else get(url, **kwargs))
        scraper = NLDCReportScraper()
        assert scraper.run(self.DAY, self.DAY, session) == 5 + 96 + 1
        assert scraper.days_read == {self.DAY}

    def test_the_list_is_fetched_once_per_financial_year(self, session, grid, listing):
        days = [date(2026, 3, 30), date(2026, 3, 31), date(2026, 4, 1)]
        for d in days:
            grid[d] = True
        listing["2025-26"] = [(1, days[0], "274.xls")]
        listing["2026-27"] = [(2, days[1], "274.xls"), (3, days[2], "274.xls")]   # published on 1 April
        scraper = NLDCReportScraper()
        for d in days:
            scraper._url(d)
        assert all(scraper._url(d) for d in days)
        assert sorted(listing["asked"]) == ["2025-26", "2026-27"]

    def test_an_unreadable_report_is_not_counted_as_read(self, session, grid):
        grid[self.DAY] = False
        scraper = NLDCReportScraper()
        assert scraper.run(self.DAY, self.DAY, session) == 0
        assert scraper.days_read == set()


class TestNightlyJob:
    def run(self, monkeypatch, session, unread=()):
        @contextmanager
        def fake_session():
            yield session

        asked, mirror = [], []

        class Report:
            days_read = set()

            def run(self, start, end, s):
                assert start == end
                asked.append(start)
                if start not in unread:
                    self.days_read = self.days_read | {start}
                return 0

        monkeypatch.setattr(scheduler, "get_session", fake_session)
        monkeypatch.setattr(scheduler, "NLDCReportScraper", Report)
        monkeypatch.setattr(scheduler.EnergymapPSPScraper, "run", lambda self, a, b, s: mirror.append((a, b)) or 0)
        scheduler.scrape_state_psp_latest()
        return asked, mirror

    @pytest.fixture
    def full(self, session):
        """90 days with every state and all national readings."""
        self.yesterday = date.today() - timedelta(days=1)
        days = [self.yesterday - timedelta(days=i) for i in range(91)]
        session.execute(insert(StatePSPDaily), [
            {"state_code": code, "date": day, "peak_demand_met_mw": 9000} for day in days for code in NLDC_STATES])
        session.execute(insert(StateDemandRecord), [
            {"state_code": "all_india", "demand_mw": 2e5, "timestamp": datetime(d.year, d.month, d.day, k // 4, k % 4 * 15)}
            for d in days for k in range(96)])
        session.commit()
        return session

    def ago(self, *days):
        return [self.yesterday - timedelta(days=d) for d in days]

    def test_a_normal_night_reads_the_last_days_again(self, monkeypatch, full):
        asked, mirror = self.run(monkeypatch, full)
        assert asked == self.ago(4, 3, 2, 1, 0)
        assert mirror == []

    def test_a_day_with_one_state_missing_is_read_again(self, monkeypatch, full):
        full.query(StatePSPDaily).filter_by(state_code="kerala", date=self.ago(40)[0]).delete()
        asked, _ = self.run(monkeypatch, full)
        assert asked == self.ago(40, 4, 3, 2, 1, 0)

    def test_missing_national_demand_is_read_again(self, monkeypatch, full):
        full.query(StateDemandRecord).filter(StateDemandRecord.timestamp >= self.ago(20)[0],
                                             StateDemandRecord.timestamp < self.ago(19)[0]).delete()
        assert self.run(monkeypatch, full)[0] == self.ago(20, 4, 3, 2, 1, 0)

    def test_catching_up_is_limited_to_90_days(self, monkeypatch, session):
        asked, _ = self.run(monkeypatch, session)
        assert len(asked) == 90 and asked[-1] == date.today() - timedelta(days=1)

    def test_the_mirror_fills_in_for_reports_that_cannot_be_read(self, monkeypatch, full):
        missing = self.ago(3, 1)
        _, mirror = self.run(monkeypatch, full, unread=missing)
        assert mirror == [(missing[0], missing[1])]


class TestRepair:
    """scripts/fix_state_daily_dates.py: what is already stored under the wrong day."""

    ITEMS = [
        item("2026-01-06", "05.01.26_NLDC_PSP_5.xls", xls=5000.0, energy=50.0),
        item("2026-01-07", "06.01.26_NLDC_PSP_6.xls", xls=6000.0, energy=60.0),
        item("2026-01-10", "10.01.26_NLDC_PSP_10.pdf", pdf=9900.0, energy=99.0),
        item("2026-01-10", "10.01.26_NLDC_PSP_10.xls", xls=9900.0, energy=99.0),
    ]

    def daily(self, session):
        return {r.date.day: (r.peak_demand_met_mw, r.energy_met_mu) for r in session.query(StatePSPDaily)}

    def test_daily_figures_move_to_their_day(self, session):
        for day, mw, source in ((6, 5000.0, "energymap_posoco"), (7, 6000.0, "energymap_posoco"),
                                (8, 7777.0, "energymap_posoco"), (10, 9900.0, "nldc_psp_official")):
            session.add(StatePSPDaily(state_code="uttar_pradesh", date=date(2026, 1, day), peak_demand_met_mw=mw,
                                      energy_met_mu=mw / 100, source=source))
        session.commit()
        counts = repair_daily(session, "uttar_pradesh", self.ITEMS)
        # 7 January held the 6th's figure and has none of its own. 8 January is not explained, so it stays.
        assert self.daily(session) == {5: (5000.0, 50.0), 6: (6000.0, 60.0), 8: (7777.0, 77.77), 10: (9900.0, 99.0)}
        assert counts == {"added": 1, "changed": 1, "removed": 1}
        assert repair_daily(session, "uttar_pradesh", self.ITEMS) == {"added": 0, "changed": 0, "removed": 0}

    def test_national_demand_moves_to_its_day_once(self, session):
        def add(day, mw, source="nldc_timeseries"):
            session.add(StateDemandRecord(state_code="all_india", timestamp=datetime(2026, 1, day, 9, 15), demand_mw=mw,
                                          frequency_hz=50.0, source=source))
        add(6, 5.0), add(7, 6.0), add(10, 10.0), add(11, 11.0, "nldc_psp")
        session.commit()
        for moved in (2, 0):
            assert repair_national(session, self.ITEMS) == moved
            rows = session.query(StateDemandRecord).order_by(StateDemandRecord.timestamp)
            assert [(r.timestamp, r.demand_mw, r.source) for r in rows] == [
                (datetime(2026, 1, d, 9, 15), mw, "nldc_psp") for d, mw in ((5, 5.0), (6, 6.0), (10, 10.0), (11, 11.0))]
