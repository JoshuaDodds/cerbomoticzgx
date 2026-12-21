"""Measured interval-energy household profiles, independent of device control."""

import math
from datetime import datetime
from statistics import mean


def measured_load_profile(records, now, days=7):
    """Return kW by local quarter-hour from completed, EV-excluded settlements.

    Prefer integrated energy to a single instantaneous power sample. Only prior
    days train the profile, so today's partial data cannot give some clock times
    a different training window. Deduplicate by day and quarter-hour.
    """
    samples = {}
    for row in records:
        if (row.get('kind') != 'settlement' or row.get('incomplete')
                or row.get('load_meter_quality') != 'measured'
                or row.get('ev_meter_quality') != 'measured'):
            continue
        try:
            start = datetime.fromisoformat(row['slot_start'])
            end = datetime.fromisoformat(row['slot_end'])
            if start.tzinfo is None or end.tzinfo is None:
                continue
            start = start.astimezone(now.tzinfo)
            age = (now.date() - start.date()).days
            hours = (end.timestamp() - start.timestamp()) / 3600.0
            energy = float(row['base_load_kwh'])
            if (not 1 <= age <= days or end > now or not .20 <= hours <= .30
                    or not math.isfinite(energy) or energy < 0):
                continue
            kw = energy / hours
            if kw > 30:
                continue
            key = f'{start.hour:02d}:{start.minute // 15 * 15:02d}'
            samples[(start.date(), key)] = (age, kw)
        except (KeyError, TypeError, ValueError):
            continue
    buckets = {}
    for (_, key), sample in samples.items():
        buckets.setdefault(key, []).append(sample)
    result = {}
    for key, values in buckets.items():
        if len(values) < 3:
            continue
        recent = [kw for age, kw in values if age <= 3]
        # Recent demand tracks seasonal changes; the week stabilizes appliance
        # timing. Integrated, quality-qualified spikes represent real energy.
        weekly = mean(kw for _, kw in values)
        result[key] = .5 * mean(recent) + .5 * weekly if recent else weekly
    return result
