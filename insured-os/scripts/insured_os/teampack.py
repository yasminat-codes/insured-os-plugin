"""The team starter pack (decision D30): an agency owner's rules, carried into each agent's folder.

What a pack holds, and nothing else:
  - the compliance settings from rules/compliance-profile.md that make the check stricter
    (states_called_into, quiet_hours_override, carrier_ad_preapproval, upline_social_rules), only once the
    owner has finished their own compliance profile, and only the ones that are filled in; plus the lines
    under its "## " sections (disclaimers, carrier or upline rules)
  - the rows of rules/approved-templates.md, rules/consent-wording.md and agent/disclaimers.md
  - the check levels from rules/my-rules.json, offered for the importing agent to accept separately
  - the agency name from agent/profile.md
Never people, clients, leads, logs, drafts, skill state, licenses, voice or the profile itself.
Before a row goes in, it's checked for any name, phone or email of a person on the owner's file
(and anything shaped like a Social Security number); a row that has one is left out and reported.
The owner's own identity is taken out too: a sentence with the owner's name, NPN, license number,
phone or email is cut from disclaimers and profile lines (the agency-level sentences stay), and a
template or consent wording that carries it is left out. Each cut is reported. Texting registration
(a2p_10dlc_registered) belongs to a phone number, not the agency, so it isn't exported.

Importing merges, and stricter wins, without ever turning something unproven into proof:
  - approved templates are never approved for the agent: they go under "From your team, needs your okay"
    in rules/approved-templates.md, outside the table the check reads, so none of them sends on its own
    until the agent reads it and approves it
  - consent wording is added by id only when no record of the agent's cites that id (households, leads,
    the consent log, crm/*.csv) and the agent's list doesn't have it. A row whose id the records cite, or
    that the list has with other words, is held and reported; it can be added under a new free CW id once
    the agent confirms the date they started using it (wording_dates)
  - disclaimers are added by id; an id that's there with different text is a clash, never overwritten.
    A sentence with an NPN or license number is cut on the way in too (an older pack can still have one)
  - states and carrier pre-approvals: the union of both lists. States wait while the agent's own
    compliance step is open, so the import never ends the safest settings (the step stays open)
  - texting registration: never changed. The agent's own number is theirs; a difference is reported
  - quiet hours: the narrower window
  - upline social rules: the agent's own, with the pack's added when they differ
  - texting_provider, licenses, voice, the agent's profile and settings.json are never touched
  - a template or consent wording that names the exporting owner (export's own owner-name check, with the
    owner's name worked out from the pack's words and the agent's upline), or a template that names the
    owner's business when the agent's profile has another business or none, still comes in (templates
    still wait for the agent's okay) with a warning in "warnings" and on its row
"""

import json
import re
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import identity, paths, records
from . import settings as settings_mod
from .compliance import levels, rules as compliance_rules

PACK_KIND = "insured-os-team-pack"
PACK_VERSION = 1

PROFILE = "rules/compliance-profile.md"
RULE_SETTINGS = levels.SETTINGS_FILE
TEMPLATES = "rules/approved-templates.md"
WORDING = "rules/consent-wording.md"
DISCLAIMERS = "agent/disclaimers.md"
AGENT_PROFILE = "agent/profile.md"

# Files an import never writes, whatever the pack says.
NEVER_TOUCHED = ("agent/profile.md", "agent/licenses.md", "agent/brand-voice.md", "agent/carriers.md",
                 "agent/contracts.md", "rules/states.md", "settings.json (except team_pack)")

SETTING_KEYS = ("states_called_into", "a2p_10dlc_registered", "quiet_hours_override", "carrier_ad_preapproval",
                "upline_social_rules")
# What an export carries. a2p_10dlc_registered belongs to a phone number, not the agency, so it stays home.
EXPORT_KEYS = ("states_called_into", "quiet_hours_override", "carrier_ad_preapproval", "upline_social_rules")

# Imported templates wait here, in rules/approved-templates.md but outside its table (the compliance check
# reads only table rows), until the agent approves each one.
PENDING_HEADING = "From your team, needs your okay"
PENDING_INTRO = ("These came in a team pack. They aren't approved: none of them sends on its own until you read "
                 "it and say yes. Then Claude moves it into the table above with the date you approved it.")
_PENDING_LINE = re.compile(r"^- (?P<id>\S+?)\. Channel: (?P<channel>.*?)\. Purpose: (?P<purpose>.*?)\. "
                           r"Text: (?P<text>.*)$")

# Each table: (pack key, file, key column, the header a new table gets)
TABLES = (
    ("approved_templates", TEMPLATES, "template_id", ["template_id", "Purpose", "Channel", "Text", "Approved on"]),
    ("consent_wording", WORDING, "wording_ref", ["wording_ref", "Used on", "Date", "Text"]),
    ("disclaimers", DISCLAIMERS, "disclaimer", ["Disclaimer", "Where it goes", "Required by", "Text"]),
)


class PackProblem(Exception):
    """Something to fix before the pack can be made or used. Plain words."""


def _norm_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(name or "").strip().lower()).strip("_")


def _squash(text) -> str:
    return " ".join(str(text or "").split())


def _read(path: Path) -> str:
    try:
        return records.read_text(path)
    except OSError as exc:
        raise PackProblem("I couldn't open %s (%s). If it's open in another program, close it and try again."
                          % (path.name, exc.__class__.__name__))


# ---------------------------------------------------------------- Markdown tables


