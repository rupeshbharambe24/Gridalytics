# Day-ahead hourly model (Delhi)

`models/hourly/day_ahead` serves every hourly Delhi forecast: tomorrow, the week
ahead, the next hour on the live dashboard, and the "what was forecast" view of
past days.

## Why it exists

The earlier hourly models learned to predict the *next* hour. Their strongest
input is the hour just before the target, which does not exist when forecasting
tomorrow, so the engine filled it with yesterday's value. Measured on whole days
ahead, that was worse than copying yesterday: 8.67% against 3.40% hourly MAPE
over 20 days (17 Nov to 8 Dec 2026).

The 1.31% reported for `hourly/lightgbm` is one hour ahead, not a day ahead.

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
- **One feature function.** `src/features/day_ahead.py` is used for training,
  backtests and live forecasts, so they cannot drift apart.
- **Interval.** 5% and 95% quantile models, widened per lead time using errors
  from forecasts the models were not trained on.

## Results

Mean hourly error (MAPE), 2 January to 23 December 2026:

| Forecast for | Model | Copy latest day | Copy last week | Days better than copying latest day | 90% interval holds |
|:--|--:|--:|--:|--:|--:|
| Tomorrow | **3.33%** | 5.67% | 11.01% | 260 of 321 | 90.6% |
| 2 days ahead | **4.35%** | 7.65% | 10.95% | 262 of 321 | 90.1% |
| 4 days ahead | **5.65%** | 10.06% | 10.95% | 268 of 320 | 89.4% |
| 7 days ahead | **7.14%** | 10.99% | 10.99% | 253 of 323 | 87.7% |

For tomorrow, the error in the day's peak is 3.0%, against 5.0% for copying. By
month the hourly error runs from 2.0% (December) to 4.4% (October). Over 17 November to
8 December, where the old model scored 8.67%, this one scores 2.18%.

**Holidays are the weak spot.** The 21 national holidays and festivals in the test
average 6.2% (copying: 8.0%), against 3.1% on other days. The worst day was Holi,
4 March, at 22%.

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
- `humidity` and `is_holiday` apply to the whole day.
- `aqi` has no effect on hourly forecasts: air quality is not an input.

## Data it depends on

- **Weather history must be what happened.** Until December 2026 the collector
  stored forecasts and never replaced them. `OpenMeteoScraper.update_actuals()`
  now does. A database filled before then needs one run over the affected dates:
  `OpenMeteoScraper().run(start, end, session)`.
- **Demand history.** 1,169 Delhi days missing or incomplete since 2021 were downloaded again
  from the SLDC site on 24 December 2026 into the local database, stored with
  `source = 'sldc_backfill'`. Other copies of the database do not have them.
