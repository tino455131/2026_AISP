"""P27: trusted runtime behind the native ``start_text_meeting`` / ``end_text_meeting`` tools (text channel, public thread, or a private thread only as its own source).

The MODEL alone decides, from the current message, whether to call one of them (strict ``{}`` arguments); this module never reads
or judges any user/model wording. It only (1) offers the tools for an eligible request, (2) takes a FRESH live grant for exactly the
request's one source (actor + bot, the same ``authorize_sources`` every other tool uses), (3) runs ``team_storage.meetings.control``
(current leader, source, event identity, currentness, idempotency, atomic write) and (4) renders the reply from the sealed record
with the shared P51 display clock. The reply is backend text: no second model call, no model-claimed success, no recorded counts.

Eligible = a public same-source mention/reply message event (``message:<id>`` whose ID is the request's ``message_id``), answered
in that source (not the DM/private-delivery fallback, not a slash interaction), in a text channel or a thread (a private thread
only as its own source, under its own fresh actor+bot grant). The IDs the tool acts on come from this trusted request/scope only;
the model supplies nothing. Before the model runs, ``prepare`` (DB only) (a) answers an event that already has a sealed meeting
receipt from that receipt (``replay``: no model, no write), (b) offers nothing for an event that already has another reply, and
(c) pins the leader epoch and the live meeting, which ``meetings.control`` matches again inside its one transaction.
"""
import asyncio

from team_storage import meetings
from team_storage.access_policy import SourceAccessResult
from team_storage.common import StorageError
from team_storage.time_display import clock_for

TOOLS = {'start_text_meeting': 'start', 'end_text_meeting': 'end'}
MIN_START = 5.0       # a write is not even started with less than this many seconds left of the request path
WRITE_BUDGET = 20.0   # upper bound of the one local transaction (it normally takes milliseconds)

TEXT = {
    # P57: short mobile lines, team-local times only. No promise the backend cannot keep: a start does not know yet whether the end
    # will queue a summary, so it only tells the leader what to do next; the end reply states what really happened.
    'started': '已在這個{place}開始文字會議。\n開始：{start}\n討論結束後，請組長告訴我結束會議。',
    # shown when the end did NOT queue a summary job (feature unavailable or not requested)
    'ended': '已結束這個{place}的文字會議。\n開始：{start}\n結束：{end}\n這次沒有排入背景整理，尚未整理摘要或建立任務。',
    # P28: shown ONLY when the very transaction that ended the meeting also queued its durable summary job (sealed in the record).
    'ended_queued': '已結束這個{place}的文字會議。\n開始：{start}\n結束：{end}\n已排入背景整理，完成後會在這裡發布摘要與決議，並列出建立的任務與待確認的提案；'
                    '若整理失敗，會私訊你說明。',
    'already_active': '這個{place}已有進行中的文字會議，沒有另外開始新的會議。\n開始：{start}',
    'none_active': '這個{place}目前沒有進行中的文字會議，沒有變更任何會議。',
    'stale': '這則訊息早於這個{place}目前的會議紀錄，已忽略，沒有變更任何會議。',
    'role_denied': '只有目前的正式組長可以開始或結束文字會議，這次沒有變更任何會議。',
    'unverified': '目前無法確認這則訊息已被正確記錄，所以沒有開始或結束任何會議；請稍後重新傳送。',
    'edited': '這則訊息在處理前已被編輯，所以沒有開始或結束任何會議；請重新傳送一則新訊息。',
    'deleted': '這則訊息已被刪除，沒有開始或結束任何會議。',
    'not_started': '這次處理的剩餘時間不足，沒有開始或結束任何會議；可以稍後重新傳送。',
    'unconfirmed': '這次會議操作的結果目前無法確認，我沒有重送。請稍後再確認，不要連續重複送出。',
    'changed': '這個{place}的會議或組長設定在處理期間有變動，所以這次沒有變更任何會議；請依目前狀態重新傳送一則新訊息。',
    'answered': '這則訊息已經處理並回覆過了，沒有變更任何會議；請重新傳送一則新訊息。',
}
RECORDED = ('started', 'ended', 'already_active', 'none_active', 'stale', 'role_denied')   # outcomes sealed in the event ledger


def render(store, scope, record):
    """Backend-authored reply of one sealed record (P51: team local time of the event, never a raw instant)."""
    if not isinstance(record, dict) or record.get('outcome') not in TEXT:
        raise StorageError('INVALID_EVIDENCE')
    meeting = record.get('meeting') or {}
    clock = clock_for(store, scope)
    key = 'ended_queued' if record['outcome'] == 'ended' and meeting.get('summary') == 'queued' else record['outcome']
    return TEXT[key].format(
        place='討論串' if record.get('source_kind') in meetings.THREAD_KINDS else '頻道',
        start=clock.format(meeting.get('started_at')), end=clock.format(meeting.get('ended_at')))


async def _grant(authorize, execution):
    sources = tuple(execution.source_ids)
    grant = await authorize(sources)                    # FRESH live grant, actor + bot, for exactly this one source
    if type(grant) is not SourceAccessResult:
        raise StorageError('PERMISSION_UNVERIFIED')
    grant.require(sources)                              # deny / unknown -> typed error, nothing written or released


async def replay(store, execution, authorize, record):
    """Answer an event that already has a verified sealed meeting receipt, WITHOUT any model call or write. The receipt is only
    released after a fresh live grant (actor + bot) for its source."""
    await _grant(authorize, execution)
    return await asyncio.to_thread(render, store, execution, record)


