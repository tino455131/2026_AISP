"""Semantic task ingress (P50): the model decides ALL language; the backend only verifies structure.

The model's native ``assign_task`` / ``create_task_proposal`` function call carries UNTRUSTED structured arguments: an UNTRUSTED
frame (stance, confidence, single_action, follow-up kind, a normalized local deadline, which SHOWN pending draft it relates to)
and verbatim spans. The tool NAME is the operation (``assign`` / ``propose``; ``propose`` can never become an immediate
assignment and a non-leader's ``assign`` is only ever a proposal). Nothing on this path
reads wording: no phrase regex, word list, sentence template, punctuation/question check or date/clock parser. What the
backend still owns and enforces over the captured ORIGINAL text:

* spans must occur exactly once verbatim inside the message, never touch the bot mention and not overlap each other
  (source provenance); anything else is dropped (the field is then asked, never guessed);
* owner values come only from the sealed P15 ledger of the event that supplied them (exact Discord mention ID or exact
  member alias, unique); the deadline is ONLY the model's ``deadline_local`` (``YYYY-MM-DD HH:MM``) resolved in the confirmed
  project zone at this event's own time and required to be in the future (no wording parse, no fallback);
* a clear leader directive (directive + clear + single_action, one owner mention, owner and deadline resolved) is written
  immediately through the unchanged ``assign_task`` writer (``td.auto_commit_ok`` + live ACL + idempotency) and answered
  with the persisted receipt (title / owner / deadline). Anything uncertain, incomplete, corrected or from an old draft is a
  preview that needs the leader's Reply containing exactly the check mark (the explicit control token);
* follow-ups can only name a draft that was SHOWN to the model (root + version pinned in the task context snapshot);
* pause / resume / cancel are model decisions (frame.followup) executed by the scoped, versioned storage transitions;
* a Reply to a proposal preview may supply its fields (model follow-up) or be turned into an assignment of that exact
  proposal by the leader (trusted reply selection, never an ID from the model). A null title is a bare pointer; an EXPLICIT
  title must be verbatim-grounded and equal (normalized, decided in storage) to that proposal's title, otherwise nothing is
  written or changed ('mismatch'): a title is never silently dropped and never retargets another work or a standalone task.

A member's grounded suggestion becomes a proposal only (never a draft or a task); a DM never reaches this module.
"""
import asyncio
import logging
import re
from zoneinfo import ZoneInfo

from team_storage import focus_policy as fp, task_directive as td, task_focus as tf
from team_storage.common import StorageError
from team_storage.task_intent import Span
from team_storage.task_resolution import SettingsProof, event_instant, parse_instant, read_settings_proof

WEEKDAYS = '一二三四五六日'
TASK_INTENTS = ('assign', 'propose')            # the operation is chosen by the native tool name only
MENTION_ID = re.compile(r'<@!?(\d+)>')          # a Discord mention token (identity), not wording
# P56 structured actions (frame.followup values, chosen by the MODEL; the backend only maps them to typed transitions):
CLARIFY_OPEN = {'clarify_new_or_update': 'new_or_update', 'clarify_missing': 'missing_fields'}
CHOICES = {'choose_new': 'new', 'choose_existing': 'existing'}


def lane_context(store, scope, request):
    """DB-only (no network, no model): (context for the routing call, snapshot of what was shown).

    The context carries the message-time anchor in the confirmed project zone and the drafts this message may
    relate to under stable refs f1, f2, ...; the snapshot pins root+version of exactly those refs so the later
    handler can never retarget another draft. Edited/deleted drafts are never listed."""
    out = {'timezone': None}
    try:
        reference = event_instant(scope.event_key)
        with store.connection() as c:
            proof = read_settings_proof(c, store, scope.team_id, reference, now=parse_instant(store.now()))
        if isinstance(proof, SettingsProof):
            local = reference.astimezone(ZoneInfo(proof.timezone))
            out.update(timezone=proof.timezone, now_local=local.strftime('%Y-%m-%d %H:%M'), weekday='週' + WEEKDAYS[local.weekday()])
    except Exception:
        out['timezone'] = None
    try:
        pending = td.semantic_pending(store, scope, channel_id=str(request['channel_id']),
                                      reply_to_message_id=request.get('reply_to_message_id'))
    except Exception:
        pending = []
    out['pending_flows'] = [_shown(i, p) for i, p in enumerate(pending, 1)]
    snapshot = [{'ref': 'f%d' % i, 'root': p['root'], 'version': p['version']} for i, p in enumerate(pending, 1)]
    return out, snapshot


def _shown(index, p):
    """One pending item as the model sees it. A clarification also carries its CURRENT sealed values (owner / deadline as
    displayed) and its valid choices, so the model can answer it (followup choose_new / choose_existing, relates_to=ref)."""
    clarify = p.get('clarify')
    item = {'ref': 'f%d' % index, 'title': p['title'], 'missing': list(p['missing']),
            'awaiting_confirmation': not p['missing'] and not (clarify or {}).get('pending')}
    if clarify:
        item.update(clarify=clarify, owner=p.get('owner'), deadline=p.get('deadline'))
    return item


