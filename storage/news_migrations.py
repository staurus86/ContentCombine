"""Миграция журнала доставки новостей.

Поддерживается только SQLite — на нём миграция и тесты. Postgres-DDL ниже
написан, но не исполнялся и не проверялся: для production нужен отдельный
Postgres-стенд. Автоматического запуска нет.

Что делает миграция:
  1. добавляет в ``news`` колонки ``updated_at`` и ``revision``;
  2. создаёт ``news_delivery`` (снимок документа на каждую вставку/правку);
  3. бэкфиллит существующие новости в порядке ``parsed_at, id``;
  4. создаёт триггеры INSERT/UPDATE.

Откат: ``rollback_sqlite`` снимает триггеры и таблицу. Колонки в ``news``
остаются (SQLite не удаляет их безопасно); для полного возврата используйте
резервную копию файла, снятую до миграции.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

JOURNAL = "news_delivery"
TRIGGER_INSERT = "news_delivery_after_insert"
TRIGGER_UPDATE = "news_delivery_after_update"

_JOURNAL_COLUMNS = {
    "seq", "news_id", "revision", "url", "title", "plain_text", "source",
    "published_at", "parsed_at", "updated_at", "created_at",
}

_TABLE_SQL = f"""
CREATE TABLE IF NOT EXISTS {JOURNAL} (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    news_id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    url TEXT,
    title TEXT,
    plain_text TEXT,
    source TEXT,
    published_at TEXT,
    parsed_at TEXT,
    updated_at TEXT,
    created_at TEXT NOT NULL
)
"""

_INDEX_SQL = (
    f"CREATE INDEX IF NOT EXISTS idx_{JOURNAL}_news ON {JOURNAL}(news_id, seq)",
    f"CREATE INDEX IF NOT EXISTS idx_{JOURNAL}_parsed ON {JOURNAL}(parsed_at, seq)",
)

_INSERT_TRIGGER_SQL = f"""
CREATE TRIGGER {TRIGGER_INSERT} AFTER INSERT ON news
BEGIN
    INSERT INTO {JOURNAL}(news_id, revision, url, title, plain_text, source,
                          published_at, parsed_at, updated_at, created_at)
    VALUES (NEW.id, COALESCE(NEW.revision, 1), NEW.url, NEW.title,
            substr(COALESCE(NEW.plain_text, ''), 1, 4000), NEW.source,
            NEW.published_at, NEW.parsed_at,
            COALESCE(NEW.updated_at, NEW.parsed_at),
            strftime('%Y-%m-%dT%H:%M:%SZ', 'now'));
END
"""

# plain_text намеренно не в списке UPDATE OF: архиватор обнуляет текст старых
# новостей, и это не должно выглядеть как новая редакция для Завода.
_UPDATE_TRIGGER_SQL = f"""
CREATE TRIGGER {TRIGGER_UPDATE} AFTER UPDATE OF revision, updated_at, title, url ON news
WHEN COALESCE(NEW.revision, 1) <> COALESCE(OLD.revision, 1)
  OR COALESCE(NEW.updated_at, '') <> COALESCE(OLD.updated_at, '')
  OR COALESCE(NEW.title, '') <> COALESCE(OLD.title, '')
  OR COALESCE(NEW.url, '') <> COALESCE(OLD.url, '')
BEGIN
    INSERT INTO {JOURNAL}(news_id, revision, url, title, plain_text, source,
                          published_at, parsed_at, updated_at, created_at)
    VALUES (NEW.id, COALESCE(NEW.revision, 1), NEW.url, NEW.title,
            substr(COALESCE(NEW.plain_text, ''), 1, 4000), NEW.source,
            NEW.published_at, NEW.parsed_at,
            COALESCE(NEW.updated_at, NEW.parsed_at),
            strftime('%Y-%m-%dT%H:%M:%SZ', 'now'));
END
"""

_BACKFILL_SQL = f"""
INSERT INTO {JOURNAL}(news_id, revision, url, title, plain_text, source,
                      published_at, parsed_at, updated_at, created_at)
SELECT n.id, COALESCE(n.revision, 1), n.url, n.title,
       substr(COALESCE(n.plain_text, ''), 1, 4000), n.source,
       n.published_at, n.parsed_at,
       COALESCE(n.updated_at, n.parsed_at),
       strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
