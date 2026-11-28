# Running Kortix on free, open-source services

The stack can run without any paid API. `backend/.env.example` is already
configured for it, and `docker compose up -d` starts the free services
alongside the backend.

## Quick start

1. `cp backend/.env.example backend/.env`
2. Fill in the Supabase values. Use Supabase's free cloud tier, or run the
   open-source stack locally with `npx supabase start`.
3. Generate an encryption key and set `MCP_CREDENTIAL_ENCRYPTION_KEY`:
   `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
4. Install [Ollama](https://ollama.com) and pull the model:
   `ollama pull qwen2.5:14b`. It needs about 10 GB of RAM or VRAM. For a
   smaller machine, set `MAIN_LLM_MODEL=ollama_chat/qwen2.5:7b`. If you'd
   rather not install it on the host, run
   `docker compose --profile ollama up -d` and set
   `OLLAMA_API_BASE=http://ollama:11434`.
5. `docker compose up -d`

## What replaces what

| Paid service | Free replacement | Setting |
| --- | --- | --- |
| Anthropic / Bedrock / OpenRouter (agent LLM) | Ollama, a local open-source model | `MAIN_LLM=ollama`, `OLLAMA_API_BASE`, `MAIN_LLM_MODEL` |
| OpenAI gpt-5-nano / gpt-4.1-mini (titles, file names, icons, categorization) | Same local Ollama model | Automatic with `MAIN_LLM=ollama` |
| Vision for image file naming | Optional local vision model | `OLLAMA_VISION_MODEL`; without it, a generic name is used |
| Tavily (web search) | SearXNG, self-hosted, included in compose | `SEARXNG_URL=http://searxng:8080` |
| Serper (image search) | SearXNG image search | `SEARXNG_URL` |
| Firecrawl (scraping) | Built-in scraper (httpx + BeautifulSoup), or self-hosted Firecrawl | Automatic when no `FIRECRAWL_API_KEY` is set; or `FIRECRAWL_URL` |
| Mailtrap (email) | Any SMTP server; Mailpit in compose catches mail locally | `SMTP_HOST`, `SMTP_PORT`, `SMTP_SECURITY` |
| Stripe (billing) | Not needed: credit checks are skipped | `ENV_MODE=local` |
| Langfuse cloud (tracing) | Self-hosted Langfuse, or off | `LANGFUSE_HOST`, or leave keys empty |
| Novu (notifications) | Off outside staging/production | none |
| Daytona cloud (sandbox) | Self-hosted Daytona (open source), or run without a sandbox | `DAYTONA_SERVER_URL`, `DAYTONA_API_KEY` |

The built-in scraper runs on the backend itself. It refuses URLs that point
at private, loopback, link-local or reserved addresses, so an agent can't
use it to reach internal services.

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
