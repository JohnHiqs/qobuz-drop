"""Find Qobuz purchase downloads, unpack them safely, hand albums to a drop folder."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
import zipfile
from pathlib import Path

from .download import DownloadFailed, NothingToDo, download_album
from .library import Library
from .tags import flac_tags

AUDIO = {".flac", ".mp3", ".m4a", ".wav", ".aif", ".aiff", ".alac", ".dsf"}
FRAGMENTS = (".part", ".crdownload", ".download", ".tmp", ".!qb")
STAGING = ".qobuz-staging"
STABLE_SECONDS = 10
ACTIVE = ("queued", "running")

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "qobuz-drop"
STATE_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "qobuz-drop"

DEFAULT_CONFIG = {
    "drop_dir": str(Path.home() / "Music" / "Qobuz-Drop"),
    "watch_dirs": [str(Path.home() / "Downloads")],
    "archive_dir": "",  # empty: no archive copy. The original zip is never removed either way
    "auto": False,  # process new Qobuz downloads without clicking
    "workers": 2,
    "credential_store": "",  # keyring, eyaml or opsenv; empty: keyring, or eyaml where there is none
    "opsenv_path": "",  # the ops command of an opsenv checkout; enables opsenv as a credential store
    "login_browser": "",  # empty: first of Chrome, Chromium, Brave, Edge
    "format_id": 27,  # 27 hi-res max, 7 24/96, 6 CD FLAC, 5 MP3
    # Run after each album lands. Only settable in config.json, never from the web page.
    # Env: QOBUZ_DROP_DIR, QOBUZ_ALBUM_DIR. Example: "beet import -q \"$QOBUZ_ALBUM_DIR\""
    "post_drop_command": "",
}


def _safe_name(text):
    text = re.sub(r"\s*:\s+", " - ", text)
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", text).strip().strip(".")
    return re.sub(r"\s+", " ", text)[:180] or "Unknown"


def album_folder_name(tags, fallback):
    artist = tags.get("ALBUMARTIST") or tags.get("ARTIST")
    album = tags.get("ALBUM")
    if not (artist and album):
        return _safe_name(fallback)
    year = (tags.get("DATE") or "")[:4]
    name = f"{artist} - {album}"
    if year.isdigit():
        name += f" ({year})"
    return _safe_name(name)


class Store:
    """Config and state on disk, guarded by one lock."""

    def __init__(self, config_dir=CONFIG_DIR, state_dir=STATE_DIR):
        self.lock = threading.RLock()
        self.config_path = Path(config_dir) / "config.json"
        self.state_path = Path(state_dir) / "state.json"
        self.config = dict(DEFAULT_CONFIG)
        if self.config_path.exists():
            self.config.update(json.loads(self.config_path.read_text()))
        self.library = Library(Path(state_dir) / "library.db")
        self._import_state()

    def _import_state(self):
        """Take over the state.json of earlier versions once; the file is kept as state.json.imported."""
        if not self.state_path.exists():
            return
        for key, record in json.loads(self.state_path.read_text()).get("done", {}).items():
            self.library.mark_done(key, record)
            album_id = record.get("qobuz_album_id", "")
            if os.path.isdir(record.get("album_dir", "")):
                self.library.add_folder(record["album_dir"], "qobuz" if album_id else "zip", album_id)
        os.replace(self.state_path, self.state_path.with_name("state.json.imported"))

    def save_config(self, changes):
        allowed = {"drop_dir", "watch_dirs", "archive_dir", "auto", "workers", "format_id", "credential_store"}
        with self.lock:
            for key, value in changes.items():
                if key in allowed:
                    self.config[key] = value
            self.config["workers"] = max(1, min(4, int(self.config["workers"])))
            if int(self.config["format_id"]) not in (27, 7, 6, 5):
                self.config["format_id"] = 27
            _write_json(self.config_path, self.config)

    def claim(self, port=0):
        """Make this the only running copy. Returns None, or the port of the copy that already runs."""
        self.lock_file = open(self.state_path.with_name("lock"), "a+")  # noqa: SIM115 (held until exit)
        try:
            fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lock_file.seek(0)
            return int(self.lock_file.read() or 0)
        self.lock_file.truncate(0)
        self.lock_file.write(str(port))
        self.lock_file.flush()
        return None

    def mark_done(self, key, record):
        self.library.mark_done(key, record)


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    os.replace(tmp, path)


def source_key(path):
    st = path.stat()
    return hashlib.sha1(f"{path.resolve()}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()[:16]


def inspect_zip(path):
    """Describe a zip, or return None if it holds no audio."""
    try:
        with zipfile.ZipFile(path) as zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            audio = [i for i in infos if Path(i.filename).suffix.lower() in AUDIO]
            if not audio:
                return None
            tags = {}
            for info in sorted(audio, key=lambda i: i.filename):
                if info.filename.lower().endswith(".flac"):
                    with zf.open(info) as fh:
                        tags = flac_tags(fh)
                    break
            return {
                "tracks": len(audio),
                "bytes": sum(i.file_size for i in infos),
                "tags": tags,
                "inner": Path(audio[0].filename).parts[0] if len(Path(audio[0].filename).parts) > 1 else path.stem,
            }
    except (zipfile.BadZipFile, OSError):
        return {"tracks": 0, "bytes": 0, "tags": {}, "inner": path.stem, "broken": True}


def inspect_dir(path):
    audio = sorted(p for p in path.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO)
    if not audio:
        return None
    tags = {}
    for p in audio:
        if p.suffix.lower() == ".flac":
            with p.open("rb") as fh:
                tags = flac_tags(fh)
            break
    inner = audio[0].parent.name if audio[0].parent != path else path.name
    return {
        "tracks": len(audio),
        "bytes": sum(p.stat().st_size for p in path.rglob("*") if p.is_file()),
        "tags": tags,
        "inner": inner,
    }


def _unfinished(path):
    if any(path.with_name(path.name + ext).exists() for ext in FRAGMENTS):
        return True
    if path.is_dir() and any(p.name.endswith(FRAGMENTS) for p in path.rglob("*")):
        return True
    return time.time() - path.stat().st_mtime < STABLE_SECONDS


def scan(store):
    """List candidate purchase downloads in the watch folders."""
    cfg = store.config
    drop = Path(cfg["drop_dir"]).expanduser().resolve()
    done = store.library.done()
    owned = store.library.known()[2]
    found = []
    for watch in cfg["watch_dirs"]:
        watch = Path(watch).expanduser()
        if not watch.is_dir():
            continue
        for entry in sorted(watch.iterdir()):
            if entry.name.startswith((".", "_", "#", "@")) or entry.name.endswith(FRAGMENTS):
                continue
            try:
                if entry.resolve() == drop or drop in entry.resolve().parents:
                    continue
                if entry.is_file() and entry.suffix.lower() == ".zip":
                    info, kind = inspect_zip(entry), "zip"
                elif entry.is_dir():
                    info, kind = inspect_dir(entry), "folder"
                else:
                    continue
            except OSError:
                continue
            if not info:
                continue
            key = source_key(entry)
            tags = info["tags"]
            upc = tags.get("UPC")
            record = done.get(key)
            dup = None
            if upc and not record and len(owned.get(upc, ())) >= info["tracks"] > 0:
                dup = {"source": "database"}
            found.append(
                {
                    "key": key,
                    "path": str(entry),
                    "kind": kind,
                    "tracks": info["tracks"],
                    "bytes": info["bytes"],
                    "artist": tags.get("ALBUMARTIST") or tags.get("ARTIST") or "",
                    "album": tags.get("ALBUM") or info["inner"],
                    "year": (tags.get("DATE") or "")[:4],
                    "upc": upc or "",
                    "qobuz": bool(tags.get("QBZ:TID") or tags.get("QBZ_TID")),
                    "broken": bool(info.get("broken")),
                    "unfinished": _unfinished(entry),
                    "target": album_folder_name(tags, info["inner"]),
                    "done": record,
                    "duplicate_of": dup,
                    "mtime": entry.stat().st_mtime,
                }
            )
    # The same album as zip and as unpacked folder: offer the zip (it carries CRCs).
    by_upc = {}
    for c in found:
        if c["upc"] and not c["done"] and not c["duplicate_of"]:
            by_upc.setdefault(c["upc"], []).append(c)
    for group in by_upc.values():
        group.sort(key=lambda c: (c["kind"] != "zip", c["broken"], -c["tracks"]))
        for other in group[1:]:
            other["duplicate_of"] = {"source": group[0]["path"], "pending": True}
    found.sort(key=lambda c: c["mtime"], reverse=True)
    return found


class Job:
    def __init__(self, cand):
        self.id = uuid.uuid4().hex[:8]
        self.cand = cand
        self.status = "queued"  # queued, running, done, failed, stopped
        self.cancelled = False
        self.step = ""
        self.progress = 0.0
        self.message = ""
        self.result = None

    def view(self):
        c = self.cand
        return {
            "id": self.id,
            "key": c["key"],
            "kind": c["kind"],
            "label": f"{c['artist']} - {c['album']}" if c["artist"] else c["album"],
            "status": self.status,
            "step": self.step,
            "progress": round(self.progress, 3),
            "message": self.message,
            "result": self.result,
        }


class JobFailed(Exception):
    pass


class Processor:
    """Queue and worker threads: verify, unpack to staging, rename into the drop folder."""

    def __init__(self, store, log, client=None, resume=False):
        self.store = store
        self.log = log
        self.client = client  # callable returning a signed-in qobuz.Client
        self.resume = resume  # keep the queue on disk and pick it up again
        self.jobs = []
        self.lock = threading.Lock()
        self.cv = threading.Condition(self.lock)
        self.threads = []
        if resume:
            self._restore()
        self.ensure_workers()

    def _restore(self):
        library = self.store.library
        done, excluded = library.done(), library.excluded()
        for cand, status, message in library.queue():
            if cand.get("album_id") in excluded or (cand["kind"] != "qobuz" and cand["key"] in done):
                library.queue_remove(cand["key"])
                continue
            job = Job(cand)
            if status in ("failed", "stopped"):
                job.status, job.message = status, message
            self.jobs.append(job)
        waiting = sum(j.status == "queued" for j in self.jobs)
        if waiting:
            self.log(f"resuming {waiting} queued item(s) from the last run")

    def _save(self, job):
        if not self.resume:
            return
        if job.status == "done":
            self.store.library.queue_remove(job.cand["key"])
        else:
            self.store.library.queue_save(job.cand, job.status, job.message)

    def ensure_workers(self):
        want = int(self.store.config["workers"])
        while len(self.threads) < want:
            t = threading.Thread(target=self._worker, daemon=True)
            t.start()
            self.threads.append(t)

    def enqueue(self, cand):
        with self.lock:
            return self._enqueue(cand)

    def _enqueue(self, cand):
        for job in self.jobs:
            if job.cand["key"] == cand["key"] and job.status in ACTIVE:
                return job
        self.jobs = [j for j in self.jobs if j.cand["key"] != cand["key"] or j.status == "done"]
        job = Job(cand)
        self.jobs.append(job)
        self._save(job)
        self.cv.notify()
        return job

    def cancel(self, job_id):
        """Take a job out of the queue, or stop a running Qobuz download. Finished tracks stay in staging."""
        with self.lock:
            for job in self.jobs:
                if job.id != job_id:
                    continue
                if job.status == "queued":
                    job.status, job.message = "stopped", "stopped"
                    self._save(job)
                elif job.status == "running" and job.cand["kind"] == "qobuz":
                    job.cancelled, job.step = True, "stopping"

    def retry(self, job_id=None, fresh=False):
        """Queue one failed or stopped job again, or all failed ones. fresh: throw away its finished tracks first."""
        with self.lock:
            for job in list(self.jobs):
                if job.id != job_id if job_id else job.status != "failed":
                    continue
                if job.status not in ("failed", "stopped"):
                    continue
                if fresh and job.cand["kind"] == "qobuz":
                    _remove_stage(self._staging() / self._stage_name(job.cand))
                self._enqueue(job.cand)

    def forget(self, album_id):
        """Drop a failed or stopped album from the list, when the user hides it."""
        with self.lock:
            for job in list(self.jobs):
                if job.cand.get("album_id") == album_id and job.status not in ACTIVE:
                    self.jobs.remove(job)
                    self.store.library.queue_remove(job.cand["key"])

    # -- staging folders left behind by failed, stopped or crashed jobs --------
    def _staging(self):
        return Path(self.store.config["drop_dir"]).expanduser() / STAGING

    def _stage_name(self, cand):
        return f"qobuz-{cand['album_id']}-{cand.get('format_id', self.store.config['format_id'])}"

    def _leftovers(self):
        keep = {j.id for j in self.jobs}
        keep |= {self._stage_name(j.cand) for j in self.jobs if j.cand["kind"] == "qobuz" and j.status != "done"}
        try:
            return [p for p in self._staging().iterdir() if p.name not in keep and p.is_dir() and not p.is_symlink()]
        except OSError:
            return []

    def leftovers(self):
        """Unfinished downloads that no job in the list needs: how many, and their size."""
        with self.lock:
            folders = self._leftovers()
        size = 0
        for folder in folders:
            for root, _, files in os.walk(folder):
                for name in files:
                    try:
                        size += os.path.getsize(os.path.join(root, name))
                    except OSError:
                        pass
        return {"count": len(folders), "bytes": size}

    def clean_leftovers(self):
        with self.lock:  # nothing can start while folders are removed
            folders = self._leftovers()
            for folder in folders:
                _remove_stage(folder)
        self.log(f"removed {len(folders)} unfinished download(s)")

    def views(self):
        with self.lock:
            return [j.view() for j in self.jobs]

    def clear_finished(self):
        with self.lock:
            for job in self.jobs:
                if job.status not in ACTIVE and self.resume:
                    self.store.library.queue_remove(job.cand["key"])
            self.jobs = [j for j in self.jobs if j.status in ACTIVE]

    def active_keys(self):
        with self.lock:
            return {j.cand["key"] for j in self.jobs if j.status in ACTIVE}

    def _next(self):
        for job in self.jobs:
            if job.status == "queued":
                if job.cand["kind"] != "qobuz" or (self.client and self.client()):
                    return job
                job.step = "waiting for the Qobuz sign-in"
        return None

    def _worker(self):
        while True:
            with self.lock:
                while not (job := self._next()):
                    self.cv.wait(1)  # wake up by itself: signing in does not notify
                job.status, job.step = "running", ""
            try:
                self._run(job)
                status, message = "done", job.message
            except JobFailed as exc:
                status, message = "failed", str(exc)
            except Exception as exc:  # report, keep the worker alive
                status, message = "failed", f"{type(exc).__name__}: {exc}"
            if status == "failed" and job.cancelled:
                status, message = "stopped", "stopped (finished tracks are kept)"
            with self.lock:
                job.message, job.status = message, status
                self._save(job)
            if status == "done":
                job.progress = 1.0
                self.log(f"done: {job.result['album_dir']}")
            else:
                self.log(f"{status}: {job.cand['path']}: {message}")

    def _run(self, job):
        if job.cand["kind"] == "qobuz":
            return self._run_qobuz(job)
        cfg = dict(self.store.config)
        src = Path(job.cand["path"])
        if not src.exists():
            raise JobFailed("source is gone")
        if _unfinished(src):
            raise JobFailed("download not finished yet")
        drop = Path(cfg["drop_dir"]).expanduser()
        drop.mkdir(parents=True, exist_ok=True)
        stage = drop / STAGING / job.id
        stage.mkdir(parents=True)
        try:
            if job.cand["kind"] == "zip":
                album_src = self._unzip(job, src, stage)
            else:
                album_src = self._copy_dir(job, src, stage)
            job.step = "naming"
            tags = _first_tags(album_src)
            name = album_folder_name(tags, job.cand["album"])
            target = drop / name
            if target.exists():
                raise JobFailed(f"'{name}' is already in the drop folder")
            os.rename(album_src, target)  # same filesystem: atomic hand-off
            job.result = {"album_dir": str(target), "tracks": job.cand["tracks"]}
        finally:
            shutil.rmtree(stage, ignore_errors=True)
            try:
                (drop / STAGING).rmdir()
            except OSError:
                pass
        archived = ""
        if job.cand["kind"] == "zip" and cfg.get("archive_dir"):
            job.step = "archiving zip"
            archive = Path(cfg["archive_dir"]).expanduser()
            archive.mkdir(parents=True, exist_ok=True)
            dest = archive / f"{target.name}.zip"
            if dest.exists():
                if _sha256(dest) != _sha256(src):
                    raise JobFailed(f"album landed, but a different {dest.name} is already in the archive")
            else:
                tmp = dest.with_name(dest.name + ".part")
                shutil.copy2(src, tmp)
                if _sha256(tmp) != _sha256(src):
                    tmp.unlink()
                    raise JobFailed("album landed, but the archive copy did not verify")
                os.rename(tmp, dest)
            archived = str(dest)  # the original zip is never removed
        self.store.library.add_folder(target, job.cand["kind"])
        self.store.mark_done(
            job.cand["key"],
            {
                "source": str(src),
                "album_dir": str(target),
                "upc": tags.get("UPC", ""),
                "archived_zip": archived,
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            },
        )
        self._post_drop(job, cfg, drop, target)

    def _run_qobuz(self, job):
        cfg = dict(self.store.config)
        cand = job.cand
        client = self.client() if self.client else None
        if client is None:
            raise JobFailed("not signed in to Qobuz")
        drop = Path(cfg["drop_dir"]).expanduser()
        drop.mkdir(parents=True, exist_ok=True)
        format_id = cand.get("format_id", cfg["format_id"])
        # A fixed name: a failed or interrupted album resumes with the tracks it already has.
        stage = drop / STAGING / self._stage_name(cand)
        stage.mkdir(parents=True, exist_ok=True)
        again = bool(cand.get("again"))
        skip = frozenset() if again else self.store.library.known_ids()

        try:
            folder, tags, quality = download_album(
                client, cand["album_id"], cand["track_ids"], format_id, stage, job, skip
            )
        except NothingToDo as exc:
            _remove_stage(stage)
            job.message = str(exc)
            job.result = {"album_dir": "nothing downloaded, all tracks are already in the database", "tracks": 0}
            return
        except DownloadFailed as exc:
            raise JobFailed(f"{exc} (finished tracks are kept, try again to resume)") from None
        job.step = "naming"
        target = drop / album_folder_name(tags, cand["album"])
        names = {p.name for p in folder.iterdir()}
        if again:  # never overwrite: a deliberate second copy lands beside the first
            base, n = target.name, 2
            while target.exists():
                target, n = drop / f"{base} [{n}]", n + 1
        if target.exists():  # the rest of an album whose first part is still here
            clash = sorted(n for n in names if (target / n).exists() and Path(n).suffix.lower() in AUDIO)
            if clash:
                raise JobFailed(f"'{target.name}/{clash[0]}' is already in the drop folder")
            for name in names:
                if not (target / name).exists():
                    os.rename(folder / name, target / name)
        else:
            os.rename(folder, target)
        # Record first, tidy up second: a crash in between must not cause a second download.
        self.store.library.add_folder(target, "qobuz", cand["album_id"], names)
        _remove_stage(stage)
        tracks = sum(1 for n in names if Path(n).suffix.lower() in AUDIO)
        job.result = {"album_dir": str(target), "tracks": tracks, "quality": quality}
        self.store.mark_done(
            cand["key"],
            {
                "source": f"qobuz album {cand['album_id']}",
                "qobuz_album_id": cand["album_id"],
                "album_dir": str(target),
                "upc": tags.get("UPC", ""),
                "quality": quality,
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            },
        )
        self._post_drop(job, cfg, drop, target)

    def _unzip(self, job, src, stage):
        job.step = "checking CRC"
        with zipfile.ZipFile(src) as zf:
            bad = zf.testzip()
            if bad:
                raise JobFailed(f"CRC error in {bad}")
            infos = [i for i in zf.infolist() if not i.is_dir()]
            total = sum(i.file_size for i in infos) or 1
            done = 0
            job.step = "unpacking"
            for info in infos:
                rel = Path(info.filename)
                if rel.is_absolute() or ".." in rel.parts:
                    raise JobFailed(f"unsafe path in zip: {info.filename}")
                out = stage / "unpacked" / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as fin, open(out, "wb") as fout:
                    shutil.copyfileobj(fin, fout, 1 << 20)
                if out.stat().st_size != info.file_size:
                    raise JobFailed(f"size mismatch after unpacking {info.filename}")
                done += info.file_size
                job.progress = done / total
        return _album_root(stage / "unpacked")

    def _copy_dir(self, job, src, stage):
        job.step = "copying (original kept)"
        files = [p for p in src.rglob("*") if p.is_file()]
        total = sum(p.stat().st_size for p in files) or 1
        done = 0
        dest_root = stage / "copied" / src.name
        for p in files:
            out = dest_root / p.relative_to(src)
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, out)
            if out.stat().st_size != p.stat().st_size:
                raise JobFailed(f"size mismatch after copying {p.name}")
            done += p.stat().st_size
            job.progress = done / total
        return _album_root(stage / "copied")

    def _post_drop(self, job, cfg, drop, target):
        cmd = cfg.get("post_drop_command", "").strip()
        if not cmd:
            return
        job.step = "post-drop command"
        env = dict(os.environ, QOBUZ_DROP_DIR=str(drop), QOBUZ_ALBUM_DIR=str(target))
        proc = subprocess.run(["bash", "-c", cmd], env=env, capture_output=True, text=True, timeout=3600)
        tail = (proc.stdout + proc.stderr).strip().splitlines()[-5:]
        self.log(f"post-drop exit {proc.returncode}: " + " | ".join(tail))
        if proc.returncode:
            job.message = f"album landed; post-drop command exited {proc.returncode}"


def _remove_stage(stage):
    shutil.rmtree(stage, ignore_errors=True)
    try:
        stage.parent.rmdir()
    except OSError:
        pass


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _album_root(root):
    """Descend through single-folder wrappers to the folder that holds the album."""
    entries = [e for e in root.iterdir()]
    while len(entries) == 1 and entries[0].is_dir():
        root = entries[0]
        entries = list(root.iterdir())
    return root


def _first_tags(folder):
    for p in sorted(folder.rglob("*.flac")):
        with p.open("rb") as fh:
            return flac_tags(fh)
    return {}
