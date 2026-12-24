"""Dashboard data endpoints - live demand, stats, heatmaps, anomalies."""

import logging
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from sqlalchemy import func

from src.data.db.session import get_db
from src.data.db.models import DemandRecord, WeatherRecord, PredictionLog, PredictionLogHourly, WeatherForecastLog
from src.data.loaders import load_demand, load_weather
from src.data.scrapers.open_meteo import IST_OFFSET
from src.api.schemas import (
    LiveDashboardResponse, SummaryStatsResponse,
    HeatmapResponse, AnomalyResponse, AnomalyItem,
    ModelPerformanceResponse,
)
from src.api.model_registry import get_available_models
from src.evaluation.metrics import classify_delhi_season

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/live", response_model=LiveDashboardResponse)
def get_live_dashboard(db: Session = Depends(get_db)):
    """Get latest demand reading, weather, and quick forecast."""
    # Latest demand
    latest = db.query(DemandRecord).order_by(DemandRecord.timestamp.desc()).first()
    # The table also holds the coming week's forecast, so stop at the current hour (IST).
    latest_weather = (
        db.query(WeatherRecord)
        .filter(WeatherRecord.timestamp <= datetime.utcnow() + IST_OFFSET)
        .order_by(WeatherRecord.timestamp.desc())
        .first()
    )

    # Today's stats
    today = date.today()
    today_start = datetime.combine(today, datetime.min.time())
    today_demands = (
        db.query(DemandRecord.delhi_mw, DemandRecord.timestamp)
        .filter(DemandRecord.timestamp >= today_start)
        .all()
    )

    today_peak = None
    today_peak_time = None
    if today_demands:
        max_row = max(today_demands, key=lambda r: r.delhi_mw or 0)
        today_peak = max_row.delhi_mw
        today_peak_time = str(max_row.timestamp.time())[:5]

    # Yesterday's average for comparison
    yesterday_start = datetime.combine(today - timedelta(days=1), datetime.min.time())
    yesterday_end = datetime.combine(today, datetime.min.time())
    yesterday_avg = db.query(func.avg(DemandRecord.delhi_mw)).filter(
        DemandRecord.timestamp >= yesterday_start,
        DemandRecord.timestamp < yesterday_end,
    ).scalar()

    today_avg = np.mean([d.delhi_mw for d in today_demands]) if today_demands else None
    vs_pct = None
    if today_avg and yesterday_avg:
        vs_pct = round((today_avg - yesterday_avg) / yesterday_avg * 100, 1)

    weather_dict = {}
    if latest_weather:
        weather_dict = {
            "temperature": latest_weather.temperature_2m,
            "humidity": latest_weather.relative_humidity_2m,
            "dew_point": latest_weather.dew_point_2m,
            "wind_speed": latest_weather.wind_speed_10m,
        }

    # 1-hour forecast using the loaded hourly model
    forecast_1h = None
    forecast_1h_lo = None
    forecast_1h_hi = None
    try:
        from src.api.model_registry import get_model
        from src.forecasting.future import forecast_future

        model = get_model("hourly")
        if model and latest:
            # Predict the next hour
            from datetime import datetime as dt_cls
            next_hour = (latest.timestamp + timedelta(hours=1)).replace(minute=0, second=0)
            result = forecast_future("hourly", next_hour.date(), model, db)
            if result and result["predicted_mw"]:
                # Find the prediction closest to next_hour
                target_hour = next_hour.hour
                for i, ts_str in enumerate(result["timestamps"]):
                    ts = datetime.fromisoformat(ts_str)
                    if ts.hour == target_hour:
                        forecast_1h = round(result["predicted_mw"][i], 1)
                        forecast_1h_lo = round(result["lower_bound_mw"][i], 1)
                        forecast_1h_hi = round(result["upper_bound_mw"][i], 1)
                        break
                if forecast_1h is None and result["predicted_mw"]:
                    forecast_1h = round(result["predicted_mw"][0], 1)
                    forecast_1h_lo = round(result["lower_bound_mw"][0], 1)
                    forecast_1h_hi = round(result["upper_bound_mw"][0], 1)
    except Exception as e:
        logger.warning(f"1h forecast failed: {e}")

    return LiveDashboardResponse(
        current_demand_mw=round(latest.delhi_mw, 1) if latest else None,
        timestamp=str(latest.timestamp) if latest else None,
        forecast_1h_mw=forecast_1h,
        forecast_1h_lower=forecast_1h_lo,
        forecast_1h_upper=forecast_1h_hi,
        weather=weather_dict,
        today_peak_mw=round(today_peak, 1) if today_peak else None,
        today_peak_time=today_peak_time,
        vs_yesterday_pct=vs_pct,
    )


