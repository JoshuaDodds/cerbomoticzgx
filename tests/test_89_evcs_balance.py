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


def setup_meter(monkeypatch, *, cap=24, reserve=0, **changes):
    client = Mock()
    client.publish.return_value.rc = 0
    bal = lb.Balancer("site", True, cap, client, ramp_reserve=reserve)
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
    state = lb.capacity(readings(out1=20, ev1=15, out2=15.1, ev2=2, grid3=-9), cap=24)
    assert state["limiting"] == 2 and state["allowed"] == 10
    assert state["phases"][0]["house"] == 5
    assert lb.capacity(readings(grid2=18, out2=3), cap=24)["allowed"] == 6
    assert lb.capacity(readings(out3=18.01), cap=24)["allowed"] == 0
    assert lb.capacity(readings(MaxCurrent=13.8), cap=24)["allowed"] == 13
    assert lb.capacity(readings(MaxCurrent=32), cap=24)["allowed"] == 24
    assert lb.capacity(readings(MaxCurrent=24, out2=2.2), cap=24)["allowed"] == 21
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
    assert writes()[-1] == ("SetCurrent", 13)
    send(1, SetCurrent=13)
    assert bal.permit()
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
    assert writes() == [("SetCurrent", 9), ("SetCurrent", 9), ("SetCurrent", 11)]
    assert len(caplog.messages) == 2
    assert "12 to 9 A" in caplog.messages[0]
    assert "9 to 11 A" in caplog.messages[1]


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


def phase_event(bal, clock, **updates):
    """Deliver only changed MQTT topics, leaving other sample times untouched."""
    for key, value in updates.items():
        path = (lb.PATHS | lb.OPTIONAL_PATHS)[key]
        bal._message(None, None, SimpleNamespace(
            topic="N/site/" + path, retain=False,
            payload=json.dumps({"value": value}).encode()))
    return bal._evaluate(clock.now)


def test_lagging_abb_does_not_restart_ramp_dwell(monkeypatch):
    bal, send, writes, clock = setup_meter(
        monkeypatch, SetCurrent=17, MaxCurrent=18, ev3=14.68, out3=18.2)
    bal.startup = False
    send()
    # Replay the L3 transition with simulated per-phase power at 230 V.
    for _ in range(3):
        clock.now += 4
        state = phase_event(bal, clock, volts3=230, watts3=15.55 * 230,
                            out3=20.82, grid3=19)
        assert state["allowed"] == 18 and state["abb_allowed"] == 17
        assert state["phases"][2]["house"] == 5.27
        assert state["phases"][2]["ev"] == 14.68
    assert bal.permit() and not writes()
    clock.now += 1
    state = phase_event(bal, clock, ev3=15.55)
    assert state["allowed"] == 18 and "abb_allowed" not in state
    assert writes() == [("SetCurrent", 18)]
    assert not bal.permit()  # Waiting for the new setpoint readback.


@pytest.mark.parametrize("feeder", ["grid1", "out1"])
def test_charging_start_and_house_step_during_meter_lag(monkeypatch, feeder):
    bal, send, writes, clock = setup_meter(monkeypatch, SetCurrent=12, out1=5)
    send()
    clock.now += 1
    state = phase_event(bal, clock, volts1=235, watts1=2350, out1=15)
    assert state["phases"][0]["house"] == 5
    assert not writes()
    state = phase_event(bal, clock, **{feeder: 26})
    assert state["allowed"] == 8
    assert writes() == [("SetCurrent", 8)]


def test_optional_phase_power_is_local_and_expires(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, SetCurrent=12, ev1=8, out1=18)
    send()
    clock.now += 1
    assert phase_event(bal, clock, watts1=2300)["allowed"] == 14
    assert phase_event(bal, clock, volts1=230)["allowed"] == 16
    assert phase_event(bal, clock, out2=11)["allowed"] == 13
    clock.now += lb.PHASE_TIMEOUT
    assert phase_event(bal, clock, out2=0, grid2=0)["allowed"] == 14
    assert not writes()


