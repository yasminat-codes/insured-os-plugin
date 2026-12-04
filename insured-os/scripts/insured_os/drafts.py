"""Pending drafts with clear outcomes (contract C03, OP05): drafts/pending/ read and kept honest.

The file format is setup's one pending draft format ("The pending draft file" in
skills/setup/references/data-folder.md). This module writes it and adds a few keys the format leaves room
for, all optional, so a draft another skill saved still reads fine:

  draft_id      a stable id for the draft (the journal uses it)
  text_sha256   the hash of the exact checked words, so an edit after the check is caught
  task_id       the follow-up task it was written for, when there is one
  owner         who acts next (the agent)
  reason        why it's in the state it's in (revision asked for, turned down, failed)
  outcome_ref   the proof of what happened (the touch-log line of the send)

Statuses: waiting_approval, revision_required, approved, rejected, sent, failed, outcome_unknown, and the
older cancelled (a stop covers it, or it was dropped).
- Edited words need their own check and approval: a draft whose words no longer match the checked hash
  needs the check again, and "approved" is written only when the approval for those exact words is on
  file (logs/approvals.jsonl, written by ios_check.py --approve).
- "approved" alone never means ready to send. Ready means an approval that hasn't expired or been used;
  an expired one is shown as needing the check again.
- Rejected, sent and cancelled drafts leave the approval queue; their files stay.
- "sent" needs a real touch in the touch log for that person and channel after the draft was made. A failed
  or unclear send is recorded as failed or outcome_unknown, never as sent, and an unclear one blocks
  sending again until the agent has checked the tool's own history.
- Someone whose stop covers a draft is never shown as waiting or ready, even when the old file is still
  there.

Every status change is also a line in logs/operations.jsonl (operations.draft_event). Standard library only.
"""

import hashlib
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

from . import identity, operations, records
from .compliance import approvals

PENDING = Path("drafts") / "pending"
STATUSES = ("waiting_approval", "revision_required", "approved", "rejected", "sent", "failed",
            "outcome_unknown", "cancelled")
OPEN_STATUSES = ("waiting_approval", "revision_required", "approved", "failed", "outcome_unknown")
CLOSED_STATUSES = ("rejected", "sent", "cancelled")
SAVABLE_RESULTS = ("pass", "fixed", "warn")
AGED_DAYS = 3
CHANNELS = ("sms", "email", "whatsapp", "call", "voicemail", "linkedin", "post", "page", "ad", "form")
# Channels that reach one person: a draft on one of these always names who it's for, so the check's person and
# their stops are always matched.
PERSON_CHANNELS = ("sms", "email", "whatsapp", "call", "voicemail", "linkedin")
_KEY_ORDER = ["to", "person_id", "channel", "subject", "purpose", "created", "check_result", "check_ref",
              "warnings", "status", "draft_id", "text_sha256", "task_id", "owner", "reason", "outcome_ref"]
_SLUG = re.compile(r"[^a-z0-9]+")


class DraftError(ValueError):
    """Something the tool won't do with a draft, in plain words."""


def pending_dir(data_dir) -> Path:
    return Path(data_dir) / PENDING


def slug(text: str) -> str:
    return _SLUG.sub("-", str(text or "").lower()).strip("-") or "draft"


def text_sha(text: str) -> str:
    return approvals.text_hash(text)


HUMANIZE_RECEIPTS = Path("skill-state") / "humanizer" / "receipts.jsonl"
_RECEIPTS_KEPT = 200


def record_humanized(data_dir, text: str, now: Optional[datetime] = None) -> None:
    """A receipt that the humanizer tool read exactly these words (a hash only, never the words)."""
    import json
    from . import paths
    f = Path(data_dir) / HUMANIZE_RECEIPTS
    f.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"ts": _now(now).strftime("%Y-%m-%dT%H:%M:%SZ"), "sha": text_sha(text)})
    with paths.file_lock(f):
        old = f.read_text(encoding="utf-8").splitlines() if f.is_file() else []
        paths.write_text_safely(f, "\n".join((old + [line])[-_RECEIPTS_KEPT:]) + "\n")


def humanized(data_dir, text: str, now: Optional[datetime] = None) -> bool:
    """Did the humanizer tool read these exact words (one of its last receipts)?"""
    import json
    f = Path(data_dir) / HUMANIZE_RECEIPTS
    if not f.is_file():
        return False
    want = text_sha(text)
    for line in f.read_text(encoding="utf-8").splitlines():
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if o.get("sha") == want:
            return True
    return False


def _quote(value: str) -> str:
    v = str(value)
    if v == "" or re.search(r"[:#\"'\[\]{}]|^\s|\s$", v):
        return '"%s"' % v.replace("\\", "\\\\").replace('"', '\\"')
    return v


