"""Pass records: how the send hook knows a draft was checked and approved.

When a check returns pass or fixed and the agent approves the final text (or
it's an approved template), the skill calls record_pass(). The send hook then
calls find_pass() for the exact text it's about to send, and consume() once
the send goes ahead so the same record can't be used twice.

File: <data folder>/logs/approvals.jsonl. Append only. Each line is either a
pass record:
  {"id", "ts", "channel", "recipient_key", "text_sha256", "result", "expires_at"}
  plus "recheck_item" (the checked item without its words, so the send hook
  can run the whole check again at the real moment of sending), for an email
  "subject_sha256" (the approved subject; a send with a different subject
  doesn't match), "send_at" (UTC, with a Z) whenever the item had a planned
  time, plus "recheck_required": true when that time is still ahead, and,
  when the agent read the warnings,
  "acked_warnings" (their codes),
or a use marker:
  {"consumed": "<id>", "ts"} plus, from the send hook, "tool_use_id", "tool",
  "send_channel", "purpose", "recipient_key", "person_id" and
  "recipient_state" (so the logs record what really went out and to whom),
  and "scheduled_for" (UTC) when the send was handed to another tool's
  scheduler. scheduled_sends() lists the ones still ahead, so after an
  opt-out the agent knows what to cancel in that tool (decision D14).
Appending one short line per write keeps this safe when two things write at
nearly the same time; no line is ever rewritten.

One use only, even when two sends race: before a pass is used, the hook
claims it by creating logs/approvals-used/<id> with create-only-if-new, which
only one process can win. Nothing here ever deletes a file (Cowork may not
allow it).

Every send is checked again: the pass approves the words; the send hook runs
the full check again for the real moment of sending (or for the schedule
time the send tool carries), and that decides whether it can go now.

Scheduled sends: a pass for a send that's planned for later stays valid until
30 minutes after the send time, instead of 30 minutes from now. It is marked
recheck_required.

The recipient key has to be the one the send hook works out: the last 10
phone digits for texts, WhatsApp and calls, the bare lowercased email for email
(identity.phone_key and identity.email_key, the one cleaner everything uses),
"audience" for posts, ads, pages and forms. key_for_item() works it out from
the item and the agent's records, the same way the hook does.
"""

import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

EXPIRY_MINUTES = 30
RECORDABLE = ("pass", "fixed", "warn")

_CHANNEL_ALIASES = {
    "text": "sms", "texts": "sms", "mms": "sms", "message": "sms",
    "mail": "email", "gmail": "email", "e-mail": "email",
    "phone": "call", "phone_call": "call", "wa": "whatsapp",
}


def approvals_path(data_dir) -> Path:
    return Path(data_dir) / "logs" / "approvals.jsonl"


def normalize_text(text) -> str:
    return " ".join(str(text or "").split()).lower()


def text_hash(text) -> str:
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def normalize_channel(channel) -> str:
    c = str(channel or "").strip().lower()
    return _CHANNEL_ALIASES.get(c, c)


def _identity():
    from .. import identity
    return identity


def recipient_key(phone=None, email=None, audience: bool = False) -> str:
    """Last 10 phone digits, else the bare lowercased email, else "audience". Same cleaning as the
    records and the hooks (identity.phone_key / email_key, decision D9)."""
    pk = _phone_key(phone)
    if pk:
        return pk
    ek = _email_key(email)
    if ek:
        return ek
    if email and str(email).strip():
        return str(email).strip().lower()
    return "audience" if audience or not (phone or email) else ""


def normalize_recipient_key(key) -> str:
    k = str(key or "").strip()
    if not k:
        return "audience"
    if "@" in k:
        return _email_key(k) or k.lower()
    if not re.search(r"[A-Za-z]{2,}", re.sub(r"(?i)^(?:whatsapp|tel|sms|smsto|callto|phone):|\b(?:ext|x)\.?\s*\d+$", "", k)):
        pk = _phone_key(k)
        if pk:
            return pk
    return k.lower()


