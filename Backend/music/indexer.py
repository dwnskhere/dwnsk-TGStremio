"""Turn one Telegram message into a library track. Shared by live uploads and the scanner."""
from Backend.logger import LOGGER
from Backend.music import parser, store

MAX_CHUNKS = 3


async def _file_head(client, message) -> bytes:
    #----- Read 1 MiB chunks until the FLAC metadata (cover included) is complete
    head = b""
    async for chunk in client.stream_media(message, limit=MAX_CHUNKS):
        head += chunk
        if parser.flac_header_size(head) <= len(head):
            break
    return head


async def index_message(client, message):
    media = parser.audio_media(message)
    if not media:
        return None
    try:
        head = await _file_head(client, message)
        tags = parser.read_tags(head)
    except Exception as e:
        if type(e).__name__ == "FloodWait":
            raise
        LOGGER.warning(f"Music: could not read tags of message {message.id}: {e}")
        head, tags = b"", {}
    track = parser.build_track(media, tags, message.chat.id, message.id,
                               store.track_id(message.chat.id, message.id))
    await store.upsert_track(track)
    saved = await store.get_track(track["id"])
    art = parser.read_art(head)
    if art and not await store.get_art(saved["album_id"]):
        await store.save_art(saved["album_id"], *art)
    return saved
