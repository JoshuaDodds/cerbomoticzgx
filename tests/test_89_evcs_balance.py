"""Offline load-step replay and EVCS command readback tests."""
import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lib import evcs_balance as lb


def readings(**changes):
    values = {k: 0 for k in lb.PATHS}
    values.update(grid_up=1, meter_up=1, charger_up=1, StartStop=1,
                  SetCurrent=16, MinCurrent=6, MaxCurrent=16)
    values.update(changes)
    return values


def setup_meter(monkeypatch, **changes):
    client = Mock()
    client.publish.return_value.rc = 0
    bal = lb.Balancer("site", True, 25, client)
    clock = SimpleNamespace(now=100)
    monkeypatch.setattr(lb, "time", SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.now))
    bal._connect(client, None, None, 0)
    values = readings(**changes)

    def send(seconds=0, **updates):
        clock.now += seconds
        values.update(updates)
        for key, value in values.items():
            bal._message(client, None, SimpleNamespace(
                topic="N/site/" + lb.PATHS[key], retain=False,
                payload=json.dumps({"value": value}).encode()))
        return bal._evaluate(clock.now)

    def writes():
        return [(call.args[0].split("/")[-1], json.loads(call.args[1])["value"])
                for call in client.publish.call_args_list if call.args[0].startswith("W/")]

    return bal, send, writes, clock


def test_matched_phases_and_grid_charging():
    state = lb.capacity(readings(out1=20, ev1=15, out2=15.1, ev2=2, grid3=-9))
    assert state["limiting"] == 2 and state["allowed"] == 10
    assert state["phases"][0]["house"] == 5
    assert lb.capacity(readings(grid2=18, out2=3))["allowed"] == 6
    assert lb.capacity(readings(out3=18.01))["allowed"] == 0
    assert lb.capacity(readings(MaxCurrent=13.8))["allowed"] == 13
    assert lb.capacity(readings(MaxCurrent=32))["allowed"] == 24
    assert lb.capacity(readings(MaxCurrent=24, out2=2.2))["allowed"] == 21
    assert lb.capacity(readings(MaxCurrent=24), cap=19)["allowed"] == 19


def test_fast_cut_pause_and_authorized_recovery(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, ev1=16, out1=20)
    bal.startup = False
    send()
    send(1, out1=28)
    assert writes() == [("SetCurrent", 12)]
    send(1, SetCurrent=12, ev1=12, out1=24)
    send(1, out1=32)
    assert writes()[-1] == ("StartStop", 0)
    send(1, StartStop=0, ev1=0, out1=7)
    assert not bal.permit()
    send(11)
    assert writes()[-1] == ("StartStop", 0)
    assert not bal.permit()
    assert writes()[-1] == ("StartStop", 1)
    send(1, StartStop=1, ev1=12, out1=19)
    assert bal.permit()
    send(11)
    assert bal.permit()
    assert writes()[-1] == ("SetCurrent", 13)
    assert all(not c.kwargs["retain"] for c in bal.client.publish.call_args_list
               if c.args[0].startswith("W/"))


def test_restart_trims_high_setpoint_without_disabling_a_running_car(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, ev1=16, out1=20)
    send()
    assert writes() == [("SetCurrent", 12)]
    send(1, SetCurrent=12, ev1=12, out1=16)
    assert bal.permit()
    assert writes() == [("SetCurrent", 12)]


def test_fresh_limit_required_before_enable(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, StartStop=0, grid1=14)
    send()
    send(12)
    assert not bal.permit()
    assert writes() == [("SetCurrent", 10)]
    assert not bal.permit()
    send(1, SetCurrent=10)
    assert not bal.permit()
    assert writes()[-1] == ("StartStop", 1)


def test_lost_reduction_or_car_ignoring_limit_pauses(monkeypatch):
    for setpoint in (16, 10):
        bal, send, writes, clock = setup_meter(monkeypatch, ev2=16, out2=30)
        send()
        send(7, SetCurrent=setpoint)
        assert writes() == [("SetCurrent", 10), ("StartStop", 0)]


def test_disconnect_stale_and_replayed_values_never_authorize(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, SetCurrent=12)
    send()
    clock.now += 7
    assert not bal.permit()
    assert writes() == [("StartStop", 0)]
    bal._disconnect(None, None, 1)
    bal._connect(bal.client, None, None, 0)
    bal._message(None, None, SimpleNamespace(topic="N/site/" + lb.PATHS["grid1"],
                                            retain=True, payload=b'{"value":0}'))
    assert not bal.samples and not bal.permit()
    send(1, meter_up=0)
    assert writes()[-1] == ("StartStop", 0)


@pytest.mark.parametrize("current,other,expected", [
    (16, 0, [("SetCurrent", 12)]), (9, 0, []),
    (16, 15, [("SetCurrent", 9)]), (16, 20, [("StartStop", 0)]),
])
def test_exit_never_starts_or_raises(monkeypatch, current, other, expected):
    bal, send, writes, clock = setup_meter(monkeypatch, SetCurrent=current, out1=other)
    bal.startup = False
    send()
    bal.close()
    bal.close()
    assert writes() == expected
    assert not bal.permit()


def test_disabled_preview_never_writes(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, grid1=23)
    bal.enabled = False
    assert send()["allowed"] == 0
    bal.close()
    assert not writes()


