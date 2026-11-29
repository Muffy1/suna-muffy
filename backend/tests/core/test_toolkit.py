"""Research MCP tools, deploy MCP tools, agent templates and the self-healing watchdog."""

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest
import yaml

BACKEND = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND / "mcp_servers"))
sys.path.insert(0, str(BACKEND / "scripts"))

import deploy_tools as dt  # noqa: E402
import research_tools as rt  # noqa: E402
import watchdog as wd  # noqa: E402
import doctor  # noqa: E402


def transport(routes):
    """MockTransport answering by URL substring."""
    def handler(request: httpx.Request):
        for needle, resp in routes.items():
            if needle in str(request.url):
                return resp(request) if callable(resp) else resp
        return httpx.Response(404, json={"error": "no route"})
    return httpx.MockTransport(handler)


# ---------------------------------------------------------------- research ---

ARXIV_XML = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><id>http://arxiv.org/abs/1706.03762v7</id><published>2017-06-12T17:57:34Z</published>
<title>Attention Is All
  You Need</title><summary> The dominant sequence transduction models... </summary>
<author><name>Ashish Vaswani</name></author><author><name>Noam Shazeer</name></author>
<link title="pdf" href="http://arxiv.org/pdf/1706.03762v7"/><category term="cs.CL"/></entry></feed>"""


async def test_arxiv_search_parses_atom():
    seen = []
    def resp(req):
        seen.append(req)
        return httpx.Response(200, text=ARXIV_XML)
    out = await rt.arxiv_search_impl("transformers", 3, "date", transport=transport({"export.arxiv.org": resp}))
    assert out == [{
        "id": "1706.03762v7", "title": "Attention Is All You Need",
        "authors": ["Ashish Vaswani", "Noam Shazeer"], "published": "2017-06-12",
        "summary": "The dominant sequence transduction models...", "categories": ["cs.CL"],
        "pdf_url": "http://arxiv.org/pdf/1706.03762v7", "url": "http://arxiv.org/abs/1706.03762v7"}]
    assert seen[0].url.params["sortBy"] == "submittedDate"
    assert seen[0].url.params["max_results"] == "3"


OPENALEX_WORK = {
    "id": "https://openalex.org/W2963403868", "display_name": "Attention Is All You Need",
    "publication_year": 2017, "doi": "https://doi.org/10.48550/arxiv.1706.03762", "cited_by_count": 100000,
    "primary_location": {"source": {"display_name": "NeurIPS"}},
    "authorships": [{"author": {"display_name": "Ashish Vaswani"}}],
    "open_access": {"oa_url": "https://arxiv.org/pdf/1706.03762"},
    "abstract_inverted_index": {"The": [0], "dominant": [1], "models": [2]},
    "referenced_works": ["https://openalex.org/W1"], "concepts": [{"display_name": "Transformer"}],
}


async def test_openalex_search_and_abstract_rebuild(monkeypatch):
    monkeypatch.setenv("OPENALEX_EMAIL", "me@example.org")
    seen = []
    def resp(req):
        seen.append(req)
        return httpx.Response(200, json={"results": [OPENALEX_WORK]})
    out = await rt.openalex_search_impl("attention", 5, from_year=2017, sort="citations",
                                        transport=transport({"api.openalex.org/works": resp}))
    assert out[0]["title"] == "Attention Is All You Need"
    assert out[0]["abstract"] == "The dominant models"
    assert out[0]["venue"] == "NeurIPS" and out[0]["id"] == "W2963403868"
    p = seen[0].url.params
    assert p["filter"] == "from_publication_date:2017-01-01"
    assert p["sort"] == "cited_by_count:desc" and p["mailto"] == "me@example.org"


async def test_openalex_work_by_doi_includes_citation_graph():
    seen = []
    def resp(req):
        seen.append(str(req.url))
        return httpx.Response(200, json=OPENALEX_WORK)
    out = await rt.openalex_work_impl("https://doi.org/10.48550/arxiv.1706.03762",
                                      transport=transport({"api.openalex.org/works/": resp}))
    assert "works/doi:10.48550/arxiv.1706.03762" in seen[0]
    assert out["referenced_works"] == ["W1"] and out["concepts"] == ["Transformer"]


async def test_crossref_doi():
    msg = {"message": {"DOI": "10.1038/nature14539", "title": ["Deep learning"],
                       "author": [{"given": "Yann", "family": "LeCun"}], "container-title": ["Nature"],
                       "publisher": "Springer", "type": "journal-article",
                       "issued": {"date-parts": [[2015, 5, 27]]}, "references-count": 103,
                       "is-referenced-by-count": 50000, "URL": "https://doi.org/10.1038/nature14539"}}
    out = await rt.crossref_doi_impl("doi:10.1038/nature14539",
                                     transport=transport({"api.crossref.org/works/10.1038/nature14539": httpx.Response(200, json=msg)}))
    assert out["title"] == "Deep learning" and out["authors"] == ["Yann LeCun"]
    assert out["issued"] == "2015-5-27" and out["cited_by_count"] == 50000


async def test_wikipedia_summary_found_and_missing():
    ok = {"title": "Transformer", "description": "model", "extract": "A transformer is...",
          "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Transformer"}}}
    t = transport({"page/summary/Transformer_%28deep_learning%29": httpx.Response(200, json=ok),
                   "page/summary/Nope": httpx.Response(404, json={})})
    assert (await rt.wikipedia_summary_impl("Transformer (deep learning)", transport=t))["extract"] == "A transformer is..."
    assert (await rt.wikipedia_summary_impl("Nope", transport=t)) == {"title": "Nope", "found": False}


def tool_names(server_module) -> set:
    server = server_module.build_server()
    return {t.name for t in asyncio.run(server.list_tools())}


def test_research_server_exposes_all_tools():
    assert tool_names(rt) == {"arxiv_search", "openalex_search", "openalex_work", "crossref_doi",
                              "wikipedia_summary", "web_search", "fetch_page"}


# ------------------------------------------------------------------ deploy ---

def test_scaffold_mcp_server_generates_valid_code():
    files = dt.scaffold_mcp_server_impl("order-tools", [
        {"name": "lookup_order", "description": "Find an order", "params": {"order_id": "str", "verbose": "bool"}},
        {"name": "refund", "params": {"amount": "float"}},
    ])
    assert set(files) == {"server.py", "requirements.txt", "Dockerfile", "README.md"}
    compile(files["server.py"], "server.py", "exec")  # syntactically valid Python
    assert "def lookup_order(order_id: str, verbose: bool) -> dict:" in files["server.py"]
    reqs = [l for l in files["requirements.txt"].splitlines() if l and not l.startswith("#")]
    assert reqs == dt.MCP_RUNTIME_PINS and reqs[0] == f"mcp=={dt.MCP_SDK_VERSION}"
    assert "USER app" in files["Dockerfile"] and "HEALTHCHECK" in files["Dockerfile"]


@pytest.mark.parametrize("tools,msg", [
    ([], "at least one tool"),
    ([{"name": "bad-name"}], "valid Python identifier"),
    ([{"name": "class"}], "valid Python identifier"),
    ([{"name": "ok", "params": {"x": "bytes"}}], "has type"),
])
def test_scaffold_mcp_server_rejects_bad_specs(tools, msg):
    with pytest.raises(dt.SpecError, match=msg):
        dt.scaffold_mcp_server_impl("svc", tools)


def test_scaffold_service_passes_its_own_validator():
    for kind in ("fastapi", "static"):
        files = dt.scaffold_service_impl("my-api", kind, 9000)
        report = dt.validate_compose_impl(files["docker-compose.yaml"])
        assert report["ok"] and report["warnings"] == [], (kind, report)
    compile(dt.scaffold_service_impl("my-api")["app/main.py"], "main.py", "exec")


def test_generate_compose_keeps_secrets_out():
    out = dt.generate_compose_impl([
        {"name": "api", "build": ".", "port": 8080, "health_path": "/health",
         "env": {"LOG_LEVEL": "info", "DB_PASSWORD": "hunter2"}, "depends_on": ["db"]},
        {"name": "db", "image": "postgres:16"}])
    doc = yaml.safe_load(out["docker-compose.yaml"])
    assert doc["services"]["api"]["environment"] == {"LOG_LEVEL": "info", "DB_PASSWORD": "${DB_PASSWORD}"}
    assert doc["services"]["api"]["ports"] == ["127.0.0.1:8080:8080"]
    assert "hunter2" not in out["docker-compose.yaml"]
    assert dt.validate_compose_impl(out["docker-compose.yaml"])["ok"]


def test_validate_compose_finds_problems():
    bad = """
