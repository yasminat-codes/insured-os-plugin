"""One way to find a person (decision D9).

Everything that needs to know "who is this?" comes here: the records
helpers, the compliance engine's lookups, the opt-out tool and the hooks'
recipient keys. A person can be known by many things at once: a lead id,
a household person id, the lead id their household came from
(source_lead_id), an id in the agent's CRM, every phone number and email
address on any of their records. resolve() gathers all of them, so an
opt-out kept under any one of them still counts.

Where the records disagree, the stricter value wins (decision D11):
revoked or no consent over yes, internal do-not-call over a registry
listing over clear, a lead or CRM status of opted_out over anything else.
Records read: clients/*/household.md, leads/open-leads.csv and every
other leads/*.csv (open-leads.csv first), the fallback CRM in
crm/*.csv (leads.csv, people.csv), and the basic recruit tracker's notes
in recruits/*.md (added 2026-11-22, so a recruit's consent and stops are
found the same way as everyone else's; a note with no person_id is known
as R-<file name>).

A household or lead file that exists but can't be read raises
records.UnreadableFileError (decision D4). It never reads as "nobody".

Phone keys are the last 10 digits once a scheme (whatsapp:, tel:, sms:),
an extension (x12, ext 2, ;ext=9, ", 2") and punctuation are gone. Email
keys are the bare address, lowercased ("Ana Ruiz <Ana@Example.com>" and
"mailto:ana@example.com" both give "ana@example.com").
"""

import re
import unicodedata
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

from . import records as _r

CHANNELS = _r.CHANNELS

# Columns or keys that hold an id the agent's CRM gave this person. Records
# that share one are the same person.
CRM_ID_KEYS = ("crm_id", "contact_id", "crm_contact_id", "ghl_id", "ghl_contact_id", "gohighlevel_id",
               "hubspot_id", "hubspot_contact_id")

# Status values (lead row or CRM row) that mean "this person opted out".
OPTED_OUT_STATUSES = frozenset(("opted_out", "opted out", "opt-out", "opt out", "optout", "unsubscribed", "dnd",
                                "do not contact", "do_not_contact", "do-not-contact", "stop", "revoked"))

# The fallback CRM tabs that hold people (see templates/crm-columns.csv).
CRM_PEOPLE_FILES = ("crm/leads.csv", "crm/people.csv")

# ---------------------------------------------------------------- keys

_SCHEME = re.compile(r"^\s*(?:whatsapp|tel|sms|smsto|callto|phone|mobile|cell|fax)\s*:\s*(?://)?", re.I)
_EXTENSION = re.compile(
    r"(?:\s*(?:[,;]\s*(?:ext\.?|extn|extension|x)?|\b(?:ext|extn|extension|x)\.?|#)\s*=?\s*\d{1,6}\s*)$", re.I)
_SPLIT_NUMBERS = re.compile(r"\s*(?:/|\||\bor\b|\band\b|&|\n)\s*", re.I)
_EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
                    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+")


def clean_phone_text(value) -> str:
    """A phone number as written, without a scheme in front or an extension at the end."""
    s = str(value or "").strip()
    while True:
        new = _SCHEME.sub("", s)
        if new == s:
            break
        s = new
    s = _EXTENSION.sub("", s)
    return s.strip()


def phone_key(value) -> str:
    """The last 10 digits of a phone number, or "" when it isn't one.

    Strips whatsapp:/tel:/sms:/phone: in front, an extension at the end
    (x12, ext 2, ext. 4, ;ext=9, ", 2"), +1 and punctuation. A cell that
    holds two numbers gives the first one; use phone_keys() for all of them.
    """
    keys = phone_keys(value)
    return keys[0] if keys else ""


