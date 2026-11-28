#!/usr/bin/env python3
"""Self-healing watchdog for a Kortix deployment.

Runs the doctor checks on a schedule. When a check fails it applies a known
fix, re-checks, and alerts you if the problem persists. It keeps a small
state file so it learns from history:

  - a fix that worked before for a check is tried first next time;
  - a fix that keeps failing is put on hold (circuit breaker) instead of
    being retried forever, and you're alerted to fix it by hand;
  - you get one alert when a check starts failing and one when it recovers,
    not one every cycle.

Known fixes (all free; no code is changed automatically):
  llm server   pull the missing Ollama model through Ollama's own API
  embeddings   pull the missing Ollama embedding model
  any check    run a shell command you configure, e.g. restarting a service:
               --fix "api=docker compose restart backend"

Alerts: email over the configured SMTP (--alert-email; Mailpit locally) and/or
a webhook (--alert-webhook): ntfy.sh, Discord and Slack incoming webhooks are
all free.

    uv run python scripts/watchdog.py --once                     # one cycle (cron/CI)
    uv run python scripts/watchdog.py --interval 300 --api-url http://localhost:8000
    make watchdog ARGS="--interval 300 --alert-webhook https://ntfy.sh/my-kortix"
"""

import argparse
import asyncio
import json
import os
import shlex
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Awaitable, Callable, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import doctor  # noqa: E402  (scripts/doctor.py)

PASS, WARN, FAIL = doctor.PASS, doctor.WARN, doctor.FAIL
BREAKER_LIMIT = 3            # consecutive failed attempts before a fix is put on hold
BREAKER_COOLDOWN = 6 * 3600  # seconds before a held fix is tried again


# ----------------------------------------------------------------- state ---

