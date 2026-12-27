# State forecasts

Every state and territory in Grid-India's daily report has a forecast of its **daily peak demand** for the
next seven days. All 32 of them (Delhi has [its own model](day_ahead_model.md)) come from **one model**.
Karnataka, Bihar, Himachal Pradesh and India as a whole are also forecast **hour by hour**.

## Results

Average error (MAPE), 2026-01-03 to 2026-12-24, 11,335 forecasts per row:

| Daily peak for | Model | Copy latest day | 90% range held |
|:--|--:|--:|--:|
| Tomorrow | **3.74%** | 5.76% | 89% |
| 2 days ahead | **4.09%** | 6.41% | 89% |
| 4 days ahead | **4.63%** | 7.20% | 89% |
| 7 days ahead | **5.21%** | 7.70% | 88% |

On holidays the error for tomorrow is 4.66% (copying: 7.49%).

**Tomorrow's peak, by state.** Better than copying in all 32:

| State | Model | Copy latest day | Days better | 90% range held |
|:--|--:|--:|--:|--:|
| Goa | **2.34%** | 4.46% | 237 of 356 | 93% |
| Dadra & Nagar Haveli and Daman & Diu | **2.40%** | 3.78% | 223 of 351 | 89% |
| Maharashtra | **2.62%** | 3.88% | 230 of 356 | 87% |
| Madhya Pradesh | **2.74%** | 3.31% | 197 of 343 | 89% |
| Tamil Nadu | **2.84%** | 6.25% | 241 of 356 | 94% |
| Kerala | **2.87%** | 4.91% | 233 of 354 | 86% |
| Uttarakhand | **2.98%** | 5.69% | 250 of 356 | 90% |
| Puducherry | **3.02%** | 5.69% | 229 of 356 | 90% |
| Chhattisgarh | **3.09%** | 4.25% | 216 of 354 | 86% |
| Meghalaya | **3.12%** | 4.79% | 236 of 356 | 94% |
| Himachal Pradesh | **3.16%** | 6.15% | 242 of 343 | 88% |
| Rajasthan | **3.18%** | 4.15% | 207 of 356 | 90% |
| Gujarat | **3.24%** | 5.24% | 240 of 356 | 90% |
| Jammu & Kashmir | **3.26%** | 4.25% | 218 of 351 | 88% |
| Andhra Pradesh | **3.31%** | 4.12% | 205 of 356 | 87% |
| West Bengal | **3.40%** | 5.89% | 240 of 356 | 88% |
| Bihar | **3.51%** | 4.76% | 203 of 356 | 87% |
| Jharkhand | **3.57%** | 4.63% | 212 of 356 | 91% |
| Assam | **3.63%** | 6.41% | 243 of 356 | 89% |
| Karnataka | **3.66%** | 5.90% | 222 of 356 | 91% |
| Uttar Pradesh | **3.80%** | 5.14% | 214 of 343 | 89% |
| Telangana | **3.82%** | 5.08% | 218 of 356 | 91% |
| Odisha | **3.99%** | 5.07% | 208 of 356 | 90% |
| Arunachal Pradesh | **4.26%** | 5.88% | 228 of 356 | 90% |
| Haryana | **4.27%** | 7.61% | 239 of 356 | 88% |
| Nagaland | **4.28%** | 6.04% | 217 of 354 | 89% |
| Chandigarh | **4.57%** | 8.56% | 260 of 354 | 88% |
| Mizoram | **5.16%** | 8.61% | 247 of 356 | 90% |
| Manipur | **5.23%** | 5.97% | 204 of 356 | 85% |
| Tripura | **5.42%** | 7.62% | 222 of 356 | 86% |
| Punjab | **5.76%** | 7.51% | 207 of 356 | 90% |
| Sikkim | **7.26%** | 12.50% | 245 of 356 | 85% |

**Tomorrow, hour by hour:**

| | Model | Copy latest day | Days better | 90% range held | Tested from |
|:--|--:|--:|--:|--:|:--|
| All-India | **2.46%** | 3.36% | 184 of 267 | 92% | 2026-01-02 |
| Karnataka | **4.15%** | 6.26% | 239 of 312 | 88% | 2026-01-03 |
| Bihar | **4.74%** | 6.09% | 53 of 89 | 96% | 2026-08-28 |
| Himachal Pradesh | **3.59%** | 6.47% | 240 of 295 | 89% | 2026-01-04 |

