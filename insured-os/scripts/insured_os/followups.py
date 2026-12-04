"""Follow-up tasks (follow-up skill, contracts C01 and OP01/OP04): next actions that come from what really
happened, kept once, with a history.

File: <data folder>/tasks.csv. Add-only: each change to a task is a new line with the same task_id, and the
newest line wins. Nothing is ever edited or deleted, so a completed, cancelled or stopped task leaves the
queue but its history stays. Columns are contract C01's, plus channel and purpose so a stop can be applied:

  task_id, created_at, source_event_id, source_skill, source_ref, person_id, household_id, case_id,
  owner_actor, text, due_at, time_zone, status, reason, completed_at, completion_ref, channel, purpose

States: open, waiting, blocked, snoozed, completed, cancelled.
- The same source event always gives the same task ids, so running the same note or event again updates
  the one task instead of adding a copy. A new event makes new tasks; two tasks for one person live side by
  side and never replace each other.
- A sequence (new lead, no-show, quote, nurture) is counted from the day of the real event. Asking again
  doesn't restart it: an open sequence of the same kind is returned as it is.
- A step is completed only by a real touch in logs/touch-log.csv (a send through a connector, which the
  post-send hook logs, or a touch the agent made by hand, logged with ios_touch.py). Both count the same.
  A draft or a planned send never completes anything.
- A real reply (an incoming touch in the log) cancels the sequence prompts still waiting and adds one task:
  answer them.
- Snoozed and waiting tasks come back on their date. Before that they're never overdue.
- Someone whose stop covers a task never shows up in the queue for it, whatever old task or draft is left.
- Blocked or unknown (no due date, missing information) stays visible as blocked; it never counts as done.

Lead rows keep their own next_step and next_step_date. The queue shows them beside these tasks (marked as
from the lead record) so nothing planned there is hidden, and never overwrites them, except that a
"not interested" or "bad number" outcome sets the lead's status, as the data model says.

Standard library only.
"""

import hashlib
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import identity, records, sequences

TASKS_FILE = "tasks.csv"
TASK_HEADER = ["task_id", "created_at", "source_event_id", "source_skill", "source_ref", "person_id",
               "household_id", "case_id", "owner_actor", "text", "due_at", "time_zone", "status", "reason",
               "completed_at", "completion_ref", "channel", "purpose"]
STATES = ("open", "waiting", "blocked", "snoozed", "completed", "cancelled")
LIVE = ("open", "waiting", "blocked", "snoozed")
CLOSED = ("completed", "cancelled")
SALES_PURPOSES = ("sales", "marketing", "quote", "follow_up", "")
PHONE_CHANNELS = ("sms", "call", "whatsapp", "voicemail")
CHANNEL_ALIASES = {"text": "sms", "texts": "sms", "phone": "call", "e-mail": "email", "wa": "whatsapp"}
DISPOSITIONS = ("snooze", "waiting", "not_interested", "bad_number", "agent_declined", "stopped")
LEAD_STOP_STATUSES = ("opted_out",)
_TEXT_MAX = 200


class FollowUpError(ValueError):
    """Something the tool won't do, in plain words."""


# ---------------------------------------------------------------- basics


def tasks_path(data_dir) -> Path:
    return Path(data_dir) / TASKS_FILE


def task_id_for(source_event_id: str, key: str) -> str:
    raw = "%s|%s" % (str(source_event_id or "").strip(), str(key or "").strip())
    return "T-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def _norm_channel(ch) -> str:
    c = str(ch or "").strip().lower()
    return CHANNEL_ALIASES.get(c, c)


def _utc_iso(moment: Optional[datetime] = None) -> str:
    m = moment or datetime.now(timezone.utc)
    if m.tzinfo is None:
        m = m.replace(tzinfo=timezone.utc)
    return m.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _zone(data_dir):
    return records._zone(records.agent_zone_name(data_dir))


def today_for(data_dir, today=None, now=None) -> date:
    if today:
        return sequences._as_date(today)
    return records.agent_today(data_dir, now)


def _day(value) -> Optional[date]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def weekday_words(d: Optional[date]) -> str:
    """"Tue 11/17": the weekday comes from the date itself, never from memory."""
    if d is None:
        return ""
    return "%s %d/%d" % (d.strftime("%a"), d.month, d.day)


# Words the shared health scanner doesn't catch yet (handed to compliance-guard's owner). Used only here, for
# tasks, reasons and references, so it can only make this tool stricter.
_EXTRA_HEALTH = re.compile(
    r"\b(mri|ct scan|x-?ray|biops(?:y|ies)|oncolog\w*|cardiolog\w*|exam results?|lab results?|labs|"
    r"blood (?:pressure|work|test)s?|cholesterol|surgery|hospital\w*|diagnos\w*|prescri\w*|medications?|"
    r"meds|therap(?:y|ist)|(?:in|to|from|out\s+of)\s+rehab|rehab\s+(?:center|stay|program)|dialysis|stroke|tumou?r|pregnan\w*)\b", re.I)


# For message bodies: only the words the shared scanner misses and that never name a product, plus anything that
# reports what underwriting or the carrier thinks of someone's health. Product names ("hospital indemnity plan",
# "prescription drug plan") are left alone, so a message about coverage isn't refused for naming it.
BODY_HEALTH = re.compile(
    r"\b(mri|ct scan|biops(?:y|ies)|oncolog\w*|exam results?|lab results?|test results?|blood work|"
    r"medical (?:records|history|review|exam results?)|health (?:history|review|questions? came back))\b"
    r"|\bunderwrit\w*\b[^.?!\n]{0,40}\b(?:fine|ok|okay|happy|good|comfortable|cleared|concern\w*|worried|"
    r"accept\w*|reviewing|looked at|look at|keep going|moving|signed off|satisfied)\b"
    r"|\b(?:carrier|insurer|company)\b[^.?!\n]{0,30}\b(?:fine|ok|okay|happy|comfortable) with (?:your|her|his|their)\b",
    re.I)


def body_health_hit(text: str) -> str:
    """The first words in a message body that carry a health detail or an underwriting view, or ""."""
    m = BODY_HEALTH.search(str(text or ""))
    return m.group(0) if m else ""


def check_private(text: str, field: str = "task text") -> None:
    """Task text, reasons and references stay free of health details, policy, Social Security, bank and ID
    numbers. `field` names what's being checked, so the refusal says which words to change."""
    from .compliance import content
    t = str(text or "")
    if not t.strip():
        return
    if content.scan_health(t, "sms") or _EXTRA_HEALTH.search(t):
        raise FollowUpError("That %s has a health detail in it. Keep it plain (\"call Dana back about her "
                            "application\"); health notes belong in her private record." % field)
    _fixed, found = content.scan_sensitive(t, "sms")
    if any(f.get("severity") in ("blocked", "fixed") for f in found):
        raise FollowUpError("That %s has a number that has to stay private (a policy, Social Security, bank or "
                            "ID number). Leave it out." % field)


