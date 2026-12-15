"""The plugin against ETM's own models on SQLite, with the model and Telegram faked at their edges."""

import base64
import datetime
import http.client
import http.server
import io
import itertools
import json
import logging
import pickle
import socket
import threading
from types import SimpleNamespace

import httpx
import pytest
from efb_telegram_master.db import MsgLog, SlaveChatInfo, TopicAssoc, database
from ehforwarderbot.message import LinkAttribute
from peewee import SqliteDatabase
from PIL import Image

import efb_chat_digest
from efb_chat_digest import ChatDigestMiddleware, Digest
from efb_chat_digest.history import read_history
from efb_chat_digest.model import PART_TOKENS
from efb_chat_digest.rows import load_image, read_day
from efb_chat_digest.web import serve

CHAT = "-1001234567890"
DAY = datetime.date(2026, 12, 14)  # Beijing; starts 2026-12-13 16:00 UTC
HIKING = "qq.cqhttp 1001"  # Topic 5 through topicassoc only
GAMES = "qq.cqhttp 1002"  # rows carry thread id 7
ALICE = "qq.cqhttp 2001"  # a private chat bound to Topic 9
ANSWER = "本日群聊总结如下：\n1. 周末去爬山 [引用1](m1) [编造](m999)"
OVERVIEW = "本日群聊总结如下：\n1. [爬山群](t1) 周末爬山\n2. [桌游群](t2) 约桌游"


class Crash(BaseException):
    """Stands for the process dying."""


class FakeBot:
    def __init__(self, image_path, crash_at=None):
        self.image_path, self.crash_at, self.sent = image_path, crash_at, []

    def get_file(self, file_id, sender_bot_id=None):
        return SimpleNamespace(file_path=str(self.image_path))

    def send_message(self, chat_id, text, parse_mode=None, message_thread_id=None):
        if self.crash_at == len(self.sent):
            raise Crash
        self.sent.append((chat_id, message_thread_id, text))
        return SimpleNamespace(message_id=900 + len(self.sent))


class FakeModel:
    def __init__(self, input_tokens=1000, answer=ANSWER):
        self.requests, self.input_tokens, self.answer = [], input_tokens, answer

    def __call__(self, request):
        self.requests.append(json.loads(request.content))
        answer = OVERVIEW if "全群概览" in self.requests[-1]["instructions"] else self.answer
        return httpx.Response(
            200,
            json={
                "output": [{"type": "message", "content": [{"type": "output_text", "text": answer}]}],
                "usage": {
                    "input_tokens": self.input_tokens,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens": 100,
                },
            },
        )


@pytest.fixture
def etm(tmp_path):
    global message_ids
    message_ids = itertools.count(100)
    database.initialize(SqliteDatabase(str(tmp_path / "tgdata.db")))
    database.create_tables([MsgLog, SlaveChatInfo, TopicAssoc])
    for uid, name, kind in (("1001", "爬山群", "Group"), ("1002", "桌游群", "Group"), ("2001", "Alice", "Private")):
        SlaveChatInfo.create(
            slave_channel_id="qq.cqhttp",
            slave_channel_emoji="Q",
            slave_chat_uid=uid,
            slave_chat_name=name,
            slave_chat_type=kind,
        )
    SlaveChatInfo.create(
        slave_channel_id="qq.cqhttp",
        slave_channel_emoji="Q",
        slave_chat_uid="42",
        slave_chat_group_id="1001",
        slave_chat_name="Bob",
        slave_chat_type="ChatMember",
    )
    TopicAssoc.create(topic_chat_id=CHAT, message_thread_id="5", slave_uid=HIKING)
    TopicAssoc.create(topic_chat_id=CHAT, message_thread_id="9", slave_uid=ALICE)
    yield
    database.close()


@pytest.fixture
def image(tmp_path):
    path = tmp_path / "sticker.png"
    Image.new("RGBA", (1000, 800), (255, 0, 0, 128)).save(path)
    return path


message_ids = itertools.count(100)


