"""Job queue: download with yt-dlp, convert with ffmpeg, fit to Discord's size limit, upload via webhook."""
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", "/downloads"))
CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/config"))
MAX_UPLOAD_MB = float(os.environ.get("MAX_UPLOAD_MB", "10"))
KEEP_FILES = os.environ.get("KEEP_FILES", "false").lower() == "true"
YTDLP = os.environ.get("YTDLP_BIN", "yt-dlp")
FFMPEG = os.environ.get("FFMPEG_BIN", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE_BIN", "ffprobe")
YTDLP_EXTRA = shlex.split(os.environ.get("YTDLP_EXTRA_ARGS", ""))
POT_PROVIDER_URL = os.environ.get("POT_PROVIDER_URL", "").rstrip("/")
# Tried in order when YouTube answers 403; unknown names are skipped by yt-dlp with a warning
FALLBACK_CLIENTS = [c for c in os.environ.get(
    "YT_FALLBACK_CLIENTS", "tv_simply;web_safari;mweb;tv;web_embedded;android_vr").split(";") if c.strip()]
CACHE_DIR = DOWNLOAD_DIR / "cache"
CACHE_HOURS = float(os.environ.get("CACHE_HOURS", "24"))
EXPORT_FORMAT = os.environ.get("EXPORT_FORMAT", "flac").lower()
# Long videos (multi-hour mixes) can't fit Discord's upload limit at a decent bitrate. Below MIN_KBPS the full-quality
# file is kept here and Discord gets a download link instead (PUBLIC_URL = how Discord users reach this web UI).
FILES_DIR = DOWNLOAD_DIR / "files"
FILE_HOURS = float(os.environ.get("FILE_HOURS", "72"))
MIN_KBPS = int(os.environ.get("MIN_KBPS", "96"))
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
# Long videos (mixes, talks, sleep sounds) can be saved as an audiobook for Emby/Jellyfin/Audiobookshelf:
# AUDIOBOOK_DIR/<channel>/<title>/<title>.m4b with chapters from YouTube and the thumbnail as cover.
AUDIOBOOK_DIR = Path(os.environ["AUDIOBOOK_DIR"]) if os.environ.get("AUDIOBOOK_DIR") else None
AUDIOBOOK_MIN_HOURS = float(os.environ.get("AUDIOBOOK_MIN_HOURS", "2"))
AUDIOBOOK_KBPS = int(os.environ.get("AUDIOBOOK_KBPS", "128"))
EMBY_URL = os.environ.get("EMBY_URL", "").rstrip("/")          # optional: refresh the library afterwards
EMBY_API_KEY = os.environ.get("EMBY_API_KEY", "")
# downloads and conversions of 8-hour videos take a while; this is the most any single step may run
STEP_TIMEOUT = float(os.environ.get("JOB_TIMEOUT_HOURS", "12")) * 3600


def _parse_targets(raw: str) -> dict:
    """EXPORT_TARGETS="cbb|Central Bass Boost|/export/cbb;library|Song library|/export/songs" """
    out = {}
    for entry in raw.split(";"):
        parts = [p.strip() for p in entry.split("|")]
        if len(parts) == 3 and all(parts):
            key = re.sub(r"[^a-z0-9_-]", "", parts[0].lower())[:20]
            if key:
                out[key] = {"key": key, "label": parts[1][:40], "dir": Path(parts[2])}
    return out


EXPORT_TARGETS = _parse_targets(os.environ.get("EXPORT_TARGETS", ""))
FORMATS = ["mp3", "m4a", "opus", "ogg", "wav", "flac"]

AUDIO_CODEC = {"mp3": "libmp3lame", "m4a": "aac", "opus": "libopus", "ogg": "libvorbis"}

jobs: dict[str, dict] = {}
_q: "queue.Queue[str]" = queue.Queue()
_lock = threading.Lock()
_cookie_lock = threading.Lock()


class JobError(Exception):
    pass


# ---------- persistence ----------
def _history_file() -> Path:
    return CONFIG_DIR / "history.json"


def load_history():
    try:
        data = json.loads(_history_file().read_text())
        for j in data:
            if j.get("status") not in ("done", "failed"):
                j["status"] = "failed"
                j["note"] = "Interrupted by restart"
            jobs[j["id"]] = j
    except (FileNotFoundError, ValueError):
        pass


def save_history():
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        recent = [public(j) for j in sorted(jobs.values(), key=lambda j: j["created"], reverse=True)[:100]]
        tmp = _history_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(recent, indent=1))
        tmp.replace(_history_file())
    except OSError:
        pass


