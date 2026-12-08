import asyncio
import ipaddress
import logging
import socket
from calendar import timegm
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
DEMO = [
    ("Новый веломаршрут откроют вдоль реки", "Проект соединит два района защищённой полосой для велосипедистов. Часть пути пройдёт через набережную."),
    ("Врачи испытали метод диагностики по снимкам", "Алгоритм машинного обучения помогает рентгенологам находить ранние признаки заболеваний на изображениях."),
    ("Дворовая команда вышла в финал турнира", "В полуфинале юные футболисты забили решающий гол в дополнительное время."),
    ("В библиотеке откроется выставка городской фотографии", "Организаторы собрали архивные снимки и современные работы о жизни города."),
    ("Школы получили комплект для занятий робототехникой", "На уроках старшеклассники будут собирать и программировать роботов."),
    ("Орнитологи начали весенний учёт птиц", "Волонтёры отмечают перелётные виды и собирают данные о местах гнездования."),
]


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
        return p._replace(fragment="").geturl()
    except (ValueError, TypeError) as exc:
        raise ValueError("Укажите публичный адрес RSS по HTTP или HTTPS.") from exc


def public_host(host):
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise ValueError("Канал должен быть доступен по публичному адресу.")


class PublicResolver(AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, port, family=family, type=socket.SOCK_STREAM)
        results = []
        for af, _, proto, _, addr in infos:
            public_host(addr[0])
            results.append({"hostname": host, "host": addr[0], "port": port,
                            "family": af, "proto": proto, "flags": socket.AI_NUMERICHOST})
        return results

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
                raise ValueError(f"Источник ответил HTTP {response.status}.")
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > MAX_BYTES:
                    raise ValueError("RSS больше 5 МБ.")
            return bytes(data), url, response.headers
    raise ValueError("Слишком много перенаправлений.")


def parse_feed(raw, base=""):
    root = fromstring(raw)
    if root.tag.rsplit("}", 1)[-1].lower() not in {"rss", "rdf", "feed"}:
        raise ValueError("По этому адресу нет RSS или Atom. Укажите ссылку на ленту.")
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
            stamp = datetime.fromtimestamp(timegm(date), timezone.utc).isoformat(timespec="seconds") if date else now()
        except (OverflowError, ValueError, OSError):
            stamp = now()
        guid = str(entry.get("id") or link or title)[:1000]
        articles.append((guid, title, body, link, stamp))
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
                    raw, url, response_headers = await asyncio.wait_for(download(self.session, source["url"], headers), 14)
                else:
                    raw, url, response_headers = self.rss(source), "", {}
                if raw is not None:
                    title, items = await asyncio.to_thread(parse_feed, raw, url)
                    with self.db.connect() as conn:
                        conn.executemany("""INSERT INTO articles(source_id,guid,title,body,link,published)
                            VALUES (?,?,?,?,?,?) ON CONFLICT(source_id,guid) DO UPDATE SET
                            title=excluded.title, body=excluded.body, link=excluded.link""",
                                         [(source_id, *item) for item in reversed(items)])
                        conn.execute("UPDATE sources SET title=?, etag=?, modified=?, entries=?, checked=?, error=NULL WHERE id=?",
                                     (title or source["title"], response_headers.get("ETag"),
                                      response_headers.get("Last-Modified"), len({item[0] for item in items}), now(), source_id))
                else:
                    self.db.execute("UPDATE sources SET checked=?, error=NULL WHERE id=?", (now(), source_id))
            except Exception as exc:
                if isinstance(exc, (TimeoutError, aiohttp.ClientError, OSError)):
                    error = "Источник недоступен или слишком долго отвечает."
                elif isinstance(exc, (XML.ParseError, DefusedXmlException)):
                    error = "Не удалось прочитать RSS или Atom. Проверьте ссылку на ленту."
                elif isinstance(exc, ValueError):
                    error = str(exc)
                else:
                    error = "Не удалось прочитать RSS или Atom."
                logger.info("RSS %s: %s", source_id, type(exc).__name__)
                self.db.execute("UPDATE sources SET checked=?, error=? WHERE id=?", (now(), error, source_id))

    async def run(self):
        while True:
            sources = self.db.all("SELECT DISTINCT s.id FROM sources s JOIN subscriptions u ON u.source_id=s.id WHERE s.kind='external'")
            for i in range(0, len(sources), 12):
                await asyncio.gather(*(self.refresh(s["id"]) for s in sources[i:i + 12]))
            await asyncio.sleep(self.interval)
