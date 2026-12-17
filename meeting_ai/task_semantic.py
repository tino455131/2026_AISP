"""Semantic (free-form) leader task ingress: no sentence pattern is required anywhere on this path.

The model's native ``task_request`` function call (tool_choice=auto; there is no separate classification call) carries an UNTRUSTED structured frame (stance, confidence,
verbatim spans, a local-time hint and, for follow-ups, which SHOWN pending draft it relates to). Everything below
is backend verification over the captured ORIGINAL text:

* spans must occur exactly once verbatim inside the message body (``ground_body``); anything else is dropped;
* owner/deadline values come only from the sealed P15 ledger of the event that supplied them (exact member
  alias/mention, project zone and settings version, event time, future deadline). A model time hint is only an
  INPUT to that same resolver (its own slot, this event's reference time, the confirmed zone): when it is supplied with a
  uniquely grounded deadline span it is the PRIMARY input (no wording parse, no fallback; an invalid value is asked, never
  written); it is never a value and never authority;
* a free-form request is stored as a flow of grounded span receipts and shown back to the leader as a fixed
  preview; the formal task is written after the leader's explicit Discord Reply containing exactly the confirmation
  token to the CURRENT, ACKed preview, through the unchanged ``assign_task`` service path with its live checks and
  idempotency. The ONLY exceptions are the automatic cases, each re-checked at the writer (``td.auto_commit_ok``): a
  clear single directive whose owner and deadline resolve in its own event (a normalized local deadline counts), and the
  leader's single clear answer to the one missing slot of such a flow. Backend-computed 上午／下午 values, ambiguity,
  corrections and old drafts keep the check mark;
* every fast path (automatic, legacy direct, deictic) additionally requires the independent whole-message verdict
  ``raw_verdict`` to be 'clear': the model frame can only restrict, never authorize;
* follow-ups can only name a draft that was SHOWN to the model (root + version pinned in the task context snapshot);
  a changed, unshown or ambiguous reference changes nothing. A deterministic flow that a follow-up completes is
  converted into a confirmation preview with its verified fields kept.

Negation, questions, reports, quotations and hypotheticals never open a draft and never reach a legacy write.
A member's grounded suggestion becomes a proposal only (never a draft or a task); a DM never reaches this module.
"""
import asyncio
import logging
import re
from zoneinfo import ZoneInfo

from team_storage import focus_policy as fp, task_directive as td
from team_storage.common import StorageError
from team_storage.task_intent import UPDATE_MARK, Span, hard_reject, is_deictic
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


MENTION_ID = re.compile(r'<@!?(\d+)>')
PERIOD = re.compile(r'凌晨|清晨|早上|早晨|早|上午|中午|午後|下午|傍晚|晚上|晚|夜|午夜|半夜|[AaPp]\.?[Mm]')
CLOCK = re.compile(r'(?<![\d:])(\d{1,2}|[一二兩三四五六七八九十]{1,3})\s*(?:點|时|時|:\d{2})')
NUMERALS = {'零': 0, '一': 1, '二': 2, '兩': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}


def _hour(text):
    if text.isdigit():
        return int(text)
    if text[0] == '十':
        return 10 + (NUMERALS.get(text[1:2], 0) if len(text) > 1 else 0)
    return NUMERALS.get(text[0], -1) * (10 if len(text) > 1 and text[1] == '十' else 1) + (
        NUMERALS.get(text[2:3], 0) if len(text) > 2 else 0)


PERIOD_ONLY = re.compile(r'(?:凌晨|清晨|早上|早晨|上午|中午|下午|傍晚|晚上|半夜)(?:吧|啊|喔|啦)?')


def _with_period(original, period):
    """Insert the period word before the first clock hour of the ORIGINAL wording (the date part is kept)."""
    match = CLOCK.search(original)
    word = re.sub(r'(?:吧|啊|喔|啦)$', '', period.strip())
    return original[:match.start()] + word + original[match.start():] if match else None


