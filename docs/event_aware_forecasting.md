# Event-Aware Forecasting — Design & Plan

**Status:** proposal / in progress
**Owner:** Rupesh Bharambe
**Scope:** two complementary features that make Gridalytics forecasts react to real-world events
(festivals, holidays, and ad-hoc happenings), grounded in historically-measured demand impact.

- **Idea 1 — Counterfactual Event-Effect Layer** (learns *how much* each event moves demand)
- **Idea 2 — LLM Event-Detection Agent** (detects *which* events are coming, including novel ones)

They compose: Idea 2 finds the events, Idea 1 supplies the numbers. Neither the LLM nor the event
flag ever touches a prediction directly — they only set **features** the existing models consume.

---

## 0. Context — what the system already does

- **Champion/challenger retraining** (`src/training/train.py`): each retrain runs walk-forward CV
  for LightGBM vs XGBoost, logs to MLflow, picks the champion by lowest mean CV MAPE.
- **Event/holiday features already exist** (`src/features/calendar.py`): `is_holiday`,
  `is_national_holiday`, `is_festival`, `is_ipl_season`, `days_to/since_holiday`,
  `is_pre/post_holiday`, plus AQI flags — all read from the `holidays` table (`HolidayRecord`).
- **Holiday source** (`src/data/scrapers/holidays.py`): `holidays` lib for national holidays +
  **hardcoded `FESTIVALS_BY_YEAR` / `IPL_SEASONS` dicts that stop at 2026** → the system goes
  blind to festivals after 2026.
- **Residual store exists** (`src/forecasting/tracker.py`): `prediction_log` (daily) and
  `prediction_log_hourly` (per-hour predicted vs actual) tables.
- **What-if already works**: `forecast_future(..., overrides=...)` can force `temperature`,
  `humidity`, `is_holiday`, `aqi`.

**Takeaway:** we already have both halves needed — a baseline forecaster and a residual/actuals
store. These two ideas are extensions, not a rebuild.

---

## 1. Data reality (measured, not assumed)

Source DB: `data/edfs.db` (local SQLite; `.env` → `DATABASE_URL=sqlite:///./data/edfs.db`).

| Table | What | Period | Coverage |
|---|---|---|---|
| `demand_5min` | SCADA load, Delhi + 5 DISCOMs, 5-min | 2021-01-01 → 2026-10-03 | **sparse — only ~905 distinct days** |
| `weather_hourly` | Open-Meteo, 7 vars, hourly | 2021-01-01 → 2026-10-10 | ~complete |
| `psp_daily` | Grid-India daily peak/energy | **2015-01-01 → 2024-11-20** | **continuous (~10 yrs)** |
| `aqi_daily` | Open-Meteo AQI | 2025-03-30 → 2026-10-03 | daily |
| `holidays` | calendar/festivals | 2015 → 2027 | reference |

**Critical finding for event modeling:** the 5-minute demand is too sparse to learn event effects.
Of 114 festival/holiday dates in the 5-min range, only **24 are usable** (70 have *zero* 5-min data,
most of the rest have n=1). That tiny sample is actively misleading — e.g. Gandhi Jayanti measures
**−23%** on the 5-min scraps but **+1.9%** on the 10-year daily series. So:

> **Learn event-effect magnitudes on `psp_daily` (10 years, complete), not on `demand_5min`.**

### Measured daily effects (psp_daily 2015–2024, same-DOW non-holiday baseline)

| Event | Avg effect | Years | Note |
|---|---|---|---|
| Diwali | **−13.6%** (±8.6) | 10 | biggest, consistent |
| Good Friday | −12.1% | 8 | |
| Milad-un-Nabi | −6.4% | 10 | |
| Dussehra | −4.5% | 10 | |
| Independence Day | −2.9% | 9 | |
| Republic Day | −2.1% | 10 | |
| Maha Shivaratri | +0.4% | 10 | ~neutral |
| Gandhi Jayanti | +1.9% | 10 | ~neutral (5-min said −23% — artifact) |
| Christmas | +3.1% | 7 | |
| Id-ul-Fitr | **+7.1%** | 8 | demand *up* |

The ±std (6–11%) is large relative to the mean → year-to-year variance is real (weather, which
weekday it lands on). This drives three methodology requirements below.

---

## 2. Idea 1 — Counterfactual Event-Effect Layer

### 2.1 What we want
A learned table of **event effects**: for each event (and each event *tier*), how much demand
deviates from the "normal" counterfactual — overall and, later, by hour-of-day shape. The models
then get this as a feature (`expected_event_effect_pct`) and/or a post-hoc correction, so forecasts
bend correctly on Diwali, Holi, Eid, etc. instead of predicting a normal day.

### 2.2 Why
Events are among the largest, most predictable demand deviations (Diwali ≈ −14%). Capturing them
directly lifts accuracy on exactly the days operators care about most, and turns the vague
"self-learning" claim into a concrete mechanism.

