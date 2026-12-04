"""Client care: the ongoing relationship after a policy is in place (the client-care skill).

Standard library only, Python 3.9+. Read-only over the agent's records except for three narrow writes:
  - care/service-events.csv   payment, lapse, money and life events the agent or a carrier notice reported
                              (add-only, newest line never replaces an older one; written only here)
  - rules/approved-templates.md  one new row, only for words the compliance check passed for a real person
                              and the agent approved as a reminder template (birthday, review due, payment date)
  - tasks.csv                 through follow-up's own task writer (followups.add_task), never by hand

What's here:
  birthdays_between(...)      birthdays in a window, with the channels each person can really be reached on
  conversion_radar(...)       term policies whose conversion deadline falls inside the window (12 months)
  chargeback_at_risk(...)     an ESTIMATE of advance commission still inside its chargeback period, from the
                              policy's own fields only; nothing guessed, realized chargebacks kept apart
  payment_watch(...)          reported payment and lapse events, and policies that need a payment check because
                              no carrier payment information is on file (a check, never a "missed payment")
  service_plan(...)           the care actions due in a window, each with a stable source-event key shared with
                              welcome, so one action is never made twice
  economics(...)              a bounded, observed-only money view (OP12): spend, submissions, issued, paid evidence,
                              refunds and realized chargebacks kept apart, the at-risk estimate separate
  family_report(...)          one page per household with no policy numbers, premiums, commission or health

Private details (health notes, policy numbers, commission, Social Security, bank and ID numbers) never go
into task text, event notes, reports or anything meant for a client. Commission figures are shown only to the
agent, in the at-risk and economics views, and are never part of a message.
"""

import csv
import hashlib
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import followups, households, identity, records

EVENTS_FILE = "care/service-events.csv"
EVENT_HEADER = ["event_id", "recorded_at", "kind", "event_date", "policy_id", "household_id", "person_id",
                "source", "source_ref", "amount", "note"]

PAYMENT_PROBLEM = ("payment_failed", "grace_notice", "lapse_notice")
PAYMENT_OK = ("payment_received", "reinstated")
MONEY_IN = ("commission_paid", "advance_paid")
MONEY_KINDS = MONEY_IN + ("chargeback", "refund")
LIFE_KINDS = ("death_reported", "claim_closed", "address_change", "life_event")
VOID_KIND = "void"  # cancels one earlier event (named in source_ref), with the reason in the note
EVENT_KINDS = PAYMENT_PROBLEM + PAYMENT_OK + ("lapsed",) + MONEY_KINDS + LIFE_KINDS
CARRIER_SOURCES = ("carrier_statement", "carrier_notice", "carrier_portal", "carrier_feed")
SOURCES = CARRIER_SOURCES + ("agent_reported", "client_reported")

LIVE_POLICY = ("in_force", "issued")
# Welcome owns everything up to and including the 30-day check-in; client-care owns the 6-month check-in and
# everything after, and payment checks always (a welcome first-draft task for the same month counts as one).
CHECKIN_6M_MONTHS = 6
# Welcome's stretch (team lead, after the Fable gate): only a policy welcome really has work for (its checklist,
# or a welcome task for that policy) is in it. It ends when the 30-day check-in is done or skipped, or 60 days
# after the policy went in force, whichever comes first. Inside it, client care adds no payment check (welcome's
# first-draft check covers it); birthdays, reviews and conversions stay client care's.
WELCOME_STRETCH_DAYS = 60
WELCOME_PURPOSES = ("delivery", "first_draft", "checkin_30", "edu_1", "edu_2", "edu_3", "edu_4", "edu_5",
                    "referral_ask")

# How long without any carrier payment information before a policy needs a check, by premium mode.
FRESH_DAYS = {"monthly": 45, "quarterly": 105, "semiannual": 200, "semi-annual": 200, "annual": 380}
FRESH_DEFAULT = 45

# A conversion review goes on the task list this many months before the deadline (the radar lists 12 months).
CONVERSION_LEAD_MONTHS = 6

REMINDER_PURPOSES = ("birthday", "review_due", "payment_date")
# What the reply says about any review on the care list: planned, never booked, and booking is its own step.
REVIEW_BOOKING_SAY = "Planned for %s, not booked: booking the time is a separate step, on your own calendar."
REVIEW_BOOKING_NOTE = ("A planned review is a reminder on your list, not an appointment. Booking the time is a "
                       "separate step, done on your own calendar.")
MESSAGE_CHANNELS = ("sms", "email", "whatsapp")


class CareError(ValueError):
    """Something the tool won't do, in plain words."""


# ---------------------------------------------------------------- small helpers


def _s(value) -> str:
    return households._s(value)


def _day(value) -> Optional[date]:
    return households.parse_day(value)


def words(d: Optional[date]) -> str:
    return followups.weekday_words(d)


def long_words(d: Optional[date]) -> str:
    """"Tue Nov 17, 2026": for dates further out, so the year is never left to guess."""
    if d is None:
        return ""
    return "%s %s %d, %d" % (d.strftime("%a"), d.strftime("%b"), d.day, d.year)


def add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    last = [31, 29 if (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)) else 28, 31, 30, 31, 30,
            31, 31, 30, 31, 30, 31][month - 1]
    return date(year, month, min(d.day, last))


def _on_or_after(month: int, day: int, start: date) -> date:
    """The next date with this month and day on or after start (Feb 29 falls on Feb 28 in other years)."""
    for year in (start.year, start.year + 1):
        try:
            d = date(year, month, day)
        except ValueError:
            d = date(year, month, 28)
        if d >= start:
            return d
    return date(start.year + 1, month, min(day, 28))


def _money(value) -> Optional[float]:
    s = _s(value).replace(",", "").replace("$", "")
    if not s:
        return None
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def cents(value: Optional[float]) -> str:
    return "" if value is None else "%.2f" % value


def _first(raw: Dict[str, object]) -> str:
    return _s(raw.get("first_name")) or _s(raw.get("person_id"))


def _name(raw: Dict[str, object]) -> str:
    return households._full_name(raw) or _s(raw.get("person_id"))


def _purpose_key(value: str) -> str:
    v = re.sub(r"[^a-z]+", "_", _s(value).lower()).strip("_")
    if "birthday" in v:
        return "birthday"
    if "review" in v:
        return "review_due"
    if "payment" in v or "draft" in v:
        return "payment_date"
    return v


def _private_free(text: str, field: str) -> None:
    try:
        followups.check_private(text, field)
    except followups.FollowUpError as exc:
        raise CareError(str(exc))


# ---------------------------------------------------------------- the book of business


def book(data_dir) -> List[Dict[str, object]]:
    """Every household with its people and policies, as raw flat blocks (unreadable files are skipped and
    named, never treated as empty)."""
    out = []
    for h in households.list_households(data_dir):
        folder = Path(data_dir) / "clients" / h["slug"]
        try:
            hh = households.load_household(folder)
        except (households.HouseholdError, records.UnreadableFileError) as exc:
            out.append({"slug": h["slug"], "unreadable": str(exc), "household": {}, "people": [], "policies": []})
            continue
        front = hh["household"]
        if "removed-profile" in records._as_list(front.get("tags")):
            continue
        out.append({"slug": h["slug"], "household": front, "people": hh["people"], "policies": hh["policies"],
                    "household_id": _s(front.get("household_id")) or h["slug"],
                    "name": _s(front.get("name")) or h["slug"],
                    "kit_status": _s(front.get("kit_status")).lower()})
    return out


def _with_unreadable(res: Dict[str, object], bk: List[Dict[str, object]]) -> Dict[str, object]:
    """Name the households that couldn't be read, so they never drop out of a list without a word."""
    bad = [h["slug"] for h in bk if h.get("unreadable")]
    res["unreadable"] = bad
    res["unreadable_say"] = ("%d client file%s couldn't be read, so %s left out of this: %s. The setup check can "
                             "point to what's wrong." % (len(bad), "" if len(bad) == 1 else "s",
                                                         "it's" if len(bad) == 1 else "they're", ", ".join(bad))
                             ) if bad else ""
    return res


def _checklist_text(hh_dir: Path, policy_id: str) -> Optional[str]:
    """Welcome's checklist for this policy, or None when there's none. Raises UnreadableFileError when one is
    there and can't be read."""
    own = hh_dir / ("kit-checklist-%s.md" % re.sub(r"[^A-Za-z0-9_-]", "-", policy_id))
    if own.is_file():
        return records.read_text(own)
    legacy = hh_dir / "kit-checklist.md"
    if legacy.is_file():
        text = records.read_text(legacy)
        fm, _body = records.split_frontmatter(text)
        front = records.parse_key_values(fm if isinstance(fm, list) else str(fm or "").splitlines())
        if _s(front.get("policy_id")) in ("", policy_id):
            return text
    return None


_THIRTY_DONE = re.compile(r"^- \[[xX\-]\] .*\{d_30day\}", re.M)


def _went_in_force(pol: Dict[str, object]) -> Optional[date]:
    for f in ("in_force_date", "delivered_date", "issue_date"):
        d = _day(pol.get(f))
        if d is not None:
            return d
    return None


