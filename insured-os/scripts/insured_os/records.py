"""Read people, leads, consent, opt-outs and the touch log from the data folder.

On-disk formats (also explained for agents in skills/setup/references/data-folder.md):

Frontmatter
    Markdown files may start with a frontmatter block between two lines of
    "---". We read a small, strict subset of YAML:
      key: value            text, number-like text, true/false, null
      key: "quoted value"   double or single quotes keep # and : as text
      key: [a, b, "c d"]    a list on one line
      key:                  followed by lines "  - item": a list of plain items
      # comment             whole-line comments, and " # comment" after a value
    Anything more complex (nested maps) is kept as raw text and left for
    Claude to read; scripts don't need it.

People and policies inside clients/<slug>/household.md
    One fenced block per person, opened with ```person and closed with ```.
    Inside, one "key: value" per line, flat keys only, same value rules as
    above. Consent is flat too, one channel per key group:
      consent_sms: yes             yes | no | revoked (blank means unknown)
      consent_sms_date: 2026-10-01
      consent_sms_source: web form
      consent_sms_wording_ref: CW-2026-01
    The same for call, email and whatsapp. Policies use ```policy blocks the
    same way. Flat keys match the CRM columns, so moving data between the
    household file, the CRM and a spreadsheet is a straight copy.

Leads
    leads/open-leads.csv, columns from docs/06-data-model.md. A lead's
    lead_id is its person_id until it becomes a household member.

Logs (CSV, UTF-8, header row, one line per event, never edited in place)
    logs/consent-log.csv, logs/opt-outs.csv, logs/touch-log.csv and
    logs/compliance-log.csv. Consent and opt-out logs always win over what a
    profile says, because they are the dated record of what the person told us.
    Timestamps are written in UTC with a Z (2026-11-15T14:30:00Z). Older or
    hand-typed lines with no zone are read in the agent's time zone
    (time_zone in agent/profile.md). When that's blank, two zone-less lines
    compare as written, and a zone-less line against one with a zone is
    read the strict way for opt-outs and consent: a grant at the earliest
    moment it could mean, a stop at the latest, so a stop wins any tie and
    Cowork and the agent's own computer always agree.

    Reading is forgiving about how a file was saved (a byte-order mark,
    blank first lines, Excel's Windows-1252 text) but never treats a damaged
    safety log as empty: see read_csv and UnreadableFileError.

Who a line or a record belongs to is worked out in identity.py (decision
D9): phones by their last 10 digits once an extension or a whatsapp:/tel:
prefix is gone, emails by the bare address, and every id a person has (lead
id, household person id, source_lead_id, CRM ids) counts.
"""

import csv
import io
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Union

CHANNELS = ("sms", "call", "email", "whatsapp")
CONSENT_STATUSES = ("yes", "no", "revoked")

# Canonical headers for every CSV the scripts write. Keyed by the path
# inside the data folder.
CSV_HEADERS: Dict[str, List[str]] = {
    "logs/compliance-log.csv": ["timestamp", "item_type", "item_ref", "recipient_state", "checks_run", "result", "reason", "text_sha256", "checked_for"],
    "logs/consent-log.csv": ["timestamp", "person_id", "channel", "action", "source", "wording_ref"],
    "logs/opt-outs.csv": ["timestamp", "person_id", "channel", "keyword_or_text", "processed_at"],
    "logs/touch-log.csv": ["timestamp", "person_id", "channel", "direction", "purpose", "template_id", "approved_by", "compliance_check"],
    "leads/open-leads.csv": ["lead_id", "date_in", "source", "cost", "first_name", "last_name", "phone", "email", "state",
                             "product_interest", "consent_sms", "consent_call", "consent_date", "consent_source",
                             "consent_wording_ref", "dnc_status", "status", "next_step", "next_step_date", "notes"],
    "leads/sources.csv": ["source_id", "name", "type", "cost_per_lead", "vendor_contact", "consent_proof_available", "notes"],
    "money/commissions.csv": ["date", "carrier", "policy_id", "type", "amount", "statement_ref"],
    "money/chargebacks.csv": ["date", "carrier", "policy_id", "amount", "reason"],
    "money/lead-spend.csv": ["date", "source_id", "leads", "amount"],
    "money/expenses.csv": ["date", "category", "vendor", "amount", "note"],
}

PERSON_KEYS = ("person_id", "household_id", "first_name", "last_name", "role", "birthday", "phone", "email",
               "dnc_status", "health_notes")

# ---------------------------------------------------------------- small helpers


def digits(value) -> str:
    """Only the digits of a phone number."""
    return re.sub(r"\D", "", str(value or ""))


def phone_key(value) -> str:
    """Last 10 digits of a phone number, or "" when it isn't one. A scheme
    (whatsapp:, tel:), an extension (x12, ext 2) and punctuation are dropped
    first (identity.phone_key, decision D9)."""
    from . import identity
    return identity.phone_key(value)


def email_key(value) -> str:
    """The bare address, lowercased ("Ana <Ana@Example.com>" -> "ana@example.com"), or ""."""
    from . import identity
    return identity.email_key(value)


def same_phone(a, b) -> bool:
    from . import identity
    ka, kb = identity.phone_keys(a), identity.phone_keys(b)
    return bool(set(ka) & set(kb))


def to_local_naive(dt: datetime) -> datetime:
    """A date-time as local time with no time zone attached.

    Every writer in the data folder records local time without a zone
    (for example 2026-11-15T09:30:00). Some lines carry a zone instead
    (a trailing Z or +00:00). Turning those into local naive time lets
    both kinds be compared without errors and without being hours off.
    Naive values are taken as local already and come back unchanged.
    """
    if dt.tzinfo is None:
        return dt
    try:
        return dt.astimezone().replace(tzinfo=None)
    except (OSError, OverflowError, ValueError):
        # Very old or far-off dates can fail on some systems. UTC is close
        # enough there and still comparable.
        return dt.astimezone(timezone.utc).replace(tzinfo=None)


def parse_timestamp(value) -> Optional[datetime]:
    """Parse an ISO date or date-time into local naive time.

    Times with a zone (Z, +00:00, -05:00) are turned into local time with
    the zone dropped, the same convention every writer uses, so naive and
    zoned values compare correctly. Returns None when the text can't be read.
    """
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            try:
                dt = datetime.fromisoformat(text.replace(" ", "T", 1))
            except ValueError:
                return None
    return to_local_naive(dt)


def _zone(name: str):
    """A tzinfo for an IANA zone name, or None when it can't be loaded
    (no name, a typo, or Windows without the tzdata package)."""
    name = str(name or "").strip()
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo  # Python 3.9+
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001  any failure means "use this computer's zone"
        return None


def agent_zone_name(data_dir) -> str:
    """time_zone from agent/profile.md, or "" when it isn't set or can't be read."""
    try:
        tz = read_agent_profile(data_dir).get("time_zone")
    except Exception:  # noqa: BLE001  a broken profile never stops a safety read
        return ""
    return tz.strip() if isinstance(tz, str) else ""


def to_instant(value, zone=None) -> Optional[datetime]:
    """A log time as an aware UTC date-time, or None when it can't be read.

    Lines with a zone (Z, +00:00, -05:00) are exact. A line with no zone is
    read in `zone` (a tzinfo or an IANA name: the agent's time_zone from
    their profile), else in this computer's zone. Every line Insured OS
    writes now carries a Z, so this only matters for older or hand-typed
    lines, and it keeps two computers in different zones from disagreeing
    about which came first.
    """
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        if text[-1:] in ("Z", "z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            try:
                dt = datetime.fromisoformat(text.replace(" ", "T", 1))
            except ValueError:
                return None
    if dt.tzinfo is None:
        tz = _zone(zone) if isinstance(zone, str) else zone
        try:
            dt = dt.replace(tzinfo=tz) if tz is not None else dt.astimezone()
        except (OSError, OverflowError, ValueError):
            dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.astimezone(timezone.utc)
    except (OSError, OverflowError, ValueError):
        return dt.replace(tzinfo=timezone.utc)


def utc_stamp(dt: Optional[datetime] = None) -> str:
    """A time for a log line: UTC with a Z, to the second (2026-11-15T14:30:00Z)."""
    dt = to_instant(dt) if dt is not None else datetime.now(timezone.utc)
    return dt.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_consent_status(value) -> str:
    v = str(value or "").strip().lower()
    if v in ("yes", "y", "true", "granted", "1"):
        return "yes"
    if v in ("no", "n", "false", "0"):
        return "no"
    if v in ("revoked", "opted_out", "opted out", "opt-out", "optout", "stop"):
        return "revoked"
    return ""


# ---------------------------------------------------------------- YAML subset


def _strip_comment(value: str) -> str:
    """Drop a trailing " # comment" that sits outside quotes."""
    quote = None
    for i, ch in enumerate(value):
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (i == 0 or value[i - 1] in " \t"):
            return value[:i].rstrip()
    return value


def _unquote(value: str) -> str:
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        return v[1:-1]
    return v


def _split_inline_list(inner: str) -> List[str]:
    items, buf, quote = [], [], None
    for ch in inner:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == ",":
            items.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    items.append("".join(buf))
    return [_unquote(i) for i in items if i.strip()]


def parse_scalar(raw: str):
    """One value from the YAML subset: list, quoted text, true/false/null, or text."""
    v = _strip_comment(raw).strip()
    if v.startswith("[") and v.endswith("]"):
        return _split_inline_list(v[1:-1])
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        return v[1:-1]
    low = v.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("null", "~"):
        return None
    return v


_KEY_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_\-]*)\s*:(.*)$")
_MAP_ITEM = re.compile(r"^-\s+[A-Za-z_][A-Za-z0-9_\-]*\s*:(\s|$)")


def parse_key_values(lines: Iterable[str]) -> Dict[str, object]:
    """Parse flat "key: value" lines (the YAML subset). Nested maps are kept as raw text."""
    result: Dict[str, object] = {}
    current_key = None
    raw_nested: List[str] = []

    def close_nested():
        if current_key is not None and raw_nested:
            items = [ln.strip() for ln in raw_nested if ln.strip() and not ln.strip().startswith("#")]
            plain_list = items and all(
                (i == "-" or i.startswith("- ")) and not _MAP_ITEM.match(i) for i in items)
            if plain_list:
                result[current_key] = [parse_scalar(i[1:]) for i in items if i[1:].strip()]
            elif items:
                result[current_key] = "\n".join(raw_nested)

    for line in lines:
        stripped = line.rstrip("\r\n")
        if not stripped.strip() or stripped.lstrip().startswith("#"):
            continue
        if stripped[:1] in (" ", "\t", "-") and current_key is not None:
            raw_nested.append(stripped)
            continue
        m = _KEY_LINE.match(stripped)
        if not m:
            continue
        close_nested()
        raw_nested = []
        key, rest = m.group(1), m.group(2)
        if _strip_comment(rest).strip() == "":
            result[key] = ""
            current_key = key
        else:
            result[key] = parse_scalar(rest)
            current_key = key
    close_nested()
    return result


