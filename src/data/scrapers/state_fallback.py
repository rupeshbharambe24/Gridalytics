"""Universal fallback demand source — Grid-India daily PSP, all states.

For the ~29 states/UTs that have no clean per-state SLDC feed (see states.py
`fallback_states()`), Grid-India's **daily Power Supply Position (PSP) report**
is the one source that covers every state uniformly: a "Power Supply Position in
States" table with each state's peak demand met, energy met, and shortage, at
daily granularity. This collector downloads that report and writes one
``state_psp_daily`` row per state per day.

Design:
  * `parse_psp_states()` is a PURE function (DataFrame -> rows) so it can be
    unit-tested without any network — the table layout is the fragile part.
  * Download tries the direct dated PDF URL first (no Selenium). Grid-India's
    report host can be slow/geo-restricted; if the direct URL fails, fall back to
    the Selenium path in grid_india.py (Chrome required).

NOTE: the live download could not be verified from the build environment
(report.grid-india.in was unreachable); run it from a network where that host
resolves. The parser below is verified against a synthetic PSP table in tests.
"""

from __future__ import annotations

import io
import re
import time
from datetime import date, datetime, timedelta

import pandas as pd
import requests
from sqlalchemy.orm import Session

from src.data.db.models import StateDemandRecord, StatePSPDaily
from .base import BaseScraper
from .states import INDIAN_STATES

_UA = {"User-Agent": "Mozilla/5.0 (Gridalytics Research Project)"}

# PSP report names vs our state codes. Start from the registry, add known aliases.
_CODE_BY_NAME: dict[str, str] = {s.name.lower(): s.code for s in INDIAN_STATES}
_CODE_BY_NAME.update({
    "jammu and kashmir": "jammu_kashmir",
    "j&k": "jammu_kashmir",
    "dnh": "dnh_dd", "dd": "dnh_dd", "dnh & dd": "dnh_dd",
    "dadra & nagar haveli": "dnh_dd",
    "pondicherry": "puducherry",
    "a&n": "andaman_nicobar", "andaman": "andaman_nicobar",
})


def _match_state(label: str) -> str | None:
    """Map a PSP row label to a state_code (exact, then substring)."""
    s = re.sub(r"\s+", " ", str(label).strip().lower())
    if s in _CODE_BY_NAME:
        return _CODE_BY_NAME[s]
    for name, code in _CODE_BY_NAME.items():
        if name and name in s:
            return code
    return None


def parse_psp_states(df: pd.DataFrame, report_date: date) -> list[dict]:
    """Extract per-state rows from a PSP 'Power Supply Position in States' table.

    Heuristic (mirrors the existing Delhi extractor): for each row whose first
    text cell matches a state, take the numeric cells as [peak_demand_met_mw,
    energy_met_mu, ...]. Pure function — no I/O — so it is unit-tested directly.
    """
    rows: list[dict] = []
    seen: set[str] = set()
    for _, r in df.iterrows():
        cells = [c for c in r.tolist() if pd.notna(c)]
        if not cells:
            continue
        code = _match_state(cells[0])
        if not code or code in seen:
            continue
        nums: list[float] = []
        for v in cells[1:]:
            try:
                nums.append(float(str(v).replace(",", "").strip()))
            except (ValueError, TypeError):
                continue
        if not nums:
            continue
        seen.add(code)
        rows.append({
            "state_code": code,
            "date": report_date,
            "peak_demand_met_mw": nums[0],
            "energy_met_mu": nums[1] if len(nums) > 1 else None,
            "shortage_mw": nums[2] if len(nums) > 2 else None,
        })
    return rows


