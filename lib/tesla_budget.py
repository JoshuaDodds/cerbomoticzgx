"""Durable spend guard and usage estimate for Tesla Fleet API activity.

Tesla bills the Fleet API per call and gives each account a $10/month credit. This
module requires normal billable calls to pass ``spend(category)``, which atomically
checks an effective per-category daily cap and refuses (returns False, records nothing) once a
guard is hit. Safety-critical stops may explicitly bypass the guard, and vehicle-pushed
streaming signals cannot be blocked, so a $0.25 monthly margin is retained.

The standard command cap gains elapsed-month unused-credit headroom.
Daily request spend is bounded by a separate runaway ceiling, while every normal request is
also checked against the all-in monthly estimate. Misconfigured daily caps are clamped
automatically, so one retry loop cannot consume the full monthly allowance at once.

Usage counters roll per UTC day and are persisted to a durable path (the data volume
on k8s), so a pod restart can't reset the day's budget and let a loop overspend.
The portal remains authoritative; ``reconcile_usage`` establishes a dated baseline,
after which paid requests and approximate live streaming signals accumulate locally.
"""
import os
import json
import threading
import calendar
import math
from datetime import datetime, timezone

from lib.constants import logging

# Tesla Fleet API unit prices, USD (2026): commands 1000/$1, data 500/$1, wakes 50/$1.
UNIT_COST_USD = {"command": 0.001, "data": 0.002, "wake": 0.02}

# Fleet Telemetry "Streaming Signals" are pushed by the car rather than requested by us.
# They cannot be blocked individually, but Tesla bills them and their estimated cost must
# reduce the remaining credit available to commands/data/wakes.
STREAMING_SIGNAL_COST_USD = 1.0 / 150000

MONTHLY_CREDIT_USD = 10.0          # Tesla's monthly discount
MONTHLY_SAFETY_CEILING_USD = 9.75  # HARD guard: retain $0.25 margin below the monthly credit
DAILY_SAFETY_CEILING_USD = 2.0     # per-day runaway breaker (a loop can't burn more than this/day)
DAYS_PER_MONTH = 31                # for the informational worst-case projection only
BLOCKED_LOG_INTERVAL_S = 15 * 60   # one actionable guard message, then periodic reminder

# The REAL guard is the monthly ceiling (enforced per-spend). Charging is bursty and infrequent
# (often only a couple of days a WEEK), so sizing a daily cap as "worst case every single day"
# was far too tight — it clamped the caps down and then blocked a legitimate charge day (even a
# safety-critical charge_stop) while the month was nowhere near the $10 credit. These daily caps
# are now only a runaway circuit-breaker (~$1/day worst case); real charge days spend ~$0.30.
DEFAULT_DAILY_CAPS = {"command": 300, "data": 150, "wake": 20}

DEFAULT_STATE_PATH = "data/tesla_budget.json"

_FILE_LOCKS = {}
_FILE_LOCKS_GUARD = threading.Lock()


def _lock_for(path: str) -> threading.RLock:
    """One process-wide RLock per resolved state-file path.

    Multiple writers share this file: TeslaBudget.spend()/refund() (the EV controller's
    thread) and the module-level seed_month_usage()/bump_signal_count()/seed_signal_count()
    below (the telemetry bridge's own MQTT thread calls bump_signal_count() every ~20
    messages when TESLA_TELEMETRY_ENABLED is on, and scripts/tesla_seed_usage.py can run
    while the service is live). Without a SHARED lock, a read-modify-write from one caller
    can interleave with another's and silently revert it -- the write itself is atomic
    (write-to-.tmp then os.replace), so this isn't file corruption, just a lost update. Keyed
    by path (not a single global lock) so independent TeslaBudget instances in tests
    (different tmp_path files) never contend with each other or with the real
    DEFAULT_STATE_PATH.
    """
    key = os.path.abspath(path)
    with _FILE_LOCKS_GUARD:
        if key not in _FILE_LOCKS:
            _FILE_LOCKS[key] = threading.RLock()
        return _FILE_LOCKS[key]


def projected_daily_cost_usd(caps: dict) -> float:
    return sum(UNIT_COST_USD[c] * float(caps.get(c, 0)) for c in UNIT_COST_USD)


def projected_monthly_cost_usd(caps: dict) -> float:
    """Informational worst-case month $ (every daily cap hit every day). NOT the guard — the
    enforced MONTHLY_SAFETY_CEILING is the real bound, so this can exceed the credit for caps
    that are only a per-day runaway breaker."""
    return DAYS_PER_MONTH * projected_daily_cost_usd(caps)


