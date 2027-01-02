import json
import sys
import types
import pytest
from pathlib import Path
from datetime import datetime, timedelta
from dotenv import dotenv_values

from frontend import data
from frontend.config_schema import CONFIG_SCHEMA


class _MidMonthDateTime(datetime):
    """Keep completed-day monthly-history assertions valid on the first day."""

    @classmethod
    def now(cls, tz=None):
        return cls(2026, 7, 15, 12, 0, 0, tzinfo=tz)


def _schema_keys():
    return {
        setting["key"]
        for group in CONFIG_SCHEMA
        for setting in group["settings"]
    }


def test_app_env_path_override_drives_config_reads_and_writes(monkeypatch, tmp_path):
    env_path = tmp_path / "runtime.env"
    env_path.write_text("AI_POWERED_ESS_ALGORITHM=True\nFRONTEND_PORT=9090\n")

    monkeypatch.setenv("APP_ENV_PATH", str(env_path))

    assert data._env()["FRONTEND_PORT"] == "9090"
    saved = data.update_env_setting("AI_POWERED_ESS_ALGORITHM", "false")

    assert saved == {"key": "AI_POWERED_ESS_ALGORITHM", "value": "False"}
    assert "AI_POWERED_ESS_ALGORITHM=False\n" in env_path.read_text()


def test_config_schema_exposes_grid_charge_cap_and_advisor_safe_knobs():
    keys = _schema_keys()

    assert "ESS_MAX_GRID_CHARGE_SOC" in keys
    assert "ADVISOR_AUTH" in keys
    assert "ADVISOR_MODEL" in keys
    assert "ADVISOR_HISTORY_DAYS" in keys
    assert "ADVISOR_MAX_THINKING_TOKENS" in keys
    assert "ADVISOR_MAX_INPUT_CHARS" in keys
    assert "ADVISOR_RETRIEVAL_MAX_DAYS" in keys
    assert "ADVISOR_RETRIEVAL_MAX_CHARS" in keys


def test_ess_configuration_disclosure_keeps_safety_and_tariff_controls_visible():
    from frontend import data

    groups = data.get_config()
    ess_groups = groups[:3]
    entries = {
        setting["key"]: setting
        for group in ess_groups for setting in group["settings"]
    }
    for key in (
        "WINTER_MODE", "MIN_SOC_RESERVE_WINTER", "MIN_SOC_RESERVE_SUMMER",
        "VICTRON_HARDWARE_MIN_SOC", "ESS_MAX_GRID_CHARGE_SOC",
        "NEGATIVE_PRICE_FEED_IN_LIMIT_ENABLED",
    ):
        assert not entries[key].get("advanced"), key
    for key in (
        "OPTIMIZER_SOC_STEP_PCT", "ESS_TERMINAL_VALUE_FACTOR",
        "ESS_ADAPTIVE_POLICY_MIN_DWELL_MIN", "ESS_PV_INTRADAY_CORRECTION",
        "ESS_EXPORT_PRICE_FACTOR", "ESS_EXPORT_FEE", "ESS_MIN_SELL_PRICE",
    ):
        assert entries[key]["advanced"] is True
        assert key in data._schema_index()  # disclosure never removes edit authority


def test_adaptive_optimizer_tunables_are_in_env_and_configuration_ui():
    editable = {
        "ESS_ADAPTIVE_POLICY_ENABLED",
        "ESS_ADAPTIVE_TRADE_MIN_BENEFIT_EUR",
        "ESS_ADAPTIVE_FORECAST_RISK_MAX_EUR",
        "ESS_ADAPTIVE_FORECAST_RISK_FACTOR",
        "ESS_ADAPTIVE_UNKNOWN_HORIZON_HOURS",
        "ESS_ADAPTIVE_POLICY_MIN_DWELL_MIN",
        "ESS_ADAPTIVE_POLICY_SWITCH_MARGIN_EUR",
        "ESS_ADAPTIVE_FULL_EVALUATION_INTERVAL_MIN",
    }
    internal_paths = {"ESS_ADAPTIVE_POLICY_STATE_PATH"}
    expected = editable | internal_paths

    assert expected <= set(dotenv_values(".env.example"))
    if Path(".env").exists():
        assert expected <= set(dotenv_values(".env"))
    assert editable <= _schema_keys()
    # Filesystem paths are deliberately not writable through the dashboard.
    assert not (internal_paths & _schema_keys())


def test_advisor_model_schema_offers_curated_models_without_restricting_custom_cli():
    advisor_group = next(group for group in CONFIG_SCHEMA if group["group"] == "AI Advisor")
    model = next(setting for setting in advisor_group["settings"] if setting["key"] == "ADVISOR_MODEL")

    assert "options" not in model  # custom provider model names must remain writable
    assert model["ui_options"] == [
        {"value": "", "label": "Auto / latest Sonnet (recommended)"},
        {"value": "claude-sonnet-5", "label": "Claude Sonnet 5"},
        {"value": "claude-sonnet-4-6", "label": "Claude Sonnet 4.6 (fallback)"},
        {"value": "claude-opus-4-8", "label": "Claude Opus 4.8"},
        {"value": "claude-haiku-4-5", "label": "Claude Haiku 4.5"},
    ]
    assert model["custom_cli_editor"] == "text"


def test_numeric_config_schema_entries_have_bounds():
    for group in CONFIG_SCHEMA:
        for setting in group["settings"]:
            if setting.get("type") in ("int", "float"):
                assert "min" in setting, setting["key"]
                assert "max" in setting, setting["key"]


def test_advisor_retrieval_ui_cap_matches_backend_hard_limit():
    advisor_group = next(group for group in CONFIG_SCHEMA if group["group"] == "AI Advisor")
    setting = next(
        item for item in advisor_group["settings"]
        if item["key"] == "ADVISOR_RETRIEVAL_MAX_CHARS"
    )
    assert setting["min"] == 1000
    assert setting["max"] == 120000


