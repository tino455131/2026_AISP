"""P61: native, LLM-driven proposal listing and management for ONE public channel source (``list_proposals`` / ``manage_proposals``).

The model supplies MEANING only: which proposal (an opaque ``wp`` ref it was shown by P60 ``state.work_items``), which of three actions
(update / approve / dismiss) and the plain values it understood (a title, an ``<@id>`` owner mention, a ``deadline_local``). The backend
supplies everything else and refuses on any doubt:

* a ref is redeemed ONLY through the request's own ``WorkPins`` (team, actor, source, version, leadership epoch, fresh live grant); an
  unknown / ambiguous / stale ref acts on nothing, never on another proposal, never creates one;
* the command is the actor's OWN captured message of this event; a new owner must be an ``<@id>`` mention of that message (not the
  model) and is resolved by the sealed P15 resolver (fresh member read); a deadline is the model's ``deadline_local`` converted by the
  same resolver in the team's confirmed zone (never parsed here); nothing here reads a word;
* roles: approve / dismiss = current leader only; update = the proposer or the current leader (the service's own rule);
* each action is its own transaction (``team_storage.proposal_actions``: the legacy update / dismiss writers and the shared task
  origin path), so a batch yields one backend-authored receipt line per action and a refused action never undoes another;
* no tool result is a claim: the reply is the receipts, built from the stored rows. No link, id or internal ref is ever shown.
"""
import asyncio
import logging
from functools import partial
from typing import Literal

from pydantic import Field, field_validator

from team_storage import proposal_actions as pa, task_assignment as ta, task_ops as ops, task_proposals as tp
from team_storage.access_policy import SourceAccessResult
from team_storage.authority import current_leader, leader_epoch
from team_storage.common import StorageError, digest
from team_storage.evidence import ProvenanceTracker
from team_storage.membership import require_member
from team_storage.time_display import clock_for
from .meeting_summary_render import MISSING_LABELS, inert
from .task_resolution_runtime import TRUSTED_INGRESS
from .task_services import _fresh_snapshot, _grant
from .tool_contract import ToolArguments

LIST_TOOL, MANAGE_TOOL = 'list_proposals', 'manage_proposals'
MAX_ACTIONS = 5
SLOT_BASE = 100               # resolver slot of an action = SLOT_BASE + the number of its (backend-minted) ref: stable per proposal
LIST_DESCRIPTION = ('使用者要看「待確認的提案」清單（會議整理產生的與直接提出的都算）時呼叫一次，參數為空物件。回覆由後端依目前有效的資料產生，'
                    '含來源、標題、主責、期限、還缺什麼、是否有未解決的問題與名單是否完整；只列出，不確認、不修改任何東西。')
MANAGE_DESCRIPTION = ('使用者要對 state.work_items.proposals 已列出的提案「修改欄位、確認（核准）或駁回」時呼叫一次，把本則訊息裡所有要處理的提案放進 actions'
                      '（最多 5 項，每個提案只能一個動作）。action＝update（只補或改 title／owner_mention／deadline_local）、approve（確認成正式任務，'
                      '可同時帶補充的欄位，不要另外呼叫 update）、dismiss（駁回，不帶欄位）。ref 只放 state 給的 wp ref；沒有要改的欄位填 null。'
                      'owner_mention 必須是使用者本則訊息裡的 <@數字> 提及；deadline_local 是團隊當地時間 YYYY-MM-DD HH:MM，由你依後端可信時間換算，'
                      '不確定就先問使用者。resolved_questions：該提案在 state 標示 unresolved／open_questions 時，只有使用者明確表示要連同確認一併結案'
                      '那些「已列在 state.work_items.questions 且 proposal 指向該提案」的問題時，才填那些問題的 wq ref（要涵蓋全部仍未解決的，後端會核對版本，缺漏或過期就不會確認）；其餘一律填 []。'
                      '駁回提案時後端會一併結案它的連結問題。只有現任組長可以 approve／dismiss；更新限提案者或組長。'
                      '名單不完整（complete=false）時，仍可處理 state 內已列出且所指唯一的提案；只有所指不唯一、ref 不在 state、reply.state=stale 時才不要呼叫，請使用者釐清或先 list_proposals。'
                      '必須是本輪第一個也是唯一的工具；結果由後端逐項回報，不得自行宣稱。')
