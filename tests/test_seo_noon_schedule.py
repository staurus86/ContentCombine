from datetime import datetime, timezone
from unittest.mock import Mock

from apscheduler.schedulers.blocking import BlockingScheduler
import scheduler as app


def test_seo_noon_scope_and_no_review(monkeypatch):
    cfg = app.config.SOURCES
    selected = [s for s in cfg if s["name"] in app._SEO_NOON_RSS]
    assert len(selected) == len(app._SEO_NOON_RSS) == 10
    assert {s["type"] for s in selected} == {"rss"}
    mocked = Mock(return_value=4)
    monkeypatch.setattr(app, "_parse_source_list", mocked)
    assert app.parse_seo_noon_sources() == 4
    args, kwargs = mocked.call_args
    assert tuple(s["name"] for s in args[0]) == app._SEO_NOON_RSS
    assert args[1] == "seo-noon"
    assert kwargs == {"auto_review": False}
    app.parse_all_sources()
    assert mocked.call_args.args[0] == cfg
    assert mocked.call_args.kwargs == {}


def test_seo_noon_job_uses_moscow_noon():
    engine = BlockingScheduler(timezone="Europe/Moscow")
    app._register_seo_noon_job(engine)
    (job,) = engine.get_jobs()
    assert job.id == "seo_noon_parse" and job.func is app.parse_seo_noon_sources
    assert job.max_instances == 1 and job.coalesce is True and job.misfire_grace_time == 300
    now = datetime(2026, 12, 16, 8, 59, tzinfo=timezone.utc)
    assert job.trigger.get_next_fire_time(None, now).astimezone(timezone.utc) == datetime(2026, 12, 16, 9, tzinfo=timezone.utc)


def test_seo_noon_does_not_run_on_busy_lock(monkeypatch):
    mock = Mock()
    monkeypatch.setattr(app, "_parse_source_list_locked", mock)
    assert app._PARSE_LOCK.acquire(blocking=False)
    try:
        assert app.parse_seo_noon_sources() == 0
    finally:
        app._PARSE_LOCK.release()
    mock.assert_not_called()


def test_source_write_path_does_not_review_for_noon(monkeypatch):
    from core import feature_flags
    monkeypatch.setattr(feature_flags, "get_disabled_sources", lambda: set())
    monkeypatch.setattr(app, "parse_rss_source", lambda s: 2)
    review = Mock()
    monkeypatch.setattr(app, "_auto_review_new", review)
    health = Mock()
    watchdog = Mock()
    timeout = lambda op, **kwargs: op()
    source = {"name": "local fixture", "type": "rss"}
    assert app._parse_source_list_locked([source], "seo-noon", watchdog, health, timeout, auto_review=False) == 2
    review.assert_not_called()
    assert app._parse_source_list_locked([source], "all", watchdog, health, timeout) == 2
    review.assert_called_once_with()