def _disjoint(a, b):
    return a is None or b is None or a.end <= b.start or b.end <= a.start


def _bot_marks(flow):
    """(start, end) of every form of the trusted bot mention in the original (identity tokens, not wording)."""
    marks = []
    for token in ('<@' + flow.bot + '>', '<@!' + flow.bot + '>'):
        at = flow.raw.find(token)
        while at >= 0:
            marks.append((at, at + len(token)))
            at = flow.raw.find(token, at + 1)
    return marks


def _grounded(flow, value):
    """Span of a model value that occurs EXACTLY ONCE verbatim in the original and never touches the bot mention.
    The bot may be mentioned anywhere (start, middle, end): no pattern parser decides where the body is."""
    if not isinstance(value, str) or not value.strip():
        return None
    value, raw = value.strip(), flow.raw
    first = raw.find(value)
    if first < 0 or raw.find(value, first + 1) >= 0:
        return None
    end = first + len(value)
    if any(first < stop and start < end for start, stop in _bot_marks(flow)):
        return None
    return Span(first, end, value)


def _hint(frame, deadline):
    """The model's normalized local deadline, usable only with a grounded deadline span and the exact structured format."""
    value = frame.get('deadline_local')
    return value if (deadline is not None and isinstance(value, str) and td.HINT_FORMAT.fullmatch(value)) else None


def _owner_choice(flow, owner, candidate):
    """(owner text for the P15 resolver, state): how the model's ``owner_ref`` (a Member Context ref the backend redeems) relates to the
    grounded owner span of the original. Identifier structure only (the ``<@id>`` token), never wording:

    * ``none`` / ``span``  NO ref (null): exactly the legacy behaviour (the grounded span, or nothing);
    * ``invalid``          a NON-null ref that this request's context cannot redeem (never issued, another scope, no context): the
                           call is refused before any write - a ref is never silently ignored;
    * ``both``             the span is an explicit mention of the SAME person the ref names (a normal, evidenced owner);
    * ``ref``              a ref but NO owner span: the identity is the model's reading only -> preview, never an auto-write;
    * ``name_ref``         a ref next to a non-mention name span (e.g. a typo): the SELECTED human is used for a preview that the leader
                           explicitly confirms (the bare name is not used and nothing is substituted silently); never auto;
    * ``conflict``         an explicit mention of ANOTHER person than the ref: nothing is chosen and nothing is offered (the owner is asked).
    For ``ref`` / ``name_ref`` the returned text is the selected human as the resolver's lookup input (one fresh REST read of exactly that
    human); the evidence of the message stays the captured original, and no synthesized mention is ever used as a source span."""
    if getattr(candidate, 'owner_ref', None) is None:
        return (owner.text if owner is not None else ''), ('span' if owner is not None else 'none')
    redeem = getattr(flow, 'ref_owner', None)
    uid = redeem(candidate) if callable(redeem) else None
    if uid is None:
        return '', 'invalid'
    if owner is None:
        return '<@%s>' % uid, 'ref'
    mentioned = MENTION_ID.fullmatch(owner.text.strip())
    if mentioned is None:
        return '<@%s>' % uid, 'name_ref'
    return (owner.text, 'both') if mentioned.group(1) == uid else ('', 'conflict')


REFUSED_OWNER = ('invalid', 'conflict')


def _ref_blocks(flow, candidate):
    """A draft follow-up writes an owner only from a grounded explicit mention. With a non-null ``owner_ref`` that is allowed only when the
    mention names the SAME person the ref redeems to; an unredeemable, conflicting, name-only or ref-only reading is refused (no write)."""
    if getattr(candidate, 'owner_ref', None) is None:
        return False
    return _owner_choice(flow, _grounded(flow, candidate.owner_reference), candidate)[1] != 'both'


def _single_owner(flow, owner):
    """Identity structure only: no OTHER member mention besides the (single) owner can be in a directive that is written at
    once (two people named = two owners = not a single clear action)."""
    raw = flow.raw
    for start, stop in _bot_marks(flow):
        raw = raw[:start] + ' ' * (stop - start) + raw[stop:]
    others = set(MENTION_ID.findall(raw))
    owner_ids = set(MENTION_ID.findall(owner.text))
    return len(others) <= 1 and (not others or others == owner_ids)


async def confirm(flow):
    """The leader's Reply containing exactly the check mark. Returns a runtime, or None when the Reply does not
    target a draft (ordinary handling continues untouched)."""
    focus = await asyncio.to_thread(td.select_task_focus, flow.store, flow.scope, channel_id=flow.channel,
                                    reply_to_message_id=flow.reply)
    if focus['state'] in ('stale', 'restricted', 'not_allowed', 'ambiguous'):
        return flow.say('sem_stale')
    if focus['state'] != 'flow' or not focus.get('semantic'):
        return None
    if (focus.get('clarify') or {}).get('pending'):
        return flow.say('sem_clarify_pending')       # the check mark never answers (or writes on) an unanswered choice
    if focus['missing']:
        return flow.say('sem_not_ready')
    if not await asyncio.to_thread(td.root_intact, flow.store, flow.scope, focus['root']):
        return flow.say('sem_edited')
    return await flow.offer_assign(focus['root'], focus['version'], evidence_id=flow.ref.id, reply=flow.reply, confirm=True)