@router.get("/historical")
def get_historical(
    days: int = Query(7, ge=1, le=365),
    resolution: str = Query("hourly"),
    db: Session = Depends(get_db),
):
    """Get historical demand and weather data for charts."""
    end = date.today()
    start = end - timedelta(days=days)

    demand = load_demand(db, resolution, start, end)
    weather = load_weather(db, start, end)

    if demand.empty:
        return {"timestamps": [], "demand_mw": [], "temperature": [], "humidity": []}

    # Align weather to demand timestamps
    if not weather.empty:
        weather = weather.reindex(demand.index, method="nearest", tolerance=pd.Timedelta("2h"))

    result = {
        "timestamps": [str(t) for t in demand.index],
        "demand_mw": [round(float(v), 1) if not np.isnan(v) else None for v in demand["delhi_mw"]],
        "temperature": [],
        "humidity": [],
    }

    if not weather.empty and "temperature_2m" in weather.columns:
        result["temperature"] = [
            round(float(v), 1) if not np.isnan(v) else None
            for v in weather["temperature_2m"].reindex(demand.index, method="nearest").fillna(0)
        ]
    if not weather.empty and "relative_humidity_2m" in weather.columns:
        result["humidity"] = [
            round(float(v), 1) if not np.isnan(v) else None
            for v in weather["relative_humidity_2m"].reindex(demand.index, method="nearest").fillna(0)
        ]

    return result


@router.get("/stats/summary", response_model=SummaryStatsResponse)
def get_stats_summary(db: Session = Depends(get_db)):
    """Get summary KPI stats for the dashboard."""
    today = date.today()
    yesterday = today - timedelta(days=1)

    # Today's stats
    today_data = load_demand(db, "hourly", today, today)
    yesterday_data = load_demand(db, "hourly", yesterday, yesterday)

    def calc_stats(df):
        if df.empty:
            return {"peak": None, "avg": None, "min": None, "max": None}
        vals = df["delhi_mw"]
        return {
            "peak": round(float(vals.max()), 1),
            "avg": round(float(vals.mean()), 1),
            "min": round(float(vals.min()), 1),
            "max": round(float(vals.max()), 1),
        }

    # Week averages
    week_start = today - timedelta(days=7)
    last_week_start = today - timedelta(days=14)
    this_week = load_demand(db, "hourly", week_start, today)
    last_week = load_demand(db, "hourly", last_week_start, week_start)

    # Current season
    month = today.month
    season_map = {11: "Winter", 12: "Winter", 1: "Winter", 2: "Winter",
                  3: "Spring", 4: "Spring", 5: "Summer", 6: "Summer",
                  7: "Monsoon", 8: "Monsoon", 9: "Monsoon", 10: "Autumn"}
    season = season_map.get(month, "Unknown")

    # Trend
    trend = "stable"
    tw_avg = this_week["delhi_mw"].mean() if not this_week.empty else None
    lw_avg = last_week["delhi_mw"].mean() if not last_week.empty else None
    if tw_avg and lw_avg:
        pct = (tw_avg - lw_avg) / lw_avg * 100
        trend = "rising" if pct > 2 else "falling" if pct < -2 else "stable"

    return SummaryStatsResponse(
        today=calc_stats(today_data),
        yesterday=calc_stats(yesterday_data),
        this_week_avg=round(float(tw_avg), 1) if tw_avg else None,
        last_week_avg=round(float(lw_avg), 1) if lw_avg else None,
        season=season,
        demand_trend=trend,
    )


