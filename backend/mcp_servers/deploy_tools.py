"""Deployment MCP server: tools that let an agent build and ship services, including
new MCP tool servers (AI that builds AI tooling).

  scaffold_mcp_server    a runnable MCP server (official SDK) from a tool spec,
                         with Dockerfile, requirements and README
  scaffold_service       a FastAPI or static-site service with Dockerfile and a
                         compose entry that has a healthcheck and restart policy
  generate_compose       a docker-compose.yaml from a list of services
  validate_compose       lint a compose file: missing images, no restart policy or
                         healthcheck, ports open to all interfaces, floating
                         :latest tags, secrets written inline
  generate_ci_workflow   a GitHub Actions workflow that lints, tests and builds

Every tool returns files as {"path": "contents"}; the agent writes them with
its sandbox file tools. Everything generated runs on free, open-source
software (Docker, docker compose, GitHub Actions on public repos).

    uv run python mcp_servers/deploy_tools.py        # http://127.0.0.1:8767/mcp
"""

import keyword
import os
import re
import textwrap
from typing import Any, Dict, List, Optional

import yaml

MCP_SDK_VERSION = "1.9.4"   # the version this backend runs; generated servers pin it

# The full runtime closure of mcp==1.9.4 at the versions backend/uv.lock pins,
# which the backend runs and tests. Pinning mcp alone is not enough: a fresh
# install then resolves Pydantic 2.14, and mcp 1.9.4 fails at import
# ("cannot import name 'eval_type_backport'"). Markers come from uv.lock.
# tests/core/test_toolkit.py checks this list still matches the lockfile.
MCP_RUNTIME_PINS = [
    f"mcp=={MCP_SDK_VERSION}",
    "annotated-types==0.7.0",
    "anyio==4.10.0",
    "certifi==2025.11.12",
    "click==8.1.7",
    "colorama==0.4.6; sys_platform == 'win32'",
    "h11==0.16.0",
    "httpcore==1.0.9",
    "httpx==0.28.1",
    "httpx-sse==0.4.1",
    "idna==3.10",
    "pydantic==2.11.7",
    "pydantic-core==2.33.2",
    "pydantic-settings==2.10.1",
    "python-dotenv==1.0.1",
    "python-multipart==0.0.20",
    "sniffio==1.3.1",
    "sse-starlette==3.0.2",
    "starlette==0.46.2",
    "typing-extensions==4.15.0",
    "typing-inspection==0.4.1",
    "uvicorn==0.27.1; sys_platform != 'emscripten'",
]
PY_TYPES = {"str": "str", "string": "str", "int": "int", "integer": "int", "float": "float",
            "number": "float", "bool": "bool", "boolean": "bool", "list": "list", "array": "list",
            "dict": "dict", "object": "dict"}
SECRET_KEY_RE = re.compile(r"(KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE)", re.I)
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")


class SpecError(ValueError):
    """The requested scaffold is invalid; the message says how to fix it."""


def _ident(name: str, what: str) -> str:
    if not name.isidentifier() or keyword.iskeyword(name):
        raise SpecError(f"{what} {name!r} must be a valid Python identifier (letters, digits, _)")
    return name


def _slug(name: str) -> str:
    slug = name.strip().lower().replace(" ", "-")
    if not NAME_RE.match(slug):
        raise SpecError(f"name {name!r} must start with a letter and use only a-z, 0-9, - or _")
    return slug


# ------------------------------------------------------------ MCP server ---

