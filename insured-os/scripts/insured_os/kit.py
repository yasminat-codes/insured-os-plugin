"""Insured Welcome (welcome skill, OP11 and OP01): the new family checklist, its stage, the early service
actions after a policy is approved, and the family's checklist page.

Files it writes, all in the agent's data folder (never the plugin folder):
- clients/<slug>/kit-checklist.md   the family's checklist for one policy (a further policy in the same
                                    household gets kit-checklist-<policy_id>.md), one line per item, with
                                    done/skipped and the proof or reason, and that policy's stage (kit_status).
                                    Written only by this module.
- clients/<slug>/household.md       the household's kit_status line, kept for older readers: the stage of the
                                    policy worked on last. client-care gates per policy (policy_stage).
- tasks.csv                         early service actions, through follow-up's task tool (followups.add_task),
                                    so there is one task list. Each task carries the key shared with
                                    client-care, service:<purpose>:<policy_id>:<period> (period = its due date,
                                    or "undated"), and both skills read each other's tasks by it, so the same
                                    action is never on file twice (OP11).
- logs/operations.jsonl             a reminder is "scheduled" only with a receipt from the scheduler that
                                    really holds it (operations.record, action "schedule"), and it sends on its
                                    own only when the automated check cleared that exact approved template.

What it never does: send, book or schedule anything; say a payment was missed or a policy lapsed (it has no
carrier payment feed, so a draft date makes a check to do, not a detected problem); put a policy number,
health detail, underwriting class, Social Security, bank or ID number on a page, in a task or in a reason.
A stop closes what it covers (messages, and calls when calls are stopped) as skipped, and any message the
agent's own scheduler still holds comes back as a line telling them to cancel it there.

Who owns what (team lead decision with client-care, 2026-11-22, see OWNERS):
- welcome: the delivery meeting, confirming the first draft went through (a check with the carrier), the
  five education messages over the first 60 days, the referral ask and the 30-day check-in. That is stages
  C and D. A policy leaves stage D when every welcome item is done, skipped or closed by a stop.
- client-care: the 6-month check-in and everything after (stage E), any payment problem or lapse notice at
  any time, birthdays, annual reviews, conversion deadlines, claims.

Standard library only.
"""

import calendar
import re
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import followups, households, operations, paths, records, sequences

KIT_FILE = "kit-checklist.md"
STAGES = ("not_started", "stage_a", "stage_b", "stage_c", "stage_d", "stage_e")
STAGE_WORDS = {"not_started": "not started", "stage_a": "before the application",
               "stage_b": "during underwriting", "stage_c": "approval and delivery",
               "stage_d": "the first 90 days", "stage_e": "every year after (client-care)"}
MARKS = {" ": "open", "x": "done", "-": "skipped"}

# key, stage, client item?, words. Keys are stable: tasks, the page and the checklist all use them.
ITEMS: List[Tuple[str, str, bool, str]] = [
    ("a_photo_id", "stage_a", True, "Photo ID ready"),
    ("a_bank_ready", "stage_a", True, "Bank details ready for the premium draft, to enter in the secure application, never by text"),
    ("a_beneficiaries", "stage_a", True, "Beneficiary names, birth dates and relationship"),
    ("a_doctors", "stage_a", True, "Doctors and current medications, to enter in the secure application"),
    ("a_existing_coverage", "stage_a", True, "A list of any life insurance or annuities you already have"),
    ("a_draft_date", "stage_a", True, "A premium draft date that works with your paydays"),
    ("a_fact_finder", "stage_a", False, "Fact finder complete"),
    ("a_replacement_q", "stage_a", False, "Replacement question asked"),
    ("a_best_interest", "stage_a", False, "Best-interest worksheet (annuities only)"),
    ("a_case_packet", "stage_a", False, "Case packet built"),
    ("b_exam", "stage_b", True, "Exam booked, if one is needed (the exam company gives the exact instructions)"),
    ("b_phone_interview", "stage_b", True, "Phone interview done, if one is needed"),
    ("b_requirements", "stage_b", False, "Requirements tracked in the case file"),
    ("b_status_updates", "stage_b", False, "Status update sent each time the case moves"),
    ("c_delivery_meeting", "stage_c", False, "Delivery meeting held"),
    ("c_delivery_receipt", "stage_c", False, "Signed delivery receipt"),
    ("c_free_look", "stage_c", True, "Free look period explained"),
    ("c_beneficiaries", "stage_c", True, "Beneficiaries confirmed"),
    ("c_first_draft_date", "stage_c", True, "First draft date confirmed"),
    ("c_policy_stored", "stage_c", True, "Policy stored safely, and an executor or family member told it exists"),
    ("c_portal", "stage_c", True, "The carrier's client portal set up"),
    ("d_first_draft", "stage_d", False, "First draft confirmed with the carrier"),
    ("d_30day", "stage_d", False, "30-day check-in"),
    ("d_edu_1", "stage_d", False, "Education message 1: how your policy works"),
    ("d_edu_2", "stage_d", False, "Education message 2: what your riders do"),
    ("d_edu_3", "stage_d", False, "Education message 3: what happens if a payment is missed"),
    ("d_edu_4", "stage_d", False, "Education message 4: how a claim works"),
    ("d_edu_5", "stage_d", False, "Education message 5: how to change beneficiaries"),
    ("d_referral", "stage_d", False, "A gentle referral ask"),
]
ITEM = {k: (s, c, w) for k, s, c, w in ITEMS}
STAGE_LETTER = {"stage_a": "A. Before the application", "stage_b": "B. During underwriting",
                "stage_c": "C. Approval and delivery", "stage_d": "D. First 90 days"}

# Days after delivery. Education messages: five dates spread over the first 60 days.
EDUCATION_DAYS = (3, 14, 28, 42, 60)
CHECKIN_DAYS = 30
REFERRAL_DAYS = 45
DRAFT_CHECK_GRACE_DAYS = 3
WELCOME_DAYS = 60  # welcome's stretch ends this many days after the policy went in force at the latest
STALE_DAYS = 14

# Early service actions and the one shared task key with client-care (team lead decision, 2026-11-22):
# service:<purpose>:<policy_id>:<period>, period = the task's due date (YYYY-MM-DD), or "undated" for a blocked
# task with no date yet. Welcome owns everything up to and including the 30-day check-in; client-care owns the
# 6-month check-in and everything after, and any payment problem. Both read each other's tasks by this key.
ACTION_PURPOSE: Dict[str, str] = {
    "c_delivery_meeting": "delivery", "d_first_draft": "first_draft", "d_30day": "checkin_30",
    "d_edu_1": "edu_1", "d_edu_2": "edu_2", "d_edu_3": "edu_3", "d_edu_4": "edu_4", "d_edu_5": "edu_5",
    "d_referral": "referral_ask",
}
PURPOSE_ACTION = {v: k for k, v in ACTION_PURPOSE.items()}
OWNERS: Dict[str, str] = dict({p: "welcome" for p in ACTION_PURPOSE.values()}, **{
    "checkin_6m": "client-care", "payment_check": "client-care", "payment_verify": "client-care",
    "payment_rescue": "client-care", "lapse_followup": "client-care", "birthday": "client-care",
    "annual_review": "client-care", "conversion": "client-care", "claim_support": "client-care",
})
# Messages to one person (not tied to one policy): a second policy for the same person reuses the live task.
PER_PERSON = ("d_30day", "d_edu_1", "d_edu_2", "d_edu_3", "d_edu_4", "d_edu_5", "d_referral")
# Actions that are messages to the family (the rest are the agent's own work: a meeting, a check, a call).
MESSAGE_ACTIONS = {"d_edu_1": "service", "d_edu_2": "service", "d_edu_3": "service", "d_edu_4": "service",
                   "d_edu_5": "service", "d_referral": "marketing"}
# Actions that reach the family by phone: a stop on calls closes them.
CALL_ACTIONS = ("d_30day",)
STOP_NOTE = "stop on file"
TASK_WORDS = {
    "c_delivery_meeting": "Hold the delivery meeting",
    "d_first_draft": "Check with the carrier that the first premium draft went through",
    "d_30day": "30-day check-in call",
    "d_edu_1": "Education message 1 of 5: how your policy works",
    "d_edu_2": "Education message 2 of 5: what your riders do",
    "d_edu_3": "Education message 3 of 5: what happens if a payment is missed",
    "d_edu_4": "Education message 4 of 5: how a claim works",
    "d_edu_5": "Education message 5 of 5: how to change beneficiaries",
    "d_referral": "Gentle referral ask",
}
CLOSED_CASE = ("declined", "withdrawn", "postponed", "not_taken")
APPROVED = ("approved", "approved_other", "issued", "in_force", "delivered")


class KitError(ValueError):
    """Something the tool won't do, in plain words."""


# ---------------------------------------------------------------- small helpers


def _s(v) -> str:
    return "" if v is None else str(v).strip()


def _day(v) -> Optional[date]:
    return followups._day(v)


def _words(d: Optional[date]) -> str:
    return followups.weekday_words(d)


def source_event(policy_id: str, action: str, due=None) -> str:
    """The shared task key: service:<purpose>:<policy_id>:<period> (period = due date, or "undated")."""
    d = _day(due) if due is not None else None
    return "service:%s:%s:%s" % (ACTION_PURPOSE.get(action, action), policy_id, d.isoformat() if d else "undated")