_ID_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_ID_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[A-Za-z]{2,}")
_ID_DATETIME = re.compile(r"\d{4}-\d\d-\d\d(?:T\d\d:\d\d(?::\d\d)?Z?)?")
# A phone in an id: a 10-digit number written with phone punctuation or spaces (215-555-0143, (215) 555 0143,
# +1 215.555.0143), or a bare 10 digits (11 starting with 1) that stands on its own. A CRM's all-digit record id
# behind a label (hubspot:contact:151234567890), a compact date (20261116) and a case number aren't phones.
_ID_PHONE = re.compile(
    r"(?:\+?1[\s.-]?)?\(?\b\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}\b"
    r"|(?<![\w:-])(?:1)?\d{10}(?![\w-])")


def check_identifier(value: str, field: str) -> None:
    """Ids and references a caller gives (a source event, a case id, an operation target) never hold a phone,
    an email, a health detail or a private number; they're refused, not rewritten, since they feed stable ids."""
    v = str(value or "")
    if not v.strip():
        return
    if _ID_EMAIL.search(v) or _ID_PHONE.search(_ID_DATETIME.sub(" ", v)):
        raise FollowUpError("That %s looks like it holds a phone number or email. Use an id or a short label "
                            "(\"meeting:2026-11-16-johnson\"), never contact details." % field)
    if _ID_SSN.search(v):
        raise FollowUpError("That %s looks like it holds a Social Security number. Leave it out." % field)
    from .compliance import content
    if content.scan_health(v, "sms") or _EXTRA_HEALTH.search(v):
        raise FollowUpError("That %s has a health detail in it. Use an id or a short label." % field)


def read_tasks(data_dir) -> List[Dict[str, str]]:
    p = tasks_path(data_dir)
    if not p.is_file():
        return []
    return records.read_csv(p)


def current_tasks(data_dir) -> Dict[str, Dict[str, str]]:
    """task_id -> its newest line, in the order tasks were first made."""
    out: Dict[str, Dict[str, str]] = {}
    for row in read_tasks(data_dir):
        tid = (row.get("task_id") or "").strip()
        if tid:
            out[tid] = row
    return out


def mirror_rows(data_dir) -> Dict[str, object]:
    """Return the optional CRM Tasks projection keyed by task_id. The local ledger remains authoritative."""
    fields = ("task_id", "owner_actor", "text", "due_at", "time_zone", "status", "completed_at")
    out, held = [], []
    for task_id, task in current_tasks(data_dir).items():
        row = {k: task.get(k) or "" for k in fields}
        if row["status"] not in STATES:
            held.append(task_id)
            continue
        try:
            for field in ("text", "owner_actor"):
                check_private(row[field], field)
                check_identifier(row[field], field)
        except FollowUpError:
            held.append(task_id)
            continue
        if row["status"] in LIVE and stop_state(data_dir, task.get("person_id") or "", task.get("channel") or "",
                                                task.get("purpose") or "")["stopped"]:
            row.update(status="blocked", text="Contact stopped. Check the local record before taking action.")
        out.append(row)
    return {"result": "preview", "key": "task_id", "columns": list(fields), "rows": out,
            "held_task_ids": held, "written": 0}


def _write(data_dir, row: Dict[str, str], dry_run: bool) -> bool:
    """Add a line for this task unless its newest line already says the same. True when one was added."""
    current = current_tasks(data_dir).get(row["task_id"])
    if current is not None and all((current.get(k) or "") == (row.get(k) or "") for k in TASK_HEADER):
        return False
    if not dry_run:
        from . import migrate
        migrate.ensure_current(data_dir)
        records.append_csv(tasks_path(data_dir), row, TASK_HEADER)
    return True


def _changed(row: Dict[str, str], **fields) -> Dict[str, str]:
    new = {k: (row.get(k) or "") for k in TASK_HEADER}
    for k, v in fields.items():
        new[k] = "" if v is None else str(v)
    return new


# ---------------------------------------------------------------- people and stops


def find_person(data_dir, person_id=None, phone=None, email=None, name=None) -> identity.Person:
    p = identity.resolve(data_dir, person_id=person_id, phone=phone, email=email, name=name)
    if not p.found:
        raise FollowUpError("I can't find that person in your records. Give me their lead or person id, phone "
                            "or email, or add them first.")
    if p.conflict:
        raise FollowUpError("Those details point at different people in your records. Tell me which person "
                            "this is for.")
    return p


def _household_of(p: identity.Person) -> str:
    rec = p.record or {}
    return str(rec.get("household_id") or "").strip()


def first_name(p: identity.Person) -> str:
    rec = p.record or {}
    return str(rec.get("first_name") or (p.name or "").split(" ")[0] or "").strip()


def stop_state(data_dir, person_id: str, channel: str = "", purpose: str = "") -> Dict[str, object]:
    """Does a stop on file keep this task (or draft) from going to them?

    A stop on a channel stops everything on it; any stop except an email unsubscribe also stops sales and
    marketing on every channel (decision D10). With no channel named, a sales task is stopped only when
    every way of reaching them is stopped for sales.
    """
    ch = _norm_channel(channel)
    if ch == "voicemail":
        ch = "call"
    sales = str(purpose or "").strip().lower() in SALES_PURPOSES
    chans = [ch] if ch in records.CHANNELS else ["sms", "call", "email"]
    notes = []
    blocked = []
    for c in chans:
        st = records.opt_out_status(data_dir, c, person_id=person_id)
        hit = bool(st.get("all_messages") or (sales and st.get("marketing")))
        blocked.append(hit)
        if hit and st.get("note"):
            notes.append(st["note"])
    stopped = all(blocked) if blocked else False
    return {"stopped": stopped, "why": notes[0] if (stopped and notes) else ""}


# ---------------------------------------------------------------- touches


def touch_ref(row: Dict[str, str]) -> str:
    """The one reference to a touch-log line: its time, whose line it is, the channel and the direction.
    The person is part of it, so two people reached in the same second are two touches."""
    cell = "_".join(str(row.get("person_id") or "-").split()) or "-"
    return "touch-log:%s %s %s %s" % ((row.get("timestamp") or "").strip(), cell,
                                      (row.get("channel") or "").strip().lower(),
                                      (row.get("direction") or "out").strip().lower() or "out")


_touch_ref = touch_ref


def ref_key(ref: str, owner: str) -> Optional[Tuple[str, str, str, str]]:
    """(owner, time, channel, direction) for a touch reference; older references without the person read
    the same way, tied to the task's own person."""
    ref = str(ref or "").strip()
    if not ref.startswith("touch-log:"):
        return None
    parts = ref[len("touch-log:"):].split()
    if len(parts) < 3:
        return None
    return (str(owner or ""), parts[0], parts[-2].lower(), parts[-1].lower())


