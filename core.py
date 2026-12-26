"""Download engine behind the UI: link analysis, jobs, progress and settings.

Nothing in here knows about the window, so it can be tested on its own.
"""

import json
import os
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlparse

import yt_dlp
from yt_dlp.utils import DownloadCancelled, sanitize_filename

from youtube_downloader import FFMPEG_PATH, HAS_FFMPEG

HEIGHTS = (2160, 1440, 1080, 720, 480, 360)
MIX_LIMIT = 100  # YouTube mixes (list=RD...) never end, so stop somewhere

# yt-dlp calls the codec inside .ogg files "vorbis"
CODEC_NAMES = {"ogg": "vorbis"}


# ── Settings ─────────────────────────────────────────────────────────────────

def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def _settings_path(app="VideoDownloader"):
    base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, app, "settings.json")


def default_settings():
    return {
        # Appearance. None = the built-in choice (for theme: follow Windows)
        "language": None,  # None = the language of Windows, if the app has it
        "skin": "modern",
        "theme": None,
        "accent": None,
        "bgDark": None,
        "bgLight": None,
        "textSize": 100,
        "motion": True,
        # Downloads
        "folder": os.path.join(app_dir(), "downloads"),
        "kind": "video",
        "quality": "best",
        "audio": "mp3",
        "bitrate": 192,
        "speedLimit": 0,  # MB/s, 0 = no limit
        "subfolder": True,
        "numbered": True,
        # Behaviour
        "autoFind": True,
        "openWhenDone": False,
        # Window colours last shown, so the next start opens in them
        "look": None,
    }


_ALLOWED = {
    "language": (None, "en", "pl", "de"),
    "skin": ("modern", "win95", "xp", "linux", "commander", "hacker", "futuristic",
             "synthwave", "blueprint", "handheld", "typewriter", "contrast"),
    "theme": (None, "light", "dark"),
    "textSize": (100, 115, 130),
    "kind": ("video", "audio"),
    "quality": ("best", *map(str, HEIGHTS)),
    "audio": ("mp3", "flac", "ogg", "wav"),
    "bitrate": (128, 192, 256, 320),
    "speedLimit": (0, 1, 2, 5, 10, 20),
}


def valid_setting(key, value):
    if key in _ALLOWED:
        return value in _ALLOWED[key]
    if key in ("accent", "bgDark", "bgLight"):
        return value is None or bool(re.fullmatch(r"#[0-9a-fA-F]{6}", str(value)))
    if key == "look":
        return (isinstance(value, dict) and value.get("theme") in ("light", "dark")
                and all(re.fullmatch(r"#[0-9a-fA-F]{6}", str(value.get(k))) for k in ("bg", "bar")))
    if key == "folder":
        return isinstance(value, str) and bool(value)
    return key in default_settings() and isinstance(value, bool)


def load_settings():
    settings = default_settings()
    path = _settings_path()
    if not os.path.exists(path):
        path = _settings_path("ClankyDownloader")  # the app's former name
    try:
        with open(path, encoding="utf-8") as fh:
            saved = json.load(fh)
        settings.update({k: v for k, v in saved.items() if valid_setting(k, v)})
    except (OSError, ValueError, AttributeError):
        pass
    return settings


_save_lock = threading.Lock()


def save_settings(settings):
    """Write to a temporary file first, so a crash can't leave half a file."""
    path = _settings_path()
    try:
        with _save_lock:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as fh:
                json.dump(dict(settings), fh, indent=2)
            os.replace(path + ".tmp", path)
    except OSError:
        pass  # losing a preference must never break the app


# ── Helpers ──────────────────────────────────────────────────────────────────

class _SilentLogger:
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass


def _base_opts():
    opts = {"quiet": True, "no_warnings": True, "logger": _SilentLogger()}
    if HAS_FFMPEG:
        opts["ffmpeg_location"] = FFMPEG_PATH
    return opts


