// Run in an isolated server image with an empty /data directory.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const song = {id: 1, title: '测试（《视频', artist: '甲&乙'};
const db = {prepare: () => ({get: () => song})};
const router = require('/app/server/lyrics')({db, log: console});
const get = () => new Promise((resolve, reject) => {
  router.stack[0].route.stack[0].handle({params: {song_id: 1}}, {json: resolve, status: reject});
});
(async () => {
  fs.writeFileSync('/data/lyrics/1.json', JSON.stringify({lyrics: [{t: 1.25, text: '舊歌詞'}]}), {flag: 'wx'});
  assert.deepEqual((await get()).lyrics, [{t: 1.25, text: '旧歌词'}]);
  song.id = 2;
  global.fetch = async url => {
    if (!url.startsWith('https://lrclib.net/')) throw new Error('offline');
    assert.equal(new URL(url).searchParams.get('q'), '测试 乙');
    return {ok: true, json: async () => [{trackName: '測試', artistName: '乙',
      syncedLyrics: Array.from({length: 6}, (_, i) => `[00:0${i}.25]繁體轉換測試`).join('\n')}]};
  };
  assert.deepEqual((await get()).lyrics[1], {t: 1.25, text: '繁体转换测试'});
  console.log('OK: simplified cache and fresh overlay, timestamps preserved');
})();
