# AGENTS.md

homelab-functions is a broker with a fixed list of named actions (notifications, feedback,
catalog, workflow reports, PR reviews, catch-up, credits, and one HTTP-only Pebble relay).
This file is the one technical document for the repo. Every action is described by the
running service: `GET /docs` for people, `GET /openapi.json` and `GET /llms.txt` for
machines. All three are generated from `ACCESS_VECTOR`. Never copy action lists, parameters or
routes into Markdown.

## Run

```bash
python3 -m venv .venv
./.venv/bin/pip install -e '.[test,lint]'
./.venv/bin/python -m homelab.server        # listens on SERVICE_HOST:SERVICE_PORT, default 0.0.0.0:8091
./.venv/bin/python -m homelab.mcp_server    # stdio MCP server
```

The server reads `.env`. The variables are listed on `GET /docs#urls`, plus `HA_URL`,
`HA_LONG_LIVED_TOKEN`, `HA_NOTIFY_JOE_SERVICE`, `HA_NOTIFY_JESS_SERVICE`, `SERVICE_HOST`
and `SERVICE_PORT`. The MCP server reads `HOMELAB_FUNCTIONS_URL` and
`HOMELAB_FUNCTIONS_TOKEN`.

## Verify

```bash
scripts/verify                  # CI's test and lint jobs; --job NAME for one, --list
./.venv/bin/python .cursor/skills/verify-homelab-functions/verify.py   # real process, HTTP and MCP, no secrets
```

The pre-push eng-gates hook runs `scripts/verify` and checks the PR body with
`scripts/check-pr-evidence --body-file`. Do not edit `.cursor/hooks/*`; change
feocco/eng-gates and sync.

## Architecture rules

- Only specific reusable actions. No generic Home Assistant state, event or service-call
  route. Use `homelab.HomeAssistantWebSocketClient` in the caller's process.
- Every protected `/v1` action is declared once in `ACCESS_VECTOR` (`homelab/access.py`)
  with a route, OpenAPI operation, client method, MCP tool, plugin skill entry and parity
  coverage. `tests/test_access_vector_parity.py` fails on drift.
- Public endpoints (`/health`, `/docs`, `/openapi.json`, `/v1/feedback/widget.js`) live in
  `PUBLIC_ENDPOINTS`. `POST /v1/pebble` is HTTP-only (`HTTP_ONLY_OPERATIONS`).
- Callers, and the ledger group, tag and action prefix each one owns, live in `CONSUMERS`.
  The caller table in `docs/architecture.md` must equal `consumer_matrix_markdown()`.
- Feedback is one shared ledger (`POST /v1/feedback`, kind `notification`, `ui` or
  `voice`). Additive tables in the existing SQLite file are normal tier; changing existing
  columns is major.

## Auth

Never build custom auth. People sign in through Authentik at the proxy (`route_auth` in
homelab-config). Machines send `Authorization: Bearer $HOMELAB_FUNCTIONS_TOKEN`. Each Pebble
ring uses its own token for `POST /v1/pebble` only. Logs use `event_log_id`, never raw event
ids.

## Pebble, feedback and GitHub review specifics

- Press routing: `single-click-hold` uses `GROK_PEBBLE_WEBHOOK_URL`/`_KEY`,
  `double-click-hold` uses `GROK_PEBBLE_WORK_WEBHOOK_URL`/`_KEY`. Neither has a default.
  Missing config archives the delivery and returns 200 `accepted`. A missing work pair never
  falls back to the personal one. Do not add a second route for the split.
- Audio is archived byte for byte in `homelab/pebble_archive.py`, never leaves the host and
  is never logged or exposed through MCP or the client.
- `GET /v1/feedback/widget.js` is public and carries no token. The embedding page proxies
  the POST and adds the bearer on its server.
- `post_pr_review` posts as a GitHub App, event always `COMMENT`, from
  `SECOND_EYE_APP_ID`, `SECOND_EYE_APP_PRIVATE_KEY`, `SECOND_EYE_REPO_ALLOWLIST`. Never log
  the key or tokens.

## Data

Notification ledger: SQLite at `NOTIFICATION_LEDGER_PATH`, backed up nightly with the host,
kept indefinitely. Owned tables: `credit_provider_state`, `schema_migrations`, and the
notification and feedback tables.

## Docs

- `README.md` is an introduction for people. It has no install steps, routes or
  environment variables.
- `/docs` and `llms.txt` are generated. Change the registry, not the output.
- Deploys belong to feocco/homelab-config.
- This repo is public. No secrets, personal data, IPs or webhook URLs.