def _period_preview(flow, waiting, period):
    """'YYYY-MM-DD HH:MM' for 上午／下午 + the ORIGINAL wording, computed in the context of the ORIGINAL message: its own
    event time and the confirmed zone/version valid then (so a reply after midnight never shifts 明天). The pure P15
    resolver does the arithmetic; the value is only a HINT that the normal hint resolver pins at this event and the leader
    still confirms with the check mark. Anything unprovable (settings changed since, unresolvable) returns None."""
    from team_storage.task_resolution import SettingsProof, event_instant, parse_instant, read_settings_proof
    from .task_resolution import ConfirmedTimezone, resolve_deadline
    text, original_event = waiting
    combined = _with_period(text, period)
    if combined is None:
        return None
    at = event_instant(original_event)
    with flow.store.connection() as c:
        proof = read_settings_proof(c, flow.store, flow.scope.team_id, at, now=parse_instant(flow.store.now()))
    if not isinstance(proof, SettingsProof):
        return None
    resolved = resolve_deadline(combined, settings=ConfirmedTimezone(flow.scope.guild_id, proof.timezone, proof.version), now=at)
    shown = re.search(r'(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})', str(resolved.local_due_at or ''))
    return f'{shown.group(1)} {shown.group(2)}' if (resolved.status == 'resolved' and shown) else None


def ambiguous_clock(text):
    """True when a 12-hour clock time (1-12 點 / h:mm) carries NO day-period marker: it is never read as AM or PM here, so
    a bare 三點 is asked about (24-hour forms such as 15:00 / 15點 / 00:30 and any 早上／下午… marker are unambiguous)."""
    if PERIOD.search(text):
        return False
    for m in CLOCK.finditer(text):
        token = m.group(1)
        if len(token) == 2 and token.isdigit() and token.startswith('0'):
            continue                                       # 03:30 / 09點: an explicit 24-hour style
        if 1 <= _hour(token) <= 12:
            return True
    return False


DAY = re.compile(r'今天|明天|後天|大後天|今晚|明晚|[本下上]?(?:週|周|星期|禮拜)[一二三四五六日天]|下[週周]|\d{1,2}月\d{1,2}[日號]|'
                 r'\d{4}-\d{1,2}-\d{1,2}|\d{1,2}/\d{1,2}(?![\d:])|月底|年底')
READ_VERBS = re.compile(r'總結|摘要|查詢|查一下|查看|搜尋|列出|統計|解釋|說明|回顧|翻譯|幫我找|找出|整理(?![好完])')
LEADING_READ = re.compile(r'(?:請|麻煩|可以)?\s*(?:幫我|幫忙)?\s*(?:總結|摘要|整理(?![好完])|查詢|查一下|查看|搜尋|列出|統計|解釋|說明|回顧|翻譯|找出)')


def raw_verdict(flow, deadline, title=None, owner=None):
    """Independent, conservative judgement of the WHOLE stored message (never of the model's frame, never a required
    sentence pattern, any word order): 'reject' (question / negation / condition / quote / attribution / code / read-only
    request: nothing is drafted or written), 'update' (re-assignment wording), 'uncertain' (several time expressions or a
    second member: nothing is drafted), 'review' (a read verb somewhere or a structural doubt: preview only, never a
    write) or 'clear'. Applied to EVERY fast path (direct, legacy, deictic, automatic).

    Read verbs are judged on the part of the message that is NOT the grounded work title: a verb INSIDE a title that is
    handed to a person (disjoint title/owner/deadline spans, an actor and a time both present) is the work itself
    ("整理會議記錄交給小華，明天晚上6點前完成"), while the same verb outside the title is a request aimed at the bot
    ("請總結小華明天晚上6點的會議記錄"). A title that overlaps the owner or the time cannot be separated: that is a
    'review' whenever a read verb appears anywhere."""
    body = re.sub(r'<@!?' + re.escape(flow.bot) + '>', '', flow.raw).strip()
    if hard_reject(body):
        return 'reject'
    separable = (title is not None and owner is not None and deadline is not None and _disjoint(title, owner)
                 and _disjoint(title, deadline) and _disjoint(owner, deadline))
    outside = flow.raw[:title.start] + ' ' * (title.end - title.start) + flow.raw[title.end:] if separable else flow.raw
    outside = re.sub(r'<@!?' + re.escape(flow.bot) + '>', '', outside).strip()
    if LEADING_READ.match(outside):
        return 'reject'
    if title is not None and not separable and (LEADING_READ.match(body) or READ_VERBS.search(body)):
        return 'review'
    if UPDATE_MARK.search(body):
        return 'update'
    marks = [m for pattern in (DAY, CLOCK) for m in pattern.finditer(flow.raw)]
    days, clocks = {m.group(0) for m in DAY.finditer(flow.raw)}, list(CLOCK.finditer(flow.raw))
    stray = deadline is not None and any(not (deadline.start <= m.start() and m.end() <= deadline.end) for m in marks)
    if len(days) > 1 or len(clocks) > 1 or stray:
        return 'uncertain'                  # a second time expression: two work items or an unprovable deadline
    if READ_VERBS.search(outside) or re.search(r'[?？]', body):
        return 'review'
    return 'clear'