@pytest.mark.parametrize("phase", [1, 2, 3])
def test_battery_support_never_funds_a_higher_ev_limit(monkeypatch, phase):
    grid, out, ev = (f"{key}{phase}" for key in ("grid", "out", "ev"))
    bal, send, writes, clock = setup_meter(
        monkeypatch, SetCurrent=20, MaxCurrent=24, **{grid: 20, out: 30, ev: 20})
    bal.startup = False
    assert send()["allowed"] == 14
    assert writes() == [("SetCurrent", 14)]
    # Battery stops supplying 10 A once the car has responded.
    assert send(1, SetCurrent=14, **{out: 24, ev: 14, grid: 24})["allowed"] == 14
    send(11)
    assert bal.permit() and writes() == [("SetCurrent", 14)]


@pytest.mark.parametrize("feeder", ["grid1", "out2", "grid3"])
def test_high_abb_after_a_cut_cannot_mask_an_overload(monkeypatch, feeder):
    bal, send, writes, clock = setup_meter(
        monkeypatch, SetCurrent=12, MaxCurrent=24, **{"ev" + feeder[-1]: 20})
    send()
    clock.now += 1
    state = phase_event(bal, clock, **{feeder: 28})
    assert state["allowed"] == 8
    assert writes() == [("SetCurrent", 8)]


def test_pending_enable_cancelled_when_capacity_falls(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, StartStop=0, SetCurrent=12)
    send()
    send(11)
    assert not bal.permit()
    # Residual ABB reading from the previous charge cannot authorize a restart.
    assert send(1, grid2=16, ev2=10)["allowed"] == 8
    assert writes() == [("StartStop", 1), ("StartStop", 0)]


@pytest.mark.parametrize("phase", [1, 2, 3])
def test_dc_solar_zero_import_does_not_hide_ac_out_load(monkeypatch, phase):
    grid, out, ev = (f"{kind}{phase}" for kind in ("grid", "out", "ev"))
    bal, send, writes, clock = setup_meter(
        monkeypatch, SetCurrent=20, MaxCurrent=20, **{grid: 0, out: 24, ev: 20})
    bal.startup = False
    assert send()["allowed"] == 20
    assert not writes()
    # With PV still covering everything, another amp of house load requires a cut.
    assert send(1, **{out: 25})["allowed"] == 19
    assert writes() == [("SetCurrent", 19)]
    # After the reduction, losing all DC support needs no additional change.
    assert send(1, SetCurrent=19, **{out: 24, grid: 24, ev: 19})["allowed"] == 19
    assert writes() == [("SetCurrent", 19)]


def test_setpoint_echo_does_not_repeat_the_same_reduction(monkeypatch, caplog):
    # Reproduce the 12:03:05 cascade with the stationary 24.2 A sample.
    caplog.set_level("INFO")
    bal, send, writes, clock = setup_meter(monkeypatch, ev2=14.9, out2=24.2)
    bal.startup = False
    send()
    for _ in range(10):
        phase_event(bal, clock, SetCurrent=writes()[-1][1])
    assert writes() == [("SetCurrent", 14)]
    assert "L2 AC-out 24.20 A" in caplog.messages[-1]
    # The car's new draw may arrive before the next AC-out measurement.
    phase_event(bal, clock, ev2=14)
    phase_event(bal, clock, out2=23.3)
    assert writes() == [("SetCurrent", 14)]
    phase_event(bal, clock, out2=25)
    assert writes()[-1] == ("SetCurrent", 13)


def test_larger_load_during_reduction_and_timeout(monkeypatch, caplog):
    caplog.set_level("INFO")
    bal, send, writes, clock = setup_meter(monkeypatch, ev2=16, out2=26)
    bal.startup = False
    send()
    send(1, SetCurrent=14, out2=29)
    send(1, SetCurrent=11)
    assert writes() == [("SetCurrent", 14), ("SetCurrent", 11)]
    send(4)
    assert writes()[-1][0] == "SetCurrent"
    send(1)  # Six seconds after the overload became severe.
    assert writes()[-1] == ("StartStop", 0)
    assert "Phase current still above limit after reduction, L2 AC-out 29.00 A" in caplog.messages[-1]