def _update(job, **kw):
    with _lock:
        job.update(kw)
    save_history()


# ---------- public API ----------
def submit(url: str, fmt: str, webhook: str, message: str = "", max_mb: float | None = None,
           start: str = "", end: str = "", deliver=None, source: str = "web",
           export_to: list | None = None, post: bool = True, on_done=None) -> dict:
    """deliver(path, content) overrides webhook upload (used by the Discord bot).
    export_to: EXPORT_TARGETS keys to drop a lossless copy into. post=False skips posting to Discord."""
    job = {"deliver": deliver, "on_done": on_done, "source": source,
        "export_to": [k for k in (export_to or []) if k in EXPORT_TARGETS], "post": post, "exports": [],
        "id": uuid.uuid4().hex[:12], "url": url, "format": fmt, "webhook": webhook,
        "message": message, "max_mb": max_mb or MAX_UPLOAD_MB, "start": start, "end": end,
        "status": "queued", "note": "", "title": "", "size_mb": None, "created": time.time(),
    }
    jobs[job["id"]] = job
    save_history()
    _q.put(job["id"])
    return job


def public(job: dict) -> dict:
    return {k: v for k, v in job.items() if k not in ("webhook", "deliver", "on_done", "cache") and not k.startswith("_")}


def start_worker():
    load_history()
    threading.Thread(target=_loop, daemon=True).start()


def _loop():
    while True:
        job = jobs.get(_q.get())
        if not job:
            continue
        workdir = DOWNLOAD_DIR / "work" / job["id"]
        try:
            _clean_cache()
            _clean_files()
            workdir.mkdir(parents=True, exist_ok=True)
            _process(job, workdir)
        except JobError as e:
            _update(job, status="failed", note=str(e))
        except Exception as e:  # noqa: BLE001
            _update(job, status="failed", note=f"Unexpected error: {e}")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
            if job.get("on_done"):
                try:
                    job["on_done"](job)
                except Exception:  # noqa: BLE001
                    pass


# ---------- helpers ----------
def _run(cmd, timeout=None):
    timeout = timeout or STEP_TIMEOUT
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        tail = (p.stderr or p.stdout).strip().splitlines()[-3:]
        raise JobError(f"{Path(cmd[0]).name} failed: {' | '.join(tail)}")
    return p.stdout


def _duration(path: Path) -> float:
    out = _run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)])
    try:
        return float(out.strip())
    except ValueError:
        raise JobError("Could not read media duration")


def _trim_args(job):
    args = []
    if job.get("start"):
        args += ["-ss", job["start"]]
    if job.get("end"):
        args += ["-to", job["end"]]
    return args


def _safe_name(title: str) -> str:
    keep = "".join(c if c.isalnum() or c in " ._-" else "_" for c in title).strip()
    return (keep or "video")[:80]


def _ytdlp_base(workdir: Path) -> list:
    """Common yt-dlp args: no playlists, optional cookies, user extras."""
    args = [YTDLP, "--no-playlist", "--js-runtimes", "deno", *YTDLP_EXTRA]
    if POT_PROVIDER_URL:
        # PO tokens from a bgutil provider container stop YouTube's 403s on media downloads
        args += ["--extractor-args", f"youtubepot-bgutilhttp:base_url={POT_PROVIDER_URL}"]
    cookies = CONFIG_DIR / "cookies.txt"
    if cookies.is_file():
        # yt-dlp rewrites the jar with any cookies YouTube refreshes; work on a copy and save it back afterwards
        tmp = workdir / "cookies.txt"
        with _cookie_lock:
            shutil.copy(cookies, tmp)
        args += ["--cookies", str(tmp)]
    return args


