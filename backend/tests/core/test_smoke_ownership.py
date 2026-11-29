"""scripts/smoke.py: ownership/cleanup must fail closed, ports must be verified,
and check grading must not overstate what was proven."""

import json
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import smoke  # noqa: E402

REAL_RUN_CHECKS = smoke.run_checks   # before the autouse fixture stubs it

LABEL = smoke.PROJECT_LABEL
CREATING = (["docker", "compose"], ["docker", "rm"], ["docker", "network", "rm"], ["docker", "volume", "rm"],
            ["docker", "network", "create"], ["docker", "volume", "create"], ["docker", "pull"])


class FakeDocker:
    """In-memory docker CLI: containers, networks, volumes with labels and a clock."""

    def __init__(self, available=True, fail_up_after=None, timeout_on=None):
        self.available, self.fail_up_after, self.timeout_on = available, fail_up_after, timeout_on
        self.clock = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.containers = {}   # id -> {"project", "service", "mounts": [...]}
        self.networks = {}     # name -> {"project", "labels", "created"}
        self.volumes = {}      # name -> {"project", "anonymous", "created"}
        self.log = []
        self.on_up = None      # hook(fake, project) to simulate interference

    def tick(self, seconds=1):
        self.clock += timedelta(seconds=seconds)
        return self.clock.strftime("%Y-%m-%dT%H:%M:%SZ")

    def add_volume(self, name, project=None, anonymous=False, created=None):
        self.volumes[name] = {"project": project, "anonymous": anonymous, "created": created or self.tick()}

    def add_project(self, project, services=("redis",)):
        for s in services:
            self.containers[f"{project}-{s}"] = {"project": project, "service": s, "mounts": []}
        self.add_volume(f"{project}_ollama_data", project)
        self.networks[f"{project}_default"] = {"project": project, "labels": {}, "created": self.tick()}

    def mutations(self):
        return [c for c in self.log if any(c[:len(p)] == p for p in CREATING)]

    def __call__(self, cmd, timeout):
        self.log.append(cmd)
        ok = lambda out="": subprocess.CompletedProcess(cmd, 0, out, "")
        err = lambda msg: subprocess.CompletedProcess(cmd, 1, "", msg)
        if not self.available:
            raise FileNotFoundError("docker")
        if self.timeout_on and cmd[:len(self.timeout_on)] == self.timeout_on:
            raise subprocess.TimeoutExpired(cmd, timeout)
        if cmd[:2] == ["docker", "info"]:
            return ok()
        filters = dict(a.split("=", 1) for a in cmd if "=" in a and not a.startswith("--"))
        proj = filters.get("label", "").removeprefix(f"{LABEL}=") or None
        if cmd[:3] == ["docker", "ps", "-aq"]:
            ids = [i for i, c in self.containers.items()
                   if (proj is None or c["project"] == proj)
                   and ("label" not in filters or f"{smoke.SERVICE_LABEL}=" not in " ".join(cmd) or
                        f"{smoke.SERVICE_LABEL}={c['service']}" in cmd)
                   and ("volume" not in filters or filters["volume"] in c["mounts"])]
            return ok("\n".join(ids))
        if cmd[:4] == ["docker", "network", "ls", "-q"]:
            return ok("\n".join(n for n, v in self.networks.items() if proj and v["project"] == proj))
        if cmd[:4] == ["docker", "volume", "ls", "-q"]:
            return ok("\n".join(n for n, v in self.volumes.items() if proj is None or v["project"] == proj))
        if cmd[:3] == ["docker", "network", "create"]:
            name = cmd[-1]
            if name in self.networks:
                return err(f"Error response from daemon: network with name {name} already exists")
            run_id = cmd[cmd.index("--label") + 1].split("=", 1)[1]
            self.networks[name] = {"project": None, "labels": {smoke.CLAIM_LABEL: run_id}, "created": self.tick()}
            return ok(name)
        if cmd[:3] == ["docker", "network", "inspect"]:
            n = self.networks.get(cmd[3])
            if not n:
                return err("Error: No such network")
            return ok(json.dumps([{"Name": cmd[3], "Created": n["created"].replace("Z", ".123456789Z"),
                                   "Labels": n["labels"]}]))
        if cmd[:3] == ["docker", "volume", "inspect"]:
            v = self.volumes[cmd[3]]
            labels = {smoke.ANON_LABEL: ""} if v["anonymous"] else ({LABEL: v["project"]} if v["project"] else {})
            return ok(json.dumps([{"Name": cmd[3], "CreatedAt": v["created"], "Labels": labels}]))
        if cmd[:2] == ["docker", "inspect"]:
            c = self.containers[cmd[2]]
            return ok(json.dumps([{"Id": cmd[2], "Mounts": [{"Type": "volume", "Name": m} for m in c["mounts"]]}]))
        if cmd[:2] == ["docker", "compose"]:
            project, action = cmd[3], cmd[6]
            assert action == "up", f"smoke must not run compose {action}"
            created = 0
            for s in cmd[8:]:
                if self.fail_up_after is not None and created >= self.fail_up_after:
                    return err("Error: port is already allocated")
                anon = f"anon-{project}-{s}"
                self.add_volume(anon, anonymous=True)
                cid = f"{project}-{s}"
                self.containers[cid] = {"project": project, "service": s,
                                        "mounts": [anon] + ([f"{project}_ollama_data"] if s == "ollama" else [])}
                created += 1
                if created == 1:
                    self.networks[f"{project}_default"] = {"project": project, "labels": {}, "created": self.tick()}
                    self.add_volume(f"{project}_ollama_data", project)
            if self.on_up:
                self.on_up(self, project)
            return ok()
        if cmd[:3] == ["docker", "rm", "-f"]:
            for i in cmd[3:]:
                self.containers.pop(i)
            return ok()
        if cmd[:3] == ["docker", "network", "rm"]:
            for i in cmd[3:]:
                self.networks.pop(i)
            return ok()
        if cmd[:3] == ["docker", "volume", "rm"]:
            for i in cmd[3:]:
                self.volumes.pop(i)
            return ok()
        raise AssertionError(f"unexpected docker command {cmd}")