def split_frontmatter(text: str):
    """Return (frontmatter_lines, body_text). No frontmatter gives ([], text)."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return [], text
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return lines[1:i], "\n".join(lines[i + 1:])
    return [], text


def _decode_lines(data: bytes) -> List[Optional[str]]:
    """Bytes as lines (each with its line ending), UTF-8 first, then
    Windows-1252, line by line. A line neither can read comes back as None."""
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    out: List[Optional[str]] = []
    for line in data.splitlines(True):
        try:
            out.append(line.decode("utf-8"))
        except UnicodeDecodeError:
            try:
                out.append(line.decode("cp1252"))
            except UnicodeDecodeError:
                out.append(None)
    return out


def read_text(path) -> str:
    """A text file as str. UTF-8 (with or without a byte-order mark), else
    Windows-1252 line by line, so one line saved by an older Windows editor
    doesn't spoil the rest. A byte nothing can read becomes a replacement
    character. Use read_household_text for files the safety checks rely on."""
    data = Path(path).read_bytes()
    lines = _decode_lines(data)
    raw = (data[3:] if data.startswith(b"\xef\xbb\xbf") else data).splitlines(True)
    return "".join(t if t is not None else raw[i].decode("utf-8", "replace") for i, t in enumerate(lines))


def read_household_text(path) -> str:
    """A household file as text, or UnreadableFileError (decision D4).

    The file must open (a cloud file that won't download, or a lock, is an
    error, never "no people"). Text is read line by line (UTF-8, then
    Windows-1252). A line that still can't be read is an error when it sits
    in the frontmatter or inside a ```person or ```policy block, because
    that's where consent, do-not-call and phone numbers live; in the free
    notes around them it's replaced and the rest is read.
    """
    p = Path(path)
    rel = "/".join(p.parts[-3:]) if len(p.parts) >= 3 else str(p)
    try:
        data = _read_bytes(p)
    except UnreadableFileError as exc:
        raise UnreadableFileError(p, "I couldn't open %s, so I can't see who's in it or what they agreed to."
                                  % rel, exc.fix) from exc
    lines = _decode_lines(data)
    raw = (data[3:] if data.startswith(b"\xef\xbb\xbf") else data).splitlines(True)
    in_front = bool(lines) and lines[0] is not None and lines[0].strip() == "---"
    in_block = False
    out: List[str] = []
    for i, text in enumerate(lines):
        structural = in_front or in_block
        if text is None:
            if structural or i == 0:
                raise UnreadableFileError(
                    p, "Line %d of %s has characters I can't read, so I can't trust what it says about this "
                       "household." % (i + 1, rel),
                    "Open it in a text editor, retype that line (or ask Claude to), save it as UTF-8, "
                    "and try again.")
            text = raw[i].decode("utf-8", "replace")
        stripped = text.strip()
        if in_front and i > 0 and stripped == "---":
            in_front = False
        elif not in_front:
            if not in_block and _FENCE_OPEN.match(text.rstrip("\r\n")):
                in_block = True
            elif in_block and _FENCE_CLOSE.match(text.rstrip("\r\n")):
                in_block = False
        out.append(text)
    _check_household_shape(out, p, rel)
    return "".join(out)


# A line that tries to open a person or policy block but isn't the ```person
# form the readers understand: ~~~person, ``person, '''person, ```person:,
# ```{person}, and so on.
_LOOSE_FENCE = re.compile(r"^\s*(?:`+|~{3,}|'{3,})\s*\{?\s*\.?(person|policy)\b[^`]*$", re.IGNORECASE)
_PEOPLE_HEADING = re.compile(r"^(#{1,6})\s*people\b", re.IGNORECASE)
_ANY_HEADING = re.compile(r"^(#{1,6})\s+\S")
_PERSON_KEY_LINE = re.compile(
    r"^\s*[-*]?\s*(person_id|household_id|first_name|last_name|phone|email|dnc_status|consent_[a-z_]+)\s*:",
    re.IGNORECASE)
_HOUSEHOLD_FIX = ("Open the file and put each person inside a block that starts with a line of exactly ```person "
                  "and ends with a line of exactly ``` (three backticks), one \"key: value\" per line, the way "
                  "the household template shows. Or ask Claude to fix it. Then try again.")


def _check_household_shape(lines: List[str], p: Path, rel: str) -> None:
    """Raise UnreadableFileError when people in a household file are written in
    a way the readers would skip without a word (decision D4: a person the
    checks can't see would lose their "no" and their do-not-call flag).

    Caught: a ~~~person (or other near-miss) fence, a ```person or ```policy
    block that's never closed or that starts inside another block, person
    lines (person_id:, phone:, consent_sms: ...) in the People section outside
    any block, and a People section with words in it but no ```person block
    that has anything filled in.

    Fine, by decision: a household with no People section at all, or one
    whose People section is empty (blank lines, the template's comment, or
    the template's empty block). That's a household still being set up. It
    has nobody in it, so the checks treat anyone you message from it as not
    on file, which never lets a marketing message through on its own.
    """
    in_front = bool(lines) and lines[0].strip() == "---"
    in_comment = False
    block_kind = None      # kind of the ``` block we're inside, or None
    block_start = 0
    block_filled = False
    people_level = 0       # heading level of the People section we're in, 0 when not in it
    people_line = 0
    people_words = 0       # line number of the first words in the People section outside any block
    filled_people = 0

    def fail(line_no, reason):
        raise UnreadableFileError(p, "Line %d of %s: %s So I can't see who's in this household or what they "
                                     "agreed to, and I won't guess." % (line_no, rel, reason), _HOUSEHOLD_FIX)

    for i, raw in enumerate(lines):
        n = i + 1
        line = raw.rstrip("\r\n")
        s = line.strip()
        if in_front:
            if i > 0 and s == "---":
                in_front = False
            continue
        if block_kind is not None:
            if _FENCE_CLOSE.match(line):
                if block_kind == "person" and block_filled:
                    filled_people += 1
                block_kind = None
                continue
            m = _FENCE_OPEN.match(line)
            if m and m.group(1).lower() in ("person", "policy"):
                fail(n, "a ```%s block starts here, but the block that starts on line %d isn't closed yet."
                     % (m.group(1).lower(), block_start))
            if block_kind == "person" and ":" in s and s.split(":", 1)[1].strip():
                block_filled = True
            continue
        if in_comment:
            if "-->" in s:
                in_comment = False
            continue
        if s.startswith("<!--"):
            in_comment = "-->" not in s[4:]
            continue
        m = _FENCE_OPEN.match(line)
        if m:
            block_kind, block_start, block_filled = m.group(1).lower(), n, False
            continue
        if _FENCE_CLOSE.match(line):
            block_kind, block_start, block_filled = "", n, False  # a plain ``` block: skip what's inside
            continue
        lm = _LOOSE_FENCE.match(line)
        if lm:
            fail(n, "this line looks like the start of a %s, but it's written \"%s\" and I only read blocks "
                    "that start with ```%s." % (lm.group(1).lower(), s[:40], lm.group(1).lower()))
        h = _ANY_HEADING.match(line)
        if h:
            level = len(h.group(1))
            if _PEOPLE_HEADING.match(line):
                people_level, people_line = level, n
            elif people_level and level <= people_level:
                people_level = 0
            continue
        if people_level and s:
            if _PERSON_KEY_LINE.match(s) and s.split(":", 1)[1].strip():
                fail(n, "this person detail (%s) is in the People section but outside a ```person block."
                     % s.split(":", 1)[0].strip().lstrip("-* "))
            people_words = people_words or n
    if block_kind in ("person", "policy"):
        fail(block_start, "the ```%s block that starts here is never closed with a line of ```." % block_kind)
    if people_words and not filled_people:
        fail(people_words, "the People section (line %d) has writing in it, but no ```person block with "
                           "anything filled in." % people_line)


def read_frontmatter(path) -> Dict[str, object]:
    """Frontmatter of a Markdown file as a dict ({} if the file or block is missing)."""
    p = Path(path)
    if not p.is_file():
        return {}
    fm, _body = split_frontmatter(read_text(p))
    return parse_key_values(fm)


_FENCE_OPEN = re.compile(r"^\s*```+\s*([A-Za-z_-]+)\s*$")
_FENCE_CLOSE = re.compile(r"^\s*```+\s*$")


def parse_blocks(text: str, kind: str) -> List[Dict[str, object]]:
    """All fenced blocks of one kind (```person, ```policy) as dicts, in file order."""
    blocks: List[Dict[str, object]] = []
    inside = None
    buf: List[str] = []
    for line in text.splitlines():
        if inside is None:
            m = _FENCE_OPEN.match(line)
            if m:
                inside = m.group(1).lower()
                buf = []
        else:
            if _FENCE_CLOSE.match(line):
                if inside == kind.lower():
                    blocks.append(parse_key_values(buf))
                inside = None
            else:
                buf.append(line)
    return blocks


# ---------------------------------------------------------------- CSV


# The three logs the safety checks can't work without, and the columns each
# one must have for a line to mean anything. Reading one of these never
# treats a damaged file as empty: it raises UnreadableFileError instead, so
# the check blocks and says how to fix it (fail closed).
SAFETY_LOGS: Dict[str, List[str]] = {
    "logs/opt-outs.csv": ["person_id"],
    "logs/consent-log.csv": ["person_id", "channel", "action"],
    "logs/touch-log.csv": ["timestamp", "person_id"],
}

# Free-text columns. Text from the public (a reply, a web form) lands here, so
# a value that starts like a spreadsheet formula gets a leading ' when written.
FREE_TEXT_COLUMNS = frozenset((
    "keyword_or_text", "notes", "note", "reason", "source", "purpose", "first_name", "last_name",
    "product_interest", "next_step", "consent_source", "vendor_contact", "name", "said",
))
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")

# How long to keep trying when Windows reports a file as in use (Excel,
# Google Drive for desktop or antivirus can hold it for a moment).
_BUSY_TRIES = 4
_BUSY_WAIT = 0.25


class UnreadableFileError(Exception):
    """A file in the data folder exists but can't be read safely.

    reason and fix are plain words for the agent. str() gives both.
    """

    def __init__(self, path, reason: str, fix: str):
        self.path = Path(path)
        self.reason = reason
        self.fix = fix
        super().__init__("%s %s" % (reason, fix))


def _rel_name(path: Path) -> str:
    """logs/opt-outs.csv style name for messages (the last two parts)."""
    parts = Path(path).parts
    return "/".join(parts[-2:]) if len(parts) >= 2 else str(path)


def _known_rel(path: Path) -> Optional[str]:
    parts = Path(path).parts
    for rel in CSV_HEADERS:
        rel_parts = tuple(rel.split("/"))
        if tuple(parts[-len(rel_parts):]) == rel_parts:
            return rel
    return None


def _known_header(path: Path) -> Optional[List[str]]:
    rel = _known_rel(path)
    return CSV_HEADERS.get(rel) if rel else None


def safety_log_of(path) -> Optional[str]:
    """"logs/opt-outs.csv" (or consent-log, touch-log) when path is one of the
    safety logs or its .pending.csv overflow file, else None."""
    p = Path(path)
    name = p.name
    if name.endswith(".pending.csv"):
        name = name[:-len(".pending.csv")] + ".csv"
    rel = "%s/%s" % (p.parent.name, name)
    return rel if rel in SAFETY_LOGS else None


def pending_path(path) -> Path:
    """The overflow file for a safety log: logs/touch-log.pending.csv for
    logs/touch-log.csv. Lines go there when the log itself is open in
    another program and can't take a new line. Readers read both."""
    p = Path(path)
    return p.with_name(p.stem + ".pending.csv")


def _locked_fix(rel: str) -> str:
    return ("Close %s in Excel (or any program that has it open) and try again." % rel)


def _decode(data: bytes, path: Path) -> str:
    """Bytes of a CSV as text. UTF-8 first, line by line, then Windows-1252
    (what Excel on Windows saves), so one accented name saved by Excel doesn't
    make the whole file unreadable. A UTF-16 file (Excel's "Unicode text")
    with its byte-order mark is read too. Raises UnreadableFileError when
    nothing fits."""
    rel = _rel_name(path)
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            pass
    elif b"\x00" not in data:
        out = []
        try:
            for line in data.split(b"\n"):
                try:
                    out.append(line.decode("utf-8"))
                except UnicodeDecodeError:
                    out.append(line.decode("cp1252"))
            return "\n".join(out)
        except UnicodeDecodeError:
            pass
    raise UnreadableFileError(
        path, "%s was saved in a format I can't read, so I can't trust what it says." % rel,
        "Open it in Google Sheets or Excel and save it again as \"CSV UTF-8 (Comma delimited)\", "
        "or ask Claude to rewrite it from a copy. Then try again.")


def _blank(line: str) -> bool:
    return not line.strip(" \t\r\n﻿")


def _sniff_delimiter(header_line: str) -> str:
    """Comma, unless the header clearly uses a semicolon (European Excel) or a tab."""
    if "," in header_line:
        return ","
    if ";" in header_line:
        return ";"
    if "\t" in header_line:
        return "\t"
    return ","


def _header_cells(line: str, delimiter: str) -> List[str]:
    cells = next(csv.reader([line.rstrip("\r\n")], delimiter=delimiter), [])
    return [c.strip().lstrip("﻿").strip() for c in cells]


def _read_bytes(p: Path) -> bytes:
    rel = _rel_name(p)
    last: Optional[OSError] = None
    for attempt in range(_BUSY_TRIES if os.name == "nt" else 1):
        try:
            with open(p, "rb") as fh:
                return fh.read()
        except PermissionError as exc:
            last = exc
            time.sleep(_BUSY_WAIT)
        except OSError as exc:
            raise UnreadableFileError(p, "I couldn't open %s (%s)." % (rel, exc.__class__.__name__),
                                      _locked_fix(rel)) from exc
    raise UnreadableFileError(p, "%s is locked by another program, so I can't read it." % rel,
                              _locked_fix(rel)) from last


def _parse_csv_text(text: str, p: Path, required: Optional[List[str]]) -> List[Dict[str, str]]:
    lines = text.splitlines(True)
    start = 0
    while start < len(lines) and _blank(lines[start]):
        start += 1  # blank lines or a lone byte-order mark before the header
    if start >= len(lines):
        return []  # nothing but blanks: an empty file
    body = "".join(lines[start:]).lstrip("﻿")
    delimiter = _sniff_delimiter(lines[start])
    header = _header_cells(lines[start], delimiter)
    rel = _rel_name(p)
    if required:
        lacking = [c for c in required if c not in header]
        if lacking:
            raise UnreadableFileError(
                p, "The first line of %s should list its columns, and it doesn't (%s missing). "
                   "Reading it now could miss an opt-out or a past message." % (rel, ", ".join(lacking)),
                "Put this line back at the very top: %s. Claude can do it for you. Then try again."
                % ",".join(CSV_HEADERS.get(safety_log_of(p) or "", required)))
    try:
        reader = csv.reader(io.StringIO(body, newline=""), delimiter=delimiter)
        next(reader, None)  # the header, read above
        rows: List[Dict[str, str]] = []
        strict = safety_log_of(p) is not None or _known_rel(p) == "logs/compliance-log.csv"
        for cells in reader:
            if strict and any(("\n" in c or "\r" in c) for c in cells):
                # Writers never put a line break inside a log cell, so one here
                # means a quote that was opened and never closed: every line
                # after it would be swallowed into one cell. Never read on.
                first = next(c for c in cells if "\n" in c or "\r" in c)
                idx = body.find(first)
                at = start + body[:idx].count("\n") + 1 if idx >= 0 else None
                raise UnreadableFileError(
                    p, "%s has a quote mark (\") that's opened and never closed%s, so the lines after it "
                       "can't be read and an opt-out or a past message could be missed." % (
                           rel, " on line %d" % at if at else ""),
                    "Open it in a text editor (not Excel), find that line, and take out the stray \" or add the "
                    "closing one. Claude can do it for you. Then try again.")
            if not cells or all(not c.strip() for c in cells):
                continue
            stripped = [c.strip() for c in cells]
            if stripped[:len(header)] == header:
                continue  # a second copy of the header (two files joined, say)
            row = {}
            for i, key in enumerate(header):
                if key not in row:
                    row[key] = cells[i] if i < len(cells) else ""
            rows.append(row)  # cells past the last column are dropped, as csv.DictReader did
        return rows
    except csv.Error as exc:
        raise UnreadableFileError(
            p, "%s has a line I can't read (%s)." % (rel, exc),
            "Open it in Google Sheets or Excel, check the line, and save it again as CSV UTF-8. "
            "Then try again.") from exc


def read_csv(path, required: Optional[List[str]] = None) -> List[Dict[str, str]]:
    """Rows of a CSV file as dicts. A missing file gives [].

    Forgiving about how the file was saved: a byte-order mark, blank lines
    before the header, Windows-1252 text from Excel, a UTF-16 file, a
    semicolon or tab separator, and a repeated header line all read fine.

    Strict where it matters: for the safety logs (opt-outs, consent log,
    touch log) a damaged header, a locked file or text that can't be decoded
    raises UnreadableFileError with plain words and a fix, never "no rows".
    Their .pending.csv overflow file (see append_csv) is read too.
    required adds columns that must be in the header for any other file.
    """
    p = Path(path)
    safety = safety_log_of(p)
    need = list(required or []) + [c for c in SAFETY_LOGS.get(safety or "", []) if c not in (required or [])]
    rows: List[Dict[str, str]] = []
    if p.is_file():
        rows = _parse_csv_text(_decode(_read_bytes(p), p), p, need or None)
    elif p.exists():
        raise UnreadableFileError(p, "%s isn't a file." % _rel_name(p),
                                  "Rename or move whatever is at that spot, then try again.")
    if safety and not p.name.endswith(".pending.csv"):
        extra = pending_path(p)
        if extra.is_file():
            rows.extend(_parse_csv_text(_decode(_read_bytes(extra), extra), extra, need or None))
    return rows


def _defuse(column: str, value: str) -> str:
    """A leading ' on free text that would run as a spreadsheet formula."""
    if column in FREE_TEXT_COLUMNS and value.startswith(_FORMULA_START):
        return "'" + value
    return value


def _head_of_file(p: Path, limit: int = 65536):
    """(header cells, delimiter, ends_with_newline, has_content) for an existing CSV."""
    with open(p, "rb") as fh:
        head = fh.read(limit)
        fh.seek(0, 2)
        size = fh.tell()
        if size:
            fh.seek(-1, 2)
            last = fh.read(1)
        else:
            last = b"\n"
    if size > limit and b"\n" in head:
        head = head[:head.rindex(b"\n") + 1]
    text = _decode(head, p)
    for line in text.splitlines(True):
        if _blank(line):
            continue
        delimiter = _sniff_delimiter(line)
        return _header_cells(line, delimiter), delimiter, last in (b"\n", b"\r"), True
    return None, ",", last in (b"\n", b"\r"), False


def _not_utf8(p: Path) -> bool:
    """True when the file's bytes aren't plain UTF-8 text (UTF-16 from Excel's
    "Unicode Text", or Windows-1252 from an older Excel), so appending UTF-8
    bytes to it would garble the new line or the whole file."""
    with open(p, "rb") as fh:
        data = fh.read()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in data:
        return True
    try:
        data.decode("utf-8")
        return False
    except UnicodeDecodeError:
        return True


def _convert_to_utf8(p: Path) -> None:
    """Rewrite a CSV that isn't UTF-8 as UTF-8, every row kept, in one safe
    write (under the file's lock), so the next line can be added to it.
    Raises UnreadableFileError when it can't be decoded at all."""
    from . import paths
    with paths.file_lock(p):
        data = _read_bytes(p)
        text = _decode(data, p)
        paths.write_text_safely(p, text.lstrip("\ufeff").replace("\r\n", "\n"))


def _append_once(p: Path, row: Dict[str, object], header: Optional[List[str]]) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.is_file() and p.stat().st_size > 0 and _not_utf8(p):
        _convert_to_utf8(p)
    existing_header: Optional[List[str]] = None
    delimiter = ","
    needs_newline = False
    only_blanks = False
    if p.is_file() and p.stat().st_size > 0:
        existing_header, delimiter, ends_nl, has_content = _head_of_file(p)
        needs_newline = not ends_nl
        only_blanks = not has_content
    safety = safety_log_of(p)
    if existing_header is not None and safety:
        # A damaged line (a quote never closed) would swallow the new one:
        # read the whole log the way the checks do, and let append_csv send
        # the line to the overflow file instead when it can't be read.
        _parse_csv_text(_decode(_read_bytes(p), p), p, None)
        lacking = [c for c in SAFETY_LOGS[safety] if c not in existing_header]
        if lacking:
            raise UnreadableFileError(
                p, "The first line of %s should list its columns, and it doesn't (%s missing)."
                   % (_rel_name(p), ", ".join(lacking)),
                "Put this line back at the very top: %s. Claude can do it for you."
                % ",".join(CSV_HEADERS[safety]))
    columns = existing_header or header or _known_header(p) or list(row.keys())
    one_line = bool(safety) or _known_rel(p) == "logs/compliance-log.csv"
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n", delimiter=delimiter)
    if existing_header is None:
        writer.writerow(columns)

    def cell(c):
        v = "" if row.get(c) is None else str(row.get(c))
        if one_line:
            v = " ".join(v.split()) if ("\n" in v or "\r" in v) else v  # a log line is always one line
        return _defuse(c, v)

    writer.writerow([cell(c) for c in columns])
    text = buf.getvalue()
    if only_blanks:
        # Only blank lines or a lone byte-order mark (what Notepad leaves when a
        # file is emptied): start the file over with the header, in place.
        with open(p, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        return
    with open(p, "a", encoding="utf-8", newline="") as fh:
        fh.write(("\n" if needs_newline else "") + text)  # one write, so lines never interleave


def _fold_pending(p: Path, header: Optional[List[str]]) -> int:
    """Move lines from the .pending.csv overflow file into the log itself,
    then empty the overflow file (emptied in place, never deleted). Runs
    before each new line goes into the log, so the overflow file only holds
    lines while the log is locked. Returns how many lines moved. Raises
    PermissionError when the log is still locked (nothing moves then)."""
    extra = pending_path(p)
    try:
        if not extra.is_file() or extra.stat().st_size == 0:
            return 0
    except OSError:
        return 0
    from . import paths
    with paths.file_lock(extra):
        try:
            rows = _parse_csv_text(_decode(_read_bytes(extra), extra), extra,
                                   SAFETY_LOGS.get(safety_log_of(p) or "") or None)
        except UnreadableFileError:
            return 0  # leave a damaged overflow file alone; readers still flag it
        for r in rows:
            _append_once(p, {k: v for k, v in r.items()}, header)
        with open(extra, "w", encoding="utf-8", newline=""):
            pass
        return len(rows)


def append_csv(path, row: Dict[str, object], header: Optional[List[str]] = None) -> Path:
    """Add one row to a CSV, creating the file and its header if missing.

    Columns follow the file's existing header. Keys the header doesn't have
    are dropped; missing ones are written blank. A new file uses `header`,
    else the known header for that log, else the row's own keys. Blank
    lines or a byte-order mark before the header are skipped, and a second
    header is never written into a file that has one.

    Free-text values that start like a formula (=, +, -, @) get a leading '
    so a spreadsheet shows them as text.

    Safety logs (opt-outs, consent log, touch log): when the file is locked by
    another program (Excel on Windows) or its header is damaged, the line goes
    to the .pending.csv file next to it instead, which every reader also
    reads, so the line is never lost. The next write that gets into the log
    moves those lines into it first and empties the .pending.csv file.
    Returns the path actually written.
    """
    p = Path(path)
    from . import backup, paths
    snapshot = backup.snapshot_target(p)
    if snapshot is not None:
        with paths.file_lock(snapshot[0] / "settings.json"):
            backup.snapshot_before(p)
            return _append_csv(p, row, header)
    return _append_csv(p, row, header)


def _append_csv(p, row, header):
    tries = _BUSY_TRIES if os.name == "nt" else 1
    last_exc: Optional[Exception] = None
    fold = bool(safety_log_of(p)) and not p.name.endswith(".pending.csv")
    for attempt in range(tries):
        try:
            if fold:
                _fold_pending(p, header)
            _append_once(p, row, header)
            return p
        except PermissionError as exc:
            last_exc = exc
            if attempt + 1 < tries:
                time.sleep(_BUSY_WAIT)
        except UnreadableFileError as exc:
            last_exc = exc
            break
    if safety_log_of(p) and not p.name.endswith(".pending.csv"):
        extra = pending_path(p)
        _append_once(extra, row, header or _known_header(p))
        return extra
    if isinstance(last_exc, Exception):
        raise last_exc
    raise OSError("couldn't write %s" % p)  # pragma: no cover


# ---------------------------------------------------------------- people


def _consent_from_flat(raw: Dict[str, object], channel: str) -> Dict[str, str]:
    entry = {
        "status": normalize_consent_status(raw.get("consent_" + channel)),
        "date": str(raw.get("consent_%s_date" % channel) or ""),
        "source": str(raw.get("consent_%s_source" % channel) or ""),
        "wording_ref": str(raw.get("consent_%s_wording_ref" % channel) or ""),
    }
    # The number a yes for texts, calls or WhatsApp was given for (consent_<channel>_phone). Older records have none.
    if str(raw.get("consent_%s_phone" % channel) or "").strip():
        entry["phone"] = str(raw.get("consent_%s_phone" % channel)).strip()
    return entry


def _as_list(value) -> List[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if value is None:
        return []
    return [p.strip() for p in str(value).split(",") if p.strip()]


def _person_from_block(raw: Dict[str, object], household: Dict[str, object], slug: str) -> Dict[str, object]:
    person: Dict[str, object] = {k: ("" if raw.get(k) is None else raw.get(k)) for k in PERSON_KEYS}
    for k in PERSON_KEYS:
        if isinstance(person[k], bool):
            person[k] = str(person[k]).lower()
    person["role"] = _as_list(raw.get("role"))
    if not person["household_id"]:
        person["household_id"] = str(household.get("household_id") or "")
    person["consent"] = {ch: _consent_from_flat(raw, ch) for ch in CHANNELS}
    person["dnc_status"] = str(raw.get("dnc_status") or "").strip().lower()
    person["state"] = str(raw.get("state") or household.get("state") or "").strip().upper()
    person["last_purchase_date"] = str(raw.get("last_purchase_date") or "")
    person["last_inquiry_date"] = str(raw.get("last_inquiry_date") or "")
    person["source"] = "household"
    person["household_slug"] = slug
    person["status"] = ""
    # Keep any extra keys the agent added, without overwriting the shape above.
    for k, v in raw.items():
        if k not in person and not k.startswith("consent_"):
            person[k] = v
    return person


def _person_from_lead(row: Dict[str, str]) -> Dict[str, object]:
    def consent(status_key):
        return {
            "status": normalize_consent_status(row.get(status_key)),
            "date": row.get("consent_date", "") or "",
            "source": row.get("consent_source", "") or "",
            "wording_ref": row.get("consent_wording_ref", "") or "",
        }

    blank = {"status": "", "date": "", "source": "", "wording_ref": ""}
    status = (row.get("status") or "").strip().lower()
    return {
        "person_id": (row.get("lead_id") or "").strip(),
        "household_id": "",
        "first_name": row.get("first_name", "") or "",
        "last_name": row.get("last_name", "") or "",
        "role": ["prospect"],
        "birthday": "",
        "phone": row.get("phone", "") or "",
        "email": row.get("email", "") or "",
        "consent": {"sms": consent("consent_sms"), "call": consent("consent_call"),
                    "email": dict(blank), "whatsapp": dict(blank)},
        "dnc_status": (row.get("dnc_status") or "").strip().lower(),
        "health_notes": "",
        "state": (row.get("state") or "").strip().upper(),
        "last_purchase_date": "",
        "last_inquiry_date": row.get("date_in", "") or "",
        "source": "lead",
        "household_slug": "",
        "status": status,
    }


def iter_household_people(data_dir) -> List[Dict[str, object]]:
    """Every person in clients/*/household.md, in folder name order.

    A household file that's there but can't be read raises
    UnreadableFileError (decision D4): skipping it would make that person's
    do-not-call flag and "no" consent vanish."""
    out: List[Dict[str, object]] = []
    clients = Path(data_dir) / "clients"
    if not clients.is_dir():
        return out
    for hh_file in sorted(clients.glob("*/household.md")):
        text = read_household_text(hh_file)
        fm, body = split_frontmatter(text)
        household = parse_key_values(fm)
        for raw in parse_blocks(body, "person"):
            if not any(str(v).strip() for v in raw.values() if v is not None and v != []):
                continue  # an empty block copied from the template
            out.append(_person_from_block(raw, household, hh_file.parent.name))
    return out


MAIN_LEADS_FILE = "leads/open-leads.csv"


def lead_files(data_dir) -> List[Path]:
    """Every lead list in the data folder: leads/open-leads.csv first, then
    every other leads/*.csv by name except sources.csv (leads/referrals.csv,
    an event list; sources.csv is the lead source list, not a lead list). The
    same files names_on_file reads, so a lead the humanizer knows by name is
    one the check can find by id. Hidden files (a temp or backup copy) are
    left out. open-leads.csv is always listed, there or not."""
    root = Path(data_dir)
    out = [root / MAIN_LEADS_FILE]
    folder = root / "leads"
    if folder.is_dir():
        for f in sorted(folder.glob("*.csv")):
            if f.name not in ("open-leads.csv", "sources.csv") and not f.name.startswith(".") and f.is_file():
                out.append(f)
    return out


def lead_file_of(data_dir, lead_id) -> str:
    """The lead list (folder-relative, like "leads/referrals.csv") holding
    this lead_id: the first one in lead_files order. leads/open-leads.csv
    when no list has it. A list that can't be read is skipped here; the
    readers raise for it."""
    lead_id = str(lead_id or "").strip()
    root = Path(data_dir)
    if lead_id:
        for f in lead_files(root):
            try:
                rows = read_csv(f)
            except UnreadableFileError:
                continue
            if any((r.get("lead_id") or "").strip() == lead_id for r in rows):
                return "leads/" + f.name
    return MAIN_LEADS_FILE


def iter_lead_people(data_dir) -> List[Dict[str, object]]:
    """Every lead row from every lead list (lead_files order: open-leads.csv first)."""
    return [_person_from_lead(r) for f in lead_files(data_dir) for r in read_csv(f)]


def _matches(person: Dict[str, object], person_id=None, phone=None, email=None) -> bool:
    if person_id and str(person.get("person_id", "")).strip() == str(person_id).strip():
        return True
    if phone and same_phone(person.get("phone"), phone):
        return True
    if email and email_key(email) and email_key(person.get("email")) == email_key(email):
        return True
    return False


def get_person(data_dir, person_id=None, phone=None, email=None) -> Optional[Dict[str, object]]:
    """Find one person by id, phone or email (identity.resolve, decision D9).

    Returns the Person shape from docs/06-data-model.md plus state,
    last_purchase_date, last_inquiry_date, source ("household", "lead" or
    "crm"), household_slug, status, file, and the identity lists ids, phones,
    emails, states and linked_records. When the person has more than one
    record (a lead who became a client, a CRM row), the stricter consent,
    do-not-call and status values are written in (decision D11). An id match
    wins over a phone or email match. None when nobody matches.
    Raises UnreadableFileError when a household, lead or CRM file can't be read.
    """
    if not (person_id or phone or email):
        return None
    from . import identity
    found = identity.resolve(data_dir, person_id=person_id, phone=phone, email=email)
    return found.record if found.found else None


def person_for(data_dir, person=None, person_id=None, phone=None, email=None):
    """An identity.Person for whatever the caller has: a Person, a dict from
    get_person (or any dict with person_id, phone, email), an id string, or
    the identifiers themselves. When the identifiers point at different
    people, the other people's keys are added too (the stricter reading)."""
    from . import identity
    if isinstance(person, identity.Person):
        return person
    if isinstance(person, dict):
        person_id = str(person.get("person_id") or "").strip() or person_id
        phone = person.get("phone") or phone
        email = person.get("email") or email
    elif isinstance(person, str) and person.strip():
        person_id = person_id or person.strip()
    p = identity.resolve(data_dir, person_id=person_id, phone=phone, email=email)
    if isinstance(person, dict):
        for k in person.get("ids") or []:
            if k and k not in p.ids:
                p.ids.append(k)
    for other in p.others:
        for k in other.ids:
            if k not in p.ids:
                p.ids.append(k)
        p.phones.extend(k for k in other.phones if k not in p.phones)
        p.emails.extend(k for k in other.emails if k not in p.emails)
    return p


# ---------------------------------------------------------------- consent and opt-outs


def _log_row_is_person(row_value: str, person, person_id=None, phone=None, email=None) -> bool:
    """Does the person_id cell of a log line point at this person?

    The cell normally holds a person_id. When the person wasn't known yet it
    may hold the phone number or email instead, so those match too, in any
    format. person may be an identity.Person (every id they're known by
    counts) or a records dict.
    """
    from . import identity
    cell = (row_value or "").strip()
    if not cell:
        return False
    if isinstance(person, identity.Person):
        return person.matches_cell(cell)
    ids = {str(x).strip() for x in (person_id, (person or {}).get("person_id")) if x and str(x).strip()}
    ids.update(str(x).strip() for x in (person or {}).get("ids") or [] if str(x).strip())
    if cell in ids:
        return True
    phones = set()
    for x in (phone, (person or {}).get("phone")):
        phones.update(identity.phone_keys(x))
    phones.update((person or {}).get("phones") or [])
    if phones and set(identity.phone_keys(cell)) & phones:
        return True
    emails = set()
    for x in (email, (person or {}).get("email")):
        emails.update(identity.email_keys(x))
    emails.update((person or {}).get("emails") or [])
    if emails and set(identity.email_keys(cell)) & emails:
        return True
    return False


_EARLIEST = datetime.min.replace(tzinfo=timezone.utc)
_LATEST = datetime.max.replace(tzinfo=timezone.utc)
# The widest spread of real time zones. A time written with no zone, when
# the agent's zone isn't known, could mean any moment in this window.
_ZONE_EAST = timezone(timedelta(hours=14))
_ZONE_WEST = timezone(timedelta(hours=-12))

STOP_CHANNELS_ALL_MARKETING = ("sms", "call", "whatsapp")


class _Event:
    """One dated fact from the logs or records: a grant or a stop."""

    __slots__ = ("kind", "src", "channel", "exact", "naive", "order", "row", "file", "text")

    def __init__(self, kind, src, channel, when, order, row, file, text=""):
        self.kind = kind          # "grant" or "stop"
        self.src = src            # "consent-log", "opt-out", "status", "profile"
        self.channel = channel
        self.exact = None         # aware UTC, when the time's zone is known
        self.naive = None         # a time written with no zone, zone unknown
        if isinstance(when, datetime):
            if when.tzinfo is None:
                self.naive = when
            else:
                self.exact = when.astimezone(timezone.utc)
        self.order = order
        self.row = row
        self.file = file
        self.text = text

    @property
    def undated(self) -> bool:
        return self.exact is None and self.naive is None

    def lo(self) -> datetime:
        if self.exact is not None:
            return self.exact
        if self.naive is not None:
            return self.naive.replace(tzinfo=_ZONE_EAST).astimezone(timezone.utc)
        return _EARLIEST

    def hi(self) -> datetime:
        if self.exact is not None:
            return self.exact
        if self.naive is not None:
            return self.naive.replace(tzinfo=_ZONE_WEST).astimezone(timezone.utc)
        return _LATEST

    def sort_key(self):
        """For "the latest grant": the time as this computer would read it."""
        if self.exact is not None:
            t = self.exact
        elif self.naive is not None:
            try:
                t = self.naive.astimezone().astimezone(timezone.utc)
            except (OSError, OverflowError, ValueError):
                t = self.naive.replace(tzinfo=timezone.utc)
        else:
            t = _EARLIEST if self.kind == "grant" else _LATEST
        return (t, 0 if self.kind == "grant" else 1, self.order)

    def stamp(self) -> str:
        if self.exact is not None and self.exact not in (_EARLIEST, _LATEST):
            return self.exact.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
        if self.naive is not None:
            return self.naive.replace(microsecond=0).isoformat()
        return ""


def _after(grant: "_Event", stop: "_Event") -> bool:
    """Is this grant certainly later than this stop? A tie, an undated line,
    or a zone-less time that could fall either side all say no: the stop wins."""
    if grant.undated or stop.undated:
        return False
    if grant.naive is not None and stop.naive is not None:
        return grant.naive > stop.naive
    return grant.lo() > stop.hi()


def _read_when(value, zone):
    """A log time: aware UTC when the zone is known (on the line, or the
    agent's time_zone), a naive datetime when it isn't, None when unreadable."""
    text = str(value or "").strip()
    if not text:
        return None
    if text[-1:] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        try:
            dt = datetime.fromisoformat(text.replace(" ", "T", 1))
        except ValueError:
            return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc)
    if zone is not None:
        try:
            return dt.replace(tzinfo=zone).astimezone(timezone.utc)
        except (OSError, OverflowError, ValueError):
            return dt.replace(tzinfo=timezone.utc)
    return dt


def _timeline(data_dir, who, zone=None, from_records: bool = True) -> List["_Event"]:
    """Every grant and stop for this person, from the consent log, the
    opt-out list (with their .pending.csv overflow files) and their records.

    who: an identity.Person. from_records=False leaves out what their
    records say (status, consent fields): only the dated log lines. Raises
    UnreadableFileError when a log can't be read.
    """
    data_dir = Path(data_dir)
    if zone is None:
        zone = _zone(agent_zone_name(data_dir))
    events: List[_Event] = []
    order = 0
    for row in read_csv(data_dir / "logs" / "consent-log.csv"):
        order += 1
        if not _log_row_is_person(row.get("person_id", ""), who):
            continue
        ch = (row.get("channel") or "").strip().lower() or "all"
        action = (row.get("action") or "").strip().lower()
        if action in ("granted", "grant", "yes", "opt_in", "opted_in", "start"):
            if ch == "all":
                continue  # consent is given per channel, never for "all"
            kind = "grant"
        elif action in ("revoked", "revoke", "no", "opted_out", "opt_out", "stop"):
            kind = "stop"
        else:
            continue
        events.append(_Event(kind, "consent-log", ch, _read_when(row.get("timestamp"), zone), order, row,
                             "logs/consent-log.csv", (row.get("source") or "").strip()))
    for row in read_csv(data_dir / "logs" / "opt-outs.csv"):
        order += 1
        if not _log_row_is_person(row.get("person_id", ""), who):
            continue
        ch = (row.get("channel") or "").strip().lower() or "all"
        events.append(_Event("stop", "opt-out", ch, _read_when(row.get("timestamp"), zone), order, row,
                             "logs/opt-outs.csv", (row.get("keyword_or_text") or "").strip()))
    # Records: a lead or CRM status of opted_out stops what the dated stops
    # in the logs stopped (a STOP to a text that set the status reads as a
    # stop on texts, not "don't contact me at all"); with no dated stop that
    # could have set it (an email unsubscribe never does), it stops every
    # channel. A consent of "revoked" stops that channel. They have no time
    # of their own, so they date from the latest stop in the logs (a later
    # grant can lift them); with no stop in the logs, nothing lifts them.
    stops = [e for e in events if e.kind == "stop" and not e.undated]
    latest_stop = max(stops, key=lambda e: e.hi()) if stops else None
    if not from_records:
        return events
    if who is not None and getattr(who, "found", False):
        def dated(src, ch, text, date_text=""):
            order_ = len(events) + 1000
            when = None
            if date_text:
                when = _read_when(date_text if "T" in date_text else date_text + "T23:59:59", zone)
            if when is None and latest_stop is not None:
                when = latest_stop.exact if latest_stop.exact is not None else latest_stop.naive
            events.append(_Event("stop", src, ch, when, order_, {}, "", text))
        if who.status == "opted_out":
            status_channels: List[str] = []
            for e in stops:
                c = stop_channel_name(e.channel)
                if c != "email" and c not in status_channels:
                    status_channels.append(c)
            if not status_channels or "all" in status_channels:
                status_channels = ["all"]
            for c in status_channels:
                dated("status", c, "status opted_out on their record")
        for ch, c in (who.consent or {}).items():
            if c.get("status") == "revoked":
                dated("profile", ch, "consent revoked on their record (%s)" % (c.get("file") or "record"),
                      str(c.get("date") or "").strip())
    return events


# Other names a stop line or an item may use for a channel we track. "mail" is
# not here on purpose: on an opt-out line it usually means letters ("no more
# letters"), so it's read as a channel we don't track, which is the stricter
# reading (it stops marketing everywhere, email included).
STOP_CHANNEL_ALIASES = {
    "text": "sms", "texts": "sms", "mms": "sms", "sms": "sms",
    "phone": "call", "phone_call": "call", "calls": "call", "call": "call",
    "voicemail": "call", "rvm": "call", "ringless_voicemail": "call",
    "e-mail": "email", "emails": "email", "email": "email",
    "whatsapp": "whatsapp",
}


def stop_channel_name(channel) -> str:
    """The channel name used for opt-out rules: sms, call, email, whatsapp,
    all (blank counts as all), or the name as written (lowercased) for a
    channel we don't track."""
    c = str(channel or "").strip().lower()
    if not c or c == "all":
        return "all"
    return STOP_CHANNEL_ALIASES.get(c, c)


def stop_effect(stop_channel, channel) -> str:
    """What a stop on stop_channel does to a message on channel (decision D10):
    "all" (every message there, service included), "marketing", or "".

    The one rule for the records, the system check and the compliance engine:
      - a stop on all (or blank) stops every message on every channel;
      - a stop on a channel stops every message on that same channel, except
        an email unsubscribe, which stops email marketing only (CAN-SPAM);
      - a stop on texts, WhatsApp or calls also stops marketing everywhere;
      - an email unsubscribe stops nothing on other channels;
      - a stop on a channel we don't track ("linkedin", "mail" for letters)
        stops marketing on every channel. We can't tell what they meant, so
        the stricter reading wins.
    """
    stop_channel, channel = stop_channel_name(stop_channel), stop_channel_name(channel)
    if stop_channel == "all":
        return "all"
    if stop_channel == channel:
        return "marketing" if channel == "email" else "all"
    if stop_channel == "email":
        return ""
    return "marketing"


_effect = stop_effect  # older name, kept for callers inside this file


_CHANNEL_WORDS = {"all": "every channel", "sms": "texts", "call": "calls", "email": "email",
                  "whatsapp": "WhatsApp"}


def opt_out_status(data_dir, channel: str, person=None, person_id=None, phone=None, email=None,
                   zone=None, logs_only: bool = False) -> Dict[str, object]:
    """Where this person stands on one channel after every opt-out and consent line (decision D10).

    Returns {"channel", "all_messages", "marketing", "by", "reopened", "note"}:
      all_messages  every message on this channel is stopped, service included
      marketing     marketing and sales on this channel are stopped
      by            the stop that decides: {"kind", "channel", "time", "file", "text"}, or None
      reopened      a later "granted" line on this channel that lifted a stop, or None
      note          plain words for the agent
    Rules: a stop on "all" stops every message everywhere. A lead or CRM
    status opted_out stops what the dated stops in the logs stopped, or
    everything when there's no dated stop that could have set it. A stop on texts, WhatsApp or calls stops every
    message on that channel and all marketing on every channel. An email
    unsubscribe stops email marketing only. A "granted" line on a channel,
    dated after a stop, reopens that channel only. logs_only=True reads the
    dated log lines only, not what their records say (status, consent fields).
    """
    ch = stop_channel_name(channel)
    who = person_for(data_dir, person, person_id=person_id, phone=phone, email=email)
    events = _timeline(data_dir, who, zone, from_records=not logs_only)
    grants = [e for e in events if e.kind == "grant" and stop_channel_name(e.channel) == ch]
    standing, lifted = [], []
    for s in (e for e in events if e.kind == "stop"):
        eff = _effect(s.channel, ch)
        if not eff:
            continue
        later = [g for g in grants if _after(g, s)]
        if later:
            lifted.append((s, max(later, key=lambda g: g.sort_key())))
        else:
            standing.append((s, eff))
    all_msgs = any(eff == "all" for _s, eff in standing)
    # Owner decision 2026-11-22 (N6, narrowed by the coordinator): a stop whose own words name this channel as the
    # one to use instead ("not to call him anymore, email is better for him") leaves the channel open only for
    # what the person asked for there (the quote, the form). The sales and marketing ban stays; preferred_open
    # says every standing stop here is that kind, so a check for the thing they asked for can let it through.
    # A consent-log "revoked" line has no words; it shares the words of the opt-out line written with it.
    said_at = {}
    for e in events:
        if e.kind == "stop" and e.src == "opt-out" and getattr(e, "text", ""):
            said_at[(stop_channel_name(e.channel), e.stamp())] = e.text

    def _words_of(ev):
        if ev.src == "opt-out":
            return getattr(ev, "text", "") or ""
        return said_at.get((stop_channel_name(ev.channel), ev.stamp()), "")

    preferred_open = bool(standing) and not all_msgs and all(
        eff == "marketing" and stop_channel_name(s.channel) not in (ch, "all") and _words_of(s)
        and ch in preferred_channels(_words_of(s)) for s, eff in standing)
    marketing = bool(standing)
    by = None
    if standing:
        pick = [x for x in standing if x[1] == "all"] or standing
        s = max(pick, key=lambda x: x[0].sort_key())[0]
        by = {"kind": s.src if s.src in ("status", "profile") else ("opt_out" if s.src == "opt-out" else "revoked"),
              "channel": s.channel, "time": s.stamp(), "file": s.file, "text": s.text}
    reopened = None
    if lifted:
        g = max((g for _s, g in lifted), key=lambda g: g.sort_key())
        reopened = {"channel": ch, "time": g.stamp(), "source": (g.row.get("source") or "").strip(),
                    "wording_ref": (g.row.get("wording_ref") or "").strip()}
    word = _CHANNEL_WORDS.get(ch, ch)
    if all_msgs:
        note = "They opted out of %s, so nothing goes to them there, not even a service message." % (
            _CHANNEL_WORDS.get(by["channel"], by["channel"]) if by["channel"] != ch or ch == "all" else word)
        if by["channel"] != ch:
            note = "They opted out of %s, so nothing goes to them on %s, not even a service message." % (
                _CHANNEL_WORDS.get(by["channel"], by["channel"]), word)
    elif marketing:
        note = ("They opted out of %s, so no marketing or sales %s goes to them. A service message to a client "
                "on %s can still go." % (_CHANNEL_WORDS.get(by["channel"], by["channel"]),
                                         "email" if ch == "email" else "message on " + word, word))
    elif reopened:
        note = "They opted out before, then gave new consent for %s, so %s is open again." % (word, word)
    else:
        note = ""
    return {"channel": ch, "all_messages": all_msgs, "marketing": marketing, "by": by, "reopened": reopened,
            "note": note, "preferred_open": preferred_open}


def _event_day(ev: "_Event", zone) -> str:
    """The day a logged grant or stop happened on, in the agent's time zone (wave 1 review finding 20): a
    yes at 8:14 pm Eastern on the 10th is the 10th, not the UTC 11th. A time written with no zone keeps its
    own day."""
    if ev.exact is not None:
        return _agent_day(ev.exact, zone)
    if ev.naive is not None:
        return ev.naive.strftime("%Y-%m-%d")
    return ev.stamp()[:10]


def agent_today(data_dir, now=None) -> date:
    """Today in the agent's time zone (their profile's time_zone, else this computer's). now: an aware
    datetime or ISO text to stand in for the clock."""
    zone = _zone(agent_zone_name(data_dir)) if data_dir else None
    moment = parse_now(now, zone) if now is not None else None
    moment = moment or datetime.now(timezone.utc)
    try:
        return (moment.astimezone(zone) if zone is not None else moment.astimezone()).date()
    except (OSError, OverflowError, ValueError):
        return moment.date()


def consent_for(data_dir, person, channel: str) -> Dict[str, str]:
    """Consent for one channel: status, date, source, wording_ref, and from.

    `person` is a dict from get_person(), an identity.Person or a person_id.
    A standing opt-out or revoke on this channel (or "all") makes it
    "revoked"; else the latest "granted" line on this channel makes it "yes";
    else what their records say (the stricter record wins, decision D11).
    status is "" when we know nothing. from is "consent-log", "opt-out",
    "profile" or "none".
    """
    channel = (channel or "").strip().lower()
    who = person_for(data_dir, person)
    from . import identity

    result = {"status": "", "date": "", "source": "", "wording_ref": "", "phone": "", "from": "none"}
    pin = ""
    if who.found:
        prof = who.consent.get(channel) or {}
        pin = str(prof.get("phone") or "")
        if prof.get("status"):
            result.update({k: str(prof.get(k) or "") for k in ("status", "date", "source", "wording_ref", "phone")})
            result["from"] = "profile"
    zone = _zone(agent_zone_name(data_dir))
    events = _timeline(data_dir, who, zone)
    grants = [e for e in events if e.kind == "grant" and e.channel == channel]
    stops = [e for e in events if e.kind == "stop" and e.channel in (channel, "all")]
    standing = [s for s in stops if not any(_after(g, s) for g in grants)]
    if standing:
        s = max(standing, key=lambda e: e.sort_key())
        if s.src == "opt-out":
            result = {"status": "revoked", "date": _event_day(s, zone), "source": s.text, "wording_ref": "",
                      "from": "opt-out"}
        elif s.src == "consent-log":
            result = {"status": "revoked", "date": _event_day(s, zone), "source": s.text,
                      "wording_ref": (s.row.get("wording_ref") or "").strip(), "from": "consent-log"}
        else:
            result.update({"status": "revoked", "from": "profile"})
    elif grants:
        g = max(grants, key=lambda e: e.sort_key())
        cell = (g.row.get("person_id") or "").strip()
        result = {"status": "yes", "date": _event_day(g, zone),
                  "source": (g.row.get("source") or "").strip(),
                  "wording_ref": (g.row.get("wording_ref") or "").strip(),
                  # A yes logged under a phone number is for that number; one under an id, for the number pinned
                  # on that record (a household block's consent_<channel>_phone, a lead row's own phone).
                  "phone": identity.phone_key(cell) if identity.phone_keys(cell) else (
                      ((getattr(who, "pins", None) or {}).get(cell) or {}).get(channel) or pin),
                  "from": "consent-log"}
    return result


SERVICE_PURPOSES = frozenset(("service", "reminder", "transactional", "claim", "policy_service"))


def is_opted_out(data_dir, person_id=None, phone=None, email=None, channel: Optional[str] = None,
                 purpose: Optional[str] = None) -> bool:
    """True if this person has opted out.

    With no channel: any standing stop on any channel counts (the strict
    answer). With a channel: True when marketing on that channel is stopped
    (see opt_out_status); with purpose "service" or "reminder" too, only
    when every message on that channel is stopped (decision D10). A later
    "granted" line on a channel reopens that channel.
    """
    if not (person_id or phone or email):
        return False
    who = person_for(data_dir, None, person_id=person_id, phone=phone, email=email)
    zone = _zone(agent_zone_name(data_dir))
    if channel:
        st = opt_out_status(data_dir, channel, who, zone=zone)
        if purpose and str(purpose).strip().lower() in SERVICE_PURPOSES:
            return bool(st["all_messages"])
        return bool(st["marketing"])
    for ch in CHANNELS:
        if opt_out_status(data_dir, ch, who, zone=zone)["marketing"]:
            return True
    # An opt-out on a channel we don't track by name ("linkedin", "mail").
    for row in read_csv(Path(data_dir) / "logs" / "opt-outs.csv"):
        ch = (row.get("channel") or "").strip().lower() or "all"
        if ch in CHANNELS or ch == "all":
            continue
        if _log_row_is_person(row.get("person_id", ""), who):
            return True
    return False


# ---------------------------------------------------------------- touches


def read_touch_log(data_dir) -> List[Dict[str, str]]:
    """Every line of logs/touch-log.csv and its overflow file
    logs/touch-log.pending.csv (where lines go while Excel has the log open).
    A missing log is []; a locked or damaged one raises UnreadableFileError."""
    return read_csv(Path(data_dir) / "logs" / "touch-log.csv")


def touches_for(data_dir, person=None, keys=None, since=None, until=None, channels=None, purposes=None,
                direction: Optional[str] = "out", purpose_ok=None):
    """Touches to one person as [(aware UTC time, row)], oldest first.

    person: an identity.Person, a dict from get_person, or an id; or keys: a
    list of ids, phones and emails. since is exclusive, until inclusive.
    channels and purposes: which count (None counts all). purpose_ok: a test
    on each line's purpose instead. direction "out" counts outgoing lines and
    lines with none; None counts both ways. A line's time is its
    scheduled_for (or send_at) cell when the file has one filled in, else its
    timestamp. Zone-less times are read in the agent's time_zone, else this
    computer's zone. Reads both the log and its overflow file; a log that
    can't be read raises UnreadableFileError (never zero touches).
    """
    from . import identity
    if person is not None or not keys:
        who = person_for(data_dir, person)
    else:
        who = identity.Person()
    for k in keys or []:
        k = str(k or "").strip()
        if not k:
            continue
        pk, ek = identity.phone_keys(k), identity.email_keys(k)
        if pk:
            who.phones.extend(x for x in pk if x not in who.phones)
        elif ek:
            who.emails.extend(x for x in ek if x not in who.emails)
        elif k not in who.ids:
            who.ids.append(k)
    zone = _zone(agent_zone_name(data_dir))
    since_dt = to_instant(since, zone) if since is not None else None
    until_dt = to_instant(until, zone) if until is not None else None
    chans = {str(c).strip().lower() for c in channels or [] if str(c).strip()}
    purps = {str(p).strip().lower() for p in purposes or [] if str(p).strip()}
    out = []
    for row in read_touch_log(data_dir):
        if not who.matches_cell(row.get("person_id", "")):
            continue
        if chans and "any" not in chans and (row.get("channel") or "").strip().lower() not in chans:
            continue
        pu = (row.get("purpose") or "").strip().lower()
        if purps and "any" not in purps and pu not in purps:
            continue
        if purpose_ok is not None and not purpose_ok(pu):
            continue
        if direction:
            d = (row.get("direction") or "").strip().lower()
            if d and d != direction.lower():
                continue
        when = (row.get("scheduled_for") or row.get("send_at") or "").strip() or row.get("timestamp")
        ts = to_instant(when, zone)
        if ts is None:
            continue
        if since_dt is not None and ts <= since_dt:
            continue
        if until_dt is not None and ts > until_dt:
            continue
        out.append((ts, row))
    out.sort(key=lambda x: x[0])
    return out


def count_touches(data_dir, person_id, channel: Optional[str], purpose: Optional[str], since: datetime,
                  direction: Optional[str] = "out") -> int:
    """How many touches in the touch log (and its overflow file) match, at or after `since`.

    channel or purpose None (or "any") counts every value. direction "out"
    (the default) counts outgoing touches and lines with no direction;
    None counts both ways. person_id may also be a phone number or email.
    """
    since_dt = to_instant(since)
    if since_dt is None:
        raise ValueError("since must be a datetime or an ISO date-time")
    from . import identity
    if identity.phone_keys(person_id) or identity.email_keys(person_id):
        found = touches_for(data_dir, keys=[person_id], channels=[channel] if channel else None,
                            purposes=[purpose] if purpose else None, direction=direction)
    else:
        found = touches_for(data_dir, person=person_id, channels=[channel] if channel else None,
                            purposes=[purpose] if purpose else None, direction=direction)
    return sum(1 for ts, _row in found if ts >= since_dt)


# ---------------------------------------------------------------- agent files


def read_agent_profile(data_dir) -> Dict[str, object]:
    """Frontmatter of agent/profile.md (flat fields only)."""
    return read_frontmatter(Path(data_dir) / "agent" / "profile.md")


def read_compliance_profile(data_dir) -> Dict[str, object]:
    """Frontmatter of rules/compliance-profile.md (flat fields only)."""
    return read_frontmatter(Path(data_dir) / "rules" / "compliance-profile.md")


def read_policies(data_dir, household_slug: str) -> List[Dict[str, object]]:
    """```policy blocks from clients/<slug>/household.md and clients/<slug>/policies.md."""
    folder = Path(data_dir) / "clients" / household_slug
    out: List[Dict[str, object]] = []
    for name in ("household.md", "policies.md"):
        f = folder / name
        if f.is_file():
            out.extend(parse_blocks(read_text(f), "policy"))
    return out


PersonLike = Union[Dict[str, object], str]


# ---------------------------------------------------------------- recording opt-outs

# Spanish opt-out words, added to the keyword list in state-rules.json.
# A stricter list is the safer mistake.
SPANISH_OPTOUT_KEYWORDS = ("alto", "parar", "para", "basta", "cancelar", "baja", "darme de baja")

# Words that only count as an opt-out when they are the whole reply ("Cancel",
# "End"), because inside a sentence they usually mean something else
# ("cancel my appointment", "end of the week"). Inside a sentence they come
# back as "maybe": ask the agent.
_WHOLE_REPLY_ONLY = frozenset(("cancel", "end", "quit", "para", "parar", "alto", "baja", "cancelar", "basta"))
# Polite or filler words a person might add around a keyword ("STOP please",
# "unsubscribe me", "alto por favor").
_FILLER = frozenset(("please", "pls", "plz", "now", "thanks", "thank", "you", "thx", "ty", "ok", "okay", "me",
                     "all", "it", "por", "favor", "ya", "gracias", "senor", "again", "anymore", "ever"))

# Clear stop phrases (decision D12): when the message is one of these, give
# or take filler words, it's an opt-out on its own ("yes").
CLEAR_STOP_PHRASES = (
    "stop texting me", "stop texting", "stop text", "stop texts", "stop messaging me", "stop messaging",
    "stop messages", "stop calling me", "stop calling", "stop emailing me", "stop emailing", "stop contacting me",
    "stop contacting", "stop sending me texts", "stop sending me messages", "stop sending me these",
    "stop sending", "stop all texts", "stop all messages",
    "remove me from your list", "remove me from your mailing list", "remove me from this list",
    "remove me from the list", "remove me from your contact list", "remove me from your texts",
    "take me off your list", "take me off the list", "take me off your texts",
    "don't text me", "do not text me", "dont text me", "don't text", "do not text",
    "don't call me", "do not call me", "dont call me", "don't call", "do not call",
    "don't message me", "do not message me", "don't email me", "do not email me",
    "don't contact me", "do not contact me", "dont contact me", "never contact me again",
    "never call me again", "never call me", "never text me again", "never text me", "never email me again",
    "never email me", "never message me again", "don't ever call me", "don't ever text me",
    "don't ever contact me", "never call again", "never text again", "never contact me",
    "no more texts", "no more text messages", "no more messages", "no more calls", "no more emails",
    "unsubscribe", "unsubscribe me", "opt me out", "opt out", "stop all", "stopall",
    "no me escriba mas", "no me escribas mas", "no me escriba", "no me escribas", "no me envie mas mensajes",
    "no me envies mas mensajes", "no me envie mensajes", "no me envies mensajes", "no mas mensajes",
    "no me llame mas", "no me llames mas", "no me llame", "no me llames", "no me contacte mas",
    "no me contactes mas", "no me contacte", "no me contactes", "darme de baja", "denme de baja",
)

# Short replies that may sit next to a stop without changing it ("STOP. Not interested").
_NEUTRAL_SENTENCES = frozenset(("not interested", "im not interested", "i'm not interested", "i am not interested",
                                "no thanks", "no thank", "no", "bye", "goodbye", "no gracias", "no me interesa"))

# Plain-English and Spanish ways of saying "stop" with no keyword. They come
# back as "maybe" (ask the agent), never "no": most of the time they are an
# opt-out, but some ("don't contact me until next week") aren't.
SOFT_OPTOUT_PHRASES = (
    "don't contact", "dont contact", "do not contact", "don't message", "dont message", "do not message",
    "don't email", "dont email", "do not email", "dont text", "dont call",
    "no more texts", "no more text", "no more messages", "no more calls", "no more emails",
    "leave me alone", "take me off", "off your list", "off the list", "stop contacting", "stop messaging",
    "stop texting", "stop calling", "stop emailing", "quit texting", "quit calling", "quit messaging",
    "lose my number", "lose this number", "delete my number", "remove my number", "wrong number",
    "not interested anymore", "never contact", "remove", "remove me",
    "no me contacte", "no me contactes", "dejame en paz", "no mas", "no me escriba", "no me escribas",
    "no me envie", "no me envies", "no quiero mensajes", "no quiero llamadas", "no me llame", "no me llames",
    "ya no me", "numero equivocado",
    # added 2026-11-22 (meetings Fable re-gate 3, T5): stops said without a stop word
    "no more communication", "lose her number", "lose his number", "lose their number", "off the call list",
    "off the mailing list", "off the calling list", "no more robocalls", "no more voicemails",
)
_NEGATIONS = frozenset(("no", "not", "don't", "dont", "never", "nunca", "stop", "quit", "ya"))
_CONTACT_WORDS = frozenset(("message", "messages", "text", "texts", "texting", "call", "calls", "calling", "email",
                            "emails", "number", "contact", "mensajes", "mensaje", "llamar", "llamadas", "llame",
                            "llames", "escriba", "escribas", "numero"))
_STOP_SIGN = "\U0001F6D1"
# Real words that start like a stop word but aren't one ("Stopped by your office").
_REAL_STOP_WORDS = frozenset(("stopped", "stopping", "stops", "stopover", "stopwatch", "stopgap", "stoplight",
                              "stopper"))


def _norm_words(text: str) -> List[str]:
    import unicodedata
    t = unicodedata.normalize("NFKD", str(text or "")).replace("’", "'").replace("‘", "'")
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).lower()
    t = re.sub(r"[^\w' ]+", " ", t, flags=re.UNICODE)
    return [w for w in t.split() if w]


def _sentences(text: str) -> List[List[str]]:
    parts = re.split(r"[.!?;\n]+|,\s*", str(text or ""))
    return [w for w in (_norm_words(p) for p in parts) if w]


def optout_keywords(data_dir=None) -> List[str]:
    """Opt-out keywords: optout_keywords from the bundled state-rules.json and
    from <data folder>/rules/state-rules.json when there is one (both lists
    together, the stricter answer), plus the Spanish words above."""
    import json
    from . import paths
    found: List[str] = []
    sources = [paths.plugin_root() / "skills" / "compliance-guard" / "references" / "state-rules.json"]
    if data_dir:
        sources.append(Path(data_dir) / "rules" / "state-rules.json")
    for src in sources:
        try:
            data = json.loads(Path(src).read_text(encoding="utf-8-sig"))
            words = ((data or {}).get("federal") or {}).get("optout_keywords") or []
        except (OSError, ValueError, AttributeError):
            continue
        found.extend(str(w) for w in words if str(w).strip())
    if not found:
        found = ["stop", "stopall", "stop all", "unsubscribe", "cancel", "end", "quit", "revoke",
                 "opt out", "optout", "remove me", "do not text", "don't text", "do not call", "don't call"]
    found.extend(SPANISH_OPTOUT_KEYWORDS)
    out: List[str] = []
    for w in found:
        key = " ".join(_norm_words(w))
        if key and key not in out:
            out.append(key)
    return out


# A stop the agent passes on, in the third person (round 9): "he asked me not to call him anymore", "she said to
# stop texting her", "they don't want calls", "asked to be taken off my list", "me dijo que no la llame más".
# Matched on _norm_words() text (lowercase, accents gone, apostrophes kept).
_CONTACT_VERB = (r"(?:call|calls|calling|called|ring|phone|phoning|text|texts|texting|texted|email|emails|emailing|"
                 r"emailed|message|messages|messaging|contact|contacts|contacting|reach\s+out|reach|bother|bothering|"
                 r"send|sending|write|writing)")
_SAY_VERB = r"(?:asked|asks|ask|told|tells|said|says|wants|wanted|want|requested|begged|let\s+me\s+know|made\s+it\s+clear)"
_RELAYED_STOP = re.compile(
    r"\b" + _SAY_VERB + r"\s+(?:me|us|you|the\s+office|my\s+office|my\s+assistant)?\s*(?:to\s+)?(?:not|never)\s+(?:to\s+)?"
    + _CONTACT_VERB + r"\b"
    + r"|\b" + _SAY_VERB + r"\s+(?:me|us|you)?\s*(?:to\s+)?(?:stop|quit|cease)\s+" + _CONTACT_VERB + r"\b"
    + r"|\b(?:doesn't|doesnt|don't|dont|does\s+not|do\s+not)\s+want\s+(?:any\s+)?(?:more\s+)?(?:calls|texts|text\s+messages|"
      r"emails|messages|contact|to\s+be\s+(?:called|texted|emailed|contacted)|to\s+hear\s+from\s+(?:me|us)|"
      r"(?:me|us)\s+to\s+" + _CONTACT_VERB + r")\b"
    + r"|\b(?:asked|asks|wants|wanted|requested)\s+(?:me\s+|us\s+)?to\s+(?:be\s+)?(?:taken|removed|deleted|dropped|"
      r"(?:take|remove|delete|drop)\s+(?:him|her|them))\s+(?:off|from)\s+(?:my|our|the|your|his|her)\s+"
      r"(?:list|lists|contact\s+list|calling\s+list|call\s+list|mailing\s+list|texting\s+list)\b"
    + r"|\b(?:said|says|asked\s+for|wants)\s+no\s+more\s+(?:calls|texts|text\s+messages|emails|messages|contact)\b"
    + r"|\b(?:said|says)\s+(?:stop|quit|unsubscribe)$"
    + r"|\b(?:he|she|they|he's|she's|they've|has|have)\s+(?:has\s+|have\s+)?(?:opted\s+out|unsubscribed)\b"
    # Spanish
    + r"|\b(?:dijo|pidio|pidieron|dijeron|ha\s+dicho|ha\s+pedido|me\s+dijo|me\s+pidio|nos\s+dijo|nos\s+pidio)\s+que\s+"
      r"(?:ya\s+)?no\s+(?:la\s+|lo\s+|le\s+|los\s+|las\s+)?(?:llame|llamemos|llamen|llamara|escriba|escribamos|escriban|"
      r"contacte|contactemos|contacten|mande|mandemos|envie|enviemos|moleste|molestemos)\b"
    + r"|\bno\s+quiere\s+(?:mas\s+)?(?:llamadas|mensajes|correos|textos|que\s+(?:la|lo|le|los|las)\s+"
      r"(?:llame|llamemos|contacte|contactemos|escriba|escribamos|moleste))\b"
    + r"|\b(?:pidio|dijo|quiere)\s+que\s+(?:la|lo|los|las)\s+(?:saque|saquemos|saquen|quite|quitemos|borre|borremos)\s+"
      r"de\s+(?:la|mi|nuestra|su)\s+lista\b"
    + r"|\b(?:dijo|pidio)\s+(?:que\s+)?(?:pare|paremos|dejemos|deje)\s+de\s+(?:llamar|llamarla|llamarlo|escribir|escribirle|"
      r"mandar|contactar|contactarla|contactarlo)\b")
# A limit after the stop ("not to call him before noon", "at work", "this week") means it may not be a stop at all.
_RELAY_LIMITS = frozenset(("before", "after", "until", "till", "til", "during", "between", "today", "tomorrow", "tonight",
                           "morning", "mornings", "evening", "evenings", "weekday", "weekdays", "weekend", "weekends",
                           "work", "office", "home", "cell", "landline", "number", "except", "unless", "while", "by",
                           "this", "next", "hasta", "antes", "despues", "trabajo", "hoy", "manana", "mientras",
                           "durante", "casa", "celular", "oficina", "if"))
# "He never said to stop calling", "she didn't ask me not to call": the stop itself is denied.
_RELAY_DENIED = frozenset(("didn't", "didnt", "never", "hasn't", "hasnt", "wasn't", "wasnt", "nunca"))


# "never call (me) again", "don't ever text", "no more calls ever": a stop said inside a longer clause. The verb is
# the bare form ("never call"), so "he never calls back" isn't one.
_NEVER_CONTACT = re.compile(
    r"\b(?:never|don't\s+ever|dont\s+ever|do\s+not\s+ever)\s+(?:to\s+)?(?:call|text|email|e-mail|message|contact|"
    r"reach\s+out\s+to|bother)\b(?:\s+(?P<who>me|him|her|them|us))?(?:\s+(?P<again>again|anymore|ever))?")

# Words that name a channel in a stop ("don't call or text him"), for stop_channels().
_STOP_CHANNEL_NAMES = (
    ("call", re.compile(r"\b(?:call|calls|calling|called|phone|phoning|ring|voicemails?|llam\w*)\b")),
    ("sms", re.compile(r"\b(?:text|texts|texting|texted|sms|mensajes?|textos?)\b")),
    ("email", re.compile(r"\b(?:e-?mails?|e-?mailing|e-?mailed|newsletters?|correos?)\b")),
    ("whatsapp", re.compile(r"\bwhats\s?app(?:s|ing|ed)?\b")),
)
_STOP_ALL_WORDS = re.compile(r"\b(?:anything|everything|at\s+all|any\s+way|contact\w*|reach\s+out|leave\s+(?:me|him|her|"
                             r"them)\s+alone|off\s+(?:my|your|the|our)\s+list|all\s+of\s+it|todo|nada)\b")


_STOP_CUE = re.compile(r"\b(?:stop|stopped|quit|never|not|don't|dont|doesn't|doesnt|does\s+not|didn't|didnt|won't|"
                       r"wont|can't|cant|no\s+longer|no\s+more|no|unsubscrib\w*|remove|opt(?:ed)?\s+out|"
                       r"take\s+(?:me|him|her|them)\s+off|off\s+(?:my|your|the|our)\s+list|"
                       r"leave\s+(?:me|him|her|them)\s+alone)\b")
_PREFER_CUE = re.compile(r"\b(?:instead|better|fine|ok|okay|prefers?|preferred|rather|just|only|use)\b")
_NEUTRAL_CLAUSE = re.compile(r"^(?:(?:she|he|they)\s+(?:said|says)\s+)?(?:she's\s+|he's\s+|they're\s+|i'm\s+|im\s+)?"
                             r"not\s+interested(?:\s+anymore)?$|^(?:not\s+even\s+about\s+[\w\s]+)$")


_CH_NOUN = r"(?:e-?mail|emails?|texts?|text\s+messages?|calls?|phone(?:\s+calls?)?|whats\s?app|messages?)"
_CH_VERB = r"(?:e-?mail|text|call|phone|message|whats\s?app)"
_WHO = r"(?:\s+(?:him|her|them|me|us))?"
# A part that only names the channel to use instead: "email is better (for him)", "email is fine", "but email is
# ok", "to email him instead", "call instead", "use email", "just call". Recognised exactly; anything else asks.
_PREF_PATTERN = re.compile(
    r"^(?:(?:but|and|so)\s+)?(?:"
    + _CH_NOUN + r"\s+(?:is|are|'s|would\s+be|works?)\s+(?:better|fine|ok|okay|best|good)(?:\s+for" + _WHO + r")?"
    + r"|(?:to\s+|just\s+)?" + _CH_VERB + _WHO + r"\s+instead"
    + r"|(?:just\s+)?use\s+" + _CH_NOUN + r"(?:\s+instead)?"
    + r"|just\s+" + _CH_VERB + _WHO
    + r"|(?:he|she|they)\s+(?:prefers?|would\s+rather\s+have)\s+" + _CH_NOUN
    + r")$")


_FILLER_AFTER_AND = frozenset(("the", "a", "her", "him", "them", "me", "us", "again", "anymore", "either", "too",
                               "please", "any", "more", "no", "all", "of", "those", "these", "your", "my"))
_CHANNEL_WORD = re.compile(r"^(?:call|calls|calling|called|phone|phoning|phone calls?|ring|voicemails?|text|texts|"
                           r"texting|texted|sms|e-?mails?|e-?mailing|e-?mailed|newsletters?|"
                           r"whats\s?app|whatsapps?)$")
_KEYWORD_ONLY = re.compile(r"^(?:stop|stop all|stopall|unsubscribe|unsubscribe me|quit|end|cancel|optout|opt out|"
                           r"revoke|stop please|please stop|alto|baja|cancelar)$")


def _only_channels(words: List[str]) -> bool:
    return bool(words) and all(w in _FILLER_AFTER_AND or _CHANNEL_WORD.match(w) for w in words) and \
        any(_CHANNEL_WORD.match(w) for w in words)


def _clauses(text: str) -> List[str]:
    """Parts of what was said. A comma, a full stop or "but" always ends a part; "and" ends one only when what
    follows has a verb or a preference of its own ("and email him the form", "and call instead"), never when it
    only adds channels ("stop calling and texting her", "the calls and the texts")."""
    t = re.sub(r"[^\w' ,;.!?-]+", " ", str(text or "").lower())
    out: List[str] = []
    for part in re.split(r"[,;.!?]|\s-\s|\bbut\b|\bexcept\b", t):
        words = _norm_words(part)
        if not words:
            continue
        cur: List[str] = []
        i = 0
        while i < len(words):
            if words[i] == "and" and cur:
                rest = []
                j = i + 1
                while j < len(words) and words[j] != "and":
                    rest.append(words[j])
                    j += 1
                bare_verb = bool(rest) and rest[0] in ("call", "text", "email", "e-mail", "phone", "message") \
                    and all(w in ("me", "him", "her", "them", "us") for w in rest[1:]) and len(rest) <= 2
                cur_forms = [w for w in cur if _CHANNEL_WORD.match(w)]
                list_shape = not (bare_verb and cur_forms and all(w.endswith("ing") or w.endswith("s") or w in
                                                                    ("sms",) for w in cur_forms))
                if _only_channels(rest) and list_shape:
                    cur.append("and")
                    i += 1
                    continue
                out.append(" ".join(cur))
                cur = []
                i += 1
                continue
            cur.append(words[i])
            i += 1
        if cur:
            out.append(" ".join(cur))
    return out


_REPORT_PHRASE = re.compile(r"\b(?:made\s+it\s+clear|let\s+me\s+know|the\s+agent)\b")
_STRIP_WORDS = frozenset((
    # reporting
    "he", "she", "they", "i", "said", "says", "told", "tells", "asked", "asks", "wants", "want", "wanted", "that",
    "he's", "she's", "they're",
    # stop words
    "stop", "stopped", "quit", "never", "not", "don't", "dont", "doesn't", "doesnt", "does", "do", "didn't",
    "didnt", "won't", "wont", "can't", "cant", "no", "longer", "more", "unsubscribe", "remove", "opt", "out",
    # joiners and fillers
    "and", "or", "nor", "the", "a", "again", "anymore", "ever", "either", "too", "please", "to", "be",
    # people
    "me", "him", "her", "them", "us", "you",
))
_CONTACTISH = re.compile(r"\b(?:nothing|rest|number|lose|bother\w*|writ\w*|messag\w*|mail\w*|dm|dms|communicat\w*|"
                         r"show\s+up|visit\w*|letters?|robocalls?|voicemails?)\b")


def _leftover(clause: str) -> List[str]:
    """Words in a stop part that aren't a reporting word, a stop word, a known channel, a joiner, a filler or a
    person: "certain" is a positive match, so anything left over means the reading asks."""
    c = _REPORT_PHRASE.sub(" ", clause)
    # The one saying it ("Mike asked me", "his wife said"): a name or a word just before a reporting verb.
    c = re.sub(r"\b(?:[\w']+\s+)?[\w']+\s+(?=(?:asked|said|told|says|asks|tells|wants|wanted)\b)", " ", c)
    c = _STOP_ALL_WORDS.sub(" ", c)
    for _ch, rx in _STOP_CHANNEL_NAMES:
        c = rx.sub(" ", c)
    return [w for w in c.split() if w not in _STRIP_WORDS]


# ---------------------------------------------------------------- reading which channels a stop covers
# Coordinator's final approach (2026-11-22, Fable re-gate 4): a stop is CERTAIN only when the whole sentence, after
# trimming a speaker prefix and end punctuation, fully matches one of a small closed set of templates. Anything else
# is ASK, with "Stop everything" recommended. No partial parsing, no skipped parts.

_T_CH = (r"(?:phone\s+calls?|calls?|calling|called|texts?|texting|texted|text\s+messages?|sms|e-?mails?|e-?mailing|"
         r"e-?mailed|whats\s?app(?:s|ing)?|voicemails?)")
_T_LIST = r"(?:the\s+)?" + _T_CH + r"(?:\s*(?:,\s*|\s+)(?:and\s+|or\s+|nor\s+)?(?:the\s+)?" + _T_CH + r")*"
_T_OBJ = r"(?:\s+(?:me|him|her|them|us))?"
_T_TAIL = r"(?:\s+(?:again|anymore|any\s+more|ever\s+again))?(?:\s+please)?"
_T_NEG = (r"(?:please\s+)?(?:don't|dont|do\s+not|never|stop|quit|no\s+more|not\s+to|to\s+stop|to\s+not|to\s+never|"
          r"(?:doesn't|does\s+not|don't|didn't)\s+want(?:\s+any(?:\s+more)?)?|no\s+longer\s+wants?)")
_T_SEG = _T_NEG + r"\s+(?:any\s+more\s+)?" + _T_LIST + _T_OBJ + _T_TAIL
_T_CERTAIN = re.compile(r"^" + _T_SEG + r"(?:\s*(?:,\s*|\s+)(?:and\s+)?" + _T_SEG + r")*$")
_T_ALL = re.compile(
    r"^(?:please\s+)?(?:(?:never|don't|dont|do\s+not|stop|not\s+to|to\s+stop|to\s+never)\s+(?:contact|contacting)"
    r"(?:\s+(?:me|him|her|them|us))?(?:\s+(?:again|anymore|ever\s+again))?"
    r"|(?:to\s+)?leave\s+(?:me|him|her|them)\s+alone"
    r"|(?:to\s+)?(?:take|remove)\s+(?:me|him|her|them|us)\s+(?:off|from)\s+(?:your|the|my|our)\s+"
    r"(?:mailing\s+|call\s+|calling\s+|contact\s+|texting\s+)?list)(?:\s+please)?$")
_T_PREFIX_PARTS = [
    re.compile(r"^(?:i'm|im|he's|she's|they're)?\s*not\s+interested\s*,?\s*(?:and\s+)?"),
    re.compile(r"^(?:(?!(?:never|not|didn't|did|don't|doesn't|hasn't|wasn't)\b)[a-z']+\s+){0,2}?"
               r"(?:said|says|told\s+me|tells\s+me|asked\s+me|asks\s+me|wants\s+me)\s+(?:that\s+)?"),
    # A subject only before "doesn't want" / "no longer wants" (re-gate 5, W3: "He never calls" isn't a stop).
    re.compile(r"^(?:he|she|they|i)\s+(?=(?:don't|dont|do\s+not|doesn't|doesnt|does\s+not)\s+want\b|"
               r"no\s+longer\s+wants?\b)"),
]


_PREFIX_NOT_SPEAKER = re.compile(
    r"\b(?:no|stop\w*|zero|nothing|everything|unsub\w*|off|too|either|more|contact\w*|nobody|no\s+one|noone|"
    r"anyone|who|whoever|if|unless|maybe|perhaps|whether|when|until|hardly|think|guess|messag\w*|mail\w*|" + _T_CH + r")\b")


def _trim_prefix(body: str) -> str:
    """Take off a speaker ("he told me", "Karen said"), a "not interested, and", and a subject before a stop word,
    in any order, as long as they come first. Words that are part of a stop, a channel or a supposition ("No texts
    said stop calling", "Nobody said stop calling", "If she says...") are never a speaker (re-gate 5, W1 and W3):
    then nothing is trimmed and the reading isn't certain."""
    changed = True
    while changed:
        changed = False
        for rx in _T_PREFIX_PARTS:
            new = rx.sub("", body, count=1).strip(" ,")
            if new != body:
                cut = body[:len(body) - len(new)] if body.endswith(new) else body
                if rx is _T_PREFIX_PARTS[1] and _PREFIX_NOT_SPEAKER.search(
                        re.sub(r"\b(?:said|says|told|tells|asked|asks|wants|me|that)\b", " ", cut)):
                    continue
                body, changed = new, True
    return body


def _sentence(text: str) -> str:
    t = " ".join(str(text or "").lower().replace("’", "'").split())
    t = re.sub(r"[.!?;:]+$", "", t).strip()
    t = re.sub(r"\s*,\s*", ", ", t)
    t = re.sub(r"[^\w', -]+", " ", t)
    return " ".join(t.split())


def _template_channels(seg: str) -> List[str]:
    out: List[str] = []
    for ch, rx in _STOP_CHANNEL_NAMES:
        if rx.search(seg) and ch not in out:
            out.append(ch)
    return out


def stop_reading(text: str) -> Dict[str, object]:
    """Which channels a stop's words cover, and whether that's certain.

    Certain only when the whole sentence (a speaker prefix like "he told me", "Karen said" and end punctuation
    trimmed) fully matches a template:
      - one or more "don't / never / stop / no more / not to / doesn't want" + a list of channels
        (joined by and, or, commas) + me/him/her/them + again/anymore: those channels;
      - "never contact me (again)", "leave me alone", "take/remove me off your (mailing) list": everything;
      - a bare keyword (STOP, UNSUBSCRIBE, QUIT, END, CANCEL, STOPALL): [] = the channel it came in on;
      - one of those stop templates followed by a plain preference ("email is better for him", "call instead",
        "but email is ok", "and to email him instead", "just call"): the stop's channels; the preferred
        channel isn't stopped.
    Anything else is {"certain": False, "channels": <channels named, for information>, "recommend": ["all"]}."""
    raw = _sentence(text)
    norm = " ".join(_norm_words(raw))
    if _KEYWORD_ONLY.match(norm):
        return {"certain": True, "channels": [], "recommend": []}
    if re.search(r"[.!?;]\s+\S", " ".join(str(text or "").split()).rstrip(".!?; ")):
        # Two sentences ("No texts. Said stop calling.") are never read as one plain stop (re-gate 5, W1).
        named = _template_channels(norm)
        return {"certain": False, "channels": named or ["all"], "recommend": ["all"],
                "why": "More than one sentence, so ask; stopping everything is the safe choice."}
    body = _trim_prefix(raw)
    if _T_ALL.match(body):
        return {"certain": True, "channels": ["all"], "recommend": ["all"]}
    if _T_CERTAIN.match(body):
        chans = _template_channels(body)
        return {"certain": True, "channels": chans, "recommend": chans}
    # Try every split point for the preference shape, left to right.
    for sm in re.finditer(r",\s*(?:and\s+|but\s+)?|\s+and\s+|\s+but\s+", body):
        head, tail = body[:sm.start()].strip(" ,"), body[sm.end():].strip(" ,")
        if _T_CERTAIN.match(head) and _PREF_PATTERN.match(" ".join(_norm_words(tail))):
            chans = _template_channels(head)
            return {"certain": True, "channels": chans, "recommend": chans, "preferred_part": tail}
    named = _template_channels(norm)
    return {"certain": False, "channels": named or ["all"], "recommend": ["all"],
            "why": "The words don't fully match a plain stop, so ask; stopping everything is the safe choice."}


def preferred_channels(text: str) -> List[str]:
    """Channels a certain stop's own words name as the one to use instead ("email is better for him"). Empty
    unless the whole sentence matched the stop-plus-preference template."""
    reading = stop_reading(text)
    part = reading.get("preferred_part") if reading["certain"] else ""
    if not part:
        return []
    return [ch for ch in _template_channels(" ".join(_norm_words(part))) if ch not in reading["channels"]]


def named_channels(text: str) -> List[str]:
    """The channel names in some words ("Email Marcus the quote" is ["email"]), nothing else: no "all" for words
    like "anything" or "contact". For reading which channel a task or a draft is on."""
    t = " ".join(_norm_words(text))
    return [ch for ch, rx in _STOP_CHANNEL_NAMES if rx.search(t)]


def stop_channels(text: str) -> List[str]:
    """The channels a stop's words name, as stop_reading reads them (the certain ones, or the narrowest reading
    when it isn't certain). Callers that record a stop use stop_reading and record an extra channel only when
    it's certain."""
    return list(stop_reading(text)["channels"])


def _relayed_stop_parts(text: str):
    """(the words that pass on a stop in the third person, whether a limit follows them), or ("", False)."""
    limited = ""
    for ws in _sentences(text):
        joined = " ".join(ws)
        m = _RELAYED_STOP.search(joined)
        if not m:
            continue
        before = joined[:m.start()].split()
        after = joined[m.end():].split()
        if any(w in _RELAY_DENIED for w in before[-4:]):
            continue
        if any(w in _RELAY_LIMITS for w in after):
            limited = limited or m.group(0).strip()
            continue
        return m.group(0).strip(), False
    return limited, bool(limited)


def _relayed_stop(text: str) -> str:
    """The words that pass on a stop in the third person with no limit after them, or "" (see _RELAYED_STOP)."""
    words, limited = _relayed_stop_parts(text)
    return "" if limited else words


# ---- Stops passed on by the agent (meeting notes, "agent said"): decision D58, 2026-11-22.
# Three outcomes only, never a channel-narrow certainty from the agent's own words:
#   everything: an everything-stop phrase anywhere, in any person (wider is fine);
#   ask: any other stop word or channel-stop wording anywhere (the agent picks; nothing written before);
#   no: no stop word at all. Never "no" because of a denial or a past tense ("He never calls" asks).
# Inbound keyword texts (a bare STOP reply) keep their own path (optout_verdict / stop_reading).
_N_WHO = r"(?:me|him|her|them|us|my\s+\w+|his\s+\w+|her\s+\w+|their\s+\w+)"
_NOTE_ALL = re.compile(
    r"\b(?:(?:take|took|taken|taking|remove|removed|removing|get|got|put|keep)\s+" + _N_WHO +
    r"\s+(?:off|from|out\s+of)\b(?:\s+\w+){0,3}?\s+list\w*"
    r"|off\s+(?:my|your|the|our|his|her|their)(?:\s+\w+){0,2}?\s+list\w*"
    r"|leave\s+" + _N_WHO + r"\s+alone"
    r"|(?:never|don't|dont|do\s+not|doesn't|doesnt|does\s+not|not\s+to|stop|quit)\s+(?:ever\s+)?(?:contact|contacting)\b"
    r"|stop\s+(?:everything|all\s+contact|all\s+of\s+it)|no\s+(?:more\s+|further\s+)?contact\b)")
_NOTE_CH = (r"(?:call\w*|phon\w*|ring\w*|voicemail\w*|vm\w*|text\w*|sms|e-?mail\w*|newsletter\w*|mail\w*|"
            r"whats\s?app\w*|wa|messag\w*|dm\w*|contact\w*|reach\w*|bother\w*|llam\w*|mensaj\w*|escrib\w*|"
            r"correo\w*|textos?|robocall\w*|letters?|hmu|hit\s+\w+\s+up|digits)")
_NOTE_NEG = (r"(?:don't|dont|do\s+not|doesn't|doesnt|does\s+not|didn't|didnt|did\s+not|never|no\s+more|no\s+longer|"
             r"not|no|won't|wont|can't|cant|stop\w*|quit|nothing|zero|nunca|ya\s+no|dej\w*\s+de|instead\s+of|"
             r"rather|lose|lost|delete|block\w*)")
_NOTE_NEG_CH = re.compile(r"\b" + _NOTE_NEG + r"\b(?:\s+\S+){0,4}?\s+" + _NOTE_CH + r"\b|\b" + _NOTE_CH +
                          r"\b(?:\s+\S+){0,2}?\s+(?:off|no\s+more|stopped|either)\b")
_NOTE_WORD = re.compile(r"\b(?:stop\w*|quit|unsub\w*|opt(?:ed|ing|s)?\s*-?\s*out|optout\w*|remove\w*|"
                        r"do\s+not\s+call|dnc|baja|alto|block\w*)\b")


def _note_channels(text: str) -> List[str]:
    t = " ".join(_norm_words(text))
    names = [ch for ch, rx in _STOP_CHANNEL_NAMES if rx.search(t)]
    if re.search(r"\bwhats\s?app\w*\b", t) and "whatsapp" not in names:
        names.append("whatsapp")
    return names


def note_stop(text: str) -> Dict[str, object]:
    """Decision D58: a stop the agent passes on (a meeting note, "agent said") is read three ways only.

    {"outcome": "everything" | "ask" | "no", "channels": channels the words name (for the question's options),
     "matched": the words that decided it}"""
    raw = str(text or "")
    t = " ".join(_norm_words(raw.replace("’", "'")))
    if not t:
        return {"outcome": "ask" if _STOP_SIGN in raw else "no", "channels": [], "matched": ""}
    if _KEYWORD_ONLY.match(t):
        # A bare STOP / UNSUBSCRIBE (a reply passed on as it came): certain on the channel it came in on.
        return {"outcome": "keyword", "channels": [], "matched": t}
    m = _NOTE_ALL.search(t)
    if m:
        return {"outcome": "everything", "channels": ["all"], "matched": m.group(0)}
    def named() -> List[str]:
        # For the question's second option only: the channels the stop parts name, sentence by sentence and
        # clause by clause. A channel named only as the one to use instead ("email is better for him", "call
        # instead") is never offered as the stop (mt10), and a sentence with no stop wording adds nothing.
        chans: List[str] = []
        prefs = set()

        def add(cs):
            for c in cs:
                if c != "all" and c not in chans:
                    chans.append(c)
        for sent in [x for x in re.split(r"(?<=[.!?;])\s+", raw.strip()) if x.strip()]:
            sr = stop_reading(sent)
            if sr["certain"] and sr["channels"] and "all" not in sr["channels"]:
                add(sr["channels"])
                prefs.update(preferred_channels(sent))
                continue
            for clause in re.split(r",|;|\s+but\s+|\s+-\s+", sent):
                ct = " ".join(_norm_words(clause))
                if not ct:
                    continue
                # "stop calling him and email him the form": the part after "and" is what they asked for.
                tail = re.search(r"\b(?:stop|quit)\s+\w+ing\b.*?\s+and\s+((?:to\s+)?(?:call|text|e-?mail|message|"
                                 r"whats\s?app)\b(?!\w).*)$", ct)
                if tail:
                    prefs.update(_note_channels(tail.group(1)))
                    ct = ct[:tail.start(1)]
                if _PREF_PATTERN.match(ct) or re.search(r"\b(?:is|are)\s+(?:better|fine|ok|okay|best)\b|"
                                                      r"\binstead\b|\bprefers?\b|\brather\b", ct) and not (
                        _NOTE_WORD.search(ct) or re.search(r"\b(?:don't|dont|never|not|no)\b", ct)):
                    prefs.update(_note_channels(ct))
                    continue
                if _NOTE_WORD.search(ct) or _NOTE_NEG_CH.search(ct) or _NOTE_ALL.search(ct):
                    add(_note_channels(ct))
        order = ("call", "sms", "email", "whatsapp")
        out = [c for c in order if c in chans and c not in prefs]
        return out or ([c for c in order if c in _note_channels(t) and c not in prefs] if not chans else out)

    if re.match(r"^(?:(?:" + _NOTE_CH + r"|anything|everything|all|of|it)\b[\s,]*(?:and\s+|or\s+)?)+$", t):
        return {"outcome": "ask", "channels": named(), "matched": t}  # "calls, texts, anything"
    for rx in (_NOTE_WORD, _NOTE_NEG_CH):
        m = rx.search(t)
        if m:
            return {"outcome": "ask", "channels": named(), "matched": m.group(0)}
    v = optout_verdict(raw)
    if v.get("opt_out") != "no":
        return {"outcome": "ask", "channels": named(), "matched": v.get("matched") or ""}
    return {"outcome": "no", "channels": [], "matched": ""}


def optout_verdict(text, keywords: Optional[List[str]] = None, relayed: bool = False) -> Dict[str, str]:
    """Is this message an opt-out on its own? (decision D12)

    {"opt_out": "yes" | "maybe" | "no", "matched": the word or phrase,
     "needs_agent": True for "maybe"}

    yes: the whole message is a stop request: a keyword (STOP, Quit,
      Unsubscribe, Alto, Baja, Cancelar), give or take polite words ("stop
      please", "unsubscribe me"), or a clear stop phrase ("stop texting me",
      "remove me from your list", "don't text me", "no more texts", "no me
      escriba más"). A "Not interested" or "No thanks" next to it is fine.
    maybe: a keyword inside a longer message, where it may mean something
      else ("Stop by my office tomorrow?", "Do not call my work number, use
      my cell"); a plain-English or Spanish stop with no keyword ("leave me
      alone", "no quiero mensajes", "remove my number"); a short reply with
      a no and a contact word ("no texts"); a spelled-out S T O P or a stop
      sign. Ask the agent; never record a maybe without their yes.
    no: nothing that sounds like a stop.

    relayed: the words come from the agent, passing on what the person said
      ("he asked me not to call him anymore", "she said to stop texting
      her", "they don't want calls", "asked to be taken off my list", "me
      dijo que no la llame más"). A stop passed on like that is "yes" (the
      agent is the one telling us). The same words from anyone else (an
      inbound text that talks about someone) are "maybe". A limit after it
      ("not to call him before noon", "at work") keeps it from counting.
    """
    kws = keywords if keywords is not None else optout_keywords()
    words = _norm_words(text)
    raw = str(text or "")
    if not words:
        if _STOP_SIGN in raw:
            return {"opt_out": "maybe", "matched": "stop sign", "needs_agent": True}
        return {"opt_out": "no", "matched": "", "needs_agent": False}
    whole_set = set(kws) | {" ".join(_norm_words(p)) for p in CLEAR_STOP_PHRASES}

    def is_stop(ws: List[str]) -> str:
        joined = " ".join(ws)
        lo, hi = 0, len(ws)
        while lo < hi and ws[lo] in _FILLER:
            lo += 1
        while hi > lo and ws[hi - 1] in _FILLER:
            hi -= 1
        core = " ".join(ws[lo:hi])  # polite words at either end dropped ("please stop texting me")
        for cand in (joined, core):
            if cand and cand in whole_set:
                return cand
        return ""

    # yes: every sentence is a stop or a neutral "not interested", and at least one is a stop.
    sentences = _sentences(raw)
    matched = ""
    whole = True
    for ws in sentences:
        hit = is_stop(ws)
        if hit:
            matched = matched or hit
            continue
        if " ".join(ws) in _NEUTRAL_SENTENCES or all(w in _FILLER for w in ws):
            continue
        whole = False
        break
    if whole and matched:
        return {"opt_out": "yes", "matched": matched, "needs_agent": False}
    hit = is_stop(words)
    if hit:
        return {"opt_out": "yes", "matched": hit, "needs_agent": False}

    # A stop passed on in the third person: yes when the agent is the one saying it, else ask.
    passed_on, limited = _relayed_stop_parts(raw)
    if passed_on:
        if relayed and not limited:
            return {"opt_out": "yes", "matched": passed_on, "needs_agent": False, "relayed": True}
        return {"opt_out": "maybe", "matched": passed_on, "needs_agent": True}

    # Passed on by the agent, an everything-stop anywhere ("she told me to take her off my list", "leave him
    # alone") is a stop on every channel (D58).
    if relayed:
        ns = note_stop(raw)
        if ns["outcome"] == "everything":
            # A yes only when someone is reported saying it ("she told me to take her off my list"); a bare note
            # line ("do not contact") is a question for the agent (re-gate 5, W10). Never a "no" either way.
            said_it = re.search(r"\b(?:told|tells|asked|asks|said|says|wants|wanted|begged|requested)\b",
                                " ".join(_norm_words(raw)))
            if said_it:
                return {"opt_out": "yes", "matched": ns["matched"], "needs_agent": False, "relayed": True}
            relayed_everything = ns["matched"]
        else:
            relayed_everything = ""
    else:
        relayed_everything = ""

    # A "never call (again)" stop in its own clause, next to other words ("not interested, never call again",
    # "she said not interested and never call again"): a neutral clause beside it never cancels it. Passed on by
    # the agent it's a yes; from anyone else, a question for the agent.
    for ws in sentences:
        joined = " ".join(ws)
        m = _NEVER_CONTACT.search(joined)
        if not m:
            continue
        before, after = joined[:m.start()].split(), joined[m.end():].split()
        if any(w in _RELAY_DENIED for w in before[-3:]) or any(w in _RELAY_LIMITS for w in after):
            continue
        # A certain stop needs a person after the verb ("never call him", "never text me") or "again"/"anymore",
        # and, passed on by the agent, someone saying it ("she said", "he asked"). "Never call it an investment",
        # "never text and drive" or "I never call back numbers I don't know" are only a question for the agent.
        aimed = bool(m.group("who") or m.group("again"))
        reported = any(w.group(1) not in ("i", "we", "you", "i'd", "i'll")
                       for w in re.finditer(r"\b([\w']+)\s+(?:said|says|asked|asks|told|tells|wants|wanted|let me know|"
                                            r"made it clear)\b", " ".join(_norm_words(raw))))
        if relayed and aimed and reported:
            return {"opt_out": "yes", "matched": m.group(0), "needs_agent": False, "relayed": True}
        return {"opt_out": "maybe", "matched": m.group(0), "needs_agent": True}

    # maybe: a keyword or stop phrase somewhere inside a longer message.
    padded = " " + " ".join(words) + " "
    for kw in sorted(whole_set, key=lambda k: -len(k)):
        if (" " + kw + " ") in padded:
            return {"opt_out": "maybe", "matched": kw, "needs_agent": True}
    for phrase in SOFT_OPTOUT_PHRASES:
        key = " ".join(_norm_words(phrase))
        if key and (" " + key + " ") in padded:
            return {"opt_out": "maybe", "matched": key, "needs_agent": True}
    if len(words) >= 3 and all(len(w) == 1 for w in words):
        spelled = "".join(words)
        if spelled in whole_set or spelled in ("stop", "quit", "end", "alto", "baja"):
            return {"opt_out": "maybe", "matched": spelled, "needs_agent": True}
    typo = [w for w in words if w.startswith(("stop", "unsub", "optout")) and w not in _REAL_STOP_WORDS]
    if len(words) <= 5 and typo:
        return {"opt_out": "maybe", "matched": typo[0], "needs_agent": True}  # "STOPP", "unsubscibe": a typo
    if len(words) <= 5 and any(w in _NEGATIONS for w in words) and any(w in _CONTACT_WORDS for w in words):
        return {"opt_out": "maybe", "matched": " ".join(words), "needs_agent": True}
    if _STOP_SIGN in raw:
        return {"opt_out": "maybe", "matched": "stop sign", "needs_agent": True}
    if relayed_everything:
        # An everything-stop passed on is never a "no" (re-gate 5, W10); meeting notes and the opt-out tool read
        # every other stop word with note_stop (D58).
        return {"opt_out": "maybe", "matched": relayed_everything, "needs_agent": True}
    return {"opt_out": "no", "matched": "", "needs_agent": False}


def find_people_by_name(data_dir, name) -> List[Dict[str, object]]:
    """Everyone whose full name matches (case, accents and extra spaces
    ignored), households first. One entry per person, even when they have
    more than one record."""
    from . import identity
    return [p.record for p in identity.find_by_name(data_dir, name)]


OPT_OUT_CHANNELS = ("all",) + CHANNELS


def channels_for(channel: str) -> List[str]:
    channel = (channel or "all").strip().lower()
    if channel not in OPT_OUT_CHANNELS:
        raise ValueError("channel must be one of: " + ", ".join(OPT_OUT_CHANNELS))
    return list(CHANNELS) if channel == "all" else [channel]


def parse_now(value, zone=None) -> Optional[datetime]:
    """--now for the record tools: the moment to treat as "now", as aware UTC.
    None when value is blank (use this computer's clock). A time with no zone
    is read in `zone` (the agent's). Raises ValueError when it can't be read."""
    if value is None or str(value).strip() == "":
        return None
    if isinstance(value, datetime):
        dt = to_instant(value, zone)
    else:
        text = str(value).strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}$", text):
            text += "T12:00:00"
        dt = to_instant(text, zone)
    if dt is None:
        raise ValueError("I can't read the time %r for --now. Use a time like 2026-11-16T09:10:00-05:00." % value)
    return dt


