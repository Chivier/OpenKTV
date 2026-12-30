"""ktv-tools:OpenKTV 的在线搜索 / 下载工具服务。

职责刻意收窄:B站 + YouTube 搜索、yt-dlp 下载、文件名规范化后落曲库目录。
下载最多预取一首,入库和 AI 处理保持单路串行。
下载映射随曲库持久化,主服务前端通过 /tasks 轮询展示进度。
"""

import json
import logging
import os
import shutil
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from statistics import median

import requests
from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel

from . import bilibili
from . import lyric_engine
from .video_identity import video_identity

LIBRARY_DIR = Path(os.environ.get("LIBRARY_DIR", "/library"))
STAGING_DIR = Path("/tmp/ktv-staging")
QUALITIES = {"480": 480, "720": 720, "1080": 1080}
# 仅 YouTube 走代理(B站等国内源必须直连,全局代理会被 CDN 掐 TLS)。
YTDLP_PROXY = os.environ.get("YTDLP_PROXY", "").strip()
_PROXY_DOMAINS = ("youtube.com", "youtu.be", "googlevideo.com")
# Demucs 分离配置:模型、单首限时、下载完是否自动接续分离(合成双音轨)。
DEMUCS_MODEL = os.environ.get("DEMUCS_MODEL", "htdemucs")
SEPARATE_TIMEOUT = int(os.environ.get("SEPARATE_TIMEOUT", "1800"))
AUTO_SEPARATE = os.environ.get("AUTO_SEPARATE", "1") == "1"
# 自动烧录歌词开关:烧进画面后播放时无法关闭,不想字幕就关掉这个,
# 电视浮层歌词(可隐藏/可校准)会自动接管。手动 /lyricize 不受此开关限制。
AUTO_LYRICS = os.environ.get("AUTO_LYRICS", "1") == "1"


def _proxy_args(url: str) -> list[str]:
    if YTDLP_PROXY and any(d in url for d in _PROXY_DOMAINS):
        return ["--proxy", YTDLP_PROXY]
    return []
# 文件名里的非法字符(NTFS/Windows 习惯 + 曲库 scanner 的分隔符歧义)
_UNSAFE_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]')

app = FastAPI(title="ktv-tools")

# ---------- 任务队列(下载预取 + 串行处理) ----------

tasks: dict[str, dict] = {}
_task_q: "queue.Queue[str]" = queue.Queue()
_ready: queue.Queue[tuple[dict, Path | None, threading.Event]] = queue.Queue(maxsize=1)
_tasks_lock = threading.RLock()
TASK_DB_PATH = LIBRARY_DIR / ".openktv-downloads.sqlite3"
_downloads: dict[str, str] = {}


def _file_stamp(filename: str) -> list[int] | None:
    # 删除后同名文件可能属于别的视频，不能仅凭路径命中旧映射。
    file = LIBRARY_DIR / filename
    try:
        info = file.stat()
    except FileNotFoundError:
        return None
    return [info.st_ino, info.st_size, info.st_mtime_ns] if file.is_file() else None


def _save_download(task: dict):
    # 每个视频只保留最近一次任务。下载日志和进度时间戳不需要恢复。
    payload = {k: v for k, v in task.items() if not k.startswith("_")}
    with sqlite3.connect(TASK_DB_PATH) as db:
        db.execute("INSERT OR REPLACE INTO downloads(video, payload) VALUES (?, ?)",
                   (task["video"], json.dumps(payload, ensure_ascii=False)))