@pytest.fixture(autouse=True)
def no_real_side_effects(monkeypatch):
    monkeypatch.setattr(smoke, "port_open", lambda port: False)
    calls = []
    monkeypatch.setattr(smoke, "run_checks", lambda docker, project, services, args: calls.append(project))
    return calls


def run(fake, *argv):
    return smoke.main(list(argv), docker=smoke.Docker(fake))


def by_check():
    return {r["check"]: r for r in smoke.results}


def owned_by(fake, project):
    return ([c for c, v in fake.containers.items() if v["project"] == project]
            + [n for n, v in fake.networks.items() if v["project"] == project]
            + [v for v, d in fake.volumes.items() if d["project"] == project or v.startswith(f"anon-{project}-")])


# ----------------------------------------------------------- ownership ---

def test_default_project_is_fresh_and_run_specific():
    a, b = smoke.new_project_name(), smoke.new_project_name()
    assert a != b and a.startswith("kortix-smoke-") and b.startswith("kortix-smoke-")


def test_refuses_existing_project_without_touching_it():
    fake = FakeDocker()
    fake.add_project("kept")
    before = json.dumps([fake.containers, fake.volumes, {k: v for k, v in fake.networks.items()}], default=str)
    assert run(fake, "--project", "kept") == 1
    ev = by_check()["project"]["evidence"]
    assert "refusing to manage resources this run didn't create" in ev and "1 containers, 1 networks, 1 volumes" in ev
    assert not any(c[:2] == ["docker", "compose"] or c[1] in ("rm",) or c[1:3] == ["volume", "rm"] for c in fake.log)
    assert json.dumps([fake.containers, fake.volumes, fake.networks], default=str) == before   # claim released too
    assert "cleanup" not in by_check()


def test_refuses_unlabelled_volume_with_project_prefix():
    fake = FakeDocker()
    fake.add_volume("mine_ollama_data")   # made by hand; compose would adopt it
    assert run(fake, "--project", "mine") == 1
    assert "mine_ollama_data" in by_check()["project"]["evidence"]
    assert "mine_ollama_data" in fake.volumes and smoke.claim_name("mine") not in fake.networks


def test_refuses_when_host_ports_are_busy(monkeypatch):
    monkeypatch.setattr(smoke, "port_open", lambda port: port == 11434)
    fake = FakeDocker()
    assert run(fake) == 1
    assert "host ports in use (ollama:11434)" in by_check()["project"]["evidence"]
    assert not any(c[:2] == ["docker", "compose"] for c in fake.log)


