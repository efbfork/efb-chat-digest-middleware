"""Read one Beijing day of a Telegram chat from ETM's message log, grouped by Topic."""

from __future__ import annotations

import base64
import contextlib
import datetime
import hashlib
import http.client
import io
import ipaddress
import logging
import pickle
import re
import socket
import ssl
import string
import subprocess
import tempfile
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, cast, override
from urllib.parse import parse_qsl, quote, urljoin, urlsplit

from efb_telegram_master.db import MsgLog, SlaveChatInfo, TopicAssoc, database
from efb_telegram_master.db_runtime import connection_scope
from peewee import Database
from PIL import Image, UnidentifiedImageError

if TYPE_CHECKING:
    from efb_telegram_master.bot_manager import TelegramBotManager

log = logging.getLogger(__name__)

BEIJING = datetime.timezone(datetime.timedelta(hours=8))
MASTER = "blueset.telegram"
PICTURE_TYPES = {"Photo", "Sticker", "Animation", "VideoSticker"}
PLACEHOLDERS = {"Video": "[视频]", "Video_note": "[视频]", "Voice": "[语音]", "Audio": "[音频]", "Document": "[文件]"}
IMAGE_SIZE = (768, 768)
SAME_LOOK_BITS = 1  # pictures whose difference hashes differ in at most this many bits are the same picture
CQ_IMAGE = re.compile(r"\[CQ:image,[^\]]*\]")
# A QQ picture that failed to download, and a picture's URL: the model would describe a picture it never saw.
UNSEEN_PICTURE = re.compile(
    r"\[Image download failed\]|https?://[^\s/]*(?:ugcimg\.cn|photo\.store\.qq\.com|qzonestyle\.gtimg\.cn|hdslb\.com)\S*"
)
# Links are read only from a message that is nothing but URLs; a message is a "Name: HH:MM(:SS)" line and its body.
MESSAGE_START = re.compile(r"^(?=[^\n]*: \d\d:\d\d(?::\d\d)?$)", re.MULTILINE)
# Pages that refuse this host (412 from bilibili), sit behind a login or bot wall, or are not pages at all.
LEAVE_ALONE = (
    *("bilibili.com", "b23.tv", "bili2233.cn", "music.163.com/song/media/outer/url"),
    *("xhslink.com", "weibo.com", "e.tb.cn", "club.vip.qq.com", "im.qq.com", "j.map.baidu.com", "weidian.com"),
    *("zhihu.com", "baike.baidu.com", "nejm.org", "raybyte.cn"),
)
SECRET_NAME = re.compile(r"token|key|sign|auth|ticket|session|secret|passw|code|address", re.IGNORECASE)
SECRET_VALUE = re.compile(r"(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{16,}", re.ASCII)
LINK_TIMEOUT, LINK_DEADLINE = 5, 10  # seconds for one socket operation, and for one page with its redirects
LINK_BYTES, REDIRECTS = 256 * 1024, 3
USER_AGENT = "Mozilla/5.0 (compatible; link-preview)"
# IPv6 ranges that carry an IPv4 address a gateway may forward to (NAT64, IPv4-compatible, 6to4), private ones too.
EMBEDDED_IPV4 = [ipaddress.ip_network(net) for net in ("64:ff9b::/96", "64:ff9b:1::/48", "::/96", "2002::/16")]