@pytest.mark.parametrize("spare,step", [(12, 3), (6, 2), (1, 1)])
def test_proportional_ramp_only_during_authorized_session(monkeypatch, spare, step):
    bal, send, writes, clock = setup_meter(
        monkeypatch, SetCurrent=8, MaxCurrent=20, out1=24-spare, ev1=8)
    send()
    send(10)
    assert not writes()
    assert bal.permit()
    assert writes() == [("SetCurrent", 8+step)]
    send(1, SetCurrent=8+step, out1=10, ev1=8+step)
    send(9)
    assert len(writes()) == 2  # No additional permit() or Fleet command.
    bal.cancel_enable()
    send(11, SetCurrent=writes()[-1][1])
    assert len(writes()) == 2


def test_ramp_authority_expires_and_cannot_reenable(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, SetCurrent=8, out1=12, ev1=8)
    send()
    assert bal.permit()
    send(lb.RAMP_AUTH_SECONDS)
    send(1, StartStop=0)
    send(11)
    assert not writes()


def test_partial_electrical_response_uses_new_measurements_once(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, ev1=16, out1=26)
    bal.startup = False
    send()
    clock.now += 1
    phase_event(bal, clock, SetCurrent=14, ev1=14)
    assert writes() == [("SetCurrent", 14)]
    clock.now += 1
    phase_event(bal, clock, out1=25)
    phase_event(bal, clock, SetCurrent=13)
    assert writes() == [("SetCurrent", 14), ("SetCurrent", 13)]


def test_pending_cut_never_reverses_before_readback(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, ev1=16, grid1=28)
    bal.startup = False
    send()
    send(1, grid1=27)
    assert writes() == [("SetCurrent", 12)]
    send(1, grid1=27, out3=22, ev3=8)
    assert writes()[-1] == ("SetCurrent", 10)


def test_quiet_amps_with_live_feeder_power_and_real_telemetry_loss(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, SetCurrent=12, ev2=11, out2=19)
    send()
    for _ in range(3):
        clock.now += 4
        assert phase_event(bal, clock, out_w2=4400, grid_w2=4100)["permitted"]
    assert not writes()
    clock.now += lb.PHASE_TIMEOUT
    assert not phase_event(bal, clock, grid_w2=4101)["permitted"]
    assert writes() == [("StartStop", 0)]


def test_pending_meter_response_below_site_target_does_not_cycle_power(monkeypatch):
    bal, send, writes, clock = setup_meter(
        monkeypatch, SetCurrent=19, MaxCurrent=21, ev2=17.8, out2=23.53, ev3=18.9, out3=20)
    bal.startup = False
    send()
    send(6, out2=23.61)
    assert not writes()
    # Real excess still triggers an immediate cut, even within the estimate margin.
    send(1, out2=28.12)
    assert writes() == [("SetCurrent", 13)]
    send(1, out2=21.93, SetCurrent=13, ev2=12.8)
    send(6)
    assert writes() == [("SetCurrent", 13)]


def test_evcs_enable_waits_for_local_resume_and_ignores_ramping_abb_lag(monkeypatch):
    bal, send, writes, clock = setup_meter(
        monkeypatch, StartStop=0, SetCurrent=15, MaxCurrent=21, out3=6)
    bal.startup = False
    send()
    send(11)
    assert not bal.permit()
    send(1, StartStop=1)
    assert not bal.permit()
    for amps in (9.59, 12.11, 16.22, 18.18):
        clock.now += 1
        phase_event(bal, clock, out3=amps, grid3=amps, ev_power=4500)
    assert writes() == [("StartStop", 1)]
    send(1, ev3=12, out3=18.18)
    assert bal.permit()
    assert writes() == [("StartStop", 1)]
    send(1, out3=28)
    assert writes()[-1] == ("SetCurrent", 8)


