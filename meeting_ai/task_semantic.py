"""Semantic (free-form) leader task ingress: no sentence pattern is required anywhere on this path.

The ONE routing call already made for the message returns an UNTRUSTED structured frame (stance, confidence,
verbatim spans, a local-time hint and, for follow-ups, which SHOWN pending draft it relates to). Everything below
is backend verification over the captured ORIGINAL text:

* spans must occur exactly once verbatim inside the message body (``ground_body``); anything else is dropped;
* owner/deadline values come only from the sealed P15 ledger of the event that supplied them (exact member
  alias/mention, project zone and settings version, event time, future deadline). A model time hint is only an
  INPUT to that same resolver (its own slot); it is never a value and never authority;
* a free-form request is stored as a flow of grounded span receipts and shown back to the leader as a fixed
  preview; the formal task is written ONLY after the leader's explicit Discord Reply containing exactly the
  confirmation token to the CURRENT, ACKed preview, through the unchanged ``assign_task`` service path with its
  live checks and idempotency. A proven, resolvable deterministic direct directive keeps its legacy path;
* follow-ups can only name a draft that was SHOWN to the model (root + version pinned in the routing snapshot);
  a changed, unshown or ambiguous reference changes nothing. A deterministic flow that a follow-up completes is
  converted into a confirmation preview with its verified fields kept.

Negation, questions, reports, quotations and hypotheticals never open a draft and never reach a legacy write.
Members never use this path (their proposals are unchanged); a DM never reaches it.
"""
import asyncio
import logging
import re
from zoneinfo import ZoneInfo

from team_storage import task_directive as td
from team_storage.common import StorageError
from team_storage.task_intent import Span, is_deictic
from team_storage.task_resolution import SettingsProof, event_instant, parse_instant, read_settings_proof
from .intent_router import analyze

LEGACY = object()          # "let the trusted legacy direct path handle this message"
WEEKDAYS = '一二三四五六日'
TASK_INTENTS = ('assign', 'propose', 'update', 'cancel')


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
    out['pending_flows'] = [{'ref': 'f%d' % i, 'title': p['title'], 'missing': list(p['missing']),
                             'awaiting_confirmation': not p['missing']} for i, p in enumerate(pending, 1)]
    snapshot = [{'ref': 'f%d' % i, 'root': p['root'], 'version': p['version']} for i, p in enumerate(pending, 1)]
    return out, snapshot


def _disjoint(a, b):
    return a is None or b is None or a.end <= b.start or b.end <= a.start


def _grounded(flow, value):
    """Span of a model value that occurs EXACTLY ONCE verbatim in the original and never touches the bot mention.
    The bot may be mentioned anywhere (start, middle, end): no pattern parser decides where the body is."""
    if not isinstance(value, str) or not value.strip():
        return None
    value, raw = value.strip(), flow.raw
    mention = re.compile(r'<@!?' + re.escape(flow.bot) + '>')
    if mention.search(value):
        return None
    first = raw.find(value)
    if first < 0 or raw.find(value, first + 1) >= 0:
        return None
    end = first + len(value)
    if any(first < m.end() and m.start() < end for m in mention.finditer(raw)):
        return None
    return Span(first, end, value)


def _hint(frame, deadline):
    value = frame.get('deadline_local')
    return value if (deadline is not None and isinstance(value, str) and td.HINT_FORMAT.fullmatch(value)) else None


async def confirm(flow):
    """The leader's Reply containing exactly the check mark. Returns a runtime, or None when the Reply does not
    target a draft (legacy/ordinary handling continues untouched)."""
    focus = await asyncio.to_thread(td.select_task_focus, flow.store, flow.scope, channel_id=flow.channel,
                                    reply_to_message_id=flow.reply)
    if focus['state'] in ('stale', 'restricted', 'not_allowed', 'ambiguous'):
        return flow.say('sem_stale')
    if focus['state'] != 'flow' or not focus.get('semantic'):
        return None
    if focus['missing']:
        return flow.say('sem_not_ready')
    if not await asyncio.to_thread(td.root_intact, flow.store, flow.scope, focus['root']):
        return flow.say('sem_edited')
    return await flow.offer_assign(focus['root'], focus['version'], evidence_id=flow.ref.id, reply=flow.reply, confirm=True)


async def handle(flow, pending):
    """Semantic decision for one routed message. Returns the runtime when it acted, ``LEGACY`` when a proven and
    resolvable direct directive owns the message, else None (nothing semantic applies)."""
    frame = flow.frame
    candidate, meta = flow.routed
    shown = meta.get('pending') if isinstance(meta.get('pending'), list) else [
        {'ref': 'f%d' % i, 'root': p['root'], 'version': p['version']} for i, p in enumerate(pending, 1)]
    target = None
    try:
        if frame.get('followup') != 'none' and (shown or pending):
            target = {s['ref']: s for s in shown}.get(frame.get('relates_to'))
            if target is None or (len(pending) > 1 and not flow.reply):
                return flow.say('sem_pick')            # unshown / ambiguous reference: never guess; many drafts need a Reply
            if not any(p['root'] == target['root'] and p['version'] == target['version'] for p in pending):
                return flow.say('sem_stale')           # the draft changed since it was shown to the model
            return await _followup(flow, target, frame, candidate)
        return await _new_root(flow, frame, candidate, meta)
    except StorageError as exc:
        if str(exc.error_code) in ('VERSION_CONFLICT', 'INVALID_EVIDENCE') and target is not None:
            intact = await asyncio.to_thread(td.root_intact, flow.store, flow.scope, target['root'])
            return flow.say('sem_stale' if intact else 'sem_edited')
        raise


