# P53 — leader-reviewed change of an existing task

A model may only **propose** a change to an existing task; the current leader **decides** on the bot's own delivered
preview. Direct, explicit leader commands (`update_task`) are unchanged and stay immediate.

## Flow (channel only)

1. **Propose** — native local tool `propose_task_change` (`first_only`, write effect; arguments `ChangeProposalArgs`: the same
   fields as `update_task` but only the four leader-only actions — P55's direct `complete` is never proposable and
   `propose_change` refuses it; a pending proposal goes stale when the task is completed, as for any version change).
   Offered exactly where `update_task` is: an unbound public channel request with the command capture, P45 pins and a live
   grant (never a DM, PTC or bound workflow). The model chooses it by meaning (suggestions, "maybe cancel", …; a negation or a
   meeting remark is *not* a proposal and creates no task); the backend never reads wording.
   `task_services.propose_change` targets the task with the same `_target` guard as `update_task` (P45 pin or keyed listing
   ref, live grant, version), proves the proposer's own captured command of this event, takes the live grant over the full
   lineage, then `team_storage.task_change.stage_change` seals one **stage** row. Nothing in `tasks` changes.
   The proposer is the current leader or the task's owner; nobody else can learn the task exists.
2. **Preview** — the tool result is a fixed Traditional-Chinese rendering of the sealed record (task, proposer, old values,
   new values, expiry; P51 team-local times). `prepare_reply(bind=...)` (a trusted callback from `TaskBinder.change_binder`, never
   request data) seals delivery + artifact + channel to the stage (**preview** row) in the SAME transaction that inserts the
   reply, so the outbox can never claim an unbound preview; a refused seal rolls the reply back and `ask_channel` sends the
   fixed honest text instead (`CHANGE_BIND_FAILED_TEXT`). The outbox adds `核准變更` / `拒絕` buttons
   (`task-change:(yes|no):<proposal uuid>`) only to a delivery with an intact, undecided, unexpired preview row.
3. **Decide** — `voice_bot/src/task_change.js` → bridge `task-change-inspect` / `task-change-act`. Node proves only Discord
   facts: guild/channel, the bot-authored clicked message, and fresh access of the clicking leader and the bot (and the
   task owner when the backend asks) over **exactly** the sealed sources. `task_change.act_change` then, in one write
   transaction: verifies seals and that the clicked message id is the ACKed provider id of the sealed delivery; the clicker is
   the current leader of the **same leadership epoch**; not expired; task version, source history versions and the proposing
   command are unchanged; then calls the shared TOOL06 core (`task_ops.apply_checked_change`: CAS, owner clearance, lineage,
   invalidations) and writes the one terminal **decision** row (`UNIQUE(team_id, idempotency_key)` ⇒ one decision per proposal).
   Reject / expired / stale (incl. a proposed deadline that already passed) write only the decision. The current same-epoch
   leader is verified before anything is disclosed: only the first authorized click receives the task facts; a repeat or a
   pre-grant look gets a generic outcome receipt, anyone else nothing. Tamper, wrong message/channel, unsent preview, other leader or old epoch
   fail closed (typed error or `stale_leader`; nothing written).

## Storage (existing `operation_requests`, HMAC-sealed like `task_focus`; no migration)

`task_change_stage_v1` (`task-change-stage:<id>`), `task_change_preview_v1` (`task-change-preview:<id>`),
`task_change_decision_v1` (`task-change-decision:<id>`). `<id>` = `identity(team, 'task-change', event_key)`, so staging is
idempotent per trusted event (same values replay, other values conflict). P63 (meeting TOOL03) calls the same
`stage_in_transaction` (`stage_change` is its wrapper) inside the summary commit, with the proposer's own scope/evidence and a
`(meeting, evidence message, task)` key; its preview is a workflow delivery (`task_change_preview` proof, sealed by the shared
`seal_preview`) queued only after the summary post is ACKed (`task_change_plan_v1` row + outbox ACK hook). The decision path
(buttons, `act_change`, TOOL06 core) is shared unchanged. See `docs/p28-meeting-summary.md` item 17.

## Tests

`python -m meeting_ai.check_task_change` (real SQLite, real binder/services/evidence/outbox lease, no model, no Discord) and
`node --test voice_bot/test/task_change.test.js` (button transport and outbox buttons).