def test_enable_wait_is_bounded_and_device_cap_is_always_enforced(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, StartStop=0, SetCurrent=12)
    send()
    send(11)
    assert not bal.permit()
    send(1, StartStop=1)
    assert not bal.permit()
    send(1, MaxCurrent=9)
    assert writes()[-1] == ("SetCurrent", 9)
    send(lb.ENABLE_SETTLE, SetCurrent=9)
    assert bal.permit()


def test_feeder_power_does_not_replace_missing_phase_currents(monkeypatch, caplog):
    bal, send, writes, clock = setup_meter(monkeypatch, SetCurrent=10, ev1=9, out1=16)
    caplog.set_level("INFO")
    send()
    clock.now += lb.REFRESH_TIMEOUT
    state = phase_event(bal, clock, grid_w1=3000, out_w1=3700, StartStop=1)
    assert not state["permitted"]
    assert "Missing GX telemetry" in state["reason"] and "grid1" in state["reason"]
    assert writes() == [("StartStop", 0)]
    assert "grid1" in caplog.messages[-1]


def test_charger_limit_reduction_still_requires_readback_below_site_target(monkeypatch, caplog):
    caplog.set_level("INFO")
    bal, send, writes, clock = setup_meter(monkeypatch, SetCurrent=16, ev2=15, out2=21)
    bal.startup = False
    send()
    send(1, MaxCurrent=15)
    assert writes() == [("SetCurrent", 15)]
    send(lb.RESPONSE_TIMEOUT - 1)
    assert writes()[-1] == ("SetCurrent", 15)
    send(1)
    assert writes()[-1] == ("StartStop", 0)
    assert "Missing SetCurrent acknowledgement" in caplog.messages[-1]
    assert "requested pilot=15" in caplog.messages[-1]
    assert "confirmed=16@" in caplog.messages[-1]


@pytest.mark.parametrize("cap,limit", [(25, 25), (22.8, 22), (18, 18)])
@pytest.mark.parametrize("path", ["grid", "out"])
def test_configured_budget_controls_headroom_and_overload(monkeypatch, cap, limit, path):
    key = path + "2"
    bal, send, writes, clock = setup_meter(
        monkeypatch, cap=cap, SetCurrent=12, MaxCurrent=32, ev2=12, **{key: limit})
    state = send()
    assert state["limit"] == state["maximum"] == limit
    assert state["allowed"] == 12 and not writes()
    send(1, **{key: limit + 1})
    assert writes() == [("SetCurrent", 11)]
    send(1, SetCurrent=11, ev2=11, **{key: limit})
    assert not bal.reducing


def test_configured_budget_respects_station_and_exit_limits(monkeypatch):
    bal, send, writes, clock = setup_meter(
        monkeypatch, cap=20, SetCurrent=14, MaxCurrent=14, ev1=14, out1=18)
    bal.startup = False
    assert send()["allowed"] == 14
    bal.samples["out1"] = (24, clock.now)
    bal.close()
    assert writes() == [("SetCurrent", 10)]


def test_ramp_survives_rounded_allowance_dips_and_reaches_live_max(monkeypatch):
    bal, send, writes, clock = setup_meter(
        monkeypatch, cap=25, SetCurrent=20, MaxCurrent=22, ev3=18.83, out3=22.5)
    bal.startup = False
    send()
    assert bal.permit()
    assert send(4, out3=23.2)["allowed"] == 20
    assert not writes()
    send(1, out3=22.5)
    assert writes() == [("SetCurrent", 21)]
    send(2, SetCurrent=21, ev3=20, out3=22.8)
    send(4)
    assert len(writes()) == 1
    send(1)
    assert writes()[-1] == ("SetCurrent", 22)
    send(1, SetCurrent=22, ev3=21, out3=27)
    assert writes()[-1] == ("SetCurrent", 19)


