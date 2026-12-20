"""P0-B channel flow: ONE message -> several tasks / proposals (the model's native ``create_tasks_batch`` call).

Who decides what. The MODEL splits the message and binds every field (title, owner, deadline, stance) to its own job. The backend reads
no wording: it only checks structure, identity and authority:

* every job's ``title`` must occur EXACTLY ONCE verbatim in the stored original and may not overlap another job's title: that fragment is
  the job's source anchor, and its offsets (``task_batch.slot_of``) are the job's stable slot. A job without a safe anchor (ungrounded, or
  sharing / overlapping another's) is REPORTED and written as nothing (never guessed, never dropped silently, never a first-item guess);
* a job the model itself marked ``stance=other`` (a denial, negation, question, quotation, hypothetical) is REPORTED as not written and
  never enters the manifest: only a directive or a suggestion can become a task / proposal, exactly like the single tools;
* owner / deadline are bound per job through the sealed P15 resolver (one resolver slot per job), exactly like a single proposal. A
  deadline phrase may repeat verbatim (the model's own ``deadline_local`` carries its value; the backend compares no date);
* a job becomes a formal task only as the CURRENT leader's clear directive with an explicit, resolved, present owner and a resolved future
  deadline, through the shared assignment writer (``task_origin.commit_assignment``); everything else (members, volunteers, suggestions,
  incomplete jobs) is its OWN review proposal through the shared proposal writer (``task_proposals.commit_proposal``), never a task;
* all jobs of the message commit in ONE transaction (``task_batch.commit_group``) after the origin's manifest is frozen: a later, different
  split of the same message, a single task / proposal made from it, or an edited original is refused and never duplicates or replaces;
* three phases are told apart: BEFORE the commit (a refusal there is a certain "nothing written"), the commit itself (it may have committed
  whenever it did not end in a typed rollback: the binder's ``proposal_inflight`` / ``proposal_committed`` carry that through a timeout or a
  failed reply) and AFTER it (a failed read-back never says "nothing was created");
* the reply is built from the STORED rows (actual titles, owners, deadlines, states), so a redelivery (answered from the same rows before
  any model call, see ``replay``) and the fresh reply read the same. It is sealed to the origin's manifest (``task_batch.bind_receipt``):
  a Discord Reply to it resolves to NO single object. Nothing outside the scope's one source is ever shown.
"""
import asyncio
import logging
from types import SimpleNamespace

from team_storage import task_assignment as ta, task_batch, task_directive as td, task_proposals as tp
from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError, settle
from team_storage.task_intent import Span
from team_storage.task_resolution import parse_instant
from team_storage.time_display import clock_for
from . import task_semantic as ts
from .meeting_summary_render import MISSING_LABELS, inert

BATCH_SLOT_BASE = 300          # resolver slot of a job = this + its position (disjoint from the single proposal slot 0 and P61's 100+)
TEXT = {
    'none': '這則訊息沒有建立任何任務或提案。',
    'changed': '這則訊息先前已經依固定的拆分處理過（或已有單一任務／提案），這次的拆分不同，所以沒有新增、取代或變更任何東西。要再新增請另外發新訊息。',
    'refused': '這次沒有建立任何任務或提案：必要的權限、成員或來源確認沒有通過（可能已變動或暫時無法確認），請稍後再試。',
    'unconfirmed': '這則訊息的處理結果目前無法完整讀回：可能已經建立了部分或全部的任務／提案，我沒有重送。請先查看待確認提案或任務清單，不要立刻重複交辦。',
    'header': '這則訊息已拆成 %d 項，結果如下：',
    'skipped': '沒有處理的項目（沒有建立任何東西）：',
}
STATE_TEXT = {'created': '已建立正式任務', 'existing_task': '先前已建立任務', 'proposal': '已建立待確認提案', 'existing_proposal': '先前已建立提案',
              'conflict': '與先前內容不同，沒有變更', 'unprocessed': '沒有處理'}
SKIP_TEXT = {'anchor': '找不到唯一對應的原文片段，請分開說明', 'overlap': '與其他項目的原文片段重複或重疊，請分開說明',
             'other': '判讀為否定、詢問、引述或其他不是要建立的工作'}


