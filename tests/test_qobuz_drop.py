"""Offline checks of downloads, database and credentials: python3 -m unittest"""

import functools
import http.server
import json
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from qobuz_drop import credentials, server
from qobuz_drop.core import Processor, Store
from qobuz_drop.library import have_tracks
from qobuz_drop.tags import read_audio, write_id3_tags


def flac():
    info = struct.pack(">HH", 4096, 4096) + bytes(6)
    info += ((44100 << 44) | (1 << 41) | (15 << 36) | 1000).to_bytes(8, "big") + bytes(16)
    return b"fLaC" + b"\x80" + len(info).to_bytes(3, "big") + info + b"audio" * 5000


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class FakeQobuz:
    def __init__(self, base):
        self.base, self.fetched, self.broken = base, [], set()

    def album(self, album_id):
        tracks = [{"id": i, "title": f"Song {i}", "track_number": i, "media_number": 1} for i in (1, 2, 3)]
        return {
            "id": album_id, "title": "Album", "upc": "U1", "artist": {"name": "Artist"}, "media_count": 1,
            "release_date_original": "2024-01-01", "tracks": {"items": tracks},
        }  # fmt: skip

    def file_url(self, track_id, format_id):
        if track_id in self.broken:
            return {"sample": True}
        self.fetched.append(track_id)
        return {"url": self.base + "a.flac", "mime_type": "audio/flac"}