def _split_row(line: str) -> List[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _is_rule(cells: List[str]) -> bool:
    return bool(cells) and all(set(c) <= set("-: ") for c in cells)


def find_table(text: str, key_col: str):
    """(header cells, [(line index, cells)], index of the line after the table) for the first table whose
    first header cell is key_col, or None."""
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if s.startswith("|"):
            cells = _split_row(s)
            if cells and _norm_key(cells[0]) == key_col:
                header = cells
                rows = []
                j = i + 1
                end = j
                while j < len(lines):
                    s2 = lines[j].strip()
                    if not s2:
                        j += 1  # a blank line inside the table: the readers in the check skip it too
                        continue
                    if not s2.startswith("|"):
                        break
                    c = _split_row(s2)
                    if c and _norm_key(c[0]) == key_col:
                        break  # a second table
                    if not _is_rule(c):
                        rows.append((j, c))
                    j += 1
                    end = j
                return header, rows, end
        i += 1
    return None


def table_rows(text: str, key_col: str) -> List[Dict[str, str]]:
    found = find_table(text, key_col)
    if not found:
        return []
    header, rows, _end = found
    keys = [_norm_key(h) for h in header]
    out = []
    for _i, cells in rows:
        row = {k: (cells[n] if n < len(cells) else "") for n, k in enumerate(keys)}
        if str(row.get(key_col) or "").strip():
            out.append(row)
    return out


def _cell_text(value) -> str:
    """A pack value as one safe table cell: one line, no pipe."""
    return _squash(str(value or "").replace("|", "/"))


# ---------------------------------------------------------------- frontmatter


def _yaml_value(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        items = []
        for v in value:
            s = str(v)
            items.append(s if re.fullmatch(r"[A-Za-z0-9_.-]+", s) else '"%s"' % s.replace('"', "'"))
        return "[%s]" % ", ".join(items)
    return '"%s"' % _squash(value).replace('"', "'")


def set_frontmatter(text: str, values: Dict[str, object]) -> str:
    """Set key: value lines in the frontmatter, keeping each line's comment. A key that isn't there is added
    before the closing ---. Lines of an old multi-line list under a key are replaced too."""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        lines = ["---", "---"] + lines
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        raise PackProblem("rules/compliance-profile.md has a settings block that never closes (no second ---). "
                          "Fix the file, then try again.")
    done = set()
    i = 1
    while i < end:
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_\-]*)(\s*:)(.*)$", lines[i])
        if m and m.group(1) in values:
            key, rest = m.group(1), m.group(3)
            kept = records._strip_comment(rest)
            comment = rest[len(kept):] if rest.startswith(kept) else ""
            lines[i] = "%s: %s%s" % (key, _yaml_value(values[key]), comment)
            done.add(key)
            j = i + 1
            while j < end and lines[j][:1] in (" ", "\t", "-") and lines[j].strip():
                j += 1
            if j > i + 1:
                del lines[i + 1:j]
                end -= j - (i + 1)
        i += 1
    add = ["%s: %s" % (k, _yaml_value(v)) for k, v in values.items() if k not in done]
    lines[end:end] = add
    return newline.join(lines) + newline


def _profile_settings(text: str) -> Dict[str, object]:
    fm, _body = records.split_frontmatter(text)
    return records.parse_key_values(fm)


# ---------------------------------------------------------------- body sections


def _sections(body: str) -> List[Tuple[str, List[str]]]:
    out: List[Tuple[str, List[str]]] = []
    for line in body.splitlines():
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m and not line.startswith("###"):
            out.append((m.group(1), []))
        elif out and line.strip():
            out[-1][1].append(line.rstrip())
    return out


def merge_sections(text: str, pack_sections: Dict[str, List[str]]) -> Tuple[str, List[Dict[str, str]]]:
    """Add the pack's lines under the same "## " heading (made if missing), skipping lines already there."""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    added: List[Dict[str, str]] = []
    for heading, want in pack_sections.items():
        want = [w for w in (str(x).rstrip() for x in want or []) if w.strip()]
        if not want:
            continue
        idx = next((i for i, l in enumerate(lines)
                    if re.match(r"^##\s+", l) and not l.startswith("###")
                    and _squash(l[2:]).lower() == _squash(heading).lower()), None)
        if idx is None:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append("## %s" % _squash(heading))
            lines.append("")
            idx = len(lines) - 2
        end = idx + 1
        while end < len(lines) and not re.match(r"^#{1,2}\s+", lines[end]):
            end += 1
        have = {_squash(l).lower() for l in lines[idx + 1:end] if l.strip()}
        new = [w for w in want if _squash(w).lower() not in have]
        if not new:
            continue
        insert_at = end
        while insert_at > idx + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
        block = ([""] if insert_at == idx + 1 else []) + new
        if insert_at < len(lines) and lines[insert_at].strip():
            block = block + [""]
        lines[insert_at:insert_at] = block
        added.extend({"section": _squash(heading), "line": _squash(w)} for w in new)
    return newline.join(lines) + newline, added


# ---------------------------------------------------------------- privacy screen for export


class _People:
    def __init__(self, data_dir: Path):
        self.phones = set()
        self.emails = set()
        self.names: List[str] = []
        try:
            everyone = identity.people(data_dir)
        except records.UnreadableFileError as exc:
            raise PackProblem("I couldn't read the people on file to make sure none of them end up in the pack. "
                              "%s %s" % (exc.reason, exc.fix))
        for p in everyone:
            self.phones.update(p.phones)
            self.emails.update(p.emails)
            for r in p.records:
                key = identity.name_key(r.get("name") or "")
                if len(key.split()) >= 2 and key not in self.names:
                    self.names.append(key)
            key = identity.name_key(p.name)
            if len(key.split()) >= 2 and key not in self.names:
                self.names.append(key)

    def why_personal(self, text: str) -> str:
        if not text:
            return ""
        if set(identity.phone_keys(text)) & self.phones or any(
                records.digits(m)[-10:] in self.phones for m in re.findall(r"\+?\d[\d\s().-]{8,}\d", text)):
            return "a client's or lead's phone number"
        if set(identity.email_keys(text)) & self.emails:
            return "a client's or lead's email"
        key = identity.name_key(text)
        flats = {" %s " % key, " %s " % identity.name_key(re.sub(r"(?i)['\u2019]s\b", "", text)),
                 " %s " % re.sub(r"['-]", " ", key)}
        for n in self.names:
            if any(" %s " % n in flat for flat in flats):
                return "a client's or lead's name"
        if re.search(r"\b\d{3}-\d{2}-\d{4}\b", text):
            return "something shaped like a Social Security number"
        return ""


# ---------------------------------------------------------------- the owner's own identity

# An NPN or a license number written out, whoever's it is: "NPN 7654321", "National Producer Number: 123456",
# "PA license 1234567", "Lic. #0H12345", "License No. GA-900006".
_NPN_RE = re.compile(r"\b(?:NPN|National\s+Producer\s+(?:Number|No\.?|#))\s*(?:number|no\.?|#)?\s*[:#]?\s*\d", re.I)
_LICENSE_RE = re.compile(r"\blic(?:ense|ence|\.)?\s*(?:number|num\.?|no\.?|#)?\s*[:#]?\s*[A-Z]{0,3}-?\d{4,}", re.I)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


def _sentences(text: str) -> List[str]:
    return [s for s in _SENTENCE_SPLIT.split(_squash(text)) if s.strip()]


def license_words(text: str) -> str:
    """Why text can't go to other agents as it is: it holds an NPN or a license number. '' when it doesn't."""
    if _NPN_RE.search(text or ""):
        return "an NPN"
    if _LICENSE_RE.search(text or ""):
        return "a license number"
    return ""