def welcome_stretch(data_dir, hh: Dict[str, object], pol: Dict[str, object], today: date,
                    ledger=None) -> Dict[str, object]:
    """Is welcome still covering this policy's first weeks? {"in": bool, "why": str, "unreadable": bool}.
    Only real welcome work counts (a checklist or a welcome task for the policy), never a stage worked out from
    the records; it ends with the 30-day check-in done or skipped, or 60 days after the policy went in force."""
    pid = _s(pol.get("policy_id"))
    led = ledger if ledger is not None else _ledger(data_dir)
    tasks = []
    for sid, row in led.items():
        parts = sid.split(":")
        if (row.get("source_skill") or "") == "welcome" and len(parts) == 4 and parts[0] == "service" \
                and parts[2] == pid and parts[1] in WELCOME_PURPOSES:
            tasks.append((parts[1], row.get("status") or ""))
    try:
        text = _checklist_text(Path(data_dir) / "clients" / _s(hh.get("slug")), pid) if hh.get("slug") else None
    except (records.UnreadableFileError, OSError):
        return {"in": False, "why": "welcome's checklist can't be read, so client care keeps the check",
                "unreadable": True}
    if text is None and not tasks:
        return {"in": False, "why": "", "unreadable": False}
    if (text and _THIRTY_DONE.search(text)) or any(p == "checkin_30" and st in ("completed", "cancelled")
                                                     for p, st in tasks):
        return {"in": False, "why": "welcome's 30-day check-in is done", "unreadable": False}
    start = _went_in_force(pol)
    if start is not None and (today - start).days > WELCOME_STRETCH_DAYS:
        return {"in": False, "why": "more than 60 days in force", "unreadable": False}
    return {"in": True, "why": "welcome is running for this policy", "unreadable": False}


WELCOME_SAY = ("%s: the first payment is covered by the welcome package's first-draft check, so there's no "
               "separate payment check here yet.")


def _people_index(hh: Dict[str, object]) -> Dict[str, Dict[str, object]]:
    return {_s(p.get("person_id")): p for p in hh.get("people") or [] if _s(p.get("person_id"))}


def _claim(hh: Dict[str, object], events: List[Dict[str, str]]) -> Optional[Dict[str, str]]:
    """The household's open claim, or None. A claim is open while a policy's status is "claim", or after a
    death_reported event until a claim_closed event for the household (dated the same day or later) closes it.
    ref is what the claim support task is keyed on (the death event, or the policy in claim)."""
    hid = hh.get("household_id")
    closed = [e.get("event_date") or "" for e in events if e.get("kind") == "claim_closed"
              and e.get("household_id") == hid]
    for e in sorted((e for e in events if e.get("kind") == "death_reported" and e.get("household_id") == hid),
                    key=lambda e: e.get("event_date") or ""):
        if not any(c >= (e.get("event_date") or "") for c in closed):
            return {"ref": e.get("event_id") or "death", "period": e.get("event_date") or ""}
    for p in hh.get("policies") or []:
        if _s(p.get("status")).lower() == "claim":
            return {"ref": _s(p.get("policy_id")) or "claim", "period": "claim"}
    return None


def _claim_open(hh: Dict[str, object], events: List[Dict[str, str]]) -> bool:
    return _claim(hh, events) is not None


def _deceased(events: List[Dict[str, str]]) -> set:
    return {e.get("person_id") for e in events if e.get("kind") == "death_reported" and e.get("person_id")}


# ---------------------------------------------------------------- events


def events_path(data_dir) -> Path:
    return Path(data_dir) / EVENTS_FILE


def read_raw_events(data_dir) -> List[Dict[str, str]]:
    p = events_path(data_dir)
    if not p.is_file():
        return []
    return records.read_csv(p)


def read_events(data_dir) -> List[Dict[str, str]]:
    """Every event that still stands: a void line cancels the event it names, and is itself left out."""
    rows = read_raw_events(data_dir)
    voided = {r.get("source_ref") for r in rows if r.get("kind") == VOID_KIND}
    return [r for r in rows if r.get("kind") != VOID_KIND and r.get("event_id") not in voided]


def void_event(data_dir, event_id: str, reason: str, now: Optional[datetime] = None,
               dry_run: bool = False) -> Dict[str, object]:
    """Cancel an event recorded by mistake (a death for the wrong person, a mistyped amount). The file stays
    add-only: a void line names the event and why; every reader leaves both out from then on."""
    reason = " ".join(_s(reason).split())
    if not reason:
        raise CareError("Say why this event is being cancelled (a few plain words).")
    _private_free(reason, "reason")
    _no_money_or_bank(reason)
    rows = read_raw_events(data_dir)
    target = next((r for r in rows if r.get("event_id") == event_id and r.get("kind") != VOID_KIND), None)
    if target is None:
        raise CareError("There's no event %s on file." % event_id)
    if any(r.get("kind") == VOID_KIND and r.get("source_ref") == event_id for r in rows):
        return {"result": "already_on_file", "written": 0, "message": "That event was already cancelled."}
    moment = now or datetime.now(timezone.utc)
    row = {"event_id": "V-" + hashlib.sha1(("void|" + event_id).encode("utf-8")).hexdigest()[:10],
           "recorded_at": followups._utc_iso(moment), "kind": VOID_KIND,
           "event_date": records.agent_today(data_dir, now).isoformat(), "policy_id": target.get("policy_id", ""),
           "household_id": target.get("household_id", ""), "person_id": target.get("person_id", ""),
           "source": "agent_reported", "source_ref": event_id, "amount": "", "note": reason[:160]}
    if not dry_run:
        records.append_csv(events_path(data_dir), row, EVENT_HEADER)
    return {"result": "voided", "written": 0 if dry_run else 1, "event_id": event_id,
            "say": "That %s line is cancelled and no longer counts anywhere. Why: %s." % (
                (target.get("kind") or "").replace("_", " "), reason)}


def _find_policy(data_dir, policy_id: str) -> Tuple[Dict[str, object], Dict[str, object]]:
    for hh in book(data_dir):
        for pol in hh.get("policies") or []:
            if _s(pol.get("policy_id")) == policy_id:
                return hh, pol
    raise CareError("I can't find policy %s in your client records. Use the policy's id from the household "
                    "file (not the carrier's policy number)." % policy_id)


_BANK = re.compile(r"\b(?:ending|ends? in|last (?:4|four))\s*(?:in\s*)?\d{3,4}\b|\b(?:acct|account|card|routing|"
                   r"checking|savings)\b[^.]{0,20}\d{3,}|\b\d{9}\b|\b(?:checking|savings)\s+(?:account|acct)\b",
                   re.I)
_AMOUNT = re.compile(r"\$\s?\d|\b\d+\.\d{2}\b|\b\d+\s*(?:dollars|bucks)\b|"
                     r"\b(?:owes?|owed|due|premium|short|behind)\s+(?:of\s+|is\s+)?\d", re.I)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _s(text).lower())


def _no_policy_number(data_dir, text: str, field: str) -> None:
    """Refuse a carrier policy number on file anywhere in the book (compared without spaces, dashes or case)."""
    t = _norm(text)
    if not t:
        return
    for hh in book(data_dir):
        for pol in hh.get("policies") or []:
            num = _norm(pol.get("policy_number"))
            if len(num) >= 5 and num in t:
                raise CareError("The %s holds a carrier policy number. Leave it out: the policy's id from the "
                                "household file is enough to tie this to the policy." % field)


def _no_money_or_bank(note: str) -> None:
    if _BANK.search(_s(note)):
        raise CareError("The note holds a bank or card detail. Leave it out: a few plain words like \"new bank "
                        "card\" are enough.")
    if _AMOUNT.search(_s(note)):
        raise CareError("The note holds a dollar amount. Leave it out of the note: money goes in the amount, and "
                        "only for a commission, advance, chargeback or refund from a statement.")


def add_event(data_dir, kind: str, event_date: str, source: str, policy_id: str = "", person_id: str = "",
              source_ref: str = "", amount: str = "", note: str = "", now: Optional[datetime] = None,
              dry_run: bool = False) -> Dict[str, object]:
    """Record one reported event. The same event (kind, date, policy or person, source ref) is never added
    twice. Money needs an amount; money counted as received needs a statement or notice reference."""
    kind = _s(kind).lower()
    if kind not in EVENT_KINDS:
        raise CareError("I don't know the event \"%s\". Use one of: %s." % (kind, ", ".join(EVENT_KINDS)))
    source = _s(source).lower()
    if source not in SOURCES:
        raise CareError("Say where this came from: %s." % ", ".join(SOURCES))
    d = _day(event_date)
    if d is None:
        raise CareError("Give the day it happened as YYYY-MM-DD (from the notice or what the agent said).")
    if d > records.agent_today(data_dir, now):
        raise CareError("That day is still ahead. An event is recorded on the day it happened, never before.")
    for value, field in ((note, "note"), (source_ref, "source reference")):
        _private_free(value, field)
        _no_policy_number(data_dir, value, field)
    _no_money_or_bank(note)
    if _AMOUNT.search(_s(source_ref)) or _BANK.search(_s(source_ref)):
        raise CareError("The source reference holds a dollar amount or a bank detail. Name the notice or "
                        "statement only (\"Fictional Mutual statement Nov 2026\"); money goes in the amount.")
    try:
        followups.check_identifier(source_ref, "source reference")
    except followups.FollowUpError as exc:
        raise CareError(str(exc))
    hid = ""
    if policy_id:
        hh, pol = _find_policy(data_dir, policy_id)
        hid = hh["household_id"]
        if not person_id:
            person_id = _s(pol.get("insured_person_id"))
    elif person_id:
        p = identity.resolve(data_dir, person_id=person_id)
        if not p.found:
            raise CareError("I can't find that person in your records.")
        hid = _s((p.record or {}).get("household_id"))
    else:
        raise CareError("Say which policy (its id in the household file) or which person this is about.")
    amt = _money(amount)
    if kind in MONEY_KINDS and amt is None:
        raise CareError("A %s needs the amount from the statement or notice. Nothing is guessed." %
                        kind.replace("_", " "))
    if kind in MONEY_KINDS and amt is not None and amt <= 0:
        raise CareError("Give the amount without a minus sign: the kind already says which way the money went "
                        "(a chargeback, or a refund of commission outside a chargeback, is money back to the carrier). A zero "
                        "amount isn't recorded.")
    if kind not in MONEY_KINDS and amount:
        amt = _money(amount)
    if kind in MONEY_KINDS and not policy_id:
        raise CareError("Money events are tied to a policy, so each amount can be traced to it.")
    raw = "|".join([kind, d.isoformat(), policy_id, person_id, _s(source_ref).lower(), cents(amt)])
    eid = "E-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]
    raw_rows = read_raw_events(data_dir)
    voided = {r.get("source_ref") for r in raw_rows if r.get("kind") == VOID_KIND}
    taken_ids = {r.get("event_id") for r in raw_rows}
    n = 2
    base_id = eid
    while eid in voided:  # the same event was cancelled before: a fresh line gets its own id
        eid = "%s-%d" % (base_id, n)
        n += 1
    if eid in taken_ids:
        return {"result": "already_on_file", "written": 0, "event_id": eid,
                "message": "That event is already on file, so it wasn't added again."}
    moment = now or datetime.now(timezone.utc)
    row = {"event_id": eid, "recorded_at": followups._utc_iso(moment), "kind": kind, "event_date": d.isoformat(),
           "policy_id": policy_id, "household_id": hid, "person_id": person_id, "source": source,
           "source_ref": " ".join(_s(source_ref).split()), "amount": cents(amt),
           "note": " ".join(_s(note).split())[:160]}
    if not dry_run:
        events_path(data_dir).parent.mkdir(parents=True, exist_ok=True)
        records.append_csv(events_path(data_dir), row, EVENT_HEADER)
    verified = source in CARRIER_SOURCES
    return {"result": "added", "written": 0 if dry_run else 1, "dry_run": dry_run, "event": row,
            "verified_by_carrier": verified,
            "say": ("Recorded from the carrier's %s." % source.replace("carrier_", "")) if verified else
                   ("Recorded as you told me. It isn't confirmed by the carrier yet.")}


