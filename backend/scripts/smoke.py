#!/usr/bin/env python3
"""Live smoke test for the free self-hosted stack on a Docker-capable host.

Default (managed) mode starts the repo's docker-compose services in a FRESH,
run-specific compose project, checks them, and removes only what this run
created. Ownership fails closed:

  - the run first takes an exclusive claim on the project name (a docker
    network named kortix-smoke-claim-<project>; creating it is atomic on the
    daemon), so two runs given the same --project cannot both manage it;
  - before `up` it refuses (FAIL, nothing changed) if the project already has
    any containers, networks or volumes, if any volume is named "<project>_*",
    or if a host port the services publish is already in use;
  - right after `up` (also a partial one) it records exactly what exists. Cleanup
    removes those IDs only, plus anonymous volumes created after the claim and
    used by no other container. If anything else appeared in the project, the
    claim was lost, or an anonymous volume predates the claim or is shared,
    cleanup removes NOTHING, reports FAIL and prints what to inspect.

Checks (over the real MCP protocol and service APIs):

  compose:<svc>     the project's container is running, healthy (if it has a
                    healthcheck), answers an app-level probe on its published
                    port (redis PING, searxng /healthz, mailpit /livez, ollama
                    /api/version), and is the same container, unrestarted and
                    still answering after 8s. Only such a verified port is used
                    by later checks; nothing falls back to default ports.
  searxng search    one web_search through the research MCP entry point, graded
                    in stages: reachable -> valid response -> usable hits. PASS
                    needs a hit with an absolute public http(s) URL. A valid
                    response with 0 hits is BLOCKED (reachability only).
  ollama inference  one generation with a LOCAL model already on disk (cloud
                    models never count; nothing is pulled), graded: reachable ->
                    completed generation (done, tokens > 0) -> served locally
                    (/api/ps shows it loaded) -> instruction followed (replies
                    "ok"). PASS needs every stage.
  deploy builder    the deploy MCP scaffolds a harmless MCP server with a
                    multi-line tool description; it is started and called.
                    PASS means a scaffold round trip: the tool echoes its input.

Exit status: 0 all PASS, 1 any FAIL, 2 no FAIL but something BLOCKED.
--json prints one JSON document to stdout ({"exit_status", "summary",
"results": [{check, status, evidence}], ...}); the human report goes to stderr.

    cd backend && uv run python scripts/smoke.py           # fresh project, cleaned up (make smoke)
    uv run python scripts/smoke.py --keep                  # leave it running; prints the cleanup command
    uv run python scripts/smoke.py --model qwen2.5:0.5b    # require this local model
    uv run python scripts/smoke.py --json > smoke.json     # machine-readable

Check an existing stack read-only (no claim, up, down, pull or rm; containers,
volumes and models are left exactly as they are):

    uv run python scripts/smoke.py --no-up --project <compose-project> [--model NAME]
"""

import argparse
import asyncio
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlencode, urlparse
from urllib.error import HTTPError
from urllib.request import Request, urlopen

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
PASS, FAIL, BLOCKED, SKIP = "PASS", "FAIL", "BLOCKED", "SKIP"
SERVICES = ["redis", "searxng", "mailpit", "ollama"]
CONTAINER_PORTS = {"redis": 6379, "searxng": 8080, "mailpit": 8025, "ollama": 11434}
COMPOSE_HOST_PORTS = {"redis": 6379, "searxng": 8888, "mailpit": 8025, "ollama": 11434}  # docker-compose.yaml
PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
ANON_LABEL = "com.docker.volume.anonymous"
CLAIM_LABEL = "io.kortix.smoke.claim"
DESCRIPTION = "Return a work order.\nInclude its scheduled date."
STABLE_SECONDS = 8   # a ready container must stay up, unrestarted, for this long
# A bounded, non-thinking request. Observed on a workstation with gemma4:12b:
# num_predict 8 was used up with an empty answer; this request returned exactly
# "OK" (done=true, eval_count=2).
PROMPT = "Reply with exactly the word OK."
NUM_PREDICT = 32