async def handle(flow, pending):
    """Semantic decision for one routed message. Returns the runtime when it acted, else None (nothing semantic applies)."""
    frame = flow.frame
    candidate, meta = flow.routed
    shown = meta.get('pending') if isinstance(meta.get('pending'), list) else [
        {'ref': 'f%d' % i, 'root': p['root'], 'version': p['version']} for i, p in enumerate(pending, 1)]
    target = None
    action = frame.get('followup')
    ref = frame.get('relates_to')
    has_targets = bool(shown or pending)
    if flow.bound is not None:
        return await _bound_reply(flow, frame, candidate, meta, action, ref)     # P0-A: a verified proposal preview owns this Reply
    try:
        # Structure only, BEFORE any write: a follow-up never starts a new task, draft or proposal. ``relates_to`` may only name a
        # ref this model was SHOWN, and only together with a follow-up that continues a draft (answer / correction / cancel, or a
        # pause). A ref with ``followup=none`` or ``resume``, or an unshown / stale ref, is inconsistent: nothing changes (a fixed
        # question when drafts exist, an inert no-op when none do).
        if ref is not None and (ref not in {s['ref'] for s in shown} or action in ('none', 'resume') or action in CLARIFY_OPEN):
            return flow.say('sem_pick') if has_targets else None
        if getattr(candidate, 'owner_ref', None) is not None and action not in ('pause', 'resume', 'cancel'):
            # A non-null owner_ref must redeem in THIS request's exact scope before anything is decided (assignment, proposal, draft
            # follow-up, clarification): an unredeemable ref is a typed refusal, never silently ignored and never a write.
            redeem = getattr(flow, 'ref_owner', None)
            if not callable(redeem) or redeem(candidate) is None:
                return flow.say('field_unresolved', *FIELD_NAME['owner'])
        if action == 'pause':
            return await _pause(flow)
        if action == 'resume':
            return await _resume(flow)
        if action == 'none':
            return await _new_root(flow, frame, candidate, meta)
        if action in CLARIFY_OPEN:
            return await _clarify_open(flow, frame, candidate, meta, CLARIFY_OPEN[action])
        # answer / correction / cancel / choose_*: continue an existing draft or proposal, or do nothing at all
        if flow.reply and (action in CHOICES or ref is not None) and await _proposal_target(flow) is not None:
            return flow.say('sem_pick')         # P0-A: a Reply to a proposal preview never answers a pending draft / clarification by implication
        if flow.reply and action not in CHOICES:
            out = await _proposal_followup(flow, frame, candidate, action)
            if out is not None:
                return out
        if not has_targets:
            return None                                # nothing to continue: inert, never a new root
        target, guard, refusal = await _address(flow, frame, candidate, shown, pending)
        if refusal is not None:
            return refusal
        if not any(p['root'] == target['root'] and p['version'] == target['version'] for p in pending):
            return flow.say('sem_stale')               # the draft changed since it was shown to the model
        info = next(p for p in pending if p['root'] == target['root'] and p['version'] == target['version'])
        return await _followup(flow, target, frame, candidate, guard, info)
    except StorageError as exc:
        if str(exc.error_code) in ('VERSION_CONFLICT', 'INVALID_EVIDENCE') and target is not None:
            intact = await asyncio.to_thread(td.root_intact, flow.store, flow.scope, target['root'])
            return flow.say('sem_stale' if intact else 'sem_edited')
        raise


async def _pause(flow):
    """The model decided the leader wants the pending draft(s) set aside: ONE scoped barrier row (nothing is mutated)."""
    if not await flow.leader() or not flow.same_message:
        return None
    if await asyncio.to_thread(td.apply_event, flow.store, flow.scope, channel_id=flow.channel, kind='control_pause'):
        return flow.say('pause_set')
    return None


async def _resume(flow):
    if not await flow.leader() or not flow.same_message:
        return None
    out = await asyncio.to_thread(td.resume_unique, flow.store, flow.inv(), evidence_id=flow.ref.id, bot_user_id=flow.bot,
                                  channel_id=flow.channel)
    if out['state'] == 'flow':
        return await flow.ask(out)
    return flow.say('pick' if out['state'] == 'ambiguous' else 'no_resume')