services:
  web:
    image: nginx:latest
    ports: ["80:80"]
    environment:
      API_TOKEN: abc123
  worker: {}
"""
    r = dt.validate_compose_impl(bad)
    assert not r["ok"]
    assert any("worker: needs an image or build" in e for e in r["errors"])
    assert any("API_TOKEN is written inline" in e for e in r["errors"])
    joined = " ".join(r["warnings"])
    for expected in ("floats on latest", "no restart policy", "no healthcheck", "all interfaces"):
        assert expected in joined
    assert dt.validate_compose_impl("services: [")["errors"][0].startswith("invalid YAML")


def test_ci_workflow_is_valid_yaml():
    for lang in ("python", "node"):
        wf = yaml.safe_load(dt.generate_ci_workflow_impl(lang)[".github/workflows/ci.yml"])
        assert wf["permissions"] == {"contents": "read"}
        assert wf["jobs"]["ci"]["steps"][-1]["run"] == "docker build -t app:ci ."
        assert "pull_request" in wf["on"]  # dumped as the quoted key 'on', not YAML 1.1 boolean True


def test_deploy_server_exposes_all_tools():
    assert tool_names(dt) == {"scaffold_mcp_server", "scaffold_service", "generate_compose",
                              "validate_compose", "generate_ci_workflow"}


# --------------------------------------------------------------- templates ---

@pytest.mark.parametrize("fname,module", [("research_assistant.json", rt), ("deployment_engineer.json", dt)])
def test_agent_templates_import_and_match_servers(fname, module):
    from core.agents.agent_json import JsonImportService
    from core.tools.tool_registry import get_tool_info
    data = json.loads((BACKEND / "agent_templates" / fname).read_text())
    svc = JsonImportService(None)
    assert svc._validate_json_structure(data)
    reqs = svc._extract_mcp_requirements_from_json(data)
    assert [r.custom_type for r in reqs] == ["http"]
    assert set(reqs[0].enabled_tools) <= tool_names(module)  # every enabled tool exists
    for tool in data["tools"]["agentpress"]:
        assert get_tool_info(tool), f"unknown agent tool {tool}"


# ---------------------------------------------------------------- watchdog ---

class Flaky:
    """A check that fails until `fixed` is set."""
    def __init__(self):
        self.fixed = False
    async def __call__(self):
        return (doctor.PASS, "fine") if self.fixed else (doctor.FAIL, "broken")


async def test_watchdog_fixes_then_reports_recovery(tmp_path):
    check = Flaky()
    async def fix():
        check.fixed = True
        return "repaired"
    state = wd.State(tmp_path / "s.json")
    alerter = wd.Alerter(None, None)
    final = await wd.cycle([("svc", check)], {"svc": {"repair": fix}}, state, alerter)
    assert final == {"svc": "PASS"}
    assert alerter.sent == []                         # fixed within the cycle: nothing to alert
    assert state.fix("svc", "repair")["successes"] == 1
    assert json.loads((tmp_path / "s.json").read_text())["checks"]["svc"]["status"] == "PASS"


async def test_watchdog_alerts_once_and_breaks_failing_fix(tmp_path):
    check = Flaky()
    calls = []
    async def bad_fix():
        calls.append(1)
        raise RuntimeError("nope")
    state = wd.State(tmp_path / "s.json")
    alerter = wd.Alerter(None, None)
    fixes = {"svc": {"bad": bad_fix}}
    for _ in range(5):
        await wd.cycle([("svc", check)], fixes, state, alerter)
    assert len(calls) == wd.BREAKER_LIMIT            # held after 3 failures, not retried forever
    assert alerter.sent.count("svc is failing") == 1  # one alert, not one per cycle
    assert "svc: automatic fix on hold" in alerter.sent
    check.fixed = True
    await wd.cycle([("svc", check)], fixes, state, alerter)
    assert alerter.sent[-1] == "svc recovered"
    assert any(i.get("recovered") for i in state.data["incidents"])


def test_watchdog_prefers_fixes_that_worked(tmp_path):
    state = wd.State(tmp_path / "s.json")
    state.record_fix("svc", "b", True)
    state.record_fix("svc", "b", True)
    state.record_fix("svc", "a", False)
    assert state.ordered_fixes("svc", ["a", "b"]) == ["b", "a"]
    state.save()
    assert wd.State(tmp_path / "s.json").ordered_fixes("svc", ["a", "b"]) == ["b", "a"]  # remembered


async def test_ollama_pull_fix_and_webhook_alert():
    pulled, posted = [], []
    def pull(req):
        pulled.append(json.loads(req.content))
        return httpx.Response(200, json={"status": "success"})
    def hook(req):
        posted.append((req.headers.get("Title"), req.content.decode()))
        return httpx.Response(200)
    t = transport({"/api/pull": pull, "ntfy.sh": hook})
    cfg = type("C", (), {"OLLAMA_API_BASE": "http://ollama:11434"})()
    assert await wd.pull_ollama_model(cfg, "qwen2.5:14b", transport=t) == "pulled qwen2.5:14b"
    assert pulled == [{"model": "qwen2.5:14b", "stream": False}]
    await wd.Alerter(None, "https://ntfy.sh/kortix-test", transport=t).send("api is failing", "503")
    assert posted == [("api is failing", "503")]


async def test_command_fix_reports_failures():
    assert (await wd.command_fix("true")()) == "ran `true`"
    with pytest.raises(RuntimeError, match="exited 1"):
        await wd.command_fix("false")()


# Regression: a multi-line tool description produced server.py with
# IndentationError (textwrap.dedent over interpolated text). The generated
# source must compile, keep the description exactly, and serve a callable tool.
@pytest.mark.parametrize("desc", [
    "Return a work order.\nInclude its scheduled date.",
    'Quotes """ and \'\'\' and a \\ backslash.\n  Indented second line.',
])
def test_scaffold_mcp_server_multiline_description_round_trip(desc):
    files = dt.scaffold_mcp_server_impl(
        "orders", [{"name": "get_order", "description": desc, "params": {"order_id": "str"}}])
    code = compile(files["server.py"], "server.py", "exec")
    ns = {"__name__": "generated_server"}  # not __main__: don't start the HTTP server
    exec(code, ns)
    server = ns["mcp"]

    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert set(tools) == {"get_order"}
    assert tools["get_order"].description == desc  # preserved exactly
    assert tools["get_order"].inputSchema["properties"]["order_id"]["type"] == "string"

    result = asyncio.run(server.call_tool("get_order", {"order_id": "WO-42"}))
    payload = json.loads(result[0].text)
    assert payload["tool"] == "get_order"
    assert payload["received"] == {"order_id": "WO-42"}  # echo: a scaffold round trip only


