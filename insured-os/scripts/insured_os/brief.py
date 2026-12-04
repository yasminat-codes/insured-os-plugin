"""The daily brief (daily-brief skill): the morning list, the end-of-day wrap, the week's numbers and income
goal math, all read from the agent's own records.

What it reads (it never invents a person, an appointment, a case or a number):
- follow-up's task queue (`followups.queue`, tasks.csv plus lead next steps) and drafts (`drafts.list_drafts`),
  the operations journal (`operations.pending`), the touch log, leads, households and the stop and consent logs.
- Case files in cases/<case_id>.md (the format in templates/case.md), recruits in recruits/<name>.md, and the
  money files in money/*.csv (data model, version 2). Each is read through a small adapter that says
  "not set up yet" when the folder or file isn't there, and "can't read it" when it's there but broken. A
  source that's missing is never read as empty or zero.

What it writes:
- Compliance-log lines, through the compliance engine itself (check_outgoing), for every person and channel a
  line of the morning list names, when that touch happens today. Touches planned for a later day, approved
  birthday templates and anything under --dry-run are checked as dry runs, which write nothing.
- With mark_reminder, today's date in skill-state/daily-brief/setup-reminder.txt (the once-a-day setup line).
- With save, the wrap or the week as a report in reports/daily/ or reports/weekly/, and the income goal
  inputs in skill-state/daily-brief/income-goal.json (the agent's own numbers, no client data).
Nothing is sent, booked or scheduled. Standard library only.
"""

import csv
import io
import json
import math
import re
from datetime import date, datetime, time, timedelta, timezone
from html import escape
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import care as client_care
from . import cases as case_records
from . import drafts, followups, identity, operations, paths, records, recruits

STATE = Path("skill-state") / "daily-brief"
REMINDER_FILE = STATE / "setup-reminder.txt"
GOAL_FILE = STATE / "income-goal.json"
TOP_MAX = 12
TOP_WORDS = 250
UPCOMING_DAYS = 7
REVIEW_DAYS = 7
SALES_TASK_PURPOSES = ("", "sales", "follow_up", "marketing")
# Skills whose tasks are about an existing client, so a blank purpose on them is service, never marketing.
CLIENT_SKILLS = ("case-tracker", "client-care", "welcome", "meetings", "client-profiles")
_WORD_NUM = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
             "eight": 8, "nine": 9, "ten": 10}
_EXPECT = re.compile(r"decision\s+(?:is\s+)?expected\s+(?:in\s+)?(?:about\s+|around\s+|roughly\s+)?"
                     r"(\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten)\s+(day|week)s?", re.I)
_EXPECT_DATE = re.compile(r"decision\s+(?:is\s+)?expected\s+(?:by|on|around)?\s*(\d{4}-\d\d-\d\d)", re.I)
_UPDATE = re.compile(r"^\s*[-*]\s*(\d{4}-\d\d-\d\d)\s*[:\-]\s*(.*)$")
CHANNEL_WORDS = {"sms": "text", "call": "call", "email": "email", "whatsapp": "WhatsApp", "voicemail": "voicemail"}
SEND_TOOL_WORDS = {"sms": "your texting tool's", "email": "your email tool's", "whatsapp": "WhatsApp's own"}


def unclear_send_line(to, channel) -> str:
    """One named line for a send whose result is unclear. It is never folded into a count: the agent has to
    check before anything goes to this person again."""
    ch = str(channel or "").strip().lower()
    what = CHANNEL_WORDS.get(ch, "message")
    tool = SEND_TOOL_WORDS.get(ch, "the sending tool's")
    return ("%s: your %s may or may not have gone out; check %s history before anything goes out again."
            % (to or "Someone", what, tool))


class BriefError(ValueError):
    """Something the brief won't do, in plain words."""


# ---------------------------------------------------------------- time


def clock(data_dir, today=None, now=None) -> Tuple[date, datetime]:
    """(today in the agent's zone, now as aware UTC). `now` is ISO text or a datetime; `today` a date or text."""
    zone = records._zone(records.agent_zone_name(data_dir))
    moment = records.parse_now(now, zone) if now else None
    if today and not moment:
        d = followups._day(today)
        if d is None:
            raise BriefError("I can't read the date %r. Use a date like 2026-11-16." % today)
        # Nine in the morning in the agent's zone, so hours checks read as a normal working morning.
        local = datetime.combine(d, time(9, 0))
        moment = records.to_instant(local.isoformat(), zone)
    moment = moment or datetime.now(timezone.utc)
    t = followups.today_for(data_dir, today, moment)
    return t, moment


def _n(count: int, one: str, many: str = "") -> str:
    return "%d %s" % (count, one if count == 1 else (many or one + "s"))


def words(d: Optional[date]) -> str:
    return followups.weekday_words(d)


def _local_day(value, zone) -> Optional[date]:
    inst = records.to_instant(value, zone)
    if inst is None:
        return None
    try:
        return inst.astimezone(zone).date() if zone is not None else inst.astimezone().date()
    except (OSError, OverflowError, ValueError):
        return inst.date()


# ---------------------------------------------------------------- source adapters


def _source(state: str, words_: str, count: int = 0, latest: str = "") -> Dict[str, object]:
    return {"state": state, "say": words_, "count": count, "latest": latest}


def read_cases(data_dir, today: date) -> Dict[str, object]:
    """Open cases from cases/*.md. Never raises: a broken file is listed as unreadable, a missing folder is
    "not set up yet"."""
    folder = Path(data_dir) / "cases"
    if not folder.is_dir():
        return {"source": _source("not_set_up", "No case files yet."), "cases": [], "closed": 0}
    out, unreadable, closed, latest = [], [], 0, ""
    stale = case_records.stale_days(data_dir)
    for case_id in case_records.list_case_ids(data_dir):
        try:
            parsed = case_records.read_case(data_dir, case_id)
            case = _case_view(data_dir, parsed, today, stale)
        except (OSError, ValueError, records.UnreadableFileError):
            unreadable.append(case_id)
            continue
        latest = max(latest, case.get("latest") or "")
        if case["status"] not in case_records.OPEN_STATUSES + ("unknown",):
            closed += 1
            continue
        out.append(case)
    state = "unreadable" if unreadable and not out else ("ok" if out or closed else "empty")
    say = "%d open case%s" % (len(out), "" if len(out) == 1 else "s")
    if unreadable:
        say += "; I couldn't read %d case file%s" % (len(unreadable), "" if len(unreadable) == 1 else "s")
    src = _source(state, say, len(out), latest)
    src["unreadable"] = unreadable
    out.sort(key=lambda c: (c.get("touch_day") or "9999", c["case_id"]))
    return {"source": src, "cases": out, "closed": closed}


def _case_view(data_dir, parsed: Dict[str, object], today: date, stale: int) -> Dict[str, object]:
    fm = parsed["front"]
    summary = case_records.case_summary(data_dir, parsed, today, stale)
    cid = summary["case_id"]
    status = summary["status"] or "unknown"
    submitted = followups._day(fm.get("submitted"))
    last_update = followups._day(fm.get("last_client_update"))
    reqs = []
    for requirement in summary["open_requirements"]:
        due = followups._day(requirement["due"])
        label = requirement["label"]
        reqs.append({"item": "other requirement" if _private(label) else label,
                     "due": due.isoformat() if due else "", "due_words": words(due),
                     "overdue": bool(due and due < today), "owner": requirement["owner_words"]})
    updates = [(followups._day(m[1]), m[2]) for line in parsed["updates"] if (m := _UPDATE.match(line))]
    expected, expected_from = None, ""
    fm_exp = followups._day(fm.get("decision_expected"))
    if fm_exp:
        expected, expected_from = fm_exp, "the case file"
    else:
        for d, text in updates:
            m = _EXPECT_DATE.search(text or "")
            if m and followups._day(m.group(1)):
                expected, expected_from = followups._day(m.group(1)), "your note on %s" % words(d)
                continue
            m = _EXPECT.search(text or "")
            if m and d:
                tok = m.group(1).lower()
                n = int(tok) if tok.isdigit() else _WORD_NUM.get(tok, 0)
                span = timedelta(days=n) if m.group(2).lower() == "day" else timedelta(weeks=n)
                expected, expected_from = d + span, "your note on %s" % words(d)
    latest = max([x.isoformat() for x, _ in updates if x] + [last_update.isoformat() if last_update else ""])
    waiting_decision = status in case_records.WAITING_STATUSES
    conflict = bool(str(fm.get("status_conflict") or "").strip())
    touch_day, why = None, ""
    due_soon = [r for r in reqs if r["due"] and r["due"] <= (today + timedelta(days=UPCOMING_DAYS)).isoformat()]
    if status == "unknown" or conflict:
        pass  # no touch from a status that isn't on file or that two sources disagree on
    elif waiting_decision and expected and expected <= today:
        touch_day, why = today, "decision expected about now (from %s)" % expected_from
    elif due_soon:
        r = sorted(due_soon, key=lambda x: x["due"])[0]
        touch_day = today
        why = "%s %s %s" % (r["item"], "was due" if r["overdue"] else "due", r["due_words"])
    elif status in ("approved", "approved_other"):
        touch_day, why = today, "approved on file: plan delivery"
    return {"case_id": cid, "household_id": str(fm.get("household_id") or "").strip(),
            "person_id": str(fm.get("person_id") or "").strip(), "status_conflict": conflict,
            "status_words": "status not on file" if status == "unknown" else summary["status_words"],
            "flags": [f for f in summary["flags"] if f != "status not set"], "attention": summary["attention"],
            "policy_id": str(fm.get("policy_id") or "").strip(), "status": status,
            "submitted": submitted.isoformat() if submitted else "",
            "days_pending": (today - submitted).days if submitted else None,
            "last_client_update": last_update.isoformat() if last_update else "",
            "days_since_update": (today - last_update).days if last_update else None,
            "open_requirements": reqs, "decision_expected": expected.isoformat() if expected else "",
            "decision_expected_from": expected_from, "waiting_on_decision": waiting_decision,
            "touch_day": touch_day.isoformat() if touch_day else "", "why": why, "latest": latest}