class _Owner:
    """The owner's own name, NPN, license numbers, phone and email, from agent/profile.md and agent/licenses.md."""

    def __init__(self, root: Optional[Path], prof: Dict[str, object], prof_text: str):
        self.full_names: List[str] = []
        self.words: List[str] = []  # a first name or the name they go by, matched as a whole word, same case
        self.add_name(prof.get("name") or "", prof.get("goes_by") or "")
        self.numbers: List[str] = []
        self.phones: set = set()
        self.emails: set = set()
        if root is None:
            return  # names only (an import works out the exporting owner's name from the pack)
        npn = _squash(prof.get("npn") or "")
        if npn:
            self.numbers.append(npn)
        for m in re.finditer(r"license_number:\s*[\"']?([A-Za-z0-9-]+)", prof_text or ""):
            self.numbers.append(m.group(1))
        lic = root / "agent" / "licenses.md"
        if lic.is_file():
            for row in table_rows(_read(lic), "state"):
                if str(row.get("license_number") or "").strip():
                    self.numbers.append(str(row["license_number"]).strip())
        self.phones = set(identity.phone_keys(str(prof.get("phone") or "")))
        self.emails = set(identity.email_keys(str(prof.get("email") or "")))

    def add_name(self, full: str, goes_by: str = "") -> None:
        """A full name ("Taylor Brooks") and the name they go by, matched the way export matches the owner."""
        name = _squash(full)
        if len(name.split()) >= 2 and identity.name_key(name) not in self.full_names:
            self.full_names.append(identity.name_key(name))
        for single in (_squash(goes_by), name.split()[0] if name else ""):
            if len(single) >= 3 and single not in self.words:
                self.words.append(single)

    def names_why(self, sentence: str) -> str:
        """The name part of why(): '' unless the sentence holds one of the names."""
        key = " %s " % identity.name_key(sentence)
        if any(" %s " % n in key for n in self.full_names) or any(
                re.search(r"(?<![A-Za-z])%s(?![A-Za-z])" % re.escape(w), sentence) for w in self.words):
            return "your own name; each agent uses their own"
        return ""

    def why(self, sentence: str) -> str:
        """Why a sentence is the owner's own and not the agency's. '' when it isn't."""
        generic = license_words(sentence)
        if generic:
            return "your own %s; each agent adds their own" % generic.split(" ", 1)[1]
        for num in self.numbers:
            pats = [re.escape(num)]
            digits = records.digits(num)
            if len(digits) >= 5:
                pats.append(r"(?<!\d)%s(?!\d)" % re.escape(digits))
            if any(re.search(r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % p, sentence, re.I) for p in pats):
                return "your own NPN or license number; each agent adds their own"
        if set(identity.phone_keys(sentence)) & self.phones or any(
                records.digits(m)[-10:] in self.phones for m in re.findall(r"\+?\d[\d\s().-]{8,}\d", sentence)):
            return "your own phone number; each agent uses their own"
        if set(identity.email_keys(sentence)) & self.emails:
            return "your own email; each agent uses their own"
        return self.names_why(sentence)

    def strip(self, text: str) -> Tuple[str, List[Tuple[str, str]]]:
        """(text without the owner's own sentences, [(sentence cut, why)])."""
        kept, cut = [], []
        for sentence in _sentences(text):
            why = self.why(sentence)
            if why:
                cut.append((sentence, why))
            else:
                kept.append(sentence)
        return " ".join(kept), cut


def strip_license_sentences(text: str) -> Tuple[str, List[Tuple[str, str]]]:
    """(text without sentences that hold an NPN or license number, [(sentence cut, why)]). For imports."""
    kept, cut = [], []
    for sentence in _sentences(text):
        why = license_words(sentence)
        if why:
            cut.append((sentence, "it holds %s, and each agent uses their own" % why))
        else:
            kept.append(sentence)
    return " ".join(kept), cut


def _on_safest(s: Dict[str, object]) -> bool:
    mode = s.get("compliance_mode")
    return settings_mod.using_safest_settings(s) or (isinstance(mode, str) and mode.strip() == settings_mod.SAFEST)


def owner_profile_finished(root: Path) -> Tuple[bool, str]:
    """(finished, why not). The owner's compliance profile counts only when they went through the step for
    real: marked done (not skipped, not the fast lane's safest settings) and something real is in it."""
    try:
        s = settings_mod.load(root)
    except settings_mod.SettingsError:
        return False, "I couldn't read your settings.json, so I can't tell whether your compliance profile is done"
    if not settings_mod._truly_done(s, "compliance_profile") or _on_safest(s):
        return False, "your compliance profile isn't finished yet"
    cp = root / PROFILE
    if not cp.is_file() or not compliance_rules.profile_has_content(_profile_settings(_read(cp))):
        return False, "your compliance profile is still blank"
    return True, ""


def _filled(value) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, (list, tuple, dict)):
        return bool(value)
    return bool(str(value).strip())


# ---------------------------------------------------------------- export


def _rule_settings(data):
    """Keep only recognized settings. A damaged offer can't replace the agent's choices."""
    if not isinstance(data, dict) or data.get("version") != 1:
        return None
    default = data.get("default_level")
    groups = data.get("levels")
    if default not in levels.LEVELS or not isinstance(groups, dict):
        return None
    if any(group not in levels.GROUPS or level not in levels.LEVELS for group, level in groups.items()):
        return None
    return {"version": 1, "default_level": default, "levels": dict(groups)}