def _parse_when(value, zone, now: Optional[datetime] = None) -> datetime:
    """When the person opted out (or said yes), as aware UTC. A date alone
    means the end of that day in the agent's zone (so a same-day consent line
    never outranks it), but never later than now. `now` is --now when given,
    else this computer's clock."""
    now = now or datetime.now(timezone.utc)
    if value is None or value == "":
        return now
    if isinstance(value, datetime):
        return min(to_instant(value, zone) or now, now)
    text = str(value).strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", text):
        text += "T23:59:59"
    dt = to_instant(text, zone)
    if dt is None:
        raise ValueError("I can't read the date %r. Use a date like 2026-11-15 or 2026-11-15T14:30." % value)
    return min(dt, now)  # never dated later than the moment it's recorded


def _rewrite_csv(path: Path, change) -> int:
    """Read a CSV, let change(row) edit rows in place (returning True when it
    changed one), and save the whole file safely when anything changed.
    Keeps the header, its order and extra columns. Returns rows changed."""
    from . import paths
    with paths.file_lock(path):
        text = _decode(_read_bytes(path), path)
        lines = text.splitlines(True)
        start = 0
        while start < len(lines) and _blank(lines[start]):
            start += 1
        if start >= len(lines):
            return 0
        delimiter = _sniff_delimiter(lines[start])
        reader = csv.reader(io.StringIO("".join(lines[start:]).lstrip("﻿"), newline=""), delimiter=delimiter)
        header = [h.strip().lstrip("﻿") for h in next(reader)]
        rows = [cells for cells in reader]
        changed = 0
        for cells in rows:
            if not cells or all(not c.strip() for c in cells):
                continue
            row = {k: (cells[i] if i < len(cells) else "") for i, k in enumerate(header)}
            if change(row):
                changed += 1
                for i, k in enumerate(header):
                    if i < len(cells):
                        cells[i] = row[k]
                    else:
                        cells.extend([""] * (i - len(cells) + 1))
                        cells[i] = row[k]
        if changed:
            buf = io.StringIO()
            writer = csv.writer(buf, lineterminator="\n", delimiter=delimiter)
            writer.writerow(header)
            for cells in rows:
                writer.writerow(cells)
            paths.write_text_safely(path, buf.getvalue())
        return changed


