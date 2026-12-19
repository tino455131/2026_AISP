"""Offline acceptance for P62 (proactive meeting-question asks): the REAL durable summary pipeline, the REAL outbox ACK path, the REAL broker.

    ./text_bot/.venv/Scripts/python.exe -B -m meeting_ai.check_question_asks

Same harness as ``check_meeting_summary`` (``MeetingRig`` = the real P27 end path, the real worker, ``queue_source_summary``, ``finish_delivery``); only
the edges are fakes: a scripted structured-output model (it answers the ROUTED v4 request the backend issues for the installed v3 tool), a Discord
permission / member table, and the Node layer (a Reply, a click and a gateway edit/delete are the same storage calls Node makes). No network, no key,
no real account. Exit code 0 only if every check passes.
"""
import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from team_storage import dm_events, question_asks, question_sources
from team_storage.common import StorageError
from . import meeting_summary
from .check_meeting_summary import GUILD, LEADER, MEMBER, OTHER, counts, ended, job, mk, plan_of, public, said, services, why
from .meeting_tools.contract import ROUTED_ANALYSIS_SCHEMA
from .check_text_meeting import MeetingRig

LINES = [(MEMBER, '我明天應該可以弄好'), (LEADER, '海報我想做'), (OTHER, '停車券誰要處理')]
REPLY = '我明天下午三點前可以完成，但要等設計稿'
DM = '900'


class RoutedScripted:
    """The injected model: answers the routed (v4) request the backend issues; records what it was asked."""
    version = 'routed-1'

    def __init__(self, build):
        self.build, self.calls, self.seen = build, 0, []

    async def complete(self, *, instructions, data, schema):
        self.calls += 1
        self.seen.append((data['contract_version'], schema == ROUTED_ANALYSIS_SCHEMA))
        return self.build(data)


def build_routed(plan):
    def build(data):
        people = {p['label']: p['ref'] for p in data['people']}
        P = lambda uid: people['<@%s>' % uid]
        E = lambda n: {'line': n, 'author_ref': data['lines'][n - 1]['author_ref']}
        decisions, items, questions = plan(P, E)
        return {'contract_version': 4, 'summary_parts': [said('摘要')], 'decisions': decisions, 'open_questions': questions, 'items': items}
    return build


def asked_plan(P, E):
    """Q0: an ambiguous statement of MEMBER, linked to a proposal -> speaker. Q1: a missing decision -> leader. Q2: a whole-team issue -> team."""
    return ([],
            [mk('propose_task', [E(1)], title='待確認的工作', commitment='volunteer')],
            [{'parts': [said('「弄好」指的是哪項工作、什麼時候？')], 'candidates': [], 'evidence': [E(1)], 'item_index': 0, 'ask': {'route': 'speaker', 'line': 1}},
             {'parts': [said('停車券誰要處理？')], 'candidates': [], 'evidence': [E(3)], 'item_index': None, 'ask': {'route': 'leader', 'line': None}},
             {'parts': [said('下週的例會要不要延期？')], 'candidates': [], 'evidence': [E(2)], 'item_index': None, 'ask': {'route': 'team', 'line': None}}])


def routed_services(r, build, *, deny=(), absent=(), proactive=True):
    svc, _ = services(r, lambda d: {}, deny=deny, absent=absent)
    adapter = RoutedScripted(build)
    svc.adapter, svc.proactive = adapter, proactive
    return svc, adapter


async def started(r, *, deny=(), absent=(), plan=asked_plan, lines=LINES):
    """Real end path + real worker + the post's Discord ACK (the only thing that starts an ask). -> (out, adapter, message ids)."""
    _, _, mids = await ended(r, lines)
    svc, adapter = routed_services(r, build_routed(plan), deny=deny, absent=absent)
    out = await meeting_summary.run_one(r.store, svc)
    post = public(r)
    if post:
        r.ack(post[0]['id'])
    return out, adapter, mids


