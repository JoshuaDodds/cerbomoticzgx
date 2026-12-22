import importlib.util
import json
import sys
import threading
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests


def _load_tibber_api(monkeypatch, tmp_path):
    tibber_stub = types.ModuleType("tibber")
    tibber_stub.Account = lambda _token: types.SimpleNamespace(homes=[
        types.SimpleNamespace(current_subscription=types.SimpleNamespace(price_info=types.SimpleNamespace()))
    ])
    monkeypatch.setitem(sys.modules, "tibber", tibber_stub)

    mqtt_stub = types.ModuleType("lib.clients.mqtt_client_factory")

    class _ClientFactory:
        def get_client(self):
            return types.SimpleNamespace(publish=lambda *args, **kwargs: None)

    mqtt_stub.VictronClient = _ClientFactory
    monkeypatch.setitem(sys.modules, "lib.clients.mqtt_client_factory", mqtt_stub)

    gql_stub = types.ModuleType("gql")
    gql_transport_stub = types.ModuleType("gql.transport")
    gql_exceptions_stub = types.ModuleType("gql.transport.exceptions")

    class _TransportClosed(Exception):
        pass

    class _TransportQueryError(Exception):
        pass

    gql_exceptions_stub.TransportClosed = _TransportClosed
    gql_exceptions_stub.TransportQueryError = _TransportQueryError
    monkeypatch.setitem(sys.modules, "gql", gql_stub)
    monkeypatch.setitem(sys.modules, "gql.transport", gql_transport_stub)
    monkeypatch.setitem(sys.modules, "gql.transport.exceptions", gql_exceptions_stub)

    websockets_stub = types.ModuleType("websockets")
    websockets_exceptions_stub = types.ModuleType("websockets.exceptions")

    class _ConnectionClosedError(Exception):
        pass

    websockets_exceptions_stub.ConnectionClosedError = _ConnectionClosedError
    monkeypatch.setitem(sys.modules, "websockets", websockets_stub)
    monkeypatch.setitem(sys.modules, "websockets.exceptions", websockets_exceptions_stub)

    deferred_workers = []
    real_thread = threading.Thread

    class _DeferredThread:
        def __init__(self, *, target, **_kwargs):
            self.target = target

        def start(self):
            deferred_workers.append(self.target)

    # The module starts account discovery at import time. Defer that worker until its
    # settings and sleep dependencies have been replaced, eliminating a teardown race with
    # pytest's temporary environment variables.
    monkeypatch.setattr(threading, "Thread", _DeferredThread)
    spec = importlib.util.spec_from_file_location(
        "tibber_api_under_test",
        Path(__file__).resolve().parents[1] / "lib" / "tibber_api.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(threading, "Thread", real_thread)

    cache_path = tmp_path / "prices.json"

    def _setting(name):
        return {
            "TIBBER_ACCESS_TOKEN": "token",
            "TIBBER_PRICE_RESOLUTION": "QUARTER_HOURLY",
            "TIBBER_PRICE_CACHE_PATH": str(cache_path),
            "TIMEZONE": "UTC",
        }.get(name)

    monkeypatch.setattr(module, "retrieve_setting", _setting)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    for worker in deferred_workers:
        worker()
    module._PRICE_CACHE.clear()
    return module, cache_path


def _points(start=None, count=4, step_min=15, price=0.20):
    base = start or (datetime.now(timezone.utc).replace(second=0, microsecond=0))
    return [
        {
            "start": (base + timedelta(minutes=step_min * i)).isoformat(),
            "total": price + (i * 0.001),
            "level": "NORMAL",
        }
        for i in range(count)
    ]


def _response(points):
    return {
        "data": {
            "viewer": {
                "homes": [
                    {
                        "currentSubscription": {
                            "priceInfo": {
                                "today": [
                                    {"startsAt": p["start"], "total": p["total"], "level": p["level"]}
                                    for p in points
                                ],
                                "tomorrow": [],
                            }
                        }
                    }
                ]
            }
        }
    }


def test_quarter_hour_fetch_retries_and_caches(monkeypatch, tmp_path):
    module, cache_path = _load_tibber_api(monkeypatch, tmp_path)
    points = _points()
    calls = {"count": 0}
    monkeypatch.setattr(module, "_next_day_prices_expected", lambda: False)

    class _Resp:
        status_code = 200

        def json(self):
            return _response(points)

    def _post(*_args, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise requests.Timeout("temporary timeout")
        return _Resp()

    monkeypatch.setattr(module.requests, "post", _post)

    result = module.get_all_price_points()

    assert calls["count"] == 2
    assert result == [dict(p, resolution="QUARTER_HOURLY") for p in points]
    assert cache_path.with_name("prices_QUARTER_HOURLY.json").exists()


def test_quarter_hour_failure_uses_cached_prices_before_hourly(monkeypatch, tmp_path):
    module, _cache_path = _load_tibber_api(monkeypatch, tmp_path)
    cached = _points()
    module._cache_price_points("QUARTER_HOURLY", cached)
    calls = []

    def _fetch(resolution, *args, **kwargs):
        calls.append(resolution)
        return []

    monkeypatch.setattr(module, "_fetch_price_points_graphql", _fetch)

    result = module.get_all_price_points()

    assert calls == ["QUARTER_HOURLY"]
    assert result == [dict(p, resolution="QUARTER_HOURLY") for p in cached]


def test_stale_quarter_hour_cache_falls_back_to_hourly(monkeypatch, tmp_path):
    module, _cache_path = _load_tibber_api(monkeypatch, tmp_path)
    stale = _points(
        start=datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(days=2),
        count=4,
    )
    hourly = _points(step_min=60, price=0.25)
    module._cache_price_points("QUARTER_HOURLY", stale)
    calls = []

    def _fetch(resolution, *args, **kwargs):
        calls.append(resolution)
        return hourly if resolution == "HOURLY" else []

    monkeypatch.setattr(module, "_fetch_price_points_graphql", _fetch)

    result = module.get_all_price_points()

    assert calls == ["QUARTER_HOURLY", "HOURLY"]
    assert result == hourly


def test_after_publish_today_only_quarter_hour_tries_hourly_tomorrow(monkeypatch, tmp_path):
    module, _cache_path = _load_tibber_api(monkeypatch, tmp_path)
    today_start = datetime(2026, 12, 29, tzinfo=timezone.utc)
    monkeypatch.setattr(module, "_local_now", lambda: today_start + timedelta(hours=14))
    tomorrow_start = today_start + timedelta(days=1)
    today_only = _points(start=today_start, count=96, step_min=15, price=0.20)
    tomorrow = _points(start=tomorrow_start, count=24, step_min=60, price=0.30)
    hourly = _points(start=today_start, count=24, step_min=60, price=0.22) + tomorrow
    calls = []

    monkeypatch.setattr(module, "_next_day_prices_expected", lambda: True)

    def _fetch(resolution, *args, **kwargs):
        calls.append(resolution)
        return today_only if resolution == "QUARTER_HOURLY" else hourly

    monkeypatch.setattr(module, "_fetch_price_points_graphql", _fetch)

    result = module.get_all_price_points()

    assert calls == ["QUARTER_HOURLY", "HOURLY"]
    assert result == hourly


def test_after_publish_today_only_result_logs_truthful_warning(monkeypatch, tmp_path, caplog):
    module, _cache_path = _load_tibber_api(monkeypatch, tmp_path)
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    today_only = _points(start=today_start, count=96, step_min=15, price=0.20)
    calls = []

    monkeypatch.setattr(module, "_next_day_prices_expected", lambda: True)

    def _fetch(resolution, *args, **kwargs):
        calls.append(resolution)
        return today_only if resolution == "QUARTER_HOURLY" else []

    monkeypatch.setattr(module, "_fetch_price_points_graphql", _fetch)
    caplog.set_level("WARNING")

    result = module.get_all_price_points()

    assert calls == ["QUARTER_HOURLY", "HOURLY"]
    assert result == today_only
    assert "next-day quarter-hourly prices still unavailable" in caplog.text


def test_tibber_backoff_compatibility_converts_exception_list_and_adds_timeout(
    monkeypatch, tmp_path
):
    module, _cache_path = _load_tibber_api(monkeypatch, tmp_path)
    calls = []

    class WrappedBackoff:
        def on_exception(self, wait_gen, exception, *args, **kwargs):
            calls.append((wait_gen, exception, args, kwargs))
            return "decorator"

    adapter = module._TibberBackoffCompatibility(WrappedBackoff())
    wait_gen = object()

    result = adapter.on_exception(wait_gen, [ValueError], max_tries=3)

    assert result == "decorator"
    assert calls[0][0] is wait_gen
    assert calls[0][1] == (ValueError, TimeoutError)
    assert calls[0][3]["max_tries"] == 3


def test_query_retry_shim_recovers_from_timeout_without_invalid_except(monkeypatch, tmp_path):
    import asyncio
    import backoff

    module, _ = _load_tibber_api(monkeypatch, tmp_path)
    query = types.ModuleType('tibber.networking.query_executor')
    query.backoff = backoff
    monkeypatch.setitem(sys.modules, query.__name__, query)
    assert module._install_tibber_query_compatibility()
    installed = query.backoff
    assert module._install_tibber_query_compatibility()
    assert query.backoff is installed
    calls = []

    @query.backoff.on_exception(backoff.constant, [ValueError], interval=0, max_tries=2)
    async def request():
        calls.append(1)
        if len(calls) == 1:
            raise TimeoutError('temporary price-query timeout')
        return 'prices'

    assert asyncio.run(request()) == 'prices'
    assert len(calls) == 2


def test_live_measurements_uses_persistent_reconnects(monkeypatch, tmp_path):
    module, _cache_path = _load_tibber_api(monkeypatch, tmp_path)
    calls = []

    class FakeHome:
        tibber_client = types.SimpleNamespace(user_agent=None)
        _callbacks = {'live_measurement': []}

        def event(self, _name):
            def register(callback):
                self._callbacks['live_measurement'].append(callback)
                return callback
            return register

        async def start_websocket_loop(self, **kwargs):
            calls.append(kwargs)

        async def close_websocket_connection(self):
            pass

    monkeypatch.setattr(
        module, "_install_tibber_backoff_compatibility", lambda _home: True
    )

    import asyncio
    home = FakeHome()
    asyncio.run(module.live_measurements(home))
    assert home._callbacks['live_measurement'] == []

    assert len(calls) == 1
    assert calls[0]["retries"] is None
    assert calls[0]["retry_interval"] == 10


def test_live_feed_discards_old_provider_samples_before_publishing(monkeypatch, tmp_path):
    import asyncio
    from datetime import datetime, timezone, timedelta

    module, _ = _load_tibber_api(monkeypatch, tmp_path)
    sent = []
    payloads = {}
    def record_publish(topic, **kwargs):
        sent.append(topic)
        payloads[topic] = json.loads(kwargs['payload'])['value']
    monkeypatch.setattr(module.client, 'publish', record_publish)
    monkeypatch.setattr(module, 'domoticz_update', lambda *args: None)

    class Home:
        tibber_client = types.SimpleNamespace(user_agent=None)
        _callbacks = {'live_measurement': []}

        def event(self, name):
            def register(callback):
                self._callbacks[name].append(callback)
                return callback
            return register

        async def start_websocket_loop(self, **kwargs):
            callback = self._callbacks['live_measurement'][0]
            await callback(types.SimpleNamespace(timestamp=(datetime.now(timezone.utc)-timedelta(hours=8)).isoformat()))
            assert sent == []
            sample = types.SimpleNamespace(
                timestamp=(datetime.now(timezone.utc)+timedelta(seconds=3)).isoformat(), accumulated_consumption=50,
                accumulated_cost=18, accumulated_production=0, accumulated_reward=0,
                currency='EUR', power_factor=1, average_power=1000, max_power=1000,
                max_power_production=0)
            await callback(sample)
            await callback(sample)  # duplicate timestamps must not count as progress
            far_future = types.SimpleNamespace(timestamp=(datetime.now(timezone.utc)+timedelta(minutes=5)).isoformat())
            await callback(far_future)

        async def close_websocket_connection(self):
            pass

    home = Home()
    asyncio.run(module.live_measurements(home))
    assert len(sent) == 9
    assert sent[-1].endswith('last_update')
    display = payloads['Tibber/home/energy/day/last_update']
    assert len(display) == 19
    datetime.strptime(display, '%Y-%m-%d %H:%M:%S')
    source = payloads['Tibber/home/energy/day/last_update_source']
    assert datetime.fromisoformat(source).tzinfo is not None
    assert home._callbacks['live_measurement'] == []


def test_live_feed_recovers_from_disconnect_without_republishing_older_counters(monkeypatch, tmp_path):
    import asyncio

    import pytest

    module, _ = _load_tibber_api(monkeypatch, tmp_path)
    counters = []
    closes = []
    stamp = datetime.now(timezone.utc)

    def publish(topic, **kwargs):
        if topic == "Tibber/home/energy/day/imported":
            counters.append(float(json.loads(kwargs["payload"])["value"]))

    def sample(seconds, imported):
        return types.SimpleNamespace(
            timestamp=(stamp + timedelta(seconds=seconds)).isoformat(),
            accumulated_consumption=imported, accumulated_cost=18,
            accumulated_production=0, accumulated_reward=0, currency="EUR",
            power_factor=1, average_power=1000, max_power=1000, max_power_production=0,
        )

    monkeypatch.setattr(module.client, "publish", publish)
    monkeypatch.setattr(module, "domoticz_update", lambda *args: None)

    class Home:
        def __init__(self):
            self.tibber_client = types.SimpleNamespace(user_agent=None)
            self._callbacks = {"live_measurement": []}

        def event(self, name):
            def register(callback):
                self._callbacks[name].append(callback)
                return callback
            return register

        async def start_websocket_loop(self, **kwargs):
            callback, = self._callbacks["live_measurement"]
            if not closes:
                await callback(sample(0, 50))
                raise TimeoutError("simulated Tibber disconnect")
            await callback(sample(-5, 49.9))
            await callback(sample(0, 50))
            await callback(sample(5, 50.1))

        async def close_websocket_connection(self):
            closes.append(True)

    home = Home()
    with pytest.raises(TimeoutError, match="simulated Tibber disconnect"):
        asyncio.run(module.live_measurements(home))
    assert home._callbacks["live_measurement"] == []
    asyncio.run(module.live_measurements(home))
    assert home._callbacks["live_measurement"] == []
    assert closes == [True, True]
    assert counters == [50, 50.1]


def test_close_compatibility_uses_client_api_and_is_idempotent(monkeypatch, tmp_path):
    import asyncio
    module, _ = _load_tibber_api(monkeypatch, tmp_path)
    closed = []

    class Client:
        async def close_async(self):
            closed.append(True)

    class Home:
        _websocket_client = Client()

        async def close_websocket_connection(self):
            raise AttributeError("WebsocketsTransport has no attribute websocket")

    home = Home()
    module._install_tibber_close_compatibility(home)
    asyncio.run(home.close_websocket_connection())
    asyncio.run(home.close_websocket_connection())
    assert closed == [True]
    assert home._websocket_client is None


def test_december_refresh_preserves_january_quarters_in_memory_and_on_disk(monkeypatch, tmp_path):
    module, _ = _load_tibber_api(monkeypatch, tmp_path)
    cet = timezone(timedelta(hours=1))
    start = datetime(2026, 12, 31, tzinfo=cet)
    monkeypatch.setattr(module, "_local_now", lambda: start + timedelta(hours=14))
    resolution = "QUARTER_HOURLY"
    both_days = [dict(p, resolution=resolution, energy=-0.02)
                 for p in _points(start, count=192)]
    today = [dict(p, total=0.25, energy=0.0) for p in both_days[:96]]
    # The same delivery instant can arrive with a different offset.
    today[0]["start"] = start.astimezone(timezone.utc).isoformat()
    replies = iter([both_days, today, today])

    def fetch(requested):
        assert requested == resolution
        return next(replies)

    monkeypatch.setattr(module, "_fetch_price_points_graphql_once", fetch)

    assert module.get_all_price_points() == both_days
    expected = today + both_days[96:]
    assert module.get_all_price_points() == expected
    module._PRICE_CACHE.clear()
    assert module.get_all_price_points() == expected
    module._PRICE_CACHE.clear()
    assert module._cached_price_points(resolution) == expected

    # After midnight, keep January 1 while adding January 2. Drop December 31.
    monkeypatch.setattr(module, "_local_now", lambda: start + timedelta(days=1, hours=14))
    jan2 = _points(start + timedelta(days=2), count=96)
    monkeypatch.setattr(module, "_fetch_price_points_graphql_once", lambda _: jan2)
    result = module.get_all_price_points()
    assert len(result) == 192
    assert result[:96] == both_days[96:]
    assert result[-1]["start"] == jan2[-1]["start"]
