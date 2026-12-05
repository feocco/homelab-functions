------------------------------ MODULE Notification ------------------------------
\* Lifecycle of notify_joe / notify_jess and the same begin, fail, and finish
\* sequence in Catchup.deliver. Both share the notification ledger.
\*
\* Code this model follows:
\*   homelab/server.py notify_recipient and Catchup.deliver
\*     begin_notification inserts one row, status "pending", and returns its
\*     id before the Home Assistant call. A started request has that one row.
\*     one Home Assistant call. There is no retry.
\*     accept then finish_notification sets that row to "sent"
\*     TimeoutError is 504 and HomeAssistantError is 502. Both call
\*     fail_notification, which sets "failed" only while the row is pending.
\*   homelab/notification_ledger.py finish_notification
\*     UPDATE status "sent" with no status predicate. A tap that already set
\*     "responded" is written back to "sent". The action row stays.
\*   homelab/notification_ledger.py fail_notification
\*     UPDATE status "failed" WHERE status = "pending". A row already
\*     "responded" stays "responded".
\*   homelab/notification_ledger.py record_action
\*     _existing_action, _latest_matching_notification_id, and the INSERT
\*     each open their own connection. The id chosen by the lookup is the
\*     one written, even if a newer row is inserted in between.
\*     Tag match allows pending, sent, and responded. It skips failed.
\*     A missing tag stays unattached. A match sets that row to "responded".
\*     An action that already carries a notification id is not in this model.
\*     That path can attach to a failed row, and the update then sets it
\*     to "responded".
\*   homelab/action_recorder.py
\*     the background recorder is a second writer into record_action
\*   homelab/notification_ledger.py list_notifications
\*     SELECT rows, then SELECT each row's actions on a new connection
\*   homelab/server.py _send_credit_push
\*     still calls Home Assistant and then record_sent. A failed credit push
\*     writes no row. That path is not this spec. The duplicate-action,
\*     torn-list, and stale-match races are in record_action, and the Python
\*     tests still call record_sent to reach them.
\*
\* The broker does not retry a notify call. A second POST is a second request.
\* Joe and Jess share this ledger path. The row does not store the recipient.
\* The Hypothesis tests cover both routes and a second event payload.
\* Absolute times are not stored. Order is the phase of each request and the
\* note count at the moment an action commits.

EXTENDS Integers, FiniteSets

CONSTANTS MaxSends, MaxNotes, MaxActions, BrokenRetry

ASSUME MaxSends \in 1..2
ASSUME MaxNotes >= MaxSends
ASSUME MaxActions \in 1..4
ASSUME BrokenRetry \in BOOLEAN

SendIds == 1..MaxSends
NoteIds == 1..MaxNotes
ActionIds == 1..MaxActions
\* One recipient. notify_jess uses the same begin, fail, and finish path.
\* One tag and one group. Two of each, once a row exists during the call,
\* does not finish inside the model-check job. Hypothesis still draws
\* t1, t2, g1, and g2 against the real routes.
Recipients == {"joe"}
Tags == {"t1"}
Groups == {"g1"}
Actors == {"http", "recorder"}
ActionNames == {"approve"}
TagChoices == Tags \cup {"none"}
GroupChoices == Groups \cup {"none"}

VARIABLE s

TypeOK ==
  /\ s.phase \in [SendIds -> {"idle", "calling", "accepted", "recorded", "failed"}]
  /\ s.tag \in [SendIds -> Tags]
  /\ s.grp \in [SendIds -> Groups]
  /\ s.haCalls \in [SendIds -> 0..2]
  /\ s.noteCount \in 0..MaxNotes
  /\ s.noteSend \in [NoteIds -> SendIds \cup {0}]
  /\ s.noteStatus \in [NoteIds -> {"none", "pending", "sent", "responded", "failed"}]
  /\ s.noteTag \in [NoteIds -> Tags]
  /\ s.noteGroup \in [NoteIds -> Groups]
  /\ s.actionCount \in 0..MaxActions
  /\ s.actionName \in [ActionIds -> ActionNames]
  /\ s.actionTag \in [ActionIds -> TagChoices]
  /\ s.actionGroup \in [ActionIds -> GroupChoices]
  /\ s.actionNote \in [ActionIds -> NoteIds \cup {0}]
  /\ s.actionSeen \in [ActionIds -> 0..MaxNotes]
  /\ s.actionInsertSeen \in [ActionIds -> 0..MaxNotes]
  /\ s.actionInFlight \in [ActionIds -> BOOLEAN]
  /\ s.actionLive \in [ActionIds -> SUBSET NoteIds]
  /\ s.pending \in [Actors -> {"none", "checked", "matched"}]
  /\ s.pendingName \in [Actors -> ActionNames]
  /\ s.pendingTag \in [Actors -> TagChoices]
  /\ s.pendingGroup \in [Actors -> GroupChoices]
  /\ s.pendingNote \in [Actors -> NoteIds \cup {0}]
  /\ s.pendingSeen \in [Actors -> 0..MaxNotes]
  /\ s.pendingDuring \in [Actors -> SUBSET SendIds]
  /\ s.pendingLive \in [Actors -> SUBSET NoteIds]
  /\ s.listing \in {"idle", "torn", "done"}
  /\ s.seenStatus \in [NoteIds -> {"none", "pending", "sent", "responded", "failed"}]

