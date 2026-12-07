.PHONY: install sync-plugin-mcp check-plugin-mcp check-admin-api lint test ui-install ui-lint ui-test ui-build check

install:
	uv sync --extra dev

sync-plugin-mcp:
	uv run python scripts/sync_plugin_mcp_proxy.py

check-plugin-mcp:
	uv run python scripts/sync_plugin_mcp_proxy.py --check

check-admin-api:
	uv run python scripts/export_openapi.py admin/openapi/admin.json --check
	uv run python scripts/export_source_type_forms.py admin/src/test/fixtures/sourceTypeForms.json --check

lint: check-plugin-mcp check-admin-api
	uv run lint-imports
	uv run ruff check src tests scripts/sync_plugin_mcp_proxy.py scripts/export_openapi.py scripts/export_source_type_forms.py scripts/provider_smoke.py scripts/compose_smoke.py scripts/smoke_env.py scripts/verify_image_tag.py

test:
	uv run pytest -q -n 4 --dist worksteal

ui-install:
	cd admin && npm ci

ui-lint:
	cd admin && npm run lint && npm run check:api

ui-test:
	cd admin && npm test

ui-build:
	cd admin && npm run build

check: lint test ui-lint ui-test ui-build
