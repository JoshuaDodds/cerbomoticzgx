# Future iteration: dynamic EV charging load balancing

Status: implementation proposal, recorded 16 November 2026. No live load-balancing
control is introduced by this document.

Suggested implementation branch: `feature/evcs-dynamic-load-balancing`, based on
the tested/merged EVCS recovery work. Keep this separate from
`fix/energy-control-reliability` while the current charging fixes are tested.

Reminder prompt: “Implement docs/EVCS_DYNAMIC_LOAD_BALANCING_PLAN.md on its own
branch, starting with observational validation and replay.”

## Goal and installation constraints

Charge at the highest currently safe rate while respecting each phase of the
3 x 25 A grid connection, the EV circuit, inverter/pass-through limits and any
shared downstream feeder. Preserve charging deadlines as far as physical capacity
allows. Availability and protection take precedence over cheap charging slots.
A 16 A EV cap alone leaves only 9 A per phase for all other grid-supplied loads.
It cannot guarantee that a household load step will not trip protection.

Keep EVCS hardware overload protection and all electrical protective devices
active. Software is an additional demand-control layer; it cannot guarantee
breaker protection through communication loss, controller failure, or sudden
load steps. Verify breaker/cable ratings, phase mapping and supply topology with
the installer before commissioning control. Do not automatically raise the
current operator-configured 16 A EVCS maximum.

## Evidence available now

Read-only MQTT observation on 16 November confirmed:

- EVCS instance 40: MaxCurrent=16 A, SetCurrent=16 A, MinCurrent=6 A,
  Mode=0 (Manual), StartStop=1, Status=3 (Charged), actual current/power zero.
- System grid phase currents are available. A previous active-charge observation
  reached about 23.6 A on one phase with roughly 11.8 kW delivered to the car.
- ABB instance 42 supplies individual EV phase currents and lifetime energy.
- The Victron active-input limit was observed as 25 A.
- Runtime files exist locally: `/dev/shm/cerbo_ai_plan.json`,
  `/dev/shm/cerbo_ev_charge_plan.json`, `/dev/shm/cerbo_state.db`.
  Read SQLite using a read-only connection. These are snapshots, not a replacement
  for timestamped live measurements. Current testing runs from this repository.

## Measurements and controls

Use the configured portal ID in these topic templates:

| Purpose | MQTT path |
|---|---|
| Grid measurement per phase | `N/<portal>/system/0/Ac/Grid/L{1,2,3}/Current` |
| Actual EV phase currents | `N/<portal>/acload/42/Ac/L{1,2,3}/Current` |
| Actual EV power | `N/<portal>/evcharger/40/Ac/Power` |
| EVCS limits and state | `N/<portal>/evcharger/40/{MinCurrent,MaxCurrent,SetCurrent,Current,Mode,StartStop,Status}` |
| Inverter input constraint | `N/<portal>/vebus/276/Ac/ActiveIn/CurrentLimit` |
| Dynamic EV current request | `W/<portal>/evcharger/40/SetCurrent` |
| Charging permit/pause | `W/<portal>/evcharger/40/StartStop` |

Also discover and commission the actual inverter per-phase AC input/output
currents, overload/temperature alarms, grid availability and any separate main
meter. Instance IDs above are current installation evidence, not universal IDs.
Check measurement placement: a meter downstream of EV/house branches cannot
protect an upstream service it does not measure. Treat import/export sign,
phase order, units, true RMS versus active current and power factor explicitly.
Record local receive timestamps for every required signal. Retained replay alone
must not count as a fresh sample. Observe update cadence, latency and skew before
choosing final freshness thresholds.

## Controller architecture

1. Add a small pure calculation module returning a safe EV amp ceiling, permit
   state and reason from an immutable timestamped measurement snapshot.
2. Run a bounded, lightweight background reconciliation loop, initially targeting
   one calculation per second if the observed meter cadence supports it. Never
   block MQTT capture, the ESS optimizer, or Tesla command handling. Coalesce old
   samples rather than accumulating an unbounded queue.
3. Introduce one EVCS actuator owner. Manual Start, smart blocks and PV control
   supply authorization and a desired amp ceiling; the balancer only restricts
   them. Every EVCS enable/write path, including `_ensure_evcs_enabled`, must
   respect the balancer permit. Manual Start cannot override a protective pause.
4. Use non-retained numeric writes with deduplication, request/acknowledgement
   tracking and bounded retries. Observed SetCurrent is acknowledgement of a
   setpoint, not proof of actual load reduction; verify ABB/EVCS delivery too.
5. Adjust local EVCS current for routine balancing, avoiding repeated billable
   Tesla amp commands. Retain Fleet for vehicle charge limit, start/stop and
   existing safety escalation. Do not alter EVCS MaxCurrent as the dynamic knob.

