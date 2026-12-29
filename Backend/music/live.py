from Backend.logger import LOGGER
from Backend.music import indexer, store


async def on_upload(client, message):
    try:
        cfg = await store.get_config()
        if not (cfg["enabled"] and cfg["auto_index"]) or message.chat.id not in cfg["channels"]:
            return
        track = await indexer.index_message(client, message)
        if track:
            LOGGER.info(f"Music: indexed {track['artist']} - {track['title']} ({track['status']})")
    except Exception as e:
        LOGGER.error(f"Music: indexing message {message.id} failed: {e}")


async def on_deleted(client, messages):
    cfg = await store.get_config()
    by_chat = {}
    for m in messages:
        if m.chat and m.chat.id in cfg["channels"]:
            by_chat.setdefault(m.chat.id, []).append(m.id)
    for chat_id, ids in by_chat.items():
        await store.delete_messages(chat_id, ids)
