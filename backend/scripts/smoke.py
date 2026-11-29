#!/usr/bin/env python3
"""Live smoke test for the free self-hosted stack on a Docker-capable host.

Default (managed) mode starts the repo's docker-compose services in a FRESH,
run-specific compose project, checks them, and removes only what this run
created. It never touches an existing project:

  - before `up` it refuses (FAIL, nothing changed) if the project already has
    any containers, networks or volumes, if any volume is named "<project>_*",
    or if a host port the services publish is already in use;
  - cleanup runs whenever this run touched the project, also after a partial
    `up` failure, and removes only containers, networks and volumes labelled
    with that project. Since the project was empty before, that is exactly what
    this run created. Images are left in place.

Checks (over the real MCP protocol and service APIs):

  compose:<svc>     container running, healthy (if it has a healthcheck), an
                    app-level probe answers (redis PING, searxng /healthz,
                    mailpit /livez, ollama /api/version) and it stays up with no
                    restarts for 8s. An open published port alone is not
                    trusted: Docker's port forwarder accepts TCP even when the
                    app is down.
  searxng search    one web_search through the research MCP entry point. PASS
                    only with upstream hits; a response with 0 hits proves
                    reachability only and is BLOCKED, listing the engines
                    SearXNG could not reach.
  ollama inference  one generation with a model already on disk. Never pulls;
                    BLOCKED when the model isn't installed.
  deploy builder    the deploy MCP scaffolds a harmless MCP server with a
                    multi-line tool description; it is started and called.
                    PASS means a scaffold round trip: the tool echoes its input.

Exit status: 0 all PASS, 1 any FAIL, 2 no FAIL but something BLOCKED.

    cd backend && uv run python scripts/smoke.py           # fresh project, cleaned up (make smoke)
    uv run python scripts/smoke.py --keep                  # leave it running; prints the cleanup command
    uv run python scripts/smoke.py --model qwen2.5:0.5b    # require this local model

Check an existing stack read-only (no up/down/pull/rm; containers, volumes and
models are left exactly as they are):

    uv run python scripts/smoke.py --no-up --project <compose-project> [--model NAME]
"""

import argparse
import asyncio
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
PASS, FAIL, BLOCKED, SKIP = "PASS", "FAIL", "BLOCKED", "SKIP"
SERVICES = ["redis", "searxng", "mailpit", "ollama"]
CONTAINER_PORTS = {"redis": 6379, "searxng": 8080, "mailpit": 8025, "ollama": 11434}
COMPOSE_HOST_PORTS = {"redis": 6379, "searxng": 8888, "mailpit": 8025, "ollama": 11434}  # docker-compose.yaml
PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
DESCRIPTION = "Return a work order.\nInclude its scheduled date."
STABLE_SECONDS = 8   # a ready container must stay up, unrestarted, for this long

results: List[dict] = []


def record(check: str, status: str, evidence: str):
    results.append({"check": check, "status": status, "evidence": evidence})
    print(f"{status:7}  {check:18} {evidence}", flush=True)


# ------------------------------------------------------------------ docker ---

class DockerError(RuntimeError):
    pass


Runner = Callable[[List[str], int], subprocess.CompletedProcess]


