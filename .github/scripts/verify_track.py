#!/usr/bin/env python3
"""Verify a track submission GitHub Issue against YouTube Data API v3 / YouTube Music
and send the verification report to Telegram."""

from __future__ import annotations

import difflib
import html
import io
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
ISO_DURATION_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$")


def parse_issue_form(body: str) -> dict[str, str]:
    """Parse GitHub Issue Form markdown ('### Label\\n\\nValue')."""
    sections: dict[str, str] = {}
    if not body:
        return sections

    parts = re.split(r"(?m)^###\s+", body)
    for part in parts[1:]:
        lines = part.splitlines()
        if not lines:
            continue
        heading = lines[0].strip().lower()
        value = "\n".join(lines[1:]).strip()
        if value == "_No response_":
            value = ""
        sections[heading] = value

    return {
        "title": sections.get("название трека", ""),
        "artist": sections.get("автор", ""),
        "release": sections.get("альбом / сингл / ep", ""),
        "url": sections.get("ссылка на трек", ""),
    }


def extract_video_id(url: str) -> str | None:
    """Extract an 11-character YouTube / YouTube Music video ID from a URL."""
    url = url.strip()
    if not url:
        return None
    if VIDEO_ID_RE.match(url):
        return url

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    if host not in {"youtube.com", "music.youtube.com", "youtu.be", "youtube-nocookie.com"}:
        return None

    candidate: str | None = None
    if host == "youtu.be":
        candidate = parsed.path.strip("/").split("/")[0]
    else:
        qs = parse_qs(parsed.query)
        if qs.get("v"):
            candidate = qs["v"][0]
        else:
            path_parts = [p for p in parsed.path.split("/") if p]
            if len(path_parts) >= 2 and path_parts[0] in {"shorts", "embed", "live", "v"}:
                candidate = path_parts[1]

    if candidate and VIDEO_ID_RE.match(candidate):
        return candidate
    return None


