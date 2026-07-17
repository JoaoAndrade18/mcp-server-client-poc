"""The observability REST API.

This is the "existing system" in the POC — the service that would already be
running at your company before anyone said the word MCP. It knows nothing
about MCP, has no LLM in it, and is deliberately a plain FastAPI app.

Keeping it separate is the whole architectural point: the MCP server is an
adapter in front of this, not a rewrite of it.

Run: uv run uvicorn obs.api:app --port 8081
"""

from __future__ import annotations

import math
import statistics
import time
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

from obs import data

app = FastAPI(
    title="Acme Observability API",
    version="1.0.0",
    description="Logs, metrics, deploys and incidents for Acme services.",
)

# Demo credential. In a real deployment this is a real IdP / secret manager;
# a hardcoded token is acceptable here only because nothing real is behind it.
API_TOKEN = "obs_local_dev_token"

# --- request counters, exposed at /metrics -----------------------------------

_counters: dict[str, int] = {}
_latencies: dict[str, list[float]] = {}


def percentile(values: list[float], q: float) -> float:
    """Nearest-rank percentile. Rounds up and clamps — `int(n * q) - 1` returns
    the minimum for small n, which silently yields a p95 below the mean."""
    if not values:
        return 0.0
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))
    return ordered[k]


def _record(endpoint: str, elapsed_ms: float) -> None:
    _counters[endpoint] = _counters.get(endpoint, 0) + 1
    _latencies.setdefault(endpoint, []).append(elapsed_ms)


@app.middleware("http")
async def timing_middleware(request, call_next):
    started = time.perf_counter()
    response = await call_next(request)
    _record(request.url.path, (time.perf_counter() - started) * 1000)
    return response


