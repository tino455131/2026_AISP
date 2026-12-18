import assert from 'node:assert/strict';
import test from 'node:test';

import { ChannelType, MessageReferenceType } from 'discord.js';
import { handleDmMessage } from '../src/dm_chat.js';
import { sendDelivery } from '../src/outbox.js';

const ARTIFACT = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb';
const config = { guildId: '10', readerPython: 'python', repoRoot: '.', botDb: 'bot.sqlite3' };

/** A DM message that is a Discord Reply to a bot message carrying ``customId`` as its first button. */
async function replyTo(customId, authorId = '99') {
  const requests = [];
  const original = { id: '77', channelId: 'dm-1', author: { id: authorId }, components: customId ? [{ components: [{ customId }] }] : [] };
  const message = {
    guildId: null, channel: { type: ChannelType.DM }, channelId: 'dm-1', id: '500', content: '好的', webhookId: null,
    author: { id: '31', bot: false },
    client: { user: { id: '99' } },
    reference: { messageId: '77', channelId: 'dm-1', type: MessageReferenceType.Default },
    fetchReference: async () => original,
    reply: async () => {},
  };
  await handleDmMessage(message, config, {
    bind: async () => ({ status: 'bound', guildId: '10' }),
    pending: async () => false,
    ask: async ({ request }) => { requests.push(request); return { ok: true, delivery_id: 'd1' }; },
    deliver: async () => ({ state: 'sent' }),
  });
  return requests[0];
}

test('a Discord reply to a settings draft is still a settings reply', async () => {
  const request = await replyTo(`team-confirm:yes:${ARTIFACT}`);
  assert.equal(request.reply_to_message_id, '77');
});

test('a Discord reply to a TOOL07 progress preview is never taken for a settings reply', async () => {
  const request = await replyTo(`task-progress:yes:${ARTIFACT}`);
  assert.equal(request.reply_to_message_id, undefined);
  assert.equal(Object.hasOwn(request, 'reply_to_message_id'), false);
});

test('a Discord reply to another bot message (e.g. a reminder) is a separate inquiry candidate, never a settings reply', async () => {
  const request = await replyTo(null);
  assert.equal(request.inquiry_reply_message_id, '77');
  assert.equal(Object.hasOwn(request, 'reply_to_message_id'), false);
});

test('a settings draft reply carries no inquiry candidate, and a reply to somebody else\'s message carries neither', async () => {
  const settings = await replyTo(`team-confirm:yes:${ARTIFACT}`);
  assert.equal(settings.reply_to_message_id, '77');
  assert.equal(Object.hasOwn(settings, 'inquiry_reply_message_id'), false);
  const foreign = await replyTo(null, '12345');
  assert.equal(Object.hasOwn(foreign, 'inquiry_reply_message_id'), false);
  assert.equal(Object.hasOwn(foreign, 'reply_to_message_id'), false);
});

test('the outbox gives a progress draft its own button family and keeps settings buttons unchanged', async () => {
  const sent = [];
  const client = { users: { fetch: async () => ({ send: async (payload) => { sent.push(payload); return { id: 'm' }; } }) } };
  const item = { destination_kind: 'dm', destination_id: '31', transport_kind: 'dm', provider_nonce: 'n' };
  await sendDelivery(client, item, 'text', null, { artifact_id: ARTIFACT, can_confirm: true, kind: 'progress_share' });
  await sendDelivery(client, item, 'text', null, { artifact_id: ARTIFACT, can_confirm: true, kind: 'team_settings' });
  await sendDelivery(client, item, 'text', null, { artifact_id: ARTIFACT, can_confirm: true });
  const ids = sent.map((payload) => payload.components[0].components.map((button) => button.data.custom_id));
  assert.deepEqual(ids[0], [`task-progress:yes:${ARTIFACT}`, `task-progress:no:${ARTIFACT}`]);
  assert.deepEqual(ids[1], [`team-confirm:yes:${ARTIFACT}`, `team-confirm:no:${ARTIFACT}`]);
  assert.deepEqual(ids[2], ids[1]);
});