def parse_event(event_id) -> Optional[Dict[str, str]]:
    """{"purpose", "subject", "period"} for a shared service key, whoever wrote it. The older welcome key
    (service:<policy_id>:<action>) still reads, so tasks planned before the shared key keep matching."""
    parts = _s(event_id).split(":")
    if len(parts) == 4 and parts[0] == "service":
        return {"purpose": parts[1], "subject": parts[2], "period": parts[3]}
    if len(parts) == 3 and parts[0] == "service" and parts[2] in ACTION_PURPOSE:
        return {"purpose": ACTION_PURPOSE[parts[2]], "subject": parts[1], "period": ""}
    return None


def education_schedule(start) -> List[date]:
    """The five education-message dates, spread over the first 60 days after `start` (the delivery day)."""
    d0 = sequences._as_date(start)
    return [d0 + timedelta(days=n) for n in EDUCATION_DAYS]


def first_draft_from(delivery: date, draft_day) -> Optional[date]:
    """The first draft day on or after delivery, from the policy's draft day of the month. A worked-out
    date, to confirm with the carrier. A draft day of 29 to 31 lands on the last day of a shorter month."""
    try:
        dd = int(str(draft_day).strip())
    except (TypeError, ValueError):
        return None
    if not 1 <= dd <= 31:
        return None

    def on(y, m):
        return date(y, m, min(dd, calendar.monthrange(y, m)[1]))

    cand = on(delivery.year, delivery.month)
    if cand < delivery:
        y, m = (delivery.year + 1, 1) if delivery.month == 12 else (delivery.year, delivery.month + 1)
        cand = on(y, m)
    return cand


# ---------------------------------------------------------------- the household and its records


def household_dir(data_dir, which: str) -> Path:
    return Path(households.find_household(data_dir, which))


def _load(hh_dir: Path) -> Dict[str, object]:
    return households.load_household(hh_dir)


def _pick_policy(hh: Dict[str, object], policy_id: str = "") -> Dict[str, object]:
    pols = list(hh["policies"])
    if policy_id:
        for p in pols:
            if _s(p.get("policy_id")) == policy_id:
                return p
        raise KitError("There's no policy %s in that household." % policy_id)
    live = [p for p in pols if _s(p.get("status")) not in ("lapsed", "surrendered", "claim", "not_taken")]
    if len(live) > 1:
        raise KitError("That household has more than one policy. Say which one (--policy-id): %s."
                       % ", ".join(_s(p.get("policy_id")) for p in live))
    return live[0] if live else {}


def _case_for(data_dir, policy_id: str, household_id: str) -> Dict[str, object]:
    """The case file for this policy (cases/*.md), with the date of its newest dated update line."""
    folder = Path(data_dir) / "cases"
    if not folder.is_dir():
        return {}
    for f in sorted(folder.glob("*.md")):
        try:
            text = records.read_text(f)
        except records.UnreadableFileError:
            continue
        fm, body = records.split_frontmatter(text)
        front = records.parse_key_values(fm)
        if (policy_id and _s(front.get("policy_id")) == policy_id) or \
                (not policy_id and household_id and _s(front.get("household_id")) == household_id):
            dates = re.findall(r"^\s*-\s*(\d{4}-\d\d-\d\d)\s*:", body, re.M)
            front["_updated"] = max(dates) if dates else ""
            front["_file"] = f.name
            front["_body"] = body
            return front
    return {}


def status_facts(data_dir, hh: Dict[str, object], pol: Dict[str, object], today: date) -> Dict[str, object]:
    """Where the policy stands, from which record, and how fresh that is. A newer dated source wins; an
    undated or older one never pulls a newer status back."""
    hid = _s(hh["household"].get("household_id"))
    case = _case_for(data_dir, _s(pol.get("policy_id")), hid)
    pol_status = _s(pol.get("status"))
    pol_asof = _s(pol.get("status_as_of"))
    case_status = _s(case.get("status"))
    case_asof = _s(case.get("_updated"))
    status, source, asof = pol_status, "the household's policy record", pol_asof
    conflict = ""
    if case_status:
        if not pol_status or (case_asof and (not pol_asof or case_asof >= pol_asof)):
            status, source, asof = case_status, "the case file", case_asof
        if pol_status and case_status and _rank(case_status) != _rank(pol_status):
            conflict = ("The case file says %s and the policy record says %s; I went by the %s one."
                        % (case_status, pol_status, "newer dated" if asof else "case"))
    d = _day(asof)
    age = (today - d).days if d else None
    fresh = d is not None and age is not None and age <= STALE_DAYS
    return {"status": status, "source": source, "as_of": asof, "as_of_words": _words(d),
            "fresh": fresh, "age_days": age, "conflict": conflict,
            "freshness_line": ("%s, from %s, as of %s." % (status or "unknown", source, _words(d)) if d else
                               "%s, from %s, with no date on it, so confirm it with the carrier." %
                               (status or "unknown", source)),
            "case_status": case_status}


REQUIREMENT_WORDS = {"exam": "the exam", "phone_interview": "the phone interview", "aps": "a doctor's records request",
                     "signature": "a signature", "payment": "a payment", "amendment": "an amendment to sign",
                     "other": "another requirement"}
# Requirement notes that can hold medical details are never repeated, even to the agent.
MEDICAL_REQUIREMENTS = ("exam", "aps")


def case_requirements(data_dir, hh: Dict[str, object], pol: Dict[str, object], today: date) -> Dict[str, object]:
    """The case file's own requirements (done and open, with due days), so what the agent tells a family in
    underwriting starts from what's really pending, not from a generic list. A note is passed on only for a
    non-medical requirement and only when it holds nothing private."""
    case = _case_for(data_dir, _s(pol.get("policy_id")), _s(hh["household"].get("household_id")))
    body = _s(case.get("_body"))
    rows = []
    in_table = False
    for line in body.splitlines():
        if line.strip().lower().startswith("## "):
            in_table = line.strip().lower().startswith("## requirements")
            continue
        if not in_table or not line.strip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 2 or not cells[0] or cells[0].startswith("-") or cells[0].lower().startswith("item"):
            continue
        kind = cells[0].lower()
        state = cells[1].lower() if len(cells) > 1 else ""
        due = _day(cells[2]) if len(cells) > 2 and cells[2] else None
        note = cells[3] if len(cells) > 3 else ""
        if kind in MEDICAL_REQUIREMENTS or note.lower().startswith("private") or \
                scan_for_sensitive_data(note, hh):
            note = ""
        rows.append({"item": kind, "words": REQUIREMENT_WORDS.get(kind, kind.replace("_", " ")),
                     "state": "done" if state == "done" else "open", "due": due.isoformat() if due else "",
                     "due_words": _words(due), "note": note,
                     "overdue": bool(due and state != "done" and due < today)})
    done = [r for r in rows if r["state"] == "done"]
    open_ = [r for r in rows if r["state"] != "done"]
    say = []
    if done:
        say.append("Already done: %s." % "; ".join(
            "%s%s" % (r["words"], (" (%s)" % r["due_words"]) if r["due_words"] else "") for r in done))
    for r in open_:
        say.append("Still open: %s%s%s." % (
            r["words"], (", due %s%s" % (r["due_words"], ", overdue" if r["overdue"] else "")) if r["due_words"]
            else "", (": " + r["note"].rstrip(".")) if r["note"] else ""))
    return {"requirements": rows, "say": say,
            "next_step": ("%s%s" % (open_[0]["words"], (", due %s" % open_[0]["due_words"]) if open_[0]["due_words"]
                                    else "")) if open_ else ""}


def _rank(status: str) -> int:
    s = _s(status)
    if s in ("delivered", "in_force"):
        return 4
    if s in APPROVED:
        return 3
    if s in ("submitted", "underwriting", "pending"):
        return 2
    if s in CLOSED_CASE:
        return -1
    return 0


# ---------------------------------------------------------------- the checklist file


_LINE = re.compile(r"^- \[([ x\-])\] (.*?) \{([a-z0-9_]+)\}(?: (done|skipped) (\d{4}-\d\d-\d\d):\s?(.*))?\s*$")


def kit_path(hh_dir, policy_id: str = "") -> Path:
    """One checklist per policy. kit-checklist.md is the household's first checklist (started before any
    policy existed, or for its first policy); each further policy gets kit-checklist-<policy>.md."""
    hh_dir = Path(hh_dir)
    legacy = hh_dir / KIT_FILE
    if not policy_id:
        return legacy
    own = hh_dir / ("kit-checklist-%s.md" % re.sub(r"[^A-Za-z0-9_-]", "-", policy_id))
    if own.is_file():
        return own
    if not legacy.is_file():
        return legacy  # the household's first checklist keeps the plain name
    fm, _body = records.split_frontmatter(records.read_text(legacy))
    if _s(records.parse_key_values(fm).get("policy_id")) in ("", policy_id):
        return legacy
    return own


_LOOSE = re.compile(r"^- \[([ xX\-])\] (.*?)\s*$")


def _norm_words(text: str) -> str:
    t = re.sub(r"\(client\)", " ", _s(text).lower())
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", t).split())


