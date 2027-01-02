"""Local three-phase EVCS current control. Only the EV controller may authorize Start."""
import json
import logging
import math
import threading
import time

import paho.mqtt.client as mqtt

MAX_CONFIGURED_AMPS = 25
MINIMUM = 6
FALLBACK = 12
# GX sends changes plus a full refresh on the existing 30 s service keepalive.
# Allow quiet values to span a refresh, but detect loss of the phase stream fast.
REFRESH_TIMEOUT = 45
STARTSTOP_GRACE = 30  # One extra GX refresh for a previously confirmed enable.
PHASE_TIMEOUT = 6
ACK_TIMEOUT = 6
# A setpoint takes about 4-7 s to echo through the GX and the car then needs a few more
# seconds to respond. Let that finish for a marginal excess. A severe one keeps ACK_TIMEOUT.
RESPONSE_TIMEOUT = 30
SEVERE_OVERLOAD = 1.10
ENABLE_DWELL = 10
RAMP_DWELL = 5
ENABLE_SETTLE = 30  # Allow local EVCS negotiation and ABB phase reporting.
RAMP_AUTH_SECONDS = 30  # One EV controller interval. Never authorizes Start.
STATUS = "Cerbomoticzgx/evcs/balance"
EVCS = "evcharger/40/"
OPTIONAL_PATHS = {
    "ev_power": EVCS + "Ac/Power",
    **{f"grid_w{i}": f"system/0/Ac/Grid/L{i}/Power" for i in range(1, 4)},
    **{f"out_w{i}": f"vebus/276/Ac/Out/L{i}/P" for i in range(1, 4)},
    **{f"watts{i}": EVCS + f"Ac/L{i}/Power" for i in range(1, 4)},
    **{f"volts{i}": f"acload/42/Ac/L{i}/Voltage" for i in range(1, 4)},
}
# Watts change more often than rounded amps on the same GX feeder.
PHASE_STREAMS = tuple(
    tuple(f"{kind}{unit}{i}" for i in range(1, 4) for unit in ("", "_w"))
    for kind in ("grid", "out")
)
PATHS = {
    **{f"{kind}{i}": path.format(i) for kind, path in (
        ("grid", "system/0/Ac/Grid/L{}/Current"),
        ("out", "vebus/276/Ac/Out/L{}/I"),
        ("ev", "acload/42/Ac/L{}/Current"),
    ) for i in range(1, 4)},
    "grid_up": "vebus/276/Ac/ActiveIn/Connected",
    "meter_up": "acload/42/Connected",
    "charger_up": EVCS + "Connected",
    **{key: EVCS + key for key in ("Mode", "StartStop", "SetCurrent", "MinCurrent", "MaxCurrent")},
}


def capacity(values, cap=MAX_CONFIGURED_AMPS, reducing=None):
    """Use matching phases. Export never earns extra household capacity."""
    cap = min(MAX_CONFIGURED_AMPS, math.floor(cap))
    rows = []
    for i in range(1, 4):
        grid, out, ev = (values[f"{kind}{i}"] for kind in ("grid", "out", "ev"))
        if ev < 0 or ev > 32:
            raise ValueError(f"Invalid EV meter current on L{i}")
        # Grid and VE.Bus AC-out are signed, independently sampled net flows.
        # Neither must exceed the EV branch draw. Export cannot add headroom.
        house = max(0, out - ev)
        # AC-out covers loss of inverter support. Grid also sees ESS charging.
        # An older ABB reading above the setpoint must never hide an excess
        # on either feeder. A stopped EV earns no credit on the next start.
        headroom = cap - max(grid, out)
        credit = min(ev, values["SetCurrent"]) if values["StartStop"] else 0
        # A SetCurrent echo changes the pilot before the car responds. Keep
        # the pre-cut reference on overloaded phases so each extra amp of
        # demand is subtracted once, never once per MQTT acknowledgement.
        if reducing and i in reducing and headroom < 0:
            credit = reducing[i][0]
        rows.append(dict(grid=grid, out=out, ev=ev, credit=credit, house=round(house, 2),
                         available=max(0, min(cap, credit + headroom)),
                         path="Grid" if grid > out else "AC-out"))
    worst = min(range(3), key=lambda i: rows[i]["available"])
    minimum = max(MINIMUM, math.ceil(values["MinCurrent"]))
    maximum = math.floor(min(cap, values["MaxCurrent"]))
    if minimum > maximum:
        raise ValueError("Incompatible EVCS limits")
    allowed = min(maximum, math.floor(rows[worst]["available"]))
    return dict(phases=rows, limiting=worst + 1, minimum=minimum, maximum=maximum,
                evcs_max=values["MaxCurrent"], configured_max=cap,
                allowed=allowed if allowed >= minimum else 0)


