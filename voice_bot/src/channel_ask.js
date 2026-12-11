import { AttachmentBuilder, MessageFlags, SlashCommandBuilder } from 'discord.js';

import { getReadableChannel } from './channel_summary.js';
import { runChannelAsk } from './ingest.js';
import { audienceCanRead, checkAudience, checkAudienceDecision, replyFlags } from './replies.js';
import { deliverQueued, deliveryPendingText } from './outbox.js';

export const channelAskCommand = new SlashCommandBuilder()
  .setName('ask')
  .setDescription('AI 問答，可詢問一般問題或目前頻道的討論')
  .addStringOption((option) => option
    .setName('question').setDescription('想問什麼？').setRequired(true).setMaxLength(1000))
  .addBooleanOption((option) => option.setName('private').setDescription('只讓自己看到回覆（預設公開）'));

const messages = {
  ACCESS_DENIED_USER: '你沒有讀取目前頻道歷史訊息的權限。',
  SOURCE_UNAVAILABLE_BOT: 'Bot 沒有讀取目前頻道歷史訊息的權限。',
  PERMISSION_UNVERIFIED: '暫時無法確認你和 Bot 都有來源頻道權限，請稍後再試。',
  OUTSIDE_CHANNEL: '目前只能查詢執行 /ask 的頻道紀錄。',
  NO_HISTORY: '目前頻道還沒有可用的文字紀錄。',
  CONFIGURATION: '問答尚未設定 OpenAI，請聯絡管理員。',
  UPSTREAM_UNAVAILABLE: '暫時無法取得 AI 回覆，請稍後再試。',
  TIMED_OUT: 'AI 回覆逾時，請稍後再試或縮短問題。',
  HISTORY_CHANGED: '頻道內容剛有變動，這次回答已停止，請重新提問。',
  ROLE_REQUIRED: '目前無法確認你的正式團隊資格，請稍後再試或聯絡管理者。',
  INVALID_EVIDENCE: '來源紀錄目前不可用，請稍後重新提問。',
  PTC_UNSUPPORTED: '目前模型或 SDK 不支援設定的 PTC 模式，請聯絡管理者。',
  PTC_UNVERIFIED: '目前無法確認 PTC 服務可用；已停止，沒有自動改用其他呼叫模式。',
  PTC_PROTOCOL_ERROR: 'PTC 回傳不完整或超出執行限制，這次處理已停止。',
};
const allowedMentions = { parse: [] };

function answerPayload(userId, question, answer) {
  // Keep the entire user question literal, including mentions, links and code fences.
  const literal = question.replace(/`{3,}/g, (run) => run.match(/`{1,2}/g).join('\u200b'));
  const header = `<@${userId}>: \`\`\`\n${literal}\n\`\`\`\n`;
  const content = header + answer;
  if (content.length <= 2000) return { content, allowedMentions };
  const file = new AttachmentBuilder(Buffer.from(answer, 'utf-8'), { name: 'ai-answer.md' });
  return { content: header + '完整回答請見附件。', files: [file], allowedMentions };
}

export async function askCurrentChannel(
  interaction, config, ask = runChannelAsk,
  { timeoutMs = 60_000, access = getReadableChannel, audience = audienceCanRead, deliver = deliverQueued, deliveryAudience = checkAudienceDecision } = {},
) {
  const question = interaction.options.getString('question', true).trim();
  const privateReply = interaction.options.getBoolean('private') ?? false;
  if (!question) return interaction.reply({ content: '請輸入想詢問的問題。', ...replyFlags(privateReply) });

  if (privateReply) {
    await interaction.deferReply(replyFlags(true));
  } else {
    await interaction.reply({ content: '正在處理 /ask…', allowedMentions });
  }

  let deliveryPrivate = privateReply;
  if (!privateReply && interaction.id && interaction.client?.user?.id) {
    deliveryPrivate = (await deliveryAudience(interaction)) !== 'allow';
  }
  const signal = AbortSignal.timeout(timeoutMs);
  let targetMessageId;
  if (!privateReply && interaction.id && interaction.fetchReply) {
    targetMessageId = (await interaction.fetchReply()).id;
  }
  let onTimeout;
  const timedOut = new Promise((_, reject) => {
    onTimeout = () => reject(signal.reason);
    signal.addEventListener('abort', onTimeout, { once: true });
  });
  try {
    const result = await Promise.race([ask({
      python: config.readerPython,
      repoRoot: config.repoRoot,
      botDb: config.botDb,
      request: {
        question,
        guild_id: interaction.guildId,
        channel_id: interaction.channelId,
        member_id: interaction.user.id,
        username: interaction.user.username,
        ...(interaction.id && interaction.client?.user?.id ? {
          event_key: `interaction:${interaction.id}`, bot_user_id: interaction.client.user.id,
          private: deliveryPrivate, transport: deliveryPrivate ? 'dm' : (targetMessageId ? 'edit' : 'channel'),
          target_message_id: targetMessageId,
          source_kind: interaction.channel?.isThread?.() ? (interaction.channel.type === 12 ? 'private_thread' : 'public_thread') : 'text_channel',
          parent_channel_id: interaction.channel?.parentId,
        } : {}),
      },
      signal,
    }), timedOut]);
    if (!result?.ok) {
      const code = result?.error_code;
      return interaction.editReply(Object.hasOwn(messages, code) ? messages[code] : messages.UPSTREAM_UNAVAILABLE);
    }

    if (result.delivery_id) {
      const sent = await deliver(interaction.client, config, { deliveryId: result.delivery_id });
      if (deliveryPrivate) return interaction.editReply(sent.state === 'sent' ? '回答已私訊給你。' : deliveryPendingText(sent.state));
      if (sent.state !== 'sent') return interaction.editReply(deliveryPendingText(sent.state));
      return;
    }

    let publish = !privateReply;
    if (result.used_channel_history) {
      if (publish) publish = await Promise.race([checkAudience(interaction, audience), timedOut]);
      const verified = await Promise.race([access(interaction).catch(() => null), timedOut]);
      if (!verified) return interaction.editReply(messages.PERMISSION_UNVERIFIED);
    }
    signal.throwIfAborted();
    const payload = answerPayload(interaction.user.id, question, result.text);
    if (publish || privateReply) return await interaction.editReply(payload);

    await interaction.followUp({ ...payload, flags: MessageFlags.Ephemeral });
    return await interaction.editReply({ content: '這個問題已改為私人回覆。', allowedMentions });
  } catch (error) {
    if (signal.aborted) return interaction.editReply(messages.TIMED_OUT);
    console.error('[問答] 執行失敗：', error.name);
    return interaction.editReply(messages.UPSTREAM_UNAVAILABLE);
  } finally {
    signal.removeEventListener('abort', onTimeout);
  }
}