def test_numeric_config_writes_reject_values_outside_schema_bounds(tmp_path):
    env_path = tmp_path / "runtime.env"
    env_path.write_text("ESS_MAX_DISCHARGE_KW=12\nMIN_SOC_RESERVE_SUMMER=0\n")

    with pytest.raises(ValueError, match="between 0 and 50"):
        data.update_env_setting("ESS_MAX_DISCHARGE_KW", "99999", env_path=str(env_path))
    with pytest.raises(ValueError, match="between 0 and 100"):
        data.update_env_setting("MIN_SOC_RESERVE_SUMMER", "-50", env_path=str(env_path))

    text = env_path.read_text()
    assert "ESS_MAX_DISCHARGE_KW=12\n" in text
    assert "MIN_SOC_RESERVE_SUMMER=0\n" in text


def test_weather_behavior_toggles_are_first_in_weather_config_group():
    weather = next(
        group
        for group in CONFIG_SCHEMA
        if group["group"] == "Weather & HVAC Forecasting"
    )
    keys = [setting["key"] for setting in weather["settings"]]

    assert keys[:7] == [
        "ONECTA_ENABLED",
        "ONECTA_CONTROL_ENABLED",
        "ONECTA_POLL_INTERVAL_MIN",
        "ONECTA_EXPECTED_UNITS",
        "WEATHER_ENABLED",
        "HVAC_LOAD_APPLY",
        "PV_WEATHER_APPLY",
    ]
    assert "ADVISOR_CLI_CMD" not in keys
    assert "CLAUDE_CONFIG_DIR" not in keys
    poll = next(
        setting for setting in weather["settings"]
        if setting["key"] == "ONECTA_POLL_INTERVAL_MIN"
    )
    assert "20" in poll["desc"]
    assert "72" in poll["desc"]
    assert "96" not in poll["desc"]


def test_removed_grid_charge_price_caps_are_not_user_tunable():
    removed = {
        "ESS_MAX_GRID_CHARGE_PRICE",
        "ESS_GRID_CHARGE_CHEAP_PCT",
    }
    keys = _schema_keys()

    assert not (removed & keys)
    for path in (".env", ".env.example"):
        p = Path(path)
        if not p.exists():   # .env is gitignored/local-only; CI checkouts only have .env.example
            continue
        text = p.read_text()
        for key in removed:
            assert key not in text


def test_settled_slots_for_today_are_schedule_shaped(monkeypatch, tmp_path):
    monkeypatch.setattr(data, "_env", lambda: {"HISTORY_DIR": str(tmp_path)})
    now = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    path = tmp_path / f"ess-{now.date().isoformat()}.ndjson"
    rec = {
        "kind": "settlement",
        "slot_start": now.isoformat(),
        "slot_end": (now + timedelta(minutes=15)).isoformat(),
        "predicted_control_action": "IDLE",
        "predicted_reason": (
            "Surplus solar at €0.200/kWh — battery not discharging; "
            "Victron charges from it, or exports the excess once the battery is full"
        ),
        "predicted_reason_code": "PV_SURPLUS",
        "actual_import_kwh": 0.1,
        "actual_export_kwh": 0.3,
        "actual_cost": 0.02,
        "actual_reward": 0.09,
        "actual_net_eur": 0.07,
        "actual_pv_kwh": 0.4,
        "actual_load_kwh": 1.0,
        "ev_charge_kwh": 0.6,
        "ev_average_kw": 2.4,
        "ev_grid_import_kwh": 0.06,
        "ev_non_grid_kwh": 0.54,
        "ev_grid_cost_eur": 0.012,
        "ev_cost_quality": "proportional_site_load",
        "ev_meter_quality": "measured",
        "ev_soc_start": 40.0,
        "ev_soc_end": 41.0,
        "soc_start": 10.0,
        "soc_end": 11.0,
        "price_buy": 0.2,
        "price_sell": 0.3,
    }
    cycle = {
        "kind": "cycle",
        "ts": (now + timedelta(minutes=15) - timedelta(milliseconds=50)).isoformat(),
        "control_action": "IDLE",
        "realized_action": "IDLE",
    }
    path.write_text(json.dumps(cycle) + "\n" + json.dumps(rec) + "\n")

    slots = data.settled_slots_for_today((now + timedelta(hours=1)).isoformat())

    assert len(slots) == 1
    slot = slots[0]
    assert slot["settled"] is True
    assert slot["control_action"] == "IDLE"
    assert slot["planned_control_action"] == "IDLE"
    assert slot["actual_action_quality"] == "controller_instruction"
    assert slot["reason"] == rec["predicted_reason"]
    assert slot["reason_code"] == "PV_SURPLUS"
    assert slot["grid_energy"] == -0.19999999999999998
    assert slot["pv"] == 0.4
    assert slot["actual_net_eur"] == 0.07
    assert slot["actual_ev_kwh"] == 0.6
    assert slot["actual_ev_avg_kw"] == 2.4
    assert slot["actual_ev_grid_kwh"] == 0.06
    assert slot["actual_ev_non_grid_kwh"] == 0.54
    assert slot["actual_ev_grid_cost_eur"] == 0.012
    assert slot["ev_soc_start"] == 40.0
    assert slot["ev_soc_end"] == 41.0
    assert slot["actual_ev_timing_quality"] == "settlement_interval"
    assert slot["actual_ev_observed_from"] == now.isoformat()
    assert slot["actual_ev_observed_until"] == (
        now + timedelta(minutes=15)
    ).isoformat()


def test_settled_reason_explains_a_genuine_action_deviation():
    reason = data._settled_reason_text(
        "RETAIN",
        "Holding the battery; covering loads from grid/PV (€0.250/kWh)",
        "IDLE",
    )
    assert reason == (
        "Planned RETAIN: Holding the battery; covering loads from grid/PV (€0.250/kWh) "
        "Measured outcome: IDLE."
    )
    assert data._settled_reason_code("RETAIN", "HOLD_PRESERVE", "IDLE") == (
        "HOLD_PRESERVE → MEASURED_IDLE"
    )


