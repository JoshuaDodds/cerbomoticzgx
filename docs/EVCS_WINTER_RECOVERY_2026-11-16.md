# EV charging recovery and Winter procurement — 16 November 2026

Branch: `fix/energy-control-reliability` (originally
`fix/evcs-telemetry-winter-procurement`).

## 28 November missed-charge follow-up

The job created at 22:46 on 27 November requested 50% by **12:00 local time**
on 28 November. Recorded current-slot plans allocated charging from 06:00
through 07:45, with more slots later that morning. EV power remained zero in
those early slots; substantial delivery first appears at 08:45 (9.464 kW).
The controller logged an accepted vehicle Start at 08:29, consistent with the
operator enabling the EVCS manually that morning. The Tesla onboard deadline
fallback was a separate 09:15/09:30-to-noon schedule, not the full optimized
service schedule.

The in-process logs cover startup at 22:44 through this investigation. They show
no EVCS enable requests and repeated Fleet recovery attempts. The 20-wake daily
cap was already reached by 05:58. Code inspection confirms two connected defects:

- Any active future job triggered recovery wakes while telemetry was unavailable,
  consuming the allowance before its actual charging slots.
- The local EVCS enable step lived behind the Fleet freshness gate. Once recovery
  failed, the controller returned without ever reaching the charger enable step.

The controller now prepares the EVCS before the Fleet refresh when charging is
authorized now and the cached vehicle state says home, plugged and not
supercharging. This local prerequisite does not depend on fresh Fleet data;
vehicle commands retain their existing freshness checks. Imperative Stop,
paused/expired/stale/unapplied plans and suppressed blocks cannot trigger this
preparation. Recovery wakes require a current authorized charge, rather than
merely an active future job. Existing rate limits and budget guards remain.

This evidence does not identify who originally disabled the charger: historical
EVCS switch observations were not recorded in the ESS history. Enabling the
switch is a request, not confirmation of delivered power.

A separate follow-up remains: the local configuration assumes 17 kW maximum,
16 kW expected delivery and 25 A vehicle current, whereas this morning's observed
power is about 9.5 kW and the operator previously limited the EVCS to 16 A.
These planning assumptions need alignment with the actual installation and
delivered power; otherwise deadline estimates remain optimistic even with the
enable bug fixed. No installer limit or live configuration was changed here.

Regression tests cover the stale-Fleet/disabled-EVCS path, preservation of Stop
and plan gates, and waiting until the actual block before spending recovery wakes.
Validation: 210 controller tests passed; the full `DEV=1 python -m pytest -s -q`
suite passed all 1,162 tests. Diff whitespace checks passed.
The service was observed read-only and was not restarted during this follow-up.

## EV charging

Previously the controller returned before its Fleet API fallback when the bridge
was disconnected or awaiting source hydration. An explicit manual grid charge or
active applied smart job can now engage the recovery path. Recovery is limited to
one attempt per five minutes, uses the existing API spend guard, and may wake the
vehicle. Fresh vehicle state is required before ordinary control continues after
an unavailable stream; the bridge is never falsely marked connected. Safety Stop
retains its existing priority. Fleet connectivity can legitimately disappear when
the car sleeps; absence of streaming must not permanently block a charging job.

During authorized charging, the controller requests EVCS instance 40 Manual mode
and StartStop=1, at most once per minute until observed enabled. These are
non-retained numeric MQTT writes on the existing Victron broker. It does not
change installer current limits, disable hardware protection, or substitute
EVCS lifetime energy for the ABB meter. Tesla still receives charge/current/limit
commands; actual power remains the delivery confirmation. An EVCS enable request
is not proof that the contactor or vehicle has started. There is no evidence in
the synced data identifying which external writer disabled the charger.

Reference: https://github.com/victronenergy/venus/wiki/dbus#evcharger

## Winter purchasing

The old global low-price quantile could exclude today's affordable refill when
much cheaper prices existed tomorrow, forcing household imports during today's
peak. Cheap opportunities are now identified per visible day, with at least one
opportunity from each day retained before the remaining five-window budget is
filled. Economic selection still accounts for losses, wear, forecast load,
reserve and the learned bounded error buffer. It does not mandate cycling when
buying directly is cheaper or when PV/current stored energy suffices.

The synchronized history records 56.37 kWh household consumption on 15 November
and 59.54 kWh grid imports costing EUR17.35, with only 0.026 kWh EV consumption.
On 16 November the record through 19:45 shows 39.06 kWh household consumption and
56.38 kWh imports costing EUR16.19. Charging a battery increases imports before
its later use; these daily figures do not establish net battery savings or a
like-for-like year comparison. No prior-year matched weather/occupancy data was
identified during this fix. The configured 35 kWh fallback is below the recorded
15 November load; the production per-slot forecasts should be reviewed against
settlements rather than blindly raising all purchases to that day's usage.

## Test run

After deployment, use Grid assist + Start for immediate manual charging, or an
applied smart job for scheduled charging. Expect EVCS enable requests when off,
bounded recovery logs during telemetry loss, then measured power confirmation.
The schedule is executed by the service; Tesla fallback synchronization is a
separate mechanism. A sleeping car is not evidence of a failed schedule transfer.
Verify charger availability, live power, charge limit and target progress before
relying on an unattended overnight job. This checkout has no live shared-memory
plan or MQTT observation session, so overnight hardware success is unverified.

## Live telemetry diagnosis later on 16 November

Read-only MQTT observation from the development machine succeeded. Retained raw
connectivity reports DISCONNECTED since 12 October at 23:18:02 UTC; the last
vehicle-data timestamp is 23:06 UTC that evening. No live Fleet signals arrived
in a 15-second observation. Bridge SYNCHRONIZED describes hydration of retained
source records, not a healthy current vehicle stream. The newer normalized
vehicle last-update time can come from Fleet REST fallback.

Read-only Fleet API telemetry configuration retrieval returned HTTP 200 and
`synced=true`, with the configured receiver on port 6443 and the expected
charging fields. The telemetry error endpoint reported repeated TCP connection
timeouts on 16 November around 18:57–18:59 UTC. A direct connection from this
machine also timed out before TLS, confirming receiver reachability failure at
that time. The operator subsequently reported an ISP address change and corrected
DNS. Receiver deployment logs were not available during the diagnosis.

Next infrastructure checks: verify the receiver listens on 6443, the internal
Service/load-balancer target and endpoints are healthy, and public TCP forwarding
and firewall rules reach that listener. Re-test public TCP/TLS, then confirm a
new raw connectivity event and live telemetry on MQTT. Do not reconfigure the
vehicle merely to hide an unreachable receiver. No vehicle commands, telemetry
configuration updates or MQTT control writes were made during this diagnosis.