def touch_key(row: Dict[str, str], owner: str) -> Tuple[str, str, str, str]:
    return (str(owner or ""), (row.get("timestamp") or "").strip(), (row.get("channel") or "").strip().lower(),
            (row.get("direction") or "out").strip().lower() or "out")


def _touches(data_dir, p: identity.Person, since: Optional[datetime] = None) -> List[Tuple[datetime, Dict]]:
    return records.touches_for(data_dir, person=p, since=since, direction=None)


def _used_keys(data_dir) -> set:
    """Every touch already used by a task, keyed to that task's person."""
    used = set()
    for row in read_tasks(data_dir):
        for k in ("completion_ref", "source_ref"):
            key = ref_key(row.get(k) or "", row.get("person_id") or "")
            if key:
                used.add(key)
    return used


def _counts_for_sequence(row: Dict[str, str]) -> bool:
    """An outgoing touch advances a sales follow-up only when it was sales work too (or unlabeled)."""
    pu = (row.get("purpose") or "").strip().lower()
    return pu in ("", "sales", "marketing", "quote")


# ---------------------------------------------------------------- sequences


def _is_step(row: Dict[str, str], kind: Optional[str] = None) -> bool:
    ref = (row.get("source_ref") or "")
    return ref.startswith("sequence:%s:" % kind) if kind else ref.startswith("sequence:")


def _local_start(day: date, data_dir) -> datetime:
    zone = _zone(data_dir)
    start = datetime(day.year, day.month, day.day)
    if zone is not None:
        return start.replace(tzinfo=zone).astimezone(timezone.utc)
    return start.astimezone(timezone.utc)


def _answer_row(data_dir, p: identity.Person, trow: Dict[str, str], ts: datetime,
                now: Optional[datetime]) -> Dict[str, str]:
    """The one task a real reply makes: answer them."""
    pid = p.person_id
    event_id = "reply:%s:%s" % (pid, (trow.get("timestamp") or "").strip())
    local_day = ts.astimezone(_zone(data_dir) or timezone.utc).date()
    return {"task_id": task_id_for(event_id, "answer"), "created_at": _utc_iso(now),
            "source_event_id": event_id, "source_skill": "follow-up", "source_ref": touch_ref(trow),
            "person_id": pid, "household_id": _household_of(p), "case_id": "", "owner_actor": "agent",
            "text": "Answer %s's reply" % (p.name or pid), "due_at": local_day.isoformat(),
            "time_zone": records.agent_zone_name(data_dir), "status": "open", "reason": "",
            "completed_at": "", "completion_ref": "", "channel": _norm_channel(trow.get("channel")),
            "purpose": ""}


def _replies_since(data_dir, p: identity.Person, since: datetime) -> List[Tuple[datetime, Dict[str, str]]]:
    return [(ts, r) for ts, r in _touches(data_dir, p, since=since)
            if (r.get("direction") or "").strip().lower() == "in"]


