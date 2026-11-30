# homelab-functions

homelab-functions is a small broker for shared homelab actions, such as
notifying Joe or Jess, plus a Python helper package for talking to it and to
Home Assistant.

The API reference is the [docs page](https://homelab-functions.home.feocco.com/docs#overview).
It is generated from the running server, so routes, parameters, examples, and
recipes stay current. The page is reachable on the tailnet and LAN and does
not require a login. `GET /openapi.json` is the same contract for machines.
A local server serves the same page at <http://127.0.0.1:8091/docs>.

The design and the caller matrix are in
[docs/architecture.md](docs/architecture.md#callers).

## Run locally

```bash
python3 -m venv .venv
./.venv/bin/pip install -e '.[test]'
```

Put the process variables from the
[docs page environment section](https://homelab-functions.home.feocco.com/docs#urls)
in `.env`. The server also reads `HA_URL`, `HA_LONG_LIVED_TOKEN`,
`HA_NOTIFY_JOE_SERVICE`, `HA_NOTIFY_JESS_SERVICE`, `SERVICE_HOST`, and
`SERVICE_PORT`. Then start the broker:

```bash
./.venv/bin/python -m homelab.server
```

The process listens on `SERVICE_HOST` and `SERVICE_PORT`. The defaults are
`0.0.0.0` and `8091`.

## Auth

Protected `/v1` actions require
`Authorization: Bearer $HOMELAB_FUNCTIONS_TOKEN`. The Python client and the
MCP server read `HOMELAB_FUNCTIONS_URL` and `HOMELAB_FUNCTIONS_TOKEN`. A few
actions use a different token or are public. Those exceptions are on the
docs page.

The docs page itself is unauthenticated. This service uses
`route_auth: api_token` at the proxy, so the API is not behind Authentik
forward-auth.

## Call shapes

Every protected action is available three ways: HTTP, the Python client, and
the MCP server. Client methods and MCP tools use the operation id. The Python
entry points are `homelab.HomelabFunctionsClient` and helpers such as
`homelab.notify_joe`. The MCP server is `python3 -m homelab.mcp_server`.

The parity rule and the steps for adding an action are in
[AGENTS.md](AGENTS.md). `tests/test_access_vector_parity.py` fails when the
registry, routes, client, MCP tools, docs page, caller matrix, or skill
drift apart.

## Data

`credit_provider_state` and `schema_migrations` are tables in the notification
ledger, `NOTIFICATION_LEDGER_PATH` (deployed as `data/notifications.sqlite3`).

| Table | Owner | Retention | Backup |
| --- | --- | --- | --- |
| `credit_provider_state` | homelab-functions | indefinite | nightly backup of the ledger file |
| `schema_migrations` | homelab-functions | indefinite | nightly backup of the ledger file |

The nightly backup already includes this file. Rows are kept indefinitely.

## Development

```bash
./.venv/bin/pip install -e '.[test,lint]'
./.venv/bin/pytest -q
./.venv/bin/ruff check .
./.venv/bin/ruff format --check .
./.venv/bin/pyright
```

To prove the local process through HTTP and MCP without `.env` or real
secrets, run
`./.venv/bin/python .cursor/skills/verify-homelab-functions/verify.py`.

## Deploy

The service is deployed from
[feocco/homelab-config](https://github.com/feocco/homelab-config).