def _structurally_single(flow, owner):
    """Structure only (no wording): a question mark, a quoted line or a second non-bot member mention can never be a
    clear single automatic directive. The model frame can only restrict; it never authorizes."""
    raw = re.sub(r'<@!?' + re.escape(flow.bot) + '>', '', flow.raw)
    if re.search(r'[?？]|^\s*>', raw, re.M):
        return False
    others = {m for m in MENTION_ID.findall(raw)} - {flow.bot}
    owner_ids = set(MENTION_ID.findall(owner.text))
    return len(others) <= 1 and (not others or others == owner_ids)


def _hint(frame, deadline):
    value = frame.get('deadline_local')
    return value if (deadline is not None and isinstance(value, str) and td.HINT_FORMAT.fullmatch(value)) else None


def _hint_malformed(frame):
    """A SUPPLIED but unusable normalized deadline (anything non-null that is not exactly 'YYYY-MM-DD HH:MM': ISO 'T',
    empty, wrong type). Absent/null is the old compatible case; malformed is NOT absent: the deadline is asked and neither
    the wording, the legacy parser nor any automatic write is used instead."""
    value = frame.get('deadline_local')
    return value is not None and not (isinstance(value, str) and td.HINT_FORMAT.fullmatch(value))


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
            target, guard, refusal = await _address(flow, frame, candidate, shown, pending)
            if refusal is not None:
                return refusal
            if not any(p['root'] == target['root'] and p['version'] == target['version'] for p in pending):
                return flow.say('sem_stale')           # the draft changed since it was shown to the model
            return await _followup(flow, target, frame, candidate, guard)
        return await _new_root(flow, frame, candidate, meta)
    except StorageError as exc:
        if str(exc.error_code) in ('VERSION_CONFLICT', 'INVALID_EVIDENCE') and target is not None:
            intact = await asyncio.to_thread(td.root_intact, flow.store, flow.scope, target['root'])
            return flow.say('sem_stale' if intact else 'sem_edited')
        raise


async def _address(flow, frame, candidate, shown, pending):
    """(shown draft, writer guard, refusal): which ONE draft may this follow-up continue? The model's ``relates_to`` is
    only a hint over the refs it was SHOWN; the backend decides with the shared focus policy (verbatim title evidence,
    unique live target, pause barrier, edited/unshown/hidden targets) and refuses instead of guessing."""
    by_ref = {s['ref']: s for s in shown}
    named = by_ref.get(frame.get('relates_to'))
    if frame.get('relates_to') is not None and named is None:
        return None, None, flow.say('sem_pick')                # unknown / unshown reference
    # Grounded wording only: a model string that is not verbatim in the message is ignored; ``title`` is the nullable
    # reference to a draft the user explicitly named (null for a bare slot answer).
    spans = [_grounded(flow, v) for v in (candidate.owner_reference, candidate.deadline_text)]
    named_title = _grounded(flow, candidate.title)
    evidence = fp.Evidence(flow.raw, flow.bot, tuple(s.text for s in spans if s is not None),
                           named_title.text if named_title is not None else None, frame.get('followup') != 'cancel')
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


