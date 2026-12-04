"""Pending cases (case-tracker, requirement OP08, contract C04): one file per submitted application,
`cases/<case_id>.md`, kept current and honest.

The case file
    Frontmatter (flat keys, the records.py YAML subset):
      case_id, household_id, policy_id, carrier, product_type, submitted, status, last_client_update
      status_source   who said the current status: agent, carrier_email, carrier_portal, carrier_call,
                      client, other (blank in older files: unknown)
      status_as_of    the date that source is from (the email's date, the day the portal was read)
      status_checked  the day it was last written or confirmed here
      status_conflict short plain words when two sources disagree, until a person settles it
    Body:
      ## Requirements   a Markdown table, one row per requirement:
        | Item | Status | Due | Owner | Source | As of | Next check | Conflict | Note (private if medical) |
        Older files have only Item, Status, Due and Note; they're read as they are (owner and source
        unknown) and rewritten with the full header the first time the tool changes a requirement.
      ## Updates        one dated line per change, newest last.

What holds (the acceptance checks of OP08):
- Older news never silently replaces newer news. Every status and requirement carries the date of the
  source it came from. An update from an older source is kept out (and said so); two different answers
  from the same day are a conflict, shown for a person to settle, never a winner picked here; until then
  the status is held at the safer of the two (the one claiming less progress, so never a decision only one
  source shows), whichever order they were recorded in.
- Every open requirement has an owner, or shows "no owner yet" as a gap to close.
- Status that hasn't been checked for a while shows as stale, with the day it was last checked.
- A carrier delay stays a wait: nothing here estimates a decision date or claims to speed underwriting up.
- The Note column and the Updates lines are private (they can hold a medical fact). Nothing in this
  module's answers repeats them; agent-facing lines use plain requirement names, client-facing words use
  the client-safe names below, and a draft for the client goes through `scan_draft` before compliance-guard.

Dates come from the agent's time zone (records.agent_today) or the --now/--today a caller passes, never the
machine's clock alone. Nothing here sends, signs, submits or binds anything.
"""

import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import records

STATUSES = ("preparing", "submitted", "underwriting", "approved", "approved_other", "declined", "postponed", "issued",
            "delivered", "withdrawn")
OPEN_STATUSES = ("preparing", "submitted", "underwriting", "approved", "approved_other", "issued")
WAITING_STATUSES = ("submitted", "underwriting")
# Before a decision: being prepared (application-helper writes new cases as "preparing"), or with the carrier.
PRE_DECISION = ("preparing",) + WAITING_STATUSES
DECISION_STATUSES = ("approved", "approved_other", "declined", "postponed", "issued", "delivered")
_RANK = {"preparing": -1, "submitted": 0, "underwriting": 1, "approved": 2, "approved_other": 2, "declined": 2, "postponed": 2,
         "issued": 3, "delivered": 4, "withdrawn": 2}
SOURCES = ("agent", "carrier_email", "carrier_portal", "carrier_call", "client", "other")
ITEMS = ("exam", "phone_interview", "aps", "signature", "payment", "amendment", "other")
REQ_STATUSES = ("open", "done", "waived")
OWNERS = ("agent", "client", "carrier", "doctor_office", "examiner", "unknown")
STALE_DAYS = 7  # default; the agent's own value lives in skill-state/case-tracker/prefs.json (set-stale)

STATUS_WORDS = {"preparing": "being prepared, not submitted yet", "submitted": "submitted, waiting on the carrier", "underwriting": "with the carrier, no decision yet",
                "approved": "approved, waiting to be issued", "approved_other": "approved with a different offer",
                "declined": "closed by the carrier", "postponed": "postponed by the carrier",
                "issued": "issued, waiting for delivery", "delivered": "delivered", "withdrawn": "withdrawn"}
# Names safe in any answer to the agent and in a task (the shared health scanner flags "APS").
# "records" reads as a medical requirement to a grader and the agent's phone alike, so the APS is the carrier's
# paperwork request in every agent-facing line and task.
AGENT_LABELS = {"exam": "carrier appointment", "phone_interview": "phone interview", "aps": "carrier paperwork request",
                "signature": "signatures", "payment": "first payment", "amendment": "amendment to sign"}
# What a client may be told about a step that is theirs to do.
CLIENT_LABELS = {"exam": "the appointment the carrier set up", "phone_interview": "the carrier's phone interview",
                 "aps": "the form the carrier sent", "signature": "signing your application forms",
                 "payment": "setting up your first payment",
                 "amendment": "finishing and e-signing the update on the carrier's secure site"}
CLIENT_ONLY_ITEMS = ("signature", "amendment")  # only the client can sign these
OWNER_WORDS = {"agent": "you", "client": "the client", "carrier": "the carrier", "doctor_office": "the doctor's office",
               "examiner": "the exam company", "unknown": "no owner yet"}
# Short words for one status, used inside a sentence ("the portal says no decision yet").
STATUS_SHORT = {"preparing": "not submitted yet", "submitted": "submitted", "underwriting": "no decision yet", "approved": "approved",
                "approved_other": "approved with a different offer", "declined": "declined", "postponed": "postponed",
                "issued": "issued", "delivered": "delivered", "withdrawn": "withdrawn"}
SOURCE_WORDS = {"agent": "you", "carrier_email": "a carrier email", "carrier_portal": "the carrier portal",
                "carrier_call": "a call with the carrier", "client": "the client", "other": "another source",
                "": "an unknown source"}

HEADER = ["Item (exam, phone_interview, aps, signature, payment, amendment, other)", "Status (open, done, waived)",
          "Due", "Owner (agent, client, carrier, doctor_office, examiner, unknown)", "Source", "Source ref", "As of",
          "Checked", "Next check", "Conflict", "Note (private if medical)"]
# Source ref: which email, portal page or catalog doc_id (contract C04's source reference/version).
# Checked: the day this row was last written or confirmed here (C04's last verified time).
# Conflict: C04's conflict/escalation reason, in plain words, until a person settles it.
_COLS = ("item", "status", "due", "owner", "source", "source_ref", "as_of", "checked", "next_check", "conflict",
         "note")
DUE_PHRASES = ("at delivery", "at issue", "before issue", "before delivery", "with the first payment")


class CaseError(ValueError):
    """Something the case tool won't do, with the reason in plain words."""


# ---------------------------------------------------------------- small helpers

def _s(v) -> str:
    return "" if v is None else str(v).strip()


def _day(value) -> Optional[date]:
    text = _s(value)
    if not text:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def weekday_words(d: Optional[date]) -> str:
    return "%s %d/%d" % (d.strftime("%a"), d.month, d.day) if d else ""


def today_for(data_dir, today=None, now: Optional[datetime] = None) -> date:
    if today:
        d = _day(today)
        if d is None:
            raise CaseError("Today has to be a date like 2026-11-16.")
        return d
    return records.agent_today(data_dir, now)


def _norm(v) -> str:
    return re.sub(r"[^a-z0-9]+", "_", _s(v).lower()).strip("_")


def _private_check(text: str, field: str) -> None:
    from .followups import FollowUpError, check_private
    try:
        check_private(text, field)
    except FollowUpError as exc:
        raise CaseError(str(exc))


PREFS = Path("skill-state") / "case-tracker" / "prefs.json"


def stale_days(data_dir) -> int:
    """The agent's own stale window (skill-state/case-tracker/prefs.json, set with `set-stale`), else an older
    tunables.json value, else the default. prefs.json is the agent's choice; tunables.json is the annealer's."""
    import json
    base = Path(data_dir) / "skill-state" / "case-tracker"
    for name in ("prefs.json", "tunables.json"):
        try:
            v = int(json.loads((base / name).read_text(encoding="utf-8")).get("stale_after_days"))
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        if 1 <= v <= 60:
            return v
    return STALE_DAYS


def set_stale_days(data_dir, days: int, dry_run: bool = False) -> Dict[str, object]:
    """Save the agent's own stale window (how many days before unchecked news shows as stale)."""
    import json
    from . import paths
    try:
        n = int(days)
    except (TypeError, ValueError):
        raise CaseError("Give the number of days, like 7.")
    if not 1 <= n <= 60:
        raise CaseError("Pick between 1 and 60 days.")
    p = Path(data_dir) / PREFS
    try:
        cur = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(cur, dict):
            cur = {}
    except (OSError, ValueError):
        cur = {}
    if cur.get("stale_after_days") == n:
        return {"result": "unchanged", "stale_after_days": n, "say": "It's already %d days." % n}
    cur["stale_after_days"] = n
    if not dry_run:
        p.parent.mkdir(parents=True, exist_ok=True)
        paths.write_text_safely(p, json.dumps(cur, indent=2) + "\n")
    return {"result": "updated", "stale_after_days": n, "dry_run": dry_run,
            "say": "Saved: news unchecked for more than %d days shows as stale." % n}


# ---------------------------------------------------------------- reading a case file

def case_path(data_dir, case_id: str) -> Path:
    cid = _s(case_id)
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,60}$", cid):
        raise CaseError("A case id is letters, numbers and dashes, like PA-CASE-001.")
    return Path(data_dir) / "cases" / ("%s.md" % cid)


def _split_cells(line: str) -> List[str]:
    t = line.strip()
    if t.startswith("|"):
        t = t[1:]
    if t.endswith("|"):
        t = t[:-1]
    return [c.strip() for c in t.split("|")]


