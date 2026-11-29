------------------------------ MODULE Notification ------------------------------
\* Lifecycle of notify_joe / notify_jess and the shared notification ledger.
\*
\* Code this model follows:
\*   homelab/server.py notify_recipient
\*     one Home Assistant call, then NotificationLedger.record_sent
\*     TimeoutError -> 504 and no row; HomeAssistantError -> 502 and no row
\*   homelab/notification_ledger.py record_sent
\*     always INSERT status "sent"; no send dedup; does not adopt earlier actions
\*   homelab/notification_ledger.py record_action
\*     _existing_action, _latest_matching_notification_id, and the INSERT
\*     each open their own connection. The id chosen by the lookup is the
\*     one written, even if a newer row is inserted in between.
\*     a missing tag stays unattached. A match sets that row to "responded"
\*   homelab/action_recorder.py
\*     the background recorder is a second writer into record_action
\*   homelab/notification_ledger.py list_notifications
\*     SELECT rows, then SELECT each row's actions on a new connection
\*
\* The broker does not retry a notify call. A second POST is a second request.
\* Joe and Jess share this ledger path; the row does not store the recipient.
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
\* One recipient. notify_jess uses the same record_sent path as notify_joe.
Recipients == {"joe"}
Tags == {"t1", "t2"}
Groups == {"g1", "g2"}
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
  /\ s.noteStatus \in [NoteIds -> {"none", "sent", "responded"}]
  /\ s.noteEver \in [NoteIds -> BOOLEAN]
  /\ s.noteTag \in [NoteIds -> Tags]
  /\ s.noteGroup \in [NoteIds -> Groups]
  /\ s.actionCount \in 0..MaxActions
  /\ s.actionName \in [ActionIds -> ActionNames]
  /\ s.actionTag \in [ActionIds -> TagChoices]
  /\ s.actionGroup \in [ActionIds -> GroupChoices]
  /\ s.actionNote \in [ActionIds -> NoteIds \cup {0}]
  /\ s.actionSeen \in [ActionIds -> 0..MaxNotes]
  /\ s.actionInsertSeen \in [ActionIds -> 0..MaxNotes]
  /\ s.actionDuring \in [ActionIds -> SUBSET SendIds]
  /\ s.pending \in [Actors -> {"none", "checked", "matched"}]
  /\ s.pendingName \in [Actors -> ActionNames]
  /\ s.pendingTag \in [Actors -> TagChoices]
  /\ s.pendingGroup \in [Actors -> GroupChoices]
  /\ s.pendingNote \in [Actors -> NoteIds \cup {0}]
  /\ s.pendingSeen \in [Actors -> 0..MaxNotes]
  /\ s.pendingDuring \in [Actors -> SUBSET SendIds]
  /\ s.listing \in {"idle", "torn", "done"}
  /\ s.seenStatus \in [NoteIds -> {"none", "sent", "responded"}]

Init ==
  s = [
    phase |-> [id \in SendIds |-> "idle"],
    tag |-> [id \in SendIds |-> "t1"],
    grp |-> [id \in SendIds |-> "g1"],
    haCalls |-> [id \in SendIds |-> 0],
    noteCount |-> 0,
    noteSend |-> [i \in NoteIds |-> 0],
    noteStatus |-> [i \in NoteIds |-> "none"],
    noteEver |-> [i \in NoteIds |-> FALSE],
    noteTag |-> [i \in NoteIds |-> "t1"],
    noteGroup |-> [i \in NoteIds |-> "g1"],
    actionCount |-> 0,
    actionName |-> [i \in ActionIds |-> "approve"],
    actionTag |-> [i \in ActionIds |-> "none"],
    actionGroup |-> [i \in ActionIds |-> "none"],
    actionNote |-> [i \in ActionIds |-> 0],
    actionSeen |-> [i \in ActionIds |-> 0],
    actionInsertSeen |-> [i \in ActionIds |-> 0],
    actionDuring |-> [i \in ActionIds |-> {}],
    pending |-> [a \in Actors |-> "none"],
    pendingName |-> [a \in Actors |-> "approve"],
    pendingTag |-> [a \in Actors |-> "none"],
    pendingGroup |-> [a \in Actors |-> "none"],
    pendingNote |-> [a \in Actors |-> 0],
    pendingSeen |-> [a \in Actors |-> 0],
    pendingDuring |-> [a \in Actors |-> {}],
    listing |-> "idle",
    seenStatus |-> [i \in NoteIds |-> "none"]
  ]

