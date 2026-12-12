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

The installation has 3 × 25 A service and the charger behind inverter AC-out.
The operational target is 24 A on **each** phase. The EVCS maximum is read
from the charger and can change. The service never writes MaxCurrent.
The permitted equipment current must be verified independently before changing
that setting. A 24 A household target says nothing about the rating of the EV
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
| EV only | `acload/42/Ac/L{1,2,3}/Current` |
| Source status | `vebus/276/Ac/ActiveIn/Connected`, `acload/42/Connected`, `evcharger/40/Connected` |
| Charger | `evcharger/40/{Mode,StartStop,SetCurrent,MinCurrent,MaxCurrent}` |

For each phase, subtract the measured ABB current from the higher of grid
and AC-out current. Floor the non-EV estimate at zero. Subtract that estimate
from 24 A. Use the smallest remaining allowance across all phases, the live
EVCS maximum and EV_CHARGER_MAX_AMPS, rounded down to whole amps. Both grid and
AC-out readings can be negative. Export on one path never offsets a load on
the other path or another phase, and never increases the 24 A allowance.
The planner caps expected delivery by the equipment ceiling and existing
sustained-power setting. Momentary headroom does not rewrite future slots.

- Reduce SetCurrent on a falling limit. Check readback and measured ABB draw.
  Pause via StartStop if capacity is below the higher of 6 A and the device
  minimum, or if a reduction remains unconfirmed for six seconds.
- Require fresh measurements and stable capacity before enabling. Increase by
  at most 1 A per authorized control tick after at least ten seconds of spare
  capacity. Routine reductions use local MQTT without Tesla API calls.
- The worker cannot start a car on its own. Only current authorization from
  manual, scheduled or surplus control may request enable. A protective pause
  preserves the job and Grid assist. Explicit Stop retains priority.
- Missing or invalid data blocks increases. After startup hydration, unavailable
  measurements or lost source status request a pause when MQTT is reachable.
  Each of the grid and AC-out streams must deliver a phase event within six
  seconds. Unchanged individual values expire after 45 seconds, allowing one
  ordinary GX refresh plus jitter. MQTT arrival cannot prove sensor freshness.

## Restart and limitations

During orderly shutdown, request at most 12 A, respecting lower pending and
observed settings and current headroom. Request a pause if valid capacity is
unavailable or below the supported minimum. Never enable on exit. On startup
or reconnection, trim a high running setpoint before returning to normal
regulation. Reconcile from fresh device reports and existing charging intent.
The dashboard restart uses SIGTERM and the container supervisor forwards it.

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