Init ==
  s = [
    phase |-> [id \in SendIds |-> "idle"],
    tag |-> [id \in SendIds |-> "t1"],
    grp |-> [id \in SendIds |-> "g1"],
    haCalls |-> [id \in SendIds |-> 0],
    noteCount |-> 0,
    noteSend |-> [i \in NoteIds |-> 0],
    noteStatus |-> [i \in NoteIds |-> "none"],
    noteTag |-> [i \in NoteIds |-> "t1"],
    noteGroup |-> [i \in NoteIds |-> "g1"],
    actionCount |-> 0,
    actionName |-> [i \in ActionIds |-> "approve"],
    actionTag |-> [i \in ActionIds |-> "none"],
    actionGroup |-> [i \in ActionIds |-> "none"],
    actionNote |-> [i \in ActionIds |-> 0],
    actionSeen |-> [i \in ActionIds |-> 0],
    actionInsertSeen |-> [i \in ActionIds |-> 0],
    actionInFlight |-> [i \in ActionIds |-> FALSE],
    actionLive |-> [i \in ActionIds |-> {}],
    pending |-> [a \in Actors |-> "none"],
    pendingName |-> [a \in Actors |-> "approve"],
    pendingTag |-> [a \in Actors |-> "none"],
    pendingGroup |-> [a \in Actors |-> "none"],
    pendingNote |-> [a \in Actors |-> 0],
    pendingSeen |-> [a \in Actors |-> 0],
    pendingDuring |-> [a \in Actors |-> {}],
    pendingLive |-> [a \in Actors |-> {}],
    listing |-> "idle",
    seenStatus |-> [i \in NoteIds |-> "none"]
  ]

EarlierStarted(id) ==
  \A prev \in 1..(id - 1): s.phase[prev] # "idle"

PendingCount ==
  Cardinality({a \in Actors: s.pending[a] # "none"})

\* Latest row with this tag, and this group when the action named one.
\* pending, sent, and responded match. failed does not.
\* Matches _latest_matching_notification_id. No tag matches nothing.
Match(t, g) ==
  IF t = "none"
  THEN 0
  ELSE LET candidates ==
             {i \in 1..s.noteCount:
                /\ s.noteTag[i] = t
                /\ s.noteStatus[i] # "failed"
                /\ (g = "none" \/ s.noteGroup[i] = g)}
       IN IF candidates = {}
          THEN 0
          ELSE CHOOSE i \in candidates: \A j \in candidates: i >= j

NoteIndex(id) ==
  LET matches == {n \in 1..s.noteCount: s.noteSend[n] = id}
  IN CHOOSE n \in matches: \A m \in matches: n <= m

\* notify_joe, notify_jess, and Catchup.deliver. begin_notification inserts
\* status "pending" before the Home Assistant call. Request ids start in order.
StartSend(id, t, g) ==
  /\ s.phase[id] = "idle"
  /\ EarlierStarted(id)
  /\ s.noteCount < MaxNotes
  /\ LET idx == s.noteCount + 1
     IN s' = [s EXCEPT
          !.phase = [s.phase EXCEPT ![id] = "calling"],
          !.tag = [s.tag EXCEPT ![id] = t],
          !.grp = [s.grp EXCEPT ![id] = g],
          !.noteCount = idx,
          !.noteSend = [s.noteSend EXCEPT ![idx] = id],
          !.noteStatus = [s.noteStatus EXCEPT ![idx] = "pending"],
          !.noteTag = [s.noteTag EXCEPT ![idx] = t],
          !.noteGroup = [s.noteGroup EXCEPT ![idx] = g]]

\* Home Assistant accepted. The phone can show the notification.
\* The row is still pending unless a tap already set it to responded.
\* finish_notification has not run.
HaAccept(id) ==
  /\ s.phase[id] = "calling"
  /\ s' = [s EXCEPT
       !.phase = [s.phase EXCEPT ![id] = "accepted"],
       !.haCalls = [s.haCalls EXCEPT ![id] = s.haCalls[id] + 1]]