# ---------------------------------------------------------------- reaching people


def _templates(data_dir) -> List[Dict[str, str]]:
    from .compliance import rules as rules_mod
    rows = rules_mod.approved_templates(data_dir) or []
    out = []
    for r in rows:
        text = _s(r.get("text"))
        tid = _s(r.get("template_id"))
        if not (tid and text):
            continue
        ch = _s(r.get("channel")).lower()
        ch = {"text": "sms", "texts": "sms", "e-mail": "email"}.get(ch, ch)
        out.append({"template_id": tid, "purpose": _purpose_key(r.get("purpose")), "channel": ch, "text": text,
                    "approved_on": _s(r.get("approved_on"))})
    return out


def fill_template(text: str, first_name: str) -> str:
    return re.sub(r"\{\s*first_name\s*\}", first_name, text)


def reach(data_dir, person_id: str, purpose: str = "reminder") -> Dict[str, object]:
    """Which channels this person can really get a service or reminder message on: consent yes on record and
    no stop that covers it. A call the agent dials by hand to their own client needs no consent, only no stop
    on calls (the check still confirms Do Not Call and hours). Logs that can't be read are said as that,
    never as a stop and never as no stop: nothing can go until they can be read."""
    ok, why_not, marketing = [], {}, False
    unreadable = False
    for ch in MESSAGE_CHANNELS + ("call",):
        try:
            st = records.opt_out_status(data_dir, ch, person_id=person_id)
            con = records.consent_for(data_dir, person_id, ch) if ch != "call" else {}
        except records.UnreadableFileError:
            why_not[ch] = "unreadable"
            unreadable = True
            continue
        if st.get("marketing"):
            marketing = True
        if st.get("all_messages"):
            why_not[ch] = "stopped"
            continue
        if ch != "call" and con.get("status") != "yes":
            why_not[ch] = "no consent on record" if con.get("status") in ("", "no") else "consent revoked"
            continue
        ok.append(ch)
    if unreadable:
        ok = []
    stopped = [c for c in MESSAGE_CHANNELS + ("call",) if why_not.get(c) == "stopped"]
    stopped_all = bool(stopped) and len(stopped) == len(MESSAGE_CHANNELS) + 1
    return {"messages": [c for c in ok if c != "call"], "call": "call" in ok, "why_not": why_not,
            "stopped_everywhere": stopped_all, "stopped_channels": stopped,
            "marketing_stopped": marketing or bool(stopped), "unreadable": unreadable}


_CH_WORDS = {"sms": "texts", "email": "email", "whatsapp": "WhatsApp", "call": "calls"}
UNREADABLE_SAY = ("I can't read your safety logs (stops and consent) right now, so I can't tell whether %s can "
                  "be contacted. Nothing goes to them until the logs can be read; the setup check can repair them.")


def _stop_held_line(r: Dict[str, object]) -> str:
    chans = r.get("stopped_channels") or []
    if r.get("stopped_everywhere") or not chans:
        what = "a stop is on file"
    else:
        what = "a stop on %s is on file" % " and ".join(_CH_WORDS.get(c, c) for c in chans)
    return "%s, so no birthday note this time" % what


def auto_send_ok(data_dir, person_id: str, channel: str, template_id: str, text: str,
                 now: Optional[datetime] = None) -> bool:
    """Would the compliance check let this approved template go without asking each time (written consent
    on that channel, no stop, a finished compliance profile)? A dry run of the real check: it writes nothing.
    Being outside their hours right now doesn't count against it; the send is checked again as it goes."""
    from .compliance import engine
    item = {"automated": True, "template_id": template_id, "purpose": "reminder", "channel": channel,
            "recipient": {"person_id": person_id}, "text": text, "item_type": channel}
    try:
        out = engine.check_outgoing(item, data_dir, now=now, dry_run=True)
    except Exception:  # noqa: BLE001  no answer is a no
        return False
    blocked = {r.get("code") for r in out.get("reasons") or [] if r.get("severity") == "blocked"}
    return not (blocked - {"OUTSIDE_HOURS", "QUIET_DAY"})


def _how_short(r: Dict[str, object], template) -> str:
    if not r["messages"]:
        return "call them yourself" if r["call"] else "no channel with consent, a card or a word in person"
    if template and template.get("auto_ok"):
        return "approved template by %s" % ("text" if template["channel"] == "sms" else template["channel"])
    if template:
        return "approved template by %s, sent yourself" % ("text" if template["channel"] == "sms" else
                                                          template["channel"])
    return "new note by %s, needs your okay" % ("text" if r["messages"][0] == "sms" else r["messages"][0])


def birthdays_between(data_dir, start, days: int = 7, now: Optional[datetime] = None) -> Dict[str, object]:
    start_d = start if isinstance(start, date) else _day(start)
    if start_d is None:
        raise CareError("Give the first day as YYYY-MM-DD.")
    end = start_d + timedelta(days=max(int(days), 1) - 1)
    events = read_events(data_dir)
    gone = _deceased(events)
    templates = [t for t in _templates(data_dir) if t["purpose"] == "birthday"]
    bk = book(data_dir)
    out, held, cannot = [], [], []
    for hh in bk:
        claim = _claim_open(hh, events)
        for raw in hh.get("people") or []:
            pid = _s(raw.get("person_id"))
            b = _day(raw.get("birthday"))
            if not pid or b is None or _s(raw.get("merged_into")):
                continue
            when = _on_or_after(b.month, b.day, start_d)
            if when > end:
                continue
            entry = {"person_id": pid, "name": _name(raw), "first_name": _first(raw), "household": hh["name"],
                     "household_id": hh["household_id"], "date": when.isoformat(), "date_words": words(when),
                     "template": None}
            if pid in gone:
                continue  # never a birthday note for someone who has died
            if claim:
                entry["held"] = "the family has an open claim, so no birthday note this time"
                held.append(entry)
                continue
            r = reach(data_dir, pid)
            entry["reach"] = r
            if r["unreadable"]:
                entry["cannot_check"] = UNREADABLE_SAY % entry["first_name"]
                cannot.append(entry)
                continue
            if r["stopped_everywhere"] or r["marketing_stopped"]:
                # A birthday note is a courtesy touch, close to marketing: any standing stop holds it, on every
                # channel. It is never offered; the agent may still ask for one by email themselves (see
                # references/reminders-and-templates.md).
                entry["held"] = _stop_held_line(r)
                entry["held_for"] = list(r.get("stopped_channels") or []) or ["marketing"]
                held.append(entry)
                continue
            fits = [t for t in templates if t["channel"] in r["messages"] or t["channel"] in ("any", "all")]
            if fits and r["messages"]:
                t = fits[0]
                ch = t["channel"] if t["channel"] in r["messages"] else r["messages"][0]
                filled = fill_template(t["text"], entry["first_name"])
                entry["template"] = {"template_id": t["template_id"], "channel": ch, "approved_on": t["approved_on"],
                                     "text": filled,
                                     "auto_ok": auto_send_ok(data_dir, pid, ch, t["template_id"], filled, now)}
            entry["how_short"] = _how_short(r, entry["template"])
            if not r["messages"]:
                entry["how"] = ("a call you make yourself" if r["call"] else
                                "no channel with consent on record: a card or a word when you next see them")
            elif entry["template"] and entry["template"]["auto_ok"]:
                entry["how"] = "your approved birthday template by %s" % (
                    "text" if entry["template"]["channel"] == "sms" else entry["template"]["channel"])
            elif entry["template"]:
                entry["how"] = ("your approved birthday template by %s, sent from your own %s with your okay "
                                "(their consent on file isn't the written kind a send without asking needs)" % (
                                    "text" if entry["template"]["channel"] == "sms" else entry["template"]["channel"],
                                    "phone" if entry["template"]["channel"] in ("sms", "whatsapp") else "email"))
            else:
                entry["how"] = "a new note by %s for your okay (no approved birthday template for that channel)" % (
                    "text" if r["messages"][0] == "sms" else r["messages"][0])
            out.append(entry)
    out.sort(key=lambda e: (e["date"], e["name"]))
    held.sort(key=lambda e: (e["date"], e["name"]))
    names = ", ".join("%s (%s)" % (e["name"], e["date_words"]) for e in out)
    held_say = " ".join("Held: %s (%s), %s." % (e["name"], e["date_words"], e["held"]) for e in held)
    res = {"result": "ok", "from": start_d.isoformat(), "to": end.isoformat(), "from_words": words(start_d),
           "to_words": words(end), "birthdays": out, "held": held, "count": len(out),
           "names": [e["name"] for e in out], "held_say": held_say, "cannot_check": cannot,
           "say": ("Birthdays %s to %s: %s." % (words(start_d), words(end), names)) if out else
                  ("No birthdays on file from %s to %s." % (words(start_d), words(end))),
           "scheduled": False,
           "scheduling_note": "Nothing is scheduled. Insured OS has no timer of its own; a note goes when you "
                              "(or I, with you there) send it on the day, or when your texting tool confirms "
                              "it scheduled it."}
    return _with_unreadable(res, bk)


