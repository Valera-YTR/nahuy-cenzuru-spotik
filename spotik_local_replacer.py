"""Desktop helper for preparing local replacement tracks for Spotify."""
from __future__ import annotations

import base64
import csv
import difflib
import html
import http.cookiejar
import json
import math
import os
import random
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
import tkinter as tk
from tkinter import BOTH, BOTTOM, END, LEFT, RIGHT, X, Y, BooleanVar, StringVar, Tk, filedialog, messagebox
from tkinter import ttk
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlparse

try:
    from mutagen import File as MutagenFile
    from mutagen.id3 import APIC
except ImportError:
    MutagenFile = None
    APIC = None

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageChops, ImageTk
    from io import BytesIO
except ImportError:
    Image = None
    ImageDraw = None
    ImageFilter = None
    ImageChops = None
    ImageTk = None
    BytesIO = None

DB_URLS = (
    "https://raw.githubusercontent.com/fcensor-data/FkCensorData/refs/heads/main/list_v2.json",
    "https://raw.githubusercontent.com/Hazzz895/FckCensorData/refs/heads/main/list_v2.json",
    "https://raw.githubusercontent.com/Hazzz895/FckCensorData/refs/heads/main/list.json",
)
SPOTIFY_HELP = "https://support.spotify.com/article/local-files/"
MAX_DB_BYTES = 20_000_000
MAX_AUDIO_BYTES = 100_000_000
WATERMARK = "by Нахуй цензуру Спотик"
FFMPEG = shutil.which("ffmpeg")
YANDEX_SEARCH_URLS = (
    "https://api.music.yandex.ru/search",
    "https://api.music.yandex.net/search",
)
DEFAULT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
HTML_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
OTHER_SOURCE_CHOICES = (
    "SpotiDown + SoundCloud + SeFon + YouTube",
    "SpotiDown",
    "SoundCloud",
    "SeFon",
    "YouTube",
    "Internet Archive (Public Domain / CC)",
)
SOURCE_LABELS = {
    "spotidown": "SpotiDown",
    "soundcloud": "SoundCloud",
    "sefon": "SeFon",
    "youtube": "YouTube",
    "mp3party": "MP3Party",
    "internet_archive": "Internet Archive",
}
DEFAULT_OTHER_SOURCES = ["spotidown", "soundcloud", "sefon", "youtube"]

# Verified Yandex Music track IDs present in the current replacement index.
# This small alias list covers the songs the user named while the general
# Spotify-to-Yandex catalog resolver is designed without fragile public APIs.
KNOWN_TRACKS = {
    "плачь|rizza sqwore": "90237981",
    "на твиче|нексюша": "69420850",
    "анимешница|нексюша": "86503267",
    "мама я люблю|anacondaz": "25319594",
}


def norm(s: str) -> str:
    s = s.casefold().replace("ё", "е")
    return re.sub(r"[^\w]+", " ", s, flags=re.UNICODE).strip()


def safe_name(s: str) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s).strip(" .")
    return (s[:150] or "track")


def search_norm(s: str) -> str:
    s = re.sub(r"\((?:unreleased|неизданн\w*|демо)\)", " ", s, flags=re.IGNORECASE)
    return norm(s)


def audio_extension(data: bytes) -> str:
    """Infer an extension because the database stores extensionless asset URLs."""
    if data.startswith(b"ID3") or (len(data) > 1 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        return ".mp3"
    if data.startswith(b"OggS"):
        return ".ogg"
    if data.startswith(b"fLaC"):
        return ".flac"
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return ".wav"
    if len(data) > 12 and data[4:8] == b"ftyp":
        return ".m4a"
    return ".audio"


def normalize_cover_uri(value: str | None) -> str:
    if not value:
        return ""
    value = str(value).replace("%%", "400x400")
    if value.startswith("//"):
        return "https:" + value
    if not value.startswith(("https://", "http://")):
        value = "https://" + value.lstrip("/")
    return value


def fetch(url: str, limit: int, timeout: int = 30, headers: dict | None = None, retries: int = 3, referer: str | None = None) -> bytes:
    request_headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://music.yandex.ru/" if referer is None else referer,
    }
    if headers:
        request_headers.update(headers)
    req = urllib.request.Request(url, headers=request_headers)
    data = None
    attempts = max(1, retries)
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                if response.status != 200:
                    raise RuntimeError(f"HTTP {response.status}")
                data = response.read(limit + 1)
            break
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, socket.timeout, ssl.SSLError) as exc:
            reason = getattr(exc, "reason", exc)
            retryable = isinstance(reason, (TimeoutError, socket.timeout, ssl.SSLError)) or any(
                token in str(reason).casefold() for token in ("timed out", "handshake", "temporarily unavailable")
            )
            if not retryable or attempt == attempts - 1:
                raise
            time.sleep(0.5 * (attempt + 1))
    if data is None:
        raise RuntimeError("Сервер не вернул данные")
    if len(data) > limit:
        raise RuntimeError("Файл превышает допустимый размер")
    return data


def strip_html(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", value or ""))).strip()


def make_http_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def post_form_json(opener: urllib.request.OpenerDirector, url: str, fields: dict, referer: str, timeout: int = 30) -> dict:
    req = urllib.request.Request(url, data=urlencode(fields).encode("utf-8"), headers={
        "User-Agent": DEFAULT_UA,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Origin": "https://spotidown.app",
        "Referer": referer,
        "X-Requested-With": "XMLHttpRequest",
    })
    with opener.open(req, timeout=timeout) as response:
        raw = response.read(6_000_000)
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise RuntimeError("Сервер вернул не JSON") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("Сервер вернул неожиданный ответ")
    return payload


def spotidown_action(opener: urllib.request.OpenerDirector, query: str) -> dict:
    payload = post_form_json(
        opener, "https://spotidown.app/action",
        {"url": query, "g-recaptcha-response": ""},
        "https://spotidown.app/ru",
    )
    if payload.get("error"):
        raise RuntimeError(str(payload.get("message") or "SpotiDown не смог обработать запрос"))
    return payload


def spotidown_parse_forms(data: str) -> list[tuple[dict, dict]]:
    items = []
    for form in re.findall(r'<form[^>]*name="submitspurl"[^>]*>(.*?)</form>', data or "", re.S):
        inputs: dict[str, str] = {}
        for tag in re.findall(r"<input[^>]*>", form):
            name_match = re.search(r'name=["\']([^"\']+)', tag)
            value_match = re.search(r'value=["\']([^"\']*)', tag)
            if name_match and value_match:
                inputs[name_match.group(1)] = html.unescape(value_match.group(1))
        try:
            info = json.loads(base64.b64decode(inputs.get("data", "")).decode("utf-8"))
        except Exception:
            continue
        if isinstance(info, dict) and info.get("name"):
            items.append((inputs, info))
    return items


def spotidown_track(opener: urllib.request.OpenerDirector, inputs: dict) -> str:
    payload = post_form_json(
        opener, "https://spotidown.app/action/track",
        {"data": inputs.get("data", ""), "base": inputs.get("base", ""), "token": inputs.get("token", "")},
        "https://spotidown.app/ru",
    )
    if payload.get("error"):
        raise RuntimeError(str(payload.get("message") or "SpotiDown не выдал ссылку на MP3"))
    return str(payload.get("data") or "")


def extract_spotidown_mp3_link(body: str) -> str:
    candidates = []
    for match in re.finditer(r'<a[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', body or "", re.S):
        href = html.unescape(match.group(1))
        if not href.startswith("https://rapid.spotidown.app/"):
            continue
        if "download mp3" in strip_html(match.group(2)).casefold():
            return href
        candidates.append(href)
    for href in candidates:
        token = parse_qs(urlparse(href).query).get("token", [""])[0]
        try:
            payload = token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
        except Exception:
            continue
        if "cover" not in claims:
            return href
    return ""


def decode_sefon_protected_url(value: str, key: str) -> str:
    raw = value[1:] if value.startswith("#") else value
    for char in reversed(key):
        raw = char.join(raw.split(char)[::-1])
    return base64.b64decode(raw).decode("utf-8", errors="replace")


def search_spotidown(title: str, artist: str) -> list[dict]:
    query = f"{title} {artist}".strip()
    if not query:
        return []
    payload = spotidown_action(make_http_opener(), query)
    candidates = []
    for inputs, info in spotidown_parse_forms(str(payload.get("data") or ""))[:30]:
        tid = str(info.get("tid") or "").strip()
        name = str(info.get("name") or "").strip()
        if not tid or not name:
            continue
        duration = str(info.get("duration") or "").strip()
        cover = str(info.get("cover") or "").strip()
        if cover.startswith("//"):
            cover = "https:" + cover
        candidates.append({
            "id": tid, "title": name, "artist": str(info.get("artist") or "").strip(),
            "album": str(info.get("album") or "").strip(),
            "url": f"https://open.spotify.com/track/{tid}",
            "cover_url": cover, "duration": duration,
            "source": "spotidown", "source_label": SOURCE_LABELS["spotidown"],
            "details": "MP3" + (f" · {duration}" if duration else ""),
            "form": inputs, "query": query,
        })
    return candidates


def _mp3party_page_candidates(page: str) -> list[dict]:
    starts = [match.start() for match in re.finditer(r'<div class="track song-item"', page)]
    candidates = []
    for index, start in enumerate(starts[:30]):
        end = starts[index + 1] if index + 1 < len(starts) else min(len(page), start + 20000)
        block = page[start:end]

        def attr(name: str) -> str:
            match = re.search(rf'{name}="([^"]*)"', block)
            return html.unescape(match.group(1)) if match else ""

        sid = attr("data-js-id")
        name = attr("data-js-song-title").strip()
        performer = attr("data-js-artist-name").strip()
        if not sid or not name:
            continue
        raw_download = attr("data-download-url")
        download_url = ""
        if raw_download:
            parsed = urlparse(html.unescape(raw_download))
            if parsed.path.startswith("/yabanner"):
                download_url = parse_qs(parsed.query).get("url", [""])[0]
            elif raw_download.startswith("https://"):
                download_url = html.unescape(raw_download)
        parsed_download = urlparse(download_url)
        if parsed_download.scheme != "https" or not (parsed_download.hostname or "").endswith("mp3party.net"):
            download_url = f"https://dl2.mp3party.net/download/{sid}"
        image_match = re.search(r'<img[^>]*class="track__image"[^>]*src="([^"]+)"', block)
        cover = html.unescape(image_match.group(1)) if image_match else ""
        if not cover:
            cover = attr("data-js-image")
            if cover.startswith("/"):
                cover = "https://i.mp3party.net" + cover
        if cover.startswith("//"):
            cover = "https:" + cover
        info_items = [strip_html(item) for item in re.findall(r'<div class="track__info-item">(.*?)</div>', block, re.S)]
        info_items = [item for item in info_items if item]
        candidates.append({
            "id": sid, "title": name, "artist": performer, "album": "",
            "url": download_url, "cover_url": cover,
            "source": "mp3party", "source_label": SOURCE_LABELS["mp3party"],
            "details": " · ".join(["MP3", *info_items]),
        })
    return candidates


def search_mp3party(title: str, artist: str) -> list[dict]:
    queries = list(dict.fromkeys(query for query in (f"{title} {artist}".strip(), title.strip()) if query))
    for query in queries:
        url = "https://mp3party.net/search?" + urlencode({"q": query})
        page = fetch(
            url, 4_000_000, timeout=25, referer="https://mp3party.net/",
            headers={"Accept": HTML_ACCEPT}, retries=2,
        ).decode("utf-8", errors="replace")
        candidates = _mp3party_page_candidates(page)
        if candidates:
            return candidates
    return []


def _sefon_page_candidates(page: str) -> list[dict]:
    matches = list(re.finditer(r'<div class="mp3"\s+data-mp3_id="(\d+)"\s*>', page))
    candidates = []
    for index, match in enumerate(matches[:30]):
        start = match.start()
        end = matches[index + 1].start() if index + 1 < len(matches) else min(len(page), start + 15000)
        block = page[start:end]
        song_match = re.search(r'<div class="song_name">(.*?)</div>', block, re.S)
        artist_match = re.search(r'<div class="artist_name">(.*?)</div>', block, re.S)
        name = strip_html(song_match.group(1)) if song_match else ""
        performer = strip_html(artist_match.group(1)) if artist_match else ""
        if not name or not song_match:
            continue
        link_match = re.search(r'<a[^>]*href="([^"]+)"', song_match.group(1))
        if not link_match:
            continue
        page_path = html.unescape(link_match.group(1))
        if not page_path.startswith("/mp3/"):
            continue
        page_url = "https://sefon.pro" + page_path
        duration_match = re.search(r'<span class="value">\s*([0-9:]+)\s*</span>', block)
        duration = duration_match.group(1) if duration_match else ""
        candidates.append({
            "id": match.group(1), "title": name, "artist": performer, "album": "",
            "url": page_url, "page_url": page_url,
            "source": "sefon", "source_label": SOURCE_LABELS["sefon"],
            "details": "MP3" + (f" · {duration}" if duration else ""),
        })
    return candidates


def search_sefon(title: str, artist: str) -> list[dict]:
    queries = list(dict.fromkeys(query for query in (f"{title} {artist}".strip(), title.strip(), artist.strip()) if query))
    for query in queries:
        url = "https://sefon.pro/search/?" + urlencode({"q": query})
        page = fetch(
            url, 4_000_000, timeout=25, referer="https://sefon.pro/",
            headers={"Accept": HTML_ACCEPT}, retries=2,
        ).decode("utf-8", errors="replace")
        candidates = _sefon_page_candidates(page)
        if candidates:
            return candidates
    return []


_sc_client_cache = {"id": "", "expires_at": 0.0}
_sc_client_lock = threading.Lock()
_forhub_cooldown_until = 0.0
FORHUB_PAGE = "https://www.forhub.io/soundcloud/ru3/"


def is_soundcloud_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url or "").strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and (host == "soundcloud.com" or host.endswith(".soundcloud.com"))


def soundcloud_client_id(force: bool = False) -> str:
    now = time.time()
    with _sc_client_lock:
        if not force and _sc_client_cache["id"] and now < _sc_client_cache["expires_at"]:
            return str(_sc_client_cache["id"])
    page = fetch(
        "https://soundcloud.com/", 3_500_000, timeout=20, referer="https://soundcloud.com/",
        headers={"Accept": HTML_ACCEPT}, retries=2,
    ).decode("utf-8", errors="replace")
    match = re.search(r"window\.__sc_hydration\s*=\s*(\[.*?\])\s*;\s*</script>", page, re.S)
    if not match:
        match = re.search(r"window\.__sc_hydration\s*=\s*(\[.*?\])\s*;", page, re.S)
    if not match:
        raise RuntimeError("SoundCloud: не нашёл ключ API на странице")
    try:
        hydration = json.loads(match.group(1))
    except ValueError as exc:
        raise RuntimeError("SoundCloud: не разобрал данные страницы") from exc
    client_id = ""
    for item in hydration if isinstance(hydration, list) else []:
        if isinstance(item, dict) and item.get("hydratable") == "apiClient":
            client_id = str((item.get("data") or {}).get("id") or "").strip()
            if client_id:
                break
    if not client_id:
        raise RuntimeError("SoundCloud: ключ API не найден")
    with _sc_client_lock:
        _sc_client_cache["id"] = client_id
        _sc_client_cache["expires_at"] = time.time() + 6 * 60 * 60
    return client_id


def soundcloud_search_page(query: str, client_id: str) -> dict:
    params = urlencode({
        "q": query, "client_id": client_id, "limit": 20, "offset": 0,
        "linked_partitioning": 1, "app_locale": "en",
    })
    raw = fetch(
        f"https://api-v2.soundcloud.com/search/tracks?{params}", 4_000_000, timeout=20,
        referer="https://soundcloud.com/", headers={"Accept": "application/json, text/plain, */*"}, retries=2,
    )
    payload = json.loads(raw.decode("utf-8", errors="replace"))
    if not isinstance(payload, dict):
        raise RuntimeError("SoundCloud: неожиданный ответ поиска")
    return payload


def soundcloud_artwork_url(value: str) -> str:
    value = str(value or "").strip()
    if value.startswith("//"):
        value = "https:" + value
    if not value.startswith("https://"):
        return ""
    return re.sub(r"-(?:large|t\d+x\d+|small|tiny|mini|crop|badge|original)(?=\.[A-Za-z0-9]+(?:\?|$))", "-t500x500", value)


def soundcloud_duration_label(duration_ms: int) -> str:
    seconds = max(0, int(duration_ms or 0) // 1000)
    return f"{seconds // 60}:{seconds % 60:02d}"


def search_soundcloud(title: str, artist: str) -> list[dict]:
    queries = list(dict.fromkeys(
        query for query in (f"{title} {artist}".strip(), title.strip(), artist.strip()) if query
    ))
    if not queries:
        return []
    client_id = soundcloud_client_id()
    refreshed = False
    for query in queries:
        try:
            payload = soundcloud_search_page(query, client_id)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403) and not refreshed:
                refreshed = True
                client_id = soundcloud_client_id(force=True)
                payload = soundcloud_search_page(query, client_id)
            else:
                raise
        candidates = []
        for item in payload.get("collection") or []:
            if not isinstance(item, dict) or item.get("kind") != "track":
                continue
            track_url = str(item.get("permalink_url") or "").strip()
            if not is_soundcloud_url(track_url):
                continue
            name = str(item.get("title") or "").strip()
            if not name:
                continue
            user = item.get("user") or {}
            duration_ms = int(item.get("duration") or 0)
            duration = soundcloud_duration_label(duration_ms)
            details = "MP3" + (f" · {duration}" if duration_ms else "")
            if 0 < duration_ms <= 30500:
                details += " · превью"
            candidates.append({
                "id": str(item.get("id") or ""),
                "title": name,
                "artist": str(user.get("username") or "").strip(),
                "album": "",
                "url": track_url,
                "page_url": track_url,
                "cover_url": soundcloud_artwork_url(str(item.get("artwork_url") or "")),
                "duration": duration,
                "source": "soundcloud",
                "source_label": SOURCE_LABELS["soundcloud"],
                "details": details,
            })
        if candidates:
            return candidates
    return []


def youtube_video_id(value: str) -> str:
    try:
        parsed = urlparse(str(value or "").strip())
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    video_id = ""
    if host in ("youtu.be", "www.youtu.be"):
        video_id = parsed.path.strip("/").split("/")[0]
    elif host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"):
        if parsed.path == "/watch":
            video_id = parse_qs(parsed.query).get("v", [""])[0]
        elif parsed.path.startswith(("/shorts/", "/embed/", "/live/")):
            parts = [part for part in parsed.path.split("/") if part]
            video_id = parts[1] if len(parts) > 1 else ""
    return video_id if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) else ""


def _youtube_collect_videos(node, found: list[dict]) -> None:
    if isinstance(node, dict):
        renderer = node.get("videoRenderer")
        if isinstance(renderer, dict):
            found.append(renderer)
        for value in node.values():
            _youtube_collect_videos(value, found)
    elif isinstance(node, list):
        for value in node:
            _youtube_collect_videos(value, found)


def youtube_search_page(query: str) -> dict:
    url = "https://www.youtube.com/results?" + urlencode({"search_query": query, "hl": "ru", "gl": "RU"})
    page = fetch(
        url, 6_000_000, timeout=25, referer="https://www.youtube.com/", retries=2,
        headers={
            "Accept": HTML_ACCEPT,
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
            "Cookie": "CONSENT=YES+cb.20210328-17-p0.en+FX+123; SOCS=CAI",
        },
    ).decode("utf-8", errors="replace")
    match = re.search(r"var ytInitialData\s*=\s*(\{.*?\});\s*</script>", page, re.S)
    if not match:
        match = re.search(r'ytInitialData"\]\s*=\s*(\{.*?\});', page, re.S)
    if not match:
        match = re.search(r"ytInitialData\s*=\s*(\{.*?\})\s*;\s*</script>", page, re.S)
    if not match:
        raise RuntimeError("YouTube: не разобрал страницу поиска")
    try:
        payload = json.loads(match.group(1))
    except ValueError as exc:
        raise RuntimeError("YouTube: не разобрал данные поиска") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("YouTube: неожиданный ответ поиска")
    return payload


def search_youtube(title: str, artist: str) -> list[dict]:
    queries = list(dict.fromkeys(
        query for query in (f"{title} {artist}".strip(), title.strip(), artist.strip()) if query
    ))
    for query in queries:
        payload = youtube_search_page(query)
        renderers: list[dict] = []
        _youtube_collect_videos(payload, renderers)
        candidates, seen = [], set()
        for video in renderers:
            video_id = str(video.get("videoId") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) or video_id in seen:
                continue
            title_data = video.get("title") or {}
            name = "".join(str(run.get("text") or "") for run in title_data.get("runs") or []).strip()
            if not name:
                name = str(title_data.get("simpleText") or "").strip()
            if not name:
                continue
            seen.add(video_id)
            owner_data = video.get("ownerText") or video.get("longBylineText") or video.get("shortBylineText") or {}
            owner_runs = owner_data.get("runs") or []
            performer = str(owner_runs[0].get("text") or "").strip() if owner_runs else ""
            length = str((video.get("lengthText") or {}).get("simpleText") or "").strip()
            watch_url = f"https://www.youtube.com/watch?v={video_id}"
            candidates.append({
                "id": video_id,
                "title": name,
                "artist": performer,
                "album": "",
                "url": watch_url,
                "page_url": watch_url,
                "cover_url": f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg",
                "duration": length,
                "source": "youtube",
                "source_label": SOURCE_LABELS["youtube"],
                "details": "MP3" + (f" · {length}" if length else ""),
            })
        if candidates:
            return candidates
    return []