@router.get("/heatmap", response_model=HeatmapResponse)
def get_heatmap(
    days: int = Query(30, ge=7, le=90),
    db: Session = Depends(get_db),
):
    """Get hour x day-of-week demand heatmap."""
    end = date.today()
    start = end - timedelta(days=days)
    df = load_demand(db, "hourly", start, end)

    if df.empty:
        return HeatmapResponse(hours=list(range(24)), days=[], values=[])

    df["hour"] = df.index.hour
    df["dow"] = df.index.dayofweek

    days_names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    pivot = df.pivot_table(values="delhi_mw", index="dow", columns="hour", aggfunc="mean")
    pivot = pivot.reindex(range(7)).fillna(0)

    return HeatmapResponse(
        hours=list(range(24)),
        days=days_names,
        values=[[round(float(v), 1) for v in row] for row in pivot.values.tolist()],
    )


@router.get("/model-performance")
def get_model_performance(db: Session = Depends(get_db)):
    """Get all model performance data - from model files + prediction log."""
    import json
    from pathlib import Path

    available = get_available_models()

    # Read actual model metadata from disk
    all_models = []
    models_root = Path("models")
    if models_root.exists():
        for res_dir in models_root.iterdir():
            if not res_dir.is_dir():
                continue
            for model_dir in res_dir.iterdir():
                meta_file = model_dir / "meta.json"
                if meta_file.exists():
                    with open(meta_file) as f:
                        meta = json.load(f)
                    # Calculate size
                    size_mb = sum(ff.stat().st_size for ff in model_dir.rglob("*")) / (1024 * 1024)
                    all_models.append({
                        "name": meta.get("name", model_dir.name),
                        "resolution": meta.get("resolution", res_dir.name),
                        "features": len(meta.get("feature_names", [])),
                        "params": {k: v for k, v in meta.get("params", {}).items() if k in ["num_leaves", "learning_rate", "n_estimators", "max_depth"]},
                        "size_mb": round(size_mb, 1),
                        "path": str(model_dir),
                        "is_loaded": f"{res_dir.name}_{model_dir.name}" in available,
                    })

    # Get rolling MAPE from prediction log (last 30 days)
    cutoff = date.today() - timedelta(days=30)
    logs = (
        db.query(PredictionLog)
        .filter(PredictionLog.mape_pct.isnot(None), PredictionLog.target_date >= cutoff)
        .order_by(PredictionLog.target_date)
        .all()
    )

    rolling_mape = None
    tracked_days = 0
    if logs:
        mapes = [l.mape_pct for l in logs if l.mape_pct is not None]
        rolling_mape = round(sum(mapes) / len(mapes), 2) if mapes else None
        tracked_days = len(logs)

    return {
        "champion": {
            "name": "xgboost" if "hourly_xgboost" in available else "lightgbm",
            "hourly_mape": rolling_mape,
            "tracked_days": tracked_days,
        },
        "models_available": list(available.keys()),
        "all_models": all_models,
    }


@router.get("/prediction-history")
def get_prediction_history(
    days: int = Query(30, ge=7, le=365),
    db: Session = Depends(get_db),
):
    """Get prediction vs actual history for the accuracy dashboard."""
    cutoff = date.today() - timedelta(days=days)
    logs = (
        db.query(PredictionLog)
        .filter(PredictionLog.target_date >= cutoff)
        .order_by(PredictionLog.target_date)
        .all()
    )

    return {
        "entries": [
            {
                "date": str(l.target_date),
                "model": l.model_name,
                "predicted_peak": l.predicted_peak_mw,
                "predicted_avg": l.predicted_avg_mw,
                "actual_peak": l.actual_peak_mw,
                "actual_avg": l.actual_avg_mw,
                "peak_error": l.peak_error_mw,
                "mape": l.mape_pct,
                "mae": l.mae_mw,
                "peak_hour_predicted": l.peak_hour_predicted,
                "peak_hour_actual": l.peak_hour_actual,
                "temperature": l.weather_temp_avg,
                "is_holiday": l.is_holiday,
                "notes": l.notes,
            }
            for l in logs
        ],
        "summary": {
            "total_days": len(logs),
            "days_with_actuals": sum(1 for l in logs if l.actual_peak_mw is not None),
            "avg_mape": round(np.mean([l.mape_pct for l in logs if l.mape_pct]), 2) if any(l.mape_pct for l in logs) else None,
            "avg_mae": round(np.mean([l.mae_mw for l in logs if l.mae_mw]), 1) if any(l.mae_mw for l in logs) else None,
            "worst_day": max(
                [(str(l.target_date), l.mape_pct) for l in logs if l.mape_pct],
                key=lambda x: x[1], default=None
            ),
            "best_day": min(
                [(str(l.target_date), l.mape_pct) for l in logs if l.mape_pct],
                key=lambda x: x[1], default=None
            ),
        },
    }


