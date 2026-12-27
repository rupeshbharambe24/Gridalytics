<p align="center">
  <img src="https://img.shields.io/badge/Gridalytics-AI%20Grid%20Intelligence%20for%20India-blue?style=for-the-badge&logo=lightning&logoColor=white" alt="Gridalytics" />
</p>

<h1 align="center">Gridalytics</h1>
<p align="center">
  <strong>AI-Powered Demand Forecasting for India's Power Grid — state by state</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white" />
  <img src="https://img.shields.io/badge/Next.js-14-000000?style=flat-square&logo=next.js&logoColor=white" />
  <img src="https://img.shields.io/badge/FastAPI-0.110+-009688?style=flat-square&logo=fastapi&logoColor=white" />
  <img src="https://img.shields.io/badge/PyTorch-2.6-EE4C2C?style=flat-square&logo=pytorch&logoColor=white" />
  <img src="https://img.shields.io/badge/License-MIT-green?style=flat-square" />
</p>

<p align="center">
  Forecasts electricity demand for <strong>Indian states</strong> at <strong>5-minute</strong>, <strong>hourly</strong>,
  and <strong>daily</strong> resolutions — one pipeline that scales from a single state to the whole country.
  It began with the Delhi grid; it now maps all <strong>36 states &amp; UTs</strong> and adds them one by one.
</p>

<p align="center">
  <a href="https://rupeshbharambe24.github.io/Gridalytics/"><img src="https://img.shields.io/badge/▶%20Live-Pipeline%20Walkthrough-bd6a05?style=for-the-badge" alt="Live pipeline walkthrough" /></a>
</p>

<p align="center">
  <strong>Interactive walkthrough of the whole pipeline</strong> — sources → scrapers → storage → features →
  champion/challenger training → forecasts — with a clickable 36-state map:
  <a href="https://rupeshbharambe24.github.io/Gridalytics/">rupeshbharambe24.github.io/Gridalytics</a><br>
  <sub>(served from <code>docs/index.html</code> via GitHub Pages)</sub>
</p>

---

## State coverage

Every Indian state/UT is mapped in one registry ([`src/data/scrapers/states.py`](src/data/scrapers/states.py)):
its regional grid, DISCOMs, data source, and the scraper that handles it. Browse them on the **`/states`**
dashboard page or the [pipeline walkthrough](https://rupeshbharambe24.github.io/Gridalytics/).

**33 states and territories have a forecast** of their daily peak for the week ahead: Delhi from its own model,
the other 32 from one model trained on all of them. Average error for tomorrow, tested on 2026:

| | Model | Copying the latest day |
|:--|--:|--:|
| **All 32 states, daily peak** | **3.74%** | 5.76% |
| Maharashtra, daily peak | 2.62% | 3.88% |
| Uttar Pradesh, daily peak | 3.80% | 5.14% |
| Gujarat, daily peak | 3.24% | 5.24% |
| Tamil Nadu, daily peak | 2.84% | 6.25% |
| Rajasthan, daily peak | 3.18% | 4.15% |
| Karnataka, daily peak | 3.66% | 5.90% |
| All-India, hour by hour | 2.46% | 3.36% |
| Karnataka, hour by hour | 4.15% | 6.26% |
| Bihar, hour by hour | 4.74% | 6.09% |
| Himachal Pradesh, hour by hour | 3.59% | 6.47% |

It is better than copying in every one of them: **[docs/state_models.md](docs/state_models.md)**.

**Rollout across 36 states/UTs:**

| Tier | Count | States |
|:--|--:|:--|
| **Readings within the day** | 8 | Delhi, Bihar, Punjab, Uttar Pradesh, Karnataka, Chhattisgarh, Gujarat, Maharashtra (and Himachal Pradesh, nightly) |
| **Grid-India's daily report** | 28 | all others, except that it has no figures for Ladakh, Lakshadweep and Andaman & Nicobar |

DISCOM-level breakdown is available for **Delhi, Bihar, and Karnataka**; the rest are single-utility or
state-total. Full per-state inventory (sources, methods, how to scrape each): **[docs/state_grid_data_sources.md](docs/state_grid_data_sources.md)**.

---

## Performance — Delhi (reference state)

Forecasts of **tomorrow**, made at 23:00 the evening before and tested on 321 days of 2026 (4 January to
25 December). Each comes from a model trained only on earlier data, with the weather forecast available at
the time. The baseline copies the latest full day.

| Resolution | MAPE | Copying the latest day | Days better than copying |
|:--|--:|--:|--:|
| **Daily (peak)** | **2.95%** | 4.82% | 202 of 311 |
| **Hourly** | **3.22%** | 5.67% | 262 of 321 |
| **5-minute** | **3.33%** | 5.67% | 251 of 311 |

One hourly LightGBM model gives all three: the daily value is its peak and the 5-minute values a curve
through it. Its 90% range held 89.2% of the hours. The older models in `models/` predict only the next
5 minutes, hour or day; they are kept for comparison and not served. See
**[docs/day_ahead_model.md](docs/day_ahead_model.md)**.

> **Correction (Oct 2026).** Earlier Delhi headline figures (0.18% / 0.50% / 2.65%) were **inflated by a
> target leak**: the `diff` and rolling features were computed from the value being predicted, so the
> model effectively saw the answer during training. After fixing it (features now end at `t-1`) and
> repairing date-integrity issues in the data, the champions **still beat persistence at every
> resolution**, by a smaller, honest margin.
>
> Classical challengers (SARIMAX / ARIMA / NeuralProphet / BiLSTM) are weaker and kept for diversity —
> see [docs/classical_models.md](docs/classical_models.md).

---

## How it scales to any state

```
Per-state SLDC  ┐
Grid-India PSP  ┼─► scrapers (states.py registry) ─► state_demand / state_demand_discom ─┐
Open-Meteo wx   ┘                                                                        │
                                                                                         ▼
                         what was known the evening before  ─►  one model for all states   
                                                                                         │
                                                                                         ▼
                                           FastAPI /api/v1/states  ─►  /states dashboard
```

- **One registry, 36 states** — `states.py` classifies each state as *direct* / *fallback* / *deferred*.
- **Scrapers** — dedicated collectors for the states with their own feed (`src/data/scrapers/state_sldc.py`), a shared
  reader of Grid-India's daily report for all of them (`state_fallback.py`), plus Open-Meteo weather/AQI (any lat/long,
  so weather scales for free).