FROM news n
WHERE NOT EXISTS (SELECT 1 FROM {JOURNAL} d WHERE d.news_id = n.id)
ORDER BY n.parsed_at ASC, n.id ASC
"""


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in con.execute(f"PRAGMA table_info({table})").fetchall()}


def _table_exists(con: sqlite3.Connection, table: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def migrate_sqlite(path: str | Path) -> dict[str, Any]:
    """Применяет миграцию к SQLite-файлу. Вызывать при остановленных писателях."""
    db_path = Path(path)
    if not db_path.exists():
        raise FileNotFoundError(f"нет файла БД: {db_path}")
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        if not _table_exists(con, "news"):
            raise RuntimeError("в БД нет таблицы news")
        columns_before = _columns(con, "news")
        journal_before = 0
        if _table_exists(con, JOURNAL):
            journal_columns = _columns(con, JOURNAL)
            if not _JOURNAL_COLUMNS <= journal_columns:
                raise RuntimeError(
                    "несовместимая схема news_delivery: нет колонок "
                    + ", ".join(sorted(_JOURNAL_COLUMNS - journal_columns))
                    + "; пересоздайте таблицу на тестовой БД"
                )
            journal_before = con.execute(f"SELECT COUNT(*) FROM {JOURNAL}").fetchone()[0]

        con.execute("BEGIN IMMEDIATE")
        try:
            if "updated_at" not in columns_before:
                con.execute("ALTER TABLE news ADD COLUMN updated_at TEXT")
            if "revision" not in columns_before:
                con.execute("ALTER TABLE news ADD COLUMN revision INTEGER DEFAULT 1")
            con.execute(_TABLE_SQL)
            for sql in _INDEX_SQL:
                con.execute(sql)
            con.execute(_BACKFILL_SQL)
            con.execute(f"DROP TRIGGER IF EXISTS {TRIGGER_INSERT}")
            con.execute(f"DROP TRIGGER IF EXISTS {TRIGGER_UPDATE}")
            con.execute(_INSERT_TRIGGER_SQL)
            con.execute(_UPDATE_TRIGGER_SQL)
            con.commit()
        except Exception:
            con.rollback()
            raise

        news_count = con.execute("SELECT COUNT(*) FROM news").fetchone()[0]
        journal_after = con.execute(f"SELECT COUNT(*) FROM {JOURNAL}").fetchone()[0]
        triggers = [
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND name IN (?, ?) ORDER BY name",
                (TRIGGER_INSERT, TRIGGER_UPDATE),
            ).fetchall()
        ]
        return {
            "engine": "sqlite",
            "path": str(db_path),
            "news": news_count,
            "journal_before": journal_before,
            "journal_after": journal_after,
            "backfilled": journal_after - journal_before,
            "columns_added": [c for c in ("updated_at", "revision") if c not in columns_before],
            "triggers": triggers,
        }
    finally:
        con.close()


def status_sqlite(path: str | Path) -> dict[str, Any]:
    db_path = Path(path)
    if not db_path.exists():
        return {"exists": False, "path": str(db_path)}
    con = sqlite3.connect(db_path)
    try:
        has_news = _table_exists(con, "news")
        has_journal = _table_exists(con, JOURNAL)
        columns = sorted(_columns(con, "news")) if has_news else []
        triggers = [
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND name IN (?, ?) ORDER BY name",
                (TRIGGER_INSERT, TRIGGER_UPDATE),
            ).fetchall()
        ]
        news_rows = con.execute("SELECT COUNT(*) FROM news").fetchone()[0] if has_news else 0
        journal_columns = sorted(_columns(con, JOURNAL)) if has_journal else []
        journal_rows = (
            con.execute(f"SELECT COUNT(*) FROM {JOURNAL}").fetchone()[0] if has_journal else 0
        )
        max_seq = (
            con.execute(f"SELECT COALESCE(MAX(seq), 0) FROM {JOURNAL}").fetchone()[0]
            if has_journal else 0
        )
        return {
            "exists": True,
            "path": str(db_path),
            "news": news_rows,
            "journal": journal_rows,
            "max_seq": max_seq,
            "journal_table": has_journal,
            "columns": columns,
            "journal_columns": journal_columns,
            "triggers": triggers,
            "ready": bool(
                has_journal
                and len(triggers) == 2
                and "updated_at" in columns
                and "revision" in columns
                and _JOURNAL_COLUMNS <= set(journal_columns)
            ),
        }
    finally:
        con.close()


def rollback_sqlite(path: str | Path) -> dict[str, Any]:
    """Снимает триггеры и таблицу журнала. Колонки news остаются."""
    db_path = Path(path)
    if not db_path.exists():
        raise FileNotFoundError(f"нет файла БД: {db_path}")
    con = sqlite3.connect(db_path)
    try:
        con.execute("BEGIN IMMEDIATE")
        try:
            con.execute(f"DROP TRIGGER IF EXISTS {TRIGGER_INSERT}")
            con.execute(f"DROP TRIGGER IF EXISTS {TRIGGER_UPDATE}")
            con.execute(f"DROP TABLE IF EXISTS {JOURNAL}")
            con.commit()
        except Exception:
            con.rollback()
            raise
        return {"engine": "sqlite", "path": str(db_path), "rolled_back": True,
                "note": "колонки updated_at/revision в news оставлены; полный откат — из резервной копии"}
    finally:
        con.close()


def postgres_ddl() -> str:
    """DDL для Postgres. Написан, но не исполнялся и не тестировался."""
    return f"""
