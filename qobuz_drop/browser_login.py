"""Sign in to Qobuz in a real browser window and pick up the session token.

Opens a Chromium-family browser with its own profile and the DevTools
protocol on a random localhost port, at play.qobuz.com/login. The user signs
in normally (reCAPTCHA included). Once the web player has stored its session,
the token is read from its localStorage and the window is closed. The
profile keeps the Qobuz login, so the next sign-in is usually one click.
"""

import base64
import json
import os
import shutil
import socket
import subprocess
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

LOGIN_URL = "https://play.qobuz.com/login"
TOKEN_JS = (
    "(() => { try { const u = JSON.parse(localStorage.getItem('localuser') || 'null');"
    " return (u && (u.token || u.user_auth_token)) || ''; } catch (e) { return ''; } })()"
)


class BrowserLoginError(Exception):
    pass


def find_browser(preferred=""):
    """(path, profile_dir) for the first usable Chromium-family browser."""
    data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "qobuz-drop"
    candidates = [preferred] if preferred else []
    candidates += ["google-chrome", "chromium", "chromium-browser", "brave-browser", "brave", "microsoft-edge"]
    for name in candidates:
        path = shutil.which(name) if name else None
        if not path:
            continue
        if path.startswith("/snap/"):
            # Snap browsers may only write below ~/snap/<name>/.
            snap = Path(path).name.split(".")[0]
            return path, Path.home() / "snap" / snap / "common" / "qobuz-drop-login"
        return path, data / "browser-profile"
    raise BrowserLoginError("no Chromium-family browser found (Chrome, Chromium, Brave or Edge)")


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _json(port, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as r:
        return json.loads(r.read())


def _cdp(ws_url, method, params=None, timeout=5):
    """One DevTools call over a minimal WebSocket client."""
    u = urlparse(ws_url)
    sock = socket.create_connection((u.hostname, u.port), timeout=timeout)
    try:
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall(
            (
                f"GET {u.path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                raise BrowserLoginError("DevTools closed the connection")
            head += chunk
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise BrowserLoginError("DevTools refused the WebSocket")
        buf = head.split(b"\r\n\r\n", 1)[1]
        payload = json.dumps({"id": 1, "method": method, "params": params or {}}).encode()
        mask = os.urandom(4)
        n = len(payload)
        if n < 126:
            hdr = bytes([0x81, 0x80 | n])
        elif n < 65536:
            hdr = bytes([0x81, 0x80 | 126]) + n.to_bytes(2, "big")
        else:
            hdr = bytes([0x81, 0x80 | 127]) + n.to_bytes(8, "big")
        sock.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

        def need(k):
            nonlocal buf
            while len(buf) < k:
                chunk = sock.recv(65536)
                if not chunk:
                    raise BrowserLoginError("DevTools closed the connection")
                buf += chunk
            out, buf = buf[:k], buf[k:]
            return out

        message = b""
        while True:
            b1, b2 = need(2)
            length = b2 & 0x7F
            if length == 126:
                length = int.from_bytes(need(2), "big")
            elif length == 127:
                length = int.from_bytes(need(8), "big")
            data = need(length)
            opcode = b1 & 0x0F
            if opcode == 0x8:
                raise BrowserLoginError("DevTools closed the connection")
            if opcode in (0x1, 0x0):
                message += data
                if b1 & 0x80:
                    msg = json.loads(message)
                    message = b""
                    if msg.get("id") == 1:
                        return msg.get("result", {})
    finally:
        sock.close()


def browser_login(status=None, preferred="", timeout=900):
    """Open the login window and return the session token once the user is signed in."""
    path, profile = find_browser(preferred)
    profile.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    proc = subprocess.Popen(
        [
            path,
            f"--user-data-dir={profile}",
            f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1",
            "--no-first-run",
            "--no-default-browser-check",
            "--new-window",
            LOGIN_URL,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    if status:
        status(f"waiting for you to sign in in the {Path(path).name} window")
    deadline = time.time() + timeout
    seen_browser = False
    try:
        while time.time() < deadline:
            time.sleep(1.5)
            try:
                targets = _json(port, "/json/list")
                seen_browser = True
            except OSError:
                if seen_browser:
                    raise BrowserLoginError("the sign-in window was closed before sign-in finished") from None
                if proc.poll() is not None and time.time() > deadline - timeout + 20:
                    raise BrowserLoginError(f"{Path(path).name} did not start") from None
                continue
            for t in targets:
                if t.get("type") != "page" or not t.get("url", "").startswith("https://play.qobuz.com"):
                    continue
                try:
                    res = _cdp(
                        t["webSocketDebuggerUrl"], "Runtime.evaluate", {"expression": TOKEN_JS, "returnByValue": True}
                    )
                except (OSError, BrowserLoginError, ValueError):
                    continue
                token = ((res.get("result") or {}).get("value")) or ""
                if token:
                    return token
            if not any(t.get("type") == "page" for t in targets):
                raise BrowserLoginError("the sign-in window was closed before sign-in finished")
        raise BrowserLoginError("timed out waiting for the sign-in")
    finally:
        try:
            ws = _json(port, "/json/version")["webSocketDebuggerUrl"]
            _cdp(ws, "Browser.close")
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.terminate()