- **Long-format storage** — `state_demand` (+ `state_demand_discom`) holds any state; Delhi keeps its wide
  5-min table.
- **One model for all states** — `scripts/train_state_daily.py` replays a year of forecasts against copying the
  latest day, then trains on everything. `scripts/train_state_hourly.py` does the same for hourly states.
- **State-wise serving** — `/api/v1/states` exposes registry + live collection status + model metrics; the
  `/states` dashboard page renders the coverage map, per-state status, demand and analysis.

---

## What's New

- **Every state forecast** — one model gives the daily peak of 32 states for the week ahead, aware of each
  state's own holidays and weather. → [docs/state_models.md](docs/state_models.md)
- **Leak-free features** — `diff`/rolling target features now end at `t-1` (no train/serve skew); headline
  numbers re-measured honestly against persistence.
- **Event-aware forecasting layer** — learns each festival/holiday's measured demand impact from ~10 years of
  daily history, exposed as a leakage-free feature. → [docs/event_aware_forecasting.md](docs/event_aware_forecasting.md)
- **Classical + neural challengers** — SARIMAX/ARIMA on the full exogenous feature set, NeuralProphet wired as
  optional challengers. → [docs/classical_models.md](docs/classical_models.md)
- **Faster frontend** — shared stale-while-revalidate cache + downsampled series keep tab-switches and the
  state views instant. → [docs/frontend_performance.md](docs/frontend_performance.md)

---

## Features

<table>
<tr>
<td width="50%">

### Data Pipeline
- Per-state SLDC scrapers (Delhi 5-min SCADA; Bihar/Punjab/UP JSON; Karnataka/Chhattisgarh HTML)
- Grid-India daily PSP as the all-India fallback (every state)
- Weather + AQI from Open-Meteo (free, no key, any coordinates)
- Indian holidays + festivals (Diwali, Holi, Eid, IPL, etc.)
- Automated scheduler (per-state polls + nightly backfills)

### ML Models
- **7 model families** (LightGBM, XGBoost, BiLSTM, NeuralProphet, SARIMAX, ARIMA, Ensemble)
- Champion/challenger retraining — lowest walk-forward CV MAPE wins
- ~93 engineered features, leak-free (strictly causal)
- Walk-forward cross-validation + persistence baselines
- Recursive future forecasting (up to 90 days, Delhi)
- Prediction tracking (daily predicted vs actual)