async def _address(flow, frame, candidate, shown, pending):
    """(shown draft, writer guard, refusal): which ONE draft may this follow-up continue? The model's ``relates_to`` is
    only a hint over the refs it was SHOWN; the backend decides with the shared focus policy (verbatim title evidence,
    unique live target, pause barrier, edited/unshown/hidden targets) and refuses instead of guessing."""
    by_ref = {s['ref']: s for s in shown}
    named = by_ref.get(frame.get('relates_to'))
    if frame.get('relates_to') is not None and named is None:
        return None, None, flow.say('sem_pick')                # unknown / unshown reference
    # The only target evidence is structured: the model's ``title`` identifier (null for a bare slot answer), which must occur
    # EXACTLY ONCE verbatim in the original. An identifier that is given but not grounded is never silently dropped: refuse.
    # The message wording itself is never searched for a draft.
    # A ``choose_*`` answer's title is the NEW value (grounded later by ``_choose``), never evidence of WHICH draft is meant.
    choosing = frame.get('followup') in CHOICES
    named_title = None if choosing else _grounded(flow, candidate.title)
    if not choosing and isinstance(candidate.title, str) and candidate.title.strip() and named_title is None:
        return None, None, flow.say('sem_pick')
    evidence = fp.Evidence(named_title.text if named_title is not None else None)
    if flow.reply:
        # An explicit Reply to the actor's own ACKed question selects ONLY that draft; the SAME policy still checks the
        # whole eligible scope, so a title naming a DIFFERENT (or no live) draft is a conflict: never fill/correct/cancel.
        only = pending[0] if len(pending) == 1 else None
        target = next((s for s in shown if only and s['root'] == only['root']), None)
        if target is None or (named is not None and named['root'] != target['root']):
            return None, None, flow.say('sem_pick')
        d = await asyncio.to_thread(td.decide_default, flow.store, flow.scope, channel_id=flow.channel, evidence=evidence,
                                    reply=('flow', target['root']))
        if d['state'] != 'reply_ok':
            return None, None, flow.say('sem_pick')
        return target, td.default_guard(flow.store, flow.scope, channel_id=flow.channel, evidence=evidence, reply=True), None
    ref = ('flow', named['root']) if named else None
    d = await asyncio.to_thread(td.decide_default, flow.store, flow.scope, channel_id=flow.channel, evidence=evidence, ref=ref)
    if d['state'] == 'suppressed':
        return None, None, flow.say('paused')
    if d['state'] in ('stale', 'none'):
        return None, None, flow.say('sem_edited' if d.get('reason') == 'edited' else 'sem_stale')
    target = next((s for s in shown if d['state'] == 'flow' and s['root'] == d['root']), None)
    if target is None or (named is None and d.get('by') != 'title'):
        return None, None, flow.say('sem_pick')                # ambiguous, conflicting, mixed, unshown or unreferenced
    return target, td.default_guard(flow.store, flow.scope, channel_id=flow.channel, evidence=evidence, reply=False), None


def _answers(flow, frame, candidate, avoid=None):
    """Field answers (owner / deadline) of this message: grounded verbatim spans, never overlapping each other or ``avoid``
    (e.g. a new title span); the deadline only with the model's normalized local value (the writer re-resolves it)."""
    owner, deadline = _grounded(flow, candidate.owner_reference), _grounded(flow, candidate.deadline_text)
    if not _disjoint(owner, avoid):
        owner = None
    if not _disjoint(deadline, avoid):
        deadline = None
    if owner is not None and not _disjoint(owner, deadline):
        deadline = None
    hint = _hint(frame, deadline)
    answers = []
    if owner is not None:
        answers.append({'field': 'owner', 'span': (owner.start, owner.end), 'text': owner.text, 'hint': None})
    if hint is not None:
        answers.append({'field': 'deadline', 'span': (deadline.start, deadline.end), 'text': deadline.text, 'hint': hint, 'norm': True})
    return answers


async def _choose(flow, target, frame, candidate, guard, info):
    """The model's ``choose_new`` / ``choose_existing`` answer to ONE shown pending clarification (relates_to / Reply)."""
    action = frame.get('followup')
    choice = CHOICES[action]
    clarify = info.get('clarify') or {}
    if not clarify.get('pending') or choice not in clarify.get('choices', ()):
        return flow.say('sem_pick')                   # not a clarification, already answered, or a choice it does not offer
    if frame.get('confidence') != 'clear' or frame.get('stance') not in ('directive', 'suggestion', 'other'):
        # Uncertain / questioning / negating decision: NOTHING is written, so the shown question stays the valid Reply target.
        return flow.say('clarify_retry')
    title, answers = None, []
    if choice == 'new':
        if _ref_blocks(flow, candidate):
            return flow.say('field_unresolved', *FIELD_NAME['owner'])  # no write: the ref must agree with an explicit mention
        if isinstance(candidate.title, str) and candidate.title.strip():
            title = _grounded(flow, candidate.title)
            if title is None:
                return flow.say('title_unresolved')   # an explicit new title is never silently dropped or reused from the old one
        answers = _answers(flow, frame, candidate, avoid=title)
        bad = _unusable(candidate, frame, answers)
        if bad:
            return flow.say('field_unresolved', *FIELD_NAME[bad])   # all-or-nothing: no choice stored, the old question stays valid
    # Only a CLEAR, single, directive ``assign_task`` choice of ``new`` may even REQUEST an immediate write; storage seals the
    # request only when ``_clarify_auto_ok`` holds (explicit Reply to the current ACKed question, <=10 min, no correction).
    auto = (choice == 'new' and frame.get('stance') == 'directive' and frame.get('single_action') is True
            and candidate.intent == 'assign' and flow.same_message)
    out = await td.choose_with_checks(flow.store, flow.inv(), target['root'], target['version'], choice=choice, evidence_id=flow.ref.id,
                                      bot_user_id=flow.bot, title=title, auto=auto, answers=answers, resolve=flow.resolve,
                                      snapshot=flow.base.provenance.snapshot, authorize=flow.base.authorize_sources,
                                      reply_to_message_id=flow.reply, guard=guard)
    if out.get('state') == 'needs_clarification':
        bad = out.get('field')                        # a value that could not be resolved: nothing was stored (atomic)
        return flow.say('field_unresolved', *FIELD_NAME[bad]) if bad in FIELD_NAME else flow.say('clarify_retry')
    if choice == 'existing':
        return flow.say('clarify_existing')           # only the clarification is closed; any change goes through the existing flows
    if out.get('clarify_auto') and not out['missing']:
        return await flow.offer_assign(out['root'], out['version'])
    return await flow.ask(out)


