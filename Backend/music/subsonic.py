"""The part of the Subsonic / OpenSubsonic API that music clients use to browse and play."""
import hashlib
import hmac
import mimetypes
import random
import time
from datetime import datetime, timezone
from xml.sax.saxutils import quoteattr, escape

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from Backend.fastapi.routes.stream_routes import media_streamer
from Backend.helper.settings_manager import SettingsManager
from Backend.music import store

router = APIRouter(prefix="/music/subsonic/rest", tags=["music-subsonic"])
VERSION = "1.16.1"
_failures: dict = {}
MIME = {"flac": "audio/flac", "mp3": "audio/mpeg", "m4a": "audio/mp4", "ogg": "audio/ogg", "opus": "audio/ogg"}


class SubError(Exception):
    def __init__(self, code: int, message: str):
        self.code, self.message = code, message


def _xml(tag: str, value) -> str:
    attrs, children, text = [], [], ""
    for key, item in value.items():
        if isinstance(item, dict):
            children.append(_xml(key, item))
        elif isinstance(item, list):
            children += [_xml(key, i) if isinstance(i, dict) else f"<{key}>{escape(_clean(i))}</{key}>" for i in item]
        elif key == "value":
            text = escape(_clean(item))
        else:
            scalar = str(item).lower() if isinstance(item, bool) else _clean(item)
            attrs.append(f" {key}={quoteattr(scalar)}")
    return f"<{tag}{''.join(attrs)}>{text}{''.join(children)}</{tag}>"


def _clean(value) -> str:
    #----- Control characters from bad tags would make the XML unreadable
    return "".join(c for c in str(value) if c >= " " or c in "\t\n\r")


def _reply(params, body: dict = None, error: SubError = None) -> Response:
    data = {"status": "failed" if error else "ok", "version": VERSION, "type": "tgmusic",
            "serverVersion": "1.0.0", "openSubsonic": True, **(body or {})}
    if error:
        data["error"] = {"code": error.code, "message": error.message}
    if params.get("f") in ("json", "jsonp"):
        return JSONResponse({"subsonic-response": data})
    root = {"xmlns": "http://subsonic.org/restapi", **data}
    return Response('<?xml version="1.0" encoding="UTF-8"?>' + _xml("subsonic-response", root), media_type="text/xml")


async def _authenticate(request: Request, params, cfg: dict) -> None:
    ip = request.headers.get("x-forwarded-for", "").split(",")[-1].strip() or (request.client.host if request.client else "")
    recent = [t for t in _failures.get(ip, []) if t > time.time() - 600]
    if len(recent) >= 20:
        raise SubError(40, "Too many failed logins. Try again later")
    password = cfg["app_password"]
    user_ok = params.get("u", "") == SettingsManager.current().admin_username
    token, salt, plain = params.get("t"), params.get("s"), params.get("p", "")
    if plain.startswith("enc:"):
        try:
            plain = bytes.fromhex(plain[4:]).decode()
        except ValueError:
            plain = ""
    if token and salt:
        expected, given = hashlib.md5((password + salt).encode()).hexdigest(), token.lower()
    else:
        expected, given = password, plain
    if password and user_ok and hmac.compare_digest(expected.encode(), given.encode()):
        return
    if len(_failures) > 1000:
        _failures.clear()
    _failures[ip] = [*recent, time.time()]
    raise SubError(40, "Wrong username or password")


#----- Shapes -----