def test_real_headroom_loss_resets_ramp(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, SetCurrent=10, ev1=10, out1=20)
    send()
    assert bal.permit()
    send(4, grid2=23.5, ev2=10)
    send(1, grid2=13)
    assert not writes()
    send(4)
    assert writes() == [("SetCurrent", 11)]


def test_released_idle_station_reports_capacity_without_writes(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, cap=25, SetCurrent=14, out3=9)
    bal.startup = False
    send()
    bal.cancel_enable()
    assert send(1, out3=12.22)["allowed"] == 12
    assert not writes()
    assert not bal.permit()
    assert writes() == [("SetCurrent", 12)]


def test_delayed_startstop_refresh_does_not_interrupt_or_ramp_charge(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, SetCurrent=12, ev2=12, out2=18)
    send()
    confirmed = bal.samples["StartStop"]
    clock.now += lb.REFRESH_TIMEOUT + 1
    send()
    bal.samples["StartStop"] = confirmed
    assert not bal.permit()
    assert not writes()
    phase_event(bal, clock, StartStop=1)
    assert bal.permit()
    assert not writes()


def test_startstop_grace_keeps_reductions_and_has_a_deadline(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, cap=25, SetCurrent=12, ev2=12, out2=18)
    send()
    confirmed = bal.samples["StartStop"]
    clock.now += lb.REFRESH_TIMEOUT + 1
    send()
    bal.samples["StartStop"] = confirmed
    phase_event(bal, clock, out2=27)
    assert writes() == [("SetCurrent", 10)]
    phase_event(bal, clock, SetCurrent=10, ev2=10, out2=25)
    clock.now = confirmed[1] + lb.REFRESH_TIMEOUT + lb.STARTSTOP_GRACE
    # Metered draw still proves the station is on after the flag's own grace ends.
    phase_event(bal, clock, out2=24, grid2=20)
    assert writes()[-1] == ("SetCurrent", 10)
    phase_event(bal, clock, ev2=0)
    assert writes()[-1] == ("StartStop", 0)


def test_quarter_hour_block_with_delayed_abb_and_scheduled_end(monkeypatch):
    bal, send, writes, clock = setup_meter(
        monkeypatch, cap=25, reserve=1, MaxCurrent=22, StartStop=0, SetCurrent=15)
    bal.startup = False
    send()
    send(10)
    assert not bal.permit()
    send(1, StartStop=1)
    for amps in (12.87, 15.01, 17.82):
        clock.now += 1
        phase_event(bal, clock, out3=amps, grid3=amps)
        assert not bal.permit()
    assert writes() == [("StartStop", 1)]
    # Before the next ABB sample only the feeder sees the vehicle's rising draw.
    send(1, ev3=15, out3=18, grid3=18)
    assert bal.permit()
    for second in range(16, 900):
        pilot = bal.samples["SetCurrent"][0]
        if writes()[-1][0] == "SetCurrent":
            pilot = writes()[-1][1]
        house = 5 if 300 <= second < 600 else 3
        state = send(1, SetCurrent=pilot, ev3=pilot, grid3=pilot+house, out3=pilot+house)
        if second % 30 == 0:
            bal.permit()
        assert state["ramp_target"] <= 25 - house - 1
    assert [w for w in writes() if w[0] == "StartStop"] == [("StartStop", 1)]
    # The EV controller stops the vehicle at block end and revokes ramp authority.
    bal.cancel_enable()
    before = len(writes())
    send(1, StartStop=0, ev3=0, grid3=3, out3=3)
    send(30)
    assert writes()[before:] == []


