#!/usr/bin/env python3
"""
ytch-bridge: curated YouTube "TV channels" as live TV for Jellyfin.

Sources: channelsurfer.tv full playlists (default; the bridge plans its own 24 h
schedule so the guide is complete) or a live mirror of YTCH (https://ytch.tv).

Endpoints
  /playlist.m3u      M3U tuner list for Jellyfin (one entry per YTCH channel)
  /epg.xml           XMLTV guide with video titles
  /stream/<n>.ts     live MPEG-TS stream of channel <n>, started on demand
  /status            JSON debug info

How it works
  * YTCH publishes a rolling ~2 h schedule at /lists/list.json. Every video has
    an absolute start time (playAt) and a duration, and its YouTube ID is
    lightly obfuscated (XOR). We mirror that schedule.
  * When someone tunes in, we find the video airing *now*, resolve a direct
    stream URL with yt-dlp, and have ffmpeg start at the right offset. When it
    ends we roll to the next scheduled video with continuous timestamps, so the
    client sees one never-ending channel.
  * Nothing is downloaded to disk. When the last viewer leaves (after a short
    grace period) the channel's ffmpeg is stopped.
  * Resolved stream URLs are cached (they stay valid for hours) and nearby /
    recently watched channels are pre-resolved, so channel flipping is fast.

Standard library + yt-dlp. Needs ffmpeg >= 6.1 on PATH.
"""
import html
import json
import logging
import os
import re
import queue
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yt_dlp

# --------------------------------------------------------------------------
# Settings (all overridable with environment variables)
# --------------------------------------------------------------------------


def _env(name, default):
    return os.environ.get(name, default)


PORT = int(_env("PORT", "8089"))
BASE_URL = _env("BASE_URL", "").rstrip("/")
DATA_DIR = _env("DATA_DIR", "/data")
# Where channels come from:
#   channelsurfer: full playlists from channelsurfer.tv; the bridge plans its own
#                  24 h schedule, so the guide shows real titles all day.
#   ytch:          mirror YTCH's live schedule (only ~1 h of guide is known).
SOURCE = _env("SOURCE", "channelsurfer").lower()
CS_SITE = _env("CHANNELSURFER_SITE", "https://channelsurfer.tv").rstrip("/")
CS_CHECK = float(_env("CHANNELSURFER_CHECK_MINUTES", "10")) * 60   # tiny version check
CS_REFRESH = float(_env("CHANNELSURFER_REFRESH_HOURS", "2")) * 3600  # full re-download at least this often
GUIDE_HOURS = float(_env("GUIDE_HOURS", _env("PLAN_HOURS", "12")))
# channelsurfer.tv's own schedule: each channel loops its playlist in order,
# starting at this moment (from the site's code: Date.UTC(2026, 0, 1)).
CS_EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
LIST_URL = _env("YTCH_LIST_URL", "https://ytch.tv/lists/list.json")
LIST_REFRESH = int(_env("LIST_REFRESH_SECONDS", "600"))

ENCODER = _env("ENCODER", "libx264")  # libx264 | vaapi
VAAPI_DEVICE = _env("VAAPI_DEVICE", "/dev/dri/renderD128")
# VA-API tuning. "auto" lets the startup self-test pick what works on this GPU.
VAAPI_LOW_POWER_SETTING = _env("VAAPI_LOW_POWER", "auto")   # auto | 0 | 1 (Intel "LP" encoder)
VAAPI_RC_SETTING = _env("VAAPI_RC", "auto")                 # auto | vbr | cqp
VAAPI_QP = _env("VAAPI_QP", "26")                           # quality for cqp (lower = better)
VAAPI_LOW_POWER = VAAPI_LOW_POWER_SETTING == "1"
VAAPI_RC = "cqp" if VAAPI_RC_SETTING == "cqp" else "vbr"
X264_PRESET = _env("X264_PRESET", "veryfast")
WIDTH = int(_env("WIDTH", "854"))
HEIGHT = int(_env("HEIGHT", "480"))
FPS = int(_env("FPS", "30"))
VIDEO_BITRATE = _env("VIDEO_BITRATE", "1500k")
AUDIO_BITRATE = _env("AUDIO_BITRATE", "128k")
BURST = float(_env("BURST_SECONDS", "4"))

# Prefer format 18 (360p H.264+AAC in ONE file: one connection to open, so
# tune-in is about twice as fast), then H.264 <=480p, then anything <=480p.
YT_FORMAT = _env(
    "YT_FORMAT",
    "18/bv*[height<=480][vcodec^=avc1]+ba[ext=m4a]/bv*[height<=480]+ba/b[height<=480]/b",
)
YT_COOKIES = _env("YTDLP_COOKIES", "")
YT_PLAYER_CLIENT = _env("YTDLP_PLAYER_CLIENT", "")  # e.g. "tv,web_safari"
# Used to get a fresh link when YouTube refuses the first one (e.g. HTTP 403).
YT_FALLBACK_CLIENT = _env("YTDLP_FALLBACK_CLIENT", "web_safari")

