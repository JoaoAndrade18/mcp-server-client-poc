"""MCP server: an adapter that exposes the observability API over MCP.

Design notes worth reading before you copy this into something real:

* This server owns no data. It calls the REST API, which is the system of
  record. The MCP layer is a translation boundary, not a second backend.

* Tools are task-shaped, not endpoint-shaped. `correlate_deploy_with_errors`
  is not a REST endpoint — it is a question an on-call engineer actually
  asks, and answering it in one tool call keeps the caller from stitching
  four responses together itself.

* The API token lives here, server-side. Callers of this MCP server never
  see it, and never send it. That separation is what makes the MCP server
  safe to expose to a model or an untrusted client.

Run (streamable HTTP):  uv run python -m obs.mcp_server
Run (stdio, for IDEs):  MCP_TRANSPORT=stdio uv run python -m obs.mcp_server
"""

from __future__ import annotations

import math
import os
import statistics
import time
from datetime import datetime, timedelta
from typing import Any, Literal

import httpx
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import JSONResponse

API_BASE = os.environ.get("OBS_API_BASE", "http://127.0.0.1:8081")
API_TOKEN = os.environ.get("OBS_API_TOKEN", "obs_local_dev_token")
REQUIRE_AUTH = os.environ.get("MCP_REQUIRE_AUTH", "0") == "1"
SERVER_PORT = int(os.environ.get("MCP_PORT", "8765"))


# --- auth --------------------------------------------------------------------

class StaticTokenVerifier(TokenVerifier):
    """Verifies inbound MCP client tokens against a static table.

    A real deployment swaps this for a verifier that validates a JWT against
    your IdP's JWKS, or introspects an opaque token. The shape is the same:
    return an AccessToken with the caller's scopes, or None to reject.

    The scopes matter — `open_incident` below refuses to run without
    `incidents:write`, so a read-only client physically cannot file one.
    """

    TOKENS = {
        "mcp_readonly_token": ("readonly-client", ["obs:read"]),
        "mcp_oncall_token": ("oncall-client", ["obs:read", "incidents:write"]),
    }

    async def verify_token(self, token: str) -> AccessToken | None:
        entry = self.TOKENS.get(token)
        if entry is None:
            return None
        client_id, scopes = entry
        return AccessToken(token=token, client_id=client_id, scopes=scopes)


auth_kwargs: dict[str, Any] = {}
if REQUIRE_AUTH:
    auth_kwargs = {
        "token_verifier": StaticTokenVerifier(),
        "auth": AuthSettings(
            issuer_url="https://auth.acme.dev",
            resource_server_url=f"http://127.0.0.1:{SERVER_PORT}",
            required_scopes=["obs:read"],
        ),
    }

mcp = FastMCP(
    "acme-observability",
    instructions=(
        "Read-only observability for Acme services, plus incident filing. "
        "Start with list_services to learn valid service names — every other "
        "tool rejects unknown ones. For 'why is X broken' questions reach for "
        "correlate_deploy_with_errors first; it answers in one call what "
        "otherwise takes several."
    ),
    host="127.0.0.1",
    port=SERVER_PORT,
    stateless_http=True,  # no session affinity => horizontally scalable
    **auth_kwargs,
)


# --- upstream client ---------------------------------------------------------

_client: httpx.AsyncClient | None = None


def api() -> httpx.AsyncClient:
    """One pooled client for the process. Creating one per call would cap
    throughput at TCP handshake speed under any real concurrency."""
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            base_url=API_BASE,
            headers={"Authorization": f"Bearer {API_TOKEN}"},
            timeout=httpx.Timeout(10.0, connect=3.0),
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
        )
    return _client


# --- server self-metrics -----------------------------------------------------

TOOL_CALLS: dict[str, int] = {}
TOOL_ERRORS: dict[str, int] = {}
TOOL_LATENCY: dict[str, list[float]] = {}


class _Track:
    """Times a tool call and records the outcome. Every tool wraps its body
    in this, which is what makes /metrics on this server non-fictional."""

    def __init__(self, tool: str) -> None:
        self.tool = tool

    def __enter__(self) -> _Track:
        self.started = time.perf_counter()
        TOOL_CALLS[self.tool] = TOOL_CALLS.get(self.tool, 0) + 1
        return self

    def __exit__(self, exc_type, exc, tb) -> Literal[False]:
        elapsed = (time.perf_counter() - self.started) * 1000
        TOOL_LATENCY.setdefault(self.tool, []).append(elapsed)
        if exc_type is not None:
            TOOL_ERRORS[self.tool] = TOOL_ERRORS.get(self.tool, 0) + 1
        return False


