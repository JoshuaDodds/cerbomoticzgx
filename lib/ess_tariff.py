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


def price_interval_hours(points):
    """Use Tibber's declared interval even when a sparse response has gaps.

    Legacy price series lack resolution metadata. For those series, infer the
    interval from sorted starts, retaining the historic hourly default.
    """
    if points:
        resolution = points[0].get("resolution")
        if resolution == "QUARTER_HOURLY":
            return 0.25
        if resolution == "HOURLY":
            return 1.0
    gaps = (later["start"].timestamp() - earlier["start"].timestamp()
            for earlier, later in zip(points, points[1:]))
    return min((gap for gap in gaps if gap > 0), default=3600) / 3600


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


def export_limit_kwh(start, buy, sell, protection_enabled, capacity_kwh):
    """Metered export allowed by both the site's power limit and tariff policy."""
    if protection_enabled and feed_in_limit(start, buy, sell):
        return 0.0
    return capacity_kwh
