from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from lib.ess_weekly_baseline import BaselineBattery, compare_week


START = datetime(2026, 12, 12, tzinfo=timezone.utc)
BATTERY = BaselineBattery(
    capacity_kwh=10, reserve_percent=20, max_charge_kw=12, max_discharge_kw=12,
    charge_efficiency=1, discharge_efficiency=1, max_export_kw=8,
)


def quarter(index, **fields):
    start = START + timedelta(minutes=index * 15)
    return {
        "kind": "settlement",
        "slot_start": start.isoformat(),
        "slot_end": (start + timedelta(minutes=15)).isoformat(),
        "grid_meter_quality": "measured",
        "load_meter_quality": "measured",
        "price_buy": .40,
        "price_sell": -.05,
        "actual_import_kwh": 0,
        "actual_export_kwh": 0,
        "actual_load_kwh": 1,
        "actual_pv_kwh": 0,
        "soc_start": 30,
        "soc_end": 20,
        **fields,
    }


def compare(*rows):
    return compare_week(rows, START.timestamp(), (START + timedelta(days=7)).timestamp(), BATTERY)


def test_same_dispatch_costs_and_cycles_match_baseline():
    report = compare(quarter(0), quarter(1, soc_start=20, actual_import_kwh=1))
    assert report["matched_quarters"] == 2
    assert report["segments"] == 1
    assert report["coverage"] == pytest.approx(2 / 672)
    assert report["baseline_grid_cost_eur"] == report["measured_grid_cost_eur"] == .40
    assert report["savings_eur"] == 0
    assert report["baseline_equivalent_cycles"] == report["measured_equivalent_cycles"] == .1


def test_emptying_battery_cannot_look_like_a_saving():
    report = compare(quarter(0, soc_start=20, soc_end=10))
    assert report["baseline_grid_cost_eur"] == .40
    assert report["measured_grid_cost_eur"] == 0
    assert report["stored_energy_adjustment_eur"] == -.40
    assert report["savings_eur"] == 0


def test_baseline_charges_pv_first_and_values_negative_export():
    report = compare(quarter(
        0, soc_start=90, soc_end=100, actual_load_kwh=1,
        actual_pv_kwh=4, actual_export_kwh=2,
    ))
    assert report["baseline_grid_cost_eur"] == .1
    assert report["measured_grid_cost_eur"] == .1
    assert report["savings_eur"] == 0


def test_baseline_honors_paid_export_cap_under_separate_pricing():
    stamp = datetime(2027, 1, 1, tzinfo=timezone.utc)
    row = quarter(
        0, slot_start=stamp.isoformat(), slot_end=(stamp + timedelta(minutes=15)).isoformat(),
        soc_start=100, soc_end=100, actual_load_kwh=0, actual_pv_kwh=2, actual_export_kwh=2,
    )
    report = compare_week(
        [row], stamp.timestamp(), stamp.timestamp() + 900,
        replace(BATTERY, avoid_paid_export=True),
    )
    assert report["measured_grid_cost_eur"] == .10
    assert report["baseline_grid_cost_eur"] == 0


def test_invalid_intervals_and_duplicates_and_reset_after_gap():
    report = compare(
        quarter(0, grid_meter_quality="stale"),
        quarter(0),
        quarter(1, actual_pv_kwh=None, soc_start=20),
        quarter(3, soc_start=20, actual_import_kwh=1),
        quarter(4, price_sell=None),
        quarter(5, load_meter_quality="implausible_delta"),
        quarter(6, soc_end=float("nan")),
    )
    assert report["segments"] == 2
    assert report["matched_quarters"] == 2
    assert report["savings_eur"] == 0


def test_no_complete_records_returns_unavailable():
    report = compare(quarter(0, incomplete=True))
    assert not report["available"]
    assert report["matched_quarters"] == 0
    assert "savings_eur" not in report


def test_previous_seven_local_days_include_dst_quarters(monkeypatch):
    from frontend import server
    from lib import history_store

    requested_days = []

    def read_day(day, hist_dir):
        requested_days.append(day.isoformat())
        assert hist_dir == "test-history"
        return []

    monkeypatch.setattr(server.data, "_env", lambda: {
        "TIMEZONE": "Europe/Amsterdam", "HISTORY_DIR": "test-history",
    })
    monkeypatch.setattr(history_store, "read_day", read_day)
    client = server.app.test_client()
    response = client.get("/api/history/baseline?end=2025-10-26")
    assert response.status_code == 200
    assert response.json["expected_quarters"] == 676
    assert response.json["start"] == "2025-10-20"
    assert requested_days[0] == "2025-10-20"
    assert requested_days[-1] == "2025-10-27"
    assert len(requested_days) == 8

    today = datetime.now(ZoneInfo("Europe/Amsterdam")).date()
    assert client.get(f"/api/history/baseline?end={today}").status_code == 400