# ---------------------------------------------------------------- conversion radar


def conversion_radar(data_dir, today, months: int = 12) -> Dict[str, object]:
    t = today if isinstance(today, date) else _day(today)
    if t is None:
        raise CareError("Give today's date as YYYY-MM-DD.")
    end = add_months(t, months)
    inside, missing = [], []
    bk = book(data_dir)
    for hh in bk:
        people = _people_index(hh)
        for pol in hh.get("policies") or []:
            if _s(pol.get("product_type")).lower() != "term" or _s(pol.get("status")).lower() not in LIVE_POLICY:
                continue
            who = people.get(_s(pol.get("insured_person_id"))) or {}
            base = {"policy_id": _s(pol.get("policy_id")), "household": hh["name"],
                    "household_id": hh["household_id"], "insured": _name(who) if who else "",
                    "person_id": _s(pol.get("insured_person_id")), "carrier": _s(pol.get("carrier")),
                    "product": _s(pol.get("product_name")) or "term"}
            dl = _day(pol.get("conversion_deadline"))
            if dl is None:
                missing.append(dict(base, why="no conversion deadline on the record; check the policy or the "
                                              "carrier, nothing is guessed"))
                continue
            if t <= dl <= end:
                base.update(deadline=dl.isoformat(), deadline_words=long_words(dl), days_left=(dl - t).days)
                inside.append(base)
    inside.sort(key=lambda e: e["deadline"])
    return _with_unreadable({"result": "ok", "today": t.isoformat(), "window_end": end.isoformat(), "months": months,
            "policies": inside, "count": len(inside), "missing_deadline": missing,
            "say": ("%d term polic%s with a conversion deadline in the next %d months." %
                    (len(inside), "y" if len(inside) == 1 else "ies", months))}, bk)


# ---------------------------------------------------------------- chargeback at risk (an estimate)


def _realized_chargebacks(data_dir, events, bad: Optional[List[str]] = None) -> Dict[str, List[Dict[str, str]]]:
    """Chargebacks backed by a statement (an event with a statement reference, or a money/chargebacks.csv
    row). One the agent only reported stays in the estimate until the statement shows it."""
    out: Dict[str, List[Dict[str, str]]] = {}
    for e in events:
        if e.get("kind") == "chargeback" and e.get("policy_id") and _statement_backed(e):
            out.setdefault(e["policy_id"], []).append(e)
    for r in _money_file(data_dir, "chargebacks.csv", bad):
        if r.get("policy_id"):
            out.setdefault(r["policy_id"], []).append({"event_id": "money/chargebacks.csv", "amount": r.get("amount"),
                                                       "source_ref": r.get("reason") or "", "event_date": r.get("date")})
    return out


def chargeback_at_risk(data_dir, today) -> Dict[str, object]:
    """Advance commission still inside its chargeback period, from each policy's own private fields. A policy
    missing the advance amount, the chargeback months or the issue date is listed as "can't estimate", never
    filled in. A chargeback already recorded is realized, kept apart and out of the estimate."""
    t = today if isinstance(today, date) else _day(today)
    if t is None:
        raise CareError("Give today's date as YYYY-MM-DD.")
    events = read_events(data_dir)
    bad: List[str] = []
    realized = _realized_chargebacks(data_dir, events, bad)
    concerns = {c["policy_id"]: c for c in payment_watch(data_dir, t)["concerns"]}
    at_risk, cannot = [], []
    total = 0.0
    bk = book(data_dir)
    for hh in bk:
        people = _people_index(hh)
        for pol in hh.get("policies") or []:
            if _s(pol.get("commission_type")).lower() != "advance":
                continue
            pid = _s(pol.get("policy_id"))
            status = _s(pol.get("status")).lower()
            if status in ("not_taken", "pending", "approved"):
                continue
            who = people.get(_s(pol.get("insured_person_id"))) or {}
            base = {"policy_id": pid, "household": hh["name"], "client": _name(who) if who else "",
                    "person_id": _s(pol.get("insured_person_id")), "carrier": _s(pol.get("carrier"))}
            issue = _day(pol.get("issue_date"))
            amt = _money(pol.get("commission_advance_amount"))
            taken = round(sum(abs(_money(e.get("amount")) or 0.0) for e in realized.get(pid, [])), 2)
            if pid in realized and (amt is None or taken <= 0 or taken >= amt):
                continue  # realized, shown in the economics view, never as "at risk"
            months_raw = _s(pol.get("commission_chargeback_months"))
            months = int(months_raw) if months_raw.isdigit() else None
            gaps = [w for w, v in (("issue date", issue), ("advance amount", amt), ("chargeback period", months))
                    if v is None]
            if gaps:
                cannot.append(dict(base, missing=gaps))
                continue
            ends = add_months(issue, months)
            if t >= ends:
                continue
            if taken:
                amt = round(amt - taken, 2)  # a partial chargeback: only what's left is still at risk
            total += amt
            c = concerns.get(pid)
            at_risk.append(dict(base, advance=cents(amt), partly_charged_back=cents(taken) if taken else "",
                                period_ends=ends.isoformat(),
                                period_ends_words=long_words(ends), months=months, status=status,
                                concern=(c or {}).get("what", ""),
                                trace="policy %s: commission_advance_amount, commission_chargeback_months, "
                                      "issue_date" % pid))
    at_risk.sort(key=lambda e: (0 if e["concern"] else 1, e["period_ends"]))
    check_in = [e for e in at_risk if e["concern"]]
    if bad:
        cannot.append({"policy_id": "", "household": "", "client": "", "person_id": "", "carrier": "",
                       "missing": ["%s can't be read" % ", ".join(bad)]})
    return _with_unreadable({"result": "ok", "today": t.isoformat(), "label": "estimate", "policies": at_risk,
            "count": len(at_risk), "total_at_risk": "%.2f" % total, "cannot_estimate": cannot,
            "check_in_this_week": check_in,
            "say": ("Estimate: $%s of advance commission is still inside its chargeback period on %d polic%s. "
                    "This is money that could come back if a policy lapses, not money lost." %
                    ("{:,.2f}".format(total), len(at_risk), "y" if len(at_risk) == 1 else "ies")),
            "not_counted": ("%d polic%s left out: the record is missing what an estimate needs." %
                            (len(cannot), "y" if len(cannot) == 1 else "ies")) if cannot else "",
            "unreadable_money": bad}, bk)


# ---------------------------------------------------------------- payments and lapses


def _last_draft(draft_day: str, t: date) -> Optional[date]:
    try:
        n = int(_s(draft_day))
    except ValueError:
        return None
    if not 1 <= n <= 31:
        return None
    for back in (0, 1):
        m = add_months(date(t.year, t.month, 1), -back)
        try:
            d = date(m.year, m.month, n)
        except ValueError:
            d = add_months(date(m.year, m.month, 1), 1) - timedelta(days=1)
        if d <= t:
            return d
    return None


def _first_draft_due(pol: Dict[str, object]) -> Optional[date]:
    """The first draft day on or after the issue date, or None when either isn't on the record."""
    issue = _day(pol.get("issue_date"))
    try:
        n = int(_s(pol.get("draft_day")))
    except ValueError:
        return None
    if issue is None or not 1 <= n <= 31:
        return None
    for k in range(0, 3):
        m = add_months(date(issue.year, issue.month, 1), k)
        last = (add_months(m, 1) - timedelta(days=1)).day
        d = date(m.year, m.month, min(n, last))
        if d >= issue:
            return d
    return None


