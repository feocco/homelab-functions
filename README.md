# homelab-functions

`homelab-functions` is a small broker for shared homelab actions, such as
notifying Joe or Jess, plus a Python helper package for talking to it and to
Home Assistant.

- **Reference:** `GET /docs` on a running server lists every action with its
  parameters, status codes, and copyable HTTP, Python, and MCP examples.
  `GET /openapi.json` is the same contract for machines.
- **Explanation:** [docs/architecture.md](docs/architecture.md) covers the
  access registry, the [caller matrix](docs/architecture.md#callers), the
  notification and report flows, and the security model.
- **How-to:** the sections below.

## Quickstart

Run the server locally, open the reference, and send one notification.

Put the server variables from [Configuration](#configuration) in `.env`, then:

```bash
python3 -m venv .venv
./.venv/bin/pip install -e '.[test]'
./.venv/bin/python -m homelab.server
```

Open <http://127.0.0.1:8091/docs>. In another shell:

```bash
export HOMELAB_FUNCTIONS_URL=http://127.0.0.1:8091
export HOMELAB_FUNCTIONS_TOKEN=replace_me
./.venv/bin/python -c 'import homelab; print(homelab.notify_joe("Hello", "homelab-functions is working"))'
```

The response includes `"status": "sent"` and a `notification_id`.

## How-to guides

Every protected action can be called three ways. Python helpers and the MCP
server read `HOMELAB_FUNCTIONS_URL` and `HOMELAB_FUNCTIONS_TOKEN`.

| Call shape | Entry point |
| --- | --- |
| HTTP | `$HOMELAB_FUNCTIONS_URL/v1/...` with `Authorization: Bearer $HOMELAB_FUNCTIONS_TOKEN` |
| Python | `homelab.HomelabFunctionsClient` or module helpers such as `homelab.notify_joe` |
| MCP | `python3 -m homelab.mcp_server`. Tool names match operation ids. |

### Notify Joe or Jess

```python
import homelab

homelab.notify_jess(
    "Dinner plan",
    "Please review and accept the weekly plan.",
    tag="mealie-planner-2026-w44",
    group="mealie-planner",
    buttons=[{"title": "Open plan", "uri": "/lovelace/meals"}],
)
```

`notify_joe` takes the same arguments. Both calls include a Reply text
input unless `feedback=False`. Companion notifications have three action
slots, so leave feedback on and pass at most two other buttons. Use a tag
that is unique per conversation, and the group your caller owns in the
[caller matrix](docs/architecture.md#callers).

### Send feedback

Notification replies are one kind of feedback. Pages and voice clients use
the same ledger:

```python
recorded = homelab.submit_feedback(
    "The narration skipped a paragraph.",
    "ui",
    "reader",
    surface="article",
    route="/article/9",
    item_id="article-9",
    app_commit="abc1234",
)
homelab.record_feedback_action(
    recorded["feedback_id"],
    "pr_opened",
    url="https://example.test/pull/1",
)
```

`kind` is `notification`, `ui`, or `voice`. `notification` also requires
`notification_id`. `attachment_ref` is a reference only. The route rejects
raw uploads. `list_notifications` includes linked feedback, delivery, and
actions. `list_feedback` and `get_feedback` return the same audit directly.

Reader can embed the button with one tag. The script is public and has no
broker token. It posts to the page origin, so Reader must proxy
`POST /v1/feedback` after its existing Authentik session check and add
`Authorization: Bearer $HOMELAB_FUNCTIONS_TOKEN` on the server:

```html
<script
  src="https://homelab-functions.home.feocco.com/v1/feedback/widget.js"
  data-service="reader"
  data-surface="article"
  defer
></script>
```

Put `data-item-id` and `data-app-commit` on that tag or on `<html>` when the
page has an article id or build commit. The widget reads the current URL and
route itself.

### Check for a reply

The server records every notification button press in the shared ledger.
Poll by tag:

```python
latest = homelab.list_notifications(tag="mealie-planner-2026-w44", limit=1)
record = latest["notifications"][0]
if record["status"] == "responded":
    print(record["actions"][0]["action"], record["actions"][0].get("reply_text"))
```

### Handle a button press in your own service

Long-running services that need to act on a button immediately listen for
`mobile_app_notification_action` themselves and route by prefix:

```python
import homelab

router = homelab.NotificationActionRouter()
router.register("SRE_APPROVE", handle_approval)

button = {
    "title": "Approve",
    "action": homelab.NotificationActionRouter.make_action("SRE_APPROVE", "417"),
}

async def on_event(event: dict) -> None:
    router.handle_event(event)

async with homelab.HomeAssistantWebSocketClient.from_env() as ha:
    ha.add_event_handler(on_event)
    await ha.subscribe_events("mobile_app_notification_action")
    await ha.wait_closed()
```

Store the decision in the shared ledger with
`homelab.record_notification_action("SRE_APPROVE::417", tag="sre-incident-417", group="homelab-sre")`.
For a typed reply, add `"behavior": "textInput"`, `"textInputButtonTitle"`, and
`"textInputPlaceholder"` to the button and read `reply_text` from the event.

### Add a Report button to a workflow

```python
homelab.notify_joe(
    "Cat food monitor",
    "Morning food check failed.",
    tag="cat-food-monitor-morning",
    group="cat-food-monitor",
    buttons=[homelab.workflow_report_button("cat-food-monitor")],
)
```

When the workflow's listener receives `WORKFLOW_REPORT::cat-food-monitor`,
record what Joe typed:

```python
data = event["data"]
homelab.record_workflow_report("cat-food-monitor", data["reply_text"], source="mobile-action", event=data)
```

Read reports back with `homelab.list_workflow_reports(workflow="cat-food-monitor")`
or `homelab.get_workflow_report(report_id)`.

### Read the service catalog

```python
services = homelab.get_service_catalog()["services"]
targets = homelab.get_smoke_signal_targets()["targets"]
```

`homelab-config` generates both files. The server only authenticates and
returns them. `GET /docs` is the page the catalog links as this service's
docs.

### Relay a Pebble Index recording

The phone posts to `POST /v1/pebble`. This route is HTTP-only. It is not a
Python helper and not an MCP tool. Set the Pebble app webhook URL to:

`https://homelab-functions.home.feocco.com/v1/pebble`

Send `Authorization: Bearer $PEBBLE_RING_TOKEN`. That token is not
`HOMELAB_FUNCTIONS_TOKEN`. A transcription-only JSON body looks like this:

```bash
curl -sS -X POST "$HOMELAB_FUNCTIONS_URL/v1/pebble" \
  -H "Authorization: Bearer $PEBBLE_RING_TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"event_id\":\"ring-event-1\",\"event_type\":\"single-click-hold\",\"timestamp\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\",\"transcription\":\"Turn the lights off\",\"client\":\"ring\"}"
```

The server forwards JSON, including `event_id`, `event_type`, `timestamp`,
`transcript`, `audio_duration_seconds`, and allowlisted Pebble source fields.
`single-click-hold` goes to the personal webhook. `double-click-hold` goes to
the work webhook and fails with 503 `work_webhook_not_configured` when
`GROK_PEBBLE_WORK_WEBHOOK_URL` or `GROK_PEBBLE_WORK_WEBHOOK_KEY` is unset.
Any other gesture is rejected. Events more than five minutes from the server
clock are rejected. The server does not forward the audio file, and the route
rejects bodies over 9 MiB. The forward also carries `ring_id`, the ring whose
token signed the request. Routing is the same on every ring.

Every recording is kept permanently under `PEBBLE_AUDIO_DIR` as
`<ring_id>/<YYYY>/<MM>/<DD>/<stamp>_<eventhash>.m4a`, byte for byte as the
ring uploaded it, with a JSON sidecar beside it (event id, ring, gesture,
times, transcript, sha256, codec, sample rate, channels, duration, and the
Pebble fields and `X-Index-*` headers minus auth). A retried delivery lands on
the same two files. The audio never leaves the host. To export a JSONL
manifest for voice training:

```bash
docker compose exec homelab-functions \
  python -m homelab.pebble_archive manifest --verify --out /app/data/pebble-manifest.jsonl
```

The ring id is the device id inside the delivery id the Index app sends
(`ring_<12 hex>-<collection index>-<uuid>`), lowercased, so several rings can
share one URL and one token. A delivery without it (a text-only `text-<n>` id
or an id derived by this server) uses the ring of the bearer token instead:
`PEBBLE_RING_TOKEN` archives as `PEBBLE_RING_ID` (default `ring-1`), and
`PEBBLE_RING_TOKENS` adds comma-separated `ring_id=token` pairs. Ring ids are 1 to 32 characters of `a-z`, `0-9` and
`-`. A malformed or repeated entry stops the process at startup. See
[Pebble ring relay](docs/architecture.md#pebble-ring-relay) for the tailnet
fallback and the homelab-config follow-up.

### Use the MCP server or Cursor plugin

`.cursor-plugin/plugin.json` points at `mcp.json` and `skills/`. The plugin
requires `HOMELAB_FUNCTIONS_TOKEN` and defaults `HOMELAB_FUNCTIONS_URL` to
`http://127.0.0.1:8091`. To run the server by hand:

```bash
HOMELAB_FUNCTIONS_TOKEN=replace_me python3 -m homelab.mcp_server
```

The server uses only the standard library. `homelab-functions-mcp` is the
installed command for the same server.

### Read Home Assistant state, events, or call a service

Connect to Home Assistant directly. Do not add these operations to the broker.

```python
import homelab

async with homelab.HomeAssistantWebSocketClient.from_env() as ha:
    states = await ha.get_states()
    await ha.subscribe_events("state_changed")
    await ha.call_service("switch", "turn_on", {"entity_id": "switch.example"})
```

Event handlers run outside the WebSocket reader task, so a handler can call
`get_states()` or `call_service()` on the same client. `help(homelab.HomeAssistantWebSocketClient)`
shows the full API.

### Post a pull request review

Second Eye uses `post_pr_review` so the GitHub App private key stays on the
server. The review event is always `COMMENT`.

```python
import homelab

homelab.post_pr_review(
    "feocco/homelab-functions",
    29,
    "4b8f1c2e9a0d7f3b6c5e1a2d9f0b8c7a6e5d4c3b",
    "No issues found.",
    comments=[{
        "path": "homelab/server.py",
        "line": 80,
        "side": "RIGHT",
        "body": "Return 401 when the proxy header is missing.",
    }],
)
```

## Reference

Protected actions are declared in `homelab.access.ACCESS_VECTOR`. The routes,
OpenAPI document, client methods, MCP tools, and `/docs` page all come from it.
`POST /v1/pebble` is the HTTP-only exception in `HTTP_ONLY_OPERATIONS`.
These routes are public:

- `GET /health`
- `GET /docs`
- `GET /openapi.json`

### Configuration

Server:

```text
HA_URL=https://example.ui.nabu.casa
HA_LONG_LIVED_TOKEN=replace_me
HA_NOTIFY_JOE_SERVICE=notify.mobile_app_your_phone
HA_NOTIFY_JESS_SERVICE=notify.mobile_app_jess_phone
HOMELAB_FUNCTIONS_TOKEN=replace_me
SERVICE_HOST=0.0.0.0
SERVICE_PORT=8091
TZ=America/New_York
LOG_LEVEL=INFO
REQUEST_TIMEOUT_SECONDS=10
NOTIFICATION_LEDGER_PATH=/app/data/notifications.sqlite3
NOTIFICATION_ACTION_RECORDER_ENABLED=true
HOMELAB_CATALOG_PATH=/app/config/service-catalog.json
HOMELAB_SMOKE_SIGNAL_TARGETS_PATH=/app/config/smoke-signal-targets.json
PEBBLE_RING_TOKEN=replace_me
PEBBLE_RING_ID=ring-1
PEBBLE_RING_TOKENS=
GROK_PEBBLE_WEBHOOK_KEY=replace_me
GROK_PEBBLE_WEBHOOK_URL=https://api2.cursor.sh/automations/webhook/e3f09362-8a64-5de6-989c-c5d4b75e6238
GROK_PEBBLE_WORK_WEBHOOK_URL=
GROK_PEBBLE_WORK_WEBHOOK_KEY=
XAI_API_KEY=
XAI_STT_MODEL=grok-voice-transcribe-2.0
PEBBLE_LEDGER_PATH=/app/data/pebble-events.sqlite3
PEBBLE_AUDIO_DIR=/app/data/pebble-audio
GROK_FEEDBACK_WEBHOOK_URL=
GROK_FEEDBACK_WEBHOOK_KEY=
SECOND_EYE_APP_ID=
SECOND_EYE_APP_PRIVATE_KEY=
SECOND_EYE_REPO_ALLOWLIST=
```

`PEBBLE_RING_TOKEN` and `GROK_PEBBLE_WEBHOOK_KEY` are required before a
single press-and-hold will forward. `GROK_PEBBLE_WEBHOOK_URL` defaults to the
Cursor webhook above when unset. `GROK_PEBBLE_WORK_WEBHOOK_URL` and
`GROK_PEBBLE_WORK_WEBHOOK_KEY` have no default. A double press-and-hold
returns 503 until both are set, and it is not sent to the personal webhook.
`XAI_API_KEY` is required only when audio arrives without a transcription.
The other pebble variables have the defaults shown.

`GROK_FEEDBACK_WEBHOOK_URL` and `GROK_FEEDBACK_WEBHOOK_KEY` are the process
environment names this service reads. They are optional. homelab-config keeps
the GitHub Actions secrets as `HOMELAB_FUNCTIONS__GROK_FEEDBACK_WEBHOOK_URL`
and `HOMELAB_FUNCTIONS__GROK_FEEDBACK_WEBHOOK_KEY`. `render-service-env`
strips the `HOMELAB_FUNCTIONS__` prefix and injects the unprefixed process
names above, the same way it does for `GROK_PEBBLE_WORK_WEBHOOK_URL` and
`GROK_PEBBLE_WORK_WEBHOOK_KEY`. This process does not read the prefixed
secret names. The webhook key is not logged.


`SECOND_EYE_APP_ID`, `SECOND_EYE_APP_PRIVATE_KEY`, and
`SECOND_EYE_REPO_ALLOWLIST` are optional until Second Eye is wired up.
`POST /v1/github/pr-review` returns 503 until the app id and private key are
set. The allowlist is a comma-separated list of `owner/name` repositories.
The private key is never logged. This process reads the unprefixed names
above. A later homelab-config change can inject them from
`HOMELAB_FUNCTIONS__` secrets the same way it does for the feedback webhook.

Python client and MCP server:

```text
HOMELAB_FUNCTIONS_URL=http://homelab-functions:8091
HOMELAB_FUNCTIONS_TOKEN=replace_me
```

`HomeAssistantWebSocketClient.from_env()`:

```text
HA_URL=https://example.ui.nabu.casa
HA_LONG_LIVED_TOKEN=replace_me
HA_REQUEST_TIMEOUT_SECONDS=30
```

## Development

```bash
./.venv/bin/pytest -q
```

`tests/test_access_vector_parity.py` fails when the registry, routes, client,
MCP tools, `/docs` page, caller matrix, or skill drift apart. See
[What changes together](docs/architecture.md#what-changes-together) before
adding an action.
