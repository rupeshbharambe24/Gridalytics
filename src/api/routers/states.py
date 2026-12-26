"""State-wise endpoints: every state's data, demand, models and forecasts.

One model forecasts the daily peak of every state (src/forecasting/state_daily.py).
States with readings within the day also have an hourly model of their own
(src/forecasting/state_hourly.py). Delhi is served by the forecast router.
"""

import logging
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from sqlalchemy import func

from src.data.db.session import get_db
from src.data.db.models import StateDemandRecord, StatePSPDaily, DemandRecord
from src.data.scrapers.state_sldc import OFFICIAL_SOURCE
from src.data.scrapers.states import INDIAN_STATES, STATES_BY_CODE
from src.forecasting.state_daily import forecast_peaks
from src.forecasting.state_hourly import forecast_hours
from src.models.day_ahead_model import DayAheadForecaster
from src.models.state_daily_model import StateDailyForecaster

logger = logging.getLogger(__name__)
router = APIRouter()

_DAILY_MODEL = Path("models") / "states_daily"   # one model for every state's daily peak
_HOURLY_MODELS = Path("models") / "states"        # <state>/hourly


@lru_cache(maxsize=1)
def _daily_model():
    return StateDailyForecaster.load(_DAILY_MODEL) if (_DAILY_MODEL / "meta.json").exists() else None


@lru_cache(maxsize=None)
def _hourly_model(code: str):
    path = _HOURLY_MODELS / code / "hourly"
    return DayAheadForecaster.load(path) if (path / "meta.json").exists() else None


def clear_forecaster_cache() -> int:
    """Forget the loaded models, so that new ones are read from disk on the next request."""
    n = _daily_model.cache_info().currsize + _hourly_model.cache_info().currsize
    _daily_model.cache_clear(), _hourly_model.cache_clear()
    return n


def _card(code: str, resolution: str, model, score: dict) -> dict:
    """What the model is and how it did for this state on tomorrow's demand, in the backtest."""
    m = model.metrics
    keep = ("mape", "mape_copy_latest_day", "days", "days_better_than_copy_latest_day", "interval_90_coverage_pct")
    return {
        "state": code, "resolution": resolution, "source": "psp" if resolution == "daily" else "state_demand",
        "served_model": "LightGBM",
        "tested": {k: score[k] for k in keep} | {"from": m["backtest_from"], "to": m["backtest_to"]},
        "features": len(model.feature_names), "feature_list": model.feature_names, "weather": True,
        "data_period_start": m["trained_from"], "data_period_end": m["trained_through"],
    }


def _all_models(code: str) -> list[dict]:
    """The models that forecast this state. The first one is its headline."""
    out = []
    if (daily := _daily_model()) and code in daily.states:
        out.append(_card(code, "daily", daily, daily.metrics["states"][code]))
    if code != "delhi" and (hourly := _hourly_model(code)):
        out.append(_card(code, "hourly", hourly, hourly.metrics["1"]))
    return out


def _counts(db: Session) -> tuple[dict, dict]:
    """Readings within the day, and days with a daily figure, stored per state."""
    def per_state(table):
        return dict(db.query(table.state_code, func.count()).group_by(table.state_code).all())
    return per_state(StateDemandRecord) | {"delhi": db.query(func.count(DemandRecord.id)).scalar() or 0}, \
        per_state(StatePSPDaily)


def _state_dict(counts: tuple[dict, dict], st, detail: bool = False) -> dict:
    n, days = (c.get(st.code, 0) for c in counts)
    models = _all_models(st.code)
    if st.code == "delhi":
        headline = {"resolution": "multi", "served_model": "LightGBM",
                    "note": "Forecast by its own model, hourly, every 5 minutes and as a daily peak."}
    else:
        headline = models[0] if models else None
    d = {
        "code": st.code, "name": st.name, "region": st.region.value,
        "tier": st.tier.value, "method": st.method.value, "scraper": st.scraper,
        "discoms": list(st.discoms), "discom_level": st.discom_level,
        "rows_stored": n, "days_stored": days, "has_data": n > 0 or days > 0,
        "has_model": headline is not None,
        "model_count": len(models),
    }
    if detail:
        d["models"] = models
        d["source_url"] = st.source_url
        d["notes"] = st.notes
    if headline:   # the list leaves out the long feature list
        d["model"] = headline if detail else {k: v for k, v in headline.items() if k != "feature_list"}
    return d


@router.get("")
def list_states(db: Session = Depends(get_db)):
    """Registry + live status for all 36 states/UTs, with a rollout summary."""
    counts = _counts(db)
    states = [_state_dict(counts, st) for st in INDIAN_STATES]
    summary = {
        "total": len(states),
        "with_data": sum(1 for s in states if s["has_data"]),
        "with_model": sum(1 for s in states if s["has_model"]),
        "direct": sum(1 for st in INDIAN_STATES if st.tier.value == "direct"),
        "fallback": sum(1 for st in INDIAN_STATES if st.tier.value == "fallback"),
        "deferred": sum(1 for st in INDIAN_STATES if st.tier.value == "deferred"),
        "discom_level": sum(1 for st in INDIAN_STATES if st.discom_level),
    }
    return {"summary": summary, "states": states}