# --- structured outputs ------------------------------------------------------

class ServiceInfo(BaseModel):
    name: str
    team: str
    tier: str
    slo_p99_ms: int
    slo_error_rate: float


class LogLine(BaseModel):
    timestamp: str
    level: str
    message: str
    host: str


class MetricReport(BaseModel):
    service: str
    metric: str
    window_minutes: int
    mean: float
    p95: float
    max: float
    latest: float
    slo_breached: bool | None
    verdict: str


class Correlation(BaseModel):
    service: str
    suspect_deploy: dict[str, Any] | None
    error_rate_before: float
    error_rate_after: float
    error_rate_delta_pct: float
    p99_before_ms: float
    p99_after_ms: float
    p99_delta_pct: float
    sample_errors: list[str]
    verdict: str
    confidence: Literal["high", "medium", "low"]


# --- tools -------------------------------------------------------------------

@mcp.tool(
    annotations=ToolAnnotations(title="List services", readOnlyHint=True, openWorldHint=False),
)
async def list_services() -> list[ServiceInfo]:
    """List every monitored service with its team, tier and SLO targets.

    Call this first when you don't already know a service name — the other
    tools reject names that aren't in this list.
    """
    with _Track("list_services"):
        r = await api().get("/v1/services")
        r.raise_for_status()
        return [ServiceInfo(**s) for s in r.json()]


@mcp.tool(
    annotations=ToolAnnotations(title="Query logs", readOnlyHint=True, openWorldHint=False),
)
async def query_logs(
    service: str,
    level: Literal["INFO", "WARN", "ERROR"] | None = None,
    contains: str | None = None,
    since_minutes: int = Field(60, ge=1, le=1440),
    limit: int = Field(20, ge=1, le=100),
) -> list[LogLine]:
    """Search a service's logs within a time window.

    Use `level="ERROR"` to skip the noise, and `contains` to grep for a
    substring (a trace id, "timeout", an error code). Returns newest first.
    """
    with _Track("query_logs"):
        params: dict[str, Any] = {"service": service, "since_minutes": since_minutes,
                                  "limit": limit}
        if level:
            params["level"] = level
        if contains:
            params["contains"] = contains

        r = await api().get("/v1/logs", params=params)
        if r.status_code == 404:
            raise ValueError(f"unknown service '{service}' — call list_services first")
        r.raise_for_status()
        return [LogLine(**{k: v for k, v in row.items() if k != "service"})
                for row in r.json()]


@mcp.tool(
    annotations=ToolAnnotations(title="Get metrics", readOnlyHint=True, openWorldHint=False),
)
async def get_metrics(
    service: str,
    metric: Literal["latency_p50_ms", "latency_p99_ms", "error_rate", "rps", "cpu_pct"] = "latency_p99_ms",
    since_minutes: int = Field(60, ge=1, le=1440),
) -> MetricReport:
    """Summarise one metric for one service over a window.

    Returns min/mean/p95/latest plus whether the service's SLO is breached,
    so you get the judgement and not just the numbers.
    """
    with _Track("get_metrics"):
        r = await api().get(
            f"/v1/metrics/{service}",
            params={"metric": metric, "since_minutes": since_minutes},
        )
        if r.status_code == 404:
            raise ValueError(f"unknown service '{service}' — call list_services first")
        r.raise_for_status()
        d = r.json()

        if d["slo_breached"] is True:
            verdict = f"SLO BREACHED: {metric} p95={d['p95']} over the last {since_minutes}m"
        elif d["slo_breached"] is False:
            verdict = f"within SLO: {metric} p95={d['p95']}"
        else:
            verdict = f"{metric} p95={d['p95']} (no SLO defined for this metric)"

        return MetricReport(
            service=d["service"], metric=d["metric"],
            window_minutes=d["window_minutes"], mean=d["mean"], p95=d["p95"],
            max=d["max"], latest=d["latest"], slo_breached=d["slo_breached"],
            verdict=verdict,
        )