def add(origin, minute, text="", thread=None, media_type="Text", photo=None, misc=None, chat=CHAT, outgoing=False):
    MsgLog.create(
        master_msg_id=f"{chat}.{next(message_ids)}",
        slave_message_id="s",
        text=text,
        slave_origin_uid=origin,
        slave_member_uid=f"{origin.split()[0]} {'__self__' if outgoing else 42} {origin.split()[1]}",
        media_type=media_type,
        mime="image/jpeg" if photo else None,
        file_id=photo and f"id-{photo}",
        file_unique_id=photo,
        msg_type="Image" if photo else "Text",
        pickle=misc and pickle.dumps(misc),
        sent_to=origin.split()[0] if outgoing else "blueset.telegram",
        master_message_thread_id=thread,
        time=datetime.datetime(2026, 12, 13, 16) + datetime.timedelta(minutes=minute),
    )


def aggregate(children):
    """A live aggregate as ETM stores it: each child's "Name: HH:MM\\nbody" at UTF-16 offsets."""
    texts = [f"{name}: {clock}\n{body}" for _, name, clock, body, _ in children]
    ranges, offset = [], 0
    for (source_id, *_), text in zip(children, texts):
        end = offset + len(text.encode("utf-16-le")) // 2
        ranges.append({"origin_uid": HIKING, "source_id": source_id, "start": offset, "end": end})
        offset = end + 2
    return {
        "aggregate": {
            "format_version": 1,
            "revision": 1,
            "confirmed_text": "\n\n".join(texts),
            "confirmed_ranges": ranges,
            "children": [
                {"origin_uid": HIKING, "source_id": source_id, "author_name": name, "status": status}
                for source_id, name, _, _, status in children
            ],
        }
    }


def busy_day():
    """Topic 5 (no thread ids on the rows) and Topic 7 with 12 rows each, plus a private chat."""
    add(
        HIKING,
        1,
        misc=aggregate(
            [
                ("a1", "Bob", "00:01", "周六🏔️去爬山", "active"),
                ("a2", "Carol", "00:02", "我的手机号是 123", "removed"),
                ("a3", "Dan", "00:03", "我带水", "active"),
            ]
        ),
    )
    add(HIKING, 2, media_type="Photo", photo="same-photo")
    add(HIKING, 3, media_type="Photo", photo="same-photo")
    add(HIKING, 4, "看这个", misc={"attributes": LinkAttribute(title="路线图", url="https://example.com/r")})
    for minute in range(5, 13):
        add(HIKING, minute, f"消息 {minute}")
        add(GAMES, minute, f"桌游 {minute}", thread="7")
    for minute in range(13, 17):
        add(GAMES, minute, f"桌游 {minute}", thread="7")
    for minute in range(1, 13):
        add(ALICE, minute, "私聊内容")


def make_digest(tmp_path, bot, model, **config):
    (tmp_path / "data").mkdir(exist_ok=True)
    return Digest(
        {"api_key": "test", "chats": [int(CHAT)], **config},
        tmp_path / "data",
        bot_manager=bot,
        transport=httpx.MockTransport(model),
    )


def request_text(request):
    return "\n".join(part["text"] for part in request["input"][0]["content"] if part["type"] == "input_text")


def test_rows_are_read_per_topic_with_removed_children_and_repeated_photos_handled(etm):
    busy_day()
    topics = {topic.thread: topic for topic in read_day(CHAT, DAY)}

    assert set(topics) == {"5", "7"}  # the private chat's Topic is not read
    hiking = topics["5"]
    assert hiking.name == "爬山群"
    first, photo, repeat, card = hiking.rows[:4]
    assert first.text == "Bob: 00:01\n周六🏔️去爬山\n\nDan: 00:03\n我带水"
    assert first.link == "https://t.me/c/1234567890/5/100"
    assert photo.image == ("id-same-photo", None)
    assert repeat.image is None and repeat.text.endswith("[同 m2 的图片]")
    assert card.text == "Bob: 00:04\n看这个\n[路线图] https://example.com/r"