@dataclass
class Row:
    key: str
    link: str | None
    text: str
    image: tuple[str, str | None] | None = None  # file id, the bot that can fetch it
    image_tokens: int = 0  # set by read_pictures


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
    with connection_scope(cast(Database, database)):  # the proxy stands for the Database ETM bound to it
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
                # peewee's stubs declare these operators as ClassVar callables, which do not bind as methods.
                MsgLog.time >= start,  # pyrefly: ignore[unsupported-operation]
                MsgLog.time < end,  # pyrefly: ignore[unsupported-operation]
                MsgLog.master_msg_id.startswith(f"{chat}."),
                MsgLog.slave_origin_uid.in_(list(groups)),  # pyrefly: ignore[bad-argument-count, bad-argument-type]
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
        children = [
            (child, UNSEEN_PICTURE.sub("", child))
            for r in aggregate["confirmed_ranges"]
            if (r["origin_uid"], r["source_id"]) in active
            for child in [encoded[r["start"] * 2 : r["end"] * 2].decode("utf-16-le")]
        ]
        # A child that held only an unseen picture is left out, its name and time too.
        kept = [seen for child, seen in children if seen == child or seen.partition("\n")[2].strip()]
        return CQ_IMAGE.sub("[图片]", "\n\n".join(kept))
    body = CQ_IMAGE.sub("[图片]", UNSEEN_PICTURE.sub("", row.text or ""))
    misc = pickle.loads(bytes(row.pickle)) if row.pickle else {}
    card = misc.get("attributes")  # one MessageAttribute; only a link card has a URL
    if getattr(card, "url", None):
        body += f"\n[{getattr(card, 'title', '') or ''}] {card.url}"
    assert row.time is not None  # read_day selects by time, so a row without one is never read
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
    """None for a picture the model can see (of an animation, one frame), else the placeholder text for this row's
    media (may be empty)."""
    kind, mime = row.media_type or "", row.mime or ""
    if kind == "AnimatedSticker" or mime == "application/x-tgsticker":
        return "[动图]"
    if kind in PICTURE_TYPES or (kind == "Document" and mime.startswith("image/")):
        return None
    return PLACEHOLDERS.get(kind, "")


def read_pictures(rows: list[Row], bot_manager: TelegramBotManager) -> None:
    """Fetch each picture of a Topic-day before it is cut into parts. A picture with the bytes or the look (difference
    hash) of an earlier one becomes the text "[同 mX 的图片]", one that cannot be read "[图片无法读取]"; the others
    keep their image and get its size in tokens."""
    files: dict[str, str] = {}  # sha256 of the bytes -> key of the row whose picture is sent
    looks: list[tuple[int, str]] = []
    for row in rows:
        if not row.image:
            continue
        note, data = "[图片无法读取]", _fetch(bot_manager, *row.image)
        if data is not None:
            digest = hashlib.sha256(data).hexdigest()
            image = None if digest in files else _still(data)
            if image is not None:
                look = _dhash(image)
                same = [key for seen, key in looks if (look ^ seen).bit_count() <= SAME_LOOK_BITS]
                files[digest] = same[0] if same else row.key
                if files[digest] == row.key:
                    looks.append((look, row.key))
                    row.image_tokens = image_tokens(image)
                    continue
            if digest in files:
                note = f"[同 {files[digest]} 的图片]"
        row.image = None
        row.text += "\n" + note