### 2.3 How it works
1. **Counterfactual baseline** = expected demand under "normal" conditions. Two ways:
   - cheap/empirical: same-day-of-week, non-holiday days within ±N weeks (what we used above);
   - model-based: run the champion with event flags off (`overrides={"is_holiday":0, ...}`).
2. **Effect = (actual − counterfactual) / counterfactual**, per event occurrence.
3. **Aggregate → learned effect table** per event, with mean, std, n, and a shrunk estimate.
4. **Feed back** into the pipeline as:
   - a numeric feature `expected_event_effect_pct` (both `FeaturePipeline.build()` and
     `future._build_row()`), and/or
   - an optional **correction layer** on top of the base forecast.
5. **Hourly shape (phase 2):** once 5-min/hourly coverage is backfilled, learn the *intraday* shape
   of each event (e.g. Diwali evening peak behaves differently from daytime), not just a daily scalar.

### 2.4 Methodology — the non-negotiables
- **Causality / no leakage.** Effects must be estimated from data *before* each prediction point
  (expanding window). In walk-forward CV: learn on folds `1..k-1`, apply to fold `k`. Otherwise the
  reported MAPE is fiction. API: `estimate_effects(as_of=<date>)`.
- **Covariate adjustment.** Control for temperature and weekday so we isolate the *event* effect,
  not confounded weather. (First version controls via the same-DOW ±21-day baseline; next version
  regresses out temperature.)
- **Pooling + shrinkage.** Per-event n is small (≤10). Group events into **tiers**
  (major-national / major-festival / minor-festival / sporting) and shrink each event's estimate
  toward its tier mean: `shrunk = tier_mean + n/(n+k)·(event_mean − tier_mean)`. A once-seen or
  novel event falls back to its tier.
- **Multi-day windows.** Many events shift neighbouring days (Diwali −1/0/+1). Model a small window,
  not just the day. (NeuralProphet, already in the zoo, does this natively and is a useful
  cross-check.)

### 2.5 Where it plugs into the codebase
- **New:** `src/forecasting/event_effects.py` — estimator + learned-table API (`get_effect`).
- **Feature hook:** add `expected_event_effect_pct` in `src/features/calendar.py` (training) and in
  `src/forecasting/future.py::_build_row` (inference).
- **Optional challenger:** a correction-layer variant so `train.py`'s champion/challenger decides on
  CV MAPE whether the event layer helps before it ships.
- **Storage (phase 2):** persist the learned table (new `event_effects` table) and the hourly
  residual vectors (extend `prediction_log_hourly` usage).

### 2.6 Risks
- Leakage inflating accuracy (mitigated by causal estimation).
- Small samples / overfitting single festivals (mitigated by tiers + shrinkage).
- Confounding with weather (mitigated by covariate-adjusted baseline).
- 5-min sparsity blocks hourly shapes until backfill (phase 2 dependency).

### 2.7 Phases
- **Phase 1 — DONE.** Daily event-effect estimator on `psp_daily` — covariate-adjusted, tiered,
  shrunk, causal. `src/forecasting/event_effects.py`; run it to print the fitted table.
- **Phase 1.5 — DONE (wiring).** `expected_event_effect_pct` is now produced by the feature
  pipeline (training) and the future engine (inference). What's left is to *run* the A/B.
  - **Training** (`src/features/calendar.py::add_event_effect_feature`, called from
    `FeaturePipeline.build`): per-date signed effect, estimated **causally** via
    `causal_effect_feature` (expanding window — a row never sees its own/any future year), 0 on
    non-event days. Fails safe to 0.
    Toggle with `FeaturePipeline(resolution, session, include_event_effect=False)`.
  - **Inference** (`src/forecasting/future.py::_event_effect_for_date` → `_build_row`): full-sample
    learned table (causal for a future date); `is_holiday=0` override zeroes it for clean what-ifs.
    Only computed when the model's `feature_names` include the column → no cost for old models.
  - **How to A/B:** `python3 scripts/ab_event_effect.py [daily|hourly|5min ...]` (default `daily`).
    Builds features once, then compares walk-forward CV with the model seeing the column vs not —
    identical folds, only that one feature differs. Reports overall CV MAPE (the champion metric),
    MAPE on **event days** specifically, and where the feature ranks in importance.

  - **Measured result (2026-10, real `edfs.db`):** feature is **neutral in CV** at both resolutions.
    daily: mean CV MAPE 1.29%→1.29% (Δ+0.00), event-day 0.99%→0.96% (Δ−0.03), importance #64/100.
    hourly: 0.43%→0.43%, event-day 0.42%→0.42%, importance #70/94.
  - **Why neutral — and why CV MAPE is the WRONG gate here:** `walk_forward_cv` scores
    **one-step-ahead with the true lag columns present**. At hourly the validation row already has
    the actual `lag_1`/`lag_24`, which encode the event itself → no exogenous feature can add
    anything. At daily the existing binary `is_festival`/`is_holiday` flags already let the trees
    drop demand, and a daily average has no intraday shape for the magnitude to refine. So this CV
    cannot reward the feature by construction.
  - **The decisive test still to run — recursive day-ahead backtest.** Production forecasting
    (`forecast_future`) is recursive and deliberately does *not* use yesterday's actual as `lag_1`
    for future steps; it leans on `lag_24`/`lag_168` (normal days) + calendar features. On Diwali
    those lags are blind to the dip, so a **signed** `expected_event_effect_pct` (Diwali −10% vs
    Eid +3%) can carry what `is_festival` cannot. Build a backtest: train LGB with/without the
    feature, run `forecast_future` over past festival dates, compare MAPE vs actuals on event days.
    That measures the path CV ignores. **This, not CV MAPE, is the ship/no-ship gate.**

  - **Bug caught during A/B (fixed):** the first run showed 0 event-days in validation because the
    training feature only emitted values for dates present in `psp_daily` (ends 2024-11), while CV
    folds sit in 2024-11→2026. `causal_effect_feature` now assigns the prior-year estimate to
    *every* event occurrence (incl. 2025–26 festivals), so recent event days carry the learned
    magnitude. Without this fix the A/B was silently blind.
