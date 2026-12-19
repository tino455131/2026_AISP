import assert from 'node:assert/strict';
import test from 'node:test';

import { ChannelType } from 'discord.js';
import { handleTaskChangeInteraction, parseTaskChangeId } from '../src/task_change.js';
import { sendDelivery } from '../src/outbox.js';

const PROPOSAL = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa';
const config = { guildId: '10', readerPython: 'python', repoRoot: '.', botDb: 'bot.sqlite3' };
const SOURCES = [{ id: 'src-1', channel_id: '700' }];

function click(customId, { guildId = '10', channelId = '700', type = ChannelType.GuildText, author = '99' } = {}) {
  const replies = [];
  const edits = [];
  const interaction = {
    customId, guildId, channelId, channel: { type }, id: '900',
    isButton: () => true,
    user: { id: '30' },
    client: {
      user: { id: '99' },
      guilds: { fetch: async () => ({ id: '10', members: { fetch: async () => ({ id: '30', guild: { id: '10' }, user: { bot: false } }) } }) },
    },
    message: { id: '9001', author: { id: author }, edit: async (payload) => { edits.push(payload); } },
    deferReply: async (options) => { replies.push(['defer', options.flags]); },
    editReply: async (payload) => { replies.push(payload.content); },
    reply: async (payload) => { replies.push(payload.content); },
  };
  return { interaction, replies, edits };
}

function bridge({ inspected = { state: 'open', sources: SOURCES, owner_check: null, binding: 'b1' }, act = { state: 'applied', message: '已核准並套用' } } = {}) {
  const calls = [];
  const storage = async ({ operation, request }) => {
    calls.push([operation, request]);
    if (operation === 'task-change-inspect') return typeof inspected === 'function' ? inspected() : { ok: true, data: inspected };
    if (operation === 'task-change-act') return typeof act === 'function' ? act() : { ok: true, data: act };
    throw new Error('unexpected ' + operation);
  };
  return { storage, calls };
}

const allow = (log = []) => async (guild, sources, member, bot) => {
  log.push([sources.map((s) => s.id), member, bot]);
  return { decision: 'allow', error_code: null, authorized_source_ids: sources.map((s) => s.id).sort() };
};
const decide = (decision) => async () => ({ decision, error_code: 'PERMISSION_UNVERIFIED', authorized_source_ids: [] });

test('the custom id is exactly action + proposal uuid; anything else is refused or not ours', async () => {
  assert.deepEqual(parseTaskChangeId(`task-change:yes:${PROPOSAL}`), { action: 'yes', proposalId: PROPOSAL });
  assert.deepEqual(parseTaskChangeId(`task-change:no:${PROPOSAL}`), { action: 'no', proposalId: PROPOSAL });
  for (const bad of ['task-change:maybe:' + PROPOSAL, 'task-change:yes:xyz', `task-change:yes:${PROPOSAL}x`, `team-confirm:yes:${PROPOSAL}`, null, 5]) {
    assert.equal(parseTaskChangeId(bad), null);
  }
  const { interaction, replies } = click(`team-confirm:yes:${PROPOSAL}`);
  const { storage, calls } = bridge();
  assert.equal(await handleTaskChangeInteraction(interaction, config, { storage }), false);
  assert.equal(calls.length, 0);
  assert.equal(replies.length, 0);
  const malformed = click('task-change:yes:not-a-uuid');
  assert.equal(await handleTaskChangeInteraction(malformed.interaction, config, { storage }), true);
  assert.equal(calls.length, 0);
  assert.match(malformed.replies.at(-1), /已失效/);
});

test('approve: inspect, fresh access for the clicking leader + bot over the sealed sources, then ONE act with the exact facts', async () => {
  const { interaction, replies, edits } = click(`task-change:yes:${PROPOSAL}`);
  const { storage, calls } = bridge();
  const log = [];
  assert.equal(await handleTaskChangeInteraction(interaction, config, { storage, authorize: allow(log) }), true);
  assert.deepEqual(calls.map(([operation]) => operation), ['task-change-inspect', 'task-change-act']);
  assert.deepEqual(calls[0][1], { guild_id: '10', actor_id: '30', proposal_id: PROPOSAL, message_id: '9001', channel_id: '700' });
  assert.deepEqual(log, [[['src-1'], '30', '99']]);
  assert.deepEqual(calls[1][1], { guild_id: '10', actor_id: '30', proposal_id: PROPOSAL, message_id: '9001', channel_id: '700', event_id: '900',
    action: 'yes', binding: 'b1', authorized_source_ids: ['src-1'], owner_access: null, owner_checked_source_ids: [] });
  assert.deepEqual(replies[0], ['defer', 64]);                   // the outcome is ephemeral to the clicker
  assert.equal(replies.at(-1), '已核准並套用');
  assert.deepEqual(edits.at(-1), { components: [] });
});

test('reject goes through the same checks and clears the buttons', async () => {
  const { interaction, replies, edits } = click(`task-change:no:${PROPOSAL}`);
  const { storage, calls } = bridge({ act: { state: 'rejected', message: '已拒絕這項變更提案' } });
  await handleTaskChangeInteraction(interaction, config, { storage, authorize: allow() });
  assert.equal(calls[1][1].action, 'no');
  assert.equal(replies.at(-1), '已拒絕這項變更提案');
  assert.deepEqual(edits.at(-1), { components: [] });
});

