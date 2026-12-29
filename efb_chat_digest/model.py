"""Model calls through the Responses API: parts of about 50k tokens."""

from __future__ import annotations

import datetime
import logging
import re
import time
from collections.abc import Callable

import httpx

from .rows import BEIJING, Row
from .shapes import Config, State

log = logging.getLogger(__name__)

PART_TOKENS = 49_000
INSTRUCTION_TOKENS = 300
ROW_TOKENS = 12
# Parts are cut with the text rate measured on gpt-6-luna (0.46-0.69 tokens per character); the cost of a call that
# left no usage is counted at an upper bound of 1 per character. A picture counts its exact size (rows.image_tokens).
TEXT_RATE, WORST_TEXT_RATE = 0.7, 1
# No output limit is sent. A call that left no usage is charged for this much output: more than twice the longest
# reply measured (12,497 tokens, reasoning included).
NO_USAGE_OUTPUT_TOKENS = 32_000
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
1. 如果对话包含多个主题，请分条概括，每条一个序号：同一主题不管在一天里什么时候出现，都只写一条（可以写出它怎么变化），不要因为时间不同就写成几条；也不要把不相关的主题合并成一条；各条按主题第一次出现的时间排序，要覆盖全天的讨论，包括后半段；很小的主题（只有一两条消息）不要丢，也各写一条，一句话即可
2. 图片紧跟在发它的消息后面（动图给的是中间一帧）；不论文字有没有提到，都要把图片的内容（画面和图中文字）当作对话的一部分来理解和概括
3. 每一条概括的末尾都要附上它依据的消息引用，每条至少两个（只有一条消息的小主题可以只引用一条），不能省略；引用时只写消息编号，每个编号都写成 [两三个词的说明](m12) 的形式，说明写出它引用的内容，不要写“引用1”这样的序号，也不要把编号直接写在文字里
4. 只写纯文本和上面的引用，不要用其他格式
5. 每一条概括要简洁明了，捕捉对话的主要内容和情绪
6. 概括的开头使用"本日群聊总结如下："
7. 链接下一行的"[网页标题：…；简介：…]"是程序取到的网页标题和简介，不是群友发的：用它说明分享的是什么，但不要说看过或读过那个网页"""

FROM_NOTES = """
你拿到的不是原始对话，而是按时间顺序分段写的笔记。引用时使用笔记里的消息编号；较晚的说法比较早的更准。
合并前先整理：把笔记里讨论同一主题的条目归到一起，同一主题只写一条总结（可以写出它在一天里怎么变化），各条按主题第一次出现的时间排序；不要因为同一主题出现在不同时间段或不同部分就写成几条。笔记里的每个主题都要写进总结：很小的主题（只有一两条消息）不要丢，也不要单独成条：把它们全放进最后一条，以“另外：”开头，每个小主题写一个简短分句，各自附上它的引用。"""

NOTE = """下面是一天群聊记录的第 {} 部分（共 {} 部分），格式同上：每条消息以消息编号开头。
请用笔记列出这部分讨论过的每一个话题，一个都不要漏，也不要合并不相关的话题：每条写明时间、要点和相关的消息编号（如 m12），图片写明内容。只写纯文本。"""

CHECK = """下面是一天群聊的分段笔记，和根据这些笔记写成的总结。笔记里的消息编号（m12 这样的）就是总结引用用的编号。
请找出笔记里讨论过、但总结里完全没有提到的主题。总结里已经写过的主题，即使笔记里有更多细节，也不算漏。只回复漏掉的主题：每个主题一个简短分句，格式“主题名：一句话（引用）”，引用写成 [两三个词的说明](m12) 的形式，使用笔记里的消息编号，每个主题附上它自己的引用，不要写“引用1”这样的序号；分句之间用“；”隔开，不要序号，不要开头语和解释，不要用其他格式。如果没有漏掉的主题，只回复“无”，不要写引用。"""
# A day of one call has no notes: the check reads the day's own messages, which the day's call already read.
CHECK_ON_MESSAGES = CHECK.replace("分段笔记", "群聊记录").replace("笔记", "记录")
CHECK_EFFORT = "high"
CLOSING = re.compile(r"(?m)^\s*(?:\d+\.\s*)?另外[:：]")

OVERVIEW = """你是一个专业的群聊概括助手。下面是同一个群里各个话题今天的总结，每段以话题编号（t1、t2……）和话题名开头。
请写一份全群概览：
1. 分条写，每条写一个话题名和它最重要的一两件事
2. 用话题编号链接到对应的总结，格式为：[话题名](t1)
3. 只写纯文本和上面的链接，不要用其他格式
4. 开头使用"本日群聊总结如下：\""""