def _save_back_cookies(workdir: Path):
    """Keep the cookies YouTube refreshed during a download, so the session doesn't go stale."""
    tmp, dest = workdir / "cookies.txt", CONFIG_DIR / "cookies.txt"
    if not tmp.is_file() or not dest.is_file():
        return
    try:
        lines = tmp.read_text(errors="replace").splitlines()
        if not any("youtube.com" in l.split("\t")[0] for l in lines if len(l.split("\t")) >= 7):
            return  # never replace a good jar with an empty/broken one
        kept = [l for l in lines if l.startswith("# Netscape") or
                (len(l.split("\t")) >= 7 and _yt_domain(l.split("\t")[0]))]
        with _cookie_lock:
            part = dest.with_suffix(".tmp")
            part.write_text("\n".join(kept) + "\n")
            part.replace(dest)
    except OSError:
        pass


def _is_youtube(url: str) -> bool:
    return any(h in url for h in ("youtube.com", "youtu.be"))


def _explain(err: JobError) -> JobError:
    msg = str(err)
    if "no longer valid" in msg or "rotated" in msg or "exporting-youtube-cookies" in msg:
        return JobError("YouTube says these cookies are no longer valid: they were rotated because the same "
                        "session is still open in a browser. Export them again from a private window: sign in, "
                        "open youtube.com/robots.txt in that tab, export, then close the private window straight away.")
    if "403" in msg:
        return JobError("YouTube refused the download (403) on every client. Restart the container to update yt-dlp, "
                        "make sure the bgutil token provider is running (POT_PROVIDER_URL), or add a cookies.txt to /config. Details: " + msg[-200:])
    if "No video formats found" in msg or "not a bot" in msg:
        return JobError("YouTube is withholding streams from this server (it thinks it's a bot). "
                        "Add YouTube cookies in the web UI or with /cookies in Discord.")
    if "Sign in to confirm" in msg:
        return JobError("YouTube wants a signed-in session for this video. Add a cookies.txt to /config (see README).")
    return err


# ---------- cookies ----------
COOKIE_HEADER = "# Netscape HTTP Cookie File"
LOGIN_COOKIES = {"SAPISID", "__Secure-3PSID", "__Secure-1PSID", "LOGIN_INFO", "SID"}


def _cookies_path() -> Path:
    return CONFIG_DIR / "cookies.txt"


def _from_json(text: str) -> list[str]:
    """Convert a JSON cookie export (array of objects) to Netscape lines."""
    data = json.loads(text)
    if isinstance(data, dict):
        data = data.get("cookies", [])
    lines = []
    for c in data:
        domain = c.get("domain", "")
        if not domain or "name" not in c:
            continue
        sub = "TRUE" if domain.startswith(".") else "FALSE"
        exp = int(c.get("expirationDate") or c.get("expires") or 0)
        lines.append("\t".join([domain, sub, c.get("path", "/"), "TRUE" if c.get("secure") else "FALSE",
                                str(max(exp, 0)), c["name"], str(c.get("value", ""))]))
    return lines


def _yt_domain(domain: str) -> bool:
    d = domain.lower().removeprefix("#httponly_").lstrip(".")
    return d in ("youtube.com", "google.com") or d.endswith((".youtube.com", ".google.com"))


def save_cookies(text: str) -> dict:
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        raise JobError("The cookies file is empty")
    if text.startswith("[") or text.startswith("{"):
        try:
            lines = _from_json(text)
        except ValueError:
            raise JobError("That looks like JSON but couldn't be read")
    else:
        lines = [l for l in text.split("\n") if l.strip() and (not l.startswith("#") or l.startswith("#HttpOnly_"))]
        lines = [l for l in lines if len(l.split("\t")) >= 7]
    # keep only YouTube/Google cookies: smaller file, and nothing from other sites is stored
    yt = [l for l in lines if _yt_domain(l.split("\t")[0])]
    if not yt:
        raise JobError("No YouTube cookies found. Export cookies while on youtube.com, in Netscape (cookies.txt) or JSON format.")
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    path = _cookies_path()
    path.write_text(COOKIE_HEADER + "\n" + "\n".join(yt) + "\n")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return cookies_status()


