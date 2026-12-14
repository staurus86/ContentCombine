"""Версионный журнал доставки: таблица ``news_delivery``.

Журнал хранит снимок документа на момент вставки/правки, а не ссылку на текущую
строку ``news``. Поэтому:

* правка уже доставленного документа получает новый ``seq`` и попадает в
  следующий пакет;
* повтор запроса с тем же курсором отдаёт те же снимки, даже если документ
  успели изменить ещё раз;
* удаление или архивирование текста в ``news`` не переписывает историю.

Миграция не выполняется автоматически: если таблицы нет, работает старый
``parsed_at|id``-курсор. Создание таблицы, триггеров и бэкфилл — в
``storage.news_migrations``.
"""
from __future__ import annotations

from typing import Any

from storage.database import _is_postgres

JOURNAL = "news_delivery"
JOURNAL_COLUMNS = {
    "seq", "news_id", "revision", "url", "title", "plain_text", "source",
    "published_at", "parsed_at", "updated_at", "created_at",
}
JOURNAL_TRIGGERS = ("news_delivery_after_insert", "news_delivery_after_update")


def _postgres_journal_is_locked(cur) -> bool:
    """Postgres-журнал безопасен только с advisory lock в trigger-функции.

    Без блокировки BIGSERIAL может закоммититься не по порядку и курсор
    перепрыгнет невидимую запись. Старый DDL не включаем — остаёмся на legacy.
    """
    cur.execute(
        "SELECT pg_get_functiondef(p.oid) "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE p.proname = 'news_delivery_record' "
        "AND n.nspname = ANY (current_schemas(false)) LIMIT 1"
    )
    row = cur.fetchone()
    return bool(row and "pg_advisory_xact_lock" in (row[0] or ""))


def journal_available(con) -> bool:
    """Таблица и триггеры есть, схема совместима, Postgres-журнал защищён lock."""
    try:
        cur = con.cursor()
        try:
            if _is_postgres():
                cur.execute("SELECT to_regclass(%s)", (JOURNAL,))
                if cur.fetchone()[0] is None:
                    return False
                cur.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = %s AND table_schema = ANY (current_schemas(false))",
                    (JOURNAL,),
                )
                columns = {row[0] for row in cur.fetchall()}
                cur.execute(
                    "SELECT COUNT(*) FROM pg_trigger t "
                    "JOIN pg_class c ON c.oid = t.tgrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE NOT t.tgisinternal AND t.tgname IN (%s, %s) "
                    "AND n.nspname = ANY (current_schemas(false))",
                    JOURNAL_TRIGGERS,
                )
                triggers = int(cur.fetchone()[0] or 0)
                if not (bool(columns) and JOURNAL_COLUMNS <= columns and triggers == 2):
                    return False
                return _postgres_journal_is_locked(cur)
            cur.execute(f"PRAGMA table_info({JOURNAL})")
            columns = {row[1] for row in cur.fetchall()}
            cur.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name IN (?, ?)",
                JOURNAL_TRIGGERS,
            )
            triggers = int(cur.fetchone()[0] or 0)
            return bool(columns) and JOURNAL_COLUMNS <= columns and triggers == 2
        finally:
            cur.close()
    except Exception:
        return False


def journal_cursor(seq: int) -> str:
    return "journal:" + str(int(seq))


def journal_seq(cursor: str | None) -> int:
    if cursor and str(cursor).startswith("journal:"):
        try:
            return int(str(cursor).split(":", 1)[1])
        except ValueError:
            return 0
    return 0


def _start_seq(con, cursor: str | None) -> int:
    """Переводит старый base64-курсор в позицию журнала.

    Иначе после миграции первый запрос со старым курсором начал бы журнал с
    нуля и повторно отдал всю историю. Если документ из курсора не найден в
    журнале, начинаем с нуля: повтор безопаснее потери.
    """
    if not cursor:
        return 0
    if str(cursor).startswith("journal:"):
        return journal_seq(cursor)
    from storage.news_sync import decode_cursor

    legacy = decode_cursor(cursor)
    if not legacy:
        return 0
    _parsed_at, news_id = legacy
    cur = con.cursor()
    try:
        ph = "%s" if _is_postgres() else "?"
        # MIN, не MAX: legacy-курсор указывает на позицию документа на момент
        # старого сервера. Если документ уже успели обновить после миграции,
        # MAX(seq) перепрыгнул бы документы, стоявшие между ним и правкой.
        cur.execute(f"SELECT MIN(seq) FROM {JOURNAL} WHERE news_id = {ph}", (news_id,))
        row = cur.fetchone()
        return int(row[0] or 0) if row else 0
    finally:
        cur.close()


def build(con, cursor: str | None, limit: int, since: str | None = None,
          updated_since: str | None = None) -> dict[str, Any]:
    from storage.news_sync import VERSION, _now_iso, _row_to_item

    ph = "%s" if _is_postgres() else "?"
    start = _start_seq(con, cursor)
    where = [f"seq > {ph}"]
    params: list[Any] = [start]
    if since:
        where.append(f"parsed_at >= {ph}")
        params.append(since)
    if updated_since:
        where.append(f"COALESCE(updated_at, parsed_at) >= {ph}")
        params.append(updated_since)

    sql = (
        "SELECT seq, news_id, revision, url, title, plain_text, source, "
        "published_at, parsed_at, updated_at FROM " + JOURNAL +
        " WHERE " + " AND ".join(where) +
        f" ORDER BY seq ASC LIMIT {ph}"
    )
    cur = con.cursor()
    try:
        cur.execute(sql, params + [limit + 1])
        names = [d[0] for d in cur.description]
        rows = [dict(zip(names, r)) for r in cur.fetchall()]
    finally:
        cur.close()

    has_more = len(rows) > limit
    rows = rows[:limit]
    items = [_row_to_item(row) for row in rows]
    last_cursor = journal_cursor(rows[-1]["seq"]) if rows else None
    return {
        "version": VERSION,
        "generated_at": _now_iso(),
        "cursor": cursor,
        "next_cursor": last_cursor if has_more else None,
        "last_cursor": last_cursor,
        "has_more": has_more,
        "count": len(items),
        "items": items,
    }