\* 502 or 504. fail_notification updates the row only while it is pending.
\* A tap that already set responded is left responded.
HaFail(id) ==
  /\ s.phase[id] = "calling"
  /\ LET n == NoteIndex(id)
     IN s' = [s EXCEPT
          !.phase = [s.phase EXCEPT ![id] = "failed"],
          !.noteStatus = IF s.noteStatus[n] = "pending"
                         THEN [s.noteStatus EXCEPT ![n] = "failed"]
                         ELSE s.noteStatus]

\* finish_notification. Status becomes "sent" even when a tap set "responded".
FinishNotification(id) ==
  /\ s.phase[id] = "accepted"
  /\ LET n == NoteIndex(id)
     IN s' = [s EXCEPT
          !.phase = [s.phase EXCEPT ![id] = "recorded"],
          !.noteStatus = [s.noteStatus EXCEPT ![n] = "sent"]]

\* _existing_action. The lookup and the insert are later connections, so a
\* second writer can pass the same check.
BeginAction(actor, name, t, g) ==
  /\ s.pending[actor] = "none"
  /\ s.actionCount + PendingCount < MaxActions
  /\ ~ \E i \in 1..s.actionCount:
       s.actionName[i] = name /\ s.actionTag[i] = t /\ s.actionGroup[i] = g
  /\ s' = [s EXCEPT
       !.pending = [s.pending EXCEPT ![actor] = "checked"],
       !.pendingName = [s.pendingName EXCEPT ![actor] = name],
       !.pendingTag = [s.pendingTag EXCEPT ![actor] = t],
       !.pendingGroup = [s.pendingGroup EXCEPT ![actor] = g]]

\* _latest_matching_notification_id. The id is remembered. A row inserted
\* after this step is not the one the action will point at.
\* pendingDuring is the matching requests still in the call or accepted.
ResolveMatch(actor) ==
  /\ s.pending[actor] = "checked"
  /\ LET t == s.pendingTag[actor]
         g == s.pendingGroup[actor]
         during == {id \in SendIds:
                      /\ s.phase[id] \in {"calling", "accepted"}
                      /\ t = s.tag[id]
                      /\ (g = "none" \/ g = s.grp[id])}
         live == {i \in 1..s.noteCount: s.noteStatus[i] # "failed"}
     IN s' = [s EXCEPT
          !.pending = [s.pending EXCEPT ![actor] = "matched"],
          !.pendingNote = [s.pendingNote EXCEPT ![actor] = Match(t, g)],
          !.pendingSeen = [s.pendingSeen EXCEPT ![actor] = s.noteCount],
          !.pendingDuring = [s.pendingDuring EXCEPT ![actor] = during],
          !.pendingLive = [s.pendingLive EXCEPT ![actor] = live]]

\* INSERT, then maybe set status "responded", on one connection.
\* Uses the id from ResolveMatch, not a fresh lookup.
\* The UPDATE does not require the row to still be pending.
CommitAction(actor) ==
  /\ s.pending[actor] = "matched"
  /\ LET match == s.pendingNote[actor]
         idx == s.actionCount + 1
     IN s' = [s EXCEPT
          !.actionCount = idx,
          !.actionName = [s.actionName EXCEPT ![idx] = s.pendingName[actor]],
          !.actionTag = [s.actionTag EXCEPT ![idx] = s.pendingTag[actor]],
          !.actionGroup = [s.actionGroup EXCEPT ![idx] = s.pendingGroup[actor]],
          !.actionNote = [s.actionNote EXCEPT ![idx] = match],
          !.actionSeen = [s.actionSeen EXCEPT ![idx] = s.pendingSeen[actor]],
          !.actionInsertSeen = [s.actionInsertSeen EXCEPT ![idx] = s.noteCount],
          !.actionInFlight = [s.actionInFlight EXCEPT ![idx] =
                                s.pendingDuring[actor] # {}],
          !.actionLive = [s.actionLive EXCEPT ![idx] = s.pendingLive[actor]],
          !.noteStatus = IF match = 0
                         THEN s.noteStatus
                         ELSE [s.noteStatus EXCEPT ![match] = "responded"],
          !.pending = [s.pending EXCEPT ![actor] = "none"],
          !.pendingDuring = [s.pendingDuring EXCEPT ![actor] = {}],
          !.pendingLive = [s.pendingLive EXCEPT ![actor] = {}]]