def clamp_caps_to_ceiling(caps: dict, ceiling: float = DAILY_SAFETY_CEILING_USD) -> dict:
    """Clamp caps so the worst-case DAILY cost stays under the per-day runaway ceiling. (The
    monthly bill is guarded separately, per-spend, against MONTHLY_SAFETY_CEILING_USD.)"""
    out = {c: max(0, int(caps.get(c, 0))) for c in UNIT_COST_USD}
    cost = projected_daily_cost_usd(out)
    if cost <= ceiling or cost <= 0:
        return out
    factor = ceiling / cost
    clamped = {c: int(out[c] * factor) for c in out}
    logging.warning("tesla_budget: caps %s project $%.2f/day (> $%.2f daily ceiling); clamped to %s.",
                    out, cost, ceiling, clamped)
    return clamped


class TeslaBudget:
    """Per-category daily spend limiter with durable, UTC-day-rolling counters."""

    def __init__(self, caps: dict = None, state_path: str = None, clock=None):
        self._caps = clamp_caps_to_ceiling(caps or DEFAULT_DAILY_CAPS)
        self._path = state_path or DEFAULT_STATE_PATH
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._blocked_log_at = {}
        # Shared per-path lock (see _lock_for) -- not a private RLock -- so this instance's
        # spend()/refund() serialize against the module-level seed_month_usage()/
        # bump_signal_count()/seed_signal_count() below when they target the same file.
        self._lock = _lock_for(self._path)

    @property
    def caps(self) -> dict:
        return dict(self._caps)

    def _today(self) -> str:
        return self._clock().strftime("%Y-%m-%d")

    def _load(self) -> dict:
        try:
            with open(self._path) as f:
                d = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            d = {}
        if not isinstance(d, dict):
            d = {}
        today = self._today()
        month = today[:7]                      # YYYY-MM billing cycle (UTC)
        if d.get("date") != today:             # daily counters (for cap enforcement) roll daily
            d["date"] = today
            d["counts"] = {}
        if d.get("month") != month:            # monthly counters (for display) roll monthly
            d["month"] = month
            d["month_counts"] = {}
        d.setdefault("counts", {})
        d.setdefault("month_counts", {})
        return d

    def _save(self, d: dict) -> None:
        try:
            os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
            tmp = self._path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(d, f)
            os.replace(tmp, self._path)
        except OSError as e:                       # pragma: no cover - disk failure
            logging.warning("tesla_budget: could not persist counters to %s: %s", self._path, e)

    def _effective_caps(self, state):
        """Carry unused elapsed-month credit into command headroom.

        Only the standard command cap is elastic; explicitly lowered limits and
        data/wake limits retain their meaning. Credit accrues for completed UTC
        days, includes streaming spend, and never raises the aggregate $2/day
        runaway breaker or monthly all-in ceiling.
        """
        caps = dict(self._caps)
        if caps.get("command") != DEFAULT_DAILY_CAPS["command"]:
            return caps
        now = self._clock()
        days = calendar.monthrange(now.year, now.month)[1]
        accrued = MONTHLY_SAFETY_CEILING_USD * (now.day - 1) / days
        prior_spend = max(0.0, self._spent_usd_month(state) - self._spent_usd(state))
        carry = max(0.0, accrued - prior_spend)
        extra = min(carry, max(0.0, DAILY_SAFETY_CEILING_USD
                               - projected_daily_cost_usd(self._caps)))
        caps["command"] += math.floor((extra + 1e-9) / UNIT_COST_USD["command"])
        return caps

    def allow(self, category: str, n: int = 1) -> bool:
        """Read-only preview of the same ordinary-request guards as spend()."""
        if category not in UNIT_COST_USD or not isinstance(n, int) or n <= 0:
            return False
        with self._lock:
            d = self._load()
            cost = UNIT_COST_USD[category] * n
            return ((d["counts"].get(category, 0) + n)
                    <= self._effective_caps(d).get(category, 0)
                    and self._spent_usd(d) + cost <= DAILY_SAFETY_CEILING_USD + 1e-9
                    and self._spent_usd_month(d) + cost <= MONTHLY_SAFETY_CEILING_USD + 1e-9)

    def spend(self, category: str, n: int = 1, critical: bool = False) -> bool:
        """Atomic check-and-record. Returns False and records nothing if it would breach a guard.

        Every billable Fleet API call MUST gate on this: ``if not budget.spend('data'): return``.

        ``critical=True`` marks a safety-essential call (e.g. a charge_stop and the wake needed
        to deliver it) that must NEVER be blocked — leaving the car charging is worse than a
        fraction of a cent of overage. It is still recorded so the accounting stays honest.

        Two guards for non-critical calls:
          * HARD monthly ceiling — the billing cycle's spend never exceeds MONTHLY_SAFETY_CEILING
            (this is the real bound; charging is bursty so a monthly guard fits it, not a daily one);
          * per-day runaway breaker — a stuck loop can't burn more than ~a dollar in a single day.
        """
        if category not in UNIT_COST_USD or not isinstance(n, int) or n <= 0:
            return False
        with self._lock:
            d = self._load()
            if not critical:
                if self._spent_usd_month(d) + UNIT_COST_USD[category] * n > MONTHLY_SAFETY_CEILING_USD:
                    if self._should_log_block(category, "monthly", d):
                        logging.warning(
                            "tesla_budget: BLOCKED %s — monthly ceiling $%.2f "
                            "reached (spent $%.2f this cycle). Further identical "
                            "messages are suppressed for %d minutes.",
                            category,
                            MONTHLY_SAFETY_CEILING_USD,
                            self._spent_usd_month(d),
                            BLOCKED_LOG_INTERVAL_S // 60,
                        )
                    return False
                if self._spent_usd(d) + UNIT_COST_USD[category] * n > DAILY_SAFETY_CEILING_USD + 1e-9:
                    if self._should_log_block(category, "daily_dollars", d):
                        logging.warning("tesla_budget: BLOCKED %s — aggregate daily runaway ceiling $%.2f reached.",
                                        category, DAILY_SAFETY_CEILING_USD)
                    return False
                effective_caps = self._effective_caps(d)
                if (d["counts"].get(category, 0) + n) > effective_caps.get(category, 0):
                    if self._should_log_block(category, "daily", d):
                        logging.info(
                            "tesla_budget: BLOCKED %s — daily runaway cap %d "
                            "reached (spent $%.3f today). Further identical "
                            "messages are suppressed for %d minutes.",
                            category,
                            effective_caps.get(category, 0),
                            self._spent_usd(d),
                            BLOCKED_LOG_INTERVAL_S // 60,
                        )
                    return False
            d["counts"][category] = d["counts"].get(category, 0) + n
            d["month_counts"][category] = d["month_counts"].get(category, 0) + n
            self._save(d)
            return True

    def _should_log_block(self, category: str, reason: str, state: dict) -> bool:
        """Rate-limit identical local guard messages without hiding state changes."""
        now_ts = self._clock().timestamp()
        key = (state.get("date"), category, reason)
        last = self._blocked_log_at.get(key)
        if last is not None and now_ts - last < BLOCKED_LOG_INTERVAL_S:
            return False
        self._blocked_log_at[key] = now_ts
        # The key includes the UTC date, so discard yesterday's tiny cache.
        current_date = state.get("date")
        self._blocked_log_at = {
            item: timestamp
            for item, timestamp in self._blocked_log_at.items()
            if item[0] == current_date
        }
        return True

    def refund(self, category: str, n: int = 1) -> None:
        """Reverse a previously-recorded spend that turned out NON-billable. Tesla only bills
        responses < 500 (a 5xx or a network exception is not billed), but we spend up-front to
        enforce the cap — so when the call comes back non-billable we refund it to keep the
        displayed usage in line with the portal. Floors at 0."""
        with self._lock:
            d = self._load()
            d["counts"][category] = max(0, d["counts"].get(category, 0) - n)
            d["month_counts"][category] = max(0, d["month_counts"].get(category, 0) - n)
            self._save(d)

    def _spent_usd(self, d: dict) -> float:
        return sum(UNIT_COST_USD[c] * d["counts"].get(c, 0) for c in UNIT_COST_USD)

    def _spent_usd_month(self, d: dict) -> float:
        mc = d.get("month_counts", {}) or {}
        request_cost = sum(
            UNIT_COST_USD[c] * mc.get(c, 0) for c in UNIT_COST_USD)
        streaming_cost = (
            STREAMING_SIGNAL_COST_USD * mc.get("signals", 0))
        return request_cost + streaming_cost

    def spent_today_usd(self) -> float:
        with self._lock:
            return round(self._spent_usd(self._load()), 4)

    def snapshot(self) -> dict:
        with self._lock:
            d = self._load()
            return {
                "date": d["date"],
                "counts": dict(d["counts"]),
                "caps": self._effective_caps(d),
                "configured_caps": dict(self._caps),
                "spent_usd": round(self._spent_usd(d), 4),
                "projected_month_usd": round(projected_monthly_cost_usd(self._caps), 2),
            }