results: List[dict] = []
_json_mode = False   # --json: stdout carries the JSON document, the human report goes to stderr


def _human():
    # Resolved at write time, not cached: sys.stdout/stderr may be replaced
    # (e.g. by a caller or a test harness) between runs.
    return sys.stderr if _json_mode else sys.stdout


def record(check: str, status: str, evidence: str):
    results.append({"check": check, "status": status, "evidence": evidence})
    print(f"{status:7}  {check:18} {evidence}", file=_human(), flush=True)


def say(msg: str):
    print(msg, file=_human(), flush=True)


# ------------------------------------------------------------------ docker ---

class DockerError(RuntimeError):
    pass


class DockerTimeout(DockerError):
    pass


class MalformedData(ValueError):
    """Docker returned data in an unexpected shape; retrying won't help."""


Runner = Callable[[List[str], int], subprocess.CompletedProcess]


def claim_name(project: str) -> str:
    return f"kortix-smoke-claim-{project}"


def parse_time(value: str) -> datetime:
    """Docker timestamps: '2026-11-29T00:57:52Z', '...52.123456789Z' or '...52+00:00'."""
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", value or "")
    if not m:
        raise ValueError(f"unrecognised docker timestamp {value!r}")
    return datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


class Docker:
    """Thin wrapper over the docker CLI; tests pass a fake runner."""

    def __init__(self, runner: Optional[Runner] = None):
        self._run = runner or self._subprocess

    @staticmethod
    def _subprocess(cmd: List[str], timeout: int) -> subprocess.CompletedProcess:
        return subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=timeout)

    def out(self, cmd: List[str], timeout: int = 120) -> str:
        short = " ".join(cmd[:4])
        try:
            r = self._run(cmd, timeout)
        except subprocess.TimeoutExpired:
            raise DockerTimeout(f"`{short}` timed out after {timeout}s")
        except OSError as e:
            raise DockerError(f"`{short}` could not run: {e}")
        if r.returncode != 0:
            lines = (r.stderr or r.stdout or "").strip().splitlines()
            raise DockerError(f"`{short}` exited {r.returncode}: {(lines[-1] if lines else '')[:200]}")
        return r.stdout

    def availability(self) -> Tuple[bool, str]:
        try:
            self.out(["docker", "info"], 30)
            return True, ""
        except DockerError as e:
            return False, str(e)

    def compose(self, project: str, *args: str, timeout: int = 900) -> str:
        return self.out(["docker", "compose", "-p", project, "--profile", "ollama", *args], timeout)

    def resources(self, project: str) -> Dict[str, Set[str]]:
        f = ["--filter", f"label={PROJECT_LABEL}={project}"]
        return {
            "containers": set(self.out(["docker", "ps", "-aq", "--no-trunc", *f]).split()),
            "networks": set(self.out(["docker", "network", "ls", "-q", "--no-trunc", *f]).split()),
            "volumes": set(self.out(["docker", "volume", "ls", "-q", *f]).split()),
        }

    def all_volumes(self) -> Set[str]:
        return set(self.out(["docker", "volume", "ls", "-q"]).split())

    def container_for(self, project: str, service: str) -> Optional[str]:
        ids = self.out(["docker", "ps", "-aq", "--no-trunc", "--filter", f"label={PROJECT_LABEL}={project}",
                        "--filter", f"label={SERVICE_LABEL}={service}"]).split()
        return ids[0] if len(ids) == 1 else None

    def inspect(self, cid: str) -> dict:
        return json.loads(self.out(["docker", "inspect", cid]))[0]

    def volume_info(self, name: str) -> dict:
        return json.loads(self.out(["docker", "volume", "inspect", name]))[0]

    def volume_users(self, name: str) -> Set[str]:
        return set(self.out(["docker", "ps", "-aq", "--no-trunc", "--filter", f"volume={name}"]).split())

    def logs_tail(self, cid: str) -> str:
        try:
            r = self._run(["docker", "logs", "--tail", "5", cid], 30)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        lines = [l for l in ((r.stdout or "") + (r.stderr or "")).splitlines() if l.strip()]
        return lines[-1] if lines else ""

    # claim: an atomically created, uniquely named network ------------------
    def claim(self, project: str, run_id: str) -> datetime:
        self.out(["docker", "network", "create", "--label", f"{CLAIM_LABEL}={run_id}", claim_name(project)])
        info = json.loads(self.out(["docker", "network", "inspect", claim_name(project)]))[0]
        return parse_time(info["Created"])

    def claim_owner(self, project: str) -> Optional[str]:
        try:
            info = json.loads(self.out(["docker", "network", "inspect", claim_name(project)]))[0]
        except DockerTimeout:
            raise
        except DockerError:
            return None
        return (info.get("Labels") or {}).get(CLAIM_LABEL)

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
    """Owns one compose project for a single run. Fails closed: if ownership of
    anything is in doubt, cleanup removes nothing."""

    def __init__(self, docker: Docker, project: str, services: List[str], keep: bool = False):
        self.docker, self.project, self.services, self.keep = docker, project, services, keep
        self.run_id = secrets.token_hex(8)
        self.claimed = False
        self.claim_time: Optional[datetime] = None
        self.touched = False   # set just before the first command that creates resources
        self.owned: Optional[dict] = None
        self.baseline_volumes: Set[str] = set()   # every volume name seen in preflight

    def _claim(self):
        try:
            self.claim_time = self.docker.claim(self.project, self.run_id)
        except DockerTimeout:
            raise
        except DockerError as e:
            raise Refused(f"could not claim project {self.project} ({e}). Another smoke run may be using it; if none "
                          f"is running, remove the stale claim with: docker network rm {claim_name(self.project)}")
        self.claimed = True

    def preflight(self):
        res = self.docker.resources(self.project)
        self.baseline_volumes = self.docker.all_volumes()
        named = {v for v in self.baseline_volumes if v.startswith(f"{self.project}_")}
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
        self._claim()
        self.preflight()
        self.touched = True
        try:
            self.docker.compose(self.project, "up", "-d", *self.services)
        finally:
            # Taken while the claim is held and the project was proven empty:
            # everything labelled with it now was created by this run's `up`.
            try:
                self.owned = self._snapshot()
            except DockerError:
                self.owned = None

    def _snapshot(self) -> dict:
        res = self.docker.resources(self.project)
        mounted = {m["Name"] for c in res["containers"] for m in self.docker.inspect(c).get("Mounts", [])
                   if m.get("Type") == "volume" and m.get("Name")}
        anon, doubtful = set(), []
        for name in sorted(mounted - res["volumes"]):
            info = self.docker.volume_info(name)
            if ANON_LABEL not in (info.get("Labels") or {}):
                doubtful.append(f"{name} (external named volume)")
                continue
            users = self.docker.volume_users(name)
            if name in self.baseline_volumes:
                # Existed before this run (also catches one created in the same
                # second as the claim, which a timestamp check can't tell apart).
                doubtful.append(f"{name} (anonymous, already present before this run)")
                continue
            created = parse_time(info.get("CreatedAt", ""))
            if created < self.claim_time.replace(microsecond=0):
                doubtful.append(f"{name} (anonymous, created {created.isoformat()} before this run's claim)")
            elif not users <= res["containers"]:
                doubtful.append(f"{name} (anonymous, also used by {len(users - res['containers'])} other containers)")
            else:
                anon.add(name)
        return {**res, "anon": anon, "doubtful": doubtful}

    def _release(self):
        if self.claimed and self.docker.claim_owner(self.project) == self.run_id:
            self.docker.remove("networks", {claim_name(self.project)})
            self.claimed = False

    def cleanup(self) -> Optional[Tuple[str, str]]:
        """Returns (status, evidence), or None if this run created nothing."""
        try:
            if not self.touched:
                return None
            inspect_cmd = f"docker ps -a --filter label={PROJECT_LABEL}={self.project}"
            down_cmd = f"docker compose -p {self.project} --profile ollama down -v"
            if self.keep:
                return SKIP, f"kept {self.project} (--keep); everything in it was created by this run. Remove with: {down_cmd}"
            if self.owned is None:
                return FAIL, f"could not record what this run created; removed nothing. Inspect with: {inspect_cmd}"
            if self.docker.claim_owner(self.project) != self.run_id:
                return FAIL, f"lost the claim on {self.project}; removed nothing. Inspect with: {inspect_cmd}"
            current = self.docker.resources(self.project)
            extra = {k: sorted(current[k] - self.owned[k]) for k in current if current[k] - self.owned[k]}
            if extra or self.owned["doubtful"]:
                why = "; ".join([*(f"{len(v)} {k} not created by this run" for k, v in extra.items()),
                                 *self.owned["doubtful"]])
                return FAIL, f"ownership of {self.project} is uncertain ({why}); removed nothing. Inspect with: {inspect_cmd}"
            for kind in ("containers", "networks"):
                self.docker.remove(kind, self.owned[kind] & current[kind])
            # Never a volume that existed before this run, whatever else says otherwise.
            self.docker.remove("volumes", (self.owned["volumes"] & current["volumes"]) - self.baseline_volumes)
            self.docker.remove("volumes", (self.owned["anon"] & self.docker.all_volumes()) - self.baseline_volumes)
            after = self.docker.resources(self.project)
            leaked = (self.owned["anon"] & self.docker.all_volumes()) - self.baseline_volumes
            if any(after.values()) or leaked:
                return FAIL, f"left behind in {self.project}: {after}, anonymous volumes {sorted(leaked)}; remove with: {down_cmd}"
            counts = ", ".join(f"{len(self.owned[k])} {k}" for k in ("containers", "networks", "volumes"))
            return PASS, (f"removed only what this run created in {self.project} ({counts}, "
                          f"{len(self.owned['anon'])} anonymous volumes); nothing left")
        finally:
            self._release()


