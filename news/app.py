import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from .db import Database, decode_rule, now
from .engine import Semantics, locate, matching_feed, model_directory, preview_rule, tokens
from .feeds import Aggregator, InvalidFeed, UnavailableFeed, post_guid, web_url

STATIC = Path(__file__).parent / "static"
COOKIE = "svodka_session"
SESSION_AGE = 7 * 86400


class Input(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)


class Credentials(BaseModel):
    name: str = Field(min_length=2, max_length=40)
    password: str = Field(min_length=6, max_length=200)


class SourceInput(Input):
    url: str = Field(min_length=1, max_length=2048)


class PostInput(Input):
    title: str = Field(min_length=3, max_length=300)
    body: str = Field(min_length=3, max_length=8000)


class RuleInput(Input):
    title: str = Field(min_length=2, max_length=70)
    kind: str = Field(pattern="^(keyword|semantic|hybrid)$")
    terms: list[str] = Field(default_factory=list, max_length=24)
    excludes: list[str] = Field(default_factory=list, max_length=24)
    mode: str = Field(default="any", pattern="^(any|all)$")
    topic: str = Field(default="", max_length=400)
    exclude_topic: str = Field(default="", max_length=400)
    threshold: float = Field(default=0.82, ge=0.50, le=0.99)
    enabled: bool = True


class PreviewInput(RuleInput):
    title: str = Field(default="Предпросмотр", min_length=2, max_length=70)
    source_id: int | None = Field(default=None, ge=1, le=2**63 - 1)


def secret_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def password_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000).hex()


def make_session(db, response, user_id, secure):
    token = secrets.token_urlsafe(32)
    with db.connect() as conn:
        conn.execute("DELETE FROM sessions WHERE expires<?", (int(time.time()),))
        conn.execute("INSERT INTO sessions VALUES(?,?,?)", (secret_hash(token), user_id, int(time.time()) + SESSION_AGE))
    response.set_cookie(COOKIE, token, max_age=SESSION_AGE, httponly=True, samesite="strict", secure=secure)


def invalid_field(field, message):
    return HTTPException(422, [{"loc": ["body", field], "msg": message, "type": "value_error"}])


def normalized_rule(data):
    def clean(values, field):
        terms = list(dict.fromkeys(value.strip().casefold() for value in values if value.strip()))
        if any(len(term) > 100 or not tokens(term) for term in terms):
            raise invalid_field(field, "Добавьте слова или фразы длиной до 100 символов.")
        return terms

    terms = clean(data.terms, "terms")
    excludes = clean(data.excludes, "excludes")
    if data.kind != "semantic":
        if not terms:
            raise invalid_field("terms", "Добавьте хотя бы одно ключевое слово.")
        blocked = [term for term in terms if locate(excludes, {"term": tokens(term)})]
        if blocked and (data.mode == "all" or len(blocked) == len(terms)):
            conflicts = ", ".join(f"«{term}»" for term in blocked)
            raise invalid_field("excludes", f"Исключения блокируют совпадения по словам {conflicts}. Уточните условия параметра.")
    exclude_topic = ""
    if data.kind != "keyword":
        if len(data.topic) < 3 or not tokens(data.topic):
            raise invalid_field("topic", "Опишите тему словами или одной фразой.")
        exclude_topic = data.exclude_topic
        if exclude_topic and exclude_topic.casefold() == data.topic.casefold():
            raise invalid_field("exclude_topic", "Укажите другую тему для исключения.")
    return {**data.model_dump(exclude={"source_id"}), "terms": terms, "excludes": excludes, "exclude_topic": exclude_topic}


def rule_values(data):
    rule = normalized_rule(data)
    return (rule["title"], rule["kind"], json.dumps(rule["terms"]), json.dumps(rule["excludes"]),
            rule["mode"], rule["topic"], rule["threshold"], int(rule["enabled"]), rule["exclude_topic"])