def clean_error(exc):
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).strip()
    text = re.sub(r"^ERROR:\s*", "", text)
    text = re.sub(r"^\[[^\]]+\]\s*(?:[\w-]+:\s*)?", "", text)
    text = text.split("; please report this issue")[0]
    if "403" in text:
        text = "YouTube refused the download (403). Use Check for updates, then try again."
    return text or type(exc).__name__


def _estimate_video_size(info, height):
    """Size of the best video stream up to `height` plus the best audio stream."""
    video = audio = None
    for f in reversed(info.get("formats") or []):
        has_video = (f.get("vcodec") or "none") != "none"
        has_audio = (f.get("acodec") or "none") != "none"
        if has_video:
            h = f.get("height") or 0
            if (height is None or h <= height) and (video is None or h > (video.get("height") or 0)):
                video = f
        elif has_audio and audio is None:
            audio = f
    size = lambda f: (f.get("filesize") or f.get("filesize_approx") or 0) if f else 0
    if not size(video):
        return None
    return int(size(video) + size(audio))


def _best_thumbnail(info):
    if info.get("thumbnail"):
        return info["thumbnail"]
    thumbs = info.get("thumbnails") or []
    return thumbs[-1].get("url") if thumbs else None


# ── Link analysis ────────────────────────────────────────────────────────────

def _parse_youtube(url):
    """Return (video_url, list_url, is_mix) for a YouTube link, else None."""
    parts = urlparse(url)
    host = (parts.hostname or "").lower()
    if host != "youtu.be" and host != "youtube.com" and not host.endswith(".youtube.com"):
        return None

    query = parse_qs(parts.query)
    list_id = (query.get("list") or [None])[0]
    video_id = (query.get("v") or [None])[0]
    if host == "youtu.be":
        video_id = parts.path.strip("/").split("/")[0] or None
    else:
        m = re.match(r"^/(?:shorts|live|embed)/([\w-]+)", parts.path)
        if m:
            video_id = m.group(1)

    video_url = f"https://www.youtube.com/watch?v={video_id}" if video_id else None
    if list_id:
        if list_id.startswith("RD") and video_url:
            return video_url, f"{video_url}&list={list_id}", True
        return video_url, f"https://www.youtube.com/playlist?list={list_id}", False
    if video_url:
        return video_url, None, False
    # A bare channel link lists tabs, not videos; go straight to its videos
    if re.match(r"^/(?:@[^/]+|channel/[^/]+|c/[^/]+|user/[^/]+)/?$", parts.path):
        return None, f"https://www.youtube.com{parts.path.rstrip('/')}/videos", False
    return None, url, False


def _describe_video(info):
    top = max((f.get("height") or 0 for f in info.get("formats") or []), default=0)
    sizes = {"best": _estimate_video_size(info, None)}
    for h in HEIGHTS:
        if h <= top:
            sizes[str(h)] = _estimate_video_size(info, h)
    duration = info.get("duration")
    return {
        "title": info.get("title") or "Untitled",
        "channel": info.get("uploader") or info.get("channel") or "",
        "duration": duration,
        "thumb": _best_thumbnail(info),
        "url": info.get("webpage_url") or info.get("original_url"),
        "sizes": sizes,
    }


def _describe_playlist(info):
    items = []
    for entry in info.get("entries") or []:
        if not entry:
            continue
        title = entry.get("title") or "Untitled"
        thumb = _best_thumbnail(entry)
        if entry.get("ie_key") == "Youtube" and entry.get("id"):
            thumb = f"https://i.ytimg.com/vi/{entry['id']}/mqdefault.jpg"
        items.append({
            "title": title,
            "channel": entry.get("channel") or entry.get("uploader") or "",
            "duration": entry.get("duration"),
            "thumb": thumb,
            "url": entry.get("webpage_url") or entry.get("url"),
            "available": title not in ("[Private video]", "[Deleted video]"),
        })
    return {
        "title": info.get("title") or "Playlist",
        "channel": info.get("uploader") or info.get("channel") or "",
        "items": items,
    }


def _extract(url, **extra):
    with yt_dlp.YoutubeDL({**_base_opts(), "skip_download": True, **extra}) as ydl:
        return ydl.extract_info(url, download=False)


