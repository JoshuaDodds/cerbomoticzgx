# Feature details

How the main modules behave, in more depth than the project README.
Settings are described in [CONFIGURATION.md](CONFIGURATION.md).

## EV charging

EV Charge Controller - Tesla vehicle charging at lowest rates or using only excess solar energy.
Live EV power comes from the Victron EVCS on Cerbo MQTT
`N/<portal-id>/evcharger/40/Ac/Power`. The ABB meter remains the source of
lifetime energy, charge-transition history, and all three measured phase
currents under `N/<portal-id>/acload/42`. Tesla Fleet commands and vehicle
status remain in use. See `docs/EVCS_TELEMETRY_2026-10-21.md`.
The dashboard has a top-level Vehicle page beside Victron. Start and Stop show
request status and live charger power in Charge control, with duplicate taps
briefly held while the controller processes the request. The controller publishes
its current manual Start decision to the same card and logs changes: waiting for
vehicle telemetry, home/plug state, Grid assist or a smart/PV window, charger
delivery, or charging. Manual Start is rejected before writing intent when Grid
assist is off; smart and protected-PV charging run automatically without it.
An accepted Start records intent and the card separately confirms charger delivery.
Manual Start stays authorized while Grid assist is on; idle intent is cleared
when Grid assist is off. Only progress feedback expires;
the Vehicle card drops local button feedback after one minute and shows only
current requests and controller decisions.
While the car is home and plugged in, this controller is authoritative: charging is permitted
only during an applied smart block, from protected PV surplus, or by the explicit combination
of Vehicle **Start** plus **Grid assist**. Neither manual flag starts the car by itself, and
Tesla-app/onboard starts cannot bypass those gates. Vehicle **Stop** is imperative and suppresses
the current smart block so the controller cannot immediately restart it. Manual/grid starts restore the
configured full-rate request, bounded by the configured kW and per-phase ceilings, then confirm the pushed
requested-current state within 60 seconds and continue guarded reconciliation while the
explicit override remains active. Actual EVCS delivery is observed
without fighting local load reductions. Transient
`ChargeCurrentRequestMax` availability also does not rewrite the durable plan target.

### Smart charging