_BY_WORDS = {_norm_words(w): k for k, _s2, _c, w in ITEMS}


def read_kit(hh_dir, policy_id: str = "") -> Dict[str, object]:
    """{"front", "items": {key: {"state", "date", "note"}}, "path"} or {} when there's no checklist yet.

    A checklist written by hand or from the shipped template (lines without {key} markers) is read by its
    words. A ticked line that matches no item is never thrown away: the tool refuses instead of rewriting it."""
    p = kit_path(hh_dir, policy_id)
    if not p.is_file():
        return {}
    fm, body = records.split_frontmatter(records.read_text(p))
    front = records.parse_key_values(fm)
    items: Dict[str, Dict[str, str]] = {}
    unmatched = []
    for line in body.splitlines():
        ln = line.strip()
        m = _LINE.match(ln)
        if m:
            if m.group(3) in ITEM:
                items[m.group(3)] = {"state": MARKS[m.group(1)], "date": m.group(5) or "", "note": m.group(6) or ""}
            continue  # an item no longer used (the old 6-month booking) is left out
        lm = _LOOSE.match(ln)
        if not lm:
            continue
        mark = lm.group(1).lower()
        key = _BY_WORDS.get(_norm_words(lm.group(2)))
        if key and key not in items:
            items[key] = {"state": MARKS[mark], "date": "", "note": "ticked by hand" if mark != " " else ""}
        elif not key and mark != " ":
            unmatched.append(lm.group(2))
    if unmatched:
        raise KitError("This family's checklist has ticked lines I can't match to an item (%s), so I won't rewrite "
                       "it. Tell me which item each one is, or untick it, and I'll carry on."
                       % "; ".join(unmatched[:3]))
    for k in ITEM:
        items.setdefault(k, {"state": "open", "date": "", "note": ""})
    return {"front": front, "items": items, "path": str(p)}


def _render_kit(front: Dict[str, object], items: Dict[str, Dict[str, str]], title: str) -> str:
    keys = ("household_id", "policy_id", "kit_status", "started", "delivery_date", "delivery_date_source",
            "first_draft_date", "first_draft_date_source")
    lines = ["---"] + ["%s: %s" % (k, _s(front.get(k))) for k in keys] + ["---", "",
             "# New family checklist: %s" % title, "",
             "Written by the welcome tool. Client items are marked (client). Nothing sensitive goes on the "
             "family's page. Ask the AI to tick or skip an item; don't edit this file by hand.", ""]
    fallback = _s(front.get("started")) or date.today().isoformat()
    for stage in ("stage_a", "stage_b", "stage_c", "stage_d"):
        lines += ["## " + STAGE_LETTER[stage]]
        for k, s, client, words in ITEMS:
            if s != stage:
                continue
            it = items.get(k) or {"state": "open"}
            mark = {"open": " ", "done": "x", "skipped": "-"}[it["state"]]
            tail = ""
            if it["state"] != "open":
                tail = " %s %s: %s" % (it["state"], it.get("date") or fallback, it.get("note") or "")
            lines.append("- [%s] %s%s {%s}%s" % (mark, "(client) " if client else "", words, k, tail.rstrip()))
        lines.append("")
    lines += ["## E. After the first 90 days", "Handed to client care: the 6-month check-in, birthday note, annual "
              "review, conversion deadline, family protection report and any payment question.", ""]
    return "\n".join(lines)


def _write_kit(data_dir, hh_dir: Path, kit: Dict[str, object], title: str) -> None:
    p = Path(kit.get("path") or kit_path(hh_dir, _s((kit.get("front") or {}).get("policy_id"))))
    if paths.is_inside_plugin(p):
        raise KitError("That checklist would be inside the plugin folder. Records live in your data folder.")
    with paths.file_lock(p):
        paths.write_text_safely(p, _render_kit(kit["front"], kit["items"], title))
    kit["path"] = str(p)


def _title(hh: Dict[str, object]) -> str:
    return _s(hh["household"].get("name")) or hh["slug"]


def _set_kit_status(hh: Dict[str, object], stage: str, kit: Optional[Dict[str, object]] = None,
                    data_dir=None) -> bool:
    """The stage lives on the policy's own checklist. The household's kit_status line is kept for older readers
    and holds the stage of the policy worked on last; client-care gates per policy (`policy_stage`)."""
    changed = False
    if kit and data_dir is not None and _s(kit["front"].get("kit_status")) != stage:
        kit["front"]["kit_status"] = stage
        _write_kit(data_dir, Path(hh["file"]).parent, kit, _title(hh))
        changed = True
    if _s(hh["household"].get("kit_status")) != stage:
        changed = households._edit_front(hh["file"], "kit_status", stage) or changed
    return changed


# ---------------------------------------------------------------- the stage


def stage_of(data_dir, which: str, policy_id: str = "", today=None, now=None) -> Dict[str, object]:
    """Which stage this policy's family is in, worked out from its checklist and the case and policy records."""
    t = followups.today_for(data_dir, today, now)
    hh_dir = household_dir(data_dir, which)
    hh = _load(hh_dir)
    pol = _pick_policy(hh, policy_id)
    pid_ = _s(pol.get("policy_id"))
    kit = read_kit(hh_dir, pid_)
    items = kit.get("items") or {}
    facts = status_facts(data_dir, hh, pol, t) if pol else {"status": "", "fresh": False, "conflict": "",
                                                             "freshness_line": "No policy on file yet.",
                                                             "case_status": ""}
    recorded = _s((kit.get("front") or {}).get("kit_status"))
    if not recorded and (not kit or Path(kit["path"]).name == KIT_FILE) and \
            not any(hh_dir.glob("kit-checklist-*.md")):
        recorded = _s(hh["household"].get("kit_status"))  # one policy, from before stages lived on its checklist
    if recorded not in STAGES:
        recorded = "not_started"

    def finished(stage):
        keys = [k for k, s, _c, _w in ITEMS if s == stage]
        return keys and all((items.get(k) or {}).get("state") in ("done", "skipped") for k in keys)

    st = facts["status"]
    if _rank(st) < 0:
        return {"result": "case_closed", "stage": recorded, "household": hh["slug"], "policy_id": pid_,
                "status": st,
                "message": "The case is %s, so there's nothing for Insured Welcome to do. The case itself stays "
                           "as it is; a kind note to the family is the agent's call." % st}
    # Welcome's stretch ends when the 30-day check-in is done or skipped, or 60 days after the policy went in
    # force, whichever comes first (team lead rule, 2026-11-22).
    # The same dates and signals client-care reads: in_force_date, else delivered_date, else issue_date; the
    # 30-day line ticked or skipped, or its checkin_30 task completed or cancelled.
    in_force = _day(pol.get("in_force_date")) or _day(pol.get("delivered_date")) or _day(pol.get("issue_date"))
    checkin_closed = (items.get("d_30day") or {}).get("state") in ("done", "skipped")
    if kit and not checkin_closed and pid_:
        found = _existing(data_dir, pid_, "d_30day")
        checkin_closed = bool(found and found["how"] == "own" and _s(found["row"].get("status")) in followups.CLOSED)
    ended = bool(kit) and _rank(st) >= 3 and (
        finished("stage_d") or checkin_closed
        or (in_force is not None and t >= in_force + timedelta(days=WELCOME_DAYS)))
    if ended:
        stage = "stage_e"
    elif kit and all((items.get(k) or {}).get("state") == "done" for k in ("c_delivery_meeting",
                                                                            "c_delivery_receipt")):
        stage = "stage_d"
    elif st == "delivered":
        stage = "stage_d"
    elif _rank(st) >= 3:
        stage = "stage_c"
    elif _rank(st) == 2:
        stage = "stage_b"
    elif kit or pol:
        stage = "stage_a"
    else:
        stage = "not_started"
    note = ""
    if STAGES.index(recorded) > STAGES.index(stage):
        note = ("The checklist was already at %s; the records I can see point to %s. I kept %s, since older "
                "or undated information never pulls a family back. Check the case with the carrier if that's "
                "wrong." % (STAGE_WORDS[recorded], STAGE_WORDS[stage], STAGE_WORDS[recorded]))
        stage = recorded
    return {"result": "ok", "stage": stage, "stage_words": STAGE_WORDS[stage], "recorded": recorded,
            "household": hh["slug"], "policy_id": pid_, "facts": facts, "note": note,
            "handoff": "client-care" if stage == "stage_e" else ""}


def has_welcome(data_dir, hh_dir, policy_id: str) -> bool:
    """Welcome's stretch exists only for a policy with a welcome checklist or a welcome task."""
    if policy_id and kit_path(hh_dir, policy_id).is_file() and read_kit(hh_dir, policy_id):
        return True
    for r in followups.current_tasks(data_dir).values():
        ev = parse_event(r.get("source_event_id"))
        if ev and ev["subject"] == policy_id and _s(r.get("source_skill")) == "welcome":
            return True
    return False


def policy_stage(data_dir, which: str, policy_id: str, today=None, now=None) -> str:
    """The welcome stage of one policy ("stage_a" .. "stage_e"), or "no_kit" when welcome never started for it
    (no checklist and no welcome task: an in-force policy imported at setup is client-care's, never stage C)."""
    hh_dir = household_dir(data_dir, which)
    if not has_welcome(data_dir, hh_dir, policy_id):
        return "no_kit"
    return _s(stage_of(data_dir, hh_dir.name, policy_id, today=today, now=now).get("stage"))