def _unusable(candidate, frame, answers):
    """The field whose value the model ATTEMPTED to give in this message but that did not become a usable answer (ungrounded or
    overlapping span, no normalized deadline), else None. A clarification never ignores such an attempt (no silent reuse of the
    old value): the caller writes nothing and says which field to restate."""
    got = {a['field'] for a in answers}
    if isinstance(candidate.owner_reference, str) and candidate.owner_reference.strip() and 'owner' not in got:
        return 'owner'
    if ((isinstance(candidate.deadline_text, str) and candidate.deadline_text.strip()) or frame.get('deadline_local')) \
            and 'deadline' not in got:
        return 'deadline'
    return None


async def _followup(flow, target, frame, candidate, guard=None, info=None):
    action = frame.get('followup')
    if action in CHOICES:
        return await _choose(flow, target, frame, candidate, guard, info or {})
    clarify = (info or {}).get('clarify')              # a pending clarification (choice still open) or its continuation
    inv, reply = flow.inv(), flow.reply
    if action == 'cancel':
        if frame.get('confidence') != 'clear' or frame.get('stance') in ('question', 'report', 'quotation', 'hypothetical') \
                or not flow.same_message:
            return flow.say('uncertain')           # the model itself was not sure: nothing changes
        await asyncio.to_thread(td.cancel_semantic, flow.store, inv, target['root'], target['version'],
                                evidence_id=flow.ref.id, reply_to_message_id=reply, guard=guard)
        return flow.say('cancelled')
    if _ref_blocks(flow, candidate):
        return flow.say('field_unresolved', *FIELD_NAME['owner'])      # a draft takes an owner only from an explicit, agreeing mention
    answers = _answers(flow, frame, candidate)
    if clarify and answers:
        bad = _unusable(candidate, frame, answers)
        if bad:
            return flow.say('field_unresolved', *FIELD_NAME[bad])      # nothing written; never a silent partial reuse
    if not answers:
        if candidate.deadline_text or frame.get('deadline_local'):
            return flow.say('field_unresolved', *FIELD_NAME['deadline'])   # a deadline was given but not a usable one
        if candidate.owner_reference or candidate.owner_ref:               # a ref alone never completes a draft: ask for the explicit @
            return flow.say('field_unresolved', *FIELD_NAME['owner'])
        return flow.say('sem_no_field')
    # Only a CLEAR 'answer' that fills a missing field may complete the flow in this event (the writer re-checks all of
    # it in td.auto_commit_ok: untouched auto draft, explicit Reply to the ACKed question, time window, no correction).
    # Only the ``assign_task`` operation may complete a draft in this very event; a ``create_task_proposal`` answer always ends in
    # the preview + check mark (a proposal is never escalated to an immediate assignment).
    clear = (action == 'answer' and frame.get('confidence') == 'clear'
             and frame.get('stance') in ('directive', 'suggestion', 'other') and candidate.intent == 'assign'
             and flow.same_message and len(answers) == 1)
    # Clarifications: a clear, single, directive ``assign_task`` ANSWER (never a correction / proposal turn) may request the direct
    # completion; storage seals it only when ``_clarify_auto_ok`` holds (all omissions filled by this one explicit Reply, current
    # ACKed question, <=10 min, nothing already provided changes, choice made). A partial change of a still-unanswered choice just
    # re-renders the SAME clarification.
    request = bool(clarify) and action == 'answer' and frame.get('confidence') == 'clear' and frame.get('stance') == 'directive' \
        and frame.get('single_action') is True and candidate.intent == 'assign' and flow.same_message
    out = await td.answer_semantic_with_checks(flow.store, inv, target['root'], target['version'], answers=answers,
                                               evidence_id=flow.ref.id, resolve=flow.resolve, snapshot=flow.base.provenance.snapshot,
                                               authorize=flow.base.authorize_sources, bot_user_id=flow.bot,
                                               reply_to_message_id=reply, guard=guard, auto=request, strict=bool(clarify))
    if out['state'] == 'needs_clarification':
        bad = out.get('field')
        return flow.say('field_unresolved', *FIELD_NAME[bad]) if bad in FIELD_NAME else flow.say('sem_no_field')
    if clarify:
        if out.get('clarify_auto') and not out['missing']:
            return await flow.offer_assign(out['root'], out['version'])
        return await flow.ask(out)
    if clear and out.get('auto') and out.get('auto_reply_ok') and not out['missing']:
        return await flow.offer_assign(out['root'], out['version'])    # explicit Reply to the ACKed question, <=10 min (storage-verified)
    return await flow.ask(out)                                          # otherwise: preview + the check mark, never a silent write


