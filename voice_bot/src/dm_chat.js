import { ChannelType,MessageReferenceType } from 'discord.js';
import { runDmAsk, runStorage } from './ingest.js';
import { deliverQueued, deliveryPendingText } from './outbox.js';
import { listPendingDrafts } from './confirmation.js';
import { typingPresence } from './typing_presence.js';
import { handleAskReply, isAskMessage } from './question_ask.js';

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

async function processDmMessage(message, config, {
  ask = runDmAsk, deliver = deliverQueued, bind = bindDmTeam, pending = listPendingDrafts, typing = typingPresence, askReply = handleAskReply,
} = {}) {
  if (message.guildId || message.channel?.type !== ChannelType.DM || message.author?.bot || message.webhookId) return false;
  const reply = content => message.reply({ content, allowedMentions: noPings });
  if (typeof message.content !== 'string' || !message.content.trim() || message.content.length > 1000) {
    await reply('請輸入 1–1000 字元的團隊協作問題。'); return true;
  }
  // Accepted DM turn: typing until the answer and previews are delivered (body intentionally not re-indented).
  const lease = typing.begin(message.channel, message.channelId);
  try {
  const team = await bind(message, config);
  if (team.status !== 'bound') {
    await reply(team.status === 'ambiguous' ? '你有多個可能的團隊；目前無法唯一綁定，請管理者設定明確的 DM 團隊範圍。'
      : team.status === 'denied' ? denied : unavailable);
    return true;
  }
  const channels = [...new Set([...message.content.matchAll(/<#([1-9]\d*)>/g)].map(match => match[1]))];
  if (channels.length > 1) { await reply('請每次明確選擇一個來源頻道；這次尚未讀取任何專案資料。'); return true; }
  let persisted = false;
  try {
    let settingsReply, inquiryReply;
    if(message.reference?.messageId && message.reference.type!==MessageReferenceType.Forward) {
      if(message.reference.channelId!==message.channelId){await reply('無法確認回覆對象，尚未更新草稿。');return true;}
      let timer;
      const original=await Promise.race([message.fetchReference().catch(()=>null),new Promise(resolve=>{timer=setTimeout(()=>resolve(null),5000);timer.unref();})]).finally(()=>clearTimeout(timer));
      if(!original||original.id!==message.reference.messageId||original.channelId!==message.channelId){await reply('無法確認回覆對象，尚未更新草稿。');return true;}
      if(original.author?.id===message.client.user.id) {
        // P62: a Reply to a delivered meeting-question ask message belongs to the ask flow ONLY: it is never passed to the ordinary
        // DM / settings flow, chat memory or any model (a matched message fails closed, nothing is shared without the member's click).
        // Only a message that carries the structural ask marker (a `qask:` button) comes here; team-confirm / task-progress / unmarked messages
        // keep their exact previous path and are never inspected.
        if(isAskMessage(original)) {
          const asked=await askReply(message,original,team.guildId,config);
          if(asked.deliveryId) {
            const preview=await deliver(message.client,{...config,guildId:team.guildId},{deliveryId:asked.deliveryId});
            const previewNotice=deliveryPendingText(preview);
            if(previewNotice)await reply(previewNotice);
          } else await reply(asked.notice);
          return true;
        }
        // Settings drafts keep their own reply id; any OTHER message of this bot is passed as a separate, UNVERIFIED candidate
        // that the Python side checks against its own delivery receipts (it never becomes a settings reply).
        if(original.components?.some(row=>row.components?.some(button=>button.customId?.startsWith('team-confirm:'))))settingsReply=original.id;
        else inquiryReply=original.id;
      }
    }
    const result = await ask({ python: config.readerPython, repoRoot: config.repoRoot, botDb: config.botDb,
      signal: AbortSignal.timeout(60000), request: {
        guild_id: team.guildId, member_id: message.author.id, dm_channel_id: message.channelId,
        event_key: `message:${message.id}`, bot_user_id: message.client.user.id, question: message.content,
        ...(channels.length ? { source_channel_id: channels[0] } : {}),
        ...(settingsReply ? { reply_to_message_id: settingsReply } : {}),
        ...(inquiryReply ? { inquiry_reply_message_id: inquiryReply } : {}),
      } });
    if (!result?.ok) {
      await reply(result?.error_code === 'ROLE_REQUIRED' ? denied
        : result?.error_code === 'CONVERSATION_BUSY' ? '上一則對話仍在處理，請等 Bot 回覆後再傳；這則尚未套用設定。'
        : result?.error_code === 'CONVERSATION_STALE' ? '這次處理的對話版本已失效，請查看最新草稿後再繼續；尚未套用這次變更。'
        : result?.error_code === 'SETTINGS_DRAFT_STALE' ? '這份設定草稿已失效或不是目前版本；尚未更新設定，請重新查看待確認草稿。'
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
    // P50: the model's structured native choice (validated and echoed by the backend) asks for the trusted listing of this
    // member's pending drafts. No message text is checked here; listing never confirms or cancels anything.
    if(result.review_pending===true)await pending(message,{...config,guildId:team.guildId});
  } catch (error) {
    console.error('[DM] 無法處理訊息：', error.name);
    await reply(persisted ? deliveryPendingText('unavailable') : unavailable);
  }
  return true;
  } finally { lease.release(); }
}

// Serialize ordinary DM turns through delivery of their preview, not just the
// model call. DB leases provide the separate cross-process/crash protection.
const dmQueues = new WeakMap();
export async function handleDmMessage(message, config, dependencies = {}) {
  if (message.guildId || message.channel?.type !== ChannelType.DM || message.author?.bot || message.webhookId) return false;
  let queues = dmQueues.get(message.client);
  if (!queues) { queues = new Map(); dmQueues.set(message.client, queues); }
  const key = `${message.channelId}:${message.author.id}`;
  let entry = queues.get(key);
  if (!entry) { entry = { tail: Promise.resolve(), count: 0 }; queues.set(key, entry); }
  if (entry.count >= 8) {
    await message.reply({ content: '待處理訊息較多，請等 Bot 回覆後再傳送下一段。', allowedMentions: noPings });
    return true;
  }
  entry.count++;
  const work = entry.tail.catch(() => {}).then(() => processDmMessage(message, config, dependencies));
  entry.tail = work;
  try { return await work; }
  finally { if (--entry.count === 0) queues.delete(key); }
}

export async function handleDmChange(message, config, kind, { storage = runStorage } = {}) {
  if (message.guildId || message.channel?.type !== ChannelType.DM) return false;
  if (kind === 'edited' && message.author?.id && message.author.id === message.client?.user?.id) return false;
  const owner = message.author && !message.author.bot ? message.author.id : message.channel.recipient?.id;
  let failed = false;
  for (const guildId of new Set(config.dmGuildIds ?? [config.guildId])) {
    try {
      const result = await storage({ python: config.readerPython, repoRoot: config.repoRoot, botDb: config.botDb,
        operation: 'dm-change', request: { guild_id: guildId, dm_channel_id: message.channelId,
          message_id: message.id, kind, ...(owner ? { owner_user_id: owner } : {}) } });
      if (!result?.ok) failed = true;
    } catch { failed = true; }
  }
  if (failed) throw new Error('Could not invalidate DM context');
  return true;
}
