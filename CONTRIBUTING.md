# Contributing

Thanks for helping improve Apive. The project is young, so the best
contributions are small, well-tested, and easy to review.

## Development Setup

```bash
git clone https://github.com/dodo-labs-ai/apive.git
cd apive
make install ui-install
```

Copy `.env.example` to `.env` for local overrides. Never commit `.env`,
`.env.test`, local databases, transcript exports, or source-system credentials.

## Before You Open A PR

Run the checks that match the files you changed, or all of them with
`make check`:

```bash
make lint
make test
make ui-lint
make ui-test
make ui-build
```

CI runs the same `make lint` and `make test` on every pull request; they
include the provider request contract tests. CI also checks the lock file and
the build, and runs the admin UI checks and end-to-end tests.

Some changes also need a check that reaches real providers or a real Docker
install, which CI cannot run. Run the ones your change calls for and paste
their output into the PR:

| Your change touches | Also run |
| --- | --- |
| The LiteLLM version, `src/apive/llm/transport.py`, `src/apive/llm/providers.py`, or adds a provider or route | `uv run python scripts/provider_smoke.py` |
| The Dockerfile, Compose files, database migrations, startup, or configuration defaults | `scripts/compose_smoke.sh` |

A change that fits several rows needs every check they name. A release runs
`provider_smoke.py` and `compose_smoke.sh`, as
[the release guide](docs/releasing-python-distribution.md) states.

On `main`, `compose.yaml` names the image tag `dev-${COMPOSE_PROJECT_NAME}`, which
is never published, so `docker compose up` builds your checkout. Use
`docker compose up --build` after you change the source, because Compose reuses
an image it already has. Give a second checkout its own `--project-name`: it then
gets its own containers, volume and images, and in the same project it shares all
three. `compose_smoke.sh` always tests the source tree: it builds the checkout
under image names of its own, and only a release commit names a published tag.

### Provider keys for the smoke scripts

`provider_smoke.py` checks OpenRouter, OpenAI and Anthropic when you have their
keys, and a local Ollama when it answers, and reports the rest as skipped. Add
any other LiteLLM route with `--litellm-route`, with `--endpoint` when it needs
one and `--kind embedding` for an embedding model.
`compose_smoke.sh` configures the embedding model through its provider, as
Settings does; the open-source edition uses no other model. By default it uses
OpenRouter when `OPENROUTER_API_KEY` is set, or a local Ollama with
`--ollama`. Name another provider with `--embedding-provider`, and its model,
base URL and key variable with `--embedding-model`, `--embedding-endpoint` and
`--embedding-key-env`; a key is read from `<PROVIDER>_API_KEY` unless you name
another variable. For example, an embedding model behind an OpenAI-compatible
endpoint:

```bash
scripts/compose_smoke.sh --embedding-provider openai_compatible \
  --embedding-endpoint https://llm.example.com/v1 --embedding-model my-model \
  --embedding-key-env MY_LLM_API_KEY
```

Without a provider, the smoke skips the model step and syncs and searches by
keywords, and your pull request should say so. `scripts/compose_smoke.sh --help`
lists each provider's default model. Keep your keys in one file instead of
exporting them in every terminal:

```bash
cp .env.test.example .env.test
```

Then fill in the keys you have. Git ignores `.env.test`, and both scripts read
it on start; a variable exported in your shell takes precedence. Keep these
keys out of `.env`, which configures the Apive you run.

For agent plugin changes, also run the focused Python tests:

```bash
uv run pytest tests/client/test_hook_adapter.py tests/client/test_workspace_bindings.py tests/client/test_mcp_workspace_contract.py -q
```

### MCP proxy integration copies

Edit only `src/apive/client/plugin_mcp_proxy.py`. The Codex and Claude Code plugin
copies are generated delivery artifacts so each marketplace package can start
standalone with system Python. Refresh both copies after a canonical change:

```bash
make sync-plugin-mcp
```

`make lint` and CI run the same `--check` validation and fail if either
generated copy differs from the canonical source.

## Code Layout

- `src/apive/` keeps at its root only the entry points (`main`, the CLI, and
  `runtime`, the wiring) and the foundations every layer may import (`config`,
  `models`, `release`, `system_proxy`, `diagnostics`). Every other module
  belongs to a subpackage: `sources` for what all Source types share, `client`
  for what runs in an agent client or the CLI, `modules` for the seams a module
  plugs into, and the layers and connector packages for the rest.
- `tests/` mirrors the package: the tests of `apive.<package>` live in
  `tests/<package>/`, and the tests of a root module at `tests/` itself.
  `tests/contracts/` holds the suites every adapter of a contract runs,
  `tests/scripts/` the tests of the scripts, compose file and packaging,
  `tests/support/` the fixture and fake modules the tests share, and
  `tests/fixtures/` their data files. Each directory is a package, so two test
  files may share a name.

## Design Principles

- Keep client adapters thin. The hook adds static usage guidance, and the MCP
  proxy forwards tool calls; neither captures sessions.
- Keep package generation, derivation and source sync inside
  the service.
- Prefer clear ownership boundaries over fallback paths that bypass the owning
  service.
- Add tests where behavior changes. Keep docs in sync with public workflows.

## Pull Request Checklist

- The change is scoped and described in the PR body.
- Tests or verification commands are listed.
- User-facing behavior is documented when relevant.
- No generated caches, local databases, private URLs, or credentials are
  included.