# ---------------------------------------------------------------- start the checklist


def start(data_dir, which: str, policy_id: str = "", today=None, now=None, dry_run: bool = False) -> Dict[str, object]:
    """Make this policy's checklist (once) and set its stage from the records."""
    t = followups.today_for(data_dir, today, now)
    hh_dir = household_dir(data_dir, which)
    hh = _load(hh_dir)
    pol = _pick_policy(hh, policy_id)
    pid_ = _s(pol.get("policy_id"))
    kit = read_kit(hh_dir, pid_)
    made = False
    if not kit:
        kit = {"front": {"household_id": _s(hh["household"].get("household_id")),
                         "policy_id": pid_, "started": t.isoformat()},
               "items": {k: {"state": "open", "date": "", "note": ""} for k in ITEM},
               "path": str(kit_path(hh_dir, pid_))}
        product = _s(pol.get("product_type"))
        if product and product != "annuity":
            kit["items"]["a_best_interest"] = {"state": "skipped", "date": t.isoformat(),
                                               "note": "not an annuity"}
        if not dry_run:
            _write_kit(data_dir, hh_dir, kit, _title(hh))
        made = True
    elif pid_ and not _s(kit["front"].get("policy_id")):
        # The checklist started before the policy was on file now belongs to it.
        kit["front"]["policy_id"] = pid_
        if not dry_run:
            _write_kit(data_dir, hh_dir, kit, _title(hh))
    st = stage_of(data_dir, hh_dir.name, pid_, today=t)
    changed = False
    if st["result"] == "ok" and not dry_run:
        changed = _set_kit_status(_load(hh_dir), st["stage"], read_kit(hh_dir, pid_), data_dir)
    out = dict(st)
    view = checklist_view(hh_dir, st.get("stage", ""), pid_)
    out.update({"checklist": "made" if made else "already_on_file", "kit_status_changed": changed,
                "items": view,
                "client_items": [v["words"] for v in view if v["client"] and v["state"] == "open"],
                "agent_items": [v["words"] for v in view if not v["client"] and v["state"] == "open"]})
    return out


def checklist_view(hh_dir: Path, stage: str, policy_id: str = "") -> List[Dict[str, object]]:
    kit = read_kit(hh_dir, policy_id)
    items = kit.get("items") or {}
    out = []
    for k, s, client, words in ITEMS:
        if stage and s != stage:
            continue
        it = items.get(k) or {"state": "open", "date": "", "note": ""}
        out.append({"item": k, "words": words, "client": client, "state": it["state"],
                    "date": it.get("date", ""), "note": it.get("note", "")})
    return out


# ---------------------------------------------------------------- dates the agent gives


def set_dates(data_dir, which: str, delivery_date: str = "", first_draft_date: str = "", source: str = "",
              today=None, now=None, dry_run: bool = False, policy_id: str = "") -> Dict[str, object]:
    """Record the delivery day and the first draft day, with where they came from. Planning again moves the
    open tasks to the new days."""
    hh_dir = household_dir(data_dir, which)
    hh = _load(hh_dir)
    pol = _pick_policy(hh, policy_id)
    kit = read_kit(hh_dir, _s(pol.get("policy_id")))
    if not kit:
        raise KitError("Start the family's checklist first.")
    if not _s(source):
        raise KitError("Say where the date came from in a few words (--source, for example \"agent said\" or "
                       "\"carrier portal\").")
    followups.check_private(source, "source")
    out = {}
    for key, val in (("delivery_date", delivery_date), ("first_draft_date", first_draft_date)):
        if val:
            d = sequences._as_date(val)
            old = _day(kit["front"].get(key))
            kit["front"][key] = d.isoformat()
            kit["front"][key + "_source"] = " ".join(_s(source).split())[:80]
            out[key] = {"date": d.isoformat(), "words": _words(d),
                        "moved_from": _words(old) if old and old != d else ""}
    if not out:
        raise KitError("Give a delivery date (--delivery-date) or a first draft date (--first-draft-date).")
    if not dry_run:
        _write_kit(data_dir, hh_dir, kit, _title(hh))
    moved = any(v["moved_from"] for v in out.values())
    return {"result": "set", "dates": out, "dry_run": dry_run,
            "next": "plan again: the open tasks move to the new days" if moved else ""}


# ---------------------------------------------------------------- reaching the family


def approved_template_purposes(data_dir) -> List[Tuple[str, str]]:
    """(purpose, channel) for every approved template, read by compliance-guard's own reader (by header)."""
    from .compliance import rules as crules
    return [(_s(r.get("purpose")).lower(), _s(r.get("channel")).lower())
            for r in (crules.approved_templates(data_dir) or [])]


# Template purposes that can be considered for a welcome message.
AUTO_PURPOSES = ("education", "service", "reminder", "welcome")


def auto_send_check(data_dir, person_id: str, channel: str, template_id: str, now=None,
                    dry_run: bool = False) -> Dict[str, object]:
    """Can a message the agent's scheduler holds go out on its own? Only when it's this exact approved
    reminder template, the person agreed in writing to this channel, and compliance-guard's automated check passes
    with AUTO_SEND_OK. Anything else needs the agent's okay before each send."""
    from .compliance import engine, rules as crules
    tid = _s(template_id)
    if not tid:
        return {"auto_send": False, "why": "no approved template was named for it"}
    row = next((r for r in (crules.approved_templates(data_dir) or []) if _s(r.get("template_id")) == tid), None)
    if row is None:
        return {"auto_send": False, "why": "template %s isn't on your approved list" % tid}
    purpose = _s(row.get("purpose")).lower()
    if purpose not in AUTO_PURPOSES:
        return {"auto_send": False, "why": "template %s is approved for %s, not for this message" % (tid, purpose)}
    rch = _s(row.get("channel")).lower()
    if rch not in (channel, "any", "all"):
        return {"auto_send": False, "why": "template %s is approved for %s, not %s" % (tid, rch, channel)}
    consent = records.consent_for(data_dir, person_id, channel)
    if consent.get("status") != "yes" or not _s(consent.get("wording_ref")):
        return {"auto_send": False, "why": "there's no written consent on record for this channel"}
    if engine._norm_purpose(purpose) != "reminder":
        return {"auto_send": False, "why": "only approved reminders can go out without a new okay"}
    text = _s(row.get("text"))
    try:
        p = followups.find_person(data_dir, person_id=person_id)
        text = text.replace("{first_name}", followups.first_name(p) or "there")
    except followups.FollowUpError:
        pass
    out = engine.check_outgoing({"item_type": channel, "recipient": {"person_id": person_id}, "text": text,
                                 "template_id": tid, "automated": True, "purpose": purpose},
                                data_dir, now=now, dry_run=dry_run)
    ok = out.get("result") == "pass" and any(n.get("code") == "AUTO_SEND_OK" for n in out.get("notes") or [])
    if not ok:
        codes = ", ".join(r.get("code", "") for r in out.get("reasons") or []) or out.get("result", "")
        return {"auto_send": False, "why": "the send check didn't clear it (%s)" % codes,
                "check_ref": out.get("check_ref", "")}
    return {"auto_send": True, "why": "", "check_ref": out.get("check_ref", "")}


def reach(data_dir, person_id: str, purpose: str, preferred: str = "") -> Dict[str, object]:
    """Which written channel a message can use: consent yes on file and no stop that covers it."""
    order = [c for c in (preferred, "sms", "email") if c in ("sms", "email")]
    seen = []
    stopped_on = []
    for ch in order:
        if ch in seen:
            continue
        seen.append(ch)
        st = followups.stop_state(data_dir, person_id, ch, purpose)
        if st["stopped"]:
            stopped_on.append(ch)
            continue
        if records.consent_for(data_dir, person_id, ch).get("status") == "yes":
            return {"channel": ch, "why": ""}
    if stopped_on and len(stopped_on) == len(seen):
        return {"channel": "", "stopped": True, "why": "their stop on file covers it"}
    return {"channel": "", "stopped": False,
            "why": "no written consent on file for texts or email; mention it on a call instead"}


def message_channel(data_dir, which: str, item: str = "", policy_id: str = "", preferred: str = "") -> Dict[str, object]:
    """Before drafting any message to the family: the written channel it can use, or the blocked line that
    opens the reply when there's none (no written consent, or a stop that covers it)."""
    if item and item not in MESSAGE_ACTIONS and item not in ("welcome_note", "delivery_note", "checkin_note"):
        raise KitError("There's no message called %s." % item)
    hh_dir = household_dir(data_dir, which)
    hh = _load(hh_dir)
    pol = _pick_policy(hh, policy_id)
    pid = _s(pol.get("owner_person_id")) or _s(hh["household"].get("primary_person_id"))
    purpose = MESSAGE_ACTIONS.get(item, "service")
    r = reach(data_dir, pid, purpose, preferred or _s(hh["household"].get("preferred_channel")))
    title = _title(hh)
    if title.lower().endswith(" household") and not title.lower().startswith("the "):
        title = "the " + title
    if r["channel"]:
        return {"result": "ok", "channel": r["channel"], "person_id": pid, "purpose": purpose}
    if r.get("stopped"):
        line = "Blocked: the stop on file for %s covers this message, so I haven't drafted it." % title
        offer = ""
    else:
        line = ("Blocked: there's no written consent on record for texts or email for %s, so I haven't drafted "
                "it." % title)
        offer = "A call you make yourself covers it; I can give you a few plain talking points for it."
    return {"result": "blocked", "channel": "", "person_id": pid, "purpose": purpose,
            "stopped": bool(r.get("stopped")), "say": line, "offer": offer}


