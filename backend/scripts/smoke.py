#!/usr/bin/env python3
"""Live smoke test for the free self-hosted stack on a Docker-capable host.

Starts the repo's docker-compose services as an isolated project, waits for
them to be ready, runs the research and deploy MCP servers from their normal
entry points, and checks over the real MCP protocol:

  compose:<svc>     container running, not restarting, healthy (if it has a
                    healthcheck) and its published port accepts connections
  searxng search    one web_search through the research MCP against the real
                    SearXNG. PASS only with upstream hits; a response with 0
                    hits proves reachability only and is BLOCKED, with the
                    engines SearXNG could not reach
  ollama inference  one real generation with a model already on disk (never
                    pulls). BLOCKED when no local model exists
  deploy builder    deploy MCP scaffolds a harmless MCP server (multi-line
                    tool description), which is started and called. PASS
                    means a scaffold round trip: the tool echoes its input

Exit status: 0 all PASS, 1 any FAIL, 2 no FAIL but something BLOCKED.

    cd backend && uv run python scripts/smoke.py              # make smoke
    uv run python scripts/smoke.py --keep                     # leave containers up
    uv run python scripts/smoke.py --model qwen2.5:0.5b       # pick a local model
    uv run python scripts/smoke.py --json
"""

import argparse
import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
PASS, FAIL, BLOCKED, SKIP = "PASS", "FAIL", "BLOCKED", "SKIP"
SERVICES = ["redis", "searxng", "mailpit", "ollama"]
PORTS = {"redis": 6379, "searxng": 8888, "mailpit": 8025, "ollama": 11434}
DESCRIPTION = "Return a work order.\nInclude its scheduled date."
STABLE_SECONDS = 8   # a ready container must stay up, unrestarted, for this long

results: List[dict] = []


def record(check: str, status: str, evidence: str):
    results.append({"check": check, "status": status, "evidence": evidence})
    print(f"{status:7}  {check:18} {evidence}", flush=True)


def compose(args: List[str], project: str, check: bool = True, timeout: int = 900) -> subprocess.CompletedProcess:
    cmd = ["docker", "compose", "-p", project, "--profile", "ollama", *args]
    return subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=timeout, check=check)


def http_json(url: str, data: Optional[dict] = None, timeout: float = 30) -> dict:
    req = Request(url, data=json.dumps(data).encode() if data is not None else None,
                  headers={"Content-Type": "application/json"})
    with urlopen(req, timeout=timeout) as r:  # noqa: S310 (local URLs only)
        return json.loads(r.read())


def port_open(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), 2).close()
        return True
    except OSError:
        return False