def create_app(data_dir=None, interval=None):
    directory = Path(data_dir or os.environ.get("NEWS_DATA", "data"))
    refresh_interval = interval or max(5, int(os.environ.get("NEWS_POLL_SECONDS", "25")))
    db = Database(directory / "news.sqlite3")
    semantic = Semantics(db, model_directory(directory))
    aggregator = Aggregator(db, refresh_interval)
    feed_slots = asyncio.Semaphore(2)

    @asynccontextmanager
    async def lifespan(app):
        await aggregator.open()
        tasks = [asyncio.create_task(aggregator.run())]
        if os.environ.get("NEWS_SEMANTIC", "1") != "0":
            tasks.append(asyncio.create_task(asyncio.to_thread(semantic.load)))
        else:
            semantic.status = "unavailable"
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await aggregator.session.close()

    app = FastAPI(title="Сводка", lifespan=lifespan)
    app.state.db = db
    app.state.aggregator = aggregator
    app.state.semantic = semantic
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/", include_in_schema=False)
    def home():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.middleware("http")
    async def request_policy(request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if origin and urlsplit(origin).netloc != request.headers.get("host"):
                return Response(status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.url.path.startswith("/api/") and "cache-control" not in response.headers:
            response.headers["Cache-Control"] = "no-store"
        return response

    def get_user(request: Request):
        token = request.cookies.get(COOKIE)
        row = db.one("""SELECT u.id,u.name FROM users u JOIN sessions s ON s.user_id=u.id
                         WHERE s.token=? AND s.expires>?""", (secret_hash(token), int(time.time()))) if token else None
        if not row:
            raise HTTPException(401, "Войдите в профиль.")
        return row

    def get_personal(user_id):
        return db.one("SELECT * FROM sources WHERE owner=? AND kind='personal'", (user_id,))

    def is_subscribed(user_id, source_id):
        return db.one("SELECT 1 FROM subscriptions WHERE user_id=? AND source_id=?", (user_id, source_id)) is not None

    def check_subscription(user_id, source_id):
        if source_id is not None and not is_subscribed(user_id, source_id):
            raise HTTPException(404, "Источник не найден в ваших подписках.")

    def subscribed_articles(conn, user_id, source_id, article_id=None, limit=600):
        rows = conn.execute("""SELECT a.*, s.title AS source FROM articles a JOIN sources s ON s.id=a.source_id
                         JOIN subscriptions u ON u.source_id=s.id WHERE u.user_id=?
                         AND (? IS NULL OR a.source_id=?) AND (? IS NULL OR a.id=?)
                         ORDER BY a.published DESC,a.id DESC LIMIT ?""",
                      (user_id, source_id, source_id, article_id, article_id, limit))
        return [dict(row) for row in rows]

    def active_rules(conn, user_id):
        rows = conn.execute("SELECT * FROM rules WHERE user_id=? AND enabled=1 ORDER BY id", (user_id,))
        return [decode_rule(dict(row)) for row in rows]

    async def filter_articles(articles, rules, status):
        async with feed_slots:
            available = rules if status == "ready" else [rule for rule in rules if rule["kind"] == "keyword"]
            return await asyncio.to_thread(matching_feed, articles, available, semantic)

    @app.get("/api/me")
    def me(user=Depends(get_user)):
        return user

    @app.post("/api/register", status_code=201)
    def register(data: Credentials, response: Response, request: Request):
        name = data.name.strip()
        if len(name) < 2 or not re.fullmatch(r"[\w .-]+", name):
            raise HTTPException(422, "Введите имя из букв, цифр, пробелов, точек или дефисов.")
        salt = secrets.token_bytes(16)
        hashed = f"{salt.hex()}:{password_hash(data.password, salt)}"
        try:
            with db.connect() as conn:
                user_id = conn.execute("INSERT INTO users(name,login,password) VALUES(?,?,?)",
                                       (name, name.casefold(), hashed)).lastrowid
                personal_id = conn.execute("INSERT INTO sources(url,title,kind,owner) VALUES(?,?,'personal',?)",
                                           (secrets.token_urlsafe(24), f"Тестовый канал · {name}", user_id)).lastrowid
                conn.execute("INSERT INTO subscriptions SELECT ?,id FROM sources WHERE kind='demo' OR id=?",
                             (user_id, personal_id))
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "Это имя уже занято.") from exc
        make_session(db, response, user_id, request.url.scheme == "https")
        return {"id": user_id, "name": name}

    @app.post("/api/login")
    def login(data: Credentials, response: Response, request: Request):
        row = db.one("SELECT * FROM users WHERE login=?", (data.name.strip().casefold(),))
        salt, expected = row["password"].split(":") if row else ("00" * 16, "0" * 64)
        if not hmac.compare_digest(password_hash(data.password, bytes.fromhex(salt)), expected) or not row:
            raise HTTPException(401, "Неверное имя или пароль.")
        make_session(db, response, row["id"], request.url.scheme == "https")
        return {"id": row["id"], "name": row["name"]}

    @app.post("/api/logout", status_code=204)
    def logout(request: Request, response: Response):
        if (token := request.cookies.get(COOKIE)):
            db.execute("DELETE FROM sessions WHERE token=?", (secret_hash(token),))
        response.delete_cookie(COOKIE)

    def subscribed_sources(user_id, source_id=None):
        return db.all("""SELECT s.id,s.kind,s.title,s.checked,s.succeeded,s.error,s.entries,
                         CASE WHEN s.kind='external' THEN s.url END AS url,
                         (SELECT count(*) FROM articles a WHERE a.source_id=s.id) AS articles
                         FROM sources s JOIN subscriptions u ON u.source_id=s.id
                         WHERE u.user_id=? AND (? IS NULL OR s.id=?) ORDER BY s.id""",
                      (user_id, source_id, source_id))

    @app.get("/api/sources")
    def sources(preview: bool = False, user=Depends(get_user)):
        rows = subscribed_sources(user["id"])
        if preview:
            for row in rows:
                row["preview"] = db.all("""SELECT title,link FROM articles WHERE source_id=?
                                          ORDER BY published DESC,id DESC LIMIT 3""", (row["id"],))
        return rows

    @app.post("/api/sources", status_code=201)
    async def add_source(data: SourceInput, request: Request, user=Depends(get_user)):
        try:
            url = web_url(data.url)
        except InvalidFeed as exc:
            raise invalid_field("url", str(exc)) from exc
        parts = urlsplit(url)
        if parts.netloc == request.url.netloc and parts.path.startswith("/rss/"):
            source = db.one("SELECT id FROM sources WHERE kind='personal' AND url=?",
                            (parts.path.removeprefix("/rss/"),))
            if not source or source["id"] != get_personal(user["id"])["id"]:
                raise HTTPException(422, "Тестовый канал доступен в профиле его владельца.")
            source_id = source["id"]
            db.execute("INSERT OR IGNORE INTO subscriptions VALUES(?,?)", (user["id"], source_id))
            await aggregator.refresh(source_id)
        else:
            try:
                source_id = await aggregator.subscribe(user["id"], url)
            except InvalidFeed as exc:
                raise invalid_field("url", str(exc)) from exc
            except UnavailableFeed as exc:
                raise HTTPException(503, f"{exc} Повторите попытку позже.") from exc
        rows = subscribed_sources(user["id"], source_id)
        if not rows:
            raise HTTPException(404, "Подписка уже удалена.")
        return rows[0]

    @app.post("/api/sources/{source_id}/refresh")
    async def refresh_source(source_id: int, user=Depends(get_user)):
        if not subscribed_sources(user["id"], source_id):
            raise HTTPException(404, "Источник не найден в ваших подписках.")
        await aggregator.refresh(source_id)
        rows = subscribed_sources(user["id"], source_id)
        if not rows:
            raise HTTPException(404, "Подписка уже удалена.")
        return rows[0]

    @app.delete("/api/sources/{source_id}", status_code=204)
    def remove_source(source_id: int, user=Depends(get_user)):
        db.execute("DELETE FROM subscriptions WHERE user_id=? AND source_id=?", (user["id"], source_id))

    @app.post("/api/refresh")
    async def refresh(user=Depends(get_user)):
        ids = db.all("SELECT source_id FROM subscriptions WHERE user_id=?", (user["id"],))
        for i in range(0, len(ids), 12):
            await asyncio.gather(*(aggregator.refresh(row["source_id"]) for row in ids[i:i + 12]))
        return {"checked": now()}

    @app.get("/api/rules")
    def rules(user=Depends(get_user)):
        return [decode_rule(row) for row in db.all("SELECT * FROM rules WHERE user_id=? ORDER BY id", (user["id"],))]

    @app.post("/api/rules/preview")
    async def preview(data: PreviewInput, user=Depends(get_user)):
        check_subscription(user["id"], data.source_id)
        rule = {"id": None, **normalized_rule(data)}
        with db.connect() as conn:
            articles = subscribed_articles(conn, user["id"], data.source_id, limit=60)
        async with feed_slots:
            status = semantic.status
            if rule["kind"] != "keyword" and status != "ready":
                return {"semantic": status, "checked": 0, "matched": 0, "accepted": [], "rejected": []}
            result = await asyncio.to_thread(preview_rule, articles, rule, semantic)
        return {"semantic": status, **result}

    @app.post("/api/rules", status_code=201)
    def create_rule(data: RuleInput, user=Depends(get_user)):
        values = rule_values(data)
        with db.connect() as conn:
            rule_id = conn.execute("""INSERT INTO rules(user_id,title,kind,terms,excludes,mode,topic,threshold,enabled,exclude_topic)
                                      VALUES(?,?,?,?,?,?,?,?,?,?)""", (user["id"], *values)).lastrowid
        return {"id": rule_id}

    @app.put("/api/rules/{rule_id}")
    def update_rule(rule_id: int, data: RuleInput, user=Depends(get_user)):
        count = db.execute("""UPDATE rules SET title=?,kind=?,terms=?,excludes=?,mode=?,topic=?,threshold=?,enabled=?,exclude_topic=?
                              WHERE id=? AND user_id=?""", (*rule_values(data), rule_id, user["id"]))
        if not count:
            raise HTTPException(404, "Параметр новостей не найден.")
        return {"id": rule_id}

    @app.delete("/api/rules/{rule_id}", status_code=204)
    def delete_rule(rule_id: int, user=Depends(get_user)):
        db.execute("DELETE FROM rules WHERE id=? AND user_id=?", (rule_id, user["id"]))

    @app.get("/api/feed")
    async def user_feed(request: Request, response: Response,
                        source_id: int | None = Query(None, ge=1, le=2**63 - 1),
                        article_id: int | None = Query(None, ge=1, le=2**63 - 1),
                        rule_id: int | None = Query(None, ge=1, le=2**63 - 1), user=Depends(get_user)):
        status = semantic.status
        with db.connect() as conn:
            conn.execute("BEGIN")
            sources = [tuple(row) for row in conn.execute(
                """SELECT s.id,s.title,s.revision FROM sources s JOIN subscriptions u ON s.id=u.source_id
                   WHERE u.user_id=? AND (? IS NULL OR s.id=?) ORDER BY s.id""", (user["id"], source_id, source_id))]
            if source_id is not None and not sources:
                raise HTTPException(404, "Источник не найден в ваших подписках.")
            active = active_rules(conn, user["id"])
            applied = active if rule_id is None else [rule for rule in active if rule["id"] == rule_id]
            if rule_id is not None and not applied:
                raise HTTPException(404, "Параметр новостей недоступен в вашей ленте.")
            version = json.dumps([user["id"], article_id, rule_id, status, sources, active])
            etag = f'"{secret_hash(version)}"'
            headers = {"ETag": etag, "Cache-Control": "private, no-cache", "Vary": "Cookie"}
            if request.headers.get("if-none-match") == etag:
                return Response(status_code=304, headers=headers)
            articles = subscribed_articles(conn, user["id"], source_id, article_id) if applied else []
        response.headers.update(headers)
        matched = await filter_articles(articles, applied, status)
        return {"articles": matched, "semantic": status, "active_rules": len(applied),
                "active_topics": sum(rule["kind"] != "keyword" for rule in applied), "scanned": len(articles),
                "rules": [{"id": rule["id"], "title": rule["title"]} for rule in active]}

    @app.get("/api/test-channel")
    def test_channel(request: Request, user=Depends(get_user)):
        source = get_personal(user["id"])
        return {"source_id": source["id"], "url": str(request.url_for("personal_rss", slug=source["url"])),
                "subscribed": is_subscribed(user["id"], source["id"]),
                "posts": db.all("SELECT id,title,body,published FROM posts WHERE source_id=? ORDER BY id DESC LIMIT 30",
                                (source["id"],))}

    @app.post("/api/test-channel/posts", status_code=201)
    async def publish(data: PostInput, user=Depends(get_user)):
        if any(re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", field) for field in (data.title, data.body)):
            raise HTTPException(422, "В тексте есть недопустимые символы.")
        source = get_personal(user["id"])
        with db.connect() as conn:
            post_id = conn.execute("INSERT INTO posts(source_id,title,body,published) VALUES(?,?,?,?)",
                                   (source["id"], data.title, data.body, now())).lastrowid
        await aggregator.refresh(source["id"])
        outcome = {"id": post_id, "source_id": source["id"]}
        if not is_subscribed(user["id"], source["id"]):
            return {**outcome, "result": "unsubscribed"}
        article = db.one("SELECT * FROM articles WHERE source_id=? AND guid=?",
                         (source["id"], post_guid(source["id"], post_id)))
        if not article:
            return {**outcome, "result": "not_indexed"}
        with db.connect() as conn:
            active = active_rules(conn, user["id"])
        if not active:
            return {**outcome, "result": "no_rules"}
        status = semantic.status
        matched = await filter_articles([article], active, status)
        if matched:
            return {**outcome, "result": "matched", "article_id": article["id"],
                    "filters": [match["title"] for match in matched[0]["matches"]]}
        if status != "ready" and any(rule["kind"] != "keyword" for rule in active):
            return {**outcome, "result": f"semantic_{status}"}
        return {**outcome, "result": "no_match"}

    @app.get("/rss/{slug}", name="personal_rss", include_in_schema=False)
    def personal_rss(slug: str, request: Request):
        source = db.one("SELECT * FROM sources WHERE kind='personal' AND url=?", (slug,))
        if not source:
            raise HTTPException(404)
        return Response(aggregator.rss(source, str(request.url)), media_type="application/rss+xml; charset=utf-8",
                        headers={"Cache-Control": "no-store"})

    return app
