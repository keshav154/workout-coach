"""
Periodization / mesocycle planning — structured multi-week training blocks with
a planned volume ramp and a scheduled deload, instead of week-to-week only.

A block runs `mesocycle_weeks` (a learned param): accumulation weeks where
working-set volume on primary lifts ramps up, then a final deload week. The
current week is derived from how many weeks the user has been training, so it
needs no manual bookkeeping and survives missed weeks. Deterministic — no LLM.

This coordinates with the existing per-exercise double progression: the
mesocycle says HOW MUCH volume (extra sets) and WHEN to back off; progression
still decides the weight/reps within that.
"""

import logging
from datetime import datetime, timedelta

from agent_core import load_log, today

log = logging.getLogger(__name__)

MAX_EXTRA_SETS = 2          # cap the accumulation ramp so it never runs away
MAX_TOTAL_SETS = 5          # never prescribe more than this for one lift
PRIMARY_LIFTS = 2           # extra sets go to the day's first N compound lifts
BREAK_RESET_DAYS = 21       # 3+ weeks off restarts the block at the base week


def _session_dates(log: dict) -> list:
    out = []
    for s in log.get("sessions", []):
        try:
            out.append(datetime.strptime(s.get("date", ""), "%Y-%m-%d").date())
        except (TypeError, ValueError):
            pass
    return sorted(out)


def _weeks_training(log: dict) -> int:
    """Completed TRAINING weeks in the current block run: calendar weeks
    (Mon-Sun) before this one that had at least one session, counted since
    the last break of BREAK_RESET_DAYS+. Weeks you didn't train don't advance
    the block, and coming back from a long break starts fresh at the base
    week — instead of landing you in a deload (or a high-volume week) just
    because the calendar moved on."""
    dates = _session_dates(log)
    now = today()
    if not dates or (now - dates[-1]).days >= BREAK_RESET_DAYS:
        return 0
    run_start = 0
    for i in range(1, len(dates)):
        if (dates[i] - dates[i - 1]).days >= BREAK_RESET_DAYS:
            run_start = i
    this_monday = now - timedelta(days=now.weekday())
    weeks = {d - timedelta(days=d.weekday()) for d in dates[run_start:]}
    return len([w for w in weeks if w < this_monday])


def mesocycle_status(log: dict | None = None) -> dict:
    """Where the user is in the current block, and what it prescribes.
    Returns {week, total_weeks, phase, is_deload_week, extra_sets, focus,
    weeks_to_deload}."""
    from learned_params import get_param
    log = log if log is not None else load_log()
    total = get_param("mesocycle_weeks")
    week = (_weeks_training(log) % total) + 1        # 1-based within the block
    is_deload = week == total

    if is_deload:
        phase = "deload"
        extra = 0
        focus = ("Deload week — today's weights are lighter on purpose; keep the "
                 "same sets and reps and move well. Next week starts a fresh "
                 "block and you'll come back stronger.")
    else:
        # Accumulation: ramp extra working sets on the main lifts across the block.
        extra = min(MAX_EXTRA_SETS, week - 1)
        if week == 1:
            phase = "base"
            focus = "Base week — establish your working weights; volume is at baseline."
        else:
            phase = "accumulation"
            focus = (f"Accumulation — +{extra} working set(s) on today's main lift(s) "
                     f"(already added below) to drive volume up this block.")
    return {
        "week": week, "total_weeks": total, "phase": phase,
        "is_deload_week": is_deload, "extra_sets": extra, "focus": focus,
        "weeks_to_deload": (0 if is_deload else total - week),
    }


def apply_block_sets(exercises: list[dict], extra: int) -> list[int]:
    """Extra sets for each exercise in a day's list: `extra` on the first
    PRIMARY_LIFTS compound lifts (scheme-based ones excluded), capped at
    MAX_TOTAL_SETS."""
    from settings import _COMPOUND
    out, given = [], 0
    for ex in exercises:
        add = 0
        if extra > 0 and given < PRIMARY_LIFTS and not ex.get("scheme") \
                and _COMPOUND.search((ex.get("name") or "").lower()):
            base = int(ex.get("sets") or 3)
            add = max(0, min(extra, MAX_TOTAL_SETS - base))
            given += 1
        out.append(add)
    return out


def format_mesocycle_block(log: dict | None = None) -> str:
    """Prompt block so the coach frames today within the training block."""
    m = mesocycle_status(log)
    line = (f"TRAINING BLOCK: week {m['week']} of {m['total_weeks']} "
            f"({m['phase']}). {m['focus']}")
    if not m["is_deload_week"] and m["weeks_to_deload"] <= 1:
        line += " (deload comes next week.)"
    return line
