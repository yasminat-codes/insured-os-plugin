"""The operation journal (contract C02): what happened to each local save, CRM copy and outside action.

File: <data folder>/logs/operations.jsonl. Add-only, one JSON object per line, newest line wins for each
operation. A line never holds a client's words, phone, email or private detail: only ids, the action,
the phase, a short plain reason and the receipt the tool gave back.

  {"ts", "operation_id", "source_event_id", "action", "target", "phase", "attempt", "reason", "receipt"}

Phases: planned, local_saved, crm_pending, crm_confirmed, failed, outcome_unknown, reconciled.
- Local save, CRM copy and an outside send or booking are separate results. A local save with a failed
  CRM copy is partial, never "done".
- crm_confirmed needs the receipt the CRM tool really returned (a row id, a contact id). No receipt, no
  confirmed.
- The same source event, action and target always make the same operation_id, so a retry updates the one
  operation instead of making a second record (upserts stay single).
- Retries are bounded: after MAX_ATTEMPTS failed tries the tool says to stop and ask the agent.
- outcome_unknown (a timeout after a send or booking may have happened) is never retried blindly: look at
  the tool's own history, or ask the agent, first.
- A stronger stop wins: a pending CRM copy for someone who has since asked to stop is never replayed as
  it was; the stop goes to the CRM instead.

Draft status changes (drafts.py) go in this same journal with action "draft_status", so there is one
history of outcomes, not two.
"""

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from . import records

JOURNAL = Path("logs") / "operations.jsonl"
PHASES = ("planned", "local_saved", "crm_pending", "crm_confirmed", "failed", "outcome_unknown", "reconciled")
UNRESOLVED = ("planned", "local_saved", "crm_pending", "failed", "outcome_unknown")
MAX_ATTEMPTS = 3
# Actions that copy who someone is, their stage or their consent to the CRM. A stop that came after the
# operation started means the old copy must not be replayed as it was.
CONTACT_ACTIONS = ("upsert_contact", "move_stage", "set_consent", "add_task", "log_touch", "add_note")
SEND_ACTIONS = ("send", "book", "schedule")
# CRM writes that make a new record each time (not an upsert): a try whose result is unclear may already have
# made the row, so the CRM is looked at before another try.
CREATE_ACTIONS = ("log_touch", "add_task", "add_note", "move_stage")
_REASON_MAX = 160
_LONG_DIGITS = re.compile(r"\d[\d\s().-]{6,}\d")
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[A-Za-z]{2,}")


class JournalError(ValueError):
    """Something the caller asked for that the journal won't record (plain words in the message)."""


def journal_path(data_dir) -> Path:
    return Path(data_dir) / JOURNAL


def operation_id(source_event_id: str, action: str, target: str) -> str:
    raw = "%s|%s|%s" % (str(source_event_id or "").strip(), str(action or "").strip().lower(),
                        str(target or "").strip())
    return "op-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def clean_reason(text) -> str:
    """A short reason with no phone numbers, emails or long numbers in it."""
    t = " ".join(str(text or "").split())
    t = _EMAIL.sub("[email]", t)
    t = _LONG_DIGITS.sub("[number]", t)
    return t[:_REASON_MAX]


def _now_iso(now: Optional[datetime] = None) -> str:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_journal(data_dir) -> List[Dict[str, object]]:
    p = journal_path(data_dir)
    out: List[Dict[str, object]] = []
    if not p.is_file():
        return out
    try:
        text = p.read_text(encoding="utf-8-sig")
    except OSError:
        raise records.UnreadableFileError(p, "I couldn't read logs/operations.jsonl.",
                                          "Close it in any program that has it open and try again.")
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue  # a half-written line is skipped, never trusted
        if isinstance(obj, dict) and obj.get("operation_id"):
            out.append(obj)
    return out


def _append(data_dir, obj: Dict[str, object]) -> None:
    from . import migrate
    migrate.ensure_current(data_dir)
    _append_event(data_dir, obj)


def _append_event(data_dir, obj: Dict[str, object]) -> None:
    """Write an event without starting a migration. The migration receipt also uses this writer."""
    from . import paths
    p = journal_path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(obj, sort_keys=True, ensure_ascii=False) + "\n"
    with paths.file_lock(p):
        needs_nl = False
        if p.is_file() and p.stat().st_size > 0:
            with open(p, "rb") as fh:
                fh.seek(-1, 2)
                needs_nl = fh.read(1) not in (b"\n", b"\r")
        with open(p, "a", encoding="utf-8", newline="") as fh:
            fh.write(("\n" if needs_nl else "") + line)


