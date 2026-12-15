"""Тесты контракта выдачи новостей и журнала ревизий.

Поднимают настоящий ``web.AdminHandler`` на 127.0.0.1 и ходят в него по HTTP.
БД — отдельный SQLite-файл на тест; production и рабочая БД не затрагиваются.
Токен — случайный одноразовый, значение не логируется.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TMP = ROOT / "tests" / "_tmp"
TMP.mkdir(parents=True, exist_ok=True)
os.environ["DATABASE_URL"] = "sqlite:///" + str(TMP / "bootstrap.sqlite3")
os.environ.pop("NEWS_SYNC_TOKEN", None)

import config  # noqa: E402
import web  # noqa: E402
from storage import database as db  # noqa: E402
from storage import news_delivery, news_migrations, news_sync  # noqa: E402

_UNSET = object()


def _close_db() -> None:
    conn = getattr(db._local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        db._local.conn = None


def _open(path: Path) -> Path:
    _close_db()
    config.DATABASE_URL = "sqlite:///" + str(path)
    db.init_db()
    return path


@pytest.fixture()
def raw_api(tmp_path: Path) -> Path:
    """БД до миграции: старый parsed_at|id-курсор, без журнала."""
    path = TMP / (tmp_path.name + ".sqlite3")
    if path.exists():
        path.unlink()
    _open(path)
    yield path
    _close_db()


@pytest.fixture()
def api(tmp_path: Path) -> Path:
    """БД после миграции: журнал и триггеры включены."""
    path = TMP / (tmp_path.name + ".sqlite3")
    if path.exists():
        path.unlink()
    _open(path)
    _close_db()
    news_migrations.migrate_sqlite(path)
    _open(path)
    yield path
    _close_db()


@pytest.fixture(scope="module")
def base_url():
    server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.AdminHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _request(base: str, token=_UNSET, **params):
    query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    headers = {}
    if token is not _UNSET:
        headers["X-Sync-Token"] = token
    request = urllib.request.Request(base + "/api/news/candidates?" + query, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read().decode("utf-8"))


def _insert(news_id: str, title: str, text: str, parsed_at: str) -> None:
    con = db.get_connection()
    con.execute(
        "INSERT INTO news(id, source, url, title, plain_text, published_at, parsed_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?)",
        (
            news_id,
            "Google Search Status",
            f"https://status.search.google.com/incidents/{news_id}",
            title,
            text,
            parsed_at,
            parsed_at,
        ),
    )
    con.commit()


def _update(news_id: str, title: str, text: str, updated_at: str, revision: int) -> None:
    con = db.get_connection()
    con.execute(
        "UPDATE news SET title=?, plain_text=?, updated_at=?, revision=? WHERE id=?",
        (title, text, updated_at, revision, news_id),
    )
    con.commit()


def _journal_count(path: Path) -> int:
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT COUNT(*) FROM news_delivery").fetchone()[0]
    finally:
        con.close()


def test_token_contract_and_bad_limit(api: Path, base_url: str, monkeypatch):
    monkeypatch.delenv("NEWS_SYNC_TOKEN", raising=False)
    code, body = _request(base_url)
    assert code == 503
    assert "NEWS_SYNC_TOKEN" in body["error"]

    token = "one-time-" + os.urandom(8).hex()
    monkeypatch.setenv("NEWS_SYNC_TOKEN", token)

    assert _request(base_url)[0] == 401
    assert _request(base_url, token="wrong")[0] == 401
    assert _request(base_url, token=token, limit=0)[0] == 400
    assert _request(base_url, token=token, limit="abc")[0] == 400

    code, body = _request(base_url, token=token, limit=1)
    assert code == 200
    assert body["version"] == "news-candidates/v1"
    assert body["count"] == 0
    assert body["last_cursor"] is None
    assert body["next_cursor"] is None


def test_final_page_keeps_last_cursor(api: Path, base_url: str, monkeypatch):
    token = "one-time-" + os.urandom(8).hex()
    monkeypatch.setenv("NEWS_SYNC_TOKEN", token)
    _insert("n1", "Первая", "Первый текст", "2026-12-01T10:00:00+00:00")
    _insert("n2", "Вторая", "Второй текст", "2026-12-02T10:00:00+00:00")
    _insert("n3", "Третья", "Третий текст", "2026-12-03T10:00:00+00:00")

    code, page1 = _request(base_url, token=token, limit=2)
    assert code == 200
    assert [item["news_id"] for item in page1["items"]] == ["n1", "n2"]
    assert page1["has_more"] is True
    assert page1["next_cursor"]
    assert page1["last_cursor"] == page1["next_cursor"]

    code, page2 = _request(base_url, token=token, cursor=page1["next_cursor"], limit=2)
    assert code == 200
    assert [item["news_id"] for item in page2["items"]] == ["n3"]
    assert page2["has_more"] is False
    assert page2["next_cursor"] is None
    assert page2["last_cursor"]

    code, repeat = _request(base_url, token=token, cursor=page1["next_cursor"], limit=2)
    assert code == 200
    assert repeat["items"] == page2["items"]


def test_old_revision_is_delivered_after_cursor(api: Path, base_url: str, monkeypatch):
    token = "one-time-" + os.urandom(8).hex()
    monkeypatch.setenv("NEWS_SYNC_TOKEN", token)
    _insert("old", "Старая новость", "Старый текст", "2026-11-01T10:00:00+00:00")

    code, first = _request(base_url, token=token, limit=10)
    assert code == 200
    assert first["count"] == 1
    cursor = first["last_cursor"]
    old_doc_id = first["items"][0]["doc_id"]

    _update("old", "Старая новость: правка", "Новый текст", "2026-12-10T10:00:00+00:00", 2)
    code, second = _request(base_url, token=token, cursor=cursor, limit=10)
    assert code == 200
    assert second["count"] == 1
    item = second["items"][0]
    assert item["news_id"] == "old"
    assert item["revision"] == 2
    assert item["doc_id"] != old_doc_id
    assert item["updated_at"] == "2026-12-10T10:00:00+00:00"

    # Ещё одна правка до следующего запроса: снимки версионируются, а не
    # перезаписываются текущей строкой news.
    _update("old", "Старая новость: правка 2", "Третий текст", "2026-12-11T10:00:00+00:00", 3)
    code, both = _request(base_url, token=token, cursor=cursor, limit=10)
    assert code == 200
    assert [item["revision"] for item in both["items"]] == [2, 3]
    assert both["items"][0]["title"] == "Старая новость: правка"
    assert both["items"][1]["title"] == "Старая новость: правка 2"


def test_legacy_cursor_translates_to_journal(raw_api: Path, base_url: str):
    _insert("a", "A", "text a", "2026-12-01T10:00:00+00:00")
    _insert("b", "B", "text b", "2026-12-02T10:00:00+00:00")

    first = news_sync.build_candidates(limit=1)
    assert first["count"] == 1
    assert first["items"][0]["news_id"] == "a"
    legacy_cursor = first["last_cursor"]
    assert "journal:" not in legacy_cursor

    _close_db()
    migrated = news_migrations.migrate_sqlite(raw_api)
    assert migrated["journal_after"] == 2
    _open(raw_api)

    # Правим уже доставленный "a" после миграции: legacy-курсор должен
    # указывать на старую позицию "a", а не на его новую ревизию, иначе
    # документ "b" между ними будет пропущен.
    _update("a", "A revised", "text a revised", "2026-12-10T10:00:00+00:00", 2)

    after = news_sync.build_candidates(cursor=legacy_cursor, limit=10)
    assert [item["news_id"] for item in after["items"]] == ["b", "a"]
    assert [item["revision"] for item in after["items"]] == [1, 2]
    assert after["last_cursor"].startswith("journal:")


def test_archive_text_clear_is_not_a_revision(api: Path):
    _insert("arch", "Архив", "Текст", "2026-12-01T10:00:00+00:00")
    before = _journal_count(api)

    con = db.get_connection()
    con.execute("UPDATE news SET plain_text='', archived_at='2026-12-14T10:00:00+00:00' WHERE id='arch'")
    con.commit()

    assert _journal_count(api) == before


def test_migration_is_repeatable(raw_api: Path):
    _insert("m1", "M1", "text", "2026-12-01T10:00:00+00:00")
    _close_db()
    first = news_migrations.migrate_sqlite(raw_api)
    second = news_migrations.migrate_sqlite(raw_api)
    assert first["journal_after"] == 1
    assert second["journal_after"] == 1
    assert second["backfilled"] == 0
    assert news_migrations.status_sqlite(raw_api)["ready"] is True


def test_news_delivery_journal_available(raw_api: Path):
    assert news_delivery.journal_available(db.get_connection()) is False
    _close_db()
    news_migrations.migrate_sqlite(raw_api)
    _open(raw_api)
    assert news_delivery.journal_available(db.get_connection()) is True

def test_seo_storylines_token_gate_and_no_background_warmup(api, base_url, monkeypatch):
    from api import dashboard
    from storage import seo_storylines
    monkeypatch.setattr(seo_storylines, "_cached", None)
    monkeypatch.setattr(seo_storylines, "_deadline", 0)
    calls = []
    def build(**kwargs):
        calls.append(kwargs)
        return {"storylines": [{"sources": ["news1", "news2"], "max_viral": 25, "phase": "emerging"}], "total_news": 2}
    monkeypatch.setattr(dashboard, "get_storylines", build)
    monkeypatch.setenv("NEWS_SYNC_TOKEN", "test-token")
    def request(token):
        req = urllib.request.Request(base_url + "/api/news/storylines", headers={"X-Sync-Token": token})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())
    assert request("bad")[0] == 401 and calls == []
    status, payload = request("test-token")
    assert status == 200 and payload["version"] == "seo-storylines/v1"
    assert payload["storylines"][0]["max_viral"] == 25
    assert request("test-token")[1] == payload
    assert calls == [{"days": 7, "seo_only": True, "warm_translations": False}]
    assert dashboard._seo_relevant({"title": "Яндекс показал MCP Commerce для Алисы"})
    assert not dashboard._seo_relevant({"title": "Новая видеокарта и игры на выходных"})

def test_seo_storyline_named_product_links_distinct_headlines():
    from api.dashboard import _seo_story_pairs
    def row(title,source,lead='',day='2026-12-11'):
        return dict(title=title,source=source,lead=lead,published_ts=day)
    a=row('Яндекс откроет интернет-магазинам продажи через чат с Алисой AI','PPC','Яндекс опубликовал MCP Commerce')
    b=row('Яндекс представил MCP Commerce для подключения интернет-магазинов к Алисе AI','SEOnews')
    c=row('Директ обновил рекламу в Поиске','Other')
    d=row('Как подключить магазин к Алисе AI через MCP Commerce','Guide')
    e=row(b['title'],'Old press',day='2026-12-01')
    assert _seo_story_pairs([a,b,c,d,e]) == [(0,1,0.8)]