PROPOSAL_INSTRUCTIONS = """
- list_proposals／manage_proposals（同一份工具清單內才可用）：提案的清單與處理只靠這兩個工具。使用者要看提案清單用 list_proposals；要確認、駁回或補欄位用 manage_proposals，一則訊息裡針對多個提案的不同處理（例如「A 確認、B 明天五點前完成、C 先不用」）一次放進 actions：A＝approve、B＝approve 並帶 deadline_local（不要先 update 再 approve）、C＝dismiss。
- 對 state.work_items 已列出的提案，確認、駁回、補欄位一律用 manage_proposals，不要用 assign_task、create_task_proposal 或 update_task；那些只用在全新的工作或既有任務。這個優先序也適用於回覆提案預覽或會議整理的後續訊息。
- 哪個提案由你依 state.work_items（含 reply 的選擇、提案標題、主責與期限）理解；後端只驗證 ref，並且回覆特定預覽／會議整理時只允許處理該預覽的提案／該會議的提案。不確定是哪一個就問，不要猜、不要新建一個同樣的工作。
- 組長用自己的話明確接受或決定（例如「確認，主責與期限照上面」，不必出現「結案」字樣），而且這個決定完全回答了 state.work_items.questions 裡連到該提案、仍未解決的問題，才 approve 並把那些問題的 wq 放進 resolved_questions；只回答一部分、不確定、或組長沒有拍板時先問，不要猜、不要自行補主責或期限。
- 工具結果就是最終回覆：不得自行說已確認、已建立或已駁回，也不要把 ref 寫進回答。
"""


class ProposalAction(ToolArguments):
    """ONE action on ONE proposal (every property required; nullable where it may be absent)."""
    ref: str = Field(min_length=1, max_length=16, description='the wp ref of ONE proposal from state.work_items')
    action: Literal['update', 'approve', 'dismiss']
    title: str | None = Field(description='update/approve: the corrected title, else null')
    owner_mention: str | None = Field(description='update/approve: the new owner as <@digits> taken from the user message, else null')
    deadline_local: str | None = Field(description='update/approve: team local time YYYY-MM-DD HH:MM, else null')
    resolved_questions: list[str] = Field(description='approve only: the wq refs of the shown open questions of THIS proposal that the user explicitly settles together with the approval; otherwise []')


class ManageProposalsArgs(ToolArguments):
    """Strict public arguments of ``manage_proposals``: 1..5 actions, one per proposal."""
    actions: list[ProposalAction]

    @field_validator('actions')
    @classmethod
    def _bounded(cls, value):
        if not 1 <= len(value) <= MAX_ACTIONS:
            raise ValueError('1 to 5 actions')
        return value


