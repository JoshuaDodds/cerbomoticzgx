import tibber
import asyncio
import time
from lib.ess_tariff import uses_separate_export

import requests
import json
import math
import os
import threading
import importlib

from datetime import datetime, timezone, timedelta
from dateutil import parser, tz

# Tibber GraphQL endpoint used for direct price queries (needed to request
# quarter-hourly resolution, which the tibber python library does not expose).
TIBBER_GQL_URL = "https://api.tibber.com/v1-beta/gql"

from lib.config_retrieval import retrieve_setting
from lib.constants import logging, systemId0
from lib.domoticz_updater import domoticz_update
from lib.clients.mqtt_client_factory import VictronClient

logging.getLogger("gql.transport").setLevel(logging.ERROR)

tzinfos = {"UTC": tz.gettz(retrieve_setting('TIMEZONE'))}


# The tibber library fetches the GraphQL schema over the network IN the Account()
# constructor, so initialising it inline would block import (and thus the whole
# service start) — and crash outright if Tibber is down. Start with no account and
# populate it from a background daemon thread that retries with backoff, so a slow
# or unreachable Tibber can never block or crash startup. The single consumer
# (``live_measurements``) reads ``_home`` at call time and skips if not ready yet.
account = None
_home = None


def _account_init_worker(delay: float = 5.0):
    global account, _home
    token = retrieve_setting('TIBBER_ACCESS_TOKEN')
    while True:
        try:
            acct = tibber.Account(token)
            account, _home = acct, (acct.homes[0] if acct.homes else None)
            logging.info("Tibber: account initialised.")
            return
        except Exception as e:                      # network/timeout/transport errors
            logging.warning("Tibber: account init failed (retry in %ss): %s", int(delay), e)
            time.sleep(delay)
            delay = min(delay * 2, 60.0)            # exponential backoff, capped at 60s


client = VictronClient().get_client()

_last_live_sample = (None, None)
_PRICE_CACHE = {}
_PRICE_CACHE_LOCK = threading.Lock()
DEFAULT_PRICE_CACHE_PATH = "/dev/shm/cerbo_tibber_price_cache.json"


class _TibberBackoffCompatibility:
    """Correct tibber.py's invalid reconnect exception list locally.

    tibber.py 0.6/0.7 passes a ``list`` to ``backoff.on_exception``. Python's
    ``except`` statement accepts an exception class or tuple, never a list, so
    the first websocket timeout otherwise terminates gql's background reconnect
    task with ``TypeError``. Keep the compatibility shim scoped to tibber's home
    module and include the raw timeout raised by current gql/websockets versions.
    """

    def __init__(self, wrapped):
        self._wrapped = wrapped

    def __getattr__(self, name):
        return getattr(self._wrapped, name)

    def on_exception(self, wait_gen, exception, *args, **kwargs):
        if isinstance(exception, list):
            exception = tuple(exception)
            if TimeoutError not in exception:
                exception += (TimeoutError,)
        return self._wrapped.on_exception(
            wait_gen, exception, *args, **kwargs
        )


def _install_tibber_backoff_compatibility(home) -> bool:
    """Install the reconnect fix only in the module defining this Tibber home."""
    try:
        module = importlib.import_module(type(home).__module__)
        current = getattr(module, "backoff")
    except (ImportError, AttributeError):
        return False
    if not isinstance(current, _TibberBackoffCompatibility):
        module.backoff = _TibberBackoffCompatibility(current)
    return True


def _install_tibber_query_compatibility():
    """Apply the same retry repair before Account's first network query."""
    try:
        module = importlib.import_module("tibber.networking.query_executor")
        current = getattr(module, "backoff")
    except (ImportError, AttributeError):
        return False
    if not isinstance(current, _TibberBackoffCompatibility):
        module.backoff = _TibberBackoffCompatibility(current)
    return True


_install_tibber_query_compatibility()
threading.Thread(target=_account_init_worker, name="tibber-account-init", daemon=True).start()


def _install_tibber_close_compatibility(home):
    """Use gql's public lifecycle API, not tibber.py's removed transport fields."""
    if not hasattr(home, '_websocket_client'):
        return

    async def close():
        websocket_client = home._websocket_client
        if websocket_client is not None:
            await websocket_client.close_async()
            if home._websocket_client is websocket_client:
                home._websocket_client = None

    # The library also calls this on normal subscription completion.
    home.close_websocket_connection = close


