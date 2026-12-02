# Sleep/reconnection accounting and Tibber recovery — 23 November 2026

## Confirmed incident

The service recorded a gap from 01:30 to 08:43. Its first resumed SoC was still
5.4%, followed seven seconds later by 49.5%. The 08:45 settlement incorrectly
booked 5.4% → 49.2% in 77 seconds with zero import/PV measurements. Grouping that
with the next quarter-hour produced the visible 5% → 46% hourly jump.

Tibber cumulative imports stayed at 3.632 kWh until 16:45, then caught up to
50.529 kWh at 16:55. Those unchanged readings were not evidence of zero energy
use. Unobserved autonomous charging versus a battery SoC correction cannot be
distinguished from this history. The old accounting interpreted the unexplained
SoC increase as free charging, reducing the stored unit cost from EUR0.408825 to
EUR0.044871/kWh.

## Changes

- Tibber's live-feed entrypoint is now an async coroutine, matching the existing
  `asyncio.run` caller. It uses the library's async websocket lifecycle directly.
- A wall-clock watchdog cancels a feed without fresh measurements for 180 seconds
  (checked every 10 seconds), including time spent asleep. Cleanup closes the old
  websocket and removes this service's callback before the existing main-loop
  backoff reconnects. A Tibber failure no longer publishes a whole-service
  shutdown request.
- Provider timestamps must be timezone-aware and no more than 120 seconds old.
  Up to 30 seconds of provider clock lead is tolerated. Duplicate, out-of-order,
  stale and far-future samples cannot keep the watchdog alive.
  `Tibber/home/energy/day/last_update` retains the human-readable local format
  `YYYY-MM-DD HH:MM:SS`. The separate `last_update_source` topic preserves the
  timezone-qualified provider timestamp for settlement freshness checks.
- Optional Domoticz reporting runs off the async receive loop, with bounded
  connection/read timeouts and no HTTP retries for these updates.
- Settlement requires fresh grid-counter timestamps at both endpoints. A stale
  endpoint, a service gap, physically impossible SoC movement, or an impossible
  grid-counter increment marks the interval incomplete. Energy/cost values are
  unknown, excluded from learning and cost-basis updates. The new observation
  becomes the next baseline, allowing valid accounting to resume.
- The cost-basis tracker independently refuses to treat a positive SoC increase
  unsupported by measured import/PV as free energy. It preserves the prior unit
  cost while reconciling quantity.
- Historical timeline reads apply gap/discontinuity checks to existing records.
  Legacy unchanged counters after an observed gap remain unknown until updates
  resume. This is deliberately conservative: old histories lack source timestamps.
  Hour totals with incomplete measurements and invalid SoC transitions display
  as unknown. Raw history remains unchanged.

No outage reserve, charging policy, or device protection was changed.

## 24 November follow-up: reconnect loop and display regression

A direct read-only subscription received measurements about 2.4 seconds ahead
of the laptop clock. The initial freshness gate rejected these valid samples,
triggering the three-minute silence watchdog. This was a regression in the fix,
not evidence of a Tibber outage. The bounded clock-lead tolerance above corrects it.

Cleanup also exposed an installed-library incompatibility: tibber.py 0.6.0 tests
`transport.websocket`, which gql 4.0.0 no longer exposes. A scoped compatibility
adapter closes the connection using the public gql client `close_async()` API,
including the library's own cleanup path. Cleanup errors are logged separately
so they cannot hide the original failure. Dependencies were not changed.

The last-update display is restored without losing timezone information needed
for reliable accounting. Settlement prefers the separate source timestamp and
falls back to the legacy topic for older publishers.

## Accounting repair

Restored `data/ess_cost_basis.json` from EUR0.044871 to the last known pre-gap unit
cost, EUR0.408825/kWh. The contemporary stored quantity, 4.788 kWh, was preserved.
This is a conservative estimate, not reconstructed overnight acquisition cost.
The original file is backed up outside the repository at:

`/root/.local/state/cerbomoticzgx/ess-cost-basis-before-gap-repair-20261123T163332Z.json`

The repair checked that the file had not changed before atomic replacement.
Settlement test fixtures were also isolated from the live cost-basis file after
finding that some existing tests could overwrite its quantity. The running
controller had reconciled quantity before the accounting repair.

## Validation and rollout

- Regression coverage reproduces the actual stale → SoC catch-up → frozen meter
  → meter catch-up → healthy interval sequence and preserves unit cost throughout.
- Tests cover cancellation of a silent stream, healthy completion, stale provider
  rejection, callback cleanup, legacy history rendering and unknown UI values.
- Full suite: **1,151 passed**, including the example configuration with no local
  secrets. Timeline JavaScript rendering test passed; diff whitespace checks passed.
- Follow-up validation on 24 November: **1,153 passed** in the full suite and
  **17 passed** in the targeted Tibber/gap tests. A read-only live subscription
  using the production receive/cleanup functions accepted three fresh samples,
  emitted the restored local display format, closed the client and removed its
  callback. MQTT publication and Domoticz updates were stubbed for this check.
- Restart the service to load code changes. No service restart or device control
  write was performed during this fix. A real laptop sleep/resume run remains
  necessary to confirm transport recovery in this environment.

Missing historical quarter-hour energy cannot be recovered from cumulative daily
totals alone. Daily totals can recover when the feed catches up while interval
allocation remains unknown; the UI must not fabricate that allocation.
