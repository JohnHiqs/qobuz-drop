"""Download one purchased album (or the purchased tracks of it) into a staging folder."""

import re
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.client import HTTPException

from .qobuz import UA, QobuzError
from .tags import read_audio, write_flac_tags, write_id3_tags

PARALLEL_TRACKS = 4


class DownloadFailed(Exception):
    pass


def _name(text, limit=120):
    text = re.sub(r"\s*:\s+", " - ", text)
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", text).strip().strip(".")
    return re.sub(r"\s+", " ", text)[:limit] or "Untitled"


def _fetch(url, dest, progress=None, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as out:
        expected = int(resp.headers.get("Content-Length") or 0)
        got = 0
        while chunk := resp.read(1 << 18):
            out.write(chunk)
            got += len(chunk)
            if progress:
                progress(len(chunk), expected)
    if expected and got != expected:
        raise DownloadFailed(f"{dest.name}: got {got} of {expected} bytes")
    return got


def album_tags(album, track):
    artist = (album.get("artist") or {}).get("name") or ""
    title = track.get("title") or ""
    if track.get("version"):
        title += f" ({track['version']})"
    album_title = album.get("title") or ""
    if album.get("version"):
        album_title += f" ({album['version']})"
    disc = track.get("media_number") or 1
    discs = album.get("media_count") or 1
    on_disc = sum(1 for t in album["tracks"]["items"] if (t.get("media_number") or 1) == disc)
    return [
        ("ALBUM", album_title),
        ("ALBUMARTIST", artist),
        ("TITLE", title),
        ("ARTIST", (track.get("performer") or {}).get("name") or artist),
        ("COMPOSER", (track.get("composer") or {}).get("name") or ""),
        ("TRACKNUMBER", f"{track.get('track_number') or 0}/{on_disc}"),
        ("DISCNUMBER", f"{disc}/{discs}"),
        ("DATE", (album.get("release_date_original") or "")[:4]),
        ("COPYRIGHT", album.get("copyright") or ""),
        ("GENRE", (album.get("genre") or {}).get("name") or ""),
        ("LABEL", (album.get("label") or {}).get("name") or ""),
        ("ISRC", track.get("isrc") or ""),
        ("UPC", album.get("upc") or ""),
        ("QBZ:TID", str(track["id"])),
    ]


class NothingToDo(Exception):
    pass


def _finished_tracks(folder):
    """{track id: path} of tracks an earlier, interrupted attempt completed."""
    found = {}
    for path in folder.iterdir():
        if path.suffix in (".part", ".tagging"):
            path.unlink()
        elif path.suffix in (".flac", ".mp3"):
            tid = read_audio(path)[0].get("QBZ:TID")
            if tid:
                found[tid] = path
    return found


def download_album(client, album_id, track_ids, format_id, dest_root, job, skip=frozenset()):
    """Fetch, verify and tag the tracks into dest_root/album; return (folder, tags, quality).

    Tracks in skip are left out. Tracks already finished in dest_root are reused.
    """
    job.step = "reading album"
    album = client.album(album_id)
    items = album.get("tracks", {}).get("items") or []
    wanted = items if track_ids is None else [t for t in items if t["id"] in set(track_ids)]
    if not wanted:
        raise DownloadFailed("no purchased tracks found on this album")
    wanted = [t for t in wanted if str(t["id"]) not in skip]
    if not wanted:
        raise NothingToDo("every track of this album is already in the database")
    tags = dict(album_tags(album, wanted[0]))
    discs = album.get("media_count") or 1
    folder = dest_root / "album"
    folder.mkdir(parents=True, exist_ok=True)
    finished_before = _finished_tracks(folder)

    cover = None
    image = (album.get("image") or {}).get("large")
    if image:
        try:
            tmp = folder / ".cover.part"
            _fetch(image, tmp)
            cover = tmp.read_bytes()
            tmp.unlink()
        except Exception:
            cover = None

    lock = threading.Lock()
    done_bytes = [0]
    finished = [0]

    def bump(n, _expected):
        if getattr(job, "cancelled", False):
            raise DownloadFailed("stopped")
        with lock:
            done_bytes[0] += n
        # Progress: whole tracks done, plus a nudge for bytes in flight.
        job.progress = min(0.99, (finished[0] + 0.5) / len(wanted))

    def one(track):
        tid = track["id"]
        if str(tid) in finished_before:
            with lock:
                finished[0] += 1
            return
        bump(0, 0)
        info = client.file_url(tid, format_id)
        if info.get("sample") or not info.get("url"):
            codes = {r.get("code") for r in info.get("restrictions") or []}
            if "SampleRestrictedByRightHolders" in codes:
                raise DownloadFailed(
                    f"the rights holders restricted '{track.get('title')}' to a preview, in any quality"
                )
            raise DownloadFailed(
                f"Qobuz offers only a preview of '{track.get('title')}' in this quality; try the quality you bought"
            )
        mime = info.get("mime_type") or ""
        ext = ".mp3" if "mpeg" in mime else ".flac"
        num = f"{track.get('track_number') or 0:02d}"
        if discs > 1:
            num = f"{track.get('media_number') or 1}-{num}"
        title = track.get("title") or str(tid)
        if track.get("version"):
            title += f" ({track['version']})"
        final = folder / f"{num} {_name(title)}{ext}"
        part = final.with_name(final.name + ".part")
        _fetch(info["url"], part, bump)
        with part.open("rb") as fh:
            head = fh.read(4)
        if ext == ".flac" and head != b"fLaC":
            raise DownloadFailed(f"{final.name}: not a FLAC file")
        tags = album_tags(album, track)
        (write_flac_tags if ext == ".flac" else write_id3_tags)(part, tags, cover)
        part.rename(final)
        with lock:
            finished[0] += 1
            job.progress = finished[0] / len(wanted)
            job.step = f"downloaded {finished[0]} of {len(wanted)} tracks"

    job.step = f"downloading {len(wanted)} tracks"
    with ThreadPoolExecutor(PARALLEL_TRACKS) as pool:
        futures = [pool.submit(one, t) for t in wanted]
        try:
            for fut in as_completed(futures):
                fut.result()
        except (QobuzError, DownloadFailed, OSError, HTTPException) as exc:
            for f in futures:
                f.cancel()
            raise DownloadFailed(str(exc)) from None

    for goodie in album.get("goodies") or []:
        url = goodie.get("url") or goodie.get("original_url")
        if url and url.lower().split("?")[0].endswith(".pdf"):
            try:
                _fetch(url, folder / f"{_name(goodie.get('name') or 'Booklet')}.pdf", timeout=120)
            except Exception:
                pass  # a booklet is a bonus, not a reason to fail the album

    sample = next(p for p in sorted(folder.iterdir()) if p.suffix in (".flac", ".mp3"))
    _, bits, rate = read_audio(sample)
    quality = f"{bits}-bit/{rate:g} kHz" if bits else "MP3"
    return folder, tags, quality