def cookies_status() -> dict:
    path = _cookies_path()
    if not path.is_file():
        return {"present": False}
    names, count = set(), 0
    for l in path.read_text(errors="replace").splitlines():
        parts = l.split("\t")
        if len(parts) >= 7 and "youtube.com" in parts[0]:
            count += 1
            names.add(parts[5])
    return {"present": True, "youtube_cookies": count, "signed_in": bool(names & LOGIN_COOKIES),
            "updated": path.stat().st_mtime}


def delete_cookies() -> dict:
    _cookies_path().unlink(missing_ok=True)
    return cookies_status()


TEST_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


def test_youtube() -> dict:
    """Download a short public video's audio (no upload) to check YouTube access."""
    workdir = DOWNLOAD_DIR / "work" / f"test-{uuid.uuid4().hex[:6]}"
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        base = _ytdlp_base(workdir)
        out = ["-f", "bestaudio/best", "-o", str(workdir / "t.%(ext)s"), TEST_URL]
        try:
            _run([*base, *out], timeout=90)
            return {"ok": True, "message": "YouTube works"}
        except JobError as first:
            for client in FALLBACK_CLIENTS[:3]:
                try:
                    _run([*base, "--extractor-args", f"youtube:player_client={client}", *out], timeout=90)
                    return {"ok": True, "message": f"YouTube works (via {client} client)"}
                except JobError:
                    continue
            return {"ok": False, "message": str(_explain(first))}
    except subprocess.TimeoutExpired:
        return {"ok": False, "message": "Timed out talking to YouTube"}
    finally:
        _save_back_cookies(workdir)
        shutil.rmtree(workdir, ignore_errors=True)


# ---------- pipeline ----------
def _process(job, workdir: Path):
    fmt = job["format"]
    limit = int(job["max_mb"] * 1024 * 1024)

    _update(job, status="downloading")
    base = _ytdlp_base(workdir)
    try:
        _download_source(job, workdir, base)
    finally:
        _save_back_cookies(workdir)
    sources = [p for p in workdir.glob("source.*") if not p.name.endswith(".part")]
    if not sources:
        raise JobError("Download produced no file")
    _after_download(job, workdir, sources[0])


def _download_source(job, workdir: Path, base: list):
    try:
        meta = json.loads(_run([*base, "-J", job["url"]], timeout=120))
    except JobError as e:
        raise _explain(e)
    title = meta.get("title") or "video"
    _update(job, title=title, meta=_song_meta(meta))
    dl = ["-f", "bestaudio/best", "-o", str(workdir / "source.%(ext)s"), job["url"]]
    try:
        _run([*base, *dl])
    except JobError as first:
        if "403" not in str(first) or not _is_youtube(job["url"]):
            raise _explain(first)
        for client in FALLBACK_CLIENTS:
            _update(job, note=f"YouTube blocked the default client, trying {client}…")
            for p in workdir.glob("source.*"):
                p.unlink(missing_ok=True)
            try:
                _run([*base, "--extractor-args", f"youtube:player_client={client}", *dl])
                _update(job, note=f"Downloaded via {client} client")
                break
            except JobError:
                continue
        else:
            raise _explain(first)


def _song_meta(meta: dict) -> dict:
    """Tags for exported files, so tools like YT Autopilot know the artist, song, label and source."""
    title = meta.get("track") or meta.get("title") or ""
    artist = meta.get("artist") or meta.get("creator") or ""
    uploader = meta.get("channel") or meta.get("uploader") or ""
    if not artist and "soundcloud" in (meta.get("extractor") or "").lower() and " - " not in title:
        artist = uploader  # on SoundCloud the uploader is usually the artist
    year = str(meta.get("release_year") or (meta.get("upload_date") or "")[:4] or "")
    chapters = [{"start": float(c.get("start_time") or 0), "end": float(c.get("end_time") or 0),
                 "title": str(c.get("title") or "")[:200]} for c in (meta.get("chapters") or [])]
    return {"title": title, "artist": artist.split(",")[0].strip() if artist else "", "album": meta.get("album") or "",
            "publisher": uploader, "source_url": meta.get("webpage_url") or "", "date": year,
            "video_title": meta.get("title") or title, "thumbnail": meta.get("thumbnail") or "",
            "chapters": chapters[:500], "description": (meta.get("description") or "")[:2000]}


