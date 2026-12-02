"""No-network regression tests for forecast provenance and device constraints."""

from datetime import datetime, timedelta, timezone

import pytest

from lib.household_forecast import measured_load_profile
from lib import ess_execution


def row(start, energy):
    return {
        'kind': 'settlement', 'slot_start': start.isoformat(),
        'slot_end': (start + timedelta(minutes=15)).isoformat(),
        'base_load_kwh': energy, 'load_meter_quality': 'measured',
        'ev_meter_quality': 'measured', 'incomplete': False,
    }


def test_measured_profile_uses_prior_energy_not_ev_or_power_snapshots():
    now = datetime(2030, 1, 10, tzinfo=timezone.utc)
    rows = [row(now - timedelta(days=d), .5) for d in range(1, 8)]
    for r in rows:
        r.update(actual_load_kwh=3.5, ev_charge_kwh=3, load_w=20000)
    rows += [dict(rows[0]), row(now, 8), row(now + timedelta(days=1), 8)]
    assert measured_load_profile(rows, now) == {'00:00': 2.0}


def test_measured_profile_requires_quality_and_three_distinct_days():
    now = datetime(2030, 1, 10, tzinfo=timezone.utc)
    rows = [row(now - timedelta(days=d), .5) for d in range(1, 4)]
    rows[2]['ev_meter_quality'] = 'missing_endpoint'
    assert measured_load_profile(rows + [dict(rows[0])] * 10, now) == {}


def test_measured_profile_blends_recent_seasonal_change_with_week():
    now = datetime(2030, 1, 10, tzinfo=timezone.utc)
    rows = [row(now - timedelta(days=d), 1 if d <= 3 else .5) for d in range(1, 8)]
    assert measured_load_profile(rows, now)['00:00'] == pytest.approx((4 + 20 / 7) / 2)


def test_profile_preserves_local_clock_across_daylight_saving_change():
    from zoneinfo import ZoneInfo

    now = datetime(2026, 10, 28, tzinfo=ZoneInfo('Europe/Amsterdam'))
    rows = [row((now - timedelta(days=d)).replace(hour=6), .5) for d in range(1, 8)]
    assert measured_load_profile(rows, now) == {'06:00': 2.0}


@pytest.fixture
def observations(monkeypatch):
    monkeypatch.setattr(ess_execution, '_observations', {})
    return ess_execution


def test_retained_permissions_cannot_override_or_refresh_live_data(observations):
    path = observations.DEVICE_PATHS['discharge_allowed']
    observations.observe(path, 0, now=10)
    observations.observe(path, 1, retained=True, now=100)
    snap = observations.snapshot(now=100)
    assert observations.discharge_block_reason(snap, 50)
    assert observations.snapshot(now=131) == {}
    observations.observe(path, 1, now=132)
    assert observations.discharge_block_reason(observations.snapshot(now=133), 50) is None


@pytest.mark.parametrize('key,value', [('sustain', 1), ('max_discharge_current', 0),
                                      ('hardware_min_soc', 40)])
def test_explicit_hardware_restrictions_block_discharge(observations, key, value):
    observations.observe(observations.DEVICE_PATHS[key], value, now=10)
    assert observations.discharge_block_reason(observations.snapshot(now=11), 30)
    assert observations.discharge_block_reason(observations.snapshot(now=131), 30) is None


def test_delivery_warning_uses_energy_and_soc_not_snapshot_action():
    settlement = dict(predicted_control_action='IDLE', predicted_grid_kwh=0,
                      actual_import_kwh=1.1, soc_start=15, soc_end=15.1)
    assert ess_execution.delivery_shortfall(settlement)
    assert ess_execution.delivery_shortfall(dict(settlement, soc_end=12)) is None
    assert ess_execution.delivery_shortfall(dict(settlement, incomplete=True)) is None
    assert ess_execution.delivery_shortfall(dict(settlement, actual_import_kwh=None)) is None
    assert ess_execution.delivery_shortfall(dict(settlement, predicted_control_action='RETAIN')) is None


def test_mqtt_dispatch_precedes_optional_forwarding_and_tracks_freshness(monkeypatch, observations):
    import importlib.util
    import json
    import sys
    import types
    from pathlib import Path

    events = []
    event_module = types.ModuleType('lib.event_handler')
    event_module.Event = lambda *args: types.SimpleNamespace(dispatch=lambda: events.append('local'))
    monkeypatch.setitem(sys.modules, 'lib.event_handler', event_module)
    path = Path(__file__).resolve().parents[1] / 'lib/clients/mqtt_client_factory.py'
    spec = importlib.util.spec_from_file_location('mqtt_feedback_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'systemId0', 'test')
    topic = 'N/test/' + observations.DEVICE_PATHS['discharge_allowed']
    monkeypatch.setattr(module, 'DzEndpoints', {'system0': {topic: 'unused'}})

    def forwarding_failure(*args):
        assert events == ['local']
        raise OSError('optional dashboard unavailable')

    monkeypatch.setattr(module, 'domoticz_update', forwarding_failure)
    module.VictronClient._on_message(None, None, types.SimpleNamespace(
        topic=topic, payload=json.dumps({'value': 0}).encode(), retain=False))
    assert observations.discharge_block_reason(observations.snapshot(), 50)
    assert events == ['local']
