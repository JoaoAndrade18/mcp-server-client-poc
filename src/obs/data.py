"""Synthetic observability dataset.

Deterministic: a fixed seed means every run of the POC produces the same
numbers, so demos and tests are reproducible.

The data has a story planted in it. `checkout-api` v2.4.0 ships a bad deploy
3 hours before "now"; from that moment p99 latency and error rate climb, and
matching ERROR logs appear. `correlate_deploy_with_errors` is supposed to
find exactly that. Everything else is background noise.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from typing import Any

SEED = 1729
WINDOW_MINUTES = 24 * 60
NOW = datetime(2026, 7, 16, 18, 0, tzinfo=timezone.utc)

# The bad deploy: how long before NOW it landed, and which service it broke.
REGRESSION_SERVICE = "checkout-api"
REGRESSION_AT = NOW - timedelta(hours=3)


@dataclass(frozen=True)
class Service:
    name: str
    team: str
    tier: str  # tier1 = customer-facing, tier2 = internal
    repo: str
    runbook_url: str
    slo_p99_ms: int
    slo_error_rate: float


SERVICES: list[Service] = [
    Service("checkout-api", "payments", "tier1", "acme/checkout-api",
            "https://runbooks.acme.dev/checkout-api", 400, 0.01),
    Service("payments-worker", "payments", "tier1", "acme/payments-worker",
            "https://runbooks.acme.dev/payments-worker", 2000, 0.005),
    Service("auth-gateway", "platform", "tier1", "acme/auth-gateway",
            "https://runbooks.acme.dev/auth-gateway", 250, 0.001),
    Service("search-indexer", "discovery", "tier2", "acme/search-indexer",
            "https://runbooks.acme.dev/search-indexer", 5000, 0.02),
    Service("notification-svc", "growth", "tier2", "acme/notification-svc",
            "https://runbooks.acme.dev/notification-svc", 1500, 0.03),
]

SERVICE_BY_NAME = {s.name: s for s in SERVICES}

# Baseline behaviour per service: (p50_ms, p99_ms, error_rate, rps)
BASELINE: dict[str, tuple[float, float, float, float]] = {
    "checkout-api": (48, 210, 0.004, 320),
    "payments-worker": (310, 1250, 0.002, 45),
    "auth-gateway": (22, 90, 0.0005, 900),
    "search-indexer": (890, 3400, 0.011, 12),
    "notification-svc": (140, 700, 0.018, 60),
}

METRIC_NAMES = ["latency_p50_ms", "latency_p99_ms", "error_rate", "rps", "cpu_pct"]


def _diurnal(minute_offset: int) -> float:
    """Traffic multiplier: a soft daily cycle so the data doesn't look flat."""
    import math

    hour = ((NOW - timedelta(minutes=minute_offset)).hour) % 24
    return 0.65 + 0.45 * math.sin((hour - 3) / 24 * 2 * math.pi)


def _regression_factor(service: str, ts: datetime) -> tuple[float, float]:
    """(latency_multiplier, error_rate_multiplier) for the planted regression.

    Ramps in over ~10 minutes after the bad deploy rather than stepping, which
    is what a bad rollout actually looks like.
    """
    if service != REGRESSION_SERVICE or ts < REGRESSION_AT:
        return 1.0, 1.0
    minutes_in = (ts - REGRESSION_AT).total_seconds() / 60
    ramp = min(1.0, minutes_in / 10)
    return 1.0 + 3.1 * ramp, 1.0 + 11.0 * ramp


def generate_metrics() -> dict[str, list[dict[str, Any]]]:
    """One sample per minute per service for the last 24h."""
    rng = random.Random(SEED)
    out: dict[str, list[dict[str, Any]]] = {}

    for svc in SERVICES:
        p50, p99, err, rps = BASELINE[svc.name]
        series: list[dict[str, Any]] = []
        for i in range(WINDOW_MINUTES, -1, -1):
            ts = NOW - timedelta(minutes=i)
            load = _diurnal(i)
            lat_mult, err_mult = _regression_factor(svc.name, ts)

            series.append({
                "timestamp": ts.isoformat(),
                "latency_p50_ms": round(p50 * lat_mult * rng.uniform(0.88, 1.14), 1),
                "latency_p99_ms": round(p99 * lat_mult * rng.uniform(0.82, 1.25), 1),
                "error_rate": round(min(1.0, err * err_mult * rng.uniform(0.6, 1.5)), 5),
                "rps": round(rps * load * rng.uniform(0.9, 1.1), 1),
                "cpu_pct": round(min(99.0, 34 * load * lat_mult * rng.uniform(0.85, 1.2)), 1),
            })
        out[svc.name] = series
    return out


