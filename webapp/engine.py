"""Copy chats and forum topics with the existing Telethon session."""

import asyncio
import json
import os
import random
import signal
import subprocess
from pathlib import Path

from telethon import TelegramClient, utils
from telethon.errors import RPCError
from telethon.tl.functions.channels import ToggleForumRequest
from telethon.tl.functions.messages import CreateForumTopicRequest, GetForumTopicsRequest

import config
from src.cloner import execute_cloning
from src.logger import get_logger, setup_logger
from src.progress import load_progress
from src.utils import get_entity_display_name, get_entity_username

logger = get_logger()

ROOT = Path(__file__).resolve().parents[1]
STATE_PATH = ROOT / "web_state.json"
JOB_PATH = ROOT / "web_job.json"
REQUEST_PATH = ROOT / "web_request.json"
STOP_PATH = ROOT / "web_stop"
SESSION_PATH = str(ROOT / "session" / "cloner_session")
TOPIC_COLORS = (0x6FB9F0, 0xFFD67E, 0xCB86DB, 0x8EEE98, 0xFF93B2, 0xFB6F5F)
TMUX_COPY = "tgbackup"

class CopyStopped(Exception):
    """The user asked the tmux copy to stop."""


client: TelegramClient | None = None
_who: dict = {}
_handoff = False
_chats_cache: list[dict] | None = None
_chats_lock = asyncio.Lock()
_state_lock = asyncio.Lock()
_job_lock = asyncio.Lock()

job: dict = {
    "status": "idle",
    "message": "Nothing running.",
    "source_title": "",
    "dest_title": "",
    "use_topics": False,
    "topic_title": "",
    "topic_index": 0,
    "topic_total": 0,
    "copied": 0,
    "failed": 0,
    "last_id": 0,
    "log": [],
}


def _memory_snapshot() -> dict:
    return {
        "status": job["status"],
        "message": job["message"],
        "source_title": job["source_title"],
        "dest_title": job["dest_title"],
        "use_topics": job["use_topics"],
        "topic_title": job["topic_title"],
        "topic_index": job["topic_index"],
        "topic_total": job["topic_total"],
        "copied": job["copied"],
        "failed": job["failed"],
        "last_id": job["last_id"],
        "log": list(job["log"]),
        "running": False,
    }


def _flush_job() -> None:
    tmp = JOB_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(_memory_snapshot()), encoding="utf-8")
    os.replace(tmp, JOB_PATH)