async def live_measurements(home=None):
    # Resolve the account-backed home at CALL time (it's initialised in the
    # background), and skip gracefully if Tibber isn't ready yet — the caller/
    # scheduler will retry.
    home = home if home is not None else _home
    if home is None:
        logging.warning("Tibber: live_measurements skipped — account not ready yet.")
        return

    last_received = time.time()
    display_timezone = tz.gettz(retrieve_setting('TIMEZONE') or 'Europe/Amsterdam')

    @home.event("live_measurement")
    async def log_accumulated(data):
        nonlocal last_received
        global _last_live_sample
        try:
            # A replayed/stale provider sample must not reset the watchdog or
            # label old cumulative counters as newly measured.
            ts = parser.isoparse(str(data.timestamp))
            if ts.tzinfo is None or not -30 <= time.time() - ts.timestamp() <= 120:
                return
            previous_home, previous_timestamp = _last_live_sample
            if previous_home is home and ts.timestamp() <= previous_timestamp:
                return
            logging.debug(f"Tibber: Imported: {data.accumulated_consumption or 0.000} kWh / {data.accumulated_cost or 0.00} {data.currency} :: "
                          f"Exported: {data.accumulated_production or 0.000} kWh / {data.accumulated_reward or 0.00} {data.currency} :: "
                          f"Pwr Factor: {data.power_factor or 0.000} :: Avg Pwr: {data.average_power} Watts")

            # update mqtt topics
            client.publish("Tibber/home/energy/day/imported", payload=f"{{\"value\": \"{data.accumulated_consumption}\"}}", retain=True)
            client.publish("Tibber/home/energy/day/cost", payload=f"{{\"value\": \"{data.accumulated_cost or 0.00}\"}}", retain=True)
            client.publish("Tibber/home/energy/day/exported", payload=f"{{\"value\": \"{data.accumulated_production}\"}}", retain=True)
            client.publish("Tibber/home/energy/day/reward", payload=f"{{\"value\": \"{data.accumulated_reward or 0.00}\"}}", retain=True)
            client.publish("Tibber/home/energy/day/import_peak", payload=f"{{\"value\": \"{data.max_power}\"}}", retain=True)
            client.publish("Tibber/home/energy/day/export_peak", payload=f"{{\"value\": \"{data.max_power_production}\"}}", retain=True)
            client.publish("Tibber/home/energy/day/average_power", payload=f"{{\"value\": \"{data.average_power}\"}}", retain=True)
            client.publish("Tibber/home/energy/day/last_update_source",
                           payload=json.dumps({"value": ts.isoformat()}), retain=True)
            display_time = ts.astimezone(display_timezone).strftime("%Y-%m-%d %H:%M:%S")
            client.publish("Tibber/home/energy/day/last_update",
                           payload=json.dumps({"value": display_time}), retain=True)
            _last_live_sample = (home, ts.timestamp())
            last_received = time.time()

            # Update domoticz
            day_total = None
            if data.accumulated_cost and data.accumulated_reward:
                day_total = round(data.accumulated_reward - data.accumulated_cost, 2)
            if day_total:
                if day_total > 0.00:
                    counter_for_dz = str(day_total).replace('.', '')
                else:
                    counter_for_dz = str(0.00)
            else:
                counter_for_dz = str(0.00)

            await asyncio.to_thread(
                domoticz_update, f"N/{systemId0}/Tibber/home/energy/day/euro_day_total",
                counter_for_dz, f"Tibber Total: {day_total}")

        except Exception as CallbackError:
            logging.info(f"tibber_api: Error encountered during live measurement data callback method log_accumulated(). Error: {CallbackError}")

    logging.info("Tibber: Live measurements starting...")
    try:
        from lib.stream_watchdog import watch_stream
        _install_tibber_backoff_compatibility(home)
        _install_tibber_close_compatibility(home)
        home.tibber_client.user_agent = f"cerbomoticzgx/{retrieve_setting('VERSION')}"
        await watch_stream(
            home.start_websocket_loop(retries=None, retry_interval=10),
            lambda: last_received)
    finally:
        try:
            await asyncio.wait_for(home.close_websocket_connection(), timeout=10)
        except Exception as error:
            # Best-effort cleanup only: preserve the original receive failure.
            logging.warning("Tibber: stream cleanup failed: %s", error)
        finally:
            # tibber.py exposes no unregister API. Remove only our own callback
            # to avoid duplicate publications after reconnecting this same home.
            callbacks = getattr(home, '_callbacks', {}).get('live_measurement', [])
            if log_accumulated in callbacks:
                callbacks.remove(log_accumulated)