class _QuietYtDlpLogger:
    def debug(self, message): pass
    def info(self, message): pass
    def warning(self, message): pass
    def error(self, message): pass


def youtube_dlp_module():
    try:
        import yt_dlp
        return yt_dlp
    except ImportError as exc:
        raise RuntimeError("Для YouTube установи yt-dlp: py -3 -m pip install yt-dlp") from exc


def resolve_youtube_download(cand: dict) -> tuple[str, dict]:
    video_id = str(cand.get("id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        video_id = youtube_video_id(str(cand.get("page_url") or cand.get("url") or ""))
    if not video_id:
        raise RuntimeError("YouTube: нет идентификатора видео")
    return f"https://www.youtube.com/watch?v={video_id}", {"Accept": "*/*", "Referer": "https://www.youtube.com/"}


ZVUKOGRAM_PAGE = "https://zvukogram.com/youtube-audio/"
ZVUKOGRAM_API = "https://zvukogram.com/index.php"


def zvukogram_opener():
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def zvukogram_api(opener, csrf: str, action: str, payload: dict | None = None, query: dict | None = None,
                  timeout: int = 30, limit: int = 2_000_000, accept: str = "application/json, text/plain, */*") -> bytes:
    params = {"r": f"audioExtract/{action}"}
    if query:
        params.update(query)
    url = f"{ZVUKOGRAM_API}?{urlencode(params)}"
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": accept,
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        "Origin": "https://zvukogram.com",
        "Referer": ZVUKOGRAM_PAGE,
        "X-Extract-CSRF": csrf,
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(limit + 1)
    except urllib.error.HTTPError as exc:
        detail = exc.read(300_000).decode("utf-8", errors="replace")
        message = ""
        try:
            parsed = json.loads(detail)
            if isinstance(parsed, dict):
                message = str(parsed.get("error") or parsed.get("message") or "").strip()
        except ValueError:
            pass
        raise RuntimeError(message or f"HTTP {exc.code}") from exc
    if len(raw) > limit:
        raise RuntimeError("Аудио с YouTube превышает допустимый размер")
    return raw


def zvukogram_status(opener, csrf: str, job_id: str, retries: int = 3) -> dict:
    last_error: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            raw = zvukogram_api(opener, csrf, "status", query={"id": job_id}, timeout=30)
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
            if not isinstance(parsed, dict):
                raise RuntimeError("Звукограм вернул некорректный ответ")
            return parsed
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, ValueError, RuntimeError) as exc:
            last_error = exc
            message = str(exc).casefold()
            if isinstance(exc, RuntimeError) and ("истёк" in message or "не найден" in message):
                raise
            if attempt + 1 < retries:
                time.sleep(1.2 * (attempt + 1))
    if isinstance(last_error, RuntimeError):
        raise last_error
    reason = getattr(last_error, "reason", last_error) if last_error else "нет ответа"
    raise RuntimeError(f"Звукограм: потеряна связь с сервером ({str(reason)[:160]})")


def download_youtube_via_zvukogram(video_id: str) -> bytes:
    """Fetch audio from YouTube through the zvukogram.com converter (MP3, 192 kbps)."""
    opener = zvukogram_opener()
    page_request = urllib.request.Request(ZVUKOGRAM_PAGE, headers={
        "User-Agent": DEFAULT_UA,
        "Accept": HTML_ACCEPT,
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    })
    try:
        with opener.open(page_request, timeout=25) as response:
            page_html = response.read(2_000_000).decode("utf-8", errors="replace")
    except Exception as exc:
        raise RuntimeError(f"сервис недоступен ({friendly_source_error(exc)})") from exc
    config_match = re.search(r'<script[^>]*id=["\']ae-config["\'][^>]*>(.*?)</script>', page_html, re.S)
    if not config_match:
        raise RuntimeError("не удалось прочитать параметры страницы сервиса")
    try:
        config = json.loads(config_match.group(1))
    except ValueError as exc:
        raise RuntimeError("некорректные параметры страницы сервиса") from exc
    csrf = str(config.get("csrf") or "")
    if not csrf:
        raise RuntimeError("не удалось получить CSRF-токен сервиса")
    mode = str(config.get("mode") or "youtube")
    watch_url = f"https://www.youtube.com/watch?v={video_id}"
    raw = zvukogram_api(opener, csrf, "create", payload={"mode": mode, "kind": "link", "url": watch_url}, timeout=40)
    try:
        job = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise RuntimeError("сервис вернул некорректный ответ") from exc
    if not job.get("id"):
        active = job.get("active_job")
        if isinstance(active, dict) and active.get("id"):
            job = active
        else:
            raise RuntimeError(str(job.get("error") or "сервис не принял ссылку на видео"))
    job_id = str(job["id"])

    deadline = time.time() + 180
    while str(job.get("status") or "") != "ready":
        status = str(job.get("status") or "")
        if status in ("failed", "cancelled"):
            raise RuntimeError(str(job.get("error") or "сервис не смог извлечь аудио из видео"))
        if time.time() >= deadline:
            raise RuntimeError("сервис не успел извлечь аудио (таймаут)")
        time.sleep(2.0)
        job = zvukogram_status(opener, csrf, job_id)

    mp3_ready = str((job.get("formats") or {}).get("mp3", {}).get("status") or "") == "ready"
    if not mp3_ready:
        convert_ok = True
        try:
            raw = zvukogram_api(opener, csrf, "convert", payload={"id": job_id, "format": "mp3"}, timeout=40)
            job = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            convert_ok = False
        if convert_ok:
            deadline = time.time() + 180
            while True:
                state = (job.get("formats") or {}).get("mp3") or {}
                status = str(state.get("status") or "")
                if status == "ready":
                    mp3_ready = True
                    break
                if status == "failed" or time.time() >= deadline:
                    break
                time.sleep(2.0)
                job = zvukogram_status(opener, csrf, job_id)

    if mp3_ready:
        try:
            payload = zvukogram_api(
                opener, csrf, "media", query={"id": job_id, "format": "mp3", "download": "1"},
                timeout=120, limit=MAX_AUDIO_BYTES, accept="*/*",
            )
            if audio_extension(payload) == ".mp3":
                return payload
        except Exception:
            pass

    # Fallback when server-side MP3 conversion is unavailable: take the original stream
    # that the service already extracted; the caller converts it to MP3 locally.
    ready_formats = {
        key for key, value in (job.get("formats") or {}).items()
        if isinstance(value, dict) and value.get("status") == "ready"
    }
    original_format = str(job.get("format") or "").lower()
    if original_format not in ready_formats:
        original_format = next((key for key in ("m4a", "mp3", "ogg", "wav", "flac") if key in ready_formats), "")
    if not original_format:
        raise RuntimeError("сервис не отдал аудио для этого видео")
    payload = zvukogram_api(
        opener, csrf, "media", query={"id": job_id, "format": original_format, "download": "1"},
        timeout=120, limit=MAX_AUDIO_BYTES, accept="*/*",
    )
    if audio_extension(payload) == ".audio":
        raise RuntimeError("сервис вернул файл в неизвестном формате")
    return payload


def download_youtube_audio_ytdlp(video_id: str, dest: Path) -> None:
    yt_dlp = youtube_dlp_module()
    ffmpeg = FFMPEG or shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("Для скачивания с YouTube и конвертации в MP3 нужен FFmpeg.")
    temp_dir = dest.parent / f".ytdlp-{video_id}-{os.getpid()}-{int(time.time() * 1000)}"
    temp_dir.mkdir(parents=True, exist_ok=True)
    try:
        options = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "format": "bestaudio[ext=m4a]/bestaudio/best",
            "outtmpl": str(temp_dir / "audio.%(ext)s"),
            "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}],
            "ffmpeg_location": str(Path(ffmpeg).parent),
            "logger": _QuietYtDlpLogger(),
            "socket_timeout": 30,
            "retries": 3,
            "fragment_retries": 3,
        }
        with yt_dlp.YoutubeDL(options) as ydl:
            ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=True)
        produced = sorted(temp_dir.glob("audio*.mp3"), key=lambda item: item.stat().st_size, reverse=True)
        if not produced or produced[0].stat().st_size == 0:
            raise RuntimeError("YouTube не отдал аудио для этого видео")
        if produced[0].stat().st_size > MAX_AUDIO_BYTES:
            raise RuntimeError("Аудио с YouTube превышает допустимый размер")
        os.replace(produced[0], dest)
    except Exception as exc:
        if isinstance(exc, RuntimeError):
            raise
        message = str(exc)
        low = message.casefold()
        if "sign in to confirm" in low or "not a bot" in low:
            raise RuntimeError("YouTube требует подтверждение «вы не робот»; попробуй позже или выбери другой источник.") from exc
        if "video unavailable" in low or "private video" in low or "this video is unavailable" in low:
            raise RuntimeError("Видео недоступно на YouTube.") from exc
        raise RuntimeError(f"YouTube: {message[:240]}") from exc
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def download_youtube_audio(cand: dict, dest: Path) -> None:
    video_id = str(cand.get("id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        video_id = youtube_video_id(str(cand.get("page_url") or cand.get("url") or ""))
    if not video_id:
        raise RuntimeError("YouTube: нет идентификатора видео")
    errors: list[str] = []
    try:
        payload = download_youtube_via_zvukogram(video_id)
    except Exception as exc:
        errors.append(f"Звукограм: {str(exc)[:200]}")
        payload = None
    if payload:
        extension = audio_extension(payload)
        if extension == ".mp3":
            dest.write_bytes(payload)
            return
        ffmpeg = FFMPEG or shutil.which("ffmpeg")
        if not ffmpeg:
            errors.append(f"Звукограм: получен {extension}, а FFmpeg не найден")
        else:
            temp_dir = dest.parent / f".zvuk-{video_id}-{os.getpid()}-{int(time.time() * 1000)}"
            temp_dir.mkdir(parents=True, exist_ok=True)
            try:
                source_file = temp_dir / f"source{extension}"
                source_file.write_bytes(payload)
                out_file = temp_dir / "audio.mp3"
                result = subprocess.run(
                    [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(source_file),
                     "-vn", "-map_metadata", "-1", "-codec:a", "libmp3lame", "-b:a", "192k", str(out_file)],
                    capture_output=True, text=True, timeout=180,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if result.returncode == 0 and out_file.exists() and 0 < out_file.stat().st_size <= MAX_AUDIO_BYTES:
                    os.replace(out_file, dest)
                    return
                errors.append("Звукограм: не удалось сконвертировать аудио в MP3 через FFmpeg")
            except Exception as exc:
                errors.append(f"Звукограм: FFmpeg — {str(exc)[:160]}")
            finally:
                shutil.rmtree(temp_dir, ignore_errors=True)
    try:
        download_youtube_audio_ytdlp(video_id, dest)
        return
    except Exception as exc:
        errors.append(f"yt-dlp: {str(exc)[:200]}")
    raise RuntimeError("Не удалось скачать аудио с YouTube: " + " | ".join(errors))


def post_json_request(url: str, payload: dict, referer: str, origin: str, timeout: int = 30) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={
            "User-Agent": DEFAULT_UA,
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "Origin": origin,
            "Referer": referer,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read(4_000_000)
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read(400_000).decode("utf-8", errors="replace")
        except Exception:
            detail = ""
        message = f"HTTP {exc.code}"
        try:
            parsed_detail = json.loads(detail)
        except ValueError:
            parsed_detail = None
        if isinstance(parsed_detail, dict):
            extra = str(parsed_detail.get("message") or parsed_detail.get("error") or "").strip()
            if extra:
                message += f": {extra[:160]}"
        raise RuntimeError(message) from exc
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise RuntimeError("сервер вернул не JSON") from exc
    if not isinstance(data, dict):
        raise RuntimeError("сервер вернул неожиданный ответ")
    return data


def resolve_forhub_download(track_url: str) -> str:
    opener = make_http_opener()
    page_request = urllib.request.Request(FORHUB_PAGE, headers={
        "User-Agent": DEFAULT_UA,
        "Accept": HTML_ACCEPT,
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    })
    with opener.open(page_request, timeout=15) as response:
        response.read(2_000_000)
    csrf_request = urllib.request.Request("https://www.forhub.io/csrf-token-endpoint.php", headers={
        "User-Agent": DEFAULT_UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": FORHUB_PAGE,
    })
    with opener.open(csrf_request, timeout=15) as response:
        token_payload = json.loads(response.read(100_000).decode("utf-8", errors="replace"))
    csrf_token = str((token_payload or {}).get("csrf_token") or "")
    if not csrf_token:
        raise RuntimeError("ForHub не выдал CSRF-токен")
    request = urllib.request.Request(
        "https://www.forhub.io/download.php",
        data=urlencode({"csrf_token": csrf_token, "formurl": track_url}).encode("utf-8"),
        headers={
            "User-Agent": DEFAULT_UA,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Origin": "https://www.forhub.io",
            "Referer": FORHUB_PAGE,
        },
    )
    try:
        with opener.open(request, timeout=20) as response:
            content_type = str(response.headers.get("Content-Type") or "")
            raw = response.read(4_000_000)
    except urllib.error.HTTPError as exc:
        try:
            error_text = exc.read(300_000).decode("utf-8", errors="replace").casefold()
        except Exception:
            error_text = ""
        if exc.code == 403 and ("turnstile" in error_text or "verify your download" in error_text or "проверк" in error_text):
            raise RuntimeError("ForHub требует проверку Cloudflare Turnstile") from exc
        raise RuntimeError(f"ForHub: HTTP {exc.code}") from exc
    if content_type.casefold().startswith("audio/"):
        raise RuntimeError("ForHub вернул аудио напрямую без ссылки")
    text = raw.decode("utf-8", errors="replace")
    direct = ""
    if "json" in content_type.casefold() or text.lstrip().startswith("{"):
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            for key in ("download_url", "downloadUrl", "url", "link", "file"):
                value = str(payload.get(key) or "").strip()
                if value.startswith("https://"):
                    direct = value
                    break
    if not direct:
        for match in re.finditer(r'href=["\'](https://[^"\']+)["\']', text):
            href = html.unescape(match.group(1))
            low = href.casefold()
            if any(marker in low for marker in ("download", ".mp3", ".m4a", ".wav", ".ogg", "forhub.io/cdn", "forhub.io/dl")):
                direct = href
                break
    parsed = urlparse(direct)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (host == "forhub.io" or host.endswith(".forhub.io")) or parsed.path in ("", "/"):
        raise RuntimeError("ForHub не выдал прямую ссылку на аудио")
    return direct


def resolve_musicfetcher_download(track_url: str) -> str:
    payload = post_json_request(
        "https://musicfetcher.com/api/prepare", {"url": track_url},
        "https://musicfetcher.com/en", "https://musicfetcher.com", timeout=40,
    )
    if not payload.get("success"):
        raise RuntimeError(str(payload.get("message") or payload.get("error") or "MusicFetcher не смог обработать трек"))
    path = str(payload.get("download_url") or "").strip()
    if not path and payload.get("token"):
        path = f"/api/download?token={payload['token']}"
    if not path:
        raise RuntimeError("MusicFetcher не выдал ссылку на MP3")
    url = urljoin("https://musicfetcher.com/en", path)
    parsed = urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != "musicfetcher.com":
        raise RuntimeError("MusicFetcher вернул недопустимую ссылку")
    return url


def resolve_soundloadmate_download(track_url: str) -> str:
    payload = post_json_request(
        "https://soundloadmate.org/api/resolve/", {"url": track_url},
        "https://soundloadmate.org/ru/", "https://soundloadmate.org", timeout=40,
    )
    path = str(payload.get("downloadUrl") or "").strip()
    if not path:
        raise RuntimeError(str(payload.get("code") or "SoundLoadMate не выдал ссылку на аудио"))
    url = urljoin("https://soundloadmate.org/ru/", path)
    parsed = urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != "soundloadmate.org":
        raise RuntimeError("SoundLoadMate вернул недопустимую ссылку")
    return url


def soundcloud_audio_headers(url: str) -> dict:
    host = (urlparse(url).hostname or "").lower()
    if host == "musicfetcher.com" or host.endswith(".musicfetcher.com"):
        return {"Accept": "*/*", "Referer": "https://musicfetcher.com/en"}
    if host == "soundloadmate.org" or host.endswith(".soundloadmate.org"):
        return {"Accept": "*/*", "Referer": "https://soundloadmate.org/ru/"}
    if host == "forhub.io" or host.endswith(".forhub.io"):
        return {"Accept": "*/*", "Referer": FORHUB_PAGE}
    return {"Accept": "*/*"}


def resolve_soundcloud_download(cand: dict) -> tuple[str, dict]:
    global _forhub_cooldown_until
    track_url = str(cand.get("page_url") or cand.get("url") or "").strip()
    if not is_soundcloud_url(track_url):
        raise RuntimeError("SoundCloud: нет ссылки на страницу трека")
    errors: list[str] = []
    if time.time() >= _forhub_cooldown_until:
        try:
            url = resolve_forhub_download(track_url)
            return url, soundcloud_audio_headers(url)
        except Exception as exc:
            message = friendly_source_error(exc)
            errors.append(f"ForHub: {message}")
            low = message.casefold()
            _forhub_cooldown_until = time.time() + (1800 if ("turnstile" in low or "проверк" in low) else 300)
    else:
        errors.append("ForHub: проверка Cloudflare Turnstile (повторю позже)")
    for label, resolver in (
        ("MusicFetcher", resolve_musicfetcher_download),
        ("SoundLoadMate", resolve_soundloadmate_download),
    ):
        try:
            url = resolver(track_url)
            return url, soundcloud_audio_headers(url)
        except Exception as exc:
            errors.append(f"{label}: {friendly_source_error(exc)}")
    raise RuntimeError("SoundCloud: не удалось получить аудио. " + "; ".join(errors))


def search_internet_archive(title: str, artist: str) -> list[dict]:
    def lucene(value: str) -> str:
        return value.replace("\\", " ").replace('"', " ").strip()

    query = f'title:"{lucene(title)}"'
    if artist:
        query += f' AND creator:"{lucene(artist)}"'
    query += " AND mediatype:audio"
    params = urlencode({"q": query, "fl[]": ["identifier", "title", "creator"], "rows": 25, "page": 1, "output": "json"}, doseq=True)
    payload = json.loads(fetch(f"https://archive.org/advancedsearch.php?{params}", 4_000_000, timeout=12, retries=1))
    docs = payload.get("response", {}).get("docs", [])
    candidates = []
    for doc in docs:
        identifier = str(doc.get("identifier", ""))
        if not re.fullmatch(r"[A-Za-z0-9._-]+", identifier):
            continue
        try:
            meta = json.loads(fetch(f"https://archive.org/metadata/{identifier}", 4_000_000, timeout=8, retries=1))
        except Exception:
            continue
        info = meta.get("metadata", {})
        license_text = " ".join(str(info.get(key, "")) for key in ("licenseurl", "license", "rights")).casefold()
        if not any(marker in license_text for marker in ("publicdomain", "public domain", "creativecommons.org/licenses", "creativecommons", "cc-by", "cc0")):
            continue
        files = meta.get("files", [])
        audio_file = next((item for item in files if not item.get("private") and str(item.get("name", "")).casefold().endswith((".mp3", ".m4a", ".ogg", ".flac", ".wav"))), None)
        if not audio_file:
            continue
        filename = str(audio_file["name"])
        encoded_filename = "/".join(quote(part, safe="") for part in filename.split("/"))
        license_value = str(info.get("licenseurl") or info.get("license") or info.get("rights") or "Public Domain / Creative Commons")
        candidates.append({
            "id": identifier, "title": str(info.get("title") or doc.get("title") or title),
            "artist": str(info.get("creator") or doc.get("creator") or artist),
            "album": str(info.get("album", "")), "license": license_value,
            "file_name": filename, "url": f"https://archive.org/download/{identifier}/{encoded_filename}",
            "cover_url": f"https://archive.org/services/img/{identifier}", "source": "internet_archive",
            "source_label": SOURCE_LABELS["internet_archive"],
            "details": f"{license_value} · {Path(filename).suffix.lower() or 'audio'}",
        })
    return candidates


def resolve_spotidown_download(cand: dict) -> str:
    last_error = ""
    tid = str(cand.get("id") or "")
    targets: list[tuple[str, str]] = []
    if re.fullmatch(r"[A-Za-z0-9]{22}", tid):
        targets.append((f"https://open.spotify.com/track/{tid}", tid))
    if cand.get("query"):
        targets.append((str(cand["query"]), tid))
    for query, wanted_tid in targets:
        opener = make_http_opener()
        try:
            payload = spotidown_action(opener, query)
        except Exception as exc:
            last_error = str(exc)
            continue
        items = spotidown_parse_forms(str(payload.get("data") or ""))
        ordered = [pair for pair in items if str(pair[1].get("tid") or "") == wanted_tid]
        ordered += [pair for pair in items if str(pair[1].get("tid") or "") != wanted_tid]
        for inputs, _info in ordered[:4]:
            try:
                link = extract_spotidown_mp3_link(spotidown_track(opener, inputs))
            except Exception as exc:
                last_error = str(exc)
                continue
            if link:
                return link
    stored = cand.get("form")
    if isinstance(stored, dict):
        try:
            link = extract_spotidown_mp3_link(spotidown_track(make_http_opener(), stored))
            if link:
                return link
        except Exception as exc:
            last_error = str(exc)
    raise RuntimeError(last_error or "SpotiDown не выдал ссылку на MP3")


def resolve_sefon_download(cand: dict) -> str:
    page_url = str(cand.get("page_url") or cand.get("url") or "")
    if not page_url.startswith("https://sefon.pro/mp3/"):
        raise RuntimeError("SeFon: нет ссылки на страницу трека")
    page = fetch(
        page_url, 2_500_000, timeout=20, referer="https://sefon.pro/",
        headers={"Accept": HTML_ACCEPT}, retries=2,
    ).decode("utf-8", errors="replace")
    tags = re.findall(r"<a[^>]*url_protected[^>]*>", page)
    ordered = [tag for tag in tags if "download" in tag.casefold()] + [tag for tag in tags if "download" not in tag.casefold()]
    for tag in ordered:
        key_match = re.search(r'data-key=["\']([^"\']+)', tag)
        url_match = re.search(r'data-url=["\']([^"\']+)["\']', tag) or re.search(r'href=["\'](#[^"\']+)["\']', tag)
        if not key_match or not url_match:
            continue
        try:
            decoded = decode_sefon_protected_url(html.unescape(url_match.group(1)), key_match.group(1))
        except Exception:
            continue
        if decoded.startswith("/"):
            decoded = "https://sefon.pro" + decoded
        parsed = urlparse(decoded)
        if parsed.scheme == "https" and (parsed.hostname == "sefon.pro" or (parsed.hostname or "").endswith(".sefon.pro")):
            return decoded
    raise RuntimeError("SeFon: не удалось получить ссылку на скачивание")


def resolve_candidate_audio(cand: dict) -> tuple[str, dict]:
    source = cand.get("source")
    if source == "spotidown":
        return resolve_spotidown_download(cand), {"Accept": "*/*", "Referer": "https://spotidown.app/ru"}
    if source == "soundcloud":
        return resolve_soundcloud_download(cand)
    if source == "youtube":
        return resolve_youtube_download(cand)
    if source == "mp3party":
        url = cand.get("url") or f"https://dl2.mp3party.net/download/{cand.get('id', '')}"
        return str(url), {"Accept": "*/*", "Referer": "https://mp3party.net/"}
    if source == "sefon":
        return resolve_sefon_download(cand), {"Accept": "*/*", "Referer": str(cand.get("page_url") or "https://sefon.pro/")}
    if source == "internet_archive":
        return str(cand.get("url") or ""), {"Accept": "*/*", "Referer": "https://archive.org/"}
    return str(cand.get("url") or ""), {"Accept": "*/*"}


def validate_download_url(cand: dict, url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme != "https":
        return False
    host = parsed.hostname or ""
    source = cand.get("source")
    if source == "internet_archive":
        return host == "archive.org" and parsed.path.startswith(f"/download/{cand.get('id')}/")
    if source == "spotidown":
        return host == "rapid.spotidown.app"
    if source == "soundcloud":
        if host == "musicfetcher.com":
            return parsed.path == "/api/download"
        if host == "soundloadmate.org":
            return parsed.path in ("/api/download", "/api/download/")
        return (host == "forhub.io" or host.endswith(".forhub.io")) and parsed.path not in ("", "/")
    if source == "youtube":
        return host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be") and bool(youtube_video_id(url))
    if source == "mp3party":
        return host in ("dl1.mp3party.net", "dl2.mp3party.net") and parsed.path.startswith("/download/")
    if source == "sefon":
        return (host == "sefon.pro" and parsed.path.startswith("/api/mp3_download/")) or (
            host.endswith(".sefon.pro") and parsed.path.startswith(("/download/", "/prev/"))
        )
    return host == "raw.githubusercontent.com" and "/tracks/" in parsed.path


def friendly_source_error(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    message = str(getattr(exc, "reason", exc)) if isinstance(exc, urllib.error.URLError) else str(exc)
    low = message.casefold()
    if "handshake" in low or "timed out" in low or "timeout" in low:
        return "таймаут соединения / TLS"
    if "getaddrinfo" in low or "name or service not known" in low:
        return "нет соединения с сайтом (DNS)"
    return message[:160] or exc.__class__.__name__


SOURCE_SEARCHERS = {
    "spotidown": search_spotidown,
    "soundcloud": search_soundcloud,
    "youtube": search_youtube,
    "mp3party": search_mp3party,
    "sefon": search_sefon,
    "internet_archive": search_internet_archive,
}


def parse_source_choice(choice: str) -> list[str]:
    choice = str(choice or "")
    if choice.startswith("Internet Archive"):
        return ["internet_archive"]
    if "+" in choice:
        sources: list[str] = []
        for part in choice.split("+"):
            part_key = part.strip().casefold()
            if not part_key:
                continue
            for source, label in SOURCE_LABELS.items():
                if part_key in (label.casefold(), source) and source not in sources:
                    sources.append(source)
        if sources:
            return sources
    key = choice.strip().casefold()
    for source, label in SOURCE_LABELS.items():
        if key in (label.casefold(), source):
            return [source]
    return list(DEFAULT_OTHER_SOURCES)


def cover_font(size: int, bold: bool = True):
    """Serif face for the cover badge wordmark, falling back across common systems."""
    if Image is None:
        return None
    try:
        from PIL import ImageFont
    except ImportError:
        return None
    bold_names = ("georgiab.ttf", "georgia.ttf", "DejaVuSerif-Bold.ttf", "LiberationSerif-Bold.ttf", "segoeuib.ttf", "arialbd.ttf")
    regular_names = ("georgia.ttf", "DejaVuSerif.ttf", "LiberationSerif-Regular.ttf", "segoeui.ttf", "arial.ttf")
    directories = (
        Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts",
        Path("/usr/share/fonts/truetype/dejavu"),
        Path("/usr/share/fonts/truetype/liberation"),
        Path("/usr/share/fonts/truetype/msttcorefonts"),
    )
    for name in (bold_names if bold else regular_names):
        for directory in directories:
            path = directory / name
            if not path.exists():
                continue
            try:
                return ImageFont.truetype(str(path), size)
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=size)
    except Exception:
        return None


COVER_TAPE_OUTLINE = [(20, 48), (82, 38), (97, 44), (87, 51), (99, 58), (86, 65), (94, 72), (20, 80)]


def _tape_polygon(center_x: float, center_y: float, width: float, angle_degrees: float = 0.0):
    """Torn tape polygon in source coordinates, scaled, centered and rotated."""
    height = width * 42 / 79.0
    scale_x, scale_y = width / 79.0, height / 42.0
    angle = math.radians(angle_degrees)
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    points = []
    for px, py in COVER_TAPE_OUTLINE:
        x = (px - 20) * scale_x - width / 2
        y = (py - 38) * scale_y - height / 2
        points.append((center_x + x * cos_a - y * sin_a, center_y + x * sin_a + y * cos_a))
    return points


COVER_MARK_STYLES = ("torn_corner", "emboss")
_cover_mark_lock = threading.Lock()
_cover_mark_index = 0


def next_cover_mark_style() -> str:
    """Alternate cover treatments: 1st cover «torn corner», 2nd «emboss», …"""
    global _cover_mark_index
    with _cover_mark_lock:
        style = COVER_MARK_STYLES[_cover_mark_index % len(COVER_MARK_STYLES)]
        _cover_mark_index += 1
    return style


def _cover_emblem_layer(size: int, frame_color, letter_color, tape_color):
    """Bookplate emblem (frame, serif «Н», torn tape) on a transparent square."""
    side = max(8, int(round(size)))
    canvas = max(48, side * 4)
    image = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    frame_margin = canvas * 0.16
    draw.rounded_rectangle(
        (frame_margin, frame_margin, canvas - frame_margin, canvas - frame_margin),
        radius=int(canvas * 0.05), outline=frame_color, width=max(1, int(round(canvas * 0.022))),
    )
    font = cover_font(int(round(canvas * 0.56))) or brand_font(int(round(canvas * 0.56)))
    if font is not None:
        draw.text((canvas * 0.5, canvas * 0.455), "Н", font=font, fill=letter_color, anchor="mm")
    draw.polygon(_tape_polygon(canvas * 0.5, canvas * 0.60, canvas * 0.80, -6), fill=tape_color)
    return image.resize((side, side), Image.Resampling.LANCZOS)


def _draw_cover_torn_corner(layer, length: int, unit: float, rng) -> None:
    """Torn-off lower-right corner revealing a dark backing with the emblem."""
    tear = 0.42 * unit
    start = (length - tear, float(length))
    end = (float(length), length - tear)
    dx, dy = end[0] - start[0], end[1] - start[1]
    distance = math.hypot(dx, dy)
    normal_x, normal_y = dy / distance, -dx / distance
    edge = [start]
    for index in range(1, 9):
        step = index / 9.0
        jitter = rng.uniform(-0.020, 0.016) * unit
        edge.append((start[0] + dx * step + normal_x * jitter, start[1] + dy * step + normal_y * jitter))
    edge.append(end)
    polygon = edge + [(float(length), float(length))]
    shadow = Image.new("RGBA", (length, length), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).polygon(
        [(x + 0.004 * unit, y + 0.006 * unit) for x, y in polygon], fill=(0, 0, 0, 150),
    )
    layer.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(max(1.5, unit * 0.009))))
    draw = ImageDraw.Draw(layer)
    draw.polygon(polygon, fill="#1a1512")
    draw.polygon(
        [(length - tear * 0.55, float(length)), (float(length), length - tear * 0.55), (float(length), float(length))],
        fill="#221b16",
    )
    draw.line(edge, fill="#efe5d3", width=max(2, int(round(unit * 0.008))), joint="curve")
    emblem_size = max(8, int(round(0.155 * unit)))
    emblem = _cover_emblem_layer(emblem_size, "#7a6752", UI_TEXT, UI_ACCENT)
    center_x = length - 0.108 * unit
    center_y = length - 0.108 * unit
    layer.alpha_composite(
        emblem,
        (int(round(center_x - emblem.width / 2)), int(round(center_y - emblem.height / 2))),
    )


def _draw_cover_emboss(layer, length: int, unit: float) -> None:
    """Blind-embossed bookplate emblem pressed into the artwork."""
    side = max(8, int(round(0.24 * unit)))
    margin = int(round(0.045 * unit))
    mask = _cover_emblem_layer(side, "#ffffff", "#ffffff", "#ffffff").getchannel("A")
    full = Image.new("L", (length, length), 0)
    full.paste(mask, (length - margin - side, length - margin - side))
    offset = max(1, int(round(0.0038 * unit)))
    blur = max(1.0, unit * 0.0018)
    dark = ImageChops.offset(full, offset, offset).filter(ImageFilter.GaussianBlur(blur))
    light = ImageChops.offset(full, -offset, -offset).filter(ImageFilter.GaussianBlur(blur))
    fill_layer = Image.new("RGBA", (length, length), (255, 246, 230, 0))
    fill_layer.putalpha(full.point(lambda value: int(value * 0.03)))
    layer.alpha_composite(fill_layer)
    dark_layer = Image.new("RGBA", (length, length), (8, 5, 3, 0))
    dark_layer.putalpha(dark.point(lambda value: int(value * 0.78)))
    layer.alpha_composite(dark_layer)
    light_layer = Image.new("RGBA", (length, length), (255, 246, 230, 0))
    light_layer.putalpha(light.point(lambda value: int(value * 0.58)))
    layer.alpha_composite(light_layer)


def _apply_cover_mark(cover, style: str) -> None:
    """Draw the chosen cover mark inside a supersampled corner layer."""
    width, height = cover.size
    unit = float(min(width, height))
    box = min(width, height, int(math.ceil(0.50 * unit)))
    if box < 8:
        return
    supersample = 3 if width <= 700 else 2 if width <= 1400 else 1
    length = box * supersample
    layer = Image.new("RGBA", (length, length), (0, 0, 0, 0))
    if style == "emboss":
        _draw_cover_emboss(layer, length, unit * supersample)
    else:
        _draw_cover_torn_corner(layer, length, unit * supersample, random.Random(7))
    if supersample > 1:
        layer = layer.resize((box, box), Image.Resampling.LANCZOS)
    cover.alpha_composite(layer, (width - box, height - box))


def make_branded_cover(cover_data: bytes, logo_path: Path | None = None) -> bytes:
    """Add a brand mark to the lower-right corner of a cover.

    Styles alternate in order: the 1st cover gets a torn-off corner revealing
    the bookplate emblem on dark backing (V4), the 2nd gets the emblem
    blind-embossed into the artwork itself (V8), then back again, and so on.
    ``logo_path`` is accepted for backward compatibility with older callers;
    the purple logo file is no longer drawn into covers.
    """
    if Image is None or BytesIO is None:
        raise RuntimeError("Для обложек установи Pillow: py -3 -m pip install Pillow")
    with Image.open(BytesIO(cover_data)) as raw:
        cover = raw.convert("RGBA")
    _apply_cover_mark(cover, next_cover_mark_style())
    output = BytesIO()
    cover.convert("RGB").save(output, format="JPEG", quality=92, optimize=True)
    return output.getvalue()


COVER_HOST_SUFFIXES = (
    "genius.com", "scdn.co", "spotifycdn.com", "yandex.net",
    "archive.org", "mp3party.net", "mzstatic.com", "dzcdn.net",
    "sndcdn.com", "ytimg.com",
)
COVER_REMIX_MARKERS = (
    "remix", "live", "acapella", "instrumental", "mixed", "version",
    "translation", "romanized", "sped up", "slowed",
)
_cover_lookup_cache: dict[tuple[str, str], str] = {}


def allowed_cover_url(url: str) -> bool:
    if not url:
        return False
    if url.startswith("//"):
        url = "https:" + url
    parsed = urlparse(url)
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower()
    return any(host == suffix or host.endswith("." + suffix) for suffix in COVER_HOST_SUFFIXES)


def cover_base_title(value: str) -> str:
    stripped = re.sub(r"\s*[\(\[][^)\]]*[\)\]]", " ", value or "")
    return search_norm(stripped) or search_norm(value or "")


def cover_match_score(query_title: str, query_artist: str, candidate_title: str, candidate_artist: str) -> tuple[float, float, float]:
    title_norm, query_norm = search_norm(candidate_title), search_norm(query_title)
    title_base, query_base = cover_base_title(candidate_title), cover_base_title(query_title)
    if title_norm and title_norm == query_norm:
        title_score = 1.0
    elif title_base and title_base == query_base:
        title_score = 0.93
    elif query_base and title_base and (query_base in title_base or title_base in query_base):
        title_score = 0.82
    else:
        title_score = difflib.SequenceMatcher(None, query_base or query_norm, title_base or title_norm).ratio() * 0.9
    candidate_low, query_low = candidate_title.casefold(), query_title.casefold()
    if any(marker in candidate_low and marker not in query_low for marker in COVER_REMIX_MARKERS):
        title_score *= 0.72
    artist_norm, candidate_artist_norm = norm(query_artist), norm(candidate_artist)
    if not artist_norm:
        artist_score = 1.0
    elif not candidate_artist_norm:
        artist_score = 0.0
    else:
        ratio = difflib.SequenceMatcher(None, artist_norm, candidate_artist_norm).ratio()
        query_tokens = {token for token in artist_norm.split() if len(token) > 1}
        candidate_tokens = {token for token in candidate_artist_norm.split() if len(token) > 1}
        overlap = len(query_tokens & candidate_tokens) / max(1, len(query_tokens)) if query_tokens else ratio
        artist_score = max(ratio * 0.8, overlap)
    return title_score * 0.65 + artist_score * 0.35, title_score, artist_score


def cover_match_accepted(title_score: float, artist_score: float) -> bool:
    return (title_score >= 0.68 and artist_score >= 0.4) or (title_score >= 0.9 and artist_score >= 0.25)


def genius_cover_url(title: str, artist: str) -> str:
    query = f"{title or ''} {artist or ''}".strip()
    if not query:
        return ""
    cache_key = (search_norm(str(title or "")), norm(str(artist or "")))
    if cache_key in _cover_lookup_cache:
        return _cover_lookup_cache[cache_key]
    url = "https://genius.com/api/search/song?" + urlencode({"q": query, "per_page": 10})
    raw = fetch(
        url, 2_000_000, timeout=10, retries=1,
        headers={"Accept": "application/json, text/plain, */*", "Referer": "https://genius.com/"},
    )
    payload = json.loads(raw.decode("utf-8", errors="replace"))
    response = payload.get("response") or {}
    hits: list[dict] = []
    for section in response.get("sections") or []:
        if section.get("type") in ("song", "top_hit"):
            hits.extend(section.get("hits") or [])
    if not hits:
        hits = response.get("hits") or []
    best_url, best_score, seen_ids = "", 0.0, set()
    for hit in hits:
        result = hit.get("result") or {}
        song_id = result.get("id")
        if song_id in seen_ids:
            continue
        seen_ids.add(song_id)
        candidate_title = str(result.get("title") or "")
        candidate_artist = str(result.get("artist_names") or (result.get("primary_artist") or {}).get("name") or "")
        if not candidate_title or not candidate_artist:
            continue
        low_artist, low_title = norm(candidate_artist), candidate_title.casefold()
        if low_artist.startswith("genius ") or "(english translation)" in low_title or "(romanized)" in low_title:
            continue
        score, title_score, artist_score = cover_match_score(title, artist, candidate_title, candidate_artist)
        if not cover_match_accepted(title_score, artist_score):
            continue
        image = str(result.get("header_image_url") or result.get("song_art_image_url") or "").strip()
        if image.startswith("//"):
            image = "https:" + image
        if not image.startswith("https://") or score <= best_score:
            continue
        best_url, best_score = image, score
    _cover_lookup_cache[cache_key] = best_url
    return best_url


def spotify_oembed_cover(source_uri: str = "", track_id: str = "") -> str:
    match = re.search(r"spotify:track:([A-Za-z0-9]+)", source_uri or "")
    tid = match.group(1) if match else track_id if re.fullmatch(r"[A-Za-z0-9]{22}", track_id or "") else ""
    if not tid:
        return ""
    try:
        payload = json.loads(fetch(
            "https://open.spotify.com/oembed?" + urlencode({"url": f"https://open.spotify.com/track/{tid}"}),
            1_000_000, timeout=8, retries=2, headers={"Accept": "application/json"},
        ))
        image = str(payload.get("thumbnail_url") or "")
        return image if image.startswith("https://") else ""
    except Exception:
        return ""


def itunes_cover_url(title: str, artist: str) -> str:
    if not title:
        return ""
    url = "https://itunes.apple.com/search?" + urlencode({"term": f"{artist} {title}".strip(), "entity": "song", "limit": 6})
    payload = json.loads(fetch(url, 2_000_000, timeout=8, retries=2, headers={"Accept": "application/json"}))
    candidates = []
    for item in payload.get("results") or []:
        image = str(item.get("artworkUrl100") or item.get("artworkUrl60") or "")
        image = re.sub(r"/\d+x\d+bb\.", "/600x600bb.", image)
        if image:
            candidates.append((str(item.get("trackName") or ""), str(item.get("artistName") or ""), image))
    return best_external_cover(title, artist, candidates)


def deezer_cover_url(title: str, artist: str) -> str:
    if not title:
        return ""
    url = "https://api.deezer.com/search?" + urlencode({"q": f"{artist} {title}".strip(), "limit": 6})
    payload = json.loads(fetch(url, 2_000_000, timeout=8, retries=2, headers={"Accept": "application/json"}))
    candidates = []
    for item in payload.get("data") or []:
        album = item.get("album") or {}
        image = str(album.get("cover_xl") or album.get("cover_big") or "")
        if image:
            candidates.append((str(item.get("title") or ""), str((item.get("artist") or {}).get("name") or ""), image))
    return best_external_cover(title, artist, candidates)


def yandex_cover_url(title: str, artist: str) -> str:
    if not title:
        return ""
    params = urlencode({"text": f"{title} {artist}".strip(), "type": "track", "page": 0, "nocorrect": "true"})
    payload = None
    for base in YANDEX_SEARCH_URLS:
        try:
            payload = json.loads(fetch(f"{base}?{params}", 2_000_000, timeout=8, retries=1, headers={"Accept": "application/json"}))
            break
        except Exception:
            continue
    if not isinstance(payload, dict):
        return ""
    tracks = payload.get("result", {}).get("tracks") or {}
    candidates = []
    for item in (tracks.get("results") or tracks.get("items") or [])[:10]:
        albums = item.get("albums") or []
        image = normalize_cover_uri(albums[0].get("coverUri") or albums[0].get("cover_uri")) if albums else ""
        if not image:
            continue
        item_artist = ", ".join(a.get("name", "") for a in item.get("artists", []) if isinstance(a, dict))
        candidates.append((str(item.get("title") or ""), item_artist, image))
    return best_external_cover(title, artist, candidates)


def best_external_cover(title: str, artist: str, candidates: list[tuple[str, str, str]]) -> str:
    best_url, best_score = "", 0.0
    for candidate_title, candidate_artist, image in candidates:
        if not candidate_title or not image:
            continue
        score, title_score, artist_score = cover_match_score(title, artist, candidate_title, candidate_artist)
        if not cover_match_accepted(title_score, artist_score):
            continue
        if score > best_score:
            best_url, best_score = image, score
    return best_url


def track_cover_bytes(source: "SourceTrack", track: dict) -> bytes | None:
    errors: list[str] = []
    tried: set[str] = set()

    def add_url(items: list[tuple[str, str]], label: str, url: str) -> None:
        url = (url or "").strip()
        if url.startswith("//"):
            url = "https:" + url
        if url:
            items.append((label, url))

    title = str(track.get("title") or source.title or "")
    artist = str(track.get("artist") or source.artist or "")
    known: list[tuple[str, str]] = []
    try:
        add_url(known, "Genius", genius_cover_url(title, artist))
    except Exception as exc:
        errors.append(f"Genius: {friendly_source_error(exc)}")
    source_cover = str(track.get("cover_url") or "")
    add_url(known, "источник", source_cover)
    if "ytimg.com" in source_cover and source_cover.lower().endswith(".jpg"):
        fallback_cover = re.sub(r"/[^/]+\.jpg$", "/mqdefault.jpg", source_cover)
        if fallback_cover != source_cover:
            add_url(known, "источник", fallback_cover)
    spotify_uri = str(track.get("spotify_uri") or source.uri or "")
    add_url(known, "Spotify", spotify_oembed_cover(spotify_uri, str(track.get("id") or "")))
    if not any(url for _, url in known):
        errors.append("обложка не найдена ни в Genius, ни у источника")

    def download_cover(url: str, label: str) -> bytes | None:
        if not allowed_cover_url(url):
            errors.append(f"{label}: недопустимый адрес обложки")
            return None
        parsed = urlparse(url)
        try:
            raw = fetch(
                url, 15_000_000, timeout=15, retries=2,
                headers={"Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8", "Referer": f"{parsed.scheme}://{parsed.netloc}/"},
            )
            return make_branded_cover(raw)
        except Exception as exc:
            errors.append(f"{label}: {friendly_source_error(exc)}")
            return None

    for label, url in known:
        if url in tried:
            continue
        tried.add(url)
        branded = download_cover(url, label)
        if branded:
            return branded
    for label, finder in (("iTunes", itunes_cover_url), ("Deezer", deezer_cover_url), ("Яндекс Музыка", yandex_cover_url)):
        try:
            url = finder(title, artist)
        except Exception as exc:
            errors.append(f"{label}: {friendly_source_error(exc)}")
            continue
        if not url or url in tried:
            continue
        tried.add(url)
        branded = download_cover(url, label)
        if branded:
            return branded
    if errors:
        raise RuntimeError("; ".join(errors[:3]))
    return None


def tag_audio_file(path: Path, track: dict, cover_data: bytes | None = None) -> bool:
    """Normalize standard audio tags and store the project watermark when supported."""
    title = f"{track.get('title', '')} — {WATERMARK}".strip(" —")
    artist = str(track.get("artist", "")).strip()
    album = str(track.get("album", "")).strip() or "Локальные замены"
    spotify_match = re.search(r"spotify:track:([A-Za-z0-9]+)", str(track.get("spotify_uri", "")))
    spotify_url = f"https://open.spotify.com/track/{spotify_match.group(1)}" if spotify_match else ""
    if path.suffix.casefold() == ".mp3":
        try:
            data = path.read_bytes()
            if data.startswith(b"ID3") and len(data) >= 10:
                tag_size = sum((data[i] & 0x7F) << (7 * (9 - i)) for i in range(6, 10))
                offset = 10 + tag_size
                if data[5] & 0x10 and data[3] == 4:
                    offset += 10
                data = data[min(offset, len(data)):]
            if len(data) >= 128 and data[-128:-125] == b"TAG":
                data = data[:-128]

            def utf16_frame(frame_id: str, value: str) -> bytes:
                body = b"\x01\xff\xfe" + value.encode("utf-16-le")
                return frame_id.encode("ascii") + len(body).to_bytes(4, "big") + b"\x00\x00" + body

            comment_text = WATERMARK + (f" | {spotify_url}" if spotify_url else "")
            comment_body = b"\x01eng\x00\x00\xff\xfe" + comment_text.encode("utf-16-le")
            comment = b"COMM" + len(comment_body).to_bytes(4, "big") + b"\x00\x00" + comment_body
            frames = b"".join((
                utf16_frame("TIT2", title),
                utf16_frame("TPE1", artist),
                utf16_frame("TPE2", artist),
                utf16_frame("TALB", album),
                utf16_frame("TXXX", f"Watermark\x00{WATERMARK}"),
                comment,
            ))
            if spotify_url:
                url_body = b"\x00Spotify\x00" + spotify_url.encode("latin-1")
                frames += b"WXXX" + len(url_body).to_bytes(4, "big") + b"\x00\x00" + url_body
            if cover_data:
                apic_body = b"\x00image/jpeg\x00\x03\x00" + cover_data
                frames += b"APIC" + len(apic_body).to_bytes(4, "big") + b"\x00\x00" + apic_body

            def syncsafe(value: int) -> bytes:
                return bytes(((value >> 21) & 0x7F, (value >> 14) & 0x7F, (value >> 7) & 0x7F, value & 0x7F))

            tagged = b"ID3\x03\x00\x00" + syncsafe(len(frames)) + frames + data
            temp = path.with_name(path.name + ".tagtmp")
            temp.write_bytes(tagged)
            os.replace(temp, path)
            return True
        except Exception:
            return False
    try:
        if MutagenFile is not None:
            audio = MutagenFile(path, easy=True)
            if audio is None:
                return False
            if audio.tags is None:
                audio.add_tags()
            audio["title"] = [title]
            audio["artist"] = [artist]
            audio["album"] = [album]
            audio["comment"] = [WATERMARK + (f" | {spotify_url}" if spotify_url else "")]
            if cover_data and APIC is not None and path.suffix.casefold() == ".mp3":
                audio.tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover_data))
            audio.save()
            return True
        ffmpeg = FFMPEG or shutil.which("ffmpeg")
        if not ffmpeg:
            return False
        temp = path.with_name(path.stem + ".tagtmp" + path.suffix)
        result = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(path),
             "-map_metadata", "-1", "-metadata", f"title={title}", "-metadata", f"artist={artist}",
             "-metadata", f"album={album}", "-metadata", f"comment={WATERMARK}", "-codec", "copy", str(temp)],
            capture_output=True, text=True, timeout=180,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode or not temp.exists() or not temp.stat().st_size:
            temp.unlink(missing_ok=True)
            return False
        os.replace(temp, path)
        return True
    except Exception:
        return False