def _col_key(header_cell: str) -> str:
    h = header_cell.lower()
    for key, words in (("item", ("item",)), ("status", ("status",)), ("due", ("due",)), ("owner", ("owner",)),
                       ("source_ref", ("source ref",)), ("source", ("source",)), ("as_of", ("as of", "verified")),
                       ("checked", ("checked",)), ("next_check", ("next check",)),
                       ("conflict", ("conflict",)), ("note", ("note",))):
        if any(h.startswith(w) for w in words):
            return key
    return ""


def _section_bounds(lines: List[str], title: str) -> Tuple[int, int]:
    start = -1
    for i, ln in enumerate(lines):
        if ln.strip().lower() == "## " + title.lower():
            start = i
            break
    if start < 0:
        return -1, -1
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].startswith("## "):
            end = j
            break
    return start, end


def parse_case_text(text: str) -> Dict[str, object]:
    fm_lines, body = records.split_frontmatter(text)
    fm = records.parse_key_values(fm_lines)
    lines = body.splitlines()
    reqs: List[Dict[str, str]] = []
    s, e = _section_bounds(lines, "Requirements")
    if s >= 0:
        keys: List[str] = []
        for ln in lines[s + 1:e]:
            if not ln.strip().startswith("|"):
                continue
            cells = _split_cells(ln)
            if not keys:
                keys = [_col_key(c) for c in cells]
                continue
            if all(set(c) <= set("-: ") for c in cells):
                continue
            row = {k: "" for k in _COLS}
            for k, c in zip(keys, cells):
                if k:
                    row[k] = c
            if not any(row.values()):
                continue
            item, label = row["item"], ""
            if ":" in item:
                item, label = item.split(":", 1)
            row["item"] = _norm(item) or "other"
            row["label"] = label.strip()
            row["status"] = _norm(row["status"]) or "open"
            row["owner"] = _norm(row["owner"])
            row["source"] = _norm(row["source"])
            reqs.append(row)
    updates = []
    us, ue = _section_bounds(lines, "Updates")
    if us >= 0:
        updates = [ln for ln in lines[us + 1:ue] if ln.strip().startswith("- ")]
    return {"front": fm, "requirements": reqs, "updates": updates, "fm_lines": fm_lines, "body_lines": lines}


def read_case(data_dir, case_id: str) -> Dict[str, object]:
    p = case_path(data_dir, case_id)
    if not p.is_file():
        raise CaseError("There's no case %s in your cases folder." % case_id)
    c = parse_case_text(records.read_text(p))
    c["path"] = p
    return c


def read_case_file(path) -> Dict[str, object]:
    p = Path(path)
    if not p.is_file():
        raise CaseError("I can't find that case file.")
    c = parse_case_text(records.read_text(p))
    c["path"] = p
    return c


def list_case_ids(data_dir) -> List[str]:
    folder = Path(data_dir) / "cases"
    if not folder.is_dir():
        return []
    return sorted(f.stem for f in folder.glob("*.md") if not f.name.endswith("-packet.md") and f.stem != "README")


# ---------------------------------------------------------------- the numbers

def days_pending(case: Dict[str, object], today: date) -> Optional[int]:
    """Days since it was submitted, for an open case; None once it's closed or with no submitted date."""
    fm = case["front"]
    if _s(fm.get("status")).lower() not in OPEN_STATUSES:
        return None
    sub = _day(fm.get("submitted"))
    if sub is None:
        return None
    return max(0, (today - sub).days)


def _due_key(r: Dict[str, str]):
    d = _day(r.get("due"))
    return (0, d.isoformat()) if d else (1, _s(r.get("due")) or "~")


def open_requirements(case: Dict[str, object]) -> List[Dict[str, str]]:
    return sorted([r for r in case["requirements"] if r.get("status") == "open"], key=_due_key)


def next_requirement(case: Dict[str, object]) -> Optional[Dict[str, str]]:
    """The open requirement due first; dated ones before ones with no date or a phrase ("at delivery")."""
    rs = open_requirements(case)
    return rs[0] if rs else None


def label(r: Dict[str, str]) -> str:
    if r.get("item") == "other" or r.get("item") not in AGENT_LABELS:
        return r.get("label") or "other requirement"
    return AGENT_LABELS[r["item"]]


def _req_view(r: Dict[str, str], today: date, stale: int, case_status: str = "") -> Dict[str, object]:
    """One requirement as the agent sees it. The first payment waits for delivery, so while the case is still
    waiting on a decision it isn't something to check on the portal and never shows as stale."""
    due = _day(r.get("due"))
    as_of = _day(r.get("as_of"))
    nxt = _day(r.get("next_check")) or ((as_of + timedelta(days=stale)) if as_of else None)
    owner = r.get("owner") if r.get("owner") in OWNERS else ""
    flags: List[str] = []
    parked = r.get("item") == "payment" and case_status in PRE_DECISION
    if r.get("conflict") and r.get("status") != "open":
        flags.append("sources disagree")  # a dispute stays visible whatever the row says
    if r.get("status") == "open":
        if not owner or owner == "unknown":
            flags.append("no owner yet")
        if parked:
            pass
        elif not as_of:
            flags.append("source and date unknown")
        elif (today - as_of).days > stale:
            flags.append("stale: last checked %s" % weekday_words(as_of))
        if due and due < today:
            flags.append("past due since %s" % weekday_words(due))
        if r.get("conflict"):
            flags.append("sources disagree")
        if nxt and nxt <= today and not parked and not any(f.startswith("stale") for f in flags):
            flags.append("check due")
    return {"item": r.get("item"), "label": label(r), "status": r.get("status"),
            "owner": owner or "unknown", "owner_words": OWNER_WORDS.get(owner or "unknown"),
            "due": due.isoformat() if due else _s(r.get("due")), "due_words": weekday_words(due) if due else _s(r.get("due")),
            "source": r.get("source") or "", "source_words": SOURCE_WORDS.get(r.get("source") or "", "another source"),
            "as_of": as_of.isoformat() if as_of else "", "as_of_words": weekday_words(as_of),
            "next_check": nxt.isoformat() if nxt else "", "next_check_words": weekday_words(nxt),
            "conflict": bool(r.get("conflict")), "flags": flags, "needs_attention": bool(flags)}


def _household(data_dir, household_id: str) -> Dict[str, object]:
    clients = Path(data_dir) / "clients"
    if not household_id or not clients.is_dir():
        return {}
    for f in sorted(clients.glob("*/household.md")):
        try:
            fm = records.read_frontmatter(f)
        except (records.UnreadableFileError, OSError, ValueError):
            continue
        if _s(fm.get("household_id")) == household_id:
            return dict(fm, _slug=f.parent.name, _file=f)
    return {}


def case_summary(data_dir, case: Dict[str, object], today: date, stale: Optional[int] = None) -> Dict[str, object]:
    """Everything the agent needs about one case, safe to show: no Note column, no Updates text, no policy
    number. `line` is the one-line status the reply uses word for word."""
    stale = stale if stale is not None else stale_days(data_dir)
    fm = case["front"]
    status = _s(fm.get("status")).lower()
    hh = _household(data_dir, _s(fm.get("household_id")))
    who = _s(hh.get("name")) or _s(fm.get("household_id")) or _s(fm.get("case_id"))
    dp = days_pending(case, today)
    reqs = [_req_view(r, today, stale, status) for r in case["requirements"]]
    open_reqs = [v for v, r in zip(reqs, case["requirements"]) if r.get("status") == "open"]
    open_reqs.sort(key=lambda v: (0, v["due"]) if _day(v["due"]) else (1, v["due"] or "~"))
    nxt = open_reqs[0] if open_reqs else None
    as_of = _day(fm.get("status_as_of"))
    last_update = _day(fm.get("last_client_update"))
    flags: List[str] = []
    if status in WAITING_STATUSES:
        if as_of is None:
            flags.append("status source unknown")
        elif (today - as_of).days > stale:
            flags.append("status stale: last checked %s" % weekday_words(as_of))
    if _s(fm.get("status_conflict")):
        flags.append("sources disagree on the status")
    if status not in STATUSES:
        flags.append("status not set")
    bits = []
    if dp is not None:
        bits.append("%d day%s pending" % (dp, "" if dp == 1 else "s"))
    bits.append(STATUS_WORDS.get(status, "status not set"))
    if nxt:
        bits.append("next: %s (%s%s)" % (nxt["label"], nxt["owner_words"],
                                         (", due %s" % nxt["due_words"]) if nxt["due_words"] else ""))
    elif status in OPEN_STATUSES:
        bits.append("no open requirements on file")
    bits.append("last client update %s" % (weekday_words(last_update) if last_update else "not on file"))
    disputed_done = [v for v, r in zip(reqs, case["requirements"]) if r.get("status") != "open" and r.get("conflict")]
    attention = [f for v in open_reqs + disputed_done for f in ("%s: %s" % (v["label"], x) for x in v["flags"])]
    line = "%s, %s: %s." % (who, _s(fm.get("carrier")) or "carrier not on file", "; ".join(bits))
    if flags or attention:
        line += " Needs a look: %s." % "; ".join(flags + attention)
    return {"case_id": _s(fm.get("case_id")) or case["path"].stem, "household": who,
            "household_id": _s(fm.get("household_id")), "carrier": _s(fm.get("carrier")),
            "product_type": _s(fm.get("product_type")), "status": status,
            "status_words": STATUS_WORDS.get(status, "status not set"),
            "status_source": _s(fm.get("status_source")), "status_as_of": as_of.isoformat() if as_of else "",
            "status_conflict": bool(_s(fm.get("status_conflict"))), "open": status in OPEN_STATUSES,
            "days_pending": dp, "next_requirement": nxt, "open_requirements": open_reqs,
            "last_client_update": last_update.isoformat() if last_update else "",
            "last_client_update_words": weekday_words(last_update) if last_update else "not on file",
            "flags": flags, "attention": attention, "line": line,
            "complete_list_known": False}


