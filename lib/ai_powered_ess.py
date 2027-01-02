"""
AI-powered ESS optimization engine.

This module computes a cost-optimal battery charge/discharge plan over the
available Tibber price horizon (today, and tomorrow once published ~13:00) using
a dynamic-programming search over a discretized battery state-of-charge (SoC).

Design notes
------------
* The DP enumerates transitions between discretized SoC levels for every price
  slot. For each transition it derives the AC grid energy required (taking
  charge/discharge efficiency, PV and load forecasts into account), enforces
  power and SoC-reserve limits, and accumulates the monetary cost using the
  per-slot *buy* price for imports and *sell* price for exports.
* Stored energy needed for a bounded period beyond the visible price horizon is
  given a continuation value. This prevents both a 48-hour plan and a truncated
  same-day plan from dumping household energy merely because the input ends.
  The credit is capped by forecast household need, so surplus energy is still
  available for profitable export.
* Negative prices are handled naturally by the cost function (importing at a
  negative price is revenue; exporting at a negative price is a loss, so the
  optimizer avoids it). The caller additionally hard-limits grid feed-in to 0W
  while the current price is negative (see energy_broker.run_ai_optimizer).

All energy is in kWh, power in kW, prices in currency/kWh, durations in hours
unless otherwise noted.
"""
import logging
import hashlib
import json
import math
import os
import tempfile
import time
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
from pathlib import Path

from dateutil import parser as date_parser

from lib.ess_tariff import exchange_price, export_limit_kwh, export_rate, feed_in_limit, price_interval_hours
from lib.config_retrieval import retrieve_setting
from lib.forecast_projection import PV_SURPLUS_FULL_SOC

# Defaults for tunables that can be overridden via .env (see OptimizationEngine).
# Seasonal SoC reserve (percentage) kept in the battery at all times.
MIN_SOC_RESERVE_WINTER = 40.0
MIN_SOC_RESERVE_SUMMER = 5.0

# DP SoC discretization step (percentage points). Smaller = finer control but
# more compute (states scale as 100/step). Must divide 100 sensibly.
SOC_STEP = 5.0

# Numerical tolerance used for float comparisons.
EPS = 1e-6

# Victron exposes five scheduled-charge entries. This is a hardware/control
# contract rather than a user tunable, so enforcement and reporting must share
# one code constant and cannot drift from the device limit.
VICTRON_CHARGE_WINDOW_BUDGET = 5

# Canonical CONTROL ACTION (what we COMMAND) — the single label shown by the
# console, web UI, plan JSON and history so every surface agrees. Labelled by the
# commanded setpoint, not the predicted energy flow.
CONTROL_ACTIONS = ('IDLE', 'RETAIN', 'BUY', 'SELL')

# What the battery is doing under each control action (for the "Battery" line).
CONTROL_BATTERY = {
    'IDLE': 'Victron-managed (self-consume / charge surplus PV / export when full)',
    'RETAIN': 'held — house load covered from the grid',
    'BUY': 'charging from the grid',
    'SELL': 'discharging to the grid',
}

# Internal daily-settlement policy constants. These are intentionally code-only:
# the threshold adapts from local history instead of adding more user-facing knobs.
DAILY_POLICY_HISTORY_DAYS = 21
DAILY_POLICY_FALLBACK_EXCEPTIONAL_EUR = 6.0
DAILY_POLICY_MIN_EXCEPTIONAL_EUR = 3.0
DAILY_POLICY_MAX_EXCEPTIONAL_EUR = 25.0
DAILY_POLICY_FALLBACK_RISK_EUR = 1.5
DAILY_POLICY_MAX_RISK_EUR = 20.0
DAILY_POLICY_SPIKE_MULTIPLIER = 1.75
DAILY_POLICY_SPIKE_ABSOLUTE_EUR = 0.25


def control_action_for(action, soc_start, soc_end, grid_energy):
    """Map an internal plan step to the canonical control action we command.

    * ``BUY``    — force charge from the grid (SoC rising with grid import).
    * ``SELL``   — force discharge to the grid (battery actually discharges, SoC falls).
    * ``RETAIN`` — force the grid to cover the load so the battery is held
                   (grid-assist: a hold that imports).
    * ``IDLE``   — neutral setpoint; Victron decides. Covers PV surplus, self-supply,
                   and a hold where PV already covers the load. The real import/export
                   is only known retroactively.
    """
    if action == 'buy' and grid_energy > EPS:
        return 'BUY'
    if action == 'sell' and soc_end < soc_start - EPS:
        return 'SELL'
    if action == 'hold' and grid_energy > EPS:
        return 'RETAIN'
    return 'IDLE'


def _safe_float(setting_name: str, default: float) -> float:
    """Return a setting parsed as float, falling back to a safe default."""
    raw = retrieve_setting(setting_name)
    if raw in (None, "", "None"):
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        logging.warning(
            "AI_ESS: Unable to parse %s value '%s'; using default %s.",
            setting_name,
            raw,
            default,
        )
        return default


def _coerce_datetime(value) -> datetime:
    """Coerce a price-point 'start' (datetime or ISO-8601 string) to datetime.

    Tibber returns ISO-8601 strings (e.g. ``2026-06-13T13:00:00+02:00``) while
    unit tests pass real ``datetime`` objects. Both must be supported.
    """
    if isinstance(value, datetime):
        return value
    return date_parser.parse(value)


