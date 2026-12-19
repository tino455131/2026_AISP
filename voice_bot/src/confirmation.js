import { ChannelType,ActionRowBuilder,ButtonBuilder,ButtonStyle } from 'discord.js';
import { runStorage,runSettingsApply } from './ingest.js';
import { authorizeSourceSet } from './source_access.js';
import { deliverQueued, deliveryPendingText } from './outbox.js';

const noPings={parse:[],repliedUser:false};
const invalid='草稿已失效、資格已變動或不是本人可確認的版本，請重新查看待確認草稿。';
// P51: times in button outcomes come ONLY from the backend's `*_display` fields (team local time or a labelled UTC fallback);
// the raw ISO fields are never shown, and a missing display field simply omits the time.
const shown=(value,before,after)=>typeof value==='string'&&value?`${before}${value}${after}`:'';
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

/**
 * P50: trusted pending-draft LISTING. It is invoked only when the backend returned the structured `review_pending` flag from
 * the model's native tool choice (dm_chat.js); this function never reads message text, and listing never infers or performs a
 * confirmation or cancellation (the signed buttons on each preview remain the only way), even with only one pending draft.
 */
export async function listPendingDrafts(message,config,{storage=runStorage,deliver=deliverQueued}={}) {
  if(message.guildId||message.channel?.type!==ChannelType.DM)return false;
  const reply=content=>message.reply({content,allowedMentions:noPings});
  let persisted=false;
  try {
    const guild=await memberGuild(message.client,config,message.author.id);
    const listed=await call(config,storage,'pending-list',{guild_id:config.guildId,actor_id:message.author.id});
    if(!listed.ok){await reply(invalid);return true;}
    if(!listed.data.length){await reply('目前沒有可顯示的待確認草稿；未確認或取消任何操作。');return true;}
    await reply('未確認或取消任何操作。請查看下列指定版本，再按該草稿的確認或取消；最多顯示 10 份。');
    for(const item of listed.data) {
      persisted=false;
      if(!await sourceGate(guild,item.sources,message.author.id,message.client.user.id)) {
        await reply('有草稿的來源權限目前無法確認，未顯示內容。');continue;
      }
      const queued=await call(config,storage,'pending-preview',{guild_id:config.guildId,actor_id:message.author.id,
        pending_id:item.pending_id,binding:item.binding,event_id:message.id});
      if(!queued.ok){await reply(invalid);continue;}
      persisted=true;
      const result=await deliver(message.client,config,{deliveryId:queued.data.delivery_id});
      const notice=deliveryPendingText(result);
      if(notice)await reply(notice);
    }
  }catch{await reply(persisted?deliveryPendingText('unavailable'):'暫時無法查證草稿或團隊資格；沒有進行確認。');}
  return true;
}

/**
 * Compatibility alias for the original export name: the SAME function as listPendingDrafts (no message checks, no wording
 * rules). The caller must already have selected pending listing through the validated structured flag; this name never
 * decides that from message text. New code should import listPendingDrafts.
 */
export {listPendingDrafts as handlePendingMessage};