WARM_MODE = _env("WARM_MODE", "nearby")  # none | nearby | all
WARM_RADIUS = int(_env("WARM_RADIUS", "2"))
WARM_RECENT_HOURS = float(_env("WARM_RECENT_HOURS", "3"))
# After the last viewer leaves, a channel keeps running this long so flipping
# back is instant. Only the MAX_IDLE_CHANNELS most recently left channels are
# kept; older idle ones stop at once, so channel surfing can't pile up ffmpegs.
IDLE_GRACE = int(_env("IDLE_GRACE_SECONDS", "90"))
MAX_IDLE_CHANNELS = int(_env("MAX_IDLE_CHANNELS", "2"))
AUTO_UPDATE = _env("AUTO_UPDATE", "1") == "1"
WARM_NICE = int(_env("WARM_NICE", "15"))   # CPU priority of background warming (19 = lowest)
NEXT_NICE = int(_env("NEXT_NICE", "5"))    # ... of the next-video lookup on a watched channel
EPG_FILL_HOURS = float(_env("EPG_FILL_HOURS", "12"))
FONT = _env("SLATE_FONT", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")

# Key hardcoded in YTCH's player (main.js); all chars XORed into one byte.
YTCH_KEY = "6X93>._R`a]<W&UVrZ+fuX1Q"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

TS_PACKET = 188
READ_SIZE = TS_PACKET * 64          # ~12 KB reads keep latency low
RING_BYTES = 1024 * 1024            # ~4-5 s of recent stream for new joiners
CLIENT_QUEUE = 4096                 # chunks buffered per client before drop

log = logging.getLogger("ytch")

_XOR = 0
for _c in YTCH_KEY:
    _XOR ^= ord(_c)


def decode_id(scrambled):
    """list.json 'id' -> real 11-char YouTube video ID, or None."""
    try:
        vid = "".join(chr(int(scrambled[i:i + 2], 16) ^ _XOR)
                      for i in range(0, len(scrambled), 2))
    except (ValueError, TypeError):
        return None
    ok = len(vid) == 11 and all(c.isalnum() or c in "-_" for c in vid)
    return vid if ok else None


def http_get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def atomic_write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Schedule: mirror of YTCH's list.json
# --------------------------------------------------------------------------


class Schedule:
    def __init__(self):
        self.lock = threading.Lock()
        self.channels = {}          # num -> {"name": str, "entries": {start: entry}}
        self.time_offset = 0.0      # our clock minus YTCH's clock
        self.last_fetch = 0.0
        self.last_attempt = 0.0
        self.cache_path = os.path.join(DATA_DIR, "list_cache.json")
        if os.path.exists(self.cache_path):
            try:
                with open(self.cache_path) as f:
                    self._merge(json.load(f), fetched_at=os.path.getmtime(self.cache_path))
                log.info("loaded cached schedule (%d channels)", len(self.channels))
            except Exception as e:  # noqa: BLE001
                log.warning("could not load cached schedule: %s", e)

    # YTCH's notion of "now", corrected for clock skew like its player does.
    def now(self):
        return time.time() - self.time_offset

    def to_wall(self, ytch_ts):
        return ytch_ts + self.time_offset

    def fetch(self):
        self.last_attempt = time.time()
        data = http_get_json(f"{LIST_URL}?t={int(time.time() * 1000)}")
        self._merge(data, fetched_at=time.time())
        self.last_fetch = time.time()
        try:
            atomic_write_json(self.cache_path, data)
        except OSError as e:
            log.warning("could not cache schedule: %s", e)
        log.info("schedule refreshed: %d channels, %d entries",
                 len(self.channels), sum(len(c["entries"]) for c in self.channels.values()))

    def fetch_if_due(self, min_gap=30):
        """Synchronous refresh used when a session runs out of schedule."""
        if time.time() - self.last_attempt < min_gap:
            return False
        try:
            self.fetch()
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("schedule fetch failed: %s", e)
            return False

    def _merge(self, data, fetched_at):
        with self.lock:
            for key, ch in data.items():
                if not str(key).isdigit() or not isinstance(ch, dict):
                    continue
                num = int(key)
                c = self.channels.setdefault(num, {"name": ch.get("name") or f"channel {num}",
                                                   "entries": {}})
                c["name"] = ch.get("name") or c["name"]
                if "timeNow" in ch:
                    try:
                        self.time_offset = fetched_at - float(ch["timeNow"])
                    except (TypeError, ValueError):
                        pass
                new = {}
                for v in (ch.get("videos") or {}).values():
                    vid = decode_id(v.get("id", ""))
                    if not vid:
                        continue
                    try:
                        start, dur = int(v["playAt"]), int(v["duration"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if dur <= 0:
                        continue
                    new[start] = {"id": vid, "start": start, "duration": dur,
                                  "source": v.get("sourceId", "")}
                if new:
                    # The newest fetch is authoritative from its first entry on.
                    first = min(new)
                    for s in [s for s in c["entries"] if s >= first]:
                        del c["entries"][s]
                    c["entries"].update(new)
                cutoff = time.time() - self.time_offset - 3 * 3600
                for s in [s for s, e in c["entries"].items() if s + e["duration"] < cutoff]:
                    del c["entries"][s]

    def channel_nums(self):
        with self.lock:
            return sorted(self.channels)

    def name(self, num):
        with self.lock:
            c = self.channels.get(num)
            return c["name"] if c else f"channel {num}"

    def entries(self, num):
        with self.lock:
            c = self.channels.get(num)
            return sorted(c["entries"].values(), key=lambda e: e["start"]) if c else []

    def current(self, num, t=None):
        t = self.now() if t is None else t
        for e in self.entries(num):
            if e["start"] <= t < e["start"] + e["duration"]:
                return e
        return None

    def all_ids(self):
        with self.lock:
            return {e["id"] for c in self.channels.values() for e in c["entries"].values()}

    # Interface shared with PlannedSchedule
    id_prefix = "ytch"
    group = "YTCH"
    source_url = "https://ytch.tv"
    fills_guide = False

    def display_name(self, num):
        return self.name(num).title()      # YTCH names are lower case

    def meta(self, vid):
        return None                         # titles come from the Titles lookup

    def mark_bad(self, vid):
        pass


def http_get_text(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _js_array_at(s, i):
    """Return the JavaScript array literal starting at s[i] == '['."""
    depth, j, in_str, q = 0, i, False, ""
    while j < len(s):
        c = s[j]
        if in_str:
            if c == "\\":
                j += 2
                continue
            if c == q:
                in_str = False
        elif c in "\"'`":
            in_str, q = True, c
        elif c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
            if depth == 0:
                return s[i:j + 1]
        j += 1
    raise ValueError("unterminated array")


def _js_to_json(t):
    """Convert a minified JS object/array literal (unquoted keys, !0/!1) to data."""
    out, i, n = [], 0, len(t)
    key_re = re.compile(r"[A-Za-z_$][\w$]*")
    while i < n:
        c = t[i]
        if c in "\"'":
            j, buf = i + 1, []
            while t[j] != c:
                if t[j] == "\\":
                    buf.append(t[j:j + 2])
                    j += 2
                    continue
                buf.append(t[j])
                j += 1
            body = "".join(buf)
            if c == "'":
                body = body.replace("\\'", "'").replace('"', '\\"')
            body = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: "\\u00" + m.group(1), body)
            out.append('"' + body + '"')
            i = j + 1
            continue
        if c == "!" and i + 1 < n and t[i + 1] in "01":
            out.append("true" if t[i + 1] == "0" else "false")
            i += 2
            continue
        m = key_re.match(t, i)
        if m and m.end() < n and t[m.end()] == ":" and out and out[-1].rstrip()[-1:] in "{,":
            out.append('"' + m.group(0) + '"')
            i = m.end()
            continue
        out.append(c)
        i += 1
    return json.loads("".join(out))


class PlannedSchedule:
    """channelsurfer.tv source, reproducing the site's own schedule exactly.

    The site ships its channel lineup inside one of its JavaScript chunks, and
    every channel simply loops its playlist in order starting at CS_EPOCH. So
    what's on at any moment (and the whole guide) follows from the lineup. We
    find that chunk, parse the lineup, and use the same formula. If the site's
    code can't be read, /channels.json is used instead (same formula; it can be
    out of date, so the timing may then differ from the website)."""

    id_prefix = "cs"
    group = "Channel Surfer"
    source_url = "https://channelsurfer.tv"
    fills_guide = True

    def __init__(self):
        self.lock = threading.Lock()
        self.channels = {}       # num -> {"name", "videos": [meta...], "total"}
        self.meta_by_id = {}
        self.version = None
        self.origin = None       # "site code" | "channels.json"
        self.chunk_hint = None   # last chunk path that held the lineup
        self.time_offset = 0.0
        self.last_fetch = 0.0    # last successful lineup download
        self.last_check = 0.0
        self.last_attempt = 0.0
        self.cache = {}
        self.path = os.path.join(DATA_DIR, "channelsurfer_lineup.json")
        os.makedirs(DATA_DIR, exist_ok=True)
        try:
            with open(self.path) as f:
                saved = json.load(f)
            self._load(saved["data"], saved.get("version"), saved.get("origin"))
            self.chunk_hint = saved.get("chunk")
            self.last_fetch = float(saved.get("fetched", 0))
            log.info("loaded cached lineup (%d channels, version %s)", len(self.channels), self.version)
        except (OSError, ValueError, TypeError, KeyError):
            pass

    def now(self):
        return time.time()

    def to_wall(self, ts):
        return ts

    def _load(self, data, version, origin):
        channels, by_id = {}, {}
        for ch in data if isinstance(data, list) else []:
            try:
                num = int(ch["number"])
            except (KeyError, TypeError, ValueError):
                continue
            vids = []
            for v in ch.get("videos") or []:
                vid = v.get("id")
                try:
                    dur = int(v.get("durationSec"))
                except (TypeError, ValueError):
                    continue
                if not (isinstance(vid, str) and len(vid) == 11) or dur <= 0:
                    continue
                m = {"id": vid, "title": v.get("title"), "author": v.get("channelName"),
                     "year": v.get("year"), "duration": dur}
                vids.append(m)
                by_id.setdefault(vid, m)
            if vids:
                channels[num] = {"name": ch.get("name") or f"Channel {num}", "videos": vids,
                                 "total": sum(v["duration"] for v in vids)}
        if not channels:
            raise ValueError("lineup has no usable channels")
        with self.lock:
            self.channels, self.meta_by_id = channels, by_id
            self.version, self.origin = version, origin
            self.cache = {}

    # ---- getting the lineup -------------------------------------------------
    def _remote_version(self):
        try:
            return http_get_json(f"{CS_SITE}/channels-meta.json", timeout=15).get("version")
        except Exception:  # noqa: BLE001
            return None

    def _lineup_from_site(self):
        """Find the JS chunk holding the lineup and parse it."""
        page = http_get_text(f"{CS_SITE}/")
        paths = re.findall(r'/_next/static/chunks/[\w./-]+\.js', page)
        runtime = next((p for p in paths if "/webpack-" in p), None)
        if runtime:
            rt = http_get_text(CS_SITE + runtime)
            paths += ["/_next/" + p for p in re.findall(r'static/chunks/[\w./-]+\.js', rt)]
        seen, ordered = set(), []
        for p in ([self.chunk_hint] if self.chunk_hint else []) + paths:
            if p and p not in seen:
                seen.add(p)
                ordered.append(p)
        for p in ordered[:60]:
            try:
                js = http_get_text(CS_SITE + p)
            except Exception:  # noqa: BLE001
                continue
            k = js.find('[{id:"ch-')
            if k < 0 or "durationSec" not in js:
                continue
            data = _js_to_json(_js_array_at(js, k))
            vm = re.search(r'="([0-9a-f]{8,})",\w="\d{4}-\d\d-\d\dT', js[max(0, k - 400):k])
            return data, (vm.group(1) if vm else None), p
        raise ValueError("lineup not found in the site's scripts")

    def fetch(self):
        """Check the site's version often (tiny file); download the lineup when it
        changed, or at least every CHANNELSURFER_REFRESH_HOURS."""
        now = time.time()
        if self.channels and now - self.last_check < CS_CHECK:
            return
        self.last_check = now
        remote = self._remote_version()
        due = (not self.channels or now - self.last_fetch > CS_REFRESH
               or (remote and remote != self.version) or self.origin != "site code")
        if not due:
            return
        self.last_attempt = now
        try:
            data, version, chunk = self._lineup_from_site()
            origin = "site code"
        except Exception as e:  # noqa: BLE001
            log.warning("could not read the lineup from channelsurfer.tv's code (%s); "
                        "using channels.json", e)
            data, version, chunk = http_get_json(f"{CS_SITE}/channels.json", timeout=30), remote, None
            origin = "channels.json"
        self._load(data, version or remote, origin)
        self.chunk_hint = chunk or self.chunk_hint
        self.last_fetch = time.time()
        try:
            atomic_write_json(self.path, {"data": data, "version": self.version, "origin": origin,
                                          "chunk": self.chunk_hint, "fetched": self.last_fetch})
        except OSError as e:
            log.warning("could not cache lineup: %s", e)
        log.info("lineup updated from %s: %d channels, %d videos (version %s)", origin,
                 len(self.channels), sum(len(c["videos"]) for c in self.channels.values()),
                 self.version)

    def fetch_if_due(self, min_gap=30):
        if time.time() - self.last_attempt < min_gap:
            return False
        try:
            self.last_check = 0
            self.fetch()
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("lineup fetch failed: %s", e)
            return False

    # ---- the schedule (channelsurfer.tv's formula) --------------------------
    def entries(self, num):
        """Everything airing from 3 h ago to GUIDE_HOURS ahead, in order."""
        now = time.time()
        bucket = int(now // 300)
        key = (num, bucket, self.version, self.origin)
        with self.lock:
            hit = self.cache.get(key)
            ch = self.channels.get(num)
        if hit is not None:
            return [dict(e) for e in hit]
        if not ch or ch["total"] <= 0:
            return []
        t0 = bucket * 300 - 3 * 3600
        t1 = bucket * 300 + 300 + GUIDE_HOURS * 3600
        vids, total = ch["videos"], ch["total"]
        u = int(t0 - CS_EPOCH)
        d = u % total
        acc, m = 0, 0
        for m, v in enumerate(vids):
            if acc + v["duration"] > d:
                break
            acc += v["duration"]
        p = CS_EPOCH + (u - (d - acc))
        out = []
        while p < t1:
            v = vids[m]
            out.append({"id": v["id"], "start": int(p), "duration": v["duration"],
                        "source": v.get("author") or ""})
            p += v["duration"]
            m = (m + 1) % len(vids)
        with self.lock:
            self.cache = {k: x for k, x in self.cache.items() if k[1] == bucket}
            self.cache[key] = out
        return [dict(e) for e in out]

    def extend(self):
        pass

    def mark_bad(self, vid):
        pass   # the schedule is the site's; an unplayable video is just skipped

    def channel_nums(self):
        with self.lock:
            return sorted(self.channels)

    def name(self, num):
        with self.lock:
            c = self.channels.get(num)
            return c["name"] if c else f"Channel {num}"

    def display_name(self, num):
        return self.name(num)

    def current(self, num, t=None):
        t = self.now() if t is None else t
        for e in self.entries(num):
            if e["start"] <= t < e["start"] + e["duration"]:
                return e
        return None

    def all_ids(self):
        ids = set()
        for n in self.channel_nums():
            ids.update(e["id"] for e in self.entries(n))
        return ids

    def meta(self, vid):
        with self.lock:
            return self.meta_by_id.get(vid)


class Titles:
    def __init__(self):
        self.path = os.path.join(DATA_DIR, "titles.json")
        self.lock = threading.Lock()
        self.cache = {}
        if os.path.exists(self.path):
            try:
                with open(self.path) as f:
                    self.cache = json.load(f)
            except Exception:  # noqa: BLE001
                self.cache = {}

    def get(self, vid):
        with self.lock:
            return self.cache.get(vid)

    def _lookup(self, vid):
        url = ("https://www.youtube.com/oembed?format=json&url="
               + urllib.parse.quote(f"https://www.youtube.com/watch?v={vid}", safe=""))
        try:
            d = http_get_json(url, timeout=10)
            return {"title": d.get("title"), "author": d.get("author_name"), "t": time.time()}
        except Exception:  # noqa: BLE001
            return {"title": None, "author": None, "t": time.time()}

    def prefetch(self, ids):
        now = time.time()
        with self.lock:
            todo = [v for v in ids
                    if v not in self.cache
                    or (self.cache[v].get("title") is None and now - self.cache[v]["t"] > 6 * 3600)]
        if not todo:
            return
        with ThreadPoolExecutor(max_workers=4) as ex:
            results = dict(zip(todo, ex.map(self._lookup, todo)))
        with self.lock:
            self.cache.update(results)
            keep = set(ids)
            if len(self.cache) > 4000:
                self.cache = {k: v for k, v in self.cache.items() if k in keep}
            try:
                atomic_write_json(self.path, self.cache)
            except OSError:
                pass
        log.info("guide titles: looked up %d videos", len(todo))


# --------------------------------------------------------------------------
# Resolver: yt-dlp lookups with caching
# --------------------------------------------------------------------------


class ResolveError(Exception):
    pass


def _lower_priority(nice):
    """Lower this thread's CPU priority (Linux: per thread; children inherit it)."""
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), nice)
    except (AttributeError, OSError):
        pass


def _load():
    try:
        return f"load {os.getloadavg()[0]:.1f}/{os.cpu_count()} cpus"
    except OSError:
        return "load n/a"


_PERMANENT = ("private video", "video unavailable", "has been removed", "not available in your country",
              "confirm your age", "members-only", "join this channel", "premieres in",
              "live event will begin", "copyright")


class _YtdlpLogger:
    """Keep yt-dlp's own messages out of the log; we log a short version."""
    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        log.debug("yt-dlp: %s", msg)

    def error(self, msg):
        log.debug("yt-dlp: %s", msg)


def _permanent(err):
    """Errors no other YouTube client will get around."""
    text = str(err).lower()
    return any(p in text for p in _PERMANENT)


def _short(err):
    text = str(err).splitlines()[0] if str(err) else type(err).__name__
    text = re.sub(r"^ERROR: \[youtube\] [\w-]+: ", "", text)
    return re.sub(r"https?://\S+", "<url>", text).split(". Use --cookies")[0][:160]


class Resolver:
    def __init__(self):
        self.lock = threading.Lock()
        self.cache = {}       # vid -> (expires_at, inputs)
        self.inflight = {}    # vid -> threading.Event
        self.failed = {}      # vid -> retry_after
        self.errors = {}      # vid -> message
        self.sem = threading.Semaphore(1)     # background warming: one at a time
        self.fg_sem = threading.Semaphore(3)  # viewers waiting: separate, so they never queue behind warming
        self.ydl_pool = {}
        self.stats = {"hits": 0, "misses": 0, "failures": 0}
        # Links stay valid for hours, so keep them across restarts.
        self.path = os.path.join(DATA_DIR, "links.json")
        self.dirty = False
        try:
            with open(self.path) as f:
                saved = json.load(f)
            now = time.time()
            self.cache = {v: (e, i) for v, (e, i) in saved.items() if e - now > 300}
            if self.cache:
                log.info("loaded %d cached stream links", len(self.cache))
        except (OSError, ValueError, TypeError):
            pass

    def save(self):
        with self.lock:
            if not self.dirty:
                return
            self.dirty = False
            snapshot = dict(self.cache)
        try:
            atomic_write_json(self.path, snapshot)
        except OSError as e:
            log.warning("could not save link cache: %s", e)

    @staticmethod
    def _expiry(url):
        try:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            if "expire" in q:
                return float(q["expire"][0])
            m = url.split("/expire/")
            if len(m) > 1:
                return float(m[1].split("/")[0])
        except (ValueError, IndexError):
            pass
        return time.time() + 3 * 3600

    def is_failed(self, vid):
        with self.lock:
            return self.failed.get(vid, 0) > time.time()

    def cached(self, vid, need_seconds=0):
        with self.lock:
            hit = self.cache.get(vid)
            if hit and hit[0] - time.time() > need_seconds + 120:
                return hit[1]
        return None

    def get(self, vid, need_seconds=0, client=None, background=False, fresh=False):
        """Return ffmpeg inputs for a video. client= forces a fresh lookup with
        that yt-dlp player client (used after YouTube refuses a cached link).
        background=True lookups (warming) queue behind each other; lookups for
        a viewer who is waiting skip that queue."""
        while True:
            with self.lock:
                hit = None if (client or fresh) else self.cache.get(vid)
                if hit and hit[0] - time.time() > need_seconds + 120:
                    self.stats["hits"] += 1
                    return hit[1]
                if not (client or fresh) and self.failed.get(vid, 0) > time.time():
                    raise ResolveError(self.errors.get(vid, "recently failed"))
                ev = self.inflight.get(vid)
                if ev is None:
                    ev = threading.Event()
                    self.inflight[vid] = ev
                    owner = True
                else:
                    owner = False
            if not owner:
                ev.wait(60)
                continue
            try:
                self.stats["misses"] += 1
                t0 = time.time()
                with (self.sem if background else self.fg_sem):
                    try:
                        inputs = self._extract(vid, client)
                    except Exception as first:  # noqa: BLE001
                        if client or not YT_FALLBACK_CLIENT or _permanent(first):
                            raise
                        log.info("lookup of %s failed (%s), trying client %s", vid,
                                 _short(first), YT_FALLBACK_CLIENT)
                        client = YT_FALLBACK_CLIENT
                        inputs = self._extract(vid, client)
                exp = min(self._expiry(i["url"]) for i in inputs)
                with self.lock:
                    self.cache[vid] = (exp, inputs)
                    self.dirty = True
                    self.failed.pop(vid, None)
                log.info("resolved %s in %.1fs%s", vid, time.time() - t0,
                         f" (client {client})" if client else "")
                return inputs
            except Exception as e:  # noqa: BLE001
                msg = _short(e)
                with self.lock:
                    self.failed[vid] = time.time() + 3600
                    self.errors[vid] = msg
                    self.stats["failures"] += 1
                log.warning("could not resolve %s: %s", vid, msg)
                raise ResolveError(msg) from e
            finally:
                with self.lock:
                    self.inflight.pop(vid, None)
                ev.set()

    def invalidate(self, vid):
        with self.lock:
            self.cache.pop(vid, None)
            self.dirty = True

    def prune(self):
        now = time.time()
        with self.lock:
            for k in [k for k, (exp, _) in self.cache.items() if exp < now]:
                del self.cache[k]
                self.dirty = True
            for k in [k for k, t in self.failed.items() if t < now]:
                del self.failed[k]
                self.errors.pop(k, None)

    def _borrow(self, client):
        """Reuse YoutubeDL objects: they keep YouTube's player code and solved
        challenges in memory, which makes repeat lookups much faster."""
        key = client or ""
        with self.lock:
            pool = self.ydl_pool.setdefault(key, [])
            if pool:
                return pool.pop()
        return yt_dlp.YoutubeDL(self._opts(client))

    def _give_back(self, client, ydl):
        with self.lock:
            self.ydl_pool.setdefault(client or "", []).append(ydl)

    def _opts(self, client):
        opts = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "format": YT_FORMAT,
            "noplaylist": True,
            "socket_timeout": 15,
            "cachedir": os.path.join(DATA_DIR, "yt-dlp-cache"),
        }
        if YT_COOKIES:
            opts["cookiefile"] = YT_COOKIES
        opts["logger"] = _YtdlpLogger()
        yt_args = {}
        clients = client or YT_PLAYER_CLIENT
        if clients:
            yt_args["player_client"] = clients.split(",")
        if not client:
            # The primary lookup only needs DASH formats; skipping the HLS
            # manifests saves a request or two. The fallback client keeps HLS.
            yt_args["skip"] = ["hls", "translated_subs"]
        opts["extractor_args"] = {"youtube": yt_args}
        return opts

    def _extract(self, vid, client=None):
        ydl = self._borrow(client)
        try:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
        except Exception:
            ydl = None            # don't reuse an instance that just failed
            raise
        finally:
            if ydl is not None:
                self._give_back(client, ydl)
        if info.get("is_live"):
            raise ResolveError("live streams are not supported")
        fmts = info.get("requested_formats") or [info]
        inputs = []
        for f in fmts:
            if not f.get("url"):
                continue
            inputs.append({
                "url": f["url"],
                "headers": f.get("http_headers") or info.get("http_headers") or {},
                "video": f.get("vcodec") not in (None, "none"),
                "audio": f.get("acodec") not in (None, "none"),
            })
        if not inputs or not any(i["video"] for i in inputs):
            raise ResolveError("no playable video format")
        return inputs


# --------------------------------------------------------------------------
# ffmpeg command building
# --------------------------------------------------------------------------


def _video_filter():
    vf = (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
          f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={FPS}")
    if ENCODER == "vaapi":
        vf += ",format=nv12,hwupload"
    else:
        vf += ",format=yuv420p"
    return vf


def _encode_args(ts_offset, duration):
    gop = str(FPS * 2)
    bufsize = f"{int(VIDEO_BITRATE.rstrip('kK')) * 2}k" if VIDEO_BITRATE[-1] in "kK" else VIDEO_BITRATE
    if ENCODER == "vaapi":
        v = ["-c:v", "h264_vaapi", "-g", gop, "-bf", "0"]
        if VAAPI_RC == "cqp":
            # Fixed quality: works on Intel low-power encoders without HuC firmware.
            v += ["-rc_mode", "CQP", "-qp", VAAPI_QP]
        else:
            v += ["-b:v", VIDEO_BITRATE, "-maxrate", VIDEO_BITRATE]
        if VAAPI_LOW_POWER:
            v += ["-low_power", "1"]
    else:
        v = ["-c:v", "libx264", "-preset", X264_PRESET, "-tune", "zerolatency",
             "-profile:v", "high", "-level", "4.0",
             "-b:v", VIDEO_BITRATE, "-maxrate", VIDEO_BITRATE, "-bufsize", bufsize,
             "-g", gop, "-keyint_min", gop, "-sc_threshold", "0",
             "-x264-params", "repeat-headers=1"]
    a = ["-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ac", "2", "-ar", "48000"]
    out = ["-t", f"{duration:.3f}",
           "-output_ts_offset", f"{ts_offset:.3f}",
           "-mpegts_flags", "+resend_headers",
           "-f", "mpegts", "pipe:1"]
    return v + a + out


def build_video_cmd(inputs, start_at, ts_offset, duration, burst=0.0):
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error"]
    if ENCODER == "vaapi":
        cmd += ["-vaapi_device", VAAPI_DEVICE]
    vidx = aidx = None
    for n, inp in enumerate(inputs):
        url = inp["url"]
        if url.startswith("http"):
            hdr = "".join(f"{k}: {v}\r\n" for k, v in inp["headers"].items())
            if hdr:
                cmd += ["-headers", hdr]
            cmd += ["-reconnect", "1", "-reconnect_on_network_error", "1",
                    "-reconnect_delay_max", "4"]
        # Burst only on tune-in so the player fills its buffer fast; later
        # segments run at real time so we stay in step with YTCH's schedule.
        cmd += ["-readrate", "1", "-readrate_initial_burst", f"{burst:g}",
                "-probesize", "1000000", "-analyzeduration", "1000000"]
        if start_at > 0:
            cmd += ["-ss", f"{start_at:.2f}"]
        cmd += ["-i", url]
        if inp["video"] and vidx is None:
            vidx = n
        if inp["audio"] and aidx is None:
            aidx = n
    if aidx is None:  # silent video: add a silent track so the stream layout never changes
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        aidx = len(inputs)
    cmd += ["-map", f"{vidx}:v:0", "-map", f"{aidx}:a:0",
            "-vf", _video_filter(), "-af", "aresample=48000:async=1"]
    return cmd + _encode_args(ts_offset, duration)


def _try_encode():
    cmd = build_slate_cmd("test", 0, 2)
    cmd[cmd.index("pipe:1")] = "-"
    try:
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
        return r.returncode == 0, r.stderr.decode("utf-8", "replace").strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)


def check_encoder():
    """With ENCODER=vaapi, try each workable hardware setup with a 2-second
    test encode and keep the first that works. If none does, log why and fall
    back to software so channels never come up black."""
    global ENCODER, VAAPI_LOW_POWER, VAAPI_RC
    if ENCODER != "vaapi":
        return
    lps = [VAAPI_LOW_POWER_SETTING == "1"] if VAAPI_LOW_POWER_SETTING in ("0", "1") else [False, True]
    rcs = [VAAPI_RC_SETTING] if VAAPI_RC_SETTING in ("vbr", "cqp") else ["vbr", "cqp"]
    errors = []
    for rc in rcs:
        for lp in lps:
            VAAPI_LOW_POWER, VAAPI_RC = lp, rc
            ok, err = _try_encode()
            label = f"{'low power' if lp else 'normal'} mode, {rc}"
            if ok:
                log.info("hardware encoding (VA-API, %s) works", label)
                return
            last = (err.splitlines() or ["unknown error"])[-1][:200]
            errors.append(f"{label}: {last}")
    for e in errors:
        log.warning("VA-API test failed (%s)", e)
    log.warning("hardware encoding unavailable, falling back to libx264")
    ENCODER = "libx264"


def build_slate_cmd(text, ts_offset, duration):
    safe = text.replace("\\", "").replace(":", "\\:").replace("'", "")
    draw = (f"drawtext=fontfile={FONT}:text='{safe}':fontcolor=white:fontsize=36:"
            f"x=(w-text_w)/2:y=(h-text_h)/2")
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error"]
    if ENCODER == "vaapi":
        cmd += ["-vaapi_device", VAAPI_DEVICE]
    cmd += ["-readrate", "1", "-f", "lavfi", "-i", f"color=c=0x1c1c28:s={WIDTH}x{HEIGHT}:r={FPS}",
            "-readrate", "1", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
            "-map", "0:v", "-map", "1:a",
            "-vf", (draw + "," + _video_filter()) if os.path.exists(FONT) else _video_filter(),
            "-af", "aresample=48000"]
    return cmd + _encode_args(ts_offset, duration)


# --------------------------------------------------------------------------
# Sessions: one ffmpeg pipeline per watched channel, shared by all viewers
# --------------------------------------------------------------------------


VIDEO_PID = 0x100   # ffmpeg's mpegts muxer gives the first (video) stream this PID


def clean_start(data):
    """Trim recent MPEG-TS data so it starts at the stream headers (PAT/PMT)
    just before the earliest video keyframe. Joining mid-GOP would leave the
    player waiting for the next keyframe. Returns data unchanged if none found."""
    n = len(data) // TS_PACKET
    last_pat = None
    for i in range(n):
        o = i * TS_PACKET
        if data[o] != 0x47:
            return data            # not aligned (shouldn't happen): don't touch it
        pid = ((data[o + 1] & 0x1F) << 8) | data[o + 2]
        if pid == 0:
            last_pat = o
            continue
        if pid != VIDEO_PID or last_pat is None or not data[o + 1] & 0x40:
            continue                # only the first packet of a video frame
        has_af = (data[o + 3] >> 4) & 0x2
        if has_af and data[o + 4] > 0 and data[o + 5] & 0x40:   # random access indicator
            return data[last_pat:]
    return data


class Client:
    def __init__(self):
        self.q = queue.Queue(maxsize=CLIENT_QUEUE)
        self.dead = False


class Session(threading.Thread):
    def __init__(self, num, manager):
        super().__init__(daemon=True, name=f"ch{num}")
        self.num = num
        self.mgr = manager
        self.lock = threading.Lock()
        self.clients = set()
        self.ring = deque()
        self.ring_size = 0
        self.empty_since = time.time()
        self.stop_evt = threading.Event()
        self.proc = None
        self.played = set()       # schedule starts already aired in this session
        self.skip = set()         # video ids that failed in this session
        self.retries = {}         # video id -> refused-link retries so far
        self.now_playing = None
        self.started = time.time()
        self.bytes_out = 0
        self.seg_bytes = 0
        self.seg_failed_early = False
        self.t0 = None            # when this channel's first video bytes went out

    # ---- viewers ----
    def subscribe(self):
        c = Client()
        with self.lock:
            if self.ring:
                # Hand over the recent buffer as one piece (it can be hundreds
                # of tiny reads, which would overflow a fresh viewer's queue),
                # starting cleanly at a keyframe so the player can show a
                # picture straight away.
                c.q.put_nowait(clean_start(b"".join(self.ring)))
            self.clients.add(c)
        return c

    def unsubscribe(self, c):
        with self.lock:
            self.clients.discard(c)
            if not self.clients:
                self.empty_since = time.time()

    def viewer_count(self):
        with self.lock:
            return len(self.clients)

    def is_idle(self):
        with self.lock:
            return not self.clients

    def _idle_expired(self):
        with self.lock:
            if self.clients:
                return False
            if time.time() - self.empty_since > IDLE_GRACE:
                return True
        return not self.mgr.may_linger(self)

    def _broadcast(self, chunk):
        with self.lock:
            self.ring.append(chunk)
            self.ring_size += len(chunk)
            while self.ring_size > RING_BYTES and len(self.ring) > 1:
                self.ring_size -= len(self.ring.popleft())
            for c in list(self.clients):
                try:
                    c.q.put_nowait(chunk)
                except queue.Full:
                    c.dead = True
                    self.clients.discard(c)
                    log.warning("ch%d: dropping a client that fell too far behind", self.num)
        self.bytes_out += len(chunk)
        if self.t0 is None:
            self.t0 = time.time()

    # ---- schedule walking ----
    def _plan(self):
        """Return (entry, start_at) for what should air next, or None."""
        sched = self.mgr.schedule
        for attempt in range(2):
            t = sched.now()
            entries = sched.entries(self.num)
            cands = [e for e in entries
                     if e["start"] + e["duration"] > t
                     and e["start"] not in self.played
                     and e["id"] not in self.skip
                     and not self.mgr.resolver.is_failed(e["id"])]
            if cands:
                e = cands[0]
                if e["start"] <= t:
                    start_at = t - e["start"]
                    if start_at < 10:          # same rule as YTCH's player
                        start_at = 0.0
                else:
                    start_at = 0.0             # ahead of schedule (after a skip)
                return e, start_at
            if attempt == 0 and not sched.fetch_if_due():
                break
        return None

    def _prefetch_next(self, after_start):
        """Resolve the next two upcoming videos so the transition is instant."""
        n = 0
        for e in self.mgr.schedule.entries(self.num):
            if e["start"] > after_start and e["id"] not in self.skip \
                    and not self.mgr.resolver.is_failed(e["id"]):
                self.mgr.warm_async(e["id"], e["duration"], priority=True)
                n += 1
                if n == 2:
                    return

    # ---- main loop ----
    def run(self):
        log.info("ch%d: session started", self.num)
        ts_offset = 0.0
        try:
            while not self.stop_evt.is_set() and not self._idle_expired():
                plan = self._plan()
                if plan is None:
                    self.now_playing = None
                    ts_offset += self._run_ffmpeg(
                        build_slate_cmd("We'll be right back", ts_offset, 15), 15, ts_offset) + 0.05
                    continue
                e, start_at = plan
                remaining = max(1.0, e["duration"] - start_at)
                try:
                    inputs = self.mgr.resolver.get(e["id"], need_seconds=remaining)
                except ResolveError:
                    self.skip.add(e["id"])
                    self.mgr.schedule.mark_bad(e["id"])
                    ts_offset += self._run_ffmpeg(
                        build_slate_cmd("Technical difficulties", ts_offset, 4), 4, ts_offset) + 0.05
                    continue
                self.played.add(e["start"])
                self.now_playing = {"id": e["id"], "start_at": round(start_at, 1),
                                    "duration": e["duration"]}
                # Keep the viewer's player about BURST seconds ahead. Each new
                # video takes a moment to open, which eats into that buffer; a
                # short catch-up burst refills it so it never runs dry (which
                # shows up as a freeze when one video changes to the next).
                if self.t0 is None:
                    burst, lead = BURST, 0.0
                else:
                    lead = ts_offset - (time.time() - self.t0)
                    burst = max(0.0, min(BURST + 2.0, BURST - lead))
                log.info("ch%d: playing %s from %.0fs%s", self.num, e["id"], start_at,
                         f" (buffer {lead:.1f}s)" if self.t0 is not None else "")
                prefetch_at = time.time() + max(0.0, remaining - 90)
                threading.Timer(max(0.0, prefetch_at - time.time()),
                                self._prefetch_next, args=(e["start"],)).start()
                emitted = self._run_ffmpeg(
                    build_video_cmd(inputs, start_at, ts_offset, remaining, burst), remaining, ts_offset,
                    burst)
                if self.seg_failed_early and not self.stop_evt.is_set() \
                        and not self._idle_expired():
                    # Died almost immediately: YouTube refused the link (often 403).
                    self.mgr.resolver.invalidate(e["id"])
                    n = self.retries.get(e["id"], 0)
                    if n < 2:
                        self.retries[e["id"]] = n + 1
                        try:
                            if n == 0:
                                # A brand-new link usually works; if the normal client
                                # can't give one, get() falls back to YT_FALLBACK_CLIENT.
                                self.mgr.resolver.get(e["id"], need_seconds=remaining, fresh=True)
                            elif YT_FALLBACK_CLIENT:
                                self.mgr.resolver.get(e["id"], need_seconds=remaining,
                                                      client=YT_FALLBACK_CLIENT)
                            else:
                                raise ResolveError("no fallback client")
                            self.played.discard(e["start"])   # replay it, re-synced to now
                            log.info("ch%d: retrying %s with a fresh link", self.num, e["id"])
                        except ResolveError:
                            self.skip.add(e["id"])
                    else:
                        self.skip.add(e["id"])
                # small gap so the last AAC frame never overlaps the next segment
                ts_offset += max(emitted, 0.5) + 0.05
        finally:
            self._kill()
            with self.lock:
                for c in self.clients:
                    c.dead = True
                self.clients.clear()
            self.mgr.session_ended(self)
            log.info("ch%d: session stopped", self.num)

    def _run_ffmpeg(self, cmd, planned, ts_offset, burst=0.0):
        """Run one ffmpeg segment, fan out its output. Returns seconds emitted (upper bound)."""
        t0 = time.time()
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         bufsize=0)
        except OSError as e:
            log.error("ch%d: cannot start ffmpeg: %s", self.num, e)
            time.sleep(2)
            return 0.5
        err_tail = deque(maxlen=8)

        def drain(p=self.proc):
            for line in iter(p.stderr.readline, b""):
                err_tail.append(line.decode("utf-8", "replace").strip())
        drainer = threading.Thread(target=drain, daemon=True)
        drainer.start()

        fd = self.proc.stdout.fileno()
        pending = b""
        self.seg_bytes = 0
        while True:
            try:
                data = os.read(fd, READ_SIZE)
            except OSError:
                break
            if not data:
                break
            pending += data
            usable = len(pending) - (len(pending) % TS_PACKET)
            if usable:
                self.seg_bytes += usable
                self._broadcast(pending[:usable])
                pending = pending[usable:]
            if self.stop_evt.is_set() or self._idle_expired():
                self._kill()
                break
        rc = self.proc.wait()
        drainer.join(timeout=2)
        self.proc = None
        elapsed = time.time() - t0
        self.seg_failed_early = rc != 0 and (self.seg_bytes == 0 or elapsed < 3)
        if rc != 0 and err_tail and not self.stop_evt.is_set() and not self._idle_expired():
            msg = " | ".join(dict.fromkeys(re.sub(r"https?://\S+", "<url>", l) for l in err_tail))
            log.warning("ch%d: ffmpeg exited %s: %s", self.num, rc, msg[:500])
        if self.seg_bytes == 0:
            return 0.0
        if rc == 0:
            return planned
        # ffmpeg is rate limited, so it can't have emitted more than this:
        return min(planned, elapsed + burst + 1.0)

    def _kill(self):
        p = self.proc
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(3)
            except subprocess.TimeoutExpired:
                p.kill()

    def stop(self):
        self.stop_evt.set()
        self._kill()


