"""What each holiday did to demand in earlier years, as an input to the day-ahead model."""

import numpy as np
import pandas as pd
import pytest

from src.features.day_ahead import build_features
from src.features.holiday_effects import expected_effects, past_effects, typical_effect

HOLI = ["2023-03-08", "2024-03-25", "2025-03-14", "2026-03-04"]
EID = ["2023-04-22", "2024-04-11", "2025-03-31", "2026-03-20", "2026-03-21"]
CUT = {"Holi": 0.8, "Eid": 0.9}


def make_holidays(sporting=False):
    rows = [{"date": d, "name": n, "type": "national", "category": "festival"}
            for n, days in (("Holi", HOLI), ("Eid", EID)) for d in days]
    if sporting:
        rows += [{"date": d, "name": "IPL", "type": "event", "category": "sporting"} for d in HOLI]
    return pd.DataFrame(rows)


def make_demand(start="2023-01-01", end="2026-06-01"):
    """3000 MW, 1.3 times that in the evening, 20% lower on Holi and 10% on Eid."""
    idx = pd.date_range(start, end, freq="h", inclusive="left")
    mw = pd.Series(np.where(idx.hour >= 18, 3900.0, 3000.0), index=idx)
    for h in make_holidays().itertuples():
        mw[idx.normalize() == h.date] *= CUT[h.name]
    return mw


def on(effects, day, hour=12):
    return effects.loc[pd.Timestamp(day), hour]


def test_effect_is_measured_against_the_same_weekday_around_it():
    past = past_effects(make_demand(), make_holidays())
    holi = past[past["name"] == "Holi"].set_index("date")
    assert list(holi.index) == [pd.Timestamp(d) for d in HOLI]
    np.testing.assert_allclose(holi[list(range(24))].to_numpy(), np.log(0.8))


def test_other_years_are_averaged_and_pulled_towards_zero():
    holidays = make_holidays()
    expected = expected_effects(past_effects(make_demand(end="2026-01-01"), holidays), holidays)
    # three earlier years: three quarters of what was seen
    assert on(expected, "2026-03-04") == pytest.approx(np.log(0.8) * 3 / 4)


def test_a_holiday_is_never_an_example_for_itself():
    demand, holidays = make_demand(), make_holidays()
    before = expected_effects(past_effects(demand, holidays), holidays)
    demand["2026-03-04"] = 9999.0
    demand["2026-03-20"] = 9999.0
    after = expected_effects(past_effects(demand, holidays), holidays)
    assert on(after, "2026-03-04") == on(before, "2026-03-04")
    # nor is the first day of a two-day holiday for the second
    assert on(after, "2026-03-21") == on(before, "2026-03-21")


def test_a_holiday_waits_for_the_week_after_it():
    """Until then there is nothing on one side to compare it with."""
    past = past_effects(make_demand(end="2026-03-08"), make_holidays())
    assert pd.Timestamp("2026-03-04") not in set(past["date"])


def test_holiday_without_history_has_no_expected_effect():
    holidays = pd.concat([make_holidays(), pd.DataFrame([
        {"date": "2026-05-01", "name": "New one", "type": "national", "category": "government"}])])
    assert on(expected_effects(past_effects(make_demand(), holidays), holidays), "2026-05-01") == 0


def test_sporting_seasons_are_not_holidays():
    past = past_effects(make_demand(), make_holidays(sporting=True))
    assert set(past["name"]) == {"Holi", "Eid"}