def payment_watch(data_dir, today) -> Dict[str, object]:
    """Reported payment problems (concerns) and policies needing a payment check (no carrier information on
    file recently). A check is never a missed payment: it says nothing is on file, and who checks."""
    t = today if isinstance(today, date) else _day(today)
    if t is None:
        raise CareError("Give today's date as YYYY-MM-DD.")
    events = read_events(data_dir)
    by_policy: Dict[str, List[Dict[str, str]]] = {}
    for e in events:
        if e.get("policy_id"):
            by_policy.setdefault(e["policy_id"], []).append(e)
    concerns, checks, lapsed, welcome_has = [], [], [], []
    gone = _deceased(events)
    bk = book(data_dir)
    ledger = _ledger(data_dir)
    for hh in bk:
        people = _people_index(hh)
        for pol in hh.get("policies") or []:
            if _s(pol.get("insured_person_id")) in gone:
                continue  # the claim support task covers the policy of someone who died
            pid = _s(pol.get("policy_id"))
            status = _s(pol.get("status")).lower()
            who = people.get(_s(pol.get("insured_person_id"))) or people.get(_s(pol.get("owner_person_id"))) or {}
            base = {"policy_id": pid, "household": hh["name"], "household_id": hh["household_id"],
                    "client": _name(who) if who else "", "first_name": _first(who) if who else "",
                    "person_id": _s(who.get("person_id")) if who else "", "carrier": _s(pol.get("carrier"))}
            evs = sorted(by_policy.get(pid, []), key=lambda e: (e.get("event_date") or "", e.get("recorded_at") or ""))
            if status == "lapsed":
                lapsed.append(dict(base, what="the record says this policy has lapsed",
                                   source="your client record"))
                continue
            if status not in LIVE_POLICY:
                continue
            bad = [e for e in evs if e.get("kind") in PAYMENT_PROBLEM + ("lapsed",)]
            good = [e for e in evs if e.get("kind") in PAYMENT_OK]
            last_bad = bad[-1] if bad else None
            last_good = good[-1] if good else None
            if last_bad and (last_good is None or (last_good.get("event_date") or "") < (last_bad.get("event_date") or "")):
                verified = last_bad.get("source") in CARRIER_SOURCES
                d = _day(last_bad.get("event_date"))
                kind = last_bad.get("kind")
                what = {"payment_failed": "a payment that didn't go through",
                        "grace_notice": "a grace period notice", "lapse_notice": "a lapse notice",
                        "lapsed": "the carrier's word that the policy lapsed"}.get(kind, kind)
                concerns.append(dict(base, kind=kind, what=what, date=d.isoformat() if d else "",
                                     date_words=words(d), entered=(last_bad.get("recorded_at") or "")[:10],
                                     verified_by_carrier=verified, event_id=last_bad.get("event_id"),
                                     source=last_bad.get("source"),
                                     verify_first=not verified,
                                     say=("%s: %s on %s (%s)." % (base["client"] or pid, what, words(d),
                                          "from the carrier" if verified else "you reported it; not confirmed by "
                                          "the carrier yet"))))
                continue
            ws = welcome_stretch(data_dir, hh, pol, t, ledger)
            if ws["in"]:
                welcome_has.append(dict(base, say=WELCOME_SAY % (base["client"] or hh["name"])))
                continue
            first = _first_draft_due(pol)
            if first is not None and t < first + timedelta(days=3):
                continue  # no premium has drafted yet, so there's nothing to check
            carrier_good = [e for e in good if e.get("source") in CARRIER_SOURCES]
            last_seen = _day(carrier_good[-1].get("event_date")) if carrier_good else None
            mode = _s(pol.get("mode")).lower()
            fresh = FRESH_DAYS.get(mode, FRESH_DEFAULT)
            if last_seen is not None and (t - last_seen).days <= fresh:
                continue
            draft = _last_draft(pol.get("draft_day"), t)
            due = draft + timedelta(days=3) if (draft is not None and draft + timedelta(days=3) > t) else t
            checks.append(dict(base, last_info=last_seen.isoformat() if last_seen else "",
                               last_info_words=long_words(last_seen) if last_seen else "",
                               due=due.isoformat(), due_words=words(due), owner="agent",
                               why=("no payment information from %s on file since %s" % (
                                   base["carrier"] or "the carrier", long_words(last_seen))) if last_seen else
                                   ("no payment information from %s on file" % (base["carrier"] or "the carrier")),
                               claim="not a missed payment: nothing is known either way"))
    concerns.sort(key=lambda c: c["date"])
    checks.sort(key=lambda c: c["due"])
    entered_today = [c for c in concerns if c.get("entered") == t.isoformat() or c.get("date") == t.isoformat()]
    return _with_unreadable({"result": "ok", "today": t.isoformat(), "concerns": concerns, "entered_today": entered_today,
            "checks": checks, "lapsed_on_record": lapsed, "welcome_covers": welcome_has,
            "welcome_say": " ".join(w["say"] for w in welcome_has),
            "say": "%d payment concern%s, %d payment check%s to do." % (
                len(concerns), "" if len(concerns) == 1 else "s", len(checks), "" if len(checks) == 1 else "s"),
            "detected_lapses": [c for c in concerns if c["verified_by_carrier"] and c["kind"] in
                                ("lapse_notice", "lapsed")]}, bk)


# ---------------------------------------------------------------- the service plan (one action, once)


def service_key(purpose: str, subject: str, period: str) -> str:
    """The shared source-event key for one care action. Welcome uses the same shape, so the same action from
    either skill is the same task: service:<purpose>:<policy, person or household id>:<period>."""
    return "service:%s:%s:%s" % (purpose, subject, period)


def _ledger(data_dir) -> Dict[str, Dict[str, str]]:
    """source_event_id -> its newest task line (any skill)."""
    out: Dict[str, Dict[str, str]] = {}
    for row in followups.current_tasks(data_dir).values():
        sid = (row.get("source_event_id") or "").strip()
        if sid:
            out[sid] = row
    return out


# Welcome's purposes that are the same action as one of client-care's (welcome's first-draft check is the first
# payment check). Everything else must match purpose for purpose.
WELCOME_SAME = {"payment_check": ("payment_check", "first_draft"), "checkin_6m": ("checkin_6m",),
                "referral_ask": ("referral_ask",), "annual_review": ("annual_review",), "birthday": ("birthday",)}


def _same_period(purpose: str, a: str, b: str) -> bool:
    """Monthly items match on the month (welcome may key its first-draft check on the day); the 6-month
    check-in matches whatever day either skill planned it; the rest must be the same period."""
    if purpose == "checkin_6m":
        return True
    if purpose == "payment_check":
        return a[:7] == b[:7]
    return a == b


def _welcome_same(ledger, purpose: str, subject: str, period: str) -> Optional[Dict[str, str]]:
    """welcome's task for the same action: the shared key service:<purpose>:<subject>:<period>, the same
    subject (a policy or a person, never just the household) and the same period. Open tasks count; a done or
    skipped one counts only inside that same period, and the caller says it as done or cancelled."""
    same = WELCOME_SAME.get(purpose, (purpose,))
    for sid, row in ledger.items():
        if (row.get("source_skill") or "") != "welcome":
            continue
        parts = sid.split(":")
        if len(parts) != 4 or parts[0] != "service":
            continue
        if parts[1] not in same or parts[2] != subject:
            continue
        open_ = (row.get("status") or "") not in ("completed", "cancelled")
        if parts[1] == "first_draft" and open_:
            return row  # welcome's open first-draft check is this policy's check, whatever day it's keyed on
        if _same_period(purpose, parts[3], period):
            return row
    return None


# Actions that only reach the carrier (the agent checks a portal or calls the carrier): a stop never holds them.
CARRIER_ONLY = ("payment_verify", "payment_check")