class MeetingControl:
    """Callable bound to ONE request: ``await control('start'|'end') -> reply text``. ``pins`` (leader epoch + live meeting taken
    by ``meetings.lookup`` before the model ran) are mandatory. ``may_have_written``: a meeting write may exist (set before the
    transaction starts; cleared only by a typed refusal or a certain no-write outcome) - the caller must then never offer a retry."""

    LIVE = 'live'

    def __init__(self, store, execution, authorize, *, message_id, source_kind, pins, parent_channel_id=None, remaining=None,
                 summary=None):
        """``summary``: the durable summary-job hook of an ``end`` (P28). ``'live'`` (only ``prepare`` passes it, for a request the
        trusted app flagged) = decided at the end by ``meeting_summary_adapter.live_activation`` (candidate installed + model key +
        bot token; DB-only, no network). The default ``None`` and an injected callable (offline tests) never read the environment."""
        if not isinstance(pins, dict) or not (summary is None or summary == self.LIVE or callable(summary)):
            raise StorageError('INVALID_ARGUMENT')
        self.summary = summary
        self.store, self.execution, self.authorize, self.pins = store, execution, authorize, pins
        self.message_id, self.source_kind, self.parent_channel_id, self.remaining = message_id, source_kind, parent_channel_id, remaining
        self.may_have_written = False
        self.refusal = None
        self.unconfirmed = False                            # the write timed out: it may still commit

    def _left(self):
        return self.remaining() if self.remaining is not None else None

    def _summary_hook(self, action):
        if action != 'end' or self.summary is None:
            return None
        if self.summary != self.LIVE:
            return self.summary
        from .meeting_summary_adapter import live_activation
        from team_storage.meeting_summary_jobs import enqueue
        return enqueue if live_activation() else None

    async def __call__(self, action):
        if action not in meetings.ACTIONS:
            raise StorageError('INVALID_ARGUMENT')
        left = self._left()
        if left is not None and left < MIN_START:
            return TEXT['not_started']                      # certain: nothing was written
        await _grant(self.authorize, self.execution)
        left = self._left()
        budget = WRITE_BUDGET if left is None else min(WRITE_BUDGET, left - 1.0)
        if budget < 1.0:
            return TEXT['not_started']
        self.may_have_written = True                        # from here on a commit may exist, whatever happens next
        try:
            async with asyncio.timeout(budget):
                with meetings.pinned(self.pins), meetings.summarizing(self._summary_hook(action)):   # copied into the worker thread
                    record = await asyncio.to_thread(meetings.control, self.store, self.execution, action,
                                                     message_id=self.message_id, source_kind=self.source_kind,
                                                     parent_channel_id=self.parent_channel_id)
        except TimeoutError:
            self.unconfirmed = True                         # structured: ask_channel surfaces the no-retry error, no reply is prepared
            return TEXT['unconfirmed']                    # the transaction may still commit: never a retry hint
        except StorageError:
            self.may_have_written = False                   # typed refusal: the transaction rolled back
            raise
        self.may_have_written = isinstance(record, dict) and record.get('outcome') in RECORDED
        text = await asyncio.to_thread(render, self.store, self.execution, record)
        if record.get('outcome') == 'changed':
            self.refusal = text                             # nothing was written; shown even if the epoch change blocks the saved reply
        return text


def prepare(store, request, execution, authorize, *, expected_identity, remaining=None):
    """Synchronous, DB-only, BEFORE the model (call it in a worker thread). -> ``(control, prior)``.

    * ``prior``: the verified sealed meeting receipt of THIS event (answer it with ``replay``; no model, no tool, no write);
    * ``control``: a ``MeetingControl`` with the pinned leader epoch + live meeting, only for an eligible public same-source
      mention/reply event with no earlier reply, else None (tools are then not offered).
    Structural transport facts only (IDs, flags); never the question text. A private/DM delivery fallback is never eligible,
    and no network ACL is taken for an event that has no meeting receipt."""
    if execution is None or execution.actor_kind != 'user' or len(execution.source_ids) != 1 or request.get('private'):
        return None, None
    message_id = request.get('message_id')
    kind = request.get('source_kind', 'text_channel')
    if kind not in meetings.SOURCE_KINDS or not isinstance(message_id, str) or execution.event_key != 'message:' + message_id:
        return None, None
    found = meetings.lookup(store, execution, source_kind=kind, parent_channel_id=request.get('parent_channel_id'),
                            expected_identity=expected_identity)
    if found['prior'] is not None:
        if authorize is None:
            raise StorageError('PERMISSION_UNVERIFIED')
        return None, found['prior']
    if (authorize is None or found['pins'] is None or request.get('transport') != 'reply'
            or not str(request.get('bot_user_id') or '')):
        return None, None
    # P28: only the trusted Node app (``config.meetingSummary.enabled`` -> request flag ``meeting_summary: true``, never the model)
    # can ask for the durable summary job of a live ``end``; any other caller (offline checks, other ingress) queues nothing.
    return MeetingControl(store, execution, authorize, message_id=message_id, source_kind=kind, pins=found['pins'],
                          parent_channel_id=request.get('parent_channel_id'), remaining=remaining,
                          summary=MeetingControl.LIVE if request.get('meeting_summary') is True else None), None