def test_success_removes_exactly_what_it_created(no_real_side_effects):
    fake = FakeDocker()
    fake.add_project("other")
    fake.add_volume("unrelated_volume")
    fake.add_volume("old-anon", anonymous=True)
    assert run(fake) == 0
    project = no_real_side_effects[0]
    assert by_check()["cleanup"]["status"] == "PASS"
    assert owned_by(fake, project) == []
    assert set(fake.volumes) == {"other_ollama_data", "unrelated_volume", "old-anon"}
    assert set(fake.containers) == {"other-redis"}
    assert set(fake.networks) == {"other_default"}                     # claim released
    assert not any(c[:2] == ["docker", "compose"] and "down" in c for c in fake.log)


def test_partial_up_failure_is_cleaned_up():
    fake = FakeDocker(fail_up_after=2)
    assert run(fake) == 1
    checks = by_check()
    assert checks["compose up"]["status"] == "FAIL" and "already allocated" in checks["compose up"]["evidence"]
    assert checks["cleanup"]["status"] == "PASS"
    assert fake.containers == {} and fake.networks == {} and fake.volumes == {}


def test_keep_leaves_resources_prints_command_and_releases_claim(no_real_side_effects):
    fake = FakeDocker()
    assert run(fake, "--keep") == 0
    project = no_real_side_effects[0]
    assert f"docker compose -p {project} --profile ollama down -v" in by_check()["cleanup"]["evidence"]
    assert owned_by(fake, project) and smoke.claim_name(project) not in fake.networks
    assert run(fake, "--project", project) == 1        # a later run naming it is refused
    assert owned_by(fake, project)


def test_same_explicit_project_cannot_be_managed_twice():
    fake = FakeDocker()
    first = smoke.ManagedProject(smoke.Docker(fake), "shared", ["redis"])
    first.start()
    second = smoke.ManagedProject(smoke.Docker(fake), "shared", ["redis"])
    with pytest.raises(smoke.Refused, match="Another smoke run may be using it"):
        second.start()
    assert not second.touched and second.cleanup() is None
    assert [c for c in fake.log if c[:2] == ["docker", "compose"]] == [
        ["docker", "compose", "-p", "shared", "--profile", "ollama", "up", "-d", "redis"]]   # only the first
    status, _ = first.cleanup()
    assert status == "PASS" and fake.containers == {} and fake.networks == {}


def test_stale_claim_fails_closed_with_instructions():
    fake = FakeDocker()
    fake.networks[smoke.claim_name("p")] = {"project": None, "labels": {smoke.CLAIM_LABEL: "crashed-run"}, "created": fake.tick()}
    assert run(fake, "--project", "p") == 1
    assert f"docker network rm {smoke.claim_name('p')}" in by_check()["project"]["evidence"]
    assert smoke.claim_name("p") in fake.networks   # someone else's claim is never removed


def test_foreign_resources_appearing_after_up_mean_nothing_is_removed(no_real_side_effects):
    fake = FakeDocker()
    m = smoke.ManagedProject(smoke.Docker(fake), "racy", ["redis", "ollama"])
    m.start()
    fake.containers["racy-intruder"] = {"project": "racy", "service": "x", "mounts": []}
    before = set(fake.containers) | set(fake.volumes)
    status, evidence = m.cleanup()
    assert status == "FAIL" and "removed nothing" in evidence and "1 containers not created by this run" in evidence
    assert set(fake.containers) | set(fake.volumes) == before
    assert smoke.claim_name("racy") not in fake.networks


def test_inherited_anonymous_volume_means_nothing_is_removed():
    fake = FakeDocker()
    fake.add_volume("inherited-anon", anonymous=True, created="2025-12-31T23:00:00Z")   # before the claim
    def inherit(f, project):
        f.containers[f"{project}-redis"]["mounts"].append("inherited-anon")
    fake.on_up = inherit
    m = smoke.ManagedProject(smoke.Docker(fake), "inh", ["redis"])
    m.start()
    status, evidence = m.cleanup()
    assert status == "FAIL" and "removed nothing" in evidence and "inherited-anon" in evidence
    assert "inherited-anon" in fake.volumes and "inh-redis" in fake.containers