def _first_free(flow, text, avoid=None):
    """The first verbatim occurrence of ``text`` in the original that touches neither the bot mention nor ``avoid`` (a span), else None."""
    if not isinstance(text, str) or not text.strip():
        return None
    value, marks = text.strip(), ts._bot_marks(flow)
    at = flow.raw.find(value)
    while at >= 0:
        end = at + len(value)
        span = Span(at, end, value)
        if not any(at < stop and start < end for start, stop in marks) and ts._disjoint(span, avoid):
            return span
        at = flow.raw.find(value, at + 1)
    return None


def _owner_span(flow, text, avoid):
    """A name must be grounded exactly once; an explicit ``<@id>`` mention is an identity token, so ANY occurrence of that exact token is
    the same evidence (two jobs of one person name the same mention twice)."""
    span = ts._grounded(flow, text)
    if span is not None and ts._disjoint(span, avoid):
        return span
    return _first_free(flow, text, avoid) if isinstance(text, str) and ts.MENTION_ID.fullmatch(text.strip()) else None


def _deadline_span(flow, text, avoid):
    """The deadline phrase: unique, or (repeated verbatim, e.g. the same date written for each job) the first free occurrence. Only the
    EXACT text is compared; its value is the model's ``deadline_local``, validated by the resolver."""
    span = ts._grounded(flow, text)
    if span is not None and ts._disjoint(span, avoid):
        return span
    return _first_free(flow, text, avoid)


def _label(title):
    return '「%s」' % (inert(title or '', 80) or '（無標題）')


def _who(owner):
    return '<@%s>' % owner if isinstance(owner, str) and owner.isascii() and owner.isdecimal() else '未定'


def skip_lines(skipped):
    if not skipped:
        return []
    return [TEXT['skipped'], *('- 第 %d 項 %s：%s' % (n + 1, _label(title) if title else '', SKIP_TEXT[why]) for n, title, why in skipped)]


def render(clock, slots, kids, outcomes, skipped):
    """The reply from the STORED children (actual rows), the per-item outcome of THIS call (if any) and the jobs that wrote nothing."""
    lines = [TEXT['header'] % len(slots)]
    for n, slot in enumerate(slots, 1):
        row, out = kids.get(slot), (outcomes or {}).get(slot) or {}
        state = out.get('state') or ('existing_task' if row and row['kind'] == 'task' else 'existing_proposal' if row else 'unprocessed')
        if row is None:
            lines.append('%d. %s' % (n, STATE_TEXT.get(state, STATE_TEXT['unprocessed'])))
            continue
        when = clock.format(row['due'], missing='未定') if row.get('due') else '未定'
        extra = ''
        if row['kind'] == 'proposal':
            missing = '、'.join(MISSING_LABELS.get(m, m) for m in row.get('missing') or () if m in MISSING_LABELS)
            extra = '（仍缺：%s）' % missing if missing else '（資料齊全，待組長確認）'
        elif row.get('paused'):
            extra = '（暫停，等組長決定）'
        lines.append('%d. %s：%s，主責 %s，期限 %s%s' % (n, _label(row['title']), STATE_TEXT.get(state, STATE_TEXT['unprocessed']),
                                                      _who(row['owner']), when, extra))
    return '\n'.join(lines + skip_lines(skipped))


def _say(flow, text, *, wrote=False, base=None):
    flow.rt.status_text = text
    flow.rt.outcome = {'kind': 'task', 'batch': True} if wrote else {'kind': 'fixed', 'key': 'batch'}
    if base is not None:
        flow.rt.batch_base = base                 # the reply that carries this receipt is sealed to the manifest after prepare_reply
    return flow.rt


def origin_base(scope):
    return tp.command_key(scope.team_id, scope.source_ids[0], scope.event_key.split(':', 1)[1])