export async function handleConfirmationInteraction(interaction,config,{storage=runStorage,apply=runSettingsApply}={}) {
  if(!interaction.isButton()||!/^(team-confirm|task-progress):/.test(interaction.customId))return false;
  if(interaction.guildId||(interaction.channel?.type!==undefined&&interaction.channel.type!==ChannelType.DM)) {
    await interaction.reply({content:'請使用 Bot 在本人私訊送達的正式預覽。',flags:64,allowedMentions:noPings});return true;
  }
  try {await interaction.deferReply();} catch {return true;}
  const reply=content=>interaction.editReply({content,allowedMentions:noPings});
  // two button families: team-confirm (settings, announcements) and task-progress (TOOL07 owner progress share)
  const match=/^(team-confirm|task-progress):(yes|no|apply):([0-9a-f-]{36})$/.exec(interaction.customId);
  if(!match){await reply('這個正式進度或確認入口尚未啟用；沒有執行操作。');return true;}
  const [,family,action,artifactId]=match;
  try {
    if(interaction.message?.author?.id!==interaction.client.user.id) {await reply(invalid);return true;}
    const dm=await interaction.user.createDM();
    if(dm.id!==interaction.channelId) {await reply(invalid);return true;}
    const guild=await memberGuild(interaction.client,config,interaction.user.id);
    const base={guild_id:config.guildId,actor_id:interaction.user.id,artifact_id:artifactId,message_id:interaction.message.id};
    const inspected=await call(config,storage,'confirmation-inspect',base);
    if(!inspected.ok){await reply(invalid);return true;}
    const settings=inspected.data.kind==='team_settings';
    const progress=inspected.data.kind==='progress_share';       // TOOL07: the task OWNER confirms, then the trusted apply records it
    // a button only works for the draft family it was issued for
    if(progress!==(family==='task-progress')){await reply(invalid);return true;}
    if(!await sourceGate(guild,inspected.data.sources,interaction.user.id,interaction.client.user.id)) {
      await reply('目前無法確認草稿全部來源權限；沒有進行確認或取消。');return true;
    }
    const already=['confirmed','applied'].includes(inspected.data.state);
    if(already&&action==='no'){
      await reply(progress?'這份進度已確認，不能用取消草稿修改；如需更正請重新回報。':'這份設定已確認，不能用取消草稿修改；請另建設定草稿。');return true;
    }
    if(already&&inspected.data.state==='applied'){
      await reply(progress?'這份進度已記錄並可由目前組長查看，沒有重複記錄。'
        :`這份設定已生效為版本 ${inspected.data.version}${shown(inspected.data.effective_at_display,'（','）')}，沒有重複套用。`);return true;
    }
    if(action==='apply'&&(!already||!(settings||progress))){await reply(invalid);return true;}
    if(!already) {
    const result=await call(config,storage,'confirmation-act',{...base,event_id:interaction.id,action,
      binding:inspected.data.binding,authorized_source_ids:inspected.data.sources.map(s=>s.id).sort()});
    if(!result.ok){await reply(invalid);return true;}
    if(result.data.state!=='confirmed'){await reply('已取消這份草稿；未套用或共享內容。');return true;}
    }
    if(!settings&&!progress){await reply('已確認這份指定版本。確認事件已保存；正式設定或後續操作仍須對應工具處理。');return true;}
    // ONE native apply entry (meeting_ai.apply_settings) dispatches by the confirmed draft's kind; nothing here trusts a model
    const applied=await apply({python:config.readerPython,repoRoot:config.repoRoot,botDb:config.botDb,
      signal:AbortSignal.timeout(60000),request:{...base,event_id:interaction.id}});
    if(applied.ok&&applied.state==='applied'&&progress) {
      await Promise.resolve(interaction.message.edit?.({components:[]})).catch(()=>{});
      await reply('已確認並記錄這份進度；目前組長可以查看，沒有改變任務截止時間。');
    } else if(applied.ok&&applied.state==='applied') {
      await Promise.resolve(interaction.message.edit?.({components:[]})).catch(()=>{});
      await reply(`設定已生效為版本 ${applied.version}${shown(applied.effective_at_display,'（','）')}。`);
    } else {
      const retry=new ActionRowBuilder().addComponents(new ButtonBuilder().setCustomId(`${family}:apply:${artifactId}`).setLabel('重試套用').setStyle(ButtonStyle.Primary));
      await Promise.resolve(interaction.message.edit?.({components:[retry]})).catch(()=>{});
      const detail=applied.ok&&applied.state==='blocked'?` 摘要區間鎖定${shown(applied.sealed_until_display,'至 ','')}；草稿到期${shown(applied.expires_at_display,' ','')}。`:
        applied.error_code==='TOOL_NOT_AVAILABLE'?' 套用工具尚未啟用。':applied.error_code==='CONFIRMATION_REQUIRED'?' 草稿已過期，請重新建立。':'';
      // an apply that failed, was refused or ran out of time may still have been recorded: never say it was NOT recorded
      await reply(progress?'已收到你的確認，但這次無法確認進度是否已記錄；可按「重試套用」（重試不會重複記錄），或稍後請組長查看。':'已確認，但尚未確認設定生效。'+detail);
    }
  }catch{await reply('暫時無法確認處理結果，請查看草稿狀態；不要改用一般文字當作確認。');}
  return true;
}
