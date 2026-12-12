"""Local three-phase EVCS current control. Only the EV controller may authorize Start."""
import json
import logging
import math
import threading
import time

import paho.mqtt.client as mqtt

LIMIT = 24
MINIMUM = 6
FALLBACK = 12
FRESH = 6
DWELL = 10
STATUS = "Cerbomoticzgx/evcs/balance"
EVCS = "evcharger/40/"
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


def capacity(values, cap=LIMIT):
    """Use matching phases. Export never earns extra household capacity."""
    rows = []
    for i in range(1, 4):
        grid, out, ev = (values[f"{kind}{i}"] for kind in ("grid", "out", "ev"))
        if ev < 0 or ev > 32 or out < 0 or ev > out + 1:
            raise ValueError(f"Inconsistent L{i} readings")
        house = max(0, out - ev)
        base = max(house, grid - ev)
        rows.append(dict(grid=grid, out=out, ev=ev, house=round(house, 2),
                         available=max(0, LIMIT - base),
                         path="Grid" if grid > out else "AC-out"))
    worst = min(range(3), key=lambda i: rows[i]["available"])
    minimum = max(MINIMUM, math.ceil(values["MinCurrent"]))
    maximum = math.floor(min(LIMIT, cap, values["MaxCurrent"]))
    if minimum > maximum:
        raise ValueError("Incompatible EVCS limits")
    allowed = min(maximum, math.floor(rows[worst]["available"]))
    return dict(phases=rows, limiting=worst + 1, minimum=minimum, maximum=maximum,
                allowed=allowed if allowed >= minimum else 0)


