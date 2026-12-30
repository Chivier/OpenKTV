"""下载入口统一平台视频标识。标题、清晰度和分享参数不参与匹配。"""

import re
from urllib.parse import parse_qs, urlsplit

import requests

from . import bilibili


# B 站 AV 号对应的 BV 编码，离线转换避免每次提交都请求元数据。
def _bvid(aid: int) -> str:
    if not 0 < aid < 1 << 51:
        raise ValueError('非法 AV 号')
    alphabet = 'FcwAPNKTMug3GV5Lj7EJnHpWsx4tb8haYeviqBz6rkCy12mUSDQX9RdoZf'
    number = ((1 << 51) | aid) ^ 23442827791579
    chars = list('BV1000000000')
    for i in range(11, 2, -1):
        number, digit = divmod(number, 58)
        chars[i] = alphabet[digit]
    chars[3], chars[9] = chars[9], chars[3]
    chars[4], chars[7] = chars[7], chars[4]
    return ''.join(chars)


def video_identity(url: str) -> tuple[str, str]:
    """返回去重键和实际下载地址。未知平台只复用完全相同的 URL。"""
    parts = urlsplit(url)
    page = parse_qs(parts.query).get('p', ['1'])[0]
    if parts.netloc.lower() == 'b23.tv':
        if not re.fullmatch(r'/[\w-]+/?', parts.path):
            raise ValueError('非法 B 站短链接')
        with requests.Session() as session:
            session.trust_env = False
            with session.get('https://b23.tv' + parts.path, headers={'User-Agent': bilibili.USER_AGENT},
                             allow_redirects=False, stream=True, timeout=12) as response:
                parts = urlsplit(response.headers.get('Location', ''))
        if parts.scheme not in ('http', 'https') or parts.netloc.lower() not in BILI_HOSTS:
            raise ValueError('无法解析 B 站短链接')
        page = parse_qs(parts.query).get('p', [page])[0]
    host = parts.netloc.lower()
    path = parts.path.rstrip('/')
    if host in BILI_HOSTS:
        match = re.fullmatch(r'/video/(BV[0-9A-Za-z]{10}|av\d+)', path, re.I)
        if match:
            if not re.fullmatch('[1-9][0-9]*', page):
                raise ValueError('非法分 P')
            raw = match[1]
            bv = _bvid(int(raw[2:])) if raw[:2].lower() == 'av' else 'BV' + raw[2:]
            return f'bilibili:{bv}:{page}', f'https://www.bilibili.com/video/{bv}/?p={page}'
        if urlsplit(url).netloc.lower() == 'b23.tv':
            raise ValueError('短链接未指向单个视频')
    video_id = ''
    if host == 'youtu.be':
        video_id = path[1:]
    elif host in ('youtube.com', 'www.youtube.com', 'music.youtube.com', 'm.youtube.com'):
        if path == '/watch':
            video_id = parse_qs(parts.query).get('v', [''])[0]
        elif match := re.fullmatch(r'/(?:shorts|embed|live)/([\w-]+)', path):
            video_id = match[1]
    if re.fullmatch('[a-zA-Z0-9_-]{11}', video_id):
        return f'youtube:{video_id}', f'https://www.youtube.com/watch?v={video_id}'
    return 'url:' + url, url


BILI_HOSTS = {'bilibili.com', 'www.bilibili.com', 'm.bilibili.com'}
