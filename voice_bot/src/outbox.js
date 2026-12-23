import { AttachmentBuilder,ActionRowBuilder,ButtonBuilder,ButtonStyle } from 'discord.js';
import { runStorage } from './ingest.js';
import { createMeetingSummaryDriver } from './meeting_summary.js';
import { createDailySummaryDriver } from './daily_summary.js';
import { checkAudienceDecision } from './replies.js';
import { authorizeSourceSet, authorizeServiceSources } from './source_access.js';

const noPings = { parse: [], repliedUser: false };

// Ordinary queue/lease ownership is not an error. Message handlers stay silent
// while the durable worker sends; slash commands retain their own placeholder.
export function deliveryPendingText(result) {
  const { state, lastOutcome } = typeof result === 'string' ? { state: result } : result;
  if (['sent', 'in_progress', 'queued'].includes(state)) return null;
  if (state === 'stopped') return '回答已保存，但內容已失效或交付期限已過，請重新提問。';
  if (state === 'held') return '回答已保存，目前因交付條件暫停，尚未送出。';
  if (state === 'delivery_failed' || (state === 'retry_pending' && lastOutcome === 'delivery_failed')) return '回答已保存；上次發送失敗，系統會在交付條件允許時重試。';
  if (state === 'delivery_unknown' || state === 'retry_pending') return '回答已保存；上次發送結果未能確認，系統會在交付條件允許時重試，可能收到重複訊息。';
  return '回答已保存，但暫時無法查證交付狀態，請稍後再確認。';
}

export async function authorizeDelivery(client, config, item) {
  if (item.guild_id !== config.guildId) return { allowed: false, hold: 'access_denied' };
  const privateWorkflow = ['control', 'announcement', 'private_chat'].includes(item.delivery_authority)
    && item.destination_kind === 'dm' && !item.sources?.length;
  const service = item.delivery_authority === 'service' && item.destination_kind === 'channel';
  if (!item.sources?.length && !privateWorkflow) return { allowed: false, hold: 'stale' };
  const guild = await client.guilds.fetch({ guild: item.guild_id, force: true });
  if (guild?.id !== item.guild_id) return { allowed: false, hold: 'permission_unverified' };
  const recipient = item.destination_kind === 'dm' ? item.destination_id : service ? client.user?.id : item.requester_user_id;
  if (!recipient || !client.user?.id) return { allowed: false, hold: 'permission_unverified' };
  if (privateWorkflow) {
    let member;
    try { member = await guild.members.fetch({ user: recipient, force: true }); }
    catch (error) { return { allowed: false, hold: error.code === 10007 ? 'access_denied' : 'permission_unverified' }; }
    if (member?.id !== recipient || member.user?.bot !== false) return { allowed: false, hold: 'access_denied' };
    if (['control', 'private_chat'].includes(item.delivery_authority) && (item.visibility !== 'owner_only' || recipient !== item.private_owner_user_id)) {
      return { allowed: false, hold: 'access_denied' };
    }
    return { allowed: true };
  }
  if (item.visibility === 'owner_only' && (item.destination_kind !== 'dm' || recipient !== item.private_owner_user_id)) {
    return { allowed: false, hold: 'access_denied' };
  }
  if (item.visibility === 'owner_and_leader' && (item.destination_kind !== 'dm'
    || ![item.private_owner_user_id, item.leader_user_id].includes(recipient))) {
    return { allowed: false, hold: 'access_denied' };
  }
  for (const source of item.sources) {
    if (item.destination_kind === 'channel' && source.channel_id !== item.destination_id) {
      // This transport never silently publishes cross-source content to a different audience.
      return { allowed: false, hold: 'access_denied' };
    }
  }
  const access = service ? await authorizeServiceSources(guild,item.sources,client.user.id)
    : await authorizeSourceSet(guild,item.sources,recipient,client.user.id);
  if (access.decision !== 'allow') {
    return { allowed: false, hold: access.decision === 'deny' ? 'access_denied' : 'permission_unverified' };
  }
  if (item.destination_kind === 'channel') {
    const interaction = { guild, channelId: item.destination_id, user: { id: recipient } };
    const decision = await checkAudienceDecision(interaction, { service });
    if (decision !== 'allow') return { allowed: false, hold: decision === 'deny' ? 'access_denied' : 'permission_unverified' };
  }
  return { allowed: true };
}

