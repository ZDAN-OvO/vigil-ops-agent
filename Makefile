.PHONY: init format lint test web-build web-test check-all
init:
	uv sync --group dev
format:
	uv run --frozen ruff check --select I --fix src tests hatch_build.py
	uv run --frozen ruff format src tests hatch_build.py
lint:
	uv run --frozen ruff check src tests hatch_build.py
	uv run --frozen ruff format --check src tests hatch_build.py
web-build:
	npm --prefix web ci --no-audit --no-fund
	npm --prefix web run build
web-test: web-build
	npm --prefix web test
	uv run --frozen python tests/web/check_styles.py
	uv run --frozen python tests/web/browser_cases.py
test: web-build
	uv run --frozen pytest

.PHONY: kb-lint kb-test kb-integration
kb-lint:
	cd knowledge && uv run --frozen ruff check src tests scripts
	cd knowledge && uv run --frozen ruff format --check src tests scripts
kb-test:
	cd knowledge && uv run --frozen pytest tests/unit tests/test_mcp_server.py tests/eval
kb-integration:
	cd knowledge && uv run --frozen pytest tests/integration
check-all: web-test
	$(MAKE) format
	$(MAKE) lint
	uv run --frozen pytest