# ------------------------------------------------------------------ probes ---

class HTTPStatusError(RuntimeError):
    """A non-2xx reply, keeping the server's own error text."""

    def __init__(self, status: int, body: str):
        self.status, self.body = status, body
        super().__init__(f"HTTP {status}: {body[:200]}")


def http_json(url: str, data: Optional[dict] = None, timeout: float = 30) -> dict:
    req = Request(url, data=json.dumps(data).encode() if data is not None else None,
                  headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=timeout) as r:  # noqa: S310 (local URLs only)
            return json.loads(r.read())
    except HTTPError as e:
        raise HTTPStatusError(e.code, e.read().decode(errors="replace").strip()) from None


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
        except (DockerTimeout, MalformedData):
            raise
        except Exception:
            pass   # keep polling until the deadline (transient probe/connection errors)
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
    try:
        binds = ((state.get("NetworkSettings") or {}).get("Ports") or {}).get(f"{CONTAINER_PORTS[svc]}/tcp") or []
        return int(binds[0]["HostPort"]) if binds else None
    except (AttributeError, TypeError, KeyError, IndexError, ValueError) as e:
        raise MalformedData(f"unreadable published port for {svc}: {type(e).__name__}: {e}") from None


def container_state(st: dict) -> Tuple[str, Optional[str], int]:
    """(status, health, restarts) from docker inspect, or MalformedData."""
    try:
        return st["State"]["Status"], (st["State"].get("Health") or {}).get("Status"), int(st["RestartCount"])
    except (AttributeError, TypeError, KeyError, ValueError) as e:
        raise MalformedData(f"unreadable container state: {type(e).__name__}: {e}") from None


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
    """Readiness of each service. Read-only (ps, inspect, logs, probes).
    Returns host ports ONLY for services verified stable: the same container,
    running, unrestarted, healthy and answering the app probe after the window."""
    verified: Dict[str, int] = {}
    for svc in services:
        try:
            port = _check_one_service(docker, project, svc)
        except DockerTimeout:
            raise
        except Exception as e:   # malformed inspect data etc.: this service fails, the rest still run
            record(f"compose:{svc}", FAIL, f"unexpected or malformed docker data: {type(e).__name__}: {str(e)[:150]}")
            continue
        if port:
            verified[svc] = port
    return verified


