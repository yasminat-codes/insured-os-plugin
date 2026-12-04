"""After-call capture (meetings skill; requirement OP03, with OP01 tasks and OP02 CRM copies): turn what the
agent says about a call or meeting into one change plan, show it, then save it once.

The input is a disposition: what happened, in the agent's own words, plus what was promised, what's still
missing, the day said for each next step and a proposed stage. Claude writes it from the voice note or the
transcript and never adds anything that wasn't said. JSON keys:

  person_id | phone | email | name   who the meeting was with (one person; the household comes with them)
  met_on      the day it happened, as the agent or the transcript says it: "today", "yesterday", "monday" or
              2026-11-16. Needed: a note pasted the next day is still yesterday's meeting.
  call_time   for a call, roughly when it was ("09:40"), so the touch log is matched to the right call
  kind        call (default), video or in_person
  label       only for a second meeting with the same person on the same day ("afternoon")
  said        ["short plain lines of what happened"]  (no health details: those go in "health")
  health      "what they said about their health"  or [{"person_id", "text"}]  (private record only)
  promised    [{"text", "when", "owner", "channel", "purpose", "person_id", "separate", "same"}]
  missing     ["facts still to find out"]
  stage       a lead's proposed stage (contacted, appointment_set, no_show, presented, app_submitted)
  booking_ref for appointment_set only: the receipt of a booking on file (ios_followup.py ops-record --action book
              ... --phase crm_confirmed --receipt <event id>), or exactly "agent said YYYY-MM-DD: booked"
  draft       {"channel": "sms", "purpose": "follow_up"} when a follow-up draft is wanted
  source      where the words came from ("voice note", "Fathom transcript", "agent typed")

What it does with it:
- The meeting gets one stable id, meeting:<day>-<person id> (plus the label), so the same voice note or
  transcript run again finds everything already on file and adds nothing: no second note, no second task.
- New stop language in what was said ("he asked me not to call him again") comes first: nothing is planned
  or saved until the stop is on file (ios_optout.py, through compliance-guard). A stop already on file keeps
  every task and draft it covers out of the plan.
- The note goes in the person's own record: a dated line under "# Household notes" for a client (with
  households.add_note), the notes cell of their lead row for a lead. It carries the meeting id.
- Health details go only to the private health_notes field of a household member. A lead's row has no
  private place for them, so they aren't saved (the plan says so); they never go in a note, task, draft, log
  or CRM copy.
- Each promised step becomes a task in tasks.csv through followups.add_task (source event = the meeting id,
  source skill meetings), with its day resolved from the words in the agent's time zone. A day that's unclear
  ("next Thursday", a weekday that is today) is a question before anything is saved; no day at all is a
  visible blocked task ("no date yet"), never a guess.
- A lead's stage moves forward only (a no-show who rebooks may go back to appointment_set), never off a closed
  status (opted out, not interested, bad number, issued), and never to appointment_set without a real booking
  reference, which is kept with the note and the stage move: a planned meeting isn't a booked one.
- The agent sees the plan and okays it once before anything is saved: save needs the plan's plan_ref, which
  changes whenever the disposition does, so what's saved is what was shown (owner decision, 2026-11-22).
- With a CRM set up, each saved change gets a local_saved line in logs/operations.jsonl (operations.record),
  so a copy that fails is still there to finish later. Nothing here sends, books or schedules anything,
  and a draft is never written here (follow-up's draft-save does that, after humanizer and the check).

Standard library only.
"""

import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

from . import followups, households, identity, operations, records, paths

KINDS = {"call": "call", "phone": "call", "phone call": "call", "video": "video", "zoom": "video",
         "teams": "video", "google meet": "video", "in_person": "in_person", "in person": "in_person",
         "in-person": "in_person", "meeting": "in_person", "visit": "in_person", "home visit": "in_person"}
KIND_WORDS = {"call": "Call", "video": "Video meeting", "in_person": "Meeting"}
LEAD_STAGES = ("contacted", "appointment_set", "no_show", "presented", "app_submitted")
LEAD_ORDER = {s: i for i, s in enumerate(("new", "contacted", "appointment_set", "no_show", "presented",
                                          "app_submitted", "issued"))}
LEAD_CLOSED = ("opted_out", "not_interested", "bad_number", "issued")
_NOTE_MAX = 700
_BOOKED_BY_AGENT = re.compile(r"^agent said (\d{4}-\d{2}-\d{2}): booked$")
_RECENT_DAYS = 14


def _kind(words) -> Optional[str]:
    """call, video or in_person from the agent's words ("Zoom call" is a video meeting)."""
    w = _s(words).lower().replace("-", " ").replace("_", " ")
    if not w:
        return "call"
    if w in KINDS:
        return KINDS[w]
    if w.replace(" ", "_") in KINDS:
        return KINDS[w.replace(" ", "_")]
    if re.search(r"\b(zoom|teams|meet|video|facetime|webex)\b", w):
        return "video"
    if re.search(r"\b(phone|call|called)\b", w):
        return "call"
    if re.search(r"\b(in person|visit|coffee|lunch|office|home|kitchen table|meeting)\b", w):
        return "in_person"
    return None


# Health words the shared scanner misses in plain meeting notes (handed to compliance-guard's owner too). A note
# line has no product names in it, so this can be wider than the draft check. Only ever makes the tool stricter.
_NOTE_HEALTH = re.compile(
    r"\b(remission|smok(?:e|es|ed|er|ers|ing)|tobacco|vap(?:e|es|ing|er)|nicotine|pregnan\w*|"
    r"expecting\s+(?:a\s+baby|in\s+\w+|twins)|(?:knee|hip|joint|valve|shoulder)\s+replacement|"
    r"weighs?\s+(?:about\s+|around\s+)?\d+|\d+\s*(?:pounds|lbs)|overweight|obes\w*|"
    r"cpap|sleep apnea|blood sugar|sugar is|sugar was|a1c|insulin|chemo\w*|(?:in|to|from|out\s+of)\s+rehab|"
    r"rehab\s+(?:center|stay|program)|(?:is|been|got|stayed|staying)\s+sober|sobriety|alcoholi\w*|"
    r"drinking\s+problem|depress\w*|anxiety|bipolar|heart attack|cancer|tumou?r|on\s+disability|is\s+disabled|"
    r"wheelchair|pacemaker|(?:heart|double|triple|quadruple)\s+bypass|bypass\s+surgery|had\s+(?:a\s+)?bypass|stent|psychiatr\w*|emergency room|addict\w*|arthritis|seizures?(?!\s+of))\b"
    r"|(?-i:\b(?:MS|DUI|COPD|HIV)\b|\bER\b(?!\s+visit\s+rider))", re.I)


class MeetingError(ValueError):
    """Something the tool won't do, in plain words."""


# ---------------------------------------------------------------- small helpers


def _s(value) -> str:
    return "" if value is None else " ".join(str(value).split())