# ---------------------------------------------------------------- early service plan


def _task_text(key: str, carrier: str = "") -> str:
    """Policy tasks name the carrier, so two policies' tasks never look alike."""
    if key == "c_delivery_meeting" and carrier:
        return "Hold the delivery meeting for the %s policy" % carrier
    if key == "d_first_draft" and carrier:
        return "Check with %s that the first premium draft went through" % carrier
    return TASK_WORDS[key]


def _existing(data_dir, policy: str, key: str, person_id: str = "", due: Optional[date] = None) -> Optional[Dict[str, object]]:
    """A task already on file for this action, from either skill, by the shared key.

    how: "own"           the same purpose for this policy (any period; welcome moves its own when a day moves)
         "payment_check" client-care's payment check for this policy in the first draft's month
         "shared"        the same message for the same person under another policy (within 90 days)
    A live task wins over a closed one."""
    purpose = ACTION_PURPOSE[key]
    hits: List[Tuple[int, str, Dict[str, str]]] = []
    for r in followups.current_tasks(data_dir).values():
        ev = parse_event(r.get("source_event_id"))
        if not ev:
            continue
        live = 1 if _s(r.get("status")) in followups.LIVE else 0
        if ev["purpose"] == purpose and ev["subject"] == policy:
            hits.append((2 + live, "own", r))
        elif key == "d_first_draft" and ev["purpose"] == "payment_check" and ev["subject"] == policy and \
                (live or not due or ev["period"][:7] == due.isoformat()[:7]):
            hits.append((live, "payment_check", r))
        elif key in PER_PERSON and ev["purpose"] == purpose and person_id and \
                _s(r.get("person_id")) == person_id and _s(r.get("source_skill")) == "welcome":
            other = _day(r.get("due_at"))
            if due is None or other is None or abs((other - due).days) <= 90:
                hits.append((live, "shared", r))
    if not hits:
        return None
    hits.sort(key=lambda h: h[0])
    best = hits[-1]
    return {"how": best[1], "row": best[2]}


def _schedule_event(policy: str, key: str) -> str:
    return "welcome-schedule:%s:%s" % (policy, ACTION_PURPOSE.get(key, key))


def scheduled(data_dir, person_id: str, policy: str, key: str) -> Dict[str, object]:
    """A reminder counts as scheduled only with a receipt from the scheduler that really holds it. auto_send
    requires a passing handover check and a template still on the approved reminder list."""
    op = operations.operation_id(_schedule_event(policy, key), "schedule", person_id)
    last = operations.latest_by_operation(data_dir).get(op)
    if last and _s(last.get("phase")) == "crm_confirmed" and _s(last.get("receipt")):
        reason = _s(last.get("reason"))
        auto_send = False
        if reason.startswith("auto_send template "):
            from .compliance import engine, rules as crules
            template_id = reason.removeprefix("auto_send template ")
            try:
                templates = crules.approved_templates(data_dir) or []
            except UnicodeError:
                templates = []
            auto_send = any(_s(row.get("template_id")) == template_id
                            and engine._norm_purpose(row.get("purpose")) == "reminder" for row in templates)
        return {"scheduled": True, "receipt": _s(last.get("receipt")),
                "auto_send": auto_send}
    return {"scheduled": False, "receipt": "", "auto_send": False}


def scheduled_but_stopped(data_dir, policy: str, person_id: str) -> List[Dict[str, str]]:
    """Messages the agent's own scheduler holds that a stop now covers. Insured OS can't cancel a send it
    doesn't make, so these come back as lines telling the agent to cancel them in that tool."""
    out = []
    for key, purpose in MESSAGE_ACTIONS.items():
        sch = scheduled(data_dir, person_id, policy, key)
        if not sch["scheduled"]:
            continue
        found = _existing(data_dir, policy, key, person_id)
        channel = _s((found or {}).get("row", {}).get("channel")) if found else ""
        if followups.stop_state(data_dir, person_id, channel or "", purpose)["stopped"]:
            out.append({"item": key, "receipt": sch["receipt"],
                        "say": "Cancel \"%s\" in your scheduling tool (%s): the stop on file covers it, and "
                               "Insured OS can't cancel a send it doesn't make." % (TASK_WORDS[key], sch["receipt"])})
    return out


