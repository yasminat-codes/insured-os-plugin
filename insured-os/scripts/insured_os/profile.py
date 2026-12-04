"""The agent's own profile: read it, check it, and change one fact at a time.

Used by the agent-profile skill (and open to setup) through scripts/cli/ios_profile.py.
Standard library only, Python 3.9+.

Where things live (docs/06-data-model.md, and what setup writes):
  agent/profile.md        frontmatter: name, npn, states (one entry per licensed state:
                          state, license_number, expires), products, time_zone, dates and
                          the rest; a short "About me" body
  agent/licenses.md       a row per licensed state, and the training dates
  agent/carriers.md       a row per carrier; the writing number column is private, and this
                          is the only place a writing number is ever kept
  agent/disclaimers.md    the agent's own disclaimers, word for word
  rules/states.md         a row per state: licensed, license number, called into. Rebuilt from
                          the profile and the compliance profile on every write, so it never
                          drops a state
  rules/compliance-profile.md   states_called_into (only through calls_into here, and only once
                          the compliance profile is finished)

Rules every writer here keeps:
  - One change at a time, the rest of each file left as it was.
  - Nothing is guessed: an unknown value stays blank.
  - No Social Security number, password or bank number is ever written.
  - Writing numbers go only in agent/carriers.md. Nothing here prints one back, and no
    disclaimer, bio or profile field may hold one.
  - Replacing a license number, removing a state and any disclaimer change need the
    agent's yes (confirmed=True); without it nothing is written.
  - Nothing is ever written inside the plugin folder.
"""

from __future__ import annotations

import re
import shutil
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from insured_os import paths, records
from insured_os.compliance import rules as rules_mod

PROFILE_REL = "agent/profile.md"
LICENSES_REL = "agent/licenses.md"
CARRIERS_REL = "agent/carriers.md"
CONTRACTS_REL = "agent/contracts.md"
DISCLAIMERS_REL = "agent/disclaimers.md"
STATES_REL = "rules/states.md"
COMPLIANCE_REL = "rules/compliance-profile.md"
VOICE_REL = "agent/brand-voice.md"
WAITING_HEADING = "## States to confirm in your compliance step"

# The flat keys in agent/profile.md and what kind of value each holds.
SCALAR_KEYS = {
    "name": "text", "goes_by": "text", "agency_name": "text", "mode": "mode", "upline": "text",
    "imo": "text", "npn": "npn", "time_zone": "zone", "phone": "phone", "email": "email",
    "website": "text", "mailing_address": "text", "eo_expires": "date", "aml_completed": "date",
    "annuity_bi_training": "date", "work_hours": "text", "full_or_part_time": "text",
    # How I work (D47) and how they want the AI to work (D52).
    "role": "text", "typical_day": "text",
    "ai_mode": "choice", "answer_length": "choice", "explain_level": "choice", "check_in": "choice",
}
LIST_KEYS = ("products", "sells_by", "languages", "time_drains", "wants_off_plate")
# The allowed answers for each "choice" key (D52). Blank is always fine.
CHOICES = {
    "ai_mode": ("draft-and-ask", "do-routine-with-approval"),
    "answer_length": ("short", "detailed"),
    "explain_level": ("new", "some", "daily"),
    "check_in": ("before-each-step", "at-the-end"),
}
NESTED_KEYS = ("states", "carriers")
REQUIRED = ("name", "npn", "states", "products", "time_zone")
GOOD_TO_HAVE = ("phone", "email", "mailing_address", "eo_expires")
MODES = ("solo", "owner", "team")
PRODUCTS = ("term", "whole_life", "iul", "final_expense", "mortgage_protection", "annuity")
SOON_DAYS = 60

# Training rows in agent/licenses.md: key -> (row label, which column the date goes in).
TRAINING_ROWS = {
    "eo_expires": ("E&O insurance", "Good until"),
    "aml_completed": ("AML training", "Date done"),
    "annuity_bi_training": ("Annuity best-interest training", "Date done"),
}

_SSN = re.compile(r"(?<!\d)\d{3}[- ]\d{2}[- ]\d{4}(?!\d)")
# Short fields (a name, a number, a carrier note): the words alone are enough to refuse.
_SECRET_WORDS = re.compile(r"\b(password|passcode|passwd|pass\s*word|login\s*pin|security\s+question|"
                           r"routing\s+number|account\s+number|social\s+security|ssn)\b", re.I)
# Free text (a bio, a disclaimer): refuse only an actual value, so "the Social Security
# Administration" or "income around Social Security" can be saved.
_SECRET_VALUES = (
    (re.compile(r"\b(ssn|social\s+security\s+(number|no\.?|#))\W{0,4}[\dX*]", re.I), "a Social Security number"),
    (re.compile(r"\b(password|passcode|passwd|pin)\b\s*(:|=|\bis\b)\s*\S+", re.I), "a password"),
    (re.compile(r"\b(routing|account|acct)\s*(number|no\.?|#)?\s*:?\s*\d{4,}", re.I), "a bank number"),
)
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TOP_KEY = re.compile(r"^([A-Za-z_][A-Za-z0-9_\-]*)\s*:(.*)$")
# Where a disclaimer goes that counts as "on emails", and as "on the website".
_EMAIL_WHERE = re.compile(r"e-?mail|signature|footer|\ball\b|everywhere|every message", re.I)
_WEB_WHERE = re.compile(r"web|site|page|landing", re.I)
_LICENSE_WORD = re.compile(r"\b(lic(ense|ence)?|lic\.)\b", re.I)


class ProfileError(Exception):
    """Something the agent has to fix or decide. The message is plain words. Nothing was written."""


# ------------------------------------------------------------------ small helpers


def sensitive_reason(text, free_text: bool = False) -> str:
    """Why a value can't go in the profile files, or "" when it can.

    Short fields refuse the words themselves ("password", "SSN"). Free text (free_text=True:
    a bio, a disclaimer, notes) refuses only an actual value, so ordinary sentences about
    Social Security still save.
    """
    s = str(text or "")
    if _SSN.search(s):
        return "it looks like a Social Security number, and those never go in your files"
    if free_text:
        for pattern, what in _SECRET_VALUES:
            if pattern.search(s):
                return "it has %s in it, and passwords, bank numbers and Social Security numbers never go in your files" % what
        return ""
    m = _SECRET_WORDS.search(s)
    if m:
        return "it mentions %s, and passwords, bank numbers and Social Security numbers never go in your files" % m.group(1).lower()
    return ""


def state_code(value) -> str:
    """'fl', 'Florida', 'Fla.' -> 'FL'. '' when it isn't a US state or territory."""
    code = rules_mod.norm_state(value)
    return code if code in rules_mod.STATE_NAMES else ""


def state_name(code: str) -> str:
    return rules_mod.STATE_NAMES.get(code, code)


def _valid_date(value: str) -> bool:
    if not _DATE.match(value or ""):
        return False
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def _today(today=None) -> date:
    if isinstance(today, date):
        return today
    if today:
        return date.fromisoformat(str(today))
    return date.today()


def date_note(value: str, today=None) -> str:
    """'past' when the date has gone by, 'soon' within 60 days, else ''."""
    if not _valid_date(str(value or "")):
        return ""
    left = (date.fromisoformat(value) - _today(today)).days
    if left < 0:
        return "past"
    if left <= SOON_DAYS:
        return "soon"
    return ""


def _quote(value: str) -> str:
    """A text value in the strict YAML subset, keeping the agent's own quote marks.

    Plain text goes in double quotes. Text with a double quote or a backslash goes in single
    quotes (no escapes there). Text that would need escaping either way is refused, so the
    file stays readable by YAML tools and by the house reader alike."""
    v = " ".join(str(value).split())
    if '"' not in v and "\\" not in v:
        return '"%s"' % v
    if "'" not in v:
        return "'%s'" % v
    raise ProfileError("That mixes ' with \" or a backslash, which this file can't hold as written. "
                       "Use one kind of quote mark.")


def _plain_or_quoted(value: str) -> str:
    """For values inside the states list: bare when safe (PA-900001, 2028-06-30), quoted otherwise."""
    v = " ".join(str(value or "").split())
    if not v:
        return '""'
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9\-]*", v) or _valid_date(v):
        return v
    return _quote(v)


def _data_path(data_dir, rel: str) -> Path:
    return Path(data_dir) / rel


def _read(path: Path) -> str:
    return records.read_text(path).replace("\r\n", "\n") if path.is_file() else ""