def dip_peak_data(caller=None, level="CHEAP", day=0, price_cap=0.22):
    """
    :param: str: level = "CHEAP", "EXPENSIVE", "NORMAL"
    :param: int: 0 = "today" or 1 = "tomorrow"
    """
    data = []

    _account = tibber.Account(retrieve_setting('TIBBER_ACCESS_TOKEN'))
    home = _account.homes[0]

    prices = home.current_subscription.price_info.today if day == 0 else home.current_subscription.price_info.tomorrow

    if not prices:
        return data

    for i in range(1, len(prices) + 1):
        if day == 0:
            hour = today_price_points(home, i)
            if level in hour[2] and time.localtime()[3] <= today_price_points(home, i)[0].hour and hour[3] <= price_cap:
                logging.info(f"{caller}: Today: {hour[2]} at {hour[0]} for {hour[3]}")
                data.append(str(hour[0]).replace(":00:00", ""))

        if day == 1:
            hour = tomorrow_price_points(home, i)
            if level in hour[2] and hour[3] <= price_cap:
                logging.info(f"{caller}: Tomorrow: {hour[2]} at {hour[0]} for {hour[3]}")
                data.append(str(hour[0]).replace(":00:00", ""))

    return data

def publish_pricing_data(caller):
    try:
        _account = tibber.Account(retrieve_setting('TIBBER_ACCESS_TOKEN'))
        home = _account.homes[0]

        mqtt_publish_lowest_price_points(home)
        mqtt_publish_highest_price_points(home)
        mqtt_publish_current_price(home)

        # Publish all price points for AI optimizer. Accept any truthy form of
        # the flag ("1", "true", "yes", "on", "True") for consistency with the
        # EnergyBroker truthiness check.
        ai_flag = str(retrieve_setting('AI_POWERED_ESS_ALGORITHM') or "").strip().lower()
        if ai_flag in {"1", "true", "yes", "on"}:
            mqtt_publish_all_prices(home)

        # c = _account.websession.close()
        # c.close()
        # del home, _account

        logging.debug(f"Tibber: (called from {caller}): retrieved and published Tibber pricing data to mqtt bus.")

    except Exception as e:
        logging.error(f"Tibber: (publish_pricing_data) (Error): {e}")

def mqtt_publish_all_prices(home):
    """
    Publishes all available price points (today and tomorrow) to MQTT for the AI optimizer.
    """
    try:
        prices = []
        if home.current_subscription.price_info.today:
            prices.extend(home.current_subscription.price_info.today)
        if home.current_subscription.price_info.tomorrow:
            prices.extend(home.current_subscription.price_info.tomorrow)

        if prices:
            # Sort by time just in case, though usually they are sorted
            prices.sort(key=lambda x: x.starts_at)

            # Create a simplified list of dicts
            price_list = []
            for p in prices:
                 price_list.append({
                     "start": p.starts_at,
                     "total": p.total,
                     "level": p.level
                 })

            # Publish as a single JSON blob
            import json
            payload = json.dumps(price_list)
            client.publish("Tibber/home/price_info/all", payload=payload, qos=0, retain=True)
            logging.debug(f"Tibber: Published {len(price_list)} price points to Tibber/home/price_info/all")

    except Exception as e:
        logging.error(f"Tibber: Error publishing all prices: {e}")

def _price_cache_path(resolution: str) -> str:
    configured = retrieve_setting('TIBBER_PRICE_CACHE_PATH') or DEFAULT_PRICE_CACHE_PATH
    root, ext = os.path.splitext(configured)
    ext = ext or ".json"
    return f"{root}_{resolution}{ext}"


def _parse_price_start(value):
    if isinstance(value, datetime):
        return value
    text = str(value)
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return parser.parse(text, tzinfos=tzinfos)