How it was measured: the last year is split into four periods, each forecast by a model trained only on
earlier data. Forecasts use what is known on the evening before: figures up to the day before that, since
Grid-India reports a day late, and the weather forecast issued at the time. The same delay applies to
All-India and Karnataka by the hour; Bihar and Himachal Pradesh publish during the day. "Copy latest day"
repeats the latest known figure.

## Why the earlier models were replaced

Until December 2026, 24 separate models covered 24 grids, with advertised errors of 0.3% to 6%. Those were
scores for the *next* step (15 minutes, an hour or a day) with everything before it known. Served whole days
ahead, on days after their training data:

| | Earlier models | Copy latest day | One model |
|:--|--:|--:|--:|
| Daily peak, 20 states, 5 Nov to 24 Dec 2026 | 4.90% | 5.55% | **3.18%** |

- The earlier daily models also gave no forecast at all on about 7% of days, and their 90% ranges held 81%
  of the time.
- For whole days, the sub-daily ones were no better than copying: All-India 3.44% against 3.29% (advertised
  0.28%), Bihar 6.20% against 4.30%, Karnataka 6.36% against 6.64%, Himachal Pradesh 7.02% against 7.15%.
- Live forecasts for Haryana, Kerala and ten other states ran without weather, because the list of places
  existed twice and one copy was out of date.
- Three states and the national series were trained on figures stored a day late (see below).

## How it works

**Daily peaks** (`src/features/state_daily.py`, `src/models/state_daily_model.py`):

- It predicts the change from the latest known peak, so knowing nothing it repeats that peak.
- All states are learned together. Each has about 2,000 days of its own, too few to learn heat, weekends and
  festivals well; together there are 65,000.
- Inputs: recent peaks and the same step in earlier weeks, last year's level, weekday, the state's holidays,
  and weather at its main centre of demand (`WEATHER_POINTS` in `src/data/scrapers/states.py`).
- Holidays are the state's own (Pongal, Onam, Bihu, ...). For each, the model gets what it did to that state's
  demand in other years (`src/features/holiday_effects.py`).

**Hours** (`models/states/<state>/hourly`): the Delhi model and code, trained on the state's own readings.

**Serving:** `GET /api/v1/states/{code}/forecast` gives the week's daily peaks from tomorrow, and with
`?resolution=hourly` tomorrow by the hour. It refuses if the latest figure is more than a week old (hours:
4 days) or the weather forecast can't be had.

## Retraining

```bash
python scripts/retrain_all.py            # Delhi, all states' peaks, and the hourly states
python scripts/train_state_daily.py      # only the daily peaks
python scripts/train_state_hourly.py karnataka
```

Each repeats its test and saves the model only if it beats copying. Weather is kept in `data/state_weather/`.
The first run takes about an hour to fetch it, later ones a few minutes.

## Data it depends on

- **Daily figures** (`state_psp_daily`): Grid-India's daily report, read from the file itself on the day it
  comes out (`webapi.grid-india.in` lists it; the mirror energymap.in only does a day later). Any
  day of the last 90 that lacks a state is read again.
- **Days were off by one.** energymap.in, which lists the reports, labels spreadsheet figures with the day the
  report came out. Until December 2026 the collector stored them like that: every state from 4 December, Uttar
  Pradesh, Madhya Pradesh and Himachal Pradesh for 287 days before, and most of the national series since May
  2025. A database filled before then needs `python scripts/fix_state_daily_dates.py --apply` once.
- **Hourly readings** (`state_demand`): Bihar's own feed, Karnataka's daily load curve, Himachal Pradesh's
  monthly tables, and the national sheet in Grid-India's report. Bihar has a gap from September 2025 to August
  2026, so it could only be tested after it.
- Punjab, Uttar Pradesh, Gujarat, Chhattisgarh and Maharashtra only show the current value, so their hours have
  gaps whenever the collector is off. They need more history before an hourly model makes sense.
