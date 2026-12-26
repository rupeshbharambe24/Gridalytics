# Day-ahead model (Delhi)

`models/hourly/day_ahead` serves every Delhi forecast: tomorrow, the week ahead,
the next hour on the live dashboard, and the "what was forecast" view of past
days. It forecasts hourly means. The other two resolutions are read off them, so
all three always agree:

- **5-minute:** a smooth curve through the hourly means.
- **Daily:** the day's peak. The highest 5-minute reading is about 1% above the
  highest hourly mean, and the peak has an interval of its own.

## Why it exists

The earlier hourly models learned to predict the *next* hour. Their strongest
input is the hour just before the target, which does not exist when forecasting
tomorrow, so the engine filled it with yesterday's value. Measured on whole days
ahead, that was worse than copying yesterday: 8.67% against 3.40% hourly MAPE
over 20 days (17 Nov to 8 Dec 2026).

The 1.31% reported for `hourly/lightgbm` is one hour ahead, not a day ahead.

The 5-minute and daily models had the same flaw. Forecasting tomorrow in December
2026, the 5-minute model was off by 6.78% against 3.48% for copying (11 days), and
the daily one by 2.59% against 2.80% (26 days). Their 90% intervals held 3% and
35% of the time.

## How it works

- **Origin and target.** Each training row pairs a target hour with an origin 1
  to 192 hours earlier, the last hour whose demand is known. No demand after the
  origin is used.
- **It predicts a change.** The base is the latest known demand at the same hour
  of day. The model learns the relative change from it, so an uninformed model
  repeats yesterday.
- **Inputs.** Recent demand levels and changes, the same step one and two weeks
  earlier, calendar and holidays (for the target and for the days it is compared
  with), and weather at the target and its difference from the base day.
- **What each holiday usually does.** `src/features/holiday_effects.py` measures
  every past holiday, hour by hour, against the same weekday in the two weeks
  before and after. The model gets the average for the same holiday in other
  years, pulled towards zero when few are known. The measurements are saved with
  the model in `holiday_effects.csv`.
- **One feature function.** `src/features/day_ahead.py` is used for training,
  backtests and live forecasts, so they cannot drift apart.
- **Interval.** 5% and 95% quantile models, widened per lead time using errors
  from forecasts the models were not trained on.

## Results

Mean error (MAPE), 4 January to 25 December 2026. **Hourly:**

| Forecast for | Model | Copy latest day | Days better | 90% interval holds |
|:--|--:|--:|--:|--:|
| Tomorrow | **3.22%** | 5.67% | 262 of 321 | 89.2% |
| 2 days ahead | **4.15%** | 7.67% | 270 of 321 | 88.8% |
| 4 days ahead | **5.55%** | 10.08% | 271 of 320 | 88.5% |
| 7 days ahead | **6.81%** | 10.98% | 263 of 323 | 86.7% |

**Day's peak** (highest 5-minute reading):

| Forecast for | Model | Copy latest day | Days better | 90% interval holds |
|:--|--:|--:|--:|--:|
| Tomorrow | **2.95%** | 4.82% | 202 of 311 | 89.2% |
| 2 days ahead | **4.01%** | 6.83% | 211 of 310 | 83.9% |
| 4 days ahead | **5.20%** | 9.02% | 216 of 305 | 75.7% |
| 7 days ahead | **6.52%** | 10.78% | 225 of 304 | 80.9% |

The peak's interval was too narrow beyond tomorrow, because its width came from the
calmer months tested first. The served model takes it from the whole year.

**5-minute values:**

| Forecast for | Model | Copy latest day | Days better |
|:--|--:|--:|--:|
| Tomorrow | **3.33%** | 5.67% | 251 of 311 |
| 2 days ahead | **4.27%** | 7.72% | 261 of 310 |
| 4 days ahead | **5.68%** | 10.19% | 259 of 305 |
| 7 days ahead | **6.93%** | 11.25% | 250 of 304 |

By month the hourly error for tomorrow runs from 2.2% (February) to 4.5% (June).

**Holidays** average 4.5% over 22 days (copying: 7.9%), against 3.1% on other days.
Before the model knew each holiday's past effect, a comparison run gave 6.0% on holidays and 21% on
Holi; Holi is now 4.9%. Effects still include some of that week's weather, so holidays with few or
mixed past years remain harder.

How it was measured: four periods, each forecast by a model trained only on
earlier data. Forecasts start at 23:00 with demand up to 22:00, using the weather
forecast that was available at the time (Open-Meteo previous runs), not the
weather that happened. "Copy latest day" is given that full day, including the
23:00 hour the model does not have. Interval coverage leaves out the first period,
which has no earlier errors to set its width from.

## Retraining

```bash
python scripts/train_day_ahead.py --jobs 2
```

This repeats the backtest and saves the model only if it beats copying the latest
day. `scripts/run_full_pipeline.py` runs it as well.

## What-if scenarios

- `temperature` is the day's **high**. The whole day shifts with it, so nights
  stay cooler. Before, every hour was set to the same temperature.
- `humidity` applies to the whole day.
- `is_holiday: true` makes an ordinary day a typical public holiday; `false`
  removes a holiday's effect.
- `festival` ("Holi", "Diwali", any name in the holiday calendar) applies what that
  festival did in earlier years.
- Air quality is not an input, so there is no `aqi` scenario.

## Data it depends on

- **Weather history must be what happened.** Until December 2026 the collector
  stored forecasts and never replaced them. `OpenMeteoScraper.update_actuals()`
  now does. A database filled before then needs one run over the affected dates:
  `OpenMeteoScraper().run(start, end, session)`.
- **Demand history.** 1,169 Delhi days missing or incomplete since 2021 were downloaded again
  from the SLDC site on 24 December 2026 into the local database, stored with
  `source = 'sldc_backfill'`. Other copies of the database do not have them.