def read_draft(path) -> Dict[str, object]:
    p = Path(path)
    text = records.read_text(p)
    fm_lines, body = records.split_frontmatter(text)
    fm = records.parse_key_values(fm_lines)
    return {"path": p, "fm": fm, "fm_lines": fm_lines, "body": body.strip("\n")}


def _render(fm: Dict[str, object], body: str) -> str:
    lines = ["---"]
    keys = [k for k in _KEY_ORDER if k in fm] + [k for k in fm if k not in _KEY_ORDER]
    for k in keys:
        v = fm[k]
        if v is None:
            continue
        if isinstance(v, list):
            lines.append("%s: [%s]" % (k, ", ".join(str(x) for x in v)))
        else:
            lines.append("%s: %s" % (k, _quote(v)))
    lines.append("---")
    lines.append("")
    lines.append(body.strip("\n"))
    return "\n".join(lines) + "\n"


def _set_fields(path: Path, **fields) -> None:
    """Change frontmatter keys in place, keeping every other line exactly as it was."""
    from . import paths
    with paths.file_lock(path):
        d = read_draft(path)
        fm_lines = list(d["fm_lines"])
        for key, value in fields.items():
            line = "%s: %s" % (key, _quote(value))
            for i, raw in enumerate(fm_lines):
                if re.match(r"^\s*%s\s*:" % re.escape(key), raw):
                    fm_lines[i] = line
                    break
            else:
                fm_lines.append(line)
        text = "---\n" + "\n".join(fm_lines) + "\n---\n\n" + d["body"].strip("\n") + "\n"
        paths.write_text_safely(path, text)


def _now(now: Optional[datetime]) -> datetime:
    m = now or datetime.now(timezone.utc)
    return m if m.tzinfo else m.replace(tzinfo=timezone.utc)


def _local(data_dir, moment: datetime) -> datetime:
    zone = records._zone(records.agent_zone_name(data_dir))
    try:
        return moment.astimezone(zone) if zone is not None else moment.astimezone()
    except (OSError, ValueError):
        return moment


def _stop_covers(data_dir, person_id: str, channel: str, purpose: str) -> Dict[str, object]:
    from . import followups
    if not person_id or channel not in PERSON_CHANNELS:
        return {"stopped": False, "why": ""}
    sales = str(purpose or "").strip().lower() not in ("service", "reminder", "birthday", "review_due",
                                                         "payment_date", "status_update", "welcome", "congrats")
    return followups.stop_state(data_dir, person_id, channel, "sales" if sales else "service")


# ---------------------------------------------------------------- save


CHECK_MAX_AGE = timedelta(hours=24)
REVISABLE = ("waiting_approval", "revision_required", "approved")
NEW_FILE_AFTER = ("sent", "rejected", "cancelled", "failed")


# Which hashed words in a check line a saved draft may be, for each result: a pass covers the words checked; a
# fixed result covers only its rewrite; a warn covers the words checked or its suggested (fixed) words.
SAVABLE_WORDS = {"pass": ("text",), "fixed": ("fixed",), "warn": ("text", "suggested")}


def _words_of(data_dir, row: Dict[str, str], ts: str, item_ref: str) -> Dict[str, str]:
    """The labeled hashes the check line carries: in the line itself, else (an older log file whose header
    has no text_sha256 column) in the side file the engine keeps for it."""
    raw = (row.get("text_sha256") or "").strip()
    if not raw:
        side = Path(data_dir) / "logs" / "compliance-log.words.csv"
        if side.is_file():
            for r in records.read_csv(side):
                if (r.get("timestamp") or "").strip() == ts and (r.get("item_ref") or "").strip() == item_ref:
                    raw = (r.get("text_sha256") or "").strip()
    out: Dict[str, str] = {}
    for part in raw.split(";"):
        label, _sep, h = part.strip().partition(":")
        if label and h:
            out[label] = h
    return out


# A LinkedIn post (the agent's own post, to no one person) is checked with no recipient, so the compliance log
# calls it "linkedin-<8 hex>". It saves without --person-id like a post, page or ad (added 2026-11-22). A LinkedIn
# message to a person always names them.
_LINKEDIN_POST_REF = re.compile(r"^linkedin-[0-9a-f]{8}$")


def _linkedin_post_check(channel, person_id, item_ref: str, row: Dict[str, str]) -> bool:
    if str(person_id or "").strip() or approvals.normalize_channel(channel) != "linkedin":
        return False
    if not _LINKEDIN_POST_REF.match(str(item_ref or "")):
        return False
    reasons = {r.strip() for r in str(row.get("reason") or "").split(";") if r.strip()}
    return "UNKNOWN_RECIPIENT" not in reasons  # a message checked with only a name is never a post


