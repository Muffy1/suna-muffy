#!/usr/bin/env python3
"""Health check and stress test for a Kortix backend deployment.

Verifies every service the backend depends on, through the same code paths
the agent uses (model registry + LiteLLM, the SearXNG/scraper module, the
email service, Redis, Supabase, the sandbox client).

Usage (from backend/):
    uv run python scripts/doctor.py                  # check everything
    uv run python scripts/doctor.py --api-url http://localhost:8000
    uv run python scripts/doctor.py --json           # machine-readable
    uv run python scripts/doctor.py --stress 50 --concurrency 10 --target search
    make doctor / make stress

Exit status is 1 if any check FAILs (WARN/SKIP do not fail).
"""

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Awaitable, Callable, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("LITELLM_LOG", "ERROR")

PASS, WARN, FAIL, SKIP = "PASS", "WARN", "FAIL", "SKIP"


@dataclass
class Result:
    name: str
    status: str
    detail: str
    ms: float = 0.0


async def timed(name: str, fn: Callable[[], Awaitable[tuple]]) -> Result:
    start = time.perf_counter()
    try:
        status, detail = await fn()
    except Exception as e:  # a crashed check is a failed check
        status, detail = FAIL, f"{type(e).__name__}: {str(e)[:200]}"
    return Result(name, status, detail, round((time.perf_counter() - start) * 1000, 1))


# ---------------------------------------------------------------- checks ----