def _after_download(job, workdir: Path, source: Path):
    title = job.get("title") or "track"
    fmt = job["format"]
    limit = int(job["max_mb"] * 1024 * 1024)
    # keep the original download for a while so it can be exported later without hitting YouTube again
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached = CACHE_DIR / f"{job['id']}{source.suffix}"
    shutil.move(str(source), cached)
    job["cache"] = str(cached)
    src = cached

    if not job.get("post", True):
        _do_exports(job)
        return

    _update(job, status="converting")
    dur = _duration(src)
    _update(job, duration=round(dur, 1))
    if job.get("start") or job.get("end"):
        # probe the trimmed length by cutting a stream copy first
        cut = workdir / f"cut{src.suffix}"
        _run([FFMPEG, "-y", *_trim_args(job), "-i", str(src), "-c", "copy", str(cut)])
        src, dur = cut, _duration(cut)

    out = workdir / f"{_safe_name(title)}.{fmt}"
    content = job.get("message") or f"**{title}**\n<{job['url']}>"
    if _fits_discord(fmt, dur, limit):
        _convert_audio(src, out, fmt, dur, limit)
        size = out.stat().st_size
        _update(job, size_mb=round(size / 1048576, 2))
        if size > limit:
            raise JobError(f"Output is {size/1048576:.1f} MB, over the {job['max_mb']:g} MB limit. "
                           "Try a shorter clip (start/end), a lossy format like mp3, or raise the limit if your server is boosted.")
        _update(job, status="uploading")
        if job.get("deliver"):
            job["deliver"](out, content)
        else:
            _upload(job["webhook"], out, content)
    else:
        # too long for Discord at a decent quality: keep it full quality and post a link instead
        _update(job, status="converting", note=f"{_hms(dur)} long: too big for Discord, making a download link")
        dest_dir = FILES_DIR / job["id"]
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{_safe_name(title)}.{fmt}"
        _convert_full(src, dest, fmt)
        size = dest.stat().st_size
        _update(job, size_mb=round(size / 1048576, 2), file=f"{job['id']}/{dest.name}")
        where = (f"{PUBLIC_URL}/files/{job['id']}/{urllib.parse.quote(dest.name)}" if PUBLIC_URL
                 else f"`downloads/files/{job['id']}/{dest.name}` on the server (set PUBLIC_URL for a download link)")
        content += (f"\n📦 {_hms(dur)}, {size / 1048576:,.0f} MB: too big to upload to Discord. "
                    f"Download: {where}\n(kept for {FILE_HOURS:g} hours)")
        _update(job, status="uploading")
        if job.get("deliver"):
            job["deliver"](None, content)
        else:
            _post_text(job["webhook"], content)

    if KEEP_FILES:
        dest = DOWNLOAD_DIR / out.name
        shutil.move(str(out), dest)
    _update(job, note=(job.get("note") + " · " if job.get("note") else "") + "Posted to Discord")
    _do_exports(job)


def _do_exports(job):
    for key in job.get("export_to") or []:
        _update(job, status="exporting")
        path = export(job, key)
        _update(job, note=(job.get("note") + " · " if job.get("note") else "") + f"Sent to {EXPORT_TARGETS[key]['label']}")
    _update(job, status="done", note=job.get("note") or "Done")


def audiobook_ok(job: dict) -> bool:
    """Whether to offer 'save as audiobook' for this job."""
    return bool(AUDIOBOOK_DIR) and float(job.get("duration") or 0) >= AUDIOBOOK_MIN_HOURS * 3600


