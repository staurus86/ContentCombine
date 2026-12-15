"""Google's Search Docs feed shares monthly anchors. Never crawl entry links."""
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urlsplit, urlunsplit
import re
from xml.etree import ElementTree

import requests
from bs4 import BeautifulSoup

from storage.database import insert_news


NAME = "Google Search Docs Updates"
FEED = "https://developers.google.com/search/updates/search_docs_updates.rss"
_LIMIT = 1024 * 1024


def _now():
    return datetime.now(timezone.utc)


def _fetch():
    data = bytearray()
    with requests.get(FEED, timeout=(5, 12), stream=True, allow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError(f"Search Docs RSS: HTTP {response.status_code}")
        for chunk in response.iter_content(16384):
            data.extend(chunk)
            if len(data) > _LIMIT:
                raise ValueError("Search Docs RSS too large")
    return bytes(data)


def _doc_link(description):
    for anchor in description.select("a[href]"):
        try:
            url = urlsplit(anchor["href"])
        except ValueError:
            continue
        if url.scheme != "https" or url.netloc != "developers.google.com":
            continue
        if not re.fullmatch(r"/search/docs/[\w-]+(?:/[\w-]+)*/?", url.path, re.ASCII):
            continue
        fragment = url.fragment if re.fullmatch(r"[\w.-]+", url.fragment, re.ASCII) else ""
        return urlunsplit((url.scheme, url.netloc, url.path, "", fragment))
    return None


def rows(payload, *, now=None, days=7):
    now = now or _now()
    if len(payload) > _LIMIT or b"<!DOCTYPE" in payload.upper():
        raise ValueError("Invalid Search Docs RSS")
    items = ElementTree.fromstring(payload).findall("./channel/item")
    if not items:
        raise ValueError("No RSS entries")
    for item in items:
        try:
            stamp = parsedate_to_datetime(item.findtext("pubDate") or "")
            if stamp.tzinfo is None:
                continue
            stamp = stamp.astimezone(timezone.utc)
        except (ValueError, TypeError, OverflowError):
            continue
        if not now - timedelta(days=min(7, days)) <= stamp <= now:
            continue
        title = (item.findtext("title") or "").strip()
        description = BeautifulSoup(item.findtext("description") or "", "html.parser")
        text = " ".join(description.get_text(" ", strip=True).split())
        link = _doc_link(description)
        if not (title and text and link):
            continue
        guid = (item.findtext("guid") or "").strip()
        # The key stays private: news.url always names a real Google document.
        if guid and guid.startswith(str(stamp.date()) + "-"):
            key = {"guid": guid}
        else:
            key = {"date": str(stamp.date()), "doc": link, "title": title}
        yield dict(source=NAME, url=link, title=title, h1=title, description=text[:500],
                   plain_text=text[:5000], published_at=stamp.isoformat(),
                   identity_url=FEED + "?" + urlencode(key))


def ingest(source, *, days):
    if source.get("url") != FEED or source.get("name") != NAME:
        raise ValueError("Unexpected Search Docs source")
    return sum(bool(insert_news(**row)) for row in rows(_fetch(), days=days))
