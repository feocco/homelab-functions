---
name: homelab-functions
description: >-
  Use the homelab-functions broker for named actions such as notify_joe,
  notify_jess, list_notifications, record_notification_action,
  get_service_catalog, get_smoke_signal_targets, submit_feedback,
  list_feedback, get_feedback, record_feedback_action, record_workflow_report,
  list_workflow_reports, get_workflow_report, post_pr_review,
  post_status_update, send_catchup, report_credit, get_credit_status,
  get_camera_snapshot, get_camera_image, run_vision_check,
  list_vision_checks, and house_signal.
  For Home Assistant state,
  events, and service calls, use homelab.HomeAssistantWebSocketClient.
---

# Homelab functions

`homelab-functions` is a local broker for a fixed set of reusable actions. The action list is the `AccessVector` registry in `homelab/access.py`. Call an action with `HomelabFunctionsClient`, the HTTP API, or the homelab-functions MCP server. MCP tool names match the operation ids in that registry.

`/health`, `/docs`, `/openapi.json`, `/llms.txt`, and `/v1/feedback/widget.js` are public at the process. On the public hostname, `/docs`, `/openapi.json`, and `/llms.txt` sit behind Authentik forward-auth. `/listen/{token}` is a browser route behind Authentik. Every other `/v1` action requires `HOMELAB_FUNCTIONS_TOKEN`. The widget script does not contain that token.

Use the notification group, tag pattern, and action prefix your caller owns in the caller matrix in `docs/architecture.md` or on `GET /docs#callers`. For example, `@Rosie` uses group `rosie` and the `ROSIE_` prefix, and notifies Jess only after Joe confirms.

Do not send Home Assistant state, events, or service calls through this broker. Use `homelab.HomeAssistantWebSocketClient` for `get_states`, event subscriptions, and `call_service`.

## Notify Joe

Use `notify_joe` to send a mobile notification to Joe through the configured Home Assistant notify service. Pass a title and a message. Pass `source_bot` so a later Feedback reply can return to that sender. Add a tag, group, URL, or buttons when the phone notification needs them. A Feedback text input is included when `feedback` is omitted and you passed fewer than three buttons. Three buttons without `feedback` are kept, and Feedback is skipped. Set `feedback` to false to skip Feedback. Set `feedback` to true to require Feedback, which leaves room for two other buttons. Set `approval` to true and pass `url` (and a stable `tag` when you have one) when Joe should be able to approve from the phone. That shape is sticky, so tapping Open or the notification body does not dismiss it, and it uses all three action slots: Approve (one tap, no text input), Open (the `url`), and Feedback. Do not pass `buttons` or set `feedback` to false with `approval`. An Approve tap is recorded as feedback text `approve` with `who` set to `joe/device`, routed like a typed reply, and replaces the notification with "Approved ✓".

## Notify Jess

Use `notify_jess` for the same kind of notification, routed to Jess, including the `approval` shape and `source_bot`. Do not call `notify_joe` when the recipient is Jess.

## List notifications

Use `list_notifications` to read recent rows from the shared notification ledger. Filter with `group`, `tag`, and `limit` when you need a slice of that history.

## Record a notification action

Use `record_notification_action` when a service has already handled a mobile button press and needs the shared ledger to store that action. The call stores the action. It does not run the action. A `NOTIFICATION_FEEDBACK::<notification id>` reply is also stored as shared feedback.

## Submit feedback

Use `submit_feedback` for free text from a notification, a tailnet page, or a voice client. `kind` is `notification`, `ui`, or `voice`. Pass `service`, and when you have them the surface, page, route, item id, app version, app commit, and an attachment reference. Do not send raw uploads. `notification` kind requires `notification_id`.

## List feedback

Use `list_feedback` to read feedback with its webhook delivery status and triage actions. Filter with `kind`, `service`, `notification_id`, and `limit`.

## Get one feedback record

Use `get_feedback` when you already have a feedback id.

## Record a feedback action

