"""
Built-in scheduler — sends the morning nudge, evening check-in, smart
alerts, weekly recap etc. on time from inside the app, so no external cron
service (cron-job.org) is needed. Requires an always-on instance (a sleeping
free-tier instance can't wake itself up).

How it works:
- A daemon thread wakes every 30 s and checks the schedule in local time
  (APP_TZ_OFFSET_MIN, default IST).
- A slot that's due and not yet run today is fired by calling the same
  /cron/* endpoint an external cron would — so every existing safeguard
  (once-per-day / once-per-week dedup, 'already trained' skips, event
  records shown in /status) applies unchanged.
- Slots are remembered in Mongo, so a restart neither re-sends nor (within
  CATCH_UP) misses a slot.
- A Mongo lease ensures only one process runs the schedule, even if more
  workers are ever added.

Times for the morning nudge and evening check-in come from Settings.
External crons still work alongside this; dedup prevents double sends.
"""

import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta

from agent_core import _APP_TZ, _col

log = logging.getLogger(__name__)

TICK_S = 30
CATCH_UP = timedelta(hours=3)      # run a missed slot if we're at most this late
LEASE_S = 120
RETRY_S = 600                      # failed slot: retry after 10 min (within CATCH_UP)

DEFAULT_TIMES = {"morning_time": "07:00", "evening_time": "21:00", "spend_time": "20:30"}

_started = False
_start_lock = threading.Lock()
_owner = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
_failed_at: dict[str, float] = {}


def enabled() -> bool:
    return os.environ.get("BUILTIN_SCHEDULER", "1").strip().lower() not in ("0", "false", "off", "no")


def _hm(s: str, default: str) -> tuple[int, int]:
    try:
        h, m = (int(x) for x in str(s or default).split(":"))
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except (TypeError, ValueError):
        pass
    h, m = default.split(":")
    return int(h), int(m)


def schedule(settings: dict | None = None) -> list[dict]:
    """Today's slots: {name, path, at:(h,m), weekday or None}."""
    if settings is None:
        try:
            from settings import get_settings
            settings = get_settings()
        except Exception:
            settings = {}
    mh, mm = _hm(settings.get("morning_time"), DEFAULT_TIMES["morning_time"])
    eh, em = _hm(settings.get("evening_time"), DEFAULT_TIMES["evening_time"])
    sh, sm = _hm(settings.get("spend_time"), DEFAULT_TIMES["spend_time"])
    return [
        {"name": "selfheal", "path": "/cron/selfheal", "at": (4, 0), "weekday": None},
        {"name": "backup",   "path": "/cron/backup",   "at": (4, 15), "weekday": None},
        {"name": "plateau",  "path": "/cron/plateau",  "at": (5, 0), "weekday": None},
        {"name": "daily",    "path": "/cron/daily",    "at": (mh, mm), "weekday": None},
        {"name": "check-am", "path": "/cron/check",    "at": (12, 30), "weekday": None},
        {"name": "check-pm", "path": "/cron/check",    "at": (18, 0), "weekday": None},
        {"name": "weekly",   "path": "/cron/weekly",   "at": (20, 0), "weekday": 6},   # Sunday
        {"name": "evening",  "path": "/cron/evening",  "at": (eh, em), "weekday": None},
    ] + ([{"name": "spend", "path": "/cron/spend", "at": (sh, sm), "weekday": None}]
         if settings.get("spend_reminder", True) is not False else [])


def _slot_key(slot: dict, now: datetime) -> str:
    return f"{now.date().isoformat()}:{slot['name']}"


def _done(key: str) -> bool:
    return bool(_col("scheduler_runs").find_one({"_id": key}))


def _mark(key: str, status: int) -> None:
    _col("scheduler_runs").update_one({"_id": key}, {"$set": {"status": status, "ts": int(time.time())}},
                                      upsert=True)


def due_slots(now: datetime, slots: list[dict] | None = None) -> list[dict]:
    """Slots whose time has passed today (within CATCH_UP) and haven't run."""
    out = []
    for s in slots if slots is not None else schedule():
        if s["weekday"] is not None and now.weekday() != s["weekday"]:
            continue
        at = now.replace(hour=s["at"][0], minute=s["at"][1], second=0, microsecond=0)
        if not (at <= now < at + CATCH_UP):
            continue
        key = _slot_key(s, now)
        if _done(key):
            continue
        if time.time() - _failed_at.get(key, 0) < RETRY_S:
            continue
        out.append(s)
    return out


def _have_lease() -> bool:
    col = _col("settings")
    doc = col.find_one({"_id": "scheduler_lease"}) or {}
    now = time.time()
    if doc.get("owner") not in (None, _owner) and now - float(doc.get("ts") or 0) < LEASE_S:
        return False
    col.update_one({"_id": "scheduler_lease"}, {"$set": {"owner": _owner, "ts": now}}, upsert=True)
    return True


def run_due(app, now: datetime | None = None) -> list[str]:
    """Fire every due slot once. Returns the names that ran."""
    now = now or datetime.now(_APP_TZ)
    ran = []
    secret = os.environ.get("CRON_SECRET", "").strip()
    client = app.test_client()
    for s in due_slots(now):
        key = _slot_key(s, now)
        try:
            r = client.get(s["path"], query_string={"secret": secret} if secret else None)
            status = r.status_code
        except Exception as e:
            log.error(f"scheduler: {s['name']} crashed: {e}", exc_info=True)
            status = 599
        if status < 500:
            _mark(key, status)
            ran.append(s["name"])
            log.info(f"scheduler: ran {s['name']} ({s['path']}) -> {status}")
        else:
            _failed_at[key] = time.time()
            log.warning(f"scheduler: {s['name']} failed ({status}); will retry")
    return ran


def _loop(app) -> None:
    log.info(f"Built-in scheduler running (owner {_owner})")
    while True:
        try:
            if _have_lease():
                run_due(app)
                try:
                    from actions import send_due_snoozes
                    send_due_snoozes()
                except Exception as e:
                    log.warning(f"snooze resend failed: {e}")
        except Exception as e:
            log.error(f"scheduler tick failed: {e}", exc_info=True)
        time.sleep(TICK_S)


def start(app) -> bool:
    """Start the scheduler thread once per process. Safe to call repeatedly."""
    global _started
    if not enabled():
        return False
    with _start_lock:
        if _started:
            return False
        _started = True
    threading.Thread(target=_loop, args=(app,), daemon=True, name="scheduler").start()
    return True


def status() -> dict:
    """Next run per slot, for /status and Settings."""
    now = datetime.now(_APP_TZ)
    rows = []
    for s in schedule():
        at = now.replace(hour=s["at"][0], minute=s["at"][1], second=0, microsecond=0)
        days = 0
        while True:
            cand = at + timedelta(days=days)
            if (s["weekday"] is None or cand.weekday() == s["weekday"]) and \
                    (cand > now or (days == 0 and not _done(_slot_key(s, now)) and now < cand + CATCH_UP)):
                break
            days += 1
            if days > 8:
                break
        rows.append({"name": s["name"], "next": (at + timedelta(days=days)).strftime("%a %H:%M")})
    return {"enabled": enabled(), "running": _started, "slots": rows}