def _restore_downloads():
    LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(TASK_DB_PATH) as db:
        db.execute("CREATE TABLE IF NOT EXISTS downloads(video TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        saved = [json.loads(row[0]) for row in db.execute("SELECT payload FROM downloads")]
    for task in sorted(saved, key=lambda item: item["created_at"]):
        tid = task["id"]
        tasks[tid] = task
        _downloads[task["video"]] = tid
        if task["status"] not in ("done", "failed"):
            task.update(status="queued", progress=0)
            _task_q.put(tid)


def _has_file(task: dict) -> bool:
    result = task.get("result")
    return bool(result and task.get("stamp") and task["stamp"] == _file_stamp(result["filename"]))


def _register(payload: dict) -> str:
    tid = uuid.uuid4().hex[:12]
    now = time.time()
    task = {
        "id": tid,
        "created_at": now,
        "stage_started_at": now,
        "stage_seconds": {},
        "status": "queued",
        "progress": 0,
        **payload,
    }
    with _tasks_lock:
        if "video" in task:
            _save_download(task)
            _downloads[task["video"]] = tid
        tasks[tid] = task
        _task_q.put(tid)
    return tid


def _stage(task: dict, status: str, progress: int | None = None, error: str | None = None):
    with _tasks_lock:
        now = time.time()
        previous = task["status"]
        task["stage_seconds"][previous] = task["stage_seconds"].get(previous, 0) + max(0, now - task["stage_started_at"])
        task.update(status=status, stage_started_at=now)
        if progress is not None:
            task["progress"] = progress
        if status in ("done", "failed"):
            task["finished_at"] = now
        if status == "failed":
            task.update(failed_stage=previous, error=error)


def _fail(task: dict, error: Exception):
    with _tasks_lock:
        _stage(task, "failed", error=str(error)[:500])
        if "video" in task:
            try:
                _save_download(task)
            except sqlite3.Error:
                logging.exception("无法记录失败任务 %s", task["id"])


def _download_worker():
    while True:
        tid = _task_q.get()
        task = tasks.get(tid)
        if not task:
            _task_q.task_done()
            continue
        downloaded = None
        try:
            if task.get("kind") not in ("separate", "lyricize", "audio2mv") and not _has_file(task):
                _stage(task, "downloading")
                downloaded = _ytdlp_download(task)
                _stage(task, "queued")
        except Exception as e:
            _cleanup_staging(task)
            _fail(task, e)
            _task_q.task_done()
            continue
        # 仅限制队列长度仍会提前下载第三首。等处理线程接手后再取下一项。
        taken = threading.Event()
        _ready.put((task, downloaded, taken))
        taken.wait()


def _worker():
    while True:
        task, downloaded, taken = _ready.get()
        taken.set()
        try:
            if task.get("kind") == "separate":
                _run_separate_task(task)
            elif task.get("kind") == "lyricize":
                _run_lyricize_task(task)
            elif task.get("kind") == "audio2mv":
                _run_audio2mv_task(task)
            else:
                _run_download_task(task, downloaded)
        except Exception as e:
            _fail(task, e)
        finally:
            _cleanup_staging(task)
            _ready.task_done()
            _task_q.task_done()


def _run_download_task(task: dict, downloaded: Path | None):
    if downloaded is not None:
        _stage(task, "moving")
        task["result"] = _finalize(downloaded, task)
        task["stamp"] = _file_stamp(task["result"]["filename"])
        if "video" in task:
            _save_download(task)
    # 单音轨且开启自动分离:同一任务接续 Demucs 阶段,产出双音轨后才算 done。
    if task["result"].get("audio_tracks") == 1 and AUTO_SEPARATE:
        merged = _separate_and_merge(LIBRARY_DIR / task["result"]["filename"], task)
        task["result"].update(merged)
        task["stamp"] = _file_stamp(merged["filename"])
        if "video" in task:
            _save_download(task)
    final_path = LIBRARY_DIR / task["result"]["filename"]
    if not AUTO_LYRICS:
        task["result"]["lyrics"] = "off"  # 全局开关关闭,浮层歌词接管
    elif task.get("ktv_source"):
        # KTV版素材自带专业字幕(通常还自带双音轨),不需要 AI 烧录
        (LIBRARY_DIR / f"{final_path.name}.ktv-ok").write_text("KTV版素材自带字幕", encoding="utf-8")
        task["result"]["lyrics"] = "native-ktv"
    elif task["result"].get("audio_tracks") == 2:
        task["result"].update(_burn_lyrics(final_path, task))
    with _tasks_lock:
        task["stamp"] = _file_stamp(final_path.name)
        _stage(task, "done", 100)
        if "video" in task:
            _save_download(task)


def _run_separate_task(task: dict):
    _stage(task, "preparing")
    merged = _separate_and_merge(LIBRARY_DIR / task["file"], task)
    result = task.get("result") or {}
    result.update(merged)
    task["result"] = result
    if AUTO_LYRICS and result.get("audio_tracks") == 2:
        result.update(_burn_lyrics(LIBRARY_DIR / task["file"], task))
    _stage(task, "done", 100)


def _vocals_sidecar(file: Path) -> Path | None:
    """真·人声stem旁车文件;没有则 None(烧录时退回相减法,质量打折)。"""
    p = LIBRARY_DIR / f"{Path(file).stem}.vocals.m4a"
    return p if p.is_file() else None


def _ensure_vocals_stem(src: Path, task: dict) -> Path | None:
    """给存量双音轨MV补人声stem:没有就跑一次 demucs(只取人声,不动曲库文件)。"""
    existing = _vocals_sidecar(src)
    if existing:
        return existing
    _stage(task, "separating", 40)
    out = LIBRARY_DIR / f"{src.stem}.vocals.m4a"
    staging = _staging(task)
    tmp = staging / "vocals.m4a"
    staging.mkdir(parents=True, exist_ok=True)  # demucs 直接写这个路径,目录不存在会静默失败
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.demucs_sep", str(src),
         str(staging / "instrumental.m4a"), DEMUCS_MODEL, str(tmp)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        cwd="/srv", env=_clean_env(),
    )
    timer = threading.Timer(SEPARATE_TIMEOUT, proc.kill)
    timer.start()
    for line in proc.stdout:
        digits = line.strip().rsplit("|", 1)[-1]
        if line.startswith("[sep]|") and digits.isdigit():
            task["progress"] = 40 + int(digits) * 45 // 100
    code = proc.wait()
    timer.cancel()
    if code != 0 or not tmp.is_file():
        return None
    shutil.move(str(tmp), str(out))
    return out


