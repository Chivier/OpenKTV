'use strict';

// One timeline per queue entry. Start only once a TV actually plays. Limit
// extrapolation when all players disappear or run out of buffered media.
module.exports = function playback(now = () => performance.now()) {
  let queue_id, position, paused, anchor, until, revision = 0;

  function snapshot() {
    const time = now();
    position += Math.max(0, Math.min(time, until) - anchor) / 1000;
    anchor = time;
    return { type: 'playback', queue_id, position, paused, revision, running: time < until };
  }

  function select(queue) {
    const id = queue.find(q => q.status === 'playing')?.queue_id ?? null;
    if (id !== queue_id) {
      queue_id = id;
      position = until = 0;
      anchor = now();
      paused = false;
      revision++;
    }
    return snapshot();
  }

  function tick(message) {
    if (message.queue_id !== queue_id || queue_id == null) return;
    snapshot();
    if (message.active && !paused && message.revision === revision) until = anchor + 3000;
    return { ...snapshot(), echo: message.sent };
  }

  function control(message) {
    if (queue_id == null || (message.queue_id != null && message.queue_id !== queue_id)) return;
    snapshot();
    switch (message.action) {
      case 'play_pause': paused = !paused; break;
      case 'pause': paused = true; break;
      case 'play': paused = false; break;
      case 'repeat': position = 0; paused = false; break;
      case 'seek':
        if (!Number.isFinite(message.position) || message.position < 0) return;
        position = message.position;
        break;
      default: return;
    }
    if (paused) until = 0;
    revision++;
    return { ...snapshot(), action: message.action };
  }

  return { select, tick, control };
};