class Downloads(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "srv").mkdir()
        (self.root / "srv/a.flac").write_bytes(flac())
        handler = functools.partial(Quiet, directory=self.root / "srv")
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.qobuz = FakeQobuz(f"http://127.0.0.1:{srv.server_port}/")
        self.drop = self.root / "drop"
        self.open()

    def open(self):
        """Also stands for a restart: everything comes back from disk."""
        self.store = Store(self.root / "cfg", self.root / "data")
        self.store.config["drop_dir"] = str(self.drop)
        self.proc = Processor(self.store, lambda line: None, client=lambda: self.qobuz)

    def get(self, track_ids=None, again=False):
        self.qobuz.fetched = []
        cand = {"key": "qobuz-A", "kind": "qobuz", "album_id": "A", "artist": "Artist", "album": "Album"}
        job = self.proc.enqueue(cand | {"path": "qobuz:A", "format_id": 27, "track_ids": track_ids, "again": again})
        while job.status in ("queued", "running"):
            time.sleep(0.01)
        return job

    def purchase(self, track_ids=None):
        return {"album_id": "A", "upc": "U1", "tracks_total": 3, "track_ids": track_ids}

    def test_skips_known_tracks_after_restart_and_after_files_moved(self):
        self.assertEqual(self.get().status, "done")
        self.assertEqual(sorted(self.qobuz.fetched), [1, 2, 3])
        (self.drop / "Artist - Album (2024)").rename(self.root / "sorted")
        self.open()
        self.assertEqual(self.get().status, "done")
        self.assertEqual(self.qobuz.fetched, [])
        self.assertEqual(have_tracks(self.purchase(), self.store.library.known()), (3, 3))

    def test_only_missing_tracks(self):
        self.get([1])
        self.assertEqual(have_tracks(self.purchase(), self.store.library.known()), (1, 3))
        self.assertEqual(self.get().status, "done")
        self.assertEqual(sorted(self.qobuz.fetched), [2, 3])
        self.assertEqual(len(list((self.drop / "Artist - Album (2024)").iterdir())), 3)

    def test_failed_album_resumes(self):
        self.qobuz.broken = {3}
        self.assertEqual(self.get().status, "failed")
        kept = len(list(self.drop.glob(".qobuz-staging/*/album/*.flac")))
        self.assertEqual(self.store.library.count(), 0)
        self.qobuz.broken = set()
        self.open()
        self.assertEqual(self.get().status, "done")
        self.assertEqual(len(self.qobuz.fetched), 3 - kept)
        self.assertFalse((self.drop / ".qobuz-staging").exists())

    def cand(self, album="A"):
        cand = {"key": f"qobuz-{album}", "kind": "qobuz", "album_id": album, "artist": "Artist", "album": "Album"}
        return cand | {"path": f"qobuz:{album}", "format_id": 27, "track_ids": None}

    def resume(self, client=None):
        self.store = Store(self.root / "cfg", self.root / "data")
        self.store.config["drop_dir"] = str(self.drop)
        self.signed_in = signed_in = [client]  # one per run, so an earlier run stays signed out
        self.proc = Processor(self.store, lambda line: None, client=lambda: signed_in[0], resume=True)

    def wait(self, *want):
        end = time.time() + 10
        while [v["status"] for v in self.proc.views()] != list(want):
            self.assertLess(time.time(), end, self.proc.views())
            time.sleep(0.01)

    def test_queue_survives_restart_and_waits_for_sign_in(self):
        self.resume()
        self.proc.enqueue(self.cand())
        self.resume()
        time.sleep(0.05)
        self.assertEqual([v["status"] for v in self.proc.views()], ["queued"])
        self.signed_in[0] = self.qobuz
        self.wait("done")
        self.assertEqual(self.store.library.queue(), [])

    def test_failed_job_comes_back_and_can_be_retried_or_started_over(self):
        self.qobuz.broken = {3}
        self.resume(self.qobuz)
        self.proc.enqueue(self.cand())
        self.wait("failed")
        self.resume(self.qobuz)
        self.wait("failed")
        self.assertEqual(self.proc.leftovers()["count"], 0)  # still needed by the job
        self.qobuz.broken, self.qobuz.fetched = set(), []
        self.proc.retry(self.proc.jobs[0].id, fresh=True)
        self.wait("done")
        self.assertEqual(sorted(self.qobuz.fetched), [1, 2, 3])

    def test_cancel_running_then_clean_up(self):
        started, go = threading.Event(), threading.Event()
        real = self.qobuz.file_url

        def slow(*args):
            started.set()
            go.wait(5)
            return real(*args)

        self.qobuz.file_url = slow
        self.resume(self.qobuz)
        self.proc.enqueue(self.cand())
        self.assertTrue(started.wait(5))
        self.proc.clean_leftovers()  # must not touch a running download
        self.assertTrue(list(self.drop.glob(".qobuz-staging/qobuz-A-27")))
        self.proc.cancel(self.proc.jobs[0].id)
        go.set()
        self.wait("stopped")
        self.proc.clear_finished()
        self.assertEqual(self.proc.leftovers()["count"], 1)
        self.proc.clean_leftovers()
        self.assertFalse((self.drop / ".qobuz-staging").exists())
        self.assertEqual(self.store.library.queue(), [])

    def test_cancelled_and_hidden_do_not_start_at_the_next_run(self):
        self.resume()
        for album in "AB":
            self.proc.enqueue(self.cand(album))
        self.proc.cancel(self.proc.jobs[0].id)
        self.store.library.exclude("B")
        self.resume(self.qobuz)
        self.wait("stopped")

    def test_app_picks_up_the_saved_queue(self):
        self.store.library.queue_save(self.cand())
        app = server.App(self.store)
        app.client = self.qobuz
        self.proc = app.processor
        self.wait("done")

    def test_only_one_copy_runs(self):
        self.assertIsNone(self.store.claim(1234))
        self.assertEqual(Store(self.root / "cfg", self.root / "data").claim(1), 1234)

    def test_again_downloads_all_beside_the_old_copy(self):
        self.get()
        self.assertEqual(self.get(again=True).status, "done")
        self.assertEqual(sorted(self.qobuz.fetched), [1, 2, 3])
        self.assertEqual(
            sorted(p.name for p in self.drop.iterdir()), ["Artist - Album (2024)", "Artist - Album (2024) [2]"]
        )
        self.assertEqual(self.store.library.count(), 3)

    def test_index_existing_folder(self):
        self.get()
        old = self.drop / "Artist - Album (2024)"
        store = Store(self.root / "cfg2", self.root / "data2")
        self.assertEqual(store.library.add_folder(old, "index"), (3, 0, 0))
        self.assertEqual(store.library.add_folder(old, "index"), (0, 3, 0))
        self.assertEqual(have_tracks(self.purchase(), store.library.known()), (3, 3))

    def test_imports_old_state(self):
        self.get()
        data = self.root / "data3"
        data.mkdir()
        rec = {"qobuz_album_id": "A", "album_dir": str(self.drop / "Artist - Album (2024)")}
        (data / "state.json").write_text(json.dumps({"done": {"qobuz-A-27": rec}}))
        store = Store(self.root / "cfg3", data)
        self.assertEqual(store.library.count(), 3)
        self.assertTrue((data / "state.json.imported").exists())

    def test_excluded_survives_restart_and_is_never_queued(self):
        self.store.library.exclude("A")
        self.open()
        self.assertEqual(self.store.library.excluded(), {"A"})
        app = server.App(self.store)
        queued = []
        app.processor.enqueue = queued.append
        app.purchases = [{"album_id": "A"}, {"album_id": "B"}]
        self.assertEqual(app.qobuz_enqueue(["A", "B"], 6, again=True), 1)
        self.assertEqual([c["album_id"] for c in queued], ["B"])
        self.store.library.exclude("A", False)
        self.assertEqual(app.qobuz_enqueue(["A"], 6), 1)

    def test_mp3_tags_round_trip(self):
        mp3 = self.root / "a.mp3"
        mp3.write_bytes(b"\xff\xfb" + b"x" * 1000)
        write_id3_tags(mp3, [("TITLE", "Tür"), ("QBZ:TID", "42"), ("UPC", "U1")])
        tags = read_audio(mp3)[0]
        self.assertEqual((tags["TITLE"], tags["QBZ:TID"], tags["UPC"]), ("Tür", "42", "U1"))