def start_sequence(data_dir, kind: str, person_id=None, phone=None, email=None, name=None, event_date=None,
                   today=None, restart: bool = False, channel: str = "", source_skill: str = "follow-up",
                   now: Optional[datetime] = None, dry_run: bool = False) -> Dict[str, object]:
    """Plan a sequence from the real event that started it. Returns what was planned (or why not).

    A reply already in the touch log since the event means there's nothing to chase: no steps are planned,
    and one "answer them" task is added instead (replied_since). Running the same event again finishes a
    plan a failed write left half done, and adds nothing when it's whole.
    """
    k = sequences.normalize_kind(kind)
    if not event_date:
        raise FollowUpError("A sequence starts from a real event. Give its date with --event-date (the day of "
                            "the inquiry, the missed meeting or the quote).")
    p = find_person(data_dir, person_id, phone, email, name)
    pid = p.person_id
    day0 = sequences._as_date(event_date)
    t = today_for(data_dir, today, now)
    if day0 > t:
        raise FollowUpError("The event date %s is after today. A sequence starts from something that already "
                            "happened. For a day said in words, use `when --past`." % day0.isoformat())
    purpose = sequences.KIND_PURPOSE[k]
    event_id = "%s:%s:%s" % (k, pid, day0.isoformat())
    current = current_tasks(data_dir)
    mine = [r for r in current.values() if (r.get("person_id") or "") == pid and _is_step(r, k)]
    same = [r for r in mine if (r.get("source_event_id") or "") == event_id]
    if not same:
        stop = stop_state(data_dir, pid, channel, purpose)
        if stop["stopped"]:
            return {"result": "stopped", "person_id": pid, "written": 0, "tasks": [],
                    "message": "Nothing planned: %s" % stop["why"]}
    offsets, source, notes = sequences.offsets_for(k, data_dir)
    if same:
        total = max((int(str(r.get("source_ref") or "").rsplit("/", 1)[-1]) for r in same
                     if str(r.get("source_ref") or "").rsplit("/", 1)[-1].isdigit()), default=len(offsets))
        if total != len(offsets):
            offsets = [int(x) for x in sequences.DEFAULT_SEQUENCES[k]] if total == len(
                sequences.DEFAULT_SEQUENCES[k]) else offsets
    running = [r for r in mine if (r.get("status") or "") in LIVE and r not in same]
    written = 0
    if not same:
        # A reply logged since the event that hasn't been answered yet: nothing to chase. Counted from the day
        # after the event (the event day's own contact is part of the event), never for a nurture, which is
        # planned on purpose after a conversation.
        replies = []
        if k != "nurture":
            since = _local_start(day0 + timedelta(days=1), data_dir) - timedelta(seconds=1)
            touches = _touches(data_dir, p, since=since)
            for idx, (ts, trow) in enumerate(touches):
                if (trow.get("direction") or "").strip().lower() != "in":
                    continue
                answered = any((r.get("direction") or "out").strip().lower() != "in" and t2 > ts
                               for t2, r in touches[idx + 1:])
                if not answered:
                    replies.append((ts, trow))
        if replies:
            ts, trow = replies[-1]
            row = _answer_row(data_dir, p, trow, ts, now)
            written += _write(data_dir, row, dry_run)
            return {"result": "replied_since", "person_id": pid, "name": p.name, "written": written,
                    "dry_run": dry_run, "tasks": [_view(row)],
                    "message": "They already replied on %s, so no %s follow-ups were planned. What's left is "
                               "to answer them." % (weekday_words(ts.astimezone(_zone(data_dir) or timezone.utc)
                                                                    .date()), sequences.KIND_WORDS[k])}
        if running and not restart:
            return {"result": "already_running", "person_id": pid, "written": 0,
                    "tasks": [_view(r) for r in running],
                    "message": "A %s sequence for them is already running, so it wasn't started over. Asking "
                               "again doesn't restart it; a new real event does (use --restart with that "
                               "event's date)." % sequences.KIND_WORDS[k]}
        if running and restart:
            older = max((_day((r.get("source_event_id") or "").rsplit(":", 1)[-1]) or date.min) for r in running)
            if day0 <= older:
                raise FollowUpError("A restart needs a new event after the one the running sequence started "
                                    "from (%s)." % older.isoformat())
            for r in running:
                written += _write(data_dir, _changed(r, status="cancelled",
                                                     reason="a new %s started on %s" % (sequences.KIND_WORDS[k],
                                                                                        day0.isoformat())),
                                  dry_run)
    days = sequences.sequence_dates(k, day0, offsets=offsets)
    created = min((r.get("created_at") or "") for r in same) if same else _utc_iso(now)
    zone_name = records.agent_zone_name(data_dir)
    rows = []
    for i, d in enumerate(days, start=1):
        rows.append({"task_id": task_id_for(event_id, "step%d" % i), "created_at": created,
                     "source_event_id": event_id, "source_skill": source_skill,
                     "source_ref": "sequence:%s:%d/%d" % (k, i, len(days)), "person_id": pid,
                     "household_id": _household_of(p), "case_id": "", "owner_actor": "agent",
                     "text": "%s: %s" % (sequences.step_label(k, i, len(days)), p.name or pid),
                     "due_at": d.isoformat(), "time_zone": zone_name, "status": "open", "reason": "",
                     "completed_at": "", "completion_ref": "", "channel": _norm_channel(channel),
                     "purpose": purpose})
    if same:
        have = {r.get("task_id") for r in same}
        missing = [r for r in rows if r["task_id"] not in have]
        for r in missing:
            written += _write(data_dir, r, dry_run)
        if missing:
            return {"result": "completed_plan", "person_id": pid, "written": written, "dry_run": dry_run,
                    "tasks": [_view(r) for r in current_tasks(data_dir).values()
                              if (r.get("source_event_id") or "") == event_id] if not dry_run
                    else [_view(r) for r in rows],
                    "message": "Part of this plan was missing (a save that didn't finish), so the missing "
                               "steps were added."}
        return {"result": "already_planned", "person_id": pid, "written": 0, "tasks": [_view(r) for r in same],
                "message": "This %s sequence is already planned from %s, so nothing new was added."
                           % (sequences.KIND_WORDS[k], weekday_words(day0))}
    # Steps whose day already passed: a sales touch logged since the event completes them in order; any
    # other passed step is marked missed, except the latest one, which stays open as the step that's due.
    past = [r for r in rows if _day(r["due_at"]) < t]
    used = _used_keys(data_dir)
    # A sequence whose first step is the same day (new lead, no-show) counts touches from that day; one whose
    # first step comes later (a quote) counts only touches after the event's own day, so the quote itself
    # never counts as its own follow-up.
    first_counted = day0 if offsets[0] == 0 else day0 + timedelta(days=1)
    touches = [(ts, row) for ts, row in _touches(data_dir, p, since=_local_start(first_counted, data_dir)
                                                 - timedelta(seconds=1))
               if (row.get("direction") or "out").strip().lower() != "in" and _counts_for_sequence(row)
               and touch_key(row, pid) not in used]
    for r in past:
        if touches:
            ts, trow = touches.pop(0)
            r.update(status="completed", completed_at=_utc_iso(ts), completion_ref=touch_ref(trow))
    still_past = [r for r in past if r["status"] == "open"]
    due_today = [r for r in rows if _day(r["due_at"]) == t]
    for r in still_past[:-1] if not due_today else still_past:
        r.update(status="cancelled", reason="missed: its day passed before this was planned")
    for r in rows:
        written += _write(data_dir, r, dry_run)
    result = {"result": "planned", "person_id": pid, "name": p.name, "kind": k, "timing": source,
              "offsets": offsets, "notes": notes, "written": written, "dry_run": dry_run,
              "tasks": [_view(r) for r in rows]}
    if not dry_run:
        # A reply already in the log (later the same day, say) is applied now, the way sync would.
        rep = sync(data_dir, person_id=pid, now=now)
        if rep["cancelled"] or rep["added"]:
            result["replied"] = {"cancelled": rep["cancelled"], "added": rep["added"]}
            result["tasks"] = [_view(r) for r in current_tasks(data_dir).values()
                               if (r.get("source_event_id") or "") in (event_id,) or
                               r.get("task_id") in {a["task_id"] for a in rep["added"]}]
    return result


# ---------------------------------------------------------------- one task


_STOPWORDS = {"a", "an", "the", "to", "for", "of", "and", "or", "about", "on", "by", "with", "her", "his", "him",
              "them", "their", "back", "up", "in", "at", "is", "be", "it", "this", "that", "me", "my", "send",
              "call", "text", "email"}


def _words(text: str, p: identity.Person) -> set:
    """The words that say what a task is about, without names and small words, for spotting a repeat."""
    names = {w.lower() for w in (p.name or "").split()}
    names.add(first_name(p).lower())
    return {w for w in re.findall(r"[a-z0-9]+", str(text or "").lower())
            if len(w) > 2 and w not in _STOPWORDS and w not in names}


def add_task(data_dir, text: str, person_id=None, phone=None, email=None, name=None, due=None,
             source_event_id: str = "", source_skill: str = "follow-up", source_ref: str = "",
             owner: str = "", case_id: str = "", channel: str = "", purpose: str = "",
             blocked_reason: str = "", also: bool = False, now: Optional[datetime] = None,
             dry_run: bool = False) -> Dict[str, object]:
    """One task from a handoff (meetings, case-tracker, the agent). Same source event and text, same task."""
    text = " ".join(str(text or "").split())[:_TEXT_MAX]
    if not text:
        raise FollowUpError("A task needs a few words saying what to do.")
    if not source_event_id:
        raise FollowUpError("A task needs the event it came from (--source-event, for example "
                            "\"meeting:2026-11-16-johnson\"), so running the same note again doesn't add it twice.")
    check_private(text, "task text")
    check_private(blocked_reason, "blocked reason")
    check_identifier(source_event_id, "source event")
    check_identifier(source_ref, "source reference")
    check_identifier(case_id, "case id")
    p = find_person(data_dir, person_id, phone, email, name)
    due_day = None
    if due:
        due_day = sequences._as_date(due)
    status = "blocked" if (blocked_reason or due_day is None) else "open"
    reason = blocked_reason or ("no due date yet" if due_day is None else "")
    tid = task_id_for(source_event_id, text.lower())
    current = current_tasks(data_dir)
    existing = current.get(tid)
    if existing is not None:
        return {"result": "already_on_file", "written": 0, "task": _view(existing),
                "message": "That task is already on file from the same event, so it wasn't added again."}
    if not also:
        mine = _words(text, p)
        for r in current.values():
            if (r.get("person_id") or "") != p.person_id or (r.get("status") or "") not in LIVE:
                continue
            theirs = _words(r.get("text") or "", p)
            if not (mine and theirs and len(mine & theirs) / float(min(len(mine), len(theirs))) >= 0.6):
                continue
            if (r.get("source_event_id") or "") == source_event_id:
                # The same note or event, run again and worded a little differently: the same task.
                return {"result": "already_on_file", "written": 0, "task": _view(r),
                        "message": "That task is already on file from the same event (\"%s\"), so it wasn't "
                                   "added again." % (r.get("text") or "")}
            # A different event with a similar task: maybe the same, maybe a real second one. Ask the agent.
            return {"result": "possible_duplicate", "written": 0, "task": _view(r),
                    "message": "A similar task is already open for them from another event (\"%s\"). Ask the "
                               "agent whether it's the same task or a separate one; add a separate one with "
                               "--also." % (r.get("text") or "")}
    row = {"task_id": tid, "created_at": _utc_iso(now), "source_event_id": source_event_id,
           "source_skill": source_skill, "source_ref": source_ref, "person_id": p.person_id,
           "household_id": _household_of(p), "case_id": case_id, "owner_actor": owner or "",
           "text": text, "due_at": due_day.isoformat() if due_day else "",
           "time_zone": records.agent_zone_name(data_dir), "status": status, "reason": reason,
           "completed_at": "", "completion_ref": "", "channel": _norm_channel(channel), "purpose": purpose}
    written = _write(data_dir, row, dry_run)
    return {"result": "added", "written": int(written), "dry_run": dry_run, "task": _view(row)}


