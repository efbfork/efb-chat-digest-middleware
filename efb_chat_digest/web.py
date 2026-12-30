"""A read-only page on 127.0.0.1 that lists the summaries the plugin produced (``history.jsonl``) and its state."""

from __future__ import annotations

import datetime
import html
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast, override
from urllib.parse import parse_qs, quote, urlsplit

from .history import read_history
from .rows import BEIJING, message_link
from .shapes import Config, Record, State

log = logging.getLogger(__name__)

HOSTS = ("127.0.0.1", "localhost")
STYLE = (
    "body{font:15px/1.5 sans-serif;max-width:50em;margin:1em auto;padding:0 1em}"
    ".msg{white-space:pre-wrap;border:1px solid #ccc;padding:.5em;margin:.5em 0}"
    ".badge{background:#fc6;padding:0 .4em;border-radius:3px;font-size:.85em}"
)
e = html.escape


class Server(ThreadingHTTPServer):
    data_dir: Path
    config: Config


def serve(data_dir: Path, port: int, config: Config) -> ThreadingHTTPServer:
    """Start the page in a daemon thread; ``port`` 0 picks a free one. Raises OSError if the port is taken."""

    server = Server(("127.0.0.1", port), Page)  # the host is deliberately not configurable
    server.data_dir, server.config = Path(data_dir), config
    threading.Thread(target=server.serve_forever, name="chat digest web", daemon=True).start()
    return server


class Page(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        host = self.headers.get("Host", "")
        if (host.rsplit(":", 1)[0] if ":" in host else host) not in HOSTS:
            return self.send_error(403)  # a web page open in the browser could point its own name at 127.0.0.1
        server = cast(Server, self.server)  # serve() is the only one that uses this handler
        self.data_dir, self.config = server.data_dir, server.config
        url = urlsplit(self.path)
        query = parse_qs(url.query).get("q", [""])[0].strip()
        records = [r for r in read_history(self.data_dir) if query.lower() in ((r["name"] or "") + r["html"]).lower()]
        parts = url.path.strip("/").split("/")
        if url.path == "/":
            body = self.index(records, query)
        elif len(parts) == 2 and parts[0] == "day":
            body = self.day(parts[1], records, query)
        else:
            return self.send_error(404)
        data = f"<!doctype html><meta charset=utf-8><title>Chat digest</title><style>{STYLE}</style>{body}".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(data)

    def _not_allowed(self) -> None:
        self.send_error(405)

    do_POST = do_PUT = do_PATCH = do_DELETE = _not_allowed

    @override
    def log_message(self, format: str, *args: object) -> None:
        pass

    def status(self) -> str:
        try:
            state: State = json.loads((self.data_dir / "state.json").read_text())
        except (OSError, ValueError):
            return "no state yet"
        month = datetime.datetime.now(BEIJING).strftime("%Y-%m")
        spent = state.get("spend", {}).get(month, 0.0)
        line = f"{spent:.4f} USD spent in {month}"
        line += f"; last day {state.get('day')} ({'done' if state.get('done') else 'not finished'})"
        on = []
        for chat, switch in state.get("switches", {}).items():  # Topics listed are the exceptions to the group switch
            topics = ", ".join(switch["topics"])
            group = "whole group" + (f" except Topic {topics}" if topics else "")
            on.append(f"chat {chat}: {group if switch['group'] else 'Topic ' + topics}")
        line += f"; on: {'; '.join(on) or 'nothing (/digest on switches it on)'}"
        return line + ("; dry run" if self.config["dry_run"] else "")

    @staticmethod
    def usage(usage: dict[str, float] | None) -> str:
        """One line of the model calls behind a summary; records from before it was kept have none."""
        if not usage:
            return ""
        line = (
            f"{usage['calls']} call(s), {usage['input']:,} tokens in ({usage['cached']:,} cached), "
            f"{usage['output']:,} out ({usage['reasoning']:,} reasoning), {usage['cost']:.5f} USD"
        )
        return f"<p><small>{e(line)}{', incomplete' if usage['incomplete'] else ''}</small></p>"

    def index(self, records: list[Record], query: str) -> str:
        days: dict[str, int] = {}
        for record in sorted(records, key=lambda r: r["day"], reverse=True):
            days[record["day"]] = days.get(record["day"], 0) + 1
        rows = "".join(
            f'<li><a href="/day/{e(day)}?q={quote(query)}">{e(day)}</a> {count} summaries</li>'
            for day, count in days.items()
        )
        return (
            f"<h1>Chat digest</h1><p>{e(self.status())}</p>"
            f'<form><input name=q value="{e(query)}"> <button>Search</button></form>'
            f"<ul>{rows or '<li>nothing yet</li>'}</ul>"
        )

    def day(self, day: str, records: list[Record], query: str) -> str:
        chats: dict[str, list[Record]] = {}
        for record in sorted((r for r in records if r["day"] == day), key=lambda r: not r["overview"]):
            chats.setdefault(record["chat"], []).append(record)
        out = [f'<p><a href="/?q={quote(query)}">all days</a></p><h1>{e(day)}</h1>']
        for chat, items in chats.items():
            out.append(f"<h2>Chat {e(chat)}</h2>")
            for r in items:
                badges = ' <span class="badge">dry run</span>' if r["dry_run"] else ""
                if r["posted_id"]:
                    link = message_link(f"{chat}.{r['posted_id']}", r["thread"])
                    badges += f' <a href="{e(link)}">Telegram message</a>' if link else ""
                elif not r["dry_run"]:
                    badges += ' <span class="badge">not posted</span>'
                title = "Overview" if r["overview"] else r["name"]
                assert title is not None  # only the overview's record has no name
                out.append(f'<h3>{e(title)}{badges}</h3>{self.usage(r.get("usage"))}<div class="msg">{r["html"]}</div>')
        return "".join(out) if chats else "".join(out) + "<p>nothing for this day</p>"