# Regression: requirements.txt used to pin only mcp==1.9.4. A fresh install then
# resolved Pydantic 2.14 and `from mcp.server.fastmcp import FastMCP` failed
# (cannot import name 'eval_type_backport'). The generated file must pin mcp's
# whole runtime closure at the versions backend/uv.lock proves compatible.
def _lock_closure(root="mcp"):
    import tomllib
    lock = tomllib.loads((BACKEND / "uv.lock").read_text())
    pkgs = {p["name"]: p for p in lock["package"]}
    versions, markers, stack = {}, {}, [(root, None)]
    while stack:
        name, marker = stack.pop()
        markers.setdefault(name, set()).add(marker)
        if name in versions:
            continue
        versions[name] = pkgs[name]["version"]
        stack.extend((d["name"], d.get("marker")) for d in pkgs[name].get("dependencies", []))
    pins = set()
    for name, version in versions.items():
        ms = markers[name]
        pins.add(f"{name}=={version}" if None in ms else f"{name}=={version}; {' or '.join(sorted(ms))}")
    return pins


def test_generated_mcp_pins_match_backend_lockfile():
    assert set(dt.MCP_RUNTIME_PINS) == _lock_closure()
    assert "pydantic==2.11.7" in dt.MCP_RUNTIME_PINS


