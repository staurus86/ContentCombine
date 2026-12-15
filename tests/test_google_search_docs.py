from datetime import datetime, timezone
from html import escape
from email.utils import format_datetime
from unittest.mock import Mock

import pytest

import config
import scheduler
from parsers import rss_parser
from storage import database, news_migrations, news_sync


NAME = "Google Search Docs Updates"
FEED = "https://developers.google.com/search/updates/search_docs_updates.rss"
MONTH = "https://developers.google.com/search/updates#december-2026"
UGC = "https://developers.google.com/search/docs/appearance/ugc-fresh-data-program"
VIDEO = "https://developers.google.com/search/docs/specialty/explicit/guidelines#allow-google-to-fetch"
NOW = datetime(2026, 12, 15, 11, 0, tzinfo=timezone.utc)


def item(day, url, title="Update", guid=None):
    date = NOW.replace(day=day, hour=0)
    identity = f"{date.date()}-{title}" if guid is None else guid
    html = f'<p>What: <a href="{url}">change</a> for Q&amp;A platforms</p>'
    return (
        f"<item><title>{escape(title)}</title><link>{MONTH}</link>"
        f"<description>{escape(html)}</description>"
        f"<pubDate>{format_datetime(date)}</pubDate>"
        f'<guid isPermaLink="false">{escape(identity)}</guid></item>'
    )


def feed(*items):
    return ("<rss><channel>" + "".join(items) + "</channel></rss>").encode()


def test_source_and_noon():
    selected = [s for s in config.SOURCES if s["name"] == NAME]
    assert len(selected) == 1 and selected[0]["url"] == FEED
    assert NAME in scheduler._SEO_NOON_RSS


def test_same_month_same_doc_and_undated_fallback():
    from parsers.google_search_docs import rows

    docs = list(rows(feed(
        item(11, UGC, "UGC & Q&A"), item(9, VIDEO, "Googlebot"),
        item(9, UGC, "New eligibility"), item(9, UGC, "No GUID", ""),
        item(9, VIDEO, "No GUID", ""), item(7, UGC), item(16, VIDEO),
    ), now=NOW))
    assert [r["url"] for r in docs] == [UGC, VIDEO, UGC, UGC, VIDEO]
    assert len({r["identity_url"] for r in docs}) == 5
    assert "2026-12-11-" in docs[0]["identity_url"]
    assert docs[0]["published_at"] == "2026-12-11T00:00:00+00:00"
    assert docs[0]["plain_text"] == "What: change for Q&A platforms"


@pytest.mark.parametrize("bad", [
    "https://attacker.invalid/search/docs/x", "http://developers.google.com/search/docs/x",
    "https://developers.google.com@attacker.invalid/search/docs/x",
    "https://developers.google.com/search/docs/../bad",
    "https://developers.google.com/search/docs/%2e%2e/bad",
    "https://developers.google.com/search/docs/",
])
def test_bad_entry_does_not_remove_neighbour(bad):
    from parsers.google_search_docs import rows

    good = list(rows(feed(item(11, bad), item(9, VIDEO)), now=NOW))
    assert [r["url"] for r in good] == [VIDEO]


def test_ingest_journal_and_replay(monkeypatch, tmp_path):
    from parsers import google_search_docs as g

    path = tmp_path / "docs.sqlite"
    monkeypatch.setattr(database._local, "conn", None, raising=False)
    monkeypatch.setattr(config, "DATABASE_URL", "sqlite:///" + str(path))
    database.init_db()
    database.get_connection().close()
    database._local.conn = None
    news_migrations.migrate_sqlite(path)
    monkeypatch.setattr(g, "_fetch", lambda: feed(
        item(11, UGC, "UGC & Q&A"), item(9, VIDEO, "Googlebot"),
        item(10, UGC, "Same doc, distinct change"),
        item(11, VIDEO, "Revised alias", "2026-12-11-UGC & Q&A"),
    ))
    monkeypatch.setattr(g, "_now", lambda: NOW)
    unexpected = Mock(side_effect=AssertionError("no per-entry fetch"))
    monkeypatch.setattr(rss_parser, "fetch_full_text", unexpected)
    source = {"name": NAME, "url": FEED, "type": "rss"}
    try:
        assert rss_parser.parse_rss_source(source) == 3
        assert rss_parser.parse_rss_source(source) == 0
        data = news_sync.build_candidates()
        assert len(data["items"]) == 3
        assert data["last_cursor"] == "journal:3"
        assert [x["url"] for x in data["items"]] == [UGC, VIDEO, UGC]
        assert len({x["news_id"] for x in data["items"]}) == 3
        assert news_sync.build_candidates(cursor=data["last_cursor"])["items"] == []
        unexpected.assert_not_called()
    finally:
        database.get_connection().close()


def test_fixed_feed_no_redirect_no_other_fetch(monkeypatch):
    from parsers import google_search_docs as g

    reply = Mock(status_code=302)
    reply.__enter__ = Mock(return_value=reply)
    reply.__exit__ = Mock(return_value=False)
    get = Mock(return_value=reply)
    monkeypatch.setattr(g.requests, "get", get)
    monkeypatch.setattr(rss_parser, "_record_failure", Mock())
    assert rss_parser.parse_rss_source({"name": NAME, "url": FEED}) is None
    assert get.call_count == 1 and get.call_args.args[0] == FEED
    assert get.call_args.kwargs["allow_redirects"] is False
    assert rss_parser.parse_rss_source({"name": NAME, "url": "https://invalid.local/"}) is None
    assert get.call_count == 1
