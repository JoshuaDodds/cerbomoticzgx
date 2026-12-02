"""Fresh device constraints and measured ESS delivery, without control writes."""

import math
import threading
import time


# Stable device paths already used by this installation. Retained broker copies
# have no trustworthy measurement time and cannot establish current permission.
DEVICE_PATHS = {
    'discharge_allowed': 'vebus/276/Bms/AllowToDischarge',
    'sustain': 'vebus/276/Hub4/Sustain',
    'max_discharge_current': 'battery/512/Info/MaxDischargeCurrent',
    'minimum_cell_voltage': 'battery/512/System/MinCellVoltage',
    'hardware_min_soc': 'settings/0/Settings/CGwacs/BatteryLife/MinimumSocLimit',
    'system_state': 'system/0/SystemState/State',
}
_observations = {}
_lock = threading.Lock()


def observe(path, value, *, retained=False, now=None):
    """Cache only finite, live measurements; never renew freshness on replay."""
    if retained or path not in DEVICE_PATHS.values():
        return
    try:
        value = float(value)
    except (TypeError, ValueError):
        return
    if not math.isfinite(value):
        return
    with _lock:
        _observations[path] = (value, time.monotonic() if now is None else now)


def snapshot(*, now=None, max_age=120.0):
    now = time.monotonic() if now is None else now
    with _lock:
        observations = dict(_observations)
    return {
        key: {'value': observations[path][0],
              'age_seconds': round(now - observations[path][1], 2)}
        for key, path in DEVICE_PATHS.items()
        if path in observations and 0 <= now - observations[path][1] <= max_age
    }


def discharge_block_reason(observations, soc):
    """Only explicit fresh constraints block the current planning interval.

    Missing telemetry is unknown, not an instruction to disable the battery.
    Never extrapolate a transient BMS restriction across tomorrow's schedule.
    """
    values = {key: row['value'] for key, row in observations.items()}
    if values.get('discharge_allowed') == 0:
        return 'Battery management currently prohibits discharge'
    if values.get('max_discharge_current') == 0:
        return 'Battery discharge current limit is zero'
    if values.get('sustain') == 1:
        return 'Victron is sustaining the battery after low voltage'
    if 'hardware_min_soc' in values and soc <= values['hardware_min_soc']:
        return 'Battery is at the observed Victron minimum SoC'
    return None


def delivery_shortfall(settlement):
    """Classify substantial measured misses, not a noisy endpoint power sample."""
    if settlement.get('incomplete'):
        return None
    try:
        predicted = float(settlement['predicted_grid_kwh'])
        imported = float(settlement['actual_import_kwh'])
        start = float(settlement['soc_start'])
        end = float(settlement['soc_end'])
        if not all(map(math.isfinite, (predicted, imported, start, end))):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    action = settlement.get('predicted_control_action')
    if action == 'IDLE' and predicted <= .05 and imported >= .25 and end >= start - .2:
        return 'Expected battery self-supply did not materialize; check device constraints'
    if action == 'BUY' and end < start - .5:
        return 'Battery SoC fell during planned charging; check charge delivery'
    return None