def export_pack(data_dir, today: Optional[date] = None, report: Optional[Dict[str, object]] = None
                ) -> Tuple[Dict[str, object], List[Dict[str, str]]]:
    """(pack, left_out). Reads only the four rules files, the agency name and (to keep the owner's own
    identity out) the owner's name, NPN, license numbers, phone and email.

    report, when given, is filled with "stripped" ([{"file", "item", "removed", "why"}]: sentences cut from
    a row or line that stays) and "settings_exported" (bool) with "settings_note" (why not, in plain words).
    """
    root = Path(data_dir)
    people = _People(root)
    left_out: List[Dict[str, str]] = []
    stripped: List[Dict[str, str]] = []
    prof_text = _read(root / AGENT_PROFILE) if (root / AGENT_PROFILE).is_file() else ""
    prof = _profile_settings(prof_text) if prof_text else {}
    owner = _Owner(root, prof, prof_text)
    agency = _squash(prof.get("agency_name") or "")
    pack: Dict[str, object] = {"kind": PACK_KIND, "version": PACK_VERSION, "agency_name": agency,
                               "exported": (today or date.today()).isoformat()}
    path = root / RULE_SETTINGS
    if path.is_file():
        try:
            choices = _rule_settings(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, RecursionError):
            choices = None
        if choices is not None:
            pack["rule_levels"] = choices
        else:
            left_out.append({"file": RULE_SETTINGS, "item": "check levels", "why": "I couldn't read a valid set of check levels."})

    cp_path = root / PROFILE
    settings: Dict[str, object] = {}
    sections: Dict[str, List[str]] = {}
    finished, why_not = owner_profile_finished(root)
    settings_note = ""
    if cp_path.is_file():
        text = _read(cp_path)
        fm = _profile_settings(text)
        if finished:
            for k in EXPORT_KEYS:
                if k not in fm or not _filled(fm[k]):
                    continue
                v = fm[k]
                if k == "upline_social_rules":
                    why = people.why_personal(str(v or "")) or owner.why(str(v or ""))
                    if why:
                        left_out.append({"file": PROFILE, "item": k, "why": why})
                        continue
                settings[k] = v
        else:
            settings_note = ("%s, so its settings (states, calling hours, carrier and upline rules) stay out of "
                             "the pack. Finish it in setup, then export again." % (why_not[:1].upper() + why_not[1:]))
            left_out.append({"file": PROFILE, "item": "compliance settings", "why": why_not})
        _fm, body = records.split_frontmatter(text)
        for heading, lines in _sections(body):
            keep = []
            for line in lines:
                why = people.why_personal(line)
                if why:
                    left_out.append({"file": PROFILE, "item": "%s: %s" % (heading, _squash(line)[:40]), "why": why})
                    continue
                bullet = re.match(r"^(\s*[-*]\s+)", line)
                lead = bullet.group(1) if bullet else ""
                kept, cut = owner.strip(line[len(lead):])
                for sentence, why in cut:
                    stripped.append({"file": PROFILE, "item": heading, "removed": sentence, "why": why})
                if kept.strip():
                    keep.append(lead + kept if cut else line)
            if keep:
                sections[heading] = keep
    pack["compliance_profile"] = {"settings": settings, "sections": sections}

    for key, rel, key_col, _header in TABLES:
        path = root / rel
        rows = table_rows(_read(path), key_col) if path.is_file() else []
        keep_rows = []
        for row in rows:
            rid = row.get(key_col, "")
            why = people.why_personal(" ".join(str(v) for v in row.values()))
            if why:
                left_out.append({"file": rel, "item": rid, "why": why})
                continue
            if key != "disclaimers":
                # A template's or a consent wording's words are taken as a whole (approved, or agreed to), so
                # one that carries the owner's own details is left out rather than cut.
                why = next((w for w in (owner.why(s) for v in row.values() for s in _sentences(str(v))) if w), "")
                if why and key == "consent_wording":
                    why = ("it holds %s, and consent wording has to name whoever will contact the person, so each "
                           "agent needs wording that names them or the agency" % why.split(";")[0])
                elif why:
                    why = "it holds %s, and a template's words are approved as a whole" % why.split(";")[0]
                if why:
                    left_out.append({"file": rel, "item": rid, "why": why})
                    continue
                keep_rows.append({k: _cell_text(v) for k, v in row.items()})
                continue
            new_row = {}
            for k, v in row.items():
                if k == key_col:
                    new_row[k] = _cell_text(v)
                    continue
                kept, cut = owner.strip(str(v or ""))
                for sentence, why in cut:
                    stripped.append({"file": rel, "item": rid, "removed": sentence, "why": why})
                new_row[k] = _cell_text(kept)
            if not str(new_row.get("text") or "").strip() and str(row.get("text") or "").strip():
                left_out.append({"file": rel, "item": rid,
                                 "why": "every sentence in it was your own name, NPN or license details"})
                continue
            keep_rows.append(new_row)
        pack[key] = keep_rows
    if report is not None:
        report["stripped"] = stripped
        report["settings_exported"] = bool(settings)
        report["settings_note"] = settings_note
    return pack, left_out


def read_pack(path) -> Dict[str, object]:
    p = Path(path).expanduser()
    if not p.is_file():
        raise PackProblem("There's no pack at %s." % p)
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise PackProblem("%s isn't a team pack I can read (%s). Ask the agency owner to export it again."
                          % (p.name, exc.__class__.__name__))
    if not isinstance(data, dict) or data.get("kind") != PACK_KIND:
        raise PackProblem("%s isn't an Insured OS team pack. Ask the agency owner to export one with "
                          "ios_teampack.py export." % p.name)
    try:
        version = int(data.get("version") or 0)
    except (TypeError, ValueError):
        version = 0
    if version < 1 or version > PACK_VERSION:
        raise PackProblem("This pack was made by a newer Insured OS (pack version %s). Update Insured OS, then try "
                          "again." % data.get("version"))
    for key, _rel, key_col, _h in TABLES:
        rows = data.get(key) or []
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise PackProblem("The pack's %s list is damaged. Ask the agency owner to export it again." % key)
    cp = data.get("compliance_profile") or {}
    if not isinstance(cp, dict) or not isinstance(cp.get("settings") or {}, dict) \
            or not isinstance(cp.get("sections") or {}, dict):
        raise PackProblem("The pack's compliance settings are damaged. Ask the agency owner to export it again.")
    if "rule_levels" in data and _rule_settings(data["rule_levels"]) is None:
        raise PackProblem("I couldn't read the check levels in this pack. Ask the agency owner to export it again.")
    return data


# ---------------------------------------------------------------- merge (stricter wins)


def _as_list(value) -> List[str]:
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [p.strip() for p in str(value).split(",") if p.strip()]


def _hours(value) -> Optional[Tuple[int, int]]:
    """(start, end) in minutes from ["09:00", "20:00"] or "09:00-20:00". None when unset or unreadable."""
    if value is None or value == "" or value == []:
        return None
    if isinstance(value, (list, tuple)) and len(value) == 2:
        a, b = value
    elif isinstance(value, str) and "-" in value:
        a, b = value.split("-", 1)
    else:
        return None

    def mins(t):
        m = re.match(r"^\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*$", str(t).lower())
        if not m:
            return None
        h, mi = int(m.group(1)), int(m.group(2) or 0)
        if m.group(3) == "pm" and h < 12:
            h += 12
        if m.group(3) == "am" and h == 12:
            h = 0
        if h > 24 or mi > 59:
            return None
        return h * 60 + mi

    s, e = mins(a), mins(b)
    if s is None or e is None:
        return None
    return s, e