def _normalise_price_points(points: list) -> list:
    normalised = []
    for p in points or []:
        try:
            start_iso = _parse_price_start(p["start"]).isoformat()
            total = float(p["total"])
            if not math.isfinite(total):
                continue
            normalised.append({
                **{k: p[k] for k in ("energy", "resolution") if k in p},
                "start": start_iso,
                "total": total,
                "level": p.get("level"),
            })
        except (KeyError, TypeError, ValueError):
            continue
    normalised.sort(key=lambda x: x["start"])
    return normalised


def _local_now():
    zone = tz.gettz(str(retrieve_setting('TIMEZONE') or '').strip("'\"")) or tz.tzlocal()
    return datetime.now(zone)


def _has_next_day_prices(points: list, now=None) -> bool:
    now = now or _local_now()
    today = now.date()
    for point in _normalise_price_points(points):
        try:
            start = _parse_price_start(point["start"])
            if start.tzinfo and now.tzinfo:
                start = start.astimezone(now.tzinfo)
            if start.date() > today:
                return True
        except (KeyError, TypeError, ValueError):
            continue
    return False


def _next_day_prices_expected(now=None) -> bool:
    now = now or _local_now()
    return (now.hour, now.minute) >= (13, 5)


def _price_horizon(cached, fresh, resolution, now):
    """Combine valid quotes by delivery instant within Tibber's two local days."""
    today = now.date()
    tomorrow = today + timedelta(days=1)
    by_instant = {}
    for point in _normalise_price_points(cached) + _normalise_price_points(fresh):
        start = _parse_price_start(point["start"])
        if start.tzinfo is None:
            start = start.replace(tzinfo=now.tzinfo)
        if today <= start.astimezone(now.tzinfo).date() <= tomorrow:
            by_instant[start.timestamp()] = dict(point, resolution=resolution)
    slot_seconds = 900 if resolution == "QUARTER_HOURLY" else 3600
    if not by_instant or max(by_instant) + slot_seconds <= now.timestamp():
        return []
    return [by_instant[key] for key in sorted(by_instant)]


