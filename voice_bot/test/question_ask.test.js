import assert from 'node:assert/strict';
import test from 'node:test';

import { handleAskReply, handleQuestionAskInteraction, isAskMessage, parseQuestionAskId } from '../src/question_ask.js';

const ASK = '11111111-2222-3333-4444-555555555555';
const config = { guildId: '10', readerPython: 'py', repoRoot: '.', botDb: 'db' };
const marked = { components: [{ components: [{ customId: `qask:decline:prompt:0:${ASK}`, label: 'x' }] }] };

const client = (members = { '30': { id: '30', guild: { id: '10' }, user: { bot: false } } }) => ({
  user: { id: '99' },
  guilds: { fetch: async () => ({ id: '10', members: { fetch: async ({ user }) => { if (!members[user]) throw new Error('none'); return members[user]; } } }) },
});

test('only a qask custom id marks an ask message (never label text, never other button families)', () => {
  assert.equal(isAskMessage(marked), true);
  assert.equal(isAskMessage({ components: [{ components: [{ customId: 'team-confirm:yes:abc', label: 'qask:' }] }] }), false);
  assert.equal(isAskMessage({ components: [{ components: [{ customId: 'task-progress:no:abc', label: '不回答' }] }] }), false);
  assert.equal(isAskMessage({ components: [] }), false);
  assert.deepEqual(parseQuestionAskId(`qask:share:preview:2:${ASK}`), { action: 'share', role: 'preview', draftNo: 2, askId: ASK });
  assert.equal(parseQuestionAskId('qask:share:preview:2:not-a-uuid'), null);
  assert.equal(parseQuestionAskId(`qask:publish:evil:0:${ASK}`), null);
});

const replyMessage = () => ({ id: '500', channelId: '900', content: '我可以', author: { id: '30' }, client: client() });

test('a marked message that the backend cannot confirm fails closed and never reaches the ordinary flow', async () => {
  const calls = [];
  const storage = async ({ operation }) => { calls.push(operation); return { ok: true, data: { state: 'none' } }; };
  const out = await handleAskReply(replyMessage(), { id: '400' }, '10', config, { storage });
  assert.equal(out.handled, true);
  assert.match(out.notice, /無法確認/);
  assert.deepEqual(calls, ['ask-inspect']);
  const failing = await handleAskReply(replyMessage(), { id: '400' }, '10', config, { storage: async () => { throw new Error('boom'); } });
  assert.equal(failing.handled, true);
});

test('the reply needs the member\'s fresh source access before anything is captured; a preview is only handed back for delivery', async () => {
  const calls = [];
  const seen = { ok: true, data: { state: 'ask', role: 'prompt', sources: [{ id: 's', channel_id: '700' }] } };
  const storage = async ({ operation, request }) => {
    calls.push(operation);
    return operation === 'ask-inspect' ? seen : { ok: true, data: { state: 'previewed', delivery_id: 'd1', draft_no: 1, echo: request.authorized_source_ids } };
  };
  const denied = await handleAskReply(replyMessage(), { id: '400' }, '10', config, { storage, authorize: async () => ({ decision: 'deny', authorized_source_ids: [] }) });
  assert.equal(denied.handled, true);
  assert.equal(denied.deliveryId, undefined);
  assert.deepEqual(calls, ['ask-inspect']);
  const ok = await handleAskReply(replyMessage(), { id: '400' }, '10', config, { storage, authorize: async () => ({ decision: 'allow', authorized_source_ids: ['s'] }) });
  assert.deepEqual(ok, { handled: true, deliveryId: 'd1' });
});

function button(customId, { author = '99', guildId = null } = {}) {
  const replies = [];
  const edits = [];
  return {
    replies, edits,
    interaction: {
      isButton: () => true, customId, guildId, id: '700', client: client(), user: { id: '30' },
      message: { id: '400', author: { id: author }, components: [{ components: [{ style: 2, label: 'a', customId }] }], edit: async (payload) => { edits.push(payload); } },
      deferReply: async () => {}, reply: async (payload) => { replies.push(payload.content); }, editReply: async (payload) => { replies.push(payload.content); },
    },
  };
}

test('a click is bound to the ACKed bot message, the fresh access of the clicker, and its buttons are disabled (never removed) afterwards', async () => {
  const calls = [];
  const storage = async ({ operation, request }) => {
    calls.push([operation, request]);
    if (operation === 'ask-inspect') return { ok: true, data: { state: 'ask', role: 'preview', sources: [{ id: 's', channel_id: '700' }] } };
    return { ok: true, data: { state: 'shared', message: '已排入私訊給組長' } };
  };
  const { interaction, replies, edits } = button(`qask:share:preview:1:${ASK}`);
  const handled = await handleQuestionAskInteraction(interaction, config, { storage, authorize: async () => ({ decision: 'allow', authorized_source_ids: ['s'] }) });
  assert.equal(handled, true);
  const act = calls.find(([operation]) => operation === 'ask-act')[1];
  assert.equal(act.message_id, '400');
  assert.equal(act.actor_id, '30');
  assert.deepEqual(act.authorized_source_ids, ['s']);
  assert.equal(act.draft_no, 1);
  assert.equal(edits[0].components[0].components[0].disabled, true);
  assert.equal(edits[0].components[0].components[0].custom_id, `qask:share:preview:1:${ASK}`);
  assert.match(replies.at(-1), /已排入/);
});

test('a click on a message that is not the bot\'s, or without fresh access, does nothing', async () => {
  const calls = [];
  const storage = async ({ operation }) => { calls.push(operation); return { ok: true, data: { state: 'ask', role: 'preview', sources: [] } }; };
  const foreign = button(`qask:share:preview:1:${ASK}`, { author: '31' });
  await handleQuestionAskInteraction(foreign.interaction, config, { storage });
  assert.deepEqual(calls, []);
  const noAccess = button(`qask:share:preview:1:${ASK}`);
  await handleQuestionAskInteraction(noAccess.interaction, config, { storage, authorize: async () => ({ decision: 'unknown', authorized_source_ids: [] }) });
  assert.deepEqual(calls, ['ask-inspect']);
  assert.match(noAccess.replies.at(-1), /沒有任何動作/);
});