@pytest.mark.parametrize(
    "cycle, extras, expected_status",
    [
        ({}, {}, "Charge not observed"),
        ({"control_action": "RETAIN"}, {}, "Plan changed"),
        ({"controller_authority": "manual_override"}, {}, "Manual override"),
        ({}, {"execution_warning": "Battery current limit blocked discharge"}, "Delivery shortfall"),
        ({}, {"incomplete": True}, "Measurement gap"),
        ({}, {"actual_import_kwh": None}, None),
    ],
)
def test_settled_timeline_compares_plan_instruction_and_meter(
    monkeypatch, tmp_path, cycle, extras, expected_status
):
    monkeypatch.setattr(data, "_env", lambda: {"HISTORY_DIR": str(tmp_path)})
    start = datetime.fromisoformat("2026-12-20T03:45:00+01:00")
    records = [
        {"kind": "cycle", "ts": start.isoformat(), "control_action": "BUY", **cycle},
        {
            "kind": "settlement",
            "slot_start": start.isoformat(),
            "slot_end": (start + timedelta(minutes=15)).isoformat(),
            "predicted_control_action": "BUY",
            "predicted_reason": "Charge at a lower price",
            "predicted_grid_kwh": 2.0,
            "predicted_net_eur": -.20,
            "actual_import_kwh": 0.02,
            "actual_export_kwh": 0,
            "actual_cost": .002,
            "actual_reward": 0,
            "soc_start": 40,
            "soc_end": 40,
            "price_buy": .10,
            "price_sell": 0,
            **extras,
        },
    ]
    path = tmp_path / f"ess-{start.date().isoformat()}.ndjson"
    path.write_text("".join(json.dumps(record) + "\n" for record in records))

    slot, = data._settled_slots_for_day(start.date())

    assert slot["planned_control_action"] == "BUY"
    assert slot["planned_reason"] == records[1]["predicted_reason"]
    assert slot["planned_grid_kwh"] == 2.0
    assert slot["planned_net_eur"] == -.20
    assert slot["sell"] == 0
    assert slot["execution_status"] == expected_status
    assert slot["final_controller_action"] == (
        None if expected_status == "Manual override" else cycle.get("control_action", "BUY")
    )
    if expected_status == "Measurement gap":
        assert slot["actual_import_kwh"] is None
        assert slot["actual_cost"] is None
    else:
        assert slot["actual_import_kwh"] == extras.get("actual_import_kwh", 0.02)
        assert slot["actual_cost"] == .002
    if expected_status == "Plan changed":
        assert "CONTROLLER_RETAIN" in slot["reason_code"]