def _load_month_state(path: str) -> dict:
    """Load state and roll month_counts at the UTC month boundary. Shared by the
    free-function seed/bump helpers below, which don't need TeslaBudget's daily-cap rolling
    (streaming signals aren't gated/capped, only counted for display)."""
    try:
        with open(path) as f:
            d = json.load(f)
        if not isinstance(d, dict):
            d = {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        d = {}
    now = datetime.now(timezone.utc)
    month = now.strftime("%Y-%m")
    if d.get("month") != month:
        d["month"] = month
        d["month_counts"] = {}
    d.setdefault("month_counts", {})
    d.setdefault("date", now.strftime("%Y-%m-%d"))
    d.setdefault("counts", {})
    return d


def _save_state(path: str, d: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, path)
    except OSError as e:                        # pragma: no cover - disk failure
        logging.warning("tesla_budget: could not persist state to %s: %s", path, e)


def usage_snapshot(state_path=None) -> dict:
    """Read the current billing cycle's local usage estimate for display.

    ``total`` mirrors Tesla's portal-style sum of category values rounded to cents;
    ``estimated_exact_total`` and ``remaining`` use the unrounded all-in value employed
    by the guard. Counters roll at the UTC calendar-month boundary.
    """
    path = state_path or DEFAULT_STATE_PATH
    try:
        with open(path) as f:
            d = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        d = {}
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    counts = {}
    if isinstance(d, dict) and d.get("month") == month:
        counts = d.get("month_counts", {}) or {}
    cats, request_total = {}, 0.0
    for c in UNIT_COST_USD:
        n = int(counts.get(c, 0) or 0)
        cost = round(UNIT_COST_USD[c] * n, 4)
        cats[c] = {"count": n, "cost": cost}
        request_total += cost
    sig_count = int(counts.get("signals", 0) or 0)
    signal_cost = round(sig_count * STREAMING_SIGNAL_COST_USD, 4)
    exact_total = request_total + sig_count * STREAMING_SIGNAL_COST_USD
    # Tesla's portal displays each category to cents and builds Application Total from those
    # displayed values. Keep that portal-style number separate from the unrounded,
    # conservative total used by the local spend guard.
    portal_total = sum(
        round(value["cost"], 2) for value in cats.values()
    ) + round(signal_cost, 2)
    reconciliation = (
        d.get("reconciliation", {}) if isinstance(d, dict) else {})
    if not isinstance(reconciliation, dict):
        reconciliation = {}
    return {
        "month": month,
        "categories": cats,                      # command/data/wake -> {count, cost}
        "streaming": {"count": sig_count, "cost": signal_cost,
                     "approx": True},
        "total": round(portal_total, 2),
        "estimated_exact_total": round(exact_total, 4),
        "unit_cost": dict(UNIT_COST_USD),
        "monthly_credit": MONTHLY_CREDIT_USD,
        "remaining": round(max(0.0, MONTHLY_CREDIT_USD - exact_total), 2),
        "reconciled_at": reconciliation.get("at"),
        "reconciled_source": reconciliation.get("source"),
        # Tesla localises the developer portal's billing display; this account shows EUR, so
        # match it. The per-call rates are numerically the same as Tesla's published values.
        "currency": "EUR",
    }


def reconcile_usage(counts: dict, *, signals=None, state_path=None,
                    reconciled_at=None,
                    source="tesla_developer_portal") -> dict:
    """Align local month counters with one authoritative Tesla portal snapshot.

    Tesla exposes no usage API. This explicit baseline records when and where
    the figures came from; subsequent locally observed paid requests and live
    streaming signals continue accumulating from it.
    """
    path = state_path or DEFAULT_STATE_PATH
    with _lock_for(path):
        d = _load_month_state(path)
        for category, value in (counts or {}).items():
            if category in UNIT_COST_USD:
                d["month_counts"][category] = max(0, int(value or 0))
        if signals is not None:
            d["month_counts"]["signals"] = max(0, int(signals or 0))
        d["reconciliation"] = {
            "at": str(
                reconciled_at
                or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            ),
            "source": str(source or "tesla_developer_portal"),
        }
        _save_state(path, d)
        return usage_snapshot(path)


def seed_month_usage(counts: dict, state_path=None) -> dict:
    """Set the current billing cycle's DISPLAY counters for the given categories (e.g. to
    reconcile with the Tesla developer portal, which is the only authoritative source).
    Daily cap counters are left untouched; the guard then accumulates from this baseline.
    Only touches keys present in ``counts`` -- e.g. seeding just "wake" leaves "command",
    "data", and "signals" (see seed_signal_count) exactly as they were. Returns the new
    snapshot."""
    path = state_path or DEFAULT_STATE_PATH
    with _lock_for(path):     # serialize against TeslaBudget.spend()/refund() on the same file
        d = _load_month_state(path)
        for c, v in counts.items():
            if c in UNIT_COST_USD:
                d["month_counts"][c] = max(0, int(v or 0))
        _save_state(path, d)
        return usage_snapshot(path)   # read-back inside the same (reentrant) lock -- no
                                       # window for another writer to sneak in before we return


def bump_signal_count(n: int, state_path=None) -> int:
    """Durably ADD n to this billing cycle's streaming-signal count. Called by the telemetry
    bridge as signals arrive (from its own MQTT thread); rolls at the UTC month boundary like
    the other counters. Kept in the SAME file as command/data/wake so a pod restart can't lose
    the running total the way the old GlobalState-backed tracking did (GlobalState lives in a
    SQLite file on tmpfs that main.py explicitly recreates -- DROP TABLE IF EXISTS -- on every
    process start). Returns the new month-to-date signal count."""
    path = state_path or DEFAULT_STATE_PATH
    with _lock_for(path):     # serialize against TeslaBudget.spend()/refund() on the same file
        d = _load_month_state(path)
        new_total = max(0, int(d["month_counts"].get("signals", 0) or 0) + int(n))
        d["month_counts"]["signals"] = new_total
        _save_state(path, d)
    return new_total


def seed_signal_count(count: int, state_path=None) -> int:
    """SET (not add to) this billing cycle's streaming-signal count -- e.g. to reconcile with
    the number shown on the Tesla developer portal's Billing & Usage page, the only
    authoritative source (mirrors seed_month_usage's role for command/data/wake). Returns the
    new month-to-date signal count."""
    path = state_path or DEFAULT_STATE_PATH
    with _lock_for(path):     # serialize against TeslaBudget.spend()/refund() on the same file
        d = _load_month_state(path)
        d["month_counts"]["signals"] = max(0, int(count))
        _save_state(path, d)
        return d["month_counts"]["signals"]


def caps_from_settings(getter=None) -> dict:
    """Build daily caps from settings, falling back to the conservative defaults.

    ``getter(name)`` is a settings resolver (e.g. retrieve_setting); injected for testing.
    """
    if getter is None:
        from lib.config_retrieval import retrieve_setting as getter
    keys = {
        "command": "TESLA_BUDGET_MAX_COMMANDS_PER_DAY",
        "data": "TESLA_BUDGET_MAX_DATA_PER_DAY",
        "wake": "TESLA_BUDGET_MAX_WAKES_PER_DAY",
    }
    caps = {}
    for cat, key in keys.items():
        raw = getter(key)
        try:
            caps[cat] = int(raw) if raw not in (None, "", "None") else DEFAULT_DAILY_CAPS[cat]
        except (TypeError, ValueError):
            caps[cat] = DEFAULT_DAILY_CAPS[cat]
    return caps


_DEFAULT_BUDGET = None
_DEFAULT_BUDGET_LOCK = threading.Lock()


def default_budget() -> TeslaBudget:
    """Process-wide singleton guard built from settings (used by tesla_api)."""
    global _DEFAULT_BUDGET
    with _DEFAULT_BUDGET_LOCK:
        if _DEFAULT_BUDGET is None:
            from lib.config_retrieval import retrieve_setting
            path = retrieve_setting("TESLA_BUDGET_STATE_PATH") or DEFAULT_STATE_PATH
            _DEFAULT_BUDGET = TeslaBudget(caps=caps_from_settings(), state_path=path)
            logging.info("tesla_budget: guard active — hard monthly ceiling $%.2f (of $%.0f credit); "
                         "per-day runaway caps %s. Charge-stops bypass the guard.",
                         MONTHLY_SAFETY_CEILING_USD, MONTHLY_CREDIT_USD, _DEFAULT_BUDGET.caps)
    return _DEFAULT_BUDGET
