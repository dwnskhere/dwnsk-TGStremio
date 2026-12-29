import hmac
import os
import secrets
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from Backend.fastapi.routes.stream_routes import media_streamer
from Backend.fastapi.security.credentials import require_auth
from Backend.fastapi.themes import get_theme, theme_key
from Backend.helper.settings_manager import SettingsManager
from Backend.music import scanner, signing, store

router = APIRouter(prefix="/music", tags=["music"])
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "templates"))


def _public_base(request: Request) -> str:
    return SettingsManager.current().base_url or str(request.base_url).rstrip("/")


#----- Web panel (admin session) -----

@router.get("")
async def panel(request: Request, _=Depends(require_auth)):
    return templates.TemplateResponse(request, "music.html", {"theme": get_theme(theme_key(request))})


async def _state(request: Request) -> dict:
    import Backend.pyrofork.bot as botmod

    cfg = await store.get_config()
    key, base = cfg["addon_key"], _public_base(request)
    channels = []
    for chat_id in cfg["channels"]:
        scan = await store.scan_state(chat_id)
        #----- Strings: channel ids are too long to trust to every JSON client as numbers
        channels.append({"id": str(chat_id), "status": scan["status"], "indexed": scan["indexed"], "error": scan["error"]})
    tracks = await store.ready_tracks()
    return {
        "enabled": cfg["enabled"], "auto_index": cfg["auto_index"], "channels": channels,
        "userbot": botmod.Userbot is not None,
        "manifest_url": f"{base}/music/a/{key}/manifest.json" if key else "",
        "subsonic_url": f"{base}/music/subsonic",
        "username": SettingsManager.current().admin_username, "app_password": cfg["app_password"],
        "counts": {"tracks": len(tracks), "albums": len({t["album_id"] for t in tracks}),
                   "artists": len({t["artist_id"] for t in tracks}), "review": await store.count("needs_review")},
    }


@router.get("/api/state")
async def state(request: Request, _=Depends(require_auth)):
    return await _state(request)


@router.get("/api/tracks")
async def tracks(q: str = "", status: str = "", page: int = 0, _=Depends(require_auth)):
    rows, total = await store.browse(q, status if status in ("ready", "needs_review", "hidden") else "", max(page, 0))
    fields = ("id", "title", "artist", "album", "album_artist", "genre", "year", "track_no", "disc_no",
              "duration", "format", "bit_depth", "sample_rate", "status")
    return {"total": total, "size": 50, "tracks": [{f: t.get(f) for f in fields} for t in rows]}


class Edit(BaseModel):
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    album_artist: str | None = None
    genre: str | None = None
    year: int | None = None
    track_no: int | None = None
    disc_no: int | None = None
    duration: int | None = None


@router.patch("/api/tracks/{track_id}")
async def edit(track_id: str, body: Edit, _=Depends(require_auth)):
    changes = {k: v.strip()[:300] if isinstance(v, str) else v for k, v in body.model_dump(exclude_unset=True).items()}
    if "title" in changes and not changes["title"]:
        raise HTTPException(400, "Title cannot be empty")
    if not await store.edit_track(track_id, changes):
        raise HTTPException(404, "Track not found")
    return {"ok": True}


class Hidden(BaseModel):
    hidden: bool


#----- Hidden tracks stay in the database so a rescan does not bring them back
@router.put("/api/tracks/{track_id}/hidden")
async def hide(track_id: str, body: Hidden, _=Depends(require_auth)):
    if not await store.get_track(track_id):
        raise HTTPException(404, "Track not found")
    await store.set_fields(track_id, status="hidden" if body.hidden else "needs_review")
    if not body.hidden:
        await store.edit_track(track_id, {})
    return {"ok": True}


class Settings(BaseModel):
    enabled: bool | None = None
    auto_index: bool | None = None


@router.put("/api/settings")
async def settings(body: Settings, request: Request, _=Depends(require_auth)):
    await store.set_config(**body.model_dump(exclude_none=True))
    return await _state(request)


class Channel(BaseModel):
    chat_id: str


@router.post("/api/channels")
async def add_channel(body: Channel, request: Request, _=Depends(require_auth)):
    from Backend.pyrofork.bot import StreamBot

    try:
        chat_id = int(body.chat_id.strip())
    except ValueError:
        raise HTTPException(400, "Enter the numeric channel ID, for example -1001234567890")
    used = {str(c).removeprefix("-100") for c in SettingsManager._all_channel_ids(SettingsManager.current()._d)}
    if str(chat_id).removeprefix("-100") in used:
        raise HTTPException(400, "This channel is already used by TGStremio. Use a separate music channel")
    try:
        chat = await StreamBot.get_chat(chat_id)
        member = await StreamBot.get_chat_member(chat.id, "me")
    except Exception as e:
        raise HTTPException(400, f"The bot cannot access this channel: {e}")
    if member.status.name not in ("ADMINISTRATOR", "OWNER"):
        raise HTTPException(400, "Make the bot an admin of this channel first")
    cfg = await store.get_config()
    if chat.id not in cfg["channels"]:
        await store.set_config(channels=[*cfg["channels"], chat.id])
    return await _state(request)


