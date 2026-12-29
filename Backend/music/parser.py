import io
import os
import re
import struct

import mutagen

AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".ogg", ".opus", ".wav", ".aac"}
TAG_KEYS = ("title", "artist", "album", "album_artist", "isrc", "track_no", "disc_no", "year", "genre")
MAX_ART = 1_500_000


def _number(value, digits: int = 4):
    """'3/12' -> 3, '2021-05-01' -> 2021, junk -> None."""
    found = re.match(r"\s*(\d+)", str(value or ""))
    return int(found.group(1)[:digits]) if found else None


def _flac_picture(block: bytes):
    try:
        mime_len = struct.unpack_from(">I", block, 4)[0]
        offset = 8 + mime_len
        mime = block[8:offset].decode("ascii", "replace")
        offset += 4 + struct.unpack_from(">I", block, offset)[0] + 16
        size = struct.unpack_from(">I", block, offset)[0]
        data = block[offset + 4:offset + 4 + size]
        return (mime, data) if len(data) == size else None
    except struct.error:
        return None


def read_art(head: bytes):
    """Return (mime, bytes) of the embedded cover, or None. Only safe image types are kept."""
    found = None
    if head[:4] == b"fLaC":
        pos = 4
        while pos + 4 <= len(head):
            last, kind = head[pos] & 0x80, head[pos] & 0x7F
            size = int.from_bytes(head[pos + 1:pos + 4], "big")
            if kind == 6 and pos + 4 + size <= len(head):
                found = _flac_picture(head[pos + 4:pos + 4 + size])
                break
            if last:
                break
            pos += 4 + size
    else:
        try:
            tags = mutagen.File(io.BytesIO(head)).tags
            if hasattr(tags, "getall") and tags.getall("APIC"):
                pic = tags.getall("APIC")[0]
                found = (pic.mime, pic.data)
            elif tags and "covr" in tags:
                data = bytes(tags["covr"][0])
                found = ("image/png" if data[:4] == b"\x89PNG" else "image/jpeg", data)
        except Exception:
            return None
    if found and found[0] in ("image/jpeg", "image/png", "image/webp") and len(found[1]) <= MAX_ART:
        return found
    return None


def flac_header_size(head: bytes) -> int:
    """Bytes needed to hold every FLAC metadata block seen so far."""
    pos = 4
    while head[:4] == b"fLaC" and pos + 4 <= len(head):
        size = int.from_bytes(head[pos + 1:pos + 4], "big")
        if head[pos] & 0x80:
            return pos + 4 + size
        pos += 4 + size
    return pos + 4 if head[:4] == b"fLaC" else 0


def audio_media(message):
    """Return the audio or audio-document of a message, else None."""
    if message.audio:
        return message.audio
    doc = message.document
    if not doc:
        return None
    ext = os.path.splitext(doc.file_name or "")[1].lower()
    mime = (doc.mime_type or "").lower()
    return doc if ext in AUDIO_EXTS or mime.startswith("audio/") else None


def parse_flac(head: bytes) -> dict:
    """Read STREAMINFO and VORBIS_COMMENT from the start of a FLAC file, even if cut short."""
    out = {}
    if head[:4] != b"fLaC":
        return out
    pos = 4
    while pos + 4 <= len(head):
        last, kind = head[pos] & 0x80, head[pos] & 0x7F
        size = int.from_bytes(head[pos + 1:pos + 4], "big")
        block = head[pos + 4:pos + 4 + size]
        if kind == 0 and len(block) >= 18:
            bits = int.from_bytes(block[10:18], "big")
            rate = bits >> 44
            out["sample_rate"] = rate
            out["bit_depth"] = ((bits >> 36) & 0x1F) + 1
            samples = bits & 0xFFFFFFFFF
            if rate and samples:
                out["duration"] = round(samples / rate)
        elif kind == 4 and len(block) == size:
            try:
                offset = 4 + struct.unpack_from("<I", block, 0)[0]
                total = struct.unpack_from("<I", block, offset)[0]
                offset += 4
                for _ in range(total):
                    length = struct.unpack_from("<I", block, offset)[0]
                    offset += 4
                    key, _, value = block[offset:offset + length].decode("utf-8", "replace").partition("=")
                    offset += length
                    key = {"albumartist": "album_artist", "tracknumber": "track_no", "discnumber": "disc_no",
                           "date": "year", "unsyncedlyrics": "lyrics"}.get(key.lower(), key.lower())
                    if key in (*TAG_KEYS, "lyrics") and value.strip():
                        #----- Repeated ARTIST tags mean several artists
                        out[key] = f"{out[key]}, {value.strip()}" if key == "artist" and key in out else value.strip()
            except struct.error:
                pass
        if last:
            break
        pos += 4 + size
    return out


def read_tags(head: bytes) -> dict:
    if head[:4] == b"fLaC":
        return parse_flac(head)
    #----- Duration is not taken here: a cut-off file gives a wrong length
    try:
        parsed = mutagen.File(io.BytesIO(head), easy=True)
    except Exception:
        return {}
    if parsed is None:
        return {}
    out = {}
    #----- Used only when Telegram gives no duration (files sent as documents)
    out["length"] = getattr(parsed.info, "length", 0)
    out["bitrate"] = getattr(parsed.info, "bitrate", 0)
    out["read_size"] = len(head)
    for key, name in (("title", "title"), ("artist", "artist"), ("album", "album"),
                      ("albumartist", "album_artist"), ("isrc", "isrc"),
                      ("tracknumber", "track_no"), ("discnumber", "disc_no"), ("date", "year"), ("genre", "genre")):
        value = (parsed.tags or {}).get(key)
        if value and str(value[0]).strip():
            out[name] = str(value[0]).strip()
    for attr, name in (("sample_rate", "sample_rate"), ("bits_per_sample", "bit_depth")):
        if getattr(parsed.info, attr, None):
            out[name] = getattr(parsed.info, attr)
    return out


def build_track(media, tags: dict, chat_id: int, msg_id: int, tid: str) -> dict:
    file_name = media.file_name or ""
    stem, ext = os.path.splitext(file_name)
    guess_artist, sep, guess_title = stem.partition(" - ")
    if not sep:
        guess_artist, guess_title = "", stem
    title = tags.get("title") or getattr(media, "title", None) or guess_title.strip()
    artist = tags.get("artist") or getattr(media, "performer", None) or guess_artist.strip()
    duration = tags.get("duration") or getattr(media, "duration", None)
    if not duration and tags.get("read_size"):
        if tags["read_size"] >= (media.file_size or 0):
            duration = round(tags["length"]) or None
        elif ext.lower() == ".mp3" and tags["bitrate"]:
            duration = round(media.file_size * 8 / tags["bitrate"])
    fmt = ext.lstrip(".").lower() or (media.mime_type or "audio/mpeg").split("/")[-1].replace("x-", "")
    return {
        "id": tid, "chat_id": chat_id, "msg_id": msg_id,
        "title": title or "Unknown", "artist": artist or "",
        "album": tags.get("album", ""), "album_artist": tags.get("album_artist", ""),
        "genre": tags.get("genre", ""), "lyrics": tags.get("lyrics", "")[:20000],
        "track_no": _number(tags.get("track_no")), "disc_no": _number(tags.get("disc_no")),
        "year": _number(tags.get("year")),
        "isrc": tags.get("isrc", "").replace("-", "").upper(),
        "duration": duration, "format": fmt,
        "sample_rate": tags.get("sample_rate"), "bit_depth": tags.get("bit_depth"),
        "file_name": file_name, "size": media.file_size,
        "status": "ready" if title and artist and duration else "needs_review",
    }
