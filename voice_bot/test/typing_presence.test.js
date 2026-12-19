import assert from 'node:assert/strict';
import test from 'node:test';

import { ChannelType, MessageType } from 'discord.js';
import { handleDmMessage } from '../src/dm_chat.js';
import { handleMentionMessage } from '../src/mention_chat.js';
import { createTypingPresence } from '../src/typing_presence.js';

const config = { guildId: '10', readerPython: 'python', repoRoot: '.', botDb: 'bot.sqlite3' };
const noop = async () => {};

function channel(sendTyping) {
  const calls = { n: 0 };
  return { calls, sendTyping: () => { calls.n++; return sendTyping ? sendTyping() : Promise.resolve(); } };
}

function mention(ch, over = {}) {
  return { guildId: '10', channelId: 'c1', id: 'm1', content: '<@99> 你好', webhookId: null, author: { id: '31', bot: false },
    client: { user: { id: '99' } }, mentions: { users: { has: (id) => id === '99' } }, channel: ch, reply: noop, ...over };
}

function dm(ch, over = {}) {
  return { guildId: null, channelId: 'dm-1', id: 'd1', content: '你好', webhookId: null, author: { id: '31', bot: false },
    client: { user: { id: '99' } }, channel: Object.assign(ch, { type: ChannelType.DM }), reply: noop, ...over };
}

// setImmediate is not mocked, so this drains pending promise callbacks (the send's catch/finally) without real waiting.
const flush = () => new Promise((resolve) => setImmediate(resolve));

test('lifecycle: immediate signal, 8s refresh, release stops timers', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  const typing = createTypingPresence();
  const ch = channel();
  const lease = typing.begin(ch, 'c1');
  assert.equal(ch.calls.n, 1);
  await flush();
  t.mock.timers.tick(8_000);
  assert.equal(ch.calls.n, 2);
  await flush();
  t.mock.timers.tick(8_000);
  assert.equal(ch.calls.n, 3);
  lease.release();
  lease.release();
  assert.equal(typing.activeChannels(), 0);
  t.mock.timers.tick(30_000);
  assert.equal(ch.calls.n, 3);
});

test('a slow send still outstanding blocks repeated ticks, then refresh resumes once it settles', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  const typing = createTypingPresence();
  let finish;
  const ch = channel(() => new Promise((resolve) => { finish = resolve; }));
  const lease = typing.begin(ch, 'c1');
  t.mock.timers.tick(24_000);
  assert.equal(ch.calls.n, 1);
  finish();
  await flush();
  t.mock.timers.tick(8_000);
  assert.equal(ch.calls.n, 2);
  lease.release();
});

test('overlapping turns share one timer per channel; channels are scoped separately', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  const typing = createTypingPresence();
  const a = channel(); const b = channel();
  const first = typing.begin(a, 'c1');
  const second = typing.begin(a, 'c1');
  typing.begin(b, 'c2');
  assert.equal(typing.activeChannels(), 2);
  first.release();
  assert.equal(typing.activeChannels(), 2);
  second.release();
  assert.equal(typing.activeChannels(), 1);
});

test('time bound: a lease ends by itself after 90s', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  const typing = createTypingPresence();
  typing.begin(channel(), 'c1');
  t.mock.timers.tick(89_999);
  assert.equal(typing.activeChannels(), 1);
  t.mock.timers.tick(1);
  assert.equal(typing.activeChannels(), 0);
});

test('fail-open: sync throw, async rejection and a stuck send never throw or pile up', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  const typing = createTypingPresence();
  const thrower = { sendTyping: () => { throw new Error('boom'); } };
  assert.doesNotThrow(() => typing.begin(thrower, 'c1').release());
  const rejecter = channel(() => Promise.reject(new Error('no')));
  typing.begin(rejecter, 'c2').release();
  const stuck = channel(() => new Promise(() => {}));
  typing.begin(stuck, 'c3');
  t.mock.timers.tick(40_000);
  assert.equal(stuck.calls.n, 1);
  assert.doesNotThrow(() => typing.begin({}, 'c4').release());
});

test('shutdown clears every timer and refuses new leases', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  const typing = createTypingPresence();
  const ch = channel();
  typing.begin(ch, 'c1');
  typing.closeAll();
  assert.equal(typing.activeChannels(), 0);
  typing.begin(ch, 'c1');
  t.mock.timers.tick(100_000);
  assert.equal(ch.calls.n, 1);
});

test('mention: typing spans the accepted turn and is released after the reply; errors still release', async () => {
  const seen = [];
  const typing = { begin: (c, id) => { seen.push(['begin', id]); return { release: () => seen.push(['release', id]) }; } };
  const deps = { typing, deliveryAudience: async () => 'allow' };
  await handleMentionMessage(mention(channel()), config, async () => { seen.push(['ask']); return { ok: true, text: 'hi', used_channel_history: false }; }, deps);
  assert.deepEqual(seen, [['begin', 'c1'], ['ask'], ['release', 'c1']]);
  seen.length = 0;
  await handleMentionMessage(mention(channel()), config, async () => { throw new Error('x'); }, deps);
  assert.deepEqual(seen.map(([k]) => k), ['begin', 'release']);
});

test('mention: ordinary messages, bots and empty questions never start typing', async () => {
  let begun = 0;
  const typing = { begin: () => { begun++; return { release() {} }; } };
  const deps = { typing, deliveryAudience: async () => 'allow' };
  const ask = async () => ({ ok: true, text: 'hi', used_channel_history: false });
  const ch = channel();
  assert.equal(await handleMentionMessage(mention(ch, { content: '大家好', mentions: { users: { has: () => false } }, type: MessageType.Default }), config, ask, deps), false);
  assert.equal(await handleMentionMessage(mention(ch, { author: { id: '5', bot: true } }), config, ask, deps), false);
  assert.equal(await handleMentionMessage(mention(ch, { content: '<@99>' }), config, ask, deps), true);
  assert.equal(begun, 0);
  assert.equal(ch.calls.n, 0);
});

test('DM: typing for accepted DMs is released after delivery; bot DMs and invalid input never start typing', async () => {
  const seen = [];
  const typing = { begin: (c, id) => { seen.push(['begin', id]); return { release: () => seen.push(['release', id]) }; } };
  const deps = { typing, bind: async () => ({ status: 'bound', guildId: '10' }), ask: async () => ({ ok: true, delivery_id: 'x' }),
    deliver: async () => { seen.push(['deliver']); return { state: 'sent' }; } };
  await handleDmMessage(dm(channel()), config, deps);
  assert.deepEqual(seen, [['begin', 'dm-1'], ['deliver'], ['release', 'dm-1']]);
  seen.length = 0;
  await handleDmMessage(dm(channel(), { author: { id: '5', bot: true } }), config, deps);
  await handleDmMessage(dm(channel(), { content: '  ' }), config, deps);
  assert.deepEqual(seen, []);
});

test('DM: a failing bind still releases the lease, and no network is touched by sendTyping stubs', async () => {
  const ch = channel();
  const typing = createTypingPresence();
  await handleDmMessage(dm(ch), config, { typing, bind: async () => { throw new Error('down'); } }).catch(() => {});
  assert.equal(typing.activeChannels(), 0);
  assert.equal(ch.calls.n, 1);
});