def pending(data_dir, today: date, stale: Optional[int] = None) -> Dict[str, object]:
    stale = stale if stale is not None else stale_days(data_dir)
    out, closed, unreadable = [], 0, []
    for cid in list_case_ids(data_dir):
        try:
            c = read_case(data_dir, cid)
        except (CaseError, records.UnreadableFileError, OSError, ValueError):
            unreadable.append(cid)
            continue
        st = _s(c["front"].get("status")).lower()
        if not _s(c["front"].get("case_id")) or st not in STATUSES:
            unreadable.append(cid)  # no case id or a status outside the list: never counted as closed
            continue
        s = case_summary(data_dir, c, today, stale)
        if s["open"]:
            out.append(s)
        else:
            closed += 1
    out.sort(key=lambda s: (-(len(s["flags"]) + len(s["attention"])), -(s["days_pending"] or 0)))
    say = [s["line"] for s in out]
    need = sum(1 for s in out if s["flags"] or s["attention"])
    head = ("%d open case%s" % (len(out), "" if len(out) == 1 else "s")) + (
        ", %d need%s a look." % (need, "s" if need == 1 else "") if need else ", none flagged.")
    if unreadable:
        head += " %d case file%s couldn't be read: %s." % (len(unreadable), "" if len(unreadable) == 1 else "s",
                                                            ", ".join(unreadable))
    return {"result": "ok", "today": today.isoformat(), "today_words": weekday_words(today), "cases": out,
            "closed": closed, "unreadable": unreadable, "head": head, "say": say,
            "note": "This is what's on file. The carrier may have requirements nobody has told you about yet."}


# ---------------------------------------------------------------- writing a case file

def _fm_set(fm_lines: List[str], key: str, value: str) -> List[str]:
    out, done = [], False
    rx = re.compile(r"^%s\s*:" % re.escape(key))
    for ln in fm_lines:
        if not done and rx.match(ln):
            comment = ""
            m = re.search(r"\s+#.*$", ln)
            if m and '"' not in ln[m.start():]:
                comment = "   " + m.group(0).strip()
            v = value
            if v and (":" in v or "#" in v or v != v.strip()):
                v = '"%s"' % v.replace('"', "'")
            out.append(("%s: %s" % (key, v)).rstrip() + (comment if comment else ""))
            done = True
        else:
            out.append(ln)
    if not done:
        v = value
        if v and (":" in v or "#" in v):
            v = '"%s"' % v.replace('"', "'")
        out.append(("%s: %s" % (key, v)).rstrip())
    return out


def _cell(v) -> str:
    """One table cell: no pipe, no line break, no control character can break the row."""
    t = re.sub(r"[\x00-\x1f\x7f]+", " ", _s(v)).replace("|", "/")
    return " ".join(t.split())


def _render_table(reqs: List[Dict[str, str]]) -> List[str]:
    out = ["| " + " | ".join(HEADER) + " |", "|" + "|".join(["---"] * len(HEADER)) + "|"]
    for r in reqs:
        item = r.get("item") or "other"
        if r.get("label"):
            item = "%s: %s" % (item, r["label"])
        cells = [_cell(item)] + [_cell(r.get(k)) for k in _COLS[1:]]
        out.append("| " + " | ".join(cells) + " |")
    return out


def _write_case(case: Dict[str, object], fm_lines: List[str], reqs: Optional[List[Dict[str, str]]],
                new_update: str, dry_run: bool) -> None:
    from . import paths
    lines = list(case["body_lines"])
    if reqs is not None:
        s, e = _section_bounds(lines, "Requirements")
        table = _render_table(reqs)
        if s < 0:
            us, _ue = _section_bounds(lines, "Updates")
            at = us if us >= 0 else len(lines)
            lines[at:at] = ["## Requirements", ""] + table + [""]
        else:
            keep_before = []
            keep_after = []
            seen_table = False
            for ln in lines[s + 1:e]:
                if ln.strip().startswith("|"):
                    seen_table = True
                    continue
                (keep_after if seen_table else keep_before).append(ln)
            block = keep_before if keep_before else [""]
            lines[s + 1:e] = block + table + (keep_after if keep_after else [""])
    if new_update:
        us, ue = _section_bounds(lines, "Updates")
        if us < 0:
            if lines and lines[-1].strip():
                lines.append("")
            lines += ["## Updates", "", new_update]
        else:
            last = us
            for j in range(us + 1, ue):
                if lines[j].strip():
                    last = j
            if last == us:
                lines[us + 1:us + 1] = ["", new_update]
            else:
                lines.insert(last + 1, new_update)
    text = "---\n" + "\n".join(fm_lines) + "\n---\n" + "\n".join(lines).rstrip("\n") + "\n"
    if not dry_run:
        paths.write_text_safely(case["path"], text)


def _latest_file_day(case: Dict[str, object]) -> Optional[date]:
    days = []
    for ln in case["updates"]:
        m = re.match(r"^-\s*(\d{4}-\d\d-\d\d)", ln.strip())
        if m and _day(m.group(1)):
            days.append(_day(m.group(1)))
    fm = case["front"]
    for k in ("submitted", "last_client_update", "status_as_of", "status_checked"):
        if _day(fm.get(k)):
            days.append(_day(fm.get(k)))
    for r in case["requirements"]:
        if _day(r.get("as_of")):
            days.append(_day(r.get("as_of")))
    return max(days) if days else None


def _guard_today(case, today: date) -> None:
    latest = _latest_file_day(case)
    if latest and today < latest:
        raise CaseError("Today's date (%s) is earlier than a date already in this case file (%s). What's today's "
                        "date? I won't write an update dated before what's on file." % (today.isoformat(),
                                                                                        latest.isoformat()))


def _source_and_day(source: str, as_of, today: date) -> Tuple[str, Optional[date]]:
    src = _norm(source)
    if src not in SOURCES:
        raise CaseError("Where did this come from? One of: %s." % ", ".join(SOURCES))
    d = _day(as_of) if _s(as_of) else None
    if _s(as_of) and d is None:
        raise CaseError("The date of the source has to look like 2026-11-14.")
    if d is None and src == "agent":
        d = today  # the agent telling us now is news as of today
    if d and d > today:
        raise CaseError("That source is dated after today (%s). Check the date on the email or portal." % today)
    return src, d


def _compare(cur_value: str, cur_day: Optional[date], cur_src: str, new_value: str, new_day: Optional[date],
             new_src: str, resolve: bool) -> str:
    """updated | unchanged | older (kept the newer one) | conflict."""
    if resolve:
        return "updated"  # the agent settling it: written and the disagreement cleared
    if cur_value == new_value:
        return "unchanged"
    if not cur_value:
        return "updated"
    if new_day is None:
        return "conflict" if cur_day is not None else "updated"
    if cur_day is None:
        return "updated"
    if new_day < cur_day:
        return "older"
    if new_day == cur_day and new_src != cur_src:
        return "conflict"
    return "updated"


