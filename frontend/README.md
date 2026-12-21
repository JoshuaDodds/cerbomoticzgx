# cerbomoticzGx Dashboard (`frontend/`)

A self-contained web dashboard for visibility into the ESS service, with a small
set of explicit operator actions.
It shows the current decision, the full optimizer schedule (expandable hour → 15-min
→ reasoning tree, including a collapsed **previous-day settled** view), a live
power-flow diagram, day/month cost summaries, a Tibber-sourced **month-to-date
profit** chip, a **Trends** view (SoC/price + forecast accuracy + monthly net), a
desktop **Weather** view, an **AI Advisor** that
reviews recent performance on demand, and allow-listed `.env` config editing.
The guarded controls include Victron schedule clearing and a one-job EV smart-charge
workflow; EV mutations write only the dedicated job file and request a replan, while
the main controller remains the sole Fleet API writer. Config edits go to `.env`;
**Restart** publishes the existing supervised restart MQTT
message (`Cerbomoticzgx/system/shutdown=True`) and does not kill the process from
HTTP; the advisor only reads history and shells out to a local subscription CLI.

The Vehicle plan reports forecast solar, forecast grid, and source-pending energy
separately. Long jobs retain gentle deadline progress while cost-effective forecast
solar can advance a later grid share; applied jobs can also consume real surplus
between blocks after the stationary battery reaches `MINIMUM_ESS_SOC`. Solar-only
forecast blocks are capped to live surplus; mixed/grid blocks retain their planned backup.
The blue **Refresh data** action requests one explicit vehicle status check. Normal
no-intent PV-surplus ticks remain dormant when pushed state says the car is away or
unplugged; Fleet API discovery is retained only when Fleet Telemetry is disabled.
Completed EV charging does not disappear when the forward plan is rebuilt: settled
Timeline quarters show ABB-measured delivered kWh, average kW, EV SoC endpoints, and
the portion of measured grid import/cost proportionally attributed to EV load. The
remaining energy is labelled PV/home-battery rather than incorrectly described as
free energy.
On mobile, the Power Flow diagram uses content-budgeted detail rows and a capped
Battery-card height so expanded BMS telemetry neither crosses the card border on
short screens nor leaves an oversized empty tail on tall screens.

## Architecture / separation of concerns

```
frontend/
  __main__.py        # python -m frontend
  server.py          # Flask routes + run()/run_in_thread()
  data.py            # plan/history/.env readers, hour grouping, day/month/accuracy summary, Tibber MTD
  live.py            # read-only MQTT subscriber -> live snapshot (SSE source)
  advisor.py         # read-only AI advisor: builds the prompt, shells out to a subscription CLI, streams the review
  config_schema.py   # declarative settings schema (drives the config view + advisor's allow-listed tunables)
  templates/index.html
  static/css/app.css
  static/css/app.mobile.css  # phone-only overrides at <=680px; desktop rules stay untouched
  static/js/app.js         # core render + polling; calls the view modules defensively
  static/js/powerflow.js   # self-contained Live power-flow SVG (window.renderPowerFlow) — VRM-style cards in the Victron topology; responsive (desktop 3-column / phone centre-hub)
  static/js/charts.js      # self-contained SoC+price horizon SVG + monthly net chart
```

The two view modules are loaded before `app.js` and invoked inside `try/catch`, so a
failure in either is isolated and cannot break the core dashboard.

- The **main service** publishes its plan as JSON (atomic write) to
  `AI_PLAN_EXPORT_PATH` (default `/dev/shm/cerbo_ai_plan.json`) on every optimizer
  run, including `planning_policy` metadata for the daily-settlement selector.
  Plan/history/live views only read that file plus `.env`; explicit operator POST
  routes import control helpers inside the request handler.
- Control-action colors: IDLE (grey), RETAIN (amber), BUY (blue), SELL (green).

## Running

Standalone (recommended — own process / container sidecar):

```bash
pip install -r requirements.txt          # adds flask
python -m frontend                        # serves on FRONTEND_HOST:FRONTEND_PORT
```

Optional in-process (daemon thread) from the main service — set `FRONTEND_ENABLED=True`
in `.env` and the main service launches it during `post_startup()`. The launch is
guarded (try/except), so a dashboard failure can never crash the controller:

```python
from frontend.server import run_in_thread
run_in_thread()
```

### Container sidecar

Run a second container/process from the same image with command `python -m frontend`,
sharing the host's `/dev/shm` (so it can read the published plan). Expose
`FRONTEND_PORT`.

## Config

| Setting | Default | Purpose |
|---|---|---|
| `FRONTEND_ENABLED` | `False` | run the dashboard in-process (daemon thread) from the main service |
| `AI_PLAN_EXPORT_PATH` | `/dev/shm/cerbo_ai_plan.json` | where main publishes the plan / dashboard reads it |
| `FRONTEND_HOST` | `0.0.0.0` | bind address |
| `FRONTEND_PORT` | `8080` | bind port |
| `EV_SMART_CHARGE_ENABLED` | `False` | publish shadow target/deadline plans without vehicle commands |
| `ONECTA_ENABLED` | `False` | start read-only Daikin HVAC state/energy monitoring and retained `hvac/#` publishing |
| `ONECTA_CONTROL_ENABLED` | `False` | enable guarded manual controls on the top-level HVAC page; read-only unit cards remain visible while disabled |
| `ONECTA_POLL_INTERVAL_MIN` | `20` | all-unit refresh cadence (about 72 reads/day); startup reuses cached data younger than 19 minutes |
| `EV_SMART_CHARGE_APPLY` | `False` | allow the main EV controller to reconcile the reviewed plan through Fleet API; requires Fleet Telemetry for command acknowledgement |
| `EV_PV_SURPLUS_REMINDER_ENABLED` | `True` | send one daily, normal-priority Pushover nudge when an eligible unplugged car could use forecast-sustainable protected PV |

## Views

- **Header**: a sticky status strip (action, SoC, price, **Today** net, **Month**
  net) + clock. **Today** and **Month** are signed € chips — green `+` for profit,
  red `−` for loss, no "profit"/"cost" word. **Month** is the sum of this month's
  settled daily totals (`Σ export_reward − Σ import_cost` from the history).
  If the backend stops responding, an accessible **Server Offline** banner appears
  after the live-feed grace period while the dashboard retains its last good values.
- **HVAC**: appears between Battery and Victron when ONECTA monitoring has a valid
  snapshot. Its daily energy rail separates heating and cooling; each always-visible
  unit card combines room/target temperature, operating state, and only the controls
  that unit currently advertises. Temperature taps are coalesced into one write after
  a short pause, and operating-mode buttons explain their behavior on hover/focus.
  When ONECTA control is disabled, the same data remains visible and every control
  is disabled.
  On phones, `app.mobile.css` compacts the header into logo + action/SoC pill + clock
  with the full status strip as a horizontal swipe row; the current price chip sits at
  the end of that swipe row. External Battery/Venus iframe views are scaled to 90%
  inside their panes on phones so more of the embedded page is visible.
- **Overview** (always visible): metric cards (action, SoC, price, day net, next SELL,
  PV remaining) + the current decision and its plain-English reason. The Solar card's
  main number is the optimizer-adjusted remaining PV for the rest of today; the
  original source value is shown underneath as `VRM forecast: ... kWh remaining`, so
  the card and schedule use the same number without hiding where the raw forecast
  came from.
  The P/L summary begins with a short, human-readable description of the remaining
  buy/charge, hold, and sell strategy from now until midnight.