TEXT = {
    'unavailable': '目前無法在這裡處理提案，沒有任何變更。',
    'empty': '目前沒有你能看到的待確認提案。',
    'incomplete': '（名單不完整：只列出最近且你有權看的部分，沒列出的不代表不存在。）',
    'header': '提案處理結果（共 %d 項）：',
    'replay_note': '（以上只列出先前已處理的項目；沒有列出的項目沒有被處理，需要的話請重新說明。）',
}
REFUSE = {
    'unknown': '無法唯一確認指的是哪個提案，沒有處理，請說明是哪一項。',
    'stale': '提案已有變動或已不在待確認狀態，沒有處理，請重新列出後再指定。',
    'role': '你沒有權限做這個動作（確認與駁回只有現任組長；修改限提案者或現任組長），沒有處理。',
    'blocked': '尚有 %d 項未解決的問題，沒有確認；請先列出提案，並在確認時明確指定要一併結案的問題（需涵蓋全部未解決的）。',
    'overdue': '期限已過，沒有處理；請重新指定一個未來的期限。',
    'stale_reply': '你回覆的提案預覽已過期或已結案，不會改處理其他提案，沒有處理；請重新列出或直接說明是哪一項。',
    'scope': '這則訊息回覆的是特定的提案預覽或會議整理，這一項不在該範圍內，沒有處理；請回覆正確的訊息或重新說明。',
    'existing_task': '這項工作的原始訊息已經有對應的任務，沒有重複建立，提案維持原狀。',
    'origin_conflict': '這項工作的原始訊息已有內容不同的任務，沒有變更，請組長確認。',
    'duplicate': '同一個提案在同一則訊息只能有一個動作，沒有處理。',
    'fields': '這個動作的欄位不符（修改至少要有一項；駁回不能帶欄位；標題不能空白），沒有處理。',
    'owner': '主責必須是這則訊息裡提及的成員，沒有處理。',
    'unresolved': '無法確認主責或期限（主責須為現任成員，期限須為未來的團隊當地時間），沒有處理。',
    'unverified': '目前無法確認權限或成員身分，沒有處理，請稍後再試。',
    'slow': '時間不足，沒有處理，請稍後再試。',
    'failed': '這一項沒有成功處理，沒有變更。',
}
_REASONS = {'VERSION_CONFLICT': 'stale', 'NOT_FOUND': 'stale', 'HISTORY_CHANGED': 'stale', 'INVALID_EVIDENCE': 'stale', 'ROLE_REQUIRED': 'role',
            'PERMISSION_UNVERIFIED': 'unverified', 'ACCESS_DENIED_USER': 'unverified', 'TIMED_OUT': 'slow', 'INVALID_ARGUMENT': 'fields'}


def _who(owner):
    return '<@%s>' % owner if isinstance(owner, str) and owner.isascii() and owner.isdecimal() else '未定'


def _label(title):
    return '「%s」' % (inert(title or '', 80) or '（無標題）')


def _missing_text(missing):
    return '、'.join(MISSING_LABELS.get(m, m) for m in missing if m in MISSING_LABELS)


def receipt(clock, result):
    """One backend-authored line of a recorded result (a fresh one and a replayed one read the same)."""
    title, who = _label(result.get('title')), _who(result.get('owner'))
    when = clock.format(result['due'], missing='未定') if result.get('due') else '未定'
    action = result.get('action')
    if action == 'dismiss':
        text = f'已駁回提案{title}。'
    elif action == 'approve':
        text = f'已確認提案{title}，建立正式任務：主責 {who}，期限 {when}。'
    else:
        missing = _missing_text(result.get('missing_fields') or ())
        text = f'已更新提案{title}：主責 {who}，期限 {when}（{"仍缺：" + missing if missing else "資料齊全，待組長確認"}）。'
    return text


def refusal(reason, title=None, missing=(), count=0):
    text = REFUSE.get(reason) or REFUSE['failed']
    if reason == 'missing':
        text = '還缺：%s，沒有確認。' % (_missing_text(missing) or '必要欄位')
    elif reason == 'blocked':
        text = (REFUSE['blocked'] % count) if count else REFUSE['stale']      # a confirmation naming questions that are no longer open: stale
    return (_label(title) + '：' if title else '') + text


def render_list(data):
    """The factual list (Traditional Chinese) of the proposals the actor may see, from ``work_context.read`` facts."""
    rows = (data or {}).get('proposals') or []
    tail = [] if (data or {}).get('complete') else ['', TEXT['incomplete']]
    if not rows:
        return '\n'.join([TEXT['empty'], *tail[1:]])
    out = ['待確認的提案（共 %d 項）：' % len(rows)]
    for n, p in enumerate(rows, 1):
        missing = _missing_text(p.get('missing') or ())
        status = ('還缺：' + missing) if missing else '資料齊全，待組長確認'
        when = p.get('due') or '未定'
        out.append('%d. %s〔%s〕　主責：%s　期限：%s　%s%s' % (
            n, _label(p.get('title')), '會議' if p.get('origin') == 'meeting' else '直接提出', _who(p.get('owner')), when, status,
            '　尚有未解決的問題' if p.get('open_question') else ''))
    return '\n'.join(out + tail)