Use `record_feedback_action` after triage. `action` is `triaged`, `pr_opened`, `deployed`, or `declined`. `pr_opened` and `deployed` require an `url`.

## Feedback widget

`GET /v1/feedback/widget.js` is a public script with no broker token. It posts to the embedding page's origin at `/v1/feedback`. That page must already be signed in through its existing auth and must proxy the POST to this broker with `Authorization: Bearer $HOMELAB_FUNCTIONS_TOKEN` added on the server. The process reads `GROK_FEEDBACK_WEBHOOK_URL` and `GROK_FEEDBACK_WEBHOOK_KEY`. Those are not the GitHub Actions secret names; homelab-config stores `HOMELAB_FUNCTIONS__GROK_FEEDBACK_WEBHOOK_URL` and `HOMELAB_FUNCTIONS__GROK_FEEDBACK_WEBHOOK_KEY`, and render-service-env strips the `HOMELAB_FUNCTIONS__` prefix.

## Service catalog

Use `get_service_catalog` to read the generated homelab service catalog. `homelab-config` owns the file. This action only returns it.

## Smoke Signal targets

Use `get_smoke_signal_targets` to read the generated Smoke Signal target list. Use it when a checker needs that file and should not clone `homelab-config`.

## Record a workflow report

Use `record_workflow_report` to store a human report that a workflow needs investigation. Pass the workflow slug and the summary text. Source, notification id, and the raw event are optional.

## List workflow reports

Use `list_workflow_reports` to read recent workflow reports. Filter with `workflow` and `limit`.

## Get one workflow report

Use `get_workflow_report` when you already have a report id and need that one record.

## Post a pull request review

Use `post_pr_review` to post one GitHub pull request review as the configured GitHub App. Pass `repo` as `owner/name`, the pull request number, the head `commit_sha`, a review `body`, and optional inline `comments` (`path`, `line`, optional `side`, and `body`; the body may include suggestion blocks). The server holds the app private key, mints an installation token, and always posts `event=COMMENT`. It cannot approve or request changes. Repositories not on `SECOND_EYE_REPO_ALLOWLIST` are rejected. Pull requests whose author login ends in `[bot]` are rejected. If `SECOND_EYE_APP_ID` or `SECOND_EYE_APP_PRIVATE_KEY` is unset, the call returns 503. Those are process environment names; this service does not read a `HOMELAB_FUNCTIONS__` prefix. The key and tokens are never logged.
## Post a status update

Use `post_status_update` to store bot's latest status for Joe, for the ring catch-up. Write `text` to be heard, in plain sentences with no markdown or links. If it ends with a question, or you pass `question`, Joe's next personal ring reply after the catch-up is forwarded with `reply_to` naming that question.

## Send a catch-up

Use `send_catchup` to speak the latest status with Grok and notify Joe. Tapping the notification opens `/listen/{token}`, which needs an Authentik sign-in (Caddy forward auth, homelab-owners only) and a random 192-bit link that expires after 7 days. The broker never returns that link, and the notification ledger stores it redacted. Pass `test: true` to title it as a test. Saying "catch me up" on the personal ring gesture does the same thing.

## Report a credit observation

Use `report_credit` when a service sees an error, a success, or a balance from xAI, X, OpenAI, or Cursor. Pass the provider, the service name, and the kind. Include the HTTP status and a redacted body for errors. The broker classifies credit outages, remembers one state per provider, and alerts Joe once per change. These actions only detect and alert. They do not buy credits. Set `dry_run` to true to classify and render the push, including the Home Assistant `service_data`, without calling Home Assistant or writing the ledger. A balance push names the apps configured for that provider, not the service that sent the report. Defaults are Pirate Radio, Pebble, and Home Assistant for xAI, Pirate Radio for X, Home Assistant for OpenAI, and Pirate Radio for Cursor. `CREDIT_AFFECTED_APPS` is a JSON object that replaces the list for each provider it names. The reporting service is still stored on the provider row.

## Read credit status

Use `get_credit_status` to read the stored state of xAI, X, OpenAI, and Cursor.