- **Live** (tab): real-time power-flow diagram (v2) — **VRM-style info cards** laid
  out in the real Victron **physical topology**: Grid — **Inverter/Charger** — AC
  Loads across the AC bus; the Inverter/Charger linked down to the Battery; **Solar
  DC-coupled to the Battery**; and **EV** + **Gas** hanging off the AC Loads as two
  compact cards. Box sizes are **deliberately non-uniform** — a wider central
  Inverter/Charger + Battery column with smaller EV/Gas cards, echoing the Victron
  GUI-v2 proportions (fonts scale per box). Cards are wired with smooth **HASS-style
  connectors**; each wire stays **faintly visible** so the topology always reads, and
  **source-coloured dots** ride it in the direction of real power (grid import/export,
  battery charge/discharge). Each card carries richer telemetry — Grid & AC-Loads
  **per-phase L1/L2/L3**, Grid **Tibber import/cost + export/reward today** with its
  source update time, AC Loads' **house-only energy today** (Victron/VRM whole-site
  consumption minus authoritative ABB EV energy), Battery **temp · V · A · SoC ·
  time-to-go**, Solar Watts + today's kWh, EV power + lifetime energy plus
  authoritative ABB energy today, Gas m³ — and
  the **Inverter/Charger** card shows the live SystemState word (mirroring
  `lib/constants.py`); the Grid headline shows **► import / ◄ export**. The SVG is
  **responsive** — it measures its container
  and re-lays everything to fill the full width **and** height (good for embedding on
  any screen) via a `ResizeObserver`. On phones it switches to a **VRM-style portrait
  layout** built around a centre **MP-II hub**: Grid and AC Loads as the top corners,
  Battery bottom-left, and the right column stacking **EV above a dropped-down Solar**
  (EV wired up to AC Loads), with a small **Gas** card centred at the bottom. The four
  hub-adjacent cards (Grid, AC Loads, Battery, EV) are evenly spaced, and the
  Solar→Battery line curves so its flowing particles read clearly. Each card shows a
  big split value (large number, small unit) over compact labelled detail rows.
  To preserve the near-single-screen mobile diagram height, the phone Grid card
  prioritises Import, Export, and Updated over its phase rows; AC Loads retains all
  three phases beneath its compact house-only day total. Desktop/tablet retain the
  Grid phases as well as the new accounting. Dependency-free, built once and mutated in
  place, updated via the live SSE push; the **EV** and **Gas** cards appear when
  `ev_w` / the plan's `gas_m³` are present. (Note: the **top-nav "Live"** entry is a
  different thing — an iframe to the external `https://venus.hs.mfis.net/app/` dashboard;
  this SVG power-flow is the **ESS view's "Live" sub-tab**.)
- **Trends** (tab): HA-style metric cards (**self-sufficiency %**, **self-consumed
  solar %**, **grid balance** bar) above a gradient SoC% + buy-price line chart with
  a `now` marker and clickable series legends, an actual-vs-forecast PV/load overlay,
  plus a **monthly net forecast-spread chart** (`/api/history/month`). Replans are
  reduced to the latest forecast in each 15-minute period so restarts or button-triggered
  recalculations cannot receive extra statistical weight. Complete settled days show the
  middle 50% box, median centre, full lowest-to-highest observed range, and a solid
  settled-actual point. Valid temporal revisions are never mislabelled as statistical
  outliers. Settled spreads require at least 75% quarter-hour coverage plus near-midnight
  first/last observations; sparse or partial historical days remain actual-only. Today may
  show its partial spread and uses a hollow latest-full-day-projection point, while settled
  net so far remains available in the tooltip rather than being compared on the same axis.
  No historical forecast spread is inferred or backfilled.
- **Schedule** (tab): expandable hour → 15-min → reasoning tree, color-coded by
  control action, with a per-hour timeline bar and aggregates. For today, the
  timeline starts at midnight with settled history rows, then flows into the forward
  plan from the active slot onward (`NOW` highlighted, auto-scrolls to now). A
  moving ledger row sits above the currently running hour and shows the settled
  cost/profit accumulated from midnight to now. A collapsed **"Previous day"** row
  above the tree expands into the prior day's
  *settled* schedule (`/api/history/day`) for a continuous 2–3 day view; past-day
  consumption is derived from the cumulative load counter in the cycle records.
  On phones, the wide table reflows into stacked hour cards and the current hour
  starts expanded. Closed rows are labelled and coloured from measured outcomes;
  the prior plan remains backend comparison data only. EV energy is sourced from
  the ABB totalizer. New sessions show ABB-observed start/stop times, while older
  records without transition events say that energy was measured within the
  displayed 15-minute interval instead of presenting the interval boundary as an
  exact charging start.
- **Victron Schedule** (tab): subscribes to the five authoritative
  Victron/CerboGX scheduled-charge slots and explicitly reads their current
  `Day`, `Start`, `Duration`, and `Soc` settings whenever the tab opens. Changes
  made by the optimizer, Cerbo UI, or another controller therefore update live;
  the optimizer plan is only a startup fallback. The **Clear schedule** button
  calls the same broker helper used internally to disable those five slots.
