// Entry point: node src/index.js (or npm start) inside voice_bot/. Settings come from the root .env.
import { ApplicationFlagsBitField, Client, Events, GatewayIntentBits, Partials } from 'discord.js';

import { RecordController } from './commands.js';
import { AiController } from './ai.js';
import { registrationCommands, dispatchSlash } from './slash_commands.js';
import { handleMentionMessage } from './mention_chat.js';
import { handleDmMessage, handleDmChange } from './dm_chat.js';
import { closeTypingPresence } from './typing_presence.js';
import { handleConfirmationInteraction } from './confirmation.js';
import { handleTaskChangeInteraction } from './task_change.js';
import { handleQuestionAskInteraction } from './question_ask.js';
import { startOutboxWorker } from './outbox.js';
import { initializeToolMode } from './tool_mode.js';
import { USAGE, argsToEnv, loadConfig, loadRootEnv } from './config.js';

loadRootEnv();
try {
  const { env, help } = argsToEnv(process.argv.slice(2));
  if (help) {
    console.log(USAGE);
    process.exit(0);
  }
  Object.assign(process.env, env); // the Python steps (STT, summary) inherit the choice too
} catch (error) {
  console.error(`${error.message}\n${USAGE}`);
  process.exit(1);
}

let config;
try {
  config = loadConfig();
} catch (error) {
  console.error(error.message);
  process.exit(1);
}

try {
  const mode = await initializeToolMode(config);
  console.log(`文字 AI 工具模式：${mode.mode}${mode.verified ? '（合成 API 檢查通過）' : ''}`);
} catch (error) {
  console.error(`文字 AI 啟動檢查失敗：${error.message === 'PTC_UNSUPPORTED' ? 'PTC_UNSUPPORTED' : 'PTC_UNVERIFIED'}`);
  process.exit(1);
}

// MessageContent is privileged and must be enabled in the Developer Portal.
const client = new Client({ intents: [
  GatewayIntentBits.Guilds,
  GatewayIntentBits.GuildVoiceStates,
  GatewayIntentBits.GuildMessages,
  GatewayIntentBits.MessageContent,
  GatewayIntentBits.DirectMessages,
], partials: [Partials.Channel, Partials.Message] });
const controller = new RecordController(client, config);
const ai = new AiController(client, config);

client.once(Events.ClientReady, async (ready) => {
  const guild = await ready.guilds.fetch(config.guildId);
  // This process is the only one that registers commands (the merged text logger registers none).
  await guild.commands.set(registrationCommands);
  console.log(`語音錄音 bot 已上線：${ready.user.tag}，服務伺服器 ${guild.name}（${registrationCommands.map(({ name }) => `/${name}`).join('、')} 指令已註冊）`);
  const app = await ready.application.fetch();
  const content = ApplicationFlagsBitField.Flags;
  if (!app.flags.any(content.GatewayMessageContent | content.GatewayMessageContentLimited)) {
    console.warn('提醒：Developer Portal 還沒開 Message Content Intent，文字記錄與 @Bot 問答會受影響（見 team_bot/README.md）');
  }
  console.log(`摘要器：${config.summarizer}；語音辨識：${config.sttEngine}`);
  if (config.autoRecord) {
    const where = config.autoRecordChannels ? `${config.autoRecordChannels.length} 個指定的語音頻道` : '所有語音頻道';
    const who = config.consentMode === 'direct' ? '頻道裡的人都會錄，可以按「不要錄我」' : '只錄按了同意的人';
    console.log(`自動錄音：開啟（${where}，有人進來就開始，${who}）`);
    controller.scan(client.guilds.cache.get(config.guildId)); // people may already be in a channel
  }
});

client.on(Events.InteractionCreate, (interaction) => {
  if(interaction.isButton() && interaction.customId.startsWith('task-change:')) {
    handleTaskChangeInteraction(interaction,config).catch(error=>console.error('[任務變更] 無法處理：',error.name));
    return;
  }
  if(interaction.isButton() && interaction.customId.startsWith('qask:')) {
    handleQuestionAskInteraction(interaction,config).catch(error=>console.error('[會議問題] 無法處理：',error.name));
    return;
  }
  if(interaction.isButton() && /^(team-confirm|task-progress):/.test(interaction.customId)) {
    handleConfirmationInteraction(interaction,config).catch(error=>console.error('[確認] 無法處理：',error.name));
    return;
  }
  // Progress buttons arrive in DMs (no server); everything else only from this server.
  const dmProgress = !interaction.guildId && interaction.isButton() && interaction.customId.startsWith('progress:');
  if (interaction.guildId !== config.guildId && !dmProgress) return;
  if (interaction.isAutocomplete()) {
    interaction.respond([]).catch((error) => console.error('[指令] 自動完成失敗：', error.message));
    return;
  }
  const aiButton = interaction.isButton() && /^(track|progress):/.test(interaction.customId);
  const work = aiButton
    ? ai.button(interaction)
    : interaction.isChatInputCommand()
      ? dispatchSlash(interaction, config)
      : controller.handle(interaction); // recording and viewer buttons
  work.catch(async (error) => {
    console.error('[指令] 失敗：', error);
    const reply = { content: '指令執行失敗，請稍後再試。' };
    if (interaction.isRepliable()) {
      await (interaction.deferred || interaction.replied ? interaction.editReply(reply) : interaction.reply({ ...reply, flags: 64 })).catch(
        () => {},
      );
    }
  });
});

client.on(Events.MessageCreate, (message) => {
  const work = message.guildId ? handleMentionMessage(message, config) : handleDmMessage(message, config);
  work.catch((error) => {
    // Never log the question, model answer, or upstream error body here.
    console.error(message.guildId ? '[提及問答] 無法處理訊息：' : '[DM] 無法處理訊息：', error.name);
  });
});

let stopOutbox = async () => {};     // replaced on Ready; the stop() of the worker is async (it drains the tick in flight)
client.on(Events.MessageDelete, message => {
  handleDmChange(message, config, 'deleted').catch(error => console.error('[DM invalidation]', error.name));
});
client.on(Events.MessageUpdate, (before, after) => {
  if (typeof before.content === 'string' && before.content === after.content) return;
  handleDmChange(after, config, 'edited').catch(error => console.error('[DM invalidation]', error.name));
});
client.once(Events.ClientReady, () => { stopOutbox = startOutboxWorker(client, config); });

client.on(Events.VoiceStateUpdate, (oldState, newState) => {
  if (newState.guild.id !== config.guildId) return;
  controller.onVoiceState(oldState, newState).catch((error) => console.error('[語音狀態] 失敗：', error));
});

async function shutdown(signal) {
  closeTypingPresence();      // cosmetic typing timers stop first; nothing here waits on the network
  await Promise.resolve().then(() => stopOutbox()).catch(() => {});      // drain the tick in flight before the Discord client goes away
  console.log(`收到 ${signal}，停止錄音並關閉…`);
  await controller.stopAll('bot 正在關閉');
  await client.destroy();
  process.exit(0);
}
process.on('SIGINT', () => shutdown('SIGINT'));
process.on('SIGTERM', () => shutdown('SIGTERM'));

client.login(config.token);