@router.delete("/api/channels/{chat_id}")
async def remove_channel(chat_id: int, request: Request, _=Depends(require_auth)):
    await scanner.stop(chat_id)
    cfg = await store.get_config()
    await store.set_config(channels=[c for c in cfg["channels"] if c != chat_id])
    await store.delete_channel(chat_id)
    return await _state(request)


class Scan(BaseModel):
    action: str


@router.post("/api/channels/{chat_id}/scan")
async def scan(chat_id: int, body: Scan, request: Request, _=Depends(require_auth)):
    if chat_id not in (await store.get_config())["channels"]:
        raise HTTPException(404, "Unknown channel")
    if body.action == "stop":
        await scanner.stop(chat_id)
    else:
        try:
            await scanner.start(chat_id, restart=body.action == "rescan")
        except RuntimeError as e:
            raise HTTPException(400, str(e))
    return await _state(request)


@router.post("/api/key")
async def new_key(request: Request, _=Depends(require_auth)):
    await store.rotate_key()
    return await _state(request)


@router.delete("/api/key")
async def drop_key(request: Request, _=Depends(require_auth)):
    await store.revoke_key()
    return await _state(request)


@router.post("/api/password")
async def new_password(request: Request, _=Depends(require_auth)):
    await store.set_config(app_password=secrets.token_urlsafe(18))
    return await _state(request)


@router.delete("/api/password")
async def drop_password(request: Request, _=Depends(require_auth)):
    await store.set_config(app_password="")
    return await _state(request)


@router.get("/api/art/{album_id}")
async def art(album_id: str, _=Depends(require_auth)):
    found = await store.get_art(album_id)
    if not found:
        raise HTTPException(404, "No cover")
    return Response(bytes(found["data"]), media_type=found["mime"])


#----- BitChord addon (private key in the path) -----

async def addon_access(key: str) -> dict:
    cfg = await store.get_config()
    ok = cfg["addon_key"] and hmac.compare_digest(key.encode(), cfg["addon_key"].encode())
    if not (cfg["enabled"] and ok):
        raise HTTPException(404, "Not found")
    return cfg


@router.get("/a/{key}/manifest.json")
async def manifest(cfg: dict = Depends(addon_access)):
    return {
        "id": "private.tgstremio.music", "name": "TG Music", "version": "1.0.0",
        "description": "Private Telegram music library",
        "resources": ["search", "stream"], "allowDownloads": 1,
    }


@router.get("/a/{key}/search")
async def addon_search(q: str = "", cfg: dict = Depends(addon_access)):
    return {"tracks": [
        {"id": t["id"], "title": t["title"], "artist": t["artist"], "album": t["album"],
         "duration": t["duration"], "format": t["format"]}
        for t in await store.search(q)
    ]}


@router.get("/a/{key}/stream/{track_id}")
async def addon_stream(track_id: str, request: Request, cfg: dict = Depends(addon_access)):
    t = await store.get_track(track_id)
    if not t or t["status"] != "ready":
        raise HTTPException(404, "Track not found")
    exp = int(time.time()) + signing.LIFETIME
    sig = signing.sign(cfg["signing_secret"], track_id, exp)
    out = {
        "url": f"{_public_base(request)}/music/m/{track_id}.{t['format']}?exp={exp}&sig={sig}",
        "format": t["format"], "codec": t["format"], "manifest": "none", "encrypted": False,
    }
    #----- Unknown values are left out rather than guessed
    if t.get("sample_rate"):
        out["sampleRate"] = t["sample_rate"]
    if t.get("bit_depth"):
        out["bitDepth"] = t["bit_depth"]
    return out


#----- Audio (signed link, because the player sends no auth headers) -----

@router.api_route("/m/{track_id}.{ext}", methods=["GET", "HEAD"])
async def media(track_id: str, ext: str, request: Request, exp: int = 0, sig: str = ""):
    cfg = await store.get_config()
    if not (cfg["enabled"] and signing.valid(cfg["signing_secret"], track_id, exp, sig)):
        raise HTTPException(403, "Link expired or invalid")
    t = await store.get_track(track_id)
    if not t or t["status"] == "hidden":
        raise HTTPException(404, "Track not found")
    #----- A fixed token name, so no Stremio viewer's usage is touched
    return await media_streamer(request, chat_id=t["chat_id"], msg_id=t["msg_id"],
                                token="music", token_data={"name": "Music"})
