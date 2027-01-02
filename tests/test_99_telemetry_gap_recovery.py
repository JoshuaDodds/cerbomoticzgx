"""Laptop suspend, silent streams, and asynchronous counter catch-up regressions."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from lib.settlement_quality import interval_issue
from lib.stream_watchdog import watch_stream


def test_silent_stream_is_cancelled_after_suspend():
    cancelled = []

    async def stream():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    async def check():
        with pytest.raises(TimeoutError):
            await watch_stream(stream(), lambda: 10, clock=lambda: 1000, timeout=180, poll=.001)
    asyncio.run(check())
    assert cancelled == [True]


def test_healthy_stream_can_complete_without_restart():
    async def stream():
        await asyncio.sleep(0)
        return 'completed'
    assert asyncio.run(watch_stream(stream(), lambda: 10, clock=lambda: 11, poll=.001)) == 'completed'


def test_impossible_soc_and_grid_catchup_are_not_valid_intervals():
    base = dict(slot_start='2026-11-23T08:43:46+01:00',
                slot_end='2026-11-23T08:45:04+01:00',
                soc_start=5.4, soc_end=49.2, actual_import_kwh=0)
    assert 'discontinuity' in interval_issue(base)
    assert 'catch-up' in interval_issue(dict(base, soc_end=5.4, actual_import_kwh=47))


def test_recovery_sequence_never_books_phantom_charge(monkeypatch, tmp_path):
    from test_energy_broker import DummyState
    from lib import energy_broker as broker, ess_cost_basis as basis

    state = DummyState({'c1_daily_yield': 0, 'c2_daily_yield': 0})
    monkeypatch.setattr(broker, 'STATE', state)
    monkeypatch.setattr(broker, 'retrieve_setting', lambda key: str(tmp_path) if key == 'HISTORY_DIR' else None)
    monkeypatch.setattr(broker, '_LAST_SLOT_PATH', str(tmp_path / 'snapshot.json'))
    monkeypatch.setattr(basis, '_path', lambda: str(tmp_path / 'basis.json'))
    basis.save_state({'basis': .408825, 'energy_kwh': 2.268})
    result = {'control_action': 'IDLE', 'slot_duration_h': .25,
              'schedule': [{'price': .4, 'sell': .37, 'grid_energy': 0}]}
    first = datetime(2026, 11, 23, 1, 30, tzinfo=timezone(timedelta(hours=1)))

    def settle(now, soc, meter, fresh):
        state.set('tibber_last_update', (now if fresh else first).isoformat())
        broker._settle_prior_slot(result, batt_soc=soc, now=now, today_actuals={
            'imp_kwh': meter, 'imp_cost': meter * .4, 'exp_kwh': 0, 'exp_rev': 0})

    settle(first, 5.4, 3.555, True)
    settle(first.replace(hour=8, minute=43, second=46), 5.4, 3.632, False)
    settle(first.replace(hour=8, minute=43, second=53), 49.5, 3.632, False)
    settle(first.replace(hour=8, minute=45), 49.2, 3.632, False)
    settle(first.replace(hour=16, minute=55), 15.5, 50.529, True)
    assert basis.current_basis() == .408825
    rows = [json.loads(line) for line in (tmp_path / 'ess-2026-11-23.ndjson').read_text().splitlines()]
    assert all(r['incomplete'] and r['actual_import_kwh'] is None for r in rows)
    settle(first.replace(hour=17, minute=0), 15.2, 50.7, True)
    rows = [json.loads(line) for line in (tmp_path / 'ess-2026-11-23.ndjson').read_text().splitlines()]
    assert not rows[-1]['incomplete']
    assert rows[-1]['actual_import_kwh'] == pytest.approx(.171)


def test_unexplained_soc_increase_preserves_existing_unit_cost(monkeypatch, tmp_path):
    from lib import ess_cost_basis as basis
    monkeypatch.setattr(basis, '_path', lambda: str(tmp_path / 'basis.json'))
    basis.save_state({'basis': .408825, 'energy_kwh': 2.268})
    result = basis.update_from_slot(soc_start=5.4, soc_end=49.2, capacity_kwh=42,
                                   import_kwh=0, pv_kwh=0, price_buy=.4)
    assert result['basis'] == .408825
    assert result['energy_kwh'] == pytest.approx(20.664)


def test_existing_history_gap_is_unknown_without_rewriting(monkeypatch):
    from frontend import data
    records = [
        dict(kind='settlement', slot_start='2026-11-23T01:30:00+01:00',
             slot_end='2026-11-23T08:43:46+01:00', incomplete=True,
             soc_start=5.4, soc_end=5.4, actual_import_kwh=.077),
        dict(kind='settlement', slot_start='2026-11-23T08:43:46+01:00',
             slot_end='2026-11-23T08:45:04+01:00', soc_start=5.4, soc_end=49.2,
             actual_import_kwh=0, actual_export_kwh=0, actual_cost=0, actual_reward=0),
        dict(kind='settlement', slot_start='2026-11-23T08:45:04+01:00',
             slot_end='2026-11-23T09:00:03+01:00', soc_start=49.2, soc_end=46,
             actual_import_kwh=0, actual_export_kwh=0, actual_cost=0, actual_reward=0),
    ]
    original = json.dumps(records)
    monkeypatch.setattr(data._hist, 'read_day', lambda *args: records)
    monkeypatch.setattr(data, '_actual_load_by_slot', lambda day: {})
    slots = data._settled_slots_for_day(datetime(2026, 11, 23).date())
    assert len(slots) == 3
    assert all(s['incomplete'] and s['grid_energy'] is None and s['soc_start'] is None for s in slots)
    assert all(h['net_cost'] is None and h['soc_start'] is None for h in data.group_by_hour(slots))
    assert json.dumps(records) == original


def test_small_provider_clock_skew_is_fresh_but_stale_or_far_future_is_not():
    from lib.settlement_quality import timestamp_fresh
    now = datetime(2026, 11, 23, 18, tzinfo=timezone.utc)
    assert timestamp_fresh((now + timedelta(seconds=3)).isoformat(), now)
    assert not timestamp_fresh((now + timedelta(minutes=5)).isoformat(), now)
    assert not timestamp_fresh((now - timedelta(minutes=5)).isoformat(), now)


def test_midnight_cost_counter_lag_does_not_book_false_gain(monkeypatch, tmp_path):
    """The first cycle after midnight can still carry yesterday's cost total."""
    from test_energy_broker import DummyState
    from lib import energy_broker as broker, ess_cost_basis as basis

    state = DummyState({'c1_daily_yield': 0, 'c2_daily_yield': 0})
    monkeypatch.setattr(broker, 'STATE', state)
    monkeypatch.setattr(broker, 'retrieve_setting', lambda key: str(tmp_path) if key == 'HISTORY_DIR' else None)
    monkeypatch.setattr(broker, '_LAST_SLOT_PATH', str(tmp_path / 'snapshot.json'))
    monkeypatch.setattr(basis, '_path', lambda: str(tmp_path / 'basis.json'))
    result = {'control_action': 'IDLE', 'slot_duration_h': .25,
              'schedule': [{'price': .2, 'sell': .08, 'grid_energy': 0}]}
    tz = timezone(timedelta(hours=1))

    def settle(now, imp_kwh, imp_cost):
        state.set('tibber_last_update', now.isoformat())
        broker._settle_prior_slot(result, batt_soc=40, now=now, today_actuals={
            'imp_kwh': imp_kwh, 'imp_cost': imp_cost, 'exp_kwh': 0, 'exp_rev': 0})

    settle(datetime(2026, 12, 31, 23, 45, 1, tzinfo=tz), 66.0, 14.0)
    # Stale totals at the first cycle of the new day, reset by the next one.
    settle(datetime(2027, 1, 1, 0, 0, 2, tzinfo=tz), 66.5, 14.1)
    settle(datetime(2027, 1, 1, 0, 15, 1, tzinfo=tz), 0.5, 0.1)
    settle(datetime(2027, 1, 1, 0, 30, 1, tzinfo=tz), 1.0, 0.2)
    rows = [json.loads(line) for line in (tmp_path / 'ess-2027-01-01.ndjson').read_text().splitlines()
            if json.loads(line).get('kind') == 'settlement']
    reset = next(r for r in rows if r['slot_end'].startswith('2027-01-01T00:15'))
    assert reset['actual_cost'] is None and reset['actual_net_eur'] is None
    after = next(r for r in rows if r['slot_end'].startswith('2027-01-01T00:30'))
    assert after['actual_cost'] == pytest.approx(.1)
    assert all(r['actual_net_eur'] is None or abs(r['actual_net_eur']) < 1 for r in rows)