def _as_float(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _clamp(value, low, high):
    return max(low, min(high, value))


def _percentile(values, q):
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    q = _clamp(float(q), 0.0, 1.0)
    pos = (len(vals) - 1) * q
    lower = int(pos)
    upper = min(lower + 1, len(vals) - 1)
    if lower == upper:
        return vals[lower]
    frac = pos - lower
    return vals[lower] * (1.0 - frac) + vals[upper] * frac


def _continuation_assumptions(engine, prices, net_loads, slot_h):
    """Return one bounded end-of-horizon household continuation model.

    The visible price horizon is an input boundary, not evidence that the house
    stops consuming energy.  Value only the forecast positive net load for a
    configured number of unknown hours, and value it at an upper-quartile
    avoided-import price.  Applying this helper in both the DP and candidate
    comparison prevents calendar-boundary bias without inventing a windfall for
    a full battery.
    """
    # The factor is the master switch for *all* continuation value, including
    # the operator-provided expected peak.  Applying it before ``max`` made a
    # configured factor of zero ineffective whenever EXPECTED_PEAK was set.
    reference_price = max(
        _percentile(prices, 0.75) or 0.0,
        engine.expected_peak_price,
    )
    price = reference_price * engine.terminal_value_factor
    continuation_h = max(
        0.0, _safe_float('ESS_ADAPTIVE_UNKNOWN_HORIZON_HOURS', 6.0))

    # The visible horizon normally ends overnight.  A whole-horizon mean
    # dilutes those hours with daytime PV-surplus slots and can protect only
    # half the energy the next overnight period actually needs.  Reuse the
    # trailing continuation-sized slice as the closest time-of-day analogue;
    # when the visible tail is shorter, scale its rate to the requested hours.
    slot_h = max(float(slot_h or 0.0), EPS)
    tail_slots = max(1, int(math.ceil(continuation_h / slot_h)))
    trailing = list(net_loads[-tail_slots:]) if net_loads else []
    trailing_h = max(slot_h * len(trailing), EPS)
    trailing_positive_net_kw = (
        sum(max(0.0, value) for value in trailing) / trailing_h
    )
    continuation_dc_kwh = (
        trailing_positive_net_kw * continuation_h
        / max(EPS, engine.discharge_efficiency)
    )
    return {
        'terminal_price_eur_per_ac_kwh': price,
        'continuation_dc_kwh': continuation_dc_kwh,
        'continuation_hours': continuation_h,
    }


def _date_key(value):
    try:
        return _coerce_datetime(value).date()
    except Exception:
        return None


def _slot_net_eur(step):
    """Forecast settlement contribution for one slot: reward minus cost."""
    grid = _as_float(step.get('grid_energy'), 0.0) or 0.0
    price = _as_float(step.get('price'), 0.0) or 0.0
    sell = _as_float(step.get('sell'), price)
    if sell is None:
        sell = price
    if grid > EPS:
        return -grid * price
    if grid < -EPS:
        return -grid * sell
    return 0.0


def _policy_round(value, digits=3):
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return value


def _opportunity_model_from_history(history_dir=None, days=DAILY_POLICY_HISTORY_DAYS):
    """Infer what counts as a large future opportunity from local history.

    Uses completed-day net outcomes as the "normal win" distribution, settlement
    prediction errors as forecast risk, and observed prices for spike detection.
    Falls back to conservative defaults when history is absent or too sparse.
    """
    model = {
        'source': 'fallback',
        'history_days': 0,
        'daily_profit_samples': 0,
        'settlement_error_samples': 0,
        'price_samples': 0,
        'exceptional_threshold_eur': DAILY_POLICY_FALLBACK_EXCEPTIONAL_EUR,
        'forecast_risk_eur': DAILY_POLICY_FALLBACK_RISK_EUR,
        'historical_price_p95': 0.60,
    }
    try:
        root = Path(history_dir or retrieve_setting('HISTORY_DIR') or 'data/history')
        if not root.exists():
            return model

        today = datetime.now().date()
        daily_latest = {}
        settlement_error_by_day = {}
        prices = []
        files = sorted(root.glob('ess-*.ndjson'), reverse=True)
        considered = 0
        for path in files:
            if considered >= max(1, int(days)):
                break
            try:
                file_day = datetime.strptime(path.stem.replace('ess-', ''), '%Y-%m-%d').date()
            except ValueError:
                file_day = None
            if file_day is not None and file_day >= today:
                continue
            considered += 1
            with path.open() as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    ts = rec.get('ts')
                    try:
                        when = _coerce_datetime(ts) if ts else None
                    except Exception:
                        when = None
                    rec_day = when.date() if when else file_day

                    price = _as_float(rec.get('price_buy'))
                    if price is not None:
                        prices.append(price)

                    if rec.get('kind') == 'settlement':
                        pred = _as_float(rec.get('predicted_net_eur'))
                        actual = _as_float(rec.get('actual_net_eur'))
                        if pred is not None and actual is not None and rec_day is not None:
                            settlement_error_by_day[rec_day] = (
                                settlement_error_by_day.get(rec_day, 0.0) + abs(actual - pred)
                            )
                        continue

                    imp_cost = _as_float(rec.get('day_import_cost'))
                    exp_reward = _as_float(rec.get('day_export_reward'))
                    if imp_cost is None or exp_reward is None or rec_day is None:
                        continue
                    net = exp_reward - imp_cost
                    prev = daily_latest.get(rec_day)
                    if prev is None or (when is not None and when > prev[0]):
                        daily_latest[rec_day] = (when or datetime.min, net)

        profits = [net for _, net in daily_latest.values() if net > EPS]
        exceptional = _percentile(profits, 0.75)
        if exceptional is None:
            exceptional = DAILY_POLICY_FALLBACK_EXCEPTIONAL_EUR
        exceptional = _clamp(
            exceptional,
            DAILY_POLICY_MIN_EXCEPTIONAL_EUR,
            DAILY_POLICY_MAX_EXCEPTIONAL_EUR,
        )

        daily_errors = list(settlement_error_by_day.values())
        risk = _percentile(daily_errors, 0.75)
        if risk is None:
            risk = DAILY_POLICY_FALLBACK_RISK_EUR
        risk = _clamp(risk, 0.0, DAILY_POLICY_MAX_RISK_EUR)

        p95 = _percentile(prices, 0.95)
        if p95 is None:
            p95 = model['historical_price_p95']

        model.update({
            'source': 'history',
            'history_days': considered,
            'daily_profit_samples': len(profits),
            'settlement_error_samples': len(daily_errors),
            'price_samples': len(prices),
            'exceptional_threshold_eur': _policy_round(exceptional),
            'forecast_risk_eur': _policy_round(risk),
            'historical_price_p95': _policy_round(p95, 4),
        })
        return model
    except Exception as e:  # pragma: no cover - defensive
        logging.debug("AI_ESS: daily settlement history model unavailable: %s", e)
        return model


class OptimizationEngine:
    def __init__(self):
        protection = retrieve_setting('NEGATIVE_PRICE_FEED_IN_LIMIT_ENABLED')
        self.feed_in_enabled = str(protection).strip().lower() not in ('false', '0', 'off', 'no')
        self.battery_capacity = _safe_float('BATTERY_CAPACITY_KWH', 45.0)
        self.charge_efficiency = _safe_float('AC_DC_CHARGE_EFFICIENCY', 0.96)
        self.discharge_efficiency = _safe_float('AC_DC_DISCHARGE_EFFICIENCY', 0.96)

        # Grid and battery power limits (kW).
        self.max_power_import = _safe_float('ESS_MAX_GRID_IMPORT_KW', 10.0)
        self.max_power_export = _safe_float('ESS_MAX_GRID_EXPORT_KW', 10.0)
        self.max_charge_power = _safe_float('ESS_MAX_CHARGE_KW', self.max_power_import)
        self.max_discharge_power = _safe_float('ESS_MAX_DISCHARGE_KW', self.max_power_export)

        # Export economics. Tibber typically pays the spot component for exports
        # while the buy price additionally carries grid fees and taxes. These
        # defaults match this installation's 2026 Tibber NL contract while it
        # remains inside its annual saldering allowance, and can be tuned via
        # config. See TODO.md for annual-position and post-2026 accounting.
        self.export_price_factor = _safe_float('ESS_EXPORT_PRICE_FACTOR', 1.0)
        self.export_fee = _safe_float('ESS_EXPORT_FEE', 0.0248)

        # Terminal valuation multiplier for the bounded household continuation
        # beyond the visible horizon (1.0 = visible p75 avoided-import value).
        self.terminal_value_factor = _safe_float('ESS_TERMINAL_VALUE_FACTOR', 1.0)

        # Expected peak buy price (currency/kWh). When set (> 0) end-of-horizon
        # stored energy is valued at the higher of visible p75 and this
        # expected peak, so the optimizer holds charge for the typical
        # morning/evening peaks (which maximises revenue over the monthly
        # settlement period) instead of selling into a low intra-day "high".
        self.expected_peak_price = _safe_float('ESS_EXPECTED_PEAK_PRICE', 0.0)

        # Hard floor below which the battery is never actively discharged to the
        # grid (PV surplus feed-in is still allowed). 0.0 disables the floor.
        self.min_sell_price = _safe_float('ESS_MIN_SELL_PRICE', 0.0)

        # Dynamic cost-basis sell floor (€/kWh AC). This protects the energy that
        # is already in the battery when a plan starts. Energy bought later in the
        # same plan is a separate, cheaper tranche and may be sold profitably below
        # the historical basis. Set per-plan by the caller; 0.0 disables it.
        self.cost_basis_eur_per_dc_kwh = 0.0
        self.cost_basis_sell_floor = 0.0
        self.initial_protected_soc = 0.0

        # Battery wear cost charged per kWh discharged from the battery. Discourages
        # cycling for marginal arbitrage that round-trip losses would otherwise
        # eat. 0.0 disables (no wear cost). Applied on discharge so a full
        # charge+discharge cycle is charged once.
        self.cycle_cost = _safe_float('ESS_BATTERY_CYCLE_COST', 0.0)

        # (#1) Arbitrage hurdle: an extra per-kWh-discharged cost ON TOP of wear,
        # acting as a required profit cushion so thin-spread cycles (which barely
        # clear round-trip losses and are most exposed to forecast error) are
        # pruned while fat-spread cycles still clear easily. Separate knob from
        # cycle_cost so wear and trading-margin stay conceptually distinct.
        self.arbitrage_margin = _safe_float('ESS_ARBITRAGE_MARGIN', 0.0)

        # Planning resolution in minutes. When the native price data is coarser
        # than this (e.g. hourly Tibber prices with a 15-minute target) each
        # native price slot is sub-divided so the engine is ready for true
        # quarter-hourly prices once Tibber publishes them. Auto-uses the native
        # resolution when it is already finer.
        self.slot_minutes = _safe_float('OPTIMIZER_SLOT_MINUTES', 15.0)

        # Default daily home consumption (kWh) used to synthesise a flat load
        # forecast when no per-slot forecast is supplied.
        self.daily_load_kwh = _safe_float('DAILY_HOME_ENERGY_CONSUMPTION', 16.0)

        # Seasonal SoC reserve (percentage) kept in the battery at all times.
        # Single source of truth shared with the Victron hardware floor.
        from lib.helpers import current_min_soc_reserve, is_winter_month
        self.is_winter = is_winter_month()
        self.min_soc = current_min_soc_reserve()
        self.max_soc = 100.0
        raw_grid_charge_soc = _safe_float('ESS_MAX_GRID_CHARGE_SOC', 100.0)
        self.max_grid_charge_soc = max(self.min_soc, min(100.0, max(0.0, raw_grid_charge_soc)))

        # DP SoC discretization step (percentage points).
        self.soc_step = _safe_float('OPTIMIZER_SOC_STEP_PCT', SOC_STEP)
        if self.soc_step <= 0:
            self.soc_step = SOC_STEP
        self.configured_soc_step = self.soc_step
        self._last_adaptive_soc_step = None
        self.soc_states = [i * self.soc_step for i in range(int(100 / self.soc_step) + 1)]

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def _lookup_forecast(forecast, index, slot_start, default):
        """Look up a per-slot forecast value.

        ``forecast`` may be None (use default), a list indexed by slot position,
        or a dict keyed by the slot's start ``datetime`` (robust to the engine's
        internal future-only filtering, so callers don't need to know which
        slots survive the filter).
        """
        if forecast is None:
            return default
        if isinstance(forecast, dict):
            return forecast.get(slot_start, default)
        if index < len(forecast):
            return forecast[index]
        return default

    def set_cost_basis_floor(self, basis_eur_per_dc_kwh: float) -> None:
        """Set the active-discharge sell floor from a DC cost basis (€/kWh).

        Selling 1 kWh DC yields ``discharge_efficiency`` kWh AC, so the price
        needed to recover the basis is ``basis / discharge_efficiency``.
        """
        try:
            basis = max(0.0, float(basis_eur_per_dc_kwh))
        except (TypeError, ValueError):
            basis = 0.0
        eff = self.discharge_efficiency if self.discharge_efficiency > EPS else 0.96
        self.cost_basis_eur_per_dc_kwh = basis
        self.cost_basis_sell_floor = basis / eff if basis > 0 else 0.0

    def _effective_sell_floor(self) -> float:
        """Return the higher configured/historical floor for diagnostics."""
        return max(self.min_sell_price, self.cost_basis_sell_floor)

    def _sell_price(self, buy_price: float) -> float:
        return buy_price * self.export_price_factor - self.export_fee

    def _slot_sell(self, slot):
        return export_rate(slot['start'], slot['buy'], slot['spot'],
                           self.export_price_factor, self.export_fee)

    def _snap_soc(self, soc: float) -> float:
        value = max(0.0, min(float(soc), 100.0))
        return min(self.soc_states, key=lambda state: abs(state - value))

    # ------------------------------------------------------------------ #
    # Optimization
    # ------------------------------------------------------------------ #
    def optimize(self, current_soc_percent, price_data, load_forecast=None,
                 pv_forecast=None, protected_soc_percent=None,
                 discharge_blocked_slots=None, policy_name='market_arbitrage'):
        """Compute the optimal plan.

        :param current_soc_percent: current battery SoC (0-100)
        :param price_data: list of {'start': datetime|str, 'total': float, ...}
        :param load_forecast: optional list of per-slot load (kWh)
        :param pv_forecast: optional list of per-slot PV generation (kWh)
        :param protected_soc_percent: optional opening SoC tranche carrying the
            persisted cost basis; used when joining separately optimized days
        :return: dict with schedule, victron_slots, setpoint, limit_feed_in,
                 current_price - or None when no feasible plan exists.
        """
        if not price_data:
            logging.warning("AI_ESS: No price data available for optimization.")
            return None

        # Normalise timestamps and sort chronologically.
        normalised = []
        for p in price_data:
            try:
                normalised.append({
                    'start': _coerce_datetime(p['start']),
                    'total': float(p['total']),
                    'level': p.get('level'),
                    'spot': exchange_price(p),
                    'resolution': p.get('resolution'),
                })
            except (KeyError, TypeError, ValueError) as e:
                logging.warning("AI_ESS: Skipping malformed price point %s (%s).", p, e)
        if not normalised:
            logging.warning("AI_ESS: No usable price points after normalisation.")
            return None

        normalised.sort(key=lambda x: x['start'])

        blocked_starts = set()
        for value in discharge_blocked_slots or ():
            try:
                blocked_starts.add(round(_coerce_datetime(value).timestamp()))
            except (TypeError, ValueError):
                logging.warning("AI_ESS: Ignoring malformed discharge-blocked slot %r.", value)

        tzinfo = normalised[0]['start'].tzinfo
        now = datetime.now(tzinfo)

        native_slot_h = price_interval_hours(normalised)

        # Planning resolution: sub-divide each native price slot when a finer
        # target resolution is configured (e.g. 15-min planning over hourly
        # prices). When native data is already finer, k == 1.
        target_h = max(self.slot_minutes, 1.0) / 60.0
        k = max(1, int(round(native_slot_h / target_h))) if target_h > 0 else 1
        slot_duration_h = native_slot_h / k
        slot_seconds = int(round(slot_duration_h * 3600))

        # Expand native price slots into (optionally finer) planning slots,
        # distributing per-slot forecasts evenly across the sub-slots.
        avg_native_load = self.daily_load_kwh * (native_slot_h / 24.0)
        expanded = []
        for idx, p in enumerate(normalised):
            native_load = self._lookup_forecast(load_forecast, idx, p['start'], avg_native_load)
            native_pv = self._lookup_forecast(pv_forecast, idx, p['start'], 0.0)
            for j in range(k):
                sub_start = p['start'] + timedelta(hours=slot_duration_h * j)
                expanded.append({
                    'start': sub_start,
                    'buy': p['total'],
                    'spot': p['spot'],
                    'load': native_load / k,
                    'pv': native_pv / k,
                })

        # Keep the slot whose window still contains "now" plus all future slots.
        keep_after = now - timedelta(hours=slot_duration_h)
        future_prices = [p for p in expanded if p['start'] > keep_after]

        if not future_prices:
            logging.warning("AI_ESS: No future price data.")
            return None

        steps = len(future_prices)

        # Precompute buy/sell prices and net AC load per slot.
        buy_prices = [p['buy'] for p in future_prices]
        export_rates = [self._slot_sell(p) for p in future_prices]
        sell_prices = [rate if rate is not None else 0.0 for rate in export_rates]
        net_loads = [p['load'] - p['pv'] for p in future_prices]

        # PV-first cannot actively export battery energy. On a large battery,
        # one configured 1% transition can exceed a quarter-hour house load;
        # the DP then rejects every useful discharge and imports at the peak.
        # Refine only this candidate, and bound the extra work on Cerbo hardware.
        if (self._last_adaptive_soc_step is not None
                and abs(self.soc_step - self._last_adaptive_soc_step) <= EPS):
            self.soc_step = self.configured_soc_step
        else:
            # Tests and offline callers may deliberately set the lattice on
            # an engine instance before planning. Preserve that explicit step.
            self.configured_soc_step = self.soc_step
        if policy_name in ('pv_first_self_sufficiency', 'green_conservation'):
            positive_net = sorted(value for value in net_loads if value > 0.05)
            if positive_net:
                representative_load = _percentile(positive_net, 0.10)
                useful_step = (representative_load * 0.9
                               / self.discharge_efficiency
                               / self.battery_capacity * 100.0)
                self.soc_step = min(self.soc_step, max(0.5, useful_step))
        self.soc_states = [
            round(i * self.soc_step, 6)
            for i in range(int(100 / self.soc_step) + 1)
        ]
        if self.soc_states[-1] < 100.0 - EPS:
            self.soc_states.append(100.0)
        self._last_adaptive_soc_step = self.soc_step

        policy = self._policy_constraints(
            policy_name, buy_prices, net_loads,
            slot_duration_h=slot_duration_h)
        protected_floor_by_step = policy['protected_floor_by_step']
        if not policy['allow_active_battery_export']:
            self.soc_states = sorted(set(self.soc_states + [
                _clamp(float(current_soc_percent), 0.0, 100.0),
                *protected_floor_by_step]))

        # A reserve breach may be caused by live-meter/BMS drift rather than a
        # deliberate discharge.  In that state we may safely retain only when a
        # genuinely cheaper known import slot remains; otherwise recovery is
        # still immediate.  Compute this once rather than repeatedly scanning
        # the horizon inside the DP state loop.
        cheaper_buy_ahead = [False] * len(buy_prices)
        lowest_later_buy = float('inf')
        for index in range(len(buy_prices) - 1, -1, -1):
            cheaper_buy_ahead[index] = lowest_later_buy < buy_prices[index] - EPS
            lowest_later_buy = min(lowest_later_buy, buy_prices[index])

        grid_charge_soc_cap = max(self.min_soc, min(100.0, self.max_grid_charge_soc))

        start_soc = self._snap_soc(current_soc_percent)
        # Only this opening tranche carries the persisted historical cost basis.
        # The DP can therefore cycle newly purchased energy without pretending it
        # was bought at the old battery-average price.
        if protected_soc_percent is None:
            self.initial_protected_soc = start_soc
        else:
            self.initial_protected_soc = min(
                start_soc, self._snap_soc(protected_soc_percent))
        cap = self.battery_capacity

        # The physical Victron interface exposes five scheduled-charge windows.
        # Model that limit in the optimizer state so every trajectory being
        # scored is executable; truncating a sixth window after optimization can
        # silently underfill the battery before a planned peak.
        # State = (SoC, target_stages_started, grid_charge_active_last_slot,
        #          current_target_stage_is_saturated).
        #
        # One contiguous scheduled-charge block is not necessarily one
        # executable Victron target.  If its tariff falls, keeping only the
        # final target makes Victron charge at full power in the earlier,
        # dearer slot.  A falling-price boundary therefore starts a new target
        # stage even when grid charging remains active, unless every preceding
        # stage slot was already saturated and merging cannot move energy.
        # Non-decreasing prices can safely share a target: full-power
        # front-loading then moves energy only toward an equal or cheaper slot.
        start_state = (start_soc, 0, False, False)
        dp = [dict() for _ in range(steps + 1)]
        spill_dp = [dict() for _ in range(steps + 1)]
        parent = [dict() for _ in range(steps + 1)]
        dp[0][start_state] = 0.0
        spill_dp[0][start_state] = 0.0

        blocked_by_step = [
            round(point['start'].timestamp()) in blocked_starts
            for point in future_prices
        ]
        best_forward_sell = [0.0] * steps
        best_seen = float('-inf')
        for index in range(steps - 1, -1, -1):
            best_seen = max(best_seen, sell_prices[index])
            best_forward_sell[index] = best_seen

        continuation = _continuation_assumptions(
            self, buy_prices, net_loads, slot_duration_h)

        for t in range(steps):
            buy = buy_prices[t]
            sell = sell_prices[t]
            allowed_export = export_limit_kwh(
                future_prices[t]['start'], buy, sell,
                self.feed_in_enabled, self.max_power_export * slot_duration_h)
            net_load = net_loads[t]

            for state, base_cost in dp[t].items():
                soc, windows_started, was_grid_charging, stage_was_saturated = state
                base_spill = spill_dp[t][state]

                # Only inspect SoC states reachable within the configured
                # battery power in this slot. This preserves the 1% execution
                # lattice while avoiding an O(states²) scan on Cerbo hardware.
                max_up_pct = self.max_charge_power * slot_duration_h / max(cap, EPS) * 100.0
                max_down_pct = self.max_discharge_power * slot_duration_h / max(cap, EPS) * 100.0
                lower = bisect_left(self.soc_states, soc - max_down_pct - EPS)
                upper = bisect_right(self.soc_states, soc + max_up_pct + EPS)
                next_states = self.soc_states[lower:upper]
                if soc not in next_states:
                    next_states = next_states + [soc]
                # Include exact household self-supply alongside the lattice. These states carry real energy forward;
                # no rounding loss is charged as export or hidden grid import.
                if net_load > EPS and not policy['allow_active_battery_export']:
                    supply_soc = max(protected_floor_by_step[t],
                                     soc - min(net_load / self.discharge_efficiency,
                                               self.max_discharge_power * slot_duration_h)
                                     / cap * 100.0)
                    if supply_soc < soc - EPS:
                        next_states = next_states + [round(supply_soc, 9)]
                for nsoc in next_states:
                    # Never discharge further below the seasonal reserve. A
                    # live/BMS SoC can already sit just below that threshold.
                    # Then allow RETAIN (same SoC) only while a known cheaper
                    # buy lies ahead; otherwise recover the reserve now. This
                    # prevents an uneconomic high-price precharge without
                    # turning the reserve into an indefinite soft target.
                    protected_floor = protected_floor_by_step[t]
                    below_reserve = nsoc < protected_floor - EPS
                    retaining_below_reserve = below_reserve and abs(nsoc - soc) <= EPS
                    if (below_reserve and (
                            nsoc < soc - EPS
                            or (retaining_below_reserve
                                and policy['force_floor_recovery']
                                and not cheaper_buy_ahead[t]))):
                        continue

                    dc_change_kwh = (nsoc - soc) / 100.0 * cap

                    # EV smart-charge load is normally supplied by grid/PV, not
                    # cycled through the stationary battery.  Maxem can lower the
                    # real EV draw independently; this constraint only prevents
                    # the plan from deliberately discharging during requested EV
                    # slots and never attempts to counteract Maxem throttling.
                    if dc_change_kwh < -EPS and blocked_by_step[t]:
                        continue

                    # Battery power limit.
                    batt_kw = abs(dc_change_kwh) / slot_duration_h
                    if dc_change_kwh >= 0:
                        if batt_kw > self.max_charge_power + EPS:
                            continue
                        ac_for_batt = dc_change_kwh / self.charge_efficiency  # AC consumed
                    else:
                        if batt_kw > self.max_discharge_power + EPS:
                            continue
                        ac_for_batt = dc_change_kwh * self.discharge_efficiency  # AC produced (neg)

                    # AC energy balance: grid must cover load minus PV plus the
                    # net battery AC demand. >0 = import, <0 = export.
                    raw_grid_energy = net_load + ac_for_batt

                    if raw_grid_energy > self.max_power_import * slot_duration_h + EPS:
                        continue
                    pv_curtailed_kwh = max(
                        0.0, -raw_grid_energy - allowed_export)
                    grid_energy = raw_grid_energy + pv_curtailed_kwh

                    # Never empty the battery merely to create additional
                    # curtailed energy. Curtailment is slack for unavoidable PV
                    # surplus, not an alternative discharge sink.
                    if dc_change_kwh < -EPS and pv_curtailed_kwh > EPS:
                        continue

                    import_kwh = grid_energy if grid_energy > 0 else 0.0
                    export_kwh = -grid_energy if grid_energy < 0 else 0.0
                    active_grid_charge = dc_change_kwh > EPS and import_kwh > EPS
                    active_battery_export = dc_change_kwh < -EPS and export_kwh > EPS

                    # A neutral Victron setpoint does not export forecast PV
                    # while the battery still has charge headroom: it stores
                    # the surplus first and feeds only what cannot fit across
                    # the meter.  The dashboard has always settled forecast
                    # economics this way, but the production DP used to credit
                    # the complete raw surplus.  That phantom revenue could
                    # make it preserve today's charged battery for a supposed
                    # export tomorrow which the hardware would instead store.
                    #
                    # First reject a lattice state when one more complete SoC
                    # step can be stored without importing.  For the remaining
                    # sub-step surplus, remove the amount Victron can still
                    # absorb from both the objective and the reported meter
                    # flow.  This is deliberately conservative about the
                    # fractional SoC increase, but never invents export credit.
                    metered_grid_energy = grid_energy
                    metered_export_kwh = export_kwh
                    if (export_kwh > EPS
                            and dc_change_kwh >= -EPS
                            and nsoc < PV_SURPLUS_FULL_SOC - EPS):
                        extra_dc = self.soc_step / 100.0 * cap
                        can_store_next_step = (
                            nsoc + self.soc_step <= 100.0 + EPS
                            and (dc_change_kwh + extra_dc) / slot_duration_h
                            <= self.max_charge_power + EPS
                            and grid_energy + extra_dc / self.charge_efficiency
                            <= EPS
                        )
                        if can_store_next_step:
                            continue

                        headroom_dc = max(
                            0.0, (100.0 - nsoc) / 100.0 * cap)
                        remaining_rate_dc = max(
                            0.0,
                            self.max_charge_power * slot_duration_h
                            - max(0.0, dc_change_kwh),
                        )
                        absorbable_ac = min(
                            headroom_dc, remaining_rate_dc,
                        ) / max(EPS, self.charge_efficiency)
                        metered_export_kwh = max(
                            0.0, export_kwh - absorbable_ac)
                        metered_grid_energy = -metered_export_kwh

                    if active_grid_charge and not policy['allow_active_grid_charge']:
                        continue
                    if (active_grid_charge
                            and not policy['grid_charge_allowed_by_step'][t]):
                        continue
                    if active_battery_export and (export_rates[t] is None or not policy['allow_active_battery_export']):
                        continue
                    if (active_battery_export
                            and nsoc < protected_floor - EPS):
                        continue

                    # ESS_MIN_SELL_PRICE is an absolute user guardrail for every
                    # active battery export. The dynamic cost basis is different:
                    # it protects only the energy present at the start of this
                    # plan. A cheap future charge may be sold back down to the
                    # opening SoC even when the old average basis is above the sale
                    # price. This avoids the morning cliff where a nearly empty,
                    # expensive battery prevented an otherwise profitable new
                    # charge/discharge cycle. PV-surplus feed-in remains allowed.
                    if export_kwh > EPS and dc_change_kwh < -EPS:
                        if sell < self.min_sell_price - EPS:
                            continue
                        # Historical acquisition cost is sunk. Preserve the
                        # operator's loss-aversion policy by waiting for the best
                        # remaining visible sale, but do not strand energy forever
                        # when that best price is below the old basis. The static
                        # ESS_MIN_SELL_PRICE remains an absolute floor.
                        dynamic_floor = min(
                            self.cost_basis_sell_floor,
                            best_forward_sell[t],
                        )
                        if (sell < dynamic_floor - EPS
                                and nsoc < self.initial_protected_soc - EPS):
                            continue

                    # User preference: don't force grid-sourced charging above
                    # the configured SoC cap. PV-only charging is allowed above
                    # this cap because it does not buy grid energy.
                    policy_charge_cap = min(
                        grid_charge_soc_cap,
                        policy['grid_charge_ceiling_by_step'][t],
                    )
                    if (active_grid_charge
                            and nsoc > policy_charge_cap + EPS):
                        continue

                    # Target-stage accounting mirrors the executable Victron
                    # schedule. A tariff drop normally starts a new target so
                    # later cheap energy cannot be pulled into an earlier dear
                    # slot. If every earlier slot in this stage was already at
                    # its physical maximum there is no energy to pull forward,
                    # so merging is also exact and preserves a scarce target.
                    grid_room_dc = max(
                        0.0, (policy_charge_cap - soc) / 100.0 * cap)
                    pv_only_dc = min(
                        max(0.0, (100.0 - soc) / 100.0 * cap),
                        max(0.0, -net_load) * self.charge_efficiency,
                    )
                    max_dc_grid = max(
                        0.0,
                        (self.max_power_import * slot_duration_h - net_load)
                        * self.charge_efficiency,
                    )
                    max_feasible_charge_dc = min(
                        max(0.0, (100.0 - soc) / 100.0 * cap),
                        self.max_charge_power * slot_duration_h,
                        max_dc_grid,
                        pv_only_dc + grid_room_dc,
                    )
                    slot_is_saturated = (
                        active_grid_charge
                        and dc_change_kwh >= max_feasible_charge_dc - EPS)

                    target_stage_options = []
                    price_dropped = (
                        active_grid_charge and was_grid_charging and t > 0
                        and buy < buy_prices[t - 1] - EPS)
                    if not active_grid_charge:
                        target_stage_options.append(
                            (windows_started, False, False))
                    elif not was_grid_charging:
                        target_stage_options.append(
                            (windows_started + 1, slot_is_saturated, True))
                    elif price_dropped:
                        # Split is always executable. Merge is also exact when
                        # the preceding stage has no unused charging headroom.
                        target_stage_options.append(
                            (windows_started + 1, slot_is_saturated, True))
                        if stage_was_saturated:
                            target_stage_options.append((
                                windows_started,
                                stage_was_saturated and slot_is_saturated,
                                False,
                            ))
                    else:
                        target_stage_options.append((
                            windows_started,
                            stage_was_saturated and slot_is_saturated,
                            False,
                        ))

                    step_cost = (
                        import_kwh * buy - metered_export_kwh * sell)

                    # Battery wear (cycle_cost) + (#1) arbitrage margin: a per-kWh
                    # cost on energy drawn from the battery (discharge), so the
                    # optimizer only cycles when the price spread clearly beats
                    # round-trip losses + wear + the required profit cushion.
                    discharge_hurdle = self.cycle_cost + self.arbitrage_margin
                    if discharge_hurdle > 0 and dc_change_kwh < -EPS:
                        step_cost += (-dc_change_kwh) * discharge_hurdle

                    total = base_cost + step_cost
                    cumulative_spill = base_spill + pv_curtailed_kwh
                    for next_windows, next_saturated, starts_stage in target_stage_options:
                        if next_windows > VICTRON_CHARGE_WINDOW_BUDGET:
                            continue
                        next_state = (
                            nsoc, next_windows, active_grid_charge,
                            next_saturated)
                        old_cost = dp[t + 1].get(next_state, float('inf'))
                        old_spill = spill_dp[t + 1].get(
                            next_state, float('inf'))
                        if (total < old_cost - EPS
                                or (abs(total - old_cost) <= EPS
                                    and cumulative_spill < old_spill - EPS)):
                            dp[t + 1][next_state] = total
                            spill_dp[t + 1][next_state] = cumulative_spill
                            parent[t + 1][next_state] = (
                                state, metered_grid_energy, pv_curtailed_kwh,
                                starts_stage)

            # Exact Pareto pruning for the Victron-window state dimension.
            # At the same boundary SoC/active flag, a path that has spent no
            # more money and used fewer charge windows has a superset of the
            # other path's future choices. Removing only those dominated states
            # preserves the optimum while keeping the 1% lattice practical on
            # Cerbo-class hardware.
            retained = set()
            by_soc_active = {}
            for state in sorted(
                    dp[t + 1], key=lambda item: (item[0], item[2], item[1])):
                key = (state[0], state[2])
                cost = dp[t + 1][state]
                spill = spill_dp[t + 1][state]
                saturated = state[3]
                frontier = by_soc_active.setdefault(key, [])
                dominated = any(
                    prior_windows <= state[1]
                    # A saturated active stage may either merge or split at a
                    # later tariff drop, a strict superset of the unsaturated
                    # stage's choices. The reverse dominance is not valid.
                    and (prior_saturated or not saturated)
                    and (prior_cost < cost - EPS
                         or (abs(prior_cost - cost) <= EPS
                         and prior_spill <= spill + EPS))
                    for (prior_windows, prior_cost, prior_spill,
                         prior_saturated) in frontier
                )
                if dominated:
                    continue
                retained.add(state)
                frontier[:] = [
                    item for item in frontier
                    if not (
                        state[1] <= item[0]
                        and (saturated or not item[3])
                        and (cost < item[1] - EPS
                             or (abs(cost - item[1]) <= EPS
                                 and spill <= item[2] + EPS))
                    )
                ]
                frontier.append((state[1], cost, spill, saturated))
            if not policy['allow_active_battery_export']:
                # Exact household transitions must not create an exponential
                # subset search. Keep the cheapest and highest-energy physical
                # state per lattice bucket and charge-stage state.
                buckets = {}
                for state in retained:
                    key = (int(state[0] / self.soc_step), *state[1:])
                    buckets.setdefault(key, []).append(state)
                retained = set()
                for states in buckets.values():
                    retained.add(min(states, key=lambda state: (
                        dp[t + 1][state], spill_dp[t + 1][state], -state[0])))
                    retained.add(max(states, key=lambda state: (
                        state[0], -dp[t + 1][state])))
            dp[t + 1] = {
                state: dp[t + 1][state] for state in retained}
            spill_dp[t + 1] = {
                state: spill_dp[t + 1][state] for state in retained}

        best_end_state = None
        best_objective = float('inf')
        best_terminal_spill = float('inf')
        for state, path_cost in dp[steps].items():
            s = state[0]
            terminal_floor = protected_floor_by_step[-1]
            usable_dc_kwh = max(0.0, (s - terminal_floor) / 100.0 * cap)
            credited_dc_kwh = min(
                usable_dc_kwh, continuation['continuation_dc_kwh'])
            terminal_value = (
                credited_dc_kwh * self.discharge_efficiency
                * continuation['terminal_price_eur_per_ac_kwh'])
            objective = path_cost - terminal_value
            path_spill = spill_dp[steps][state]
            if (objective < best_objective - EPS
                    or (abs(objective - best_objective) <= EPS
                        and path_spill < best_terminal_spill - EPS)):
                best_objective = objective
                best_terminal_spill = path_spill
                best_end_state = state

        if best_end_state is None:
            logging.error("AI_ESS: No feasible schedule found.")
            return None

        # Backtrack to build the per-slot schedule.
        schedule = []
        curr_state = best_end_state
        for t in range(steps, 0, -1):
            prev = parent[t].get(curr_state)
            if not prev:
                break
            prev_state, grid_energy, pv_curtailed_kwh, starts_stage = prev
            prev_soc = prev_state[0]
            curr_soc = curr_state[0]
            buy = future_prices[t - 1]['buy']
            action = self._classify_action(prev_soc, curr_soc, grid_energy)
            schedule.insert(0, {
                'time': future_prices[t - 1]['start'],
                'action': action,
                'soc_start': prev_soc,
                'soc_end': curr_soc,
                'grid_energy': round(grid_energy, 4),       # + import / − export (kWh)
                'pv_curtailed_kwh': round(pv_curtailed_kwh, 4),
                'pv': round(future_prices[t - 1].get('pv', 0.0), 4),     # production (kWh)
                'load': round(future_prices[t - 1].get('load', 0.0), 4), # consumption (kWh)
                'price': buy,
                'sell': sell_prices[t - 1],
                'export_price_available': export_rates[t - 1] is not None,
                'strategy': policy['policy_name'],
                'protected_soc': round(protected_floor_by_step[t - 1], 4),
                'charge_target_stage_start': bool(starts_stage),
            })
            curr_state = prev_state

        if not schedule:
            logging.warning("AI_ESS: Backtrack produced an empty schedule.")
            return None

        result = self._post_process(
            schedule,
            slot_seconds,
            policy_name=policy['policy_name'],
            grid_charge_cap_by_step=policy['grid_charge_ceiling_by_step'],
        )
        # Post-processing mirrors Victron's full-power-to-target behaviour. It
        # can move energy within an already selected charge window, so the
        # executable trajectory—not the pre-retime DP path—must be the value
        # exposed to the adaptive selector and diagnostics.
        executable_score = _adaptive_plan_score(result, self)
        result['objective_cost_eur'] = round(
            -executable_score['score_eur']
            if executable_score is not None else best_objective,
            6,
        )
        result['continuation_value'] = {
            'price_eur_per_ac_kwh': round(
                continuation['terminal_price_eur_per_ac_kwh'], 6),
            'maximum_credited_dc_kwh': round(
                continuation['continuation_dc_kwh'], 4),
            'hours': round(continuation['continuation_hours'], 2),
        }
        return result

    def _policy_constraints(self, policy_name, buy_prices, net_loads,
                            slot_duration_h=None):
        """Return DP constraints for one production Summer policy candidate.

        All candidates use this same optimizer.  They differ only in whether
        active grid charging/export is permitted and in the household-energy
        layer they must protect until the next cheap replenishment window.
        """
        name = str(policy_name or 'market_arbitrage').strip().lower()
        steps = len(buy_prices)
        floors = [self.min_soc] * steps
        ceilings = [self.max_grid_charge_soc] * steps
        if name == 'pv_first_self_sufficiency':
            return {
                'policy_name': name,
                'allow_active_grid_charge': False,
                'allow_active_battery_export': False,
                'protected_floor_by_step': floors,
                'grid_charge_ceiling_by_step': [self.min_soc] * steps,
                'grid_charge_allowed_by_step': [False] * steps,
                # This candidate deliberately has no grid-charge authority. If
                # live telemetry starts below the logical floor, it can hold or
                # recover from PV; making immediate recovery mandatory would
                # make the candidate infeasible by construction.
                'force_floor_recovery': False,
            }
        if name not in ('protected_hybrid', 'green_conservation'):
            return {
                'policy_name': 'market_arbitrage',
                'allow_active_grid_charge': True,
                'allow_active_battery_export': True,
                'protected_floor_by_step': floors,
                'grid_charge_ceiling_by_step': ceilings,
                'grid_charge_allowed_by_step': [True] * steps,
                'force_floor_recovery': True,
            }

        # Green is the live Summer conservation candidate. Use the operator's
        # existing outage reserve so a grey-day switch does not leave the
        # battery at the Summer trading floor (which may be zero).
        coverage_reserve = self.min_soc
        if name == 'green_conservation':
            coverage_reserve = max(
                self.min_soc,
                _clamp(_safe_float('MIN_SOC_RESERVE_WINTER', self.min_soc),
                       0.0, 100.0),
            )
        if name == 'green_conservation':
            return {
                'policy_name': name,
                'allow_active_grid_charge': True,
                'allow_active_battery_export': False,
                'protected_floor_by_step': [coverage_reserve] * steps,
                'grid_charge_ceiling_by_step': ceilings,
                'grid_charge_allowed_by_step': [True] * steps,
                'force_floor_recovery': True,
            }
        threshold = _percentile(buy_prices, 0.25)
        risk_factor = _clamp(
            _safe_float('ESS_ADAPTIVE_FORECAST_RISK_FACTOR', 0.20), 0.0, 1.0)
        cheap = [price <= threshold + EPS for price in buy_prices]
        effective_slot_h = (
            slot_duration_h
            if slot_duration_h is not None
            else self.slot_minutes / 60.0
        )
        continuation = _continuation_assumptions(
            self, buy_prices, net_loads, effective_slot_h)
        unknown_horizon_ac = (
            continuation['continuation_dc_kwh']
            * self.discharge_efficiency
        )
        # Treat neighbouring low-price slots as one procurement valley. Tibber
        # valleys commonly contain one quarter-hour just above the percentile
        # threshold; splitting on that slot made every cheap slot look like a
        # separate future replenishment opportunity and collapsed its target to
        # minimum SoC. One intervening non-cheap slot is therefore tolerated,
        # while charging itself remains restricted to the genuinely cheap slots.
        cheap_indices = [index for index, is_cheap in enumerate(cheap) if is_cheap]
        low_windows = []
        if cheap_indices:
            window_start = window_end = cheap_indices[0]
            for index in cheap_indices[1:]:
                if index <= window_end + 2:
                    window_end = index
                else:
                    low_windows.append((window_start, window_end))
                    window_start = window_end = index
            low_windows.append((window_start, window_end))

        def household_floor(load_start, next_low):
            required_ac = sum(
                max(0.0, value) for value in net_loads[load_start:next_low])
            if next_low == steps:
                # The last known Tibber slot is not the end of household demand.
                # Protect a bounded continuation based on this horizon's own
                # positive net-load rate so a late/short price feed cannot make
                # the plan dump energy simply because tomorrow is still unknown.
                required_ac += unknown_horizon_ac
            required_dc = required_ac / max(EPS, self.discharge_efficiency)
            required_dc *= 1.0 + risk_factor
            protected = (
                coverage_reserve
                + required_dc / self.battery_capacity * 100.0
            )
            snapped = math.ceil(protected / self.soc_step) * self.soc_step
            return _clamp(snapped, coverage_reserve, 100.0)

        # Outside a cheap valley, retain only the energy still needed to reach
        # the next valley. The floor naturally declines as household demand is
        # served. After the final known valley it includes the bounded unknown
        # continuation above.
        for index in range(steps):
            containing = next(
                ((start, end) for start, end in low_windows
                 if start <= index <= end),
                None,
            )
            if containing is not None:
                continue
            next_low = next(
                (start for start, _ in low_windows if start > index),
                steps,
            )
            floors[index] = household_floor(index + 1, next_low)
            ceilings[index] = max(coverage_reserve, min(
                self.max_grid_charge_soc, floors[index]))

        # Each valley receives one coverage target: enough energy to serve the
        # house until the *next valley*, not merely until the adjacent cheap
        # quarter-hour. The target is a ceiling throughout the valley so the DP
        # may use all cheap slots, and a mandatory floor at its final cheap slot
        # so low live SoC cannot degrade into indefinite RETAIN/grid dependence.
        for window_index, (window_start, window_end) in enumerate(low_windows):
            next_low = (
                low_windows[window_index + 1][0]
                if window_index + 1 < len(low_windows)
                else steps
            )
            target = household_floor(window_end + 1, next_low)
            for index in range(window_start, window_end + 1):
                floors[index] = coverage_reserve
                if cheap[index]:
                    ceilings[index] = max(coverage_reserve, min(
                        self.max_grid_charge_soc, target))
            floors[window_end] = target
        return {
            'policy_name': name,
            'allow_active_grid_charge': True,
            'allow_active_battery_export': name == 'protected_hybrid',
            'protected_floor_by_step': floors,
            'grid_charge_ceiling_by_step': ceilings,
            'grid_charge_allowed_by_step': cheap,
            # The floor is enforced at the end of each cheap valley. Before the
            # valley, the DP may remain below it while a cheaper known slot is
            # ahead; it may never silently ignore the coverage target forever.
            'force_floor_recovery': True,
        }

    def optimize_with_daily_policy(self, current_soc_percent, price_data,
                                   load_forecast=None, pv_forecast=None,
                                   opportunity_model=None,
                                   discharge_blocked_slots=None,
                                   policy_name='market_arbitrage'):
        """Optimize one continuous executable horizon.

        The former calendar-midnight split solved today and tomorrow separately,
        compared their raw cash totals, and could reject a strictly better plan
        after charging the same first-day sacrifice twice. It also allocated the
        five Victron windows independently. Continuation value and the global
        window budget now live in the DP, so a single solve is both safer and the
        objective-consistent policy.
        """
        result = self.optimize(
            current_soc_percent, price_data, load_forecast, pv_forecast,
            discharge_blocked_slots=discharge_blocked_slots,
            policy_name=policy_name)
        if not result:
            return result
        out = dict(result)
        out['planning_policy'] = {
            'selected': 'full_horizon',
            'rejected': 'calendar_day_split',
            'reason_code': 'UNIFIED_HORIZON_OBJECTIVE',
            'objective': 'grid_result_minus_wear_and_margin_plus_bounded_continuation',
            'victron_window_budget': VICTRON_CHARGE_WINDOW_BUDGET,
        }
        return out

    @staticmethod
    def _classify_action(soc_start, soc_end, grid_energy) -> str:
        """Classify a slot into one of four user-facing modes:

        * ``buy``         — storing energy into the battery (SoC rising; from grid
                            and/or PV). May import from the grid.
        * ``sell``        — exporting energy to the grid (battery discharge and/or
                            PV surplus while the battery is full).
        * ``self_supply`` — battery powering the house loads (SoC falling, no grid
                            export).
        * ``hold``        — battery preserved (SoC ~flat); loads covered by the grid
                            and/or PV ("retain").
        """
        charging = soc_end > soc_start + EPS
        discharging = soc_end < soc_start - EPS
        exporting = grid_energy < -EPS

        if charging:
            return 'buy'
        if exporting:
            return 'sell'
        if discharging:
            return 'self_supply'
        return 'hold'

    def _explain_action(self, schedule, idx=0):
        """Return ``(reason_code, reason_text)`` explaining the mode of slot ``idx``."""
        cur = schedule[idx]
        mode = cur['action']
        price = cur['price']
        soc = cur['soc_start']
        soc_end = cur['soc_end']

        def _hm(s):
            try:
                return s['time'].strftime('%H:%M')
            except Exception:
                return str(s['time'])

        def _when(s):
            """Human label that does not hide a cross-day opportunity."""
            try:
                current_day = cur['time'].date()
                sell_day = s['time'].date()
                if sell_day == current_day:
                    return _hm(s)
                if sell_day == current_day + timedelta(days=1):
                    return f"tomorrow at {_hm(s)}"
                return s['time'].strftime('%a %H:%M')
            except Exception:
                return _hm(s)

        # "Next sell" must be the next REAL discharge-to-grid (control action
        # SELL), not a PV-surplus slot (internal action 'sell' but actually IDLE),
        # so "sell later at HH:MM" points at the genuine peak, not a surplus slot.
        def _is_real_sell(s):
            return control_action_for(s['action'], s['soc_start'],
                                      s['soc_end'], s['grid_energy']) == 'SELL'
        future_sells = [s for s in schedule[idx + 1:] if _is_real_sell(s)]
        # The first lattice-sized discharge may only cover household load and
        # export a few Wh. Point at the best visible executable sell instead of
        # promising that the energy bought now is materially sold in that first
        # tiny slot (which can also be on the wrong calendar day).
        next_sell = max(
            future_sells,
            key=lambda s: s.get('sell', s['price']),
            default=None,
        )
        horizon_max = max(
            (s.get('sell', s['price']) for s in schedule[idx:]),
            default=cur.get('sell', price),
        )

        if mode == 'buy':
            if cur.get('grid_energy', 0.0) <= EPS:
                return ('PV_CHARGING',
                        f"Surplus solar is charging the battery at €{price:.3f}/kWh; "
                        "no grid charge is planned")
            if next_sell:
                ns_sell = next_sell.get('sell', next_sell['price'])
                return ('PRECHARGE_FOR_PEAK',
                        f"Charging at €{price:.3f}/kWh for the best visible sell "
                        f"opportunity {_when(next_sell)} (€{ns_sell:.3f}/kWh)")
            return ('PRICE_LOW', f"Charging while the price is low (€{price:.3f}/kWh)")

        if mode == 'sell':
            # Exporting while the battery is NOT discharging (SoC flat/rising) =
            # surplus solar feeding in, not selling stored energy. Only this case
            # is PV surplus — a discharge from any SoC (incl. 100%) is a real sell.
            if soc_end >= soc - EPS:
                # Battery is not discharging and the setpoint is left neutral, so
                # Victron routes the surplus in real time — it charges the battery
                # while there is room and only feeds the grid once full. Don't
                # assert "exporting": at low SoC the surplus is banked, not sold.
                return ('PV_SURPLUS',
                        f"Surplus solar at €{price:.3f}/kWh — battery not discharging; "
                        f"Victron charges from it, or exports the excess once the battery is full")
            if cur.get('sell', price) >= horizon_max - EPS:
                return ('PRICE_PEAK',
                        f"Selling stored energy at €{price:.3f}/kWh — the highest price in the horizon")
            return ('PRICE_HIGH',
                    f"Selling stored energy at €{price:.3f}/kWh (a profitable high price)")

        if mode == 'hold':
            if soc <= self.min_soc + self.soc_step + EPS:
                return ('RESERVE_POLICY',
                        f"At minimum reserve ({self.min_soc:.0f}%); holding — loads covered by grid/PV")
            if next_sell:
                ns_sell = next_sell.get('sell', next_sell['price'])
                return ('BUY_CHEAPER_THAN_STORED_VALUE',
                        f"Holding the battery; grid (€{price:.3f}/kWh) is cheaper than the stored "
                        f"energy's best visible value {_when(next_sell)} (€{ns_sell:.3f}/kWh) — "
                        f"covering loads from grid/PV")
            return ('HOLD_PRESERVE',
                    f"Holding the battery; covering loads from grid/PV (€{price:.3f}/kWh)")

        # self_supply
        if self.min_sell_price > 0 and price < self.min_sell_price:
            return ('BELOW_SELL_FLOOR',
                    f"Price €{price:.3f}/kWh is below the sell floor (€{self.min_sell_price:.3f}); "
                    f"using stored energy rather than exporting")
        if next_sell and next_sell['price'] > price:
            ns_sell = next_sell.get('sell', next_sell['price'])
            return ('AVOID_PRICE_AWAIT_DIP',
                    f"Running off the battery at €{price:.3f}/kWh; cheaper than the grid now, "
                    f"recharging before the {_hm(next_sell)} peak (€{ns_sell:.3f}/kWh)")
        return ('STORED_CHEAPER_THAN_GRID',
                f"Using stored energy — cheaper than buying from the grid at €{price:.3f}/kWh")

    def _frontload_charging(self, schedule, slot_h, grid_charge_cap_by_step=None):
        """Re-time each executable grid-charge run to full-power-to-target.

        The DP is indifferent about HOW it spreads a charge across flat-price slots
        and tie-breaks to a gentle trickle, but the Victron BatteryLife schedule
        charges at FULL power until the target SoC is reached, then holds. That
        mismatch made BUY settlement predictions read 2-20x low. Here we re-simulate
        each rising-SoC run charging at the max feasible rate (battery power + grid
        import limits — the same constraints the DP used), so the REPORTED per-slot
        trajectory, economics and settlement predictions match reality.

        A PV-only SoC rise is deliberately not part of a Victron charge window.
        Crossing that boundary used to pull a later grid target into the earlier
        PV slot and create a reported BUY outside every published control slot.
        Runs therefore contain only the original executable grid-charge steps
        and honor the target-stage boundary selected by the DP at tariff falls.
        A saturated stage may deliberately merge because it has no earlier
        headroom. The selected start, membership window and end SoC remain
        unchanged.
        """
        cap = self.battery_capacity
        if cap <= 0:
            return
        n = len(schedule)
        i = 0

        def is_grid_charge(step):
            return (
                step['soc_end'] > step['soc_start'] + EPS
                and step.get('grid_energy', 0.0) > EPS
            )

        while i < n:
            if not is_grid_charge(schedule[i]):
                i += 1
                continue
            # Maximal run of consecutive ORIGINAL executable grid-charge slots.
            j = i
            while (j + 1 < n
                   and is_grid_charge(schedule[j + 1])
                   and not schedule[j + 1].get(
                       'charge_target_stage_start',
                       schedule[j + 1]['price'] < schedule[j]['price'] - EPS)):
                j += 1
            target = schedule[j]['soc_end']        # preserve the run's end SoC
            soc = schedule[i]['soc_start']
            for k in range(i, j + 1):
                step = schedule[k]
                configured_cap = (
                    grid_charge_cap_by_step[k]
                    if grid_charge_cap_by_step and k < len(grid_charge_cap_by_step)
                    else self.max_grid_charge_soc
                )
                grid_charge_soc_cap = max(
                    self.min_soc, min(100.0, configured_cap))
                net_load = step['load'] - step['pv']
                room_dc = max(0.0, (target - soc) / 100.0 * cap)
                max_dc_power = self.max_charge_power * slot_h
                # grid_energy = net_load + dc/eff must stay within the import limit.
                max_dc_grid = (self.max_power_import * slot_h - net_load) * self.charge_efficiency
                dc_limit = min(room_dc, max_dc_power, max(0.0, max_dc_grid))

                # PV surplus can always charge the battery, including above the
                # user grid-charge SoC cap. Only grid-sourced charge is constrained
                # by the user's SoC cap.
                pv_only_dc = min(room_dc, max(0.0, -net_load) * self.charge_efficiency)
                if soc < grid_charge_soc_cap - EPS:
                    grid_room_dc = max(0.0, (grid_charge_soc_cap - soc) / 100.0 * cap)
                    dc_limit = min(dc_limit, pv_only_dc + grid_room_dc)
                else:
                    dc_limit = min(dc_limit, pv_only_dc)

                dc = max(0.0, dc_limit)
                ac_for_batt = dc / self.charge_efficiency if dc > EPS else 0.0
                new_end = soc + (dc / cap * 100.0)
                step['soc_start'] = round(soc, 4)
                step['soc_end'] = round(new_end, 4)
                raw_grid_energy = net_load + ac_for_batt
                allowed_export = export_limit_kwh(
                    step['time'], step['price'], step['sell'],
                    self.feed_in_enabled, self.max_power_export * slot_h)
                curtailed = max(0.0, -raw_grid_energy - allowed_export)
                step['grid_energy'] = round(raw_grid_energy + curtailed, 4)
                step['pv_curtailed_kwh'] = round(curtailed, 4)
                step['action'] = self._classify_action(soc, new_end, step['grid_energy'])
                soc = new_end
            i = j + 1

    def _carry_surplus_charge(self, schedule, slot_h):
        """Carry fractional PV charge between slots on the executable trajectory.

        The search rounds SoC to bound its state count. Victron can absorb less
        than a search step, so carry those Wh forward before scoring the plan.
        Later grid-charge targets only buy the energy still needed to reach them.
        """
        soc = schedule[0]['soc_start']
        capacity = self.battery_capacity
        for step in schedule:
            planned_dc = (step['soc_end'] - step['soc_start']) * capacity / 100
            net = step['load'] - step['pv']
            if planned_dc >= -EPS:
                to_target = max(0.0, step['soc_end'] - soc) * capacity / 100
                pv_dc = max(0.0, -net) * self.charge_efficiency
                dc = min(max(pv_dc, to_target), self.max_charge_power * slot_h,
                         (100 - soc) * capacity / 100)
            else:
                dc = planned_dc
            raw_grid = net + (dc / self.charge_efficiency if dc >= 0
                              else dc * self.discharge_efficiency)
            allowed_export = export_limit_kwh(
                step['time'], step['price'], step['sell'],
                self.feed_in_enabled, self.max_power_export * slot_h)
            spill = max(0.0, -raw_grid - allowed_export)
            end = soc + dc * 100 / capacity
            grid = raw_grid + spill
            step.update(soc_start=round(soc, 6), soc_end=round(end, 6),
                        grid_energy=round(grid, 4), pv_curtailed_kwh=round(spill, 4),
                        action=self._classify_action(soc, end, grid))
            soc = end

    def _guardrail_snapshot(self):
        return {
            'max_grid_charge_soc': self.max_grid_charge_soc,
            'min_sell_price': self.min_sell_price,
            'cost_basis_eur_per_dc_kwh': self.cost_basis_eur_per_dc_kwh,
            'cost_basis_sell_floor': self.cost_basis_sell_floor,
            'initial_protected_soc': self.initial_protected_soc,
            'battery_cycle_cost': self.cycle_cost,
            'arbitrage_margin': self.arbitrage_margin,
        }

    def _post_process(self, schedule, slot_seconds, *,
                      policy_name='market_arbitrage',
                      grid_charge_cap_by_step=None):
        slot_h = slot_seconds / 3600.0

        # Group consecutive grid-charge (buy) slots into Victron charge windows from
        # the ORIGINAL DP trajectory. The Victron charges full-power to the window's
        # target_soc, so this (start/duration/target) is the real control surface —
        # derived BEFORE the reporting re-time below so control is never affected.
        victron_slots = []
        current_slot = None
        for i, step in enumerate(schedule):
            if step['action'] == 'buy' and step.get('grid_energy', 0.0) > EPS:
                configured_cap = (
                    grid_charge_cap_by_step[i]
                    if grid_charge_cap_by_step and i < len(grid_charge_cap_by_step)
                    else self.max_grid_charge_soc
                )
                target_soc = min(100, int(round(min(step['soc_end'], configured_cap))))
                # A price drop normally needs a new intermediate target so
                # Victron cannot front-load later cheap energy into an earlier
                # expensive slot. The DP may explicitly merge a saturated
                # stage with no earlier headroom. This marker is the exact
                # decision counted inside its global five-target budget.
                starts_target_stage = step.get(
                    'charge_target_stage_start',
                    current_slot is None
                    or step['price'] < current_slot['_prices'][-1] - EPS,
                )
                continues_target_stage = (
                    current_slot is not None
                    and i == current_slot['_end_index'] + 1
                    and not starts_target_stage
                )
                if continues_target_stage:
                    current_slot['duration'] += slot_seconds
                    current_slot['_end_index'] = i
                    current_slot['target_soc'] = target_soc
                    current_slot['_prices'].append(step['price'])
                else:
                    current_slot = {
                        'start': step['time'],
                        'duration': slot_seconds,
                        'target_soc': target_soc,
                        '_end_index': i,
                        '_prices': [step['price']],
                    }
                    victron_slots.append(current_slot)

        # The DP owns Victron's five-window budget. Post-processing must never
        # silently drop a window assumed by the forecast trajectory.
        for s in victron_slots:
            s['avg_price'] = sum(s['_prices']) / len(s['_prices'])
        if len(victron_slots) > VICTRON_CHARGE_WINDOW_BUDGET:
            raise RuntimeError(
                'optimizer produced more than five executable charge windows')
        victron_slots.sort(key=lambda x: x['start'])

        formatted_slots = [{
            'start': s['start'],
            'duration': s['duration'],
            'target_soc': s['target_soc'],
        } for s in victron_slots]

        # Re-time charging to full-power-to-target so the reported trajectory +
        # settlement predictions match the Victron's actual behaviour. Control
        # (victron_slots above; BUY setpoint = 0 below) is unchanged. Best-effort.
        if _safe_float('ESS_MODEL_CHARGE_RATE', 1.0) != 0:
            try:
                self._frontload_charging(
                    schedule, slot_h,
                    grid_charge_cap_by_step=grid_charge_cap_by_step)
            except Exception as e:  # pragma: no cover - defensive
                logging.warning("AI_ESS: charge-rate re-time skipped: %s", e)

        if all('pv' in step and 'load' in step for step in schedule):
            self._carry_surplus_charge(schedule, slot_h)

        # Attach a per-slot reason + canonical control action on the final trajectory
        # so every surface (console, web UI, plan JSON, history) shows the same label.
        for i, step in enumerate(schedule):
            code, text = self._explain_action(schedule, i)
            if (policy_name in ('protected_hybrid', 'green_conservation')
                    and step['action'] == 'hold'
                    and step.get('protected_soc', self.min_soc) > self.min_soc + EPS):
                code = 'HOUSEHOLD_RESERVE_PROTECTED'
                text = (
                    'Holding energy needed for household loads until the next '
                    f"cheap replenishment window (protected {step['protected_soc']:.0f}% SoC)"
                )
            elif policy_name == 'pv_first_self_sufficiency' and step['action'] == 'hold':
                code = 'PV_FIRST_HOLD'
                text = 'PV-first mode: holding while grid/PV covers the current load'
            step['reason_code'] = code
            step['reason'] = text
            step['control_action'] = control_action_for(
                step['action'], step['soc_start'], step['soc_end'], step['grid_energy'])

        # Immediate control for the current slot.
        first = schedule[0]
        mode = first['action']
        export_setpoint = _safe_float('ESS_EXPORT_AC_SETPOINT', -10000.0)
        # PV surplus = exporting while the battery is NOT discharging (SoC flat or
        # rising). This is solar feed-in, not a stored-energy sell.
        pv_surplus = mode == 'sell' and first['soc_end'] >= first['soc_start'] - EPS
        if mode == 'sell' and not pv_surplus:
            # Active battery discharge to the grid: apply the export power the plan
            # actually calls for this slot (grid energy / slot length), not a
            # blanket max-export, so the real SoC trajectory tracks the forecast
            # and the discharge is spread across the peak window. Clamp to the
            # configured export limit (both values are negative; never export more
            # than the limit).
            planned_w = (first['grid_energy'] / slot_h * 1000.0) if slot_h else export_setpoint
            setpoint = float(round(max(planned_w, export_setpoint)))
        else:
            # PV surplus -> leave the setpoint NEUTRAL (0W) and let the Victron ESS
            # route surplus in real time: charge the battery when there is room,
            # feed the grid when it is full. A static forecast-sized export
            # setpoint here would CAP grid export at the forecast surplus and dump
            # real-time excess PV into the battery, so we must not impose one.
            # buy -> Victron charge schedule; self_supply -> 0W; hold is applied by
            # the caller via the PV-aware grid-assist control loop.
            setpoint = 0.0

        return {
            'schedule': schedule,
            'victron_slots': formatted_slots,
            'pv_curtailed_kwh': round(sum(
                _as_float(step.get('pv_curtailed_kwh'), 0.0) or 0.0
                for step in schedule
            ), 4),
            'optimizer_guardrails': self._guardrail_snapshot(),
            'setpoint': setpoint,
            'mode': mode,
            # Canonical control action for the current slot (forecast-based here;
            # the caller refines RETAIN vs IDLE from live PV/load when applying).
            'control_action': first.get('control_action'),
            'reason': first.get('reason'),
            'reason_code': first.get('reason_code'),
            'grid_assist': mode == 'hold',
            'pv_surplus': pv_surplus,
            'current_price': first['price'],
            'current_sell_price': first['sell'] if first.get('export_price_available', True) else None,
            'limit_feed_in': feed_in_limit(
                first['time'], first['price'],
                first['sell'] if first.get('export_price_available', True) else None,
            ),
            'slot_duration_h': slot_seconds / 3600.0,
            'strategy': policy_name,
        }


def _adaptive_plan_score(plan, engine):
    """Return a comparable conservative value for one live-engine candidate."""
    schedule = (plan or {}).get('schedule') or []
    if not schedule:
        return None
    cash_net = sum(_slot_net_eur(step) for step in schedule)
    discharged_dc = 0.0
    for step in schedule:
        delta_soc = max(
            0.0,
            (_as_float(step.get('soc_start'), 0.0) or 0.0)
            - (_as_float(step.get('soc_end'), 0.0) or 0.0),
        )
        discharged_dc += delta_soc / 100.0 * engine.battery_capacity
    lifecycle = discharged_dc * engine.cycle_cost
    risk_hurdle = discharged_dc * engine.arbitrage_margin

    prices = [_as_float(step.get('price'), 0.0) or 0.0 for step in schedule]
    end = schedule[-1]
    # Candidate comparison must value useful energy carried past the visible
    # horizon even when Tibber has not published tomorrow yet. Otherwise the
    # selector mechanically rewards a plan that empties the battery at the last
    # known slot over a self-sufficient plan that retains tomorrow's energy.
    protected_floor = max(
        engine.min_soc,
        _as_float(end.get('protected_soc'), engine.min_soc) or engine.min_soc,
    )
    usable_dc = max(
        0.0,
        ((_as_float(end.get('soc_end'), engine.min_soc) or engine.min_soc)
         - protected_floor)
        / 100.0 * engine.battery_capacity,
    )
    # Do not value every stored kWh as if it were guaranteed to avoid a future
    # peak import. Only credit the configured unknown-horizon household need;
    # this keeps a nearly-full PV-first plan from winning solely through an
    # invented terminal windfall while still comparing plans with different end
    # SoC fairly at a truncated Tibber horizon.
    slot_h = _as_float((plan or {}).get('slot_duration_h'))
    if slot_h is None:
        times = [step.get('time') for step in schedule]
        try:
            gaps = [
                (_coerce_datetime(times[i]) - _coerce_datetime(times[i - 1])).total_seconds()
                / 3600.0
                for i in range(1, len(times))
            ]
            slot_h = min(gap for gap in gaps if gap > 0)
        except (TypeError, ValueError, StopIteration):
            slot_h = engine.slot_minutes / 60.0
    net_loads = [
        (_as_float(step.get('load'), 0.0) or 0.0)
        - (_as_float(step.get('pv'), 0.0) or 0.0)
        for step in schedule
    ]
    continuation = _continuation_assumptions(
        engine, prices, net_loads, slot_h)
    credited_dc = min(usable_dc, continuation['continuation_dc_kwh'])
    terminal_value = (
        credited_dc * engine.discharge_efficiency
        * continuation['terminal_price_eur_per_ac_kwh'])
    return {
        'score_eur': cash_net - lifecycle - risk_hurdle + terminal_value,
        'grid_net_eur': cash_net,
        'lifecycle_cost_eur': lifecycle,
        'risk_hurdle_eur': risk_hurdle,
        'terminal_value_eur': terminal_value,
        'battery_discharge_kwh': discharged_dc,
        'terminal_credited_kwh': credited_dc,
    }


def _adaptive_policy_state_path():
    return Path(
        retrieve_setting('ESS_ADAPTIVE_POLICY_STATE_PATH')
        or 'data/ess_adaptive_policy_state.json'
    )


def _load_adaptive_policy():
    try:
        value = json.loads(_adaptive_policy_state_path().read_text())
        return value if isinstance(value, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _persist_adaptive_policy(selection):
    path = _adaptive_policy_state_path()
    payload = json.dumps(selection, sort_keys=True)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f'.{path.name}.', dir=str(path.parent))
        try:
            with os.fdopen(fd, 'w') as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
    except OSError as error:
        logging.warning('AI_ESS: adaptive policy state could not be persisted: %s', error)


def _select_adaptive_policy(candidates, engine, opportunity_model=None,
                            evaluation_signature=None):
    """Choose Trade only when it materially beats the best conservative plan."""
    metrics = {
        name: _adaptive_plan_score(plan, engine)
        for name, plan in candidates.items()
        if plan
    }
    metrics = {name: value for name, value in metrics.items() if value is not None}
    if not metrics:
        return None, {'enabled': True, 'reason_code': 'NO_FEASIBLE_CANDIDATE'}

    conservative_names = [
        name for name in ('pv_first_self_sufficiency', 'green_conservation', 'protected_hybrid')
        if name in metrics
    ]
    green_schedule = (candidates.get('green_conservation') or {}).get('schedule') or []
    if 'green_conservation' in metrics and sum(
            (_as_float(step.get('load'), 0.0) or 0.0)
            - (_as_float(step.get('pv'), 0.0) or 0.0)
            for step in green_schedule) > EPS:
        # On a forecast energy deficit, use the grid-capable conservation
        # baseline. PV-first cannot replenish the battery through a grey spell.
        conservative_names = ['green_conservation']
    best_conservative = max(
        conservative_names,
        key=lambda name: metrics[name]['score_eur'],
        default=None,
    )
    trade = 'market_arbitrage' if 'market_arbitrage' in metrics else None
    model = opportunity_model or _opportunity_model_from_history()
    minimum_benefit = max(
        0.0, _safe_float('ESS_ADAPTIVE_TRADE_MIN_BENEFIT_EUR', 1.0))
    raw_forecast_risk = max(
        0.0, _as_float(model.get('forecast_risk_eur'), 0.0) or 0.0)
    forecast_risk_cap = max(
        0.0, _safe_float('ESS_ADAPTIVE_FORECAST_RISK_MAX_EUR', 2.0))
    # Historical settlement errors include older forecast/control pipeline
    # versions and common-mode load/PV misses shared by every candidate. They
    # are useful evidence, but allowing that legacy total to grow without bound
    # would permanently disable Trading even after a clear economic win.
    capped_forecast_risk = min(raw_forecast_risk, forecast_risk_cap)
    risk_factor = _clamp(
        _safe_float('ESS_ADAPTIVE_FORECAST_RISK_FACTOR', 0.20), 0.0, 1.0)
    # Settlement error is largely common to every candidate: tomorrow's load
    # and PV miss affects Trade and the conservative alternatives together. The
    # candidate scores already include lifecycle cost and the configured per-kWh
    # arbitrage margin, so adding the whole historical day error again double-
    # counted risk and could reject a clearly superior positive Trade plan. Use
    # only the configured risk fraction as an additional uncertainty premium.
    forecast_risk = capped_forecast_risk * risk_factor
    hurdle = minimum_benefit + forecast_risk

    if trade and best_conservative:
        incremental = (
            metrics[trade]['score_eur']
            - metrics[best_conservative]['score_eur']
        )
        if incremental >= hurdle - EPS:
            selected = trade
            reason_code = 'TRADE_MATERIAL_BENEFIT'
        else:
            selected = best_conservative
            reason_code = 'CONSERVATIVE_POLICY_PREFERRED'
    else:
        selected = trade or best_conservative or max(
            metrics, key=lambda name: metrics[name]['score_eur'])
        incremental = None
        reason_code = 'ONLY_FEASIBLE_POLICY'

    # Avoid policy churn when two plans are economically indistinguishable.
    previous = _load_adaptive_policy()
    previous_name = previous.get('selected')
    dwell_s = max(
        0.0, _safe_float('ESS_ADAPTIVE_POLICY_MIN_DWELL_MIN', 60.0)) * 60.0
    switch_margin = max(
        0.0, _safe_float('ESS_ADAPTIVE_POLICY_SWITCH_MARGIN_EUR', 0.25))
    try:
        within_dwell = time.time() - float(previous.get('selected_at')) < dwell_s
    except (TypeError, ValueError):
        within_dwell = False
    if (within_dwell and previous_name in metrics
            and (previous_name == trade or previous_name in conservative_names)
            and previous_name != selected
            and metrics[selected]['score_eur']
            < metrics[previous_name]['score_eur'] + switch_margin):
        selected = previous_name
        reason_code = 'POLICY_DWELL_HELD'

    now = time.time()
    selected_at = (
        previous.get('selected_at')
        if previous_name == selected and previous.get('selected_at') is not None
        else now
    )
    _persist_adaptive_policy({
        'selected': selected,
        'selected_at': selected_at,
        'evaluated_at': now,
        'price_horizon_signature': evaluation_signature,
    })
    metadata = {
        'enabled': True,
        'selected': selected,
        'reason_code': reason_code,
        'trade_minimum_benefit_eur': round(minimum_benefit, 3),
        'forecast_risk_eur': round(forecast_risk, 3),
        'capped_forecast_risk_eur': round(capped_forecast_risk, 3),
        'forecast_risk_factor': round(risk_factor, 3),
        'raw_forecast_risk_eur': round(raw_forecast_risk, 3),
        'forecast_risk_cap_eur': round(forecast_risk_cap, 3),
        'trade_hurdle_eur': round(hurdle, 3),
        'trade_incremental_benefit_eur': (
            round(incremental, 3) if incremental is not None else None),
        'candidates': {
            name: {key: round(value, 4) for key, value in values.items()}
            for name, values in metrics.items()
        },
    }
    return candidates[selected], metadata


def _price_horizon_signature(price_data, load_forecast=None, pv_forecast=None,
                             discharge_blocked_slots=None, current_soc=None):
    """Return a stable signature of material adaptive-policy inputs.

    The first implementation hashed only the latest price timestamp.  Corrected
    Tibber prices, a materially different PV/load forecast, EV-blocked slots, or
    a changed battery state could therefore leave yesterday's policy locked for
    an hour.  Quantisation avoids a full three-policy comparison for sensor
    noise while invalidating the cache for economically meaningful changes.
    """
    def forecast_rows(values):
        if isinstance(values, dict):
            rows = values.items()
        else:
            rows = enumerate(values or ())
        normalized = []
        for key, value in rows:
            numeric = _as_float(value)
            if numeric is None:
                continue
            try:
                label = _coerce_datetime(key).isoformat()
            except (TypeError, ValueError, OverflowError):
                label = str(key)
            # 0.05 kWh is 200 W over a quarter hour: material to household
            # coverage, but coarse enough not to react to forecast jitter.
            normalized.append((label, round(numeric / 0.05) * 0.05))
        return sorted(normalized)

    prices = []
    for point in price_data or ():
        try:
            prices.append((
                _coerce_datetime(point.get('start')).isoformat(),
                round(float(point.get('total')), 5),
                exchange_price(point),
            ))
        except (AttributeError, TypeError, ValueError):
            continue
    blocked = []
    for value in discharge_blocked_slots or ():
        try:
            blocked.append(_coerce_datetime(value).isoformat())
        except (TypeError, ValueError):
            blocked.append(str(value))
    soc = _as_float(current_soc)
    payload = {
        'policy_revision': 'green-exact-supply-v1',
        'prices': prices,
        'load': forecast_rows(load_forecast),
        'pv': forecast_rows(pv_forecast),
        'blocked': sorted(blocked),
        # A two-point SoC bucket forces comparison after a material state move
        # without turning every BMS decimal update into three optimizer solves.
        'soc_bucket': round(soc / 2.0) * 2.0 if soc is not None else None,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(encoded).hexdigest()[:20]


def optimize_schedule(current_soc, price_data, load_forecast=None, pv_forecast=None,
                      discharge_blocked_slots=None):
    started = time.monotonic()

    def finish(result):
        """Attach cheap runtime telemetry without changing result identity."""
        if isinstance(result, dict):
            elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
            result['optimizer_runtime_ms'] = elapsed_ms
            if elapsed_ms > 30_000:
                logging.warning(
                    'AI_ESS: optimizer cycle took %.1fs; retaining the prior '
                    'control state until this completed plan is applied.',
                    elapsed_ms / 1000.0,
                )
        return result

    engine = OptimizationEngine()
    # Protect the opening stored-energy tranche at its persisted cost basis. New
    # energy bought later in this plan retains its own economics (best-effort;
    # failure to load the basis never blocks planning).
    try:
        from lib import ess_cost_basis
        engine.set_cost_basis_floor(ess_cost_basis.current_basis())
    except Exception as e:  # pragma: no cover - defensive
        logging.warning("AI_ESS: cost-basis floor unavailable (%s); planning without it.", e)
    adaptive_enabled = str(
        retrieve_setting('ESS_ADAPTIVE_POLICY_ENABLED') or '').strip().lower() in {
            '1', 'true', 'yes', 'on'}
    if not adaptive_enabled:
        return finish(engine.optimize_with_daily_policy(
            current_soc, price_data, load_forecast, pv_forecast,
            discharge_blocked_slots=discharge_blocked_slots))

    signature = _price_horizon_signature(
        price_data,
        load_forecast,
        pv_forecast,
        discharge_blocked_slots,
        current_soc,
    )
    previous = _load_adaptive_policy()
    interval_s = max(
        0.0,
        _safe_float('ESS_ADAPTIVE_FULL_EVALUATION_INTERVAL_MIN', 60.0),
    ) * 60.0
    previous_policy = previous.get('selected')
    try:
        recent_evaluation = (
            time.time() - float(previous.get('evaluated_at')) < interval_s)
    except (TypeError, ValueError):
        recent_evaluation = False
    can_reuse = (
        previous_policy in {
            'market_arbitrage',
            'pv_first_self_sufficiency',
            'green_conservation',
        }
        and recent_evaluation
        and previous.get('price_horizon_signature') == signature
    )
    if can_reuse:
        selected = engine.optimize_with_daily_policy(
            current_soc, price_data, load_forecast, pv_forecast,
            discharge_blocked_slots=discharge_blocked_slots,
            policy_name=previous_policy,
        )
        if selected:
            result = dict(selected)
            metrics = _adaptive_plan_score(result, engine)
            result['adaptive_policy'] = {
                'enabled': True,
                'selected': previous_policy,
                'reason_code': 'SCHEDULED_POLICY_REEVALUATION_PENDING',
                'full_evaluation': False,
                'full_evaluation_interval_min': interval_s / 60.0,
                'candidates': {
                    previous_policy: {
                        key: round(value, 4)
                        for key, value in (metrics or {}).items()
                    },
                },
            }
            return finish(result)

    market = engine.optimize_with_daily_policy(
        current_soc, price_data, load_forecast, pv_forecast,
        discharge_blocked_slots=discharge_blocked_slots)
    candidates = {
        'market_arbitrage': market,
        'pv_first_self_sufficiency': engine.optimize_with_daily_policy(
            current_soc, price_data, load_forecast, pv_forecast,
            discharge_blocked_slots=discharge_blocked_slots,
            policy_name='pv_first_self_sufficiency',
        ),
        'green_conservation': engine.optimize_with_daily_policy(
            current_soc, price_data, load_forecast, pv_forecast,
            discharge_blocked_slots=discharge_blocked_slots,
            policy_name='green_conservation',
        ),

    }
    selected, metadata = _select_adaptive_policy(
        candidates, engine, evaluation_signature=signature)
    if selected is None:
        return finish(market)
    result = dict(selected)
    metadata['full_evaluation'] = True
    metadata['full_evaluation_interval_min'] = interval_s / 60.0
    result['adaptive_policy'] = metadata
    return finish(result)


def format_plan_summary(result, *, batt_soc=None, source="", price_points=None,
                        pv_remaining=None, max_hours=None, today_actuals=None,
                        applied_setpoint=None) -> str:
    """Render an optimizer result as a human-readable, multi-line plan summary.

    Shared by the dry-run script and the live service log so the same plan view
    appears in both places (and the service log shows how plans change over time).

    ``max_hours`` (optional) limits the per-slot table to the next N hours to keep
    the service log compact; the cost summary is still computed over the full
    horizon.
    """
    if not result:
        return "AI_ESS plan: <no feasible plan>"

    schedule = result.get('schedule', [])
    line = "=" * 78

    # --- Build the per-slot table (and accumulate cost totals) --------------
    cutoff = None
    if max_hours is not None and schedule:
        try:
            cutoff = schedule[0]['time'] + timedelta(hours=max_hours)
        except Exception:
            cutoff = None

    shown = 0
    rows = []
    total_import_cost = total_export_rev = total_import_kwh = total_export_kwh = 0.0
    day_totals = {}  # date -> {imp_kwh, imp_cost, exp_kwh, exp_rev, slots}
    for step in schedule:
        g = step['grid_energy']
        buy = step['price']
        sell = step.get('sell', buy)
        ca = step.get('control_action') or control_action_for(
            step['action'], step['soc_start'], step['soc_end'], g)

        try:
            day_key = step['time'].date()
        except Exception:
            day_key = None
        dt = day_totals.setdefault(day_key, {'imp_kwh': 0.0, 'imp_cost': 0.0,
                                             'exp_kwh': 0.0, 'exp_rev': 0.0, 'slots': 0})
        dt['slots'] += 1

        # Project the grid flow that will actually settle: an IDLE slot's PV surplus
        # into a non-full battery charges it (SoC up / cost basis down) instead of
        # exporting, so book no grid revenue for it — the stored value is realised
        # later (a SELL slot or an avoided import). Keeps the forecast honest and
        # convergent with the settled actuals.
        if g > 0:
            total_import_kwh += g
            total_import_cost += g * buy
            dt['imp_kwh'] += g
            dt['imp_cost'] += g * buy
        elif g < 0:
            battery_full = step.get('soc_end') is not None and step['soc_end'] >= 99.0
            if ca != 'IDLE' or battery_full:
                total_export_kwh += -g
                total_export_rev += -g * sell
                dt['exp_kwh'] += -g
                dt['exp_rev'] += -g * sell

        if cutoff is not None and step['time'] > cutoff:
            continue
        shown += 1
        try:
            when = step['time'].strftime('%a %H:%M')
        except Exception:
            when = str(step['time'])
        # IDLE grid flow is a projection (Victron decides) — show it muted.
        grid_cell = f"{g:>9.2f}" if ca != 'IDLE' else f"{('~%.2f' % g):>9}"
        rows.append(f"  {when:<12} {ca:<11} {buy:>8.4f} {sell:>8.4f} "
                    f"{step['soc_start']:>5.0f}->{step['soc_end']:<5.0f} {grid_cell}")

    net_cost = total_import_cost - total_export_rev

    # --- Assemble output: per-slot breakdown FIRST, key summary LAST so the
    #     headline sections sit at the bottom of the log (visible first when
    #     scrolling up) -----------------------------------------------------
    out = [line]
    plan_header = "PER-SLOT PLAN"
    if cutoff is not None and shown < len(schedule):
        plan_header += f"  (next {max_hours}h: {shown} of {len(schedule)} slots)"
    out.append(plan_header)
    out.append(f"  {'time':<12} {'mode':<11} {'buy':>8} {'sell':>8} {'soc':>13} {'grid kWh':>9}")
    out.extend(rows)

    out.append(line)
    out.append("AI ESS OPTIMIZER PLAN")
    if batt_soc is not None:
        out.append(f"Starting SoC          : {batt_soc:.1f}%" + (f"  ({source})" if source else ""))
    if price_points is not None:
        out.append(f"Price points loaded   : {price_points} "
                   f"(plan slot ~ {result.get('slot_duration_h', 0):.2f}h)")
    if pv_remaining is not None:
        out.append(f"PV remaining (STATE)  : {pv_remaining} Wh")

    adaptive = result.get('adaptive_policy') or {}
    if adaptive:
        out.append(line)
        out.append("ADAPTIVE SUMMER POLICY")
        out.append(
            f"  Selected   : {adaptive.get('selected')} "
            f"({adaptive.get('reason_code')})")
        out.append(
            f"  Trade edge : {adaptive.get('trade_incremental_benefit_eur')} €; "
            f"required {adaptive.get('trade_hurdle_eur')} €")

    policy = result.get('planning_policy') or {}
    if policy:
        out.append(line)
        out.append("UNIFIED HORIZON POLICY")
        out.append(f"  Selected   : {policy.get('selected')}  ({policy.get('reason_code')})")
        out.append(
            f"  Objective  : {policy.get('objective')} · "
            f"{policy.get('victron_window_budget')} Victron windows max")

    out.append(line)
    vslots = result.get('victron_slots', [])
    out.append(
        "VICTRON GRID-CHARGE SLOTS "
        f"({len(vslots)} / {VICTRON_CHARGE_WINDOW_BUDGET} max)")
    if vslots:
        for i, s in enumerate(vslots):
            try:
                when = s['start'].strftime('%a %H:%M')
            except Exception:
                when = str(s['start'])
            out.append(f"  [{i}] {when}  duration {s['duration'] // 60:>4} min  "
                       f"-> target {s['target_soc']}% SoC")
    else:
        out.append("  (none - no grid charging planned this horizon)")

    out.append(line)
    out.append("IMMEDIATE DECISION (current slot, live)")
    mode = result.get('mode', '')
    ca = result.get('control_action') or control_action_for(
        mode, 0.0, 0.0, 0.0)
    out.append(f"  Action      : {ca}")
    if result.get('reason'):
        out.append(f"  Reason      : {result.get('reason')}")
    out.append(f"  Price       : {result.get('current_price', 0):.4f} /kWh")
    out.append(f"  Battery     : {CONTROL_BATTERY.get(ca, '-')}")

    # Live grid flow: use the actually-applied setpoint when provided, else the
    # planned setpoint. Positive = importing, negative = exporting, 0 = idle.
    sp = applied_setpoint if applied_setpoint is not None else result.get('setpoint', 0.0)
    try:
        sp = float(sp)
    except (TypeError, ValueError):
        sp = 0.0
    if sp > 0:
        grid_note = f"import {sp:.0f} W"
    elif sp < 0:
        grid_note = f"export {abs(sp):.0f} W"
    elif mode == 'hold':
        grid_note = "idle (PV covering load)"
    else:
        grid_note = "idle"
    out.append(f"  Grid now    : {grid_note}")
    out.append(f"  Setpoint    : {sp:.0f} W")
    out.append(f"  Feed-in cap : {'ON (0 W — negative price)' if result.get('limit_feed_in') else 'off'}")

    out.append(line)
    today = datetime.now().date()

    has_actuals = today_actuals is not None
    act = today_actuals or {}
    a_imp_kwh = float(act.get('imp_kwh', 0.0) or 0.0)
    a_imp_cost = float(act.get('imp_cost', 0.0) or 0.0)
    a_exp_kwh = float(act.get('exp_kwh', 0.0) or 0.0)
    a_exp_rev = float(act.get('exp_rev', 0.0) or 0.0)

    def _row(label, imp_kwh, imp_cost, exp_kwh, exp_rev):
        net = imp_cost - exp_rev
        net_str = f"€{abs(net):.2f} {'profit' if net < 0 else 'cost'}"
        return (f"  {label:<24}"
                f"import {imp_kwh:6.2f} kWh €{imp_cost:6.2f}   "
                f"export {exp_kwh:6.2f} kWh €{exp_rev:6.2f}   "
                f"net {net_str}")

    out.append("DAY COST SUMMARY  (" + ("actuals so far + forecast)" if has_actuals else "forecast)"))

    for day_key in sorted(k for k in day_totals if k is not None):
        d = day_totals[day_key]
        f_imp_kwh, f_imp_cost = d['imp_kwh'], d['imp_cost']
        f_exp_kwh, f_exp_rev = d['exp_kwh'], d['exp_rev']

        if day_key == today and has_actuals:
            label = day_key.strftime('%a %d %b') + " (today)"
            out.append(_row(label,
                            f_imp_kwh + a_imp_kwh, f_imp_cost + a_imp_cost,
                            f_exp_kwh + a_exp_kwh, f_exp_rev + a_exp_rev))
            out.append(_row("    └ Actual", a_imp_kwh, a_imp_cost, a_exp_kwh, a_exp_rev))
            out.append(_row("    └ Forecasted", f_imp_kwh, f_imp_cost, f_exp_kwh, f_exp_rev))
        else:
            label = day_key.strftime('%a %d %b')
            if day_key == today:
                label += " (today, remaining)"
            out.append(_row(label, f_imp_kwh, f_imp_cost, f_exp_kwh, f_exp_rev))

    g_imp_kwh = total_import_kwh + (a_imp_kwh if has_actuals else 0.0)
    g_imp_cost = total_import_cost + (a_imp_cost if has_actuals else 0.0)
    g_exp_kwh = total_export_kwh + (a_exp_kwh if has_actuals else 0.0)
    g_exp_rev = total_export_rev + (a_exp_rev if has_actuals else 0.0)

    out.append("  " + "─" * 74)
    out.append(_row("TOTAL", g_imp_kwh, g_imp_cost, g_exp_kwh, g_exp_rev))
    out.append(f"  ({len(schedule)} forecast slots, ~{len(schedule) * result.get('slot_duration_h', 0):.1f}h"
               + (" + today's actuals)" if has_actuals else ")"))
    out.append(line)
    return "\n".join(out)