def _reason(exc):
    if isinstance(exc, pa.Refused):
        return exc.reason
    return _REASONS.get(getattr(exc, 'error_code', None), 'failed')


def _available(context):
    scope = context.execution
    return (scope is not None and scope.actor_kind == 'user' and len(scope.source_ids) == 1 and context.mode == 'direct'
            and context.private_audience is None and context.work_item_pins is not None and context.provenance is not None
            and context.authorize_sources is not None and context.capture_message is not None
            and context.observe_resources is not None and context.task_resolver is not None)


async def list_proposals(store, context):
    """-> the factual list text, or the fixed unavailable text. Re-reads everything NOW under a fresh live grant (the list is never the
    stale P60 block); the sources it depends on join this request's provenance."""
    if not _available(context) or context.load_work_context is None:
        return TEXT['unavailable']
    context.require_capabilities()
    scope = context.execution
    try:
        sources = tuple(scope.source_ids)
        grant = await context.authorize_sources(sources)
        if type(grant) is not SourceAccessResult:
            raise StorageError('PERMISSION_UNVERIFIED')
        grant.require(sources)
        tracker = ProvenanceTracker(scope.team_id)
        data = await context.load_work_context(tracker, grant)
        seen = tracker.snapshot()
        if not set(seen.source_ids) <= set(sources) or seen.private_owner_ids:
            return TEXT['unavailable']
        context.provenance.include(seen)
        return render_list(data)
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.warning('[proposals] list refused')
        return TEXT['unavailable']


