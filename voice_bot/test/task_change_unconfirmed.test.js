import assert from 'node:assert/strict';
import test from 'node:test';

import { handleMentionMessage } from '../src/mention_chat.js';

async function answerFor(errorCode) {
  const replies = [];
  const message = {
    guildId: '10', channelId: '700', id: '900', content: '<@99> 把任務改期', author: { id: '30', bot: false },
    client: { user: { id: '99' } }, mentions: { users: new Map([['99', {}]]) }, guild: {},
    reply: async (payload) => { replies.push(payload.content); },
  };
  message.mentions.users.has = (id) => id === '99';
  await handleMentionMessage(message, { guildId: '10' }, async () => ({ ok: false, error_code: errorCode }),
    { deliveryAudience: async () => 'allow' });
  return replies.at(-1);
}

test('a possibly committed task change gets its own no-retry wording, not the assignment-only one', async () => {
  const change = await answerFor('TASK_CHANGE_UNCONFIRMED');
  assert.match(change, /任務或提案的處理結果/);
  assert.match(change, /查看任務或提案清單/);
  assert.match(change, /不要立刻重複送出/);
  assert.doesNotMatch(change, /是否已建立/);
  assert.match(await answerFor('TASK_OUTCOME_UNCONFIRMED'), /是否已建立/);   // the assignment wording is unchanged
});

test('certain refusals keep their ordinary messages', async () => {
  assert.doesNotMatch(await answerFor('ROLE_REQUIRED'), /異動/);
});
