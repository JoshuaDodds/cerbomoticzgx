"""Flask web server for the cerbomoticzGx dashboard.

Runs standalone (own process / container sidecar) via ``python -m frontend`` or
can be started as a daemon thread from the main service via ``run_in_thread()``.
"""
import os
import json
import inspect
import logging
import threading
import time
from datetime import datetime
from importlib import import_module

from flask import Flask, cli as flask_cli, jsonify, render_template, request, Response, redirect, url_for

from frontend import data
from frontend.live import live
from lib.helpers import publish_message
from lib.log_buffer import install as _install_log_buffer

# Attach the Logs tab's ring-buffer handler as early as possible (module import time) so it
# captures startup log lines too, not just what's logged after the first /api/logs request.
_install_log_buffer()

app = Flask(__name__, static_folder="static", template_folder="templates")
# Don't let browsers cache the dashboard's JS/CSS — it's edited often and served
# on a trusted LAN, so always revalidate (avoids stale powerflow.js/charts.js
# after an update without needing a hard refresh).
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
# Also re-read templates/index.html on each request (otherwise Jinja caches it at
# startup and template edits — new tabs, the logo — need a full restart to show).
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.jinja_env.auto_reload = True


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/favicon.ico")
def favicon():
    return redirect(url_for("static", filename="img/logo.svg"), code=302)


@app.route("/api/plan")
def api_plan():
    return jsonify(data.get_plan())


@app.route("/api/config")
def api_config():
    groups = data.get_config()
    # Model IDs are provider-specific. Give the built-in Claude runner a curated
    # selector while preserving a free-text field for an explicitly allow-listed,
    # audited text-only wrapper. Raw agentic CLIs are intentionally rejected by the
    # Advisor backend. Do not expose the command or wrapper path itself.
    advisor_env = data._env()
    custom_advisor_cli = (
        str(advisor_env.get("ADVISOR_AUTH") or "auto").strip().lower() != "api"
        and bool((advisor_env.get("ADVISOR_CLI_CMD") or "").strip())
    )
    for group in groups:
        for setting in group.get("settings", []):
            if setting.get("key") != "ADVISOR_MODEL":
                continue
            current = str(setting.get("value") or "").strip()
            setting["editor"] = (
                setting.get("custom_cli_editor", "text")
                if custom_advisor_cli
                else "select"
            )
            setting["effective_label"] = current or (
                "Provider default" if custom_advisor_cli else "Auto / latest Sonnet"
            )
            if custom_advisor_cli:
                setting["editor_help"] = (
                    "An audited text-only custom CLI wrapper is configured and must be "
                    "allow-listed through ADVISOR_CLI_SAFE_EXECUTABLES. An explicit "
                    "model is applied only when ADVISOR_CLI_CMD contains {model}; "
                    "otherwise leave this blank for the provider default."
                )
            else:
                setting["editor_help"] = setting.get("desc", "")
    return jsonify({"groups": groups})


@app.route("/api/history/month")
def api_history_month():
    """Per-day net totals for the current month (Trends monthly chart)."""
    return jsonify({"days": data.monthly_history()})


@app.route("/api/history/accuracy")
def api_history_accuracy():
    """Recent actual-vs-forecast PV/load settlements for the Trends overlay."""
    try:
        days = max(1, min(14, int(request.args.get("days", 3))))
    except (TypeError, ValueError):
        days = 3
    return jsonify(data.forecast_accuracy(days))