def _write(path: Path, text: str) -> None:
    if paths.is_inside_plugin(path):
        raise ProfileError("Insured OS never saves inside the plugin folder. Use the agent's data folder.")
    if not text.endswith("\n"):
        text += "\n"
    paths.write_text_safely(path, text)


def _template(name: str) -> str:
    p = paths.plugin_root() / "templates" / name
    try:
        return p.read_text(encoding="utf-8").replace("\r\n", "\n")
    except OSError:
        return ""


# ------------------------------------------------------------------ frontmatter


def _split(text: str) -> Tuple[List[str], int, int]:
    """(lines, index of the opening ---, index of the closing ---). Raises when there's no frontmatter."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        raise ProfileError("agent/profile.md has no frontmatter block at the top (the part between --- lines), "
                           "so I didn't change it. Run setup's interview step to rebuild it.")
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return lines, 0, i
    raise ProfileError("agent/profile.md has a --- at the top but no closing --- line, so I didn't change it.")


def _key_span(lines: List[str], start: int, end: int, key: str) -> Optional[Tuple[int, int]]:
    """Where a top-level key sits: (its line, the line after its last continuation line)."""
    for i in range(start + 1, end):
        m = _TOP_KEY.match(lines[i])
        if m and m.group(1) == key:
            j = i + 1
            while j < end and (lines[j][:1] in (" ", "\t", "-") or (not lines[j].strip() and j + 1 < end
                                                                     and lines[j + 1][:1] in (" ", "\t", "-"))):
                j += 1
            return i, j
    return None


def _comment_of(rest: str) -> str:
    """The ' # comment' part of a value, with the spacing before it, or ''."""
    bare = records._strip_comment(rest)  # noqa: SLF001 - the shared YAML-subset reader
    tail = rest[len(bare):]
    if tail.strip().startswith("#"):
        return tail.rstrip() if tail.startswith(" ") else " " + tail.strip()
    return ""


def parse_list_of_maps(fm_lines: List[str], key: str) -> List[Dict[str, str]]:
    """A list under a top-level key: block items (- k: v / indented k: v), one-line {..} items,
    an inline [a, b] list or bare '- x' items (kept under the 'value' key)."""
    out: List[Dict[str, str]] = []
    inside = False
    current: Optional[Dict[str, str]] = None
    for line in fm_lines:
        if not inside:
            m = _TOP_KEY.match(line)
            if m and m.group(1) == key:
                inside = True
                rest = records._strip_comment(m.group(2)).strip()  # noqa: SLF001
                if rest.startswith("[") and rest.endswith("]"):
                    return [{"value": i} for i in records._split_inline_list(rest[1:-1])]  # noqa: SLF001
            continue
        if line[:1] not in (" ", "\t", "-") and line.strip():
            break
        s = records._strip_comment(line).strip()  # noqa: SLF001
        if not s:
            continue
        if s.startswith("-"):
            body = s[1:].strip()
            current = {}
            out.append(current)
            if body.startswith("{") and body.endswith("}"):
                for part in records._split_inline_list(body[1:-1]):  # noqa: SLF001
                    if ":" in part:
                        k, v = part.split(":", 1)
                        current[k.strip()] = records.parse_scalar(v)
                current = None
                continue
            if ":" in body:
                k, v = body.split(":", 1)
                current[k.strip()] = records.parse_scalar(v)
            elif body:
                current["value"] = body
            continue
        if current is not None and ":" in s:
            k, v = s.split(":", 1)
            current[k.strip()] = records.parse_scalar(v)
    return [{k: ("" if v is None else (", ".join(v) if isinstance(v, list) else str(v))) for k, v in item.items()}
            for item in out]


def parse_states(fm_lines: List[str]) -> List[Dict[str, str]]:
    """The states list from frontmatter lines, every entry with state, license_number and expires."""
    cleaned = []
    for item in parse_list_of_maps(fm_lines, "states"):
        row = dict(item)
        raw = row.pop("value", "") if "state" not in row else row.get("state", "")
        row["state"] = state_code(row.get("state", raw)) or row.get("state", raw)
        row.setdefault("license_number", "")
        row.setdefault("expires", "")
        if row["state"]:
            cleaned.append(row)
    return cleaned


def render_states(states: List[Dict[str, str]]) -> List[str]:
    """The states list in setup's exact shape: state, license_number, expires, then anything else."""
    lines: List[str] = []
    for st in states:
        lines.append("  - state: %s" % st["state"])
        lines.append("    license_number: %s" % _plain_or_quoted(st.get("license_number", "")))
        lines.append("    expires: %s" % _plain_or_quoted(st.get("expires", "")))
        for k, v in st.items():
            if k not in ("state", "license_number", "expires") and str(v).strip():
                lines.append("    %s: %s" % (k, _plain_or_quoted(v)))
    return lines


def read_profile(data_dir) -> Dict[str, object]:
    """Everything in agent/profile.md: the flat keys, states and carriers as lists of dicts, and the body."""
    path = _data_path(data_dir, PROFILE_REL)
    text = _read(path)
    if not text:
        return {"_exists": path.is_file(), "states": [], "carriers": []}
    fm, body = records.split_frontmatter(text)
    prof = records.parse_key_values(fm)
    prof["states"] = parse_states(fm)
    prof["carriers"] = parse_list_of_maps(fm, "carriers")
    prof["_exists"] = True
    prof["_body"] = body
    prof["_fm_lines"] = fm
    return prof


def _blank(value) -> bool:
    if value is None:
        return True
    if isinstance(value, (list, tuple)):
        return not [v for v in value if str(v).strip()]
    return not str(value).strip()


# ------------------------------------------------------------------ private numbers


