"""
CoachxKeshav — Flask web UI + WhatsApp (Twilio) + Discord bot on Render.
All message routing lives in messaging.process_message; this file is just transport.
Data persisted in MongoDB Atlas.
"""

import functools
import hmac
import logging
import os
import threading
import time
from collections import deque

import discord
from flask import Flask, jsonify, render_template, request
from flask import session as flask_session

from agent_core import (
    get_next_day,
    get_program,
    get_rotation,
    load_history,
    load_log,
    load_memory,
    load_profile,
    profile_complete,
    reset_history,
)
from messaging import (
    analyze_meal_photo,
    process_message,
    transcribe_and_process,
)
from reports import build_daily_nudge, build_weekly_report
from notifier import download_telegram_file, notify, send_telegram, send_telegram_document
from alerts import run_checks
from monitor import (alert_admin, clear_notify_failure, get_status, job_done,
                     mark_job_done, record_event, record_notify_failure)
from trust import export_all

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
try:
    import errors as _errors
    _errors.install()               # ERROR logs -> Mongo, surfaced in /status + daily digest
except Exception:
    pass
log = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────
DISCORD_TOKEN   = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
DISCORD_USER_ID = os.environ.get("DISCORD_USER_ID", "").strip()
FLASK_SECRET    = os.environ.get("FLASK_SECRET", "change-me").strip()
WEB_PASSWORD    = os.environ.get("WEB_PASSWORD", "").strip()
CRON_SECRET     = os.environ.get("CRON_SECRET", "").strip()

TWILIO_AUTH_TOKEN       = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
ALLOWED_WHATSAPP_NUMBER = os.environ.get("ALLOWED_WHATSAPP_NUMBER", "").strip()

TELEGRAM_CHAT_ID        = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
TELEGRAM_WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()

if not CRON_SECRET:
    log.warning("CRON_SECRET not set — /cron/* endpoints are open to anyone. "
                "Set it (and add ?secret=... to your cron pings) to lock them down.")


# Brute-force guard: after 10 failed password attempts from one IP within
# 5 minutes, reject further attempts from it until the window clears.
_AUTH_FAILS: dict[str, list] = {}


def _client_ip() -> str:
    return (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or request.remote_addr or "?")


SET_TYPES = {"warmup", "drop", "amrap", "failure"}


def _passkey_token_ok(tok: str) -> bool:
    try:
        from passkeys import token_valid
        return token_valid(FLASK_SECRET, tok)
    except Exception as e:
        log.warning(f"passkey token check failed: {e}")
        return False


def require_auth(f):
    """Check X-Password header sent by the JS frontend on every API call."""
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if not WEB_PASSWORD:
            return f(*args, **kwargs)
        if request.path == "/" or (request.method == "GET" and request.path in ("/health",)):
            return f(*args, **kwargs)
        ip  = _client_ip()
        now = time.time()
        fails = [t for t in _AUTH_FAILS.get(ip, []) if now - t < 300]
        if len(fails) >= 10:
            _AUTH_FAILS[ip] = fails
            return jsonify({"error": "too many attempts — wait a few minutes"}), 429
        pwd = request.headers.get("X-Password", "")
        tok = request.headers.get("X-Auth-Token", "")
        if hmac.compare_digest(pwd, WEB_PASSWORD) or (tok and _passkey_token_ok(tok)):
            _AUTH_FAILS.pop(ip, None)
            return f(*args, **kwargs)
        fails.append(now)
        _AUTH_FAILS[ip] = fails
        return jsonify({"error": "unauthorized"}), 401
    return decorated


# ── Flask web app ──────────────────────────────────────────────────────────────
flask_app = Flask(__name__)
flask_app.secret_key = FLASK_SECRET
flask_app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024   # voice notes are the largest upload


@flask_app.before_request
def _ensure_scheduler():
    """Fallback start for the built-in scheduler (gunicorn.conf.py normally
    starts it at boot). Idempotent; never runs under tests."""
    if flask_app.testing or "PYTEST_CURRENT_TEST" in os.environ:
        return
    try:
        import scheduler
        scheduler.start(flask_app)
    except Exception as e:
        log.warning(f"scheduler start failed: {e}")


@flask_app.route("/")
@require_auth
def index():
    return render_template("index.html")


# ── PWA: manifest, service worker, icon (served openly so the app can install) ─
@flask_app.route("/manifest.webmanifest")
def manifest():
    return jsonify({
        "name": "CoachxKeshav",
        "short_name": "CoachxKeshav",
        "description": "Your personal AI fitness & finance coach",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#0a0a0f",
        "theme_color": "#0a0a0f",
        "icons": [
            {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml",
             "purpose": "any maskable"},
        ],
    }), 200, {"Content-Type": "application/manifest+json"}


@flask_app.route("/sw.js")
def service_worker():
    js = """
const CACHE = 'coachxkeshav-v51';
// Web Push: rest-timer alerts and coach messages — fire even with the screen locked.
self.addEventListener('push', e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch {}
  e.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(cs => {
    // Only the rest timer is skipped while the app is on screen (the page
    // beeps itself). Coach messages must always show — the server has already
    // marked them sent, so dropping one here loses it for the day.
    if ((d.tag || 'rest-timer') === 'rest-timer' && cs.some(c => c.visibilityState === 'visible')) return;
    return self.registration.showNotification(d.title || 'Rest over — GO!', {
      body: d.body || 'Time for your next set.', tag: d.tag || 'rest-timer',
      renotify: true, requireInteraction: false, vibrate: [300, 120, 300, 120, 300],
      icon: '/icon.svg', badge: '/icon.svg', actions: d.actions || [],
      data: { url: d.url || '/', token: d.act_token || '' },
    });
  }));
});
self.addEventListener('notificationclick', e => {
  e.notification.close();
  const data = e.notification.data || {};
  // Button taps that act server-side (no app needed): signed one-day token.
  if (e.action && e.action !== 'open' && data.token) {
    e.waitUntil(fetch('/notify/action', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token: data.token, action: e.action }) })
      .then(r => r.json()).catch(() => ({ ok: false, message: 'No connection — try in the app' }))
      .then(r => self.registration.showNotification(r.ok ? '✓ ' + r.message : 'Couldn\u2019t do that', {
        body: r.ok ? '' : (r.message || ''), tag: 'action-ack', icon: '/icon.svg', silent: true })));
    return;
  }
  const url = data.url || '/';
  e.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(cs => {
    const c = cs.find(x => 'focus' in x);
    const q = new URL(url, self.location.origin).searchParams;
    if (c) { c.postMessage({ openTab: q.get('tab'), focus: q.get('focus') }); return c.focus(); }
    return self.clients.openWindow(url);
  }));
});
self.addEventListener('install', e => {
  self.skipWaiting();
  e.waitUntil(caches.open(CACHE).then(c => c.add('/')));
});
self.addEventListener('activate', e => {
  e.waitUntil(Promise.all([
    caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))),
    self.clients.claim(),
  ]));
});
self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;                 // never cache POSTs (chat/log)
  if (req.mode === 'navigate') {                    // app shell: network, fallback to cache
    e.respondWith(fetch(req).catch(() => caches.match('/')));
  }
});
""".strip()
    return js, 200, {"Content-Type": "application/javascript"}


@flask_app.route("/icon.svg")
def app_icon():
    svg = """
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#0a0a0f"/>
      <stop offset="1" stop-color="#12121a"/>
    </linearGradient>
    <filter id="glow" x="-50%" y="-50%" width="200%" height="200%">
      <feGaussianBlur stdDeviation="10" result="blur"/>
      <feMerge>
        <feMergeNode in="blur"/>
        <feMergeNode in="SourceGraphic"/>
      </feMerge>
    </filter>
  </defs>
  <!-- chamfered square -->
  <polygon points="56,0 456,0 512,56 512,456 456,512 56,512 0,456 0,56"
    fill="url(#bg)" stroke="#00ff88" stroke-width="6"/>
  <!-- bolt, neon green with magenta/cyan offset for chromatic aberration -->
  <path d="M286 90 160 300h84l-30 132 138-228h-86z" fill="#ff00ff" opacity="0.55" transform="translate(-4,0)"/>
  <path d="M286 90 160 300h84l-30 132 138-228h-86z" fill="#00d4ff" opacity="0.55" transform="translate(4,0)"/>
  <path d="M286 90 160 300h84l-30 132 138-228h-86z" fill="#00ff88" filter="url(#glow)"/>
</svg>
""".strip()
    return svg, 200, {"Content-Type": "image/svg+xml", "Cache-Control": "public, max-age=86400"}


@flask_app.route("/chat", methods=["POST"])
@require_auth
def chat_route():
    user_text = (request.json or {}).get("message", "").strip()
    if not user_text:
        return jsonify({"error": "empty message"}), 400
    try:
        reply = process_message(user_text, source="web")
    except Exception as e:
        log.error(f"Web chat error: {e}", exc_info=True)
        return jsonify({"error": "Something went wrong, please try again"}), 500
    return jsonify({"reply": reply})


@flask_app.route("/reset", methods=["POST"])
@require_auth
def reset_web():
    reset_history("web")
    return jsonify({"ok": True})


@flask_app.route("/chat_history")
@require_auth
def chat_history():
    return jsonify({"history": load_history("web")})


@flask_app.route("/day_info")
@require_auth
def day_info():
    profile = load_profile()
    if not profile_complete(profile):
        return jsonify({"day": "?", "name": "Setup", "focus": "Profile setup in progress"})
    workout_log = load_log()
    day = get_next_day(workout_log)
    p   = get_program().get(day, {})
    return jsonify({"day": day, "name": p.get("name", ""), "focus": p.get("focus", "")})


@flask_app.route("/dashboard")
@require_auth
def dashboard():
    """One-shot 'Today' home screen payload — aggregates everything so the
    landing view loads in a single request (matters on a cold free dyno)."""
    from datetime import timedelta
    from agent_core import (compute_targets, effective_calorie_target,
                            get_consecutive_workout_days, get_consistent_weeks,
                            get_weight_entries, is_rest_day, today as _today,
                            today_iso)
    from nutrition import today_totals
    from water import water_goal_ml, water_today
    from health import active_kcal_today, health_today
    from cardio import cardio_today_calories
    from checkin import recovery_summary

    profile = load_profile()
    if not profile_complete(profile):
        return jsonify({"ready": False})

    # Cron-free learning: opening the app triggers the weekly pass if it's due
    # (background, once per week) — so self-tuning happens without a scheduler.
    maybe_run_weekly_lazily()

    _active, _burn_src = active_kcal_today(profile)
    day_burned = int(_active) + int(cardio_today_calories() or 0)

    workout_log = load_log()
    sessions = workout_log.get("sessions", [])
    day = get_next_day(workout_log)
    p = get_program().get(day, {})
    now = _today()
    worked_out = any(s.get("date") == today_iso() for s in sessions)
    week_start = now - timedelta(days=now.weekday())
    dpw = profile.get("days_per_week", 6)

    targets = compute_targets(profile)
    nt = today_totals()
    wt = water_today()
    entries = get_weight_entries(load_memory())

    habits = _habit_rows()
    try:
        import quests as _quests
        quests_view = _quests.today_view()
    except Exception:
        log.exception("dashboard: quests failed")
        quests_view = None

    # 7-day activity strip (Mon..today's week window ending today)
    from agent_core import is_rest_day as _is_rest
    trained_dates = {s.get("date") for s in sessions}
    week_activity = []
    for i in range(6, -1, -1):
        dd = (now - timedelta(days=i))
        ds = dd.isoformat()
        week_activity.append({
            "date": ds, "dow": "MTWTFSS"[dd.weekday()],
            "trained": ds in trained_dates, "rest": _is_rest(ds),
            "today": ds == today_iso(),
        })

    return jsonify({
        "ready":       True,
        "name":        profile.get("name", ""),
        "week_activity": week_activity,
        "date":        today_iso(),
        "workout":     {"day": day, "name": p.get("name", ""), "focus": p.get("focus", ""),
                        "exercises": len(p.get("exercises", [])),
                        "done_today": worked_out, "rest_day": is_rest_day()},
        "water":       {"ml": wt["ml"], "goal": water_goal_ml(profile)},
        "nutrition":   {"calories": nt["calories"], "protein_g": nt["protein_g"],
                        "cal_target": effective_calorie_target(profile, targets),
                        "adjusted_target": effective_calorie_target(profile, targets) + day_burned,
                        "burned": day_burned,
                        "protein_target": targets["protein_target_g"],
                        "meals": nt["count"]},
        "habits":      habits,
        "quests":      quests_view,
        "health":      dict(health_today(), active_burn=_active, active_source=_burn_src),
        "recovery":    recovery_summary(log=workout_log),
        "streak":      get_consecutive_workout_days(workout_log),
        "consistent_weeks": get_consistent_weeks(workout_log, dpw),
        "sessions_this_week": sum(1 for s in sessions if s.get("date", "") >= week_start.isoformat()),
        "days_per_week": dpw,
        "last_weight": entries[-1][1] if entries else None,
    })