def test_settled_retain_keeps_instruction_despite_reserve_floor_charge_evidence(
        monkeypatch, tmp_path):
    """Meter direction must not overwrite a known RETAIN controller action."""
    monkeypatch.setattr(data, "_env", lambda: {"HISTORY_DIR": str(tmp_path)})
    start = datetime.now().astimezone().replace(
        hour=5, minute=45, second=0, microsecond=0
    )
    end = start + timedelta(minutes=15)
    path = tmp_path / f"ess-{start.date().isoformat()}.ndjson"
    rows = [
        {
            "kind": "cycle",
            "ts": start.isoformat(),
            "control_action": "RETAIN",
            "realized_action": "BUY",
            "reason_code": "RESERVE_POLICY",
        },
        {
            "kind": "settlement",
            "slot_start": start.isoformat(),
            "slot_end": end.isoformat(),
            "predicted_control_action": "RETAIN",
            "predicted_reason": "At minimum reserve (0%); holding — loads covered by grid/PV",
            "predicted_reason_code": "RESERVE_POLICY",
            # Old history could contain this flow-derived false label.
            "actual_control_action": "BUY",
            "actual_import_kwh": 0.448,
            "actual_export_kwh": 0.0,
            "actual_load_kwh": 0.255,
            "soc_start": 0.0,
            "soc_end": 0.3,
        },
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")

    slots = data._settled_slots_for_day(start.date())

    assert len(slots) == 1
    assert slots[0]["control_action"] == "RETAIN"
    assert slots[0]["actual_action_quality"] == "controller_instruction"
    assert slots[0]["reason"] == rows[1]["predicted_reason"]
    assert slots[0]["reason_code"] == "RESERVE_POLICY"

def test_settled_reason_reconstructs_known_legacy_reason_codes():
    assert data._legacy_planned_reason(
        {"price_buy": 0.250, "soc_start": 0.0}, "RETAIN", "RESERVE_POLICY"
    ) == "At minimum reserve (0%); holding — loads covered by grid/PV"
    assert data._legacy_planned_reason(
        {"price_buy": 0.163}, "IDLE", "PV_SURPLUS"
    ) == (
        "Surplus solar at €0.163/kWh — battery not discharging; "
        "Victron charges from it, or exports the excess once the battery is full"
    )


def test_settled_action_uses_soc_endpoints_to_correct_legacy_labels():
    # Historical rows written before endpoint-aware classification can contain a
    # false BUY/SELL label. Net grid energy alone is not proof that the battery
    # charged or discharged.
    assert data._normalize_settled_action({
        "actual_control_action": "BUY",
        "soc_start": 0.0,
        "soc_end": 0.0,
        "actual_import_kwh": 0.43,
        "actual_export_kwh": 0.0,
    }) == "RETAIN"
    assert data._normalize_settled_action({
        "actual_control_action": "SELL",
        "soc_start": 6.0,
        "soc_end": 6.0,
        "actual_import_kwh": 0.0,
        "actual_export_kwh": 1.0,
    }) == "IDLE"
    assert data._normalize_settled_action({
        "actual_control_action": "BUY",
        "soc_start": 0.0,
        "soc_end": 0.6,
        "actual_import_kwh": 0.43,
        "actual_export_kwh": 0.0,
    }) == "BUY"
    assert data._normalize_settled_action({
        "actual_control_action": "SELL",
        "soc_start": 6.0,
        "soc_end": 5.0,
        "actual_import_kwh": 0.0,
        "actual_export_kwh": 1.0,
    }) == "SELL"
    assert data._normalize_settled_action({
        "actual_control_action": "BUY",
        "soc_start": 0.0,
        "soc_end": 0.1,
        "actual_import_kwh": 0.43,
        "actual_export_kwh": 0.0,
    }) == "RETAIN"
    assert data._normalize_settled_action({
        "actual_control_action": "SELL",
        "soc_start": 0.1,
        "soc_end": 0.0,
        "actual_import_kwh": 0.0,
        "actual_export_kwh": 1.0,
    }) == "IDLE"
    assert data._normalize_settled_action({
        "actual_control_action": "RETAIN",
        "soc_start": 10.0,
        "soc_end": 10.0,
        "actual_import_kwh": 0.2,
        "actual_export_kwh": 0.2,
    }) == "RETAIN"
    # Early rows without persisted meter deltas can still reject a label that
    # contradicts both SoC endpoints.
    assert data._normalize_settled_action({
        "actual_control_action": "BUY",
        "soc_start": 100.0,
        "soc_end": 99.0,
    }) == "RETAIN"
    assert data._normalize_settled_action({
        "actual_control_action": "SELL",
        "soc_start": 6.0,
        "soc_end": 6.0,
    }) == "IDLE"


def test_settled_ev_history_uses_meter_session_boundaries_not_plan(
        monkeypatch, tmp_path):
    monkeypatch.setattr(data, "_env", lambda: {"HISTORY_DIR": str(tmp_path)})
    now = datetime.now().astimezone().replace(
        hour=11, minute=45, second=0, microsecond=0
    )
    records = [
        {
            "kind": "ev_charge_transition",
            "ts": (now + timedelta(minutes=8)).isoformat(),
            "event": "started",
            "source": "abb_meter",
            "timing_quality": "meter_transition",
            "ev_w": 3540.0,
        },
        {
            "kind": "cycle",
            "ts": (now + timedelta(minutes=15, milliseconds=-50)).isoformat(),
            "control_action": "BUY",
            "realized_action": "IDLE",
        },
        {
            "kind": "settlement",
            "slot_start": now.isoformat(),
            "slot_end": (now + timedelta(minutes=15)).isoformat(),
            "predicted_control_action": "BUY",
            "predicted_ev_charge_kwh": 4.0,
            "ev_charge_kwh": 0.41,
            "ev_meter_quality": "measured",
            "actual_load_kwh": 0.5,
        },
        {
            "kind": "ev_charge_transition",
            "ts": (now + timedelta(minutes=49)).isoformat(),
            "event": "stopped",
            "source": "abb_meter",
            "timing_quality": "meter_transition",
            "ev_w": 4.0,
        },
    ]
    path = tmp_path / f"ess-{now.date().isoformat()}.ndjson"
    path.write_text("".join(json.dumps(record) + "\n" for record in records))

    slot = data.settled_slots_for_today(
        (now + timedelta(hours=1)).isoformat()
    )[0]

    assert slot["actual_ev_kwh"] == 0.41
    assert "planned_ev_kwh" not in slot
    # The Timeline label is the controller instruction; the old instantaneous
    # realized_action is power-flow context and must not overwrite it.
    assert slot["control_action"] == "BUY"
    assert slot["planned_control_action"] == "BUY"
    assert slot["actual_ev_observed_from"] == (
        now + timedelta(minutes=8)
    ).isoformat()
    assert slot["actual_ev_observed_until"] == (
        now + timedelta(minutes=49)
    ).isoformat()
    assert slot["actual_ev_timing_quality"] == "meter_transition"


def test_settled_slots_derive_ev_rate_and_cost_for_existing_history(monkeypatch, tmp_path):
    monkeypatch.setattr(data, "_env", lambda: {"HISTORY_DIR": str(tmp_path)})
    now = datetime.now().astimezone().replace(hour=1, minute=0, second=0, microsecond=0)
    path = tmp_path / f"ess-{now.date().isoformat()}.ndjson"
    path.write_text(json.dumps({
        "kind": "settlement",
        "slot_start": now.isoformat(),
        "slot_end": (now + timedelta(minutes=15)).isoformat(),
        "actual_import_kwh": 2.0,
        "actual_cost": 0.4,
        "actual_load_kwh": 2.0,
        "ev_charge_kwh": 1.0,
        "ev_meter_quality": "measured",
        "price_buy": 0.2,
    }) + "\n")

    slot = data.settled_slots_for_today(
        (now + timedelta(hours=1)).isoformat()
    )[0]

    assert slot["actual_ev_kwh"] == 1.0
    assert slot["actual_ev_avg_kw"] == 4.0
    assert slot["actual_ev_grid_kwh"] == 1.0
    assert slot["actual_ev_non_grid_kwh"] == 0.0
    assert slot["actual_ev_grid_cost_eur"] == 0.2
    assert slot["ev_cost_quality"] == "proportional_site_load"


def test_group_by_hour_aggregates_settled_actuals(monkeypatch, tmp_path):
    monkeypatch.setattr(data, "_env", lambda: {"HISTORY_DIR": str(tmp_path)})
    now = datetime.now().astimezone().replace(hour=8, minute=0, second=0, microsecond=0)
    slot = {
        "time": now.isoformat(),
        "settled": True,
        "control_action": "IDLE",
        "grid_energy": -0.2,
        "price": 0.2,
        "sell": 0.3,
        "pv": 0.4,
        "load": None,
        "soc_start": 10.0,
        "soc_end": 11.0,
        "actual_import_kwh": 0.1,
        "actual_export_kwh": 0.3,
        "actual_cost": 0.02,
        "actual_reward": 0.09,
    }

    hours = data.group_by_hour([slot])

    assert len(hours) == 1
    hour = hours[0]
    assert hour["import_kwh"] == 0.1
    assert hour["export_kwh"] == 0.3
    assert hour["production_kwh"] == 0.4
    assert hour["net_cost"] == -0.07
    assert hour["is_current"] is False
    assert hour["hour_start"] == now.isoformat()


def test_group_by_hour_exposes_compact_ev_schedule_annotations():
    now = datetime.now().astimezone().replace(hour=8, minute=0, second=0, microsecond=0)
    slots = [
        {
            "time": (now + timedelta(minutes=offset)).isoformat(),
            "control_action": "BUY",
            "grid_energy": 4.0,
            "price": 0.12,
            "pv": 0.0,
            "load": 4.3,
            "planned_ev_kwh": ev_kwh,
            "ev_target_kw": target_kw,
            "ev_soc_start": 40.0 + offset / 15,
            "ev_soc_end": 41.0 + offset / 15,
        }
        for offset, ev_kwh, target_kw in ((0, 4.0, 16.0), (15, 2.0, 8.0))
    ]
    slots[0]["ev_supply"] = "solar"
    slots[0]["ev_tentative"] = True
    slots[1]["ev_supply"] = "solar"

    hour = data.group_by_hour(slots)[0]

    assert hour["planned_ev_kwh"] == 6.0
    assert hour["ev_target_kw"] == 16.0
    assert hour["ev_supply"] == "solar"
    assert hour["ev_tentative"] is True
    assert hour["ev_soc_start"] == 40.0
    assert hour["ev_soc_end"] == 42.0


def test_plan_exposes_ev_smart_charge_snapshot(monkeypatch, tmp_path):
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps({
        "generated_at": datetime.now().astimezone().isoformat(),
        "schedule": [],
        "ev_smart_charge": {"status": "planned", "blocks": []},
    }))
    monkeypatch.setattr(data, "_env", lambda: {"AI_PLAN_EXPORT_PATH": str(plan_path)})

    plan = data.get_plan()

    assert plan["ev_smart_charge"]["status"] == "planned"