async def _prepare(flow, leader):
    """Everything BEFORE the commit (nothing is written here). -> (prepared jobs, skipped list); raises on a doubt."""
    from .task_nl_runtime import DB_ONLY_REASONS
    scope, args = flow.scope, flow.batch
    entries = []
    for n, item in enumerate(args.items):
        entry = {'n': n, 'it': item, 'title': None, 'skip': None}
        if item.stance == 'other':
            entry['skip'] = 'other'                    # the model's own judgement: no task / proposal, exactly like the single tools
        else:
            entry['title'] = ts._grounded(flow, item.title)
            if entry['title'] is None:
                entry['skip'] = 'anchor'
        entries.append(entry)
    anchored = [e for e in entries if e['title'] is not None]
    for e in anchored:                                 # distinct, non-overlapping anchors only: an affected pair is clarified, not guessed
        if any(o is not e and o['title'].start < e['title'].end and e['title'].start < o['title'].end for o in anchored):
            e['skip'] = 'overlap'
    good = sorted((e for e in entries if e['skip'] is None), key=lambda e: e['title'].start)
    skipped = [(e['n'], e['title'].text if e['title'] is not None and e['skip'] == 'overlap' else None, e['skip'])
               for e in entries if e['skip'] is not None]
    prepared = []
    for k, e in enumerate(good):
        item, title, slot_no = e['it'], e['title'], BATCH_SLOT_BASE + k
        owner = _owner_span(flow, item.owner_reference, title)
        deadline = _deadline_span(flow, item.deadline_text, title)
        if owner is not None and deadline is not None and not ts._disjoint(owner, deadline):
            deadline = None
        hint = ts._hint({'deadline_local': item.deadline_local}, deadline)
        owner_text, state = ts._owner_choice(flow, owner, SimpleNamespace(owner_ref=item.owner_ref, owner_reference=item.owner_reference))
        if state in ts.REFUSED_OWNER:
            owner_text, state = '', 'none'             # an unredeemable ref / a conflicting mention: no guessed owner, a review proposal
        owner_id = due = binding = None
        if owner_text or hint:
            view = await flow.resolve(owner_text, hint or '', slot_no)
            if getattr(view, 'resolution_id', None) is None:
                if getattr(view, 'reason_code', None) not in DB_ONLY_REASONS:
                    raise StorageError('PERMISSION_UNVERIFIED')              # never a write on a permission / transient refusal
            else:
                owner_id = view.owner_user_id if owner_text else None
                due = view.due_at if hint else None
                binding = tp.ProposalResolution(slot_no, flow.origin, owner_text, hint or '')
        direct = bool(leader and item.stance == 'directive' and item.confidence == 'clear' and not item.deadline_deferred
                      and state in ('span', 'both') and owner_id and due and parse_instant(due) > parse_instant(flow.store.now()))
        prepared.append({'slot': task_batch.slot_of(title.start, title.end), 'title': title.text, 'owner': owner_id, 'due': due,
                         'binding': binding, 'direct': direct, 'access': 'unknown'})
    sources = tuple(sorted(set(flow.base.provenance.snapshot().source_ids) | set(scope.source_ids)))
    actor = str(scope.actor_id)
    for p in (p for p in prepared if p['direct']):     # the owner's own live ACL + a fresh human-member read, outside any transaction
        access, presence = await settle(ta.check_owner_access(flow.owner_checker, p['owner'], sources),
                                        ta.check_presence(flow.fetch_member, sorted({p['owner'], actor})))
        for got in (access, presence):
            if isinstance(got, Exception):
                raise got
        if not {p['owner'], actor} <= set(presence.present):
            p['direct'] = False                        # not provably a present human member: a review proposal instead
        elif access.owner_user_id == p['owner'] and set(sources) <= set(access.source_ids):
            p['access'] = access.decision
    grant = await flow.base.authorize_sources(sources)                      # the requester's final fresh grant, after every other read
    if type(grant) is not SourceAccessResult:
        raise StorageError('PERMISSION_UNVERIFIED')
    grant.require(sources)
    return prepared, skipped


