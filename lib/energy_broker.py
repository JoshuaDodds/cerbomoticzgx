import time
import threading
import math
import schedule as scheduler
from datetime import datetime as _dt

from paho.mqtt import publish
from lib.config_retrieval import retrieve_setting
from lib.constants import cerboGxEndpoint, systemId0
from lib.constants import logging, PythonToVictronWeekdayNumberConversion
from lib.helpers import get_seasonally_adjusted_max_charge_slots, calculate_max_discharge_slots_needed, publish_message, round_up_to_nearest_10, remove_message, current_min_soc_reserve, clear_victron_schedules as _clear_victron_schedules_helper
from lib.ess_tariff import AMSTERDAM, exchange_price, export_rate, feed_in_limit, price_interval_hours, uses_separate_export
from lib.tibber_api import lowest_48h_prices, lowest_24h_prices
from lib.notifications import pushover_notification
from lib.tibber_api import publish_pricing_data, get_all_price_points
from lib.global_state import GlobalStateClient
from lib.victron_integration import ac_power_setpoint, limit_grid_feed_in, set_minimum_ess_soc
from lib.ess_optimizer_selector import (
    OPTIMIZER_MODE,
    _coerce_datetime,
    optimize_schedule,
)
from lib.appliance_mode import APPLIANCE_OPTIMIZATION_ENABLED
from lib import history_store as _hist
from lib.ev_history import attribute_ev_grid_cost
from lib.forecast_projection import slot_remaining_fraction

STATE = GlobalStateClient()


def _get_float_setting(setting_name: str, default: float) -> float:
    """Return a configuration value parsed as float with a safe default."""
    raw_value = retrieve_setting(setting_name)
    if raw_value in (None, "", "None"):
        return default

    try:
        return float(raw_value)
    except (TypeError, ValueError):
        logging.warning(
            "EnergyBroker: Unable to parse %s value '%s'. Falling back to default %.2f.",
            setting_name,
            raw_value,
            default,
        )
        return default


def _optimizer_guardrails_snapshot() -> dict:
    return {
        'max_grid_charge_soc': _get_float_setting('ESS_MAX_GRID_CHARGE_SOC', 100.0),
        'min_sell_price': _get_float_setting('ESS_MIN_SELL_PRICE', 0.0),
        'battery_cycle_cost': _get_float_setting('ESS_BATTERY_CYCLE_COST', 0.0),
        'arbitrage_margin': _get_float_setting('ESS_ARBITRAGE_MARGIN', 0.0),
    }


# Module configuration parsed safely so a missing/blank setting can never crash
# the import of this module (which controls critical power infrastructure).
MAX_TIBBER_BUY_PRICE = _get_float_setting('MAX_TIBBER_BUY_PRICE', 0.20)
ESS_EXPORT_AC_SETPOINT = _get_float_setting('ESS_EXPORT_AC_SETPOINT', -10000.0)
DAILY_HOME_ENERGY_CONSUMPTION = _get_float_setting('DAILY_HOME_ENERGY_CONSUMPTION', 12.0)
_LAST_WEATHER_LOG_SIGNATURE = None
_WEATHER_LOAD_LOG_THRESHOLD_KWH = 0.10
_WEATHER_PV_SHIFT_LOG_THRESHOLD_KWH = 0.25
_WEATHER_PV_TOTAL_LOG_THRESHOLD_KWH = 0.10
_AI_OPTIMIZER_LOCK = threading.Lock()
# The optional strategy evaluator must never overlap itself or delay the live
# controller.  It is deliberately separate from _AI_OPTIMIZER_LOCK because it
# runs only on a frozen snapshot after all operational work has completed.

# History classification guardrails. These do not constrain live control; they
# only decide whether a sample is trustworthy enough to teach the optimizer.
_EV_CHARGER_MAX_KW = 16.0
_SITE_MAX_LOAD_KW = 32.0
_EV_POWER_COHERENCE_TOLERANCE_W = 500.0
_LEGACY_UNCLASSIFIED_LOAD_MAX_W = 6000.0
_METER_DELTA_MARGIN = 1.25
_METER_DELTA_RESOLUTION_KWH = 0.05
# Settlement money deltas larger than this price times the slot's energy, plus
# the tolerance, are counter resets or lag, not real costs.
_MAX_ABS_PRICE_EUR_KWH = 2.0
_MONEY_DELTA_TOLERANCE_EUR = 0.10


def _is_truthy(value: str | None, default: bool) -> bool:
    if value in (None, "", "None"):
        return default

    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _weather_context_log_message(summary: dict | None) -> str | None:
    if not summary:
        return None

    def _f(key, default=0.0):
        try:
            return float(summary.get(key, default) or 0.0)
        except (TypeError, ValueError):
            return default

    source = str(summary.get('source') or 'weather').replace('-', ' ').title().replace(' ', '-')
    max_temp = summary.get('max_temp_c')
    load_delta = _f('load_adj_today_kwh')
    pv_shift = _f('pv_shadow_abs_delta_kwh')
    pv_net = _f('pv_shadow_net_delta_kwh')
    hvac_apply = bool(summary.get('hvac_apply'))
    pv_apply = bool(summary.get('pv_apply'))

    def _signed(value):
        return f"{value:+.2f}"

    max_temp_txt = ""
    try:
        max_temp_txt = f" (max {float(max_temp):.1f}C)"
    except (TypeError, ValueError):
        pass

    parts = []
    if abs(load_delta) >= _WEATHER_LOAD_LOG_THRESHOLD_KWH:
        parts.append(f"load {_signed(load_delta)} kWh today{max_temp_txt}")
    if abs(pv_shift) >= _WEATHER_PV_SHIFT_LOG_THRESHOLD_KWH or abs(pv_net) >= _WEATHER_PV_TOTAL_LOG_THRESHOLD_KWH:
        if abs(pv_net) >= _WEATHER_PV_TOTAL_LOG_THRESHOLD_KWH:
            parts.append(f"PV total {_signed(pv_net)} kWh, timing shifted {abs(pv_shift):.2f} kWh")
        else:
            parts.append(f"PV timing shifted {abs(pv_shift):.2f} kWh, total unchanged")

    if not parts:
        return None

    action = "applied" if (hvac_apply or pv_apply) else "observed (not applied)"
    detail = "; ".join(parts)
    return f"Weather forecast {action}: {source} {detail}."


def _weather_context_log_signature(summary: dict | None) -> tuple | None:
    if not summary:
        return None

    def _float_value(key):
        try:
            return float(summary.get(key) or 0.0)
        except (TypeError, ValueError, AttributeError):
            return 0.0

    def _nearest_bucket(value, step):
        return round(value / step) if step else value

    def _floor_bucket(value, step):
        return int(abs(value) / step) if step else value

    return (
        summary.get('source'),
        bool(summary.get('hvac_apply')),
        bool(summary.get('pv_apply')),
        _nearest_bucket(_float_value('max_temp_c'), 0.5),
        _nearest_bucket(_float_value('load_adj_today_kwh'), 0.25),
        _floor_bucket(_float_value('pv_shadow_abs_delta_kwh'), 1.0),
        _nearest_bucket(_float_value('pv_shadow_net_delta_kwh'), 0.10),
    )


def _log_weather_context_once(summary: dict | None) -> None:
    global _LAST_WEATHER_LOG_SIGNATURE

    msg = _weather_context_log_message(summary)
    if not msg:
        return

    signature = _weather_context_log_signature(summary)
    if signature == _LAST_WEATHER_LOG_SIGNATURE:
        return
    _LAST_WEATHER_LOG_SIGNATURE = signature
    logging.info(msg)


def _should_skip_night_charge(
    batt_soc: float | None,
    charge_context: str | None,
) -> tuple[bool, str | None]:
    """Determine whether the nightly charge schedule should be skipped."""
    if charge_context != "nightly":
        return False, None

    if batt_soc is None:
        return False, None

    if not _is_truthy(retrieve_setting("NIGHT_CHARGE_SKIP_ENABLED"), True):
        return False, None

    min_soc = _get_float_setting("NIGHT_CHARGE_SKIP_MIN_SOC", 70.0)
    max_soc = _get_float_setting("NIGHT_CHARGE_SKIP_MAX_SOC", 100.0)

    if max_soc < min_soc:
        max_soc = min_soc

    if min_soc <= batt_soc <= max_soc:
        message = (
            "EnergyBroker: Skipping nightly charge schedule because battery "
            f"SoC is {round(batt_soc, 2)}% which falls within the configured "
            f"skip range of {min_soc}-{max_soc}%."
        )
        return True, message

    if batt_soc > max_soc:
        message = (
            "EnergyBroker: Skipping nightly charge schedule because battery "
            f"SoC is {round(batt_soc, 2)}% which is above the configured skip "
            f"maximum of {max_soc}%."
        )
        return True, message

    return False, None

# Tracks the last-logged AI optimizer health state so we log only on transitions
# (active<->fallback) instead of on every event-driven invocation.
_ai_health_last_logged = {"state": None}


def _ai_optimizer_active_and_healthy() -> bool:
    """True when the AI optimizer is enabled and has succeeded within the last hour."""
    if not _is_truthy(retrieve_setting('AI_POWERED_ESS_ALGORITHM'), False):
        return False
    last_ai_success = STATE.get('ai_success_timestamp')
    try:
        return bool(last_ai_success) and (0 <= time.time() - float(last_ai_success) < 3600)
    except (TypeError, ValueError):
        return False


def _log_ai_health_transition(healthy: bool) -> None:
    """Log the AI health state only when it changes, to avoid log spam."""
    if _ai_health_last_logged["state"] == healthy:
        return
    _ai_health_last_logged["state"] = healthy
    if healthy:
        logging.info("EnergyBroker: AI Optimizer active and healthy; legacy buy/sell logic standing down.")
    else:
        logging.warning("EnergyBroker: AI Optimizer enabled but stale/unhealthy; legacy logic active as fallback.")


def main():
    logging.info("EnergyBroker: Initializing...")
    schedule_tasks()
    logging.info("EnergyBroker: Initialization complete.")


def schedule_tasks():
    # ESS Scheduled Tasks
    scheduler.every().hour.at(":00").do(manage_sale_of_stored_energy_to_the_grid)

    # AI Optimization Loop — aligned to the clock quarter-hours (:00/:15/:30/:45)
    # so each 15-minute price slot's decision is applied right at its boundary,
    # not offset by however many minutes after start the loop happens to fire.
    for _qh in (":00", ":15", ":30", ":45"):
        scheduler.every().hour.at(_qh).do(run_ai_optimizer)

    # Poll Domoticz for EV charging power + gas usage for the dashboard (best-effort).
    scheduler.every(1).minutes.do(_publish_domoticz_aux)

    # Daily next-day pricing refresh + (re)optimization.
    # Tibber publishes the next day's day-ahead prices around 13:00 local time.
    # At 13:05 we refresh pricing so the optimizer can plan over the full
    # today+tomorrow (48h) horizon and place charge/discharge across the day
    # boundary when that maximises revenue over the monthly settlement period.
    scheduler.every().day.at("13:05").do(run_daily_price_update_and_optimize)

    # Grid Charging Scheduled Tasks
    scheduler.every().day.at("09:30").do(set_charging_schedule, caller="TaskScheduler()", silent=True)
    scheduler.every().day.at(
        "21:30"
    ).do(
        set_charging_schedule,
        caller="TaskScheduler()",
        silent=True,
        schedule_type='48h',
        charge_context='nightly',
    )

    # History maintenance: roll complete past months of NDJSON into immutable Parquet.
    # Runs in the small hours; idempotent and self-healing, so most days it's a no-op
    # (only the just-completed month, on the 1st, has anything to do).
    scheduler.every().day.at("03:20").do(_run_history_compaction)


def _run_history_compaction():
    """Compact complete past months of history NDJSON into per-month Parquet.

    Only past months are touched (the current month stays hot NDJSON), the write is
    atomic, and source NDJSON is removed only after a verified rename — so a pod restart
    mid-run can't lose data. Gated by ``HISTORY_COMPACTION_ENABLED`` (default on) and a
    working DuckDB; any failure is logged and never affects control.
    """
    import os
    try:
        if not _is_truthy(retrieve_setting('HISTORY_COMPACTION_ENABLED'), True):
            return
        if not _hist.duckdb_available():
            logging.info("EnergyBroker: history compaction skipped — duckdb not installed.")
            return
        history_dir = retrieve_setting('HISTORY_DIR') or 'data/history'
        done = _hist.backfill_cold_months(history_dir, remove_ndjson=True)
        if done:
            logging.info("EnergyBroker: history compaction wrote %d Parquet file(s): %s",
                         len(done), ", ".join(os.path.basename(p) for p in done))
    except Exception as e:
        logging.warning("EnergyBroker: history compaction failed: %s", e)


def _publish_domoticz_aux():
    """Read EV charging power + gas usage from Domoticz and publish them to STATE
    (mirrored to the MQTT GlobalState topics) so the dashboard can show an EV node
    and gas usage. Best-effort and read-only — any failure is ignored and never
    affects ESS control. IDXs are configurable (DOMOTICZ_EV_IDX / DOMOTICZ_GAS_IDX).
    """
    try:
        from lib.domoticz_updater import domoticz_device_number, domoticz_sun_times
        ev_idx = retrieve_setting('DOMOTICZ_EV_IDX') or '627'
        gas_idx = retrieve_setting('DOMOTICZ_GAS_IDX') or '291'
        ev_w = domoticz_device_number(int(ev_idx), fields=("Usage", "Data"))     # live W
        if ev_w is not None:
            STATE.set('ev_power', round(ev_w, 1))
        ev_kwh = domoticz_device_number(int(ev_idx), fields=("CounterToday",))   # today kWh
        if ev_kwh is not None:
            STATE.set('ev_today_kwh', round(ev_kwh, 3))
        gas_m3 = domoticz_device_number(int(gas_idx), fields=("CounterToday", "Data"))
        if gas_m3 is not None:
            STATE.set('gas_today_m3', round(gas_m3, 3))
        sunrise, sunset = domoticz_sun_times()
        if sunrise:
            STATE.set('sun_rise', sunrise)
        if sunset:
            STATE.set('sun_set', sunset)
        if ev_w is None and gas_m3 is None:
            logging.warning("AI_ESS: Domoticz aux read returned nothing — check DZ_URL_PREFIX "
                            "and IDXs (ev=%s, gas=%s).", ev_idx, gas_idx)
        else:
            logging.debug("AI_ESS: Domoticz aux — ev=%sW gas=%sm3 sun=%s/%s",
                          ev_w, gas_m3, sunrise, sunset)
    except Exception as e:
        logging.warning(f"AI_ESS: Domoticz aux publish failed: {e}")


def retrieve_latest_tibber_pricing():
    if retrieve_setting('TIBBER_UPDATES_ENABLED') != '1':
        return None
    else:
        publish_pricing_data(__name__)
        logging.debug(f"EnergyBroker: Running task: retrieve_latest_tibber_pricing()")


def publish_export_schedule(price_list: list) -> None:
    if price_list:
        if len(price_list) == 0:
            message = "No export today."
        elif len(price_list) == 1:
            item = "{:.4f}".format(price_list[0])
            message = f"Export at: {item}"
        else:
            items = " and ".join("{:.4f}".format(item) for item in price_list)
            message = f"Export at: {items}"

        publish_message("Tibber/home/price_info/today/tibber_export_schedule_status", message=message, retain=True)

    else:
        publish_message("Tibber/home/price_info/today/tibber_export_schedule_status", message="No export today.", retain=True)


def get_todays_n_highest_prices(batt_soc: float, ess_net_metering_batt_min_soc: float = 0.0) -> list:
    ess_net_metering_enabled = STATE.get('ess_net_metering_enabled') or False

    if batt_soc > ess_net_metering_batt_min_soc and ess_net_metering_enabled:
        n = calculate_max_discharge_slots_needed(batt_soc - ess_net_metering_batt_min_soc)
        prices = [
            STATE.get('tibber_cost_highest_today'),
            STATE.get('tibber_cost_highest2_today'),
            STATE.get('tibber_cost_highest3_today'),
        ]

        sorted_items = sorted(prices, reverse=True)
        price_list = sorted_items[:n] if len(sorted_items[:n]) != 0 else None
        if price_list:
            publish_export_schedule(price_list)

        return price_list

    else:
        message = "No export scheduled."
        publish_message("Tibber/home/price_info/today/tibber_export_schedule_status", message=message, retain=True)

        return None


def should_start_selling(price_now: float, batt_soc: float, ess_net_metering_batt_min_soc: float):
    prices = get_todays_n_highest_prices(batt_soc=batt_soc, ess_net_metering_batt_min_soc=ess_net_metering_batt_min_soc)
    if not prices:
        return False
    else:
        return any(price_now >= price for price in prices)


def manage_sale_of_stored_energy_to_the_grid() -> None:
    if _grid_connection_state() is False or _ai_ess_override_on():
        return
    # Defer to the AI optimizer when it is enabled and healthy (log only on change).
    if _is_truthy(retrieve_setting('AI_POWERED_ESS_ALGORITHM'), False):
        healthy = _ai_optimizer_active_and_healthy()
        _log_ai_health_transition(healthy)
        if healthy:
            return

    batt_soc = STATE.get('batt_soc')
    tibber_price_now = STATE.get('tibber_price_now') or 0
    ac_setpoint = STATE.get('ac_power_setpoint')
    ess_net_metering = STATE.get('ess_net_metering_enabled') or False
    ess_net_metering_overridden = STATE.get('ess_net_metering_overridden') or False
    ess_net_metering_batt_min_soc = STATE.get('ess_net_metering_batt_min_soc')

    if uses_separate_export(_dt.now(AMSTERDAM)):
        # The legacy schedule ranks imports and has no separate export series.
        if _get_float_setting('ESS_EXPORT_AC_SETPOINT', -13000) == float(ac_setpoint or 0):
            ac_power_setpoint(watts="0.0", override_ess_net_mettering=False)
        return

    get_todays_n_highest_prices(batt_soc, ess_net_metering_batt_min_soc)

    if ess_net_metering_overridden:
        if batt_soc <= ess_net_metering_batt_min_soc:
            if ac_setpoint < 0.0:
                ac_power_setpoint(watts="0.0", override_ess_net_mettering=False)
                logging.info(f"AC Power Setpoint changed to 0.0")
                logging.info(f"Stopped energy export at {batt_soc}% SOC because of DynEss min batt SoC configuration setting.")
                pushover_notification("Energy Sale Alert",
                                      f"Stopped energy export at {batt_soc}% SOC because of DynEss min batt SoC setting.")

    if not ess_net_metering_overridden:
        if batt_soc > ess_net_metering_batt_min_soc \
                and should_start_selling(tibber_price_now, batt_soc, ess_net_metering_batt_min_soc) \
                and tibber_price_now > 0 \
                and ess_net_metering:

            if ac_setpoint != ESS_EXPORT_AC_SETPOINT:
                ac_power_setpoint(watts=str(ESS_EXPORT_AC_SETPOINT), override_ess_net_mettering=False)

                logging.info(f"Beginning to sell energy at {batt_soc}% SOC and a price of {round(tibber_price_now, 3)}")
                pushover_notification("Energy Sale Alert",
                                      f"Beginning to sell energy at a cost of {round(tibber_price_now, 3)}")
        else:
            if ess_net_metering and ac_setpoint < 0.0:
                ac_power_setpoint(watts="0.0", override_ess_net_mettering=False)

                logging.info(f"AC Power Setpoint changed to 0.0")
                logging.info(f"Stopped energy export at {batt_soc}% SOC and a current price of {round(tibber_price_now, 3)}")
                pushover_notification("Energy Sale Alert",
                                      f"Stopped energy export at {batt_soc}% and a current price of {round(tibber_price_now, 3)}")


def adjust_grid_setpoint(watts, override_ess_net_mettering):
    target_watts = int(round_up_to_nearest_10(watts))
    ac_power_setpoint(watts=target_watts, override_ess_net_mettering=override_ess_net_mettering, silent=True)
    return target_watts


def manage_grid_usage_based_on_current_price(price: float = None, power: any = None) -> None:
    """
    Manages and allows automatic or manual toggle of a "passthrough" mode control loop which matches power consumption
    to a grid setpoint to allow consumption from grid while having a fallback to battery in case of grid instability.
    """
    # No grid-dependent setpoint is meaningful while Victron explicitly reports
    # islanded operation. This also blocks the event-driven retain loop between
    # optimizer cycles, leaving the emergency reserve available to the house.
    if _grid_connection_state() is False:
        if STATE.get('ai_grid_assist') == 'on':
            STATE.set('ai_grid_assist', 'off')
        return

    # When the AI optimizer is in control, the legacy auto/manual grid logic must
    # stand down so it does not clobber the AI's setpoint. The one exception is
    # AI grid-assist ("retain") mode, where we DO match the grid setpoint to the
    # live house load so the battery is held.
    if _ai_optimizer_active_and_healthy():
        manual_grid_assist = _manual_grid_charge_on()
        if STATE.get('ai_grid_assist') == 'on' or manual_grid_assist:
            # During an AI BUY slot the optimizer is ALREADY importing from grid to
            # charge the battery (its own, larger, charge setpoint + Victron schedule).
            # A retain "cover the load" setpoint here would clobber that BUY charge and
            # improperly interfere with the buy slot, so stand down: a charging battery
            # is by definition retained (not draining), so retain mode is already met.
            if str(STATE.get('ai_control_action') or '').upper() == 'BUY':
                return
            # Retain mode (AI plan OR manual grid-charge override): import only what
            # PV can't cover; stay at 0 when PV covers the load so surplus PV charges
            # the battery / exports. The manual override keeps the setpoint tracking
            # live load between 15-min cycles so a full-power EV charge is covered by
            # the grid the instant it ramps, without draining the battery.
            _apply_grid_assist_setpoint(power, cover_all_load=manual_grid_assist)
        return

    ess_net_metering_overridden = STATE.get('ess_net_metering_overridden') or False
    price = price if price is not None else STATE.get('tibber_price_now')
    grid_charging_enabled = STATE.get('grid_charging_enabled') or False
    grid_charging_enabled_by_price = STATE.get('grid_charging_enabled_by_price') or False
    SWITCH_TO_GRID_PRICE_THRESHOLD = float(retrieve_setting('SWITCH_TO_GRID_PRICE_THRESHOLD'))

    # Manual Mode Setpoint Management: used when grid assist has been manually toggled on
    if ess_net_metering_overridden and grid_charging_enabled and not grid_charging_enabled_by_price and power:
        setpoint = adjust_grid_setpoint(power, override_ess_net_mettering=True)
        logging.debug(f"Setpoint adjusted to: {setpoint}")
        return

    # Auto Mode State Change: Toggle grid charging based on price and send a single notification on state change
    if not ess_net_metering_overridden or grid_charging_enabled_by_price:
        if price <= SWITCH_TO_GRID_PRICE_THRESHOLD and not grid_charging_enabled_by_price:
            logging.info(f"Energy cost is {round(price, 3)} cents per kWh. Switching to grid energy.")
            pushover_notification(
                "Auto Grid Assist On",
                f"Energy cost is {round(price, 3)} cents per kWh. Switching to grid energy."
            )
            STATE.set('grid_charging_enabled_by_price', True)

        elif price > SWITCH_TO_GRID_PRICE_THRESHOLD and grid_charging_enabled_by_price:
            logging.info(f"Energy cost is {round(price, 3)} cents per kWh. Switching back to battery.")
            pushover_notification(
                "Auto Grid Assist Off",
                f"Energy cost is {round(price, 3)} cents per kWh. Switching back to battery."
            )
            STATE.set('grid_charging_enabled_by_price', False)
            ac_power_setpoint(watts="0.0", override_ess_net_mettering=False, silent=False)

    # Auto Mode Setpoint Management: Manage setpoints if grid charging has been enabled by price threshold targets
    if grid_charging_enabled_by_price and power:
        setpoint = adjust_grid_setpoint(power, ess_net_metering_overridden)
        logging.debug(f"Setpoint adjusted to: {setpoint}")