def _analyse_spotify(url):
    from spotify_downloader import get_collection
    data = get_collection(url)
    items = [{
        "title": t["title"], "channel": t["artist"], "duration": t.get("duration"),
        "thumb": t.get("thumb") or data.get("thumb"), "url": f"ytsearch1:{t['query']}",
        "name": t["query"], "available": True,
    } for t in data["tracks"]]
    if data["type"] == "track":
        return {"source": "spotify", "single": items[0], "playlist": None, "note": None}
    return {"source": "spotify", "single": None, "note": None, "playlist": {
        "title": data["title"], "channel": data["owner"], "items": items}}


def analyse(url):
    """Look a link up. The result has a `single`, a `playlist`, or both."""
    url = url.strip()
    if not url:
        raise ValueError("Paste a link first.")
    if url.startswith("spotify:") or (urlparse(url).hostname or "").endswith("spotify.com"):
        return _analyse_spotify(url)
    if not re.match(r"^https?://", url):
        if "." not in url or " " in url:
            raise ValueError("That doesn't look like a link. Copy the full address and paste it here.")
        url = "https://" + url

    parsed = _parse_youtube(url)
    if parsed is None:  # some other site yt-dlp may support
        info = _extract(url, extract_flat="in_playlist")
        if info.get("_type") == "playlist":
            return {"source": "web", "single": None, "note": None,
                    "playlist": _describe_playlist(info)}
        return {"source": "web", "single": _describe_video(info), "playlist": None, "note": None}

    video_url, list_url, is_mix = parsed
    list_opts = {"extract_flat": "in_playlist"}
    if is_mix:
        list_opts["playlistend"] = MIX_LIMIT

    single = playlist = note = None
    with ThreadPoolExecutor(2) as pool:
        video_job = pool.submit(_extract, video_url, noplaylist=True) if video_url else None
        list_job = pool.submit(_extract, list_url, **list_opts) if list_url else None
        errors = []
        if video_job:
            try:
                single = _describe_video(video_job.result())
                single["url"] = video_url
            except Exception as e:
                errors.append(e)
        if list_job:
            try:
                playlist = _describe_playlist(list_job.result())
                if not playlist["items"]:
                    playlist = None
                    errors.append(ValueError("This playlist is empty."))
            except Exception as e:
                errors.append(e)

    if not single and not playlist:
        raise errors[0]
    if errors:
        what = "playlist" if single else "video"
        note = f"The {what} in this link couldn't be opened: {clean_error(errors[0])}"
    elif is_mix and len(playlist["items"]) >= MIX_LIMIT:
        note = f"This is an endless YouTube mix, so only the first {MIX_LIMIT} videos are listed."
    return {"source": "youtube", "single": single, "playlist": playlist, "note": note}


# ── Downloading ──────────────────────────────────────────────────────────────

