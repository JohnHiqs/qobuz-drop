"""Read FLAC Vorbis comments with the standard library only."""

import os
import struct


def flac_tags(fh):
    """Return {KEY: value} from a FLAC stream's Vorbis comment, or {} if none.

    Reads only the metadata blocks; works on zip members (sequential reads).
    """
    if fh.read(4) != b"fLaC":
        return {}
    tags = {}
    while True:
        header = fh.read(4)
        if len(header) < 4:
            return tags
        last = header[0] & 0x80
        btype = header[0] & 0x7F
        length = int.from_bytes(header[1:4], "big")
        if btype == 4:
            data = fh.read(length)
            vlen = struct.unpack_from("<I", data, 0)[0]
            pos = 4 + vlen
            count = struct.unpack_from("<I", data, pos)[0]
            pos += 4
            for _ in range(count):
                clen = struct.unpack_from("<I", data, pos)[0]
                pos += 4
                text = data[pos : pos + clen].decode("utf-8", "replace")
                pos += clen
                key, _, value = text.partition("=")
                tags.setdefault(key.upper(), value)
            return tags
        _skip(fh, length)
        if last:
            return tags


def _skip(fh, n):
    while n > 0:
        chunk = fh.read(min(n, 1 << 16))
        if not chunk:
            return
        n -= len(chunk)


# -- writing -----------------------------------------------------------------


def write_flac_tags(path, tags, cover=None):
    """Replace the Vorbis comment (merging with existing keys) and front cover of a FLAC file."""
    with open(path, "rb") as fh:
        if fh.read(4) != b"fLaC":
            raise ValueError(f"{path} is not a FLAC file")
        blocks = []
        while True:
            header = fh.read(4)
            last = header[0] & 0x80
            btype = header[0] & 0x7F
            length = int.from_bytes(header[1:4], "big")
            blocks.append((btype, fh.read(length)))
            if last:
                break
        audio_start = fh.tell()
    existing = []
    for btype, data in blocks:
        if btype == 4:
            existing = _parse_vorbis(data)
    keys = {k.upper() for k, _ in tags}
    merged = [(k, v) for k, v in existing if k.upper() not in keys] + [(k, v) for k, v in tags if v]
    vendor = b"qobuz-drop"
    comment = len(vendor).to_bytes(4, "little") + vendor + len(merged).to_bytes(4, "little")
    for k, v in merged:
        entry = f"{k}={v}".encode()
        comment += len(entry).to_bytes(4, "little") + entry
    keep = [(t, d) for t, d in blocks if t not in (1, 4) and not (t == 6 and cover)]
    new_blocks = keep[:1] + [(4, comment)]
    if cover:
        new_blocks.append((6, _flac_picture(cover)))
    new_blocks += keep[1:] + [(1, b"\0" * 4096)]
    tmp = str(path) + ".tagging"
    with open(path, "rb") as src, open(tmp, "wb") as out:
        out.write(b"fLaC")
        for i, (btype, data) in enumerate(new_blocks):
            flag = 0x80 if i == len(new_blocks) - 1 else 0
            out.write(bytes([flag | btype]) + len(data).to_bytes(3, "big") + data)
        src.seek(audio_start)
        while chunk := src.read(1 << 20):
            out.write(chunk)
    os.replace(tmp, path)


def _parse_vorbis(data):
    vlen = struct.unpack_from("<I", data, 0)[0]
    pos = 4 + vlen
    count = struct.unpack_from("<I", data, pos)[0]
    pos += 4
    out = []
    for _ in range(count):
        clen = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        key, _, value = data[pos : pos + clen].decode("utf-8", "replace").partition("=")
        out.append((key, value))
        pos += clen
    return out


def _flac_picture(jpeg):
    mime = b"image/png" if jpeg[:8] == b"\x89PNG\r\n\x1a\n" else b"image/jpeg"
    return (
        (3).to_bytes(4, "big")
        + len(mime).to_bytes(4, "big")
        + mime
        + (0).to_bytes(4, "big")  # description
        + (0).to_bytes(16, "big")  # width, height, depth, colours: unknown
        + len(jpeg).to_bytes(4, "big")
        + jpeg
    )


