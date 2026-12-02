# Winter performance review — 21 November 2026

Historical review. See [the subsequent active improvements](ESS_IMPROVEMENTS_2026-11-22.md)
for the implemented scope; no new runtime shadow policy was introduced.

## Conclusion and scope

The new daily refill selection has a plausible operational benefit, but four
complete post-restart days do not establish net monetary savings or causally
prove improvement over the previous code. Execution discrepancies deserve
priority over adding another price heuristic. This was an observational review;
no controller code, configuration, schedules or device settings were changed.

Reviewed November NDJSON cycles and settlements, current source and settings,
the current shared-memory plan, the service's 2,000-line log buffer, and read-only
MQTT observations on both brokers. Inventoried June–October Parquet archives;
these lack explicit optimizer-mode labels and are not a matched winter control
group. The current process started 16 November at 21:14. Use 17–20 November as
the complete post-restart period; 21 November is partial. Process start does not
provide an immutable code/configuration fingerprint.

## Measured results

Settlements are attributed to `slot_start`, including next-file midnight
settlements, and deduplicated by slot start. Do not take daily maxima blindly:
the first cycle after midnight can still contain yesterday's cumulative meters.

| Date | Base house kWh | EV kWh | PV kWh | Grid import kWh | Opening → closing SoC |
|---|---:|---:|---:|---:|---:|
| Nov 17 | 55.02 | 41.35 | 1.94 | 93.80 | 9.3 → 7.0% |
| Nov 18 | 46.96 | 0.03 | 3.38 | 69.97 | 7.0 → 45.6% |
| Nov 19 | 50.19 | 0.02 | 4.91 | 33.85 | 45.6 → 11.5% |
| Nov 20 | 51.23 | 0.02 | 4.06 | 52.40 | 11.5 → 14.3% |

These are available settlement sums, not audited utility invoices. All four
days have 96 intervals, but midnight resets/missing counters make some energy
fields unavailable. There are 380 measured base-load intervals out of 384.

Nov 18 is a good example of useful shifting: observed SoC reached approximately
79%, and imports in the highest-price quartile of intervals totaled 1.08 kWh.
The closing battery then supported Nov 19. Counting Nov 18's purchases as wasted,
or Nov 19's lower bill as standalone profit, would both be misleading.

For a screening counterfactual, price each measured interval's load minus PV
without storage, crediting surplus at the recorded export tariff. On the 374
post-restart intervals with load, PV, cost and reward all present:

- Actual net grid cost: EUR84.45.
- Same-load/PV, no-storage screening cost: EUR82.83.
- Unadjusted difference: EUR1.62 more with the observed system.
- Full-period closing SoC is 5 percentage points above opening, nominally
  2.1 kWh DC at the configured 42 kWh capacity. This inventory has value and must
  be accounted for before claiming a loss. Missing intervals, asynchronous
  counters, efficiency and battery wear also prevent a precise savings claim.

For Nov 12–15, the corresponding matched-interval difference was EUR3.66 more
with storage (372 intervals). That is not a controlled before/after experiment:
tariffs, demand, opening inventory and EV activity differ. Recent EV energy alone
rose from about 0.11 to 41.42 kWh across those four-day groups.

## Forecast and reserve behavior

`energy_broker._build_load_forecast_by_slot` uses quarter-hour load patterns from
today and the preceding two days, excluding measured EV power and samples with
more than 4 kW battery activity. Missing buckets fall back to a daily/profile
estimate; 35 kWh is a fallback setting, not the production forecast for every day.
Appliance reservations and planned EV consumption are added separately.

Matched quarter-hour base-load mean absolute error was about 0.185 kWh during
Nov 12–15 and 0.211 kWh during Nov 17–20. Recent daily base forecasts were roughly
56.31, 52.88, 49.92 and 48.41 kWh versus measured sums above; these daily sums
include differing missing-field coverage and should not replace matched errors.
Today's partial forecast is notably below measured base demand. Weather load
adjustment remains observational (`weather_hvac_apply=false`).

The optimizer learns a positive forecast-error allowance from up to 21 hot-history
files. The current allowance rate has reached its 25% cap, and coverage allowances
are bounded between 0.5 and 3 kWh. Important implementation limitations:

- Coverage targets are advisory, not mandatory refill targets. The normal
  economic candidate does not enforce them; uncertainty also enters terminal
  energy valuation and exceptional-export protection. A displayed 3 kWh allowance
  is not proof that 3 kWh is held throughout the day.
- `MIN_SOC_RESERVE_WINTER=0.0` remains the intentional earlier test setting.
  There is currently no planner-enforced outage reserve. Do not silently change it.
- The uncertainty learner compares `predicted_load_kwh` (potentially including
  planned EV demand) with EV-excluded `base_load_kwh`. Use the corresponding
  non-EV forecast, with provenance checks, to avoid masking household errors.
- A full 42 kWh battery supplies about 38.64 kWh AC at the configured 92%
  discharge efficiency, before reserves. Typical measured winter house demand is
  around 47–55 kWh/day. Full-day battery autonomy is not always feasible.

## Execution and evidence gaps