def phone_keys(value) -> List[str]:
    """Every phone number in a cell, as 10-digit keys, in order, no repeats.
    "215-555-0199 / 610-555-0136" gives both; "215-555-0199 x12" gives one."""
    text = str(value or "").strip()
    if not text:
        return []
    out: List[str] = []
    pieces: List[str] = []
    for part in _SPLIT_NUMBERS.split(text):
        # A comma or semicolon separates two numbers only when what follows
        # is long enough to be a number; otherwise it's an extension.
        for bit in re.split(r"[,;]", part):
            if pieces and len(_r.digits(bit)) < 7:
                pieces[-1] = pieces[-1] + "," + bit
            else:
                pieces.append(bit)
    for piece in pieces:
        d = _r.digits(clean_phone_text(piece))
        if len(d) >= 10:
            key = d[-10:]
            if key not in out:
                out.append(key)
    return out


def email_key(value) -> str:
    """The bare address, lowercased: "Ana Ruiz <Ana@Example.com>" -> "ana@example.com". "" if none."""
    keys = email_keys(value)
    return keys[0] if keys else ""


def email_keys(value) -> List[str]:
    out: List[str] = []
    text = str(value or "")
    text = re.sub(r"(?i)\bmailto:", " ", text)
    for m in _EMAIL.finditer(text):
        key = m.group(0).strip(".").lower()
        if key not in out:
            out.append(key)
    return out


def name_key(value) -> str:
    """A full name for comparing: no accents, no punctuation, lowercase, single spaces."""
    t = unicodedata.normalize("NFKD", str(value or ""))
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).lower()
    t = re.sub(r"[^\w\s'-]", " ", t, flags=re.UNICODE)
    return " ".join(t.split())


def _full_name(person: Dict[str, object]) -> str:
    return " ".join(str(person.get(k) or "").strip() for k in ("first_name", "last_name")).strip()


# ---------------------------------------------------------------- strictness

_CONSENT_RANK = {"revoked": 3, "no": 2, "yes": 1, "": 0}


def dnc_rank(value) -> int:
    v = str(value or "").strip().lower()
    if v in ("internal", "do not call", "do_not_call", "yes", "true"):
        return 4
    if v == "both":
        return 3
    if v in ("state", "national", "federal", "registry", "listed"):
        return 2
    if v == "clear":
        return 1
    return 0


def stricter_dnc(values: Iterable[str]) -> str:
    """The strictest do-not-call status. A state listing plus a national one is "both"."""
    vals = [str(v or "").strip().lower() for v in values if str(v or "").strip()]
    if not vals:
        return ""
    best = max(vals, key=dnc_rank)
    if dnc_rank(best) == 4:
        return "internal"
    if dnc_rank(best) == 2:
        kinds = {("state" if v == "state" else "national") for v in vals if dnc_rank(v) == 2}
        if len(kinds) > 1:
            return "both"
        return "state" if kinds == {"state"} else "national"
    return best


def is_opted_out_status(value) -> bool:
    return " ".join(str(value or "").strip().lower().replace("_", " ").split()) in \
        {s.replace("_", " ") for s in OPTED_OUT_STATUSES}


# ---------------------------------------------------------------- loading


# Channels whose written yes is tied to the number it was given for (consent_<channel>_phone).
PINNED_CHANNELS = ("sms", "call", "whatsapp")


class _Rec:
    """One record of a person in one file."""

    __slots__ = ("idx", "source", "file", "person", "own_id", "links", "phones", "emails", "name", "anchor")

    def __init__(self, idx, source, file, person, own_id, links, phones, emails):
        self.idx = idx
        self.source = source            # "household", "lead", "crm" or "recruit"
        self.file = file                # path inside the data folder
        self.person = person            # records-shaped person dict
        self.own_id = own_id            # this record's own person or lead id
        self.links = links              # id keys ("id:..", "crm:..") that tie records together
        self.phones = phones
        self.emails = emails
        self.name = name_key(_full_name(person))
        self.anchor = source == "household"


def _id_values(raw: Dict[str, object], keys: Iterable[str]) -> List[str]:
    out = []
    for k in keys:
        v = str(raw.get(k) or "").strip()
        if v:
            out.append(v)
    return out