def _cache_price_points(resolution: str, points: list) -> list:
    """Return and persist the union of published slots for today and tomorrow.

    New quotes replace whole rows at the same delivery instant. Missing slots
    retain the last published quote from the same resolution, including across
    restarts. Calendar-day bounds also cover short and long clock-change days.
    """
    with _PRICE_CACHE_LOCK:
        now = _local_now()
        cached = _load_price_cache(resolution) or {}
        merged = _price_horizon(cached.get("points"), points, resolution, now)
        if not merged:
            return []
        payload = {"resolution": resolution, "fetched_at": now.astimezone(timezone.utc).isoformat(), "points": merged}
        _PRICE_CACHE[resolution] = payload
        try:
            path = _price_cache_path(resolution)
            directory = os.path.dirname(path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            tmp = f"{path}.tmp"
            with open(tmp, "w") as fh:
                json.dump(payload, fh)
            os.replace(tmp, path)
        except OSError as e:
            logging.debug("Tibber: could not write %s price cache: %s", resolution, e)
        return merged


def _load_price_cache(resolution: str) -> dict | None:
    cached = _PRICE_CACHE.get(resolution)
    if cached:
        return cached

    try:
        with open(_price_cache_path(resolution)) as fh:
            cached = json.load(fh)
        if isinstance(cached, dict) and cached.get("resolution") == resolution:
            return cached
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    return None


def _cached_price_points(resolution: str) -> list:
    """Return cached prices only when they still cover the current slot horizon."""
    cached = _load_price_cache(resolution)
    if not cached:
        return []

    return _price_horizon(cached.get("points"), [], resolution, _local_now())


def _fetch_price_points_graphql_once(resolution: str) -> list:
    """Query the Tibber GraphQL API directly for price points at the requested
    resolution.

    Tibber added ``priceInfo(resolution: QUARTER_HOURLY)`` (15-minute prices),
    which it bills on; the tibber python library does not expose this argument,
    so we issue the query ourselves. ``resolution`` is 'QUARTER_HOURLY' or
    'HOURLY'. Returns [] on any failure so the caller can fall back.
    """
    token = retrieve_setting('TIBBER_ACCESS_TOKEN')
    if not token:
        return []

    query = (
        "{ viewer { homes { currentSubscription { priceInfo("
        f"resolution: {resolution}"
        ") { today { total energy startsAt level } tomorrow { total energy startsAt level } } } } } }"
    )
    try:
        resp = requests.post(
            TIBBER_GQL_URL,
            json={"query": query},
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            timeout=10,
        )
        if resp.status_code != 200:
            logging.warning("Tibber: priceInfo(%s) query failed with HTTP %s", resolution, resp.status_code)
            return []

        payload = resp.json()
        if payload.get("errors"):
            logging.warning("Tibber: priceInfo(%s) returned GraphQL errors: %s", resolution, payload["errors"])
            return []

        homes = payload["data"]["viewer"]["homes"]
        price_info = homes[0]["currentSubscription"]["priceInfo"]

        points = []
        for bucket in ("today", "tomorrow"):
            for p in (price_info.get(bucket) or []):
                point = {"start": p["startsAt"], "total": p["total"], "level": p.get("level"),
                         "resolution": resolution}
                if p.get("energy") is not None:
                    point["energy"] = p["energy"]
                points.append(point)
        return points

    except (requests.RequestException, KeyError, TypeError, ValueError, IndexError) as e:
        logging.warning("Tibber: priceInfo(%s) fetch error: %s", resolution, e)
        return []


def _fetch_price_points_graphql(resolution: str, attempts: int = 3, retry_delay_s: float = 2.0) -> list:
    """Fetch GraphQL prices with short retry/backoff for transient failures."""
    attempts = max(1, int(attempts or 1))
    for attempt in range(1, attempts + 1):
        points = _fetch_price_points_graphql_once(resolution)
        if points:
            merged = _cache_price_points(resolution, points)
            if merged:
                return merged
        if attempt < attempts:
            logging.info(
                "Tibber: priceInfo(%s) unavailable; retrying (%s/%s).",
                resolution, attempt + 1, attempts,
            )
            time.sleep(max(0.0, retry_delay_s))
    return []


def _get_all_price_points_via_library() -> list:
    """Fallback: hourly price points via the tibber python library."""
    try:
        _account = tibber.Account(retrieve_setting('TIBBER_ACCESS_TOKEN'))
        home = _account.homes[0]

        prices = []
        if home.current_subscription.price_info.today:
             prices.extend([{'start': p.starts_at, 'total': p.total, 'level': p.level} for p in home.current_subscription.price_info.today])
        if home.current_subscription.price_info.tomorrow:
             prices.extend([{'start': p.starts_at, 'total': p.total, 'level': p.level} for p in home.current_subscription.price_info.tomorrow])

        return prices
    except Exception as e:
        logging.error(f"Tibber: Error getting all prices: {e}")
        return []


def get_all_price_points():
    """
    Returns a list of all available price points (today and tomorrow) as dicts
    of {'start': ISO-8601 str, 'total': float, 'level': str}. Used by the AI
    optimizer.

    Prefers quarter-hourly (15-minute) prices via a direct GraphQL query, which
    is how Tibber bills as of October 2025. Configure with TIBBER_PRICE_RESOLUTION
    ('QUARTER_HOURLY' default, or 'HOURLY'). Falls back to hourly library data if
    the direct query yields nothing (e.g. market/home does not support it yet).
    """
    resolution = str(retrieve_setting('TIBBER_PRICE_RESOLUTION') or 'QUARTER_HOURLY').strip().upper()
    if resolution not in ('QUARTER_HOURLY', 'HOURLY'):
        resolution = 'QUARTER_HOURLY'

    points = _fetch_price_points_graphql(resolution)
    if points:
        if (
            resolution == 'QUARTER_HOURLY'
            and _next_day_prices_expected()
            and not _has_next_day_prices(points)
        ):
            hourly_points = _fetch_price_points_graphql('HOURLY')
            if (hourly_points and _has_next_day_prices(hourly_points)
                    and not any(uses_separate_export(_parse_price_start(p["start"]))
                                for p in hourly_points)):
                logging.warning(
                    "Tibber: next-day quarter-hour prices unavailable after 13:05; using hourly prices for the 48h horizon."
                )
                return hourly_points

            cached = _cached_price_points('QUARTER_HOURLY')
            if cached and _has_next_day_prices(cached):
                logging.warning(
                    "Tibber: next-day quarter-hour prices unavailable after 13:05; using cached 48h quarter-hour prices."
                )
                return cached

            logging.warning(
                "Tibber: next-day quarter-hourly prices still unavailable after 13:05; using today-only quarter-hour horizon (%s points).",
                len(points),
            )
        return points

    if resolution == 'QUARTER_HOURLY':
        cached = _cached_price_points('QUARTER_HOURLY')
        if cached:
            logging.warning("Tibber: Quarter-hourly fetch failed; using cached quarter-hourly prices.")
            return cached

        # Try hourly via GraphQL before falling all the way back to the library.
        points = _fetch_price_points_graphql('HOURLY')
        if points:
            logging.warning("Tibber: Quarter-hourly prices unavailable and cache unusable; using hourly GraphQL prices.")
            return points

    logging.warning("Tibber: Falling back to hourly price points via the tibber library.")
    return _get_all_price_points_via_library()

def _current_quarter_hour_price():
    """Return the price of the 15-minute slot containing 'now', or None.

    Uses the same quarter-hourly feed the optimizer uses so the published
    'now' price matches the AI's view (the tibber library's current price is
    hourly).
    """
    try:
        points = get_all_price_points()
        if not points:
            return None
        parsed = []
        for p in points:
            start = p['start']
            if not isinstance(start, datetime):
                start = parser.parse(start, tzinfos=tzinfos)
            parsed.append((start, p['total']))
        parsed.sort(key=lambda x: x[0])
        now = datetime.now(parsed[0][0].tzinfo)
        current = None
        for start, total in parsed:
            if start <= now:
                current = total
            else:
                break
        return current
    except Exception as e:
        logging.debug(f"Tibber: could not derive 15-min current price: {e}")
        return None


def mqtt_publish_current_price(home):
    # Publish the current 15-minute price when available (matches the optimizer);
    # fall back to the library's hourly current price.
    value = _current_quarter_hour_price()
    if value is None:
        value = home.current_subscription.price_info.current.total
    client.publish("Tibber/home/price_info/now/total", payload=f"{{\"value\": \"{value}\"}}", qos=0, retain=True)

def current_price(home):
    price = home.current_subscription.price_info.current.total
    return price

def mqtt_publish_highest_price_points(home):
    # today
    if today_price_points(home, rank=-1) and today_price_points(home, rank=-3):
        logging.debug(f"Tibber: publishing today's highest price points to Mqtt broker...")
        client.publish("Tibber/home/price_info/today/highest/0/hour", payload=f"{{\"value\": \"{today_price_points(home, rank=0)[0]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/highest/0/delta", payload=f"{{\"value\": \"{today_price_points(home, rank=0)[1]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/highest/0/level", payload=f"{{\"value\": \"{today_price_points(home, rank=0)[2]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/highest/0/cost", payload=f"{{\"value\": \"{today_price_points(home, rank=0)[3]}\"}}", qos=0, retain=True)

        client.publish("Tibber/home/price_info/today/highest/1/hour", payload=f"{{\"value\": \"{today_price_points(home, rank=-1)[0]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/highest/1/delta", payload=f"{{\"value\": \"{today_price_points(home, rank=-1)[1]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/highest/1/level", payload=f"{{\"value\": \"{today_price_points(home, rank=-1)[2]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/highest/1/cost", payload=f"{{\"value\": \"{today_price_points(home, rank=-1)[3]}\"}}", qos=0, retain=True)

        client.publish("Tibber/home/price_info/today/highest/2/hour", payload=f"{{\"value\": \"{today_price_points(home, rank=-2)[0]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/highest/2/delta", payload=f"{{\"value\": \"{today_price_points(home, rank=-2)[1]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/highest/2/level", payload=f"{{\"value\": \"{today_price_points(home, rank=-2)[2]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/highest/2/cost", payload=f"{{\"value\": \"{today_price_points(home, rank=-2)[3]}\"}}", qos=0, retain=True)

    # tomorrow
    if tomorrow_price_points(home, rank=-1) and tomorrow_price_points(home, rank=-3):
        logging.debug(f"Tibber: publishing tomorrow's highest price points to Mqtt broker...")
        client.publish("Tibber/home/price_info/tomorrow/highest/0/hour", payload=f"{{\"value\": \"{tomorrow_price_points(home, rank=0)[0]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/tomorrow/highest/0/delta", payload=f"{{\"value\": \"{tomorrow_price_points(home, rank=0)[1]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/tomorrow/highest/0/level", payload=f"{{\"value\": \"{tomorrow_price_points(home, rank=0)[2]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/tomorrow/highest/0/cost", payload=f"{{\"value\": \"{tomorrow_price_points(home, rank=0)[3]}\"}}", qos=0, retain=True)

        client.publish("Tibber/home/price_info/tomorrow/highest/1/hour", payload=f"{{\"value\": \"{tomorrow_price_points(home, rank=-1)[0]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/tomorrow/highest/1/delta", payload=f"{{\"value\": \"{tomorrow_price_points(home, rank=-1)[1]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/tomorrow/highest/1/level", payload=f"{{\"value\": \"{tomorrow_price_points(home, rank=-1)[2]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/tomorrow/highest/1/cost", payload=f"{{\"value\": \"{tomorrow_price_points(home, rank=-1)[3]}\"}}", qos=0, retain=True)

def mqtt_publish_lowest_price_points(home):
    # today
    if today_price_points(home, rank=1) and today_price_points(home, rank=3):
        logging.debug(f"Tibber: publishing today's lowest price points to Mqtt broker...")
        client.publish("Tibber/home/price_info/today/lowest/0/hour", payload=f"{{\"value\": \"{today_price_points(home, rank=1)[0]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/lowest/0/delta", payload=f"{{\"value\": \"{today_price_points(home, rank=1)[1]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/lowest/0/level", payload=f"{{\"value\": \"{today_price_points(home, rank=1)[2]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/lowest/0/cost", payload=f"{{\"value\": \"{today_price_points(home, rank=1)[3]}\"}}", qos=0, retain=True)

        client.publish("Tibber/home/price_info/today/lowest/1/hour", payload=f"{{\"value\": \"{today_price_points(home, rank=2)[0]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/lowest/1/delta", payload=f"{{\"value\": \"{today_price_points(home, rank=2)[1]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/lowest/1/level", payload=f"{{\"value\": \"{today_price_points(home, rank=2)[2]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/lowest/1/cost", payload=f"{{\"value\": \"{today_price_points(home, rank=2)[3]}\"}}", qos=0, retain=True)

        client.publish("Tibber/home/price_info/today/lowest/2/hour", payload=f"{{\"value\": \"{today_price_points(home, rank=3)[0]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/lowest/2/delta", payload=f"{{\"value\": \"{today_price_points(home, rank=3)[1]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/lowest/2/level", payload=f"{{\"value\": \"{today_price_points(home, rank=3)[2]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/today/lowest/2/cost", payload=f"{{\"value\": \"{today_price_points(home, rank=3)[3]}\"}}", qos=0, retain=True)

    # tomorrow
    if tomorrow_price_points(home, rank=1) and tomorrow_price_points(home, rank=2):
        logging.debug(f"Tibber: publishing tomorrow's lowest price points to Mqtt broker...")
        client.publish("Tibber/home/price_info/tomorrow/lowest/0/hour", payload=f"{{\"value\": \"{tomorrow_price_points(home, rank=1)[0]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/tomorrow/lowest/0/delta", payload=f"{{\"value\": \"{tomorrow_price_points(home, rank=1)[1]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/tomorrow/lowest/0/level", payload=f"{{\"value\": \"{tomorrow_price_points(home, rank=1)[2]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/tomorrow/lowest/0/cost", payload=f"{{\"value\": \"{tomorrow_price_points(home, rank=1)[3]}\"}}", qos=0, retain=True)

        client.publish("Tibber/home/price_info/tomorrow/lowest/1/hour", payload=f"{{\"value\": \"{tomorrow_price_points(home, rank=2)[0]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/tomorrow/lowest/1/delta", payload=f"{{\"value\": \"{tomorrow_price_points(home, rank=2)[1]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/tomorrow/lowest/1/level", payload=f"{{\"value\": \"{tomorrow_price_points(home, rank=2)[2]}\"}}", qos=0, retain=True)
        client.publish("Tibber/home/price_info/tomorrow/lowest/1/cost", payload=f"{{\"value\": \"{tomorrow_price_points(home, rank=2)[3]}\"}}", qos=0, retain=True)

def tomorrow_price_points(home, rank=1):
    _tomorrow = home.current_subscription.price_info.tomorrow
    _index = rank - 1

    if _tomorrow:
        _sorted_by_price = sorted(_tomorrow, key=lambda hour: hour.total, reverse=False)
        _dto = parser.parse(_sorted_by_price[_index].starts_at, tzinfos=tzinfos)
        _level = _sorted_by_price[_index].level
        _cost = _sorted_by_price[_index].total
        _hour = _dto.time()
        _delta = _dto - datetime.now(timezone.utc).replace(microsecond=0)
        logging.debug(f"Tibber: Tomorrow's lowest pricing is at: {_hour} starting in {_delta}")
        return _hour, _delta, _level, _cost

    else:
        logging.debug("Tibber: Tomorrow's prices not yet published.")
        return "not_yet_published", "not_yet_published", "not_yet_published", "not_yet_published"

def today_price_points(home, rank=1):
    _today = home.current_subscription.price_info.today
    _index = rank - 1

    if _today:
        _sorted_by_price = sorted(_today, key=lambda hour: hour.total, reverse=False)
        _dto = parser.parse(_sorted_by_price[_index].starts_at, tzinfos=tzinfos)
        _level = _sorted_by_price[_index].level
        _cost = _sorted_by_price[_index].total
        _hour = _dto.time()
        _delta = _dto - datetime.now(timezone.utc).replace(microsecond=0)
        logging.debug(f"Tibber: Today's lowest pricing is at: {_hour} starting in {_delta}")

        return _hour, _delta, _level, _cost

def lowest_48h_prices(price_cap=0.22, max_items=4):
    """
    Returns a list of the lowest 4 price data sets in the coming 48 hours

    :return: list: day, hour, level, price
    """
    _account = tibber.Account(retrieve_setting('TIBBER_ACCESS_TOKEN'))
    home = _account.homes[0]

    index = 0
    full_list = home.current_subscription.price_info.today
    if home.current_subscription.price_info.tomorrow:
        for item in home.current_subscription.price_info.tomorrow:
            full_list.append(item)

    _sorted_by_price = sorted(full_list, key=lambda hour: hour.total, reverse=False)

    relevant_data = []
    for item in _sorted_by_price:
        _day = 0 if parser.parse(item.starts_at, tzinfos=tzinfos).day == parser.parse(item.starts_at, tzinfos=tzinfos).today().day else 1
        _hour = parser.parse(item.starts_at, tzinfos=tzinfos).hour
        _level = item.level
        _price = item.total

        if parser.parse(item.starts_at, tzinfos=tzinfos) >= datetime.now(timezone.utc):
            if _price <= price_cap:
                logging.debug(f"Day: {_day} Hour: {_hour} Level: {_level} Price: {_price}")
                relevant_data.append([_day, _hour, _level, _price])

        index += 1

    return relevant_data[0:max_items]

def lowest_24h_prices(price_cap=0.22, max_items=4):
    """
    Returns a list of the lowest 4 price data sets in the coming 24 hours

    :return: list: day, hour, level, price
    """
    _account = tibber.Account(retrieve_setting('TIBBER_ACCESS_TOKEN'))
    home = _account.homes[0]

    full_list = home.current_subscription.price_info.today

    _sorted_by_price = sorted(full_list, key=lambda hour: hour.total, reverse=False)

    relevant_data = []
    for item in _sorted_by_price:
        _day = 0 if parser.parse(item.starts_at, tzinfos=tzinfos).day == parser.parse(item.starts_at, tzinfos=tzinfos).today().day else 1
        _hour = parser.parse(item.starts_at, tzinfos=tzinfos).hour
        _level = item.level
        _price = item.total

        if parser.parse(item.starts_at, tzinfos=tzinfos) >= datetime.now(timezone.utc):
            if _price <= price_cap:
                logging.debug(f"Day: {_day} Hour: {_hour} Level: {_level} Price: {_price}")
                relevant_data.append([_day, _hour, _level, _price])

    return relevant_data[0:max_items]

def current_price_level(home):
    return home.current_subscription.price_info.current.level