def _now(now: Optional[datetime]) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(ts) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _ends_mid_line(path: Path) -> bool:
    """True when the file's last byte isn't a newline (a cut-off line from a crash or a hand edit)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                return False
            f.seek(-1, os.SEEK_END)
            return f.read(1) not in (b"\n",)
    except OSError:
        return False


def _append(path: Path, obj: dict) -> None:
    from .. import backup, paths
    with paths.file_lock(path.parent.parent / "settings.json"):
        backup.snapshot_before(path)
        _append_line(path, obj)


def _append_line(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(obj, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    if _ends_mid_line(path):
        line = b"\n" + line  # never glue a new record onto a cut-off one
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
    fd = os.open(str(path), flags, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def used_dir(data_dir) -> Path:
    return Path(data_dir) / "logs" / "approvals-used"


def _is_claimed(data_dir, record_id) -> bool:
    return bool(record_id) and (used_dir(data_dir) / _safe_id(record_id)).exists()


def _safe_id(record_id) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", str(record_id or ""))[:64] or "none"


def claim(data_dir, record_id) -> bool:
    """Claim a pass for one send. True for the one caller that wins; False when it was already used.

    Creating a file only if it doesn't exist yet is atomic on every system Insured OS runs on, so
    two sends started at the same moment can't both use one approval.
    """
    folder = used_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(folder / _safe_id(record_id)), flags, 0o600)
    except FileExistsError:
        return False
    try:
        os.write(fd, _iso(_now(None)).encode("ascii"))
    finally:
        os.close(fd)
    return True


def _read(path: Path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except ValueError:
                    continue  # a half-written or damaged line is skipped, never trusted
                if isinstance(obj, dict):
                    yield obj
    except OSError:
        return


def parse_send_at(value) -> Optional[datetime]:
    """A send time as aware UTC. A time with no zone is read as UTC; callers that know the zone convert first."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        dt = _parse(value)
        if dt is None:
            return None
    return _now(dt)


def record_pass(data_dir, channel, recipient_key, text, result, now: Optional[datetime] = None,
                send_at=None, recheck_item: Optional[dict] = None, acked_warnings=None,
                subject: Optional[str] = None, as_written: bool = False) -> dict:
    """Append a pass record and return it. Raises ValueError for a result we never record.

    send_at: when the send is planned. It's always kept on the line (UTC). If
    it's in the future, the pass lasts until 30 minutes after it and is
    marked recheck_required. recheck_item is
    the item the send hook checks again at the moment of sending (its words
    come from the send itself). subject: the approved email subject; for an
    email it's always kept (blank when there's none), and a send whose
    subject says something else doesn't match.
    """
    result = str(result or "").lower()
    if result not in RECORDABLE:
        raise ValueError("Only a pass, fixed or acknowledged warn result can be approved, not '%s'." % result)
    ts = _now(now)
    planned = parse_send_at(send_at)
    rec = {
        "id": uuid.uuid4().hex,
        "ts": _iso(ts),
        "channel": normalize_channel(channel),
        "recipient_key": normalize_recipient_key(recipient_key),
        "text_sha256": text_hash(text),
        "result": result,
        "expires_at": _iso(ts + timedelta(minutes=EXPIRY_MINUTES)),
    }
    if rec["channel"] == "email" or subject:
        rec["subject_sha256"] = text_hash(subject or "")
    if isinstance(recheck_item, dict):
        rec["recheck_item"] = {k: v for k, v in recheck_item.items()
                               if k not in ("text", "subject", "_default_level")}
    if planned is not None:
        # The planned time is always kept, in UTC with a Z, so the line says when the send was meant to go.
        # Only a time still ahead stretches the pass; a time already passed keeps the 30 minutes from now.
        rec["send_at"] = _iso(planned)
    if planned is not None and planned > ts:
        rec["expires_at"] = _iso(planned + timedelta(minutes=EXPIRY_MINUTES))
        rec["recheck_required"] = True
    if acked_warnings:
        rec["acked_warnings"] = sorted({str(c) for c in acked_warnings if c})
    if as_written:
        rec["as_written"] = True
    _append(approvals_path(data_dir), rec)
    return rec


# ---------------------------------------------------------------- who a pass is for


def item_channel(item: dict) -> str:
    """The item's channel the way the engine and the hooks name it ("text" is sms, "website" is page)."""
    from .engine import ITEM_ALIASES
    c = str((item or {}).get("item_type") or "").strip().lower()
    return normalize_channel(ITEM_ALIASES.get(c, c))

PHONE_KEY_CHANNELS = ("sms", "whatsapp", "call", "voicemail")
AUDIENCE_CHANNELS = ("post", "ad", "page", "form")


