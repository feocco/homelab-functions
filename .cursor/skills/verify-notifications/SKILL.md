---
name: verify-notifications
description: >-
  Formally check notify_joe, notify_jess, record_notification_action, and
  list_notifications. Use when changing homelab/notification_ledger.py,
  homelab/action_recorder.py, the notify or notification routes in
  homelab/server.py, or specs/notification/.
---

# Verify notifications

The broker's notification ledger is where a wrong row is expensive. Joe
gets a second buzz, or a tap is stored where the caller never sees it.
This skill checks that lifecycle with TLC and with Hypothesis. Read a TLC
result with the pstack `/statechart` skill. It turns an invariant
violation into the shortest path in plain words, and it draws the state
chart when the check passes. Do not copy `/statechart` commands out of
another checkout. They change between releases.

## Run

From the repo root, with Java 21:

```bash
python3 specs/notification/check.py
```

That downloads TLC 2.19 (`tlaplus` 1.7.4, checksum pinned in the script)
into `specs/notification/.tlc/` if needed, then runs one worker,
fingerprint polynomial 1, breadth-first. The pass config must finish with
no error. Five other configs must fail, and each trace must match the file
in `specs/notification/traces/`. A changed trace is a failure until you
mean the new trace and refresh it with
`python3 specs/notification/check.py --accept`.

The same properties on the Python code:

```bash
./.venv/bin/pytest -q tests/test_notification_properties.py
```

`./.venv/bin/pytest -q` runs them with the rest of the suite. Four tests
are `xfail(strict=True)` because the current code breaks those properties.
A fix that makes one pass will fail CI until you delete that mark. The
in-call tap has a separate test that is not marked xfail. It asserts the
action is on the notification. A change that drops the action again fails
that test.

## What was checked

`notify_joe` and `notify_jess` both call `notify_recipient` in
`homelab/server.py`. `Catchup.deliver` uses the same sequence.
`begin_notification` inserts one row with status `pending` before the Home
Assistant call. Timeout is HTTP 504 and Home Assistant rejection is HTTP
502. Both call `fail_notification`, which sets `failed` only while the row
is still `pending`. A tap that already set `responded` stays `responded`.
If Home Assistant accepts, `finish_notification` sets the row to `sent`
with no status predicate, so a tap that set `responded` is written back to
`sent` and the action stays. There is no retry in the broker and no dedup
of sends. A second POST is a second notification.

`_send_credit_push` still calls Home Assistant and then `record_sent`. A
failed credit push writes no row. That path is not the model.

`record_notification_action` and `record_notification_action_event` in
`homelab/action_recorder.py` both call `NotificationLedger.record_action`.
Three connections run in order. `_existing_action`, then
`_latest_matching_notification_id`, then the insert. The insert writes the
id from the lookup, even if a newer row landed in between. Tag match
allows `pending`, `sent`, and `responded`. It skips `failed`. A lone failed
row is not tag-matched. An action that already carries a notification id
can still attach to a failed row and then set it to `responded`. The model
does not include that path. No tag stays unattached. A tag match sets that
row to `responded`.

`list_notifications` reads the notification rows, then reads each row's
actions on a new connection.

The model does not store a clock. Order is the phase of each request
(`idle`, `calling`, `accepted`, `recorded`, `failed`) and how many rows
existed when an action was committed. A non-idle notify has one row from
`StartSend`. `failed` is the 502 and the 504, and the row stays in the
ledger.

## Properties

These hold for the real code, inside the bounds below. Each line is the
invariant name in `specs/notification/Notification.tla`.

- `NoDanglingAttachment`. An action's notification id is empty or a row that exists.
- `OneRequestOneDelivery`. One notify request accepts Home Assistant at most once and has at most one row. The broker does not dedupe a second POST. That second POST is a second request.
- `RequestHasItsRow`. A request that has left `idle` has exactly one row. An idle request has none. Failed rows count toward the note bound.
- `FailureDoesNotDeliver`. A 502 or a 504 leaves the acceptance count at zero.
- `PhaseStatus`. The row status follows the phase, including a tap that sets `responded` before fail or finish, and a tap that sets `responded` after finish.
- `StatusVocabulary`. A stored row is `pending`, `sent`, `responded`, or `failed`.
- `NoActionOnFailed`. After a tag-matched tap commits, the row it points at is not left `failed`. The explicit-id path is outside the model. That path also sets the failed row to `responded`.
- `AttachmentMatchesTag`. An attached action uses that row's tag.
- `AttachmentMatchesGroup`. When the action named a group, the row's group is the same.
- `MissingTagStaysUnattached`. An action with no tag is stored and not attached.
- `AttachedToLookup`. The id written is the latest eligible row among those that existed when the lookup ran. `actionLive` is that set. Later status changes do not rewrite the id.
- `TapAfterAcceptIsVisible`. A tag-matching tap while a request with that tag is in the call, or accepted and not yet finished, attaches to a row. The pending row already exists.