async def run(flow):
    """-> the flow's runtime with the final reply text (or a fixed refusal). Nothing is written before every job is verified."""
    if flow.bound is not None:
        return flow.say('reply_scope')                 # a Reply bound to ONE proposal preview never splits into other jobs
    scope = flow.scope
    if scope is None or len(scope.source_ids) != 1 or not flow.same_message or not str(scope.event_key).startswith('message:'):
        return flow.say('sem_changed' if not flow.same_message else 'refused')
    binder = getattr(flow.base, 'task_binder', None)
    base = origin_base(scope)
    # ---- before the commit: a refusal here is a CERTAIN "nothing written"
    try:
        if flow.reply and await asyncio.to_thread(td.semantic_pending, flow.store, scope, channel_id=flow.channel,
                                                  reply_to_message_id=flow.reply):
            return flow.say('sem_pick')                # a Reply to a pending draft / question is its follow-up, never a new batch
        prepared, skipped = await _prepare(flow, await flow.leader())
        if not prepared:
            return _say(flow, '\n'.join([TEXT['none'], *skip_lines(skipped)]))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logging.warning('[tasks] batch refused (%s)', getattr(exc, 'error_code', type(exc).__name__))
        return _say(flow, TEXT['refused'])
    # ---- the commit: from here on it MAY have written unless it ended in a typed rollback
    if binder is not None:
        binder.proposal_inflight = True                # survives a timeout / cancellation: the reply path then never says "nothing happened"
    try:
        snap = flow.base.provenance.snapshot()
        outcomes = await asyncio.to_thread(task_batch.commit_group, flow.store, scope, snap, evidence_id=flow.ref.id, items=prepared)
    except asyncio.CancelledError:
        raise
    except StorageError as exc:                        # typed: the transaction rolled back, nothing persists
        if binder is not None:
            binder.proposal_inflight = False
        if str(exc.error_code) == 'VERSION_CONFLICT':
            return _say(flow, TEXT['changed'])
        logging.warning('[tasks] batch refused (%s)', exc.error_code)
        return _say(flow, TEXT['refused'])
    except Exception as exc:                           # untyped: it may or may not have committed
        logging.warning('[tasks] batch commit unconfirmed (%s)', type(exc).__name__)
        return _say(flow, TEXT['unconfirmed'], wrote=True, base=base)
    if binder is not None:
        binder.proposal_inflight, binder.proposal_committed = False, True
    # ---- after the commit: a failed read-back is never reported as "nothing was created"
    try:
        manifest, kids = await asyncio.to_thread(task_batch.recorded, flow.store, scope, base)
        clock = await asyncio.to_thread(clock_for, flow.store, scope)
        text = render(clock, manifest['slots'], kids, outcomes, skipped)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logging.warning('[tasks] batch read-back failed (%s)', type(exc).__name__)
        return _say(flow, TEXT['unconfirmed'], wrote=True, base=base)
    wrote = any(o.get('state') in ('created', 'proposal') for o in outcomes.values())
    return _say(flow, text, wrote=wrote, base=base)


async def replay(store, scope, authorize):
    """The reply of an origin message whose batch is COMPLETE (every frozen slot has its row), DB only, BEFORE any model call and only
    after a fresh live grant; None when the message was never split, is not this actor's, or is incomplete (the model may then complete
    the missing children under the same frozen slots). A broken seal / denied grant RAISES ``PERMISSION_UNVERIFIED``."""
    event = str(scope.event_key)
    if not event.startswith('message:') or len(scope.source_ids) != 1:
        return None
    try:
        manifest, kids = await asyncio.to_thread(task_batch.recorded, store, scope, origin_base(scope))
    except asyncio.CancelledError:
        raise
    except Exception:
        raise StorageError('PERMISSION_UNVERIFIED') from None
    if manifest is None or manifest['actor_id'] != str(scope.actor_id) or len(kids) != len(manifest['slots']):
        return None
    try:
        sources = tuple(scope.source_ids)
        grant = await authorize(sources)
        if type(grant) is not SourceAccessResult:
            raise StorageError('PERMISSION_UNVERIFIED')
        grant.require(sources)
        clock = await asyncio.to_thread(clock_for, store, scope)
    except asyncio.CancelledError:
        raise
    except Exception:
        raise StorageError('PERMISSION_UNVERIFIED') from None
    return render(clock, manifest['slots'], kids, None, ())