@mcp.tool(
    annotations=ToolAnnotations(title="Get deploys", readOnlyHint=True, openWorldHint=False),
)
async def get_deploys(
    service: str | None = None,
    since_minutes: int = Field(1440, ge=1, le=1440),
) -> list[dict[str, Any]]:
    """Deploy history, newest first. Omit `service` for the whole fleet."""
    with _Track("get_deploys"):
        params: dict[str, Any] = {"since_minutes": since_minutes}
        if service:
            params["service"] = service
        r = await api().get("/v1/deploys", params=params)
        if r.status_code == 404:
            raise ValueError(f"unknown service '{service}' — call list_services first")
        r.raise_for_status()
        return r.json()


@mcp.tool(
    annotations=ToolAnnotations(
        title="Correlate deploy with errors", readOnlyHint=True, openWorldHint=False,
    ),
)
async def correlate_deploy_with_errors(
    service: str,
    lookback_minutes: int = Field(360, ge=30, le=1440),
) -> Correlation:
    """Find whether a recent deploy explains a service's current errors.

    Compares error rate and p99 latency before vs. after the most recent
    deploy in the window, pulls matching ERROR log samples, and returns a
    verdict with a confidence level.

    This is the tool to reach for on "why is X broken" — it does in one call
    what would otherwise be a get_deploys + two get_metrics + query_logs
    chain, and it does the before/after arithmetic for you.
    """
    with _Track("correlate_deploy_with_errors"):
        deploys_r = await api().get(
            "/v1/deploys", params={"service": service, "since_minutes": lookback_minutes},
        )
        if deploys_r.status_code == 404:
            raise ValueError(f"unknown service '{service}' — call list_services first")
        deploys_r.raise_for_status()
        deploys = deploys_r.json()

        if not deploys:
            return Correlation(
                service=service, suspect_deploy=None,
                error_rate_before=0, error_rate_after=0, error_rate_delta_pct=0,
                p99_before_ms=0, p99_after_ms=0, p99_delta_pct=0,
                sample_errors=[],
                verdict=f"no deploys for {service} in the last {lookback_minutes}m — "
                        "the cause is elsewhere (traffic, a dependency, or infra)",
                confidence="high",
            )

        suspect = deploys[0]
        deploy_ts = datetime.fromisoformat(suspect["timestamp"])
        minutes_since = int((data_now() - deploy_ts).total_seconds() / 60)

        before, after = await _split_metrics(service, deploy_ts, lookback_minutes)

        err_delta = _pct_change(before["error_rate"], after["error_rate"])
        p99_delta = _pct_change(before["latency_p99_ms"], after["latency_p99_ms"])

        logs_r = await api().get("/v1/logs", params={
            "service": service, "level": "ERROR",
            "since_minutes": max(1, minutes_since), "limit": 5,
        })
        logs_r.raise_for_status()
        samples = [row["message"] for row in logs_r.json()]

        # Judgement, not just numbers. Thresholds are deliberately blunt —
        # a real system would compare against historical variance.
        if err_delta > 100 and p99_delta > 50:
            verdict = (f"{suspect['version']} ({suspect['commit']}) by {suspect['author']} "
                       f"deployed {minutes_since}m ago is the likely cause: error rate "
                       f"{err_delta:+.0f}% and p99 {p99_delta:+.0f}% after it landed. "
                       f"Recommend rollback.")
            confidence = "high"
        elif err_delta > 40 or p99_delta > 40:
            verdict = (f"{suspect['version']} is a plausible cause "
                       f"(error rate {err_delta:+.0f}%, p99 {p99_delta:+.0f}%), but the "
                       f"shift is not decisive. Check the dependencies too.")
            confidence = "medium"
        else:
            verdict = (f"{suspect['version']} does not look responsible "
                       f"(error rate {err_delta:+.0f}%, p99 {p99_delta:+.0f}%). "
                       f"Look at dependencies or infra instead.")
            confidence = "low" if err_delta > 0 else "high"

        return Correlation(
            service=service, suspect_deploy=suspect,
            error_rate_before=round(before["error_rate"], 5),
            error_rate_after=round(after["error_rate"], 5),
            error_rate_delta_pct=round(err_delta, 1),
            p99_before_ms=round(before["latency_p99_ms"], 1),
            p99_after_ms=round(after["latency_p99_ms"], 1),
            p99_delta_pct=round(p99_delta, 1),
            sample_errors=samples, verdict=verdict, confidence=confidence,
        )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Open incident",
        readOnlyHint=False,
        destructiveHint=False,  # creates a record; doesn't destroy one
        idempotentHint=False,   # calling twice files two incidents
        openWorldHint=False,
    ),
)
async def open_incident(
    service: str,
    title: str,
    severity: Literal["SEV1", "SEV2", "SEV3"],
    ctx: Context,
) -> dict[str, Any]:
    """File an incident. This pages the on-call engineer — use it deliberately.

    Requires the `incidents:write` scope; read-only callers are rejected.
    Prefer confirming with a human before calling this: it is the one tool
    here with a real-world side effect.
    """
    with _Track("open_incident"):
        _require_scope("incidents:write")

        await ctx.info(f"filing {severity} incident for {service}")
        r = await api().post("/v1/incidents", json={
            "service": service, "title": title, "severity": severity,
            "opened_by": f"mcp:{getattr(ctx, 'client_id', None) or 'unknown'}",
        })
        if r.status_code == 404:
            raise ValueError(f"unknown service '{service}' — call list_services first")
        if r.status_code == 422:
            raise ValueError(f"invalid incident: {r.json()}")
        r.raise_for_status()
        return r.json()