def _check_one_service(docker: Docker, project: str, svc: str) -> Optional[int]:
    def ready():
        cid = docker.container_for(project, svc)
        st = docker.inspect(cid) if cid else None
        port = host_port(st, svc) if st else None
        status, health, _ = container_state(st) if st else (None, None, 0)
        if st and port and status == "running" and health in (None, "healthy") and probe(svc, port):
            return st, port
        return None
    first = wait_for(ready, 90)
    if first:
        st0, port0 = first
        time.sleep(STABLE_SECONDS)   # catch crash loops that look fine on first contact
        cid = docker.container_for(project, svc)
        st = docker.inspect(cid) if cid else None
        same = bool(st) and st["Id"] == st0["Id"] and host_port(st, svc) == port0
        # Only probe again if it is still the same container on the same port,
        # so a replacement listener is never contacted.
        answering = False
        if same:
            try:
                answering = probe(svc, port0)
            except Exception:
                answering = False
        health = (st["State"].get("Health") or {}).get("Status") if st else None
        if same and st["RestartCount"] == st0["RestartCount"] and st["State"]["Status"] == "running" \
                and health in (None, "healthy") and answering:
            record(f"compose:{svc}", PASS, f"container {st['Id'][:12]} running, health={health or 'n/a'}, "
                                           f"restarts={st['RestartCount']}, app probe ok on :{port0}, stable {STABLE_SECONDS}s")
            return port0
        if not same:
            record(f"compose:{svc}", FAIL, f"container or published port changed during the {STABLE_SECONDS}s window "
                                           f"({st0['Id'][:12]}:{port0} -> {(st or {}).get('Id', 'none')[:12]}:"
                                           f"{host_port(st, svc) if st else None}); not probed again")
            return None
    cid = docker.container_for(project, svc)
    if not cid:
        record(f"compose:{svc}", FAIL, f"no single {svc} container in project {project}")
        return None
    st = docker.inspect(cid)
    if not host_port(st, svc):
        record(f"compose:{svc}", FAIL, f"container port {CONTAINER_PORTS[svc]} is not published to the host")
        return None
    record(f"compose:{svc}", FAIL, f"state={st['State']['Status']} restarts={st['RestartCount']} "
                                   f"health={(st['State'].get('Health') or {}).get('Status')}; "
                                   f"log: {docker.logs_tail(cid)[:150]}")
    return None