@app.route("/api/history/baseline")
def api_history_baseline():
    """Compare the last seven completed days with a solar-first battery."""
    from datetime import date, time as wall_time, timedelta
    from zoneinfo import ZoneInfo

    from lib.ess_weekly_baseline import BaselineBattery, compare_week
    from lib.history_store import read_day

    settings = data._env()
    zone = ZoneInfo(settings.get("TIMEZONE") or "Europe/Amsterdam")
    today = datetime.now(zone).date()
    selected_day = request.args.get("end")
    try:
        last_day = date.fromisoformat(selected_day) if selected_day else today - timedelta(days=1)
        first_day = last_day - timedelta(days=6)
        next_day = last_day + timedelta(days=1)
    except (ValueError, OverflowError):
        return jsonify({"error": "Select a valid end date in YYYY-MM-DD format."}), 400
    if last_day >= today:
        return jsonify({"error": "Select a completed day."}), 400

    records = (
        row
        for day in range(8)
        for row in read_day(first_day + timedelta(days=day), settings.get("HISTORY_DIR"))
    )
    report = compare_week(
        records,
        datetime.combine(first_day, wall_time.min, zone).timestamp(),
        datetime.combine(next_day, wall_time.min, zone).timestamp(),
        BaselineBattery.from_settings(settings),
    )
    return jsonify(start=first_day.isoformat(), end=last_day.isoformat(), **report)


@app.route("/api/weather")
def api_weather():
    """Cached weather forecast and shadow adjustment summary."""
    return jsonify(data.weather_dashboard())


def _hvac_dashboard():
    return import_module("lib.onecta_control").hvac_dashboard()


def _hvac_control_command(unit_key, command, value):
    module = import_module("lib.onecta_control")
    return module.get_control_service().command(unit_key, command, value)


def _run_forecast_validation():
    """Build the same read-only forecast evidence report as the CLI command."""
    from lib.forecast_validation import (
        ValidationCriteria,
        analyze_records,
        load_history_records,
    )

    history_dir = str(data._env().get("HISTORY_DIR") or "data/history")
    return analyze_records(
        load_history_records(history_dir),
        criteria=ValidationCriteria(),
    )


def _run_ess_strategy_evaluation():
    """Build the CLI's read-only counterfactual report from the frozen plan."""
    from scripts.evaluate_ess_strategies import _parser, build_report

    # The parser supplies the deliberately fixed runtime-plan default.  No live
    # broker, settings, MQTT, Victron, or controller state is consulted here.
    return build_report(_parser().parse_args([]))


@app.route("/api/hvac")
def api_hvac():
    """Return cached ONECTA state only; rendering the page never calls Daikin."""
    return jsonify(_hvac_dashboard())


@app.route("/api/hvac/units/<unit_key>/control", methods=["POST"])
def api_hvac_control(unit_key):
    """Apply one capability-validated command behind the separate control gate."""
    payload = request.get_json(silent=True) or {}
    command = str(payload.get("command") or "").strip()
    if not command or "value" not in payload:
        return jsonify({"ok": False, "error": "command and value are required"}), 400
    try:
        result = _hvac_control_command(unit_key, command, payload["value"])
        return jsonify({"ok": True, "result": result}), (
            202 if result.get("status") == "accepted" else 200
        )
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    except Exception as error:
        module = import_module("lib.onecta_control")
        if isinstance(error, module.OnectaControlDisabled):
            return jsonify({"ok": False, "error": str(error)}), 403
        if isinstance(error, module.OnectaControlBusy):
            return jsonify({"ok": False, "error": str(error)}), 409
        logging.warning("ONECTA dashboard control failed: %s", error)
        return jsonify({"ok": False, "error": str(error)}), 503


@app.route("/api/tesla/usage")
def api_tesla_usage():
    """Today's Tesla Fleet API spend (counts + cost per category + total)."""
    return jsonify(data.tesla_usage())


@app.route("/api/ev/smart-charge", methods=["GET"])
def api_ev_smart_charge_get():
    """Return the single durable smart-charge job and its latest published plan.

    The import stays below the request boundary so the observational dashboard can
    still start while the optional controller feature is disabled or unavailable.
    """
    return jsonify(data.ev_smart_charge_dashboard())


def _ev_smart_charge_module():
    return import_module("lib.ev_smart_charge")


def _ev_callable(*names):
    module = _ev_smart_charge_module()
    for name in names:
        fn = getattr(module, name, None)
        if callable(fn):
            return fn
    raise RuntimeError("Smart-charge control is unavailable in this service version.")


