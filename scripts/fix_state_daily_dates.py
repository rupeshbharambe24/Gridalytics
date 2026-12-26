"""Put stored daily state figures and national demand under the day they are for (one-off).

Since May 2025 the source has labelled figures read from spreadsheets with the day
the report came out, one day late. That affected:

  1. state_psp_daily: Uttar Pradesh, Madhya Pradesh and Himachal Pradesh from June
     2025 to June 2026 (287 days each), and every state from December 2026. Energy
     could also be the larger of two days' figures.
  2. state_demand, 'all_india': most days since May 2025.

The collector has dated both correctly since src/data/scrapers/state_fallback.py
got report_day(). A second run changes nothing. Back up the database first.

    python scripts/fix_state_daily_dates.py           # only report what would change
    python scripts/fix_state_daily_dates.py --apply
"""

import argparse
import logging
import sys
from collections import Counter
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import delete, insert, select

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.data.db.models import StateDemandRecord, StatePSPDaily
from src.data.db.session import get_session
from src.data.scrapers.state_fallback import EnergymapPSPScraper, energymap_psp_rows, report_day

OLD_NATIONAL, NATIONAL = "nldc_timeseries", "nldc_psp"


def repair_daily(session, state: str, items: list[dict]) -> dict:
    """Give the state's figures from energymap their own day.

    A stored figure that has no counterpart is only removed if it is exactly the
    figure the source had put under that wrong day.
    """
    right = {r["date"]: r for r in energymap_psp_rows(items, state)}
    wrong = {date.fromisoformat(i["date"]): i["peak_demand_met_mw"] for i in items
             if i.get("peak_demand_met_mw") and report_day(i["date"], i.get("source_url")).isoformat() != i["date"]}
    stored = {r.date: r for r in session.query(StatePSPDaily).filter_by(state_code=state)}
    counts = {"added": 0, "changed": 0, "removed": 0}
    for day, new in right.items():
        row = stored.get(day)
        if row is None:
            session.add(StatePSPDaily(**new))
            counts["added"] += 1
        elif row.source == "energymap_posoco":
            now = (new["peak_demand_met_mw"], new["energy_met_mu"] or row.energy_met_mu)
            if now != (row.peak_demand_met_mw, row.energy_met_mu):
                row.peak_demand_met_mw, row.energy_met_mu = now
                counts["changed"] += 1
    for day, row in stored.items():
        if day not in right and row.source == "energymap_posoco" and row.peak_demand_met_mw == wrong.get(day):
            session.delete(row)
            counts["removed"] += 1
    session.flush()
    return counts


def repair_national(session, items: list[dict]) -> int:
    """Move national readings to their own day. Returns how many days moved."""
    files = {}
    for i in items:
        if (i.get("source_url") or "").lower().endswith(".xls"):
            files.setdefault(i["date"], []).append(i["source_url"])
    # the loader took the last file listed under each label
    day_of = {date.fromisoformat(label): report_day(label, sorted(urls)[-1]) for label, urls in files.items()}

    t = StateDemandRecord.__table__
    national = t.c.state_code == "all_india"
    old = session.execute(select(t.c.timestamp, t.c.demand_mw, t.c.frequency_hz, t.c.created_at)
                          .where(national, t.c.source == OLD_NATIONAL).order_by(t.c.timestamp)).all()
    taken = set(session.scalars(select(t.c.timestamp).where(national, t.c.source != OLD_NATIONAL)))
    rows, moved = [], set()
    for at, mw, hz, created in old:
        day = day_of.get(at.date(), at.date())
        if day != at.date():
            moved.add(at.date())
        at = datetime.combine(day, at.time())
        if at not in taken:
            taken.add(at)
            rows.append({"state_code": "all_india", "timestamp": at, "demand_mw": mw, "frequency_hz": hz,
                         "source": NATIONAL, "created_at": created})
    session.execute(delete(t).where(national, t.c.source == OLD_NATIONAL))
    if rows:
        session.execute(insert(t), rows)
    return len(moved)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="save the changes")
    args = ap.parse_args()

    history = EnergymapPSPScraper().history()
    if not history:
        raise SystemExit("The source returned nothing; try again later")
    with get_session() as session:
        total = Counter()
        for state, items in history.items():
            counts = repair_daily(session, state, items)
            total.update(counts)
            print(f"{state:20}" + "".join(f"{k} {n:<6}" for k, n in counts.items()))
        print("daily figures:", dict(total))
        print("national demand, days moved:", repair_national(session, history["delhi"]))
        if not args.apply:
            session.rollback()
            print("Nothing saved. Run with --apply to save.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    main()