def usable_url(url) -> bool:
    if not isinstance(url, str):
        return False
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    try:
        ip = ipaddress.ip_address(u.hostname)
        return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified)
    except ValueError:
        return u.hostname != "localhost" and "." in u.hostname


def check_searxng(searxng_url: str, query: str):
    try:
        with entry_point("mcp_servers/research_tools.py", {"SEARXNG_URL": searxng_url}) as url:
            _, res = asyncio.run(mcp_call(url, "web_search", {"query": query, "max_results": 5}))
        out = result_json(res)
    except Exception as e:
        return record("searxng search", FAIL, f"reachable: no. research MCP web_search failed: {type(e).__name__}: {str(e)[:150]}")
    if not isinstance(out, dict) or "error" in out or not isinstance(out.get("results"), list) \
            or not all(isinstance(r, dict) for r in out["results"]):
        return record("searxng search", FAIL, f"reachable: yes; valid response: no ({str(out)[:150]})")
    hits = out["results"]
    good = [r for r in hits if usable_url(r.get("url"))]
    if good:
        return record("searxng search", PASS, f"reachable: yes; valid response: yes; usable hits: {len(good)}/{len(hits)}, "
                                              f"top {good[0]['url']}")
    if hits:
        return record("searxng search", FAIL, f"reachable: yes; valid response: yes; usable hits: 0/{len(hits)} "
                                              f"(no absolute public http(s) URL, e.g. {hits[0].get('url')!r})")
    try:
        raw = http_json(f"{searxng_url}/search?{urlencode({'q': query, 'format': 'json'})}")
        down = "; ".join(f"{e[0]}: {e[1]}" for e in raw.get("unresponsive_engines", [])) or "none reported"
    except Exception as e:
        down = f"could not query SearXNG directly: {e}"
    record("searxng search", BLOCKED, f"reachable: yes; valid response: yes; usable hits: 0 (reachability only). "
                                      f"Unresponsive engines: {down}")


