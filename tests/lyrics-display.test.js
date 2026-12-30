const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

test('TV 当前句和下一句同字号，注音位于对应歌词上方并随跳转更新', async () => {
  const html = fs.readFileSync(path.join(__dirname, '../app/docker/web/tv/index.html'), 'utf8');
  const overlay = html.slice(html.indexOf('<!-- ====== 歌词逐字扫光浮层'));
  const css = overlay.split('</style>')[0];
  assert.doesNotMatch(css, /(?:\.ly-next\b|#ly-n1\b|#ly-cur\b)[^{]*\{[^}]*font-size/);
  for (const id of ['cur', 'n1']) assert.match(overlay, new RegExp(`class="ly-line[^"]*" id="ly-${id}"`));
  const nodes = {}, video = { currentTime: 0, addEventListener() {} }, window = {};
  let tick;
  const ov = {
    classList: { add() {}, remove() {} }, addEventListener() {},
    querySelector: id => nodes[id] ??= { style: {}, dataset: {}, getBoundingClientRect: () => ({ width: 120 }) },
  };
  const lyrics = [{ t: 1, text: 'あ', romaji: 'a' }, { t: 3, text: 'い', romaji: 'i' }, { t: 5, text: 'End' }];
  vm.runInNewContext(overlay.split('<script>')[1].split('</script>')[0], {
    window, localStorage: { getItem() {} }, requestAnimationFrame: fn => { tick = fn; },
    document: { createElement: () => ov, getElementById: id => id === 'ktv-video' ? video : { appendChild() {} } },
    fetch: async () => ({ json: async () => ({ lyrics }) }),
  });
  for (const [reading, line] of [['romaji', 'cur'], ['r1', 'n1'], ['r2', 'n2']]) {
    assert.ok(ov.innerHTML.includes(`id="ly-${reading}"></div>`));
    assert.ok(ov.innerHTML.indexOf(`id="ly-${reading}"`) < ov.innerHTML.indexOf(`id="ly-${line}"`));
  }
  await window.loadLyrics(1);
  function frame(time) {
    video.currentTime = time;
    tick();
    return ['romaji', 'base', 'r1', 'n1', 'r2', 'n2'].map(id => nodes['#ly-' + id].textContent);
  }
  assert.deepEqual(frame(2), ['a', 'あ', 'i', 'い', '', 'End']);
  assert.equal(nodes['#ly-hi'].style.width, '60px');
  assert.deepEqual(frame(3), ['i', 'い', '', 'End', '', '']);
  assert.deepEqual(frame(5), ['', 'End', '', '', '', '']);
  assert.deepEqual(frame(0), ['', '', 'a', 'あ', 'i', 'い']);
});