def parse_db(data: dict) -> tuple[list[dict], list[dict]]:
    if not isinstance(data.get("sources"), list):
        # Legacy FckCensorData/list.json is a flat Yandex-ID -> audio-URL map.
        legacy_rows = []
        for tid, url in data.get("tracks", {}).items():
            parsed = urlparse(url if "://" in url else "https://" + url)
            if parsed.scheme == "https" and parsed.hostname == "raw.githubusercontent.com" and "/tracks/" in parsed.path:
                legacy_rows.append({
                    "id": str(tid), "title": None, "artist": "", "album": "", "isrc": "",
                    "durationMs": 0, "url": url if "://" in url else "https://" + url,
                })
        return legacy_rows, []
    tracks: dict = {}
    albums: dict = {}
    artists_map: dict = {}
    storages: list = []
    for source in data.get("sources", []):
        tracks.update(source.get("tracks", {}))
        albums.update(source.get("albums", {}))
        artists_map.update(source.get("artists", {}))
        storages = source.get("tracksStorages", []) + storages
    replacements: dict[str, str] = {}
    for storage in storages:
        template = storage.get("urlTemplate")
        if not template:
            continue
        for item in storage.get("trackIds", []):
            tid = str(item if isinstance(item, (str, int)) else item.get("id", ""))
            if tid and tid not in replacements:
                replacements[tid] = template.replace("%%", tid)
                if isinstance(item, dict) and item.get("durationMs"):
                    tracks.setdefault(tid, {}).setdefault("durationMs", item["durationMs"])
        for tid, value in storage.get("tracks", {}).items():
            if tid not in replacements:
                raw = value.get("url") if isinstance(value, dict) else value
                if isinstance(raw, int) or (isinstance(raw, str) and "://" not in raw):
                    raw = template.replace("%%", str(raw))
                if isinstance(raw, str):
                    replacements[tid] = raw
    rows = []
    for tid, url in replacements.items():
        meta = tracks.get(tid, {})
        title = meta.get("title")
        artists = meta.get("artists") or meta.get("__fckCensor", {}).get("trackArtists") or []
        artist = ", ".join(a.get("name", "") for a in artists if isinstance(a, dict))
        parsed = urlparse(url if "://" in url else "https://" + url)
        if parsed.scheme != "https" or parsed.hostname != "raw.githubusercontent.com" or "/tracks/" not in parsed.path:
            continue
        rows.append({
            "id": tid, "title": title, "artist": artist,
            "album": meta.get("album", ""), "isrc": meta.get("isrc", ""),
            "durationMs": meta.get("durationMs", 0),
            "cover_url": normalize_cover_uri(meta.get("coverUri") or meta.get("cover_uri")),
            "url": url if "://" in url else "https://" + url,
        })

    track_albums = {}
    for album_id, album in albums.items():
        for volume in album.get("volumes", []) or []:
            for item in volume or []:
                track_albums[str(item if isinstance(item, (str, int)) else item.get("id", ""))] = (str(album_id), album)

    def names(items):
        result = []
        for item in items or []:
            if isinstance(item, dict):
                name = item.get("name")
                if not name and item.get("id") is not None:
                    name = artists_map.get(str(item["id"]), {}).get("name")
            else:
                name = artists_map.get(str(item), {}).get("name")
            if name and name not in result:
                result.append(name)
        return ", ".join(result)

    audio_by_id = {row["id"]: row for row in rows}
    catalog = []
    for tid, meta in tracks.items():
        title = meta.get("title")
        album_id, album = track_albums.get(str(tid), ("", {}))
        artist_names = names(meta.get("artists") or meta.get("__fckCensor", {}).get("trackArtists"))
        if not artist_names:
            artist_names = names(album.get("artists") or album.get("__fckCensor", {}).get("trackArtists"))
        if not title:
            continue
        file = audio_by_id.get(str(tid))
        catalog.append({
            "id": str(tid), "title": title, "artist": artist_names,
            "album": album.get("title", ""), "albumId": album_id,
            "isrc": meta.get("isrc", ""), "durationMs": meta.get("durationMs", 0),
            "cover_url": normalize_cover_uri(meta.get("coverUri") or meta.get("cover_uri") or album.get("coverUri") or album.get("cover_uri")),
            "url": file["url"] if file else None,
        })
    return rows, catalog


