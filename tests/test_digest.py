"""The plugin against ETM's own models on SQLite, with the model and Telegram faked at their edges."""

import asyncio
import base64
import datetime
import http.client
import http.server
import io
import itertools
import json
import logging
import pickle
import re
import socket
import subprocess
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from efb_telegram_master.bot_manager import TelegramBotManager
from efb_telegram_master.db import MsgLog, SlaveChatInfo, TopicAssoc, database
from ehforwarderbot.message import LinkAttribute
from peewee import SqliteDatabase
from PIL import Image, ImageDraw
from telegram import Update
from telegram.ext import Application, MessageHandler, TypeHandler, filters
from telegram.request import HTTPXRequest

import efb_chat_digest
from efb_chat_digest import ChatDigestMiddleware, Digest, _linked, render, rows, utf16_len
from efb_chat_digest.history import add_history, read_history
from efb_chat_digest.model import CUT_NOTE, PART_TOKENS, TEXT_RATE, Model, split_parts
from efb_chat_digest.rows import Row, load_image, read_day, read_links
from efb_chat_digest.web import serve

CHAT = "-1001234567890"
DAY = datetime.date(2026, 12, 14)  # Beijing; starts 2026-12-13 16:00 UTC
HIKING = "qq.cqhttp 1001"  # Topic 5 through topicassoc only
GAMES = "qq.cqhttp 1002"  # rows carry thread id 7
ALICE = "qq.cqhttp 2001"  # a private chat bound to Topic 9
BOB = "qq.cqhttp 42 1001"  # the member every incoming test row comes from
ANSWER = "本日群聊总结如下：\n1. 周末去爬山 [引用1](m1) [编造](m999)"
OVERVIEW = "本日群聊总结如下：\n1. [爬山群](t1) 周末爬山\n2. [桌游群](t2) 约桌游"
ADMIN, STRANGER = 111, 222


class Crash(BaseException):
    """Stands for the process dying."""


class FakeBot:
    def __init__(self, image_path, crash_at=None, fail_at=None, files=None):
        self.image_path, self.crash_at, self.fail_at, self.sent = image_path, crash_at, fail_at, []
        self.files = files or {}  # file id -> path; any other id gets image_path

    def get_file(self, file_id, sender_bot_id=None):
        return SimpleNamespace(file_path=str(self.files.get(file_id, self.image_path)))

    def send_message(self, chat_id, text, parse_mode=None, message_thread_id=None):
        if self.crash_at == len(self.sent):
            raise Crash
        if self.fail_at == len(self.sent):
            self.fail_at = None
            raise RuntimeError("Topic closed")
        self.sent.append((chat_id, message_thread_id, text))
        return SimpleNamespace(message_id=900 + len(self.sent))


def is_check(request):
    """A check call: asked of notes under its own instructions, or of a day's messages as the last turn after them."""
    return (
        "找出笔记里讨论过" in request["instructions"]
        or "找出记录里讨论过" in request["input"][-1]["content"][0]["text"]
    )