async def _followup(flow, target, frame, candidate, guard=None):
    action = frame.get('followup')
    inv, reply = flow.inv(), flow.reply
    if action == 'cancel':
        text = re.sub(r'<@!?' + re.escape(flow.bot) + '>', '', flow.raw).strip()
        if not (frame.get('confidence') == 'clear' and frame.get('stance') in ('directive', 'suggestion', 'negation', 'other')
                and not re.search(r'[?？嗎]', text) and (reply or len(text) <= 30) and flow.same_message):
            return flow.say('uncertain')           # a cancel needs a clear, short or explicitly replied message: never unrelated text
        await asyncio.to_thread(td.cancel_semantic, flow.store, inv, target['root'], target['version'],
                                evidence_id=flow.ref.id, reply_to_message_id=reply, guard=guard)
        return flow.say('cancelled')
    owner, deadline = _grounded(flow, candidate.owner_reference), _grounded(flow, candidate.deadline_text)
    if owner is not None and not _disjoint(owner, deadline):
        deadline = None
    if _hint_malformed(frame):
        deadline = None            # a supplied-but-malformed normalized value is never replaced by the wording
    # 上午／下午 alone answers a deadline that was waiting for it: the ORIGINAL date/hour is kept, the period is inserted, the
    # sealed P15 resolver computes the value and it is shown as a hint-backed preview (never silently written).
    period_hint = None
    if deadline is not None and PERIOD_ONLY.fullmatch(deadline.text.strip()):
        waiting = await asyncio.to_thread(td.pending_deadline_text, flow.store, flow.scope, target['root'])
        period_hint = await asyncio.to_thread(_period_preview, flow, waiting, deadline.text) if waiting else None
        if period_hint is None:
            deadline = None        # nothing provable (no pending wording, settings changed, unresolvable): ask again
    elif deadline is not None and ambiguous_clock(deadline.text):
        deadline = None        # still bare: not recorded, the field stays missing and is asked again
    answers = []
    if owner is not None:
        answers.append({'field': 'owner', 'span': (owner.start, owner.end), 'text': owner.text, 'hint': None})
    if deadline is not None:
        # The frame's normalized local deadline is primary (``norm``); the backend-computed 上午／下午 value is not.
        norm = None if period_hint else _hint(frame, deadline)
        answers.append({'field': 'deadline', 'span': (deadline.start, deadline.end), 'text': deadline.text,
                        'hint': period_hint or norm, 'norm': norm is not None})
    if not answers:
        return flow.say('sem_no_field')
    # A clear single answer (its own normalized local value counts; the backend-computed 上午／下午 value does not) may complete
    # an automatic flow in this very event (the writer re-checks everything in td.auto_commit_ok); a period-only, ambiguous,
    # malformed or corrected answer keeps the check mark / is asked.
    body = re.sub(r'<@!?' + re.escape(flow.bot) + '>', '', flow.raw).strip()
    # Only a CLEAR 'answer' that fills a missing field may commit; the frame can only restrict. Asking, negating, quoting,
    # reporting, hypothesising, uncertainty or a read/review message never writes, whatever else the frame says.
    clear = (frame.get('followup') == 'answer' and frame.get('confidence') == 'clear'
             and frame.get('stance') in ('directive', 'suggestion', 'other') and candidate.intent in ('clarify', 'assign', 'propose')
             and flow.same_message and period_hint is None and len(answers) == 1
             and not hard_reject(body) and not UPDATE_MARK.search(body) and raw_verdict(flow, deadline) == 'clear')
    common = dict(evidence_id=flow.ref.id, resolve=flow.resolve, snapshot=flow.base.provenance.snapshot,
                  authorize=flow.base.authorize_sources, bot_user_id=flow.bot, reply_to_message_id=reply, guard=guard)
    out = None
    if clear:
        out = await td.answer_semantic_with_checks(flow.store, inv, target['root'], target['version'],
                                                   answers=[{**a, 'hint': a['hint'] if a.get('norm') else None} for a in answers],
                                                   **common)
        if out['state'] == 'needs_clarification':
            out, clear = None, False                    # only a hint could resolve it: preview + check mark, never automatic
    if out is None:
        out = await td.answer_semantic_with_checks(flow.store, inv, target['root'], target['version'], answers=answers, **common)
    if out['state'] == 'needs_clarification':
        from .task_nl_runtime import FIELD_NAME
        bad = out.get('field')
        return flow.say('field_unresolved', *FIELD_NAME[bad]) if bad in FIELD_NAME else flow.say('sem_no_field')
    if clear and out.get('auto') and out.get('auto_reply_ok') and not out['missing']:
        return await flow.offer_assign(out['root'], out['version'])    # explicit Reply to the ACKed question, <=10 min (storage-verified)
    return await flow.ask(out)                                          # otherwise: preview + the check mark, never a silent write


