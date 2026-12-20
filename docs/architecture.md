# homelab-functions architecture

This document explains how `homelab-functions` is put together and why. For
the live operation reference, recipes, and environment variables, open
[the docs page](https://homelab-functions.home.feocco.com/docs#overview)
or `GET /docs` on a local server. For how to run the server and the test
commands, see the [README](../README.md).

## Named actions, not a proxy

`homelab-functions` is a small broker for stable homelab actions. It exposes a
fixed list of named HTTP actions, such as `notify_joe`, and nothing else.
Callers that need Home Assistant state, events, or arbitrary service calls use
`homelab.HomeAssistantWebSocketClient` in their own process.

That split keeps the deployed server small and keeps the bearer token from
becoming a master key for Home Assistant. A new action belongs in the broker
only when several callers need the same stable behavior.

## Access registry

Every protected action is declared once, in `homelab.access.ACCESS_VECTOR`.
Each entry records an operation id, HTTP method, `/v1` path, domain, summary,
description, typed parameters, and documented error statuses. A parameter has
a body, query, or path location, a JSON schema, and required and default
metadata. Operations that share a request body name a component, such as
`NotificationRequest`.

These surfaces are generated from that registry:

- the aiohttp route behind the bearer check
- the OpenAPI operation at `/openapi.json`, tagged with its domain
- the `HomelabFunctionsClient` method and the module-level helper
- the MCP tool served by `python3 -m homelab.mcp_server`
- the operation card on `GET /docs`, with HTTP, Python, and MCP examples
- the Markdown index at `/llms.txt`

The plugin skill in `skills/homelab-functions/SKILL.md` names every action.
`tests/test_access_vector_parity.py` checks all of these surfaces against an
independent copy of the contract. It also runs each documented example through
the real client to prove that the three call shapes send the same request.

`/health`, `/docs`, `/openapi.json`, and `/llms.txt` stay unauthenticated at
the process. They are listed in `homelab.access.PUBLIC_ENDPOINTS`, not in the
registry. On the public hostname, `/docs`, `/openapi.json`, and `/llms.txt`
sit behind Authentik forward-auth; `/health` and `/v1/*` bypass it.

## Callers

`homelab.consumers.CONSUMERS` records who calls which action and which ledger
keys each caller owns. The same data renders the matrix on `GET /docs`. The
parity tests check that this table matches it exactly.

| Caller | Actions | Group | Tags | Action prefixes |
| --- | --- | --- | --- | --- |
| `@Rosie` (Grok Bot) | `notify_joe`, `notify_jess` (only after Joe confirmation), `list_notifications` (short-lived reply checks) | `rosie` | `rosie-date-night-*`, `rosie-reminder-*` | `ROSIE_` |
| `homelab-sre-agent` | `notify_joe`, `record_notification_action`, `list_notifications` | `homelab-sre`, `homelab-availability` | `sre-incident-<id>`, `avail-<fingerprint>-<start>-<status>` | `SRE_APPROVE`, `SRE_IGNORE` |
| Household/runtime workflows: `cat-food-monitor`, `laundry-monitor`, `plant-monitor`, `bedtime`, `mealie-planner` | `notify_joe`, `notify_jess`, `record_workflow_report`, `workflow_report_button("<workflow-slug>")` | — | — | `WORKFLOW_REPORT` |
| `Second Eye` (Grok Bot) | `post_pr_review` | — | — | — |
| `smoke-signal` & runtime checkers | `get_service_catalog`, `get_smoke_signal_targets` | — | — | — |
| `pirate-radio` | `report_credit` | — | — | — |
| `homelab-monitor` | `report_credit`, `get_credit_status` | — | — | — |
| `credit-watch` | `notify_joe` | `api-credits` | `api-credits-*` | — |

Grafana webhooks get a tag from `homelab/availability_tag.py` when the caller
sets none. An alert labelled `investigate: availability` gets
`avail-<fingerprint>-<start>-<status>`, and the ledger sends one notification
per outage: a responded row drops every later page for that outage, and a sent row drops the later raw page for 3 hours 45 minutes (`REPAGE_AFTER`, just under Grafana's 4 hour repeat). An unanswered alert that is still firing pages again at the next Grafana repeat; the resolved notice never repeats. Any other firing
alert gets `alert-<hash>-firing`, built from its alerts' fingerprints and
start times. The ledger drops a repeat once Joe has answered that tag, and a new
start time after the alert clears pages again.

Groups, tags, and action prefixes are conventions for the shared notification
ledger. The server does not enforce them. They matter because the ledger is
shared:

- `list_notifications` filters by `group` and `tag`. A caller that reuses
  another caller's group reads the wrong replies.
- The action recorder matches a button press to the latest notification with
  the same tag. Tags must be unique per conversation, such as one
  `sre-incident-<id>` per incident.
- `NotificationActionRouter` dispatches on the prefix before `::`. Two callers
  with the same prefix would handle each other's buttons.

`workflow_report_button` is a local helper. It builds a Report button with the
`WORKFLOW_REPORT` prefix and does not call the broker.

## Notification flow

1. A caller sends `notify_joe` or `notify_jess` with a title, message, and
   optional tag, group, URL, and up to three buttons. `approval: true` plus
   `url` requests the sticky Approve, Open, and Feedback shape instead of
   caller-supplied buttons.
2. The server validates the payload, calls the configured Home Assistant
   notify service over WebSocket, and records the notification in the shared
   SQLite ledger.
3. Android Companion notifications go out with `ttl: 0` and
   `priority: high` so Doze does not delay them.
4. A background listener records every `mobile_app_notification_action` event
   against the latest notification with a matching tag. It does not run
   action-specific behavior.
5. Callers read replies with `list_notifications`, or handle the event in
   their own listener and store it with `record_notification_action`.
6. When `feedback` is omitted and the caller sent fewer than three actions,
   the broker adds one Feedback text input. The action is
   `NOTIFICATION_FEEDBACK::<notification id>`. Three caller actions without
   `feedback` are kept, and Feedback is not added. Set `feedback` to false to
   skip Feedback. An explicit `feedback: true` still leaves room for only two
   other buttons, and three actions with that flag are rejected.
7. An approval notification is sent with `sticky: true` and a stable tag
   (the caller's `tag`, or `hf-approval-<id>` when omitted). Its actions are
   Approve (`NOTIFICATION_APPROVE::<notification id>`, no text input), Open
   (a URI action for `url`), and Feedback. Tapping Open or the body does not
   dismiss it. An Approve tap is stored as feedback text `approve` with
   `who` set to `<recipient>/device`, using the same idempotent reply key as
   a typed `approve`, and the broker replaces the notification by tag with
   "Approved ✓".
8. A reply with text becomes a `kind=notification` feedback row linked to
   that notification id. `list_notifications` returns the feedback, its
   webhook delivery, and later triage actions with the notification.

## Workflow report flow

Workflow reports are human-submitted "please investigate" records.

1. A workflow adds `homelab.workflow_report_button("<workflow-slug>")` to a
   notification.
2. Joe taps Report and types what went wrong.
3. The workflow's own listener receives the
   `mobile_app_notification_action` event.
4. The workflow calls `record_workflow_report` with the slug, the text, and
   optional source, notification id, and raw event.
5. The server stores the report with status `reported`.

Reports are records only. The server does not start Codex, Cursor, GitHub
issues, or webhooks. A future investigator service can read reports with
`list_workflow_reports` or `get_workflow_report` and own repository selection,
sessions, logs, and pull requests.

## Feedback

Feedback is shared across notification replies, tailnet pages, and voice
clients. It is not an LLM feature. The broker stores the received event,
webhook delivery, and triage actions in additive tables in the notification
SQLite file. Existing notification columns are unchanged. That additive
schema is normal tier.

`POST /v1/feedback` takes `kind` (`notification`, `ui`, or `voice`), `service`,
free text, and optional surface, page, route, item id, app version, app
commit, user agent, and `attachment_ref`. `attachment_ref` is a reference.
Raw uploads are rejected. `notification` kind requires `notification_id` and
copies that notification's title, body, and tags into the webhook.

Delivery posts to the process environment variables
`GROK_FEEDBACK_WEBHOOK_URL` and `GROK_FEEDBACK_WEBHOOK_KEY`. Those are not the
GitHub Actions secret names. homelab-config stores
`HOMELAB_FUNCTIONS__GROK_FEEDBACK_WEBHOOK_URL` and
`HOMELAB_FUNCTIONS__GROK_FEEDBACK_WEBHOOK_KEY`. `render-service-env` strips
the `HOMELAB_FUNCTIONS__` prefix before the container starts, matching
`GROK_PEBBLE_WORK_WEBHOOK_URL` and `GROK_PEBBLE_WORK_WEBHOOK_KEY`. If either
process variable is unset, delivery status is `not_configured` and nothing is
posted. A configured webhook is retried up to three times with waits of 0.25s
and 0.5s. The key is not logged. The same idempotency key and text returns
the original row. The same key with different text is `409`.

`POST /v1/feedback/{id}/actions` records `triaged`, `pr_opened`, `deployed`,
or `declined`. `pr_opened` and `deployed` require an `http` or `https` link.
Repeating the same action and link returns the original row.

For a notification reply the webhook type is `homelab.notification_feedback.v1`.
UI and voice use `homelab.feedback.v1`. Both include `kind`, ids, title, body,
service, tags, text, timestamp, source, and `attachment_ref`.

### Widget and Reader

`GET /v1/feedback/widget.js` is public and contains no broker token.
`homelab-functions` is `route_auth: api_token`. Reader at
`reader.home.feocco.com` is `route_auth: authentik_oidc` and already has the
broker token on the server. The widget therefore posts to the page origin
(`/v1/feedback`) with credentials and never adds an `Authorization` header.
A cross-origin browser call to this broker, including one with an
`Origin: https://reader.home.feocco.com` header, still gets `401` until
something that holds the token forwards it.

Reader follow-up, not this service: after the existing Authentik session
check, proxy `POST /v1/feedback` to homelab-functions and set
`Authorization: Bearer $HOMELAB_FUNCTIONS_TOKEN` on that upstream request.
Until that proxy exists, the widget shows that the page cannot submit.
The one-tag embed is:

```html
<script
  src="https://homelab-functions.home.feocco.com/v1/feedback/widget.js"
  data-service="reader"
  data-surface="article"
  defer
></script>
```

The button stays collapsed in a corner. It reads `data-item-id`,
`data-service`, `data-surface`, `data-app-version`, and `data-app-commit`
from the script tag or from `<html>`, and it sends the current page URL and
route with `kind=ui`. It only arms itself on `*.home.feocco.com`, `*.ts.net`,
or localhost.

## Catalog flow

`homelab-config` generates the service catalog and the Smoke Signal target
list during deploy and mounts them into the container. `get_service_catalog`
and `get_smoke_signal_targets` check the bearer token and return the files
unchanged. Runtime checkers get a cacheable view of the homelab without
cloning `homelab-config`.

## Pull request reviews

`post_pr_review` posts one GitHub pull request review as a GitHub App, not as
Joe. The server reads `SECOND_EYE_APP_ID`, `SECOND_EYE_APP_PRIVATE_KEY`, and
`SECOND_EYE_REPO_ALLOWLIST` from the process environment. It mints a short-lived
app JWT, exchanges it for an installation token scoped to that repository, and
submits a review whose event is always `COMMENT`. A request that includes
`APPROVE` or `REQUEST_CHANGES` is ignored; those events are not accepted
fields. Repositories outside the allowlist are rejected. Pull requests whose
author login ends in `[bot]` are rejected as a backstop. Missing app
configuration returns 503 and no GitHub call is made. The private key and
installation tokens are never logged.

The GitHub App itself is installed later. This repository only adds the broker
endpoint, the client method, and the MCP tool. Secrets are not declared in
homelab-config in this change.

## Credit alerts

The broker sends the push itself through the Home Assistant notify client. `dry_run` on `report_credit` classifies against the stored snapshot and returns the rendered push and the Home Assistant payload without sending it or writing the ledger. `report_credit` records an error, a success, or a balance for xAI, X, OpenAI, or Cursor. `pirate-radio` and a future `homelab-monitor` exporter call it with the service token. `get_credit_status` returns the stored state. Pebble STT failures are classified on the same path. Nothing in this feature calls a billing API.

Each provider is `ok`, `low`, or `out`. The low line is the larger of the provider floor and seven days of the latest daily burn. xAI, OpenAI, and Cursor use a $5 floor. X uses $2. A balance at or below zero, or a classified credit error, moves the provider to `out`. A balance below the low line moves it to `low`. It returns to `ok` when the balance reaches the low line plus the larger of $1 and 10% of the line, or when a success arrives while the provider is `out`. Joe gets one push on each state change. A later report at least 24 hours after the last out push sends one reminder. The group is `api-credits` and the tag is `api-credits-<provider>`. The only button is Open billing.

A balance report names the apps that depend on the provider. Defaults are Pirate Radio, Pebble, and Home Assistant for xAI, Pirate Radio for X, Home Assistant for OpenAI, and Pirate Radio for Cursor. `CREDIT_AFFECTED_APPS` is a JSON object. Each key replaces that provider's list. `Config.credit_affected_apps` does the same for a process that builds config in code. The reporting service stays in `credit_provider_state.services_json` and in the status `services` field. Error and success pushes still describe those recorded services.

Migration 1 adds `credit_provider_state` to the existing notification ledger file on process start. A second open does not insert another `schema_migrations` row.

## Security model

- Every protected `/v1` action requires `Authorization: Bearer $HOMELAB_FUNCTIONS_TOKEN`,
  compared in constant time. Missing or wrong tokens get `401`.
  `GET /v1/feedback/widget.js` is the public exception. It is a script with no
  token in it. `POST /v1/feedback` still requires the bearer token.
- The token lives in the server and caller environments. The client, MCP
  server, plugin manifest, and docs page never embed it. MCP error output
  redacts it.
- `GET /docs` sends a Content-Security-Policy with `connect-src 'none'` and
  hash-pinned inline script and style. The page cannot send requests, so it
  cannot run authenticated calls or leak a pasted token.
- The broker has no generic state, event, or service-call route. Adding one
  would turn the token into Home Assistant admin access.

## Pebble ring relay

`POST /v1/pebble` accepts the Pebble Index webhook and forwards JSON to one
Grok webhook chosen by press count. Both hold gestures post to this route.
`single-click-hold` goes to the personal webhook,
`GROK_PEBBLE_WEBHOOK_URL` and `GROK_PEBBLE_WEBHOOK_KEY`. That pair is the
existing `pebble-ring-intake` destination. `double-click-hold` goes to the
work webhook, `GROK_PEBBLE_WORK_WEBHOOK_URL` and
`GROK_PEBBLE_WORK_WEBHOOK_KEY`. Neither pair has a default URL or key. If
either value in a pair is unset, the route keeps the archived delivery, returns 200
`accepted` with code `webhook_not_configured` (personal) or
`work_webhook_not_configured` (work), logs that code, and
does not forward the event. A missing work pair does not fall back to
the personal webhook. Any other trigger,
including `test-event`, is 400 `unknown_press_count` and is not forwarded.
The ring posts `multipart/form-data` for each hold gesture. When a recording
has no transcription, the server transcribes it with xAI and forwards
only JSON if the transcript is non-empty. An empty transcript is 200
`accepted` with code `empty_transcript` and is not forwarded. The event id
is stored in SQLite and dedupes across a restart.
Only allowlisted Pebble fields and the `ring_id` leave the host, timestamps
must be within five minutes of the server clock, and duplicate detection
happens before an attached audio file is persisted.

### Ring identity

Index webhook protocol version 1 has no device field. The delivery id does
carry one: the app builds a recording's `X-Index-Delivery` as
`ring_<device id>-<collection index>-<uuid>` (`RingSync.kt` in
coredevices/mobileapp), with a 12-hex-digit device id that stays the same for
every recording from one ring. `ring_id_for_event` uses that device id,
lowercased, as the ring id (`ring_id_source: delivery-id`). Text-only
deliveries (`text-<n>`) and ids this server derives have no device id, so
they fall back to the ring whose bearer token signed the request
(`ring_id_source: token`): `PEBBLE_RING_TOKEN` is `PEBBLE_RING_ID` (default
`ring-1`), and `PEBBLE_RING_TOKENS` adds `ring_id=token` pairs. A `ring_id` or
`device_id` form field is ignored. Gesture routing is the same on every ring,
and rings may share one URL and one token.

Logs name an event by `event_log_id`, the first 16 hex digits of
`sha256(event_id)`, which is also the suffix of its archived file name. Raw
event ids embed the device id, so they never reach the logs.

### Audio archive

`homelab/pebble_archive.py` keeps every recording permanently, with no TTL:

    pebble-audio/<ring_id>/<YYYY>/<MM>/<DD>/<YYYYMMDDTHHMMSSmmmZ>_<sha256(event_id)[:16]>.m4a
    pebble-audio/<ring_id>/<YYYY>/<MM>/<DD>/<same>.json

Dates are UTC, from `recordedAt`. The `.m4a` holds the uploaded bytes exactly
(AAC-LC, mono, 16 kHz from the ring), never re-encoded. The sidecar
(`schema: pebble-clip/1`) records the event id, ring, gesture, recorded and
received times, transcript and its source (`ring` or `xai-stt`), the audio
sha256 and size, codec, sample rate, channels and container duration read
from the MP4 boxes, and the Pebble form fields and `X-Index-*` headers with
auth, signature and secret-named fields dropped. Files are written to a temp
name and renamed. The path depends only on the ring, the recording time and
the event id, and an existing clip is never overwritten, so retries converge.
Audio is archived before the forward, so a webhook failure or a missing work
destination still keeps the recording. Audio files from before this change
stay where they were, flat under `pebble-audio/`, and are no longer deleted.

`python -m homelab.pebble_archive manifest [--root DIR] [--out FILE] [--verify]`
writes one JSONL row per clip (`audio_path` relative to the root, transcript,
ring, gesture, recorded time, duration, sample rate, codec, sha256, event id).
`--verify` recomputes each sha256.

Size: the ring's AAC is about 24 to 32 kbit/s, so roughly 11 to 15 MB per hour
of speech, plus about 1 KB of sidecar per clip. The 9 MiB request-body limit is
scoped to this route; other routes keep aiohttp's default 1 MiB limit.

The route is declared in `HTTP_ONLY_OPERATIONS` in `homelab/access.py`, not in
`ACCESS_VECTOR`. The ring token is `PEBBLE_RING_TOKEN`. Putting this route in
the shared registry would authorize it with `HOMELAB_FUNCTIONS_TOKEN` and
would publish a JSON client method and an MCP tool. The client and MCP speak
JSON with that shared token, and a tool that accepted the recording would put
raw audio on the agent path. OpenAPI and `GET /docs` still document the
route. `tests/test_access_vector_parity.py` asserts it is absent from the
client and from `tools/list`.

Joe sets this URL in the Pebble app:

`https://homelab-functions.home.feocco.com/v1/pebble`

That hostname is the existing private route in homelab-config
(`services/homelab-functions/ops.yaml`). Caddy reverse-proxies it to port
8091 with no Authentik gate. On the LAN, UniFi DNS resolves the name to the
Mac mini. Off the LAN, the existing DNS-only record points at the Mac mini
tailnet address `100.81.237.11`. No DNS, Cloudflare, or Tailscale change is
required. The phone sends `Authorization: Bearer $PEBBLE_RING_TOKEN`.

The same host already serves the app over Tailscale HTTP on port 8091
(`hosts/macmini/tailscale-serve.yaml`). If the ring app cannot use the HTTPS
name, the phone can use `http://100.81.237.11:8091/v1/pebble` or
`http://maclabs-mac-mini.taildf3445.ts.net:8091/v1/pebble` while it is on the
tailnet.

homelab-config follow-up, not part of deploying this image: declare
`GROK_PEBBLE_WORK_WEBHOOK_URL` and `GROK_PEBBLE_WORK_WEBHOOK_KEY` on
`homelab-functions` `optional_env` in `service-secrets.yaml`. Do not add them
to the required `env` list. `render-service-env` does not read `optional_env`,
so also render `HOMELAB_FUNCTIONS__GROK_PEBBLE_WORK_WEBHOOK_URL` and
`HOMELAB_FUNCTIONS__GROK_PEBBLE_WORK_WEBHOOK_KEY` into container
`GROK_PEBBLE_WORK_WEBHOOK_URL` and `GROK_PEBBLE_WORK_WEBHOOK_KEY` when those
GitHub secrets are set, and skip them when they are unset. Leave the route,
DNS, and Tailscale Serve config as they are. The container
already mounts `./data` on `/app/data`, which holds the dedupe ledger and the
permanent audio archive. `GET /docs` on the existing service is the catalog
`docs_url` for this API, so the catalog generator does not need a new path.

## Ring catch-up

Bot posts its latest status for Joe to `POST /v1/status/joe`. A personal-gesture
recording that is only "catch me up" (or `POST /v1/catchup/joe`) speaks that
status with Grok TTS and notifies Joe. The notification opens
`https://homelab-functions.home.feocco.com/listen/<token>`.

`/listen/{token}` is in `IDP_GATED_ENDPOINTS`, outside `/v1`. homelab-config
puts every path except `/v1/*` and `/health` behind
Authentik forward auth for this hostname, restricted to `homelab-owners`.
Caddy strips client `X-Authentik-*` headers and copies Authentik's, and the
handler answers 401, before any token lookup, unless `X-Homelab-Proxy-Auth`
matches `HOMELAB_FUNCTIONS_PROXY_SECRET` (constant-time compare) and
`X-Authentik-Username` is non-empty (fail closed, ADR 0002). Only Caddy's
authenticated handle sets the proxy header, after forward auth, so a caller
that reaches :8091 directly (tailscale-serve or `host.docker.internal`) can't
forge the identity (HL-SEC-011). With the secret unset, every `/listen`
request gets 401. The link token is a
second factor: 24 bytes from `secrets` (192 bits), stored only as its sha256
(row key and file name), valid for 7 days, then deleted with its MP3 by an
hourly sweeper. Unknown, expired, malformed and file-missing tokens get the same 404 with `Cache-Control: private, no-store` and `Referrer-Policy: no-referrer`.
Ten misses from one client, or a hundred overall, in ten minutes return 429.
The token is redacted from app logs and tracebacks, from the notification
ledger, and from Caddy logs (homelab-config). Status text is scrubbed of
configured secret values and token-shaped strings when stored, and the
catch-up refuses to speak or send text that still holds one.

The next personal press-and-hold within 30 minutes of a catch-up whose status
ended in a question is forwarded with `reply_to` naming that question.

## What changes together

Adding or changing a protected action touches all of these in one change:

1. The `AccessOperation` in `homelab/access.py`, including its domain.
2. The handler mapping in `homelab/server.py`. The server refuses to start if
   the mapping and the registry differ.
3. The `HomelabFunctionsClient` method and module helper in
   `homelab/client.py`.
4. The skill entry in `skills/homelab-functions/SKILL.md`.
5. The contract and behavior tests in `tests/test_access_vector_parity.py`.
6. A `CONSUMERS` row in `homelab/consumers.py` if a new caller uses it, plus
   this document's caller matrix.

The MCP tool, OpenAPI operation, and `/docs` card follow from the registry
with no extra code.

`POST /v1/pebble` does not follow that list. A change to it updates
`HTTP_ONLY_OPERATIONS`, the handler, OpenAPI, `GET /docs`, and the parity
test that proves the client and MCP still omit it. Press-count routing stays
on this route. It does not add a client method, an MCP tool, or a second path.

## Cameras and vision checks

`get_camera_snapshot` signals a WebRTC session through Home Assistant's `camera/webrtc/offer` WebSocket command on a dedicated `HomeAssistantWebSocketClient` connection, and receives media with aiortc. Home Assistant's `/api/camera_proxy` cannot produce a still from WebRTC-only Nest cameras, so this is the only path that returns a real frame for them. ICE servers come from `camera/webrtc/get_client_config`, with TURN over TCP tried first so the session also works where outbound UDP is blocked. The capture keeps reading until a frame passes a mean-luma and luma-spread threshold, waits a short settle period, encodes the last real frame as JPEG with PyAV, and closes the socket, which ends the camera session. A semaphore caps concurrent sessions at two. Snapshots go to `CAMERA_SNAPSHOT_DIR` (default `/app/data/camera`, one folder per UTC day) with a JSON sidecar, and a daily sweep removes folders older than `CAMERA_RETENTION_DAYS`.

Snapshot sources are pluggable (`homelab/snapshot_sources.py`) and tried in the order `SNAPSHOT_SOURCES` gives (default `google_home_web,ha_webrtc_hold,sdm_quick`). `google_home_web` asks the private nest-web-snapshot service (`NEST_WEB_SNAPSHOT_URL`, `NEST_WEB_SNAPSHOT_TOKEN`) for a frame copied from the Google Home web live view, 1920x1080 in about 3 to 6 s; it is skipped while either variable is unset. `ha_webrtc_hold` is the same Home Assistant WebRTC client held until a real frame is at least 1920 wide (the Nest stream can step up from 640x360 after about 45 s), keeping the widest real frame when `SNAPSHOT_HOLD_SECONDS` (75) runs out. `sdm_quick` is the original first settled frame. Every snapshot's sidecar and every `vision_results` row records `source`, `width`, `height` and `fallback` (the sources that failed first, as `name:code`). The whole chain is capped at `SNAPSHOT_CHAIN_SECONDS` (80, under the 90 s client timeout): a source that runs out of its share is cancelled and recorded as `name:chain_budget`, and each source leaves 10 s for the ones behind it. `NEST_WEB_SNAPSHOT_TOKEN` is in the log redaction list.

`run_vision_check` sends the JPEG to Grok vision (`VISION_MODEL`, default `grok-4.7`) with a strict JSON schema whose `state` enum is the check's labels. Results are appended to `vision_results` in `VISION_LEDGER_PATH` (default `/app/data/vision.sqlite3`). A check's policy notifies Joe only when it is enabled, the state is one of its alerting states, confidence meets `min_confidence`, the state changed from the last known state (when `on_change_only`), and fewer than `max_per_day` notifications went out in the last 24 hours. The registry loader rejects any recipient other than Joe. A one-minute scheduler runs checks whose schedule is enabled at their local times; a slot more than an hour old is skipped.

A check may define `crop`: a normalized box with padding. `crop_and_upscale` decodes the stored JPEG with PyAV, crops the padded box on even pixel boundaries, upscales it with Lanczos so its short side reaches `min_short_side`, and saves it as `<image_ref>-crop.jpg` (mode 0600, like every snapshot). The vision call receives the crop; `image_ref` still names the full frame. Nest WebRTC streams arrive at 640x360: the answer carries no resolution choice, and decoded frames from the sun room, garage, and backyard cameras were all 640x360. Dependencies are installed from `uv.lock` through the committed `requirements.txt` and `requirements-dev.txt` (`uv export --frozen --hashes`) with `pip install --require-hashes --only-binary=:all:`, in the image and in `scripts/verify`. Regenerate both files after changing `uv.lock`.