FIELD_NAME = {'owner': ('主責', '請直接 @ 那位成員（名字沒有唯一符合時我不會猜）。'),
              'deadline': ('期限', '請寫出完整且明確的日期與時間（含上午／下午）。')}


async def _proposal_target(flow):
    """A Reply to the ACKed preview of a proposal this actor may act on (trusted focus), else None."""
    if not flow.reply:
        return None
    focus = await asyncio.to_thread(tf.resolve_reply_focus, flow.store, flow.scope, channel_id=flow.channel,
                                    reply_to_message_id=flow.reply)
    return {**focus, 'via': 'reply'} if focus.get('state') == 'proposal' else None


async def _title_conflicts_with_reply(flow, candidate):
    """True when the model supplied an EXPLICIT title that does not name the proposal this Reply selects. A null/blank title
    (a bare pointer) never conflicts; a title that is given but not verbatim-grounded is never silently dropped. The title
    comparison is structural identity of normalized titles, decided in storage (no wording rule)."""
    value = candidate.title
    if not isinstance(value, str) or not value.strip():
        return False
    named = _grounded(flow, value)
    if named is None:
        return True
    return not await asyncio.to_thread(td.proposal_title_matches, flow.store, flow.scope, channel_id=flow.channel,
                                       reply_to_message_id=flow.reply, title=named.text)


def _same_binding(flow, focus):
    """P0-A: with a verified ingress binding, the Reply must STILL select exactly that proposal id + version (no binding: always true)."""
    bound = flow.bound
    return bound is None or (focus is not None and focus.get('proposal_id') == bound['proposal_id'] and focus.get('version') == bound['version'])


async def _bound_reply(flow, frame, candidate, meta, action, ref):
    """P0-A: a Reply the ingress bound (verified, authorized, id + version) to ONE proposal preview. The model's native call may only
    (a) supply fields for / withdraw THAT proposal (answer / correction / cancel), or (b) as the leader assign THAT proposal
    (``none``, linked by the trusted Reply selection). The exact binding is re-read before any write, so a proposal that went stale while
    the model ran fails closed. A pause / resume / clarification / choice / draft reference, or a member's new proposal, is never an
    implicit continuation of an unrelated draft or a new create: fixed text, nothing written."""
    try:
        focus = await _proposal_target(flow)
        if not _same_binding(flow, focus):
            return flow.say('reply_stale')
        if not flow.same_message:
            return flow.say('sem_changed')
        if ref is not None or action in ('pause', 'resume') or action in CLARIFY_OPEN or action in CHOICES:
            return flow.say('reply_scope')
        if getattr(candidate, 'owner_ref', None) is not None and action != 'cancel':
            redeem = getattr(flow, 'ref_owner', None)
            if not callable(redeem) or redeem(candidate) is None:
                return flow.say('field_unresolved', *FIELD_NAME['owner'])
        if action == 'none':
            return await _new_root(flow, frame, candidate, meta)
        return await _proposal_followup(flow, frame, candidate, action) or flow.say('reply_scope')
    except StorageError as exc:
        if str(exc.error_code) in ('VERSION_CONFLICT', 'INVALID_EVIDENCE'):
            return flow.say('reply_stale')
        raise


async def _proposal_followup(flow, frame, candidate, action):
    """The model says this Reply supplies fields for / withdraws the proposal preview it replies to."""
    focus = await _proposal_target(flow)
    if not _same_binding(flow, focus):
        return flow.say('reply_stale')
    if focus is None or not flow.same_message:
        return None
    if await _title_conflicts_with_reply(flow, candidate):
        return flow.say('mismatch')                    # the structured title names another work: never retarget, change nothing
    if action == 'cancel':
        if frame.get('confidence') != 'clear' or frame.get('stance') in ('question', 'report', 'quotation', 'hypothetical'):
            return flow.say('uncertain')
        if focus.get('requester_id') != flow.scope.actor_id:
            return flow.say('stop_not_owner')
        guard = flow.guard(focus)
        try:
            await asyncio.to_thread(tf.stop_preview_focus, flow.store, flow.scope, delivery_id=focus['preview_delivery_id'],
                                    guard=(lambda c: guard(c, 'proposal', focus['proposal_id'])) if guard else None)
        except StorageError as exc:
            if str(exc.error_code) != 'VERSION_CONFLICT':
                raise
            return flow.say('sem_stale')
        return flow.say('stop_proposal')
    owner, deadline = _grounded(flow, candidate.owner_reference), _grounded(flow, candidate.deadline_text)
    if owner is not None and not _disjoint(owner, deadline):
        deadline = None
    hint = _hint(frame, deadline)
    # The Reply updates a PREVIEW only (the leader still confirms), so the model's owner_ref may name the owner here even when the Reply
    # holds no (or only a misspelled) mention; an unredeemable ref, or an explicit mention of ANOTHER person than the ref, changes nothing.
    owner_text, state = _owner_choice(flow, owner, candidate)
    if state in REFUSED_OWNER:
        return flow.say('field_unresolved', *FIELD_NAME['owner'])
    if not owner_text and hint is None:
        return flow.say('not_field')
    await flow.observe((focus['proposal_id'],))
    return await flow.offer_proposal(None, owner_text, hint or '', proposal=focus)


