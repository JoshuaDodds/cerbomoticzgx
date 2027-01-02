"""Read-only comparison of measured grid flows with a solar-first battery replay."""

from dataclasses import dataclass
from datetime import datetime, timezone
import math
from statistics import median

from lib.settlement_quality import interval_issue
from lib.ess_tariff import feed_in_limit


QUARTER_SECONDS = 900
ENDPOINT_TOLERANCE_SECONDS = 90


@dataclass(frozen=True)
class BaselineBattery:
    capacity_kwh: float
    reserve_percent: float
    max_charge_kw: float
    max_discharge_kw: float
    charge_efficiency: float
    discharge_efficiency: float
    max_export_kw: float
    avoid_paid_export: bool = False

    @classmethod
    def from_settings(cls, settings):
        def setting(key, default, minimum, maximum):
            value = _finite(settings.get(key))
            return default if value is None or value < minimum or value > maximum else value

        winter = str(settings.get("WINTER_MODE", "")).lower() in {"true", "1", "yes", "on"}
        reserve_key = "MIN_SOC_RESERVE_WINTER" if winter else "MIN_SOC_RESERVE_SUMMER"
        return cls(
            capacity_kwh=setting("BATTERY_CAPACITY_KWH", 42., .01, 100000.),
            reserve_percent=setting(reserve_key, 40. if winter else 5., 0., 100.),
            max_charge_kw=setting("ESS_MAX_CHARGE_KW", 13., 0., 100000.),
            max_discharge_kw=setting("ESS_MAX_DISCHARGE_KW", 15., 0., 100000.),
            charge_efficiency=setting("AC_DC_CHARGE_EFFICIENCY", .96, .01, 1.),
            discharge_efficiency=setting("AC_DC_DISCHARGE_EFFICIENCY", .96, .01, 1.),
            max_export_kw=setting("ESS_MAX_GRID_EXPORT_KW", 13., 0., 100000.),
            avoid_paid_export=str(settings.get("NEGATIVE_PRICE_FEED_IN_LIMIT_ENABLED", "true")).lower()
            in {"true", "1", "yes", "on"},
        )


@dataclass(frozen=True)
class MeasuredQuarter:
    timestamp: int
    buy: float
    sell: float
    import_kwh: float
    export_kwh: float
    load_kwh: float
    pv_kwh: float
    opening_dc_kwh: float
    closing_dc_kwh: float


