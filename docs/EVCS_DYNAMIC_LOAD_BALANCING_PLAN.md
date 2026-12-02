# Future iteration: dynamic EV charging load balancing

Status: design review, updated 2 December 2026. This draft contains the proposed
implementation and acceptance criteria only. No live load-balancing control or
device writes are introduced. Installation/deployment answers are recorded below;
awaiting design review before implementation.

Implementation branch: `feature/evcs-dynamic-load-balancing`, based on `staging`
after merging EVCS/ESS recovery PR #53. Target the feature draft PR at `staging`.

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
  increase ramp from measured latency/load steps. Initial offline replay cases may
  use a 2–3 A reserve margin, 1 A steps and a 10–30 second increase dwell; these
  are test parameters, not established safe installation settings.
- Model states explicitly: disabled, authorized, limited, paused for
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
operator settings: enabled, service limit, safety margin and EV cap;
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
3. Replay measured scenarios offline, checking each phase against its
   commissioned limit and realistic response delay. Compare maximum overshoot,
   time over limit, delivery energy and predicted deadline completion.
4. Add actuator integration tests with mocked MQTT; verify bounded writes, no
   Tesla-command storm, no enable during a protective pause, and no changes to
   hardware safety limits. Run targeted tests and `DEV=1 python -m pytest -s -q`,
   plus CI-default configuration validation.
5. Commission under supervision with a deliberately conservative cap, controlled
   household loads and a local emergency stop. Confirm physical current reduces
   and resumes before overnight trials. Validate the independent watchdog.
6. Enable by explicit deployment only after replay and supervised checks. Pause
   charging if validation fails and safe headroom cannot be established; a static
   16 A EV cap does not protect the shared 25 A supply by itself. Do not disable
   overload protection or reset installer maxima.

Acceptance: one control owner; no stale-data increases; bounded response and
writes; preserved manual/smart intent through protective pauses; delivered-energy
progress visible; all commissioning constraints satisfied. Hardware breakers
remain the final protection. Quantify achieved charging rate and observed peak
phase currents before claiming improved safety or overnight reliability.

Reference for EVCS controls and overload behavior:
https://github.com/victronenergy/venus/wiki/dbus#evcharger
https://www.victronenergy.com/media/pg/EV_Charging_Station/en/setup,-configuration---operation.html

## December design review: implementation order

1. **Verify measurement placement and timing.** Confirm whether EVCS is on
   AC-out or grid-side, the meter covering the main fuses, EV branch protection,
   and phase alignment. Observe grid/house/ABB measurements during charging and
   load steps. Validate current sign, RMS/active-current semantics and update
   cadence before selecting freshness and response limits. Total household
   watts alone cannot protect an individual 25 A phase.
2. **Implement one pure per-phase capacity calculation.** Subtract the measured
   EV contribution on each matching phase, reserve the configured margin, and
   choose the smallest available phase allowance. Combine limits from all
   commissioned protected feeders. Keep EVCS MaxCurrent=16 A as the ceiling;
   use SetCurrent for dynamic requests. Do not rely on transient battery/PV
   support to guarantee post-loss fuse headroom. Account for ESS charging too.
3. **Implement the local event-driven control path.** A dedicated lightweight
   MQTT subscriber updates a bounded latest-value cache and signals a worker.
   Keep this path independent of optional Domoticz HTTP forwarding, Fleet wake
   delays and the 15-minute optimizer. Evaluate reductions on incoming events;
   use a periodic health tick for silence detection. Increase slowly only after
   sustained spare capacity. Pause below the supported minimum rather than
   issuing an invalid low current. Measure total sensor-to-car response latency.
4. **Integrate charging authority once.** Route every EVCS enable/current command
   through one actuator coordinator. The charge controller owns user/schedule
   intent; the balancer owns the safety ceiling and temporary pause. A balancing
   pause must not clear the job or Grid assist, and `_ensure_evcs_enabled` must
   not undo it. Explicit Stop always wins. Store intent across restart, require
   fresh capacity evidence before increases, and do not unconditionally stop a
   healthy ongoing session merely because the service restarted.
