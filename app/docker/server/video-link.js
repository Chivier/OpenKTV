// Resolve only single-video links. Never follow a shared URL to an arbitrary host.
const biliHosts = ['www.bilibili.com', 'bilibili.com', 'm.bilibili.com'];
const youtubeHosts = ['www.youtube.com', 'youtube.com', 'm.youtube.com', 'music.youtube.com'];
const headers = { 'user-agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36' };

function parseLink(query) {
  const match = query.match(/https?:\/\/[^\s，。！？【】<>]+/i) ||
    query.match(/^(?:(?:www\.|m\.|music\.)?(?:youtube\.com|bilibili\.com)|youtu\.be|b23\.tv)\/\S+/i);
  if (!match) return null;
  const raw = match[0].replace(/[),.!]+$/, '');
  const u = new URL(/^https?:/i.test(raw) ? raw : 'https://' + raw);
  if (u.username || u.password || u.port) throw new Error('Invalid authority');
  const host = u.hostname;
  if (host === 'b23.tv' && /^\/[\w-]+\/?$/.test(u.pathname)) {
    return { source: 'bilibili', short: true, url: 'https://b23.tv' + u.pathname };
  }
  if (biliHosts.includes(host)) {
    const id = u.pathname.match(/^\/video\/(BV[a-zA-Z0-9]{10}|av\d+)\/?$/)?.[1];
    const page = u.searchParams.get('p') || '1';
    if (!id || !/^[1-9]\d*$/.test(page)) throw new Error('Invalid Bilibili video');
    return { source: 'bilibili', id, page: Number(page),
      url: `https://www.bilibili.com/video/${id}/` + (u.searchParams.has('p') ? `?p=${page}` : '') };
  }
  let id;
  if (host === 'youtu.be') id = u.pathname.match(/^\/([^/]+)\/?$/)?.[1];
  if (youtubeHosts.includes(host)) {
    id = u.pathname === '/watch' ? u.searchParams.get('v') :
      u.pathname.match(/^\/(?:shorts|embed|live)\/([^/]+)\/?$/)?.[1];
  }
  if (!id || !/^[\w-]{11}$/.test(id)) throw new Error('Invalid video');
  return { source: 'youtube', id, url: `https://www.youtube.com/watch?v=${id}` };
}

async function preview(link, request = fetch) {
  const options = { headers, redirect: 'manual', signal: AbortSignal.timeout(12000) };
  if (link.short) {
    const res = await request(link.url, options);
    const location = res.headers.get('location');
    await res.body?.cancel();
    link = location && parseLink(location);
    if (!link || link.short || link.source !== 'bilibili') throw new Error('Invalid redirect');
  }
  const { source, id, url } = link;
  const endpoint = source === 'youtube' ?
    `https://www.youtube.com/oembed?format=json&url=${encodeURIComponent(url)}` : url;
  const response = await request(endpoint, options);
  if (!response.ok) throw new Error('Metadata unavailable');
  if (source === 'youtube') {
    const info = await response.json();
    if (!info.title) throw new Error('Missing title');
    return { source, url, title: info.title, channel: info.author_name, thumbnail: info.thumbnail_url };
  }
  const html = await response.text();
  const state = html.match(/window\.__INITIAL_STATE__=(\{.*?\});(?:\(function|<\/script>)/s);
  const video = state && JSON.parse(state[1]).videoData;
  if (!video?.title || (video.bvid !== id && `av${video.aid}` !== id)) throw new Error('Video mismatch');
  const part = video.pages?.[link.page - 1];
  if (!part) throw new Error('Missing part');
  const title = video.pages.length > 1 ? `${video.title} P${link.page} ${part.part}` : video.title;
  return { source, url: video.pages.length > 1 && !url.includes('?') ? url + '?p=1' : url,
    title, channel: video.owner?.name, thumbnail: video.pic,
    duration: `${Math.floor(part.duration / 60)}:${String(part.duration % 60).padStart(2, '0')}` };
}
module.exports = { parseLink, preview };
