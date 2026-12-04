"""Routines: scheduled tasks that prepare work, offered right after the first win (D-D).

suggest() picks up to 4 routines (so they fit one multi-select question) from a fixed catalog, using what the agent
told setup (agent/profile.md: work hours, typical day, time drains, what they
want off their plate, time zone; agent/tools.md; settings.json: CRM, backup
frequency, lane), leaving out any routine already made. record() saves the ones the agent ticked and set up in
settings.json under routines.created. list_routines() reads them back.

Routines prepare work: briefs, lists and drafts that wait in drafts/pending
for the agent's okay. They never send, post or book anything. Each prompt is
fixed text from the catalog below and is never built from client data, so a
scheduled run can't carry a client's details in its instructions.
"""

import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import settings

ENDING = ("Don't send, post or book anything. Anything for a client waits in my drafts for my okay. "
          "Don't ask questions.")

KINDS = ("weekdays", "daily", "weekly", "twice-daily", "every-3-days")
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
HOW = ("tool", "by-hand")

# id: (name, prompt). The prompts are fixed: nothing from the agent's files
# or their clients is ever put into them.
CATALOG = {
    "morning-brief": (
        "Morning brief",
        "Run the Insured OS daily brief for today: who to call, what's due and what needs me first. " + ENDING),
    "follow-up-drafts": (
        "Follow-up drafts",
        "Use Insured OS follow-up to prepare today's follow-up drafts and leave them in my drafts, waiting for "
        "my okay. Check each one with the Insured OS compliance check first. " + ENDING),
    "birthdays-reviews": (
        "Birthdays and reviews",
        "Use Insured OS client care to list this week's client birthdays and policy reviews. Don't draft "
        "anything unless I've set that up. " + ENDING),
    "week-numbers": (
        "Your week in numbers",
        "Use the Insured OS daily brief to give me this week's numbers and next week's focus. " + ENDING),
    "backup": (
        "Backup",
        "Run my Insured OS backup with the plugin's own backup tool, only if a copy is due. Tell me in one line "
        "where the copy went, that it wasn't due yet, or what stopped it. Don't change anything else. " + ENDING),
}

# One multi-select question holds at most 4 options.
MAX_SUGGESTIONS = 4

DEFAULT_START = (8, 0)
DEFAULT_END = (17, 0)

# Words in what the agent said that tie a routine to it.
_TIES = {
    "morning-brief": ("my day", "plan", "organiz", "who to call", "what to do", "priorit", "overwhelm",
                      "scattered", "busy", "schedule", "calendar", "brief"),
    "follow-up-drafts": ("follow", "call back", "callback", "chase", "chasing", "nurtur", "lead", "touch",
                         "slip", "forget", "missing"),
    "birthdays-reviews": ("birthday", "review", "anniversar", "retention", "client care", "check in",
                          "check-in", "existing client", "renewal", "keep in touch"),
    "week-numbers": ("number", "goal", "track", "production", "sales", "income", "metric", "how i'm doing",
                     "results", "report"),
}

_WHY_TIED = {
    "morning-brief": "You said you'd like your day planned for you, so this has it ready before you start.",
    "follow-up-drafts": "You said follow-ups take your time or slip, so this has today's drafts waiting.",
    "birthdays-reviews": "You said staying in touch with clients matters, so this lists who's due each week.",
    "week-numbers": "You said you want to keep an eye on your numbers, so this sums up your week.",
}

_WHY_GENERAL = {
    "morning-brief": "Starts each workday with who to call and what's due, so nothing waits on you to dig.",
    "follow-up-drafts": "Has today's follow-ups drafted and checked by mid-afternoon, ready for your okay.",
    "birthdays-reviews": "Every Monday, the week's birthdays and policy reviews, so no client is forgotten.",
    "week-numbers": "Every Friday, your week's numbers and next week's focus, in one short note.",
}

_FIRST_JOB_ROUTINE = {"my-day": "morning-brief", "follow-ups": "follow-up-drafts",
                      "pending-cases": "morning-brief", "old-leads": "follow-up-drafts"}

_FREQ_WORDS = {"twice-daily": "twice a day", "daily": "every day", "every-3-days": "every 3 days",
               "weekly": "every week"}


class RoutineError(ValueError):
    """A routine that can't be saved. The message is plain words."""


# ------------------------------------------------------------- reading files


def _profile(data_dir) -> Dict[str, object]:
    try:
        from .records import read_frontmatter
        return read_frontmatter(Path(data_dir) / "agent" / "profile.md") or {}
    except Exception:  # noqa: BLE001  a profile that can't be read means nothing is known yet
        return {}