- **Vehicle** (top-level page beside Victron, also in the mobile menu): creates one durable Tesla charge-by job (1–100% target and an
  offset-aware deadline), shows feasibility/cost/savings, and presents the plan as readable
  day-by-day rows with exact windows, kWh, SoC progress, price status, cost and energy source.
  Long-horizon jobs protect gentle daily progress and can advance it with forecast solar when
  that is cheaper than the later energy displaced; shorter jobs remain deadline-first. Pause, resume and
  cancel request an immediate ESS replan. Planning and application have separate gates;
  below 50%, the planner uses the requested percentage while Tesla receives a 50% limit.
  In apply mode the service requests Stop on the first control tick observing the goal.
  Delayed telemetry or command delivery can cause overshoot. No onboard fallback is
  installed for a local goal. After completion, ordinary PV surplus cannot restart the
  same plug session until a new connection is observed or a new request takes over.
  For targets of 50% and above, a single contiguous block is mirrored as a Tesla schedule, while
  multi-block plans show their distinct continuous deadline fallback explicitly. Neither path
  alters unrelated user schedules. With EVCS balancing enabled, local delivery during
  grid charging ends current-command retries. Changing the station maximum during
  delivery does not require a matching Fleet request. An ordinary
  active block already charging at service startup skips a redundant future-start
  schedule. Preview mode gates only these new
  smart slots; existing excess-solar Tesla control remains active independently. In apply mode,
  saving or editing a job immediately reconciles its target SoC even before a new optimizer
  snapshot exists and even while the car is away/unplugged. The controller retries at Tesla's
  60-second acknowledgement interval until pushed `ChargeLimitSoc` confirms the target, then
  stops spending commands. A confirmed
  Fleet stop refreshes the retained Vehicle status immediately; if a change-only Tesla status
  remains stale, dedicated EV-meter standby power (≤100 W) is shown as idle in the dashboard.
  The usage panel starts from a dated Tesla developer-portal reconciliation and reports paid
  Fleet requests plus approximate live (not retained MQTT replay) streaming signals against
  the $10 monthly credit. Tesla's lightweight vehicle-state endpoint is unpriced and is not
  counted as Data. The unrounded all-in estimate hard-blocks normal calls at $9.75, with
  separate daily runaway caps preventing a defective retry loop from consuming the monthly
  allowance at once; safety-critical stops retain their explicit bypass.
  Identical budget-block messages are emitted at most once per 15 minutes.
- **Weather** (desktop tab): visualizes cached Open-Meteo temperature/cloud patterns
  and shadow-mode HVAC load / GTI summaries with clickable series legends. It is
  observational unless `HVAC_LOAD_APPLY` or `PV_WEATHER_APPLY` are deliberately
  enabled after validation. HVAC evaluates cooling anomalies in Summer Mode and
  heating anomalies in Winter Mode against the trailing three days. Panel azimuth
  is entered as a conventional compass bearing (`0=N`, `180=S`) and converted for
  Open-Meteo internally.
- **Advisor** (tab): a manually-triggered, read-only AI review. Daily review uses a
  deterministic live/plan/performance pack. Open questions maintain bounded
  conversation memory and may iteratively retrieve capped evidence from history,
  the in-process log buffer, allow-listed repository source/docs, live state, and
  explicitly named `/dev/shm` JSON artifacts. Results retain sanitized, collapsible
  run details plus source/freshness/truncation metadata. Raw `.env`, `.secrets`,
  arbitrary paths, shell/network tools, writes, and controls are unavailable.
  The built-in Claude CLI path disables tools, MCP, customizations, and session
  persistence; API authentication is also supported. `ADVISOR_CLI_CMD` is only for
  an operator-audited text-only wrapper listed in
  `ADVISOR_CLI_SAFE_EXECUTABLES`; raw agentic Claude, Gemini, and Codex commands are
  rejected. Legacy `NEED_HISTORY` / `NEED_CONFIG` directives remain compatible with
  the bounded structured retrieval protocol. The persisted chat keeps exact recent
  exchanges plus a compact representation of older turns; saved run details and
  sources survive reload. Individual exchanges may be copied or deleted, while
  **Clear chat** starts a fresh session.
