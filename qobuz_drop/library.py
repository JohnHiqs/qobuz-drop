"""SQLite record of every track already downloaded, so nothing is fetched twice.

A track stays known after its file is moved or renamed: the drop folder is
only a stop on the way to the library, so a missing file never means "fetch again".
"""

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

from .tags import AUDIO_TAGGED, read_audio

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    track_id TEXT PRIMARY KEY,          -- Qobuz track id (QBZ:TID)
    album_id TEXT NOT NULL DEFAULT '',  -- empty when only known from a file's tags
    upc TEXT NOT NULL DEFAULT '',
    artist TEXT, album TEXT, title TEXT, isrc TEXT,
    file TEXT,                          -- where it was put or found
    bytes INTEGER, bit_depth INTEGER, sampling_rate REAL,
    source TEXT,                        -- qobuz, zip, folder or index
    at TEXT
);
CREATE INDEX IF NOT EXISTS tracks_album ON tracks (album_id);
CREATE INDEX IF NOT EXISTS tracks_upc ON tracks (upc);
CREATE TABLE IF NOT EXISTS done (key TEXT PRIMARY KEY, record TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS hidden (album_id TEXT PRIMARY KEY, at TEXT);
CREATE TABLE IF NOT EXISTS queue (key TEXT PRIMARY KEY, cand TEXT NOT NULL, status TEXT, message TEXT);
"""


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


class Library:
    def __init__(self, path):
        self.lock = threading.RLock()
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.db.row_factory = sqlite3.Row
        with self.lock, self.db:
            self.db.executescript(SCHEMA)

    # -- jobs (one record per processed zip, folder or album) ------------------
    def mark_done(self, key, record):
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO done VALUES (?, ?)", (key, json.dumps(record, ensure_ascii=False)))

    def done(self):
        with self.lock:
            return {r["key"]: json.loads(r["record"]) for r in self.db.execute("SELECT * FROM done")}

    # -- the queue, so that a restart or crash loses nothing ---------------------
    def queue_save(self, cand, status="queued", message=""):
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO queue VALUES (?, ?, ?, ?) ON CONFLICT (key) DO UPDATE"
                " SET cand = excluded.cand, status = excluded.status, message = excluded.message",
                (cand["key"], json.dumps(cand, ensure_ascii=False), status, message),
            )

    def queue_remove(self, key):
        with self.lock, self.db:
            self.db.execute("DELETE FROM queue WHERE key = ?", (key,))

    def queue(self):
        with self.lock:
            rows = self.db.execute("SELECT * FROM queue ORDER BY rowid").fetchall()
        return [(json.loads(r["cand"]), r["status"], r["message"]) for r in rows]

    # -- purchases marked as not downloadable (the table is called "hidden" since 0.1) --
    def exclude(self, album_id, excluded=True):
        with self.lock, self.db:
            if excluded:
                self.db.execute("INSERT OR IGNORE INTO hidden VALUES (?, ?)", (album_id, now()))
            else:
                self.db.execute("DELETE FROM hidden WHERE album_id = ?", (album_id,))

    def excluded(self):
        with self.lock:
            return {r["album_id"] for r in self.db.execute("SELECT album_id FROM hidden")}

    # -- tracks ----------------------------------------------------------------
    def add_folder(self, folder, source, album_id="", names=None):
        """Record every audio file with a Qobuz track id below folder; return (new, known, without id)."""
        rows, without = [], 0
        for root, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if not d.startswith((".", "@", "#recycle"))]
            for name in files:
                path = Path(root) / name
                if path.suffix.lower() not in AUDIO_TAGGED or (names is not None and name not in names):
                    continue
                try:
                    tags, bits, rate = read_audio(path)
                    size = path.stat().st_size
                except (OSError, ValueError, IndexError):
                    without += 1
                    continue
                tid = tags.get("QBZ:TID") or tags.get("QBZ_TID")
                if not tid:
                    without += 1
                    continue
                artist = tags.get("ALBUMARTIST") or tags.get("ARTIST") or ""
                rows.append(
                    (str(tid), str(album_id), tags.get("UPC", ""), artist, tags.get("ALBUM", ""))
                    + (tags.get("TITLE", ""), tags.get("ISRC", ""), str(path), size, bits, rate, source, now())
                )
        with self.lock, self.db:
            before = self._count()
            # An index run only adds what is unknown; a download updates the record.
            verb = "INSERT OR IGNORE" if source == "index" else "INSERT OR REPLACE"
            self.db.executemany(f"{verb} INTO tracks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            new = self._count() - before
        return new, len(rows) - new, without

    def _count(self):
        return self.db.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]

    def count(self):
        with self.lock:
            return self._count()

    def known(self):
        """Track ids as {track_id}, {album_id: ids} and {upc: ids}."""
        ids, by_album, by_upc = set(), {}, {}
        with self.lock:
            rows = self.db.execute("SELECT track_id, album_id, upc FROM tracks").fetchall()
        for r in rows:
            ids.add(r["track_id"])
            if r["album_id"]:
                by_album.setdefault(r["album_id"], set()).add(r["track_id"])
            if r["upc"]:
                by_upc.setdefault(r["upc"], set()).add(r["track_id"])
        return ids, by_album, by_upc

    def known_ids(self):
        return self.known()[0]


def have_tracks(purchase, known):
    """(tracks we have, tracks bought) for one entry of the purchase list."""
    ids, by_album, by_upc = known
    if purchase["track_ids"] is not None:
        bought = {str(t) for t in purchase["track_ids"]}
        return len(bought & ids), len(bought)
    have = by_album.get(purchase["album_id"], set()) | by_upc.get(purchase["upc"], set())
    return min(len(have), purchase["tracks_total"]), purchase["tracks_total"]
