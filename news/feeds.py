import asyncio
import hashlib
import ipaddress
import json
import logging
import socket
import time
from calendar import timegm
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree as XML

import aiohttp
import feedparser
from aiohttp.abc import AbstractResolver
from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException

from .db import now

logger = logging.getLogger(__name__)
MAX_BYTES = 5 * 1024 * 1024
CONTENT_ID_PREFIX = "content:sha256:"
PUBLIC_DNS_URL = "https://dns.google/resolve"
LOCAL_DNS_SUFFIXES = (
    "localhost", "local", "localdomain", "lan", "internal", "home.arpa", "onion", "test", "invalid", "example",
)
DEMO = [
    ("Новый веломаршрут откроют вдоль реки", "Проект соединит два района защищённой полосой для велосипедистов. Часть пути пройдёт через набережную."),
    ("Врачи испытали метод диагностики по снимкам", "Алгоритм машинного обучения помогает рентгенологам находить ранние признаки заболеваний на изображениях."),
    ("Дворовая команда вышла в финал турнира", "В полуфинале юные футболисты забили решающий гол в дополнительное время."),
    ("В библиотеке откроется выставка городской фотографии", "Организаторы собрали архивные снимки и современные работы о жизни города."),
    ("Школы получили комплект для занятий робототехникой", "На уроках старшеклассники будут собирать и программировать роботов."),
    ("Орнитологи начали весенний учёт птиц", "Волонтёры отмечают перелётные виды и собирают данные о местах гнездования."),
]


class InvalidFeed(ValueError):
    pass


class UnavailableFeed(Exception):
    pass


@dataclass
class DownloadedFeed:
    url: str
    title: str
    items: list
    etag: str | None
    modified: str | None


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden.append(tag)
        if tag in {"p", "br", "li", "div", "section"}:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if self.hidden and self.hidden[-1] == tag:
            self.hidden.pop()
        if tag in {"p", "li", "div", "section"}:
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain(value, limit):
    parser = PlainText()
    parser.feed(str(value or "")[:limit * 4])
    parser.close()
    return " ".join("".join(parser.parts).split())[:limit]


def text_value(value, detail, limit):
    return plain(value, limit) if detail.get("type", "text/plain") != "text/plain" else " ".join(str(value).split())[:limit]


def web_url(value):
    try:
        p = urlsplit(value)
        if p.scheme not in {"http", "https"} or not p.hostname or p.username is not None or p.password is not None:
            raise ValueError
        if p.port not in {None, 80, 443} or any(ch.isspace() or ord(ch) < 32 for ch in value):
            raise ValueError
        host = p.hostname
        host = f"[{host}]" if ":" in host else host.encode("idna").decode("ascii")
        port = p.port
        netloc = f"{host}:{port}" if port and port != {"http": 80, "https": 443}[p.scheme] else host
        return p._replace(netloc=netloc, path=p.path or "/", fragment="").geturl()
    except (ValueError, TypeError) as exc:
        raise InvalidFeed("Укажите публичный адрес RSS по HTTP или HTTPS.") from exc


def public_ip(host):
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def public_host(host):
    if public_ip(host) is False:
        raise InvalidFeed("Канал должен быть доступен по публичному адресу.")


async def dns_answers(session, host, family):
    record_type = 1 if family == socket.AF_INET else 28
    try:
        async with session.get(PUBLIC_DNS_URL, params={"name": host, "type": record_type},
                               allow_redirects=False) as response:
            if response.status != 200:
                return []
            data = await response.json()
    except (TimeoutError, aiohttp.ClientError, OSError, ValueError):
        return []
    if not isinstance(data, dict) or data.get("Status") != 0:
        return []
    return [(family, record["data"]) for record in data.get("Answer", [])
            if record["type"] == record_type and public_ip(record["data"])]


