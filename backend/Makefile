.PHONY: verify check lint test-imports lint-fix doctor stress mcp-example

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