def _tools(data_dir) -> Dict[str, object]:
    try:
        from .records import read_frontmatter
        return read_frontmatter(Path(data_dir) / "agent" / "tools.md") or {}
    except Exception:  # noqa: BLE001
        return {}


def _text(value) -> str:
    if isinstance(value, (list, tuple)):
        return " ".join(_text(v) for v in value)
    if isinstance(value, dict):
        return " ".join(_text(v) for v in value.values())
    return str(value or "").strip()


# ------------------------------------------------------------- working hours

_TIME = r"(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?"
_RANGE = re.compile(_TIME + r"\s*(?:to|-|\u2013|until|till)\s*" + _TIME, re.I)


def _hm(hour: str, minute: Optional[str], half: Optional[str]) -> Optional[Tuple[int, int]]:
    h = int(hour)
    m = int(minute or 0)
    if h > 23 or m > 59:
        return None
    mark = (half or "").lower().replace(".", "")
    if mark == "pm" and h < 12:
        h += 12
    elif mark == "am" and h == 12:
        h = 0
    return h, m


def working_day(profile: Dict[str, object]) -> Tuple[Optional[Tuple[int, int]], Optional[Tuple[int, int]]]:
    """(start, end) as (hour, minute) from work_hours, then typical_day, or (None, None) when they don't say.
    "9 to 6" reads as 9:00 to 18:00: an end at or before the start is taken as the afternoon."""
    for key in ("work_hours", "typical_day"):
        match = _RANGE.search(_text(profile.get(key)))
        if not match:
            continue
        start = _hm(match.group(1), match.group(2), match.group(3))
        end = _hm(match.group(4), match.group(5), match.group(6))
        if start is None or end is None:
            continue
        if not match.group(6) and end <= start and end[0] < 12:
            end = (end[0] + 12, end[1])
        if not match.group(3) and start[0] < 6 and end[0] >= 12:
            start = (start[0] + 12, start[1])  # "1 to 9" in the evening: rare, but read it the way it's meant
        if end <= start:
            continue
        return start, end
    return None, None


def _clock(hm: Tuple[int, int]) -> str:
    return "%02d:%02d" % hm


def _shift(hm: Tuple[int, int], minutes: int) -> Tuple[int, int]:
    total = max(0, min(23 * 60 + 59, hm[0] * 60 + hm[1] + minutes))
    return total // 60, total % 60


# ------------------------------------------------------------------ suggest


def _said(profile: Dict[str, object]) -> str:
    return " ".join(_text(profile.get(k)) for k in ("typical_day", "time_drains", "wants_off_plate", "role")).lower()


def suggest(data_dir, current: Optional[Dict[str, object]] = None) -> Dict[str, object]:
    """Up to 4 routines to offer, from what's on file. A routine already in routines.created (the backup
    made in step 0, or one made earlier) is never offered again. When there are more than 4, the ones not
    recommended go first, from the end of the list.

    {"time_zone": str, "working_day": {"start", "end", "known"},
     "suggestions": [{"id", "name", "cadence": {"kind", "times", "day"?}, "why", "prompt", "recommended"}]}
    """
    current = current if current is not None else settings.load(data_dir)
    profile = _profile(data_dir)
    tools = _tools(data_dir)
    start, end = working_day(profile)
    known = start is not None
    start = start or DEFAULT_START
    end = end or DEFAULT_END
    said = _said(profile)
    tied = {rid for rid, words in _TIES.items() if any(w in said for w in words)}
    first = _FIRST_JOB_ROUTINE.get(str(current.get("first_job") or ""))
    backup = current.get("backup") if isinstance(current.get("backup"), dict) else {}
    frequency = str(backup.get("frequency") or "").strip().lower()

    afternoon = _shift(end, -150) if known else (14, 0)
    if afternoon < (12, 0):
        afternoon = (12, 0)
    cadences = {
        "morning-brief": {"kind": "weekdays", "times": [_clock(_shift(start, -30))]},
        "follow-up-drafts": {"kind": "weekdays", "times": [_clock(afternoon)]},
        "birthdays-reviews": {"kind": "weekly", "times": [_clock(_shift(start, 30))], "day": "monday"},
        "week-numbers": {"kind": "weekly", "times": [_clock(_shift(end, -60))], "day": "friday"},
    }
    out: List[Dict[str, object]] = []
    for rid in ("morning-brief", "follow-up-drafts", "birthdays-reviews", "week-numbers"):
        name, prompt = CATALOG[rid]
        why = _WHY_TIED[rid] if rid in tied else _WHY_GENERAL[rid]
        if rid == "follow-up-drafts" and rid not in tied:
            crm = current.get("crm") if isinstance(current.get("crm"), dict) else {}
            if crm.get("type") or _text(tools.get("crm")):
                why = "Has today's follow-ups for the people in your CRM drafted and checked, ready for your okay."
        out.append({"id": rid, "name": name, "cadence": cadences[rid], "why": why, "prompt": prompt,
                    "recommended": rid in tied or rid == first or rid == "morning-brief"})
    if frequency in settings.BACKUP_FREQUENCIES:
        name, prompt = CATALOG["backup"]
        out.append({"id": "backup", "name": name, "cadence": backup_cadence(frequency, end),
                    "why": "You picked a backup %s, so this keeps your dated copies coming without you "
                           "thinking about it." % _FREQ_WORDS[frequency],
                    "prompt": prompt, "recommended": True})
    made = _created_ids(current)
    out = [item for item in out if item["id"] not in made]
    while len(out) > MAX_SUGGESTIONS:
        spare = [i for i, item in enumerate(out) if not item["recommended"]]
        out.pop(spare[-1] if spare else -1)
    return {
        "time_zone": _text(profile.get("time_zone")),
        "working_day": {"start": _clock(start), "end": _clock(end), "known": known},
        "suggestions": out,
    }


