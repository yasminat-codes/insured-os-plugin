"""Thin wrapper over insured_os.records with small stdlib fallbacks.

The engine must keep working if records.py is missing, older than expected,
or raises on a damaged file. Each function here tries records first and falls
back to a minimal reader of the same files (formats in the Milestone 0
contract). Failures never raise; they return "unknown" values and the engine
decides what unknown means (usually: be strict).

The one exception is the safety files: logs/opt-outs.csv, logs/touch-log.csv,
logs/consent-log.csv and leads/open-leads.csv. When one of those is there but
can't be read (locked by Excel, wrong encoding, a damaged header), the reader
raises Unreadable instead of acting as if the file were empty, so the engine
can block with a plain reason (fail closed, decision D4). Before giving up it
tolerates a byte-order mark, blank lines above the header and Windows-1252 text.
"""

import csv
import io
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

try:  # pragma: no cover - import guard
    from insured_os import records as _records  # type: ignore
except Exception:  # noqa: BLE001
    _records = None
try:  # pragma: no cover - import guard
    from insured_os import identity as _identity  # type: ignore  (decision D9: one way to find a person)
except Exception:  # noqa: BLE001
    _identity = None


class _NoSuchError(Exception):
    pass


# records raises this for a safety file that's there but can't be read safely (decision D4).
_RecordsUnreadable = getattr(_records, "UnreadableFileError", None) or _NoSuchError


def utc_stamp() -> str:
    """The real clock for a log line, UTC with a Z (decision D2). records.utc_stamp when it's there."""
    if _records is not None and hasattr(_records, "utc_stamp"):
        try:
            return _records.utc_stamp()
        except Exception:  # noqa: BLE001
            pass
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

CONSENT_LOG_HEADER = ["timestamp", "person_id", "channel", "action", "source", "wording_ref"]
# checked_for (added 2026-11-15, always last): the pretend time a test or eval check ran for (--now).
# timestamp stays the real time. Older files without the column keep their header and still read fine.
# text_sha256 (added 2026-11-22, just before checked_for): which words the result covers, so a saved draft can be
# tied to the exact words checked. Labeled hashes, ";"-separated: "text:<h>" for the words as sent in, "fixed:<h>"
# for a fixed result's rewrite, "suggested:<h>" for a warn's or block's suggested words. Hashes use the approvals'
# normalizing (approvals.text_hash: spaces folded, lower case), so they match the way approvals bind words.
COMPLIANCE_LOG_HEADER = ["timestamp", "item_type", "item_ref", "recipient_state", "checks_run", "result", "reason",
                         "text_sha256", "checked_for"]
# An older compliance log keeps its header (logs are add-only), so its new lines can't carry text_sha256. For those
# files the same three facts go in this small side file instead; readers look in the log line first, then here.
CHECK_WORDS_FILE = "logs/compliance-log.words.csv"
CHECK_WORDS_HEADER = ["timestamp", "item_ref", "text_sha256"]


def _digits(s) -> str:
    return "".join(ch for ch in clean_phone(s) if ch.isdigit())


def _same_phone(a, b) -> bool:
    da, db = _digits(a)[-10:], _digits(b)[-10:]
    return len(da) == 10 and da == db


# The columns each safety file can't do without. A file whose header is missing one of these is damaged.
REQUIRED_COLUMNS = {
    "opt-outs.csv": ["person_id"],
    "touch-log.csv": ["timestamp", "person_id", "channel"],
    "touch-log.pending.csv": ["timestamp", "person_id", "channel"],
    "consent-log.csv": ["person_id", "channel", "action"],
    "open-leads.csv": ["lead_id"],
}
FULL_HEADERS = {
    "opt-outs.csv": ["timestamp", "person_id", "channel", "keyword_or_text", "processed_at"],
    "touch-log.csv": ["timestamp", "person_id", "channel", "direction", "purpose", "template_id", "approved_by", "compliance_check"],
    "consent-log.csv": CONSENT_LOG_HEADER,
}