async def _followup(flow, target, frame, candidate):
    action = frame.get('followup')
    inv, reply = flow.inv(), flow.reply
    if action == 'cancel':
        await asyncio.to_thread(td.cancel_semantic, flow.store, inv, target['root'], target['version'],
                                evidence_id=flow.ref.id, reply_to_message_id=reply)
        return flow.say('cancelled')
    owner, deadline = _grounded(flow, candidate.owner_reference), _grounded(flow, candidate.deadline_text)
    if owner is not None and not _disjoint(owner, deadline):
        deadline = None
    answers = []
    if owner is not None:
        answers.append({'field': 'owner', 'span': (owner.start, owner.end), 'text': owner.text, 'hint': None})
    if deadline is not None:
        answers.append({'field': 'deadline', 'span': (deadline.start, deadline.end), 'text': deadline.text,
                        'hint': _hint(frame, deadline)})
    if not answers:
        return flow.say('sem_no_field')
    out = await td.answer_semantic_with_checks(
        flow.store, inv, target['root'], target['version'], evidence_id=flow.ref.id, answers=answers, resolve=flow.resolve,
        snapshot=flow.base.provenance.snapshot, authorize=flow.base.authorize_sources, bot_user_id=flow.bot,
        reply_to_message_id=reply)
    if out['state'] == 'needs_clarification':
        from .task_nl_runtime import FIELD_NAME
        bad = out.get('field')
        return flow.say('field_unresolved', *FIELD_NAME[bad]) if bad in FIELD_NAME else flow.say('sem_no_field')
    return await flow.ask(out)


async def _resolvable(flow, legacy):
    """The proven deterministic match is usable as-is: owner unique, deadline resolvable and in the future."""
    try:
        owner = await flow.resolve(legacy.owner.text, '', td.SLOTS['owner'])
        due = await flow.resolve('', legacy.deadline.text, td.SLOTS['deadline'])
        return getattr(owner, 'owner_user_id', None) is not None and getattr(due, 'due_at', None) is not None
    except Exception:
        return False


async def _new_root(flow, frame, candidate, meta):
    stance, confident = frame.get('stance'), frame.get('confidence') == 'clear'
    if candidate.intent not in TASK_INTENTS or stance not in ('directive', 'suggestion', 'negation'):
        return None                                   # question / report / quotation / hypothetical / other
    if not await flow.leader():
        return None                                   # members keep the existing member-proposal behaviour
    if stance == 'negation':
        return flow.say('sem_negated')                # a refusal of a task is acknowledged; nothing is written
    if candidate.intent == 'update':
        return flow.say('update') if stance == 'directive' else None
    if candidate.intent not in ('assign', 'propose'):
        return None
    title = _grounded(flow, candidate.title)
    legacy = analyze(flow.raw, candidate, bot_user_id=flow.bot)
    if title is not None and is_deictic(title.text):
        # A leader pointing at a proposal ("這個提案"): never a draft titled by the pointer. The trusted
        # deterministic path binds the replied/unique proposal itself; otherwise nothing happens here.
        return LEGACY if legacy.action == 'direct' else None
    if title is None:
        return flow.say('need_title') if (stance == 'directive' and confident) else None
    owner, deadline = _grounded(flow, candidate.owner_reference), _grounded(flow, candidate.deadline_text)
    if not _disjoint(owner, title):
        owner = None
    if not _disjoint(deadline, title) or not _disjoint(owner, deadline):
        deadline = None
    if (legacy.action == 'direct' and stance == 'directive' and confident and owner is not None and deadline is not None
            and legacy.owner is not None and legacy.deadline is not None
            and (legacy.owner.text, legacy.deadline.text) == (owner.text, deadline.text) and await _resolvable(flow, legacy)):
        return LEGACY                                 # proven AND resolvable: trusted direct path, no confirmation needed
    out = await td.open_semantic_with_checks(
        flow.store, flow.inv(), evidence_id=flow.ref.id, bot_user_id=flow.bot, channel_id=flow.channel, title=title,
        owner=owner, deadline=deadline, hint=_hint(frame, deadline), review=not (stance == 'directive' and confident),
        deferred=bool(frame.get('deadline_deferred')), candidate_meta=meta, resolve=flow.resolve,
        snapshot=flow.base.provenance.snapshot, authorize=flow.base.authorize_sources)
    state = out['state']
    if state == 'open':
        return await flow.ask(out)
    if state == 'completed':
        task = await asyncio.to_thread(td.find_replay, flow.store, flow.inv(), out['root'])
        return flow.say('saved', task['title']) if task is not None else flow.say('refused')
    if state == 'existing_task':
        return flow.say('existing')
    if state == 'needs_title':
        return flow.say('need_title')
    if state == 'non_task':
        return None
    logging.warning('[tasks] semantic draft not opened (%s)', state)
    return flow.say('uncertain')