def test_shared_anonymous_volume_means_nothing_is_removed():
    fake = FakeDocker()
    def share(f, project):
        f.containers["outsider"] = {"project": "elsewhere", "service": "x", "mounts": [f"anon-{project}-redis"]}
    fake.on_up = share
    m = smoke.ManagedProject(smoke.Docker(fake), "shr", ["redis"])
    m.start()
    status, evidence = m.cleanup()
    assert status == "FAIL" and "also used by 1 other containers" in evidence
    assert "anon-shr-redis" in fake.volumes


def test_lost_claim_means_nothing_is_removed():
    fake = FakeDocker()
    m = smoke.ManagedProject(smoke.Docker(fake), "lost", ["redis"])
    m.start()
    fake.networks[smoke.claim_name("lost")]["labels"][smoke.CLAIM_LABEL] = "someone-else"
    status, evidence = m.cleanup()
    assert status == "FAIL" and "lost the claim" in evidence and "lost-redis" in fake.containers
    assert smoke.claim_name("lost") in fake.networks   # not ours any more: left alone


def test_docker_timeout_is_a_structured_result():
    fake = FakeDocker(timeout_on=["docker", "compose"])
    assert run(fake) == 1
    r = by_check()["compose up"]
    assert r["status"] == "FAIL" and "timeout" in r["evidence"] and "timed out after 900s" in r["evidence"]
    assert by_check()["cleanup"]["status"] == "PASS"     # nothing was created; claim released
    assert fake.networks == {}


def test_no_up_is_read_only(no_real_side_effects):
    fake = FakeDocker()
    fake.add_project("live")
    before = json.dumps([fake.containers, fake.volumes, fake.networks], default=str)
    assert run(fake, "--no-up", "--project", "live") == 0
    assert no_real_side_effects == ["live"]
    assert fake.mutations() == []                            # no claim, up, rm
    assert json.dumps([fake.containers, fake.volumes, fake.networks], default=str) == before


def test_no_up_reports_missing_project():
    fake = FakeDocker()
    assert run(fake, "--no-up", "--project", "ghost") == 1
    assert "has no containers" in by_check()["project"]["evidence"]
    assert fake.mutations() == []


def test_missing_docker_is_blocked_cleanly_in_both_modes():
    for argv in ([], ["--no-up", "--project", "live"]):
        fake = FakeDocker(available=False)
        assert run(fake, *argv) == 2
        assert by_check()["docker"]["status"] == "BLOCKED"


# ---------------------------------------------------------- arguments ---

@pytest.mark.parametrize("argv,msg", [
    (["--no-up"], "pass its compose project with --project"),
    (["--no-up", "--project", "x", "--keep"], "--keep only applies"),
    (["--services", "redis,postgres"], "unknown services"),
    (["--services", ""], "selected no services"),
    (["--services", " , ,"], "selected no services"),
])
def test_argument_errors(argv, msg):
    with pytest.raises(smoke.UsageError, match=msg):
        smoke.parse_args(argv)


def test_empty_services_never_reaches_docker():
    fake = FakeDocker()
    assert run(fake, "--services", "") == 2 and fake.log == []


def test_services_are_deduplicated():
    assert smoke.parse_args(["--services", "redis, redis,ollama"]).services == ["redis", "ollama"]


# --------------------------------------------------------------- json ---

def test_json_is_one_document_on_stdout(capsys, no_real_side_effects):
    assert run(FakeDocker(), "--json") == 0
    out, err = capsys.readouterr()
    doc = json.loads(out)                                    # the whole stdout parses
    assert doc["exit_status"] == 0 and doc["mode"] == "managed" and doc["project"] == no_real_side_effects[0]
    assert doc["results"] == smoke.results and {"check", "status", "evidence"} == set(doc["results"][0])
    assert doc["summary"]["pass"] == 1
    assert "PASS     cleanup" in err and "kortix smoke:" in err   # human report preserved on stderr


def test_json_usage_error_and_timeout_are_documents(capsys):
    assert run(FakeDocker(), "--json", "--services", "") == 2
    doc = json.loads(capsys.readouterr().out)
    assert doc["exit_status"] == 2 and "selected no services" in doc["usage_error"]
    assert run(FakeDocker(timeout_on=["docker", "info"]), "--json") == 2
    doc = json.loads(capsys.readouterr().out)
    assert doc["results"][0]["check"] == "docker" and "timed out" in doc["results"][0]["evidence"]


