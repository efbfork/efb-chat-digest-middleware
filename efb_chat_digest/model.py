"""Model calls through the Responses API: parts of about 50k tokens."""

from __future__ import annotations

import datetime
import logging
import time
from collections.abc import Callable

import httpx

from .rows import BEIJING, Row

log = logging.getLogger(__name__)

PART_TOKENS = 49_000
INSTRUCTION_TOKENS = 300
ROW_TOKENS = 12
# Parts are cut with rates measured on gpt-6-luna (0.46-0.69 tokens per character, 216 per image at most); the
# cost of a call that left no usage is counted at an upper bound (1 per character, 308 per image: a full 512x512 image).
TEXT_RATE, IMAGE_TOKENS = 0.7, 216
WORST_TEXT_RATE, WORST_IMAGE_TOKENS = 1, 308
# Output caps are totals: reasoning tokens count inside them. A summary gets room by its rows and tokens, a note
# by its tokens.
SUMMARY_BASE, SUMMARY_PER_ROW, SUMMARY_PER_TOKEN, OUT_MAX = 3300, 4, 0.05, 16000
NOTE_BASE, NOTE_PER_TOKEN, OVERVIEW_BASE, OVERVIEW_PER_TOPIC = 600, 0.22, 400, 300
CUT_NOTE = "\n（以上内容因模型输出达到上限而被截断）"
ATTEMPTS, RETRY_PAUSE = 3, 20

SUMMARY = """你是一个专业的群聊概括助手。你的任务是用符合群聊风格的语气概括对话内容。
对话将按以下格式提供，每条消息以消息编号开头：
====================
m1
用户名: 时间
发言内容
====================

请遵循以下指南：
1. 如果对话包含多个主题，请分条概括，每条一个序号；不要把不相关的主题合并成一条，要按时间顺序覆盖全天的讨论，包括后半段
2. 如果对话中提到图片，请在概括中包含相关内容描述
3. 每一条概括的末尾都要附上它依据的消息引用，每条至少两个，不能省略；引用时只写消息编号，格式为：[引用1](m12)、[关键字1](m15)等
4. 只写纯文本和上面的引用，不要用其他格式
5. 每一条概括要简洁明了，捕捉对话的主要内容和情绪
6. 概括的开头使用"本日群聊总结如下：\""""

FROM_NOTES = """
你拿到的不是原始对话，而是按时间顺序分段写的笔记。引用时使用笔记里的消息编号，每个编号都写成 [引用1](m12) 的形式，不要把编号直接写在文字里；较晚的说法比较早的更准。笔记里的每个话题都要写进总结。"""

NOTE = """下面是一天群聊记录的第 {} 部分（共 {} 部分），格式同上：每条消息以消息编号开头。
请用笔记列出这部分讨论过的每一个话题，一个都不要漏，也不要合并不相关的话题：每条写明时间、要点和相关的消息编号（如 m12），图片写明内容。只写纯文本。"""

OVERVIEW = """你是一个专业的群聊概括助手。下面是同一个群里各个话题今天的总结，每段以话题编号（t1、t2……）和话题名开头。
请写一份全群概览：
1. 分条写，每条写一个话题名和它最重要的一两件事
2. 用话题编号链接到对应的总结，格式为：[话题名](t1)
3. 只写纯文本和上面的链接，不要用其他格式
4. 开头使用"本日群聊总结如下：\""""


def row_tokens(row: Row, worst: bool = False) -> int:
    """Characters at a token rate, plus the key, name and time, plus one image: measured, or an upper bound."""
    rate, image = (WORST_TEXT_RATE, WORST_IMAGE_TOKENS) if worst else (TEXT_RATE, IMAGE_TOKENS)
    return int(len(row.text) * rate) + ROW_TOKENS + (image if row.image else 0)


def summary_cap(rows: list[Row]) -> int:
    tokens = sum(row_tokens(row) for row in rows)
    return min(OUT_MAX, SUMMARY_BASE + SUMMARY_PER_ROW * len(rows) + int(SUMMARY_PER_TOKEN * tokens))


