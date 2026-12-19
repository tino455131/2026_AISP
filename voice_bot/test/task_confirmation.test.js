import assert from 'node:assert/strict';
import test from 'node:test';

import { ChannelType } from 'discord.js';
import { handleConfirmationInteraction } from '../src/confirmation.js';

const ARTIFACT = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa';
const config = { guildId: '10', readerPython: 'python', repoRoot: '.', botDb: 'bot.sqlite3' };

function button(customId, { guildId = null } = {}) {
  const replies = [];
  const edits = [];
  const interaction = {
    customId, guildId, channelId: 'dm-1', channel: { type: ChannelType.DM }, id: '900',
    isButton: () => true,
    user: { id: '31', createDM: async () => ({ id: 'dm-1' }) },
    client: {
      user: { id: '99' },
      guilds: { fetch: async () => ({ id: '10', members: { fetch: async () => ({ id: '31', guild: { id: '10' }, user: { bot: false } }) } }) },
    },
    message: { id: 'm-1', author: { id: '99' }, edit: async (payload) => { edits.push(payload); } },
    deferReply: async () => {},
    editReply: async (payload) => { replies.push(payload.content); },
    reply: async (payload) => { replies.push(payload.content); },
  };
  return { interaction, replies, edits };
}

function bridge({ inspected, act = { state: 'confirmed' } }) {
  const calls = [];
  const storage = async ({ operation, request }) => {
    calls.push([operation, request]);
    if (operation === 'confirmation-inspect') return { ok: true, data: { binding: 'b', sources: [], ...inspected } };
    if (operation === 'confirmation-act') return { ok: true, data: act };
    throw new Error('unexpected ' + operation);
  };
  return { storage, calls };
}

test('confirming a TOOL07 progress draft runs the ONE trusted apply and sends the receipt', async () => {
  const { interaction, replies, edits } = button(`task-progress:yes:${ARTIFACT}`);
  const { storage, calls } = bridge({ inspected: { kind: 'progress_share', state: 'awaiting_confirmation' } });
  const applied = [];
  const apply = async (options) => { applied.push(options.request); return { ok: true, kind: 'progress_share', state: 'applied', status: 'in_progress' }; };
  assert.equal(await handleConfirmationInteraction(interaction, config, { storage, apply }), true);
  assert.deepEqual(calls.map(([operation]) => operation), ['confirmation-inspect', 'confirmation-act']);
  assert.deepEqual(Object.keys(applied[0]).sort(), ['actor_id', 'artifact_id', 'event_id', 'guild_id', 'message_id']);
  assert.equal(applied[0].actor_id, '31');
  assert.equal(replies.at(-1), '✅ **已記錄這份進度，目前組長可以查看。**');
  assert.deepEqual(edits.at(-1), { components: [] });
});

test('a failed or timed-out progress apply keeps a retry button and never claims it was or was not recorded', async () => {
  for (const apply of [async () => ({ ok: false, error_code: 'UPSTREAM_UNAVAILABLE' }), async () => ({ ok: false, error_code: 'TIMED_OUT' })]) {
    const { interaction, replies, edits } = button(`task-progress:yes:${ARTIFACT}`);
    const { storage } = bridge({ inspected: { kind: 'progress_share', state: 'awaiting_confirmation' } });
    await handleConfirmationInteraction(interaction, config, { storage, apply });
    assert.match(replies.at(-1), /無法確認進度是否已記錄/);
    assert.doesNotMatch(replies.at(-1), /已確認並記錄|尚未記錄|沒有分享/);
    const retry = edits.at(-1).components[0].components;
    assert.equal(retry.length, 1);
    assert.match(retry[0].data.custom_id, /^task-progress:apply:/);
  }
  // an apply that never returns (Node abort) lands in the neutral catch-all, again without a claim
  const { interaction, replies } = button(`task-progress:yes:${ARTIFACT}`);
  const { storage } = bridge({ inspected: { kind: 'progress_share', state: 'awaiting_confirmation' } });
  await handleConfirmationInteraction(interaction, config, { storage, apply: async () => { throw new Error('aborted'); } });
  assert.match(replies.at(-1), /暫時無法確認處理結果/);
  assert.doesNotMatch(replies.at(-1), /已確認並記錄|尚未記錄/);
});

