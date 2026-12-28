#!/usr/bin/env python3
"""Sync index.json from Hazzz895/FckCensorData/list.json using the exact
normalize_text / make_key algorithm from track-index-builder/build_index.py.

Only resolves metadata via yandex-music for new track IDs not yet in index.json.
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, List, Set, Tuple
from urllib.parse import urlparse

import requests

ROOT = Path(__file__).resolve().parents[2]
INDEX_PATH = ROOT / "index.json"
LIST_URL = os.environ.get(
    "FCKCENSOR_LIST_URL",
    "https://raw.githubusercontent.com/Hazzz895/FckCensorData/main/list.json",
)
ALLOWED_UPSTREAM_HOSTS = {"raw.githubusercontent.com"}
ALLOWED_UPSTREAM_PREFIX = "/Hazzz895/FckCensorData/"
CHUNK_SIZE = 50


def is_allowed_audio_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_UPSTREAM_HOSTS:
        return False
    return parsed.path.startswith(ALLOWED_UPSTREAM_PREFIX)


def normalize_text(value: str) -> str:
    text = value.lower().strip()
    text = re.sub(r"\s*[\(\[]\s*(?:feat\.?|ft\.?)[^)\]]*[\)\]]", "", text)
    text = re.sub(r"\s+(?:feat\.?|ft\.?)\s+.*$", "", text)
    text = re.sub(r"[^\w\sа-яё]+", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def make_key(artist: str, title: str) -> str:
    return f"{normalize_text(artist)}|{normalize_text(title)}"


def chunked(items: List[str], size: int) -> List[List[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def fetch_source_list(url: str) -> Dict[str, str]:
    import time

    last_exc: Exception | None = None
    for attempt in range(1, 4):
        try:
            resp = requests.get(url, timeout=30)
            if resp.status_code >= 500 and attempt < 3:
                print(f"Upstream returned HTTP {resp.status_code}, retrying ({attempt}/3)...", file=sys.stderr)
                time.sleep(5 * attempt)
                continue
            resp.raise_for_status()
            raw = resp.json()
            break
        except Exception as exc:
            last_exc = exc
            if attempt < 3:
                time.sleep(5 * attempt)
                continue
            raise
    else:
        raise last_exc or RuntimeError("Failed to fetch upstream list.json")
    tracks = raw.get("tracks") if isinstance(raw, dict) else None
    if not isinstance(tracks, dict):
        raise ValueError("Unexpected list.json format: missing 'tracks' object")

    cleaned: Dict[str, str] = {}
    skipped_invalid = 0
    for k, v in tracks.items():
        tid = str(k).strip()
        audio_url = str(v).strip()
        if not tid or not audio_url or tid in cleaned:
            continue
        if not is_allowed_audio_url(audio_url):
            skipped_invalid += 1
            continue
        cleaned[tid] = audio_url
    if skipped_invalid:
        print(f"WARNING: Skipped {skipped_invalid} upstream URL(s) failing domain/scheme check.", file=sys.stderr)
    return cleaned


def load_existing_index(path: Path) -> Tuple[Dict[str, dict], Set[str], Set[str]]:
    if not path.exists():
        return {}, set(), set()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {}, set(), set()
    deduped: Dict[str, dict] = {}
    seen_ids: Set[str] = set()
    seen_norm_keys: Set[str] = set()
    for key, entry in data.items():
        if not isinstance(entry, dict):
            continue
        tid = str(entry.get("yandex_id", "")).strip()
        norm_key = make_key(entry.get("artist", ""), entry.get("title", ""))
        if tid and tid in seen_ids:
            continue
        if norm_key and norm_key != "|" and norm_key in seen_norm_keys:
            continue
        deduped[key] = entry
        if tid:
            seen_ids.add(tid)
        if norm_key and norm_key != "|":
            seen_norm_keys.add(norm_key)
    return deduped, seen_ids, seen_norm_keys


def load_betabd_keys(path: Path) -> Set[str]:
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return set()
    if not isinstance(data, dict):
        return set()
    keys: Set[str] = set()
    for entry in data.values():
        if isinstance(entry, dict) and entry.get("artist") and entry.get("title"):
            keys.add(make_key(entry["artist"], entry["title"]))
    return keys


def resolve_new_tracks(new_ids_map: Dict[str, str]) -> Tuple[Dict[str, dict], List[str]]:
    from yandex_music import Client

    client = Client().init()
    all_ids = list(new_ids_map.keys())
    resolved: Dict[str, dict] = {}
    unresolved: List[str] = []

    for batch_idx, batch in enumerate(chunked(all_ids, CHUNK_SIZE), start=1):
        print(f"[{batch_idx}] Fetching metadata for {len(batch)} new track(s)...")
        try:
            tracks = client.tracks(batch)
        except Exception as exc:
            print(f"  Batch error: {exc}", file=sys.stderr)
            unresolved.extend(batch)
            continue

        found_ids: Set[str] = set()
        for tr in tracks:
            tid = str(tr.id)
            found_ids.add(tid)
            artists = ", ".join(a.name for a in (tr.artists or []) if a.name)
            title = (tr.title or "").strip()
            if not artists or not title:
                unresolved.append(tid)
                continue
            key = make_key(artists, title)
            duration_sec = round((tr.duration_ms or 0) / 1000, 1)
            resolved[key] = {
                "yandex_id": tid,
                "artist": artists,
                "title": title,
                "duration_sec": duration_sec,
                "url": new_ids_map[tid],
            }

        for tid in batch:
            if tid not in found_ids:
                unresolved.append(tid)

    return resolved, unresolved


def notify_telegram(text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=15,
        )
    except Exception as exc:
        print(f"WARNING: Telegram notify failed: {exc}", file=sys.stderr)


def main() -> int:
    source_map = fetch_source_list(LIST_URL)
    index, seen_ids, seen_norm_keys = load_existing_index(INDEX_PATH)
    betabd_keys = load_betabd_keys(ROOT / "BetaBD.json")

    # Update URLs for already known IDs if changed upstream
    url_updates = 0
    for entry in index.values():
        if not isinstance(entry, dict):
            continue
        tid = str(entry.get("yandex_id", "")).strip()
        if tid in source_map and entry.get("url") != source_map[tid]:
            entry["url"] = source_map[tid]
            url_updates += 1

    new_ids_map = {tid: url for tid, url in source_map.items() if tid not in seen_ids}
    print(f"Upstream IDs: {len(source_map)}, already indexed: {len(seen_ids)}, new: {len(new_ids_map)}")

    added = 0
    overlap_with_betabd: List[str] = []
    unresolved: List[str] = []
    if new_ids_map:
        resolved, unresolved = resolve_new_tracks(new_ids_map)
        for key, entry in resolved.items():
            norm_key = make_key(entry.get("artist", ""), entry.get("title", ""))
            tid = str(entry.get("yandex_id", "")).strip()
            if tid in seen_ids or norm_key in seen_norm_keys or key in index:
                continue
            index[key] = entry
            seen_ids.add(tid)
            seen_norm_keys.add(norm_key)
            added += 1
            if norm_key in betabd_keys:
                overlap_with_betabd.append(f"{entry['artist']} — {entry['title']}")

    if added > 0 or url_updates > 0:
        INDEX_PATH.write_text(
            json.dumps(index, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"Updated index.json: +{added} new tracks, {url_updates} URL updates, total={len(index)}")
        if unresolved:
            print(f"Unresolved IDs ({len(unresolved)}): {', '.join(unresolved[:20])}")
        if added > 0:
            msg = (
                f"📦 <b>index.json обновлён</b>\n"
                f"Новых треков: <b>+{added}</b>\n"
                f"Всего в индексе: <b>{len(index)}</b>"
            )
            if overlap_with_betabd:
                safe_overlap = ", ".join(html.escape(x) for x in overlap_with_betabd[:5])
                msg += f"\n\nℹ️ Уже были в Beta-DB ({len(overlap_with_betabd)}): {safe_overlap}"
            notify_telegram(msg)
    else:
        print("No changes to index.json.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