def service_plan(data_dir, today, days: int = 14, now: Optional[datetime] = None) -> Dict[str, object]:
    t = today if isinstance(today, date) else _day(today)
    if t is None:
        raise CareError("Give today's date as YYYY-MM-DD.")
    end = t + timedelta(days=max(int(days), 1) - 1)
    ledger = _ledger(data_dir)
    events = read_events(data_dir)
    gone = _deceased(events)
    actions: List[Dict[str, object]] = []
    held: List[Dict[str, object]] = []
    reach_cache: Dict[str, Dict[str, object]] = {}

    def _reach(pid):
        if pid not in reach_cache:
            reach_cache[pid] = reach(data_dir, pid)
        return reach_cache[pid]

    def _hold_reason(purpose, person_id, channel):
        """Why a person-facing action can't go on the list, or "" (carrier-only work is never held)."""
        if purpose in CARRIER_ONLY or not person_id:
            return ""
        r = _reach(person_id)
        if r["unreadable"]:
            return "the safety logs can't be read, so nothing to them goes on the list until they can"
        if r["stopped_everywhere"]:
            return "a stop on every channel is on file, so nothing to them goes on the list"
        if channel and channel in r["stopped_channels"]:
            return "a stop on %s is on file" % _CH_WORDS.get(channel, channel)
        return ""

    def add(purpose, subject, period, person_id, household_id, text, due, why, task_purpose="service",
            channel=""):
        key = service_key(purpose, subject, period)
        _private_free(text, "task text")
        a = {"key": key, "purpose": purpose, "person_id": person_id, "household_id": household_id, "text": text,
             "due": due.isoformat(), "due_words": words(due), "owner": "agent", "why": why,
             "task_purpose": task_purpose, "channel": channel}
        reason = _hold_reason(purpose, person_id, channel)
        if reason:
            a["state"] = "held"
            a["held"] = reason
            held.append(a)
            return
        row = ledger.get(key)
        if row is None:
            w = _welcome_same(ledger, purpose, subject, period)
            if w is not None:
                st = w.get("status") or ""
                a["state"] = {"completed": "done", "cancelled": "cancelled"}.get(st, "welcome_has_it")
                a["task_status"] = st
                a["task_id"] = w.get("task_id")
                a["by"] = "welcome"
                actions.append(a)
                return
        if row is not None:
            st = row.get("status") or ""
            a["state"] = {"completed": "done", "cancelled": "cancelled"}.get(st, "on_file")
            a["task_status"] = st
            a["task_id"] = row.get("task_id")
            if st == "completed":
                a["done_ref"] = row.get("completion_ref") or ""
        else:
            a["state"] = "new"
        actions.append(a)

    pw = payment_watch(data_dir, t)
    claim_households = {hh["household_id"] for hh in book(data_dir) if _claim_open(hh, events)}
    for c in pw["concerns"]:
        period = c["date"] or t.isoformat()
        if c["household_id"] in claim_households:
            # A family with an open claim gets the carrier-side check, not a call about money.
            add("payment_verify", c["policy_id"], period, c["person_id"], c["household_id"],
                "Confirm with %s where %s's payment stands" % (c["carrier"] or "the carrier",
                                                              c["first_name"] or "the client"),
                t, "%s (the family has an open claim, so no call about it now)" % c["what"])
            continue
        if c["verified_by_carrier"]:
            add("payment_rescue", c["policy_id"], period, c["person_id"], c["household_id"],
                "Call %s about the payment the carrier flagged, with a save plan" % (c["first_name"] or "the client"),
                t, "the carrier reported %s" % c["what"], channel="call")
        else:
            add("payment_verify", c["policy_id"], period, c["person_id"], c["household_id"],
                "Confirm with %s whether %s's payment went through" % (c["carrier"] or "the carrier",
                                                                       c["first_name"] or "the client"),
                t, "you reported %s; the carrier hasn't confirmed it" % c["what"])
            add("payment_rescue", c["policy_id"], period, c["person_id"], c["household_id"],
                "Call %s about the payment, with a save plan" % (c["first_name"] or "the client"), t,
                "you reported %s" % c["what"], channel="call")
    # One payment check per person and carrier (two policies with one carrier are one look at the portal),
    # and none where a concern is already open with that carrier: its verify or rescue task covers it.
    flagged = {(c["person_id"], c["carrier"]) for c in pw["concerns"]}
    for group in _check_groups(pw["checks"], flagged):
        c = group[0]
        due = min(_day(g["due"]) for g in group)
        if due is None or due > end:
            continue
        # Keyed on the lowest policy id in the group, so the key doesn't change as draft days pass.
        add("payment_check", min(g["policy_id"] for g in group), due.strftime("%Y-%m"), c["person_id"], c["household_id"],
            "Check with %s that %s's premium payment%s went through" % (
                c["carrier"] or "the carrier", c["first_name"] or "the client", "s" if len(group) > 1 else ""),
            due, c["why"] + (" (%d policies)" % len(group) if len(group) > 1 else ""))
    for c in pw["lapsed_on_record"]:
        if c["household_id"] in claim_households:
            continue
        add("lapse_followup", c["policy_id"], t.strftime("%Y"), c["person_id"], c["household_id"],
            "Reach out to %s about the lapsed coverage and whether reinstatement is possible" %
            (c["first_name"] or "the client"), t, c["what"], channel="call")
    for b in birthdays_between(data_dir, t, days, now=now)["birthdays"]:
        d = _day(b["date"])
        add("birthday", b["person_id"], b["date"][:4], b["person_id"], b["household_id"],
            "Birthday note to %s: %s" % (b["first_name"], b["how_short"]), d, "birthday on %s" % b["date_words"],
            task_purpose="reminder", channel=(b.get("template") or {}).get("channel", ""))
    bk = book(data_dir)
    for hh in bk:
        if hh.get("unreadable"):
            continue
        living = [_s(p.get("person_id")) for p in hh.get("people") or []
                  if _s(p.get("person_id")) and _s(p.get("person_id")) not in gone]
        claim = _claim(hh, events)
        if claim is not None:
            primary = next((x for x in [_s(hh["household"].get("primary_person_id"))] + living
                            if x and x not in gone), "")
            add("claim_support", claim["ref"], claim["period"] or "claim", primary, hh["household_id"],
                "Claim support for the %s family: go through the claim checklist with them" %
                hh["name"].replace(" household", ""), t,
                "a claim is open or a death was reported")
            continue
        primary = _s(hh["household"].get("primary_person_id"))
        if not primary or primary in gone:
            primary = living[0] if living else ""
        if not primary:
            continue
        live = [p for p in hh.get("policies") or [] if _s(p.get("status")).lower() in LIVE_POLICY
                and _s(p.get("insured_person_id")) not in gone]
        if not live:
            continue
        # The 6-month check-in (client care's), one per person inside the window even with two new policies,
        # keyed on the lowest policy id so a rerun matches.
        six_by_person: Dict[str, List[Tuple[date, str, date]]] = {}
        for p in live:
            issue = _day(p.get("issue_date"))
            if issue is None:
                continue
            six = add_months(issue, CHECKIN_6M_MONTHS)
            if t - timedelta(days=30) <= six <= end:
                who = _s(p.get("insured_person_id")) or primary
                six_by_person.setdefault(who, []).append((six, _s(p.get("policy_id")), issue))
        for who, items in six_by_person.items():
            six, _pid, issue = min(items)
            first = next((_first(x) for x in hh.get("people") or [] if _s(x.get("person_id")) == who), "")
            add("checkin_6m", min(i[1] for i in items), six.isoformat(), who, hh["household_id"],
                "6-month check-in with %s: how the coverage is sitting, any changes at home" % (first or "the client"),
                max(six, t), "six months since the policy was issued on %s" % long_words(issue), channel="call")
        review = _day(hh["household"].get("next_review"))
        due = None
        why = ""
        if review is not None and review <= end:
            due, why = max(review, t) if review < t else review, ("review was due %s" % long_words(review)
                                                                  if review < t else "review due")
        elif review is None:
            for p in live:
                issue = _day(p.get("issue_date"))
                if issue is None or (t - issue).days < 300:
                    continue
                ann = _on_or_after(issue.month, issue.day, t)
                if ann <= end:
                    due, why = ann, "policy anniversary on %s and no review date on file" % words(ann)
                    break
        if due is not None:
            add("annual_review", hh["household_id"], str(due.year), primary, hh["household_id"],
                "Annual review with the %s family: book a time (hand the fact finder to needs analysis)" %
                hh["name"].replace(" household", ""), due, why)
    radar = conversion_radar(data_dir, t, 12)
    for p in radar["policies"]:
        dl = _day(p["deadline"])
        due = max(t, add_months(dl, -CONVERSION_LEAD_MONTHS))
        if due > end:
            continue
        add("conversion", p["policy_id"], p["deadline"][:4], p["person_id"], p["household_id"],
            "Term conversion review with %s before the deadline on %s" % (p["insured"].split(" ")[0] or "the client",
                                                                      p["deadline_words"]),
            due, "conversion deadline %s, %d days away" % (p["deadline_words"], p["days_left"]))
    order = {"payment_rescue": 0, "payment_verify": 1, "claim_support": 2, "lapse_followup": 3, "payment_check": 4,
             "birthday": 5, "checkin_6m": 6, "annual_review": 7, "conversion": 8}
    actions.sort(key=lambda a: (a["due"], order.get(a["purpose"], 9)))
    new = [a for a in actions if a["state"] == "new"]
    for a in actions:
        if a["purpose"] in ("annual_review", "conversion"):
            a["booking_say"] = REVIEW_BOOKING_SAY % a["due_words"]
    has_review = any(a["purpose"] in ("annual_review", "conversion") for a in actions)
    already = len([a for a in actions if a["state"] in ("on_file", "welcome_has_it")])
    held_say = " ".join("Held: %s (%s)." % (a["text"], a["held"]) for a in held)
    return _with_unreadable({
        "result": "ok", "today": t.isoformat(), "to": end.isoformat(), "to_words": words(end),
        "actions": actions, "new": len(new), "held": held, "held_say": held_say,
        "welcome_covers": pw["welcome_covers"], "welcome_say": pw["welcome_say"],
        "review_note": REVIEW_BOOKING_NOTE if has_review else "",
        "already": already,
        "done": len([a for a in actions if a["state"] == "done"]),
        "cancelled": len([a for a in actions if a["state"] == "cancelled"]),
        "say": "%d care action%s due by %s: %d new, %d already on your list, %d done, %d cancelled%s." % (
            len(actions), "" if len(actions) == 1 else "s", words(end), len(new), already,
            len([a for a in actions if a["state"] == "done"]),
            len([a for a in actions if a["state"] == "cancelled"]),
            (", %d held because of a stop or a claim" % len(held)) if held else "")}, bk)


def _check_groups(checks, flagged) -> List[List[Dict[str, object]]]:
    """Payment checks grouped one per person and carrier (one look at the portal), the way the plan and the
    brief both show them; none where a concern with that carrier is already open."""
    grouped: Dict[Tuple[str, str], List[Dict[str, object]]] = {}
    for c in checks:
        if (c["person_id"], c["carrier"]) in flagged:
            continue
        grouped.setdefault((c["person_id"], c["carrier"]), []).append(c)
    return list(grouped.values())


def write_plan(data_dir, plan: Dict[str, object], now: Optional[datetime] = None,
               dry_run: bool = False) -> Dict[str, object]:
    """Add the plan's new actions to the task list through follow-up's task writer (replay-safe)."""
    added, kept, asked = [], [], []
    for a in plan["actions"]:
        if a["state"] != "new":
            continue
        try:
            res = followups.add_task(data_dir, a["text"], person_id=a["person_id"] or None, due=a["due"],
                                     source_event_id=a["key"], source_skill="client-care", owner="agent",
                                     channel=a.get("channel") or "", purpose=a["task_purpose"], now=now,
                                     dry_run=dry_run)
        except followups.FollowUpError as exc:
            asked.append({"key": a["key"], "message": str(exc)})
            continue
        if res.get("result") == "added":
            added.append(dict(a, task_id=res["task"].get("task_id")))
            a["state"] = "added"
        elif res.get("result") == "possible_duplicate":
            asked.append({"key": a["key"], "message": res.get("message"), "task": res.get("task")})
        else:
            kept.append(a["key"])
    return {"result": "ok", "added": added, "count": len(added), "already_on_file": kept, "needs_a_look": asked,
            "dry_run": dry_run,
            "say": "%d care task%s added to your list%s." % (len(added), "" if len(added) == 1 else "s",
                                                            " (dry run, nothing saved)" if dry_run else "")}


# ---------------------------------------------------------------- the morning items


CALL_OUTLINE = [
    "Open with care, not the bill: you're checking in because you saw something about their payment.",
    "Ask what changed, and listen. A new bank card, a tight month and a missed letter are all common.",
    "Explain plainly what keeps the coverage going and what the carrier needs, without pressure.",
    "Offer the options the carrier really has (a new draft date, a different payment method, a smaller "
    "plan) and let them choose. Never promise the carrier will reinstate or keep a rate.",
    "Agree on one next step and a day, then record what happened.",
]