def verify_check(data_dir, check_ref: str, check_result: str, channel: str, person_id: str,
                 dry_run: bool = False, real_now: Optional[datetime] = None, text: Optional[str] = None) -> Dict[str, str]:
    """The check a draft points at, read from logs/compliance-log.csv, so a draft can only say what the check
    really said. The line has to be there (its timestamp and item_ref, the check's own check_ref), say the
    same result (never blocked), be for the same channel and person, be from the last day, and (with text)
    have checked exactly these words: the line's text_sha256 (or, for an older log file, the side file
    logs/compliance-log.words.csv) has to hold the words' hash for what that result covers. A line with no hash
    is refused with "run the check again". A "dry run" reference only backs a --dry-run save."""
    ref = " ".join(str(check_ref or "").split())
    if ref.lower() == "dry run":
        if dry_run:
            return {"timestamp": "", "item_ref": "dry run"}
        raise DraftError("A what-if check (--dry-run) can't back a saved draft. Run the check for real, then "
                         "save the draft with the check_ref it gives.")
    ts, _sp, item_ref = ref.partition(" ")
    if not ts or not item_ref:
        raise DraftError("--check-ref has to be the check's own check_ref (its time and item, like "
                         "\"2026-11-16T14:20:05Z PA-002\").")
    log = Path(data_dir) / "logs" / "compliance-log.csv"
    rows = records.read_csv(log) if log.is_file() else []
    match = [r for r in rows if (r.get("timestamp") or "").strip() == ts and (r.get("item_ref") or "").strip() == item_ref]
    if not match:
        raise DraftError("That check isn't in your compliance log, so the draft wasn't saved. Run the check on "
                         "these words and use the check_ref it gives.")
    row = match[-1]
    logged = (row.get("result") or "").strip().lower()
    if logged == "blocked":
        raise DraftError("That check came back blocked, so the words can't be saved. Write a safe version and "
                         "check it again.")
    if logged != str(check_result or "").strip().lower():
        raise DraftError("The check said %s, not %s. Save the draft with the check's own result." %
                         (logged or "nothing", check_result))
    want = approvals.normalize_channel("sms" if channel == "text" else channel)
    got = approvals.normalize_channel((row.get("item_type") or "").strip().lower())
    if want != got:
        raise DraftError("That check was for %s, not %s. Check the words for the channel they'll go on." %
                         (got or "something else", want))
    linkedin_post = _linkedin_post_check(channel, person_id, item_ref, row)
    if person_id or (approvals.normalize_channel(channel) in PERSON_CHANNELS and not linkedin_post):
        if not person_id:
            raise DraftError("Say who it's for (--person-id), so the check and their stops are matched to them.")
        p = identity.resolve(data_dir, person_id=person_id)
        ok = item_ref == person_id or p.matches_cell(item_ref)
        if not ok and item_ref.startswith("phone-"):
            ok = any(str(ph).endswith(item_ref[len("phone-"):]) for ph in p.phones)
        if not ok:
            raise DraftError("That check was for someone else (%s). Check the words for this person." % item_ref)
    stamp = records.to_instant(ts, None)
    moment = real_now or datetime.now(timezone.utc)
    if stamp is None or moment - stamp > CHECK_MAX_AGE:
        raise DraftError("That check is more than a day old. Check the words again before saving them.")
    if text is not None:
        words = _words_of(data_dir, row, ts, item_ref)
        if not words:
            raise DraftError("That check doesn't record which words it checked (it was made by an older version). "
                             "Run the check again on these words, then save them with its new check_ref.")
        mine = text_sha(text)
        allowed = [words.get(label) for label in SAVABLE_WORDS.get(logged, ())]
        if mine not in [a for a in allowed if a]:
            raise DraftError("These aren't the words that check covered%s. Save exactly the words that were "
                             "checked, or check these words and use that check_ref." %
                             (" (a fixed result covers only its rewritten words)" if logged == "fixed" else ""))
    return {"timestamp": ts, "item_ref": item_ref}


CHANNEL_WORDS = {"sms": "text", "text": "text", "email": "email", "whatsapp": "WhatsApp message", "call": "call script",
                 "voicemail": "voicemail script", "letter": "letter", "mail": "letter", "social": "post"}
RESULT_WORDS = {"pass": "passed the compliance check",
                "fixed": "passed the compliance check after a fix",
                "warn": "passed the compliance check with a warning to read before it goes out"}


def check_line(to: str, channel: str, result: str) -> str:
    """The saved draft's compliance check result in plain words, for the reply beside the draft's words:
    "Raj Patel's text passed the compliance check." """
    who = " ".join(str(to or "").split()) or "This draft"
    what = CHANNEL_WORDS.get(str(channel or "").strip().lower(), "draft")
    owner = (who + "'" if who.endswith("s") else who + "'s") if who != "This draft" else "This"
    return "%s %s %s." % (owner, what, RESULT_WORDS.get(str(result or "").strip().lower(), "has a check result on file"))