export async function sendDelivery(client, item, text, question, confirmation) {
  const literal = question?.replace(/`{3,}/g, (run) => run.match(/`{1,2}/g).join('\u200b'));
  const header = item.transport_kind === 'edit' && literal ? `<@${item.requester_user_id}>: \`\`\`\n${literal}\n\`\`\`\n` : '';
  const payload = header.length + text.length <= 2000
    ? { content: header + text, allowedMentions: noPings }
    : { content: header + '完整回答請見附件。', files: [new AttachmentBuilder(Buffer.from(text, 'utf8'), { name: 'ai-answer.md' })], allowedMentions: noPings };
  if(confirmation?.kind==='task_change' && item.destination_kind==='channel' && /^[0-9a-f-]{36}$/.test(confirmation.proposal_id ?? '')) {
    // P53: the backend sealed this delivery to a leader-review task change; the buttons only carry the proposal id (the click
    // re-verifies the seal, the ACKed message id, the leader/epoch and fresh Discord access in task_change.js).
    payload.components=[new ActionRowBuilder().addComponents(
      new ButtonBuilder().setCustomId(`task-change:yes:${confirmation.proposal_id}`).setLabel('核准變更').setStyle(ButtonStyle.Success),
      new ButtonBuilder().setCustomId(`task-change:no:${confirmation.proposal_id}`).setLabel('拒絕').setStyle(ButtonStyle.Secondary))];
  }
  if(confirmation?.kind==='question_ask' && item.destination_kind==='dm' && /^[0-9a-f-]{36}$/.test(confirmation.ask_id ?? '')) {
    // P62: the sealed ask buttons. The ids only name the ask; every click re-verifies the ACKed message, the recipient, the epoch,
    // the question version and the exact text in the backend (question_ask.js -> ask-act).
    const labels={share:['分享給組長',ButtonStyle.Success],cancel:['取消',ButtonStyle.Secondary],resolve:['標記為已解決',ButtonStyle.Success],
      dismiss:['略過這個問題',ButtonStyle.Secondary],decline:['不回答',ButtonStyle.Secondary],defer:['稍後處理',ButtonStyle.Secondary],publish:['發到原頻道',ButtonStyle.Success]};
    const row=new ActionRowBuilder();
    for(const action of confirmation.actions??[]) {
      const [label,style]=labels[action]??[];
      if(label&&Number.isInteger(confirmation.draft_no))row.addComponents(new ButtonBuilder().setCustomId(`qask:${action}:${confirmation.role}:${confirmation.draft_no}:${confirmation.ask_id}`).setLabel(label).setStyle(style));
    }
    if(row.components.length)payload.components=[row];
  }
  if(confirmation && confirmation.kind!=='task_change' && confirmation.kind!=='question_ask' && item.destination_kind==='dm') {
    const row=new ActionRowBuilder();
    // a TOOL07 progress draft has its own button family: a Discord reply to it is never taken for a settings reply (dm_chat.js)
    const family=confirmation.kind==='progress_share'?'task-progress':'team-confirm';
    if(confirmation.can_confirm)row.addComponents(new ButtonBuilder().setCustomId(`${family}:yes:${confirmation.artifact_id}`).setLabel('確認此版本').setStyle(ButtonStyle.Success));
    row.addComponents(new ButtonBuilder().setCustomId(`${family}:no:${confirmation.artifact_id}`).setLabel('取消草稿').setStyle(ButtonStyle.Secondary));
    payload.components=[row];
  }
  if (item.destination_kind === 'dm') {
    const user = await client.users.fetch(item.destination_id);
    return user.send({ ...payload, nonce: item.provider_nonce, enforceNonce: true });
  }
  const channel = await client.channels.fetch(item.destination_id);
  if (!channel?.send || channel.guildId !== item.guild_id) throw new Error('Unavailable destination');
  if (item.transport_kind === 'edit' && item.target_message_id) {
    try {
      const target = await channel.messages.fetch(item.target_message_id);
      if (target.author.id !== client.user.id) throw new Error('Unexpected message author');
      return target.edit(payload);
    } catch (error) {
      if (error.code !== 10008) throw error;
      // The placeholder was deleted. Same authorized channel, same fixed artifact/nonce.
    }
  }
  return channel.send({ ...payload, nonce: item.provider_nonce, enforceNonce: true,
    ...(item.reply_to_message_id ? { reply: { messageReference: item.reply_to_message_id, failIfNotExists: false } } : {}) });
}