test('an owner check is requested exactly when the backend names an owner, over the same sources', async () => {
  const { interaction } = click(`task-change:yes:${PROPOSAL}`);
  const { storage, calls } = bridge({ inspected: { state: 'open', sources: SOURCES, owner_check: '33', binding: 'b1' } });
  const log = [];
  await handleTaskChangeInteraction(interaction, config, { storage, authorize: allow(log) });
  assert.deepEqual(log, [[['src-1'], '30', '99'], [['src-1'], '33', '99']]);
  assert.equal(calls[1][1].owner_access, 'allow');
  assert.deepEqual(calls[1][1].owner_checked_source_ids, ['src-1']);
  const denied = click(`task-change:yes:${PROPOSAL}`);
  const second = bridge({ inspected: { state: 'open', sources: SOURCES, owner_check: '33', binding: 'b1' } });
  let n = 0;
  const authorize = async (...args) => (++n === 1 ? allow()(...args) : decide('deny')());
  await handleTaskChangeInteraction(denied.interaction, config, { storage: second.storage, authorize });
  assert.equal(second.calls[1][1].owner_access, 'deny');       // the backend, not Node, decides what that means (pause)
});

test('no fresh access for the leader or the bot: nothing is decided, buttons stay', async () => {
  for (const decision of ['deny', 'unknown']) {
    const { interaction, replies, edits } = click(`task-change:yes:${PROPOSAL}`);
    const { storage, calls } = bridge();
    await handleTaskChangeInteraction(interaction, config, { storage, authorize: decide(decision) });
    assert.deepEqual(calls.map(([operation]) => operation), ['task-change-inspect']);
    assert.match(replies.at(-1), /無法確認來源權限/);
    assert.equal(edits.length, 0);
  }
});

test('stale, expired, decided or not-the-leader states never reach act; only terminal ones clear the buttons', async () => {
  for (const [state, terminal] of [['stale', true], ['expired', true], ['applied', true], ['rejected', true], ['stale_leader', true], ['not_leader', false]]) {
    const { interaction, replies, edits } = click(`task-change:yes:${PROPOSAL}`);
    const { storage, calls } = bridge({ inspected: { state, message: `msg-${state}` } });
    await handleTaskChangeInteraction(interaction, config, { storage, authorize: allow() });
    assert.deepEqual(calls.map(([operation]) => operation), ['task-change-inspect']);
    assert.equal(replies.at(-1), `msg-${state}`);
    assert.equal(edits.length, terminal ? 1 : 0, state);
  }
});

test('not a guild channel of this server, or not the bot\'s own message: refused before any storage call', async () => {
  for (const options of [{ guildId: null, type: ChannelType.DM }, { guildId: '11' }, { author: '5' }]) {
    const { interaction, replies } = click(`task-change:yes:${PROPOSAL}`, options);
    const { storage, calls } = bridge();
    await handleTaskChangeInteraction(interaction, config, { storage, authorize: allow() });
    assert.equal(calls.filter(([operation]) => operation === 'task-change-act').length, 0);
    assert.match(replies.at(-1), /已失效|無法確認來源權限/);
  }
});

test('a refused act is reported as not applied; a lost act reply never claims either outcome', async () => {
  const refused = click(`task-change:yes:${PROPOSAL}`);
  await handleTaskChangeInteraction(refused.interaction, config, { storage: bridge({ act: () => ({ ok: false, error_code: 'VERSION_CONFLICT' }) }).storage, authorize: allow() });
  assert.match(refused.replies.at(-1), /任務沒有修改/);
  assert.equal(refused.edits.length, 0);
  const lost = click(`task-change:yes:${PROPOSAL}`);
  await handleTaskChangeInteraction(lost.interaction, config, { storage: bridge({ act: () => { throw new Error('aborted'); } }).storage, authorize: allow() });
  assert.match(lost.replies.at(-1), /暫時無法確認處理結果/);
  assert.doesNotMatch(lost.replies.at(-1), /已核准|已拒絕|沒有修改/);
  assert.equal(lost.edits.length, 0);
});

function channelItem(overrides = {}) {
  const sent = [];
  const client = { channels: { fetch: async () => ({ guildId: '10', send: async (payload) => { sent.push(payload); return { id: '9001' }; } }) },
    users: { fetch: async () => ({ send: async (payload) => { sent.push(payload); return { id: '9002' }; } }) } };
  const item = { destination_kind: 'channel', destination_id: '700', guild_id: '10', transport_kind: 'reply', provider_nonce: 'n1',
    reply_to_message_id: '5', requester_user_id: '31', ...overrides };
  return { client, item, sent };
}

test('the outbox attaches exactly the two signed-by-id buttons to a sealed task-change preview in a channel', async () => {
  const { client, item, sent } = channelItem();
  await sendDelivery(client, item, '預覽', null, { kind: 'task_change', proposal_id: PROPOSAL, can_confirm: true, artifact_id: 'a1' });
  const ids = sent[0].components[0].components.map((button) => button.data.custom_id);
  assert.deepEqual(ids, [`task-change:yes:${PROPOSAL}`, `task-change:no:${PROPOSAL}`]);
  assert.deepEqual(sent[0].allowedMentions, { parse: [], repliedUser: false });
});

test('no buttons without a task-change control, with a malformed id, or in a DM; other button families are unchanged', async () => {
  for (const [override, confirmation] of [[{}, null], [{}, { kind: 'task_change', proposal_id: 'x', can_confirm: true }],
    [{ destination_kind: 'dm', destination_id: '31' }, { kind: 'task_change', proposal_id: PROPOSAL, can_confirm: true }]]) {
    const { client, item, sent } = channelItem(override);
    await sendDelivery(client, item, '文字', null, confirmation);
    assert.equal(sent[0].components, undefined);
  }
  const dm = channelItem({ destination_kind: 'dm', destination_id: '31' });
  await sendDelivery(dm.client, dm.item, '草稿', null, { kind: 'progress_share', artifact_id: 'a1', can_confirm: true });
  assert.deepEqual(dm.sent[0].components[0].components.map((button) => button.data.custom_id), ['task-progress:yes:a1', 'task-progress:no:a1']);
});
