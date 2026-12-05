# AGENTS.md

Start with [README.md](README.md) for what this service is. This file is what you need to
change it safely. Reference for every action is generated: `GET /docs` on a running server
and `GET /openapi.json`. Do not copy that content here or into the README.

## Commands

```bash
python3 -m venv .venv && ./.venv/bin/pip install -e '.[test,lint]'
./.venv/bin/python -m homelab.server        # needs .env, see GET /docs#urls; listens on SERVICE_HOST:SERVICE_PORT (default 0.0.0.0:8091)
./.venv/bin/python -m homelab.mcp_server    # stdio MCP; reads HOMELAB_FUNCTIONS_URL and HOMELAB_FUNCTIONS_TOKEN
scripts/verify                              # the same test and lint jobs CI runs; --job lint for one; --list
./.venv/bin/python .cursor/skills/verify-homelab-functions/verify.py   # drives the real process over HTTP and MCP without secrets
```

Before `git push` or `gh pr create` in a Cursor session the shared eng-gates hook runs
`scripts/verify` and checks the PR body with `scripts/check-pr-evidence --body-file`. Do not
edit `.cursor/hooks/*`; change feocco/eng-gates and sync. Fill in
`.github/pull_request_template.md`.

## Rules that are easy to get wrong

- The deployed server exposes only specific reusable actions. Never add a generic Home
  Assistant state, event or service-call route. Use `homelab.HomeAssistantWebSocketClient`
  in the caller's own process.
- Every protected `/v1` action is declared once in `ACCESS_VECTOR` (`homelab/access.py`) and
  needs a route, an OpenAPI operation, a `HomelabFunctionsClient` method, an MCP tool, a
  plugin skill entry and coverage in `tests/test_access_vector_parity.py`. That test fails
  when any of them drift.
- `/health`, `/docs`, `/openapi.json` are public and live in `PUBLIC_ENDPOINTS`, not the
  registry. `POST /v1/pebble` is the one HTTP-only action (`HTTP_ONLY_OPERATIONS`): no
  client method, no MCP tool.
- Never build custom auth. Humans sign in through Authentik at the proxy. Machine callers
  send `Authorization: Bearer $HOMELAB_FUNCTIONS_TOKEN`. Ring tokens authorize
  `POST /v1/pebble` only.
- Callers and their ledger conventions (group, tag, action prefix) live in `CONSUMERS`
  (`homelab/consumers.py`). The caller table in `docs/architecture.md` must equal
  `consumer_matrix_markdown()`.
- Pebble audio never leaves the host and is never logged. Do not log ring ids or
  transcripts. Missing webhook config archives the event and returns 200 `accepted`; a
  missing work pair never falls back to the personal webhook.
- This repo is public. No secrets, personal data, IPs or webhook URLs; read them from the
  environment.

## Data

Notification ledger, a SQLite file at `NOTIFICATION_LEDGER_PATH`, backed up nightly with
the host. Tables: `credit_provider_state`, `schema_migrations`, plus the notification and
feedback tables. Retention is indefinite. Only additive migrations are normal tier;
renaming, dropping or narrowing existing columns is major.

## Docs

- `README.md` carries no install, route or environment detail. Keep it that way.
- Change behavior and `docs/architecture.md` in the same PR.
- Keep `/docs` recipes for end-to-end workflows and docstrings for call-site usage.
- Deploys are owned by feocco/homelab-config. Do not describe deploy steps here.