class GridIndiaStatePSPScraper(BaseScraper):
    """Daily per-state PSP collector (universal fallback)."""

    def __init__(self):
        super().__init__(name="grid_india_state_psp", max_retries=2, retry_delay=3.0)

    # --- direct dated-URL download (no Selenium) ---------------------------
    @staticmethod
    def _psp_urls(d: date) -> list[str]:
        fy = f"{d.year}-{d.year + 1}" if d.month >= 4 else f"{d.year - 1}-{d.year}"
        mon = d.strftime("%b %Y")
        fn = f"{d.strftime('%d.%m.%y')}_NLDC_PSP.pdf"
        base = "https://report.grid-india.in/ReportData/Daily Report/PSP Report"
        return [f"{base}/{fy}/{mon}/{fn}"]

    def _download(self, d: date) -> bytes | None:
        for url in self._psp_urls(d):
            try:
                resp = self._retry_request(requests.get, url, headers=_UA, timeout=40)
                if resp.status_code == 200 and resp.content[:4] == b"%PDF":
                    return resp.content
            except Exception as e:
                self.logger.warning(f"PSP download failed for {d}: {e}")
        return None

    @staticmethod
    def _pdf_tables(content: bytes) -> list[pd.DataFrame]:
        import pdfplumber
        out: list[pd.DataFrame] = []
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            for page in pdf.pages:
                for tbl in (page.extract_tables() or []):
                    out.append(pd.DataFrame(tbl))
        return out

    def scrape(self, start_date: date, end_date: date) -> pd.DataFrame:
        rows: list[dict] = []
        current = start_date
        while current <= end_date:
            content = self._download(current)
            if content:
                for tdf in self._pdf_tables(content):
                    found = parse_psp_states(tdf, current)
                    if found:
                        rows.extend(found)
                        break  # the states table is usually a single table
            else:
                self.logger.warning(
                    f"No PSP report for {current} via direct URL. If report.grid-india.in "
                    f"is unreachable here, run from an Indian network, or use the Selenium "
                    f"path in grid_india.py.")
            current += timedelta(days=1)
        return pd.DataFrame(rows)

    def validate(self, df: pd.DataFrame) -> pd.DataFrame:
        if df is None or df.empty:
            return pd.DataFrame()
        df = df.dropna(subset=["peak_demand_met_mw"])
        df = df[(df["peak_demand_met_mw"] > 1) & (df["peak_demand_met_mw"] <= 80000)]
        return df.drop_duplicates(subset=["state_code", "date"], keep="last").reset_index(drop=True)

    def upsert(self, df: pd.DataFrame, session: Session) -> int:
        if df is None or df.empty:
            return 0
        count = 0
        for _, row in df.iterrows():
            exists = session.query(StatePSPDaily).filter(
                StatePSPDaily.state_code == row["state_code"],
                StatePSPDaily.date == row["date"],
            ).first()
            if exists:
                exists.peak_demand_met_mw = row["peak_demand_met_mw"]
                exists.energy_met_mu = row.get("energy_met_mu")
                exists.shortage_mw = row.get("shortage_mw")
            else:
                session.add(StatePSPDaily(
                    state_code=row["state_code"], date=row["date"],
                    peak_demand_met_mw=row["peak_demand_met_mw"],
                    energy_met_mu=row.get("energy_met_mu"),
                    shortage_mw=row.get("shortage_mw"),
                    source="grid_india_psp",
                ))
                count += 1
        session.flush()
        return count


def _num(v) -> float | None:
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _psp_upsert(df: pd.DataFrame, session: Session) -> int:
    """Shared upsert into state_psp_daily, keyed on (state_code, date).

    Each row must carry state_code, date, peak_demand_met_mw (+ optional
    energy_met_mu, shortage_mw, source).
    """
    if df is None or df.empty:
        return 0
    count = 0
    for _, row in df.iterrows():
        exists = session.query(StatePSPDaily).filter(
            StatePSPDaily.state_code == row["state_code"],
            StatePSPDaily.date == row["date"]).first()
        if exists:
            exists.peak_demand_met_mw = row["peak_demand_met_mw"]
            if row.get("energy_met_mu") is not None:
                exists.energy_met_mu = row.get("energy_met_mu")
        else:
            session.add(StatePSPDaily(
                state_code=row["state_code"], date=row["date"],
                peak_demand_met_mw=row["peak_demand_met_mw"],
                energy_met_mu=row.get("energy_met_mu"),
                shortage_mw=row.get("shortage_mw"),
                source=row.get("source", "sldc")))
            count += 1
    session.flush()
    return count