def save(data_dir, text: str, to: str, person_id: str, channel: str, purpose: str, check_result: str,
         check_ref: str, subject: str = "", warnings=None, task_id: str = "", now: Optional[datetime] = None,
         dry_run: bool = False, real_now: Optional[datetime] = None) -> Dict[str, object]:
    """Save a checked draft in the one pending format. Never saves wording that came back blocked, and only
    with a real check in the compliance log behind it (verify_check).

    The same person, channel and purpose on the same day is the same draft while it's still open (waiting,
    revision asked for, or approved): saving again replaces its words and sets it back to waiting_approval.
    A draft already sent, turned down, cancelled or failed keeps its file and history, and the new words get
    a new file. A draft whose send is unclear (outcome_unknown) has to be settled first.
    """
    from . import migrate
    result = str(check_result or "").strip().lower()
    if result not in SAVABLE_RESULTS:
        raise DraftError("Only wording that came back pass, fixed or warn is saved. Blocked wording is never "
                         "saved; write a safe version and check it again.")
    if not str(check_ref or "").strip():
        raise DraftError("Copy the check's own check_ref into --check-ref, so the draft points at its check.")
    channel = str(channel or "").strip().lower()
    if channel == "text":
        channel = "sms"
    if channel not in CHANNELS:
        raise DraftError("The channel has to be one of: %s." % ", ".join(CHANNELS))
    if channel == "email" and not str(subject or "").strip():
        raise DraftError("An email draft keeps its subject line exactly as it was checked (--subject).")
    if channel in PERSON_CHANNELS and not str(person_id or "").strip() and \
            not (channel == "linkedin" and _LINKEDIN_POST_REF.match(str(check_ref or "").partition(" ")[2])):
        raise DraftError("Say who it's for (--person-id), so the check and their stops are matched to them.")
    body = str(text or "").strip("\n")
    if not body.strip():
        raise DraftError("There are no words to save.")
    if channel in PERSON_CHANNELS:
        from .followups import body_health_hit
        hit = body_health_hit(body)
        if hit:
            raise DraftError("This has a health detail or an underwriting view in it (\"%s\"). Neither can go in a "
                             "message, even to the client: say there's an update and ask for a quick call, then "
                             "check it again." % hit)
    if "[removed for privacy]" in body:
        raise DraftError("Words with a \"[removed for privacy]\" gap are never saved. Write it fresh and check "
                         "it again.")
    verify_check(data_dir, check_ref, result, channel, person_id, dry_run=dry_run, real_now=real_now, text=body)
    stop = _stop_covers(data_dir, person_id, channel, purpose)
    if stop["stopped"]:
        raise DraftError("Not saved: %s" % stop["why"])
    if not dry_run:
        migrate.ensure_current(data_dir)
    moment = _now(now)
    local = _local(data_dir, moment)
    day = local.strftime("%Y-%m-%d")
    who = slug(to)
    folder = pending_dir(data_dir)
    base_id = "D-" + hashlib.sha1(("%s|%s|%s|%s" % (person_id or who, channel, purpose, day))
                                  .encode("utf-8")).hexdigest()[:10]
    path, draft_id, revised = None, base_id, False
    old_body = ""
    n = 1
    while True:
        cand = folder / ("%s-%s-%s%s.md" % (day, who, channel, "" if n == 1 else "-%d" % n))
        cand_id = base_id if n == 1 else "%s-%d" % (base_id, n)
        if not cand.is_file():
            path, draft_id = cand, cand_id
            break
        old = read_draft(cand)
        same_person = bool(person_id) and str(old["fm"].get("person_id") or "") == person_id \
            and str(old["fm"].get("channel") or "") == channel
        if str(old["fm"].get("draft_id") or "") == cand_id or same_person:
            cand_id = str(old["fm"].get("draft_id") or cand_id)
            st = str(old["fm"].get("status") or "waiting_approval").strip()
            if st == "outcome_unknown":
                raise DraftError("The last send of this draft may have gone out (its result is unclear). Settle "
                                 "it first: check the send tool's history, then record sent or not_sent.")
            if st in REVISABLE:
                if st == "approved" and text_sha(old["body"]) == text_sha(body):
                    rel = str(cand.relative_to(Path(data_dir))).replace("\\", "/")
                    return {"result": "unchanged", "file": rel, "draft_id": cand_id, "status": st,
                            "check_line": check_line(to, channel, result), "dry_run": dry_run}
                path, draft_id, revised = cand, cand_id, True
                old_body = old["body"]
                break
        n += 1
    if revised and text_sha(old_body) != text_sha(body) and not humanized(data_dir, body, moment):
        # Changed words are new wording: they go through the humanizer for real before the check (follow-up
        # Step 6), and the humanizer tool leaves a receipt of exactly which words it read.
        raise DraftError("These new words haven't been through the humanizer yet. Run them through it "
                         "(ios_humanize.py check --data-dir <folder>), then the check, then save again.")
    fm: Dict[str, object] = {"to": to, "person_id": person_id or "", "channel": channel}
    if channel == "email":
        fm["subject"] = subject
    fm.update({"purpose": purpose or "follow_up", "created": local.strftime("%Y-%m-%dT%H:%M:%S"),
               "check_result": result, "check_ref": " ".join(str(check_ref).split())})
    if result == "warn" and warnings:
        fm["warnings"] = list(warnings)
    fm.update({"status": "waiting_approval", "draft_id": draft_id, "text_sha256": text_sha(body),
               "owner": "agent"})
    if task_id:
        fm["task_id"] = task_id
    if not dry_run:
        from . import paths
        paths.write_text_safely(path, _render(fm, body))
        operations.draft_event(data_dir, draft_id, "waiting_approval",
                               reason="new words after a change" if revised else "saved", now=moment)
    rel = str(path.relative_to(Path(data_dir))).replace("\\", "/")
    return {"result": "revised" if revised else "saved", "file": rel, "draft_id": draft_id,
            "status": "waiting_approval", "check_line": check_line(to, channel, result), "dry_run": dry_run}


