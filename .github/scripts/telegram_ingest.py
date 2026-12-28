#!/usr/bin/env python3
"""Ingest MP3 tracks sent directly to the Telegram bot into Beta-DB (beta-bd).

Workflow (zero server, runs on GitHub Actions cron + workflow_dispatch):
1. Polls Telegram getUpdates using offset stored in .github/state/tg_offset.txt
2. Accepts audio / .mp3 documents ONLY from TELEGRAM_CHAT_ID
3. Reads metadata from: caption (or YouTube Music URL in caption) -> Telegram audio tags -> ID3 -> filename
4. If artist/title are missing, replies with instructions for manual caption
5. Enriches metadata (album, year, cover_url, duration) via official YouTube Data API v3
6. Saves track (without extension) to tracks/<ascii-slug>
7. Updates tracks_map.json and rebuilds BetaBD.json via build_beta_bd.py
8. Replies in Telegram with a 1:1 cropped cover confirmation card
"""

from __future__ import annotations

import base64
import html
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import requests

# Reuse helpers from verify_track.py in the same folder
SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import verify_track as vt  # noqa: E402

ROOT = SCRIPT_DIR.parents[1]
STATE_FILE = ROOT / ".github" / "state" / "tg_offset.txt"
TRACKS_DIR = ROOT / "tracks"
TRACKS_MAP_PATH = ROOT / "tracks_map.json"
BUILD_SCRIPT = SCRIPT_DIR / "build_beta_bd.py"
MAX_FILE_BYTES = 20 * 1024 * 1024  # Telegram Bot API getFile limit

TRANSLIT_MAP = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def slugify(artist: str, title: str) -> str:
    raw = f"{artist}-{title}".lower()
    out_chars: list[str] = []
    for ch in raw:
        if ch in TRANSLIT_MAP:
            out_chars.append(TRANSLIT_MAP[ch])
        elif ch.isascii() and (ch.isalnum() or ch in " -_"):
            out_chars.append(ch)
        else:
            out_chars.append("-")
    slug = re.sub(r"[^a-z0-9]+", "-", "".join(out_chars)).strip("-")
    return slug[:90] or "track"


def fix_mojibake(value: str | None) -> str | None:
    """Fix classic CP1251-read-as-Latin-1 ID3 mojibake (e.g. 'ÀÊ-47' -> 'АК-47')."""
    if not value:
        return value
    if re.search(r"[\u00c0-\u00ff]", value) and not re.search(r"[\u0400-\u04ff]", value):
        try:
            decoded = value.encode("latin-1").decode("cp1251")
            if re.search(r"[\u0400-\u04ff]", decoded):
                return decoded.strip()
        except Exception:
            pass
    return value


def normalize_key(artist: str, title: str) -> str:
    def _n(value: str) -> str:
        t = str(value or "").lower().strip()
        t = re.sub(r"\s*[\(\[]\s*(?:feat\.?|ft\.?)[^)\]]*[\)\]]", "", t)
        t = re.sub(r"\s+(?:feat\.?|ft\.?)\s+.*$", "", t)
        t = re.sub(r"[^\w\sа-яё]+", " ", t, flags=re.IGNORECASE)
        return re.sub(r"\s+", " ", t).strip()

    return f"{_n(artist)}|{_n(title)}"


def load_offset() -> int:
    if not STATE_FILE.exists():
        return 0
    raw = STATE_FILE.read_text(encoding="utf-8").strip()
    return int(raw) if raw.isdigit() else 0


def save_offset(offset: int) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(f"{offset}\n", encoding="utf-8")


def load_index_keys(path: Path) -> set[str]:
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return set()
    if not isinstance(data, dict):
        return set()
    keys: set[str] = set()
    for entry in data.values():
        if isinstance(entry, dict):
            a = entry.get("artist", "")
            t = entry.get("title", "")
            if a and t:
                keys.add(normalize_key(a, t))
    return keys


def make_unique_slug(base_slug: str, existing_slugs: set[str]) -> str:
    if base_slug not in existing_slugs:
        return base_slug
    i = 2
    while f"{base_slug}-{i}" in existing_slugs:
        i += 1
    return f"{base_slug}-{i}"