class TestFeatures:
    def row(self, target, lead_hours=20, **kw):
        demand, holidays = make_demand(), make_holidays()
        t = pd.Timestamp(target)
        weather = pd.DataFrame(20.0, index=pd.date_range("2026-02-01", "2026-04-30", freq="h"), columns=[
            "temperature_2m", "relative_humidity_2m", "dew_point_2m", "precipitation_mm",
            "cloud_cover_pct", "wind_speed_10m", "shortwave_radiation"])
        past = past_effects(demand[:"2025-12-31"], holidays)
        return build_features(demand["2026-01-15":], weather, holidays, pd.DatetimeIndex([t]),
                              pd.DatetimeIndex([t - pd.Timedelta(hours=lead_hours)]), effects=past, **kw).iloc[0]

    HOLI = np.log(0.8) * 3 / 4

    def test_effect_at_the_target_and_at_the_days_it_is_compared_with(self):
        assert self.row("2026-03-04 12:00").effect == pytest.approx(self.HOLI)
        assert self.row("2026-03-05 12:00").effect_base == pytest.approx(self.HOLI)
        assert self.row("2026-03-11 12:00").effect_week == pytest.approx(self.HOLI)
        assert self.row("2026-03-05 12:00").effect_change == pytest.approx(-self.HOLI)
        assert self.row("2026-03-10 12:00").effect == 0

    def test_days_next_to_a_holiday_are_marked(self):
        before, after = self.row("2026-03-03 12:00"), self.row("2026-03-05 12:00")
        assert (before.holiday_tomorrow, before.holiday_yesterday) == (1, 0)
        assert (after.holiday_tomorrow, after.holiday_yesterday) == (0, 1)

    def test_what_if_holiday_on_an_ordinary_day_is_a_typical_one(self):
        row = self.row("2026-03-10 12:00", is_holiday=True)
        # Holi and Eid, each seen in 2023 to 2025
        assert row.effect == pytest.approx((np.log(0.8) + np.log(0.9)) / 2)

    def test_what_if_holiday_on_a_holiday_keeps_its_own_effect(self):
        assert self.row("2026-03-04 12:00", is_holiday=True).effect == pytest.approx(self.HOLI)

    def test_what_if_festival_has_that_festivals_effect(self):
        holi, eid = (self.row("2026-03-10 12:00", is_holiday=name) for name in ("Holi", "Eid"))
        assert holi.effect == pytest.approx(np.log(0.8) * 3 / 4)
        assert eid.effect == pytest.approx(np.log(0.9) * 3 / 4)
        assert holi.is_festival == 1

    def test_unknown_festival_is_an_error(self):
        with pytest.raises(ValueError, match="Election Day"):
            self.row("2026-03-10 12:00", is_holiday="Election Day")

    def test_what_if_ordinary_day_on_a_holiday_removes_the_effect(self):
        assert self.row("2026-03-04 12:00", is_holiday=False).effect == 0


def test_typical_effect_without_history_is_zero():
    assert typical_effect(past_effects(pd.Series(dtype=float), make_holidays())).tolist() == [0.0] * 24


def test_trained_model_expects_a_holiday_to_repeat(tmp_path):
    """End to end: train to the end of 2025, save, load, forecast Holi 2026."""
    from scripts.train_day_ahead import evaluation_set, training_set
    from src.models.day_ahead_model import DayAheadForecaster

    demand, holidays = make_demand(), make_holidays()
    weather = pd.DataFrame(20.0, index=demand.index, columns=[
        "temperature_2m", "relative_humidity_2m", "dew_point_2m", "precipitation_mm",
        "cloud_cover_pct", "wind_speed_10m", "shortwave_radiation"])
    until = pd.Timestamp("2026-01-01")
    model = DayAheadForecaster(params={"min_child_samples": 5, "num_threads": 2}, rounds=60)
    model.holiday_effects = past_effects(demand[demand.index < until], holidays)
    X, y, weight = training_set(demand, weather, holidays, until, model.holiday_effects)
    model.fit(X, y, sample_weight=weight)
    model.save(tmp_path / "m")
    model = DayAheadForecaster.load(tmp_path / "m")
    X, actual = evaluation_set(demand, weather, holidays, [pd.Timestamp("2026-03-04")], 1, weather,
                               model.holiday_effects)
    assert (X.base_mw / actual - 1).mean() == pytest.approx(0.25)     # copying yesterday
    assert abs((model.predict(X) / actual - 1).mean()) < 0.05