## Headroom calculation and state machine

- For each protected phase, calculate available EV capacity from the commissioned
  breaker/inverter limit minus a safety margin and the measured non-EV demand.
  For aligned import-current measurements, an initial approximation is
  `I_non_EV = max(0, I_grid_import - I_EV_actual)` and
  `I_EV_safe = min_over_phases(I_limit - margin - I_non_EV)`.
  Validate this against real RMS measurements; scalar subtraction is not an
  exact model for mixed power factors or import/export conditions.
- Use actual EV draw, never requested amps, to subtract the existing EV load.
  Cap the result by operator EV limit, observed hardware MaxCurrent, cable/car
  capability and every relevant upstream/downstream constraint. A balanced
  three-phase car is limited by the busiest phase, not average phase current.
- Battery grid charging and other controllable loads consume headroom too.
  Do not assume temporary battery/PV support will persist. Evaluate loss of PV
  or battery assistance conservatively; shed EV first in the initial scope.
  Coordinating ESS charge power can be a later explicit priority policy.
- Round the permitted current down to supported amp increments. If less than
  EVCS MinCurrent is safely available, pause; never request an unsupported 0–5 A
  charge. Resume only after all phases have sustained adequate headroom.
- Reduce promptly on overload or falling headroom; increase gradually after a
  stable dwell period. Commission the margin, deadband, decrease response and
  increase ramp from measured latency/load steps. Initial shadow examples may
  use a 2–3 A reserve margin, 1 A steps and a 10–30 second increase dwell; these
  are test parameters, not established safe installation settings.
- Model states explicitly: disabled/shadow, authorized, limited, paused for
  capacity, stale telemetry, command unconfirmed, grid unavailable, fault.
  Stale/missing/incoherent data must prevent increases and cause a bounded
  conservative reduction or pause. Never silently revert to full rate.
- On restart require fresh measurements before enabling charge. A controller
  crash can leave a prior EVCS setpoint applied: identify a verified hardware
  timeout or independent GX watchdog before unattended dynamic control. A timer
  inside the same failed process is insufficient. Keep hardware protection and
  the conservative static maximum as independent layers.

## Planning and operator feedback

The smart planner must incorporate the commissioned sustainable charge ceiling,
then compare actual delivered energy with the deadline throughout the job.
A curtailed block should replan remaining energy into later available slots and
warn early if the target is no longer feasible. Never promise a charged car from
requested power alone. Distinguish a locally executed schedule from a Tesla
fallback schedule and expose acknowledgement for each.

Show desired current, allowed current, measured EV current, phase headroom,
limiting phase, sample ages, pause reason and recovery state. Log state changes
and bounded reminders; add timestamped history sufficient to reconstruct trips
without logging credentials or vehicle location. Expose only a few validated
operator settings: enabled/shadow mode, service limit, safety margin and EV cap;
keep control tuning internal until evidence requires operator adjustment.

## Implementation and validation sequence

1. Map all EVCS writers, verify electrical topology and sample freshness, and
   capture a bounded observational trace while normal house loads vary. Store
   temporary research captures outside the repo and remove after synthesis.
2. Build the pure controller and meaningful numbered regression tests: phase
   imbalance; fast household load steps; delayed/no ack; stale/out-of-order and
   retained data; partial phase loss; negative/export current; PV/battery drop;
   EV ramp lag; 6 A pause/resume; manual Stop priority; restart and watchdog;
   conflicts between scheduled charging, EVCS enable and protective pause.
3. Replay measured scenarios in shadow mode, checking each phase against its
   commissioned limit and realistic response delay. Compare maximum overshoot,
   time over limit, delivery energy and predicted deadline completion.
4. Add actuator integration tests with mocked MQTT; verify bounded writes, no
   Tesla-command storm, no enable during a protective pause, and no changes to
   hardware safety limits. Run targeted tests and `DEV=1 python -m pytest -s -q`,
   plus CI-default configuration validation.
5. Commission under supervision with a deliberately conservative cap, controlled
   household loads and a local emergency stop. Confirm physical current reduces
   and resumes before overnight trials. Validate the independent watchdog.
6. Enable by explicit deployment only after replay and supervised checks. Roll
   back to the static 16 A cap plus hardware protection if validation fails; do
   not disable overload protection or reset installer maxima.

Acceptance: one control owner; no stale-data increases; bounded response and
writes; preserved manual/smart intent through protective pauses; delivered-energy
progress visible; all commissioning constraints satisfied. Hardware breakers
remain the final protection. Quantify achieved charging rate and observed peak
phase currents before claiming improved safety or overnight reliability.

Reference for EVCS controls and overload behavior:
https://github.com/victronenergy/venus/wiki/dbus#evcharger
https://www.victronenergy.com/media/pg/EV_Charging_Station/en/setup,-configuration---operation.html