@flask_app.route("/stats")
@require_auth
def stats():
    from datetime import timedelta
    from agent_core import get_consecutive_workout_days, today as _today
    workout_log = load_log()
    mem         = load_memory()
    sessions    = workout_log.get("sessions", [])
    day         = get_next_day(workout_log)
    prog        = get_program()
    p           = prog.get(day, {})

    from agent_core import get_weight_entries
    entries = get_weight_entries(mem)
    last_weight = entries[-1][1] if entries else None

    today      = _today()
    week_start = today - timedelta(days=today.weekday())
    sessions_this_week = sum(
        1 for s in sessions if s.get("date", "") >= week_start.isoformat()
    )

    recent = []
    for s in reversed(sessions[-5:]):
        d = s.get("day", "?")
        recent.append({
            "day":       d,
            "name":      prog.get(d, {}).get("name", ""),
            "date":      s.get("date", ""),
            "weight":    s.get("body_weight_kg"),
            "duration":  s.get("duration_min"),
            "exercises": len(s.get("exercises", [])),
            "detail":    [{"name":   e.get("name"),
                           "weight": e.get("weight"),
                           "reps":   e.get("reps_done"),
                           "note":   e.get("note"),
                           "rpe":    e.get("rpe"),
                           "superset": e.get("superset"),
                           "sets":   e.get("sets") if isinstance(e.get("sets"), list) else None}
                          for e in s.get("exercises", [])],
        })

    from agent_core import get_consistent_weeks
    from progression import detect_plateaus, session_volume, weekly_volume
    profile = load_profile() or {}
    dpw = profile.get("days_per_week", 6)

    # Training calendar (GitHub-style): every day from the Monday of the week
    # of your first session (min 5 weeks, max ~1 year) to today.
    vol_by_date = {}
    for s in sessions:
        d = s.get("date", "")
        if d:
            vol_by_date[d] = vol_by_date.get(d, 0) + session_volume(s)
    from datetime import date as _date
    first = min((d for d in vol_by_date), default=None)
    try:
        start = _date.fromisoformat(first) if first else today - timedelta(days=34)
    except ValueError:
        start = today - timedelta(days=34)
    start = max(min(start, today - timedelta(days=34)), today - timedelta(days=370))
    start -= timedelta(days=start.weekday())            # align to Monday
    heatmap = []
    dd = start
    while dd <= today:
        ds = dd.isoformat()
        heatmap.append({"date": ds, "volume": round(vol_by_date.get(ds, 0)),
                        "dow": dd.weekday()})
        dd += timedelta(days=1)
    trained = sorted(d for d, v in vol_by_date.items() if d <= today.isoformat())
    best_run = run = 0
    prev = None
    for ds in trained:
        cur = _date.fromisoformat(ds)
        run = run + 1 if prev and (cur - prev).days == 1 else 1
        best_run = max(best_run, run)
        prev = cur
    heatmap_meta = {
        "training_days": len(trained),
        "first_date": trained[0] if trained else None,
        "span_days": ((today - _date.fromisoformat(trained[0])).days + 1) if trained else 0,
        "best_streak": best_run,
        "total_kg": round(sum(vol_by_date.values())),
    }

    # Body-weight change over the current week
    wk_entries = [w for w in entries if w[0] >= week_start.isoformat()]
    weight_delta = round(wk_entries[-1][1] - wk_entries[0][1], 1) if len(wk_entries) >= 2 else None

    return jsonify({
        "total_sessions":     len(sessions),
        "last_weight":        last_weight,
        "weight_delta_week":  weight_delta,
        "next_day":           day,
        "next_name":          p.get("name", ""),
        "sessions_this_week": sessions_this_week,
        "days_per_week":      dpw,
        "streak":             get_consecutive_workout_days(workout_log),
        "consistent_weeks":   get_consistent_weeks(workout_log, dpw),
        "recent_sessions":    recent,
        "plateaus":           detect_plateaus(workout_log),
        "volume":             weekly_volume(workout_log),
        "heatmap":            heatmap,
        "heatmap_meta":       heatmap_meta,
    })


@flask_app.route("/today_program")
@require_auth
def today_program():
    from agent_core import get_last_session_for_day, today_iso, warmup_weight_for
    from progression import alternatives_for, autoregulate, get_autodeload_flags, suggest_next
    from learned_params import get_param
    from checkin import recovery_score
    profile = load_profile()
    if not profile_complete(profile):
        return jsonify({"ready": False})
    workout_log = load_log()
    prog = get_program()
    rotation = get_rotation()
    scheduled = get_next_day(workout_log)
    # ?day=X: train a different program day today WITHOUT shifting the plan
    # (the session is logged out_of_order and the rotation stays put).
    want = (request.args.get("day") or "").strip()
    day  = want if want in rotation else scheduled
    p    = prog.get(day, {})
    last = get_last_session_for_day(workout_log, day)
    linked = set(((profile or {}).get("supersets") or {}).get(day, []))
    from settings import get_settings, rest_seconds_for
    app_settings = get_settings()
    try:
        from progression import variation_suggestions
        variations = variation_suggestions(workout_log, [e["name"] for e in p.get("exercises", [])])
    except Exception as e:
        log.warning(f"variation suggestions failed: {e}")
        variations = {}
    from mesocycle import apply_block_sets, mesocycle_status
    block = mesocycle_status(workout_log)
    deload_week = block["is_deload_week"]
    block_extra = apply_block_sets(p.get("exercises", []), block["extra_sets"])
    autoflags   = set(get_autodeload_flags())
    deload_week_factor = get_param("deload_week_factor")
    deload_flag_factor = get_param("deload_flag_factor")
    readiness, _rec_reasons = recovery_score(log=workout_log)

    # Rotation status: the most recent session by date (for the status line)
    sessions = workout_log.get("sessions", [])
    last_logged = None
    if sessions:
        idx = max(range(len(sessions)), key=lambda i: (sessions[i].get("date", ""), i))
        s = sessions[idx]
        last_logged = {"day": s.get("day"), "date": s.get("date"),
                       "name": prog.get(s.get("day"), {}).get("name", "")}
    exercises = []
    for ex_i, ex in enumerate(p.get("exercises", [])):
        prev = None
        if last:
            prev = next((e for e in last.get("exercises", []) if e["name"] == ex["name"]), None)
        hist = []
        for s in reversed(sessions):
            e = next((x for x in s.get("exercises", []) if x.get("name") == ex["name"]), None)
            if e:
                hist.append({"date": s.get("date"), "weight": e.get("weight"),
                             "reps": e.get("reps_done")})
            if len(hist) >= 5:
                break
        # Deload week (learned factor, default ~60% of normal); a per-exercise
        # plateau flag is a lighter learned touch (default ~10%). Week takes
        # precedence when both apply.
        deload_factor = deload_week_factor if deload_week else (
            deload_flag_factor if ex["name"] in autoflags else None)
        suggestion = suggest_next(ex["rep_range"],
                                  prev.get("weight") if prev else None,
                                  prev.get("reps_done") if prev else None,
                                  deload_factor=deload_factor)
        # Daily autoregulation: ease today's target to recovery readiness
        # (only backs off; skipped during a scheduled deload).
        if not deload_week:
            suggestion = autoregulate(suggestion, readiness)
        exercises.append({
            "name":          ex["name"],
            "sets":          ex["sets"] + block_extra[ex_i],
            "block_extra_sets": block_extra[ex_i],
            "rep_range":     ex["rep_range"],
            "scheme":        ex.get("scheme"),
            "last_weight":   prev.get("weight") if prev else None,
            "last_reps":     prev.get("reps_done") if prev else None,
            "warmup_weight": warmup_weight_for((suggestion or {}).get("weight")
                                               if suggestion else (prev.get("weight") if prev else None)),
            "alternatives":  alternatives_for(ex["name"]),
            "suggestion":    suggestion,
            "history":       hist,
            "superset_linked": ex["name"] in linked,
            "rest_s":        rest_seconds_for(ex["name"], app_settings),
            "variation":     variations.get(ex["name"]),
        })
    # Week-ahead preview: every rotation day with its exercises + last weights,
    # so tapping a rotation chip can show what's coming.
    week = []
    for d0 in rotation:
        pd = prog.get(d0, {})
        lastd = get_last_session_for_day(workout_log, d0)
        exs = []
        for ex in pd.get("exercises", []):
            prev0 = next((e for e in (lastd or {}).get("exercises", [])
                          if e.get("name") == ex["name"]), None)
            exs.append({"name": ex["name"],
                        "target": ex.get("scheme") or f"{ex['sets']}x{ex['rep_range']}",
                        "last_weight": prev0.get("weight") if prev0 else None})
        week.append({"day": d0, "name": pd.get("name", ""), "focus": pd.get("focus", ""),
                     "exercises": exs})

    from agent_core import get_consecutive_workout_days, is_rest_day
    consec = get_consecutive_workout_days(workout_log)
    return jsonify({"ready": True, "day": day, "name": p.get("name", ""),
                    "scheduled_day": scheduled, "override": day != scheduled,
                    "settings": app_settings,
                    "today": today_iso(), "last_logged": last_logged,
                    "warmup": p.get("warmup", ""),
                    "rotation": [{"day": d0, "name": prog.get(d0, {}).get("name", "")}
                                 for d0 in rotation],
                    "week": week,
                    "deload": deload_week,
                    "block": block,
                    "readiness": readiness,
                    "autoregulated": (not deload_week and readiness is not None
                                      and readiness <= get_param("autoreg_threshold")),
                    "autodeload": get_autodeload_flags(),
                    "rest_day": is_rest_day(),
                    "rest_suggested": consec >= max(3, len(rotation)),
                    "consecutive_days": consec,
                    "exercises": exercises})


@flask_app.route("/suggest_exercise")
@require_auth
def suggest_exercise_route():
    """On-demand AI suggestion for one exercise, from its full history."""
    from progression import ai_suggest_exercise
    name = (request.args.get("name") or "").strip()
    if not name:
        return jsonify({"error": "missing exercise name"}), 400
    rep_range = (request.args.get("rep_range") or "8-12").strip()
    return jsonify(ai_suggest_exercise(name, rep_range))


@flask_app.route("/swap_alternatives")
@require_auth
def swap_alternatives_route():
    """AI-picked equipment- and injury-aware swaps for one exercise."""
    from progression import ai_swap_alternatives
    name = (request.args.get("name") or "").strip()
    if not name:
        return jsonify({"error": "missing exercise name"}), 400
    return jsonify({"alternatives": ai_swap_alternatives(name)})


@flask_app.route("/rest_day", methods=["POST"])
@require_auth
def rest_day_route():
    """Toggle today as a rest day from the Workout tab."""
    from agent_core import is_rest_day, mark_rest_day, unmark_rest_day
    if is_rest_day():
        unmark_rest_day()
        return jsonify({"ok": True, "rest_day": False})
    mark_rest_day()
    return jsonify({"ok": True, "rest_day": True})


@flask_app.route("/program", methods=["GET", "POST"])
@require_auth
def program_route():
    """Get or save the training program (custom or default) for the builder."""
    from agent_core import (get_program, program_is_custom, reset_program,
                            save_program)
    if request.method == "POST":
        data = request.json or {}
        if data.get("reset"):
            reset_program()
            return jsonify({"ok": True, "reset": True})
        ok, msg = save_program(data.get("days") or [])
        if not ok:
            return jsonify({"error": msg}), 400
        return jsonify({"ok": True})
    prog = get_program()
    days = [{"id": did, "name": d.get("name", ""), "focus": d.get("focus", ""),
             "warmup": d.get("warmup", ""),
             "exercises": [{"name": e.get("name"),
                            "sets": e.get("sets", 3),
                            "rep_range": e.get("rep_range", "8-12")}
                           for e in d.get("exercises", [])]}
            for did, d in prog.items()]
    return jsonify({"days": days, "is_custom": program_is_custom()})


@flask_app.route("/exercise_library")
@require_auth
def exercise_library_route():
    from agent_core import exercise_library
    # Your program's lifts + known swaps first, then every home-doable
    # exercise from the demo library (so new picks get an exact demo).
    from exercise_db import home_exercise_names
    mine = exercise_library()
    seen = {n.lower() for n in mine}
    extra = [n for n in home_exercise_names() if n.lower() not in seen]
    return jsonify({"exercises": mine + extra, "library_count": len(extra)})


@flask_app.route("/chart_data")
@require_auth
def chart_data():
    """Series for the Progress tab charts: weight trend, weekly volume,
    and per-exercise top weight over time."""
    from datetime import datetime, timedelta
    from progression import session_volume

    from agent_core import get_weight_entries
    mem      = load_memory()
    sessions = load_log().get("sessions", [])

    weight = [{"date": d, "kg": w} for d, w in get_weight_entries(mem)]

    # Weekly volume (last 8 weeks, keyed by Monday)
    by_week = {}
    for s in sessions:
        try:
            d = datetime.strptime(s.get("date", ""), "%Y-%m-%d").date()
        except ValueError:
            continue
        wk = (d - timedelta(days=d.weekday())).isoformat()
        by_week[wk] = by_week.get(wk, 0) + session_volume(s)
    volume = [{"week": k, "kg": round(v)} for k, v in sorted(by_week.items())][-8:]

    # Per-exercise top weight + estimated 1RM (Epley) per session date
    from agent_core import _num
    ex_hist: dict[str, list] = {}
    for s in sessions:
        d = s.get("date", "")
        for e in s.get("exercises", []):
            name = e.get("name")
            w = _num(e.get("weight"))
            r = _num(e.get("reps_done"))
            if name and w > 0:
                point = {"date": d, "kg": w}
                if r > 0:
                    point["e1rm"] = round(w * (1 + r / 30), 1)
                ex_hist.setdefault(name, []).append(point)
    exercises = {n: sorted(v, key=lambda x: x["date"])
                 for n, v in ex_hist.items() if len(v) >= 2}

    return jsonify({"weight": weight, "volume": volume, "exercises": exercises})


