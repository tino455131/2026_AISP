import { ChannelType } from 'discord.js';
import { readSourceAccess } from './replies.js';

export function accessResult(decision, errorCode = null, ids = []) {
  if (!Array.isArray(ids) || ids.some(id => typeof id !== 'string' || !id)) throw new Error('Invalid source set');
  const authorized = Object.freeze([...new Set(ids)].sort());
  if (!['allow', 'deny', 'unknown'].includes(decision)
      || (decision === 'allow' ? errorCode !== null || !authorized.length : !errorCode || authorized.length)) {
    throw new Error('Invalid source access contract');
  }
  if ((decision === 'unknown' && errorCode !== 'PERMISSION_UNVERIFIED')
      || (decision === 'deny' && !['ACCESS_DENIED_USER','SOURCE_UNAVAILABLE_BOT','INVALID_EVIDENCE'].includes(errorCode))) {
    throw new Error('Decision/error mismatch');
  }
  return Object.freeze({ decision, error_code: errorCode, authorized_source_ids: authorized });
}

const messageTypes = new Set([ChannelType.GuildText, ChannelType.GuildAnnouncement,
  ChannelType.GuildVoice, ChannelType.GuildStageVoice, ChannelType.AnnouncementThread,
  ChannelType.PublicThread, ChannelType.PrivateThread]);

/** All-or-nothing, content-free proof for one actual human and the connected bot. */
export async function authorizeSourceSet(guild, sources, memberId, botId) {
  if (!guild?.id || !sources?.length || !memberId || !botId
      || sources.some(s => typeof s.id !== 'string' || !s.id || !/^\d+$/.test(s.channel_id))) {
    return accessResult('deny', 'INVALID_EVIDENCE');
  }
  try {
    // Refresh owner and role definitions, not just member role IDs or channel overwrites.
    const fresh = await guild.fetch();
    if (fresh.id !== guild.id) return accessResult('unknown', 'PERMISSION_UNVERIFIED');
    await fresh.roles.fetch();
    for (const source of sources) {
      for (const [userId, isBot] of [[botId, true], [memberId, false]]) {
        const result = await readSourceAccess(fresh, source.channel_id, userId);
        if (result.decision !== 'allow') {
          if (!isBot && result.error_origin === 'source') return accessResult('unknown', 'PERMISSION_UNVERIFIED');
          return accessResult(result.decision === 'deny' ? 'deny' : 'unknown',
            result.decision === 'deny' ? (isBot ? 'SOURCE_UNAVAILABLE_BOT' : 'ACCESS_DENIED_USER') : 'PERMISSION_UNVERIFIED');
        }
        if (result.channel?.id !== source.channel_id || result.channel.guildId !== fresh.id
            || !messageTypes.has(result.channel.type) || result.member?.id !== userId
            || result.member.guild?.id !== fresh.id || result.member.user?.bot !== isBot) {
          return accessResult('unknown', 'PERMISSION_UNVERIFIED');
        }
      }
    }
    return accessResult('allow', null, sources.map(s => s.id));
  } catch {
    return accessResult('unknown', 'PERMISSION_UNVERIFIED');
  }
}

/** Service work checks the connected bot, without inventing a human requester. */
export async function authorizeServiceSources(guild, sources, botId) {
  if (!guild?.id || !botId || !sources?.length
      || sources.some(s => typeof s.id !== 'string' || !s.id || !/^\d+$/.test(s.channel_id))) {
    return accessResult('deny', 'INVALID_EVIDENCE');
  }
  try {
    const fresh = await guild.fetch();
    if (fresh.id !== guild.id) return accessResult('unknown', 'PERMISSION_UNVERIFIED');
    await fresh.roles.fetch();
    for (const source of sources) {
      const result = await readSourceAccess(fresh, source.channel_id, botId);
      if (result.decision !== 'allow') return accessResult(result.decision,
        result.decision === 'deny' ? 'SOURCE_UNAVAILABLE_BOT' : 'PERMISSION_UNVERIFIED');
      if (result.channel?.id !== source.channel_id || result.channel.guildId !== fresh.id
          || !messageTypes.has(result.channel.type) || result.member?.id !== botId
          || result.member.guild?.id !== fresh.id || result.member.user?.bot !== true) {
        return accessResult('unknown', 'PERMISSION_UNVERIFIED');
      }
    }
    return accessResult('allow', null, sources.map(s => s.id));
  } catch {
    return accessResult('unknown', 'PERMISSION_UNVERIFIED');
  }
}
