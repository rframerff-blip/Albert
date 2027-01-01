"""Albert's music: find a song on YouTube, play it in Albert's own page (2026-10-27).

Search is keyless: yt-dlp's YouTube search (flat, no download). Playback is
the official YouTube IFrame player inside the /voice page, so the sound comes
out of whatever device has Albert open (phone, Mac, the box) -- nothing is
downloaded or streamed through Hippocampus. Results that YouTube says can't
be embedded (oEmbed 401/404) are dropped; the page skips any that still
refuse (player errors 101/150) to the next result.
"""
import concurrent.futures
import re
import urllib.error
import urllib.request

MAX_RESULTS = 8
MIN_S, MAX_S = 45, 4 * 3600          # no Shorts, no 10-hour loops


def _thumb(vid):
    return f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg"


def _embeddable(vid, timeout=4):
    url = f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={vid}&format=json"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}),
                                    timeout=timeout) as r:
            return r.status == 200
    except urllib.error.HTTPError as e:
        return e.code not in (401, 403, 404)
    except Exception:                                             # noqa: BLE001 -- network: let the player decide
        return True


def _raw_search(query, n):
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist", "skip_download": True,
            "noplaylist": True}
    with yt_dlp.YoutubeDL(opts) as y:
        info = y.extract_info(f"ytsearch{n}:{query}", download=False)
    return info.get("entries") or []


def search(query, n=MAX_RESULTS):
    """[{id, title, channel, duration, thumb}] best first; [] when nothing playable."""
    items = []
    for e in _raw_search(query, n + 4):
        vid, dur = e.get("id"), e.get("duration")
        if not vid or not re.fullmatch(r"[\w-]{11}", vid):
            continue
        if e.get("live_status") in ("is_live", "is_upcoming"):
            continue
        if dur is not None and not (MIN_S <= dur <= MAX_S):
            continue
        items.append({"id": vid, "title": e.get("title") or "(untitled)", "channel": e.get("channel") or e.get("uploader") or "",
                      "duration": int(dur) if dur else None, "thumb": _thumb(vid)})
    with concurrent.futures.ThreadPoolExecutor(6) as ex:
        ok = list(ex.map(_embeddable, [x["id"] for x in items]))
    return [x for x, good in zip(items, ok) if good][:n]


def spoken_title(item):
    """'Hotel California (Official Audio)' -> 'Hotel California', for speech."""
    t = item.get("title") or ""
    t = re.sub(r"\s*[\(\[][^)\]]*(official|video|audio|lyric|remaster|hd|4k|visuali[sz]er|live)[^)\]]*[\)\]]", "", t, flags=re.I)
    t = re.sub(r"\s*\|.*$", "", t).strip(" -–—")
    m = re.match(r"^(.{2,40}?)\s+[-–—]\s+(.+)$", t)          # "Eagles - Hotel California"
    if m:
        t = f"{m.group(2).strip()} by {m.group(1).strip()}"
    return t or item.get("title") or "that"


# ------------------------------------------------------------------ albums (2026-11-20)
# "Artist, Album," in a playlist note (or "play <artist> album <album>"): find
# the album as a YouTube playlist and queue its tracks in order; if no good
# playlist, one full-album video. Cached for a day so a repeating playlist
# doesn't search again every pass.
import threading as _threading
import time as _time
import urllib.parse as _uparse

ALBUM_MAX_TRACKS = 40
ALBUM_TTL_S = 24 * 3600
_ALBUM_CACHE = {}
_ALBUM_LOCK = _threading.Lock()
_BAD_PL = re.compile(r"\b(?:karaoke|cover|covers|tribute|remix|instrumental|reaction|tutorial|lesson|8d|slowed|nightcore|mix\s+of)\b", re.I)
_SOFT_BAD = re.compile(r"\b(?:lyrics?|live|best\s+songs|playlist|collection|vol(?:ume)?\.?\s*\d|anniversary|celebration|concert|tour|sessions?|reactions?)\b", re.I)


