"""Price the energy delivered in each interval under the Dutch Tibber tariff."""

import math
from datetime import datetime
from zoneinfo import ZoneInfo


AMSTERDAM = ZoneInfo("Europe/Amsterdam")
CUTOVER = datetime(2027, 1, 1, tzinfo=AMSTERDAM)


def uses_separate_export(start: datetime) -> bool:
    if start.tzinfo is None:
        start = start.replace(tzinfo=AMSTERDAM)
    return start >= CUTOVER


def exchange_price(point):
    """Use only the spot component of a confirmed quarter-hour price."""
    if point.get("resolution") != "QUARTER_HOURLY":
        return None
    try:
        price = float(point["energy"])
    except (KeyError, TypeError, ValueError):
        return None
    return price if math.isfinite(price) else None


def export_rate(start, buy, spot, legacy_factor, legacy_fee):
    if uses_separate_export(start):
        return spot
    return buy * legacy_factor - legacy_fee


def feed_in_limit(start, buy, sell):
    """Return None when an export rate is unavailable, preserving the cap."""
    if not uses_separate_export(start):
        return buy < 0
    return None if sell is None else sell < 0
