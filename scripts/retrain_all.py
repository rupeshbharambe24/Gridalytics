"""Retrain every served model on the latest data (weekly).

    python scripts/retrain_all.py

Each trainer repeats its backtest and saves its model only if it beats copying the
latest known day. Restart the API afterwards, or use its /admin/reload-models.
"""

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TRAINERS = ["train_day_ahead.py", "train_state_daily.py", "train_state_hourly.py"]


def main() -> int:
    failed = []
    for trainer in TRAINERS:
        started = time.time()
        print(f"=== {trainer}", flush=True)
        if subprocess.run([sys.executable, str(ROOT / "scripts" / trainer)], cwd=ROOT).returncode:
            failed.append(trainer)
        print(f"=== {trainer} took {(time.time() - started) / 60:.0f} min", flush=True)
    print(f"Not renewed: {', '.join(failed)}" if failed else "All models renewed")
    return len(failed)


if __name__ == "__main__":
    raise SystemExit(main())
