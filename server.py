"""YouTube MCP server for Claude Code / Claude desktop / claude.ai.

Gives Claude tools to search YouTube, read video details and transcripts,
and grab screenshots (frames) from videos so it can research a topic.

Access "modes" (how yt-dlp talks to YouTube). On a home PC "plain" just works.
On a cloud server YouTube often answers "Sign in to confirm you're not a bot",
so the server tries these in order (YT_MODES env var) and remembers the first
one that works:
  plain   - default yt-dlp
  ipv4    - force IPv4 (cloud IPv6 ranges are often scored worse)
  pot     - ipv4 + PO token from the bgutil provider server (127.0.0.1:4416)
  warp    - pot + traffic through Cloudflare WARP (socks5 127.0.0.1:40000)
  cookies - pot + cookies of a (spare!) Google account
            (YT_COOKIES / YT_COOKIES_B64 env, or Render secret file cookies.txt)
Plus the official YouTube Data API (YT_API_KEY) as a fallback for search/info.
"""

import base64
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from typing import Optional

import yt_dlp
from yt_dlp.networking import Request
from mcp.server.fastmcp import FastMCP, Image

mcp = FastMCP("youtube")

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
BASE_OPTS = {"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True}
POT_DISABLED = {"youtubepot-bgutilhttp": {"base_url": ["http://127.0.0.1:9"]}}
WARP_PROXY = "socks5://127.0.0.1:40000"
API_KEY = os.environ.get("YT_API_KEY", "").strip()
MODES = [m.strip() for m in os.environ.get("YT_MODES", "plain").split(",") if m.strip()]
_last_good: Optional[str] = None


# ---------------------------------------------------------------- helpers

def _url(video: str) -> str:
    """Accept a full URL or a bare 11-character video id."""
    video = video.strip()
    if len(video) == 11 and "/" not in video and "." not in video:
        return f"https://www.youtube.com/watch?v={video}"
    return video


def _video_id(video: str) -> str:
    video = video.strip()
    if len(video) == 11 and "/" not in video:
        return video
    q = urllib.parse.urlparse(video)
    if q.hostname and "youtu.be" in q.hostname:
        return q.path.strip("/")[:11]
    vid = urllib.parse.parse_qs(q.query).get("v", [""])[0]
    if vid:
        return vid[:11]
    parts = [p for p in q.path.split("/") if p]
    return parts[-1][:11] if parts else video


def _ts(seconds: float) -> str:
    seconds = int(seconds or 0)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _parse_time(t) -> float:
    """'1:23', '1:02:03', '83' or 83 -> seconds."""
    if isinstance(t, (int, float)):
        return float(t)
    total = 0.0
    for p in str(t).strip().split(":"):
        total = total * 60 + float(p)
    return total


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def _cookie_file() -> Optional[str]:
    """Find cookies (env var, base64 env var or Render secret file) and copy
    them to a writable temp file (yt-dlp writes cookies back)."""
    raw = os.environ.get("YT_COOKIES", "")
    if not raw and os.environ.get("YT_COOKIES_B64"):
        raw = base64.b64decode(os.environ["YT_COOKIES_B64"]).decode("utf-8", "replace")
    if not raw:
        for p in ("/etc/secrets/cookies.txt", os.path.join(os.path.dirname(__file__), "cookies.txt")):
            if os.path.exists(p):
                with open(p, encoding="utf-8", errors="replace") as fh:
                    raw = fh.read()
                break
    if not raw.strip():
        return None
    dst = os.path.join(tempfile.gettempdir(), "yt_cookies.txt")
    if not os.path.exists(dst):
        with open(dst, "w", encoding="utf-8") as fh:
            fh.write(raw if raw.startswith("# ") else "# Netscape HTTP Cookie File\n" + raw)
    return dst


def _mode_available(mode: str) -> bool:
    if mode in ("plain", "ipv4"):
        return True
    if mode == "pot":
        return _port_open(4416)
    if mode == "warp":
        return _port_open(40000)
    if mode == "cookies":
        return _cookie_file() is not None
    return False


def _mode_opts(mode: str) -> dict:
    o: dict = {}
    if mode != "plain":
        o["source_address"] = "0.0.0.0"          # force IPv4
    if mode in ("plain", "ipv4"):
        o["extractor_args"] = POT_DISABLED
    if mode == "warp":
        o["proxy"] = WARP_PROXY
    if mode == "cookies":
        o["cookiefile"] = _cookie_file()
    return o


def _modes_to_try():
    avail = [m for m in MODES if _mode_available(m)]
    if _last_good in avail:
        avail.remove(_last_good)
        avail.insert(0, _last_good)
    return avail or ["plain"]


def _with_modes(fn):
    """Run fn(opts) with each access mode until one works."""
    global _last_good
    errors = []
    for mode in _modes_to_try():
        try:
            result = fn({**BASE_OPTS, **_mode_opts(mode)})
            _last_good = mode
            return result
        except Exception as e:  # noqa: BLE001
            errors.append(f"{mode}: {str(e)[:160]}")
    raise RuntimeError("All access modes failed -> " + " | ".join(errors))


def _info(url: str, **extra) -> dict:
    def run(opts):
        with yt_dlp.YoutubeDL({**opts, **extra}) as ydl:
            return ydl.extract_info(url, download=False)
    return _with_modes(run)


def _api(path: str, **params) -> dict:
    params["key"] = API_KEY
    q = urllib.parse.urlencode(params)
    with urllib.request.urlopen(f"https://www.googleapis.com/youtube/v3/{path}?{q}", timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def _iso_duration(d: str) -> str:
    import re
    m = re.match(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d or "")
    if not m:
        return d
    days, h, mi, s = (int(x or 0) for x in m.groups())
    return _ts(days * 86400 + h * 3600 + mi * 60 + s)


# ---------------------------------------------------------------- tools

@mcp.tool()
def youtube_search(query: str, max_results: int = 10, sort: str = "relevance") -> str:
    """Search YouTube for videos.

    Args:
        query: what to search for, e.g. "Claude Code custom skills tutorial"
        max_results: how many videos to return (1-50)
        sort: "relevance" (default) or "date" for newest first
    """
    n = max(1, min(int(max_results), 50))
    try:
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
    except Exception:
        if not API_KEY:
            raise
    d = _api("search", part="snippet", q=query, type="video", maxResults=n,
             order="date" if sort == "date" else "relevance")
    rows = [{"rank": i, "title": it["snippet"]["title"], "channel": it["snippet"]["channelTitle"],
             "url": f"https://www.youtube.com/watch?v={it['id']['videoId']}",
             "published": it["snippet"]["publishedAt"][:10], "source": "YouTube Data API"}
            for i, it in enumerate(d.get("items", []), 1)]
    return json.dumps(rows, ensure_ascii=False, indent=1)


@mcp.tool()
def youtube_video_info(video: str, description_chars: int = 3000) -> str:
    """Get a video's details: title, channel, date, views, likes, length,
    description, tags, chapters and which caption languages exist.

    Args:
        video: YouTube URL or video id
        description_chars: cut the description to this many characters
    """
    try:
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
    except Exception:
        if not API_KEY:
            raise
    d = _api("videos", part="snippet,statistics,contentDetails", id=_video_id(video))
    if not d.get("items"):
        return "Video not found"
    it = d["items"][0]
    sn, st = it["snippet"], it.get("statistics", {})
    out = {
        "title": sn.get("title"), "channel": sn.get("channelTitle"),
        "upload_date": sn.get("publishedAt", "")[:10],
        "duration": _iso_duration(it.get("contentDetails", {}).get("duration")),
        "views": st.get("viewCount"), "likes": st.get("likeCount"), "comments": st.get("commentCount"),
        "has_captions": it.get("contentDetails", {}).get("caption") == "true",
        "tags": (sn.get("tags") or [])[:30],
        "description": (sn.get("description") or "")[:description_chars],
        "source": "YouTube Data API (no chapters / caption list)",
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


CAPTION_CLIENTS = [None, "tv", "mweb", "android_vr", "web_safari"]


def _with_client(opts: dict, client: Optional[str]) -> dict:
    if not client:
        return opts
    ea = {k: dict(v) for k, v in (opts.get("extractor_args") or {}).items()}
    ea.setdefault("youtube", {})["player_client"] = [client]
    return {**opts, "extractor_args": ea}


def _fetch_captions(url: str, lang: str, opts: dict, report: Optional[dict] = None):
    """Get (info, track, raw_json3). Caption files often answer 429 unless a
    PO token is present; some player clients don't need one, so try several."""
    last_err: Optional[Exception] = None
    first_info = None
    for client in CAPTION_CLIENTS:
        try:
            with yt_dlp.YoutubeDL(_with_client(opts, client)) as ydl:
                info = ydl.extract_info(url, download=False)
                first_info = first_info or info
                track = _pick_track(info, lang)
                if not track:
                    if report is not None:
                        report[client or "default"] = "no captions listed"
                    if client is None:
                        return info, None, None    # video has no captions at all
                    continue
                for attempt in range(2):
                    try:
                        raw = ydl.urlopen(track[2]).read().decode("utf-8")
                        if report is not None:
                            report[client or "default"] = "OK"
                        return info, track, raw
                    except Exception as e:  # noqa: BLE001
                        last_err = e
                        if "429" not in str(e):
                            raise
                        time.sleep(2)
                if report is not None:
                    report[client or "default"] = "429"
        except Exception as e:  # noqa: BLE001
            last_err = e
            if report is not None:
                report[client or "default"] = f"FAIL {str(e)[:80]}"
    if first_info is not None and last_err is None:
        return first_info, None, None          # genuinely no captions
    raise last_err or RuntimeError("caption fetch failed")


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

    def run(opts):
        return _fetch_captions(url, lang, opts)

    info, track, raw = _with_modes(run)
    if not track:
        return f"No captions found for this video. Caption languages: manual={list((info.get('subtitles') or {}).keys())}, auto available={bool(info.get('automatic_captions'))}"
    code, kind, _ = track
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
    extra = {
        "skip_download": False, "noprogress": True,
        "format": "bestvideo[height<=720][vcodec^=avc1]/bestvideo[height<=720]/best[height<=720]",
        "outtmpl": os.path.join(CACHE_DIR, "%(id)s_720.%(ext)s"),
        "concurrent_fragment_downloads": 8,
    }

    def run(opts):
        with yt_dlp.YoutubeDL({**opts, **extra}) as ydl:
            info = ydl.extract_info(url, download=True)
            return ydl.prepare_filename(info), float(info.get("duration") or 0)

    path, duration = _with_modes(run)
    os.utime(path, None)
    return path, duration


@mcp.tool()
def youtube_frames(video: str, times: Optional[list[str]] = None, count: int = 6,
                   width: int = 1280) -> list:
    """Take screenshots from a video so you can SEE what is on screen
    (slides, code, diagrams, demos). The first call for a video downloads a
    720p copy (can take ~30-60 s); later calls for the same video are fast.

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


@mcp.tool()
def youtube_diagnose(video: str = "jNQXAC9IVRw") -> str:
    """Test every YouTube access method from this server and report which work
    (video info, captions, video download) - use when tools are being blocked.

    Args:
        video: a video to test with (URL or id)
    """
    url = _url(video)
    report = {"configured_modes": MODES, "remembered_working_mode": _last_good,
              "pot_server_running": _port_open(4416), "warp_proxy_running": _port_open(40000),
              "cookies_present": _cookie_file() is not None, "data_api_key_set": bool(API_KEY),
              "modes": {}}
    for name in ("pot", "warp"):
        p = f"/tmp/{name}.log"
        if os.path.exists(p):
            with open(p, encoding="utf-8", errors="replace") as fh:
                report[f"{name}_log_tail"] = fh.read()[-800:]
    if report["warp_proxy_running"]:
        try:
            with yt_dlp.YoutubeDL({**BASE_OPTS, "proxy": WARP_PROXY}) as ydl:
                trace = ydl.urlopen("https://www.cloudflare.com/cdn-cgi/trace").read().decode()
            report["warp_trace"] = {k: v for k, v in (l.split("=", 1) for l in trace.splitlines() if "=" in l)
                                    if k in ("ip", "warp", "colo")}
        except Exception as e:  # noqa: BLE001
            report["warp_trace"] = f"error: {str(e)[:150]}"

    for mode in ("plain", "ipv4", "pot", "warp", "cookies"):
        if not _mode_available(mode):
            report["modes"][mode] = "not available (component missing)"
            continue
        r = {}
        t0 = time.time()
        try:
            with yt_dlp.YoutubeDL({**BASE_OPTS, **_mode_opts(mode)}) as ydl:
                info = ydl.extract_info(url, download=False)
                r["info"] = "OK"
                per_client: dict = {}
                try:
                    _, track, _ = _fetch_captions(url, "en", {**BASE_OPTS, **_mode_opts(mode)}, per_client)
                    r["captions"] = "OK" if track else "video has no captions"
                except Exception as e:  # noqa: BLE001
                    r["captions"] = f"FAIL {str(e)[:100]}"
                r["captions_by_client"] = per_client
                fmts = [f for f in info.get("formats") or [] if f.get("vcodec") not in (None, "none")
                        and (f.get("height") or 0) <= 360 and f.get("protocol", "").startswith("http")
                        and f.get("url")]
                if fmts:
                    try:
                        data = ydl.urlopen(Request(fmts[-1]["url"], headers={"Range": "bytes=0-65535"})).read()
                        r["video_download"] = f"OK ({len(data)} bytes)"
                    except Exception as e:  # noqa: BLE001
                        r["video_download"] = f"FAIL {str(e)[:120]}"
                else:
                    r["video_download"] = "no small http format found"
        except Exception as e:  # noqa: BLE001
            r["info"] = f"FAIL {str(e)[:200]}"
        r["seconds"] = round(time.time() - t0, 1)
        report["modes"][mode] = r

    if API_KEY:
        try:
            d = _api("videos", part="snippet", id=_video_id(video))
            report["data_api"] = "OK: " + d["items"][0]["snippet"]["title"] if d.get("items") else "OK but no item"
        except Exception as e:  # noqa: BLE001
            report["data_api"] = f"FAIL {str(e)[:150]}"
    else:
        report["data_api"] = "not configured (no YT_API_KEY)"
    return json.dumps(report, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    # Local (Claude Code / desktop app): stdio.
    # Cloud: set MCP_TRANSPORT=http and MCP_SECRET=<long random string>.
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