def make_checks(config, args) -> List[tuple]:
    import httpx

    async def check_config():
        missing = [k for k in ("SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_JWT_SECRET")
                   if not getattr(config, k, None)]
        if not (os.getenv("MCP_CREDENTIAL_ENCRYPTION_KEY") or os.getenv("ENCRYPTION_KEY")):
            missing.append("MCP_CREDENTIAL_ENCRYPTION_KEY")
        if missing:
            return FAIL, "missing required settings: " + ", ".join(missing)
        return PASS, f"ENV_MODE={config.ENV_MODE.value}, MAIN_LLM={config.MAIN_LLM}"

    async def check_supabase():
        url = config.SUPABASE_URL.rstrip("/")
        async with httpx.AsyncClient(timeout=10) as c:
            auth = await c.get(f"{url}/auth/v1/health", headers={"apikey": config.SUPABASE_ANON_KEY})
            rest = await c.get(f"{url}/rest/v1/", headers={"apikey": config.SUPABASE_ANON_KEY})
        if auth.status_code == 200 and rest.status_code < 500:
            return PASS, f"auth {auth.status_code}, rest {rest.status_code}"
        return FAIL, f"auth {auth.status_code}, rest {rest.status_code} at {url}"

    async def check_redis():
        import redis.asyncio as aioredis
        host = os.getenv("REDIS_HOST", "localhost")
        port = int(os.getenv("REDIS_PORT", "6379"))
        ssl = os.getenv("REDIS_SSL", "false").lower() in ("1", "true", "yes")
        r = aioredis.Redis(host=host, port=port, password=os.getenv("REDIS_PASSWORD") or None,
                           ssl=ssl, socket_connect_timeout=5)
        try:
            await r.ping()
            key = "kortix:doctor:probe"
            await r.set(key, "1", ex=10)
            ok = await r.get(key)
            info = await r.info("server")
        finally:
            await r.aclose()
        return (PASS if ok else FAIL), f"{host}:{port} redis {info.get('redis_version')}, set/get ok"

    async def check_llm_server():
        if config.MAIN_LLM != "ollama":
            return SKIP, f"MAIN_LLM={config.MAIN_LLM} (hosted provider; covered by the LLM call check)"
        from core.ai_models import model_manager
        base = (os.getenv("OLLAMA_API_BASE") or config.OLLAMA_API_BASE).rstrip("/")
        model = model_manager.get_litellm_params(model_manager.resolve_model_id("kortix/basic"), messages=[])["model"]
        wanted = model.split("/", 1)[1]
        async with httpx.AsyncClient(timeout=10) as c:
            tags = (await c.get(f"{base}/api/tags")).json()
        have = [m["name"] for m in tags.get("models", [])]
        names = {n for n in have} | {n.removesuffix(":latest") for n in have}
        if wanted not in names:
            return FAIL, f"Ollama at {base} is up but {wanted} is not pulled (run: ollama pull {wanted}); has: {have[:6]}"
        return PASS, f"Ollama at {base}, {wanted} pulled ({len(have)} models)"

    async def check_llm_call():
        from core.services.llm import make_llm_api_call, setup_api_keys
        setup_api_keys()
        resp = await make_llm_api_call(
            messages=[{"role": "user", "content": "Reply with the single word: ok"}],
            model_name="kortix/basic", stream=False, max_tokens=10, temperature=0)
        text = (resp["choices"][0]["message"].get("content") or "").strip()
        return (PASS if text else WARN), f"kortix/basic replied {text[:40]!r}"

    async def check_tool_calling():
        from core.services.llm import make_llm_api_call
        tool = {"type": "function", "function": {
            "name": "get_weather", "description": "Get the weather for a city",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}
        try:
            resp = await make_llm_api_call(
                messages=[{"role": "user", "content": "What's the weather in Paris? Use the tool."}],
                model_name="kortix/basic", stream=False, max_tokens=200, temperature=0, tools=[tool])
        except Exception as e:
            if config.MAIN_LLM == "ollama" and "Expecting value" in str(e):
                # LiteLLM only sends native tools when the model's Ollama template
                # mentions tools; otherwise it falls back to a JSON prompt mode
                return FAIL, ("model has no native tool support in Ollama (LiteLLM fell back to JSON mode); "
                              "use a tool-capable model such as qwen2.5, llama3.1 or mistral-nemo")
            raise
        calls = resp["choices"][0]["message"].get("tool_calls") or []
        if calls and calls[0]["function"]["name"] == "get_weather":
            return PASS, f"model called get_weather({calls[0]['function']['arguments']})"
        return WARN, "model answered without calling the tool; agents need a tool-capable model"

    async def check_embeddings():
        provider = (config.MEMORY_EMBEDDING_PROVIDER or "openai").lower()
        if provider == "openai" and not config.OPENAI_API_KEY:
            return SKIP, "MEMORY_EMBEDDING_PROVIDER=openai without OPENAI_API_KEY (memory/thread search off)"
        from core.memory.embedding_service import EmbeddingService
        v = await EmbeddingService().embed_text("health check")
        return (PASS if len(v) == 1536 else FAIL), f"{provider} embedding, {len(v)} dims stored"

    async def check_search():
        if config.TAVILY_API_KEY:
            return PASS, "Tavily key configured (paid)"
        if not config.SEARXNG_URL:
            return FAIL, "no search backend: set SEARXNG_URL (free) or TAVILY_API_KEY"
        from core.tools.free_web import searxng_search
        out = await searxng_search(config.SEARXNG_URL, args.query, 5, include_images=False)
        n = len(out["results"])
        if n == 0:
            return WARN, f"SearXNG at {config.SEARXNG_URL} answered but returned 0 results (engines blocked?)"
        return PASS, f"SearXNG returned {n} results for {args.query!r}"

    async def check_scrape():
        from core.tools.free_web import firecrawl_configured, local_scrape
        if firecrawl_configured(config.FIRECRAWL_API_KEY, config.FIRECRAWL_URL):
            return PASS, f"Firecrawl configured ({config.FIRECRAWL_URL})"
        out = await local_scrape(args.scrape_url)
        md = out["data"]["markdown"]
        return (PASS if md else WARN), f"built-in scraper read {args.scrape_url} ({len(md)} chars)"

    async def check_scraper_guard():
        from core.tools.free_web import UnsafeURLError, assert_public_url
        blocked = []
        for url in ("http://169.254.169.254/latest/meta-data/", "http://127.0.0.1:6379/", "http://10.0.0.1/"):
            try:
                await assert_public_url(url)
            except UnsafeURLError:
                blocked.append(url)
        return (PASS if len(blocked) == 3 else FAIL), f"internal targets refused: {len(blocked)}/3"

    async def check_email():
        from core.services.email import EmailService
        svc = EmailService()
        if svc.backend is None:
            return WARN, "email off: set SMTP_HOST (free) or MAILTRAP_API_TOKEN; login codes can't be sent"
        if svc.backend == "mailtrap":
            return PASS, "Mailtrap token configured (paid)"
        import smtplib, ssl as _ssl

        def probe():
            cls = smtplib.SMTP_SSL if svc.smtp_security == "ssl" else smtplib.SMTP
            with cls(svc.smtp_host, svc.smtp_port, timeout=10) as s:
                s.ehlo()
                if svc.smtp_security == "starttls":
                    s.starttls(context=_ssl.create_default_context())
                if svc.smtp_username:
                    s.login(svc.smtp_username, svc.smtp_password or "")
            if args.send_test_to:
                return svc.send_welcome_email(args.send_test_to, "Doctor")
            return True
        ok = await asyncio.get_running_loop().run_in_executor(None, probe)
        sent = f", test email sent to {args.send_test_to}" if args.send_test_to else ""
        return (PASS if ok else FAIL), f"SMTP {svc.smtp_host}:{svc.smtp_port} ({svc.smtp_security}) accepted connection{sent}"

    async def check_sandbox():
        from core.sandbox.sandbox import daytona
        if not daytona.configured:
            return WARN, "no sandbox (DAYTONA_API_KEY unset): code/files/browser tools are off"
        listing = await daytona.list()
        items = getattr(listing, "items", listing)
        return PASS, f"Daytona reachable, {len(list(items))} sandboxes"

    async def check_mcp():
        if not args.mcp_url:
            return SKIP, "pass --mcp-url http://host:port/mcp to check an MCP server"
        from core.mcp_module.mcp_service import MCPService
        kind = "sse" if args.mcp_url.rstrip("/").endswith("/sse") else "http"
        found = await MCPService().discover_custom_tools(kind, {"url": args.mcp_url})
        names = [t["name"] if isinstance(t, dict) else getattr(t, "name", str(t)) for t in (found.tools or [])]
        if not names:
            return FAIL, f"connected to {args.mcp_url} but it exposes no tools"
        return PASS, f"{kind} MCP server exposes {len(names)} tools: {', '.join(names[:8])}"

    async def check_api():
        if not args.api_url:
            return SKIP, "pass --api-url http://localhost:8000 to check the running API"
        base = args.api_url.rstrip("/")
        async with httpx.AsyncClient(timeout=10) as c:
            h = await c.get(f"{base}/v1/health")
            r = await c.get(f"{base}/v1/debug/redis")
        status = PASS if h.status_code == 200 and r.status_code == 200 else FAIL
        return status, f"/v1/health {h.status_code} {h.json().get('status')}, /v1/debug/redis {r.status_code} {r.json().get('status')}"

    return [
        ("config", check_config), ("supabase", check_supabase), ("redis", check_redis),
        ("llm server", check_llm_server), ("llm call", check_llm_call), ("tool calling", check_tool_calling),
        ("embeddings", check_embeddings), ("web search", check_search), ("scraper", check_scrape),
        ("scraper guard", check_scraper_guard), ("email", check_email), ("sandbox", check_sandbox),
        ("mcp", check_mcp), ("api", check_api),
    ]


# ---------------------------------------------------------------- stress ----

async def stress(config, args) -> dict:
    from core.tools.free_web import searxng_search, local_scrape
    import httpx

    async def one_llm():
        from core.services.llm import make_llm_api_call
        await make_llm_api_call(messages=[{"role": "user", "content": "Say ok"}],
                                model_name="kortix/basic", stream=False, max_tokens=5, temperature=0)

    async def one_search():
        await searxng_search(config.SEARXNG_URL, args.query, 5, include_images=False)

    async def one_scrape():
        await local_scrape(args.scrape_url)

    # One pooled client, like a real load generator; a new client per request
    # measures connection setup in this script rather than the API (~8x slower).
    api_client = httpx.AsyncClient(timeout=10, limits=httpx.Limits(max_connections=args.concurrency))

    async def one_api():
        r = await api_client.get(args.api_url.rstrip("/") + "/v1/health")
        r.raise_for_status()

    fn = {"llm": one_llm, "search": one_search, "scrape": one_scrape, "api": one_api}[args.target]
    if args.target == "api" and not args.api_url:
        raise SystemExit("--target api needs --api-url")
    from core.services.llm import setup_api_keys
    setup_api_keys()

    sem = asyncio.Semaphore(args.concurrency)
    latencies: List[float] = []
    errors: List[str] = []

    async def run():
        async with sem:
            start = time.perf_counter()
            try:
                await fn()
                latencies.append((time.perf_counter() - start) * 1000)
            except Exception as e:
                errors.append(f"{type(e).__name__}: {str(e)[:120]}")

    wall = time.perf_counter()
    await asyncio.gather(*[run() for _ in range(args.stress)])
    wall = time.perf_counter() - wall
    await api_client.aclose()
    lat = sorted(latencies)

    def pct(p):
        return round(lat[min(len(lat) - 1, int(p / 100 * len(lat)))], 1) if lat else None

    return {
        "target": args.target, "requests": args.stress, "concurrency": args.concurrency,
        "ok": len(lat), "errors": len(errors), "error_rate": round(len(errors) / args.stress, 3),
        "throughput_rps": round(len(lat) / wall, 2) if wall else None,
        "p50_ms": pct(50), "p95_ms": pct(95), "max_ms": round(lat[-1], 1) if lat else None,
        "mean_ms": round(statistics.mean(lat), 1) if lat else None,
        "sample_errors": sorted(set(errors))[:5],
    }


# ------------------------------------------------------------------ main ----

def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--api-url", help="base URL of a running backend, e.g. http://localhost:8000")
    p.add_argument("--json", action="store_true", help="print results as JSON")
    p.add_argument("--only", help="comma-separated check names to run")
    p.add_argument("--query", default="open source ai agents", help="search query for the search checks")
    p.add_argument("--scrape-url", default="https://example.com/", help="public URL for the scraper check")
    p.add_argument("--send-test-to", help="also send a real test email to this address")
    p.add_argument("--mcp-url", help="MCP server URL to verify, e.g. http://localhost:8765/mcp")
    p.add_argument("--stress", type=int, metavar="N", help="run N requests against --target instead of checks")
    p.add_argument("--concurrency", type=int, default=10)
    p.add_argument("--target", choices=["llm", "search", "scrape", "api"], default="search")
    args = p.parse_args()

    from core.utils.config import config

    if args.stress:
        report = asyncio.run(stress(config, args))
        print(json.dumps(report, indent=2))
        return 1 if report["error_rate"] > 0.05 else 0

    checks = make_checks(config, args)
    if args.only:
        wanted = {n.strip() for n in args.only.split(",")}
        checks = [c for c in checks if c[0] in wanted]

    async def run_all():
        return [await timed(name, fn) for name, fn in checks]

    results = asyncio.run(run_all())
    if args.json:
        print(json.dumps([asdict(r) for r in results], indent=2))
    else:
        icon = {PASS: "✔", WARN: "!", FAIL: "✘", SKIP: "-"}
        for r in results:
            print(f"{icon[r.status]} {r.status:4}  {r.name:14} {r.ms:8.1f} ms  {r.detail}")
        counts = {s: sum(r.status == s for r in results) for s in (PASS, WARN, FAIL, SKIP)}
        print(f"\n{counts[PASS]} passed, {counts[WARN]} warnings, {counts[FAIL]} failed, {counts[SKIP]} skipped")
    return 1 if any(r.status == FAIL for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