def image_tokens(image: Image.Image) -> int:
    """What the model counts for a picture at detail high: 1.2 per 32x32 patch, rounded up."""
    patches = -(-image.width // 32) * -(-image.height // 32)
    return (patches * 6 + 4) // 5


def load_image(bot_manager: TelegramBotManager, file_id: str, owner: str | None) -> str | None:
    """The picture as the model sees it, as a JPEG data URL, or None."""
    data = _fetch(bot_manager, file_id, owner)
    image = None if data is None else _still(data)
    if image is None:
        return None
    out = io.BytesIO()
    image.save(out, "JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()


def _fetch(bot_manager: TelegramBotManager, file_id: str, owner: str | None) -> bytes | None:
    """The file as Telegram serves it, or None. The file URL holds a bot token: never log it."""
    try:
        path = bot_manager.get_file(file_id, sender_bot_id=owner).file_path
        assert path is not None  # getFile gives a path; without one the file cannot be read
        if urlsplit(path).scheme:
            # urllib, not httpx: httpx logs every request URL at INFO, and this one holds the bot token.
            with urllib.request.urlopen(path, timeout=60) as response:
                return response.read()
        return Path(path).read_bytes()
    except Exception as error:  # noqa: BLE001 - any failure leaves a placeholder; the message may hold the URL
        log.warning("Image could not be read (%s)", type(error).__name__)
        return None


def _still(data: bytes) -> Image.Image | None:
    """One RGB picture shrunk to fit 768x768: the middle frame of an animated picture, or of a video (Telegram sends
    GIFs as MP4 and video stickers as WebM), transparency on white; None if it cannot be decoded. The kind is read
    from the bytes: ETM records a converted GIF's MIME type for a file that is still the Telegram video."""
    try:
        try:
            image = Image.open(io.BytesIO(data))
        except UnidentifiedImageError:
            image = Image.open(io.BytesIO(_middle_frame(data)))
        with image:
            if image.format in ("GIF", "PNG", "WEBP"):  # animated kinds; a phone photo's second image is no frame
                image.seek(getattr(image, "n_frames", 1) // 2)
            image.thumbnail(IMAGE_SIZE)
            if image.mode in ("RGBA", "LA", "P"):
                rgba = image.convert("RGBA")
                image = Image.new("RGB", rgba.size, "white")
                image.paste(rgba, mask=rgba.getchannel("A"))
            return image.convert("RGB")
    except Exception as error:  # noqa: BLE001 - an undecodable picture leaves a placeholder
        log.warning("Image could not be decoded (%s)", type(error).__name__)
        return None


def _middle_frame(video: bytes) -> bytes:
    """The frame in the middle of a video, as PNG, by ffprobe and ffmpeg."""
    with tempfile.NamedTemporaryFile() as file:
        file.write(video)
        file.flush()
        probe = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", file.name]
        duration = float(subprocess.run(probe, capture_output=True, check=True, timeout=60).stdout)
        grab = ["ffmpeg", "-v", "error", "-ss", str(duration / 2), "-i", file.name, "-frames:v", "1", "-c:v", "png"]
        return subprocess.run([*grab, "-f", "image2pipe", "-"], capture_output=True, check=True, timeout=60).stdout


def _dhash(image: Image.Image) -> int:
    """64-bit difference hash: is each pixel of a 9x8 grey copy brighter than its right neighbour."""
    pixels = image.convert("L").resize((9, 8), Image.Resampling.LANCZOS).tobytes()
    return sum(1 << bit for bit in range(64) if pixels[bit + bit // 8] > pixels[bit + bit // 8 + 1])


def read_links(rows: list[Row]) -> None:
    """After each URL of a message that is only URLs, add its page's title and description, fetched once per
    Topic-day. A URL with words around it already says what it is (a share card's title, the wiki bot's name)."""
    pages: dict[str, str | None] = {}
    start = time.monotonic()
    for row in rows:
        messages = MESSAGE_START.split(row.text)
        for number, message in enumerate(messages):
            header, _, body = message.partition("\n")
            urls = body.split()
            if not urls or not all(re.fullmatch(r"https?://\S+", url) for url in urls):
                continue
            for url in urls:
                if url.split("#")[0] not in pages:
                    pages[url.split("#")[0]] = _describe(url.split("#")[0])
            body = re.sub(r"\S+", lambda url: "\n".join(filter(None, (url[0], pages[url[0].split("#")[0]]))), body)
            messages[number] = f"{header}\n{body}"
        row.text = "".join(messages)
    if pages:
        described = sum(1 for note in pages.values() if note)
        log.info("Links: %s described of %s in %.1f s", described, len(pages), time.monotonic() - start)


def _describe(url: str) -> str | None:
    """The title and description of the page at ``url`` as "[网页标题：…；简介：…]", or None. The URL is never
    logged: a link shared in a chat may be private."""
    head = _Head()
    try:
        parts = urlsplit(url)  # raises on a malformed address such as "http://[foo"
        host, path = parts.hostname or "", parts.path or "/"
        for entry in LEAVE_ALONE:
            skip_host, _, skip_path = entry.partition("/")
            if (host == skip_host or host.endswith("." + skip_host)) and path.startswith("/" + skip_path):
                return None
        if any(SECRET_NAME.search(name) or SECRET_VALUE.fullmatch(value) for name, value in parse_qsl(parts.query)):
            return None
        page = _fetch_page(url)
        if page is None:
            return None
        head.feed(page)
    except Exception as error:  # noqa: BLE001 - a page that cannot be read adds nothing
        log.debug("Link not read (%s)", type(error).__name__)
        return None
    title = " ".join((head.meta.get("og:title") or head.title).split())[:80]
    about = " ".join((head.meta.get("og:description") or head.meta.get("description") or "").split())[:150]
    found = [f"标题：{title}"] if title else []
    if about and about not in title:
        found.append(f"简介：{about}")
    return f"[网页{'；'.join(found)}]" if found else None


def _fetch_page(url: str) -> str | None:
    """The start of an HTML page, by GET without cookies, following at most 3 redirects. Each hop connects only to
    an address its name resolved to, and only if every address the name has is global: a link in a chat must not
    reach this host's own services or its private network."""
    deadline = time.monotonic() + LINK_DEADLINE

    def wait() -> float:  # each socket operation waits at most LINK_TIMEOUT, and never past the deadline
        return max(0.01, min(LINK_TIMEOUT, deadline - time.monotonic()))

    for _ in range(REDIRECTS + 1):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or time.monotonic() > deadline:
            return None
        port = parts.port or (443 if parts.scheme == "https" else 80)
        found = socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
        addresses = [cast(str, info[4][0]) for info in found]
        if not all(_is_public(address) for address in addresses):
            return None
        sock = socket.create_connection((addresses[0], port), timeout=wait())
        # At the deadline the connection is shut, so a server that sends its handshake or headers a byte at a time,
        # each within LINK_TIMEOUT, is still cut. The copy of the socket stays valid after TLS takes the original.
        cut = sock.dup()
        timer = threading.Timer(max(0.0, deadline - time.monotonic()), _shut, (cut,))
        timer.start()
        try:
            if parts.scheme == "https":
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=parts.hostname)
            kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
            connection = kind(parts.hostname, port)
            connection.sock = sock  # already connected, to the checked address
            target = quote(parts.path or "/", safe=string.punctuation)
            if parts.query:
                target += "?" + quote(parts.query, safe=string.punctuation)
            sock.settimeout(wait())
            connection.request("GET", target, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                url = urljoin(url, response.getheader("Location"))
                continue
            if response.status != 200 or response.headers.get_content_type() != "text/html":
                return None
            data = b""
            while len(data) < LINK_BYTES and time.monotonic() < deadline:
                sock.settimeout(wait())
                chunk = response.read1(LINK_BYTES - len(data))
                if not chunk:
                    break
                data += chunk
            meta = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", data, re.IGNORECASE)
            charset = response.headers.get_content_charset() or (meta and meta[1].decode()) or "utf-8"
            try:
                return data.decode(charset, "replace")
            except LookupError:
                return data.decode("utf-8", "replace")
        finally:
            timer.cancel()
            timer.join()
            cut.close()
            sock.close()
    return None


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    return ip.is_global and not (ip.version == 6 and any(ip in net for net in EMBEDDED_IPV4))


def _shut(sock: socket.socket) -> None:
    with contextlib.suppress(OSError):  # the connection may already be gone
        sock.shutdown(socket.SHUT_RDWR)


class _Head(HTMLParser):
    """A page's <title> and its <meta> name/property -> content (the first of each)."""

    def __init__(self) -> None:
        super().__init__()
        self.title, self._in_title = "", False
        self.meta: dict[str, str] = {}

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        self._in_title = tag == "title"
        content = attributes.get("content")
        if tag == "meta" and content:
            name = attributes.get("property") or attributes.get("name") or ""
            self.meta.setdefault(name.lower(), content)

    @override
    def handle_endtag(self, tag: str) -> None:
        self._in_title = False

    @override
    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