class _Run:
    """One ``manage_proposals`` call: the command evidence of THIS event, then each action in order, isolated from the others."""

    def __init__(self, store, context, binder, ref, mentions, clock, leader):
        self.store, self.context, self.binder, self.ref, self.mentions, self.clock, self.leader = store, context, binder, ref, mentions, clock, leader
        self.scope = context.execution
        self.channel = str(binder.surface[1])                       # the verified channel of this public request (see proposal_handlers)

    async def resolve(self, owner, deadline, slot):
        base = self.context
        if deadline and not owner:
            return await base.task_resolver.resolve_deadline_local(TRUSTED_INGRESS, base.execution, base.provenance,
                                                                   base.authorize_sources, deadline, slot=slot)
        return await base.task_resolver.resolve_trusted(TRUSTED_INGRESS, base.execution, base.provenance, base.authorize_sources,
                                                        owner, deadline, slot=slot)

    async def fields(self, a, slot):
        """-> (changes, binding) from the model's values, or a refusal reason. Owner: an ``<@id>`` of THIS message; owner and deadline
        go through the sealed resolver (fresh member read, the team's confirmed zone). Nothing is parsed here."""
        owner_text, deadline_text = a.owner_mention or '', a.deadline_local or ''
        changes = {}
        if a.title is not None:
            title = a.title.strip()
            if not title or len(title) > tp.TITLE_LIMIT:
                return None, None, 'fields'
            changes['title'] = title
        binding = None
        if owner_text or deadline_text:
            if owner_text:
                m = ops.MENTION.fullmatch(owner_text)
                if not m or m.group(1) not in self.mentions:
                    return None, None, 'owner'
            view = await self.resolve(owner_text, deadline_text, slot)
            if getattr(view, 'resolution_id', None) is None:
                return None, None, 'unresolved'
            if owner_text:
                if not view.owner_user_id:
                    return None, None, 'unresolved'
                changes['owner_user_id'] = view.owner_user_id
            if deadline_text:
                if not view.due_at:
                    return None, None, 'unresolved'
                changes['due_at'] = view.due_at
            binding = tp.ProposalResolution(slot, {'kind': 'channel', 'channel_id': str(self.channel)}, owner_text, deadline_text)
        return changes, binding, None

    async def target(self, a, duplicate):
        """Redeem the refs of ONE action through this request's pins -> ``{'pin', 'questions'}`` or ``{'bad': reason}``. The explicit
        Reply of the request restricts the targets on the BACKEND too: a stale preview selects nothing; a replied preview allows only
        that proposal; a replied meeting summary only that meeting's proposals."""
        context, scope, pins = self.context, self.scope, self.context.work_item_pins
        has_fields = any(v is not None for v in (a.title, a.owner_mention, a.deadline_local))
        if duplicate:
            return {'bad': 'duplicate'}
        if ((a.action == 'dismiss' and has_fields) or (a.action == 'update' and not has_fields)
                or (a.resolved_questions and a.action != 'approve') or len(a.resolved_questions) > MAX_ACTIONS * 2):
            return {'bad': 'fields'}
        status, pin = await pins.resolve(context, a.ref)
        if status != 'ok':
            return {'bad': 'stale' if status == 'stale' else 'unverified' if status == 'unverified' else 'unknown'}
        if (pin.get('kind') != 'proposal' or pin.get('team_id') != scope.team_id or pin.get('actor_id') != str(scope.actor_id)
                or pin.get('source_id') not in scope.source_ids):
            return {'bad': 'unknown'}
        bound = getattr(self.binder, 'reply_bound', None)
        if bound is not None:
            # P0-A: the ingress verified this Reply's preview (id + version) BEFORE the model ran; that proposal is the only target,
            # whatever the work-context read selected (or failed to select).
            if pin['id'] != bound.get('proposal_id'):
                return {'bad': 'scope'}
            if pin.get('version') != bound.get('version'):
                return {'bad': 'stale_reply'}
        chosen = pins.selection()
        if chosen.get('state') == 'stale':
            return {'bad': 'stale_reply'}
        if ((chosen.get('kind') == 'proposal' and pin['id'] != chosen.get('id'))
                or (chosen.get('kind') == 'meeting' and pin.get('meeting_id') != chosen.get('id'))):
            return {'bad': 'scope'}
        questions = set()
        for ref in a.resolved_questions:                            # only SHOWN questions that hang on THIS proposal, at their pinned version
            status, q = await pins.resolve(context, ref)
            if (status != 'ok' or q.get('kind') != 'question' or q.get('proposal_id') != pin['id'] or q.get('source_id') != pin.get('source_id')
                    or type(q.get('version')) is not int):
                return {'bad': 'stale'}
            questions.add((q['id'], q['version']))
        return {'pin': pin, 'questions': tuple(sorted(questions))}

    async def one(self, n, a, t, batch):
        """The receipt line of ONE action (never raises except cancellation). ``t`` = ``target`` of this action."""
        title = None
        try:
            if t.get('bad'):
                return refusal(t['bad'])
            pin, context, scope, store = t['pin'], self.context, self.scope, self.store
            facts = await asyncio.to_thread(pa.peek, store, scope, pin['id'])
            title = facts['title']
            if facts['version'] != pin['version'] or facts['state'] not in tp.OPEN_STATES:
                return refusal('stale', title)
            if (a.action != 'update' and not self.leader) or (a.action == 'update' and not self.leader and facts['proposed_by'] != str(scope.actor_id)):
                return refusal('role', title)
            if self.binder.write_gate is not None:
                self.binder.write_gate()                            # P43: not even started with too little time left
            slot = SLOT_BASE + int(a.ref[2:]) if a.ref[2:].isdecimal() else SLOT_BASE
            changes, binding, bad = await self.fields(a, slot)
            if bad:
                return refusal(bad, title)
            result = await self.commit(n, a, t, facts, changes, binding, batch)
            return ('（先前已處理）' if result.get('replayed') else '') + receipt(self.clock, result)
        except asyncio.CancelledError:
            raise
        except pa.Refused as exc:
            return refusal(exc.reason, title, exc.missing, exc.count)
        except Exception as exc:                                    # StorageError, resolver / REST / timeout: a fixed, truthful line
            if not isinstance(exc, (StorageError, TimeoutError)):
                logging.warning('[proposals] action refused (%s)', type(exc).__name__)
            return refusal(_reason(exc), title)

    async def commit(self, n, a, t, facts, changes, binding, batch):
        """The live checks of the FINAL values, then the one transaction (``proposal_actions.apply``)."""
        context, scope, store, binder, pin = self.context, self.scope, self.store, self.binder, t['pin']
        owner = changes.get('owner_user_id') or facts['proposed_owner_user_id']
        if a.action == 'approve':
            due = changes.get('due_at') or facts['proposed_due_at']
            title = changes.get('title') or facts['title']
            missing = [k for k, v in (('title', title), ('owner', owner), ('due_at', due)) if not v]
            if missing:
                raise pa.Refused('missing', missing=missing)
        context.require_capabilities()
        await context.observe_resources(scope, context.provenance, context.authorize_sources, (pin['id'],))
        observed = _fresh_snapshot(context, scope)
        if dict(observed.source_versions).get(pin['source_id']) != pin['history']:
            raise StorageError('HISTORY_CHANGED')                   # the source moved since the context this ref came from
        union = set(facts['source_ids']) | set(observed.source_ids) | {self.ref.source_id}
        access = presence = None
        if a.action == 'approve':
            access = await ta.check_owner_access(binder.owner_checker, owner, tuple(sorted(union)))
            presence = await ta.check_presence(binder.fetch_member, sorted({owner, str(scope.actor_id)}))
        await _grant(context, union)                                # the requester's final grant covers the SAME full union
        snap = _fresh_snapshot(context, scope)
        if not set(snap.source_ids) <= union or self.ref.id not in snap.captured_ids:
            raise StorageError('HISTORY_CHANGED')
        if {s: v for s, v in snap.source_versions} != {s: v for s, v in observed.source_versions}:
            raise StorageError('HISTORY_CHANGED')
        # From here the transaction MAY commit even if this coroutine is cancelled (to_thread keeps running): until it is known to have
        # rolled back (a typed StorageError) the request counts as "maybe written", so the reply path never offers a retry. A commit is
        # sticky for the whole request (later actions failing never undo it).
        binder.proposal_inflight = True
        try:
            result = await asyncio.to_thread(partial(
                pa.apply, store, scope, snap, action=a.action, proposal_id=pin['id'], expected_version=pin['version'], epoch=pin['epoch'],
                evidence_id=self.ref.id, batch=batch, changes=changes or None, resolution=binding, owner_access=access, presence=presence,
                confirmed_questions=t['questions'], ordinal=n))
        except StorageError:
            binder.proposal_inflight = False                        # a typed refusal inside the transaction: nothing of it persists
            raise
        binder.proposal_inflight, binder.proposal_committed = False, True
        return result


