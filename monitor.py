"""
Self-monitoring: DB/health checks, cron heartbeats, status, and admin alerts.
The agent watches itself and pings you on Telegram when something breaks.
"""

import logging
import os
import time
from datetime import datetime, timezone

from agent_core import _col, load_log
from notifier import send_telegram

log = logging.getLogger(__name__)

_START_TS  = time.time()
ADMIN_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()


def db_ok() -> bool:
    try:
        _col("system").database.client.admin.command("ping")
        return True
    except Exception as e:
        log.error(f"DB ping failed: {e}")
        return False


DB_LIMIT_MB = int(os.environ.get("DB_LIMIT_MB", "512"))    # MongoDB Atlas free tier
DB_WARN_PCT = 80


def db_usage() -> dict | None:
    """How much of the database quota is used. Atlas's free tier stops
    accepting writes at 512 MB, so a warning comes well before that."""
    try:
        st = _col("system").database.command("dbStats")
        used = float(st.get("storageSize", 0)) + float(st.get("indexSize", 0))
    except Exception:
        return None
    mb = round(used / (1024 * 1024), 1)
    pct = round(100 * mb / DB_LIMIT_MB) if DB_LIMIT_MB else 0
    return {"used_mb": mb, "limit_mb": DB_LIMIT_MB, "pct": pct, "warn": pct >= DB_WARN_PCT}


def storage_alert() -> str | None:
    """Once-a-week phone alert when storage passes DB_WARN_PCT."""
    u = db_usage()
    if not u or not u["warn"]:
        return None
    from agent_core import today
    wk = today().strftime("%G-W%V")
    if job_done("storage_alert", wk):
        return None
    mark_job_done("storage_alert", wk)
    return (f"💾 Database is {u['pct']}% full ({u['used_mb']} of {u['limit_mb']} MB). "
            "At 100% new logs stop saving. Download a full backup (menu) and ask me "
            "to clear old chat history or photos.")


def record_event(name: str) -> None:
    """Heartbeat — record the last time a job (e.g. a cron) ran."""
    try:
        _col("system").update_one(
            {"_id": name},
            {"$set": {"last": datetime.now(timezone.utc).isoformat()}},
            upsert=True,
        )
    except Exception as e:
        log.error(f"record_event({name}) failed: {e}")


def job_done(name: str, key: str | None = None) -> bool:
    """True if this job already completed for the given period key (default:
    today, IST). Lets crons be scheduled with multiple attempts — the first
    ping wakes a sleeping free-tier dyno, a later one does the work — without
    ever double-sending."""
    from agent_core import today_iso
    d = _col("system").find_one({"_id": f"done_{name}"})
    return bool(d and d.get("key") == (key or today_iso()))


def mark_job_done(name: str, key: str | None = None) -> None:
    from agent_core import today_iso
    try:
        _col("system").update_one(
            {"_id": f"done_{name}"},
            {"$set": {"key": key or today_iso()}},
            upsert=True,
        )
    except Exception as e:
        log.error(f"mark_job_done({name}) failed: {e}")


def get_event(name: str) -> str | None:
    try:
        d = _col("system").find_one({"_id": name})
        return d.get("last") if d else None
    except Exception:
        return None


def record_notify_failure(job: str, reason: str = "") -> None:
    """Remember the last time a scheduled message failed to send, so a silent
    delivery problem is visible in /status (the channel itself may be down, so
    we can't alert THROUGH it)."""
    try:
        _col("system").update_one(
            {"_id": "notify_failure"},
            {"$set": {"job": job, "reason": reason[:200],
                      "ts": datetime.now(timezone.utc).isoformat()}},
            upsert=True,
        )
    except Exception as e:
        log.error(f"record_notify_failure failed: {e}")


def clear_notify_failure() -> None:
    try:
        _col("system").delete_one({"_id": "notify_failure"})
    except Exception:
        pass


def last_notify_failure() -> dict | None:
    try:
        return _col("system").find_one({"_id": "notify_failure"})
    except Exception:
        return None


def alert_admin(text: str) -> bool:
    """Send an operational alert to the owner's Telegram."""
    if not ADMIN_CHAT:
        return False
    return send_telegram(f"⚠️ CoachxKeshav alert:\n{text}", ADMIN_CHAT)


def tool_usage_stats(n: int = 20) -> dict:
    """How often the coach's recent turns actually called a real data tool,
    vs. answered from context/guess alone (or the tool loop wasn't supported
    by the provider and fell back)."""
    try:
        docs = list(_col("tool_usage").find().sort("_id", -1).limit(n))
    except Exception:
        return {"count": 0}
    if not docs:
        return {"count": 0}
    used = sum(1 for d in docs if d.get("used_tools"))
    return {"count": len(docs), "used": used, "rate": round(100 * used / len(docs))}