LOG_TEMPLATES: dict[str, list[tuple[str, str]]] = {
    "checkout-api": [
        ("INFO", "POST /v1/checkout/session 201 in {ms}ms trace={trace}"),
        ("INFO", "cart {cart} reserved {n} items"),
        ("WARN", "downstream payments-worker slow: {ms}ms trace={trace}"),
        ("ERROR", "POST /v1/checkout/session 500 upstream_timeout after {ms}ms trace={trace}"),
        ("ERROR", "connection pool exhausted (size=32, waiters={n}) trace={trace}"),
    ],
    "payments-worker": [
        ("INFO", "settled batch {cart} in {ms}ms"),
        ("WARN", "retrying psp call attempt={n} trace={trace}"),
        ("ERROR", "psp declined txn {cart} code=insufficient_funds trace={trace}"),
    ],
    "auth-gateway": [
        ("INFO", "token issued sub={cart} in {ms}ms"),
        ("WARN", "jwks cache miss, refetching trace={trace}"),
        ("ERROR", "token validation failed: expired trace={trace}"),
    ],
    "search-indexer": [
        ("INFO", "indexed {n} docs in {ms}ms"),
        ("WARN", "index lag {n}s above target trace={trace}"),
        ("ERROR", "bulk index rejected: queue full trace={trace}"),
    ],
    "notification-svc": [
        ("INFO", "sent {n} push notifications in {ms}ms"),
        ("WARN", "apns throttled, backing off {ms}ms trace={trace}"),
        ("ERROR", "smtp relay refused connection trace={trace}"),
    ],
}


def generate_logs() -> list[dict[str, Any]]:
    """~4000 log lines across all services, ordered newest-first.

    Error density tracks the metrics: after the bad deploy, checkout-api
    starts emitting mostly upstream_timeout / pool-exhausted errors.
    """
    rng = random.Random(SEED + 1)
    logs: list[dict[str, Any]] = []

    for svc in SERVICES:
        templates = LOG_TEMPLATES[svc.name]
        n_lines = 900 if svc.tier == "tier1" else 450
        for _ in range(n_lines):
            ts = NOW - timedelta(minutes=rng.uniform(0, WINDOW_MINUTES))
            _, err_mult = _regression_factor(svc.name, ts)

            # After the regression, weight heavily toward ERROR templates.
            if err_mult > 1.0 and rng.random() < 0.55:
                candidates = [t for t in templates if t[0] == "ERROR"]
            else:
                candidates = templates
            level, tmpl = rng.choice(candidates)

            logs.append({
                "timestamp": ts.isoformat(),
                "service": svc.name,
                "level": level,
                "message": tmpl.format(
                    ms=rng.randint(8, 4200),
                    trace=f"{rng.getrandbits(48):012x}",
                    cart=f"c_{rng.getrandbits(28):07x}",
                    n=rng.randint(1, 64),
                ),
                "host": f"{svc.name}-{rng.randint(1, 6)}",
            })

    logs.sort(key=lambda r: r["timestamp"], reverse=True)
    return logs


def generate_deploys() -> list[dict[str, Any]]:
    """Deploy history. The checkout-api v2.4.0 entry is the culprit."""
    rng = random.Random(SEED + 2)
    deploys: list[dict[str, Any]] = []

    # The planted bad deploy.
    deploys.append({
        "id": "dpl_8f3a91",
        "service": REGRESSION_SERVICE,
        "version": "v2.4.0",
        "timestamp": REGRESSION_AT.isoformat(),
        "status": "succeeded",
        "author": "rmoraes",
        "commit": "a91f3c2",
        "summary": "feat: inline PSP risk scoring on checkout path",
        "rollback_of": None,
    })

    # Background deploys, none of them interesting.
    background = [
        ("payments-worker", "v5.1.2", 9.5, "chore: bump psp sdk"),
        ("auth-gateway", "v1.9.0", 14.0, "perf: cache jwks for 10m"),
        ("search-indexer", "v0.44.1", 6.0, "fix: retry bulk rejects"),
        ("notification-svc", "v3.2.0", 20.0, "feat: apns batching"),
        ("checkout-api", "v2.3.9", 27.0, "fix: null cart guard"),
        ("payments-worker", "v5.1.1", 31.0, "chore: log tidy"),
    ]
    for i, (svc, ver, hours_ago, summary) in enumerate(background):
        deploys.append({
            "id": f"dpl_{rng.getrandbits(24):06x}",
            "service": svc,
            "version": ver,
            "timestamp": (NOW - timedelta(hours=hours_ago)).isoformat(),
            "status": "succeeded" if i != 3 else "rolled_back",
            "author": rng.choice(["rmoraes", "jbatista", "acosta", "lferreira"]),
            "commit": f"{rng.getrandbits(28):07x}",
            "summary": summary,
            "rollback_of": None,
        })

    deploys.sort(key=lambda d: d["timestamp"], reverse=True)
    return deploys


# Incidents are the one mutable collection — `open_incident` appends here.
INCIDENTS: list[dict[str, Any]] = [
    {
        "id": "INC-1042",
        "service": "search-indexer",
        "title": "Index lag above 300s during nightly reindex",
        "severity": "SEV3",
        "status": "resolved",
        "opened_at": (NOW - timedelta(hours=19)).isoformat(),
        "opened_by": "system:autodetect",
    },
]

METRICS = generate_metrics()
LOGS = generate_logs()
DEPLOYS = generate_deploys()


def service_dicts() -> list[dict[str, Any]]:
    return [asdict(s) for s in SERVICES]


def next_incident_id() -> str:
    return f"INC-{1042 + len(INCIDENTS)}"