def _ev_call_with_configured_path(fn, *args, setting):
    path = data._env().get(setting)
    parameters = inspect.signature(fn).parameters
    accepts_path = "path" in parameters or any(
        parameter.kind == inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )
    return fn(*args, path=path) if path and accepts_path else fn(*args)


def _save_ev_smart_charge_job(payload):
    module = _ev_smart_charge_module()
    saver = _ev_callable("save_job", "upsert_job", "create_or_update_job")
    creator = getattr(module, "create_job", None)
    if callable(creator):
        current_soc = live.snapshot().get("veh_soc")
        if current_soc is None:
            raise ValueError("Current vehicle SoC is unavailable; refresh the vehicle before planning.")
        job = creator(
            current_soc=float(current_soc),
            target_soc=payload["target_soc"],
            ready_by=datetime.fromisoformat(payload["ready_by"]),
        )
        result = _ev_call_with_configured_path(
            saver, job, setting="EV_SMART_CHARGE_JOB_PATH")
    else:
        result = _ev_call_with_configured_path(
            saver, payload, setting="EV_SMART_CHARGE_JOB_PATH")
    return result


def _delete_ev_smart_charge_job():
    module = _ev_smart_charge_module()
    loader = getattr(module, "load_job", None)
    current = (
        _ev_call_with_configured_path(
            loader, setting="EV_SMART_CHARGE_JOB_PATH")
        if callable(loader) else None
    )
    fn = _ev_callable("delete_job", "cancel_job", "clear_job")
    _ev_call_with_configured_path(
        fn, setting="EV_SMART_CHARGE_JOB_PATH")
    return current


def _act_on_ev_smart_charge_job(action):
    module = _ev_smart_charge_module()
    if action == "run_now":
        fn = getattr(module, "activate_run_now", None)
        if not callable(fn):
            raise RuntimeError(
                "Run Now is unavailable in this service version.")
        env = data._env()
        from lib.global_state import GlobalStateClient
        grid_assist_was_on = _boolish(
            GlobalStateClient().get("grid_charging_enabled"), False)
        return fn(
            job_path=env.get("EV_SMART_CHARGE_JOB_PATH") or None,
            plan_path=env.get("EV_SMART_CHARGE_PLAN_PATH") or None,
            grid_assist_owned=not grid_assist_was_on,
        )
    generic = getattr(module, "set_job_action", None)
    if callable(generic):
        result = generic(action)
    elif action in {"pause", "resume"} and callable(getattr(module, "update_job_status", None)):
        result = _ev_call_with_configured_path(
            module.update_job_status, action, setting="EV_SMART_CHARGE_JOB_PATH")
    else:
        names = {
            "pause": ("pause_job",),
            "resume": ("resume_job",),
        }
        result = _ev_call_with_configured_path(
            _ev_callable(*names[action]), setting="EV_SMART_CHARGE_JOB_PATH")
    return result


