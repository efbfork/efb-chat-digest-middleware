"""Every message the plugin produced, one JSON line each, kept in ``<data dir>/history.jsonl`` for the web page."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from .shapes import Record

log = logging.getLogger(__name__)
FILE = "history.jsonl"


def add_history(data_dir: Path, record: Record) -> None:
    try:
        with (Path(data_dir) / FILE).open("a", encoding="utf-8") as file:
            file.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:  # a full disk must not make the plugin post the same summary again after a restart
        log.exception("Could not write the summary to %s", FILE)


def read_history(data_dir: Path) -> list[Record]:
    """The latest record of each (day, chat, Topic or overview, dry run); a line that does not parse is skipped."""
    try:
        lines = (Path(data_dir) / FILE).read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []
    latest: dict[tuple[object, ...], Record] = {}
    for line in lines:
        try:
            record = json.loads(line)
            key = (record["day"], record["chat"], record["thread"], record["overview"], record["dry_run"])
        except (ValueError, KeyError, TypeError):
            continue
        latest.pop(key, None)
        latest[key] = record
    return list(latest.values())