@router.get("/accuracy-trend")
def get_accuracy_trend(
    days: int = Query(90, ge=7, le=365),
    db: Session = Depends(get_db),
):
    """Get rolling MAPE trend over time for drift detection chart."""
    cutoff = date.today() - timedelta(days=days)
    logs = (
        db.query(PredictionLog)
        .filter(PredictionLog.mape_pct.isnot(None), PredictionLog.target_date >= cutoff)
        .order_by(PredictionLog.target_date)
        .all()
    )

    if not logs:
        return {"dates": [], "daily_mape": [], "rolling_7d_mape": [], "rolling_30d_mape": [], "drift_status": "stable", "threshold": 5.0}

    dates = [str(l.target_date) for l in logs]
    mapes = [l.mape_pct for l in logs]

    # Compute rolling averages
    rolling_7 = []
    rolling_30 = []
    for i in range(len(mapes)):
        w7 = mapes[max(0, i - 6):i + 1]
        w30 = mapes[max(0, i - 29):i + 1]
        rolling_7.append(round(sum(w7) / len(w7), 2))
        rolling_30.append(round(sum(w30) / len(w30), 2))

    threshold = 5.0  # MAPE %% alert threshold

    # Drift detection fires on EITHER a rising smoothed trend OR an absolute
    # breach. The relative-trend check alone is blind to two real failures:
    # a model that is *stably* bad (error never rises, just stays high) and a
    # single catastrophic day that the 7-day window smooths below the trigger.
    # The absolute check closes both gaps — a corrupt model once logged an 86%%
    # day while this endpoint still reported "stable".
    drift_status = "stable"

    # (1) relative trend — error accelerating week-over-week
    if len(rolling_7) >= 14:
        recent = np.mean(rolling_7[-7:])
        earlier = np.mean(rolling_7[-14:-7])
        if recent > earlier * 1.3:
            drift_status = "warning"
        if recent > earlier * 1.5:
            drift_status = "drift_detected"

    # (2) absolute breach — the latest smoothed error, or a single day, is over
    #     threshold regardless of trend. Escalates but never de-escalates.
    recent_rolling = rolling_7[-1] if rolling_7 else 0.0
    latest_daily = mapes[-1] if mapes else 0.0
    if recent_rolling > threshold or latest_daily > 2 * threshold:
        if drift_status == "stable":
            drift_status = "warning"
    if recent_rolling > 1.5 * threshold or latest_daily > 3 * threshold:
        drift_status = "drift_detected"

    return {
        "dates": dates,
        "daily_mape": [round(m, 2) for m in mapes],
        "rolling_7d_mape": rolling_7,
        "rolling_30d_mape": rolling_30,
        "drift_status": drift_status,
        "threshold": threshold,
    }