def complete_task(data_dir, task_id: str, ref: str, now: Optional[datetime] = None,
                  dry_run: bool = False) -> Dict[str, object]:
    """Mark a task done with the proof of what happened. A follow-up step needs a logged touch (sync)."""
    row = current_tasks(data_dir).get(str(task_id or "").strip())
    if row is None:
        raise FollowUpError("I can't find task %s." % task_id)
    if (row.get("status") or "") in CLOSED:
        return {"result": "already_closed", "written": 0, "task": _view(row)}
    ref = " ".join(str(ref or "").split())
    if not ref:
        raise FollowUpError("A task is done only with proof of what happened (--ref, for example \"agent "
                            "said 2026-11-17: dropped off the forms\"). A draft or a plan isn't proof.")
    if _is_step(row) or (row.get("source_event_id") or "").startswith("reply:"):
        raise FollowUpError("A follow-up step closes only from the touch log: log the touch with ios_touch.py "
                            "(or let the send log it), then run sync. `done` is for other tasks.")
    check_private(ref, "proof of what happened")
    new = _changed(row, status="completed", completed_at=_utc_iso(now), completion_ref=ref[:_TEXT_MAX], reason="")
    return {"result": "completed", "written": int(_write(data_dir, new, dry_run)), "task": _view(new)}


# ---------------------------------------------------------------- outcomes


def _live_for(data_dir, pid: str, task_id: str = "") -> List[Dict[str, str]]:
    rows = [r for r in current_tasks(data_dir).values()
            if (r.get("person_id") or "") == pid and (r.get("status") or "") in LIVE]
    if task_id:
        rows = [r for r in rows if r.get("task_id") == task_id]
        if not rows:
            raise FollowUpError("Task %s isn't open for them." % task_id)
    return sorted(rows, key=lambda r: (_day(r.get("due_at")) or date.max, r.get("task_id")))


def _set_lead(data_dir, p: identity.Person, status: str, clear_next: bool, dry_run: bool) -> List[str]:
    """Set a lead's status (and blank its planned next step) for a real outcome. Never over a stop."""
    lead_ids = [r.get("id") for r in (getattr(p, "records", None) or []) if r.get("source") == "lead"]
    if not lead_ids:
        return []
    changed: List[str] = []
    for lid in lead_ids:
        rel = records.lead_file_of(data_dir, lid)
        path = Path(data_dir) / rel

        def change(row, lid=lid):
            if (row.get("lead_id") or "").strip() != lid:
                return False
            if (row.get("status") or "").strip().lower() in LEAD_STOP_STATUSES:
                return False
            did = False
            if (row.get("status") or "") != status:
                row["status"] = status
                did = True
            if clear_next and not (row.get("next_step") or "").startswith("stopped:"):
                if (row.get("next_step") or "") != "none" or row.get("next_step_date"):
                    row["next_step"] = "none"
                    row["next_step_date"] = ""
                    did = True
            return did

        if dry_run:
            changed.append(lid)
        elif path.is_file() and records._rewrite_csv(path, change):
            changed.append(lid)
    return changed