def ask_deliveries(r):
    rows = r.w.rows("SELECT d.id AS did,d.state,d.provider_message_id AS pid,d.transport_kind AS transport,d.reply_to_message_id AS reply_to,"
                    "a.destination_kind AS kind,a.destination_id AS dest,a.content,a.purpose,o.result_json FROM deliveries d "
                    "JOIN artifacts a ON a.id=d.artifact_id JOIN operation_requests o ON o.team_id=d.team_id AND "
                    "o.idempotency_key='workflow-delivery:'||d.id WHERE o.result_json LIKE '%\"question_ask\"%' ORDER BY d.created_at,d.id")
    out = []
    for d in rows:
        fixed = json.loads(d['result_json'])
        out.append({**dict(d), 'role': fixed['role'], 'ask_id': fixed['ask_id'], 'n': fixed['draft_no']})
    return out


def by_role(r, role):
    return [d for d in ask_deliveries(r) if d['role'] == role]


def asks(r):
    return r.w.rows('SELECT * FROM question_asks ORDER BY route,id')


def ask_of(r, route):
    return [a for a in asks(r) if a['route'] == route][0]


def ack_with_controls(r, did):
    """The outbox path of one send: claim (eligibility incl. the broker's proof) -> controls -> begin -> Discord ACK. -> (provider id, controls)."""
    claim = r.store.claim_delivery(did)
    shown = question_asks.controls(r.store, claim['id'], claim['lease_token'])
    provider = r.world.snowflake()
    r.store.start_delivery_attempt(claim['id'], claim['lease_token'])
    r.store.finish_delivery(claim['id'], claim['lease_token'], message_id=provider)
    return provider, shown


def reject(r, did, code='DISCORD_REJECTED_50007'):
    claim = r.store.claim_delivery(did)
    r.store.start_delivery_attempt(claim['id'], claim['lease_token'])
    return r.store.finish_delivery(claim['id'], claim['lease_token'], error_code=code, retry_after=30)


def capture(r, actor, reference, mid, text, *, authorized=None):
    return question_asks.capture_reply(r.store, {'guild_id': GUILD, 'actor_id': actor, 'dm_channel_id': DM, 'message_id': mid, 'reference_id': reference,
                                                 'content': text, 'authorized_source_ids': [r.world.source] if authorized is None else authorized})


def click(r, actor, ask_id, role, n, message_id, action, *, authorized=None):
    return question_asks.act(r.store, {'guild_id': GUILD, 'actor_id': actor, 'ask_id': ask_id, 'role': role, 'draft_no': n, 'message_id': message_id,
                                       'event_id': r.world.snowflake(), 'action': action,
                                       'authorized_source_ids': [r.world.source] if authorized is None else authorized})


def observe(r, mid, kind, owner=MEMBER):
    return dm_events.observe_change(r.store, {'guild_id': GUILD, 'dm_channel_id': DM, 'message_id': mid, 'kind': kind, 'owner_user_id': owner})


def claimable(r, did):
    try:
        return bool(r.store.claim_delivery(did))
    except StorageError:
        return False


def question_status(r, ordinal):
    row = r.w.rows('SELECT status,version FROM meeting_questions WHERE ordinal=?', ordinal)[0]
    return row['status'], row['version']


# ------------------------------------------------------------------------------------------------ scenarios

async def routes_start_only_after_the_post_is_acked_and_create_nothing_else(r):
    await ended(r, LINES)
    svc, adapter = routed_services(r, build_routed(asked_plan))
    out = await meeting_summary.run_one(r.store, svc)
    planned, before = [(a['stage'], a['source_kind']) for a in asks(r)], ask_deliveries(r)
    r.ack(public(r)[0]['id'])
    after = ask_deliveries(r)
    columns = {c['name'] for c in r.w.rows('PRAGMA table_info(meeting_questions)')}
    ok = (out.get('state') == 'completed' and adapter.seen == [(4, True)] and planned == [('planned', 'meeting')] * 3 and not before
          and sorted(d['role'] for d in after) == ['consent', 'leader', 'prompt'] and {a['stage'] for a in asks(r)} == {'prompted'}
          and {d['dest'] for d in after if d['role'] == 'prompt'} == {MEMBER} and {d['dest'] for d in after if d['role'] in ('leader', 'consent')} == {LEADER}
          and all(d['kind'] == 'dm' and 'http' not in d['content'] and 'discord.com' not in d['content'] for d in after)
          and not r.tasks() and counts(r)['task_proposals'] == 1 and len(public(r)) == 1
          and not columns & {'target_user_id', 'addressee', 'recipient'} and json.loads(job(r)['result_json'])['asks'] == 3)
    return why(ok, out, planned, [d['role'] for d in after], adapter.seen)