def parse_iso_duration(iso_str: str | None) -> int | None:
    if not iso_str:
        return None
    m = ISO_DURATION_RE.match(iso_str)
    if not m:
        return None
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    seconds = int(m.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds


def format_duration(seconds: int | None) -> str:
    if seconds is None:
        return "—"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def normalize(text: str) -> str:
    text = text.lower().replace("ё", "е")
    text = re.sub(r"[\"'«»“”`()\[\]{}.,!?;:/\\|–—\-]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def similarity(a: str, b: str) -> float:
    na, nb = normalize(a), normalize(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def compare_text(user_value: str, actual_candidates: list[str]) -> tuple[str, float, str]:
    """Return (status, best_score, best_match). status in {'exact', 'close', 'mismatch', 'unknown'}."""
    clean_candidates = [c for c in actual_candidates if c and c.strip()]
    if not clean_candidates:
        return ("unknown", 0.0, "")

    best_score = 0.0
    best_match = clean_candidates[0]
    norm_user = normalize(user_value)

    for cand in clean_candidates:
        norm_cand = normalize(cand)
        if norm_user and norm_user == norm_cand:
            return ("exact", 1.0, cand)
        score = similarity(user_value, cand)
        if norm_user and norm_cand and (norm_user in norm_cand or norm_cand in norm_user):
            score = max(score, 0.85)
        if score > best_score:
            best_score = score
            best_match = cand

    if best_score >= 0.78:
        return ("close", best_score, best_match)
    return ("mismatch", best_score, best_match)


def sanitize_md(value: str) -> str:
    """Prevent Markdown formatting breaks / mention injection in bot comments."""
    cleaned = re.sub(r"[\r\n]+", " ", str(value or "")).strip()
    return cleaned.replace("`", "'").replace("@", "@\u200b")


ALLOWED_THUMB_HOSTS = {"i.ytimg.com", "i9.ytimg.com", "img.youtube.com", "yt3.ggpht.com"}
MAX_THUMB_BYTES = 5 * 1024 * 1024


def safe_error_label(exc: Exception) -> str:
    resp = getattr(exc, "response", None)
    if resp is not None and getattr(resp, "status_code", None):
        return f"HTTP {resp.status_code}"
    return type(exc).__name__


def is_single_input(value: str) -> bool:
    return normalize(value) in {"сингл", "single", "сингл single", "s"}


def parse_topic_description(description: str) -> dict[str, Any]:
    """Parse album, artists, and release date from YouTube Music auto-generated descriptions.

    Typical format:
        Provided to YouTube by ...

        Track Title · Artist 1 · Artist 2

        Album Name

        ℗ 2025 Label
        Released on: 2025-01-01
    """
    info: dict[str, Any] = {
        "is_topic_desc": False,
        "title": None,
        "artists": [],
        "album_name": None,
        "release_date": None,
    }
    if not description:
        return info

    blocks = [b.strip() for b in re.split(r"\n\s*\n", description.strip()) if b.strip()]
    if not blocks:
        return info

    if blocks[0].lower().startswith("provided to youtube"):
        info["is_topic_desc"] = True
        if len(blocks) >= 2 and "·" in blocks[1]:
            parts = [p.strip() for p in blocks[1].splitlines()[0].split("·") if p.strip()]
            if len(parts) >= 2:
                info["title"] = parts[0]
                info["artists"] = parts[1:]
        if len(blocks) >= 3:
            album_line = blocks[2].splitlines()[0].strip()
            if not album_line.startswith(("℗", "Released on:", "Auto-generated by YouTube")):
                info["album_name"] = album_line

    m_date = re.search(r"Released on:\s*(\d{4}-\d{2}-\d{2})", description, flags=re.IGNORECASE)
    if m_date:
        info["release_date"] = m_date.group(1)

    return info


def fetch_youtube_data_api(video_id: str, api_key: str) -> dict[str, Any]:
    """Fetch official metadata via YouTube Data API v3."""
    if not api_key:
        return {"used": False, "error": None, "found": False}

    try:
        resp = requests.get(
            "https://www.googleapis.com/youtube/v3/videos",
            params={
                "part": "snippet,contentDetails,status",
                "id": video_id,
                "key": api_key,
            },
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        items = data.get("items") or []
        if not items:
            return {"used": True, "error": None, "found": False}

        item = items[0]
        snippet = item.get("snippet") or {}
        content = item.get("contentDetails") or {}
        status = item.get("status") or {}
        channel_title = snippet.get("channelTitle", "")
        artist_guess = re.sub(r"\s*-\s*Topic$", "", channel_title, flags=re.IGNORECASE).strip()
        description = snippet.get("description") or ""
        topic = parse_topic_description(description)
        thumbs = snippet.get("thumbnails") or {}
        thumb_url = None
        for size in ("maxres", "standard", "high", "medium", "default"):
            t = thumbs.get(size)
            if isinstance(t, dict) and t.get("url"):
                thumb_url = t["url"]
                break

        return {
            "used": True,
            "error": None,
            "found": True,
            "title": snippet.get("title", ""),
            "channel_title": channel_title,
            "artist_guess": artist_guess,
            "artists": topic["artists"] or ([artist_guess] if artist_guess else []),
            "album_name": topic["album_name"],
            "release_date": topic["release_date"],
            "is_topic_desc": topic["is_topic_desc"],
            "thumbnail_url": thumb_url,
            "duration_sec": parse_iso_duration(content.get("duration")),
            "published_at": (snippet.get("publishedAt") or "")[:10],
            "privacy_status": status.get("privacyStatus", ""),
            "embeddable": status.get("embeddable"),
        }
    except Exception as exc:
        return {"used": True, "error": safe_error_label(exc), "found": False}


def fetch_ytmusic_metadata(video_id: str) -> dict[str, Any]:
    """Fetch structured YouTube Music metadata (artist list, album, release type, explicit)."""
    result: dict[str, Any] = {
        "found": False,
        "error": None,
        "playability": None,
        "title": None,
        "artists": [],
        "album_name": None,
        "album_id": None,
        "album_type": None,
        "year": None,
        "duration_sec": None,
        "is_explicit": None,
        "video_type": None,
    }
    try:
        from ytmusicapi import YTMusic

        ytm = YTMusic()
    except Exception as exc:
        result["error"] = f"ytmusicapi init failed: {exc}"
        return result

    errors: list[str] = []

    try:
        song = ytm.get_song(video_id) or {}
        ps = song.get("playabilityStatus") or {}
        result["playability"] = ps.get("status")
        vd = song.get("videoDetails") or {}
        if vd.get("videoId"):
            result["found"] = True
            result["title"] = vd.get("title") or result["title"]
            author = (vd.get("author") or "").strip()
            author_clean = re.sub(r"\s*-\s*Topic$", "", author, flags=re.IGNORECASE).strip()
            if author_clean:
                result["artists"] = [author_clean]
            if vd.get("lengthSeconds"):
                try:
                    result["duration_sec"] = int(vd["lengthSeconds"])
                except ValueError:
                    pass
            result["video_type"] = vd.get("musicVideoType")
    except Exception as exc:
        errors.append(f"get_song: {exc}")

    try:
        wp = ytm.get_watch_playlist(videoId=video_id, limit=5) or {}
        tracks = wp.get("tracks") or []
        if tracks:
            t0 = tracks[0]
            if t0.get("videoId") == video_id or not result["found"]:
                result["found"] = True
                result["title"] = t0.get("title") or result["title"]
                artists = [a.get("name", "").strip() for a in (t0.get("artists") or []) if a.get("name")]
                if artists:
                    result["artists"] = artists
                album = t0.get("album") or {}
                if isinstance(album, dict) and album.get("name"):
                    result["album_name"] = album.get("name")
                    result["album_id"] = album.get("id")
                if t0.get("year"):
                    result["year"] = str(t0.get("year"))
                if t0.get("isExplicit") is not None:
                    result["is_explicit"] = bool(t0.get("isExplicit"))
                if t0.get("length") and result["duration_sec"] is None:
                    parts = str(t0["length"]).split(":")
                    if all(p.isdigit() for p in parts):
                        sec = 0
                        for p in parts:
                            sec = sec * 60 + int(p)
                        result["duration_sec"] = sec
    except Exception as exc:
        errors.append(f"get_watch_playlist: {exc}")

    if result.get("album_id"):
        try:
            album_data = ytm.get_album(result["album_id"]) or {}
            if album_data.get("title"):
                result["album_name"] = album_data["title"]
            if album_data.get("type"):
                result["album_type"] = album_data["type"]
            if album_data.get("year") and not result["year"]:
                result["year"] = str(album_data["year"])
        except Exception as exc:
            errors.append(f"get_album: {exc}")

    if errors:
        result["error"] = "; ".join(errors)

    return result


def check_duplicate_in_databases(artist: str, title: str, repo_root: Path) -> str | None:
    """Check if the track already exists in BetaBD.json or index.json."""
    target_norm = f"{normalize(artist)}|{normalize(title)}"
    for filename, label in (("BetaBD.json", "Beta-DB"), ("index.json", "index.json")):
        db_path = repo_root / filename
        if not db_path.exists():
            continue
        try:
            data = json.loads(db_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        for key, entry in data.items():
            if not isinstance(entry, dict):
                continue
            e_artist = entry.get("artist", "")
            e_title = entry.get("title", "")
            if f"{normalize(e_artist)}|{normalize(e_title)}" == target_norm:
                ref = entry.get("id") or entry.get("yandex_id") or key
                return f"{label}: {e_artist} — {e_title} (id: {ref})"
    return None


def status_icon(status: str) -> str:
    return {
        "exact": "✅",
        "close": "⚠️",
        "mismatch": "❌",
        "unknown": "❔",
    }.get(status, "❔")


def build_report(
    form: dict[str, str],
    video_id: str | None,
    yt_data: dict[str, Any],
    ytm: dict[str, Any],
    duplicate: str | None,
) -> dict[str, Any]:
    exists = bool(yt_data.get("found") or ytm.get("found"))
    playability = ytm.get("playability")
    if playability and playability != "OK" and not yt_data.get("found"):
        exists = False

    # Title candidates
    title_candidates: list[str] = []
    if ytm.get("title"):
        title_candidates.append(ytm["title"])
    if yt_data.get("title"):
        title_candidates.append(yt_data["title"])
    title_status, title_score, title_match = compare_text(form["title"], title_candidates)

    # Artist candidates
    artist_candidates: list[str] = []
    ytm_artists = ytm.get("artists") or []
    yt_artists = yt_data.get("artists") or []
    all_artists = ytm_artists or yt_artists
    if all_artists:
        artist_candidates.extend(all_artists)
        if len(all_artists) > 1:
            artist_candidates.append(", ".join(all_artists))
    if yt_data.get("artist_guess") and yt_data["artist_guess"] not in artist_candidates:
        artist_candidates.append(yt_data["artist_guess"])
    artist_status, artist_score, artist_match = compare_text(form["artist"], artist_candidates)

    # Album / Single / EP check (prefer YT Music structured data, fall back to official Topic description)
    album_name = ytm.get("album_name") or yt_data.get("album_name")
    album_type = ytm.get("album_type")  # e.g. "Album", "EP", "Single"
    release_source = "YT Music" if ytm.get("album_name") else ("YouTube API" if yt_data.get("album_name") else None)
    release_input = form["release"]

    if is_single_input(release_input):
        if album_type:
            if album_type.lower() == "single":
                release_status, release_note = "exact", "подтверждено: Single"
            else:
                release_status, release_note = (
                    "mismatch",
                    f"указан Сингл, но в YT Music это {album_type}: «{album_name}»",
                )
        elif album_name:
            if similarity(album_name, title_match or form["title"]) >= 0.85:
                release_status, release_note = "exact", f"похоже на сингл («{album_name}»)"
            else:
                release_status, release_note = (
                    "close",
                    f"указан Сингл, в {release_source} указан релиз «{album_name}»",
                )
        else:
            release_status, release_note = "unknown", "API не вернул тип релиза"
    else:
        if album_name:
            r_status, r_score, _ = compare_text(release_input, [album_name])
            release_status = r_status
            if r_status == "exact":
                release_note = f"«{album_name}» — совпадает ({album_type or release_source})"
            elif r_status == "close":
                release_note = f"похоже ({int(r_score * 100)}%), в {release_source}: «{album_name}»"
            else:
                release_note = f"не совпадает, в {release_source}: «{album_name}» ({album_type or 'релиз'})"
        else:
            release_status, release_note = "unknown", "альбом не найден в ответе API"

    # Overall label
    if not video_id or not exists:
        label = "track-invalid-link"
        overall = "Ссылка недействительна или трек не найден"
    elif duplicate:
        label = "track-already-in-db"
        overall = f"Трек уже есть ({duplicate})"
    elif title_status == "exact" and artist_status in {"exact", "close"} and release_status in {"exact", "unknown"}:
        label = "track-verified"
        overall = "Все ключевые поля подтверждены"
    else:
        label = "track-needs-check"
        overall = "Есть расхождения — нужна проверка"

    thumb_url = yt_data.get("thumbnail_url")
    if not thumb_url and video_id:
        thumb_url = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"

    return {
        "exists": exists,
        "video_id": video_id,
        "thumbnail_url": thumb_url,
        "playability": playability,
        "title_status": title_status,
        "title_score": title_score,
        "title_match": title_match,
        "artist_status": artist_status,
        "artist_score": artist_score,
        "artist_match": artist_match,
        "all_artists": all_artists,
        "release_status": release_status,
        "release_note": release_note,
        "album_name": album_name,
        "album_type": album_type,
        "year": ytm.get("year") or (yt_data.get("release_date") or "")[:4] or (yt_data.get("published_at") or "")[:4] or None,
        "duration_sec": ytm.get("duration_sec") or yt_data.get("duration_sec"),
        "is_explicit": ytm.get("is_explicit"),
        "duplicate": duplicate,
        "label": label,
        "overall": overall,
        "yt_data": yt_data,
        "ytm": ytm,
    }


def format_telegram_html(issue: dict[str, Any], form: dict[str, str], report: dict[str, Any]) -> str:
    esc = html.escape
    title = report.get("title_match") or form["title"] or "—"
    artists_str = ", ".join(report.get("all_artists") or []) or report.get("artist_match") or form["artist"] or "—"
    release = report.get("album_name") or form["release"] or "—"
    duration = format_duration(report.get("duration_sec"))

    return "\n".join(
        [
            f"<b>Трек:</b> {esc(title)}",
            f"<b>Автор:</b> {esc(artists_str)}",
            f"<b>Альбом / Сингл / EP:</b> {esc(release)}",
            f"<b>Длительность:</b> {esc(duration)}",
        ]
    )


def format_github_comment(form: dict[str, str], report: dict[str, Any]) -> str:
    video_id = report["video_id"]
    lines = [
        "### 🤖 Автоматическая проверка заявки",
        "",
        f"**Итог:** {report['overall']}",
        "",
    ]

    if not video_id:
        lines.append("- ❌ Не удалось распознать ссылку YouTube / YouTube Music. Проверьте, что ссылка имеет вид `https://music.youtube.com/watch?v=...` или `https://youtu.be/...`.")
    else:
        lines.append(f"- {'✅' if report['exists'] else '❌'} **Трек найден:** `{sanitize_md(video_id)}`")
        lines.append(f"- {status_icon(report['title_status'])} **Название:** `{sanitize_md(report['title_match'] or '—')}`")
        artists_str = ", ".join(report.get("all_artists") or []) or report["artist_match"] or "—"
        lines.append(f"- {status_icon(report['artist_status'])} **Автор:** `{sanitize_md(artists_str)}`")
        lines.append(f"- {status_icon(report['release_status'])} **Альбом / Сингл / EP:** {sanitize_md(report['release_note'])}")
        if report["duration_sec"] is not None:
            lines.append(f"- ⏱ **Длительность:** `{format_duration(report['duration_sec'])}`")

    if report["duplicate"]:
        lines.append(f"- ⚠️ **Дубликат:** этот трек уже присутствует в `BetaBD.json` (`{sanitize_md(report['duplicate'])}`).")

    lines.append("")
    lines.append("_Заявка отправлена на ручную проверку на цензуру._")
    return "\n".join(lines)


def crop_cover_square(photo_url: str) -> bytes | None:
    """Download a thumbnail from an allowed YouTube host and center-crop it to 1:1 JPEG."""
    try:
        from PIL import Image

        parsed = urlparse(photo_url.strip())
        if parsed.scheme != "https" or (parsed.hostname or "").lower() not in ALLOWED_THUMB_HOSTS:
            return None

        resp = requests.get(photo_url, timeout=15, stream=True)
        resp.raise_for_status()
        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_THUMB_BYTES:
                return None
            chunks.append(chunk)

        img = Image.open(io.BytesIO(b"".join(chunks))).convert("RGB")
        w, h = img.size
        if w != h:
            side = min(w, h)
            left = (w - side) // 2
            top = (h - side) // 2
            img = img.crop((left, top, left + side, top + side))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=90)
        return buf.getvalue()
    except Exception as exc:
        print(f"WARNING: Failed to crop cover image: {safe_error_label(exc)}", file=sys.stderr)
        return None


def send_telegram(
    token: str,
    chat_id: str,
    text: str,
    issue_url: str,
    video_id: str | None,
    photo_url: str | None = None,
) -> bool:
    if not token or not chat_id:
        print("WARNING: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set; skipping Telegram notification.")
        return False

    keyboard: list[list[dict[str, Any]]] = []
    row1: list[dict[str, Any]] = []
    if issue_url:
        row1.append({"text": "Открыть Issue", "url": issue_url})
    if video_id:
        ytm_url = f"https://music.youtube.com/watch?v={video_id}"
        row1.append({"text": "▶️ YouTube Music", "url": ytm_url})
    if row1:
        keyboard.append(row1)
    if video_id:
        keyboard.append(
            [
                {
                    "text": "📋 Скопировать ссылку",
                    "copy_text": {"text": f"https://music.youtube.com/watch?v={video_id}"},
                }
            ]
        )

    reply_markup = {"inline_keyboard": keyboard} if keyboard else None

    if photo_url:
        cropped = crop_cover_square(photo_url)
        if cropped:
            form_data: dict[str, str] = {
                "chat_id": chat_id,
                "caption": text,
                "parse_mode": "HTML",
            }
            if reply_markup:
                form_data["reply_markup"] = json.dumps(reply_markup)
            r_photo = requests.post(
                f"https://api.telegram.org/bot{token}/sendPhoto",
                data=form_data,
                files={"photo": ("cover.jpg", cropped, "image/jpeg")},
                timeout=20,
            )
            if r_photo.ok:
                print("Telegram cropped 1:1 photo notification sent successfully.")
                return True
            print(f"WARNING: sendPhoto (cropped) failed ({r_photo.status_code}): {r_photo.text}", file=sys.stderr)

        photo_payload: dict[str, Any] = {
            "chat_id": chat_id,
            "photo": photo_url,
            "caption": text,
            "parse_mode": "HTML",
        }
        if reply_markup:
            photo_payload["reply_markup"] = reply_markup
        r_photo = requests.post(
            f"https://api.telegram.org/bot{token}/sendPhoto",
            json=photo_payload,
            timeout=15,
        )
        if r_photo.ok:
            print("Telegram photo notification sent successfully.")
            return True
        print(f"WARNING: sendPhoto failed ({r_photo.status_code}): {r_photo.text}; falling back to sendMessage.", file=sys.stderr)

    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup

    resp = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json=payload,
        timeout=15,
    )
    if not resp.ok:
        print(f"ERROR: Telegram API returned {resp.status_code}: {resp.text}", file=sys.stderr)
        return False
    print("Telegram notification sent successfully.")
    return True


def post_github_update(
    token: str,
    repo: str,
    issue_number: int,
    comment_body: str,
    label: str,
) -> None:
    if not token or not repo or not issue_number:
        print("WARNING: GitHub token/repo/issue_number missing; skipping Issue comment/label.")
        return

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    r_comment = requests.post(
        f"https://api.github.com/repos/{repo}/issues/{issue_number}/comments",
        headers=headers,
        json={"body": comment_body},
        timeout=15,
    )
    if not r_comment.ok:
        print(f"WARNING: Failed to post comment ({r_comment.status_code}): {r_comment.text}", file=sys.stderr)

    # Remove old status labels before adding the new one
    status_labels = {"track-verified", "track-needs-check", "track-invalid-link", "track-already-in-db"}
    for old_label in status_labels:
        if old_label == label:
            continue
        requests.delete(
            f"https://api.github.com/repos/{repo}/issues/{issue_number}/labels/{old_label}",
            headers=headers,
            timeout=10,
        )

    r_label = requests.post(
        f"https://api.github.com/repos/{repo}/issues/{issue_number}/labels",
        headers=headers,
        json={"labels": [label]},
        timeout=15,
    )
    if not r_label.ok:
        print(f"WARNING: Failed to add label ({r_label.status_code}): {r_label.text}", file=sys.stderr)


def main() -> int:
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    if not event_path or not Path(event_path).exists():
        print("ERROR: GITHUB_EVENT_PATH is missing or does not exist.", file=sys.stderr)
        return 1

    event = json.loads(Path(event_path).read_text(encoding="utf-8"))
    issue = event.get("issue") or {}
    issue_number = issue.get("number")
    body = issue.get("body") or ""

    form = parse_issue_form(body)
    print(f"Parsed form: {json.dumps(form, ensure_ascii=False)}")

    video_id = extract_video_id(form["url"])
    yt_api_key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    repo_root = Path(__file__).resolve().parents[2]

    if video_id:
        yt_data = fetch_youtube_data_api(video_id, yt_api_key)
        ytm = fetch_ytmusic_metadata(video_id)
    else:
        yt_data = {"used": False, "error": None, "found": False}
        ytm = {"found": False, "error": None, "artists": []}

    duplicate = check_duplicate_in_databases(form["artist"], form["title"], repo_root)
    report = build_report(form, video_id, yt_data, ytm, duplicate)

    tg_text = format_telegram_html(issue, form, report)
    gh_comment = format_github_comment(form, report)

    send_telegram(
        token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
        text=tg_text,
        issue_url=issue.get("html_url", ""),
        video_id=video_id,
        photo_url=report.get("thumbnail_url"),
    )
    post_github_update(
        token=os.environ.get("GITHUB_TOKEN", "").strip(),
        repo=os.environ.get("GITHUB_REPOSITORY", "").strip(),
        issue_number=issue_number,
        comment_body=gh_comment,
        label=report["label"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
