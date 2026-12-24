"""Local web view: tick purchases, queue them, watch progress."""

import json
import os
import secrets
import shutil
import subprocess
import threading
import time
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import credentials
from .browser_login import BrowserLoginError, browser_login
from .core import Processor, Store, scan
from .library import have_tracks
from .qobuz import FORMATS, Client, QobuzError

PAGE = (Path(__file__).parent / "page.html").read_text()


class App:
    def __init__(self, store):
        self.store = store
        credentials.OPS = store.config.get("opsenv_path") or ""
        self.logs = deque(maxlen=200)
        self.client = None  # before the processor: a restored queue asks for it at once
        self.processor = Processor(store, self.log, client=lambda: self.client, resume=True)
        self.candidates = []
        self.qobuz = {
            "status": "signing_in",
            "user": "",
            "error": "",
            "loading": False,
            "loaded_at": "",
            "via": "",
            "hint": "",
            "store_note": "",
            "email": "",
            "has_password": False,
            "has_token": False,
        }
        self.stored = {}
        self.credential_lock = threading.Lock()
        self.purchases = []
        threading.Thread(target=self.qobuz_connect, daemon=True).start()
        self.scan_lock = threading.Lock()
        self.token = secrets.token_urlsafe(24)
        self.rescan()
        threading.Thread(target=self._watch, daemon=True).start()

    # -- Qobuz account --------------------------------------------------------
    def qobuz_connect(self):
        """Read the stored sign-in and use it; environment variables are the fallback."""
        self.qobuz.update(status="signing_in", error="")
        errors, stored, place = [], {}, credentials.LABELS[self.credential_store()]
        try:
            with self.credential_lock:
                stored = credentials.load(self.credential_store())
            self._remember(stored)
        except credentials.CredentialError as exc:
            errors.append(str(exc))
        tries = []
        for source, values in ((place, stored), ("environment", os.environ)):
            if values.get(credentials.TOKEN):
                tries.append((f"token from the {source}", {"token": values[credentials.TOKEN]}))
        for source, values in ((place, stored), ("environment", os.environ)):
            if values.get(credentials.EMAIL) and values.get(credentials.PASSWORD):
                login = {"email": values[credentials.EMAIL], "password": values[credentials.PASSWORD]}
                tries.append((f"password from the {source}", login))
        if not tries:
            self.qobuz.update(status="no_credentials", error="; ".join(errors))
            return
        for label, kwargs in tries:
            try:
                client = Client()
                user = client.login(**kwargs)
            except (QobuzError, OSError, KeyError) as exc:
                errors.append(f"{label}: {exc}")
                continue
            self._signed_in(client, user, label)
            return
        self.qobuz.update(status="error", error="sign-in failed (" + "; ".join(errors) + ")")
        self.log(self.qobuz["error"])

    def _signed_in(self, client, user, how):
        self.client = client
        self.qobuz.update(status="signed_in", user=user, error="", via=how)
        self.log(f"Qobuz: signed in as {user} ({how})")
        self.qobuz_refresh()

    def qobuz_browser_login(self):
        if self.qobuz.get("status") == "browser_login":
            return
        self.qobuz.update(status="browser_login", error="")
        try:
            token = browser_login(
                status=lambda m: self.qobuz.update(hint=m), preferred=self.store.config.get("login_browser", "")
            )
            client = Client()
            user = client.login(token=token)
        except (BrowserLoginError, QobuzError, OSError) as exc:
            self.qobuz.update(status="signed_in" if self.client else "error", error=f"browser sign-in: {exc}", hint="")
            self.log(f"browser sign-in failed: {exc}")
            return
        self.qobuz["hint"] = ""
        self._signed_in(client, user, "browser sign-in")
        new = {credentials.TOKEN: token}
        email = (client.user or {}).get("email")
        if email and not self.stored.get(credentials.EMAIL):
            new[credentials.EMAIL] = email
        self.save_credentials(new)

    # -- where the sign-in lives ----------------------------------------------
    def credential_store(self):
        return credentials.effective(self.store.config.get("credential_store"))

    def _remember(self, stored):
        self.stored = stored
        self.qobuz.update(
            email=stored.get(credentials.EMAIL, ""),
            has_password=credentials.PASSWORD in stored,
            has_token=credentials.TOKEN in stored,
        )

    def save_credentials(self, values, store=None):
        """Save to the chosen place only; never fall back to another one unasked. True when it worked."""
        store = store or self.credential_store()
        self.qobuz["store_note"] = f"saving to the {credentials.LABELS[store]} ..."
        try:
            with self.credential_lock:
                self._remember(credentials.save(store, values))
        except credentials.CredentialError as exc:
            self.qobuz["store_note"] = f"not saved: {exc}"
            self.log(f"sign-in not saved: {exc}")
            return False
        self.qobuz["store_note"] = f"saved in the {credentials.LABELS[store]}"
        self.log(self.qobuz["store_note"])
        return True

    def switch_credential_store(self, new):
        """Move everything; the setting changes only once the new place has it."""
        old = self.credential_store()
        if new == old:
            self.store.save_config({"credential_store": new})
            return
        try:
            with self.credential_lock:
                values = credentials.load(old)
        except credentials.CredentialError as exc:
            self.qobuz["store_note"] = f"not switched: {exc}"
            return
        if self.client:
            values[credentials.TOKEN] = self.client.token
        if values and not self.save_credentials(values, new):
            return
        self.store.save_config({"credential_store": new})
        if old != "opsenv":  # opsenv entries may have other users
            try:
                with self.credential_lock:
                    credentials.save(old, dict.fromkeys(credentials.NAMES, ""))
            except credentials.CredentialError as exc:
                self.qobuz["store_note"] += f"; the old copy could not be removed: {exc}"
        if not self.client:
            self.qobuz_connect()

    def set_login(self, email, password):
        new = {credentials.EMAIL: email} | ({credentials.PASSWORD: password} if password else {})
        if self.save_credentials(new) and not self.client:
            self.qobuz_connect()
            if self.client and self.stored.get(credentials.TOKEN) != self.client.token:
                self.save_credentials({credentials.TOKEN: self.client.token})

    def forget_login(self):
        if self.save_credentials(dict.fromkeys(credentials.NAMES, "")):
            self.client, self.purchases = None, []
            self.qobuz.update(status="no_credentials", user="", via="", store_note="sign-in forgotten")

    def qobuz_refresh(self):
        if not self.client:
            return self.qobuz_connect()
        self.qobuz["loading"] = True
        try:
            self.purchases = self.client.purchases()
            self.qobuz.update(error="", loaded_at=time.strftime("%H:%M:%S"))
            self.log(f"Qobuz: {len(self.purchases)} purchased albums")
        except (QobuzError, OSError) as exc:
            if getattr(exc, "status", None) == 401:
                self.client = None
                self.qobuz.update(status="error")
                exc = "the Qobuz session expired, sign in again"
            self.qobuz["error"] = f"could not load purchases: {exc}"
            self.log(self.qobuz["error"])
        finally:
            self.qobuz["loading"] = False

    def qobuz_enqueue(self, album_ids, format_id, again=False):
        excluded = self.store.library.excluded()
        by_id = {p["album_id"]: p for p in self.purchases if p["album_id"] not in excluded}
        queued = 0
        for aid in album_ids:
            p = by_id.get(str(aid))
            if not p:
                continue
            cand = dict(p, key=f"qobuz-{aid}", kind="qobuz", format_id=format_id, path=f"qobuz:{aid}", again=again)
            self.processor.enqueue(cand)
            queued += 1
        self.log(f"queued {queued} Qobuz album(s) as {FORMATS.get(format_id, format_id)}")
        return queued

    def index(self, folder):
        self.log(f"indexing {folder} ...")
        try:
            new, known, without = self.store.library.add_folder(folder, "index")
            self.log(f"indexed {folder}: {new} new, {known} already known, {without} without a Qobuz track id")
        except Exception as exc:
            self.log(f"indexing {folder} failed: {exc}")

    def purchase_views(self):
        known = self.store.library.known()
        excluded = self.store.library.excluded()
        records = {r["qobuz_album_id"]: r for r in self.store.library.done().values() if r.get("qobuz_album_id")}
        active = {}
        for j in self.processor.views():
            if j["key"].startswith("qobuz-"):
                active[j["key"].split("-")[1]] = j["status"]
        out = []
        for p in self.purchases:
            have, bought = have_tracks(p, known)
            rec = records.get(p["album_id"])
            done = (rec or {"album_dir": "", "at": ""}) if have >= bought > 0 else None
            out.append(
                dict(
                    p,
                    done=done,
                    have=have,
                    bought=bought,
                    job=active.get(p["album_id"]),
                    excluded=p["album_id"] in excluded,
                )
            )
        out.sort(key=lambda p: p.get("purchased_at") or 0, reverse=True)
        return out

    def log(self, line):
        self.logs.append(f"{time.strftime('%H:%M:%S')} {line}")

    def rescan(self):
        with self.scan_lock:
            self.candidates = scan(self.store)
        return self.candidates

    def _watch(self):
        while True:
            time.sleep(5)
            try:
                cands = self.rescan()
                if self.store.config.get("auto"):
                    active = self.processor.active_keys()
                    for c in cands:
                        if (
                            c["qobuz"]
                            and not c["done"]
                            and not c["duplicate_of"]
                            and not c["unfinished"]
                            and not c["broken"]
                            and c["key"] not in active
                            and not self._failed(c["key"])
                        ):
                            self.log(f"auto: queued {c['target']}")
                            self.processor.enqueue(c)
            except Exception as exc:
                self.log(f"scan error: {exc}")

    def _failed(self, key):
        return any(j["key"] == key and j["status"] == "failed" for j in self.processor.views())

    def snapshot(self):
        cfg = dict(self.store.config)
        return {
            "config": cfg,
            "candidates": self.candidates,
            "jobs": self.processor.views(),
            "leftovers": self.processor.leftovers(),
            "log": list(self.logs)[-60:],
            "picker": bool(shutil.which("zenity")),
            "qobuz": dict(self.qobuz),
            "purchases": self.purchase_views(),
            "formats": FORMATS,
            "credential_store": self.credential_store(),
            "credential_stores": credentials.available(),
            "library_tracks": self.store.library.count(),
        }