def _words(t):
    return [w for w in re.sub(r"[^\w\s]", " ", (t or "").lower()).split() if w not in ("the", "a", "an", "and", "of")]


def _raw_playlists(query, n=12):
    import yt_dlp
    url = "https://www.youtube.com/results?search_query=" + _uparse.quote(query) + "&sp=EgIQAw%3D%3D"   # filter: playlists
    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True, "playlistend": n}
    with yt_dlp.YoutubeDL(opts) as y:
        info = y.extract_info(url, download=False)
    return [e for e in (info.get("entries") or []) if e.get("id")]


def _raw_playlist_tracks(pid, n=ALBUM_MAX_TRACKS):
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist", "skip_download": True, "playlistend": n}
    with yt_dlp.YoutubeDL(opts) as y:
        info = y.extract_info("https://www.youtube.com/playlist?list=" + pid, download=False)
    return info.get("title") or "", list(info.get("entries") or [])


def album_score(entry, artist, album):
    """Higher is a better match for the album as a YouTube playlist. <0: don't use."""
    title = entry.get("title") or ""
    if _BAD_PL.search(title) and not _BAD_PL.search(album):
        return -1
    tw, aw, rw = set(_words(title)), _words(album), _words(artist)
    if not aw or not all(w in tw for w in aw):
        return -1                                   # every album word must be in the title
    ch = set(_words(entry.get("channel") or entry.get("uploader") or ""))
    score = 10.0
    score += 4 * sum(w in tw for w in rw) / max(1, len(rw))
    if rw and all(w in ch for w in rw):
        score += 6                                  # the artist's own channel
    if re.search(r"official\s+album|full\s+album|\balbum\b", title, re.I):
        score += 3
    for m in _SOFT_BAD.finditer(title):
        if m.group(0).lower() not in album.lower():
            score -= 3
    extra = len(tw - set(aw) - set(rw) - {"full", "album", "official", "remaster", "remastered", "deluxe", "edition"})
    score -= 0.5 * extra
    return score


def _track(e):
    vid, dur = e.get("id"), e.get("duration")
    t = e.get("title") or ""
    if not vid or not re.fullmatch(r"[\w-]{11}", vid) or re.match(r"^\[(?:deleted|private)", t, re.I):
        return None
    if dur is not None and not (MIN_S <= dur <= MAX_S):
        return None
    return {"id": vid, "title": t or "(untitled)", "channel": e.get("channel") or e.get("uploader") or "",
            "duration": int(dur) if dur else None, "thumb": _thumb(vid)}


def find_album(artist, album):
    """{'title', 'source': 'playlist'|'video', 'tracks': [item, ...]} or None. Cached."""
    key = (" ".join(_words(artist)), " ".join(_words(album)))
    with _ALBUM_LOCK:
        hit = _ALBUM_CACHE.get(key)
        if hit and _time.time() - hit[0] < ALBUM_TTL_S:
            return hit[1]
    out = None
    cands = sorted(((album_score(e, artist, album), i, e) for i, e in enumerate(_raw_playlists(f"{artist} {album} album"))),
                   key=lambda x: (-x[0], x[1]))
    cands = [(sc, e) for sc, _, e in cands[:3] if sc >= 0]
    aw = _words(artist)

    def expand(c):
        sc, e = c
        title, entries = _raw_playlist_tracks(e["id"])
        tracks = [t for t in (_track(x) for x in entries) if t]
        with concurrent.futures.ThreadPoolExecutor(6) as ex:
            ok = list(ex.map(_embeddable, [t["id"] for t in tracks]))
        tracks = [t for t, good in zip(tracks, ok) if good]
        # Most tracks from the artist's own channel (or naming the artist): a real album, not a fan mix.
        own = sum(bool(aw) and all(w in set(_words(t["channel"] + " " + t["title"])) for w in aw) for t in tracks)
        return sc + 8 * own / max(1, len(tracks)), title or e.get("title") or album, e["id"], tracks
    if cands:
        with concurrent.futures.ThreadPoolExecutor(3) as ex:
            got = [g for g in ex.map(expand, cands) if len(g[3]) >= 3]
        if got:
            best = max(got, key=lambda g: g[0])
            out = {"title": best[1], "source": "playlist", "playlist_id": best[2], "tracks": best[3]}
    if out is None:
        vids = [v for v in search(f"{artist} {album} full album", n=4) if (v.get("duration") or 0) >= 15 * 60]
        if vids:
            out = {"title": vids[0]["title"], "source": "video", "tracks": vids[:1]}
    if out is not None:
        with _ALBUM_LOCK:
            _ALBUM_CACHE[key] = (_time.time(), out)
    return out