def _validated_ev_job_payload(body):
    raw_target = body.get("target_soc")
    if isinstance(raw_target, bool):
        raise ValueError("target_soc must be a whole percentage")
    try:
        numeric_target = float(raw_target)
    except (TypeError, ValueError):
        raise ValueError("target_soc must be a whole percentage")
    if not numeric_target.is_integer():
        raise ValueError("target_soc must be a whole percentage")
    target_soc = int(numeric_target)
    if not 1 <= target_soc <= 100:
        raise ValueError("target_soc must be between 1 and 100 percent")

    ready_by = str(body.get("ready_by") or "").strip()
    try:
        parsed = datetime.fromisoformat(ready_by.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("ready_by must be an ISO-8601 date and time")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("ready_by must include the local UTC offset")
    if parsed <= datetime.now().astimezone():
        raise ValueError("ready_by must be in the future")
    return {"target_soc": target_soc, "ready_by": parsed.isoformat()}


@app.route("/api/ev/smart-charge", methods=["PUT"])
def api_ev_smart_charge_put():
    try:
        payload = _validated_ev_job_payload(request.get_json(silent=True) or {})
        job = _save_ev_smart_charge_job(payload)
        return jsonify({"ok": True, "job": job})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except (ImportError, RuntimeError, OSError) as e:
        logging.warning("EV smart-charge job save failed: %s", e)
        return jsonify({"ok": False, "error": str(e)}), 503


@app.route("/api/ev/smart-charge", methods=["DELETE"])
def api_ev_smart_charge_delete():
    try:
        deleted_job = _delete_ev_smart_charge_job()
        if (
            isinstance(deleted_job, dict)
            and str(deleted_job.get("execution_mode") or "").lower()
            == "run_now"
            and _boolish(
                deleted_job.get("run_now_grid_assist_owned"), True)
        ):
            # Run Now enabled this retained toggle, so cancellation must
            # release it immediately rather than waiting for the EV worker or
            # the next quarter-hour optimizer cycle.
            _set_grid_assist_toggle(False)
        return jsonify({"ok": True})
    except (ImportError, RuntimeError, OSError) as e:
        logging.warning("EV smart-charge job delete failed: %s", e)
        return jsonify({"ok": False, "error": str(e)}), 503


@app.route("/api/ev/smart-charge/action", methods=["POST"])
def api_ev_smart_charge_action():
    action = str((request.get_json(silent=True) or {}).get("action") or "").strip().lower()
    if action not in {"pause", "resume", "run_now"}:
        return jsonify({
            "ok": False,
            "error": "action must be pause, resume, or run_now",
        }), 400
    try:
        job = None
        replanned = False
        if action == "run_now":
            from lib.energy_broker import run_ai_optimizer

            def activate():
                nonlocal job
                job = _act_on_ev_smart_charge_job(action)
                _set_grid_assist_toggle(True)

            # Acquire the optimizer's single-writer lock before changing the
            # durable job or grid state. This avoids a half-activated Run Now
            # when a scheduled cycle happens to overlap the button press.
            replanned = run_ai_optimizer(
                wait_timeout_s=30, before_run=activate)
            if replanned is False:
                raise RuntimeError(
                    "The optimizer is already running; Run Now was not started.")
        else:
            job = _act_on_ev_smart_charge_job(action)
        return jsonify({
            "ok": True, "job": job, "replanned": bool(replanned)})
    except (ImportError, RuntimeError, OSError, ValueError) as e:
        logging.warning("EV smart-charge action failed: %s", e)
        status = 400 if isinstance(e, ValueError) else 503
        return jsonify({"ok": False, "error": str(e)}), status


@app.route("/api/history/day")
def api_history_day():
    """Settled hour-tree for a prior day (default yesterday), lazy-loaded when the
    user expands the previous-day row beneath the schedule."""
    try:
        days_back = max(1, int(request.args.get("days_back", 1)))
    except (TypeError, ValueError):
        days_back = 1
    return jsonify(data.previous_day_schedule(days_back))


@app.route("/api/config", methods=["POST"])
def api_config_set():
    """Persist a single allow-listed setting to .env (applies on next cycle)."""
    body = request.get_json(silent=True) or {}
    key, value = body.get("key"), body.get("value")
    if key is None or value is None:
        return jsonify({"ok": False, "error": "key and value are required"}), 400
    try:
        saved = data.update_env_setting(key, value)
        return jsonify({"ok": True, **saved})
    except (KeyError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except OSError as e:
        return jsonify({"ok": False, "error": f"write failed: {e}"}), 500


@app.route("/api/live")
def api_live():
    return jsonify(live.snapshot())


@app.route("/api/live/stream")
def api_live_stream():
    """Server-Sent Events: push the live snapshot the instant a new MQTT value
    arrives (no browser polling). Falls back gracefully — the browser also keeps a
    slow poll in case the stream drops or is buffered by a proxy."""
    def gen():
        yield f"data: {json.dumps(live.snapshot())}\n\n"
        while True:
            live.wait_for_change(timeout=15)        # wakes instantly on a new value; 15s = keepalive
            yield f"data: {json.dumps(live.snapshot())}\n\n"
    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                             "Connection": "keep-alive"})