On Nov 21, seven settlements starting 07:45 through 09:15 predicted zero grid
energy in self-supply mode, yet recorded substantial imports while SoC stayed
near 15%. This is an execution/model discrepancy, not evidence that the planner
explicitly chose to retain at those prices. Snapshot action labels alone are
insufficient to explain a whole interval.

Direct Cerbo observations around 13:37 showed MinimumSocLimit=0, BMS discharge
allowed, MaxDischargeCurrent=608 A, Sustain=0 and LowBattery alarm=0. The programmed
slot was 13:30 for 900 seconds, target 17%, matching the published plan. These
current observations cannot explain the earlier morning state. Minimum cell
voltage was about 2.856 V; record voltage/SoC consistency and actual protection
flags over the event before diagnosing usable capacity or changing protections.

The intermediary MQTT broker supplied retained MinimumSocLimit=20 and old system
state/cell-voltage values, while fresh direct-Cerbo values differed. Do not treat
retained snapshots as current device confirmation. The runtime state database
agreed with direct Cerbo on the zero minimum.

The available log buffer spans Nov 17–21 and contains 16 `Network is unreachable`
callback errors, transient transport timeouts, and a Nov 19 Tibber exception:
`catching classes that do not inherit from BaseException is not allowed`.
Tomorrow's prices are currently present, so this is not a continuing total price
feed outage. Repair the exception path and correlate interruptions with delivery
before assigning causation.

## Cheap-price opportunities

Current Winter eligibility uses each visible day's bottom 30% prices, negative
prices, and at most five executable charging windows. The optimizer can buy extra
energy for later known demand when economical. It does not compare today's price
with a rolling week/month distribution. Historical uncertainty learning is not
historical price learning.

Across 1,341 recorded Nov 7–20 settlement prices, the approximate 10th percentile
was EUR0.3029/kWh, median EUR0.3972 and minimum EUR0.2168. These are local recorded
consumer tariffs, not wholesale-market claims. Nov 18's dip was therefore also
unusually cheap by recent local standards.

At configured 92% charge and discharge efficiencies, EUR0.33/kWh charging costs
about EUR0.390/kWh delivered, or about EUR0.401 including EUR0.01/DC-kWh wear.
Buying directly at EUR0.38–0.39 can therefore be cheaper. Avoid requiring maximum
charging or zero direct imports regardless of spread.

The 13:30 Nov 21 plan schedules only a small refill to 17% and none tomorrow;
tomorrow's visible price range is EUR0.3495–0.4236. Narrow spreads can legitimately
produce this outcome, but a forecast that assumes unavailable discharge remains
invalid regardless of its projected economics.

## Ordered next iteration

1. Record timestamped device limits, SoC provenance, discharge permission,
   sustain/recharge state, scheduled-slot readback and delivered energy alongside
   every decision. Detect and explain sustained planned-versus-delivered misses;
   model unavailable battery energy instead of repeatedly predicting free supply.
   Repair the observed pricing exception and broker freshness ambiguity.
2. Agree an explicit outage requirement (critical-load hours or kWh). Separate
   its hard reserve from forecast uncertainty and discretionary economic stock.
   Keep protection settings intact; validate usable capacity/SoC against delivery.
3. Backtest improved household forecasts against settlements: blend a 2–4-week
   time/day pattern with recent demand, score weather correction, correct EV
   exclusion in uncertainty training, and measure multi-hour deficit errors.
   A larger buffer is useful only if it addresses measured misses.
4. Evaluate a bounded historical opportunity signal in shadow mode. Rank current
   all-in prices against the preceding 14–28 days, but buy additional stock only
   if expected avoided future cost exceeds losses, wear and forecast uncertainty.
   Use published future prices first; leave PV headroom and cap speculative stock.
   Do not force full charge just because a price is below last week's average.
5. Compare existing and candidate policies with chronological replay using only
   information available at each decision, identical opening energy, executable
   slots, reserve constraints and terminal inventory valuation. Include matched
   no-storage and simple trough-charge baselines, wear, missing-data coverage,
   peak imports and reserve shortfalls. Store code/config fingerprints thereafter.

Reference: Victron's [Dynamic ESS introduction](https://www.victronenergy.com/media/pg/Dynamic_ESS/en/introduction.html)
also describes forecast-based planning using four weeks of site consumption,
prices, capacity and cycle costs. This supports testing a longer demand baseline;
it does not establish that a particular replacement algorithm saves money here.

## Baseline validation

`DEV=1 python -m pytest -s -q` stopped at 1 failure after 1,095 passes:
`test_peak_import_does_not_protect_battery_for_later_cheap_window` expected an
advisory coverage target above 95%, but received 87.42%. Its `_prices` helper
starts relative to the current wall clock; per-calendar-day eligibility therefore
changes where the scenario crosses midnight. The failure occurs before its actual
peak-import assertion. Stabilize the scenario's clock/day boundaries and verify
the intended economic behavior before asserting that this is only a test defect.
No tests or production code were altered during this review.
Running the complete Winter module without fail-fast produced 34 passes and the
same single failure. `git diff --check` passed.