def _phone_key(value) -> str:
    try:
        return _identity().phone_key(value)
    except ImportError:
        digits = re.sub(r"\D", "", str(value or ""))
        return digits[-10:] if len(digits) >= 10 else ""


def _email_key(value) -> str:
    try:
        return _identity().email_key(value)
    except ImportError:
        v = str(value or "").strip().lower()
        return v if "@" in v else ""


def key_for_item(item: dict, data_dir=None, channel: Optional[str] = None):
    """(key, why_not) for the pass record of this item.

    The key matches what the send hook works out for the same send: last 10
    phone digits for texts, WhatsApp, calls and voicemails; the lowercased
    email for email; "audience" for posts, ads, pages and forms. When the item
    names the person only by person_id or name, their phone or email comes
    from the agent's records. key is "" and why_not says what's missing when
    the right contact can't be found.
    """
    item = item if isinstance(item, dict) else {}
    recips = item.get("recipients")
    if isinstance(recips, (list, tuple)) and recips:
        # A pass is tied to one person's phone or email. A list can't share one pass, and taking the
        # first name would let the send to everyone else go through on someone else's approval.
        return "", ("This one goes to a list of %d people, and I approve sends one person at a time. "
                    "Check and approve it for each person on their own, with their phone or email, "
                    "then send each one." % len(recips))
    ch = item_channel(item) if channel is None else item_channel({"item_type": channel})
    if ch in AUDIENCE_CHANNELS:
        return "audience", ""
    rec = item.get("recipient") if isinstance(item.get("recipient"), dict) else {}
    if ch == "linkedin" and not any(rec.get(k) for k in ("phone", "email", "person_id", "name")):
        return "audience", ""
    phone, email = _phone_key(rec.get("phone")), _email_key(rec.get("email"))
    pid, name = str(rec.get("person_id") or "").strip(), str(rec.get("name") or "").strip()
    person = None
    needs = "phone number" if ch in PHONE_KEY_CHANNELS else "email address" if ch == "email" else ""
    have = phone if ch in PHONE_KEY_CHANNELS else email if ch == "email" else (phone or email)
    if not have and data_dir and (pid or name):
        from . import _data
        try:
            if pid:
                found = _identity().resolve(data_dir, person_id=pid)
                person = found.record if found.found else None
                if person is not None:
                    person = dict(person, phone=person.get("phone") or (found.phones[0] if found.phones else ""),
                                  email=person.get("email") or (found.emails[0] if found.emails else ""))
            elif name:
                person = _data.find_by_name(data_dir, name)
        except Exception as exc:  # noqa: BLE001  a record that can't be read is said plainly, never "not found"
            reason = str(getattr(exc, "reason", "") or "").strip()
            fix = str(getattr(exc, "fix", "") or "").strip()
            if reason or fix:
                return "", ("I can't read your records to find %s's %s, so I can't tie this approval to them. %s"
                            % (name or pid, needs or "phone or email", " ".join(x for x in (reason, fix) if x)))
            person = None
        if person:
            phone = phone or _phone_key(person.get("phone"))
            email = email or _email_key(person.get("email"))
    if ch in PHONE_KEY_CHANNELS:
        key = phone
    elif ch == "email":
        key = email
    else:
        key = phone or email or (pid.lower() if pid else "")
    if key:
        return key, ""
    who = name or pid or "this person"
    if (pid or name) and data_dir and person is None:
        return "", ("I couldn't find %s in your records, so I can't tie this approval to their %s. "
                    "Add their %s to the item, or add them to your records, and approve again."
                    % (who, needs or "phone or email", needs or "phone number or email"))
    if needs:
        return "", ("I don't have a %s for %s, so the send can't be matched to this approval. "
                    "Add their %s to their record or to the item, then approve again." % (needs, who, needs))
    return "", "I need their phone number or email before I can approve this, so the send can be matched to them."


_ANY_TEXT = object()