class PublicResolver(AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, port, family=family, type=socket.SOCK_STREAM)
        addresses = [(af, addr[0]) for af, _, _, _, addr in infos if public_ip(addr[0])]
        domain = host.rstrip(".").lower()
        local_domain = any(domain == suffix or domain.endswith("." + suffix) for suffix in LOCAL_DNS_SUFFIXES)
        if not addresses and public_ip(domain) is None and "." in domain and not local_domain:
            # A local DNS service may return a synthetic address for a public domain.
            families = (socket.AF_INET, socket.AF_INET6) if family == socket.AF_UNSPEC else (family,)
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as session:
                answers = await asyncio.gather(*(dns_answers(session, domain, af) for af in families))
            addresses = [address for answer in answers for address in answer]
        if not addresses:
            raise InvalidFeed("DNS вернул локальный или служебный адрес. Проверьте настройки DNS или VPN и повторите попытку.")
        return [{"hostname": host, "host": ip, "port": port, "family": af,
                 "proto": socket.IPPROTO_TCP, "flags": socket.AI_NUMERICHOST}
                for af, ip in dict.fromkeys(addresses)]

    async def close(self):
        pass


async def download(session, url, headers):
    for _ in range(6):
        url = web_url(url)
        public_host(urlsplit(url).hostname)
        async with session.get(url, headers=headers, allow_redirects=False) as response:
            if response.status in {301, 302, 303, 307, 308} and response.headers.get("Location"):
                url = urljoin(url, response.headers["Location"])
                headers = {}
                continue
            if response.status == 304:
                return None, url, response.headers
            if response.status != 200:
                message = f"Источник ответил HTTP {response.status}."
                if response.status in {408, 425, 429} or response.status >= 500:
                    raise UnavailableFeed(message)
                raise InvalidFeed(message)
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > MAX_BYTES:
                    raise InvalidFeed("RSS больше 5 МБ.")
            return bytes(data), url, response.headers
    raise InvalidFeed("Слишком много перенаправлений.")


def parse_feed(raw, base=""):
    try:
        root = fromstring(raw)
    except (XML.ParseError, DefusedXmlException) as exc:
        raise InvalidFeed("Не удалось прочитать RSS или Atom. Проверьте ссылку на ленту.") from exc
    kind = root.tag.rsplit("}", 1)[-1].lower()
    children = {child.tag.rsplit("}", 1)[-1] for child in root}
    if kind not in {"rss", "rdf", "feed"}:
        raise InvalidFeed("По этому адресу нет RSS или Atom. Укажите ссылку на ленту.")
    if kind in {"rss", "rdf"} and "channel" not in children:
        raise InvalidFeed("В RSS отсутствует обязательный блок канала.")
    if kind == "feed" and not children.intersection({"title", "id", "updated", "modified", "entry"}):
        raise InvalidFeed("В Atom отсутствует описание канала.")
    result = feedparser.parse(raw, response_headers={"content-location": base})
    articles = []
    for entry in result.entries[:300]:
        title = text_value(entry.get("title", ""), entry.get("title_detail", {}), 400)
        if not title:
            continue
        detail = entry.get("summary_detail", {})
        summary = entry.get("summary", "")
        if not summary and entry.get("content"):
            detail = entry.content[0]
            summary = detail.get("value", "")
        body = text_value(summary, detail, 8000)
        try:
            link = web_url(urljoin(base, entry.get("link", ""))) if entry.get("link") else ""
        except ValueError:
            link = ""
        date = entry.get("published_parsed") or entry.get("updated_parsed")
        try:
            stamp = datetime.fromtimestamp(timegm(date), timezone.utc).isoformat(timespec="seconds") if date else ""
        except (OverflowError, ValueError, OSError):
            stamp = ""
        guid = str(entry.get("id") or "").strip() or link
        if not guid:
            identity = json.dumps([title, body, stamp], ensure_ascii=False).encode()
            guid = CONTENT_ID_PREFIX + hashlib.sha256(identity).hexdigest()
        elif len(guid) > 1000:
            guid = "id:sha256:" + hashlib.sha256(guid.encode()).hexdigest()
        articles.append((guid, title, body, link, stamp or now()))
    title = text_value(result.feed.get("title", ""), result.feed.get("title_detail", {}), 160)
    return title, articles