def is_cloud(entry: dict) -> bool:
    """Ollama cloud models run on ollama.com, not on this host."""
    name = entry.get("name", "")
    return bool(entry.get("remote_host") or entry.get("remote_model")) or name.endswith("-cloud") \
        or name.endswith(":cloud") or "-cloud:" in name


def pick_model(models: List[dict], wanted: Optional[str]) -> Tuple[Optional[str], str, str]:
    """Choose an installed LOCAL model. Returns (model, status if none, reason if none)."""
    local = [m for m in models if not is_cloud(m)]
    names = ", ".join(m["name"] for m in local) or "none"
    if wanted:
        for m in models:
            if m["name"] == wanted or m["name"].removesuffix(":latest") == wanted:
                if is_cloud(m):
                    return None, FAIL, f"model {wanted} is a cloud model (served by ollama.com, not this host) and doesn't count"
                return m["name"], "", ""
        return None, BLOCKED, f"model {wanted} is not on disk (local: {names})"
    chat = [m["name"] for m in local if "embed" not in m["name"]]
    if chat:
        return chat[0], "", ""
    cloud = [m["name"] for m in models if is_cloud(m)]
    extra = f"; cloud models ignored: {', '.join(cloud)}" if cloud else ""
    return None, BLOCKED, f"no local chat model is on disk (local: {names}){extra}"


def normalize_reply(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S)
    return re.sub(r"[^a-z0-9 ]", "", text.lower()).strip()