def test_plan_exposes_adaptive_strategy_and_control_authority(monkeypatch, tmp_path):
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps({
        "generated_at": datetime.now().astimezone().isoformat(),
        "schedule": [],
        "adaptive_policy": {
            "selected": "protected_hybrid",
            "reason_code": "CONSERVATIVE_POLICY_PREFERRED",
        },
        "active_strategy": "protected_hybrid",
        "controller_authority": "grid_offline",
        "control_suppressed": True,
    }))
    monkeypatch.setattr(data, "_env", lambda: {"AI_PLAN_EXPORT_PATH": str(plan_path)})

    plan = data.get_plan()

    assert plan["adaptive_policy"]["selected"] == "protected_hybrid"
    assert plan["active_strategy"] == "protected_hybrid"
    assert plan["controller_authority"] == "grid_offline"
    assert plan["control_suppressed"] is True


def test_ev_smart_charge_dashboard_uses_configured_job_and_plan_paths(monkeypatch, tmp_path):
    calls = []
    fake = types.SimpleNamespace(
        load_job=lambda path=None: calls.append(("job", path)) or {"id": "j1", "status": "active"},
        load_plan_snapshot=lambda path=None: calls.append(("plan", path)) or {
            "job": {"id": "j1", "status": "active"}, "status": "planned",
        },
    )
    monkeypatch.setitem(sys.modules, "lib.ev_smart_charge", fake)
    monkeypatch.setattr(data, "load_raw_plan", lambda: {})
    monkeypatch.setattr(data, "_env", lambda: {
        "EV_SMART_CHARGE_ENABLED": "True",
        "EV_SMART_CHARGE_APPLY": "False",
        "EV_SMART_CHARGE_JOB_PATH": str(tmp_path / "job.json"),
        "EV_SMART_CHARGE_PLAN_PATH": str(tmp_path / "plan.json"),
    })

    result = data.ev_smart_charge_dashboard()

    assert result["enabled"] is True
    assert result["apply"] is False
    assert result["plan"]["status"] == "planned"
    assert calls == [
        ("job", str(tmp_path / "job.json")),
        ("plan", str(tmp_path / "plan.json")),
    ]


def test_ev_smart_charge_dashboard_hides_orphaned_terminal_plan(monkeypatch):
    fake = types.SimpleNamespace(load_job=lambda path=None: None)
    monkeypatch.setitem(sys.modules, "lib.ev_smart_charge", fake)
    monkeypatch.setattr(data, "load_raw_plan", lambda: {
        "ev_smart_charge": {
            "job": {"id": "completed-job"},
            "status": "completed",
        },
    })
    monkeypatch.setattr(data, "_env", lambda: {
        "EV_SMART_CHARGE_ENABLED": "True",
        "EV_SMART_CHARGE_APPLY": "True",
    })

    result = data.ev_smart_charge_dashboard()

    assert result["job"] is None
    assert result["plan"] is None


def test_ev_smart_charge_dashboard_advertises_run_now_only_for_eligible_applied_plan(
        monkeypatch):
    fake = types.SimpleNamespace(
        load_job=lambda path=None: {"id": "j1", "status": "active"},
        run_now_eligibility=lambda job, plan: (
            bool(plan.get("eligible")), "eligible" if plan.get("eligible")
            else "plan_requires_multiple_windows"
        ),
    )
    monkeypatch.setitem(sys.modules, "lib.ev_smart_charge", fake)
    monkeypatch.setattr(data, "_env", lambda: {
        "EV_SMART_CHARGE_ENABLED": "True",
        "EV_SMART_CHARGE_APPLY": "True",
    })

    monkeypatch.setattr(data, "load_raw_plan", lambda: {
        "ev_smart_charge": {"job": {"id": "j1"}, "eligible": True},
    })
    assert data.ev_smart_charge_dashboard()["actions"] == ["run_now"]

    monkeypatch.setattr(data, "load_raw_plan", lambda: {
        "ev_smart_charge": {"job": {"id": "j1"}, "eligible": False},
    })
    result = data.ev_smart_charge_dashboard()
    assert result["actions"] == []
    assert result["run_now_reason"] == "plan_requires_multiple_windows"


def test_forecast_accuracy_uses_settlement_predicted_and_actuals(monkeypatch, tmp_path):
    monkeypatch.setattr(data, "_env", lambda: {"HISTORY_DIR": str(tmp_path)})
    day = datetime.now().astimezone().replace(hour=10, minute=0, second=0, microsecond=0)
    path = tmp_path / f"ess-{day.date().isoformat()}.ndjson"
    records = [
        {
            "kind": "settlement",
            "slot_start": day.isoformat(),
            "slot_end": (day + timedelta(minutes=15)).isoformat(),
            "predicted_pv_kwh": 0.50,
            "actual_pv_kwh": 0.40,
            "predicted_load_kwh": 0.30,
            "actual_load_kwh": 0.35,
        },
        {
            "kind": "settlement",
            "slot_start": (day + timedelta(minutes=15)).isoformat(),
            "slot_end": (day + timedelta(minutes=30)).isoformat(),
            "predicted_pv_kwh": 0.60,
            "actual_pv_kwh": 0.75,
            "predicted_load_kwh": 0.25,
            "actual_load_kwh": 0.20,
        },
        {
            "kind": "settlement",
            "slot_start": (day + timedelta(minutes=30)).isoformat(),
            "incomplete": True,
            "predicted_pv_kwh": 99,
            "actual_pv_kwh": 99,
            "predicted_load_kwh": 99,
            "actual_load_kwh": 99,
        },
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in records))

    out = data.forecast_accuracy(days=7)

    assert out["available"] is True
    assert out["summary"]["slots"] == 2
    assert out["summary"]["load_mae_kwh"] == 0.05
    assert out["summary"]["pv_mae_kwh"] == 0.125
    assert out["slots"][0]["predicted_load_kwh"] == 0.3
    assert out["slots"][1]["actual_pv_kwh"] == 0.75