- **Configuration** (tab): click any value to edit it (number/select), confirm, and Save.
  Numeric settings expose schema min/max bounds and the server rejects out-of-range
  writes. Seasonal mode, battery reserve/limits, and tariff values appear first in
  the ESS groups; optimizer internals remain editable under **Advanced settings**.
  This disclosure does not alter `.env`, the API allow-list, or the AI Advisor's
  view of tunables. `WINTER_MODE` selects Green/Winter after the supervised
  restart; the Summer comparison switch compares Trading, PV-first and Green
  conservation. Green can replenish household energy from the grid and does not
  routinely export battery energy.
  On phones, descriptions sit behind an info toggle so edit targets remain large.

## Config knobs — how writes propagate

Editing a setting writes it to `.env` (the durable source of truth) via an
allow-listed, type-validated, atomic write. If Kubernetes mounts the writable env
file somewhere else, set `APP_ENV_PATH` so the dashboard writer, runtime reader,
and watcher all use the same file. The main service picks it up because:

- `lib.config_retrieval.retrieve_setting()` re-reads `.env` on every call, so the
  value applies on the **next optimization/decision cycle** (and it republishes the
  `Cerbomoticzgx/config/<KEY>` MQTT mirror on that read), and
- `lib.config_change_handler.ConfigWatcher` detects the file change and runs any
  per-key handler (e.g. a restart for `ACTIVE_MODULES`, `WINTER_MODE`, or
  `APPLIANCE_OPTIMIZATION_ENABLED`). Appliance price deferral is active in either
  ESS season when `APPLIANCE_OPTIMIZATION_ENABLED` and the existing
  `HOME_CONNECT_APPLIANCE_SCHEDULING` master switch are enabled; preferred
  dishwasher-program enforcement remains governed by the Home Connect master.
  A non-preferred run follows the appliance-owned safety sequence—abort, wait
  for `Ready`, then send the preferred program—without dashboard-side
  door/remote-start preconditions.
  Changes to `VICTRON_HARDWARE_MIN_SOC` are applied immediately; startup and
  optimizer cycles also reconcile that independent hard floor.

Only keys in `config_schema.py` are writable. Runtime *control* values that live in
`GlobalState`/the MQTT bus (e.g. `ess_net_metering_enabled`) are a separate future
class of knob and will be written via `STATE.set()` instead of `.env`.

The config view intentionally omits obsolete grid-charge price cap knobs. Forced
grid charging is now selected by modeled path economics; the remaining
`ESS_MAX_GRID_CHARGE_SOC` setting only limits the SoC target of grid charging, while
PV surplus may still charge above it.

## Real-time data

`frontend/live.py` subscribes (read-only) to the same broker the main service uses
(`MOSQUITTO_IP`) and caches the latest value for SoC, price, grid/PV/battery/load
power, AC setpoint, Tibber daily import/export/cost counters, and the published
`ai_mode`/`ai_reason`/`feed_in_limit_state`. For the **v2 power-flow cards** it also
caches the richer per-component telemetry: **grid & AC-loads per-phase L1/L2/L3**,
**battery temperature / voltage (LFP pack) / current / time-to-go**, the
**inverter system-state code**, **EV lifetime energy + session time**, Tibber's
daily-counter update timestamp, the VRM cumulative consumption counter, and the
ABB EV day counter. House-only daily energy is re-anchored to the latter two
authoritative totals whenever VRM refreshes, while fresh AC-out minus EV power is
integrated between anchors for real-time movement. Gaps longer than two minutes are
not extrapolated, and midnight resets the accumulator. Topic
choices mirror `lib/constants.py`; any topic a given Venus OS build doesn't publish
simply stays `None` and the UI hides that line. **Newly-added subscriptions only
take effect when the dashboard process (re)starts** — the MQTT subscriber registers
its topic list once at startup.
The UI receives these via a **Server-Sent Events push** (`/api/live/stream`) — the
server streams a fresh snapshot the instant a new MQTT value arrives, so the
Overview, day summary, and Live diagram update in real time with no polling lag.
A slow 20s poll of `/api/live` remains as a fallback if the stream drops or is
proxy-buffered. The values overlay the slower plan snapshot. A green/grey dot on
the "Now" card shows whether the live feed is
connected; if it's offline the UI falls back to plan values. No new config — it
reuses `MOSQUITTO_IP` and `VRM_PORTAL_ID`.

## API