def _run_lyricize_task(task: dict):
    _stage(task, "preparing")
    src = LIBRARY_DIR / task["file"]
    _ensure_vocals_stem(src, task)
    info = _burn_lyrics(src, task)
    task["result"] = {"filename": src.name, "audio_tracks": _probe_audio_tracks(src), **info}
    _stage(task, "done", 100)


# ---------- 搜索 ----------


@app.get("/search")
def search(q: str, source: str = "auto", limit: int = 20):
    if not q.strip():
        raise HTTPException(400, "关键词为空")
    limit = max(1, min(limit, 30))
    bili_err = None
    if source in ("auto", "bilibili"):
        try:
            hits, _ = bilibili.search(q, limit=limit)
            # 调研结论:B站有专司KTV素材的UP主(经典800首双音轨合集/KTV必点200首/
            # 港台版修复等),但它们未必出现在普通关键词的首页。没有KTV版命中时,
            # 自动用 "q KTV" 二搜一轮,把KTV版合并到结果顶部(前端会再按ktv标排序)。
            if source == "bilibili":
                return {"source": "bilibili", "results": _merge_ktv_second_pass(q, hits, limit)}
            if hits:
                return {"source": "bilibili", "results": _merge_ktv_second_pass(q, hits, limit)}
        except bilibili.BilibiliUnavailable as e:
            bili_err = str(e)
    yt = _youtube_search(q, limit)
    if yt:
        return {"source": "youtube", "results": yt}
    if bili_err:
        raise HTTPException(502, f"B站搜索失败: {bili_err},YouTube 也没有结果")
    return {"source": source, "results": []}


def _ktv_plausible(item: dict) -> bool:
    """KTV二搜结果的准入:必须带KTV标记,且是单曲时长(3-9分钟),滤掉合集/教学。
    纯伴奏版(无人声)也排除:分离无从谈起,做不出原唱/伴唱双轨。"""
    if not item.get("ktv"):
        return False
    if re.search(r"伴奏版|纯伴奏|纯音乐|instrumental", item.get("title") or "", re.I):
        return False
    dur = item.get("duration") or ""
    parts = [int(x) for x in dur.split(":") if x.isdigit()]
    secs = parts[0] * 60 + parts[1] if len(parts) == 2 else (
        parts[0] * 3600 + parts[1] * 60 + parts[2] if len(parts) == 3 else 0)
    return 150 <= secs <= 560


def _merge_ktv_second_pass(q: str, hits: list[dict], limit: int) -> list[dict]:
    if any(h.get("ktv") for h in hits):
        return hits
    try:
        extra, _ = bilibili.search(f"{q} KTV", limit=8)
    except bilibili.BilibiliUnavailable:
        return hits
    keep = [e for e in extra if _ktv_plausible(e) and e["video_id"] not in
            {h["video_id"] for h in hits}][:5]
    return keep + hits if keep else hits


def _youtube_search(q: str, limit: int) -> list[dict]:
    """yt-dlp 的 ytsearch 平铺抽取:只要元数据,不下载。"""
    cmd = [
        "yt-dlp", "-J", "--flat-playlist", "--no-warnings",
        *_proxy_args("youtube.com"),
        f"ytsearch{limit}:{q}",
    ]
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=60, env=_clean_env()
        )
        if out.returncode != 0:
            return []
        data = json.loads(out.stdout or "{}")
    except Exception:
        return []
    results = []
    for e in data.get("entries") or []:
        if not e.get("id"):
            continue
        secs = e.get("duration") or 0
        duration = (
            f"{secs // 60}:{secs % 60:02d}" if isinstance(secs, (int, float)) and secs else ""
        )
        thumb = ""
        for t in e.get("thumbnails") or []:
            thumb = t.get("url", "") or thumb
        results.append(
            {
                "video_id": e["id"],
                "title": (e.get("title") or "").strip(),
                "url": f"https://www.youtube.com/watch?v={e['id']}",
                "channel": (e.get("channel") or e.get("uploader") or "").strip(),
                "duration": duration,
                "thumbnail": thumb,
                "source": "youtube",
            }
        )
    return results