def _save_progress_photo(b64: str, mime: str = "image/jpeg") -> None:
    """Store a progress photo (base64) and trim the collection to the last 60."""
    from agent_core import _col, today_iso
    col = _col("photos")
    col.insert_one({"date": today_iso(), "mime": mime, "b64": b64})
    for pid in photos_to_prune(list(col.find({}, {"b64": 0}))):
        col.delete_one({"_id": pid})


PHOTO_MAX = 60
PHOTO_RECENT_DAYS = 90


def photos_to_prune(docs: list[dict]) -> list:
    """Which photo ids to delete. This used to drop the OLDEST photos past 60
    — i.e. your day-1 'before' photo went first. Now: the first photo is kept
    forever, everything from the last 90 days is kept, and older ones thin to
    one per month. Only if still over the cap do the oldest thinned ones go."""
    from datetime import timedelta
    from agent_core import today as _today
    docs = sorted(docs, key=lambda x: (x.get("date", ""), str(x.get("_id"))))
    if not docs:
        return []
    cutoff = (_today() - timedelta(days=PHOTO_RECENT_DAYS)).isoformat()
    keep, seen_months, drop = {docs[0]["_id"]}, set(), []
    for d in docs[1:]:
        date = d.get("date", "")
        if date >= cutoff:
            keep.add(d["_id"])
        elif date[:7] not in seen_months:
            seen_months.add(date[:7])
            keep.add(d["_id"])
        else:
            drop.append(d["_id"])
    kept = [d for d in docs if d["_id"] in keep]
    excess = len(kept) - PHOTO_MAX
    if excess > 0:
        drop += [d["_id"] for d in kept[1:1 + excess]]   # never the first photo
    return drop


@flask_app.route("/photos", methods=["GET", "POST"])
@require_auth
def photos():
    from agent_core import _col
    if request.method == "POST":
        import base64
        data = request.json or {}
        b64  = str(data.get("b64", ""))
        mime = data.get("mime", "image/jpeg")
        if not b64:
            return jsonify({"error": "no image"}), 400
        if len(b64) > 1_200_000:      # ~900 KB binary
            return jsonify({"error": "image too large — try again"}), 400
        if not mime.startswith("image/"):
            return jsonify({"error": "not an image"}), 400
        try:
            if not base64.b64decode(b64, validate=True):
                raise ValueError
        except Exception:
            return jsonify({"error": "corrupt image data"}), 400
        _save_progress_photo(b64, mime)
        return jsonify({"ok": True})
    metas = [{"id": str(d.get("_id")), "date": d.get("date", "")}
             for d in sorted(_col("photos").find(), key=lambda x: x.get("date", ""))]
    return jsonify({"photos": metas})


@flask_app.route("/photo/<pid>")
@require_auth
def photo(pid):
    import base64
    from bson import ObjectId
    from agent_core import _col
    doc = None
    try:
        doc = _col("photos").find_one({"_id": ObjectId(pid)})
    except Exception:
        pass
    if doc is None:
        doc = _col("photos").find_one({"_id": pid})
    if not doc:
        return "not found", 404
    try:
        raw = base64.b64decode(doc.get("b64", ""))
    except Exception:
        return "corrupt image", 500
    return raw, 200, {"Content-Type": doc.get("mime", "image/jpeg"),
                      "Cache-Control": "private, max-age=86400"}


# ── Habits ─────────────────────────────────────────────────────────────────────
def _habit_rows() -> list[dict]:
    from datetime import datetime as _dt, timedelta as _td
    from agent_core import _col, today
    names = [d["_id"] for d in _col("habits").find()]
    logs: dict[str, set] = {}
    for l in _col("habit_log").find():
        if l.get("name") and l.get("date"):
            try:
                logs.setdefault(l["name"], set()).add(
                    _dt.strptime(l["date"], "%Y-%m-%d").date())
            except ValueError:
                pass
    now = today()
    out = []
    for name in sorted(names):
        dates = logs.get(name, set())
        anchor = now if now in dates else (now - _td(days=1))
        streak, d = 0, anchor
        while d in dates:
            streak += 1
            d -= _td(days=1)
        out.append({"name": name, "done_today": now in dates, "streak": streak})
    return out


@flask_app.route("/habits")
@require_auth
def habits():
    return jsonify({"habits": _habit_rows()})


@flask_app.route("/habit_toggle", methods=["POST"])
@require_auth
def habit_toggle():
    from agent_core import _col, today_iso
    name = ((request.json or {}).get("name") or "").strip()
    if not name or not _col("habits").find_one({"_id": name}):
        return jsonify({"error": "unknown habit"}), 400
    existing = [l for l in _col("habit_log").find()
                if l.get("name") == name and l.get("date") == today_iso()]
    if existing:
        for l in existing:
            _col("habit_log").delete_one({"_id": l["_id"]})
    else:
        _col("habit_log").insert_one({"date": today_iso(), "name": name})
    return jsonify({"ok": True, "habits": _habit_rows()})


# ── Daily quests (habits with XP, stats and the 66-day program) ──────────────
@flask_app.route("/quests")
@require_auth
def quests_today():
    import quests
    d, err = quests.parse_view_date(request.args.get("date"))
    if not d:
        return jsonify({"error": err}), 400
    v = quests.today_view(d)
    v["habits"] = [{k: h[k] for k in ("name", "stat", "kind", "rule", "target", "xp",
                                      "days", "start_week", "status")}
                   for h in quests.all_habits()]
    v["graduation"] = quests.graduation_summary()
    return jsonify(v)


@flask_app.route("/quests/stats")
@require_auth
def quests_stats():
    import quests
    return jsonify(quests.stats_view())


@flask_app.route("/quest_toggle", methods=["POST"])
@require_auth
def quest_toggle():
    import quests
    body = request.json or {}
    ok, res = quests.toggle(body.get("name") or "", body.get("date"))
    if not ok:
        return jsonify({"error": res}), 400
    return jsonify({"ok": True, "quests": quests.today_view()})


@flask_app.route("/quest_skip", methods=["POST"])
@require_auth
def quest_skip():
    import quests
    body = request.json or {}
    ok, res = quests.set_skip(body.get("name") or "", body.get("skip", True) is not False)
    if not ok:
        return jsonify({"error": res}), 400
    return jsonify({"ok": True, "quests": quests.today_view()})


@flask_app.route("/quests/program", methods=["POST"])
@require_auth
def quests_program():
    import quests
    body = request.json or {}
    action = body.get("action")
    if action == "start":
        ok, res = quests.start_program(body.get("start_date") or "today")
    elif action == "pause":
        ok, res = quests.add_pause(body.get("start") or "", body.get("end") or "")
    elif action == "resume":
        ok, res = quests.end_pause()
    elif action == "hard_mode":
        ok, res = quests.set_hard_mode(bool(body.get("on")))
    else:
        return jsonify({"error": "unknown action"}), 400
    if not ok:
        return jsonify({"error": res}), 400
    return jsonify({"ok": True, "message": res, "quests": quests.today_view()})


@flask_app.route("/quests/library", methods=["GET", "POST"])
@require_auth
def quests_library():
    import quests
    if request.method == "POST":
        ids = (request.json or {}).get("ids") or []
        if not isinstance(ids, list):
            return jsonify({"error": "ids must be a list"}), 400
        added, problems = quests.add_from_library([str(i) for i in ids][:20])
        if not added:
            return jsonify({"error": "; ".join(problems) or "nothing to add"}), 400
        return jsonify({"ok": True, "added": added, "problems": problems,
                        "library": quests.library_view()})
    return jsonify(quests.library_view())


@flask_app.route("/quests/habit", methods=["POST"])
@require_auth
def quests_habit():
    import quests
    body = request.json or {}
    name = (body.get("name") or "").strip()
    if body.get("archive"):
        ok, res = quests.archive_habit(name)
    else:
        ok, res = quests.save_habit(name, stat=body.get("stat"), xp=body.get("xp"),
                                    target=body.get("target"), days=body.get("days"))
    if not ok:
        return jsonify({"error": res}), 400
    return jsonify({"ok": True, "name": res})


@flask_app.route("/measurements")
@require_auth
def measurements():
    """Body measurement series per part, for the Progress tab chart."""
    from agent_core import _col
    series: dict[str, list] = {}
    for d in sorted(_col("measurements").find(), key=lambda x: x.get("date", "")):
        part, cm = d.get("part"), d.get("cm")
        if part and cm:
            series.setdefault(part, []).append({"date": d.get("date", ""), "cm": float(cm)})
    latest = {p: v[-1] for p, v in series.items() if v}
    return jsonify({"series": series, "latest": latest})


@flask_app.route("/goals_data")
@require_auth
def goals_data():
    """Goal progress bars: current vs target with % progress and projection note."""
    from goals import _best_lift, _project_lift, _project_weight, _weight_series, get_goals
    out = []
    for g in get_goals():
        target = float(g.get("target") or 0)
        if g.get("kind") == "weight":
            series = [x for x in _weight_series()
                      if not g.get("created") or x[0].isoformat() >= g["created"]] or _weight_series()
            if not series or not target:
                continue
            start, current = series[0][1], series[-1][1]
            total = abs(target - start)
            pct = 100 if total < 1e-9 else max(0, min(100, (1 - abs(target - current) / total) * 100))
            out.append({"kind": "weight", "label": f"Body weight → {target:g} kg",
                        "current": current, "target": target, "unit": "kg",
                        "pct": round(pct), "note": _project_weight(g),
                        "by_date": g.get("by_date")})
        else:
            if not (g.get("exercise") or "").strip() or not target:
                continue        # malformed legacy goal — nothing meaningful to show
            best = _best_lift(g["exercise"])
            current = best[1] if best else 0
            pct = max(0, min(100, current / target * 100))
            out.append({"kind": "lift", "label": f"{g.get('exercise', '?')} → {target:g} kg",
                        "current": current, "target": target, "unit": "kg",
                        "pct": round(pct), "note": _project_lift(g), "by_date": g.get("by_date")})
    return jsonify({"goals": out})


@flask_app.route("/achievements")
@require_auth
def achievements():
    """Milestone badges computed from real data."""
    from progression import session_volume
    sessions = load_log().get("sessions", [])
    mem = load_memory()

    from datetime import datetime as _dt
    dates = set()
    for s in sessions:
        try:
            dates.add(_dt.strptime(s.get("date", ""), "%Y-%m-%d").date())
        except (ValueError, TypeError):
            pass
    best_streak, run = 0, 0
    prev = None
    for d in sorted(dates):
        run = run + 1 if (prev and (d - prev).days == 1) else 1
        best_streak = max(best_streak, run)
        prev = d

    total_volume = round(sum(session_volume(s) for s in sessions))
    metrics = [
        ("🏋️", "sessions",   len(sessions),                      [10, 25, 50, 100, 200]),
        ("🔥", "day streak", best_streak,                         [3, 6, 12, 24]),
        ("🏆", "PRs",        len(mem.get("personal_records", [])), [5, 15, 30, 60]),
        ("⚖️", "weigh-ins",  len(mem.get("weight_log", [])),      [4, 12, 26, 52]),
        ("🌋", "kg lifted",  total_volume,                        [10_000, 50_000, 150_000, 500_000]),
    ]
    badges = []
    for icon, label, value, thresholds in metrics:
        for t in thresholds:
            badges.append({"icon": icon, "label": f"{t:,} {label}",
                           "achieved": value >= t, "value": value, "target": t})
    return jsonify({"badges": badges})


@flask_app.route("/export_csv")
@require_auth
def export_csv():
    """Download workouts / expenses / meals / weight as CSV."""
    import csv
    import io
    from agent_core import _col
    what = request.args.get("what", "workouts")
    buf = io.StringIO()
    w = csv.writer(buf)
    if what == "workouts":
        w.writerow(["date", "day", "exercise", "top_weight_kg", "top_reps",
                    "sets", "body_weight_kg", "duration_min"])
        for s in load_log().get("sessions", []):
            for e in s.get("exercises", []):
                sets = ";".join(f"{x.get('weight')}x{x.get('reps')}"
                                for x in (e.get("sets") or []) if isinstance(x, dict))
                w.writerow([s.get("date"), s.get("day"), e.get("name"), e.get("weight"),
                            e.get("reps_done"), sets, s.get("body_weight_kg"),
                            s.get("duration_min")])
    elif what == "expenses":
        w.writerow(["date", "amount", "category", "description", "note"])
        for d in sorted(_col("expenses").find(), key=lambda x: x.get("date", "")):
            w.writerow([d.get("date"), d.get("amount"), d.get("category"),
                        d.get("description"), d.get("note")])
    elif what == "meals":
        w.writerow(["date", "description", "calories", "protein_g"])
        for d in sorted(_col("meals").find(), key=lambda x: x.get("date", "")):
            w.writerow([d.get("date"), d.get("description"), d.get("calories"),
                        d.get("protein_g")])
    elif what == "weight":
        from agent_core import get_weight_entries
        w.writerow(["date", "kg"])
        for d, kg in get_weight_entries(load_memory()):
            w.writerow([d, kg])
    else:
        return jsonify({"error": "unknown export"}), 400
    return buf.getvalue(), 200, {
        "Content-Type": "text/csv; charset=utf-8",
        "Content-Disposition": f"attachment; filename=coachx_{what}.csv",
    }


@flask_app.route("/weekly_summary")
@require_auth
def weekly_summary():
    """Deterministic weekly recap data for the printable summary view."""
    from reports import weekly_summary_data
    try:
        offset = max(0, min(52, int(request.args.get("offset", "0"))))
    except (TypeError, ValueError):
        offset = 0
    return jsonify(weekly_summary_data(offset))