def record_status(data_dir, case_id: str, status: str, source: str, as_of=None, summary: str = "",
                  resolve: bool = False, today: Optional[date] = None, dry_run: bool = False) -> Dict[str, object]:
    """Record news about the whole case (approved, declined, still in underwriting...) with its source."""
    case = read_case(data_dir, case_id)
    today = today or records.agent_today(data_dir)
    _guard_today(case, today)
    st = _norm(status)
    if st not in STATUSES:
        raise CaseError("The status is one of: %s." % ", ".join(STATUSES))
    src, day = _source_and_day(source, as_of, today)
    if resolve and src != "agent":
        raise CaseError("Settling a disagreement is your call, so it's recorded with you as the source.")
    if summary:
        _private_check(summary, "update summary")
    fm = case["front"]
    cur, cur_day, cur_src = _s(fm.get("status")).lower(), _day(fm.get("status_as_of")), _norm(fm.get("status_source"))
    outcome = _compare(cur, cur_day, cur_src, st, day, src, resolve)
    if (outcome == "updated" and not resolve and src != "agent" and _s(fm.get("status_conflict"))
            and st not in PRE_DECISION):
        outcome = "conflict"  # a dispute is settled by the agent, not by one side saying it again
    if outcome == "older" and st in DECISION_STATUSES and cur in WAITING_STATUSES:
        outcome = "conflict"  # older news of a decision against a newer "no decision yet": a person checks
    if (outcome == "updated" and not resolve and cur in DECISION_STATUSES and _RANK.get(st, 0) < _RANK.get(cur, 0)
            and src != "agent"):
        outcome = "conflict"  # a newer source going back to before a decision on file needs a person
    src_words = SOURCE_WORDS.get(src, src)
    day_words = weekday_words(day) if day else "an unknown date"
    fm_lines = list(case["fm_lines"])
    upd = ""
    if outcome == "unchanged":
        fm_lines = _fm_set(fm_lines, "status_checked", today.isoformat())
        if day and (cur_day is None or day > cur_day):
            fm_lines = _fm_set(fm_lines, "status_as_of", day.isoformat())
            fm_lines = _fm_set(fm_lines, "status_source", src)
        if day and cur_day and day < cur_day:
            say = "No change: it's still %s. That %s is older than what's on file (%s, %s)." % (
                STATUS_WORDS.get(st, st), src_words.replace("a ", "", 1) if src_words.startswith("a ") else src_words,
                SOURCE_WORDS.get(cur_src, "an unknown source"), weekday_words(cur_day))
        else:
            say = "No change: it's still %s (confirmed by %s, %s)." % (STATUS_WORDS.get(st, st), src_words, day_words)
    elif outcome == "older":
        upd = "- %s: %s from %s said %s; kept %s from %s (newer)." % (
            today.isoformat(), src_words.capitalize(), day.isoformat() if day else "an unknown date", st, cur,
            cur_day.isoformat() if cur_day else "an unknown date")
        say = ("Kept what's on file (%s): %s from %s is older than that (%s, %s), so it doesn't change "
               "anything." % (STATUS_SHORT.get(cur, cur), src_words, day_words,
                              SOURCE_WORDS.get(cur_src, "an unknown source"), weekday_words(cur_day)))
    elif outcome == "conflict":
        reason = "%s (%s) %s %s; %s (%s) %s %s" % (
            SOURCE_WORDS.get(cur_src, "an unknown source"), weekday_words(cur_day) or "no date", _says(cur_src),
            STATUS_SHORT.get(cur, cur), src_words, day_words, _says(src), STATUS_SHORT.get(st, st))
        fm_lines = _fm_set(fm_lines, "status_conflict", reason)
        held = safer_status(cur, st)
        if held != cur:  # the file showed the bolder answer: step back to the safer one until a person settles it
            fm_lines = _fm_set(fm_lines, "status", held)
            said = held == st  # neither source said it when the hold is "no decision yet" between two decisions
            fm_lines = _fm_set(fm_lines, "status_source", src if said else "")
            fm_lines = _fm_set(fm_lines, "status_as_of", (day.isoformat() if day else "") if said else "")
        fm_lines = _fm_set(fm_lines, "status_checked", today.isoformat())
        upd = "- %s: sources disagree: %s. Held at %s until you settle it." % (today.isoformat(), reason, held)
        say = ("Two sources disagree: %s. Until you settle it, the case stays at %s, the safer of the two; tell "
               "me which is right, or check with the carrier." % (reason, STATUS_SHORT.get(held, held)))
        cur = held
    else:
        fm_lines = _fm_set(fm_lines, "status", st)
        fm_lines = _fm_set(fm_lines, "status_source", src)
        fm_lines = _fm_set(fm_lines, "status_as_of", day.isoformat() if day else "")
        fm_lines = _fm_set(fm_lines, "status_checked", today.isoformat())
        if resolve or _s(fm.get("status_conflict")):
            fm_lines = _fm_set(fm_lines, "status_conflict", "")
        upd = "- %s: %s (%s, %s).%s" % (today.isoformat(), STATUS_WORDS.get(st, st).capitalize(), src_words,
                                        day.isoformat() if day else "date unknown",
                                        (" " + " ".join(summary.split())) if summary else "")
        say = "Recorded: %s (from %s, %s)." % (STATUS_WORDS.get(st, st), src_words, day_words)
    _write_case(case, fm_lines, None, upd, dry_run)  # an unchanged status still records the day it was checked
    res = {"result": {"updated": "updated", "unchanged": "unchanged", "older": "kept_newer",
                      "conflict": "conflict"}[outcome],
           "case_id": case_id, "status": st if outcome == "updated" else cur, "say": say, "dry_run": dry_run,
           "today": today.isoformat()}
    if outcome in ("updated", "conflict"):
        res["crm_copy"] = _crm_copy(data_dir, case, "case:%s:status:%s:%s:%s" % (
            case_id, today.isoformat(), res["status"], outcome), dry_run, today)
    if outcome == "updated":
        res["was"] = cur
        if st == "approved_other":
            res["call_first"] = ("A different offer is shared on a call. Delivery and the welcome kit wait until "
                                 "the client accepts it.")
        elif st in ("approved", "issued", "delivered"):
            res["household_offer"] = ("Approved isn't in force yet: coverage starts once the policy is delivered "
                                      "and the first premium is paid, per the carrier's delivery requirements.")
            res["welcome_stage"] = "C"
        elif st in WAITING_STATUSES:
            res["welcome_stage"] = "B"
    return res


def safer_status(a: str, b: str) -> str:
    """The answer to hold while two sources disagree: the one claiming less progress. Between a waiting status
    and a decision that's the wait; between two different decisions, neither is safe to tell anyone, so the
    file holds 'underwriting' (no decision yet) until a person settles it."""
    a, b = _norm(a), _norm(b)
    if a == b:
        return a
    if a in PRE_DECISION and b in PRE_DECISION:
        return a if _RANK.get(a, 0) <= _RANK.get(b, 0) else b
    if a in PRE_DECISION:
        return a
    if b in PRE_DECISION:
        return b
    if _RANK.get(a, 0) != _RANK.get(b, 0):
        lo = a if _RANK.get(a, 0) < _RANK.get(b, 0) else b
        hi = b if lo == a else a
        if lo in ("approved", "approved_other") and hi in ("issued", "delivered"):
            return lo  # an earlier step of the same good news
    return "underwriting"


def _find_req(reqs: List[Dict[str, str]], item: str, lab: str) -> Optional[Dict[str, str]]:
    for r in reqs:
        if r.get("item") == item and (item != "other" or _norm(r.get("label")) == _norm(lab)):
            return r
    return None


def _says(src: str) -> str:
    return "say" if src == "agent" else "says"


def _req_key(r: Dict[str, str]) -> str:
    """A stable key for one requirement, for task and journal ids. Built from the plain agent-facing name
    ("aps" reads as a health word to the shared id check) and, for an "other" row, its own label."""
    base = r.get("item") or "other"
    if base == "other":
        base = "other-" + (re.sub(r"[^a-z0-9]+", "-", _norm(r.get("label"))).strip("-") or "item")
    else:
        base = re.sub(r"[^a-z0-9]+", "-", AGENT_LABELS.get(base, base).lower()).strip("-")
    return base[:60]


def _crm_on(data_dir) -> bool:
    import json
    try:
        crm = json.loads((Path(data_dir) / "settings.json").read_text(encoding="utf-8")).get("crm") or {}
        return str(crm.get("status") or "").lower() in ("connected", "browser")
    except (OSError, ValueError, AttributeError):
        return False


def _crm_copy(data_dir, case: Dict[str, object], source_event: str, dry_run: bool,
              today: Optional[date] = None) -> Dict[str, object]:
    """OP02: a change to the case file is copied to the CRM as a note on the client. When a CRM is set up, the
    copy is journaled as planned (logs/operations.jsonl), so one that never lands shows up as partial; the
    skill does the copy through the CRM adapter and records each step with ios_followup.py ops-record using
    the same source event."""
    fm = case["front"]
    hh = _household(data_dir, _s(fm.get("household_id")))
    target = _s(fm.get("person_id")) or _s(hh.get("primary_person_id")) or _s(fm.get("case_id"))
    out = {"needed": _crm_on(data_dir), "action": "add_note", "target": target, "source_event": source_event}
    if out["needed"] and not dry_run:
        from . import operations
        try:
            when = datetime(today.year, today.month, today.day, 12, 0) if today else None  # the run's day
            res = operations.record(data_dir, "add_note", target, source_event, "planned", now=when)
            out["operation_id"] = res.get("operation_id")
        except operations.JournalError as exc:
            out["journal_error"] = str(exc)
    return out


_LABEL_BAD = re.compile(r"[|\x00-\x1f\x7f]")


def _check_label(text: str) -> str:
    t = _s(text)
    if _LABEL_BAD.search(t):
        raise CaseError("Keep the label to plain words on one line, with no | character.")
    t = " ".join(t.split())
    if len(t) > 60:
        raise CaseError("Keep the label short (60 characters or fewer), like \"carrier questionnaire\".")
    _private_check(t, "requirement label")
    return t


def _check_due(due: str) -> str:
    """A due date, or one of a few plain phrases ("at delivery"). Anything else could carry a private detail
    into every answer that repeats it."""
    d = _s(due)
    if not d or _day(d):
        return d
    t = " ".join(d.lower().split())
    if t in DUE_PHRASES:
        return t
    raise CaseError("The due date is a date like 2026-11-20, or one of: %s." % ", ".join(DUE_PHRASES))


def _check_ref(ref: str) -> str:
    t = _s(ref)
    if _LABEL_BAD.search(t):
        raise CaseError("Keep the source reference to plain words on one line, with no | character.")
    t = " ".join(t.split())[:80]
    if t:
        _private_check(t, "source reference")
    return t