@pytest.mark.slow
def test_generated_server_installs_and_runs_in_fresh_venv(tmp_path):
    """The documented fresh install (pip install -r requirements.txt in a new
    Python 3.11 venv, nothing else) must start the server and serve the tool."""
    import shutil
    import socket
    import subprocess
    import time
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("uv is needed to create a clean Python 3.11 venv")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    files = dt.scaffold_mcp_server_impl("orders", [{"name": "get_order", "description": "Return a work order.\nInclude its scheduled date.",
                                                     "params": {"order_id": "str"}}], port=port)
    for name, content in files.items():
        (tmp_path / name).write_text(content)
    venv = tmp_path / "venv"
    subprocess.run([uv, "venv", "-q", "--seed", "-p", "3.11", str(venv)], check=True)
    py = venv / "bin" / "python"
    subprocess.run([str(py), "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r",
                    str(tmp_path / "requirements.txt")], check=True, timeout=600)
    installed = subprocess.run([str(py), "-c", "import importlib.metadata as m; print(m.version('pydantic'))"],
                               capture_output=True, text=True, check=True).stdout.strip()
    assert installed == "2.11.7"
    proc = subprocess.Popen([str(py), str(tmp_path / "server.py")], env={"PATH": "/usr/bin:/bin", "MCP_HOST": "127.0.0.1"},
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.time() + 30
        while time.time() < deadline and proc.poll() is None:
            try:
                socket.create_connection(("127.0.0.1", port), 1).close()
                break
            except OSError:
                time.sleep(0.5)
        assert proc.poll() is None, proc.communicate(timeout=5)[1][-500:]

        async def call():
            from mcp import ClientSession
            from mcp.client.streamable_http import streamablehttp_client
            async with streamablehttp_client(f"http://127.0.0.1:{port}/mcp") as (r, w, _):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    tools = {t.name: t for t in (await session.list_tools()).tools}
                    return tools, await session.call_tool("get_order", {"order_id": "WO-42"})
        tools, res = asyncio.run(call())
        assert tools["get_order"].description == "Return a work order.\nInclude its scheduled date."
        assert json.loads(res.content[0].text)["received"] == {"order_id": "WO-42"}   # scaffold round trip
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_deploy_smoke_overrides_inherited_mcp_port(monkeypatch):
    import smoke

    monkeypatch.setenv("MCP_PORT", "not-a-port")
    monkeypatch.setattr(smoke, "results", [])
    smoke.check_deploy_builder()
    assert len(smoke.results) == 1
    result = smoke.results[0]
    assert result["check"] == "deploy builder"
    assert result["status"] == smoke.PASS, result["evidence"]