def make_handler(app, port):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, body, ctype="application/json"):
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(data)

        def _host_ok(self):
            return self.headers.get("Host", "") in allowed_hosts

        def do_GET(self):
            if not self._host_ok():
                return self._send(HTTPStatus.FORBIDDEN, {"error": "bad host"})
            if self.path == "/":
                return self._send(200, PAGE.replace("__TOKEN__", app.token), "text/html; charset=utf-8")
            if self.path == "/api/state":
                return self._send(200, app.snapshot())
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._host_ok() or not secrets.compare_digest(self.headers.get("X-Token", ""), app.token):
                return self._send(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/api/config":
                app.store.save_config(body)
                app.processor.ensure_workers()
                app.rescan()
                return self._send(200, {"ok": True})
            if self.path == "/api/enqueue":
                keys = set(body.get("keys", []))
                queued = 0
                for c in app.rescan():
                    if c["key"] in keys:
                        app.processor.enqueue(c)
                        queued += 1
                app.log(f"queued {queued} item(s)")
                return self._send(200, {"queued": queued})
            if self.path == "/api/qobuz/exclude":
                album_id = str(body.get("album_id") or "")
                if album_id not in {p["album_id"] for p in app.purchases}:
                    return self._send(400, {"error": "unknown album"})
                app.store.library.exclude(album_id, bool(body.get("excluded")))
                if body.get("excluded"):
                    app.processor.forget(album_id)
                return self._send(200, {"ok": True})
            if self.path == "/api/index":
                folder = Path(str(body.get("path") or "")).expanduser()
                if not body.get("path") or not folder.is_dir():
                    return self._send(400, {"error": "not a folder"})
                threading.Thread(target=app.index, args=(folder,), daemon=True).start()
                return self._send(200, {"ok": True})
            if self.path == "/api/qobuz/store":
                store = body.get("store")
                if not credentials.available().get(store):
                    return self._send(400, {"error": "this place is not available"})
                threading.Thread(target=app.switch_credential_store, args=(store,), daemon=True).start()
                return self._send(200, {"ok": True})
            if self.path == "/api/qobuz/credentials":
                email, password = str(body.get("email") or "").strip(), str(body.get("password") or "")
                if not email:
                    return self._send(400, {"error": "user name missing"})
                threading.Thread(target=app.set_login, args=(email, password), daemon=True).start()
                return self._send(200, {"ok": True})
            if self.path == "/api/qobuz/forget":
                threading.Thread(target=app.forget_login, daemon=True).start()
                return self._send(200, {"ok": True})
            if self.path == "/api/qobuz/reread":
                threading.Thread(target=app.qobuz_connect, daemon=True).start()
                return self._send(200, {"ok": True})
            if self.path == "/api/qobuz/login":
                threading.Thread(target=app.qobuz_browser_login, daemon=True).start()
                return self._send(200, {"ok": True})
            if self.path == "/api/qobuz/refresh":
                threading.Thread(target=app.qobuz_refresh, daemon=True).start()
                return self._send(200, {"ok": True})
            if self.path == "/api/qobuz/download":
                fmt = int(body.get("format_id") or app.store.config["format_id"])
                if fmt not in FORMATS:
                    return self._send(400, {"error": "unknown format"})
                app.store.save_config({"format_id": fmt})
                return self._send(
                    200, {"queued": app.qobuz_enqueue(body.get("album_ids", []), fmt, bool(body.get("again")))}
                )
            if self.path == "/api/scan":
                app.rescan()
                return self._send(200, {"ok": True})
            if self.path == "/api/clear":
                app.processor.clear_finished()
                return self._send(200, {"ok": True})
            if self.path == "/api/job/cancel":
                app.processor.cancel(body.get("id"))
                return self._send(200, {"ok": True})
            if self.path == "/api/job/retry":
                app.processor.retry(body.get("id"), bool(body.get("fresh")))
                return self._send(200, {"ok": True})
            if self.path == "/api/leftovers/clean":
                app.processor.clean_leftovers()
                return self._send(200, {"ok": True})
            if self.path == "/api/pick":
                start = str(Path(body.get("start") or Path.home()).expanduser())
                proc = subprocess.run(
                    [
                        "zenity",
                        "--file-selection",
                        "--directory",
                        "--title",
                        body.get("title", "Choose a folder"),
                        f"--filename={start.rstrip('/')}/",
                    ],
                    capture_output=True,
                    text=True,
                )
                return self._send(200, {"path": proc.stdout.strip() if proc.returncode == 0 else ""})
            if self.path == "/api/open":
                target = Path(body.get("path", "")).expanduser()
                if target.exists():
                    subprocess.Popen(["xdg-open", str(target)])
                return self._send(200, {"ok": True})
            self._send(404, {"error": "not found"})

    return Handler


def serve(port=8770, open_browser=True):
    store = Store()
    running = store.claim(port)
    if running is not None:
        url = f"http://127.0.0.1:{running}/"
        print(f"qobuz-drop is already running: {url}")
        if open_browser:
            subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return
    app = App(store)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app, port))
    url = f"http://127.0.0.1:{port}/"
    print(f"qobuz-drop: {url}  (Ctrl+C to stop)")
    if open_browser:
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped; unfinished downloads continue at the next start", flush=True)
        os._exit(0)  # do not wait for running downloads: the queue is on disk