</td>
<td width="50%">

### API
- **States**: registry, collection status, per-state demand + model metrics
- Forecast: single day, date range, peak, model selection
- Sub-regional DISCOM forecasting (Delhi: BRPL, BYPL, NDPL, NDMC, MES)
- What-if scenarios (temp, humidity, AQI, holiday, …)
- Dashboard: live demand, stats, heatmaps, accuracy trend
- Admin + JWT auth (bcrypt, role gating)

### Frontend
- **State-wise view** — 36-state coverage map + per-state demand & analysis
- Real-time dashboard with KPI cards + DISCOM breakdown
- Interactive forecast with model selector + confidence bands
- Model comparison, what-if explorer, accuracy tracker with drift
- Seasonal analytics, admin panel, "How It Works" guide

</td>
</tr>
</table>

---

## Architecture

```
       localhost:3000        → Next.js Frontend (state-wise dashboard)
         ↓ API calls
       localhost:8000        → FastAPI Backend (forecast + states API)
         ↓ reads/writes
       data/edfs.db          → SQLite (Delhi 5-min + per-state tables)
         ↑ scheduled writes
       src.data.scheduler    → Per-state data collection + nightly PSP fallback
```

Everything runs on one PC; there is no hosted API.

---

## Quick Start

### 1. Backend

```bash
pip install -r requirements.txt

cp .env.example .env
python -c "from src.data.db.session import create_tables; create_tables()"

# Delhi (reference): import history + train
python scripts/migrate_legacy_data.py
python scripts/train_day_ahead.py            # served Delhi model
python scripts/initial_train.py hourly && python scripts/initial_train.py daily

# All other states: collect their data, then train
python scripts/collect_psp.py --start 2021-05-09               # daily figures of every state
python scripts/train_state_daily.py                            # daily peaks, one model
python scripts/collect_states.py --states karnataka --start 2021-05-09
python scripts/train_state_hourly.py karnataka                 # hour by hour

# Start API
uvicorn src.api.main:app --reload --port 8000
```

> Bihar & Punjab SLDC servers run old TLS — set `SLDC_INSECURE_TLS=true` in `.env` to collect them.

### 2. Frontend

```bash
cd frontend && npm install && npm run dev
```

### 3. Continuous data collection

```bash
python -m src.data.scheduler        # per-state polls + nightly backfills, 24/7
python -m src.data.scheduler --once # one pass
```

| Service | URL |
|---------|-----|
| Pipeline walkthrough | https://rupeshbharambe24.github.io/Gridalytics/ |
| Dashboard | http://localhost:3000 |
| API Docs | http://localhost:8000/docs |
| Hosted pages (no live data) | https://gridalytics.vercel.app |

---

## Data Sources (all free)

