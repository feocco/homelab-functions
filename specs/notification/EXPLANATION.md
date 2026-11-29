# Notification checks, in plain language

This is the script for the explainer. The model checker is TLC, reading a
TLA+ description of the notification ledger. The Python tests use Hypothesis
to throw random sequences of the same operations at the real broker.

## What the code actually does

`notify_joe` and `notify_jess` are the same path with a different Home
Assistant service. The broker does not keep a "created", "delivered", and
"failed" status.

1. The caller sends a title and a message, and may send a tag and a group.
2. The broker makes one Home Assistant call. It does not retry.
3. If Home Assistant refuses the call, the broker returns 502 and writes
   nothing. If the call times out, it returns 504 and writes nothing.
4. If Home Assistant accepts, the broker then inserts one ledger row with
   status `sent`. The phone can already be showing the notification before
   that insert.
5. A button tap is stored by `POST /v1/notifications/actions` or by the
   background recorder. Both call `record_action`.
6. The same tap (same action, tag, group, and event JSON) is meant to be
   stored once. The "have I already stored this?" check, the "which
   notification is this?" lookup, and the insert are three separate
   database connections. The insert uses the id from the lookup.
7. The tap is attached to the latest row with the same tag. If the tap names
   a group, the row's group must match too. A tap with no tag is stored and
   left unattached. Attaching a tap sets the row to `responded`. Nothing
   sets it back to `sent`.
8. `list_notifications` reads the rows, then reads each row's taps on a
   second connection.

A second `notify_joe` with the same tag is a second notification and a
second buzz. This broker does not dedupe sends. The property that is
checked is narrower: one request is delivered at most once and recorded at
most once.

## Properties that hold

Inside a small bound (two requests, two tags, two groups, two taps, two
writers) TLC found no state that breaks these:

- A tap never points at a notification id that does not exist.
- Once a notification is `responded`, it stays `responded`.
- One notify request causes at most one Home Assistant acceptance and at
  most one ledger row.
- A refused or timed-out request leaves no row. A request Home Assistant
  has accepted but that the broker has not recorded yet also has no row.
- A recorded request has one row, and that row is `sent` or `responded`.
- A tap attached to a row uses that row's tag, and the row's group when the
  tap named a group.
- A tap with no tag is not attached.
- In the database, `responded` means some tap points at that row.
- The id written on a tap is the latest match among the rows that existed
  when the lookup ran.

Hypothesis checks the same ideas by calling the real routes in random
order: `notify_joe`, `notify_jess`, `record_notification_action`, the
recorder's event handler, and `list_notifications`.

## The deliberate bug, and its trace

`BugRetrySend` is not in the broker. It is enabled only in
`specs/notification/NotificationBroken.cfg`. After a request has been
accepted and recorded, it delivers that same request to the phone again and
inserts a second row. The rule `OneRequestOneDelivery` says that must not
happen. TLC's shortest trace:

1. Nothing has been sent. Both request slots are idle. Home Assistant has
   been called zero times. The ledger is empty.
2. `StartSend`. The first request is calling Home Assistant. Still no row.
3. `HaAccept`. Home Assistant accepted it once. The phone can show it.
   The ledger is still empty, which matches the real code: the insert has
   not run.
4. `RecordSent`. One row, status `sent`, belonging to request 1. Home
   Assistant has been called once.
5. `BugRetrySend`. Home Assistant has now been called twice for request 1,
   and there are two `sent` rows, both for request 1.

That is the counterexample. Joe gets a second buzz for one request, and the
ledger looks like two notifications. The pass config turns this step off,
and TLC reports no error. The saved trace is
`specs/notification/traces/broken-retry.txt`.

## Gaps the real code has