def parse_caption(caption: str) -> dict[str, Any]:
    """Parse manual caption:
    - Optional '!force' flag to overwrite an existing Beta-DB / index.json entry
    - YouTube / YouTube Music URL anywhere in caption
    - 'Автор - Название | Альбом'
    - 'Автор - Название'
    """
    result: dict[str, Any] = {
        "video_id": None,
        "artist": None,
        "title": None,
        "album": None,
        "force": False,
    }
    text = (caption or "").strip()
    if not text:
        return result

    if re.search(r"(?i)!force\b", text):
        result["force"] = True
        text = re.sub(r"(?i)!force\b", "", text).strip()

    url_match = re.search(r"https?://\S+", text)
    if url_match:
        result["video_id"] = vt.extract_video_id(url_match.group(0))
        text = text.replace(url_match.group(0), "").strip()

    if "|" in text:
        main_part, album_part = text.split("|", 1)
        result["album"] = album_part.strip() or None
        text = main_part.strip()

    if " - " in text:
        artist, title = text.split(" - ", 1)
        result["artist"] = artist.strip() or None
        result["title"] = title.strip() or None
    elif " — " in text:
        artist, title = text.split(" — ", 1)
        result["artist"] = artist.strip() or None
        result["title"] = title.strip() or None

    return result


def read_id3_tags(mp3_path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {
        "artist": None,
        "title": None,
        "album": None,
        "year": None,
        "duration_sec": None,
    }
    try:
        from mutagen import File as MutagenFile

        audio = MutagenFile(str(mp3_path), easy=True)
        if not audio:
            return info
        if getattr(audio, "info", None) and getattr(audio.info, "length", None):
            info["duration_sec"] = round(float(audio.info.length), 1)
        tags = audio.tags or {}

        def _first(key: str) -> str | None:
            val = tags.get(key)
            if isinstance(val, list) and val:
                s = str(val[0]).strip()
                return s or None
            if val:
                s = str(val).strip()
                return s or None
            return None

        info["artist"] = _first("artist")
        info["title"] = _first("title")
        info["album"] = _first("album")
        date_val = _first("date")
        if date_val:
            m = re.match(r"(\d{4})", date_val)
            if m:
                info["year"] = int(m.group(1))
    except Exception as exc:
        print(f"WARNING: mutagen failed: {exc}", file=sys.stderr)
    return info


def parse_filename(filename: str) -> tuple[str | None, str | None]:
    stem = Path(filename or "").stem.strip()
    stem = re.sub(r"\s+", " ", stem)
    for sep in (" - ", " — ", " – "):
        if sep in stem:
            a, t = stem.split(sep, 1)
            return (a.strip() or None, t.strip() or None)
    return (None, None)


def search_youtube_video_id(artist: str, title: str, api_key: str) -> str | None:
    if not api_key:
        return None
    query = f"{artist} - {title}".strip()
    try:
        resp = requests.get(
            "https://www.googleapis.com/youtube/v3/search",
            params={
                "part": "snippet",
                "type": "video",
                "videoCategoryId": "10",  # Music
                "maxResults": 3,
                "q": query,
                "key": api_key,
            },
            timeout=15,
        )
        resp.raise_for_status()
        items = (resp.json() or {}).get("items") or []
        if not items:
            return None
        # Prefer auto-generated Topic channels
        for it in items:
            ch = ((it.get("snippet") or {}).get("channelTitle") or "").lower()
            if ch.endswith("- topic"):
                vid = (it.get("id") or {}).get("videoId")
                if vid:
                    return vid
        return (items[0].get("id") or {}).get("videoId")
    except Exception as exc:
        print(f"WARNING: YouTube search failed: {vt.safe_error_label(exc)}", file=sys.stderr)
        return None


def probe_duration_ffprobe(path: Path) -> float | None:
    try:
        out = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        return round(float(out), 1)
    except Exception:
        return None


def tg_reply(token: str, chat_id: str, reply_to: int, text: str, photo_url: str | None = None, video_id: str | None = None) -> None:
    buttons = []
    if video_id:
        buttons.append({"text": "▶️ YouTube Music", "url": f"https://music.youtube.com/watch?v={video_id}"})
    reply_markup = {"inline_keyboard": [buttons]} if buttons else None

    if photo_url:
        cropped = vt.crop_cover_square(photo_url)
        if cropped:
            data: dict[str, str] = {
                "chat_id": chat_id,
                "reply_to_message_id": str(reply_to),
                "caption": text,
                "parse_mode": "HTML",
            }
            if reply_markup:
                data["reply_markup"] = json.dumps(reply_markup)
            r = requests.post(
                f"https://api.telegram.org/bot{token}/sendPhoto",
                data=data,
                files={"photo": ("cover.jpg", cropped, "image/jpeg")},
                timeout=20,
            )
            if r.ok:
                return

    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "reply_to_message_id": reply_to,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json=payload, timeout=15)