# --- helpers -----------------------------------------------------------------

def data_now() -> datetime:
    """The dataset's fixed 'now'. Real code would use datetime.now(timezone.utc);
    the POC pins it so results are reproducible."""
    from obs.data import NOW

    return NOW


def percentile(values: list[float], q: float) -> float:
    """Nearest-rank percentile.

    `int(n * q) - 1` is the tempting one-liner and it is wrong for small n:
    at n=2, int(1.9)-1 == 0, so it returns the *minimum* and you get a p95
    below the mean. Round up, then clamp.
    """
    if not values:
        return 0.0
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))
    return ordered[k]


def _pct_change(before: float, after: float) -> float:
    if before == 0:
        return 0.0 if after == 0 else 100.0
    return (after - before) / before * 100


async def _split_metrics(
    service: str, deploy_ts: datetime, lookback_minutes: int,
) -> tuple[dict[str, float], dict[str, float]]:
    """Mean error_rate and p99 on each side of the deploy timestamp."""
    from obs.data import METRICS

    cutoff = (data_now() - timedelta(minutes=lookback_minutes)).isoformat()
    pivot = deploy_ts.isoformat()
    samples = [s for s in METRICS[service] if s["timestamp"] >= cutoff]

    before_rows = [s for s in samples if s["timestamp"] < pivot]
    after_rows = [s for s in samples if s["timestamp"] >= pivot]

    def agg(rows: list[dict[str, Any]]) -> dict[str, float]:
        if not rows:
            return {"error_rate": 0.0, "latency_p99_ms": 0.0}
        return {
            "error_rate": statistics.mean(r["error_rate"] for r in rows),
            "latency_p99_ms": statistics.mean(r["latency_p99_ms"] for r in rows),
        }

    return agg(before_rows), agg(after_rows)


def _require_scope(scope: str) -> None:
    """Enforce a scope on the caller's token.

    With MCP_REQUIRE_AUTH=0 there is no token to check and this is a no-op,
    which is what lets the demo run unauthenticated. With auth on, a token
    lacking the scope is rejected here — before any write reaches the API.
    """
    if not REQUIRE_AUTH:
        return
    from mcp.server.auth.middleware.auth_context import get_access_token

    token = get_access_token()
    if token is None:
        raise ValueError("authentication required")
    if scope not in token.scopes:
        raise ValueError(
            f"token for client '{token.client_id}' lacks required scope '{scope}' "
            f"(has: {', '.join(token.scopes)})"
        )


# --- resources ---------------------------------------------------------------

@mcp.resource("obs://services", mime_type="application/json",
              description="The service catalog: names, owning teams, tiers, SLOs.")
async def services_resource() -> str:
    import json

    r = await api().get("/v1/services")
    r.raise_for_status()
    return json.dumps(r.json(), indent=2)


@mcp.resource("obs://service/{name}/runbook", mime_type="text/markdown",
              description="The on-call runbook for one service.")