ID3_TEXT = {
    "TITLE": "TIT2",
    "ARTIST": "TPE1",
    "ALBUMARTIST": "TPE2",
    "ALBUM": "TALB",
    "TRACKNUMBER": "TRCK",
    "DISCNUMBER": "TPOS",
    "DATE": "TYER",
    "GENRE": "TCON",
    "COMPOSER": "TCOM",
    "LABEL": "TPUB",
    "COPYRIGHT": "TCOP",
    "ISRC": "TSRC",
}


def write_id3_tags(path, tags, cover=None):
    """Replace an MP3's ID3v2 tag with an ID3v2.3 tag holding these values."""
    frames = b""
    for key, value in tags:
        if not value:
            continue
        fid = ID3_TEXT.get(key.upper())
        if fid:
            body = b"\x01" + _utf16(value)
        else:  # UPC, QBZ:TID and anything else as TXXX
            fid, body = "TXXX", b"\x01" + _utf16(key) + b"\0\0" + _utf16(value)
        frames += fid.encode() + len(body).to_bytes(4, "big") + b"\0\0" + body
    if cover:
        mime = b"image/png" if cover[:8] == b"\x89PNG\r\n\x1a\n" else b"image/jpeg"
        body = b"\x00" + mime + b"\x00" + b"\x03" + b"\x00" + cover
        frames += b"APIC" + len(body).to_bytes(4, "big") + b"\0\0" + body
    frames += b"\0" * 2048
    size = len(frames)
    synchsafe = bytes([(size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F])
    with open(path, "rb") as fh:
        head = fh.read(10)
        skip = 0
        if head[:3] == b"ID3":
            s = head[6:10]
            skip = 10 + ((s[0] << 21) | (s[1] << 14) | (s[2] << 7) | s[3]) + (10 if head[5] & 0x10 else 0)
    tmp = str(path) + ".tagging"
    with open(path, "rb") as src, open(tmp, "wb") as out:
        out.write(b"ID3\x03\x00\x00" + synchsafe + frames)
        src.seek(skip)
        while chunk := src.read(1 << 20):
            out.write(chunk)
    os.replace(tmp, path)


def _utf16(text):
    return b"\xff\xfe" + text.encode("utf-16-le")


# -- reading any purchase file ------------------------------------------------

AUDIO_TAGGED = {".flac", ".mp3"}


def read_audio(path):
    """(tags, bit depth, sampling rate in kHz) of a FLAC or MP3; depth and rate are None for MP3."""
    with open(path, "rb") as fh:
        head = fh.read(4)
        fh.seek(0)
        if head == b"fLaC":
            info = fh.read(42)[8:]
            packed = int.from_bytes(info[10:18], "big")
            fh.seek(0)
            return flac_tags(fh), ((packed >> 36) & 0x1F) + 1, (packed >> 44) / 1000
        return id3_tags(fh), None, None


def id3_tags(fh):
    """Text frames of an ID3v2.3/2.4 tag under the same names FLAC files use."""
    head = fh.read(10)
    if head[:3] != b"ID3" or head[3] not in (3, 4):
        return {}

    def synchsafe(b):
        return (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]

    names = {frame: key for key, frame in ID3_TEXT.items()} | {"TDRC": "DATE"}
    data = fh.read(synchsafe(head[6:10]))
    pos = 0
    if head[5] & 0x40:  # extended header
        pos = synchsafe(data) if head[3] == 4 else int.from_bytes(data[:4], "big") + 4
    tags = {}
    while pos + 10 <= len(data) and data[pos]:
        fid = data[pos : pos + 4].decode("latin-1")
        raw = data[pos + 4 : pos + 8]
        size = synchsafe(raw) if head[3] == 4 else int.from_bytes(raw, "big")
        body = data[pos + 10 : pos + 10 + size]
        pos += 10 + size
        if not body or not (fid in names or fid == "TXXX"):
            continue
        codec = {0: "latin-1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}.get(body[0], "latin-1")
        text = body[1:].decode(codec, "replace").replace("\ufeff", "")
        if fid == "TXXX":
            key, _, value = text.partition("\0")
            tags.setdefault(key.upper(), value.strip("\0"))
        else:
            tags.setdefault(names[fid], text.strip("\0"))
    return tags