def _crm_links(raw: Dict[str, object]) -> Set[str]:
    return {"crm:" + v for v in _id_values(raw, CRM_ID_KEYS)}


def _phones_of(raw: Dict[str, object]) -> List[str]:
    out: List[str] = []
    for k in ("phone", "mobile", "cell", "phone_2", "alt_phone", "whatsapp"):
        for key in phone_keys(raw.get(k)):
            if key not in out:
                out.append(key)
    return out


def _emails_of(raw: Dict[str, object]) -> List[str]:
    out: List[str] = []
    for k in ("email", "email_2", "alt_email"):
        for key in email_keys(raw.get(k)):
            if key not in out:
                out.append(key)
    return out


def _person_from_crm(row: Dict[str, str], rel: str) -> Dict[str, object]:
    """A CRM row in the records person shape (lead or people tab)."""
    if rel.endswith("leads.csv"):
        person = _r._person_from_lead(row)
        person["source"] = "crm"
        return person
    blank = {"status": "", "date": "", "source": "", "wording_ref": ""}
    consent = {}
    for ch in CHANNELS:
        st = _r.normalize_consent_status(row.get("consent_" + ch))
        consent[ch] = dict(blank, status=st)
    return {
        "person_id": (row.get("person_id") or "").strip(), "household_id": (row.get("household_id") or "").strip(),
        "first_name": row.get("first_name", "") or "", "last_name": row.get("last_name", "") or "",
        "role": _r._as_list(row.get("role")), "birthday": row.get("birthday", "") or "",
        "phone": row.get("phone", "") or "", "email": row.get("email", "") or "", "consent": consent,
        "dnc_status": (row.get("dnc_status") or "").strip().lower(), "health_notes": "",
        "state": (row.get("state") or "").strip().upper(), "last_purchase_date": "", "last_inquiry_date": "",
        "source": "crm", "household_slug": "", "status": (row.get("status") or "").strip().lower(),
    }


# The basic recruit tracker's notes (recruits/<name>.md). A note's own
# person_id wins; an older note with none is known by R-<file name>.
RECRUITS_DIR = "recruits"


def recruit_id_for(slug: str) -> str:
    """The id a recruit note with no person_id of its own is known by."""
    return "R-" + str(slug or "").strip()


def _person_from_recruit(fm: Dict[str, object], rel: str, slug: str) -> Dict[str, object]:
    """A recruit note's frontmatter in the records person shape. Consent isn't
    kept on the note (it lives in the consent log, which is what the check
    reads), so every channel starts unknown here. The note's `state` is where
    they live (used for hours, like anyone's); its `licensing_state` is where
    they plan to get licensed and is never read here, so a client who is also
    a recruit keeps her own state for the license and hours checks
    (recruiting review item 1, 2026-11-22). can_sell says whether the note shows them licensed
    and appointed, for the recruiting content rules."""
    blank = {"status": "", "date": "", "source": "", "wording_ref": ""}
    full = " ".join(str(fm.get("name") or "").split())
    first, _sep, last = full.partition(" ")
    pid = str(fm.get("person_id") or "").strip() or recruit_id_for(slug)
    return {
        "person_id": pid, "household_id": "", "first_name": first, "last_name": last, "role": ["recruit"],
        "birthday": "", "phone": str(fm.get("phone") or ""), "email": str(fm.get("email") or ""),
        "consent": {ch: dict(blank) for ch in CHANNELS},
        "dnc_status": str(fm.get("dnc_status") or "").strip().lower(), "health_notes": "",
        "state": str(fm.get("state") or "").strip().upper(), "last_purchase_date": "", "last_inquiry_date": "",
        "can_sell": _truthy_flag(fm.get("licensed")) and _truthy_flag(fm.get("appointed")),
        "source": "recruit", "household_slug": "", "status": str(fm.get("status") or "").strip().lower(),
    }


def _truthy_flag(value) -> bool:
    return value is True or str(value).strip().lower() in ("true", "yes", "1")


