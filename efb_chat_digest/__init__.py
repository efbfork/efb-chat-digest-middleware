"""EFB middleware that posts a daily summary of bridged group chat in each Telegram Topic and in General.

It runs inside the EFB process next to EFB Telegram Master (ETM), reads the messages ETM logged, asks a model
through the Responses API, and posts through ETM's bots. See docs/DESIGN.md for the reasons behind each rule.
"""

from __future__ import annotations

import datetime
import html
import json
import logging
import os
import re
import threading
from pathlib import Path

import httpx
from ehforwarderbot import Message, coordinator, utils
from ehforwarderbot.middleware import Middleware
from ehforwarderbot.types import InstanceID, ModuleID
from ruamel.yaml import YAML

from .history import add_history
from .model import BudgetExceeded, Model
from .rows import BEIJING, Row, Topic, load_image, message_link, read_day
from .web import serve

__version__ = "0.1.0"

log = logging.getLogger(__name__)

DEFAULTS = {
    "api_key": None,
    "base_url": "https://api.openai.com/v1",
    "model": "gpt-6-luna",
    "reasoning_effort": "none",
    "chats": [],
    "run_at": "00:30",
    "monthly_budget_usd": 50,
    "price_per_million": {"input": 0.10, "cached_input": 0.01, "output": 0.50},
    "dry_run": False,
    "web_port": 8765,
}
MIN_ROWS = 10
START_DELAY = 60
MESSAGE_LIMIT = 4096
LINK_RE = re.compile(r"\[([^\[\]\n]+)\]\(([mt]\d+)\)")
BARE_KEY_RE = re.compile(r"(?<![A-Za-z0-9_])(m\d+)(?![A-Za-z0-9_])")
LINK_OR_KEY_RE = re.compile(LINK_RE.pattern + "|" + BARE_KEY_RE.pattern)


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _linked(text: str, links: dict[str, str | None]) -> str:
    """HTML-escape ``text`` and turn ``[label](key)`` into a link; a key not in ``links`` keeps only its label.

    A bare message key such as ``m12`` that is in ``links`` becomes a link too: after several parts the model
    sometimes writes the keys as plain text."""
    out, position = [], 0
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


def render(model: str, answer: str, links: dict[str, str | None], footer: str = "") -> str:
    """The header line and the answer in an expandable quote, cut after the last whole line that fits."""
    header = f"下面由 {model} 概括群聊信息\n"
    lines = answer.strip().splitlines()
    tail = [footer] if footer else []

    def visible(body: list[str]) -> int:
        return utf16_len(header + LINK_RE.sub(r"[\1]", "\n".join(body + tail)))

    if visible(lines) > MESSAGE_LIMIT:
        while lines and visible(lines + ["……"]) > MESSAGE_LIMIT:
            lines.pop()
        lines.append("……")
    body = "\n".join(_linked(line, links) for line in lines + tail)
    return f"{html.escape(header)}<blockquote expandable>{body}</blockquote>"