def publish_mqtt_trigger():
    """ Triggers the event_handler to call set_charging_schedule() function"""
    publish_message("Cerbomoticzgx/EnergyBroker/RunTrigger", payload=f"{{\"value\": {time.localtime().tm_hour}}}", retain=False)


def set_charging_schedule(
    caller=None,
    price_cap=MAX_TIBBER_BUY_PRICE,
    silent=False,
    schedule_type=None,
    slots=None,
    charge_context=None,
):
    if _grid_connection_state() is False or _ai_ess_override_on():
        return
    # Defer to the AI optimizer when it is enabled and healthy (log only on change).
    if _is_truthy(retrieve_setting('AI_POWERED_ESS_ALGORITHM'), False):
        healthy = _ai_optimizer_active_and_healthy()
        _log_ai_health_transition(healthy)
        if healthy:
            return True

    batt_soc = STATE.get('batt_soc')

    # Determine schedule type if not explicitly provided
    if schedule_type is None:
        if 50 <= batt_soc <= 100:
            schedule_type = '48h'
        else:
            schedule_type = '24h'

    # Convert forecast from Wh to kWh and subtract expected day usage
    pv_precalc = round((STATE.get('pv_projected_remaining') / 1000 - DAILY_HOME_ENERGY_CONSUMPTION), 2) or 0.0
    pv_forecast_min_consumption_forecast = pv_precalc if pv_precalc > 0 else 0.0

    if slots is not None:
        max_items = slots
    else:
        # Get maximum items to charge based on current battery SOC and solar forecast
        max_items = get_seasonally_adjusted_max_charge_slots(batt_soc, pv_forecast_min_consumption_forecast)

    # Log the schedule request details
    logging.info(
        "EnergyBroker: set up %s charging schedule request received by %s using batt_soc=%s%% and expected solar surplus of %s kWh",
        schedule_type,
        caller,
        batt_soc,
        pv_forecast_min_consumption_forecast,
    )

    should_skip, skip_message = _should_skip_night_charge(batt_soc, charge_context)
    if should_skip:
        logging.info(skip_message)
        return False

    # If no charging slots are needed, return early
    if max_items < 1:
        return False

    if schedule_type == '24h':
        new_schedule = lowest_24h_prices(price_cap=price_cap, max_items=max_items)
    elif schedule_type == '48h':
        new_schedule = lowest_48h_prices(price_cap=price_cap, max_items=max_items)
    else:
        raise ValueError("Invalid schedule type. Use '24h' or '48h'.")

    from lib.victron_integration import grid_setpoint_writer

    # Pricing can involve I/O. Recheck ownership after that call and serialize
    # only the actual hardware writes with entry into manual override.
    with grid_setpoint_writer:
        if _ai_ess_override_on() or _grid_connection_state() is False:
            return False
        clear_victron_schedules()
        for index, item in enumerate(new_schedule):
            schedule_victron_ess_charging(int(item[1]), schedule=index, day=item[0])

    for item in new_schedule:
        remove_message("Cerbomoticzgx/EnergyBroker/RunTrigger")
        if not silent:
            push_notification(int(item[1]), item[0], item[3])

    return True


def schedule_victron_ess_charging(hour, schedule=0, duration=3600, day=0):
    """
    :param schedule: integer between 0 and 4 for the five available scheduling slots
    :param hour: integer between 0 and 23
    :param duration: duration of charging in seconds (defaults to one hour)
    :param day: 0 or 1 which maps relatively to today or tomorrow
    :return: None
    """
    weekday = PythonToVictronWeekdayNumberConversion[time.localtime().tm_wday] if day == 0 else \
        PythonToVictronWeekdayNumberConversion[time.localtime(time.time() + 86400).tm_wday]

    if hour > 23:
        raise Exception("OoBError: hour must be an integer between 0 and 23")

    topic_stub = f"W/{systemId0}/settings/0/Settings/CGwacs/BatteryLife/Schedule/Charge/{schedule}/"
    soc = 100
    start = hour * 3600

    publish_message(f"{topic_stub}Duration", payload=f"{{\"value\": {duration}}}", retain=True)
    publish_message(f"{topic_stub}Soc", payload=f"{{\"value\": {soc}}}", retain=True)
    publish_message(f"{topic_stub}Start", payload=f"{{\"value\": {start}}}", retain=True)
    publish_message(f"{topic_stub}Day", payload=f"{{\"value\": {weekday}}}", retain=True)

    logging.info(f"EnergyBroker: Adding schedule entry for day:{weekday}, duration:{duration}, start: {start}")

def clear_victron_schedules():
    _clear_victron_schedules_helper()

def push_notification(hour, day, price):
    topic = f"Energy Broker Alert"
    msg = f"ESS Charge scheduled for {hour}:00 {'Today' if day == 0 else 'Tomorrow'} @ {price}"
    pushover_notification(topic, msg)

def run_daily_price_update_and_optimize():
    """Refresh Tibber pricing (so the just-published next-day prices are
    available) and immediately re-run the optimizer over the latest available
    horizon.

    Scheduled for 13:05 local time, shortly after Tibber publishes day-ahead
    prices for tomorrow."""
    retrieve_latest_tibber_pricing()
    logging.info("EnergyBroker: 13:05 pricing refresh requested; running optimizer with latest available horizon.")
    run_ai_optimizer()


PV_DAYLIGHT_START_H, PV_DAYLIGHT_END_H = 5, 22

# Live PV is valuable near-term evidence, but one transient meter sample must not
# overwrite several hours of a day forecast.  These are intentionally internal
# safety bounds rather than user tunables: they protect the control forecast from
# a common telemetry edge without increasing configuration surface.
_PV_NOWCAST_LIVE_FRESH_SECONDS = 120.0
_PV_NOWCAST_DROP_RATIO = 0.75
_PV_NOWCAST_DROP_CONFIRMATION_SECONDS = 45.0
_PV_NOWCAST_DROP_CANDIDATE_MAX_AGE_SECONDS = 20.0 * 60.0
_PV_NOWCAST_SUNSET_EARLY_MINUTES = 15
_PV_NOWCAST_CONFIRMED_DROP_WEIGHT_CAP = 0.45
_PV_NOWCAST_HORIZON_H = 1.0
_PV_NOWCAST_STAGE = "post_nowcast"
_PV_NOWCAST_PIPELINE_VERSION = "pv-nowcast-confidence-v3"
_PV_NOWCAST_ANCHOR_UNSET = object()
_PV_NOWCAST_DROP_CANDIDATE = None
_PV_NOWCAST_DROP_LOCK = threading.Lock()


def _pv_shape_by_slot(days: int = 3) -> dict:
    """Learned PV *shape*: mean realised PV power (kW) per quarter-hour-of-day
    over the last ``days`` days (DAYLIGHT slots only), keyed by ``'HH:MM'``.

    Used as relative weights to redistribute the day's PV total, and as the basis
    for the intraday "elapsed fraction" used to self-correct the magnitude
    (``_pv_intraday_remaining_kwh``). Only sun-up hours
    (``PV_DAYLIGHT_START_H..PV_DAYLIGHT_END_H``) are included so night/evening
    zeros don't dilute the curve or skew the cumulative-fraction maths. This is
    weather-robust precisely because it's a normalised shape, not an average of
    absolute generation. Returns {} when no usable history (caller falls back to
    an even spread).
    """
    import os
    import json
    from datetime import datetime as _dt, timedelta as _td

    try:
        history_dir = retrieve_setting('HISTORY_DIR') or 'data/history'
        buckets = {}
        today = _dt.now().date()
        for i in range(max(1, days)):
            d = today - _td(days=i)
            for r in _hist.read_day(d, history_dir):   # NDJSON hot + Parquet cold
                if r.get('kind') == 'settlement':
                    continue
                pv, ts = r.get('pv_w'), r.get('ts')
                if pv is None or ts is None:
                    continue
                try:
                    when = _dt.fromisoformat(ts)
                    if not (PV_DAYLIGHT_START_H <= when.hour < PV_DAYLIGHT_END_H):
                        continue   # daylight only — exclude night/evening
                    key = f"{when.hour:02d}:{(when.minute // 15) * 15:02d}"
                    buckets.setdefault(key, []).append(max(0.0, float(pv)) / 1000.0)
                except (TypeError, ValueError):
                    continue
        return {k: sum(v) / len(v) for k, v in buckets.items() if v}
    except Exception as e:
        logging.debug(f"EnergyBroker: PV shape read failed: {e}")
        return {}


