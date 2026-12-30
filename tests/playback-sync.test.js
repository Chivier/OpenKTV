const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const clock = require('../app/docker/server/playback');
const script = fs.readFileSync(require.resolve('../app/docker/web/tv/playback.js'), 'utf8');
const queue = [{ queue_id: 1, status: 'playing', song_id: 7 }];

function tv(server, now) {
  const events = {};
  const video = { readyState: 0, paused: true, duration: Infinity, currentTime: 0,
    pause() { this.paused = true; },
    addEventListener(name, fn) { events[name] = fn; } };
  const ws = { readyState: 1, send(data) { sync.receive(server.tick(JSON.parse(data))); } };
  const context = { performance: { now }, window: { _ws: ws }, showToast() {},
    setInterval(fn) { events.tick = fn; } };
  vm.runInNewContext(script, context);
  const sync = context.syncPlayback(video, () => queue[0], () => {
    video.paused = false;
    events.playing();
  }, () => {});
  const state = server.select(queue);
  sync.prepare(state);
  sync.receive(state);
  return { video, sync, events, load() { video.readyState = 4; events.loadedmetadata(); } };
}

test('late TV aligns after metadata, corrects drift and follows pause, seek, reconnect and repeat', () => {
  let time = 0;
  const now = () => time;
  const server = clock(now);
  const a = tv(server, now);
  time = 5000;
  a.load();
  assert.equal(a.video.currentTime, 0);
  time += 2000;
  const b = tv(server, now);
  time += 500;
  b.load();
  assert.equal(b.video.currentTime, 2.5);
  b.video.currentTime = 2.3;
  b.events.tick();
  assert.ok(b.video.playbackRate > 1);
  b.video.currentTime = 0;
  b.events.tick();
  assert.equal(b.video.currentTime, 2.5);
  assert.equal(b.video.playbackRate, 1);
  function command(action, position) {
    const msg = server.control({ action, position });
    a.sync.receive(msg);
    b.sync.receive(msg);
  }
  command('play_pause');
  assert.ok(a.video.paused && b.video.paused);
  command('seek', 73);
  time += 30000;
  const c = tv(server, now);
  c.load();
  assert.ok(c.video.paused);
  assert.equal(c.video.currentTime, 73);
  command('play_pause');
  assert.ok(!a.video.paused && !b.video.paused);
  time += 1000;
  assert.equal(server.select(queue).position, 74);
  command('repeat');
  assert.equal(a.video.currentTime, 0);
  assert.equal(b.video.currentTime, 0);
});

test('silent players stop advancing and repeated song IDs have independent timelines', () => {
  let time = 0;
  const server = clock(() => time);
  const first = server.select(queue);
  server.tick({ ...first, active: true });
  time = 60000;
  assert.equal(server.select(queue).position, 3);
  const next = [{ ...queue[0], queue_id: 2 }];
  assert.equal(server.select(next).position, 0);
  assert.equal(server.control({ action: 'pause', queue_id: 1 }), undefined);
  assert.equal(server.tick({ ...first, active: true }), undefined);
  assert.equal(server.select(next).paused, false);
});
