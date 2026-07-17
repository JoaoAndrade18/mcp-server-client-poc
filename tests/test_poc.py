"""Tests. Run: uv run pytest -q

The percentile tests exist because the naive `int(n * q) - 1` version shipped
in the first draft of this POC and produced a p95 *below* the mean on the
server's own /metrics endpoint. The bug was only visible because the server
reports its own latency — which is the argument for building that in early.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from obs import data
from obs.api import app, percentile

client = TestClient(app)
AUTH = {"Authorization": "Bearer obs_local_dev_token"}


# --- percentile --------------------------------------------------------------

def test_percentile_small_n_is_not_the_minimum():
    # The regression: int(2 * 0.95) - 1 == 0 -> returns min(). p95 of two
    # samples must be the larger one.
    assert percentile([5.0, 100.0], 0.95) == 100.0


def test_percentile_never_below_mean_for_monotonic_input():
    import statistics

    for n in range(1, 40):
        vals = [float(i) for i in range(n)]
        assert percentile(vals, 0.95) >= statistics.mean(vals)


def test_percentile_edges():
    assert percentile([], 0.95) == 0.0
    assert percentile([7.0], 0.95) == 7.0
    assert percentile(list(range(1, 101)), 0.95) == 95


# --- auth --------------------------------------------------------------------

def test_endpoints_require_a_token():
    assert client.get("/v1/services").status_code == 401


def test_bad_token_is_rejected():
    r = client.get("/v1/services", headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 403


# --- data endpoints ----------------------------------------------------------

def test_list_services():
    r = client.get("/v1/services", headers=AUTH)
    assert r.status_code == 200
    assert {s["name"] for s in r.json()} == {s.name for s in data.SERVICES}


def test_unknown_service_is_404_not_empty_list():
    # Returning [] for a typo'd name is the failure mode that makes an agent
    # confidently report "no errors found" for a service that doesn't exist.
    assert client.get("/v1/logs", params={"service": "nope"}, headers=AUTH).status_code == 404
    assert client.get("/v1/metrics/nope", headers=AUTH).status_code == 404


def test_log_filters_apply():
    r = client.get("/v1/logs", headers=AUTH, params={
        "service": "checkout-api", "level": "ERROR", "since_minutes": 120, "limit": 25,
    })
    rows = r.json()
    assert rows
    assert all(x["level"] == "ERROR" and x["service"] == "checkout-api" for x in rows)


def test_metric_window_is_respected():
    r = client.get("/v1/metrics/checkout-api", headers=AUTH,
                   params={"metric": "error_rate", "since_minutes": 30})
    body = r.json()
    assert body["samples"] <= 31
    assert body["min"] <= body["mean"] <= body["max"]


def test_invalid_metric_name_is_400():
    r = client.get("/v1/metrics/checkout-api", headers=AUTH, params={"metric": "bogus"})
    assert r.status_code == 400


# --- the planted regression --------------------------------------------------

def test_the_regression_is_actually_in_the_data():
    """If this fails the demo is a lie — the correlation tool would find nothing."""
    recent = client.get("/v1/metrics/checkout-api", headers=AUTH,
                        params={"metric": "error_rate", "since_minutes": 60}).json()
    old = client.get("/v1/metrics/checkout-api", headers=AUTH,
                     params={"metric": "error_rate", "since_minutes": 1440}).json()
    assert recent["mean"] > old["mean"] * 3
    assert recent["slo_breached"] is True


def test_healthy_service_stays_healthy():
    r = client.get("/v1/metrics/auth-gateway", headers=AUTH,
                   params={"metric": "error_rate", "since_minutes": 60}).json()
    assert r["slo_breached"] is False


def test_the_suspect_deploy_is_the_most_recent_one():
    deploys = client.get("/v1/deploys", headers=AUTH,
                         params={"service": "checkout-api", "since_minutes": 360}).json()
    assert deploys[0]["version"] == "v2.4.0"


# --- incidents ---------------------------------------------------------------

def test_open_incident_appends():
    before = len(client.get("/v1/incidents", headers=AUTH).json())
    r = client.post("/v1/incidents", headers=AUTH, json={
        "service": "checkout-api", "title": "test incident from the suite",
        "severity": "SEV3", "opened_by": "pytest",
    })
    assert r.status_code == 201
    assert r.json()["status"] == "open"
    assert len(client.get("/v1/incidents", headers=AUTH).json()) == before + 1


def test_incident_validation_rejects_bad_severity():
    r = client.post("/v1/incidents", headers=AUTH, json={
        "service": "checkout-api", "title": "a valid length title here",
        "severity": "SEV9", "opened_by": "pytest",
    })
    assert r.status_code == 422


def test_incident_on_unknown_service_is_404():
    r = client.post("/v1/incidents", headers=AUTH, json={
        "service": "ghost", "title": "a valid length title here",
        "severity": "SEV3", "opened_by": "pytest",
    })
    assert r.status_code == 404


# --- MCP layer ---------------------------------------------------------------

@pytest.mark.anyio
async def test_mcp_exposes_the_expected_surface():
    from obs.mcp_server import mcp

    names = {t.name for t in await mcp.list_tools()}
    assert names == {
        "list_services", "query_logs", "get_metrics", "get_deploys",
        "correlate_deploy_with_errors", "open_incident",
    }


@pytest.mark.anyio
async def test_only_open_incident_is_marked_as_writing():
    """The readOnlyHint annotation is what a client uses to decide whether to
    ask a human first. If it drifts, the confirmation prompt silently stops."""
    from obs.mcp_server import mcp

    writes = {t.name for t in await mcp.list_tools()
              if not (t.annotations and t.annotations.readOnlyHint)}
    assert writes == {"open_incident"}


@pytest.fixture
def anyio_backend():
    return "asyncio"