async def the_installed_v3_shape_without_routes_asks_nobody(r):
    await ended(r, LINES)
    svc, adapter = services(r, plan_of(lambda P, E: ([], [mk('propose_task', [E(1)], title='待確認的工作')], [])))   # v3, proactive off (default)
    out = await meeting_summary.run_one(r.store, svc)
    r.ack(public(r)[0]['id'])
    return why(out.get('state') == 'completed' and not asks(r) and not ask_deliveries(r), out, asks(r))


async def a_speaker_reply_is_previewed_exactly_and_shared_only_by_their_own_click(r):
    await started(r)
    prompt = by_role(r, 'prompt')[0]
    provider, shown = ack_with_controls(r, prompt['did'])
    ask = ask_of(r, 'speaker')
    chat_before = r.w.rows('SELECT * FROM conversation_messages ORDER BY id')           # the rig's own meeting rows: they must not change
    first = capture(r, MEMBER, provider, (mid := r.world.snowflake()), REPLY)
    again = capture(r, MEMBER, provider, mid, REPLY)                                   # the same Discord message: the recorded preview
    preview = by_role(r, 'preview')
    exact = bool(preview) and ('> ' + REPLY) in preview[0]['content'] and not by_role(r, 'forward')
    pv, _ = ack_with_controls(r, preview[0]['did'])
    chat_after = r.w.rows('SELECT * FROM conversation_messages ORDER BY id')
    private_only = (chat_after == chat_before and REPLY not in json.dumps(chat_after, ensure_ascii=False, default=str) and len(public(r)) == 1)
    stranger = click(r, LEADER, ask['id'], 'preview', 1, pv, 'share')['state']
    wrong_message = click(r, MEMBER, ask['id'], 'preview', 1, str(int(pv) + 1), 'share')['state']
    no_access = click(r, MEMBER, ask['id'], 'preview', 1, pv, 'share', authorized=[])['state']
    shared = click(r, MEMBER, ask['id'], 'preview', 1, pv, 'share')
    repeat = click(r, MEMBER, ask['id'], 'preview', 1, pv, 'share')['state']
    forward = by_role(r, 'forward')
    fp, fshown = ack_with_controls(r, forward[0]['did'])
    needs = click(r, LEADER, ask['id'], 'forward', 1, fp, 'resolve')['state']              # linked to a proposal: only P61 in the original channel
    deferred = click(r, LEADER, ask['id'], 'forward', 1, fp, 'defer')['state']
    ok = (shown['actions'] == ['decline'] and first['state'] == again['state'] == 'previewed' and first['delivery_id'] == again['delivery_id'] and exact
          and private_only and stranger == 'not_allowed' and wrong_message == 'stale' and no_access == 'denied' and shared['state'] == 'shared'
          and '已排入' in shared['message'] and repeat == 'shared'
          and len(forward) == 1 and forward[0]['dest'] == LEADER and ('> ' + REPLY) in forward[0]['content'] and fshown['actions'] == ['defer']
          and needs == 'needs_channel' and deferred == 'deferred' and question_status(r, 0) == ('pending', 1)
          and ask_of(r, 'speaker')['stage'] == 'decided' and not r.tasks() and counts(r)['task_proposals'] == 1 and len(public(r)) == 1)
    return why(ok, first, shared, repeat, needs, deferred)