def post_guid(source_id, post_id):
    return f"svodka:{source_id}:{post_id}"


def make_rss(title, posts, url=""):
    root = XML.Element("rss", version="2.0")
    channel = XML.SubElement(root, "channel")
    XML.SubElement(channel, "title").text = title
    XML.SubElement(channel, "link").text = url
    XML.SubElement(channel, "description").text = "Новости канала «Сводка»"
    for post in posts:
        item = XML.SubElement(channel, "item")
        XML.SubElement(item, "guid", isPermaLink="false").text = post_guid(post["source_id"], post["id"])
        XML.SubElement(item, "title").text = post["title"]
        description = XML.SubElement(item, "description")
        # RSS descriptions carry HTML. Escape text before the XML serializer encodes it.
        from html import escape
        description.text = escape(post["body"])
        from email.utils import format_datetime
        XML.SubElement(item, "pubDate").text = format_datetime(datetime.fromisoformat(post["published"]), usegmt=True)
    return XML.tostring(root, encoding="utf-8", xml_declaration=True)


class Aggregator:
    def __init__(self, db, interval):
        self.db = db
        self.interval = interval
        self.session = None
        self.locks = {}
        self.slots = asyncio.Semaphore(6)
        self.retry = {}

    async def open(self):
        self.session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(resolver=PublicResolver(), limit=8),
            timeout=aiohttp.ClientTimeout(total=10), trust_env=False,
            headers={"User-Agent": "Svodka RSS Reader/1.0", "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"},
        )
        with self.db.connect() as conn:
            conn.execute("INSERT OR IGNORE INTO sources(url,title,kind) VALUES('demo','Учебная лента','demo')")
            source = conn.execute("SELECT id FROM sources WHERE url='demo'").fetchone()[0]
            if not conn.execute("SELECT 1 FROM posts WHERE source_id=?", (source,)).fetchone():
                conn.executemany("INSERT INTO posts(source_id,title,body,published) VALUES(?,?,?,?)",
                                 [(source, title, body, now()) for title, body in DEMO])
        await self.refresh(source)

    def rss(self, source, url=""):
        posts = self.db.all("SELECT * FROM posts WHERE source_id=? ORDER BY id DESC LIMIT 300", (source["id"],))
        return make_rss(source["title"], posts, url)

    async def fetch_external(self, url, headers):
        try:
            raw, final_url, response_headers = await asyncio.wait_for(download(self.session, url, headers), 14)
        except (TimeoutError, aiohttp.ClientError, OSError) as exc:
            raise UnavailableFeed("Источник недоступен или слишком долго отвечает.") from exc
        if raw is None:
            if headers:
                return None
            raise InvalidFeed("Источник не вернул RSS или Atom. Проверьте ссылку на ленту.")
        title, items = await asyncio.to_thread(parse_feed, raw, final_url)
        return DownloadedFeed(final_url, title, items, response_headers.get("ETag"), response_headers.get("Last-Modified"))

    async def subscribe(self, user_id, url):
        with self.db.connect() as conn:
            known = conn.execute("SELECT source_id FROM source_addresses WHERE url=?", (url,)).fetchone()
            if known:
                conn.execute("INSERT OR IGNORE INTO subscriptions VALUES (?,?)", (user_id, known[0]))
                return known[0]

        async with self.slots:
            feed = await self.fetch_external(url, {})
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            known = conn.execute("""SELECT source_id FROM source_addresses WHERE url IN (?,?)
                                  ORDER BY url = ? DESC LIMIT 1""", (url, feed.url, feed.url)).fetchone()
            if known:
                source_id = known[0]
            else:
                source_id = conn.execute("INSERT INTO sources(url,title,kind) VALUES (?,?,'external')",
                                         (feed.url, feed.title or urlsplit(feed.url).hostname)).lastrowid
                self.store(conn, source_id, feed)
            conn.executemany("INSERT OR IGNORE INTO source_addresses VALUES (?,?)",
                             [(url, source_id), (feed.url, source_id)])
            conn.execute("INSERT OR IGNORE INTO subscriptions VALUES (?,?)", (user_id, source_id))
        return source_id

    def store(self, conn, source_id, feed):
        for guid, title, body, link, _ in feed.items:
            if guid.startswith(CONTENT_ID_PREFIX):
                # Reuse a matching row written by older versions that used the title as the ID.
                conn.execute("""UPDATE articles SET guid=? WHERE source_id=? AND guid=? AND title=? AND body=? AND link=?
                                AND NOT EXISTS (SELECT 1 FROM articles WHERE source_id=? AND guid=?)""",
                             (guid, source_id, title, title, body, link, source_id, guid))
        conn.executemany("""INSERT INTO articles(source_id,guid,title,body,link,published)
                            VALUES (?,?,?,?,?,?) ON CONFLICT(source_id,guid) DO UPDATE SET
                            title=excluded.title, body=excluded.body, link=excluded.link
                            WHERE title!=excluded.title OR body!=excluded.body OR link!=excluded.link""",
                         [(source_id, *item) for item in reversed(feed.items)])
        checked = now()
        conn.execute("""UPDATE sources SET title=coalesce(nullif(?,''),title), etag=?, modified=?, entries=?,
                        checked=?, succeeded=?, error=NULL WHERE id=?""",
                     (feed.title, feed.etag, feed.modified, len({item[0] for item in feed.items}), checked, checked, source_id))

    async def refresh(self, source_id):
        lock = self.locks.setdefault(source_id, asyncio.Lock())
        async with lock, self.slots:
            source = self.db.one("SELECT * FROM sources WHERE id=?", (source_id,))
            if not source:
                return
            try:
                if source["kind"] == "external":
                    headers = {}
                    if source["entries"] is not None:
                        headers = {key: source[col] for key, col in
                                   [("If-None-Match", "etag"), ("If-Modified-Since", "modified")] if source[col]}
                    feed = await self.fetch_external(source["url"], headers)
                else:
                    title, items = await asyncio.to_thread(parse_feed, self.rss(source))
                    feed = DownloadedFeed("", title, items, None, None)
                if feed:
                    with self.db.connect() as conn:
                        self.store(conn, source_id, feed)
                        if source["kind"] == "external":
                            conn.execute("INSERT OR IGNORE INTO source_addresses VALUES (?,?)", (feed.url, source_id))
                else:
                    checked = now()
                    self.db.execute("UPDATE sources SET checked=?, succeeded=?, error=NULL WHERE id=?",
                                    (checked, checked, source_id))
                self.retry.pop(source_id, None)
            except Exception as exc:
                if isinstance(exc, (InvalidFeed, UnavailableFeed)):
                    error = str(exc)
                else:
                    error = "Не удалось прочитать RSS или Atom."
                if isinstance(exc, UnavailableFeed):
                    attempts = min(self.retry.get(source_id, (0, 0))[0] + 1, 6)
                    delay = min(self.interval * 2**attempts, max(self.interval, 900))
                    self.retry[source_id] = attempts, time.monotonic() + delay
                else:
                    self.retry.pop(source_id, None)
                logger.info("RSS %s: %s", source_id, type(exc).__name__)
                self.db.execute("UPDATE sources SET checked=?, error=? WHERE id=?", (now(), error, source_id))

    async def run(self):
        while True:
            sources = self.db.all("SELECT DISTINCT s.id FROM sources s JOIN subscriptions u ON u.source_id=s.id WHERE s.kind='external'")
            current = time.monotonic()
            sources = [source for source in sources if self.retry.get(source["id"], (0, 0))[1] <= current]
            for i in range(0, len(sources), 12):
                await asyncio.gather(*(self.refresh(s["id"]) for s in sources[i:i + 12]))
            await asyncio.sleep(self.interval)