def history(data_dir, op_id: str) -> List[Dict[str, object]]:
    return [o for o in read_journal(data_dir) if o.get("operation_id") == op_id]


def latest_by_operation(data_dir) -> Dict[str, Dict[str, object]]:
    out: Dict[str, Dict[str, object]] = {}
    for o in read_journal(data_dir):
        out[str(o["operation_id"])] = o
    return out


def _attempts(hist: List[Dict[str, object]]) -> int:
    """How many tries at the CRM copy or outside action: each crm_pending line is one, and a failed or
    unclear result that wasn't preceded by its own crm_pending line is one too."""
    n, prev = 0, ""
    for o in hist:
        ph = o.get("phase")
        if ph == "crm_pending" or (ph in ("failed", "outcome_unknown") and prev != "crm_pending"):
            n += 1
        prev = ph
    return n


def record(data_dir, action: str, target: str, source_event_id: str, phase: str, receipt: str = "",
           reason: str = "", agent_ok: bool = False, now: Optional[datetime] = None,
           dry_run: bool = False) -> Dict[str, object]:
    """Add one line for an operation and return {"line", "operation_id", "attempt", "retry_allowed", ...}.

    Raises JournalError for a phase that can't be recorded this way: confirmed with no receipt, another
    try past the limit without the agent's okay, or any change to an operation already confirmed or
    reconciled (that would rewrite what really happened).
    """
    phase = str(phase or "").strip().lower()
    if phase not in PHASES:
        raise JournalError("The phase has to be one of: %s." % ", ".join(PHASES))
    action = str(action or "").strip().lower()
    target = str(target or "").strip()
    source_event_id = str(source_event_id or "").strip()
    if not action or not target or not source_event_id:
        raise JournalError("Every operation needs an action, a target (the person or record id) and the "
                           "source event it came from.")
    if phase == "crm_confirmed" and not str(receipt or "").strip():
        raise JournalError("A CRM copy is confirmed only with the receipt the CRM tool returned (a row or "
                           "contact id). Without one, record it as crm_pending or failed.")
    if phase in ("failed", "outcome_unknown", "reconciled") and not str(reason or "").strip():
        raise JournalError("Say why in a few plain words with --reason (no names, numbers or emails).")
    from .followups import check_identifier, check_private, FollowUpError
    try:
        check_private(reason, "reason")
        check_private(receipt, "receipt")
        check_identifier(target, "target")
        check_identifier(source_event_id, "source event")
    except FollowUpError as exc:
        raise JournalError(str(exc))
    op_id = operation_id(source_event_id, action, target)
    hist = history(data_dir, op_id)
    last = hist[-1] if hist else None
    if last and last.get("phase") in ("crm_confirmed", "reconciled") and phase != "reconciled":
        return {"operation_id": op_id, "written": False, "already": last.get("phase"),
                "message": "This one is already %s, so nothing was added. A retry would make a second copy."
                           % ("confirmed in the CRM" if last.get("phase") == "crm_confirmed" else "settled")}
    attempt = _attempts(hist)
    new_try = phase == "crm_pending" or (phase in ("failed", "outcome_unknown")
                                         and not (last and last.get("phase") == "crm_pending"))
    if new_try:  # the result of a try already started (crm_pending, then failed) can always be recorded
        if attempt >= MAX_ATTEMPTS and not agent_ok:
            raise JournalError("This CRM copy has been tried %d times. Stop retrying and ask the agent what "
                               "to do (fix the CRM connection, copy it by hand, or leave it local for now)."
                               % attempt)
        unclear = last is not None and (last.get("phase") == "outcome_unknown" or
                                        (last.get("phase") == "crm_pending" and action in CREATE_ACTIONS))
        if unclear and (action in SEND_ACTIONS or action in CREATE_ACTIONS) and not agent_ok:
            raise JournalError("The last try may have gone through. Look in the %s first (or ask the agent); "
                               "never resend, rebook or add the record again blindly." %
                               ("CRM for this record" if action in CREATE_ACTIONS else "tool's own history"))
        if not hist and action in SEND_ACTIONS and _stop_after(data_dir, target, ""):
            raise JournalError("They asked to stop, so nothing goes to them; this send isn't tried.")
        if hist and (action in CONTACT_ACTIONS or action in SEND_ACTIONS):
            stop = _stop_after(data_dir, target, str(hist[0].get("ts") or ""))
            if stop:
                raise JournalError("They asked to stop after this was planned, so it isn't tried again. %s"
                                   % ("Copy their stop to the CRM instead, then mark this one reconciled."
                                      if action in CONTACT_ACTIONS else
                                      "Nothing goes to them; mark this one reconciled."))
    line = {"ts": _now_iso(now), "operation_id": op_id, "source_event_id": source_event_id,
            "action": action, "target": target, "phase": phase, "attempt": 0,
            "reason": clean_reason(reason), "receipt": clean_reason(receipt)}
    after = hist + [line]
    line["attempt"] = _attempts(after)
    if not dry_run:
        _append(data_dir, line)
    return {"operation_id": op_id, "written": not dry_run, "line": line,
            "attempts": _attempts(after),
            "retry_allowed": phase not in ("crm_confirmed", "reconciled") and _attempts(after) < MAX_ATTEMPTS,
            "partial": phase in ("local_saved", "crm_pending", "failed", "outcome_unknown")}


