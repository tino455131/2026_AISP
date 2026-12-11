import { ChannelType,MessageReferenceType } from 'discord.js';
import { runDmAsk } from './ingest.js';
import { deliverQueued, deliveryPendingText } from './outbox.js';
import { handlePendingMessage } from './confirmation.js';

const noPings = { parse: [], repliedUser: false };
const denied = '無法確認你是已設定團隊的現任成員，請聯絡管理者。';
const unavailable = '暫時無法確認團隊資格或來源權限，請稍後再試。';

/** A server is selected from configured deployments plus fresh membership, never message text. */
export async function bindDmTeam(message, config) {
  const ids = [...new Set(config.dmGuildIds ?? [config.guildId])];
  const allowed = [];
  let unknown = false;
  for (const id of ids) {
    if (typeof id !== 'string' || !/^\d+$/.test(id)) return { status: 'unknown' };
    try {
      const guild = await message.client.guilds.fetch({ guild: id, force: true });
      const member = await guild.members.fetch({ user: message.author.id, force: true });
      if (guild.id !== id || member?.id !== message.author.id || member.guild?.id !== id || member.user?.bot !== false) {
        unknown = true; continue;
      }
      allowed.push(id);
    } catch (error) {
      if (error.code !== 10007) unknown = true;
    }
  }
  if (unknown) return { status: 'unknown' };
  return allowed.length === 1 ? { status: 'bound', guildId: allowed[0] }
    : { status: allowed.length ? 'ambiguous' : 'denied' };
}

export async function handleDmMessage(message, config, {
  ask = runDmAsk, deliver = deliverQueued, bind = bindDmTeam, pending = handlePendingMessage,
} = {}) {
  if (message.guildId || message.channel?.type !== ChannelType.DM || message.author?.bot || message.webhookId) return false;
  const reply = content => message.reply({ content, allowedMentions: noPings });
  if (typeof message.content !== 'string' || !message.content.trim() || message.content.length > 1000) {
    await reply('請輸入 1–1000 字元的團隊協作問題。'); return true;
  }
  const team = await bind(message, config);
  if (team.status !== 'bound') {
    await reply(team.status === 'ambiguous' ? '你有多個可能的團隊；目前無法唯一綁定，請管理者設定明確的 DM 團隊範圍。'
      : team.status === 'denied' ? denied : unavailable);
    return true;
  }
  if(await pending(message,{...config,guildId:team.guildId}))return true;
  const channels = [...new Set([...message.content.matchAll(/<#([1-9]\d*)>/g)].map(match => match[1]))];
  if (channels.length > 1) { await reply('請每次明確選擇一個來源頻道；這次尚未讀取任何專案資料。'); return true; }
  let persisted = false;
  try {
    let settingsReply;
    if(message.reference?.messageId && message.reference.type!==MessageReferenceType.Forward) {
      if(message.reference.channelId!==message.channelId){await reply('無法確認回覆對象，尚未更新草稿。');return true;}
      let timer;
      const original=await Promise.race([message.fetchReference().catch(()=>null),new Promise(resolve=>{timer=setTimeout(()=>resolve(null),5000);timer.unref();})]).finally(()=>clearTimeout(timer));
      if(!original||original.id!==message.reference.messageId||original.channelId!==message.channelId){await reply('無法確認回覆對象，尚未更新草稿。');return true;}
      if(original.author?.id===message.client.user.id && original.components?.some(row=>row.components?.some(button=>button.customId?.startsWith('team-confirm:'))))settingsReply=original.id;
    }
    const result = await ask({ python: config.readerPython, repoRoot: config.repoRoot, botDb: config.botDb,
      signal: AbortSignal.timeout(60000), request: {
        guild_id: team.guildId, member_id: message.author.id, dm_channel_id: message.channelId,
        event_key: `message:${message.id}`, bot_user_id: message.client.user.id, question: message.content,
        ...(channels.length ? { source_channel_id: channels[0] } : {}),
        ...(settingsReply ? { reply_to_message_id: settingsReply } : {}),
      } });
    if (!result?.ok) {
      await reply(result?.error_code === 'ROLE_REQUIRED' ? denied
        : result?.error_code === 'SETTINGS_DRAFT_STALE' ? '你回覆的設定草稿已失效或不是目前版本；尚未更新設定，請重新查看待確認草稿。'
        : result?.error_code === 'ACCESS_DENIED_USER' ? '你沒有讀取指定來源頻道的權限。'
        : result?.error_code === 'SOURCE_UNAVAILABLE_BOT' ? 'Bot 沒有讀取指定來源頻道的權限。'
        : result?.error_code === 'INVALID_EVIDENCE' && channels.length === 1 ? '找不到此來源頻道或尚未記錄；請確認頻道選擇或聯絡管理者。'
        : result?.error_code === 'OUTSIDE_CHANNEL' ? '請在私訊中明確提及一個來源頻道（例如 #demo），再提出問題。'
        : unavailable);
      return true;
    }
    persisted = !!result.delivery_id;
    // Reconfirm membership before attempting delivery; source ACL is checked by outbox.
    const latest = await bind(message, config);
    if (latest.status !== 'bound' || latest.guildId !== team.guildId) { await reply('回答已保存並排隊，目前尚未確認可私訊交付。'); return true; }
    if (!result.delivery_id) { await reply(unavailable); return true; }
    const sent = await deliver(message.client, { ...config, guildId: team.guildId }, { deliveryId: result.delivery_id });
    const notice = deliveryPendingText(sent);
    if (notice) await reply(notice);
    for(const deliveryId of result.workflow_delivery_ids??[]) {
      const preview=await deliver(message.client,{...config,guildId:team.guildId},{deliveryId});
      const previewNotice=deliveryPendingText(preview);
      if(previewNotice)await reply(previewNotice);
    }
  } catch (error) {
    console.error('[DM] 無法處理訊息：', error.name);
    await reply(persisted ? deliveryPendingText('unavailable') : unavailable);
  }
  return true;
}