def _read_job_file() -> dict:
    try:
        data = json.loads(JOB_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _memory_snapshot()
    if not isinstance(data, dict):
        return _memory_snapshot()
    return data


def _tmux_up(name: str) -> bool:
    result = subprocess.run(
        ["tmux", "has-session", "-t", name],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def copy_in_tmux() -> bool:
    return _tmux_up(TMUX_COPY) or _tmux_up("backup")


def job_snapshot() -> dict:
    data = _read_job_file() if JOB_PATH.exists() else _memory_snapshot()
    running = copy_in_tmux()
    data["running"] = running and data.get("status") in ("running", "stopping")
    if not running and data.get("status") in ("running", "stopping"):
        data["status"] = "stopped"
        data["running"] = False
        data["message"] = data.get("message") or "Stopped. Start again to continue from the last saved message."
    return data


def _log(text: str) -> None:
    logger.info(text)
    job["message"] = text
    job["log"].append(text)
    del job["log"][:-40]
    _flush_job()


def _pair_key(source_id: str, dest_id: str) -> str:
    return f"{source_id}|{dest_id}"


def _read_state() -> dict:
    if not STATE_PATH.exists():
        return {"pairs": {}}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"pairs": {}}
    if not isinstance(data, dict) or not isinstance(data.get("pairs"), dict):
        return {"pairs": {}}
    return data


def _write_state(data: dict) -> None:
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def seed_cli_checkpoint() -> None:
    """Keep the CLI's saved message id so a full-chat resume does not repost it."""
    if STATE_PATH.exists():
        return
    saved = load_progress()
    if not saved:
        return
    key = _pair_key(str(saved.source_id), str(saved.destination_id))
    _write_state({
        "pairs": {
            key: {
                "plain": {
                    "last_id": int(saved.last_source_msg_id),
                    "copied": int(saved.copied_count),
                    "done": False,
                    "source_title": saved.source_title,
                    "dest_title": saved.destination_title,
                },
                "topics": {},
            }
        }
    })


async def connect() -> None:
    global client
    setup_logger()
    seed_cli_checkpoint()
    client = TelegramClient(SESSION_PATH, config.API_ID, config.API_HASH)
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError("Telegram session is not signed in")
    me = await client.get_me()
    _who.clear()
    _who.update({
        "name": get_entity_display_name(me),
        "username": get_entity_username(me) or "",
    })
    logger.info("Web app connected as %s", _who["name"])


async def disconnect() -> None:
    global client
    if client is not None:
        await client.disconnect()
        client = None


async def account() -> dict:
    if _who:
        return dict(_who)
    if client is None:
        raise RuntimeError("Telegram is busy with a copy. Try again when it finishes.")
    me = await client.get_me()
    _who.clear()
    _who.update({
        "name": get_entity_display_name(me),
        "username": get_entity_username(me) or "",
    })
    return dict(_who)


def _chat_record(dialog) -> dict | None:
    entity = dialog.entity
    if dialog.is_user and not getattr(entity, "is_self", False):
        return None
    peer_id = str(utils.get_peer_id(entity))
    if getattr(entity, "is_self", False):
        kind = "saved"
        title = "Saved Messages"
        forum = False
        can_post = True
    elif getattr(entity, "megagroup", False) or dialog.is_group:
        kind = "group"
        title = (dialog.name or "").strip() or "Untitled group"
        forum = bool(getattr(entity, "forum", False))
        can_post = True
    elif dialog.is_channel:
        kind = "channel"
        title = (dialog.name or "").strip() or "Untitled channel"
        forum = False
        rights = getattr(entity, "admin_rights", None)
        can_post = bool(getattr(entity, "creator", False) or (rights and rights.post_messages))
    else:
        return None
    return {
        "id": peer_id,
        "title": title,
        "username": get_entity_username(entity) or "",
        "kind": kind,
        "forum": forum,
        "can_post": can_post,
    }


async def list_chats(refresh: bool = False) -> list[dict]:
    global _chats_cache
    async with _chats_lock:
        if _chats_cache is not None and not refresh:
            return _chats_cache
        if client is None:
            raise RuntimeError("A copy is running in tmux. The chat list comes back when it finishes.")
        rows = []
        async for dialog in client.iter_dialogs():
            row = _chat_record(dialog)
            if row:
                rows.append(row)
        rows.sort(key=lambda row: ({"saved": 0, "group": 1, "channel": 2}.get(row["kind"], 3), row["title"].casefold()))
        _chats_cache = rows
        return rows


async def _entity(chat_id: str):
    return await client.get_entity(int(chat_id))


async def list_topics(chat_id: str) -> dict:
    if client is None:
        raise RuntimeError("A copy is running in tmux. Topic names come back when it finishes.")
    entity = await _entity(chat_id)
    if not getattr(entity, "forum", False):
        return {"forum": False, "topics": []}
    topics = []
    offset_date = None
    offset_id = 0
    offset_topic = 0
    while True:
        result = await client(GetForumTopicsRequest(
            peer=entity,
            offset_date=offset_date,
            offset_id=offset_id,
            offset_topic=offset_topic,
            limit=100,
        ))
        batch = list(result.topics or [])
        if not batch:
            break
        messages = {msg.id: msg for msg in (result.messages or []) if getattr(msg, "id", None)}
        for topic in batch:
            topics.append({
                "id": int(topic.id),
                "title": topic.title or "Untitled",
                "closed": bool(getattr(topic, "closed", False)),
            })
        if len(batch) < 100:
            break
        last = batch[-1]
        anchor = messages.get(last.top_message)
        if anchor is None or getattr(anchor, "date", None) is None:
            break
        offset_date = anchor.date
        offset_id = int(last.top_message)
        offset_topic = int(last.id)
    if not any(topic["id"] == 1 for topic in topics):
        topics.insert(0, {"id": 1, "title": "General", "closed": False})
    topics.sort(key=lambda topic: (topic["id"] != 1, topic["title"].casefold()))
    return {"forum": True, "topics": topics}


def checkpoint(source_id: str, dest_id: str) -> dict:
    state = _read_state()
    pair = state["pairs"].get(_pair_key(source_id, dest_id)) or {}
    plain = pair.get("plain") or None
    topics = pair.get("topics") or {}
    done = []
    partial = []
    for topic_id, row in topics.items():
        item = {
            "id": int(topic_id),
            "title": row.get("title") or "",
            "copied": int(row.get("copied") or 0),
            "last_id": int(row.get("last_id") or 0),
        }
        if row.get("done"):
            done.append(item)
        elif item["last_id"] or item["copied"]:
            partial.append(item)
    return {"plain": plain, "done": done, "partial": partial}


def _save_pair(source_id: str, dest_id: str, mutate) -> None:
    state = _read_state()
    key = _pair_key(source_id, dest_id)
    pair = state["pairs"].get(key) or {"plain": None, "topics": {}}
    pair.setdefault("topics", {})
    mutate(pair)
    state["pairs"][key] = pair
    _write_state(state)


def _topic_id_from_result(result) -> int:
    updates = list(getattr(result, "updates", None) or [])
    for update in updates:
        message = getattr(update, "message", None)
        action = getattr(message, "action", None)
        if action is not None and action.__class__.__name__ == "MessageActionTopicCreate":
            return int(message.id)
    raise RuntimeError("Telegram created a topic but did not return its id")


async def _ensure_forum(entity):
    if getattr(entity, "forum", False):
        return entity
    if not getattr(entity, "megagroup", False):
        raise RuntimeError(
            "Topic split needs a group as the destination. Pick a group, or turn topic split off to copy the whole chat."
        )
    try:
        await client(ToggleForumRequest(channel=entity, enabled=True, tabs=False, sidebar=False))
    except RPCError as exc:
        raise RuntimeError(
            "Could not turn on topics in the destination. Your account needs permission to manage that group. "
            + str(exc)
        ) from exc
    return await client.get_entity(entity)


async def _ensure_dest_topic(dest, source_topic: dict, known: dict[str, int]) -> int:
    title = (source_topic["title"] or "Untitled").replace("\n", " ").strip()[:128] or "Untitled"
    key = title.casefold()
    if key in known:
        return known[key]
    existing = await list_topics(str(utils.get_peer_id(dest)))
    for topic in existing["topics"]:
        known[topic["title"].casefold()] = int(topic["id"])
    if key in known:
        return known[key]
    try:
        created = await client(CreateForumTopicRequest(
            peer=dest,
            title=title,
            icon_color=TOPIC_COLORS[sum(title.encode("utf-8")) % len(TOPIC_COLORS)],
            random_id=random.SystemRandom().getrandbits(63) or 1,
        ))
    except RPCError:
        existing = await list_topics(str(utils.get_peer_id(dest)))
        for topic in existing["topics"]:
            known[topic["title"].casefold()] = int(topic["id"])
        if key in known:
            return known[key]
        raise
    topic_id = _topic_id_from_result(created)
    known[key] = topic_id
    return topic_id


def _clear_runtime_progress() -> None:
    path = ROOT / "progress.json"
    if path.exists():
        path.unlink()


def _bind_progress_hook(source_id: str, dest_id: str, topic_id: int | None, title: str) -> None:
    import src.cloner as cloner_mod
    import src.progress as progress_mod

    def wrapped(record) -> None:
        if STOP_PATH.exists():
            raise CopyStopped("Stopped. Start again to continue from the last saved message.")
        progress_mod.save_progress(record)
        job["last_id"] = int(record.last_source_msg_id)
        job["copied"] = int(record.copied_count)

        def mutate(pair: dict) -> None:
            if topic_id is None:
                pair["plain"] = {
                    "last_id": int(record.last_source_msg_id),
                    "copied": int(record.copied_count),
                    "done": False,
                }
                return
            current = pair["topics"].get(str(topic_id)) or {}
            current.update({
                "title": title,
                "last_id": int(record.last_source_msg_id),
                "copied": int(record.copied_count),
                "done": False,
                "dest_topic_id": current.get("dest_topic_id"),
            })
            pair["topics"][str(topic_id)] = current

        _save_pair(source_id, dest_id, mutate)
        _flush_job()

    cloner_mod.save_progress = wrapped


def _mark_done(source_id: str, dest_id: str, topic_id: int | None, title: str) -> None:
    def mutate(pair: dict) -> None:
        if topic_id is None:
            current = pair.get("plain") or {}
            current["done"] = True
            pair["plain"] = current
            return
        current = pair["topics"].get(str(topic_id)) or {}
        current["title"] = title
        current["done"] = True
        pair["topics"][str(topic_id)] = current

    _save_pair(source_id, dest_id, mutate)


async def _copy_span(source, dest, source_topic_id: int | None, dest_topic_id: int | None, resume_from: int, already_copied: int) -> None:
    config.SOURCE_TOPIC_ID = source_topic_id
    config.DESTINATION_TOPIC_ID = dest_topic_id
    config.DRY_RUN = False
    _clear_runtime_progress()
    await execute_cloning(
        client=client,
        source_id=utils.get_peer_id(source),
        destination_id=utils.get_peer_id(dest),
        source_title=get_entity_display_name(source),
        destination_title=get_entity_display_name(dest),
        source_username=get_entity_username(source),
        dest_username=get_entity_username(dest),
        resume_from_msg_id=resume_from,
        initial_copied=already_copied,
    )


async def _run(source_id: str, dest_id: str, use_topics: bool, topic_ids: list[int], start_over: bool) -> None:
    source = await _entity(source_id)
    dest = await _entity(dest_id)
    job["source_title"] = get_entity_display_name(source)
    job["dest_title"] = get_entity_display_name(dest)
    job["use_topics"] = use_topics
    pair = checkpoint(source_id, dest_id)
    failed: list[str] = []

    if not use_topics:
        plain = None if start_over else (pair.get("plain") or None)
        resume_from = int(plain["last_id"]) if plain else 0
        already = int(plain["copied"]) if plain else 0
        if plain and plain.get("done"):
            job["status"] = "done"
            _log(f"{job['source_title']} was already copied to {job['dest_title']}.")
            return
        job["topic_total"] = 1
        job["topic_index"] = 1
        job["topic_title"] = ""
        _log(f"Copying {job['source_title']} to {job['dest_title']}.")
        _bind_progress_hook(source_id, dest_id, None, "")
        await _copy_span(source, dest, None, None, resume_from, already)
        _mark_done(source_id, dest_id, None, "")
        job["status"] = "done"
        _log("Copy finished.")
        return

    catalog = await list_topics(source_id)
    if not catalog["forum"]:
        raise RuntimeError("That source has no topics. Turn topic split off to copy the whole chat.")
    by_id = {int(topic["id"]): topic for topic in catalog["topics"]}
    chosen = []
    for topic_id in topic_ids:
        topic = by_id.get(int(topic_id))
        if topic is None:
            raise RuntimeError(f"Topic {topic_id} is not in the source chat.")
        chosen.append(topic)
    if not chosen:
        raise RuntimeError("Pick at least one topic.")

    dest = await _ensure_forum(dest)
    known: dict[str, int] = {}
    saved_topics = {int(topic_id): row for topic_id, row in (_read_state()["pairs"].get(_pair_key(source_id, dest_id), {}).get("topics") or {}).items()}
    job["topic_total"] = len(chosen)

    for index, topic in enumerate(chosen, start=1):
        title = topic["title"]
        saved = None if start_over else saved_topics.get(int(topic["id"]))
        if saved and saved.get("done"):
            _log(f"Skipping {title}. It already finished.")
            continue
        job["topic_index"] = index
        job["topic_title"] = title
        dest_topic_id = int(saved["dest_topic_id"]) if saved and saved.get("dest_topic_id") else await _ensure_dest_topic(dest, topic, known)

        def store_dest(pair, dest_topic_id=dest_topic_id, topic=topic, title=title):
            current = pair["topics"].get(str(topic["id"])) or {}
            current.update({"title": title, "dest_topic_id": dest_topic_id, "done": False})
            pair["topics"][str(topic["id"])] = current

        _save_pair(source_id, dest_id, store_dest)
        resume_from = int(saved["last_id"]) if saved else 0
        already = int(saved["copied"]) if saved else 0
        _log(f"Copying topic {index} of {len(chosen)}: {title}.")
        _bind_progress_hook(source_id, dest_id, int(topic["id"]), title)
        try:
            await _copy_span(source, dest, int(topic["id"]), dest_topic_id, resume_from, already)
            _mark_done(source_id, dest_id, int(topic["id"]), title)
        except (asyncio.CancelledError, CopyStopped):
            raise
        except Exception as exc:
            logger.exception("Topic copy failed")
            failed.append(f"{title}: {exc}")
            _log(f"Could not finish {title}. {exc}")

    if failed:
        job["failed"] = len(failed)
        job["status"] = "error"
        job["message"] = "Some topics did not finish. " + " ".join(failed[:3])
        _flush_job()
        return
    job["status"] = "done"
    _log("Selected topics are copied.")


def _pane_pid(session: str) -> int | None:
    try:
        output = subprocess.check_output(
            ["tmux", "list-panes", "-t", session, "-F", "#{pane_pid}"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    line = output.strip().splitlines()
    if not line or not line[0].strip().isdigit():
        return None
    return int(line[0].strip())


async def start_job(source_id: str, dest_id: str, use_topics: bool, topic_ids: list[int], start_over: bool) -> dict:
    global _handoff
    async with _job_lock:
        if copy_in_tmux():
            raise RuntimeError("A copy is already running in tmux. Closing SSH does not stop it.")
        if source_id == dest_id:
            raise RuntimeError("Source and destination are the same chat.")
        if STOP_PATH.exists():
            STOP_PATH.unlink()
        REQUEST_PATH.write_text(json.dumps({
            "source_id": source_id,
            "dest_id": dest_id,
            "use_topics": use_topics,
            "topic_ids": topic_ids,
            "start_over": start_over,
        }), encoding="utf-8")
        job.update({
            "status": "running",
            "message": "Starting in tmux. You can close SSH.",
            "source_title": "",
            "dest_title": "",
            "use_topics": use_topics,
            "topic_title": "",
            "topic_index": 0,
            "topic_total": len(topic_ids) if use_topics else 1,
            "copied": 0,
            "failed": 0,
            "last_id": 0,
            "log": ["Starting in tmux. You can close SSH."],
        })
        _flush_job()
        _handoff = True
        try:
            await disconnect()
            subprocess.run(
                [
                    "tmux", "new-session", "-d", "-s", TMUX_COPY, "-c", str(ROOT),
                    "--", str(ROOT / ".venv/bin/python"), "-m", "webapp.worker",
                ],
                check=True,
                env={**os.environ, "CLONER_QUIET": "1"},
            )
            for _ in range(30):
                if _tmux_up(TMUX_COPY):
                    break
                await asyncio.sleep(0.1)
            else:
                raise RuntimeError("tmux did not keep the copy running")
        except Exception:
            _handoff = False
            if client is None:
                await connect()
            raise
        finally:
            _handoff = False
    return job_snapshot()


async def stop_job() -> dict:
    if not copy_in_tmux():
        snapshot = job_snapshot()
        snapshot["message"] = "Nothing is running."
        snapshot["running"] = False
        return snapshot
    STOP_PATH.write_text("1", encoding="utf-8")
    for name in (TMUX_COPY, "backup"):
        pid = _pane_pid(name)
        if pid:
            try:
                os.kill(pid, signal.SIGINT)
            except OSError:
                pass
    data = _read_job_file()
    data["status"] = "stopping"
    data["running"] = True
    data["message"] = "Stopping after the current message. Progress stays saved."
    tmp = JOB_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, JOB_PATH)
    return data


async def watch_session() -> None:
    """Release the Telegram login while a tmux copy holds it, then take it back."""
    while True:
        await asyncio.sleep(2)
        if _handoff:
            continue
        try:
            if copy_in_tmux():
                if client is not None:
                    await disconnect()
            elif client is None:
                await connect()
        except Exception:
            logger.exception("Telegram session handoff failed")