def note_cap(part: list[Row]) -> int:
    return min(OUT_MAX, NOTE_BASE + int(NOTE_PER_TOKEN * sum(row_tokens(row) for row in part)))


def overview_cap(topics: int) -> int:
    return OVERVIEW_BASE + OVERVIEW_PER_TOPIC * topics


def split_parts(rows: list[Row]) -> list[list[Row]]:
    """As few parts as fit a call, the largest as small as it can be: cut at the limit, a last part can be one row."""
    sizes = [row_tokens(row) for row in rows]

    def cut(limit: int) -> list[list[Row]]:
        parts: list[list[Row]] = [[]]
        size = 0
        for row, tokens in zip(rows, sizes):
            if parts[-1] and size + tokens > limit:
                parts.append([])
                size = 0
            parts[-1].append(row)
            size += tokens
        return parts

    fewest = len(cut(PART_TOKENS - INSTRUCTION_TOKENS))
    low, high = 1, PART_TOKENS - INSTRUCTION_TOKENS  # the smallest limit that needs no more parts
    while fewest > 1 and low < high:
        middle = (low + high) // 2
        low, high = (middle + 1, high) if len(cut(middle)) > fewest else (low, middle)
    return cut(high)


def count(
    tally: dict | None,
    input: int = 0,
    cached: int = 0,
    output: int = 0,
    reasoning: int = 0,
    cost: float = 0.0,
    incomplete: bool = False,
) -> None:
    """Add one call to a summary's tally; a call that was charged but left no usage counts with no tokens."""
    if tally is not None:
        values = (1, input, cached, output, reasoning, cost, incomplete)
        for key, value in zip(("calls", "input", "cached", "output", "reasoning", "cost", "incomplete"), values):
            tally[key] = tally.get(key, 0) + value