class Credentials(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.places = {"keyring": {}, "opsenv": {}}
        self.broken = set()

        class FakeClient:
            def login(self, token=None, email=None, password=None):
                if token is None and password != "right":
                    raise server.QobuzError("refused", 401)
                self.token, self.user = token or "from-password", {"email": "me@example.org"}
                return "user"

            def purchases(self):
                return []

        real_load, real_save = credentials.load, credentials.save

        def load(store):
            return real_load(store) if store == "eyaml" else dict(self.places[store])

        def save(store, values):
            if store in self.broken:
                raise credentials.CredentialError("locked")
            if store == "eyaml":
                return real_save(store, values)
            merged = self.places[store] | values
            self.places[store] = {k: v for k, v in merged.items() if v}
            return load(store)

        for p in (
            mock.patch.object(credentials, "EYAML", self.root / "cfg/credentials.eyaml"),
            mock.patch.object(credentials, "keyring_available", lambda: True),
            mock.patch.object(credentials, "load", load),
            mock.patch.object(credentials, "save", save),
            mock.patch.object(server, "Client", FakeClient),
            mock.patch.object(server, "browser_login", lambda **_: "new"),
            mock.patch.dict("os.environ", dict.fromkeys(credentials.NAMES, "")),
        ):
            p.start()
            self.addCleanup(p.stop)

    def app(self):
        store = Store(self.root / "cfg", self.root / "data")
        store.config["watch_dirs"] = []
        app = server.App(store)
        while app.qobuz["status"] == "signing_in":
            time.sleep(0.01)
        return app

    def test_browser_login_switch_and_restart(self):
        app = self.app()
        self.assertEqual((app.qobuz["status"], app.credential_store()), ("no_credentials", "keyring"))
        app.qobuz_browser_login()
        self.assertEqual(self.places["keyring"], {"QOBUZ_TOKEN": "new", "QOBUZ_EMAIL": "me@example.org"})
        app.set_login("me@example.org", "s3cret: ü")
        for new in ("eyaml", "opsenv", "keyring"):
            app.switch_credential_store(new)
            app = self.app()
            self.assertEqual((app.qobuz["status"], app.credential_store()), ("signed_in", new))
            self.assertEqual(app.stored["QOBUZ_PASSWORD"], "s3cret: ü")
        self.assertEqual(credentials.load("eyaml"), {})
        self.assertNotIn("s3cret", json.dumps(app.snapshot()))
        self.assertNotIn('"new"', json.dumps(app.snapshot()))

    def test_password_login_and_forget(self):
        app = self.app()
        app.set_login("me@example.org", "right")
        self.assertEqual(app.qobuz["status"], "signed_in")
        self.assertEqual(self.places["keyring"]["QOBUZ_TOKEN"], "from-password")
        app.forget_login()
        self.assertEqual((self.places["keyring"], app.qobuz["status"]), ({}, "no_credentials"))

    def test_failed_switch_changes_nothing(self):
        app = self.app()
        app.qobuz_browser_login()
        self.broken = {"opsenv"}
        app.switch_credential_store("opsenv")
        self.assertEqual((app.credential_store(), app.qobuz["status"]), ("keyring", "signed_in"))
        self.assertIn("QOBUZ_TOKEN", self.places["keyring"])

    def test_eyaml_is_encrypted_and_private(self):
        credentials.save("eyaml", {"QOBUZ_PASSWORD": "s3cret", "QOBUZ_TOKEN": "tok"})
        credentials.save("eyaml", {"QOBUZ_TOKEN": ""})
        self.assertEqual(credentials.load("eyaml"), {"QOBUZ_PASSWORD": "s3cret"})
        self.assertNotIn("s3cret", credentials.EYAML.read_text())
        for path in (credentials.EYAML, credentials._keys()[0]):
            self.assertEqual(path.stat().st_mode & 0o077, 0)


if __name__ == "__main__":
    unittest.main()