class Docker:
    """Thin wrapper over the docker CLI; tests pass a fake runner."""

    def __init__(self, runner: Optional[Runner] = None):
        self._run = runner or self._subprocess

    @staticmethod
    def _subprocess(cmd: List[str], timeout: int) -> subprocess.CompletedProcess:
        return subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=timeout)

    def out(self, cmd: List[str], timeout: int = 120) -> str:
        r = self._run(cmd, timeout)
        if r.returncode != 0:
            lines = (r.stderr or r.stdout or "").strip().splitlines()
            raise DockerError(f"`{' '.join(cmd[:4])}` exited {r.returncode}: {(lines[-1] if lines else '')[:200]}")
        return r.stdout

    def available(self) -> bool:
        try:
            return self._run(["docker", "info"], 30).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def compose(self, project: str, *args: str, timeout: int = 900) -> str:
        return self.out(["docker", "compose", "-p", project, "--profile", "ollama", *args], timeout)

    def resources(self, project: str) -> Dict[str, Set[str]]:
        f = ["--filter", f"label={PROJECT_LABEL}={project}"]
        return {
            "containers": set(self.out(["docker", "ps", "-aq", *f]).split()),
            "networks": set(self.out(["docker", "network", "ls", "-q", *f]).split()),
            "volumes": set(self.out(["docker", "volume", "ls", "-q", *f]).split()),
        }

    def volumes_named(self, prefix: str) -> Set[str]:
        return {v for v in self.out(["docker", "volume", "ls", "-q"]).split() if v.startswith(prefix)}

    def container_for(self, project: str, service: str) -> Optional[str]:
        ids = self.out(["docker", "ps", "-aq", "--filter", f"label={PROJECT_LABEL}={project}",
                        "--filter", f"label={SERVICE_LABEL}={service}"]).split()
        return ids[0] if ids else None

    def inspect(self, cid: str) -> dict:
        return json.loads(self.out(["docker", "inspect", cid]))[0]

    def anonymous_volumes_of(self, cids: Set[str]) -> Set[str]:
        """Anonymous volumes (an image's VOLUME, created with the container) mounted
        by these containers. They carry no compose project label, and `compose
        down` without -v keeps them."""
        names = {m["Name"] for c in cids for m in self.inspect(c).get("Mounts", [])
                 if m.get("Type") == "volume" and m.get("Name")}
        anon = set()
        for name in names:
            labels = json.loads(self.out(["docker", "volume", "inspect", name]))[0].get("Labels") or {}
            if "com.docker.volume.anonymous" in labels:
                anon.add(name)
        return anon

    def logs_tail(self, cid: str) -> str:
        r = self._run(["docker", "logs", "--tail", "5", cid], 30)
        lines = [l for l in ((r.stdout or "") + (r.stderr or "")).splitlines() if l.strip()]
        return lines[-1] if lines else ""

    def remove(self, kind: str, ids: Set[str]):
        if ids:
            cmd = {"containers": ["docker", "rm", "-f"], "networks": ["docker", "network", "rm"],
                   "volumes": ["docker", "volume", "rm"]}[kind]
            self.out([*cmd, *sorted(ids)])


def new_project_name() -> str:
    return f"kortix-smoke-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"


class Refused(RuntimeError):
    """The run would have to manage resources it didn't create; nothing was changed."""


class ManagedProject:
    """Owns one compose project for a single run: refuses pre-existing resources,
    starts services, and removes only what it created."""

    def __init__(self, docker: Docker, project: str, services: List[str], keep: bool = False):
        self.docker, self.project, self.services, self.keep = docker, project, services, keep
        self.touched = False   # set just before the first mutating command

    def preflight(self):
        res = self.docker.resources(self.project)
        named = self.docker.volumes_named(f"{self.project}_")
        if any(res.values()) or named:
            counts = ", ".join(f"{len(v)} {k}" for k, v in res.items() if v)
            extra = f"; volumes named {self.project}_*: {', '.join(sorted(named))}" if named else ""
            raise Refused(f"project {self.project} already exists ({counts or 'no labelled resources'}{extra}); "
                          f"refusing to manage resources this run didn't create. Check it read-only with "
                          f"--no-up --project {self.project}, or omit --project for a fresh one")
        busy = [f"{s}:{COMPOSE_HOST_PORTS[s]}" for s in self.services if port_open(COMPOSE_HOST_PORTS[s])]
        if busy:
            raise Refused(f"host ports in use ({', '.join(busy)}), probably an existing stack; refusing to start "
                          f"another. Check it read-only with --no-up --project <its project>")

    def start(self):
        self.preflight()
        self.touched = True
        self.docker.compose(self.project, "up", "-d", *self.services)

    def cleanup(self) -> Tuple[str, str]:
        """Returns (status, evidence)."""
        if not self.touched:
            return SKIP, f"nothing created in {self.project}"
        cmd = f"docker compose -p {self.project} --profile ollama down -v"
        if self.keep:
            return SKIP, f"kept {self.project} (--keep); everything in it was created by this run. Remove with: {cmd}"
        # preflight() proved the project was empty, so everything labelled with
        # it now was created by this run. Nothing else is touched.
        created = self.docker.resources(self.project)
        # Anonymous volumes were created together with this run's containers;
        # collect them while the containers still exist.
        anon = self.docker.anonymous_volumes_of(created["containers"])
        note = ""
        try:
            self.docker.compose(self.project, "down", "--remove-orphans", timeout=300)
        except DockerError as e:
            note = f"; compose down failed ({e}), removed directly"
        left = self.docker.resources(self.project)
        for kind in ("containers", "networks", "volumes"):
            self.docker.remove(kind, left[kind] & created[kind])
        anon_left = anon & set(self.docker.out(["docker", "volume", "ls", "-q"]).split())
        self.docker.remove("volumes", anon_left)
        after = self.docker.resources(self.project)
        leaked = anon & set(self.docker.out(["docker", "volume", "ls", "-q"]).split())
        if any(after.values()) or leaked:
            return FAIL, f"left behind in {self.project}: {after}, anonymous volumes {sorted(leaked)}; remove with: {cmd}"
        counts = ", ".join(f"{len(v)} {k}" for k, v in created.items())
        return PASS, (f"removed only what this run created in {self.project} ({counts}, "
                      f"{len(anon)} anonymous volumes){note}; nothing left")


