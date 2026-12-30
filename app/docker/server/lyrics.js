// 歌词服务 —— Phase 3 新增:网易云 LRC 获取 + 本地缓存 + 解析。
//
// 标题清洗、简繁统一后匹配曲名和演唱者，避免单字歌名误命中其他歌曲。
// LRC 是"行级"时间戳,逐字扫光由前端按行内进度线性插值——不是真实逐字
// 对齐,但视觉上就是 KTV 那个味道;时间轴整体偏移可用电视端 ±0.5s 校准。

const express = require('express');
const fs = require('fs');
const path = require('path');
const simplify = require('opencc-js').Converter({ from: 'tw', to: 'cn' });

module.exports = function createLyricsRouter({ db, log }) {
  const router = express.Router();
  const CACHE_DIR = '/data/lyrics';
  try { fs.mkdirSync(CACHE_DIR, { recursive: true }); } catch (_) { /* 已存在 */ }

  const kanaRomaji = new Map(Object.entries({
    あ:'a',い:'i',う:'u',え:'e',お:'o',か:'ka',き:'ki',く:'ku',け:'ke',こ:'ko',さ:'sa',し:'shi',す:'su',せ:'se',そ:'so',
    た:'ta',ち:'chi',つ:'tsu',て:'te',と:'to',な:'na',に:'ni',ぬ:'nu',ね:'ne',の:'no',は:'ha',ひ:'hi',ふ:'fu',へ:'he',ほ:'ho',
    ま:'ma',み:'mi',む:'mu',め:'me',も:'mo',や:'ya',ゆ:'yu',よ:'yo',ら:'ra',り:'ri',る:'ru',れ:'re',ろ:'ro',わ:'wa',を:'wo',ん:'n',
    が:'ga',ぎ:'gi',ぐ:'gu',げ:'ge',ご:'go',ざ:'za',じ:'ji',ず:'zu',ぜ:'ze',ぞ:'zo',だ:'da',ぢ:'ji',づ:'zu',で:'de',ど:'do',
    ば:'ba',び:'bi',ぶ:'bu',べ:'be',ぼ:'bo',ぱ:'pa',ぴ:'pi',ぷ:'pu',ぺ:'pe',ぽ:'po',ぁ:'a',ぃ:'i',ぅ:'u',ぇ:'e',ぉ:'o',ゃ:'ya',ゅ:'yu',ょ:'yo',っ:'',ゔ:'vu',ー:'-',
  }));
  for (const [kana, value] of [...kanaRomaji]) {
    kanaRomaji.set(kana.replace(/[ぁ-ゖ]/g, c => String.fromCharCode(c.charCodeAt(0) + 0x60)), value);
  }
  function repairLyricText(text) {
    return String(text || '').normalize('NFKC').replace(/<[^>]+>/g, '').trim()
      .replace(/[ \t]+/g, ' ').replace(/\b([A-Za-z]+)\s+(['’])\s*([A-Za-z]+)\b/g, '$1$2$3')
      .replace(/\s+([,.!?;:%])/g, '$1');
  }
  function toRomaji(text) {
    if (!/[\u3040-\u30ff]/.test(text)) return '';
    return [...text].map(ch => kanaRomaji.get(ch) || ch).join('');
  }
  function enrichLine(line) {
    const text = repairLyricText(line.text);
    const romaji = line.romaji || toRomaji(text);
    return romaji ? { ...line, text, romaji } : { ...line, text: simplify(text) };
  }
  function enrichPayload(payload) {
    return payload && Array.isArray(payload.lyrics)
      ? { ...payload, lyrics: payload.lyrics.map(enrichLine) } : payload;
  }

  function parseLrc(lrc) {
    const out = [];
    for (const line of String(lrc || '').split('\n')) {
      const m = line.match(/^\[(\d{1,2}):(\d{1,2})(?:[.:](\d{1,3}))?\](.*)$/);
      if (!m) continue;
      const t = (+m[1]) * 60 + (+m[2]) + (m[3] ? parseFloat(`0.${m[3]}`) : 0);
      const text = m[4].trim();
      if (text) out.push(enrichLine({ t: Math.round(t * 1000) / 1000, text }));
    }
    out.sort((a, b) => a.t - b.t);
    return out;
  }

  async function netease(pathname) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 3500);
    try {
      const res = await fetch('https://music.163.com' + pathname, {
        headers: {
          Referer: 'https://music.163.com',
          'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120',
        },
        signal: controller.signal,
      });
      try { return await res.json(); } catch (_) { return {}; }
    } catch (_) { return {}; } finally {
      clearTimeout(timer);
    }
  }

  // QQ 音乐兜底:周杰伦等艺人的版权不在网易云,网易搜不到官方版时走这里。
  async function qq(pathname) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 3500);
    try {
      const res = await fetch('https://c.y.qq.com' + pathname, {
        headers: { Referer: 'https://y.qq.com', 'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120' },
        signal: controller.signal,
      });
      try { return await res.json(); } catch (_) { return {}; }
    } catch (_) { return {}; } finally {
      clearTimeout(timer);
    }
  }

  function ruleValidate(lines) {
    const issues = [];
    for (let i = 0; i < lines.length; i++) {
      if (!lines[i].text || !Number.isFinite(lines[i].t)) issues.push(`第${i + 1}行内容或时间无效`);
      if (i && lines[i].t < lines[i - 1].t) issues.push(`第${i + 1}行时间倒序`);
      if (i && lines[i].t - lines[i - 1].t > 180) issues.push(`第${i + 1}行间隔异常`);
    }
    return { status: issues.length ? 'failed' : 'passed', provider: 'rules', confidence: issues.length ? 0 : 1, issues };
  }

  async function validateWithAstra(song, lines) {
    const rule = ruleValidate(lines);
    const base = (process.env.AI_BASE_URL || '').replace(/\/$/, '');
    const key = process.env.AI_API_KEY || '';
    if (process.env.LYRICS_VALIDATE !== '1' || !base || !key || rule.status === 'failed') return rule;

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 15000);
    try {
      const model = process.env.LYRICS_AI_MODEL || process.env.AI_MODEL || 'gpt-astra';
      const body = {
        model,
        temperature: 0,
        max_tokens: 300,
        messages: [
          { role: 'system', content: '你是KTV歌词质检器。只判断歌词是否像指定歌曲的正常歌词，不能改写歌词，严格只返回JSON：{"valid":true,"confidence":0.0,"issues":[]}。无法确认时valid为false。' },
          { role: 'user', content: JSON.stringify({ song: { title: song.title, artist: song.artist || '' }, lines: lines.map(x => x.text).slice(0, 160) }) },
        ],
      };
      const response = await fetch(`${base}/chat/completions`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${key}` },
        body: JSON.stringify(body),
        signal: controller.signal,
      });
      if (!response.ok) throw new Error(`AI HTTP ${response.status}`);
      const data = await response.json();
      const text = String(data.choices?.[0]?.message?.content || '');
      const match = text.match(/\{[\s\S]*\}/);
      if (!match) throw new Error('AI 未返回 JSON');
      const result = JSON.parse(match[0]);
      const confidence = Number(result.confidence);
      const valid = result.valid === true && Number.isFinite(confidence) && confidence >= 0.6;
      return {
        status: valid ? 'passed' : 'review',
        provider: model,
        confidence: Number.isFinite(confidence) ? Math.max(0, Math.min(1, confidence)) : 0,
        issues: Array.isArray(result.issues) ? result.issues.slice(0, 8).map(String) : [],
      };
    } catch (e) {
      return { status: 'unavailable', provider: process.env.LYRICS_AI_MODEL || process.env.AI_MODEL || 'gpt-astra', confidence: 0, issues: [e.message] };
    } finally {
      clearTimeout(timer);
    }
  }

  router.get('/:song_id', async (req, res) => {
    const song = db.prepare('SELECT id,title,artist,filename,filepath FROM songs WHERE id=?').get(req.params.song_id);
    if (!song) return res.status(404).json({ error: '歌曲不存在' });
    // 已烧录逐字字幕的 MV:字幕在画面里,浮层让位(ktv-tools 烧录成功后写的标记)
    try {
      if (song.filepath && fs.existsSync(`${song.filepath}.ktv-ok`)) {
        // Old videos only: subtitle bounds in quarter-second ticks, measured before deployment.
        const bounds = path.join(CACHE_DIR, `${song.id}.bands.json`);
        let bands;
        try {
          if (fs.existsSync(bounds)) {
            const data = JSON.parse(fs.readFileSync(bounds, 'utf8'));
            if (data.filename === song.filename && data.size === fs.statSync(song.filepath).size) bands = data.bands;
          }
        } catch (_) { /* Ignore obsolete bounds without duplicating the lyrics. */ }
        return res.json({ lyrics: null, burned: true, bands, source: '已内嵌逐字字幕' });
      }
    } catch (_) { /* 检测失败继续走正常流程 */ }
    const cacheFile = path.join(CACHE_DIR, `${song.id}.json`);
    try {
      const cached = JSON.parse(fs.readFileSync(cacheFile, 'utf8'));
      // 命中的永久用缓存;空结果一天内不重试,避免每首都白等一次超时
      if (cached.lyrics || cached.lookupVersion === 3 && Date.now() - (cached.fetched_at || 0) < 86400000) {
        if (cached.source) cached.source = simplify(cached.source);
        return res.json(enrichPayload(cached));
      }
    } catch (_) { /* 无缓存 */ }

    try {
      // 导入标题可能被截断在“知我（《剑来”，合唱歌手也常被平台分开标注。
      const title = song.title.match(/《([^《》]+)》/)?.[1] || song.title;
      const wantTitle = title.replace(/\s*[（(【『].*$/, '').replace(/^[《“]|[》”]$/g, '').trim() || title;
      const artists = (song.artist || '').split(/[&、,，/]|\s+(?:feat|ft)\.\s*/i).map(x=>x.trim())
        .filter(x=>x && !['未知歌手','片尾曲','主题曲','插曲','片头曲'].includes(x));
      const key = value => simplify(value.trim()).toLowerCase();
      const matches = (name, credits) => key(name) === key(wantTitle) &&
        (!artists.length || artists.some(a => key(credits).includes(key(a))));
      const query = `${wantTitle} ${artists.at(-1) || ''}`.trim();
      // 网易云搜索爱把翻唱/Live顶到前面(搜「晴天 周杰伦」首页全是翻唱),
      // 策略:逐页找,歌手已知时必须命中歌手(+3)才算数,找不到宁可无歌词。
      let best = null;
      for (let page = 0; page < 2 && !best; page++) {
        const q = encodeURIComponent(query);
        const search = await netease(`/api/search/get?s=${q}&type=1&offset=${page * 10}&limit=10`);
        for (const s of (search.result || {}).songs || []) {
          const name = s.name || '';
          const candidates = (s.artists || []).map(a => a.name);
          if (matches(name, candidates.join(','))) { best = s; break; }
        }
      }
      let lyrics = null;
      let source = '';
      if (best) {
        const lrc = await netease(`/api/song/lyric?id=${best.id}&lv=1&kv=1&tv=-1`);
        const parsed = parseLrc((lrc.lrc || {}).lyric);
        if (parsed.length >= 5) {
          lyrics = parsed;
          source = `网易云 · ${(best.artists || [])[0]?.name || ''}《${best.name}》`;
        }
      }
      if (!lyrics) {
        // QQ 音乐兜底:要求歌手命中且歌名匹配,跳过 Live/伴奏版
        const q = encodeURIComponent(query);
        const qqSearch = await qq(`/soso/fcgi-bin/client_search_cp?w=${q}&format=json&n=10`);
        const qqList = ((qqSearch.data || {}).song || {}).list || [];
        const qqBest = qqList.find(s => {
          const name = s.songname || '';
          const singers = (s.singer || []).map(a => a.name).join(',');
          return matches(name, singers);
        });
        if (qqBest) {
          const qly = await qq(`/lyric/fcgi-bin/fcg_query_lyric_new.fcg?songmid=${qqBest.songmid}&format=json&nobase64=1`);
          const parsed = parseLrc(qly.lyric);
          if (parsed.length >= 5) {
            lyrics = parsed;
            source = `QQ音乐 · ${(qqBest.singer || [])[0]?.name || ''}《${qqBest.songname}》`;
          }
        }
      }
      if (!lyrics) {
        // LRCLIB 作为公开 LRC 兜底。网易云/QQ 被限流或返回非 JSON 时，不能让整首歌变成 502。
        try {
          const q = encodeURIComponent(query);
          const r = await fetch(`https://lrclib.net/api/search?q=${q}`, { headers: { 'User-Agent': 'OpenKTV/1.0' }, signal: AbortSignal.timeout(6000) });
          const list = r.ok ? await r.json() : [];
          const hit = (Array.isArray(list) ? list : []).find(x => x.syncedLyrics &&
            matches(x.trackName || x.name || '', x.artistName || ''));
          if (hit) {
            const parsed = parseLrc(hit.syncedLyrics);
            if (parsed.length >= 5) {
              lyrics = parsed;
              source = `LRCLIB · ${hit.artistName || ''}《${hit.trackName || hit.name || song.title}》`;
            }
          }
        } catch (e) {
          log.warn('LYRICS', `LRCLIB 兜底失败(《${song.title}》): ${e.message}`);
        }
      }
      if (source) source = simplify(source);
      const validation = lyrics
        ? await validateWithAstra(song, lyrics)
        : { status: 'no-lyrics', provider: 'rules', confidence: 0, issues: ['没有找到匹配歌词'] };
      const payload = { lookupVersion: 3, lyrics, source, validation, fetched_at: Date.now() };
      try { fs.writeFileSync(cacheFile, JSON.stringify(payload)); } catch (_) { /* 缓存失败不影响返回 */ }
      log.info('LYRICS', `《${song.title}》${lyrics ? `取到 ${lyrics.length} 行(${source})` : '未找到匹配歌词'}${validation.status !== 'passed' ? ` 校验:${validation.status}` : ''}`);
      res.json(payload);
    } catch (e) {
      log.warn('LYRICS', `歌词获取失败(《${song.title}》): ${e.message}`);
      res.status(502).json({ lyrics: null, error: e.message });
    }
  });

  return router;
};