async def edit_delete_cancel_and_decline_never_share(r):
    await started(r)
    prompt = by_role(r, 'prompt')[0]
    provider, _ = ack_with_controls(r, prompt['did'])
    ask = ask_of(r, 'speaker')
    raced = r.world.snowflake()
    observe(r, raced, 'deleted')                                                         # the gateway event raced AHEAD of the capture
    refused = capture(r, MEMBER, provider, raced, REPLY)['state']
    mid = r.world.snowflake()
    capture(r, MEMBER, provider, mid, REPLY)
    preview = by_role(r, 'preview')[0]
    pv, _ = ack_with_controls(r, preview['did'])
    observe(r, mid, 'edited')                                                            # edited after the preview: that version can never be shared
    stale = click(r, MEMBER, ask['id'], 'preview', 1, pv, 'share')['state']
    blanked = r.w.rows('SELECT content,state FROM question_ask_drafts WHERE draft_no=1')[0]
    mid2 = r.world.snowflake()
    second = capture(r, MEMBER, provider, mid2, REPLY + '（改）')
    pv2, _ = ack_with_controls(r, [d for d in by_role(r, 'preview') if d['n'] == 2][0]['did'])
    cancelled = click(r, MEMBER, ask['id'], 'preview', 2, pv2, 'cancel')['state']
    cancelled_again = click(r, MEMBER, ask['id'], 'preview', 2, pv2, 'cancel')['state']
    late_share = click(r, MEMBER, ask['id'], 'preview', 2, pv2, 'share')['state']
    declined = click(r, MEMBER, ask['id'], 'prompt', 0, provider, 'decline')['state']
    after = capture(r, MEMBER, provider, r.world.snowflake(), REPLY)['state']
    ok = (refused == 'refused' and stale == 'stale' and blanked['content'] == '' and blanked['state'] == 'invalidated' and second['state'] == 'previewed'
          and cancelled == cancelled_again == 'cancelled' and late_share == 'cancelled' and declined == 'cancelled' and after == 'refused'
          and not by_role(r, 'forward') and ask_of(r, 'speaker')['stage'] == 'cancelled' and len(public(r)) == 1)
    return why(ok, refused, stale, blanked, cancelled, late_share, declined, after)


async def a_deleted_bot_message_ends_its_ask_and_a_stale_reply_target_is_refused(r):
    await started(r)
    prompt = by_role(r, 'prompt')[0]
    provider, _ = ack_with_controls(r, prompt['did'])
    observe(r, provider, 'deleted')                                                      # the member deleted the bot's prompt
    refused = capture(r, MEMBER, provider, r.world.snowflake(), REPLY)['state']
    unknown = capture(r, MEMBER, str(int(provider) + 7), r.world.snowflake(), REPLY)['state']      # a message that is no delivered ask message
    return why(refused == 'refused' and unknown == 'none' and ask_of(r, 'speaker')['stage'] == 'cancelled' and not by_role(r, 'preview'),
               refused, unknown, ask_of(r, 'speaker')['stage'])


async def the_leader_closes_a_standalone_question_through_the_shared_cas(r):
    await started(r)
    leader_dm = by_role(r, 'leader')[0]
    provider, shown = ack_with_controls(r, leader_dm['did'])
    ask = ask_of(r, 'leader')
    outsider = click(r, MEMBER, ask['id'], 'leader', 0, provider, 'resolve')['state']
    done = click(r, LEADER, ask['id'], 'leader', 0, provider, 'resolve')['state']
    repeat = click(r, LEADER, ask['id'], 'leader', 0, provider, 'dismiss')['state']
    ok = (shown['actions'] == ['resolve', 'dismiss', 'defer'] and outsider == 'not_allowed' and done == 'resolved' and repeat == 'resolved'
          and question_status(r, 1) == ('resolved', 2) and ask_of(r, 'leader')['stage'] == 'decided' and not r.tasks()
          and counts(r)['task_proposals'] == 1 and question_status(r, 0) == ('pending', 1))
    return why(ok, shown, outsider, done, repeat, question_status(r, 1))


async def the_whole_team_is_asked_publicly_only_after_the_leaders_explicit_click(r):
    await started(r)
    consent = by_role(r, 'consent')[0]
    provider, shown = ack_with_controls(r, consent['did'])
    ask = ask_of(r, 'team')
    posts_before = len(public(r)) + len([d for d in ask_deliveries(r) if d['role'] == 'public'])
    stranger = click(r, MEMBER, ask['id'], 'consent', 0, provider, 'publish')['state']
    sent = click(r, LEADER, ask['id'], 'consent', 0, provider, 'publish')['state']
    again = click(r, LEADER, ask['id'], 'consent', 0, provider, 'publish')['state']
    posts = by_role(r, 'public')
    claim = r.store.claim_delivery(posts[0]['did']) if posts else None
    summary_message = r.w.rows("SELECT d.provider_message_id AS p FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id WHERE a.purpose='summary'")[0]['p']
    ok = (shown['actions'] == ['publish', 'cancel'] and posts_before == 1 and stranger == 'not_allowed' and sent == again == 'asked' and len(posts) == 1
          and posts[0]['purpose'] == 'announcement' and posts[0]['kind'] == 'channel' and posts[0]['transport'] == 'reply'
          and posts[0]['reply_to'] == summary_message and claim and claim['delivery_authority'] == 'service' and '<@' not in posts[0]['content'].replace('<@%s>' % LEADER, '')
          and ('> ' + posts[0]['content'].split('\n')[0]) in consent['content'])
    return why(ok, shown, sent, again, [p['content'] for p in posts])