def record_outcome(data_dir, kind: str, person_id=None, phone=None, email=None, name=None, until=None,
                   reason: str = "", task_id: str = "", today=None, now: Optional[datetime] = None,
                   dry_run: bool = False, all_tasks: bool = False) -> Dict[str, object]:
    """What really happened, and what it does to their open tasks.

    snooze --until D        the next step moves to D (later steps keep their spacing); not overdue before D.
                            With more than one open follow-up for them (different events), it asks which
                            (which_task) unless --task-id or --all says.
    waiting --until D       waiting on the client (reason says for what); comes back on D
    not_interested          every open task cancelled; a lead's status becomes not_interested
    bad_number              phone tasks cancelled; an unlabeled task moves to email only when email is
                            agreed, else it's cancelled; a lead's status becomes bad_number
    agent_declined          the agent chose not to follow up (reason): their open tasks (or one) cancelled
    stopped                 a stop already on file (ios_optout.py records it first): what it covers cancelled
    """
    k = str(kind or "").strip().lower().replace("-", "_").replace(" ", "_")
    if k not in DISPOSITIONS:
        raise FollowUpError("The outcome has to be one of: %s." % ", ".join(DISPOSITIONS))
    p = find_person(data_dir, person_id, phone, email, name)
    pid = p.person_id
    check_private(reason, "reason")
    reason = " ".join(str(reason or "").split())[:_TEXT_MAX]
    t = today_for(data_dir, today, now)
    live = _live_for(data_dir, pid, task_id)
    out_rows: List[Dict[str, str]] = []
    lead_changed: List[str] = []
    message = ""
    if k in ("snooze", "waiting"):
        if not until:
            raise FollowUpError("Say until when (--until, a date like 2026-11-20).")
        new_day = sequences._as_date(until)
        if new_day <= t:
            raise FollowUpError("The date to come back on has to be after today.")
        if k == "waiting" and not reason:
            raise FollowUpError("Say what you're waiting on them for, in a few plain words (--reason).")
        if not live:
            raise FollowUpError("They have no open follow-up to move. Plan one first.")
        groups: Dict[str, List[Dict[str, str]]] = {}
        for r in live:
            groups.setdefault(r.get("source_event_id") or r.get("task_id") or "", []).append(r)
        if len(groups) > 1 and not task_id and not all_tasks:
            return {"result": "which_task", "person_id": pid, "name": p.name, "written": 0, "dry_run": dry_run,
                    "tasks": [_view(g[0]) for g in groups.values()],
                    "message": "They have more than one open follow-up. Ask the agent which one to move (or all "
                               "of them), then run this again with --task-id or --all."}
        status = "snoozed" if k == "snooze" else "waiting"
        why = reason or ("snoozed until %s" % new_day.isoformat())
        if k == "waiting":
            why = "waiting on them: %s" % reason
        moved = []
        for group in groups.values():
            group = sorted(group, key=lambda r: (_day(r.get("due_at")) or t, r.get("task_id")))
            first = group[0]
            first_day = _day(first.get("due_at")) or t
            shift = max((new_day - first_day).days, 0)
            out_rows.append(_changed(first, status=status, due_at=new_day.isoformat(), reason=why))
            moved.append(first.get("text") or "Their follow-up")
            for r in group[1:]:
                d = _day(r.get("due_at"))
                if d is not None and _is_step(r):
                    out_rows.append(_changed(r, due_at=(d + timedelta(days=shift)).isoformat()))
        message = "%s %s back on %s." % ("; ".join(moved), "comes" if len(moved) == 1 else "come",
                                        weekday_words(new_day))
    elif k == "not_interested":
        for r in live:
            out_rows.append(_changed(r, status="cancelled", reason="not interested%s" %
                                     (": " + reason if reason else "")))
        lead_changed = _set_lead(data_dir, p, "not_interested", True, dry_run)
        message = "They said they're not interested, so their follow-ups are closed."
    elif k == "bad_number":
        email_ok = records.consent_for(data_dir, p, "email").get("status") == "yes"
        for r in live:
            ch = _norm_channel(r.get("channel"))
            if ch in PHONE_CHANNELS:
                out_rows.append(_changed(r, status="cancelled", reason="bad number"))
            elif not ch:
                if email_ok:
                    out_rows.append(_changed(r, channel="email", reason="bad number: email only"))
                else:
                    out_rows.append(_changed(r, status="cancelled",
                                             reason="bad number, and no other way to reach them on file"))
        lead_changed = _set_lead(data_dir, p, "bad_number", not email_ok, dry_run)
        message = ("The number is bad. %s" % ("Email is the only way left, since they agreed to it."
                                              if email_ok else "There's no other way on file to reach them."))
    elif k == "agent_declined":
        if not reason:
            raise FollowUpError("Say why you're not following up, in a few plain words (--reason).")
        for r in live:
            out_rows.append(_changed(r, status="cancelled", reason="you chose not to: %s" % reason))
        message = "Closed as you asked."
    elif k == "stopped":
        any_stop = False
        for r in live:
            st = stop_state(data_dir, pid, r.get("channel") or "", r.get("purpose") or "")
            if st["stopped"]:
                any_stop = True
                out_rows.append(_changed(r, status="cancelled", reason="stopped: their stop on file covers it"))
        if not any_stop:
            covered = any(records.opt_out_status(data_dir, c, person_id=pid).get("marketing")
                          for c in records.CHANNELS)
            if not covered:
                raise FollowUpError("There's no stop on file for them. Record the stop first (compliance-guard, "
                                    "\"Recording an opt-out\", with ios_optout.py), then run this again.")
        message = "STOP_PLACEHOLDER"
    written = 0
    for r in out_rows:
        written += _write(data_dir, r, dry_run)
    drafts_closed: List[str] = []
    if k in ("not_interested", "agent_declined", "bad_number", "stopped"):
        from . import drafts as _drafts
        drafts_closed = _drafts.close_for_outcome(data_dir, pid, k, reason=reason, now=now, dry_run=dry_run)
    if k == "stopped":
        from . import drafts as _drafts
        message = ("Their stop is on file, so what it covers is closed." if (out_rows or drafts_closed) else
                   "Their stop is on file. Nothing open for them was covered by it.")
        if _drafts.unclear_sends(data_dir, pid):
            message += (" A message to them may already have gone out before the stop (its send was unclear); "
                        "check your texting or email tool, and send nothing more.")
    return {"result": k, "person_id": pid, "name": p.name, "written": written, "dry_run": dry_run,
            "lead_status_changed": lead_changed, "tasks": [_view(r) for r in out_rows],
            "drafts_cancelled": drafts_closed, "message": message}


# ---------------------------------------------------------------- the touch log


def _event_start(data_dir, row: Dict[str, str]) -> Optional[datetime]:
    """The start of the day of the event a task came from, when its source event carries a date."""
    tail = (row.get("source_event_id") or "").rsplit(":", 1)[-1]
    d = _day(tail)
    if d is None:
        return None
    if _is_step(row, "new_lead"):
        d = d + timedelta(days=1)  # the inquiry day's own contact is the inquiry, not a reply
    return _local_start(d, data_dir)


