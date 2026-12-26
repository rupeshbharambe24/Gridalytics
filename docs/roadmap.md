# Gridalytics Roadmap — forecasting India, state by state

**Goal:** demand forecasting for every Indian state/UT grid, on one pipeline. We started with the
Delhi grid, generalised the pipeline to any state, and now onboard states as their data comes online.

Status legend: ✅ done · 🔄 in progress · ⬜ planned. Current `main` reflects everything marked ✅/🔄.

---

## Where we are today

- **36 states/UTs mapped** in one registry (`src/data/scrapers/states.py`) — region, DISCOMs, data
  source, scraper, tier.
- **33 states and territories forecast:** the daily peak for the week ahead, tested against copying the latest
  day (3.74% against 5.76% for tomorrow). Delhi, Karnataka, Bihar, Himachal
  Pradesh and All-India also hour by hour. See [state_models.md](state_models.md).
- **State-wise API + dashboard** (`/api/v1/states`, `/states` page).

| | Count | Detail |
|--|--:|--|
| States/UTs mapped | 36 | full registry |
| With a forecast | 33 | all but Ladakh, Lakshadweep and Andaman & Nicobar, which have no figures |
| Hour by hour | 4 | Delhi, Karnataka, Bihar, Himachal Pradesh (and All-India) |
| Own feed collected | 9 | Delhi, Bihar, Punjab, Uttar Pradesh, Karnataka, Chhattisgarh, Gujarat, Maharashtra, Himachal Pradesh |
| DISCOM-level capable | 3 | Delhi, Bihar, Karnataka |

---

## Phases

### ✅ Phase 0 — Foundation (Delhi)
Multi-resolution forecasting (5-min / hourly / daily), champion/challenger walk-forward CV, FastAPI
backend, Next.js dashboard, automated collection. Leak-free features + honest persistence baselines.

### ✅ Phase 1 — Multi-state framework
- `states.py` registry of all 36 states/UTs.
- Per-state scrapers (`state_sldc.py`) + Grid-India PSP fallback (`state_fallback.py`).
- Long-format storage (`state_demand`, `state_demand_discom`, `state_psp_daily`) + Alembic migrations.
- Collector CLI (`scripts/collect_states.py`).
- States API + `/states` dashboard with per-state analysis.

### ✅ Phases 2–4 — Every state forecast (December 2026)
- Grid-India's daily report is read from the file itself every night, for all 33 states it covers.
- One model for every state's daily peak, served for the week ahead.
- Hourly models for the states that publish complete days.

### ⬜ Phase 5 — Depth & fidelity
- More DISCOM-level states where the source allows; deeper historical backfills.
- Higher resolution where a state exposes it (sub-hourly beyond Delhi/Bihar).
- Hourly models for Punjab, Uttar Pradesh, Gujarat, Chhattisgarh and Maharashtra once their live readings
  cover enough complete days. The collector has to run around the clock for that.
- Intraday event/festival shapes; per-state weather at the right load centre.

---

## How to add an hourly state

1. Write its scraper in `src/data/scrapers/state_sldc.py` and add it to `STATE_SCRAPERS`, or to
   `HISTORY_SCRAPERS` if it publishes complete past days.
2. Collect some history: `python scripts/collect_states.py --states <code> --start 2024-01-01`.
3. Add it to `STATES` in `scripts/train_state_hourly.py` and run `python scripts/train_state_hourly.py <code>`.
   The model is saved to `models/states/<code>/hourly/` only if it beats copying the latest day.

The daily peak needs nothing: every state in Grid-India's report is included.

Full per-state source map and scrape methods: **[state_grid_data_sources.md](state_grid_data_sources.md)**.