@app.get("/thumbnail")
def thumbnail(url: str):
    got = bilibili.fetch_thumbnail(url)
    if not got:
        raise HTTPException(404, "封面获取失败")
    body, content_type = got
    return Response(content=body, media_type=content_type)


# ---------- 下载 ----------


class DownloadBody(BaseModel):
    url: str
    title: str
    artist: str = ""
    quality: str = "720"
    ktv: bool = False  # KTV版素材:自带烧录字幕,跳过歌词内嵌;双音轨则连分离也跳过


@app.post("/download")
def download(body: DownloadBody):
    if not body.url.startswith(("http://", "https://")):
        raise HTTPException(400, "非法 URL")
    if body.quality not in QUALITIES:
        body.quality = "720"
    artist, title = _guess_artist_title(body.artist.strip(), body.title.strip())
    if not title:
        raise HTTPException(400, "歌名为空")
    ktv_source = body.ktv or bool(re.search(r"KTV|卡拉OK|卡拉ok| Karaoke", body.title, re.I))
    try:
        key, url = video_identity(body.url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except requests.RequestException as exc:
        raise HTTPException(502, "B 站短链接解析失败") from exc
    with _tasks_lock:
        old = tasks.get(_downloads.get(key))
        if old and old["status"] != "failed":
            if old["status"] != "done" or _has_file(old):
                return {"task_id": old["id"], "reused": True}
        payload = {"video": key, "url": url, "artist": artist, "title": title,
                   "quality": body.quality, "ktv_source": ktv_source}
        if old and _has_file(old):
            payload.update(result=old["result"].copy(), stamp=old["stamp"])
        return {"task_id": _register(payload), "reused": False}


def _clean_env() -> dict:
    """子进程环境去掉代理变量,防止国内源被宿主机代理误伤。"""
    env = dict(os.environ)
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(k, None)
    return env


def _ytdlp_download(task: dict) -> Path:
    staging = _staging(task)
    staging.mkdir(parents=True, exist_ok=True)
    out_tmpl = str(staging / "dl.%(ext)s")
    height = QUALITIES[task["quality"]]
    fmt = (
        f"bestvideo[height<={height}]+bestaudio/"
        f"best[height<={height}]/best"
    )
    cmd = [
        "yt-dlp",
        "--newline",
        "--progress",
        "--progress-template", "download:PROG %(progress._percent_str)s",
        "-f", fmt,
        "--merge-output-format", "mp4",
        "--no-playlist",
        "--no-part",
        "--concurrent-fragments", "8",
        "--socket-timeout", "20",
        "--retries", "8",
        "--fragment-retries", "8",
        *_proxy_args(task["url"]),
        "-o", out_tmpl,
        task["url"],
    ]
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, cwd=str(staging), env=_clean_env(),
        start_new_session=True,
    )

    def _feed(task: dict, proc) -> None:
        for line in proc.stdout:
            line = line.strip()
            # 留最后 800 字符输出,失败时附在错误里(否则 yt-dlp 的报错无从排查)
            task["_tail"] = ((task.get("_tail") or "") + "\n" + line)[-800:]
            if line.startswith("PROG"):
                try:
                    task["progress"] = max(
                        0, min(95, int(float(line[4:].strip().rstrip("%"))))
                    )
                    task["_last_progress_ts"] = time.time()
                except ValueError:
                    pass

    reader = threading.Thread(target=_feed, args=(task, proc), daemon=True)
    reader.start()
    # 看门狗:B站 CDN 偶尔抽到坏节点会无限悬挂,120 秒没有任何输出就杀掉报错。
    last_output = time.time()
    stall_limit = int(os.environ.get("DOWNLOAD_STALL_TIMEOUT", "120"))
    while proc.poll() is None:
        time.sleep(2)
        # reader 线程更新过进度即视为活跃(用任务进度键的写入时间近似)
        if task.get("_last_progress_ts", 0) > last_output:
            last_output = task["_last_progress_ts"]
        if time.time() - last_output > stall_limit and proc.poll() is None:
            # start_new_session 使 pid 等于进程组 ID。回收下载进程后再清理暂存目录。
            os.killpg(proc.pid, 15)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, 9)
                proc.wait()
            reader.join(timeout=5)
            raise RuntimeError(f"下载停滞超过{stall_limit}秒,已终止(通常是 CDN 节点悬挂),可重试")
    reader.join(timeout=5)
    code = proc.returncode
    files = [p for p in staging.iterdir() if p.is_file()]
    if code != 0 or not files:
        tail = (task.get("_tail") or "").strip()[-400:]
        raise RuntimeError(f"yt-dlp 退出码 {code},未产出文件。输出尾部: {tail}")
    return max(files, key=lambda p: p.stat().st_mtime)


