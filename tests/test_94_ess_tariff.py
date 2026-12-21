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