def test_protective_resume_verifies_lower_pilot_before_enabling(monkeypatch, caplog):
    bal, send, writes, clock = setup_meter(
        monkeypatch, cap=25, reserve=1, SetCurrent=19, MaxCurrent=22, ev2=18, out2=25.23)
    bal.startup = False
    caplog.set_level("INFO")
    send()
    assert writes() == [("SetCurrent", 17)]
    send(6, SetCurrent=17, out2=25.42)
    assert writes()[-1] == ("SetCurrent", 17)
    send(lb.RESPONSE_TIMEOUT - 6)
    assert writes()[-1] == ("StartStop", 0)
    assert "Phase current still above limit" in caplog.messages[-1]
    assert "requested pilot=17" in caplog.messages[-1]
    assert "ABB=" in caplog.messages[-1]
    send(1, StartStop=0, ev2=0, out2=6)
    send(11)
    assert not bal.permit()
    assert writes()[-1] == ("SetCurrent", 12)
    assert not bal.permit()
    send(1, SetCurrent=12)
    assert not bal.permit()
    assert writes()[-1] == ("StartStop", 1)


@pytest.mark.parametrize("echo,response", [(6, 2), (7, 3), (13, 5)])
@pytest.mark.parametrize("peak,pilot,ev", [
    (25.14, 21, 19.8), (25.61, 22, 20.7), (25.52, 20, 18.7), (25.80, 20, 18.8)])
def test_marginal_overload_survives_slow_gx_echo(monkeypatch, echo, response, peak, pilot, ev):
    """Replay the 27 December pauses, all below 26 A while the cut was still in transit."""
    bal, send, writes, clock = setup_meter(
        monkeypatch, cap=25, reserve=1, SetCurrent=pilot, MaxCurrent=22, ev2=ev, out2=peak)
    bal.startup = False
    send()
    cut = writes()[-1][1]
    assert cut < pilot
    for _ in range(echo - 1):
        send(1)
    send(1, SetCurrent=cut)
    for _ in range(response - 1):
        send(1)
    lower = ev - (pilot - cut)
    send(1, ev2=lower, out2=peak - (pilot - cut))
    send(5)
    assert not [write for write in writes() if write[0] == "StartStop"]


@pytest.mark.parametrize("feeder", ["grid2", "out2"])
def test_severe_overload_still_pauses_after_six_seconds(monkeypatch, feeder):
    bal, send, writes, clock = setup_meter(
        monkeypatch, cap=25, SetCurrent=20, MaxCurrent=22, ev2=19, **{feeder: 27.6})
    bal.startup = False
    send()
    send(lb.ACK_TIMEOUT - 1)
    assert writes()[-1][0] == "SetCurrent"
    send(1)
    assert writes()[-1] == ("StartStop", 0)


@pytest.mark.parametrize("flag", ["silent", "null"])
def test_missing_startstop_never_interrupts_metered_delivery(monkeypatch, flag):
    """GX dropped StartStop twice on 27 December while all other topics refreshed."""
    bal, send, writes, clock = setup_meter(monkeypatch, cap=25, SetCurrent=12, ev2=11, out2=24)
    bal.startup = False
    send()
    for step in range(12):
        if step == 8:  # The flag has now expired; free capacity must not cause a ramp.
            phase_event(bal, clock, out2=16)
        clock.now += 5 if flag == "null" else 10
        for key in lb.PATHS:
            if key != "StartStop":
                bal._message(None, None, SimpleNamespace(
                    topic="N/site/" + lb.PATHS[key], retain=False,
                    payload=json.dumps({"value": bal.samples[key][0]}).encode()))
        if flag == "null":
            phase_event(bal, clock, StartStop=None)
        bal.permit()
    assert not writes()  # Neither paused nor ramped.
    assert bal.permit()
    phase_event(bal, clock, out2=27)
    assert writes() == [("SetCurrent", 9)]


def test_metered_draw_does_not_override_a_requested_pause(monkeypatch):
    bal, send, writes, clock = setup_meter(monkeypatch, cap=25, SetCurrent=12, ev2=11, out2=16)
    bal.startup = False
    send()
    send(1, out2=36)
    assert writes()[-1] == ("StartStop", 0)
    phase_event(bal, clock, StartStop=None, out2=16)
    assert not bal.permit()
    assert ("StartStop", 1) not in writes()
