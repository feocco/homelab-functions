---
name: verify-notifications
description: >-
  Formally check notify_joe, notify_jess, record_notification_action, and
  list_notifications. Use when changing homelab/notification_ledger.py,
  homelab/action_recorder.py, the notify or notification routes in
  homelab/server.py, or specs/notification/.
---

# Verify notifications

The broker's notification ledger is where a wrong row is expensive: Joe gets
a second buzz, or a tap is stored where the caller never sees it. This skill
checks that lifecycle with TLC and with Hypothesis. Read a TLC result with
the pstack `/statechart` skill. It turns an invariant violation into the
shortest path in plain words, and it draws the state chart when the check
passes. Do not copy `/statechart` commands out of another checkout; they
change between releases.

## Run

From the repo root, with Java 21:

```bash
python3 specs/notification/check.py
```

That downloads TLC 2.19 (`tlaplus` 1.7.4, checksum pinned in the script) into
`specs/notification/.tlc/` if needed, then runs one worker, fingerprint
polynomial 1, breadth-first. The pass config must finish with no error. Five
other configs must fail, and each trace must match the file in
`specs/notification/traces/`. A changed trace is a failure until you mean the
new trace and refresh it with `python3 specs/notification/check.py --accept`.

The same properties on the Python code:

```bash
./.venv/bin/pytest -q tests/test_notification_properties.py
```

`./.venv/bin/pytest -q` runs them with the rest of the suite. Four tests are
`xfail(strict=True)` because the current code breaks those properties. A fix
that makes one pass will fail CI until you delete that mark.

## What was checked

`notify_joe` and `notify_jess` both call `notify_recipient` in
`homelab/server.py`. That makes one Home Assistant call. Timeout is HTTP 504
and Home Assistant rejection is HTTP 502. Neither writes a row.
`NotificationLedger.record_sent` runs only after Home Assistant accepts, and
it inserts one row with status `sent`. There is no retry in the broker and
no dedup of sends. A second POST is a second notification.

`record_notification_action` and `record_notification_action_event` in
`homelab/action_recorder.py` both call `NotificationLedger.record_action`.
Three connections run in order: `_existing_action`, then
`_latest_matching_notification_id`, then the insert. The insert writes the
id from the lookup, even if a newer row landed in between. A match uses the
same tag, and the same group when the action named one. No tag stays
unattached. A match sets that row to `responded`.

`list_notifications` reads the notification rows, then reads each row's
actions on a new connection.

The model does not store a clock. Order is the phase of each request
(`idle`, `calling`, `accepted`, `recorded`, `failed`) and how many rows
existed when an action was committed. `failed` is the 502 and the 504; both
leave no row.

## Properties

These hold for the real code, inside the bounds below. Each line is the
invariant name in `specs/notification/Notification.tla`.

- `NoDanglingAttachment`. An action's notification id is empty or a row that exists. A dangling id would show a tap on a notification that was never stored.
- `RespondedSticks`. Once a row is `responded`, it stays `responded`. A caller polling for a reply would otherwise think Joe had not answered.
- `OneRequestOneDelivery`. One notify request accepts Home Assistant at most once and inserts at most one row. The broker does not dedupe a second POST; that second POST is a second request.
- `NoRowBeforeRecord`. A call that is still in flight, refused, or timed out has no row. `accepted` has no row yet either, because `record_sent` has not run.
- `RecordedHasOneRow`. A request that reached `recorded` has one row.
- `StatusVocabulary`. A stored row is `sent` or `responded`. There is no separate created, delivered, or failed status.
- `AttachmentMatchesTag`. An attached action uses that row's tag.
- `AttachmentMatchesGroup`. When the action named a group, the row's group is the same.
- `MissingTagStaysUnattached`. An action with no tag is stored and not attached.
- `StoredStatusMatchesActions`. In the database, a row is `responded` exactly when an action points at it.
- `AttachedToLookup`. The id written is the latest match among the rows that existed when the lookup ran.