- `GET /api/plan` — current decision, `planning_policy`, hour-grouped schedule, day
  summary, month-to-date net (`mtd_net`, from settled history), staleness, and both
  raw VRM PV remaining (`pv_remaining_raw_*`) and optimizer-adjusted PV remaining
  (`pv_adjusted_remaining_*`) for the Solar card.
- `GET /api/live` — live MQTT values (SoC, price, grid/PV/battery/load/EV W, …).
- `GET /api/live/stream` — Server-Sent Events; pushes a live snapshot on each MQTT update.
- `GET /api/history/month` — per-day net €/profit for the current month (Trends chart).
- `GET /api/history/accuracy` — recent actual-vs-forecast PV/load slots.
- `GET /api/weather` — cached Open-Meteo forecast and shadow-mode impact summary.
- `GET /api/history/day?days_back=1` — a prior day's settled hour-tree (previous-day view).
- `POST /api/advisor` — run the read-only advisor (default review, or `{ "question": … }`).
- `GET /api/advisor/stream?question=…` — Server-Sent Events stream of the advisor run.
- `GET /api/advisor/latest` — persisted advisor chat session restored on refresh.
- `POST /api/advisor/clear` — clear the persisted advisor chat session.
- `GET /api/config` — settings schema with current values.
- `POST /api/config` — `{ "key": ..., "value": ... }`, writes one allow-listed setting.
- `POST /api/replan` — ask the main service to re-run the optimizer now.
- `POST /api/restart` — request the existing supervised service restart via MQTT.
- `POST /api/control/ai-override` — toggle AI ESS override; enabling idles Victron once
  and makes the optimizer stand down until toggled off.
- `POST /api/control/grid-assist` — toggle the existing manual grid-assist/retain mode
  (`grid_charging_enabled`) so grid covers loads and the battery is held. Grid assist alone
  never starts the car; together with Vehicle **Start**, it authorizes an immediate full-rate
  grid-backed EV charge.
- `POST /api/control/ev-charge` — manual EV **Start/Stop** (Vehicle page). Sets the dedicated
  `ev_charge_requested` intent. Start requires Grid assist; without it the endpoint returns
  HTTP 409 (`grid_assist_required`) before writing intent or publishing a control topic.
  Smart and protected-PV charging run independently and do not need manual Start.
  Stop records an imperative
  request which stays latched until confirmation or bounded escalation, so it works when intent
  was already off and suppresses the current smart block.
  The Vehicle charge-control card shows request delivery and live charger power separately;
  an HTTP success means the intent was accepted, not that charging has physically changed.
  A rejected Start is shown as blocked, with no request queued.
  A duplicate action is held for 30 seconds after acceptance; the opposite action remains
  available, and the Vehicle page exposes the existing Grid assist toggle. Button
  feedback clears after 60 seconds. A pending controller decision is shown only
  while the retained intent is on, Grid assist is on, the original request is
  under 15 minutes old, and the controller decision is under three minutes old.
  Manual Start authorization has no age timeout while Grid assist is on. After
  progress feedback ages out, the card still reports that manual grid charging
  is enabled. Stop or disabling Grid assist ends that authorization; physical
  charging remains under normal controller reconciliation.
  The controller uses command-first, delayed wake escalation, and local-meter stop
  verification even if pushed location/plug state is stale. An accepted stop receives a
  60-second EVCS observation grace before another stop can be sent. Fresh EVCS idle power also
  prevents a stale Tesla charging flag from reopening that completed stop lifecycle. Start restores the configured
  full-rate request (bounded by the configured kW and 1–25 A/phase ceilings), verifies `ChargeCurrentRequest`
  within 60 seconds, and continues guarded reconciliation while the explicit override remains
  active. EVCS power is delivery evidence only, so a
  Maxem reduction cannot cause repeated Fleet current commands.
  While home and plugged, Tesla-app/onboard starts and stops are observations rather than
  overrides: unauthorized starts are stopped, authorized starts are adopted, and an external
  stop inside an active block is reconciled. Only the dashboard Stop suppresses that block.
- `GET /api/ev/smart-charge` — current durable EV charge job and matching plan snapshot.
- `PUT /api/ev/smart-charge` — create/replace the job with `{target_soc, ready_by}`. With apply
  enabled, the durable job immediately becomes an independently verified Tesla charge-limit
  obligation; fallback-schedule representability cannot postpone it.