def _hhmm(m: int) -> str:
    return "%02d:%02d" % (m // 60, m % 60)


def merge_settings(mine: Dict[str, object], theirs: Dict[str, object], hold_states: bool = False,
                   notes: Optional[List[Dict]] = None, held: Optional[Dict[str, object]] = None
                   ) -> Tuple[Dict[str, object], List[Dict], List[Dict]]:
    """(values to set, changes, clashes). Only keys the pack carries; stricter wins.

    a2p_10dlc_registered is never set (a difference goes in notes). With hold_states, new states aren't set
    either (adding the first state would end the safest settings while the agent's compliance step is open):
    they go in held["states_called_into"] and notes."""
    sets: Dict[str, object] = {}
    changes: List[Dict] = []
    clashes: List[Dict] = []
    notes = notes if notes is not None else []
    held = held if held is not None else {}

    if "states_called_into" in theirs:
        cur = _as_list(mine.get("states_called_into"))
        cur_up = [s.upper() for s in cur]
        add = [s.upper() for s in _as_list(theirs.get("states_called_into")) if s.upper() not in cur_up]
        add = [s for i, s in enumerate(add) if s not in add[:i]]
        if add and hold_states:
            held["states_called_into"] = add
            notes.append({"key": "states_called_into", "yours": cur_up, "pack": add,
                          "why": "your compliance step is still open, so the agency's states (%s) wait for it and "
                                 "the safest settings stay on until you go through it" % ", ".join(add)})
        elif add:
            sets["states_called_into"] = cur_up + add
            changes.append({"key": "states_called_into", "from": cur_up, "to": sets["states_called_into"],
                            "why": "the agency calls into %s too, so those states' rules apply" % ", ".join(add)})

    if "a2p_10dlc_registered" in theirs:
        # Registration belongs to a phone number, not the agency: the agent's own answer is never changed.
        pack_val, my_val = theirs.get("a2p_10dlc_registered"), mine.get("a2p_10dlc_registered")
        if pack_val is not True and my_val is True:
            notes.append({"key": "a2p_10dlc_registered", "yours": True, "pack": pack_val,
                          "why": "the agency's texting number isn't registered; yours is, so I kept yours"})

    if "quiet_hours_override" in theirs:
        a, b = _hours(mine.get("quiet_hours_override")), _hours(theirs.get("quiet_hours_override"))
        if b is not None:
            new = b if a is None else (max(a[0], b[0]), min(a[1], b[1]))
            if new[0] >= new[1]:
                clashes.append({"key": "quiet_hours_override", "yours": mine.get("quiet_hours_override"),
                                "pack": theirs.get("quiet_hours_override"),
                                "why": "the two calling windows don't overlap, so I kept yours. Ask the agency owner."})
            elif a is None or new != a:
                sets["quiet_hours_override"] = [_hhmm(new[0]), _hhmm(new[1])]
                changes.append({"key": "quiet_hours_override", "from": mine.get("quiet_hours_override"),
                                "to": sets["quiet_hours_override"],
                                "why": "the narrower calling hours win"})

    if "carrier_ad_preapproval" in theirs:
        cur = _as_list(mine.get("carrier_ad_preapproval"))
        low = [c.lower() for c in cur]
        add = [c for c in _as_list(theirs.get("carrier_ad_preapproval")) if c.lower() not in low]
        if add:
            sets["carrier_ad_preapproval"] = cur + add
            changes.append({"key": "carrier_ad_preapproval", "from": cur, "to": sets["carrier_ad_preapproval"],
                            "why": "these carriers want to approve ads and posts first: %s" % ", ".join(add)})

    if "upline_social_rules" in theirs:
        cur = _squash(mine.get("upline_social_rules") or "")
        new = _squash(theirs.get("upline_social_rules") or "")
        if new and new.lower() not in cur.lower():
            sets["upline_social_rules"] = new if not cur else "%s; %s" % (cur, new)
            changes.append({"key": "upline_social_rules", "from": cur, "to": sets["upline_social_rules"],
                            "why": "the agency's social media rules apply too"})
    return sets, changes, clashes


def _table_text(text: str, key_col: str, header_new: List[str], add_rows: List[Dict[str, str]],
                title: str) -> str:
    """text with add_rows appended to its key_col table (a new table at the end when there isn't one)."""
    newline = "\r\n" if "\r\n" in text else "\n"
    found = find_table(text, key_col)
    lines = text.splitlines()
    if found:
        header, _rows, end = found
    else:
        if not lines:
            lines = ["# %s" % title, ""]
        elif lines[-1].strip():
            lines.append("")
        header = header_new
        lines.append("| %s |" % " | ".join(header))
        lines.append("|%s|" % "|".join("---" for _ in header))
        end = len(lines)
    keys = [_norm_key(h) for h in header]
    new_lines = ["| %s |" % " | ".join(_cell_text(r.get(k, "")) for k in keys) for r in add_rows]
    lines[end:end] = new_lines
    return newline.join(lines) + newline


# ---------------------------------------------------------------- what the agent's records cite

_REF_LINE = re.compile(r"^\s*[-\s]*([A-Za-z_]*wording_ref)\s*:\s*(.*)$")


def _ref_value(raw: str) -> str:
    return records._strip_comment(str(raw or "")).strip().strip("'\"").strip()


def cited_wording_ids(data_dir) -> Dict[str, List[str]]:
    """Every consent wording id the agent's records point to: {id in lower case: [file, ...]}.

    Households (any *wording_ref line in clients/*/*.md), leads (the consent_wording_ref column of
    leads/open-leads.csv and lines in leads/*.md), the consent log (wording_ref) and crm/*.csv (any column
    ending in wording_ref). A file that can't be read stops the import (never "nothing cited")."""
    root = Path(data_dir)
    found: Dict[str, List[str]] = {}

    def add(ref, where):
        ref = _ref_value(ref)
        if ref and ref.lower() not in ("none", "null", "n/a"):
            spots = found.setdefault(ref.lower(), [])
            if where not in spots:
                spots.append(where)

    md_files = sorted((root / "clients").glob("*/*.md")) + sorted((root / "leads").glob("*.md"))
    for f in md_files:
        try:
            text = records.read_text(f)
        except OSError as exc:
            raise PackProblem("I couldn't read %s to see which consent wording your records point to (%s), so I "
                              "didn't bring in anything. Close it if it's open, then try again."
                              % (f.relative_to(root), exc.__class__.__name__))
        for line in text.splitlines():
            m = _REF_LINE.match(line)
            if m:
                add(m.group(2), str(f.relative_to(root)).replace("\\", "/"))
    csvs = [root / "leads" / "open-leads.csv", root / "logs" / "consent-log.csv"] + sorted((root / "crm").glob("*.csv"))
    for f in csvs:
        if not f.is_file():
            continue
        rel = str(f.relative_to(root)).replace("\\", "/")
        try:
            rows = records.read_csv(f)
        except records.UnreadableFileError as exc:
            raise PackProblem("I couldn't read %s to see which consent wording your records point to, so I didn't "
                              "bring in anything. %s %s" % (rel, exc.reason, exc.fix))
        except OSError as exc:
            raise PackProblem("I couldn't read %s to see which consent wording your records point to (%s), so I "
                              "didn't bring in anything. Close it if it's open, then try again."
                              % (rel, exc.__class__.__name__))
        for row in rows:
            for k, v in row.items():
                if k and _norm_key(k).endswith("wording_ref"):
                    add(v, rel)
    return found


def _list_ids(text: str) -> List[str]:
    """The first cell of every row of every table in a consent wording file (the check reads them all)."""
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("|"):
            continue
        cells = _split_row(s)
        if not cells or _is_rule(cells) or _norm_key(cells[0]) == "wording_ref" or not cells[0].strip():
            continue
        out.append(cells[0].strip())
    return out


def next_free_wording_id(taken, year: int) -> str:
    """The next CW-YYYY-NN not in taken (ids in lower case)."""
    n = 1
    while ("cw-%d-%02d" % (year, n)) in taken:
        n += 1
    return "CW-%d-%02d" % (year, n)


# ---------------------------------------------------------------- templates that wait for the agent's okay


def pending_templates(text: str) -> Dict[str, Dict[str, str]]:
    """{id in lower case: {"template_id", "channel", "purpose", "text"}} under the "needs your okay" heading."""
    out: Dict[str, Dict[str, str]] = {}
    inside = False
    for line in text.splitlines():
        if re.match(r"^#{1,2}\s+", line):
            inside = _squash(line.lstrip("#")).lower() == PENDING_HEADING.lower()
            continue
        if inside:
            m = _PENDING_LINE.match(line.strip())
            if m:
                out[m.group("id").lower()] = {"template_id": m.group("id"), "channel": m.group("channel"),
                                              "purpose": m.group("purpose"), "text": m.group("text")}
    return out


def _pending_line(row: Dict[str, str]) -> str:
    def clean(v):
        return _cell_text(v).replace(". Channel:", ", Channel:").replace(". Purpose:", ", Purpose:") \
            .replace(". Text:", ", Text:")
    tid = re.sub(r"\s+", "-", _cell_text(row.get("template_id"))).rstrip(".")
    return "- %s. Channel: %s. Purpose: %s. Text: %s" % (tid, clean(row.get("channel")) or "any",
                                                         clean(row.get("purpose")) or "not given",
                                                         clean(row.get("text")))


def _add_pending(text: str, rows: List[Dict[str, str]]) -> str:
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines() if text else ["# Approved templates", ""]
    idx = next((i for i, l in enumerate(lines) if re.match(r"^##\s+", l) and not l.startswith("###")
                and _squash(l[2:]).lower() == PENDING_HEADING.lower()), None)
    new = [_pending_line(r) for r in rows]
    if idx is None:
        while lines and not lines[-1].strip():
            lines.pop()
        lines += ["", "## %s" % PENDING_HEADING, "", PENDING_INTRO, ""] + new
        return newline.join(lines) + newline
    end = idx + 1
    while end < len(lines) and not re.match(r"^#{1,2}\s+", lines[end]):
        end += 1
    insert_at = end
    while insert_at > idx + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    block = new + ([""] if insert_at < len(lines) else [])
    lines[insert_at:insert_at] = block
    return newline.join(lines) + newline


# ---------------------------------------------------------------- the import plan


def _agent_step_done(root: Path, mine: Dict[str, object]) -> bool:
    """Has the agent gone through their own compliance step, so the safest settings are already off?"""
    try:
        s = settings_mod.load(root)
    except settings_mod.SettingsError:
        return False
    if not settings_mod._truly_done(s, "compliance_profile") or _on_safest(s):
        return False
    return not compliance_rules.profile_unfinished(root, mine)


HELD_STATES_HEADING = "From your team pack: confirm in your compliance step"

# A person's name as written in a pack: two or three capitalized words, maybe with a middle initial.
_PERSON = r"[A-Z][a-z\u00e0-\u00ff'\u2019-]+(?:\s+[A-Z]\.)?(?:\s+[A-Z][a-z\u00e0-\u00ff'\u2019-]+){1,2}"
_AGREE_NAME = re.compile(r"\b(?:agree|consent|authorize|allow)s?\s+(?:that|for|to\s+let)?\s*(" + _PERSON
                         + r")(?=\s*(?:,|\(|\bmay\b|\bcan\b|\bto\b|\band\b|\bor\b|\bof\b|\bwith\b|\bfrom\b|\bat\b))")


def _importer_profile(root: Path) -> Dict[str, object]:
    path = root / AGENT_PROFILE
    try:
        return _profile_settings(_read(path)) if path.is_file() else {}
    except PackProblem:
        return {}


def _pack_texts(pack: Dict[str, object]) -> List[str]:
    out = []
    for key in ("approved_templates", "consent_wording"):
        for row in pack.get(key) or []:
            if isinstance(row, dict):
                out.append(_squash(row.get("text") or row.get("Text") or ""))
    return [t for t in out if t]


def exporting_owner(pack: Dict[str, object], root: Path) -> "_Owner":
    """The exporting owner's name, as far as an import can tell, in export's own matcher (_Owner).

    The pack never carries the owner's profile, so the names come from: the importing agent's upline
    (agent/profile.md, upline), a person named with the agency in the pack's words ("Taylor Brooks of
    Peach State Protection Group"), and a person named as the one who may contact ("I agree that Taylor
    Brooks may contact me"). The importing agent's own name never counts: wording that names them is fine."""
    prof = _importer_profile(root)
    mine = {identity.name_key(prof.get(k) or "") for k in ("name", "preferred_name", "goes_by")} - {""}
    my_words = {w.lower() for k in ("name", "preferred_name", "goes_by", "first_name", "last_name")
                for w in str(prof.get(k) or "").split()}
    agency = _squash(pack.get("agency_name") or "")
    agency_key = identity.name_key(agency)
    found: List[str] = []
    upline = _squash(prof.get("upline") or "")
    if len(upline.split()) >= 2:
        found.append(upline)
    texts = _pack_texts(pack)
    pats = [_AGREE_NAME]
    if agency:
        pats.append(re.compile("(" + _PERSON + r")\s*,?\s+(?:of|with|from|at|here\s+at|on\s+behalf\s+of)\s+(?:the\s+)?"
                               + r"\s+".join(re.escape(w) for w in agency.split())))
    for text in texts:
        for rx in pats:
            for m in rx.finditer(text):
                found.append(_squash(m.group(1)))
    owner = _Owner(None, {}, "")
    for name in found:
        key = identity.name_key(name)
        if not key or key in mine or (agency_key and (key in agency_key or agency_key in key)):
            continue
        if any(w in my_words for w in key.split()[:1]):
            continue  # the importing agent's own first name
        owner.add_name(name)
    return owner


def _business_named(text: str, agency: str) -> bool:
    return bool(agency) and (" %s " % identity.name_key(agency)) in (" %s " % identity.name_key(text))


def _import_warning(kind: str, row: Dict[str, str], owner: "_Owner", agency: str, my_agency: str) -> str:
    """Why a template or consent wording from the pack needs a look before the agent uses it. '' when it doesn't."""
    text = _squash(row.get("text"))
    hit = next((s for s in _sentences(text) if owner.names_why(s)), "")
    if hit:
        who = next((n for n in owner.full_names if n in identity.name_key(hit)), "") or next(
            (w for w in owner.words if re.search(r"(?<![A-Za-z])%s(?![A-Za-z])" % re.escape(w), hit)), "")
        who = " ".join(w[:1].upper() + w[1:] for w in who.split()) if who else "someone else"
        if kind == "consent_wording":
            return ("it names %s, not you. Consent wording has to name whoever will contact the person, so "
                    "people who agree through it agree to hear from %s. Use wording that names you or the "
                    "agency" % (who, who))
        return ("it names %s, not you. Change it to your own name before you approve it" % who)
    if kind == "approved_templates" and _business_named(text, agency) and \
            identity.name_key(my_agency) != identity.name_key(agency):
        return ("it names %s, the agency owner's business%s. Check that's the name your clients should see "
                "before you approve it" % (agency, ", and your profile has %s" % my_agency if my_agency else ""))
    return ""


def plan_import(data_dir, pack: Dict[str, object], wording_dates: Optional[Dict[str, date]] = None,
                today: Optional[date] = None) -> Dict[str, object]:
    """What an import would do, and the new text of each file it changes ({"files": {rel: text}}).

    "warnings" ([{"file", "id", "why"}], also "warning" on the row): a template or consent wording whose
    words name the exporting owner (export's owner-name check, with the owner's name as exporting_owner
    finds it), or a template naming the owner's business when the agent's own profile has another
    business or none. They still come in (templates still wait under "needs your okay"); the agent
    reads the warning before approving or using them.

    wording_dates: {pack wording id: the date the agent confirmed they started using it}. Only for a
    wording the plan holds back (its id is cited by the agent's records, or on their list with other words):
    it's then added under the suggested new free id, with that date."""
    root = Path(data_dir)
    today = today or date.today()
    wording_dates = {str(k).strip().lower(): v for k, v in (wording_dates or {}).items()}
    plan: Dict[str, object] = {"agency_name": _squash(pack.get("agency_name") or ""), "files": {}}
    offered = _rule_settings(pack.get("rule_levels"))
    if offered is not None:
        plan["rule_offer"] = {
            "question": "Your agency suggests these check levels. Use them?",
            "options": ["Use theirs (Recommended)", "Keep mine"],
            "settings": offered,
            "groups": levels.describe({"default": offered["default_level"], "groups": offered["levels"]}),
        }
    clashes: List[Dict] = []
    notes: List[Dict] = []
    stripped: List[Dict[str, str]] = []
    warnings: List[Dict[str, str]] = []
    owner = exporting_owner(pack, root)
    agency = _squash(pack.get("agency_name") or "")
    my_agency = _squash(_importer_profile(root).get("agency_name") or "")

    def warn(kind: str, rel: str, rid: str, row: Dict[str, str], out_row: Dict[str, object]) -> None:
        why = _import_warning(kind, row, owner, agency, my_agency)
        if why:
            out_row["warning"] = why
            warnings.append({"file": rel, "id": rid, "why": why})

    cp = pack.get("compliance_profile") or {}
    cp_path = root / PROFILE
    if cp_path.is_file():
        text = _read(cp_path)
    else:
        tmpl = paths.plugin_root() / "templates" / "compliance-profile.md"
        text = tmpl.read_text(encoding="utf-8") if tmpl.is_file() else "---\n---\n\n# Compliance profile\n"
    mine = _profile_settings(text)
    step_done = _agent_step_done(root, mine)
    held: Dict[str, object] = {}
    sets, changes, set_clashes = merge_settings(mine, {k: v for k, v in (cp.get("settings") or {}).items()
                                                       if k in SETTING_KEYS},
                                                hold_states=not step_done, notes=notes, held=held)
    clashes.extend(dict(c, file=PROFILE) for c in set_clashes)
    new_text = set_frontmatter(text, sets) if sets else text
    pack_sections: Dict[str, List[str]] = {}
    for heading, lines in (cp.get("sections") or {}).items():
        if not isinstance(lines, list):
            continue
        keep = []
        for line in lines:
            line = str(line)
            bullet = re.match(r"^(\s*[-*]\s+)", line)
            lead = bullet.group(1) if bullet else ""
            kept, cut = strip_license_sentences(line[len(lead):])
            for sentence, why in cut:
                stripped.append({"file": PROFILE, "item": str(heading), "removed": sentence, "why": why})
            if kept.strip():
                keep.append(lead + kept if cut else line)
        pack_sections[str(heading)] = keep
    if held.get("states_called_into"):
        pack_sections[HELD_STATES_HEADING] = ["- The agency calls into %s. When you go through your compliance "
                                              "profile, add the ones you call into too."
                                              % ", ".join(held["states_called_into"])]
    new_text, lines_added = merge_sections(new_text, pack_sections)
    if new_text != text:
        plan["files"][PROFILE] = new_text
    plan["compliance_settings"] = {"changes": changes, "notes": notes, "held": held,
                                   "kept": [k for k in SETTING_KEYS
                                            if k in (cp.get("settings") or {}) and k not in sets and k not in held]}
    plan["compliance_step_open"] = not step_done
    plan["profile_lines_added"] = lines_added

    # Approved templates: never approved for the agent. They wait under "needs your okay".
    path = root / TEMPLATES
    text = _read(path) if path.is_file() else ""
    have = {str(r.get("template_id") or "").strip().lower(): r for r in table_rows(text, "template_id")}
    waiting = pending_templates(text)
    add, same, rows_out = [], [], []
    for row in pack.get("approved_templates") or []:
        row = {_norm_key(k): _cell_text(v) for k, v in row.items()}
        rid = row.get("template_id", "")
        if not rid:
            continue
        theirs = _squash(row.get("text"))
        mine_row = have.get(rid.lower()) or waiting.get(rid.lower())
        if mine_row is None:
            add.append(row)
            waiting[rid.lower()] = row
            rows_out.append({"id": rid, "channel": row.get("channel", ""), "purpose": row.get("purpose", ""),
                             "text": theirs})
            warn("approved_templates", TEMPLATES, rid, row, rows_out[-1])
            continue
        if _squash(mine_row.get("text")).lower() == theirs.lower():
            same.append(rid)
        else:
            clashes.append({"file": TEMPLATES, "id": rid, "yours": _squash(mine_row.get("text")), "pack": theirs,
                            "why": "the same id with different text; I kept yours and didn't add the pack's"})
    if add:
        plan["files"][TEMPLATES] = _add_pending(text, add)
    plan["approved_templates"] = {"add": [r["template_id"] for r in add], "same": same, "rows": rows_out,
                                  "needs_okay": True}

    # Consent wording: never under an id the agent's records cite, or one their list has with other words.
    path = root / WORDING
    text = _read(path) if path.is_file() else ""
    cited = cited_wording_ids(root)
    have = {str(r.get("wording_ref") or "").strip().lower(): r for r in table_rows(text, "wording_ref")}
    taken = set(cited) | {i.lower() for i in _list_ids(text)} | {
        str((r or {}).get("wording_ref") or "").strip().lower() for r in pack.get("consent_wording") or []
        if isinstance(r, dict)}
    add, same, held_rows, added_as, rows_out = [], [], [], [], []
    for row in pack.get("consent_wording") or []:
        row = {_norm_key(k): _cell_text(v) for k, v in row.items()}
        rid = row.get("wording_ref", "")
        if not rid:
            continue
        theirs = _squash(row.get("text"))
        mine_row = have.get(rid.lower())
        if mine_row is not None and _squash(mine_row.get("text")).lower() == theirs.lower():
            same.append(rid)
            continue
        twin = next((r for r in have.values() if _squash(r.get("text")).lower() == theirs.lower()), None)
        if twin is not None:
            # Already on the agent's list under another id (added earlier under a new id): nothing to do.
            same.append(rid)
            wording_dates.pop(rid.lower(), None)
            continue
        if mine_row is None and rid.lower() not in cited and rid.lower() not in {i.lower() for i in _list_ids(text)}:
            add.append(row)
            have[rid.lower()] = row
            rows_out.append({"id": rid, "date": row.get("date", ""), "used_on": row.get("used_on", ""),
                             "text": theirs})
            warn("consent_wording", WORDING, rid, row, rows_out[-1])
            continue
        if mine_row is not None or rid.lower() in {i.lower() for i in _list_ids(text)}:
            why = ("your list has %s with other words; those people agreed to yours, so I didn't add the "
                   "agency's" % rid)
        else:
            why = ("your records cite %s (%s) for wording that isn't on your list; I didn't add the agency's %s, "
                   "because those people may have agreed to other words. Ask the agent for that wording's text "
                   "and date" % (rid, ", ".join(cited.get(rid.lower(), [])[:3]), rid))
        suggested = next_free_wording_id(taken, today.year)
        taken.add(suggested.lower())
        item = {"id": rid, "suggested_id": suggested, "text": theirs, "date": row.get("date", ""),
                "used_on": row.get("used_on", ""), "why": why, "cited_by": cited.get(rid.lower(), [])}
        confirmed = wording_dates.pop(rid.lower(), None)
        if confirmed is not None:
            if confirmed > today:
                raise PackProblem("The date for %s (%s) is in the future. Use the day the agent really started "
                                  "using that wording." % (rid, confirmed.isoformat()))
            new_row = dict(row, wording_ref=suggested, date=confirmed.isoformat())
            add.append(new_row)
            have[suggested.lower()] = new_row
            added_as.append({"pack_id": rid, "id": suggested, "date": confirmed.isoformat()})
            rows_out.append({"id": suggested, "date": confirmed.isoformat(), "used_on": row.get("used_on", ""),
                             "text": theirs})
            warn("consent_wording", WORDING, suggested, row, rows_out[-1])
            continue
        warn("consent_wording", WORDING, rid, row, item)
        held_rows.append(item)
        clashes.append({"file": WORDING, "id": rid, "yours": _squash((mine_row or {}).get("text")), "pack": theirs,
                        "why": why, "suggested_id": suggested})
    if wording_dates:
        raise PackProblem("%s isn't a consent wording I held back from this pack, so there's nothing to add under "
                          "a new id. Run preview to see the ones held back." % ", ".join(sorted(wording_dates)).upper())
    if add:
        plan["files"][WORDING] = _table_text(text, "wording_ref", TABLES[1][3], add, "Consent wording")
    plan["consent_wording"] = {"add": [r["wording_ref"] for r in add], "same": same, "held": held_rows,
                               "added_as": added_as, "rows": rows_out}

    # Disclaimers: by id; a sentence with an NPN or a license number never comes in.
    path = root / DISCLAIMERS
    text = _read(path) if path.is_file() else ""
    have = {str(r.get("disclaimer") or "").strip().lower(): r for r in table_rows(text, "disclaimer")}
    add, same, rows_out = [], [], []
    for row in pack.get("disclaimers") or []:
        row = {_norm_key(k): _cell_text(v) for k, v in row.items()}
        rid = row.get("disclaimer", "")
        if not rid:
            continue
        clean = {}
        for k, v in row.items():
            if k == "disclaimer":
                clean[k] = v
                continue
            kept, cut = strip_license_sentences(v)
            for sentence, why in cut:
                stripped.append({"file": DISCLAIMERS, "item": rid, "removed": sentence, "why": why})
            clean[k] = _cell_text(kept)
        if row.get("text") and not clean.get("text"):
            continue  # nothing left once the license details are out
        row = clean
        theirs = _squash(row.get("text"))
        mine_row = have.get(rid.lower())
        if mine_row is None:
            add.append(row)
            have[rid.lower()] = row
            rows_out.append({"id": rid, "where_it_goes": row.get("where_it_goes", ""), "text": theirs})
            continue
        if _squash(mine_row.get("text")).lower() == theirs.lower():
            same.append(rid)
        else:
            clashes.append({"file": DISCLAIMERS, "id": rid, "yours": _squash(mine_row.get("text")), "pack": theirs,
                            "why": "the same id with different text; I kept yours and didn't add the pack's"})
    if add:
        plan["files"][DISCLAIMERS] = _table_text(text, "disclaimer", TABLES[2][3], add, "Disclaimers")
    plan["disclaimers"] = {"add": [r["disclaimer"] for r in add], "same": same, "rows": rows_out}

    plan["clashes"] = clashes
    plan["stripped"] = stripped
    plan["warnings"] = warnings
    plan["untouched"] = list(NEVER_TOUCHED) + ["texting_provider and a2p_10dlc_registered in "
                                               "rules/compliance-profile.md",
                                               "settings.json compliance_mode, setup_later and setup_progress"]
    return plan


def apply_plan(data_dir, plan: Dict[str, object], use_rule_levels: bool = False) -> List[str]:
    """Write every changed file (each one a whole-file safe write, no lock file). Returns what was written."""
    root = Path(data_dir)
    written = []
    for rel, text in (plan.get("files") or {}).items():
        if rel not in (PROFILE, TEMPLATES, WORDING, DISCLAIMERS):
            continue  # never anything else, whatever the plan says
        paths.write_text_safely(root / rel, text)
        written.append(rel)
    if use_rule_levels:
        offered = _rule_settings((plan.get("rule_offer") or {}).get("settings"))
        if offered is not None:
            with paths.file_lock(root / "settings.json"):
                levels.save(root, default=offered["default_level"], groups=offered["levels"])
            written.append(RULE_SETTINGS)
    return written