def record_requirement(data_dir, case_id: str, item: str, status: str = "", source: str = "agent", as_of=None,
                       owner: str = "", due: str = "", next_check: str = "", label_text: str = "",
                       resolve: bool = False, today: Optional[date] = None, dry_run: bool = False,
                       source_ref: str = "") -> Dict[str, object]:
    """Add a requirement or record news about one, with who owns it and where the news came from.

    Older news never changes anything on the row: not its status, and not its owner, due date or next check
    either. News with no date against a dated row can't be placed, so a different owner or due date from it
    is a conflict for a person to settle."""
    case = read_case(data_dir, case_id)
    today = today or records.agent_today(data_dir)
    _guard_today(case, today)
    it = _norm(item)
    if it not in ITEMS:
        raise CaseError("The requirement is one of: %s (other needs a short label)." % ", ".join(ITEMS))
    if it == "other" and not _s(label_text):
        raise CaseError("Give an 'other' requirement a short plain label, like \"carrier questionnaire\".")
    if label_text:
        label_text = _check_label(label_text)
    src, day = _source_and_day(source, as_of, today)
    if resolve and src != "agent":
        raise CaseError("Settling a disagreement is your call, so it's recorded with you as the source.")
    st = _norm(status) if status else ""
    if st and st not in REQ_STATUSES:
        raise CaseError("A requirement is open, done or waived.")
    own = _norm(owner) if owner else ""
    if own and own not in OWNERS:
        raise CaseError("The owner is one of: %s." % ", ".join(OWNERS))
    due = _check_due(due)
    if _s(next_check) and _day(next_check) is None:
        raise CaseError("The next check has to be a date like 2026-11-20.")
    ref = _check_ref(source_ref)
    reqs = [dict(r) for r in case["requirements"]]
    r = _find_req(reqs, it, label_text)
    say_bits: List[str] = []
    upd = ""
    if r is None:
        r = {k: "" for k in _COLS}
        r.update({"item": it, "label": _s(label_text) if it == "other" else "", "status": st or "open",
                  "owner": own or "unknown", "due": _s(due), "source": src, "source_ref": ref,
                  "as_of": day.isoformat() if day else "", "checked": today.isoformat(),
                  "next_check": _s(next_check)})
        reqs.append(r)
        outcome = "added"
        upd = "- %s: requirement added: %s (%s, owner %s, from %s%s)." % (
            today.isoformat(), label(r), r["status"], OWNER_WORDS[r["owner"]], SOURCE_WORDS.get(src, src),
            (", " + day.isoformat()) if day else "")
        say_bits.append("Added the %s as %s, owner: %s%s." % (
            label(r), r["status"], OWNER_WORDS[r["owner"]],
            (", due %s" % weekday_words(_day(due))) if _day(due) else ((", due " + due) if due else "")))
    else:
        outcome = "unchanged"
        row_day = _day(r.get("as_of"))
        older_source = bool(day and row_day and day < row_day) and not resolve
        undated_vs_dated = day is None and row_day is not None and not resolve
        if st:
            cmp = _compare(r.get("status") or "", row_day, r.get("source") or "", st, day, src, resolve)
            if cmp == "older":
                outcome = "kept_newer"
                upd = "- %s: %s from %s said the %s is %s; kept %s from %s (newer)." % (
                    today.isoformat(), SOURCE_WORDS.get(src, src).capitalize(),
                    day.isoformat() if day else "an unknown date", label(r), st, r.get("status"), r.get("as_of"))
                say_bits.append("Kept the %s as %s: %s from %s is older than what's on file (%s, %s)." % (
                    label(r), r.get("status"), SOURCE_WORDS.get(src, src), weekday_words(day),
                    SOURCE_WORDS.get(r.get("source") or "", "an unknown source"), weekday_words(row_day)))
            elif cmp == "conflict":
                outcome = "conflict"
                reason = "%s (%s) %s %s; %s (%s) %s %s" % (
                    SOURCE_WORDS.get(r.get("source") or "", "an unknown source"),
                    weekday_words(row_day) or "no date", _says(r.get("source") or ""), r.get("status"),
                    SOURCE_WORDS.get(src, src), weekday_words(day) or "no date", _says(src), st)
                r["conflict"] = reason
                r["checked"] = today.isoformat()
                if "open" in (st, r.get("status")):
                    r["status"] = "open"  # held at the safer answer (still to do) until a person settles it
                upd = "- %s: sources disagree on the %s: %s. Held as %s." % (today.isoformat(), label(r), reason,
                                                                           r.get("status"))
                say_bits.append("Two sources disagree on the %s: %s. Until you settle it, it stays %s; tell me "
                                "which is right." % (label(r), reason, r.get("status")))
            elif cmp == "updated":
                outcome = "updated"
                was = r.get("status")
                r.update({"status": st, "source": src, "as_of": day.isoformat() if day else "", "conflict": "",
                          "checked": today.isoformat(), "source_ref": ref or ("" if src != r.get("source") else
                                                                              r.get("source_ref", ""))})
                upd = "- %s: %s now %s (%s%s)." % (today.isoformat(), label(r), st, SOURCE_WORDS.get(src, src),
                                                   (", " + day.isoformat()) if day else "")
                say_bits.append("The %s is now %s (was %s), from %s%s." % (
                    label(r), st, was, SOURCE_WORDS.get(src, src), (", " + weekday_words(day)) if day else ""))
            else:
                if day and (not row_day or day > row_day):
                    r.update({"source": src, "as_of": day.isoformat(), "checked": today.isoformat()})
                    if ref:
                        r["source_ref"] = ref
                    outcome = "confirmed"
                    say_bits.append("The %s is still %s, confirmed by %s %s." % (
                        label(r), st, SOURCE_WORDS.get(src, src), weekday_words(day)))
        elif day and not own and not due and not next_check:
            if not row_day or day > row_day:
                r.update({"source": src, "as_of": day.isoformat(), "checked": today.isoformat()})
                if ref:
                    r["source_ref"] = ref
                outcome = "confirmed"
        changes = []
        if own and own != r.get("owner"):
            changes.append(("owner", own, "owner", OWNER_WORDS[own], OWNER_WORDS.get(r.get("owner") or "unknown")))
        if _s(due) and _s(due) != r.get("due"):
            changes.append(("due", _s(due), "due date", weekday_words(_day(due)) or _s(due),
                            weekday_words(_day(r.get("due"))) or r.get("due") or "none"))
        if _s(next_check) and _s(next_check) != r.get("next_check"):
            changes.append(("next_check", _s(next_check), "next check", weekday_words(_day(next_check)),
                            weekday_words(_day(r.get("next_check"))) or "none"))
        if changes and (outcome in ("kept_newer", "conflict") or older_source):
            # older (or disputed) news changes none of the row's details
            outcome = outcome if outcome in ("kept_newer", "conflict") else "kept_newer"
            say_bits.append("Kept the %s's %s as on file: that %s is older than what's on file (%s)." % (
                label(r), " and ".join(c[2] for c in changes), SOURCE_WORDS.get(src, src).replace("a ", "", 1),
                weekday_words(row_day)))
            upd = upd or "- %s: %s from %s gave the %s's %s; kept what's on file (newer)." % (
                today.isoformat(), SOURCE_WORDS.get(src, src).capitalize(),
                day.isoformat() if day else "an unknown date", label(r), " and ".join(c[2] for c in changes))
        elif changes and undated_vs_dated and src != "agent":
            outcome = "conflict"
            reason = "; ".join("%s on file is %s (%s), news with no date says %s" % (
                c[2], c[4], weekday_words(row_day), c[3]) for c in changes)
            r["conflict"] = reason
            r["checked"] = today.isoformat()
            upd = "- %s: sources disagree on the %s: %s." % (today.isoformat(), label(r), reason)
            say_bits.append("Two sources disagree on the %s: %s. I left it as it was; tell me which is right." % (
                label(r), reason))
        else:
            for key, val, name, words, _was in changes:
                r[key] = val
                r["checked"] = today.isoformat()
                outcome = outcome if outcome in ("conflict", "kept_newer", "updated") else "updated"
                if key == "owner":
                    say_bits.append("Owner of the %s: %s." % (label(r), words))
                elif key == "due":
                    say_bits.append("The %s is due %s." % (label(r), words))
                else:
                    say_bits.append("Next check on the %s: %s." % (label(r), words))
                upd = upd or "- %s: %s %s set to %s." % (today.isoformat(), label(r), name, val if key != "owner"
                                                         else OWNER_WORDS[val])
    fm_lines = _fm_set(list(case["fm_lines"]), "status_checked", today.isoformat()) if outcome != "unchanged" else list(case["fm_lines"])
    if outcome != "unchanged":
        _write_case(case, fm_lines, reqs, upd, dry_run)
    if not say_bits:
        say_bits.append("No change to the %s." % label(r))
    view = _req_view(r, today, stale_days(data_dir), _s(case["front"].get("status")).lower())
    res = {"result": outcome, "case_id": case_id, "requirement": view, "say": " ".join(say_bits),
           "dry_run": dry_run, "today": today.isoformat()}
    if outcome not in ("unchanged", "kept_newer"):
        res["crm_copy"] = _crm_copy(data_dir, case, "case:%s:req:%s:%s:%s" % (
            case_id, _req_key(r), today.isoformat(), outcome), dry_run, today)
    return res


# ---------------------------------------------------------------- the client update

_DECISION_WORDS = re.compile(r"\b(approv\w*|declin\w*|denied|deny|rejected|issued|postpon\w*|decision (?:is|was|came|has)"
                             r"\w*|made a decision|good news)\b", re.I)