\* list_notifications reads statuses here. Actions are read in FinishList.
StartList ==
  /\ s.listing = "idle"
  /\ s' = [s EXCEPT !.listing = "torn", !.seenStatus = s.noteStatus]

\* Second connection reads the actions. seenStatus stays at the first read.
FinishList ==
  /\ s.listing = "torn"
  /\ s' = [s EXCEPT !.listing = "done"]

\* Not in notify_recipient. The broken config turns this on.
\* A second acceptance and a second row for a request that was already recorded.
BugRetrySend(id) ==
  /\ BrokenRetry
  /\ s.phase[id] = "recorded"
  /\ s.haCalls[id] = 1
  /\ s.noteCount < MaxNotes
  /\ LET idx == s.noteCount + 1
     IN s' = [s EXCEPT
          !.haCalls = [s.haCalls EXCEPT ![id] = s.haCalls[id] + 1],
          !.noteCount = idx,
          !.noteSend = [s.noteSend EXCEPT ![idx] = id],
          !.noteStatus = [s.noteStatus EXCEPT ![idx] = "sent"],
          !.noteTag = [s.noteTag EXCEPT ![idx] = s.tag[id]],
          !.noteGroup = [s.noteGroup EXCEPT ![idx] = s.grp[id]]]

Done ==
  /\ \A id \in SendIds: s.phase[id] \in {"idle", "recorded", "failed"}
  /\ \A a \in Actors: s.pending[a] = "none"
  /\ s.listing \in {"idle", "done"}
  /\ UNCHANGED s

Next ==
  \/ \E id \in SendIds, t \in Tags, g \in Groups: StartSend(id, t, g)
  \/ \E id \in SendIds: HaAccept(id)
  \/ \E id \in SendIds: HaFail(id)
  \/ \E id \in SendIds: FinishNotification(id)
  \/ \E actor \in Actors, name \in ActionNames, t \in TagChoices, g \in GroupChoices:
       BeginAction(actor, name, t, g)
  \/ \E actor \in Actors: ResolveMatch(actor)
  \/ \E actor \in Actors: CommitAction(actor)
  \/ StartList
  \/ FinishList
  \/ \E id \in SendIds: BugRetrySend(id)
  \/ Done

Spec == Init /\ [][Next]_s

\* --- Safety properties that describe the code --------------------------------

NoDanglingAttachment ==
  \A a \in 1..s.actionCount: s.actionNote[a] \in 0..s.noteCount

\* One notify request accepts Home Assistant at most once and has at most
\* one row. BugRetrySend violates this. A failed send has one row and
\* zero acceptances. haCalls counts acceptances, not attempts.
OneRequestOneDelivery ==
  \A id \in SendIds:
    /\ s.haCalls[id] <= 1
    /\ Cardinality({i \in 1..s.noteCount: s.noteSend[i] = id}) <= 1

\* A started request has the row begin_notification inserted. Idle has none.
\* Failed rows count. BugRetrySend adds a second row and is not this property.
RequestHasItsRow ==
  \A id \in SendIds:
    IF s.phase[id] = "idle"
    THEN \A i \in 1..s.noteCount: s.noteSend[i] # id
    ELSE Cardinality({i \in 1..s.noteCount: s.noteSend[i] = id}) = 1

\* 502 and 504 do not count as a delivery.
FailureDoesNotDeliver ==
  \A id \in SendIds: s.phase[id] = "failed" => s.haCalls[id] = 0

\* Status follows the phase, including the two ways a tap changes it.
\* calling or accepted: pending, or responded when a tap landed first.
\* failed: failed, or responded when the tap landed before fail_notification.
\* recorded: sent after finish_notification, or responded when a later tap lands.
PhaseStatus ==
  \A id \in SendIds:
    \A i \in 1..s.noteCount:
      s.noteSend[i] = id =>
        \/ /\ s.phase[id] \in {"calling", "accepted"}
           /\ s.noteStatus[i] \in {"pending", "responded"}
        \/ /\ s.phase[id] = "failed"
           /\ s.noteStatus[i] \in {"failed", "responded"}
        \/ /\ s.phase[id] = "recorded"
           /\ s.noteStatus[i] \in {"sent", "responded"}