def _list(value) -> List:
    if value is None or value == "":
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def _pid_slug(person_id: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", _s(person_id).lower()).strip("-")


def meeting_id(person_id: str, met_on: date, label: str = "") -> str:
    """meeting:2026-11-16-pa-002 (and -<label> for a second meeting that day). Stable across reruns."""
    pid = _pid_slug(person_id)
    tail = re.sub(r"[^a-z0-9-]+", "-", _s(label).lower()).strip("-")
    return "meeting:%s-%s%s" % (met_on.isoformat(), pid, ("-" + tail) if tail else "")


def _marker(mid: str) -> str:
    return "(%s)" % mid


def _today(data_dir, now: Optional[datetime]) -> date:
    return records.agent_today(data_dir, now)


def _met_on(words, today: date) -> date:
    text = _s(words)
    if not text:
        raise _Question("met_on", "Which day was the meeting? Say \"today\" when it was today.", [])
    r = followups.resolve_when(text, today, past=True)
    if r["ambiguous"] or not r["date"]:
        raise _Question("met_on", r["why"] or "Which day was the meeting?", r["options"])
    d = date.fromisoformat(r["date"])
    if d > today:
        raise MeetingError("The meeting day can't be in the future. Log it once it has happened.")
    return d


class _Question(Exception):
    def __init__(self, about, why, options):
        super().__init__(why)
        self.about, self.why, self.options = about, why, options


def _record_of(p: identity.Person) -> Dict[str, str]:
    """Where this person's own record is: a household member, a lead row, or only a CRM file."""
    rec = p.record or {}
    src = str(rec.get("source") or "")
    if src == "household" and rec.get("household_slug"):
        return {"kind": "household", "slug": str(rec["household_slug"])}
    hh = next((r for r in (p.records or []) if r.get("source") == "household"), None)
    if hh is not None:  # a lead who became a client: the household has the private place for health details
        return {"kind": "household", "slug": Path(str(hh.get("file") or "")).parent.name}
    lead = next((r for r in (p.records or []) if r.get("source") == "lead"), None)
    if src == "lead" or lead is not None:
        return {"kind": "lead", "id": str((lead or {}).get("id") or p.person_id)}
    hh = next((r for r in (p.records or []) if r.get("source") == "household"), None)
    if hh is not None:
        slug = Path(str(hh.get("file") or "")).parent.name
        return {"kind": "household", "slug": slug}
    return {"kind": "crm"}


def _first(p: identity.Person) -> str:
    return followups.first_name(p) or "them"


def _stop_channels(text: str) -> List[str]:
    """Every channel a stop names (records.stop_channels, the shared reader); none named means all."""
    found = records.stop_channels(text)
    return found or ["all"]


def _task_channels(text: str) -> List[str]:
    """The channels a task's words name ("Email Marcus the comparison"), for its stop check. Channel names only:
    "anything" or "contact" in a task never hides its channel."""
    return records.named_channels(text)


def _email_stopped(data_dir, person_id: str) -> bool:
    """A stop on email itself (an email or an all-channels stop, not reopened by a later email yes). Here it covers
    a service email too: a service note goes only on a channel the person didn't stop (decision D10 and the
    follow-up rule). A stop on calls or texts alone stops sales email, which the check handles, but never a
    service email to a client."""
    who = records.person_for(data_dir, None, person_id=person_id)
    events = records._timeline(data_dir, who)
    grants = [e for e in events if e.kind == "grant" and records.stop_channel_name(e.channel) == "email"]
    for e in events:
        if e.kind != "stop":
            continue
        about_email = records.stop_channel_name(e.channel) in ("email", "all") or (
            getattr(e, "text", "") and records.stop_reading(e.text)["certain"] and
            "email" in records.stop_reading(e.text)["channels"])
        if about_email and not any(records._after(g, e) for g in grants):
            return True
    return False


def _contact_stopped(data_dir, person_id: str, channels: List[str], purpose: str) -> bool:
    stopped = False
    for c in channels or [""]:
        stopped = stopped or bool(followups.stop_state(data_dir, person_id, c, purpose).get("stopped"))
        if c == "email" and _email_stopped(data_dir, person_id):
            stopped = True
    return stopped


def _household_people(data_dir, where: Dict[str, str]) -> List[Dict[str, str]]:
    if where.get("kind") != "household":
        return []
    try:
        hh = households.load_household(Path(data_dir) / "clients" / where["slug"])
    except (households.HouseholdError, records.UnreadableFileError, OSError):
        return []
    return [{"person_id": _s(b.get("person_id")), "first": _s(b.get("first_name")).lower(),
             "name": households._full_name(b)} for b in hh["people"] if _s(b.get("person_id"))]


def _last_stop_time(data_dir, ids: List[str]) -> str:
    f = Path(data_dir) / "logs" / "opt-outs.csv"
    if not f.is_file():
        return ""
    want = {str(i).strip() for i in ids if str(i or "").strip()}
    try:
        rows = records.read_csv(f)
    except records.UnreadableFileError:
        return ""
    stamps = sorted((r.get("timestamp") or "") for r in rows if (r.get("person_id") or "").strip() in want)
    return stamps[-1] if stamps else ""


def first_line(data_dir, person_id: str, name: str = "", as_of: str = "", would: bool = False,
               channels: Optional[List[str]] = None) -> str:
    """The reply's first line after a stop, built from what's on file (never from the note's words): what is
    stopped, as of when, and the stop rule (a call or text stop ends sales and marketing on every channel, D10).
    It never promises an exception the check doesn't give. `channels` (with `would`) is for a dry run, where
    nothing is on file yet."""
    full = " ".join(str(name or "").split()) or "They"
    first = full.split(" ")[0]
    words = {"call": "calls", "sms": "texts", "whatsapp": "WhatsApp"}
    if channels is not None:
        chans = list(channels)
        everything = "all" in chans or set(chans) >= {"call", "sms", "email", "whatsapp"}
        stopped = [c for c in ("call", "sms", "whatsapp") if c in chans]
        email_stop = "email" in chans
    else:
        stat = {c: records.opt_out_status(data_dir, c, person_id=person_id) for c in ("call", "sms", "whatsapp",
                                                                                      "email")}
        stopped = [c for c in ("call", "sms", "whatsapp") if stat[c].get("all_messages")]
        email_stop = _email_stopped(data_dir, person_id)
        everything = len(stopped) == 3 and (email_stop or bool(stat["email"].get("all_messages")))
    when = ""
    stamp = as_of
    if not stamp and channels is None:
        who = records.person_for(data_dir, None, person_id=person_id)
        stamp = _last_stop_time(data_dir, [person_id] + list(getattr(who, "ids", []) or []) +
                                list(getattr(who, "phones", []) or []) + list(getattr(who, "emails", []) or []))
    try:
        zone = records._zone(records.agent_zone_name(data_dir))
        t = records.to_instant(str(stamp or ""), zone)
        if t is not None:
            lt = t.astimezone(zone) if zone is not None else t
            when = " as of %s %d/%d, %d:%02d %s your time" % (lt.strftime("%a"), lt.month, lt.day, (lt.hour % 12) or 12,
                                                               lt.minute, "am" if lt.hour < 12 else "pm")
    except (ValueError, OSError, TypeError):
        when = ""
    verb = "would be" if would else "is"
    if everything:
        return "%s %s opted out of everything%s, so nothing will go to %s on any channel." % (full, verb, when, first)
    if not stopped:
        return "%s %s opted out of marketing email%s." % (full, verb, when)
    named = [words[c] for c in stopped] + (["email"] if email_stop else [])
    return ("%s %s opted out of %s%s, and under the stop rules no sales or marketing will go to %s on any channel."
            % (full, verb, " and ".join(named), when, first))


def _reads_as_sales(text: str) -> bool:
    """A task's words that offer something new (a quote, an offer, a new policy) are never labelled service from
    one word like "forms" (re-gate 5, W6); the engine's own sales reading decides, plus a few plain sales words."""
    from .compliance import content
    if content.reads_as_sales(text or ""):
        return True
    return bool(re.search(r"\b(?:quotes?|offers?|pitch\w*|new\s+(?:policy|plan|coverage)|annuit\w*|upsell\w*|"
                          r"second\s+policy|review\s+offer)\b", text or "", re.I))


def hold_line(first: str, named: List[str]) -> str:
    """The one line that goes with an open stop question (mt9): what's on hold, and that nothing else is promised
    until the answer."""
    words = {"call": "Calls", "sms": "Texts", "email": "Email", "whatsapp": "WhatsApp"}
    chans = [c for c in (named or []) if c in words]
    what = (" and ".join([words[chans[0]]] + [words[c].lower() if c != "whatsapp" else "WhatsApp" for c in chans[1:]])
            if chans else "Messages")
    return ("%s to %s are on hold until you answer. Nothing is saved yet, and what happens next depends on your "
            "answer." % (what, first or "them"))


def _optout_command(data_dir, run: List[str]) -> str:
    """The exact opt-out command, ready to run from the plugin root."""
    import shlex
    return "sh \"${CLAUDE_PLUGIN_ROOT}/scripts/run\" scripts/cli/ios_optout.py --data-dir %s %s --json" % (
        shlex.quote(str(data_dir)), " ".join(shlex.quote(str(x)) for x in run))


_STOP_CHANNELS = ("call", "sms", "email", "whatsapp")


def _stop_covered(data_dir, person_id: str, channel: str) -> bool:
    if channel == "all":
        return all(records.opt_out_status(data_dir, ch, person_id=person_id)["all_messages"]
                   for ch in _STOP_CHANNELS)
    if channel == "email":
        return _email_stopped(data_dir, person_id)
    return records.opt_out_status(data_dir, channel, person_id=person_id)["all_messages"]


def _confirm_opt_out(data_dir, confirmation, person, family, out):
    """Require the agent's explicit answer before deriving anything from the note."""
    if confirmation is None:
        question = {"header": "Opt-out?", "question": "Did anyone in the meeting ask you to stop contacting them?",
                    "options": ["No (Recommended)", "Yes, stop everything", "Yes, stop some channels"]}
        out.update(result="needs_answer", stop_question=question, questions=[question],
                   message="Confirm whether anyone asked to stop before planning or saving the note.")
        return False
    if confirmation == {"answer": "no"}:
        return True

    names = {f["person_id"]: f["name"] for f in family}
    names.update({pid: person.name for pid in [person.person_id] + list(person.ids or [])})
    stops = confirmation.get("stops") if isinstance(confirmation, dict) else None
    if (not isinstance(confirmation, dict) or confirmation.get("answer") != "yes"
            or set(confirmation) != {"answer", "stops"} or not isinstance(stops, list) or not stops):
        out.update(result="refused", message="Confirm no opt-out, or give the people and channels you confirmed.")
        return False

    confirmed = {}
    for stop in stops:
        pid = stop.get("person_id") if isinstance(stop, dict) else None
        channels = stop.get("channels") if isinstance(stop, dict) else None
        if (not isinstance(pid, str) or pid not in names or not isinstance(channels, list) or not channels
                or any(ch not in (*_STOP_CHANNELS, "all") for ch in channels)):
            out.update(result="refused", message="A confirmed opt-out needs a person in this meeting and their exact channels.")
            return False
        pid = person.person_id if pid in (person.ids or []) else pid
        confirmed.setdefault(pid, set()).update(channels)

    for pid, channels in confirmed.items():
        selected = ["all"] if "all" in channels else [ch for ch in _STOP_CHANNELS if ch in channels]
        pending = [ch for ch in selected if not _stop_covered(data_dir, pid, ch)]
        if pending:
            runs = [["--person-id", pid, "--channel", ch, "--source", "agent confirmed meeting opt-out"]
                    for ch in pending]
            first_command = _optout_command(data_dir, runs[0])
            out.update(result="stop_first", first_command=first_command,
                       stop={"person_id": pid, "name": names[pid], "channels": pending, "optout_runs": runs},
                       message="Record the confirmed opt-out before planning or saving the note: " + first_command)
            return False
        out.setdefault("stops_counted", []).append({"person_id": pid, "name": names[pid], "channels": selected})
    return True


def _crm_set_up(data_dir) -> bool:
    try:
        from . import settings
        current = json.loads((Path(data_dir) / "settings.json").read_text(encoding="utf-8"))
        return bool(settings._crm_configured(Path(data_dir), current))
    except (OSError, ValueError):
        return False


def _note_text(kind: str, p: identity.Person, said: List[str], missing: List[str], mid: str) -> str:
    body = "; ".join(x.rstrip(" .;") for x in said if x)
    text = "%s with %s: %s." % (KIND_WORDS.get(kind, "Meeting"), _first(p), body)
    if missing:
        text += " Still to find out: %s." % ", ".join(x.rstrip(" .") for x in missing)
    return "%s %s" % (text, _marker(mid))


def _household_meeting_file(data_dir, where, meeting_id):
    return Path(data_dir) / "clients" / where["slug"] / "meetings" / (meeting_id.split(":", 1)[1] + ".md")


def _saved_meeting_body(path):
    _, body = records.split_frontmatter(records.read_text(path))
    return body.strip()


def _note_on_file(data_dir, where: Dict[str, str], mid: str, text: str = "") -> str:
    """"" when no note from this meeting is on file, "same" when this very note is, "different" when a note
    from this meeting is on file with other words (a second meeting that day, or the same one retold)."""
    mark = _marker(mid)
    hay = ""
    if where["kind"] == "household":
        f = Path(data_dir) / "clients" / where["slug"] / "household.md"
        hay = records.read_text(f) if f.is_file() else ""
    elif where["kind"] == "lead":
        f = Path(data_dir) / records.lead_file_of(data_dir, where["id"])
        if f.is_file():
            hay = "\n".join((r.get("notes") or "") for r in records.read_csv(f)
                            if (r.get("lead_id") or "").strip() == where["id"])
    if mark not in hay:
        return ""
    if text and " ".join(text.split()) in " ".join(hay.split()):
        return "same"
    # The same note told again in a few different words ("the 20 year term options" for "the 20-year term
    # options we went over"): it's the note on file, so nothing is asked and nothing is added.
    for m in _MARK_RE.finditer(hay):
        if m.group(0) != mark:
            continue
        prev = [x.end() for x in _MARK_RE.finditer(hay, 0, m.start())]
        start = max([hay.rfind("\n", 0, m.start()) + 1] + prev)
        if text and _adds_nothing(_bare(hay[start:m.end()]), _bare(text)):
            return "same"
    return "different"


_MARK_RE = re.compile(r"\(meeting:(\d{4}-\d{2}-\d{2})-[a-z0-9-]+\)")


def _bare(note: str) -> str:
    """A note's words without its date and meeting id, for spotting the same note saved on another day."""
    t = _MARK_RE.sub("", note or "")
    t = re.sub(r"^\s*[-*]?\s*\d{4}-\d{2}-\d{2}:?\s*", "", t)
    return " ".join(re.findall(r"[a-z0-9']+", t.lower()))


_SMALL = frozenset(("the", "a", "an", "and", "to", "of", "with", "for", "on", "in", "it", "over", "we", "her", "his",
                    "him", "she", "he", "call", "meeting", "video", "still", "find", "out", "about"))


def _near(old: str, new: str) -> bool:
    """The same note in a few different words: most of the new note's words are in the old one."""
    a = {w for w in old.split() if w not in _SMALL}
    b = {w for w in new.split() if w not in _SMALL}
    if not b:
        return False
    return len(a & b) / float(len(b)) >= 0.7


_NEGATIONS = frozenset(("not", "no", "never", "didn't", "doesn't", "don't", "won't", "isn't", "wasn't", "can't"))


def _adds_nothing(old: str, new: str) -> bool:
    """The new telling adds nothing to the note on file: every meaningful word of it is already there, and the
    numbers and the no/not/never words are the same. Anything new ("and signed the application", "whole life",
    "Mike said no") isn't the same note, so it's asked about."""
    a, b = old.split(), new.split()
    if {w for w in a if w in _NEGATIONS} != {w for w in b if w in _NEGATIONS}:
        return False
    if {w for w in a if w.isdigit()} != {w for w in b if w.isdigit()}:
        return False
    keep_a = {w for w in a if w not in _SMALL}
    return bool(b) and all(w in keep_a for w in b if w not in _SMALL)


def _same_note_elsewhere(data_dir, where: Dict[str, str], note: str, mid: str, met_on: date,
                         pid_slug: str) -> Optional[str]:
    """The day of a note with these same words saved under another meeting id in the last two weeks, or None."""
    hay = ""
    if where["kind"] == "household":
        f = Path(data_dir) / "clients" / where["slug"] / "household.md"
        hay = records.read_text(f) if f.is_file() else ""
    elif where["kind"] == "lead":
        f = Path(data_dir) / records.lead_file_of(data_dir, where["id"])
        if f.is_file():
            hay = "; ".join((r.get("notes") or "") for r in records.read_csv(f)
                            if (r.get("lead_id") or "").strip() == where["id"])
    want = _bare(note)
    mine = re.compile(r"\(meeting:(\d{4}-\d{2}-\d{2})-%s(?:-[a-z0-9-]+)?\)" % re.escape(pid_slug))
    for m in mine.finditer(hay):
        if m.group(0) == _marker(mid):
            continue
        day = date.fromisoformat(m.group(1))
        if abs((met_on - day).days) > _RECENT_DAYS:
            continue
        prev = [x.end() for x in _MARK_RE.finditer(hay, 0, m.start())]
        start = max([hay.rfind("\n", 0, m.start()) + 1] + prev)
        if want and _near(_bare(hay[start:m.end()]), want):
            return day.isoformat()
    return None


def _booking_ok(data_dir, pid: str, ref: str, met_on: date, today: date) -> bool:
    """A booking reference that really backs "appointment set": a booking receipt on file for this person, or
    the agent's own words in the exact form "agent said YYYY-MM-DD: booked" dated from the meeting to today."""
    ref = _s(ref)
    if not ref:
        return False
    m = _BOOKED_BY_AGENT.match(ref)
    if m:
        try:
            day = date.fromisoformat(m.group(1))
        except ValueError:
            return False
        return met_on <= day <= today
    want = operations.clean_reason(ref)
    for o in operations.latest_by_operation(data_dir).values():
        if (o.get("action") == "book" and o.get("target") == pid and o.get("phase") == "crm_confirmed"
                and _s(o.get("receipt")) and _s(o.get("receipt")) == want):
            return True
    return False


def booking_event(person_id: str, day: date) -> str:
    """booking:2026-11-19-pa-002: the source event of a planned meeting's reminder, apart from the meeting's own
    note (meeting:...), so the two never collide; the meeting's save closes it."""
    return "booking:%s-%s" % (day.isoformat(), _pid_slug(person_id))


def plan_ref(disposition: Dict[str, object], preview: Dict[str, object], default_call_at: str) -> str:
    """Bind save approval to the disposition and the actual changes shown to the agent."""
    material = {k: preview.get(k) for k in ("meeting_id", "changes", "touch", "draft", "crm")}
    raw = json.dumps([disposition, material], sort_keys=True, ensure_ascii=False)
    ref = "plan-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
    return "%s.%s" % (ref, default_call_at) if default_call_at else ref


def _lead_row(data_dir, lead_id: str) -> Dict[str, str]:
    f = Path(data_dir) / records.lead_file_of(data_dir, lead_id)
    if not f.is_file():
        return {}
    return next((r for r in records.read_csv(f) if (r.get("lead_id") or "").strip() == lead_id), {})


def _private_problem(text: str, field: str) -> str:
    try:
        followups.check_private(text, field)
    except followups.FollowUpError as exc:
        return str(exc)
    return ""


def _live_texts(data_dir, pid: str) -> List[Dict[str, str]]:
    out = []
    for r in followups.current_tasks(data_dir).values():
        if (r.get("person_id") or "") == pid and (r.get("status") or "") in followups.LIVE:
            d = followups._day(r.get("due_at"))
            out.append({"task_id": r.get("task_id") or "", "text": r.get("text") or "",
                        "due_words": followups.weekday_words(d) if d else "no date yet",
                        "status": r.get("status") or ""})
    return out


def _license_line(data_dir, p: identity.Person, now: Optional[datetime]) -> str:
    """One line when the person lives in a state where the agent isn't licensed (no sales or quote there)."""
    try:
        from .compliance import rules as rules_mod
        info = rules_mod.license_info(data_dir, {}, now or datetime.now(timezone.utc))
    except Exception:  # noqa: BLE001  the check still says it on any draft
        return ""
    licensed = info.get("states")
    state = _s(getattr(p, "state", "") or (p.record or {}).get("state")).upper()
    if not state or licensed is None or state in licensed:
        return ""
    return ("%s lives in %s, where you're not licensed: no quote or sales message can go to them there; a note "
            "that sells nothing is fine." % (_first(p), state))


def _stop_recorded_on(data_dir, ids: List[str], day: date) -> bool:
    """Was a stop for any of these people recorded on this day (agent's zone)? Then the reply's status line says
    "nothing else" is saved, never "nothing"."""
    f = Path(data_dir) / "logs" / "opt-outs.csv"
    if not f.is_file():
        return False
    zone = records._zone(records.agent_zone_name(data_dir)) or timezone.utc
    want = {str(i).strip() for i in ids if str(i or "").strip()}
    try:
        rows = records.read_csv(f)
    except records.UnreadableFileError:
        return False
    for r in rows:
        if (r.get("person_id") or "").strip() not in want:
            continue
        ts = records.to_instant(r.get("timestamp") or "", zone)
        if ts is not None and ts.astimezone(zone).date() == day:
            return True
    return False


def _call_instant(data_dir, met_on: date, call_time: str, now: Optional[datetime]) -> Optional[datetime]:
    """When the call was, as an aware time: the time said on the meeting day, or now for a call today with no
    time said. None when a past day's call has no time (then it's asked)."""
    zone = records._zone(records.agent_zone_name(data_dir)) or timezone.utc
    m = re.match(r"^(\d{1,2}):(\d{2})\s*(am|pm)?$", _s(call_time).lower())
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        if m.group(3) == "pm" and h < 12:
            h += 12
        if m.group(3) == "am" and h == 12:
            h = 0
        if h > 23 or mi > 59:
            return None
        return datetime(met_on.year, met_on.month, met_on.day, h, mi, tzinfo=zone)
    moment = now or datetime.now(timezone.utc)
    if moment.astimezone(zone).date() == met_on:
        return moment
    return None


def _clock(when: datetime, data_dir) -> str:
    zone = records._zone(records.agent_zone_name(data_dir)) or timezone.utc
    t = when.astimezone(zone)
    return "%d:%02d %s" % ((t.hour % 12) or 12, t.minute, "am" if t.hour < 12 else "pm")


_TOUCH_HEADER = ["timestamp", "person_id", "channel", "direction", "purpose", "template_id", "approved_by",
                 "compliance_check"]


def _log_call(data_dir, person_id: str, at: str, direction: str, purpose: str) -> bool:
    """The call's touch-log line, written by the touch tool itself (ios_touch.py's run), so its format and its
    duplicate check stay in one place. True when a line was added, False when the call was already there."""
    import argparse
    import importlib.util
    cli = Path(__file__).resolve().parents[1] / "cli" / "ios_touch.py"
    spec = importlib.util.spec_from_file_location("_ios_touch_for_meetings", str(cli))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    args = argparse.Namespace(data_dir=str(data_dir), person_id=person_id, phone=None, email=None, name=None,
                              channel="call", purpose=purpose, when=at, direction=direction, checked=None,
                              template_id=None, note=None, now=at, again=False, dry_run=False, json=True)
    out: Dict[str, object] = {}
    try:
        code = mod.run(args, out)
    except (mod.BadArgs, mod.Problem) as exc:
        raise MeetingError(str(exc))
    if code != 0 and not out.get("duplicate"):
        raise MeetingError(str(out.get("message") or "The call couldn't be logged."))
    return bool(out.get("logged"))


def _call_logged(data_dir, p: identity.Person, met_on: date, call_time: str = "", label: str = "") -> bool:
    """Is this call already in the touch log? With a time said, a call within 15 minutes of it; without one, any
    call that day, unless a label marks a second meeting that day (then only a time can match it)."""
    zone = records._zone(records.agent_zone_name(data_dir))
    try:
        found = records.touches_for(data_dir, person=p, channels=["call"], direction=None)
    except records.UnreadableFileError:
        return False
    want = None
    m = re.match(r"^(\d{1,2}):(\d{2})$", _s(call_time))
    if m:
        want = int(m.group(1)) * 60 + int(m.group(2))
    for ts, _row in found:
        local = ts.astimezone(zone) if zone is not None else ts
        if local.date() != met_on:
            continue
        if want is not None:
            if abs(local.hour * 60 + local.minute - want) <= 15:
                return True
        elif not label:
            return True
    return False


# ---------------------------------------------------------------- the plan


def plan(data_dir, disposition: Dict[str, object], now: Optional[datetime] = None,
         default_call_at: str = "") -> Dict[str, object]:
    """What saving this disposition would change, without changing anything.

    result: ready (show it and ask for the okay; then save with plan_ref), already_saved (everything is on file
    from an earlier run), needs_answer (questions first), stop_first (record the stop before anything else) or
    refused (problems to fix)."""
    d = dict(disposition or {})
    today = _today(data_dir, now)
    out: Dict[str, object] = {"result": "ready", "today": today.isoformat(), "questions": [], "problems": [],
                              "changes": [], "say": []}
    p = followups.find_person(data_dir, d.get("person_id") or None, d.get("phone") or None,
                              d.get("email") or None, d.get("name") or None)
    where = _record_of(p)
    out["person"] = {"person_id": p.person_id, "name": p.name, "record": where["kind"]}

    said = [_s(x) for x in _list(d.get("said")) if _s(x)]
    missing = [_s(x) for x in _list(d.get("missing")) if _s(x)]
    promised = [x if isinstance(x, dict) else {"text": x} for x in _list(d.get("promised"))]

    family = _household_people(data_dir, where)
    if not _confirm_opt_out(data_dir, d.get("stop_confirmation"), p, family, out):
        return out

    # The folder has to take the save (a sync conflict or an unknown version stops every write, C07).
    try:
        from . import migrate
        migrate.ensure_current(data_dir, dry_run=True)
    except ValueError as exc:
        out["result"] = "refused"
        out["problems"].append({"field": "folder", "message": str(exc)})
        return out

    kind = _kind(d.get("kind"))
    if kind is None:
        raise MeetingError("kind is call, video or in_person (\"Zoom call\" counts as video).")
    try:
        met_on = _met_on(d.get("met_on"), today)
    except _Question as q:
        out["result"] = "needs_answer"
        out["questions"].append({"about": "the meeting day", "why": q.why, "options": q.options})
        return out
    label = _s(d.get("label"))
    mid = meeting_id(p.person_id, met_on, label)
    out.update({"meeting_id": mid, "met_on": met_on.isoformat(), "met_on_words": followups.weekday_words(met_on),
                "kind": kind})
    if not said:
        out["problems"].append({"field": "said", "message": "Say what happened in a line or two, in the agent's "
                                                            "own words. Nothing gets saved without it."})

    def private(text, field):
        if _private_problem(text, field) or _NOTE_HEALTH.search(text or ""):
            return "Remove the private detail from the %s. Health details go only in the private record." % field
        return ""

    for field, parts in (("said", said), ("missing", missing)):
        for i, part in enumerate(parts):
            msg = private(part, "note" if field == "said" else "missing fact")
            if msg:
                out["problems"].append({"field": "%s[%d]" % (field, i), "message": msg})
    if out["problems"]:
        out["result"] = "refused"
        return out

    # The stage first, since a real booking is kept with the note.
    stage = _s(d.get("stage")).lower().replace(" ", "_")
    booking = _s(d.get("booking_ref"))
    before_stage = ""
    lead_row = {}
    if where["kind"] == "lead":
        lead_row = _lead_row(data_dir, where["id"])
        before_stage = (lead_row.get("status") or "").strip().lower()
        if not lead_row:
            out["problems"].append({"field": "person", "message": "I can't find %s's lead row, so there's nowhere "
                                    "to save the note." % p.name})
        elif "notes" not in lead_row:
            out["problems"].append({"field": "person", "message": "%s's lead list has no notes column, so the note "
                                    "has nowhere to go. Add a notes column to that list (or ask me to), then try "
                                    "again." % p.name})
    booked = bool(booking) and _booking_ok(data_dir, p.person_id, booking, met_on, today)
    if stage:
        item = {"what": "stage", "before": before_stage, "after": stage}
        if where["kind"] != "lead":
            item.update(status="not_applicable", after=before_stage,
                        why="Clients have no sales stage here; policy status is the case tracker's.")
        elif stage in ("not_interested", "bad_number", "opted_out"):
            item.update(status="refused", after=before_stage,
                        why="That's an outcome, recorded with follow-up's outcome step (and a stop with "
                            "compliance-guard), not a stage move.")
        elif stage not in LEAD_STAGES:
            item.update(status="refused", after=before_stage,
                        why="The stage is one of %s." % ", ".join(LEAD_STAGES))
        elif before_stage in LEAD_CLOSED:
            item.update(status="refused", after=before_stage,
                        why="Their record says %s, so it isn't moved." % before_stage.replace("_", " "))
        elif stage == before_stage:
            item["status"] = "same"
        elif stage == "appointment_set" and not booked:
            item.update(status="refused", after=before_stage,
                        why="A planned meeting isn't a booked one. It moves to appointment set once a calendar "
                            "shows it (its booking receipt) or the agent says it's booked (\"agent said "
                            "<date>: booked\").")
        elif (before_stage in LEAD_ORDER and LEAD_ORDER[stage] < LEAD_ORDER[before_stage]
              and not (before_stage == "no_show" and stage == "appointment_set")):
            item.update(status="refused", after=before_stage,
                        why="That would move them back from %s." % before_stage.replace("_", " "))
        else:
            item["status"] = "move"
            if stage == "appointment_set":
                item["booking_ref"] = booking
        out["changes"].append(item)

    # The note.
    note = ""
    if said:
        note = _note_text(kind, p, said, missing, mid)
        if booked and stage == "appointment_set":
            note = note.replace(" " + _marker(mid), " Booked (%s). %s" % (booking, _marker(mid)))
    if note and len(note) > _NOTE_MAX:
        out["problems"].append({"field": "said", "message": "The note is too long. Keep it to the main points "
                                                            "(a few short lines)."})
    if where["kind"] == "crm":
        out["problems"].append({"field": "person", "message": "%s is only in your CRM file, so there's no record "
                                "here to put the note in. Add them as a lead or a client first." % p.name})
    note_on = _note_on_file(data_dir, where, mid, note) if note and where["kind"] != "crm" else ""
    if note and not note_on and where["kind"] == "household":
        canonical = _household_meeting_file(data_dir, where, mid)
        if canonical.is_file() and _saved_meeting_body(canonical) != note:
            out.update(result="refused", changes=[])
            out["problems"].append({"field": "said", "message": "A previously approved meeting note is on file. "
                                    "Use that note to finish saving it before making changes."})
            return out
    if note_on == "different" and not d.get("same_meeting"):
        out["questions"].append({
            "about": "a note from a meeting with %s on %s is already on file" % (_first(p),
                                                                                 followups.weekday_words(met_on)),
            "why": "Is this the same meeting told again, or a second one that day?",
            "options": [{"words": "The same meeting (set \"same_meeting\": true): nothing new is added to the note"},
                        {"words": "A second meeting that day (give it a \"label\", like \"afternoon\")"}]})
    if note and not note_on and where["kind"] != "crm":
        other = _same_note_elsewhere(data_dir, where, note, mid, met_on, _pid_slug(p.person_id))
        if other and not d.get("new_meeting") and not label:
            out["questions"].append({
                "about": "the same note is already saved for %s" % followups.weekday_words(date.fromisoformat(other)),
                "why": "These words are already on file from a call on %s. Same call pasted again, or a new one?"
                       % followups.weekday_words(date.fromisoformat(other)),
                "options": [{"words": "The same call (use met_on %s): nothing new is added" % other, "date": other},
                            {"words": "A new call on %s (set \"new_meeting\": true)" % out["met_on_words"]}]})
    where_words = ("%s's household notes" % _first(p)) if where["kind"] == "household" else (
        "%s's lead record" % _first(p))
    if note:
        out["changes"].insert(0, {"what": "note", "status": "on_file" if note_on else "add", "text": note,
                                  "where_words": where_words})

    # Health details: the private record only.
    # A lead who became a client is known by both ids: their health details go to their household block.
    own = next((str(r.get("id") or "") for r in (p.records or []) if r.get("source") == "household"), "") \
        or p.person_id
    health = []
    for h in _list(d.get("health")):
        if isinstance(h, dict):
            hp = _s(h.get("person_id")) or own
            health.append({"person_id": own if hp in (p.ids or []) else hp, "text": _s(h.get("text"))})
        elif _s(h):
            health.append({"person_id": own, "text": _s(h)})
    for h in health:
        if not h["text"]:
            continue
        item = {"what": "health", "person_id": h["person_id"], "where_words": "private health notes"}
        if where["kind"] != "household":
            item.update(status="not_saved", why="A lead's record has no private place for health details, so "
                        "it isn't saved. It goes in their private health notes once they have a client profile.")
        else:
            hh = households.load_household(Path(data_dir) / "clients" / where["slug"])
            block = next((b for b in hh["people"] if _s(b.get("person_id")) == h["person_id"]), None)
            if block is None:
                out["problems"].append({"field": "health", "message": "%s isn't in this household." % h["person_id"]})
                continue
            item["status"] = "on_file" if h["text"] in _s(block.get("health_notes")) else "add"
            item["_text"] = h["text"]
            item["name"] = households._full_name(block)
        out["changes"].append(item)

    # Tasks: each promised step, through follow-up's task contract. Days said on a past day count from that day.
    first_task_day: Optional[date] = None
    task_items = []
    for i, t in enumerate(promised):
        text = _s(t.get("text"))
        if not text:
            out["problems"].append({"field": "promised[%d]" % i, "message": "Each next step needs a few words."})
            continue
        msg = private(text, "task text")
        if msg:
            out["problems"].append({"field": "promised[%d]" % i, "message": msg})
            continue
        if t.get("same"):
            continue
        when = _s(t.get("when") or t.get("due"))
        due = None
        if private(when, "date"):
            out["problems"].append({"field": "promised[%d].when" % i, "message": "Use only the date here."})
            continue
        if when:
            r = followups.resolve_when(when, met_on)
            if r["ambiguous"] or not r["date"]:
                out["questions"].append({"about": "the day for \"%s\"" % text, "said": when, "why": r["why"],
                                         "options": r["options"], "field": "promised[%d].when" % i})
                continue
            due = date.fromisoformat(r["date"])
            if due < today:
                again = followups.resolve_when(when, today)
                opts = [{"date": due.isoformat(), "words": followups.weekday_words(due)}]
                if again.get("date") and not again.get("ambiguous"):
                    opts.append({"date": again["date"], "words": again["date_words"]})
                out["questions"].append({
                    "about": "the day for \"%s\"" % text, "said": when, "field": "promised[%d].when" % i,
                    "why": "Said on %s, \"%s\" was %s, which has passed. Which day should it be now?" % (
                        out["met_on_words"], when, followups.weekday_words(due)), "options": opts})
                continue
        if due is not None and (first_task_day is None or due < first_task_day):
            first_task_day = due
        ch = followups._norm_channel(_s(t.get("channel")))
        named = _task_channels(text)
        unsafe_fields = [(field, private(_s(t.get(field)), "task " + field)) for field in ("owner", "purpose")]
        if any(msg for _, msg in unsafe_fields):
            out["problems"].extend({"field": "promised[%d].%s" % (i, field), "message": msg}
                                   for field, msg in unsafe_fields if msg)
            continue
        purpose = _s(t.get("purpose"))
        if _reads_as_sales(text):
            purpose = "sales"
        elif not purpose and where["kind"] == "household" and re.search(
                r"\b(?:forms?|beneficiar\w*|documents?|paperwork|policy\s+(?:change|review|question|copy)|"
                r"address\s+change|claim)\b", text, re.I):
            purpose = "service"
        task_items.append({"text": text, "due": due, "owner": _s(t.get("owner")) or "agent",
                           "channel": ch or (named[0] if len(named) == 1 else ""),
                           "check_channels": ([ch] if ch else []) + [c for c in named if c != ch],
                           "purpose": purpose, "person_id": _s(t.get("person_id")) or p.person_id,
                           "also": bool(t.get("separate"))})
    if missing:
        # Not a promised step, so it gets no day of its own: a reminder to ask, shown as blocked until the next
        # conversation with them is planned.
        task_items.append({"text": "Ask %s about: %s" % (_first(p), ", ".join(x.rstrip(" .") for x in missing)),
                           "due": None, "owner": "agent", "channel": "", "check_channels": [], "purpose": "",
                           "person_id": p.person_id, "also": False, "missing": True,
                           "blocked": "a reminder to ask, from what's still missing (no day of its own)"})
    src_ref = re.sub(r"[^A-Za-z0-9 ._:-]+", "", _s(d.get("source")))[:60]
    for t in task_items:
        item = {"what": "task", "text": t["text"], "person_id": t["person_id"], "owner": t["owner"],
                "due": t["due"].isoformat() if t["due"] else "", "channel": t["channel"],
                "due_words": followups.weekday_words(t["due"]) if t["due"] else (
                    "no day of its own: a reminder to ask on your next call" if t.get("missing")
                    else "no date yet (blocked until there is one)")}
        if t.get("missing"):
            item["kind"] = "reminder_to_ask"
        stopped = _contact_stopped(data_dir, t["person_id"], [t["channel"]] + t["check_channels"], t["purpose"])
        if stopped:
            item.update(status="stopped", why="Their stop covers it, so it isn't added.")
            out["changes"].append(item)
            continue
        try:
            r = followups.add_task(data_dir, t["text"], person_id=t["person_id"], due=t["due"],
                                   source_event_id=mid, source_skill="meetings", source_ref=src_ref,
                                   owner=t["owner"], channel=t["channel"], purpose=t["purpose"],
                                   blocked_reason=t.get("blocked", ""), also=t["also"], now=now, dry_run=True)
        except followups.FollowUpError as exc:
            out["problems"].append({"field": "task", "message": str(exc)})
            continue
        item["task_id"] = r["task"]["task_id"]
        item["status"] = {"added": "add", "already_on_file": "on_file"}.get(r["result"], r["result"])
        if r["result"] == "possible_duplicate":
            item["similar"] = r["task"]["text"]
            out["questions"].append({"about": "a similar open task", "similar": r["task"]["text"],
                                     "new": t["text"], "why": r["message"],
                                     "options": [{"words": "It's the same task (mark it \"same\")"},
                                                 {"words": "A separate task (mark it \"separate\")"}]})
        item["_also"] = t["also"]
        item["_purpose"] = t["purpose"]
        item["_blocked"] = t.get("blocked", "")
        item["_source_ref"] = src_ref
        out["changes"].append(item)

    # A planned meeting for that day (booking:<day>-<person>) is closed by this meeting's note.
    bid = booking_event(p.person_id, met_on)
    planned = [r for r in followups.current_tasks(data_dir).values()
               if (r.get("source_event_id") or "") == bid and (r.get("status") or "") in followups.LIVE]
    for r in planned:
        out["changes"].append({"what": "planned_meeting", "status": "close", "task_id": r.get("task_id"),
                               "text": r.get("text") or ""})

    # The call itself, when it was a call: a touch for the log, logged by save (after the okay), never before.
    implicit_call_at = ""
    if kind == "call":
        call_time = _s(d.get("call_time"))
        logged = _call_logged(data_dir, p, met_on, call_time, label)
        when = None
        if not logged:
            held_at = None
            if not call_time and default_call_at and met_on == today:
                try:
                    held_at = datetime.fromisoformat(default_call_at.replace("Z", "+00:00"))
                except ValueError:
                    pass
            when = _call_instant(data_dir, met_on, call_time, held_at or now)
            if not call_time and when:
                implicit_call_at = when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if when is None:
                out["questions"].append({"about": "when the call was", "field": "call_time", "options": [],
                                         "why": "Roughly what time was the call on %s? It's logged at that time "
                                                "so the call limits count it right." % out["met_on_words"]})
            elif when > (now or datetime.now(timezone.utc)) + timedelta(minutes=5):
                out["problems"].append({"field": "call_time", "message": "That call time is still to come. Log a "
                                                                         "call once it has happened."})
        direction = "in" if _s(d.get("call_direction")).lower() in ("in", "inbound", "they called") else "out"
        out["touch"] = {"kind": "call", "logged": logged, "direction": direction,
                        "purpose": _s(d.get("call_purpose")).lower() or "sales",
                        "at": when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if when else "",
                        "words": ("The call on %s is already in the touch log." % out["met_on_words"]) if logged
                        else ("The call on %s%s will be logged once you okay this%s." % (
                            out["met_on_words"], (" at " + _clock(when, data_dir)) if when else "",
                            "" if _s(d.get("call_purpose")) else " (counted as a sales call unless you say it "
                                                                "was service)"))}
        out["changes"].insert(0, {"what": "touch", "status": "on_file" if logged else "add",
                                  "words": out["touch"]["words"]})
    else:
        out["touch"] = {"kind": kind, "logged": False,
                        "what_to_do": "A %s isn't a touch for the log; the note is its record." %
                                      ("video meeting" if kind == "video" else "meeting in person")}

    # A follow-up draft: written through follow-up (humanizer, the check, draft-save).
    dr = d.get("draft")
    if dr:
        dr = dr if isinstance(dr, dict) else {}
        ch = followups._norm_channel(dr.get("channel") or "")
        purpose = _s(dr.get("purpose")) or "follow_up"
        if _reads_as_sales(_s(dr.get("asked_for"))):
            purpose = "quote" if "quote" in _s(dr.get("asked_for")).lower() else "sales"
        st = dict(followups.stop_state(data_dir, p.person_id, ch, purpose))
        # No "what they asked for" exception here: under the stop rules a call or text stop ends sales and
        # marketing on every channel (coordinator, mt7/mt8 case 20), and the reply never says otherwise.
        if ch == "email" and _email_stopped(data_dir, p.person_id):
            st["stopped"] = True
            st["notes"] = list(st.get("notes") or []) + ["They asked not to be emailed, so no email goes to them, "
                                                         "not even a service note."]
        first_task = next((c.get("task_id") for c in out["changes"] if c.get("what") == "task" and
                           c.get("status") in ("add", "on_file") and c.get("kind") != "reminder_to_ask"), "")
        lic = _license_line(data_dir, p, now)
        what = "the quote" if purpose == "quote" or "quote" in _s(dr.get("asked_for")).lower() else "it"
        # Every reason it's blocked, in order: the stop first, then the license (mt8 case 20).
        reasons = []
        sales = purpose in followups.SALES_PURPOSES or purpose in ("prospecting",)
        if st.get("stopped") and sales:
            stat = {c: records.opt_out_status(data_dir, c, person_id=p.person_id) for c in ("call", "sms", "whatsapp")}
            if ch == "email" and not _email_stopped(data_dir, p.person_id) and any(
                    v.get("all_messages") for v in stat.values()):
                reasons.append("their stop covers sales on every channel")
            else:
                reasons.append("they're opted out of this channel")
        elif st.get("stopped"):
            reasons.append("they're opted out of this channel")
        if lic and purpose in ("quote", "sales", "marketing", "follow_up", "prospecting", ""):
            from .compliance.engine import _state_name
            state = _s(getattr(p, "state", "") or (p.record or {}).get("state")).upper()
            reasons.append("you're not licensed in %s" % _state_name(state))
        if reasons:
            # One sentence, every reason in it, in order (mt9 case 6).
            blocked_line = "Blocked: %s can't go to %s because %s." % (what, _first(p), " and ".join(reasons))
        else:
            blocked_line = ""
        out["draft"] = {"wanted": True, "channel": ch, "purpose": purpose, "person_id": p.person_id,
                        "blocked_line": blocked_line, "blocked_reasons": reasons,
                        "asked_for": _s(dr.get("asked_for")),
                        "task_id": first_task or "", "allowed": not st.get("stopped") and not blocked_line,
                        "why": "; ".join(st.get("notes") or []) if st.get("stopped") else
                        "Write it in the agent's voice, run humanizer, then the compliance check last; the check "
                        "decides the channel."}

    out["crm"] = {"set_up": _crm_set_up(data_dir)}
    open_now = _live_texts(data_dir, p.person_id)
    new = [{"text": c["text"], "due_words": c["due_words"]} for c in out["changes"]
           if c.get("what") == "task" and c.get("status") == "add"]
    closing = {c["task_id"] for c in out["changes"] if c.get("what") == "planned_meeting"}
    stage_after = next((c["after"] for c in out["changes"] if c.get("what") == "stage" and c["status"] == "move"),
                       before_stage)
    out["before"] = {"stage": before_stage, "open_tasks": [{"text": t["text"], "due_words": t["due_words"]}
                                                           for t in open_now]}
    out["after"] = {"stage": stage_after, "open_tasks": [{"text": t["text"], "due_words": t["due_words"]}
                                                         for t in open_now if t["task_id"] not in closing] + new}

    on_file = [c["what"] for c in out["changes"] if c.get("status") == "on_file"]
    out["saved_so_far"] = on_file
    stops_on_file = bool(out.get("stops_counted")) or _stop_recorded_on(data_dir, [p.person_id] + list(
        p.ids or []) + [f["person_id"] for f in family], met_on)
    if not on_file:
        out["status_line"] = ("Nothing else from this call is saved yet; the stop is on file." if stops_on_file
                              else "Nothing from this call is saved yet.")
    else:
        out["status_line"] = "Already on file from this call: %s%s." % (", ".join(sorted(set(
            {"touch": "the call in your touch log", "note": "the note", "task": "a next step",
             "health": "the health details (private)"}.get(w, w) for w in on_file))),
            "; the stop is on file too" if stops_on_file else "")
    # Read the reply from the active stop records, never from note text.
    stop_lines = [first_line(data_dir, st["person_id"], st["name"]) for st in out.get("stops_counted", [])]
    if stop_lines:
        out["stop_lines"] = stop_lines
        out["first_line"] = stop_lines[0]
    # Sentences for the reply, made here so the reply never words them itself.
    hl = [c for c in out["changes"] if c.get("what") == "health"]
    if hl:
        names = []
        for c in hl:
            nm = (c.get("name") or p.name or "").split(" ")[0]
            if nm and nm not in names:
                names.append(nm)
        who = " and ".join(names) or _first(p)
        if all(c.get("status") == "not_saved" for c in hl):
            out["health_line"] = ("Some health details from the call aren't saved anywhere: %s's lead record has no "
                                  "private place for them." % who)
        else:
            out["health_line"] = "Some health details from the call go only to %s's private health notes." % who
    lines = []
    if out.get("touch", {}).get("words"):
        lines.append(out["touch"]["words"])
    for c in out["changes"]:
        if c.get("what") == "note":
            lines.append("Note: %s" % _MARK_RE.sub("", c["text"]).strip())
        elif c.get("what") == "task":
            if c.get("status") == "stopped":
                continue
            if c.get("kind") == "reminder_to_ask":
                lines.append("A reminder to ask (no day of its own): %s." % c["text"].split(": ", 1)[-1])
            else:
                lines.append("%s: %s." % (c["text"], ("planned for " + c["due_words"]) if c.get("due")
                                          else "no date yet"))
        elif c.get("what") == "stage" and c.get("status") == "move":
            lines.append("Stage: from %s to %s." % ((c["before"] or "no stage").replace("_", " "),
                                                    c["after"].replace("_", " ")))
        elif c.get("what") == "stage" and c.get("status") == "refused":
            lines.append("Stage stays %s: %s" % ((c["before"] or "as it is").replace("_", " "), c["why"]))
        elif c.get("what") == "planned_meeting":
            lines.append("Closes the planned-meeting reminder.")
    if out.get("health_line"):
        lines.append(out["health_line"])
    line = _license_line(data_dir, p, now)
    if line:
        out["license_line"] = line
        lines.append(line)
    out["plan_lines"] = lines
    # The one save question, with any choice the plan offers inside it (never a second question).
    first_opt = "Save it (Recommended)"
    unbooked = any(c.get("what") == "stage" and c.get("status") == "refused" and c.get("after") != "appointment_set"
                   and _s(d.get("stage")).lower().replace(" ", "_") == "appointment_set" for c in out["changes"])
    dated = next((c for c in out["changes"] if c.get("what") == "task" and c.get("status") == "add" and c.get("due")),
                 None)
    if unbooked and dated:
        first_opt = "Save it, with %s as a planned reminder for %s, not booked (Recommended)" % (
            dated["text"][:60], dated["due_words"])
    elif unbooked:
        first_opt = "Save it, and I'll add a planned reminder once you tell me the day (Recommended)"
    out["save_question"] = {"header": "Save it?", "options": [first_opt, "Change something", "Not now"]}
    if out["problems"]:
        out["result"] = "refused"
    elif out["questions"]:
        out["result"] = "needs_answer"
    elif not [c for c in out["changes"] if c.get("status") in ("add", "move", "close")]:
        out["result"] = "already_saved"
        out["say"].append("Everything from this meeting is already on file, so nothing new was added.")
    if out["result"] in ("ready", "already_saved"):
        out["plan_ref"] = plan_ref(d, out, implicit_call_at)
    return out


def _public(plan_out: Dict[str, object]) -> Dict[str, object]:
    """The plan without the private health words (they're never printed back)."""
    o = dict(plan_out)
    o["changes"] = [{k: v for k, v in c.items() if not k.startswith("_")} for c in plan_out.get("changes", [])]
    return o


# ---------------------------------------------------------------- saving


def _save_household_meeting(data_dir, where, person_id, meeting, note, source, now):
    household = Path(data_dir) / "clients" / where["slug"]
    note_file = _household_meeting_file(data_dir, where, meeting["meeting_id"])
    note_file.parent.mkdir(exist_ok=True)
    at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    source = re.sub(r"[^A-Za-z0-9 ._:-]+", "", _s(source))[:60]
    if _private_problem(source, "source"):
        source = ""
    with paths.file_lock(note_file):
        if note_file.exists():
            if _saved_meeting_body(note_file) != note:
                raise MeetingError("The saved meeting note changed. Compare it with the approved note before retrying.")
        else:
            meta = {"meeting_id": meeting["meeting_id"], "person_id": person_id,
                    "met_on": meeting["met_on"], "kind": meeting["kind"], "source_ref": source,
                    "created_at": at, "updated_at": at, "review_state": "approved"}
            header = "\n".join("%s: %s" % (key, json.dumps(value, ensure_ascii=False))
                               for key, value in meta.items())
            paths.write_text_safely(note_file, "---\n" + header + "\n---\n\n" + note + "\n")
        if not _note_on_file(data_dir, where, meeting["meeting_id"], note):
            households.add_note(data_dir, household, note, today=date.fromisoformat(meeting["met_on"]))


def _add_lead_note(data_dir, lead_id: str, line: str) -> bool:
    path = Path(data_dir) / records.lead_file_of(data_dir, lead_id)
    mark = line[line.rfind("("):] if "(" in line else line

    def change(row):
        if (row.get("lead_id") or "").strip() != lead_id or "notes" not in row:
            return False
        old = (row.get("notes") or "").strip()
        if mark in old:
            return False
        row["notes"] = (old + "; " if old else "") + line
        return True

    return bool(records._rewrite_csv(path, change))


def _set_lead_stage(data_dir, lead_id: str, stage: str) -> bool:
    path = Path(data_dir) / records.lead_file_of(data_dir, lead_id)

    def change(row):
        if (row.get("lead_id") or "").strip() != lead_id:
            return False
        cur = (row.get("status") or "").strip().lower()
        if cur in LEAD_CLOSED or cur == stage:
            return False
        row["status"] = stage
        return True

    return bool(records._rewrite_csv(path, change))


def _journal(data_dir, crm: bool, action: str, target: str, mid: str, now, dry_run, copies: List[Dict],
             receipt: str = "") -> None:
    if not crm:
        return
    op = operations.operation_id(mid, action, target)
    copies.append({"action": action, "target": target, "source_event": mid, "operation_id": op})
    if dry_run or operations.history(data_dir, op):
        return
    operations.record(data_dir, action, target, mid, "local_saved", receipt=receipt, now=now)


def save(data_dir, disposition: Dict[str, object], now: Optional[datetime] = None, dry_run: bool = False,
         plan_ref_seen: str = "") -> Dict[str, object]:
    """Save the plan the agent saw and okayed: the note, private health details, the stage and the tasks, once.

    plan_ref_seen is the plan_ref from the plan that was shown; a different one (the words changed since) or
    none at all is refused, so nothing is saved that the agent didn't see. Writes nothing unless the plan is
    ready; running it again adds nothing."""
    ref_match = re.fullmatch(r"plan-[a-f0-9]{20}\.(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)",
                             _s(plan_ref_seen))
    pl = plan(data_dir, disposition, now, default_call_at=ref_match[1] if ref_match else "")
    if pl["result"] not in ("ready", "already_saved"):
        out = _public(pl)
        out.update(written=0, saved=[], receipt=pl.get("say", []), crm_copies=[], partial=False)
        return out
    if pl["result"] == "ready" and not dry_run and _s(plan_ref_seen) != pl.get("plan_ref"):
        out = _public(pl)
        out.update(result="needs_okay", written=0, saved=[], crm_copies=[], partial=False,
                   receipt=["Nothing was saved. Show the agent this plan and save once they okay it, with its "
                            "plan_ref%s." % (" (the plan changed since the one given)" if _s(plan_ref_seen) else "")])
        return out
    if not dry_run:
        from . import migrate
        migrate.ensure_current(data_dir)  # before the first write, so a refused folder gets no half save
    p = followups.find_person(data_dir, person_id=pl["person"]["person_id"])
    where = _record_of(p)
    mid = pl["meeting_id"]
    met_on = date.fromisoformat(pl["met_on"])
    crm = bool(pl["crm"]["set_up"])
    saved, receipt, copies, not_saved = [], [], [], []
    written = 0
    order = {"touch": 0, "note": 1, "health": 2, "task": 3, "stage": 4, "planned_meeting": 5}
    for c in sorted(pl["changes"], key=lambda x: order.get(x.get("what"), 9)):
        try:
            what, status = c.get("what"), c.get("status")
            if what == "touch":
                if status == "add":
                    if not dry_run:
                        _log_call(data_dir, p.person_id, pl["touch"]["at"], pl["touch"]["direction"],
                                  pl["touch"]["purpose"])
                    written += 1
                    saved.append("touch")
                    receipt.append("Logged the call.")
                continue
            if what == "note":
                if status == "add":
                    ok = True
                    if not dry_run:
                        if where["kind"] == "household":
                            _save_household_meeting(data_dir, where, p.person_id, pl, c["text"],
                                                    disposition.get("source"), now)
                        else:
                            ok = _add_lead_note(data_dir, where["id"], "%s %s" % (met_on.isoformat(), c["text"]))
                    if ok:
                        written += 1
                        saved.append("note")
                        receipt.append("Saved the meeting note to %s." % c["where_words"])
                    else:
                        not_saved.append("note")
                        receipt.append("The meeting note couldn't be saved to %s (the row wasn't there to write "
                                       "to). Nothing else was saved for it." % c["where_words"])
                        continue
                else:
                    receipt.append("The note from this meeting was already in %s." % c["where_words"])
                _journal(data_dir, crm, "add_note", p.person_id, mid, now, dry_run, copies)
            elif what == "health":
                if status == "add":
                    if not dry_run:
                        hh = households.load_household(Path(data_dir) / "clients" / where["slug"])
                        block = next(b for b in hh["people"] if _s(b.get("person_id")) == c["person_id"])
                        old = _s(block.get("health_notes"))
                        entry = "%s: %s" % (met_on.isoformat(), c["_text"])
                        households.set_person_field(data_dir, Path(data_dir) / "clients" / where["slug"],
                                                    c["person_id"], "health_notes",
                                                    (old + "; " + entry) if old else entry, today=met_on)
                    written += 1
                    saved.append("health")
                    receipt.append("Kept the health details in %s's private health notes only." % c.get("name", ""))
                elif status == "on_file":
                    receipt.append("Those health details were already in %s's private health notes." % c.get("name", ""))
                else:
                    receipt.append(c["why"])
            elif what == "stage":
                if status == "move":
                    ok = True if dry_run else _set_lead_stage(data_dir, where["id"], c["after"])
                    if ok:
                        written += 1
                        saved.append("stage")
                        receipt.append("Moved %s from %s to %s%s." % (
                            _first(p), (c["before"] or "no stage").replace("_", " "), c["after"].replace("_", " "),
                            " (booked: %s)" % c["booking_ref"] if c.get("booking_ref") else ""))
                        _journal(data_dir, crm, "move_stage", p.person_id, mid, now, dry_run, copies,
                                 receipt=c.get("booking_ref", ""))
                    else:
                        not_saved.append("stage")
                        receipt.append("The stage wasn't changed: their row couldn't be updated.")
                elif status == "same":
                    receipt.append("%s is already at %s." % (_first(p), c["after"].replace("_", " ")))
                else:
                    receipt.append("Stage not changed: %s" % c["why"])
            elif what == "task":
                if status == "add":
                    r = followups.add_task(data_dir, c["text"], person_id=c["person_id"], due=c["due"] or None,
                                           source_event_id=mid, source_skill="meetings",
                                           source_ref=c.get("_source_ref", ""), owner=c["owner"],
                                           channel=c["channel"], purpose=c.get("_purpose", ""),
                                           blocked_reason=c.get("_blocked", ""), also=c.get("_also", False), now=now,
                                           dry_run=dry_run)
                    if r["result"] == "added":
                        written += int(r.get("written") or 0) or (1 if dry_run else 0)
                        saved.append("task")
                        if c.get("kind") == "reminder_to_ask":
                            receipt.append("A reminder to ask, from what's still missing (no day of its own): %s."
                                           % c["text"])
                        else:
                            receipt.append("Next step: %s, %s." % (c["text"], "planned for " + c["due_words"]
                                                                  if c["due"] else c["due_words"]))
                        _journal(data_dir, crm, "add_task", r["task"]["task_id"], mid, now, dry_run, copies)
                    else:
                        receipt.append("Already on file: %s." % c["text"])
                elif status == "on_file":
                    receipt.append("Already on file: %s." % c["text"])
                    _journal(data_dir, crm, "add_task", c["task_id"], mid, now, dry_run, copies)
                elif status == "stopped":
                    receipt.append("Left out (their stop covers it): %s." % c["text"])
            elif what == "planned_meeting" and status == "close":
                r = followups.complete_task(data_dir, c["task_id"], "met: %s" % mid, now=now, dry_run=dry_run)
                if r.get("result") == "completed":
                    written += 1
                    saved.append("planned_meeting")
                    receipt.append("Closed the planned-meeting reminder: the meeting happened.")
        except (OSError, TimeoutError, followups.FollowUpError, households.HouseholdError,
                records.UnreadableFileError, operations.JournalError, ValueError) as exc:
            # One part failing never hides what already landed, or what didn't (OP02).
            not_saved.append(c.get("what") or "part")
            receipt.append("%s couldn't be saved (%s). Everything above this line was saved." % (
                {"touch": "The call", "note": "The note", "health": "The health details", "task": "A next step",
                 "stage": "The stage", "planned_meeting": "The planned-meeting reminder"}.get(c.get("what"), "One part"),
                exc.__class__.__name__ if isinstance(exc, (OSError, TimeoutError)) else str(exc)[:120]))
    out = _public(pl)
    pending = []
    if crm:
        latest = operations.latest_by_operation(data_dir) if not dry_run else {}
        for cp in copies:
            ph = (latest.get(cp["operation_id"]) or {}).get("phase", "local_saved")
            cp["phase"] = ph
            if ph in operations.UNRESOLVED:
                pending.append(cp)
    if written == 0 and not not_saved:
        out["result"] = "already_saved"
        receipt.insert(0, "Everything from this meeting was already on file, so nothing new was added.")
    elif not_saved and written == 0:
        out["result"] = "not_saved"
    elif dry_run:
        out["result"] = "would_save"
    elif not_saved:
        out["result"] = "partly_saved"
    else:
        out["result"] = "saved_here" if crm and any(
            (operations.latest_by_operation(data_dir).get(cp["operation_id"]) or {}).get("phase", "local_saved")
            in operations.UNRESOLVED for cp in copies) else "saved"
    receipt.append("Nothing was sent or booked.")
    if pending:
        receipt.append("Saved here; the CRM copy is still to do (%d)." % len(pending))
    out.update(written=written, saved=saved, not_saved=not_saved, receipt=receipt, crm_copies=copies,
               crm_pending=pending, partial=bool(pending) or bool(not_saved), dry_run=dry_run)
    return out


# ---------------------------------------------------------------- a lead's prep sheet


def lead_prep(data_dir, person_id=None, phone=None, email=None, name=None,
              now: Optional[datetime] = None) -> Dict[str, object]:
    """A short prep sheet for a call with a lead: who, where they came from, consent as the check reads it,
    the last few touches, open next steps and what's still unknown. Notes stay out (free text can hold
    anything); nothing private is in a lead row by design."""
    p = followups.find_person(data_dir, person_id, phone, email, name)
    where = _record_of(p)
    if where["kind"] == "household":
        raise MeetingError("They're a client: use the household prep sheet.")
    row = _lead_row(data_dir, where.get("id", p.person_id)) if where["kind"] == "lead" else {}
    consent = {}
    for ch in records.CHANNELS:
        st = records.opt_out_status(data_dir, ch, person=p)
        c = records.consent_for(data_dir, p, ch)
        consent[ch] = "stopped" if st.get("marketing") else (c.get("status") or "unknown")
    zone = records._zone(records.agent_zone_name(data_dir))
    touches = []
    try:
        found = records.touches_for(data_dir, person=p, direction=None)
    except records.UnreadableFileError:
        found = []
    for ts, t in found[-3:][::-1]:
        local = ts.astimezone(zone) if zone is not None else ts
        touches.append({"when": followups.weekday_words(local.date()), "channel": t.get("channel") or "",
                        "direction": (t.get("direction") or "out").strip().lower() or "out"})
    unknown = []
    if not row.get("product_interest"):
        unknown.append("what they're looking for")
    if not row.get("state"):
        unknown.append("which state they live in (it decides the license and the rules)")
    if all(v in ("unknown", "") for k, v in consent.items() if k in ("sms", "call")):
        unknown.append("how they'd like to be reached (no yes for texts or calls on file)")
    return {"person": {"person_id": p.person_id, "name": p.name}, "status": row.get("status") or "",
            "came_from": row.get("source") or "", "since": row.get("date_in") or "",
            "state": row.get("state") or "", "looking_for": row.get("product_interest") or "",
            "consent": consent, "recent_touches": touches, "open_tasks": _live_texts(data_dir, p.person_id),
            "open_questions": unknown,
            "left_out": "Their notes stay out of the prep sheet; ask for them by name if you need them."}


def scan(text: str) -> Dict[str, object]:
    """Health details and private numbers in some words (a note, a draft, a pasted transcript line)."""
    from .compliance import content
    t = str(text or "")
    hits = []
    for f in content.scan_health(t, "sms"):
        hits.append({"kind": "health", "found": f.get("found") or "", "message": f.get("message") or ""})
    m = followups._EXTRA_HEALTH.search(t)
    if m and not any(h["kind"] == "health" for h in hits):
        hits.append({"kind": "health", "found": m.group(0), "message": "This has a health detail in it."})
    _fixed, found = content.scan_sensitive(t, "sms")
    for f in found:
        if f.get("severity") in ("blocked", "fixed"):
            hits.append({"kind": "number", "found": "", "message": f.get("message") or ""})
    return {"clean": not hits, "hits": hits}