## Camera snapshots

Use `get_camera_snapshot` with a Home Assistant camera entity id to get a real still image, including from WebRTC-only Nest cameras where Home Assistant's own snapshot is a dark placeholder. The broker opens a WebRTC session through Home Assistant, waits until frames pass a brightness and contrast threshold, stores one JPEG on its private data volume, and closes the session. Expect about 5 to 15 seconds. The response carries `image_ref`; set `include_image` to also get the JPEG as base64. Use `get_camera_image` to fetch a stored snapshot later. Snapshots are kept for `CAMERA_RETENTION_DAYS` (default 30) and are never written to Home Assistant's public `/local/` folder.

## Vision checks

Use `run_vision_check` with a check name from the registry, such as `check_dog_bowl`, to capture a fresh snapshot (or reuse `image_ref`) and ask Grok vision that check's question. The result has `state` (one of the check's labels, `unknown` when the target is not clearly visible), `confidence`, `target_visible`, `reason`, `image_ref`, and `checked_at`, plus `crop_ref` when the check defines a crop. A check can set `crop` (`x`, `y`, `w`, `h` as fractions of the frame, optional `padding` and `min_short_side`, default 512): the model then sees that region, padded and upscaled with Lanczos, while `image_ref` stays the full frame and the crop is saved beside it. `get_camera_image` returns a crop when given its `crop_ref`. API-triggered checks are capped at `VISION_API_CALLS_PER_HOUR` (default 30) and answer 429 past the cap. Every run is logged; `list_vision_checks` returns the registry, each check's notification policy and schedule, and recent results. The registry is the bundled `vision_checks.json` or the file at `VISION_CHECKS_PATH`. A policy may notify only Joe, and both the policy and the schedule stay off until the registry enables them.

## House light signal

Use `house_signal` to pulse the house Hue grouped lights. Pass `color` as `blue`, `rose`, `amber`, `green`, or `lavender`. Omit `color` to use `blue`. Pass `exclude` as `office` to use the no-office grouped light. The broker sends one CLIP v2 PUT and returns `ok`, `color`, `xy`, `group`, and `bridge_status`. Unknown `color` or `exclude` returns 400. If `HUE_SIGNAL_GROUP_NO_OFFICE` is unset, `exclude=office` returns 503 and does not use the full-house group. The process reads `HUE_BRIDGE_HOST`, `HUE_APP_KEY`, `HUE_SIGNAL_GROUP_DEFAULT`, and `HUE_SIGNAL_GROUP_NO_OFFICE`. `HUE_APP_KEY` is never logged or returned.

```bash
curl -sS -X POST "$HOMELAB_FUNCTIONS_URL/v1/house-signal" \
  -H "Authorization: Bearer $HOMELAB_FUNCTIONS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"color":"amber","exclude":"office"}'
```

## Pebble ring relay

`POST /v1/pebble` is HTTP-only. It is not an MCP tool and not a `HomelabFunctionsClient` method. Each ring authenticates with its own token, `PEBBLE_RING_TOKEN` or an entry of `PEBBLE_RING_TOKENS`, and the forwarded JSON carries a `ring_id` (the device id from the delivery id, else the token's ring). Recordings are archived permanently on the service's private volume and are never forwarded. That token is not `HOMELAB_FUNCTIONS_TOKEN`. Do not send ring audio through any other action. `single-click-hold` forwards to the personal webhook, `GROK_PEBBLE_WEBHOOK_URL` and `GROK_PEBBLE_WEBHOOK_KEY`. `double-click-hold` forwards to the work webhook, `GROK_PEBBLE_WORK_WEBHOOK_URL` and `GROK_PEBBLE_WORK_WEBHOOK_KEY`. Do not add a tool or a second route for that split.

## Direct Home Assistant access

Use `homelab.HomeAssistantWebSocketClient` when you need live Home Assistant state, events, or service calls. Connect with `HomeAssistantWebSocketClient.from_env()`. Do not add a generic state, event, or service-call route to the homelab-functions server.
