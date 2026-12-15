"""Bounded read-only view of Ptica's SEO storylines. No model warmup."""
from datetime import datetime, timezone
from threading import Lock
from time import monotonic

_TTL = 900
_LOCK = Lock()
_cached = None
_deadline = 0.0


def build_storylines():
    global _cached, _deadline
    if not _LOCK.acquire(blocking=False):
        if _cached is not None and monotonic() < _deadline:
            return _cached
        raise RuntimeError("storylines refresh in progress")
    try:
        if _cached is not None and monotonic() < _deadline:
            return _cached
        from api.dashboard import get_storylines
        result = get_storylines(days=7, seo_only=True, warm_translations=False)
        if result.get("status") == "error":
            raise RuntimeError("storylines unavailable")
        _cached = {
            "version": "seo-storylines/v1",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "total_relevant_news": result["total_news"],
            "storylines": result["storylines"][:20],
        }
        _deadline = monotonic() + _TTL
        return _cached
    finally:
        _LOCK.release()