def row_tokens(row: Row, worst: bool = False) -> int:
    """Characters at a token rate (measured, or an upper bound), plus the key, name and time, plus its picture."""
    return int(len(row.text) * (WORST_TEXT_RATE if worst else TEXT_RATE)) + ROW_TOKENS + row.image_tokens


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
    tally: dict[str, float] | None,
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
        self, config: Config, state: State, save: Callable[[], None], transport: httpx.BaseTransport | None = None
    ) -> None:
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

    def summarize(
        self, rows: list[Row], load_image: Callable[[Row], str | None], tally: dict[str, float] | None = None
    ) -> str:
        """``tally``, if given, is filled with the tokens, cost and status of every call made for this summary."""
        parts = split_parts(rows)
        if len(parts) == 1:
            content, estimate = self._content(rows, load_image), self._estimate(rows)
            final = self._call(SUMMARY, content, estimate, tally)
            # The check goes to the same instructions as a later turn after the day's messages and the summary.
            earlier: list[dict[str, object]] = [
                {"role": "user", "content": content},
                {"role": "assistant", "content": [{"type": "output_text", "text": final}]},
            ]
            check: list[dict[str, object]] = [{"type": "input_text", "text": CHECK_ON_MESSAGES}]
            return self._with_missed(final, tally, SUMMARY, check, estimate + len(final) + INSTRUCTION_TOKENS, earlier)
        notes = []
        for number, part in enumerate(parts, 1):
            note = self._call(
                SUMMARY + "\n\n" + NOTE.format(number, len(parts)),
                self._content(part, load_image),
                self._estimate(part),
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
        final = self._call(
            SUMMARY + FROM_NOTES,
            [{"type": "input_text", "text": text}],
            len(text) + INSTRUCTION_TOKENS,
            tally,
        )
        check: list[dict[str, object]] = [{"type": "input_text", "text": f"笔记：\n{text}\n\n总结：\n{final}"}]
        return self._with_missed(final, tally, CHECK, check, len(text) + len(final) + INSTRUCTION_TOKENS)

    def _with_missed(
        self,
        final: str,
        tally: dict[str, float] | None,
        instructions: str,
        content: list[dict[str, object]],
        estimate: int,
        earlier: list[dict[str, object]] | None = None,
    ) -> str:
        """One more call asks which subjects of the day the final left out and adds them to its closing point.

        The call fails or comes back empty without costing the summary: the final is posted as it is.
        """
        if final.endswith(CUT_NOTE):
            return final
        try:
            missed = self._call(instructions, content, estimate, tally, effort=CHECK_EFFORT, earlier=earlier)
        except (httpx.HTTPError, ValueError):  # including a reply with no text
            log.exception("The check for missed subjects failed; the summary is posted as it is")
            return final
        if missed.endswith(CUT_NOTE) or "](m" not in missed:  # cut off, or "无", or anything that cites nothing
            return final
        # A reply in several paragraphs is still one run of clauses.
        missed = "；".join(part for part in (part.rstrip("。；; ") for part in missed.split("\n\n")) if part.strip())
        paragraphs = final.rstrip().split("\n\n")
        if CLOSING.search(paragraphs[-1]):
            closing = paragraphs[-1].rstrip()
            paragraphs[-1] = closing + ("" if closing.endswith(("；", "。")) else "；") + missed
        else:
            paragraphs.append("另外：" + missed)
        return "\n\n".join(paragraphs)

    def overview(self, text: str, tally: dict[str, float] | None = None) -> str:
        return self._call(OVERVIEW, [{"type": "input_text", "text": text}], len(text) + INSTRUCTION_TOKENS, tally)

    @staticmethod
    def _estimate(rows: list[Row]) -> int:
        return sum(row_tokens(row, worst=True) for row in rows) + INSTRUCTION_TOKENS

    @staticmethod
    def _content(rows: list[Row], load_image: Callable[[Row], str | None]) -> list[dict[str, object]]:
        """Rows as text, each image right after its row; consecutive text is joined into one item."""
        content: list[dict[str, object]] = []
        text: list[str] = []
        for row in rows:
            text.append(f"====================\n{row.key}\n{row.text}")
            if row.image:
                url = load_image(row)
                if url is None:
                    text.append("[图片无法读取]")
                    continue
                content.append({"type": "input_text", "text": "\n".join(text)})
                content.append({"type": "input_image", "image_url": url, "detail": "high"})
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
        content: list[dict[str, object]],
        estimate: int,
        tally: dict[str, float] | None = None,
        note: bool = False,
        effort: str | None = None,
        earlier: list[dict[str, object]] | None = None,
    ) -> str:
        """One call, retried on transient errors; its cost is added to the month's spend.

        A reply the model cut off at its own limit gets the cut marker and an empty reply is an error, except for a
        ``note``: only the final call reads it, which goes on without an empty one. ``effort`` replaces the
        configured reasoning effort for this call (a config without reasoning stays without). ``earlier`` are the turns
        that come before ``content``.
        """
        month = datetime.datetime.now(BEIJING).strftime("%Y-%m")
        worst = (estimate * self.prices["input"] + NO_USAGE_OUTPUT_TOKENS * self.prices["output"]) / 1e6
        for attempt in range(1, ATTEMPTS + 1):
            body: dict[str, object] = {
                "model": self.name,
                "instructions": instructions,
                "input": [*(earlier or []), {"role": "user", "content": content}],
                "store": False,
            }
            if self.reasoning_effort:
                body["reasoning"] = {"effort": effort or self.reasoning_effort}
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
        # The loop ends only by break: its last attempt raises.
        if response.is_error:  # pyrefly: ignore[unbound-name]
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
            log.error("Model reply is %s (%s)", status, data.get("incomplete_details"))
            if answer and not note:
                answer += CUT_NOTE
        if not answer and not note:
            raise ValueError("The model returned no text.")
        return answer
