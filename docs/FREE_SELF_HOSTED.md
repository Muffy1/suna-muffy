# Running Kortix on free, open-source services

The stack can run without any paid API. `backend/.env.example` is already
configured for it, and `docker compose up -d` starts the free services
alongside the backend.

## Quick start

1. `cp backend/.env.example backend/.env`
2. Fill in the Supabase values and `DATABASE_URL`. Use Supabase's free cloud
   tier, or run the open-source stack locally with `npx supabase start`
   (its database URL is `postgresql://postgres:postgres@host.docker.internal:54322/postgres`
   from inside docker compose).
3. Generate an encryption key and set `MCP_CREDENTIAL_ENCRYPTION_KEY`:
   `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
4. Install [Ollama](https://ollama.com) and pull the model:
   `ollama pull qwen2.5:14b`. It needs about 10 GB of RAM or VRAM. For a
   smaller machine, set `MAIN_LLM_MODEL=ollama_chat/qwen2.5:7b`. If you'd
   rather not install it on the host, run
   `docker compose --profile ollama up -d` and set
   `OLLAMA_API_BASE=http://ollama:11434`.
5. For memory and thread search, also run `ollama pull nomic-embed-text`.
6. `docker compose up -d`
7. Check that everything works: `cd backend && make doctor ARGS="--api-url http://localhost:8000"`

## What replaces what

| Paid service | Free replacement | Setting |
| --- | --- | --- |
| Anthropic / Bedrock / OpenRouter (agent LLM) | Ollama, a local open-source model | `MAIN_LLM=ollama`, `OLLAMA_API_BASE`, `MAIN_LLM_MODEL` |
| OpenAI gpt-5-nano / gpt-4.1-mini (titles, file names, icons, categorization) | Same local Ollama model | Automatic with `MAIN_LLM=ollama` |
| Vision for image file naming | Optional local vision model | `OLLAMA_VISION_MODEL`; without it, a generic name is used |
| Tavily (web search) | SearXNG, self-hosted, included in compose | `SEARXNG_URL=http://searxng:8080` |
| Serper (image search) | SearXNG image search | `SEARXNG_URL` |
| Firecrawl (scraping) | Built-in scraper (httpx + BeautifulSoup), or self-hosted Firecrawl | Automatic when no `FIRECRAWL_API_KEY` is set; or `FIRECRAWL_URL` |
| OpenAI embeddings (memory, thread search) | Ollama embeddings (`nomic-embed-text`), padded to the database's 1536 dimensions | `MEMORY_EMBEDDING_PROVIDER=ollama`, `OLLAMA_EMBEDDING_MODEL` |
| Mailtrap (email) | Any SMTP server; Mailpit in compose catches mail locally | `SMTP_HOST`, `SMTP_PORT`, `SMTP_SECURITY` |
| Stripe (billing) | Not needed: credit checks are skipped | `ENV_MODE=local` |
| Langfuse cloud (tracing) | Self-hosted Langfuse, or off | `LANGFUSE_HOST`, or leave keys empty |
| Novu (notifications) | Off outside staging/production | none |
| Daytona cloud (sandbox) | Self-hosted Daytona (open source), or run without a sandbox | `DAYTONA_SERVER_URL`, `DAYTONA_API_KEY` |

The built-in scraper runs on the backend itself. It refuses URLs that point
at private, loopback, link-local or reserved addresses, so an agent can't
use it to reach internal services.

## Checking health and load

`backend/scripts/doctor.py` checks every dependency through the same code
paths the agent uses, and exits non-zero if anything fails:

```
make doctor ARGS="--api-url http://localhost:8000 --mcp-url http://localhost:8765/mcp"
```

It checks:
- config and Supabase;
- Redis read/write;
- that the Ollama model is pulled;
- a real LLM call, and a real tool call (agents need a tool-capable model);
- embeddings;
- SearXNG search and the scraper, including that internal addresses are refused;
- SMTP (add `--send-test-to you@example.com` to send a real message);
- the sandbox, an MCP server, and the running API.

Load test any path:

```
make stress TARGET=api N=2000 C=100 ARGS="--api-url http://localhost:8000"
make stress TARGET=search N=500 C=50
make stress TARGET=llm N=50 C=5
```

Each run reports throughput, p50/p95/max latency and the error rate. It
exits non-zero above 5% errors.

**Pick a tool-capable model.** LiteLLM only sends native tool calls to an
Ollama model whose prompt template declares tools (qwen2.5, llama3.1,
mistral-nemo do). Other models fall back to a JSON mode that breaks agents.
The doctor's "tool calling" check catches this.

## Live smoke test (Docker host)

```
cd backend && make smoke                                   # fresh project, removed afterwards
uv run python scripts/smoke.py --keep                      # leave it running; prints the cleanup command
uv run python scripts/smoke.py --no-up --project <name>    # read-only check of an existing stack
uv run python scripts/smoke.py --json > smoke.json         # one JSON document; human report on stderr
```

**Ownership.** Each run takes an exclusive claim on its project name. The
claim is a Docker network named `kortix-smoke-claim-<project>`, so two runs
with the same `--project` can't both manage it. The default project is fresh
for every run.

It refuses, changing nothing:
- a project that already has containers, networks or volumes;
- a volume named `<project>_*`;
- a run when the stack's host ports are already in use.

