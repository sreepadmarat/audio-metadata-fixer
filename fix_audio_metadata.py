#!/usr/bin/env python3
"""
Audio File Metadata Fixer
=========================
Fixes filenames and metadata for FLAC, MP3, M4A/AAC, WAV, and OGG files.

- Fetches correct metadata from iTunes Search API (no key required)
- Writes corrected tags (title, artist, album, year, track number, genre)
- Renames each file to: Song Title.ext
- Parallel workers for maximum speed (tune with --workers)

Requirements:
    pip install mutagen requests

Usage:
    python fix_audio_metadata.py /path/to/music [--dry-run] [--verbose] [--workers N]
"""

import re
import sys
import ssl
import time
import argparse
import logging
import threading
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

ssl._create_default_https_context = ssl._create_unverified_context

try:
    from mutagen.flac import FLAC
    from mutagen.id3 import ID3, TIT2, TPE1, TALB, TDRC, TRCK, TCON, ID3NoHeaderError
    from mutagen.mp4 import MP4
    from mutagen.wave import WAVE
    from mutagen.oggvorbis import OggVorbis
except ImportError:
    sys.exit("Missing dependency: pip install mutagen")

try:
    import requests
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except ImportError:
    sys.exit("Missing dependency: pip install requests")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

ITUNES_API      = "https://itunes.apple.com/search"
# 0.8s TTFB measured on this machine. With 8 workers = ~8 req in-flight at once.
# Keep per-thread delay at 0 — the network latency itself is the natural throttle.
# Total throughput: ~8 / 0.8s = 10 req/s, well within iTunes limits.
DEFAULT_WORKERS = 4
SUPPORTED       = {".flac", ".mp3", ".m4a", ".aac", ".wav", ".ogg"}

rename_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Logging — thread-safe
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s  %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("fix_audio.log", encoding="utf-8")
    ]
)
log      = logging.getLogger(__name__)
log_lock = threading.Lock()

def tlog(level, msg):
    with log_lock:
        getattr(log, level)(msg)

# Per-thread requests session for connection reuse
_local = threading.local()

def get_session() -> requests.Session:
    if not hasattr(_local, "session"):
        s = requests.Session()
        s.verify = False
        _local.session = s
    return _local.session


# ---------------------------------------------------------------------------
# iTunes Search API
# ---------------------------------------------------------------------------

class RateLimitedError(Exception):
    pass


def itunes_search(title: str, artist: str = "", retries: int = 3) -> dict | None:
    """
    Search iTunes for a track.
    Raises RateLimitedError on persistent rate limiting to prevent wrong fallback matches.
    """
    term = f"{title} {artist}".strip() if artist else title
    params = {
        "term":    term,
        "media":   "music",
        "entity":  "song",
        "limit":   5,
        "country": "IN",
    }

    session = get_session()

    for attempt in range(1, retries + 1):
        try:
            resp = session.get(ITUNES_API, params=params, timeout=12)

            if resp.status_code == 200:
                break

            if resp.status_code in (403, 429, 500, 503):
                wait = attempt * 8   # 8s, 16s, 24s
                tlog("warning", f"  iTunes HTTP {resp.status_code} for: '{term}' — retrying in {wait}s ({attempt}/{retries})")
                time.sleep(wait)
                continue

            tlog("warning", f"  iTunes HTTP {resp.status_code} for: '{term}'")
            return None

        except Exception as e:
            wait = attempt * 8
            tlog("warning", f"  iTunes error: {e} — retrying in {wait}s ({attempt}/{retries})")
            time.sleep(wait)
    else:
        raise RateLimitedError(term)

    try:
        results = resp.json().get("results", [])
        if not results:
            return None

        title_lower = title.lower()
        best = next(
            (r for r in results if r.get("trackName", "").lower() == title_lower),
            results[0]
        )

        release_date = best.get("releaseDate", "")
        return {
            "title":  best.get("trackName", ""),
            "artist": best.get("artistName", ""),
            "album":  best.get("collectionName", ""),
            "year":   release_date[:4] if release_date else "",
            "track":  str(best.get("trackNumber", "")),
            "genre":  best.get("primaryGenreName", ""),
        }

    except Exception as e:
        tlog("warning", f"  iTunes parse error: {e}")
        return None