5. **Verify commands and failure behavior.** Set a safe current before enabling;
   verify EVCS readback and subsequent ABB current reduction. Bound retries and
   escalate to pause if the vehicle does not reduce demand. Stale/partial or
   disconnected telemetry prohibits increases and leads to a protective pause
   when trustworthy capacity cannot be established. Specify an independent
   always-on watchdog or verified device-side timeout: a stopped/sleeping process
   cannot execute its own fallback. Do not raise installer limits.
6. **Expose useful feedback and correct planning assumptions.** Show each phase's
   demand/headroom, measured EV draw, requested/allowed current, limiting reason,
   and measured delivery progress. Feed sustainable delivery into deadline
   estimates without turning every current fluctuation into an optimizer replan
   or a Tesla API command. Warn if household demand alone exceeds a protected
   limit; pausing the EV cannot cure that condition.
7. **Validate, then commission.** Use synthetic tests plus offline replay, real
   controller integration tests, the full CI-compatible suite and dashboard
   checks. Test imbalance, phase mapping, PV/ESS loss, sensor skew, missing phases,
   lost acknowledgements, MQTT disconnect, process death, restart, manual Stop
   and pause/resume ownership. Under supervision, measure current response before
   unattended use. This feature is intended to actively regulate when enabled;
   no unattended runtime shadow mode is planned.

### Confirmed installation and proposed failure protection

On 2 December the operator confirmed EVCS is behind Victron AC-out, with
25 A-per-phase protection and separate EV/house load measurements mapped in
`lib/constants.py`. The requested operating target is 24 A per phase for total
house AC load including EVCS. Apply both grid-input and AC-out constraints; do
not substitute one for the other. Verify meter coverage and phase alignment
during implementation. Keep the existing 16 A EVCS installer maximum.

Treat 24 A as a proposed ceiling, not permission to sustain 26–27 A because brief
excursions previously succeeded. A 1 A margin cannot absorb every oven/HVAC step
during measurement and vehicle response delay. Commission conservatively and
increase the reserve if measured response requires it; do not assume a fuse trip
curve from its nominal rating.

Production runs as an always-on service in the local Kubernetes cluster; the
laptop is for testing. Kubernetes restart alone cannot change an EVCS setpoint
while the controller is unavailable. Proposed independent protection: a small
GX watchdog or verified equivalent device-side timeout, with a non-retained
heartbeat lease renewed only after a healthy measurement/control cycle. On lease
expiry, inhibit enable and pause EVCS. An old heartbeat must not restore permit.
Resume only with fresh measurements, renewed lease and still-valid charging
intent. Explicit Stop continues to win. Avoid independent competing writers:
the local actuator gate must enforce watchdog expiry ahead of all controller
enable requests. Confirm GX deployment support before selecting implementation.

Test controller death, broker/network failure and GX restart. A watchdog using
the same failed MQTT path may also lose its ability to stop charging; prefer a
verified local/direct EVCS control path or device-side fail-safe. If neither is
available, explicitly document the remaining failure mode and do not claim
unattended fail-safe protection. Hardware protection remains necessary.

### Read-only bus observation on 2 December

A 20-second subscription observed `system/0/Ac/Grid/L{1,2,3}/Current`, system
ActiveIn and Consumption phase currents, ABB instance 42 phase currents, and
EVCS instance 40 state/limits. EVCS reported MaxCurrent=16 A, MinCurrent=6 A,
SetCurrent=14 A, Mode=0, StartStop=0, Status=0 and zero EV current. No commands
were published. These are point-in-time observations, not commissioning results.

Grid phase updates varied considerably: 14, 3 and 15 messages respectively;
ABB and unchanged EVCS values appeared only in the initial burst. A short idle
capture does not establish a safe freshness timeout or distinguish change-only
publication from a stalled sensor. A non-retained GX replay is not necessarily a
new physical sample. Source health/connection evidence and under-load cadence
must be checked. Meter placement cannot be inferred merely from topic names.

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
