from datetime import datetime, timedelta

import pytest

from lib import ai_powered_ess as summer
from lib import ai_powered_ess_winter as winter
from lib.ess_tariff import AMSTERDAM, CUTOVER, exchange_price, export_rate


@pytest.mark.parametrize("module", [summer, winter])
def test_cutover_changes_export_value_and_feed_in_without_changing_buy(monkeypatch, module):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return present.astimezone(tz) if tz else present.replace(tzinfo=None)

    monkeypatch.setattr(module, "datetime", FixedClock)
    engine = module.OptimizationEngine()
    engine.export_price_factor = 1.0
    engine.export_fee = 0.0248
    for start, expected_rate, expected_cap in (
        (CUTOVER - timedelta(minutes=15), 0.0752, False),
        (CUTOVER, -0.02, True),
    ):
        present = start
        points = [
            {"start": (start + timedelta(minutes=15 * i)).isoformat(), "total": 0.10,
             "energy": -0.02, "resolution": "QUARTER_HOURLY"}
            for i in range(3)
        ]
        result = engine.optimize(50, points, [0.2] * 3, [0] * 3)
        assert result["current_price"] == 0.10
        assert result["current_sell_price"] == pytest.approx(expected_rate)
        assert result["limit_feed_in"] is expected_cap
        if start < CUTOVER:
            assert result["schedule"][1]["sell"] == -0.02

    for point in points:
        point["resolution"] = "HOURLY"
    result = engine.optimize(50, points, [0.2] * 3, [0] * 3)
    assert result["current_sell_price"] is None
    assert result["limit_feed_in"] is None
    assert all(step["control_action"] != "SELL" for step in result["schedule"])


def test_cutover_uses_amsterdam_delivery_instant_and_zero_is_known():
    before = datetime.fromisoformat("2026-12-31T22:45:00+00:00")
    after = datetime.fromisoformat("2026-12-31T23:00:00+00:00")
    assert after.astimezone(AMSTERDAM) == CUTOVER
    assert export_rate(before, 0.1, 0.0, 1, 0.0248) == pytest.approx(0.0752)
    assert export_rate(after, 0.1, 0.0, 1, 0.0248) == 0.0
    assert exchange_price({"energy": "0", "resolution": "QUARTER_HOURLY"}) == 0
    assert exchange_price({"energy": "nan", "resolution": "QUARTER_HOURLY"}) is None
    assert exchange_price({"energy": -0.02, "resolution": "HOURLY"}) is None


@pytest.mark.parametrize("module", [summer, winter])
@pytest.mark.parametrize("protected", [True, False])
def test_full_battery_surplus_is_accounted_for_in_final_schedule(monkeypatch, module, protected):
    from scripts.backtest_ess import _invariant_errors

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return CUTOVER.astimezone(tz) if tz else CUTOVER.replace(tzinfo=None)

    monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(module, "retrieve_setting", lambda key: {
        "NEGATIVE_PRICE_FEED_IN_LIMIT_ENABLED": str(protected),
    }.get(key))
    engine = module.OptimizationEngine()
    starts = [CUTOVER + timedelta(minutes=15 * i) for i in range(4)]
    points = [{"start": t.isoformat(), "total": 0.1, "energy": -0.02,
               "resolution": "QUARTER_HOURLY"} for t in starts]
    result = engine.optimize(100, points, dict.fromkeys(starts, 0.125), dict.fromkeys(starts, 1.25))
    assert len(result["schedule"]) == 4
    for step in result["schedule"]:
        assert step["grid_energy"] == pytest.approx(0 if protected else -1.125)
        assert step["pv_curtailed_kwh"] == pytest.approx(1.125 if protected else 0)
    assert _invariant_errors(result, engine) == []


@pytest.mark.parametrize("module", [summer, winter])
def test_day_replay_balances_pv_battery_and_grid_at_each_price(monkeypatch, module):
    from scripts.backtest_ess import _invariant_errors

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return CUTOVER.astimezone(tz) if tz else CUTOVER.replace(tzinfo=None)

    monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(module, "retrieve_setting", lambda _: None)
    engine = module.OptimizationEngine()
    starts = [CUTOVER + timedelta(minutes=15 * i) for i in range(96)]
    points = [{"start": t.isoformat(), "total": 0.10 if 10 <= t.hour < 16 else 0.35,
               "energy": -0.02 if 12 <= t.hour < 15 else 0.12,
               "resolution": "QUARTER_HOURLY"} for t in starts]
    result = engine.optimize(85, points, dict.fromkeys(starts, 0.125),
                             {t: 1.25 if 9 <= t.hour < 17 else 0.0 for t in starts})
    assert len(result["schedule"]) == 96
    assert _invariant_errors(result, engine) == []
    assert all(step["grid_energy"] >= 0 for step in result["schedule"] if step["sell"] < 0)