class State:
    """Persistent memory of incidents and which fixes work."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.data = json.loads(path.read_text())
        except (OSError, ValueError):
            self.data = {}
        self.data.setdefault("checks", {})
        self.data.setdefault("fixes", {})
        self.data.setdefault("incidents", [])

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.path)

    def check(self, name: str) -> dict:
        return self.data["checks"].setdefault(name, {"status": None, "since": None, "fail_streak": 0})

    def fix(self, check: str, fix: str) -> dict:
        return self.data["fixes"].setdefault(f"{check}::{fix}", {
            "successes": 0, "failures": 0, "consecutive_failures": 0, "held_until": 0})

    def ordered_fixes(self, check: str, names: List[str]) -> List[str]:
        """Fixes that worked before come first; held fixes are skipped."""
        now = time.time()
        usable = [n for n in names if self.fix(check, n)["held_until"] <= now]
        return sorted(usable, key=lambda n: -self.fix(check, n)["successes"])

    def record_fix(self, check: str, fix: str, worked: bool) -> bool:
        """Record an attempt; returns True if this attempt tripped the breaker."""
        f = self.fix(check, fix)
        if worked:
            f["successes"] += 1
            f["consecutive_failures"] = 0
            return False
        f["failures"] += 1
        f["consecutive_failures"] += 1
        if f["consecutive_failures"] >= BREAKER_LIMIT:
            f["held_until"] = time.time() + BREAKER_COOLDOWN
            f["consecutive_failures"] = 0
            return True
        return False

    def log(self, **event):
        event["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.data["incidents"] = (self.data["incidents"] + [event])[-200:]


# ---------------------------------------------------------------- fixes ---

def _ollama_base(config) -> str:
    return (os.getenv("OLLAMA_API_BASE") or config.OLLAMA_API_BASE or "http://localhost:11434").rstrip("/")


async def pull_ollama_model(config, model: str, transport=None) -> str:
    import httpx
    async with httpx.AsyncClient(timeout=3600, transport=transport) as c:
        r = await c.post(f"{_ollama_base(config)}/api/pull", json={"model": model, "stream": False})
        r.raise_for_status()
        status = r.json().get("status", "")
    if status != "success":
        raise RuntimeError(f"ollama pull {model}: {status or 'no status'}")
    return f"pulled {model}"


def builtin_fixes(config, transport=None) -> Dict[str, Dict[str, Callable[[], Awaitable[str]]]]:
    fixes: Dict[str, Dict[str, Callable[[], Awaitable[str]]]] = {}
    if config.MAIN_LLM == "ollama":
        async def pull_main():
            from core.ai_models import model_manager
            model = model_manager.get_litellm_params(model_manager.resolve_model_id("kortix/basic"), messages=[])["model"]
            return await pull_ollama_model(config, model.split("/", 1)[1], transport)
        fixes["llm server"] = {"ollama-pull-model": pull_main}
    if (config.MEMORY_EMBEDDING_PROVIDER or "").lower() == "ollama":
        async def pull_embed():
            return await pull_ollama_model(config, config.OLLAMA_EMBEDDING_MODEL or "nomic-embed-text", transport)
        fixes["embeddings"] = {"ollama-pull-embedding-model": pull_embed}
    return fixes


def command_fix(cmd: str) -> Callable[[], Awaitable[str]]:
    async def run():
        proc = await asyncio.create_subprocess_exec(*shlex.split(cmd), stdout=subprocess.PIPE,
                                                    stderr=subprocess.STDOUT)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=300)
        if proc.returncode != 0:
            raise RuntimeError(f"`{cmd}` exited {proc.returncode}: {out.decode(errors='replace')[-300:]}")
        return f"ran `{cmd}`"
    return run


# --------------------------------------------------------------- alerts ---

class Alerter:
    def __init__(self, email: Optional[str], webhook: Optional[str], transport=None):
        self.email, self.webhook, self.transport = email, webhook, transport
        self.sent: List[str] = []

    async def send(self, title: str, body: str):
        self.sent.append(title)
        print(f"[watchdog] ALERT {title}: {body}", flush=True)
        if self.webhook:
            import httpx
            try:
                async with httpx.AsyncClient(timeout=15, transport=self.transport) as c:
                    if "discord.com" in self.webhook:
                        payload = {"content": f"**{title}**\n{body}"}
                    elif "hooks.slack.com" in self.webhook:
                        payload = {"text": f"*{title}*\n{body}"}
                    else:  # ntfy.sh and generic endpoints take plain text
                        await c.post(self.webhook, content=body.encode(), headers={"Title": title})
                        payload = None
                    if payload is not None:
                        await c.post(self.webhook, json=payload)
            except Exception as e:
                print(f"[watchdog] webhook alert failed: {e}", flush=True)
        if self.email:
            try:
                from core.services.email import EmailService
                svc = EmailService()
                if svc.enabled:
                    html = f"<h3>{title}</h3><pre>{body}</pre>"
                    await asyncio.get_running_loop().run_in_executor(
                        None, lambda: svc._deliver(svc.sender_email, svc.sender_name, self.email,
                                                   self.email, f"[Kortix watchdog] {title}", body, html, "alert"))
            except Exception as e:
                print(f"[watchdog] email alert failed: {e}", flush=True)


# ---------------------------------------------------------------- cycle ---

async def run_checks(checks: List[tuple]) -> Dict[str, doctor.Result]:
    return {name: await doctor.timed(name, fn) for name, fn in checks}


async def cycle(checks: List[tuple], fixes: Dict[str, Dict[str, Callable]], state: State,
                alerter: Alerter) -> Dict[str, str]:
    results = await run_checks(checks)
    by_name = dict(checks)
    final: Dict[str, str] = {}
    for name, res in results.items():
        if res.status == FAIL:
            for fix_name in state.ordered_fixes(name, list(fixes.get(name, {}))):
                try:
                    note = await fixes[name][fix_name]()
                    res = await doctor.timed(name, by_name[name])
                    worked = res.status != FAIL
                    note = f"{note}; re-check {res.status}"
                except Exception as e:
                    worked, note = False, f"{type(e).__name__}: {str(e)[:200]}"
                tripped = state.record_fix(name, fix_name, worked)
                state.log(check=name, fix=fix_name, worked=worked, note=note)
                print(f"[watchdog] fix {fix_name} for {name}: {'worked' if worked else 'failed'} ({note})", flush=True)
                if tripped:
                    await alerter.send(f"{name}: automatic fix on hold",
                                       f"{fix_name} failed {BREAKER_LIMIT} times in a row; paused for "
                                       f"{BREAKER_COOLDOWN // 3600}h. Last error: {note}")
                if worked:
                    break

        c = state.check(name)
        prev = c["status"]
        if res.status == FAIL:
            c["fail_streak"] += 1
            if prev != FAIL:
                c["since"] = time.time()
                await alerter.send(f"{name} is failing", res.detail)
        else:
            if prev == FAIL:
                state.log(check=name, recovered=True, after_cycles=c["fail_streak"])
                await alerter.send(f"{name} recovered", res.detail)
            c["fail_streak"] = 0
            c["since"] = None
        c["status"] = res.status
        c["detail"] = res.detail
        final[name] = res.status
    state.data["last_cycle"] = {"at": time.time(), "results": {n: asdict(r) for n, r in results.items()}}
    state.save()
    return final


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--once", action="store_true", help="run one cycle and exit (for cron)")
    p.add_argument("--interval", type=int, default=300, help="seconds between cycles")
    p.add_argument("--api-url", help="running backend to check, e.g. http://localhost:8000")
    p.add_argument("--mcp-url", help="an MCP server to keep an eye on")
    p.add_argument("--only", help="comma-separated checks to watch (default: all)")
    p.add_argument("--fix", action="append", default=[], metavar="CHECK=COMMAND",
                   help='extra fix: run COMMAND when CHECK fails, e.g. "api=docker compose restart backend"')
    p.add_argument("--alert-email", default=os.getenv("WATCHDOG_ALERT_EMAIL"))
    p.add_argument("--alert-webhook", default=os.getenv("WATCHDOG_ALERT_WEBHOOK"))
    p.add_argument("--state", default=os.getenv("WATCHDOG_STATE", str(Path.home() / ".kortix-watchdog.json")))
    args = p.parse_args()

    from core.utils.config import config
    dargs = SimpleNamespace(api_url=args.api_url, mcp_url=args.mcp_url, query="open source ai agents",
                            scrape_url="https://example.com/", send_test_to=None)
    checks = doctor.make_checks(config, dargs)
    if args.only:
        wanted = {n.strip() for n in args.only.split(",")}
        checks = [c for c in checks if c[0] in wanted]
    fixes = builtin_fixes(config)
    for spec in args.fix:
        check, _, cmd = spec.partition("=")
        if not cmd:
            p.error(f"--fix needs CHECK=COMMAND, got {spec!r}")
        fixes.setdefault(check.strip(), {})[f"command:{cmd.strip()}"] = command_fix(cmd.strip())

    state = State(Path(args.state))
    alerter = Alerter(args.alert_email, args.alert_webhook)

    async def loop():
        while True:
            final = await cycle(checks, fixes, state, alerter)
            failing = [n for n, s in final.items() if s == FAIL]
            print(f"[watchdog] {time.strftime('%H:%M:%S')} {len(final) - len(failing)}/{len(final)} ok"
                  + (f"; failing: {', '.join(failing)}" if failing else ""), flush=True)
            if args.once:
                return 1 if failing else 0
            await asyncio.sleep(args.interval)

    return asyncio.run(loop())


if __name__ == "__main__":
    sys.exit(main())
