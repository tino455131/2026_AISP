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
    return interaction.editReply({content:`正式組長已設定為 <@${result.data.leader_user_id}>（版本 ${result.data.version}）。這只設定團隊身分，尚未啟用提醒或其他正式工具。`,allowedMentions:{parse:[]}});
  } catch {
    // Do not publish upstream errors, credentials, or member details when verification fails.
    return interaction.editReply('無法確認管理者或目標成員，或設定未完成；請確認權限與成員資格後重試。');
  }
}