_STRENGTH_BANDS = [(0.12, "Beginner"), (0.20, "Novice"), (0.30, "Intermediate"),
                   (0.42, "Advanced")]


def _strength_level(e1rm: float, bodyweight: float) -> tuple[str, float] | None:
    """Rough level from estimated-1RM-per-dumbbell vs bodyweight (a guide, not
    a barbell standard — dumbbell lifts are single-hand)."""
    if not bodyweight or e1rm <= 0:
        return None
    ratio = e1rm / bodyweight
    level = "Elite"
    for thr, name in _STRENGTH_BANDS:
        if ratio < thr:
            level = name
            break
    return level, round(ratio, 2)


@flask_app.route("/learned_params")
@require_auth
def learned_params_view():
    """Transparency: every adaptive parameter the coach has learned, with the
    reason and when — so the user can see (and reset) how it's tuned itself."""
    from learned_params import all_params
    params = all_params()
    return jsonify({"params": params,
                    "learned_count": sum(1 for p in params if p["learned"])})


@flask_app.route("/reset_param", methods=["POST"])
@require_auth
def reset_param_view():
    """Undo one learned parameter back to its built-in default."""
    from learned_params import reset_param, PARAM_SPECS
    key = (request.get_json(silent=True) or {}).get("key") or request.args.get("key")
    if key not in PARAM_SPECS:
        return jsonify({"error": "unknown param"}), 400
    reset_param(key)
    return jsonify({"ok": True, "key": key})


@flask_app.route("/reflect_now", methods=["POST"])
@require_auth
def reflect_now_view():
    """Manually run the self-tuning reflection loop (normally weekly). Grades
    any due past decisions first so the tuner sees fresh outcomes."""
    from learned_params import reflect_and_tune
    try:
        from feedback import evaluate_interventions
        evaluate_interventions()
    except Exception as e:
        log.error(f"reflect_now grading failed: {e}")
    try:
        report = reflect_and_tune()
    except Exception as e:
        log.error(f"reflect_now failed: {e}")
        return jsonify({"error": "self-tuning failed"}), 500
    return jsonify({"report": report or "No changes — current settings still fit your data."})


@flask_app.route("/interventions")
@require_auth
def interventions_view():
    """Transparency: how the coach's own past decisions actually turned out."""
    from feedback import intervention_summary
    from agent_core import _col
    graded = [d for d in _col("interventions").find({"evaluated": True})
              if d.get("outcome") in ("improved", "worse")]
    graded.sort(key=lambda d: d.get("evaluated_date", ""), reverse=True)
    rows = [{"kind": d["kind"], "key": d.get("key"), "outcome": d["outcome"],
             "date": d.get("date"), "evaluated_date": d.get("evaluated_date")}
            for d in graded[:20]]
    pending = _col("interventions").find({"evaluated": False})
    return jsonify({"summary": intervention_summary(),
                    "graded": rows, "pending": len(list(pending))})


@flask_app.route("/money_insights")
@require_auth
def money_insights_view():
    """Month-end spend forecast + detected recurring charges."""
    from expense_core import spending_forecast, detect_recurring
    recurring = detect_recurring()
    return jsonify({
        "forecast": spending_forecast(),
        "recurring": recurring,
        "recurring_monthly_total": round(sum(r["monthly"] for r in recurring)),
    })


@flask_app.route("/pr_predictions")
@require_auth
def pr_predictions_view():
    """Projected next strength milestone per lift, from its e1RM trend."""
    from progression import pr_predictions
    return jsonify({"predictions": pr_predictions()})


@flask_app.route("/mesocycle")
@require_auth
def mesocycle_view():
    """Where the user is in their current training block (periodization)."""
    from mesocycle import mesocycle_status
    return jsonify(mesocycle_status())


# ── Journey report (whole-history review) ────────────────────────────────────
@flask_app.route("/journey")
@require_auth
def journey_route():
    from journey import journey_report
    try:
        return jsonify(journey_report())
    except Exception as e:
        log.error(f"journey report failed: {e}", exc_info=True)
        return jsonify({"error": "Could not build the report."}), 500


@flask_app.route("/journey/coach", methods=["POST"])
@require_auth
def journey_coach_route():
    from journey import coach_take, journey_report
    r = journey_report()
    if r.get("empty"):
        return jsonify({"error": "Log some workouts first."}), 400
    try:
        text = coach_take(r)
    except Exception as e:
        log.warning(f"journey coach take failed: {e}")
        return jsonify({"error": "Coach is unavailable right now — the numbers above still stand."}), 503
    return jsonify({"text": text or "No comment from the coach this time."})


# ── Variation swap (lift stuck for a block) ──────────────────────────────────
@flask_app.route("/program/swap", methods=["POST"])
@require_auth
def program_swap():
    from agent_core import get_rotation, swap_exercise_in_program
    from trust import record_audit
    d = request.json or {}
    day, old, new = str(d.get("day") or ""), str(d.get("from") or ""), str(d.get("to") or "")
    if day not in get_rotation() or not old or not new:
        return jsonify({"ok": False, "error": "bad request"}), 400
    if not swap_exercise_in_program(day, old, new):
        return jsonify({"ok": False, "error": f"{old} isn't on Day {day}"}), 400
    record_audit("program", f"Day {day}: swapped {old} -> {new}")
    return jsonify({"ok": True, "message": f"Day {day} now has {new} instead of {old}."})


@flask_app.route("/program/variation_dismiss", methods=["POST"])
@require_auth
def variation_dismiss():
    from datetime import timedelta
    from agent_core import save_profile, today
    name = str((request.json or {}).get("name") or "")[:60]
    if not name:
        return jsonify({"ok": False}), 400
    prof = load_profile() or {}
    vd = dict(prof.get("variation_dismissed") or {})
    vd[name] = (today() + timedelta(days=28)).isoformat()     # ask again in 4 weeks
    save_profile({"variation_dismissed": vd})
    return jsonify({"ok": True})


# ── Settings (equipment + auto rest) ─────────────────────────────────────────
@flask_app.route("/settings", methods=["GET", "POST"])
@require_auth
def settings_route():
    from settings import get_settings, update_settings
    if request.method == "GET":
        return jsonify(get_settings())
    ok, msg, cur = update_settings(request.json or {})
    return jsonify({"ok": ok, "message": msg, "settings": cur}), (200 if ok else 400)


# ── Rest-timer push notifications (Web Push) ─────────────────────────────────
def _origin() -> str:
    return request.headers.get("Origin") or request.host_url.rstrip("/")


@flask_app.route("/push/key")
@require_auth
def push_key():
    from push import public_key
    try:
        return jsonify({"key": public_key()})
    except Exception as e:
        log.error(f"VAPID key error: {e}")
        return jsonify({"error": "push unavailable"}), 503


@flask_app.route("/push/subscribe", methods=["POST"])
@require_auth
def push_subscribe():
    from push import save_subscription
    ok = save_subscription((request.json or {}).get("subscription") or {}, _origin())
    return jsonify({"ok": ok}), (200 if ok else 400)


@flask_app.route("/push/rest", methods=["POST"])
@require_auth
def push_rest():
    """Start (or restart) the server-side rest alert for this device."""
    from push import schedule_rest
    data = request.json or {}
    try:
        secs = float(data.get("seconds") or 0)
    except (TypeError, ValueError):
        secs = 0
    if secs <= 0:
        return jsonify({"error": "seconds required"}), 400
    ok = schedule_rest(data.get("subscription") or {}, _origin(), secs)
    return jsonify({"ok": ok}), (200 if ok else 400)


@flask_app.route("/push/cancel", methods=["POST"])
@require_auth
def push_cancel():
    from push import cancel_rest
    sub = (request.json or {}).get("subscription") or {}
    if sub:
        cancel_rest(sub)
    return jsonify({"ok": True})


# ── Exercise demos (public-domain free-exercise-db) ──────────────────────────
@flask_app.route("/exercise_demo")
@require_auth
def exercise_demo():
    from exercise_db import demo_by_exact, find_demo
    name = (request.args.get("name") or "").strip()[:80]
    if not name:
        return jsonify({"error": "missing name"}), 400
    exact = (request.args.get("exact") or "").strip()[:80]
    try:
        r = demo_by_exact(exact) if exact else find_demo(name)
    except Exception as e:
        log.warning(f"exercise demo failed: {e}")
        r = {"error": "Exercise library is unreachable right now."}
    return jsonify(r)


# ── Passkeys (WebAuthn) ──────────────────────────────────────────────────────
@flask_app.route("/passkey/status")
def passkey_status():
    """Open (no auth): the lock screen needs to know whether to offer a passkey."""
    from passkeys import count
    try:
        n = count()
    except Exception:
        n = 0
    return jsonify({"enabled": bool(WEB_PASSWORD), "registered": n})


@flask_app.route("/passkey/register/options", methods=["POST"])
@require_auth
def passkey_register_options():
    from passkeys import registration_options
    try:
        return registration_options(request, flask_session), 200, {"Content-Type": "application/json"}
    except Exception as e:
        log.warning(f"passkey register options failed: {e}")
        return jsonify({"error": str(e)}), 400


@flask_app.route("/passkey/register/verify", methods=["POST"])
@require_auth
def passkey_register_verify():
    from passkeys import verify_registration
    data = request.json or {}
    try:
        cid = verify_registration(request, flask_session, data.get("credential") or {},
                                  str(data.get("label") or ""))
    except Exception as e:
        log.warning(f"passkey registration failed: {e}")
        return jsonify({"error": "Passkey registration failed."}), 400
    return jsonify({"ok": True, "id": cid})


@flask_app.route("/passkey/login/options", methods=["POST"])
def passkey_login_options():
    from passkeys import login_options
    try:
        return login_options(request, flask_session), 200, {"Content-Type": "application/json"}
    except LookupError:
        return jsonify({"error": "No passkey registered yet."}), 404
    except Exception as e:
        log.warning(f"passkey login options failed: {e}")
        return jsonify({"error": "Passkey unavailable."}), 400


@flask_app.route("/passkey/login/verify", methods=["POST"])
def passkey_login_verify():
    from passkeys import issue_token, verify_login
    ip, now = _client_ip(), time.time()
    fails = [t for t in _AUTH_FAILS.get(ip, []) if now - t < 300]
    if len(fails) >= 10:
        return jsonify({"error": "too many attempts — wait a few minutes"}), 429
    try:
        cid = verify_login(request, flask_session, (request.json or {}).get("credential") or {})
    except Exception as e:
        log.warning(f"passkey login failed: {e}")
        fails.append(now)
        _AUTH_FAILS[ip] = fails
        return jsonify({"error": "Passkey sign-in failed."}), 401
    return jsonify({"ok": True, "token": issue_token(FLASK_SECRET, cid)})


@flask_app.route("/passkey/list")
@require_auth
def passkey_list():
    from passkeys import list_passkeys
    return jsonify({"passkeys": list_passkeys()})


@flask_app.route("/passkey/delete", methods=["POST"])
@require_auth
def passkey_delete():
    from passkeys import delete_passkey
    ok = delete_passkey(str((request.json or {}).get("id") or ""))
    return jsonify({"ok": ok})


@flask_app.route("/freshness")
@require_auth
def freshness_view():
    """Per-muscle recovery today + which program day is freshest to train."""
    from freshness import recommend_day
    r = recommend_day()
    fresh = [{"muscle": m, **d} for m, d in r["freshness"].items()]
    return jsonify({"recommended": r["recommended"], "scheduled": r["scheduled"],
                    "agrees": r["agrees"], "reason": r["reason"],
                    "freshness": fresh, "day_scores": r["day_scores"]})


@flask_app.route("/muscle_volume")
@require_auth
def muscle_volume_view():
    """Weekly direct sets per muscle group vs evidence-based landmarks."""
    from muscles import weekly_muscle_volume
    offset = 0
    try:
        offset = max(0, int(request.args.get("week", 0)))
    except (TypeError, ValueError):
        pass
    return jsonify({"muscles": weekly_muscle_volume(week_offset=offset)})


@flask_app.route("/briefing")
@require_auth
def briefing_view():
    """Daily cross-domain briefing (cached per day; ?refresh=1 regenerates)."""
    # Never generate inline: a deep-reasoning call takes up to ~100 s.
    from insights import briefing_status
    force = request.args.get("refresh") in ("1", "true", "yes")
    return jsonify(briefing_status(force=force))


@flask_app.route("/maintenance")
@require_auth
def maintenance_view():
    """Adaptive TDEE status: the learned maintenance (if any) and a fresh
    estimate preview from logged food + weight trend."""
    from energy import maintenance_info
    from agent_core import compute_targets
    profile = load_profile()
    info = maintenance_info()
    info["formula_tdee"] = compute_targets(profile).get("formula_tdee") if profile else None
    return jsonify(info)


@flask_app.route("/recompute_tdee", methods=["POST"])
@require_auth
def recompute_tdee_view():
    """Manually recompute adaptive maintenance now (normally weekly)."""
    from energy import update_maintenance, estimate_maintenance
    try:
        report = update_maintenance()
    except Exception as e:
        log.error(f"recompute_tdee failed: {e}")
        return jsonify({"error": "recompute failed"}), 500
    if report:
        return jsonify({"report": report})
    est = estimate_maintenance()
    return jsonify({"report": est.get("error")
                    or "No meaningful change — your measured maintenance still fits."})