# ---------------------------------------------------------------- read and judge


def _pass_for(data_dir, fm: Dict[str, object], body: str, now: datetime) -> Optional[dict]:
    channel = str(fm.get("channel") or "")
    item = {"item_type": channel, "recipient": {"person_id": str(fm.get("person_id") or "")}}
    if not item["recipient"]["person_id"]:
        item = {"item_type": channel}
    try:
        key, _why = approvals.key_for_item(item, data_dir)
    except Exception:  # noqa: BLE001  no key means no approval can match
        return None
    if not key:
        return None
    subject = fm.get("subject") if channel == "email" else None
    return approvals.find_pass(data_dir, channel, key, body, now=now, subject=subject)


def _parse_local(value, data_dir) -> Optional[datetime]:
    zone = records._zone(records.agent_zone_name(data_dir))
    return records.to_instant(str(value or "").strip(), zone) if value else None


def _context_changes(data_dir, person_id: str, created: Optional[datetime]) -> List[str]:
    if not person_id or created is None:
        return []
    out = []
    try:
        p = identity.resolve(data_dir, person_id=person_id)
        touches = records.touches_for(data_dir, person=p, since=created, direction=None)
    except records.UnreadableFileError:
        raise
    if any((r.get("direction") or "").strip().lower() == "in" for _ts, r in touches):
        out.append("they replied after this was written")
    if any((r.get("direction") or "out").strip().lower() != "in" for _ts, r in touches):
        out.append("another message or call went to them after this was written")
    changed = False
    for rel in ("logs/consent-log.csv", "logs/opt-outs.csv"):
        f = Path(data_dir) / rel
        if changed or not f.is_file():
            continue
        for row in records.read_csv(f):
            if not p.matches_cell(row.get("person_id")):
                continue
            ts = records.to_instant((row.get("timestamp") or "").strip(), None)
            if ts is not None and ts > created:
                changed = True
                break
    if changed:
        out.append("their consent or stop changed after the check")
    return out