def plan(data_dir, which: str, policy_id: str = "", today=None, now=None, dry_run: bool = False) -> Dict[str, object]:
    """The delivery and first-service actions for an approved policy, as tasks in the one task list.

    Each action is added once by the shared key (client-care reads the same tasks). A date that isn't known
    yet makes a blocked task that says what's missing; a day that moved moves the open task; a stop closes
    what it covers. Nothing is treated as done or as a detected problem.
    """
    t = followups.today_for(data_dir, today, now)
    hh_dir = household_dir(data_dir, which)
    hh = _load(hh_dir)
    pol = _pick_policy(hh, policy_id)
    if not pol:
        raise KitError("There's no policy on file for that household yet. Add it (client-profiles) or start "
                       "with the stage A checklist.")
    policy = _s(pol.get("policy_id"))
    st = stage_of(data_dir, hh_dir.name, policy, today=t)
    if st["result"] == "case_closed":
        return st
    if st["stage"] in ("not_started", "stage_a", "stage_b"):
        return {"result": "not_yet", "stage": st["stage"], "stage_words": st["stage_words"],
                "message": "The policy isn't approved yet (%s). Early service starts at approval."
                           % st["facts"]["freshness_line"], "facts": st["facts"]}
    pid = _s(pol.get("owner_person_id")) or _s(hh["household"].get("primary_person_id"))
    if st["stage"] == "stage_e":
        cancel = scheduled_but_stopped(data_dir, policy, pid)
        return {"result": "handed_over", "stage": "stage_e", "handoff": "client-care",
                "cancel_in_scheduler": cancel, "cancel_say": [c["say"] for c in cancel], "handoff_line": HANDOFF_LINE,
                "message": "The first 90 days are finished. Reviews, reminders and payment questions are "
                           "with the client care part of Insured OS from here."}
    kit = read_kit(hh_dir, policy)
    if not kit:
        start(data_dir, hh_dir.name, policy, today=t, dry_run=dry_run)
        kit = read_kit(hh_dir, policy) or {"front": {}, "items": {k: {"state": "open", "date": "", "note": ""}
                                                                   for k in ITEM}}
    items = kit["items"]
    front = kit["front"]
    case = _case_for(data_dir, policy, _s(hh["household"].get("household_id")))
    case_id = _s(case.get("case_id"))
    carrier = _s(pol.get("carrier"))
    preferred = _s(hh["household"].get("preferred_channel"))
    delivery = _day(front.get("delivery_date"))
    first_draft = _day(front.get("first_draft_date"))
    draft_source = _s(front.get("first_draft_date_source"))
    if delivery and not first_draft:
        first_draft = first_draft_from(delivery, pol.get("draft_day"))
        if first_draft:
            draft_source = "worked out from the policy's draft day; confirm it with the carrier"
    call_stop = followups.stop_state(data_dir, pid, "call", "service")
    actions: List[Dict[str, object]] = []
    touched = []

    def close_item(key: str, state: str, note: str):
        if items[key]["state"] == "open":
            items[key] = {"state": state, "date": t.isoformat(), "note": " ".join(_s(note).split())[:160]}
            touched.append(key)

    def add(key: str, due: Optional[date], blocked: str = "", extra: str = ""):
        entry = {"action": key, "purpose": ACTION_PURPOSE[key], "owner": "welcome", "text": _task_text(key, carrier),
                 "due": due.isoformat() if due else "", "due_words": _words(due),
                 "kind": "check" if key == "d_first_draft" else ("message" if key in MESSAGE_ACTIONS else "agent"),
                 "checklist": items[key]["state"], "scheduled": False, "note": extra}
        found = _existing(data_dir, policy, key, pid, due)
        prior = found["row"] if found else None
        how = found["how"] if found else ""
        stop_why, channel, purpose = "", "", "service"
        if key in MESSAGE_ACTIONS:
            purpose = MESSAGE_ACTIONS[key]
            r = reach(data_dir, pid, purpose, preferred)
            channel = r["channel"]
            if r.get("stopped"):
                stop_why = r["why"]
            elif not channel:
                blocked = blocked or r["why"]
            entry["channel"] = channel
            entry.update(scheduled(data_dir, pid, policy, key))
        elif key in CALL_ACTIONS and call_stop["stopped"]:
            stop_why = "their stop on file covers calls"
        if entry["checklist"] in ("done", "skipped"):
            entry["result"] = "already_%s" % entry["checklist"]
            actions.append(entry)
            return
        if stop_why:
            # A stop closes what it covers: the task is cancelled and the item skipped, never counted as done.
            if prior is not None and how == "own" and _s(prior.get("status")) in followups.LIVE:
                followups._write(data_dir, followups._changed(prior, status="cancelled",
                                                              reason="stopped: %s" % STOP_NOTE), dry_run)
            close_item(key, "skipped", STOP_NOTE)
            entry.update({"result": "stopped", "checklist": "skipped", "note": "Not planned: %s." % stop_why})
            actions.append(entry)
            return
        if prior is not None and key not in MESSAGE_ACTIONS and key not in CALL_ACTIONS and how == "own" and \
                _s(prior.get("status")) == "cancelled" and _s(prior.get("reason")).startswith("stopped"):
            # A stop covers messages to the family, never the agent's own check with the carrier: it reopens.
            prior = followups._changed(prior, status="open", reason="")
            followups._write(data_dir, prior, dry_run)
            entry["reopened"] = True
        if prior is not None and _s(prior.get("status")) in followups.CLOSED:
            # Closed on the task list (here, by follow-up or by client-care): the checklist says the same.
            if _s(prior.get("status")) == "completed":
                close_item(key, "done", _s(prior.get("completion_ref")) or "done on the task list")
            else:
                close_item(key, "skipped", _s(prior.get("reason")) or "cancelled on the task list")
            entry.update({"result": "already_%s" % _s(prior.get("status")), "task_status": _s(prior.get("status")),
                          "task_id": _s(prior.get("task_id")), "checklist": items[key]["state"],
                          "note": _s(prior.get("reason")) or _s(prior.get("completion_ref"))})
            actions.append(entry)
            return
        if prior is not None and how == "own" and _s(prior.get("source_skill")) == "welcome":
            old = _day(prior.get("due_at"))
            status = _s(prior.get("status"))
            if status == "blocked" and due is not None and not blocked:
                row = followups._changed(prior, status="open", due_at=due.isoformat(), reason="",
                                         source_event_id=source_event(policy, key, due),
                                         channel=channel or prior.get("channel") or "")
                followups._write(data_dir, row, dry_run)
                entry.update({"result": "unblocked", "task_id": _s(prior.get("task_id")), "task_status": "open"})
            elif due is not None and old is not None and old != due:
                row = followups._changed(prior, due_at=due.isoformat(), source_event_id=source_event(policy, key, due))
                followups._write(data_dir, row, dry_run)
                entry.update({"result": "moved", "moved_from": _words(old), "task_id": _s(prior.get("task_id")),
                              "task_status": status})
            else:
                if old:
                    entry["due"], entry["due_words"] = old.isoformat(), _words(old)
                entry.update({"result": "already_on_file", "task_id": _s(prior.get("task_id")),
                              "task_status": status, "from_skill": "welcome"})
            actions.append(entry)
            return
        if prior is not None:
            # Another skill's task (or this person's message under another policy): one task, its own date.
            on_file = _day(prior.get("due_at"))
            if on_file:
                entry["due"], entry["due_words"] = on_file.isoformat(), _words(on_file)
            entry.update({"result": "shared" if how == "shared" else "already_on_file",
                          "task_id": _s(prior.get("task_id")), "task_status": _s(prior.get("status")),
                          "from_skill": _s(prior.get("source_skill"))})
            actions.append(entry)
            return
        res = followups.add_task(data_dir, entry["text"], person_id=pid, due=due.isoformat() if due else None,
                                 source_event_id=source_event(policy, key, due), source_skill="welcome",
                                 source_ref="kit:%s" % hh["slug"], owner="agent", case_id=case_id,
                                 channel=channel, purpose=purpose, blocked_reason=blocked, also=True,
                                 now=now, dry_run=dry_run)
        entry["result"] = res["result"]
        entry["task_id"] = res["task"]["task_id"]
        entry["task_status"] = res["task"]["status"]
        if blocked:
            entry["blocked"] = blocked
        actions.append(entry)

    add("c_delivery_meeting", delivery, "" if delivery else "no delivery date yet")
    draft_note = "No carrier payment record here, so this is a check to make, not a missed payment."
    if first_draft:
        add("d_first_draft", first_draft + timedelta(days=DRAFT_CHECK_GRACE_DAYS),
            extra="%s First draft date %s (%s)." % (draft_note, _words(first_draft), draft_source))
    else:
        add("d_first_draft", None, "no first draft date on file", extra=draft_note)
    waiting_on = ""
    if delivery:
        add("d_30day", delivery + timedelta(days=CHECKIN_DAYS))
        for i, d in enumerate(education_schedule(delivery), 1):
            add("d_edu_%d" % i, d)
        add("d_referral", delivery + timedelta(days=REFERRAL_DAYS))
    else:
        waiting_on = "the delivery date: the 30-day check-in, education messages and referral ask are planned " \
                     "once it's known"
    if touched and not dry_run:
        _write_kit(data_dir, hh_dir, kit, _title(hh))
    after = stage_of(data_dir, hh_dir.name, policy, today=t)
    if after.get("result") == "ok" and not dry_run:
        _set_kit_status(_load(hh_dir), after["stage"], read_kit(hh_dir, policy), data_dir)
    added = [a for a in actions if a.get("result") in ("added", "unblocked")]
    say = []
    stopped = [a["text"] for a in actions if a.get("result") == "stopped"]
    for a in actions:
        res = a.get("result")
        if res in ("already_done", "already_skipped", "already_completed", "stopped"):
            continue
        if res == "already_cancelled":
            if _s(a.get("note")).startswith("stopped"):
                continue  # the stop line already says it; a stopped channel never shows on the list
            say.append("%s: closed (%s)." % (a["text"], a.get("note") or "cancelled"))
            continue
        if a.get("blocked") or a.get("task_status") == "blocked":
            say.append("%s: on hold, %s." % (a["text"], a.get("blocked") or "a detail is missing"))
            continue
        if not a["due"]:
            continue
        if res == "moved":
            how = "moved from %s, on your list" % a["moved_from"]
            if a.get("scheduled"):
                how += "; change it in your scheduling tool too"
        elif a["kind"] == "message" and a.get("scheduled") and a.get("auto_send"):
            how = "scheduled in your tool; it can send on its own"
        elif a["kind"] == "message" and a.get("scheduled"):
            how = "in your scheduling tool, but it still needs your okay before it sends"
        elif res == "shared":
            how = "already on your list, and it covers this policy too"
        elif res == "already_on_file":
            how = "already on your list, so it wasn't added again"
        elif a["kind"] != "message":
            how = "on your list"
        else:
            how = "planned as a reminder for you; nothing is set to send"
        late = " (overdue)" if a["due"] < t.isoformat() and res not in ("moved",) else ""
        say.append("%s: %s%s, %s." % (a["text"], a["due_words"], late, how))
    cancel = scheduled_but_stopped(data_dir, policy, pid)
    out = {"result": "planned", "stage": after.get("stage", st["stage"]), "household": hh["slug"],
           "policy_id": policy, "person_id": pid, "facts": st["facts"], "delivery": _words(delivery),
           "first_draft": _words(first_draft), "first_draft_source": draft_source, "payment_feed": "none",
           "payment_line": "No carrier payment feed is connected, so nothing here says a payment was made or "
                           "missed; the first-draft item is a check to make with the carrier.",
           "added": len(added), "actions": actions, "waiting_on": waiting_on, "say": say,
           "stop_line": ("Left off because of the stop on file (skipped, not done): %s." % "; ".join(stopped))
           if stopped else "",
           "cancel_in_scheduler": cancel, "cancel_say": [c["say"] for c in cancel],
           "dry_run": dry_run, "note": st.get("note", "")}
    if after.get("stage") == "stage_e":
        out["handoff"] = "client-care"
        out["handoff_line"] = HANDOFF_LINE
    return out


HANDOFF_LINE = ("The first 90 days are finished. From here the client care part of Insured OS has them: the "
                "6-month check-in, birthdays, the annual review, conversion deadlines and any payment question.")


# ---------------------------------------------------------------- done and skipped


def _task_for(data_dir, policy: str, key: str, person_id: str = "") -> Optional[Dict[str, str]]:
    if key not in ACTION_PURPOSE:
        return None
    found = _existing(data_dir, policy, key, person_id)
    return found["row"] if found and found["how"] in ("own", "shared") else None


# Underwriting class and table ratings: never in a task, a log, a page or a message (addendum).
_UNDERWRITING = re.compile(
    r"\b(table\s*(rating\s*)?\d{1,2}|table[- ]rated|flat extra|substandard|rated up|"
    r"(underwriting|rate|risk|rating)\s+class|"
    r"(approved|issued|rated|placed)\s+(at|as)\s+(super\s+)?(preferred|standard|select|table)|"
    r"(preferred|standard)\s+(plus\s+|best\s+|elite\s+)?(non-?)?(smoker|tobacco)\s+(class|rate|rating))\b", re.I)


def underwriting_hits(text: str) -> List[str]:
    return [m.group(0) for m in _UNDERWRITING.finditer(_s(text))]