@flask_app.route("/reset_tdee", methods=["POST"])
@require_auth
def reset_tdee_view():
    """Drop the learned maintenance and revert calorie targets to the formula."""
    from energy import STORE_KEY
    from agent_core import _col
    _col("learned_params").delete_one({"_id": STORE_KEY})
    return jsonify({"ok": True})


@flask_app.route("/records")
@require_auth
def records():
    """Record wall: best weight x reps per exercise, a strength level per lift,
    plus the recent PR feed."""
    from agent_core import _num
    from progression import epley_1rm
    best: dict[str, tuple] = {}
    for s in load_log().get("sessions", []):
        d = s.get("date", "")
        for e in s.get("exercises", []):
            name = e.get("name")
            w, r = _num(e.get("weight")), _num(e.get("reps_done"))
            if not name or w <= 0:
                continue
            if name not in best or (w, r) > best[name][:2]:
                best[name] = (w, r, d)
    profile = load_profile() or {}
    try:
        bw = float(profile.get("weight_kg") or 0)
    except (TypeError, ValueError):
        bw = 0
    out = []
    for n, (w, r, d) in sorted(best.items(), key=lambda x: -x[1][0]):
        e1 = round(epley_1rm(w, r), 1)
        lvl = _strength_level(e1, bw)
        out.append({"name": n, "weight": w, "reps": r, "date": d, "e1rm": e1,
                    "level": lvl[0] if lvl else None, "ratio": lvl[1] if lvl else None})
    mem = load_memory()
    return jsonify({"best": out, "recent_prs": mem.get("personal_records", [])[-10:]})


@flask_app.route("/cardio", methods=["GET", "POST"])
@require_auth
def cardio_route():
    from cardio import (CARDIO_TYPES, get_cardio, log_cardio, recent_cardio)
    from trust import record_audit
    if request.method == "POST":
        data = request.json or {}
        try:
            minutes = float(data.get("minutes") or 0)
        except (TypeError, ValueError):
            return jsonify({"error": "minutes must be a number"}), 400
        if not (1 <= minutes <= 600):
            return jsonify({"error": "enter 1-600 minutes"}), 400
        entry = log_cardio(data.get("type", "Other"), minutes,
                           distance_km=data.get("distance_km") or 0,
                           incline=data.get("incline") or 0,
                           calories=data.get("calories") or 0)
        record_audit("cardio", f"{entry['type']} {entry['minutes']}min", ref=entry.get("id"))
        return jsonify({"ok": True})
    return jsonify({"types": CARDIO_TYPES, "today": get_cardio(), "recent": recent_cardio()})


@flask_app.route("/delete_cardio", methods=["POST"])
@require_auth
def delete_cardio_route():
    from cardio import delete_cardio
    cid = ((request.json or {}).get("id") or "").strip()
    if not cid:
        return jsonify({"error": "missing id"}), 400
    delete_cardio(cid)
    return jsonify({"ok": True})


@flask_app.route("/nutrition_data")
@require_auth
def nutrition_data():
    """Fuel tab: today's meals, totals vs targets, and the last 7 days."""
    from agent_core import compute_targets, effective_calorie_target
    from nutrition import get_meals, today_totals, week_series
    profile = load_profile() or {}
    if profile:
        targets = compute_targets(profile)
        cal_t, prot_t = effective_calorie_target(profile, targets), targets["protein_target_g"]
        carb_t, fat_t = targets.get("carb_target_g", 0), targets.get("fat_target_g", 0)
    else:
        cal_t = prot_t = carb_t = fat_t = 0
    totals = today_totals()
    gap = prot_t - totals["protein_g"]
    protein_fix = None
    if prot_t and gap >= 12:            # meaningfully short on protein today
        protein_fix = {"gap": round(gap), "options": _protein_options(gap)}
    # Calories burned today (watch active — or estimated from steps — plus
    # logged cardio) raise the day's budget.
    from health import active_kcal_today
    from cardio import cardio_today_calories
    active, burn_source = active_kcal_today(profile)
    burned = int(active) + int(cardio_today_calories() or 0)
    adjusted_cal = cal_t + burned if cal_t else 0
    return jsonify({
        "meals":       get_meals(),
        "totals":      totals,
        "targets":     {"calories": cal_t, "protein_g": prot_t,
                        "carbs_g": carb_t, "fat_g": fat_t},
        "burned":      burned,
        "burn_source": burn_source,
        "adjusted_calories": adjusted_cal,
        "net_calories": totals["calories"] - burned,
        "week":        week_series(),
        "protein_fix": protein_fix,
    })


# Indian veg high-protein options (name, kcal, protein g) for closing a gap.
_PROTEIN_FOODS = [
    ("Paneer bhurji (150g)", 400, 30),
    ("Soya chunks sabzi (50g dry)", 180, 26),
    ("Protein shake (1 scoop)", 120, 24),
    ("Rajma chawal", 450, 16),
    ("Tofu bhurji (150g)", 180, 16),
    ("Moong dal chilla (2 pcs)", 250, 14),
    ("Curd + sprouts", 200, 14),
    ("Greek curd (200g)", 130, 18),
]


def _protein_options(gap: float) -> list[dict]:
    """1-2 suggestions that roughly close the protein gap without overshooting
    calories more than needed."""
    picks = []
    # Prefer a single item that covers most of the gap; else pair two.
    single = min((f for f in _PROTEIN_FOODS if f[2] >= gap * 0.8),
                 key=lambda f: f[1], default=None)
    if single:
        picks = [single]
    else:
        ordered = sorted(_PROTEIN_FOODS, key=lambda f: -f[2])
        total, chosen = 0, []
        for f in ordered:
            chosen.append(f); total += f[2]
            if total >= gap or len(chosen) >= 2:
                break
        picks = chosen[:2]
    return [{"name": n, "calories": c, "protein_g": p} for n, c, p in picks]


INGEST_TOKEN = os.environ.get("INGEST_TOKEN", CRON_SECRET).strip()


@flask_app.route("/ingest", methods=["GET", "POST"])
def ingest():
    """Token-authenticated webhook for a phone automation to push wearable
    metrics. Accepts canonical or common aliased field names. GET returns a
    quick status so you can confirm the last push landed. Requires INGEST_TOKEN."""
    if not INGEST_TOKEN:
        return jsonify({"error": "ingest not configured — set INGEST_TOKEN"}), 503
    token = request.args.get("token", "") or request.headers.get("X-Ingest-Token", "")
    if not hmac.compare_digest(token, INGEST_TOKEN):
        return jsonify({"error": "unauthorized"}), 401
    from health import health_today, parse_wearable_payload
    if request.method == "GET":
        return jsonify({"ok": True, "today": health_today(),
                        "hint": "POST metrics as JSON; GET shows what's stored for today"})
    data = request.json or {}
    result = parse_wearable_payload(data)
    resp = {"ok": True, "days_stored": result.get("days", 0),
            "dates": result.get("dates"), "stored_today": result.get("today")}
    if not result.get("days"):
        resp["warning"] = ("No recognized metrics found. Send flat keys (steps, "
                           "active_kcal, resting_hr, sleep_hours, energy_score — aliases "
                           "ok) or HealthSync-style arrays (steps:[{count,start_time}], "
                           "sleep:[{duration_seconds,session_end_time}]).")
    return jsonify(resp)


@flask_app.route("/health_data")
@require_auth
def health_route():
    # Was "/health", which collided with the public uptime check below — and
    # require_auth lets GET /health through without a password, so watch
    # data (steps, sleep, HR) was readable by anyone with the URL.
    from health import health_today, health_week
    return jsonify({"today": health_today(), "week": health_week()})


@flask_app.route("/health_log", methods=["POST"])
@require_auth
def health_log():
    """Manual entry of watch metrics from the app."""
    from health import health_today, record_health
    record_health(request.json or {})
    return jsonify({"ok": True, "today": health_today()})


@flask_app.route("/water")
@require_auth
def water():
    from water import GLASS_ML, water_goal_ml, water_today, water_week
    profile = load_profile() or {}
    t = water_today()
    return jsonify({
        "ml":       t["ml"],
        "count":    t["count"],
        "goal":     water_goal_ml(profile),
        "glass_ml": GLASS_ML,
        "week":     water_week(),
    })


@flask_app.route("/water_add", methods=["POST"])
@require_auth
def water_add():
    from water import add_water, water_goal_ml, water_today
    try:
        ml = int(float((request.json or {}).get("ml", 250)))
    except (TypeError, ValueError):
        return jsonify({"error": "bad amount"}), 400
    if not (1 <= ml <= 3000):
        return jsonify({"error": "amount out of range"}), 400
    add_water(ml)
    t = water_today()
    return jsonify({"ok": True, "ml": t["ml"], "count": t["count"], "goal": water_goal_ml()})


@flask_app.route("/water_undo", methods=["POST"])
@require_auth
def water_undo():
    from water import undo_water, water_today
    undo_water()
    t = water_today()
    return jsonify({"ok": True, "ml": t["ml"], "count": t["count"]})


@flask_app.route("/money_data")
@require_auth
def money_data():
    """Money tab: a browsable month with totals, category breakdown vs budgets,
    a daily spend series, a 6-month trend, and recent transactions."""
    from datetime import date as _date
    from agent_core import _col, today as _today
    from expense_core import get_budget, get_expenses
    import calendar as _cal

    month = (request.args.get("month") or _today().strftime("%Y-%m"))[:7]
    try:
        y, m = int(month[:4]), int(month[5:7])
        _date(y, m, 1)
    except (ValueError, IndexError):
        month = _today().strftime("%Y-%m")
        y, m = int(month[:4]), int(month[5:7])

    expenses = get_expenses(month)
    budget   = get_budget()
    totals, daily = {}, {}
    for e in expenses:
        amt = e.get("amount", 0) or 0
        totals[e.get("category", "Other")] = totals.get(e.get("category", "Other"), 0) + amt
        daily[e.get("date", "")] = daily.get(e.get("date", ""), 0) + amt
    total = sum(totals.values())
    by_category = [{"category": c, "amount": v, "budget": budget.get(c)}
                   for c, v in sorted(totals.items(), key=lambda x: -x[1])]
    recent = sorted(expenses, key=lambda x: (x.get("date", ""), x.get("id", "")), reverse=True)[:30]

    # Daily series across the whole month (0-filled) for a bar chart
    days_in_month = _cal.monthrange(y, m)[1]
    day_series = [{"date": f"{month}-{d:02d}", "amount": round(daily.get(f"{month}-{d:02d}", 0))}
                  for d in range(1, days_in_month + 1)]

    # 6-month trend (this month + previous 5), from all expenses
    all_exp = list(_col("expenses").find())
    months = []
    yy, mm = y, m
    for _ in range(6):
        key = f"{yy:04d}-{mm:02d}"
        tot = sum(e.get("amount", 0) or 0 for e in all_exp if (e.get("date", "") or "").startswith(key))
        months.append({"month": key, "total": round(tot)})
        mm -= 1
        if mm == 0:
            mm = 12; yy -= 1
    months.reverse()

    return jsonify({
        "month":       month,
        "is_current":  month == _today().strftime("%Y-%m"),
        "total":       round(total),
        "avg_per_day": total / len(daily) if daily else 0,
        "by_category": by_category,
        "day_series":  day_series,
        "months":      months,
        "recent":      recent,
    })


@flask_app.route("/delete_expense", methods=["POST"])
@require_auth
def delete_expense():
    from agent_core import _col
    from bson import ObjectId
    eid = ((request.json or {}).get("id") or "").strip()
    if not eid:
        return jsonify({"error": "missing id"}), 400
    try:
        _col("expenses").delete_one({"_id": ObjectId(eid)})
    except Exception:
        _col("expenses").delete_one({"_id": eid})
    return jsonify({"ok": True})


@flask_app.route("/log_expense", methods=["POST"])
@require_auth
def log_expense_route():
    """Inline expense logging from the Money tab — no chat round-trip."""
    from expense_core import CATEGORIES, log_expense
    from trust import record_audit, validate_expense
    data = request.json or {}
    ok, reason = validate_expense(data.get("amount"))
    if not ok:
        return jsonify({"error": reason}), 400
    amount = float(data["amount"])
    desc   = str(data.get("description") or "").strip()[:80] or "expense"
    cat    = str(data.get("category") or "Other").capitalize()
    if cat not in CATEGORIES:
        cat = "Other"
    entry = log_expense(amount=amount, description=desc, category=cat)
    record_audit("expense", f"Rs {entry['amount']:,.0f} {cat} — {desc}", ref=entry.get("id"))
    return jsonify({"ok": True})


@flask_app.route("/log_meal", methods=["POST"])
@require_auth
def log_meal_route():
    """Inline meal logging from the Fuel tab (quick-repeat chips)."""
    from nutrition import log_meal, today_totals
    from trust import record_audit
    data = request.json or {}
    desc = str(data.get("description") or "").strip()[:120]
    if not desc:
        return jsonify({"error": "describe the meal"}), 400
    try:
        cal  = float(data.get("calories") or 0)
        prot = float(data.get("protein_g") or 0)
        carbs = float(data.get("carbs_g") or 0)
        fat  = float(data.get("fat_g") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "macros must be numbers"}), 400
    if cal < 0 or prot < 0 or cal > 12000:
        return jsonify({"error": "those numbers look wrong"}), 400
    entry = log_meal(desc, cal, prot, carbs=carbs, fat=fat)
    record_audit("meal", f"{desc} ({cal:g} kcal, {prot:g}g)", ref=entry.get("id"))
    return jsonify({"ok": True, "totals": today_totals()})