def _read_recruit_note(note: Path) -> str:
    """A recruit note's text. One that can't be read still fails closed
    (decision D4), with words about a recruit note, not a household."""
    try:
        return _r.read_household_text(note)
    except _r.UnreadableFileError as exc:
        name = "%s/%s" % (RECRUITS_DIR, note.name)
        raise _r.UnreadableFileError(
            note, "I couldn't read the recruit note %s, so I can't trust what it says about who this recruit is "
                  "or how to reach them." % name,
            "Open it in a text editor, save it as plain text (UTF-8), or move it out of the recruits folder, "
            "then try again.") from exc


def _read_household(path: Path, root: Path):
    """(frontmatter dict, [raw person blocks]) of one household file. Raises
    UnreadableFileError when the file is there but can't be read."""
    text = _r.read_household_text(path)
    fm, body = _r.split_frontmatter(text)
    household = _r.parse_key_values(fm)
    blocks = [raw for raw in _r.parse_blocks(body, "person")
              if any(str(v).strip() for v in raw.values() if v is not None and v != [])]
    return household, blocks


def load_records(data_dir) -> List[_Rec]:
    """Every person record in the data folder: household people first (in
    folder order), then lead rows, then CRM rows, then recruit notes."""
    root = Path(data_dir)
    recs: List[_Rec] = []
    clients = root / "clients"
    if clients.is_dir():
        for hh_file in sorted(clients.glob("*/household.md")):
            household, blocks = _read_household(hh_file, root)
            rel = "clients/%s/household.md" % hh_file.parent.name
            hh_lead = str(household.get("source_lead_id") or "").strip()
            primary = str(household.get("primary_person_id") or "").strip()
            people = [_r._person_from_block(raw, household, hh_file.parent.name) for raw in blocks]
            # Which person the household's source_lead_id belongs to: the
            # primary person, else the only person, else the first one.
            lead_owner = -1
            if hh_lead and people:
                ids = [str(p.get("person_id") or "").strip() for p in people]
                lead_owner = ids.index(primary) if primary in ids else 0
            for i, (raw, person) in enumerate(zip(blocks, people)):
                own = str(person.get("person_id") or "").strip()
                links = {"id:" + v for v in [own] + _id_values(raw, ("source_lead_id", "lead_id")) if v}
                links |= _crm_links(raw)
                if i == lead_owner:
                    links.add("id:" + hh_lead)
                person["file"] = rel
                recs.append(_Rec(len(recs), "household", rel, person, own, links, _phones_of(raw), _emails_of(raw)))
    # Every lead list, leads/open-leads.csv first (records.lead_files), so a lead kept in
    # leads/referrals.csv is found by id like any other, and open-leads.csv's row comes first.
    for lead_file in _r.lead_files(root):
        rel = "leads/" + lead_file.name
        for row in _r.read_csv(lead_file):
            person = _r._person_from_lead(row)
            person["file"] = rel
            own = str(person.get("person_id") or "").strip()
            links = ({"id:" + own} if own else set()) | _crm_links(row)
            recs.append(_Rec(len(recs), "lead", rel, person, own, links, _phones_of(row), _emails_of(row)))
    for rel in CRM_PEOPLE_FILES:
        for row in _r.read_csv(root / rel):
            if not any(str(v or "").strip() for v in row.values()):
                continue
            person = _person_from_crm(row, rel)
            person["file"] = rel
            own = str(person.get("person_id") or "").strip()
            links = ({"id:" + own} if own else set()) | _crm_links(row)
            recs.append(_Rec(len(recs), "crm", rel, person, own, links, _phones_of(row), _emails_of(row)))
    recruits = root / RECRUITS_DIR
    if recruits.is_dir():
        for note in sorted(recruits.glob("*.md")):
            if note.name.lower() == "readme.md" or note.name.startswith("."):
                continue
            fm_lines, _body = _r.split_frontmatter(_read_recruit_note(note))
            fm = _r.parse_key_values(fm_lines)
            if not str(fm.get("name") or "").strip():
                continue
            rel = "%s/%s" % (RECRUITS_DIR, note.name)
            person = _person_from_recruit(fm, rel, note.stem)
            person["file"] = rel
            own = str(person["person_id"])
            recs.append(_Rec(len(recs), "recruit", rel, person, own, {"id:" + own}, _phones_of(fm), _emails_of(fm)))
    return recs