class Unreadable(Exception):
    """A safety file is there but can't be read. Carries the file name, the folder-relative path and why
    ("locked", "encoding", "header" or "error"), so the engine can say what to do in plain words."""

    def __init__(self, path, why: str, detail: str = "", reason: str = "", fix: str = ""):
        self.path = Path(path)
        self.name = self.path.name
        self.rel = "/".join(self.path.parts[-2:])
        self.why = why
        self.detail = detail
        self._reason, self._fix = reason, fix  # plain words from records.UnreadableFileError, when it raised
        super().__init__("%s can't be read (%s)%s" % (self.rel, why, (": " + detail) if detail else ""))

    @classmethod
    def from_records(cls, exc, data_dir=None) -> "Unreadable":
        """records.UnreadableFileError, passed through with its own reason and fix. With data_dir, rel is the
        path inside the data folder ("clients/delgado/household.md")."""
        out = cls(getattr(exc, "path", "") or "", "records", str(exc)[:120],
                  reason=str(getattr(exc, "reason", "") or ""), fix=str(getattr(exc, "fix", "") or ""))
        if data_dir:
            try:
                out.rel = Path(out.path).resolve().relative_to(Path(data_dir).resolve()).as_posix()
            except (ValueError, OSError):
                pass
        return out

    def plain(self) -> str:
        """Why, in plain words, for the reason line."""
        if self._reason:
            return self._reason
        if self.why == "locked":
            return "It looks like it's open in another program, like Excel, which locks it."
        if self.why == "header":
            return "Its first line, the column names, is missing or damaged."
        if self.why == "encoding":
            return "It has characters I can't read, so it may be damaged or saved in an odd format."
        return "Something about the file stopped me from reading it."

    def fix(self) -> str:
        if self._fix:
            return self._fix
        if self.why == "locked":
            return "Close %s in Excel (or wherever it's open) and check again." % self.name
        if self.why == "header":
            cols = FULL_HEADERS.get(self.name)
            return ("Put the column names back on the first line of %s%s, then check again. If you're not sure how, "
                    "say 'run a system check'." % (self.rel, (": " + ",".join(cols)) if cols else ""))
        return ("Open %s to make sure it looks right, save it as CSV (UTF-8), then check again. If it keeps happening, "
                "say 'run a system check'." % self.rel)


def _decode(raw: bytes) -> str:
    """UTF-8 (with or without a byte-order mark), then Windows-1252, which is what Excel on Windows often saves."""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("cp1252")
    except UnicodeDecodeError as exc:
        raise ValueError(str(exc))


def _read_csv(path: Path, strict: bool = True) -> List[Dict[str, str]]:
    """Rows of a CSV file as dicts. A missing or empty file gives [].

    A file that's there but can't be read raises Unreadable (strict), so a safety check never
    mistakes a locked or damaged file for an empty one. strict=False gives [] instead, for files
    that only add detail.
    """
    path = Path(path)
    try:
        if not path.is_file():
            return []
        raw = path.read_bytes()
    except PermissionError as exc:
        if strict:
            raise Unreadable(path, "locked", type(exc).__name__)
        return []
    except OSError as exc:
        if strict:
            raise Unreadable(path, "locked" if getattr(exc, "winerror", None) in (32, 33) else "error", type(exc).__name__)
        return []
    try:
        text = _decode(raw)
    except ValueError as exc:
        if strict:
            raise Unreadable(path, "encoding", str(exc)[:80])
        return []
    text = text.lstrip("\ufeff")
    lines = text.splitlines(keepends=True)
    while lines and not lines[0].strip().strip("\ufeff"):
        lines.pop(0)  # blank lines (or a lone byte-order mark) above the header
    if not lines:
        return []
    try:
        reader = csv.DictReader(io.StringIO("".join(lines), newline=""))
        header = [str(h or "").strip().lstrip("\ufeff").lower() for h in (reader.fieldnames or [])]
        need = REQUIRED_COLUMNS.get(path.name, [])
        if need and any(c not in header for c in need):
            if strict:
                raise Unreadable(path, "header", "missing " + ", ".join(c for c in need if c not in header))
            return []
        rows = []
        for r in reader:
            rows.append({str(k or "").strip().lstrip("\ufeff").lower(): (v if isinstance(v, str) else "" if v is None else ",".join(v))
                         for k, v in r.items() if k is not None})
        return rows
    except csv.Error as exc:
        if strict:
            raise Unreadable(path, "encoding", str(exc)[:80])
        return []


