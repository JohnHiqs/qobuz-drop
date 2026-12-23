"""Minimal Qobuz client for the account's own purchases.

Uses the same JSON API as the Qobuz web player. The app id and the request
signing secret are read from the public web-player bundle (as qobuz-dl and
streamrip do) and cached for a week. Only items in the account's purchase
list are ever requested.
"""

import base64
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://www.qobuz.com/api.json/0.2/"
PLAYER = "https://play.qobuz.com"
UA = "Mozilla/5.0 (X11; Linux x86_64) qobuz-drop/1"
CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "qobuz-drop" / "app.json"

FORMATS = {
    27: "Hi-Res max (24-bit, up to 192 kHz)",
    7: "Hi-Res 24-bit / 96 kHz",
    6: "CD 16-bit / 44.1 kHz FLAC",
    5: "MP3 320 kbit/s",
}


class QobuzError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _http(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    return urllib.request.urlopen(req, timeout=timeout)


def app_credentials(refresh=False):
    """(app_id, [secret, ...]) from the web player's bundle, cached for 7 days."""
    if not refresh and CACHE.exists() and time.time() - CACHE.stat().st_mtime < 7 * 86400:
        data = json.loads(CACHE.read_text())
        return data["app_id"], data["secrets"]
    login = _http(f"{PLAYER}/login").read().decode()
    m = re.search(r'<script src="(/resources/\d+\.\d+\.\d+-[a-z]\d{3}/bundle\.js)"', login)
    if not m:
        raise QobuzError("could not find the web player bundle")
    bundle = _http(PLAYER + m.group(1), timeout=60).read().decode()
    m = re.search(r'production:\{api:\{appId:"(\d{9})",appSecret:"\w{32}', bundle)
    if not m:
        raise QobuzError("could not find the app id in the web player bundle")
    app_id = m.group(1)
    secrets = []
    for seed, tz in re.findall(r'[a-z]\.initialSeed\("([\w=]+)",window\.utimezone\.([a-z]+)\)', bundle):
        mi = re.search(r'name:"\w+/' + tz.capitalize() + r'",info:"([\w=]+)",extras:"([\w=]+)"', bundle)
        if not mi:
            continue
        try:
            secret = base64.standard_b64decode((seed + mi.group(1) + mi.group(2))[:-44]).decode()
        except ValueError:
            continue
        if len(secret) == 32 and secret not in secrets:
            secrets.append(secret)
    if not secrets:
        raise QobuzError("could not decode a signing secret from the web player bundle")
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    CACHE.write_text(json.dumps({"app_id": app_id, "secrets": secrets}))
    return app_id, secrets


class Client:
    def __init__(self):
        self.app_id, self.secrets = app_credentials()
        self.secret = None
        self.token = None
        self.user = None

    # -- plumbing ------------------------------------------------------------
    def call(self, endpoint, **params):
        url = API + endpoint + "?" + urllib.parse.urlencode(params)
        headers = {"X-App-Id": self.app_id}
        if self.token:
            headers["X-User-Auth-Token"] = self.token
        try:
            with _http(url, headers) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            try:
                message = json.loads(exc.read()).get("message", "")
            except ValueError:
                message = ""
            raise QobuzError(message or f"HTTP {exc.code}", exc.code) from None
        except urllib.error.URLError as exc:
            raise QobuzError(f"network error: {exc.reason}") from None

    # -- login ---------------------------------------------------------------
    def login(self, email=None, password=None, token=None):
        if token:
            self.token = token
            try:
                self.user = self.call("user/get")
            except QobuzError:
                self.call("purchase/getUserPurchases", limit=1)  # proves the token works
                self.user = {}
        else:
            key = "email" if "@" in email else "username"
            pw = hashlib.md5(password.encode()).hexdigest()
            data = self.call("user/login", **{key: email, "password": pw, "app_id": self.app_id})
            self.token = data["user_auth_token"]
            self.user = data.get("user", {})
        return self.user_name()

    def user_name(self):
        u = self.user or {}
        return u.get("display_name") or u.get("login") or u.get("email") or "signed in"

    # -- purchases -----------------------------------------------------------
    def purchases(self):
        """Every purchase, grouped by album: whole albums and single tracks."""
        albums, tracks = {}, []
        offset, limit = 0, 500
        while True:
            page = self.call("purchase/getUserPurchases", limit=limit, offset=offset)
            a_items = (page.get("albums") or {}).get("items") or []
            t_items = (page.get("tracks") or {}).get("items") or []
            for a in a_items:
                albums[str(a["id"])] = {"album": a, "track_ids": None}
            tracks.extend(t_items)
            a_total = (page.get("albums") or {}).get("total") or 0
            t_total = (page.get("tracks") or {}).get("total") or 0
            offset += limit
            if offset >= max(a_total, t_total) or not (a_items or t_items):
                break
        for t in tracks:
            a = t.get("album") or {}
            aid = str(a.get("id") or "")
            if not aid:
                continue
            entry = albums.setdefault(aid, {"album": a, "track_ids": []})
            if entry["track_ids"] is not None:
                entry["track_ids"].append(t["id"])
        return [summarize(aid, e["album"], e["track_ids"]) for aid, e in albums.items()]

    def album(self, album_id):
        return self.call("album/get", album_id=album_id)

    # -- files ---------------------------------------------------------------
    def file_url(self, track_id, format_id):
        if not self.secret:
            self._pick_secret(track_id)
        return self._file_url(track_id, format_id, self.secret)

    def _file_url(self, track_id, format_id, secret):
        ts = str(int(time.time()))
        raw = f"trackgetFileUrlformat_id{format_id}intentstreamtrack_id{track_id}{ts}{secret}"
        return self.call(
            "track/getFileUrl",
            track_id=track_id,
            format_id=format_id,
            intent="stream",
            request_ts=ts,
            request_sig=hashlib.md5(raw.encode()).hexdigest(),
        )

    def _pick_secret(self, track_id):
        """The secret whose signature Qobuz accepts (any answer but 'invalid signature')."""
        for attempt in range(2):
            if attempt:  # the cached bundle may be stale: fetch it once more
                self.app_id, self.secrets = app_credentials(refresh=True)
            for secret in self.secrets:
                try:
                    self._file_url(track_id, 5, secret)
                except QobuzError as exc:
                    if exc.status == 400 and "signature" in str(exc).lower():
                        continue
                self.secret = secret
                return
        raise QobuzError("Qobuz rejected every signing secret from the web player")


def summarize(album_id, a, track_ids):
    artist = (a.get("artist") or {}).get("name") or ""
    image = a.get("image") or {}
    rel = a.get("release_date_original") or ""
    return {
        "album_id": album_id,
        "artist": artist,
        "album": a.get("title") or "",
        "version": a.get("version") or "",
        "year": rel[:4],
        "upc": a.get("upc") or "",
        "tracks_total": a.get("tracks_count") or 0,
        "track_ids": track_ids,  # None: whole album bought
        "bit_depth": a.get("maximum_bit_depth"),
        "sampling_rate": a.get("maximum_sampling_rate"),
        "hires": bool(a.get("hires") or a.get("hires_streamable")),
        "cover": image.get("thumbnail") or image.get("small") or "",
        "purchased_at": a.get("purchased_at") or 0,
    }
