import assert from 'node:assert/strict';
import test from 'node:test';

import { ChannelType } from 'discord.js';
import { handleDmMessage } from '../src/dm_chat.js';
import { listPendingDrafts } from '../src/confirmation.js';

const config = { guildId: '10', readerPython: 'python', repoRoot: '.', botDb: 'bot.sqlite3' };

function dm(content, id) {
  return { guildId: null, channel: { type: ChannelType.DM }, channelId: 'dm-1', id, content, webhookId: null,
    author: { id: '31', bot: false }, client: { user: { id: '99' } }, reply: async () => {} };
}

async function run(content, askResult) {
  let listed = 0;
  await handleDmMessage(dm(content, String(Math.random()).slice(2, 10)), config, {
    bind: async () => ({ status: 'bound', guildId: '10' }),
    pending: async () => { listed++; return true; },
    ask: async () => askResult,
    deliver: async () => ({ state: 'sent' }),
  });
  return listed;
}

test('P50: pending-review words in the message never trigger the listing by themselves', async () => {
  for (const words of ['待確認', '查看草稿', '好', '確認', '取消', 'show my pending drafts']) {
    assert.equal(await run(words, { ok: true, delivery_id: 'd1' }), 0);
  }
});

test('P50: the listing runs only when the backend returns the model-chosen structured flag', async () => {
  assert.equal(await run('anything at all', { ok: true, delivery_id: 'd1', review_pending: true }), 1);
  assert.equal(await run('待確認', { ok: true, delivery_id: 'd1', review_pending: 'yes' }), 0);
});

test('P50: the trusted listing itself reads no message text (empty storage lists nothing, confirms nothing)', async () => {
  const replies = [];
  const message = { ...dm('anything', '1'), client: { user: { id: '99' }, guilds: { fetch: async () => ({ id: '10', members: { fetch: async () => ({ id: '31', guild: { id: '10' }, user: { bot: false } }) } }) } },
    reply: async (payload) => { replies.push(payload.content); } };
  const calls = [];
  await listPendingDrafts(message, config, { storage: async ({ operation }) => { calls.push(operation); return { ok: true, data: [] }; } });
  assert.deepEqual(calls, ['pending-list']);
  assert.equal(replies.length, 1);
});