def brief(data_dir, today, now: Optional[datetime] = None) -> Dict[str, object]:
    """What the daily brief shows from client care: payment concerns (entered today first), checks due,
    birthdays today, reviews and conversions coming up. People held by a stop or a claim get no call outline."""
    t = today if isinstance(today, date) else _day(today)
    if t is None:
        raise CareError("Give today's date as YYYY-MM-DD.")
    pw = payment_watch(data_dir, t)
    plan = service_plan(data_dir, t, 7, now=now)
    bdays = birthdays_between(data_dir, t, 1, now=now)["birthdays"]
    held_people = {a["person_id"]: a["held"] for a in plan["held"] if a["purpose"] == "payment_rescue"}
    lines, callable_concerns = [], []
    for c in pw["entered_today"] + [c for c in pw["concerns"] if c not in pw["entered_today"]]:
        if c["person_id"] in held_people:
            lines.append("Payment: %s Check with the carrier only: %s, so no call or message." % (
                c["say"], held_people[c["person_id"]]))
        else:
            lines.append("Payment: " + c["say"])
            callable_concerns.append(c)
    flagged = {(c["person_id"], c["carrier"]) for c in pw["concerns"]}
    for group in _check_groups(pw["checks"], flagged):
        c = group[0]
        if min(g["due"] for g in group) <= t.isoformat():
            lines.append("Check: %s, %s%s (%s)." % (c["client"] or c["policy_id"], c["why"],
                                                    " (%d policies)" % len(group) if len(group) > 1 else "",
                                                    c["claim"]))
    for b in bdays:
        lines.append("Birthday today: %s (%s)." % (b["name"], b["how"]))
    for a in plan["actions"]:
        if a["purpose"] in ("annual_review", "conversion", "checkin_6m") and a["state"] not in ("done", "cancelled"):
            lines.append("%s, by %s." % (a["text"], a["due_words"]))
    out = {"result": "ok", "today": t.isoformat(), "lines": lines, "concerns": pw["concerns"],
           "entered_today": pw["entered_today"], "call_outline": CALL_OUTLINE if callable_concerns else [],
           "held_say": plan["held_say"], "welcome_say": pw["welcome_say"],
           "say": lines[0] if lines else "Nothing from client care needs you today."}
    return _with_unreadable(out, book(data_dir))


# ---------------------------------------------------------------- observed economics (OP12, bounded)


def _money_file(data_dir, name: str, bad: Optional[List[str]] = None) -> List[Dict[str, str]]:
    """Rows of money/<name>. A file that can't be read is named in bad (never read as zero)."""
    p = Path(data_dir) / "money" / name
    if not p.is_file():
        return []
    try:
        return records.read_csv(p)
    except records.UnreadableFileError:
        if bad is not None:
            bad.append("money/" + name)
        return []


def _statement_backed(e: Dict[str, str]) -> bool:
    return e.get("source") in ("carrier_statement", "carrier_feed", "carrier_portal") and bool(e.get("source_ref"))


def _in(d: Optional[date], start: Optional[date], end: Optional[date]) -> bool:
    if d is None:
        return False
    return (start is None or d >= start) and (end is None or d <= end)


def _case_tops(path: Path) -> Dict[str, str]:
    """Top-level keys of a case file's frontmatter (the nested requirement list is skipped)."""
    out: Dict[str, str] = {}
    try:
        fm, _body = records.split_frontmatter(records.read_text(path))
    except (OSError, records.UnreadableFileError):
        return out
    for line in (fm if isinstance(fm, list) else str(fm or "").splitlines()):
        if not line or line[0] in " -\t#":
            continue
        k, sep, v = line.partition(":")
        if sep:
            out[k.strip()] = v.strip().strip("'\"")
    return out


def economics(data_dir, date_from=None, date_to=None, today=None) -> Dict[str, object]:
    start = _day(date_from) if date_from else None
    end = _day(date_to) if date_to else None
    lines: List[Dict[str, object]] = []
    # Lead spend: lead-engine's scorecard, never re-counted here.
    from . import leads
    try:
        sc = leads.scorecard(data_dir, date_from=start, date_to=end)
        tot = sc.get("total") or {}
        spend_known = _money(tot.get("spend_known"))
        no_cost = int(tot.get("no_cost") or 0)
        lead_n = int(tot.get("leads") or 0)
    except Exception:  # noqa: BLE001  a missing or odd lead file is "unknown", never zero
        spend_known, no_cost, lead_n = None, 0, 0
    spend = {"line": "lead_spend", "label": "Lead spend (from your lead records)", "amount": cents(spend_known),
             "observed": True, "complete": no_cost == 0 and spend_known is not None and lead_n > 0,
             "trace": "%d lead%s in your lead list%s" % (lead_n, "" if lead_n == 1 else "s",
                                                         ", %d with no cost on file (left out, not guessed)" % no_cost
                                                         if no_cost else "")}
    if lead_n == 0:
        spend["amount"] = ""
        spend["trace"] = "no lead records in this period, so lead spend is unknown (not counted as zero)"
    lines.append(spend)
    # Submissions and issued: counts, no money.
    subs = []
    cases = Path(data_dir) / "cases"
    if cases.is_dir():
        for f in sorted(cases.glob("*.md")):
            top = _case_tops(f)
            if _in(_day(top.get("submitted")), start, end):
                subs.append(top.get("case_id") or f.stem)
    lines.append({"line": "submitted", "label": "Applications submitted", "count": len(subs), "observed": True,
                  "trace": ", ".join(subs) or "no case files with a submitted date in this period"})
    issued = []
    for hh in book(data_dir):
        for pol in hh.get("policies") or []:
            if _s(pol.get("status")).lower() in LIVE_POLICY + ("lapsed", "claim") and _in(_day(pol.get("issue_date")),
                                                                                       start, end):
                issued.append(_s(pol.get("policy_id")))
    lines.append({"line": "issued", "label": "Policies issued", "count": len(issued), "observed": True,
                  "trace": ", ".join(issued) or "no policies with an issue date in this period"})
    # Money in, with paid evidence only.
    events = [e for e in read_events(data_dir) if _in(_day(e.get("event_date")), start, end)]
    paid, unproven, unproven_cb, refunds, charge = [], [], [], [], []
    bad: List[str] = []
    for e in events:
        amt = _money(e.get("amount"))
        if amt is None:
            continue
        amt = abs(amt)  # older lines may carry a sign; the kind says which way the money went
        item = {"amount": cents(amt), "policy_id": e.get("policy_id"), "date": e.get("event_date"),
                "trace": "%s (%s%s)" % (e.get("event_id"), (e.get("source") or "").replace("_", " "),
                                        ", " + e["source_ref"] if e.get("source_ref") else "")}
        k = e.get("kind")
        evidence = _statement_backed(e)
        if k in MONEY_IN:
            (paid if evidence else unproven).append(item)
        elif k == "refund":
            (refunds if evidence else unproven_cb).append(dict(item, kind="refund"))
        elif k == "chargeback":
            (charge if evidence else unproven_cb).append(dict(item, kind="chargeback"))
    for r in _money_file(data_dir, "commissions.csv", bad):
        amt = _money(r.get("amount"))
        if amt is None or not _in(_day(r.get("date")), start, end):
            continue
        item = {"amount": cents(abs(amt)), "policy_id": r.get("policy_id"), "date": r.get("date"),
                "trace": "money/commissions.csv (%s)" % (r.get("statement_ref") or "no statement reference")}
        if amt < 0:
            # A minus on a commission line is money going back: never counted as income, and not guessed as a
            # chargeback either. The agent checks the statement.
            unproven_cb.append(dict(item, kind="negative commission line, check the statement"))
            continue
        (paid if _s(r.get("statement_ref")) else unproven).append(item)
    for r in _money_file(data_dir, "chargebacks.csv", bad):
        amt = _money(r.get("amount"))
        if amt is not None and _in(_day(r.get("date")), start, end):
            charge.append({"amount": cents(abs(amt)), "policy_id": r.get("policy_id"), "date": r.get("date"),
                           "trace": "money/chargebacks.csv"})

    def total(items):
        return round(sum(float(i["amount"]) for i in items), 2)

    lines.append({"line": "paid", "label": "Commission paid (statement on file)", "amount": cents(total(paid)),
                  "observed": True, "items": paid})
    lines.append({"line": "refunds", "label": "Commission refunded to the carrier (statement on file)",
                  "amount": cents(total(refunds)), "observed": True, "items": refunds,
                  "note": "commission you paid back outside a chargeback (a policy not taken, a cancelled "
                          "advance); taken off the net"})
    lines.append({"line": "chargebacks", "label": "Chargebacks taken (statement on file)",
                  "amount": cents(total(charge)), "observed": True, "items": charge})
    if unproven:
        lines.append({"line": "not_counted", "label": "Money in reported but no statement yet (not counted)",
                      "amount": cents(total(unproven)), "observed": False, "items": unproven})
    if unproven_cb:
        lines.append({"line": "not_counted_chargebacks",
                      "label": "Chargebacks reported but no statement yet (not counted, still in the estimate)",
                      "amount": cents(total(unproven_cb)), "observed": False, "items": unproven_cb})
    net = None
    if spend["complete"] and not bad:
        net = round(total(paid) - total(charge) - total(refunds) - (spend_known or 0.0), 2)
    t = (today if isinstance(today, date) else _day(today)) or end or records.agent_today(data_dir)
    risk = chargeback_at_risk(data_dir, t)
    return _with_unreadable({"result": "ok", "from": start.isoformat() if start else "", "to": end.isoformat() if end else "",
            "lines": lines, "observed_net": cents(net), "unreadable_money": bad,
            "unreadable_money_say": ("I can't read %s, so the money view leaves it out and works out no net. "
                                     "Unknown is never zero." % ", ".join(bad)) if bad else "",
            "observed_net_note": ("Paid with a statement, minus chargebacks and refunds taken, minus lead spend. Nothing "
                                  "estimated is in it.") if net is not None else
                                 ("Not worked out: a money file can't be read, and nothing is guessed." if bad else
                                  "Not worked out: lead spend isn't complete (no lead records in this period, or "
                                  "some leads have no cost on file), and nothing is guessed."),
            "estimate": {"label": "Estimate, not a loss", "at_risk": risk["total_at_risk"],
                         "policies": risk["count"], "cannot_estimate": len(risk["cannot_estimate"])},
            "limits": "Only what your records show. No forecast, no income figure and no tax figure; full money "
                      "tracking (commission statements, expenses, QuickBooks) comes in a later version."},
            book(data_dir))