Cleanup removes the exact containers, networks and volumes that existed right
after this run's `up`, including after a partial `up`. It also removes
anonymous volumes those containers created after the claim. It removes
nothing, and reports FAIL, if:
- anything else appeared in the project;
- the claim was lost;
- an anonymous volume predates the claim or is shared with another container.

A crashed run leaves its claim network behind. Remove it with
`docker network rm kortix-smoke-claim-<project>` once no run is active.

**`--no-up`** never claims, starts, stops, pulls or removes anything.

**Checks**, each reporting how far it got:
- **compose readiness:** the same container is running, healthy, unrestarted, and answers an app-level probe after 8 seconds. Later checks use only that verified port; anything not verified is BLOCKED, and no localhost port is contacted.
- **SearXNG:** reachable, then a valid response, then a usable result. PASS needs a hit with an absolute public http(s) URL. Zero hits is reported as reachability only.
- **Ollama:** reachable, then a completed generation, then served locally (it must appear in `/api/ps`), then the instruction followed (it replies OK). It uses a bounded, non-thinking request: `num_predict` 32, `think` false, temperature 0. If the server rejects `think`, it retries once without it. Cloud models never count, and nothing is pulled.
- **deploy builder:** a scaffold round trip.

Exit codes: `0` pass, `1` fail, `2` blocked. Docker command timeouts are
reported as FAIL results, not crashes.

## Adding your own tools with MCP

Agents can use any MCP server reachable by URL, over streamable HTTP or SSE.
`backend/mcp_servers/example_tools.py` is a working starter server built
with the official MCP SDK, which is already a backend dependency:

```
cd backend && make mcp-example           # serves http://127.0.0.1:8765/mcp
make doctor ARGS="--only mcp --mcp-url http://127.0.0.1:8765/mcp"
```

Add a function decorated with `@mcp.tool()` and it becomes a tool. The
docstring is the description the model sees, and the type hints become the
JSON schema. In the UI, add it to an agent as a custom MCP server (HTTP) at
`http://host.docker.internal:8765/mcp`. Servers that only speak stdio need
an HTTP bridge in front of them.

## Research and deployment toolkits

Two MCP servers start with `docker compose up` and cost nothing to run.

**Research tools** (`research-mcp`, `http://research-mcp:8766/mcp`) use keyless public APIs:
- `arxiv_search`
- `openalex_search`, and `openalex_work` for citations and references
- `crossref_doi`, to verify citations
- `wikipedia_summary`
- `web_search`, through your SearXNG
- `fetch_page`, which refuses internal addresses

**Deploy tools** (`deploy-mcp`, `http://deploy-mcp:8767/mcp`) let an agent build things:
- `scaffold_mcp_server` generates a runnable MCP server from a tool spec, so agents can build new tools for agents;
- `scaffold_service` generates a FastAPI or static-site service;
- `generate_compose` and `generate_ci_workflow` generate Compose files and GitHub Actions workflows;
- `validate_compose` catches missing images, inline secrets, `:latest` tags, missing restart policies and healthchecks, and ports open on all interfaces.

### Ready-made agents

`backend/agent_templates/` has two agents you can import from the UI's agent import screen:

- **`research_assistant.json`:** searches, reads, verifies every citation through Crossref or OpenAlex, and writes a cited answer with a limitations note.
- **`deployment_engineer.json`:** scaffolds, validates, runs and proves a service or MCP server in the sandbox before reporting it done. It needs a sandbox.

During import, the app asks for each MCP server's URL. Use the compose URLs above, or `http://host.docker.internal:8766/mcp` and `:8767/mcp` when running the servers on the host (`make research-mcp`, `make deploy-mcp`).

## Self-healing watchdog

```
docker compose --profile selfheal up -d                 # every 5 minutes, in docker
cd backend && make watchdog ARGS="--once"               # one cycle, e.g. from cron
```

Each cycle runs the doctor checks. When a check fails, the watchdog applies a known fix and re-checks:
- if the Ollama chat model or embedding model is missing, it pulls it;
- `--fix "api=docker compose restart backend"` adds your own fix for a check.

The watchdog keeps a state file and learns from it:
- fixes that worked before are tried first;
- a fix that fails 3 times in a row is put on hold for 6 hours, and you get an alert to fix it by hand;
- you get one alert when a check starts failing and one when it recovers.

Alerts go to `WATCHDOG_ALERT_WEBHOOK` (ntfy.sh, Discord or Slack, all free) and/or `WATCHDOG_ALERT_EMAIL`. The watchdog never changes code by itself.

## Without a sandbox

The backend starts without a sandbox. The agent can still chat, search and
scrape; scraped pages are returned to it directly. Code execution, file
editing, the browser, and other sandbox tools are switched off until you
point `DAYTONA_SERVER_URL` at a self-hosted
[Daytona](https://github.com/daytonaio/daytona) and set its key.

## Features that still need a paid key

These are optional. Each one stays off, or reports that it isn't
configured, until you add its key:

- **Replicate:** image generation and editing, canvas AI, text-to-speech
- **Composio:** third-party app integrations and triggers
- **Exa, Apify, Vapi, Reality Defender:** individual optional tools
- **Semantic Scholar** (paper search) needs a key, but Semantic Scholar issues them for free

## Removed

The unused `e2b-code-interpreter`, `upstash-redis` and `freestyle` SDKs
were removed from the backend dependencies. Nothing imported them.