def test_monthly_history_adds_projected_today_profit_from_current_plan(monkeypatch, tmp_path):
    # Freeze the clock the projection itself reads. The plan slot below sits at
    # 18:00, and projected_today_net_eur() takes its as_of from data.datetime:
    # against a real clock this slot is wholly future before 18:00, partly
    # elapsed until 18:15, and wholly past after it, so the assertion only held
    # when the suite happened to run in the morning. GitHub Actions runs in UTC,
    # where any push after 18:00 UTC failed here.
    monkeypatch.setattr(data, "datetime", _MidMonthDateTime)
    today = data.datetime.now().astimezone().replace(
        hour=12, minute=0, second=0, microsecond=0)
    history_dir = tmp_path / "history"
    history_dir.mkdir()
    plan_path = tmp_path / "plan.json"
    hist_path = history_dir / f"ess-{today.date().isoformat()}.ndjson"
    hist_path.write_text(json.dumps({
        "kind": "cycle",
        "ts": today.isoformat(),
        "day_import_cost": 2.8,
        "day_export_reward": 0.0,
        "day_import_kwh": 8.0,
        "day_export_kwh": 0.0,
    }) + "\n")
    plan_path.write_text(json.dumps({
        "generated_at": today.isoformat(),
        "today_actuals": {
            "imp_kwh": 8.0,
            "imp_cost": 2.8,
            "exp_kwh": 0.0,
            "exp_rev": 0.0,
        },
        "schedule": [{
            "time": (today + timedelta(hours=6)).isoformat(),
            "control_action": "SELL",
            "grid_energy": -30.0,
            "price": 0.30,
            "sell": 0.30,
        }],
    }))
    monkeypatch.setattr(data, "_env", lambda: {
        "HISTORY_DIR": str(history_dir),
        "AI_PLAN_EXPORT_PATH": str(plan_path),
    })

    days = data.monthly_history()

    today_row = next(d for d in days if d["is_today"])
    assert today_row["net_eur"] == -2.8
    assert today_row["projected_net_eur"] == 6.2


def test_monthly_history_hides_box_plot_for_too_few_forecast_samples(monkeypatch, tmp_path):
    monkeypatch.setattr(data, "datetime", _MidMonthDateTime)
    today = _MidMonthDateTime.now().date()
    day = today - timedelta(days=1)
    records = [
        {"kind": "cycle", "ts": f"{day.isoformat()}T08:00:00+02:00",
         "forecast_day_net_eur": -1.5, "day_import_cost": 1.0, "day_export_reward": 0.0},
        {"kind": "cycle", "ts": f"{day.isoformat()}T12:00:00+02:00",
         "forecast_day_net_eur": 2.0, "day_import_cost": 2.0, "day_export_reward": 1.0},
        {"kind": "cycle", "ts": f"{day.isoformat()}T20:00:00+02:00",
         "forecast_day_net_eur": 0.5, "day_import_cost": 3.0, "day_export_reward": 4.25},
    ]
    (tmp_path / f"ess-{day.isoformat()}.ndjson").write_text(
        "".join(json.dumps(r) + "\n" for r in records)
    )
    monkeypatch.setattr(data, "_env", lambda: {"HISTORY_DIR": str(tmp_path)})

    rows = data.monthly_history()

    row = next(r for r in rows if r["date"] == day.isoformat())
    assert "forecast_q1_eur" not in row
    assert "forecast_median_eur" not in row
    assert "forecast_range_low_eur" not in row
    assert row["forecast_open_eur"] == -1.5
    assert row["forecast_low_eur"] == -1.5
    assert row["forecast_high_eur"] == 2.0
    assert row["forecast_close_eur"] == 0.5
    assert row["forecast_samples"] == 3
    assert row["forecast_raw_samples"] == 3
    assert row["forecast_complete"] is False
    assert row["net_eur"] == 1.25
    assert row["settled"] is True


def test_forecast_box_stats_keeps_every_observation_in_the_visible_range():
    stats = data._forecast_box_stats([0, 1, 2, 3, 4, 5, 6, 7, 8, 100])

    assert stats == {
        "forecast_q1_eur": 2.25,
        "forecast_median_eur": 4.5,
        "forecast_q3_eur": 6.75,
        "forecast_range_low_eur": 0.0,
        "forecast_range_high_eur": 100.0,
    }


def test_forecast_box_stats_requires_two_samples_per_quartile():
    assert data._forecast_box_stats([0, 1, 2, 100, 101, 102, 103]) == {}


def test_monthly_history_deduplicates_replans_into_latest_quarter_snapshot(
        monkeypatch, tmp_path):
    monkeypatch.setattr(data, "datetime", _MidMonthDateTime)
    today = _MidMonthDateTime.now().date()
    day = today - timedelta(days=1)
    records = []
    for index in range(96):
        hour, quarter = divmod(index, 4)
        minute = quarter * 15
        records.append({
            "kind": "cycle",
            "ts": f"{day.isoformat()}T{hour:02d}:{minute:02d}:00+02:00",
            "forecast_day_net_eur": float(index),
            "day_import_cost": 1.0,
            "day_export_reward": 2.0,
        })
        if index == 40:
            # A request-triggered replan in the same quarter must replace, not
            # statistically outweigh, the scheduled cycle.
            records.append({
                "kind": "cycle",
                "ts": f"{day.isoformat()}T{hour:02d}:{minute + 5:02d}:00+02:00",
                "forecast_day_net_eur": -50.0,
                "day_import_cost": 1.0,
                "day_export_reward": 2.0,
            })
    (tmp_path / f"ess-{day.isoformat()}.ndjson").write_text(
        "".join(json.dumps(record) + "\n" for record in records)
    )
    monkeypatch.setattr(data, "_env", lambda: {"HISTORY_DIR": str(tmp_path)})

    row = next(
        item for item in data.monthly_history()
        if item["date"] == day.isoformat()
    )

    assert row["forecast_raw_samples"] == 97
    assert row["forecast_samples"] == 96
    assert row["forecast_coverage_pct"] == 100.0
    assert row["forecast_complete"] is True
    assert row["forecast_range_low_eur"] == -50.0
    assert row["forecast_range_high_eur"] == 95.0


