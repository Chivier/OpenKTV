const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(require.resolve('../app/docker/web/mobile/index.html'), 'utf8');
const script = html.slice(html.indexOf('function taskDuration('), html.lastIndexOf('pollTasks();'));
const rows = [];
const document = {
  createElement: () => ({}),
  getElementById: () => ({ appendChild: row => rows.push(row.innerHTML) }),
};
const { renderTasks } = vm.runInNewContext(script + '\n({renderTasks})', { document });
renderTasks([
  { title: '成功', status: 'done', elapsed_seconds: 92, result: { filename: 'a.mkv' } },
  { title: '失败', status: 'failed', failed_stage: 'merging', error: '<error>', elapsed_seconds: 44 },
  ...Array.from({ length: 11 }, (_, i) => ({ title: '等待', status: 'queued', queue_ahead: 11-i, elapsed_seconds: 2 })),
  { title: '当前', status: 'separating', progress: 55, elapsed_seconds: 65, stage_seconds: { separating: 10 }, eta_seconds: 42 },
]);
assert.equal(rows.length, 14);
assert.match(rows[0], /AI分离中 · 55%.*已用 1分5秒 · 本阶段 10秒 · 预计剩余 42秒/s);
assert.match(rows[1], /前方 1 个任务 · 预计剩余时间暂无法估计/);
assert.match(rows[11], /前方 11 个任务/);
assert.match(rows[12], /已完成.*已用 1分32秒.*a\.mkv/s);
assert.match(rows[13], /合成双音轨失败.*已用 44秒.*&lt;error&gt;/s);
assert.doesNotMatch(rows.slice(12).join(''), /预计剩余|前方/);
assert.doesNotMatch(rows[13], /class="bar"|<error>/);