def _key_of(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


class PrivateNumbersUnreadable(Exception):
    """A file that holds writing numbers is there but can't be read, so nothing can be checked against it.
    .file is the folder-relative path; the message is plain words."""

    def __init__(self, rel: str, exc: Exception):
        Exception.__init__(self, "I couldn't read %s (%s), so I can't check for your writing numbers."
                           % (rel, exc.__class__.__name__))
        self.file = rel


# A writing number named as one in free text: "writing number AB12345", "writing #: 77-1234", "agent no. 5521X",
# "producer code 88412", or a bare "code ZX-7710" when it mixes letters and digits. Only labeled numbers count;
# a year, a level, a date or an amount in a note never does.
_TOKEN = r"([A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9]))*)"
_LABELED_NUMBER = re.compile(
    r"\b(?:writing|agent|producer)\s*(?:number|num|no\.?|#|code|id)?\s*(?:is\s*)?[:#=]?\s*" + _TOKEN, re.I)
_CODE_NUMBER = re.compile(r"\bcode\s*(?:is\s*)?[:#=]?\s*" + _TOKEN, re.I)
# Shortest writing number matched: 5 characters, or 4 when it mixes letters and digits.
PRIVATE_NUMBER_MIN = 5


def _usable_number(key: str) -> bool:
    if not any(ch.isdigit() for ch in key):
        return False
    mixed = any(ch.isalpha() for ch in key)
    return len(key) >= (4 if mixed else PRIVATE_NUMBER_MIN)


def private_numbers(data_dir, strict: bool = False) -> List[str]:
    """The agent's real writing numbers, normalized (lowercase letters and digits only): the private
    column of agent/carriers.md, a writing_number on a profile carrier entry, and numbers in
    agent/contracts.md notes only where they're labeled as a writing, agent or producer number. Free
    text with a year, a level or a date in it adds nothing (wave 1 review finding 2).

    strict=True raises PrivateNumbersUnreadable when carriers.md or contracts.md is there but can't be
    read, so the compliance check can fail closed instead of passing everything (finding 19)."""
    found: List[str] = []
    for rel in (CARRIERS_REL, CONTRACTS_REL):
        path = _data_path(data_dir, rel)
        try:
            if rel == CARRIERS_REL:
                found += [_private_cell(row, "Writing number") for row in _table_rows(data_dir, rel, "Carrier")]
            else:
                for row in _table_rows(data_dir, rel, "With"):
                    text = " ".join(row.values())
                    found += _LABELED_NUMBER.findall(text)
                    found += [t for t in _CODE_NUMBER.findall(text)
                              if re.search(r"[A-Za-z]", t) and re.search(r"\d", t)]
        except (OSError, UnicodeError, records.UnreadableFileError) as exc:
            if strict and path.exists():
                raise PrivateNumbersUnreadable(rel, exc)
    try:
        for c in read_profile(data_dir).get("carriers") or []:
            found.append(c.get("writing_number", ""))
    except (OSError, UnicodeError, records.UnreadableFileError):
        pass
    keys = []
    for f in found:
        k = _key_of(f)
        if _usable_number(k) and k not in keys:
            keys.append(k)
    return keys


def private_number_pattern(key: str):
    """A pattern that finds one writing number in text as it's usually written: its own letters and digits in
    order, with at most one space, hyphen or dot between them, and no letter or digit right before or after,
    so it never matches inside a phone number, a ZIP code, a date or an amount."""
    k = _key_of(key)
    if not _usable_number(k):
        return None
    body = r"[ \-.]?".join(re.escape(ch) for ch in k)
    return re.compile(r"(?<![A-Za-z0-9])" + body + r"(?![A-Za-z0-9])", re.I)


def holds_private_number(text: str, numbers: List[str]) -> bool:
    """Does this text carry one of these writing numbers (from private_numbers)?"""
    text = str(text or "")
    if not text:
        return False
    for k in numbers or []:
        pat = private_number_pattern(k)
        if pat is not None and pat.search(text):
            return True
    return False


def _holds_private_number(data_dir, text: str) -> bool:
    return holds_private_number(text, private_numbers(data_dir))


PRIVATE_NUMBER_WORDS = "That has one of your writing numbers in it, and those stay private. Take it out and try again."


def _check_text(data_dir, text: str, free_text: bool) -> None:
    reason = sensitive_reason(text, free_text=free_text)
    if reason:
        raise ProfileError("I can't save that: %s." % reason)
    if _holds_private_number(data_dir, text):
        raise ProfileError(PRIVATE_NUMBER_WORDS)


# ------------------------------------------------------------------ checking


def validate_profile(data_dir, today=None) -> Dict[str, object]:
    """Is the profile complete enough for drafts and the compliance check?

    missing   required keys that are blank (name, npn, states, products, time_zone),
              plus a license number for any licensed state that has none
    problems  things that are wrong: a bad state code, a date that isn't YYYY-MM-DD,
              a Social Security number or password anywhere in the file, a mode that
              isn't solo, owner or team, a writing number in the profile file
    expired   licenses, E&O past their date
    soon      the same within 60 days
    later     good-to-have keys still blank (phone, email, mailing address, E&O date)
    blocking  blank facts that stop a kind of case: annuity_bi_training when they sell
              annuities (in products, or a carrier on file lists annuities); annuity cases
              are blocked by the compliance check until that date is on file
    ok        True when nothing is missing and there are no problems
    """
    day = _today(today)
    path = _data_path(data_dir, PROFILE_REL)
    if not path.is_file():
        return {"ok": False, "missing": list(REQUIRED), "problems": ["There's no agent/profile.md yet. Setup makes it."],
                "expired": [], "soon": [], "later": [], "blocking": [], "exists": False}
    text = _read(path)
    problems: List[str] = []
    try:
        _split(text)
    except ProfileError as exc:
        problems.append(str(exc))
    prof = read_profile(data_dir)
    missing = [k for k in REQUIRED if _blank(prof.get(k))]
    expired: List[str] = []
    soon: List[str] = []
    for st in prof.get("states") or []:
        code = st.get("state", "")
        if not state_code(code):
            problems.append("%r in your states list isn't a two-letter state code." % code)
            continue
        if not str(st.get("license_number", "")).strip():
            missing.append("license_number for %s" % code)
        exp = str(st.get("expires", "")).strip()
        if exp and not _valid_date(exp):
            problems.append("The %s license end date %r isn't a date like 2028-06-30." % (code, exp))
        elif exp:
            note = date_note(exp, day)
            if note == "past":
                expired.append("%s license (ended %s)" % (code, exp))
            elif note == "soon":
                soon.append("%s license (ends %s)" % (code, exp))
    for key, kind in SCALAR_KEYS.items():
        v = prof.get(key)
        if kind == "date" and isinstance(v, str) and v.strip():
            if not _valid_date(v.strip()):
                problems.append("%s is %r, which isn't a date like 2027-03-31." % (key, v))
            elif key == "eo_expires":
                note = date_note(v.strip(), day)
                if note == "past":
                    expired.append("E&O insurance (ended %s)" % v.strip())
                elif note == "soon":
                    soon.append("E&O insurance (ends %s)" % v.strip())
    mode = prof.get("mode")
    if isinstance(mode, str) and mode.strip() and mode.strip() not in MODES:
        problems.append("mode is %r; it has to be solo, owner or team." % mode)
    reason = sensitive_reason(text, free_text=True)
    if reason:
        problems.append("Your profile file has something that shouldn't be there: %s. Take it out." % reason)
    fm_lines = prof.get("_fm_lines") or []
    if any(re.match(r"^\s*-?\s*\{?.*\bwriting_number\s*:\s*\S", ln) and not re.search(r"writing_number\s*:\s*(\"\"|''|null)?\s*(#.*)?$", ln)
           for ln in fm_lines):
        problems.append("A writing number is in your profile file. It belongs in your carriers file, kept private. "
                        "Move it there with add-carrier and take it out of the profile.")
    later = [k for k in GOOD_TO_HAVE if _blank(prof.get(k))]
    blocking: List[str] = []
    prods = [str(p) for p in prof.get("products")] if isinstance(prof.get("products"), list) else []
    prods += [_private_cell(r, "Products") for r in _table_rows(data_dir, CARRIERS_REL, "Carrier")]
    prods += [str(c.get("products", "")) for c in prof.get("carriers") or []]
    if any("annuit" in p.lower() for p in prods) and _blank(prof.get("annuity_bi_training")):
        blocking.append("annuity_bi_training")
    return {"ok": not missing and not problems, "missing": missing, "problems": problems, "expired": expired,
            "soon": soon, "later": later, "blocking": blocking, "exists": True}


# ------------------------------------------------------------------ one fact at a time


def _render_scalar(key: str, value: str) -> str:
    kind = SCALAR_KEYS[key]
    if kind in ("date", "mode", "choice") and value:
        return value
    return _quote(value)


def _clean_value(key: str, value: str) -> str:
    v = " ".join(str(value or "").split())
    kind = SCALAR_KEYS.get(key)
    if kind == "date" and v and not _valid_date(v):
        raise ProfileError("%s needs a full date like 2027-03-31. I didn't change anything. "
                           "Ask for the exact date; never guess or suggest the day." % key)
    if kind == "mode" and v and v not in MODES:
        raise ProfileError("mode has to be solo, owner or team.")
    if kind == "choice" and v:
        v = re.sub(r"[\s_]+", "-", v.lower())
        if v not in CHOICES[key]:
            raise ProfileError("%s has to be %s (or blank). I didn't change anything." % (key, " or ".join(CHOICES[key])))
    if kind == "npn" and v:
        v = re.sub(r"[\s\-]", "", v)
        if not v.isdigit() or len(v) > 10:
            raise ProfileError("An NPN is up to 10 digits, numbers only. I didn't change anything.")
    if kind == "zone" and v and "/" not in v and v.upper() not in ("UTC",):
        raise ProfileError("A time zone is a name like America/New_York or America/Chicago. I didn't change anything.")
    return v


def placeholder_check(key: str, value: str) -> str:
    """Setup's placeholder check (D30): a reason to ask once, or ''. Never a refusal on its own."""
    try:
        from insured_os import settings  # noqa: WPS433
        check_key = {"npn": "npn", "phone": "phone", "email": "email", "mailing_address": "mailing_address",
                     "license_number": "license_number"}.get(key)
        if not check_key or not value:
            return ""
        res = settings.check_value(check_key, value)
        return "" if res.get("ok") else str(res.get("reason") or "")
    except Exception:  # noqa: BLE001
        return ""


def _list_items(key: str, value: str) -> List[str]:
    items = [i.strip() for i in re.split(r"[,;]", str(value or "")) if i.strip()]
    if key == "products":
        items = [re.sub(r"[\s\-]+", "_", i.lower()) for i in items]
        bad = [i for i in items if i not in PRODUCTS]
        if bad:
            raise ProfileError("products takes %s; %s isn't one of them." % (", ".join(PRODUCTS), ", ".join(bad)))
    return items


def set_field(data_dir, key: str, value: str, as_given: bool = False, dry_run: bool = False,
              mode: str = "replace", today=None) -> Dict[str, object]:
    """Set one flat key (or a list key) in agent/profile.md, keeping every other line as it was.

    mode is "replace", or for a list key "add" (keep what's there, add these) or "remove".
    Returns {key, old, new, changed, written, check, date_note}. A value that looks like a
    placeholder is not written unless as_given is True (ask the agent once first). For the
    training dates, the matching row in agent/licenses.md is updated too.
    """
    if key in NESTED_KEYS:
        raise ProfileError("%s is a list of entries; use add-state, remove-state or add-carrier for it." % key)
    if key not in SCALAR_KEYS and key not in LIST_KEYS:
        raise ProfileError("%s isn't a profile field I can change. The fields are: %s." % (
            key, ", ".join(list(SCALAR_KEYS) + list(LIST_KEYS))))
    if mode not in ("replace", "add", "remove"):
        raise ProfileError("mode is replace, add or remove.")
    if mode != "replace" and key not in LIST_KEYS:
        raise ProfileError("--add and --remove work only for %s." % ", ".join(LIST_KEYS))
    _check_text(data_dir, value, free_text=False)
    path = _data_path(data_dir, PROFILE_REL)
    text = _read(path) or _template("agent-profile.md")
    lines, start, end = _split(text)
    prof = records.parse_key_values(lines[start + 1:end])
    old = prof.get(key)
    check = ""
    if key in LIST_KEYS:
        items = _list_items(key, value)
        current = [str(x) for x in old] if isinstance(old, list) else ([] if _blank(old) else [str(old)])
        if mode == "add":
            items = current + [i for i in items if i not in current]
        elif mode == "remove":
            items = [i for i in current if i not in items]
        new_val: object = items
        rendered = "[%s]" % ", ".join(items)
    else:
        new_val = _clean_value(key, value)
        rendered = _render_scalar(key, str(new_val))
        check = placeholder_check(key, str(new_val))
        if check and not as_given:
            return {"key": key, "old": old, "new": new_val, "changed": False, "written": False, "check": check,
                    "date_note": ""}
    old_cmp = old if not isinstance(old, list) else [str(x) for x in old]
    changed = old_cmp != new_val and not (_blank(old) and _blank(new_val))
    span = _key_span(lines, start, end, key)
    if span:
        i, j = span
        comment = _comment_of(_TOP_KEY.match(lines[i]).group(2))
        new_lines = lines[:i] + ["%s: %s%s" % (key, rendered, comment)] + lines[j:]
    else:
        new_lines = lines[:end] + ["%s: %s" % (key, rendered)] + lines[end:]
    if not dry_run and changed:
        _write(path, "\n".join(new_lines))
        if key in TRAINING_ROWS:
            _set_training_row(data_dir, key, str(new_val))
    note = ""
    if key == "eo_expires":
        note = date_note(str(new_val), today)  # an end date: past or within 60 days
    elif SCALAR_KEYS.get(key) == "date" and _valid_date(str(new_val)):
        # a training date is when it was done: only one that hasn't happened yet is odd
        note = "future" if date.fromisoformat(str(new_val)) > _today(today) else ""
    return {"key": key, "old": old, "new": new_val, "changed": changed, "written": changed and not dry_run,
            "check": check, "date_note": note}


# ------------------------------------------------------------------ licensed states


def _write_states(data_dir, states: List[Dict[str, str]], cleared_on: str = "") -> None:
    """Write the states list. cleared_on (a date) marks that the agent took their last state off, so the
    check reads the empty list as "licensed nowhere" rather than "not filled in yet" (wave 1 review
    finding 4). Writing any state takes that mark away again."""
    path = _data_path(data_dir, PROFILE_REL)
    text = _read(path) or _template("agent-profile.md")
    lines, start, end = _split(text)
    span = _key_span(lines, start, end, "states")
    block = render_states(states)
    if span:
        i, j = span
        comment = _comment_of(_TOP_KEY.match(lines[i]).group(2))
        head = "states:%s" % comment if block else "states: []%s" % comment
        new_lines = lines[:i] + [head] + block + lines[j:]
    else:
        new_lines = lines[:end] + (["states:"] + block if block else ["states: []"]) + lines[end:]
    _, start, end = _split("\n".join(new_lines))
    mark = _key_span(new_lines, start, end, rules_mod.STATES_CLEARED_KEY)
    if mark:
        new_lines = new_lines[:mark[0]] + new_lines[mark[1]:]
        end -= mark[1] - mark[0]
    if cleared_on and not block:
        new_lines = new_lines[:end] + ["%s: %s   # you took your last licensed state off; quotes and sales "
                                       "are blocked until you add one" % (rules_mod.STATES_CLEARED_KEY, cleared_on)] \
            + new_lines[end:]
    _write(path, "\n".join(new_lines))


def _license_check(lic: str) -> str:
    return placeholder_check("license_number", lic)


def _stale_license_lines(data_dir, old_number: str, new_number: str, pattern: str) -> List[str]:
    """Names of disclaimers that show a license number for this state (the old one, or anything
    that looks like one) but not the new number."""
    out = []
    for r in _table_rows(data_dir, DISCLAIMERS_REL, "Disclaimer"):
        text = r.get("Text", "")
        if _carries_license(text, old_number, pattern) and _key_of(new_number) not in _key_of(text):
            out.append(r.get("Disclaimer", ""))
    return out


def add_state(data_dir, state: str, license_number: str = "", expires: str = "", lines_of_authority: str = "",
              as_given: bool = False, confirmed: bool = False, dry_run: bool = False, today=None) -> Dict[str, object]:
    """Add a licensed state, or update its license number or end date, in agent/profile.md, then bring
    agent/licenses.md and rules/states.md in line with the profile.

    A blank license_number or expires keeps what's on file (never guessed). Replacing a license
    number that's already on file needs confirmed=True; without it nothing is written and the
    result has needs_yes True. Returns {state, name, old, new, added, changed, written, needs_yes,
    notes, check, date_note, stale_disclaimers}.
    """
    code = state_code(state)
    if not code:
        raise ProfileError("%r isn't a US state I know. Use the two-letter code, like FL." % state)
    lic = " ".join(str(license_number or "").split())
    exp = " ".join(str(expires or "").split())
    for v in (lic, exp, lines_of_authority):
        _check_text(data_dir, v, free_text=False)
    if lic and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-]{1,29}", lic):
        raise ProfileError("A license number is letters, numbers and dashes. I didn't change anything.")
    if exp and not _valid_date(exp):
        raise ProfileError("The end date needs to be a full date like 2028-06-30. I didn't change anything; "
                           "ask for the exact date, and never guess or suggest one.")
    result = {"state": code, "name": state_name(code), "old": None, "new": None, "added": False, "changed": False,
              "written": False, "needs_yes": False, "notes": [], "check": "", "date_note": "", "stale_disclaimers": []}
    check = _license_check(lic)
    if check and not as_given:
        result["check"] = check
        return result
    prof = read_profile(data_dir)
    states = [dict(s) for s in prof.get("states") or [] if s.get("state")]
    found = next((s for s in states if s.get("state") == code), None)
    old = dict(found) if found else None
    if found:
        if lic:
            found["license_number"] = lic
        if exp:
            found["expires"] = exp
        new = found
    else:
        new = {"state": code, "license_number": lic, "expires": exp}
        states.append(new)
    changed = old != new
    # The licenses list can hold a number or end date the profile doesn't have yet (written by hand or
    # by an older version). It counts as on file: replacing it needs the agent's yes too, and a blank
    # never wipes it (iteration 21, setup case 16).
    listed = _license_row(data_dir, code)
    on_file_number = (old or {}).get("license_number") or listed.get("license_number", "")
    replacing = bool(on_file_number and lic and on_file_number != lic)
    if replacing and not (old or {}).get("license_number"):
        old = dict(old or {"state": code, "expires": ""}, license_number=on_file_number)
    elsewhere = {k: v for k, v in listed.items() if v and not new.get(k)}
    result.update({"old": old, "new": new, "added": found is None, "changed": changed, "check": check,
                   "on_file_elsewhere": elsewhere,
                   "notes": state_notes(code, data_dir), "date_note": date_note(new.get("expires", ""), today)})
    if replacing and not confirmed:
        result["needs_yes"] = True
        return result
    rule = rules_mod.state_rule(rules_mod.load_rules(data_dir), code)
    if replacing and rule.get("license_number_on_emails"):
        result["stale_disclaimers"] = _stale_license_lines(data_dir, old.get("license_number", ""), lic,
                                                           rule.get("license_number_pattern") or "")
    if dry_run:
        return result
    if changed:
        _write_states(data_dir, states)
    _sync_licenses(data_dir, {code: lines_of_authority} if lines_of_authority else None)
    _sync_states_md(data_dir)
    result["written"] = changed
    return result