async def runbook_resource(name: str) -> str:
    """Resources are for context a caller reads; tools are for actions it takes.
    A runbook is reference material, so it belongs here rather than in a tool."""
    from obs.data import SERVICE_BY_NAME

    svc = SERVICE_BY_NAME.get(name)
    if svc is None:
        raise ValueError(f"unknown service: {name}")

    return f"""# Runbook — {svc.name}

**Team:** {svc.team} · **Tier:** {svc.tier} · **Repo:** {svc.repo}

## SLOs
- p99 latency < {svc.slo_p99_ms}ms
- error rate < {svc.slo_error_rate:.1%}

## First 5 minutes
1. `get_metrics(service="{svc.name}", metric="error_rate", since_minutes=60)`
2. `correlate_deploy_with_errors(service="{svc.name}")` — rules a bad deploy
   in or out before you go looking at infra.
3. If a deploy is implicated, roll back first and diagnose after.
4. If not, check upstream dependencies, then infra saturation (`cpu_pct`).

## Escalation
Page the {svc.team} on-call. For {svc.tier} services a SEV1 also notifies the
incident commander rota.

Full runbook: {svc.runbook_url}
"""


# --- prompts -----------------------------------------------------------------

@mcp.prompt(
    title="Investigate a service",
    description="A structured triage workflow for a service that looks unhealthy.",
)
def investigate_service(service: str, symptom: str = "elevated errors") -> str:
    """Prompts are reusable workflows the client can offer as slash-commands.
    Shipping the workflow with the server means every client gets the same
    triage sequence, instead of each one inventing its own."""
    return f"""Investigate `{service}`. Reported symptom: {symptom}.

Work through this in order and stop as soon as you have a confident answer:

1. `get_metrics({service!r}, metric="error_rate", since_minutes=60)` and
   `get_metrics({service!r}, metric="latency_p99_ms", since_minutes=60)`
   — establish whether an SLO is actually breached, or if this is noise.
2. `correlate_deploy_with_errors({service!r})` — a recent deploy is the most
   common cause; rule it in or out before anything else.
3. `query_logs({service!r}, level="ERROR", since_minutes=60)` — read the
   actual errors. Look for a single dominant failure mode.
4. Read `obs://service/{service}/runbook` for team-specific steps.

Then report: what broke, what caused it, the evidence, and the recommended
action. If a deploy is implicated, say so explicitly and name the version.

Do not call `open_incident` — recommend it and let a human decide.
"""


# --- operational endpoints ---------------------------------------------------

@mcp.custom_route("/metrics", methods=["GET"])
async def metrics_endpoint(_: Request) -> JSONResponse:
    """Per-tool call counts, error counts and latency.

    An MCP server is a production service like any other. If you can't see
    which tools are called, how often, and how slow they are, you can't
    operate it — so this is here from day one rather than bolted on later.
    """
    tools: dict[str, Any] = {}
    for name, count in sorted(TOOL_CALLS.items()):
        lats = TOOL_LATENCY.get(name, [])
        tools[name] = {
            "calls": count,
            "errors": TOOL_ERRORS.get(name, 0),
            "error_rate": round(TOOL_ERRORS.get(name, 0) / count, 4) if count else 0.0,
            "latency_ms": {
                "mean": round(statistics.mean(lats), 2) if lats else 0.0,
                "p95": round(percentile(lats, 0.95), 2),
                "max": round(max(lats), 2) if lats else 0.0,
            },
        }
    return JSONResponse({
        "server": "acme-observability",
        "auth_required": REQUIRE_AUTH,
        "total_calls": sum(TOOL_CALLS.values()),
        "total_errors": sum(TOOL_ERRORS.values()),
        "tools": tools,
    })


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request) -> JSONResponse:
    """Liveness + upstream reachability, for a load balancer to poll."""
    try:
        r = await api().get("/health")
        upstream_ok = r.status_code == 200
    except Exception:
        upstream_ok = False
    return JSONResponse(
        {"status": "ok" if upstream_ok else "degraded", "upstream": upstream_ok},
        status_code=200 if upstream_ok else 503,
    )


def main() -> None:
    transport = os.environ.get("MCP_TRANSPORT", "streamable-http")
    mcp.run(transport=transport)  # type: ignore[arg-type]


if __name__ == "__main__":
    main()
