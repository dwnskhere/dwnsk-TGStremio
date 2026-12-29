import hashlib
import re
import secrets
import time

from Backend import db
from Backend.music.text import normalize, query_tokens

EDITABLE = ("title", "artist", "album", "album_artist", "genre", "year", "track_no", "disc_no", "duration")
NO_ID = {"_id": 0}


def _col(name: str):
    return db.dbs["tracking"][name]


def _hash(*parts) -> str:
    return hashlib.sha256(":".join(str(p) for p in parts).encode()).hexdigest()[:20]


async def ensure_indexes() -> None:
    await _col("music_tracks").create_index("id", unique=True)
    await _col("music_tracks").create_index([("chat_id", 1), ("msg_id", 1)], unique=True)


#----- Config, key and app password -----

async def get_config() -> dict:
    doc = await _col("music_config").find_one({"_id": "config"}) or {}
    return {"enabled": False, "auto_index": True, "channels": [], "addon_key": "",
            "signing_secret": "", "app_password": "", **doc}


async def set_config(**values) -> None:
    await _col("music_config").update_one({"_id": "config"}, {"$set": values}, upsert=True)


#----- A new key also gets a new signing secret, so old media links stop working
async def rotate_key() -> None:
    await set_config(addon_key=secrets.token_urlsafe(32), signing_secret=secrets.token_hex(32))


async def revoke_key() -> None:
    await set_config(addon_key="", signing_secret="")


#----- Tracks -----

def track_id(chat_id: int, msg_id: int) -> str:
    return _hash(chat_id, msg_id)


def artist_name(t: dict) -> str:
    return t.get("album_artist") or t.get("artist") or "Unknown artist"


def artist_id(name: str) -> str:
    return "ar-" + _hash(normalize(name))


def album_id(t: dict) -> str:
    return "al-" + _hash(normalize(artist_name(t)), normalize(t.get("album") or ""))


def _derive(track: dict) -> dict:
    track.update(track.get("override") or {})
    track["search_text"] = normalize(f"{track['title']} {track['artist']} {track['album']}")
    track["album_id"] = album_id(track)
    track["artist_id"] = artist_id(artist_name(track))
    if track.get("status") != "hidden":
        complete = track["title"] != "Unknown" and track["artist"] and track.get("duration")
        track["status"] = "ready" if complete else "needs_review"
    return track


async def upsert_track(track: dict) -> None:
    old = await get_track(track["id"]) or {}
    #----- Manual edits, hiding, stars and play counts survive a re-index
    if old.get("override"):
        track["override"] = old["override"]
    if old.get("status") == "hidden":
        track["status"] = "hidden"
    track.setdefault("added", old.get("added") or int(time.time()))
    await _col("music_tracks").update_one({"id": track["id"]}, {"$set": _derive(track)}, upsert=True)


async def get_track(tid: str):
    return await _col("music_tracks").find_one({"id": tid}, NO_ID)


async def edit_track(tid: str, changes: dict):
    t = await get_track(tid)
    if not t:
        return None
    t["override"] = {**(t.get("override") or {}), **{k: v for k, v in changes.items() if k in EDITABLE}}
    await _col("music_tracks").update_one({"id": tid}, {"$set": _derive(t)})
    return t


async def set_fields(tid: str, **values) -> None:
    await _col("music_tracks").update_one({"id": tid}, {"$set": values})


async def add_play(tid: str) -> None:
    await _col("music_tracks").update_one({"id": tid}, {"$inc": {"plays": 1}, "$set": {"played": int(time.time())}})


async def ready_tracks() -> list:
    return await _col("music_tracks").find({"status": "ready"}, {"_id": 0, "lyrics": 0}).to_list(None)


async def search(query: str, limit: int = 30) -> list:
    tokens = query_tokens(query)
    if not tokens:
        return []
    mongo = {"status": "ready", "$and": [{"search_text": {"$regex": re.escape(t)}} for t in tokens]}
    rows = await _col("music_tracks").find(mongo, {"_id": 0, "lyrics": 0}).to_list(500)
    wanted = normalize(query)

    def rank(t):
        title = normalize(t["title"])
        return (title == wanted or wanted.startswith(title + " "), title in wanted,
                t.get("bit_depth") or 0, t.get("sample_rate") or 0)

    return sorted(rows, key=rank, reverse=True)[:limit]


async def browse(query: str = "", status: str = "", page: int = 0, size: int = 50):
    mongo = {"status": status} if status else {"status": {"$ne": "hidden"}}
    tokens = query_tokens(query)
    if tokens:
        mongo["$and"] = [{"search_text": {"$regex": re.escape(t)}} for t in tokens]
    col = _col("music_tracks")
    cursor = col.find(mongo, {"_id": 0, "lyrics": 0}).sort("added", -1).skip(page * size).limit(size)
    return await cursor.to_list(size), await col.count_documents(mongo)


async def count(status: str = "") -> int:
    return await _col("music_tracks").count_documents({"status": status} if status else {"status": {"$ne": "hidden"}})


async def delete_messages(chat_id: int, msg_ids: list) -> None:
    await _col("music_tracks").delete_many({"chat_id": chat_id, "msg_id": {"$in": msg_ids}})


async def delete_channel(chat_id: int) -> None:
    await _col("music_tracks").delete_many({"chat_id": chat_id})
    await _col("music_scan_state").delete_many({"chat_id": chat_id})


#----- Cover art, one per album -----

async def save_art(aid: str, mime: str, data: bytes) -> None:
    await _col("music_art").update_one({"id": aid}, {"$set": {"mime": mime, "data": data}}, upsert=True)


async def get_art(aid: str):
    return await _col("music_art").find_one({"id": aid}, NO_ID)


#----- Scan state -----

async def scan_states() -> list:
    return await _col("music_scan_state").find({}, NO_ID).to_list(None)


async def scan_state(chat_id: int) -> dict:
    doc = await _col("music_scan_state").find_one({"chat_id": chat_id}, NO_ID)
    return doc or {"chat_id": chat_id, "cursor": 0, "status": "idle", "indexed": 0, "error": ""}


async def save_scan_state(state: dict) -> None:
    await _col("music_scan_state").update_one({"chat_id": state["chat_id"]}, {"$set": state}, upsert=True)


#----- Playlists -----

async def playlists() -> list:
    return await _col("music_playlists").find({}, NO_ID).to_list(None)


async def playlist(pid: str):
    return await _col("music_playlists").find_one({"id": pid}, NO_ID)


async def save_playlist(doc: dict) -> None:
    doc["changed"] = int(time.time())
    await _col("music_playlists").update_one({"id": doc["id"]}, {"$set": doc}, upsert=True)


async def delete_playlist(pid: str) -> None:
    await _col("music_playlists").delete_one({"id": pid})


def new_playlist(name: str) -> dict:
    return {"id": "pl-" + secrets.token_hex(8), "name": name, "tracks": [], "created": int(time.time())}
