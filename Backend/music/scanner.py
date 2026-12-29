"""Resumable history backfill with the Userbot, newest message first."""
import asyncio

from pyrogram.errors import FloodWait

import Backend.pyrofork.bot as botmod
from Backend.logger import LOGGER
from Backend.music import indexer, parser, store

_tasks: dict = {}


def running(chat_id: int) -> bool:
    task = _tasks.get(chat_id)
    return bool(task and not task.done())


async def start(chat_id: int, restart: bool = False) -> None:
    if botmod.Userbot is None:
        raise RuntimeError("Scanning needs the Userbot. Add its session in TGStremio settings")
    if running(chat_id):
        return
    state = await store.scan_state(chat_id)
    if restart or state["status"] == "done":
        state.update(cursor=0, indexed=0)
    state.update(status="running", error="")
    await store.save_scan_state(state)
    _tasks[chat_id] = asyncio.create_task(_run(state))


async def stop(chat_id: int) -> None:
    state = await store.scan_state(chat_id)
    task = _tasks.pop(chat_id, None)
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        state = await store.scan_state(chat_id)
    state["status"] = "paused"
    await store.save_scan_state(state)


#----- Called at startup: continue scans cut off by a restart
async def resume_all() -> None:
    for state in await store.scan_states():
        if state["status"] == "running":
            try:
                await start(state["chat_id"])
            except RuntimeError as e:
                await store.save_scan_state({**state, "status": "paused", "error": str(e)})


async def _run(state: dict) -> None:
    client, chat_id, resolved = botmod.Userbot, state["chat_id"], False
    try:
        while True:
            try:
                page = [m async for m in client.get_chat_history(chat_id, limit=100, offset_id=state["cursor"])]
                if not page:
                    break
                for message in page:
                    if parser.audio_media(message) and not await store.get_track(store.track_id(chat_id, message.id)):
                        await indexer.index_message(client, message)
                        state["indexed"] += 1
                    state["cursor"] = message.id
                    await store.save_scan_state(state)
                await asyncio.sleep(1)
            except FloodWait as e:
                LOGGER.warning(f"Music scan: Telegram asked to wait {e.value}s")
                await asyncio.sleep(int(e.value) + 1)
            except (ValueError, KeyError) as e:
                #----- An in-memory session may not know the channel until dialogs are loaded
                if resolved:
                    raise
                resolved = True
                LOGGER.info(f"Music scan: resolving channel ({e})")
                async for _ in client.get_dialogs():
                    pass
        state["status"] = "done"
    except Exception as e:
        LOGGER.error(f"Music scan of {chat_id} failed: {e}")
        state.update(status="error", error=str(e)[:300])
    await store.save_scan_state(state)
