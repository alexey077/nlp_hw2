import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, login TEXT NOT NULL UNIQUE,
    password TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY, url TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('external', 'demo', 'personal')),
    owner INTEGER REFERENCES users(id), etag TEXT, modified TEXT,
    checked TEXT, error TEXT, entries INTEGER, succeeded TEXT, revision INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS source_addresses (
    url TEXT PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS subscriptions (
    user_id INTEGER NOT NULL REFERENCES users(id), source_id INTEGER NOT NULL REFERENCES sources(id),
    PRIMARY KEY (user_id, source_id)
);
CREATE TABLE IF NOT EXISTS articles (
    id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES sources(id),
    guid TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, link TEXT NOT NULL,
    published TEXT NOT NULL, UNIQUE (source_id, guid)
);
CREATE INDEX IF NOT EXISTS article_feed ON articles(source_id, published DESC, id DESC);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES sources(id),
    title TEXT NOT NULL, body TEXT NOT NULL, published TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
    title TEXT NOT NULL, kind TEXT NOT NULL, terms TEXT NOT NULL, excludes TEXT NOT NULL,
    mode TEXT NOT NULL, topic TEXT NOT NULL, threshold REAL NOT NULL, enabled INTEGER NOT NULL,
    exclude_topic TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS user_rules ON rules(user_id, id);
CREATE TABLE IF NOT EXISTS vectors (key TEXT PRIMARY KEY, value BLOB NOT NULL);
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(sources)")}
            if "entries" not in columns:
                conn.execute("ALTER TABLE sources ADD COLUMN entries INTEGER")
            if "succeeded" not in columns:
                conn.execute("ALTER TABLE sources ADD COLUMN succeeded TEXT")
                conn.execute("UPDATE sources SET succeeded=checked WHERE entries IS NOT NULL AND error IS NULL")
            if "revision" not in columns:
                conn.execute("ALTER TABLE sources ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
            for event, row in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
                conn.execute(f"""CREATE TRIGGER IF NOT EXISTS source_revision_{event.lower()}
                    AFTER {event} ON articles BEGIN
                      UPDATE sources SET revision=revision+1 WHERE id={row}.source_id;
                    END""")
            if "exclude_topic" not in {row[1] for row in conn.execute("PRAGMA table_info(rules)")}:
                conn.execute("ALTER TABLE rules ADD COLUMN exclude_topic TEXT NOT NULL DEFAULT ''")
            conn.execute("""INSERT OR IGNORE INTO source_addresses(url,source_id)
                            SELECT url,id FROM sources WHERE kind='external'""")

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def all(self, query, params=()):
        with self.connect() as conn:
            return [dict(row) for row in conn.execute(query, params)]

    def one(self, query, params=()):
        with self.connect() as conn:
            row = conn.execute(query, params).fetchone()
            return dict(row) if row else None

    def execute(self, query, params=()):
        with self.connect() as conn:
            return conn.execute(query, params).rowcount


def decode_rule(row):
    return {**row, "terms": json.loads(row["terms"]), "excludes": json.loads(row["excludes"]),
            "enabled": bool(row["enabled"])}
