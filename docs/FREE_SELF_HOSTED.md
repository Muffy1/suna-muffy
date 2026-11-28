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