# ── Notification buttons (signed token, no password) ─────────────────────────
@flask_app.route("/notify/action", methods=["POST"])
def notify_action():
    from actions import handle
    d = request.get_json(silent=True) or {}
    ok, msg = handle(str(d.get("token") or ""), str(d.get("action") or ""))
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


# ── Video form check ─────────────────────────────────────────────────────────
@flask_app.route("/form_check", methods=["POST"])
@require_auth
def form_check_route():
    from form_check import check_form
    d = request.json or {}
    r = check_form(str(d.get("exercise") or ""), d.get("frames") or [], str(d.get("note") or ""))
    return jsonify(r), (200 if "error" not in r else 400)


# ── Barcode (packaged food) ──────────────────────────────────────────────────
@flask_app.route("/barcode/<code>")
@require_auth
def barcode_lookup(code):
    from barcode import lookup
    r = lookup(code)
    return jsonify(r), (200 if "error" not in r else (404 if r.get("not_found") else 400))


@flask_app.route("/barcode/save", methods=["POST"])
@require_auth
def barcode_save():
    from barcode import save_manual
    d = request.json or {}
    ok, msg, doc = save_manual(str(d.get("code") or ""), d.get("name"), d.get("per100") or {},
                               d.get("serving_g"))
    return jsonify({"ok": ok, "message": msg, "product": doc}), (200 if ok else 400)


@flask_app.route("/barcode/log", methods=["POST"])
@require_auth
def barcode_log():
    from barcode import lookup, macros_for
    from nutrition import log_meal, today_totals
    from trust import record_audit
    d = request.json or {}
    prod = lookup(str(d.get("code") or ""))
    if "error" in prod:
        return jsonify({"ok": False, "error": prod["error"]}), 400
    try:
        grams = float(d.get("grams") or 0)
    except (TypeError, ValueError):
        grams = 0
    if not 1 <= grams <= 2000:
        return jsonify({"ok": False, "error": "Enter an amount between 1 and 2000 g."}), 400
    m = macros_for(prod, grams)
    label = f"{prod['name']} ({grams:g} g)"
    entry = log_meal(label, m["calories"], m["protein_g"], carbs=m["carbs_g"], fat=m["fat_g"],
                     note="barcode")
    record_audit("meal", f"{label} ({m['calories']:g} kcal)", ref=entry.get("id"))
    return jsonify({"ok": True, "message": f"Logged {label}: {m['calories']} kcal, {m['protein_g']:g}g protein.",
                    "totals": today_totals()})


# ── Saved recipes ────────────────────────────────────────────────────────────
@flask_app.route("/recipes", methods=["GET"])
@require_auth
def recipes_list():
    from recipes import list_recipes
    return jsonify({"recipes": list_recipes()})


@flask_app.route("/recipes/calculate", methods=["POST"])
@require_auth
def recipes_calculate():
    from recipes import calculate
    ing = str((request.json or {}).get("ingredients") or "").strip()
    if not ing:
        return jsonify({"error": "List the ingredients, one per line."}), 400
    return jsonify(calculate(ing))


@flask_app.route("/recipes/save", methods=["POST"])
@require_auth
def recipes_save():
    from recipes import save_recipe
    d = request.json or {}
    ok, msg, doc = save_recipe(d.get("name"), d.get("ingredients"), d.get("servings", 1),
                               d.get("totals") or {})
    return jsonify({"ok": ok, "message": msg, "recipe": doc}), (200 if ok else 400)


@flask_app.route("/recipes/delete", methods=["POST"])
@require_auth
def recipes_delete():
    from recipes import delete_recipe
    return jsonify({"ok": delete_recipe(str((request.json or {}).get("id") or ""))})


@flask_app.route("/recipes/log", methods=["POST"])
@require_auth
def recipes_log():
    from nutrition import today_totals
    from recipes import log_recipe
    from trust import record_audit
    d = request.json or {}
    ok, msg, entry = log_recipe(str(d.get("id") or ""), d.get("servings", 1))
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    record_audit("meal", f"{entry['description']} ({entry['calories']:g} kcal)", ref=entry.get("id"))
    return jsonify({"ok": True, "message": msg, "totals": today_totals()})


@flask_app.route("/meal_quick")
@require_auth
def meal_quick():
    """One-tap meal suggestions: most frequent meals (last 90 days) and
    yesterday's meals for a 'repeat yesterday' action."""
    from collections import Counter
    from datetime import timedelta
    from agent_core import _col, today
    cutoff = (today() - timedelta(days=90)).isoformat()
    yday   = (today() - timedelta(days=1)).isoformat()
    counts: Counter = Counter()
    info: dict[str, dict] = {}
    yesterday = []
    for m in _col("meals").find():
        d, desc = m.get("date", ""), (m.get("description") or "").strip()
        if not desc or d < cutoff:
            continue
        key = desc.lower()
        macro = {"description": desc,
                 "calories": float(m.get("calories") or 0),
                 "protein_g": float(m.get("protein_g") or 0),
                 "carbs_g": float(m.get("carbs_g") or 0),
                 "fat_g": float(m.get("fat_g") or 0)}
        counts[key] += 1
        info[key] = macro
        if d == yday:
            yesterday.append(macro)
    frequent = [dict(info[k], count=c) for k, c in counts.most_common(8) if c >= 2]
    return jsonify({"frequent": frequent, "yesterday": yesterday})


@flask_app.route("/meal_library")
@require_auth
def meal_library():
    """Every distinct meal ever logged, for reuse — deduped by description with
    its most-recent macros, ordered by how often it's logged then recency.
    Optional ?q= filters by substring so a big history stays browsable."""
    from collections import Counter
    from agent_core import _col
    q = (request.args.get("q") or "").strip().lower()
    counts: Counter = Counter()
    info: dict[str, dict] = {}
    last_date: dict[str, str] = {}
    for m in _col("meals").find():
        desc = (m.get("description") or "").strip()
        if not desc:
            continue
        key = desc.lower()
        if q and q not in key:
            continue
        counts[key] += 1
        d = m.get("date", "")
        # Keep the most recent version's macros for this description.
        if key not in last_date or d >= last_date[key]:
            last_date[key] = d
            info[key] = {"description": desc,
                         "calories": float(m.get("calories") or 0),
                         "protein_g": float(m.get("protein_g") or 0),
                         "carbs_g": float(m.get("carbs_g") or 0),
                         "fat_g": float(m.get("fat_g") or 0)}
    items = [dict(info[k], count=counts[k], last_date=last_date[k]) for k in info]
    # Most-logged first, then most-recent — so favourites surface at the top.
    items.sort(key=lambda x: (x["count"], x["last_date"]), reverse=True)
    return jsonify({"meals": items[:300], "total": len(items)})


@flask_app.route("/meal_plan")
@require_auth
def meal_plan_route():
    """Proactive meal options that close today's remaining calorie/macro gap."""
    from nutrition import plan_remaining_meals
    return jsonify(plan_remaining_meals())


@flask_app.route("/micros")
@require_auth
def micros_route():
    """Today's approximate micronutrients (fiber/iron/calcium/B12) vs targets."""
    from nutrition import micro_totals, MICRO_LABELS, MICRO_UNITS
    data = micro_totals()
    rows = [{"key": k, "label": MICRO_LABELS[k], "unit": MICRO_UNITS[k],
             "value": data["micros"][k], "target": data["targets"][k],
             "low": k in data["flags"]}
            for k in data["targets"]]
    return jsonify({"micros": rows})


@flask_app.route("/voice", methods=["POST"])
@require_auth
def voice_route():
    """Web voice input: audio blob in, transcription + coach reply out."""
    f = request.files.get("audio")
    if f is None:
        return jsonify({"error": "no audio uploaded"}), 400
    data = f.read()
    if not data:
        return jsonify({"error": "empty audio"}), 400
    if len(data) > 20 * 1024 * 1024:
        return jsonify({"error": "audio too large"}), 400
    try:
        reply = transcribe_and_process(data, source="web", filename=f.filename or "voice.webm")
    except Exception as e:
        log.error(f"Voice error: {e}", exc_info=True)
        return jsonify({"error": "Couldn't process that voice note, please try again"}), 500
    return jsonify({"reply": reply})


@flask_app.route("/log_workout", methods=["POST"])
@require_auth
def log_workout():
    from agent_core import (apply_memory_update, detect_prs, load_memory,
                            save_memory, save_session, today_iso)
    from trust import record_audit, validate_session

    data      = request.json or {}
    day       = data.get("day")
    raw       = [e for e in data.get("exercises", []) if e.get("weight") or e.get("reps_done") or e.get("sets")]
    if not day or not raw:
        return jsonify({"error": "Nothing to log — fill in at least one exercise."}), 400

    def _clean_rpe(v):
        try:
            r = float(v)
        except (TypeError, ValueError):
            return None
        return r if 1 <= r <= 10 else None

    # Normalize: keep per-set detail (weight/reps/rpe), and derive a summary
    # weight/reps_done (the heaviest set) so PR detection and progression keep
    # working. Superset group and per-exercise RPE are preserved for display.
    exercises = []
    for e in raw:
        sets = []
        for s in (e.get("sets") or []):
            if not (s.get("weight") or s.get("reps")):
                continue
            cs = {"weight": float(s.get("weight") or 0), "reps": int(float(s.get("reps") or 0))}
            rpe = _clean_rpe(s.get("rpe"))
            if rpe is not None:
                cs["rpe"] = rpe
            if s.get("type") in SET_TYPES:
                cs["type"] = s["type"]
            sets.append(cs)
        item = {"name": e.get("name")}
        if sets:
            # Warm-ups never count as the top set (PRs / progression).
            working = [s for s in sets if s.get("type") != "warmup"] or sets
            top = max(working, key=lambda s: (s["weight"], s["reps"]))
            item["weight"]    = top["weight"]
            item["reps_done"] = top["reps"]
            item["sets"]      = sets
            if "rpe" in top:
                item["rpe"] = top["rpe"]
        else:
            item["weight"]    = float(e.get("weight") or 0)
            item["reps_done"] = int(float(e.get("reps_done") or 0))
            rpe = _clean_rpe(e.get("rpe"))
            if rpe is not None:
                item["rpe"] = rpe
        note = str(e.get("note") or "").strip()[:200]
        if note:
            item["note"] = note
        if e.get("superset"):
            item["superset"] = str(e.get("superset"))[:2]
        exercises.append(item)

    # Offline sync: a workout saved on the phone without signal carries the
    # date it was done (accepted up to 14 days back, never in the future) and
    # a client id, so a retry after a lost reply never logs it twice.
    from datetime import date as _date, timedelta as _td
    from agent_core import today as _today
    log_date = today_iso()
    try:
        d0 = _date.fromisoformat(str(data.get("date") or ""))
        if _today() - _td(days=14) <= d0 <= _today():
            log_date = d0.isoformat()
    except ValueError:
        pass
    client_id = str(data.get("client_id") or "").strip()[:64]
    if client_id and any(s0.get("client_id") == client_id
                         for s0 in load_log().get("sessions", [])):
        return jsonify({"ok": True, "prs": [], "duplicate": True})

    session = {"day": day, "date": log_date, "exercises": exercises}
    if client_id:
        session["client_id"] = client_id
    if data.get("body_weight_kg"):
        session["body_weight_kg"] = data["body_weight_kg"]
    if data.get("duration_min"):
        try:
            dur = int(float(data["duration_min"]))
            if 1 <= dur <= 600:
                session["duration_min"] = dur
        except (TypeError, ValueError):
            pass

    ok, reason, cleaned = validate_session(session)
    if not ok:
        return jsonify({"error": reason}), 400

    workout_log = load_log()
    # A day done ahead of / instead of the scheduled one doesn't move the plan.
    if data.get("out_of_order") and day != get_next_day(workout_log):
        cleaned["out_of_order"] = True
    # Remember superset pairings for this program day so they're pre-linked
    # next time: every exercise after the first in a group is "linked above".
    try:
        seen_groups, linked = set(), []
        for e in exercises:
            g = e.get("superset")
            if g:
                if g in seen_groups:
                    linked.append(e["name"])
                seen_groups.add(g)
        from agent_core import save_profile
        prof = load_profile() or {}
        ss = dict(prof.get("supersets") or {})
        if linked or day in ss:
            ss[day] = linked
            save_profile({"supersets": ss})
    except Exception as e:
        log.warning(f"Could not save superset pairings: {e}")
    prs = detect_prs(workout_log, cleaned)
    save_session(workout_log, cleaned)
    record_audit("session", f"Day {day} (workout mode) on {cleaned['date']}",
                 ref={"date": cleaned["date"], "day": day})
    if prs:
        mem = load_memory()
        apply_memory_update(mem, {"personal_records": prs})
        save_memory(mem)
    return jsonify({"ok": True, "prs": prs})


@flask_app.route("/profile_status")
@require_auth
def profile_status():
    return jsonify({"complete": profile_complete(load_profile())})


@flask_app.route("/reset_profile", methods=["POST"])
@require_auth
def reset_profile():
    from agent_core import _col
    _col("profile").delete_one({"_id": "user"})
    from agent_core import invalidate_profile_cache
    invalidate_profile_cache()
    reset_history("web")
    reset_history("telegram")
    reset_history("discord")
    reset_history("whatsapp")
    return jsonify({"ok": True})