_KEY_VALUE_LINE = re.compile(r"^(\s*)([A-Za-z_][A-Za-z0-9_\-]*)\s*:(.*)$")


def _set_household_consent_no(data_dir, slug: str, person_id: str, channels: List[str], day: str = "",
                              said: str = "") -> List[str]:
    """Set consent_<channel>: no in this person's ```person block. With the stop's day, the channel's
    _date becomes that day and _source "opted out: <their words>", and a _wording_ref or _phone line
    that's there is blanked, so the block never shows a "no" next to the old yes's date, form and
    wording. Returns the keys changed."""
    values = _household_no_values(data_dir, slug, person_id, channels, day, said)
    return _set_household_fields(data_dir, slug, person_id, values)


def _household_no_values(data_dir, slug: str, person_id: str, channels: List[str], day: str = "",
                         said: str = "") -> Dict[str, str]:
    """The values a stop writes on a person block (see _set_household_consent_no), so the tool can say
    exactly what it set (wave 1 review finding 5)."""
    values: Dict[str, str] = {}
    try:
        block = (_household_block(data_dir, slug, person_id) or {}) if day else {}
    except UnreadableFileError:
        block = {}
    for ch in channels:
        values["consent_" + ch] = "no"
        if day:
            values["consent_%s_date" % ch] = day
            values["consent_%s_source" % ch] = _block_value("opted out: " + (said or "stop"))
            for extra in ("wording_ref", "phone"):
                if "consent_%s_%s" % (ch, extra) in block:
                    values["consent_%s_%s" % (ch, extra)] = ""
    return values


