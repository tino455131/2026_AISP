export const TYPING_INTERVAL_MS = 8_000;
export const TYPING_LEASE_MS = 90_000;

const NOOP_LEASE = Object.freeze({ release() {} });

/**
 * Discord "typing…" presence for turns that were already accepted (mention, reply to the bot, DM).
 * It is cosmetic: it never waits for the network, never throws, and never blocks or fails a turn.
 * One reference count and one timer per channel/thread/DM; at most one sendTyping in flight per channel.
 */
export function createTypingPresence({ intervalMs = TYPING_INTERVAL_MS, leaseMs = TYPING_LEASE_MS } = {}) {
  const entries = new Map();
  let closed = false;

  function send(entry) {
    if (entry.inflight) return;
    entry.inflight = true;
    try {
      Promise.resolve(entry.channel.sendTyping())
        .catch(() => {})
        .finally(() => { entry.inflight = false; });
    } catch {
      entry.inflight = false;
    }
  }

  function drop(key, entry) {
    clearInterval(entry.interval);
    if (entries.get(key) === entry) entries.delete(key);
  }

  function begin(channel, channelId) {
    const key = channelId ?? channel?.id;
    if (closed || typeof key !== 'string' || typeof channel?.sendTyping !== 'function') return NOOP_LEASE;
    let entry = entries.get(key);
    if (!entry) {
      entry = { channel, count: 0, inflight: false, interval: null, leases: new Set() };
      entries.set(key, entry);
      const current = entry;
      entry.interval = setInterval(() => send(current), intervalMs);
      entry.interval.unref?.();
      send(entry); // the first signal goes out immediately
    } else {
      send(entry);
    }
    entry.count++;

    const lease = { timer: null, done: false };
    const owner = entry;
    const release = () => {
      if (lease.done) return;
      lease.done = true;
      clearTimeout(lease.timer);
      owner.leases.delete(lease);
      if (--owner.count <= 0) drop(key, owner);
    };
    lease.release = release;
    lease.timer = setTimeout(release, leaseMs);
    lease.timer.unref?.();
    entry.leases.add(lease);
    return { release };
  }

  /** Stops every timer and refuses new leases; used at process shutdown. */
  function closeAll() {
    closed = true;
    for (const [key, entry] of [...entries]) {
      for (const lease of entry.leases) { lease.done = true; clearTimeout(lease.timer); }
      entry.leases.clear();
      drop(key, entry);
    }
  }

  return { begin, closeAll, activeChannels: () => entries.size };
}

export const typingPresence = createTypingPresence();
export const closeTypingPresence = () => typingPresence.closeAll();