def _pv_intraday_remaining_kwh(shape: dict, remaining_vrm_kwh: float, now=None) -> float:
    """Self-correct the remaining-PV magnitude from today's realised production.

    VRM anchors the forecast to a fixed daily total set overnight, so it drifts from
    reality in BOTH directions:
      * on a better-than-forecast day ``pv_projected_remaining`` (= VRM_total - actual)
        collapses toward 0 while the panels still produce strongly — starving the
        rest-of-day forecast; and
      * on a cloudier-than-forecast day VRM's total stays high, so the remaining
        forecast stays optimistic all day and the optimizer plans (and projects P/L)
        on PV that never arrives.
    Here we project today's total from the PV produced SO FAR and the share of the
    day's solar curve that should be complete by now (from the learned DAYLIGHT
    shape), then scale the remaining TOWARD that projection — damped and capped. On a
    normal day the projection ≈ VRM so nothing changes. Upward correction starts as
    soon as ``ESS_PV_INTRADAY_MIN_ELAPSED`` of the curve has passed; the downward
    correction waits until ``ESS_PV_INTRADAY_DOWN_MIN_ELAPSED`` so a brief morning
    cloud that later clears can't collapse the whole day. Returns the (adjusted)
    remaining-PV kWh for today.

    Tunables: ``ESS_PV_INTRADAY_CORRECTION`` (damp 0..1, 0 disables),
    ``ESS_PV_INTRADAY_MAX_RATIO`` (cap projected day total vs VRM),
    ``ESS_PV_INTRADAY_MIN_RATIO`` (floor projected day total vs VRM),
    ``ESS_PV_INTRADAY_MIN_ELAPSED`` (min daylight fraction before scaling up),
    ``ESS_PV_INTRADAY_DOWN_MIN_ELAPSED`` (min daylight fraction before scaling down).
    """
    try:
        damp = _get_float_setting('ESS_PV_INTRADAY_CORRECTION', 0.6)
        if damp <= 0 or not shape:
            return remaining_vrm_kwh
        max_ratio = _get_float_setting('ESS_PV_INTRADAY_MAX_RATIO', 1.6)
        min_ratio = _get_float_setting('ESS_PV_INTRADAY_MIN_RATIO', 0.25)
        min_elapsed = _get_float_setting('ESS_PV_INTRADAY_MIN_ELAPSED', 0.10)
        down_min_elapsed = _get_float_setting('ESS_PV_INTRADAY_DOWN_MIN_ELAPSED', 0.30)

        from datetime import datetime as _dt
        now = now or _dt.now().astimezone()
        if not (PV_DAYLIGHT_START_H <= now.hour < PV_DAYLIGHT_END_H):
            return remaining_vrm_kwh   # outside daylight — nothing to extrapolate

        def _f(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return 0.0

        actual = _f(STATE.get('c1_daily_yield')) + _f(STATE.get('c2_daily_yield'))
        if actual <= 0:
            return remaining_vrm_kwh

        def _slot_min(k):
            try:
                h, m = k.split(':')
                return int(h) * 60 + int(m)
            except (ValueError, AttributeError):
                return 0

        now_min = now.hour * 60 + now.minute
        total_w = sum(shape.values())
        if total_w <= 0:
            return remaining_vrm_kwh
        elapsed_w = sum(v for k, v in shape.items() if _slot_min(k) <= now_min)
        frac = elapsed_w / total_w
        if frac < max(1e-3, min_elapsed):
            return remaining_vrm_kwh   # too early in the day to extrapolate reliably

        vrm_remaining = max(0.0, remaining_vrm_kwh)
        vrm_total = actual + vrm_remaining
        projected_total = actual / frac
        if vrm_total > 0:
            projected_total = min(projected_total, max_ratio * vrm_total)  # cap over-projection
            projected_total = max(projected_total, min_ratio * vrm_total)  # floor under-projection
        projected_remaining = max(0.0, projected_total - actual)

        if projected_remaining >= vrm_remaining:
            # Out-producing VRM (clearer than forecast): scale the remaining UP, damped.
            return vrm_remaining + damp * (projected_remaining - vrm_remaining)

        # Under-producing VRM (cloudier than forecast): scale the remaining DOWN, but only
        # once enough of the solar day has elapsed to trust the extrapolation — a brief
        # morning cloud that later clears must not collapse the whole day. Damped.
        if frac < down_min_elapsed:
            return vrm_remaining
        return vrm_remaining + damp * (projected_remaining - vrm_remaining)
    except Exception as e:
        logging.debug(f"EnergyBroker: PV intraday correction failed: {e}")
        return remaining_vrm_kwh


def _build_pv_forecast_by_slot(price_slots: list, slot_duration_h: float) -> dict:
    """Build a per-slot PV generation forecast (kWh) keyed by slot start time.

    Keeps the VRM daily magnitude (today's remaining + tomorrow's full day, which
    reflect today's weather), self-corrects today's remaining UP when we're
    out-producing the VRM forecast (`_pv_intraday_remaining_kwh`), then distributes
    it across the day using the LEARNED per-slot shape from history
    (`_pv_shape_by_slot`) so e.g. shaded early-morning slots get ~0 instead of an
    even share. Falls back to an even daylight spread when there's no usable history.
    """
    from datetime import date as _date, timedelta as _td

    def _kwh(key):
        try:
            return max(0.0, float(STATE.get(key)) / 1000.0)
        except (TypeError, ValueError):
            return 0.0

    today = _date.today()
    tomorrow = today + _td(days=1)
    today_key = today.isoformat()
    tomorrow_key = tomorrow.isoformat()

    projected_today_date = str(STATE.get('pv_projected_today_date') or '')[:10]
    projected_tomorrow_date = str(STATE.get('pv_projected_tomorrow_date') or '')[:10]

    if not projected_today_date:
        # Backward compatibility for state written before forecast provenance was
        # introduced. A successful VRM refresh will date it on the next cycle.
        today_kwh = _kwh('pv_projected_remaining')
    elif projected_today_date == today_key:
        today_kwh = _kwh('pv_projected_remaining')
    elif projected_tomorrow_date == today_key:
        # At midnight, yesterday's explicitly dated "tomorrow" becomes today's
        # best forecast until the first successful new-day VRM request. Never use
        # yesterday's retained zero-remaining value for the new day.
        today_kwh = _kwh('pv_projected_tomorrow')
    else:
        today_kwh = 0.0

    if not projected_tomorrow_date:
        tomorrow_kwh = _kwh('pv_projected_tomorrow')
    elif projected_tomorrow_date == tomorrow_key:
        tomorrow_kwh = _kwh('pv_projected_tomorrow')
    else:
        tomorrow_kwh = 0.0

    # Learned daylight shape (trailing N days), used both to redistribute the day's
    # total AND to gauge how far through the solar curve we are for the intraday
    # magnitude correction below.
    shape = _pv_shape_by_slot(int(_get_float_setting('ESS_PV_SHAPE_DAYS', 3)))

    # Self-correct today's remaining UP when we're out-producing the VRM forecast
    # (tomorrow stays on VRM — no actuals yet).
    today_kwh = _pv_intraday_remaining_kwh(shape, today_kwh)

    daylight_start_h, daylight_end_h = PV_DAYLIGHT_START_H, PV_DAYLIGHT_END_H

    today_slots, tomorrow_slots = [], []
    for slot in price_slots:
        start = slot['start']
        if not (daylight_start_h <= start.hour < daylight_end_h):
            continue
        d = start.date()
        if d == today:
            today_slots.append(start)
        elif d == tomorrow:
            tomorrow_slots.append(start)

    def _distribute(total, slots):
        if total <= 0 or not slots:
            return {}
        if shape:
            weights = [shape.get(f"{s.hour:02d}:{(s.minute // 15) * 15:02d}", 0.0) for s in slots]
            wsum = sum(weights)
            if wsum > 0:
                return {s: total * w / wsum for s, w in zip(slots, weights)}
        per = total / len(slots)          # fallback: even spread
        return {s: per for s in slots}

    return {**_distribute(today_kwh, today_slots), **_distribute(tomorrow_kwh, tomorrow_slots)}


def _forecast_slots_for_optimizer(price_slots: list, slot_duration_h: float, now=None) -> list:
    """Return the same current/future horizon the optimizer will keep.

    The optimizer keeps the slot whose window contains ``now`` plus future slots.
    Forecast builders must use that same horizon, otherwise "remaining today" PV
    can be spread into already-elapsed daylight slots and then disappear when the
    optimizer drops those past slots.
    """
    if not price_slots:
        return []
    try:
        starts = [slot['start'] for slot in price_slots if slot.get('start') is not None]
    except AttributeError:
        return []
    if not starts:
        return []
    tzinfo = starts[0].tzinfo
    if now is None:
        from datetime import datetime as _dt
        now = _dt.now(tzinfo)
    keep_after = now - _td_hours(slot_duration_h)
    return [slot for slot in price_slots if slot.get('start') and slot['start'] > keep_after]


def _td_hours(hours: float):
    from datetime import timedelta as _td
    return _td(hours=max(0.0, float(hours or 0.0)))


def _latest_settled_pv_slot_kwh(slot_duration_h: float, now=None) -> float | None:
    import os
    import json
    from datetime import datetime as _dt

    try:
        now = now or _dt.now().astimezone()
        history_dir = retrieve_setting('HISTORY_DIR') or 'data/history'
        path = os.path.join(history_dir, f"ess-{now.strftime('%Y-%m-%d')}.ndjson")
        if not os.path.exists(path):
            return None
        with open(path) as fh:
            lines = fh.readlines()
        target_s = max(60.0, float(slot_duration_h or 0.25) * 3600.0)
        for line in reversed(lines):
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get('kind') != 'settlement' or row.get('incomplete'):
                continue
            try:
                pv = float(row.get('actual_pv_kwh'))
                start = _dt.fromisoformat(row.get('slot_start'))
                end = _dt.fromisoformat(row.get('slot_end'))
            except (TypeError, ValueError):
                continue
            if pv < 0:
                continue
            duration_s = max(1.0, (end - start).total_seconds())
            if not (0.75 * target_s <= duration_s <= 1.30 * target_s):
                continue
            if (now - end).total_seconds() > max(2.0 * target_s, 1800.0):
                continue
            return pv * target_s / duration_s
    except Exception as e:
        logging.debug("EnergyBroker: PV nowcast recent settlement read failed: %s", e)
    return None


def _pv_nowcast_near_sunset(now) -> bool:
    """Whether a fresh zero is credible immediately because daylight is ending.

    Domoticz publishes the day's local sunset time.  Use it when available and
    allow a small lead-in because the array can fall to zero shortly before the
    astronomical sunset due to local shading.  The learned PV window is only a
    conservative fallback for startup/error cases where that topic is absent.
    """
    try:
        now_minutes = int(now.hour) * 60 + int(now.minute)
    except (AttributeError, TypeError, ValueError):
        return False

    sunset_minutes = None
    try:
        text = str(STATE.get('sun_set') or '').strip()
        hours, minutes = text.split(':', 1)
        sunset_minutes = int(hours) * 60 + int(minutes[:2])
        if not 0 <= sunset_minutes < 24 * 60:
            sunset_minutes = None
    except (AttributeError, TypeError, ValueError):
        sunset_minutes = None

    if sunset_minutes is not None:
        return now_minutes >= max(0, sunset_minutes - _PV_NOWCAST_SUNSET_EARLY_MINUTES)
    return now.hour >= max(PV_DAYLIGHT_START_H, PV_DAYLIGHT_END_H - 1)


def _clear_pv_nowcast_drop_candidate() -> bool:
    """Forget a provisional daytime PV-drop observation.

    This is deliberately process-local.  A restart should require fresh evidence
    before lowering PV, which is safer than inheriting an unverified low reading.
    """
    global _PV_NOWCAST_DROP_CANDIDATE
    with _PV_NOWCAST_DROP_LOCK:
        had_candidate = _PV_NOWCAST_DROP_CANDIDATE is not None
        _PV_NOWCAST_DROP_CANDIDATE = None
    return had_candidate


def _pv_nowcast_drop_confidence(
    *,
    now,
    updated_at: float,
    live_slot_kwh: float,
    recent_slot_kwh: float,
    drop_ratio: float,
) -> dict:
    """Return the confidence state for a daylight live-PV drop.

    A candidate is confirmed only after two distinct fresh telemetry updates
    spanning a short interval.  Repeated optimizer calls looking at the same MQTT
    measurement therefore cannot turn one bad sample into an active forecast
    correction.  The state stays local to this process so a service restart is
    conservatively a fresh observation.
    """
    global _PV_NOWCAST_DROP_CANDIDATE

    try:
        now_ts = float(now.timestamp())
    except (AttributeError, TypeError, ValueError):
        now_ts = time.time()
    date_key = getattr(now, 'date', lambda: None)()

    with _PV_NOWCAST_DROP_LOCK:
        candidate = _PV_NOWCAST_DROP_CANDIDATE
        if candidate is not None:
            # Age the provisional evidence from the *source telemetry timestamp*,
            # not from the most recent optimizer read.  The optimizer may inspect
            # exactly the same retained MQTT value many times; refreshing an
            # observation's wall-clock "seen" time would let one bad zero survive
            # indefinitely and eventually be paired with an unrelated later drop.
            stale = (
                now_ts - float(candidate.get('last_update_at', now_ts))
                > _PV_NOWCAST_DROP_CANDIDATE_MAX_AGE_SECONDS
            )
            if stale or candidate.get('date') != date_key:
                candidate = None

        if candidate is None:
            candidate = {
                'date': date_key,
                'first_update_at': updated_at,
                'last_update_at': updated_at,
                'samples': 1,
            }
        else:
            previous_update = float(candidate.get('last_update_at', updated_at))
            if updated_at > previous_update + 1e-6:
                candidate['samples'] = int(candidate.get('samples', 1)) + 1
                candidate['last_update_at'] = updated_at

        candidate['live_slot_kwh'] = live_slot_kwh
        candidate['recent_slot_kwh'] = recent_slot_kwh
        candidate['drop_ratio'] = drop_ratio
        _PV_NOWCAST_DROP_CANDIDATE = candidate

        samples = int(candidate.get('samples', 1))
        elapsed = max(
            0.0,
            float(candidate.get('last_update_at', updated_at))
            - float(candidate.get('first_update_at', updated_at)),
        )
        confirmed = samples >= 2 and elapsed >= _PV_NOWCAST_DROP_CONFIRMATION_SECONDS
        return {
            'state': 'confirmed' if confirmed else 'pending',
            'confirmed': confirmed,
            'samples': samples,
            'first_observed_at': float(candidate.get('first_update_at', updated_at)),
            'evidence': (
                'two_distinct_live_drop_samples'
                if confirmed else 'single_live_drop_sample'
            ),
        }


def _pv_nowcast_anchor_kwh(slot_duration_h: float, now=None) -> dict | None:
    """Choose a confidence-qualified per-slot PV anchor from live and settled PV.

    A fresh live value normally complements the latest settled slot.  A sharp
    daylight drop is provisional until a second, distinct telemetry update
    confirms it; only then can it lower the near-term forecast, and the later
    blend bounds its effect.  A fresh zero at/near sunset remains immediate valid
    evidence so the system does not project stale solar after dark.
    """
    if now is None:
        from datetime import datetime as _dt
        now = _dt.now().astimezone()

    try:
        slot_h = max(0.01, float(slot_duration_h or 0.25))
    except (TypeError, ValueError):
        slot_h = 0.25

    recent = _latest_settled_pv_slot_kwh(slot_h, now=now)
    live = updated_at = None
    try:
        updated_at = float(STATE.get('pv_power_updated_at'))
        reference_ts = (now.timestamp() if now is not None else time.time())
        fresh = 0.0 <= reference_ts - updated_at <= _PV_NOWCAST_LIVE_FRESH_SECONDS
        pv_available = (
            STATE.has('pv_power') if hasattr(STATE, 'has')
            else STATE.get('pv_power') is not None
        )
        if fresh and pv_available:
            live = max(0.0, float(STATE.get('pv_power'))) / 1000.0 * slot_h
    except (AttributeError, TypeError, ValueError):
        live = updated_at = None

    if recent is None and live is None:
        return None

    drop_ratio = 1.0
    drop_state = 'none'
    drop_confirmed = False
    drop_evidence = 'stable_live_recent'
    drop_samples = 0
    drop_observed_at = None
    downward_weight_cap = 1.0
    source = 'live' if live is not None else 'recent'

    sunset_evidence = live is not None and live <= 0.03 and _pv_nowcast_near_sunset(now)
    if sunset_evidence:
        # A zero around sunset is intrinsically different from a midday zero:
        # response must be immediate, including when the last settlement has not
        # been written yet.
        if recent is not None and recent > 0.05:
            drop_ratio = max(0.0, min(1.5, live / recent))
        _clear_pv_nowcast_drop_candidate()
        return {
            'slot_kwh': float(live),
            'source': 'live_drop_sunset' if recent is not None else 'live_sunset',
            'drop_ratio': float(drop_ratio),
            'live_slot_kwh': live,
            'recent_slot_kwh': recent,
            'drop_state': 'sunset',
            'drop_confirmed': True,
            'drop_evidence': 'fresh_live_zero_near_sunset',
            'drop_samples': 1,
            'drop_observed_at': updated_at,
            'downward_weight_cap': 1.0,
        }

    if recent is not None and live is not None and recent > 0.05:
        drop_ratio = max(0.0, min(1.5, live / recent))
        if drop_ratio < _PV_NOWCAST_DROP_RATIO:
            confidence = _pv_nowcast_drop_confidence(
                now=now,
                updated_at=updated_at,
                live_slot_kwh=live,
                recent_slot_kwh=recent,
                drop_ratio=drop_ratio,
            )
            drop_state = confidence['state']
            drop_confirmed = bool(confidence['confirmed'])
            drop_evidence = confidence['evidence']
            drop_samples = int(confidence['samples'])
            drop_observed_at = confidence['first_observed_at']
            if drop_confirmed:
                anchor = live
                source = 'live_drop_confirmed'
                # A real midday loss must be allowed to inform the plan, but one
                # short disruption should not erase the rest of the solar day.
                downward_weight_cap = _PV_NOWCAST_CONFIRMED_DROP_WEIGHT_CAP
            else:
                # Keep the credible settled production as the anchor while the
                # low live reading awaits confirmation.  This prevents a one-off
                # 0 W MQTT sample from triggering PRECHARGE_FOR_PEAK.
                anchor = max(live, recent)
                source = 'live_drop_pending'
        else:
            recovered = _clear_pv_nowcast_drop_candidate()
            anchor = max(live, recent)
            source = 'live_recent'
            if recovered:
                drop_state = 'recovered'
                drop_evidence = 'healthy_live_recovery'
    else:
        anchor = live if live is not None else recent
        if live is not None and live > 0.03:
            recovered = _clear_pv_nowcast_drop_candidate()
            if recovered:
                drop_state = 'recovered'
                drop_evidence = 'healthy_live_recovery'

    if anchor is None or (anchor <= 0.03 and not drop_confirmed):
        return None
    return {
        'slot_kwh': float(anchor),
        'source': source,
        'drop_ratio': float(drop_ratio),
        'live_slot_kwh': live,
        'recent_slot_kwh': recent,
        'drop_state': drop_state,
        'drop_confirmed': drop_confirmed,
        'drop_evidence': drop_evidence,
        'drop_samples': drop_samples,
        'drop_observed_at': drop_observed_at,
        'downward_weight_cap': downward_weight_cap,
    }


def _apply_pv_nowcast(pv_forecast: dict, forecast_slots: list, weather_context: dict | None,
                      slot_duration_h: float, now=None, *, anchor=_PV_NOWCAST_ANCHOR_UNSET) -> dict:
    """Blend live/recent PV evidence into the near-term PV forecast.

    The baseline forecast still owns the full-day shape. This overlay nudges current-day
    near-term slots toward live evidence — raising them when live production and GTI imply
    the baseline is too low, and lowering them when that evidence implies it's too high —
    and is limited to the current hour. Lowering requires real evidence (a GTI ratio derived
    from data, or a confirmed live production drop) so a missing-GTI gap never zeroes a slot.

    ``anchor`` allows the caller to apply the same already-qualified live evidence
    to parallel baseline and weather-shadow forecast maps.  It avoids observing the
    same MQTT sample twice and keeps forecast-validation comparisons apples-to-apples.
    """
    if not pv_forecast or not forecast_slots:
        return pv_forecast

    starts = [slot.get('start') for slot in forecast_slots if slot.get('start') is not None]
    if not starts:
        return pv_forecast

    from datetime import datetime as _dt, timedelta as _td
    now = now or _dt.now(starts[0].tzinfo)
    weather_context = weather_context if isinstance(weather_context, dict) else {}
    slot_context = weather_context.setdefault("slots", {})
    summary = weather_context.setdefault("summary", {})
    if anchor is _PV_NOWCAST_ANCHOR_UNSET:
        anchor = _pv_nowcast_anchor_kwh(slot_duration_h, now=now)
    if not anchor:
        summary.update({
            "pv_nowcast_applied": False,
            "pv_nowcast_decision": "no_fresh_anchor",
            "pv_nowcast_source": None,
            "pv_nowcast_delta_kwh": 0.0,
            "pv_nowcast_slots": 0,
            "pv_forecast_stage": _PV_NOWCAST_STAGE,
            "pv_nowcast_pipeline_version": _PV_NOWCAST_PIPELINE_VERSION,
        })
        return pv_forecast

    def _gti(start):
        try:
            row = slot_context.get(start.isoformat()) or {}
            return float(row.get("gti_forecast_wm2") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    anchor_gti = next((_gti(s) for s in starts if _gti(s) > 0), 0.0)
    today = now.date()
    out = dict(pv_forecast)
    delta = 0.0
    adjusted_slots = 0
    try:
        drop_ratio = float(anchor.get("drop_ratio", 1.0))
    except (TypeError, ValueError):
        drop_ratio = 1.0
    source = str(anchor.get("source") or "")
    drop_state = str(anchor.get("drop_state") or "none")
    pending_drop = drop_state == "pending" or source == "live_drop_pending"
    # ``live_drop`` remains recognised for compatibility with prior saved/test
    # anchors, but new production anchors use the explicit states below.
    drop_confirmed = bool(anchor.get("drop_confirmed")) or source in {
        "live_drop", "live_drop_confirmed", "live_drop_sunset", "live_sunset",
    }
    try:
        downward_weight_cap = min(
            1.0, max(0.0, float(anchor.get("downward_weight_cap", 1.0))))
    except (TypeError, ValueError):
        downward_weight_cap = 1.0
    raised_slots = lowered_slots = 0

    for start in starts:
        # A provisional daylight drop is evidence about neither a downward nor
        # an upward revision yet. Its retained settled anchor exists only for
        # audit; using it to raise a lower baseline would make
        # ``pending_drop_baseline_preserved`` an untrue safety claim.
        if pending_drop:
            continue
        if start.date() != today:
            continue
        # The optimiser intentionally retains the slot that just ended so it
        # can safely derive the current command.  It is historical at this
        # point, however, and a live nowcast must not revise it.  Omitting it
        # keeps the bounded current-hour overlay to four quarter-hour slots.
        if start + _td(hours=slot_duration_h) <= now:
            continue
        hours_ahead = max(0.0, (start - now).total_seconds() / 3600.0)
        # A point-in-time production measurement is meaningful for immediate
        # dispatch, not a prediction of four hours of cloud cover.  Restrict
        # every live-nowcast adjustment — uplift and drop alike — to the
        # current hour.  The weather/learned forecast remains responsible for
        # the rest of the day, preventing one high sample from adding many kWh
        # of speculative export revenue and then disappearing next cycle.
        if hours_ahead >= _PV_NOWCAST_HORIZON_H:
            continue
        weight = 0.90 - 0.30 * (hours_ahead / _PV_NOWCAST_HORIZON_H)
        if (drop_confirmed and drop_ratio < _PV_NOWCAST_DROP_RATIO
                and float(anchor.get("slot_kwh", 0.0)) > 0.0):
            weight *= max(0.25, drop_ratio)
        if weight <= 0:
            continue

        gti = _gti(start)
        have_gti = anchor_gti > 0 and gti > 0
        if have_gti:
            gti_ratio = max(0.0, min(1.15, gti / anchor_gti))
        elif hours_ahead <= 1.0:
            gti_ratio = 1.0
        else:
            gti_ratio = 0.0

        nowcast = float(anchor["slot_kwh"]) * gti_ratio
        base = max(0.0, float(pv_forecast.get(start, 0.0) or 0.0))
        raising = nowcast > base + 0.01
        # A daylight live drop needs two independent fresh telemetry samples.  Until
        # then it is deliberately unable to lower the forecast even when weather
        # GTI happens to be present.  This avoids treating a one-off meter zero as
        # a four-hour cloud/outage forecast.
        lowering = (
            not pending_drop
            and nowcast < base - 0.01
            and (have_gti or drop_confirmed)
        )
        if not (raising or lowering):
            continue
        if lowering and drop_confirmed:
            weight = min(weight, downward_weight_cap)
        adjusted = base * (1.0 - weight) + nowcast * weight
        out[start] = adjusted
        delta += adjusted - base
        adjusted_slots += 1
        if adjusted > base:
            raised_slots += 1
        elif adjusted < base:
            lowered_slots += 1
        row = slot_context.setdefault(start.isoformat(), {})
        row["pv_nowcast_kwh"] = round(adjusted, 4)
        row["pv_nowcast_weight"] = round(weight, 3)

    if pending_drop:
        decision = "pending_drop_baseline_preserved"
    elif drop_state == "sunset":
        decision = "sunset_drop_applied" if adjusted_slots else "sunset_drop_no_material_change"
    elif drop_confirmed:
        decision = "confirmed_drop_bounded" if adjusted_slots else "confirmed_drop_no_material_change"
    else:
        decision = "live_anchor_applied" if adjusted_slots else "live_anchor_no_material_change"

    summary.update({
        "pv_nowcast_applied": adjusted_slots > 0,
        "pv_nowcast_source": source or None,
        "pv_nowcast_decision": decision,
        "pv_nowcast_anchor_kwh": round(float(anchor["slot_kwh"]), 3),
        "pv_nowcast_live_slot_kwh": (
            round(float(anchor["live_slot_kwh"]), 3)
            if anchor.get("live_slot_kwh") is not None else None
        ),
        "pv_nowcast_recent_slot_kwh": (
            round(float(anchor["recent_slot_kwh"]), 3)
            if anchor.get("recent_slot_kwh") is not None else None
        ),
        "pv_nowcast_drop_ratio": round(drop_ratio, 3),
        "pv_nowcast_drop_state": drop_state,
        "pv_nowcast_drop_confirmed": drop_confirmed,
        "pv_nowcast_drop_evidence": anchor.get("drop_evidence"),
        "pv_nowcast_drop_samples": int(anchor.get("drop_samples") or 0),
        "pv_nowcast_drop_observed_at": anchor.get("drop_observed_at"),
        "pv_nowcast_downward_weight_cap": round(downward_weight_cap, 3),
        "pv_nowcast_delta_kwh": round(delta, 3),
        "pv_nowcast_slots": adjusted_slots,
        "pv_nowcast_raised_slots": raised_slots,
        "pv_nowcast_lowered_slots": lowered_slots,
        "pv_forecast_stage": _PV_NOWCAST_STAGE,
        "pv_nowcast_pipeline_version": _PV_NOWCAST_PIPELINE_VERSION,
    })
    weather_context["pv_nowcast_anchor"] = dict(anchor)
    if adjusted_slots:
        weather_context["pv_nowcast_forecast"] = out
        weather_context["pv_forecast"] = out
    for start in starts:
        row = slot_context.setdefault(start.isoformat(), {})
        row["final_pv_forecast_kwh"] = round(
            max(0.0, float(out.get(start, 0.0) or 0.0)), 4)
    return out


def _apply_matched_pv_nowcast(
    baseline_pv_forecast: dict,
    forecast_slots: list,
    weather_context: dict | None,
    slot_duration_h: float,
    now=None,
) -> dict:
    """Apply one qualified PV-nowcast observation to both forecast variants.

    Weather validation must not compare a post-nowcast live forecast with a raw
    weather shadow.  That would confound weather skill with a volatile meter
    adjustment.  When weather data is available, derive one anchor exactly once
    and run both baseline and weather-shadow maps through the same post-nowcast
    stage.  The selected live branch stays governed solely by ``PV_WEATHER_APPLY``.

    This function deliberately does no optimisation and never changes an apply
    gate.  It only annotates the existing weather context so the slot settlement
    can later make an apples-to-apples validation comparison.
    """
    if not isinstance(weather_context, dict) or not weather_context.get("available"):
        # Preserve the long-standing unavailable-weather path (including its
        # test/mocking surface) exactly.
        if now is None:
            return _apply_pv_nowcast(
                baseline_pv_forecast,
                forecast_slots,
                weather_context,
                slot_duration_h,
            )
        return _apply_pv_nowcast(
            baseline_pv_forecast,
            forecast_slots,
            weather_context,
            slot_duration_h,
            now=now,
        )

    import copy
    from datetime import datetime as _dt

    baseline = dict(baseline_pv_forecast or {})
    weather_shadow = dict(weather_context.get("pv_shadow_forecast") or baseline)
    starts = [slot.get("start") for slot in forecast_slots if slot.get("start") is not None]
    if now is None and starts:
        now = _dt.now(starts[0].tzinfo)

    # A single live/settled observation is a shared input, not one observation
    # per branch.  In particular, a pending-drop candidate must not gain a
    # second sample merely because two forecast variants are evaluated.
    shared_anchor = _pv_nowcast_anchor_kwh(slot_duration_h, now=now)

    source_slots = weather_context.get("slots") or {}
    source_summary = weather_context.get("summary") or {}
    baseline_context = {
        "available": True,
        "slots": copy.deepcopy(source_slots),
        "summary": dict(source_summary),
    }
    shadow_context = {
        "available": True,
        "slots": copy.deepcopy(source_slots),
        "summary": dict(source_summary),
    }
    final_baseline = _apply_pv_nowcast(
        baseline,
        forecast_slots,
        baseline_context,
        slot_duration_h,
        now=now,
        anchor=shared_anchor,
    )
    final_shadow = _apply_pv_nowcast(
        weather_shadow,
        forecast_slots,
        shadow_context,
        slot_duration_h,
        now=now,
        anchor=shared_anchor,
    )

    use_weather_shadow = bool(source_summary.get("pv_apply"))
    selected = final_shadow if use_weather_shadow else final_baseline
    selected_context = shadow_context if use_weather_shadow else baseline_context

    # Keep the weather-derived raw fields and attach the two fair final values
    # onto the original context.  Do not replace it with a cloned context: the
    # rest of the result payload relies on its original weather metadata.
    weather_slots = weather_context.setdefault("slots", {})
    for start in starts:
        row = weather_slots.setdefault(start.isoformat(), {})
        row["final_baseline_pv_forecast_kwh"] = round(
            max(0.0, float(final_baseline.get(start, 0.0) or 0.0)), 4)
        row["final_weather_pv_shadow_kwh"] = round(
            max(0.0, float(final_shadow.get(start, 0.0) or 0.0)), 4)
        row["final_pv_forecast_kwh"] = round(
            max(0.0, float(selected.get(start, 0.0) or 0.0)), 4)

    summary = weather_context.setdefault("summary", {})
    summary.update(selected_context.get("summary") or {})
    summary["pv_nowcast_selected_branch"] = (
        "weather_shadow" if use_weather_shadow else "baseline")
    weather_context["final_baseline_pv_forecast"] = final_baseline
    weather_context["final_weather_pv_shadow_forecast"] = final_shadow
    weather_context["pv_forecast"] = selected
    weather_context["pv_nowcast_anchor"] = (
        dict(shared_anchor) if isinstance(shared_anchor, dict) else None)
    if selected_context.get("pv_nowcast_forecast"):
        weather_context["pv_nowcast_forecast"] = selected
    return selected


def _set_grid_assist(enabled: bool) -> None:
    """Track AI grid-assist ("retain") mode in global state.

    We deliberately do NOT publish the legacy ``grid_charging_enabled`` topic
    here: that topic's event handler zeroes the AC setpoint (clobbering the AI's
    export/charge setpoint) and is also tied to Tesla grid-charging logic. The
    setpoint matching for retain mode is instead handled directly via
    ``manage_grid_usage_based_on_current_price`` / ``adjust_grid_setpoint`` while
    ``ai_grid_assist`` is on. Idempotent — logs only on change."""
    desired = "on" if enabled else "off"
    if STATE.get('ai_grid_assist') == desired:
        return

    STATE.set('ai_grid_assist', desired)
    logging.info(f"AI_ESS: Grid-assist (retain) mode {'ENABLED' if enabled else 'disabled'}.")


_SELL_STATE_PATH = '/dev/shm/cerbo_ai_sell_state.json'


def _manual_grid_charge_on() -> bool:
    """Manual override toggle (legacy ``grid_charging_enabled`` topic).

    When on, force RETAIN: hold the battery and let the grid cover ALL house loads
    — including a full-power EV charge — instead of draining the pack. This
    overrides the AI plan; toggling it off hands control back to the optimizer.
    Dual-purpose by design: it is both a "charge the car from the grid now"
    button and a "retain the battery" hold.
    """
    return _is_truthy(STATE.get('grid_charging_enabled'), False)


def _ai_ess_override_on() -> bool:
    """Return whether runtime ESS *control* is disabled by the dashboard.

    Override deliberately does not disable sensing, planning, settlement, history,
    or dashboard publication. It removes only hardware-write authority.
    """
    return (_is_truthy(STATE.get('ai_ess_override_enabled'), False)
            or _is_truthy(STATE.get('manual_grid_setpoint_active'), False))


def _grid_connection_state():
    """Return ``True``/``False`` for an explicit Victron grid state, else ``None``.

    Missing startup telemetry must not be interpreted as a grid failure. Only an
    explicit false/zero value from ``Ac/ActiveIn/Connected`` removes optimizer
    write authority. This keeps the winter reserve as a grid-connected emergency
    buffer while allowing Victron to use it when the grid is actually unavailable.
    """
    has_state = STATE.has('ac_in_connected') if hasattr(STATE, 'has') else (
        STATE.get('ac_in_connected') is not None
    )
    if not has_state:
        return None
    value = STATE.get('ac_in_connected')
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    normalized = str(value or '').strip().lower()
    if normalized in {'1', 'true', 'yes', 'on', 'connected'}:
        return True
    if normalized in {'0', 'false', 'no', 'off', 'disconnected'}:
        return False
    return None


def _grid_offline_pass_through(result, current_soc):
    """Replace a grid-dependent plan with an observational outage trajectory.

    The seasonal reserve is a grid-connected planning guardrail. During an
    explicit outage Victron owns the islanded system and may discharge the
    battery below that reserve to keep the house powered. Publishing the
    optimizer's original BUY/SELL/RETAIN rows in that state would be misleading
    even when writes are suppressed, so model only passive PV/load battery flow
    and never advertise a grid action or Victron charge slot.
    """
    passive = dict(result or {})
    schedule = []
    try:
        soc = min(100.0, max(0.0, float(current_soc)))
    except (TypeError, ValueError):
        soc = 0.0
    capacity_kwh = max(0.001, _get_float_setting('BATTERY_CAPACITY_KWH', 42.0))
    charge_efficiency = max(
        0.01, min(1.0, _get_float_setting('AC_DC_CHARGE_EFFICIENCY', 0.96)))
    discharge_efficiency = max(
        0.01, min(1.0, _get_float_setting('AC_DC_DISCHARGE_EFFICIENCY', 0.96)))

    for original in (passive.get('schedule') or []):
        step = dict(original)
        try:
            load_kwh = max(0.0, float(step.get('load') or 0.0))
        except (TypeError, ValueError):
            load_kwh = 0.0
        try:
            pv_kwh = max(0.0, float(step.get('pv') or 0.0))
        except (TypeError, ValueError):
            pv_kwh = 0.0

        start_soc = soc
        unserved_kwh = 0.0
        if pv_kwh >= load_kwh:
            stored_kwh = (pv_kwh - load_kwh) * charge_efficiency
            soc = min(100.0, soc + stored_kwh / capacity_kwh * 100.0)
        else:
            required_dc_kwh = (load_kwh - pv_kwh) / discharge_efficiency
            available_dc_kwh = soc / 100.0 * capacity_kwh
            supplied_dc_kwh = min(required_dc_kwh, available_dc_kwh)
            soc = max(0.0, soc - supplied_dc_kwh / capacity_kwh * 100.0)
            unserved_kwh = max(
                0.0,
                (required_dc_kwh - supplied_dc_kwh) * discharge_efficiency,
            )

        step.update({
            'action': (
                'buy' if soc > start_soc + 1e-6
                else 'self_supply' if soc < start_soc - 1e-6
                else 'hold'
            ),
            'control_action': 'IDLE',
            'soc_start': round(start_soc, 4),
            'soc_end': round(soc, 4),
            'grid_energy': 0.0,
            'strategy': 'grid_offline_pass_through',
            'protected_soc': 0.0,
            'reason_code': 'GRID_OFFLINE_PASS_THROUGH',
            'reason': (
                'Grid unavailable — Victron may use the emergency reserve to '
                'support the house; optimizer control is suspended'
            ),
        })
        if unserved_kwh > 1e-6:
            step['forecast_unserved_load_kwh'] = round(unserved_kwh, 4)
        schedule.append(step)

    passive.update({
        'schedule': schedule,
        'victron_slots': [],
        'strategy': 'grid_offline_pass_through',
        'setpoint': 0.0,
        'mode': 'passive',
        'control_action': 'IDLE',
        'grid_assist': False,
        'limit_feed_in': False,
        'reason_code': 'GRID_OFFLINE_PASS_THROUGH',
        'reason': (
            'Grid unavailable — optimizer control is suspended; Victron may '
            'use the emergency reserve to support the house'
        ),
        'controller_authority': 'grid_offline',
        'control_suppressed': True,
    })
    if passive.get('adaptive_policy'):
        passive['adaptive_policy'] = {
            **passive['adaptive_policy'],
            'suspended': True,
            'suspension_reason': 'grid_offline',
        }
    if passive.get('winter_policy'):
        configured_reserve = passive['winter_policy'].get('protected_soc_percent')
        passive['winter_policy'] = {
            **passive['winter_policy'],
            'grid_connected_backup_reserve_percent': configured_reserve,
            'protected_soc_percent': 0.0,
            'suspended': True,
            'suspension_reason': 'grid_offline',
        }
    return passive


def _apply_sell_hysteresis(result):
    """Damp SELL flapping between 15-minute re-plans (minimum dwell + price band).

    The optimizer rebuilds from scratch each cycle, so on a flat price curve it can
    flip SELL<->HOLD on sub-cent noise. This guard only ever *suppresses entering*
    SELL — it never forces or prolongs a discharge — so it is safe for the battery:
    if a SELL is planned but we stopped (or weren't) selling within
    ``ESS_SELL_MIN_DWELL_MIN`` and the price hasn't risen by ``ESS_SELL_HYSTERESIS_EUR``
    since, we hold (RETAIN) instead. Exiting SELL is always allowed immediately.
    """
    import os
    import json
    try:
        want_sell = (result.get('control_action') or '') == 'SELL'
        dwell_min = _get_float_setting('ESS_SELL_MIN_DWELL_MIN', 20.0)
        hyst = _get_float_setting('ESS_SELL_HYSTERESIS_EUR', 0.03)
        price = float(result.get('current_sell_price') if result.get('current_sell_price') is not None
                      else result.get('current_price') or 0.0)
        now = time.time()

        state = {}
        try:
            with open(_SELL_STATE_PATH) as fh:
                state = json.load(fh)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            state = {}
        was_sell = bool(state.get('sell_on'))
        last_ts = float(state.get('ts') or 0.0)
        last_price = state.get('price')

        if want_sell and not was_sell:
            mins = (now - last_ts) / 60.0 if last_ts else 1e9
            moved = abs(price - float(last_price)) if last_price is not None else 1e9
            if mins < dwell_min and moved < hyst:
                # Suppress: turn the planned SELL into a hold. Leave the persisted
                # state untouched (we remain "not selling").
                result['control_action'] = 'RETAIN'
                result['grid_assist'] = True
                result['mode'] = 'hold'
                result['setpoint'] = 0.0
                result['reason_code'] = 'SELL_DAMPED_HYSTERESIS'
                result['reason'] = (
                    f"Holding — sell suppressed by hysteresis (price moved "
                    f"€{moved:.3f} < €{hyst:.3f} and only {mins:.0f} < {dwell_min:.0f} min "
                    f"since last sell)"
                )
                logging.info(
                    "AI_ESS: SELL suppressed by hysteresis (Δ€%.3f<%.3f, %.0f<%.0f min).",
                    moved, hyst, mins, dwell_min,
                )
                return result

        # Record a genuine sell<->not-sell transition (with the price/time it
        # happened) so the next cycle can measure dwell + price movement.
        new_sell = (result.get('control_action') or '') == 'SELL'
        if new_sell != was_sell:
            tmp = _SELL_STATE_PATH + '.tmp'
            with open(tmp, 'w') as fh:
                json.dump({'sell_on': new_sell, 'ts': now, 'price': price}, fh)
            os.replace(tmp, _SELL_STATE_PATH)
    except Exception as e:
        logging.warning(f"AI_ESS: sell-hysteresis check failed: {e}")
    return result


def _apply_low_soc_retain_before_cheaper_buy(result, batt_soc):
    """At the configured reserve floor, hold instead of IDLE when a cheaper BUY is planned.

    Victron/BMS may protect an empty pack by importing even though the optimizer's
    IDLE model is neutral. If the next scheduled grid-charge window is cheaper
    than the current slot, make the current command explicit RETAIN so grid-assist
    covers only the PV deficit and defers battery charging to the cheaper BUY.
    """
    if (result.get('control_action') or '') != 'IDLE':
        return result

    try:
        reserve = float(current_min_soc_reserve())
        soc = float(batt_soc)
    except (TypeError, ValueError):
        return result
    if soc > reserve + 1e-6:
        return result

    schedule = result.get('schedule') or []
    next_buy = next(
        (s for s in schedule[1:] if (s.get('control_action') or '') == 'BUY'),
        None,
    )
    if not next_buy:
        return result

    def _price(row, fallback=None):
        try:
            return float(row.get('price'))
        except (AttributeError, TypeError, ValueError):
            return fallback

    current_price = _price(result, _price(schedule[0], None) if schedule else None)
    next_buy_price = _price(next_buy)
    if current_price is None or next_buy_price is None or current_price <= next_buy_price + 1e-6:
        return result

    result['control_action'] = 'RETAIN'
    result['grid_assist'] = True
    result['mode'] = 'hold'
    result['setpoint'] = 0.0
    result['reason_code'] = 'LOW_SOC_DEFER_CHEAPER_BUY'
    result['reason'] = (
        f"At reserve floor ({reserve:.0f}%); holding battery now at €{current_price:.3f}/kWh "
        f"and deferring grid charge to cheaper planned BUY (€{next_buy_price:.3f}/kWh)"
    )
    logging.info(
        "AI_ESS: Low-SoC IDLE converted to RETAIN; current €%.3f > next BUY €%.3f at reserve %.1f%%.",
        current_price, next_buy_price, reserve,
    )
    return result


def _winter_safe_retain_result(prices, slot_duration_h):
    """Return an observable, neutral fallback when Winter Mode cannot plan.

    A mode-changing restart can leave retained summer export setpoints and charge
    slots on the Victron bus.  Returning a normal broker result keeps the shared
    application path running so it clears those slots, applies the winter hardware
    reserve, and retains the battery instead of silently leaving stale summer
    control active.
    """
    current_price = 0.0
    now = _dt.now(AMSTERDAM)
    current_sell = None
    for point in prices or []:
        try:
            start = _coerce_datetime(point['start'])
            if not start.timestamp() <= now.timestamp() < start.timestamp() + slot_duration_h * 3600:
                continue
            current_price = float(point['total'])
            current_sell = export_rate(start, current_price, exchange_price(point),
                _get_float_setting('ESS_EXPORT_PRICE_FACTOR', 1.0),
                _get_float_setting('ESS_EXPORT_FEE', 0.0248))
            break
        except (KeyError, TypeError, ValueError):
            continue
    return {
        'schedule': [],
        'victron_slots': [],
        'optimizer_guardrails': _optimizer_guardrails_snapshot(),
        'winter_policy': {
            'mode': 'winter',
            'selected_candidate': 'self_sufficiency',
            'next_replenishment_time': None,
            'forecast_house_energy_required_kwh': None,
            'uncertainty_allowance_kwh': None,
            'protected_soc_percent': current_min_soc_reserve(),
            'protected_energy_kwh': None,
            'exceptional_spread_eur_per_kwh': None,
            'expected_incremental_benefit_eur': 0.0,
            'reason_code': 'WINTER_OPTIMIZER_FAILED_SAFE_RETAIN',
            'reason': 'Winter optimizer could not produce a feasible plan',
            'warning': 'optimizer_failed_safe_retain',
            'active_charge_windows': 0,
        },
        'optimizer_mode': 'winter',
        'setpoint': 0.0,
        'mode': 'hold',
        'control_action': 'RETAIN',
        'reason': 'Winter optimizer unavailable; safely retaining the battery',
        'reason_code': 'WINTER_OPTIMIZER_FAILED_SAFE_RETAIN',
        'grid_assist': True,
        'pv_surplus': False,
        'current_price': current_price,
        'current_sell_price': current_sell,
        'limit_feed_in': feed_in_limit(now, current_price, current_sell),
        'slot_duration_h': slot_duration_h,
    }


def _filter_victron_slots_for_grid_charge_cap(victron_slots, batt_soc, now=None):
    """Apply ESS_MAX_GRID_CHARGE_SOC to Victron forced charge windows.

    The optimizer already avoids planning grid-sourced charging above this cap.
    This publication-side guard is defensive and handles live drift: if the pack
    has reached the cap while a charge window is active, the active window is not
    re-published after the normal clear-all-schedules step. Future windows remain,
    since an intervening SELL/self-supply period may lower SoC before they start.
    """
    cap = max(0.0, min(100.0, _get_float_setting('ESS_MAX_GRID_CHARGE_SOC', 100.0)))
    if not victron_slots:
        return []

    try:
        soc = float(batt_soc)
    except (TypeError, ValueError):
        soc = None

    if now is None:
        from datetime import datetime as _dt
        first_start = next((s.get('start') for s in victron_slots if s.get('start') is not None), None)
        tzinfo = getattr(first_start, 'tzinfo', None)
        now = _dt.now(tzinfo)

    def _active(slot):
        from datetime import timedelta as _td
        start = slot.get('start')
        if start is None:
            return False
        try:
            end = start + _td(seconds=float(slot.get('duration') or 0))
        except Exception:
            return False
        try:
            return start <= now < end
        except TypeError:
            try:
                start_naive = start.replace(tzinfo=None)
                now_naive = now.replace(tzinfo=None)
                end_naive = end.replace(tzinfo=None)
                return start_naive <= now_naive < end_naive
            except Exception:
                return False

    filtered = []
    removed_active = 0
    for slot in victron_slots:
        if cap < 100.0 and soc is not None and soc >= cap - 1e-6 and _active(slot):
            removed_active += 1
            continue
        capped = dict(slot)
        if cap < 100.0:
            try:
                capped['target_soc'] = min(int(capped.get('target_soc', 100)), int(round(cap)))
            except (TypeError, ValueError):
                capped['target_soc'] = int(round(cap))
        filtered.append(capped)

    if removed_active:
        logging.info(
            "AI_ESS: Battery SoC %.1f%% reached grid-charge cap %.1f%%; cleared %d active charge slot(s).",
            soc, cap, removed_active,
        )
    return filtered


def _grid_assist_setpoint_watts(load_watts=None, cover_all_load: bool = False) -> int:
    """Grid setpoint (W) for retain mode.

    AI retain imports only the load PV cannot cover. Manual Grid assist imports the
    full AC load so sudden loads (for example EV charging) are covered by grid
    immediately instead of PV/battery.
    """
    if load_watts is None:
        load_watts = STATE.get('ac_out_power')
    if cover_all_load:
        try:
            return max(0, int(round(float(load_watts or 0))))
        except (TypeError, ValueError):
            return 0
    pv_watts = STATE.get('pv_power')
    try:
        net = float(load_watts or 0) - float(pv_watts or 0)
    except (TypeError, ValueError):
        net = 0.0
    return max(0, int(round(net)))


def _apply_grid_assist_setpoint(load_watts=None, deadband_w: int = 50, cover_all_load: bool = False) -> None:
    """Apply the retain-mode grid setpoint (PV-aware), avoiding redundant writes."""
    if _grid_connection_state() is False:
        return
    target = _grid_assist_setpoint_watts(load_watts, cover_all_load=cover_all_load)
    try:
        current_sp = float(STATE.get('ac_power_setpoint') or 0)
    except (TypeError, ValueError):
        current_sp = 0.0

    if target > 0:
        # Import only the PV deficit; skip tiny changes to avoid MQTT churn.
        if abs(target - max(current_sp, 0.0)) >= deadband_w:
            adjust_grid_setpoint(target, override_ess_net_mettering=True)
    else:
        # PV covers the load: don't import. Leave the setpoint at 0 so surplus PV
        # charges the battery / exports when full. Apply the same deadband as the
        # import branch so we don't thrash 0 <-> import as PV flickers around the
        # load level (e.g. at sunrise). silent=True to match the import write
        # above — otherwise only the zero-writes log, spamming the service log.
        if abs(current_sp) >= deadband_w:
            ac_power_setpoint(watts="0.0", override_ess_net_mettering=False, silent=True)


def _grid_assist_control_action(applied_setpoint, manual_grid_assist: bool = False) -> str:
    if manual_grid_assist:
        return 'RETAIN'
    return 'RETAIN' if (applied_setpoint or 0) > 0 else 'IDLE'


# Default relative residential load shape (per clock hour, 0-23). Normalised at
# use; only the relative magnitudes matter. Low overnight, morning + evening peaks.
DEFAULT_LOAD_PROFILE_RELATIVE = [
    0.6, 0.5, 0.5, 0.5, 0.5, 0.7,      # 00-05
    1.1, 1.4, 1.3, 1.0, 0.9, 0.9,      # 06-11
    1.0, 1.0, 0.9, 0.9, 1.1, 1.6,      # 12-17
    1.8, 1.8, 1.6, 1.4, 1.0, 0.7,      # 18-23
]


def _hourly_load_profile() -> list:
    """Return a 24-element load profile normalised to sum to 1.0.

    Override the default shape with LOAD_PROFILE_HOURLY (24 comma-separated
    relative weights) if your home has a known consumption pattern.
    """
    raw = retrieve_setting('LOAD_PROFILE_HOURLY')
    weights = DEFAULT_LOAD_PROFILE_RELATIVE
    if raw:
        try:
            parsed = [float(x) for x in str(raw).split(',')]
            if len(parsed) == 24 and sum(parsed) > 0:
                weights = parsed
        except (TypeError, ValueError):
            logging.warning("EnergyBroker: Invalid LOAD_PROFILE_HOURLY; using default profile.")

    total = sum(weights)
    return [w / total for w in weights]


def _estimate_daily_consumption_kwh() -> float:
    """Estimate today's total house consumption (kWh).

    Prefers the VRM consumption forecast (consumption_total_projected, Wh).
    Falls back to extrapolating today's measured consumption so far, then to the
    configured DAILY_HOME_ENERGY_CONSUMPTION default.
    """
    try:
        projected_kwh = float(STATE.get('consumption_total_projected')) / 1000.0
    except (TypeError, ValueError):
        projected_kwh = 0.0
    if projected_kwh > 0:
        return projected_kwh

    try:
        cum_kwh = float(STATE.get('consumption_total_cumulative')) / 1000.0
    except (TypeError, ValueError):
        cum_kwh = 0.0

    lt = time.localtime()
    elapsed_h = lt.tm_hour + lt.tm_min / 60.0
    if cum_kwh > 0 and elapsed_h >= 1.0:
        return cum_kwh * 24.0 / elapsed_h  # extrapolate today's rate to a full day

    return DAILY_HOME_ENERGY_CONSUMPTION


def _robust_bucket_kw(values: list) -> float | None:
    """Reduce a slot bucket of load samples (kW) to a robust central value.

    Defense-in-depth for the load forecast: even after EV draw is excluded via
    base_load_w, any surprise spike (a one-off heavy appliance, a stale reading,
    an un-tagged EV session in older records) must not pull the learned profile
    up. We clamp each sample to median + 3·MAD before averaging, so a minority of
    extreme samples are capped rather than allowed to dominate a plain mean.
    Returns None for an empty bucket.
    """
    if not values:
        return None
    s = sorted(values)
    n = len(s)
    med = s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0
    devs = sorted(abs(x - med) for x in s)
    mad = devs[n // 2] if n % 2 else (devs[n // 2 - 1] + devs[n // 2]) / 2.0
    # MAD==0 (all samples equal / tiny spread): fall back to 2× median as the cap
    # so a lone spike is still bounded without distorting a genuinely flat bucket.
    hi = med + 3.0 * mad if mad > 0 else med * 2.0
    return sum(min(x, hi) for x in s) / n


def _classify_cycle_load(load_w, ev_w, *, meter_available: bool,
                         meter_fresh: bool = True) -> tuple[float | None, str]:
    """Return a trustworthy EV-excluded load and its classification.

    MQTT measurements are updated independently, so an EV reading materially
    above the simultaneous AC-out load is treated as incoherent instead of being
    subtracted into a false zero-load sample. Missing or invalid measurements are
    retained in the raw record but are not promoted to measured base load.
    """
    try:
        load = float(load_w)
    except (TypeError, ValueError):
        return None, "load_missing"
    if not meter_available or ev_w is None:
        return None, "ev_meter_missing"
    if not meter_fresh:
        return None, "ev_meter_stale"
    try:
        ev = float(ev_w)
    except (TypeError, ValueError):
        return None, "ev_power_incoherent"
    max_plausible_ev_w = (
        _EV_CHARGER_MAX_KW * 1000.0 * _METER_DELTA_MARGIN
        + _EV_POWER_COHERENCE_TOLERANCE_W
    )
    if (not math.isfinite(load) or not math.isfinite(ev) or load < 0.0 or ev < 0.0
            or ev > load + _EV_POWER_COHERENCE_TOLERANCE_W
            or ev > max_plausible_ev_w):
        return None, "ev_power_incoherent"
    return round(max(0.0, load - ev), 1), "measured"


def _historical_load_by_slot(days: int = 3) -> dict:
    """Average realised house load (kW) per quarter-hour-of-day over the last
    ``days`` days of history, keyed by ``'HH:MM'`` (15-min buckets).

    This is the empirical, per-slot consumption model: e.g. the 06:00 bucket
    reflects what the house actually drew at 06:00 across recent days, so the
    optimizer stops assuming free morning solar covers the load. Samples taken
    during heavy battery activity (|batt_w| > 4 kW) are excluded because the
    AC-out reading is unreliable then. Returns {} when there's no usable history.
    """
    import os
    import json
    from datetime import datetime as _dt, timedelta as _td

    try:
        history_dir = retrieve_setting('HISTORY_DIR') or 'data/history'
        buckets = {}  # "HH:MM" -> one representative load_kW per day
        today = _dt.now().date()
        for i in range(max(1, days)):
            d = today - _td(days=i)
            daily_buckets = {}  # de-duplicate scheduler replans within a day/slot
            for r in _hist.read_day(d, history_dir):   # NDJSON hot + Parquet cold
                if r.get('kind') == 'settlement':
                    continue
                # Prefer measured EV-excluded load. Legacy records have no EV meter
                # provenance: retain ordinary loads but skip obvious high-load/EV
                # samples instead of inventing a historical decomposition.
                load = r.get('base_load_w')
                if load is None:
                    load = r.get('load_w')
                    try:
                        if float(load) > _LEGACY_UNCLASSIFIED_LOAD_MAX_W:
                            continue
                    except (TypeError, ValueError):
                        continue
                batt, ts = r.get('batt_w'), r.get('ts')
                if load is None or ts is None:
                    continue
                try:
                    if batt is not None and abs(float(batt)) > 4000:
                        continue
                    when = _dt.fromisoformat(ts)
                    key = f"{when.hour:02d}:{(when.minute // 15) * 15:02d}"
                    daily_buckets.setdefault(key, []).append(float(load) / 1000.0)
                except (TypeError, ValueError):
                    continue
            for key, values in daily_buckets.items():
                values = sorted(values)
                n = len(values)
                daily_value = (values[n // 2] if n % 2 else
                               (values[n // 2 - 1] + values[n // 2]) / 2.0)
                buckets.setdefault(key, []).append(daily_value)
        return {k: _robust_bucket_kw(v) for k, v in buckets.items() if v}
    except Exception as e:
        logging.debug(f"EnergyBroker: historical load read failed: {e}")
        return {}


def _build_load_forecast_by_slot(price_slots: list, slot_duration_h: float) -> dict:
    """Build a per-slot house-load forecast (kWh) keyed by slot start time.

    Primary model: measured EV-excluded settlement energy, blending the prior
    three days with the prior week. Sparse buckets retain the legacy power
    profile, then the daily-consumption fallback.
    """
    from datetime import timedelta as _td
    hist = _historical_load_by_slot(3)
    # Integrated, quality-qualified base energy is a better predictor than a
    # single power snapshot and remains valid during heavy battery activity.
    from lib.household_forecast import measured_load_profile
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        site_timezone = ZoneInfo(str(retrieve_setting('TIMEZONE') or 'Europe/Amsterdam'))
        now = _dt.now(site_timezone)
    except (ZoneInfoNotFoundError, ValueError) as error:
        logging.warning("AI_ESS: invalid load-profile timezone, using local clock: %s", error)
        now = _dt.now().astimezone()
    history_dir = retrieve_setting('HISTORY_DIR') or 'data/history'
    try:
        records = [row for age in range(8)
                   for row in _hist.read_day(now.date() - _td(days=age), history_dir)]
        hist.update(measured_load_profile(records, now))
    except (OSError, ValueError, TypeError) as error:
        logging.warning("AI_ESS: measured load profile unavailable: %s", error)
    daily_kwh = _estimate_daily_consumption_kwh()
    profile = _hourly_load_profile()
    out = {}
    for slot in price_slots:
        start = slot['start']
        load_kwh = None
        if hist:
            # Average the 15-min buckets this slot spans (1 for a 15-min slot, 4
            # for an hourly slot), then scale to the slot length.
            n_buckets = max(1, int(round(slot_duration_h * 4)))
            kws = []
            for b in range(n_buckets):
                t = start + _td(minutes=15 * b)
                key = f"{t.hour:02d}:{(t.minute // 15) * 15:02d}"
                if key in hist:
                    kws.append(hist[key])
            if kws:
                load_kwh = (sum(kws) / len(kws)) * slot_duration_h
        if load_kwh is None:
            # Fallback: profile[hour] is the fraction of daily load in that clock
            # hour; scale by the native slot length so sub-slots sum to the hour.
            load_kwh = daily_kwh * profile[start.hour] * slot_duration_h
        out[start] = load_kwh
    return out


def _apply_appliance_reservations_to_forecast(
        load_forecast: dict, *, slot_duration_h: float, now=None) -> tuple[dict, dict]:
    """Overlay acknowledged Home Connect work in either ESS policy.

    Reservations are deliberately applied after weather correction: known
    appliance demand is not temperature-sensitive household baseline demand and
    must not be scaled by the HVAC adjustment.
    """
    policy_enabled = bool(
        APPLIANCE_OPTIMIZATION_ENABLED
        and _is_truthy(
            retrieve_setting("HOME_CONNECT_APPLIANCE_SCHEDULING"), False)
    )
    context = {
        "enabled": policy_enabled,
        "devices": [],
        "reserved_kwh": 0.0,
        "active_reservations": 0,
    }

    try:
        from lib import appliance_reservations

        reservations = appliance_reservations.active(now=now)
        # The toggle gates creation of new optimized schedules, not physical work
        # Home Connect already accepted.  Continue forecasting an outstanding
        # reservation after either switch is disabled until completion or expiry.
        if not reservations:
            return load_forecast, context
        overlaid, diagnostics = appliance_reservations.overlay_forecast(
            load_forecast,
            reservations,
            slot_duration_h=slot_duration_h,
        )
        diagnostics["enabled"] = policy_enabled
        return overlaid, diagnostics
    except Exception as error:
        # Forecast enrichment is best-effort.  A corrupt/unwritable reservation
        # file must never prevent the critical ESS control cycle from running.
        logging.warning("AI_ESS: appliance reservation overlay skipped: %s", error)
        failed = dict(context)
        failed["error"] = str(error)
        return load_forecast, failed


def _apply_ev_smart_charge_to_forecast(
        load_forecast: dict, pv_forecast: dict, price_slots: list, *,
        slot_duration_h: float, current_soc=None, ess_soc=None,
        now=None) -> tuple[dict, dict]:
    """Plan one persistent EV charge-by job and overlay its energy as explicit load.

    This is deliberately a forecast enrichment boundary: the pure EV planner has
    no Tesla/MQTT effects, and a disabled feature returns the caller's original
    object unchanged. The requested EV power is only a ceiling; EVCS hardware
    limits remain authoritative. Forecast headroom is not real-time per-phase
    load balancing. Subsequent replans use measured SoC/ABB energy to account
    for delivery below the requested ceiling.
    """
    context = {
        "enabled": False,
        "apply": _is_truthy(retrieve_setting("EV_SMART_CHARGE_APPLY"), False),
        "active": False,
        "status": "disabled",
        "ess_overlay_applied": False,
        "plan": None,
    }
    if not _is_truthy(retrieve_setting("EV_SMART_CHARGE_ENABLED"), False):
        return load_forecast, context

    context["enabled"] = True
    context["status"] = "idle"
    try:
        from datetime import datetime as _dt, timedelta as _td
        from lib import ev_smart_charge

        job_path = retrieve_setting("EV_SMART_CHARGE_JOB_PATH") or None
        plan_path = retrieve_setting("EV_SMART_CHARGE_PLAN_PATH") or None
        job = ev_smart_charge.load_job(path=job_path)
        previous_plan = ev_smart_charge.load_plan_snapshot(path=plan_path)
        run_now_job = bool(
            isinstance(job, dict)
            and str(job.get("execution_mode") or "").lower() == "run_now"
        )

        # Derive a timezone from the price horizon/job, then use an aware current
        # time.  Frontend-created jobs are required to carry an explicit offset.
        starts = []
        for point in price_slots or []:
            try:
                starts.append(_coerce_datetime(point["start"]))
            except (KeyError, TypeError, ValueError):
                continue
        job_deadline = None
        if job:
            try:
                job_deadline = _dt.fromisoformat(str(job.get("ready_by")).replace("Z", "+00:00"))
            except (TypeError, ValueError):
                job_deadline = None
        tzinfo = (starts[0].tzinfo if starts else
                  job_deadline.tzinfo if job_deadline is not None else
                  _dt.now().astimezone().tzinfo)
        planned_at = now or _dt.now(tzinfo)
        if planned_at.tzinfo is None:
            planned_at = planned_at.replace(tzinfo=tzinfo)

        # The ESS engine may receive hourly Tibber prices and subdivide them
        # internally. Expand the EV inputs here so its block planner always works
        # at the canonical 15-minute resolution and its load can later be summed
        # back into the native optimizer slots.
        native_h = max(0.25, float(slot_duration_h or 0.25))
        sub_count = max(1, int(round(native_h / 0.25)))
        export_factor = _get_float_setting("ESS_EXPORT_PRICE_FACTOR", 1.0)
        export_fee = _get_float_setting("ESS_EXPORT_FEE", 0.0248)
        def _positive_state_number(key, default):
            try:
                value = float(STATE.get(key))
                return value if math.isfinite(value) and value > 0 else default
            except (TypeError, ValueError):
                return default

        # Derive the durable planning ceiling from installation configuration and
        # pushed phase/voltage topology. Do not use ChargeCurrentRequestMax here:
        # Tesla defines it as currently available current and Maxem can lower it
        # transiently for site protection. Folding that ephemeral value into every
        # replan made the EV horizon and requested current oscillate with Maxem.
        phases = _positive_state_number("tesla_charger_phases", 3.0)
        phases = phases if 1.0 <= phases <= 3.0 else 3.0
        voltage = _positive_state_number("tesla_charger_voltage", 230.0)
        voltage = voltage if 180.0 <= voltage <= 260.0 else 230.0
        configured_amps = min(
            25.0, max(1.0, _get_float_setting("EV_CHARGER_MAX_AMPS", 25.0)))
        from lib import evcs_balance
        balance = evcs_balance.controller
        if balance is not None and balance.enabled:
            configured_amps = min(configured_amps, balance.ceiling)
        electrical_ceiling_kw = phases * voltage * configured_amps / 1000.0
        requested_ceiling_kw = min(
            _get_float_setting("EV_CHARGER_MAX_KW", 16.0),
            electrical_ceiling_kw,
        )
        expected_delivery_kw = min(
            requested_ceiling_kw,
            _get_float_setting("EV_EXPECTED_DELIVERY_KW", 14.0),
        )
        site_import_limit_kw = _get_float_setting("ESS_MAX_GRID_IMPORT_KW", 13.0)
        allow_ess_discharge = _is_truthy(
            retrieve_setting("EV_ALLOW_ESS_DISCHARGE"), False)
        known_base_values = [
            max(0.0, float(value or 0.0))
            for value in (load_forecast or {}).values()
        ]
        unknown_horizon_base_kw = (
            sum(known_base_values) / len(known_base_values) / native_h
            if known_base_values else
            _get_float_setting("DAILY_HOME_ENERGY_CONSUMPTION", 18.0) / 24.0
        )
        price_by_start = {}
        sell_by_start = {}
        export_capacity_kwh = max(0.0, _get_float_setting("ESS_MAX_GRID_EXPORT_KW", 10.0)) / 4
        limit_negative_feed = _is_truthy(retrieve_setting("NEGATIVE_PRICE_FEED_IN_LIMIT_ENABLED"), True)
        for point in price_slots or []:
            try:
                start = _coerce_datetime(point["start"])
                buy = float(point["total"])
            except (KeyError, TypeError, ValueError):
                continue
            for part in range(sub_count):
                sub_start = start + _td(minutes=15 * part)
                price_by_start[round(sub_start.timestamp())] = buy
                sell = export_rate(
                    sub_start, buy, exchange_price(point), export_factor, export_fee)
                sell_by_start[round(sub_start.timestamp())] = (
                    0.0 if limit_negative_feed and feed_in_limit(sub_start, buy, sell) else sell
                )

        # Match the established live surplus rule: PV does not become available
        # to the car until enough forecast surplus has first protected the home
        # battery up to MINIMUM_ESS_SOC. This chronological reservation is
        # intentionally conservative; a later replan releases PV if the ESS has
        # already reached its target by another route.
        protected_ess_pv_kwh = 0.0
        try:
            observed_ess_soc = float(ess_soc)
            target_ess_soc = _get_float_setting("MINIMUM_ESS_SOC", 90.0)
            ess_capacity_kwh = _get_float_setting("BATTERY_CAPACITY_KWH", 42.0)
            ess_charge_efficiency = max(
                0.01, _get_float_setting("AC_DC_CHARGE_EFFICIENCY", 0.96))
            if math.isfinite(observed_ess_soc):
                protected_ess_pv_kwh = max(
                    0.0,
                    (target_ess_soc - observed_ess_soc) / 100.0
                    * ess_capacity_kwh / ess_charge_efficiency,
                )
        except (TypeError, ValueError):
            # Missing ESS SoC cannot safely be guessed here. The optimizer cycle
            # normally supplies it, while direct/shadow callers retain prior behavior.
            protected_ess_pv_kwh = 0.0
        remaining_ess_pv_reservation = protected_ess_pv_kwh

        planning_slots = []
        for native_start, native_load in sorted(
                (load_forecast or {}).items(), key=lambda item: item[0]):
            native_pv = float((pv_forecast or {}).get(native_start, 0.0) or 0.0)
            base_part = max(0.0, float(native_load or 0.0)) / sub_count
            pv_part = max(0.0, native_pv) / sub_count
            for part in range(sub_count):
                start = native_start + _td(minutes=15 * part)
                buy = price_by_start.get(round(start.timestamp()))
                sell = sell_by_start.get(round(start.timestamp()))
                raw_surplus = max(0.0, pv_part - base_part)
                ess_reserved = min(raw_surplus, remaining_ess_pv_reservation)
                remaining_ess_pv_reservation -= ess_reserved
                surplus = raw_surplus - ess_reserved
                planning_slots.append({
                    "start": start,
                    "grid_price_eur_per_kwh": buy,
                    "pv_surplus_kwh": surplus,
                    "pv_curtailed_kwh": max(0.0, surplus - export_capacity_kwh),
                    "pv_reserved_for_ess_kwh": ess_reserved,
                    "pv_opportunity_cost_eur_per_kwh": sell,
                    "supply_forecast_known": True,
                    # Reserve forecast site headroom before the stationary ESS
                    # optimization. Run Now changes timing, not physical site
                    # capacity: it must also reserve power for household load.
                    "expected_delivery_kw": expected_delivery_kw if (
                        allow_ess_discharge
                    ) else min(
                        expected_delivery_kw,
                        max(0.0, site_import_limit_kw + (pv_part - base_part) / 0.25),
                    ),
                })

        # A charge job may extend beyond the published Tibber horizon. Represent
        # those slots explicitly with an unknown price so the UI shows a tentative
        # plan instead of silently claiming that the target is infeasible. Bound
        # the expansion to seven days for Pi-class memory/CPU safety.
        if job_deadline is not None:
            def _ceil_quarter(value):
                stamp = math.ceil(value.timestamp() / 900.0) * 900.0
                return _dt.fromtimestamp(stamp, tz=value.tzinfo)

            known = {round(row["start"].timestamp()) for row in planning_slots}
            cursor = _dt.fromtimestamp(
                math.floor(planned_at.timestamp() / 900.0) * 900.0,
                tz=planned_at.tzinfo,
            )
            hard_end = min(job_deadline, cursor + _td(days=7))
            while cursor < hard_end:
                key = round(cursor.timestamp())
                if key not in known:
                    planning_slots.append({
                        "start": cursor,
                        "grid_price_eur_per_kwh": price_by_start.get(key),
                        "pv_surplus_kwh": 0.0,
                        "pv_reserved_for_ess_kwh": 0.0,
                        "pv_opportunity_cost_eur_per_kwh": None,
                        "supply_forecast_known": False,
                        # Unknown-horizon house/PV headroom is not fabricated;
                        # use the conservative global delivery assumption and
                        # mark the price/timeline tentative.
                        "expected_delivery_kw": (
                            expected_delivery_kw if (
                                allow_ess_discharge
                            ) else min(
                                expected_delivery_kw,
                                max(0.0, site_import_limit_kw - unknown_horizon_base_kw),
                            )
                        ),
                    })
                cursor += _td(minutes=15)
            planning_slots.sort(key=lambda row: row["start"])

        # Preserve an already-running contiguous block once it has begun. The broker
        # normally replans a few seconds after every quarter boundary; dropping
        # that active quarter made the start recede by 15 minutes on every cycle.
        # If the native ESS horizon has already advanced, rebuild only that one
        # committed candidate from the previous atomically-published EV plan.
        committed_starts = []
        # Run Now is rebuilt chronologically from the current instant. Its old
        # partial-slot start is not a native quarter boundary; reinserting it
        # would bypass newly calculated headroom with the previous power cap.
        if (
            not run_now_job
            and isinstance(job, dict)
            and isinstance(previous_plan, dict)
            and str((previous_plan.get("job") or {}).get("id") or "")
            == str(job.get("id") or "")
        ):
            slots_by_start = {
                round(row["start"].timestamp()): row for row in planning_slots
            }
            previous_slots = []
            for row in previous_plan.get("slots") or ():
                try:
                    start = _coerce_datetime(row["start"])
                    end = _coerce_datetime(row["end"])
                    if float(row.get("energy_kwh") or 0.0) > 0.0:
                        previous_slots.append((start, end, row))
                except (KeyError, TypeError, ValueError):
                    continue
            previous_slots.sort(key=lambda item: item[0])
            running_end = None
            for start, end, _ in previous_slots:
                if start <= planned_at < end:
                    running_end = end
                elif running_end is not None and start <= running_end:
                    running_end = max(running_end, end)
                elif running_end is not None:
                    break
            for start, end, row in previous_slots:
                if not (
                    running_end is not None
                    and end > planned_at and start < running_end
                ):
                    continue
                committed_starts.append(start)
                key = round(start.timestamp())
                existing = slots_by_start.get(key)
                if existing is None:
                    planning_slots.append({
                        "start": start,
                        "grid_price_eur_per_kwh": row.get(
                            "grid_price_eur_per_kwh"),
                        "pv_surplus_kwh": float(
                            row.get("pv_energy_kwh") or 0.0),
                        "pv_reserved_for_ess_kwh": 0.0,
                        "pv_curtailed_kwh": row.get("pv_curtailed_kwh", 0.0),
                        "pv_opportunity_cost_eur_per_kwh": row.get(
                            "pv_opportunity_cost_eur_per_kwh"),
                        "supply_forecast_known": bool(
                            row.get("supply_forecast_known", True)),
                        "expected_delivery_kw": float(
                            row.get("safe_power_cap_kw")
                            or previous_plan.get("expected_delivery_kw")
                            or expected_delivery_kw),
                    })
                    slots_by_start[key] = planning_slots[-1]
                else:
                    # The unknown-horizon filler may already have created this
                    # current quarter. Restore only information it does not
                    # know; never overwrite a newer native forecast.
                    if existing.get("grid_price_eur_per_kwh") is None:
                        existing["grid_price_eur_per_kwh"] = row.get(
                            "grid_price_eur_per_kwh")
                    if not existing.get("supply_forecast_known"):
                        existing["pv_surplus_kwh"] = float(
                            row.get("pv_energy_kwh") or 0.0)
                        existing["pv_curtailed_kwh"] = row.get("pv_curtailed_kwh", 0.0)
                        existing["pv_opportunity_cost_eur_per_kwh"] = row.get(
                            "pv_opportunity_cost_eur_per_kwh")
                        existing["supply_forecast_known"] = bool(
                            row.get("supply_forecast_known", True))
                    if existing.get("expected_delivery_kw") is None:
                        existing["expected_delivery_kw"] = float(
                            row.get("safe_power_cap_kw")
                            or previous_plan.get("expected_delivery_kw")
                            or expected_delivery_kw)
            planning_slots.sort(key=lambda row: row["start"])

        plan = ev_smart_charge.plan_charge(
            job,
            planning_slots,
            current_soc=current_soc,
            now=planned_at,
            usable_capacity_kwh=_get_float_setting("EV_BATTERY_USABLE_KWH", 100.0),
            charge_efficiency=_get_float_setting("EV_CHARGE_EFFICIENCY", 0.90),
            requested_ceiling_kw=requested_ceiling_kw,
            conservative_delivery_kw=expected_delivery_kw,
            block_start_penalty_eur=_get_float_setting(
                "EV_CHARGE_BLOCK_START_PENALTY_EUR", 0.02),
            completion_buffer_minutes=_get_float_setting(
                "EV_DEADLINE_BUFFER_MINUTES", 30.0),
            committed_slot_starts=committed_starts,
        )
        ev_smart_charge.save_plan_snapshot(plan, path=plan_path)

        # Aggregate 15-minute EV slots back into the optimizer's native forecast
        # keys. Keep the original forecast immutable for counterfactual/history use.
        energy_by_ts = {}
        for slot in plan.get("slots") or []:
            try:
                start = _dt.fromisoformat(str(slot["start"]).replace("Z", "+00:00"))
                energy_by_ts[round(start.timestamp())] = max(0.0, float(slot["energy_kwh"]))
            except (KeyError, TypeError, ValueError):
                continue
        overlaid = dict(load_forecast or {})
        for native_start in overlaid:
            native_end = native_start + _td(hours=native_h)
            ev_kwh = sum(
                energy for stamp, energy in energy_by_ts.items()
                if native_start.timestamp() <= stamp < native_end.timestamp()
            )
            if ev_kwh > 0:
                overlaid[native_start] = float(overlaid[native_start] or 0.0) + ev_kwh

        active = bool(plan.get("active") or (
            plan.get("job") and plan.get("status") not in ("idle", "paused", "completed")
        ))
        context.update({
            "active": active,
            "status": plan.get("status") or "idle",
            "job_id": (plan.get("job") or {}).get("id"),
            "planned_ev_kwh": plan.get("planned_ac_kwh", 0.0),
            "plan": plan,
            "ess_overlay_applied": bool(context["apply"] and active),
        })
        STATE.set("ev_smart_charge_status", context["status"])
        STATE.set("ev_smart_charge_job_id", context.get("job_id"))
        STATE.set("ev_smart_charge_planned_kwh", context.get("planned_ev_kwh"))
        # Shadow mode must be truly observational: it publishes the complete EV
        # plan/UI timeline but cannot alter stationary-battery decisions until
        # the separate apply gate is enabled.
        return (overlaid if context["ess_overlay_applied"] else load_forecast), context
    except Exception as error:
        # A malformed job or unwritable plan file may disable EV enrichment, but
        # it must never prevent the critical ESS optimizer from running.
        logging.warning("AI_ESS: EV smart-charge planning skipped: %s", error)
        context["status"] = "error"
        context["error"] = str(error)
        return load_forecast, context


def _annotate_result_with_ev_plan(result: dict, ev_context: dict) -> None:
    """Attach EV decomposition to ESS schedule rows for history and dashboard use."""
    from datetime import datetime as _dt, timedelta as _td

    plan = (ev_context or {}).get("plan") or {}
    ev_slots = []
    for row in plan.get("timeline_slots") or plan.get("slots") or []:
        try:
            start = _dt.fromisoformat(str(row["start"]).replace("Z", "+00:00"))
            ev_slots.append((start, row))
        except (KeyError, TypeError, ValueError):
            continue
    try:
        duration_h = max(0.01, float(result.get("slot_duration_h") or 0.25))
    except (TypeError, ValueError):
        duration_h = 0.25
    for slot in result.get("schedule") or []:
        try:
            start = slot["time"] if hasattr(slot["time"], "timestamp") else _dt.fromisoformat(
                str(slot["time"]).replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError):
            continue
        end = start + _td(hours=duration_h)
        matching = [row for ev_start, row in ev_slots if start <= ev_start < end]
        selected = [
            row for row in matching
            if bool(row.get("selected", float(row.get("energy_kwh") or 0.0) > 0.0))
        ]
        ev_kwh = sum(float(row.get("energy_kwh") or 0.0) for row in selected)
        slot["planned_ev_kwh"] = round(ev_kwh, 6)
        load_kwh = max(0.0, float(slot.get("load") or 0.0))
        slot["non_ev_load_kwh"] = round(max(
            0.0,
            load_kwh - ev_kwh if (ev_context or {}).get("ess_overlay_applied") else load_kwh,
        ), 6)
        slot["ev_target_kw"] = max(
            (float(row.get("requested_power_kw", row.get("target_kw", 0.0)) or 0.0)
             for row in selected), default=0.0)
        if matching:
            slot["ev_soc_start"] = matching[0].get("soc_start")
            slot["ev_soc_end"] = matching[-1].get("soc_end")
        supplies = {str(row.get("supply") or "grid") for row in selected}
        slot["ev_supply"] = supplies.pop() if len(supplies) == 1 else "mixed" if supplies else None
        slot["ev_tentative"] = any(bool(row.get("tentative")) for row in selected)


def get_today_energy_actuals() -> dict:
    """Return today's accumulated energy actuals from the MQTT bus (retained).

    Used to combine today's measured import cost / export reward with the
    optimizer's remaining-day forecast for a full-day cost summary.
    """
    from lib.helpers import retrieve_message

    def _f(topic):
        try:
            return float(retrieve_message(topic))
        except (TypeError, ValueError):
            return 0.0

    return {
        'imp_kwh': _f("Tibber/home/energy/day/imported"),
        'imp_cost': _f("Tibber/home/energy/day/cost"),
        'exp_kwh': _f("Tibber/home/energy/day/exported"),
        'exp_rev': _f("Tibber/home/energy/day/reward"),
    }


def _strategy_candidate_config_snapshot(result: dict | None = None) -> dict:
    """Return explicit assumptions for the *read-only* strategy evaluator.

    This is intentionally a snapshot embedded in the exported plan, rather than
    a new controller or a second live optimisation pass.  The offline evaluator
    can therefore replay the same physical/economic assumptions without reading
    a possibly changed ``.env`` later.  Its protected floor is the active
    seasonal safety reserve (or the more conservative winter policy floor), not
    ``MINIMUM_ESS_SOC``: the latter is a PV-reservation target for EV planning,
    not a household outage reserve.
    """
    reserve_setting = (
        'MIN_SOC_RESERVE_WINTER' if OPTIMIZER_MODE == 'winter'
        else 'MIN_SOC_RESERVE_SUMMER'
    )
    minimum_soc = min(100.0, max(0.0, _get_float_setting(reserve_setting, 5.0)))
    protected_soc = minimum_soc
    winter_policy = (result or {}).get('winter_policy') or {}
    try:
        policy_floor = float(winter_policy.get('protected_soc_percent'))
        if math.isfinite(policy_floor):
            protected_soc = min(100.0, max(minimum_soc, policy_floor))
    except (TypeError, ValueError):
        pass

    prices = []
    for slot in (result or {}).get('schedule') or []:
        try:
            value = float(slot.get('price'))
        except (AttributeError, TypeError, ValueError):
            continue
        if math.isfinite(value):
            prices.append(value)
    mean_buy = sum(prices) / len(prices) if prices else 0.0
    terminal_price = mean_buy * max(
        0.0, _get_float_setting('ESS_TERMINAL_VALUE_FACTOR', 1.0))
    terminal_price = max(
        terminal_price,
        max(0.0, _get_float_setting('ESS_EXPECTED_PEAK_PRICE', 0.0)),
    )

    charge_efficiency = min(
        1.0, max(0.01, _get_float_setting('AC_DC_CHARGE_EFFICIENCY', 0.96)))
    discharge_efficiency = min(
        1.0, max(0.01, _get_float_setting('AC_DC_DISCHARGE_EFFICIENCY', 0.96)))

    max_import = max(0.0, _get_float_setting('ESS_MAX_GRID_IMPORT_KW', 10.0))
    max_export = max(0.0, _get_float_setting('ESS_MAX_GRID_EXPORT_KW', 10.0))
    return {
        'battery_capacity_kwh': max(
            0.1, _get_float_setting('BATTERY_CAPACITY_KWH', 42.0)),
        'min_soc_percent': minimum_soc,
        'protected_soc_percent': protected_soc,
        'charge_efficiency': charge_efficiency,
        'discharge_efficiency': discharge_efficiency,
        'max_charge_kw': max(
            0.0, _get_float_setting('ESS_MAX_CHARGE_KW', max_import)),
        'max_discharge_kw': max(
            0.0, _get_float_setting('ESS_MAX_DISCHARGE_KW', max_export)),
        'max_import_kw': max_import,
        'max_export_kw': max_export,
        'soc_step_percent': min(
            100.0, max(1.0, _get_float_setting('OPTIMIZER_SOC_STEP_PCT', 5.0))),
        'grid_charge_soc_cap_percent': min(
            100.0, max(
                minimum_soc,
                _get_float_setting('ESS_MAX_GRID_CHARGE_SOC', 100.0),
            )),
        'cycle_cost_eur_per_dc_kwh': max(
            0.0, _get_float_setting('ESS_BATTERY_CYCLE_COST', 0.0)),
        'arbitrage_margin_eur_per_dc_kwh': max(
            0.0, _get_float_setting('ESS_ARBITRAGE_MARGIN', 0.0)),
        'export_price_factor': _get_float_setting('ESS_EXPORT_PRICE_FACTOR', 1.0),
        'export_fee_eur_per_kwh': _get_float_setting('ESS_EXPORT_FEE', 0.0248),
        # The live engine values usable AC output at its terminal price.  The
        # replay model tracks DC-side stored energy, so preserve the same value
        # per DC kWh by applying the configured discharge efficiency here.
        'terminal_value_eur_per_dc_kwh': terminal_price * discharge_efficiency,
    }


def _publish_plan_json(result, *, batt_soc, price_points, pv_remaining,
                       applied_setpoint, today_actuals) -> None:
    """Write the current plan to a JSON file for the frontend dashboard to read.

    Best-effort and read-only-friendly: any failure is logged and ignored so it
    can never affect ESS control. The path is configurable via AI_PLAN_EXPORT_PATH
    (default /dev/shm/cerbo_ai_plan.json — shared, in-memory, same-host sidecar).
    """
    import json
    from datetime import datetime as _dt

    def _iso(v):
        try:
            return v.isoformat()
        except AttributeError:
            return v

    def _json_safe(v):
        """Convert internal optimizer objects into JSON-safe plan payload values."""
        if isinstance(v, dict):
            out = {}
            for key, val in v.items():
                if isinstance(key, (str, int, float, bool)) or key is None:
                    safe_key = key
                else:
                    safe_key = _iso(key)
                    if safe_key is key:
                        safe_key = str(key)
                out[safe_key] = _json_safe(val)
            return out
        if isinstance(v, (list, tuple)):
            return [_json_safe(x) for x in v]
        if isinstance(v, set):
            return [_json_safe(x) for x in sorted(v, key=str)]
        converted = _iso(v)
        return converted

    try:
        path = retrieve_setting('AI_PLAN_EXPORT_PATH') or '/dev/shm/cerbo_ai_plan.json'

        schedule = [{
            'time': _iso(s['time']),
            'mode': s['action'],
            'control_action': s.get('control_action'),
            'price': s['price'],
            'sell': s.get('sell') if s.get('export_price_available', True) else None,
            'export_price_available': s.get('export_price_available', True),
            'soc_start': s['soc_start'],
            'soc_end': s['soc_end'],
            'grid_energy': s['grid_energy'],
            'pv': s.get('pv'),
            'load': s.get('load'),
            'reason': s.get('reason'),
            'reason_code': s.get('reason_code'),
            'strategy': s.get('strategy') or result.get('strategy'),
            'protected_soc': s.get('protected_soc'),
            'planned_ev_kwh': s.get('planned_ev_kwh', 0.0),
            'non_ev_load_kwh': s.get('non_ev_load_kwh'),
            'ev_target_kw': s.get('ev_target_kw', 0.0),
            'ev_supply': s.get('ev_supply'),
            'ev_tentative': bool(s.get('ev_tentative', False)),
        } for s in result.get('schedule', [])]

        victron_slots = [{
            'start': _iso(s['start']),
            'duration': s['duration'],
            'target_soc': s['target_soc'],
        } for s in result.get('victron_slots', [])]

        # Daily totals + HA-style derived metrics for the dashboard (computed here
        # where STATE is available; refreshed each optimizer cycle).
        _act = today_actuals or {}

        def _fnum(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        solar_kwh = (_fnum(STATE.get('c1_daily_yield')) or 0.0) + (_fnum(STATE.get('c2_daily_yield')) or 0.0)
        _cons_wh = _fnum(STATE.get('consumption_total_cumulative'))
        cons_kwh = (_cons_wh / 1000.0) if _cons_wh is not None else None
        g_imp = _fnum(_act.get('imp_kwh')) or 0.0
        g_exp = _fnum(_act.get('exp_kwh')) or 0.0
        self_cons_solar = (max(0.0, min(100.0, (solar_kwh - g_exp) / solar_kwh * 100.0))
                           if solar_kwh > 0.01 else None)
        self_suff = (max(0.0, min(100.0, (cons_kwh - g_imp) / cons_kwh * 100.0))
                     if (cons_kwh and cons_kwh > 0.01) else None)
        today_block = {
            'solar_kwh': round(solar_kwh, 2),
            'consumption_kwh': round(cons_kwh, 2) if cons_kwh is not None else None,
            'grid_import_kwh': round(g_imp, 2),
            'grid_export_kwh': round(g_exp, 2),
            'grid_import_cost': _fnum(_act.get('imp_cost')),
            'grid_export_reward': _fnum(_act.get('exp_rev')),
            'net_imported_kwh': round(g_imp - g_exp, 2),
            'self_consumed_solar_pct': round(self_cons_solar) if self_cons_solar is not None else None,
            'self_sufficiency_pct': round(self_suff) if self_suff is not None else None,
            'gas_m3': _fnum(STATE.get('gas_today_m3')),   # from Domoticz (best-effort)
            'ev_kwh': _fnum(STATE.get('ev_today_kwh')),
            'sun_rise': STATE.get('sun_rise') or None,
            'sun_set': STATE.get('sun_set') or None,
        }

        def _adjusted_pv_remaining_wh():
            if not schedule:
                return None
            first_day = str(schedule[0].get('time') or '')[:10]
            if not first_day:
                return None
            total_kwh = 0.0
            seen = False
            for slot in schedule:
                if not str(slot.get('time') or '').startswith(first_day):
                    continue
                pv_kwh = _fnum(slot.get('pv'))
                if pv_kwh is None:
                    continue
                total_kwh += max(0.0, pv_kwh)
                seen = True
            return round(total_kwh * 1000.0, 3) if seen else None

        weather_context = result.get('weather_context') or {}
        weather_summary = weather_context.get('summary') or {}
        pv_remaining_raw_wh = _fnum(pv_remaining)
        pv_adjusted_remaining_wh = _adjusted_pv_remaining_wh()
        pv_adjustment_kwh = None
        if pv_adjusted_remaining_wh is not None and pv_remaining_raw_wh is not None:
            pv_adjustment_kwh = round((pv_adjusted_remaining_wh - pv_remaining_raw_wh) / 1000.0, 3)
        pv_adjusted_source = (
            'optimizer nowcast'
            if weather_summary.get('pv_nowcast_applied')
            else 'optimizer schedule'
            if pv_adjusted_remaining_wh is not None
            else None
        )

        payload = {
            'generated_at': _dt.now().astimezone().isoformat(),
            'optimizer_mode': result.get('optimizer_mode') or OPTIMIZER_MODE,
            'battery_soc': batt_soc,
            'price_points': price_points,
            'pv_remaining_wh': pv_remaining,
            'pv_remaining_raw_wh': pv_remaining,
            'pv_remaining_raw_source': 'VRM forecast',
            'pv_adjusted_remaining_wh': pv_adjusted_remaining_wh,
            'pv_adjusted_remaining_source': pv_adjusted_source,
            'pv_adjustment_kwh': pv_adjustment_kwh,
            'pv_today_total_kwh': STATE.get('pv_projected_today'),
            'pv_today_forecast_date': STATE.get('pv_projected_today_date'),
            'pv_tomorrow_wh': STATE.get('pv_projected_tomorrow'),
            'pv_tomorrow_forecast_date': STATE.get('pv_projected_tomorrow_date'),
            'pv_forecast_updated_at': STATE.get('pv_forecast_updated_at'),
            'pv_actual_quality': STATE.get('pv_actual_quality'),
            'pv_forecast_update_status': STATE.get('pv_forecast_update_status'),
            'slot_duration_h': result.get('slot_duration_h'),
            'current': {
                'mode': result.get('mode'),
                'control_action': result.get('control_action'),
                'reason': result.get('reason'),
                'reason_code': result.get('reason_code'),
                'price': result.get('current_price'),
                'sell': result.get('current_sell_price'),
                'setpoint': result.get('setpoint'),
                'applied_setpoint': applied_setpoint,
                'limit_feed_in': result.get('limit_feed_in'),
            },
            'today_actuals': today_actuals,
            'today': today_block,
            'weather': _json_safe(weather_context),
            'hvac': _json_safe(result.get('onecta_hvac') or {}),
            'appliance_reservations': _json_safe(
                result.get('appliance_reservations') or {}
            ),
            'ev_smart_charge': _json_safe(
                (result.get('ev_smart_charge') or {}).get('plan') or {}
            ),
            'device_constraints': _json_safe(result.get('device_constraints') or {}),
            'device_discharge_block': result.get('device_discharge_block'),
            'execution_warning': result.get('execution_warning'),
            'optimizer_guardrails': _json_safe(
                result.get('optimizer_guardrails') or _optimizer_guardrails_snapshot()
            ),
            # Explicit replay assumptions for scripts/evaluate_ess_strategies.py.
            # The script remains strictly read-only: this metadata is an audit
            # snapshot, never an instruction to select or apply a candidate.
            'strategy_candidate_config': _strategy_candidate_config_snapshot(result),
            # Deliberately a sibling of strategy_candidate_config rather than a
            # member of it: that mapping is validated against a closed field
            # list, so adding a key there would reject every plan this build
            # writes. The evaluator uses this to offer an approximate
            # Winter-Mode comparison row while Summer Mode is running, where
            # the snapshot's own reserve is the summer one.
            'winter_reserve_soc_percent': min(100.0, max(0.0, _get_float_setting(
                'MIN_SOC_RESERVE_WINTER', 40.0))),
            'strategy_shadow': {
                'mode': 'read_only_offline_replay',
                'protected_soc_source': (
                    'winter_policy' if (result.get('winter_policy') or {}).get(
                        'protected_soc_percent') is not None
                    else 'active_seasonal_reserve'
                ),
                'note': (
                    'Candidate comparisons are observational only and are not '
                    'used by the live ESS controller.'
                ),
            },
            'planning_policy': _json_safe(result.get('planning_policy')),
            'adaptive_policy': _json_safe(result.get('adaptive_policy')),
            'winter_policy': _json_safe(result.get('winter_policy')),
            'active_strategy': result.get('strategy'),
            'controller_authority': result.get('controller_authority') or 'optimizer',
            'control_suppressed': bool(result.get('control_suppressed', False)),
            'victron_slots': victron_slots,
            'schedule': schedule,
        }

        tmp = f"{path}.tmp"
        with open(tmp, 'w') as fh:
            json.dump(payload, fh)
        import os
        os.replace(tmp, path)  # atomic publish so the reader never sees a partial file
    except Exception as e:
        logging.warning(f"AI_ESS: Failed to publish plan JSON for frontend: {e}")


def _realized_action(
    grid_w,
    batt_w,
    deadband_w: int = 200,
    *,
    soc_start=None,
    soc_end=None,
) -> str:
    """Canonical action describing what the system is ACTUALLY doing right now, from
    the live power flow (W; + = import/charge, − = export/discharge).

    The history record pairs THIS cycle's decision (``control_action``) with the
    power measured at cycle start — i.e. the steady-state outcome of the PRIOR
    decision. At a transition those legitimately differ (e.g. a new RETAIN decision
    logged while the previous SELL's export is still ramping down, or an IDLE
    re-evaluation while the Victron charge schedule is still topping up). Recording
    the realized action alongside the decision makes that explicit instead of
    looking like a mislabel.

    When the settled slot has both endpoint SoC readings, a positive/negative
    battery-power reading is not sufficient by itself to call the slot BUY/SELL.
    Victron can report charge-direction power while the battery is pinned at its
    empty/reserve floor (and can report brief direction noise during transitions).
    BUY and SELL therefore require the corresponding measured SoC movement when
    endpoints are supplied. Without endpoints we retain the power-only fallback for
    live status and backwards compatibility.
    """
    try:
        g = float(grid_w) if grid_w is not None else 0.0
        b = float(batt_w) if batt_w is not None else 0.0
    except (TypeError, ValueError):
        return "IDLE"
    charging, discharging = b > deadband_w, b < -deadband_w
    importing, exporting = g > deadband_w, g < -deadband_w

    soc_known = soc_start is not None and soc_end is not None
    try:
        # SoC telemetry is coarse enough that a tenth of a percentage point can
        # be reporting noise. Require >0.2 percentage points before persisting a
        # settled BUY/SELL label; the timeline applies the same threshold when
        # repairing older rows.
        soc_rising = float(soc_end) > float(soc_start) + 0.2
        soc_falling = float(soc_end) < float(soc_start) - 0.2
    except (TypeError, ValueError):
        soc_known = False
        soc_rising = soc_falling = False

    # A real stored-energy export must be confirmed by a falling SoC. This keeps
    # PV-only export (or a transient meter sign) out of the historical SELL label.
    if discharging and exporting and (not soc_known or soc_falling):
        return "SELL"
    # Likewise, importing while the battery is pinned at its floor is ordinary
    # grid-backed household operation, not a confirmed BUY interval.
    if charging and importing and (not soc_known or soc_rising):
        return "BUY"
    if importing:
        return "RETAIN"          # grid covering load; battery held
    return "IDLE"                # PV-driven / neutral


def _append_history(
        result, *, batt_soc, applied_setpoint, today_actuals,
        realized_power=None, now=None) -> None:
    """Append one analytics-ready record per optimizer cycle to a per-day NDJSON
    file (one JSON object per line) under HISTORY_DIR.

    The ``mode``/``setpoint`` fields are the decision being applied this cycle;
    the ``*_w`` power fields are the *realized* steady-state power measured at the
    start of the cycle (i.e. the outcome of the previous decision), so plan-vs-
    actual analysis is clean. Best-effort — any failure is logged and ignored so
    it can never affect ESS control.
    """
    import os
    import json
    from datetime import datetime as _dt

    try:
        history_dir = retrieve_setting('HISTORY_DIR') or 'data/history'
        os.makedirs(history_dir, exist_ok=True)

        now = now or _dt.now().astimezone()
        sched0 = (result.get('schedule') or [{}])[0]
        act = today_actuals or {}
        rp = realized_power or {}

        def _num(value):
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        def _int(value):
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        def _slot_day(slot):
            try:
                slot_time = slot.get('time')
                return (slot_time.date() if hasattr(slot_time, 'date')
                        else _dt.fromisoformat(str(slot_time).replace('Z', '+00:00')).date())
            except (TypeError, ValueError):
                return None

        # Forecast net € over the planned horizon (profit positive), so we can
        # later compare it against the realised net and learn the optimizer's
        # bias. Excludes stored PV surplus (it isn't sold, so it isn't realised
        # revenue) to stay comparable with grid-measured actuals.
        f_imp_cost = f_exp_rev = 0.0
        today_f_imp_cost = today_f_exp_rev = 0.0
        export_value_known = today_export_value_known = True
        slot_duration_h = _num(result.get('slot_duration_h')) or 0.25
        for s in (result.get('schedule') or []):
            try:
                fraction = slot_remaining_fraction(
                    s, as_of=now, default_duration_h=slot_duration_h)
                if fraction <= 0.0:
                    continue
                g = float(s.get('grid_energy') or 0.0) * fraction
                b = float(s.get('price') or 0.0)
                rate = s.get('sell', b)
                sl = float(rate) if rate is not None and s.get('export_price_available', True) else None
            except (TypeError, ValueError):
                continue
            stored = (str(s.get('reason_code', '')).startswith('PV_SURPLUS')
                      and float(s.get('soc_start') or 0.0) < 99.0)
            if stored:
                continue
            if g > 0:
                f_imp_cost += g * b
                if _slot_day(s) == now.date():
                    today_f_imp_cost += g * b
            elif g < 0:
                is_today = _slot_day(s) == now.date()
                if sl is None:
                    export_value_known = False
                    if is_today:
                        today_export_value_known = False
                    continue
                f_exp_rev += -g * sl
                if is_today:
                    today_f_exp_rev += -g * sl
        plan_horizon_net_eur = round(f_exp_rev - f_imp_cost, 4) if export_value_known else None

        # Realised net so far today (profit positive) = export reward - import cost.
        _exp_rev = _num(act.get('exp_rev')) or 0.0
        _imp_cost = _num(act.get('imp_cost')) or 0.0
        realized_net_eur = round(_exp_rev - _imp_cost, 4)
        plan_today_remaining_net_eur = (
            round(today_f_exp_rev - today_f_imp_cost, 4) if today_export_value_known else None
        )
        forecast_day_net_eur = (
            round(realized_net_eur + plan_today_remaining_net_eur, 4)
            if plan_today_remaining_net_eur is not None else None
        )

        # Actual PV produced so far today (kWh) from the two MPPT daily yields.
        pv_actual_today_kwh = round((_num(STATE.get('c1_daily_yield')) or 0.0)
                                    + (_num(STATE.get('c2_daily_yield')) or 0.0), 3)
        load_actual_today_wh = _num(STATE.get('consumption_total_cumulative'))

        # Midnight rollover guard. The Tibber daily counters reset promptly at 00:00,
        # but the Victron MPPT daily-yield and consumption counters can lag a cycle,
        # carrying yesterday's full-day totals into the first record of the new day.
        # Two deterministic corrections (no effect on control — logging only):
        #   * PV cannot be produced before dawn, so any pre-dawn yield is a stale
        #     counter -> 0.
        #   * If the day's grid import has just reset (~0) while the consumption
        #     counter still shows a full day's accumulation, it's stale -> 0.
        fresh_day = (_num(act.get('imp_kwh')) or 0.0) < 0.1
        if now.hour < PV_DAYLIGHT_START_H and pv_actual_today_kwh > 0.5:
            pv_actual_today_kwh = 0.0
        if fresh_day and (load_actual_today_wh or 0.0) > 2000.0:
            load_actual_today_wh = 0.0

        # Decompose raw AC-out using the evcharger Ac/Power reading only when the
        # independently updated measurements are fresh and physically coherent.
        _ev_w = _num(rp.get('ev_w'))
        _load_w = _num(rp.get('load_w'))
        _ev_meter_available = rp.get('ev_meter_available')
        if _ev_meter_available is None:
            _ev_meter_available = 'ev_w' in rp and rp.get('ev_w') is not None
        _ev_meter_fresh = rp.get('ev_meter_fresh', True)
        _base_load_w, _load_decomposition = _classify_cycle_load(
            _load_w, _ev_w, meter_available=bool(_ev_meter_available),
            meter_fresh=bool(_ev_meter_fresh))

        record = {
            "ts": now.isoformat(),
            "kind": "cycle",
            "device_constraints": result.get('device_constraints') or {},
            "device_discharge_block": result.get('device_discharge_block'),
            "optimizer_mode": result.get('optimizer_mode') or OPTIMIZER_MODE,
            "active_strategy": result.get('strategy'),
            "controller_authority": result.get('controller_authority') or 'optimizer',
            "control_suppressed": bool(result.get('control_suppressed', False)),
            "soc": batt_soc,
            "control_action": result.get('control_action'),
            # What the system was actually doing (from live flow) when this record
            # was written — equals control_action in steady state, differs across a
            # transition while the prior decision's power is still settling.
            "realized_action": _realized_action(rp.get('grid_w'), rp.get('batt_w')),
            "mode": result.get('mode'),
            "reason_code": result.get('reason_code'),
            "price_buy": result.get('current_price'),
            "price_sell": (sched0.get('sell') if sched0.get('export_price_available', True) else None),
            "applied_setpoint_w": applied_setpoint,
            "limit_feed_in": result.get('limit_feed_in'),
            "min_soc_reserve": current_min_soc_reserve(),
            # Realized power (W) measured at cycle start = outcome of prior decision.
            "grid_w": _num(rp.get('grid_w')),
            "pv_w": _num(rp.get('pv_w')),
            "load_w": _num(rp.get('load_w')),
            "batt_w": _num(rp.get('batt_w')),
            # EV charge draw and EV-excluded house ("base") load. load_w is the raw
            # AC-out reading with the EV charger booked inside it; base_load_w is
            # what the optimizer should learn as the home's own consumption. Both
            # are additive — load_w is untouched so nothing downstream breaks.
            "ev_w": _ev_w,
            "base_load_w": _base_load_w,
            "load_decomposition_quality": _load_decomposition,
            # Daily ABB-meter counter captured alongside the cycle so the EV
            # total survives rollover even if one or more slot settlements are
            # missing after downtime.
            "ev_actual_today_kwh": _num(STATE.get('ev_today_kwh')),
            # Forecast context.
            "pv_remaining_wh": STATE.get('pv_projected_remaining'),
            "pv_tomorrow_wh": STATE.get('pv_projected_tomorrow'),
            "pv_forecast_today_date": STATE.get('pv_projected_today_date'),
            "pv_forecast_tomorrow_date": STATE.get('pv_projected_tomorrow_date'),
            "pv_forecast_updated_at": STATE.get('pv_forecast_updated_at'),
            "pv_forecast_update_status": STATE.get('pv_forecast_update_status'),
            "pv_actual_quality": STATE.get('pv_actual_quality'),
            "pv_actual_raw_kwh": _num(STATE.get('pv_actual_raw_kwh')),
            "pv_actual_effective_kwh": _num(STATE.get('pv_actual_effective_kwh')),
            # Forecast vs actual (for learning VRM/optimizer bias over time).
            "pv_forecast_today_kwh": _num(STATE.get('pv_projected_today')),
            "pv_actual_today_kwh": pv_actual_today_kwh,
            "load_forecast_today_wh": _num(STATE.get('consumption_total_projected')),
            "load_actual_today_wh": load_actual_today_wh,
            "plan_horizon_net_eur": plan_horizon_net_eur,
            # Intraday forecast of today's final settled net (profit positive).
            # This deliberately excludes tomorrow even when its prices are already
            # present in the optimizer horizon, so snapshots remain comparable.
            "plan_today_remaining_net_eur": plan_today_remaining_net_eur,
            # Persist the two components as well as their net so future
            # calibration can distinguish optimistic export from understated
            # import instead of guessing from a single combined value.
            "forecast_remaining_import_cost_eur": round(today_f_imp_cost, 4),
            "forecast_remaining_export_reward_eur": round(today_f_exp_rev, 4) if today_export_value_known else None,
            "forecast_day_net_eur": forecast_day_net_eur,
            "realized_net_eur": realized_net_eur,
            "planned_ev_kwh": _num(sched0.get('planned_ev_kwh')) or 0.0,
            "non_ev_load_forecast_kwh": _num(sched0.get('non_ev_load_kwh')),
            "ev_target_kw": _num(sched0.get('ev_target_kw')) or 0.0,
            "ev_supply": sched0.get('ev_supply'),
            "ev_tentative": bool(sched0.get('ev_tentative', False)),
            # Running daily actuals (reset by Tibber at midnight).
            "day_import_kwh": act.get('imp_kwh'),
            "day_import_cost": act.get('imp_cost'),
            "day_export_kwh": act.get('exp_kwh'),
            "day_export_reward": act.get('exp_rev'),
        }
        adaptive_policy = result.get('adaptive_policy') or {}
        if adaptive_policy:
            record.update({
                "adaptive_policy_selected": adaptive_policy.get('selected'),
                "adaptive_policy_reason_code": adaptive_policy.get('reason_code'),
                "adaptive_trade_hurdle_eur": _num(
                    adaptive_policy.get('trade_hurdle_eur')),
                "adaptive_trade_incremental_benefit_eur": _num(
                    adaptive_policy.get('trade_incremental_benefit_eur')),
                "adaptive_candidate_scores": adaptive_policy.get('candidates'),
            })
        winter_policy = result.get('winter_policy') or {}
        if winter_policy:
            record.update({
                "winter_policy_selected": winter_policy.get('selected_candidate'),
                "winter_policy_reason_code": winter_policy.get('reason_code'),
                "winter_next_replenishment": winter_policy.get(
                    'next_replenishment_time'),
                "winter_required_house_kwh": _num(
                    winter_policy.get('forecast_house_energy_required_kwh')),
                "winter_uncertainty_kwh": _num(
                    winter_policy.get('uncertainty_allowance_kwh')),
                "winter_protected_soc": _num(
                    winter_policy.get('protected_soc_percent')),
                "winter_exceptional_spread_eur_per_kwh": _num(
                    winter_policy.get('exceptional_spread_eur_per_kwh')),
                "winter_incremental_benefit_eur": _num(
                    winter_policy.get('expected_incremental_benefit_eur')),
                "winter_warning": winter_policy.get('warning'),
            })
        guardrails = result.get('optimizer_guardrails') or {}
        record.update({
            "battery_cost_basis_eur_per_dc_kwh": _num(
                guardrails.get('cost_basis_eur_per_dc_kwh')),
            "battery_cost_basis_sell_floor": _num(
                guardrails.get('cost_basis_sell_floor')),
            "battery_initial_protected_soc": _num(
                guardrails.get('initial_protected_soc')),
        })
        weather_summary = (result.get('weather_context') or {}).get('summary') or {}
        if weather_summary:
            record.update({
                "weather_source": weather_summary.get("source"),
                "weather_fetched_at": weather_summary.get("fetched_at"),
                "weather_hvac_apply": weather_summary.get("hvac_apply"),
                "weather_pv_apply": weather_summary.get("pv_apply"),
                "weather_load_adj_today_kwh": weather_summary.get("load_adj_today_kwh"),
                "weather_max_temp_c": weather_summary.get("max_temp_c"),
                "weather_pv_shadow_abs_delta_kwh": weather_summary.get("pv_shadow_abs_delta_kwh"),
                # Live-PV nowcast audit.  These fields make a future forecast
                # revision explainable after the volatile in-memory context has
                # moved on, especially when a provisional low PV observation was
                # intentionally suppressed rather than acted upon.
                "pv_nowcast_applied": _is_truthy(
                    weather_summary.get("pv_nowcast_applied"), False),
                "pv_nowcast_source": weather_summary.get("pv_nowcast_source"),
                "pv_nowcast_decision": weather_summary.get("pv_nowcast_decision"),
                "pv_nowcast_anchor_kwh": _num(
                    weather_summary.get("pv_nowcast_anchor_kwh")),
                "pv_nowcast_live_slot_kwh": _num(
                    weather_summary.get("pv_nowcast_live_slot_kwh")),
                "pv_nowcast_recent_slot_kwh": _num(
                    weather_summary.get("pv_nowcast_recent_slot_kwh")),
                "pv_nowcast_drop_ratio": _num(
                    weather_summary.get("pv_nowcast_drop_ratio")),
                "pv_nowcast_drop_state": weather_summary.get("pv_nowcast_drop_state"),
                "pv_nowcast_drop_confirmed": _is_truthy(
                    weather_summary.get("pv_nowcast_drop_confirmed"), False),
                "pv_nowcast_drop_evidence": weather_summary.get(
                    "pv_nowcast_drop_evidence"),
                "pv_nowcast_drop_samples": _int(
                    weather_summary.get("pv_nowcast_drop_samples")),
                "pv_nowcast_drop_observed_at": _num(
                    weather_summary.get("pv_nowcast_drop_observed_at")),
                "pv_nowcast_downward_weight_cap": _num(
                    weather_summary.get("pv_nowcast_downward_weight_cap")),
                "pv_nowcast_delta_kwh": _num(
                    weather_summary.get("pv_nowcast_delta_kwh")),
                "pv_nowcast_slots": _int(weather_summary.get("pv_nowcast_slots")),
                "pv_nowcast_raised_slots": _int(
                    weather_summary.get("pv_nowcast_raised_slots")),
                "pv_nowcast_lowered_slots": _int(
                    weather_summary.get("pv_nowcast_lowered_slots")),
                "pv_forecast_stage": weather_summary.get("pv_forecast_stage"),
                "pv_nowcast_pipeline_version": weather_summary.get(
                    "pv_nowcast_pipeline_version"),
                "pv_nowcast_selected_branch": weather_summary.get(
                    "pv_nowcast_selected_branch"),
            })
        hvac_context = result.get("onecta_hvac") or {}
        hvac_summary = hvac_context.get("summary") or {}
        record.update({
            "hvac_onecta_enabled": bool(hvac_context.get("enabled", False)),
            "hvac_onecta_available": bool(hvac_context.get("available", False)),
            "hvac_onecta_fresh": bool(hvac_context.get("fresh", False)),
            "hvac_onecta_fetched_at": hvac_context.get("fetched_at"),
            "hvac_onecta_source_updated_at": hvac_context.get(
                "source_updated_at"
            ),
            "hvac_onecta_today_kwh": _num(
                hvac_summary.get("today_total_kwh")
            ),
            "hvac_onecta_today_cooling_kwh": _num(
                hvac_summary.get("today_cooling_kwh")
            ),
            "hvac_onecta_today_heating_kwh": _num(
                hvac_summary.get("today_heating_kwh")
            ),
            "hvac_onecta_powered_units": int(
                hvac_summary.get("powered_units") or 0
            ),
            "hvac_onecta_modes": hvac_summary.get("powered_modes") or [],
        })
        appliance_context = result.get('appliance_reservations') or {}
        record.update({
            "appliance_reservations_enabled": bool(
                appliance_context.get("enabled", False)),
            "appliance_reserved_kwh": _num(
                appliance_context.get("reserved_kwh")) or 0.0,
            "appliance_reserved_devices": appliance_context.get("devices") or [],
            "appliance_active_reservations": int(
                appliance_context.get("active_reservations") or 0),
        })
        ev_context = result.get('ev_smart_charge') or {}
        record.update({
            "ev_smart_charge_enabled": bool(ev_context.get('enabled', False)),
            "ev_smart_charge_apply": bool(ev_context.get('apply', False)),
            "ev_smart_charge_status": ev_context.get('status'),
            "ev_smart_charge_job_id": ev_context.get('job_id'),
            "ev_smart_charge_planned_kwh": _num(
                ev_context.get('planned_ev_kwh')) or 0.0,
        })

        _hist.append(now.date(), record, history_dir)
    except Exception as e:
        logging.warning(f"AI_ESS: Failed to append history record: {e}")


# Snapshot of the previous cycle (prediction + counters) used to settle each slot.
_LAST_SLOT_PATH = '/dev/shm/cerbo_ai_last_slot.json'


def _settle_prior_slot(
    result,
    *,
    batt_soc,
    today_actuals,
    now=None,
    realized_power=None,
) -> None:
    """At each quarter-hour boundary, write one ``kind: "settlement"`` record to
    the same daily NDJSON pairing the prediction we made for the slot that just
    closed with what ACTUALLY happened (derived by diffing the cumulative daily
    counters). Handles the midnight counter reset and service gaps.

    Exactly ONE settlement is emitted per closed 15-min slot: if a second optimizer
    cycle fires within the same slot (a manual replan or the daily price re-optimize),
    it does not write another settlement or advance the snapshot. This keeps the
    summed per-slot ledger reconciled to the cumulative counters — otherwise a
    mid-slot counter jump gets split across sub-intervals or dropped entirely.
    Best-effort — any failure is logged and never affects ESS control.
    """
    import os
    import json
    from datetime import datetime as _dt

    try:
        history_dir = retrieve_setting('HISTORY_DIR') or 'data/history'
        os.makedirs(history_dir, exist_ok=True)
        now = now or _dt.now().astimezone()
        cur_slot = int(now.timestamp()) // 900
        act = today_actuals or {}

        def _f(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        ev_meter_available = (
            STATE.has('tesla_charge_energy_forward')
            if hasattr(STATE, 'has') else STATE.get('tesla_charge_energy_forward') is not None
        )
        cur = {
            'ts': now.isoformat(),
            'day_import_kwh': _f(act.get('imp_kwh')),
            'day_import_cost': _f(act.get('imp_cost')),
            'day_export_kwh': _f(act.get('exp_kwh')),
            'day_export_reward': _f(act.get('exp_rev')),
            'soc': _f(batt_soc),
            'pv_kwh': (_f(STATE.get('c1_daily_yield')) or 0.0) + (_f(STATE.get('c2_daily_yield')) or 0.0),
            # Cumulative actual house consumption (Wh) so the settlement can diff it
            # into a clean per-slot actual load (forecast-vs-actual analysis / charts).
            # Read from STATE here (this function has no cycle-record locals); _diff
            # turns a midnight counter reset into None, same as the other counters.
            'load_actual_wh': _f(STATE.get('consumption_total_cumulative')),
            # Lifetime EV-charge energy (kWh) straight from the evcharger meter's
            # Ac/Energy/Forward totalizer — the bus source of truth. Diffed below
            # into this slot's ev_charge_kwh. Monotonic; a meter reset/replacement
            # makes _diff() return None rather than a bogus negative.
            'ev_energy_fwd_kwh': (
                _f(STATE.get('tesla_charge_energy_forward')) if ev_meter_available else None
            ),
            'ev_meter_available': ev_meter_available,
            # Vehicle SoC is supporting context only; delivered energy always
            # comes from the ABB meter because Tesla SoC is rounded/modelled.
            'ev_soc': _f(STATE.get('tesla_soc')),
            'slot_key': cur_slot,
            'grid_updated_at': (STATE.get('tibber_last_update_source')
                                or STATE.get('tibber_last_update')),
        }
        sched0 = (result.get('schedule') or [{}])[0]
        settlement_weather = result.get('weather_context') or {}
        weather_slots = settlement_weather.get('slots') or {}
        weather_summary = settlement_weather.get('summary') or {}

        def _slot_weather(slot):
            try:
                key = slot.get('time').isoformat()
            except AttributeError:
                key = slot.get('time')
            return weather_slots.get(key) or {}

        w0 = _slot_weather(sched0)
        cur['prediction'] = {
            'device_constraints': result.get('device_constraints') or {},
            'device_discharge_block': result.get('device_discharge_block'),
            'control_action': result.get('control_action'),
            # Store the original planner explanation with the slot snapshot.
            # A closed Timeline row should retain why the optimizer selected the
            # action; settlement replaces the forecast numbers, not that context.
            'reason': sched0.get('reason') or result.get('reason'),
            'reason_code': sched0.get('reason_code') or result.get('reason_code'),
            'predicted_grid_kwh': _f(sched0.get('grid_energy')),
            'price_buy': _f(sched0.get('price')),
            'price_sell': (_f(sched0.get('sell'))
                           if sched0.get('export_price_available', True) else None),
            'export_price_available': sched0.get('export_price_available', True),
            # Per-slot PV and load the optimizer forecast for this slot, so each
            # settlement pairs prediction vs actual for PV and consumption too.
            'predicted_pv_kwh': _f(sched0.get('pv')),
            'predicted_load_kwh': _f(sched0.get('load')),
            'predicted_ev_charge_kwh': _f(sched0.get('planned_ev_kwh')),
            'predicted_non_ev_load_kwh': _f(sched0.get('non_ev_load_kwh')),
            'ev_target_kw': _f(sched0.get('ev_target_kw')),
            'ev_supply': sched0.get('ev_supply'),
            'ev_tentative': bool(sched0.get('ev_tentative', False)),
            'temp_forecast_c': _f(w0.get('temp_forecast_c')),
            'gti_forecast_wm2': _f(w0.get('gti_forecast_wm2')),
            'cloud_forecast_pct': _f(w0.get('cloud_forecast_pct')),
            'weather_load_adj_kwh': _f(w0.get('weather_load_adj_kwh')),
            'weather_pv_shadow_kwh': _f(w0.get('weather_pv_shadow_kwh')),
            'baseline_load_forecast_kwh': _f(w0.get('baseline_load_kwh')),
            'weather_load_shadow_kwh': _f(w0.get('weather_load_shadow_kwh')),
            'final_load_forecast_kwh': _f(w0.get('final_load_forecast_kwh')),
            'baseline_pv_forecast_kwh': _f(w0.get('baseline_pv_kwh')),
            'final_pv_forecast_kwh': _f(w0.get('final_pv_forecast_kwh')),
            # These are the only PV comparison fields suitable for validation:
            # both forecast branches have already passed through the same
            # confidence-qualified live-nowcast stage.
            'final_baseline_pv_forecast_kwh': _f(
                w0.get('final_baseline_pv_forecast_kwh')),
            'final_weather_pv_shadow_kwh': _f(
                w0.get('final_weather_pv_shadow_kwh')),
            'pv_forecast_stage': weather_summary.get('pv_forecast_stage'),
            'pv_nowcast_pipeline_version': weather_summary.get(
                'pv_nowcast_pipeline_version'),
            'pv_nowcast_selected_branch': weather_summary.get(
                'pv_nowcast_selected_branch'),
            'weather_hvac_apply': bool(weather_summary.get('hvac_apply')),
            'weather_pv_apply': bool(weather_summary.get('pv_apply')),
        }

        prev = None
        try:
            with open(_LAST_SLOT_PATH) as fh:
                prev = json.load(fh)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            prev = None

        # A second cycle within the SAME slot: leave the slot-start snapshot in place so
        # the eventual settlement diffs the FULL slot, and emit nothing now.
        if prev is not None and int(_dt.fromisoformat(prev['ts']).timestamp()) // 900 == cur_slot:
            return

        if prev:
            same_day = (_dt.fromisoformat(prev['ts']).astimezone(AMSTERDAM).date()
                        == now.astimezone(AMSTERDAM).date())

            def _diff(key, *, signed=False):
                a, b = cur.get(key), prev.get(key)
                if a is None or b is None or (signed and not same_day):
                    return None
                d = a - b
                if signed:
                    return d
                return d if d >= -1e-6 else None   # negative => midnight reset, unknown

            slot_h = float(result.get('slot_duration_h') or 0.25)
            try:
                gap_s = (now - _dt.fromisoformat(prev['ts'])).total_seconds()
            except Exception:
                gap_s = None
            incomplete = (gap_s is None) or (gap_s > slot_h * 3600 * 1.6)
            from lib.settlement_quality import timestamp_fresh, interval_issue
            grid_fresh = timestamp_fresh(cur.get('grid_updated_at'), now)
            previous_fresh = timestamp_fresh(prev.get('grid_updated_at'), _dt.fromisoformat(prev['ts']))
            grid_quality = 'measured' if grid_fresh and previous_fresh else (
                'recovery' if grid_fresh else 'stale')

            imp_kwh, exp_kwh = _diff('day_import_kwh'), _diff('day_export_kwh')

            def _money_diff(key, kwh):
                """Signed cost/reward delta, trusted only alongside its kWh delta.

                Tibber's daily counters do not all reset at the same moment. The
                first cycle after midnight can still carry yesterday's cost total,
                so the next diff would book minus a whole day's cost as one slot.
                Reject the money delta when the paired energy counter reset, or
                when it is larger than any price could explain for that energy.
                """
                d = _diff(key, signed=True)
                if d is None or kwh is None:
                    return None
                if abs(d) > kwh * _MAX_ABS_PRICE_EUR_KWH + _MONEY_DELTA_TOLERANCE_EUR:
                    return None
                return d

            imp_cost = _money_diff('day_import_cost', imp_kwh)
            exp_rev = _money_diff('day_export_reward', exp_kwh)
            pv_kwh = _diff('pv_kwh')
            load_act_wh = _diff('load_actual_wh')   # cumulative Wh delta -> per-slot load
            if load_act_wh is None:
                load_meter_quality = 'counter_reset_or_missing'
            elif incomplete or gap_s is None or gap_s <= 0:
                load_meter_quality = 'incomplete_interval'
            else:
                max_load_delta_wh = (
                    _SITE_MAX_LOAD_KW * 1000.0 * gap_s / 3600.0 * _METER_DELTA_MARGIN
                    + _METER_DELTA_RESOLUTION_KWH * 1000.0
                )
                load_meter_quality = (
                    'implausible_delta' if load_act_wh > max_load_delta_wh else 'measured'
                )
            ev_kwh = None
            if not prev.get('ev_meter_available') or not cur.get('ev_meter_available'):
                ev_meter_quality = 'missing_endpoint'
            elif incomplete or gap_s is None or gap_s <= 0:
                ev_meter_quality = 'incomplete_interval'
            else:
                raw_ev_delta = _diff('ev_energy_fwd_kwh')
                if raw_ev_delta is None:
                    ev_meter_quality = 'counter_reset'
                else:
                    raw_ev_delta = max(0.0, raw_ev_delta)  # tolerate sub-micro kWh counter noise
                    max_ev_delta = (
                        _EV_CHARGER_MAX_KW * gap_s / 3600.0 * _METER_DELTA_MARGIN
                        + _METER_DELTA_RESOLUTION_KWH
                    )
                    if raw_ev_delta > max_ev_delta:
                        ev_meter_quality = 'implausible_delta'
                    else:
                        ev_kwh = raw_ev_delta
                        ev_meter_quality = 'measured'
            soc_start, soc_end = prev.get('soc'), cur.get('soc')
            soc_delta = (soc_end - soc_start) if (soc_start is not None and soc_end is not None) else None
            quality_issue = interval_issue({
                'slot_start': prev['ts'], 'slot_end': now.isoformat(),
                'slot_duration_h': slot_h, 'incomplete': incomplete,
                'grid_meter_quality': grid_quality,
                'soc_start': soc_start, 'soc_end': soc_end,
                'actual_import_kwh': imp_kwh, 'actual_export_kwh': exp_kwh,
            }, capacity_kwh=_get_float_setting('BATTERY_CAPACITY_KWH', 45.0),
                max_battery_kw=max(_get_float_setting('ESS_MAX_CHARGE_KW', 16.0),
                                   _get_float_setting('ESS_MAX_DISCHARGE_KW', 16.0)),
                max_grid_kw=max(_get_float_setting('ESS_MAX_GRID_IMPORT_KW', 17.0),
                               _get_float_setting('ESS_MAX_GRID_EXPORT_KW', 16.0)))
            if quality_issue:
                incomplete = True
                imp_kwh = exp_kwh = imp_cost = exp_rev = None
                pv_kwh = load_act_wh = ev_kwh = None
                load_meter_quality = ev_meter_quality = 'incomplete_interval'

            ev_soc_start, ev_soc_end = prev.get('ev_soc'), cur.get('ev_soc')
            actual_net = (exp_rev - imp_cost) if (exp_rev is not None and imp_cost is not None) else None
            actual_load_kwh = load_act_wh / 1000.0 if load_act_wh is not None else None
            ev_attribution = attribute_ev_grid_cost(
                ev_charge_kwh=ev_kwh,
                site_load_kwh=(
                    actual_load_kwh if load_meter_quality == 'measured' else None
                ),
                site_import_kwh=imp_kwh,
                site_import_cost_eur=imp_cost,
            )
            ev_average_kw = (
                ev_kwh / (gap_s / 3600.0)
                if ev_kwh is not None and gap_s is not None and gap_s > 0
                else None
            )

            pred = prev.get('prediction') or {}
            # A power-flow classification is useful diagnostic evidence, but it
            # is not a controller instruction. Victron may briefly charge at its
            # reserve floor while the optimizer has deliberately instructed
            # RETAIN, and may export PV while it has deliberately instructed
            # IDLE. Keep the evidence separately rather than relabelling the
            # action that governed the closed slot.
            observed_power_action = None
            if realized_power is not None:
                observed_power_action = _realized_action(
                    (realized_power or {}).get('grid_w'),
                    (realized_power or {}).get('batt_w'),
                    soc_start=soc_start,
                    soc_end=soc_end,
                )
            pg = pred.get('predicted_grid_kwh')
            pbuy = pred.get('price_buy') or 0.0
            psell = pred.get('price_sell') if pred.get('price_sell') is not None else pbuy
            predicted_net = None
            if pg is not None:
                # +export revenue (pg<0) / -import cost (pg>0)
                predicted_net = (
                    None if pg < 0 and not pred.get("export_price_available", True)
                    else -pg * (psell if pg < 0 else pbuy)
                )

            # Update the persisted battery cost-basis from this slot's measured
            # outcome (grid-charge raises it, PV-charge dilutes it). The optimizer
            # reads it next cycle so it won't sell stored energy below cost.
            # Best-effort: never let an accounting error affect ESS control.
            cost_basis_now = None
            try:
                from lib import ess_cost_basis
                if not incomplete and soc_start is not None and soc_end is not None:
                    cb = ess_cost_basis.update_from_slot(
                        soc_start=soc_start,
                        soc_end=soc_end,
                        capacity_kwh=_get_float_setting('BATTERY_CAPACITY_KWH', 45.0),
                        import_kwh=imp_kwh or 0.0,
                        pv_kwh=pv_kwh or 0.0,
                        price_buy=pbuy,
                        charge_efficiency=_get_float_setting('AC_DC_CHARGE_EFFICIENCY', 0.96),
                    )
                    cost_basis_now = cb.get('basis')
            except Exception as e:
                logging.warning(f"AI_ESS: cost-basis update failed: {e}")

            settlement = {
                'ts': now.isoformat(),
                'kind': 'settlement',
                'slot_duration_h': slot_h,
                'grid_meter_quality': grid_quality,
                'quality_issue': quality_issue,
                'grid_updated_at_start': prev.get('grid_updated_at'),
                'grid_updated_at_end': cur.get('grid_updated_at'),
                'slot_start': prev.get('ts'),
                'slot_end': now.isoformat(),
                'incomplete': incomplete,
                'predicted_control_action': pred.get('control_action'),
                'predicted_reason': pred.get('reason'),
                'predicted_reason_code': pred.get('reason_code'),
                # This is the optimizer instruction applied to the closed slot.
                # It remains the Timeline label; the physical-flow estimate below
                # is retained only for diagnostics.
                'actual_control_action': pred.get('control_action'),
                'observed_power_action': observed_power_action,
                'predicted_grid_kwh': pg,
                'predicted_net_eur': round(predicted_net, 4) if predicted_net is not None else None,
                'actual_import_kwh': round(imp_kwh, 3) if imp_kwh is not None else None,
                'actual_export_kwh': round(exp_kwh, 3) if exp_kwh is not None else None,
                'actual_cost': round(imp_cost, 4) if imp_cost is not None else None,
                'actual_reward': round(exp_rev, 4) if exp_rev is not None else None,
                'actual_net_eur': round(actual_net, 4) if actual_net is not None else None,
                'actual_pv_kwh': round(pv_kwh, 3) if pv_kwh is not None else None,
                'actual_load_kwh': round(actual_load_kwh, 3) if actual_load_kwh is not None else None,
                # EV charge energy this slot, and the EV-excluded base load the
                # forecaster should learn. base = total - EV, clamped >= 0 so a
                # measurement mismatch can never make base negative. actual_load_kwh
                # is left intact (total site load) for accounting/charts.
                'ev_charge_kwh': round(ev_kwh, 3) if ev_kwh is not None else None,
                'ev_average_kw': (
                    round(ev_average_kw, 3) if ev_average_kw is not None else None
                ),
                'ev_soc_start': ev_soc_start,
                'ev_soc_end': ev_soc_end,
                **ev_attribution,
                'base_load_kwh': (
                    round(max(0.0, actual_load_kwh - ev_kwh), 3)
                    if actual_load_kwh is not None and ev_kwh is not None
                    and load_meter_quality == 'measured' else None
                ),
                'ev_meter_quality': ev_meter_quality,
                'load_meter_quality': load_meter_quality,
                'predicted_pv_kwh': pred.get('predicted_pv_kwh'),
                'predicted_load_kwh': pred.get('predicted_load_kwh'),
                'predicted_ev_charge_kwh': pred.get('predicted_ev_charge_kwh'),
                'predicted_non_ev_load_kwh': pred.get('predicted_non_ev_load_kwh'),
                'ev_target_kw': pred.get('ev_target_kw'),
                'ev_supply': pred.get('ev_supply'),
                'ev_tentative': pred.get('ev_tentative'),
                'temp_forecast_c': pred.get('temp_forecast_c'),
                'gti_forecast_wm2': pred.get('gti_forecast_wm2'),
                'cloud_forecast_pct': pred.get('cloud_forecast_pct'),
                'weather_load_adj_kwh': pred.get('weather_load_adj_kwh'),
                'weather_pv_shadow_kwh': pred.get('weather_pv_shadow_kwh'),
                'baseline_load_forecast_kwh': pred.get('baseline_load_forecast_kwh'),
                'weather_load_shadow_kwh': pred.get('weather_load_shadow_kwh'),
                'final_load_forecast_kwh': pred.get('final_load_forecast_kwh'),
                'baseline_pv_forecast_kwh': pred.get('baseline_pv_forecast_kwh'),
                'final_pv_forecast_kwh': pred.get('final_pv_forecast_kwh'),
                'final_baseline_pv_forecast_kwh': pred.get(
                    'final_baseline_pv_forecast_kwh'),
                'final_weather_pv_shadow_kwh': pred.get(
                    'final_weather_pv_shadow_kwh'),
                'pv_forecast_stage': pred.get('pv_forecast_stage'),
                'pv_nowcast_pipeline_version': pred.get(
                    'pv_nowcast_pipeline_version'),
                'pv_nowcast_selected_branch': pred.get(
                    'pv_nowcast_selected_branch'),
                'weather_hvac_apply': pred.get('weather_hvac_apply'),
                'weather_pv_apply': pred.get('weather_pv_apply'),
                'soc_start': soc_start,
                'soc_end': soc_end,
                'soc_delta': round(soc_delta, 2) if soc_delta is not None else None,
                'price_buy': pred.get('price_buy'),
                'price_sell': pred.get('price_sell'),
                'cost_basis_eur_per_kwh': round(cost_basis_now, 4) if cost_basis_now is not None else None,
            }
            from lib.ess_execution import delivery_shortfall
            settlement['device_constraints_start'] = pred.get('device_constraints') or {}
            settlement['device_constraints_end'] = result.get('device_constraints') or {}
            warning = delivery_shortfall(settlement)
            settlement['execution_warning'] = warning
            if warning:
                logging.warning("AI_ESS: %s (slot %s, import %.3f kWh, SoC %s -> %s)",
                                warning, settlement['slot_start'], imp_kwh or 0.0,
                                soc_start, soc_end)
                result['execution_warning'] = warning
                result['reason'] = f"{result.get('reason', '')}. Previous interval: {warning}"
            _hist.append(now.date(), settlement, history_dir)

        # Persist this cycle's snapshot for the next settlement (atomic).
        tmp = _LAST_SLOT_PATH + '.tmp'
        with open(tmp, 'w') as fh:
            json.dump(cur, fh)
        os.replace(tmp, _LAST_SLOT_PATH)
    except Exception as e:
        logging.warning(f"AI_ESS: Failed to settle prior slot: {e}")


def update_grid_override(enabled, watts=None):
    """Serialize a manual ownership change with the optimizer's device writes."""
    from lib.victron_integration import grid_setpoint_writer, manual_grid_setpoint_active

    if not _AI_OPTIMIZER_LOCK.acquire(timeout=3):
        raise TimeoutError("Optimizer is busy. Try again after the current plan finishes.")
    try:
        with grid_setpoint_writer:
            was_manual = manual_grid_setpoint_active()
            if enabled and watts is not None:
                # The writer lock prevents another subsystem from publishing
                # between this command and recording its manual ownership.
                ac_power_setpoint(watts=str(float(watts)),
                                  override_ess_net_mettering=False, manual=True)
                STATE.set("manual_grid_setpoint_active", True)
                if not was_manual:
                    clear_victron_schedules()
            elif not enabled and was_manual:
                ac_power_setpoint(watts="0.0", override_ess_net_mettering=False, manual=True)
                STATE.set("manual_grid_setpoint_active", False)
            elif enabled and not was_manual:
                ac_power_setpoint(watts="0.0", override_ess_net_mettering=False)
            STATE.set("ai_ess_override_enabled", enabled)
            publish_message("Cerbomoticzgx/system/ai_ess_override_enabled",
                            message="True" if enabled else "False", retain=True)
            if enabled:
                STATE.set("ai_grid_assist", "off")
    finally:
        _AI_OPTIMIZER_LOCK.release()


def run_ai_optimizer(*, wait_timeout_s=0.0, before_run=None):
    """Run the optimizer as a single writer.

    Scheduled calls remain non-blocking. A deliberate UI transaction may wait
    briefly and provide ``before_run``; that callback executes only after this
    function owns the writer lock, so durable intent cannot change underneath
    another in-flight plan.
    """
    try:
        wait_s = max(0.0, float(wait_timeout_s or 0.0))
    except (TypeError, ValueError):
        wait_s = 0.0
    acquired = (
        _AI_OPTIMIZER_LOCK.acquire(timeout=wait_s)
        if wait_s > 0
        else _AI_OPTIMIZER_LOCK.acquire(blocking=False)
    )
    if not acquired:
        logging.info("AI_ESS: Optimization already running; skipping overlapping request.")
        return False
    try:
        if before_run is not None:
            before_run()
        _run_ai_optimizer_once()
        return True
    finally:
        _AI_OPTIMIZER_LOCK.release()


def _forecast_inputs_transiently_empty(now=None) -> bool:
    """Detect a partially reset forecast snapshot before dispatch.

    A short-lived GlobalState/VRM refresh gap can expose zero for every forecast
    field even though the previous plan was healthy.  That state must not be
    converted into a real optimizer plan.  A genuinely absent forecast (for
    example before the first VRM response) is left to the existing fallback
    behavior; this guard only fires when forecast keys are present and all of
    their values have simultaneously collapsed to zero.
    """
    now = now or _dt.now().astimezone()
    keys = (
        'pv_projected_remaining',
        'pv_projected_tomorrow',
        'consumption_total_projected',
        'pv_projected_today_date',
        'pv_forecast_updated_at',
    )
    has_key = getattr(STATE, 'has', None)
    present = [bool(has_key(key)) if callable(has_key) else STATE.get(key) is not None
               for key in keys]
    # Do not change the legacy fallback for installations which do not expose
    # one of these optional forecast fields at all. This guard is only for a
    # complete, but simultaneously zeroed, forecast snapshot.
    if not all(present[:3]):
        return False

    def _number(key):
        try:
            return float(STATE.get(key) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    all_zero = all(_number(key) <= 0.0 for key in keys[:3])
    if not all_zero:
        return False

    # A valid winter forecast can have zero PV, but a zero consumption forecast
    # at the same time is not a usable planning snapshot. The combination is
    # therefore rejected even when stale metadata still carries today's date.
    return True


def _run_ai_optimizer_once():
    """
    Runs the AI optimizer if enabled and applies the resulting plan to the
    Victron system (charge schedule, AC setpoint, grid-assist/retain, and
    negative-price feed-in protection).
    """
    if not _is_truthy(retrieve_setting('AI_POWERED_ESS_ALGORITHM'), False):
        return

    override_active = _ai_ess_override_on()
    grid_state = _grid_connection_state()
    control_suppression = (
        'grid_offline' if grid_state is False
        else 'manual_override' if override_active
        else None
    )
    control_allowed = control_suppression is None
    applied_control = False

    try:
        # 1. Retrieve data
        batt_soc = STATE.get('batt_soc')
        # STATE.get() returns 0 for both a missing key and a real 0%, so require
        # the SoC key itself to exist before treating 0 as a valid battery reading.
        soc_reporting = STATE.has('batt_soc') if hasattr(STATE, 'has') else batt_soc is not None
        if not soc_reporting or batt_soc is None:
            logging.warning("AI_ESS: Battery SoC not available yet. Skipping optimization.")
            return
        if _forecast_inputs_transiently_empty():
            logging.warning(
                "AI_ESS: Forecast inputs are temporarily empty; retaining the last validated plan."
            )
            STATE.set('pv_forecast_update_status', 'optimizer_skipped_empty')
            return

        # Snapshot the realized power NOW, before we apply this cycle's setpoint,
        # so the history record reflects the steady-state outcome of the prior
        # decision (not a just-applied/transient value).
        ev_meter_available = (
            STATE.has('tesla_power') if hasattr(STATE, 'has') else STATE.get('tesla_power') is not None
        )
        ev_power_updated_at = (
            STATE.get('tesla_power_updated_at')
            if hasattr(STATE, 'has') and STATE.has('tesla_power_updated_at') else None
        )
        try:
            ev_meter_fresh = (
                ev_power_updated_at is not None
                and 0.0 <= time.time() - float(ev_power_updated_at) <= 120.0
            )
        except (TypeError, ValueError):
            ev_meter_fresh = False
        realized_power = {
            'grid_w': STATE.get('ac_in_power'),
            'pv_w': STATE.get('pv_power'),
            'load_w': STATE.get('ac_out_power'),
            'batt_w': STATE.get('batt_power'),
            # Total EV power from the local meter. MQTT values are independently
            # updated, so _classify_cycle_load validates coherence before allowing
            # this sample to teach the base-load forecast.
            'ev_w': STATE.get('tesla_power') if ev_meter_available else None,
            'ev_meter_available': ev_meter_available,
            'ev_meter_fresh': ev_meter_fresh,
        }

        # The rate-conscious monitor normally keeps a <=19-minute snapshot. If
        # its refresh is in flight, wait only briefly for that single request.
        # Daikin latency/failure must never indefinitely delay critical ESS
        # control, and the context remains observational.
        try:
            from lib.onecta_monitor import hvac_context_for_optimizer
            onecta_hvac = hvac_context_for_optimizer()
        except Exception as error:
            logging.warning(
                "ONECTA: optimizer context unavailable; continuing without it: %s",
                error,
            )
            onecta_hvac = {
                "enabled": True,
                "available": False,
                "fresh": False,
                "last_error": type(error).__name__,
            }

        prices = get_all_price_points()
        if not prices:
            logging.warning("AI_ESS: No prices available.")
            return

        # 2. Build forecasts from available system data.
        # Normalise price slot starts for the PV forecast distribution.
        normalised_slots = []
        for p in prices:
            try:
                if math.isfinite(float(p['total'])):
                    normalised_slots.append({'start': _coerce_datetime(p['start']),
                                             'resolution': p.get('resolution'),
                                             'spot': exchange_price(p)})
            except (KeyError, TypeError, ValueError):
                continue
        normalised_slots.sort(key=lambda p: p['start'])
        slot_duration_h = price_interval_hours(normalised_slots)
        now_epoch = _dt.now(AMSTERDAM).timestamp()
        current_delivery = next((p for p in normalised_slots
                                 if 0 <= now_epoch - p['start'].timestamp()
                                 < slot_duration_h * 3600), None)
        if current_delivery is None:
            logging.warning("AI_ESS: Current delivery price unavailable.")
            return

        forecast_slots = _forecast_slots_for_optimizer(normalised_slots, slot_duration_h)
        pv_forecast = _build_pv_forecast_by_slot(forecast_slots, slot_duration_h)
        # Keep the learned/base PV branch before weather selection.  The
        # post-nowcast validation path below needs to compare this with the
        # weather shadow after *identical* live-nowcast treatment.
        baseline_pv_forecast = dict(pv_forecast)
        # Self-consumption: forecast house load per slot from VRM consumption
        # data shaped by a diurnal profile, so SoC predictions reflect real usage.
        load_forecast = _build_load_forecast_by_slot(forecast_slots, slot_duration_h)
        weather_context = {"available": False, "summary": {}, "slots": {}}
        try:
            from lib.weather import weather_context_for_slots
            weather_context = weather_context_for_slots(
                forecast_slots,
                slot_duration_h,
                load_forecast,
                pv_forecast,
            )
            if weather_context.get('available'):
                load_forecast = weather_context.get('load_forecast') or load_forecast
                pv_forecast = weather_context.get('pv_forecast') or pv_forecast
                _log_weather_context_once(weather_context.get('summary') or {})
        except Exception as e:
            logging.warning("Weather: shadow forecast skipped: %s", e)

        load_forecast, appliance_context = _apply_appliance_reservations_to_forecast(
            load_forecast,
            slot_duration_h=slot_duration_h,
        )

        pv_forecast = _apply_matched_pv_nowcast(
            baseline_pv_forecast,
            forecast_slots,
            weather_context,
            slot_duration_h,
        )
        if weather_context.get('available'):
            weather_slots = weather_context.setdefault('slots', {})
            for slot in forecast_slots:
                start = slot.get('start')
                if start is None:
                    continue
                row = weather_slots.setdefault(start.isoformat(), {})
                row['final_load_forecast_kwh'] = round(
                    max(0.0, float(load_forecast.get(start, 0.0) or 0.0)), 4)
                row['final_pv_forecast_kwh'] = round(
                    max(0.0, float(pv_forecast.get(start, 0.0) or 0.0)), 4)

        ev_soc = None
        if hasattr(STATE, 'has') and STATE.has('tesla_soc'):
            ev_soc = STATE.get('tesla_soc')
        elif not hasattr(STATE, 'has'):
            ev_soc = STATE.get('tesla_soc')
        load_forecast, ev_context = _apply_ev_smart_charge_to_forecast(
            load_forecast,
            pv_forecast,
            prices,
            slot_duration_h=slot_duration_h,
            current_soc=ev_soc,
            ess_soc=batt_soc,
        )

        # 3. Optimize
        ev_plan = ev_context.get('plan') or {}
        discharge_blocked_slots = {
            row.get('start') for row in (ev_plan.get('slots') or [])
            if row.get('start') and float(row.get('energy_kwh') or 0.0) > 0.0
        }
        allow_ev_from_ess = _is_truthy(
            retrieve_setting('EV_ALLOW_ESS_DISCHARGE'), False)
        if not ev_context.get('ess_overlay_applied') or allow_ev_from_ess:
            discharge_blocked_slots = set()
        from lib import ess_execution
        device_constraints = ess_execution.snapshot()
        device_block = ess_execution.discharge_block_reason(device_constraints, batt_soc)
        if device_block and forecast_slots:
            native_start = forecast_slots[0]['start']
            target_h = max(1.0, _get_float_setting('OPTIMIZER_SLOT_MINUTES', 15.0)) / 60.0
            subdivisions = max(1, int(round(slot_duration_h / target_h)))
            discharge_blocked_slots.update(
                native_start + _td_hours(index * slot_duration_h / subdivisions)
                for index in range(subdivisions))
            logging.warning("AI_ESS: %s; current interval planned without battery discharge.", device_block)
        if discharge_blocked_slots:
            result = optimize_schedule(
                batt_soc, prices, load_forecast, pv_forecast,
                discharge_blocked_slots=discharge_blocked_slots,
            )
        else:
            # Preserve the legacy four-argument contract exactly when EV smart
            # charging is disabled/idle or home-battery supply is explicitly
            # allowed. This also keeps external dry-run/test adapters compatible.
            result = optimize_schedule(batt_soc, prices, load_forecast, pv_forecast)
        if not result:
            if OPTIMIZER_MODE != 'winter':
                logging.warning("AI_ESS: Optimization failed or returned nothing.")
                return
            logging.error(
                "AI_ESS: Winter optimization failed; applying safe RETAIN and "
                "clearing retained charge schedules."
            )
            result = _winter_safe_retain_result(prices, slot_duration_h)
        if result.get('control_action') == 'SELL':
            start = current_delivery['start']
            if (_dt.now(AMSTERDAM).timestamp() >= start.timestamp() + slot_duration_h * 3600
                    or (uses_separate_export(start) and current_delivery['spot'] is None)):
                logging.warning("AI_ESS: No current export quote authorizes this SELL.")
                return
        # The startup selector is authoritative. Publishing this on every plan
        # makes the active engine observable without inferring it from behavior.
        result['optimizer_mode'] = OPTIMIZER_MODE
        result['device_constraints'] = device_constraints
        result['device_discharge_block'] = device_block
        if device_block:
            result['reason'] = f"{result.get('reason', '')}. {device_block}"
        result['onecta_hvac'] = onecta_hvac
        result['ev_smart_charge'] = ev_context
        _annotate_result_with_ev_plan(result, ev_context)
        STATE.set('ai_optimizer_mode', OPTIMIZER_MODE)
        if OPTIMIZER_MODE == 'winter':
            winter_policy = result.get('winter_policy') or {}
            STATE.set('ai_winter_candidate', winter_policy.get('selected_candidate'))
            STATE.set('ai_winter_protected_soc', winter_policy.get('protected_soc_percent'))
            STATE.set('ai_winter_next_replenishment', winter_policy.get('next_replenishment_time'))
            STATE.set('ai_winter_warning', winter_policy.get('warning'))
        if weather_context:
            result['weather_context'] = weather_context
        result['appliance_reservations'] = appliance_context
        STATE.set(
            'ai_appliance_reserved_kwh',
            appliance_context.get('reserved_kwh', 0.0),
        )
        STATE.set(
            'ai_appliance_reserved_devices',
            ','.join(appliance_context.get('devices') or []),
        )

        if control_suppression == 'grid_offline':
            result = _grid_offline_pass_through(result, batt_soc)

        # 4. Negative-price grid feed-in protection.
        # When the current price is negative, exporting costs money, so limit
        # system feed-in to 0W. Auto-revert to unlimited otherwise.
        if (control_allowed and _is_truthy(
                retrieve_setting('NEGATIVE_PRICE_FEED_IN_LIMIT_ENABLED'), True)):
            if result.get('limit_feed_in'):
                limit_grid_feed_in(enabled=True, watts=0)
            elif result.get('limit_feed_in') is False:
                limit_grid_feed_in(enabled=False)

        # Reconcile Victron's independent hardware safety floor. This must not
        # mirror the optimizer's seasonal reserve: current SoC below
        # MinimumSocLimit triggers Victron Recharge outside the optimized schedule.
        if control_allowed:
            set_minimum_ess_soc()

        # 4b. Manual override wins over the plan; otherwise damp SELL flapping.
        # The manual grid-charge toggle forces a retain hold (grid covers all
        # loads incl. a full-power EV charge). When it's off, suppress jittery
        # SELL<->HOLD flips that the stateless re-plan would otherwise produce.
        if control_allowed and _manual_grid_charge_on():
            result['control_action'] = 'RETAIN'
            result['grid_assist'] = True
            result['mode'] = 'hold'
            result['setpoint'] = 0.0
            result['reason_code'] = 'MANUAL_GRID_CHARGE'
            result['reason'] = (
                "Manual grid-charge override active: holding the battery; grid "
                "covers all loads (including full-power EV charging)"
            )
        elif control_allowed:
            result = _apply_sell_hysteresis(result)
            result = _apply_low_soc_retain_before_cheaper_buy(result, batt_soc)

        # 5. Apply immediate control for the current slot.
        setpoint = result.get('setpoint', 0.0)
        if not control_allowed:
            # Remove event-driven retain authority before publishing the passive
            # state. This changes internal state only and sends no Victron write.
            if STATE.get('ai_grid_assist') == 'on':
                STATE.set('ai_grid_assist', 'off')
            applied_setpoint = STATE.get('ac_power_setpoint')
            try:
                applied_setpoint = float(applied_setpoint)
            except (TypeError, ValueError):
                applied_setpoint = 0.0
            if control_suppression == 'grid_offline':
                applied_control_action = 'IDLE'
                result['reason_code'] = 'GRID_OFFLINE_PASS_THROUGH'
                result['reason'] = (
                    'Grid unavailable — optimizer control is suspended; Victron '
                    'may use the emergency reserve to support the house'
                )
            else:
                applied_control_action = _realized_action(
                    realized_power.get('grid_w'), realized_power.get('batt_w'))
                result['reason_code'] = 'MANUAL_OVERRIDE_OBSERVATION'
                result['reason'] = (
                    'Manual override active — observing and settling system '
                    'behaviour without changing Victron control'
                )
            result['mode'] = 'passive'
            result['grid_assist'] = False
            result['controller_authority'] = control_suppression
            result['control_suppressed'] = True
        elif result.get('grid_assist'):  # HOLD (retain)
            # Cover the PV-deficit portion of the house load from the grid so the
            # battery is held; when PV covers the load, stay at 0 so surplus PV
            # charges the battery / exports. Applied immediately here and
            # maintained on ac_out_power events via manage_grid_usage_based_on_current_price.
            _set_grid_assist(True)
            manual_grid_assist = _manual_grid_charge_on()
            _apply_grid_assist_setpoint(cover_all_load=manual_grid_assist)
            applied_setpoint = _grid_assist_setpoint_watts(cover_all_load=manual_grid_assist)
            # Manual Grid assist is an explicit RETAIN lock even if the current
            # load is momentarily near zero. AI retain only labels RETAIN when it
            # actually has to import a PV deficit.
            applied_control_action = _grid_assist_control_action(applied_setpoint, manual_grid_assist)
        else:
            # Ensure HOLD is off, then apply the planned setpoint
            # (export for SELL, 0W for BUY/IDLE).
            _set_grid_assist(False)
            ac_power_setpoint(watts=str(setpoint), override_ess_net_mettering=False, silent=True)
            applied_setpoint = setpoint
            # BUY / SELL / IDLE is unaffected by live PV, so the planned label holds.
            applied_control_action = result.get('control_action') or 'IDLE'

        applied_control = True

        # Make the published result reflect what we ACTUALLY applied this cycle.
        result['control_action'] = applied_control_action

        # Keep the published schedule's CURRENT slot consistent with what we actually
        # applied. When a planned SELL is suppressed by hysteresis, or a manual
        # override forces RETAIN, the top-level action changes but schedule[0] still
        # held the original DP action — so the Schedule tab showed an action (and a
        # phantom profit) we never took. Sync slot 0 to reality (future slots are
        # projections that re-plan next cycle).
        sched = result.get('schedule') or []
        if sched and sched[0].get('control_action') != applied_control_action:
            s0 = sched[0]
            slot_h = result.get('slot_duration_h') or 0.25
            s0['control_action'] = applied_control_action
            s0['reason_code'] = result.get('reason_code')
            s0['reason'] = result.get('reason')
            s0['mode'] = result.get('mode')
            if applied_control_action in ('RETAIN', 'IDLE'):
                # Battery held — no discharge. Reflect the applied grid setpoint
                # (import to cover load, or ~0 when PV covers it) and a flat SoC.
                s0['soc_end'] = s0.get('soc_start')
                s0['grid_energy'] = round((applied_setpoint or 0) / 1000.0 * slot_h, 4)

        # Publish the current action/reason for dashboards and automation.
        STATE.set('ai_control_action', applied_control_action)
        STATE.set('ai_mode', result.get('mode'))
        STATE.set('ai_reason', result.get('reason'))
        STATE.set('ai_reason_code', result.get('reason_code'))

        # 6. Program the Victron grid-charge schedule slots.
        victron_slots = _filter_victron_slots_for_grid_charge_cap(
            result.get('victron_slots', []),
            batt_soc,
        )
        result['victron_slots'] = victron_slots
        # Clear-then-program leaves a brief empty-slot window; missing a grid charge
        # is the safe failure mode, and the next optimizer cycle self-heals it.
        if control_allowed:
            clear_victron_schedules()

        for i, slot in enumerate(victron_slots if control_allowed else []):
            if i >= 5:
                break
            start_dt = slot['start']
            seconds_from_midnight = start_dt.hour * 3600 + start_dt.minute * 60
            weekday = PythonToVictronWeekdayNumberConversion[start_dt.weekday()]
            target_soc = int(slot.get('target_soc', 100))
            topic_stub = f"W/{systemId0}/settings/0/Settings/CGwacs/BatteryLife/Schedule/Charge/{i}/"

            publish_message(f"{topic_stub}Duration", payload=f"{{\"value\": {slot['duration']}}}", retain=True)
            publish_message(f"{topic_stub}Soc", payload=f"{{\"value\": {target_soc}}}", retain=True)
            publish_message(f"{topic_stub}Start", payload=f"{{\"value\": {seconds_from_midnight}}}", retain=True)
            publish_message(f"{topic_stub}Day", payload=f"{{\"value\": {weekday}}}", retain=True)

            logging.debug(
                f"AI_ESS: Scheduled charge slot {i}: weekday={weekday} at {start_dt.strftime('%H:%M')} "
                f"for {slot['duration']}s to {target_soc}% SoC"
            )

        # Snapshot today's actuals once, reused by history + plan publish.
        pv_remaining = STATE.get('pv_projected_remaining')
        today_actuals = get_today_energy_actuals()

        # Append an analytics-ready history record for this cycle (best-effort).
        _append_history(result, batt_soc=batt_soc, applied_setpoint=applied_setpoint,
                        today_actuals=today_actuals, realized_power=realized_power)

        # Settle the slot that just closed (predicted vs actual) for accuracy
        # learning + the future timeline view. Best-effort.
        _settle_prior_slot(
            result,
            batt_soc=batt_soc,
            today_actuals=today_actuals,
            realized_power=realized_power,
        )

        # Publish the plan as JSON for the frontend dashboard (best-effort).
        _publish_plan_json(
            result,
            batt_soc=batt_soc,
            price_points=len(prices),
            pv_remaining=pv_remaining,
            applied_setpoint=applied_setpoint,
            today_actuals=today_actuals,
        )

        # The full plan view is available via the web UI and scripts/ai_ess_dryrun.py,
        # so we keep the service log clean with a one-line summary instead of the
        # multi-line plan table.
        charge_slot_note = (
            ". Victron charge slots scheduled."
            if control_allowed and victron_slots else
            f". Control suppressed ({control_suppression}); observational plan only."
            if not control_allowed else ""
        )
        if OPTIMIZER_MODE == 'winter':
            winter_policy = result.get('winter_policy') or {}
            logging.info(
                "AI_ESS: Winter policy — candidate=%s protected_soc=%s%% next=%s warning=%s",
                winter_policy.get('selected_candidate'),
                winter_policy.get('protected_soc_percent'),
                winter_policy.get('next_replenishment_time'),
                winter_policy.get('warning') or 'none',
            )
        elif result.get('adaptive_policy'):
            adaptive = result['adaptive_policy']
            logging.info(
                "AI_ESS: Adaptive Summer policy — selected=%s reason=%s "
                "trade_advantage=%s€ hurdle=%s€",
                adaptive.get('selected'),
                adaptive.get('reason_code'),
                adaptive.get('trade_incremental_benefit_eur'),
                adaptive.get('trade_hurdle_eur'),
            )
        logging.info(
            "AI_ESS: Optimization complete — mode=%s action=%s setpoint=%sW SoC=%.0f%% price=%.3f%s",
            OPTIMIZER_MODE, result.get('control_action'), applied_setpoint,
            (batt_soc if batt_soc is not None else float('nan')),
            (result.get('current_price') or 0.0),
            charge_slot_note,
        )

        # Record success for the legacy-fallback health check.
        STATE.set('ai_success_timestamp', time.time())

    except Exception as e:
        logging.error(f"AI_ESS: Error in run_ai_optimizer: {e}", exc_info=True)
    finally:
        # A retained negative setpoint continues to discharge until overwritten.
        # Only the optimizer's discretionary SELL needs revoking on a failed pass.
        if (control_allowed and not applied_control and STATE.get('ai_control_action') == 'SELL'
                and not _ai_ess_override_on() and _grid_connection_state() is not False):
            try:
                ac_power_setpoint(watts="0.0", override_ess_net_mettering=False, silent=True)
            except OSError as error:
                logging.error("AI_ESS: Failed to release SELL setpoint: %s", error)
                return
            STATE.set('ai_control_action', 'IDLE')
            STATE.set('ai_mode', 'idle')
            STATE.set('ai_reason_code', 'SELL_AUTHORITY_EXPIRED')
            STATE.set('ai_reason', 'No current plan authorizes battery export')
            logging.warning("AI_ESS: Released prior SELL setpoint to self-consumption.")


class Utils:
    @staticmethod
    def set_inverter_mode(mode: int):
        """
        :param mode: 3 = normal mode. inverter on, batteries will be discharged if PV is not sufficient
                     1 = charger only mode - inverter will not switch on, batteries will not be discharged
        """
        mode_name = {1: "Charging Only Mode", 3: "Normal Inverter Mode"}
        topic = f"W/{systemId0}/vebus/276/Mode"  # TODO: move to constants.py

        if mode and mode == 1 or mode == 3:
            publish.single(topic, payload=f"{{\"value\": {mode}}}", qos=1, retain=False, hostname=cerboGxEndpoint, port=1883)
            logging.info(f"EnergyBroker.Utils.set_inverter_mode: {__name__} has set Multiplus-II's mode to {mode_name.get(mode)}")
        else:
            logging.info(f"EnergyBroker.Utils.set_inverter_mode: {__name__} Error setting mode to {mode_name.get(mode)}. This is not a valid mode.")