def check_readable(data_dir, rel: str) -> None:
    """Raise Unreadable when a safety file is there but can't be read. A missing file is fine."""
    if data_dir:
        _read_csv(Path(data_dir) / rel)


def clean_phone(value) -> str:
    """A phone number as people and tools write it, without a "whatsapp:", "tel:" or "sms:" scheme in front
    or an extension at the end: "whatsapp:+13055550142" -> "+13055550142", "+1 (305) 555-0142 ext 2" -> "+1 (305) 555-0142"."""
    s = str(value or "").strip()
    s = re.sub(r"^(?:whatsapp|tel|sms|smsto|callto|phone)\s*:\s*(?://)?", "", s, flags=re.I)
    s = re.sub(r"\s*(?:[,;]|\b(?:ext|extension|x)\.?)\s*\d{1,6}\s*$", "", s, flags=re.I)
    return s.strip()


def _parse_ts(value) -> Optional[datetime]:
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value or "").strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _cell_is(cell, person_id=None, phone=None, email=None) -> bool:
    c = str(cell or "").strip()
    if not c:
        return False
    if person_id and c == str(person_id).strip():
        return True
    if phone and _same_phone(c, phone):
        return True
    if email and "@" in c and c.lower() == str(email).strip().lower():
        return True
    return False


# ---------------------------------------------------------------- people


def phone_key(value) -> str:
    """The last 10 digits of a phone number, cleaned the one way every part of Insured OS cleans it (D9), or ""."""
    if _identity is not None:
        try:
            return _identity.phone_key(value)
        except Exception:  # noqa: BLE001
            pass
    d = _digits(value)
    return d[-10:] if len(d) >= 10 else ""