class FakeModel:
    def __init__(self, input_tokens=1000, answer=ANSWER, missed="无"):
        self.requests, self.input_tokens, self.answer, self.missed = [], input_tokens, answer, missed

    def __call__(self, request):
        self.requests.append(json.loads(request.content))
        instructions = self.requests[-1]["instructions"]
        checking = is_check(self.requests[-1])
        answer = OVERVIEW if "全群概览" in instructions else self.missed if checking else self.answer
        return httpx.Response(
            200,
            json={
                "output": [{"type": "message", "content": [{"type": "output_text", "text": answer}]}],
                "usage": {
                    "input_tokens": self.input_tokens,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens": 100,
                    "output_tokens_details": {"reasoning_tokens": 40},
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


def add(
    origin, minute, text="", thread=None, media_type="Text", photo=None, misc=None, chat=CHAT, outgoing=False, mime=None
):
    MsgLog.create(
        master_msg_id=f"{chat}.{next(message_ids)}",
        slave_message_id="s",
        text=text,
        slave_origin_uid=origin,
        slave_member_uid=f"{origin.split()[0]} {'__self__' if outgoing else 42} {origin.split()[1]}",
        media_type=media_type,
        mime=mime or ("image/jpeg" if photo else None),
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
                {
                    "origin_uid": HIKING,
                    "source_id": source_id,
                    "author_uid": BOB if name == "Bob" else f"qq.cqhttp {name} 1001",
                    "author_name": name,
                    "status": status,
                }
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


def make_digest(tmp_path, bot, model, chats=(CHAT,), **config):
    """A digest on the data dir in ``tmp_path``; each of ``chats`` is switched on as a whole group."""
    (tmp_path / "data").mkdir(exist_ok=True)
    digest = Digest(
        {"api_key": "test", **config}, tmp_path / "data", bot_manager=bot, transport=httpx.MockTransport(model)
    )
    for chat in chats:
        digest.switch(chat, None, True)
    return digest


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
    assert photo.text == "Bob: 00:02\n"  # named from the aggregate's author, which no slavechatinfo row backs
    assert repeat.image is None and repeat.text.endswith("[同 m2 的图片]")
    assert card.text == "Bob: 00:04\n看这个\n[路线图] https://example.com/r"


def test_a_message_sent_from_telegram_is_in_the_same_topic_day(etm):
    add(HIKING, 1, "周六去爬山吗")
    add(HIKING, 2, "我去，几点集合？", outgoing=True)  # the row ETM writes for a Telegram user's message
    add(HIKING, 3, media_type="Photo", photo="mine", outgoing=True)
    [topic] = read_day(CHAT, DAY)

    assert [row.text for row in topic.rows[:2]] == [
        "42: 00:01\n周六去爬山吗",
        "Telegram 用户: 00:02\n我去，几点集合？",
    ]
    assert topic.rows[2].image == ("id-mine", None)


def test_image_rows_of_unseen_members_use_their_number_and_qq_image_codes_become_a_placeholder(etm):
    add(HIKING, 1, "图 [CQ:image,file=a.jpg,url=https://x.test/a?b=1,subType=0] 好看")
    add(HIKING, 2, media_type="Photo", photo="p")
    [topic] = read_day(CHAT, DAY)

    assert [row.text for row in topic.rows] == ["42: 00:01\n图 [图片] 好看", "42: 00:02\n"]


def test_telegram_sender_name_comes_from_the_row_and_falls_back_without_it(etm):
    add(HIKING, 1, "我去", outgoing=True, misc={"telegram_sender_name": "小明"})
    add(HIKING, 2, "也去", outgoing=True)
    [topic] = read_day(CHAT, DAY)

    assert [row.text for row in topic.rows] == ["小明: 00:01\n我去", "Telegram 用户: 00:02\n也去"]


def test_day_posts_each_topic_and_an_overview_with_only_known_links(etm, tmp_path, image):
    busy_day()
    bot, model = FakeBot(image), FakeModel()
    make_digest(tmp_path, bot, model).run_day(DAY)

    assert [(chat, thread) for chat, thread, _ in bot.sent] == [(int(CHAT), 5), (int(CHAT), 7), (int(CHAT), None)]
    hiking_request = model.requests[0]
    assert "手机号" not in request_text(hiking_request)
    images = [part for part in hiking_request["input"][0]["content"] if part["type"] == "input_image"]
    assert len(images) == 1 and images[0]["detail"] == "high"
    sent_image = base64.b64decode(images[0]["image_url"].split(",", 1)[1])
    assert max(Image.open(io.BytesIO(sent_image)).size) <= 768

    hiking_post = bot.sent[0][2]
    assert hiking_post.startswith("下面由 gpt-6-luna 概括群聊信息\n<blockquote expandable>本日群聊总结如下：")
    assert '<a href="https://t.me/c/1234567890/5/100">[引用1]</a> [编造]</blockquote>' in hiking_post
    assert "m999" not in hiking_post
    overview_post = bot.sent[2][2]  # links to the two Topic summaries just posted
    assert '<a href="https://t.me/c/1234567890/5/901">[爬山群]</a>' in overview_post
    assert '<a href="https://t.me/c/1234567890/7/902">[桌游群]</a>' in overview_post
    assert "t1 《爬山群》" in request_text(model.requests[4]) and "t2 《桌游群》" in request_text(model.requests[4])


def test_a_long_answer_is_cut_between_lines_into_messages_under_the_limit_and_nothing_is_lost():
    links = {f"m{n}": f"https://t.me/c/2581809669/5/{578000 + n}" for n in range(1, 300)}
    point = "大家商量周末去哪，定了九点半在山脚集合，下雨就改去室内攀岩馆"
    usual = "\n".join(f"{n}. {point} [引用{n}](m{n}) [关键字{n}](m{n + 100})" for n in range(1, 20))
    assert len(render("gpt-6-luna", usual, links)) == 1  # 38 links, 2,842 characters: a busy Topic-day

    points = [f'{n}. 有人说 a<b & "c"，' + "讨论" * 50 + f" [引用{n}](m{n})" for n in range(1, 60)]
    too_long = "".join(f"超长 & 一行 [引用{n}](m{n})" for n in range(1, 120))  # longer than one message
    lines = ["本日群聊总结如下："] + points + [too_long]
    messages = render("gpt-6-luna", "\n".join(lines), links, footer="（另有 1 个 Topic 未能生成总结）")

    assert len(messages) > 3 and all(utf16_len(message) < 4096 for message in messages)
    assert messages[0].startswith("下面由 gpt-6-luna 概括群聊信息\n<blockquote expandable>本日群聊总结如下：\n1. ")
    bodies = [message.split("<blockquote expandable>")[1].removesuffix("</blockquote>") for message in messages]
    sent = "\n".join(bodies).split("\n")
    assert sent[:60] == [_linked(line, links) for line in lines[:60]]
    assert "".join(sent[60:-1]) == _linked(too_long, links) and sent[-1] == "（另有 1 个 Topic 未能生成总结）"
    markup = r'<a href="[^"<>]*">[^<>]*</a>|</?blockquote( expandable)?>|&(amp|lt|gt|quot|#x27);'
    assert not any(re.search("[<>&]", re.sub(markup, "", message)) for message in messages)  # no cut tag or escape


def test_a_long_summary_is_posted_in_order_and_known_by_its_first_message(etm, tmp_path, image):
    busy_day()
    answer = "\n".join(f"{n}. " + "讨论" * 300 + " [引用1](m1)" for n in range(1, 8))  # about 4,300 characters
    bot = FakeBot(image)
    digest = make_digest(tmp_path, bot, FakeModel(answer=answer))
    digest.run_day(DAY)

    assert [thread for _, thread, _ in bot.sent] == [5, 5, 7, 7, None]
    assert '<a href="https://t.me/c/1234567890/5/901">[爬山群]</a>' in bot.sent[4][2]
    assert '<a href="https://t.me/c/1234567890/7/903">[桌游群]</a>' in bot.sent[4][2]
    assert digest.state["sent"][f"{CHAT}/5"]["id"] == 901
    records = [json.loads(line) for line in (tmp_path / "data" / "history.jsonl").read_text().splitlines()]
    assert [(r["thread"], r["posted_id"]) for r in records] == [("5", 901), ("7", 903), (None, 905)]
    assert records[0]["html"] == bot.sent[0][2] + bot.sent[1][2]


def test_a_failed_later_message_marks_the_topic_failed_and_keeps_its_first_message(etm, tmp_path, image):
    busy_day()
    answer = "\n".join(f"{n}. " + "讨论" * 300 for n in range(1, 8))
    bot = FakeBot(image, fail_at=1)  # the second message of Topic 5
    digest = make_digest(tmp_path, bot, FakeModel(answer=answer))
    digest.run_day(DAY)

    assert [thread for _, thread, _ in bot.sent] == [5, 7, 7]  # no overview: only one Topic summarized
    assert digest.state["sent"][f"{CHAT}/5"]["ok"] is False and digest.state["sent"][f"{CHAT}/5"]["id"] == 901


def meme(path, box, quality=None):
    """A picture with a dark box on a light background, saved as PNG or, with ``quality``, as JPEG."""
    picture = Image.new("RGB", (900, 600), (230, 230, 210))
    ImageDraw.Draw(picture).rectangle(box, fill=(20, 40, 60))
    picture.save(path, "JPEG", quality=quality) if quality else picture.save(path, "PNG")
    return path


def sent_images(request):
    return [
        Image.open(io.BytesIO(base64.b64decode(part["image_url"].split(",", 1)[1])))
        for part in request["input"][0]["content"]
        if part["type"] == "input_image" and part["detail"] == "high"
    ]


@pytest.mark.parametrize(("kind", "suffix"), [("Animation", "mp4"), ("VideoSticker", "webm")])
def test_an_animation_is_sent_as_its_middle_frame(etm, tmp_path, image, kind, suffix):
    # One second each of red, green, blue, as Telegram stores a GIF (MP4) or a video sticker (WebM). ETM records the
    # MIME type of its GIF copy for both, while the file id still names the video.
    clip = tmp_path / f"clip.{suffix}"
    colors = " ".join(f"-f lavfi -i color={color}:size=64x64:duration=1" for color in ("red", "lime", "blue"))
    concat = ["-filter_complex", "concat=n=3", "-pix_fmt", "yuv420p", "-v", "error", str(clip)]
    subprocess.run(["ffmpeg", *colors.split(), *concat], check=True)
    add(HIKING, 1, media_type=kind, photo="clip", mime="image/gif")
    model = FakeModel()

    make_digest(tmp_path, FakeBot(image, files={"id-clip": clip}), model).preview(CHAT, "5", DAY)

    assert "[动图]" not in request_text(model.requests[0])
    [frame] = sent_images(model.requests[0])
    red, green, blue = frame.convert("RGB").getpixel((32, 32))
    assert green > 200 and red < 50 and blue < 50


def test_a_phone_photo_with_a_second_image_is_sent_as_the_photo(etm, tmp_path, image):
    # Phone cameras store a gain or depth map as a second image in the JPEG (MPO); only the photo is sent.
    photo = tmp_path / "photo.jpg"
    Image.new("RGB", (400, 300), "red").save(photo, "MPO", save_all=True, append_images=[Image.new("RGB", (100, 75))])
    add(HIKING, 1, media_type="Document", photo="photo")
    model = FakeModel()

    make_digest(tmp_path, FakeBot(image, files={"id-photo": photo}), model).preview(CHAT, "5", DAY)

    [sent] = sent_images(model.requests[0])
    assert sent.size == (400, 300) and sent.convert("RGB").getpixel((200, 150))[0] > 200


def test_a_meme_sent_again_as_another_file_is_sent_once_and_distinct_pictures_each_once(etm, tmp_path, image):
    files = {
        "id-meme": meme(tmp_path / "meme.png", (100, 100, 400, 300)),
        "id-recoded": meme(tmp_path / "recoded.jpg", (100, 100, 400, 300), quality=60),  # same look, other bytes
        "id-copy": tmp_path / "meme.png",  # the same bytes under a new file id, like a re-sent animation
        "id-other": meme(tmp_path / "other.png", (500, 300, 800, 500)),
    }
    for minute, photo in enumerate(("meme", "recoded", "copy", "other"), 1):
        add(HIKING, minute, media_type="Photo", photo=photo)
    model = FakeModel()

    make_digest(tmp_path, FakeBot(image, files=files), model).preview(CHAT, "5", DAY)

    assert [image.size for image in sent_images(model.requests[0])] == [(768, 512), (768, 512)]
    text = request_text(model.requests[0])
    assert "m2\n42: 00:02\n\n[同 m1 的图片]" in text and "m3\n42: 00:03\n\n[同 m1 的图片]" in text
    assert "m4\n42: 00:04\n" in text and "[同" not in text.split("m4")[1]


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


def test_a_picture_that_failed_to_download_and_picture_urls_are_left_out_of_the_text(etm):
    card = "[QQ小程序]新歌\n\n新歌\n\nhttps://www.bilibili.com/video/BV1\n\nhttps://qq.ugcimg.cn/v1/cover"
    children = [("a1", "Bob", "00:01", "看这个", "active"), ("a2", "Bob", "00:02", "[Image download failed]", "active")]
    add(HIKING, 1, misc=aggregate([*children, ("a3", "Dan", "00:03", card, "active")]))
    [topic] = read_day(CHAT, DAY)

    text = topic.rows[0].text
    assert text.startswith("Bob: 00:01\n看这个\n\nDan: 00:03\n[QQ小程序]新歌")  # Bob's 00:02 is gone entirely
    assert "https://www.bilibili.com/video/BV1" in text and "ugcimg" not in text and "download failed" not in text


PAGE = (
    '<html><head><meta charset="utf-8"><title>官方门户 - 首页</title>'
    '<meta property="og:title" content="应答组 RE-SPONSE | 官方门户">'
    '<meta name="description" content="原创音乐、PV 与数字企划"></head><body>…</body></html>'
)
PUBLIC = "93.184.215.14"  # a global address the tests resolve names to; connections to it reach the local server


@pytest.fixture
def site(monkeypatch):
    """A local web server reached through the names *.example; it records every path asked for."""
    requests = []

    class Site(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            try:
                if self.path == "/slow":
                    time.sleep(3)
                if self.path == "/headers":  # each header line well within one socket operation's wait
                    self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n")
                    for number in range(40):
                        self.wfile.write(b"X-%d: a\r\n" % number)
                        time.sleep(0.1)
                    self.wfile.write(b"\r\n" + PAGE.encode())
                    return
                if self.path == "/away":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{server.server_port}/page")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                if self.path == "/big":
                    self.wfile.write(b" " * 300_000 + PAGE.encode())
                elif self.path == "/drip":
                    for _ in range(30):
                        self.wfile.write(b" ")
                        self.wfile.flush()
                        time.sleep(0.1)
                    self.wfile.write(PAGE.encode())
                else:
                    self.wfile.write(PAGE.encode())
            except OSError:
                pass  # the reader hung up

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    resolve, connect, connected = socket.getaddrinfo, socket.create_connection, []
    names = {
        "site.example": [PUBLIC],
        "inside.example": ["10.0.0.1"],
        "mixed.example": [PUBLIC, "10.0.0.1"],
        "nat64.example": ["64:ff9b::a00:1"],  # 10.0.0.1 through a NAT64 gateway
    }

    def getaddrinfo(host, port, *args, **kwargs):
        if host not in names:
            return resolve(host, port, *args, **kwargs)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in names[host]]

    def create_connection(address, *args, **kwargs):
        connected.append(address[0])
        return connect(("127.0.0.1", server.server_port) if address[0] == PUBLIC else address, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    yield SimpleNamespace(requests=requests, connected=connected, port=server.server_port)
    server.shutdown()
    server.server_close()


def test_a_link_sent_alone_is_read_once_and_its_title_reaches_the_model(etm, tmp_path, image, site):
    busy_day()
    add(HIKING, 20, "http://site.example/page#album")
    add(HIKING, 21, "看看 http://site.example/other")  # the sender says what it is
    links = [
        ("b1", "Bob", "00:22:01", "http://site.example/page", "active"),
        ("b2", "Dan", "00:22:05", "https://www.bilibili.com/video/BV1", "active"),  # a host left alone
        ("b3", "Dan", "00:22:09", "http://site.example/login?ticket=1", "active"),  # may sign someone in
    ]
    add(HIKING, 22, misc=aggregate(links))
    model = FakeModel()
    make_digest(tmp_path, FakeBot(image), model).run_day(DAY)

    text = request_text(model.requests[0])
    note = "[网页标题：应答组 RE-SPONSE | 官方门户；简介：原创音乐、PV 与数字企划]"
    assert f"http://site.example/page#album\n{note}" in text
    assert f"Bob: 00:22:01\nhttp://site.example/page\n{note}\n\nDan: 00:22:05" in text
    assert text.count(note) == 2 and site.requests == ["/page"]


def test_a_link_to_a_private_address_or_redirected_to_one_is_not_fetched(site):
    urls = [
        f"http://127.0.0.1:{site.port}/page",
        "http://inside.example/page",
        "http://mixed.example/page",  # one of its addresses is private
        "http://nat64.example/page",
        "http://site.example/away",  # redirects to this host's loopback
    ]
    topic = [Row(f"m{n}", None, f"Bob: 00:0{n}\n{url}") for n, url in enumerate(urls)]
    read_links(topic)

    assert [row.text.split("\n")[1:] for row in topic] == [[url] for url in urls]
    assert site.connected == [PUBLIC] and site.requests == ["/away"]


def test_a_page_is_read_only_up_to_its_size_and_time_limits(site, monkeypatch):
    monkeypatch.setattr(rows, "LINK_DEADLINE", 1)
    paths = ["/big", "/drip", "/slow", "/headers", "/page"]
    topic = [Row(f"m{n}", None, f"Bob: 00:0{n}\nhttp://site.example{path}") for n, path in enumerate(paths)]
    started = time.monotonic()
    read_links(topic)

    assert ["网页标题" in row.text for row in topic] == [False, False, False, False, True]
    assert time.monotonic() - started < 5  # three pages that would take 3 to 4 s each are cut at 1 s


def test_a_malformed_link_is_left_as_it_is():
    topic = [Row("m0", None, "Bob: 00:00\nhttp://[foo")]
    read_links(topic)

    assert topic[0].text == "Bob: 00:00\nhttp://[foo"


def test_restart_mid_day_does_not_post_again(etm, tmp_path, image):
    busy_day()
    crashing = FakeBot(image, crash_at=1)
    with pytest.raises(Crash):
        make_digest(tmp_path, crashing, FakeModel()).run_day(DAY)

    bot, model = FakeBot(image), FakeModel()
    make_digest(tmp_path, bot, model).run_day(DAY)
    make_digest(tmp_path, bot, model).run_day(DAY)

    assert [thread for _, thread, _ in crashing.sent + bot.sent] == [5, 7, None]
    assert len(model.requests) == 3  # Topic 7 again (its post never happened), its check and the overview


def test_long_topic_day_is_cut_into_parts_of_at_most_49k_tokens(etm, tmp_path, image):
    for minute in range(60):
        add(GAMES, minute, "长" * 3000, thread="7")
    model = FakeModel()
    make_digest(tmp_path, FakeBot(image), model).run_day(DAY)

    *notes, final, check = model.requests
    assert len(notes) == 3 and "总结：\n" + ANSWER in request_text(check)
    sizes = [len(request_text(note)) * TEXT_RATE for note in notes]
    assert max(sizes) <= PART_TOKENS and min(sizes) > 0.95 * max(sizes)  # as few parts as fit, and even
    assert "第 3 部分笔记" in request_text(final)


def test_only_the_call_that_merges_notes_is_told_to_group_them_by_subject(etm, tmp_path, image):
    for minute in range(60):
        add(GAMES, minute, "长" * 3000, thread="7")
    model = FakeModel()
    make_digest(tmp_path, FakeBot(image), model).run_day(DAY)

    *notes, final, _check = [request["instructions"] for request in model.requests]
    assert "归到一起" in final
    assert not any("归到一起" in instructions for instructions in notes)


def test_a_day_just_over_one_part_is_cut_in_halves_not_into_a_full_part_and_a_short_one():
    row = Row(key="m1", link=None, text="长" * 3000)  # 2,112 tokens: 23 rows fit one part, 24 do not
    assert [len(part) for part in split_parts([row] * 24)] == [12, 12]


def test_a_two_part_summarys_record_sums_its_four_calls_and_an_overview_has_its_own(etm, tmp_path, image):
    busy_day()
    for minute in range(30):
        add(GAMES, minute, "长" * 3000, thread="7")
    make_digest(tmp_path, FakeBot(image), FakeModel()).run_day(DAY)

    games, overview = (r["usage"] for r in read_history(tmp_path / "data") if r["thread"] == "7" or r["overview"])
    cost = (1000 * 0.10 + 100 * 0.50) / 1e6
    assert games == pytest.approx(
        {"calls": 4, "input": 4000, "cached": 0, "output": 400, "reasoning": 160, "cost": 4 * cost, "incomplete": 0}
    )
    assert overview["calls"] == 1 and overview["incomplete"] == 0


def test_a_day_whose_characters_exceed_the_part_size_but_whose_tokens_fit_is_one_call(etm, tmp_path, image):
    for minute in range(60):
        add(GAMES, minute, "长" * 1000, thread="7")  # 60,000 characters, about 42,000 tokens
    model = FakeModel()
    make_digest(tmp_path, FakeBot(image), model).run_day(DAY)

    assert len(model.requests) == 2  # the day's call and its check


def test_message_keys_written_as_plain_text_after_several_parts_still_become_links(etm, tmp_path, image):
    for minute in range(60):
        add(GAMES, minute, "长" * 3000, thread="7")
    answer = "本日群聊总结如下：\n1. 聊桌游（m1-m3、m999）见m2，[引用1](m1)；Team1 与 m10x 不是编号"
    bot, model = FakeBot(image), FakeModel(answer=answer)
    make_digest(tmp_path, bot, model).run_day(DAY)

    assert len(model.requests) == 5  # three parts, the final step and its check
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

    assert {request["reasoning"]["effort"] for request in default.requests if not is_check(request)} == {"medium"}
    assert gateway.requests and all("reasoning" not in request for request in gateway.requests)


def test_no_request_limits_the_output(etm, tmp_path, image):
    busy_day()
    for minute in range(60):
        add(GAMES, minute, "长" * 3000, thread="7")  # notes, final call and overview
    model = FakeModel()
    make_digest(tmp_path, FakeBot(image), model).run_day(DAY)

    assert len(model.requests) > 3 and all("max_output_tokens" not in request for request in model.requests)


def reply(status="completed", text="总结", output_tokens=3000, reasoning_tokens=2500):
    def handler(request):
        return httpx.Response(
            200,
            json={
                "status": status,
                "incomplete_details": None if status == "completed" else {"reason": "max_output_tokens"},
                "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}] if text else [],
                "usage": {
                    "input_tokens": 1000,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens": output_tokens,
                    "output_tokens_details": {"reasoning_tokens": reasoning_tokens},
                },
            },
        )

    return handler


def make_model(handler, state=None):
    config = {
        "model": "m",
        "reasoning_effort": "medium",
        "price_per_million": {"input": 0.10, "cached_input": 0.01, "output": 0.50},
        "base_url": "https://example.invalid/v1",
        "api_key": "k",
    }
    return Model(config, {} if state is None else state, lambda: None, transport=httpx.MockTransport(handler))


def test_reasoning_tokens_are_paid_as_output_tokens():
    state = {}
    make_model(reply(), state).overview("t1 爬山群")  # 3,000 output tokens, 2,500 of them reasoning

    assert sum(state["spend"].values()) == pytest.approx((1000 * 0.10 + 3000 * 0.50) / 1e6)


def test_a_reply_cut_off_by_the_model_is_logged_as_an_error_and_still_used_with_a_note(caplog):
    caplog.set_level(logging.ERROR)
    answer = make_model(reply(status="incomplete", text="1. 半句话")).overview("t1 爬山群")

    assert answer == "1. 半句话" + CUT_NOTE
    assert [record.levelno for record in caplog.records] == [logging.ERROR] and "incomplete" in caplog.text


LONG_DAY = [Row(key=f"m{n}", link=None, text="长" * 40000) for n in (1, 2)]  # two parts: notes, a final call, a check


def summarize_with_check(final, missed, status="completed", rows=LONG_DAY):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        checking = is_check(bodies[-1])
        if checking and isinstance(missed, int):
            return httpx.Response(missed)
        return reply(text=missed if checking else final, status=status if checking else "completed")(request)

    return make_model(handler).summarize(rows, lambda row: None), bodies


@pytest.mark.parametrize(
    "final, expected",
    [
        (
            "本日群聊总结如下：\n\n1. 爬山 [山](m1)\n\n另外：猪脸表情。[猪脸](m15)",
            "本日群聊总结如下：\n\n1. 爬山 [山](m1)\n\n另外：猪脸表情。[猪脸](m15)；快递丢件：一件没找到。[快递](m2)",
        ),
        (
            "本日群聊总结如下：\n\n1. 爬山 [山](m1)\n\n2. 另外：猪脸表情 [猪脸](m15)",
            "本日群聊总结如下：\n\n1. 爬山 [山](m1)\n\n2. 另外：猪脸表情 [猪脸](m15)；快递丢件：一件没找到。[快递](m2)",
        ),
        (
            "本日群聊总结如下：\n\n1. 爬山 [山](m1)",
            "本日群聊总结如下：\n\n1. 爬山 [山](m1)\n\n另外：快递丢件：一件没找到。[快递](m2)",
        ),
    ],
    ids=["unnumbered closing point", "numbered closing point", "no closing point yet"],
)
def test_a_subject_the_check_finds_missing_goes_into_the_one_closing_point(final, expected):
    posted, bodies = summarize_with_check(final, "快递丢件：一件没找到。[快递](m2)。")

    assert posted == expected and posted.count("另外：") == 1
    assert "总结：\n" + final in request_text(bodies[-1]) and bodies[-1]["reasoning"] == {"effort": "high"}
    assert {body["reasoning"]["effort"] for body in bodies[:-1]} == {"medium"}


def test_a_check_reply_in_several_paragraphs_reads_as_one_closing_point():
    final = "本日群聊总结如下：\n\n1. 爬山 [山](m1)"
    posted, _ = summarize_with_check(final, "猪脸表情。[猪脸](m15)\n\n快递丢件：一件没找到。[快递](m2)。")

    assert posted == final + "\n\n另外：猪脸表情。[猪脸](m15)；快递丢件：一件没找到。[快递](m2)"


def test_a_day_of_one_call_is_checked_as_a_later_turn_of_the_same_conversation():
    final = "本日群聊总结如下：\n\n1. 爬山 [山](m1)"
    rows = [Row(key="m1", link=None, text="周六去爬山"), Row(key="m2", link=None, text="快递丢了一件")]
    posted, [day, check] = summarize_with_check(final, "快递丢件：一件没找到。[快递](m2)", rows=rows)

    assert posted == final + "\n\n另外：快递丢件：一件没找到。[快递](m2)"
    assert check["instructions"] == day["instructions"] and check["reasoning"] == {"effort": "high"}
    [first, summary, question] = check["input"]
    assert first == day["input"][0] and "快递丢了一件" in request_text({"input": [first]})
    assert summary == {"role": "assistant", "content": [{"type": "output_text", "text": final}]}
    assert question["role"] == "user" and "找出记录里讨论过" in request_text({"input": [question]})


@pytest.mark.parametrize("missed", ["无", "", 400], ids=["nothing missed", "empty reply", "failed call"])
def test_a_check_that_finds_nothing_or_fails_leaves_the_summary_as_it_is(missed, caplog):
    caplog.set_level(logging.ERROR)
    final = "本日群聊总结如下：\n\n1. 爬山 [山](m1)"
    posted, _ = summarize_with_check(final, missed)

    assert posted == final
    assert ("check for missed subjects failed" in caplog.text) == (missed != "无")


def test_a_check_reply_cut_off_by_the_model_is_not_added_to_the_summary(caplog):
    caplog.set_level(logging.ERROR)
    final = "本日群聊总结如下：\n\n1. 爬山 [山](m1)"
    posted, _ = summarize_with_check(final, "快递丢件：一件没找到。[快递](m2)；吃饭：", status="incomplete")

    assert posted == final and "incomplete" in caplog.text


def test_a_note_cut_off_reaches_the_final_call_without_the_reader_facing_marker():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        is_note = "部分（共" in bodies[-1]["instructions"]
        return reply(status="incomplete" if is_note else "completed", text="半条笔记")(request)

    rows = [Row(key=f"m{n}", link=None, text="长" * 40000) for n in (1, 2)]
    answer = make_model(handler).summarize(rows, lambda row: None)

    assert len(bodies) == 4 and answer == "半条笔记"  # two cut notes, the final call, its check
    assert "第 2 部分笔记：\n半条笔记" in request_text(bodies[-2]) and CUT_NOTE not in request_text(bodies[-2])


def test_an_empty_note_is_left_out_and_the_summary_is_written_from_the_others(caplog):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        empty = "第 1 部分" in bodies[-1]["instructions"]
        return reply(status="incomplete" if empty else "completed", text="" if empty else "笔记")(request)

    caplog.set_level(logging.ERROR)
    rows = [Row(key=f"m{n}", link=None, text="长" * 40000) for n in (1, 2)]
    assert make_model(handler).summarize(rows, lambda row: None) == "笔记"

    final = request_text(bodies[-2])
    assert len(bodies) == 4 and "第 2 部分笔记：\n笔记" in final and "第 1 部分" not in final
    assert "Note 1 of 2 came back empty" in caplog.text
    with pytest.raises(ValueError, match="no text"):  # with no note at all there is nothing to summarize
        make_model(reply(status="incomplete", text="")).summarize(rows, lambda row: None)


def test_a_reply_cut_before_any_text_is_an_error(caplog):
    caplog.set_level(logging.ERROR)
    with pytest.raises(ValueError, match="no text"):
        make_model(reply(status="incomplete", text="")).overview("t1 爬山群")

    assert "incomplete" in caplog.text


def test_a_tally_counts_the_cut_replies_and_reasoning_of_every_call():
    tally = {}
    model = make_model(reply(status="incomplete", text="半句话"))
    model.overview("t1 爬山群", tally)
    model.overview("t1 爬山群", tally)

    assert (tally["calls"], tally["output"], tally["reasoning"], tally["incomplete"]) == (2, 6000, 5000, 2)


def test_a_charged_call_without_usage_counts_in_the_tally_as_incomplete_with_no_tokens(monkeypatch):
    monkeypatch.setattr("efb_chat_digest.model.time.sleep", lambda seconds: None)
    sent = []

    def lost_then_answered(request):
        sent.append(request)
        if len(sent) == 1:
            raise httpx.ReadTimeout("no answer", request=request)
        return reply(text="好")(request)

    tally = {}
    make_model(lost_then_answered).overview("t1 爬山群", tally)

    assert (tally["calls"], tally["incomplete"], tally["output"]) == (2, 1, 3000)
    assert tally["cost"] > 0.0016  # the lost call is counted at its highest cost on top of the answered one


def test_spending_past_the_old_monthly_limit_does_not_stop_summaries(etm, tmp_path, image):
    busy_day()
    bot, model = FakeBot(image), FakeModel()
    digest = make_digest(tmp_path, bot, model, monthly_budget_usd=0.0001)  # a config that still has the old key
    month = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m")
    digest.state["spend"] = {month: 1000.0}
    digest.state["stopped"] = month  # what an older version left in state.json
    digest.run_day(DAY)

    assert len(bot.sent) == 3 and len(model.requests) == 5
    assert digest.state["spend"][month] > 1000.0


def test_a_chat_that_fails_to_read_does_not_stop_the_next_chat(etm, tmp_path, image):
    busy_day()
    broken = "-1009999999999"
    add(HIKING, 1, misc={"aggregate": {"format_version": 2}}, chat=broken)  # ETM refuses to read it
    bot = FakeBot(image)
    make_digest(tmp_path, bot, FakeModel(), chats=[broken, CHAT]).run_day(DAY)

    assert [thread for _, thread, _ in bot.sent] == [5, 7, None]


def no_usage(request):
    return httpx.Response(
        200, json={"output": [{"type": "message", "content": [{"type": "output_text", "text": "x"}]}]}
    )


def read_timeout(request):
    raise httpx.ReadTimeout("no answer", request=request)


@pytest.mark.parametrize("gateway", [no_usage, read_timeout])
def test_calls_without_usage_are_still_counted_at_their_highest_cost(etm, tmp_path, image, monkeypatch, gateway):
    monkeypatch.setattr("efb_chat_digest.model.time.sleep", lambda seconds: None)
    busy_day()
    requests = []
    make_digest(
        tmp_path,
        FakeBot(image),
        lambda request: requests.append(request) or gateway(request),
    ).run_day(DAY)

    assert requests
    saved = json.loads((tmp_path / "data" / "state.json").read_text())
    assert sum(saved["spend"].values()) > 0.0005  # counted at the worst case, not as free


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
    server = serve(tmp_path / "data", 0, {"dry_run": False})
    yield server.server_address
    server.shutdown()
    server.server_close()


def test_page_shows_real_and_dry_run_summaries_escaped_on_loopback_only(pages):
    assert pages[0] == "127.0.0.1"
    status, index = fetch(pages, "/")
    assert status == 200 and "2026-12-14" in index and "6 summaries" in index and "USD spent" in index
    assert f"on: chat {CHAT}: whole group" in index
    status, day = fetch(pages, "/day/2026-12-14")
    assert status == 200 and day.count("dry run</span>") == 3
    assert "https://t.me/c/1234567890/5/901" in day  # the posted summary links to its Telegram message
    assert "<script>" not in day
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in day  # the Topic name
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in day  # the message text


def test_page_shows_the_calls_behind_each_summary_and_still_renders_an_old_record(pages, tmp_path):
    day = fetch(pages, "/day/2026-12-14")[1]
    # a Topic's day with its check, and the overviews
    assert day.count("2 call(s), 2,000 tokens in (0 cached), 200 out (80 reasoning), 0.00030 USD") == 4
    assert day.count("1 call(s), 1,000 tokens in (0 cached), 100 out (40 reasoning), 0.00015 USD") == 2

    old = {"day": "2026-12-01", "chat": CHAT, "thread": "5", "name": "旧话题", "overview": False, "html": "旧的总结"}
    add_history(tmp_path / "data", {**old, "posted_id": None, "dry_run": True, "time": "2026-12-02T00:30:00"})
    add_history(
        tmp_path / "data",
        {**old, "thread": "7", "posted_id": None, "dry_run": True, "time": "2026-12-02T00:31:00"}
        | {"usage": {"calls": 2, "input": 9, "cached": 1, "output": 5, "reasoning": 3, "cost": 0.5, "incomplete": 1}},
    )
    status, page = fetch(pages, "/day/2026-12-01")
    assert status == 200 and page.count("旧的总结") == 2
    assert (
        page.count("call(s)") == 1
        and "2 call(s), 9 tokens in (1 cached), 5 out (3 reasoning), 0.50000 USD, incomplete" in page
    )


def test_page_refuses_other_hosts_and_writes_and_can_search(pages):
    assert fetch(pages, "/", host="evil.example")[0] == 403
    assert fetch(pages, "/", host=f"localhost:{pages[1]}")[0] == 200
    assert fetch(pages, "/", method="POST")[0] == 405
    assert fetch(pages, "/day/2026-12-14/extra")[0] == 404
    assert "2 summaries" in fetch(pages, "/?q=alert(2)")[1]  # only the two real Topic summaries have this text
    assert "nothing yet" in fetch(pages, "/?q=no-such-text")[1]


def telegram():
    """A real PTB Application whose Bot API (only getMe, at start) is faked at the HTTP edge."""
    me = {"ok": True, "result": {"id": 1, "is_bot": True, "first_name": "Bot", "username": "digest_bot"}}
    request = HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(lambda _: httpx.Response(200, json=me))})
    return Application.builder().token("1:test").request(request).build()


def say(app, text, thread=None, user=ADMIN, edited=False):
    """One message typed (or, if ``edited``, edited) in General or Topic ``thread`` of CHAT, through all of the
    Application's handlers."""
    message = {"message_id": 1, "date": 0, "text": text, "chat": {"id": int(CHAT), "type": "supergroup"}}
    message["from"] = {"id": user, "is_bot": False, "first_name": "U"}
    if text.startswith("/"):
        message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    if thread:
        message.update(message_thread_id=int(thread), is_topic_message=True)

    async def process():
        async with app:
            await app.process_update(
                Update.de_json({"update_id": 1, "edited_message" if edited else "message": message}, app.bot)
            )

    asyncio.run(process())
    for worker in threading.enumerate():
        if worker.name == "chat digest now":
            worker.join()


def with_command(digest, bot):
    bot.dispatcher, bot.admins = telegram(), [ADMIN]
    digest.add_command()
    return bot.dispatcher


def posts(bot):
    return [(thread, text.startswith("下面由")) for _, thread, text in bot.sent]


def rerun(tmp_path, image, model):
    """A new Digest on the same data dir that runs the day again, as after deleting ``day`` from state.json."""
    state = tmp_path / "data" / "state.json"
    state.write_text(json.dumps({**json.loads(state.read_text()), "day": None}))
    bot = FakeBot(image)
    digest = make_digest(tmp_path, bot, model, chats=())
    digest.run_day(DAY)
    return digest, bot


def test_nothing_is_read_or_posted_until_switched_on(etm, tmp_path, image):
    busy_day()
    bot, model = FakeBot(image), FakeModel()
    make_digest(tmp_path, bot, model, chats=()).run_day(DAY)

    assert bot.sent == [] and model.requests == []


def test_on_in_a_topic_posts_only_its_yesterday_once_and_off_stops_it(etm, tmp_path, image, monkeypatch):
    monkeypatch.setattr(efb_chat_digest, "yesterday", lambda: DAY)
    busy_day()
    bot, model = FakeBot(image), FakeModel()
    digest = make_digest(tmp_path, bot, model, chats=())
    app = with_command(digest, bot)
    say(app, "/digest on", thread="7")
    say(app, "/digest on", thread="7")  # a repeat
    assert digest.state["done"] is False  # the daily run still covers whatever else is switched on
    digest.run_day(DAY)  # the daily run

    assert posts(bot) == [(7, False), (7, True), (7, False)] and len(model.requests) == 2
    assert "现在开始总结 2026-12-14 超过 10 条消息的 1 个 Topic" in bot.sent[0][2]
    assert "2026-12-14 的总结已经发过了" in bot.sent[2][2]
    say(app, "/digest on", thread="9")  # a DM Topic: its rows are never read
    assert "这里的群聊消息不超过 10 条（私聊不总结）" in bot.sent[3][2] and len(bot.sent) == 4

    say(app, "/digest off", thread="9")
    say(app, "/digest off", thread="7")
    assert bot.sent[-1][2] == "已关闭这个 Topic 的每日总结。" and digest.state["switches"] == {}
    assert rerun(tmp_path, image, model)[1].sent == []


def test_on_in_general_posts_every_topic_and_the_overview_and_survives_a_restart(etm, tmp_path, image, monkeypatch):
    monkeypatch.setattr(efb_chat_digest, "yesterday", lambda: DAY)
    busy_day()
    bot, model = FakeBot(image), FakeModel()
    digest = make_digest(tmp_path, bot, model, chats=())
    app = with_command(digest, bot)
    say(app, "/digest on")
    say(app, "/digest off", thread="5")

    assert posts(bot) == [(None, False), (5, True), (7, True), (None, True), (5, False)]
    assert "超过 10 条消息的 2 个 Topic，再发全群概览" in bot.sent[0][2]
    quiet = DAY - datetime.timedelta(days=1)
    assert "2026-12-13 每个 Topic 的群聊消息都不超过 10 条（私聊不总结）" in digest.plan(CHAT, None, quiet)[0]
    digest, again = rerun(tmp_path, image, FakeModel())  # restarted EFB: Topic 5 stays off, so no overview either
    assert digest.state["switches"] == {CHAT: {"group": True, "topics": {"5": False}}}
    assert posts(again) == [(7, True)]

    say(with_command(digest, again), "/digest off")
    assert digest.state["switches"] == {} and rerun(tmp_path, image, FakeModel())[1].sent == []


def test_on_in_general_after_single_topics_still_posts_that_days_overview(etm, tmp_path, image, monkeypatch):
    monkeypatch.setattr(efb_chat_digest, "yesterday", lambda: DAY)
    busy_day()
    bot, model = FakeBot(image), FakeModel()
    digest = make_digest(tmp_path, bot, model, chats=())
    app = with_command(digest, bot)
    say(app, "/digest on", thread="5")
    say(app, "/digest on", thread="7")
    say(app, "/digest on")
    say(app, "/digest on")  # the overview is out now

    assert posts(bot) == [(5, False), (5, True), (7, False), (7, True), (None, False), (None, True), (None, False)]
    assert "再发全群概览" in bot.sent[4][2] and len(model.requests) == 5
    assert "2026-12-14 的总结已经发过了" in bot.sent[6][2]


def test_editing_a_digest_command_does_not_run_it_again(etm, tmp_path, image, monkeypatch):
    monkeypatch.setattr(efb_chat_digest, "yesterday", lambda: DAY)
    busy_day()
    bot, model = FakeBot(image), FakeModel()
    digest = make_digest(tmp_path, bot, model, chats=())
    app = with_command(digest, bot)
    say(app, "/digest on", thread="7", edited=True)

    assert bot.sent == [] and model.requests == [] and digest.state["switches"] == {}
    say(app, "/digest on", thread="7")
    assert posts(bot) == [(7, False), (7, True)]


def etm_bot_manager(tmp_path, monkeypatch, seen):
    """ETM's own group-0 filter that drops non-admin messages, its observers in groups -2 and -1, and a stand-in
    for its group-0 handler that forwards every text to the bridged chat; no api_key, no web page."""
    app = telegram()
    manager = SimpleNamespace(dispatcher=app, admins=[ADMIN], channel=SimpleNamespace())
    manager.as_async_callback = lambda callback: TelegramBotManager.as_async_callback(manager, callback)
    manager.channel.update_locale = lambda update, context: seen.append("locale")
    manager.send_message = lambda chat, text, **kwargs: seen.append(text)
    TelegramBotManager._add_base_dispatchers(manager)
    app.add_handler(TypeHandler(Update, manager.as_async_callback(lambda u, c: seen.append("boundary"))), group=-2)
    forward = manager.as_async_callback(lambda update, context: seen.append(f"forwarded {update.message.text}"))
    app.add_handler(MessageHandler(filters.TEXT, forward))
    monkeypatch.setattr(efb_chat_digest.coordinator, "master", SimpleNamespace(bot_manager=manager), raising=False)
    monkeypatch.setattr(efb_chat_digest.utils, "get_config_path", lambda _: tmp_path / "no-config.yaml")
    monkeypatch.setattr(efb_chat_digest.utils, "get_data_path", lambda _: tmp_path)
    monkeypatch.delenv("CHAT_DIGEST_API_KEY", raising=False)
    monkeypatch.setitem(efb_chat_digest.DEFAULTS, "web_port", None)
    return app


def test_the_command_never_reaches_etms_forwarding_and_answers_without_a_key(tmp_path, monkeypatch):
    seen = []
    app = etm_bot_manager(tmp_path, monkeypatch, seen)
    plugin = ChatDigestMiddleware()
    say(app, "/digest on", thread="5")
    say(app, "/digest on", thread="5", user=STRANGER)  # dropped by ETM's filter; not a switch
    say(app, "/digest", thread="5")
    say(app, "hello")

    assert seen == [
        "已开启这个 Topic 的每日总结，但插件没有配置 api_key，不会生成总结。",
        "boundary",
        "locale",
        efb_chat_digest.USAGE,
        "boundary",
        "locale",
        "forwarded hello",
    ]
    assert plugin.digest.state["switches"] == {CHAT: {"group": False, "topics": {"5": True}}}


def test_an_idle_plugin_serves_its_history_and_a_taken_port_does_not_stop_it(tmp_path, monkeypatch):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    etm_bot_manager(tmp_path, monkeypatch, [])
    monkeypatch.setitem(efb_chat_digest.DEFAULTS, "web_port", port)
    servers = []
    monkeypatch.setattr(efb_chat_digest, "serve", lambda *args: servers.append(serve(*args)) or servers[-1])

    try:
        ChatDigestMiddleware()  # no api_key: idle, but the page is up
        assert fetch(("127.0.0.1", port), "/")[0] == 200
        ChatDigestMiddleware()  # the port is taken now: logged, not raised
        assert len(servers) == 1
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


@pytest.mark.parametrize("web_port", ["8765", 70000])
def test_a_web_port_that_is_not_a_port_number_is_logged_and_does_not_stop_the_plugin(
    tmp_path, monkeypatch, caplog, web_port
):
    etm_bot_manager(tmp_path, monkeypatch, [])
    monkeypatch.setitem(efb_chat_digest.DEFAULTS, "web_port", web_port)

    plugin = ChatDigestMiddleware()

    assert f"web page not started on port {web_port}" in caplog.text
    assert plugin.digest is not None


def test_preview_returns_the_messages_of_one_topic_day_without_posting_them(etm, tmp_path, image):
    busy_day()
    bot, model = FakeBot(image), FakeModel()

    messages = make_digest(tmp_path, bot, model).preview(CHAT, "5", DAY)

    assert len(messages) == 1 and "周末去爬山" in messages[0]
    assert '<a href="https://t.me/c/1234567890/5/100">[引用1]</a> [编造]' in messages[0]
    assert len(model.requests) == 2 and bot.sent == []
