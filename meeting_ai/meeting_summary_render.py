"""P28 TOOL03: the backend-authored PUBLIC meeting post (pure: no I/O, no model, no wording judgement).

Every fixed sentence is backend text. Model text (summary, decisions, titles) is shown only as inert quoted content: whitespace
collapsed per line, markdown escaped and every mention form broken (``safe_title``), so it can neither format the post nor ping
anybody (the transport additionally sends ``allowedMentions: none``). The post carries NO source or related-message link and no
evidence label (P57-B): the evidence ids stay in the database and are never searched for in text. Nothing about permissions or access appears here: an owner who
may not read the source is told to the leader privately (``meeting_summary_jobs.queue_notice``), never in this post.

The post is one artifact of at most ``MAX_TEXT`` characters (the outbox attaches anything over 2000 as a file). When the text is too
long it shrinks deterministically: shorter lists with a visible "N more not listed" line.
"""
from team_storage.safe_text import safe_title

MAX_TEXT = 15000
ACTION_LABELS = {'reassign': '改派主責', 'change_deadline': '調整期限', 'cancel': '取消任務', 'reopen': '重新開啟'}
MISSING_LABELS = {'title': '標題', 'owner': '主責', 'due_at': '期限'}
STATUS_LABELS = {'not_started': '尚未開始', 'in_progress': '進行中', 'blocked': '受阻', 'completed': '已完成', 'cancelled': '已取消'}
CLARIFY = {
    'collision': '同一則訊息裡有多個候選工作，無法確定各自的內容，所以沒有建立任務或提案，請組長釐清。',
    'conflict': '這則訊息先前已建立過內容不同的任務，這次沒有變更，請組長確認。',
    'unprocessed': '這項沒有成功保存，沒有建立任務。',
    # P63: ONE neutral line per change that could not be put up for review; it names no task, person or value
    'change': '任務異動沒有送出審核，沒有修改任何任務；需要時請組長直接在這裡說明。',
    'handled': '任務異動先前已處理或已提出，這次沒有重複處理。',
}
GROUPED = ('change', 'handled')                                # P63 generic reasons: one counted line each
STAGED_NOTE = '請組長在各項變更預覽按「核准變更」或「拒絕」。'
LEVELS = (None, 20, 8)                                         # max entries per section (None = all)


def inert(text, limit=600):
    """Untrusted model text as inert lines."""
    lines = [safe_title(line, limit, ellipsis=True) for line in str(text or '').splitlines() if line.strip()]
    return '\n'.join(lines)


def _fragment(text):
    """One v2 text part as inert lines. Unlike ``inert`` it keeps ONE boundary space, because the part sits next to a person part."""
    text = str(text)
    if '\n' not in text and text and not text.strip():
        return ' '
    out = []
    for line in text.split('\n'):
        core = safe_title(line, MAX_TEXT)
        if core:
            out.append((' ' if line[:1].isspace() else '') + core + (' ' if line[-1:].isspace() else ''))
    return '\n'.join(out)


def prose(value, limit=600):
    """Model prose for the post. A plain string (v1 / stored data) is inert text exactly as before. v2 parts are rendered one by one:
    text parts stay inert; a person part prints the stable ``<@id>`` of the TRUSTED id the backend bound to a validated snapshot ref
    (the transport sends ``allowedMentions: none``, so it shows a readable name and never pings). The text is never searched or
    rewritten. A too-long prose stops at a part boundary or inside a text part, never inside a mention."""
    if value is None or isinstance(value, str):
        return inert(value, limit)
    out, used = [], 0
    for part in value:
        if part.text is None:
            who = str(part.person_id)
            piece = '<@%s>' % who if who.isascii() and who.isdigit() else '（成員）'
        else:
            piece = _fragment(part.text)
        if used + len(piece) > limit:
            room = limit - used - 1
            if part.text is not None and room > 0:
                out.append(piece[:room])
            out.append('…')
            break
        out.append(piece)
        used += len(piece)
    return ''.join(out).strip()


def _mention(user_id):
    return '<@%s>' % user_id if user_id else '主責未定'


def _section(title, rows, cap):
    if not rows:
        return []
    shown = rows if cap is None else rows[:cap]
    out = ['', '**%s**' % title, *shown]
    if len(shown) < len(rows):
        out.append('（另有 %d 項未列出）' % (len(rows) - len(shown)))
    return out


def _question_row(q):
    """One open question: P57 prose and its candidates as plain options (a time is shown as a candidate only)."""
    row = '・' + prose(q['parts'], 300).replace('\n', ' ')
    options = []
    for n, c in enumerate(q.get('candidates') or (), 1):
        label = prose(c['parts'], 120).replace('\n', ' ')
        options.append('%d) %s%s' % (n, label, '（%s）' % c['deadline_local'] if c.get('deadline_local') else ''))
    if options:
        row += '\n　選項：' + '　'.join(options)
    return row