def export_audiobook(job: dict) -> Path:
    """Save a finished job as an .m4b audiobook (chapters + cover) in AUDIOBOOK_DIR/<author>/<title>/."""
    if not AUDIOBOOK_DIR:
        raise JobError("Audiobooks aren't set up (AUDIOBOOK_DIR)")
    if job.get("audiobook"):
        raise JobError(f"Already saved as an audiobook: {job['audiobook']}")
    src = Path(job.get("cache") or "")
    if not src.is_file():
        found = sorted(CACHE_DIR.glob(f"{job['id']}.*")) if CACHE_DIR.is_dir() else []
        src = found[0] if found else src
    if not src.is_file():
        raise JobError(f"The downloaded audio has expired (kept for {CACHE_HOURS:g}h). Post the link again.")
    m = job.get("meta") or {}
    if "chapters" not in m and job.get("url"):
        # job from before chapters/covers were recorded: look them up again (no download)
        try:
            (DOWNLOAD_DIR / "work").mkdir(parents=True, exist_ok=True)
            fresh = json.loads(_run([*_ytdlp_base(DOWNLOAD_DIR / "work"), "-J", job["url"]], timeout=120))
            m = {**_song_meta(fresh), **{k: v for k, v in m.items() if v}}
            m["chapters"] = _song_meta(fresh)["chapters"]
            with _lock:
                job["meta"] = m
        except (JobError, ValueError, subprocess.TimeoutExpired):
            pass
    title = _windows_name(m.get("video_title") or job.get("title") or "Untitled")
    author = _windows_name(m.get("publisher") or m.get("artist") or "YouTube")
    folder = AUDIOBOOK_DIR / author / title
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"{title}.m4b"
    tmp_dir = DOWNLOAD_DIR / "work" / f"book-{job['id']}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    try:
        cover = None
        if m.get("thumbnail"):
            try:
                req = urllib.request.Request(m["thumbnail"], headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw = tmp_dir / "thumb"
                    raw.write_bytes(r.read())
                cover = folder / "cover.jpg"                 # Emby picks up cover.jpg next to the book
                _run([FFMPEG, "-y", "-i", str(raw), "-frames:v", "1", "-q:v", "2", str(cover)], timeout=120)
            except (OSError, JobError, urllib.error.URLError):
                cover = None
        # chapters: YouTube's own, shifted if the job was trimmed
        meta_file = tmp_dir / "chapters.txt"
        nice_title = m.get("video_title") or job.get("title") or title       # tags keep the real punctuation
        nice_author = m.get("publisher") or m.get("artist") or author
        lines = [";FFMETADATA1", f"title={_ffmeta(nice_title)}", f"artist={_ffmeta(nice_author)}",
                 f"album_artist={_ffmeta(nice_author)}", f"album={_ffmeta(nice_title)}", "genre=Audiobook", f"comment={_ffmeta(m.get('source_url') or job.get('url', ''))}"]
        off = _secs(job.get("start") or "")
        stop = _secs(job.get("end") or "") or float("inf")
        for c in m.get("chapters") or []:
            a, b = max(c["start"], off), min(c["end"] or stop, stop)
            if b - a >= 1:
                lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={int((a - off) * 1000)}",
                          f"END={int((b - off) * 1000)}", f"title={_ffmeta(c['title'])}"]
        meta_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        inputs = [*_trim_args(job), "-i", str(src), "-i", str(meta_file)]
        maps = ["-map", "0:a", "-map_metadata", "1", "-map_chapters", "1"]
        if cover:
            inputs += ["-i", str(cover)]
            maps += ["-map", "2:v", "-c:v", "copy", "-disposition:v", "attached_pic"]
        tmp = tmp_dir / "book.m4b"
        _run([FFMPEG, "-y", *inputs, *maps, "-c:a", "aac", "-b:a", f"{AUDIOBOOK_KBPS}k",
              "-movflags", "+faststart", "-f", "mp4", str(tmp)])
        shutil.move(str(tmp), dest)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    rel = f"{author}/{title}/{dest.name}"
    with _lock:
        job["audiobook"] = rel
    save_history()
    if EMBY_URL and EMBY_API_KEY:
        try:
            req = urllib.request.Request(f"{EMBY_URL}/emby/Library/Refresh?api_key={urllib.parse.quote(EMBY_API_KEY)}",
                                         data=b"", method="POST")
            urllib.request.urlopen(req, timeout=20).close()
        except (OSError, urllib.error.URLError):
            pass
    return dest