def _set_household_fields(data_dir, slug: str, person_id: str, values: Dict[str, str]) -> List[str]:
    """Set flat key: value lines in this person's ```person block (replacing the
    line when the key is there, adding it before the closing fence when not).
    Returns the keys changed."""
    from . import paths
    hh = Path(data_dir) / "clients" / slug / "household.md"
    if not hh.is_file() or not person_id:
        return []
    with paths.file_lock(hh):
        text = read_text(hh)
        newline = "\r\n" if "\r\n" in text else "\n"
        lines = text.splitlines()
        inside, start, block_id = None, -1, ""
        changed: List[str] = []
        i = 0
        while i < len(lines):
            line = lines[i]
            if inside is None:
                m = _FENCE_OPEN.match(line)
                if m:
                    inside, start, block_id = m.group(1).lower(), i, ""
            elif _FENCE_CLOSE.match(line):
                if inside == "person":
                    body = parse_key_values(lines[start + 1:i])
                    if str(body.get("person_id") or "").strip() == person_id:
                        seen = set()
                        for j in range(start + 1, i):
                            m2 = _KEY_VALUE_LINE.match(lines[j])
                            if m2 and m2.group(2) in values:
                                key = m2.group(2)
                                seen.add(key)
                                if str(parse_scalar(m2.group(3)) or "").strip().lower() != values[key]:
                                    lines[j] = ("%s%s: %s" % (m2.group(1), key, values[key])).rstrip()
                                    changed.append(key)
                        add = [k for k in values if k not in seen]
                        if add:
                            lines[i:i] = [("%s: %s" % (k, values[k])).rstrip() for k in add]
                            changed.extend(add)
                            i += len(add)
                inside = None
            i += 1
        if changed:
            paths.write_text_safely(hh, newline.join(lines) + (newline if text.endswith(("\n", "\r")) else ""))
        return changed