These do not hold. The checker must keep finding them. Do not weaken the invariant to make it pass.

- `AtMostOneActionPerKey`. The same action, tag, and group (and, in Python, the same event JSON) is stored once. Two overlapping `record_action` calls can both pass the check and both insert. Trace: `specs/notification/traces/duplicate-action.txt`.
- `TapAfterAcceptIsVisible`. A tap after Home Assistant has accepted, and before `record_sent`, is on that notification. The tap is stored with no notification id, and the new row stays `sent`. Trace: `specs/notification/traces/tap-before-record.txt`.
- `ListStatusAgreesWithActions`. A list result does not show `sent` together with an action that is already attached. The two reads can straddle the commit. Trace: `specs/notification/traces/torn-list.txt`.
- `AttachedIdWasLatestAtInsert`. A tap that did attach points at the latest match that existed when the insert ran. A newer row can be committed after the lookup and before the insert, and the tap keeps the older id. Trace: `specs/notification/traces/stale-match.txt`.

`OneRequestOneDelivery` fails only in the deliberate broken config
(`BrokenRetry = TRUE` in `NotificationBroken.cfg`), where `BugRetrySend`
delivers the same request again. That action is not in `notify_recipient`.
Trace: `specs/notification/traces/broken-retry.txt`.

Plain-language walkthrough of every trace: `specs/notification/EXPLANATION.md`.

## Bounds

`Notification.cfg`: two requests, tags `t1` and `t2`, groups `g1` and `g2`,
two stored actions, two writers (`http` for `POST /v1/notifications/actions`,
`recorder` for the background listener), one action name (`approve`). The
pass run finishes in a few minutes.
TLC may print a fingerprint-collision probability around `1e-7`. The search
is exhaustive breadth-first aside from that. One worker keeps the failing
traces stable.

The model uses one recipient. `notify_jess` is the same ledger path as
`notify_joe`; the row does not store which phone was called. The Hypothesis
machine calls both routes and checks the Home Assistant service name.

The model uses one event payload. The Python tests use two event bodies,
because the dedup key includes `event_json`.

## Left out

Button validation, bearer auth, workflow reports, credit-alert pushes, the
Home Assistant WebSocket frames, and the recorder's reconnect loop. A
reconnect that delivers the same mobile event again is another
`record_action`, which the model already has. The recorder does not resend
the notification.

## Coverage

Confirmed against the Python below. Move `sync_commit` forward only after
you have re-read those functions, rerun both commands, and the model still
describes them. A green TLC run does not by itself mean the model still
matches the code.

sync_commit: a298e07c9c537c9370591e39b707c61bb3d78904

- `homelab/server.py`: `notify_joe`, `notify_jess`, `notify_recipient`, `list_notifications`, `record_notification_action`
- `homelab/notification_ledger.py`: `record_sent`, `record_action`, `_existing_action`, `_latest_matching_notification_id`, `list_notifications`, `_notification_from_row`, `_actions_for_notification`
- `homelab/action_recorder.py`: `record_notification_action_event`

## When the code changes

If a change touches the functions above, update the TLA+ actions in the same
change. An action in the model is one step the code can take without the
other writer running in the middle. `BeginAction`, `ResolveMatch`, and
`CommitAction` are split because the duplicate check, the lookup, and the
insert do not share a connection.
`HaAccept` and `RecordSent` are split because the phone can already show the
notification before the insert.

Replay a new TLC counterexample on `NotificationLedger` before calling it a
product bug. The xfail tests are those replays for the known gaps. If
Python does not do what the trace says, the model is wrong; fix the model,
do not "fix" the code to match it.

A removed check should make a property fail. The broken config is that
demonstration for `OneRequestOneDelivery`. For the duplicate-action property,
deleting the `_existing_action` early return makes
`test_replaying_the_same_action_stores_one_row` fail. Put the code back
after you have seen the failure.

After merges that changed the covered files without this skill, use
`/maintain-formal-verification-skill`.