@app.route("/api/replan", methods=["POST"])
def api_replan():
    """Re-run the optimizer now (the dashboard 'Replan' button) — the very same
    function the 15-minute scheduler calls. Works when the dashboard runs
    in-process (FRONTEND_ENABLED=True); a deliberate, explicit action. It runs
    synchronously and republishes the plan, so the caller can reload immediately."""
    try:
        from lib.energy_broker import run_ai_optimizer
        ran = run_ai_optimizer()
        if ran is False:
            return jsonify({
                "ok": False,
                "skipped": True,
                "message": "optimizer already running",
            }), 409
        return jsonify({"ok": True})
    except Exception as e:
        logging.warning("Replan failed: %s", e)
        return jsonify({"ok": False, "error": str(e)}), 500


def _clear_import_schedule():
    from lib.helpers import clear_victron_schedules
    clear_victron_schedules()


def _request_service_restart():
    publish_message("Cerbomoticzgx/system/shutdown", message="True", retain=True)


def _boolish(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _set_ai_ess_override(enabled: bool):
    from lib.energy_broker import update_grid_override

    update_grid_override(enabled)
    if not enabled:
        # Resume on a worker so the UI doesn't wait for the full optimization.
        from threading import Thread
        from lib.energy_broker import run_ai_optimizer
        Thread(target=run_ai_optimizer, daemon=True).start()


@app.route("/api/control/grid-setpoint", methods=["POST"])
def api_control_grid_setpoint():
    import math
    from lib.config_retrieval import retrieve_setting
    from lib.energy_broker import update_grid_override

    body = request.get_json(silent=True)
    power = body.get("kw") if isinstance(body, dict) else None
    if type(power) not in (int, float) or not -math.inf < power < math.inf:
        return jsonify({"ok": False, "error": "Enter a finite grid setpoint in kW."}), 400
    try:
        import_limit = float(retrieve_setting("ESS_MAX_GRID_IMPORT_KW") or 17.0)
        export_limit = float(retrieve_setting("ESS_MAX_GRID_EXPORT_KW") or 16.0)
        if not all(math.isfinite(v) and v >= 0 for v in (import_limit, export_limit)):
            raise ValueError("Invalid configured grid limits")
    except (ValueError, TypeError):
        return jsonify({"ok": False, "error": "Check the configured grid power limits."}), 409
    if not -export_limit <= power <= import_limit:
        return jsonify({"ok": False, "error": f"Enter between {-export_limit:g} and {import_limit:g} kW."}), 400
    watts = round(power * 1000)
    if not -export_limit * 1000 <= watts <= import_limit * 1000:
        return jsonify({"ok": False, "error": "The rounded setpoint exceeds a configured grid limit."}), 400
    try:
        update_grid_override(True, watts=watts)
    except TimeoutError as error:
        return jsonify({"ok": False, "error": str(error)}), 409
    except Exception:
        logging.exception("Manual grid setpoint request failed")
        return jsonify({"ok": False, "error": "Could not apply the grid setpoint. Check Override and the Victron reading."}), 503
    return jsonify({"ok": True, "watts": watts})


def _set_grid_assist_toggle(enabled: bool):
    """Reuse the existing manual grid-charge/retain toggle."""
    from lib.global_state import GlobalStateClient
    from lib.energy_broker import _apply_grid_assist_setpoint
    from lib.victron_integration import ac_power_setpoint

    state = GlobalStateClient()
    state.set("grid_charging_enabled", bool(enabled))
    publish_message("Cerbomoticzgx/system/grid_charging_enabled", message="True" if enabled else "False", retain=True)
    if enabled:
        load_watts = state.get("ac_out_power")
        state.set("ai_grid_assist", "on")
        _apply_grid_assist_setpoint(
            load_watts=load_watts,
            cover_all_load=True,
        )
        try:
            load_label = f"{int(round(float(load_watts or 0)))}W"
        except (TypeError, ValueError):
            load_label = "unknown load"
        logging.info("Grid assist enabled: matching grid setpoint to current AC load %s.", load_label)
    else:
        state.set("ai_grid_assist", "off")
        ac_power_setpoint(watts="0.0", override_ess_net_mettering=False, silent=False)
        logging.info("Grid assist disabled: returned AC setpoint to 0W.")


@app.route("/api/victron/clear-schedule", methods=["POST"])
def api_victron_clear_schedule():
    """Clear all five Victron scheduled-charge slots."""
    try:
        _clear_import_schedule()
        return jsonify({"ok": True})
    except Exception as e:
        logging.exception("Clear Victron import schedule failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/victron/request-schedule", methods=["POST"])
def api_victron_request_schedule():
    """Ask Venus MQTT for the authoritative values of all five charge slots."""
    if live.request_victron_schedule_refresh():
        return jsonify({"ok": True})
    return jsonify({"ok": False, "error": "Victron MQTT is not connected"}), 503


@app.route("/api/restart", methods=["POST"])
def api_restart():
    """Request the existing supervised restart path via MQTT.

    The service already subscribes to Cerbomoticzgx/system/shutdown, kills its own
    process when it sees True, and the outer loop handles the restart. Do not add a
    second restart mechanism here.
    """
    try:
        _request_service_restart()
        return jsonify({"ok": True})
    except Exception as e:
        logging.warning("Restart request failed: %s", e)
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/control/ai-override", methods=["POST"])
def api_control_ai_override():
    body = request.get_json(silent=True) or {}
    enabled = _boolish(body.get("enabled"), False)
    try:
        _set_ai_ess_override(enabled)
        return jsonify({"ok": True, "enabled": enabled})
    except Exception as e:
        logging.warning("AI ESS override request failed: %s", e)
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/control/grid-assist", methods=["POST"])
def api_control_grid_assist():
    body = request.get_json(silent=True) or {}
    enabled = _boolish(body.get("enabled"), False)
    try:
        _set_grid_assist_toggle(enabled)
        return jsonify({"ok": True, "enabled": enabled})
    except Exception as e:
        logging.warning("Grid assist request failed: %s", e)
        return jsonify({"ok": False, "error": str(e)}), 500


class EvChargePreconditionError(ValueError):
    """A manual EV Start lacks its required authorization."""


def _set_ev_charge_requested(enabled: bool):
    """Manual EV Start/Stop. Sets the DEDICATED ev_charge_requested intent flag the EV controller
    reads. Reject Start before writing intent unless Grid assist is enabled; smart and protected-PV
    charging do not need manual Start. Stop is latched through bounded wake escalation, suppresses
    the current smart block, and uses local-meter verification even if pushed fields are stale.
    Publishing the retained control topic keeps persistent intent in sync and survives a restart
    via the state restore."""
    from lib.global_state import GlobalStateClient
    state = GlobalStateClient()
    if enabled and not _boolish(state.get("grid_charging_enabled"), False):
        raise EvChargePreconditionError(
            "Enable Grid assist before using manual Start. Smart and protected "
            "solar charging start automatically when eligible."
        )
    if enabled:
        # Write the age before the intent so the controller cannot see an
        # undated newly accepted Start during a concurrent tick.
        state.set("ev_charge_requested_at", time.time())
    state.set("ev_charge_requested", bool(enabled))
    if not enabled:
        state.set("ev_charge_requested_at", 0)
    # Stop is an imperative safety action, not merely the false state of a persistent
    # start-intent latch. Preserve a latched request even when intent was already false (for
    # example, a Tesla onboard schedule started the car); the controller clears it only after
    # confirmation or bounded escalation.
    state.set("vehicle_stop_requested", not enabled)
    publish_message("Tesla/vehicle0/control/charge_requested",
                    message="True" if enabled else "False", retain=True)
    logging.info("Manual EV charge %s.", "START requested" if enabled else "STOP requested")


@app.route("/api/control/ev-charge", methods=["POST"])
def api_control_ev_charge():
    body = request.get_json(silent=True) or {}
    enabled = _boolish(body.get("enabled"), False)
    try:
        _set_ev_charge_requested(enabled)
        return jsonify({"ok": True, "enabled": enabled})
    except EvChargePreconditionError as e:
        logging.info("Manual EV charge START rejected: %s", e)
        return jsonify({
            "ok": False, "enabled": False,
            "code": "grid_assist_required", "error": str(e),
        }), 409
    except Exception as e:
        logging.warning("EV charge request failed: %s", e)
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/control/refresh-vehicle", methods=["POST"])
def api_control_refresh_vehicle():
    """Manual 'Refresh Data' button (Vehicle tab). Sets a one-shot flag the EV controller
    consumes on its next tick, forcing an immediate wake + status refresh outside the normal
    engagement gating — a direct API call from here would race the controller's own state
    machine, so we drive it through the same intent-flag pattern as Start/Stop."""
    try:
        from lib.global_state import GlobalStateClient
        GlobalStateClient().set("vehicle_refresh_requested", True)
        logging.info("Manual vehicle data refresh requested.")
        return jsonify({"ok": True})
    except Exception as e:
        logging.warning("Vehicle refresh request failed: %s", e)
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/advisor", methods=["POST"])
def api_advisor():
    """Run the read-only AI advisor — a default daily review, or answer an open
    question (e.g. "Why did we sell at 15:00 yesterday?"). Open questions may use
    the bounded backend retrieval allow-list for history, recent in-process logs,
    approved source excerpts, live/plan state, named runtime artifacts, and safe
    config metadata. It never receives raw environment/secrets and cannot write
    config or control. Blocking; threaded=True keeps the UI free."""
    body = request.get_json(silent=True) or {}
    question = (body.get("question") or "").strip() or None
    try:
        from frontend import advisor
        return jsonify(advisor.run(question))
    except Exception as e:
        logging.warning("Advisor failed: %s", e)
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/advisor/stream")
def api_advisor_stream():
    """Server-Sent Events stream of the advisor run — progress stages, live CLI log
    lines, and the model's output as it arrives — so the UI is transparent instead
    of hanging silently. The lock + any subprocess are released when the client
    disconnects (the generator is closed)."""
    question = (request.args.get("question") or "").strip() or None

    def gen():
        from frontend import advisor
        try:
            for ev in advisor.run_stream(question):
                yield f"data: {json.dumps(ev)}\n\n"
        except GeneratorExit:                    # client disconnected
            raise
        except Exception as e:                   # never break the stream silently
            yield f"data: {json.dumps({'type': 'error', 'error': str(e)})}\n\n"

    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                             "Connection": "keep-alive"})