def search_metadata(tags: dict, filename_stem: str) -> dict | None:
    """
    Progressive iTunes queries:
    1. title (from tags) + artist
    2. title alone
    3. cleaned filename stem + artist
    4. cleaned filename stem alone
    Aborts on rate limit to prevent wrong matches.
    """
    title_hint  = tags.get("title", "").strip()
    artist_hint = tags.get("artist", "").strip()

    stem_clean = re.sub(r"^\d+[\s.\-_]+", "", filename_stem).strip()
    stem_clean = stem_clean.replace("_", " ").strip()
    stem_title = re.sub(r"\s*-\s*.+$", "", stem_clean).strip() or stem_clean

    attempts = []
    if title_hint and artist_hint:
        attempts.append((title_hint, artist_hint))
    if title_hint:
        attempts.append((title_hint, ""))
    if stem_title and stem_title.lower() != title_hint.lower():
        if artist_hint:
            attempts.append((stem_title, artist_hint))
        attempts.append((stem_title, ""))
    if stem_clean != stem_title and stem_clean.lower() != title_hint.lower():
        attempts.append((stem_clean, ""))

    seen = set()
    for title, artist in attempts:
        key = (title.lower(), artist.lower())
        if key in seen:
            continue
        seen.add(key)

        try:
            result = itunes_search(title, artist)
        except RateLimitedError:
            tlog("warning", f"  Rate limited — skipping to avoid wrong match")
            return None

        if result and result.get("title"):
            return result

    return None


# ---------------------------------------------------------------------------
# Tag reading
# ---------------------------------------------------------------------------

def get_existing_tags(path: Path) -> dict:
    ext  = path.suffix.lower()
    tags = {"title": "", "artist": "", "album": "", "year": "", "track": ""}
    try:
        if ext == ".mp3":
            try:
                audio = ID3(path)
            except ID3NoHeaderError:
                return tags
            tags["title"]  = str(audio.get("TIT2", ""))
            tags["artist"] = str(audio.get("TPE1", ""))
            tags["album"]  = str(audio.get("TALB", ""))
            tags["year"]   = str(audio.get("TDRC", ""))
            tags["track"]  = str(audio.get("TRCK", ""))

        elif ext == ".flac":
            audio = FLAC(path)
            tags["title"]  = (audio.get("title")       or [""])[0]
            tags["artist"] = (audio.get("artist")      or [""])[0]
            tags["album"]  = (audio.get("album")       or [""])[0]
            tags["year"]   = (audio.get("date")        or [""])[0]
            tags["track"]  = (audio.get("tracknumber") or [""])[0]

        elif ext in (".m4a", ".aac"):
            audio = MP4(path)
            tags["title"]  = (audio.get("\xa9nam") or [""])[0]
            tags["artist"] = (audio.get("\xa9ART") or [""])[0]
            tags["album"]  = (audio.get("\xa9alb") or [""])[0]
            tags["year"]   = (audio.get("\xa9day") or [""])[0]
            trk = audio.get("trkn")
            tags["track"]  = str(trk[0][0]) if trk else ""

        elif ext == ".wav":
            audio = WAVE(path)
            if audio.tags:
                tags["title"]  = str(audio.tags.get("TIT2", ""))
                tags["artist"] = str(audio.tags.get("TPE1", ""))
                tags["album"]  = str(audio.tags.get("TALB", ""))
                tags["year"]   = str(audio.tags.get("TDRC", ""))
                tags["track"]  = str(audio.tags.get("TRCK", ""))

        elif ext == ".ogg":
            audio = OggVorbis(path)
            tags["title"]  = (audio.get("title")       or [""])[0]
            tags["artist"] = (audio.get("artist")      or [""])[0]
            tags["album"]  = (audio.get("album")       or [""])[0]
            tags["year"]   = (audio.get("date")        or [""])[0]
            tags["track"]  = (audio.get("tracknumber") or [""])[0]

    except Exception as e:
        tlog("warning", f"Could not read tags from {path.name}: {e}")

    return {k: v.strip() for k, v in tags.items()}