def judge(data_dir, path, now: Optional[datetime] = None, today: Optional[date] = None,
          aged_days: int = AGED_DAYS) -> Dict[str, object]:
    """One draft, with where it really stands."""
    moment = _now(now)
    d = read_draft(path)
    fm, body = d["fm"], d["body"]
    status = str(fm.get("status") or "waiting_approval").strip()
    pid = str(fm.get("person_id") or "").strip()
    channel = str(fm.get("channel") or "").strip()
    purpose = str(fm.get("purpose") or "").strip()
    created = _parse_local(fm.get("created"), data_dir)
    t = today or _local(data_dir, moment).date()
    age = (t - _local(data_dir, created).date()).days if created else None
    rel = str(Path(path).relative_to(Path(data_dir))).replace("\\", "/")
    out: Dict[str, object] = {"file": rel, "to": fm.get("to") or "", "person_id": pid, "channel": channel,
                              "purpose": purpose, "status": status, "created": fm.get("created") or "",
                              "age_days": age, "aged": bool(age is not None and age >= aged_days),
                              "draft_id": fm.get("draft_id") or "", "reason": fm.get("reason") or "",
                              "ready_to_send": False, "queue": "", "why": ""}
    want = str(fm.get("text_sha256") or "").strip()
    edited = bool(want) and want != text_sha(body)
    out["edit_check"] = "unknown" if not want else ("changed" if edited else "same")
    stop = _stop_covers(data_dir, pid, channel, purpose)
    if status in CLOSED_STATUSES:
        out["queue"] = "closed"
        out["why"] = {"rejected": "turned down", "sent": "sent", "cancelled": "cancelled"}[status]
        return out
    if stop["stopped"]:
        out["queue"] = "stopped"
        out["why"] = stop["why"]
        return out
    out["context_changed"] = _context_changes(data_dir, pid, created)
    if status == "outcome_unknown":
        out["queue"] = "unresolved"
        out["why"] = ("It may or may not have gone out. Check the send tool's own history before anything is "
                      "sent again.")
        return out
    if status == "failed":
        out["queue"] = "unresolved"
        out["why"] = "The send failed: %s" % (fm.get("reason") or "no reason was given")
        return out
    if edited:
        out["queue"] = "needs_check"
        out["why"] = "The words changed after the check, so they need the check (and your okay) again."
        return out
    if status == "revision_required":
        out["queue"] = "needs_check"
        out["why"] = "You asked for changes: %s" % (fm.get("reason") or "new words needed")
        return out
    if status == "approved":
        rec = _pass_for(data_dir, fm, body, moment)
        if rec and out["context_changed"]:
            out["queue"] = "needs_check"
            out["why"] = ("Approved, but %s, so read it again before it goes (and check it again if anything "
                          "should change)." % "; ".join(out["context_changed"]))
        elif rec:
            out["queue"] = "ready"
            out["ready_to_send"] = True
            out["approval_expires"] = rec.get("expires_at")
            out["why"] = "Approved; it's checked again at the moment it goes."
        else:
            out["queue"] = "needs_check"
            out["why"] = ("The approval has expired (or was used), so it isn't ready to send. Check it again "
                          "and approve it again first.")
        return out
    stale = [c for c in out.get("context_changed") or [] if not c.startswith("another message")]
    if stale:
        out["queue"] = "needs_check"
        text = "; ".join(stale)
        out["why"] = ("%s%s, so read it again (and check it again if anything should change) before you okay it."
                      % (text[:1].upper(), text[1:]))
        return out
    out["queue"] = "waiting"
    out["why"] = "Waiting for your okay."
    return out


def list_drafts(data_dir, now: Optional[datetime] = None, today: Optional[date] = None,
                include_closed: bool = False, aged_days: int = AGED_DAYS) -> List[Dict[str, object]]:
    folder = pending_dir(data_dir)
    if not folder.is_dir():
        return []
    out = []
    for f in sorted(folder.rglob("*.md")):
        if f.name.lower() == "readme.md" or f.name.startswith("."):
            continue
        j = judge(data_dir, f, now=now, today=today, aged_days=aged_days)
        if j["queue"] == "closed" and not include_closed:
            continue
        out.append(j)
    return out


def summary(data_dir, now: Optional[datetime] = None, today: Optional[date] = None) -> Dict[str, object]:
    drafts = list_drafts(data_dir, now=now, today=today)
    counts: Dict[str, int] = {}
    for d in drafts:
        counts[d["queue"]] = counts.get(d["queue"], 0) + 1
    return {"waiting": counts.get("waiting", 0), "ready": counts.get("ready", 0),
            "needs_check": counts.get("needs_check", 0), "unresolved": counts.get("unresolved", 0),
            "stopped": counts.get("stopped", 0), "aged": sum(1 for d in drafts if d.get("aged")
                                                                and d["queue"] in ("waiting", "needs_check"))}


# ---------------------------------------------------------------- change status


def _resolve_file(data_dir, file) -> Path:
    p = Path(file)
    if not p.is_absolute():
        p = Path(data_dir) / p
    try:
        p.resolve().relative_to(pending_dir(data_dir).resolve())
    except ValueError:
        raise DraftError("That file isn't in drafts/pending/.")
    if not p.is_file():
        raise DraftError("I can't find %s." % file)
    return p