EarlierStarted(id) ==
  \A prev \in 1..(id - 1): s.phase[prev] # "idle"

PendingCount ==
  Cardinality({a \in Actors: s.pending[a] # "none"})

\* Latest stored notification with this tag, and this group when the action
\* named one. Matches _latest_matching_notification_id. No tag matches nothing.
Match(t, g) ==
  IF t = "none"
  THEN 0
  ELSE LET candidates ==
             {i \in 1..s.noteCount:
                s.noteTag[i] = t /\ (g = "none" \/ s.noteGroup[i] = g)}
       IN IF candidates = {}
          THEN 0
          ELSE CHOOSE i \in candidates: \A j \in candidates: i >= j

NoteIndex(id) ==
  LET matches == {n \in 1..s.noteCount: s.noteSend[n] = id}
  IN CHOOSE n \in matches: \A m \in matches: n <= m

\* notify_joe / notify_jess. Request ids start in order.
StartSend(id, t, g) ==
  /\ s.phase[id] = "idle"
  /\ EarlierStarted(id)
  /\ s' = [s EXCEPT
       !.phase = [s.phase EXCEPT ![id] = "calling"],
       !.tag = [s.tag EXCEPT ![id] = t],
       !.grp = [s.grp EXCEPT ![id] = g]]

\* Home Assistant accepted. The phone can show the notification.
\* notify_recipient has not called record_sent yet.
HaAccept(id) ==
  /\ s.phase[id] = "calling"
  /\ s' = [s EXCEPT
       !.phase = [s.phase EXCEPT ![id] = "accepted"],
       !.haCalls = [s.haCalls EXCEPT ![id] = s.haCalls[id] + 1]]

\* 502 or 504 before Home Assistant accepts. No ledger row.
HaFail(id) ==
  /\ s.phase[id] = "calling"
  /\ s' = [s EXCEPT !.phase = [s.phase EXCEPT ![id] = "failed"]]

\* record_sent. Status "sent". Does not adopt an action stored while accepted.
RecordSent(id) ==
  /\ s.phase[id] = "accepted"
  /\ s.noteCount < MaxNotes
  /\ LET idx == s.noteCount + 1
     IN s' = [s EXCEPT
          !.phase = [s.phase EXCEPT ![id] = "recorded"],
          !.noteCount = idx,
          !.noteSend = [s.noteSend EXCEPT ![idx] = id],
          !.noteStatus = [s.noteStatus EXCEPT ![idx] = "sent"],
          !.noteEver = [s.noteEver EXCEPT ![idx] = FALSE],
          !.noteTag = [s.noteTag EXCEPT ![idx] = s.tag[id]],
          !.noteGroup = [s.noteGroup EXCEPT ![idx] = s.grp[id]]]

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
ResolveMatch(actor) ==
  /\ s.pending[actor] = "checked"
  /\ LET t == s.pendingTag[actor]
         g == s.pendingGroup[actor]
         during == {id \in SendIds:
                      s.phase[id] = "accepted"
                      /\ t = s.tag[id]
                      /\ (g = "none" \/ g = s.grp[id])}
     IN s' = [s EXCEPT
          !.pending = [s.pending EXCEPT ![actor] = "matched"],
          !.pendingNote = [s.pendingNote EXCEPT ![actor] = Match(t, g)],
          !.pendingSeen = [s.pendingSeen EXCEPT ![actor] = s.noteCount],
          !.pendingDuring = [s.pendingDuring EXCEPT ![actor] = during]]

\* INSERT, then maybe set status "responded", on one connection.
\* Uses the id from ResolveMatch, not a fresh lookup.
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
          !.actionDuring = [s.actionDuring EXCEPT ![idx] = s.pendingDuring[actor]],
          !.noteStatus = IF match = 0
                         THEN s.noteStatus
                         ELSE [s.noteStatus EXCEPT ![match] = "responded"],
          !.noteEver = IF match = 0
                       THEN s.noteEver
                       ELSE [s.noteEver EXCEPT ![match] = TRUE],
          !.pending = [s.pending EXCEPT ![actor] = "none"]]

