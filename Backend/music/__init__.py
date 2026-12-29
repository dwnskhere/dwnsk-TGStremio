"""Private music library (BitChord addon and OpenSubsonic API), served under /music."""
from pyrogram import filters
from pyrogram.handlers import DeletedMessagesHandler, MessageHandler

from Backend.logger import LOGGER
from Backend.music.routes import router
from Backend.music.subsonic import router as subsonic_router

__all__ = ["router", "subsonic_router", "init_music"]


async def init_music() -> None:
    #----- A music failure must never stop the video side
    try:
        from Backend.music import live, scanner, store
        from Backend.pyrofork.bot import StreamBot

        await store.ensure_indexes()
        StreamBot.add_handler(MessageHandler(live.on_upload, filters.channel & (filters.audio | filters.document)), group=5)
        StreamBot.add_handler(DeletedMessagesHandler(live.on_deleted), group=5)
        await scanner.resume_all()
        LOGGER.info("Music module ready at /music")
    except Exception as e:
        LOGGER.error(f"Music module failed to start: {e}")
