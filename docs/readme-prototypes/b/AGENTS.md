# AGENTS.md

[README.md](README.md) has the mental model: named actions, a shared ledger, one action in
three shapes. This file maps that model to code and lists the rules. Per-action reference
is generated (`GET /docs`, `GET /openapi.json`); do not restate it.

## Code map

| Idea in the README | Where it lives |
| --- | --- |
| The menu of named actions | `ACCESS_VECTOR` in `homelab/access.py` (single source of truth) |
| HTTP door | `homelab/server.py`, routes built from the registry |
| Python door | `homelab/client.py` (`HomelabFunctionsClient`) |
| MCP door | `homelab/mcp_server.py` |
| The generated reference | `homelab/docs_page.py` renders `GET /docs` from the registry |
| Who calls what, and their ledger labels | `CONSUMERS` in `homelab/consumers.py` |
| The ledger | `homelab/notification_ledger.py`, `feedback_ledger.py`; button presses via `action_recorder.py` and `notification_actions.py` |
| Phones | `homelab/home_assistant.py` |
| Credits, catch-up, PR reviews, Pebble | `credits.py`, `catchup.py`, `github_pr_review.py`, `pebble.py` and `pebble_archive.py` |

## Commands

```bash
python3 -m venv .venv && ./.venv/bin/pip install -e '.[test,lint]'
./.venv/bin/python -m homelab.server        # needs .env, see GET /docs#urls
./.venv/bin/python -m homelab.mcp_server    # stdio; HOMELAB_FUNCTIONS_URL and HOMELAB_FUNCTIONS_TOKEN
scripts/verify                              # CI's test and lint jobs; --job NAME, --list
./.venv/bin/python .cursor/skills/verify-homelab-functions/verify.py
```

The pre-push eng-gates hook runs `scripts/verify` and `scripts/check-pr-evidence`. Do not
edit `.cursor/hooks/*`; change feocco/eng-gates and sync.

## Rules

- No generic Home Assistant proxy action, ever. Use `HomeAssistantWebSocketClient` instead.
- A new protected `/v1` action needs: registry entry, route, OpenAPI operation, client
  method, MCP tool, plugin skill entry, parity test. `tests/test_access_vector_parity.py`
  fails on drift. `POST /v1/pebble` is the one HTTP-only exception.
- Never build custom auth. Bearer tokens for machines, Authentik at the proxy for people.
- Keep the caller table in `docs/architecture.md` equal to `consumer_matrix_markdown()`.
- Pebble audio stays on the host and out of logs. A missing work webhook never falls back
  to the personal one.
- Public repo: no secrets, personal data, IPs or webhook URLs. Read them from the
  environment.
- Ledger changes are additive only. Dropping or narrowing existing columns is major tier.

## Docs

- The README is a mental model. It has no install steps, routes or environment variables.
- When you add a caller or a domain, update the README diagram's wording in the same PR.
  `ReadmeContractTests` fails if a caller or domain is missing from it.
- Deploys belong to feocco/homelab-config.