class Balancer:
    def __init__(self, portal, enabled, cap, client=None):
        self.enabled = enabled
        self.cap = cap
        self.client = client or mqtt.Client()
        self.portal = portal
        self.topics = {f"N/{portal}/{path}": key for key, path in PATHS.items()}
        self.lock = threading.Lock()
        self.samples = {}
        self.wake = threading.Event()
        self.closed = False
        self.connected = False
        self.pending = {}
        self.startup = True
        self.recheck = self.report = self.rise = self.over = self.boot = None
        self.reason = ""
        self.ready_since = None
        self.ceiling = min(FALLBACK, cap)

    def start(self, host):
        self.client.on_connect = self._connect
        self.client.on_disconnect = self._disconnect
        self.client.on_message = self._message
        self.client.connect_async(host, 1883, keepalive=15)
        self.client.loop_start()
        threading.Thread(target=self._run, name="evcs-balance", daemon=True).start()

    def _connect(self, client, userdata, flags, rc):
        if rc:
            return
        client.subscribe([(topic, 0) for topic in self.topics])
        with self.lock:
            self.boot = time.monotonic()
            self.startup = True
            self.connected = True
            self.recheck = None
        self.wake.set()

    def _disconnect(self, client, userdata, rc):
        with self.lock:
            self.connected = False
            self.samples.clear()
            self.pending.clear()
            self.rise = self.over = self.ready_since = None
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
                    del self.pending[key]
        self.wake.set()

    def _write(self, key, value, now):
        # QoS 0 avoids replaying an old enable/increase after reconnect.
        previous = self.pending.get(key)
        if previous and previous[0] == value:
            retry = 2 if now - previous[2] < FRESH else 15
            if now - previous[1] < retry:
                return
        since = previous[2] if previous and previous[0] == value else now
        self.pending[key] = (value, now, since)
        if previous is None or value != previous[0]:
            logging.info("EVCS balance requested %s=%s", key, value)
        msg = self.client.publish(f"W/{self.portal}/{EVCS}{key}",
                                  json.dumps({"value": value}), qos=0, retain=False)
        if msg.rc:
            logging.warning("EVCS write failed for %s (rc=%s)", key, msg.rc)
        return msg

    def _evaluate(self, now, authorize=False):
        """Called under lock. Only a synchronous, current authorization can enable."""
        values = {k: v for k, (v, stamp) in self.samples.items() if 0 <= now - stamp <= FRESH}
        state = dict(enabled=self.enabled, limit=LIMIT, setpoint=values.get("SetCurrent"),
                     permitted=False, timestamp=time.time())
        if not self.connected or self.closed:
            return dict(state, reason="Controller offline")
        if self.recheck is None or now - self.recheck >= 2:
            self.recheck = now
            for key, path in PATHS.items():
                if key not in self.samples or now - self.samples[key][1] >= 1:
                    self.client.publish(f"R/{self.portal}/{path}", "")
        active = values.get("StartStop") == 1
        try:
            missing = PATHS.keys() - values.keys()
            if missing:
                raise ValueError("Waiting for fresh " + ", ".join(sorted(missing)))
            if any(values[k] != 1 for k in ("grid_up", "meter_up", "charger_up")):
                raise ValueError("Grid, EV meter or charger disconnected")
            if values["StartStop"] not in (0, 1) or not 0 <= values["SetCurrent"] <= 32:
                raise ValueError("Invalid EVCS state")
            state.update(capacity(values, self.cap))
        except ValueError as exc:
            self.rise = self.ready_since = None
            if (self.enabled and (not missing or now - self.boot >= FRESH)
                    and (values.get("StartStop") != 0 or "StartStop" in self.pending)):
                self._write("StartStop", 0, now)
            return dict(state, reason=str(exc))

        self.ceiling = state["maximum"]
        target = state["allowed"]
        current = values["SetCurrent"]
        if not self.enabled:
            return dict(state, reason="Balancing disabled")
        if values["Mode"] != 0:
            self.rise = self.ready_since = None
            if active or "StartStop" in self.pending:
                self._write("StartStop", 0, now)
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
        if draw > target + 0.5:
            if self.over is None:
                self.over = now
        else:
            self.over = None
        pending = self.pending.get("SetCurrent")
        failed = (pending and now - pending[2] >= FRESH and current > target)
        if not target or failed or (self.over is not None and now - self.over >= FRESH):
            self.rise = self.ready_since = None
            if failed and not active:
                self.pending.pop("SetCurrent", None)
            if active or "StartStop" in self.pending:
                self._write("StartStop", 0, now)
            return dict(state, reason="Below minimum current" if not target else "Reduction unconfirmed")
        if self.pending.get("StartStop", (None,))[0] == 0:
            self._write("StartStop", 0, now)
            return dict(state, reason="Waiting for pause confirmation")
        if self.ready_since is None:
            self.ready_since = now
        if not active and not authorize:
            self.rise = None
            return dict(state, reason="Available if charging starts")
        if self.rise is None or target <= current:
            self.rise = now
        if current < state["minimum"] and not authorize:
            if active:
                self._write("StartStop", 0, now)
            return dict(state, reason="Invalid charging setpoint")
        if current > target or current < state["minimum"] or (pending and pending[0] > target):
            request = min(target, max(state["minimum"], math.floor(current)))
            self._write("SetCurrent", request, now)
            self.rise = now
            return dict(state, reason="Verifying current limit")
        if pending:
            if now - pending[2] >= FRESH:
                self.pending.pop("SetCurrent")
                self.rise = now
            return dict(state, reason="Waiting for current readback")
        if not active:
            if now - self.ready_since >= DWELL:
                self._write("StartStop", 1, now)
            return dict(state, reason="Waiting for stable capacity and authorization")
        if "StartStop" in self.pending:
            return dict(state, reason="Waiting for pause confirmation")
        if current < target and now - self.rise >= DWELL and authorize and draw > 0.5:
            self._write("SetCurrent", min(target, math.floor(current) + 1), now)
            self.rise = now
        return dict(state, permitted=True, reason="Limited by household load" if target < self.ceiling
                    else "Capacity available")

    def cancel_enable(self):
        """Counter an unconfirmed enable when the operator explicitly stops."""
        with self.lock:
            if (self.connected and self.enabled and not self.closed
                    and self.pending.get("StartStop", (None,))[0] == 1):
                self._write("StartStop", 0, time.monotonic())

    def permit(self):
        with self.lock:
            return self._evaluate(time.monotonic(), authorize=True)["permitted"]

    def _run(self):
        while True:
            self.wake.wait(0.5)
            self.wake.clear()
            with self.lock:
                if self.closed:
                    return
                now = time.monotonic()
                try:
                    state = self._evaluate(now)
                    if state["reason"] != self.reason:
                        self.reason = state["reason"]
                        logging.info("EVCS balance: %s", self.reason)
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
                state = {k: v for k, (v, t) in self.samples.items() if now - t <= FRESH}
                try:
                    if self.pending.get("StartStop", (None,))[0] == 1:
                        raise ValueError
                    if any(state[k] != 1 for k in ("grid_up", "meter_up", "charger_up")):
                        raise ValueError
                    limit = capacity(state, self.cap)["allowed"]
                    target = min(FALLBACK, limit, state["SetCurrent"],
                                 self.pending.get("SetCurrent", (LIMIT,))[0])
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