class Balancer:
    def __init__(self, portal, enabled, cap, client=None, *, ramp_reserve=1):
        self.enabled = enabled
        self.cap = min(MAX_CONFIGURED_AMPS, math.floor(cap))
        try:
            self.ramp_reserve = min(self.cap, max(0, int(ramp_reserve)))
        except (ValueError, TypeError, OverflowError):
            logging.warning("EVCS: invalid ramp reserve; using 1 A per phase.")
            self.ramp_reserve = 1
        self.resume_after_pause = False
        self.client = client or mqtt.Client()
        self.portal = portal
        self.topics = {f"N/{portal}/{path}": key for key, path in (PATHS | OPTIONAL_PATHS).items()}
        self.lock = threading.Lock()
        self.samples = {}
        self.wake = threading.Event()
        self.closed = False
        self.connected = False
        self.pending = {}
        self.last_pilot_request = None
        self.startup = True
        self.hydrated = False
        self.report = self.rise = self.over = self.severe = self.boot = None
        self.ready_since = None
        self.ramp_until = 0
        self.enabled_at = None
        self.released = False
        self.reducing = {}
        self.ceiling = min(FALLBACK, self.cap)

    def start(self, host):
        self.client.on_connect = self._connect
        self.client.on_disconnect = self._disconnect
        self.client.on_message = self._message
        self.client.connect_async(host, 1883, keepalive=15)
        self.client.loop_start()
        threading.Thread(target=self._run, name="evcs-balance", daemon=True).start()
        logging.info("EvCharger [EVCS]: load balancing %s.",
                     "enabled" if self.enabled else "disabled")

    def _connect(self, client, userdata, flags, rc):
        if rc:
            return
        client.subscribe([(topic, 0) for topic in self.topics])
        with self.lock:
            self.boot = time.monotonic()
            self.hydrated = False
            self.startup = True
            self.connected = True
            self.report = None
        self.wake.set()

    def _disconnect(self, client, userdata, rc):
        with self.lock:
            self.connected = False
            self.ramp_until = 0
            self.reducing.clear()
            self.enabled_at = None
            self.samples.clear()
            self.pending.clear()
            self.last_pilot_request = None
            self.rise = self.over = self.severe = self.ready_since = None
        self.wake.set()

    def _message(self, client, userdata, msg):
        key = self.topics.get(msg.topic)
        if not key or msg.retain:
            return
        try:
            value = json.loads(msg.payload)["value"]
            if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
                raise ValueError
        except (ValueError, KeyError, TypeError, OverflowError):
            value = None
        with self.lock:
            if value is None:
                self.samples.pop(key, None)
            else:
                self.samples[key] = (value, time.monotonic())
                if key in self.pending and self.pending[key][0] == value:
                    if key == "SetCurrent":
                        self.rise = self.samples[key][1]
                    if key == "StartStop" and value == 1:
                        self.resume_after_pause = False
                        self.enabled_at = self.samples[key][1]
                    del self.pending[key]
                if key == "StartStop" and value == 0:
                    self.enabled_at = None
        self.wake.set()

    def _write(self, key, value, now, reason=""):
        if key == "StartStop" and value == 0:
            self.ramp_until = 0
            self.reducing.clear()
            if reason:
                self.resume_after_pause = True
        # QoS 0 avoids replaying an old enable/increase after reconnect.
        previous = self.pending.get(key)
        if previous and previous[0] == value:
            retry = 2 if now - previous[2] < ACK_TIMEOUT else (
                ACK_TIMEOUT if key == "SetCurrent" else 15)
            if now - previous[1] < retry:
                return
        since = previous[2] if previous and previous[0] == value else now
        self.pending[key] = (value, now, since)
        msg = self.client.publish(f"W/{self.portal}/{EVCS}{key}",
                                  json.dumps({"value": value}), qos=0, retain=False)
        if msg.rc:
            logging.warning("EVCS write failed for %s (rc=%s)", key, msg.rc)
        elif previous is None or value != previous[0]:
            detail = f" ({reason})" if reason else ""
            if key == "SetCurrent":
                self.last_pilot_request = (value, now)
                logging.info("EvCharger [EVCS]: requested current change from %g to %g A per phase%s.",
                             self.samples[key][0], value, detail)
            elif key == "StartStop":
                if value == 0 and reason:
                    def reading(key):
                        sample = self.samples.get(key)
                        return f"{sample[0]:g}@{now - sample[1]:.1f}s" if sample else "missing"
                    pilot = self.last_pilot_request
                    requested = f"{pilot[0]:g}@{now - pilot[1]:.1f}s" if pilot else "none"
                    abb = "/".join(reading(f"ev{i}") for i in range(1, 4))
                    feeders = " ".join(
                        f"{kind}=" + "/".join(reading(f"{kind}{i}") for i in range(1, 4))
                        for kind in ("grid", "out"))
                    detail += (f" ceiling={self.cap:g} A; requested pilot="
                               f"{requested}; confirmed={reading('SetCurrent')}; "
                               f"ABB={abb}; {feeders} (A@age)")
                logging.info("EvCharger [EVCS]: requested charging %s%s.",
                             "enable" if value else "pause", detail)
            elif key == "Mode":
                logging.info("EvCharger [EVCS]: requested Manual mode.")
        return msg

    def _phase_deadline(self):
        """Both grid and AC-out must still be sending phase measurements."""
        return min(max((self.samples[k][1] for k in stream if k in self.samples),
                       default=self.boot) for stream in PHASE_STREAMS) + PHASE_TIMEOUT

    def _observations(self, now):
        """Keep unchanged values across a normal GX refresh interval."""
        return {k: v for k, (v, stamp) in self.samples.items()
                if 0 <= now - stamp < REFRESH_TIMEOUT}

    def _capacity(self, values, now):
        """Bridge a rising EV load between ABB updates using same-phase real power."""
        if not values["StartStop"]:
            self.reducing.clear()
            return capacity(values, self.cap)
        for i, (credit, sent) in tuple(self.reducing.items()):
            # If ABB reports a partial response, pair it with the next
            # limiting feeder sample before recalculating the residual cut.
            feeder = max((f"grid{i}", f"out{i}"), key=values.get)
            amps, stamp = self.samples[f"ev{i}"]
            if values[feeder] <= self.cap or (
                    amps < credit and sent < stamp <= self.samples[feeder][1]):
                del self.reducing[i]
        measured = capacity(values, self.cap, self.reducing)
        adjusted = {}
        for i in range(1, 4):
            ev, watts = f"ev{i}", f"watts{i}"
            volts = values.get(f"volts{i}", 0)
            if watts not in values or not 200 <= volts <= 260:
                continue
            stamp = self.samples[watts][1]
            if stamp <= self.samples[ev][1] or now - stamp >= PHASE_TIMEOUT:
                continue
            # P/V is the active component of current. Never infer a rise
            # from a command alone, or extrapolate beyond its readback.
            amps = values[watts] / volts
            if values[ev] < min(amps, values["SetCurrent"]) and amps <= 32:
                adjusted[ev] = min(amps, values["SetCurrent"])
        if not adjusted:
            return measured
        state = capacity(values | adjusted, self.cap, self.reducing)
        state["abb_allowed"] = measured["allowed"]
        for row, original in zip(state["phases"], measured["phases"]):
            row["ev"] = original["ev"]
        return state

    @staticmethod
    def _reason(state, reason):
        phase = state["limiting"]
        row = state["phases"][phase - 1]
        return f"{reason}, L{phase} {row['path']} {max(row['grid'], row['out']):.2f} A"

    def _evaluate(self, now, authorize=False):
        """Called under lock. Only a synchronous, current authorization can enable."""
        state = dict(enabled=self.enabled, limit=self.cap,
                     permitted=False, timestamp=time.time())
        if not self.connected or self.closed:
            return dict(state, reason="Controller offline")
        values = self._observations(now)
        state["setpoint"] = values.get("SetCurrent")
        # A quiet StartStop bit can miss a keepalive while current measurements
        # continue. Its last confirmed ON may support reductions only.
        last_enable = self.samples.get("StartStop")
        delayed_enable = (
            "StartStop" not in values and self.hydrated
            and last_enable is not None and last_enable[0] == 1
            and now - last_enable[1] < REFRESH_TIMEOUT + STARTSTOP_GRACE
            and "StartStop" not in self.pending
        )
        # GX can stop reporting StartStop for over a minute while every other topic refreshes.
        # Metered draw proves the station is on, so an absent flag must not end a live charge.
        # As with a delayed refresh, this supports reductions and pauses but never increases.
        drawing = (
            "StartStop" not in values and self.hydrated
            and self.pending.get("StartStop", (None,))[0] != 0
            and any(values.get(f"ev{i}", 0) > 0.5 for i in range(1, 4))
        )
        if delayed_enable or drawing:
            values["StartStop"] = 1
        try:
            if now >= self._phase_deadline():
                quiet = [name for name, stream in zip(("Grid", "AC-out"), PHASE_STREAMS)
                         if not any(k in values and now - self.samples[k][1] < PHASE_TIMEOUT
                                    for k in stream)]
                raise ValueError("Phase telemetry unavailable on " + ", ".join(quiet))
            missing = PATHS.keys() - values.keys()
            if missing:
                raise ValueError("Missing GX telemetry " + ", ".join(sorted(missing)))
            self.hydrated = True
            if any(values[k] != 1 for k in ("grid_up", "meter_up", "charger_up")):
                raise ValueError("Grid, EV meter or charger disconnected")
            if values["StartStop"] not in (0, 1) or not 0 <= values["SetCurrent"] <= 32:
                raise ValueError("Invalid EVCS state")
            state.update(self._capacity(values, now))
        except ValueError as exc:
            self.rise = self.ready_since = None
            hydrating = (
                not self.hydrated and now - self.boot < REFRESH_TIMEOUT
                and now < self._phase_deadline()
                and not any(values.get(k) == 0 for k in ("grid_up", "meter_up", "charger_up"))
            )
            if (self.enabled and not hydrating
                    and (values.get("StartStop") != 0 or "StartStop" in self.pending)):
                self._write("StartStop", 0, now, str(exc))
            return dict(state, reason=str(exc))

        active = values["StartStop"] == 1
        self.ceiling = state["maximum"]
        target = state["allowed"]
        current = values["SetCurrent"]
        ramp_target = min(target, max(0, math.floor(
            min(row["available"] for row in state["phases"]) - self.ramp_reserve)))
        if ramp_target < state["minimum"]:
            ramp_target = 0
        state["ramp_target"] = ramp_target
        if not active:
            target = ramp_target
            if self.resume_after_pause:
                target = min(target, max(FALLBACK, state["minimum"]))
            self.ramp_until = 0
        if not self.enabled:
            return dict(state, reason="Balancing disabled")
        if values["Mode"] != 0:
            self.rise = self.ready_since = None
            if active or "StartStop" in self.pending:
                self._write("StartStop", 0, now, "not in Manual mode")
            elif authorize:
                self._write("Mode", 0, now)
            return dict(state, reason="Waiting for Manual mode")

        # On boot and reconnect, do not restore an old high setpoint. Keep a
        # lower limit intact and let later authorized ticks ramp up normally.
        if self.startup:
            if current > FALLBACK and state["minimum"] <= FALLBACK:
                target = min(target, FALLBACK)
            else:
                self.startup = False
        draw = max(row["ev"] for row in state["phases"])
        peak = max(max(row["grid"], row["out"]) for row in state["phases"])
        overloaded = peak > self.cap
        settling = self.enabled_at is not None and now - self.enabled_at < ENABLE_SETTLE
        # The newly enabled pilot was already checked against idle headroom.
        # A rising AC-out with delayed ABB updates must not undo that decision.
        # During delivery, keep small estimate changes from chasing the pilot.
        # Never use this allowance to raise current or mask measured overload.
        delivering = draw > 5 or values.get("ev_power", 0) > 250
        if authorize:
            self.released = False
        if (self.released and not self.startup and not delivering and draw < 1
                and not self.pending and not overloaded and current <= self.ceiling):
            self.rise = self.over = self.severe = None
            return dict(state, reason="Available if charging starts")
        settling_with_capacity = settling and target >= state["minimum"]
        if (active and (delivering or settling_with_capacity) and not self.startup and not overloaded
                and current <= self.ceiling and current > target
                and (settling or current - target <= 2)):
            target = current
        if overloaded or draw > self.ceiling + 0.5:
            if self.over is None:
                self.over = now
        else:
            self.over = None
        if peak > self.cap * SEVERE_OVERLOAD or draw > self.ceiling + 0.5:
            if self.severe is None:
                self.severe = now
        else:
            self.severe = None
        pending = self.pending.get("SetCurrent")
        failed = (pending and pending[0] < current and current > target
                  and now - pending[2] >= RESPONSE_TIMEOUT)
        overdue = (
            (self.over is not None and now - self.over >= RESPONSE_TIMEOUT)
            or (self.severe is not None and now - self.severe >= ACK_TIMEOUT)
        )
        if not target or failed or overdue:
            self.rise = self.ready_since = None
            if failed and not active:
                self.pending.pop("SetCurrent", None)
            if not target:
                reason = "Below minimum current"
            elif failed:
                reason = "Missing SetCurrent acknowledgement"
            elif overloaded:
                reason = "Phase current still above limit after reduction"
            else:
                reason = "Vehicle current still above ceiling"
            if active or "StartStop" in self.pending:
                self._write("StartStop", 0, now, self._reason(state, reason))
            return dict(state, reason=reason)
        if self.pending.get("StartStop", (None,))[0] == 0:
            self._write("StartStop", 0, now)
            return dict(state, reason="Waiting for pause confirmation")
        if self.pending.get("StartStop", (None,))[0] == 1 and current > target:
            self.ready_since = self.rise = None
            self._write("StartStop", 0, now, self._reason(state, "capacity changed during enable"))
            return dict(state, reason="Capacity changed during enable")
        if self.ready_since is None:
            self.ready_since = now
        if not active and not authorize:
            self.rise = None
            return dict(state, reason="Available if charging starts")
        # Time actual feeder headroom. Rounding the ABB allowance back to
        # the present setpoint blocks a step, but need not restart this timer.
        if self.rise is None or draw <= 0.5 or peak + 1 > self.cap or self.over is not None:
            self.rise = now
        if current < state["minimum"] and not authorize:
            if active:
                self._write("StartStop", 0, now, "invalid charging setpoint")
            return dict(state, reason="Invalid charging setpoint")
        if current > target or current < state["minimum"] or (pending and pending[0] > target):
            request = min(target, max(state["minimum"], math.floor(current)))
            if pending and state["minimum"] <= pending[0] < current:
                # A less restrictive update must not undo an in-flight cut.
                request = min(request, pending[0])
            if active and request < current:
                for i, row in enumerate(state["phases"], 1):
                    if max(row["grid"], row["out"]) > self.cap:
                        self.reducing.setdefault(i, (row["credit"], now))
            cause = ("startup limit" if target < state["allowed"] else
                     "equipment limit" if target == self.ceiling else "phase capacity")
            self._write("SetCurrent", request, now, self._reason(state, cause))
            self.rise = now
            return dict(state, reason="Verifying current limit")
        if delayed_enable or drawing:
            self.rise = self.ready_since = None
            # Outside the short refresh grace, metered delivery is the enable evidence. Report
            # it so a long GX gap cannot hold up the EV controller's own supervision.
            return dict(state, permitted=not delayed_enable,
                        reason="Waiting for EVCS enable readback")
        if pending:
            if now - pending[2] >= ACK_TIMEOUT:
                self.pending.pop("SetCurrent")
                self.rise = now
            return dict(state, reason="Waiting for current readback")
        if not active:
            if now - self.ready_since >= ENABLE_DWELL:
                self._write("StartStop", 1, now)
            return dict(state, reason="Waiting for stable capacity and authorization")
        if "StartStop" in self.pending:
            return dict(state, reason="Waiting for pause confirmation")
        if settling and not delivering:
            # Give the vehicle time to resume locally before spending a Fleet
            # start command. A silent car still gets normal recovery afterwards.
            return dict(state, reason="Waiting for EVCS delivery")
        # Keep the dwell clock through an ABB lag, but require measured
        # headroom before actually commanding the next whole amp.
        if authorize:
            self.ramp_until = now + RAMP_AUTH_SECONDS
        delivery_confirmed = self.enabled_at is None or (
            any(self.samples[f"ev{i}"][1] >= self.enabled_at and row["ev"] > 0.5
                for i, row in enumerate(state["phases"], 1))
            and all(any(self.samples[k][1] >= self.enabled_at for k in stream if k in self.samples)
                    for stream in PHASE_STREAMS)
        )
        spare = math.floor(min(ramp_target, state.get("abb_allowed", target)) - current)
        if (spare > 0 and delivery_confirmed and now - self.rise >= RAMP_DWELL and now < self.ramp_until
                and self.over is None and draw > 0.5):
            step = min(3, max(1, spare // 3))
            self._write("SetCurrent", math.floor(current) + step, now)
            self.rise = now
        return dict(state, permitted=True, reason="Limited by household load" if target < self.ceiling
                    else "Capacity available")

    def cancel_enable(self):
        """Revoke increases and counter an enable still in flight."""
        with self.lock:
            self.released = True
            self.ramp_until = 0
            if (self.connected and self.enabled and not self.closed
                    and self.pending.get("StartStop", (None,))[0] == 1):
                self._write("StartStop", 0, time.monotonic())

    def permit(self):
        with self.lock:
            return self._evaluate(time.monotonic(), authorize=True)["permitted"]

    def _run(self):
        timeout = None
        while True:
            # New observations wake us immediately. Timeouts only supervise
            # silence, command delivery and dashboard liveness, never read GX.
            self.wake.wait(timeout)
            self.wake.clear()
            with self.lock:
                if self.closed:
                    return
                now = time.monotonic()
                timeout = None
                if self.connected:
                    timeout = 1 if self.pending or self.over is not None else 5
                    remaining = self._phase_deadline() - now
                    if remaining > 0:
                        timeout = min(timeout, remaining)
                try:
                    state = self._evaluate(now)
                    if self.connected and (self.report is None or now - self.report >= 1):
                        self.client.publish(STATUS, json.dumps(state), retain=False)
                        self.report = now
                except (ValueError, TypeError, RuntimeError, OSError) as exc:
                    logging.error("EVCS balance failed: %s", exc)
                    if self.enabled and self.connected:
                        self._write("StartStop", 0, now)

    def close(self):
        """Never enable or increase charging on exit, even with a write in flight."""
        msg = None
        with self.lock:
            if self.closed:
                return
            self.closed = True
            self.wake.set()
            if self.enabled and self.connected:
                now = time.monotonic()
                try:
                    state = self._observations(now)
                    if now >= self._phase_deadline():
                        raise ValueError
                    if self.pending.get("StartStop", (None,))[0] == 1:
                        raise ValueError
                    if any(state[k] != 1 for k in ("grid_up", "meter_up", "charger_up")):
                        raise ValueError
                    limit = capacity(state, self.cap)["allowed"]
                    target = min(FALLBACK, limit, state["SetCurrent"],
                                 self.pending.get("SetCurrent", (self.cap,))[0])
                    if target < max(MINIMUM, state["MinCurrent"]):
                        raise ValueError
                except (KeyError, ValueError):
                    msg = self._write("StartStop", 0, now)
                else:
                    if state["SetCurrent"] > target or "SetCurrent" in self.pending:
                        msg = self._write("SetCurrent", target, now)
        try:
            if msg is not None and not msg.rc:
                msg.wait_for_publish(timeout=1)
                if not msg.is_published():
                    logging.warning("EVCS exit command did not leave the MQTT client")
            elif self.enabled and not self.connected:
                logging.warning("EVCS disconnected, cannot apply exit limit")
        finally:
            self.client.disconnect()
            self.client.loop_stop()


controller = None