def _sanitize(name: str) -> str:
    return _UNSAFE_CHARS.sub(" ", name).strip(" .") or "未命名"


def _guess_artist_title(artist: str, title: str) -> tuple[str, str]:
    """歌手没填时,从视频标题里猜:优先 "歌手《歌名》",其次 "歌手 - 歌名"。

    B站标题常见 "周杰伦《晴天》MV官方版"、"晴天- 周杰伦(KTV版)" 这类;
    猜不出就整段当歌名,曲库 scanner 本来也接受纯歌名文件。
    """
    title = _sanitize(title)
    if artist:
        return _sanitize(artist), title
    cleaned = re.sub(r"^[【\[][^】\]]{1,12}[】\]]\s*", "", title)
    m = re.search(r"([\w\u4e00-\u9fff·&'()]+?)\s*《(.+?)》", cleaned)
    if m:
        return m.group(1).strip(), _clean_noise(m.group(2))
    for sep in (" - ", " – ", " — ", "- ", " -"):
        if sep in cleaned:
            head, tail = cleaned.split(sep, 1)
            head, tail = head.strip(), tail.strip()
            if head and tail:
                return head, _clean_noise(tail)
    return "", _clean_noise(cleaned)


def _clean_noise(title: str) -> str:
    """去掉歌名尾巴上的 MV/KTV/官方版 等宣传词。"""
    return re.sub(
        r"\s*[\(\[【]?(MV|KTV|官方版|官方MV|完整版|高清)(版)?[\)\]】]?\s*$",
        "", title, flags=re.IGNORECASE,
    ).strip() or title


def _finalize(file: Path, task: dict) -> dict:
    """规范化命名 → 探测音轨数 → 落曲库目录。"""
    name = _sanitize(f"{task['artist']} - {task['title']}" if task["artist"] else task["title"])
    ext = file.suffix.lower() or ".mp4"
    LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
    target = LIBRARY_DIR / f"{name}{ext}"
    # 同名不同视频和分 P 还要避开分离后的 MKV，防止覆盖另一条映射。
    if target.exists() or target.with_suffix(".mkv").exists():
        target = LIBRARY_DIR / f"{name} [{task['id']}]{ext}"
    shutil.move(str(file), str(target))
    target = Path(target)
    return {
        "filename": target.name,
        "audio_tracks": _probe_audio_tracks(target),
    }


def _probe_audio_tracks(file: Path) -> int:
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "a",
                "-show_entries", "stream=index", "-of", "csv=p=0", str(file),
            ],
            capture_output=True, text=True, timeout=30,
        )
        return len([l for l in out.stdout.splitlines() if l.strip()])
    except Exception:
        return 1


def _staging(task: dict) -> Path:
    return STAGING_DIR / task["id"]


def _cleanup_staging(task: dict):
    shutil.rmtree(_staging(task), ignore_errors=True)


def _run_ffmpeg(args: list[str], timeout: int) -> None:
    out = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=_clean_env())
    if out.returncode != 0:
        raise RuntimeError(f"ffmpeg 失败: {out.stderr[-400:]}")