def mark(data_dir, which: str, item: str, state: str, note: str, policy_id: str = "", today=None, now=None,
         dry_run: bool = False) -> Dict[str, object]:
    """Tick (done, with what happened) or skip (with why) one checklist item, and close its task the same way:
    done completes it with the proof; skipped cancels it with the reason. The two never look alike."""
    if item not in ITEM:
        raise KitError("There's no checklist item called %s." % item)
    if state not in ("done", "skipped"):
        raise KitError("An item is marked done or skipped.")
    note = " ".join(_s(note).split())[:160]
    if not note:
        raise KitError("Say what happened (--ref, for example \"agent said: delivered at their kitchen table\") "
                       "or why it's skipped (--reason). A draft or a plan isn't proof.")
    followups.check_private(note, "note")
    if underwriting_hits(note):
        raise KitError("That note names an underwriting class or rating, which stays in the private record. Say "
                       "what happened without it.")
    t = followups.today_for(data_dir, today, now)
    hh_dir = household_dir(data_dir, which)
    hh = _load(hh_dir)
    pol = _pick_policy(hh, policy_id)
    policy = _s(pol.get("policy_id"))
    kit = read_kit(hh_dir, policy)
    if not kit:
        raise KitError("This family has no welcome checklist, so there's nothing to tick. Don't start one just to "
                       "record this: a checklist is for a family new to Insured Welcome (they said yes, or were "
                       "just approved). A payment problem or lapse notice goes to client care with no checklist.")
    pid = _s(pol.get("owner_person_id")) or _s(hh["household"].get("primary_person_id"))
    prev = kit["items"][item]
    same = prev["state"] == state
    if not same:
        kit["items"][item] = {"state": state, "date": t.isoformat(), "note": note}
        if not dry_run:
            _write_kit(data_dir, hh_dir, kit, _title(hh))
    task = _task_for(data_dir, policy, item, pid)
    task_result = ""
    if task is not None and _s(task.get("status")) in followups.LIVE:
        # Even when the checklist already said so, a task left open is closed now, so the two agree.
        if state == "done":
            followups.complete_task(data_dir, task["task_id"], note, now=now, dry_run=dry_run)
        else:
            followups.record_outcome(data_dir, "agent_declined", person_id=task.get("person_id"),
                                     reason=note, task_id=task["task_id"], now=now, dry_run=dry_run)
        task_result = "completed" if state == "done" else "cancelled"
    if same and not task_result:
        return {"result": "already_%s" % state, "item": item, "written": 0}
    st = stage_of(data_dir, hh_dir.name, policy, today=t)
    changed = False
    if st["result"] == "ok" and not dry_run:
        changed = _set_kit_status(_load(hh_dir), st["stage"], read_kit(hh_dir, policy), data_dir)
    say = "%s: %s (%s)." % (ITEM[item][2], "done" if state == "done" else "skipped, not done", note)
    out = {"result": state, "item": item, "task": task_result, "stage": st.get("stage"),
           "kit_status_changed": changed, "say": say, "dry_run": dry_run}
    if state == "done" and item in MESSAGE_ACTIONS:
        out["touch_logged"] = _sent_since(data_dir, pid, task)
        if not out["touch_logged"]:
            out["say"] += (" There's no sent message logged for this yet; if you sent it by hand, log the touch "
                           "too so their history is complete.")
    if st.get("stage") == "stage_e":
        out["handoff"] = "client-care"
        out["handoff_line"] = HANDOFF_LINE
    return out


def _sent_since(data_dir, person_id: str, task: Optional[Dict[str, str]]) -> bool:
    """Is an outgoing touch logged for them since the task was made? A nudge, never a block."""
    try:
        p = followups.find_person(data_dir, person_id=person_id)
    except followups.FollowUpError:
        return False
    since = None
    created = _s((task or {}).get("created_at"))
    if created:
        try:
            since = datetime.fromisoformat(created.replace("Z", "+00:00"))
        except ValueError:
            since = None
    for _ts, row in followups._touches(data_dir, p, since=since):
        if _s(row.get("direction") or "out").lower() == "out":
            return True
    return False


def record_scheduled(data_dir, which: str, item: str, receipt: str, tool: str = "", policy_id: str = "",
                     template_id: str = "", now=None, dry_run: bool = False) -> Dict[str, object]:
    """Note that a scheduler really holds a message, with its own receipt. Without one it isn't scheduled.

    Refused when a stop covers the message or its task is closed. It can send on its own only when the
    automated check clears this exact approved template on a channel they agreed to in writing
    (auto_send_check); otherwise it's recorded as needing the agent's okay before each send. A referral
    ask is a sales message and always needs the okay."""
    if item not in MESSAGE_ACTIONS:
        raise KitError("Only the education messages and the referral ask can be scheduled messages.")
    if not _s(receipt):
        raise KitError("A reminder counts as scheduled only with the scheduler's own receipt or id (--receipt). "
                       "Until then it's a reminder for you, not a scheduled message.")
    try:
        followups.check_private(receipt, "receipt")
    except followups.FollowUpError:
        raise KitError("That receipt reads like a private number to me (a long bare number). If it's your "
                       "scheduler's job id, give it with the tool's prefix and a dash, the way the tool shows it "
                       "(for example GHL-482910337).")
    hh = _load(household_dir(data_dir, which))
    pol = _pick_policy(hh, policy_id)
    policy = _s(pol.get("policy_id"))
    pid = _s(pol.get("owner_person_id")) or _s(hh["household"].get("primary_person_id"))
    found = _existing(data_dir, policy, item, pid)
    task = found["row"] if found and found["how"] in ("own", "shared") else None
    if task is None:
        raise KitError("That message isn't planned yet. Plan the early service first.")
    if _s(task.get("status")) not in followups.LIVE:
        raise KitError("That message is closed (%s), so it can't be scheduled. If it's already in your tool, "
                       "cancel it there." % (_s(task.get("reason")) or _s(task.get("status"))))
    channel = _s(task.get("channel"))
    if not channel:
        raise KitError("That message has no channel the family agreed to, so it can't be scheduled to send.")
    purpose = MESSAGE_ACTIONS[item]
    if followups.stop_state(data_dir, pid, channel, purpose)["stopped"]:
        raise KitError("A stop on file covers this message, so it can't be scheduled. If it's already in your "
                       "tool, cancel it there.")
    if purpose == "marketing":
        auto = {"auto_send": False, "why": "a referral ask is a sales message, so it always needs your okay"}
    else:
        auto = auto_send_check(data_dir, pid, channel, template_id, now=now, dry_run=dry_run)
    r = operations.record(data_dir, "schedule", pid, _schedule_event(policy, item), "crm_confirmed",
                          receipt=("%s %s" % (_s(tool), _s(receipt))).strip(),
                          reason=("auto_send template %s" % _s(template_id)) if auto["auto_send"] else "needs_okay",
                          now=now, dry_run=dry_run)
    where = _s(tool) or "your scheduler"
    if auto["auto_send"]:
        say = ("%s is scheduled in %s and can send on its own: it's your approved template word for word, they "
               "agreed in writing, and the send check passed." % (TASK_WORDS[item], where))
    else:
        say = ("%s is in %s (receipt on file), but it still needs your okay before it sends: %s."
               % (TASK_WORDS[item], where, auto["why"]))
    return {"result": "scheduled", "item": item, "operation_id": r.get("operation_id"), "dry_run": dry_run,
            "auto_send": auto["auto_send"], "why": auto["why"], "say": say}


# ---------------------------------------------------------------- what can go on a page or in a message


def scan_for_sensitive_data(text: str, hh: Optional[Dict[str, object]] = None) -> List[Dict[str, str]]:
    """Everything that must stay off a page, a PDF or a message: policy, Social Security, bank, card and ID
    numbers, health details, the household's own policy numbers and private notes, and upload fields."""
    from .compliance import content
    t = str(text or "")
    hits: List[Dict[str, str]] = []
    _fixed, found = content.scan_sensitive(t, "email")
    for f in found:
        if f.get("severity") in ("blocked", "fixed"):
            hits.append({"kind": "private number", "detail": f.get("message", "")})
    for f in content.scan_health(t, "email"):
        if f.get("severity") == "blocked":
            hits.append({"kind": "health detail", "detail": f.get("found", "")})
    if re.search(r"\b\d{3}-\d{2}-\d{4}\b", t):
        hits.append({"kind": "private number", "detail": "a Social Security number pattern"})
    if re.search(r"\b\d{9,17}\b", t):
        hits.append({"kind": "private number", "detail": "a long number that could be a bank or account number"})
    for hit in underwriting_hits(t):
        hits.append({"kind": "underwriting detail", "detail": hit})
    if re.search(r"type\s*=\s*[\"']?file", t, re.I) or re.search(r"enctype|<form\b", t, re.I):
        hits.append({"kind": "upload field", "detail": "the page can't accept uploads or send anything"})
    if hh:
        low = t.lower()
        for pol in hh.get("policies", []):
            num = _s(pol.get("policy_number"))
            if num and num.lower() in low:
                hits.append({"kind": "policy number", "detail": "the household's policy number"})
        for person in hh.get("people", []):
            hn = _s(person.get("health_notes"))
            for bit in re.split(r"[,:;]", hn):
                bit = bit.strip()
                if len(bit) > 5 and bit.lower() in low:
                    hits.append({"kind": "health detail", "detail": "a private health note"})
    return hits