def set_status(data_dir, file, status: str, reason: str = "", now: Optional[datetime] = None,
               dry_run: bool = False) -> Dict[str, object]:
    """approved (only with a live approval for these exact words), rejected, revision_required or cancelled
    (each with a reason), waiting_approval (words unchanged since the check).

    A draft whose send is unclear (outcome_unknown) can't go back toward a send this way: settle it first
    with record_outcome (sent, or not_sent with what the agent saw). It can still be turned down or
    cancelled. A failed draft goes back to waiting or approved only with a reason (what was fixed)."""
    status = str(status or "").strip().lower()
    if status not in ("approved", "rejected", "revision_required", "cancelled", "waiting_approval"):
        raise DraftError("Use draft-outcome for sent, failed, outcome_unknown or not_sent. Here: approved, "
                         "rejected, revision_required, cancelled or waiting_approval.")
    p = _resolve_file(data_dir, file)
    d = read_draft(p)
    fm, body = d["fm"], d["body"]
    moment = _now(now)
    current = str(fm.get("status") or "waiting_approval")
    if current == "sent":
        raise DraftError("This draft was already sent; its status stays sent.")
    if current == "outcome_unknown" and status not in ("rejected", "cancelled"):
        raise DraftError("This draft's last send may have gone out. Settle it first: check the send tool's own "
                         "history, then record sent (with the touch) or not_sent (with what you saw).")
    if current == "failed" and status in ("approved", "waiting_approval", "revision_required") \
            and not str(reason or "").strip():
        raise DraftError("The last send failed. Say what was fixed (--reason) before it goes back toward a send.")
    if status in ("rejected", "revision_required", "cancelled") and not str(reason or "").strip():
        raise DraftError("Say why in a few plain words (--reason).")
    if status in ("approved", "waiting_approval"):
        want = str(fm.get("text_sha256") or "").strip()
        if want and want != text_sha(body):
            raise DraftError("The words changed after the check. Check the new words (humanizer, then "
                             "compliance-guard) and save them again before anyone approves them.")
    if status == "approved":
        stop = _stop_covers(data_dir, str(fm.get("person_id") or ""), str(fm.get("channel") or ""),
                            str(fm.get("purpose") or ""))
        if stop["stopped"]:
            raise DraftError("Not approved: %s" % stop["why"])
        if not _pass_for(data_dir, fm, body, moment):
            raise DraftError("There's no approval on file for these exact words. Run the check with --approve "
                             "after the agent's yes, then mark it approved.")
    from .followups import check_private, FollowUpError
    try:
        check_private(reason, "reason")
    except FollowUpError as exc:
        raise DraftError(str(exc))
    fields = {"status": status}
    if status == "approved":
        fields["was_approved"] = "yes"  # kept through a failed or unclear send, so "sent" later stays honest
    if reason:
        fields["reason"] = operations.clean_reason(reason)
    draft_id = str(fm.get("draft_id") or slug(p.stem))
    if not dry_run:
        _set_fields(p, **fields)
        operations.draft_event(data_dir, draft_id, status, reason=reason, now=moment)
    return {"result": status, "file": str(p.relative_to(Path(data_dir))).replace("\\", "/"), "draft_id": draft_id,
            "dry_run": dry_run}


def _used_outcome_refs(data_dir, skip: Path) -> set:
    """Touch lines already named as the send of another draft, so one send never closes two drafts."""
    from .followups import ref_key
    used = set()
    folder = pending_dir(data_dir)
    if not folder.is_dir():
        return used
    for f in folder.rglob("*.md"):
        if f == skip or f.name.lower() == "readme.md":
            continue
        fm = records.read_frontmatter(f)
        key = ref_key(str(fm.get("outcome_ref") or ""), str(fm.get("person_id") or ""))
        if key:
            used.add(key)
    return used


def record_outcome(data_dir, file, result: str, reason: str = "", ref: str = "",
                   now: Optional[datetime] = None, without_okay: bool = False,
                   dry_run: bool = False) -> Dict[str, object]:
    """sent, failed, outcome_unknown or not_sent.

    sent: only for a draft that was approved (its approval may have expired since), and only with a real
    outgoing touch to them on that channel since the draft was made that no other draft already claims
    (a checked one first). A draft that was never approved and that the agent says they sent anyway needs
    without_okay and a reason; it's recorded as sent with that said plainly. Never for a turned-down or
    cancelled draft.
    failed / outcome_unknown: with a reason. not_sent settles an unclear send after the agent looked at the
    send tool's history (a reason saying what they saw): it becomes failed, so it can be fixed and approved
    again.
    """
    from .followups import check_private, FollowUpError, touch_key, touch_ref
    result = str(result or "").strip().lower()
    if result not in ("sent", "failed", "outcome_unknown", "not_sent"):
        raise DraftError("The outcome has to be sent, failed, outcome_unknown or not_sent.")
    p = _resolve_file(data_dir, file)
    d = read_draft(p)
    fm = d["fm"]
    moment = _now(now)
    status = str(fm.get("status") or "waiting_approval").strip()
    draft_id = str(fm.get("draft_id") or slug(p.stem))
    try:
        check_private(reason, "reason")
        check_private(ref, "reference")
    except FollowUpError as exc:
        raise DraftError(str(exc))
    if status in ("rejected", "cancelled"):
        raise DraftError("This draft was %s, so no send can be recorded against it." %
                         ("turned down" if status == "rejected" else "cancelled"))
    if status == "sent":
        raise DraftError("This draft is already recorded as sent.")
    fields: Dict[str, str] = {}
    if result == "sent":
        okayed = status == "approved" or (status in ("outcome_unknown", "failed")
                                          and str(fm.get("was_approved") or "").strip().lower() == "yes")
        if not okayed and not without_okay:
            raise DraftError("This draft was never approved, so it isn't recorded as sent. If the agent sent it "
                             "anyway, record it with --without-okay and a reason; otherwise approve it first.")
        if without_okay and not str(reason or "").strip():
            raise DraftError("Say in a few words how it went out without an okay here (--reason).")
        pid = str(fm.get("person_id") or "").strip()
        channel = str(fm.get("channel") or "").strip()
        created = _parse_local(fm.get("created"), data_dir)
        if not pid:
            raise DraftError("A post or page has no touch line; mark it sent from the publish result instead.")
        person = identity.resolve(data_dir, person_id=pid)
        chans = {"sms": ["sms", "text"], "voicemail": ["voicemail", "call"]}.get(channel, [channel])
        used = _used_outcome_refs(data_dir, p)
        found = [(ts, r) for ts, r in records.touches_for(data_dir, person=person,
                                                           since=(created - timedelta(minutes=1)) if created else None,
                                                           direction="out")
                 if (r.get("channel") or "").strip().lower() in chans and touch_key(r, pid) not in used]
        if not found:
            raise DraftError("There's no send in the touch log for them on %s since this draft was made (that "
                             "another draft hasn't already claimed), so it isn't marked sent. If it went out by "
                             "hand, log it with ios_touch.py first; if the send failed or you can't tell, record "
                             "failed or outcome_unknown." % channel)
        checked = [x for x in found if (x[1].get("compliance_check") or "").strip().lower() in ("pass", "fixed")]
        ts, row = (checked or found)[0]
        fields = {"status": "sent", "outcome_ref": touch_ref(row)}
        if without_okay:
            fields["reason"] = operations.clean_reason("sent without an okay here: %s" % reason)
    elif result == "not_sent":
        if status != "outcome_unknown":
            raise DraftError("not_sent settles an unclear send; this draft's result isn't unclear.")
        if not str(reason or "").strip():
            raise DraftError("Say what the agent saw in the send tool's history (--reason).")
        fields = {"status": "failed", "reason": operations.clean_reason("checked, not sent: %s" % reason)}
    else:
        if not str(reason or "").strip():
            raise DraftError("Say what happened in a few plain words (--reason).")
        fields = {"status": result, "reason": operations.clean_reason(reason)}
        if ref:
            fields["outcome_ref"] = operations.clean_reason(ref)
    if not dry_run:
        _set_fields(p, **fields)
        operations.draft_event(data_dir, draft_id, fields["status"], reason=reason,
                               receipt=fields.get("outcome_ref", ""), now=moment)
    return {"result": fields["status"], "file": str(p.relative_to(Path(data_dir))).replace("\\", "/"),
            "draft_id": draft_id, "outcome_ref": fields.get("outcome_ref", ""), "dry_run": dry_run}