\* list_notifications reads statuses here. Actions are read in FinishList.
StartList ==
  /\ s.listing = "idle"
  /\ s' = [s EXCEPT !.listing = "torn", !.seenStatus = s.noteStatus]

\* Second connection reads the actions. seenStatus stays at the first read.
FinishList ==
  /\ s.listing = "torn"
  /\ s' = [s EXCEPT !.listing = "done"]

\* Not in notify_recipient. The broken config turns this on.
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
          !.noteEver = [s.noteEver EXCEPT ![idx] = FALSE],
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
  \/ \E id \in SendIds: RecordSent(id)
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

RespondedSticks ==
  \A i \in 1..s.noteCount: s.noteEver[i] => s.noteStatus[i] = "responded"

\* One notify request observes at most one acceptance and inserts at most
\* one row. BugRetrySend violates this.
OneRequestOneDelivery ==
  \A id \in SendIds:
    /\ s.haCalls[id] <= 1
    /\ Cardinality({i \in 1..s.noteCount: s.noteSend[i] = id}) <= 1

NoRowBeforeRecord ==
  \A id \in SendIds:
    s.phase[id] \in {"idle", "calling", "failed", "accepted"} =>
      ~ \E i \in 1..s.noteCount: s.noteSend[i] = id

RecordedHasOneRow ==
  \A id \in SendIds:
    s.phase[id] = "recorded" =>
      Cardinality({i \in 1..s.noteCount: s.noteSend[i] = id}) = 1

StatusVocabulary ==
  \A i \in 1..s.noteCount: s.noteStatus[i] \in {"sent", "responded"}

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

StoredStatusMatchesActions ==
  \A i \in 1..s.noteCount:
    (s.noteStatus[i] = "responded")
      <=> \E a \in 1..s.actionCount: s.actionNote[a] = i

\* The id written is the latest match among the rows that existed when
\* _latest_matching_notification_id ran, not when the INSERT ran.
LatestAt(seen, t, g) ==
  IF t = "none" \/ seen = 0
  THEN 0
  ELSE LET candidates ==
             {i \in 1..seen:
                s.noteTag[i] = t /\ (g = "none" \/ s.noteGroup[i] = g)}
       IN IF candidates = {}
          THEN 0
          ELSE CHOOSE i \in candidates: \A j \in candidates: i >= j

AttachedToLookup ==
  \A a \in 1..s.actionCount:
    s.actionNote[a] = LatestAt(s.actionSeen[a], s.actionTag[a], s.actionGroup[a])

\* False when a newer row is inserted between the lookup and the INSERT.
\* A tap that attached to nothing is a different gap.
AttachedIdWasLatestAtInsert ==
  \A a \in 1..s.actionCount:
    IF s.actionNote[a] = 0
    THEN TRUE
    ELSE s.actionNote[a] = LatestAt(s.actionInsertSeen[a], s.actionTag[a], s.actionGroup[a])

\* --- Properties the code does not satisfy ------------------------------------

AtMostOneActionPerKey ==
  \A i, j \in 1..s.actionCount:
    i = j
    \/ s.actionName[i] # s.actionName[j]
    \/ s.actionTag[i] # s.actionTag[j]
    \/ s.actionGroup[i] # s.actionGroup[j]

\* A tap committed while Home Assistant had accepted, but before record_sent,
\* is attached to that request's row once the row exists.
TapAfterAcceptIsVisible ==
  \A a \in 1..s.actionCount:
    \A id \in s.actionDuring[a]:
      IF s.phase[id] = "recorded"
      THEN s.actionNote[a] = NoteIndex(id)
      ELSE TRUE

ListStatusAgreesWithActions ==
  s.listing # "done"
  \/ \A i \in 1..s.noteCount:
       IF s.seenStatus[i] = "sent"
       THEN ~ \E a \in 1..s.actionCount: s.actionNote[a] = i
       ELSE TRUE

=============================================================================