def test_a_message_sent_from_telegram_is_in_the_same_topic_day(etm):
    add(HIKING, 1, "周六去爬山吗")
    add(HIKING, 2, "我去，几点集合？", outgoing=True)  # the row ETM writes for a Telegram user's message
    add(HIKING, 3, media_type="Photo", photo="mine", outgoing=True)
    [topic] = read_day(CHAT, DAY)

    assert [row.text for row in topic.rows[:2]] == [
        "Bob: 00:01\n周六去爬山吗",
        "Telegram 用户: 00:02\n我去，几点集合？",
    ]
    assert topic.rows[2].image == ("id-mine", None)


def test_day_posts_each_topic_and_an_overview_with_only_known_links(etm, tmp_path, image):
    busy_day()
    bot, model = FakeBot(image), FakeModel()
    make_digest(tmp_path, bot, model).run_day(DAY)

    assert [(chat, thread) for chat, thread, _ in bot.sent] == [(int(CHAT), 5), (int(CHAT), 7), (int(CHAT), None)]
    hiking_request = model.requests[0]
    assert "手机号" not in request_text(hiking_request)
    images = [part for part in hiking_request["input"][0]["content"] if part["type"] == "input_image"]
    assert len(images) == 1 and images[0]["detail"] == "low"
    sent_image = base64.b64decode(images[0]["image_url"].split(",", 1)[1])
    assert max(Image.open(io.BytesIO(sent_image)).size) <= 512

    hiking_post = bot.sent[0][2]
    assert hiking_post.startswith("下面由 gpt-6-luna 概括群聊信息\n<blockquote expandable>本日群聊总结如下：")
    assert '<a href="https://t.me/c/1234567890/5/100">[引用1]</a> [编造]</blockquote>' in hiking_post
    assert "m999" not in hiking_post
    overview_post = bot.sent[2][2]  # links to the two Topic summaries just posted
    assert '<a href="https://t.me/c/1234567890/5/901">[爬山群]</a>' in overview_post
    assert '<a href="https://t.me/c/1234567890/7/902">[桌游群]</a>' in overview_post
    assert "t1 《爬山群》" in request_text(model.requests[2]) and "t2 《桌游群》" in request_text(model.requests[2])


def test_image_download_logs_no_bot_token(tmp_path, image, caplog):
    class Photo(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(image.read_bytes())

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Photo)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/file/bot123456:SECRET-TOKEN/photos/1.png"
    bot = SimpleNamespace(get_file=lambda file_id, sender_bot_id=None: SimpleNamespace(file_path=url))
    caplog.set_level(logging.INFO)
    try:
        assert load_image(bot, "id", None).startswith("data:image/jpeg;base64,")
        server.shutdown()
        assert load_image(bot, "id", None) is None  # a failed download logs its type only
    finally:
        server.server_close()

    assert "SECRET-TOKEN" not in caplog.text


def test_restart_mid_day_does_not_post_again(etm, tmp_path, image):
    busy_day()
    crashing = FakeBot(image, crash_at=1)
    with pytest.raises(Crash):
        make_digest(tmp_path, crashing, FakeModel()).run_day(DAY)

    bot, model = FakeBot(image), FakeModel()
    make_digest(tmp_path, bot, model).run_day(DAY)
    make_digest(tmp_path, bot, model).run_day(DAY)

    assert [thread for _, thread, _ in crashing.sent + bot.sent] == [5, 7, None]
    assert len(model.requests) == 2  # Topic 7 again (its post never happened) and the overview


def test_long_topic_day_is_cut_into_parts_of_at_most_49k_tokens(etm, tmp_path, image):
    for minute in range(60):
        add(GAMES, minute, "长" * 2000, thread="7")
    model = FakeModel()
    make_digest(tmp_path, FakeBot(image), model).run_day(DAY)

    notes, final = model.requests[:-1], model.requests[-1]
    assert len(notes) == 3
    sizes = [len(request_text(note)) for note in notes]  # one character counts as one token
    assert max(sizes) <= PART_TOKENS and sizes[0] > PART_TOKENS - 2100  # cut at the limit, not before
    assert [note["max_output_tokens"] for note in notes] == [400, 400, 400]
    assert "第 3 部分笔记" in request_text(final) and final["max_output_tokens"] == 1000