@app.route("/api/advisor/latest")
def api_advisor_latest():
    """Return the persisted advisor chat session, if one exists."""
    from frontend import advisor
    return jsonify(advisor.latest_report())


@app.route("/api/advisor/tools/<tool>", methods=["POST"])
def api_advisor_tool(tool):
    """Run one explicit, read-only local evidence tool for the Advisor tab."""
    runners = {
        "forecast-validation": _run_forecast_validation,
        "ess-strategies": _run_ess_strategy_evaluation,
    }
    runner = runners.get(tool)
    if runner is None:
        return jsonify({"ok": False, "error": "unknown advisor tool"}), 404
    try:
        return jsonify({"ok": True, "report": runner()})
    except Exception as e:
        logging.warning("Advisor read-only tool %s failed: %s", tool, e)
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/advisor/clear", methods=["POST"])
def api_advisor_clear():
    """Clear the persisted advisor chat session."""
    from frontend import advisor
    try:
        return jsonify(advisor.clear_chat())
    except advisor.AdvisorBusyError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409


@app.route("/api/advisor/delete-exchange", methods=["POST"])
def api_advisor_delete_exchange():
    """Delete one persisted advisor exchange by message index."""
    from frontend import advisor
    body = request.get_json(silent=True) or {}
    try:
        index = int(body.get("index"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "message index is required"}), 400
    try:
        return jsonify(advisor.delete_exchange(index))
    except advisor.AdvisorBusyError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except IndexError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except OSError as e:
        logging.warning("Advisor exchange delete failed: %s", e)
        return jsonify({"ok": False, "error": f"delete failed: {e}"}), 500


