# Notification checks, in plain language

TLC checks a TLA+ description of the notification ledger. The Python tests
use Hypothesis to run random sequences of the same operations on the real
broker.

## What the code actually does

`notify_joe` and `notify_jess` both call `notify_recipient`.
`Catchup.deliver` uses the same three ledger calls. The broker does not
retry. A second POST is a second notification.

1. The caller sends a title and a message, and may send a tag and a group.
2. `begin_notification` inserts one row with status `pending` and returns
   its id before the Home Assistant call.
3. The broker makes one Home Assistant call.
4. If Home Assistant accepts, `finish_notification` sets that row to
   `sent`. The update has no status predicate, so a tap that already set
   `responded` is written back to `sent`. The action row stays.
5. If the call times out, the broker returns 504. If Home Assistant
   rejects the call, it returns 502. Both call `fail_notification`, which
   sets `failed` only while the row is still `pending`. A tap that already
   set `responded` is left `responded`.
6. A button tap is stored by `POST /v1/notifications/actions` or by the
   background recorder. Both call `record_action`.
7. The same tap (same action, tag, group, and event JSON) is meant to be
   stored once. The duplicate check, the lookup, and the insert are three
   separate database connections. The insert uses the id from the lookup.
8. Tag match allows `pending`, `sent`, and `responded`. It skips `failed`.
   A lone failed row is not tag-matched and stays `failed`. A sent row
   followed by a failed row with the same tag matches the sent row. A tap
   with no tag is stored and left unattached. A match sets that row to
   `responded`.
9. An action that already carries a notification id is outside the TLA
   model. That path can attach to a failed row, and the update then sets
   the row to `responded`.
10. `list_notifications` reads the rows, then reads each row's taps on a
    second connection.

`_send_credit_push` still calls Home Assistant and then `record_sent`. A
failed credit push writes no row. That path is not this model. The
duplicate-action, torn-list, and stale-match tests call `record_sent` and
`record_action` directly, because those races are in `record_action`.

A started notify has one row from the moment it starts. Failed rows count.
One request accepts Home Assistant at most once and has at most one row.

## Properties that hold

Inside the bound in `Notification.cfg` (two requests, one tag `t1`, one
group `g1`, two taps, two writers) TLC found no state that breaks these.
Two tags and two groups do not finish inside the model-check job.
Hypothesis still draws `t1`, `t2`, `g1`, and `g2` on the real routes. The
names are the invariants in `specs/notification/Notification.tla`.

- An action's notification id is empty or a row that exists.
- One notify request accepts Home Assistant at most once and has at most
  one row.
- A request that has left `idle` has exactly one row. An idle request has
  none.
- A 502 or a 504 is not a delivery. The acceptance count stays zero.
- While the call is in flight or accepted, the row is `pending`, or
  `responded` if a tap landed first. After failure it is `failed`, or
  `responded` if the tap landed first. After finish it is `sent`, or
  `responded` if a later tap lands.
- A stored row is `pending`, `sent`, `responded`, or `failed`.
- After a tag-matched tap commits, that row is not left `failed`.
- An attached action uses that row's tag, and the row's group when the
  tap named a group.
- A tap with no tag is not attached.
- The id written is the latest eligible row among those that existed when
  the lookup ran. Later status changes do not rewrite that id.
- A tag-matching tap while a request with that tag is still in the call,
  or accepted and not yet finished, attaches to a row. The pending row
  already exists.

Hypothesis checks the same ideas on the real routes, one HTTP call at a
time. After `notify` returns, a failed row is `failed` and a later
`record_action` on a successful row stays `responded`, because
`finish_notification` has already run. Row ids include failed rows. The
shadow matcher skips status `failed`, as
`_latest_matching_notification_id` does.

## The deliberate bug, and its trace

`BugRetrySend` is not in the broker. It is enabled only in
`specs/notification/NotificationBroken.cfg`. After a request has been
accepted and finished, it delivers that same request to the phone again
and inserts a second row. `OneRequestOneDelivery` says that must not
happen. TLC's shortest trace:

1. Nothing has been sent. Both request slots are idle. The ledger is empty.
2. `StartSend`. The first request is calling Home Assistant. One row,
   status `pending`.
3. `HaAccept`. Home Assistant accepted it once. The row is still
   `pending`.
4. `FinishNotification`. That row is `sent`. Home Assistant has been
   called once.