def _stop_after(data_dir, target: str, since: str) -> Optional[Dict[str, object]]:
    """A stop on file for this person dated after `since`, or None."""
    try:
        st = None
        for ch in ("sms", "call", "email", "whatsapp"):
            s = records.opt_out_status(data_dir, ch, person_id=target)
            by = s.get("by") or {}
            if (s.get("marketing") or s.get("all_messages")) and by:
                if st is None or str(by.get("time") or "") > str(st.get("time") or ""):
                    st = by
        if st and str(st.get("time") or "") >= str(since or ""):
            return st
        return None
    except records.UnreadableFileError:
        raise


def pending(data_dir) -> List[Dict[str, object]]:
    """Every operation still open (not confirmed or settled), oldest first, with what to do next."""
    out = []
    by_op: Dict[str, List[Dict[str, object]]] = {}
    for o in read_journal(data_dir):
        by_op.setdefault(str(o["operation_id"]), []).append(o)
    for op_id, hist in by_op.items():
        last = hist[-1]
        if last.get("action") == "draft_status":
            continue
        if last.get("phase") not in UNRESOLVED:
            continue
        first_ts = str(hist[0].get("ts") or "")
        item = {"operation_id": op_id, "action": last.get("action"), "target": last.get("target"),
                "source_event_id": last.get("source_event_id"), "phase": last.get("phase"),
                "since": first_ts, "attempts": _attempts(hist),
                "retry_allowed": _attempts(hist) < MAX_ATTEMPTS, "reason": last.get("reason") or ""}
        stop = _stop_after(data_dir, str(last.get("target") or ""), first_ts)
        if stop:
            item["stop_wins"] = True
            if last.get("action") in SEND_ACTIONS:
                item["next"] = ("They asked to stop after this was planned. Nothing goes to them: don't try it "
                                "again, mark it reconciled.")
            else:
                item["next"] = ("They asked to stop after this copy was planned. Don't replay it as it was: "
                                "copy the stop to the CRM instead, then mark this one reconciled.")
        elif last.get("phase") == "outcome_unknown" or (last.get("phase") == "crm_pending"
                                                       and last.get("action") in CREATE_ACTIONS + SEND_ACTIONS):
            item["next"] = ("It may have gone through. Look in the %s (or ask the agent) before anything is "
                            "tried again." % ("CRM for this record" if last.get("action") in CREATE_ACTIONS
                                              else "tool's own history"))
        elif not item["retry_allowed"]:
            item["next"] = "Tried %d times. Ask the agent how to finish it." % item["attempts"]
        else:
            item["next"] = ("Try it again as the same operation (one journal entry). For a copy that makes a new "
                            "record (a touch, a task, a note), look in the CRM first so it isn't added twice.")
        out.append(item)
    out.sort(key=lambda x: str(x["since"]))
    return out


def draft_event(data_dir, draft_id: str, status: str, reason: str = "", receipt: str = "",
                now: Optional[datetime] = None) -> Dict[str, object]:
    """One journal line for a draft's status change (the history behind drafts/pending/)."""
    line = {"ts": _now_iso(now), "operation_id": "draft-" + str(draft_id), "source_event_id": str(draft_id),
            "action": "draft_status", "target": str(draft_id), "phase": str(status),
            "attempt": 0, "reason": clean_reason(reason), "receipt": clean_reason(receipt)}
    _append(data_dir, line)
    return line