# ---------------------------------------------------------------- clustering


def _clusters(recs: List[_Rec]) -> List[List[_Rec]]:
    parent = list(range(len(recs)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    # 1. Shared ids: a person id, a lead id (source_lead_id), a CRM id.
    by_link: Dict[str, int] = {}
    for r in recs:
        for link in r.links:
            if link in by_link:
                union(by_link[link], r.idx)
            else:
                by_link[link] = r.idx

    def has_anchor(root):
        return any(x.anchor for x in recs if find(x.idx) == root)

    # 2. Records that aren't household people join each other by a shared
    #    phone or email (a lead row and its CRM row).
    loose = [r for r in recs if not r.anchor]
    for i, a in enumerate(loose):
        for b in loose[i + 1:]:
            if find(a.idx) == find(b.idx):
                continue
            if has_anchor(find(a.idx)) and has_anchor(find(b.idx)):
                continue
            if set(a.phones) & set(b.phones) or set(a.emails) & set(b.emails):
                union(a.idx, b.idx)

    # 3. A group with no household person joins the one household person it
    #    shares a phone or email with. When it shares them with two or more
    #    (a couple's landline), the name decides; still unclear, it stays apart.
    groups: Dict[int, List[_Rec]] = {}
    for r in recs:
        groups.setdefault(find(r.idx), []).append(r)
    anchors = [r for r in recs if r.anchor]
    for root, members in list(groups.items()):
        if any(m.anchor for m in members):
            continue
        phones = {p for m in members for p in m.phones}
        emails = {e for m in members for e in m.emails}
        cands = {}
        for a in anchors:
            if phones & set(a.phones) or emails & set(a.emails):
                cands.setdefault(find(a.idx), []).append(a)
        if len(cands) > 1:
            names = {m.name for m in members if m.name}
            cands = {k: v for k, v in cands.items() if any(a.name in names for a in v)}
        if len(cands) == 1:
            union(next(iter(cands)), root)

    out: Dict[int, List[_Rec]] = {}
    for r in recs:
        out.setdefault(find(r.idx), []).append(r)
    return [sorted(v, key=lambda r: r.idx) for _k, v in sorted(out.items())]


# ---------------------------------------------------------------- Person


class Person:
    """Everything known about one person, gathered from every record of them.

    Attributes (all plain values, safe to JSON with to_dict()):
      found       True when at least one record matched. When False the
                  person is unknown and ids/phones/emails hold only what
                  was given, so log lines kept under them still match.
      person_id   the main id: the record whose own id was asked for, else
                  their household person id, else lead id, else CRM id.
      name        "First Last" from the main record (or the first with one).
      ids         every id they're known by: person ids, lead ids,
                  source_lead_id links, CRM ids.
      phones      every phone, as 10-digit keys.
      emails      every email address, as keys.
      records     where each record is: [{"source", "file", "id", "name"}].
      record      the main record in the records.get_person() shape, with
                  the merged values below written in (what the engine reads).
      consent     {channel: {"status", "date", "source", "wording_ref", "file"}},
                  stricter wins: revoked, then no, then yes, then unknown.
      dnc_status  stricter wins: internal, both, state or national, clear.
      status      "opted_out" when any lead or CRM row says so (any of
                  OPTED_OUT_STATUSES), else the main record's status.
      state       the main record's state, else the first one on file.
      states      every state on their records (the engine picks the stricter rules).
      time_zone, zones  the same for a time_zone key, when a record has one.
      last_purchase_date, last_inquiry_date  the latest on any record.
      conflict    True when the identifiers given point at different people.
      matched     {"person_id"|"phone"|"email"|"name": [main ids of the people it matched]}
      unmatched   the identifiers given that matched nobody.
      others      with conflict (or a phone shared by two people), the other
                  people the identifiers matched, as Person objects.
    """

    def __init__(self):
        self.found = False
        self.person_id = ""
        self.name = ""
        self.ids: List[str] = []
        self.phones: List[str] = []
        self.emails: List[str] = []
        self.records: List[Dict[str, str]] = []
        self.record: Dict[str, object] = {}
        self.consent: Dict[str, Dict[str, str]] = {ch: {"status": "", "date": "", "source": "", "wording_ref": "",
                                                         "file": ""} for ch in CHANNELS}
        self.dnc_status = ""
        self.status = ""
        self.state = ""
        self.states: List[str] = []
        self.time_zone = ""
        self.zones: List[str] = []
        self.last_purchase_date = ""
        self.last_inquiry_date = ""
        self.conflict = False
        self.matched: Dict[str, List[str]] = {}
        self.unmatched: List[str] = []
        self.others: List["Person"] = []
        # {record id: {channel: phone key}}: the number a yes kept under that id was given for. A household
        # block's consent_<channel>_phone; for a lead, the lead row's own phone (wave 1 review finding 1).
        self.pins: Dict[str, Dict[str, str]] = {}

    # -- matching log lines

    def keys(self) -> List[str]:
        """Every id, phone key and email key, for matching log lines."""
        out: List[str] = []
        for k in list(self.ids) + list(self.phones) + list(self.emails):
            if k and k not in out:
                out.append(k)
        return out

    def matches_cell(self, cell) -> bool:
        """Does a log line's person_id cell (an id, a phone or an email) point at this person?"""
        c = str(cell or "").strip()
        if not c:
            return False
        if c in self.ids:
            return True
        if self.phones and any(k in self.phones for k in phone_keys(c)):
            return True
        if self.emails and any(k in self.emails for k in email_keys(c)):
            return True
        return False

    @property
    def opted_out_by_status(self) -> bool:
        return self.status == "opted_out"

    def to_dict(self) -> Dict[str, object]:
        return {
            "found": self.found, "person_id": self.person_id, "name": self.name, "ids": list(self.ids),
            "phones": list(self.phones), "emails": list(self.emails), "records": [dict(r) for r in self.records],
            "consent": {k: dict(v) for k, v in self.consent.items()}, "dnc_status": self.dnc_status,
            "status": self.status, "state": self.state, "states": list(self.states), "time_zone": self.time_zone,
            "zones": list(self.zones), "last_purchase_date": self.last_purchase_date,
            "last_inquiry_date": self.last_inquiry_date, "conflict": self.conflict,
            "matched": {k: list(v) for k, v in self.matched.items()}, "unmatched": list(self.unmatched),
            "others": [o.person_id or o.name for o in self.others],
        }

    def __repr__(self):  # pragma: no cover  debugging aid
        return "Person(%r, found=%r, ids=%r, conflict=%r)" % (self.person_id, self.found, self.ids, self.conflict)


def _build(members: List[_Rec], want_id: str = "") -> Person:
    p = Person()
    p.found = True
    main = None
    if want_id:
        main = next((m for m in members if m.own_id == want_id), None)
    if main is None:
        main = next((m for m in members if m.anchor), None) or \
            next((m for m in members if m.source == "lead"), None) or members[0]
    ordered = [main] + [m for m in members if m is not main]
    p.person_id = main.own_id or next((m.own_id for m in ordered if m.own_id), "")
    p.name = _full_name(main.person) or next((_full_name(m.person) for m in ordered if _full_name(m.person)), "")
    for m in ordered:
        for link in sorted(m.links):
            v = link.split(":", 1)[1]
            if v and v not in p.ids:
                p.ids.append(v)
        for k in m.phones:
            if k not in p.phones:
                p.phones.append(k)
        for k in m.emails:
            if k not in p.emails:
                p.emails.append(k)
        entry = {"source": m.source, "file": m.file, "id": m.own_id, "name": _full_name(m.person)}
        if m.source == "recruit":
            entry["can_sell"] = "yes" if m.person.get("can_sell") else "no"
        p.records.append(entry)
    if p.person_id and p.person_id not in p.ids:
        p.ids.insert(0, p.person_id)

    # Consent: stricter wins, details from the record that gave the winning status.
    for ch in CHANNELS:
        best, best_rec = None, None
        for m in ordered:
            c = ((m.person.get("consent") or {}).get(ch) or {})
            st = str(c.get("status") or "")
            if best is None or _CONSENT_RANK.get(st, 0) > _CONSENT_RANK.get(best.get("status", ""), 0):
                best, best_rec = c, m
        if best and best.get("status"):
            pin = str(best.get("phone") or "")
            if not pin and ch in PINNED_CHANNELS and best_rec.source == "lead":
                pin = phone_key(best_rec.person.get("phone"))  # a lead's yes is for the number on the lead row
            p.consent[ch] = {"status": str(best.get("status") or ""), "date": str(best.get("date") or ""),
                             "source": str(best.get("source") or ""),
                             "wording_ref": str(best.get("wording_ref") or ""),
                             "phone": pin, "file": best_rec.file}
    for m in ordered:
        if not m.own_id:
            continue
        pins = {}
        for ch in PINNED_CHANNELS:
            c = ((m.person.get("consent") or {}).get(ch) or {})
            pin = phone_key(c.get("phone"))
            if not pin and m.source == "lead":
                pin = phone_key(m.person.get("phone"))
            if pin:
                pins[ch] = pin
        if pins and m.own_id not in p.pins:
            p.pins[m.own_id] = pins
    p.dnc_status = stricter_dnc(m.person.get("dnc_status") for m in ordered)
    statuses = [str(m.person.get("status") or "") for m in ordered]
    p.status = "opted_out" if any(is_opted_out_status(s) for s in statuses) else statuses[0]
    # A recruit note's home state never joins a client's or lead's own (Fable re-gate R9, 2026-11-22): when the
    # person has another record with a state, that record decides, so a slip on the recruit note can't block the
    # client's quotes. A recruit-only person still gets their note's state for hours.
    # (Re-gate 2, S9: a client or lead record with no state doesn't take the recruit note's either.)
    client_state = any(m.source != "recruit" for m in ordered)
    for m in ordered:
        if client_state and m.source == "recruit":
            continue
        st = str(m.person.get("state") or "").strip().upper()
        if st and st not in p.states:
            p.states.append(st)
        tz = str(m.person.get("time_zone") or "").strip()
        if tz and tz not in p.zones:
            p.zones.append(tz)
    p.state = p.states[0] if p.states else ""
    p.time_zone = p.zones[0] if p.zones else ""
    p.last_purchase_date = max((str(m.person.get("last_purchase_date") or "") for m in ordered), default="")
    p.last_inquiry_date = max((str(m.person.get("last_inquiry_date") or "") for m in ordered), default="")

    rec = dict(main.person)
    rec["consent"] = {}
    for ch in CHANNELS:
        c = p.consent[ch]
        rec["consent"][ch] = {k: c[k] for k in ("status", "date", "source", "wording_ref")}
        if c.get("phone"):
            rec["consent"][ch]["phone"] = c["phone"]
    rec["dnc_status"] = p.dnc_status
    rec["status"] = p.status
    if p.state and not str(rec.get("state") or "").strip():
        rec["state"] = p.state
    rec["last_purchase_date"] = p.last_purchase_date
    rec["last_inquiry_date"] = p.last_inquiry_date
    rec["ids"] = list(p.ids)
    rec["phones"] = list(p.phones)
    rec["emails"] = list(p.emails)
    rec["states"] = list(p.states)
    rec["linked_records"] = ["%s#%s" % (r["file"], r["id"]) for r in p.records]
    p.record = rec
    return p


def people(data_dir) -> List[Person]:
    """Every person in the data folder, each with all their records gathered."""
    return [_build(members) for members in _clusters(load_records(data_dir))]


def _unknown(person_id=None, phone=None, email=None, name=None) -> Person:
    p = Person()
    if person_id and str(person_id).strip():
        p.ids.append(str(person_id).strip())
        p.person_id = str(person_id).strip()
    for k in phone_keys(phone):
        p.phones.append(k)
    for k in email_keys(email):
        p.emails.append(k)
    p.name = str(name or "").strip()
    return p


def resolve(data_dir, person_id=None, phone=None, email=None, name=None) -> Person:
    """Find one person by any mix of id, phone, email and full name.

    Always returns a Person; check .found. Unknown identifiers still come
    back in .ids/.phones/.emails so log lines kept under them match.
    When the identifiers point at different people, .conflict is True,
    .matched says who each one matched, and the person returned is the one
    the person_id matched (else the phone's, then the email's, then the
    name's). A name only counts when it matches someone exactly; a name
    that matches nobody is listed in .unmatched, not a conflict.
    Raises records.UnreadableFileError when a household, lead, CRM or
    recruit note file is there but can't be read.
    """
    given = {}
    if person_id is not None and str(person_id).strip():
        given["person_id"] = str(person_id).strip()
    if phone is not None and str(phone).strip():
        given["phone"] = str(phone).strip()
    if email is not None and str(email).strip():
        given["email"] = str(email).strip()
    if name is not None and name_key(name):
        given["name"] = str(name).strip()
    if not given:
        return _unknown()
    groups = _clusters(load_records(data_dir))

    hits: Dict[str, List[int]] = {}
    for kind, value in given.items():
        found = []
        for gi, members in enumerate(groups):
            if kind == "person_id":
                ok = any(("id:" + value) in m.links or ("crm:" + value) in m.links for m in members)
            elif kind == "phone":
                want = phone_keys(value)
                ok = bool(want) and any(set(want) & set(m.phones) for m in members)
            elif kind == "email":
                want = email_keys(value)
                ok = bool(want) and any(set(want) & set(m.emails) for m in members)
            else:
                ok = any(m.name and m.name == name_key(value) for m in members)
            if ok:
                found.append(gi)
        hits[kind] = found

    unmatched = [k for k in given if not hits[k]]
    used = [k for k in ("person_id", "phone", "email", "name") if k in given and hits[k]]
    if not used:
        p = _unknown(person_id, phone, email, name)
        p.unmatched = unmatched
        return p
    common = set(hits[used[0]])
    for k in used[1:]:
        common &= set(hits[k])
    conflict = not common
    if common:
        # Several people fit everything given (a shared landline): take the
        # one the first identifier listed first, and name the others.
        order = [gi for gi in hits[used[0]] if gi in common]
        chosen = order[0]
        others = [gi for gi in order[1:]]
    else:
        chosen = hits[used[0]][0]
        others = sorted({gi for k in used for gi in hits[k]} - {chosen})
    p = _build(groups[chosen], want_id=given.get("person_id", ""))
    p.conflict = conflict
    built = {chosen: p}
    for gi in others:
        built[gi] = _build(groups[gi])
    p.others = [built[gi] for gi in others]
    p.matched = {k: [built[gi].person_id or built[gi].name if gi in built else _build(groups[gi]).person_id
                     for gi in hits[k]] for k in given}
    p.unmatched = unmatched
    # What was given but isn't on any record still counts for log lines.
    for k in phone_keys(given.get("phone")):
        if k not in p.phones:
            p.phones.append(k)
    for k in email_keys(given.get("email")):
        if k not in p.emails:
            p.emails.append(k)
    return p


def find_by_name(data_dir, name) -> List[Person]:
    """Everyone whose full name matches exactly (accents, case and spacing ignored)."""
    want = name_key(name)
    if not want:
        return []
    return [p for p in people(data_dir) if any(name_key(r["name"]) == want for r in p.records)]