def test_human_output_unchanged_without_json(capsys):
    run(FakeDocker())
    out, err = capsys.readouterr()
    assert "PASS     cleanup" in out and err == "" and not out.lstrip().startswith("{")


# ------------------------------------------------- verified ports only ---

class FlipDocker:
    """check_compose-facing fake: a container that changes (or stops answering)
    between the first probe and the stability re-check."""
    def __init__(self, second_id="c1", restarts=0):
        self.calls, self.second_id, self.restarts = 0, second_id, restarts
    def container_for(self, project, svc):
        self.calls += 1
        return "c1" if self.calls == 1 else self.second_id
    def inspect(self, cid):
        return {"Id": cid, "RestartCount": 0 if cid == "c1" and self.calls == 1 else self.restarts,
                "State": {"Status": "running"},
                "NetworkSettings": {"Ports": {"8080/tcp": [{"HostPort": "18888"}]}}}
    def logs_tail(self, cid):
        return ""


def test_port_not_used_when_container_changes(monkeypatch):
    smoke.results.clear()
    monkeypatch.setattr(smoke, "STABLE_SECONDS", 0)
    monkeypatch.setattr(smoke, "probe", lambda svc, port: True)
    assert smoke.check_compose(FlipDocker(second_id="c2"), "p", ["searxng"]) == {}
    assert smoke.results[-1]["status"] == "FAIL" and "changed during" in smoke.results[-1]["evidence"]


def test_port_not_used_when_second_probe_fails(monkeypatch):
    smoke.results.clear()
    monkeypatch.setattr(smoke, "STABLE_SECONDS", 0)
    answers = iter([True, False])
    monkeypatch.setattr(smoke, "probe", lambda svc, port: next(answers))
    assert smoke.check_compose(FlipDocker(), "p", ["searxng"]) == {}
    assert smoke.results[-1]["status"] == "FAIL"


def test_unverified_services_block_dependent_checks_without_localhost(monkeypatch):
    smoke.results.clear()
    touched = []
    monkeypatch.setattr(smoke, "check_compose", lambda d, p, s: {})        # nothing verified
    monkeypatch.setattr(smoke, "check_searxng", lambda *a: touched.append(a))
    monkeypatch.setattr(smoke, "check_ollama", lambda *a: touched.append(a))
    monkeypatch.setattr(smoke, "check_deploy_builder", lambda: None)
    monkeypatch.setattr(smoke, "http_json", lambda *a, **k: pytest.fail("contacted a service"))
    REAL_RUN_CHECKS(None, "p", ["searxng", "ollama"], SimpleNamespace(query="q", model=None))
    assert touched == []
    st = by_check()
    assert st["searxng search"]["status"] == st["ollama inference"]["status"] == "BLOCKED"
    assert "no localhost port was contacted" in st["searxng search"]["evidence"]


def test_verified_port_is_the_one_used(monkeypatch):
    seen = []
    monkeypatch.setattr(smoke, "check_compose", lambda d, p, s: {"searxng": 18888})
    monkeypatch.setattr(smoke, "check_searxng", lambda url, q: seen.append(url))
    monkeypatch.setattr(smoke, "check_deploy_builder", lambda: None)
    REAL_RUN_CHECKS(None, "p", ["searxng"], SimpleNamespace(query="q", model=None))
    assert seen == ["http://127.0.0.1:18888"]


# ------------------------------------------------------ check grading ---

def fake_search(monkeypatch, payload):
    @contextmanager
    def ep(script, env):
        yield "http://mcp"
    async def call(url, tool, args):
        return {}, SimpleNamespace(isError=False, content=[SimpleNamespace(text=json.dumps(payload))])
    monkeypatch.setattr(smoke, "entry_point", ep)
    monkeypatch.setattr(smoke, "mcp_call", call)
    monkeypatch.setattr(smoke, "http_json", lambda *a, **k: {"unresponsive_engines": [["duckduckgo", "HTTP connection error"]]})
    smoke.results.clear()
    smoke.check_searxng("http://127.0.0.1:18888", "q")
    return smoke.results[-1]