@dataclass
class SourceTrack:
    title: str
    artist: str
    album: str = ""
    uri: str = ""
    isrc: str = ""
    duration_ms: int = 0
    explicit: bool | None = None


def read_spotify_csv(path: Path) -> tuple[list[SourceTrack], int]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ValueError("CSV пустой")
        fields = {x.casefold().strip(): x for x in reader.fieldnames}
        def column(*names: str) -> str | None:
            return next((fields[n] for n in names if n in fields), None)
        title_col = column("track name", "track")
        artist_col = column("artist name(s)", "artist name", "artist")
        if not title_col or not artist_col:
            raise ValueError("Не вижу столбцы Track Name и Artist Name(s). Экспортируй плейлист в CSV.")
        album_col = column("album name", "album")
        uri_col = column("track uri", "uri", "spotify uri")
        isrc_col = column("isrc")
        duration_col = column("duration (ms)", "duration_ms")
        explicit_col = column("explicit")
        tracks = []
        skipped = 0
        for row in reader:
            title, artist = (row.get(title_col) or "").strip(), (row.get(artist_col) or "").strip()
            if title:
                duration = (row.get(duration_col) or "0").strip() if duration_col else "0"
                tracks.append(SourceTrack(
                    title, artist,
                    (row.get(album_col) or "").strip() if album_col else "",
                    (row.get(uri_col) or "").strip() if uri_col else "",
                    (row.get(isrc_col) or "").strip().upper() if isrc_col else "",
                    int(duration) if duration.isdigit() else 0,
                    (row.get(explicit_col) or "").strip().lower() == "true" if explicit_col and (row.get(explicit_col) or "").strip() else None,
                ))
            else:
                skipped += 1
        return tracks, skipped


def candidate_match_scores(title: str, artist: str, item: dict) -> tuple[float, float]:
    title_query, artist_query = search_norm(title), norm(artist)
    item_title = search_norm(str(item.get("title", "")))
    item_artist = norm(str(item.get("artist", "")))
    title_score = difflib.SequenceMatcher(None, title_query, item_title).ratio() if title_query else 0.0
    if title_query and item_title and (title_query in item_title or item_title in title_query):
        title_score = max(title_score, 0.9)
    artist_score = 0.0
    if artist_query:
        artist_score = difflib.SequenceMatcher(None, artist_query, item_artist).ratio()
        parts = [norm(part) for part in re.split(r"[,&/]+| feat\.? | ft\.? ", artist, flags=re.IGNORECASE) if norm(part)]
        if artist_query in item_artist or any(part and part in item_artist for part in parts):
            artist_score = max(artist_score, 0.85)
        if artist_query in item_title:
            artist_score = max(artist_score, 0.75)
    return title_score, artist_score


def candidate_relevance(title: str, artist: str, item: dict) -> float:
    title_score, artist_score = candidate_match_scores(title, artist, item)
    has_artist = bool(norm(artist))
    return title_score * (0.72 if has_artist else 1.0) + artist_score * (0.28 if has_artist else 0.0)


def rank_search_candidates(title: str, artist: str, candidates: list[dict]) -> list[dict]:
    return sorted(candidates, key=lambda item: candidate_relevance(title, artist, item), reverse=True)


def parse_duration_seconds(value) -> int:
    text = str(value or "").strip()
    if not text:
        return 0
    parts = text.split(":")
    if not parts or len(parts) > 3 or not all(part.isdigit() for part in parts):
        return 0
    total = 0
    for part in parts:
        total = total * 60 + int(part)
    return total


def candidate_duration_seconds(item: dict) -> int:
    seconds = parse_duration_seconds(item.get("duration"))
    if seconds:
        return seconds
    match = re.search(r"(\d{1,2}:\d{2}(?::\d{2})?)", str(item.get("details") or ""))
    return parse_duration_seconds(match.group(1)) if match else 0


PLAYLIST_SOURCE_PRIORITY = {
    "youtube": 0, "spotidown": 1, "soundcloud": 2, "sefon": 3, "mp3party": 4, "internet_archive": 5,
}


def rank_playlist_candidates(track: SourceTrack, candidates: list[dict], limit: int = 3) -> list[tuple[dict, float]]:
    """Best matches for a playlist track (title/artist + duration hint), best first."""
    has_artist = bool(norm(track.artist))
    target = int(track.duration_ms or 0) // 1000
    scored: list[tuple[dict, float]] = []
    for item in candidates:
        if not item.get("title"):
            continue
        title_score, artist_score = candidate_match_scores(track.title, track.artist, item)
        if has_artist and title_score < 0.5:
            continue
        score = title_score * (0.72 if has_artist else 1.0) + artist_score * (0.28 if has_artist else 0.0)
        cand_seconds = candidate_duration_seconds(item)
        if target and cand_seconds:
            delta = abs(target - cand_seconds)
            if delta <= 6:
                score += 0.04
            elif delta > 25:
                score -= min(0.3, 0.004 * (delta - 25))
        if score >= 0.5:
            scored.append((item, min(1.0, score)))
    scored.sort(key=lambda pair: (-pair[1], PLAYLIST_SOURCE_PRIORITY.get(str(pair[0].get("source") or ""), 9)))
    return scored[:max(1, limit)]


def pick_best_candidate(track: SourceTrack, candidates: list[dict]) -> tuple[dict | None, float]:
    ranked = rank_playlist_candidates(track, candidates, limit=1)
    return ranked[0] if ranked else (None, 0.0)


def search_sources_for_playlist(title: str, artist: str, sources: list[str]) -> tuple[list[dict], dict[str, str]]:
    found: list[dict] = []
    outcomes: dict[str, list[dict]] = {}
    errors: dict[str, str] = {}
    if not sources:
        return found, errors
    with ThreadPoolExecutor(max_workers=max(1, len(sources))) as pool:
        future_map = {pool.submit(SOURCE_SEARCHERS[source], title, artist): source for source in sources}
        for future in as_completed(future_map):
            source = future_map[future]
            try:
                outcomes[source] = future.result()
            except Exception as exc:
                errors[source] = friendly_source_error(exc)
    for source in sources:
        found.extend(outcomes.get(source, []))
    return found, errors


SPOTIFY_PLAYLIST_EMBED = "https://open.spotify.com/embed/playlist/{playlist_id}"


def spotify_playlist_id(value: str) -> str:
    text = str(value or "").strip()
    match = re.search(r"spotify:playlist:([A-Za-z0-9]+)", text)
    if match:
        return match.group(1)
    match = re.search(r"(?:open\.)?spotify\.com/(?:intl-[a-z]{2}/)?(?:embed/)?playlist/([A-Za-z0-9]+)", text)
    return match.group(1) if match else ""