5. `BugRetrySend`. Home Assistant has now been called twice for request 1,
   and there are two `sent` rows, both for request 1.

Joe gets a second buzz for one request, and the ledger looks like two
notifications. The pass config turns this step off, and TLC reports no
error. The saved trace is `specs/notification/traces/broken-retry.txt`.

## Gaps the real code has

These are not the deliberate bug. TLC finds them on the model of the code
as it is. The Python tests assert the property and are marked
`xfail(strict=True)`, so the suite stays green while the bug remains, and
goes red if the bug disappears and the mark is left behind.

### The same tap can be stored twice

`record_action` looks for an existing row, closes that connection, looks
up a matching notification on a second connection, then inserts on a third.
The HTTP caller and the background recorder can both be in that gap. TLC's
shortest trace does not need a notification.

1. The ledger is empty.
2. The HTTP caller starts recording Approve for tag `t1`, group `g1`. It
   has checked, and it has not inserted.
3. The recorder starts recording the same Approve. It also sees no row.
4. Each of them looks up a notification and finds none.
5. The HTTP caller inserts. One action, not attached to anything.
6. The recorder inserts. Two actions, same action, same tag, same group.

The Python test does the same overlap after a real `record_sent`, using a
barrier so both calls have finished the check before either insert. Trace:
`specs/notification/traces/duplicate-action.txt`.

### A tap before finish is stored, and the row ends sent

The old gap was a tap before any row existed. That is not the bug now.
`begin_notification` has already inserted `pending`, so a tag-matching tap
attaches. `finish_notification` then writes `sent` and keeps the action.
`TapAfterAcceptIsVisible` holds. `StoredStatusMatchesActions` does not.
The same gap is "once `responded`, it stays `responded`." TLC's shortest
trace:

1. `StartSend`. One row, status `pending`, and the call is in flight.
2. `HaAccept`. Home Assistant accepted once. The row is still `pending`.
3. Approve for that tag and group checks for a duplicate.
4. The lookup finds the pending row and remembers its id.
5. Approve inserts and sets the row to `responded`. The action points at
   that row.
6. `FinishNotification` writes `sent`. The action is still there.

The list shows `sent` together with the tap. The Python test records the
tap inside the Home Assistant call, which is the window before accept
returns, and then `finish_notification` runs. The action assertion passes.
The status assertion is the strict xfail. A change that drops the action
again fails the suite on the passing test. Trace:
`specs/notification/traces/finish-clobbers-responded.txt`.

### A list can show sent and the tap together

1. The notification is finished as `sent`.
2. Approve starts, looks up that row, and has not been inserted.
3. `list_notifications` reads the row. It sees `sent`.
4. Approve commits. The stored row is now `responded`, and the tap points
   at it.
5. The list reads the taps on its second connection. The result still says
   `sent`, because that word was copied from the first read, and it also
   contains the tap.

The database is consistent after both calls finish. This one list response
is not. The Python test pauses the list between the two reads and lets the
tap commit. It calls `record_sent` to create the row. Trace:
`specs/notification/traces/torn-list.txt`.

### A newer notification can arrive between the lookup and the insert

1. The first notify has started. One row, tag `t1`, status `pending`.
2. Approve for `t1` looks up the latest row and remembers that id.
3. A second notify starts. There is now a newer `pending` row with tag
   `t1`.
4. Approve inserts, still pointing at the first row.

The Python test pauses `record_action` after the lookup, calls
`record_sent` for a second notification with the same tag, then lets the
insert finish. The tap is on the older id. Match skips `failed` and
includes `pending`, `sent`, and `responded`. Trace:
`specs/notification/traces/stale-match.txt`.

## Commands

From the repo root.

```bash
python3 specs/notification/check.py
./.venv/bin/pip install -e '.[test]'
./.venv/bin/pytest -q tests/test_notification_properties.py
./.venv/bin/pytest -q
```

`check.py` needs Java 21. It downloads TLC itself. The pass config takes
under a minute. The five traces are compared to the files under
`specs/notification/traces/`.

To print only the deliberate retry trace, after the jar has been downloaded:

```bash
cd specs/notification
java -XX:+UseParallelGC -Xmx2g -jar .tlc/tla2tools.jar \
  -workers 1 -fp 1 -cleanup \
  -config NotificationBroken.cfg Notification.tla
```

Exit code 12 and the text `Invariant OneRequestOneDelivery is violated`
are the expected result. The pass config is `Notification.cfg`. That one
must exit 0.