def _psp_validate(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.dropna(subset=["peak_demand_met_mw"])
    df = df[(df["peak_demand_met_mw"] > 1) & (df["peak_demand_met_mw"] <= 80000)]
    return df.drop_duplicates(subset=["state_code", "date"], keep="last").reset_index(drop=True)


def odisha_peak(df: pd.DataFrame) -> float | None:
    """Odisha power-status XLSX: the 'Instantaneous Peak demand' value (MW)."""
    for r in range(len(df)):
        for c in range(df.shape[1]):
            v = df.iat[r, c]
            if isinstance(v, str) and "instantaneous peak demand" in v.strip().lower():
                for cc in range(c + 1, df.shape[1]):
                    n = _num(df.iat[r, cc])
                    if n is not None and n > 100:
                        return n
    return None


class OdishaPSPScraper(BaseScraper):
    """Odisha daily peak from SLDC Odisha's Power-Status-Report XLSX archive.

    The listing page embeds direct .xlsx links for the whole history (~2025+);
    each file's 'Instantaneous Peak demand' is the day peak. -> state_psp_daily.
    """
    LIST_URL = "https://sldcorissa.org.in/report/power-status-report/"

    def __init__(self):
        super().__init__(name="sldc-odisha-psp", max_retries=2, retry_delay=3.0)

    def scrape(self, start_date: date, end_date: date) -> pd.DataFrame:
        resp = self._retry_request(requests.get, self.LIST_URL, headers=_UA, timeout=45)
        if resp.status_code != 200:
            return pd.DataFrame()
        pairs = re.findall(
            r'(https://sldcorissa\.org\.in/[^"\']*Report_Power-Status-Report_(\d{4}-\d{2}-\d{2})[^"\']*\.xlsx)',
            resp.text)
        seen, rows = set(), []
        for url, ds in pairs:
            if ds in seen:
                continue
            seen.add(ds)
            try:
                d = datetime.strptime(ds, "%Y-%m-%d").date()
            except ValueError:
                continue
            if d < start_date or d > end_date:
                continue
            try:
                r = self._retry_request(requests.get, url, headers=_UA, timeout=40)
                if r.status_code == 200 and r.content[:2] == b"PK":
                    df = pd.read_excel(io.BytesIO(r.content), header=None, engine="openpyxl")
                    peak = odisha_peak(df)
                    if peak:
                        rows.append({"state_code": "odisha", "date": d,
                                     "peak_demand_met_mw": peak, "source": "sldc_odisha"})
            except Exception as e:
                self.logger.warning(f"odisha {ds}: {e}")
            time.sleep(0.2)
        return pd.DataFrame(rows)

    def validate(self, df):
        return _psp_validate(df)

    def upsert(self, df, session):
        return _psp_upsert(df, session)


def himachal_peaks(html: str) -> list[dict]:
    """HPSLDC block-demand table -> one daily-peak row per date column.

    The table has 96 15-minute blocks (rows) with one column per date; the day
    peak is the max of that date's column (equals the explicit 'Peak Demand' row).
    """
    tabs = pd.read_html(io.StringIO(html))
    rows = []
    for t in tabs:
        if t.shape[0] < 50:
            continue
        # only the 96 time-block rows (Block Time like "00:00-00:15") — exclude
        # any total/sum/energy rows, which would otherwise inflate the max.
        block_time = t.iloc[:, 1].astype(str)
        mask = block_time.str.match(r"\s*\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2}").fillna(False)
        if not mask.any():
            continue
        for ci in range(2, t.shape[1]):
            col = t.columns[ci]
            label = col[-1] if isinstance(col, tuple) else col
            try:
                d = datetime.strptime(str(label).strip(), "%Y-%m-%d").date()
            except ValueError:
                continue
            vals = pd.to_numeric(t.iloc[mask.values, ci], errors="coerce").dropna()
            if len(vals):
                rows.append({"state_code": "himachal_pradesh", "date": d,
                             "peak_demand_met_mw": float(vals.max()), "source": "hpsldc"})
    return rows


class HimachalPSPScraper(BaseScraper):
    """Himachal daily peak from HPSLDC's block-demand admin-ajax endpoint.

    POST action=demand_day_data with seldatagetyr/seldatagetmonth returns a whole
    month of 15-minute block demand; we take each day's max. History ~FY2017+.
    (15-min detail is available from the same source if finer resolution is wanted.)
    -> state_psp_daily.
    """
    URL = "https://hpsldc.com/wp-admin/admin-ajax.php"

    def __init__(self):
        super().__init__(name="hpsldc-psp", max_retries=2, retry_delay=3.0)

    def scrape(self, start_date: date, end_date: date) -> pd.DataFrame:
        rows: list[dict] = []
        y, m = start_date.year, start_date.month
        while (y, m) <= (end_date.year, end_date.month):
            try:
                resp = self._retry_request(
                    requests.post, self.URL, headers=_UA, timeout=40,
                    data={"action": "demand_day_data", "seldatagetyr": y, "seldatagetmonth": m})
                if resp.status_code == 200 and resp.text.strip():
                    for r in himachal_peaks(resp.text):
                        if start_date <= r["date"] <= end_date:
                            rows.append(r)
            except Exception as e:
                self.logger.warning(f"himachal {y}-{m}: {e}")
            time.sleep(0.3)
            m += 1
            if m > 12:
                m, y = 1, y + 1
        return pd.DataFrame(rows)

    def validate(self, df):
        return _psp_validate(df)

    def upsert(self, df, session):
        return _psp_upsert(df, session)


def maharashtra_peak(content: bytes) -> float | None:
    """Daily state peak (MW) from a MahaSLDC daily report PDF.

    The 'STATE DEMAND MET' row lists Morning / Day@17 / Evening / Night-min; the
    day peak is the max of those.
    """
    import pdfplumber
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        txt = "\n".join((p.extract_text() or "") for p in pdf.pages[:2])
    for line in txt.split("\n"):
        if "STATE DEMAND" in line.upper():
            nums = [n for n in (_num(x) for x in re.findall(r"\d{3,6}(?:\.\d+)?", line))
                    if n is not None and 1000 < n < 80000]
            if nums:
                return max(nums)
    return None


class MaharashtraPSPScraper(BaseScraper):
    """Maharashtra daily state peak from MahaSLDC's daily report PDFs.

    Uses the site's CodeIgniter report API to resolve each date's PDF URL (naming
    changed over the years), then extracts the day peak. History ~2014+. The live
    SCADA view is an image, so these PDFs are the history source. -> state_psp_daily.
    """
    REPORTS_PAGE = "https://mahasldc.in/reports/system-operations-daily-reports"
    API = "https://mahasldc.in/report/fetchReports"

    def __init__(self):
        super().__init__(name="mahasldc-psp", max_retries=2, retry_delay=3.0)
        self._sess = requests.Session()

    def _csrf(self) -> str | None:
        r = self._sess.get(self.REPORTS_PAGE, headers=_UA, timeout=30)
        m = re.search(r"csrfHash\s*=\s*'([0-9a-f]{32})'", r.text)
        return m.group(1) if m else None

    def scrape(self, start_date: date, end_date: date) -> pd.DataFrame:
        rows: list[dict] = []
        y, m = start_date.year, start_date.month
        while (y, m) <= (end_date.year, end_date.month):
            token = self._csrf()  # refresh per month (CodeIgniter rotates it)
            if token:
                try:
                    resp = self._sess.post(self.API, headers={
                        **_UA, "X-Requested-With": "XMLHttpRequest",
                        "Referer": self.REPORTS_PAGE, "Origin": "https://mahasldc.in"},
                        data={"t": "system-operations-daily-reports", "m": m, "y": y,
                              "w": "", "d": "", "s": "", "lang": "en", "page": 1,
                              "per_page": 40, "csrf_token": token}, timeout=40)
                    for rep in resp.json().get("reports", []):
                        url = rep.get("attachment_url")
                        dd = rep.get("day") or rep.get("d")
                        if not url or not dd:
                            continue
                        try:
                            d = date(int(y), int(m), int(dd))
                        except (ValueError, TypeError):
                            continue
                        if d < start_date or d > end_date:
                            continue
                        try:
                            pr = self._sess.get(url, headers=_UA, timeout=40)
                            if pr.status_code == 200 and pr.content[:4] == b"%PDF":
                                peak = maharashtra_peak(pr.content)
                                if peak:
                                    rows.append({"state_code": "maharashtra", "date": d,
                                                 "peak_demand_met_mw": peak, "source": "mahasldc"})
                        except Exception as e:
                            self.logger.warning(f"maha {d}: {e}")
                        time.sleep(0.2)
                except Exception as e:
                    self.logger.warning(f"maha {y}-{m} list: {e}")
            m += 1
            if m > 12:
                m, y = 1, y + 1
        return pd.DataFrame(rows)

    def validate(self, df):
        return _psp_validate(df)

    def upsert(self, df, session):
        return _psp_upsert(df, session)


def parse_telangana(df: pd.DataFrame) -> list[dict]:
    """Parse a TGSLDC power-supply-position .xlsx into daily rows.

    Columns are located by header text (robust to shifts): a 'Date' column, the
    'Unrestricted Peak' demand (MW), and energy 'Met' (MU). Pure — unit-testable.
    """
    date_col = peak_col = met_col = None
    for r in range(min(4, len(df))):
        for c in range(df.shape[1]):
            v = str(df.iat[r, c]).strip().lower()
            if v == "date" and date_col is None:
                date_col = c
            elif v == "unrestricted peak":
                peak_col = c
            elif v == "met" and met_col is None:
                met_col = c
    if date_col is None or peak_col is None:
        return []
    out = []
    for r in range(len(df)):
        raw = df.iat[r, date_col]
        try:
            d = pd.to_datetime(raw, dayfirst=True).date()
        except (ValueError, TypeError):
            continue
        peak = _num(df.iat[r, peak_col])
        if peak is None or peak <= 0:
            continue
        out.append({
            "state_code": "telangana", "date": d,
            "peak_demand_met_mw": peak,
            "energy_met_mu": _num(df.iat[r, met_col]) if met_col is not None else None,
            "shortage_mw": None,
        })
    return out


class TelanganaPSPScraper(BaseScraper):
    """Telangana daily peak demand + energy from TGSLDC's by-date-range .xlsx export.

    Source: tgsldc.in/power-supply-position/download?from=&to= — clean daily series
    back to ~2016. Writes to state_psp_daily (source=tgsldc). Needs openpyxl for .xlsx.
    A state-specific daily source (preferred over the generic Grid-India PSP fallback).
    """
    URL = "https://tgsldc.in/power-supply-position/download"

    def __init__(self):
        super().__init__(name="tgsldc-psp", max_retries=2, retry_delay=3.0)

    def scrape(self, start_date: date, end_date: date) -> pd.DataFrame:
        rows: list[dict] = []
        # The export caps each request to ~one month, so fetch month by month.
        cur = date(start_date.year, start_date.month, 1)
        while cur <= end_date:
            nxt = date(cur.year + 1, 1, 1) if cur.month == 12 else date(cur.year, cur.month + 1, 1)
            a, b = max(start_date, cur), min(end_date, nxt - timedelta(days=1))
            try:
                resp = self._retry_request(
                    requests.get, self.URL, headers=_UA, timeout=45,
                    params={"from": a.isoformat(), "to": b.isoformat()})
                if resp.status_code == 200 and resp.content[:2] == b"PK":  # xlsx = zip
                    df = pd.read_excel(io.BytesIO(resp.content), header=None, engine="openpyxl")
                    rows.extend(parse_telangana(df))
            except Exception as e:
                self.logger.warning(f"Telangana {cur:%Y-%m} failed: {e}")
            time.sleep(0.3)
            cur = nxt
        return pd.DataFrame(rows)

    def validate(self, df: pd.DataFrame) -> pd.DataFrame:
        if df is None or df.empty:
            return pd.DataFrame()
        df = df.dropna(subset=["peak_demand_met_mw"])
        df = df[(df["peak_demand_met_mw"] > 1) & (df["peak_demand_met_mw"] <= 80000)]
        return df.drop_duplicates(subset=["state_code", "date"], keep="last").reset_index(drop=True)

    def upsert(self, df: pd.DataFrame, session: Session) -> int:
        if df is None or df.empty:
            return 0
        count = 0
        for _, row in df.iterrows():
            exists = session.query(StatePSPDaily).filter(
                StatePSPDaily.state_code == "telangana",
                StatePSPDaily.date == row["date"]).first()
            if exists:
                exists.peak_demand_met_mw = row["peak_demand_met_mw"]
                exists.energy_met_mu = row.get("energy_met_mu")
            else:
                session.add(StatePSPDaily(
                    state_code="telangana", date=row["date"],
                    peak_demand_met_mw=row["peak_demand_met_mw"],
                    energy_met_mu=row.get("energy_met_mu"),
                    source="tgsldc"))
                count += 1
        session.flush()
        return count


def kerala_peak(html: str) -> float | None:
    """KSLDC 'System Statistics' page -> the day's peak demand (MW).

    The page is a dense, malformed stats table where a naive max over 4-digit
    numbers picks up generation/energy figures (e.g. 6648, above Kerala's ~6033
    all-time peak). The day's demand snapshots are the only MW values each paired
    with a grid-frequency reading (~50 Hz), so we scan the compacted numeric
    stream and keep a value only when the next number is a frequency in 49..51;
    the peak is the max of those. Verified: 20/10/2026 -> 4733, 29/10/2026 -> 4953.
    """
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    seq: list[float] = []
    for cell in soup.find_all(["td", "th"]):
        m = re.fullmatch(r"\s*([0-9]{1,5}(?:\.[0-9]+)?)\s*", cell.get_text(" ", strip=True))
        if m:
            seq.append(float(m.group(1)))
    demand = [seq[i] for i in range(len(seq) - 1)
              if 1500 <= seq[i] <= 5800 and 49.0 <= seq[i + 1] <= 51.0]
    return max(demand) if demand else None


class KeralaPSPScraper(BaseScraper):
    """Kerala daily peak from KSLDC's 'System Statistics' page.

    http://www.sldckerala.com/index.php?id=1 serves only the *latest* published
    day (yesterday's full stats) — there is no date archive — so this is a daily
    *snapshot* collector: each run captures that one day's peak and accumulates
    history going forward. The page's own 'SYSTEM STATISTICS - FOR DD/MM/YYYY'
    header dates the row. -> state_psp_daily (source=sldc_kerala).
    """
    URL = "http://www.sldckerala.com/index.php?id=1"

    def __init__(self):
        super().__init__(name="ksldc-psp", max_retries=2, retry_delay=3.0)

    def scrape(self, start_date: date, end_date: date) -> pd.DataFrame:
        try:
            resp = self._retry_request(requests.get, self.URL, headers=_UA, timeout=45)
        except Exception as e:
            self.logger.warning(f"Kerala fetch failed: {e}")
            return pd.DataFrame()
        if resp.status_code != 200:
            return pd.DataFrame()
        m = re.search(r"FOR\s+(\d{1,2})/(\d{1,2})/(\d{4})", resp.text)
        if not m:
            return pd.DataFrame()
        d = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        if d < start_date or d > end_date:  # snapshot is outside the requested window
            return pd.DataFrame()
        peak = kerala_peak(resp.text)
        if not peak:
            return pd.DataFrame()
        return pd.DataFrame([{"state_code": "kerala", "date": d,
                              "peak_demand_met_mw": peak, "source": "sldc_kerala"}])

    def validate(self, df):
        return _psp_validate(df)

    def upsert(self, df, session):
        return _psp_upsert(df, session)


# energymap.in state slug -> our state_code. energymap mirrors the official NLDC PSP
# (its rows carry the source_url to the real webcdn.grid-india.in NLDC_PSP files), so
# this one API covers every state at daily granularity — the all-India fallback that
# report.grid-india.in used to serve before that host went dark.
_ENERGYMAP_SPECIAL = {"jammu-and-kashmir": "jammu_kashmir", "andaman-nicobar": "andaman_nicobar"}


def _energymap_code(slug: str) -> str:
    return _ENERGYMAP_SPECIAL.get(slug, slug.replace("-", "_"))


def report_day(label: str, url: str | None) -> date:
    """The day a mirror row's figures are for.

    Rows read from a PDF are labelled with that day. Since May 2025 most rows read
    from a spreadsheet are labelled with the day the report came out, one later,
    while the file is named after the day it covers. Matched by file name, both
    forms give the same peak for every state and day.
    """
    day = datetime.strptime(label, "%Y-%m-%d").date()
    named = re.search(r"/(\d{2}\.\d{2}\.\d{2})(?:_|%20)[^/]*\.xls$", url or "", re.IGNORECASE)
    try:
        return datetime.strptime(named[1], "%d.%m.%y").date() if named else day
    except ValueError:
        return day


def energymap_psp_rows(items: list[dict], state_code: str) -> list[dict]:
    """Collapse energymap posoco-psp items for one state to one row per date.

    A day can carry two source rows: a PDF-sourced ``peak_demand_mw`` and an
    XLS-sourced ``peak_demand_met_mw``. They agree once each is given its own day
    (see report_day). The PDF peaks stop on 3 December 2026.
    """
    by_date: dict = {}
    for it in items:
        try:
            day = report_day(it.get("date") or "", it.get("source_url"))
        except ValueError:
            continue
        cur = by_date.setdefault(day, {"mw": None, "met": None, "energy": None})
        for key, field in (("mw", "peak_demand_mw"), ("met", "peak_demand_met_mw")):
            v = it.get(field)
            if v is not None:
                cur[key] = v if cur[key] is None else max(cur[key], v)
        e = it.get("energy_met_mu")
        if e is not None:
            cur["energy"] = e if cur["energy"] is None else max(cur["energy"], e)
    rows = []
    for d, v in by_date.items():
        peak = v["mw"] if v["mw"] is not None else v["met"]
        if peak is None:
            continue
        rows.append({"state_code": state_code, "date": d,
                     "peak_demand_met_mw": float(peak),
                     "energy_met_mu": float(v["energy"]) if v["energy"] is not None else None,
                     "source": "energymap_posoco"})
    return rows


class EnergymapPSPScraper(BaseScraper):
    """All-India daily PSP via energymap.in's public API — one source, every state.

    GET api.energymap.in/api/intelligence/posoco-psp?scope=state&state=<slug>&days=N
    returns that state's daily peak/energy as published in the Grid-India (NLDC) PSP
    reports, ~2021-05 onward (the API's `days` is capped at 2000). The state roster
    comes from /api/states. This stands in for the official report.grid-india.in host
    (currently NXDOMAIN); re-verify against the official files (each row's source_url
    points at webcdn.grid-india.in) once that host is reachable. -> state_psp_daily.
    """
    API = "https://api.energymap.in/api/intelligence/posoco-psp"
    ROSTER = "https://api.energymap.in/api/states"
    MAX_DAYS = 2000

    def __init__(self, states: list[str] | None = None):
        super().__init__(name="energymap-psp", max_retries=3, retry_delay=3.0)
        self._only = set(states) if states else None  # our state_codes to keep

    def _slugs(self) -> list[str]:
        try:
            r = self._retry_request(requests.get, self.ROSTER, headers=_UA, timeout=30)
            if r.status_code == 200:
                return [it["state_slug"] for it in r.json().get("items", []) if it.get("state_slug")]
        except Exception as e:
            self.logger.warning(f"energymap roster failed: {e}")
        return []

    def history(self, days: int = MAX_DAYS) -> dict[str, list[dict]]:
        """The source's rows for the last `days` days, by state code."""
        out = {}
        for slug in self._slugs():
            code = _energymap_code(slug)
            if self._only and code not in self._only:
                continue
            try:
                r = self._retry_request(
                    requests.get, self.API, headers={**_UA, "Accept": "application/json"},
                    timeout=60, params={"days": days, "scope": "state", "state": slug})
                if r.status_code != 200:
                    self.logger.warning(f"energymap {slug}: HTTP {r.status_code}")
                    continue
                out[code] = r.json().get("items", [])
            except Exception as e:
                self.logger.warning(f"energymap {slug}: {e}")
            time.sleep(0.3)
        return out

    def scrape(self, start_date: date, end_date: date) -> pd.DataFrame:
        history = self.history(min(self.MAX_DAYS, (date.today() - start_date).days + 2))
        return pd.DataFrame([row for code, items in history.items() for row in energymap_psp_rows(items, code)
                             if start_date <= row["date"] <= end_date])

    def validate(self, df):
        return _psp_validate(df)

    def upsert(self, df: pd.DataFrame, session: Session) -> int:
        """NLDC PSP is the canonical daily series wherever it reaches (~2021-05+):
        validated against the official files and defined identically for every
        state, so it wins over a per-state SLDC row on the same date (those differ
        in definition — e.g. Odisha SLDC reports *instantaneous* peak, not 'demand
        met'). Per-state SLDC still owns the PRE-2021 dates NLDC does not cover
        (Telangana 2016+, Himachal 2017+), which lie outside this df's range."""
        if df is None or df.empty:
            return 0
        count = 0
        for _, row in df.iterrows():
            exists = session.query(StatePSPDaily).filter(
                StatePSPDaily.state_code == row["state_code"],
                StatePSPDaily.date == row["date"]).first()
            if exists and exists.source == "nldc_psp":
                continue  # read from the official report itself
            if exists:
                exists.peak_demand_met_mw = row["peak_demand_met_mw"]
                if row.get("energy_met_mu") is not None:
                    exists.energy_met_mu = row.get("energy_met_mu")
                exists.source = "energymap_posoco"
            else:
                session.add(StatePSPDaily(
                    state_code=row["state_code"], date=row["date"],
                    peak_demand_met_mw=row["peak_demand_met_mw"],
                    energy_met_mu=row.get("energy_met_mu"), source="energymap_posoco"))
                count += 1
        session.flush()
        return count


# Names used in the "States" column of the official report. Matched exactly: "HP"
# or "UP" inside another label must not count.
_NLDC_NAMES = {s.name.lower(): s.code for s in INDIAN_STATES} | {
    "up": "uttar_pradesh", "hp": "himachal_pradesh", "mp": "madhya_pradesh",
    "j&k(ut) & ladakh(ut)": "jammu_kashmir", "dnhddpdcl": "dnh_dd",
}
# Every state the report covers, so a day with fewer has a gap.
NLDC_STATES = (
    "punjab", "haryana", "rajasthan", "delhi", "uttar_pradesh", "uttarakhand", "himachal_pradesh",
    "jammu_kashmir", "chandigarh", "chhattisgarh", "gujarat", "madhya_pradesh", "maharashtra", "goa",
    "dnh_dd", "andhra_pradesh", "telangana", "karnataka", "kerala", "tamil_nadu", "puducherry", "bihar",
    "jharkhand", "odisha", "west_bengal", "sikkim", "arunachal_pradesh", "assam", "manipur", "meghalaya",
    "mizoram", "nagaland", "tripura",
)


def _sheets(content: bytes) -> dict[str, pd.DataFrame]:
    book = pd.ExcelFile(io.BytesIO(content), engine="xlrd")
    return {n: book.parse(n, header=None) for n in ("MOP_E", "TimeSeries") if n in book.sheet_names}


def _day_covered(sheet: pd.DataFrame) -> date | None:
    """The report covers the day before its "Date of Reporting"."""
    for _, row in sheet.head(8).iterrows():
        cells = [c for c in row if pd.notna(c)]
        for label, value in zip(cells, cells[1:]):
            if str(label).strip().lower().startswith("date of reporting"):
                day = pd.to_datetime(value, dayfirst=True, errors="coerce")
                return None if pd.isna(day) else day.date() - timedelta(days=1)
    return None


def nldc_state_rows(sheet: pd.DataFrame) -> list[dict]:
    """Peak, shortage at the peak and energy of every state, from sheet MOP_E."""
    day = _day_covered(sheet)
    rows = []
    for _, cells in sheet.iterrows() if day else ():
        code = _NLDC_NAMES.get(re.sub(r"\s+", " ", str(cells[1])).strip().lower())
        if code and _num(cells[2]) is not None:
            rows.append({"state_code": code, "date": day, "peak_demand_met_mw": _num(cells[2]),
                         "shortage_mw": _num(cells[3]), "energy_met_mu": _num(cells[4]), "source": "nldc_psp"})
    return rows


def nldc_national_rows(sheet: pd.DataFrame) -> list[tuple[datetime, float, float | None]]:
    """(time, demand in MW, frequency in Hz) every 15 minutes, from sheet TimeSeries."""
    day = _day_covered(sheet)
    rows = {}
    for _, cells in sheet.iterrows() if day else ():
        clock = re.fullmatch(r"(\d{1,2}):(\d{2})(?::00)?", str(cells[0]).strip())
        if clock and _num(cells[2]):
            at = datetime(day.year, day.month, day.day, int(clock[1]), int(clock[2]))
            rows.setdefault(at, (at, _num(cells[2]), _num(cells[1])))
    return list(rows.values())


class NLDCReportScraper(BaseScraper):
    """Grid-India's daily report itself: every state, and national demand every 15 minutes.

    The files are on webcdn.grid-india.in under names that cannot be guessed. Their
    addresses come from Grid-India's own list, which has a report from about 11 am on
    the next day, or else from energymap.in, which has it a day later and leaves some
    out. Reading the file rather than energymap's copy of it gives the states the
    copy leaves out, and the day is stated inside.
    -> state_psp_daily, and state_demand as 'all_india'.
    """
    LIST = "https://webapi.grid-india.in/api/v1/file"
    FILES = "https://webcdn.grid-india.in/"

    def __init__(self):
        super().__init__(name="nldc-psp", max_retries=3, retry_delay=3.0)
        self.days_read: set[date] = set()
        self._own: dict[str, dict[date, str]] = {}
        self._urls: dict[date, str] = {}
        self._listed_from: date | None = None
        self._national: list[tuple] = []

    def _own_list(self, year: str) -> dict[date, str]:
        """Grid-India's spreadsheets of a financial year such as '2026-27', by the day they cover."""
        if year not in self._own:
            self._own[year] = {}
            try:
                r = self._retry_request(requests.post, self.LIST, headers=_UA, timeout=60, json={
                    "_source": "GRDW", "_type": "DAILY_PSP_REPORT", "_fileDate": year})
                files = r.json()["retData"] if r.status_code == 200 else []
                for f in sorted(files, key=lambda f: f["Id"]):   # so that the latest upload of a day wins
                    named = re.search(r"/(\d{2}\.\d{2}\.\d{2})_[^/]*\.xls$", f["FilePath"])
                    if named:
                        self._own[year][datetime.strptime(named[1], "%d.%m.%y").date()] = self.FILES + f["FilePath"]
            except Exception as e:
                self.logger.warning(f"Grid-India's list of reports for {year} could not be read: {e}")
        return self._own[year]

    def _url(self, day: date) -> str | None:
        # a report for 31 March comes out in the next financial year
        for d in (day, day + timedelta(days=1)):
            start = d.year - (d.month < 4)
            if url := self._own_list(f"{start}-{(start + 1) % 100:02}").get(day):
                return url
        return self._mirror_url(day)

    def _mirror_url(self, day: date) -> str | None:
        if self._listed_from is None or day < self._listed_from:
            r = self._retry_request(
                requests.get, EnergymapPSPScraper.API, headers={**_UA, "Accept": "application/json"}, timeout=60,
                params={"days": min(EnergymapPSPScraper.MAX_DAYS, (date.today() - day).days + 2),
                        "scope": "state", "state": "delhi"})
            links = [(i["date"], i["source_url"]) for i in r.json().get("items", []) if i.get("source_url")]
            # sorted, so that the highest report number of a day comes last
            self._urls = {report_day(*link): link[1] for link in sorted(links, key=lambda link: link[1])
                          if link[1].lower().endswith(".xls")}
            self._listed_from = day
        return self._urls.get(day)

    def scrape(self, start_date: date, end_date: date) -> pd.DataFrame:
        rows, self._national = [], []
        for i in range((end_date - start_date).days + 1):
            day = start_date + timedelta(days=i)
            url = self._url(day)
            if not url:
                self.logger.info(f"No report published for {day} yet")
                continue
            r = self._retry_request(requests.get, url, headers=_UA, timeout=60)
            if r.status_code != 200:
                self.logger.warning(f"Report for {day}: HTTP {r.status_code}")
                continue
            sheets = _sheets(r.content)
            states = nldc_state_rows(sheets["MOP_E"])
            if {s["date"] for s in states} != {day}:
                self.logger.warning(f"Report for {day} could not be read, or is for another day")
                continue
            rows += states
            if "TimeSeries" in sheets:
                self._national += nldc_national_rows(sheets["TimeSeries"])
            self.days_read.add(day)
        return pd.DataFrame(rows)

    def validate(self, df: pd.DataFrame) -> pd.DataFrame:
        return _psp_validate(df)

    def upsert(self, df: pd.DataFrame, session: Session) -> int:
        """Store the figures; the report itself wins over any copy of it."""
        count = 0
        for new in df.to_dict("records"):
            row = session.query(StatePSPDaily).filter_by(state_code=new["state_code"], date=new["date"]).first()
            count += row is None
            if row is None:
                row = StatePSPDaily(state_code=new["state_code"], date=new["date"])
                session.add(row)
            for field in ("peak_demand_met_mw", "energy_met_mu", "shortage_mw"):
                if pd.notna(new[field]):
                    setattr(row, field, new[field])
            row.source = "nldc_psp"
        if self._national:
            times = [at for at, _, _ in self._national]
            stored = {r.timestamp: r for r in session.query(StateDemandRecord).filter(
                StateDemandRecord.state_code == "all_india", StateDemandRecord.timestamp.between(min(times), max(times)))}
            for at, mw, hz in self._national:
                row = stored.get(at)
                count += row is None
                if row is None:
                    row = StateDemandRecord(state_code="all_india", timestamp=at)
                    session.add(row)
                row.demand_mw, row.frequency_hz, row.source = mw, hz, "nldc_psp"
        session.flush()
        return count