- `DELETE /api/ev/smart-charge` — cancel the job.
- `POST /api/ev/smart-charge/action` — pause/resume a job, or execute `run_now` when the
  applied plan is one contiguous same-day window. Run Now waits for the optimizer's
  single-writer lock before changing durable intent, rebuilds Vehicle/Timeline costs and
  enables Grid assist atomically with that replan. Multi-window/multi-day plans do not expose
  the button.
- Completed/expired smart jobs are lifecycle-cleaned automatically: the controller removes only
  its deterministic Tesla schedule IDs before deleting the matching job/plan files. This cleanup
  remains allowed after apply is switched off, but cannot start or alter an active shadow plan.
  Run Now additionally returns the Victron setpoint to 0 W and confirms a 5 A Tesla idle request
  before its local artifacts disappear. Cancel releases Grid assist immediately when Run Now
  enabled it, but preserves Grid assist when it was already enabled before Run Now.
- `POST /api/victron/clear-schedule` — clear the five Victron scheduled-charge slots.
- `POST /api/victron/request-schedule` — request all current slot settings through
  Victron MQTT; their `N/...` responses flow through the live SSE snapshot.
- `GET /healthz` — liveness.

## Notes / roadmap

- No authentication in v1 by design: this is an internally deployed trusted-LAN
  operator app, no egress is allowed, and unauthenticated LAN users are intended
  to have full access. Add a reverse proxy / auth before exposing beyond the LAN,
  especially now that config is writable and schedule clearing is exposed.
- **Done:** ✅ (1) SoC + price horizon chart; ✅ (2) live power-flow diagram (rebuilt
  HASS-style, source-coloured direct flows); ✅ (4) **historical performance** — monthly
  net chart + month-to-date chip (sum of settled daily totals); ✅ (6) unified past-actuals +
  forward-plan timeline, plus a collapsed **previous-day settled** view; ✅ **AI
  Advisor** (Phase 1) — read-only, on-demand, plain-language review + Q&A; ✅
  mobile-responsive phone layout with bottom navigation, a guarded Menu sheet, and
  focused Live/Trends/Advisor/Victron Schedule/Configuration views that hide the
  overview cards on phones; ✅ forecast-accuracy overlay; ✅ desktop Weather tab;
  ✅ best-daily-settlement selector and path-economic grid charging; ✅ clickable
  chart legends; ✅ runtime Override and Grid assist controls; ✅ Solar card alignment
  with the optimizer PV nowcast while preserving the source-labelled VRM forecast.
- Roadmap (next up):
  - (3) More runtime control toggles, if needed, should follow the `STATE.set` /
    retained-MQTT pattern used by Override and Grid assist.
  - (7) **Battery-health** widget — cycles/day and €-per-cycle, to watch wear vs gain.
  - (8) **Auth / reverse-proxy** hardening.
  - (9) **CSV export** of plan + history for offline analysis.
  - Advisor **Phase 2/3** — approve-to-apply for bounded tunables (dry-run backtested),
    then model-proposed code changes via PR (human-gated). See root `TODO.md`.

### EVCS power authorization (16 November 2026)

Manual Grid assist + Start and applied smart charging retain Tesla command
control. When charging is authorized, the backend also requests Victron EVCS
instance 40 Manual mode and charging enabled, using non-retained numeric MQTT
writes. This is not a new dashboard control or configuration write surface.
An active job/manual obligation may attempt budget-guarded Fleet recovery every
five minutes during telemetry loss; the service still requires fresh vehicle
state and confirms actual delivery separately through local power observations.

The Fleet budget snapshot exposes effective daily caps plus configured base caps.
The standard command cap can use unused elapsed-month credit; custom command
caps and data/wake caps remain fixed. Ordinary requests retain the aggregate
$2 daily and $9.75 monthly guards. Safety Stop can bypass these guards.

### Telemetry gaps (23 November 2026)

The timeline labels incomplete/stale meter intervals and impossible SoC jumps as
unknown, including legacy history after an observed service gap. Hour aggregates
with missing measurements show dashes instead of zero-cost energy. Raw history
is preserved; cumulative daily totals may recover without reconstructing the
missing interval allocation. See [the gap repair notes](../docs/TELEMETRY_GAP_FIX_2026-11-23.md).