def scaffold_mcp_server_impl(name: str, tools: List[Dict[str, Any]], port: int = 8800) -> Dict[str, str]:
    slug = _slug(name)
    if not tools:
        raise SpecError("give at least one tool: [{name, description, params: {arg: type}}]")
    funcs = []
    for t in tools:
        fname = _ident(t.get("name", ""), "tool name")
        desc = (t.get("description") or f"{fname} tool").strip()
        params = t.get("params") or {}
        args = []
        for pname, ptype in params.items():
            _ident(pname, "parameter")
            py = PY_TYPES.get(str(ptype).lower())
            if not py:
                raise SpecError(f"parameter {pname!r} has type {ptype!r}; use one of {sorted(set(PY_TYPES))}")
            args.append(f"{pname}: {py}")
        echo = ", ".join(f'"{p}": {p}' for p in params)
        # Emit lines at a fixed indent instead of a textwrap.dedent template:
        # a multi-line description interpolated into that template had
        # unindented continuation lines, so dedent stripped nothing and the
        # generated server failed with IndentationError. repr() keeps the
        # description exact (newlines, quotes, backslashes) as the docstring.
        funcs.append("\n".join([
            "",
            "",
            "@mcp.tool()",
            f"def {fname}({', '.join(args)}) -> dict:",
            f"    {desc!r}",
            "    # TODO: replace this placeholder with the real implementation.",
            f'    return {{"tool": "{fname}", "received": {{{echo}}}, "status": "not implemented yet"}}',
            "",
        ]))
    server = textwrap.dedent(f'''\
        """MCP server "{slug}" (scaffolded by Kortix deploy tools).

        Run:    python server.py   ->  http://0.0.0.0:{port}/mcp
        Attach: add it to a Kortix agent as a custom MCP server (type HTTP).
        """
        import os

        from mcp.server.fastmcp import FastMCP

        mcp = FastMCP("{slug}", host=os.getenv("MCP_HOST", "0.0.0.0"), port=int(os.getenv("MCP_PORT", "{port}")))
        ''') + "".join(funcs) + textwrap.dedent('''

        if __name__ == "__main__":
            mcp.run(transport="streamable-http")
        ''')
    dockerfile = textwrap.dedent(f'''\
        FROM python:3.11-slim
        WORKDIR /app
        COPY requirements.txt .
        RUN pip install --no-cache-dir -r requirements.txt
        COPY server.py .
        RUN useradd --create-home app
        USER app
        EXPOSE {port}
        HEALTHCHECK --interval=30s --timeout=5s --retries=3 \\
          CMD python -c "import socket; socket.create_connection(('127.0.0.1', {port}), 3)"
        CMD ["python", "server.py"]
        ''')
    readme = textwrap.dedent(f'''\
        # {slug}

        MCP server with tools: {", ".join(t["name"] for t in tools)}.
        Each tool currently returns a placeholder; implement them in `server.py`.

        ```
        pip install -r requirements.txt && python server.py      # http://localhost:{port}/mcp
        docker build -t {slug} . && docker run -p 127.0.0.1:{port}:{port} {slug}
        ```

        Check it from the Kortix backend:
        `uv run python scripts/doctor.py --only mcp --mcp-url http://localhost:{port}/mcp`
        ''')
    requirements = ("# Pinned to the versions the Kortix backend runs and tests (backend/uv.lock).\n"
                    "# Keep them together: mcp alone resolves a Pydantic it can't import.\n"
                    + "\n".join(MCP_RUNTIME_PINS) + "\n")
    return {"server.py": server, "requirements.txt": requirements,
            "Dockerfile": dockerfile, "README.md": readme}


# --------------------------------------------------------------- services ---

def _compose_service(slug: str, port: int, health_path: Optional[str], build: str = ".") -> Dict[str, Any]:
    svc: Dict[str, Any] = {"build": build, "restart": "unless-stopped",
                           "ports": [f"127.0.0.1:{port}:{port}"]}
    if health_path:
        svc["healthcheck"] = {
            "test": ["CMD", "python", "-c",
                     f"import urllib.request; urllib.request.urlopen('http://127.0.0.1:{port}{health_path}', timeout=3)"],
            "interval": "30s", "timeout": "5s", "retries": 3}
    return svc