def require_token(authorization: Annotated[str | None, Header()] = None) -> str:
    """Bearer auth. Every data endpoint depends on this."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer token")
    token = authorization.removeprefix("Bearer ").strip()
    if token != API_TOKEN:
        raise HTTPException(403, "invalid token")
    return token


Auth = Annotated[str, Depends(require_token)]


# --- models ------------------------------------------------------------------

class LogEntry(BaseModel):
    timestamp: str
    service: str
    level: str
    message: str
    host: str


class MetricSummary(BaseModel):
    service: str
    metric: str
    window_minutes: int
    samples: int
    min: float
    max: float
    mean: float
    p95: float
    latest: float
    slo_breached: bool | None = None


class IncidentIn(BaseModel):
    service: str
    title: str = Field(min_length=8, max_length=160)
    severity: Literal["SEV1", "SEV2", "SEV3"]
    opened_by: str


class Incident(BaseModel):
    id: str
    service: str
    title: str
    severity: str
    status: str
    opened_at: str
    opened_by: str


# --- endpoints ---------------------------------------------------------------

@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "services": len(data.SERVICES), "now": data.NOW.isoformat()}


@app.get("/v1/services")
def list_services(_: Auth) -> list[dict[str, Any]]:
    return data.service_dicts()


@app.get("/v1/logs")
def query_logs(
    _: Auth,
    service: str | None = None,
    level: Literal["DEBUG", "INFO", "WARN", "ERROR"] | None = None,
    contains: str | None = None,
    since_minutes: int = Query(60, ge=1, le=1440),
    limit: int = Query(50, ge=1, le=500),
) -> list[LogEntry]:
    cutoff = (data.NOW - timedelta(minutes=since_minutes)).isoformat()
    rows = [r for r in data.LOGS if r["timestamp"] >= cutoff]

    if service:
        if service not in data.SERVICE_BY_NAME:
            raise HTTPException(404, f"unknown service: {service}")
        rows = [r for r in rows if r["service"] == service]
    if level:
        rows = [r for r in rows if r["level"] == level]
    if contains:
        needle = contains.lower()
        rows = [r for r in rows if needle in r["message"].lower()]

    return [LogEntry(**r) for r in rows[:limit]]


@app.get("/v1/metrics/{service}")
def get_metrics(
    service: str,
    _: Auth,
    metric: str = Query("latency_p99_ms"),
    since_minutes: int = Query(60, ge=1, le=1440),
) -> MetricSummary:
    if service not in data.SERVICE_BY_NAME:
        raise HTTPException(404, f"unknown service: {service}")
    if metric not in data.METRIC_NAMES:
        raise HTTPException(400, f"unknown metric: {metric}. valid: {data.METRIC_NAMES}")

    cutoff = (data.NOW - timedelta(minutes=since_minutes)).isoformat()
    values = [s[metric] for s in data.METRICS[service] if s["timestamp"] >= cutoff]
    if not values:
        raise HTTPException(404, "no samples in window")

    svc = data.SERVICE_BY_NAME[service]
    p95 = percentile(values, 0.95)

    breached: bool | None = None
    if metric == "latency_p99_ms":
        breached = p95 > svc.slo_p99_ms
    elif metric == "error_rate":
        breached = statistics.mean(values) > svc.slo_error_rate

    return MetricSummary(
        service=service,
        metric=metric,
        window_minutes=since_minutes,
        samples=len(values),
        min=round(min(values), 4),
        max=round(max(values), 4),
        mean=round(statistics.mean(values), 4),
        p95=round(p95, 4),
        latest=round(values[-1], 4),
        slo_breached=breached,
    )


@app.get("/v1/metrics/{service}/series")
def get_series(
    service: str,
    _: Auth,
    metric: str = Query("latency_p99_ms"),
    since_minutes: int = Query(60, ge=1, le=1440),
    bucket_minutes: int = Query(5, ge=1, le=60),
) -> dict[str, Any]:
    """Downsampled time series — bucketed so the payload stays small."""
    if service not in data.SERVICE_BY_NAME:
        raise HTTPException(404, f"unknown service: {service}")
    if metric not in data.METRIC_NAMES:
        raise HTTPException(400, f"unknown metric: {metric}")

    cutoff = (data.NOW - timedelta(minutes=since_minutes)).isoformat()
    samples = [s for s in data.METRICS[service] if s["timestamp"] >= cutoff]

    buckets: list[dict[str, Any]] = []
    for i in range(0, len(samples), bucket_minutes):
        chunk = samples[i : i + bucket_minutes]
        if chunk:
            buckets.append({
                "timestamp": chunk[0]["timestamp"],
                "value": round(statistics.mean(s[metric] for s in chunk), 4),
            })

    return {"service": service, "metric": metric, "bucket_minutes": bucket_minutes,
            "points": buckets}


@app.get("/v1/deploys")
def get_deploys(
    _: Auth,
    service: str | None = None,
    since_minutes: int = Query(1440, ge=1, le=1440),
) -> list[dict[str, Any]]:
    cutoff = (data.NOW - timedelta(minutes=since_minutes)).isoformat()
    rows = [d for d in data.DEPLOYS if d["timestamp"] >= cutoff]
    if service:
        if service not in data.SERVICE_BY_NAME:
            raise HTTPException(404, f"unknown service: {service}")
        rows = [d for d in rows if d["service"] == service]
    return rows


@app.get("/v1/incidents")
def list_incidents(_: Auth) -> list[Incident]:
    return [Incident(**i) for i in data.INCIDENTS]


@app.post("/v1/incidents", status_code=201)
def open_incident(body: IncidentIn, _: Auth) -> Incident:
    if body.service not in data.SERVICE_BY_NAME:
        raise HTTPException(404, f"unknown service: {body.service}")

    incident = {
        "id": data.next_incident_id(),
        "service": body.service,
        "title": body.title,
        "severity": body.severity,
        "status": "open",
        "opened_at": datetime.now(data.NOW.tzinfo).isoformat(),
        "opened_by": body.opened_by,
    }
    data.INCIDENTS.append(incident)
    return Incident(**incident)


@app.get("/metrics")
def api_metrics() -> dict[str, Any]:
    """Self-metrics for the API itself, in the shape a dashboard would want."""
    out: dict[str, Any] = {}
    for endpoint, count in sorted(_counters.items()):
        lats = _latencies.get(endpoint, [])
        out[endpoint] = {
            "requests": count,
            "latency_ms": {
                "mean": round(statistics.mean(lats), 2) if lats else 0.0,
                "max": round(max(lats), 2) if lats else 0.0,
            },
        }
    return {"endpoints": out, "total_requests": sum(_counters.values())}
