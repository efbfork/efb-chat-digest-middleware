"""The dictionaries more than one module reads: the configuration, ``state.json`` and ``history.jsonl``."""

from __future__ import annotations

from typing import TypedDict


class Price(TypedDict):
    input: float
    cached_input: float
    output: float


class Config(TypedDict):
    """The defaults with the YAML file's values over them; the file's values are not checked."""

    api_key: str | None
    base_url: str
    model: str
    reasoning_effort: str | None
    run_at: str
    price_per_million: Price
    dry_run: bool
    web_port: int


class Switch(TypedDict):
    group: bool
    topics: dict[str, bool]  # thread -> on, where it differs from the group


class _Outcome(TypedDict):
    ok: bool


class Sent(_Outcome, total=False):
    """What became of one summary of the day; a failed one has only ``ok``, the overview no Topic fields."""

    id: int | None
    thread: str | None
    name: str
    text: str


class State(TypedDict, total=False):
    switches: dict[str, Switch]
    day: str
    done: bool
    sent: dict[str, Sent]
    spend: dict[str, float]  # month -> USD


class _Posted(TypedDict):
    day: str
    chat: str
    thread: str | None
    name: str | None
    overview: bool
    html: str
    posted_id: int | None
    dry_run: bool
    time: str


class Record(_Posted, total=False):
    usage: dict[str, float]  # records from before it was kept have none