def test_monthly_history_does_not_claim_full_day_stats_from_midday_cluster(
        monkeypatch, tmp_path):
    monkeypatch.setattr(data, "datetime", _MidMonthDateTime)
    today = _MidMonthDateTime.now().date()
    day = today - timedelta(days=1)
    records = [{
        "kind": "cycle",
        "ts": f"{day.isoformat()}T12:{index * 5:02d}:00+02:00",
        "forecast_day_net_eur": float(index),
        "day_import_cost": 1.0,
        "day_export_reward": 2.0,
    } for index in range(8)]
    (tmp_path / f"ess-{day.isoformat()}.ndjson").write_text(
        "".join(json.dumps(record) + "\n" for record in records)
    )
    monkeypatch.setattr(data, "_env", lambda: {"HISTORY_DIR": str(tmp_path)})

    row = next(
        item for item in data.monthly_history()
        if item["date"] == day.isoformat()
    )

    assert row["forecast_raw_samples"] == 8
    assert row["forecast_samples"] == 3
    assert row["forecast_complete"] is False
    assert "forecast_q1_eur" not in row


def test_day_summary_idle_surplus_charges_battery_not_grid():
    # A future IDLE slot with PV surplus but a non-full battery charges the battery
    # (SoC up / cost basis down); it must NOT book phantom grid-export profit.
    now = datetime.now().astimezone().replace(hour=13, minute=0, second=0, microsecond=0)
    schedule = [{
        "time": now.isoformat(),
        "control_action": "IDLE",
        "grid_energy": -1.0,          # DP projects export, but battery isn't full
        "price": 0.25,
        "sell": 0.25,
        "soc_start": 40.0,
        "soc_end": 42.0,              # not full → surplus stored, no grid revenue
    }]

    summary = data.day_summary(schedule, None)

    today = next(d for d in summary["days"] if d["is_today"])
    assert today["forecast"]["export_kwh"] == 0.0
    assert today["forecast"]["export_rev"] == 0.0
    assert today["net"] == 0.0
    assert "projected_idle_net" not in today


def test_day_summary_idle_surplus_exports_when_battery_full():
    # Once the battery is full, IDLE PV surplus genuinely feeds the grid and books
    # the export revenue.
    now = datetime.now().astimezone().replace(hour=14, minute=0, second=0, microsecond=0)
    schedule = [{
        "time": now.isoformat(),
        "control_action": "IDLE",
        "grid_energy": -1.0,
        "price": 0.25,
        "sell": 0.25,
        "soc_start": 100.0,
        "soc_end": 100.0,            # full → real feed-in
    }]

    summary = data.day_summary(schedule, None)

    today = next(d for d in summary["days"] if d["is_today"])
    assert today["forecast"]["export_kwh"] == 1.0
    assert today["forecast"]["export_rev"] == 0.25
    assert today["net"] == -0.25      # −cost == €0.25 real projected profit


@pytest.mark.parametrize("price, available, reward", [(0, True, 0), (-.02, True, -.02), (0, False, None)])
def test_forward_export_economics_preserves_zero_negative_and_missing_rates(price, available, reward):
    start = datetime.fromisoformat("2027-01-01T12:00:00+01:00")
    schedule = [{
        "time": start.isoformat(),
        "control_action": "IDLE",
        "grid_energy": -1.0,
        "price": 0.10,
        "sell": price,
        "export_price_available": available,
        "soc_end": 100,
    }]
    actual = {"imp_cost": 0.50, "exp_rev": 0.01}
    day, = data.day_summary(schedule, actual, as_of=start)["days"]
    hour, = data.group_by_hour(schedule)

    assert day["forecast"]["export_kwh"] == 1
    assert day["forecast"]["export_rev"] == reward
    assert day["actual"]["export_rev"] == .01
    assert day["net"] == (None if reward is None else round(.49 - reward, 3))
    assert hour["net_cost"] == (None if reward is None else -reward)
    assert day["export_price_missing"] is not available
    assert hour["export_price_missing"] is not available


def test_day_summary_only_counts_unelapsed_part_of_current_buy_and_sell_slot():
    """Live counters own elapsed time; the forecast owns only what remains."""
    start = datetime.now().astimezone().replace(
        hour=14, minute=0, second=0, microsecond=0
    )
    as_of = start + timedelta(minutes=5)
    schedule = [
        {
            "time": start.isoformat(), "grid_energy": 3.75,
            "price": 0.20, "sell": 0.20, "soc_end": 50.0,
        },
        {
            "time": start.isoformat(), "grid_energy": -3.75,
            "price": 0.30, "sell": 0.30, "control_action": "SELL",
            "soc_end": 50.0,
        },
    ]

    summary = data.day_summary(
        schedule,
        {"imp_kwh": 1.0, "imp_cost": 0.20, "exp_kwh": 1.0, "exp_rev": 0.30},
        as_of=as_of,
    )

    today = next(day for day in summary["days"] if day["is_today"])
    # Ten of the fifteen minutes remain: 2.5 kWh of each planned grid flow.
    assert today["forecast"] == {
        "import_kwh": 2.5, "import_cost": 0.5,
        "export_kwh": 2.5, "export_rev": 0.75,
    }
    assert today["combined"] == {
        "import_kwh": 3.5, "import_cost": 0.7,
        "export_kwh": 3.5, "export_rev": 1.05,
    }


