import { ChannelType } from 'discord.js';
import { runStorage } from './ingest.js';
import { authorizeSourceSet } from './source_access.js';
import { deliverQueued, deliveryPendingText } from './outbox.js';

const noPings={parse:[],repliedUser:false};
const nativeWords=new Set(['待確認','查看草稿','好','好的','確認','取消']);
const invalid='草稿已失效、資格已變動或不是本人可確認的版本，請重新查看待確認草稿。';
const call=(config,storage,operation,request)=>storage({python:config.readerPython,repoRoot:config.repoRoot,botDb:config.botDb,operation,request});

async function memberGuild(client,config,actor) {
  const guild=await client.guilds.fetch({guild:config.guildId,force:true});
  const member=await guild.members.fetch({user:actor,force:true});
  if(guild.id!==config.guildId||member?.id!==actor||member.guild?.id!==guild.id||member.user?.bot!==false)throw new Error('Unverified member');
  return guild;
}

async function sourceGate(guild,sources,actor,botId) {
  if(!sources.length)return true;
  return (await authorizeSourceSet(guild,sources,actor,botId)).decision==='allow';
}

/** Exact native words never infer confirmation, even with only one pending draft. */
export async function handlePendingMessage(message,config,{storage=runStorage,deliver=deliverQueued}={}) {
  if(message.guildId||message.channel?.type!==ChannelType.DM||!nativeWords.has(message.content.trim()))return false;
  const reply=content=>message.reply({content,allowedMentions:noPings});
  try {
    const guild=await memberGuild(message.client,config,message.author.id);
    const listed=await call(config,storage,'pending-list',{guild_id:config.guildId,actor_id:message.author.id});
    if(!listed.ok){await reply(invalid);return true;}
    if(!listed.data.length){await reply('目前沒有可顯示的待確認草稿；未確認或取消任何操作。');return true;}
    await reply('未確認或取消任何操作。請查看下列指定版本，再按該草稿的確認或取消；最多顯示 10 份。');
    for(const item of listed.data) {
      if(!await sourceGate(guild,item.sources,message.author.id,message.client.user.id)) {
        await reply('有草稿的來源權限目前無法確認，未顯示內容。');continue;
      }
      const queued=await call(config,storage,'pending-preview',{guild_id:config.guildId,actor_id:message.author.id,
        pending_id:item.pending_id,binding:item.binding,event_id:message.id});
      if(!queued.ok){await reply(invalid);continue;}
      const result=await deliver(message.client,config,{deliveryId:queued.data.delivery_id});
      if(result.state!=='sent')await reply(deliveryPendingText(result.state));
    }
  }catch{await reply('暫時無法查證草稿或團隊資格；沒有進行確認。');}
  return true;
}

export async function handleConfirmationInteraction(interaction,config,{storage=runStorage}={}) {
  if(!interaction.isButton()||!/^(team-confirm|task-progress):/.test(interaction.customId))return false;
  if(interaction.guildId||(interaction.channel?.type!==undefined&&interaction.channel.type!==ChannelType.DM)) {
    await interaction.reply({content:'請使用 Bot 在本人私訊送達的正式預覽。',flags:64,allowedMentions:noPings});return true;
  }
  try {await interaction.deferReply();} catch {return true;}
  const reply=content=>interaction.editReply({content,allowedMentions:noPings});
  const match=/^team-confirm:(yes|no):([0-9a-f-]{36})$/.exec(interaction.customId);
  if(!match){await reply('這個正式進度或確認入口尚未啟用；沒有執行操作。');return true;}
  try {
    if(interaction.message?.author?.id!==interaction.client.user.id) {await reply(invalid);return true;}
    const dm=await interaction.user.createDM();
    if(dm.id!==interaction.channelId) {await reply(invalid);return true;}
    const guild=await memberGuild(interaction.client,config,interaction.user.id);
    const base={guild_id:config.guildId,actor_id:interaction.user.id,artifact_id:match[2],message_id:interaction.message.id};
    const inspected=await call(config,storage,'confirmation-inspect',base);
    if(!inspected.ok){await reply(invalid);return true;}
    if(!await sourceGate(guild,inspected.data.sources,interaction.user.id,interaction.client.user.id)) {
      await reply('目前無法確認草稿全部來源權限；沒有進行確認或取消。');return true;
    }
    const result=await call(config,storage,'confirmation-act',{...base,event_id:interaction.id,action:match[1],
      binding:inspected.data.binding,authorized_source_ids:inspected.data.sources.map(s=>s.id).sort()});
    if(!result.ok){await reply(invalid);return true;}
    await reply(result.data.state==='confirmed'?'已確認這份指定版本。確認事件已保存；正式設定或後續操作仍須對應工具處理。'
      :'已取消這份草稿；未套用或共享內容。');
  }catch{await reply('暫時無法確認處理結果，請查看草稿狀態；不要改用一般文字當作確認。');}
  return true;
}