def wait_for(fn, timeout: float, step: float = 1.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = fn()
            if last:
                return last
        except Exception as e:  # keep polling until the deadline
            last = e
        time.sleep(step)
    return None


@contextmanager
def entry_point(script: str, port: int, env: Dict[str, str]):
    """Run one of the repo's MCP server entry points as a subprocess."""
    proc = subprocess.Popen([sys.executable, str(BACKEND / script)], cwd=BACKEND,
                            env={**os.environ, "MCP_HOST": "127.0.0.1", "MCP_PORT": str(port), **env},
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        if not wait_for(lambda: port_open(port), 30, 0.5):
            proc.terminate()
            raise RuntimeError(f"{script} did not listen on :{port}: {proc.communicate(timeout=5)[1][-300:]}")
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


async def mcp_call(url: str, tool: str, args: dict):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    async with streamablehttp_client(url) as (read, write, _):
        async with ClientSession(read, write) as s:
            await s.initialize()
            tools = {t.name: t for t in (await s.list_tools()).tools}
            res = await s.call_tool(tool, args) if tool else None
            return tools, res


def result_json(res) -> dict:
    text = res.content[0].text if res and res.content else "{}"
    if getattr(res, "isError", False):
        raise RuntimeError(f"tool returned an error: {text[:200]}")
    return json.loads(text)


def probe(svc: str) -> bool:
    """Ask the service itself. Docker's port forwarder accepts TCP on a published
    port even when the app inside is down, so an open port proves nothing."""
    port = PORTS[svc]
    if svc == "redis":
        with socket.create_connection(("127.0.0.1", port), 3) as c:
            c.sendall(b"PING\r\n")
            return c.recv(16).startswith(b"+PONG")
    path = {"searxng": "/healthz", "mailpit": "/livez", "ollama": "/api/version"}[svc]
    with urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as r:  # noqa: S310
        return r.status == 200


# ------------------------------------------------------------------ checks ---

def _inspect(project: str, svc: str) -> Optional[dict]:
    cid = compose(["ps", "-aq", svc], project, check=False).stdout.strip()
    if not cid:
        return None
    return json.loads(subprocess.run(["docker", "inspect", cid], capture_output=True, text=True).stdout)[0]


def check_compose(project: str, services: List[str]):
    for svc in services:
        def ready():
            st = _inspect(project, svc)
            if not st:
                return None
            health = (st["State"].get("Health") or {}).get("Status")
            if st["State"]["Status"] == "running" and health in (None, "healthy") and probe(svc):
                return st
            return None
        first = wait_for(ready, 90)
        if first:
            time.sleep(STABLE_SECONDS)   # catch crash loops that look fine on first contact
            st = _inspect(project, svc)
            try:
                still = probe(svc)
            except Exception:
                still = False
            if st and st["RestartCount"] == first["RestartCount"] and st["State"]["Status"] == "running" and still:
                health = (st["State"].get("Health") or {}).get("Status")
                record(f"compose:{svc}", PASS, f"running, health={health or 'n/a'}, restarts={st['RestartCount']}, "
                                               f"app probe ok, stable {STABLE_SECONDS}s")
                continue
        st = _inspect(project, svc)
        if not st:
            record(f"compose:{svc}", FAIL, "container not created")
            continue
        logs = subprocess.run(["docker", "logs", "--tail", "5", st["Id"]], capture_output=True, text=True)
        lines = [l for l in (logs.stdout + logs.stderr).strip().splitlines() if l.strip()]
        record(f"compose:{svc}", FAIL, f"state={st['State']['Status']} restarts={st['RestartCount']} "
                                       f"health={(st['State'].get('Health') or {}).get('Status')}; "
                                       f"log: {(lines[-1] if lines else '')[:150]}")


def check_searxng(searxng_url: str, query: str):
    try:
        with entry_point("mcp_servers/research_tools.py", 18766, {"SEARXNG_URL": searxng_url}) as url:
            tools, res = asyncio.run(mcp_call(url, "web_search", {"query": query, "max_results": 5}))
        out = result_json(res)
    except Exception as e:
        return record("searxng search", FAIL, f"research MCP web_search failed: {type(e).__name__}: {str(e)[:150]}")
    if "error" in out:
        return record("searxng search", FAIL, out["error"])
    n = len(out.get("results", []))
    if n:
        top = out["results"][0]
        return record("searxng search", PASS, f"research MCP web_search: {n} hits, top: {top.get('url')}")
    # SearXNG answered but returned nothing: find out which engines it could not reach
    try:
        raw = http_json(f"{searxng_url}/search?{urlencode({'q': query, 'format': 'json'})}")
        down = "; ".join(f"{e[0]}: {e[1]}" for e in raw.get("unresponsive_engines", [])) or "none reported"
    except Exception as e:
        down = f"could not query SearXNG directly: {e}"
    record("searxng search", BLOCKED, f"SearXNG reachable (real response via research MCP) but 0 upstream hits; "
                                      f"reachability only. Unresponsive engines: {down}")


def check_ollama(ollama_url: str, wanted: Optional[str]):
    try:
        have = [m["name"] for m in http_json(f"{ollama_url}/api/tags", timeout=10).get("models", [])]
    except Exception as e:
        return record("ollama inference", FAIL, f"Ollama API unreachable at {ollama_url}: {e}")
    chat = [m for m in have if "embed" not in m]
    model = wanted if wanted in have else (None if wanted else (chat[0] if chat else None))
    if not model:
        need = f"model {wanted} is" if wanted else "no chat model is"
        return record("ollama inference", BLOCKED, f"Ollama {ollama_url} up, but {need} on disk (local: {have or 'none'}). "
                                                   f"This test never pulls; pulling needs registry.ollama.ai")
    t = time.time()
    try:
        out = http_json(f"{ollama_url}/api/generate", {"model": model, "prompt": "Reply with the single word: ok",
                                                       "stream": False, "options": {"num_predict": 8, "temperature": 0}},
                        timeout=600)
    except Exception as e:
        return record("ollama inference", FAIL, f"{model} generate failed: {e}")
    text = (out.get("response") or "").strip()
    status = PASS if text else FAIL
    record("ollama inference", status, f"{model} replied {text[:40]!r} in {time.time() - t:.1f}s "
                                       f"({out.get('eval_count', '?')} tokens)")


def check_deploy_builder():
    spec = [{"name": "get_order", "description": DESCRIPTION, "params": {"order_id": "str"}}]
    try:
        with entry_point("mcp_servers/deploy_tools.py", 18767, {}) as url:
            _, res = asyncio.run(mcp_call(url, "scaffold_mcp_server", {"name": "smoke-orders", "tools": spec, "port": 18899}))
        files = result_json(res)
        if "error" in files:
            return record("deploy builder", FAIL, f"scaffold refused: {files['error']}")
        with tempfile.TemporaryDirectory(prefix="kortix-smoke-") as work:
            for name, content in files.items():
                Path(work, name).write_text(content)
            proc = subprocess.Popen([sys.executable, str(Path(work, "server.py"))],
                                    env={**os.environ, "MCP_HOST": "127.0.0.1"},
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            try:
                if not wait_for(lambda: port_open(18899) or proc.poll() is not None, 30, 0.5) or proc.poll() is not None:
                    err = proc.communicate(timeout=5)[1].strip().splitlines()
                    return record("deploy builder", FAIL, f"generated server.py did not start: {(err or ['?'])[-1][:160]}")
                tools, res = asyncio.run(mcp_call("http://127.0.0.1:18899/mcp", "get_order", {"order_id": "WO-42"}))
            finally:
                proc.terminate()
                proc.wait(timeout=10)
        out = result_json(res)
        desc_ok = tools["get_order"].description == DESCRIPTION
        echo_ok = out.get("received") == {"order_id": "WO-42"}
        status = PASS if desc_ok and echo_ok else FAIL
        record("deploy builder", status, f"generated server started; get_order called; multi-line description "
                                         f"{'preserved' if desc_ok else 'CHANGED'}; echoed {out.get('received')} "
                                         f"(scaffold round trip only)")
    except Exception as e:
        record("deploy builder", FAIL, f"{type(e).__name__}: {str(e)[:180]}")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--project", default="kortix-smoke", help="isolated compose project name")
    p.add_argument("--services", default=",".join(SERVICES), help="compose services to start and check")
    p.add_argument("--model", help="local Ollama model to use (default: first chat model on disk)")
    p.add_argument("--query", default="open source ai agents")
    p.add_argument("--keep", action="store_true", help="leave the containers running afterwards")
    p.add_argument("--no-up", action="store_true", help="use already-running services; don't start or stop them")
    p.add_argument("--json", action="store_true", help="also print results as JSON")
    args = p.parse_args()
    services = [s for s in args.services.split(",") if s]

    commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO, capture_output=True, text=True).stdout.strip()
    print(f"kortix smoke: commit {commit or 'unknown'}, compose project {args.project}\n", flush=True)

    started = False
    try:
        if not args.no_up:
            try:
                subprocess.run(["docker", "info"], capture_output=True, check=True, timeout=30)
            except Exception:
                record("docker", BLOCKED, "Docker daemon not available on this host")
                return report(args)
            try:
                compose(["up", "-d", *services], args.project)
                started = True
            except subprocess.CalledProcessError as e:
                record("compose up", FAIL, (e.stderr or e.stdout).strip().splitlines()[-1][:200])
        check_compose(args.project, services)
        selected = set(services) if not args.no_up else set(SERVICES)
        if "searxng" in selected:
            check_searxng(f"http://127.0.0.1:{PORTS['searxng']}", args.query)
        else:
            record("searxng search", SKIP, "searxng not in --services")
        if "ollama" in selected:
            check_ollama(f"http://127.0.0.1:{PORTS['ollama']}", args.model)
        else:
            record("ollama inference", SKIP, "ollama not in --services")
        check_deploy_builder()
    finally:
        if started and not args.keep:
            compose(["down", "-v"], args.project, check=False)
    return report(args)


def report(args) -> int:
    counts = {s: sum(r["status"] == s for r in results) for s in (PASS, FAIL, BLOCKED, SKIP)}
    print(f"\n{counts[PASS]} passed, {counts[FAIL]} failed, {counts[BLOCKED]} blocked, {counts[SKIP]} skipped", flush=True)
    if args.json:
        print(json.dumps(results, indent=2))
    return 1 if counts[FAIL] else (2 if counts[BLOCKED] else 0)


if __name__ == "__main__":
    sys.exit(main())