def _ffmeta(text: str) -> str:
    return re.sub(r"([=;#\\\n])", r"\\\1", str(text))


def _secs(t: str) -> float:
    if not t:
        return 0.0
    total = 0.0
    for part in str(t).split(":"):
        try:
            total = total * 60 + float(part)
        except ValueError:
            return 0.0
    return total


def _clean_cache():
    if not CACHE_DIR.is_dir():
        return
    cutoff = time.time() - CACHE_HOURS * 3600
    for p in CACHE_DIR.iterdir():
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            pass


def _windows_name(title: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).strip().rstrip(". ")
    return (name or "track")[:120]


def export(job: dict, key: str) -> Path:
    """Write a full-length, lossless copy of a finished job's audio into an export target."""
    target = EXPORT_TARGETS.get(key)
    if not target:
        raise JobError(f"Unknown export target '{key}'")
    src = Path(job.get("cache") or "")
    if not src.is_file():
        found = sorted(CACHE_DIR.glob(f"{job['id']}.*")) if CACHE_DIR.is_dir() else []
        src = found[0] if found else src
    if not src.is_file():
        raise JobError(f"The downloaded audio has expired (kept for {CACHE_HOURS:g}h). Post the link again.")
    done = [e for e in job.get("exports") or [] if e["target"] == key]
    if done:
        raise JobError(f"Already sent to {target['label']} as {done[0]['file']}")
    target["dir"].mkdir(parents=True, exist_ok=True)
    ext = {"flac": "flac", "wav": "wav", "mp3": "mp3"}.get(EXPORT_FORMAT, "flac")
    codec = {"flac": ["-c:a", "flac"], "wav": ["-c:a", "pcm_s16le", "-rf64", "auto"], "mp3": ["-c:a", "libmp3lame", "-b:a", "320k"]}[ext]
    muxer = {"flac": "flac", "wav": "wav", "mp3": "mp3"}[ext]
    stem = _windows_name(job.get("title") or "track")
    dest = target["dir"] / f"{stem}.{ext}"
    n = 2
    while dest.exists():
        dest = target["dir"] / f"{stem} ({n}).{ext}"
        n += 1
    # write under a name the inbox watcher ignores, then rename once complete
    tmp = target["dir"] / f".{dest.name}.part"
    try:
        m = job.get("meta") or {"title": job.get("title", "")}
        tags = []
        for key, tag in (("title", "TITLE"), ("artist", "ARTIST"), ("album", "ALBUM"), ("publisher", "PUBLISHER"),
                         ("source_url", "SOURCE_URL"), ("source_url", "COMMENT"), ("date", "DATE")):
            if m.get(key):
                tags += ["-metadata", f"{tag}={m[key]}"]
        _run([FFMPEG, "-y", *_trim_args(job), "-i", str(src), "-vn", "-map_metadata", "-1",
              *tags, *codec, "-f", muxer, str(tmp)])
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    with _lock:
        job.setdefault("exports", []).append({"target": key, "file": dest.name, "at": time.time()})
    save_history()
    return dest


