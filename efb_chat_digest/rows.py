"""Read one Beijing day of a Telegram chat from ETM's message log, grouped by Topic."""

from __future__ import annotations

import base64
import datetime
import io
import logging
import pickle
import re
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from efb_telegram_master.db import MsgLog, SlaveChatInfo, TopicAssoc, database
from efb_telegram_master.db_runtime import connection_scope
from PIL import Image

log = logging.getLogger(__name__)

BEIJING = datetime.timezone(datetime.timedelta(hours=8))
MASTER = "blueset.telegram"
ANIMATED_TYPES = {"Animation", "AnimatedSticker", "VideoSticker"}
ANIMATED_MIMES = {"image/gif", "application/x-tgsticker", "video/webm"}
PLACEHOLDERS = {"Video": "[视频]", "Video_note": "[视频]", "Voice": "[语音]", "Audio": "[音频]", "Document": "[文件]"}
IMAGE_SIZE = (512, 512)
CQ_IMAGE = re.compile(r"\[CQ:image,[^\]]*\]")


@dataclass
class Row:
    key: str
    link: str | None
    text: str
    image: tuple[str, str | None] | None = None  # file id and the bot that can fetch it


@dataclass
class Topic:
    thread: str | None  # None is General
    name: str
    rows: list[Row] = field(default_factory=list)


def day_window(day: datetime.date) -> tuple[datetime.datetime, datetime.datetime]:
    """A Beijing day as naive UTC, the way msglog.time is stored."""
    start = datetime.datetime.combine(day, datetime.time()) - datetime.timedelta(hours=8)
    return start, start + datetime.timedelta(days=1)


def message_link(master_msg_id: str, thread: str | None) -> str | None:
    chat, message = master_msg_id.split(".", 1)
    if not chat.startswith("-100"):
        return None  # only supergroups have t.me/c links
    return f"https://t.me/c/{chat[4:]}/{thread}/{message}" if thread else f"https://t.me/c/{chat[4:]}/{message}"


def read_day(chat: str, day: datetime.date) -> list[Topic]:
    """Rows of Telegram chat ``chat`` on Beijing day ``day`` from group sources (both directions), keyed per Topic."""
    start, end = day_window(day)
    with connection_scope(database):
        groups = {
            f"{c.slave_channel_id} {c.slave_chat_uid}": c.slave_chat_alias or c.slave_chat_name
            for c in SlaveChatInfo.select().where(
                SlaveChatInfo.slave_chat_group_id.is_null(), SlaveChatInfo.slave_chat_type == "Group"
            )
        }
        threads = {
            t.slave_uid: t.message_thread_id for t in TopicAssoc.select().where(TopicAssoc.topic_chat_id == chat)
        }
        rows = list(
            MsgLog.select()
            .where(
                MsgLog.time >= start,
                MsgLog.time < end,
                MsgLog.master_msg_id.startswith(f"{chat}."),
                MsgLog.slave_origin_uid.in_(list(groups)),
            )
            .order_by(MsgLog.time)
        )
        # Image and text rows name their author by uid; the day's aggregates carry uid and name together.
        names = {
            child["author_uid"]: child["author_name"]
            for row in rows
            if row.aggregate
            for child in row.aggregate["children"]
            if child.get("author_uid") and child.get("author_name")
        }
        topics: dict[str | None, Topic] = {}
        seen: dict[tuple[str | None, str], str] = {}
        for row in rows:
            thread = row.master_message_thread_id or threads.get(row.slave_origin_uid)
            topic = topics.setdefault(thread, Topic(thread, groups[row.slave_origin_uid] if thread else "General"))
            key = f"m{len(topic.rows) + 1}"
            text, image = _body(row, names), None
            media = _media(row)
            if media is None and row.file_unique_id and (thread, row.file_unique_id) in seen:
                media = f"[同 {seen[thread, row.file_unique_id]} 的图片]"
            elif media is None:
                if row.file_unique_id:
                    seen[thread, row.file_unique_id] = key
                image = (row.file_id, row.file_bot_id) if row.file_id else None
                media = "" if image else "[图片无法读取]"
            text = "\n".join(part for part in (text, media) if part)
            if text.strip() or image:
                topic.rows.append(Row(key, message_link(row.master_msg_id, thread), text, image))
    return list(topics.values())


def _body(row: MsgLog, names: dict[str, str]) -> str:
    aggregate = row.aggregate
    if aggregate:
        # Each child's slice already reads "Name: HH:MM\nbody"; removed and moved children are left out.
        active = {(c["origin_uid"], c["source_id"]) for c in aggregate["children"] if c["status"] == "active"}
        encoded = aggregate["confirmed_text"].encode("utf-16-le")
        return CQ_IMAGE.sub(
            "[图片]",
            "\n\n".join(
                encoded[r["start"] * 2 : r["end"] * 2].decode("utf-16-le")
                for r in aggregate["confirmed_ranges"]
                if (r["origin_uid"], r["source_id"]) in active
            ),
        )
    body = CQ_IMAGE.sub("[图片]", row.text or "")
    misc = pickle.loads(bytes(row.pickle)) if row.pickle else {}
    card = misc.get("attributes")  # one MessageAttribute; only a link card has a URL
    if getattr(card, "url", None):
        body += f"\n[{getattr(card, 'title', '') or ''}] {card.url}"
    time = row.time.replace(tzinfo=datetime.timezone.utc).astimezone(BEIJING).strftime("%H:%M")
    # A row sent from Telegram into the chat has "You" as its member; ETM stores the sender's name in the pickle.
    name = (
        _member_name(row.slave_member_uid, names)
        if row.sent_to == MASTER
        else misc.get("telegram_sender_name") or "Telegram 用户"
    )
    return f"{name}: {time}\n{body}"


def _member_name(uid: str | None, names: dict[str, str]) -> str:
    if not uid:
        return "?"
    return names.get(uid) or uid.split(" ")[1]


def _media(row: MsgLog) -> str | None:
    """None for an image the model can see, else the placeholder text for this row's media (may be empty)."""
    kind, mime = row.media_type or "", row.mime or ""
    if kind in ANIMATED_TYPES or mime in ANIMATED_MIMES:
        return "[动图]"
    if kind in ("Photo", "Sticker") or (kind == "Document" and mime.startswith("image/")):
        return None
    return PLACEHOLDERS.get(kind, "")


def load_image(bot_manager, file_id: str, owner: str | None) -> str | None:
    """The image shrunk to fit 512x512 as a JPEG data URL, or None. The file URL holds a bot token: never log it."""
    try:
        path = bot_manager.get_file(file_id, sender_bot_id=owner).file_path
        if urlsplit(path).scheme:
            # urllib, not httpx: httpx logs every request URL at INFO, and this one holds the bot token.
            with urllib.request.urlopen(path, timeout=60) as response:
                data = response.read()
        else:
            data = Path(path).read_bytes()
        with Image.open(io.BytesIO(data)) as image:
            image.thumbnail(IMAGE_SIZE)
            if image.mode in ("RGBA", "LA", "P"):
                rgba = image.convert("RGBA")
                image = Image.new("RGB", rgba.size, "white")
                image.paste(rgba, mask=rgba.getchannel("A"))
            out = io.BytesIO()
            image.convert("RGB").save(out, "JPEG", quality=85)
    except Exception as error:  # noqa: BLE001 - any failure leaves a placeholder; the message may hold the URL
        log.warning("Image could not be read (%s)", type(error).__name__)
        return None
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()