def test_search_pass_needs_usable_url(monkeypatch):
    r = fake_search(monkeypatch, {"results": [{"url": "https://example.org/a"}]})
    assert r["status"] == "PASS" and "usable hits: 1/1" in r["evidence"]
    for bad in ("/relative", "javascript:alert(1)", "http://localhost/x", "http://10.0.0.5/x", "", None):
        r = fake_search(monkeypatch, {"results": [{"url": bad}]})
        assert r["status"] == "FAIL" and "usable hits: 0/1" in r["evidence"], bad


def test_search_zero_hits_is_reachability_only(monkeypatch):
    r = fake_search(monkeypatch, {"results": []})
    assert r["status"] == "BLOCKED" and "reachability only" in r["evidence"] and "duckduckgo" in r["evidence"]


def test_search_invalid_response_fails(monkeypatch):
    for payload in ({"results": "nope"}, {"error": "SEARXNG_URL is not set"}, {"results": ["x"]}):
        r = fake_search(monkeypatch, payload)
        assert r["status"] == "FAIL" and "valid response: no" in r["evidence"]


calls = []


def fake_ollama(monkeypatch, tags, gen=None, ps=None, model=None):
    calls.clear()
    def http(url, data=None, timeout=30):
        if url.endswith("/api/tags"):
            return {"models": tags}
        if url.endswith("/api/generate"):
            assert data["stream"] is False and data["prompt"] == "Reply with exactly the word OK."
            assert data["options"] == {"num_predict": 32, "temperature": 0}
            calls.append(dict(data))
            if callable(gen):
                return gen(data)
            assert data["think"] is False
            return gen
        if url.endswith("/api/ps"):
            return {"models": ps or []}
        raise AssertionError(url)
    monkeypatch.setattr(smoke, "http_json", http)
    smoke.results.clear()
    smoke.check_ollama("http://127.0.0.1:11434", model)
    return smoke.results[-1]


LOCAL = {"name": "qwen2.5:0.5b", "size": 397821319}
DONE = {"model": "qwen2.5:0.5b", "response": "OK.", "done": True, "done_reason": "stop", "eval_count": 2}
LOADED = [{"name": "qwen2.5:0.5b", "size": 600000000}]


def test_ollama_pass_needs_every_stage(monkeypatch):
    r = fake_ollama(monkeypatch, [LOCAL], DONE, LOADED)
    assert r["status"] == "PASS"
    for stage in ("reachable: yes", "completed: yes", "served locally: yes", "instruction followed: yes"):
        assert stage in r["evidence"]


@pytest.mark.parametrize("gen,ps,stage", [
    ({**DONE, "done": False}, LOADED, "completed generation: no"),
    ({**DONE, "eval_count": 0}, LOADED, "completed generation: no"),
    (DONE, [], "served locally: no"),
    ({**DONE, "response": "Sure! Here is a poem."}, LOADED, "instruction followed: no"),
    ({**DONE, "response": "   "}, LOADED, "instruction followed: no"),
])
def test_ollama_stage_failures(monkeypatch, gen, ps, stage):
    r = fake_ollama(monkeypatch, [LOCAL], gen, ps)
    assert r["status"] == "FAIL" and stage in r["evidence"]


def test_ollama_reply_with_think_block_counts_only_the_answer(monkeypatch):
    r = fake_ollama(monkeypatch, [LOCAL], {**DONE, "response": "<think>hmm</think>\nok"}, LOADED)
    assert r["status"] == "PASS"


def test_cloud_models_never_count(monkeypatch):
    cloud = [{"name": "gpt-oss:120b-cloud", "remote_host": "https://ollama.com:443", "remote_model": "gpt-oss:120b"},
             {"name": "deepseek-v3.1:671b-cloud", "size": 0}]
    r = fake_ollama(monkeypatch, cloud)
    assert r["status"] == "BLOCKED" and "no local chat model" in r["evidence"] and "cloud models ignored" in r["evidence"]
    r = fake_ollama(monkeypatch, cloud, model="gpt-oss:120b-cloud")
    assert r["status"] == "FAIL" and "is a cloud model" in r["evidence"]
    r = fake_ollama(monkeypatch, [*cloud, LOCAL], DONE, LOADED)       # the local one is picked
    assert r["status"] == "PASS" and "qwen2.5:0.5b" in r["evidence"]