class Model:
    def __init__(
        self, config: dict, state: dict, save: Callable[[], None], transport: httpx.BaseTransport | None = None
    ):
        self.name = config["model"]
        self.prices = config["price_per_million"]
        self.reasoning_effort = config.get("reasoning_effort")
        self.state, self.save = state, save
        self.client = httpx.Client(
            base_url=config["base_url"],
            timeout=180,
            transport=transport,
            headers={"Authorization": f"Bearer {config['api_key']}"},
        )

    def summarize(self, rows: list[Row], load_image: Callable[[Row], str | None], tally: dict | None = None) -> str:
        """``tally``, if given, is filled with the tokens, cost and status of every call made for this summary."""
        parts = split_parts(rows)
        if len(parts) == 1:
            return self._call(SUMMARY, self._content(rows, load_image), self._estimate(rows), summary_cap(rows), tally)
        notes = []
        for number, part in enumerate(parts, 1):
            note = self._call(
                SUMMARY + "\n\n" + NOTE.format(number, len(parts)),
                self._content(part, load_image),
                self._estimate(part),
                note_cap(part),
                tally,
                note=True,
            )
            if note:
                notes.append(f"第 {number} 部分笔记：\n{note}")
            else:
                log.error("Note %s of %s came back empty; the summary is written without that part", number, len(parts))
        if not notes:
            raise ValueError("The model returned no text.")
        text = "\n\n".join(notes)
        return self._call(
            SUMMARY + FROM_NOTES,
            [{"type": "input_text", "text": text}],
            len(text) + INSTRUCTION_TOKENS,
            summary_cap(rows),
            tally,
        )

    def overview(self, text: str, topics: int, tally: dict | None = None) -> str:
        """``topics`` is how many Topic summaries ``text`` holds; the output cap grows with it."""
        return self._call(
            OVERVIEW,
            [{"type": "input_text", "text": text}],
            len(text) + INSTRUCTION_TOKENS,
            overview_cap(topics),
            tally,
        )

    @staticmethod
    def _estimate(rows: list[Row]) -> int:
        return sum(row_tokens(row, worst=True) for row in rows) + INSTRUCTION_TOKENS

    @staticmethod
    def _content(rows: list[Row], load_image: Callable[[Row], str | None]) -> list[dict]:
        """Rows as text, each image right after its row; consecutive text is joined into one item."""
        content: list[dict] = []
        text: list[str] = []
        for row in rows:
            text.append(f"====================\n{row.key}\n{row.text}")
            if row.image:
                url = load_image(row)
                if url is None:
                    text.append("[图片无法读取]")
                    continue
                content.append({"type": "input_text", "text": "\n".join(text)})
                content.append({"type": "input_image", "image_url": url, "detail": "low"})
                text = []
        if text:
            content.append({"type": "input_text", "text": "\n".join(text)})
        return content

    def _charge(self, month: str, cost: float) -> None:
        spend = self.state.setdefault("spend", {})
        spend[month] = spend.get(month, 0.0) + cost
        self.save()

    def _call(
        self,
        instructions: str,
        content: list[dict],
        estimate: int,
        max_out: int,
        tally: dict | None = None,
        note: bool = False,
    ) -> str:
        """One call, retried on transient errors; its cost is added to the month's spend.

        A reply cut at the cap gets the cut marker and an empty reply is an error, except for a ``note``: only the final
        call reads it, which goes on without an empty one.
        """
        month = datetime.datetime.now(BEIJING).strftime("%Y-%m")
        worst = (estimate * self.prices["input"] + max_out * self.prices["output"]) / 1e6
        for attempt in range(1, ATTEMPTS + 1):
            body = {
                "model": self.name,
                "instructions": instructions,
                "input": [{"role": "user", "content": content}],
                "max_output_tokens": max_out,
                "store": False,
            }
            if self.reasoning_effort:
                body["reasoning"] = {"effort": self.reasoning_effort}
            try:
                response = self.client.post("responses", json=body)
                if response.status_code != 429 and response.status_code < 500:
                    break
                error: Exception = httpx.HTTPStatusError(
                    f"HTTP {response.status_code}", request=response.request, response=response
                )
            except (httpx.ConnectError, httpx.ConnectTimeout) as transport_error:
                error = transport_error
            except httpx.TransportError as transport_error:  # sent: the server may have run and billed it
                error = transport_error
                self._charge(month, worst)
                count(tally, cost=worst, incomplete=True)
            if attempt == ATTEMPTS:
                raise error
            log.warning("Model call failed (%s), retrying", error)
            time.sleep(RETRY_PAUSE * attempt)
        if response.is_error:
            raise httpx.HTTPStatusError(
                f"HTTP {response.status_code}: {response.text[:300]}", request=response.request, response=response
            )
        try:
            data = response.json()
            usage = data["usage"]
            cached = (usage.get("input_tokens_details") or {}).get("cached_tokens", 0)
            cost = (
                (usage["input_tokens"] - cached) * self.prices["input"]
                + cached * self.prices["cached_input"]
                + usage["output_tokens"] * self.prices["output"]
            ) / 1e6
        except (ValueError, LookupError, TypeError, AttributeError) as error:
            self._charge(month, worst)
            count(tally, cost=worst, incomplete=True)
            raise ValueError("The model's answer has no usage; counted at its highest cost") from error
        self._charge(month, cost)
        log.info("Model call: %s tokens in, %s out, %.5f USD", usage["input_tokens"], usage["output_tokens"], cost)
        answer = "".join(
            part.get("text", "")
            for item in data.get("output", [])
            if item.get("type") == "message"
            for part in item.get("content", [])
            if part.get("type") == "output_text"
        ).strip()
        status = data.get("status", "completed")
        reasoning = (usage.get("output_tokens_details") or {}).get("reasoning_tokens", 0)
        count(tally, usage["input_tokens"], cached, usage["output_tokens"], reasoning, cost, status != "completed")
        if status != "completed":  # for example max_output_tokens: the reply was cut off
            log.error("Model reply is %s (%s), cap %s tokens", status, data.get("incomplete_details"), max_out)
            if answer and not note:
                answer += CUT_NOTE
        if not answer and not note:
            raise ValueError("The model returned no text.")
        return answer