def _private(text: str) -> bool:
    t = str(text or "").strip().lower()
    return t.startswith("private") or bool(followups.body_health_hit(t))


def read_recruits(data_dir, today: date) -> Dict[str, object]:
    """Read the shared tracker and show stage and planned actions without naming a contact channel."""
    if not (Path(data_dir) / recruits.FOLDER).is_dir():
        return {"source": _source("not_set_up", "No recruit tracker yet."), "recruits": []}
    unreadable = []
    out, latest = [], ""
    for record in recruits.all_recruits(data_dir, unreadable):
        stage = record["stage"]
        if stage == "inactive":
            continue
        planned = followups._day(record.get("next_step_date"))
        exam = followups._day(record.get("exam_date"))
        step = " ".join(str(record.get("next_step") or "").split())
        latest = max(latest, str(record.get("updated") or "")[:10])
        out.append({"name": record["name"], "person_id": record["person_id"], "stage": stage,
                    "stage_words": recruits.STAGE_WORDS.get(stage, "stage not on file"),
                    "next_step": "" if _private(step) else step, "next_words": words(planned),
                    "next_due": bool(planned and planned <= today), "overdue": bool(planned and planned < today),
                    "exam_words": words(exam), "exam_this_week": bool(exam and today <= exam <= today + timedelta(days=UPCOMING_DAYS))})
    say = "%d recruit%s" % (len(out), "" if len(out) == 1 else "s")
    if unreadable:
        say += "; I couldn't read %d recruit note%s" % (len(unreadable), "" if len(unreadable) == 1 else "s")
    src = _source("ok" if out else ("unreadable" if unreadable else "empty"), say, len(out), latest)
    src["unreadable"] = unreadable
    return {"source": src, "recruits": out}


def _money_rows(data_dir, name: str) -> Optional[List[Dict[str, str]]]:
    p = Path(data_dir) / "money" / name
    if not p.is_file():
        return None
    return records.read_csv(p)