async def cancelling_the_team_consent_posts_nothing(r):
    await started(r)
    consent = by_role(r, 'consent')[0]
    provider, _ = ack_with_controls(r, consent['did'])
    ask = ask_of(r, 'team')
    cancelled = click(r, LEADER, ask['id'], 'consent', 0, provider, 'cancel')['state']
    late = click(r, LEADER, ask['id'], 'consent', 0, provider, 'publish')['state']
    return why(cancelled == 'cancelled' and late == 'cancelled' and not by_role(r, 'public') and len(public(r)) == 1, cancelled, late)


async def a_definite_dm_rejection_tells_the_leader_once_and_never_falls_back(r):
    await started(r)
    prompt = by_role(r, 'prompt')[0]
    reject(r, prompt['did'])
    alerts = by_role(r, 'unreachable')
    ask = ask_of(r, 'speaker')
    ok = (ask['stage'] == 'unreachable' and len(alerts) == 1 and alerts[0]['dest'] == LEADER and alerts[0]['kind'] == 'dm'
          and '弄好' not in alerts[0]['content'] and '<@%s>' % MEMBER in alerts[0]['content'] and not claimable(r, prompt['did'])
          and len(public(r)) == 1 and not by_role(r, 'public'))
    return why(ok, ask['stage'], [a['content'] for a in alerts])


async def an_unknown_attempt_before_the_rejection_never_claims_failure(r):
    await started(r)
    prompt = by_role(r, 'prompt')[0]
    reject(r, prompt['did'], 'DELIVERY_UNKNOWN')
    r.world.clock.advance(minutes=5)
    reject(r, prompt['did'])
    return why(ask_of(r, 'speaker')['stage'] == 'prompted' and not by_role(r, 'unreachable'), ask_of(r, 'speaker')['stage'])


async def stale_role_leader_evidence_and_linked_proposal_changes_fail_closed(r):
    _, _, mids = await started(r)
    ids = {d['role']: d['did'] for d in ask_deliveries(r)}
    with r.store.connection(write=True) as c:                                            # the linked proposal moved on: the speaker ask ends
        c.execute('UPDATE task_proposals SET version=version+1')
    linked_stopped = not claimable(r, ids['prompt'])
    standalone_alive = claimable(r, ids['leader'])                                       # an unrelated standalone ask is untouched
    r.edit(mids[1], '海報不做了')                                                          # the evidence of the team question edited
    consent_stopped = not claimable(r, ids['consent'])
    return why(linked_stopped and standalone_alive and consent_stopped, linked_stopped, standalone_alive, consent_stopped)


async def a_leader_change_or_closed_question_stops_every_ask_and_click(r):
    await started(r)
    leader_dm = by_role(r, 'leader')[0]
    provider, _ = ack_with_controls(r, leader_dm['did'])
    ask = ask_of(r, 'leader')
    consent = by_role(r, 'consent')[0]
    cprovider, _ = ack_with_controls(r, consent['did'])
    r.store.configure_team(GUILD, OTHER)                                                 # the leadership epoch moves
    stale_click = click(r, LEADER, ask['id'], 'leader', 0, provider, 'resolve')['state']
    stale_publish = click(r, LEADER, ask_of(r, 'team')['id'], 'consent', 0, cprovider, 'publish')['state']
    stale_reply = capture(r, MEMBER, str(int(provider)), r.world.snowflake(), REPLY)['state']
    return why(stale_click == stale_publish == 'stale' and stale_reply in ('none', 'ignored', 'refused') and not by_role(r, 'public')
               and question_status(r, 1) == ('pending', 1), stale_click, stale_publish, stale_reply)


