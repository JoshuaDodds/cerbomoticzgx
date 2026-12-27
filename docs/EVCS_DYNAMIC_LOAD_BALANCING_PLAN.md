# EVCS dynamic load balancing

## First iteration · December 2026

The Vehicle tab’s EVCS Load Balancer shows available amps per phase, the limiting
source, the EVCS setpoint and maximum, and household demand on the tightest
phase. Free current reflects the tighter of grid and AC-out before charger
limits and whole-amp rounding. Measured ABB currents show actual delivery.
The panel keeps the last readings visible during gaps and labels stale meter
data. Enable **Balance EVCS phase loads** in Configuration
(`EVCS_LOAD_BALANCING_ENABLED=True`) after checking the phase mapping. The
setting defaults off and requires a restart. With balancing off, the existing
charge controller still handles ordinary starts.

The installation has 3 × 25 A service. All household loads and the EVCS
are on inverter AC-out. PV and battery are DC-coupled, so zero grid import
can coincide with substantial AC-out demand. Do not rely on fuse time delay.
The **EV current ceiling (A/phase)** setting (`EV_CHARGER_MAX_AMPS`)
sets the combined house and EV target on each phase. It accepts 1–25 A,
rounded down to whole amps at startup. Restart after changing it. A setting
below the charger minimum prevents charging. The EVCS maximum is read
from the charger and can change. The service never writes MaxCurrent.
For example, with a 24 A site target, a 20 A EVCS maximum and 4 A of other demand on the
busiest phase, only 1 A remains to the 25 A rating when charging at 20 A.
At 5 A of other demand the controller requests at most 19 A, even with
zero grid import. The station maximum alone cannot reserve 5 A of spare
capacity after household loads.
The permitted equipment current must be verified independently before changing
that setting. A household target says nothing about the rating of the EV
circuit, cable, or pass-through path.

## Calculation and control

A dedicated MQTT client watches these N/ paths under the configured portal.
It subscribes without issuing read requests. The existing service keepalive
refreshes quiet GX values every 30 seconds. Retained startup samples are
ignored and disconnect clears observations. Startup logs the configured mode
once. The Vehicle panel summarizes the current state. Logs record command changes
and failures.

| Source | Path |
| --- | --- |
| Grid current, including ESS import | `system/0/Ac/Grid/L{1,2,3}/Current` |
| AC-out total including EV | `vebus/276/Ac/Out/L{1,2,3}/I` |
| Feeder activity | `system/0/Ac/Grid/L{1,2,3}/Power` and `vebus/276/Ac/Out/L{1,2,3}/P` |
| EVCS delivery | `evcharger/40/Ac/Power` |
| EV only | `acload/42/Ac/L{1,2,3}/Current` |
| Optional ramp measurements | `evcharger/40/Ac/L{1,2,3}/Power` and `acload/42/Ac/L{1,2,3}/Voltage` |
| Source status | `vebus/276/Ac/ActiveIn/Connected`, `acload/42/Connected`, `evcharger/40/Connected` |
| Charger | `evcharger/40/{Mode,StartStop,SetCurrent,MinCurrent,MaxCurrent}` |

For each phase, subtract the higher of grid and AC-out current from the configured target.
Add the EV current already included in that measurement, capped at the
confirmed station setpoint and zero while disabled at the EVCS. This keeps
an old high ABB reading from hiding an overload. With a 24 A target, if AC-out is 30 A, grid is
20 A and the EV is drawing its full 20 A setting, the target becomes 14 A
immediately, even while the battery supplies the difference. If headroom
disappears during an unconfirmed enable, the controller requests a pause.
Use the smallest remaining allowance across all phases, the live
EVCS maximum and EV_CHARGER_MAX_AMPS, rounded down to whole amps. Both grid and
AC-out readings can be negative. Export on one path never offsets a load on
the other path or another phase, and never increases the configured allowance.
The planner caps expected delivery by the equipment ceiling and existing
sustained-power setting. Momentary headroom does not rewrite future slots.

When EVCS phase power arrives ahead of ABB current, the balancer can use
watts divided by same-phase voltage to estimate a rise in EV draw. This
estimate is capped at the station setpoint and expires after six seconds
or on the next ABB current message. It can preserve the ramp timer, but
increases still require room in the ABB calculation. If AC-out changes
before both EV readings, a temporary reduction remains possible.

- After confirmed enable, give the EVCS up to 30 seconds to resume local
  delivery before requesting a Fleet start. During delivery, hold the checked
  setpoint while the meters settle, then ignore estimated cuts of up to 2 A
  when both feeders remain within target. Actual overload and equipment limits
  take precedence. An estimate alone cannot justify raising the setpoint.
- Reduce SetCurrent on a falling limit. A setpoint echo confirms receipt.
  It cannot confirm that demand fell. Keep the pre-cut EV current for each
  overloaded phase until the feeder recovers or a lower ABB reading and a
  subsequent feeder measurement show the response. A larger overload can
  still demand an immediate further reduction. Pause via StartStop if capacity
  is below the higher of 6 A and the device minimum. Also pause after six
  seconds of severe overload (more than 10% above the configured target) or
  equipment overcurrent, and after 30 seconds of a marginal overload or a missing
  reduction readback. On 27 December 2026 setpoints took about 4–7 seconds to echo
  through the GX, so a six-second limit paused charges at 25.1–25.8 A before the car
  could respond. Pause logs identify the cause and show the ceiling, requested and
  confirmed pilot, ABB currents and both feeders, with sample ages.