@pytest.mark.skipif(not shutil.which("node"), reason="node unavailable")
def test_vehicle_balance_panel():
    subprocess.run(["node", "tests/js/evcs_balance.js"], check=True, timeout=15)


def test_live_maximum_changes_and_dashboard_delivery(monkeypatch):
    from frontend.live import MqttLive
    bal, send, writes, clock = setup_meter(monkeypatch, SetCurrent=12, MaxCurrent=24)
    state = send()
    assert state["allowed"] == bal.ceiling == 24
    state = send(1, MaxCurrent=9)
    assert writes() == [("SetCurrent", 9)]
    assert state["allowed"] == bal.ceiling == 9
    feed = MqttLive()
    feed._key_by_topic = {topic: key for key, topic in feed._build_topics("site").items()}
    feed._on_message(None, None, SimpleNamespace(topic=lb.STATUS, payload=json.dumps(state).encode()))
    assert feed.snapshot()["evcs_balance"]["allowed"] == 9


def test_explicit_stop_counters_pending_enable(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, StartStop=0, SetCurrent=10)
    send()
    send(11)
    assert not bal.permit()
    bal.cancel_enable()
    assert writes() == [("StartStop", 1), ("StartStop", 0)]
    send(1, StartStop=0)
    send(30)
    assert writes()[-1] == ("StartStop", 0)


@pytest.mark.parametrize("enabled", [False, True])
def test_log_once_at_start_and_keep_refresh_details_on_dashboard(monkeypatch, caplog, enabled):
    bal, send, writes, clock = setup_meter(monkeypatch, StartStop=0, SetCurrent=12)
    bal.enabled = enabled
    monkeypatch.setattr(lb.threading, "Thread", Mock())
    caplog.set_level("INFO")
    bal.start("test")
    # Drive real worker iterations through partial hydration and idle refresh.
    steps = iter(["grid1", "ev1", "complete", "done"])

    def tick(timeout):
        clock.now += 1
        step = next(steps)
        if step == "done":
            bal.closed = True
        elif step == "complete":
            send()
        else:
            bal.samples[step] = (0, clock.now)

    monkeypatch.setattr(bal.wake, "wait", tick)
    bal._run()
    reports = [json.loads(c.args[1]) for c in bal.client.publish.call_args_list
               if c.args[0] == lb.STATUS]
    assert len(reports) == 3 and reports[0]["reason"] != reports[-1]["reason"]
    assert reports[-1]["allowed"] == 16
    assert not writes()
    assert caplog.messages == [
        f"EvCharger [EVCS]: load balancing {'enabled' if enabled else 'disabled'}."
    ]


def test_log_only_new_current_requests(monkeypatch, caplog):
    bal, send, writes, clock = setup_meter(monkeypatch, SetCurrent=12, out2=15)
    caplog.set_level("INFO")
    send()
    send(2)  # Unconfirmed request retried without another info line.
    send(1, SetCurrent=9, ev2=9, out2=18)
    send(11)
    bal.permit()
    assert writes() == [("SetCurrent", 9), ("SetCurrent", 9), ("SetCurrent", 10)]
    assert len(caplog.messages) == 2
    assert "12 to 9 A" in caplog.messages[0]
    assert "9 to 10 A" in caplog.messages[1]


def test_change_only_topics_survive_quiet_interval_without_polling(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, SetCurrent=12)
    send()
    for elapsed in range(1, lb.REFRESH_TIMEOUT + 1):
        clock.now += 1
        for key in ("grid1", "out2"):
            bal._message(None, None, SimpleNamespace(
                topic="N/site/" + lb.PATHS[key], retain=False, payload=b'{"value":3}'))
        state = bal._evaluate(clock.now)
        if elapsed < lb.REFRESH_TIMEOUT:
            assert state["permitted"]
            assert not writes()
    assert not state["permitted"]
    assert writes() == [("StartStop", 0)]
    assert not any(c.args[0].startswith("R/") for c in bal.client.publish.call_args_list)


@pytest.mark.parametrize("live_key", ["out1", "grid2"])
def test_one_live_stream_cannot_mask_another_failing(monkeypatch, live_key):
    bal, send, writes, clock = setup_meter(monkeypatch, SetCurrent=12)
    send()
    clock.now += lb.PHASE_TIMEOUT
    bal.samples[live_key] = (2, clock.now)
    assert not bal.permit()
    assert writes() == [("StartStop", 0)]


def test_signed_ac_out_does_not_interrupt_charging(monkeypatch):
    bal, send, writes, clock = setup_meter(
        monkeypatch, out1=-0.27, grid1=-1.85, ev1=0, SetCurrent=12, MaxCurrent=24)
    state = send()
    assert state["allowed"] == 24 and state["permitted"]
    assert state["phases"][0]["house"] == 0
    assert not writes()
    # Net AC-out can be below branch draw. The other feeder still limits us.
    state = send(1, out1=-2, grid1=26, ev1=12)
    assert state["allowed"] == 10
    assert writes() == [("SetCurrent", 10)]
    assert send(1, ev1=-1)["reason"] == "Invalid EV meter current on L1"
    assert writes()[-1] == ("StartStop", 0)