export async function deliverQueued(client, config, {
  deliveryId, storage = runStorage, authorize = authorizeDelivery, send = sendDelivery,
} = {}) {
  const call = (operation, request = {}) => storage({ python: config.readerPython, repoRoot: config.repoRoot, botDb: config.botDb, operation, request });
  const claimed = await call('claim', { delivery_id: deliveryId });
  if (!claimed.ok) throw new Error('Could not claim outbox');
  const item = claimed.data;
  if (!item) {
    if (deliveryId) {
      const status = await call('status', { delivery_id: deliveryId });
      if (!status.ok) throw new Error('Could not read outbox status');
      if (status.data) {
        const snapshot = status.data;
        // The storage bridge owns lease/clock interpretation. Raw fields remain
        // available for older adapters, but a failed claim alone proves nothing.
        const state = snapshot.dispatch_state ?? (snapshot.state === 'sent' ? 'sent'
          : snapshot.processing_state === 'stopped' ? 'stopped'
          : snapshot.processing_state === 'paused' ? 'held' : snapshot.state);
        return { state, lastOutcome: snapshot.state, messageId: snapshot.provider_message_id,
          retryAt: state === 'retry_pending' ? snapshot.available_at : undefined };
      }
    }
    return { state: 'unavailable' };
  }
  const base = { delivery_id: item.id, lease_token: item.lease_token };
  let begun = false;
  let acknowledgedId;
  try {
    const checked = await authorize(client, config, item);
    if (!checked.allowed) {
      await call('hold', { ...base, hold: checked.hold, retry_after: 30 });
      return { state: 'held' };
    }
    const content = await call('content', base);
    if (!content.ok || typeof content.data?.text !== 'string') {
      await call('hold', { ...base, hold: 'stale', retry_after: 30 });
      return { state: 'held' };
    }
    // Recheck as close to the external send as practical, including the current audience.
    const beforeSend = await authorize(client, config, item);
    if (!beforeSend.allowed) {
      await call('hold', { ...base, hold: beforeSend.hold, retry_after: 30 });
      return { state: 'held' };
    }
    const started = await call('begin', base);
    if (!started.ok) return { state: 'unavailable' };
    begun = true;
    const sent = await send(client, item, content.data.text, content.data.question, content.data.confirmation);
    if (!sent?.id || !/^\d+$/.test(sent.id)) throw new Error('No Discord acknowledgement');
    acknowledgedId = sent.id;
    const finalized = await call('finish', { ...base, message_id: sent.id });
    if (!finalized.ok) throw new Error('Acknowledgement not persisted');
    return { state: 'sent', messageId: sent.id };
  } catch (error) {
    if (acknowledgedId) {
      const recovered = await call('finish', { ...base, message_id: acknowledgedId }).catch(() => null);
      return { state: recovered?.ok ? 'sent' : 'delivery_unknown', messageId: acknowledgedId };
    }
    if (!begun) {
      await call('hold', { ...base, hold: 'permission_unverified', retry_after: 30 }).catch(() => {});
      return { state: 'held' };
    }
    const providerDelay = Number.isFinite(error.retryAfter) ? Math.ceil(error.retryAfter / 1000) : 0;
    const retryAfter = Math.max(30, providerDelay, Math.min(900, 2 ** Math.min(item.attempt_no, 10)));
    const rejected = (Number.isInteger(error.status) && error.status >= 400 && error.status < 500)
      || [50007, 50013, 50001, 10003, 10008, 10007].includes(error.code);
    const recorded = await call('finish', { ...base, error_code: rejected ? `DISCORD_REJECTED_${error.code ?? error.status}` : 'DELIVERY_UNKNOWN', retry_after: retryAfter }).catch(() => null);
    if (recorded?.data?.state === 'sent') return { state: 'sent' };
    if (rejected) return { state: 'delivery_failed' };
    return { state: 'delivery_unknown' };
  }
}