def _finite(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _timestamp(value):
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            return stamp.timestamp()
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _quarter(record, battery):
    if record.get("kind") != "settlement" or record.get("quality_issue"):
        return None
    if record.get("grid_meter_quality") not in (None, "measured"):
        return None
    if record.get("load_meter_quality") not in (None, "measured"):
        return None
    start = _timestamp(record.get("slot_start"))
    end = _timestamp(record.get("slot_end"))
    if start is None or end is None:
        return None
    timestamp = round(start / QUARTER_SECONDS) * QUARTER_SECONDS
    drift = abs(start - timestamp) + abs(end - timestamp - QUARTER_SECONDS)
    if (abs(start - timestamp) > ENDPOINT_TOLERANCE_SECONDS
            or abs(end - timestamp - QUARTER_SECONDS) > ENDPOINT_TOLERANCE_SECONDS):
        return None
    if interval_issue(
        record, capacity_kwh=battery.capacity_kwh,
        max_battery_kw=max(battery.max_charge_kw, battery.max_discharge_kw),
        max_grid_kw=max(32., battery.max_export_kw),
    ):
        return None
    buy, sell = (_finite(record.get(key)) for key in ("price_buy", "price_sell"))
    load, pv, imported, exported = (_finite(record.get(key)) for key in (
        "actual_load_kwh", "actual_pv_kwh", "actual_import_kwh", "actual_export_kwh",
    ))
    start_soc, end_soc = (_finite(record.get(key)) for key in ("soc_start", "soc_end"))
    if buy is None or sell is None:
        return None
    if any(value is None or value < 0 for value in (load, pv, imported, exported)):
        return None
    if any(value is None or not 0 <= value <= 100 for value in (start_soc, end_soc)):
        return None
    evidence = (record.get("grid_meter_quality") == "measured",
                record.get("load_meter_quality") == "measured", -drift)
    return evidence, MeasuredQuarter(
        timestamp, buy, sell, imported, exported, load, pv,
        start_soc * battery.capacity_kwh / 100, end_soc * battery.capacity_kwh / 100,
    )


def compare_week(records, start_epoch, end_epoch, battery):
    """Compare the same valid quarters and normalize stored energy at segment ends.

    Missing intervals cannot tell us what the baseline would have done. Each
    contiguous run starts from observed SoC, and both policies value their final
    usable DC energy at the same weekly median avoided purchase price.
    """
    by_timestamp = {}
    for record in records:
        parsed = _quarter(record, battery)
        if parsed is None:
            continue
        evidence, row = parsed
        if not start_epoch <= row.timestamp < end_epoch:
            continue
        previous = by_timestamp.get(row.timestamp)
        if previous is None or evidence > previous[0]:
            by_timestamp[row.timestamp] = parsed
    rows = [by_timestamp[stamp][1] for stamp in sorted(by_timestamp)]
    expected = round((end_epoch - start_epoch) / QUARTER_SECONDS)
    result = {
        "matched_quarters": len(rows),
        "expected_quarters": expected,
        "coverage": len(rows) / expected if expected > 0 else 0.,
        "reserve_percent": battery.reserve_percent,
        "avoid_paid_export": battery.avoid_paid_export,
        "available": bool(rows),
    }
    if not rows:
        return result

    # Usable AC energy remaining in storage avoids an import. Zero bounds the
    # value when the week's median purchase price is negative.
    stored_value = max(0., median(row.buy for row in rows)) * battery.discharge_efficiency
    reserve = battery.capacity_kwh * battery.reserve_percent / 100
    measured_cost = baseline_cost = 0.
    measured_discharge = baseline_discharge = 0.
    terminal_credit = 0.
    segments = 0
    previous_row = None
    baseline_soc = 0.
    for row in rows:
        if (previous_row is None
                or row.timestamp != previous_row.timestamp + QUARTER_SECONDS
                or not math.isclose(row.opening_dc_kwh, previous_row.closing_dc_kwh, abs_tol=.01)):
            if previous_row is not None:
                terminal_credit += (previous_row.closing_dc_kwh - baseline_soc) * stored_value
            baseline_soc = row.opening_dc_kwh
            segments += 1

        measured_cost += row.import_kwh * row.buy - row.export_kwh * row.sell
        measured_discharge += max(0., row.opening_dc_kwh - row.closing_dc_kwh)
        deficit = row.load_kwh - row.pv_kwh
        if deficit >= 0:
            delivered = min(deficit, battery.max_discharge_kw / 4,
                            max(0., baseline_soc - reserve) * battery.discharge_efficiency)
            discharged = delivered / battery.discharge_efficiency
            baseline_soc -= discharged
            baseline_discharge += discharged
            baseline_cost += (deficit - delivered) * row.buy
        else:
            surplus = -deficit
            charge = min(surplus, battery.max_charge_kw / 4,
                         max(0., battery.capacity_kwh - baseline_soc) / battery.charge_efficiency)
            baseline_soc += charge * battery.charge_efficiency
            exported = min(surplus - charge, battery.max_export_kw / 4)
            if battery.avoid_paid_export and feed_in_limit(
                datetime.fromtimestamp(row.timestamp, timezone.utc), row.buy, row.sell,
            ):
                exported = 0.
            baseline_cost -= exported * row.sell
        previous_row = row

    terminal_credit += (rows[-1].closing_dc_kwh - baseline_soc) * stored_value
    result.update(
        segments=segments,
        measured_grid_cost_eur=round(measured_cost, 2),
        baseline_grid_cost_eur=round(baseline_cost, 2),
        stored_energy_adjustment_eur=round(terminal_credit, 2),
        stored_energy_value_eur_per_dc_kwh=round(stored_value, 4),
        savings_eur=round(baseline_cost - measured_cost + terminal_credit, 2),
        measured_discharge_kwh=round(measured_discharge, 2),
        baseline_discharge_kwh=round(baseline_discharge, 2),
        measured_equivalent_cycles=round(measured_discharge / battery.capacity_kwh, 3),
        baseline_equivalent_cycles=round(baseline_discharge / battery.capacity_kwh, 3),
    )
    return result