def test_cost_jump_without_matching_energy_is_rejected(monkeypatch, tmp_path):
    from test_energy_broker import DummyState
    from lib import energy_broker as broker, ess_cost_basis as basis

    state = DummyState({'c1_daily_yield': 0, 'c2_daily_yield': 0})
    monkeypatch.setattr(broker, 'STATE', state)
    monkeypatch.setattr(broker, 'retrieve_setting', lambda key: str(tmp_path) if key == 'HISTORY_DIR' else None)
    monkeypatch.setattr(broker, '_LAST_SLOT_PATH', str(tmp_path / 'snapshot.json'))
    monkeypatch.setattr(basis, '_path', lambda: str(tmp_path / 'basis.json'))
    result = {'control_action': 'IDLE', 'slot_duration_h': .25,
              'schedule': [{'price': .2, 'sell': .08, 'grid_energy': 0}]}
    tz = timezone(timedelta(hours=1))
    for minute, kwh, cost in ((0, 10.0, 2.0), (15, 10.5, -12.0)):
        now = datetime(2027, 1, 2, 10, minute, 1, tzinfo=tz)
        state.set('tibber_last_update', now.isoformat())
        broker._settle_prior_slot(result, batt_soc=40, now=now, today_actuals={
            'imp_kwh': kwh, 'imp_cost': cost, 'exp_kwh': 0, 'exp_rev': 0})
    row = [json.loads(line) for line in (tmp_path / 'ess-2027-01-02.ndjson').read_text().splitlines()][-1]
    assert row['actual_import_kwh'] == pytest.approx(.5)
    assert row['actual_cost'] is None
