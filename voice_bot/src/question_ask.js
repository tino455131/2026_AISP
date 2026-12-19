import { runStorage } from './ingest.js';
import { authorizeSourceSet } from './source_access.js';

// P62: the Discord side of a proactive meeting-question ask. This layer never reads or judges any message text and decides nothing:
// it proves Discord facts (who clicked / replied, which ACKed bot message, FRESH member + source access of that person and of the bot)
// and hands them to the storage bridge (`ask-inspect`, `ask-reply`, `ask-act`), whose transaction verifies the seal, the ACKed message,
// the recipient, the leader epoch, the question version and the exact rendered text before it writes anything.
const noPings = { parse: [], repliedUser: false };
const ID = /^qask:(share|cancel|resolve|dismiss|decline|defer|publish):(prompt|preview|forward|leader|consent):(\d{1,4}):([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/;
const invalid = '這個問題已失效、資料不符或不是可處理的版本；沒有任何動作。';
const unverified = '目前無法確認你的成員資格或來源權限；沒有任何動作，也沒有分享任何內容。';
const unavailable = '暫時無法處理這則訊息；沒有分享任何內容。請稍後再試。';
const unknown = '這則訊息目前無法確認（可能還沒送達完成或已失效）；沒有分享任何內容，請稍後再試。';
const KEEP_BUTTONS = ['denied', 'not_allowed'];     // every other outcome is final for this message: its buttons are DISABLED (kept as the ask marker)

const call = (config, storage, operation, request) => storage({ python: config.readerPython, repoRoot: config.repoRoot, botDb: config.botDb, operation, request });

export function parseQuestionAskId(customId) {
  const match = ID.exec(typeof customId === 'string' ? customId : '');
  return match ? { action: match[1], role: match[2], draftNo: Number(match[3]), askId: match[4] } : null;
}

async function memberGuild(client, guildId, actor) {
  const guild = await client.guilds.fetch({ guild: guildId, force: true });
  const member = await guild.members.fetch({ user: actor, force: true });
  if (guild.id !== guildId || member?.id !== actor || member.guild?.id !== guild.id || member.user?.bot !== false) throw new Error('Unverified member');
  return guild;
}

/** The positive STRUCTURAL marker of an ask message: one of its components carries a `qask:` custom id (never label text). Every ask message
 *  of the bot has one (the prompt carries its `decline` button); buttons are disabled, never removed, so the marker outlives the decision. */
export function isAskMessage(original) {
  return Boolean(original?.components?.some((row) => row.components?.some((button) => String(button.customId ?? '').startsWith('qask:'))));
}

/** A Discord Reply in a DM to ONE MARKED ask message (the caller checks `isAskMessage`; a team-confirm / task-progress / unmarked message never
 *  comes here). -> { handled:true, deliveryId } (the exact-text preview to send to the member) or { handled:true, notice } (a fixed text). A
 *  marked message is NEVER handed to the ordinary DM / settings flow: an unknown, unACKed, duplicated or stale one fails closed (nothing is
 *  shared, nothing reaches chat memory or a model). */
export async function handleAskReply(message, original, guildId, config, { storage = runStorage, authorize = authorizeSourceSet } = {}) {
  try {
    const botId = message.client.user.id;
    const actor = message.author.id;
    const inspected = await call(config, storage, 'ask-inspect', { guild_id: guildId, actor_id: actor, message_id: original.id });
    if (!inspected?.ok) return { handled: true, notice: unavailable };
    if (inspected.data?.state !== 'ask') return { handled: true, notice: unknown };
    const guild = await memberGuild(message.client, guildId, actor);
    const access = await authorize(guild, inspected.data.sources, actor, botId);
    if (access.decision !== 'allow') return { handled: true, notice: unverified };
    const result = await call(config, storage, 'ask-reply', { guild_id: guildId, actor_id: actor, dm_channel_id: message.channelId,
      message_id: message.id, reference_id: original.id, content: message.content, authorized_source_ids: [...access.authorized_source_ids] });
    if (!result?.ok) return { handled: true, notice: unavailable };
    if (result.data?.state === 'previewed' && typeof result.data.delivery_id === 'string') return { handled: true, deliveryId: result.data.delivery_id };
    return { handled: true, notice: typeof result.data?.message === 'string' ? result.data.message : unavailable };
  } catch {
    return { handled: true, notice: unavailable };
  }
}

/** Returns false for any button that is not ours; true once handled (always answered ephemerally, never pinging). */
export async function handleQuestionAskInteraction(interaction, config, { storage = runStorage, authorize = authorizeSourceSet } = {}) {
  if (!interaction.isButton() || !String(interaction.customId ?? '').startsWith('qask:')) return false;
  const parsed = parseQuestionAskId(interaction.customId);
  if (!parsed || interaction.guildId) {          // the ask buttons live in DMs only
    await interaction.reply({ content: invalid, flags: 64, allowedMentions: noPings }).catch(() => {});
    return true;
  }
  try { await interaction.deferReply({ flags: 64 }); } catch { return true; }
  const reply = (content) => interaction.editReply({ content, allowedMentions: noPings });
  const disableButtons = () => Promise.resolve(interaction.message.edit?.({
    components: (interaction.message.components ?? []).map((row) => ({ type: 1, components: row.components.map((button) => ({
      type: 2, style: button.style, label: button.label, custom_id: button.customId, disabled: true })) })),
  })).catch(() => {});
  let acted = false;
  try {
    const botId = interaction.client.user.id;
    if (interaction.message?.author?.id !== botId) { await reply(invalid); return true; }
    const actor = interaction.user.id;
    let found = null;
    for (const guildId of new Set(config.dmGuildIds ?? [config.guildId])) {
      let guild;
      try { guild = await memberGuild(interaction.client, guildId, actor); } catch { continue; }
      const inspected = await call(config, storage, 'ask-inspect', { guild_id: guildId, actor_id: actor, message_id: interaction.message.id });
      if (inspected?.ok && inspected.data?.state === 'ask' && inspected.data.role === parsed.role) { found = { guildId, guild, seen: inspected.data }; break; }
    }
    if (!found) { await reply(invalid); return true; }
    const access = await authorize(found.guild, found.seen.sources, actor, botId);   // fresh live proof: the clicker and the bot
    if (access.decision !== 'allow') { await reply(unverified); return true; }
    acted = true;
    const result = await call(config, storage, 'ask-act', { guild_id: found.guildId, actor_id: actor, ask_id: parsed.askId, role: parsed.role,
      draft_no: parsed.draftNo, message_id: interaction.message.id, event_id: interaction.id, action: parsed.action,
      authorized_source_ids: [...access.authorized_source_ids] });
    if (!result?.ok) { await reply(invalid); return true; }        // a typed refusal rolled back: nothing was decided or sent
    if (!KEEP_BUTTONS.includes(result.data.state)) await disableButtons();
    await reply(result.data.message);
  } catch {
    // after the act call started the outcome may exist: never claim either way; a second press only replays the recorded decision
    await reply(acted ? '暫時無法確認處理結果；請稍後再按一次（不會重複處理）。' : unverified).catch(() => {});
  }
  return true;
}