# Words in a lead's next_step that name a channel ("text", "call", "newsletter").
_NEXT_STEP_CHANNEL_WORDS = {
    "sms": ("text", "texts", "texting", "sms", "mms"),
    "call": ("call", "calls", "phone", "ring", "dial", "voicemail", "vm"),
    "email": ("email", "emails", "e-mail", "newsletter", "newsletters"),
    "whatsapp": ("whatsapp",),
}


def next_step_channels(next_step) -> List[str]:
    """The channels a lead's next_step names, in channel order ("text today" is ["sms"])."""
    words = set(re.findall(r"[a-z][a-z\-]*", str(next_step or "").lower()))
    return [ch for ch in CHANNELS if words & set(_NEXT_STEP_CHANNEL_WORDS.get(ch, ()))]


def _lead_row_changes(row: Dict[str, str], channels: List[str], set_status: bool,
                      sales_stop: Optional[bool] = None) -> Dict[str, str]:
    """What an opt-out changes on one lead row: consent_sms / consent_call to
    no for the channels given, status to opted_out when set_status (only a
    stop on every channel: status opted_out means every channel), and a
    next_step that names a stopped channel to "stopped: <channel>" (its date
    blanked), so no call list picks it up. For a lead every message is sales,
    so any stop but an email unsubscribe (sales_stop) ends the sales next step
    on every channel, even when the status stays as it was."""
    if sales_stop is None:
        sales_stop = set_status
    out: Dict[str, str] = {}
    for c in ("consent_" + ch for ch in channels if ch in ("sms", "call")):
        if c in row and (row.get(c) or "").strip().lower() != "no":
            out[c] = "no"
    if set_status and "status" in row and (row.get("status") or "").strip().lower() != "opted_out":
        out["status"] = "opted_out"
    stopped = list(CHANNELS) if (set_status or sales_stop) else [ch for ch in channels if ch == "email"]
    step = (row.get("next_step") or "").strip()
    if "next_step" in row and step and not step.lower().startswith("stopped:"):
        named = [ch for ch in next_step_channels(step) if ch in stopped]
        if named:
            out["next_step"] = "stopped: " + ", ".join(named)
            if (row.get("next_step_date") or "").strip():
                out["next_step_date"] = ""
    return out