PHONE_DRAFT_CHANNELS = ("sms", "call", "voicemail", "whatsapp")


def close_for_outcome(data_dir, person_id: str, kind: str, reason: str = "", now: Optional[datetime] = None,
                      dry_run: bool = False) -> List[str]:
    """Cancel the drafts an outcome makes moot: a stop on file cancels what it covers; not interested and
    "you chose not to" cancel their open sales drafts; a bad number cancels their phone drafts. Approved
    drafts are included; a draft whose send is unclear (outcome_unknown) is never cancelled here, because the
    agent still has to find out whether it went (unclear_sends lists them)."""
    out = []
    for j in list_drafts(data_dir, now=now):
        if j["person_id"] != person_id or j["status"] in CLOSED_STATUSES or j["status"] == "outcome_unknown":
            continue
        if kind == "stopped":
            hit = j["queue"] == "stopped"
            why = "their stop covers it"
        elif kind in ("not_interested", "agent_declined"):
            hit = j["purpose"] not in ("service", "reminder", "birthday", "review_due", "payment_date",
                                       "status_update", "welcome", "congrats")
            why = "not interested" if kind == "not_interested" else "you chose not to follow up"
        elif kind == "bad_number":
            hit = j["channel"] in PHONE_DRAFT_CHANNELS
            why = "bad number"
        else:
            hit = False
        if hit:
            if not dry_run:
                set_status(data_dir, j["file"], "cancelled", reason=why, now=now)
            out.append(j["file"])
    return out


def cancel_for_stop(data_dir, person_id: str, now: Optional[datetime] = None,
                    dry_run: bool = False) -> List[str]:
    """Set status cancelled on every open draft a stop on file now covers. Returns the files."""
    return close_for_outcome(data_dir, person_id, "stopped", now=now, dry_run=dry_run)


def unclear_sends(data_dir, person_id: str, now: Optional[datetime] = None) -> List[str]:
    """Drafts to this person whose send is unclear (may have gone), stops or not, so a stop confirmation can say
    that a message may already have reached them."""
    out = []
    folder = pending_dir(data_dir)
    if not folder.is_dir():
        return out
    for f in sorted(folder.rglob("*.md")):
        if f.name.lower() == "readme.md":
            continue
        fm = records.read_frontmatter(f)
        if str(fm.get("person_id") or "") == person_id and str(fm.get("status") or "") == "outcome_unknown":
            out.append(str(f.relative_to(Path(data_dir))).replace("\\", "/"))
    return out