async def _resolvable(flow, legacy):
    """The proven deterministic match is usable as-is: owner unique, deadline resolvable and in the future."""
    try:
        owner = await flow.resolve(legacy.owner.text, '', td.SLOTS['owner'])
        due = await flow.resolve('', legacy.deadline.text, td.SLOTS['deadline'])
        return getattr(owner, 'owner_user_id', None) is not None and getattr(due, 'due_at', None) is not None
    except Exception:
        return False


async def _member_proposal(flow, stance, candidate):
    """A member's grounded, independently safe suggestion becomes a PROPOSAL (never a task, never a draft): every stored
    field is a unique verbatim span of the original message, resolved by the sealed P15 resolver; anything else keeps
    the existing member behaviour (None). No sentence pattern is required."""
    if stance not in ('directive', 'suggestion') or candidate.intent not in ('assign', 'propose') or not flow.same_message:
        return None
    title, owner, deadline = (_grounded(flow, candidate.title), _grounded(flow, candidate.owner_reference),
                              _grounded(flow, candidate.deadline_text))
    if title is None or is_deictic(title.text) or raw_verdict(flow, deadline, title, owner) not in ('clear', 'review'):
        return None
    if flow.frame is not None and _hint_malformed(flow.frame):
        deadline = None            # malformed normalized deadline: never read from the wording
    if not (candidate.owner_reference or candidate.deadline_text):
        return None            # a model title alone is never evidence of a proposal either (same rule as the leader path)
    if not _disjoint(owner, title):
        owner = None
    if not _disjoint(deadline, title) or not _disjoint(owner, deadline) or (deadline is not None and ambiguous_clock(deadline.text)):
        deadline = None
    return await flow.offer_proposal(title.text, owner.text if owner else '', deadline.text if deadline else '')