SUPPORTED_AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wav", ".wma", ".webm"}


def is_already_mp3(filename: str, mime_type: str) -> bool:
    ext = Path(filename or "").suffix.lower()
    mime = (mime_type or "").lower()
    if ext == ".mp3":
        return True
    if not ext and mime in {"audio/mpeg", "audio/mp3"}:
        return True
    return False


def convert_to_mp3(src: Path, dst: Path) -> bool:
    """Convert any audio file to 192 kbps MP3 via ffmpeg."""
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(src),
                "-vn",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-codec:a",
                "libmp3lame",
                "-b:a",
                "192k",
                str(dst),
            ],
            check=True,
            timeout=120,
        )
        return dst.exists() and dst.stat().st_size > 0
    except Exception as exc:
        print(f"ERROR: ffmpeg conversion failed: {type(exc).__name__}", file=sys.stderr)
        return False


def extract_mp3_attachment(msg: dict[str, Any]) -> dict[str, Any] | None:
    if isinstance(msg.get("audio"), dict):
        a = msg["audio"]
        return {
            "file_id": a.get("file_id"),
            "file_size": a.get("file_size") or 0,
            "file_name": a.get("file_name") or "",
            "mime_type": a.get("mime_type") or "",
            "performer": (a.get("performer") or "").strip() or None,
            "title": (a.get("title") or "").strip() or None,
            "duration": float(a["duration"]) if a.get("duration") else None,
        }
    if isinstance(msg.get("document"), dict):
        d = msg["document"]
        fname = d.get("file_name") or ""
        mime = (d.get("mime_type") or "").lower()
        ext = Path(fname).suffix.lower()
        if ext in SUPPORTED_AUDIO_EXTS or mime.startswith("audio/"):
            return {
                "file_id": d.get("file_id"),
                "file_size": d.get("file_size") or 0,
                "file_name": fname,
                "mime_type": mime,
                "performer": None,
                "title": None,
                "duration": None,
            }
    return None


def download_tg_file(token: str, file_id: str, dest: Path) -> None:
    r_info = requests.get(
        f"https://api.telegram.org/bot{token}/getFile",
        params={"file_id": file_id},
        timeout=15,
    )
    r_info.raise_for_status()
    file_path = ((r_info.json() or {}).get("result") or {}).get("file_path")
    if not file_path:
        raise RuntimeError("Telegram getFile did not return file_path")

    r_dl = requests.get(
        f"https://api.telegram.org/file/bot{token}/{file_path}",
        timeout=60,
        stream=True,
    )
    r_dl.raise_for_status()
    total_bytes = 0
    with dest.open("wb") as out:
        for chunk in r_dl.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total_bytes += len(chunk)
            if total_bytes > MAX_FILE_BYTES:
                out.close()
                dest.unlink(missing_ok=True)
                raise ValueError("File exceeds 20 MB limit")
            out.write(chunk)


