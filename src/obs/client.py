"""MCP client — no LLM.

Everything an LLM would do dynamically, this does on a fixed script. That is
the point: it isolates the protocol from the model. If something breaks here,
it's your server, not the model's reasoning.

Run: uv run python -m obs.client
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:8765/mcp")
MCP_TOKEN = os.environ.get("MCP_TOKEN")  # only needed when MCP_REQUIRE_AUTH=1


# --- output helpers ----------------------------------------------------------

def h1(text: str) -> None:
    print(f"\n\033[1;36m{'━' * 74}\n  {text}\n{'━' * 74}\033[0m")


def h2(text: str) -> None:
    print(f"\n\033[1;33m▸ {text}\033[0m")


def dim(text: str) -> None:
    print(f"\033[2m{text}\033[0m")


def unwrap(result: Any) -> Any:
    """Pull the useful payload out of a CallToolResult.

    Tools that declare a return type get `structuredContent` — parsed data,
    no string parsing needed. That's the path you want. The `content` blocks
    are the human/LLM-readable fallback for tools that don't.
    """
    if getattr(result, "structuredContent", None):
        sc = result.structuredContent
        # The SDK wraps bare list/scalar returns in {"result": ...}.
        return sc.get("result", sc) if isinstance(sc, dict) else sc
    for block in result.content:
        if block.type == "text":
            try:
                return json.loads(block.text)
            except json.JSONDecodeError:
                return block.text
    return None


# --- scenario ----------------------------------------------------------------

async def run() -> int:
    headers = {"Authorization": f"Bearer {MCP_TOKEN}"} if MCP_TOKEN else None

    async with streamablehttp_client(MCP_URL, headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            init = await session.initialize()

            h1(f"Connected — {init.serverInfo.name} v{init.serverInfo.version}")
            caps = init.capabilities
            print(f"  transport   : streamable-http @ {MCP_URL}")
            print(f"  auth        : {'bearer token' if MCP_TOKEN else 'none (dev mode)'}")
            print(f"  capabilities: tools={caps.tools is not None} "
                  f"resources={caps.resources is not None} "
                  f"prompts={caps.prompts is not None}")

            # ---- 1. discovery -----------------------------------------------
            # A real client does exactly this to learn what the server offers.
            # Nothing is hardcoded — the tool list is the API contract.
            h1("1. Discovery — what does this server expose?")

            tools = (await session.list_tools()).tools
            h2(f"{len(tools)} tools")
            for t in tools:
                ann = t.annotations
                mark = "\033[32mread-only\033[0m" if ann and ann.readOnlyHint else "\033[31mWRITES\033[0m"
                print(f"  · {t.name:<32} [{mark}]")
                dim(f"      {(t.description or '').strip().splitlines()[0]}")

            resources = (await session.list_resources()).resources
            templates = (await session.list_resource_templates()).resourceTemplates
            h2(f"{len(resources)} resources, {len(templates)} resource templates")
            for r in resources:
                print(f"  · {r.uri}")
            for t in templates:
                print(f"  · {t.uriTemplate}  (template)")

            prompts = (await session.list_prompts()).prompts
            h2(f"{len(prompts)} prompts")
            for p in prompts:
                args = ", ".join(a.name for a in (p.arguments or []))
                print(f"  · {p.name}({args})")

            # ---- 2. triage --------------------------------------------------
            h1("2. Triage — checkout-api is reportedly throwing errors")

            h2("list_services()")
            services = unwrap(await session.call_tool("list_services", {}))
            print(f"  {'SERVICE':<20} {'TEAM':<11} {'TIER':<7} {'p99 SLO':>9} {'err SLO':>9}")
            for s in services:
                print(f"  {s['name']:<20} {s['team']:<11} {s['tier']:<7} "
                      f"{s['slo_p99_ms']:>7}ms {s['slo_error_rate']:>8.1%}")

            h2("get_metrics(checkout-api, error_rate, 60m)")
            err = unwrap(await session.call_tool("get_metrics", {
                "service": "checkout-api", "metric": "error_rate", "since_minutes": 60,
            }))
            print(f"  mean={err['mean']:.4f}  p95={err['p95']:.4f}  latest={err['latest']:.4f}")
            print(f"  \033[1;31m{err['verdict']}\033[0m" if err["slo_breached"]
                  else f"  {err['verdict']}")

            h2("get_metrics(checkout-api, latency_p99_ms, 60m)")
            lat = unwrap(await session.call_tool("get_metrics", {
                "service": "checkout-api", "metric": "latency_p99_ms", "since_minutes": 60,
            }))
            print(f"  mean={lat['mean']:.1f}ms  p95={lat['p95']:.1f}ms  max={lat['max']:.1f}ms")
            print(f"  \033[1;31m{lat['verdict']}\033[0m" if lat["slo_breached"]
                  else f"  {lat['verdict']}")

            # ---- 3. root cause ----------------------------------------------
            h1("3. Root cause — one tool call instead of four")

            h2("correlate_deploy_with_errors(checkout-api)")
            corr = unwrap(await session.call_tool("correlate_deploy_with_errors", {
                "service": "checkout-api", "lookback_minutes": 360,
            }))
            d = corr["suspect_deploy"]
            print(f"  suspect : {d['version']} ({d['commit']}) by {d['author']}")
            print(f"            {d['summary']}")
            print(f"            deployed {d['timestamp']}")
            print()
            print(f"  {'':<14} {'BEFORE':>12} {'AFTER':>12} {'DELTA':>10}")
            print(f"  {'error_rate':<14} {corr['error_rate_before']:>12.4f} "
                  f"{corr['error_rate_after']:>12.4f} {corr['error_rate_delta_pct']:>9.0f}%")
            print(f"  {'p99 latency':<14} {corr['p99_before_ms']:>10.1f}ms "
                  f"{corr['p99_after_ms']:>10.1f}ms {corr['p99_delta_pct']:>9.0f}%")
            print()
            print(f"  confidence: \033[1m{corr['confidence'].upper()}\033[0m")
            print(f"  \033[1;31m{corr['verdict']}\033[0m")

            h2("sample errors")
            for msg in corr["sample_errors"][:3]:
                dim(f"  {msg}")

            # ---- 4. a control ------------------------------------------------
            # Same tool, a healthy service. A correlator that blames every
            # deploy is worthless, so prove it says "no" too.
            h1("4. Control — same tool on a healthy service")

            h2("correlate_deploy_with_errors(auth-gateway)")
            ctrl = unwrap(await session.call_tool("correlate_deploy_with_errors", {
                "service": "auth-gateway", "lookback_minutes": 360,
            }))
            print(f"  confidence: \033[1m{ctrl['confidence'].upper()}\033[0m")
            print(f"  \033[32m{ctrl['verdict']}\033[0m")

            # ---- 5. resources & prompts -------------------------------------
            h1("5. Resources & prompts")

            h2("read_resource(obs://service/checkout-api/runbook)")
            runbook = await session.read_resource("obs://service/checkout-api/runbook")  # type: ignore[arg-type]
            body = runbook.contents[0].text  # type: ignore[union-attr]
            for line in body.strip().splitlines()[:12]:
                dim(f"  {line}")
            dim("  …")

            h2("get_prompt(investigate_service, service=checkout-api)")
            prompt = await session.get_prompt("investigate_service", {
                "service": "checkout-api", "symptom": "5xx spike on /v1/checkout/session",
            })
            text = prompt.messages[0].content.text  # type: ignore[union-attr]
            for line in text.strip().splitlines()[:8]:
                dim(f"  {line}")
            dim("  …")

            # ---- 6. error handling ------------------------------------------
            h1("6. Error handling — bad input must fail loudly, not silently")

            h2("query_logs(service='does-not-exist')")
            bad = await session.call_tool("query_logs", {"service": "does-not-exist"})
            print(f"  isError = {bad.isError}")
            for block in bad.content:
                if block.type == "text":
                    print(f"  \033[33m{block.text.strip()}\033[0m")
            dim("  The tool returns an error the caller can act on — it names the")
            dim("  fix ('call list_services first') rather than just failing.")

            # ---- 7. the write tool -------------------------------------------
            h1("7. The one tool with a side effect")

            h2("open_incident(checkout-api, SEV2)")
            dim("  Annotated readOnlyHint=False. A client should confirm with a")
            dim("  human before calling this; we call it here to show the path.")
            inc = unwrap(await session.call_tool("open_incident", {
                "service": "checkout-api",
                "title": "checkout-api 5xx spike after v2.4.0 deploy",
                "severity": "SEV2",
            }))
            if isinstance(inc, dict) and "id" in inc:
                print(f"  filed \033[1m{inc['id']}\033[0m — {inc['severity']} "
                      f"{inc['status']} by {inc['opened_by']}")
            else:
                print(f"  \033[33m{inc}\033[0m")

            h1("Done — the story the data told")
            print("  checkout-api v2.4.0 (inline PSP risk scoring) shipped 3h ago.")
            print("  Error rate and p99 both jumped immediately after it landed, and")
            print("  the errors are pool exhaustion + upstream timeouts on the checkout path.")
            print("  auth-gateway, with no deploy in the window, is clean — so this is")
            print("  that change, not a fleet-wide problem.")
            print("  Recommendation: roll back v2.4.0.\n")

    return 0


async def show_metrics() -> None:
    """Read the server's own /metrics after the run.

    Deliberately a plain HTTP GET, not an MCP call: operational telemetry
    belongs on a normal endpoint your existing monitoring can already scrape,
    not behind a protocol only MCP clients speak.
    """
    import httpx

    base = MCP_URL.rsplit("/mcp", 1)[0]
    async with httpx.AsyncClient() as c:
        try:
            r = await c.get(f"{base}/metrics", timeout=5)
            m = r.json()
        except Exception as exc:
            dim(f"  (metrics unavailable: {exc})")
            return

    h1("Server metrics — what this run actually cost")
    print(f"  total calls: {m['total_calls']}   errors: {m['total_errors']}   "
          f"auth: {'on' if m['auth_required'] else 'off'}")
    print(f"\n  {'TOOL':<34} {'CALLS':>6} {'ERR':>4} {'MEAN':>9} {'P95':>9} {'MAX':>9}")
    for name, s in m["tools"].items():
        lat = s["latency_ms"]
        print(f"  {name:<34} {s['calls']:>6} {s['errors']:>4} "
              f"{lat['mean']:>7.1f}ms {lat['p95']:>7.1f}ms {lat['max']:>7.1f}ms")
    print()


def main() -> None:
    try:
        code = asyncio.run(run())
        asyncio.run(show_metrics())
    except Exception as exc:
        print(f"\n\033[31mclient failed: {type(exc).__name__}: {exc}\033[0m")
        print("Is the stack up?  ./run.sh   (or: uv run uvicorn obs.api:app --port 8081)")
        sys.exit(1)
    sys.exit(code)


if __name__ == "__main__":
    main()
