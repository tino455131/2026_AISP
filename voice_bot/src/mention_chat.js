import { AttachmentBuilder, MessageReferenceType, MessageType } from 'discord.js';

import { getReadableChannel } from './channel_summary.js';
import { runChannelAsk } from './ingest.js';
import { deliverQueued, deliveryPendingText } from './outbox.js';
import { checkAudienceDecision } from './replies.js';
import { typingPresence } from './typing_presence.js';

const MAX_QUESTION_LENGTH = 1000;
const noPings = { parse: [], repliedUser: false };
const messages = {
  ACCESS_DENIED_USER: '你沒有讀取目前頻道歷史訊息的權限。',
  SOURCE_UNAVAILABLE_BOT: 'Bot 沒有讀取目前頻道歷史訊息的權限。',
  PERMISSION_UNVERIFIED: '暫時無法確認你和 Bot 都有來源頻道權限，請稍後再試。',
  OUTSIDE_CHANNEL: '只能查詢你目前所在頻道的紀錄。',
  NO_HISTORY: '目前頻道還沒有可用的文字紀錄。',
  CONFIGURATION: '問答尚未設定 OpenAI，請聯絡管理員。',
  UPSTREAM_UNAVAILABLE: '暫時無法取得 AI 回覆，請稍後再試。',
  TIMED_OUT: 'AI 回覆逾時，請稍後再試或縮短問題。',
  // Node cannot tell whether the Python child had already written (e.g. a task assignment): no retry advice.
  HARD_ABORT: 'AI 回覆逾時，這次處理的結果無法確認。若你剛才是在指派任務，請先向管理者確認是否已建立；若是改派、改期限、取消或重新開啟任務，請先列出任務查看目前狀態；若是開始或結束文字會議，請先確認這裡目前是否有進行中的會議。不要立刻重複送出。',
  // a text-meeting start/end may already be committed although the reply could not be prepared: no retry advice
  MEETING_OUTCOME_UNCONFIRMED: '這次文字會議的開始或結束，處理結果目前無法確認，我沒有重送。請先確認這裡目前是否有進行中的會議，不要立刻重複送出。',
  // a task CHANGE (update_task) may already be committed although the reply could not be prepared: no retry advice
  TASK_CHANGE_UNCONFIRMED: '這則任務異動（改派、改期限、取消或重新開啟）的處理結果目前無法確認，我沒有重送。請先列出該任務查看目前狀態，確認異動是否已生效，不要立刻重複送出。',
  // Python knows the assignment may exist but could not prepare the reply: same no-retry guidance, no task data.
  TASK_OUTCOME_UNCONFIRMED: '這則指派的處理結果目前無法確認，我沒有重送。請先向管理者確認這項任務是否已建立，不要立刻重複指派。',
  HISTORY_CHANGED: '頻道內容剛有變動，這次回答已停止，請重新提問。',
  ROLE_REQUIRED: '目前無法確認你的正式團隊資格，請稍後再試或聯絡管理者。',
  INVALID_EVIDENCE: '來源紀錄目前不可用，請稍後重新提問。',
  PTC_UNSUPPORTED: '目前模型或 SDK 不支援設定的 PTC 模式，請聯絡管理者。',
  PTC_UNVERIFIED: '目前無法確認 PTC 服務可用；已停止，沒有自動改用其他呼叫模式。',
  PTC_PROTOCOL_ERROR: 'PTC 回傳不完整或超出執行限制，這次處理已停止。',
};

/** null means no explicit mention; an empty string means a mention without a question. */
export function extractMentionQuestion(message, botId) {
  if (!/^\d+$/.test(botId) || typeof message.content !== 'string' || !message.mentions?.users?.has(botId)) {
    return null;
  }
  const mention = new RegExp(`<@!?${botId}>`, 'g');
  // Reply notifications can populate mentions without a literal @Bot in the message.
  if (!mention.test(message.content)) return null;
  return message.content.replace(mention, '').trim();
}

/** Verify the referenced author without relying on whether reply notifications are enabled. */
export async function isReplyToBot(message, botId, { timeoutMs = 5_000 } = {}) {
  const reference = message.reference;
  if (!/^\d+$/.test(botId) || !message.guildId || message.type !== MessageType.Reply || !reference?.messageId
    || reference.type === MessageReferenceType.Forward || reference.channelId !== message.channelId
    || (reference.guildId && reference.guildId !== message.guildId)) {
    return false;
  }

  let timer;
  try {
    const original = await Promise.race([
      message.fetchReference(),
      new Promise((resolve) => {
        timer = setTimeout(() => resolve(null), timeoutMs);
        timer.unref();
      }),
    ]);
    return Boolean(original && original.id === reference.messageId && original.guildId === message.guildId
      && original.channelId === message.channelId && original.author?.id === botId);
  } catch {
    // Deleted messages, missing access and failed lookups do not authorize a conversation.
    return false;
  } finally {
    clearTimeout(timer);
  }
}