def close_matching_issues(
    gh_token: str,
    repo: str,
    artist: str,
    title: str,
    video_id: str | None,
    slug: str,
) -> list[int]:
    """Find open track-request issues matching the uploaded track and close them."""
    if not gh_token or not repo:
        return []

    headers = {
        "Authorization": f"Bearer {gh_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        resp = requests.get(
            f"https://api.github.com/repos/{repo}/issues",
            headers=headers,
            params={"state": "open", "labels": "track-request", "per_page": 100},
            timeout=15,
        )
        if not resp.ok:
            print(f"WARNING: Failed to list open issues: HTTP {resp.status_code}", file=sys.stderr)
            return []
        issues = resp.json() or []
    except Exception as exc:
        print(f"WARNING: Failed to list open issues: {vt.safe_error_label(exc)}", file=sys.stderr)
        return []

    target_key = normalize_key(artist, title)
    closed: list[int] = []

    for issue in issues:
        if not isinstance(issue, dict) or issue.get("pull_request"):
            continue
        num = issue.get("number")
        body = issue.get("body") or ""
        form = vt.parse_issue_form(body)
        issue_vid = vt.extract_video_id(form.get("url", ""))
        issue_key = normalize_key(form.get("artist", ""), form.get("title", ""))

        vid_match = bool(video_id and issue_vid and video_id == issue_vid)
        key_match = bool(target_key != "|" and issue_key == target_key)
        if not (vid_match or key_match):
            continue

        try:
            requests.post(
                f"https://api.github.com/repos/{repo}/issues/{num}/comments",
                headers=headers,
                json={"body": f"✅ Трек добавлен в Beta-DB (`tracks/{vt.sanitize_md(slug)}`). Заявка закрыта."},
                timeout=15,
            )
            requests.post(
                f"https://api.github.com/repos/{repo}/issues/{num}/labels",
                headers=headers,
                json={"labels": ["track-added"]},
                timeout=15,
            )
            r_close = requests.patch(
                f"https://api.github.com/repos/{repo}/issues/{num}",
                headers=headers,
                json={"state": "closed", "state_reason": "completed"},
                timeout=15,
            )
            if r_close.ok:
                closed.append(int(num))
                print(f"Closed matching issue #{num}.")
        except Exception as exc:
            print(f"WARNING: Failed to close issue #{num}: {vt.safe_error_label(exc)}", file=sys.stderr)

    return closed