def _set_lead_opted_out(data_dir, lead_id: str, channels: List[str], set_status: bool,
                        values: Optional[Dict[str, str]] = None, sales_stop: Optional[bool] = None) -> List[str]:
    """On this lead's row in leads/open-leads.csv: consent_sms / consent_call
    to no for the channels given, status to opted_out when set_status (so
    lists built from status and next_step_date skip them too), and a
    next_step that names a stopped channel to "stopped: <channel>".
    values, when given, collects {column: new value}."""
    path = Path(data_dir) / lead_file_of(data_dir, lead_id)
    if not path.is_file() or not lead_id:
        return []
    changed: List[str] = []

    def change(row):
        if (row.get("lead_id") or "").strip() != lead_id:
            return False
        diff = _lead_row_changes(row, channels, set_status, sales_stop)
        for k, v in diff.items():
            row[k] = v
            changed.append(k)
            if values is not None:
                values[k] = v
        return bool(diff)

    _rewrite_csv(path, change)
    return changed


def _set_lead_consent_no(data_dir, lead_id: str, channels: List[str]) -> List[str]:
    """Set consent_sms / consent_call to no on this lead's row in leads/open-leads.csv."""
    return _set_lead_opted_out(data_dir, lead_id, channels, False)


def set_dnc_status(data_dir, person: Dict[str, object], value: str, dry_run: bool = False) -> List[str]:
    """Set dnc_status on this person's own record (lead row or ```person
    block). Never makes it less strict: internal stays internal, and a
    registry value ("national", "state") never replaces internal. Returns
    ["dnc_status"] when it changed (or would change, with dry_run), else []."""
    from . import identity
    value = str(value or "").strip().lower()
    current = str((person or {}).get("dnc_status") or "").strip().lower()
    if not person or not value:
        return []
    new = identity.stricter_dnc([current, value])
    if new == current:
        return []
    pid = str(person.get("person_id") or "").strip()
    if dry_run:
        return ["dnc_status"] if pid else []
    root = Path(data_dir)
    if person.get("source") == "household":
        return _set_household_fields(root, str(person.get("household_slug") or ""), pid, {"dnc_status": new})
    if person.get("source") == "lead":
        path = root / lead_file_of(root, pid)
        if not path.is_file() or not pid:
            return []

        def change(row):
            if (row.get("lead_id") or "").strip() != pid or "dnc_status" not in row:
                return False
            if row["dnc_status"].strip().lower() == new:
                return False
            row["dnc_status"] = new
            return True

        return ["dnc_status"] if _rewrite_csv(path, change) else []
    return []


def set_dnc_internal(data_dir, person: Dict[str, object], dry_run: bool = False) -> List[str]:
    """Mark this person dnc_status: internal (on the agent's own do-not-call list) in their own record."""
    return set_dnc_status(data_dir, person, "internal", dry_run=dry_run)


# Which consent channels an opt-out on each channel revokes. A STOP on texts
# revokes texts; the marketing stop it also puts on every other channel
# comes from the opt-out line itself (see opt_out_status, decision D10).
_REVOKES = {"all": list(CHANNELS), "sms": ["sms"], "call": ["call"], "email": ["email"], "whatsapp": ["whatsapp"]}

EFFECT_WORDS = {
    "all": "This stops every message to them on every channel, service messages included.",
    "sms": "This stops every text to them, service texts included, and all marketing and sales messages on "
           "every channel. A service email or call to a client can still go.",
    "whatsapp": "This stops every WhatsApp message to them, service ones included, and all marketing and sales "
                "messages on every channel. A service email or call to a client can still go.",
    "call": "This stops every call to them, service calls included, and all marketing and sales messages on "
            "every channel. A service email or text to a client can still go.",
    "email": "This stops marketing email to them. A service email to a client (a policy or payment matter) can "
             "still go, and so can texts and calls they agreed to.",
}


def _keys_for_channel(channel: str, pid: str, phone_k: str, email_k: str) -> List[str]:
    """Which of the person's keys go on a line for this channel: their id and
    phone for texts, calls and WhatsApp, their id and email for email, and
    every key once for "all". Never an email under a text or call line, or a
    phone under an email line."""
    if channel == "all":
        wanted = [pid, phone_k, email_k]
    elif channel == "email":
        wanted = [pid, email_k]
    else:
        wanted = [pid, phone_k]
    out: List[str] = []
    for k in wanted:
        k = str(k or "").strip()
        if k and k not in out:
            out.append(k)
    return out


def stops_on_file(data_dir, who, channels: List[str], zone=None) -> Optional[Dict[str, object]]:
    """When the dated lines in the logs already stop everything these opt-out
    channels would stop, the stop that does it ({"channel", "time", "text",
    "file"}); else None. Only the logs count here (what a record's status says
    isn't a dated line), and a later "granted" line that reopened a channel
    means it isn't covered. Raises UnreadableFileError when a log can't be read."""
    deciding = None
    for ch in channels:
        for c in (CHANNELS if ch == "all" else [ch]):
            st = opt_out_status(data_dir, c, who, zone=zone, logs_only=True)
            if c == "email" and ch == "email":
                # An email stop is covered only by a stop on email itself (or all): a call or text stop stops
                # marketing email too, but the person's own "no email" still needs its line, so a service email
                # to them is held as well (meetings, and the follow-up rule).
                by0 = st.get("by") or {}
                need = st["all_messages"] or (st["marketing"] and stop_channel_name(by0.get("channel")) in
                                              ("email", "all"))
            else:
                need = st["all_messages"]
            if not need:
                return None
            by = st.get("by") or {}
            if deciding is None or str(by.get("time") or "") > str(deciding.get("time") or ""):
                deciding = {"channel": by.get("channel") or "", "time": by.get("time") or "",
                            "text": by.get("text") or "", "file": by.get("file") or ""}
    return deciding


def record_opt_out(data_dir, person: Optional[Dict[str, object]] = None, person_id=None, phone=None, email=None,
                   channel="all", text: str = "", source: str = "", when=None,
                   dry_run: bool = False, now=None) -> Dict[str, object]:
    """Record that someone opted out, everywhere the safety checks look.

    - logs/opt-outs.csv: one line per opt-out channel for each way we know
      the person that fits the channel (their id, plus the phone for texts,
      calls and WhatsApp, the email for email, and every key once for
      "all"), so it still matches after the lead becomes a client with a
      new id, and an email never sits on a text line.
    - logs/consent-log.csv: a "revoked" line for each channel it revokes.
    - Their own record: consent set to no (lead row: texts and calls, plus
      status opted_out only for a stop on every channel, and a next_step
      that names a stopped channel becomes "stopped: <channel>", every
      channel for any stop but an email unsubscribe; household file: the
      channels revoked).

    When the logs already stop everything this would stop (a stop on texts
    after "all" is on file, say), no log line is written: already is set to
    the stop on file, and only their record is brought in line if it lags.

    channel: "all", "sms", "call", "email" or "whatsapp", or a list of them
    (an internal do-not-call flag is ["call", "sms"]). What each does is in
    EFFECT_WORDS (decision D10). person: a dict from get_person() when
    they're in the records; else give person_id, phone or email.

    Times: the opt-out is dated when it happened (`when`, default now; a
    date alone is the end of that day, never later than now). `now` (an ISO
    time or datetime, the --now of the tools) stands in for this computer's
    clock. Lines are written in UTC with a Z.

    Returns what was (or, with dry_run, would be) written:
      opt_out_rows, consent_rows, keys, channels, profile_updated,
      profile_values ({field: new value}), profile_file, profile_error
      (plain words, "" when fine), written_to, already (the stop on file, or
      None), later_grants (consent lines dated after this opt-out that keep
      a channel open: the agent must say which came first), and, when
      written, verified ({channel: True when the stop is in force}) and
      protected (all of them True).
    A failure to update their record (the lead list open in Excel) doesn't
    undo the log lines: it's reported in profile_error.
    Raises ValueError for a bad channel or date, or when nothing identifies the person.
    """
    from . import identity
    raw_channels = channel if isinstance(channel, (list, tuple)) else [channel or "all"]
    opt_channels: List[str] = []
    for ch in raw_channels:
        ch = str(ch or "all").strip().lower()
        channels_for(ch)  # raises ValueError for a channel we don't know
        if ch not in opt_channels:
            opt_channels.append(ch)
    if "all" in opt_channels:
        opt_channels = ["all"]
    revokes: List[str] = []
    for ch in opt_channels:
        revokes.extend(c for c in _REVOKES[ch] if c not in revokes)
    zone = _zone(agent_zone_name(data_dir))
    now_dt = parse_now(now, zone)
    moment = _parse_when(when, zone, now_dt)
    stamp = utc_stamp(moment)
    processed = utc_stamp(now_dt)
    pid = str((person or {}).get("person_id") or person_id or "").strip()
    keys: List[str] = []
    phone_k = identity.phone_key(phone) or identity.phone_key((person or {}).get("phone"))
    email_k = identity.email_key(email) or identity.email_key((person or {}).get("email"))
    for k in (pid, phone_k, email_k):
        k = str(k or "").strip()
        if k and k not in keys:
            keys.append(k)
    if not keys:
        raise ValueError("I need a person id, phone number or email to record an opt-out.")
    for ch in opt_channels:
        if not _keys_for_channel(ch, pid, phone_k, email_k):
            raise ValueError("To record a stop on %s I need their phone number or their id in your records, not "
                             "only an email address." % _CHANNEL_WORDS.get(ch, ch) if ch != "email" else
                             "To record an email unsubscribe I need their email address or their id in your "
                             "records, not only a phone number.")
    said = " ".join(str(text or "").split())  # one line, never a line break inside a log cell
    src = " ".join(str(source or "").split()) or ("inbound text" if said else "agent said")
    opt_rows = [{"timestamp": stamp, "person_id": k, "channel": ch, "keyword_or_text": said or src,
                 "processed_at": processed} for ch in opt_channels for k in _keys_for_channel(ch, pid, phone_k, email_k)]
    consent_rows = []
    for ch in revokes:
        ch_keys = _keys_for_channel(ch, pid, phone_k, email_k)
        if ch_keys:
            consent_rows.append({"timestamp": stamp, "person_id": ch_keys[0], "channel": ch, "action": "revoked",
                                 "source": "opt-out: " + src, "wording_ref": ""})
    # A lead's status opted_out means every channel, so only a stop on every channel sets it (round 9). A stop
    # on some channels (a STOP to a text) still ends every sales next step on their row: a lead only gets sales.
    lead_status = "all" in opt_channels or set(CHANNELS) <= set(revokes)
    sales_stop = any(ch != "email" for ch in opt_channels)
    result: Dict[str, object] = {"opt_out_rows": opt_rows, "consent_rows": consent_rows, "keys": keys,
                                 "channels": opt_channels, "revokes": revokes,
                                 "profile_updated": [], "profile_values": {}, "profile_file": "",
                                 "profile_error": "", "written_to": [], "later_grants": [], "already": None}
    if person and person.get("source") == "household":
        result["profile_file"] = "clients/%s/household.md" % person.get("household_slug")
    elif person and person.get("source") == "lead":
        result["profile_file"] = lead_file_of(data_dir, person.get("person_id"))

    # Consent lines dated after this opt-out keep their channel open (decision
    # D10: order by when things happened). Say so instead of claiming the
    # person is protected.
    who = person_for(data_dir, person, person_id=pid or None, phone=phone_k or None, email=email_k or None)
    for k in keys:
        if not who.matches_cell(k):
            if identity.phone_keys(k):
                who.phones.append(identity.phone_key(k))
            elif identity.email_keys(k):
                who.emails.append(identity.email_key(k))
            else:
                who.ids.append(k)
    stop_probe = _Event("stop", "opt-out", "all", moment, 0, {}, "")
    affected = set()
    for ch in opt_channels:
        affected.update(c for c in CHANNELS if _effect(ch, c))
    later = []
    try:
        timeline = _timeline(data_dir, who, zone)
    except UnreadableFileError as exc:
        # Can't read the logs to compare. Never let that stop the opt-out
        # being saved: append_csv puts it in the overflow file if it must.
        timeline = []
        result["read_problem"] = "%s %s" % (exc.reason, exc.fix)
    for ev in timeline:
        if ev.kind == "grant" and ev.channel in affected and _after(ev, stop_probe):
            later.append({"channel": ev.channel, "time": ev.stamp(), "source": (ev.row.get("source") or "").strip(),
                          "wording_ref": (ev.row.get("wording_ref") or "").strip()})
    result["later_grants"] = later

    # Already on file? Then nothing new goes in the logs (iteration 9).
    if not result.get("read_problem") and not later:
        try:
            result["already"] = stops_on_file(data_dir, who, opt_channels, zone)
        except UnreadableFileError:
            result["already"] = None  # can't tell: record it again, which is the safe side
    if result["already"]:
        result["opt_out_rows"], result["consent_rows"] = [], []
        opt_rows, consent_rows = [], []

    if dry_run:
        if person and person.get("source") == "household":
            slug = str(person.get("household_slug") or "")
            values = _household_no_values(data_dir, slug, pid, revokes, day=_agent_day(moment, zone),
                                          said=said or src)
            try:
                block = _household_block(data_dir, slug, pid) or {}
            except UnreadableFileError:
                block = {}
            values = {k: v for k, v in values.items() if str(block.get(k) if block.get(k) is not None else "") != v}
            result["profile_updated"] = list(values)
            result["profile_values"] = values
        elif person and person.get("source") == "lead":
            try:
                row = _lead_row(data_dir, pid)
            except UnreadableFileError:
                row = None
            if row is not None:
                result["profile_values"] = _lead_row_changes(row, revokes, lead_status, sales_stop)
            else:
                result["profile_values"] = {k: "no" for k in ("consent_" + ch for ch in revokes if ch in ("sms", "call"))}
                if lead_status and str(person.get("status") or "") != "opted_out":
                    result["profile_values"]["status"] = "opted_out"
            result["profile_updated"] = list(result["profile_values"])
        return result
    root = Path(data_dir)
    written = []
    for row in opt_rows:
        written.append(str(append_csv(root / "logs" / "opt-outs.csv", row)))
    for row in consent_rows:
        written.append(str(append_csv(root / "logs" / "consent-log.csv", row)))
    result["written_to"] = sorted(set(os.path.relpath(w, str(root)).replace(os.sep, "/") for w in written))
    try:
        if person and person.get("source") == "household":
            slug = str(person.get("household_slug") or "")
            values = _household_no_values(root, slug, pid, revokes, day=_agent_day(moment, zone), said=said or src)
            result["profile_updated"] = _set_household_fields(root, slug, pid, values)
            result["profile_values"] = {k: values[k] for k in result["profile_updated"]}
        elif person and person.get("source") == "lead":
            values: Dict[str, str] = {}
            result["profile_updated"] = _set_lead_opted_out(root, pid, revokes, lead_status, values, sales_stop)
            result["profile_values"] = values
    except (OSError, UnreadableFileError, TimeoutError) as exc:
        result["profile_error"] = (
            "The opt-out is saved in the logs, so it counts now. I couldn't also mark it in %s (%s), because it's "
            "open in another program or can't be changed right now. Close it and run this again to update it."
            % (result["profile_file"] or "their record", exc.__class__.__name__))
    # Check it took: read everything back the way the safety checks will.
    verified = {}
    try:
        for ch in opt_channels:
            for c in (CHANNELS if ch == "all" else [ch]):
                st = opt_out_status(root, c, who, zone=zone)
                verified[c] = bool(st["marketing"] if c == "email" and ch != "all" else st["all_messages"])
    except UnreadableFileError as exc:
        # A log can't be read, so every check fails closed and holds every
        # send until it's fixed: nothing goes to them in the meantime.
        verified = {c: True for ch in opt_channels for c in (CHANNELS if ch == "all" else [ch])}
        result["read_problem"] = "%s %s" % (exc.reason, exc.fix)
    result["verified"] = verified
    result["protected"] = all(verified.values())
    return result