@router.get("/{code}")
def state_detail(code: str, db: Session = Depends(get_db)):
    st = STATES_BY_CODE.get(code)
    if not st:
        raise HTTPException(status_code=404, detail=f"Unknown state '{code}'")
    return _state_dict(_counts(db), st, detail=True)


@router.get("/{code}/forecast")
def state_forecast(
    code: str,
    resolution: str | None = Query(None, description="daily (peaks) or hourly; default = the state's headline model"),
    target: str | None = Query(None, description="YYYY-MM-DD; default = the week from tomorrow (daily) or tomorrow (hourly)"),
    db: Session = Depends(get_db),
):
    """Demand forecast for a state: timestamps with predicted, lower and upper MW.

    A given `target` is forecast from what was known on the evening before.
    """
    models = {m["resolution"]: m for m in _all_models(code)}   # all_india has one too, though it is no state
    if not models:
        raise HTTPException(status_code=404, detail=f"No trained model for '{code}'")
    resolution = resolution or next(iter(models))
    if resolution not in models:
        raise HTTPException(status_code=404, detail=f"No '{resolution}' model for '{code}' (have {list(models)})")
    try:
        today = datetime.strptime(target, "%Y-%m-%d").date() - timedelta(days=1) if target else None
    except ValueError:
        raise HTTPException(status_code=400, detail="target must be YYYY-MM-DD")

    try:
        if resolution == "daily":
            out = forecast_peaks(_daily_model(), db, code, today=today, days=1 if target else 7)
        else:
            out = forecast_hours(_hourly_model(code), db, code, today=today)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return out | {"served_model": models[resolution]["served_model"], "tested": models[resolution]["tested"]}


def _daily_peaks(db: Session, st, days: int) -> dict:
    """Daily peaks, for a state without readings within the day."""
    q = db.query(StatePSPDaily.date, StatePSPDaily.peak_demand_met_mw).filter(
        StatePSPDaily.state_code == st.code, StatePSPDaily.peak_demand_met_mw.isnot(None))
    rows = q.order_by(StatePSPDaily.date.desc()).limit(days + 1).all()[::-1]
    series = [{"t": f"{day} 00:00:00", "mw": round(mw, 1)} for day, mw in rows]
    return {"code": st.code, "name": st.name, "latest": str(rows[-1][0]) if rows else None,
            "resolution": "daily", "series": series, "n": len(series), "total": len(series)}


@router.get("/{code}/demand")
def state_demand(code: str,
                 days: int = Query(14, ge=1, le=365),
                 max_points: int = Query(1500, ge=100, le=5000),
                 db: Session = Depends(get_db)):
    """Recent stored demand series for a state (for the dashboard chart).

    Downsamples (uniform stride) to at most ``max_points`` so a fine-resolution
    state (Delhi 5-min = thousands of points) never ships a heavy payload — keeps
    the dashboard instant.
    """
    st = STATES_BY_CODE.get(code)
    if not st:
        raise HTTPException(status_code=404, detail=f"Unknown state '{code}'")

    if code == "delhi":
        latest = db.query(func.max(DemandRecord.timestamp)).scalar()
        if latest is None:
            return {"code": code, "name": st.name, "series": [], "n": 0}
        cutoff = latest - timedelta(days=days)
        q = (db.query(DemandRecord.timestamp, DemandRecord.delhi_mw)
             .filter(DemandRecord.timestamp >= cutoff)
             .order_by(DemandRecord.timestamp.asc()).all())
    else:
        stored = [StateDemandRecord.state_code == code]
        if code in OFFICIAL_SOURCE:
            stored.append(StateDemandRecord.source == OFFICIAL_SOURCE[code])
        latest = db.query(func.max(StateDemandRecord.timestamp)).filter(*stored).scalar()
        if latest is None:
            return _daily_peaks(db, st, days)
        cutoff = latest - timedelta(days=days)
        q = (db.query(StateDemandRecord.timestamp, StateDemandRecord.demand_mw)
             .filter(*stored, StateDemandRecord.timestamp >= cutoff)
             .order_by(StateDemandRecord.timestamp.asc()).all())

    series = [{"t": str(t), "mw": round(float(v), 1)} for t, v in q if v is not None]
    total = len(series)
    if total > max_points:
        stride = total // max_points + 1
        series = series[::stride]
    return {"code": code, "name": st.name, "latest": str(latest),
            "series": series, "n": len(series), "total": total}
