# Qobuz Drop – Linux Downloader for Qobuz Purchases

[![CI](https://github.com/JohnHiqs/qobuz-drop/actions/workflows/ci.yml/badge.svg)](https://github.com/JohnHiqs/qobuz-drop/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Qobuz has no download app for Linux, so buying music there means clicking through one browser download after another. Qobuz Drop lists everything you bought in the Qobuz download store on a local web page. Tick the albums, press download, and each one arrives as a finished, tagged folder.

- Batch downloads with a queue, up to 24-bit/192 kHz FLAC, or MP3
- Remembers every track it has downloaded, so nothing is fetched twice
- Continues where it stopped after a failure, restart or crash
- Tags and covers like Qobuz's own downloads, plus PDF booklets
- Also imports the zip files you downloaded in the browser
- Keeps your sign-in encrypted in the desktop keyring
- Plain Python, no required dependencies

It downloads **your own purchases only**. It is not a tool for ripping streams.

## Install

You need Chrome, Chromium, Brave or Edge for the sign-in. Copy the block for your system into a terminal.

**Ubuntu, Debian, Mint**

```bash
sudo apt install -y pipx git openssl python3-gi gir1.2-secret-1
pipx ensurepath
pipx install --system-site-packages git+https://github.com/JohnHiqs/qobuz-drop
```

**Fedora**

```bash
sudo dnf install -y pipx git openssl python3-gobject libsecret
pipx ensurepath
pipx install --system-site-packages git+https://github.com/JohnHiqs/qobuz-drop
```

**Arch, Manjaro**

```bash
sudo pacman -S --needed python-pipx git openssl python-gobject libsecret
pipx ensurepath
pipx install --system-site-packages git+https://github.com/JohnHiqs/qobuz-drop
```

Open a new terminal afterwards, so that it finds the command.

## Start

```bash
qobuz-drop
```

Your browser opens http://127.0.0.1:8770/. Then:

1. Press **Sign in with browser** and sign in to Qobuz in the window that opens. It closes by itself.
2. Choose where your music should go under **Folders** and press **Save**.
3. Press **Select all new**, or tick single albums, then **Download selected**.

Stop it with <kbd>Ctrl</kbd>+<kbd>C</kbd> in the terminal.

## Handy commands

Add it to your application menu:

```bash
mkdir -p ~/.local/share/applications
curl -fsSL https://raw.githubusercontent.com/JohnHiqs/qobuz-drop/main/qobuz-drop.desktop -o ~/.local/share/applications/qobuz-drop.desktop
```

Already have some of your purchases? Record them, so they are not downloaded again (change the folder to yours):

```bash
qobuz-drop --index ~/Music
```

Import Qobuz zips from `~/Downloads` without opening the page:

```bash
qobuz-drop --once
```

Update to the latest version:

```bash
pipx reinstall qobuz-drop
```

Uninstall (your music, settings and download record stay):

```bash
pipx uninstall qobuz-drop
```

Try it without installing:

```bash
git clone https://github.com/JohnHiqs/qobuz-drop
qobuz-drop/bin/qobuz-drop
```

On the page you can also download an album again, hide purchases Qobuz no longer delivers, and have new browser downloads imported automatically. Hidden albums are never tried again; they are listed under **Hidden** at the bottom of the page, where you can put them back.

## How it works

**Downloading.** The list comes from your account's purchase history, through the JSON API that Qobuz's web player uses. The app ID and signing key that API needs are read at run time from the public web player; none are included here. Tracks are fetched four at a time into the hidden folder `.qobuz-staging`, checked, tagged, and moved to the drop folder once the album is complete. Existing files are never overwritten. If Qobuz offers only a preview, the album fails with a message instead of arriving incomplete.

**Browser zips.** Qobuz downloads in your watch folders (default `~/Downloads`) are recognised by their tags, checked, and unpacked the same way. The originals stay where they are.

**Interruptions.** The queue is saved, so you can stop the program at any time; the next start continues with the missing tracks. Each job has **Cancel**, and after a failure **Try again** (keeps finished tracks) or **Start over** (throws the partial download away). Partial downloads that no job needs any more can be deleted with **Clean up**.

**Remembering.** `~/.local/share/qobuz-drop/library.db` (SQLite) has one row per track. You can move or rename the music afterwards and it still counts as downloaded. Back up this file to keep the record.

**Signing in.** Qobuz's login page needs a real browser, so the tool opens one with its own profile and reads the session token once you are in. User name, password and token are kept in one place that you choose on the page:

- **Desktop keyring:** the default, encrypted with your login password.
- **eyaml file:** `~/.config/qobuz-drop/credentials.eyaml`, used where there is no keyring. Its key lies beside it, so it protects copies and backups of the file, but not against someone who can read your home folder.

Qobuz currently refuses password logins from third-party clients. A stored password is only a fallback.

**Security.** The page is reachable from your computer only. Changes need a random token created at each start, which keeps other websites from controlling it.

## Configuration

`~/.config/qobuz-drop/config.json`. Most of it can be set on the page.

| Key                 | Meaning                                                                                              |
| ------------------- | ---------------------------------------------------------------------------------------------------- |
| `drop_dir`          | where finished albums go, default `~/Music/Qobuz-Drop`                                               |
| `watch_dirs`        | where to look for browser downloads                                                                  |
| `archive_dir`       | optional: keep a verified copy of each imported zip here                                             |
| `auto`              | import new browser downloads without clicking                                                        |
| `workers`           | albums at a time, 1 to 4                                                                             |
| `login_browser`     | browser command for the sign-in window                                                               |
| `post_drop_command` | command to run after each album, with `$QOBUZ_ALBUM_DIR` and `$QOBUZ_DROP_DIR`; only set in the file |

## Develop

```bash
python3 -m unittest          # offline, no Qobuz account needed
ruff check . && ruff format .
```

Issues, forks and pull requests are welcome. If Qobuz changes its web player, `qobuz_drop/qobuz.py` is the file that needs an update.

## Legal

Released under the [MIT License](LICENSE): use, change, fork and redistribute it freely, as long as the licence notice stays in.

This is an unofficial project, not affiliated with or endorsed by Qobuz. "Qobuz" is a trademark of its owner. The interface it uses is undocumented and can change or stop working at any time. You are responsible for following Qobuz's terms and for how you use the music you bought.
