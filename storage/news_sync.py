"""Версионная выдача новостных кандидатов для SEO Завода.

Контракт (v1):
    GET /api/news/candidates?cursor=<opaque>&limit=200&since=ISO&updated_since=ISO
    Заголовок: X-Sync-Token

Ответ:
    {
      "version": "news-candidates/v1",
      "generated_at": "2026-12-12T23:00:00+03:00",
      "cursor": "<курсор запроса или null>",
      "next_cursor": "<курсор для следующего пакета или null>",
      "last_cursor": "<позиция последнего документа или null>",
      "has_more": true,
      "count": 200,
      "items": [
        {
          "doc_id": "sha1:...",          # идентификатор документа (не события)
          "news_id": "...",              # внутренний id Птички
          "url": "...",
          "title": "...",
          "source": "...",
          "published_at": "...",
          "parsed_at": "...",
          "updated_at": "...",           # когда документ менялся в последний раз
          "revision": 1,                 # счётчик версий документа
          "doc_hash": "sha1:..."         # хеш содержимого (url+title+text)
        }
      ]
    }

Курсор непрозрачный. После миграции это ``journal:<seq>`` — монотонный номер
записи журнала доставки, поэтому правка уже полученного документа попадает в
следующий пакет. До миграции работает старый курсор base64 от ``parsed_at|id``;
он остаётся совместимым и переводится в позицию журнала при первом запросе.

Повторный запрос с тем же курсором возвращает тот же пакет — это нужно для
восстановления после сбоя.
"""
from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from storage.database import _is_postgres, get_connection  # noqa: F401

VERSION = "news-candidates/v1"
DEFAULT_LIMIT = 200
MAX_LIMIT = 1000


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def normalize_url(url: str) -> str:
    from urllib.parse import urlsplit, urlunsplit

    raw = (url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = parts.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    return urlunsplit((parts.scheme or "https", host, path, "", ""))


def doc_hash(url: str, title: str, text: str) -> str:
    payload = "\n".join([normalize_url(url), (title or "").strip(), (text or "")[:4000]])
    return "sha1:" + hashlib.sha1(payload.encode("utf-8")).hexdigest()


def encode_cursor(parsed_at: str, news_id: str) -> str:
    raw = f"{parsed_at}|{news_id}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_cursor(cursor: str | None) -> tuple[str, str] | None:
    if not cursor:
        return None
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        parsed_at, news_id = raw.split("|", 1)
        return parsed_at, news_id
    except Exception:
        return None


def _row_to_item(row: dict[str, Any]) -> dict[str, Any]:
    text = row.get("plain_text") or ""
    parsed_at = row.get("parsed_at") or ""
    url = row.get("url") or ""
    title = (row.get("title") or "").strip()
    return {
        "doc_id": doc_hash(url, title, text),
        "news_id": row.get("news_id") or row.get("id") or "",
        "url": url,
        "title": title,
        "source": (row.get("source") or "").strip(),
        "published_at": row.get("published_at") or "",
        "parsed_at": parsed_at,
        "updated_at": row.get("updated_at") or parsed_at,
        "revision": int(row.get("revision") or 1),
        "doc_hash": doc_hash(url, title, text),
    }


def _legacy_build(con, cursor: str | None, limit: int, since: str | None,
                  updated_since: str | None) -> dict[str, Any]:
    """Выдача до миграции: курсор по ``parsed_at|id``.

    На старой схеме колонок updated_at/revision может не быть. Сначала пробуем
    запрос с ними, при ошибке повторяем без них и без фильтра updated_since.
    """
    ph = "%s" if _is_postgres() else "?"
    start = decode_cursor(cursor)
    where = ["parsed_at IS NOT NULL", "parsed_at <> ''"]
    base_params: list[Any] = []
    if since:
        where.append(f"parsed_at >= {ph}")
        base_params.append(since)
    if start:
        where.append(f"(parsed_at, id) > ({ph}, {ph})")
        base_params.extend([start[0], start[1]])

    cur = con.cursor()
    columns = ["id", "source", "url", "title", "plain_text", "published_at", "parsed_at"]
    try:
        sql = (
            "SELECT " + ", ".join(columns) +
            f", COALESCE(updated_at, parsed_at) AS updated_at, COALESCE(revision, 1) AS revision "
            "FROM news WHERE " + " AND ".join(where)
        )
        params = list(base_params)
        if updated_since:
            sql += f" AND COALESCE(updated_at, parsed_at) >= {ph}"
            params.append(updated_since)
        sql += f" ORDER BY parsed_at ASC, id ASC LIMIT {ph}"
        try:
            cur.execute(sql, params + [limit + 1])
        except Exception:
            sql = (
                "SELECT " + ", ".join(columns) +
                " FROM news WHERE " + " AND ".join(where) +
                f" ORDER BY parsed_at ASC, id ASC LIMIT {ph}"
            )
            cur.execute(sql, base_params + [limit + 1])
        names = [d[0] for d in cur.description]
        rows = [dict(zip(names, r)) for r in cur.fetchall()]
    finally:
        cur.close()

    has_more = len(rows) > limit
    rows = rows[:limit]
    items = [_row_to_item(r) for r in rows]
    last_cursor = None
    if rows:
        last_cursor = encode_cursor(str(rows[-1]["parsed_at"]), str(rows[-1]["id"]))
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


def build_candidates(cursor: str | None = None, limit: int = DEFAULT_LIMIT,
                     since: str | None = None, updated_since: str | None = None) -> dict[str, Any]:
    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    # get_connection() отдаёт общий thread-local коннект: закрывать его здесь
    # нельзя, иначе следующий вызов в том же потоке получит закрытую БД
    # (экспорт в цикле, повторный запрос внутри одного процесса).
    con = get_connection()
    from storage import news_delivery

    if news_delivery.journal_available(con):
        return news_delivery.build(con, cursor, limit, since, updated_since)
    return _legacy_build(con, cursor, limit, since, updated_since)


def dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)