def main() -> int:
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    gh_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    allowed_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    yt_api_key = os.environ.get("YOUTUBE_API_KEY", "").strip()

    if not token or not allowed_chat:
        print("ERROR: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing.", file=sys.stderr)
        return 1

    webhook_b64 = os.environ.get("TG_UPDATE_B64", "").strip()
    using_webhook = bool(webhook_b64)
    offset = 0

    if using_webhook:
        try:
            decoded = base64.b64decode(webhook_b64).decode("utf-8")
            single_upd = json.loads(decoded)
            if not isinstance(single_upd, dict):
                print("ERROR: Decoded webhook update is not a JSON object.", file=sys.stderr)
                return 1
            updates = [single_upd]
            print("Processing 1 update from instant webhook.")
        except Exception as exc:
            print(f"ERROR: Failed to decode TG_UPDATE_B64: {type(exc).__name__}", file=sys.stderr)
            return 1
    else:
        offset = load_offset()
        r = requests.get(
            f"https://api.telegram.org/bot{token}/getUpdates",
            params={"offset": offset, "timeout": 0, "allowed_updates": json.dumps(["message"])},
            timeout=20,
        )
        if r.status_code == 409:
            print("Webhook is active on Telegram; skipping getUpdates polling.")
            return 0
        r.raise_for_status()
        updates = (r.json() or {}).get("result") or []
        print(f"Fetched {len(updates)} update(s) from offset {offset}.")

    if not updates:
        return 0

    TRACKS_DIR.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, Any]] = []
    if TRACKS_MAP_PATH.exists():
        records = json.loads(TRACKS_MAP_PATH.read_text(encoding="utf-8"))
    index_keys = load_index_keys(ROOT / "index.json")
    existing_slugs = {str(rec.get("file", "")).strip() for rec in records if rec.get("file")}

    max_update_id = offset - 1
    added_any = False

    for upd in updates:
        uid = int(upd["update_id"])
        if uid > max_update_id:
            max_update_id = uid

        msg = upd.get("message")
        if not isinstance(msg, dict):
            continue

        chat_id = str((msg.get("chat") or {}).get("id", ""))
        from_id = str((msg.get("from") or {}).get("id", ""))
        msg_id = int(msg.get("message_id", 0))

        # Security: strictly only accept uploads from the repository owner
        if chat_id != allowed_chat or from_id != allowed_chat:
            print(f"Ignored update {uid} from unauthorized chat/user ({chat_id}/{from_id}).")
            continue

        att = extract_mp3_attachment(msg)
        if not att or not att.get("file_id"):
            continue

        if att["file_size"] and att["file_size"] > MAX_FILE_BYTES:
            tg_reply(
                token,
                allowed_chat,
                msg_id,
                "⚠️ Файл больше 20 МБ — ограничение Telegram Bot API. Сожми MP3 или загрузи его вручную в `tracks/`.",
            )
            continue

        caption = parse_caption(msg.get("caption") or "")
        fn_artist, fn_title = parse_filename(att["file_name"])

        with tempfile.TemporaryDirectory() as td:
            src_ext = Path(att["file_name"]).suffix.lower()
            if src_ext not in SUPPORTED_AUDIO_EXTS:
                src_ext = ".audio"
            tmp_src = Path(td) / f"upload{src_ext}"
            tmp_mp3 = Path(td) / "output.mp3"
            try:
                download_tg_file(token, att["file_id"], tmp_src)
            except Exception as exc:
                tg_reply(token, allowed_chat, msg_id, f"❌ Не удалось скачать файл ({html.escape(vt.safe_error_label(exc))}).")
                continue

            id3 = read_id3_tags(tmp_src)

            if is_already_mp3(att["file_name"], att.get("mime_type", "")):
                final_audio = tmp_src
            else:
                if not convert_to_mp3(tmp_src, tmp_mp3):
                    tg_reply(token, allowed_chat, msg_id, "❌ Не удалось конвертировать файл в MP3.")
                    continue
                final_audio = tmp_mp3

            artist = caption["artist"] or att["performer"] or id3["artist"] or fn_artist
            title = caption["title"] or att["title"] or id3["title"] or fn_title
            album = caption["album"] or id3["album"]
            year = id3["year"]
            video_id = caption["video_id"]

            # If user supplied a YouTube Music URL, it has MAXIMUM priority for artist/title/album
            yt_data: dict[str, Any] = {"found": False}
            if video_id and yt_api_key:
                yt_data = vt.fetch_youtube_data_api(video_id, yt_api_key)
                if yt_data.get("found"):
                    yt_artist = ", ".join(yt_data.get("artists") or []) or yt_data.get("artist_guess")
                    yt_title = yt_data.get("title")
                    if yt_artist:
                        artist = yt_artist
                    if yt_title:
                        title = yt_title
                    if yt_data.get("album_name"):
                        album = yt_data.get("album_name")
                    if not year and yt_data.get("release_date"):
                        year = int(yt_data["release_date"][:4])
                    elif not year and yt_data.get("published_at"):
                        year = int(yt_data["published_at"][:4])

            artist = fix_mojibake(artist)
            title = fix_mojibake(title)
            album = fix_mojibake(album)

            if not artist or not title:
                tg_reply(
                    token,
                    allowed_chat,
                    msg_id,
                    "⚠️ Не нашёл <b>автора</b> или <b>название</b> в тегах файла.\n"
                    "Отправь MP3 ещё раз с подписью:\n"
                    "<code>Автор - Название</code>\n"
                    "или\n"
                    "<code>Автор - Название | Альбом</code>\n"
                    "или просто вставь ссылку на YouTube Music в подпись.",
                )
                continue

            # Enrich from official YouTube Data API v3 if we don't have it yet
            if not yt_data.get("found") and yt_api_key:
                if not video_id:
                    video_id = search_youtube_video_id(artist, title, yt_api_key)
                if video_id:
                    yt_data = vt.fetch_youtube_data_api(video_id, yt_api_key)
                    if yt_data.get("found"):
                        album = album or yt_data.get("album_name")
                        if not year and yt_data.get("release_date"):
                            year = int(yt_data["release_date"][:4])
                        elif not year and yt_data.get("published_at"):
                            year = int(yt_data["published_at"][:4])

            cover_url = yt_data.get("thumbnail_url")
            if not cover_url and video_id:
                cover_url = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"

            duration_sec = (
                probe_duration_ffprobe(final_audio)
                or id3["duration_sec"]
                or att["duration"]
                or yt_data.get("duration_sec")
                or 0.0
            )

            target_key = normalize_key(artist, title)
            force = bool(caption.get("force"))

            # Cross-database duplicate check against index.json (FckCensorData)
            if not force and target_key in index_keys:
                tg_reply(
                    token,
                    allowed_chat,
                    msg_id,
                    f"ℹ️ <b>Пропущено — уже есть в index.json (FckCensorData)</b>\n"
                    f"<b>Трек:</b> {html.escape(title)}\n"
                    f"<b>Автор:</b> {html.escape(artist)}\n"
                    f"Если нужно всё равно добавить в Beta-DB, отправь с подписью <code>!force</code>.",
                    video_id=video_id,
                )
                continue

            # Duplicate check against Beta-DB (tracks_map.json / BetaBD.json)
            existing_idx = None
            for idx, existing in enumerate(records):
                if normalize_key(existing.get("artist", ""), existing.get("title", "")) == target_key:
                    existing_idx = idx
                    break

            if existing_idx is not None and not force:
                existing_slug = records[existing_idx].get("file", "")
                tg_reply(
                    token,
                    allowed_chat,
                    msg_id,
                    f"ℹ️ <b>Пропущено — уже есть в Beta-DB</b>\n"
                    f"<b>Трек:</b> {html.escape(title)}\n"
                    f"<b>Автор:</b> {html.escape(artist)}\n"
                    f"<b>Файл:</b> <code>tracks/{html.escape(str(existing_slug))}</code>\n"
                    f"Если нужно заменить файл, отправь с подписью <code>!force</code>.",
                    video_id=video_id,
                )
                continue

            if existing_idx is not None:
                slug = str(records[existing_idx].get("file") or slugify(artist, title))
            else:
                slug = make_unique_slug(slugify(artist, title), existing_slugs)
                existing_slugs.add(slug)

            dest_path = TRACKS_DIR / slug
            dest_path.write_bytes(final_audio.read_bytes())

            entry: dict[str, Any] = {
                "file": slug,
                "old_file": att["file_name"] or f"{artist} - {title}.mp3",
                "artist": artist,
                "title": title,
                "duration_sec": round(float(duration_sec), 1),
            }
            if album:
                entry["album"] = album

            replaced = existing_idx is not None
            if replaced:
                records[existing_idx] = entry
            else:
                records.append(entry)

            added_any = True
            closed_issues = close_matching_issues(gh_token, gh_repo, artist, title, video_id, slug)
            action_word = "Обновлено" if replaced else "Добавлено"
            closed_note = ""
            if closed_issues:
                closed_note = "\n<b>Закрыты Issue:</b> " + ", ".join(f"#{n}" for n in closed_issues)
            tg_reply(
                token,
                allowed_chat,
                msg_id,
                f"✅ <b>{action_word} в Beta-DB</b>\n"
                f"<b>Трек:</b> {html.escape(title)}\n"
                f"<b>Автор:</b> {html.escape(artist)}\n"
                f"<b>Альбом / Сингл / EP:</b> {html.escape(album or 'Сингл')}\n"
                f"<b>Длительность:</b> {vt.format_duration(int(duration_sec))}\n"
                f"<b>Файл:</b> <code>tracks/{html.escape(slug)}</code>"
                f"{closed_note}",
                photo_url=cover_url,
                video_id=video_id,
            )

    if not using_webhook:
        save_offset(max_update_id + 1)

    if added_any:
        TRACKS_MAP_PATH.write_text(
            json.dumps(records, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        subprocess.run([sys.executable, str(BUILD_SCRIPT)], cwd=str(ROOT), check=True)
        print("Rebuilt BetaBD.json successfully.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
