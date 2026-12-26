# Deployment / scheduled jobs

## Weekly model retrain

Retrains every served model on the latest data. A model is only replaced if it still
beats copying the latest known day in its test.

- **`scripts/retrain_all.py`** — runs the trainers for Delhi, all states' daily peaks
  and the hourly states.
- **`deploy/retrain_weekly.sh`** — wrapper: sets `DATABASE_URL`, runs the driver
  against a checkout of `main`, logs.
- **`deploy/com.gridalytics.retrain.plist`** — launchd agent, Sundays 03:30.

### Run once now
```bash
bash deploy/retrain_weekly.sh
```

### Schedule it
```bash
cp deploy/com.gridalytics.retrain.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.gridalytics.retrain.plist
# logs: ~/Library/Logs/gridalytics-retrain.{out,err}.log
```

**Requires a checkout of `main`** at the path in the wrapper/plist (where
`models/` lives). If your working tree is on another branch,
set `GRIDALYTICS_REPO` to a main checkout or keep a dedicated one. By default the
wrapper only trains; uncomment its last lines to auto-commit/push the refreshed
models and run `gdrive-sync push`.

## Data scheduler (separate)

`python -m src.data.scheduler` polls the snapshot SLDC states every 15 min and runs
the nightly PSP/weather jobs. That's what makes UP/Chhattisgarh/Gujarat accumulate a
sub-daily series. Run it (or wrap it in its own LaunchAgent) with
`SLDC_INSECURE_TLS=true` for the TLS-gated states (Bihar/Punjab).

### On Windows

```powershell
python -m venv .venv; .venv\Scripts\pip install -r requirements.txt
powershell -ExecutionPolicy Bypass -File deploy\install_scheduler_task.ps1
```

This registers the **Gridalytics Scheduler** task: it starts at logon and is restarted
within 15 minutes if it exits. Log: `%LOCALAPPDATA%\Gridalytics\scheduler.log`. Nothing is
collected while the PC is asleep or you are signed out. On waking, every overdue job runs
once, and Delhi, Bihar, weather and the daily state reports are fetched for the missed days
(Delhi, Bihar, Karnataka and Himachal Pradesh up to 14 days back, the daily reports 90).
Punjab, Uttar Pradesh, Chhattisgarh, Gujarat and Maharashtra only show the current value,
so their readings from that time are lost.