- **Phase 2:** backfill 5-min demand around event dates from SLDC; learn intraday event shapes.

---

## 3. Idea 2 — LLM Event-Detection Agent

### 3.1 What we want
A weekly agent that, before the forecast/retrain, fetches **upcoming events** in the forecast window
and writes them as structured rows the feature pipeline already consumes — so the model is prepared
for real-world happenings, not just the static calendar.

### 3.2 Why — and what's genuinely new
- Recurring national holidays: already handled by the `holidays` lib.
- Recurring festivals/IPL: handled, **but hardcoded through 2026** → maintenance liability.
- **The additive value:** (a) auto-maintain the festival calendar past 2026 (lunar dates shift
  yearly); (b) catch **ad-hoc, non-calendar events** no table has — a cricket final in Delhi, a big
  concert/rally, an IMD heatwave/cold-wave advisory, GRAP pollution curbs on industry, a strike.

### 3.3 How it works
1. Weekly (aligned to the Friday retrain, ≤16-day window to match Open-Meteo's forecast horizon),
   an LLM with web search pulls upcoming events.
2. It emits **structured, schema-validated JSON**:
   `{date, event_type, affects_demand, direction, est_magnitude, confidence, source_url}`.
3. Validated rows → `holidays`/a new `events` table → consumed by the **existing** feature pipeline.
4. **Magnitude is not invented by the LLM** — it comes from Idea 1's learned effect table (by
   mapping the detected event to its tier). The LLM only *detects/classifies*.

### 3.4 Guardrails (the rules that keep it grounded)
- **LLM sets features only, never predictions.** The models still forecast.
- **Magnitude from history, not the model.** LLM → event tier → learned effect.
- Require a `source_url`; enforce a confidence threshold; idempotent + cached.
- **Graceful fallback:** if the LLM errors or returns nothing, fall back to calendar features.
- Human-in-the-loop review for high-impact, low-confidence events.
- Log everything injected so the tracker can later measure error on event-flagged days (closes the loop).

### 3.5 Where it plugs in
- **New:** `src/data/scrapers/event_llm.py` — fetch → validate → upsert.
- **Wire into:** `src/data/scheduler.py` / `.github/workflows/scheduler.yml` (weekly job).
- **Consumes:** Idea 1's `event_effects.get_effect()` for magnitude.

### 3.6 Risks
- Hallucination (mitigated by structured output + schema + source + confidence + fallback).
- Cost/cadence (mitigated: weekly, small window — cheap).
- Novel events with no historical analogue (mitigated by tier fallback; flag low confidence).

---

## 4. Combined roadmap

| Phase | Deliverable | Needs new data? |
|---|---|---|
| **1** | Daily event-effect estimator (`event_effects.py`) + fitted table | No |
| 1.5 | `expected_event_effect_pct` feature + champion/challenger A/B | No |
| 2 | 5-min backfill around events → intraday event shapes | Yes (SLDC backfill) |
| 3 | LLM event-detection agent → feeds effects table | No (API/compute) |
| 4 | Close the loop: measure error on event-flagged days in the tracker | No |

**Build order rationale:** Phase 1 validates the whole premise on real data with zero new data and
becomes the magnitude source everything else depends on.

---

## 5. Open questions
- Baseline choice for production: empirical same-DOW vs model-counterfactual (start empirical).
- Event tiers: finalize the tier taxonomy and mapping.
- Where the learned table lives: in-code artifact vs `event_effects` DB table (lean DB for auditability).
- Backfill feasibility/cost of SLDC 5-min history around event dates (phase 2 gate).
