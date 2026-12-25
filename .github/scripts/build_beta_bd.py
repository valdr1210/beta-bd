#!/usr/bin/env python3
"""Build BetaBD.json in the exact same normalized artist|title -> entry format as index.json.

Uses the same normalize_text / make_key algorithm as track-index-builder/build_index.py,
and probes exact duration_sec via ffprobe when available.

Usage:
    python build_beta_bd.py
    python build_beta_bd.py --base-url https://raw.githubusercontent.com/valdr1210/beta-bd/refs/heads/main/tracks
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MAP = ROOT / "tracks_map.json"
DEFAULT_TRACKS_DIR = ROOT / "tracks"
DEFAULT_OUTPUT = ROOT / "BetaBD.json"
DEFAULT_BASE_URL = "https://raw.githubusercontent.com/valdr1210/beta-bd/refs/heads/main/tracks"


def normalize_text(value: str) -> str:
    text = str(value or "").lower().strip()
    text = re.sub(r"\s*[\(\[]\s*(?:feat\.?|ft\.?)[^)\]]*[\)\]]", "", text)
    text = re.sub(r"\s+(?:feat\.?|ft\.?)\s+.*$", "", text)
    text = re.sub(r"[^\w\sа-яё]+", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def make_key(artist: str, title: str) -> str:
    return f"{normalize_text(artist)}|{normalize_text(title)}"


def probe_duration(path: Path) -> float | None:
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


def build_index(records: List[dict], tracks_dir: Path, base_url: str) -> Dict[str, dict]:
    base = base_url.rstrip("/")
    index: Dict[str, dict] = {}
    for rec in records:
        file_id = str(rec["file"]).strip()
        artist = str(rec["artist"]).strip()
        title = str(rec["title"]).strip()
        if not file_id or not artist or not title:
            continue

        key = make_key(artist, title)
        if key in index:
            continue

        duration_sec = rec.get("duration_sec")
        track_path = (tracks_dir / file_id).resolve()
        if not track_path.is_relative_to(tracks_dir.resolve()):
            continue
        if track_path.is_file():
            probed = probe_duration(track_path)
            if probed is not None:
                duration_sec = probed

        entry = {
            "id": file_id,
            "artist": artist,
            "title": title,
            "duration_sec": round(float(duration_sec or 0.0), 1),
            "url": f"{base}/{file_id}",
        }
        if rec.get("removed"):
            entry["removed"] = True
        if rec.get("album"):
            entry["album"] = str(rec["album"]).strip()
        if rec.get("track_num") is not None:
            entry["track_num"] = int(rec["track_num"])
        if rec.get("cover_url"):
            entry["cover_url"] = str(rec["cover_url"]).strip()
        if rec.get("year") is not None:
            entry["year"] = int(rec["year"])
        index[key] = entry
    return index


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate BetaBD.json from tracks_map.json")
    parser.add_argument("--map", type=Path, default=DEFAULT_MAP, help="Path to tracks_map.json")
    parser.add_argument("--tracks-dir", type=Path, default=DEFAULT_TRACKS_DIR, help="Directory with audio files")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Output JSON path")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="Base raw URL for track files")
    args = parser.parse_args()

    records = json.loads(args.map.read_text(encoding="utf-8"))
    if not isinstance(records, list):
        raise SystemExit("tracks_map.json must be a JSON array")

    tracks_dir = args.tracks_dir
    if not tracks_dir.exists() and (ROOT / "music").exists():
        tracks_dir = ROOT / "music"

    index = build_index(records, tracks_dir, args.base_url)
    args.output.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Done: {len(index)} entries -> {args.output}")


if __name__ == "__main__":
    main()