def sync(data_dir, person_id=None, phone=None, email=None, name=None, now: Optional[datetime] = None,
         dry_run: bool = False) -> Dict[str, object]:
    """Bring tasks up to date with logs/touch-log.csv.

    An outgoing sales touch completes the person's earliest open follow-up step, or an "answer their reply"
    task (one touch, one task). Other tasks (a form to mail, a callback from a meeting) close only with
    `done` and their own proof. An incoming touch is a real reply: the sequence prompts still waiting are
    cancelled and one task to answer them is added, even when the reply came in before the plan was made.
    Each touch counts once per person, however often this runs.
    """
    current = current_tasks(data_dir)
    if person_id or phone or email or name:
        people = [find_person(data_dir, person_id, phone, email, name)]
    else:
        pids = []
        for r in current.values():
            pid = (r.get("person_id") or "").strip()
            if pid and (r.get("status") or "") in LIVE and pid not in pids:
                pids.append(pid)
        people = [find_person(data_dir, person_id=pid) for pid in pids]
    used = _used_keys(data_dir)
    report = {"completed": [], "cancelled": [], "added": [], "written": 0, "dry_run": dry_run}
    for p in people:
        pid = p.person_id
        mine = [r for r in current_tasks(data_dir).values() if (r.get("person_id") or "") == pid]
        if not mine:
            continue
        created = [records.to_instant(r.get("created_at") or "", None) for r in mine]
        created = [c for c in created if c is not None]
        out_since = min(created) if created else None
        starts = [_event_start(data_dir, r) for r in mine if _is_step(r)]
        starts = [x for x in starts if x is not None]
        in_since = min(starts + ([out_since] if out_since else [])) if (starts or out_since) else None
        window = min([x for x in (in_since, out_since) if x is not None], default=None)
        all_touches = _touches(data_dir, p, since=(window - timedelta(seconds=1)) if window else None)
        # On a quote's own day, a contact from them counts as a reply only after the agent's own touch that day
        # (the quote going out); a call that morning, before it, is part of the event.
        event_days = {}
        for r in mine:
            if _is_step(r, "quote"):  # a quote day's event is the agent's own touch; a missed meeting isn't
                d = _day((r.get("source_event_id") or "").rsplit(":", 1)[-1])
                if d is not None:
                    event_days[d] = _local_start(d, data_dir)
        first_out_on: Dict[date, datetime] = {}
        for ts, trow in all_touches:
            if (trow.get("direction") or "out").strip().lower() == "in":
                continue
            d = ts.astimezone(_zone(data_dir) or timezone.utc).date()
            if d in event_days and d not in first_out_on:
                first_out_on[d] = ts
        for ts, trow in all_touches:
            key = touch_key(trow, pid)
            if key in used:
                continue
            direction = (trow.get("direction") or "out").strip().lower() or "out"
            live = _live_for(data_dir, pid)
            if direction == "in":
                if in_since is not None and ts < in_since:
                    continue
                d_in = ts.astimezone(_zone(data_dir) or timezone.utc).date()
                if d_in in event_days and (d_in not in first_out_on or ts < first_out_on[d_in]):
                    continue
                for r in live:
                    if _is_step(r):
                        new = _changed(r, status="cancelled",
                                       reason="they replied on %s" % weekday_words(
                                           ts.astimezone(_zone(data_dir) or timezone.utc).date()))
                        if _write(data_dir, new, dry_run):
                            report["written"] += 1
                            report["cancelled"].append(_view(new))
                row = _answer_row(data_dir, p, trow, ts, now)
                if _write(data_dir, row, dry_run):
                    report["written"] += 1
                    report["added"].append(_view(row))
                used.add(key)
                continue
            if out_since is not None and ts <= out_since:
                continue
            if not _counts_for_sequence(trow):
                continue
            target = None
            for r in live:
                if (r.get("status") or "") == "blocked":
                    continue
                is_answer = (r.get("source_event_id") or "").startswith("reply:")
                if not (_is_step(r) or is_answer):
                    continue
                ch = _norm_channel(r.get("channel"))
                if ch and ch != _norm_channel(trow.get("channel")) and not _is_step(r):
                    continue
                target = r
                break
            if target is None:
                continue
            new = _changed(target, status="completed", completed_at=_utc_iso(ts), completion_ref=touch_ref(trow),
                           reason="")
            if _write(data_dir, new, dry_run):
                report["written"] += 1
                report["completed"].append(_view(new))
            used.add(key)
    return report


# ---------------------------------------------------------------- the queue


def _view(row: Dict[str, str]) -> Dict[str, object]:
    d = _day(row.get("due_at"))
    return {"task_id": row.get("task_id") or "", "person_id": row.get("person_id") or "",
            "text": row.get("text") or "", "due": d.isoformat() if d else "", "due_words": weekday_words(d),
            "status": row.get("status") or "", "reason": row.get("reason") or "",
            "channel": row.get("channel") or "", "purpose": row.get("purpose") or "",
            "source": row.get("source_skill") or "", "source_event_id": row.get("source_event_id") or "",
            "source_ref": row.get("source_ref") or "", "completion_ref": row.get("completion_ref") or "",
            "owner": row.get("owner_actor") or ""}


def _lead_next_steps(data_dir, task_people: set) -> List[Dict[str, object]]:
    out = []
    for f in records.lead_files(data_dir):
        if not f.is_file():
            continue
        for row in records.read_csv(f):
            step = (row.get("next_step") or "").strip()
            status = (row.get("status") or "").strip().lower()
            if not step or step.lower() == "none" or step.startswith("stopped:"):
                continue
            if status in ("opted_out", "not_interested", "bad_number", "issued"):
                continue
            lid = (row.get("lead_id") or "").strip()
            d = _day(row.get("next_step_date"))
            out.append({"task_id": "", "person_id": lid,
                        "text": "%s (planned on the lead record): %s %s" % (step, row.get("first_name") or "",
                                                                            row.get("last_name") or ""),
                        "due": d.isoformat() if d else "", "due_words": weekday_words(d), "status": "open",
                        "reason": "" if d else "no date on the lead record",
                        "channel": _norm_channel(step) if _norm_channel(step) in records.CHANNELS else "",
                        "purpose": "", "source": "lead record", "source_event_id": "",
                        "completion_ref": "", "from_record": True})
    return out


def queue(data_dir, today=None, horizon_days: int = 7, now: Optional[datetime] = None,
          include_lead_records: bool = True) -> Dict[str, object]:
    """The thin action view: what's overdue, due today, coming up, waiting, snoozed and blocked."""
    t = today_for(data_dir, today, now)
    buckets: Dict[str, List[Dict[str, object]]] = {k: [] for k in
                                                    ("overdue", "due_today", "upcoming", "waiting", "snoozed",
                                                     "blocked", "stopped")}
    later = 0
    names: Dict[str, str] = {}
    items = [_view(r) for r in current_tasks(data_dir).values() if (r.get("status") or "") in LIVE]
    people = {i["person_id"] for i in items}
    if include_lead_records:
        # A lead's own next step is shown only when the tasks hold nothing live for them, so the same plan
        # isn't listed twice.
        items += [i for i in _lead_next_steps(data_dir, people) if i["person_id"] not in people]
    # One prompt per sequence: when several steps of the same sequence are due or overdue, only the latest
    # counts as the step to do now; the earlier ones are folded in as missed.
    latest_due: Dict[str, str] = {}
    missed_days: Dict[str, List[str]] = {}
    for item in items:
        if str(item.get("source_ref") or "").startswith("sequence:") and item["due"] and item["due"] <= t.isoformat() \
                and item["status"] == "open":
            ev = item["source_event_id"]
            latest_due[ev] = max(latest_due.get(ev, ""), item["due"])
    folded: Dict[str, int] = {}
    kept = []
    for item in items:
        ev = item.get("source_event_id") or ""
        if (str(item.get("source_ref") or "").startswith("sequence:") and item["status"] == "open" and ev in latest_due
                and item["due"] and item["due"] < latest_due[ev]):
            folded[ev] = folded.get(ev, 0) + 1
            missed_days.setdefault(ev, []).append(item["due"])
            continue
        kept.append(item)
    for item in kept:
        if folded.get(item.get("source_event_id") or "") and item["due"] == latest_due.get(item["source_event_id"]):
            item["missed_before"] = folded[item["source_event_id"]]
            days = sorted(missed_days.get(item["source_event_id"], []))
            item["missed_dates"] = days
            item["missed_words"] = [weekday_words(_day(x)) for x in days]
    items = kept
    for item in items:
        pid = item["person_id"]
        if pid and pid not in names:
            try:
                names[pid] = identity.resolve(data_dir, person_id=pid).name or pid
            except records.UnreadableFileError:
                raise
        item["name"] = names.get(pid, pid)
        st = stop_state(data_dir, pid, item["channel"] if item["channel"] in records.CHANNELS else "",
                        item["purpose"])
        if st["stopped"]:
            item["why"] = st["why"]
            buckets["stopped"].append(item)
            continue
        d = _day(item["due"])
        status = item["status"]
        if not item.get("from_record") and not str(item.get("owner") or "").strip():
            item["reason"] = item["reason"] or "no owner yet"
            buckets["blocked"].append(item)
            continue
        if status == "blocked" or d is None:
            item["reason"] = item["reason"] or "no due date yet"
            buckets["blocked"].append(item)
        elif d < t:
            item["late_days"] = (t - d).days
            buckets["overdue"].append(item)
        elif d == t:
            buckets["due_today"].append(item)
        elif status == "waiting":
            buckets["waiting"].append(item)
        elif status == "snoozed":
            buckets["snoozed"].append(item)
        elif d <= t + timedelta(days=horizon_days):
            buckets["upcoming"].append(item)
        else:
            later += 1
    for k in buckets:
        buckets[k].sort(key=lambda i: (i.get("due") or "9999", i.get("name") or ""))
    from . import drafts as _drafts
    draft_summary = _drafts.summary(data_dir, now=now, today=t)
    return {"today": t.isoformat(), "today_words": weekday_words(t), **buckets, "later_count": later,
            "drafts": draft_summary,
            "note": "Planned follow-ups are reminders for you. Nothing here is booked or sent."}