class Job:
    """Downloads a list of items one after another on a background thread."""

    def __init__(self, items, folder, kind, quality, audio, numbered,
                 bitrate=192, speed_limit=0):
        self.items = items
        self.folder = folder
        self.kind = kind  # "video" or "audio"
        self.quality = quality
        self.audio = audio
        self.numbered = numbered
        self.bitrate = bitrate
        self.speed_limit = speed_limit  # MB/s, 0 = no limit
        self.states = ["waiting"] * len(items)
        self.errors = {}
        self.index = 0
        self.item_pct = 0.0
        self.phase = "Starting"
        self.speed = None
        self.eta = None
        self.running = True
        self.cancelled = False
        self.fatal = None
        self._stop = threading.Event()

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self):
        self._stop.set()
        self.phase = "Stopping"

    def snapshot(self):
        finished = sum(s in ("done", "failed") for s in self.states)
        part = self.item_pct / 100 if self.running and self.states[self.index] == "active" else 0
        return {
            "running": self.running,
            "cancelled": self.cancelled,
            "fatal": self.fatal,
            "index": self.index,
            "total": len(self.items),
            "title": self.items[self.index]["title"],
            "phase": self.phase,
            "speed": self.speed,
            "eta": self.eta,
            "pct": round((finished + part) / len(self.items) * 100, 1),
            "states": list(self.states),
            "errors": {str(k): v for k, v in list(self.errors.items())},
            "folder": self.folder,
        }

    def _run(self):
        try:
            os.makedirs(self.folder, exist_ok=True)
            for i, item in enumerate(self.items):
                if self._stop.is_set():
                    break
                self.index, self.item_pct = i, 0.0
                self.phase, self.speed, self.eta = "Starting", None, None
                self.states[i] = "active"
                try:
                    self._download(i, item)
                    self.states[i] = "done"
                except DownloadCancelled:
                    self.states[i] = "waiting"
                    break
                except Exception as e:
                    self.states[i] = "failed"
                    self.errors[i] = clean_error(e)
        except Exception as e:
            self.fatal = clean_error(e)
        finally:
            self.cancelled = self._stop.is_set() and "waiting" in self.states
            self.running = False

    def _download(self, i, item):
        with yt_dlp.YoutubeDL(self._options(i, item)) as ydl:
            ydl.download([item["url"]])

    def _options(self, i, item):
        if item.get("name"):
            name = sanitize_filename(item["name"])[:150].replace("%", "%%")
        else:
            name = "%(title).150B"
        if self.numbered:
            width = max(2, len(str(len(self.items))))
            name = f"{i + 1:0{width}d} - {name}"
        opts = {
            **_base_opts(),
            "noplaylist": True,
            "outtmpl": os.path.join(self.folder.replace("%", "%%"), name + ".%(ext)s"),
            "progress_hooks": [self._on_progress],
            "postprocessor_hooks": [self._on_postprocess],
        }
        if self.speed_limit:
            opts["ratelimit"] = self.speed_limit * 1024 ** 2
        if self.kind == "audio":
            opts["format"] = "bestaudio/best"
            if HAS_FFMPEG:
                opts["postprocessors"] = [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": CODEC_NAMES.get(self.audio, self.audio),
                    "preferredquality": str(self.bitrate),
                }]
            return opts

        limit = "" if self.quality == "best" else f"[height<={int(self.quality)}]"
        if HAS_FFMPEG:
            opts["format"] = f"bestvideo{limit}+bestaudio/best{limit}"
            opts["merge_output_format"] = "mp4"
            opts["postprocessor_args"] = {"merger": ["-c:v", "copy", "-c:a", "aac", "-b:a", "192k"]}
        else:
            opts["format"] = f"best{limit}"
        return opts

    def _on_progress(self, d):
        if self._stop.is_set():
            raise DownloadCancelled("Stopped")
        info = d.get("info_dict") or {}
        has_video = (info.get("vcodec") or "none") != "none"
        has_audio = (info.get("acodec") or "none") != "none"

        # Video and audio usually arrive as two files; give each its share of the bar
        if self.kind == "audio":
            start, span, phase = 0, 92, "Downloading"
        elif has_video and not has_audio:
            start, span, phase = 0, 86, "Downloading video"
        elif has_audio and not has_video:
            start, span, phase = 86, 9, "Downloading audio"
        else:
            start, span, phase = 0, 94, "Downloading"

        if d.get("status") == "finished":
            done = 1.0
        else:
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = min((d.get("downloaded_bytes") or 0) / total, 1.0) if total else 0
        self.item_pct = max(self.item_pct, start + span * done)
        self.phase, self.speed, self.eta = phase, d.get("speed"), d.get("eta")

    def _on_postprocess(self, d):
        if d.get("status") != "started":
            return
        name = d.get("postprocessor")
        if name == "Merger":
            self.phase = "Merging video and audio"
        elif name == "ExtractAudio":
            self.phase = f"Converting to {self.audio.upper()}"
        else:
            return
        self.speed = self.eta = None
        self.item_pct = max(self.item_pct, 95)


def playlist_folder(base, title):
    """A subfolder named after the playlist, safe for Windows."""
    name = sanitize_filename(title)[:80].strip(" .")
    return os.path.join(base, name or "Playlist")