def _iso(stamp) -> str:
    return datetime.fromtimestamp(stamp or 0, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _optional(out: dict, **values) -> dict:
    out.update({k: v for k, v in values.items() if v not in (None, "", 0)})
    return out


def song(t: dict) -> dict:
    out = {
        "id": t["id"], "parent": t["album_id"], "isDir": False, "type": "music", "mediaType": "song",
        "title": t["title"], "artist": t["artist"], "album": t.get("album") or "Unknown album",
        "albumId": t["album_id"], "artistId": t["artist_id"], "coverArt": t["album_id"],
        "duration": int(t.get("duration") or 0), "size": t.get("size") or 0, "suffix": t["format"],
        "contentType": MIME.get(t["format"]) or mimetypes.guess_type("a." + t["format"])[0] or "audio/mpeg",
        "path": f"{t['artist']}/{t.get('album') or 'Unknown album'}/{t['title']}.{t['format']}",
        "created": _iso(t.get("added")),
    }
    rate = int(t["size"] * 8 / t["duration"] / 1000) if t.get("size") and t.get("duration") else None
    _optional(out, track=t.get("track_no"), discNumber=t.get("disc_no"), year=t.get("year"),
              genre=t.get("genre"), bitRate=rate, samplingRate=t.get("sample_rate"),
              bitDepth=t.get("bit_depth"), playCount=t.get("plays"))
    if t.get("starred"):
        out["starred"] = _iso(t["starred"])
    return out


def _order(t):
    return (t.get("disc_no") or 1, t.get("track_no") or 10_000, t["title"].casefold())


def albums_of(tracks: list) -> list:
    groups: dict = {}
    for t in tracks:
        groups.setdefault(t["album_id"], []).append(t)
    out = []
    for aid, items in groups.items():
        first = sorted(items, key=_order)[0]
        name = first.get("album") or "Unknown album"
        album = {
            "id": aid, "name": name, "title": name, "album": name, "isDir": True,
            "artist": store.artist_name(first), "artistId": first["artist_id"], "coverArt": aid,
            "songCount": len(items), "duration": int(sum(i.get("duration") or 0 for i in items)),
            "created": _iso(max(i.get("added") or 0 for i in items)),
            "playCount": sum(i.get("plays") or 0 for i in items),
        }
        _optional(album, year=first.get("year"), genre=first.get("genre"))
        stars = [i["album_starred"] for i in items if i.get("album_starred")]
        if stars:
            album["starred"] = _iso(max(stars))
        album["_played"] = max(i.get("played") or 0 for i in items)
        out.append(album)
    return sorted(out, key=lambda a: a["name"].casefold())


def _public(albums: list) -> list:
    return [{k: v for k, v in a.items() if k != "_played"} for a in albums]


def artists_of(tracks: list) -> list:
    groups: dict = {}
    for t in tracks:
        groups.setdefault(t["artist_id"], []).append(t)
    out = []
    for rid, items in groups.items():
        artist = {"id": rid, "name": store.artist_name(items[0]), "coverArt": items[0]["album_id"],
                  "albumCount": len({i["album_id"] for i in items})}
        stars = [i["artist_starred"] for i in items if i.get("artist_starred")]
        if stars:
            artist["starred"] = _iso(max(stars))
        out.append(artist)
    return sorted(out, key=lambda a: a["name"].casefold())


def _index(artists: list) -> list:
    letters: dict = {}
    for a in artists:
        first = a["name"][:1].upper()
        letters.setdefault(first if first.isalpha() else "#", []).append(a)
    return [{"name": k, "artist": v} for k, v in sorted(letters.items())]


def _int(params, name: str, default: int, top: int = 500) -> int:
    try:
        return max(0, min(int(params.get(name, default)), top))
    except ValueError:
        return default


def _found(items: list, key: str, wanted: str) -> dict:
    for item in items:
        if item[key] == wanted:
            return item
    raise SubError(70, "Not found")


def _album_list(params, tracks: list) -> list:
    albums, kind = albums_of(tracks), params.get("type", "alphabeticalByName")
    if kind == "newest":
        albums.sort(key=lambda a: a["created"], reverse=True)
    elif kind == "random":
        random.shuffle(albums)
    elif kind == "alphabeticalByArtist":
        albums.sort(key=lambda a: (a["artist"].casefold(), a["name"].casefold()))
    elif kind == "frequent":
        albums = sorted((a for a in albums if a["playCount"]), key=lambda a: a["playCount"], reverse=True)
    elif kind == "recent":
        albums = sorted((a for a in albums if a["_played"]), key=lambda a: a["_played"], reverse=True)
    elif kind == "starred":
        albums = [a for a in albums if "starred" in a]
    elif kind == "byYear":
        low, high = _int(params, "fromYear", 0, 9999), _int(params, "toYear", 9999, 9999)
        albums = sorted((a for a in albums if min(low, high) <= a.get("year", 0) <= max(low, high)),
                        key=lambda a: a.get("year", 0), reverse=low > high)
    elif kind == "byGenre":
        albums = [a for a in albums if a.get("genre", "").casefold() == params.get("genre", "").casefold()]
    offset = _int(params, "offset", 0, 10**6)
    return _public(albums[offset:offset + _int(params, "size", 10)])


async def _playlist_out(doc: dict, by_id: dict, entries: bool = False) -> dict:
    songs = [by_id[i] for i in doc["tracks"] if i in by_id]
    out = {"id": doc["id"], "name": doc["name"], "owner": SettingsManager.current().admin_username,
           "public": False, "songCount": len(songs), "duration": int(sum(s.get("duration") or 0 for s in songs)),
           "created": _iso(doc.get("created")), "changed": _iso(doc.get("changed"))}
    if songs:
        out["coverArt"] = songs[0]["album_id"]
    if entries:
        out["entry"] = [song(s) for s in songs]
    return out


async def _require_playlist(pid):
    doc = await store.playlist(pid or "")
    if not doc:
        raise SubError(70, "Playlist not found")
    return doc


async def _star(params, value) -> None:
    tracks = await store.ready_tracks()
    wanted = {"starred": params.getlist("id"), "album_starred": params.getlist("albumId"),
              "artist_starred": params.getlist("artistId")}
    for t in tracks:
        #----- Clients may send an album or artist id in the plain "id" field
        for field, key in (("starred", "id"), ("album_starred", "album_id"), ("artist_starred", "artist_id")):
            if t[key] in wanted[field] or t[key] in wanted["starred"]:
                await store.set_fields(t["id"], **{field: value})


class Params:
    """Query string and form body together; repeated names are kept."""

    def __init__(self, pairs):
        self.pairs = pairs

    def get(self, name, default=None):
        return next((v for k, v in self.pairs if k == name), default)

    def getlist(self, name):
        return [v for k, v in self.pairs if k == name]


async def _handle(method: str, params: Params, request: Request):
    if method == "ping":
        return {}
    if method == "getLicense":
        return {"license": {"valid": True}}
    if method == "getUser":
        name = SettingsManager.current().admin_username
        return {"user": {"username": name, "adminRole": False, "streamRole": True, "downloadRole": True,
                         "playlistRole": True, "settingsRole": False, "scrobblingEnabled": True, "folder": [1]}}
    if method == "getMusicFolders":
        return {"musicFolders": {"musicFolder": [{"id": 1, "name": "TG Music"}]}}
    if method == "getScanStatus" or method == "startScan":
        return {"scanStatus": {"scanning": False, "count": await store.count("ready")}}
    if method == "getInternetRadioStations":
        return {"internetRadioStations": {"internetRadioStation": []}}
    if method == "getNowPlaying":
        return {"nowPlaying": {"entry": []}}
    if method in ("getArtistInfo", "getArtistInfo2"):
        return {method[3].lower() + method[4:]: {}}
    if method in ("getSimilarSongs", "getSimilarSongs2"):
        return {method[3].lower() + method[4:]: {"song": []}}
    if method == "setRating":
        return {}

    if method == "getCoverArt":
        wanted = params.get("id", "")
        track = await store.get_track(wanted)
        art = await store.get_art(track["album_id"] if track else wanted)
        if not art and wanted.startswith("ar-"):
            for t in await store.ready_tracks():
                if t["artist_id"] == wanted and (art := await store.get_art(t["album_id"])):
                    break
        if not art:
            raise SubError(70, "No cover")
        return Response(bytes(art["data"]), media_type=art["mime"], headers={"Cache-Control": "private, max-age=86400"})

    if method in ("stream", "download"):
        t = await store.get_track(params.get("id", ""))
        if not t or t["status"] == "hidden":
            raise SubError(70, "Song not found")
        #----- The original file is served; bitrate and format requests are ignored
        return await media_streamer(request, chat_id=t["chat_id"], msg_id=t["msg_id"],
                                    token="music", token_data={"name": "Music"})

    if method == "scrobble":
        if params.get("submission", "true") != "false":
            for tid in params.getlist("id"):
                await store.add_play(tid)
        return {}
    if method in ("star", "unstar"):
        await _star(params, int(time.time()) if method == "star" else None)
        return {}
    if method in ("getLyrics", "getLyricsBySongId"):
        if method == "getLyrics":
            hits = await store.search(f"{params.get('artist', '')} {params.get('title', '')}", 1)
            t = await store.get_track(hits[0]["id"]) if hits else None
        else:
            t = await store.get_track(params.get("id", ""))
        text = (t or {}).get("lyrics", "")
        if method == "getLyrics":
            return {"lyrics": {"value": text, **({"artist": t["artist"], "title": t["title"]} if t else {})}}
        lines = [{"value": line} for line in text.splitlines()]
        return {"lyricsList": {"structuredLyrics": [{"lang": "und", "synced": False, "line": lines}] if lines else []}}

    tracks = await store.ready_tracks()
    by_id = {t["id"]: t for t in tracks}

    if method in ("getArtists", "getIndexes"):
        key = "artists" if method == "getArtists" else "indexes"
        return {key: {"ignoredArticles": "", "index": _index(artists_of(tracks))}}
    if method == "getArtist":
        artist = _found(artists_of(tracks), "id", params.get("id"))
        mine = [t for t in tracks if t["artist_id"] == artist["id"]]
        return {"artist": {**artist, "album": _public(albums_of(mine))}}
    if method == "getAlbum":
        album = _public([_found(albums_of(tracks), "id", params.get("id"))])[0]
        mine = sorted((t for t in tracks if t["album_id"] == album["id"]), key=_order)
        return {"album": {**album, "song": [song(t) for t in mine]}}
    if method == "getMusicDirectory":
        wanted = params.get("id", "")
        if wanted.startswith("ar-"):
            artist = _found(artists_of(tracks), "id", wanted)
            child = _public(albums_of([t for t in tracks if t["artist_id"] == wanted]))
            return {"directory": {"id": wanted, "name": artist["name"], "child": child}}
        album = _found(albums_of(tracks), "id", wanted)
        mine = sorted((t for t in tracks if t["album_id"] == wanted), key=_order)
        return {"directory": {"id": wanted, "name": album["name"], "child": [song(t) for t in mine]}}
    if method == "getSong":
        return {"song": song(_found(tracks, "id", params.get("id")))}
    if method in ("getAlbumList", "getAlbumList2"):
        return {"albumList" if method == "getAlbumList" else "albumList2": {"album": _album_list(params, tracks)}}
    if method == "getRandomSongs":
        pool = [t for t in tracks if not params.get("genre") or t.get("genre") == params.get("genre")]
        return {"randomSongs": {"song": [song(t) for t in random.sample(pool, min(_int(params, "size", 10), len(pool)))]}}
    if method == "getGenres":
        genres = {t["genre"] for t in tracks if t.get("genre")}
        return {"genres": {"genre": [{"value": g, "songCount": sum(t.get("genre") == g for t in tracks),
                                      "albumCount": len({t["album_id"] for t in tracks if t.get("genre") == g})}
                                     for g in sorted(genres)]}}
    if method == "getSongsByGenre":
        mine = [t for t in tracks if t.get("genre", "").casefold() == params.get("genre", "").casefold()]
        offset = _int(params, "offset", 0, 10**6)
        return {"songsByGenre": {"song": [song(t) for t in mine[offset:offset + _int(params, "count", 10)]]}}
    if method == "getTopSongs":
        name = params.get("artist", "").casefold()
        mine = sorted((t for t in tracks if store.artist_name(t).casefold() == name),
                      key=lambda t: t.get("plays") or 0, reverse=True)
        return {"topSongs": {"song": [song(t) for t in mine[:_int(params, "count", 50)]]}}
    if method in ("search2", "search3"):
        #----- An empty query means "everything", which clients use to sync the library
        query = params.get("query", "").strip().strip('"').strip()
        words = query.casefold().split()

        def match(*values):
            return all(w in " ".join(values).casefold() for w in words)

        def page(items, name):
            offset = _int(params, name + "Offset", 0, 10**6)
            return items[offset:offset + _int(params, name + "Count", 20, 1000)]

        return {"searchResult" + method[-1]: {
            "artist": page([a for a in artists_of(tracks) if match(a["name"])], "artist"),
            "album": page(_public([a for a in albums_of(tracks) if match(a["name"], a["artist"])]), "album"),
            "song": [song(t) for t in page([t for t in tracks if match(t["title"], t["artist"], t.get("album", ""))], "song")],
        }}
    if method in ("getStarred", "getStarred2"):
        return {"starred" if method == "getStarred" else "starred2": {
            "artist": [a for a in artists_of(tracks) if "starred" in a],
            "album": _public([a for a in albums_of(tracks) if "starred" in a]),
            "song": [song(t) for t in tracks if t.get("starred")],
        }}
    if method == "getPlaylists":
        return {"playlists": {"playlist": [await _playlist_out(p, by_id) for p in await store.playlists()]}}
    if method == "getPlaylist":
        return {"playlist": await _playlist_out(await _require_playlist(params.get("id")), by_id, True)}
    if method == "createPlaylist":
        if params.get("playlistId"):
            doc = await _require_playlist(params.get("playlistId"))
        elif params.get("name"):
            doc = store.new_playlist(params.get("name")[:200])
        else:
            raise SubError(10, "A name is required")
        doc["tracks"] = params.getlist("songId")[:5000]
        await store.save_playlist(doc)
        return {"playlist": await _playlist_out(doc, by_id, True)}
    if method == "updatePlaylist":
        doc = await _require_playlist(params.get("playlistId"))
        doc["name"] = (params.get("name") or doc["name"])[:200]
        remove = {int(i) for i in params.getlist("songIndexToRemove") if i.isdigit()}
        #----- Indexes refer to the songs the client was shown, which skip unavailable ones
        shown = [i for i in doc["tracks"] if i in by_id]
        doc["tracks"] = ([v for n, v in enumerate(shown) if n not in remove] + params.getlist("songIdToAdd"))[:5000]
        await store.save_playlist(doc)
        return {}
    if method == "deletePlaylist":
        await store.delete_playlist(params.get("id", ""))
        return {}
    raise SubError(0, f"Not supported: {method}")


@router.api_route("/{method}", methods=["GET", "POST", "HEAD"])
async def endpoint(method: str, request: Request):
    pairs = list(request.query_params.multi_items())
    if request.method == "POST":
        pairs += [(k, str(v)) for k, v in (await request.form()).multi_items()]
    params, method = Params(pairs), method.removesuffix(".view")
    try:
        cfg = await store.get_config()
        if not cfg["enabled"]:
            raise SubError(0, "Music is disabled")
        if method == "getOpenSubsonicExtensions":
            return _reply(params, {"openSubsonicExtensions": [
                {"name": "formPost", "versions": [1]}, {"name": "songLyrics", "versions": [1]}]})
        await _authenticate(request, params, cfg)
        result = await _handle(method, params, request)
    except SubError as e:
        return _reply(params, error=e)
    return result if isinstance(result, Response) else _reply(params, result)