def scaffold_service_impl(name: str, kind: str = "fastapi", port: int = 8080) -> Dict[str, str]:
    slug = _slug(name)
    port = int(port)
    if kind == "fastapi":
        app = textwrap.dedent(f'''\
            from fastapi import FastAPI

            app = FastAPI(title="{slug}")


            @app.get("/health")
            def health():
                return {{"status": "ok"}}


            @app.get("/")
            def root():
                return {{"service": "{slug}"}}
            ''')
        files = {
            "app/main.py": app,
            "requirements.txt": "fastapi==0.115.12\nuvicorn==0.27.1\n",
            "Dockerfile": textwrap.dedent(f'''\
                FROM python:3.11-slim
                WORKDIR /srv
                COPY requirements.txt .
                RUN pip install --no-cache-dir -r requirements.txt
                COPY app ./app
                RUN useradd --create-home app
                USER app
                EXPOSE {port}
                CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "{port}"]
                '''),
        }
        health = "/health"
    elif kind == "static":
        files = {
            "site/index.html": f"<!doctype html><title>{slug}</title><h1>{slug}</h1>\n",
            "Dockerfile": textwrap.dedent(f'''\
                FROM python:3.11-slim
                WORKDIR /site
                COPY site .
                RUN useradd --create-home app
                USER app
                EXPOSE {port}
                CMD ["python", "-m", "http.server", "{port}"]
                '''),
        }
        health = "/"
    else:
        raise SpecError("kind must be 'fastapi' or 'static'")
    compose = {"services": {slug: _compose_service(slug, port, health)}}
    files["docker-compose.yaml"] = yaml.safe_dump(compose, sort_keys=False)
    return files


def generate_compose_impl(services: List[Dict[str, Any]]) -> Dict[str, str]:
    if not services:
        raise SpecError("give at least one service: [{name, image or build, port, health_path, env}]")
    out: Dict[str, Any] = {"services": {}}
    for s in services:
        slug = _slug(s.get("name", ""))
        if not (s.get("image") or s.get("build")):
            raise SpecError(f"service {slug!r} needs an image or a build path")
        svc: Dict[str, Any] = {}
        if s.get("image"):
            svc["image"] = s["image"]
        else:
            svc["build"] = s["build"]
        svc["restart"] = "unless-stopped"
        if s.get("port"):
            svc["ports"] = [f"127.0.0.1:{int(s['port'])}:{int(s.get('container_port', s['port']))}"]
        if s.get("env"):
            # Secrets go in an env file that is not committed, never inline
            svc["environment"] = {k: (f"${{{k}}}" if SECRET_KEY_RE.search(k) else v) for k, v in s["env"].items()}
        if s.get("health_path") and s.get("port"):
            cp = int(s.get("container_port", s["port"]))
            svc["healthcheck"] = {"test": ["CMD-SHELL", f"wget -qO- http://127.0.0.1:{cp}{s['health_path']} || exit 1"],
                                  "interval": "30s", "timeout": "5s", "retries": 3}
        if s.get("depends_on"):
            svc["depends_on"] = list(s["depends_on"])
        out["services"][slug] = svc
    return {"docker-compose.yaml": yaml.safe_dump(out, sort_keys=False)}


def validate_compose_impl(compose_yaml: str) -> Dict[str, Any]:
    errors: List[str] = []
    warnings: List[str] = []
    try:
        doc = yaml.safe_load(compose_yaml) or {}
    except yaml.YAMLError as e:
        return {"ok": False, "errors": [f"invalid YAML: {e}"], "warnings": []}
    services = doc.get("services") if isinstance(doc, dict) else None
    if not isinstance(services, dict) or not services:
        return {"ok": False, "errors": ["no services defined"], "warnings": []}
    for name, svc in services.items():
        svc = svc or {}
        if not (svc.get("image") or svc.get("build")):
            errors.append(f"{name}: needs an image or build")
        img = str(svc.get("image", ""))
        if img and (img.endswith(":latest") or ":" not in img.rsplit("/", 1)[-1]):
            warnings.append(f"{name}: image {img!r} floats on latest; pin a version for repeatable deploys")
        if "restart" not in svc:
            warnings.append(f"{name}: no restart policy; it won't come back after a crash (use unless-stopped)")
        if "healthcheck" not in svc and svc.get("ports"):
            warnings.append(f"{name}: exposes ports but has no healthcheck")
        for p in svc.get("ports") or []:
            ps = str(p)
            if ps.count(":") == 1 or (isinstance(p, dict) and "host_ip" not in p):
                warnings.append(f"{name}: port {ps} listens on all interfaces; bind to 127.0.0.1 behind a proxy unless it must be public")
        env = svc.get("environment") or {}
        items = env.items() if isinstance(env, dict) else (e.split("=", 1) for e in env if "=" in e)
        for k, v in items:
            if SECRET_KEY_RE.search(str(k)) and v and not str(v).startswith("${"):
                errors.append(f"{name}: secret {k} is written inline; use an env_file or ${{{k}}}")
    return {"ok": not errors, "errors": errors, "warnings": warnings, "services": list(services)}