def render(*, clock, meeting, summary, decisions, formal, pending, existing, changes, clarify, tentative=(), questions=()):
    """Entries (all trusted structure + inert model text):

    summary / decisions' text: a plain string (v1) or a tuple of ``contract.Part`` (v2, see ``prose``);
    tentative: [(text, [line])] (P58: a conclusion that is NOT decided, shown as discussion); questions: [{parts, lines,
    candidates: [{parts, deadline_local|None}]}] (P58: unresolved, no recipient, candidate times are never applied to anything);
    decisions: [(text, [line])]; formal: [{title, owner, due, lines}]; pending: [{title, owner|None, due|None, missing, lines,
    }] (a proposal, or a recorded task that waits for the leader: indistinguishable on purpose); existing: [{title, status, lines}] (an existing task that was
    not duplicated); changes: [{title, action, owner, deadline_local, lines}]; clarify: [{title, reason, lines}] (``reason`` is a
    fixed key of ``CLARIFY``; no failure code is ever shown). Every entry still carries its ``lines`` (the caller's evidence
    bookkeeping) but the post never prints a source link or an evidence label: provenance lives in the database only."""
    staged = any(ch.get('preview') for ch in changes)

    def build(cap):
        # mobile: one short line per fact (start, end, counts), never one long run-on header
        header = ['📝 **會議整理**', '開始：%s' % clock.format(meeting['started_at']), '結束：%s' % clock.format(meeting['ended_at'])]
        counts = [(len(formal), '已建立'), (len(pending), '待確認'), (len(existing), '已有任務'), (len(changes), '待審核異動'),
                  (len(clarify), '需釐清'), (len(tentative), '討論中'), (len(questions), '未解決問題')]
        status = '・'.join('%s %d' % (label, n) for n, label in counts if n)
        text_of = prose(summary, 1500)
        body = header + ([status] if status else []) + ['', '**摘要**', text_of or '這場會議期間沒有可整理的成員文字訊息。']
        body += _section('決議', ['%d. %s' % (i, prose(t, 300).replace('\n', ' '))
                                  for i, (t, _ls) in enumerate(decisions, 1)], cap)
        body += _section('討論中（尚未定案）', ['・%s' % prose(t, 300).replace('\n', ' ') for t, _ls in tentative], cap)
        rows = [_question_row(q) for q in questions]
        if any(c.get('deadline_local') for q in questions for c in q.get('candidates') or ()):
            rows.append('（選項中的時間只是候選，尚未套用到任何任務；時間為團隊當地時間。）')
        body += _section('未解決的問題', rows, cap)
        body += _section('已建立的正式任務', [
            '・「%s」%s，期限 %s' % (inert(f['title'], 120), _mention(f['owner']), clock.format(f['due']))
            for f in formal], cap)
        rows = []
        for p in pending:
            missing = '、'.join(MISSING_LABELS.get(m, m) for m in p['missing'])
            # ONE neutral wording for every entry: a proposal and a task that waits for the leader look the same here
            rows.append('・「%s」%s，%s%s（待組長確認%s）' % (
                inert(p['title'], 120), _mention(p['owner']), ('期限 ' + clock.format(p['due'])) if p['due'] else '期限未定',
                '' if not missing else '，還缺：' + missing, '，尚有未解決的問題' if p.get('open') else ''))
        body += _section('待確認', rows, cap)
        body += _section('已有的任務（沒有重複建立）', [
            '・「%s」%s' % (inert(e['title'], 120), '（%s）' % STATUS_LABELS.get(e['status'], e['status']) if e.get('status') else '')
            for e in existing], cap)
        rows = []
        for ch in changes:
            detail = []
            if ch.get('owner'):
                detail.append('新主責 ' + _mention(ch['owner']))
            if ch.get('deadline_local'):
                detail.append('新期限 %s（團隊當地時間）' % ch['deadline_local'])
            rows.append('・「%s」%s%s' % (inert(ch['title'], 120), ACTION_LABELS.get(ch['action'], ch['action']),
                                        '（%s）' % '，'.join(detail) if detail else ''))
        body += _section('待組長審核的異動（尚未變更）', rows, cap)
        if staged:
            body.append(STAGED_NOTE)                           # P63: said ONCE, outside the capped rows (never truncated or counted as "not listed")
        rows = ['・%s%s' % ('「%s」：' % inert(c['title'], 120) if c.get('title') else '', CLARIFY[c['reason']])
                for c in clarify if c['reason'] not in GROUPED]
        for reason in GROUPED:                                 # P63: one line per generic reason, with a count (never identical rows)
            n = sum(1 for c in clarify if c['reason'] == reason)
            if n:
                rows.append('・%s%s' % (CLARIFY[reason], '（共 %d 項）' % n if n > 1 else ''))
        body += _section('需要釐清', rows, cap)
        if staged or any(c['reason'] in GROUPED for c in clarify):
            # P63: the changes are decided on their previews (or were neutrally set aside), so only the OTHER open items need a word here
            # (a standalone open question is no pending suggestion: it is not told to give an owner and deadline)
            if pending or any(c['reason'] not in GROUPED for c in clarify):
                body += ['', '**接下來**', '標示「待組長確認」的項目還沒有定案。請組長直接在這裡說明主責與期限，確認後才會建立或修改。']
        elif pending or changes or clarify or questions:
            body += ['', '**接下來**',
                     '標示「待組長確認」的項目與待審核的異動都還沒有定案。請組長直接在這裡說明主責與期限（或要做的異動），確認後才會建立或修改。']
        return '\n'.join(body)

    for cap in LEVELS:
        text = build(cap)
        if len(text) <= MAX_TEXT:
            return text
    return text[:MAX_TEXT - 40].rstrip() + '\n（內容過長，已截斷）'