def check_ollama(ollama_url: str, wanted: Optional[str]):
    try:
        models = http_json(f"{ollama_url}/api/tags", timeout=10).get("models", [])
    except Exception as e:
        return record("ollama inference", FAIL, f"reachable: no ({ollama_url}: {e})")
    model, status, why = pick_model(models, wanted)
    if not model:
        hint = f"; install one with `ollama pull {wanted or '<model>'}` on a host with access to registry.ollama.ai" \
            if status == BLOCKED else ""
        return record("ollama inference", status, f"reachable: yes; {why}. This test never pulls{hint}")
    request = {"model": model, "prompt": PROMPT, "stream": False, "think": False,
               "options": {"num_predict": NUM_PREDICT, "temperature": 0}}
    note = ""
    t = time.time()
    try:
        try:
            out = http_json(f"{ollama_url}/api/generate", request, timeout=600)
        except HTTPStatusError as e:
            # Some models/servers reject the think option itself. Retry once
            # without it; any other server error is reported as-is.
            if e.status != 400 or "think" not in e.body.lower():
                raise
            note = f" (server rejected think=false: {e.body[:80]}; retried without it)"
            out = http_json(f"{ollama_url}/api/generate", {k: v for k, v in request.items() if k != "think"}, timeout=600)
    except Exception as e:
        return record("ollama inference", FAIL, f"reachable: yes; generation failed for {model}: {e}")
    took = time.time() - t
    reply = out.get("response") if isinstance(out, dict) else None
    completed = isinstance(reply, str) and out.get("done") is True and int(out.get("eval_count") or 0) > 0 \
        and out.get("model") == model
    if not completed:
        got = out.get("model") if isinstance(out, dict) else None
        return record("ollama inference", FAIL, f"reachable: yes; completed generation: no "
                                                f"(done={out.get('done')!r}, eval_count={out.get('eval_count')!r}, "
                                                f"model={got!r}, expected {model!r})")
    try:
        loaded = {m.get("name"): m for m in http_json(f"{ollama_url}/api/ps", timeout=10).get("models", [])}
    except Exception as e:
        loaded, ps_err = {}, str(e)
    else:
        ps_err = ""
    running = loaded.get(model) or {}
    local = bool(running) and int(running.get("size") or 0) > 0 and not is_cloud(running)
    stages = (f"reachable: yes; completed: yes ({model}, done_reason={out.get('done_reason')}, "
              f"{out.get('eval_count')} tokens, {took:.1f}s){note}")
    if not local:
        return record("ollama inference", FAIL, f"{stages}; served locally: no ({ps_err or 'not loaded in /api/ps'})")
    stages += f"; served locally: yes (/api/ps size {int(running['size']) // 2**20} MiB)"
    if normalize_reply(reply) != "ok":
        limit = (f", used all {NUM_PREDICT} tokens of num_predict" if out.get("done_reason") == "length"
                 or int(out.get("eval_count") or 0) >= NUM_PREDICT else "")
        return record("ollama inference", FAIL, f"{stages}; instruction followed: no (reply {reply.strip()[:60]!r}{limit})")
    record("ollama inference", PASS, f"{stages}; instruction followed: yes (reply {reply.strip()[:20]!r})")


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
                                    env={**os.environ, "MCP_HOST": "127.0.0.1", "MCP_PORT": str(gen_port)},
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
    verified = check_compose(docker, project, services)
    for svc, check, fn, arg in (("searxng", "searxng search", check_searxng, args.query),
                                ("ollama", "ollama inference", check_ollama, args.model)):
        if svc not in services:
            record(check, SKIP, f"{svc} not in --services")
        elif svc not in verified:
            record(check, BLOCKED, f"compose:{svc} was not verified ready, so no localhost port was contacted")
        else:
            _guarded(check, fn, f"http://127.0.0.1:{verified[svc]}", arg)
    _guarded("deploy builder", check_deploy_builder)


def _guarded(check: str, fn, *args):
    """Run one check; malformed or unexpected data fails that check only."""
    try:
        fn(*args)
    except DockerTimeout:
        raise
    except Exception as e:
        record(check, FAIL, f"unexpected or malformed response: {type(e).__name__}: {str(e)[:150]}")


# -------------------------------------------------------------------- main ---

class UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise UsageError(message)


def parse_args(argv: Optional[List[str]] = None):
    p = _Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--project", help="compose project. Managed mode: must not exist yet (default: a fresh "
                                     "kortix-smoke-<time>-<id>). --no-up: the existing project to check")
    p.add_argument("--services", default=",".join(SERVICES), help="comma-separated compose services to start and check")
    p.add_argument("--model", help="local Ollama model to use (default: first local chat model on disk)")
    p.add_argument("--query", default="open source ai agents")
    p.add_argument("--keep", action="store_true", help="leave this run's project running afterwards")
    p.add_argument("--no-up", action="store_true", help="read-only check of an existing project (needs --project)")
    p.add_argument("--json", action="store_true", help="print one JSON document to stdout; human report to stderr")
    args = p.parse_args(argv)
    if args.no_up and not args.project:
        p.error("--no-up checks an existing stack read-only; pass its compose project with --project")
    if args.no_up and args.keep:
        p.error("--keep only applies to projects this run creates")
    wanted = [s.strip() for s in args.services.split(",") if s.strip()]
    if not wanted:
        # `docker compose up -d` with no service names would start the whole stack
        p.error("--services selected no services; choose one or more of " + ",".join(SERVICES))
    unknown = sorted(set(wanted) - set(SERVICES))
    if unknown:
        p.error(f"unknown services {unknown}; choose from {SERVICES}")
    args.services = list(dict.fromkeys(wanted))
    return args


