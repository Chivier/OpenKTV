const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const page = fs.readFileSync('app/docker/web/mobile/index.html', 'utf8');
const loadSongsStart = page.indexOf('async function loadSongs');
const loadSongsEnd = page.indexOf('function searchElsewhere', loadSongsStart);
assert(loadSongsStart >= 0 && loadSongsEnd > loadSongsStart, 'loadSongs should exist');
const loadSongsSource = page.slice(page.indexOf('let searchTimer'), page.indexOf("searchInput.addEventListener('input'", page.indexOf('let searchTimer'))) + page.slice(loadSongsStart, loadSongsEnd);

function deferred() {
  let resolve;
  const promise = new Promise(r => { resolve = r; });
  return { promise, resolve };
}

async function testLatestSearchResponseWins() {
  const requests = [];
  const rendered = [];
  const context = {
    searchInput: { value: '' },
    renderSongs: (list, query) => rendered.push({ list, query }),
    fetch: (url, options) => {
      const response = deferred();
      requests.push({ url, options, response });
      return response.promise;
    },
    AbortController,
    console
  };
  vm.runInNewContext(loadSongsSource, context);

  const oldRequest = context.loadSongs();
  context.searchInput.value = '流星';
  const currentRequest = context.loadSongs();

  assert.equal(requests[0].url, '/api/songs');
  assert.equal(requests[1].url, '/api/songs?q=%E6%B5%81%E6%98%9F');
  assert.equal(requests[0].options.signal.aborted, true);

  requests[1].response.resolve({ json: async () => [{ title: '爱似流星' }] });
  await currentRequest;
  requests[0].response.resolve({ json: async () => [{ title: '旧结果' }] });
  await oldRequest;

  assert.deepEqual(rendered, [{ list: [{ title: '爱似流星' }], query: '流星' }]);
}

async function testRefreshUsesCurrentFilter() {
  const requests = [];
  const context = {
    searchInput: { value: '片尾曲' },
    renderSongs: () => {},
    fetch: (url, options) => {
      const response = deferred();
      requests.push({ url, options, response });
      return response.promise;
    },
    AbortController,
    console
  };
  vm.runInNewContext(loadSongsSource, context);

  const refresh = context.loadSongs();
  assert.equal(requests[0].url, '/api/songs?q=%E7%89%87%E5%B0%BE%E6%9B%B2');
  requests[0].response.resolve({ json: async () => [] });
  await refresh;
}

function testTaskRefreshDoesNotInjectFinishedTitleFilter() {
  assert.match(page, /await fetch\('\/api\/scan',\{method:'POST'\}\);\s*await loadSongs\(\);/);
  assert.doesNotMatch(page, /loadSongs\(finishedNow\.title\)/);
}

Promise.resolve()
  .then(testLatestSearchResponseWins)
  .then(testRefreshUsesCurrentFilter)
  .then(testTaskRefreshDoesNotInjectFinishedTitleFilter)
  .catch(error => {
    console.error(error);
    process.exitCode = 1;
  });