@flask_app.route("/delete_last_session", methods=["POST"])
@require_auth
def delete_last_session():
    """Remove the most recent session BY DATE (not just the last array element)."""
    from agent_core import _col
    doc = _col("workout_log").find_one({"_id": "log"}) or {}
    sessions = doc.get("sessions", [])
    if not sessions:
        return jsonify({"ok": True, "modified": 0})
    # index of the latest-dated session (last among ties)
    target = max(range(len(sessions)), key=lambda i: (sessions[i].get("date", ""), i))
    removed = sessions.pop(target)
    _col("workout_log").update_one({"_id": "log"}, {"$set": {"sessions": sessions}})
    return jsonify({"ok": True, "modified": 1,
                    "removed": {"date": removed.get("date"), "day": removed.get("day")}})


@flask_app.route("/update_session", methods=["POST"])
@require_auth
def update_session():
    """Edit a past session identified by date+day. Overwrites its exercises
    (top set weight/reps), body weight and duration. Per-set detail is kept
    only for exercises whose top set is unchanged."""
    from agent_core import _col, _num
    from trust import record_audit, validate_session
    data = request.json or {}
    date, day = data.get("date"), data.get("day")
    if not date or not day:
        return jsonify({"error": "missing session id"}), 400
    doc = _col("workout_log").find_one({"_id": "log"}) or {}
    sessions = doc.get("sessions", [])
    idx = next((i for i, s in enumerate(sessions)
                if s.get("date") == date and s.get("day") == day), None)
    if idx is None:
        return jsonify({"error": "session not found"}), 404

    old_ex = {e.get("name"): e for e in sessions[idx].get("exercises", [])}
    new_ex = []
    for e in data.get("exercises", []):
        name = (e.get("name") or "").strip()
        if not name:
            continue
        w = _num(e.get("weight"))
        r = int(_num(e.get("reps")))
        if w <= 0 and r <= 0:
            continue                       # blanked out — drop this exercise
        item = {"name": name, "weight": w, "reps_done": r}
        prev = old_ex.get(name)
        # Preserve per-set detail only if the top set is unchanged.
        if prev and isinstance(prev.get("sets"), list) and \
           _num(prev.get("weight")) == w and int(_num(prev.get("reps_done"))) == r:
            item["sets"] = prev["sets"]
        if prev and prev.get("note"):
            item["note"] = prev["note"]
        new_ex.append(item)

    if not new_ex:
        return jsonify({"error": "a session needs at least one exercise — "
                                 "delete it instead if you meant to remove it"}), 400

    session = {"day": day, "date": date, "exercises": new_ex}
    if data.get("body_weight_kg"):
        try:
            session["body_weight_kg"] = float(data["body_weight_kg"])
        except (TypeError, ValueError):
            pass
    if data.get("duration_min"):
        try:
            dur = int(float(data["duration_min"]))
            if 1 <= dur <= 600:
                session["duration_min"] = dur
        except (TypeError, ValueError):
            pass

    ok, reason, cleaned = validate_session(session)
    if not ok:
        return jsonify({"error": reason}), 400
    cleaned["date"], cleaned["day"] = date, day     # validate_session may reset date
    sessions[idx] = cleaned
    _col("workout_log").update_one({"_id": "log"}, {"$set": {"sessions": sessions}})
    record_audit("edit", f"Edited Day {day} on {date}")
    return jsonify({"ok": True})


@flask_app.route("/delete_session", methods=["POST"])
@require_auth
def delete_session():
    """Delete a specific session by date+day (from the Progress tab)."""
    from agent_core import _col
    data = request.json or {}
    date, day = data.get("date"), data.get("day")
    if not date or not day:
        return jsonify({"error": "missing session id"}), 400
    _col("workout_log").update_one(
        {"_id": "log"}, {"$pull": {"sessions": {"date": date, "day": day}}})
    return jsonify({"ok": True})


@flask_app.route("/clear_autodeload", methods=["POST"])
@require_auth
def clear_autodeload():
    """Cancel a scheduled auto-deload flag for one exercise."""
    from progression import clear_autodeload_flag
    name = ((request.json or {}).get("name") or "").strip()
    if not name:
        return jsonify({"error": "missing name"}), 400
    clear_autodeload_flag(name)
    return jsonify({"ok": True})


@flask_app.route("/backup_download")
@require_auth
def backup_download():
    """Download a full JSON backup on demand — a Telegram-independent copy."""
    from agent_core import today_iso
    dump = export_all()
    return dump, 200, {
        "Content-Type": "application/json; charset=utf-8",
        "Content-Disposition": f"attachment; filename=coachx_backup_{today_iso()}.json",
    }


@flask_app.route("/repair_data", methods=["POST"])
@require_auth
def repair_data():
    from agent_core import repair_workout_data
    result = repair_workout_data()
    return jsonify({"ok": True, **result})


@flask_app.route("/health")
def health():
    return "OK", 200


@flask_app.route("/status")
@require_auth
def status_route():
    return jsonify({"status": get_status()})


@flask_app.errorhandler(500)
def on_500(e):
    try:
        import traceback
        from errors import record
        orig = getattr(e, "original_exception", None) or e
        record(f"500 on {request.method} {request.path}: {orig}", "flask",
               "".join(traceback.format_exception(type(orig), orig, orig.__traceback__)))
    except Exception:
        pass
    try:
        alert_admin(f"500 on {request.method} {request.path}: {e}")
    except Exception:
        pass
    return jsonify({"error": "internal error"}), 500


# ── Scheduled jobs (hit by an external cron with ?secret=) ─────────────────────
def _cron_authorized() -> bool:
    if not CRON_SECRET:
        return True  # not configured -> allow (set CRON_SECRET to lock down)
    return request.args.get("secret", "") == CRON_SECRET


def _cron_force() -> bool:
    """?force=1 bypasses the once-per-period dedup so a message can be
    re-triggered on demand — e.g. to test that Telegram delivery works."""
    return request.args.get("force", "") in ("1", "true", "yes")


def _cron_json(minimal: dict, verbose: dict | None = None):
    """Tiny response for schedulers by default; full detail only with ?debug=1.
    Some cron providers (e.g. cron-job.org) mark a run FAILED when the response
    body is too large, even though the job actually ran — so the scheduled
    endpoints must not echo the full nudge text / weekly report by default."""
    if verbose and request.args.get("debug", "") in ("1", "true", "yes"):
        return jsonify({**minimal, **verbose})
    return jsonify(minimal)


_weekly_running = False


def maybe_run_weekly_lazily() -> None:
    """Cron-free trigger: when the user opens the app, run the weekly learning
    pass in the background if it hasn't run this week. Opening the app is a more
    reliable heartbeat than the free-tier scheduler, so learning keeps happening
    even with no cron. Non-blocking, idempotent, and best-effort."""
    global _weekly_running
    if not os.environ.get("MONGODB_URI"):
        return                              # no real DB (e.g. tests) — don't spawn
    from agent_core import today as _today
    week_key = "{}-W{:02d}".format(*_today().isocalendar()[:2])
    if _weekly_running or job_done("cron_weekly", week_key):
        return
    _weekly_running = True

    def _worker():
        global _weekly_running
        try:
            _run_weekly_jobs(send_report=True)
        except Exception as e:
            log.error(f"Lazy weekly run failed: {e}")
        finally:
            _weekly_running = False

    import threading
    threading.Thread(target=_worker, daemon=True).start()


@flask_app.route("/cron/test", methods=["GET", "POST"])
def cron_test():
    """Diagnostic: unconditionally send a fixed test message and report whether
    delivery succeeded, plus how notifications are configured. Open this URL in
    a browser to check 'why didn't I get a Telegram message?' — no dedup, no
    dependence on whether there's a workout/nudge to send today."""
    if not _cron_authorized():
        return "forbidden", 403
    from datetime import datetime, timezone
    from notifier import notify_config
    cfg = notify_config()
    stamp = datetime.now(timezone.utc).strftime("%H:%M UTC")
    sent = notify(f"✅ CoachxKeshav test message ({stamp}). "
                  f"If you can read this, scheduled notifications are working.")
    return jsonify({"sent": sent, "notify_config": cfg,
                    "hint": ("Delivered — notifications work." if sent else
                             "Not delivered — see notify_config for what's missing.")})


@flask_app.route("/cron/daily", methods=["GET", "POST"])
def cron_daily():
    if not _cron_authorized():
        return "forbidden", 403
    record_event("cron_daily")
    # Pre-generate today's cross-domain briefing so it's ready when the app
    # opens (cached per day — only the first call does LLM work).
    try:
        from insights import generate_briefing
        from insights import briefing_status
        briefing_status()             # background — don't delay the nudge ~100 s
    except Exception as e:
        log.error(f"Daily briefing pre-gen failed: {e}")
    # Multiple scheduled attempts per day are expected (first ping wakes the
    # sleeping dyno) — only the first successful one sends.
    if not _cron_force() and job_done("cron_daily"):
        return jsonify({"sent": False, "skipped": "already ran today",
                        "hint": "add ?force=1 to re-send for testing"})
    from settings import is_quiet_today
    if is_quiet_today():
        mark_job_done("cron_daily")
        return jsonify({"sent": False, "skipped": "quiet day"})
    msg = build_daily_nudge()
    if msg is None:
        mark_job_done("cron_daily")
        return jsonify({"sent": False,
                        "reason": "no nudge needed today (already trained, or profile not set up)"})
    sent = notify(msg, kind="daily")
    if sent:
        mark_job_done("cron_daily")
        clear_notify_failure()
        log.info("Daily cron: nudge sent")
        return _cron_json({"sent": True}, {"message": msg})
    from notifier import notify_config
    record_notify_failure("cron_daily", notify_config().get("hint", "send failed"))
    log.warning("Daily cron: notify FAILED — channel not configured or send error")
    return _cron_json({"sent": False, "reason": "notify failed — check notification config",
                       "notify_config": notify_config()}, {"message": msg})


def _run_weekly_jobs(send_report: bool = True) -> dict:
    """The weekly learning pass — adaptive TDEE, calorie tune, memory hygiene,
    outcome grading, self-tuning, and the recap. Shared by the external cron and
    the cron-free on-app-open trigger, so learning happens even if no scheduler
    ever fires. Idempotent per week (caller gates on job_done). `send_report`
    controls whether the Telegram recap goes out."""
    from agent_core import today as _today
    week_key = "{}-W{:02d}".format(*_today().isocalendar()[:2])
    mark_job_done("cron_weekly", week_key)      # claim the slot up front (no double-run)

    result = {}
    msg = build_weekly_report()
    result["sent"] = notify(msg) if send_report else False
    # Adaptive TDEE: recalibrate real maintenance BEFORE the trend-nudge.
    try:
        from energy import update_maintenance
        m = update_maintenance()
        result["maintenance_updated"] = bool(m)
        if m and send_report:
            notify(m)
    except Exception as e:
        log.error(f"Adaptive TDEE update failed: {e}")
    try:
        from reports import auto_adjust_calories
        adj = auto_adjust_calories()
        result["adjusted"] = bool(adj)
        if adj and send_report:
            notify(adj)
    except Exception as e:
        log.error(f"Calorie auto-adjust failed: {e}")
    try:
        from memory_core import consolidate_memory
        result["memory_consolidated"] = bool(consolidate_memory())
    except Exception as e:
        log.error(f"Memory consolidation failed: {e}")
    # Grade the coach's own past decisions before self-tuning reads the outcomes.
    try:
        from feedback import evaluate_interventions
        result["graded"] = bool(evaluate_interventions())
    except Exception as e:
        log.error(f"Intervention evaluation failed: {e}")
    try:
        from learned_params import reflect_and_tune
        t = reflect_and_tune()
        result["tuned"] = bool(t)
        if t and send_report:
            notify(t)
    except Exception as e:
        log.error(f"Self-tuning failed: {e}")
    log.info(f"Weekly jobs ran (report_sent={result.get('sent')})")
    return result


@flask_app.route("/cron/weekly", methods=["GET", "POST"])
def cron_weekly():
    if not _cron_authorized():
        return "forbidden", 403
    record_event("cron_weekly")
    from agent_core import today as _today
    week_key = "{}-W{:02d}".format(*_today().isocalendar()[:2])
    if not _cron_force() and job_done("cron_weekly", week_key):
        return jsonify({"skipped": "already ran this week",
                        "hint": "add ?force=1 to re-send for testing"})
    result = _run_weekly_jobs(send_report=True)
    return _cron_json(result)