def test_model_selection_messages(monkeypatch):
    assert smoke.pick_model([{"name": "llama3.1:latest"}], "llama3.1")[0] == "llama3.1:latest"
    model, status, why = smoke.pick_model([LOCAL], "qwen2.5:14b")
    assert model is None and status == "BLOCKED" and why == "model qwen2.5:14b is not on disk (local: qwen2.5:0.5b)"
    r = fake_ollama(monkeypatch, [LOCAL], model="qwen2.5:14b")
    assert r["status"] == "BLOCKED" and "ollama pull qwen2.5:14b" in r["evidence"]


def test_parse_time_handles_docker_formats():
    a = smoke.parse_time("2026-11-29T00:57:52Z")
    assert a == smoke.parse_time("2026-11-29T00:57:52.123456789Z") == smoke.parse_time("2026-11-29T00:57:52+00:00")
    with pytest.raises(ValueError):
        smoke.parse_time("")


def test_host_port_comes_from_container_not_defaults():
    st = {"NetworkSettings": {"Ports": {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18888"}]}}}
    assert smoke.host_port(st, "searxng") == 18888
    assert smoke.host_port({"NetworkSettings": {"Ports": {}}}, "searxng") is None


def test_ollama_retries_once_without_think_when_rejected(monkeypatch):
    def gen(data):
        if "think" in data:
            raise smoke.HTTPStatusError(400, '{"error":"model does not support the think option"}')
        return DONE
    r = fake_ollama(monkeypatch, [LOCAL], gen, LOADED)
    assert r["status"] == "PASS" and "retried without it" in r["evidence"]
    assert [("think" in c) for c in calls] == [True, False]


def test_ollama_server_errors_are_not_hidden(monkeypatch):
    def gen(data):
        raise smoke.HTTPStatusError(500, '{"error":"llama runner process has terminated: out of memory"}')
    r = fake_ollama(monkeypatch, [LOCAL], gen, LOADED)
    assert r["status"] == "FAIL" and "HTTP 500" in r["evidence"] and "out of memory" in r["evidence"]
    assert len(calls) == 1                                   # no retry for other errors
    def gen400(data):
        raise smoke.HTTPStatusError(400, '{"error":"invalid options: num_ctx"}')
    r = fake_ollama(monkeypatch, [LOCAL], gen400, LOADED)
    assert r["status"] == "FAIL" and "invalid options" in r["evidence"] and len(calls) == 1


def test_ollama_empty_answer_at_token_limit_is_reported(monkeypatch):
    r = fake_ollama(monkeypatch, [LOCAL], {**DONE, "response": "", "done_reason": "length", "eval_count": 32}, LOADED)
    assert r["status"] == "FAIL" and "used all 32 tokens of num_predict" in r["evidence"]


def test_http_json_keeps_server_error_body():
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = b'{"error":"model requires more system memory"}'
            self.send_response(500)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.handle_request, daemon=True).start()
    with pytest.raises(smoke.HTTPStatusError) as e:
        smoke.http_json(f"http://127.0.0.1:{srv.server_address[1]}/api/generate", {"x": 1})
    assert e.value.status == 500 and "more system memory" in e.value.body
    srv.server_close()


# --------------------------------------------- final review boundaries ---

def test_anonymous_volume_from_same_second_as_claim_is_never_removed():
    fake = FakeDocker()
    same_second = (fake.clock + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")   # the claim's tick
    fake.add_volume("same-second-anon", anonymous=True, created=same_second)   # the claim gets this second too
    def inherit(f, project):
        f.containers[f"{project}-redis"]["mounts"].append("same-second-anon")
    fake.on_up = inherit
    m = smoke.ManagedProject(smoke.Docker(fake), "tie", ["redis"])
    m.start()
    assert smoke.parse_time(same_second) == m.claim_time.replace(microsecond=0)   # a timestamp can't tell them apart
    status, evidence = m.cleanup()
    assert status == "FAIL" and "already present before this run" in evidence and "removed nothing" in evidence
    assert "same-second-anon" in fake.volumes


def test_cleanup_never_deletes_a_baseline_volume_even_if_owned_says_so():
    fake = FakeDocker()
    m = smoke.ManagedProject(smoke.Docker(fake), "base", ["redis"])
    m.start()
    fake.add_volume("pre-existing")             # pretend snapshot logic went wrong
    m.baseline_volumes.add("pre-existing")
    m.owned["anon"].add("pre-existing")
    status, _ = m.cleanup()
    assert status == "PASS" and "pre-existing" in fake.volumes


class CountingFlip(FlipDocker):
    pass


@pytest.mark.parametrize("second_id,port2", [("c2", "18888"), ("c1", "19999")])
def test_identity_change_is_detected_before_any_second_probe(monkeypatch, second_id, port2):
    smoke.results.clear()
    monkeypatch.setattr(smoke, "STABLE_SECONDS", 0)
    probes = []
    monkeypatch.setattr(smoke, "probe", lambda svc, port: probes.append(port) or True)
    d = FlipDocker(second_id=second_id)
    real_inspect = d.inspect
    def inspect(cid):
        st = real_inspect(cid)
        if d.calls > 1:
            st["NetworkSettings"]["Ports"]["8080/tcp"][0]["HostPort"] = port2
        return st
    d.inspect = inspect
    assert smoke.check_compose(d, "p", ["searxng"]) == {}
    assert probes == [18888]                          # the replacement was never contacted
    assert "not probed again" in smoke.results[-1]["evidence"]


def test_generate_response_must_name_the_model(monkeypatch):
    missing = {k: v for k, v in DONE.items() if k != "model"}
    r = fake_ollama(monkeypatch, [LOCAL], missing, LOADED)
    assert r["status"] == "FAIL" and "completed generation: no" in r["evidence"] and "model=None" in r["evidence"]
    r = fake_ollama(monkeypatch, [LOCAL], {**DONE, "model": "llama3.1:8b"}, LOADED)
    assert r["status"] == "FAIL" and "expected 'qwen2.5:0.5b'" in r["evidence"]


def test_malformed_fields_fail_one_check_and_the_rest_still_run(monkeypatch):
    smoke.results.clear()
    ran = []
    monkeypatch.setattr(smoke, "check_compose", lambda d, p, s: {"searxng": 18888, "ollama": 11434})
    monkeypatch.setattr(smoke, "check_searxng", lambda url, q: (_ for _ in ()).throw(KeyError("url")))
    def http(url, data=None, timeout=30):
        if url.endswith("/api/tags"):
            return {"models": [LOCAL]}
        return {**DONE, "eval_count": "lots"}       # not a number
    monkeypatch.setattr(smoke, "http_json", http)
    monkeypatch.setattr(smoke, "check_deploy_builder", lambda: ran.append("deploy"))
    REAL_RUN_CHECKS(None, "p", ["searxng", "ollama"], SimpleNamespace(query="q", model=None))
    st = by_check()
    assert st["searxng search"]["status"] == "FAIL" and "malformed" in st["searxng search"]["evidence"]
    assert st["ollama inference"]["status"] == "FAIL" and "ValueError" in st["ollama inference"]["evidence"]
    assert ran == ["deploy"]


def test_malformed_search_fields_are_a_failure_not_a_crash(monkeypatch):
    for payload in ({"results": [{"url": {"href": "https://x.org"}}]}, {"results": [{"url": 42}]},
                    {"results": None}, []):
        r = fake_search(monkeypatch, payload)
        assert r["status"] == "FAIL", payload


def test_malformed_inspect_data_fails_that_service_only(monkeypatch):
    smoke.results.clear()
    monkeypatch.setattr(smoke, "STABLE_SECONDS", 0)
    monkeypatch.setattr(smoke, "probe", lambda svc, port: True)

    class Bad(FlipDocker):
        def inspect(self, cid):
            return {"Id": cid, "RestartCount": 0, "State": {"Status": "running"},
                    "NetworkSettings": {"Ports": {"6379/tcp": [{"HostPort": "not-a-port"}],
                                                  "8080/tcp": [{"HostPort": "18888"}]}}}
        def container_for(self, project, svc):
            return f"{svc}-id"
    ports = smoke.check_compose(Bad(), "p", ["redis", "searxng"])
    st = by_check()
    assert st["compose:redis"]["status"] == "FAIL" and "malformed" in st["compose:redis"]["evidence"]
    assert st["compose:searxng"]["status"] == "PASS" and ports == {"searxng": 18888}