These do not hold. The checker must keep finding them. Do not weaken the invariant to make it pass.

- `AtMostOneActionPerKey`. The same action, tag, and group (and, in Python, the same event JSON) is stored once. Two overlapping `record_action` calls can both pass the check and both insert. Trace: `specs/notification/traces/duplicate-action.txt`.
- `StoredStatusMatchesActions`. In the database, a row is `responded` exactly when an action points at it. A tap before `finish_notification` is stored, and finish then writes `sent`, so the row is `sent` while the action still points at it. "Once `responded`, it stays `responded`" is the same gap and is not a pass invariant. Trace: `specs/notification/traces/finish-clobbers-responded.txt`.
- `ListStatusAgreesWithActions`. A list result does not show `sent` together with an action that is already attached. The two reads can straddle the commit. Trace: `specs/notification/traces/torn-list.txt`.
- `AttachedIdWasLatestAtInsert`. A tap that did attach points at the latest eligible match that existed when the insert ran. A newer row can be committed after the lookup and before the insert, and the tap keeps the older id. Match skips `failed` and includes `pending`, `sent`, and `responded`. Trace: `specs/notification/traces/stale-match.txt`.

`OneRequestOneDelivery` fails only in the deliberate broken config
(`BrokenRetry = TRUE` in `NotificationBroken.cfg`), where `BugRetrySend`
delivers the same request again. That action is not in `notify_recipient`.
Trace: `specs/notification/traces/broken-retry.txt`.

Plain-language walkthrough of every trace: `specs/notification/EXPLANATION.md`.

## Bounds

`Notification.cfg`: two requests, one tag (`t1`), one group (`g1`),
two stored actions, two writers (`http` for `POST /v1/notifications/actions`,
`recorder` for the background listener), one action name (`approve`).
Two tags and two groups do not finish inside the model-check job.
Hypothesis still draws `t1`, `t2`, `g1`, and `g2`. The pass run finishes
in under a minute.
TLC prints a fingerprint-collision probability. The search is exhaustive
breadth-first aside from that. One worker keeps the failing traces stable.

The model uses one recipient. `notify_jess` is the same ledger path as
`notify_joe`. The row does not store which phone was called. The Hypothesis
machine calls both routes and checks the Home Assistant service name.

The model uses one event payload. The Python tests use two event bodies,
because the dedup key includes `event_json`.

## Left out

Button validation, bearer auth, workflow reports, credit-alert pushes, the
Home Assistant WebSocket frames, and the recorder's reconnect loop. A
reconnect that delivers the same mobile event again is another
`record_action`, which the model already has. The recorder does not resend
the notification. `record_sent` remains the credit path. The duplicate,
torn-list, and stale Python tests call it so they can reach `record_action`
without a notify. An action string that already carries a notification id
is not in the model.

## Coverage

Confirmed against the Python below. Move `sync_commit` forward only after
you have re-read those functions, rerun both commands, and the model still
describes them. A green TLC run does not by itself mean the model still
matches the code.

sync_commit: 300ae02dee15c6bbcb96bcdca087b6fdada385cc

- `homelab/server.py`: `notify_joe`, `notify_jess`, `notify_recipient`, `Catchup.deliver`, `list_notifications`, `record_notification_action`
- `homelab/notification_ledger.py`: `begin_notification`, `finish_notification`, `fail_notification`, `record_action`, `_existing_action`, `_latest_matching_notification_id`, `list_notifications`, `_notification_from_row`, `_actions_for_notification`
- `homelab/action_recorder.py`: `record_notification_action_event`

## When the code changes

If a change touches the functions above, update the TLA+ actions in the same
change. An action in the model is one step the code can take without the
other writer running in the middle. `BeginAction`, `ResolveMatch`, and
`CommitAction` are split because the duplicate check, the lookup, and the
insert do not share a connection.
`StartSend` is `begin_notification` and the start of the Home Assistant
call. `HaAccept` and `FinishNotification` are split because
`finish_notification` runs after the call returns and writes `sent` with no
status predicate. A tap during the call already sees the pending row.

Replay a new TLC counterexample on `NotificationLedger` before calling it a
product bug. The xfail tests are those replays for the known gaps. If
Python does not do what the trace says, the model is wrong. Fix the model,
do not change the code to match it.

A removed check should make a property fail. The broken config is that
demonstration for `OneRequestOneDelivery`. For the duplicate-action property,
deleting the `_existing_action` early return makes
`test_replaying_the_same_action_stores_one_row` fail. Put the code back
after you have seen the failure.

After merges that changed the covered files without this skill, use
`/maintain-formal-verification-skill`.
