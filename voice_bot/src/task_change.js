import { ChannelType } from 'discord.js';
import { runStorage } from './ingest.js';
import { authorizeSourceSet } from './source_access.js';

// P53: the leader's decision on a delivered task-change preview (channel buttons `task-change:(yes|no):<proposal id>`).
// This layer never reads message text and decides nothing: it proves Discord facts (who clicked, which message, live access to
// EXACTLY the sealed sources for the clicker, the bot and - when the backend asks - the task owner) and hands them to the
// storage bridge, whose single transaction verifies the seal, the ACKed message, the leader epoch and applies or records.
const noPings = { parse: [], repliedUser: false };
const ID = /^task-change:(yes|no):([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/;
const invalid = '這則變更提案已失效、資料不符或不是可處理的版本；任務沒有修改。';
const unverified = '目前無法確認來源權限；沒有套用或拒絕任何變更。';
const call = (config, storage, operation, request) => storage({ python: config.readerPython, repoRoot: config.repoRoot, botDb: config.botDb, operation, request });

export function parseTaskChangeId(customId) {
  const match = ID.exec(typeof customId === 'string' ? customId : '');
  return match ? { action: match[1], proposalId: match[2] } : null;
}

async function memberGuild(client, config, actor) {
  const guild = await client.guilds.fetch({ guild: config.guildId, force: true });
  const member = await guild.members.fetch({ user: actor, force: true });
  if (guild.id !== config.guildId || member?.id !== actor || member.guild?.id !== guild.id || member.user?.bot !== false) throw new Error('Unverified member');
  return guild;
}

/** Returns false for any button that is not ours; true once handled (always answered ephemerally, never pinging). */
export async function handleTaskChangeInteraction(interaction, config, { storage = runStorage, authorize = authorizeSourceSet } = {}) {
  if (!interaction.isButton() || !String(interaction.customId ?? '').startsWith('task-change:')) return false;
  const parsed = parseTaskChangeId(interaction.customId);
  const inGuild = interaction.guildId === config.guildId && interaction.channelId && interaction.channel?.type !== ChannelType.DM;
  if (!parsed || !inGuild) {
    await interaction.reply({ content: invalid, flags: 64, allowedMentions: noPings }).catch(() => {});
    return true;
  }
  try { await interaction.deferReply({ flags: 64 }); } catch { return true; }
  const reply = (content) => interaction.editReply({ content, allowedMentions: noPings });
  const clearButtons = () => Promise.resolve(interaction.message.edit?.({ components: [] })).catch(() => {});
  const terminal = (state) => ['applied', 'rejected', 'expired', 'stale', 'stale_leader'].includes(state);
  let acted = false;
  try {
    const botId = interaction.client.user.id;
    if (interaction.message?.author?.id !== botId) { await reply(invalid); return true; }
    const actor = interaction.user.id;
    const guild = await memberGuild(interaction.client, config, actor);
    const base = { guild_id: config.guildId, actor_id: actor, proposal_id: parsed.proposalId, message_id: interaction.message.id, channel_id: interaction.channelId };
    const inspected = await call(config, storage, 'task-change-inspect', base);
    if (!inspected.ok) { await reply(invalid); return true; }
    const seen = inspected.data;
    if (seen.state !== 'open') {
      if (terminal(seen.state)) await clearButtons();
      await reply(seen.message);
      return true;
    }
    // fresh live proof, all-or-nothing, over EXACTLY the sealed sources: the clicking leader and the bot
    const sources = seen.sources;
    const access = await authorize(guild, sources, actor, botId);
    if (access.decision !== 'allow') { await reply(unverified); return true; }
    let ownerAccess = null;
    let ownerChecked = [];
    if (seen.owner_check) {
      // the new owner (reassign) / the current owner (lineage grew) must also still reach every one of those sources
      const owner = await authorize(guild, sources, seen.owner_check, botId);
      ownerAccess = owner.decision;
      ownerChecked = sources.map((s) => s.id).sort();
    }
    acted = true;
    const result = await call(config, storage, 'task-change-act', { ...base, event_id: interaction.id, action: parsed.action, binding: seen.binding,
      authorized_source_ids: [...access.authorized_source_ids], owner_access: ownerAccess, owner_checked_source_ids: ownerChecked });
    if (!result.ok) { await reply(invalid); return true; }          // a typed refusal rolled back: nothing was applied or decided
    if (terminal(result.data.state)) await clearButtons();
    await reply(result.data.message);
  } catch {
    // after the act call started the outcome may exist: never claim either way; a second press only replays the recorded decision
    await reply(acted ? '暫時無法確認處理結果；請稍後再按一次（不會重複套用），或查看任務目前狀態。' : unverified).catch(() => {});
  }
  return true;
}