# ------------------------------------------------------------------ probes ---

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


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(fn, timeout: float, step: float = 1.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            last = fn()
            if last:
                return last
        except Exception:
            pass   # keep polling until the deadline
        time.sleep(step)
    return None


def probe(svc: str, port: int) -> bool:
    """Ask the service itself, not just the published port."""
    if svc == "redis":
        with socket.create_connection(("127.0.0.1", port), 3) as c:
            c.sendall(b"PING\r\n")
            return c.recv(16).startswith(b"+PONG")
    path = {"searxng": "/healthz", "mailpit": "/livez", "ollama": "/api/version"}[svc]
    with urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as r:  # noqa: S310
        return r.status == 200


def host_port(state: dict, svc: str) -> Optional[int]:
    binds = ((state.get("NetworkSettings") or {}).get("Ports") or {}).get(f"{CONTAINER_PORTS[svc]}/tcp") or []
    return int(binds[0]["HostPort"]) if binds else None


@contextmanager
def entry_point(script: str, env: Dict[str, str]):
    """Run one of the repo's MCP server entry points on a free local port."""
    port = free_port()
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


# ------------------------------------------------------------------ checks ---

def check_compose(docker: Docker, project: str, services: List[str]) -> Dict[str, int]:
    """Readiness of each service. Read-only (inspect, logs, probes). Returns host ports."""
    ports: Dict[str, int] = {}
    for svc in services:
        def ready():
            cid = docker.container_for(project, svc)
            st = docker.inspect(cid) if cid else None
            port = host_port(st, svc) if st else None
            health = (st["State"].get("Health") or {}).get("Status") if st else None
            if st and port and st["State"]["Status"] == "running" and health in (None, "healthy") and probe(svc, port):
                return st, port
            return None
        first = wait_for(ready, 90)
        if first:
            st0, port = first
            ports[svc] = port
            time.sleep(STABLE_SECONDS)   # catch crash loops that look fine on first contact
            st = docker.inspect(st0["Id"])
            try:
                still = probe(svc, port)
            except Exception:
                still = False
            if st["RestartCount"] == st0["RestartCount"] and st["State"]["Status"] == "running" and still:
                health = (st["State"].get("Health") or {}).get("Status")
                record(f"compose:{svc}", PASS, f"running, health={health or 'n/a'}, restarts={st['RestartCount']}, "
                                               f"app probe ok on :{port}, stable {STABLE_SECONDS}s")
                continue
        cid = docker.container_for(project, svc)
        if not cid:
            record(f"compose:{svc}", FAIL, f"no {svc} container in project {project}")
            continue
        st = docker.inspect(cid)
        if not host_port(st, svc):
            record(f"compose:{svc}", FAIL, f"container port {CONTAINER_PORTS[svc]} is not published to the host")
            continue
        record(f"compose:{svc}", FAIL, f"state={st['State']['Status']} restarts={st['RestartCount']} "
                                       f"health={(st['State'].get('Health') or {}).get('Status')}; "
                                       f"log: {docker.logs_tail(cid)[:150]}")
    return ports


def check_searxng(searxng_url: str, query: str):
    try:
        with entry_point("mcp_servers/research_tools.py", {"SEARXNG_URL": searxng_url}) as url:
            _, res = asyncio.run(mcp_call(url, "web_search", {"query": query, "max_results": 5}))
        out = result_json(res)
    except Exception as e:
        return record("searxng search", FAIL, f"research MCP web_search failed: {type(e).__name__}: {str(e)[:150]}")
    if "error" in out:
        return record("searxng search", FAIL, out["error"])
    n = len(out.get("results", []))
    if n:
        return record("searxng search", PASS, f"research MCP web_search: {n} hits, top: {out['results'][0].get('url')}")
    try:
        raw = http_json(f"{searxng_url}/search?{urlencode({'q': query, 'format': 'json'})}")
        down = "; ".join(f"{e[0]}: {e[1]}" for e in raw.get("unresponsive_engines", [])) or "none reported"
    except Exception as e:
        down = f"could not query SearXNG directly: {e}"
    record("searxng search", BLOCKED, f"SearXNG reachable (real response via research MCP) but 0 upstream hits; "
                                      f"reachability only. Unresponsive engines: {down}")


def pick_model(have: List[str], wanted: Optional[str]) -> Tuple[Optional[str], str]:
    """Choose an installed model. Returns (model or None, reason when None)."""
    local = ", ".join(have) or "none"
    if wanted:
        for name in have:
            if name == wanted or name.removesuffix(":latest") == wanted:
                return name, ""
        return None, f"model {wanted} is not on disk (local: {local})"
    chat = [m for m in have if "embed" not in m]
    if chat:
        return chat[0], ""
    return None, f"no chat model is on disk (local: {local})"


def check_ollama(ollama_url: str, wanted: Optional[str]):
    try:
        have = [m["name"] for m in http_json(f"{ollama_url}/api/tags", timeout=10).get("models", [])]
    except Exception as e:
        return record("ollama inference", FAIL, f"Ollama API unreachable at {ollama_url}: {e}")
    model, why = pick_model(have, wanted)
    if not model:
        return record("ollama inference", BLOCKED, f"Ollama {ollama_url} up, but {why}. This test never pulls; "
                                                   f"install it with `ollama pull {wanted or '<model>'}` on a host "
                                                   f"with access to registry.ollama.ai")
    t = time.time()
    try:
        out = http_json(f"{ollama_url}/api/generate", {"model": model, "prompt": "Reply with the single word: ok",
                                                       "stream": False, "options": {"num_predict": 8, "temperature": 0}},
                        timeout=600)
    except Exception as e:
        return record("ollama inference", FAIL, f"{model} generate failed: {e}")
    text = (out.get("response") or "").strip()
    record("ollama inference", PASS if text else FAIL,
           f"{model} replied {text[:40]!r} in {time.time() - t:.1f}s ({out.get('eval_count', '?')} tokens)")


def check_deploy_builder():
    spec = [{"name": "get_order", "description": DESCRIPTION, "params": {"order_id": "str"}}]
    gen_port = free_port()
    try:
        with entry_point("mcp_servers/deploy_tools.py", {}) as url:
            _, res = asyncio.run(mcp_call(url, "scaffold_mcp_server", {"name": "smoke-orders", "tools": spec, "port": gen_port}))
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
                if not wait_for(lambda: port_open(gen_port) or proc.poll() is not None, 30, 0.5) or proc.poll() is not None:
                    err = proc.communicate(timeout=5)[1].strip().splitlines()
                    return record("deploy builder", FAIL, f"generated server.py did not start: {(err or ['?'])[-1][:160]}")
                tools, res = asyncio.run(mcp_call(f"http://127.0.0.1:{gen_port}/mcp", "get_order", {"order_id": "WO-42"}))
            finally:
                proc.terminate()
                proc.wait(timeout=10)
        out = result_json(res)
        desc_ok = tools["get_order"].description == DESCRIPTION
        echo_ok = out.get("received") == {"order_id": "WO-42"}
        record("deploy builder", PASS if desc_ok and echo_ok else FAIL,
               f"generated server started; get_order called; multi-line description "
               f"{'preserved' if desc_ok else 'CHANGED'}; echoed {out.get('received')} (scaffold round trip only)")
    except Exception as e:
        record("deploy builder", FAIL, f"{type(e).__name__}: {str(e)[:180]}")


def run_checks(docker: Docker, project: str, services: List[str], args):
    ports = check_compose(docker, project, services)
    if "searxng" in services:
        check_searxng(f"http://127.0.0.1:{ports.get('searxng', COMPOSE_HOST_PORTS['searxng'])}", args.query)
    else:
        record("searxng search", SKIP, "searxng not in --services")
    if "ollama" in services:
        check_ollama(f"http://127.0.0.1:{ports.get('ollama', COMPOSE_HOST_PORTS['ollama'])}", args.model)
    else:
        record("ollama inference", SKIP, "ollama not in --services")
    check_deploy_builder()


# -------------------------------------------------------------------- main ---

def parse_args(argv: Optional[List[str]] = None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--project", help="compose project. Managed mode: must not exist yet (default: a fresh "
                                     "kortix-smoke-<time>-<id>). --no-up: the existing project to check")
    p.add_argument("--services", default=",".join(SERVICES), help="compose services to start and check")
    p.add_argument("--model", help="local Ollama model to use (default: first chat model on disk)")
    p.add_argument("--query", default="open source ai agents")
    p.add_argument("--keep", action="store_true", help="leave this run's project running afterwards")
    p.add_argument("--no-up", action="store_true", help="read-only check of an existing project (needs --project)")
    p.add_argument("--json", action="store_true", help="also print results as JSON")
    args = p.parse_args(argv)
    if args.no_up and not args.project:
        p.error("--no-up checks an existing stack read-only; pass its compose project with --project")
    if args.no_up and args.keep:
        p.error("--keep only applies to projects this run creates")
    args.services = [s for s in args.services.split(",") if s]
    unknown = sorted(set(args.services) - set(SERVICES))
    if unknown:
        p.error(f"unknown services {unknown}; choose from {SERVICES}")
    return args


def main(argv: Optional[List[str]] = None, docker: Optional[Docker] = None) -> int:
    results.clear()
    args = parse_args(argv)
    docker = docker or Docker()
    project = args.project or new_project_name()
    commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO, capture_output=True, text=True).stdout.strip()
    mode = "read-only (--no-up)" if args.no_up else "managed"
    print(f"kortix smoke: commit {commit or 'unknown'}, project {project}, {mode}\n", flush=True)

    if not docker.available():
        record("docker", BLOCKED, "Docker daemon not available on this host")
        return report(args)

    if args.no_up:
        try:
            if not any(docker.resources(project).values()):
                record("project", FAIL, f"compose project {project} has no containers, networks or volumes")
                return report(args)
            run_checks(docker, project, args.services, args)
        except DockerError as e:
            record("docker", FAIL, str(e))
        return report(args)

    managed = ManagedProject(docker, project, args.services, keep=args.keep)
    try:
        managed.start()
        run_checks(docker, project, args.services, args)
    except Refused as e:
        record("project", FAIL, str(e))
    except DockerError as e:
        record("compose up" if not results else "docker", FAIL, str(e))
    finally:
        # Runs on success, failure, partial `up` and Ctrl-C alike, but only if
        # this run touched the project (a refused run created nothing).
        if managed.touched:
            try:
                status, evidence = managed.cleanup()
            except DockerError as e:
                status, evidence = FAIL, f"cleanup failed: {e}; remove with: docker compose -p {project} --profile ollama down -v"
            record("cleanup", status, evidence)
    return report(args)


def report(args) -> int:
    counts = {s: sum(r["status"] == s for r in results) for s in (PASS, FAIL, BLOCKED, SKIP)}
    print(f"\n{counts[PASS]} passed, {counts[FAIL]} failed, {counts[BLOCKED]} blocked, {counts[SKIP]} skipped", flush=True)
    if args.json:
        print(json.dumps(results, indent=2))
    return 1 if counts[FAIL] else (2 if counts[BLOCKED] else 0)


if __name__ == "__main__":
    sys.exit(main())