These are not the deliberate bug. TLC finds them on the model of the code
as it is. The Python tests assert the property and are marked
`xfail(strict=True)`, so the suite stays green while the bug remains, and
goes red if the bug disappears and the mark is left behind. They were not
fixed in this change: the edits would land in `homelab/notification_ledger.py`
and `homelab/server.py`, and the early-tap fix is not a one-line change
that is obviously the right product behavior.

### The same tap can be stored twice

`record_action` looks for an existing row, closes that connection, looks
up a matching notification on a second connection, then inserts on a third.
The HTTP handler and the background recorder can both be in that gap. TLC's
shortest trace does not even need a notification:

1. The ledger is empty.
2. The HTTP caller starts recording Approve for tag `t1`, group `g1`. It
   has checked, and it has not inserted.
3. The recorder starts recording the same Approve. It also sees no row.
4. Each of them looks up a notification and finds none.
5. The HTTP caller inserts. One action, not attached to anything.
6. The recorder inserts. Two actions, same action, same tag, same group.

The Python test does the same overlap after a real `record_sent`, using a
barrier so both calls have finished the lookup before either insert. The
notification ends `responded` with two identical taps. Trace:
`specs/notification/traces/duplicate-action.txt`.

A single transaction around the check and the insert would close this. It
is a small change, and it was left unapplied so this branch does not edit
the ledger file another open change is also editing.

### A tap during the accept window is invisible on the notification

1. The caller starts a notify.
2. Home Assistant accepts. The phone can show the alert. There is still no
   ledger row.
3. Approve for that tag and group checks for a duplicate and looks up a
   matching row. There is no row, so it remembers "not attached".
4. The broker inserts the row as `sent`.
5. Approve then inserts, still using the empty id from the lookup. The row
   stays `sent`. A caller that lists notifications sees `sent` and no
   actions.

The Python test runs the whole tap inside the real `notify_recipient`: the
fake Home Assistant client records the action before it returns, which is
the window after accept and before `record_sent`. The row is inserted
afterwards and stays `sent`. Trace:
`specs/notification/traces/tap-before-record.txt`.

Inserting the row before the Home Assistant call would leave a `sent` row
when the call fails. Adopting every older unattached tap when the row is
inserted can stick a stale tap on a newer notification. Neither fix is
obviously the right one, so the behavior is recorded and not changed.

### A list can show `sent` and the tap together

1. The notification is recorded as `sent`.
2. Approve starts, and has not been inserted.
3. `list_notifications` reads the row. It sees `sent`.
4. Approve commits. The stored row is now `responded`, and the tap points
   at it.
5. The list reads the taps on its second connection and returns. The
   result still says `sent`, because that word was copied from the first
   read, and it also contains the tap.

The database is consistent after both calls finish. The response from this
one list is not. The Python test pauses the list between the two reads and
lets the tap commit. Trace: `specs/notification/traces/torn-list.txt`.

Reading the row and its taps on one connection, in one transaction, would
close this. Same reason as the duplicate tap: that edit belongs in the
ledger file this branch is not changing.

### A newer notification can arrive between the lookup and the insert

1. Two notifies are in flight. Home Assistant has accepted both.
2. The first is recorded. One row, tag `t1`.
3. Approve for `t1` looks up the latest row and remembers that id.
4. The second notify is recorded. There is now a newer row with tag `t1`.
5. Approve inserts, still pointing at the first row. The newer row stays
   `sent`.

The Python test pauses `record_action` after the lookup, records a second
notification with the same tag, then lets the insert finish. The tap is on
the older id. Trace: `specs/notification/traces/stale-match.txt`.

Doing the lookup and the insert in one transaction would close this. That
is the same ledger edit as the duplicate tap, and this branch does not
make it.

## Commands

From the repo root.

```bash
python3 specs/notification/check.py
./.venv/bin/pip install -e '.[test]'
./.venv/bin/pytest -q tests/test_notification_properties.py
./.venv/bin/pytest -q
```

`check.py` needs Java 21. It downloads TLC itself. The pass config takes
a few minutes. The five traces are compared to the files under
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