- Require fresh measurements and stable capacity before enabling. While a
  car draws current, the EV controller permits local MQTT increases for up
  to 30 seconds per authorization. Stop cancels permission. Initial enable still requires ten seconds
  of stable capacity. Starts and increases reserve 1 A per phase by default
  (`EVCS_RAMP_RESERVE_AMPS`). Recovery after a protective pause starts at
  the lower available setting, capped at 12 A or the device minimum if higher.
  An increase after enable requires a post-enable ABB delivery sample and
  observations from both feeders. During delivery, wait five seconds after setpoint readback
  with at least 1 A free on both feeders. A temporary dip in the rounded ABB
  allowance blocks increases without resetting that timer. When both the ABB
  and live capacity calculations permit it, increase by 1 A with 1–5 A spare, 2 A with 6–8 A spare,
  or 3 A with at least 9 A spare. Wait for setpoint readback between changes.
  Routine adjustments use local MQTT without Tesla API calls.
- The worker cannot start a car on its own. Only current authorization from
  manual, scheduled or surplus control may request enable. A protective pause
  preserves the job and Grid assist. Explicit Stop retains priority.
- A previously confirmed ON status can miss one extra GX refresh (30 seconds)
  if only StartStop is late. During that interval the controller can reduce
  current or pause. Beyond that, or if the flag is invalid, metered EV draw above
  0.5 A counts as evidence that the station is on. This permits reductions and pauses,
  never increases, and never overrides a requested pause. Without draw a missing flag
  still pauses. Other invalid values and disconnections take effect immediately.
- Missing or invalid data blocks increases. After startup hydration, unavailable
  measurements or lost source status request a pause when MQTT is reachable.
  Each of the grid and AC-out streams must deliver current or power within
  six seconds. Power indicates activity on that feeder only. All phase
  currents are still required. Unchanged individual values expire after 45 seconds, allowing one
  ordinary GX refresh plus jitter. MQTT arrival cannot prove sensor freshness.

## Restart and limitations

During orderly shutdown, request at most 12 A, respecting lower pending and
observed settings and current headroom. Request a pause if valid capacity is
unavailable or below the supported minimum. Never enable on exit. On startup
or reconnection, trim a high running setpoint before returning to normal
regulation. Reconcile from fresh device reports and existing charging intent.
The dashboard restart uses SIGTERM and the container supervisor forwards it.

Grid and AC-out must cover the relevant circuits. A lower rated shared
breaker, unmetered loads, or local generation masking load can invalidate
the configured budget. Verify protection ratings and phase mapping with the
installer. The station maximum must respect its own branch circuit.
The controller cannot guarantee a peak current or prevent all trips.

This is best effort. A process kill, host sleep, network loss or charger outage
can leave the last request applied. There is no independent watchdog in this
iteration. No Node-RED flow or custom GX installation is required. Keep native
overload and electrical protection active. A sudden appliance load may exceed
the operating target before the car responds.

## Supervised commissioning

1. Confirm all three sets of phases line up and EV current is included on
   AC-out. Compare the Vehicle panel with independent measurements at idle
   and under a known charge. Confirm the observed charger minimum and maximum.
2. With a conservative charger limit, verify real SetCurrent readback and ABB
   draw, including uneven loads, changes in ESS charging and reduced PV.
   Measure response latency and peak phase currents without intentionally
   overloading the installation. Increase margin if required.
3. Check protective pause and recovery, Stop during a pause, ordinary restart
   during a charge and recovery from stale data. Check both the car and meter.
   Compare delivered energy with the deadline estimate before overnight use.

### Public implementation references and boundaries

- [Node-RED: Load sharing for Victron EVCS](https://flows.nodered.org/flow/cff2380089ac5ca49b1e4a11e62a7811)
  uses the heaviest grid phase, measured EV current, duplicate-write suppression
  and pause/resume below minimum current. Its fixed limits and restart delay are
  installation-specific; do not copy them as validated settings for this house.
- [CerboGxDynamicLoadManagement](https://github.com/michaelradhuber/CerboGxDynamicLoadManagement)
  separates user intent from temporary pause and demonstrates a reserve band and
  telemetry fallback. Its independent maximum-phase subtraction, startup writes
  to MaxCurrent and fixed fallback allowance are not the proposed safety model.
  We need matched phase evidence, preserved installer caps and a proven fallback
  when capacity is unknown. Reference material is inspiration, not certification.
- [Victron EVCS setup manual](https://www.victronenergy.com/media/pg/EV_Charging_Station/en/setup,-configuration---operation.html)
  documents built-in overload protection, including current reduction and stop
  behavior. Verify this installation's model, firmware and settings rather than
  assuming no protection exists. Leave supported hardware protections enabled;
  this feature adds proactive balancing and observability.

No third-party flow source or raw research capture is copied into the project.