def email_key(value) -> str:
    """A bare lowercase address from "Name <addr>", "mailto:addr" or an address, or ""."""
    if _identity is not None:
        try:
            return _identity.email_key(value)
        except Exception:  # noqa: BLE001
            pass
    m = re.search(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", str(value or ""))
    return m.group(0).lower() if m else ""


def resolve(data_dir, person_id=None, phone=None, email=None, name=None):
    """identity.resolve (decision D9): one person from every identifier given, with all their records joined and
    the stricter value winning (D11). None when identity.py isn't there (older install). A household, lead or CRM
    file that can't be read raises Unreadable (never a silent skip, D4)."""
    if not data_dir or _identity is None or not (person_id or phone or email or name):
        return None
    try:
        return _identity.resolve(data_dir, person_id=person_id or None, phone=phone or None, email=email or None,
                                 name=name or None)
    except _RecordsUnreadable as exc:
        raise Unreadable.from_records(exc, data_dir)
    except (PermissionError, OSError) as exc:
        raise Unreadable(Path(getattr(exc, "filename", "") or Path(data_dir) / "clients"), "locked", type(exc).__name__)


def stop_effect(stop_channel, channel) -> str:
    """What a stop on stop_channel does to a message on channel: "all", "marketing" or "" (decision D10).
    The rule lives in records.stop_effect so there's only one of it. Without records, "all": the strict answer."""
    if _records is None or not hasattr(_records, "stop_effect"):
        return "all"
    return _records.stop_effect(stop_channel, channel)


def opt_out_status(data_dir, channel: str, person=None, person_id=None, phone=None, email=None) -> Optional[dict]:
    """Where this person stands on one channel (decision D10): {"all_messages", "marketing", "by", "reopened", "note"}.
    None when records can't say it (an older records.py); the caller then uses is_opted_out, the strict answer.
    An opt-out list or consent log that can't be read raises Unreadable."""
    if not data_dir or _records is None or not hasattr(_records, "opt_out_status"):
        return None
    try:
        return _records.opt_out_status(data_dir, channel, person, person_id=person_id or None, phone=phone or None,
                                       email=email or None)
    except _RecordsUnreadable as exc:
        raise Unreadable.from_records(exc, data_dir)


def get_person(data_dir, person_id=None, phone=None, email=None) -> Optional[dict]:
    if not data_dir or not (person_id or phone or email):
        return None
    phone = clean_phone(phone) or None
    if _records is not None:
        try:
            found = _records.get_person(data_dir, person_id=person_id, phone=phone, email=email)
            if found is None:
                # records gives up quietly on some damaged files; make sure the lead list really was readable.
                check_readable(data_dir, "leads/open-leads.csv")
            return found
        except Unreadable:
            raise
        except _RecordsUnreadable as exc:
            raise Unreadable.from_records(exc)
        except Exception:  # noqa: BLE001  our own reader below says whether the file itself is the problem
            pass
    # Every lead list, open-leads.csv first (the same files as records.lead_files).
    folder = Path(data_dir) / "leads"
    lead_lists = [folder / "open-leads.csv"]
    if folder.is_dir():
        lead_lists += sorted(f for f in folder.glob("*.csv") if f.name != "open-leads.csv" and not f.name.startswith("."))
    for row in (r for f in lead_lists for r in _read_csv(f)):
        if _cell_is(row.get("lead_id"), person_id=person_id) or _cell_is(row.get("phone"), phone=phone) or \
                _cell_is(row.get("email"), email=email):
            consent = {}
            for ch in ("sms", "call"):
                st = (row.get("consent_" + ch) or "").strip().lower()
                if st:
                    consent[ch] = {"status": st, "date": row.get("consent_date", ""), "source": row.get("consent_source", ""),
                                   "wording_ref": row.get("consent_wording_ref", "")}
            return {"person_id": row.get("lead_id", ""), "phone": row.get("phone", ""), "email": row.get("email", ""),
                    "state": row.get("state", ""), "dnc_status": row.get("dnc_status", ""), "consent": consent,
                    "last_inquiry_date": row.get("date_in", ""), "status": row.get("status", ""), "source": "lead"}
    return None


def consent_for(data_dir, person: dict, channel: str) -> dict:
    if not data_dir or not person:
        return {"status": "", "from": "none"}
    if _records is not None:
        try:
            out = _records.consent_for(data_dir, person, channel)
            # An unreadable consent log or opt-out list must never read as "nothing on record".
            check_readable(data_dir, "logs/consent-log.csv")
            check_readable(data_dir, "logs/opt-outs.csv")
            return out
        except Unreadable:
            raise
        except _RecordsUnreadable as exc:
            raise Unreadable.from_records(exc)
        except Exception:  # noqa: BLE001  our own reader below says whether the file itself is the problem
            pass
    check_readable(data_dir, "logs/opt-outs.csv")
    if not isinstance(person, dict):  # an identity.Person: its main record, or just its keys
        person = dict(getattr(person, "record", None) or {}) or {
            "person_id": getattr(person, "person_id", ""), "phone": (getattr(person, "phones", None) or [""])[0],
            "email": (getattr(person, "emails", None) or [""])[0]}
    result = {"status": "", "from": "none"}
    prof = ((person.get("consent") or {}).get(channel) or {})
    if prof.get("status"):
        result = dict(prof, **{"from": "profile"})
    latest = None
    for row in _read_csv(Path(data_dir) / "logs" / "consent-log.csv"):
        if (row.get("channel") or "").strip().lower() != channel:
            continue
        if not _cell_is(row.get("person_id"), person.get("person_id"), person.get("phone"), person.get("email")):
            continue
        latest = row
    if latest:
        action = (latest.get("action") or "").strip().lower()
        result = {"status": "yes" if action.startswith("grant") else "revoked", "date": (latest.get("timestamp") or "")[:10],
                  "source": latest.get("source", ""), "wording_ref": latest.get("wording_ref", ""), "from": "consent-log"}
    return result


def is_opted_out(data_dir, person_id=None, phone=None, email=None) -> bool:
    if not data_dir or not (person_id or phone or email):
        return False
    phone = clean_phone(phone) or None
    if _records is not None:
        try:
            if _records.is_opted_out(data_dir, person_id=person_id, phone=phone, email=email):
                return True
            # "No" only counts when the opt-out list and consent log were really read.
            check_readable(data_dir, "logs/opt-outs.csv")
            check_readable(data_dir, "logs/consent-log.csv")
            return False
        except Unreadable:
            raise
        except _RecordsUnreadable as exc:
            raise Unreadable.from_records(exc)
        except Exception:  # noqa: BLE001  our own reader below (stricter: any line counts) decides
            pass
    for row in _read_csv(Path(data_dir) / "logs" / "opt-outs.csv"):
        if _cell_is(row.get("person_id"), person_id, phone, email):
            return True
    return False


def count_touches(data_dir, person_key, channel: str, purpose: str, since: datetime) -> Optional[int]:
    """None means we couldn't count."""
    if not data_dir or not person_key:
        return None
    if _records is not None:
        try:
            return int(_records.count_touches(data_dir, person_key, channel, purpose, since))
        except Exception:  # noqa: BLE001
            pass
    since_utc = _parse_ts(since)
    n = 0
    for row in _read_csv(Path(data_dir) / "logs" / "touch-log.csv", strict=False):
        if not _cell_is(row.get("person_id"), person_key, person_key, person_key):
            continue
        if (row.get("channel") or "").strip().lower() != channel:
            continue
        if purpose and (row.get("purpose") or "").strip().lower() != purpose:
            continue
        if (row.get("direction") or "out").strip().lower() not in ("out", ""):
            continue
        ts = _parse_ts(row.get("timestamp"))
        if ts is not None and since_utc is not None and ts >= since_utc:
            n += 1
    return n


def append_compliance_log(data_dir, row: dict) -> None:
    """Add one line. Logs are add-only: an existing file's header is never rewritten.

    The line follows the file's own columns, so an older file without
    checked_for gets lines in its old seven-column shape.
    """
    path = Path(data_dir) / "logs" / "compliance-log.csv"
    if _records is not None:
        try:
            _records.append_csv(path, row, header=COMPLIANCE_LOG_HEADER)
            _words_side_file(data_dir, path, row)
            return
        except Exception:  # noqa: BLE001
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    header = COMPLIANCE_LOG_HEADER
    if path.is_file() and path.stat().st_size > 0:
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            first = next(csv.reader(f), None)
        header = [h.strip() for h in first] if first else COMPLIANCE_LOG_HEADER
        new = False
    else:
        new = True
    with open(path, "a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=header, lineterminator="\n", extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in header})
    _words_side_file(data_dir, path, row)


def _log_header(path: Path) -> List[str]:
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            for line in f:
                if line.strip():
                    return [h.strip() for h in next(csv.reader([line]))]
    except (OSError, UnicodeDecodeError, StopIteration):
        pass
    return []


def _words_side_file(data_dir, path: Path, row: dict) -> None:
    """When the log's own header has no text_sha256 column (an older file), keep the checked words' hashes in
    CHECK_WORDS_FILE, so the line can still be tied to its words. Never raises: logging never blocks."""
    if not str(row.get("text_sha256") or "").strip():
        return
    try:
        if "text_sha256" in _log_header(path):
            return
        side = Path(data_dir) / CHECK_WORDS_FILE
        line = {k: row.get(k, "") for k in CHECK_WORDS_HEADER}
        if _records is not None:
            _records.append_csv(side, line, header=CHECK_WORDS_HEADER)
            return
        new = not side.is_file() or side.stat().st_size == 0
        with open(side, "a", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=CHECK_WORDS_HEADER, lineterminator="\n", extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow(line)
    except Exception:  # noqa: BLE001
        pass


def _touch_when(value, agent_zone: str = "") -> Optional[datetime]:
    """A touch-log time as aware UTC.

    Lines are written in local time with no zone (the agent's computer clock).
    The agent's time zone from their profile wins when it's set; otherwise the
    computer's own zone, the same way the rest of the data folder reads them.
    """
    raw = str(value or "").strip()
    if not raw:
        return None
    text = raw[:-1] + "+00:00" if raw[-1:] in ("Z", "z") else raw
    if " " in text and "T" not in text:
        text = text.replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc)
    if agent_zone:
        from . import timekeeping as tk
        return tk.from_local(dt, agent_zone)[0]
    try:
        return dt.astimezone().astimezone(timezone.utc)  # naive: the computer's local time
    except (OSError, ValueError, OverflowError):
        return dt.replace(tzinfo=timezone.utc)


def touch_rows(data_dir) -> List[Dict[str, str]]:
    """Every line of the touch log, including logs/touch-log.pending.csv, where a touch goes while the main file is
    open in another program (review round 2). Through records when it's there (it reads the overflow file and fails
    closed); else our own reader of both files. A log that's there but can't be read raises Unreadable."""
    main = Path(data_dir) / "logs" / "touch-log.csv"
    pending = main.with_name("touch-log.pending.csv")
    if _records is not None:
        reader = getattr(_records, "read_touch_log", None)
        try:
            if reader is not None:
                rows = reader(data_dir)
            else:
                rows = _records.read_csv(main)  # adds touch-log.pending.csv itself
            return [{str(k or "").strip().lower(): ("" if v is None else str(v)) for k, v in r.items()} for r in rows]
        except Unreadable:
            raise
        except _RecordsUnreadable as exc:
            raise Unreadable.from_records(exc)
        except Exception:  # noqa: BLE001  our own reader below says whether the file itself is the problem
            pass
    rows = _read_csv(main)
    if pending.is_file():
        rows += _read_csv(pending)
    return rows


def touch_times(data_dir, keys, channels, purposes, since: datetime, agent_zone: str = "",
                purpose_ok=None, person=None) -> Optional[List[datetime]]:
    """Times (aware UTC) of outgoing touches to this person after `since`, oldest first. None means no person key.
    A touch log that's there but can't be read raises Unreadable (it never counts as zero touches).

    keys: the person's id, phone and email (any of them may be on a line).
    person: an identity.Person (decision D9), so a line under any id, phone or email they're known by counts
    (a lead id from before they became a client, say). Lines read from the log and its overflow file
    (touch-log.pending.csv); a line's time is its scheduled_for or send_at when it has one (D14).
    channels and purposes: which touches count (for a call cap: sales calls, texts and voicemails).
    purpose_ok: a test on each line's purpose instead of a fixed list (the engine passes is_sales_purpose).
    """
    keys = [clean_phone(k) for k in (keys or []) if str(k or "").strip()]
    if person is not None and hasattr(person, "keys"):
        keys += [k for k in person.keys() if k not in keys]
    if not data_dir or not (keys or person is not None):
        return None
    if _records is not None and hasattr(_records, "touches_for"):
        try:
            found = _records.touches_for(data_dir, person=person, keys=keys, since=since, channels=channels or None,
                                         purposes=purposes or None, purpose_ok=purpose_ok)
            return sorted(ts for ts, _row in found)
        except _RecordsUnreadable as exc:
            raise Unreadable.from_records(exc, data_dir)
        except Exception:  # noqa: BLE001  our own reader below
            pass
    since_utc = _parse_ts(since)
    chans = {str(c).lower() for c in channels or []}
    purps = {str(p).lower() for p in purposes or []}
    out: List[datetime] = []
    for row in touch_rows(data_dir):
        cell = row.get("person_id")
        if not any(_cell_is(cell, person_id=k, phone=k if _digits(k) else None, email=k if "@" in k else None) for k in keys):
            continue
        if chans and (row.get("channel") or "").strip().lower() not in chans:
            continue
        if purps and (row.get("purpose") or "").strip().lower() not in purps:
            continue
        if purpose_ok is not None and not purpose_ok((row.get("purpose") or "").strip().lower()):
            continue
        if (row.get("direction") or "out").strip().lower() not in ("out", ""):
            continue
        ts = _touch_when(row.get("timestamp"), agent_zone)
        if ts is not None and (since_utc is None or ts > since_utc):
            out.append(ts)
    return sorted(out)


def find_by_household(data_dir, household_id) -> Optional[dict]:
    """The main person in a household (role owner first, else the first one listed), or None."""
    hid = str(household_id or "").strip()
    if not data_dir or not hid or _records is None:
        return None
    try:
        people = [p for p in _records.iter_household_people(data_dir) if str(p.get("household_id") or "").strip() == hid]
    except Exception:  # noqa: BLE001
        return None
    if not people:
        return None
    owners = [p for p in people if "owner" in [str(r).lower() for r in (p.get("role") or [])]]
    return (owners or people)[0]


def people_names(data_dir) -> List[str]:
    """Every person's full name and first name from the records (households and leads), for spotting a client
    named in a post. Best effort: [] when the records can't be read."""
    if not data_dir or _records is None:
        return []
    try:
        people = list(_records.iter_household_people(data_dir)) + list(_records.iter_lead_people(data_dir))
    except Exception:  # noqa: BLE001
        return []
    out: List[str] = []
    for p in people:
        first, last = str(p.get("first_name") or "").strip(), str(p.get("last_name") or "").strip()
        for n in ((first + " " + last).strip(), first, last):
            if len(n) >= 3 and n not in out:
                out.append(n)
    return out


def find_by_name(data_dir, name) -> Optional[dict]:
    """The one person whose full name matches (case and extra spaces ignored). None when nobody or more than one matches."""
    want = " ".join(str(name or "").lower().split())
    if not data_dir or not want or _records is None:
        return None
    try:
        people = list(_records.iter_household_people(data_dir)) + list(_records.iter_lead_people(data_dir))
    except Exception:  # noqa: BLE001
        return None
    hits = []
    for p in people:
        full = " ".join((str(p.get("first_name") or "") + " " + str(p.get("last_name") or "")).lower().split())
        if full and full == want:
            hits.append(p)
    ids = {str(p.get("person_id") or "") for p in hits}
    return hits[0] if len(ids) == 1 else None


def has_consent_line(data_dir, who: str, channel: str, source: str) -> bool:
    for row in _read_csv(Path(data_dir) / "logs" / "consent-log.csv", strict=False):
        if (str(row.get("person_id") or "").strip() == who and (row.get("channel") or "").strip().lower() == channel
                and (row.get("action") or "").strip().lower() in ("granted", "grant", "yes")
                and (row.get("source") or "").strip().lower() == source):
            return True
    return False


def append_consent_log(data_dir, row: dict) -> None:
    path = Path(data_dir) / "logs" / "consent-log.csv"
    if _records is not None:
        try:
            _records.append_csv(path, row)
            return
        except Exception:  # noqa: BLE001
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists() or path.stat().st_size == 0
    with open(path, "a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CONSENT_LOG_HEADER, lineterminator="\n", extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in CONSENT_LOG_HEADER})


def consent_wordings(data_dir) -> Optional[Dict[str, str]]:
    """wording_ref -> text from rules/consent-wording.md. None when the file can't be read."""
    if not data_dir:
        return None
    path = Path(data_dir) / "rules" / "consent-wording.md"
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return None
    out: Dict[str, str] = {}
    for line in lines:
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if not cells or not cells[0] or cells[0].lower() == "wording_ref" or set(cells[0]) <= set("-: "):
            continue
        out[cells[0]] = cells[-1] if len(cells) > 1 else ""
    return out


# What the "Used on" cell of a consent wording row is called, and the date it went into use.
_USED_ON_NAMES = ("used on", "used_on", "source", "sources", "where", "where used")
_DATE_NAMES = ("date", "date added", "added", "since", "from", "in use from", "live since")
# Words that say what kind of thing a source is, not which one, so "web form" matches "Web form".
_SOURCE_FILLER = {"a", "an", "the", "my", "our", "your", "on", "via", "from", "through", "at", "of", "and", "or",
                  "form", "forms", "page", "pages", "sheet", "sheets", "card", "cards"}
_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}


def _wording_date(text: str):
    """The date a wording row went into use, from 2026-11-17, 11/17/2026 or Nov 17, 2026. None when blank or unreadable."""
    from datetime import date as _date
    s = str(text or "").strip()
    if not s:
        return None
    try:
        return _date.fromisoformat(s[:10])
    except ValueError:
        pass
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", s)
    if m:
        try:
            return _date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    m = re.match(r"^([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})$", s) or None
    if m and m.group(1).lower() in _MONTHS:
        try:
            return _date(int(m.group(3)), _MONTHS[m.group(1).lower()], int(m.group(2)))
        except ValueError:
            return None
    m = re.match(r"^(\d{1,2})\s+([A-Za-z]{3})[a-z]*\.?,?\s+(\d{4})$", s)
    if m and m.group(2).lower() in _MONTHS:
        try:
            return _date(int(m.group(3)), _MONTHS[m.group(2).lower()], int(m.group(1)))
        except ValueError:
            return None
    return None


def consent_wording_rows(data_dir) -> Optional[Dict[str, Dict[str, object]]]:
    """wording_ref -> {"ref", "text", "used_on", "date_text", "date"} from rules/consent-wording.md.

    Columns are read by their header (wording_ref | Used on | Date | Text in the template); a table with no
    header is read as ref, used on, date, text when it has four cells, else ref and text. "date" is a
    datetime.date, or None when the row has no date or one that can't be read. None when the file can't be read.
    """
    if not data_dir:
        return None
    path = Path(data_dir) / "rules" / "consent-wording.md"
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return None
    out: Dict[str, Dict[str, object]] = {}
    cols: Dict[str, int] = {}
    for line in lines:
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if not cells or not cells[0] or set(cells[0]) <= set("-: "):
            continue
        if cells[0].lower() == "wording_ref":
            names = [c.lower() for c in cells]
            cols = {}
            for i, n in enumerate(names):
                if n in _USED_ON_NAMES and "used_on" not in cols:
                    cols["used_on"] = i
                elif n in _DATE_NAMES and "date" not in cols:
                    cols["date"] = i
                elif n in ("text", "wording", "consent wording") and "text" not in cols:
                    cols["text"] = i
            continue

        def cell(key, fallback=None):
            i = cols.get(key, fallback)
            return cells[i] if i is not None and 0 <= i < len(cells) else ""

        if cols:
            text = cell("text", len(cells) - 1)
            used_on, date_text = cell("used_on"), cell("date")
        elif len(cells) == 4:
            used_on, date_text, text = cells[1], cells[2], cells[3]
        else:
            used_on, date_text, text = "", "", (cells[-1] if len(cells) > 1 else "")
        out[cells[0]] = {"ref": cells[0], "text": text, "used_on": used_on, "date_text": date_text,
                         "date": _wording_date(date_text)}
    return out


def _source_words(text: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", str(text or "").lower()) if w not in _SOURCE_FILLER}


def source_fits(source: str, used_on: str) -> bool:
    """Could a consent from `source` have come through wording used on `used_on`?

    True when the row names no place, the consent names no source, or one of the places in the row
    ("Web form, paper intake form and Zoom intake" is three) shares its words with the source: every telling
    word of one is in the other, so "paper form" fits "paper intake form" and "website quote form" fits
    "Quote form", but "seminar sign-in sheet" doesn't fit "Quote form".
    """
    places = [p for p in re.split(r",|;|/|\band\b|\bor\b|\+|&", str(used_on or ""), flags=re.I) if p.strip()]
    src = _source_words(source)
    if not src or not places:
        return True
    for p in places:
        words = _source_words(p)
        if not words or words <= src or src <= words:
            return True
    return False


def wording_fit(rows: Optional[Dict[str, Dict[str, object]]], ref: str, consent_date="", source: str = "") -> Dict[str, object]:
    """Does a consent's wording_ref prove what they agreed to? (decision D19)

    Returns {"problem", "row"}. problem is "" when it does, or:
      "list_unreadable"  rules/consent-wording.md can't be read (rows is None)
      "not_on_list"      no row for that reference
      "before_wording"   they agreed before that wording went into use (the row's date), so it can't be what they saw
      "source_mismatch"  the row says where that wording is used, and the consent came from somewhere else
    and "undated" is True when the row has no date (or one that can't be read), so the date can't be compared.
    A consent with no date of its own is left to the caller ("no_date").
    """
    if rows is None:
        return {"problem": "list_unreadable", "row": None, "undated": False}
    key = str(ref or "").strip()
    row = rows.get(key) or next((r for k, r in rows.items() if k.lower() == key.lower()), None)
    if row is None:
        return {"problem": "not_on_list", "row": None, "undated": False}
    from datetime import date as _date, datetime as _dt
    given = consent_date
    if isinstance(given, _dt):
        given = given.date()
    if not isinstance(given, _date):
        try:
            given = _date.fromisoformat(str(given or "").strip()[:10])
        except ValueError:
            given = None
    since = row.get("date")
    undated = since is None
    if since is not None and given is not None and given < since:
        return {"problem": "before_wording", "row": row, "undated": False}
    if not source_fits(source, str(row.get("used_on") or "")):
        return {"problem": "source_mismatch", "row": row, "undated": undated}
    return {"problem": "", "row": row, "undated": undated}