async def _member_proposal(flow, stance, candidate, frame):
    """A member's grounded suggestion becomes a PROPOSAL (never a task, never a draft): the title is a unique verbatim span
    of the original message, owner by exact mention/alias, the deadline only the model's normalized local value, all
    resolved by the sealed P15 resolver. Anything else keeps the existing member behaviour (None)."""
    if stance not in ('directive', 'suggestion') or candidate.intent not in ('assign', 'propose') or not flow.same_message:
        return None
    title, owner, deadline = (_grounded(flow, candidate.title), _grounded(flow, candidate.owner_reference),
                              _grounded(flow, candidate.deadline_text))
    if title is None or not (candidate.owner_reference or candidate.deadline_text or candidate.owner_ref):
        return None            # a model title alone is never evidence of a proposal either (same rule as the leader path)
    if not _disjoint(owner, title):
        owner = None
    if not _disjoint(deadline, title) or not _disjoint(owner, deadline):
        deadline = None
    hint = _hint(frame, deadline)
    owner_text, state = _owner_choice(flow, owner, candidate)         # a proposal is a preview by construction: a ref may name the owner
    if state in REFUSED_OWNER:
        return flow.say('field_unresolved', *FIELD_NAME['owner'])   # unredeemable ref / conflicting mention: nothing is offered
    return await flow.offer_proposal(title.text, owner_text, hint or '')


async def _new_root(flow, frame, candidate, meta):
    stance, confident = frame.get('stance'), frame.get('confidence') == 'clear'
    if candidate.intent not in TASK_INTENTS or stance not in ('directive', 'suggestion', 'negation'):
        return None                                   # question / report / quotation / hypothetical / other
    if not await flow.leader():
        if flow.bound is not None:
            return flow.say('reply_scope')            # P0-A: a member replying to a proposal preview never creates another proposal
        return await _member_proposal(flow, stance, candidate, frame)
    if stance == 'negation':
        return flow.say('sem_negated')                # a refusal of a task is acknowledged; nothing is written
    title = _grounded(flow, candidate.title)
    owner, deadline = _grounded(flow, candidate.owner_reference), _grounded(flow, candidate.deadline_text)
    proposal = await _proposal_target(flow)           # a Reply to a proposal preview links THAT proposal (trusted selection)
    if not _same_binding(flow, proposal):
        return flow.say('reply_stale')                # P0-A: went stale / changed since the ingress verified it: never an unrelated create
    selection = {'via': 'reply', 'reply_to': flow.reply} if proposal is not None else None
    if selection is not None and await _title_conflicts_with_reply(flow, candidate):
        return flow.say('mismatch')                   # an explicit title naming another work never writes this proposal
    if title is None and selection is None:
        return flow.say('need_title') if (stance == 'directive' and confident) else None
    if not (candidate.owner_reference or candidate.deadline_text or candidate.owner_ref):
        return None            # a model title alone is never evidence of a task: ordinary answer, nothing drafted
    if title is not None:
        if not _disjoint(owner, title):
            owner = None
        if not _disjoint(deadline, title):
            deadline = None
    if not _disjoint(owner, deadline):
        deadline = None
    hint = _hint(frame, deadline)                     # None => the deadline is asked (never read from the wording)
    owner_text, owner_state = _owner_choice(flow, owner, candidate)
    if owner_state in REFUSED_OWNER:
        return flow.say('field_unresolved', *FIELD_NAME['owner'])   # unredeemable ref / the mention names another person: no offer at all
    if owner_state in ('ref', 'name_ref'):
        # The model selected the owner (a Member Context ref) but the message holds no explicit mention of that person (none, or a
        # misspelled name): that reading is never evidence for a draft or an immediate assignment. It becomes a PROPOSAL preview for the
        # SELECTED human that the leader explicitly confirms. Without a grounded title (or on a Reply to another proposal) it is asked.
        if title is None or selection is not None:
            return flow.say('field_unresolved', *FIELD_NAME['owner'])
        return await flow.offer_proposal(title.text, owner_text, hint or '')
    directive = stance == 'directive' and confident and frame.get('single_action') is True and flow.same_message
    # Clear single leader directive with a uniquely resolved owner: opened as ``auto``; if owner and deadline both resolve
    # in this very event the SAME writer, with the same checks as every assignment, creates the task at once. A slot that is
    # missing, unresolved or ambiguous becomes a question (one single answer to that slot completes it, writer-checked).
    # A ref that disagrees with the explicit mention (conflict) or sits next to a bare name (name_ref) is never auto-written.
    auto = (directive and candidate.intent == 'assign' and owner is not None and not frame.get('deadline_deferred')
            and owner_state in ('span', 'both') and _single_owner(flow, owner))
    args = dict(evidence_id=flow.ref.id, bot_user_id=flow.bot, channel_id=flow.channel, title=title, owner=owner,
                deadline=deadline, deferred=bool(frame.get('deadline_deferred')), candidate_meta=meta, resolve=flow.resolve,
                snapshot=flow.base.provenance.snapshot, authorize=flow.base.authorize_sources, pending_deadline=None,
                new_task=bool(candidate.new_task), proposal_selection=selection, observe=flow.observe)
    out, used_auto = None, False
    if auto:
        try:
            out = await td.open_semantic_with_checks(flow.store, flow.inv(), hint=hint, review=False, auto=True, **args)
            used_auto = True
        except StorageError as exc:
            if str(exc.error_code) != 'INVALID_ARGUMENT':
                raise                                 # permission/stale/etc. keep their typed refusal
    if out is None:                                   # not automatic: an ordinary draft the leader confirms
        out = await td.open_semantic_with_checks(flow.store, flow.inv(), hint=hint,
                                                 review=not (stance == 'directive' and confident), **args)
    return await _opened(flow, out, used_auto)


