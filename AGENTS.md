# AGENTS.md

[README.md](README.md) is the architecture overview: a typed action registry,
an append-only notification ledger, and one operation in three bindings (REST,
Python client, MCP). This file maps that model to the code and lists the rules
that are easy to get wrong. Per-operation reference is generated (`GET /docs`,
`GET /openapi.json`, `GET /llms.txt`); do not restate it.

## Code map

| Idea in the README | Where it lives |
| --- | --- |
| Typed action registry | `ACCESS_VECTOR` in `homelab/access.py` (single source of truth) |
| REST binding | `homelab/server.py`, routes built from the registry |
| Python client binding | `homelab/client.py` (`HomelabFunctionsClient`) |
| MCP server binding | `homelab/mcp_server.py` |
| Generated reference | `homelab/docs_page.py` renders `GET /docs` and `GET /llms.txt` from the registry |
| Who calls what, and their ledger labels | `CONSUMERS` in `homelab/consumers.py` |
| Append-only notification ledger | `homelab/notification_ledger.py`, `feedback_ledger.py`; notification actions via `action_recorder.py` and `notification_actions.py` |
| HA notify services | `homelab/home_assistant.py` |
| Credits, catch-up, PR reviews, Pebble, Hue house signal | `credits.py`, `catchup.py`, `github_pr_review.py`, `pebble.py`, `pebble_archive.py`, and `hue_signal.py` |

## Repo-specific decisions

- The deployed server should expose only specific reusable actions, such as
  `notify_joe`.
- Do not turn the deployed server into a generic Home Assistant proxy.
- Use client-side helpers for direct Home Assistant state, event, and
  service-call work.

## Setup and run

From the repo root:

```bash
python3 -m venv .venv
./.venv/bin/pip install -e '.[test]'
```

Put the process variables listed on `GET /docs#urls` in `.env`, along with
`HA_URL`, `HA_LONG_LIVED_TOKEN`, `HA_NOTIFY_JOE_SERVICE`,
`HA_NOTIFY_JESS_SERVICE`, `SERVICE_HOST`, and `SERVICE_PORT`.
Then start the broker:

```bash
./.venv/bin/python -m homelab.server
```

The process listens on `SERVICE_HOST` and `SERVICE_PORT`. The defaults are
`0.0.0.0` and `8091`. Open `http://127.0.0.1:8091/docs` for the live
reference. `GET /health`, `GET /openapi.json`, and `GET /llms.txt` are also
unauthenticated at the process. On the public hostname, `/docs`,
`/openapi.json`, and `/llms.txt` sit behind Authentik forward-auth; `/health`
and `/v1/*` bypass it.

The stdio MCP server is:

```bash
./.venv/bin/python -m homelab.mcp_server
```

It reads `HOMELAB_FUNCTIONS_URL` and `HOMELAB_FUNCTIONS_TOKEN`.

## Tests

```bash
scripts/verify            # test and lint, the same commands CI runs
scripts/verify --job lint # one job; --list prints them
```

`scripts/verify` installs `.[test,lint]` into a fresh venv under
`~/.cache/eng-gates/venv` (CI uses `.venv`), so a local pass means the CI
`test` and `lint` jobs pass. Each of those jobs, and the Destructive migration
guard, has one run step: `scripts/verify --job NAME`. The `test` job also
needs `@mermaid-js/mermaid-cli` (or `npx`) so `ReadmeContractTests` can parse
the README Mermaid blocks.

Before `git push` or `gh pr create` in a Cursor session, the shared eng-gates
hook (`.cursor/hooks/pre-pr-gate`, pinned in `.cursor/hooks/eng-gates.lock`)
runs `scripts/verify` on the committed tree and checks the PR body with
`scripts/check-pr-evidence --body-file`. Fill in
`.github/pull_request_template.md`, write it to a file, and pass `--body-file`.
Do not edit the hook files here; change feocco/eng-gates and sync.
`scripts/install-hooks` adds the same gate as a git pre-push hook.

`tests/test_access_vector_parity.py` fails when the registry, routes,
client, MCP tools, `/docs` page, `/llms.txt`, caller matrix, or plugin skill
drift apart. `ReadmeContractTests` also fails when a new `CONSUMERS` entry is
missing from the README architecture diagram, when a Mermaid block does not
parse, or when a checked-in diagram image is missing.