def find_pass(data_dir, channel, recipient_key, text, now: Optional[datetime] = None,
              subject: Optional[str] = None) -> Optional[dict]:
    """The newest unexpired, unused pass record for this exact text, or None.

    subject: the subject the send carries, including an empty one. None skips the subject
    comparison for a ledger lookup.
    """
    if not data_dir:
        return None
    ts = _now(now)
    want_hash = None if text is _ANY_TEXT else text_hash(text)
    want_subject = text_hash(subject) if subject is not None else None
    records, used = [], set()
    for obj in _read(approvals_path(data_dir)):
        if "consumed" in obj:
            used.add(obj.get("consumed"))
        elif "text_sha256" in obj:
            records.append(obj)
    for rec in reversed(records):
        if rec.get("id") in used or _is_claimed(data_dir, rec.get("id")):
            continue
        if (rec.get("channel"), rec.get("recipient_key")) != (normalize_channel(channel), normalize_recipient_key(recipient_key)):
            continue
        if want_hash is not None and rec.get("text_sha256") != want_hash:
            continue
        if want_subject is not None and rec.get("subject_sha256", text_hash("")) != want_subject:
            continue
        expires = _parse(rec.get("expires_at"))
        if expires is None or expires <= ts:
            continue
        return rec
    return None


def find_any_pass(data_dir, channel, recipient_key, now: Optional[datetime] = None) -> Optional[dict]:
    """The newest unexpired, unused pass for this channel and recipient, whatever its text.

    Only for publish tools that don't carry the content (a website deploy
    sends a project id, not the page). The page itself was checked and
    approved when the record was made; the record still expires after 30
    minutes and is used up by one publish.
    """
    return find_pass(data_dir, channel, recipient_key, _ANY_TEXT, now=now)


def consume(data_dir, channel=None, recipient_key=None, text=None, record_id: Optional[str] = None,
            now: Optional[datetime] = None, details: Optional[dict] = None) -> Optional[dict]:
    """Mark a pass record as used. Give the record id, or channel + recipient + text.

    Returns the record that was used, or None when there was nothing to use, including when
    another send claimed the same pass first. details (tool_use_id, send_channel, purpose) go on
    the use marker so the logging hook can record what really went out.
    """
    rec = None
    if record_id is None:
        rec = find_pass(data_dir, channel, recipient_key, text, now=now)
        if rec is None:
            return None
        record_id = rec.get("id")
    if not claim(data_dir, record_id):
        return None
    line = {"consumed": record_id, "ts": _iso(_now(now))}
    for k, v in (details or {}).items():
        if v not in (None, "") and k not in line:
            line[k] = v
    _append(approvals_path(data_dir), line)
    return rec or {"id": record_id}


def uses_for(data_dir, tool_use_id: str = "", tool: str = "", since_minutes: int = 10,
             now: Optional[datetime] = None) -> list:
    """The use markers the send hook wrote for one tool call, newest last.

    Matched by tool_use_id when there is one; otherwise by tool name within the last few minutes.
    """
    if not data_dir:
        return []
    cutoff = _now(now) - timedelta(minutes=since_minutes)
    out = []
    for obj in _read(approvals_path(data_dir)):
        if "consumed" not in obj:
            continue
        if tool_use_id:
            if obj.get("tool_use_id") == tool_use_id:
                out.append(obj)
            continue
        when = _parse(obj.get("ts"))
        if tool and obj.get("tool") == tool and when is not None and when >= cutoff:
            out.append(obj)
    return out


def scheduled_sends(data_dir, keys=None, now: Optional[datetime] = None) -> list:
    """Sends handed to another tool's scheduler that haven't gone out yet (decision D14).

    Each is a use marker the send hook wrote with "scheduled_for" still in the future:
    {"scheduled_for", "tool", "send_channel", "recipient_key", "person_id", "consumed" (the approval id)}.
    keys: only these people (ids, phone keys or email keys; any format). After an opt-out, the agent cancels
    these in the tool that holds them: nothing here can call them back.
    """
    if not data_dir:
        return []
    ts = _now(now)
    wanted = set()
    for k in keys or []:
        k = str(k or "").strip()
        if k:
            wanted.add(normalize_recipient_key(k))
            wanted.add(k.lower())
    out = []
    for obj in _read(approvals_path(data_dir)):
        if "consumed" not in obj or not obj.get("scheduled_for"):
            continue
        when = _parse(obj.get("scheduled_for"))
        if when is None or when <= ts:
            continue
        if wanted and not ({normalize_recipient_key(obj.get("recipient_key")),
                            str(obj.get("person_id") or "").lower()} & wanted):
            continue
        out.append({k: obj.get(k) for k in ("scheduled_for", "tool", "send_channel", "recipient_key", "person_id",
                                             "consumed", "purpose") if obj.get(k) not in (None, "")})
    out.sort(key=lambda o: o.get("scheduled_for") or "")
    return out