def _hms(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def _fits_discord(fmt: str, dur: float, limit: int) -> bool:
    """Whether a decent-quality file fits under Discord's limit (otherwise it's posted as a link)."""
    if dur <= 0:
        return True
    if fmt in ("wav", "flac"):
        est = dur * (1411 if fmt == "wav" else 900) * 1000 / 8      # rough: 16-bit stereo
        return est <= limit
    preferred = {"mp3": 320, "m4a": 256, "opus": 160, "ogg": 192}[fmt]
    kbps = min(preferred, int(limit * 8 * 0.93 / dur / 1000))
    return kbps >= min(MIN_KBPS, preferred)


def _convert_full(src, out, fmt):
    """Best quality for the format, no size limit."""
    if fmt in ("wav", "flac"):
        extra = ["-rf64", "auto"] if fmt == "wav" else []          # WAV over 4 GB needs RF64
        _run([FFMPEG, "-y", "-i", str(src), "-vn", *extra, str(out)])
        return
    rate = {"mp3": ["-b:a", "320k"], "m4a": ["-b:a", "256k"], "opus": ["-b:a", "160k"], "ogg": ["-q:a", "8"]}[fmt]
    _run([FFMPEG, "-y", "-i", str(src), "-vn", "-c:a", AUDIO_CODEC[fmt], *rate, str(out)])


def _clean_files():
    if not FILES_DIR.is_dir():
        return
    cutoff = time.time() - FILE_HOURS * 3600
    for d in FILES_DIR.iterdir():
        try:
            if d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


def _post_text(webhook: str, content: str):
    if not webhook:
        raise JobError("No Discord webhook URL set")
    body = json.dumps({"content": content[:2000], "allowed_mentions": {"parse": []}}).encode()
    req = urllib.request.Request(webhook, data=body, method="POST", headers={
        "Content-Type": "application/json", "User-Agent": "yt2discord (https://github.com, 1.0)"})
    try:
        with urllib.request.urlopen(req, timeout=60):
            pass
    except urllib.error.HTTPError as e:
        raise JobError(f"Discord post failed ({e.code}): {e.read().decode(errors='replace')[:300]}")
    except urllib.error.URLError as e:
        raise JobError(f"Could not reach Discord: {e.reason}")


def _convert_audio(src, out, fmt, dur, limit):
    if dur <= 0:
        raise JobError("Source has no duration")
    if fmt in ("wav", "flac"):
        _run([FFMPEG, "-y", "-i", str(src), "-vn", str(out)])
        if out.stat().st_size > limit:
            raise JobError(f"{fmt.upper()} is lossless and too big for the limit; pick mp3/opus instead.")
        return
    preferred = {"mp3": 320, "m4a": 256, "opus": 160, "ogg": 192}[fmt]
    for budget in (0.93, 0.85, 0.75):
        kbps = min(preferred, int(limit * 8 * budget / dur / 1000))
        if kbps < 32:
            raise JobError(f"Audio is too long ({int(dur//60)}:{int(dur%60):02d}) to fit the limit even at 32 kbps. "
                           "Use start/end to clip it, or raise the limit if your server is boosted.")
        rate = ["-b:a", f"{kbps}k"] + (["-vbr", "constrained"] if fmt == "opus" else [])
        _run([FFMPEG, "-y", "-i", str(src), "-vn", "-c:a", AUDIO_CODEC[fmt], *rate, str(out)])
        if out.stat().st_size <= limit:
            return


def _upload(webhook: str, path: Path, content: str):
    if not webhook:
        raise JobError("No Discord webhook URL set")
    boundary = uuid.uuid4().hex
    payload = json.dumps({"content": content[:2000], "allowed_mentions": {"parse": []}})
    head = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\n"
        f"Content-Type: application/json\r\n\r\n{payload}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"files[0]\"; filename=\"{path.name}\"\r\n"
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    body = head + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    sep = "&" if "?" in webhook else "?"
    req = urllib.request.Request(f"{webhook}{sep}wait=true", data=body, method="POST", headers={
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "User-Agent": "yt2discord (https://github.com, 1.0)",
    })
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                if r.status in (200, 204):
                    return
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            if e.code == 429 and attempt < 2:
                try:
                    time.sleep(float(json.loads(detail).get("retry_after", 2)) + 0.5)
                except ValueError:
                    time.sleep(3)
                continue
            if e.code == 413:
                raise JobError("Discord rejected the file as too large (413). Lower MAX_UPLOAD_MB.")
            raise JobError(f"Discord upload failed ({e.code}): {detail}")
        except urllib.error.URLError as e:
            raise JobError(f"Could not reach Discord: {e.reason}")
    raise JobError("Discord upload failed after retries")