def test_message_keys_written_as_plain_text_after_several_parts_still_become_links(etm, tmp_path, image):
    for minute in range(60):
        add(GAMES, minute, "长" * 2000, thread="7")
    answer = "本日群聊总结如下：\n1. 聊桌游（m1-m3、m999）见m2，[引用1](m1)；Team1 与 m10x 不是编号"
    bot, model = FakeBot(image), FakeModel(answer=answer)
    make_digest(tmp_path, bot, model).run_day(DAY)

    assert len(model.requests) == 4  # three parts and the final step
    post = bot.sent[0][2]
    link = "https://t.me/c/1234567890/7/"
    assert post.count(f'<a href="{link}') == 4
    assert f'<a href="{link}100">m1</a>-<a href="{link}102">m3</a>、m999）见<a href="{link}101">m2</a>' in post
    assert f'<a href="{link}100">[引用1]</a>；Team1 与 m10x 不是编号' in post


def test_reasoning_is_sent_by_default_and_left_out_when_null(etm, tmp_path, image):
    busy_day()
    default, gateway = FakeModel(), FakeModel()
    (tmp_path / "gateway").mkdir()
    make_digest(tmp_path, FakeBot(image), default).run_day(DAY)
    make_digest(tmp_path / "gateway", FakeBot(image), gateway, reasoning_effort=None).run_day(DAY)

    assert {request["reasoning"]["effort"] for request in default.requests} == {"none"}
    assert gateway.requests and all("reasoning" not in request for request in gateway.requests)


def test_budget_stops_calls_before_they_could_pass_the_limit(etm, tmp_path, image):
    busy_day()
    bot, model = FakeBot(image), FakeModel(input_tokens=5000)  # each call costs 0.00055 USD
    make_digest(tmp_path, bot, model, monthly_budget_usd=0.001).run_day(DAY)

    assert len(model.requests) == 1 and len(bot.sent) == 1
    month = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m")
    saved = json.loads((tmp_path / "data" / "state.json").read_text())
    assert saved["stopped"] == month and saved["spend"][month] == pytest.approx(0.00055)


def test_a_chat_that_fails_to_read_does_not_stop_the_next_chat(etm, tmp_path, image):
    busy_day()
    broken = "-1009999999999"
    add(HIKING, 1, misc={"aggregate": {"format_version": 2}}, chat=broken)  # ETM refuses to read it
    bot = FakeBot(image)
    make_digest(tmp_path, bot, FakeModel(), chats=[int(broken), int(CHAT)]).run_day(DAY)

    assert [thread for _, thread, _ in bot.sent] == [5, 7, None]


def no_usage(request):
    return httpx.Response(
        200, json={"output": [{"type": "message", "content": [{"type": "output_text", "text": "x"}]}]}
    )


def read_timeout(request):
    raise httpx.ReadTimeout("no answer", request=request)


@pytest.mark.parametrize("gateway", [no_usage, read_timeout])
def test_calls_without_usage_still_count_toward_the_limit(etm, tmp_path, image, monkeypatch, gateway):
    monkeypatch.setattr("efb_chat_digest.model.time.sleep", lambda seconds: None)
    busy_day()
    requests = []
    make_digest(
        tmp_path, FakeBot(image), lambda request: requests.append(request) or gateway(request), monthly_budget_usd=0.001
    ).run_day(DAY)

    assert len(requests) == 1  # each call's worst case is above half the limit
    saved = json.loads((tmp_path / "data" / "state.json").read_text())
    assert saved["stopped"] in saved["spend"] and saved["spend"][saved["stopped"]] > 0.0005


def test_history_keeps_each_posted_message_and_each_dry_run_one(etm, tmp_path, image):
    busy_day()
    make_digest(tmp_path, FakeBot(image), FakeModel()).run_day(DAY)
    (tmp_path / "dry").mkdir()
    make_digest(tmp_path / "dry", FakeBot(image), FakeModel(), dry_run=True).run_day(DAY)

    posted = read_history(tmp_path / "data")
    assert [(r["thread"], r["name"], r["overview"], r["posted_id"], r["dry_run"]) for r in posted] == [
        ("5", "爬山群", False, 901, False),
        ("7", "桌游群", False, 902, False),
        (None, None, True, 903, False),
    ]
    assert all(
        r["day"] == "2026-12-14" and r["chat"] == CHAT and "<blockquote expandable>" in r["html"] for r in posted
    )
    dry = read_history(tmp_path / "dry" / "data")
    assert [(r["posted_id"], r["dry_run"]) for r in dry] == [(None, True)] * 3
    assert not (tmp_path / "dry" / "data" / "dry-run").exists()