@flask_app.route("/cron/check", methods=["GET", "POST"])
def cron_check():
    if not _cron_authorized():
        return "forbidden", 403
    record_event("cron_check")
    try:
        msgs = run_checks()
    except Exception as e:
        log.error(f"Smart-check cron failed: {e}", exc_info=True)
        alert_admin(f"Smart-check cron failed: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500
    for m in msgs:
        notify(m)
    log.info(f"Smart-check cron: {len(msgs)} alert(s) sent")
    # Daily AI self-check: alert (once a day) if the model stopped answering.
    from monitor import ai_outage_message, ai_selfcheck
    ai = ai_selfcheck()
    outage = ai_outage_message(ai)
    if outage:
        notify(outage)
    try:
        from monitor import storage_alert
        sa = storage_alert()
        if sa:
            notify(sa)
    except Exception as e:
        log.warning(f"storage check failed: {e}")
    # Once-a-day digest of new app errors (only from the midday run).
    try:
        from errors import daily_digest
        from agent_core import today as _t
        if not job_done("error_digest"):
            dig = daily_digest()
            if dig:
                mark_job_done("error_digest")
                notify(dig)
    except Exception as e:
        log.warning(f"error digest failed: {e}")
    if not ai["ok"]:
        log.warning(f"AI self-check failed: {ai['error']}")  # has its own alert
    return _cron_json({"sent": len(msgs), "ai_ok": ai["ok"]}, {"alerts": msgs, "ai": ai})


TELEGRAM_MAX_BYTES = 48 * 1024 * 1024     # bot API upload limit is 50 MB


@flask_app.route("/cron/backup", methods=["GET", "POST"])
def cron_backup():
    if not _cron_authorized():
        return "forbidden", 403
    record_event("cron_backup")
    if not _cron_force() and job_done("cron_backup"):
        return jsonify({"skipped": "already ran today",
                        "hint": "add ?force=1 to re-send for testing"})
    import gzip
    from datetime import datetime, timezone
    from notifier import TELEGRAM_BOT_TOKEN as _TG_TOKEN, TELEGRAM_CHAT_ID as _TG_CHAT
    try:
        dump = export_all()
        raw = dump.encode("utf-8")
        packed = gzip.compress(raw, compresslevel=9)     # ~10x smaller; restore reads .gz
        no_photos = False
        if len(packed) > TELEGRAM_MAX_BYTES:
            # Progress photos are JPEG (barely compress) and can push the file
            # past Telegram's 50 MB bot limit — which would fail every night.
            # Send everything else; photos stay in the in-app full download.
            dump = export_all(skip=("photos",))
            raw = dump.encode("utf-8")
            packed = gzip.compress(raw, compresslevel=9)
            no_photos = True
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        fname = f"coachx_backup_{stamp}.json.gz"
        import json as _json
        data = _json.loads(dump)
        n_sessions = sum(len(d.get("sessions", [])) for d in data.get("workout_log", []))
        caption = (f"CoachxKeshav daily backup {stamp} — {n_sessions} sessions, "
                   f"{len(data.get('meals', []))} meals, {len(data.get('expenses', []))} expenses. "
                   f"Restore: python restore_backup.py {fname}"
                   + (" (progress photos left out — too big for Telegram; use menu → "
                      "Download full backup for those)" if no_photos else ""))
        if not (_TG_TOKEN and _TG_CHAT):
            reason = "Telegram isn't configured (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)"
            sent = False
        else:
            sent = send_telegram_document(packed, fname, caption=caption)
            reason = "" if sent else "Telegram rejected or timed out the upload"
        if sent:
            mark_job_done("cron_backup")
            record_event("backup_ok")
            log.info(f"Backup cron: sent {fname} ({len(packed)} bytes gz, {len(raw)} raw)")
            return jsonify({"sent": True, "bytes": len(packed), "raw_bytes": len(raw)})
        # Not sent: 502 so the scheduler retries (within its catch-up window),
        # and tell the user once a day instead of failing silently.
        log.error(f"Backup cron: NOT sent — {reason}")
        if not job_done("backup_fail_alert"):
            mark_job_done("backup_fail_alert")
            from actions import notify_in_morning
            notify_in_morning("⚠️ Last night's backup failed\n"
                   f"{reason}. Your data isn't backed up — use menu → Download full backup "
                   "for now, and check /status.")
        return jsonify({"sent": False, "error": reason}), 502
    except Exception as e:
        log.error(f"Backup cron failed: {e}", exc_info=True)
        alert_admin(f"Backup failed: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


@flask_app.route("/cron/selfheal", methods=["GET", "POST"])
def cron_selfheal():
    """Autonomous self-healing: repair workout data on a schedule; only
    notify if something was actually wrong and got fixed."""
    if not _cron_authorized():
        return "forbidden", 403
    record_event("cron_selfheal")
    from agent_core import repair_workout_data
    try:
        result = repair_workout_data()
        sent = False
        if result["removed_duplicates"] or result["fixed_dates"]:
            msg = (f"🧹 Self-check: fixed {result['fixed_dates']} bad date(s) and removed "
                   f"{result['removed_duplicates']} duplicate session(s) automatically. "
                   f"Everything's back in order.")
            from actions import notify_in_morning
            sent = notify_in_morning(msg)
        log.info(f"Self-heal cron: {result}")
        return jsonify({"ok": True, "notified": sent, **result})
    except Exception as e:
        log.error(f"Self-heal cron failed: {e}", exc_info=True)
        alert_admin(f"Self-heal failed: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


@flask_app.route("/cron/plateau", methods=["GET", "POST"])
def cron_plateau():
    """Autonomous plateau intervention: detect stalled lifts and schedule an
    automatic deload for their next occurrence — no need to ask permission."""
    if not _cron_authorized():
        return "forbidden", 403
    record_event("cron_plateau")
    from agent_core import load_log
    from progression import detect_plateau_exercise_names, set_autodeload_flags
    try:
        names = detect_plateau_exercise_names(load_log())
        newly = set_autodeload_flags(names)
        sent = False
        if newly:
            msg = ("📉 I noticed these lifts have plateaued: " + ", ".join(newly) +
                   ".\nI've scheduled a 10% deload for each next time they come up — "
                   "no action needed, I'll handle it in your next relevant session.")
            from actions import notify_in_morning
            sent = notify_in_morning(msg)
        log.info(f"Plateau cron: flagged {newly}")
        return jsonify({"ok": True, "newly_flagged": newly, "notified": sent})
    except Exception as e:
        log.error(f"Plateau cron failed: {e}", exc_info=True)
        alert_admin(f"Plateau cron failed: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


@flask_app.route("/cron/spend", methods=["GET", "POST"])
def cron_spend():
    """Daily reminder to log spending; tapping it opens the Money tab."""
    if not _cron_authorized():
        return "forbidden", 403
    record_event("cron_spend")
    if not _cron_force() and job_done("cron_spend"):
        return jsonify({"skipped": "already ran today"})
    from actions import no_spend_today
    from reports import build_spend_reminder
    from settings import is_quiet_today
    if is_quiet_today() or no_spend_today():
        mark_job_done("cron_spend")
        return jsonify({"sent": False, "skipped": "quiet day or marked no-spend"})
    msg = build_spend_reminder()
    if msg is None:
        mark_job_done("cron_spend")
        return jsonify({"sent": False, "reason": "spend reminders are off"})
    sent = notify(msg, url="/?tab=money&focus=expense", tag="spend", kind="spend")
    if sent:
        mark_job_done("cron_spend")
    return _cron_json({"sent": sent}, {"message": msg})


@flask_app.route("/cron/evening", methods=["GET", "POST"])
def cron_evening():
    """Autonomous evening loop: nudge for nutrition/weight if missing, and
    write today's episodic memory summary so tomorrow's agent remembers today."""
    if not _cron_authorized():
        return "forbidden", 403
    record_event("cron_evening")
    if not _cron_force() and job_done("cron_evening"):
        return jsonify({"skipped": "already ran today",
                        "hint": "add ?force=1 to re-send for testing"})
    from reports import build_evening_checkin
    from memory_core import summarize_today
    from settings import is_quiet_today
    try:
        msg = None if is_quiet_today() else build_evening_checkin()
        sent = notify(msg, kind="evening") if msg else False
        if sent or msg is None:
            mark_job_done("cron_evening")
        episode = None
        try:
            episode = summarize_today()
        except Exception as e:
            log.error(f"Episode summary failed: {e}")
        log.info(f"Evening cron: nudge={'sent' if sent else 'skipped'}, "
                 f"episode={'saved' if episode else 'none'}")
        return jsonify({"sent": sent, "message": msg, "episode": episode})
    except Exception as e:
        log.error(f"Evening cron failed: {e}", exc_info=True)
        alert_admin(f"Evening cron failed: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


# ── WhatsApp webhook (Twilio) ──────────────────────────────────────────────────
@flask_app.route("/whatsapp", methods=["POST"])
def whatsapp_webhook():
    from twilio.twiml.messaging_response import MessagingResponse
    from twilio.request_validator import RequestValidator

    if TWILIO_AUTH_TOKEN:
        validator = RequestValidator(TWILIO_AUTH_TOKEN)
        signature = request.headers.get("X-Twilio-Signature", "")
        if not validator.validate(request.url, request.form, signature):
            log.warning("WhatsApp: invalid Twilio signature")
            return "Forbidden", 403

    from_number = request.form.get("From", "")
    user_text   = request.form.get("Body", "").strip()

    if ALLOWED_WHATSAPP_NUMBER and from_number != ALLOWED_WHATSAPP_NUMBER:
        log.warning(f"WhatsApp: ignoring message from {from_number}")
        return str(MessagingResponse())

    log.info(f"WhatsApp message from {from_number}: {user_text[:50]}")

    twiml = MessagingResponse()
    try:
        reply = process_message(user_text, source="whatsapp")
    except Exception as e:
        log.error(f"WhatsApp error: {e}", exc_info=True)
        twiml.message("Something went wrong. Please try again.")
        return str(twiml)

    for i in range(0, max(len(reply), 1), 1500):
        twiml.message(reply[i:i + 1500])
    return str(twiml)


# ── Telegram webhook ───────────────────────────────────────────────────────────
# Telegram re-delivers an update if it doesn't get a fast 200, and a slow LLM
# turn can take long enough to trigger that — remember recent update_ids so a
# retry never double-processes (and double-logs) the same message.
_seen_tg_updates: deque = deque(maxlen=100)


@flask_app.route("/telegram", methods=["POST"])
def telegram_webhook():
    # Verify the secret token Telegram echoes back (set via setWebhook)
    if TELEGRAM_WEBHOOK_SECRET:
        got = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if got != TELEGRAM_WEBHOOK_SECRET:
            log.warning("Telegram: bad webhook secret")
            return "forbidden", 403

    update = request.get_json(silent=True) or {}
    update_id = update.get("update_id")
    if update_id is not None:
        if update_id in _seen_tg_updates:
            log.info(f"Telegram: skipping duplicate update {update_id}")
            return jsonify({"ok": True})
        _seen_tg_updates.append(update_id)
    msg    = update.get("message") or update.get("edited_message")
    if not msg:
        return jsonify({"ok": True})

    chat_id = str(msg.get("chat", {}).get("id", ""))

    # Lock to the owner's chat once TELEGRAM_CHAT_ID is configured
    if TELEGRAM_CHAT_ID and chat_id != TELEGRAM_CHAT_ID:
        log.warning(f"Telegram: ignoring chat {chat_id}, expected {TELEGRAM_CHAT_ID}")
        return jsonify({"ok": True})

    voice = msg.get("voice") or msg.get("audio")
    photo = msg.get("photo")

    try:
        if voice:
            log.info(f"Telegram voice note from chat {chat_id}")
            data = download_telegram_file(voice.get("file_id"))
            reply = transcribe_and_process(data, source="telegram") if data \
                else "Couldn't download that voice note."
        elif photo:
            caption = (msg.get("caption") or "").strip()
            if "progress" in caption.lower():
                # Progress photo, not a meal: store it for the Progress tab.
                log.info(f"Telegram progress photo from chat {chat_id}")
                sizes  = [p for p in photo if (p.get("file_size") or 0) < 600_000]
                chosen = sizes[-1] if sizes else photo[0]
                data   = download_telegram_file(chosen.get("file_id"))
                if data:
                    import base64
                    _save_progress_photo(base64.b64encode(data).decode())
                    reply = "📸 Progress photo saved — see it on the app's Progress tab."
                else:
                    reply = "Couldn't download that photo."
            else:
                log.info(f"Telegram photo from chat {chat_id}")
                largest = photo[-1]  # last entry is the highest resolution
                data    = download_telegram_file(largest.get("file_id"))
                reply = analyze_meal_photo(data, caption, source="telegram") if data \
                    else "Couldn't download that photo."
        else:
            text = (msg.get("text") or "").strip()
            log.info(f"Telegram message from chat {chat_id}: {text[:50]}")
            if not text:
                return jsonify({"ok": True})
            reply = process_message(text, source="telegram")
    except Exception as e:
        log.error(f"Telegram error: {e}", exc_info=True)
        reply = "Something went wrong. Please try again."

    send_telegram(reply, chat_id)
    return jsonify({"ok": True})


# ── Discord bot ────────────────────────────────────────────────────────────────
def make_discord_client():
    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)

    @client.event
    async def on_ready():
        log.info(f"Discord bot logged in as {client.user}")

    @client.event
    async def on_message(message: discord.Message):
        if message.author == client.user:
            return
        log.info(f"Discord message from {message.author} (id={message.author.id}): {message.content[:50]}")
        if DISCORD_USER_ID and str(message.author.id) != str(DISCORD_USER_ID):
            log.warning(f"Discord: ignoring message from {message.author.id}, expected {DISCORD_USER_ID}")
            return

        text = message.content.strip()
        if not text:
            return

        async with message.channel.typing():
            try:
                reply = process_message(text, source="discord")
            except Exception as e:
                log.error(f"Discord error: {e}", exc_info=True)
                await message.channel.send("Something went wrong. Please try again.")
                return

        for i in range(0, max(len(reply), 1), 1900):
            await message.channel.send(reply[i:i + 1900])

    return client


# ── Start services ─────────────────────────────────────────────────────────────
def run_discord():
    if not DISCORD_TOKEN:
        log.warning("DISCORD_BOT_TOKEN not set - Discord bot disabled.")
        return
    try:
        log.info(f"Starting Discord bot, token starts with: {DISCORD_TOKEN[:10]}...")
        client = make_discord_client()
        client.run(DISCORD_TOKEN)
    except Exception as e:
        log.error(f"Discord bot crashed: {e}", exc_info=True)


if __name__ == "__main__":
    threading.Thread(target=run_discord, daemon=True).start()
    port = int(os.environ.get("PORT", 5000))
    flask_app.run(host="0.0.0.0", port=port)