# ---------------------------------------------------------------- family protection report


def _family_words(e: Dict[str, object]) -> str:
    """A line written to the family about someone without coverage on file. The household map's
    next_conversation is coaching for the agent and never goes on the family's page."""
    first = (_s(e.get("name")).split(" ") or [""])[0] or "Someone in the family"
    why = _s(e.get("why"))
    if why == "coverage on file has ended":
        return ("%s's coverage with us has ended. If you'd like to talk through what's possible now, we're "
                "here." % first)
    if why == "annuity only, no life coverage":
        return ("%s has an annuity with us but no life coverage yet. If that's something you'd like to talk "
                "about, we're here." % first)
    return "%s isn't covered with us yet. If that's something you'd like to talk about, we're here." % first


def family_report(data_dir, which: str, today) -> Dict[str, object]:
    t = today if isinstance(today, date) else _day(today)
    if t is None:
        raise CareError("Give today's date as YYYY-MM-DD.")
    folder = households.find_household(data_dir, which)
    m = households.household_map(folder, today=t, data_dir=data_dir)
    name = m["household"]["name"]
    events = read_events(data_dir)
    gone = _deceased(events)
    hh_book = next((h for h in book(data_dir) if h.get("slug") == m["household"]["slug"]), None)
    grieving = bool(m.get("claims")) or (hh_book is not None and _claim_open(hh_book, events)) or \
        any(_s(x.get("person_id")) in gone for x in (hh_book or {}).get("people") or [])
    out = ["# Family protection summary: %s" % name, "", "Prepared %s." % long_words(t), "",
           "## What you have", ""]
    changed = []
    for e in m["covered"] + m["in_progress"] + m.get("claims", []):
        for p in e["policies"]:
            bits = [b for b in (p["product"], p["carrier"], p["face_amount"] and "coverage of %s" % p["face_amount"])
                    if b]
            out.append("- %s: %s (%s)." % (e["name"], ", ".join(bits), p["status_words"]))
            issue = _day(p.get("issue_date"))
            if issue is not None and t - timedelta(days=365) <= issue <= t:
                changed.append("- New this year: %s for %s." % (p["product"], e["name"]))
            dl = _day(p.get("conversion_deadline"))
            if dl is not None and t <= dl <= add_months(t, 24) and not grieving:
                changed.append("- %s's term coverage can be converted until %s. Worth talking through before "
                               "then." % (e["name"].split(" ")[0], long_words(dl)))
            if p.get("beneficiaries") and not grieving:
                names = ", ".join(b["person"] for b in p["beneficiaries"])
                out.append("  Beneficiaries on file: %s. Still right?" % names)
    if len(out) == 6:
        out.append("- No coverage on file yet.")
    out += ["", "## What changed or is coming up", ""] + (changed or ["- Nothing new this year."])
    out += ["", "## Things to think about", ""]
    if grieving:
        out.append("- No new conversations now. We're here to help with the claim.")
    else:
        for e in m["next_conversations"]:
            out.append("- " + _family_words(e))
        out.append("- Have there been changes at home (a move, a new job, a new baby, a marriage)? Tell us, so "
                   "your coverage keeps up with your life.")
    out += ["", "This summary leaves out policy numbers and payment details on purpose. For those, look at your "
                "policy or the carrier's website, or ask us. It isn't tax or legal advice; for those questions, "
                "talk to a tax professional or an attorney."]
    text = "\n".join(out) + "\n"
    from .compliance import content
    _fixed, found = content.scan_sensitive(text, "email")
    if any(f.get("severity") in ("blocked", "fixed") for f in found) or content.scan_health(text, "email"):
        raise CareError("The summary picked up a private detail from the records, so it wasn't made. Check the "
                        "household file for a policy number or a health note in the wrong field.")
    return {"result": "ok", "household": name, "slug": m["household"]["slug"], "text": text,
            "file_name": "family-report-%s.md" % t.isoformat(),
            "private_left_out": ["policy numbers", "premiums and draft dates", "commission", "health notes"]}


def save_report(data_dir, rep: Dict[str, object], dry_run: bool = False) -> Dict[str, object]:
    p = Path(data_dir) / "clients" / rep["slug"] / rep["file_name"]
    if not dry_run:
        p.write_text(rep["text"], encoding="utf-8")
    return {"saved": not dry_run, "where": "the household's folder"}


# ---------------------------------------------------------------- approved reminder templates


def add_template(data_dir, text: str, purpose: str, channel: str, person_id: str, check_ref: str,
                 check_result: str, agent_approved: bool, template_id: str = "", today=None,
                 now: Optional[datetime] = None, dry_run: bool = False) -> Dict[str, object]:
    """One new row in rules/approved-templates.md. Only a reminder purpose (birthday, review due, payment
    date), only with the agent's yes, and only for words the compliance check passed for a real person: the
    checked message must be the template with {first_name} filled in with that person's first name."""
    from . import drafts
    purpose = _purpose_key(purpose)
    if purpose not in REMINDER_PURPOSES:
        raise CareError("Only reminder templates can be approved to go without asking each time: a birthday "
                        "note, a review reminder or a payment date reminder.")
    if not agent_approved:
        raise CareError("A template is saved only after the agent says yes to it as a template.")
    ch = {"text": "sms"}.get(_s(channel).lower(), _s(channel).lower())
    if ch not in MESSAGE_CHANNELS:
        raise CareError("A reminder template is for text, email or WhatsApp.")
    body = " ".join(_s(text).split())
    if "{first_name}" not in body:
        raise CareError("Put {first_name} where the person's name goes, so the template fits everyone.")
    if "|" in body:
        raise CareError("A template can't hold the | character (it splits the table).")
    _private_free(body.replace("{first_name}", "Sam"), "template")
    p = identity.resolve(data_dir, person_id=person_id)
    if not p.found:
        raise CareError("I can't find the person the check was run for.")
    filled = fill_template(body, followups.first_name(p))
    if _s(check_result).lower() not in ("pass",):
        raise CareError("Only words that passed the check cleanly can become a template.")
    try:
        drafts.verify_check(data_dir, check_ref, "pass", ch, person_id, dry_run=dry_run, real_now=now, text=filled)
    except drafts.DraftError as exc:
        raise CareError(str(exc))
    rows = _templates(data_dir)
    for r in rows:
        if r["text"] == body and r["channel"] == ch:
            return {"result": "already_on_file", "written": 0, "template_id": r["template_id"],
                    "message": "That exact template is already approved."}
    taken = {r["template_id"].lower() for r in rows}
    tid = _s(template_id) or purpose.replace("_", "-") + ("-" + ch if ch != "sms" else "")
    base, n = tid, 2
    while tid.lower() in taken:
        tid, n = "%s-%d" % (base, n), n + 1
    t = _day(today) if today else records.agent_today(data_dir, now)
    path = Path(data_dir) / "rules" / "approved-templates.md"
    if not path.is_file():
        raise CareError("Your approved templates list is missing. Run the setup check to put it back.")
    line = "| %s | %s | %s | %s | %s |" % (tid, purpose.replace("_", " "), ch, body, t.isoformat())
    if not dry_run:
        from . import paths
        text0 = path.read_text(encoding="utf-8")
        lines = text0.splitlines()
        # Insert right after the table's last row, so the line lands inside the table the check reads.
        last = max((i for i, ln in enumerate(lines) if ln.strip().startswith("|")), default=None)
        if last is None:
            raise CareError("Your approved templates list has no table. Run the setup check to put it back.")
        # The table the check reads is the first one; find its end.
        first = next(i for i, ln in enumerate(lines) if ln.strip().startswith("|"))
        j = first
        while j + 1 < len(lines) and lines[j + 1].strip().startswith("|"):
            j += 1
        lines.insert(j + 1, line)
        with paths.file_lock(path):
            paths.write_text_safely(path, "\n".join(lines) + "\n")
    return {"result": "added", "written": 0 if dry_run else 1, "template_id": tid, "purpose": purpose,
            "channel": ch, "approved_on": t.isoformat(),
            "say": "Saved as your approved %s template for %s. From now on it can go through your texting tool "
                   "without asking you each time, only to people who agreed to that channel, and it's checked "
                   "again as it goes." % (purpose.replace("_", " "), "texts" if ch == "sms" else ch)}


# ---------------------------------------------------------------- removing a family (client-profiles' forget)


def forget_events(data_dir, household_id: str, person_ids, dry_run: bool = False) -> Dict[str, object]:
    """What "delete everything about this family" does to care/service-events.csv: every service line about
    the household or its people goes (payment problems, life events, notes). Money lines (commission,
    advance, chargeback, refund) are the agent's business records: they stay with the policy id and amount,
    but lose the household, the person and the note. Returns the counts; writes nothing on a dry run."""
    from . import paths
    p = events_path(data_dir)
    ids = {i for i in (person_ids or []) if i}
    if not p.is_file():
        return {"removed": 0, "kept_money_unlinked": 0}
    rows = records.read_csv(p)
    keep, removed, unlinked = [], 0, 0
    for r in rows:
        mine = (household_id and r.get("household_id") == household_id) or (r.get("person_id") in ids)
        if not mine:
            keep.append(r)
        elif r.get("kind") in MONEY_KINDS:
            keep.append(dict(r, household_id="", person_id="", note=""))
            unlinked += 1
        else:
            removed += 1
    if not dry_run and (removed or unlinked):
        import io
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=EVENT_HEADER, extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        for r in keep:
            w.writerow(r)
        with paths.file_lock(p):
            paths.write_text_safely(p, buf.getvalue())
    return {"removed": removed, "kept_money_unlinked": unlinked}