## Local verification

To prove the real local process through HTTP and MCP without `.env`, real
secrets, or deployment:

```bash
./.venv/bin/python .cursor/skills/verify-homelab-functions/verify.py
```

The helper binds loopback ports, seeds disposable catalog files and SQLite
paths, disables the notification action recorder, launches this checkout's
server, drives the mapped checks, and then stops only the processes it
started. See `.cursor/skills/verify-homelab-functions/SKILL.md`.

## Auth

Never build custom auth. If auth is needed, reuse the homelab IdP (Authentik via Caddy forward_auth). Bots use bearer tokens.

Human or browser sign-in to homelab services uses Authentik through Caddy
`forward_auth`. Machine callers use scoped bearer tokens. Scripts, MCP
clients, and bots send `Authorization: Bearer $HOMELAB_FUNCTIONS_TOKEN` for
every protected AccessVector route. Each Pebble ring sends its own token,
`Authorization: Bearer $PEBBLE_RING_TOKEN` or an entry of
`PEBBLE_RING_TOKENS`, to `POST /v1/pebble` only. Ring tokens are not
`HOMELAB_FUNCTIONS_TOKEN` and do not authorize any other route. The ring id
comes from the device id in the delivery id, else from the token; other
payload fields never set it. Logs use `event_log_id`, never raw event ids.

## Access parity

- Any protected `/v1` action must be declared in the `AccessVector`
  registry in `homelab/access.py`.
- That action must have a matching HTTP route and OpenAPI operation, a
  `HomelabFunctionsClient` method, an MCP tool, a plugin skill entry, and
  behavior-level coverage in `tests/test_access_vector_parity.py`.
- `/health`, `/docs`, `/openapi.json`, and `/llms.txt` stay unauthenticated
  at the process and outside the registry. On the public hostname the last
  three sit behind Authentik forward-auth.
- `POST /v1/pebble` is the one HTTP-only exception. It lives in
  `HTTP_ONLY_OPERATIONS`, not `ACCESS_VECTOR`, because the ring posts
  multipart audio and authenticates with `PEBBLE_RING_TOKEN`. Do not give
  it a `HomelabFunctionsClient` method or an MCP tool. OpenAPI, `GET
  /docs`, `GET /llms.txt`, and `tests/test_access_vector_parity.py` still
  have to name it.
- Feedback is a shared ledger, not a notification-only route and not an LLM
  feature. `POST /v1/feedback` accepts `kind` `notification`, `ui`, or `voice`.
  Notification replies use `kind=notification` and the notification id.
  Additive `feedback`, `feedback_deliveries`, and `feedback_actions` tables in
  the existing SQLite file are normal tier. Changing or dropping the existing
  notification columns would be major.
- The process reads `GROK_FEEDBACK_WEBHOOK_URL` and `GROK_FEEDBACK_WEBHOOK_KEY`.
  homelab-config GitHub Actions secrets stay
  `HOMELAB_FUNCTIONS__GROK_FEEDBACK_WEBHOOK_URL` and
  `HOMELAB_FUNCTIONS__GROK_FEEDBACK_WEBHOOK_KEY`. `render-service-env` strips
  the `HOMELAB_FUNCTIONS__` prefix. Do not read the prefixed secret names here.
- `GET /v1/feedback/widget.js` is public and must not contain a broker token.
  The widget posts to the embedding page's origin. Reader
  (`reader.home.feocco.com`, Authentik OIDC) must proxy that POST and add the
  existing bearer on the server. Protected `/v1/*` actions stay bearer-token authenticated; the hostname uses Authentik forward-auth with `/v1/*` and `/health` bypassed.
- Press count stays inside that relay. `single-click-hold` keeps
  `GROK_PEBBLE_WEBHOOK_URL` and `GROK_PEBBLE_WEBHOOK_KEY`. `double-click-hold`
  uses `GROK_PEBBLE_WORK_WEBHOOK_URL` and `GROK_PEBBLE_WORK_WEBHOOK_KEY`.
  Neither pair has a default. Any other gesture is rejected. Missing personal
  or work configuration archives the delivery, returns 200 `accepted` with
  code `webhook_not_configured` or `work_webhook_not_configured`, and must not
  forward the event. A missing work pair must not fall back to the personal
  webhook. Do not add a second route for this split.
  An empty speech-to-text result is also 200 `accepted` with code
  `empty_transcript`; it is not a 502, and it is not forwarded.
