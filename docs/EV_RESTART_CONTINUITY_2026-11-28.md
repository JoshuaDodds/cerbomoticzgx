# EV charge continuity across service restarts

## Corrected defects

Startup read bare keys such as `grid_charging_enabled` instead of their full
retained MQTT topics. It also restored Manual Start through a system topic,
although the actual command topic is `Tesla/vehicle0/control/charge_requested`.
Missing reads could overwrite retained intent with the default False. Control
workers started before restoration finished, creating a second opportunity to
interpret missing startup state as withdrawn authorization.

Startup now restores control intent before starting energy-control workers.
Retained False and zero are valid values, not missing data. Manual Start,
its timestamp and pending explicit Stop use their actual retained topics.
Grid assist is restored independently of process-local charging ownership.

The existing durable EV job and plan snapshot remain the source of scheduled
authorization. A new controller adopts an observed charge inside a valid block
without stopping and restarting it. Replanning commits the remaining contiguous
running scheduled block, rather than just its current quarter. Later separate
blocks remain available for optimization; updated capacity constraints and
completion/deadline checks still apply. Run Now is rebuilt chronologically,
preserving the headroom correction described in the forecast-recovery note.

Run Now plans now carry the durable `run_now_grid_assist_owned` flag. Cleanup
also reads that flag from the matching durable job, so older plan snapshots do
not incorrectly claim ownership of user-enabled Grid assist.

## Scope and validation

Restart alone does not revoke a valid charge. Explicit Stop, cancellation,
pause, target completion, deadline expiry and existing safety/eligibility
checks still take priority. This is not permission to adopt arbitrary Tesla
app/onboard charging outside controller-authorized conditions.

Tests cover canonical retained-topic restoration before workers, explicit
False/zero values, a new controller with no process-local ownership adopting
manual/scheduled/Run Now charging, commitment of a multi-quarter running block,
and preservation of user-owned Grid assist during cleanup. No live service
restart, vehicle command or configuration change was performed for validation.
An actual restart while charging remains the hardware acceptance test.

Validation passed: 352 targeted startup/controller/planner tests and all 1,170
tests in `DEV=1 python -m pytest -s -q`; `git diff --check` passed.

This preserves state across service-process restarts using the MQTT broker's
retained control state, the durable job and the existing plan snapshot. The
default plan snapshot remains in `/dev/shm`; a host reboot or replacement
container that loses that filesystem still requires a fresh plan. Broker
persistence must remain enabled for retained operator intent to survive a broker
restart.
