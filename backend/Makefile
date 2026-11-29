.PHONY: verify check lint test-imports lint-fix doctor stress mcp-example research-mcp deploy-mcp watchdog smoke

verify:
	@echo "Running build verification..."
	@uv run python core/utils/scripts/verify_build.py

check: verify

lint:
	@echo "Running ruff linter..."
	@uv run ruff check core/

lint-fix:
	@echo "Running ruff linter with auto-fix..."
	@uv run ruff check --fix core/

test-imports:
	@echo "Testing critical imports..."
	@uv run python core/utils/scripts/check_imports.py

# Health check of every service the backend depends on. Extra flags via ARGS, e.g.
#   make doctor ARGS="--api-url http://localhost:8000 --mcp-url http://localhost:8765/mcp"
doctor:
	@uv run python scripts/doctor.py $(ARGS)

# Load test. TARGET is llm, search, scrape or api (api needs ARGS="--api-url ...")
#   make stress TARGET=api N=2000 C=100 ARGS="--api-url http://localhost:8000"
stress:
	@uv run python scripts/doctor.py --stress $${N:-100} --concurrency $${C:-10} --target $${TARGET:-search} $(ARGS)

# Starter MCP server with example tools (http://127.0.0.1:8765/mcp)
mcp-example:
	@uv run python mcp_servers/example_tools.py

# Free research tools for agents (arXiv, OpenAlex, Crossref, Wikipedia, SearXNG): http://127.0.0.1:8766/mcp
research-mcp:
	@MCP_PORT=8766 uv run python mcp_servers/research_tools.py

# Build-and-ship tools for agents (scaffold MCP servers/services, compose, CI): http://127.0.0.1:8767/mcp
deploy-mcp:
	@MCP_PORT=8767 uv run python mcp_servers/deploy_tools.py

# Self-healing watchdog. One cycle: make watchdog ARGS="--once"
#   make watchdog ARGS="--interval 300 --api-url http://localhost:8000 --alert-webhook https://ntfy.sh/your-topic"
watchdog:
	@uv run python scripts/watchdog.py $(ARGS)

# Live smoke test on a Docker host: compose readiness, real SearXNG search via the
# research MCP, local Ollama inference (model already on disk), deploy-builder
# round trip, in a fresh project that is removed afterwards. Exit 0 pass, 1 fail, 2 blocked.
#   make smoke ARGS="--keep --model qwen2.5:0.5b"
#   make smoke ARGS="--no-up --project <existing-project>"    # read-only
smoke:
	@uv run python scripts/smoke.py $(ARGS)
