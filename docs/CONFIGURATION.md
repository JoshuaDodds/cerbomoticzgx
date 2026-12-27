# Configuration reference

`.env.example` documents every setting inline. This page covers the ones that need
more explanation, plus deployment and data storage notes.

## General

- If you rely on Tibber live measurements, set `HOME_ID` in `.secrets` to the home that has real-time data enabled.
- If Tibber live measurements report that real-time consumption is disabled even though the developer portal works,
  set `TIBBER_LIVE_MEASUREMENTS_FORCE=1` in `.env` to attempt a direct websocket subscription.
- Carefully read through `lib/constants.py` and adjust to fit your situation. Most logic is event driven and events topics that drive logic are
  defined here in this file
- Homeconnect support is defined in constants as well but requires an external service to publish state. (see hcpy project mentioned in the project README)
- Configure the nightly charging skip guardrails if desired: `NIGHT_CHARGE_SKIP_ENABLED` toggles the behaviour and `NIGHT_CHARGE_SKIP_MIN_SOC` / `NIGHT_CHARGE_SKIP_MAX_SOC` bound the state-of-charge window that will skip the 21:30 schedule run.

## ESS, EV and appliance settings

- `AI_POWERED_ESS_ALGORITHM=True`: Enable the new AI optimizer.
- `WINTER_MODE=False`: Select the restart-isolated optimizer policy. `False` preserves summer trading behavior; `True` activates winter self-sufficiency behavior after the supervised restart requested by the dashboard/config watcher.
- `ESS_ADAPTIVE_POLICY_ENABLED=False`: Summer-only attended-validation gate. When enabled, Trading, PV-first self-sufficiency and Green conservation are compared through the same continuous-horizon production optimizer. Trading must beat the best conservative candidate by `ESS_ADAPTIVE_TRADE_MIN_BENEFIT_EUR` plus the configured fraction of learned forecast risk; the raw error is bounded by `ESS_ADAPTIVE_FORECAST_RISK_MAX_EUR`, and common forecast error is not charged a second time after lifecycle/arbitrage risk. The selected policy replans every optimizer cycle, while all three are re-scored every `ESS_ADAPTIVE_FULL_EVALUATION_INTERVAL_MIN` (default 60), when Tibber extends/corrects the price horizon, or after a material load/PV, SoC or EV-block change. This bounds compute without keeping a stale strategy or using a coarser, energy-inventing SoC lattice. Strategy dwell/switch-margin settings prevent flapping. `ESS_ADAPTIVE_UNKNOWN_HORIZON_HOURS` caps both protected continuation and terminal energy credit, using the trailing time-of-day load rate instead of diluting overnight need with daytime PV. `ESS_ADAPTIVE_POLICY_STATE_PATH` persists selection/evaluation state across restarts. This does not affect the separate Winter engine.
- `APPLIANCE_OPTIMIZATION_ENABLED=False`: Enable lower-cost appliance start deferral in either Summer or Winter Mode when `HOME_CONNECT_APPLIANCE_SCHEDULING` is enabled. The Home Connect setting remains the master switch, while preferred dishwasher-program enforcement remains active in either season whenever that master switch is enabled. A non-preferred dishwasher run is aborted unconditionally, allowed to return to `Ready`, and then replaced with the preferred program; transient door/remote-start flags do not gate that workflow. Changing this setting requests a supervised restart.
- `EV_SMART_CHARGE_ENABLED=False` / `EV_SMART_CHARGE_APPLY=False`: separate plan and control gates for one target-SoC/ready-by EV job. Enable planning first and validate the Vehicle-tab schedule before enabling Fleet commands.
- `EV_CHARGER_MAX_KW` is the requested power ceiling; `EV_EXPECTED_DELIVERY_KW` is the conservative sustained rate used to calculate feasibility/latest-safe-start when load balancing or taper reduces delivery. `EV_CHARGER_MAX_AMPS` accepts 1–25 A/phase (decimal values are floored to Tesla's whole-amp command) and caps Tesla requests. With EVCS balancing enabled it also sets the combined house and EV budget on each phase. Restart after changing it. Fleet Telemetry is read-only: `ChargeCurrentRequest` confirms the sent command, while the last valid change-driven `ChargeCurrentRequestMax` is used only as a conservative live-PV cap. Transient availability never rewrites grid/smart-plan targets.
  Per-slot EV energy is further capped to forecast grid headroom after house load/PV, so a 16 kW request is never modelled as 16 kW on top of other site demand.
  Once a selected block begins it remains committed through quarter-hour replans. Grid/mixed blocks send the full configured current ceiling and represent a partial final energy allocation as a shorter full-rate interval. Command acceptance is not treated as physical success: current requires a newer matching Fleet signal, while charge start requires a newer Fleet charging edge or local ABB delivery; missing acknowledgement receives guarded retries during the active block. Retained normalized `Tesla/vehicle0/*` state survives application restarts; raw `telemetry/<VIN>/v/*` nulls are receiver-owned change-driven signals and are never rewritten by this service.
- `EV_CHARGE_BLOCK_START_PENALTY_EUR` is a small virtual optimization penalty per charging block, preventing needless start/stop cycles for tiny price differences without changing the reported electricity cost.
- `EV_ALLOW_ESS_DISCHARGE=False`: hold stationary-battery SoC flat during planned EV slots so grid/PV supplies the flexible load. Set true only when deliberately allowing the home battery to charge the car.
- `EV_PV_SURPLUS_REMINDER_ENABLED=True`: send at most one normal-priority Pushover nudge per local day when pushed Fleet state explicitly says the car is home, unplugged, and below `ChargeLimitSoc`; protected live surplus must persist for `EV_PV_SURPLUS_REMINDER_CONFIRM_MINUTES` and the existing ESS forecast must show at least `EV_PV_SURPLUS_REMINDER_FORECAST_MINUTES` of continuous PV remaining after normal house load. The check uses no Tesla API calls and fails closed on unknown vehicle state or a stale/incomplete forecast.
- `BATTERY_CAPACITY_KWH`: Your battery capacity in kWh (default 42.0).
- `AC_DC_CHARGE_EFFICIENCY` / `AC_DC_DISCHARGE_EFFICIENCY`: Configured one-way conversion estimates (both default 0.96, matching all code paths). Their combined 92.16% round-trip estimate is not a measured site calibration; validate it from clean metered cycles before changing production values.
- `MIN_SOC_RESERVE_WINTER` / `MIN_SOC_RESERVE_SUMMER`: Optimizer planning reserve (%) selected explicitly by `WINTER_MODE` (defaults 40 / 5). On this 42 kWh bank, 40% reserves 16.8 kWh for an unexpected winter outage and leaves 25.2 kWh tradeable, versus 33.6 kWh at 20% (25% less tradeable capacity). This deliberate safety buffer is released only after an explicit Victron grid-offline signal, which suppresses optimizer control and permits emergency discharge toward zero. These logical floors do not write Victron's hard minimum.
- `VICTRON_HARDWARE_MIN_SOC`: Independent Victron `MinimumSocLimit` (default 0). Raising it above current SoC triggers Victron Recharge immediately, outside optimizer scheduling. Invalid manual values are rejected without changing the live Victron limit.
- `OPTIMIZER_SOC_STEP_PCT`: DP SoC discretization step in percentage points (default 1.0; smaller = finer control, more compute).
- `ESS_MAX_GRID_IMPORT_KW` / `ESS_MAX_GRID_EXPORT_KW`: Grid power limits (kW) for the optimizer's feasibility checks.
- `ESS_MAX_CHARGE_KW` / `ESS_MAX_DISCHARGE_KW`: Optional battery power caps (default to the grid limits).
- `ESS_MAX_GRID_CHARGE_SOC`: Maximum SoC the optimizer may target with forced grid charging; PV surplus can still charge above it. There is intentionally no user-facing grid-charge price cap: the optimizer evaluates the full path economics instead.
- `ESS_MODEL_CHARGE_RATE`: Report charging as full-power-to-target (matching the Victron scheduled-charge behaviour) so BUY settlement predictions/economics match reality. Reporting only — control is unchanged. 1 = on (default), 0 = report the raw DP trajectory.
- `ESS_EXPORT_PRICE_FACTOR` / `ESS_EXPORT_FEE` model 2026 export as `buy × factor − fee`. From Amsterdam midnight on 1 January 2027, the planner uses the quarter-hour GraphQL `energy` component as an estimate. Before production promotion, compare it with Tibber Data API `production.price` for the same home and delivery timestamps under the new contract. That comparison requires OAuth with `data-api-prices-read`. [Tibber price fields](https://data-api.tibber.com/docs/prices/)
- `ESS_TERMINAL_VALUE_FACTOR`: Scales a bounded continuation value on every truncated price horizon, including same-day-only data. Only trailing time-of-day household need for `ESS_ADAPTIVE_UNKNOWN_HORIZON_HOURS` is credited, at the visible upper-quartile avoided-import price (or the explicit expected peak if higher); excess stored energy receives no invented terminal windfall. `0` disables the entire continuation credit.
- `ESS_EXPECTED_PEAK_PRICE`: Optional explicit continuation/avoided-import value floor (currency/kWh); 0 disables this floor and leaves the bounded upper-quartile model authoritative.
- `ESS_MIN_SELL_PRICE`: Hard floor below which the battery is never actively discharged to the grid (PV-surplus feed-in still allowed; 0 disables).
- `ESS_BATTERY_CYCLE_COST`: Wear cost per kWh discharged; discourages cycling the battery for marginal arbitrage (~0.03–0.06 typical; 0 disables).
- `ESS_ARBITRAGE_MARGIN`: Additional per-kWh profit cushion on top of battery wear cost; prunes thin-spread cycles that are fragile to forecast error.
- `ESS_COST_BASIS_PATH`: Path for persisted stored-energy cost basis. Grid charging raises the basis and PV charging dilutes it. Because historical acquisition cost is sunk, the dynamic floor waits for the best remaining visible sale but cannot strand energy when recovery is impossible; `ESS_MIN_SELL_PRICE` remains the absolute operator floor.
- **Executable schedule invariant:** the five Victron charge-window limit is part of the DP state, not a post-processing truncation. Every planned grid BUY is therefore covered by a published window. Excess forecast PV beyond battery/export capacity is represented as `pv_curtailed_kwh`; it never creates fictitious export revenue or makes an otherwise physical plan infeasible.
- `ESS_SELL_MIN_DWELL_MIN` / `ESS_SELL_HYSTERESIS_EUR`: SELL anti-flap guardrails that only suppress marginal re-entry after a recent SELL stop.
- **Override and outage observability:** Manual Override continues the normal price/forecast fetch, optimization, history append, prior-slot settlement and plan publication while issuing no Victron control writes. An explicit `ac_in_connected=0` follows the same observational path with `GRID_OFFLINE_PASS_THROUGH`; missing startup telemetry is treated as unknown, never as an outage.
- Solar is forecast for **both today and tomorrow** (VRM `solar_yield_forecast`), so day-2 charging plans around expected solar instead of assuming zero.
- **Intraday PV self-correction**: the per-slot PV forecast is a daily magnitude distributed by a learned **daylight-only** shape (`ESS_PV_SHAPE_DAYS`, default 3). Because VRM anchors the magnitude to a fixed daily total, a better-than-forecast day's "remaining" would otherwise collapse toward zero; `ESS_PV_INTRADAY_CORRECTION` (0-1 damping, default 0.6; 0 disables) scales today's remaining **up** toward a projection from actual production so far, capped by `ESS_PV_INTRADAY_MAX_RATIO` (default 1.6) and only engaged once `ESS_PV_INTRADAY_MIN_ELAPSED` (default 0.10) of the day's solar has elapsed.
- **PV nowcast correction**: after the baseline VRM/history/weather forecast is built, the optimizer anchors the next few current-day slots to live PV power and the latest settled PV slot, then fades that correction by Open-Meteo GTI/sunset shape. One daylight low/0 W reading is a pending observation; a second distinct fresh source update at least 45 seconds later confirms the bounded downward correction. A fresh near-sunset low/0 W reading is applied immediately. This prevents a transient cloud/telemetry point from collapsing a forecast while still correcting stale sunset output. The dashboard solar card shows the adjusted remaining PV as the main value and keeps the original `VRM forecast` value as source-labelled subtext.
- **Weather shadow mode**: `WEATHER_ENABLED=True` fetches Open-Meteo forecasts without an API key. Summer Mode evaluates cooling only; Winter Mode evaluates heating only. HVAC corrects temperature anomalies relative to the same trailing three days used by the load forecast instead of double-counting absolute HVAC energy. `PV_PANEL_AZIMUTH` is a conventional compass bearing and is converted to Open-Meteo's south-relative convention. Keep `HVAC_LOAD_APPLY=False` and `PV_WEATHER_APPLY=False` until `python scripts/validate_forecasts.py --dir data/history` shows a reviewed, statistically adequate improvement; passing the report never changes either gate automatically.
- `OPTIMIZER_SLOT_MINUTES`: Planning resolution (default 15). Sub-divides hourly Tibber prices and auto-uses finer native data when available.
- `TIBBER_PRICE_RESOLUTION`: `QUARTER_HOURLY` (default) pulls true 15-minute prices via a direct Tibber GraphQL query (how Tibber bills as of Oct 2025); `HOURLY` requests hourly. Transient failures are retried, then the last cached quarter-hour horizon is used before degrading to hourly.
- `TIBBER_PRICE_CACHE_PATH`: Optional base path for cached price horizons (default `/dev/shm/cerbo_tibber_price_cache.json`; resolution suffix is appended). Partial refreshes keep previously published quarters for today and tomorrow. A fresh quote replaces the cached quote for the same delivery instant, including a zero price. The merged horizon is available after restart.
- `LOAD_PROFILE_HOURLY`: Optional 24-value house-load shape for self-consumption forecasting. The daily total comes from the VRM consumption forecast (or measured-so-far, or `DAILY_HOME_ENERGY_CONSUMPTION`) and is distributed across slots so SoC predictions account for self-usage (notably the evening peak).
- `NEGATIVE_PRICE_FEED_IN_LIMIT_ENABLED=True`: Limit Victron system feed-in to 0W while the current price is negative, auto-reverting to unlimited afterward.
- The optimizer runs every 15 minutes and again at 13:05 (after next-day Tibber prices publish) over one continuous known horizon. The removed calendar-midnight split could double-count first-day sacrifice, compare raw cash instead of the DP objective and allocate Victron windows independently. `planning_policy.reason_code=UNIFIED_HORIZON_OBJECTIVE` identifies the repaired path. Each run classifies the current slot into **IDLE**, **RETAIN**, **BUY**, or **SELL** with a plain-English reason and machine-readable `reason_code`. Inspect it without applying anything via `python scripts/ai_ess_dryrun.py`.

## ESS strategy evaluation

**ESS strategy counterfactual**: `python scripts/evaluate_ess_strategies.py --plan /dev/shm/cerbo_ai_plan.json --json` compares a frozen plan against simplified market-arbitrage, PV-first self-sufficiency, and protected-hybrid candidates. Its human report uses dashboard terminology: **Grid result** is export reward minus import cost; **After battery wear** additionally subtracts estimated battery cycle cost. It reads only the supplied plan/configuration snapshot and never imports the live broker, writes MQTT/Victron, or chooses a dispatch policy. After upgrading, run one optimizer replan first so the exported plan includes its explicit assumptions; an older plan can instead be examined only with the deliberately labelled `--use-research-defaults` option. It is research evidence, not a second controller.

- **Whole-day comparison basis (report `schema_version` 2).** Every row — including the active plan — is one calendar day, midnight to midnight, matching the dashboard's Today tile: the already-settled part of today (`plan.today_actuals`, identical in every row) plus that policy's planned remainder. Candidates still optimize over the **full** known horizon; only their reported result is limited to today. Truncating the horizon instead would remove the terminal value of retained energy and let every candidate empty the battery by midnight for free.
- **PV surplus is stored, not sold, while the battery has room.** The optimizer never imposes an export setpoint on PV surplus (see `_post_process` in `lib/ai_powered_ess.py`): the setpoint stays neutral and the Victron stores surplus until the battery cannot accept more. The live Summer DP and the evaluator therefore reject a non-discharging export while another complete SoC step can fit without importing; any remaining sub-step surplus is conservatively absorbed up to headroom/rate rather than credited as meter export. `summarize_steps` applies the same storage-first settlement rule. A commanded battery discharge is untouched. `stored_surplus_kwh` reports what a row stored instead of selling. `PV_SURPLUS_FULL_SOC` lives in `lib/forecast_projection.py` so the live plan, dashboard and evaluator cannot drift apart.
- **`plan_baseline` is the comparison row.** The active plan's own per-slot flows are re-totalled by the same function as the candidates, so the only difference left between rows is the policy. It is withheld (`available: false`) rather than estimated when the published plan lacks `grid_energy`/`soc_start`/`soc_end`; whole-day totals are likewise withheld when the plan carries no `today_actuals`. Do **not** score candidates against the dashboard `day_summary` tile: that tile fraction-weights the active slot and combines settled actuals with only the remaining day; mixing that basis with a full-horizon candidate previously overstated alternatives by more than €10 by counting tomorrow's revenue as today's.
- **Approximate Winter-Mode row (opt-in).** When the plan carries `winter_reserve_soc_percent` (published beside `strategy_candidate_config`, never inside it — that mapping validates against a closed field list), a fourth `winter_self_sufficiency` row is added: cheap-window grid replenishment permitted, **no** routine battery-to-grid export, held above `MIN_SOC_RESERVE_WINTER`. That combination is what distinguishes it from `pv_first_self_sufficiency`, which forbids grid charging outright — the very mechanism Winter Mode depends on. Override with `--winter-reserve-soc-percent`, suppress with `--no-winter-candidate`. **It is not the winter engine.** `lib/ai_powered_ess_winter.py` is selected once at startup by `WINTER_MODE` and cannot be previewed from a running Summer plan; the approximation holds a static reserve instead of one sized from forecast household demand to the next replenishment window plus a learned uncertainty margin, never takes the exceptional-spread export the real engine allows, and has no replenishment-window charge scheduling. The report ships these caveats in `winter_candidate.caveats` and both the CLI and the Advisor panel render them next to the figure; keep it that way.
- **`carried_energy_kwh` / `carried_energy_value_eur`.** A today-only total credits a policy for selling stored energy without debiting the emptier battery it hands to tomorrow. These disclose the usable energy left above each policy's own floor at midnight, valued with the same terminal price the evaluator uses. Read them alongside the whole-day figure: a policy that ends the day flat can outscore one that ends it full purely by borrowing from tomorrow. They are `null` when the plan horizon does not reach tomorrow.

## Mounted configuration files

For Kubernetes or any deployment that mounts `.env` outside the working directory,
mount the containing directory read/write and set `APP_ENV_PATH` to the writable
file. Avoid mounting `/app/.env` as a single read-only file if you want dashboard
config edits, because the writer uses atomic replace semantics.

## History storage

Per-cycle history is stored under `HISTORY_DIR` (default `data/history`). The current
month is append-only NDJSON (`ess-YYYY-MM-DD.ndjson`); complete past months roll up into
one immutable ZSTD Parquet each (`ess-YYYY-MM.parquet`) via DuckDB. This keeps the format
robust on network/hostpath (Gluster) storage — no daemon and no mutable DB file to corrupt
— and makes cross-zone migration a plain file copy (`history_store.latest_ts` /
`store_status` identify the freshest zone). All readers go through `lib/history_store.py`,
which serves either format transparently.

Roll up cold months with:

```
python scripts/compact_history.py --status     # what's stored, in which format
python scripts/compact_history.py              # compact all complete past months (safe to cron)
```

Compaction requires the `duckdb` package; without it the store stays pure-NDJSON.

### EV charging history

EV charging is retained in the same ledger. Cycle rows capture instantaneous
`ev_w` and the ABB meter's `ev_actual_today_kwh`; settlement rows record measured
`ev_charge_kwh`, average charge kW, EV SoC endpoints, meter quality, and an explicitly
labelled proportional attribution of site grid import/cost to the EV. The attributed
cost does not pretend that PV or home-battery energy is free—it reports only the
measured grid cost assigned to the EV's share of simultaneous site load. Completed
EV intervals therefore remain available to the Timeline and Advisor after the live
charge plan advances or the job is removed. Settled Timeline actions use measured
outcomes, never the stored prediction. ABB power start/stop transitions are persisted
as lightweight `ev_charge_transition` rows so new sessions show observed start/stop
times; older data without those events is explicitly shown as a 15-minute measurement
interval rather than an invented exact start time.

## Recovering ONECTA credentials

A refresh failure with `invalid_grant` now includes recovery steps. The dashboard may still show the last successful HVAC snapshot. Check its timestamp.

1. Check whether another runtime already rotated the credentials. Use the latest authorized pair and keep one active refresher. Restart the service after external credential changes because it caches secrets.
2. If no valid pair remains, run `python scripts/onecta_poc.py authorize` with the service's secrets file and approve access in the browser.
3. Run `python scripts/onecta_poc.py exchange` and paste the full callback URL into the hidden prompt. Keep the URL private. Restart the service and verify the HVAC snapshot advances.