def remove_state(data_dir, state: str, confirmed: bool = False, dry_run: bool = False,
                 today: Optional[date] = None) -> Dict[str, object]:
    """Take a state off the licensed list (a license they let go). Needs confirmed=True. Its
    licenses.md row goes, and rules/states.md marks it not licensed. The compliance check then
    treats that state as unlicensed. When it was the last state, the result has "last": True and the
    profile is marked (no_licensed_states_since), so the check blocks quotes and sales messages to every
    state until a state is added again (wave 1 review finding 4)."""
    code = state_code(state)
    if not code:
        raise ProfileError("%r isn't a US state I know. Use the two-letter code, like FL." % state)
    prof = read_profile(data_dir)
    states = [dict(s) for s in prof.get("states") or [] if s.get("state")]
    old = next((s for s in states if s.get("state") == code), None)
    left = [s for s in states if s.get("state") != code]
    out = {"state": code, "name": state_name(code), "removed": False, "old": old, "needs_yes": False,
           "last": old is not None and not left}
    if old is None:
        return out
    if not confirmed:
        out["needs_yes"] = True
        return out
    if not dry_run:
        _write_states(data_dir, left, cleared_on=(today or records.agent_today(data_dir)).isoformat() if not left else "")
        _sync_licenses(data_dir, None, drop=code)
        _sync_states_md(data_dir, unlicensed=code)
        out["removed"] = True
    return out