def test_group_by_hour_idle_surplus_charges_battery_not_grid(monkeypatch, tmp_path):
    monkeypatch.setattr(data, "_env", lambda: {"HISTORY_DIR": str(tmp_path)})
    now = datetime.now().astimezone().replace(hour=14, minute=0, second=0, microsecond=0)
    slot = {
        "time": now.isoformat(),
        "control_action": "IDLE",     # forward (not settled)
        "grid_energy": -1.0,
        "price": 0.25,
        "sell": 0.25,
        "pv": 1.5,
        "load": 0.5,
        "soc_start": 40.0,
        "soc_end": 42.0,              # not full → surplus stored, no grid revenue
    }

    hours = data.group_by_hour([slot])

    hour = hours[0]
    assert hour["export_kwh"] == 0.0
    assert hour["net_cost"] == 0.0
    assert hour["grid_kwh"] == -1.0   # raw projected flow still shown
    assert "projected_idle_net" not in hour


def test_previous_day_summary_uses_cumulative_counters_not_settlement_sum(monkeypatch, tmp_path):
    # Regression (2026-07-10): the Timeline previous-day total must match the Trends
    # monthly chart. Both now read the authoritative cumulative day counters, so a
    # dropped per-slot settlement can't make the two views disagree.
    monkeypatch.setattr(data, "_env", lambda: {"HISTORY_DIR": str(tmp_path)})
    day = datetime.now().date() - timedelta(days=1)
    base = datetime.now().astimezone().replace(
        year=day.year, month=day.month, day=day.day, hour=10, minute=0, second=0, microsecond=0)
    recs = [
        {"kind": "cycle", "ts": base.isoformat(), "day_import_cost": 2.0, "day_export_reward": 1.0},
        {"kind": "settlement", "slot_start": base.isoformat(),
         "slot_end": (base + timedelta(minutes=15)).isoformat(),
         "actual_cost": 0.5, "actual_reward": 1.0, "actual_import_kwh": 1.0, "actual_export_kwh": 3.0},
        # Cumulative counters jump (a mid-slot re-optimize the per-slot settlement missed):
        {"kind": "cycle", "ts": (base + timedelta(minutes=15)).isoformat(),
         "day_import_cost": 5.0, "day_export_reward": 2.0},
        {"kind": "settlement", "slot_start": (base + timedelta(minutes=15)).isoformat(),
         "slot_end": (base + timedelta(minutes=30)).isoformat(),
         "actual_cost": 0.5, "actual_reward": 0.0, "actual_import_kwh": 1.0, "actual_export_kwh": 0.0},
    ]
    (tmp_path / f"ess-{day.isoformat()}.ndjson").write_text(
        "".join(json.dumps(r) + "\n" for r in recs))

    out = data.previous_day_schedule(days_back=1)
    # Per-slot actual_cost sums to 1.0, but the cumulative counters say 5.0 import / 2.0 export.
    assert out["summary"]["import_cost"] == 5.0
    assert out["summary"]["export_rev"] == 2.0
    assert out["summary"]["net"] == 3.0        # 5.0 - 2.0, NOT the 0.0 the per-slot sum would give
    assert out["available"] is True


def test_day_totals_uses_last_reading_not_max_across_midnight_rollover(tmp_path):
    # The first cycle written just after midnight still holds YESTERDAY's cumulative
    # counters (Tibber resets a moment later). _day_totals must take the FINAL reading,
    # not the max — otherwise a profitable day (real end: import 5.65 / reward 8.12 =
    # +2.47) is reported as a loss because max() picks yesterday's stale import 9.10.
    path = tmp_path / "ess-2026-07-03.ndjson"
    rows = [
        {"kind": "cycle", "day_import_cost": 9.10, "day_export_reward": 7.17,
         "day_import_kwh": 30.0, "day_export_kwh": 25.0},   # stale: yesterday's totals
        {"kind": "cycle", "day_import_cost": 0.07, "day_export_reward": 0.0,
         "day_import_kwh": 0.2, "day_export_kwh": 0.0},      # after the midnight reset
        {"kind": "cycle", "day_import_cost": 5.65, "day_export_reward": 8.12,
         "day_import_kwh": 18.0, "day_export_kwh": 28.0},    # end of day
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))

    t = data._day_totals(str(path))

    assert t["import_cost"] == 5.65      # not 9.10 (the stale max)
    assert t["export_reward"] == 8.12
    assert t["import_kwh"] == 18.0
    assert t["export_kwh"] == 28.0
    assert round(t["export_reward"] - t["import_cost"], 2) == 2.47   # profit, not −0.99


def test_day_totals_ignores_trailing_null_counter(tmp_path):
    # A malformed/partial LAST record (null counter) must fall back to the prior valid
    # reading, not drop the whole day.
    path = tmp_path / "ess-2026-07-03.ndjson"
    rows = [
        {"kind": "cycle", "day_import_cost": 1.00, "day_export_reward": 2.00},
        {"kind": "cycle", "day_import_cost": 3.00, "day_export_reward": 4.00},
        {"kind": "cycle", "day_import_cost": None, "day_export_reward": None},
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))

    t = data._day_totals(str(path))

    assert t["import_cost"] == 3.00
    assert t["export_reward"] == 4.00


def test_tesla_usage_includes_durable_streaming_signals(monkeypatch, tmp_path):
    # tesla_usage() now just delegates to tesla_budget.usage_snapshot(), which durably persists
    # Streaming Signals in the same file as command/data/wake -- no more ephemeral GlobalState
    # fallback that lost the count on every restart.
    from lib import tesla_budget as tb

    path = str(tmp_path / "budget.json")
    monkeypatch.setattr(data, "_env", lambda: {"TESLA_BUDGET_STATE_PATH": path})
    tb.seed_month_usage({"command": 5, "data": 2, "wake": 1}, path)
    tb.seed_signal_count(1334, path)

    usage = data.tesla_usage()

    assert usage["categories"]["command"]["count"] == 5
    assert usage["streaming"]["count"] == 1334
    assert usage["streaming"]["cost"] == round(1334 * tb.STREAMING_SIGNAL_COST_USD, 4)


def test_day_summary_keeps_actuals_when_optimizer_has_no_schedule():
    now = datetime.now().astimezone()
    summary = data.day_summary([], {'imp_kwh': 59.416, 'imp_cost': 21.827282,
                                   'exp_kwh': 0, 'exp_rev': 0}, as_of=now)
    today = summary['days'][0]
    assert today['is_today']
    assert today['forecast_available'] is False
    assert today['actual']['import_kwh'] == 59.416
    assert today['net'] == 21.827