async def manage_proposals(store, context, binder, arguments):
    """-> the reply text (receipts), or None when the typed call is not valid at all ("not applied": nothing happened)."""
    try:
        args = ManageProposalsArgs.model_validate_json(arguments or '')
    except ValueError:
        return None
    if not _available(context) or binder.fetch_member is None:
        return TEXT['unavailable']
    scope = context.execution
    try:
        context.require_capabilities()
        source = await asyncio.to_thread(ops.event_source, store, scope)
        ref = await context.capture_evidence(source, ops.EVENT.fullmatch(scope.event_key).group(1), expected_author_id=scope.actor_id)
        _, text = await asyncio.to_thread(ops.command_text, store, scope, ref.id)
        leader = await asyncio.to_thread(_is_leader, store, scope)
        clock = await asyncio.to_thread(clock_for, store, scope)
        run = _Run(store, context, binder, ref, set(ops.MENTION.findall(text)), clock, leader)
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.warning('[proposals] command evidence refused')
        return TEXT['unavailable']
    counts = {}
    for a in args.actions:
        counts[a.ref] = counts.get(a.ref, 0) + 1
    targets = []
    for a in args.actions:                                          # redeem EVERY ref first: the batch is bound as resolved ids, not refs
        try:
            targets.append(await run.target(a, counts[a.ref] > 1))
        except asyncio.CancelledError:
            raise
        except Exception:
            targets.append({'bad': 'unverified'})
    shape = [[(t.get('pin') or {}).get('id'), (t.get('pin') or {}).get('version'), a.action, a.title, a.owner_mention, a.deadline_local,
              [list(q) for q in t.get('questions', ())], t.get('bad')] for a, t in zip(args.actions, targets)]
    batch = {'digest': digest({'actions': shape}), 'count': len(args.actions)}
    lines = []
    for n, (a, t) in enumerate(zip(args.actions, targets), 1):
        lines.append('%d. %s' % (n, await run.one(n, a, t, batch)))
    return '\n'.join([TEXT['header'] % len(lines), *lines])