@app.route("/api/logs")
def api_logs():
    """Recent buffered log lines (oldest first). Captures this process's own log output —
    when the dashboard runs in-process (FRONTEND_ENABLED=True) that's the whole service;
    standalone, it's just the dashboard's own (sparse) log activity."""
    from lib.log_buffer import get_handler
    items = get_handler().snapshot()
    return jsonify({"lines": [line for _, line in items]})


LOGS_STREAM_MAX_SECONDS = 600  # bound a single SSE connection's lifetime (see gen() below)


@app.route("/api/logs/stream")
def api_logs_stream():
    """Server-Sent Events: push new log lines as they're emitted.

    Runs on the Flask dev server (thread-per-connection, no reverse proxy in front of it here),
    which only notices a dropped client on its next write — a client that vanishes without a
    clean close (phone loses signal mid-tab) can pin a thread for a long time. Rather than
    tracking liveness directly, cap the connection's own lifetime: EventSource auto-reconnects
    by default (we never call .close() client-side), so ending the generator periodically just
    recycles the underlying connection/thread instead of holding either open indefinitely.
    """
    from lib.log_buffer import get_handler
    handler = get_handler()

    def gen():
        started = time.time()
        items = handler.snapshot()
        last_seq = items[-1][0] if items else 0
        # "snapshot" (full buffer, replaces whatever the client has rendered) vs "append"
        # (incremental) — every new connection, including the auto-reconnect once
        # LOGS_STREAM_MAX_SECONDS elapses, starts with a snapshot; the client must not treat
        # a reconnect's snapshot as more lines to append or the visible log duplicates.
        yield f"data: {json.dumps({'type': 'snapshot', 'lines': [line for _, line in items]})}\n\n"
        while time.time() - started < LOGS_STREAM_MAX_SECONDS:
            new_items = handler.wait_for_more(last_seq, timeout=15)
            if new_items:
                last_seq = new_items[-1][0]
                yield f"data: {json.dumps({'type': 'append', 'lines': [line for _, line in new_items]})}\n\n"
            else:
                yield ": keepalive\n\n"

    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                             "Connection": "keep-alive"})