@router.get("/stats/seasonal")
def get_seasonal_stats(db: Session = Depends(get_db)):
    """Get demand statistics grouped by Delhi season.

    Queries demand_5min, resamples to daily, then groups by season:
      Winter (Nov-Feb), Spring (Mar-Apr), Summer (May-Jun),
      Monsoon (Jul-Sep), Autumn (Oct).
    """
    # Pull all demand data from DB
    rows = (
        db.query(DemandRecord.timestamp, DemandRecord.delhi_mw)
        .order_by(DemandRecord.timestamp)
        .all()
    )

    if not rows:
        return {"seasons": []}

    df = pd.DataFrame(rows, columns=["timestamp", "delhi_mw"])
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    df = df.set_index("timestamp")

    # Resample to daily (mean demand per day)
    daily = df["delhi_mw"].resample("D").mean().dropna()

    if daily.empty:
        return {"seasons": []}

    # Classify each day into a Delhi season
    seasons = classify_delhi_season(daily.index)

    results = []
    for season_name in ["Winter", "Spring", "Summer", "Monsoon", "Autumn"]:
        mask = seasons == season_name
        if mask.sum() == 0:
            continue
        vals = daily[mask]
        std = float(vals.std())  # NaN when a season has a single day
        results.append({
            "season": season_name,
            "min_mw": round(float(vals.min()), 1),
            "max_mw": round(float(vals.max()), 1),
            "avg_mw": round(float(vals.mean()), 1),
            "std_mw": None if pd.isna(std) else round(std, 1),
            "days": int(mask.sum()),
        })

    return {"seasons": results}


@router.get("/anomalies")
def get_anomalies(
    days: int = Query(7, ge=1, le=365),
    db: Session = Depends(get_db),
):
    """Return prediction log entries where MAPE > 3.0% (anomalies).

    Queries the prediction_log table for recent entries that exceed the
    3.0% MAPE threshold, indicating unexpected forecast deviations.
    """
    cutoff = date.today() - timedelta(days=days)
    logs = (
        db.query(PredictionLog)
        .filter(
            PredictionLog.mape_pct.isnot(None),
            PredictionLog.mape_pct > 3.0,
            PredictionLog.target_date >= cutoff,
        )
        .order_by(PredictionLog.target_date.desc())
        .all()
    )

    anomalies = [
        {
            "date": str(l.target_date),
            "predicted_peak": l.predicted_peak_mw,
            "actual_peak": l.actual_peak_mw,
            "mape": l.mape_pct,
            "notes": l.notes,
        }
        for l in logs
    ]

    return {
        "anomalies": anomalies,
        "total": len(anomalies),
        "threshold_pct": 3.0,
        "days_queried": days,
    }


@router.get("/error-by-hour")
def get_error_by_hour(
    days: int = Query(30, ge=7, le=365),
    db: Session = Depends(get_db),
):
    """Get demand variability broken down by hour of day.

    Shows which hours have the highest prediction difficulty
    by comparing each hour's demand with 24h-ago demand (lag_24 baseline).
    """
    cutoff = date.today() - timedelta(days=days)
    hourly = load_demand(db, "hourly", cutoff, date.today())

    if hourly.empty:
        return {"hours": list(range(24)), "avg_demand": [], "std_demand": [], "avg_error": [], "avg_pct_error": []}

    hourly["hour"] = hourly.index.hour
    hourly["lag_24"] = hourly["delhi_mw"].shift(24)
    hourly["error"] = (hourly["delhi_mw"] - hourly["lag_24"]).abs()
    hourly["pct_error"] = hourly["error"] / hourly["delhi_mw"].clip(lower=1) * 100
    hourly = hourly.dropna(subset=["lag_24"])

    by_hour = hourly.groupby("hour").agg(
        avg_demand=("delhi_mw", "mean"),
        std_demand=("delhi_mw", "std"),
        avg_error=("error", "mean"),
        avg_pct_error=("pct_error", "mean"),
    ).reset_index()

    # std() is NaN for any hour with a single sample (common when the window is
    # sparse); NaN is not JSON-serializable, so coerce every stat to null.
    def _clean(series, nd):
        return [None if pd.isna(v) else round(float(v), nd) for v in series]

    return {
        "hours": by_hour["hour"].tolist(),
        "avg_demand": _clean(by_hour["avg_demand"], 1),
        "std_demand": _clean(by_hour["std_demand"], 1),
        "avg_error": _clean(by_hour["avg_error"], 1),
        "avg_pct_error": _clean(by_hour["avg_pct_error"], 2),
    }