test('a progress draft only answers its own button family, and settings buttons never confirm it', async () => {
  const noApply = async () => { throw new Error('must not apply'); };
  const wrongFamily = button(`team-confirm:yes:${ARTIFACT}`);
  const first = bridge({ inspected: { kind: 'progress_share', state: 'awaiting_confirmation' } });
  await handleConfirmationInteraction(wrongFamily.interaction, config, { storage: first.storage, apply: noApply });
  assert.deepEqual(first.calls.map(([operation]) => operation), ['confirmation-inspect']);   // never reached confirmation-act
  assert.match(wrongFamily.replies.at(-1), /草稿已失效/);
  const settingsOnProgressButton = button(`task-progress:yes:${ARTIFACT}`);
  const second = bridge({ inspected: { kind: 'team_settings', state: 'awaiting_confirmation' } });
  await handleConfirmationInteraction(settingsOnProgressButton.interaction, config, { storage: second.storage, apply: noApply });
  assert.deepEqual(second.calls.map(([operation]) => operation), ['confirmation-inspect']);
});

test('retrying an already confirmed progress draft applies without a second confirmation', async () => {
  const { interaction, replies } = button(`task-progress:apply:${ARTIFACT}`);
  const { storage, calls } = bridge({ inspected: { kind: 'progress_share', state: 'confirmed' } });
  const apply = async () => ({ ok: true, kind: 'progress_share', state: 'applied', status: 'blocked' });
  await handleConfirmationInteraction(interaction, config, { storage, apply });
  assert.deepEqual(calls.map(([operation]) => operation), ['confirmation-inspect']);
  assert.equal(replies.at(-1), '✅ **已記錄這份進度，目前組長可以查看。**');   // the retry path ends in the same single success text
});

test('cancel never applies, and a confirmed or applied progress draft cannot be cancelled or re-applied', async () => {
  const noApply = async () => { throw new Error('must not apply'); };
  const cancelled = button(`task-progress:no:${ARTIFACT}`);
  const first = bridge({ inspected: { kind: 'progress_share', state: 'awaiting_confirmation' }, act: { state: 'rejected' } });
  await handleConfirmationInteraction(cancelled.interaction, config, { storage: first.storage, apply: noApply });
  assert.match(cancelled.replies.at(-1), /已取消這份草稿/);

  const late = button(`task-progress:no:${ARTIFACT}`);
  const second = bridge({ inspected: { kind: 'progress_share', state: 'confirmed' } });
  await handleConfirmationInteraction(late.interaction, config, { storage: second.storage, apply: noApply });
  assert.match(late.replies.at(-1), /不能用取消草稿修改/);
  assert.deepEqual(second.calls.map(([operation]) => operation), ['confirmation-inspect']);

  const done = button(`task-progress:yes:${ARTIFACT}`);
  const third = bridge({ inspected: { kind: 'progress_share', state: 'applied' } });
  await handleConfirmationInteraction(done.interaction, config, { storage: third.storage, apply: noApply });
  assert.match(done.replies.at(-1), /沒有重複記錄/);
  assert.deepEqual(third.calls.map(([operation]) => operation), ['confirmation-inspect']);
});

test('a settings draft keeps its exact existing flow and wording', async () => {
  const { interaction, replies } = button(`team-confirm:yes:${ARTIFACT}`);
  const { storage } = bridge({ inspected: { kind: 'team_settings', state: 'awaiting_confirmation' } });
  // P51: the backend sends the raw instant AND its team-local display; only the display is ever shown
  const apply = async () => ({ ok: true, state: 'applied', version: 3, effective_at: '2026-01-01T00:00:00.000Z',
                               effective_at_display: '2026/01/01 08:00' });
  await handleConfirmationInteraction(interaction, config, { storage, apply });
  assert.equal(replies.at(-1), '設定已生效為版本 3（2026/01/01 08:00）。');
  assert.ok(!replies.at(-1).includes('T00:00') && !replies.at(-1).includes('Z'));
});