| Source | Data | Interval | Coverage |
|--------|------|----------|----------|
| State SLDCs (e.g. [Delhi](https://www.delhisldc.org/), KPTCL, BSPTCL, PSTCL, UPSLDC) | SCADA / portal demand, some DISCOM-level | 5–15 min / hourly | per state, 2021–present |
| [Grid-India](https://report.grid-india.in/) daily PSP | Per-state peak demand / energy — **all states** | Daily | national fallback |
| [Open-Meteo](https://open-meteo.com/) | Weather + AQI (any lat/long) | Hourly / Daily | nationwide |
| `holidays` library + curated festivals | Indian holidays, festivals, IPL | Daily | 2015–present |

Per-state source map and scrape methods: **[docs/state_grid_data_sources.md](docs/state_grid_data_sources.md)**.

---

## API Reference

<details>
<summary><strong>States (all-India)</strong></summary>

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/v1/states` | Registry + collection status + model metrics for all 36 |
| `GET` | `/api/v1/states/{code}` | One state's detail |
| `GET` | `/api/v1/states/{code}/demand?days=&max_points=` | Recent demand series (downsampled) |

</details>

<details>
<summary><strong>Forecast</strong></summary>

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/v1/forecast/{resolution}?date=` | Forecast (past or future) |
| `GET` | `/api/v1/forecast/{resolution}/range?start=&end=` | Multi-day (up to 90 days) |
| `GET` | `/api/v1/forecast/{resolution}/peak?date=` | Peak demand + time |
| `POST` | `/api/v1/forecast/what-if` | Custom scenario |
| `GET` | `/api/v1/forecast/{resolution}/subregion?date=` | DISCOM breakdown (Delhi) |

</details>

<details>
<summary><strong>Dashboard · Auth · Admin</strong></summary>

Live demand, historical series, seasonal stats, heatmap, model performance, prediction history,
accuracy trend + drift; JWT auth (register / login / me); admin model management, retrain, scraper
and scheduler status.

</details>

---

## Feature Engineering (~93 features, leak-free)

| Category | Count | Examples |
|----------|------:|---------|
| Lag Features | 5 | demand at t-1, t-24, t-168 |
| Diff Features | 2 | causal rate-of-change ending at t-1 |
| Rolling Stats | 21 | mean/std/min/max over 6h–30d, shifted to t-1 |
| Raw + Derived Weather | 15 | temp, humidity, solar, CDD/HDD, heat index |
| Cyclical + Fourier | 27 | sin/cos + seasonal harmonics |
| Calendar | 11 | holidays, festivals, IPL, AQI |
| Season + Time flags | 12 | season one-hot, peak/night/weekend |

---

## Documentation

| Doc | What |
|-----|------|
| [docs/roadmap.md](docs/roadmap.md) | **State-by-state rollout plan** — phases, current status, how to onboard a state |
| [docs/state_grid_data_sources.md](docs/state_grid_data_sources.md) | **All-India source map** — every state's SLDC, method, tier, how to scrape |
| [docs/event_aware_forecasting.md](docs/event_aware_forecasting.md) | Event-effect layer: design, methodology, measured results |
| [docs/classical_models.md](docs/classical_models.md) | SARIMAX/ARIMA full-exog + NeuralProphet eval |
| [docs/frontend_performance.md](docs/frontend_performance.md) | Frontend load / tab-switch diagnosis + fixes |

---

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Frontend | Next.js 14, Tailwind CSS, Framer Motion, Recharts, shadcn/ui |
| Backend | FastAPI, SQLAlchemy, Pydantic, JWT (python-jose + bcrypt) |
| ML | LightGBM, XGBoost, PyTorch (BiLSTM), NeuralProphet, SARIMAX, ARIMA |
| Data | SQLite (PostgreSQL also works), APScheduler, BeautifulSoup, httpx, pdfplumber, xlrd |
| MLOps | MLflow, Optuna, walk-forward CV, Alembic migrations, drift detection |
| Runs on | One PC: API, dashboard, database and collector ($0/month) |

---

## Project Structure

```
Gridalytics/
├── src/
│   ├── data/
│   │   ├── scrapers/
│   │   │   ├── states.py         # registry of all 36 states/UTs
│   │   │   ├── state_sldc.py     # per-state collectors (Delhi + 5 direct states)
│   │   │   ├── state_fallback.py # Grid-India PSP — all-India fallback
│   │   │   ├── sldc.py · open_meteo.py · aqi.py · grid_india.py · holidays.py
│   │   ├── db/models.py          # ORM: demand_5min + state_demand(+discom) + state_psp_daily + …
│   │   └── scheduler.py          # per-state polls + nightly backfills
│   ├── features/                 # ~93 leak-free features
│   ├── models/                   # 7 model families
│   ├── evaluation/ · forecasting/ · training/
│   └── api/routers/              # forecast, dashboard, states, admin, auth
├── frontend/                     # Next.js 14 (incl. /states state-wise page)
├── scripts/
│   ├── collect_states.py         # multi-state collection CLI
│   ├── train_state_daily.py      # one model for every state's daily peak
│   ├── train_state_hourly.py     # states with readings within the day
│   └── initial_train.py · train_5min_model.py
├── models/{daily,hourly,5min}/   # Delhi champions
├── models/states_daily/          # every state's daily peak
├── models/states/<state>/hourly/ # states with readings within the day
├── docs/                         # source map + design write-ups + Pages walkthrough
└── tests/
```

---

## Tests

```bash
python -m pytest tests/ -v
```

CI (`.github/workflows/ci.yml`) runs the backend test suite on every push.

---

## Author

**Rupesh Bharambe**

---

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 Rupesh Bharambe.