# ---------------------------------------------------------------- dates said in words


_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_SHORT = {w[:3]: i for i, w in enumerate(_WEEKDAYS)}
_SHORT.update({"tues": 1, "thur": 3, "thurs": 3, "weds": 2})


def resolve_when(words: str, today: date, past: bool = False) -> Dict[str, object]:
    """A day said in words ("thursday", "tomorrow", "in 3 days", "11/20"), in the agent's calendar.

    ambiguous is True when it could mean more than one day ("next thursday", "next week", a weekday that is
    today): then ask the agent which one, with the options given.

    past=True reads the words as a day that already happened (when the quote went out, the meeting someone
    missed): "tuesday" is the most recent Tuesday, "11/13" is this year's, "yesterday" works, and a weekday
    that is today is unclear (today, or a week ago).
    """
    w = " ".join(str(words or "").lower().replace(",", " ").split())
    out = {"said": words, "date": None, "date_words": "", "ambiguous": False, "options": [], "why": ""}

    def done(d: date, ambiguous=False, options=None, why=""):
        out.update(date=d.isoformat() if d else None, date_words=weekday_words(d) if d else "",
                   ambiguous=ambiguous, options=[{"date": o.isoformat(), "words": weekday_words(o)}
                                                 for o in (options or [])], why=why)
        return out

    if not w:
        return done(None, True, [], "No day was said.")
    m = re.match(r"^(\d{4}-\d{2}-\d{2})$", w)
    if m:
        return done(sequences._as_date(m.group(1)))
    if w == "today":
        return done(today)
    if past:
        if w == "yesterday":
            return done(today - timedelta(days=1))
        m = re.match(r"^(\d{1,3}) days? ago$", w)
        if m:
            return done(today - timedelta(days=int(m.group(1))))
        m = re.match(r"^(\d{1,2}) weeks? ago$", w)
        if m:
            return done(today - timedelta(days=7 * int(m.group(1))))
        if w in ("last week", "earlier this week", "the other day", "a while ago", "recently"):
            return done(None, True, [], "\"%s\" isn't one day. Ask which day." % words)
        m = re.match(r"^(\d{1,2})/(\d{1,2})$", w)
        if m:
            try:
                d = date(today.year, int(m.group(1)), int(m.group(2)))
            except ValueError:
                return done(None, True, [], "That isn't a real date.")
            if d > today:
                return done(None, True, [date(today.year - 1, d.month, d.day)],
                            "%s hasn't happened yet this year. Ask whether they mean last year's." % weekday_words(d))
            return done(d)
        m = re.match(r"^(last |this past |on |this )?([a-z]+)$", w)
        if m:
            word = m.group(2)
            idx = _WEEKDAYS.index(word) if word in _WEEKDAYS else _SHORT.get(word)
            if idx is not None:
                back = (today.weekday() - idx) % 7
                if back == 0:
                    return done(None, True, [today, today - timedelta(days=7)],
                                "Today is %s, so \"%s\" could mean today or a week ago. Ask which one." %
                                (_WEEKDAYS[idx].capitalize(), words))
                return done(today - timedelta(days=back))
        return done(None, True, [], "I can't tell which day \"%s\" means. Ask for the date." % words)
    if w in ("tomorrow", "tmrw"):
        return done(today + timedelta(days=1))
    m = re.match(r"^(?:in )?(\d{1,3}) days?$", w)
    if m:
        return done(today + timedelta(days=int(m.group(1))))
    m = re.match(r"^(?:in )?(\d{1,2}) weeks?$", w)
    if m:
        return done(today + timedelta(days=7 * int(m.group(1))))
    if w in ("next week", "later this week", "end of the week", "this weekend", "next month", "soon"):
        return done(None, True, [], "\"%s\" isn't one day. Ask which day." % words)
    m = re.match(r"^(\d{1,2})/(\d{1,2})$", w)
    if m:
        mo, dy = int(m.group(1)), int(m.group(2))
        try:
            d = date(today.year, mo, dy)
        except ValueError:
            return done(None, True, [], "That isn't a real date.")
        if d < today:
            return done(None, True, [date(today.year + 1, mo, dy)],
                        "%s already passed this year. Ask whether they mean next year's, or a day that's past "
                        "(use --past)." % weekday_words(d))
        return done(d)
    m = re.match(r"^(this |next |on )?([a-z]+)$", w)
    if m:
        word = m.group(2)
        idx = _WEEKDAYS.index(word) if word in _WEEKDAYS else _SHORT.get(word)
        if idx is not None:
            ahead = (idx - today.weekday()) % 7
            soonest = today + timedelta(days=ahead if ahead else 7)
            following = soonest + timedelta(days=7)
            prefix = (m.group(1) or "").strip()
            if prefix == "next":
                return done(None, True, [soonest, following],
                            "\"Next %s\" could mean %s or %s. Ask which one." %
                            (word, weekday_words(soonest), weekday_words(following)))
            if ahead == 0:
                return done(None, True, [today, today + timedelta(days=7)],
                            "Today is %s, so \"%s\" could mean today or a week from today. Ask which one." %
                            (_WEEKDAYS[idx].capitalize(), word))
            return done(soonest)
    return done(None, True, [], "I can't tell which day \"%s\" means. Ask for the date." % words)