async def _new_root(flow, frame, candidate, meta):
    stance, confident = frame.get('stance'), frame.get('confidence') == 'clear'
    if candidate.intent not in TASK_INTENTS or stance not in ('directive', 'suggestion', 'negation'):
        return None                                   # question / report / quotation / hypothetical / other
    if not await flow.leader():
        return await _member_proposal(flow, stance, candidate)
    if stance == 'negation':
        return flow.say('sem_negated')                # a refusal of a task is acknowledged; nothing is written
    if candidate.intent == 'update':
        return flow.say('update') if stance == 'directive' else None
    if candidate.intent not in ('assign', 'propose'):
        return None
    title = _grounded(flow, candidate.title)
    owner, deadline = _grounded(flow, candidate.owner_reference), _grounded(flow, candidate.deadline_text)
    # The model's frame can only RESTRICT. The whole stored message is judged independently for EVERY fast path.
    verdict = raw_verdict(flow, deadline, title, owner)
    if verdict == 'reject':
        return None                                   # negation / question / quote / condition / read-only request
    if verdict == 'update':
        return flow.say('update')
    if verdict == 'uncertain':
        return flow.say('uncertain')
    directive = stance == 'directive' and confident and frame.get('single_action') is True and flow.same_message
    legacy = analyze(flow.raw, candidate, bot_user_id=flow.bot)
    if title is not None and is_deictic(title.text):
        # A leader pointing at a proposal ("這個提案"): never a draft titled by the pointer. The trusted
        # deterministic path binds the replied/unique proposal itself; otherwise nothing happens here.
        return LEGACY if (legacy.action == 'direct' and directive and verdict == 'clear' and not _hint_malformed(frame)) else None
    if title is None:
        return flow.say('need_title') if (stance == 'directive' and confident) else None
    if not (candidate.owner_reference or candidate.deadline_text):
        return None            # a model title alone is never evidence of a task: ordinary answer, nothing drafted
    if not _disjoint(owner, title):
        owner = None
    if not _disjoint(deadline, title) or not _disjoint(owner, deadline):
        deadline = None
    pending = None
    if deadline is not None and ambiguous_clock(deadline.text):
        pending, deadline = deadline, None   # a bare 3點 is ASKED (上午／下午), never inferred, the model's hint is not consulted
    if _hint_malformed(frame):
        deadline = None                      # supplied but malformed: asked, never replaced by the wording / legacy / auto
    # The model's normalized local deadline (only with a uniquely grounded deadline span; a bare 3點 never reaches it) is the
    # deadline's PRIMARY input: the legacy wording parser is then not consulted at all. Null keeps every legacy path.
    hint = _hint(frame, deadline)
    if (hint is None and legacy.action == 'direct' and directive and verdict == 'clear' and owner is not None and deadline is not None
            and legacy.owner is not None and legacy.deadline is not None
            and (legacy.owner.text, legacy.deadline.text) == (owner.text, deadline.text) and await _resolvable(flow, legacy)):
        return LEGACY                                 # proven AND resolvable AND independently safe: trusted direct path
    # Automatic creation, no relation/template pattern anywhere: ONE clear leader directive, every field a unique verbatim
    # span, owner resolved and the deadline resolved by the sealed P15 resolver (from the normalized local value when one is
    # supplied, else the wording), structurally a single action. A clear directive that still lacks (or has an ambiguous or
    # malformed) slot is opened as ``auto`` too: one single unambiguous answer to that slot completes it, the writer
    # re-checking everything (td.auto_commit_ok).
    auto = (directive and verdict == 'clear' and candidate.intent == 'assign' and owner is not None
            and not frame.get('deadline_deferred') and _structurally_single(flow, owner))
    args = dict(evidence_id=flow.ref.id, bot_user_id=flow.bot, channel_id=flow.channel, title=title, owner=owner,
                deadline=deadline, deferred=bool(frame.get('deadline_deferred')), candidate_meta=meta, resolve=flow.resolve,
                snapshot=flow.base.provenance.snapshot, authorize=flow.base.authorize_sources,
                pending_deadline=None if pending is None else (pending.start, pending.end),
                new_task=bool(candidate.new_task))        # a REQUEST only: the storage layer needs the relation-pattern proof
    out, used_auto = None, False
    if auto:
        try:
            out = await td.open_semantic_with_checks(flow.store, flow.inv(), hint=hint, review=False, auto=True, **args)
            used_auto = True
        except StorageError as exc:
            if str(exc.error_code) != 'INVALID_ARGUMENT':
                raise                                 # permission/stale/etc. keep their typed refusal
    if out is None:                                   # wording not resolvable without a hint (or not auto): an ordinary draft
        out = await td.open_semantic_with_checks(flow.store, flow.inv(), hint=hint,
                                                 review=not (stance == 'directive' and confident and verdict == 'clear'), **args)
    state = out['state']
    if state == 'open' and used_auto and not out['missing'] and out.get('review') is not True:
        return await flow.offer_assign(out['root'], out['version'])     # same writer, same checks as every direct creation
    if state == 'open':
        return await flow.ask(out)
    if state == 'completed':
        task = await asyncio.to_thread(td.find_replay, flow.store, flow.inv(), out['root'])
        return flow.saved(task) if task is not None else flow.say('refused')
    if state == 'existing_task':
        return flow.say('existing')
    if state == 'needs_title':
        return flow.say('need_title')
    if state == 'non_task':
        return None
    logging.warning('[tasks] semantic draft not opened (%s)', state)
    return flow.say('uncertain')