def _clock(hhmm: str) -> str:
    h, m = [int(x) for x in hhmm.split(":")]
    suffix = "am" if h < 12 else "pm"
    h12 = h % 12 or 12
    return "%d %s" % (h12, suffix) if m == 0 else "%d:%02d %s" % (h12, m, suffix)


def compliance_unfinished(data_dir) -> bool:
    """True while the compliance check uses its safest settings (setup's compliance step not done)."""
    if not data_dir:
        return False
    try:
        return bool(rules_mod.profile_unfinished(data_dir, rules_mod.load_profile(data_dir)))
    except Exception:  # noqa: BLE001
        return True


def state_notes(state: str, data_dir=None) -> List[str]:
    """What changes for drafts and calls once the agent works in this state, in plain words,
    from the same rules the compliance check uses."""
    code = state_code(state)
    if not code:
        return []
    try:
        rules = rules_mod.load_rules(data_dir)
    except Exception:  # noqa: BLE001
        rules = rules_mod.load_rules(None)
    rule = rules_mod.state_rule(rules, code)
    fed = rules_mod.federal(rules) or {}
    name = state_name(code)
    notes: List[str] = []
    start = rule.get("call_start") or fed.get("call_start") or "08:00"
    stop = rule.get("call_end") or fed.get("call_end") or "21:00"
    if rule.get("call_start") or rule.get("call_end"):
        notes.append("Calls and texts to people in %s only between %s and %s their time." % (name, _clock(start), _clock(stop)))
    sun = rule.get("sunday_window")
    if isinstance(sun, list) and len(sun) == 2:
        notes.append("On Sundays, only %s to %s." % (_clock(sun[0]), _clock(sun[1])))
    if rule.get("sunday_calls") is False:
        notes.append("No sales calls on Sundays.")
    cap = rule.get("max_sales_calls_24h")
    if cap:
        chans = rule.get("cap_channels") or ["call"]
        what = {"call": "calls", "sms": "texts", "voicemail": "voicemails"}
        kinds = [what.get(c, c) for c in chans]
        joined = kinds[0] if len(kinds) == 1 else ", ".join(kinds[:-1]) + " or " + kinds[-1]
        notes.append("At most %s sales %s per person in any 24 hours." % (cap, joined))
    if rule.get("state_dnc_list") or code in (rules.get("state_dnc_lists") or []):
        notes.append("%s has its own Do Not Call list, checked along with the national one." % name)
    if rule.get("license_number_on_emails"):
        notes.append("Your %s license number has to be on emails about your insurance work." % name)
    if rule.get("license_number_on_websites"):
        notes.append("Your website needs your %s license number too." % name)
    gift = rule.get("gift_cap_usd")
    if gift:
        notes.append("Gifts to a client or prospect stay under $%s." % gift)
    if not notes:
        notes.append("No extra %s rules beyond the federal ones: calls and texts between %s and %s their time." % (
            name, _clock(fed.get("call_start") or "08:00"), _clock(fed.get("call_end") or "21:00")))
    if compliance_unfinished(data_dir):
        try:
            from insured_os.compliance import engine as engine_mod  # noqa: WPS433
            s_start, s_end = engine_mod.STRICT_HOURS
        except Exception:  # noqa: BLE001
            s_start, s_end = "09:00", "20:00"
        notes.append("Until your compliance profile is finished, the check uses the safest hours for everyone: "
                     "%s to %s their time." % (_clock(s_start), _clock(s_end)))
    return notes


def calls_into(data_dir, state: str, dry_run: bool = False) -> Dict[str, object]:
    """Add a state to states_called_into in rules/compliance-profile.md (it only ever adds).

    While the compliance profile is unfinished, adding a state would switch off the check's
    safest settings although the agent never answered the compliance step. So then nothing
    goes into states_called_into: the state is noted under "States to confirm in your
    compliance step" for setup, and the result says waiting True."""
    code = state_code(state)
    if not code:
        raise ProfileError("%r isn't a US state I know. Use the two-letter code, like FL." % state)
    path = _data_path(data_dir, COMPLIANCE_REL)
    text = _read(path)
    if not text:
        raise ProfileError("There's no rules/compliance-profile.md yet. Setup's compliance profile step makes it.")
    lines, start, end = _split(text)
    prof = records.parse_key_values(lines[start + 1:end])
    current = rules_mod._states_from(prof.get("states_called_into"))  # noqa: SLF001
    if code in current:
        return {"state": code, "added": False, "waiting": False, "states_called_into": current}
    if compliance_unfinished(data_dir):
        body = lines[end + 1:]
        line = "- %s (%s)" % (state_name(code), code)
        if line not in body:
            if WAITING_HEADING not in body:
                while body and not body[-1].strip():
                    body.pop()
                body += ["", WAITING_HEADING, "",
                         "Added by agent-profile while the compliance profile wasn't finished. Setup's compliance step "
                         "confirms them into states_called_into.", ""]
            at = body.index(WAITING_HEADING)
            nxt = next((k for k in range(at + 1, len(body)) if body[k].startswith("#")), len(body))
            while nxt > at + 1 and not body[nxt - 1].strip():
                nxt -= 1
            body = body[:nxt] + [line] + body[nxt:]
            if not dry_run:
                _write(path, "\n".join(lines[:end + 1] + body))
        return {"state": code, "added": False, "waiting": True, "states_called_into": current}
    new = current + [code]
    span = _key_span(lines, start, end, "states_called_into")
    row = "states_called_into: [%s]" % ", ".join(new)
    if span:
        i, j = span
        row += _comment_of(_TOP_KEY.match(lines[i]).group(2))
        lines = lines[:i] + [row] + lines[j:]
    else:
        lines = lines[:end] + [row] + lines[end:]
    if not dry_run:
        _write(path, "\n".join(lines))
        _sync_states_md(data_dir)
    return {"state": code, "added": not dry_run, "waiting": False, "states_called_into": new}


# ------------------------------------------------------------------ Markdown tables