def _is_leader(store, scope):
    with store.connection() as c:
        return current_leader(c, scope.team_id) == str(scope.actor_id)


def _visible(store, scope, results, batch):
    """ALL-OR-NOTHING: the saved batch may be shown again only if the actor is still entitled to EVERY row of it. An active member; a
    batch made as the leader (``batch['leader']``) needs the actor to be the current leader in the SAME leadership epoch (a transfer
    denies it, whatever subset would still look harmless, e.g. only the actor's own proposal updates); any other actor needs every
    row to be an update of a proposal they proposed. Anything else raises: no subset is ever shown."""
    actor = str(scope.actor_id)
    with store.connection() as c:
        require_member(c, scope.team_id, actor)
        leader_now = current_leader(c, scope.team_id) == actor
        if isinstance(batch, dict) and batch.get('leader') and (not leader_now or leader_epoch(c, scope.team_id) != batch.get('epoch')):
            raise StorageError('PERMISSION_UNVERIFIED')
        if not leader_now:
            for r in results:
                row = c.execute('SELECT proposed_by FROM task_proposals WHERE id=? AND team_id=?', (r.get('proposal_id'), scope.team_id)).fetchone()
                if r.get('action') != 'update' or row is None or row['proposed_by'] != actor:
                    raise StorageError('PERMISSION_UNVERIFIED')
        return list(results)


async def replay(store, scope, authorize):
    """The saved receipts this very command message already produced (a redelivery / retry / restart), DB only, BEFORE any model call;
    None when it produced none. Whatever a new model call might say, a recorded action is never repeated, and the saved text is shown
    only after a FRESH live grant and a current role check. The text is exactly the original one when the whole batch is shown; else
    the ordinals are kept and the omission is stated. A denied check or an unreadable record RAISES ``PERMISSION_UNVERIFIED``: the
    ingress then answers with the typed failure and never prepares a reply (a prepared reply of the same event would hand back the
    old saved text), so no title, old delivery or "already processed" claim can leave."""
    try:
        results, batch = await asyncio.to_thread(pa.recorded, store, scope)
    except asyncio.CancelledError:
        raise
    except Exception:
        raise StorageError('PERMISSION_UNVERIFIED') from None
    if not results:
        return None
    count = batch.get('count') if isinstance(batch, dict) else None
    try:
        sources = tuple(scope.source_ids)
        grant = await authorize(sources)
        if type(grant) is not SourceAccessResult:
            raise StorageError('PERMISSION_UNVERIFIED')
        grant.require(sources)
        shown = await asyncio.to_thread(_visible, store, scope, results, batch)
        clock = await asyncio.to_thread(clock_for, store, scope)
    except asyncio.CancelledError:
        raise
    except Exception:
        raise StorageError('PERMISSION_UNVERIFIED') from None
    if not shown:
        raise StorageError('PERMISSION_UNVERIFIED')
    lines = ['%d. %s' % (r.get('n', i), receipt(clock, r)) for i, r in enumerate(shown, 1)]
    whole = count is not None and count == len(results) == len(shown)
    return '\n'.join([TEXT['header'] % len(lines), *lines, *([] if whole else [TEXT['replay_note']])])
