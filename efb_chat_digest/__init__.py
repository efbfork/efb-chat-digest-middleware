"""EFB middleware that posts a daily summary of bridged group chat in each Telegram Topic and in General.

It runs inside the EFB process next to EFB Telegram Master (ETM), reads the messages ETM logged, asks a model
through the Responses API, and posts through ETM's bots. An admin switches it on or off per Topic or per group with
``/digest on|off``.
"""

from __future__ import annotations

import asyncio
import datetime
import html
import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, override

import httpx
from ehforwarderbot import Message, coordinator, utils
from ehforwarderbot.middleware import Middleware
from ehforwarderbot.types import InstanceID, ModuleID
from ruamel.yaml import YAML
from telegram.ext import ApplicationHandlerStop, CommandHandler, filters

from .history import add_history
from .model import Model
from .rows import BEIJING, Row, Topic, load_image, message_link, read_day, read_links, read_pictures
from .shapes import Config, Sent, State, Switch
from .web import serve

if TYPE_CHECKING:  # ETM is the master channel at run time, not a dependency of this package
    import telegram
    from efb_telegram_master import TelegramChannel
    from efb_telegram_master.bot_manager import TelegramBotManager
    from telegram.ext import ContextTypes

__version__ = "0.1.0"

log = logging.getLogger(__name__)

DEFAULTS: Config = {
    "api_key": None,
    "base_url": "https://api.openai.com/v1",
    "model": "gpt-6-luna",
    "reasoning_effort": "medium",
    "run_at": "00:30",
    "price_per_million": {"input": 0.10, "cached_input": 0.01, "output": 0.50},
    "dry_run": False,
    "web_port": 8765,
}
MIN_ROWS = 10
START_DELAY = 60
COMMAND_GROUP = -3  # below ETM's observers (-2, -1) and its forwarding handlers (0): PTB runs one handler per group
USAGE = "用法：/digest on 或 /digest off。在 Topic 里只开关这个 Topic，在 General 里开关整个群。"
MESSAGE_LIMIT = 4096
QUOTE = "<blockquote expandable>"
PIECE_RE = re.compile(r"<a [^>]*>[^<]*</a>|&#?\w+;|.")
LINK_RE = re.compile(r"\[([^\[\]\n]+)\]\(([mt]\d+)\)")
BARE_KEY_RE = re.compile(r"(?<![A-Za-z0-9_])(m\d+)(?![A-Za-z0-9_])")
LINK_OR_KEY_RE = re.compile(LINK_RE.pattern + "|" + BARE_KEY_RE.pattern)


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _linked(text: str, links: dict[str, str | None]) -> str:
    """HTML-escape ``text`` and turn ``[label](key)`` into a link; a key not in ``links`` keeps only its label.

    A bare message key such as ``m12`` that is in ``links`` becomes a link too: after several parts the model
    sometimes writes the keys as plain text."""
    out: list[str] = []
    position = 0
    for match in LINK_OR_KEY_RE.finditer(text):
        out.append(html.escape(text[position : match.start()]))
        if match[3]:
            url = links.get(match[3])
            out.append(f'<a href="{html.escape(url)}">{match[3]}</a>' if url else match[3])
            position = match.end()
            continue
        label, url = html.escape(f"[{match[1]}]"), links.get(match[2])
        out.append(f'<a href="{html.escape(url)}">{label}</a>' if url else label)
        position = match.end()
    out.append(html.escape(text[position:]))
    return "".join(out)


def yesterday() -> datetime.date:
    return datetime.datetime.now(BEIJING).date() - datetime.timedelta(days=1)


def render(model: str, answer: str, links: dict[str, str | None], footer: str = "") -> list[str]:
    """The header line and the answer in expandable quotes, as many messages as it takes, cut between lines.

    Each message's HTML stays under MESSAGE_LIMIT UTF-16 units: ETM sends a longer text as a stub and a file, and
    Telegram's own limit is on the shorter visible text. A line longer than a message is cut between links and
    characters."""
    header = html.escape(f"下面由 {model} 概括群聊信息\n")
    limit = MESSAGE_LIMIT - 1 - utf16_len(header + QUOTE + "</blockquote>")
    bodies: list[list[str]] = [[]]
    for line in answer.strip().splitlines() + ([footer] if footer else []):
        for piece in _cut(_linked(line, links), limit):
            if bodies[-1] and utf16_len("\n".join(bodies[-1] + [piece])) > limit:
                bodies.append([])
            bodies[-1].append(piece)
    messages = [QUOTE + "\n".join(body) + "</blockquote>" for body in bodies]
    return [header + messages[0]] + messages[1:]


