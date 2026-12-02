# Active ESS improvements — 22 November 2026

Follow-up to [the performance review](ESS_PERFORMANCE_REVIEW_2026-11-21.md).
These changes are active after restarting the service. They introduce no shadow
policy, new configuration switches, dependencies, or automatic reserve changes.

## Household purchasing forecast

Use integrated, measured, EV-excluded settlement energy in preference to single
power snapshots. Each clock quarter-hour blends its prior-three-day mean with
its prior-seven-day mean, equally weighted. This retains recent seasonal demand
while reducing sensitivity to precisely when a cycling appliance was sampled.
Unlike instantaneous AC-out samples, qualified interval energy is usable during
battery charging/discharging. At least three distinct days are required per
bucket. Invalid intervals, unclassified EV energy and incomplete data are excluded;
duplicates do not increase a day's weight. Today does not train its own profile.
Sparse buckets retain the existing power-history and daily-profile fallbacks.

The bounded read covers eight daily files (including today's file for yesterday's
last settlement) in the existing optimizer task; no history is read from the MQTT
capture callback. The pure forecasting module has no network or control effects.

Offline comparison, using only prior days to predict each target day:

| Period | Matched intervals | Recorded forecast MAE | New profile MAE |
|---|---:|---:|---:|
| Nov 10–16 | 657 | 0.1893 kWh | 0.1776 kWh |
| Nov 17–21 | 475 | 0.2210 kWh | 0.2231 kWh |

Across both periods the interval MAE improves by about 3%; recent-period summed
underprediction falls from 5.31 to 0.86 kWh. Recent interval MAE is slightly worse,
so this is not a claim of universal improvement. Recorded forecasts include their
then-active appliance overlays, while this comparison evaluates the new household
profile alone. Savings must still be measured after deployment with terminal
inventory and conversion losses included.

## Forecast uncertainty

Winter's error learner now compares measured base energy with
`predicted_non_ev_load_kwh`. Older records are accepted only if planned EV energy
is explicitly known and can be subtracted from the total forecast. Unknown EV
contributions and nonfinite energies are excluded. This fixes an error where
planned car charging could hide an underforecast of household consumption.

The existing bounded uncertainty policy remains; this change does not silently
turn an advisory coverage target into an enforced battery hold. The operator's
Winter outage reserve remains configured at 0% and should not be interpreted as
an outage guarantee.

## Active execution constraints and delivery feedback

The MQTT receiver subscribes to BMS discharge permission/current limit, Victron
sustain status, minimum SoC, system state and minimum cell voltage. A small locked
in-memory cache accepts finite live observations only. Retained broker snapshots
cannot establish or renew freshness. Readings expire after 120 seconds.

Explicit fresh discharge prohibition, zero discharge-current limit, sustain, or
SoC at the observed hardware minimum excludes discharge from the current native
price interval, including its optimizer subdivisions. The constraint uses the
existing discharge-block API in either seasonal engine and combines with EV
restrictions. It cannot be bypassed by enabling EV supply from the ESS. It is
reevaluated next cycle rather than presumed to last all tomorrow. Missing or
expired telemetry is unknown, not a new command to disable the battery. Physical
Victron/BMS protections remain authoritative and are never relaxed by this code.

Device reasons appear in the current plan explanation, and fresh values/ages are
stored with cycle and settlement records. Substantial expected-self-supply misses
are detected using imported interval energy and SoC change, not endpoint power
alone. A falling SoC during planned charging is also reported. The next plan
explanation and logs identify the just-closed interval; warnings are not permanent
persisted control intent. These warnings do not claim a root cause or override
hardware protections. They identify cases needing correlation with device data.

Local event dispatch now precedes optional Domoticz forwarding, so forwarding
failure does not skip that reading's local event handling. This is not a wholesale
rewrite of MQTT/event-handler threading.

## Price-feed recovery and test determinism

The installed Tibber package's query executor passes a list where the retry
library needs an exception tuple. The existing scoped compatibility adapter now
also covers queries, and is installed before initial Account discovery. Timeout
errors no longer become `catching classes that do not inherit from BaseException`.
Retry counts and normal cache/fallback behavior are unchanged.

Winter optimizer tests use a fixed clock. The narrow-trough coverage regression
explicitly supplies its intended windows, while separate tests exercise daily
window selection. This prevents the coverage test from changing its premise with
the time of day; the peak-import and reserve assertions remain intact.

## Deployment observation

Restart onto this checkout using the normal operational process. Compare several
complete days of measured cost, household forecast errors, delivered charging,
peak imports, and opening/closing battery energy. Look for `AI_ESS` device-block
and delivery-warning explanations if a planned action fails physically. A cheap
price relative to historical prices alone still does not trigger speculative
stockpiling: current economic scheduling already buys for known future needs,
and the review did not establish a profitable historical-price trading rule.

No runtime restart, MQTT control write or configuration change was performed as
part of implementing these changes.

## Validation

- Targeted forecasting, Winter, broker, EV decomposition and Tibber tests passed
  (156 tests before the final MQTT/DST regression additions).
- Full suite passed with local configuration (1,143 tests before the DST test).
- Final full suite with `DEV=1 APP_ENV_PATH=.env.example
  APP_SECRETS_PATH=/dev/null python -m pytest -s -q`: **1,144 passed**.
- `git diff --check` passed. New tests perform no device/network control.
- Live savings and delivery after deployment remain to be measured.