def fetch_spotify_playlist(value: str) -> tuple[str, list[SourceTrack], str]:
    playlist_id = spotify_playlist_id(value)
    if not playlist_id:
        raise RuntimeError("Не вижу ID плейлиста в ссылке Spotify")
    url = SPOTIFY_PLAYLIST_EMBED.format(playlist_id=playlist_id)
    page = fetch(
        url, 4_000_000, timeout=30, referer="https://open.spotify.com/",
        headers={"Accept": HTML_ACCEPT}, retries=2,
    ).decode("utf-8", errors="replace")
    match = re.search(r'<script[^>]*id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', page, re.S)
    if not match:
        raise RuntimeError("Spotify не отдал данные плейлиста (возможно, плейлист приватный)")
    try:
        entity = json.loads(match.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
    except (ValueError, KeyError, TypeError) as exc:
        raise RuntimeError("Не удалось разобрать страницу плейлиста Spotify") from exc
    name = str(entity.get("name") or entity.get("title") or f"Плейлист {playlist_id}").strip()
    tracks: list[SourceTrack] = []
    for item in entity.get("trackList") or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        tracks.append(SourceTrack(
            title,
            str(item.get("subtitle") or "").strip(),
            "",
            str(item.get("uri") or "").strip(),
            "",
            int(item.get("duration") or 0),
        ))
    if not tracks:
        raise RuntimeError("В плейлисте Spotify нет треков или он пуст")
    note = ""
    if len(tracks) >= 100:
        note = "Веб-страница Spotify показывает первые 100 треков; для плейлиста длиннее 100 треков используй CSV-экспорт."
    return name, tracks, note


def clean_playlist_title(value: str) -> str:
    text = str(value or "").strip()
    noise = (
        r"official|video|oficial|audio|lyric|letra|visualizer|visualiser|performance|music video|"
        r"клип|премьер\w*|lyrics|hd|hq|4k|8k|mv|m/v|topic|explicit|clean|radio edit"
    )
    previous = None
    while previous != text:
        previous = text
        text = re.sub(rf"\s*[\(\[（【][^\)\]）】]*?(?:{noise})[^\)\]）】]*?[\)\]）】]", "", text, flags=re.IGNORECASE)
    text = re.sub(rf"\s*\|\s*[^|]*(?:{noise})[^|]*$", "", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip(" -–—|")


def split_playlist_title(raw_title: str, hint_artist: str = "") -> tuple[str, str]:
    title = clean_playlist_title(raw_title)
    hint = re.sub(r"\s*-\s*topic$", "", str(hint_artist or "").strip(), flags=re.IGNORECASE).strip()
    hint_norm = norm(hint)
    parts = re.split(r"\s+[-–—]\s+", title, maxsplit=1)
    if len(parts) == 2:
        left, right = parts[0].strip(), parts[1].strip()
        if hint_norm:
            if hint_norm in norm(right) and hint_norm not in norm(left):
                return left, right
            if hint_norm in norm(left) and hint_norm not in norm(right):
                return right, left
        return right, left
    return title, hint


def fetch_ytdlp_playlist(url: str) -> tuple[str, list[SourceTrack], str]:
    yt_dlp = youtube_dlp_module()
    options = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "skip_download": True,
        "extract_flat": "in_playlist",
        "socket_timeout": 25,
        "logger": _QuietYtDlpLogger(),
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        raise RuntimeError(f"Не удалось прочитать плейлист по ссылке: {str(exc)[:220]}") from exc
    if not isinstance(info, dict) or not info.get("entries"):
        raise RuntimeError("По ссылке не найден список треков плейлиста")
    entries = info.get("entries")
    if not isinstance(entries, list):
        entries = list(entries)
    name = str(info.get("title") or "Плейлист").strip()
    tracks: list[SourceTrack] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_title = str(entry.get("title") or "").strip()
        if not raw_title:
            continue
        hint = str(entry.get("uploader") or entry.get("channel") or entry.get("artist") or "").strip()
        title, artist = split_playlist_title(raw_title, hint)
        seconds = parse_duration_seconds(entry.get("duration"))
        link = str(entry.get("webpage_url") or entry.get("url") or "")
        if not link and entry.get("id"):
            link = f"https://www.youtube.com/watch?v={entry['id']}"
        tracks.append(SourceTrack(title, artist, "", link, "", seconds * 1000))
    if not tracks:
        raise RuntimeError("В плейлисте не нашлось треков")
    return name, tracks, ""


def parse_text_playlist(text: str, name: str = "Мой плейлист") -> tuple[str, list[SourceTrack], str]:
    tracks: list[SourceTrack] = []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        line = re.sub(r"^\s*\d{1,3}\s*[\.\)]\s*", "", line).strip()
        if not line:
            continue
        if "\t" in line:
            columns = [part.strip() for part in line.split("\t") if part.strip()]
            if len(columns) >= 2:
                artist, title = columns[0], columns[1]
            else:
                title, artist = columns[0], ""
        else:
            parts = re.split(r"\s+[-–—]\s+", line, maxsplit=1)
            if len(parts) == 2:
                artist, title = parts[0].strip(), parts[1].strip()
            else:
                title, artist = line, ""
        if title:
            tracks.append(SourceTrack(title, artist))
    if not tracks:
        raise RuntimeError("В списке нет строк с названиями треков")
    return (str(name or "").strip() or "Мой плейлист"), tracks, ""


def load_playlist_input(value: str, name_hint: str = "") -> tuple[str, list[SourceTrack], str]:
    text = str(value or "").strip()
    if not text:
        raise RuntimeError("Вставь ссылку на плейлист или путь к CSV/TXT")
    low = text.casefold()
    if spotify_playlist_id(text):
        return fetch_spotify_playlist(text)
    looks_like_yt_playlist = (
        "youtube.com/playlist" in low
        or (("youtube.com" in low or "youtu.be" in low) and "list=" in low)
    )
    if looks_like_yt_playlist:
        return fetch_ytdlp_playlist(text)
    if "soundcloud.com/" in low and "/sets/" in low:
        return fetch_ytdlp_playlist(text)
    path = Path(text.strip('"'))
    if path.exists() and path.is_file():
        if path.suffix.lower() == ".csv":
            tracks, skipped = read_spotify_csv(path)
            if not tracks:
                raise RuntimeError("В CSV не нашлось треков")
            note = f"Пропущено строк без названия: {skipped}." if skipped else ""
            return (name_hint or path.stem), tracks, note
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
        return parse_text_playlist(raw, name_hint or path.stem)
    if low.startswith(("http://", "https://")) or low.startswith("spotify:"):
        raise RuntimeError("Поддерживаются ссылки: плейлист Spotify, плейлист YouTube, сет SoundCloud или CSV/TXT-файл со списком треков")
    return parse_text_playlist(text, name_hint or "Мой плейлист")


def download_candidate_to_mp3(cand: dict, dest: Path) -> None:
    """Resolve a source candidate and save it as an MP3 at dest (skip if valid MP3 already exists)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0 and audio_extension(dest.read_bytes()[:16]) == ".mp3":
        return
    url, audio_headers = resolve_candidate_audio(cand)
    if not validate_download_url(cand, url):
        raise RuntimeError(f"Источник аудио «{cand.get('source_label') or 'база'}» не прошёл проверку")
    if cand.get("source") == "youtube":
        download_youtube_audio(cand, dest)
        return
    payload = fetch(url, MAX_AUDIO_BYTES, timeout=90, headers=audio_headers, retries=2)
    extension = audio_extension(payload)
    if extension == ".audio":
        preview = payload[:200].decode("utf-8", errors="replace").strip()
        source_name = cand.get("source_label") or "Источник"
        if "failed to get file info" in preview.casefold():
            raise RuntimeError(
                f"{source_name} не отдал аудио для «{cand['title']}»: файловый сервер сайта вернул ошибку "
                "«failed to get file info: nil». Поиск по сайту работает, но скачивание сейчас недоступно "
                "(проблема на стороне сайта или блокировка сети)."
            )
        raise RuntimeError(f"Не распознал формат аудио для «{cand['title']}»; файл не сохранён.")
    if extension == ".mp3":
        dest.write_bytes(payload)
        return
    ffmpeg = FFMPEG or shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(f"Файл «{cand['title']}» в формате {extension}; для MP3-конвертации нужен FFmpeg.")
    source_file = dest.parent / f".{safe_name(str(cand.get('id') or 'audio'))}.source{extension}"
    source_file.write_bytes(payload)
    try:
        temp_mp3 = dest.with_name(dest.stem + ".convert.mp3")
        result = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(source_file),
             "-vn", "-map_metadata", "-1", "-codec:a", "libmp3lame", "-q:a", "2", str(temp_mp3)],
            capture_output=True, text=True, timeout=180,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode or not temp_mp3.exists() or temp_mp3.stat().st_size == 0:
            temp_mp3.unlink(missing_ok=True)
            raise RuntimeError(result.stderr.strip()[-800:] or "FFmpeg не создал MP3")
        os.replace(temp_mp3, dest)
    finally:
        source_file.unlink(missing_ok=True)


def tag_downloaded_track(src: SourceTrack, cand: dict, dest: Path) -> tuple[bool, str]:
    """Embed tags and the branded cover; returns (tags_ok, cover_error)."""
    try:
        cover_data = track_cover_bytes(src, cand)
    except Exception as exc:
        cover_data = None
        cover_error = str(exc)
    else:
        cover_error = "" if cover_data else "обложка не найдена"
    tagged = tag_audio_file(dest, {**cand, "spotify_uri": src.uri}, cover_data)
    return tagged, cover_error


def best_match(source: SourceTrack, db: list[dict]) -> tuple[dict | None, float]:
    if not source.artist and not source.isrc:
        return None, 0.0
    st, sa = norm(source.title), norm(source.artist)
    best, score = None, 0.0
    for candidate in db:
        if source.isrc and candidate.get("isrc", "").upper() == source.isrc:
            return candidate, 1.0
        if not candidate["title"] or not candidate["artist"]:
            continue
        title_score = difflib.SequenceMatcher(None, st, norm(candidate["title"])).ratio()
        artist_score = difflib.SequenceMatcher(None, sa, norm(candidate["artist"])).ratio()
        source_artists = {norm(a) for a in re.split(r"[;,/&]+", source.artist) if norm(a)}
        candidate_artists = {norm(a) for a in re.split(r"[;,/&]+", candidate["artist"]) if norm(a)}
        artist_overlap = len(source_artists & candidate_artists) / max(1, len(source_artists | candidate_artists))
        artist_score = max(artist_score, artist_overlap)
        album_score = difflib.SequenceMatcher(None, norm(source.album), norm(candidate.get("album", ""))).ratio() if source.album and candidate.get("album") else 0
        duration_ms = candidate.get("durationMs", 0)
        duration_ok = not source.duration_ms or not duration_ms or abs(source.duration_ms - duration_ms) <= max(8000, source.duration_ms * .04)
        corroborated = artist_score >= .45 or (album_score >= .75 and duration_ok and bool(duration_ms))
        combined = title_score * .62 + artist_score * .28 + album_score * .06 + (0.04 if duration_ok and duration_ms else 0)
        if title_score >= .80 and corroborated and duration_ok and combined > score:
            best, score = candidate, combined
    return best, score


def known_match(source: SourceTrack, by_id: dict[str, dict]) -> tuple[dict | None, float]:
    key = f"{norm(source.title)}|{norm(source.artist)}"
    tid = KNOWN_TRACKS.get(key)
    if not tid or tid not in by_id:
        return None, 0.0
    details = {
        "90237981": ("Плачь", "Rizza, Sqwore"),
        "69420850": ("На твиче", "Нексюша"),
        "86503267": ("Анимешница", "Нексюша"),
        "25319594": ("Мама, я люблю", "Anacondaz"),
    }
    title, artist = details[tid]
    return {**by_id[tid], "title": title, "artist": artist}, 1.0


def yandex_match(source: SourceTrack, by_id: dict[str, dict]) -> tuple[dict | None, float]:
    candidates = yandex_search_candidates(source.title, source.artist, by_id, variants=False)
    return candidates[0] if candidates else (None, 0.0)


def yandex_search_candidates(title_query: str, artist_query: str, by_id: dict[str, dict], variants=True) -> list[tuple[dict, float]]:
    clean_title = re.sub(r"\((?:unreleased|неизданн\w*|демо)\)", "", title_query, flags=re.IGNORECASE).strip()
    query_options = (f"{title_query} {artist_query}", f"{artist_query} {title_query}", f"{clean_title} {artist_query}", clean_title) if variants else (f"{clean_title or title_query} {artist_query}",)
    queries = list(dict.fromkeys(q.strip() for q in query_options if q.strip()))
    found: dict[str, tuple[dict, float]] = {}
    last_error = None
    successful = False
    for query in queries:
        params = urlencode({"text": query, "type": "track", "page": 0, "nocorrect": "true"})
        payload = None
        for base in YANDEX_SEARCH_URLS:
            try:
                payload = json.loads(fetch(f"{base}?{params}", 3_000_000))
                break
            except Exception as exc:
                last_error = exc
        if payload is None:
            continue
        successful = True
        tracks = (payload.get("result", {}).get("tracks") or {})
        items = tracks.get("results", tracks.get("items", [])) or []
        for item in items[:50]:
            tid = str(item.get("id", ""))
            if tid not in by_id:
                continue
            title = item.get("title", "")
            artists = item.get("artists", []) or []
            artist = ", ".join(a.get("name", "") for a in artists if isinstance(a, dict))
            if not title:
                continue
            title_score = difflib.SequenceMatcher(None, search_norm(title_query), search_norm(title)).ratio() if title_query else 0
            artist_score = difflib.SequenceMatcher(None, norm(artist_query), norm(artist)).ratio() if artist_query else 1
            if title_query and title_score < .70:
                continue
            if artist_query and artist_score < .22 and title_score < .92:
                continue
            candidate = {**by_id[tid], "title": title, "artist": artist}
            albums = item.get("albums") or []
            if albums:
                if not candidate.get("album"):
                    candidate["album"] = albums[0].get("title", "")
                if not candidate.get("cover_url"):
                    candidate["cover_url"] = normalize_cover_uri(albums[0].get("coverUri") or albums[0].get("cover_uri"))
            score = title_score * .74 + artist_score * .26
            if tid not in found or score > found[tid][1]:
                found[tid] = (candidate, score)
        time.sleep(.15)
    if not successful and last_error:
        raise RuntimeError(str(last_error))
    return sorted(found.values(), key=lambda pair: pair[1], reverse=True)


def check_spotify_status(source: SourceTrack) -> str:
    """Check Spotify's public track card; Explicit comes from the playlist CSV."""
    match = re.search(r"spotify:track:([A-Za-z0-9]+)", source.uri)
    if not match:
        return "Локальный файл" if source.uri.startswith("spotify:local:") else "Нет Spotify URI"
    spotify_url = f"https://open.spotify.com/track/{match.group(1)}"
    request_url = "https://open.spotify.com/oembed?" + urlencode({"url": spotify_url})
    explicit_label = "Explicit=true (CSV)" if source.explicit is True else "Explicit=false (CSV)" if source.explicit is False else "Explicit unknown"
    try:
        payload = json.loads(fetch(request_url, 1_000_000, timeout=8))
        title = norm(payload.get("title", ""))
        if title and difflib.SequenceMatcher(None, title, norm(source.title)).ratio() < .65:
            return "Карточка Spotify есть, другое название · " + explicit_label
        return "Карточка Spotify есть · Explicit из CSV: " + ("да" if source.explicit else "нет" if source.explicit is False else "неизвестно")
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 410):
            return f"Карточка Spotify не найдена ({exc.code}) · вероятно удалён/недоступен"
        return f"Проверка Spotify: HTTP {exc.code} · " + explicit_label
    except Exception:
        return "Статус Spotify неизвестен · " + explicit_label


# Warm "late-night listening desk" ramp: smoked umber surfaces, cream text, one amber signal.
UI_BG = "#141110"
UI_SURFACE = "#1b1714"
UI_SURFACE_ALT = "#24201c"
UI_FIELD = "#201b17"
UI_SURFACE_HOVER = "#2e2823"
UI_BORDER = "#342d27"
UI_TEXT = "#f1eadf"
UI_TEXT_DIM = "#b8ae9f"
UI_MUTED = "#8f8578"
UI_ACCENT = "#e6a23c"
UI_SELECT_BG = "#3b2d1c"
UI_PRIMARY_BG = "#ede4d6"
UI_PRIMARY_HOVER = "#fbf4e8"
UI_PRIMARY_PRESSED = "#d8ccba"
UI_PRIMARY_TEXT = "#1c1611"
UI_DISABLED_BG = "#1e1a17"
UI_DISABLED_TEXT = "#6f665b"
UI_ROW_EVEN = "#1b1714"
UI_ROW_ODD = "#1e1a16"
UI_SCROLL_THUMB = "#3a322b"
UI_SCROLL_THUMB_HOVER = "#4a4037"

SOURCE_ICON_KEYS = {"spotidown", "soundcloud", "sefon", "youtube", "internet_archive", "mp3party", "base"}


def brand_font(size: int, bold: bool = True):
    if Image is None or ImageDraw is None:
        return None
    try:
        from PIL import ImageFont
    except ImportError:
        return None
    names = ("segoeuib.ttf", "arialbd.ttf") if bold else ("segoeui.ttf", "arial.ttf")
    for name in names:
        path = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / name
        if not path.exists():
            continue
        try:
            return ImageFont.truetype(str(path), size)
        except Exception:
            continue
    try:
        return ImageFont.load_default()
    except Exception:
        return None


def build_source_icon(source: str, size: int = 22):
    """Monochrome source mark on a quiet neutral tile (same 1px-stroke family as the UI)."""
    if Image is None or ImageDraw is None or ImageTk is None:
        return None
    key = source if source in SOURCE_ICON_KEYS else "base"
    canvas = 112
    image = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((4, 4, 108, 108), radius=24, fill=UI_SURFACE_ALT, outline=UI_BORDER, width=3)
    ink = "#eadfce"
    if key == "spotidown":
        draw.ellipse((24, 24, 88, 88), outline=ink, width=8)
        draw.ellipse((48, 48, 64, 64), fill=ink)
    elif key == "soundcloud":
        draw.ellipse((10, 54, 42, 86), fill=ink)
        draw.ellipse((22, 40, 56, 74), fill=ink)
        draw.ellipse((40, 46, 70, 78), fill=ink)
        draw.rounded_rectangle((18, 62, 74, 86), radius=12, fill=ink)
        for x, top in ((80, 54), (88, 42), (96, 30)):
            draw.rounded_rectangle((x, top, x + 5, 86), radius=2, fill=ink)
    elif key == "sefon":
        draw.ellipse((24, 24, 88, 88), outline=ink, width=8)
        draw.polygon(((48, 40), (48, 72), (74, 56)), fill=ink)
    elif key == "youtube":
        draw.rounded_rectangle((18, 32, 94, 80), radius=16, outline=ink, width=8)
        draw.polygon(((48, 44), (48, 68), (70, 56)), fill=ink)
    elif key == "internet_archive":
        draw.polygon(((56, 20), (96, 46), (16, 46)), fill=ink)
        for x in (26, 44, 62, 80):
            draw.rectangle((x, 52, x + 8, 84), fill=ink)
        draw.rectangle((18, 88, 94, 95), fill=ink)
    elif key == "mp3party":
        text = "MP3"
        font_size = 40
        font = brand_font(font_size)
        while font is not None and hasattr(font, "getlength") and font.getlength(text) > 84 and font_size > 18:
            font_size -= 2
            font = brand_font(font_size)
        draw.text((56, 56), text, font=font, fill=ink, anchor="mm")
    else:
        for x, top, bottom in ((26, 42, 70), (42, 24, 88), (58, 34, 78), (74, 46, 66)):
            draw.rounded_rectangle((x, top, x + 10, bottom), radius=4, fill=ink)
    image = image.resize((size, size), Image.Resampling.LANCZOS)
    return ImageTk.PhotoImage(image)


def build_app_badge(size: int = 40):
    """Bookplate mark: cream serif «Н» inside a thin frame, crossed by amber tape."""
    if Image is None or ImageDraw is None or ImageTk is None:
        return None
    try:
        canvas = max(256, size * 4)
        image = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle(
            (0, 0, canvas - 1, canvas - 1), radius=int(canvas * 0.24),
            fill=UI_SURFACE_ALT, outline=UI_BORDER, width=max(1, int(round(canvas * 0.028))),
        )
        frame_offset = canvas * 0.16
        draw.rounded_rectangle(
            (frame_offset, frame_offset, canvas - frame_offset, canvas - frame_offset),
            radius=canvas * 0.05, outline="#5a4d3f", width=max(1, int(round(canvas * 0.022))),
        )
        font = cover_font(int(round(canvas * 0.56))) or brand_font(int(round(canvas * 0.56)))
        if font is not None:
            draw.text((canvas * 0.5, canvas * 0.455), "Н", font=font, fill=UI_TEXT, anchor="mm")
        tape = [(20, 48), (82, 38), (97, 44), (87, 51), (99, 58), (86, 65), (94, 72), (20, 80)]
        tape_width = canvas * 0.80
        tape_height = tape_width * 42 / 79
        scale_x, scale_y = tape_width / 79.0, tape_height / 42.0
        center_x, center_y = canvas * 0.5, canvas * 0.60
        angle = math.radians(-6)
        cos_a, sin_a = math.cos(angle), math.sin(angle)
        points = []
        for px, py in tape:
            x = (px - 20) * scale_x - tape_width / 2
            y = (py - 38) * scale_y - tape_height / 2
            points.append((center_x + x * cos_a - y * sin_a, center_y + x * sin_a + y * cos_a))
        draw.polygon(points, fill=UI_ACCENT)
        image = image.resize((size, size), Image.Resampling.LANCZOS)
        return ImageTk.PhotoImage(image)
    except Exception:
        return None


def configure_app_style(root: Tk) -> None:
    root.configure(bg=UI_BG)
    root.option_add("*TCombobox*Listbox.background", UI_SURFACE)
    root.option_add("*TCombobox*Listbox.foreground", UI_TEXT)
    root.option_add("*TCombobox*Listbox.selectBackground", UI_SELECT_BG)
    root.option_add("*TCombobox*Listbox.selectForeground", UI_TEXT)
    root.option_add("*TCombobox*Listbox.font", "{Segoe UI} 10")
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure(
        ".", background=UI_BG, foreground=UI_TEXT, font=("Segoe UI", 10),
        bordercolor=UI_BORDER, darkcolor=UI_BG, lightcolor=UI_BG,
        troughcolor=UI_BG, focuscolor=UI_ACCENT,
        selectbackground=UI_SELECT_BG, selectforeground=UI_TEXT,
    )
    style.configure("TFrame", background=UI_BG)
    style.configure("TLabel", background=UI_BG, foreground=UI_TEXT, font=("Segoe UI", 10))
    style.configure("Status.TLabel", background=UI_BG, foreground=UI_TEXT_DIM, font=("Segoe UI", 10))
    style.configure("Muted.TLabel", background=UI_BG, foreground=UI_MUTED, font=("Segoe UI", 9))
    style.configure(
        "TNotebook", background=UI_BG, borderwidth=0, tabmargins=(24, 16, 24, 0),
        lightcolor=UI_BG, darkcolor=UI_BG, bordercolor=UI_BG,
    )
    style.configure(
        "TNotebook.Tab", background=UI_BG, foreground=UI_MUTED, borderwidth=0,
        padding=(16, 10), font=("Segoe UI", 10),
        lightcolor=UI_BG, darkcolor=UI_BG, bordercolor=UI_BG,
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", UI_SURFACE), ("active", UI_SURFACE)],
        foreground=[("selected", UI_TEXT), ("active", UI_TEXT_DIM)],
        lightcolor=[("selected", UI_SURFACE), ("active", UI_BG)],
        darkcolor=[("selected", UI_SURFACE), ("active", UI_BG)],
        bordercolor=[("selected", UI_SURFACE), ("active", UI_BG)],
    )
    style.configure(
        "TButton", background=UI_SURFACE_ALT, foreground=UI_TEXT, borderwidth=1, focusthickness=1,
        focuscolor=UI_ACCENT, padding=(12, 8), font=("Segoe UI", 10), relief="flat",
        lightcolor=UI_SURFACE_ALT, darkcolor=UI_SURFACE_ALT, bordercolor=UI_BORDER,
    )
    style.map(
        "TButton",
        background=[("pressed", UI_BG), ("active", UI_SURFACE_HOVER), ("disabled", UI_DISABLED_BG)],
        foreground=[("disabled", UI_DISABLED_TEXT)],
        lightcolor=[("pressed", UI_BG), ("active", UI_SURFACE_HOVER), ("disabled", UI_DISABLED_BG)],
        darkcolor=[("pressed", UI_BG), ("active", UI_SURFACE_HOVER), ("disabled", UI_DISABLED_BG)],
        bordercolor=[("pressed", UI_ACCENT), ("active", "#4a4037"), ("disabled", UI_DISABLED_BG)],
    )
    style.configure(
        "Accent.TButton", background=UI_PRIMARY_BG, foreground=UI_PRIMARY_TEXT, borderwidth=1,
        focusthickness=1, focuscolor=UI_ACCENT, padding=(16, 8), font=("Segoe UI", 10), relief="flat",
        lightcolor=UI_PRIMARY_BG, darkcolor=UI_PRIMARY_BG, bordercolor=UI_PRIMARY_BG,
    )
    style.map(
        "Accent.TButton",
        background=[("pressed", UI_PRIMARY_PRESSED), ("active", UI_PRIMARY_HOVER), ("disabled", UI_DISABLED_BG)],
        foreground=[("disabled", UI_DISABLED_TEXT)],
        lightcolor=[("pressed", UI_PRIMARY_PRESSED), ("active", UI_PRIMARY_HOVER), ("disabled", UI_DISABLED_BG)],
        darkcolor=[("pressed", UI_PRIMARY_PRESSED), ("active", UI_PRIMARY_HOVER), ("disabled", UI_DISABLED_BG)],
        bordercolor=[("pressed", UI_ACCENT), ("active", UI_PRIMARY_HOVER), ("disabled", UI_DISABLED_BG)],
    )
    style.configure(
        "TEntry", fieldbackground=UI_FIELD, foreground=UI_TEXT, insertcolor=UI_ACCENT,
        bordercolor=UI_BORDER, lightcolor=UI_FIELD, darkcolor=UI_FIELD, padding=(10, 8),
        selectbackground=UI_SELECT_BG, selectforeground=UI_TEXT,
    )
    style.map(
        "TEntry",
        bordercolor=[("focus", UI_ACCENT)],
        lightcolor=[("focus", UI_FIELD)],
        darkcolor=[("focus", UI_FIELD)],
    )
    style.configure(
        "TCombobox", fieldbackground=UI_FIELD, background=UI_FIELD, foreground=UI_TEXT,
        arrowcolor=UI_MUTED, bordercolor=UI_BORDER, lightcolor=UI_FIELD, darkcolor=UI_FIELD,
        padding=(10, 8), selectbackground=UI_SELECT_BG, selectforeground=UI_TEXT,
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", UI_FIELD), ("disabled", UI_DISABLED_BG)],
        foreground=[("readonly", UI_TEXT), ("disabled", UI_MUTED)],
        background=[("readonly", UI_FIELD)],
        arrowcolor=[("active", UI_TEXT_DIM), ("pressed", UI_ACCENT)],
        bordercolor=[("focus", UI_ACCENT)],
        lightcolor=[("readonly", UI_FIELD), ("focus", UI_FIELD)],
        darkcolor=[("readonly", UI_FIELD), ("focus", UI_FIELD)],
    )
    style.configure(
        "Treeview", background=UI_ROW_EVEN, fieldbackground=UI_ROW_EVEN, foreground=UI_TEXT,
        rowheight=40, borderwidth=0, relief="flat", font=("Segoe UI", 10),
        lightcolor=UI_BORDER, darkcolor=UI_BORDER, bordercolor=UI_BORDER,
    )
    style.map(
        "Treeview",
        background=[("selected", UI_SELECT_BG)],
        foreground=[("selected", UI_TEXT)],
    )
    style.configure(
        "Treeview.Heading", background=UI_SURFACE, foreground=UI_MUTED, relief="flat",
        borderwidth=0, padding=(12, 10), font=("Segoe UI", 9),
        lightcolor=UI_SURFACE, darkcolor=UI_SURFACE, bordercolor=UI_BORDER,
    )
    style.map(
        "Treeview.Heading",
        background=[("active", UI_SURFACE_ALT)],
        foreground=[("active", UI_TEXT_DIM)],
    )
    style.configure(
        "Vertical.TScrollbar", background=UI_SCROLL_THUMB, troughcolor=UI_BG, bordercolor=UI_BG,
        arrowcolor=UI_MUTED, darkcolor=UI_SCROLL_THUMB, lightcolor=UI_SCROLL_THUMB,
        gripcount=0, arrowsize=12, relief="flat", borderwidth=0,
    )
    style.map(
        "Vertical.TScrollbar",
        background=[("pressed", UI_ACCENT), ("active", UI_SCROLL_THUMB_HOVER)],
        arrowcolor=[("pressed", UI_PRIMARY_TEXT), ("active", UI_TEXT_DIM)],
    )
    style.configure(
        "Horizontal.TProgressbar", troughcolor=UI_SURFACE_ALT, background=UI_ACCENT,
        bordercolor=UI_SURFACE_ALT, lightcolor=UI_ACCENT, darkcolor=UI_ACCENT,
        borderwidth=0, thickness=8,
    )


class App:
    def __init__(self, root: Tk):
        self.root = root
        root.title("Нахуй цензуру Спотик — локальные замены для Spotify")
        root.geometry("1240x780")
        root.minsize(1060, 660)
        configure_app_style(root)
        self._source_icon_cache: dict[str, object] = {}
        self._app_icon = build_app_badge(64)
        if self._app_icon is not None:
            try:
                root.iconphoto(True, self._app_icon)
            except tk.TclError:
                pass
        self._build_header(root)
        self._build_footer(root)
        self.status = StringVar(value="Выбери CSV экспорт плейлиста Spotify")
        self.db: list[dict] = []
        self.catalog: list[dict] = []
        self.tracks: list[SourceTrack] = []
        self.skipped_rows = 0
        self.matches: list[tuple[SourceTrack, dict | None, float]] = []
        self.spotify_status: dict[str, str] = {}
        self.output = Path.home() / "Music" / "Spotik Local Replacements"
        app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "SpotikLocalReplacer"
        self.catalog_cache_file = app_data / "catalog_matches.json"
        self.spotify_cache_file = app_data / "spotify_status_cache.json"
        self.suggestions_file = self.output / f"Предложенные замены [{WATERMARK}].csv"
        self.selected: dict[int, BooleanVar] = {}
        tabs = ttk.Notebook(root); tabs.pack(fill=BOTH, expand=True)
        self.playlist_tab = ttk.Frame(tabs)
        self.deleted_tab = ttk.Frame(tabs)
        self.sources_tab = ttk.Frame(tabs)
        tabs.add(self.playlist_tab, text="  Замены в плейлисте  ")
        tabs.add(self.deleted_tab, text="  Удалённые треки  ")
        tabs.add(self.sources_tab, text="  Другие источники  ")
        self.universal_tab = ttk.Frame(tabs)
        tabs.add(self.universal_tab, text="  Плейлист без Spotify  ")
        self._universal_busy = False
        self._universal_cancel: threading.Event | None = None
        self._universal_tracks: list[SourceTrack] = []
        self._universal_playlist_name = ""
        self._build_universal_tab()

        top = ttk.Frame(self.playlist_tab, padding=(24, 20, 24, 12)); top.pack(fill=X)
        ttk.Button(top, text="Открыть CSV плейлиста", command=self.open_csv, style="Accent.TButton").pack(side=LEFT)
        ttk.Button(top, text="Папка вывода…", command=self.choose_folder).pack(side=LEFT, padx=(8, 0))
        ttk.Label(top, textvariable=self.status, style="Status.TLabel", wraplength=560, justify=LEFT).pack(side=LEFT, padx=(16, 0), fill=X, expand=True)
        cols = ("use", "source", "source_artist", "replacement", "replacement_artist", "score", "spotify")
        labels = ("Заменить", "Оригинал из Spotify", "Исполнитель", "Локальная версия из базы", "Исполнитель замены", "Совпадение", "Проверка Spotify")
        widths = (64, 170, 130, 190, 130, 80, 226)
        table_wrap, self.table = self._create_table(self.playlist_tab, cols, labels, widths)
        table_wrap.pack(fill=BOTH, expand=True, padx=24, pady=(0, 12))
        controls = ttk.Frame(self.playlist_tab, padding=(24, 0, 24, 12)); controls.pack(fill=X)
        ttk.Button(controls, text="Отметить все найденные", command=self.select_all).pack(side=LEFT)
        ttk.Button(controls, text="Снять отметки", command=self.clear_all).pack(side=LEFT, padx=(8, 0))
        ttk.Button(controls, text="Открыть CSV замен", command=self.open_suggestions_csv).pack(side=LEFT, padx=(8, 0))
        ttk.Button(controls, text="Скачать замены и собрать копию", command=self.download, style="Accent.TButton").pack(side=RIGHT)
        ttk.Label(
            self.playlist_tab,
            text="Проверка Spotify показывает доступность публичной карточки и флаг Explicit из CSV; она не может определить запикивание по самому аудио. Spotify API не принимает локальные файлы в плейлист, поэтому копия сохраняется как полный CSV-план, а локальные файлы нужно добавить из Local Files.",
            style="Muted.TLabel", wraplength=1120, justify=LEFT,
        ).pack(fill=X, padx=24, pady=(0, 12))

        search_bar = ttk.Frame(self.deleted_tab, padding=(24, 20, 24, 12)); search_bar.pack(fill=X)
        self.deleted_title = StringVar(value="День рождения (unreleased)")
        self.deleted_artist = StringVar(value="CUPSIZE")
        ttk.Label(search_bar, text="Название").pack(side=LEFT)
        title_entry = ttk.Entry(search_bar, textvariable=self.deleted_title, width=32); title_entry.pack(side=LEFT, padx=(8, 14))
        ttk.Label(search_bar, text="Исполнитель").pack(side=LEFT)
        ttk.Entry(search_bar, textvariable=self.deleted_artist, width=26).pack(side=LEFT, padx=(8, 14))
        ttk.Button(search_bar, text="Найти в базе", command=self.search_deleted, style="Accent.TButton").pack(side=LEFT)
        deleted_cols = ("title", "artist", "album", "availability")
        deleted_labels = ("Трек", "Исполнитель", "Альбом", "Аудио в базе")
        deleted_wrap, self.deleted_table = self._create_table(self.deleted_tab, deleted_cols, deleted_labels, (300, 240, 260, 140))
        deleted_wrap.pack(fill=BOTH, expand=True, padx=24, pady=(0, 12))
        deleted_controls = ttk.Frame(self.deleted_tab, padding=(24, 0, 24, 16)); deleted_controls.pack(fill=X)
        self.deleted_status = StringVar(value="Поиск по восстановленным трекам и альбомам из базы F_ckCensor.")
        ttk.Label(deleted_controls, textvariable=self.deleted_status, style="Status.TLabel", wraplength=840, justify=LEFT).pack(side=LEFT, fill=X, expand=True, padx=(0, 12))
        ttk.Button(deleted_controls, text="Скачать выбранный трек", command=self.download_deleted, style="Accent.TButton").pack(side=RIGHT)
        title_entry.bind("<Return>", lambda _event: self.search_deleted())
        self.deleted_candidates: list[dict] = []

        source_bar = ttk.Frame(self.sources_tab, padding=(24, 20, 24, 12)); source_bar.pack(fill=X)
        self.fallback_title = StringVar()
        self.fallback_artist = StringVar()
        self.fallback_source = StringVar(value=OTHER_SOURCE_CHOICES[0])
        ttk.Label(source_bar, text="Название").pack(side=LEFT)
        title_input = ttk.Entry(source_bar, textvariable=self.fallback_title, width=24); title_input.pack(side=LEFT, padx=(8, 12))
        ttk.Label(source_bar, text="Исполнитель").pack(side=LEFT)
        artist_input = ttk.Entry(source_bar, textvariable=self.fallback_artist, width=18); artist_input.pack(side=LEFT, padx=(8, 12))
        ttk.Label(source_bar, text="Источник").pack(side=LEFT)
        source_box = ttk.Combobox(source_bar, textvariable=self.fallback_source, values=OTHER_SOURCE_CHOICES, state="readonly", width=42)
        source_box.pack(side=LEFT, padx=(8, 10))
        ttk.Button(source_bar, text="Искать", command=self.search_sources, style="Accent.TButton").pack(side=LEFT)
        title_input.bind("<Return>", lambda _event: self.search_sources())
        artist_input.bind("<Return>", lambda _event: self.search_sources())
        legend = ttk.Frame(self.sources_tab, padding=(24, 0, 24, 12)); legend.pack(fill=X)
        ttk.Label(legend, text="Логотипы источников:", style="Muted.TLabel").pack(side=LEFT, padx=(0, 10))
        for source_key in ("spotidown", "soundcloud", "sefon", "youtube", "internet_archive"):
            icon = self._source_icon(source_key)
            if icon is not None:
                tk.Label(legend, image=icon, bg=UI_BG, bd=0).pack(side=LEFT, padx=(0, 5))
            ttk.Label(legend, text=SOURCE_LABELS[source_key], style="Muted.TLabel").pack(side=LEFT, padx=(0, 14))
        ttk.Button(legend, text="Импортировать свой файл…", command=self.import_local_file).pack(side=RIGHT)
        archive_cols = ("title", "artist", "source", "details", "identifier")
        archive_labels = ("Трек / релиз", "Исполнитель / автор", "Источник", "Детали", "ID")
        archive_wrap, self.archive_table = self._create_table(self.sources_tab, archive_cols, archive_labels, (280, 200, 110, 220, 180))
        archive_wrap.pack(fill=BOTH, expand=True, padx=24, pady=(0, 12))
        archive_controls = ttk.Frame(self.sources_tab, padding=(24, 0, 24, 16)); archive_controls.pack(fill=X)
        self.archive_status = StringVar(value="Поиск по SpotiDown, SoundCloud, YouTube и SeFon (Internet Archive — по выбору). Введи название и исполнителя.")
        ttk.Label(archive_controls, textvariable=self.archive_status, style="Status.TLabel", wraplength=880, justify=LEFT).pack(side=LEFT, fill=X, expand=True, padx=(0, 12))
        ttk.Button(archive_controls, text="Скачать выбранное", command=self.download_archive, style="Accent.TButton").pack(side=RIGHT)
        self.archive_candidates: list[dict] = []

    def _build_universal_tab(self):
        tab = self.universal_tab
        top = ttk.Frame(tab, padding=(24, 20, 24, 12)); top.pack(fill=X)
        ttk.Label(top, text="Ссылка на плейлист").pack(side=LEFT)
        self.universal_url = StringVar()
        entry = ttk.Entry(top, textvariable=self.universal_url)
        entry.pack(side=LEFT, padx=(8, 8), fill=X, expand=True)
        entry.bind("<Return>", lambda _event: self.load_universal_playlist())
        ttk.Button(top, text="Загрузить плейлист", command=self.load_universal_playlist, style="Accent.TButton").pack(side=LEFT)
        ttk.Button(top, text="Из CSV…", command=self.load_universal_csv).pack(side=LEFT, padx=(8, 0))
        ttk.Button(top, text="Вставить список…", command=self.open_text_list_dialog).pack(side=LEFT, padx=(8, 0))

        controls = ttk.Frame(tab, padding=(24, 0, 24, 8)); controls.pack(fill=X)
        ttk.Label(controls, text="Источники").pack(side=LEFT)
        self.universal_source = StringVar(value=OTHER_SOURCE_CHOICES[0])
        ttk.Combobox(
            controls, textvariable=self.universal_source, values=OTHER_SOURCE_CHOICES,
            state="readonly", width=42,
        ).pack(side=LEFT, padx=(8, 12))
        self.universal_info = StringVar(
            value="Плейлист не загружен: вставь ссылку Spotify / YouTube / SoundCloud или CSV."
        )
        ttk.Button(controls, text="Папка вывода…", command=self.choose_folder).pack(side=RIGHT, padx=(8, 0))
        ttk.Button(controls, text="Стоп", command=self.stop_universal_download).pack(side=RIGHT, padx=(8, 0))
        ttk.Button(
            controls, text="Скачать весь плейлист", command=self.download_universal_playlist,
            style="Accent.TButton",
        ).pack(side=RIGHT)

        info_row = ttk.Frame(tab, padding=(24, 0, 24, 8)); info_row.pack(fill=X)
        ttk.Label(info_row, textvariable=self.universal_info, style="Muted.TLabel").pack(side=LEFT, fill=X, expand=True)

        universal_cols = ("num", "title", "artist", "match", "source", "status")
        universal_labels = ("№", "Трек из плейлиста", "Исполнитель", "Найденная версия", "Источник", "Статус")
        universal_wrap, self.universal_table = self._create_table(
            tab, universal_cols, universal_labels, (44, 230, 150, 300, 120, 146),
        )
        universal_wrap.pack(fill=BOTH, expand=True, padx=24, pady=(0, 12))

        bottom = ttk.Frame(tab, padding=(24, 0, 24, 16)); bottom.pack(fill=X)
        self.universal_status = StringVar(
            value="Загрузи плейлист, выбери источники и нажми «Скачать весь плейлист» — треки получат номера по порядку плейлиста и соберутся в M3U8."
        )
        ttk.Label(
            bottom, textvariable=self.universal_status, style="Status.TLabel", wraplength=900, justify=LEFT,
        ).pack(side=LEFT, fill=X, expand=True, padx=(0, 12))
        self.universal_progress = ttk.Progressbar(bottom, length=200, mode="determinate", maximum=1, value=0)
        self.universal_progress.pack(side=RIGHT)

    def load_universal_playlist(self):
        value = self.universal_url.get().strip()
        if not value:
            messagebox.showinfo(
                "Плейлист",
                "Вставь ссылку на плейлист Spotify / YouTube / SoundCloud, путь к CSV/TXT или строку «Исполнитель - Название».",
            )
            return
        self.universal_status.set("Загружаю плейлист…")
        threading.Thread(target=self._universal_load_worker, args=(value,), daemon=True).start()

    def _universal_load_worker(self, value):
        try:
            name, tracks, note = load_playlist_input(value)
        except Exception as exc:
            message = str(exc)
            def report_error():
                self.universal_status.set(f"Не удалось загрузить плейлист: {message}")
                messagebox.showerror("Плейлист", message)
            self.root.after(0, report_error)
            return
        self.root.after(0, lambda: self._apply_universal_playlist(name, tracks, note))

    def _apply_universal_playlist(self, name: str, tracks: list[SourceTrack], note: str = ""):
        self._universal_playlist_name = str(name or "Плейлист").strip() or "Плейлист"
        self._universal_tracks = list(tracks)
        self.universal_table.delete(*self.universal_table.get_children())
        base_icon = self._source_icon("base")
        for i, track in enumerate(self._universal_tracks):
            self.universal_table.insert(
                "", END, iid=str(i), image=base_icon or "", tags=("even" if i % 2 == 0 else "odd",),
                values=(f"{i + 1:02d}", track.title, track.artist or "—", "", "", "Ожидает"),
            )
        self.universal_info.set(f"«{self._universal_playlist_name}» — треков: {len(self._universal_tracks)}")
        self.universal_progress.configure(maximum=max(1, len(self._universal_tracks)), value=0)
        extra = f" {note.strip()}" if note and note.strip() else ""
        self.universal_status.set(
            f"Плейлист «{self._universal_playlist_name}» загружен: {len(self._universal_tracks)} треков.{extra} "
            "Нажми «Скачать весь плейлист»."
        )

    def load_universal_csv(self):
        name = filedialog.askopenfilename(filetypes=[("CSV плейлиста", "*.csv"), ("Все файлы", "*.*")])
        if not name:
            return
        path = Path(name)
        self.universal_url.set(str(path))
        try:
            tracks, skipped = read_spotify_csv(path)
            if not tracks:
                messagebox.showinfo("Плейлист", "В CSV не нашлось треков с названием и исполнителем.")
                return
        except Exception as exc:
            messagebox.showerror("Не удалось открыть CSV", str(exc))
            return
        note = f"Пропущено строк без названия: {skipped}." if skipped else ""
        self._apply_universal_playlist(path.stem, tracks, note)

    def open_text_list_dialog(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Список треков для загрузки")
        dialog.configure(bg=UI_BG)
        dialog.transient(self.root)
        dialog.update_idletasks()
        width, height = 640, 500
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - width) // 2)
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - height) // 2)
        dialog.geometry(f"{width}x{height}+{x}+{y}")
        dialog.lift()
        dialog.focus_set()
        ttk.Label(
            dialog,
            text="Одна строка — один трек: Исполнитель - Название (номер «1.» в начале можно оставить)",
            style="Muted.TLabel", wraplength=592, justify=LEFT,
        ).pack(fill=X, padx=24, pady=(20, 12))
        name_row = ttk.Frame(dialog); name_row.pack(fill=X, padx=24, pady=(0, 12))
        ttk.Label(name_row, text="Название плейлиста").pack(side=LEFT)
        name_var = StringVar(value="Мой плейлист")
        ttk.Entry(name_row, textvariable=name_var, width=36).pack(side=LEFT, padx=(12, 0))
        text = tk.Text(
            dialog, bg=UI_FIELD, fg=UI_TEXT, insertbackground=UI_ACCENT, relief="flat",
            highlightthickness=1, highlightbackground=UI_BORDER, highlightcolor=UI_ACCENT,
            wrap="word", font=("Segoe UI", 10), padx=12, pady=10, height=10, width=40,
            selectbackground=UI_SELECT_BG, selectforeground=UI_TEXT,
        )
        text.pack(fill=BOTH, expand=True, padx=24, pady=(0, 12))

        def submit():
            try:
                name, tracks, note = parse_text_playlist(text.get("1.0", END), name_var.get().strip() or "Мой плейлист")
            except Exception as exc:
                messagebox.showerror("Список треков", str(exc), parent=dialog)
                return
            dialog.destroy()
            self._apply_universal_playlist(name, tracks, note)

        buttons = ttk.Frame(dialog); buttons.pack(fill=X, padx=24, pady=(0, 20))
        ttk.Button(buttons, text="Отмена", command=dialog.destroy).pack(side=RIGHT)
        ttk.Button(buttons, text="Загрузить список", command=submit, style="Accent.TButton").pack(side=RIGHT, padx=(0, 8))
        text.focus_set()

    def stop_universal_download(self):
        if self._universal_cancel is not None:
            self._universal_cancel.set()
            self.universal_status.set("Останавливаю загрузку после текущего трека…")

    def download_universal_playlist(self):
        if self._universal_busy:
            messagebox.showinfo("Плейлист", "Загрузка плейлиста уже идёт.")
            return
        if not self._universal_tracks:
            messagebox.showinfo("Плейлист", "Сначала загрузи плейлист из ссылки, CSV или текстового списка.")
            return
        sources = parse_source_choice(self.universal_source.get())
        if not sources:
            messagebox.showinfo("Плейлист", "Выбери хотя бы один источник.")
            return
        self._universal_busy = True
        self._universal_cancel = threading.Event()
        for i, track in enumerate(self._universal_tracks):
            self._universal_set_row(i, status="Ожидает", match="", source="")
        self.universal_progress.configure(maximum=max(1, len(self._universal_tracks)), value=0)
        self.universal_status.set(
            f"Начинаю загрузку «{self._universal_playlist_name}» ({len(self._universal_tracks)} треков)…"
        )
        threading.Thread(
            target=self._universal_download_worker,
            args=(list(self._universal_tracks), sources, self._universal_playlist_name, self._universal_cancel),
            daemon=True,
        ).start()

    def _universal_set_row(self, index: int, **fields):
        def apply():
            iid = str(index)
            if not self.universal_table.exists(iid):
                return
            columns = ("num", "title", "artist", "match", "source", "status")
            values = list(self.universal_table.item(iid, "values"))
            for key, value in fields.items():
                if key == "source_key":
                    if value:
                        icon = self._source_icon(value)
                        if icon is not None:
                            self.universal_table.item(iid, image=icon)
                    continue
                if key in columns:
                    values[columns.index(key)] = value
            self.universal_table.item(iid, values=values)
        self.root.after(0, apply)

    def _universal_download_worker(self, tracks, sources, playlist_name, cancel):
        playlist_name = playlist_name or "Плейлист"
        folder = self.output / safe_name(playlist_name)[:100]
        total = len(tracks)
        rows: list[dict] = []
        downloaded = failed = cancelled_count = tag_failures = cover_failures = 0
        try:
            folder.mkdir(parents=True, exist_ok=True)
            for index, src in enumerate(tracks):
                number = index + 1
                row = {"num": number, "src": src, "cand": None, "status": "остановлено", "file": "", "duration": 0}
                if cancel.is_set():
                    cancelled_count += 1
                    self._universal_set_row(index, status="Остановлено")
                else:
                    self._universal_set_row(index, status="Ищу…", match="", source="")
                    self.root.after(0, lambda n=number, t=src.title: self.universal_status.set(
                        f"Плейлист «{playlist_name}»: {n}/{total} — ищу «{t}»…"
                    ))
                    candidates, _source_errors = search_sources_for_playlist(src.title, src.artist, sources)
                    if cancel.is_set():
                        cancelled_count += 1
                        self._universal_set_row(index, status="Остановлено")
                    else:
                        ranked = rank_playlist_candidates(src, candidates)
                        if not ranked:
                            failed += 1
                            row["status"] = "не найдено"
                            self._universal_set_row(index, status="Не найдено")
                        else:
                            file_artist = safe_name(src.artist or str(ranked[0][0].get("artist") or ""))[:60]
                            file_title = safe_name(src.title)[:100]
                            dest = folder / f"{number:02d} - {file_artist} - {file_title}.mp3"
                            last_error = ""
                            for cand, _score in ranked:
                                if cancel.is_set():
                                    break
                                row["cand"] = cand
                                cand_title = str(cand.get("title") or src.title)
                                cand_artist = str(cand.get("artist") or src.artist)
                                source_key = str(cand.get("source") or "")
                                source_label = str(cand.get("source_label") or SOURCE_LABELS.get(source_key, source_key))
                                match_label = f"{cand_artist} — {cand_title}" if cand_artist else cand_title
                                self._universal_set_row(
                                    index, status="Скачивается…", match=match_label, source=source_label, source_key=source_key,
                                )
                                self.root.after(0, lambda n=number, t=src.title, label=source_label: self.universal_status.set(
                                    f"Плейлист «{playlist_name}»: {n}/{total} — скачиваю «{t}» ({label})…"
                                ))
                                try:
                                    download_candidate_to_mp3(cand, dest)
                                    tagged, cover_error = tag_downloaded_track(src, cand, dest)
                                    if not tagged:
                                        tag_failures += 1
                                    if cover_error:
                                        cover_failures += 1
                                    downloaded += 1
                                    row.update({
                                        "status": "готово",
                                        "file": dest.name,
                                        "duration": candidate_duration_seconds(cand) or int(src.duration_ms or 0) // 1000,
                                    })
                                    row.pop("error", None)
                                    self._universal_set_row(index, status="Готово")
                                    break
                                except Exception as exc:
                                    last_error = str(exc)[:220]
                            if row["status"] != "готово":
                                if cancel.is_set():
                                    cancelled_count += 1
                                    row["status"] = "остановлено"
                                    self._universal_set_row(index, status="Остановлено")
                                else:
                                    failed += 1
                                    row["status"] = "ошибка"
                                    row["error"] = last_error
                                    self._universal_set_row(index, status="Ошибка")
                rows.append(row)
                self.root.after(0, lambda n=index + 1: self.universal_progress.configure(value=n))

            playlist_file = folder / f"{safe_name(playlist_name[:80])} [{WATERMARK}].m3u8"
            lines = ["#EXTM3U", f"#PLAYLIST:{playlist_name}"]
            for row in rows:
                if row["status"] != "готово":
                    continue
                src = row["src"]
                display = f"{src.artist} — {src.title}" if src.artist else src.title
                lines.append(f"#EXTINF:{row['duration'] or -1},{display}")
                lines.append(row["file"])
            playlist_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

            csv_file = folder / f"Порядок плейлиста [{WATERMARK}].csv"
            with csv_file.open("w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow([
                    "Position", "Playlist title", "Playlist artist", "Found title", "Found artist",
                    "Source", "Status", "Duration (s)", "File", "Note",
                ])
                for row in rows:
                    cand = row.get("cand") or {}
                    writer.writerow([
                        row["num"], row["src"].title, row["src"].artist,
                        cand.get("title", ""), cand.get("artist", ""),
                        cand.get("source_label") or cand.get("source", ""),
                        row["status"], row["duration"], row["file"], row.get("error", ""),
                    ])
            summary = {
                "downloaded": downloaded, "failed": failed, "total": total, "cancelled_count": cancelled_count,
                "cancelled": cancel.is_set(), "folder": folder, "playlist": playlist_file, "csv": csv_file,
                "tag_failures": tag_failures, "cover_failures": cover_failures, "rows": rows,
            }
            self.root.after(0, lambda: self._universal_done(summary))
        except Exception as exc:
            message = str(exc)
            def report_error():
                self._universal_busy = False
                self._universal_cancel = None
                self.universal_status.set(f"Ошибка загрузки плейлиста: {message}")
                messagebox.showerror("Плейлист", message)
            self.root.after(0, report_error)

    def _universal_done(self, summary):
        self._universal_busy = False
        self._universal_cancel = None
        downloaded, total = summary["downloaded"], summary["total"]
        head = "Загрузка остановлена" if summary["cancelled"] else "Готово"
        self.universal_status.set(
            f"{head}: скачано {downloaded} из {total} треков; плейлист сохранён: {summary['playlist']}"
        )
        self.universal_progress.configure(value=max(0, total - summary["cancelled_count"]))
        missing = []
        for row in summary["rows"]:
            if row["status"] == "готово":
                continue
            detail = f" ({row['status']}{': ' + row['error'] if row.get('error') else ''})"
            missing.append(f"• {row['num']:02d}. {row['src'].artist + ' — ' if row['src'].artist else ''}{row['src'].title}{detail}")
        note = (
            f"{head}: скачано {downloaded} из {total} треков.\n"
            f"Папка: {summary['folder']}\n"
            f"Плейлист: {summary['playlist'].name}\n"
            f"Порядок и статусы: {summary['csv'].name}"
        )
        if missing:
            note += "\n\nНе скачано:\n" + "\n".join(missing[:10])
            if len(missing) > 10:
                note += f"\n…и ещё {len(missing) - 10}"
        if summary["tag_failures"]:
            note += f"\n\nТеги не удалось обновить у {summary['tag_failures']} файлов."
        if summary["cover_failures"]:
            note += f"\nОбложки не удалось добавить у {summary['cover_failures']} файлов."
        note += "\n\nОткрыть папку плейлиста?"
        if messagebox.askyesno("Плейлист", note):
            os.startfile(summary["folder"])

    def _build_header(self, root: Tk) -> None:
        self._header_logo = build_app_badge(40)
        header = tk.Canvas(root, height=80, bg=UI_SURFACE, highlightthickness=0, bd=0)
        header.pack(fill=X)
        self._header_canvas = header
        header.bind("<Configure>", self._draw_header)
        self._draw_header()

    def _draw_header(self, event=None) -> None:
        canvas = self._header_canvas
        width = max(860, int(getattr(event, "width", 0) or canvas.winfo_width() or 1240))
        height = 80
        canvas.delete("all")
        canvas.create_rectangle(0, 0, width, height, fill=UI_SURFACE, outline=UI_SURFACE, tags="bg")
        canvas.create_rectangle(0, height - 1, width, height, fill=UI_BORDER, outline=UI_BORDER, tags="bg")
        cy = height // 2
        if self._header_logo is not None:
            canvas.create_image(24, cy, anchor="w", image=self._header_logo, tags="fg")
            text_x = 24 + 40 + 16
        else:
            canvas.create_rectangle(24, cy - 18, 60, cy + 18, fill=UI_ACCENT, outline=UI_ACCENT, tags="fg")
            text_x = 24 + 36 + 16
        canvas.create_text(text_x, cy - 9, anchor="w", text="Нахуй цензуру Спотик", fill=UI_TEXT, font=("Georgia", 20), tags="fg")
        canvas.create_text(text_x + 1, cy + 16, anchor="w", text="Локальные замены для Spotify", fill=UI_MUTED, font=("Segoe UI", 9), tags="fg")
        canvas.create_text(width - 24, cy - 9, anchor="e", text=WATERMARK, fill=UI_TEXT_DIM, font=("Segoe UI", 9), tags="fg")
        canvas.create_text(width - 24, cy + 11, anchor="e", text="MP3 · M3U8 · обложки с логотипом", fill=UI_MUTED, font=("Segoe UI", 9), tags="fg")

    def _build_footer(self, root: Tk) -> None:
        footer = tk.Frame(root, bg=UI_SURFACE)
        footer.pack(side=BOTTOM, fill=X)
        tk.Frame(footer, bg=UI_BORDER, height=1).pack(fill=X)
        inner = tk.Frame(footer, bg=UI_SURFACE)
        inner.pack(fill=X, padx=24, pady=8)
        tk.Label(inner, text="Нахуй цензуру Спотик", bg=UI_SURFACE, fg=UI_MUTED, font=("Segoe UI", 9)).pack(side=LEFT)
        tk.Label(inner, text="SpotiDown · SoundCloud · SeFon · YouTube · Internet Archive", bg=UI_SURFACE, fg=UI_MUTED, font=("Segoe UI", 9)).pack(side=RIGHT)

    def _create_table(self, parent, columns, labels, widths):
        wrapper = ttk.Frame(parent)
        tree = ttk.Treeview(wrapper, columns=columns, show="tree headings", selectmode="browse", height=6)
        tree.heading("#0", text="", anchor="center")
        tree.column("#0", width=44, minwidth=44, stretch=False, anchor="center")
        for col, label, width in zip(columns, labels, widths):
            tree.heading(col, text=label, anchor="w")
            tree.column(col, width=width, minwidth=70, anchor="w", stretch=True)
        tree.tag_configure("even", background=UI_ROW_EVEN)
        tree.tag_configure("odd", background=UI_ROW_ODD)
        scroll = ttk.Scrollbar(wrapper, orient="vertical", command=tree.yview, style="Vertical.TScrollbar")
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side=LEFT, fill=BOTH, expand=True)
        scroll.pack(side=RIGHT, fill=Y)
        return wrapper, tree

    def _source_icon(self, source: str):
        key = source if source in SOURCE_ICON_KEYS else "base"
        if key not in self._source_icon_cache:
            try:
                self._source_icon_cache[key] = build_source_icon(key, 22)
            except Exception:
                self._source_icon_cache[key] = None
        return self._source_icon_cache[key]

    def open_csv(self):
        name = filedialog.askopenfilename(filetypes=[("CSV плейлиста", "*.csv"), ("Все файлы", "*.*")])
        if not name: return
        try:
            self.tracks, self.skipped_rows = read_spotify_csv(Path(name))
            self.status.set("Загружаю базу и ищу варианты…")
            threading.Thread(target=self._match_worker, daemon=True).start()
        except Exception as e: messagebox.showerror("Не удалось открыть CSV", str(e))

    def _match_worker(self):
        try:
            # The current F_ckCensor feeds from FkCensorData; merge its upstream
            # FckCensorData list too so metadata absent from one index can be filled
            # from the other, while keeping the actual audio URL attached by ID.
            parsed = [parse_db(json.loads(fetch(url, MAX_DB_BYTES))) for url in DB_URLS]
            merged = {}
            all_catalog = {}
            for audio_items, catalog_items in parsed:
                for item in audio_items:
                    if item["id"] not in merged:
                        merged[item["id"]] = item
                    else:
                        for key in ("title", "artist", "album", "isrc", "durationMs"):
                            if not merged[item["id"]].get(key) and item.get(key):
                                merged[item["id"]][key] = item[key]
                for item in catalog_items:
                    if item["id"] not in all_catalog:
                        all_catalog[item["id"]] = item
                    else:
                        for key in ("title", "artist", "album", "isrc", "durationMs"):
                            if not all_catalog[item["id"]].get(key) and item.get(key):
                                all_catalog[item["id"]][key] = item[key]
            for tid, item in merged.items():
                meta = all_catalog.get(tid, {})
                for key in ("title", "artist", "album", "isrc", "durationMs"):
                    if not item.get(key) and meta.get(key):
                        item[key] = meta[key]
            db = list(merged.values())
            audio_by_id = {item["id"]: item for item in db}
            self.catalog = list(all_catalog.values())
            for item in self.catalog:
                if not item.get("url") and item["id"] in audio_by_id:
                    item["url"] = audio_by_id[item["id"]]["url"]
            by_id = {item["id"]: item for item in db}
            matches = [(t, *best_match(t, db)) for t in self.tracks]
            unresolved = [i for i, (_, candidate, _) in enumerate(matches) if candidate is None]
            cache = {}
            try:
                cache = json.loads(self.catalog_cache_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
            searched = errors = consecutive_errors = 0
            last_error = ""
            for i in unresolved:
                if self.tracks[i].uri.startswith("spotify:local:"):
                    continue
                candidate, score = known_match(self.tracks[i], by_id)
                if candidate:
                    matches[i] = (self.tracks[i], candidate, score)
                    continue
                source = self.tracks[i]
                cache_key = f"{norm(source.title)}|{norm(source.artist)}"
                cached = cache.get(cache_key)
                if isinstance(cached, dict) and cached.get("id"):
                    item = by_id.get(str(cached.get("id", "")))
                    if item:
                        cached_candidate = {**item, "title": cached.get("title", ""), "artist": cached.get("artist", "")}
                        cached_score = best_match(source, [cached_candidate])[1]
                        if cached_score:
                            matches[i] = (source, cached_candidate, cached_score)
                        continue
                if isinstance(cached, dict) and cached.get("not_found_at") and time.time() - cached["not_found_at"] < 24 * 60 * 60:
                    continue
                cache.pop(cache_key, None)
                self.root.after(0, lambda n=searched, total=len(unresolved): self.status.set(f"Сверяю с каталогом для поиска ID… {n}/{total}"))
                try:
                    candidate, score = yandex_match(source, by_id)
                    searched += 1
                    consecutive_errors = 0
                    if candidate:
                        matches[i] = (source, candidate, score)
                        cache[cache_key] = {"id": candidate["id"], "title": candidate["title"], "artist": candidate["artist"]}
                    else:
                        cache[cache_key] = {"not_found_at": time.time()}
                except Exception as exc:
                    errors += 1
                    consecutive_errors += 1
                    last_error = str(exc)
                    time.sleep(0.75)
                    if consecutive_errors >= 3:
                        break
                else:
                    time.sleep(0.25)
            try:
                self.catalog_cache_file.parent.mkdir(parents=True, exist_ok=True)
                self.catalog_cache_file.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
            note = f"Каталог проверен: {searched}; ошибок: {errors}." + (f" Последняя ошибка: {last_error}" if last_error else "")
            if self.skipped_rows:
                note += f" Пропущено строк без названия: {self.skipped_rows}."
            status_cache = {}
            try:
                status_cache = json.loads(self.spotify_cache_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
            spotify_status = {}
            check_tracks = {src.uri: src for src in self.tracks if src.uri.startswith("spotify:track:")}
            for n, (uri, src) in enumerate(check_tracks.items(), 1):
                cache_key = f"{uri}|{src.explicit}"
                cached_status = status_cache.get(cache_key)
                if isinstance(cached_status, dict) and time.time() - cached_status.get("checked_at", 0) < 24 * 60 * 60:
                    spotify_status[uri] = cached_status.get("status", "Статус Spotify неизвестен")
                else:
                    spotify_status[uri] = check_spotify_status(src)
                    if spotify_status[uri].startswith(("Карточка Spotify есть", "Карточка Spotify не найдена")):
                        status_cache[cache_key] = {"status": spotify_status[uri], "checked_at": time.time()}
                    time.sleep(0.18)
                if n % 10 == 0 or n == len(check_tracks):
                    self.root.after(0, lambda n=n, total=len(check_tracks): self.status.set(f"Проверяю треки Spotify: {n}/{total}…"))
            try:
                self.spotify_cache_file.parent.mkdir(parents=True, exist_ok=True)
                self.spotify_cache_file.write_text(json.dumps(status_cache, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
            self.spotify_status = spotify_status
            self.root.after(0, lambda: self._show_matches(db, matches, note))
        except Exception as e:
            self.root.after(0, lambda: (self.status.set("Ошибка загрузки базы"), messagebox.showerror("Ошибка", str(e))))

    def _show_matches(self, db, matches, note=""):
        self.db, self.matches = db, matches
        self.table.delete(*self.table.get_children()); self.selected.clear()
        base_icon = self._source_icon("base")
        for i, (src, cand, score) in enumerate(matches):
            var = BooleanVar(value=False); self.selected[i] = var
            missing_label = "Локальный трек — оставить" if src.uri.startswith("spotify:local:") else "Нет соответствия по базе"
            self.table.insert("", END, iid=str(i), image=base_icon or "", tags=("even" if i % 2 == 0 else "odd",), values=("☐" if cand else "—", src.title, src.artist or "(без исполнителя)", cand["title"] if cand else missing_label, cand["artist"] if cand else "", f"{score:.0%}" if cand else "", self.spotify_status.get(src.uri, "Локальный файл" if src.uri.startswith("spotify:local:") else "—")))
        found = sum(c is not None for _, c, _ in matches)
        csv_note = self._write_suggestions_csv()
        note += f" {csv_note}"
        self.status.set(f"Найдено замен: {found} из {len(matches)}. {note} Отметь нужные строки двойным щелчком.")
        self.table.bind("<Double-1>", self.toggle)

    def _write_suggestions_csv(self):
        if not hasattr(self, "matches") or not self.matches:
            return ""
        try:
            self.output.mkdir(parents=True, exist_ok=True)
            self.suggestions_file = self.output / f"Предложенные замены [{WATERMARK}].csv"
            with self.suggestions_file.open("w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["Position", "Selected", "Spotify title", "Spotify artist", "Spotify URI", "Spotify check", "Explicit flag", "Suggested replacement", "Replacement artist", "Yandex ID", "Match", "Local file"])
                for i, (src, candidate, score) in enumerate(self.matches):
                    writer.writerow([
                        i + 1, bool(candidate and self.selected[i].get()), src.title, src.artist, src.uri,
                        self.spotify_status.get(src.uri, ""),
                        "true" if src.explicit is True else "false" if src.explicit is False else "unknown",
                        candidate.get("title", "") if candidate else "", candidate.get("artist", "") if candidate else "",
                        candidate.get("id", "") if candidate else "", f"{score:.0%}" if candidate else "", "",
                    ])
            return f"CSV обновлён: {self.suggestions_file.name}."
        except OSError as exc:
            return f"Не удалось записать CSV: {exc}."

    def open_suggestions_csv(self):
        if not self.suggestions_file.exists():
            messagebox.showinfo("CSV ещё не создан", "Сначала открой CSV плейлиста и дождись завершения поиска.")
            return
        os.startfile(self.suggestions_file)

    def search_deleted(self):
        title, artist = self.deleted_title.get().strip(), self.deleted_artist.get().strip()
        if not title and not artist:
            messagebox.showinfo("Поиск удалённого трека", "Введи название или исполнителя.")
            return
        self.deleted_status.set("Ищу в метаданных баз F_ckCensor…")
        threading.Thread(target=self._search_deleted_worker, args=(title, artist), daemon=True).start()

    def _search_deleted_worker(self, title, artist):
        try:
            if not self.catalog:
                parsed = [parse_db(json.loads(fetch(url, MAX_DB_BYTES))) for url in DB_URLS]
                catalog_by_id = {}
                for _audio, catalog in parsed:
                    for item in catalog:
                        if item["id"] not in catalog_by_id:
                            catalog_by_id[item["id"]] = item
                        else:
                            for key in ("title", "artist", "album"):
                                if not catalog_by_id[item["id"]].get(key) and item.get(key):
                                    catalog_by_id[item["id"]][key] = item[key]
                audio_by_id = {item["id"]: item for part in parsed for item in part[0]}
                self.catalog = list(catalog_by_id.values())
                self.db = list(audio_by_id.values())
                for item in self.catalog:
                    if not item.get("url") and item["id"] in audio_by_id:
                        item["url"] = audio_by_id[item["id"]]["url"]

            st, sa = search_norm(title), norm(artist)
            results = []
            for item in self.catalog:
                if not item.get("title"):
                    continue
                title_score = difflib.SequenceMatcher(None, st, search_norm(item["title"])).ratio() if st else 0
                artist_score = difflib.SequenceMatcher(None, sa, norm(item.get("artist", ""))).ratio() if sa else 1
                if (not st or title_score >= .58) and (not sa or artist_score >= .48):
                    score = title_score * .72 + artist_score * .28
                    results.append((score, item))
            results.sort(key=lambda pair: pair[0], reverse=True)
            scored = {item["id"]: (item, score) for score, item in results[:80]}
            # Also search the catalog by title and artist, then intersect with IDs
            # that have audio in one of the F_ckCensor indexes.
            audio_by_id = {item["id"]: item for item in self.db}
            for item, score in yandex_search_candidates(title, artist, audio_by_id):
                if item["id"] not in scored or score > scored[item["id"]][1]:
                    scored[item["id"]] = (item, score)
            candidates = [item for item, _score in sorted(scored.values(), key=lambda pair: pair[1], reverse=True)[:80]]
            self.root.after(0, lambda: self._show_deleted_results(candidates, title, artist))
        except Exception as exc:
            message = str(exc)
            self.root.after(0, lambda: self.deleted_status.set(f"Ошибка поиска: {message}"))

    def _show_deleted_results(self, candidates, title, artist):
        self.deleted_candidates = candidates
        self.deleted_table.delete(*self.deleted_table.get_children())
        base_icon = self._source_icon("base")
        for i, item in enumerate(candidates):
            availability = "Есть аудио" if item.get("url") else "Только метаданные"
            self.deleted_table.insert("", END, iid=str(i), image=base_icon or "", tags=("even" if i % 2 == 0 else "odd",), values=(item.get("title", ""), item.get("artist", ""), item.get("album", ""), availability))
        if candidates:
            with_audio = sum(bool(item.get("url")) for item in candidates)
            self.deleted_status.set(f"Найдено записей: {len(candidates)}, с аудио в базе: {with_audio}. Запрос: {artist} — {title}")
        else:
            self.deleted_status.set(f"В индексах F_ckCensor не нашёлся трек «{title}» — «{artist}». Попробуй другое написание.")

    def download_deleted(self):
        selected = self.deleted_table.selection()
        if not selected:
            messagebox.showinfo("Выбери трек", "Сначала выбери строку из результатов поиска.")
            return
        item = self.deleted_candidates[int(selected[0])]
        if not item.get("url"):
            messagebox.showinfo("Аудио не найдено", "В базе есть запись о треке, но самого аудиофайла для него нет.")
            return
        source = SourceTrack(item.get("title", ""), item.get("artist", ""), item.get("album", ""))
        self.status.set("Скачиваю восстановленный трек…")
        threading.Thread(target=self._download_worker, args=([(0, source, item, 1.0)], False), daemon=True).start()

    def search_sources(self):
        title, artist = self.fallback_title.get().strip(), self.fallback_artist.get().strip()
        if not title and not artist:
            messagebox.showinfo("Поиск по источникам", "Введи название песни или исполнителя.")
            return
        choice = self.fallback_source.get()
        names = ", ".join(SOURCE_LABELS[source] for source in parse_source_choice(choice))
        self.archive_status.set(f"Ищу: {names}…")
        self.archive_table.delete(*self.archive_table.get_children())
        self.archive_candidates = []
        threading.Thread(target=self._search_sources_worker, args=(title, artist, choice), daemon=True).start()

    def _search_sources_worker(self, title, artist, choice):
        sources = parse_source_choice(choice)
        found_by_source: dict[str, list[dict]] = {}
        notes: list[tuple[str, int, str]] = [("", 0, "") for _ in sources]
        with ThreadPoolExecutor(max_workers=max(1, len(sources))) as pool:
            future_map = {pool.submit(SOURCE_SEARCHERS[source], title, artist): (index, source) for index, source in enumerate(sources)}
            for future in as_completed(future_map):
                index, source = future_map[future]
                label = SOURCE_LABELS[source]
                try:
                    found = future.result()
                except Exception as exc:
                    notes[index] = (label, 0, friendly_source_error(exc))
                else:
                    found_by_source[source] = found
                    notes[index] = (label, len(found), "")
        results = [item for source in sources for item in found_by_source.get(source, [])]
        self.root.after(0, lambda: self._show_archive_results(results, title, artist, notes))

    def import_local_file(self):
        filename = filedialog.askopenfilename(filetypes=[("Аудиофайлы", "*.mp3 *.m4a *.aac *.ogg *.flac *.wav"), ("Все файлы", "*.*")])
        if not filename:
            return
        path = Path(filename)
        name = path.stem
        title, artist = name, ""
        if " - " in name:
            artist, title = (part.strip() for part in name.split(" - ", 1))
        title = self.fallback_title.get().strip() or title
        artist = self.fallback_artist.get().strip() or artist
        self.archive_status.set("Импортирую выбранный локальный файл…")
        threading.Thread(target=self._import_local_worker, args=(path, title, artist), daemon=True).start()

    def _import_local_worker(self, source_path, title, artist):
        try:
            self.output.mkdir(parents=True, exist_ok=True)
            track = {"title": title, "artist": artist, "album": "Локальная замена"}
            dest = self.output / f"{safe_name(artist)} - {safe_name(title)}.mp3"
            with source_path.open("rb") as source_file:
                extension = audio_extension(source_file.read(16))
            if extension == ".mp3":
                if source_path.resolve() != dest.resolve():
                    shutil.copy2(source_path, dest)
            else:
                ffmpeg = FFMPEG or shutil.which("ffmpeg")
                if not ffmpeg:
                    raise RuntimeError("Для локальной конвертации в MP3 нужен FFmpeg.")
                temp = dest.with_name(dest.stem + ".convert.mp3")
                result = subprocess.run(
                    [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(source_path),
                     "-vn", "-map_metadata", "-1", "-codec:a", "libmp3lame", "-q:a", "2", str(temp)],
                    capture_output=True, text=True, timeout=180,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if result.returncode or not temp.exists() or not temp.stat().st_size:
                    temp.unlink(missing_ok=True)
                    raise RuntimeError(result.stderr.strip()[-800:] or "Не удалось преобразовать файл в MP3.")
                os.replace(temp, dest)
            cover_data = None
            if MutagenFile is not None:
                try:
                    original = MutagenFile(source_path)
                    pictures = list(getattr(original, "pictures", []) or [])
                    if not pictures and getattr(original, "tags", None):
                        pictures = [tag for tag in original.tags.values() if hasattr(tag, "data") and hasattr(tag, "mime")]
                    if pictures:
                        cover_data = make_branded_cover(pictures[0].data)
                except Exception:
                    cover_data = None
            if not cover_data:
                try:
                    cover_data = track_cover_bytes(SourceTrack(title, artist), track)
                except Exception:
                    cover_data = None
            tag_audio_file(dest, track, cover_data)
            playlist = self.output / f"Локальные замены [{WATERMARK}].m3u8"
            playlist_rows = playlist.read_text(encoding="utf-8").splitlines() if playlist.exists() else ["#EXTM3U"]
            if dest.name not in playlist_rows:
                playlist_rows.append(dest.name)
            playlist.write_text("\n".join(playlist_rows) + "\n", encoding="utf-8")
            manifest = self.output / "Импортированные локальные треки.csv"
            write_header = not manifest.exists() or manifest.stat().st_size == 0
            with manifest.open("a", encoding="utf-8-sig" if write_header else "utf-8", newline="") as f:
                writer = csv.writer(f)
                if write_header:
                    writer.writerow(["Title", "Artist", "Local file", "Watermark"])
                writer.writerow([title, artist, str(dest), WATERMARK])
            self.root.after(0, lambda: self.archive_status.set(f"Импортирован: {dest.name}. MP3 и локальный плейлист сохранены."))
        except Exception as exc:
            message = str(exc)
            self.root.after(0, lambda: self.archive_status.set(f"Не удалось импортировать файл: {message}"))

    def _show_archive_results(self, candidates, title, artist, notes=None):
        candidates = rank_search_candidates(title, artist, candidates)
        self.archive_candidates = candidates
        self.archive_table.delete(*self.archive_table.get_children())
        for i, item in enumerate(candidates):
            icon = self._source_icon(str(item.get("source") or "base"))
            self.archive_table.insert("", END, iid=str(i), image=icon or "", tags=("even" if i % 2 == 0 else "odd",), values=(
                item.get("title", ""), item.get("artist", ""),
                item.get("source_label") or SOURCE_LABELS.get(item.get("source", ""), "База"),
                item.get("details") or item.get("license", ""), item.get("id", ""),
            ))
        summary = "; ".join(
            f"{label}: {count}" if not error else f"{label}: ошибка — {error}"
            for label, count, error in (notes or [])
        )
        query_text = f"{artist} — {title}" if artist else title
        if candidates:
            text = f"Найдено: {len(candidates)}."
            if summary:
                text += f" {summary}."
            text += f" Запрос: {query_text}. Выбери строку и нажми «Скачать выбранное»."
        else:
            text = "Ничего не найдено."
            if summary:
                text += f" {summary}."
            text += f" Запрос: {query_text}. Проверь написание или выбери другой источник."
        self.archive_status.set(text)

    def download_archive(self):
        selection = self.archive_table.selection()
        if not selection:
            messagebox.showinfo("Выбери аудио", "Сначала выбери запись из результатов поиска.")
            return
        item = self.archive_candidates[int(selection[0])]
        source = SourceTrack(item["title"], item["artist"], item.get("album", ""))
        self.archive_status.set(f"Скачиваю выбранный трек ({item.get('source_label') or 'база'})…")
        threading.Thread(target=self._download_worker, args=([(0, source, item, 1.0)], False), daemon=True).start()

    def toggle(self, event):
        item = self.table.identify_row(event.y)
        if not item: return
        i = int(item)
        if self.matches[i][1] is None: return
        self.selected[i].set(not self.selected[i].get())
        values = list(self.table.item(item, "values")); values[0] = "☑" if self.selected[i].get() else "☐"; self.table.item(item, values=values)
        self._write_suggestions_csv()

    def select_all(self):
        for i, (_, c, _) in enumerate(self.matches):
            if c: self.selected[i].set(True); vals = list(self.table.item(str(i), "values")); vals[0] = "☑"; self.table.item(str(i), values=vals)
        self._write_suggestions_csv()

    def clear_all(self):
        for i in self.selected:
            self.selected[i].set(False); vals = list(self.table.item(str(i), "values")); vals[0] = "☐" if self.matches[i][1] else "—"; self.table.item(str(i), values=vals)
        self._write_suggestions_csv()

    def choose_folder(self):
        p = filedialog.askdirectory(initialdir=str(self.output.parent))
        if p:
            self.output = Path(p)
            self.suggestions_file = self.output / f"Предложенные замены [{WATERMARK}].csv"
            csv_note = self._write_suggestions_csv()
            self.status.set(f"Папка вывода: {self.output}. {csv_note}")
            if hasattr(self, "universal_status"):
                self.universal_status.set(f"Папка вывода: {self.output}")

    def download(self):
        chosen = [(i, t, c, s) for i, (t, c, s) in enumerate(self.matches) if c and self.selected[i].get()]
        if not chosen: messagebox.showinfo("Нет выбранных замен", "Отметь найденные треки двойным щелчком."); return
        self.status.set("Скачиваю выбранные замены…")
        threading.Thread(target=self._download_worker, args=(chosen,), daemon=True).start()

    def _download_worker(self, chosen, create_playlist_copy=True):
        try:
            self.output.mkdir(parents=True, exist_ok=True)
            files, report, tag_failures, cover_failures = [], [], 0, 0
            cover_errors: list[str] = []
            local_by_position = {}
            for position, src, cand, _ in chosen:
                # Output a Spotify-friendly MP3 even when the source asset is AAC/M4A.
                stem = f"{safe_name(cand['artist'])} - {safe_name(cand['title'])}"
                dest = self.output / (stem + ".mp3")
                download_candidate_to_mp3(cand, dest)
                tagged, cover_error = tag_downloaded_track(src, cand, dest)
                if cover_error:
                    cover_failures += 1
                    cover_errors.append(f"{cand.get('title', '')}: {cover_error}")
                if not tagged:
                    tag_failures += 1
                files.append(dest)
                report.append((src.title, src.artist, cand["title"], cand["artist"], str(dest)))
                local_by_position[position] = dest
            playlist = self.output / f"Локальные замены [{WATERMARK}].m3u8"
            playlist_rows = playlist.read_text(encoding="utf-8").splitlines() if playlist.exists() else ["#EXTM3U"]
            for audio_file in files:
                if audio_file.name not in playlist_rows:
                    playlist_rows.append(audio_file.name)
            playlist.write_text("\n".join(playlist_rows) + "\n", encoding="utf-8")
            report_file = self.output / "replacements.csv"
            write_header = create_playlist_copy or not report_file.exists() or report_file.stat().st_size == 0
            mode = "w" if create_playlist_copy else "a"
            encoding = "utf-8-sig" if write_header else "utf-8"
            with report_file.open(mode, encoding=encoding, newline="") as f:
                w = csv.writer(f)
                if write_header:
                    w.writerow(["Spotify title", "Spotify artist", "Local replacement", "Replacement artist", "Local file"])
                w.writerows(report)
            if create_playlist_copy:
                copy_file = self.output / f"Копия плейлиста [{WATERMARK}].csv"
                with copy_file.open("w", encoding="utf-8-sig", newline="") as f:
                    w = csv.writer(f)
                    w.writerow(["Position", "Track title", "Artist", "Spotify URI", "Local replacement file", "Watermark"])
                    for i, src in enumerate(self.tracks):
                        replacement = local_by_position.get(i)
                        if replacement:
                            cand = self.matches[i][1]
                            w.writerow([i + 1, cand["title"], cand["artist"], src.uri, str(replacement), WATERMARK])
                        else:
                            w.writerow([i + 1, src.title, src.artist, src.uri, "", ""])
            self.root.after(0, lambda: self._done(len(files), playlist, tag_failures, create_playlist_copy, cover_failures, cover_errors))
        except Exception as e:
            message = str(e)

            def report_error():
                self.status.set("Ошибка при подготовке файлов")
                if not create_playlist_copy:
                    self.archive_status.set(f"Не удалось скачать: {message}")
                messagebox.showerror("Ошибка", message)

            self.root.after(0, report_error)

    def _done(self, count, playlist, tag_failures=0, create_playlist_copy=True, cover_failures=0, cover_errors=None):
        self.status.set(f"Готово: файлов {count}; папка {self.output}")
        if not create_playlist_copy:
            self.archive_status.set(f"Готово: файл сохранён в {self.output}")
        note = f"Подготовлено локальных файлов: {count}\nM3U: {playlist}"
        if create_playlist_copy:
            note += f"\nCSV-копия с полным порядком треков: Копия плейлиста [{WATERMARK}].csv"
        if tag_failures:
            note += f"\nТеги не удалось обновить у {tag_failures} файлов (Mutagen не установлен или формат не поддержан)."
        if cover_failures:
            note += f"\nОбложки не удалось добавить у {cover_failures} файлов."
            for detail in (cover_errors or [])[:4]:
                note += f"\n• {detail}"
        note += "\n\nОткрыть папку?"
        if messagebox.askyesno("Готово", note):
            os.startfile(self.output)


def run_self_test() -> int:
    """Headless smoke test of bundled dependencies (used by builds and CI)."""
    global _cover_mark_index
    import sys

    lines: list[str] = []
    ok = True
    try:
        import yt_dlp  # noqa: F401
        lines.append(f"yt_dlp: ok ({getattr(yt_dlp.version, '__version__', '?')})")
    except Exception as exc:
        ok = False
        lines.append(f"yt_dlp: FAIL ({exc})")
    try:
        import mutagen  # noqa: F401
        from mutagen.id3 import APIC  # noqa: F401
        lines.append("mutagen: ok")
    except Exception as exc:
        ok = False
        lines.append(f"mutagen: FAIL ({exc})")
    try:
        _cover_mark_index = 0
        order = [next_cover_mark_style() for _ in range(4)]
        if order != ["torn_corner", "emboss", "torn_corner", "emboss"]:
            raise RuntimeError(f"unexpected cover style order: {order}")
        lines.append("cover styles: ok (torn_corner, emboss, ...)")
    except Exception as exc:
        ok = False
        lines.append(f"cover styles: FAIL ({exc})")
    try:
        from PIL import Image as _Image
        sample = _Image.new("RGB", (96, 72), (120, 90, 60))
        buffer = BytesIO()
        sample.save(buffer, format="PNG")
        branded = make_branded_cover(buffer.getvalue())
        with _Image.open(BytesIO(branded)) as result:
            if result.size != (96, 72):
                raise RuntimeError(f"bad cover size {result.size}")
        lines.append(f"cover: ok ({len(branded)} bytes)")
    except Exception as exc:
        ok = False
        lines.append(f"cover: FAIL ({exc})")
    try:
        name, tracks, _note = parse_text_playlist("1. Nowkie - Глаза врут\n2. CUPSIZE - День рождения", "Self-test")
        if name != "Self-test" or len(tracks) != 2:
            raise RuntimeError(f"unexpected playlist parse: {name!r}, {len(tracks)}")
        lines.append(f"playlist: ok ({len(tracks)} tracks)")
    except Exception as exc:
        ok = False
        lines.append(f"playlist: FAIL ({exc})")
    lines.append("RESULT: " + ("OK" if ok else "FAILED"))
    report = "\n".join(lines) + "\n"
    args = sys.argv[1:]
    target = None
    if "--self-test" in args:
        index = args.index("--self-test")
        if index + 1 < len(args) and not args[index + 1].startswith("--"):
            target = args[index + 1]
    if target:
        try:
            Path(target).write_text(report, encoding="utf-8")
        except Exception:
            pass
    if sys.stdout is not None:
        try:
            sys.stdout.write(report)
        except Exception:
            pass
    return 0 if ok else 1


if __name__ == "__main__":
    import sys

    if "--self-test" in sys.argv[1:]:
        raise SystemExit(run_self_test())
    root = Tk()
    App(root)
    root.mainloop()