def _separate_and_merge(src: Path, task: dict) -> dict:
    """Demucs 分离伴奏并合成双音轨 MKV:音轨1=原唱,音轨2=AI 伴奏。

    幂等:已是双音轨的文件直接返回,不重复算(NAS 上一首 5-10 分钟,浪费不起)。
    分离跑在独立子进程里(app/demucs_sep.py):torch 的 OOM/崩溃不连累本服务,
    且带真实分段进度([sep]|NN → 40%~85%)。中间产物用完即删。
    """
    if not src.is_file():
        raise RuntimeError(f"曲库中没有该文件: {src.name}")
    if _probe_audio_tracks(src) >= 2:
        return {"filename": src.name, "audio_tracks": 2, "skipped": True}

    staging = _staging(task)
    staging.mkdir(parents=True, exist_ok=True)
    instrumental = staging / "instrumental.m4a"

    _stage(task, "separating", 40)
    vocals_sidecar = LIBRARY_DIR / f"{src.stem}.vocals.m4a"
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "app.demucs_sep",
            str(src), str(instrumental), DEMUCS_MODEL,
            *( [str(staging / "vocals.m4a")] if not vocals_sidecar.exists() else [] ),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        cwd="/srv", env=_clean_env(),
    )
    # 总超时看门狗:readline 会阻塞,首次运行还要下模型权重,靠 Timer 兜底。
    timer = threading.Timer(SEPARATE_TIMEOUT, proc.kill)
    timer.start()
    for line in proc.stdout:
        digits = line.strip().rsplit("|", 1)[-1]
        if line.startswith("[sep]|") and digits.isdigit():
            task["progress"] = 40 + int(digits) * 45 // 100
    code = proc.wait()
    timer.cancel()
    if code != 0 or not instrumental.is_file():
        err = (proc.stderr.read() or "")[-300:] if proc.stderr else ""
        raise RuntimeError(f"Demucs 分离失败(退出码 {code}): {err}")

    _stage(task, "merging", 90)
    merged = staging / "merged.mkv"
    _run_ffmpeg(
        [
            "ffmpeg", "-y", "-i", str(src), "-i", str(instrumental),
            "-map", "0:v?", "-map", "0:a:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a:0", "aac", "-b:a", "192k", "-c:a:1", "copy",
            "-disposition:a:0", "default", "-disposition:a:1", "none",
            str(merged),
        ],
        900,
    )

    final = LIBRARY_DIR / f"{src.stem}.mkv"
    src.unlink(missing_ok=True)
    if final.exists():
        final.unlink()
    shutil.move(str(merged), str(final))
    staged_vocals = staging / "vocals.m4a"
    if staged_vocals.is_file() and not vocals_sidecar.exists():
        shutil.move(str(staged_vocals), str(vocals_sidecar))  # 歌词对齐/AI评分的人声参考
    return {"filename": final.name, "audio_tracks": _probe_audio_tracks(final)}


def _burn_lyrics(file: Path, task: dict) -> dict:
    """取词→人声对齐→ASS逐字→烧进视频(音轨无损copy)。成功后写 .ktv-ok 标记,
    主服务的歌词接口看到标记就让浮层让位(字幕已经在画面里了)。"""
    try:
        title = task.get("title") or file.stem
        artist = task.get("artist") or ""
        _stage(task, "lyrics", 92)
        got = lyric_engine.process(file, title, artist, vocals_path=_vocals_sidecar(file))
        if not got:
            return {"lyrics": "no-lyrics"}
        ass_text, source, fit_summary = got
        staging = _staging(task)
        staging.mkdir(parents=True, exist_ok=True)
        ass_path = staging / "lyric.ass"
        ass_path.write_text(ass_text, encoding="utf-8")
        out = staging / "burned.mkv"
        # 用系统 ffmpeg(带 libass);静态 ffmpeg 无字幕滤镜。中文字体由镜像内置。
        cmd = [
            "/usr/bin/ffmpeg", "-y", "-v", "error",
            "-i", str(file),
            "-map", "0",  # 默认流选择只会留一条音轨,-map 0 保住双音轨
            "-vf", f"ass={ass_path}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-c:a", "copy",
            "-max_muxing_queue_size", "4096",
            str(out),
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, env=_clean_env())
        if r.returncode != 0 or not out.is_file():
            raise RuntimeError(f"烧录失败: {r.stderr[-300:]}")
        shutil.move(str(out), str(file))  # 跨设备(/tmp→卷)不能用 rename/replace
        (LIBRARY_DIR / f"{file.name}.ktv-ok").write_text(source, encoding="utf-8")
        return {"lyrics": "burned", "lyric_source": source, "lyric_fit": fit_summary}
    except Exception as e:  # 烧录失败不影响歌曲可用性
        return {"lyrics": "failed", "lyric_error": str(e)[:200]}


# ---------- 音频转 MV(纯 mp3/flac 兜底) ----------

AUDIO_EXT = {".mp3", ".flac", ".wav", ".m4a", ".ogg", ".ape", ".wma"}
FONT_CJK = "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc"


def _find_audio(rel: str) -> Path | None:
    """按 相对路径/文件名 在曲库目录和音乐目录(/music, 如 musicdl 库)找音频。

    musicdl 的目录结构是 歌手/专辑/歌名 - 歌曲ID.mp3,调用方往往只知道文件名,
    所以精确路径找不到时,在两个根目录下递归按文件名搜一层兜底。
    """
    cand = Path(str(rel).replace("\\", "/"))
    if cand.suffix.lower() not in AUDIO_EXT:
        return None
    for base in (LIBRARY_DIR, Path("/music")):
        p = base / cand
        try:
            if p.is_file() and base in p.resolve().parents:
                return p
        except OSError:
            continue
    name = cand.name
    for base in (LIBRARY_DIR, Path("/music")):
        if not base.is_dir():
            continue
        for root, _dirs, files in os.walk(base):
            if name in files:
                return Path(root) / name
    return None