async def _clarify_open(flow, frame, candidate, meta, kind):
    """P56: the model decided to ASK (new vs update of an existing task, or the missing parts of a new assignment). The
    question is made durable FIRST: the same verified root as any draft (grounded title / owner / deadline spans, P15 receipts,
    leader ACL, idempotent root) with a sealed clarification descriptor pinned to the current leadership epoch. Leader only: a
    member's call is ignored (no member escalation, nothing written). It never writes a task, never auto-commits, and a ✅ on it
    is refused until the choice is made."""
    if frame.get('stance') not in ('directive', 'suggestion') or not flow.same_message or not await flow.leader():
        return None
    # The leadership epoch the MODEL was shown (team identity read BEFORE its call). Storage requires it to still be current, so
    # a leader change racing this call (even A -> B -> A) can never open a question under the wrong epoch. No identity: fail closed.
    identity = flow.base.team_identity or {}
    epoch = identity.get('version') if (identity.get('state') == 'active' and identity.get('leader_user_id') == flow.scope.actor_id) else None
    if type(epoch) is not int:
        return flow.say('refused')
    title = _grounded(flow, candidate.title)
    if title is None:
        return flow.say('need_title')
    if _ref_blocks(flow, candidate):
        return flow.say('field_unresolved', *FIELD_NAME['owner'])      # a stored question keeps an owner only from an agreeing explicit mention
    owner, deadline = _grounded(flow, candidate.owner_reference), _grounded(flow, candidate.deadline_text)
    if not _disjoint(owner, title):
        owner = None
    if not _disjoint(deadline, title) or not _disjoint(owner, deadline):
        deadline = None
    out = await td.open_semantic_with_checks(
        flow.store, flow.inv(), hint=_hint(frame, deadline), review=False, auto=False, clarify=kind, evidence_id=flow.ref.id,
        bot_user_id=flow.bot, channel_id=flow.channel, title=title, owner=owner, deadline=deadline,
        deferred=bool(frame.get('deadline_deferred')), candidate_meta=meta, resolve=flow.resolve,
        snapshot=flow.base.provenance.snapshot, authorize=flow.base.authorize_sources, pending_deadline=None,
        new_task=bool(candidate.new_task), proposal_selection=None, observe=flow.observe, epoch=epoch)
    return await _opened(flow, out, False)


async def _opened(flow, out, used_auto):
    state = out['state']
    if state == 'open' and used_auto and not out['missing'] and out.get('review') is not True:
        return await flow.offer_assign(out['root'], out['version'])     # same writer, same checks as every direct creation
    if state == 'open':
        return await flow.ask(out)
    if state == 'completed':
        task = await asyncio.to_thread(td.find_replay, flow.store, flow.inv(), out['root'])
        return flow.saved(task) if task is not None else flow.say('refused')
    if state == 'origin_exists':
        return flow.origin_replay(out['task'])        # another trusted entry made this origin's SAME assignment: factual receipt / closed note
    if state == 'origin_conflict':
        return flow.say('origin_conflict')            # a different (or unverifiable) assignment under one origin: nothing created
    if state == 'existing_task':
        return flow.say('existing')
    if state == 'needs_title':
        return flow.say('need_title')
    if state == 'proposal_unavailable':
        return flow.say('proposal_gone')
    if state == 'proposal_mismatch':
        return flow.say('mismatch')                   # decided again inside the write transaction; nothing was written
    if state == 'non_task':
        return None
    logging.warning('[tasks] semantic draft not opened (%s)', state)
    return flow.say('uncertain')