StatusVocabulary ==
  \A i \in 1..s.noteCount:
    s.noteStatus[i] \in {"pending", "sent", "responded", "failed"}

\* After commit, the matched row is responded, so no stored action still
\* points at status failed. The explicit-id path is outside this model.
\* That path attaches and then also sets the failed row to responded.
NoActionOnFailed ==
  \A a \in 1..s.actionCount:
    s.actionNote[a] = 0 \/ s.noteStatus[s.actionNote[a]] # "failed"

AttachmentMatchesTag ==
  \A a \in 1..s.actionCount:
    IF s.actionNote[a] = 0
    THEN TRUE
    ELSE s.actionTag[a] = s.noteTag[s.actionNote[a]]

AttachmentMatchesGroup ==
  \A a \in 1..s.actionCount:
    IF s.actionNote[a] = 0 \/ s.actionGroup[a] = "none"
    THEN TRUE
    ELSE s.actionGroup[a] = s.noteGroup[s.actionNote[a]]

MissingTagStaysUnattached ==
  \A a \in 1..s.actionCount: s.actionTag[a] = "none" => s.actionNote[a] = 0

\* Latest eligible row among those that were non-failed at a remembered moment.
\* live is that set. Tags do not change. A later fail or respond does not.
LatestFrom(seen, t, g, live) ==
  IF t = "none" \/ seen = 0
  THEN 0
  ELSE LET candidates ==
             {i \in 1..seen:
                /\ i \in live
                /\ s.noteTag[i] = t
                /\ (g = "none" \/ s.noteGroup[i] = g)}
       IN IF candidates = {}
          THEN 0
          ELSE CHOOSE i \in candidates: \A j \in candidates: i >= j

\* The id written is the latest eligible row among those that existed when
\* _latest_matching_notification_id ran. actionLive is that eligible set.
\* A later fail or respond does not change it. Recomputing from current
\* statuses can differ, and that recomputation is not this invariant.
AttachedToLookup ==
  \A a \in 1..s.actionCount:
    s.actionNote[a] = LatestFrom(
      s.actionSeen[a], s.actionTag[a], s.actionGroup[a], s.actionLive[a])

\* A tag-matching tap while a request with that tag is in the Home Assistant
\* call, or accepted and not yet finished, attaches to a row. The pending
\* row already exists, so the match is not empty.
TapAfterAcceptIsVisible ==
  \A a \in 1..s.actionCount:
    s.actionInFlight[a] => s.actionNote[a] # 0

\* --- Properties the code does not satisfy ------------------------------------

\* False when finish_notification writes "sent" over a row a tap already
\* set to "responded". The stored row is "sent" and the action still points
\* at it. RespondedSticks is the same gap. A torn list does not violate
\* this. That read copies the old status and is ListStatusAgreesWithActions.
StoredStatusMatchesActions ==
  \A i \in 1..s.noteCount:
    (s.noteStatus[i] = "responded")
      <=> \E a \in 1..s.actionCount: s.actionNote[a] = i

AtMostOneActionPerKey ==
  \A i, j \in 1..s.actionCount:
    i = j
    \/ s.actionName[i] # s.actionName[j]
    \/ s.actionTag[i] # s.actionTag[j]
    \/ s.actionGroup[i] # s.actionGroup[j]

\* False when a newer row is inserted between the lookup and the INSERT.
\* A tap that attached to nothing is a different case. LatestAt uses the
\* statuses now, so a row inserted after the lookup changes the result.
LatestAt(seen, t, g) ==
  LatestFrom(
    seen, t, g, {i \in 1..s.noteCount: s.noteStatus[i] # "failed"})

AttachedIdWasLatestAtInsert ==
  \A a \in 1..s.actionCount:
    IF s.actionNote[a] = 0
    THEN TRUE
    ELSE s.actionNote[a] = LatestAt(
      s.actionInsertSeen[a], s.actionTag[a], s.actionGroup[a])

ListStatusAgreesWithActions ==
  s.listing # "done"
  \/ \A i \in 1..s.noteCount:
       IF s.seenStatus[i] = "sent"
       THEN ~ \E a \in 1..s.actionCount: s.actionNote[a] = i
       ELSE TRUE

=============================================================================