-- Postgres: не применять без отдельного тестового Postgres и резервной копии.
ALTER TABLE news ADD COLUMN IF NOT EXISTS updated_at TEXT;
ALTER TABLE news ADD COLUMN IF NOT EXISTS revision INTEGER DEFAULT 1;

CREATE TABLE IF NOT EXISTS {JOURNAL} (
    seq BIGSERIAL PRIMARY KEY,
    news_id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    url TEXT,
    title TEXT,
    plain_text TEXT,
    source TEXT,
    published_at TEXT,
    parsed_at TEXT,
    updated_at TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_{JOURNAL}_news ON {JOURNAL}(news_id, seq);
CREATE INDEX IF NOT EXISTS idx_{JOURNAL}_parsed ON {JOURNAL}(parsed_at, seq);

CREATE OR REPLACE FUNCTION news_delivery_record() RETURNS trigger AS $$
BEGIN
    -- BIGSERIAL не гарантирует порядок коммитов: транзакция с seq=102 может
    -- закоммититься раньше seq=101, и курсор 102 перепрыгнет 101. Блокировка
    -- сериализует вставки журнала: следующий seq выдаётся только после
    -- коммита/отката предыдущей транзакции. Откат оставляет дыру в seq, но
    -- такая запись никогда не станет видимой — курсор её не теряет.
    -- Ключ — произвольная постоянная, общая для всех писателей news_delivery.
    PERFORM pg_advisory_xact_lock(7246119301);
    INSERT INTO {JOURNAL}(news_id, revision, url, title, plain_text, source,
                          published_at, parsed_at, updated_at)
    VALUES (NEW.id, COALESCE(NEW.revision, 1), NEW.url, NEW.title,
            left(COALESCE(NEW.plain_text, ''), 4000), NEW.source,
            NEW.published_at, NEW.parsed_at,
            COALESCE(NEW.updated_at, NEW.parsed_at));
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS {TRIGGER_INSERT} ON news;
CREATE TRIGGER {TRIGGER_INSERT} AFTER INSERT ON news
FOR EACH ROW EXECUTE FUNCTION news_delivery_record();

DROP TRIGGER IF EXISTS {TRIGGER_UPDATE} ON news;
CREATE TRIGGER {TRIGGER_UPDATE} AFTER UPDATE OF revision, updated_at, title, url ON news
FOR EACH ROW
WHEN (COALESCE(NEW.revision, 1) <> COALESCE(OLD.revision, 1)
   OR COALESCE(NEW.updated_at, '') <> COALESCE(OLD.updated_at, '')
   OR COALESCE(NEW.title, '') <> COALESCE(OLD.title, '')
   OR COALESCE(NEW.url, '') <> COALESCE(OLD.url, ''))
EXECUTE FUNCTION news_delivery_record();

INSERT INTO {JOURNAL}(news_id, revision, url, title, plain_text, source,
                      published_at, parsed_at, updated_at)
SELECT n.id, COALESCE(n.revision, 1), n.url, n.title,
       left(COALESCE(n.plain_text, ''), 4000), n.source,
       n.published_at, n.parsed_at,
       COALESCE(n.updated_at, n.parsed_at)
FROM news n
WHERE NOT EXISTS (SELECT 1 FROM {JOURNAL} d WHERE d.news_id = n.id)
ORDER BY n.parsed_at ASC, n.id ASC;
""".strip()
