import assert from 'node:assert/strict';
import { mkdir, mkdtemp, readdir, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';

import { ChannelType } from 'discord.js';
import { RecordController } from '../src/commands.js';
import { RecordingSession } from '../src/recorder.js';

// No Discord voice connection in tests: starting a recording only makes its folder.
async function fakeStart() {
  await mkdir(this.dir, { recursive: true });
}

// setImmediate is not mocked, so this lets promises and real file writes finish without moving the fake clock.
async function until(done, what) {
  for (let i = 0; i < 20_000; i++) {
    if (done()) return;
    await new Promise((resolve) => setImmediate(resolve));
  }
  assert.fail(`timed out waiting for: ${what}`);
}

function person(id) {
  return { id, displayName: `user${id}`, user: { id, bot: false } };
}

/** A guild with voice channels. `send` decides what each channel's chat does with a message. */
function makeGuild() {
  const guild = { id: 'g1', afkChannelId: null, members: { me: null }, channels: { cache: new Map() } };
  guild.addChannel = (id, people, send) => {
    const channel = {
      id,
      name: `voice-${id}`,
      type: ChannelType.GuildVoice,
      joinable: true,
      guild,
      members: new Map(people.map((p) => [p.id, p])),
      sent: [],
      async send(message) {
        const result = await send(message, channel);
        channel.sent.push(result);
        return result;
      },
    };
    guild.channels.cache.set(id, channel);
    return channel;
  };
  return guild;
}

function message(content) {
  return { content, deleted: false, async delete() { this.deleted = true; } };
}

const posts = async (msg) => message(msg.content);
const refuses = async () => {
  throw new Error('Missing Permissions');
};

/** Someone moves into `channel` (from nowhere). */
function join(controller, channel, member) {
  channel.members.set(member.id, member);
  return controller.onVoiceState(
    { channel: null, channelId: null },
    { guild: channel.guild, member, channelId: channel.id, channel },
  );
}

async function setup(t) {
  t.mock.method(RecordingSession.prototype, 'start', fakeStart);
  const warn = t.mock.method(console, 'warn', () => {});
  t.mock.method(console, 'log', () => {});
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const recordingsDir = await mkdtemp(path.join(tmpdir(), 'record-controller-'));
  t.after(() => rm(recordingsDir, { recursive: true, force: true }));
  const config = { consentMode: 'direct', autoRecord: true, autoRecordChannels: null, recordingsDir };
  const controller = new RecordController({}, config);
  // How many automatic starts have ended in failure so far (each one logs this line).
  controller.failedStarts = () => warn.mock.calls.filter((c) => c.arguments[0] === '[自動錄音] 無法開始：').length;
  return { controller, guild: makeGuild() };
}

/** Run the automatic start (3 s after someone joins) until it has started or failed. */
async function autoStart(t, controller, guild) {
  const failed = controller.failedStarts();
  controller.scan(guild);
  t.mock.timers.tick(3000);
  // A recording counts as started once its announcement is out (the session exists a little before that).
  const announced = () => controller.sessions.get(guild.id)?.botMessages?.length > 0;
  await until(() => announced() || controller.failedStarts() > failed, 'the automatic start');
}

test('announcement fails: recording stops, its folder is deleted, the channel is not retried', async (t) => {
  const { controller, guild } = await setup(t);
  const a = guild.addChannel('A', [person('1'), person('2')], refuses);

  await autoStart(t, controller, guild);
  assert.equal(controller.sessions.size, 0);
  assert.equal(controller.reminded.size, 0);
  assert.ok(controller.suppressed.has('A'));
  assert.deepEqual(await readdir(controller.config.recordingsDir), []); // the started recording's folder is gone

  // The retry scan (and anyone else joining) does not start channel A again.
  await join(controller, a, person('3'));
  t.mock.timers.tick(3000);
  for (let i = 0; i < 200; i++) await new Promise((resolve) => setImmediate(resolve));
  assert.equal(controller.sessions.size, 0);
  assert.equal(a.sent.length, 0, 'no second announcement attempt');
});

test('announcement fails after everyone left: the channel is not held back next time', async (t) => {
  const { controller, guild } = await setup(t);
  guild.addChannel('A', [person('1')], async (_msg, channel) => {
    channel.members.clear(); // they left while the bot was joining
    throw new Error('Missing Permissions');
  });

  await autoStart(t, controller, guild);
  assert.equal(controller.sessions.size, 0);
  assert.equal(controller.suppressed.has('A'), false);
});

test('announcement fails while another channel has people: recording starts there', async (t) => {
  const { controller, guild } = await setup(t);
  guild.addChannel('A', [person('1'), person('2')], refuses); // more people, so it is tried first
  const b = guild.addChannel('B', [person('3')], posts);

  await autoStart(t, controller, guild);
  assert.equal(controller.sessions.size, 0, 'A failed and nothing else started yet');

  t.mock.timers.tick(3000); // the scan started after A failed
  await until(() => controller.sessions.get('g1')?.botMessages?.length > 0, 'recording in B');
  const session = controller.sessions.get('g1');
  assert.equal(session?.channel, b);
  assert.equal(session.consent.status('3'), 'included');
});

test('latecomer: recorded only after the reminder is sent, and the reminder notifies them', async (t) => {
  const { controller, guild } = await setup(t);
  let failReminders = true;
  const a = guild.addChannel('A', [person('1')], async (msg) => {
    if (msg.content.includes('這裡正在錄音') && failReminders) throw new Error('Missing Permissions');
    return message(msg.content);
  });
  await autoStart(t, controller, guild);
  const session = controller.sessions.get('g1');
  assert.ok(session);

  await join(controller, a, person('2'));
  assert.equal(session.consent.status('2'), 'pending', 'the reminder failed, so they are not recorded');

  // Joining again tries the reminder again; this time it goes out.
  failReminders = false;
  await join(controller, a, person('2'));
  assert.equal(session.consent.status('2'), 'included');
  const reminder = a.sent.at(-1);
  assert.match(reminder.content, /<@2> 這裡正在錄音/);
});

test('latecomer reminder: sent with a notification, deleted at 30 s, the announcement stays', async (t) => {
  const { controller, guild } = await setup(t);
  const sentOptions = [];
  const a = guild.addChannel('A', [person('1')], async (msg) => {
    sentOptions.push(msg);
    return message(msg.content);
  });
  await autoStart(t, controller, guild);
  const [announcement] = a.sent;

  await join(controller, a, person('2'));
  const reminder = a.sent.at(-1);
  const reminderOptions = sentOptions.at(-1);
  assert.equal(reminderOptions.flags, undefined, 'not sent silently');
  assert.deepEqual(reminderOptions.allowedMentions, { users: ['2'] });

  t.mock.timers.tick(29_999);
  assert.equal(reminder.deleted, false);
  t.mock.timers.tick(1);
  await until(() => reminder.deleted, 'the reminder to be deleted');
  assert.equal(announcement.deleted, false);
});