# ---------------------------------------------------------------------------
# Tag writing
# ---------------------------------------------------------------------------

def write_tags(path: Path, data: dict, dry_run: bool) -> None:
    if dry_run:
        return

    ext = path.suffix.lower()
    try:
        if ext == ".mp3":
            try:
                audio = ID3(path)
            except ID3NoHeaderError:
                audio = ID3()
            audio["TIT2"] = TIT2(encoding=3, text=data["title"])
            audio["TPE1"] = TPE1(encoding=3, text=data["artist"])
            audio["TALB"] = TALB(encoding=3, text=data["album"])
            audio["TDRC"] = TDRC(encoding=3, text=data["year"])
            audio["TRCK"] = TRCK(encoding=3, text=data["track"])
            if data.get("genre"):
                audio["TCON"] = TCON(encoding=3, text=data["genre"])
            audio.save(path)

        elif ext == ".flac":
            audio = FLAC(path)
            audio["title"]       = data["title"]
            audio["artist"]      = data["artist"]
            audio["album"]       = data["album"]
            audio["date"]        = data["year"]
            audio["tracknumber"] = data["track"]
            if data.get("genre"):
                audio["genre"] = data["genre"]
            audio.save()

        elif ext in (".m4a", ".aac"):
            audio = MP4(path)
            audio["\xa9nam"] = [data["title"]]
            audio["\xa9ART"] = [data["artist"]]
            audio["\xa9alb"] = [data["album"]]
            audio["\xa9day"] = [data["year"]]
            if data["track"].isdigit():
                audio["trkn"] = [(int(data["track"]), 0)]
            if data.get("genre"):
                audio["\xa9gen"] = [data["genre"]]
            audio.save()

        elif ext == ".wav":
            audio = WAVE(path)
            if audio.tags is None:
                audio.add_tags()
            audio.tags["TIT2"] = TIT2(encoding=3, text=data["title"])
            audio.tags["TPE1"] = TPE1(encoding=3, text=data["artist"])
            audio.tags["TALB"] = TALB(encoding=3, text=data["album"])
            audio.tags["TDRC"] = TDRC(encoding=3, text=data["year"])
            audio.tags["TRCK"] = TRCK(encoding=3, text=data["track"])
            audio.save()

        elif ext == ".ogg":
            audio = OggVorbis(path)
            audio["title"]       = [data["title"]]
            audio["artist"]      = [data["artist"]]
            audio["album"]       = [data["album"]]
            audio["date"]        = [data["year"]]
            audio["tracknumber"] = [data["track"]]
            if data.get("genre"):
                audio["genre"] = [data["genre"]]
            audio.save()

    except Exception as e:
        tlog("error", f"  Failed to write tags to {path.name}: {e}")


# ---------------------------------------------------------------------------
# Rename (serialised to avoid race conditions)
# ---------------------------------------------------------------------------

def sanitize_filename(name: str) -> str:
    name = re.sub(r'[\\/*?:"<>|]', "", name)
    name = name.strip(". ")
    return name or "Unknown Title"


def rename_file(path: Path, new_title: str, dry_run: bool) -> Path:
    safe     = sanitize_filename(new_title)
    new_name = safe + path.suffix.lower()
    new_path = path.parent / new_name

    if new_path == path:
        return path

    with rename_lock:
        counter = 1
        while new_path.exists() and new_path != path:
            new_name = f"{safe} ({counter}){path.suffix.lower()}"
            new_path = path.parent / new_name
            counter += 1

        if dry_run:
            return new_path

        try:
            path.rename(new_path)
        except Exception as e:
            tlog("error", f"  Rename failed for '{path.name}': {e}")
            return path

    return new_path


# ---------------------------------------------------------------------------
# Per-file worker (runs in thread pool)
# ---------------------------------------------------------------------------