def _amount(value) -> Optional[float]:
    text = str(value or "").replace("$", "").replace(",", "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


# ---------------------------------------------------------------- people and checks


def _person(data_dir, pid: str) -> identity.Person:
    return identity.resolve(data_dir, person_id=pid)


def _consent_yes(p: identity.Person, ch: str) -> bool:
    c = (p.consent or {}).get("call" if ch == "voicemail" else ch) or {}
    return str(c.get("status") or "").strip().lower() == "yes"


def _pick_channel(data_dir, p: identity.Person, purpose: str, preferred: str = "") -> str:
    """The one channel a line names for this person: the household's preferred channel when they agreed to
    it, else a call, an email or a text they agreed to, else a call they dial by hand (the check decides).
    A channel their stop covers is never picked."""
    order = []
    if preferred in records.CHANNELS:
        order.append(preferred)
    order += [c for c in ("call", "email", "sms") if c not in order]
    for ch in order:
        if _consent_yes(p, ch) and not followups.stop_state(data_dir, p.person_id, ch, purpose)["stopped"]:
            return ch
    if not followups.stop_state(data_dir, p.person_id, "call", purpose)["stopped"]:
        return "call"
    return ""


def _cap_words(data_dir, p: identity.Person, purpose: str, moment: datetime) -> str:
    """'1 of 3 sales touches used in the last 24 hours' for a state with a call cap, else ''."""
    from .compliance import engine, rules as rules_mod
    if not engine.is_sales_purpose(purpose):
        return ""
    try:
        rules = rules_mod.load_rules(data_dir)
        sr = rules_mod.state_rule(rules, rules_mod.norm_state(p.state or ""))
    except Exception:  # noqa: BLE001  the check itself still counts the cap
        return ""
    cap = sr.get("max_sales_calls_24h")
    if not cap:
        return ""
    chans = [str(c).lower() for c in (sr.get("cap_channels") or ["call", "sms", "voicemail"])]
    try:
        found = records.touches_for(data_dir, person=p.person_id, channels=chans + ["text"],
                                    since=moment - timedelta(hours=24), purpose_ok=engine.is_sales_purpose)
    except records.UnreadableFileError:
        return "I can't read your touch log to count the %s-touch limit" % cap
    return "%d of %d sales touches used in the last 24 hours" % (len(found), int(cap))


_EARLIEST = re.compile(r"^\w{3}\s+(\d{4}-\d\d-\d\d)\s+(.+)$")


def _when_words(earliest: str, today: date) -> Tuple[str, Optional[date]]:
    """'8 am' (today) or 'Tue 11/17 8 am' from the engine's earliest_ok words ("Mon 2026-11-16 8 am")."""
    m = _EARLIEST.match(str(earliest or "").strip())
    if not m:
        return str(earliest or ""), None
    d = followups._day(m.group(1))
    return (m.group(2) if d == today else "%s %s" % (words(d), m.group(2))), d


def _logged_today(data_dir, person_id: str, channel: str, result: str, today: date) -> str:
    """The time of a real check already logged today for this person and channel with the same result, or ''.
    A second brief the same day reuses it instead of adding the same line again."""
    try:
        rows = records.read_csv(Path(data_dir) / "logs" / "compliance-log.csv")
    except Exception:  # noqa: BLE001  can't tell: run the check and log it
        return ""
    zone = records._zone(records.agent_zone_name(data_dir))
    for r in reversed(rows):
        if (r.get("item_ref") or "").strip() != person_id or (r.get("item_type") or "").strip() != channel:
            continue
        if (r.get("result") or "").strip() != result:
            continue
        when = (r.get("checked_for") or "").strip() or (r.get("timestamp") or "").strip()
        if _local_day(when, zone) == today:
            return (r.get("timestamp") or "").strip() or "earlier today"
    return ""


def run_check(data_dir, p: identity.Person, channel: str, purpose: str, day: date, today: date,
              moment: datetime, dry_run: bool, template: Optional[Dict[str, str]] = None) -> Dict[str, object]:
    """One compliance check for one person on one channel, through the engine compliance-guard runs.
    A touch today is checked first as a dry run for now. Inside their hours it's then checked for real and
    logged (once a day per person and channel: a second brief reuses the line). Before their hours it stays a
    dry run and the line says the time it can go; after their hours it moves to the next day it can go. A later
    day is a dry run for 10 am that day."""
    from .compliance import engine
    item: Dict[str, object] = {"item_type": channel, "purpose": purpose, "recipient": {"person_id": p.person_id}}
    later = day > today
    dry = bool(dry_run or later or template)
    if later:
        item["send_at"] = "%sT10:00:00" % day.isoformat()
    if template:
        item.update({"text": template["text"], "template_id": template["template_id"], "automated": True})
    res = engine.check_outgoing(dict(item), data_dir, now=moment, dry_run=True)
    codes = [r.get("code") for r in res.get("reasons") or []]
    window = res.get("send_window") or {}
    goes_at, goes_day = "", None
    if not later and "OUTSIDE_HOURS" in codes:
        dry = True  # never log a check for a time it can't go
        if window.get("earliest_ok"):
            goes_at, goes_day = _when_words(window["earliest_ok"], today)
    reused = ""
    if not dry:
        reused = _logged_today(data_dir, p.person_id, channel, str(res.get("result") or ""), today)
        if not reused:
            res = engine.check_outgoing(dict(item), data_dir, now=moment, dry_run=False)
            codes = [r.get("code") for r in res.get("reasons") or []]
            window = res.get("send_window") or {}
    blocked = [r for r in res.get("reasons") or [] if r.get("severity") == "blocked"]
    warns = [r for r in res.get("reasons") or [] if r.get("severity") == "warn"]
    out = {"person_id": p.person_id, "name": p.name, "channel": channel, "purpose": purpose,
           "day": day.isoformat(), "day_words": words(day), "result": res.get("result"),
           "logged": not dry, "check_ref": ("logged earlier today (%s)" % reused) if reused else
           (res.get("check_ref") or ("dry run" if dry else "")),
           "codes": codes,
           "reason": (blocked or warns or [{}])[0].get("message", ""),
           "hours": window.get("allowed_today") or "", "earliest": window.get("earliest_ok") or ""}
    if goes_at:
        out["goes_at"] = goes_at
        out["moved_to"] = goes_day.isoformat() if goes_day and goes_day > today else ""
    if template:
        out["template_id"] = template["template_id"]
        out["automated"] = True
        if "auto_send_ok" in res:
            out["auto_send_ok"] = bool(res.get("auto_send_ok"))
    out["words"] = _check_words(out)
    return out


def _is_held(c: Dict[str, object]) -> bool:
    """A sales line the check stopped (anything but the hours), or one into a state the agent isn't licensed
    in, even when the check only warned: it goes in the held list, never the call list."""
    codes = c.get("codes") or []
    if "NOT_LICENSED_IN_STATE" in codes:
        return True
    return c.get("result") == "blocked" and codes != ["OUTSIDE_HOURS"]


def _check_words(c: Dict[str, object]) -> str:
    r = c.get("result")
    codes = c.get("codes") or []
    if c.get("goes_at") and (r != "blocked" or codes == ["OUTSIDE_HOURS"]):
        # Before or after their hours: never "clear" for now; say when it can go.
        return ("too late today; from %s their time" if c.get("moved_to") else "from %s their time") % c["goes_at"]
    if r == "pass":
        return "template cleared" if c.get("template_id") else "clear"
    if r == "fixed":
        return "needs a look before it can go on its own" if c.get("template_id") else "clear"
    if r == "warn":
        return "clear, one note: %s" % _short(c.get("reason"), 60)
    codes = c.get("codes") or []
    if codes == ["OUTSIDE_HOURS"] and c.get("earliest"):
        return "held until %s their time" % c["earliest"]
    return "held: %s" % _short(c.get("reason"))


def _short(text, limit: int = 90) -> str:
    """The first sentence, cut at a word when it's long (never mid-word)."""
    t = " ".join(str(text or "").split())
    first = re.split(r"(?<=[.!?])\s", t)[0].rstrip(".")
    if len(first) <= limit:
        return first
    cut = first[:limit].rsplit(" ", 1)[0].rstrip(",;:")
    return cut + "..."


# ---------------------------------------------------------------- the morning brief


def _households(data_dir) -> List[Dict[str, object]]:
    from . import households
    out = []
    for h in households.list_households(data_dir):
        try:
            out.append(households.load_household(Path(data_dir) / "clients" / h["slug"]))
        except Exception:  # noqa: BLE001  a broken household is reported by the people tool, not hidden here
            continue
    return out


def _next_birthday(bday: Optional[date], today: date) -> Optional[date]:
    if bday is None:
        return None
    for year in (today.year, today.year + 1):
        try:
            d = bday.replace(year=year)
        except ValueError:
            d = date(year, 2, 28)
        if d >= today:
            return d
    return None


def _template_for(data_dir, purpose: str, channel: str) -> Optional[Dict[str, str]]:
    from .compliance import rules as rules_mod
    rows = rules_mod.approved_templates(data_dir) or []
    for r in rows:
        if str(r.get("purpose") or "").strip().lower() == purpose and \
                str(r.get("channel") or "").strip().lower() in (channel, CHANNEL_WORDS.get(channel, ""), "any"):
            text = str(r.get("text") or "").strip()
            if text:
                return {"template_id": str(r.get("template_id") or "").strip(), "text": text}
    return None


def _first(p: identity.Person) -> str:
    return followups.first_name(p) or (p.name or "").split(" ")[0]


def _touch(data_dir, p, purpose, day, today, moment, dry_run, preferred="", template_purpose=""):
    ch = _pick_channel(data_dir, p, purpose, preferred)
    if not ch:
        return None
    tpl = None
    if template_purpose:
        tpl = _template_for(data_dir, template_purpose, ch)
        if tpl:
            tpl = dict(tpl, text=client_care.fill_template(tpl["text"], _first(p)))
    chk = run_check(data_dir, p, ch, template_purpose or purpose, day, today, moment, dry_run, tpl)
    chk["cap"] = _cap_words(data_dir, p, purpose, moment) if ch in ("call", "sms") else ""
    return chk


def _touch_words(t: Dict[str, object]) -> str:
    who = _first_word(t.get("name"))
    s = "%s %s (%s)" % (who, CHANNEL_WORDS.get(t["channel"], t["channel"]), t["words"])
    return s


def _first_word(name) -> str:
    return str(name or "").split(" ")[0]


def _wc(lines: List[str]) -> int:
    return sum(len(str(x).split()) for x in lines)


def _family_name(h: Dict[str, object], data_dir) -> str:
    """'Johnsons' from the primary person's last name; the household name as written when there's none."""
    fm = h["household"]
    pid = str(fm.get("primary_person_id") or "").strip()
    last = ""
    for raw in h.get("people") or []:
        if str(raw.get("person_id") or "").strip() == pid:
            last = str(raw.get("last_name") or "").strip() or str(raw.get("name") or "").strip().split(" ")[-1]
    if not last and pid:
        try:
            p = _person(data_dir, pid)
            last = (p.name or "").strip().split(" ")[-1] if p.found else ""
        except Exception:  # noqa: BLE001
            last = ""
    if last:
        return last + ("es" if last.endswith(("s", "x", "z", "ch", "sh")) else "s")
    name = str(fm.get("name") or "").strip()
    return re.sub(r"\s+household$", "", name, flags=re.I) or "A household"


def _agent_task_item(q: Dict[str, object], p: identity.Person, bucket: str) -> Dict[str, object]:
    """A task that's the agent's own to-do (no channel in it): no check, no channel, no person-facing words."""
    text = " ".join(str(q.get("text") or "").split()).rstrip(".")
    when = {"overdue": "overdue since %s" % q.get("due_words"), "due_today": "due today",
            "upcoming": "due %s" % q.get("due_words")}.get(bucket, "")
    line = "You: %s%s, %s." % (text[:1].lower() + text[1:] if text else "a task",
                               "" if (p.name or "").split(" ")[0].lower() in text.lower() else
                               " (for %s)" % (p.name or q.get("person_id")), when)
    return {"section": "calls", "kind": "agent_task", "who": "You", "person_id": q.get("person_id") or "",
            "state": bucket, "what": text, "due": q.get("due") or "", "due_words": q.get("due_words") or "",
            "task_id": q.get("task_id") or "", "source": q.get("source") or "", "owner": q.get("owner") or "agent",
            "touches": [], "line": line}


def _names_stopped_channel(data_dir, task: Dict[str, object]) -> bool:
    pid = str(task.get("person_id") or "")
    if not pid:
        return False
    chans = [followups._norm_channel(task.get("channel"))] + records.next_step_channels(task.get("text"))
    for ch in chans:
        ch = "call" if ch == "voicemail" else ch
        if ch in records.CHANNELS and followups.stop_state(data_dir, pid, ch, str(task.get("purpose") or ""))["stopped"]:
            return True
    return False


def _source_lines(sources: Dict[str, object]) -> List[str]:
    """One detail line per source that can't be read, with what it means. 'Not set up yet' is said only for the
    payment records, where it changes what the agent should believe."""
    out = []
    names = {"cases": "your case files", "tasks": "your follow-ups", "care_feed": "your payment and lapse records",
             "recruits": "your recruit tracker", "drafts": "your drafts"}
    for k, src in sources.items():
        if not isinstance(src, dict):
            continue
        if src.get("state") == "unreadable" or (src.get("unreadable") and k in names):
            out.append("I couldn't read part of %s, so this list may be missing something there." % names.get(k, k))
        elif k == "care_feed" and src.get("state") == "not_set_up":
            out.append(src.get("say") or "")
    return [x for x in out if x]


def morning(data_dir, today=None, now=None, dry_run: bool = False, mark_reminder: bool = True,
            horizon_days: int = UPCOMING_DAYS) -> Dict[str, object]:
    """The morning brief: pending cases, then calls, then birthdays and reviews, then one line on drafts and
    unfinished copies. Every person and channel a line names has its own check."""
    t, moment = clock(data_dir, today, now)
    sources: Dict[str, object] = {}
    items: List[Dict[str, object]] = []
    held: List[Dict[str, object]] = []
    checks: List[Dict[str, object]] = []
    named: set = set()
    stopped_extra = 0
    notes: List[str] = []

    def add_checks(item, touches):
        live = [x for x in touches if x]
        for x in live:
            checks.append(x)
        item["touches"] = live
        return live

    # 1. Pending cases.
    try:
        cases = read_cases(data_dir, t)
    except Exception:  # noqa: BLE001  a broken source is named, never a crash
        cases = {"source": _source("unreadable", "I couldn't read your case files."), "cases": [], "closed": 0}
    sources["cases"] = cases["source"]
    hh_by_id = {}
    try:
        hhs = _households(data_dir)
    except records.UnreadableFileError:
        hhs = []
    for h in hhs:
        hid = str(h["household"].get("household_id") or "").strip()
        if hid:
            hh_by_id[hid] = h
    for c in cases["cases"]:
        h = hh_by_id.get(c["household_id"])
        pids = []
        if c.get("person_id"):
            # The case tracker names who gets client updates; only they are reached.
            pids = [c["person_id"]]
        elif h:
            pol = next((x for x in h["policies"] if str(x.get("policy_id") or "").strip() == c["policy_id"]), None)
            if pol:
                pids = [str(pol.get(k) or "").strip() for k in ("owner_person_id", "insured_person_id")]
            if not any(pids):
                pids = [str(h["household"].get("primary_person_id") or "").strip()]
        pids = [x for i, x in enumerate(pids) if x and x not in pids[:i]]
        family = _family_name(h, data_dir) if h else c["case_id"]
        item = {"section": "cases", "kind": "case", "case_id": c["case_id"], "who": family,
                "state": "due_today" if c["touch_day"] else "pending", "why": c["why"],
                "waiting_on_decision": c["waiting_on_decision"] and "decision" in c["why"],
                "days_pending": c["days_pending"], "source": "case file %s" % c["case_id"], "owner": "you"}
        if c["touch_day"]:
            pref = str(h["household"].get("preferred_channel") or "").strip().lower() if h else ""
            touches = []
            for pid in pids:
                p = _person(data_dir, pid)
                if not p.found:
                    continue
                touches.append(_touch(data_dir, p, "service", t, t, moment, dry_run, preferred=pref))
                named.add(pid)
            add_checks(item, touches)
            if not item["touches"]:
                if not h and not c.get("person_id"):
                    item["why"] += "; I can't find the household for this case, so nobody is named to reach"
                elif not pids:
                    item["why"] += "; nobody on the household is named to reach"
                else:
                    item["why"] += "; no channel on file they agreed to that isn't stopped"
        else:
            item["touches"] = []
        item["line"] = _case_line(item)
        items.append(item)

    # 2. Calls: follow-ups overdue and due today, then new leads, then coming up.
    try:
        qv = followups.queue(data_dir, today=t, horizon_days=horizon_days, now=moment)
        sources["tasks"] = _source("ok", "follow-up list read")
    except records.UnreadableFileError as exc:
        qv = {k: [] for k in ("overdue", "due_today", "upcoming", "waiting", "snoozed", "blocked", "stopped")}
        qv["drafts"] = {}
        sources["tasks"] = _source("unreadable", "I couldn't read your follow-ups: %s" % exc)
    lead_rows = _lead_rows(data_dir)
    for bucket in ("overdue", "due_today", "upcoming"):
        for q in qv.get(bucket) or []:
            pid = q.get("person_id") or ""
            if not pid:
                continue
            p = _person(data_dir, pid)
            if not p.found:
                continue
            ch, purpose = _task_channel(q, lead_rows.get(pid))
            day = followups._day(q.get("due")) or t
            if bucket == "overdue":
                day = t
            if not ch and not q.get("from_record"):
                # Nothing in the task says to reach this person: it's the agent's own to-do (check a portal,
                # request paperwork). No channel, no check, no person-facing words.
                items.append(_agent_task_item(q, p, bucket))
                continue
            item = {"section": "calls", "kind": "follow_up", "who": p.name or pid, "person_id": pid,
                    "state": bucket, "what": _task_what(q), "due": q.get("due") or "",
                    "due_words": q.get("due_words") or "", "late_days": q.get("late_days"),
                    "missed_words": q.get("missed_words") or [], "from_record": bool(q.get("from_record")),
                    "task_id": q.get("task_id") or "", "source": q.get("source") or "", "owner": q.get("owner") or "you"}
            if not ch:
                ch = _pick_channel(data_dir, p, purpose)
            if not ch or followups.stop_state(data_dir, pid, ch, purpose)["stopped"]:
                stopped_extra += 1
                continue
            chk = run_check(data_dir, p, ch, purpose, day, t, moment, dry_run)
            chk["cap"] = _cap_words(data_dir, p, purpose, moment) if ch in ("call", "sms") else ""
            named.add(pid)
            if _is_held(chk):
                checks.append(chk)
                item.update({"touches": [], "held_reason": _short(chk["reason"]), "state": "held"})
                item["line"] = "%s: %s, held: %s." % (item["who"], item["what"], item["held_reason"])
                held.append(item)
                continue
            add_checks(item, [chk])
            item["line"] = _call_line(item)
            items.append(item)
    for pid, row in lead_rows.items():
        if pid in named or (row.get("status") or "").strip().lower() != "new" or (row.get("next_step") or "").strip():
            continue
        p = _person(data_dir, pid)
        if not p.found:
            continue
        ch = _pick_channel(data_dir, p, "marketing", "call")
        if not ch:
            continue
        chk = run_check(data_dir, p, ch, "marketing", t, t, moment, dry_run)
        named.add(pid)
        item = {"section": "calls", "kind": "new_lead", "who": p.name, "person_id": pid, "state": "new",
                "what": "new lead, first touch", "source": "lead record", "owner": "you"}
        if _is_held(chk):
            checks.append(chk)
            item.update({"touches": [], "held_reason": _short(chk["reason"]), "state": "held"})
            item["line"] = "%s: %s, held: %s." % (item["who"], item["what"], item["held_reason"])
            held.append(item)
            continue
        add_checks(item, [chk])
        item["line"] = _call_line(item)
        items.append(item)

    # 3. Birthdays, reviews and recorded lapses this week.
    end = t + timedelta(days=REVIEW_DAYS - 1)
    for h in hhs:
        fm = h["household"]
        pref = str(fm.get("preferred_channel") or "").strip().lower()
        for raw in h["people"]:
            pid = str(raw.get("person_id") or "").strip()
            nb = _next_birthday(followups._day(raw.get("birthday")), t)
            if not pid or not nb or nb > end:
                continue
            p = _person(data_dir, pid)
            if not p.found:
                continue
            item = {"section": "care", "kind": "birthday", "who": p.name, "person_id": pid, "state": "upcoming",
                    "due": nb.isoformat(), "due_words": words(nb), "source": "household record", "owner": "you"}
            touch = _touch(data_dir, p, "reminder", nb, t, moment, dry_run, preferred=pref,
                           template_purpose="birthday")
            if touch is None:
                continue
            add_checks(item, [touch])
            item["line"] = "%s: birthday %s. %s." % (p.name, "today" if nb == t else words(nb),
                                                       _birthday_words(touch))
            items.append(item)
        review = followups._day(fm.get("next_review"))
        if review and review <= end:
            pid = str(fm.get("primary_person_id") or "").strip()
            p = _person(data_dir, pid) if pid else None
            if p is not None and p.found:
                day = max(review, t)
                item = {"section": "care", "kind": "review", "who": p.name, "person_id": pid,
                        "state": "overdue" if review < t else ("due_today" if review == t else "upcoming"),
                        "due": review.isoformat(), "due_words": words(review), "source": "household record",
                        "owner": "you"}
                touch = _touch(data_dir, p, "service", day, t, moment, dry_run, preferred="call")
                if touch:
                    add_checks(item, [touch])
                    item["line"] = "%s: annual review %s %s. %s." % (
                        p.name, "was due" if review < t else "due", words(review), _touch_words(touch))
                    items.append(item)

    try:
        payment = client_care.payment_watch(data_dir, t)
        has_feed = client_care.events_path(data_dir).is_file()
        sources["care_feed"] = _source("ok" if has_feed else "not_set_up",
                                       payment["say"] if has_feed else "No payment or lapse records yet.")
        for concern in payment["concerns"]:
            notes.append("Payment: " + concern["say"])
        for check in payment["checks"]:
            if check["due"] <= t.isoformat():
                notes.append("Payment check for %s: %s. Verify with the carrier." %
                             (check["client"] or "a client", check["why"]))
        for closed in payment["lapsed_on_record"]:
            notes.append("%s: %s (from the client record)." % (closed["client"] or "A client", closed["what"]))
    except (OSError, ValueError, records.UnreadableFileError):
        sources["care_feed"] = _source("unreadable", "I couldn't read your payment and lapse records.")
    try:
        rec = read_recruits(data_dir, t)
    except Exception:  # noqa: BLE001
        rec = {"source": _source("unreadable", "I couldn't read your recruit tracker."), "recruits": []}
    sources["recruits"] = rec["source"]

    # 4. Drafts, unfinished copies, blocked work.
    try:
        dl = drafts.list_drafts(data_dir, now=moment, today=t)
    except Exception:  # noqa: BLE001
        dl = []
        sources["drafts"] = _source("unreadable", "I couldn't read your drafts.")
    dsum = _draft_summary(dl)
    try:
        ops = operations.pending(data_dir)
    except Exception:  # noqa: BLE001  a damaged journal is named, never read as "all copied"
        ops = None
    for o in ops or []:
        try:
            tp = _person(data_dir, str(o.get("target") or ""))
            o["name"] = tp.name if tp.found else ""
        except Exception:  # noqa: BLE001
            o["name"] = ""
    blocked = [dict(b, line="%s: %s (%s)" % (b.get("name") or b.get("person_id"), b.get("text"), b.get("reason")))
               for b in qv.get("blocked") or []]
    waiting = qv.get("waiting") or []
    snoozed = qv.get("snoozed") or []
    # A task whose words name a channel the person stopped never shows, even waiting or snoozed.
    kept_b, kept_w, kept_s = [], [], []
    for src_list, dst in ((blocked, kept_b), (waiting, kept_w), (snoozed, kept_s)):
        for x in src_list:
            if _names_stopped_channel(data_dir, x):
                stopped_extra += 1
                continue
            dst.append(x)
    blocked, waiting, snoozed = kept_b, kept_w, kept_s
    stopped_count = len(qv.get("stopped") or []) + stopped_extra

    order = {"cases": 0, "calls": 1, "care": 2}
    state_order = {"overdue": 0, "due_today": 1, "new": 2, "pending": 3, "upcoming": 4}
    items.sort(key=lambda i: (order[i["section"]], state_order.get(i["state"], 5), i.get("due") or "", i["who"]))
    status_line = _status_line(dsum, ops, blocked, held)
    unclear_lines = [unclear_send_line(u.get("to"), u.get("channel")) for u in dsum["unresolved"]]
    setup = setup_reminder(data_dir, t, mark=mark_reminder and not dry_run)
    fixed = unclear_lines + ([status_line] if status_line else []) + ([setup["line"]] if setup.get("show") else [])
    top = [i["line"] for i in items]
    more_items: List[str] = []
    room = max(TOP_MAX - len(fixed), 0)
    # One phone screen: at most TOP_MAX lines and TOP_WORDS words, the setup line included. The named unclear
    # sends and the status line are never trimmed into "the rest".
    while top and (len(top) > room or _wc(top + fixed) > TOP_WORDS):
        more_items.insert(0, top.pop())
    top += unclear_lines
    if status_line:
        top.append(status_line)
    detail = notes + _source_lines(sources) + _detail_lines(held, blocked, waiting, snoozed, dl, ops,
                                                            cases["cases"], rec["recruits"], t)
    empty = not items and not held and not blocked and not waiting and not snoozed and not dl and not cases["cases"]
    out = {"result": "ok", "kind": "morning", "today": t.isoformat(), "today_words": words(t),
           "items": items, "held": held, "top": top, "top_count": len(top),
           "top_words": _wc(top + ([setup["line"]] if setup.get("show") else [])), "more_items": more_items,
           "detail": detail, "checks": checks, "check_count": len(checks),
           "checks_logged": sum(1 for c in checks if c["logged"]), "drafts": dsum,
           "ops_pending": len(ops) if ops is not None else None, "blocked": blocked, "waiting": waiting,
           "snoozed": snoozed, "stopped_left_off": stopped_count, "sources": sources, "setup": setup,
           "empty": empty, "goal": read_goal(data_dir),
           "note": "Planned follow-ups are reminders for you. Nothing here is booked or sent."}
    if empty:
        out["empty_say"] = ("There's nothing on file yet to build today's list from: no follow-ups, cases, "
                            "drafts or birthdays. Tell me who's on your list and what's on your calendar, or give "
                            "me an income goal and I'll work out a first-week plan from your own numbers.")
    return out


def _lead_rows(data_dir) -> Dict[str, Dict[str, str]]:
    out: Dict[str, Dict[str, str]] = {}
    for f in records.lead_files(data_dir):
        if not f.is_file():
            continue
        for row in records.read_csv(f):
            lid = (row.get("lead_id") or "").strip()
            if lid and lid not in out:
                out[lid] = row
    return out


def _task_channel(q: Dict[str, object], lead: Optional[Dict[str, str]]) -> Tuple[str, str]:
    """(channel, check purpose) for a queue item."""
    text = str(q.get("text") or "")
    ch = followups._norm_channel(q.get("channel"))
    if ch == "voicemail":
        ch = "call"
    step = str((lead or {}).get("next_step") or "") if q.get("from_record") else ""
    if ch not in records.CHANNELS:
        named_ = records.next_step_channels(step or text)
        ch = named_[0] if named_ else ""
    purpose = str(q.get("purpose") or "").strip().lower()
    low = (step or text).lower()
    if "quote" in low:
        purpose = "quote"
    elif not purpose and str(q.get("source") or "").strip().lower() in CLIENT_SKILLS:
        purpose = "service"
    elif purpose in SALES_TASK_PURPOSES:
        purpose = "marketing"
    if not ch and purpose == "quote" and lead is not None:
        ch = "call"
    return ch, purpose


def _task_what(q: Dict[str, object]) -> str:
    text = str(q.get("text") or "")
    if q.get("from_record"):
        return text.split(" (planned on the lead record)")[0] + " (planned on the lead record)"
    return text


def _case_line(item: Dict[str, object]) -> str:
    who = item["who"]
    if not item.get("touches"):
        days = item.get("days_pending")
        return "%s: case pending%s; nothing due this week." % (who, " %d days" % days if days is not None else "")
    reach = ", ".join(_touch_words(t) for t in item["touches"])
    tail = " I'll draft it the moment the decision lands." if item.get("waiting_on_decision") else ""
    return "%s: %s. %s.%s" % (who, item["why"], reach, tail)


def _call_line(item: Dict[str, object]) -> str:
    t = item["touches"][0]
    ch = CHANNEL_WORDS.get(t["channel"], t["channel"])
    if item["state"] == "overdue":
        when = "%s overdue since %s" % (ch, item.get("due_words"))
    elif item["state"] == "upcoming":
        when = "%s planned for %s" % (ch, item.get("due_words"))
    elif item["state"] == "new":
        when = "new lead, %s today" % ch
    else:
        when = "%s due today" % ch
    what = item.get("what") or ""
    what = re.sub(r"\s*\(planned on the lead record\)", "", what)
    what = re.sub(r":\s*%s\s*$" % re.escape(item["who"]), "", what).strip()
    if what.lower() in (ch.lower(), t["channel"]):
        what = ""
    missed = item.get("missed_words") or []
    extra = "; missed earlier: %s" % ", ".join(missed) if missed else ""
    cap = "; %s" % t["cap"] if t.get("cap") else ""
    hours = "; calls %s their time" % t["hours"] if t.get("hours") and t.get("cap") else ""
    return "%s: %s%s%s, %s%s%s." % (item["who"], when, " (%s)" % what if what else "", extra, t["words"], cap,
                                    hours)


def _birthday_words(t: Dict[str, object]) -> str:
    ch = CHANNEL_WORDS.get(t["channel"], t["channel"])
    if t.get("template_id"):
        if t["result"] == "pass":
            return "Birthday %s: approved template, cleared to go on its own" % ch
        if t["result"] == "fixed":
            return "Birthday %s: the approved template needs a look before it can go on its own" % ch
        return "Birthday %s template %s" % (ch, t["words"])
    if t["channel"] == "call":
        return "No approved template, so a call you make yourself (%s)" % t["words"]
    return "No approved template, so a %s you send by hand (%s)" % (ch, t["words"])


def _draft_summary(dl: List[Dict[str, object]]) -> Dict[str, object]:
    """Drafts by where they really stand. Only a waiting_approval draft is waiting for the okay; a failed send
    is a known result (it didn't go), apart from a send whose result is unclear; a status this version doesn't
    know is said as that, never counted as waiting."""
    out = {"waiting": [], "needs_check": [], "unresolved": [], "failed": [], "ready": [], "unknown_status": [],
           "aged": 0}
    for d in dl:
        q, st = d.get("queue"), str(d.get("status") or "").strip()
        if q == "unresolved":
            bucket = "failed" if st == "failed" else "unresolved"
        elif q == "waiting":
            bucket = "waiting" if st == "waiting_approval" else "unknown_status"
        elif q in ("needs_check", "ready"):
            bucket = q
        else:
            continue
        out[bucket].append({"to": d.get("to"), "channel": d.get("channel"), "why": d.get("why"),
                            "status": st, "age_days": d.get("age_days"), "aged": d.get("aged")})
        if d.get("aged") and bucket in ("waiting", "needs_check"):
            out["aged"] += 1
    out["counts"] = {k: len(v) for k, v in out.items() if isinstance(v, list)}
    return out


def _draft_parts(dsum) -> List[str]:
    """The draft words both the morning status line and the wrap use, so morning and evening agree. Unclear
    sends aren't here: each one has its own named line."""
    c, parts = dsum["counts"], []
    if c["waiting"]:
        parts.append("%d draft%s waiting for your okay" % (c["waiting"], "" if c["waiting"] == 1 else "s"))
    if c["needs_check"]:
        parts.append("%d need%s a fresh check" % (c["needs_check"], "s" if c["needs_check"] == 1 else ""))
    if c["failed"]:
        parts.append("%d send%s failed (%s didn't go)" % (c["failed"], "" if c["failed"] == 1 else "s",
                                                         "it" if c["failed"] == 1 else "they"))
    if c["unknown_status"]:
        parts.append("%d draft%s with a status I don't recognise" % (c["unknown_status"],
                                                                     "" if c["unknown_status"] == 1 else "s"))
    if c["ready"]:
        parts.append("%d approved and ready" % c["ready"])
    return parts


def _status_line(dsum, ops, blocked, held) -> str:
    parts = _draft_parts(dsum)
    if ops is None:
        parts.append("I couldn't read the list of CRM copies")
    elif ops:
        parts.append("%d CRM cop%s not finished (saved here, not in your CRM yet)" % (len(ops), "y" if len(ops) == 1 else "ies"))
    if blocked:
        parts.append("%d follow-up%s blocked" % (len(blocked), "" if len(blocked) == 1 else "s"))
    if held:
        parts.append("%d held by the check" % len(held))
    if not parts:
        return ""
    s = "; ".join(parts)
    return s[:1].upper() + s[1:] + "."


CRM_ACTION_WORDS = {"upsert_contact": "adding or updating %s in your CRM",
                    "log_touch": "logging a call or message with %s in your CRM",
                    "add_task": "adding a task about %s in your CRM", "add_note": "adding a note about %s in your CRM",
                    "move_stage": "moving %s to a new stage in your CRM",
                    "set_consent": "copying %s's contact choices to your CRM",
                    "send": "a message to %s", "book": "a booking with %s", "schedule": "a scheduled message to %s"}


def _crm_line(o: Dict[str, object]) -> str:
    """One unfinished CRM copy in plain words: no tool words, no journal advice."""
    who = str(o.get("name") or o.get("target") or "someone")
    what = CRM_ACTION_WORDS.get(str(o.get("action") or ""), "a change about %s in your CRM") % who
    if o.get("stop_wins"):
        tail = "They asked to stop after it was planned, so it won't be tried again."
    elif o.get("phase") in ("outcome_unknown", "crm_pending") and \
            o.get("action") in operations.CREATE_ACTIONS + operations.SEND_ACTIONS:
        tail = "It may already have gone through, so look in your CRM before it's tried again."
    else:
        tail = "It's saved here but didn't reach your CRM; I'll try it again when you say."
    return "CRM copy not finished: %s. %s" % (what, tail)


def _detail_lines(held, blocked, waiting, snoozed, dl, ops, cases, recruits, t) -> List[str]:
    out = []
    for h in held:
        out.append(h["line"])
    for b in blocked:
        out.append("Blocked: %s" % b["line"])
    for w in waiting:
        out.append("Waiting on %s: %s, back %s" % (w.get("name"), w.get("text"), w.get("due_words")))
    for s in snoozed:
        out.append("Snoozed: %s, %s, back %s" % (s.get("name"), s.get("text"), s.get("due_words")))
    for d in dl:
        if d.get("queue") in ("waiting", "needs_check", "unresolved", "ready"):
            out.append("Draft to %s (%s): %s%s" % (d.get("to"), CHANNEL_WORDS.get(d.get("channel"), d.get("channel")),
                                                   d.get("why"), " It's %s days old." % d["age_days"]
                                                   if d.get("aged") else ""))
    for o in ops or []:
        out.append(_crm_line(o))
    for c in cases:
        reqs = ", ".join("%s %s" % (r["item"], ("due " + r["due_words"]) if r["due_words"] else "open")
                         for r in c["open_requirements"])
        line = "Case %s: %s, %s%s" % (
            c["case_id"], c.get("status_words") or c["status"],
            ("%s days pending" % c["days_pending"]) if c["days_pending"] is not None else "days pending not on file",
            "; open: %s" % reqs if reqs else "")
        alerts = c.get("flags", []) + c.get("attention", [])
        if c.get("status_conflict"):
            alerts = ["your sources disagree on the status, so nothing is planned from it"] + [
                flag for flag in alerts if flag != "sources disagree on the status"]
        safe_alerts = [alert for alert in alerts if not _private(alert)]
        if safe_alerts:
            line += ". Needs a look: " + "; ".join(safe_alerts)
        out.append(line)
    for r in recruits:
        if r.get("next_due"):
            out.append("Recruit %s (%s): %s, %s" % (
                r["name"], r["stage_words"], r["next_step"] or "next step not written down",
                ("overdue since %s" % r["next_words"]) if r["overdue"] else "planned for today"))
        elif r.get("exam_this_week"):
            out.append("Recruit %s (%s): exam %s" % (r["name"], r["stage_words"], r["exam_words"]))
    return out


# ---------------------------------------------------------------- setup reminder


def setup_reminder(data_dir, today: date, mark: bool = True) -> Dict[str, object]:
    """The one setup line a brief may carry, once a day at most, never when reminders are off."""
    from . import settings as settings_mod
    try:
        cur = settings_mod.load(data_dir)
    except Exception:  # noqa: BLE001
        return {"show": False, "why": "settings can't be read"}
    if settings_mod.setup_complete(cur):
        return {"show": False, "why": "setup is finished"}
    if not settings_mod.nudges_on(cur):
        return {"show": False, "why": "you turned setup reminders off"}
    f = Path(data_dir) / REMINDER_FILE
    try:
        if f.is_file() and f.read_text(encoding="utf-8").strip()[:10] == today.isoformat():
            return {"show": False, "why": "already reminded today"}
    except OSError:
        pass
    summ = settings_mod.resume_summary(cur)
    info = settings_mod.progress(cur)
    step = summ.get("next_step") or ""
    label = summ.get("label") or ""
    minutes = summ.get("minutes") or 0
    # The progress line already names the next step and the minutes left (D-C), so it's the whole line.
    line = info["line"]
    if mark:
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            paths.write_text_safely(f, today.isoformat() + "\n")
        except OSError:
            pass
    return {"show": True, "line": line, "progress_line": info["line"], "next_step": step, "label": label,
            "minutes": minutes, "phase": info["phase"], "marked": bool(mark)}


# ---------------------------------------------------------------- income goal math


def _rate(value, name: str, allow_over_one: bool = False) -> float:
    """A rate as a fraction. An explicit % sign always means percent ("0.5%" is half a percent). A bare number
    up to 1 is a fraction and above 1 a percent ("25" is 25%). For the contract level a bare number up to 3 is a
    multiple ("1.6" is 160%) and above 3 a percent ("80" is 80%). A close, show or conversation rate under 1%
    is refused as a likely typo."""
    raw = str(value if value is not None else "").strip()
    pct = raw.endswith("%")
    try:
        v = float(raw.rstrip("%").strip())
    except (TypeError, ValueError):
        raise BriefError("I need %s as a number (like 0.25 or 25%%)." % name)
    if pct:
        v = v / 100.0
    elif allow_over_one:
        v = v if v <= 3 else v / 100.0
    elif v > 1:
        v = v / 100.0
    if allow_over_one:
        if v <= 0 or v > 3:
            raise BriefError("%s has to be more than 0%% and at most 300%%." % name.capitalize())
    elif v <= 0 or v > 1:
        raise BriefError("%s has to be more than 0 and at most 100%%." % name.capitalize())
    elif v < 0.01:
        raise BriefError("%s of %s%% looks too low to be right. What is it as a percent (like 25%%)?"
                         % (name.capitalize(), _pct(v)))
    return v


PLACEHOLDER_WORDS = {"monthly": "the monthly goal", "avg_premium": "the average premium",
                     "contract_level": "the contract level", "close_rate": "the close rate",
                     "show_rate": "the show rate", "contact_to_appt": "the conversation-to-appointment rate",
                     "dial_to_contact": "the dial-to-conversation rate"}


def _up(x: float) -> int:
    return int(math.ceil(x - 1e-9))


def income_goal_plan(monthly, avg_premium, contract_level, close_rate, show_rate, contact_to_appt,
                     dial_to_contact=None, workdays: int = 5, placeholders=None) -> Dict[str, object]:
    """Work back from a monthly income goal to weekly appointments and daily conversations (and dials when
    the agent knows how many dials reach someone). Every number is an estimate from the agent's own rates,
    rounded up; nothing here is a promise of income."""
    try:
        goal = float(str(monthly).replace("$", "").replace(",", "").strip())
        prem = float(str(avg_premium).replace("$", "").replace(",", "").strip())
    except ValueError:
        raise BriefError("I need the monthly goal and the average annual premium as amounts, like 8000 and 1200.")
    if goal <= 0 or prem <= 0:
        raise BriefError("The goal and the average premium have to be more than zero.")
    level = _rate(contract_level, "the contract level", allow_over_one=True)
    close = _rate(close_rate, "the close rate")
    show = _rate(show_rate, "the show rate")
    c2a = _rate(contact_to_appt, "the conversation-to-appointment rate")
    d2c = _rate(dial_to_contact, "the dial-to-conversation rate") if dial_to_contact not in (None, "") else None
    if not 1 <= int(workdays) <= 7:
        raise BriefError("Working days a week has to be 1 to 7.")
    weeks = 52.0 / 12.0
    per_sale = prem * level
    sales_m = goal / per_sale
    held_m = sales_m / close
    booked_m = held_m / show
    conv_m = booked_m / c2a
    out = {
        "result": "ok", "label": "estimate", "kind": "income_goal",
        "inputs": {"monthly_goal": goal, "avg_annual_premium": prem, "contract_level": level,
                   "close_rate": close, "show_rate": show, "contact_to_appt": c2a, "dial_to_contact": d2c,
                   "workdays_per_week": int(workdays)},
        "commission_per_sale": round(per_sale, 2),
        "per_month": {"sales": round(sales_m, 2), "appointments_held": round(held_m, 2),
                      "appointments_booked": round(booked_m, 2), "conversations": round(conv_m, 2)},
        "sales_per_week": _up(sales_m / weeks),
        "appointments_held_per_week": _up(held_m / weeks),
        "appointments_per_week": _up(booked_m / weeks),
        "conversations_per_week": _up(conv_m / weeks),
        "conversations_per_day": _up(conv_m / weeks / workdays),
        "dials_per_day": _up(conv_m / d2c / weeks / workdays) if d2c else None,
    }
    say = ["This is an estimate from your own numbers, not a promise of income.",
           "Each sale pays about $%s in first-year commission ($%s premium x %s%% contract level), before "
           "advances, chargebacks, splits and taxes." % (_money(per_sale), _money(prem), _pct(level)),
           "To reach $%s a month: about %d appointments booked a week (%d held), and about %d conversations a "
           "day over %d working days." % (_money(goal), out["appointments_per_week"],
                                           out["appointments_held_per_week"], out["conversations_per_day"],
                                           int(workdays))]
    if d2c:
        say.append("At %s%% of dials reaching someone, that's about %d dials a day." % (_pct(d2c),
                                                                                       out["dials_per_day"]))
    else:
        say.append("Dials a day need one more number: how many dials it takes to reach someone.")
    ph = [x.strip().replace("-", "_") for x in (placeholders or []) if str(x).strip()]
    bad = [x for x in ph if x not in PLACEHOLDER_WORDS]
    if bad:
        raise BriefError("I can't mark %s as a placeholder. Use: %s." % (", ".join(bad), ", ".join(PLACEHOLDER_WORDS)))
    if ph:
        say.append("Placeholders you chose, not your own numbers yet: %s." % ", ".join(PLACEHOLDER_WORDS[x] for x in ph))
        out["placeholders"] = ph
    say.append("Rounded up at every step. Your real results will differ; update the rates as you learn them.")
    out["say"] = say
    out["math"] = ["$%s / $%s = %.2f sales a month" % (_money(goal), _money(per_sale), sales_m),
                   "%.2f / %s%% close = %.2f appointments held" % (sales_m, _pct(close), held_m),
                   "%.2f / %s%% show = %.2f booked" % (held_m, _pct(show), booked_m),
                   "%.2f / %s%% = %.2f conversations a month" % (booked_m, _pct(c2a), conv_m),
                   "a month is 52 / 12 = 4.33 weeks"]
    return out


def _money(v: float) -> str:
    return ("{:,.0f}" if abs(v - round(v)) < 0.005 else "{:,.2f}").format(v)


def _pct(v: float) -> str:
    p = v * 100
    return ("%d" % round(p)) if abs(p - round(p)) < 0.05 else ("%.1f" % p)


def save_goal(data_dir, plan: Dict[str, object], today: date) -> Path:
    f = Path(data_dir) / GOAL_FILE
    f.parent.mkdir(parents=True, exist_ok=True)
    body = {"saved": today.isoformat(), "label": "estimate", "inputs": plan["inputs"],
            "appointments_per_week": plan["appointments_per_week"],
            "conversations_per_day": plan["conversations_per_day"], "dials_per_day": plan["dials_per_day"],
            "placeholders": plan.get("placeholders") or []}
    paths.write_text_safely(f, json.dumps(body, indent=2) + "\n")
    return f


def read_goal(data_dir) -> Optional[Dict[str, object]]:
    f = Path(data_dir) / GOAL_FILE
    if not f.is_file():
        return None
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- the week and the wrap


def _touch_rows(data_dir, zone, start: date, end: date, now: Optional[datetime] = None):
    """Touch-log lines in the span. A touch scheduled for later than now hasn't happened, so it isn't counted."""
    rows = []
    for row in records.read_touch_log(data_dir):
        when = (row.get("scheduled_for") or row.get("send_at") or "").strip() or row.get("timestamp")
        inst = records.to_instant(when, zone)
        if now is not None and inst is not None and inst > now:
            continue
        d = _local_day(when, zone)
        if d and start <= d <= end:
            rows.append((d, row))
    return rows


def _tasks_closed(data_dir, zone, start: date, end: date) -> Dict[str, int]:
    """Follow-ups done and cancelled in the span, dated by when they were closed (completed_at). A closed task
    with no time of its own (follow-up writes none on a cancel yet) is never dated by when it was made: it's
    counted in `undated` and said as not countable by day."""
    out = {"completed": 0, "cancelled": 0, "undated": 0}
    for tid, row in followups.current_tasks(data_dir).items():
        st = (row.get("status") or "").strip()
        if st not in ("completed", "cancelled"):
            continue
        when = (row.get("completed_at") or "").strip()
        if not when:
            out["undated"] += 1
            continue
        d = _local_day(when, zone)
        if d and start <= d <= end:
            out[st] += 1
    return out


def numbers(data_dir, start: date, end: date, zone, now: Optional[datetime] = None) -> Dict[str, object]:
    """Observed counts from the records between two days (inclusive). Unknown stays unknown, never zero."""
    out: Dict[str, object] = {"from": start.isoformat(), "to": end.isoformat(),
                              "from_words": words(start), "to_words": words(end)}
    try:
        rows = _touch_rows(data_dir, zone, start, end, now)
        out_by = {}
        replies = 0
        for _d, r in rows:
            direction = (r.get("direction") or "out").strip().lower() or "out"
            ch = (r.get("channel") or "").strip().lower()
            if direction == "in":
                replies += 1
            else:
                out_by[ch] = out_by.get(ch, 0) + 1
        out["touches_out"] = out_by
        out["touches_out_total"] = sum(out_by.values())
        out["replies_in"] = replies
    except records.UnreadableFileError as exc:
        out["touches_out"] = None
        out["touch_log_problem"] = str(exc)
    leads_in, spend, unknown_cost = 0, 0.0, 0
    for _lid, row in _lead_rows(data_dir).items():
        d = followups._day(row.get("date_in"))
        if d and start <= d <= end:
            leads_in += 1
            a = _amount(row.get("cost"))
            if a is None:
                unknown_cost += 1
            else:
                spend += a
    out["new_leads"] = leads_in
    out["lead_spend_observed"] = round(spend, 2) if leads_in and unknown_cost < leads_in else None
    out["lead_spend_unknown_count"] = unknown_cost
    try:
        out["tasks"] = _tasks_closed(data_dir, zone, start, end)
    except records.UnreadableFileError:
        out["tasks"] = None
    cases = read_cases(data_dir, end)
    out["cases_source"] = cases["source"]["state"]
    out["cases_submitted"] = _cases_submitted(data_dir, start, end) if cases["source"]["state"] != "not_set_up" else None
    out["cases_open"] = len(cases["cases"]) if cases["source"]["state"] != "not_set_up" else None
    out["appointments"] = None
    out["appointments_say"] = "Appointments aren't kept in your files yet, so I can't count them."
    out["money"] = money_view(data_dir, start, end, care_events=_care_rows(data_dir))
    return out


def _care_rows(data_dir) -> Optional[List[Dict[str, str]]]:
    try:
        return client_care.read_events(data_dir)
    except Exception:  # noqa: BLE001
        return None


def _cases_submitted(data_dir, start: date, end: date) -> int:
    """Every case file (open or closed) with a submitted date in the span."""
    n = 0
    for case_id in case_records.list_case_ids(data_dir):
        try:
            d = followups._day(case_records.read_case(data_dir, case_id)["front"].get("submitted"))
        except Exception:  # noqa: BLE001
            continue
        if d and start <= d <= end:
            n += 1
    return n


def money_view(data_dir, start: date, end: date, care_events: Optional[List[Dict[str, str]]] = None) -> Dict[str, object]:
    """Money in the span, observed only with a statement: a commission row counts as paid only with a
    statement_ref (or a care event from a carrier statement, feed or portal with a reference). An advance is
    said as an advance, which can be charged back. Rows without a statement are listed apart and never counted.
    Chargebacks on file are always said. Missing files are unknown, never zero."""
    money: Dict[str, object] = {"paid": None, "advances": None, "unproven": None, "chargebacks": None, "say": []}
    try:
        comm = _money_rows(data_dir, "commissions.csv")
        cb = _money_rows(data_dir, "chargebacks.csv")
    except records.UnreadableFileError:
        money["problem"] = "I couldn't read your money files, so the money this week is unknown."
        money["say"] = [money["problem"]]
        money["commissions"] = None
        money["commissions_say"] = money["problem"]
        return money

    def inside(r, key="date"):
        d = followups._day(r.get(key))
        return bool(d and start <= d <= end)
    paid = adv = unproven = charged = charged_unproven = 0.0
    seen = False
    for r in comm or []:
        a = _amount(r.get("amount"))
        if a is None or not inside(r):
            continue
        seen = True
        if a < 0:
            charged_unproven += -a
            continue
        if not str(r.get("statement_ref") or "").strip():
            unproven += a
        elif str(r.get("type") or "").strip().lower() == "advance":
            adv += a
        else:
            paid += a
    for r in cb or []:
        a = _amount(r.get("amount"))
        if a is not None and inside(r):
            charged += abs(a)
    for e in care_events or []:
        kind = str(e.get("kind") or "")
        a = _amount(e.get("amount"))
        if a is None or not inside(e, "event_date") or kind not in ("commission_paid", "advance_paid", "chargeback"):
            continue
        seen = True
        backed = e.get("source") in ("carrier_statement", "carrier_feed", "carrier_portal") and \
            bool(str(e.get("source_ref") or "").strip())
        if kind == "chargeback":
            if backed:
                charged += abs(a)
            else:
                charged_unproven += abs(a)
        elif not backed:
            unproven += a
        elif kind == "advance_paid":
            adv += a
        else:
            paid += a
    say = []
    if comm is None and not care_events:
        money["commissions"] = None
        say.append("Commission statements aren't set up yet, so nothing counts as paid.")
    else:
        money.update(paid=round(paid, 2), advances=round(adv, 2), unproven=round(unproven, 2))
        money["commissions"] = round(paid + adv, 2)
        if paid:
            say.append("$%s paid on commission statements dated in this span%s." % (
                _money(paid), (", plus $%s advanced (advances can be charged back)" % _money(adv)) if adv else ""))
        elif adv:
            say.append("$%s advanced on commission statements dated in this span (advances can be charged back)."
                       % _money(adv))
        else:
            say.append("No commission on statements dated in this span, so nothing counts as paid.")
        if unproven:
            say.append("$%s reported with no statement yet (not counted)." % _money(unproven))
    if cb is None and not care_events and not charged_unproven:
        money["chargebacks"] = None
        say.append("No chargeback records yet, so chargebacks are unknown.")
    else:
        money["chargebacks"] = round(charged, 2)
        say.append("Chargebacks on file in this span: $%s." % _money(charged))
        if charged_unproven:
            say.append("$%s more reported as charged back with no statement yet." % _money(charged_unproven))
    money["chargebacks_unproven"] = round(charged_unproven, 2)
    money["say"] = say
    money["commissions_say"] = " ".join(say)
    return money


def week(data_dir, today=None, now=None, save: bool = False) -> Dict[str, object]:
    t, moment = clock(data_dir, today, now)
    zone = records._zone(records.agent_zone_name(data_dir))
    start = t - timedelta(days=t.weekday())
    n = numbers(data_dir, start, t, zone, moment)
    goal = read_goal(data_dir)
    lines = []
    if n.get("touches_out") is None:
        lines.append("I couldn't read your touch log, so calls and texts are unknown this week.")
    else:
        to = n["touches_out"]
        lines.append("Logged since %s: %s, %s, %s out; %s in." % (
            words(start), _n(to.get("call", 0) + to.get("voicemail", 0), "call"), _n(to.get("sms", 0), "text"),
            _n(to.get("email", 0), "email"), _n(n["replies_in"], "reply", "replies")))
    if n["lead_spend_observed"] is None:
        spend = "lead spend unknown (%s)" % ("no cost on file" if n["new_leads"] else "no leads came in")
    else:
        spend = "$%s on leads that came in (from each lead's cost)" % _money(n["lead_spend_observed"])
        if n["lead_spend_unknown_count"]:
            spend += ", %d with no cost on file" % n["lead_spend_unknown_count"]
    lines.append("%s; %s." % (_n(n["new_leads"], "new lead"), spend))
    if n.get("tasks") is not None:
        lines.append("Follow-ups done: %d; cancelled: %d%s." % (
            n["tasks"]["completed"], n["tasks"]["cancelled"],
            " (%d more closed with no date on file, not counted by day)" % n["tasks"]["undated"]
            if n["tasks"].get("undated") else ""))
    if n["cases_open"] is None:
        lines.append("Cases: no case files yet.")
    else:
        lines.append("Cases: %d submitted this week, %d open now." % (n["cases_submitted"], n["cases_open"]))
    lines.append(n["appointments_say"])
    lines += list(n["money"].get("say") or [])
    if goal:
        lines.append("Your plan (an estimate): about %s appointments booked a week and %s conversations a day."
                     % (goal.get("appointments_per_week"), goal.get("conversations_per_day")))
    lines = [x for x in lines if x]
    out = {"result": "ok", "kind": "week", "today": t.isoformat(), "numbers": n, "lines": lines,
           "label": "observed from your records", "goal": goal}
    if save:
        out["saved"] = _save_report(data_dir, Path("reports") / "weekly" / ("%s-week.md" % start.isoformat()),
                                    "Week of %s" % words(start), lines)
    return out


def wrap(data_dir, today=None, now=None, save: bool = False) -> Dict[str, object]:
    """The end-of-day wrap: what got done, what moved, first thing tomorrow."""
    t, moment = clock(data_dir, today, now)
    zone = records._zone(records.agent_zone_name(data_dir))
    n = numbers(data_dir, t, t, zone, moment)
    done = []
    if n.get("touches_out") is None:
        done.append("I couldn't read your touch log, so today's calls and texts are unknown.")
    else:
        to = n["touches_out"]
        total = n["touches_out_total"]
        done.append("%s logged today (%s, %s, %s), %s in." % (
            _n(total, "touch", "touches"), _n(to.get("call", 0) + to.get("voicemail", 0), "call"),
            _n(to.get("sms", 0), "text"), _n(to.get("email", 0), "email"),
            _n(n["replies_in"], "reply", "replies")))
    if n.get("tasks") is not None:
        done.append("%d follow-up%s done, %d cancelled." % (n["tasks"]["completed"],
                                                            "" if n["tasks"]["completed"] == 1 else "s",
                                                            n["tasks"]["cancelled"]))
    moved = []
    cases = read_cases(data_dir, t)
    for c in cases["cases"]:
        if c.get("latest") == t.isoformat():
            moved.append("Case %s updated today (%s)." % (c["case_id"], c.get("status_words") or c["status"]))
    try:
        dl = drafts.list_drafts(data_dir, now=moment, today=t)
    except records.UnreadableFileError:
        dl = []
    dsum = _draft_summary(dl)  # the same counts and words as the morning
    for u in dsum["unresolved"]:
        moved.append(unclear_send_line(u.get("to"), u.get("channel")))
    parts = _draft_parts(dsum)
    if parts:
        s_ = "; ".join(parts)
        moved.append(s_[:1].upper() + s_[1:] + ".")
    try:
        ops = operations.pending(data_dir)
    except Exception:  # noqa: BLE001
        ops = None
    if ops:
        moved.append("%d CRM cop%s not finished (saved here, not in your CRM yet)." % (
            len(ops), "y" if len(ops) == 1 else "ies"))
    tomorrow = t + timedelta(days=1)
    first = ""
    try:
        nxt = morning(data_dir, today=tomorrow.isoformat(), dry_run=True, mark_reminder=False)
        live = [i for i in nxt["items"] if i["state"] in ("overdue", "due_today", "new") or i["section"] == "cases"]
        if live:
            first = live[0]["line"].rstrip(".")
    except records.UnreadableFileError:
        first = ""
    first_line = ("First thing %s: %s." % (words(tomorrow), first)) if first else \
        "Nothing is due first thing %s yet." % words(tomorrow)
    lines = done + moved + [first_line]
    out = {"result": "ok", "kind": "wrap", "today": t.isoformat(), "today_words": words(t),
           "done": done, "moved": moved, "first_thing": first_line, "lines": lines, "numbers": n}
    if save:
        out["saved"] = _save_report(data_dir, Path("reports") / "daily" / ("%s-wrap.md" % t.isoformat()),
                                    "Wrap for %s" % words(t), lines)
    return out


def _save_report(data_dir, rel: Path, title: str, lines: List[str]) -> str:
    from . import data_folder

    f = Path(data_dir) / rel
    data_folder.ensure_area(data_dir, rel.parent)
    body = "# %s\n\n%s\n" % (title, "\n".join("- %s" % x for x in lines))
    paths.write_text_safely(f, body)
    return str(rel).replace("\\", "/")


def print_call_sheet(data_dir, brief):
    """Save a local call sheet using checked calls and short, fixed reasons."""
    from . import data_folder

    date_ = date.fromisoformat(brief["today"]).isoformat()
    seen = set()
    rows = []
    for item in brief["items"]:
        pid = item.get("person_id")
        calls = [touch for touch in item.get("touches") or [] if touch.get("channel") == "call"
                 and touch.get("day", date_) == date_ and touch.get("result") != "blocked"]
        if not pid or pid in seen or not calls:
            continue
        person = _person(data_dir, pid)
        if not person.found or not person.phones:
            continue
        seen.add(pid)
        name = person.name if person.name and not _private(person.name) and all(
            c.isalpha() or c in " .'-" for c in person.name) else "Contact"
        number = person.phones[0]
        phone = f"{number[:3]}-{number[3:6]}-{number[6:]}"
        reason = {"follow_up": "Follow-up", "new_lead": "First call", "review": "Review"}.get(
            item.get("kind"), "Planned call")
        if any(touch.get("result") == "warn" for touch in calls):
            reason += ". Review the warning."
        rows.append(f'<tr class="person"><td>{escape(name)}</td><td>{escape(phone)}</td>'
                    f'<td>{reason}</td><td class="boxes">&#9744; Reached<br>&#9744; Left message<br>&#9744; No answer</td>'
                    '<td class="note"></td></tr>')
    pages = []
    for start in range(0, max(len(rows), 1), 15):
        page_rows = "".join(rows[start:start + 15])
        table = ("<table><thead><tr><th>Name</th><th>Phone</th><th>Reason</th><th>Result</th><th>Note</th>"
                 f"</tr></thead><tbody>{page_rows}</tbody></table>" if page_rows else "<p>No calls ready.</p>")
        pages.append(f"<section><h1>Call sheet for {date_}</h1>{table}</section>")
    html = ("<!doctype html><html lang='en'><meta charset='utf-8'><title>Call sheet</title>"
            "<style>@page{margin:12mm}body{font:12pt Arial,sans-serif;color:black;background:white}"
            "h1{font-size:18pt}table{width:100%;border-collapse:collapse;text-align:left}"
            "td,th{padding:4px;border-bottom:1px solid black;vertical-align:top}.boxes{font-size:10pt}"
            ".note{width:24%}tr{break-inside:avoid}section+section{break-before:page}</style><body>"
            + "".join(pages) + "</body></html>\n")
    target = data_folder.ensure_area(data_dir, "reports/daily") / (date_ + "-call-sheet.html")
    paths.write_text_safely(target, html)
    return target


# ---------------------------------------------------------------- plain text


def render_text(b: Dict[str, object]) -> str:
    """The brief as plain text: the top view first (one phone screen), then the detail."""
    lines = list(b.get("top") or [])
    if b.get("empty"):
        lines = [b.get("empty_say") or ""]
    if b.get("setup", {}).get("show"):
        lines.append(b["setup"]["line"])
    more = list(b.get("more_items") or []) + list(b.get("detail") or [])
    if more:
        lines.append("")
        lines.append("More:")
        lines += more
    return "\n".join(lines)