def test_a_rerun_of_a_day_shows_only_its_latest_messages_and_a_cut_last_line_is_ignored(etm, tmp_path, image):
    busy_day()
    make_digest(tmp_path, FakeBot(image), FakeModel()).run_day(DAY)
    state = tmp_path / "data" / "state.json"
    state.write_text(json.dumps({**json.loads(state.read_text()), "day": None}))  # the documented way to re-run
    make_digest(tmp_path, FakeBot(image), FakeModel(answer="第二次的总结")).run_day(DAY)
    history = tmp_path / "data" / "history.jsonl"
    assert len(history.read_text().splitlines()) == 6
    with history.open("a") as file:
        file.write('{"day": "2026-12-14", "chat": "-100123", "th')  # EFB died in the middle of a write

    first, second, overview = read_history(tmp_path / "data")
    assert "第二次的总结" in first["html"] and "第二次的总结" in second["html"] and overview["overview"]


def fetch(address, path, method="GET", host=None):
    connection = http.client.HTTPConnection(*address)
    connection.request(method, path, headers={"Host": host} if host else {})
    response = connection.getresponse()
    return response.status, response.read().decode()


@pytest.fixture
def pages(etm, tmp_path, image):
    """A real run and a dry run of the same day; one Topic is named like an HTML tag, one answer holds a tag."""
    busy_day()
    SlaveChatInfo.update(slave_chat_name="<script>alert(1)</script>").where(
        SlaveChatInfo.slave_chat_uid == "1002"
    ).execute()
    make_digest(tmp_path, FakeBot(image), FakeModel(answer="1. <script>alert(2)</script> [引用1](m1)")).run_day(DAY)
    state = tmp_path / "data" / "state.json"
    state.write_text(json.dumps({**json.loads(state.read_text()), "day": None}))
    make_digest(tmp_path, FakeBot(image), FakeModel(), dry_run=True).run_day(DAY)
    server = serve(tmp_path / "data", 0, {"monthly_budget_usd": 50, "dry_run": False})
    yield server.server_address
    server.shutdown()
    server.server_close()


def test_page_shows_real_and_dry_run_summaries_escaped_on_loopback_only(pages):
    assert pages[0] == "127.0.0.1"
    status, index = fetch(pages, "/")
    assert status == 200 and "2026-12-14" in index and "6 summaries" in index and "USD spent" in index
    status, day = fetch(pages, "/day/2026-12-14")
    assert status == 200 and day.count("dry run</span>") == 3
    assert "https://t.me/c/1234567890/5/901" in day  # the posted summary links to its Telegram message
    assert "<script>" not in day
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in day  # the Topic name
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in day  # the message text


def test_page_refuses_other_hosts_and_writes_and_can_search(pages):
    assert fetch(pages, "/", host="evil.example")[0] == 403
    assert fetch(pages, "/", host=f"localhost:{pages[1]}")[0] == 200
    assert fetch(pages, "/", method="POST")[0] == 405
    assert fetch(pages, "/day/2026-12-14/extra")[0] == 404
    assert "2 summaries" in fetch(pages, "/?q=alert(2)")[1]  # only the two real Topic summaries have this text
    assert "nothing yet" in fetch(pages, "/?q=no-such-text")[1]


def test_an_idle_plugin_serves_its_history_and_a_taken_port_does_not_stop_it(tmp_path, monkeypatch):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(efb_chat_digest.utils, "get_config_path", lambda _: tmp_path / "no-config.yaml")
    monkeypatch.setattr(efb_chat_digest.utils, "get_data_path", lambda _: tmp_path)
    monkeypatch.setitem(efb_chat_digest.DEFAULTS, "web_port", port)

    ChatDigestMiddleware()  # no api_key: idle, but the page is up
    assert fetch(("127.0.0.1", port), "/")[0] == 200
    ChatDigestMiddleware()  # the port is taken now: logged, not raised