def _cut(line: str, limit: int) -> list[str]:
    """``line`` (HTML) in pieces of at most ``limit`` UTF-16 units, never inside a link or an escaped character."""
    pieces, size = [""], 0
    for token in PIECE_RE.findall(line):
        if pieces[-1] and size + utf16_len(token) > limit:
            pieces.append("")
            size = 0
        pieces[-1] += token
        size += utf16_len(token)
    return pieces


class Digest:
    """One day's run: read, summarize, post, and remember what was posted and spent in ``state.json``."""

    def __init__(
        self,
        config: dict[str, Any],
        data_dir: Path,
        bot_manager: TelegramBotManager | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.config = cast(Config, {**DEFAULTS, **config})
        self.data_dir = Path(data_dir)
        self.state_path = self.data_dir / "state.json"
        self.state: State = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        self.state.setdefault("switches", {})  # chat -> {"group": on, "topics": {thread: on where it differs}}
        self.model = Model(self.config, self.state, self.save, transport)
        self._bot_manager = bot_manager
        self.stopped = threading.Event()
        # A command changes only "switches", a run the rest; json.dumps of plain dicts runs in C under the GIL, so
        # a save never sees a change halfway.
        self.lock = threading.RLock()  # one writer of state.json at a time
        self.running = threading.Lock()  # one run at a time: the daily one or one started by "on"

    @property
    def bot_manager(self) -> TelegramBotManager:
        return self._bot_manager or cast("TelegramChannel", coordinator.master).bot_manager

    def save(self) -> None:
        with self.lock:
            temp = self.state_path.with_suffix(".tmp")
            temp.write_text(json.dumps(self.state, ensure_ascii=False))
            os.replace(temp, self.state_path)

    def is_on(self, chat: str, thread: str | None) -> bool:
        """General's own rows (thread None) follow the group switch."""
        switch: Switch = self.state["switches"].get(chat, {"group": False, "topics": {}})
        return switch["topics"].get(thread or "", switch["group"])  # "" is no Topic's id

    def switch(self, chat: str, thread: str | None, on: bool) -> None:
        """In General: the whole group, dropping per-Topic choices. In a Topic: that Topic, kept only where it
        differs from the group."""
        with self.lock:
            switches = self.state["switches"]
            if thread is None:
                switches.pop(chat, None)
                if on:
                    switches[chat] = {"group": True, "topics": {}}
            else:
                entry = switches.setdefault(chat, {"group": False, "topics": {}})
                if on == entry["group"]:
                    entry["topics"].pop(thread, None)
                else:
                    entry["topics"][thread] = on
                if not entry["group"] and not entry["topics"]:
                    del switches[chat]
            self.save()

    def add_command(self) -> None:
        bot_manager = self.bot_manager
        # PTB's CommandHandler also matches an edited message: editing "/digest on" must not run it again.
        only_new = filters.User(user_id=bot_manager.admins) & filters.UpdateType.MESSAGE
        handler = CommandHandler("digest", self.command, filters=only_new)
        bot_manager.dispatcher.add_handler(handler, group=COMMAND_GROUP)

    async def command(self, update: telegram.Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Always stops the update here, even on an error: otherwise ETM forwards the command to the bridged chat."""
        try:
            message = update.effective_message
            assert message is not None  # the handler's filter takes new messages only
            await asyncio.to_thread(self.on_command, message, context.args)
        except Exception:
            log.exception("Chat digest command failed")
        raise ApplicationHandlerStop

    def on_command(self, message: telegram.Message, args: list[str] | None) -> None:
        chat = str(message.chat.id)
        thread = str(message.message_thread_id) if message.is_topic_message else None
        text, run, day = USAGE, False, yesterday()
        if message.chat.type != "private" and args in (["on"], ["off"]):
            on = args == ["on"]
            self.switch(chat, thread, on)
            note, run = self.plan(chat, thread, day) if on else ("。", False)
            text = f"已{'开启' if on else '关闭'}{'这个 Topic ' if thread else '整个群'}的每日总结{note}"
        self.bot_manager.send_message(int(chat), text, message_thread_id=int(thread) if thread else None)
        if run:
            threading.Thread(target=self.run_day, args=(day, chat, thread), name="chat digest now", daemon=True).start()

    def plan(self, chat: str, thread: str | None, day: datetime.date) -> tuple[str, bool]:
        """What the reply says about ``day`` after "on", and whether to summarize it now."""
        if not self.config["api_key"]:
            return "，但插件没有配置 api_key，不会生成总结。", False
        sent = self.state["sent"] if self.state.get("day") == day.isoformat() else {}
        due = [
            topic.thread or "general"
            for topic in read_day(chat, day)
            if len(topic.rows) > MIN_ROWS and self.is_on(chat, topic.thread) and thread in (None, topic.thread)
        ]
        text = f"（每天 {self.config['run_at']} 总结前一天）。"
        if not due:
            where = "这里的群聊消息" if thread else "每个 Topic 的群聊消息都"
            return text + f"{day} {where}不超过 {MIN_ROWS} 条（私聊不总结），所以没有总结。", False
        overview_due = not thread and len(due) > 1 and f"{chat}/overview" not in sent
        if all(f"{chat}/{key}" in sent for key in due) and not overview_due:
            return text + f"{day} 的总结已经发过了。", False
        overview = "，再发全群概览" if overview_due else ""
        return (
            text + f"现在开始总结 {day} 超过 {MIN_ROWS} 条消息的 {len(due)} 个 Topic{overview}（已发过的不再发）。",
            True,
        )

    def loop(self) -> None:
        """Run yesterday at ``run_at`` Beijing time; on start, run it at once if that time has passed."""
        if self.stopped.wait(START_DELAY):
            return
        hour, minute = map(int, self.config["run_at"].split(":"))
        while True:
            now = datetime.datetime.now(BEIJING)
            run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            day = now.date() - datetime.timedelta(days=1)
            if now >= run and not (self.state.get("day") == day.isoformat() and self.state.get("done")):
                try:
                    self.run_day(day)
                except Exception:
                    log.exception("Chat digest for %s failed", day)
            now = datetime.datetime.now(BEIJING)
            following = run if now < run else run + datetime.timedelta(days=1)
            if self.stopped.wait((following - now).total_seconds()):
                return

    def run_day(self, day: datetime.date, chat: str | None = None, thread: str | None = None) -> None:
        """Every switched-on chat, or after "on" only ``chat`` (only Topic ``thread`` if given). Only the full run
        marks the day done, so an "on" before ``run_at`` does not keep the daily run from the other chats."""
        with self.running:
            if chat and (self.state.get("day") or "") > day.isoformat():
                return  # an "on" run that waited past midnight: the next day's progress must stay
            if self.state.get("day") != day.isoformat():
                self.state.update(day=day.isoformat(), done=False, sent={})
            for each in [chat] if chat else list(self.state["switches"]):
                try:
                    self.digest_chat(each, day, thread)
                except Exception:  # one chat's bad row must not silence the others
                    log.exception("Chat digest of chat %s for %s failed", each, day)
            if not chat:
                self.state["done"] = True
            self.save()

    def digest_chat(self, chat: str, day: datetime.date, thread: str | None = None) -> None:
        sent, dry = self.state["sent"], self.config["dry_run"]
        entries: list[Sent] = []
        for topic in read_day(chat, day):
            if len(topic.rows) <= MIN_ROWS or not self.is_on(chat, topic.thread) or thread not in (None, topic.thread):
                continue
            key = f"{chat}/{topic.thread or 'general'}"
            entry = sent.get(key) or self._digest_topic(chat, topic, day)
            if not dry:
                sent[key] = entry
                self.save()
            entries.append(entry)
        done = [entry for entry in entries if entry["ok"]]
        key = f"{chat}/overview"
        group = self.state["switches"].get(chat, {"group": False, "topics": {}})["group"]
        if thread or not group or len(done) < 2 or key in sent:  # the overview belongs to the group switch only
            return
        links = {
            f"t{number}": message_link(f"{chat}.{entry['id']}", entry["thread"]) if entry["id"] else None
            for number, entry in enumerate(done, 1)
        }
        text = "\n\n".join(
            f"t{number} 《{entry['name']}》\n" + LINK_RE.sub(r"[\1]", entry["text"])
            for number, entry in enumerate(done, 1)
        )
        usage: dict[str, float] = {}
        try:
            answer = self.model.overview(text, usage)
        except Exception:
            log.exception("Group overview for %s failed", chat)
            return
        failed = len(entries) - len(done)
        footer = f"（另有 {failed} 个 Topic 未能生成总结）" if failed else ""
        ok, message_id = self._post(chat, None, None, render(self.config["model"], answer, links, footer), day, usage)
        if not dry:
            sent[key] = {"ok": ok, "id": message_id}
            self.save()

    def _digest_topic(self, chat: str, topic: Topic, day: datetime.date) -> Sent:
        usage: dict[str, float] = {}
        try:
            read_pictures(topic.rows, self.bot_manager)
            read_links(topic.rows)
            answer = self.model.summarize(topic.rows, self.load_image, usage)
        except Exception:
            log.exception("Summary of chat %s Topic %s failed", chat, topic.thread)
            return {"ok": False}
        links = {row.key: row.link for row in topic.rows}
        ok, message_id = self._post(
            chat, topic.thread, topic.name, render(self.config["model"], answer, links), day, usage
        )
        return {"ok": ok, "id": message_id, "thread": topic.thread, "name": topic.name, "text": answer}

    def _post(
        self,
        chat: str,
        thread: str | None,
        name: str | None,
        texts: list[str],
        day: datetime.date,
        usage: dict[str, float],
    ) -> tuple[bool, int | None]:
        """Send (or, in a dry run, only record) the messages in order and return the first one's id; ``name`` is the
        Topic's name, None for the overview; ``usage`` is the tally of the model calls. A failed message stops the
        rest; the ones sent stay."""
        ok, message_id = True, None
        for text in [] if self.config["dry_run"] else texts:
            try:
                receipt = self.bot_manager.send_message(
                    int(chat), text, parse_mode="HTML", message_thread_id=int(thread) if thread else None
                )
            except Exception as error:  # noqa: BLE001 - no rights, closed Topic: skip this one
                log.warning("Could not post the summary to chat %s Topic %s: %s", chat, thread, error)
                ok = False
                break
            message_id = message_id or receipt.message_id
        add_history(
            self.data_dir,
            {
                "day": day.isoformat(),
                "chat": chat,
                "thread": thread,
                "name": name,
                "overview": name is None,
                "html": "".join(texts),
                "posted_id": message_id,
                "dry_run": self.config["dry_run"],
                "usage": usage,
                "time": datetime.datetime.now(BEIJING).isoformat(timespec="seconds"),
            },
        )
        return ok, message_id

    def load_image(self, row: Row) -> str | None:
        assert row.image is not None
        return load_image(self.bot_manager, *row.image)


class ChatDigestMiddleware(Middleware):
    """Passes every message through unchanged; only adds the /digest command and starts the daily thread."""

    middleware_id = ModuleID("chat.digest")
    middleware_name = "Chat Digest"
    __version__ = __version__

    def __init__(self, instance_id: InstanceID | None = None) -> None:
        super().__init__(instance_id)
        path = utils.get_config_path(self.middleware_id)
        config = (YAML(typ="safe").load(path) if path.exists() else None) or {}
        data_dir = utils.get_data_path(self.middleware_id)
        web_port = config.get("web_port", DEFAULTS["web_port"])
        if web_port:  # before the checks below, so past summaries stay viewable while the plugin is idle
            try:
                serve(data_dir, web_port, cast(Config, {**DEFAULTS, **config}))
            except (OSError, TypeError, OverflowError) as error:  # a taken port; a text or out-of-range number
                log.warning("Chat digest: web page not started on port %s: %s", web_port, error)
        config["api_key"] = config.get("api_key") or os.environ.get("CHAT_DIGEST_API_KEY")
        self.digest = Digest(config, data_dir)
        self.digest.add_command()  # also without a key, so the command never reaches the bridged chat
        if not config["api_key"]:
            log.error("Chat digest: no api_key in %s and no CHAT_DIGEST_API_KEY; staying idle", path)
            return
        threading.Thread(target=self.digest.loop, name="chat digest", daemon=True).start()

    @override
    def process_message(self, message: Message) -> Message | None:
        return message