def process_file(args) -> tuple:
    """
    Process a single audio file: fetch metadata, write tags, rename.
    Returns (status, filepath, message) where status is 'ok'|'skipped'|'error'.
    """
    filepath, index, total, dry_run = args

    tlog("info", f"[{index}/{total}] {filepath.name}")

    existing  = get_existing_tags(filepath)
    corrected = search_metadata(existing, filepath.stem)

    if corrected is None:
        tlog("warning", f"  No match — keeping existing tags & name: {filepath.name}")
        return ("skipped", filepath, "no match")

    merged = {
        "title":  corrected["title"]  or existing["title"]  or filepath.stem,
        "artist": corrected["artist"] or existing["artist"] or "Unknown Artist",
        "album":  corrected["album"]  or existing["album"]  or "",
        "year":   corrected["year"]   or existing["year"]   or "",
        "track":  corrected["track"]  or existing["track"]  or "",
        "genre":  corrected.get("genre", ""),
    }

    tlog("info",
        f"  ✓ '{merged['title']}' by '{merged['artist']}'"
        + (f"  [{merged['album']}]" if merged["album"] else "")
        + (f"  ({merged['year']})" if merged["year"] else "")
    )

    write_tags(filepath, merged, dry_run)

    new_path = rename_file(filepath, merged["title"], dry_run)

    if not dry_run:
        if new_path != filepath:
            tlog("info", f"  Renamed: '{filepath.name}'  →  '{new_path.name}'")
        tlog("info",
            f"  Tags written → title='{merged['title']}' | artist='{merged['artist']}' | "
            f"album='{merged['album']}' | year='{merged['year']}' | genre='{merged['genre']}'"
        )
    else:
        tlog("info",
            f"  [DRY RUN] Rename: '{filepath.name}'  →  '{new_path.name}'\n"
            f"  [DRY RUN] Tags → title='{merged['title']}' | artist='{merged['artist']}' | "
            f"album='{merged['album']}' | year='{merged['year']}' | genre='{merged['genre']}'"
        )

    return ("ok", filepath, merged["title"])


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def process_directory(root: str, dry_run: bool, verbose: bool, workers: int) -> None:
    if verbose:
        log.setLevel(logging.DEBUG)

    root_path = Path(root).resolve()
    if not root_path.is_dir():
        sys.exit(f"Not a directory: {root_path}")

    all_files   = [p for p in root_path.rglob("*") if p.is_file()]
    audio_files = sorted(p for p in all_files if p.suffix.lower() in SUPPORTED)
    other_files = [p for p in all_files if p.suffix.lower() not in SUPPORTED]

    total = len(audio_files)
    log.info(f"Found {total} audio files under '{root_path}'")

    if other_files:
        summary = {}
        for f in other_files:
            ext = f.suffix.lower() or "(no extension)"
            summary[ext] = summary.get(ext, 0) + 1
        log.info("Skipping: " + ", ".join(f"{e}: {n}" for e, n in sorted(summary.items())))

    log.info(f"Using {workers} parallel workers  (estimated time: ~{int(total * 0.8 / workers)}s)\n")

    if dry_run:
        log.info("DRY RUN — no files will be modified.\n")

    ok = skipped = errors = 0
    start = time.time()

    task_args = [
        (filepath, i, total, dry_run)
        for i, filepath in enumerate(audio_files, 1)
    ]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(process_file, arg): arg for arg in task_args}
        for future in as_completed(futures):
            try:
                status, _, _ = future.result()
                if status == "ok":
                    ok += 1
                elif status == "skipped":
                    skipped += 1
                else:
                    errors += 1
            except Exception as e:
                errors += 1
                tlog("error", f"Unexpected error: {e}")

    elapsed = time.time() - start
    log.info("\n" + "=" * 55)
    log.info(f"Done in {elapsed:.1f}s  |  Fixed: {ok}  |  Skipped: {skipped}  |  Errors: {errors}")
    log.info(f"Full log saved to fix_audio.log")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Fix audio metadata and filenames using iTunes Search API."
    )
    parser.add_argument("directory",   help="Root folder to process (recursive)")
    parser.add_argument("--dry-run",   action="store_true",
                        help="Preview changes without modifying files")
    parser.add_argument("--verbose",   action="store_true",
                        help="Show debug output")
    parser.add_argument("--workers",   type=int, default=DEFAULT_WORKERS,
                        help=f"Parallel workers (default: {DEFAULT_WORKERS})")
    args = parser.parse_args()
    process_directory(args.directory, args.dry_run, args.verbose, args.workers)