def generate_ci_workflow_impl(language: str = "python", test_command: Optional[str] = None,
                              lint_command: Optional[str] = None, docker_build: bool = True) -> Dict[str, str]:
    if language == "python":
        setup = [{"uses": "actions/setup-python@v5", "with": {"python-version": "3.11"}},
                 {"run": "pip install -r requirements.txt"}]
        test = test_command or "python -m pytest -q"
        lint = lint_command or "pip install ruff && ruff check ."
    elif language == "node":
        setup = [{"uses": "actions/setup-node@v4", "with": {"node-version": "20", "cache": "npm"}},
                 {"run": "npm ci"}]
        test = test_command or "npm test --if-present"
        lint = lint_command or "npm run lint --if-present"
    else:
        raise SpecError("language must be 'python' or 'node'")
    steps = [{"uses": "actions/checkout@v4"}, *setup,
             {"name": "Lint", "run": lint}, {"name": "Test", "run": test}]
    if docker_build:
        steps.append({"name": "Build image", "run": "docker build -t app:ci ."})
    wf = {"name": "CI", "on": {"push": {"branches": ["main"]}, "pull_request": None},
          "permissions": {"contents": "read"},
          "jobs": {"ci": {"runs-on": "ubuntu-latest", "timeout-minutes": 20, "steps": steps}}}
    text = yaml.safe_dump(wf, sort_keys=False).replace("pull_request: null", "pull_request:")
    return {".github/workflows/ci.yml": text}


# ------------------------------------------------------------- MCP server ---

def build_server():
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("kortix-deploy-tools", host=os.getenv("MCP_HOST", "127.0.0.1"),
                  port=int(os.getenv("MCP_PORT", "8767")))

    def _safe(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except SpecError as e:
            return {"error": str(e)}

    @mcp.tool()
    def scaffold_mcp_server(name: str, tools: List[Dict[str, Any]], port: int = 8800) -> Dict[str, Any]:
        """Generate a runnable MCP tool server. tools: [{"name": "lookup_order",
        "description": "...", "params": {"order_id": "str"}}]; param types: str, int,
        float, bool, list, dict. Returns files to write (server.py, Dockerfile,
        requirements.txt, README.md). Each tool starts as a placeholder to implement."""
        return _safe(scaffold_mcp_server_impl, name, tools, port)

    @mcp.tool()
    def scaffold_service(name: str, kind: str = "fastapi", port: int = 8080) -> Dict[str, Any]:
        """Generate a service (kind: fastapi or static) with Dockerfile and a
        docker-compose.yaml entry that has a healthcheck and a restart policy."""
        return _safe(scaffold_service_impl, name, kind, port)

    @mcp.tool()
    def generate_compose(services: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Generate docker-compose.yaml. services: [{"name", "image" or "build", "port",
        "container_port", "health_path", "env": {}, "depends_on": []}]. Secret-looking env
        vars become ${VAR} references instead of inline values."""
        return _safe(generate_compose_impl, services)

    @mcp.tool()
    def validate_compose(compose_yaml: str) -> Dict[str, Any]:
        """Lint a docker-compose file before deploying. Errors: invalid YAML, a service
        without image/build, inline secrets. Warnings: :latest tags, no restart policy,
        no healthcheck, ports open on all interfaces."""
        return validate_compose_impl(compose_yaml)

    @mcp.tool()
    def generate_ci_workflow(language: str = "python", test_command: Optional[str] = None,
                             lint_command: Optional[str] = None, docker_build: bool = True) -> Dict[str, Any]:
        """Generate a GitHub Actions workflow (free for public repos) that lints, tests and
        optionally builds the Docker image. language: python or node."""
        return _safe(generate_ci_workflow_impl, language, test_command, lint_command, docker_build)

    return mcp


if __name__ == "__main__":
    build_server().run(transport="streamable-http")