// One background worker per process. Every step is isolated (a failing planner/maintenance never blocks delivery), the task
// reminder launch is the one-time cutover sent until the storage confirms it, and at most ``batch`` queued deliveries are
// claimed per tick (a bounded loop, so one slow or blocked row cannot starve the rest). The returned stop() drains the tick in flight.
export function startOutboxWorker(client, config, {
  storage = runStorage, intervalMs = 5000, batch = 5, deliver = deliverQueued,
  meetingSummary = createMeetingSummaryDriver(client, config),   // P28: a no-op unless config.meetingSummary.enabled === true
  dailySummary = createDailySummaryDriver(client, config),       // P31: a no-op unless config.dailySummary.enabled === true
} = {}) {
  const call = (operation, request = {}) => storage({ python: config.readerPython, repoRoot: config.repoRoot, botDb: config.botDb, operation, request });
  const step = async (label, work) => {
    try { return await work(); } catch (error) { console.error(`[outbox] ${label}失敗：`, error.name); return null; }
  };
  const warned = new Map();   // one line per distinct warning (not one per 5-second tick)
  const warn = (key, message) => {
    if (warned.get(key) === message) return;
    warned.set(key, message);
    console.error(`[outbox] ${message}`);
  };
  let inflight = null;
  let ticks = 0;
  let launched = false;
  let eventsLaunched = false;   // P25: the leader event reports have their own one-time launch, answered by the same command
  const dailyWanted = config?.dailySummary?.enabled === true;    // P31: the daily planner launches only when the worker is enabled
  let dailyLaunched = !dailyWanted;
  // P24: whether THIS worker asks for the one-time follow-up cutover. Once it exists the storage runs the pass for everyone; only max_followups = 0 turns it off.
  const followupsWanted = config?.followupsInitialLaunch?.enabled === true;
  let followupsLaunched = !followupsWanted;
  let stopped = false;
  let generation;       // the settings generation the storage last planned against; echoing it lets storage plan EVERYTHING when it moves
  const tick = async () => {
    ticks += 1;
    if (!launched || !eventsLaunched || !dailyLaunched || !followupsLaunched) {
      // idempotent in storage; asked again only until ALL launches are confirmed. A leader-event / daily-summary / follow-up launch failure never delays the reminders.
      const launchRequest = { ...(dailyWanted ? { daily_summary: true } : {}), ...(followupsWanted ? { followups: true } : {}) };
      const started = await step('提醒排程啟用', () => call('scheduler-launch', launchRequest));
      if (started?.ok === true) {
        launched = true;
        followupsLaunched = !followupsWanted || started.data?.followups !== false;
        if (!followupsLaunched) warn('followups', `未回覆追問尚未啟用（${String(started.data?.followups_error ?? 'UNKNOWN').slice(0, 40)}），稍後重試`);
        else warned.delete('followups');
        dailyLaunched = !dailyWanted || started.data?.daily_summary !== false;
        if (!dailyLaunched) warn('daily', `每日摘要尚未啟用（${String(started.data?.daily_summary_error ?? 'UNKNOWN').slice(0, 40)}），稍後重試`);
        else warned.delete('daily');
        eventsLaunched = started.data?.leader_events !== false;
        if (!eventsLaunched) warn('launch', `組長事件通知尚未啟用（${String(started.data?.leader_events_error ?? 'UNKNOWN').slice(0, 40)}），稍後重試`);
        else warned.delete('launch');
      }
    }
    if (launched) {
      const planned = await step('提醒排程', () => call('schedule', { full: ticks % 12 === 1, ...(generation ? { generation } : {}) }));
      if (planned?.ok === true && typeof planned.data?.generation === 'string') generation = planned.data.generation;
      // P25: a failing event pass is reported by count/code only (never content); reminders were not affected by it
      const events = planned?.ok === true ? planned.data?.leader_events : undefined;
      if (events?.error) warn('events', `組長事件通知偵測失敗（${String(events.error).slice(0, 40)}）`);
      else if (events?.errors > 0) warn('events', `組長事件通知有 ${Number(events.errors)} 筆處理失敗，下次輪詢會重試`);
      else warned.delete('events');
      // P24: a failing follow-up pass is reported by count/code only (never content); reminders and events were not affected by it
      const followups = planned?.ok === true ? planned.data?.followups : undefined;
      if (followups?.error) warn('followup-pass', `未回覆追問處理失敗（${String(followups.error).slice(0, 40)}）`);
      else if (followups?.errors > 0) warn('followup-pass', `未回覆追問有 ${Number(followups.errors)} 筆處理失敗，下次輪詢會重試`);
      else warned.delete('followup-pass');
    }
    if (ticks % 12 === 0) await step('維護', () => call('maintenance'));
    // P28: the meeting-summary worker is started, never awaited (a slow model call can not delay reminders or deliveries), at most one
    // run at a time, and an idle probe costs one indexed read; every ~15 s (3 ticks) is plenty for a post-meeting summary.
    if (ticks % 3 === 1) { try { meetingSummary.kick(); } catch (error) { console.error('[outbox] 會議整理啟動失敗：', error?.name); } }
    // P31: the daily summary worker, the same way (started, never awaited; one idle probe per run); offset from the meeting worker's tick
    if (ticks % 3 === 2) { try { dailySummary.kick(); } catch (error) { console.error('[outbox] 每日摘要啟動失敗：', error?.name); } }
    for (let i = 0; i < batch && !stopped; i += 1) {
      const outcome = await step('交付', () => deliver(client, config, { storage }));
      if (!outcome || outcome.state === 'unavailable') break;
    }
  };
  const kick = () => {
    if (inflight || stopped) return;
    inflight = tick().finally(() => { inflight = null; });
  };
  const timer = setInterval(kick, intervalMs);
  timer.unref();
  kick();               // the first tick (the one-time launch included) starts at once, not one interval after Ready
  return async () => { stopped = true; clearInterval(timer); await inflight; await meetingSummary.stop?.(); await dailySummary.stop?.(); };
}
