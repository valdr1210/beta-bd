#!/usr/bin/env python3
"""Sync index.json from Hazzz895/FckCensorData/list.json using the exact
normalize_text / make_key algorithm from track-index-builder/build_index.py.

Only resolves metadata via yandex-music for new track IDs not yet in index.json.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, List, Set, Tuple

import requests

ROOT = Path(__file__).resolve().parents[2]
INDEX_PATH = ROOT / "index.json"
LIST_URL = os.environ.get(
    "FCKCENSOR_LIST_URL",
    "https://raw.githubusercontent.com/Hazzz895/FckCensorData/main/list.json",
)
CHUNK_SIZE = 50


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
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    raw = resp.json()
    tracks = raw.get("tracks") if isinstance(raw, dict) else None
    if not isinstance(tracks, dict):
        raise ValueError("Unexpected list.json format: missing 'tracks' object")

    cleaned: Dict[str, str] = {}
    for k, v in tracks.items():
        tid = str(k).strip()
        audio_url = str(v).strip()
        if tid and audio_url and tid not in cleaned:
            cleaned[tid] = audio_url
    return cleaned


def load_existing_index(path: Path) -> Tuple[Dict[str, dict], Set[str]]:
    if not path.exists():
        return {}, set()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {}, set()
    seen_ids: Set[str] = set()
    for entry in data.values():
        if isinstance(entry, dict) and entry.get("yandex_id"):
            seen_ids.add(str(entry["yandex_id"]).strip())
    return data, seen_ids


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
    index, seen_ids = load_existing_index(INDEX_PATH)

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
    unresolved: List[str] = []
    if new_ids_map:
        resolved, unresolved = resolve_new_tracks(new_ids_map)
        for key, entry in resolved.items():
            if key not in index:
                index[key] = entry
                added += 1

    if added > 0 or url_updates > 0:
        INDEX_PATH.write_text(
            json.dumps(index, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"Updated index.json: +{added} new tracks, {url_updates} URL updates, total={len(index)}")
        if unresolved:
            print(f"Unresolved IDs ({len(unresolved)}): {', '.join(unresolved[:20])}")
        if added > 0:
            notify_telegram(
                f"📦 <b>index.json обновлён</b>\n"
                f"Новых треков: <b>+{added}</b>\n"
                f"Всего в индексе: <b>{len(index)}</b>"
            )
    else:
        print("No changes to index.json.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