**Deadline-aware EV smart charging** (off by default): create one target-SoC/ready-by job on
the Vehicle tab, preview a plain-language daily charge plan, then optionally
apply it through budget-gated Tesla Fleet commands. A deterministic onboard Tesla schedule
protects the latest safe start. The optional EVCS balancer limits charging locally. Planned EV energy is added explicitly to both Summer and Winter ESS plans;
by default the home battery is not discharged into the car. Jobs longer than 48 hours make
gentle daily progress, but forecast solar may advance that progress when its lost export value
is cheaper than the later planned energy it replaces. Forecast PV is reserved for the home
battery up to `MINIMUM_ESS_SOC` before it is offered to the EV; unknown future sources remain
visibly pending rather than being labelled as grid. Shorter jobs remain deadline-first.
Live smart control requires Fleet Telemetry and confirms charge limit, requested current, and
charging state against pushed data. Saving or editing an applied job immediately makes its
target SoC a controller obligation, independently of the optimizer plan and Tesla fallback
schedule. The controller retries the limit at 60-second acknowledgement intervals until
`ChargeLimitSoc` confirms it; confirmed values are not resent. Current/start requests likewise
remain visibly `at_risk` and continue guarded reconciliation while their intent is active,
while owned schedule mutations remain bounded. EVCS delivery is observed for actual power flow
but never used to fight local throttling. Every Tesla write records a concise
`EvCharger [Tesla API]` sent/result line, with pushed confirmation logged separately. A command
rejected because the vehicle buses are asleep gets a 10-second passive grace and one command
retry before the controller spends an explicit wake; after that wake, command delivery waits
for Tesla's 10–60 second connection window instead of retrying immediately. While an
applied job waits between planned blocks, the established excess-PV path may advance it after the home battery reaches
`MINIMUM_ESS_SOC`. A solar-only planned block is likewise capped to live surplus rather than
silently becoming a full-power grid block. Tesla's immediate charge-on-plug, app and onboard
starts are stopped whenever controller conditions do not authorize charging, or adopted and
reconciled when they occur during an authorized block. A Tesla-app/onboard stop during an active
block is likewise reconciled; only this dashboard's **Stop** suppresses that block. Use Vehicle
**Start** together with **Grid assist** for an intentional immediate grid-backed charge.
For an applied plan that fits one contiguous charging window on one day, **Run Now** moves
that window to the present, recalculates its cost/Timeline metadata, enables Grid assist,
replaces the application-owned Tesla schedule and verifies a configured-ceiling start. The
same visible window is installed in Tesla, with only its end rounded upward to minute
precision; multi-window plans show their separate continuous deadline fallback explicitly.
Once accepted delivery rises above 5 A, the controller leaves local current regulation to the charger
rather than repeatedly asserting the configured ceiling. The same handoff occurs
when a command was locally blocked/rejected but a newer EVCS sample proves the
requested full-rate ramp happened anyway. On startup, an ordinary authorized
block that is already physically charging does not install a redundant future
Tesla start schedule; explicit Run Now retains its requested schedule-replacement
contract.
Completion removes that fallback, releases the Victron grid-assist setpoint, restores a
5 A idle request and deletes the finished job only after those cleanup effects succeed.
Reaching the requested SoC or passing `ready_by` terminates the job. The controller first
removes its exact Tesla fallback schedule IDs (including the branch's one legacy ID), then
deletes the matching local job/plan snapshots and returns the Vehicle UI to idle. Failed
Tesla cleanup retains the terminal marker for bounded retry instead of hiding an old schedule.
An accepted stop is observed against the EVCS meter for 60 seconds before another stop may be
sent, preventing duplicate commands during normal charger ramp-down. Fresh EVCS power below
250 W is authoritative charger-idle evidence even if Tesla's change-driven charging flag is
stale; if the EVCS sample is unavailable, the controller falls back conservatively to Tesla.
Run Now records whether it enabled Grid assist: cancellation releases a module-owned toggle
immediately, while a Grid assist setting that was already enabled by the user is preserved.

### Tesla Fleet Telemetry and API budget

**Tesla Fleet Telemetry** (`TESLA_TELEMETRY_ENABLED`, off by default): an optional streaming push
mode where the car reports state via Tesla's Fleet Telemetry instead of REST polling, eliminating
billable `vehicle_data` reads/wakes for status. `lib/tesla_telemetry_bridge.py` translates the
stream to the same internal topics/state the REST path uses, so the rest of the system is
unaffected; falls back to the REST polling path when disabled. The bridge also exposes Tesla's
connection lifecycle: a disconnected stream is shown on the Vehicle tab, and an explicit
refresh uses one budget-guarded REST read instead of presenting retained telemetry as fresh.
Tesla's connectivity `CreatedAt` is preserved as the source-of-truth event time; broker
arrival time never replaces it. The bridge subscriber and dashboard use instance-unique
MQTT client IDs, so a development process can overlap the deployed process without either
losing QoS-0 lifecycle events. Subscriber transport health is tracked separately and command
acknowledgement fails closed until a source lifecycle event synchronizes a reconnected bridge.
A live home-to-away location transition clears an otherwise impossible retained home-cable
plugged/charging state; a later explicit public-charging event remains valid while away.
Known away or unplugged state keeps no-intent PV-surplus control dormant and makes no Tesla
call, while the telemetry-disabled mode preserves its rate-limited discovery fallback.
The bridge counts only live (not retained replay) signals and flushes partial batches during
disconnect/shutdown. Tesla's developer portal remains authoritative for billing; use
`scripts/tesla_seed_usage.py` to establish one dated portal baseline. The local all-in estimate
then includes paid requests and approximate streaming cost when preserving the €0.25 credit
margin. Tesla's lightweight vehicle-state endpoint is unpriced and is not counted as Data.
Fleet OAuth uses Tesla's current
Fleet Auth host and automatically refreshes and atomically persists rotated access/refresh tokens;
the runtime `.secrets` file must therefore be writable by the controller process.
Billable requests use daily base caps (300 commands, 150 data
reads and 20 wakes by default). The standard command cap expands with unused
elapsed-month credit, subject to a combined $2/day request ceiling,
plus a per-call $9.75 hard monthly guard against
Tesla's $10 credit. Safety-critical charge stops and the wake needed to deliver
them remain exempt from the spend block and are still recorded.

## ESS optimization

**AI Powered ESS Optimization**: A feature-flagged module that optimizes battery charging and discharging schedules using a dynamic-programming search over battery state-of-charge. It plans across the full available Tibber price horizon, accounts for conversion efficiency, PV/load forecasts, battery wear, stored-energy cost and seasonal reserves, and keeps Summer and Winter engines restart-isolated. Summer can optionally compare Trading, PV-first and Green conservation constraint sets through the same live engine; Trading is accepted only when its benefit clears a fixed minimum plus learned forecast risk, otherwise the best conservative plan runs. Winter charges in selected low-price windows when economically useful, permits routine self-supply above its emergency reserve, and treats forecast household coverage as a planning target rather than an additional hard reserve. Manual Override and an explicit Victron grid outage suppress **writes**, not sensing, settlement or dashboard updates. During an outage the logical 40% winter reserve is released for emergency house use; it is never written as Victron Recharge. The separate `scripts/evaluate_ess_strategies.py` tool remains read-only research and never selects dispatch.

## Web dashboard

**Web dashboard** (`frontend/`): a self-contained operator dashboard (Flask). It shows the Overview entry point, ESS tabs, current decision, a plain-language remaining-day P/L strategy, expandable hour->15-min->reasoning schedule tree (with a collapsed **previous-day settled** view and a moving today-so-far ledger row), a **live power-flow** diagram, **Trends** (toggleable SoC/price chart, actual-vs-forecast PV/load overlay, and daily final-net forecast spread with settled/latest-projection dots), a desktop **Weather** tab with toggleable chart series, sticky header status chips and a stale-backend **Server Offline** banner, guarded Victron Schedule clearing, Replan/Restart/Override/Grid assist operator buttons, and allow-listed `.env` config editing. Runs as its own process/sidecar (`python -m frontend`) or an optional in-process thread. Set `APP_ENV_PATH` when the writable `.env` lives outside the app working directory. See `frontend/README.md`.

## Weather forecasts

**Weather shadow mode** (`lib/weather.py` + dashboard Weather tab): fetches keyless Open-Meteo forecasts using `HOME_ADDRESS_LAT` / `HOME_ADDRESS_LONG`, caches them in `data/weather/`, computes Summer cooling or Winter heating anomalies relative to the trailing three-day load baseline, and builds GTI-shaped PV shadow forecasts. Panel azimuth uses a conventional compass bearing (`0=N`, `90=E`, `180=S`, `270=W`) and is converted for the provider. Fair PV comparison records both final branches after the same confidence-qualified live nowcast; a single daylight low/0 W observation is held pending, while a confirmed second source update or fresh near-sunset reading may lower the near-term forecast. `HVAC_LOAD_APPLY` and `PV_WEATHER_APPLY` default to `False`; use `python scripts/validate_forecasts.py --dir data/history` and review its fail-closed evidence gate before enabling either.

## Daikin ONECTA HVAC

**Daikin ONECTA HVAC integration** (`lib/onecta_monitor.py` + top-level **HVAC** page): optional collection of all configured Daikin units in one request every 20 minutes. It publishes retained `hvac/#` state, stores per-unit and combined today/yesterday heating/cooling kWh, and adds shadow context to optimizer history. Monitoring defaults off (`ONECTA_ENABLED=False`); startup reuses snapshots younger than 19 minutes. The separate `ONECTA_CONTROL_ENABLED=False` gate leaves unit cards visible with disabled controls and, when explicitly enabled, permits only capability-advertised, validated manual commands with delayed confirmation.

HVAC health badges distinguish errors, warnings and cautions. Hover for an explanation or click/tap the badge for diagnostic details and next steps; reported codes may be stored and are not treated as active faults without a health flag.

## AI Advisor

**AI Advisor** (dashboard "Advisor" tab): a manually-triggered, **read-only** AI review of optimizer behaviour. Daily review uses a deterministic live/plan/performance evidence pack; open questions maintain bounded conversation memory and may make multiple capped retrievals from history, the in-process log buffer, allow-listed source/documentation excerpts, live state, and explicitly named runtime JSON artifacts. Every retrieval reports its source, freshness, and truncation, while secret/environment files, arbitrary paths, shell access, writes, network tools, and control operations remain unavailable. The built-in Claude CLI path disables tools, MCP, customizations, and session persistence; API authentication is also supported. `ADVISOR_CLI_CMD` is reserved for an operator-audited **text-only wrapper** named in `ADVISOR_CLI_SAFE_EXECUTABLES`—raw agentic Claude, Gemini, and Codex commands are rejected. The Advisor recommends changes but cannot apply them. The tab also hosts two explicitly-triggered read-only evidence panels — forecast validation and the ESS strategy counterfactual — which render the same reports as their CLI counterparts; the strategy panel lists the active plan and every alternative on the identical whole-day basis described below, so its rows are directly comparable with each other and with the Today tile.
