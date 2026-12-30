function syncPlayback(video, current, play, onPaused) {
  let state, received, latency = 0;

  function send(message) {
    const ws = window._ws;
    if (!current() || ws?.readyState !== 1) return false;
    ws.send(JSON.stringify({ ...message, queue_id: current().queue_id }));
    return true;
  }

  function tick() {
    if (!state || state.queue_id !== current()?.queue_id) return;
    send({ type: 'tv_tick', sent: performance.now(), revision: state.revision,
      active: !video.paused && !video.seeking && video.readyState >= 3 });
  }

  function align(force) {
    if (!state || state.queue_id !== current()?.queue_id || !video.readyState) return;
    if (!force && (video.seeking || video.ended)) return;
    const elapsed = state.running ? (performance.now() - received + latency) / 1000 : 0;
    const target = Math.min(state.position + elapsed, video.duration || Infinity);
    const drift = target - video.currentTime;
    const jump = Math.abs(drift) > (force || state.paused ? 0.04 : 0.6);
    const rate = jump || state.paused || Math.abs(drift) < 0.08 ? 1 : 1 + Math.sign(drift) * 0.04;
    if (video.playbackRate !== rate) video.playbackRate = rate;
    if (jump) video.currentTime = target;
  }

  function receive(next) {
    if (!next || next.queue_id !== current()?.queue_id) return;
    const changed = !state || state.revision !== next.revision || state.queue_id !== next.queue_id;
    state = next;
    received = performance.now();
    if (next.echo != null) latency = (received - next.echo) / 2;
    if (next.paused) {
      if (!video.paused) video.pause();
      onPaused();
    }
    align(changed || !!next.action);
    if (!next.paused && video.paused && !video.ended && video.readyState && (changed || next.action)) play();
    if (next.action === 'repeat') showToast('重唱 🔄');
  }

  function control(action, position) {
    return send({ type: 'control', action, position });
  }

  // Source assignment may start native playback synchronously, before render finishes.
  function prepare(next) {
    if (next?.queue_id !== state?.queue_id) state = next;
  }

  video.addEventListener('loadedmetadata', () => {
    align(true);
    if (state && !state.paused && video.paused) play();
  });
  video.addEventListener('playing', () => {
    if (state?.paused) video.pause();
    else tick();
  });
  setInterval(tick, 1000);
  return { prepare, receive, control, get paused() { return !!state?.paused; } };
}