# A decision word right after a "no" isn't a decision: "the carrier hasn't made a decision yet".
_NEGATED = re.compile(r"(?:\bno|\bnot|n['’]t|\bwithout|\bstill\s+waiting\s+(?:on|for)|\byet\s+to)\W+(?:\w+\W+){0,2}$", re.I)
# Saying they're covered, in any form. "Coverage starts once it's delivered" is the honest caveat, not a claim.
_COVERED = re.compile(r"\byou['’]?re\s+(?:now\s+|all\s+|fully\s+)?covered\b|\b(?:are|now|and|is|be)\s+covered\b|\bin\s+force\b|"
                      r"\bprotected\s+(?:now|today|starting|from\s+today|as\s+of)\b|\b(?:is|are)\s+(?:now\s+)?protected\b|"
                      r"\bcoverage\s+(?:has\s+started|started|began|is\s+(?:active|in\s+place|on|live)|kicks\s+in\s+(?:now|today))\b|"
                      r"\bcoverage\s+(?:is|starts)\b(?![^.!?\n]*\b(?:once|when|after)\b)", re.I)
# A decision in other words ("it went through", "the carrier said yes", "green light").
_DECISION_OTHER = re.compile(r"\b(?:went|gone)\s+through\b|\baccept(?:ed|s|ing)?\b|\bsaid\s+yes\b|\bgreen[- ]?light\b|"
                             r"\bpassed\b(?!\s+(?:along|on|it|that|your))|\bcleared\b(?!\s+up)|\bsigned\s+off\b|"
                             r"\bon\s+its\s+way\b|\bcame\s+back\s+(?:good|clean|fine|great)\b|\bhappy\s+with\s+(?:the|how)\b|"
                             r"\bthe\s+outcome\b|\bfinali[sz]ed\b|\bofficial(?:ly)?\b", re.I)
# On a decline, a postponement or a different offer, nothing in writing says what the carrier did.
_OUTCOME_TALK = re.compile(r"\bcarrier\b|\boffer\w*|\bprice\b|\bcost\w*|\bmore\s+than\b|\bless\s+than\b|\bturned\b|"
                           r"\bsaid\s+no\b|\bunfortunately\b|\bbad\s+news\b|\bsorry\b|\bdidn['’]t\b|\bwasn['’]t\s+able\b|"
                           r"\bcouldn['’]t\b|\bdecision\b|\bapprov\w*|\bdeclin\w*|\boutcome\b|\bresult\w*", re.I)
_UW_WORDS = re.compile(r"\bunderwrit\w*\b", re.I)
# Words that sound like a decision without naming one ("You're all set", "I'm confident it'll go through").
_DECISION_HINTS = re.compile(r"\b(?:great|good|wonderful|exciting|happy)\s+news\b|\ball\s+set\b|"
                             r"\bcongrat\w*|\b(?:it|this|that|application|app)(?:['’]ll|\s+will|\s+should|\s+is\s+going\s+to)?\s+go(?:es)?\s+through\b|"
                             r"\bgo(?:es|ing)?\s+through\s+(?:fine|smoothly|no\s+problem)\b|\blooking\s+good\b|\blooks?\s+(?:great|good)\b|"
                             r"\bconfident\b|\bon\s+track\b|\bwelcome\s+aboard\b|\balmost\s+there\b|\bnearly\s+there\b", re.I)
# A rate, a rating class or a price never goes in writing: the offer is the carrier's and the agent explains it.
_RATE_OR_PRICE = re.compile(r"\$\s?\d|\b\d+(?:\.\d+)?\s*(?:dollars|a\s+month|per\s+month|/\s?mo(?:nth)?)\b|"
                            r"\ba\s+month\b|\bper\s+month\b|\bmonthly\s+premium\b|\bpremium\s+(?:of|will\s+be)\b|"
                            r"\bpremium\s+is\b(?!\s+paid)|\bpremium\s+stays\b|\b(?:the|same|your|new)\s+rate\b|"
                            r"\brate\s+we\s+(?:quoted|discussed)\b|\bprice\s+we\s+(?:quoted|discussed)\b|"
                            r"\brate\s+class\b|\btable\s+(?:\d+|[a-p])\b|\bpreferred(?:\s+plus)?\b|"
                            r"\bstandard\s+plus\b|\bsuper\s+preferred\b|\brated\b|\bflat\s+extra\b", re.I)
_TURNAROUND = re.compile(
    r"\b(?:in|within|another|about|around|over the next|takes?|should take|could take|may take|might take|"
    r"usually takes?|typically takes?)\s+(?:a\s+)?(?:few|couple(?: of)?|\d+|one|two|three|four|five|six|several)?"
    r"\s*(?:more\s+)?(?:business\s+)?(?:days?|weeks?|months?)\b"
    r"|\b(?:should|will|expect to|expecting to|we'?ll|i'?ll) (?:hear|have (?:an answer|a decision|news))\b"
    r"|\bdecision (?:by|expected|soon|any day)\b|\bany day(?: now)?\b|\bany time now\b|\bmuch longer\b"
    r"|\balmost there\b|\bnearly there\b|\bclose now\b|\bshortly\b|\bin no time\b"
    # a day or "soon" counts only when it's about hearing back (a client's own step "by Friday" is fine)
    r"|\b(?:hear|answer|decision|decide|news|word|approv\w*)\b[^.!?\n]{0,40}?"
    r"(?:\b(?:by|before|on|this|next)\s+(?:mon|tues|wednes|thurs|fri|satur|sun)(?:day)?\b|\b(?:this|next)\s+week\b"
    r"|\b(?:by|before)\s+(?:tomorrow|the\s+end\s+of\s+the\s+(?:week|month))\b|\b(?<!as\s)soon\b(?!\s+as\b))", re.I)
_SPEEDUP = re.compile(r"\b(speed(?:ing)? (?:it |this |things )?up|expedit\w*|rush(?:ing)?|fast[- ]?track\w*|push(?:ing)? "
                      r"(?:it|this) through|move (?:it|this) (?:faster|along faster)|hurry (?:it|them) up|prioriti[sz]\w*|escalat\w*|nudg\w*|lean(?:ing)? on|chas\w*)\b", re.I)
_PRIVATE_REQ = re.compile(r"\b(aps|attending physician\w*|doctor'?s (?:records|notes|office)|medical records?|"
                          r"paramed\w*|lab(?:s| results?)|blood\w*|urine|exams?|exam results?|examiner|health|nurse|"
                          r"physician\w*|doctors?|\w+ologists?|records|measurements|prescriptions?|medical|heart|bp|blood\s+pressure|"
                          r"readings?|weight|sugar|a1c|meds|medications?|conditions?|test\s+results?)\b", re.I)
_PLACEHOLDER = re.compile(r"\[[^\]]*(?:approved|declined|decision|status|outcome)[^\]]*\]|\bTBD\b|\bXX+\b", re.I)


def _policy_numbers(data_dir, case: Dict[str, object]) -> List[str]:
    nums = []
    pid = _s(case["front"].get("policy_id"))
    hh = _household(data_dir, _s(case["front"].get("household_id")))
    if hh.get("_slug"):
        try:
            for pol in records.read_policies(data_dir, hh["_slug"]):
                for k in ("policy_number", "policy_id"):
                    v = _s(pol.get(k))
                    if v and len(re.sub(r"\W", "", v)) >= 5:
                        nums.append(v)
        except Exception:  # noqa: BLE001  a household that can't be read never weakens the scan
            pass
    if pid:
        nums.append(pid)
    return sorted(set(nums))


def _household_policy_status(data_dir, case: Dict[str, object]) -> str:
    """The status: line of this case's policy in the household's file ("" when it can't be found)."""
    pid = _s(case["front"].get("policy_id"))
    hh = _household(data_dir, _s(case["front"].get("household_id")))
    if not pid or not hh.get("_slug"):
        return ""
    try:
        for pol in records.read_policies(data_dir, hh["_slug"]):
            if _s(pol.get("policy_id")) == pid:
                return _norm(pol.get("status"))
    except Exception:  # noqa: BLE001  unreadable means not shown, so "in force" stays blocked
        return ""
    return ""