def shareable_facts(data_dir, which: str, policy_id: str = "") -> Dict[str, object]:
    """Facts for "your policy in plain English" and the family information sheet: never the policy number,
    commission, health notes or underwriting details."""
    hh_dir = household_dir(data_dir, which)
    hh = _load(hh_dir)
    pol = _pick_policy(hh, policy_id)
    names = {_s(p.get("person_id")): ("%s %s" % (_s(p.get("first_name")), _s(p.get("last_name")))).strip()
             for p in hh["people"]}
    benes = []
    for part in _s(pol.get("beneficiaries")).split(","):
        bits = part.strip().split(":")
        if bits and bits[0]:
            benes.append({"name": names.get(bits[0], "someone not in this household's file"),
                          "share": (bits[1] + "%") if len(bits) > 1 and bits[1] else "",
                          "type": bits[2] if len(bits) > 2 else ""})
    product = households.PRODUCT_WORDS.get(_s(pol.get("product_type")), _s(pol.get("product_type")))
    return {"result": "ok", "household": _title(hh), "carrier": _s(pol.get("carrier")), "product": product,
            "product_name": _s(pol.get("product_name")), "face_amount": _s(pol.get("face_amount")),
            "premium": _s(pol.get("premium")), "mode": _s(pol.get("mode")), "draft_day": _s(pol.get("draft_day")),
            "insured": names.get(_s(pol.get("insured_person_id")), ""),
            "owner": names.get(_s(pol.get("owner_person_id")), ""), "riders": _s(pol.get("riders")),
            "beneficiaries": benes, "conversion_deadline": _s(pol.get("conversion_deadline")),
            "left_out": "The policy number, health notes, underwriting details and commission stay in the "
                        "private record. The family finds the policy number on their policy or the carrier's "
                        "portal."}


def render_page(hh_dir, stage: str = "", today=None, policy_id: str = "") -> Dict[str, object]:
    """The family's private checklist page for one policy: the client items for their stage, tickable on their
    own device, with no upload field, no form that sends anything and nothing sensitive. Refused when a scan
    finds any."""
    hh_dir = Path(hh_dir)
    hh = _load(hh_dir)
    data_dir = households.data_folder_of(households.household_file(hh_dir)) or hh_dir.parent.parent
    if not stage:
        st = stage_of(data_dir, hh_dir.name, policy_id, today=today) if (Path(data_dir) / "clients").is_dir() else {}
        stage = st.get("stage") or _s(hh["household"].get("kit_status")) or "stage_a"
    if stage in ("not_started", "stage_b"):
        stage = "stage_a" if stage == "not_started" else "stage_b"
    if stage in ("stage_d", "stage_e"):
        stage = "stage_c"
    prof = {}
    try:
        prof = records.read_agent_profile(data_dir) or {}
    except Exception:  # noqa: BLE001  a page without the agent's card is still a page
        prof = {}
    agent = _s(prof.get("name"))
    agency = _s(prof.get("agency_name"))
    title = _title(hh)
    rows = []
    for k, s, client, words in ITEMS:
        if s == stage and client:
            rows.append('<li><label><input type="checkbox" data-item="%s"> %s</label></li>' % (k, escape(words)))
    heading = {"stage_a": "Before your application", "stage_b": "While the insurance company reviews your "
               "application", "stage_c": "Your new policy"}[stage]
    page = "\n".join([
        "<!doctype html>", '<html lang="en">', "<head>", '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="robots" content="noindex">',
        "<title>%s</title>" % escape("Your checklist: " + title),
        "<style>body{font-family:system-ui,sans-serif;max-width:40rem;margin:2rem auto;padding:0 1rem;"
        "line-height:1.5}li{margin:.6rem 0;list-style:none}input{margin-right:.5rem}</style>",
        "</head>", "<body>",
        "<h1>%s</h1>" % escape(heading), "<p>%s</p>" % escape(title),
        "<p>Tick each item as you go. Your ticks stay on this device. Please don't send documents, numbers "
        "or health details by text or email; anything private goes into the insurance company's secure "
        "application or portal.</p>",
        "<ul>", *rows, "</ul>",
        "<p>Questions? Reach %s%s.</p>" % (escape(agent or "your agent"),
                                          (", " + escape(agency)) if agency else ""),
        "<script>document.querySelectorAll('input[type=checkbox]').forEach(function(b){var k='kit-'+b.dataset.item;"
        "try{b.checked=localStorage.getItem(k)==='1'}catch(e){}b.addEventListener('change',function(){"
        "try{localStorage.setItem(k,b.checked?'1':'0')}catch(e){}})});</script>",
        "</body>", "</html>", ""])
    hits = scan_for_sensitive_data(page, hh)
    if hits:
        return {"result": "refused", "hits": hits,
                "message": "The page had something that can't go on it, so it wasn't made."}
    return {"result": "ok", "stage": stage, "items": len(rows), "html": page, "uploads": False}


def status(data_dir, which: str, policy_id: str = "", today=None, now=None) -> Dict[str, object]:
    """Where a family is in Insured Welcome for one policy: stage, counts, what's next, its service tasks, and
    any message a stop now covers that the agent's own scheduler still holds."""
    t = followups.today_for(data_dir, today, now)
    hh_dir = household_dir(data_dir, which)
    hh = _load(hh_dir)
    pol = _pick_policy(hh, policy_id)
    policy = _s(pol.get("policy_id"))
    pid = _s(pol.get("owner_person_id")) or _s(hh["household"].get("primary_person_id"))
    synced = _sync(data_dir, hh_dir, hh, policy, pid, t) if policy else []
    st = stage_of(data_dir, hh_dir.name, policy, today=t)
    if synced and st.get("result") == "ok":
        _set_kit_status(_load(hh_dir), st["stage"], read_kit(hh_dir, policy), data_dir)
    kit = read_kit(hh_dir, policy)
    items = kit.get("items") or {}
    counts = {"done": 0, "skipped": 0, "open": 0}
    nxt = ""
    stage = st.get("stage", "")
    for k, s, _c, w in ITEMS:
        if s != stage:
            continue
        state = (items.get(k) or {}).get("state", "open")
        counts[state] += 1
        if state == "open" and not nxt:
            nxt = w
    tasks = []
    for r in followups.current_tasks(data_dir).values():
        ev = parse_event(r.get("source_event_id"))
        if policy and ev and ev["subject"] == policy:
            v = followups._view(r)
            v["owner_skill"] = OWNERS.get(ev["purpose"], "")
            tasks.append(v)
    cancel = scheduled_but_stopped(data_dir, policy, pid) if policy else []
    out = {"result": st.get("result"), "stage": stage, "stage_words": st.get("stage_words", ""),
           "policy_id": policy, "checklist": bool(kit), "counts": counts, "next_item": nxt, "tasks": tasks,
           "synced": synced, "cancel_in_scheduler": cancel, "cancel_say": [c["say"] for c in cancel],
           "facts": st.get("facts"), "note": st.get("note", ""), "handoff": st.get("handoff", "")}
    if stage in ("stage_a", "stage_b", "stage_c") and pol:
        req = case_requirements(data_dir, hh, pol, t)
        out["case_requirements"] = req["requirements"]
        out["case_say"] = req["say"]
        out["case_next_step"] = req["next_step"]
    if stage == "stage_e":
        out["handoff_line"] = HANDOFF_LINE
    return out


def _sync(data_dir, hh_dir: Path, hh: Dict[str, object], policy: str, pid: str, t: date) -> List[str]:
    """Bring the checklist in line with the task list and the stops: a task closed elsewhere closes its item
    (done with its proof, or skipped with its reason), and an item a stop covers is skipped. Never adds a task."""
    kit = read_kit(hh_dir, policy)
    if not kit:
        return []
    items = kit["items"]
    call_stop = followups.stop_state(data_dir, pid, "call", "service")["stopped"]
    changed = []
    for key in ACTION_PURPOSE:
        if items[key]["state"] != "open":
            continue
        stopped = (key in MESSAGE_ACTIONS and reach(data_dir, pid, MESSAGE_ACTIONS[key]).get("stopped")) \
            or (key in CALL_ACTIONS and call_stop)
        if stopped:
            items[key] = {"state": "skipped", "date": t.isoformat(), "note": STOP_NOTE}
            changed.append(key)
            continue
        found = _existing(data_dir, policy, key, pid)
        row = found["row"] if found else None
        if row is None or _s(row.get("status")) not in followups.CLOSED:
            continue
        if key not in MESSAGE_ACTIONS and key not in CALL_ACTIONS and _s(row.get("reason")).startswith("stopped"):
            continue  # a stop never closes the agent's own check or meeting; planning reopens it
        if _s(row.get("status")) == "completed":
            items[key] = {"state": "done", "date": t.isoformat(),
                          "note": (_s(row.get("completion_ref")) or "done on the task list")[:160]}
        else:
            items[key] = {"state": "skipped", "date": t.isoformat(),
                          "note": (_s(row.get("reason")) or "cancelled on the task list")[:160]}
        changed.append(key)
    if changed:
        _write_kit(data_dir, hh_dir, kit, _title(hh))
    return changed
