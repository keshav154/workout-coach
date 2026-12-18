"""
Lightweight error tracking — no external service. Every ERROR-level log
record (which includes caught exceptions logged with log.error and Flask
500s) is stored in Mongo, deduplicated by message signature with a counter,
capped in size. /status lists the recent ones; the midday alert job sends
one phone notification a day when new errors appeared, so failures aren't
only visible in Render's rolling logs.
"""

import hashlib
import logging
import re
import threading
import time
import traceback

from agent_core import _col

_local = threading.local()
MAX_DOCS = 200


def _signature(msg: str) -> str:
    # Collapse numbers/ids so "failed on 7f3a..." variants group together.
    norm = re.sub(r"\b[0-9a-f]{8,}\b|\d+", "#", msg)[:300]
    return hashlib.sha1(norm.encode("utf-8", "ignore")).hexdigest()[:16]


def record(message: str, where: str = "", exc_text: str = "") -> None:
    if getattr(_local, "busy", False):          # never recurse via our own logging
        return
    _local.busy = True
    try:
        sig = _signature(f"{where}|{message}")
        col = _col("errors")
        now = time.time()
        prev = col.find_one({"_id": sig})
        col.update_one({"_id": sig}, {"$set": {
            "message": message[:500], "where": where[:120], "trace": exc_text[-2000:],
            "last": now, "first": (prev or {}).get("first", now),
            "count": int((prev or {}).get("count", 0)) + 1,
        }}, upsert=True)
        docs = list(col.find())
        if len(docs) > MAX_DOCS:
            for d in sorted(docs, key=lambda d: d.get("last", 0))[:len(docs) - MAX_DOCS]:
                col.delete_one({"_id": d["_id"]})
    except Exception:
        pass
    finally:
        _local.busy = False


class MongoErrorHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.ERROR)

    def emit(self, rec: logging.LogRecord) -> None:
        exc = "".join(traceback.format_exception(*rec.exc_info)) if rec.exc_info else ""
        record(rec.getMessage(), f"{rec.module}:{rec.lineno}", exc)


def install() -> None:
    root = logging.getLogger()
    if not any(isinstance(h, MongoErrorHandler) for h in root.handlers):
        root.addHandler(MongoErrorHandler())


def recent(hours: float = 24, limit: int = 10) -> list[dict]:
    cutoff = time.time() - hours * 3600
    rows = [d for d in _col("errors").find() if float(d.get("last", 0)) >= cutoff]
    rows.sort(key=lambda d: -float(d.get("last", 0)))
    return [{"message": d.get("message"), "where": d.get("where"), "count": d.get("count", 1),
             "last": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(d.get("last", 0)))}
            for d in rows[:limit]]


def daily_digest() -> str | None:
    """One-line-per-error summary of the last 24 h, or None if clean."""
    rows = recent(24, limit=5)
    if not rows:
        return None
    total = sum(int(r["count"]) for r in rows)
    lines = [f"• {r['message'][:110]} (×{r['count']})" for r in rows]
    return (f"🐞 {total} error(s) in the app in the last 24 h\n" + "\n".join(lines)
            + "\nDetails: menu → System status.")