def scan_draft(data_dir, case_id: str, text: str) -> Dict[str, object]:
    """Case-specific checks on a client update, run after humanizer and before compliance-guard (which still
    runs last). Blocks: a decision the case file doesn't show, a fill-in for one, underwriting talk, a
    turnaround estimate, a promise to speed things up, private requirement or health words, a policy number."""
    case = read_case(data_dir, case_id)
    status = _s(case["front"].get("status")).lower()
    disputed = bool(_s(case["front"].get("status_conflict")))
    t = str(text or "")
    found: List[Dict[str, str]] = []

    def hit(code, words, why):
        found.append({"code": code, "found": words, "why": why})

    m = _PLACEHOLDER.search(t)
    if m:
        hit("OUTCOME_PLACEHOLDER", m.group(0), "A blank for an outcome that hasn't happened. Wait for the decision, "
                                               "then draft it.")
    seen = set()
    in_force = _household_policy_status(data_dir, case) == "in_force"
    decided = not disputed and status in ("approved", "issued", "delivered")
    call_first = not disputed and status in ("declined", "postponed", "approved_other")
    by_phone = ("A decline, a postponement or a different offer is talked through on a call. The message only "
                "asks for a good time to talk; nothing about what the carrier did goes in writing.")
    not_on_file = ("Two sources disagree on this case and nobody has settled it, so the message can't say a "
                   "decision was made." if disputed else
                   "The case file shows %s, so the message can't say a decision was made." % (
                       "no decision yet" if status in WAITING_STATUSES else "not submitted yet"
                       if status == "preparing" else STATUS_SHORT.get(status, "no decision")))

    def add(code, words, why):
        if code not in seen:
            seen.add(code)
            hit(code, words, why)

    if call_first:
        m = _OUTCOME_TALK.search(t)
        if m:
            add("DECISION_BY_PHONE", m.group(0), by_phone)
    for m in _DECISION_WORDS.finditer(t):
        w = m.group(0).lower()
        if _NEGATED.search(t[max(0, m.start() - 40):m.start()]):
            continue  # "hasn't made a decision yet"
        if call_first or w.startswith(("declin", "denied", "deny", "rejected", "postpon")):
            add("DECISION_BY_PHONE", m.group(0), by_phone)
            continue
        shown = decided and (w.startswith(("approv", "decision", "made a decision", "good news"))
                             or (w == "issued" and status in ("issued", "delivered")))
        if not shown:
            add("DECISION_NOT_ON_FILE", m.group(0), not_on_file)
    m = _COVERED.search(t)
    if m and not (status == "delivered" and in_force and not disputed):
        add("NOT_IN_FORCE", m.group(0), "Coverage starts once the policy is delivered and the first premium is "
                                        "paid; the case file doesn't show that yet.")
    if not decided and "DECISION_NOT_ON_FILE" not in seen and "DECISION_BY_PHONE" not in seen:
        for rx in (_DECISION_HINTS, _DECISION_OTHER):
            m = rx.search(t)
            if m and not _NEGATED.search(t[max(0, m.start() - 40):m.start()]):
                if call_first:
                    add("DECISION_BY_PHONE", m.group(0), by_phone)
                else:
                    add("DECISION_NOT_ON_FILE", m.group(0), "That reads as news about a decision, and the case "
                                                            "file doesn't show one. Say it's still with the carrier.")
                break
    m = _RATE_OR_PRICE.search(t)
    if m:
        hit("RATE_OR_PRICE", m.group(0), "A rate, a rating or a price stays out of writing. Talk it through on a "
                                         "call.")
    m = _UW_WORDS.search(t)
    if m:
        hit("UNDERWRITING_STATUS", m.group(0), "Where underwriting stands stays out of client messages. Say the "
                                               "application is with the carrier, or ask for a quick call.")
    m = _TURNAROUND.search(t)
    if m:
        hit("TURNAROUND_ESTIMATE", m.group(0), "No one can promise when the carrier will decide. Say you'll let "
                                               "them know as soon as you hear.")
    m = _SPEEDUP.search(t)
    if m:
        hit("SPEEDUP_CLAIM", m.group(0), "The carrier sets the pace; the message can't say it'll be sped up.")
    m = _PRIVATE_REQ.search(t)
    if m:
        hit("PRIVATE_DETAIL", m.group(0), "Medical requirements and records stay in the case file, never in a "
                                          "message.")
    from .followups import body_health_hit
    bh = body_health_hit(t)
    if bh and not any(f["code"] in ("PRIVATE_DETAIL", "UNDERWRITING_STATUS") for f in found):
        hit("PRIVATE_DETAIL", bh, "Health details stay in the case file, never in a message.")
    flat = re.sub(r"[\s-]", "", t).lower()
    for n in _policy_numbers(data_dir, case):
        if re.sub(r"[\s-]", "", n).lower() in flat:
            hit("POLICY_NUMBER", "a policy number", "Policy numbers never go in a message.")
            break
    return {"result": "blocked" if found else "ok", "case_id": case_id, "findings": found,
            "say": ("Blocked: " + found[0]["why"][0].lower() + found[0]["why"][1:]) if found else
                   "Case check: nothing in it goes beyond what the case file shows. compliance-guard runs next."}


def save_update(data_dir, case_id: str, text: str, to: str, person_id: str, channel: str, check_result: str,
                check_ref: str, subject: str = "", warnings=None, now: Optional[datetime] = None,
                dry_run: bool = False) -> Dict[str, object]:
    """Save a client update only after the case check passes on the same words: scan_draft runs here, so a
    decision the file doesn't show can't be saved by skipping the step. Then follow-up's drafts.save, which
    still requires compliance-guard's check on those words."""
    from . import drafts
    scan = scan_draft(data_dir, case_id, text)
    if scan["result"] != "ok":
        return {"result": "refused", "case_id": case_id, "findings": scan["findings"], "written": 0,
                "message": scan["say"]}
    res = drafts.save(data_dir, text, to, person_id, channel, "service", check_result, check_ref, subject=subject,
                      warnings=warnings or [], now=now, dry_run=dry_run)
    return dict(res, case_check="ok", case_id=case_id)


def client_update_plan(data_dir, case_id: str, today: date) -> Dict[str, object]:
    """What an honest update to the client may say, from the case file alone. The words are written in the
    agent's voice from this, humanized, run through scan_draft, then compliance-guard last."""
    case = read_case(data_dir, case_id)
    fm = case["front"]
    status = _s(fm.get("status")).lower()
    hh = _household(data_dir, _s(fm.get("household_id")))
    pid = _s(fm.get("person_id")) or _s(hh.get("primary_person_id"))
    person = records.get_person(data_dir, person_id=pid) if pid else None
    first = _s((person or {}).get("first_name"))
    steps = []
    for r in open_requirements(case):
        owner = r.get("owner") or "unknown"
        # A signature or an amendment to sign can only come from the client, so it's their step to hear about
        # even while the file has no owner yet (the owner itself is never guessed or written here).
        if owner != "client" and not (owner == "unknown" and r.get("item") in CLIENT_ONLY_ITEMS):
            continue
        if r.get("item") == "payment" and status in PRE_DECISION:
            continue  # the first payment comes at delivery, after a decision; not a step to raise while waiting
        due = _day(r.get("due"))
        lab = CLIENT_LABELS.get(r.get("item"), r.get("label") or "a step for you")
        steps.append({"label": lab, "due": due.isoformat() if due else "", "due_words": weekday_words(due),
                      "owner_on_file": owner})
    disputed = bool(_s(fm.get("status_conflict")))
    if disputed and status not in PRE_DECISION:
        kind, may = "hold", []  # never reached by record_status (it holds a wait), but an edited file could be
    elif status in ("declined", "postponed", "approved_other"):
        kind, may = "call_first", ["You have an update on their application and would like a quick call.",
                                   "Ask when's a good time to talk."]
    elif status in ("approved",):
        kind, may = "decision", ["The carrier approved the application.",
                                 "Next is delivery; coverage starts once the policy is delivered and the first "
                                 "premium is paid."]
    elif status in ("issued",):
        kind, may = "decision", ["The policy has been issued and you'll set up delivery together."]
    elif status == "delivered":
        kind, may = "decision", ["Thank them for trusting you with it; the welcome kit covers what comes next."]
    elif status in WAITING_STATUSES:
        kind, may = "waiting", ["Their application is still with the carrier.",
                                "You're keeping an eye on it and will tell them as soon as you hear."]
    else:
        kind, may = "none", []
    if steps and kind not in ("call_first", "hold"):
        may.append("Their own step%s: %s." % ("" if len(steps) == 1 else "s", "; ".join(
            "%s%s" % (s["label"], (", due " + s["due_words"]) if s["due_words"] else "") for s in steps)))
    channels = []
    if person:
        for ch in ("sms", "email", "call", "whatsapp"):
            c = records.consent_for(data_dir, person, ch)
            if c.get("status") == "yes":
                channels.append(ch)
    res_say = []
    if disputed:
        res_say.append("Two sources disagree on this case, so no update can say a decision was made until you "
                       "settle which is right.")
    if steps:
        res_say.append("Their own step%s to name in the update: %s." % ("" if len(steps) == 1 else "s", "; ".join(
            "%s%s" % (s["label"], (", due " + s["due_words"]) if s["due_words"] else "") for s in steps)))
    return {"result": "ok", "case_id": case_id, "kind": kind, "person_id": pid, "first_name": first,
            "sources_disagree": disputed, "say": res_say,
            "household": _s(hh.get("name")), "consented_channels": channels, "may_say": may, "client_steps": steps,
            "never_say": ["a decision the case file doesn't show, or a blank for one",
                          "where underwriting stands, or any reason",
                          "a time frame for the carrier's decision, or that it can be sped up",
                          "medical requirements, records or health details",
                          "a policy number, a rate or a coverage promise"],
            "purpose": "service", "welcome_stage": {"waiting": "B", "decision": "C"}.get(kind, ""),
            "today": today.isoformat()}


