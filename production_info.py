#!/usr/bin/env python3
"""
production_info.py — MusicBrainz production credit fetcher and cache.

Fetches producer / mix engineer / studio from MusicBrainz relationship data
for each recording on a disc.  Everything is stored in SQLite; the render
path only reads the cache (no network on the main thread).

Usage:
    pi = ProductionInfo()
    pi.prefetch(recording_mbids, release_mbid)   # call after disc load
    line = pi.get(recording_mbid, release_mbid)  # call per frame (instant)
"""

import logging
import os
import sqlite3
import threading
import time
from datetime import datetime
from typing import List, Optional

import requests

log = logging.getLogger("prod_info")

_DATA_DIR = os.path.expanduser("~/.local/share/musicplayer")
PROD_DB   = os.path.join(_DATA_DIR, "disc_cache.db")   # same DB as metadata

MB_BASE = "https://musicbrainz.org/ws/2"
HEADERS = {
    "User-Agent": "HiFiBerryMusicPlayer/2.0 (hifiberry@localhost)",
    "Accept":     "application/json",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS production_cache (
    mbid       TEXT PRIMARY KEY,
    prod_line  TEXT NOT NULL DEFAULT '',
    fetched_at TEXT NOT NULL
);
"""

_MAX_CHARS = 44


class ProductionInfo:
    def __init__(self):
        os.makedirs(_DATA_DIR, exist_ok=True)
        self._conn = sqlite3.connect(PROD_DB, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        self._lock = threading.Lock()

    # ── Public API (render path — cache only, instant) ────────────────────────

    def get(self, recording_mbid: str, release_mbid: str = "") -> str:
        """Return cached production line for this track, or ''."""
        with self._lock:
            if recording_mbid:
                row = self._conn.execute(
                    "SELECT prod_line FROM production_cache WHERE mbid = ?",
                    (recording_mbid,)
                ).fetchone()
                if row is not None and row[0]:
                    return row[0]
            if release_mbid:
                row = self._conn.execute(
                    "SELECT prod_line FROM production_cache WHERE mbid = ?",
                    (release_mbid,)
                ).fetchone()
                if row is not None:
                    return row[0]   # release-level fallback (even if '')
        return ""

    def prefetch(self, recording_mbids: List[str], release_mbid: str = ""):
        """Spawn a background thread to fill the cache.  Non-blocking."""
        t = threading.Thread(
            target=self._prefetch_worker,
            args=(list(recording_mbids), release_mbid),
            daemon=True,
            name="prod-prefetch",
        )
        t.start()

    # ── Background worker ─────────────────────────────────────────────────────

    def _prefetch_worker(self, recording_mbids: List[str], release_mbid: str):
        for mbid in recording_mbids:
            if not mbid or self._is_cached(mbid):
                continue
            time.sleep(1)   # MusicBrainz rate limit: 1 req/s
            try:
                data = self._fetch_rels("recording", mbid)
                self._store(mbid, _format_credits(data))
            except Exception as e:
                log.debug("prefetch recording %s: %s", mbid[:8], e)
                # Don't store on network error → will retry on next disc insert

        if release_mbid and not self._is_cached(release_mbid):
            time.sleep(1)
            try:
                data = self._fetch_rels("release", release_mbid)
                self._store(release_mbid, _format_credits(data))
            except Exception as e:
                log.debug("prefetch release %s: %s", release_mbid[:8], e)

    def _is_cached(self, mbid: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM production_cache WHERE mbid = ?", (mbid,)
            ).fetchone() is not None

    def _fetch_rels(self, entity: str, mbid: str) -> dict:
        url = f"{MB_BASE}/{entity}/{mbid}"
        r = requests.get(url, params={"inc": "artist-rels+place-rels", "fmt": "json"},
                         headers=HEADERS, timeout=12)
        r.raise_for_status()
        return r.json()

    def _store(self, mbid: str, line: str):
        ts = datetime.utcnow().isoformat()
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO production_cache (mbid, prod_line, fetched_at)"
                " VALUES (?, ?, ?)",
                (mbid, line, ts)
            )
            self._conn.commit()
        if line:
            log.info("Prod [%s…]: %r", mbid[:8], line)
        else:
            log.debug("Prod [%s…]: (no data)", mbid[:8])


# ── Formatting helpers ────────────────────────────────────────────────────────

def _format_credits(data: dict) -> str:
    """Extract producer / mix engineer / studio from a MB relations dict."""
    rels       = data.get("relations", [])
    producers: List[str] = []
    mixers:    List[str] = []
    studios:   List[str] = []

    for r in rels:
        rtype       = r.get("type", "").lower()
        target_type = r.get("target-type", "")

        if target_type == "artist":
            name = (r.get("artist") or {}).get("name", "")
            if not name:
                continue
            if rtype == "producer":
                producers.append(name)
            elif rtype == "mix":
                mixers.append(name)
            elif rtype == "engineer":
                attrs = [a.lower() for a in r.get("attributes", [])]
                if any(a in ("mix", "mixing") for a in attrs):
                    mixers.append(name)

        elif target_type == "place":
            pname = (r.get("place") or {}).get("name", "")
            if pname and rtype in ("recorded at", "mixed at", "engineered at",
                                   "mastered at"):
                studios.append(_shorten_studio(pname))

    producers = _dedup(producers)
    mixers    = _dedup(mixers)
    studio    = studios[0] if studios else ""

    same = set(producers) == set(mixers) and bool(producers)
    parts: List[str] = []

    if same:
        label = "Prod+Mix: " + ", ".join(producers[:2])
        if len(label) > _MAX_CHARS:
            label = "Prod+Mix: " + producers[0]
        parts.append(label)
    elif producers:
        label = "Prod: " + ", ".join(producers[:2])
        if len(label) > _MAX_CHARS:
            label = "Prod: " + producers[0]
        parts.append(label)
        if mixers and mixers[0] not in set(producers):
            mix_part = "Mix: " + mixers[0]
            candidate = " · ".join(parts) + " · " + mix_part
            if len(candidate) <= _MAX_CHARS:
                parts.append(mix_part)
    elif mixers:
        parts.append("Mix: " + mixers[0])

    base = " · ".join(parts)
    if studio:
        sep = " · " if base else ""
        with_studio = base + sep + studio
        if len(with_studio) <= _MAX_CHARS:
            return with_studio

    return base[:_MAX_CHARS]


def _shorten_studio(name: str) -> str:
    for suffix in (" Recording Studios", " Recording Studio", " Studios",
                   " Studio", " Recordings", " Sound", " Records"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _dedup(lst: List[str]) -> List[str]:
    seen: set = set()
    out: List[str] = []
    for x in lst:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out