async def a_speaker_without_live_source_access_is_not_asked(r):
    await started(r, deny=(MEMBER,))
    denied = sorted(a['route'] for a in asks(r))                                         # no private ask for a member without live source access
    return why(denied == ['leader', 'team'] and not by_role(r, 'prompt') and by_role(r, 'leader'), denied)


async def the_leader_as_speaker_is_asked_as_leader(r):
    def leader_speaks(P, E):
        decisions, items, questions = asked_plan(P, E)
        questions[0] = {**questions[0], 'ask': {'route': 'speaker', 'line': 2}, 'evidence': [E(2)]}
        items[0] = mk('propose_task', [E(2)], title='待確認的工作', commitment='volunteer')
        return decisions, items, questions
    await started(r, plan=leader_speaks)
    rows = asks(r)
    return why(sorted(a['route'] for a in rows) == ['leader', 'leader', 'team'] and all(a['speaker_id'] is None for a in rows) and not by_role(r, 'prompt'),
               [a['route'] for a in rows])


async def the_broker_is_source_agnostic_and_the_adapter_is_the_only_meeting_reader(r):
    text = (Path(question_asks.__file__)).read_text(encoding='utf-8')
    return why('meeting_questions' not in text and 'meeting_question_evidence' not in text and 'FROM meetings' not in text
               and set(question_sources.ADAPTERS) == {'meeting'} and question_sources.adapter('meeting').kind == 'meeting',
               set(question_sources.ADAPTERS))


SCENARIOS = (
    ('routes_start_only_after_the_post_ack', routes_start_only_after_the_post_is_acked_and_create_nothing_else),
    ('installed_v3_without_routes_asks_nobody', the_installed_v3_shape_without_routes_asks_nobody),
    ('speaker_reply_exact_preview_share_by_own_click', a_speaker_reply_is_previewed_exactly_and_shared_only_by_their_own_click),
    ('edit_delete_cancel_decline_never_share', edit_delete_cancel_and_decline_never_share),
    ('deleted_bot_message_and_unknown_reply_target', a_deleted_bot_message_ends_its_ask_and_a_stale_reply_target_is_refused),
    ('leader_closes_standalone_through_shared_cas', the_leader_closes_a_standalone_question_through_the_shared_cas),
    ('team_public_only_after_leader_click', the_whole_team_is_asked_publicly_only_after_the_leaders_explicit_click),
    ('team_consent_cancel_posts_nothing', cancelling_the_team_consent_posts_nothing),
    ('definite_rejection_alerts_leader_once_no_fallback', a_definite_dm_rejection_tells_the_leader_once_and_never_falls_back),
    ('unknown_attempt_never_claims_failure', an_unknown_attempt_before_the_rejection_never_claims_failure),
    ('stale_link_evidence_fail_closed', stale_role_leader_evidence_and_linked_proposal_changes_fail_closed),
    ('leader_change_stops_asks_and_clicks', a_leader_change_or_closed_question_stops_every_ask_and_click),
    ('no_access_speaker_not_asked', a_speaker_without_live_source_access_is_not_asked),
    ('leader_as_speaker_asked_as_leader', the_leader_as_speaker_is_asked_as_leader),
    ('broker_is_source_agnostic', the_broker_is_source_agnostic_and_the_adapter_is_the_only_meeting_reader),
)


async def walkthrough(root):
    checks = []
    for index, (name, scenario) in enumerate(SCENARIOS):
        try:
            rig = MeetingRig(Path(root) / f'w{index}')
            with rig.patches():
                ok, facts = await scenario(rig)
            checks.append({'name': name, 'passed': ok, **({'facts': facts} if not ok else {})})
        except Exception as exc:           # type + short message only: offline fixtures, no secrets
            checks.append({'name': name, 'passed': False, 'error': f'{type(exc).__name__}: {str(exc)[:200]}'})
    return checks


def main():
    with TemporaryDirectory() as root:
        checks = asyncio.run(walkthrough(root))
    for check in checks:
        print(('PASS ' if check['passed'] else 'FAIL ') + check['name'] + ('' if check['passed'] else ' ' + json.dumps(
            {k: v for k, v in check.items() if k not in ('name', 'passed')}, ensure_ascii=True, default=str)))
    passed = all(c['passed'] for c in checks)
    print(json.dumps({'passed': passed, 'checks': len(checks)}))
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