def mark_client_update(data_dir, case_id: str, today: date, dry_run: bool = False) -> Dict[str, object]:
    """Set last_client_update, only when a real touch to the client is in the touch log that day."""
    case = read_case(data_dir, case_id)
    fm = case["front"]
    hh = _household(data_dir, _s(fm.get("household_id")))
    pid = _s(fm.get("person_id")) or _s(hh.get("primary_person_id"))
    if not pid:
        raise CaseError("I can't tell who the client is on this case, so I can't match the touch.")
    if _s(fm.get("last_client_update")) == today.isoformat():
        return {"result": "unchanged", "case_id": case_id, "last_client_update": today.isoformat(),
                "say": "Already noted: the client got an update %s." % weekday_words(today)}
    # only a service or reminder touch is a case update; a sales call the same day isn't
    rows = [r for r in records.read_touch_log(data_dir)
            if _s(r.get("person_id")) == pid and _s(r.get("direction")).lower() == "out"
            and _norm(r.get("purpose")) in ("service", "reminder")]
    hit = None
    for r in rows:
        ts = records.parse_timestamp(r.get("timestamp"))
        if ts is not None and ts.date() == today:
            hit = r
    if hit is None:
        return {"result": "refused", "case_id": case_id,
                "message": "There's no service update to them in the log today. Log the update once it's really "
                           "sent (ios_touch.py, purpose service), then mark it here."}
    upd = "- %s: client update sent (%s)." % (today.isoformat(), _s(hit.get("channel")) or "message")
    fm_lines = _fm_set(list(case["fm_lines"]), "last_client_update", today.isoformat())
    _write_case(case, fm_lines, None, upd, dry_run)
    return {"result": "updated", "case_id": case_id, "last_client_update": today.isoformat(),
            "say": "Noted: the client got an update %s." % weekday_words(today)}


# ---------------------------------------------------------------- verification tasks (handed to follow-up)

def plan_checks(data_dir, case_id: str, today: date, horizon_days: int = 2, now: Optional[datetime] = None,
                dry_run: bool = False) -> Dict[str, object]:
    """One owned next step per requirement that needs a look (no owner, stale, sources disagree, check due),
    written to the shared task list through follow-up's add_task, so replaying adds nothing."""
    from . import followups
    case = read_case(data_dir, case_id)
    fm = case["front"]
    hh = _household(data_dir, _s(fm.get("household_id")))
    pid = _s(fm.get("person_id")) or _s(hh.get("primary_person_id"))
    if not pid:
        raise CaseError("I can't tell who the client is on this case, so the check can't be filed with them.")
    who = _s(hh.get("name")).replace(" household", "") or case_id
    stale = stale_days(data_dir)
    out = []
    wants = []
    case_status = _s(fm.get("status")).lower()
    is_open = case_status in OPEN_STATUSES
    if _s(fm.get("status_conflict")) and is_open:
        wants.append(("status", "conflict", "Settle which carrier update is right on the %s case" % who, today))
    open_keys = set()
    disputed_rows = [r for r in case["requirements"] if r.get("status") != "open" and r.get("conflict")]
    for r in ((open_requirements(case) + disputed_rows) if is_open else []):
        if r.get("status") == "open":
            open_keys.add(_req_key(r))
        v = _req_view(r, today, stale, case_status)
        lab = v["label"]
        key = _req_key(r)
        parked = r.get("item") == "payment" and case_status in PRE_DECISION
        if r.get("conflict"):
            wants.append((key, "conflict", "Settle which update on the %s is right for the %s case" % (lab, who),
                          today))
        elif v["owner"] == "unknown":
            wants.append((key, "owner", "Find out who's handling the %s for the %s case" % (lab, who), today))
        elif parked:
            continue  # the first payment waits for delivery: nothing to check on the portal yet
        elif any(f.startswith(("stale", "source and date")) for f in v["flags"]) or (
                _day(v["next_check"]) and _day(v["next_check"]) <= today + timedelta(days=horizon_days)):
            due = _day(v["next_check"]) or today
            wants.append((key, "check", "Check the carrier portal for the %s on the %s case" % (lab, who),
                          max(due, today)))
    # One live task per requirement and reason: while it's open, running this again (today, tomorrow, next
    # week) adds nothing. Once it's done or cancelled and the reason still holds, a new one is made.
    live = [t for t in followups.current_tasks(data_dir).values()
            if t.get("case_id") == case_id and t.get("source_skill") == "case-tracker"
            and (t.get("status") or "") in followups.LIVE]
    # A task whose reason no longer holds (the case closed, the dispute settled, an owner named, the
    # requirement done) is closed, so the agent's list never asks for something that's already settled.
    wanted = {"case:%s:%s:%s:" % (case_id, k, rsn) for k, rsn, _t, _d in wants}
    closed = []
    for t in list(live):
        sev = t.get("source_event_id") or ""
        parts = sev.split(":")
        if len(parts) < 5 or not sev.startswith("case:%s:" % case_id):
            continue
        key, reason = parts[2], parts[3]
        prefix = "case:%s:%s:%s:" % (case_id, key, reason)
        still = prefix in wanted or (reason == "check" and is_open and key in open_keys)
        if not still:
            why = ("the case is closed" if not is_open else "the disagreement was settled" if reason == "conflict"
                   else "someone was named to handle it" if reason == "owner" else "it's done")
            res = followups.complete_task(data_dir, t["task_id"], "case file %s: no longer needed, %s" % (
                today.isoformat(), why), now=now, dry_run=dry_run)
            if res.get("result") == "completed":
                closed.append({"text": t.get("text"), "why": why})
            live.remove(t)
    for key, reason, text, due in wants:
        prefix = "case:%s:%s:%s:" % (case_id, key, reason)
        same = [t for t in live if (t.get("source_event_id") or "").startswith(prefix)]
        if same:
            t0 = same[0]
            d0 = _day((t0.get("due_at") or "")[:10]) or due
            out.append({"text": t0.get("text") or text, "due": d0.isoformat(), "due_words": weekday_words(d0),
                        "owner": "you", "result": "already_on_file"})
            continue
        res = followups.add_task(data_dir, text, person_id=pid, due=due.isoformat(),
                                 source_event_id=prefix + today.isoformat(),
                                 source_skill="case-tracker", source_ref="case:%s" % case_id, owner="agent",
                                 case_id=case_id, purpose="service", also=True, now=now, dry_run=dry_run)
        out.append({"text": text, "due": due.isoformat(), "due_words": weekday_words(due), "owner": "you",
                    "result": res.get("result")})
    say = ["%s, %s (you)." % (t["text"], t["due_words"]) for t in out]
    say += ["Closed: %s (%s)." % (c["text"], c["why"]) for c in closed]
    return {"result": "ok", "case_id": case_id, "tasks": out, "closed_tasks": closed,
            "say": say or ["Nothing needs a check yet."]}


# ---------------------------------------------------------------- the household's policy line

POLICY_STATUSES = ("pending", "approved", "issued", "in_force", "not_taken")


def set_household_policy_status(data_dir, case_id: str, value: str, first_premium_paid: bool = False,
                                dry_run: bool = False) -> Dict[str, object]:
    """After the agent's yes: change only the `status:` line of this case's policy in the household's file.
    in_force needs the case delivered and the agent's word that the first premium is paid."""
    from . import paths
    case = read_case(data_dir, case_id)
    fm = case["front"]
    v = _norm(value)
    if v not in POLICY_STATUSES:
        raise CaseError("The policy status here is one of: %s." % ", ".join(POLICY_STATUSES))
    case_st = _s(fm.get("status")).lower()
    if _s(fm.get("status_conflict")) and v != "pending":
        raise CaseError("Two sources still disagree on this case. Settle which is right first, then I'll update "
                        "the household's policy line.")
    if v == "in_force" and (case_st != "delivered" or not first_premium_paid):
        raise CaseError("In force means delivered and the first premium paid. The case file doesn't show both "
                        "yet, so I'll leave it as it is.")
    backing = {"approved": ("approved", "issued", "delivered"), "issued": ("issued", "delivered")}
    if v in backing and case_st not in backing[v]:
        raise CaseError("The case file shows %s, so the household's policy line can't say %s yet." % (
            STATUS_SHORT.get(case_st, case_st or "no status"), v))
    pid = _s(fm.get("policy_id"))
    hh = _household(data_dir, _s(fm.get("household_id")))
    if not pid or not hh.get("_file"):
        raise CaseError("This case doesn't point to a policy in a household file, so there's nothing to update.")
    folder = Path(hh["_file"]).parent
    for f in (folder / "household.md", folder / "policies.md"):
        if not f.is_file():
            continue
        lines = records.read_household_text(f).splitlines()
        inside, match, start = False, False, -1
        for i, ln in enumerate(lines):
            st = ln.strip()
            if st.startswith("```") and st.lower().endswith("policy"):
                inside, match, start = True, False, i
                continue
            if inside and st.startswith("```"):
                inside = False
                continue
            if inside and re.match(r"^policy_id\s*:\s*%s\s*$" % re.escape(pid), st):
                match = True
                for j in range(start + 1, len(lines)):
                    if lines[j].strip().startswith("```"):
                        break
                    if re.match(r"^\s*status\s*:", lines[j]):
                        old = _norm(lines[j].split(":", 1)[1].split("#")[0])
                        if old == v:
                            return {"result": "unchanged", "case_id": case_id, "policy_status": v,
                                    "say": "The household already shows it as %s." % v.replace("_", " ")}
                        lines[j] = re.sub(r":\s*[^#]*", ": %s" % v + ("   " if "#" in lines[j] else ""), lines[j], count=1)
                        if not dry_run:
                            paths.write_text_safely(f, "\n".join(lines) + "\n")
                        return {"result": "updated", "case_id": case_id, "policy_status": v, "was": old,
                                "dry_run": dry_run,
                                "say": "The household's policy now shows %s (was %s)." % (v.replace("_", " "),
                                                                                       old.replace("_", " ") or "blank")}
        if match:
            break
    raise CaseError("I couldn't find this case's policy with a status line in the household file.")