class Digest:
    """One day's run: read, summarize, post, and remember what was posted and spent in ``state.json``."""

    def __init__(self, config: dict, data_dir: Path, bot_manager=None, transport: httpx.BaseTransport | None = None):
        self.config = {**DEFAULTS, **config}
        self.data_dir = Path(data_dir)
        self.state_path = self.data_dir / "state.json"
        self.state: dict = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        self.model = Model(self.config, self.state, self.save, transport)
        self._bot_manager = bot_manager
        self.stopped = threading.Event()

    @property
    def bot_manager(self):
        return self._bot_manager or coordinator.master.bot_manager

    def save(self) -> None:
        temp = self.state_path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.state, ensure_ascii=False))
        os.replace(temp, self.state_path)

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

    def run_day(self, day: datetime.date) -> None:
        if self.state.get("day") != day.isoformat():
            self.state.update(day=day.isoformat(), done=False, sent={})
        for chat in self.config["chats"]:
            try:
                self.digest_chat(str(chat), day)
            except BudgetExceeded as error:
                log.warning("%s: no more summaries until next month", error)
                break
            except Exception:  # one chat's bad row must not silence the others
                log.exception("Chat digest of chat %s for %s failed", chat, day)
        self.state["done"] = True
        self.save()

    def digest_chat(self, chat: str, day: datetime.date) -> None:
        sent, dry = self.state["sent"], self.config["dry_run"]
        entries = []
        for topic in read_day(chat, day):
            if len(topic.rows) <= MIN_ROWS:
                continue
            key = f"{chat}/{topic.thread or 'general'}"
            entry = sent.get(key) or self._digest_topic(chat, topic, day)
            if not dry:
                sent[key] = entry
                self.save()
            entries.append(entry)
        done = [entry for entry in entries if entry["ok"]]
        key = f"{chat}/overview"
        if len(done) < 2 or key in sent:
            return
        links = {
            f"t{number}": message_link(f"{chat}.{entry['id']}", entry["thread"]) if entry["id"] else None
            for number, entry in enumerate(done, 1)
        }
        text = "\n\n".join(
            f"t{number} 《{entry['name']}》\n" + LINK_RE.sub(r"[\1]", entry["text"])
            for number, entry in enumerate(done, 1)
        )
        try:
            answer = self.model.overview(text)
        except BudgetExceeded:
            raise
        except Exception:
            log.exception("Group overview for %s failed", chat)
            return
        failed = len(entries) - len(done)
        footer = f"（另有 {failed} 个 Topic 未能生成总结）" if failed else ""
        ok, message_id = self._post(chat, None, None, render(self.config["model"], answer, links, footer), day)
        if not dry:
            sent[key] = {"ok": ok, "id": message_id}
            self.save()

    def _digest_topic(self, chat: str, topic: Topic, day: datetime.date) -> dict:
        try:
            answer = self.model.summarize(topic.rows, self.load_image)
        except BudgetExceeded:
            raise
        except Exception:
            log.exception("Summary of chat %s Topic %s failed", chat, topic.thread)
            return {"ok": False}
        links = {row.key: row.link for row in topic.rows}
        ok, message_id = self._post(chat, topic.thread, topic.name, render(self.config["model"], answer, links), day)
        return {"ok": ok, "id": message_id, "thread": topic.thread, "name": topic.name, "text": answer}

    def _post(
        self, chat: str, thread: str | None, name: str | None, text: str, day: datetime.date
    ) -> tuple[bool, int | None]:
        """Send (or, in a dry run, only record) one message; ``name`` is the Topic's name, None for the overview."""
        ok, message_id = True, None
        if not self.config["dry_run"]:
            try:
                receipt = self.bot_manager.send_message(
                    int(chat), text, parse_mode="HTML", message_thread_id=int(thread) if thread else None
                )
                message_id = receipt.message_id
            except Exception as error:  # noqa: BLE001 - no rights, closed Topic: skip this one
                log.warning("Could not post the summary to chat %s Topic %s: %s", chat, thread, error)
                ok = False
        add_history(
            self.data_dir,
            {
                "day": day.isoformat(),
                "chat": chat,
                "thread": thread,
                "name": name,
                "overview": name is None,
                "html": text,
                "posted_id": message_id,
                "dry_run": self.config["dry_run"],
                "time": datetime.datetime.now(BEIJING).isoformat(timespec="seconds"),
            },
        )
        return ok, message_id

    def load_image(self, row: Row) -> str | None:
        assert row.image is not None
        return load_image(self.bot_manager, *row.image)

    def preview(self, chat: str, thread: str | None, day: datetime.date) -> str:
        """Summarize one Topic-day and return the message without posting it (spend is still recorded)."""
        topic = next(topic for topic in read_day(chat, day) if topic.thread == thread)
        answer = self.model.summarize(topic.rows, self.load_image)
        return render(self.config["model"], answer, {row.key: row.link for row in topic.rows})


class ChatDigestMiddleware(Middleware):
    """Passes every message through unchanged; only starts the daily summary thread."""

    middleware_id = ModuleID("chat.digest")
    middleware_name = "Chat Digest"
    __version__ = __version__

    def __init__(self, instance_id: InstanceID | None = None):
        super().__init__(instance_id)
        path = utils.get_config_path(self.middleware_id)
        config = (YAML(typ="safe").load(path) if path.exists() else None) or {}
        data_dir = utils.get_data_path(self.middleware_id)
        web_port = config.get("web_port", DEFAULTS["web_port"])
        if web_port:  # before the checks below, so past summaries stay viewable while the plugin is idle
            try:
                serve(data_dir, web_port, {**DEFAULTS, **config})
            except OSError as error:
                log.warning("Chat digest: web page not started on port %s: %s", web_port, error)
        config["api_key"] = config.get("api_key") or os.environ.get("CHAT_DIGEST_API_KEY")
        if not config["api_key"]:
            log.error("Chat digest: no api_key in %s and no CHAT_DIGEST_API_KEY; staying idle", path)
            return
        if not config.get("chats"):
            log.info("Chat digest: no chats configured; staying idle")
            return
        self.digest = Digest(config, data_dir)
        threading.Thread(target=self.digest.loop, name="chat digest", daemon=True).start()

    def process_message(self, message: Message) -> Message | None:
        return message