@app.route("/healthz")
def healthz():
    return jsonify({"ok": True})


def _host_port():
    env = data._env()
    host = env.get("FRONTEND_HOST") or os.environ.get("FRONTEND_HOST") or "0.0.0.0"
    try:
        port = int(env.get("FRONTEND_PORT") or os.environ.get("FRONTEND_PORT") or 8080)
    except (TypeError, ValueError):
        port = 8080
    return host, port


def _debug_enabled() -> bool:
    env = data._env()
    raw = env.get("FRONTEND_DEBUG") or os.environ.get("FRONTEND_DEBUG") or ""
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _project_server_banner(debug: bool, app_name: str) -> None:
    """Route Flask's otherwise unformatted Click banner through project logging."""
    logging.info("Serving Flask app '%s'.", app_name)
    logging.info("Flask debug mode: %s.", "on" if debug else "off")


def run():
    """Run the server in the foreground (blocking)."""
    # Per-request HTTP logging (werkzeug) is noisy and, when the dashboard runs
    # in-process, pollutes the main service log — silence it unless FRONTEND_DEBUG
    # is on. Errors still surface (level ERROR).
    if not _debug_enabled():
        logging.getLogger("werkzeug").setLevel(logging.ERROR)
    live.start()  # begin caching live MQTT values
    host, port = _host_port()
    # threaded=True so concurrent requests don't block each other; the process
    # itself is independent of the main service threads.
    original_banner = flask_cli.show_server_banner
    flask_cli.show_server_banner = _project_server_banner
    try:
        app.run(host=host, port=port, threaded=True, use_reloader=False)
    finally:
        flask_cli.show_server_banner = original_banner


def run_in_thread() -> threading.Thread:
    """Start the server in a daemon thread (optional in-process mode)."""
    t = threading.Thread(target=run, name="frontend-dashboard", daemon=True)
    t.start()
    return t


def main():
    run()


if __name__ == "__main__":
    main()