def main(argv: Optional[List[str]] = None, docker: Optional[Docker] = None) -> int:
    global _json_mode
    results.clear()
    argv = sys.argv[1:] if argv is None else argv
    want_json = "--json" in argv
    _json_mode = want_json
    meta = {"commit": None, "project": None, "mode": None}
    try:
        args = parse_args(argv)
    except UsageError as e:
        say(f"smoke.py: error: {e}")
        return emit(want_json, 2, meta, usage_error=str(e))
    try:
        return _run(args, docker or Docker(), meta)
    except Exception as e:   # never let --json lose its document
        record("smoke", FAIL, f"internal error: {type(e).__name__}: {e} ({traceback.format_exc().splitlines()[-2].strip()[:120]})")
        return finish(args, meta)


def _run(args, docker: Docker, meta: dict) -> int:
    project = args.project or new_project_name()
    commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO, capture_output=True, text=True).stdout.strip()
    mode = "read-only" if args.no_up else "managed"
    meta.update(commit=commit or None, project=project, mode=mode)
    say(f"kortix smoke: commit {commit or 'unknown'}, project {project}, {mode}\n")

    ok, why = docker.availability()
    if not ok:
        record("docker", BLOCKED, f"Docker daemon not available on this host ({why})")
        return finish(args, meta)

    if args.no_up:
        try:
            if not any(docker.resources(project).values()):
                record("project", FAIL, f"compose project {project} has no containers, networks or volumes")
            else:
                run_checks(docker, project, args.services, args)
        except DockerError as e:
            record("docker", FAIL, f"{'timeout' if isinstance(e, DockerTimeout) else 'error'}: {e}")
        return finish(args, meta)

    managed = ManagedProject(docker, project, args.services, keep=args.keep)
    try:
        managed.start()
        run_checks(docker, project, args.services, args)
    except Refused as e:
        record("project", FAIL, str(e))
    except DockerError as e:
        step = "compose up" if managed.touched and not any(r["check"].startswith("compose:") for r in results) else "docker"
        record(step, FAIL, f"{'timeout' if isinstance(e, DockerTimeout) else 'error'}: {e}")
    finally:
        # Runs on success, failure, partial `up` and Ctrl-C alike. A refused run
        # created nothing; its claim (if taken) is just released.
        try:
            outcome = managed.cleanup() if managed.claimed or managed.touched else None
        except DockerError as e:
            outcome = (FAIL, f"cleanup {'timed out' if isinstance(e, DockerTimeout) else 'failed'}: {e}; removed what it "
                             f"could. Inspect with: docker ps -a --filter label={PROJECT_LABEL}={project}")
        if outcome:
            record("cleanup", *outcome)
    return finish(args, meta)


def finish(args, meta: dict) -> int:
    counts = {s: sum(r["status"] == s for r in results) for s in (PASS, FAIL, BLOCKED, SKIP)}
    code = 1 if counts[FAIL] else (2 if counts[BLOCKED] else 0)
    say(f"\n{counts[PASS]} passed, {counts[FAIL]} failed, {counts[BLOCKED]} blocked, {counts[SKIP]} skipped")
    return emit(args.json, code, meta, counts=counts)


def emit(want_json: bool, code: int, meta: dict, counts: Optional[dict] = None, usage_error: Optional[str] = None) -> int:
    if want_json:
        doc = {"exit_status": code, **meta,
               "summary": {k.lower(): v for k, v in (counts or {}).items()},
               "results": list(results)}
        if usage_error:
            doc["usage_error"] = usage_error
        sys.stdout.write(json.dumps(doc, indent=2) + "\n")
        sys.stdout.flush()
    return code


if __name__ == "__main__":
    sys.exit(main())
