"""YouTube MCP server for Claude Code.

Gives Claude tools to search YouTube, read video details and transcripts,
and grab screenshots (frames) from videos so it can research a topic.
"""

import json
import os
import shutil
import subprocess
import tempfile
from typing import Optional

import yt_dlp
from mcp.server.fastmcp import FastMCP, Image

mcp = FastMCP("youtube")

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
BASE_OPTS = {"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True}


def _url(video: str) -> str:
    """Accept a full URL or a bare 11-character video id."""
    video = video.strip()
    if len(video) == 11 and "/" not in video and "." not in video:
        return f"https://www.youtube.com/watch?v={video}"
    return video


def _ts(seconds: float) -> str:
    seconds = int(seconds or 0)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _parse_time(t) -> float:
    """'1:23', '1:02:03', '83' or 83 -> seconds."""
    if isinstance(t, (int, float)):
        return float(t)
    parts = [float(p) for p in str(t).strip().split(":")]
    total = 0.0
    for p in parts:
        total = total * 60 + p
    return total


def _info(url: str, **extra) -> dict:
    with yt_dlp.YoutubeDL({**BASE_OPTS, **extra}) as ydl:
        return ydl.extract_info(url, download=False)


@mcp.tool()
def youtube_search(query: str, max_results: int = 10, sort: str = "relevance") -> str:
    """Search YouTube for videos.

    Args:
        query: what to search for, e.g. "Claude Code custom skills tutorial"
        max_results: how many videos to return (1-50)
        sort: "relevance" (default) or "date" for newest first
    """
    n = max(1, min(int(max_results), 50))
    prefix = "ytsearchdate" if sort == "date" else "ytsearch"
    data = _info(f"{prefix}{n}:{query}", extract_flat="in_playlist", noplaylist=False)
    rows = []
    for i, e in enumerate(data.get("entries") or [], 1):
        if not e:
            continue
        rows.append({
            "rank": i,
            "title": e.get("title"),
            "channel": e.get("channel") or e.get("uploader"),
            "url": e.get("url") or f"https://www.youtube.com/watch?v={e.get('id')}",
            "duration": _ts(e.get("duration")) if e.get("duration") else None,
            "views": e.get("view_count"),
        })
    return json.dumps(rows, ensure_ascii=False, indent=1)


@mcp.tool()
def youtube_video_info(video: str, description_chars: int = 3000) -> str:
    """Get a video's details: title, channel, date, views, likes, length,
    description, tags, chapters and which caption languages exist.

    Args:
        video: YouTube URL or video id
        description_chars: cut the description to this many characters
    """
    i = _info(_url(video))
    out = {
        "title": i.get("title"),
        "channel": i.get("channel"),
        "channel_subscribers": i.get("channel_follower_count"),
        "upload_date": i.get("upload_date"),
        "duration": _ts(i.get("duration")),
        "views": i.get("view_count"),
        "likes": i.get("like_count"),
        "comments": i.get("comment_count"),
        "url": i.get("webpage_url"),
        "tags": (i.get("tags") or [])[:30],
        "chapters": [{"start": _ts(c["start_time"]), "title": c["title"]} for c in (i.get("chapters") or [])],
        "manual_captions": sorted((i.get("subtitles") or {}).keys()),
        "has_auto_captions": bool(i.get("automatic_captions")),
        "description": (i.get("description") or "")[:description_chars],
    }
    return json.dumps(out, ensure_ascii=False, indent=1)


def _pick_track(info: dict, lang: str):
    """Prefer human captions, then auto captions; prefer the asked language,
    then the video's own language, then English."""
    wanted = [lang, info.get("language"), "en", "en-US", "en-GB"]
    for source, kind in ((info.get("subtitles") or {}, "manual"),
                         (info.get("automatic_captions") or {}, "auto")):
        keys = list(source.keys())
        for w in wanted:
            if not w:
                continue
            for k in keys:
                if k == w or k.startswith(w + "-") or (kind == "auto" and k == f"{w}-orig"):
                    for f in source[k]:
                        if f.get("ext") == "json3":
                            return k, kind, f["url"]
    return None


@mcp.tool()
def youtube_transcript(video: str, lang: str = "en", start_char: int = 0,
                       max_chars: int = 40000, timestamps: bool = True) -> str:
    """Get the spoken words of a video (its captions), with timestamps.

    Long videos come back in pages: if the result says more text remains,
    call again with start_char set to the given next_start_char.

    Args:
        video: YouTube URL or video id
        lang: preferred language code, e.g. "en", "hi", "ta"
        start_char: where to start (for paging long transcripts)
        max_chars: page size in characters
        timestamps: put a [m:ss] mark every ~30 seconds
    """
    url = _url(video)
    info = _info(url)
    track = _pick_track(info, lang)
    if not track:
        return f"No captions found for this video. Caption languages: manual={list((info.get('subtitles') or {}).keys())}, auto available={bool(info.get('automatic_captions'))}"
    code, kind, sub_url = track
    with yt_dlp.YoutubeDL(BASE_OPTS) as ydl:
        raw = ydl.urlopen(sub_url).read().decode("utf-8")
    events = json.loads(raw).get("events", [])

    parts, last_mark = [], -999.0
    for ev in events:
        segs = ev.get("segs")
        if not segs:
            continue
        text = "".join(s.get("utf8", "") for s in segs).replace("\n", " ").strip()
        if not text:
            continue
        t = ev.get("tStartMs", 0) / 1000
        if timestamps and t - last_mark >= 30:
            parts.append(f"\n[{_ts(t)}] ")
            last_mark = t
        parts.append(text + " ")
    full = " ".join("".join(parts).split(" ")).strip()
    full = "\n".join(line.strip() for line in full.splitlines())

    page = full[start_char:start_char + max_chars]
    end = start_char + len(page)
    header = (f"# {info.get('title')}\nChannel: {info.get('channel')} | Length: {_ts(info.get('duration'))} | "
              f"Captions: {code} ({kind}) | chars {start_char}-{end} of {len(full)}\n\n")
    footer = f"\n\n[More text remains: call again with start_char={end}]" if end < len(full) else "\n\n[End of transcript]"
    return header + page + footer


CACHE_DIR = os.path.join(os.environ.get("LOCALAPPDATA", tempfile.gettempdir()), "youtube-mcp", "cache")
CACHE_DAYS = 2


def _prune_cache():
    import time
    if not os.path.isdir(CACHE_DIR):
        return
    cutoff = time.time() - CACHE_DAYS * 86400
    for name in os.listdir(CACHE_DIR):
        p = os.path.join(CACHE_DIR, name)
        try:
            if os.path.getmtime(p) < cutoff:
                os.remove(p)
        except OSError:
            pass


def _cached_video(url: str):
    """Download a 720p video-only copy once (YouTube blocks direct seeking),
    reuse it for later frame requests. Returns (path, duration_seconds)."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    _prune_cache()
    opts = {
        "quiet": True, "no_warnings": True, "noplaylist": True, "noprogress": True,
        "format":"bestvideo[height<=720][vcodec^=avc1]/bestvideo[height<=720]/best[height<=720]",
        "outtmpl": os.path.join(CACHE_DIR, "%(id)s_720.%(ext)s"),
        "concurrent_fragment_downloads": 8,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        path = ydl.prepare_filename(info)
    os.utime(path, None)
    return path, float(info.get("duration") or 0)


@mcp.tool()
def youtube_frames(video: str, times: Optional[list[str]] = None, count: int = 6,
                   width: int = 1280) -> list:
    """Take screenshots from a video so you can SEE what is on screen
    (slides, code, diagrams, demos).

    Args:
        video: YouTube URL or video id
        times: exact moments, e.g. ["0:45", "3:10", "12:00"]. If empty,
               takes `count` frames spread evenly across the video.
        count: number of evenly spread frames when `times` is empty (max 12)
        width: image width in pixels (max 1920)
    """
    url = _url(video)
    local, duration = _cached_video(url)
    if times:
        points = [_parse_time(t) for t in times][:12]
    else:
        n = max(1, min(int(count), 12))
        points = [duration * (k + 0.5) / n for k in range(n)]
    width = max(320, min(int(width), 1920))

    results: list = []
    tmp = tempfile.mkdtemp(prefix="ytframes_")
    try:
        for idx, t in enumerate(points):
            out = os.path.join(tmp, f"f{idx}.jpg")
            cmd = [FFMPEG, "-v", "error", "-ss", str(max(0, t)), "-i", local,
                   "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "4", "-y", out]
            subprocess.run(cmd, capture_output=True, timeout=90)
            if os.path.exists(out):
                with open(out, "rb") as fh:
                    results.append(f"Frame at {_ts(t)}")
                    results.append(Image(data=fh.read(), format="jpeg"))
            else:
                results.append(f"Could not grab frame at {_ts(t)}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return results


if __name__ == "__main__":
    # Local (Claude Code / desktop app): stdio.
    # Cloud (Hugging Face Space): set MCP_TRANSPORT=http and MCP_SECRET=<long random string>.
    # The endpoint is then https://<host>/<MCP_SECRET>/mcp - the secret in the path is the password.
    if os.environ.get("MCP_TRANSPORT") == "http":
        secret = os.environ.get("MCP_SECRET", "")
        if len(secret) < 24:
            raise SystemExit("MCP_SECRET must be set (24+ characters) when running over HTTP")
        mcp.settings.host = "0.0.0.0"
        mcp.settings.port = int(os.environ.get("PORT", "7860"))
        mcp.settings.streamable_http_path = f"/{secret}/mcp"
        mcp.settings.stateless_http = True
        # Host-header (DNS-rebinding) check only allows localhost by default, which
        # rejects the public cloud hostname with 421. The secret path is the guard here.
        from mcp.server.transport_security import TransportSecuritySettings
        mcp.settings.transport_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
        mcp.run(transport="streamable-http")
    else:
        mcp.run()