/** One public, same-channel mention or reply. Slash interactions keep their private adapter. */
export async function handleMentionMessage(
  message, config, ask = runChannelAsk, { timeoutMs = 60_000, access = getReadableChannel, deliver = deliverQueued, deliveryAudience = checkAudienceDecision, typing = typingPresence } = {},
) {
  if (!message.guildId || message.guildId !== config.guildId || message.author?.bot || message.webhookId) {
    return false;
  }
  const botId = message.client.user?.id;
  let question = extractMentionQuestion(message, botId);
  if (question === null) {
    if (typeof message.content !== 'string' || !(await isReplyToBot(message, botId))) return false;
    question = message.content.trim();
  }

  if (!question || question.length > MAX_QUESTION_LENGTH) {
    await message.reply({
      content: question ? `問題請控制在 ${MAX_QUESTION_LENGTH} 字元以內，再傳送問題。` : '我可以幫你什麼? 請在訊息裡 @Bot，或回覆我的訊息並附上問題。',
      allowedMentions: noPings,
    });
    return true;
  }

  // Accepted turn (explicit mention or verified reply to the bot): show typing until the answer is delivered.
  const lease = typing.begin(message.channel, message.channelId);
  try { // (body intentionally not re-indented to keep this change small)
  let privateDelivery = false;
  if (message.id) {
    privateDelivery = (await deliveryAudience({ guild: message.guild, channelId: message.channelId, user: message.author })) !== 'allow';
    if (privateDelivery) await message.reply({ content: '目前無法確認公開回覆的受眾權限，將嘗試以私訊交付回答。', allowedMentions: noPings });
  }
  const signal = AbortSignal.timeout(timeoutMs);
  let onTimeout;
  const timedOut = new Promise((_, reject) => {
    onTimeout = () => reject(signal.reason);
    signal.addEventListener('abort', onTimeout, { once: true });
  });
  let reply;
  let persisted = false;
  try {
    const result = await Promise.race([ask({
      python: config.readerPython,
      repoRoot: config.repoRoot,
      botDb: config.botDb,
      request: {
        question,
        guild_id: message.guildId,
        channel_id: message.channelId,
        member_id: message.author.id,
        ...(message.id ? {
          event_key: `message:${message.id}`, message_id: message.id, bot_user_id: botId,
          private: privateDelivery, transport: privateDelivery ? 'dm' : 'reply',
          reply_to_message_id: message.reference?.messageId,
          source_kind: message.channel?.isThread?.() ? (message.channel.type === 12 ? 'private_thread' : 'public_thread') : 'text_channel',
          parent_channel_id: message.channel?.parentId,
          // P28: the trusted app tells Python that the durable meeting-summary worker is running (config, never the model)
          ...(config.meetingSummary?.enabled === true ? { meeting_summary: true } : {}),
        } : {}),
      },
      signal,
    }), timedOut]);

    if (!result?.ok) {
      const code = result?.error_code;
      if (code === 'STALE_JOB') return true;
      reply = { content: Object.hasOwn(messages, code) ? messages[code] : messages.UPSTREAM_UNAVAILABLE };
    } else if (result.delivery_id) {
      persisted = true;
      const delivered = await deliver(message.client, config, { deliveryId: result.delivery_id });
      const notice = deliveryPendingText(delivered);
      if (notice) await message.reply({ content: notice, allowedMentions: noPings });
      return true;
    } else if (typeof result.text !== 'string' || !result.text.trim() || typeof result.used_channel_history !== 'boolean') {
      reply = { content: messages.UPSTREAM_UNAVAILABLE };
    } else if (result.used_channel_history && !(await Promise.race([access({
      guild: message.guild,
      channelId: message.channelId,
      user: message.author,
      client: message.client,
    }).catch(() => null), timedOut]))) {
      reply = { content: messages.PERMISSION_UNVERIFIED };
    } else if (result.text.length <= 2000) {
      reply = { content: result.text };
    } else {
      reply = {
        content: '完整回答請見附件。',
        files: [new AttachmentBuilder(Buffer.from(result.text, 'utf-8'), { name: 'ai-answer.md' })],
      };
    }
  } catch (error) {
    if (!signal.aborted) console.error('[提及問答] 執行失敗：', error.name);
    reply = { content: persisted ? deliveryPendingText('unavailable') : signal.aborted ? messages.HARD_ABORT : messages.UPSTREAM_UNAVAILABLE };
  } finally {
    signal.removeEventListener('abort', onTimeout);
  }

  // A normal message reply is public. Do not reuse interaction-only ephemeral flags.
  await message.reply({ ...reply, allowedMentions: noPings });
  return true;
  } finally { lease.release(); }
}
