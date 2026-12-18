import { MessageFlags, PermissionFlagsBits, SlashCommandBuilder } from 'discord.js';
import { runStorage } from './ingest.js';

export const teamSetupCommand = new SlashCommandBuilder()
  .setName('team-setup').setDescription('管理者指定本團隊的正式組長（不經 AI）')
  .setDMPermission(false).setDefaultMemberPermissions(PermissionFlagsBits.Administrator)
  .addUserOption(o => o.setName('leader').setDescription('本伺服器的現任人類成員').setRequired(true));

async function administrator(guild,userId) {
  const actor=await guild.members.fetch({user:userId,force:true});
  if(actor.id!==userId||actor.guild.id!==guild.id||actor.user.bot)throw new Error('Invalid actor');
  if(guild.ownerId===actor.id)return actor;
  const roles=await guild.roles.fetch();
  return [...actor.roles.cache.keys()].some(id=>roles.get(id)?.permissions.has(PermissionFlagsBits.Administrator))?actor:null;
}

// Trusted Discord interaction adapter. No model parameters can grant administrator status.
export async function configureTeam(interaction, config, storage = runStorage) {
  if (!interaction.guildId || interaction.guildId !== config.guildId || !interaction.guild
      || interaction.guild.id !== config.guildId || !/^\d+$/.test(interaction.id ?? '') || interaction.user?.bot) {
    return interaction.reply({content:'只能由目標伺服器的管理者執行。',flags:MessageFlags.Ephemeral});
  }
  await interaction.deferReply({flags:MessageFlags.Ephemeral});
  try {
    const guild = await interaction.guild.fetch();
    if (guild.id !== config.guildId) throw new Error('Wrong guild');
    let actor=await administrator(guild,interaction.user.id);
    if(!actor)return interaction.editReply('需要伺服器擁有者或 Administrator 權限；Manage Guild 或語音組長角色不適用。');
    const selected = interaction.options.getUser('leader',true);
    const leader = await guild.members.fetch({user:selected.id,force:true});
    if (leader.id !== selected.id || leader.guild.id !== guild.id || leader.user.bot || leader.pending) {
      return interaction.editReply('組長必須是此伺服器已加入並完成成員審核的人類成員。');
    }
    const currentGuild=await interaction.guild.fetch();
    if(currentGuild.id!==config.guildId)throw new Error('Wrong guild');
    actor=await administrator(currentGuild,interaction.user.id);
    if(!actor)return interaction.editReply('管理者權限已變更，本次沒有修改設定。');
    const currentLeader=await currentGuild.members.fetch({user:selected.id,force:true});
    if(currentLeader.id!==selected.id||currentLeader.guild.id!==currentGuild.id||currentLeader.user.bot||currentLeader.pending) {
      return interaction.editReply('目標成員資格已變更，本次沒有修改設定。');
    }
    const result = await storage({python:config.readerPython,repoRoot:config.repoRoot,botDb:config.botDb,
      operation:'configure-team',request:{guild_id:guild.id,actor_id:actor.id,leader_user_id:leader.id,event_id:interaction.id}});
    if (!result.ok) return interaction.editReply(result.error_code === 'VERSION_CONFLICT'
      ? '這筆設定事件已過期或與原內容不符，請重新執行設定。' : '暫時無法完成設定，請稍後重試。');
    if (result.data.superseded) return interaction.editReply('這筆事件已處理，但之後組長設定已有變更；本次沒有覆寫目前設定。');
    // P49: same person re-selected = nothing changed; a real transfer retires the previous leader's pending drafts/authority
    // and queues ONE private DM to the new leader (applied preferences + how to change them) through the durable outbox.
    // Delivery itself is the outbox worker's job (user.send after live checks), so this only reports what was queued.
    const who=`<@${result.data.leader_user_id}>`;
    const note=result.data.handover
      ?'已排入一則私訊通知新任組長目前套用的團隊偏好與調整方式（由系統送出；若對方關閉私訊可能無法送達）；舊組長尚未確認的草稿已失效，不會自動變更任何設定。'
      :(result.data.transferred?'舊組長尚未確認的草稿已失效，不會自動變更任何設定。':'');
    if (result.data.changed===false) return interaction.editReply({content:`正式組長本來就是 ${who}（版本 ${result.data.version}），沒有任何變更。`,allowedMentions:{parse:[]}});
    return interaction.editReply({content:`正式組長已設定為 ${who}（版本 ${result.data.version}）。這只變更團隊的正式組長身分，不會改動任何已套用的團隊設定。${note}`,allowedMentions:{parse:[]}});
  } catch {
    // Do not publish upstream errors, credentials, or member details when verification fails.
    return interaction.editReply('無法確認管理者或目標成員，或設定未完成；請確認權限與成員資格後重試。');
  }
}