def _cells(line: str) -> List[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _is_rule(line: str) -> bool:
    cells = _cells(line)
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _find_table(lines: List[str], first_header: str) -> Optional[Tuple[int, int, List[str]]]:
    """(header line, end line exclusive, header cells) of the first table whose first header cell matches."""
    for i, line in enumerate(lines):
        if line.strip().startswith("|") and _cells(line) and _norm(_cells(line)[0]).startswith(_norm(first_header)):
            if i + 1 < len(lines) and _is_rule(lines[i + 1]):
                j = i + 2
                while j < len(lines) and lines[j].strip().startswith("|"):
                    j += 1
                return i, j, _cells(line)
    return None


def _cell_text(value: str) -> str:
    return " ".join(str(value or "").replace("|", "/").split())


def _row_line(header: List[str], values: Dict[str, str]) -> str:
    return "| " + " | ".join(_cell_text(values.get(h, "")) for h in header) + " |"


def _col(header: List[str], prefix: str) -> Optional[str]:
    return next((h for h in header if _norm(h).startswith(_norm(prefix))), None)


def _load_table(data_dir, rel: str, template: str, key_col: str, section: Optional[str]):
    """(lines, header line index, end index, header) for a table, adding it from the template when missing."""
    text = _read(_data_path(data_dir, rel)) or _template(template) or ("# %s\n" % Path(rel).stem.title())
    lines = text.rstrip("\n").split("\n")
    found = _find_table(lines, key_col)
    if found is None:
        tpl = _find_table(_template(template).split("\n"), key_col)
        header = tpl[2] if tpl else [key_col]
        lines = lines + ([""] if lines and lines[-1].strip() else []) + ([section] if section else []) + [
            "| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
        found = _find_table(lines, key_col)
    hi, end, header = found
    return lines, hi, end, header


def _upsert_row(data_dir, rel: str, template: str, key_col: str, key: str, values: Optional[Dict[str, Optional[str]]],
                section: Optional[str] = None, create: bool = True) -> str:
    """Add or update the row whose first column is key; values=None removes it. A value of None keeps
    what's in that cell. Returns 'added', 'updated', 'removed', 'same' or 'none'."""
    path = _data_path(data_dir, rel)
    if not path.is_file() and (not create or values is None):
        return "none"
    lines, hi, end, header = _load_table(data_dir, rel, template, key_col, section)
    norm_key = _norm(key)
    row_at = None
    for r in range(hi + 2, end):
        cells = _cells(lines[r])
        if cells and (_norm(cells[0]) == norm_key or (state_code(cells[0]) and state_code(cells[0]) == key)):
            row_at = r
            break
    if values is None:
        if row_at is None:
            return "none"
        del lines[row_at]
        _write(path, "\n".join(lines))
        return "removed"
    current = {}
    if row_at is not None:
        cells = _cells(lines[row_at])
        current = {h: (cells[k] if k < len(cells) else "") for k, h in enumerate(header)}
    merged = dict(current)
    if row_at is None:
        merged[header[0]] = key
    for k, v in values.items():
        h = _col(header, k)
        if h and v is not None:
            merged[h] = v
    line = _row_line(header, merged)
    if row_at is not None:
        if lines[row_at].strip() == line.strip():
            return "same"
        lines[row_at] = line
        status = "updated"
    else:
        lines.insert(end, line)
        status = "added"
    _write(path, "\n".join(lines))
    return status


def _table_rows(data_dir, rel: str, key_col: str) -> List[Dict[str, str]]:
    lines = _read(_data_path(data_dir, rel)).split("\n")
    found = _find_table(lines, key_col)
    if not found:
        return []
    hi, end, header = found
    rows = []
    for r in range(hi + 2, end):
        cells = _cells(lines[r])
        if any(cells):
            rows.append({h: (cells[k] if k < len(cells) else "") for k, h in enumerate(header)})
    return rows


def _rewrite_table(data_dir, rel: str, template: str, key_col: str, rows: List[Dict[str, str]],
                   section: Optional[str]) -> None:
    lines, hi, end, header = _load_table(data_dir, rel, template, key_col, section)
    body = [_row_line(header, {h: r.get(h, "") for h in header}) for r in rows]
    new = lines[:hi + 2] + body + lines[end:]
    if new != lines or not _data_path(data_dir, rel).is_file():
        _write(_data_path(data_dir, rel), "\n".join(new))


def _license_row(data_dir, code: str) -> Dict[str, str]:
    """{license_number, expires} of a state's row in agent/licenses.md (blank strings when none)."""
    lines = _read(_data_path(data_dir, LICENSES_REL)).split("\n")
    found = _find_table(lines, "State")
    out = {"license_number": "", "expires": ""}
    if not found:
        return out
    hi, end, header = found
    num_h, exp_h = _col(header, "License number"), _col(header, "Expires")
    for r in range(hi + 2, end):
        cells = _cells(lines[r])
        if cells and state_code(cells[0]) == code:
            row = {h: (cells[k] if k < len(cells) else "") for k, h in enumerate(header)}
            out = {"license_number": row.get(num_h, "") if num_h else "", "expires": row.get(exp_h, "") if exp_h else ""}
            break
    return out


def _keep_or(profile_value, cell: str) -> str:
    """What a synced cell holds: the profile's value, or what's already there when the profile is blank.
    A blank in the profile means "not given yet", never "erase" (iteration 21, setup case 16)."""
    value = str(profile_value or "").strip()
    return value if value else (cell or "")


def _sync_licenses(data_dir, lines_of_authority: Optional[Dict[str, str]], drop: str = "") -> None:
    """The Licenses table of agent/licenses.md, one row per state in the profile (in its order), keeping
    each row's lines of authority and every other column. Rows for states the profile doesn't list are
    kept, except drop. A blank number or end date in the profile keeps what the row already holds."""
    lines, hi, end, header = _load_table(data_dir, LICENSES_REL, "licenses.md", "State", "## Licenses")
    existing = {}
    extra = []
    for r in range(hi + 2, end):
        cells = _cells(lines[r])
        if not any(cells):
            continue
        row = {h: (cells[k] if k < len(cells) else "") for k, h in enumerate(header)}
        code = state_code(cells[0])
        if code:
            existing[code] = row
        else:
            extra.append(row)
    num_h, exp_h, auth_h = _col(header, "License number"), _col(header, "Expires"), _col(header, "Lines")
    rows = []
    listed = []
    for st in read_profile(data_dir).get("states") or []:
        code = st["state"]
        listed.append(code)
        row = dict(existing.get(code) or {header[0]: code})
        row[header[0]] = code
        if num_h:
            row[num_h] = _keep_or(st.get("license_number"), row.get(num_h, ""))
        if exp_h:
            row[exp_h] = _keep_or(st.get("expires"), row.get(exp_h, ""))
        if auth_h and lines_of_authority and lines_of_authority.get(code):
            row[auth_h] = lines_of_authority[code]
        rows.append(row)
    for code, row in existing.items():
        if code not in listed and code != drop:
            rows.append(row)
    _rewrite_table(data_dir, LICENSES_REL, "licenses.md", "State", rows + extra, "## Licenses")


def _sync_states_md(data_dir, unlicensed: str = "") -> None:
    """rules/states.md rebuilt from the truth: a row per licensed state in the profile (licensed yes,
    number, end date) and per state in states_called_into (I call or text here yes). Notes cells
    and rows for other states are kept; a state that was removed is marked not licensed."""
    lines, hi, end, header = _load_table(data_dir, STATES_REL, "states.md", "State", None)
    existing: Dict[str, Dict[str, str]] = {}
    order: List[str] = []
    for r in range(hi + 2, end):
        cells = _cells(lines[r])
        if not any(cells):
            continue
        row = {h: (cells[k] if k < len(cells) else "") for k, h in enumerate(header)}
        key = state_code(cells[0]) or cells[0]
        existing[key] = row
        order.append(key)
    lic_h, num_h, exp_h, call_h = (_col(header, "Licensed"), _col(header, "License number"), _col(header, "Expires"),
                                   _col(header, "I call"))
    called = rules_mod._states_from((rules_mod.load_profile(data_dir) or {}).get("states_called_into"))  # noqa: SLF001
    licensed = {s["state"]: s for s in read_profile(data_dir).get("states") or []}
    keys = list(licensed) + [c for c in called if c not in licensed] + [k for k in order if k not in licensed and k not in called]
    rows = []
    for code in keys:
        row = dict(existing.get(code) or {header[0]: code})
        if code in licensed:
            st = licensed[code]
            if lic_h:
                row[lic_h] = "yes"
            if num_h:
                row[num_h] = _keep_or(st.get("license_number"), row.get(num_h, ""))
            if exp_h:
                row[exp_h] = _keep_or(st.get("expires"), row.get(exp_h, ""))
        elif code == unlicensed or (lic_h and row.get(lic_h, "").lower() == "yes"):
            if lic_h:
                row[lic_h] = "no"
            if num_h:
                row[num_h] = ""
            if exp_h:
                row[exp_h] = ""
        if call_h and code in called:
            row[call_h] = "yes"
        rows.append(row)
    _rewrite_table(data_dir, STATES_REL, "states.md", "State", rows, None)


def _set_training_row(data_dir, key: str, value: str) -> None:
    label, col = TRAINING_ROWS[key]
    if not _data_path(data_dir, LICENSES_REL).is_file():
        return
    _upsert_row(data_dir, LICENSES_REL, "licenses.md", "Item", label, {col: value}, section="## Training and coverage")


# ------------------------------------------------------------------ carriers


def _private_cell(row: Dict[str, str], prefix: str) -> str:
    for h, v in row.items():
        if _norm(h).startswith(_norm(prefix)):
            return v
    return ""


def add_carrier(data_dir, name: str, products: str = "", level: str = "", writing_number: str = "",
                states: str = "", notes: str = "", dry_run: bool = False) -> Dict[str, object]:
    """Add or update a carrier row in agent/carriers.md. The writing number goes only in its private
    column and is never returned: the result says only whether one is on file."""
    carrier = " ".join(str(name or "").split())
    if not carrier:
        raise ProfileError("Which carrier? Use its full name, like Mutual of Omaha.")
    for v in (carrier, products, level, writing_number, states):
        reason = sensitive_reason(v)
        if reason:
            raise ProfileError("I can't save that: %s." % reason)
    reason = sensitive_reason(notes, free_text=True) or ("" if not _SECRET_WORDS.search(notes or "") else
                                                        "it mentions a password or a bank or Social Security number")
    if reason:
        raise ProfileError("I can't save that: %s." % reason)
    if writing_number and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-]{0,29}", writing_number.strip()):
        raise ProfileError("A writing number is letters, numbers and dashes. I didn't change anything.")
    codes = []
    for part in re.split(r"[,;\s]+", states or ""):
        if part.strip():
            code = state_code(part)
            if not code:
                raise ProfileError("%r isn't a US state I know." % part)
            codes.append(code)
    rows = _table_rows(data_dir, CARRIERS_REL, "Carrier")
    existing = next((r for r in rows if _norm(next(iter(r.values()), "")) == _norm(carrier)), None)
    values: Dict[str, Optional[str]] = {
        "Products": products or None, "Contract level": level or None,
        "Writing number": writing_number.strip() or None, "Appointed in states": ", ".join(codes) or None,
        "Notes": notes or None,
    }
    status = "would add" if existing is None else "would update"
    if not dry_run:
        key = next(iter(existing.values())) if existing else carrier
        status = _upsert_row(data_dir, CARRIERS_REL, "carriers.md", "Carrier", key, values)
    on_file = bool(writing_number.strip()) or bool(existing and _private_cell(existing, "Writing number"))
    return {"carrier": carrier, "status": status, "writing_number_on_file": on_file,
            "products": products, "contract_level": level, "states": codes}


# ------------------------------------------------------------------ disclaimers


def _carries_license(text: str, number: str, pattern: str) -> bool:
    """Does this line show a license number: the current one, or anything that looks like one of the
    state's license numbers (its pattern) or a number right after 'License' / 'Lic.'?"""
    t = text or ""
    if number and _key_of(number) and _key_of(number) in _key_of(t):
        return True
    if pattern and re.search(r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % pattern, t):
        return True
    return bool(re.search(r"\b(lic(ense|ence)?\.?|lic\.)\s*(no\.?|number|#)?\s*:?\s*#?\s*[A-Za-z0-9][A-Za-z0-9\-]{4,}", t, re.I)
                and any(ch.isdigit() for ch in t))


def _drops_required_license(data_dir, old_text: str, old_where: str, new_text: Optional[str], new_where: str) -> str:
    """When the agent is licensed in a state that wants the license number on emails (or the website)
    and this change takes it off a line used there (new words without it, the line moved
    elsewhere, or the line removed), the reason why it can't go; else ''."""
    rules = rules_mod.load_rules(data_dir)
    for st in read_profile(data_dir).get("states") or []:
        code = st.get("state", "")
        rule = rules_mod.state_rule(rules, code)
        num = str(st.get("license_number") or "").strip()
        pattern = rule.get("license_number_pattern") or ""
        if not _carries_license(old_text, num, pattern):
            continue
        keeps = new_text is not None and _carries_license(new_text, num, pattern)
        for flag, where_re, place in (("license_number_on_emails", _EMAIL_WHERE, "emails about your insurance work"),
                                      ("license_number_on_websites", _WEB_WHERE, "your website")):
            if not rule.get(flag):
                continue
            was_there = not old_where.strip() or bool(where_re.search(old_where))
            if not was_there:
                continue
            still_there = new_text is not None and (not new_where.strip() or bool(where_re.search(new_where)))
            if not (keeps and still_there):
                return ("%s requires your license number on %s, so I can't take it out while you're licensed there."
                        % (state_name(code), place))
    return ""


def set_disclaimer(data_dir, name: str, text: str, where: str = "", required_by: str = "",
                   confirmed: bool = False, dry_run: bool = False) -> Dict[str, object]:
    """Add or change one disclaimer in agent/disclaimers.md, word for word. Needs confirmed=True to
    write (it goes into every draft). Returns {name, old, new, where, status, needs_yes}."""
    label = " ".join(str(name or "").split())
    words = " ".join(str(text or "").split())
    if not label or not words:
        raise ProfileError("A disclaimer needs a short name and its exact words.")
    if "|" in words:
        raise ProfileError("The disclaimer has a | in it, which would break the table. Use a dash or a comma.")
    for v in (label, words, where, required_by):
        _check_text(data_dir, v, free_text=True)
    rows = _table_rows(data_dir, DISCLAIMERS_REL, "Disclaimer")
    old_row = next((r for r in rows if _norm(r.get("Disclaimer", "")) == _norm(label)), None)
    old = old_row.get("Text", "") if old_row else ""
    old_where = (old_row or {}).get("Where it goes", "")
    use_where = where or old_where
    if old_row:
        why = _drops_required_license(data_dir, old, old_where, words, use_where)
        if why:
            raise ProfileError(why)
    out = {"name": label, "old": old, "new": words, "where": use_where, "old_where": old_where, "needs_yes": False}
    if old_row and old == words and (not where or where == old_where):
        out["status"] = "same"
        return out
    if not confirmed:
        out.update({"status": "needs yes", "needs_yes": True})
        return out
    if dry_run:
        out["status"] = "would update" if old_row else "would add"
        return out
    out["status"] = _upsert_row(data_dir, DISCLAIMERS_REL, "disclaimers.md", "Disclaimer",
                                (old_row or {}).get("Disclaimer", label),
                                {"Where it goes": where or None, "Required by": required_by or None, "Text": words})
    return out


def remove_disclaimer(data_dir, name: str, confirmed: bool = False, dry_run: bool = False) -> Dict[str, object]:
    label = " ".join(str(name or "").split())
    rows = _table_rows(data_dir, DISCLAIMERS_REL, "Disclaimer")
    old_row = next((r for r in rows if _norm(r.get("Disclaimer", "")) == _norm(label)), None)
    if not old_row:
        return {"name": label, "status": "none", "old": "", "needs_yes": False}
    why = _drops_required_license(data_dir, old_row.get("Text", ""), old_row.get("Where it goes", ""), None, "")
    if why:
        raise ProfileError(why)
    out = {"name": label, "old": old_row.get("Text", ""), "needs_yes": False}
    if not confirmed:
        out.update({"status": "needs yes", "needs_yes": True})
    elif dry_run:
        out["status"] = "would remove"
    else:
        out["status"] = _upsert_row(data_dir, DISCLAIMERS_REL, "disclaimers.md", "Disclaimer",
                                    old_row.get("Disclaimer", label), None)
    return out


# ------------------------------------------------------------------ the About me body and headshot


def set_section(data_dir, heading: str, text: str, dry_run: bool = False) -> Dict[str, object]:
    """Replace the text under one '## heading' of agent/profile.md's body (added at the end if missing)."""
    head = " ".join(str(heading or "").split()).lstrip("#").strip()
    body_text = str(text or "").strip()
    if not head:
        raise ProfileError("Which part of your About me? For example: My story.")
    _check_text(data_dir, head, free_text=True)
    _check_text(data_dir, body_text, free_text=True)
    path = _data_path(data_dir, PROFILE_REL)
    lines, start, end = _split(_read(path))
    body = lines[end + 1:]
    at = next((k for k, l in enumerate(body) if l.strip().lower() == "## " + head.lower()), None)
    if at is None:
        while body and not body[-1].strip():
            body.pop()
        old = ""
        body = body + ["", "## " + head, "", body_text]
    else:
        nxt = next((k for k in range(at + 1, len(body)) if body[k].startswith("#")), len(body))
        old = "\n".join(body[at + 1:nxt]).strip()
        body = body[:at + 1] + ["", body_text, ""] + body[nxt:]
    changed = old != body_text
    if changed and not dry_run:
        _write(path, "\n".join(lines[:end + 1] + body).rstrip("\n"))
    return {"heading": head, "old": old, "new": body_text, "changed": changed, "written": changed and not dry_run}


IMAGE_TYPES = (".jpg", ".jpeg", ".png", ".webp")


def strip_photo_metadata(data: bytes, ext: str) -> Tuple[bytes, bool]:
    """Drop the metadata block a phone photo carries (EXIF, where GPS location lives) from a JPEG
    (APP1 segments) or a PNG (eXIf chunks). Returns (bytes, stripped?). Anything it can't read
    is returned unchanged."""
    try:
        if ext in (".jpg", ".jpeg") and data[:2] == b"\xff\xd8":
            out = bytearray(b"\xff\xd8")
            i = 2
            stripped = False
            while i + 4 <= len(data) and data[i] == 0xFF:
                marker = data[i + 1]
                if marker == 0xDA:  # start of scan: the picture itself follows
                    out += data[i:]
                    return bytes(out), stripped
                size = int.from_bytes(data[i + 2:i + 4], "big")
                seg = data[i:i + 2 + size]
                if marker == 0xE1:
                    stripped = True
                else:
                    out += seg
                i += 2 + size
            return data, False
        if ext == ".png" and data[:8] == b"\x89PNG\r\n\x1a\n":
            out = bytearray(data[:8])
            i = 8
            stripped = False
            while i + 8 <= len(data):
                size = int.from_bytes(data[i:i + 4], "big")
                kind = data[i + 4:i + 8]
                chunk = data[i:i + 12 + size]
                if kind == b"eXIf":
                    stripped = True
                else:
                    out += chunk
                i += 12 + size
            return bytes(out), stripped
    except Exception:  # noqa: BLE001
        return data, False
    return data, False


def _newest_headshot(agent: Path) -> Optional[Path]:
    found = [p for p in agent.glob("headshot.*") if p.suffix.lower() in IMAGE_TYPES] if agent.is_dir() else []
    return max(found, key=lambda p: p.stat().st_mtime) if found else None


def set_headshot(data_dir, source, strip_location: bool = False, dry_run: bool = False) -> Dict[str, object]:
    """Copy a photo to agent/headshot.<ext>. An earlier one is kept as agent/headshot-previous.<ext>.
    With strip_location, the photo's metadata block (where a phone keeps GPS location) is left out."""
    src = Path(source).expanduser()
    if not src.is_file():
        raise ProfileError("I can't find a photo at %s." % src)
    ext = src.suffix.lower()
    if ext not in IMAGE_TYPES:
        raise ProfileError("A headshot has to be a .jpg, .png or .webp photo.")
    if src.stat().st_size > 15 * 1024 * 1024:
        raise ProfileError("That photo is over 15 MB. Send a smaller copy.")
    agent = _data_path(data_dir, "agent")
    if paths.is_inside_plugin(agent):
        raise ProfileError("Insured OS never saves inside the plugin folder.")
    dest = agent / ("headshot" + (".jpg" if ext == ".jpeg" else ext))
    data = src.read_bytes()
    stripped = False
    if strip_location:
        data, stripped = strip_photo_metadata(data, ext)
    kept = []
    if not dry_run:
        agent.mkdir(parents=True, exist_ok=True)
        for old in sorted(agent.glob("headshot.*")):
            prev = agent / ("headshot-previous" + old.suffix)
            shutil.copyfile(str(old), str(prev))
            kept.append(prev.name)
            if old != dest:
                try:
                    old.unlink()  # a different file type: the new photo replaces it
                except OSError:
                    pass  # deletes are off in this folder; the newest file is the one used
        _write_bytes(dest, data)
    return {"saved": "agent/" + dest.name, "previous": ["agent/" + k for k in kept], "written": not dry_run,
            "location_stripped": stripped}


def _write_bytes(path: Path, data: bytes) -> None:
    if paths.is_inside_plugin(path):
        raise ProfileError("Insured OS never saves inside the plugin folder.")
    with open(str(path), "wb") as fh:
        fh.write(data)


# ------------------------------------------------------------------ summary


def _voice_status(data_dir) -> Dict[str, str]:
    fm = records.read_frontmatter(_data_path(data_dir, VOICE_REL))
    strength = str(fm.get("strength") or "").strip()
    approved = str(fm.get("approved") or "").strip()
    return {"strength": strength, "approved": approved, "done": bool(strength and approved)}


def summary(data_dir, today=None) -> Dict[str, object]:
    """What's on file about the agent, with private fields masked. Writing numbers and contract
    notes never appear: only whether one is on file."""
    prof = read_profile(data_dir)
    check = validate_profile(data_dir, today=today)
    facts = {}
    for k in list(SCALAR_KEYS) + list(LIST_KEYS):
        v = prof.get(k)
        if isinstance(v, list):
            facts[k] = [str(x) for x in v if str(x).strip()]
        else:
            facts[k] = "" if v is None else str(v).strip()
    states = [{"state": s.get("state", ""), "name": state_name(s.get("state", "")),
               "license_number": str(s.get("license_number", "")), "expires": str(s.get("expires", ""))}
              for s in prof.get("states") or []]
    carriers = []
    seen = []
    for row in _table_rows(data_dir, CARRIERS_REL, "Carrier"):
        first = next(iter(row.values()), "")
        if not first.strip():
            continue
        seen.append(_norm(first))
        carriers.append({
            "carrier": first,
            "products": _private_cell(row, "Products"),
            "contract_level": _private_cell(row, "Contract level"),
            "appointed_in": _private_cell(row, "Appointed"),
            "writing_number": "on file (private)" if _private_cell(row, "Writing number").strip() else "not on file",
        })
    for c in prof.get("carriers") or []:
        cname = str(c.get("name") or c.get("value") or "").strip()
        if not cname or _norm(cname) in seen:
            continue
        seen.append(_norm(cname))
        carriers.append({"carrier": cname, "products": str(c.get("products", "")),
                         "contract_level": str(c.get("contract_level", "")), "appointed_in": "",
                         "writing_number": "on file (private)" if str(c.get("writing_number", "")).strip() else "not on file"})
    disclaimers = [{"name": r.get("Disclaimer", ""), "where": r.get("Where it goes", ""), "text": r.get("Text", "")}
                   for r in _table_rows(data_dir, DISCLAIMERS_REL, "Disclaimer") if r.get("Disclaimer", "").strip()]
    head = _newest_headshot(_data_path(data_dir, "agent"))
    return {"facts": facts, "states": states, "carriers": carriers, "disclaimers": disclaimers,
            "voice": _voice_status(data_dir), "headshot": head.name if head else "",
            "missing": check["missing"], "problems": check["problems"], "expired": check["expired"],
            "soon": check["soon"], "later": check["later"], "blocking": check["blocking"]}


# ------------------------------------------------------------------ checking for secrets without typing them

_SCAN_SUFFIXES = (".md", ".csv", ".json", ".jsonl", ".txt", ".yaml", ".yml")


def scan_secrets(data_dir) -> List[Dict[str, str]]:
    """Look through the data folder's text files for anything shaped like a Social Security number,
    a password value or a bank number, without being told what to look for. Returns
    [{file, kind}] (relative path and what kind of thing); never the value itself. Use it to
    check that nothing the agent typed was saved, instead of searching for the secret."""
    root = Path(data_dir)
    found: List[Dict[str, str]] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in _SCAN_SUFFIXES:
            continue
        try:
            if path.stat().st_size > 5 * 1024 * 1024:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        kinds = []
        if _SSN.search(text) or _SECRET_VALUES[0][0].search(text):
            kinds.append("a Social Security number")
        if _SECRET_VALUES[1][0].search(text):
            kinds.append("a password")
        if _SECRET_VALUES[2][0].search(text):
            kinds.append("a bank number")
        for k in kinds:
            found.append({"file": path.relative_to(root).as_posix(), "kind": k})
    return found