@router.get("/weather-accuracy")
def get_weather_accuracy(
    days: int = Query(30, ge=7, le=365),
    db: Session = Depends(get_db),
):
    """Get weather forecast vs actual accuracy for the last N days."""
    cutoff = date.today() - timedelta(days=days)
    logs = (
        db.query(WeatherForecastLog)
        .filter(WeatherForecastLog.target_date >= cutoff)
        .order_by(WeatherForecastLog.target_date)
        .all()
    )

    if not logs:
        return {"entries": [], "avg_temp_error": None, "avg_humidity_error": None}

    entries = [
        {
            "date": str(l.target_date),
            "forecast_temp": l.forecast_temp,
            "actual_temp": l.actual_temp,
            "temp_error": l.temp_error,
            "forecast_humidity": l.forecast_humidity,
            "actual_humidity": l.actual_humidity,
            "humidity_error": l.humidity_error,
        }
        for l in logs
    ]

    temp_errors = [l.temp_error for l in logs if l.temp_error is not None]
    hum_errors = [l.humidity_error for l in logs if l.humidity_error is not None]

    return {
        "entries": entries,
        "avg_temp_error": round(np.mean([abs(e) for e in temp_errors]), 2) if temp_errors else None,
        "avg_humidity_error": round(np.mean([abs(e) for e in hum_errors]), 2) if hum_errors else None,
        "days_tracked": len(entries),
    }


@router.get("/hourly-accuracy")
def get_hourly_accuracy(
    days: int = Query(30, ge=1, le=365),
    db: Session = Depends(get_db),
):
    """Per-hour prediction vs actual log for the org evaluation dashboard.

    Returns three slices off `prediction_log_hourly`:
      - `entries`: every (date, hour) row with prediction + actual + error
      - `by_hour`: rolled-up MAPE/MAE for each hour-of-day (0-23) — surfaces
        which times of day the model struggles most
      - `summary`: overall stats over the window
    """
    cutoff = date.today() - timedelta(days=days)
    rows = (
        db.query(PredictionLogHourly)
        .filter(PredictionLogHourly.target_date >= cutoff)
        .order_by(PredictionLogHourly.target_date, PredictionLogHourly.target_hour)
        .all()
    )

    if not rows:
        return {"entries": [], "by_hour": [], "summary": {}}

    entries = [
        {
            "date": str(r.target_date),
            "hour": r.target_hour,
            "predicted_mw": r.predicted_mw,
            "predicted_lower_mw": r.predicted_lower_mw,
            "predicted_upper_mw": r.predicted_upper_mw,
            "actual_mw": r.actual_mw,
            "abs_error_mw": r.abs_error_mw,
            "pct_error": r.pct_error,
            "in_interval": r.in_interval,
            "is_holiday": r.is_holiday,
        }
        for r in rows
    ]

    # roll up by hour-of-day for rows with actuals
    with_actuals = [r for r in rows if r.actual_mw is not None]
    by_hour = []
    if with_actuals:
        for h in range(24):
            hr_rows = [r for r in with_actuals if r.target_hour == h]
            if not hr_rows:
                continue
            mapes = [abs(r.pct_error) for r in hr_rows if r.pct_error is not None]
            maes = [r.abs_error_mw for r in hr_rows if r.abs_error_mw is not None]
            covered = [1 for r in hr_rows if r.in_interval] if any(r.in_interval is not None for r in hr_rows) else []
            by_hour.append({
                "hour": h,
                "mape_pct": round(float(np.mean(mapes)), 2) if mapes else None,
                "mae_mw": round(float(np.mean(maes)), 2) if maes else None,
                "interval_coverage_pct": round(len(covered) / len(hr_rows) * 100, 1) if hr_rows else None,
                "samples": len(hr_rows),
            })

    summary = {
        "rows_total": len(rows),
        "rows_with_actuals": len(with_actuals),
        "days_covered": len(set(r.target_date for r in rows)),
        "overall_mape_pct": (
            round(float(np.mean([abs(r.pct_error) for r in with_actuals if r.pct_error is not None])), 2)
            if with_actuals else None
        ),
        "overall_mae_mw": (
            round(float(np.mean([r.abs_error_mw for r in with_actuals if r.abs_error_mw is not None])), 2)
            if with_actuals else None
        ),
    }

    return {"entries": entries, "by_hour": by_hour, "summary": summary}