# ------------------------------------------------------------------ free-text albums (2026-11-21)
# The Player button sends typed text with no commas ("The Eagles Greatest Hits
# Volume 1"), so the artist and album aren't separated: match the whole text
# against playlist titles instead (most of its words, 'vol' = 'volume').
_ALIAS = {"vol": "volume", "pt": "part", "&": "and", "i": "1", "ii": "2", "iii": "3", "iv": "4"}
ALBUM_WORDS = re.compile(
    r"\b(?:greatest\s+hits|best\s+of|the\s+very\s+best|hits|vol(?:ume)?\.?\s*\d+|anthology|collection|essentials?|"
    r"gold|platinum|deluxe|remaster(?:ed)?|soundtrack|ost|lp|ep|discography|complete\s+recordings|unplugged|live\s+at|"
    r"\d{4}\s*-\s*\d{4}|full\s+album|album)\b", re.I)


def _awords(t):
    return [_ALIAS.get(w, w) for w in _words(re.sub(r"(?i)\bvol\.", "vol ", t or ""))]


def free_album_match(entry, q):
    """0..1: share of the request's words in the playlist title. -1: karaoke / covers / etc."""
    title = entry.get("title") or ""
    if _BAD_PL.search(title) and not _BAD_PL.search(q):
        return -1
    qw = [w for w in _awords(q) if w not in ("album", "full")]
    if not qw:
        return -1
    tw = set(_awords(title))
    return sum(w in tw for w in qw) / len(qw)


def find_album_free(q, min_match=0.8):
    """find_album() for one free-text string ('Eagles Greatest Hits Volume 1'). Cached."""
    key = ("", " ".join(_awords(q)))
    with _ALBUM_LOCK:
        hit = _ALBUM_CACHE.get(key)
        if hit and _time.time() - hit[0] < ALBUM_TTL_S:
            return hit[1]
    bare = re.sub(r"(?i)\b(?:full\s+)?album\b", " ", q).strip()
    scored = []
    for i, e in enumerate(_raw_playlists(f"{bare} album")):
        frac = free_album_match(e, bare)
        if frac >= min_match:
            t = e.get("title") or ""
            bonus = 0.05 * bool(re.search(r"official|full\s+album", t, re.I)) - 0.03 * len(_SOFT_BAD.findall(t))
            scored.append((frac + bonus, -i, e))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    out = None
    for _, _, e in scored[:3]:
        title, entries = _raw_playlist_tracks(e["id"])
        tracks = [t for t in (_track(x) for x in entries) if t]
        with concurrent.futures.ThreadPoolExecutor(6) as ex:
            ok = list(ex.map(_embeddable, [t["id"] for t in tracks]))
        tracks = [t for t, good in zip(tracks, ok) if good]
        if len(tracks) >= 3:
            out = {"title": title or e.get("title") or bare, "source": "playlist", "playlist_id": e["id"], "tracks": tracks}
            break
    if out is None:
        vids = [v for v in search(f"{bare} full album", n=4)
                if (v.get("duration") or 0) >= 15 * 60 and free_album_match(v, bare) >= min_match]
        if vids:
            out = {"title": vids[0]["title"], "source": "video", "tracks": vids[:1]}
    if out is not None:
        with _ALBUM_LOCK:
            _ALBUM_CACHE[key] = (_time.time(), out)
    return out
