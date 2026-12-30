const assert = require('node:assert/strict');
const { parseLink, preview } = require('../app/docker/server/video-link');

async function test() {
  assert.equal(parseLink('普通关键词'), null);
  for (const raw of ['https://youtube.com/watch?v=jNQXAC9IVRw&list=PL123', 'youtu.be/jNQXAC9IVRw?t=3',
    'https://www.youtube.com/shorts/jNQXAC9IVRw', 'https://music.youtube.com/watch?v=jNQXAC9IVRw']) {
    assert.equal(parseLink(raw).url, 'https://www.youtube.com/watch?v=jNQXAC9IVRw');
  }
  for (const raw of ['https://youtube.com/playlist?list=PL123', 'https://youtu.be.invalid/jNQXAC9IVRw',
    'https://www.bilibili.com@localhost/video/BV1EEkfzWE4R/', 'https://www.bilibili.com/video/BV1EEkfzWE4R/?p=0']) {
    assert.throws(() => parseLink(raw));
  }
  const short = parseLink('【视频分享】 https://b23.tv/abc123');
  const url = 'https://www.bilibili.com/video/BV1EEkfzWE4R/?p=2';
  const videoData = { title: '测试', bvid: 'BV1EEkfzWE4R', pages: [{}, { part: '下集', duration: 125 }] };
  const video = await preview(short, async (target, options) => {
    assert.equal(options.redirect, 'manual');
    if (target === short.url) return { headers: { get: () => url + '&share_source=copy' } };
    assert.equal(target, url);
    return { ok: true, text: async () => `window.__INITIAL_STATE__=${JSON.stringify({ videoData })};(function(){})()` };
  });
  assert.equal(video.title, '测试 P2 下集');
  assert.equal(video.duration, '2:05');
  assert.equal(video.url, url);
  await assert.rejects(preview(short, async () => ({ headers: { get: () => 'http://localhost/' } })));
}
test().catch(error => { console.error(error); process.exitCode = 1; });