def _created_ids(current: Dict[str, object]) -> set:
    routines = current.get("routines") if isinstance(current.get("routines"), dict) else {}
    return {str(r.get("id")) for r in (routines.get("created") or []) if isinstance(r, dict) and r.get("id")}


def backup_cadence(frequency: str, end: Tuple[int, int] = DEFAULT_END) -> Dict[str, object]:
    after = _clock(_shift(end, 30))
    if frequency == "twice-daily":
        return {"kind": "twice-daily", "times": ["12:30", after]}
    if frequency == "weekly":
        return {"kind": "weekly", "times": [after], "day": "friday"}
    return {"kind": frequency, "times": [after]}


# ------------------------------------------------------------------- record


def check_cadence(cadence) -> Dict[str, object]:
    """The cadence in its saved shape, or RoutineError in plain words."""
    if not isinstance(cadence, dict):
        raise RoutineError("The schedule has to say how often and at what time, like weekdays at 07:30.")
    kind = str(cadence.get("kind") or "").strip().lower()
    if kind not in KINDS:
        raise RoutineError("How often can be weekdays, daily, weekly, twice-daily or every-3-days.")
    times = cadence.get("times")
    if isinstance(times, str):
        times = [times]
    if not isinstance(times, list) or not times:
        raise RoutineError("The schedule needs at least one time, like 07:30.")
    clean = []
    for t in times:
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(t).strip())
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
            raise RoutineError("Times are on the 24-hour clock, like 07:30 or 16:00.")
        clean.append("%02d:%s" % (int(m.group(1)), m.group(2)))
    want = 2 if kind == "twice-daily" else 1
    if len(clean) != want:
        raise RoutineError("Twice a day needs two times; every other schedule needs one.")
    out: Dict[str, object] = {"kind": kind, "times": clean}
    if kind == "weekly":
        day = str(cadence.get("day") or "").strip().lower()
        if day not in DAYS:
            raise RoutineError("A weekly routine needs a day, like monday or friday.")
        out["day"] = day
    return out


def record(data_dir, rid: str, cadence, how: str, now: Optional[datetime] = None) -> Dict[str, object]:
    """Save one routine the agent ticked in settings.json routines.created (the same id replaces the
    older entry) and mark routines as offered. Returns the saved entry."""
    rid = str(rid or "").strip().lower()
    if rid not in CATALOG:
        raise RoutineError("That isn't one of the routines. They are: %s." % ", ".join(CATALOG))
    how = str(how or "").strip().lower()
    if how not in HOW:
        raise RoutineError("Say how it was set up: tool (Claude scheduled it) or by-hand (the agent did).")
    entry = {"id": rid, "name": CATALOG[rid][0], "cadence": check_cadence(cadence), "how": how,
             "created_at": (now or datetime.now()).replace(microsecond=0).isoformat()}
    with settings.locked(data_dir):
        current = settings.load(data_dir)
        routines = current.get("routines") if isinstance(current.get("routines"), dict) else {}
        created = [r for r in (routines.get("created") or []) if isinstance(r, dict) and r.get("id") != rid]
        created.append(entry)
        current["routines"] = {"offered": True, "created": created}
        settings.save(data_dir, current)
    return entry


def list_routines(data_dir) -> Dict[str, object]:
    current = settings.load(data_dir)
    routines = current.get("routines") if isinstance(current.get("routines"), dict) else {}
    created = [r for r in (routines.get("created") or []) if isinstance(r, dict)]
    return {"offered": bool(routines.get("offered")), "created": created}
