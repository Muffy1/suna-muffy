"""scripts/smoke.py must only ever manage compose resources it created."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import smoke  # noqa: E402

LABEL = smoke.PROJECT_LABEL
MUTATING = ("up", "down", "rm", "pull", "create", "start", "stop", "restart", "kill")


class FakeDocker:
    """In-memory docker CLI: containers/networks/volumes with project labels."""

    def __init__(self, available=True, fail_up_after=None):
        self.available = available
        self.fail_up_after = fail_up_after   # create N resources, then fail `up`
        self.containers = {}                 # id -> project
        self.networks = {}
        self.volumes = {}                    # name -> project label or None
        self.anonymous = set()               # volume names with the anonymous label
        self.mounts = {}                     # container id -> [volume names]
        self.log = []

    # helpers for tests
    def add_project(self, project, containers=("c1",), volumes=("ollama_data",), networks=("default",)):
        for c in containers:
            self.containers[f"{project}-{c}"] = project
        for v in volumes:
            self.volumes[f"{project}_{v}"] = project
        for n in networks:
            self.networks[f"{project}_{n}"] = project

    def mutations(self):
        return [c for c in self.log if any(w in c[1:4] for w in MUTATING)]

    # the runner
    def __call__(self, cmd, timeout):
        self.log.append(cmd)
        ok = lambda out="": subprocess.CompletedProcess(cmd, 0, out, "")
        if not self.available:
            raise FileNotFoundError("docker")
        if cmd[:2] == ["docker", "info"]:
            return ok()
        prefix = f"label={LABEL}="
        flt = {a[len(prefix):] for a in cmd if a.startswith(prefix)}
        proj = next(iter(flt), None)
        if cmd[:3] == ["docker", "ps", "-aq"]:
            return ok("\n".join(i for i, p in self.containers.items() if p == proj))
        if cmd[:4] == ["docker", "network", "ls", "-q"]:
            return ok("\n".join(i for i, p in self.networks.items() if p == proj))
        if cmd[:4] == ["docker", "volume", "ls", "-q"]:
            vols = [n for n, p in self.volumes.items() if proj is None or p == proj]
            return ok("\n".join(vols))
        if cmd[:2] == ["docker", "inspect"]:
            cid = cmd[2]
            return ok(json.dumps([{"Id": cid, "Mounts": [{"Type": "volume", "Name": v} for v in self.mounts.get(cid, [])]}]))
        if cmd[:3] == ["docker", "volume", "inspect"]:
            name = cmd[3]
            labels = {"com.docker.volume.anonymous": ""} if name in self.anonymous else {LABEL: self.volumes.get(name)}
            return ok(json.dumps([{"Name": name, "Labels": labels}]))
        if cmd[:2] == ["docker", "compose"]:
            project, action = cmd[3], cmd[6]
            if action == "up":
                made = [("containers", f"{project}-{s}") for s in cmd[8:]] + \
                       [("networks", f"{project}_default"), ("volumes", f"{project}_ollama_data")]
                for i, (kind, name) in enumerate(made):
                    if self.fail_up_after is not None and i >= self.fail_up_after:
                        return subprocess.CompletedProcess(cmd, 1, "", "Error: port is already allocated")
                    getattr(self, kind)[name] = project
                    if kind == "containers":   # each image VOLUME becomes an unlabelled anonymous volume
                        anon = f"anon-{name}"
                        self.volumes[anon] = None
                        self.anonymous.add(anon)
                        self.mounts[name] = [anon] + ([f"{project}_ollama_data"] if name.endswith("ollama") else [])
                return ok()
            if action == "down":   # like compose: containers + networks, not volumes (no -v)
                self.containers = {i: p for i, p in self.containers.items() if p != project}
                self.networks = {i: p for i, p in self.networks.items() if p != project}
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


def test_default_project_is_fresh_and_run_specific():
    a, b = smoke.new_project_name(), smoke.new_project_name()
    assert a != b and a.startswith("kortix-smoke-") and b.startswith("kortix-smoke-")


def test_refuses_existing_project_without_touching_it():
    fake = FakeDocker()
    fake.add_project("kept")   # e.g. left by an earlier --keep run, with model data
    before = (dict(fake.containers), dict(fake.volumes), dict(fake.networks))
    assert run(fake, "--project", "kept") == 1
    ev = by_check()["project"]["evidence"]
    assert "refusing to manage resources this run didn't create" in ev
    assert "1 containers, 1 networks, 1 volumes" in ev     # found via the project label
    assert fake.mutations() == []                          # no up, down or rm at all
    assert (fake.containers, fake.volumes, fake.networks) == before
    assert "cleanup" not in by_check()                     # nothing created, nothing to clean


def test_refuses_unlabelled_volume_with_project_prefix():
    fake = FakeDocker()
    fake.volumes["mine_ollama_data"] = None    # made by hand; compose would adopt it
    assert run(fake, "--project", "mine") == 1
    assert "mine_ollama_data" in by_check()["project"]["evidence"]
    assert fake.mutations() == [] and "mine_ollama_data" in fake.volumes


def test_refuses_when_host_ports_are_busy(monkeypatch):
    monkeypatch.setattr(smoke, "port_open", lambda port: port == 11434)
    fake = FakeDocker()
    assert run(fake) == 1
    assert "host ports in use (ollama:11434)" in by_check()["project"]["evidence"]
    assert fake.mutations() == []


def test_success_removes_only_what_it_created(no_real_side_effects):
    fake = FakeDocker()
    fake.add_project("other")                       # someone else's stack
    fake.volumes["unrelated_volume"] = None
    fake.volumes["old-anon"] = None              # anonymous volume from before this run
    fake.anonymous.add("old-anon")
    assert run(fake) == 0
    project = no_real_side_effects[0]
    cleanup = by_check()["cleanup"]
    assert cleanup["status"] == "PASS" and project in cleanup["evidence"]
    assert all(p != project for p in [*fake.containers.values(), *fake.networks.values(), *fake.volumes.values()])
    assert set(fake.volumes) == {"other_ollama_data", "unrelated_volume", "old-anon"}   # only ours went
    assert "other-c1" in fake.containers and "other_default" in fake.networks
    # it never asked compose to delete volumes wholesale
    assert not any("-v" in c or "--volumes" in c for c in fake.log if c[:2] == ["docker", "compose"])
    removed = {v for c in fake.log if c[:3] == ["docker", "volume", "rm"] for v in c[3:]}
    assert removed == {f"{project}_ollama_data", *(f"anon-{project}-{s}" for s in smoke.SERVICES)}


def test_partial_up_failure_is_cleaned_up():
    fake = FakeDocker(fail_up_after=2)              # two containers made, then `up` fails
    assert run(fake) == 1
    checks = by_check()
    assert checks["compose up"]["status"] == "FAIL" and "already allocated" in checks["compose up"]["evidence"]
    assert checks["cleanup"]["status"] == "PASS"
    assert fake.containers == {} and fake.networks == {} and fake.volumes == {}


def test_keep_leaves_resources_and_prints_cleanup_command(no_real_side_effects):
    fake = FakeDocker()
    assert run(fake, "--keep") == 0
    project = no_real_side_effects[0]
    ev = by_check()["cleanup"]["evidence"]
    assert f"docker compose -p {project} --profile ollama down -v" in ev
    assert any(p == project for p in fake.volumes.values())
    assert not any(c[6:7] == ["down"] for c in fake.log if c[:2] == ["docker", "compose"])
    # a later run that names the kept project is refused, so its data survives
    assert run(fake, "--project", project) == 1
    assert any(p == project for p in fake.volumes.values())


def test_no_up_is_read_only(no_real_side_effects):
    fake = FakeDocker()
    fake.add_project("live")
    before = (dict(fake.containers), dict(fake.volumes), dict(fake.networks))
    assert run(fake, "--no-up", "--project", "live") == 0
    assert no_real_side_effects == ["live"]
    assert fake.mutations() == []
    assert (fake.containers, fake.volumes, fake.networks) == before
    assert "cleanup" not in by_check()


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


@pytest.mark.parametrize("argv,msg", [
    (["--no-up"], "pass its compose project with --project"),
    (["--no-up", "--project", "x", "--keep"], "--keep only applies"),
    (["--services", "redis,postgres"], "unknown services"),
])
def test_argument_errors(argv, msg, capsys):
    with pytest.raises(SystemExit) as e:
        smoke.parse_args(argv)
    assert e.value.code == 2 and msg in capsys.readouterr().err


def test_pick_model_messages():
    assert smoke.pick_model(["qwen2.5:0.5b", "nomic-embed-text:latest"], None) == ("qwen2.5:0.5b", "")
    assert smoke.pick_model(["llama3.1:latest"], "llama3.1") == ("llama3.1:latest", "")
    model, why = smoke.pick_model(["qwen2.5:0.5b"], "qwen2.5:14b")
    assert model is None and why == "model qwen2.5:14b is not on disk (local: qwen2.5:0.5b)"
    assert smoke.pick_model(["nomic-embed-text:latest"], None) == (None, "no chat model is on disk (local: nomic-embed-text:latest)")


def test_missing_model_blocked_message(monkeypatch):
    smoke.results.clear()
    monkeypatch.setattr(smoke, "http_json", lambda url, *a, **k: {"models": [{"name": "qwen2.5:0.5b"}]})
    smoke.check_ollama("http://127.0.0.1:11434", "qwen2.5:14b")
    r = smoke.results[-1]
    assert r["status"] == "BLOCKED"
    assert "model qwen2.5:14b is not on disk" in r["evidence"] and "ollama pull qwen2.5:14b" in r["evidence"]


def test_host_port_comes_from_container_not_defaults():
    st = {"NetworkSettings": {"Ports": {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18888"}]}}}
    assert smoke.host_port(st, "searxng") == 18888
    assert smoke.host_port({"NetworkSettings": {"Ports": {}}}, "searxng") is None
    json.dumps(st)  # plain data