def _audio_meta(audio: Path) -> tuple[str, str]:
    """从 musicdl 式路径解析歌手/歌名:歌手=一级目录,歌名=stem 去掉" - 数字ID"。"""
    rel = None
    for base in (Path("/music"), LIBRARY_DIR):
        try:
            rel = audio.resolve().relative_to(base.resolve())
            break
        except ValueError:
            continue
    artist = ""
    if rel and len(rel.parts) > 1:
        head = rel.parts[0]
        if head and not head.replace(".", "").isdigit():
            artist = _sanitize(head)
    stem = audio.stem
    m = re.match(r"^(.+?)\s*-\s*\d{6,}$", stem)
    title = _clean_noise(m.group(1).strip()) if m else stem
    if not artist:
        artist, title = _guess_artist_title("", title)
    return artist, _sanitize(title)


def _wrap_audio(src: Path, task: dict) -> Path:
    """纯音频 → 静态背景 MKV(歌名/歌手画面),之后完全复用分离+烧录管线。"""
    _stage(task, "wrapping", 5)
    staging = _staging(task)
    staging.mkdir(parents=True, exist_ok=True)

    def esc(t: str) -> str:
        return _sanitize(t).replace(":", " ").replace("'", "")[:28]

    title_s = esc(task.get("title") or src.stem)
    artist_s = esc(task.get("artist") or "未知歌手")
    bg = staging / "bg.png"
    _run_ffmpeg([
        "/usr/bin/ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "color=c=0x0e0e22:s=1280x720:d=1",
        "-vf", (
            f"drawtext=fontfile={FONT_CJK}:text='{title_s}':"
            "fontcolor=0xE8E8FF:fontsize=72:x=(w-text_w)/2:y=h/2-70,"
            f"drawtext=fontfile={FONT_CJK}:text='{artist_s}':"
            "fontcolor=0x9A9AC2:fontsize=40:x=(w-text_w)/2:y=h/2+30,"
            "drawtext=fontfile=" + FONT_CJK + ":text='OpenKTV':"
            "fontcolor=0x5A5A88:fontsize=26:x=(w-text_w)/2:y=h-70"
        ),
        "-frames:v", "1", str(bg),
    ], 60)

    wrapped = staging / "wrapped.mkv"
    # 12fps 足够字幕扫光平滑;静态画面编码开销极小
    _run_ffmpeg([
        "/usr/bin/ffmpeg", "-y", "-v", "error",
        "-loop", "1", "-i", str(bg), "-i", str(src),
        "-map", "0:v", "-map", "1:a",
        "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage",
        "-r", "12", "-g", "48", "-pix_fmt", "yuv420p",
        "-c:a", "copy", "-shortest", str(wrapped),
    ], 1800)
    return wrapped


def _run_audio2mv_task(task: dict):
    _stage(task, "preparing")
    audio = Path(task["file"]) if Path(task["file"]).is_file() else _find_audio(task["file"])
    if not audio:
        raise RuntimeError(f"音频文件不存在: {task['file']}")
    wrapped = _wrap_audio(audio, task)
    name = _sanitize(f"{task['artist']} - {task['title']}" if task.get("artist") else task["title"])
    base = LIBRARY_DIR / f"{name}.mkv"
    shutil.move(str(wrapped), str(base))
    merged = _separate_and_merge(base, task)
    result = {"filename": merged["filename"], **merged}
    if AUTO_LYRICS and merged.get("audio_tracks") == 2:
        result.update(_burn_lyrics(LIBRARY_DIR / merged["filename"], task))
    task["result"] = result
    _stage(task, "done", 100)


class AudioBody(BaseModel):
    filename: str


@app.post("/audio2mv")
def audio2mv(body: AudioBody):
    """纯音频转 MV:静态背景包装 → AI分离双音轨 → 逐字字幕烧录,一步到位。"""
    audio = _find_audio(body.filename)
    if not audio:
        raise HTTPException(404, f"没找到音频(支持{','.join(sorted(AUDIO_EXT))}): {body.filename}")
    artist, title = _audio_meta(audio)
    tid = _register({
        "kind": "audio2mv", "file": str(audio),
        "artist": artist, "title": title or audio.stem,
    })
    return {"task_id": tid, "artist": artist, "title": title}


class LyricizeBody(BaseModel):
    filename: str
    title: str = ""
    artist: str = ""