- Pebble audio is kept permanently in `homelab/pebble_archive.py`, byte for
  byte, keyed by ring. It never leaves the host: not in the JSON forward, not
  in logs, not through an MCP tool or client method. Do not log ring ids or
  transcripts. Test fixtures use the synthetic tone in `tests/fixtures/`.

- `POST /v1/github/pr-review` (`post_pr_review`) posts a GitHub pull request
  review as a GitHub App. The review event is always COMMENT. The process
  reads `SECOND_EYE_APP_ID`, `SECOND_EYE_APP_PRIVATE_KEY`, and
  `SECOND_EYE_REPO_ALLOWLIST`. `render-service-env` strips a
  `HOMELAB_FUNCTIONS__` prefix if those secrets are added later. Do not read
  the prefixed names here. Do not log the key or tokens. A missing app id or
  private key returns 503 `second_eye_app_not_configured`.
- `POST /v1/house-signal` (`house_signal`) sends one Hue CLIP v2 grouped-light
  signaling PUT. The process reads `HUE_BRIDGE_HOST`, `HUE_APP_KEY`,
  `HUE_SIGNAL_GROUP_DEFAULT`, and `HUE_SIGNAL_GROUP_NO_OFFICE`. Do not read a
  `HOMELAB_FUNCTIONS__` prefix. Do not log `HUE_APP_KEY` or return it. TLS
  verification is skipped only for the configured Hue bridge host.
  `exclude=office` must not fall back to `HUE_SIGNAL_GROUP_DEFAULT`.
- Do not add generic Home Assistant state, event, or service-call
 operations to the registry. Use `homelab.HomeAssistantWebSocketClient`
 for that work.

## Caller registry

Callers and their ledger conventions live in `CONSUMERS` in
`homelab/consumers.py`. `GET /docs` renders them, and the caller matrix in
`docs/architecture.md` must match `consumer_matrix_markdown()` exactly.

## Coding and docs

- Public helpers intended for reuse across repos should have concise
  docstrings.
- Add class-level usage examples when lifecycle matters, such as async
  context managers.
- Keep `/docs` recipes for end-to-end workflows. Keep docstrings for
  call-site usage. Do not list `/v1` routes in the README. `GET /llms.txt`
  is generated from the registry; do not hand-edit it.
- The README is an architecture overview. It has no install steps, routes,
  or environment variables. When you add a caller, update the `%% covers`
  markers on the architecture diagram in the same PR. `ReadmeContractTests`
  fails if a caller is missing, if a Mermaid block does not parse, or if a
  checked-in PNG or SVG is missing.
- Use `homelab.HomeAssistantWebSocketClient` for new Python Home Assistant
  integrations.
- Keep comments only when they record a non-obvious reason the code cannot
  show.
- Deploys are owned by feocco/homelab-config.
- This repo is public. No secrets, personal data, IPs, or webhook URLs.

## pstack

One implementer and one reviewer. Do not start an arena, a swarm, or a
multi-judge fan-out unless Joe asks.

## Enforced rules

| Rule | What stops it |
| --- | --- |
| One Home Assistant WebSocket client. Notify calls use `HomeAssistantWebSocketClient`. | `SingleHomeAssistantClientTests` in `tests/test_home_assistant.py` |
| Home Assistant and connection failures log a reason code. Any other failure logs its type and message. | `tests/test_ha_failure_logs.py` |
| Log lines omit `error=` unless the reason is non-empty. | `FeedbackLogFormatTests` and `FeedbackWebhookLogTests` in `tests/test_feedback.py` |
| Third-party GitHub Actions `uses:` values are pinned to a 40-character commit SHA. `actions/*`, `github/*`, and local `./` uses are exempt. | `test_third_party_workflow_actions_are_pinned_to_commit_shas` in `tests/test_ci_workflows.py` |