def get_status() -> str:
    up = int(time.time() - _START_TS)
    h, m = up // 3600, (up % 3600) // 60
    lines = ["CoachxKeshav status", f"Uptime: {h}h {m}m"]

    ok = db_ok()
    lines.append(f"Database: {'OK' if ok else 'DOWN'}")
    if ok:
        usage = db_usage()
        if usage:
            lines.append(f"  Storage: {usage['used_mb']} MB of {usage['limit_mb']} MB "
                         f"({usage['pct']}%)" + (" ⚠️ nearly full" if usage["warn"] else ""))
        try:
            lines.append(f"Sessions logged: {len(load_log().get('sessions', []))}")
        except Exception as e:
            lines.append(f"DB read error: {e}")

    try:
        import llm
        lines.append(f"AI model: {llm.MODEL} @ {llm.LLM_BASE_URL} (vision: {llm.VISION_MODEL})"
                     + f", thinking: {llm.LLM_THINKING} (deep for weight/rep decisions)")
        if llm.last_error:
            lines.append(f"  ⚠️ Last AI error: {llm.last_error[:300]}")
    except Exception as e:
        lines.append(f"AI model: unavailable ({e})")

    stats = tool_usage_stats()
    if stats["count"]:
        lines.append(f"Tool-call usage (last {stats['count']} data-driven turns): "
                     f"{stats['used']}/{stats['count']} ({stats['rate']}%) actually fetched real data")
        if stats["rate"] < 50:
            lines.append("  ⚠️ Low tool-call rate — your model/provider may not support "
                         "function calling. Answers are likely falling back to context-only reasoning.")
    else:
        lines.append("Tool-call usage: no data yet — ask a data question (e.g. "
                     "'what's my best bench press?') to generate a sample.")

    # Outbound notification channel — the usual reason a scheduled message
    # "never arrives" is that this is misconfigured and failing silently.
    try:
        from notifier import notify_config
        cfg = notify_config()
        lines.append("")
        lines.append(f"Notifications: {cfg['channel']}"
                     + ("" if cfg["channel"] != "none" else " ⚠️"))
        if cfg["hint"]:
            lines.append("  " + cfg["hint"])
        fail = last_notify_failure()
        if fail:
            lines.append(f"  ⚠️ Last delivery failure: {fail.get('job')} at "
                         f"{fail.get('ts', '?')} — {fail.get('reason', '')}")
    except Exception as e:
        lines.append(f"Notifications: unknown ({e})")

    try:
        import scheduler
        st = scheduler.status()
        lines.append("")
        lines.append("Built-in scheduler: " + ("running" if st["running"] else
                     ("enabled, not started yet" if st["enabled"] else "off")))
        if st["enabled"]:
            lines.append("  Next: " + ", ".join(f"{r['name']} {r['next']}" for r in st["slots"]))
    except Exception as e:
        lines.append(f"Built-in scheduler: unknown ({e})")

    lines.append("")
    lines.append("Last runs:")
    for ev, label in [("cron_daily", "Daily nudge"),
                      ("cron_weekly", "Weekly report"),
                      ("cron_check", "Smart alerts"),
                      ("cron_backup", "Backup"),
                      ("cron_selfheal", "Self-heal"),
                      ("cron_plateau", "Plateau check"),
                      ("cron_evening", "Evening check-in"),
                      ("cron_spend", "Spending reminder")]:
        lines.append(f"  {label}: {get_event(ev) or 'never'}")
    lines.append(f"  Last SUCCESSFUL backup: {get_event('backup_ok') or 'never ⚠️'}")
    try:
        from errors import recent
        errs = recent(24, limit=5)
        lines.append("")
        lines.append(f"Errors (last 24 h): {sum(int(e['count']) for e in errs) if errs else 'none ✅'}")
        for e in errs:
            lines.append(f"  ×{e['count']} {e['message'][:140]}  [{e['where']}, {e['last']}]")
    except Exception as e:
        lines.append(f"Errors: unknown ({e})")
    return "\n".join(lines)


def ai_selfcheck() -> dict:
    """Actively probe the AI model with a tiny prompt. Catches a retired model
    or dead API key on the day it happens, even if nobody used the coach —
    the Aug 2026 model retirement went unnoticed for weeks without this."""
    try:
        import llm
    except Exception as e:
        return {"ok": False, "model": "?", "error": f"LLM not configured: {e}"[:300]}
    try:
        out = llm.chat([{"role": "user", "content": "Reply with the single word OK."}],
                       temperature=0)
    except Exception as e:
        return {"ok": False, "model": llm.MODEL, "error": str(e)[:300]}
    if not (out or "").strip():
        return {"ok": False, "model": llm.MODEL, "error": "empty reply from the model"}
    return {"ok": True, "model": llm.MODEL, "error": None}


def ai_outage_message(check: dict) -> str | None:
    """User-facing alert for a failed self-check (once per day)."""
    if check.get("ok"):
        return None
    if job_done("ai_outage_alert"):
        return None
    mark_job_done("ai_outage_alert")
    return ("⚠️ AI coach is down\n"
            f"Model {check.get('model')} failed its daily check: {check.get('error')}. "
            "Weight suggestions and logging still work; AI chat, swaps and reviews won't. "
            "Fix: check LLM_MODEL / LLM_API_KEY in Render, then open /status.")