class Manager:
    def __init__(self):
        os.makedirs(DATA_DIR, exist_ok=True)
        self.schedule = PlannedSchedule() if SOURCE == "channelsurfer" else Schedule()
        log.info("channel source: %s", self.schedule.source_url)
        self.titles = Titles()
        self.resolver = Resolver()
        self.lock = threading.Lock()
        self.sessions = {}
        self.recent = {}   # num -> last tuned time (kept across restarts for warming)
        self.recent_path = os.path.join(DATA_DIR, "recent.json")
        try:
            with open(self.recent_path) as f:
                self.recent = {int(k): float(v) for k, v in json.load(f).items()}
        except (OSError, ValueError, TypeError, AttributeError):
            self.recent = {}
        # Background lookups run at low CPU priority (yt-dlp's JavaScript solver
        # inherits it), so they never slow down a stream someone is watching.
        self.warm_pool = ThreadPoolExecutor(max_workers=1, initializer=_lower_priority,
                                            initargs=(WARM_NICE,))
        self.next_pool = ThreadPoolExecutor(max_workers=1, initializer=_lower_priority,
                                            initargs=(NEXT_NICE,))
        self.warm_pending = set()

    def tune(self, num):
        """Attach a viewer to channel num, starting the channel if needed.
        The viewer is attached before the channel starts, so a new channel
        never sees itself as idle."""
        with self.lock:
            s = self.sessions.get(num)
            new = s is None or not s.is_alive() or s.stop_evt.is_set()
            if new:
                s = Session(num, self)
                self.sessions[num] = s
            running = s.bytes_out > 0
            client = s.subscribe()
            if new:
                s.start()
            self.recent[num] = time.time()
            recent = dict(self.recent)
        try:
            atomic_write_json(self.recent_path, recent)
        except OSError:
            pass
        return s, client, running

    def session_ended(self, s):
        with self.lock:
            if self.sessions.get(s.num) is s:
                del self.sessions[s.num]

    def may_linger(self, session):
        """True if this idle session is among the most recently left ones."""
        with self.lock:
            idle = [s for s in self.sessions.values() if s.is_alive() and s.is_idle()]
        idle.sort(key=lambda s: s.empty_since, reverse=True)
        return session in idle[:MAX_IDLE_CHANNELS]

    def active(self):
        with self.lock:
            return {n: s for n, s in self.sessions.items() if s.is_alive()}

    # ---- warming ----
    def warm_async(self, vid, need_seconds, priority=False):
        """Look a video up in the background. priority=True is for the next
        video on a channel someone is watching: it skips the warming queue."""
        if self.resolver.cached(vid, need_seconds) or self.resolver.is_failed(vid):
            return
        with self.lock:
            if vid in self.warm_pending:
                return
            self.warm_pending.add(vid)

        def job():
            try:
                if self.resolver.cached(vid, need_seconds):
                    return
                self.resolver.get(vid, need_seconds, background=not priority)
            except ResolveError:
                pass
            finally:
                with self.lock:
                    self.warm_pending.discard(vid)
        (self.next_pool if priority else self.warm_pool).submit(job)

    def warm_targets(self):
        nums = self.schedule.channel_nums()
        if WARM_MODE == "all":
            return nums
        if WARM_MODE != "nearby" or not nums:
            return []
        now = time.time()
        with self.lock:
            hot = set(self.sessions) | {n for n, t in self.recent.items()
                                        if now - t < WARM_RECENT_HOURS * 3600}
        targets = set()
        for n in hot:
            for d in range(-WARM_RADIUS, WARM_RADIUS + 1):
                targets.add(nums[(nums.index(n) + d) % len(nums)] if n in nums else n)
        return sorted(targets)

    def warm_loop(self):
        while True:
            try:
                self.resolver.prune()
                self.resolver.save()
                t = self.schedule.now()
                targets = self.warm_targets()
                # Channels near what you watch first, then the rest.
                with self.lock:
                    hot = set(self.sessions) | set(self.recent)
                nums = self.schedule.channel_nums()

                def closeness(n):
                    if not hot or n not in nums:
                        return 0
                    return min(abs(nums.index(n) - nums.index(h)) for h in hot if h in nums) \
                        if any(h in nums for h in hot) else 0
                targets.sort(key=closeness)
                # Every channel's current video first, then every channel's next one.
                for slot in (0, 1):
                    for n in targets:
                        upcoming = [e for e in self.schedule.entries(n)
                                    if e["start"] + e["duration"] > t]
                        if len(upcoming) > slot:
                            e = upcoming[slot]
                            self.warm_async(e["id"], e["start"] + e["duration"] - t)
            except Exception as e:  # noqa: BLE001
                log.warning("warm loop: %s", e)
            time.sleep(45)

    def refresh_loop(self):
        while True:
            try:
                self.schedule.fetch()
            except Exception as e:  # noqa: BLE001
                log.warning("schedule fetch failed: %s", e)
            try:
                # Only look up titles the source doesn't already give us.
                self.titles.prefetch({v for v in self.schedule.all_ids()
                                      if not self.schedule.meta(v)})
            except Exception as e:  # noqa: BLE001
                log.warning("title lookup failed: %s", e)
            time.sleep(LIST_REFRESH)

    def update_loop(self):
        """Once a day, when idle, update yt-dlp and restart if it changed."""
        last = time.time()
        while True:
            time.sleep(1800)
            if time.time() - last < 86400 or self.active():
                continue
            last = time.time()
            before = yt_dlp.version.__version__
            try:
                subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-U",
                                "--no-cache-dir", "yt-dlp[default]"],
                               check=True, timeout=600, capture_output=True)
                after = subprocess.run(
                    [sys.executable, "-c", "import yt_dlp;print(yt_dlp.version.__version__)"],
                    capture_output=True, text=True, timeout=60).stdout.strip()
            except Exception as e:  # noqa: BLE001
                log.warning("yt-dlp update failed: %s", e)
                continue
            if after and after != before and not self.active():
                log.info("yt-dlp updated %s -> %s, restarting", before, after)
                os._exit(0)

    # ---- outputs ----
    def m3u(self, base):
        lines = [f'#EXTM3U url-tvg="{base}/epg.xml" x-tvg-url="{base}/epg.xml"']
        sch = self.schedule
        for n in sch.channel_nums():
            name = sch.display_name(n)
            lines.append(f'#EXTINF:-1 tvg-id="{sch.id_prefix}.{n}" tvg-chno="{n}" tvg-name="{name}" '
                         f'group-title="{sch.group}",{name}')
            lines.append(f"{base}/stream/{n}.ts")
        return "\n".join(lines) + "\n"

    def xmltv(self):
        def ts(x):
            return datetime.fromtimestamp(x, timezone.utc).strftime("%Y%m%d%H%M%S +0000")
        esc = html.escape
        out = ['<?xml version="1.0" encoding="UTF-8"?>',
               f'<tv generator-info-name="ytch-bridge" source-info-url="{self.schedule.source_url}">']
        sch = self.schedule
        p = sch.id_prefix
        nums = sch.channel_nums()
        for n in nums:
            out.append(f'  <channel id="{p}.{n}"><display-name>{esc(sch.display_name(n))}'
                       f'</display-name><display-name>{n}</display-name></channel>')
        for n in nums:
            cat = esc(sch.display_name(n))
            entries = sch.entries(n)
            for e in entries:
                t = sch.meta(e["id"]) or self.titles.get(e["id"]) or {}
                title = t.get("title") or "YouTube video"
                author = t.get("author") or ""
                year = t.get("year")
                start = sch.to_wall(e["start"])
                stop = start + e["duration"]
                desc = " · ".join(str(x) for x in (author, year, f"youtube.com/watch?v={e['id']}") if x)
                out.append(
                    f'  <programme channel="{p}.{n}" start="{ts(start)}" stop="{ts(stop)}">'
                    f'<title>{esc(title)}</title>'
                    + (f'<sub-title>{esc(author)}</sub-title>' if author else "")
                    + f'<desc>{esc(desc)}</desc>'
                    + (f'<date>{year}</date>' if year else "")
                    + f'<category>{cat}</category><icon src="https://i.ytimg.com/vi/{e["id"]}/hqdefault.jpg"/></programme>')
            if sch.fills_guide:
                continue
            # YTCH only publishes ~2 h ahead. Fill the rest of the day with
            # placeholder blocks so the guide never looks empty between refreshes.
            last = self.schedule.to_wall(entries[-1]["start"] + entries[-1]["duration"]) \
                if entries else time.time()
            horizon = time.time() + EPG_FILL_HOURS * 3600
            while last < horizon:
                nxt = (int(last) // 3600 + 1) * 3600
                out.append(f'  <programme channel="{p}.{n}" start="{ts(last)}" stop="{ts(nxt)}">'
                           f'<title>More {cat}</title><desc>Schedule not published yet.</desc>'
                           f'<category>{cat}</category></programme>')
                last = nxt
        out.append("</tv>")
        return "\n".join(out) + "\n"

    def status(self):
        act = self.active()
        return {
            "channels": len(self.schedule.channel_nums()),
            "schedule_age_s": round(time.time() - self.schedule.last_fetch) if self.schedule.last_fetch else None,
            "clock_offset_s": round(self.schedule.time_offset, 1),
            "encoder": ENCODER,
            "source": SOURCE,
            "lineup": {"origin": getattr(self.schedule, "origin", None),
                       "version": getattr(self.schedule, "version", None)},
            "load": _load(),
            "yt_dlp": yt_dlp.version.__version__,
            "resolver": dict(self.resolver.stats, cached=len(self.resolver.cache),
                             failed=len(self.resolver.failed)),
            "warm_targets": self.warm_targets(),
            "sessions": {n: {"viewers": s.viewer_count(), "now_playing": s.now_playing,
                             "uptime_s": round(time.time() - s.started),
                             "mb_out": round(s.bytes_out / 1e6, 1)}
                         for n, s in act.items()},
        }


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

MGR = None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ytch-bridge"

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)

    def _base(self):
        return BASE_URL or f"http://{self.headers.get('Host', f'localhost:{PORT}')}"

    def _send(self, code, ctype, body, head=False):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if not head:
            self.wfile.write(data)

    def _stream_num(self, path):
        part = path[len("/stream/"):]
        part = part.split(".")[0]
        return int(part) if part.isdigit() else None

    def do_HEAD(self):
        self._route(head=True)

    def do_GET(self):
        self._route(head=False)

    def _route(self, head):
        path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        if path in ("/playlist.m3u", "/playlist.m3u8", "/channels.m3u"):
            return self._send(200, "audio/x-mpegurl; charset=utf-8", MGR.m3u(self._base()), head)
        if path in ("/epg.xml", "/xmltv.xml", "/guide.xml"):
            return self._send(200, "application/xml; charset=utf-8", MGR.xmltv(), head)
        if path == "/status":
            return self._send(200, "application/json", json.dumps(MGR.status(), indent=1), head)
        if path == "/":
            return self._send(200, "text/plain; charset=utf-8",
                              f"ytch-bridge\n\nM3U:   {self._base()}/playlist.m3u\n"
                              f"XMLTV: {self._base()}/epg.xml\nStatus: {self._base()}/status\n", head)
        if path.startswith("/stream/"):
            num = self._stream_num(path)
            if num is None or num not in MGR.schedule.channel_nums():
                return self._send(404, "text/plain", "no such channel\n", head)
            if head:
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.end_headers()
                return None
            return self._stream(num)
        return self._send(404, "text/plain", "not found\n", head)

    def _stream(self, num):
        session, client, warm = MGR.tune(num)
        t_connect = time.time()
        first = True
        log.info("ch%d: viewer connected (%s)%s", num, self.client_address[0],
                 ", channel already running" if warm else "")
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            while not client.dead:
                try:
                    chunk = client.q.get(timeout=30)
                except queue.Empty:
                    if not session.is_alive():
                        break
                    continue
                self.wfile.write(chunk)
                if first:
                    first = False
                    log.info("ch%d: first video sent %.1fs after tune-in (%s)", num,
                             time.time() - t_connect, _load())
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
        finally:
            session.unsubscribe(client)
            log.info("ch%d: viewer disconnected", num)


def main():
    global MGR
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")
    check_encoder()
    MGR = Manager()
    for target in (MGR.refresh_loop, MGR.warm_loop):
        threading.Thread(target=target, daemon=True).start()
    if AUTO_UPDATE:
        threading.Thread(target=MGR.update_loop, daemon=True).start()

    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True

    def shutdown(*_):
        for s in MGR.active().values():
            s.stop()
        MGR.resolver.save()
        threading.Thread(target=srv.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    log.info("ytch-bridge on :%d (encoder=%s, warm=%s)", PORT, ENCODER, WARM_MODE)
    srv.serve_forever()


if __name__ == "__main__":
    main()