test('a settings apply without a display field never prints the raw instant', async () => {
  const { interaction, replies } = button(`team-confirm:yes:${ARTIFACT}`);
  const { storage } = bridge({ inspected: { kind: 'team_settings', state: 'awaiting_confirmation' } });
  const apply = async () => ({ ok: true, state: 'applied', version: 3, effective_at: '2026-01-01T00:00:00.000Z' });
  await handleConfirmationInteraction(interaction, config, { storage, apply });
  assert.equal(replies.at(-1), '設定已生效為版本 3。');
});

test('a blocked settings apply shows the local sealed_until / expires_at, not the raw instants', async () => {
  const { interaction, replies } = button(`team-confirm:yes:${ARTIFACT}`);
  const { storage } = bridge({ inspected: { kind: 'team_settings', state: 'awaiting_confirmation' } });
  const apply = async () => ({ ok: true, state: 'blocked', sealed_until: '2026-01-01T17:30:00.000Z', expires_at: '2026-01-01T18:00:00.000Z',
                               sealed_until_display: '2026/01/02 01:30', expires_at_display: '2026/01/02 02:00' });
  await handleConfirmationInteraction(interaction, config, { storage, apply });
  const text = replies.at(-1);
  assert.match(text, /摘要區間鎖定至 2026\/01\/02 01:30；草稿到期 2026\/01\/02 02:00。/);
  assert.ok(!text.includes('2026-01-01') && !text.includes('T17:30'));
});

test('re-clicking an already applied settings draft shows the inspected local effective time, never the raw one', async () => {
  const { interaction, replies } = button(`team-confirm:yes:${ARTIFACT}`);
  const noApply = async () => { throw new Error('must not apply'); };
  const { storage, calls } = bridge({ inspected: { kind: 'team_settings', state: 'applied', version: 3,
    effective_at: '2026-01-01T00:00:00.000Z', effective_at_display: '2026/01/01 08:00' } });
  await handleConfirmationInteraction(interaction, config, { storage, apply: noApply });
  assert.equal(replies.at(-1), '這份設定已生效為版本 3（2026/01/01 08:00），沒有重複套用。');
  assert.deepEqual(calls.map(([operation]) => operation), ['confirmation-inspect']);
  const bare = button(`team-confirm:yes:${ARTIFACT}`);
  const raw = bridge({ inspected: { kind: 'team_settings', state: 'applied', version: 3, effective_at: '2026-01-01T00:00:00.000Z' } });
  await handleConfirmationInteraction(bare.interaction, config, { storage: raw.storage, apply: noApply });
  assert.equal(bare.replies.at(-1), '這份設定已生效為版本 3，沒有重複套用。');
});

test('an announcement draft is still only confirmed, never applied here', async () => {
  const { interaction, replies } = button(`team-confirm:yes:${ARTIFACT}`);
  const { storage } = bridge({ inspected: { kind: 'announcement', state: 'awaiting_confirmation' } });
  const apply = async () => { throw new Error('must not apply'); };
  await handleConfirmationInteraction(interaction, config, { storage, apply });
  assert.match(replies.at(-1), /已確認這份指定版本/);
});

test('a button outside the owner DM is refused before any storage call', async () => {
  const { interaction, replies } = button(`task-progress:yes:${ARTIFACT}`, { guildId: '10' });
  const { storage, calls } = bridge({ inspected: { kind: 'progress_share', state: 'awaiting_confirmation' } });
  await handleConfirmationInteraction(interaction, config, { storage, apply: async () => { throw new Error('must not apply'); } });
  assert.equal(calls.length, 0);
  assert.match(replies.at(-1), /私訊/);
});