@app.post("/lyricize")
def lyricize(body: LyricizeBody):
    """给已有双音轨 MV 补内嵌逐字歌词(需先分离,对齐依赖原唱-伴奏的人声差)。"""
    fname = Path(str(body.filename).replace("\\", "/")).name
    src = LIBRARY_DIR / fname
    if not src.is_file():
        raise HTTPException(404, f"曲库中没有该文件: {fname}")
    if _probe_audio_tracks(src) < 2:
        raise HTTPException(400, "先补伴唱(双音轨)才能精准对齐歌词")
    if (LIBRARY_DIR / f"{fname}.ktv-ok").exists():
        return {"task_id": None, "skipped": True}
    guessed_artist, guessed_title = _guess_artist_title(body.artist, body.title or src.stem)
    artist = body.artist.strip() or guessed_artist
    title = body.title.strip() or guessed_title
    tid = _register({"kind": "lyricize", "file": fname, "artist": artist, "title": title or fname})
    return {"task_id": tid}


class SeparateBody(BaseModel):
    filename: str


@app.post("/separate")
def separate(body: SeparateBody):
    """对曲库内已有的单音轨文件补伴唱(主服务传来的 filename 可能带 library1/ 前缀)。"""
    fname = Path(str(body.filename).replace("\\", "/")).name  # 只取文件名,防目录穿越
    src = LIBRARY_DIR / fname
    if not src.is_file():
        raise HTTPException(404, f"曲库中没有该文件: {fname}")
    if _probe_audio_tracks(src) >= 2:
        return {"task_id": None, "skipped": True}
    artist, title = _guess_artist_title("", src.stem)
    tid = _register(
        {"kind": "separate", "file": fname, "artist": artist, "title": title or fname}
    )
    return {"task_id": tid}


# ---------- 任务状态 ----------


def _task_views(detail_id: str | None = None):
    # 同类成功任务从各阶段开始到结束的实际耗时，包含后续可选步骤，排除排队。
    samples = {}
    for task in tasks.values():
        if task["status"] != "done":
            continue
        remaining = 0
        for stage, seconds in reversed(task["stage_seconds"].items()):
            if stage == "queued":
                continue
            remaining += seconds
            key = (task.get("kind"), task.get("ktv_source"), stage)
            samples.setdefault(key, []).append(remaining)

    # 活跃任务全部可见，长队列也保留最近的终态（包括刚失败的任务）。
    terminal = [tid for tid, t in tasks.items() if t["status"] in ("done", "failed")]
    limit = max(10, 50 - (len(tasks) - len(terminal)))
    recent = {detail_id} if detail_id else set(terminal[-limit:])
    now = time.time()
    ahead = wait = 0
    views = {}
    for tid, task in tasks.items():
        status = task["status"]
        if status in ("done", "failed") and tid not in recent:
            continue
        queued = status == "queued"
        times = task["stage_seconds"].copy()
        view = {k: task.get(k) for k in ("id", "title", "artist", "status", "progress", "error",
                                        "created_at", "stage_started_at", "finished_at", "failed_stage")}
        view["result"] = task["result"].copy() if task.get("result") is not None else None
        view["elapsed_seconds"] = max(0, int(task.get("finished_at", now) - task["created_at"]))
        view["queue_ahead"] = ahead if queued else 0
        view["eta_seconds"] = 0 if status == "done" else None
        if status not in ("done", "failed"):
            times[status] = times.get(status, 0) + max(0, now - task["stage_started_at"])
            stage = ("preparing" if task.get("kind") else "downloading") if queued else status
            if queued and ("downloading" in times or task.get("stamp")):
                stage = "moving" if not task.get("stamp") else "separating"
            history = samples.get((task.get("kind"), task.get("ktv_source"), stage), [])
            # 前序耗时未知、样本不足或已经超出估计时，不给出虚假的倒计时。
            if wait is not None and len(history) >= 2:
                left = median(history[-10:]) - (0 if queued else times[status])
                if left > 0:
                    view["eta_seconds"] = wait + max(1, round(left))
            wait = view["eta_seconds"]
            ahead += 1
        view["stage_seconds"] = {k: round(v, 3) for k, v in times.items()}
        views[tid] = view
    return views


@app.get("/tasks")
def list_tasks():
    with _tasks_lock:
        return list(reversed(_task_views().values()))


@app.get("/tasks/{tid}")
def get_task(tid: str):
    with _tasks_lock:
        if tid not in tasks:
            raise HTTPException(404, "任务不存在")
        return _task_views(tid)[tid]


@app.get("/health")
def health():
    return {"ok": True, "library": str(LIBRARY_DIR)}


# 所有处理函数就绪后再消费重启时恢复的任务。
_restore_downloads()
threading.Thread(target=_worker, daemon=True).start()
threading.Thread(target=_download_worker, daemon=True).start()
