"""
One-tap buttons on phone notifications.

The service worker can't send your password, so each notification carries a
signed, short-lived token naming exactly which kind of notification it is
and which day it's for. Tapping a button POSTs {token, action} to
/notify/action; the server only accepts actions allowed for that kind, for
that day, within 36 hours. Nothing else can be done with a token.

Buttons (Android shows up to 2):
- spending reminder: "Nothing spent today" (records a no-spend day, so the
  reminder won't nag again) / "Log spend" (opens the Money tab)
- morning nudge:     "💪 Feeling good" / "😴 Tired or sore" (a quick
  recovery check-in that eases today's suggested weights)
- evening check-in:  "⏰ Snooze 1 h" / "Open"
Snoozes are stored in Mongo and re-sent by the built-in scheduler.
"""

import os
import time

from agent_core import _col, today_iso

TOKEN_MAX_AGE = 36 * 3600
SNOOZE_S = 3600

BUTTONS = {
    "spend":   [{"action": "nospend", "title": "Nothing spent today"},
                {"action": "open", "title": "Log spend"}],
    "daily":   [{"action": "good", "title": "💪 Feeling good"},
                {"action": "tired", "title": "😴 Tired or sore"}],
    "evening": [{"action": "snooze", "title": "⏰ Snooze 1 h"},
                {"action": "open", "title": "Open"}],
}
SERVER_ACTIONS = {"spend": {"nospend"}, "daily": {"good", "tired"}, "evening": {"snooze"}}


def _ser():
    from itsdangerous import URLSafeTimedSerializer
    secret = os.environ.get("FLASK_SECRET", "change-me").strip()
    return URLSafeTimedSerializer(secret, salt="notify-action")


def extras(kind: str, text: str = "", url: str = "/") -> dict:
    """Push-payload fields that add buttons for this kind of notification."""
    if kind not in BUTTONS:
        return {}
    tok = _ser().dumps({"k": kind, "d": today_iso(), "t": text[:600], "u": url})
    return {"actions": BUTTONS[kind], "act_token": tok}


def handle(token: str, action: str) -> tuple[bool, str]:
    try:
        data = _ser().loads(token or "", max_age=TOKEN_MAX_AGE)
    except Exception:
        return False, "expired or invalid"
    kind, day = data.get("k"), data.get("d")
    if action not in SERVER_ACTIONS.get(kind, set()):
        return False, "action not allowed"

    if action == "nospend":
        _col("spend_days").update_one({"_id": day}, {"$set": {"none": True, "ts": time.time()}},
                                      upsert=True)
        return True, "No-spend day noted 👍"
    if action in ("good", "tired"):
        from checkin import save_checkin
        if action == "good":
            save_checkin(energy=8, soreness=2, note="via notification", day_str=day)
            return True, "Noted — train as planned 💪"
        save_checkin(energy=4, soreness=7, note="via notification", day_str=day)
        return True, "Noted — today's weights will be eased a little"
    if action == "snooze":
        _col("snoozes").insert_one({"send_at": time.time() + SNOOZE_S, "text": data.get("t", ""),
                                    "url": data.get("u", "/"), "kind": kind, "sent": False})
        return True, "Snoozed for an hour ⏰"
    return False, "unknown action"


def no_spend_today(day: str | None = None) -> bool:
    return bool(_col("spend_days").find_one({"_id": day or today_iso()}))


def notify_in_morning(text: str, url: str = "/?tab=chat") -> bool:
    """For jobs that run in the small hours (self-heal 4:00, backup 4:15,
    plateau 5:00): queue the message for the user's morning time instead of
    buzzing the phone at 4 AM. Sends right away if it's already past then."""
    from datetime import datetime
    from agent_core import _APP_TZ
    from settings import get_settings
    now = datetime.now(_APP_TZ)
    try:
        h, m = (int(x) for x in str(get_settings().get("morning_time") or "07:00").split(":"))
        at = now.replace(hour=h, minute=m, second=0, microsecond=0)
    except Exception:
        at = now.replace(hour=7, minute=0, second=0, microsecond=0)
    if at <= now:
        from notifier import notify
        return notify(text, url=url)
    _col("snoozes").insert_one({"send_at": at.timestamp(), "text": text, "url": url,
                                "kind": None, "sent": False})
    return True


def send_due_snoozes(now: float | None = None) -> int:
    """Called by the scheduler tick: re-send snoozed notifications that are due."""
    from notifier import notify
    now = now or time.time()
    n = 0
    for d in list(_col("snoozes").find()):
        if d.get("sent") or float(d.get("send_at", 0)) > now:
            continue
        _col("snoozes").update_one({"_id": d["_id"]}, {"$set": {"sent": True}})
        if d.get("text"):
            notify(d["text"], url=d.get("url") or "/", kind=d.get("kind") or None)
            n += 1
    return n
