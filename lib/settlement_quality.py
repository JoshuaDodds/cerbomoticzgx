"""Conservative interval validation shared by accounting and historical views."""

import math
from datetime import datetime


def interval_issue(record, capacity_kwh=42.0, max_battery_kw=32.0, max_grid_kw=32.0):
    if record.get('incomplete'):
        return 'Measurement gap; interval energy is unknown'
    if record.get('grid_meter_quality') in ('stale', 'missing', 'recovery'):
        return 'Grid measurements unavailable or recovering; interval energy is unknown'
    try:
        start = datetime.fromisoformat(record['slot_start'])
        end = datetime.fromisoformat(record['slot_end'])
        hours = (end.timestamp() - start.timestamp()) / 3600
        slot_h = float(record.get('slot_duration_h') or .25)
        if hours <= 0 or hours > slot_h * 1.6:
            return 'Measurement gap; interval energy is unknown'
        first, last = record.get('soc_start'), record.get('soc_end')
        if first is not None and last is not None:
            delta = abs(float(last) - float(first)) * capacity_kwh / 100
            if not math.isfinite(delta) or delta > max_battery_kw * hours * 1.5 + .3:
                return 'Battery telemetry discontinuity; charging cannot be inferred'
        for key in ('actual_import_kwh', 'actual_export_kwh'):
            value = record.get(key)
            if value is not None and (not math.isfinite(float(value))
                                     or float(value) > max_grid_kw * hours * 1.5 + .15):
                return 'Meter catch-up exceeds interval capacity; energy timing is unknown'
    except (KeyError, TypeError, ValueError, OverflowError):
        return None  # legacy rows without interval bounds retain existing treatment
    return None


def timestamp_fresh(value, now, max_age=120):
    try:
        stamp = datetime.fromisoformat(str(value))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=now.tzinfo)
        return -30 <= (now - stamp).total_seconds() <= max_age
    except (TypeError, ValueError):
        return False