def _lead_row(data_dir, lead_id: str) -> Optional[Dict[str, str]]:
    """This lead's row from the first lead list that has it (lead_files order), or None."""
    if not lead_id:
        return None
    for path in lead_files(data_dir):
        if not path.is_file():
            continue
        for row in read_csv(path):
            if (row.get("lead_id") or "").strip() == lead_id:
                return dict(row)
    return None


# ---------------------------------------------------------------- new consent and Do Not Call (iteration 9)


def _block_value(value: str) -> str:
    """A value for a "key: value" line in a person block, quoted when the
    plain form wouldn't read back the same (a " #" would start a comment)."""
    v = " ".join(str(value or "").split())
    if not v:
        return ""
    if ("#" in v or v[0] in "'\"[" or v.lower() in ("true", "false", "null", "~")) and '"' not in v:
        return '"%s"' % v
    return v


def _household_block(data_dir, slug: str, person_id: str) -> Optional[Dict[str, object]]:
    """The flat keys of this person's own ```person block, as written (no CRM merged in), or None."""
    hh = Path(data_dir) / "clients" / slug / "household.md"
    if not slug or not person_id or not hh.is_file():
        return None
    _fm, body = split_frontmatter(read_household_text(hh))
    for raw in parse_blocks(body, "person"):
        if str(raw.get("person_id") or "").strip() == person_id:
            return raw
    return None


def _agent_day(moment: datetime, zone) -> str:
    """The day a moment falls on in the agent's zone (this computer's when unknown)."""
    try:
        return (moment.astimezone(zone) if zone is not None else moment.astimezone()).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return moment.strftime("%Y-%m-%d")


def rekey_stops(data_dir, person: Optional[Dict[str, object]] = None, person_id=None, now=None,
                dry_run: bool = False) -> Dict[str, object]:
    """Write every stop kept about this person again under each phone and email they have that fits its
    channel (phones for texts, calls and WhatsApp, emails for email, both for all), keeping the stop's
    own time and words. Lines already there aren't written twice. Used before a household is removed, so a
    stop kept only under a person id, or under one number, keeps matching every number and email.
    Nothing else changes. Returns {"rows", "written_to"}."""
    from . import identity

    who = person_for(data_dir, person, person_id=person_id)
    if not who.found:
        raise ValueError("I couldn't find %s in your records." % (person_id or "them"))
    zone = _zone(agent_zone_name(data_dir))
    processed = utc_stamp(parse_now(now, zone))
    path = Path(data_dir) / "logs" / "opt-outs.csv"
    rows = [r for r in read_csv(path) if who.matches_cell(r.get("person_id", ""))]
    have = set()
    for r in rows:
        cell = (r.get("person_id") or "").strip()
        key = identity.phone_key(cell) or identity.email_key(cell)
        if key:
            have.add(((r.get("channel") or "").strip().lower() or "all", key, (r.get("timestamp") or "").strip()))
    new: List[Dict[str, str]] = []
    for r in rows:
        ch = (r.get("channel") or "").strip().lower() or "all"
        stamp = (r.get("timestamp") or "").strip()
        keys = (list(who.phones) if ch != "email" else []) + (list(who.emails) if ch in ("email", "all") else [])
        for k in keys:
            if (ch, k, stamp) in have:
                continue
            have.add((ch, k, stamp))
            new.append({"timestamp": stamp, "person_id": k, "channel": ch,
                        "keyword_or_text": (r.get("keyword_or_text") or "").strip(), "processed_at": processed})
    written = []
    if not dry_run:
        for row in new:
            written.append(str(append_csv(path, row)))
    return {"rows": new, "written_to": sorted(set(os.path.relpath(w, str(data_dir)).replace(os.sep, "/")
                                                    for w in written))}


GRANT_CHANNELS = CHANNELS


def record_consent_grant(data_dir, person: Dict[str, object], channel: str, source: str, when=None,
                         wording_ref: str = "", now=None, dry_run: bool = False, phone: str = "") -> Dict[str, object]:
    """Record new consent for one channel ("New consent after a stop").

    - logs/consent-log.csv: one "granted" line, dated when they said yes, in
      UTC with a Z (`when`, default now; a date alone is the START of that
      day, so it never outranks a stop said later that day).
    - Their own record: that channel's consent set to yes with its date and
      source (household block: consent_<ch>, _date, _source, _wording_ref;
      lead row: consent_sms / consent_call with consent_date,
      consent_source and consent_wording_ref, which is blanked when this yes
      has no wording, never left with an older one; when the row's other
      channel already has a yes with other proof, those three shared columns
      stay with it and only consent_<ch> is set). A lead's email and
      WhatsApp consent live in the log only. A lead's yes for texts or calls
      counts for the number on the lead row (identity pins it there).

    person: a dict from get_person() (they must be in the records).
    wording_ref: only when they agreed through that written wording and it's
    on rules/consent-wording.md (the list's own spelling is used).
    Raises ValueError (plain words) for a bad channel, no source, a wording
    reference that isn't on the list, a time that can't be read, or a yes
    dated at or before a stop on this channel that still stands (it could
    never reopen anything).

    Returns {"row", "record_updated", "record_values", "record_file",
    "record_error", "written_to", "status" (opt_out_status for the channel
    afterwards; with dry_run, as it would be), "open" (True when nothing
    stops this channel any more), "reopened" (True only when a stop reached
    this channel before and this yes opened it again), "dnc_status",
    "proof_kept_for" (on a lead row whose other channel already has a yes
    with other proof: that channel; the shared date, source and wording
    columns stay with it and this yes's proof is in the log only)}.
    """
    ch = str(channel or "").strip().lower()
    ch = {"text": "sms", "texts": "sms", "calls": "call", "phone": "call", "e-mail": "email"}.get(ch, ch)
    if ch not in GRANT_CHANNELS:
        raise ValueError("Consent is given one channel at a time: use sms, call, email or whatsapp.")
    if not person or not str(person.get("person_id") or "").strip():
        raise ValueError("I need a person in your records to record their consent. Add them as a lead first.")
    src = " ".join(str(source or "").split())
    if not src:
        raise ValueError("Say where the yes came from with --source, in plain words (\"inbound email asking for "
                         "her review\", \"said yes on a call 11/16\", \"texted START\").")
    ref = " ".join(str(wording_ref or "").split())
    if ref:
        from .compliance import _data as cdata
        wordings = cdata.consent_wordings(data_dir)
        if wordings is None:
            raise ValueError("I can't open your consent wording list (rules/consent-wording.md), so I can't confirm "
                             "%s is on it. Leave --wording-ref out, or fix the list first." % ref)
        match = next((k for k in wordings if k.lower() == ref.lower()), None)
        if match is None:
            raise ValueError("%s isn't on your consent wording list (rules/consent-wording.md). Only use a wording "
                             "reference when they agreed through that exact wording; otherwise leave it out." % ref)
        ref = match
    zone = _zone(agent_zone_name(data_dir))
    now_dt = parse_now(now, zone) or datetime.now(timezone.utc)
    text = "" if when is None else str(when).strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", text):
        text += "T00:00:00"
    moment = _parse_when(text or None, zone, now_dt)
    if ref:
        # Decision D19: the wording has to have been in use when and where they agreed.
        from .compliance import _data as cdata
        fit = cdata.wording_fit(cdata.consent_wording_rows(data_dir), ref, moment.astimezone(zone).date(), src)
        row_ = fit.get("row") or {}
        if fit["problem"] == "before_wording":
            raise ValueError("%s is dated %s on your consent wording list, and this yes is from %s, so it can't be the wording "
                             "they agreed to. Use the reference of the wording they really saw, or leave --wording-ref out."
                             % (ref, row_.get("date_text"), moment.astimezone(zone).date().isoformat()))
        if fit["problem"] == "source_mismatch":
            raise ValueError("%s is listed as used on \"%s\", and this yes came from \"%s\". Use the reference of the wording on "
                             "that form, add the place to the row's \"Used on\" if %s really was there, or leave --wording-ref out."
                             % (ref, row_.get("used_on"), src, ref))
    pid = str(person.get("person_id") or "").strip()
    row = {"timestamp": utc_stamp(moment), "person_id": pid, "channel": ch, "action": "granted",
           "source": src, "wording_ref": ref}
    who = person_for(data_dir, person)
    probe = _Event("grant", "consent-log", ch, moment, 0, row, "logs/consent-log.csv", src)
    timeline = _timeline(data_dir, who, zone)
    for ev in timeline:
        if ev.kind != "stop" or ev.src not in ("opt-out", "consent-log") \
                or stop_channel_name(ev.channel) not in (ch, "all"):
            continue
        if not _after(probe, ev):
            raise ValueError("That yes is dated %s, which isn't after their stop on %s (%s), so it couldn't reopen "
                             "anything and I didn't write it. If they said yes after the stop, give that time with "
                             "--date." % (row["timestamp"], ev.stamp() or "a date I can't read", ev.text or ev.file))
    day = _agent_day(moment, zone)
    # Was there a stop reaching this channel before this yes? Only then can the yes "reopen" anything.
    reaching = [ev for ev in timeline if ev.kind == "stop" and _effect(ev.channel, ch)]
    result: Dict[str, object] = {"row": row, "record_updated": [], "record_values": {}, "record_file": "",
                                 "record_error": "", "written_to": [], "dnc_status": "", "proof_kept_for": ""}
    values: Dict[str, str] = {}
    if person.get("source") == "household":
        result["record_file"] = "clients/%s/household.md" % person.get("household_slug")
        try:
            block = _household_block(data_dir, str(person.get("household_slug") or ""), pid) or {}
        except UnreadableFileError:
            block = {}
        values = {"consent_" + ch: "yes", "consent_%s_date" % ch: day, "consent_%s_source" % ch: _block_value(src)}
        if ch in ("sms", "call", "whatsapp"):
            from . import identity
            number = identity.phone_key(phone) or identity.phone_key(block.get("phone"))
            if number:
                values["consent_%s_phone" % ch] = number  # the number this yes was given for
        if ref or str(block.get("consent_%s_wording_ref" % ch) or "").strip():
            values["consent_%s_wording_ref" % ch] = ref  # never left holding an older wording
        result["dnc_status"] = str(block.get("dnc_status") or "").strip().lower()
    elif person.get("source") == "lead":
        result["record_file"] = lead_file_of(data_dir, pid)
        try:
            lead = _lead_row(data_dir, pid) or {}
        except UnreadableFileError:
            lead = {}
        if ch in ("sms", "call"):
            values = {"consent_" + ch: "yes", "consent_date": day, "consent_source": src, "consent_wording_ref": ref}
            other = "call" if ch == "sms" else "sms"
            proof = {k: str(lead.get(k) or "").strip() for k in ("consent_date", "consent_source", "consent_wording_ref")}
            if normalize_consent_status(lead.get("consent_" + other)) == "yes" and \
                    proof != {"consent_date": day, "consent_source": src, "consent_wording_ref": ref}:
                # The row has one set of proof columns for texts and calls. They already describe the other
                # channel's yes, so they stay with it; this yes's own date, source and wording are in the
                # consent log line, which is what the check reads (wave 1 review finding 8).
                values = {"consent_" + ch: "yes"}
                result["proof_kept_for"] = other
        result["dnc_status"] = str(lead.get("dnc_status") or "").strip().lower()
    if dry_run:
        result["record_values"] = values
        result["record_updated"] = list(values)
        result["status"] = opt_out_status(data_dir, ch, who, zone=zone)
        # Open afterwards when this yes is later than every stop that reaches this channel.
        result["open"] = all(_after(probe, ev) for ev in reaching)
        result["reopened"] = bool(reaching) and bool(result["open"])
        return result
    root = Path(data_dir)
    result["written_to"] = [os.path.relpath(str(append_csv(root / "logs" / "consent-log.csv", row)),
                                            str(root)).replace(os.sep, "/")]
    try:
        if person.get("source") == "household" and values:
            result["record_updated"] = _set_household_fields(root, str(person.get("household_slug") or ""), pid,
                                                             values)
        elif person.get("source") == "lead" and values:
            changed: List[str] = []

            def change(r):
                if (r.get("lead_id") or "").strip() != pid:
                    return False
                did = False
                for k, v in values.items():
                    if k in r and (r.get(k) or "") != v:
                        r[k] = v
                        changed.append(k)
                        did = True
                return did

            _rewrite_csv(root / str(result["record_file"] or MAIN_LEADS_FILE), change)
            result["record_updated"] = changed
        result["record_values"] = {k: values[k] for k in result["record_updated"]}
    except (OSError, UnreadableFileError, TimeoutError) as exc:
        result["record_error"] = (
            "The new consent is saved in logs/consent-log.csv, so it counts now. I couldn't also mark it in %s (%s), "
            "because it's open in another program or can't be changed right now. Close it and run this again."
            % (result["record_file"] or "their record", exc.__class__.__name__))
    st = opt_out_status(root, ch, who, zone=zone)
    result["status"] = st
    result["open"] = not st["marketing"]
    result["reopened"] = bool(reaching) and bool(result["open"])
    return result


DNC_VALUES = ("internal", "national", "state", "both", "clear")


def set_dnc_value(data_dir, person: Dict[str, object], value: str, dry_run: bool = False) -> Dict[str, object]:
    """Set dnc_status on this person's own record (their lead row or ```person
    block) to exactly this value: internal (on the agent's own do-not-call
    list), national, state, both, or clear. Reads the value the record itself
    holds (not one merged in from the CRM), so a stricter CRM value never
    hides the change. A registry value can go up or down with a fresh check;
    internal never comes off here (the person asked not to be called).

    Returns {"record_file", "before", "after", "changed"}. Raises ValueError
    (plain words) for a value we don't know, internal being lowered, or a
    record with nowhere to put it.
    """
    value = str(value or "").strip().lower()
    value = {"federal": "national", "registry": "national", "dnc": "internal", "do not call": "internal",
             "none": "clear", "not listed": "clear"}.get(value, value)
    if value not in DNC_VALUES:
        raise ValueError("Do Not Call status is one of: %s." % ", ".join(DNC_VALUES))
    if not person or not str(person.get("person_id") or "").strip():
        raise ValueError("I need a person in your records to set their Do Not Call status.")
    pid = str(person.get("person_id") or "").strip()
    root = Path(data_dir)
    if person.get("source") == "household":
        slug = str(person.get("household_slug") or "")
        record_file = "clients/%s/household.md" % slug
        block = _household_block(root, slug, pid)
        if block is None:
            raise ValueError("I couldn't find %s's block in %s." % (pid, record_file))
        before = str(block.get("dnc_status") or "").strip().lower()
    elif person.get("source") == "lead":
        record_file = lead_file_of(root, pid)
        lead = _lead_row(root, pid)
        if lead is None:
            raise ValueError("I couldn't find %s in %s." % (pid, record_file))
        if "dnc_status" not in lead:
            raise ValueError("%s has no dnc_status column. Add one to the first line, then run this again."
                             % record_file)
        before = str(lead.get("dnc_status") or "").strip().lower()
    else:
        raise ValueError("%s is only in your CRM, not in your own records, so there's no row of theirs to mark. "
                         "Add them as a lead first." % pid)
    from . import identity
    if identity.dnc_rank(before) == 4 and value != "internal":
        raise ValueError("%s is on your own do-not-call list (internal), because they asked not to be called. "
                         "That doesn't come off with a registry check, so I left it. If they really asked to hear "
                         "from you again, the agent changes it in their record themselves." % pid)
    result = {"record_file": record_file, "before": before, "after": value, "changed": before != value}
    if dry_run or before == value:
        return result
    if person.get("source") == "household":
        changed = _set_household_fields(root, str(person.get("household_slug") or ""), pid, {"dnc_status": value})
    else:
        def change(row):
            if (row.get("lead_id") or "").strip() != pid or (row.get("dnc_status") or "").strip().lower() == value:
                return False
            row["dnc_status"] = value
            return True

        changed = ["dnc_status"] if _rewrite_csv(root / record_file, change) else []
    result["changed"] = bool(changed)
    return result
