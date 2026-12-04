"""Households: who is in the family, who is covered, and the record helpers.

Used by the client-profiles skill (and, from wave 2, meetings, which adds
prep_sheet here). Standard library only, Python 3.9+.

Every household is one folder, clients/<slug>/, holding household.md (the
household in the frontmatter, then one ```person block per person and one
```policy block per policy) and, sometimes, policies.md with more policy
blocks. The format is docs/06-data-model.md and is read with records.py.
Nothing here changes that format.

What's here:
  load_household(path)        the household, its people and its policies
  household_map(...)          who is covered and who isn't yet ("next conversations")
  share_copy(...)             a copy safe to hand on: private fields left out
  find_people(...)            possible duplicates of someone, before adding or merging
  consent_summary(...)        consent per channel, as the compliance check reads it
  forget_plan(...)            what removing a household takes away and what stays
  new_household(...)          a new household folder from the template's shape
  add_person(...)             one more person block in a household
  set_person_field(...)       change one field on a person block
  note_flags(...)             what the notes say about sharing and contact, private sentences held back
  add_note(...), replace_note(...)  a dated household note, or one out-of-date note line brought up to date
  prep_sheet(...), prep_text(...)   a one-page meeting prep sheet (meetings skill), private fields left out

Private details (health notes, policy numbers, commission, Social Security,
bank and ID numbers) never appear in anything this module prints, apart from
the agent's own file. Consent and opt-outs are never written here: new
consent goes through ios_consent.py (records.record_consent_grant) and stops
through ios_optout.py, so the compliance check reads them the one way.
"""

import os
import re
from datetime import date, datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import identity
from . import records

# ---------------------------------------------------------------- words and sets

# Policy statuses (docs/06). Covered means a policy that's in force or issued.
COVERED_STATUSES = ("in_force", "issued")
IN_PROGRESS_STATUSES = ("pending", "approved")
ENDED_STATUSES = ("lapsed", "surrendered", "not_taken")
CLAIM_STATUSES = ("claim",)

STATUS_WORDS = {
    "in_force": "in force",
    "issued": "issued",
    "approved": "approved, not in force yet",
    "pending": "applied, waiting on the carrier",
    "lapsed": "lapsed",
    "surrendered": "surrendered",
    "not_taken": "not taken",
    "claim": "claim open",
}

PRODUCT_WORDS = {
    "term": "term life",
    "whole_life": "whole life",
    "iul": "IUL",
    "final_expense": "final expense",
    "annuity": "annuity",
    "other": "policy",
}

# An annuity isn't life coverage: someone with only an annuity is still a
# "no life coverage on file" conversation.
LIFE_PRODUCTS = ("term", "whole_life", "iul", "final_expense", "other", "")

# relationship is an optional key (any key the agent adds is kept, docs/06).
RELATIONSHIP_WORDS = {
    "spouse": "spouse", "wife": "spouse", "husband": "spouse", "partner": "partner",
    "child": "child", "son": "child", "daughter": "child", "stepchild": "child", "stepson": "child",
    "stepdaughter": "child", "kid": "child",
    "parent": "parent", "mother": "parent", "father": "parent", "mom": "parent", "dad": "parent",
    "grandparent": "grandparent", "grandmother": "grandparent", "grandfather": "grandparent",
    "grandchild": "grandchild", "sibling": "sibling", "brother": "sibling", "sister": "sibling",
    "self": "primary", "primary": "primary",
}

# Fields that never leave the agent's own file (docs/06 "private", plus
# anything that's an id number or free text that could hold one).
PRIVATE_PERSON_KEYS = frozenset((
    "health_notes", "underwriting_notes", "medications", "conditions", "ssn", "social_security",
    "social_security_number", "tax_id", "drivers_license", "driver_license", "license_number", "passport",
    "bank", "bank_account", "account_number", "routing_number", "card_number", "medicare_number", "notes",
))
PRIVATE_POLICY_KEYS = frozenset((
    "policy_number", "commission_type", "commission_advance_amount", "commission_chargeback_months",
    "writing_number", "notes", "underwriting_notes", "bank_account", "routing_number", "account_number",
))

# Keys set through their own tools, never with set_person_field.
CONSENT_KEY = re.compile(r"^consent_(sms|call|email|whatsapp)(_[a-z_]+)?$")
PROTECTED_KEYS = frozenset(("person_id", "household_id", "dnc_status"))

# Every key identity.py reads a phone or an email from (_phones_of, _emails_of).
# A value under any of them may be what a stop is kept under, so it's never
# blanked or overwritten without being kept in a spare first.
PHONE_KEYS = ("phone", "mobile", "cell", "phone_2", "alt_phone", "whatsapp")
EMAIL_KEYS = ("email", "email_2", "alt_email")

# Where an older phone or email goes when a new one replaces it, so a stop
# kept under the old one still counts (identity.py reads these keys).
EXTRA_PHONE_KEYS = ("phone_2", "alt_phone")
EXTRA_EMAIL_KEYS = ("email_2", "alt_email")

# Keys that change who may be called or which state's rules apply: the
# business-relationship dates open calls to numbers on a Do Not Call list,
# and state and time zone decide licensing and quiet hours. They need a
# source, and a date can't be in the future.
GATED_KEYS = ("last_purchase_date", "last_inquiry_date", "state", "time_zone")
GATED_WORDS = {
    "last_purchase_date": "a purchase date starts the window where calls to a number on a Do Not Call list can go",
    "last_inquiry_date": "an inquiry date starts the window where calls to a number on a Do Not Call list can go",
    "state": "their state decides which license and which state rules apply",
    "time_zone": "their time zone decides the hours calls and texts can go",
}
HOUSEHOLD_FIELDS = ("preferred_channel", "next_review", "name", "primary_person_id", "state")

# Values that mean a person asked not to be contacted, kept in a record rather than a log.
STOP_VALUES = frozenset(("no", "revoked"))

# Words a "next conversation" line never uses (they read as pressure).
PUSHY_WORDS = ("urgent", "act now", "don't wait", "before it's too late", "must", "need to buy", "limited time",
               "sell", "upsell", "cross-sell", "close", "opportunity", "guarantee", "hurry", "today only")


class HouseholdError(Exception):
    """Something the agent can fix: no such household, a file that can't be read."""


class NeedsQuestion(Exception):
    """The tool can't pick for the agent: two households match, or someone may already be on file."""

    def __init__(self, message: str, choices: Optional[List[Dict[str, object]]] = None):
        Exception.__init__(self, message)
        self.choices = choices or []


# ---------------------------------------------------------------- small helpers


def _s(value) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return ", ".join(str(v).strip() for v in value if str(v).strip())
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).strip()


def _full_name(raw: Dict[str, object]) -> str:
    return " ".join(p for p in (_s(raw.get("first_name")), _s(raw.get("last_name"))) if p).strip()


def parse_day(value) -> Optional[date]:
    s = _s(value)[:10]
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def age_on(birthday, today: date) -> Optional[int]:
    born = parse_day(birthday)
    if born is None or born > today:
        return None
    years = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    return years


def _money(value) -> str:
    s = _s(value).replace(",", "").replace("$", "")
    if not s:
        return ""
    try:
        amount = float(s)
    except ValueError:
        return ""
    return "${:,.0f}".format(amount) if amount == int(amount) else "${:,.2f}".format(amount)


def slugify(text: str) -> str:
    s = identity.name_key(text) if text else ""
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return s or "household"


# ---------------------------------------------------------------- reading


def household_file(path) -> Path:
    """The household.md for a folder or a file path."""
    p = Path(path)
    if p.is_dir():
        p = p / "household.md"
    return p


def data_folder_of(hh_file: Path) -> Optional[Path]:
    """The data folder a household sits in (clients/<slug>/household.md), when it has one."""
    folder = hh_file.parent
    if folder.parent.name != "clients":
        return None
    root = folder.parent.parent
    if (root / "logs").is_dir() or (root / "settings.json").is_file():
        return root
    return None


def load_household(path) -> Dict[str, object]:
    """Read one household. Returns {"file", "slug", "household", "people", "policies"}.

    people and policies are the raw flat blocks (empty template blocks left
    out). Raises HouseholdError when there's no file, records.UnreadableFileError
    when it's there but can't be read."""
    hh = household_file(path)
    if not hh.is_file():
        raise HouseholdError("There's no household file at %s." % hh)
    text = records.read_household_text(hh)
    fm, body = records.split_frontmatter(text)
    household = records.parse_key_values(fm)
    people = [raw for raw in records.parse_blocks(body, "person")
              if any(_s(v) for v in raw.values())]
    policies = [raw for raw in records.parse_blocks(body, "policy") if any(_s(v) for v in raw.values())]
    extra = hh.parent / "policies.md"
    if extra.is_file():
        policies.extend(raw for raw in records.parse_blocks(records.read_text(extra), "policy")
                        if any(_s(v) for v in raw.values()))
    return {"file": hh, "slug": hh.parent.name, "household": household, "people": people, "policies": policies}


def list_households(data_dir) -> List[Dict[str, str]]:
    out = []
    clients = Path(data_dir) / "clients"
    if not clients.is_dir():
        return out
    for hh in sorted(clients.glob("*/household.md")):
        try:
            fm, _body = records.split_frontmatter(records.read_household_text(hh))
            front = records.parse_key_values(fm)
        except records.UnreadableFileError:
            front = {}
        out.append({"slug": hh.parent.name, "household_id": _s(front.get("household_id")),
                    "name": _s(front.get("name")) or hh.parent.name})
    return out


def _name_variants(key: str) -> List[str]:
    """A family name as given, and without a plural ending: "joneses" -> "jones", "rosses" -> "ross",
    "johnsons" -> "johnson". Every variant is tried, so "Davis" and "Ross" still match as given."""
    out = [key]
    for suffix in ("es", "s"):
        if key.endswith(suffix) and len(key) > len(suffix) + 1:
            out.append(key[: -len(suffix)])
    return out


def find_household(data_dir, which: str) -> Path:
    """The folder of one household, by slug, household_id, name or a member's name.

    Raises HouseholdError when nothing matches and NeedsQuestion when more than one does."""
    want = _s(which)
    if not want:
        raise HouseholdError("Say which household.")
    root = Path(data_dir)
    # A folder name only counts when it's spelled exactly like a real folder in clients/. On a Mac or
    # Windows the disk ignores case, so clients/Davis would "exist" for the folder davis and hand back
    # a path whose name isn't the real slug. Anything else goes through the name matching below.
    try:
        real_names = set(os.listdir(root / "clients"))
    except OSError:
        real_names = set()
    if want in real_names and (root / "clients" / want / "household.md").is_file():
        return root / "clients" / want
    key = identity.name_key(want)
    bare = " ".join(re.sub(r"\b(the|household|family|familia)\b", " ", key).split())
    variants = set()
    for k in {key, bare}:
        if k:
            variants.update(_name_variants(k))
    hits = []
    for h in list_households(root):
        names = {identity.name_key(h["slug"]), identity.name_key(h["name"]),
                 identity.name_key(h["household_id"])}
        names |= {re.sub(r"\s*household$", "", n) for n in names}
        names |= {n.replace("-", " ") for n in names}
        lasts = {n.split()[-1] for n in names if n}
        if variants & names or variants & lasts:
            hits.append(h)
    if not hits:
        # A member's full name.
        for h in list_households(root):
            try:
                hh = load_household(root / "clients" / h["slug"])
            except (HouseholdError, records.UnreadableFileError):
                continue
            if any(identity.name_key(_full_name(p)) == key for p in hh["people"]):
                hits.append(h)
    if not hits:
        raise HouseholdError("I couldn't find a household called %s in clients/." % want)
    if len(hits) > 1:
        raise NeedsQuestion("More than one household matches %s." % want, hits)
    return root / "clients" / hits[0]["slug"]


# ---------------------------------------------------------------- the household map


def relationship_of(raw: Dict[str, object], primary_id: str, age: Optional[int]) -> str:
    rel = RELATIONSHIP_WORDS.get(_s(raw.get("relationship")).lower(), _s(raw.get("relationship")).lower())
    if rel:
        return rel
    if primary_id and _s(raw.get("person_id")) == primary_id:
        return "primary"
    if age is not None and age < 18:
        return "child"
    return "adult"


def _policy_line(pol: Dict[str, object], names: Dict[str, str]) -> Dict[str, object]:
    product = _s(pol.get("product_type")).lower()
    status = _s(pol.get("status")).lower()
    bens = []
    for part in _s(pol.get("beneficiaries")).split(","):
        bits = [b.strip() for b in part.split(":")]
        if not bits or not bits[0]:
            continue
        who = names.get(bits[0], bits[0])
        share = (bits[1] + "%") if len(bits) > 1 and bits[1] else ""
        kind = bits[2] if len(bits) > 2 else ""
        bens.append({"person": who, "share": share, "type": kind})
    return {
        "policy_id": _s(pol.get("policy_id")),
        "carrier": _s(pol.get("carrier")),
        "product": PRODUCT_WORDS.get(product, product.replace("_", " ") or "policy"),
        "product_type": product,
        "product_name": _s(pol.get("product_name")),
        "face_amount": _money(pol.get("face_amount")),
        "status": status,
        "status_words": STATUS_WORDS.get(status, status.replace("_", " ") or "status not set"),
        "issue_date": _s(pol.get("issue_date")),
        "conversion_deadline": _s(pol.get("conversion_deadline")),
        "beneficiaries": bens,
    }


def _describe(policy: Dict[str, object]) -> str:
    bits = [b for b in (policy["product"], policy["carrier"], policy["face_amount"]) if b]
    return "%s, %s" % (", ".join(bits) or "policy", policy["status_words"])


def _who_words(name: str, rel: str, age: Optional[int]) -> str:
    label = {"primary": "", "adult": "adult in the household"}.get(rel, rel)
    parts = [p for p in (label, str(age) if age is not None else "") if p]
    return "%s (%s)" % (name, ", ".join(parts)) if parts else name


def next_conversation_words(name: str, rel: str, age: Optional[int], kind: str) -> str:
    """One calm line for the agent. Never pressure, never a promise."""
    first = name.split(" ")[0] if name else "They"
    if kind == "lapsed":
        return ("Coverage on file has ended. A caring check-in to hear what changed, and whether %s would like "
                "to talk it through." % first)
    if kind == "annuity_only":
        return ("An annuity is on file but no life coverage. Worth asking at the next review whether %s would "
                "like to talk about it." % first)
    if rel in ("spouse", "partner"):
        return ("No coverage on file. Worth a gentle question at the next review about what %s would want in "
                "place for the family." % first)
    if rel == "child" and (age is None or age < 18):
        return ("No coverage on file. If the parents are interested, coverage for children (a child rider or a "
                "small policy of their own) can be part of the next review.")
    if rel in ("parent", "grandparent"):
        return ("No coverage on file. If it comes up naturally, ask whether %s has what they'd want in place "
                "for final costs." % first)
    return "No coverage on file. Worth asking at the next review whether %s would like to talk about coverage." % first


def _stop_on_file(data_dir: Optional[Path], raw: Dict[str, object]) -> str:
    """Plain words when this person has a standing stop or is on the agent's own do-not-call list."""
    if data_dir is None:
        return ""
    if _s(raw.get("dnc_status")).lower() == "internal":
        return "on your own do-not-call list"
    pid, phone, email = _s(raw.get("person_id")), _s(raw.get("phone")), _s(raw.get("email"))
    if not (pid or phone or email):
        return ""
    try:
        if records.is_opted_out(data_dir, person_id=pid or None, phone=phone or None, email=email or None):
            return "a stop is on file"
    except records.UnreadableFileError:
        return "the stop list can't be read right now, so treat them as stopped"
    return ""


def household_map(path, today: Optional[date] = None, data_dir=None) -> Dict[str, object]:
    """Who in the household is covered, who's in progress, and who isn't covered yet.

    Uncovered members (no in-force or issued life policy as the insured) are
    the "next conversations", in calm words, unless a stop is on file for
    them (then they're listed as not for outreach). Never shows a policy
    number, health notes or commission."""
    today = today or records.agent_today(data_dir)
    hh = load_household(path)
    front = hh["household"]
    dd = Path(data_dir) if data_dir else data_folder_of(hh["file"])
    primary = _s(front.get("primary_person_id"))
    names = {_s(p.get("person_id")): _full_name(p) for p in hh["people"] if _s(p.get("person_id"))}
    policies = [dict(_policy_line(pol, names), insured=_s(pol.get("insured_person_id")),
                     owner=_s(pol.get("owner_person_id"))) for pol in hh["policies"]]
    members, covered, in_progress, next_conv, not_for_outreach, claims = [], [], [], [], [], []
    rank = {"spouse": 0, "partner": 0, "primary": 1, "adult": 2, "parent": 3, "grandparent": 3, "sibling": 4,
            "child": 5, "grandchild": 6}
    for raw in hh["people"]:
        pid = _s(raw.get("person_id"))
        name = _full_name(raw) or pid or "Someone with no name yet"
        age = age_on(raw.get("birthday"), today)
        rel = relationship_of(raw, primary, age)
        own = [p for p in policies if pid and p["insured"] == pid]
        life = [p for p in own if p["product_type"] in LIFE_PRODUCTS]
        status_set = {p["status"] for p in life}
        stop = _stop_on_file(dd, raw)
        entry = {"person_id": pid, "name": name, "relationship": rel, "age": age,
                 "roles": records._as_list(raw.get("role")), "policies": [
                     {k: v for k, v in p.items() if k not in ("insured", "owner")} for p in own],
                 "stop_on_file": stop}
        if status_set & set(CLAIM_STATUSES):
            entry["coverage"] = "claim"
            claims.append(entry)
        elif status_set & set(COVERED_STATUSES):
            entry["coverage"] = "covered"
            covered.append(entry)
        elif status_set & set(IN_PROGRESS_STATUSES):
            entry["coverage"] = "in_progress"
            in_progress.append(entry)
        else:
            kind = "lapsed" if status_set & set(ENDED_STATUSES) else (
                "annuity_only" if own and not life else "none")
            entry["coverage"] = "not_covered"
            entry["why"] = {"lapsed": "coverage on file has ended", "annuity_only": "annuity only, no life coverage",
                            "none": "no coverage on file"}[kind]
            if stop:
                entry["next_conversation"] = ""
                not_for_outreach.append(entry)
            else:
                entry["next_conversation"] = next_conversation_words(name, rel, age, kind)
                next_conv.append(entry)
        members.append(entry)
    next_conv.sort(key=lambda e: (rank.get(e["relationship"], 4), -(e["age"] or 0)))
    held = []
    if claims:
        # A family with an open claim is grieving or dealing with a loss: no coverage conversations now.
        for e in next_conv:
            e["next_conversation"] = ""
        held, next_conv = next_conv, []
    review = _s(front.get("next_review"))
    return {
        "household": {"slug": hh["slug"], "household_id": _s(front.get("household_id")),
                      "name": _s(front.get("name")) or hh["slug"], "state": _s(front.get("state")),
                      "next_review": review},
        "today": today.isoformat(),
        "checked_stops": dd is not None,
        "members": members,
        "covered": covered,
        "in_progress": in_progress,
        "next_conversations": next_conv,
        "not_for_outreach": not_for_outreach,
        "claims": claims,
        "held_for_claim": held,
        "removed": _s(front.get("removed_on")) if "removed-profile" in records._as_list(front.get("tags")) else "",
    }


def map_text(m: Dict[str, object]) -> str:
    h = m["household"]
    lines = ["Household map: %s%s" % (h["name"], (" (%s)" % h["state"]) if h["state"] else "")]

    def who(e):
        return _who_words(e["name"], e["relationship"], e["age"])

    if m["covered"]:
        lines.append("")
        lines.append("Covered")
        for e in m["covered"]:
            pols = [p for p in e["policies"] if p["status"] in COVERED_STATUSES]
            lines.append("- %s: %s" % (who(e), "; ".join(_describe(p) for p in pols)))
    if m["in_progress"]:
        lines.append("")
        lines.append("In progress")
        for e in m["in_progress"]:
            pols = [p for p in e["policies"] if p["status"] in IN_PROGRESS_STATUSES]
            lines.append("- %s: %s" % (who(e), "; ".join(_describe(p) for p in pols)))
    if m["claims"]:
        lines.append("")
        lines.append("Claim on file")
        for e in m["claims"]:
            lines.append("- %s: a claim is open." % who(e))
        lines.append("Not now: no coverage conversations while the claim is open. client-care's claim support "
                     "checklist comes first.")
        if m["held_for_claim"]:
            lines.append("No coverage on file (held while the claim is open): %s."
                         % ", ".join(who(e) for e in m["held_for_claim"]))
    if m["removed"]:
        lines.append("")
        lines.append("This family's profile was removed on %s. Only what keeps their stops working is left, so "
                     "there are no conversations to plan here." % (m["removed"]))
    lines.append("")
    lines.append("Next conversations")
    if m["claims"]:
        lines.append("- None for now, while the claim is open.")
    elif m["removed"]:
        lines.append("- None: this profile was removed.")
    elif not m["next_conversations"] and m["not_for_outreach"]:
        lines.append("- None: everyone without coverage has a stop on file.")
    elif m["next_conversations"]:
        for e in m["next_conversations"]:
            lines.append("- %s: %s" % (who(e), e["next_conversation"]))
    else:
        lines.append("- Everyone on file has coverage or an application in progress.")
    if m["not_for_outreach"]:
        lines.append("")
        lines.append("Not for outreach")
        for e in m["not_for_outreach"]:
            lines.append("- %s: %s, but %s. No sales or marketing to them. If they reach out, you can help."
                         % (who(e), e["why"], e["stop_on_file"]))
    if h["next_review"]:
        lines.append("")
        lines.append("Next review: planned for %s (a plan, not a booked meeting)." % h["next_review"])
    if not m["checked_stops"]:
        lines.append("")
        lines.append("Stops weren't checked (this household isn't inside a data folder). Check before reaching out.")
    return "\n".join(lines)


# ---------------------------------------------------------------- showing a profile to the agent

_ROLE_WORDS = {"insured": "insured", "owner": "policy owner", "payor": "pays the premium",
               "beneficiary": "beneficiary", "prospect": "prospect"}


SHOWABLE_PRIVATE = ("health_notes", "policy_number", "notes", "commission")
_CH_SHORT = {"sms": "texts", "call": "calls", "email": "email", "whatsapp": "WhatsApp"}


def _notes_lines(hh_file: Path) -> List[str]:
    """Free-text lines outside the frontmatter and the person and policy blocks (notes, next conversations)."""
    _fm, body = records.split_frontmatter(records.read_text(hh_file))
    out, inside = [], False
    for line in body.splitlines():
        if re.match(r"^\s*```+\s*[A-Za-z_-]+\s*$", line) and not inside:
            inside = True
            continue
        if inside:
            if re.match(r"^\s*```+\s*$", line):
                inside = False
            continue
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("<!--") or s.startswith("-->"):
            continue
        out.append(s)
    return out


# What the household notes say about sharing (an okay, or a no, to keep someone in the loop) and about how to
# reach people (texting, calls, email, a preference). Notes are free text and can hold anything, so show keeps
# them back; these two kinds are what a run needs to see without opening the file.
_SHARING_RE = re.compile(r"\b(shar(?:e|es|ed|ing)|in the loop|keep \w+ posted|kept posted|permission|"
                         r"authori[sz]\w*|power of attorney|POA|speaks? for)\b", re.I)
_CONTACT_RE = re.compile(r"\b(texts?|texted|texting|sms|calls?|called|calling|e-?mails?|e-?mailed|whatsapp|"
                         r"consent|opt(?:ed)?[- ]?out|stop(?:ped)?|prefers?|preferred|do not contact|"
                         r"don'?t contact|do not call|dnc)\b", re.I)


def _private_in(text: str) -> bool:
    """True when the compliance engine's own scans find anything private (a number, a health detail)."""
    from .compliance import content  # the one sensitive-data scanner; imported here, used as is

    _clean, found = content.scan_sensitive(text, "page")
    return bool(found) or bool(content.scan_health(text, "email"))


def note_flags(hh_file) -> Dict[str, object]:
    """Sentences from the household notes about sharing and about reaching people, safe to show the agent.

    A sentence is shown only when the engine's own scans find nothing private in it; one that holds a number
    or a health detail is counted in "withheld" instead. Everything else in the notes stays back, as before."""
    out = {"sharing": [], "contact": [], "withheld": 0}
    for line in _notes_lines(household_file(hh_file)):
        text = re.sub(r"^[-*+]\s+", "", line).strip()
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            sentence = sentence.strip()
            if not sentence:
                continue
            kind = "sharing" if _SHARING_RE.search(sentence) else ("contact" if _CONTACT_RE.search(sentence) else "")
            if not kind:
                continue
            if _private_in(sentence):
                out["withheld"] += 1
                continue
            out[kind].append(sentence)
    return out


def show(path, private=(), today: Optional[date] = None, data_dir=None) -> Dict[str, object]:
    """The agent's own view of a household, safe to have on screen: people, how they fit, contact details,
    consent per channel (as the check reads it, when the household is in a data folder), coverage and the
    next review. Private fields show as "(private, on file)" unless asked for by name
    (health_notes, policy_number, notes, commission); free-text notes are counted, not shown, unless
    "notes" is asked for."""
    today = today or records.agent_today(data_dir)
    private = set(private or ())
    bad = private - set(SHOWABLE_PRIVATE)
    if bad:
        raise ValueError("--private takes %s." % ", ".join(SHOWABLE_PRIVATE))
    hh = load_household(path)
    front = hh["household"]
    dd = Path(data_dir) if data_dir else data_folder_of(hh["file"])
    primary = _s(front.get("primary_person_id"))
    names = {_s(p.get("person_id")): _full_name(p) for p in hh["people"] if _s(p.get("person_id"))}
    people = []
    for raw in hh["people"]:
        pid = _s(raw.get("person_id"))
        age = age_on(raw.get("birthday"), today)
        entry = {"person_id": pid, "name": _full_name(raw) or pid, "relationship": relationship_of(raw, primary, age),
                 "age": age, "roles": records._as_list(raw.get("role")),
                 "phones": [_s(raw.get(k)) for k in PHONE_KEYS if _s(raw.get(k))],
                 "emails": [_s(raw.get(k)) for k in EMAIL_KEYS if _s(raw.get(k))],
                 "private": {}}
        for k in sorted(PRIVATE_PERSON_KEYS):
            if _s(raw.get(k)):
                want = k if k in ("health_notes", "notes") else ""
                entry["private"][k] = _s(raw.get(k)) if want and want in private else "(private, on file)"
        entry["consent"] = {}
        if dd is not None and pid:
            try:
                c = consent_summary(dd, person_id=pid)["consent"]
                entry["consent"] = {ch: {"status": c[ch]["status"] or "unknown", "proof": c[ch]["proof"],
                                         "stopped": c[ch]["stopped"]} for ch in records.CHANNELS}
            except (HouseholdError, NeedsQuestion, records.UnreadableFileError):
                entry["consent"] = {}
        people.append(entry)
    policies = []
    for pol in hh["policies"]:
        line = _policy_line(pol, names)
        line["insured"] = names.get(_s(pol.get("insured_person_id")), _s(pol.get("insured_person_id")))
        line["owner"] = names.get(_s(pol.get("owner_person_id")), _s(pol.get("owner_person_id")))
        if _s(pol.get("policy_number")):
            line["policy_number"] = _s(pol.get("policy_number")) if "policy_number" in private else "(private, on file)"
        if any(_s(pol.get(k)) for k in pol if k.startswith("commission")):
            line["commission"] = ({k: _s(v) for k, v in pol.items() if k.startswith("commission") and _s(v)}
                                  if "commission" in private else "(private, on file)")
        policies.append(line)
    notes = _notes_lines(hh["file"])
    flags = note_flags(hh["file"])
    pref = _s(front.get("preferred_channel"))
    pref_note = ""
    if pref in ("sms", "whatsapp", "email", "phone") and primary:
        ch = "call" if pref == "phone" else pref
        p0 = next((p for p in people if p["person_id"] == primary), None)
        if p0 and (p0["consent"].get(ch) or {}).get("stopped"):
            pref_note = ("The household's preferred channel is %s, but %s are stopped for %s. Want me to change "
                         "it?" % (_CH_SHORT[ch], _CH_SHORT[ch], p0["name"]))
    return {"household": {"slug": hh["slug"], "name": _s(front.get("name")) or hh["slug"],
                          "state": _s(front.get("state")), "preferred_channel": pref,
                          "next_review": _s(front.get("next_review"))},
            "people": people, "policies": policies,
            "notes": notes if "notes" in private else [], "notes_count": len(notes),
            "notes_about_sharing": flags["sharing"], "notes_about_contact": flags["contact"],
            "notes_withheld": flags["withheld"],
            "preferred_channel_note": pref_note, "checked_records": dd is not None}


def show_text(s: Dict[str, object]) -> str:
    h = s["household"]
    lines = ["%s%s" % (h["name"], (" (%s)" % h["state"]) if h["state"] else "")]
    if h["preferred_channel"]:
        lines.append("Preferred channel: %s" % h["preferred_channel"])
    lines.append("")
    lines.append("People")
    for p in s["people"]:
        bits = [p["relationship"] if p["relationship"] not in ("primary",) else "main contact"]
        if p["age"] is not None:
            bits.append(str(p["age"]))
        roles = ", ".join(_ROLE_WORDS.get(r, r) for r in p["roles"])
        line = "- %s (%s)%s" % (p["name"], ", ".join(bits), (": " + roles) if roles else "")
        lines.append(line)
        contact = ", ".join(p["phones"] + p["emails"])
        if contact:
            lines.append("  Contact: %s" % contact)
        if p["consent"]:
            lines.append("  Consent: " + "; ".join(
                "%s %s%s" % (_CH_SHORT[ch], c["status"], " (stopped)" if c["stopped"] and c["status"] != "revoked" else
                             (" (%s)" % c["proof"] if c["proof"] else "")) for ch, c in p["consent"].items()))
        for k, v in p["private"].items():
            lines.append("  %s: %s" % (k, v))
    lines.append("")
    lines.append("Coverage")
    if not s["policies"]:
        lines.append("- No policies on file.")
    for pol in s["policies"]:
        line = "- %s: %s" % (pol["insured"] or "Insured not named", _describe(pol))
        if pol.get("owner") and pol["owner"] != pol["insured"]:
            line += ". Owner: %s" % pol["owner"]
        if pol["beneficiaries"]:
            line += ". Beneficiaries: " + "; ".join("%s %s %s" % (b["person"], b["share"], b["type"]) for b in
                                                     pol["beneficiaries"])
        if pol.get("policy_number"):
            line += ". Policy number: %s" % pol["policy_number"]
        if pol.get("commission"):
            c = pol["commission"]
            line += ". Commission: %s" % (c if isinstance(c, str) else ", ".join("%s %s" % kv for kv in c.items()))
        lines.append(line + ".")
    if h["next_review"]:
        lines.append("")
        lines.append("Next review: planned for %s (a plan, not a booked meeting)." % h["next_review"])
    if s["notes"]:
        lines.append("")
        lines.append("Notes")
        lines.extend("- " + n.lstrip("- ") for n in s["notes"])
    else:
        for key, head in (("notes_about_sharing", "What the notes say about sharing"),
                          ("notes_about_contact", "What the notes say about reaching them")):
            if s.get(key):
                lines.append("")
                lines.append(head)
                lines.extend("- " + n for n in s[key])
        if s["notes_count"]:
            lines.append("")
            lines.append("Notes on file: %d line%s (they can hold private details; ask to see them)."
                         % (s["notes_count"], "" if s["notes_count"] == 1 else "s"))
        if s.get("notes_withheld"):
            lines.append("%d more note%s about sharing or contact hold%s a private detail, so %s held back too."
                         % (s["notes_withheld"], "" if s["notes_withheld"] == 1 else "s",
                            "s" if s["notes_withheld"] == 1 else "", "it's" if s["notes_withheld"] == 1 else
                            "they're"))
    if s["preferred_channel_note"]:
        lines.append("")
        lines.append(s["preferred_channel_note"])
    return "\n".join(lines)


# ---------------------------------------------------------------- a copy safe to hand on



# What every shared copy leaves out, in the words to pass on with it, and where those details can be had.
LEFT_OUT_WORDS = ("Left out on purpose: health notes, policy numbers, Social Security, bank and ID numbers, "
                  "commission, birthdays, phone numbers, emails, consent details and every free-text note. "
                  "For any of those, they can ask you or call the carrier.")


def _data_dir_of(path) -> Optional[Path]:
    """The data folder a household folder (or its household.md) sits in: <data>/clients/<slug>. None when
    the path isn't laid out that way."""
    p = Path(path)
    if p.name == "household.md":
        p = p.parent
    return p.parent.parent if p.parent.name == "clients" else None


def share_copy(path, today: Optional[date] = None, prepared_by: str = "") -> Dict[str, object]:
    """A plain copy of the household for the agent to hand on (to the family, a son, an attorney the client chose).

    Left out: health and underwriting notes, policy numbers, commission,
    Social Security, bank, card and ID numbers, consent and do-not-call
    details, ids, birthdays, phone numbers, emails and every free-text note.
    The finished text is scanned once more with the compliance engine's own
    sensitive-data and health checks; anything they find is taken out and
    listed in "caught"."""
    from .compliance import content  # the one sensitive-data scanner; imported here, used as is

    today = today or records.agent_today(_data_dir_of(path))
    hh = load_household(path)
    front = hh["household"]
    names = {_s(p.get("person_id")): _full_name(p) for p in hh["people"] if _s(p.get("person_id"))}
    left_out = set()
    for raw in hh["people"]:
        for k, v in raw.items():
            if not _s(v):
                continue
            if k in PRIVATE_PERSON_KEYS or k.startswith("consent_") or k in ("dnc_status", "birthday", "phone",
                                                                               "email") or k in EXTRA_PHONE_KEYS \
                    or k in EXTRA_EMAIL_KEYS:
                left_out.add(k)
    for raw in hh["policies"]:
        for k, v in raw.items():
            if _s(v) and (k in PRIVATE_POLICY_KEYS or k.startswith("commission")):
                left_out.add(k)
    title = _s(front.get("name")) or ("%s household" % hh["slug"].title())
    lines = ["# %s" % title, ""]
    lines.append("Prepared %s%s. Private details are left out: health notes, policy numbers, Social Security, bank "
                 "and ID numbers. For those, call me or check with the carrier." % (
                     today.isoformat(), (" by " + prepared_by) if prepared_by else ""))
    lines.append("")
    lines.append("## Who's in the household")
    for raw in hh["people"]:
        roles = [_ROLE_WORDS.get(r, r) for r in records._as_list(raw.get("role")) if r]
        rel = RELATIONSHIP_WORDS.get(_s(raw.get("relationship")).lower(), _s(raw.get("relationship")).lower())
        bits = [b for b in [rel if rel and rel != "primary" else ""] + roles if b]
        name = _full_name(raw) or "Name not on file"
        lines.append("- %s%s" % (name, (" (%s)" % ", ".join(bits)) if bits else ""))
    lines.append("")
    lines.append("## Coverage")
    if not hh["policies"]:
        lines.append("- No policies on file.")
    for pol in hh["policies"]:
        p = _policy_line(pol, names)
        insured = names.get(_s(pol.get("insured_person_id")), "")
        owner = names.get(_s(pol.get("owner_person_id")), "")
        desc = [p["product_name"] or p["product"]]
        if p["carrier"]:
            desc.append("with " + p["carrier"])
        line = "- %s: %s" % (insured or "Insured not named", " ".join(desc))
        if p["face_amount"]:
            line += ", %s" % p["face_amount"]
        line += ", %s" % p["status_words"]
        if owner and owner != insured:
            line += ". Owner: %s" % owner
        if p["beneficiaries"]:
            line += ". Beneficiaries: " + "; ".join(
                "%s%s%s" % (b["person"], (" " + b["share"]) if b["share"] else "",
                            (" " + b["type"]) if b["type"] else "") for b in p["beneficiaries"])
        lines.append(line + ".")
    text = "\n".join(lines) + "\n"
    cleaned, found = content.scan_sensitive(text, "page")
    caught = []
    for f in found:
        if f.get("severity") != "fixed":
            continue
        m = re.match(r"I took out (.+?)\. ", f.get("message", "") + " ")
        caught.append("Taken out of this copy: %s." % (m.group(1) if m else "a number that looked private"))
    if content.scan_health(cleaned, "email"):
        cleaned = content.drop_health(cleaned, "email")
        caught.append("Taken out of this copy: health details.")
    # The agent's own carrier writing numbers stay private too (wave 1 review finding 19).
    data_dir = _data_dir_of(hh["file"])
    if data_dir is not None:
        from . import profile as profile_mod

        try:
            numbers = profile_mod.private_numbers(data_dir, strict=True)
        except profile_mod.PrivateNumbersUnreadable as exc:
            raise HouseholdError("I couldn't read %s to check this copy for your writing numbers, so I didn't make "
                                 "it. Close the file if it's open in another program (or fix it), then try again."
                                 % exc.file)
        hit = False
        for k in numbers:
            pat = profile_mod.private_number_pattern(k)
            if pat is not None and pat.search(cleaned):
                cleaned = pat.sub("(left out)", cleaned)
                hit = True
        if hit:
            caught.append("Taken out of this copy: a carrier writing number.")
    flags = note_flags(hh["file"])
    return {"household": title, "text": cleaned, "left_out": sorted(left_out), "caught": caught,
            "left_out_words": LEFT_OUT_WORDS, "notes_about_sharing": flags["sharing"],
            "sharing_notes_withheld": flags["withheld"] if not flags["sharing"] else 0}


# ---------------------------------------------------------------- duplicates


def _log_line_count(data_dir: Path, person: "identity.Person") -> Dict[str, int]:
    out = {}
    for rel in ("logs/consent-log.csv", "logs/opt-outs.csv", "logs/touch-log.csv"):
        n = 0
        for row in records.read_csv(Path(data_dir) / rel):
            if person.matches_cell(row.get("person_id", "")):
                n += 1
        out[rel] = n
    return out


def _file_only_stops(person: "identity.Person") -> List[str]:
    """Stops kept in a record rather than a log: consent no or revoked, a Do Not Call value other than
    clear, a lead or CRM status that says opted out. Plain words, one per stop."""
    out = []
    for ch in records.CHANNELS:
        st = _s((person.consent.get(ch) or {}).get("status")).lower()
        if st in STOP_VALUES:
            out.append("%s consent is %s" % (ch, st))
    if person.dnc_status and person.dnc_status != "clear":
        out.append("Do Not Call: %s" % person.dnc_status)
    if person.opted_out_by_status:
        out.append("status says opted out")
    return out


_DNC_RANK = {"": 0, "clear": 0, "national": 1, "state": 1, "both": 2, "internal": 3}


def _local_dnc(data_dir, person: "identity.Person") -> str:
    """The strictest Do Not Call value on the person's own local records (lead rows and household blocks),
    leaving out the CRM's copy, so a CRM-only value can be told apart."""
    best = ""
    ids = set(person.ids)
    for row in records.iter_lead_people(data_dir) + records.iter_household_people(data_dir):
        if _s(row.get("person_id")) in ids:
            v = _s(row.get("dnc_status")).lower()
            if _DNC_RANK.get(v, 0) > _DNC_RANK.get(best, 0):
                best = v
    return best


def _unlogged_stops(data_dir, person: "identity.Person") -> List[Dict[str, str]]:
    """Stops in a record that the safety records don't hold yet, so they still need copying in: what to run
    for each. Empty when every stop on the records is already covered by a dated line in the logs (a STOP that
    set a lead's status, say), so a stop already on file is never recorded twice.

      {"stop": plain words, "channel": sms|call|email|whatsapp|all (for ios_optout.py), or "dnc": the value
       for ios_consent.py --dnc}
    """
    out: List[Dict[str, str]] = []
    covered = {}
    for ch in records.CHANNELS:
        st = records.opt_out_status(data_dir, ch, person=person, logs_only=True)
        covered[ch] = bool(st.get("all_messages"))
    any_logged = any(records.opt_out_status(data_dir, ch, person=person, logs_only=True).get("by")
                     for ch in records.CHANNELS)
    if person.opted_out_by_status and not any_logged:
        out.append({"stop": "status says opted out, with no stop in the logs", "channel": "all"})
    elif not (person.opted_out_by_status and not any_logged):
        for ch in records.CHANNELS:
            st = _s((person.consent.get(ch) or {}).get("status")).lower()
            if st == "revoked" and not covered[ch]:
                out.append({"stop": "%s consent is revoked, with no stop in the logs" % ch, "channel": ch})
    merged = _s(person.dnc_status).lower()
    local = _local_dnc(data_dir, person)
    if _DNC_RANK.get(merged, 0) > _DNC_RANK.get(local, 0):
        out.append({"stop": "Do Not Call: %s (only in the CRM or another record)" % merged, "dnc": merged})
    return out


def find_people(data_dir, name: str = "", phone: str = "", email: str = "") -> Dict[str, object]:
    """Everyone on file who could be this person: same full name, part of the name (a first or last
    name alone), same phone or same email.

    Nothing is merged or changed. "possible_duplicate" is True when someone
    matches on some details but not others (same name, different phone), on
    part of the name only, or when more than one person matches: the agent
    decides. Each match lists the stops kept in its records (file_only_stops)
    and its log lines, so a merge never loses a no, and the stops that still need copying into the safety
    records (unlogged_stops: none when the logs already hold them)."""
    want_name = identity.name_key(name) if name else ""
    want_tokens = set(want_name.split()) if want_name else set()
    want_phones = set(identity.phone_keys(phone)) if phone else set()
    want_emails = set(identity.email_keys(email)) if email else set()
    hits = []
    for person in identity.people(data_dir):
        reasons = []
        rec_names = [identity.name_key(r.get("name", "")) for r in person.records if r.get("name")]
        if want_name and any(n == want_name for n in rec_names):
            reasons.append("name")
        elif want_tokens and any(want_tokens <= set(n.split()) for n in rec_names):
            reasons.append("part of the name")
        if want_phones & set(person.phones):
            reasons.append("phone")
        if want_emails & set(person.emails):
            reasons.append("email")
        if not reasons:
            continue
        differs = []
        if want_phones and person.phones and not (want_phones & set(person.phones)):
            differs.append("phone")
        if want_emails and person.emails and not (want_emails & set(person.emails)):
            differs.append("email")
        if want_name and person.name and "name" not in reasons:
            differs.append("name" if "part of the name" not in reasons else "full name")
        households = sorted({_s(r.get("file", "")).split("/")[1] for r in person.records
                             if _s(r.get("file", "")).startswith("clients/")})
        hits.append({
            "person_id": person.person_id, "name": person.name, "matched_on": reasons, "differs_on": differs,
            "households": households,
            "phones": list(person.phones), "emails": list(person.emails),
            "records": [{"file": r.get("file", ""), "id": r.get("id", "")} for r in person.records],
            "log_lines": _log_line_count(Path(data_dir), person),
            "file_only_stops": _file_only_stops(person),
            "unlogged_stops": _unlogged_stops(data_dir, person),
            "merged_into": _s((person.record or {}).get("merged_into")),
        })
    return {"given": {"name": name, "phone": phone, "email": email}, "matches": hits,
            "possible_duplicate": any(h["differs_on"] for h in hits) or len(hits) > 1}


# ---------------------------------------------------------------- consent, as the check reads it


_PROOF_WORDS = {
    "list_unreadable": "your consent wording list can't be read",
    "not_on_list": "that wording isn't on your consent wording list",
    "before_wording": "they agreed before that wording went into use",
    "source_mismatch": "your list says that wording is used somewhere else than where they agreed",
    "no_date": "there's no date for the yes",
}


def consent_summary(data_dir, person_id: str = "", phone: str = "", email: str = "", name: str = "") -> Dict[str, object]:
    """Consent for each channel through records.consent_for (the logs win), plus whether the yes is a
    written yes the compliance check accepts: a yes with a date, a source and a wording reference that
    the engine's own wording test (decision D19: on the list, in use by then, used where they agreed)
    passes. "proof" says "written", "spoken" (no wording) or "unproven: <why>"."""
    from .compliance import _data  # the engine's own wording test, used as is

    who = identity.resolve(data_dir, person_id=person_id or None, phone=phone or None, email=email or None,
                           name=name or None)
    if not who.found:
        raise HouseholdError("I couldn't find %s in your records." % (person_id or phone or email or name))
    if who.conflict:
        raise NeedsQuestion("Those details belong to different people.",
                            [{"person_id": o.person_id, "name": o.name} for o in [who] + who.others])
    rows = _data.consent_wording_rows(data_dir)
    out = {}
    for ch in records.CHANNELS:
        c = records.consent_for(data_dir, who, ch)
        st = records.opt_out_status(data_dir, ch, who)
        status = c.get("status") or ""
        proof = ""
        if status == "yes":
            ref = _s(c.get("wording_ref"))
            if not ref:
                proof = "on record" if ch == "email" else "spoken"
            elif not (_s(c.get("date")) and _s(c.get("source"))):
                proof = "unproven: " + _PROOF_WORDS["no_date" if not _s(c.get("date")) else "source_mismatch"]
            else:
                fit = _data.wording_fit(rows, ref, _s(c.get("date")), _s(c.get("source")))
                proof = "written" if not fit.get("problem") else "unproven: " + _PROOF_WORDS.get(
                    fit["problem"], fit["problem"])
        out[ch] = {"status": status, "date": c.get("date") or "", "source": c.get("source") or "",
                   "wording_ref": c.get("wording_ref") or "", "from": c.get("from") or "none",
                   "written_yes": proof == "written", "proof": proof,
                   "stopped": bool(st.get("marketing")), "note": st.get("note") or "",
                   "number": (_s(c.get("phone")) if status == "yes" and ch != "email" else "")}
    return {"person_id": who.person_id, "name": who.name, "dnc_status": who.dnc_status, "consent": out}


# ---------------------------------------------------------------- removing a household


# Logs with a person in each line. logs/compliance-log.csv and logs/approvals.jsonl stay as well; their
# lines aren't tied to a person by id, so they aren't counted.
_LOGS_THAT_STAY = ("logs/opt-outs.csv", "logs/consent-log.csv", "logs/touch-log.csv")


def _stop_lines(root: Path, person: "identity.Person") -> List[Dict[str, str]]:
    """Every dated stop about this person: opt-out lines and "revoked" consent lines."""
    out = []
    for row in records.read_csv(root / "logs/opt-outs.csv"):
        if person.matches_cell(row.get("person_id", "")):
            out.append({"file": "logs/opt-outs.csv", "key": _s(row.get("person_id")),
                        "channel": _s(row.get("channel")).lower() or "all", "timestamp": _s(row.get("timestamp"))})
    for row in records.read_csv(root / "logs/consent-log.csv"):
        if _s(row.get("action")).lower() == "revoked" and person.matches_cell(row.get("person_id", "")):
            out.append({"file": "logs/consent-log.csv", "key": _s(row.get("person_id")),
                        "channel": _s(row.get("channel")).lower(), "timestamp": _s(row.get("timestamp"))})
    return out


def _contact_keyed(key: str) -> bool:
    return bool(identity.phone_keys(key) or identity.email_keys(key))


def forget_plan(data_dir, household_dir) -> Dict[str, object]:
    """What "delete everything about this family" removes, and what stays.

    Every line in the logs stays (opt-outs, consent, touches, and the
    compliance log and approvals, which aren't counted per person): they prove
    the agent honored a stop and keep blocking messages if the number comes
    back. A person with any stop, in a log or only in their record (consent
    no or revoked, a Do Not Call value, an opted-out status), keeps a short
    record in the household file: their id, name, every phone and email, and
    their consent and Do Not Call lines. That record is what ties a stop kept
    under one key (their id, one number) to all their others, so a text STOP
    still stops marketing email, and it works the same with deletes switched
    off. Everyone and everything else goes.

    "rekey" lists, for information, stops not kept under every phone and email
    (full timestamps): a later engine tool can write those lines so even the
    short record could go (docs/build/handoffs/client-profiles.md)."""
    root = Path(data_dir)
    folder = Path(household_dir)
    hh = load_household(folder)
    people = []
    seen = set()
    for raw in hh["people"]:
        pid = _s(raw.get("person_id"))
        if not pid or pid in seen:
            continue
        seen.add(pid)
        people.append((raw, identity.resolve(root, person_id=pid)))
    files = sorted(str(p.relative_to(root)).replace("\\", "/") for p in folder.rglob("*") if p.is_file())
    lead_rows, crm_rows = [], []
    for _raw, person in people:
        for r in person.records:
            if r.get("source") == "lead":
                lead_rows.append({"file": r.get("file", ""), "id": r.get("id", ""), "name": r.get("name", "")})
            elif r.get("source") == "crm":
                crm_rows.append({"file": r.get("file", ""), "id": r.get("id", ""), "name": r.get("name", "")})
    kept = {}
    for rel in _LOGS_THAT_STAY:
        n = 0
        for row in records.read_csv(root / rel):
            if any(p.matches_cell(row.get("person_id", "")) for _r, p in people):
                n += 1
        kept[rel] = n
    keep_people, rekey = [], []
    for raw, person in people:
        stops = _stop_lines(root, person)
        file_only = _file_only_stops(person)
        own_file_only = [ch for ch in records.CHANNELS if _s(raw.get("consent_" + ch)).lower() in STOP_VALUES]
        if stops or file_only or own_file_only:
            keep_people.append({"person_id": person.person_id, "name": person.name,
                                "phones": list(person.phones), "emails": list(person.emails),
                                "stops_in_logs": len(stops), "stops_in_records": file_only})
        for s in stops:
            if s["file"] != "logs/opt-outs.csv":
                continue
            ch = s["channel"]
            same = [x for x in stops if x["file"] == "logs/opt-outs.csv" and x["channel"] == ch]
            have = {identity.phone_key(x["key"]) or identity.email_key(x["key"]) for x in same if _contact_keyed(x["key"])}
            want_phones = [k for k in person.phones if ch != "email"]
            want_emails = [k for k in person.emails if ch in ("email", "all")]
            missing_p = [k for k in want_phones if k not in have]
            missing_e = [k for k in want_emails if k not in have]
            item = {"person_id": person.person_id, "name": person.name, "channel": ch, "timestamp": s["timestamp"],
                    "phones": missing_p, "emails": missing_e}
            if (missing_p or missing_e) and item not in rekey:
                rekey.append(item)
    active = [_policy_line(p, {}) for p in hh["policies"]
              if _s(p.get("status")).lower() in COVERED_STATUSES + IN_PROGRESS_STATUSES + CLAIM_STATUSES]
    # Client care's service events (care/service-events.csv): service lines about this family go; money lines
    # stay as the agent's business records without the family's ids or notes (added 2026-11-22, client-care).
    from . import care
    care_rows = care.forget_events(root, _s(hh["household"].get("household_id")),
                                   [p.person_id for _r, p in people], dry_run=True)
    return {
        "household": {"slug": hh["slug"], "name": _s(hh["household"].get("name")) or hh["slug"]},
        "people": [{"person_id": p.person_id, "name": p.name} for _r, p in people],
        "remove_files": files,
        "keep_record_for": keep_people,
        "lead_rows": lead_rows,
        "crm_rows": crm_rows,
        "logs_kept": kept,
        "rekey": rekey,
        "policies_on_record": [{"product": a["product"], "carrier": a["carrier"], "status": a["status_words"]}
                               for a in active],
        "care_events": care_rows,
    }


# The keys a short record keeps for someone with a stop: who they are, every key identity.py
# links them by, and their consent and Do Not Call lines.
_KEEP_KEYS = ("person_id", "household_id", "first_name", "last_name") + PHONE_KEYS + EMAIL_KEYS + (
    "source_lead_id", "lead_id") + identity.CRM_ID_KEYS + ("dnc_status", "state")


def forget(data_dir, household_dir, confirmed: bool = False, today: Optional[date] = None) -> Dict[str, object]:
    """Remove a household's profile after the agent said yes (confirmed=True). Never touches a log.

    People with a stop keep a short record in household.md (forget_plan). Every
    other file in the folder is removed; where the folder doesn't allow
    deletes (Cowork with deletes off), it's emptied instead and listed in
    "left_for_agent" to delete by hand. With nobody to keep, household.md goes
    too (or, when it can't be deleted, is cut to a stub with no people)."""
    from . import paths

    if not confirmed:
        raise ValueError("Removing a profile needs the agent's yes first (--confirmed), after they've seen the plan.")
    today = today or records.agent_today(data_dir)
    root = Path(data_dir)
    folder = Path(household_dir)
    plan = forget_plan(root, folder)
    hh = load_household(folder)
    front = hh["household"]
    keep_ids = [k["person_id"] for k in plan["keep_record_for"]]
    removed, emptied, left = [], [], []
    hh_file = folder / "household.md"
    for f in sorted(p for p in folder.rglob("*") if p.is_file() and p != hh_file):
        rel = str(f.relative_to(root)).replace("\\", "/")
        try:
            f.unlink()
            removed.append(rel)
        except OSError:
            try:
                f.write_text("", encoding="utf-8")
                emptied.append(rel)
                left.append(rel)
            except OSError:
                left.append(rel)
    hid = _s(front.get("household_id"))
    if keep_ids:
        lines = ["---", "household_id: %s" % hid, 'name: "Removed profile (kept so stops keep working)"',
                 "primary_person_id:", "state: %s" % _s(front.get("state")), "preferred_channel:",
                 "members: [%s]" % ", ".join(keep_ids), "next_review:", "tags: [removed-profile]",
                 "removed_on: %s" % today.isoformat(), "---", "", "# Removed profile", "",
                 "The agent asked to remove this family's profile on %s. What's left is only what keeps their "
                 "stops working: who they are, their phone numbers and emails, and their consent and Do Not Call "
                 "lines. Don't add anything here." % today.isoformat(), "", "## People", ""]
        for raw in hh["people"]:
            if _s(raw.get("person_id")) not in keep_ids:
                continue
            lines.append("```person")
            stopped = [ch for ch in records.CHANNELS if _s(raw.get("consent_" + ch)).lower() in STOP_VALUES]
            for k, v in raw.items():
                m = CONSENT_KEY.match(k)
                keep = k in _KEEP_KEYS or (m and m.group(1) in stopped)  # a yes isn't kept, only a no
                if keep and _s(v):
                    lines.append("%s: %s" % (k, _s(v)))
            lines.append("```")
            lines.append("")
        with paths.file_lock(hh_file):
            paths.write_text_safely(hh_file, "\n".join(lines) + "\n")
        kept_record = str(hh_file.relative_to(root)).replace("\\", "/")
    else:
        kept_record = ""
        rel = str(hh_file.relative_to(root)).replace("\\", "/")
        try:
            hh_file.unlink()
            removed.append(rel)
        except OSError:
            stub = ("---\nhousehold_id: %s\nname: \"Removed profile\"\nmembers: []\ntags: [removed-profile]\n"
                    "removed_on: %s\n---\n\nThis family's profile was removed on %s. Delete this folder when you "
                    "can.\n" % (hid, today.isoformat(), today.isoformat()))
            paths.write_text_safely(hh_file, stub)
            emptied.append(rel)
            left.append(rel)
    from . import care
    care_rows = care.forget_events(root, hid, [p["person_id"] for p in plan["people"]])
    if not kept_record and not left:
        for d in sorted((p for p in folder.rglob("*") if p.is_dir()), key=lambda p: -len(p.parts)) + [folder]:
            try:
                d.rmdir()
            except OSError:
                pass
    return {"household": plan["household"], "removed": removed, "emptied": emptied, "left_for_agent": left,
            "kept_record": kept_record, "kept_people": plan["keep_record_for"], "logs_kept": plan["logs_kept"],
            "lead_rows": plan["lead_rows"], "crm_rows": plan["crm_rows"], "care_events": care_rows}


# ---------------------------------------------------------------- writing


def _all_ids(data_dir) -> set:
    ids = set()
    for p in identity.people(data_dir):
        ids.update(p.ids)
    for h in list_households(data_dir):
        ids.add(h["household_id"])
    return ids


def _unique(base: str, taken: set) -> str:
    if base not in taken:
        return base
    n = 2
    while "%s-%d" % (base, n) in taken:
        n += 1
    return "%s-%d" % (base, n)


def _split_name(full: str) -> Tuple[str, str]:
    parts = _s(full).split()
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return " ".join(parts[:-1]), parts[-1]


def _person_block(values: Dict[str, str]) -> List[str]:
    order = ["person_id", "household_id", "first_name", "last_name", "relationship", "role", "birthday", "phone",
             "email", "consent_sms", "consent_sms_date", "consent_sms_source", "consent_sms_wording_ref",
             "consent_call", "consent_call_date", "consent_call_source", "consent_call_wording_ref",
             "consent_email", "consent_email_date", "consent_email_source", "consent_whatsapp",
             "consent_whatsapp_date", "consent_whatsapp_source", "dnc_status", "health_notes"]
    lines = ["```person"]
    for k in order:
        if k == "relationship" and not values.get(k):
            continue
        lines.append(("%s: %s" % (k, values.get(k, ""))).rstrip())
    for k, v in values.items():
        if k not in order and _s(v):
            lines.append(("%s: %s" % (k, v)).rstrip())
    lines.append("```")
    return lines


def _check_value(key: str, value: str) -> None:
    """One line, a real ISO date for a date, one phone number or one email per field."""
    if "\n" in value or "\r" in value or "```" in value:
        raise ValueError("%s has to fit on one line, with no ``` in it." % key)
    if not value:
        return
    if key == "birthday" or key.endswith("_date") or key == "next_review":
        if parse_day(value) is None or len(value) != 10:
            raise ValueError("%s is a date written YYYY-MM-DD (for 3/2/1986, 1986-03-02). Leave it blank when "
                             "you don't know it; never work one out from an age." % key)
    if key in PHONE_KEYS and len(identity.phone_keys(value)) != 1:
        raise ValueError("%s holds one phone number. Put a second number in its own field (phone_2)." % key)
    if key in EMAIL_KEYS and len(identity.email_keys(value)) != 1:
        raise ValueError("%s holds one email address." % key)


def _duplicate_check(data_dir, name: str, phone: str, email: str) -> None:
    found = find_people(data_dir, name=name, phone=phone, email=email)
    if found["matches"]:
        raise NeedsQuestion("%s may already be on file. Ask the agent whether it's the same person before adding "
                            "anyone." % (name or phone or email), found["matches"])


def new_household(data_dir, last_name: str, state: str = "", people: Optional[List[Dict[str, str]]] = None,
                  preferred_channel: str = "", confirmed_new: bool = False, dry_run: bool = False,
                  source_lead_id: str = "", first_person_extra: Optional[Dict[str, str]] = None) -> Dict[str, object]:
    """Make clients/<slug>/household.md in the template's shape.

    people: [{"name", "relationship", "role", "birthday", "phone", "email"}].
    Consent stays blank (unknown, never yes): consent is recorded through
    ios_consent.py with its date, source and wording. Refuses (NeedsQuestion)
    when someone with the same name, phone or email is already on file,
    unless confirmed_new."""
    from . import paths

    root = Path(data_dir)
    people = people or []
    if not _s(last_name):
        raise ValueError("Give the family's last name.")
    for p in people:
        for k, v in p.items():
            _check_value(k, _s(v))
        if _s(p.get("relationship")) and not re.match(r"^[A-Za-z ]+$", _s(p.get("relationship"))):
            raise ValueError("relationship is a plain word, like spouse, daughter or parent.")
    if preferred_channel and preferred_channel not in ("sms", "email", "whatsapp", "phone"):
        raise ValueError("preferred channel is sms, email, whatsapp or phone.")
    if not confirmed_new:
        for p in people:
            _duplicate_check(root, _s(p.get("name")), _s(p.get("phone")), _s(p.get("email")))
    slug_base = slugify(last_name)
    taken_slugs = {h["slug"] for h in list_households(root)}
    slug = _unique(slug_base, taken_slugs)
    taken = _all_ids(root)
    hid = _unique("h-" + slug, taken)
    taken.add(hid)
    blocks, ids = [], []
    for n, p in enumerate(people):
        first, last = _split_name(_s(p.get("name")))
        if not last:
            last = _s(last_name)
        pid = _unique("p-" + slugify(first + " " + last), taken)
        taken.add(pid)
        ids.append(pid)
        rel = RELATIONSHIP_WORDS.get(_s(p.get("relationship")).lower(), _s(p.get("relationship")).lower())
        values = {"person_id": pid, "household_id": hid, "first_name": first, "last_name": last,
                  "relationship": rel if rel != "primary" else "", "role": _s(p.get("role")),
                  "birthday": _s(p.get("birthday")), "phone": _s(p.get("phone")), "email": _s(p.get("email"))}
        if n == 0 and first_person_extra:
            values.update({k: _s(v) for k, v in first_person_extra.items() if _s(v)})
        blocks.append(_person_block(values))
    name = "%s household" % _s(last_name)
    front = ["---",
             "household_id: %s" % hid,
             'name: "%s"' % name.replace('"', "'"),
             "primary_person_id: %s" % (ids[0] if ids else ""),
             "state: %s" % _s(state).upper(),
             "preferred_channel: %s" % _s(preferred_channel),
             "members: [%s]" % ", ".join(ids),
             "next_review:",
             ("source_lead_id: %s" % _s(source_lead_id)).rstrip(),
             "tags: []",
             "kit_status: not_started",
             "---", "", "# Household notes", "", "## People", ""]
    body = []
    for b in blocks:
        body.extend(b)
        body.append("")
    tail = ["## Policies", "", "## Next conversations", ""]
    text = "\n".join([l.rstrip() for l in front + body + tail]) + "\n"
    target = root / "clients" / slug / "household.md"
    if not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
        with paths.file_lock(target):
            if target.exists():
                raise HouseholdError("clients/%s/household.md is already there. Nothing was changed." % slug)
            paths.write_text_safely(target, text)
    return {"slug": slug, "household_id": hid, "file": "clients/%s/household.md" % slug, "person_ids": ids,
            "written": not dry_run}


# Lead statuses a new client can move on from, in pipeline order (docs/06). A lead that's further on, or that
# opted out, said no or has a bad number, keeps its status: the household never undoes a stop.
LEAD_PIPELINE = ("new", "contacted", "appointment_set", "no_show", "presented", "app_submitted", "issued")
LEAD_CLIENT_STATUSES = ("presented", "app_submitted", "issued")


def new_household_from_lead(data_dir, lead_id: str, last_name: str = "", state: str = "",
                            people: Optional[List[Dict[str, str]]] = None, preferred_channel: str = "",
                            lead_status: str = "app_submitted", relationship: str = "", role: str = "insured",
                            confirmed_new: bool = False, dry_run: bool = False) -> Dict[str, object]:
    """A lead becomes a client: make their household from the lead row.

    The lead is the first person (name, phone, email, state from the row). Their block and the household
    carry source_lead_id, so their log lines (stops, and the yes they gave) count for the client. The
    duplicate question is skipped for this one lead only; anyone else who matches is still a question.

    Consent: nothing is copied into the block. A yes the lead gave stays in the consent log under the lead
    id, tied to the number on the lead row and to the wording they saw, so an automated text to a new number
    still needs a new written yes (wave 1 review findings 1 and 9). Stops come along: the lead's dnc_status
    and any revoked consent are written to the block, and every stop kept about the lead is written again
    under the new block's phone and email.

    lead_status: the lead row's status afterwards (presented, app_submitted or issued). It only ever moves
    forward, and never off opted_out, not_interested or bad_number.

    Returns new_household()'s result plus {"lead_id", "lead_file", "lead_status_before",
    "lead_status_after", "lead_status_changed", "stops_carried", "consent_note"}."""
    root = Path(data_dir)
    lid = _s(lead_id)
    if lead_status not in LEAD_CLIENT_STATUSES:
        raise ValueError("The lead's new status is presented, app_submitted or issued.")
    lead = records._lead_row(root, lid)  # noqa: SLF001 - the shared lead reader
    if lead is None:
        raise ValueError("There's no lead %s in your lead lists. Check the lead id (ios_leads.py list)." % lid)
    for hh in list_households(root):
        try:
            front = load_household(household_file(root / "clients" / hh["slug"]))
        except (HouseholdError, records.UnreadableFileError):
            continue
        linked = [_s(front["household"].get("source_lead_id"))] + [
            _s(p.get("source_lead_id")) or _s(p.get("lead_id")) for p in front["people"]]
        if lid in linked:
            raise HouseholdError("Lead %s is already a client in clients/%s/household.md. Nothing was changed."
                                 % (lid, hh["slug"]))
    first, last = _s(lead.get("first_name")), _s(lead.get("last_name"))
    if not (first or last):
        raise ValueError("Lead %s has no name on its row. Add it there first." % lid)
    last_name = _s(last_name) or last
    if not last_name:
        raise ValueError("Give the family's last name (--last-name): lead %s has none." % lid)
    st = _s(state) or _s(lead.get("state"))
    phone, email = _s(lead.get("phone")), _s(lead.get("email"))
    if len(identity.phone_keys(phone)) > 1:
        raise ValueError("Lead %s has more than one number in its phone cell. Fix the row first, one number "
                         "per field." % lid)
    # Anyone else on file with this name, phone or email is still a question for the agent.
    if not confirmed_new:
        found = find_people(root, name=("%s %s" % (first, last)).strip(), phone=phone, email=email)
        others = [m for m in found["matches"] if lid not in [r.get("id") for r in m.get("records", [])]]
        placed = [m for m in found["matches"] if m not in others and m.get("households")]
        if placed:
            raise NeedsQuestion("Lead %s already matches someone in clients/%s. Ask the agent whether that's the "
                                "same person; if so, link them there (set --field source_lead_id %s) instead of "
                                "making a new household." % (lid, ", clients/".join(placed[0]["households"]), lid),
                                placed)
        if others:
            raise NeedsQuestion("%s matches someone else on file too, not only lead %s. Ask the agent whether "
                                "it's the same person before adding anyone." % (("%s %s" % (first, last)).strip(),
                                                                                 lid), others)
    lead_person = {"name": ("%s %s" % (first, last)).strip(), "relationship": relationship, "role": role,
                   "phone": phone, "email": email}
    made = new_household(root, last_name, state=st, people=[lead_person] + list(people or []),
                         preferred_channel=preferred_channel, confirmed_new=True, dry_run=True)
    # Duplicate check for the other people, unless the agent already said they're new.
    if not confirmed_new:
        for p in people or []:
            _duplicate_check(root, _s(p.get("name")), _s(p.get("phone")), _s(p.get("email")))
    carried: Dict[str, str] = {}
    dnc = _s(lead.get("dnc_status")).lower()
    if dnc:
        carried["dnc_status"] = dnc
    for ch in ("sms", "call"):
        if records.normalize_consent_status(lead.get("consent_" + ch)) == "revoked":
            carried["consent_" + ch] = "revoked"
    before = _s(lead.get("status")).lower()
    after = before
    if (before in LEAD_PIPELINE or not before) and (
            not before or LEAD_PIPELINE.index(lead_status) > LEAD_PIPELINE.index(before)):
        after = lead_status
    lead_file = records.lead_file_of(root, lid)
    result = dict(made)
    result.update({"lead_id": lid, "lead_file": lead_file, "lead_status_before": before,
                   "lead_status_after": after, "lead_status_changed": after != before, "stops_carried": [],
                   "carried": carried,
                   "consent_note": "Consent wasn't copied into the household. A yes the lead gave stays in the "
                                   "consent log and counts for the client, for the number it was given for "
                                   "(%s) and with the wording they saw." % (phone or "none on the lead row")})
    if dry_run:
        return result
    # The lead person's block carries the link (and any stop) from the first write.
    made = new_household(root, last_name, state=st, people=[lead_person] + list(people or []),
                         preferred_channel=preferred_channel, confirmed_new=True, dry_run=False,
                         source_lead_id=lid, first_person_extra=dict(carried, source_lead_id=lid))
    pid = made["person_ids"][0]
    if after != before:
        def move(row):
            if _s(row.get("lead_id")) != lid or _s(row.get("status")).lower() == after:
                return False
            row["status"] = after
            return True

        records._rewrite_csv(root / lead_file, move)  # noqa: SLF001 - the shared CSV writer
    try:
        rk = records.rekey_stops(root, person_id=pid)
        result["stops_carried"] = rk.get("rows") or []
    except (ValueError, records.UnreadableFileError, OSError):
        result["stops_carried"] = []
    result.update({"slug": made["slug"], "household_id": made["household_id"], "file": made["file"],
                   "person_ids": made["person_ids"], "written": True})
    return result


def add_person(data_dir, household_dir, name: str, relationship: str = "", role: str = "", birthday: str = "",
               phone: str = "", email: str = "", confirmed_new: bool = False, dry_run: bool = False) -> Dict[str, object]:
    """Add one ```person block to a household and its id to members. Consent stays blank."""
    from . import paths

    root = Path(data_dir)
    hh_file = household_file(household_dir)
    for k, v in (("name", name), ("relationship", relationship), ("role", role), ("birthday", birthday),
                 ("phone", phone), ("email", email)):
        _check_value(k, _s(v))
    if not _s(name):
        raise ValueError("Give the person's name.")
    if not confirmed_new:
        _duplicate_check(root, name, phone, email)
    hh = load_household(hh_file)
    hid = _s(hh["household"].get("household_id"))
    first, last = _split_name(name)
    if not last:
        others = [_s(p.get("last_name")) for p in hh["people"] if _s(p.get("last_name"))]
        last = others[0] if others else ""
    pid = _unique("p-" + slugify(first + " " + last), _all_ids(root))
    rel = RELATIONSHIP_WORDS.get(_s(relationship).lower(), _s(relationship).lower())
    block = _person_block({"person_id": pid, "household_id": hid, "first_name": first, "last_name": last,
                           "relationship": rel if rel != "primary" else "", "role": _s(role),
                           "birthday": _s(birthday), "phone": _s(phone), "email": _s(email)})
    if dry_run:
        return {"person_id": pid, "file": "clients/%s/household.md" % hh["slug"], "written": False}
    with paths.file_lock(hh_file):
        text = records.read_text(hh_file)
        nl = "\r\n" if "\r\n" in text else "\n"
        lines = text.splitlines()
        # After the last ```person block; else before "## Policies"; else at the end.
        insert_at, inside, kind = None, False, ""
        for i, line in enumerate(lines):
            m = re.match(r"^\s*```+\s*([A-Za-z_-]+)\s*$", line)
            if not inside and m:
                inside, kind = True, m.group(1).lower()
            elif inside and re.match(r"^\s*```+\s*$", line):
                inside = False
                if kind == "person":
                    insert_at = i + 1
        if insert_at is None:
            for i, line in enumerate(lines):
                if re.match(r"^#{1,6}\s*policies\b", line, re.I):
                    insert_at = i
                    break
        if insert_at is None:
            insert_at = len(lines)
        new = [""] + block + ([""] if insert_at < len(lines) and lines[insert_at].strip() else [])
        lines[insert_at:insert_at] = new
        # members: [..] in the frontmatter.
        for i, line in enumerate(lines[:60]):
            m = re.match(r"^(members:\s*)\[(.*)\](.*)$", line)
            if m:
                items = [x.strip() for x in m.group(2).split(",") if x.strip()]
                if pid not in items:
                    items.append(pid)
                lines[i] = "%s[%s]%s" % (m.group(1), ", ".join(items), m.group(3))
                break
        paths.write_text_safely(hh_file, nl.join(lines) + nl)
    return {"person_id": pid, "file": "clients/%s/household.md" % hh["slug"], "written": True}


def _log_lines_for_value(data_dir: Path, family: str, value: str) -> Dict[str, int]:
    """How many log lines are kept under this one phone or email: stops (opt-out lines and
    "revoked" consent lines) and "granted" consent lines."""
    keys = set(identity.phone_keys(value) if family == "phone" else identity.email_keys(value))
    out = {"stops": 0, "grants": 0}
    if not keys:
        return out

    def under(cell):
        cell_keys = identity.phone_keys(cell) if family == "phone" else identity.email_keys(cell)
        return bool(keys & set(cell_keys))

    for row in records.read_csv(Path(data_dir) / "logs/opt-outs.csv"):
        if under(row.get("person_id")):
            out["stops"] += 1
    for row in records.read_csv(Path(data_dir) / "logs/consent-log.csv"):
        if under(row.get("person_id")):
            out["stops" if _s(row.get("action")).lower() == "revoked" else "grants"] += 1
    return out


def new_number_warning(data_dir, person_id: str, name: str, new_value: str) -> str:
    """Plain words when a person with a written yes for texts, calls or WhatsApp gets a new number:
    that yes was for the number they gave when they agreed."""
    if not data_dir or not new_value:
        return ""
    try:
        summary = consent_summary(data_dir, person_id=person_id)
    except (HouseholdError, NeedsQuestion, records.UnreadableFileError):
        return ""
    chans = [ch for ch in ("sms", "call", "whatsapp")
             if summary["consent"][ch]["status"] == "yes" and summary["consent"][ch]["wording_ref"]]
    if not chans:
        return ""
    words = {"sms": "texts", "call": "calls", "whatsapp": "WhatsApp"}
    first = (name or "They").split(" ")[0]
    return ("%s's written yes for %s was for the number %s gave when agreeing. Automated or marketing %s to %s "
            "wait for a new written yes with your consent wording. If %s gave you this number, you can still reply "
            "or text back by hand." % (first, " and ".join(words[c] for c in chans), first,
                                       " and ".join(words[c] for c in chans), new_value, first))


def set_person_field(data_dir, household_dir, person_id: str, key: str, value: str, source: str = "",
                     drop: str = "", today: Optional[date] = None, dry_run: bool = False) -> Dict[str, object]:
    """Change one field on one person block.

    Refused: consent keys and dnc_status (they go through ios_consent.py and
    ios_optout.py, so the logs stay right), person_id and household_id.
    Contact keys (every key identity.py reads a phone or email from) never lose
    a value: the old one moves to a free spare (phone_2, alt_phone; email_2,
    alt_email). With no spare free, dropping it needs drop=<that value>, and a
    value with a stop kept under it is never dropped. The business-relationship
    dates, state and time zone need a source (saved beside them as
    <key>_source with today's date), and a date can't be in the future.
    A new number for someone with a written yes for texts or calls comes back
    with "consent_warning"."""
    today = today or records.agent_today(data_dir)
    key = _s(key)
    value = _s(value)
    if not re.match(r"^[a-z][a-z0-9_]*$", key):
        raise ValueError("Field names are lowercase with underscores, like phone or birthday.")
    if CONSENT_KEY.match(key):
        raise ValueError("Consent is recorded with ios_consent.py (a yes, with its date, source and wording) or "
                         "ios_optout.py (a stop), never by editing the field, so the logs the check reads stay right.")
    if key in PROTECTED_KEYS:
        raise ValueError("%s isn't changed here. Do Not Call goes through ios_consent.py --dnc or ios_optout.py."
                         % key if key == "dnc_status" else "%s can't be changed: other records point to it." % key)
    if key.endswith("_source") and key[: -len("_source")] in GATED_KEYS:
        raise ValueError("%s is written with its field (--source), not on its own." % key)
    _check_value(key, value)
    if key in GATED_KEYS:
        if not _s(source):
            raise ValueError("%s needs --source: where it comes from (%s)." % (key, GATED_WORDS[key]))
        if key.endswith("_date") and value and parse_day(value) > today:
            raise ValueError("%s can't be in the future." % key)
        if key == "state" and value and not re.match(r"^[A-Za-z]{2}$", value):
            raise ValueError("state is a two-letter code, like PA.")
        if key == "time_zone" and value and records._zone(value) is None:
            raise ValueError("time_zone is a name like America/New_York.")
        if key == "state":
            value = value.upper()
    hh_file = household_file(household_dir)
    hh = load_household(hh_file)
    block = next((p for p in hh["people"] if _s(p.get("person_id")) == person_id), None)
    if block is None:
        raise HouseholdError("There's no person %s in %s." % (person_id, "clients/%s/household.md" % hh["slug"]))
    values = {key: value}
    kept_old, dropped = "", ""
    old = _s(block.get(key))
    family = "phone" if key in PHONE_KEYS else ("email" if key in EMAIL_KEYS else "")
    if family and old:
        same = (identity.phone_keys(old) == identity.phone_keys(value)) if family == "phone" else (
            identity.email_keys(old) == identity.email_keys(value))
        if not same:
            keyfn = identity.phone_keys if family == "phone" else identity.email_keys
            family_keys = PHONE_KEYS if family == "phone" else EMAIL_KEYS
            held = any(keyfn(block.get(k)) == keyfn(old) for k in family_keys if k != key and _s(block.get(k)))
            if not held:
                spares = EXTRA_PHONE_KEYS if family == "phone" else EXTRA_EMAIL_KEYS
                free = [k for k in spares if k != key and not _s(block.get(k))]
                if free:
                    values[free[0]] = old
                    kept_old = free[0]
                else:
                    lines = _log_lines_for_value(Path(data_dir), family, old) if data_dir else {"stops": 0, "grants": 0}
                    if lines["stops"]:
                        raise NeedsQuestion(
                            "A stop is kept under %s, so it stays on %s's record. Both spare %s fields are full: "
                            "ask the agent which other old %s can go (one with no stop under it), then try again."
                            % (old, _full_name(block) or person_id, family, family))
                    if _s(drop) and keyfn(drop) == keyfn(old):
                        dropped = old
                    else:
                        raise NeedsQuestion(
                            "Both spare %s fields are full, so %s would be dropped. Ask the agent first; to drop it, "
                            "run again with --drop \"%s\"." % (family, old, old))
    if key in GATED_KEYS:
        values[key + "_source"] = "%s (set %s)" % (" ".join(_s(source).split()), today.isoformat())
    if key == "phone" and old and value != old:
        # Pin an older yes (typed in before pins existed) to the number it was given for, so the check
        # doesn't read it as covering the new one.
        for ch in ("sms", "call", "whatsapp"):
            if _s(block.get("consent_" + ch)).lower() == "yes" and not _s(block.get("consent_%s_phone" % ch)):
                values["consent_%s_phone" % ch] = identity.phone_key(old)
            elif not _s(block.get("consent_%s_phone" % ch)) and data_dir:
                # A yes kept only in the consent log (or on a linked record) with no number tied to it yet:
                # tie it to the old number too (wave 1 review finding 1).
                try:
                    c = records.consent_for(data_dir, person_id, ch)
                except (records.UnreadableFileError, OSError, ValueError):
                    c = {}
                if c.get("status") == "yes" and not identity.phone_key(c.get("phone")):
                    values["consent_%s_phone" % ch] = identity.phone_key(old)
    warning = ""
    if family == "phone" and value and old != value:
        warning = new_number_warning(data_dir, person_id, _full_name(block), value)
    note = GATED_WORDS.get(key, "")
    if dry_run:
        return {"person_id": person_id, "changed": sorted(values), "kept_old_in": kept_old, "dropped": dropped,
                "consent_warning": warning, "opens": note, "written": False}
    changed = records._set_household_fields(Path(data_dir), hh["slug"], person_id, values) if data_dir else []
    return {"person_id": person_id, "changed": changed, "kept_old_in": kept_old, "dropped": dropped,
            "consent_warning": warning, "opens": note, "written": bool(changed)}


def _edit_front(hh_file: Path, key: str, value: str) -> bool:
    """Set one frontmatter key: value line (added before the closing --- when it isn't there)."""
    from . import paths

    with paths.file_lock(hh_file):
        text = records.read_text(hh_file)
        nl = "\r\n" if "\r\n" in text else "\n"
        lines = text.splitlines()
        if not lines or lines[0].strip() != "---":
            raise HouseholdError("%s has no frontmatter to change." % hh_file.name)
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
        if end is None:
            raise HouseholdError("%s's frontmatter isn't closed with ---." % hh_file.name)
        new_line = ('%s: "%s"' % (key, value.replace('"', "'")) if key == "name" else "%s: %s" % (key, value)).rstrip()
        for i in range(1, end):
            m = re.match(r"^%s\s*:(.*)$" % re.escape(key), lines[i])
            if m:
                if lines[i].split("#")[0].rstrip() == new_line or _s(records.parse_scalar(m.group(1))) == value:
                    return False
                lines[i] = new_line
                break
        else:
            lines[end:end] = [new_line]
        paths.write_text_safely(hh_file, nl.join(lines) + nl)
    return True


def set_household_field(data_dir, household_dir, key: str, value: str, source: str = "",
                        today: Optional[date] = None, dry_run: bool = False) -> Dict[str, object]:
    """Change one household (frontmatter) field: preferred_channel, next_review, name, primary_person_id,
    or state (with a source). Members, ids, kit_status and tags are left to the tools that own them."""
    today = today or records.agent_today(data_dir)
    key, value = _s(key), _s(value)
    if key not in HOUSEHOLD_FIELDS:
        raise ValueError("Household fields that can change here: %s." % ", ".join(HOUSEHOLD_FIELDS))
    _check_value(key, value)
    hh_file = household_file(household_dir)
    hh = load_household(hh_file)
    if key == "preferred_channel" and value not in ("", "sms", "email", "whatsapp", "phone"):
        raise ValueError("preferred_channel is sms, email, whatsapp or phone (or blank).")
    if key == "primary_person_id" and value not in [_s(p.get("person_id")) for p in hh["people"]]:
        raise ValueError("primary_person_id has to be someone in this household.")
    if key == "state":
        if not _s(source):
            raise ValueError("state needs --source: %s." % GATED_WORDS["state"])
        if not re.match(r"^[A-Za-z]{2}$", value):
            raise ValueError("state is a two-letter code, like PA.")
        value = value.upper()
    if dry_run:
        return {"field": key, "value": value, "written": False}
    changed = _edit_front(hh_file, key, value)
    if changed and key == "state":
        _edit_front(hh_file, "state_source", "%s (set %s)" % (" ".join(_s(source).split()), today.isoformat()))
    return {"field": key, "value": value, "written": changed}


def _clean_note(text: str) -> str:
    text = " ".join(_s(text).split())
    if not text:
        raise ValueError("Say what the note says.")
    if "```" in text or text.startswith("#") or text.startswith("---"):
        raise ValueError("A note is one plain line of words.")
    if _private_in(text):
        raise ValueError("That note has a private detail (a number or a health detail). Health details go in the "
                         "person's health_notes (set --field health_notes); numbers stay out of notes.")
    return text


def _note_spans(lines: List[str]) -> Tuple[int, List[int]]:
    """(index of the line after the frontmatter, indexes of the free-text note lines outside every block)."""
    start = 0
    if lines and lines[0].strip() == "---":
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
        if end is None:
            raise HouseholdError("The household file's frontmatter isn't closed with ---.")
        start = end + 1
    out, inside = [], False
    for i in range(start, len(lines)):
        line = lines[i]
        if re.match(r"^\s*```+\s*[A-Za-z_-]+\s*$", line) and not inside:
            inside = True
            continue
        if inside:
            if re.match(r"^\s*```+\s*$", line):
                inside = False
            continue
        t = line.strip()
        if t and not t.startswith("#") and not t.startswith("<!--") and not t.startswith("-->"):
            out.append(i)
    return start, out


def add_note(data_dir, household_dir, text: str, today: Optional[date] = None,
             dry_run: bool = False) -> Dict[str, object]:
    """Add one dated line under "# Household notes" ("2026-11-17: Robert and Linda okayed sharing their
    coverage with Mark."). A note with a number or a health detail is refused: those have their own fields."""
    from . import paths

    today = today or records.agent_today(data_dir)
    line = "- %s: %s" % (today.isoformat(), _clean_note(text))
    hh_file = household_file(household_dir)
    load_household(hh_file)
    if dry_run:
        return {"note": line[2:], "written": False}
    with paths.file_lock(hh_file):
        raw = records.read_text(hh_file)
        nl = "\r\n" if "\r\n" in raw else "\n"
        lines = raw.splitlines()
        start, _spans = _note_spans(lines)
        head = next((i for i in range(start, len(lines)) if re.match(r"^#\s+Household notes\s*$", lines[i].strip())),
                    None)
        if head is None:
            lines[start:start] = ["", "# Household notes", "", line]
        else:
            nxt = next((i for i in range(head + 1, len(lines)) if lines[i].lstrip().startswith("#")
                        or lines[i].lstrip().startswith("```")), len(lines))
            last = max([i for i in range(head + 1, nxt) if lines[i].strip()] or [head])
            insert = [line] if last > head else ["", line]
            if last + 1 < len(lines) and lines[last + 1].strip():
                insert.append("")
            lines[last + 1:last + 1] = insert
        paths.write_text_safely(hh_file, nl.join(lines) + nl)
    return {"note": line[2:], "written": True}


def replace_note(data_dir, household_dir, old: str, new: str, today: Optional[date] = None,
                 dry_run: bool = False) -> Dict[str, object]:
    """Bring one out-of-date note up to date: the text `old` (a sentence the agent saw in show) is replaced by
    `new`, dated, in the one note line that holds it. Two lines holding it, or none, is a question first."""
    from . import paths

    today = today or records.agent_today(data_dir)
    old = " ".join(_s(old).split())
    if not old:
        raise ValueError("Say which note to change (--old, its words as show printed them).")
    new_text = "%s (updated %s)." % (_clean_note(new).rstrip(" ."), today.isoformat())
    hh_file = household_file(household_dir)
    load_household(hh_file)
    with paths.file_lock(hh_file):
        raw = records.read_text(hh_file)
        nl = "\r\n" if "\r\n" in raw else "\n"
        lines = raw.splitlines()
        _start, spans = _note_spans(lines)
        hits = [i for i in spans if old in " ".join(lines[i].split())]
        if not hits:
            raise HouseholdError("No note says \"%s\", so nothing changed. Check the words with show." % old)
        if len(hits) > 1:
            raise NeedsQuestion("Two notes say \"%s\". Ask the agent which one, and use more of its words." % old)
        i = hits[0]
        lead = re.match(r"^(\s*(?:[-*+]\s+)?)", lines[i]).group(1)
        body = " ".join(lines[i][len(lead):].split())
        changed = body.replace(old, new_text, 1)
        if dry_run:
            return {"old": old, "new": new_text, "written": False}
        lines[i] = lead + changed
        paths.write_text_safely(hh_file, nl.join(lines) + nl)
    # Only the two sentences are handed back: the rest of that note line can hold anything.
    return {"old": old, "new": new_text, "written": True}


def _parse_beneficiaries(value: str, ids: List[str]) -> List[Tuple[str, int, str]]:
    out = []
    for part in [x.strip() for x in value.split(",") if x.strip()]:
        bits = [b.strip() for b in part.split(":")]
        if len(bits) != 3 or not bits[0]:
            raise ValueError("Each beneficiary is person_id:share:type, like p-dana-garcia:100:primary.")
        pid, share, kind = bits
        if pid not in ids:
            raise ValueError("%s isn't in this household. Add them first (add-person), then name them here." % pid)
        if not share.isdigit() or not 1 <= int(share) <= 100:
            raise ValueError("A share is a whole percent from 1 to 100.")
        if kind not in ("primary", "contingent"):
            raise ValueError("The type is primary or contingent.")
        out.append((pid, int(share), kind))
    for kind in ("primary", "contingent"):
        total = sum(s for _p, s, k in out if k == kind)
        if total and total != 100:
            raise ValueError("The %s shares add up to %d%%; they need to add up to 100%%." % (kind, total))
    return out


def set_policy_field(data_dir, household_dir, policy_id: str, key: str, value: str,
                     dry_run: bool = False) -> Dict[str, object]:
    """Change a policy's beneficiaries (person_id:share:type, comma separated) in household.md or
    policies.md. Only beneficiaries: everything else on a policy belongs to case-tracker and the
    carrier. Nothing private is returned. The carrier's change form, signed by the owner, is what makes
    a beneficiary change real; this only keeps the agent's file in step."""
    from . import paths

    key, value = _s(key), _s(value)
    if key != "beneficiaries":
        raise ValueError("Only beneficiaries change here. Policy status and amounts come from the carrier "
                         "(case-tracker), and policy numbers and commission are never edited by Claude.")
    _check_value(key, value)
    hh = load_household(household_dir)
    ids = [_s(p.get("person_id")) for p in hh["people"]]
    names = {_s(p.get("person_id")): _full_name(p) for p in hh["people"]}
    parsed = _parse_beneficiaries(value, ids)
    folder = household_file(household_dir).parent
    target = None
    for f in (folder / "household.md", folder / "policies.md"):
        if f.is_file() and any(_s(b.get("policy_id")) == policy_id
                               for b in records.parse_blocks(records.read_text(f), "policy")):
            target = f
            break
    if target is None:
        raise HouseholdError("There's no policy %s in this household." % policy_id)
    shown = [{"person": names.get(pid, pid), "share": "%d%%" % s, "type": k} for pid, s, k in parsed]
    if dry_run:
        return {"policy_id": policy_id, "beneficiaries": shown, "written": False}
    changed = False
    with paths.file_lock(target):
        text = records.read_text(target)
        nl = "\r\n" if "\r\n" in text else "\n"
        lines = text.splitlines()
        i, start, inside = 0, -1, None
        while i < len(lines):
            m = re.match(r"^\s*```+\s*([A-Za-z_-]+)\s*$", lines[i])
            if inside is None and m:
                inside, start = m.group(1).lower(), i
            elif inside is not None and re.match(r"^\s*```+\s*$", lines[i]):
                if inside == "policy" and _s(records.parse_key_values(lines[start + 1:i]).get("policy_id")) == policy_id:
                    for j in range(start + 1, i):
                        if re.match(r"^beneficiaries\s*:", lines[j]):
                            lines[j] = "beneficiaries: %s" % value
                            changed = True
                            break
                    else:
                        lines[i:i] = ["beneficiaries: %s" % value]
                        changed = True
                    break
                inside = None
            i += 1
        if changed:
            paths.write_text_safely(target, nl.join(lines) + nl)
    return {"policy_id": policy_id, "beneficiaries": shown, "written": changed}




# ---------------------------------------------------------------- the meeting prep sheet (meetings skill)


def _prep_touches(dd: Path, pids: List[str], limit: int = 3) -> List[Dict[str, str]]:
    """The last few logged touches with anyone in the household, newest first (when, channel, direction)."""
    out = []
    zone = records._zone(records.agent_zone_name(dd))
    for pid in pids:
        try:
            found = records.touches_for(dd, person=pid, direction=None)
        except records.UnreadableFileError:
            return [{"when": "", "words": "the touch log can't be read right now"}]
        for ts, row in found:
            local = ts.astimezone(zone) if zone is not None else ts
            out.append({"sort": ts.isoformat(), "when": "%s %d/%d" % (local.strftime("%a"), local.month, local.day),
                        "person_id": pid, "channel": _s(row.get("channel")),
                        "direction": (_s(row.get("direction")) or "out").lower()})
    out.sort(key=lambda r: r["sort"], reverse=True)
    for r in out:
        r.pop("sort", None)
    return out[:limit]


def _prep_tasks(dd: Path, pids: List[str]) -> List[Dict[str, str]]:
    """Open next steps for the household from tasks.csv (plain task text only; private details never go there)."""
    from . import followups

    try:
        rows = followups.current_tasks(dd)
    except records.UnreadableFileError:
        return []
    out = []
    for r in rows.values():
        if _s(r.get("person_id")) in pids and _s(r.get("status")) in followups.LIVE:
            d = followups._day(r.get("due_at"))
            out.append({"text": _s(r.get("text")), "status": _s(r.get("status")),
                        "due_words": followups.weekday_words(d) if d else "no date yet"})
    return out


_CASE_STATUS_WORDS = {"submitted": "submitted, waiting on the carrier", "underwriting": "still in underwriting",
                      "approved": "approved, waiting to be issued", "issued": "issued", "delivered": "delivered",
                      "declined": "closed by the carrier", "withdrawn": "withdrawn", "pending": "pending"}


def case_status_lines(data_dir, household_id: str) -> List[str]:
    """One plain status line per open case for a household, safe to show the agent anywhere.

    Built only from the case file's frontmatter (product, status, dates). Never from the requirements table or
    the Updates section, which can carry a private or medical fact ("carrier received the doctor's records"),
    and never a policy number."""
    out: List[str] = []
    if not data_dir or not household_id:
        return out
    folder = Path(data_dir) / "cases"
    if not folder.is_dir():
        return out
    for f in sorted(folder.glob("*.md")):
        try:
            fm = records.read_frontmatter(f)
        except (records.UnreadableFileError, OSError, ValueError):
            continue
        if _s(fm.get("household_id")) != household_id:
            continue
        status = _s(fm.get("status")).lower()
        product = PRODUCT_WORDS.get(_s(fm.get("product_type")).lower(), _s(fm.get("product_type")).replace("_", " "))
        words = _CASE_STATUS_WORDS.get(status, "status not set")  # a hand-typed status can hold anything

        def day(key):
            d = parse_day(fm.get(key))
            return "%s %d/%d" % (d.strftime("%a"), d.month, d.day) if d else ""
        bits = []
        if day("submitted"):
            bits.append("submitted %s" % day("submitted"))
        if day("last_client_update"):
            bits.append("last update to the client %s" % day("last_client_update"))
        out.append("Their %s case is %s%s." % (product or "", words, (" (%s)" % ", ".join(bits)) if bits else ""))
    return out


def prep_sheet(path, today: Optional[date] = None, data_dir=None) -> Dict[str, object]:
    """A one-page prep sheet for a meeting with a household, for the agent's eyes.

    Sections: Who (the main person and how to reach them), Household (everyone, how they fit and their
    coverage), What we know (policies, beneficiaries, recent touches and open next steps), Goals (only what's
    on file) and Open questions (who isn't covered yet, missing facts, dates coming up). Built on
    household_map, so it uses the same private-key sets as show: no free-text notes, health notes, policy
    numbers or commission, ever."""
    m = household_map(path, today=today, data_dir=data_dir)
    hh = load_household(path)
    front = hh["household"]
    dd = Path(data_dir) if data_dir else data_folder_of(hh["file"])
    today_d = date.fromisoformat(m["today"])
    primary = _s(front.get("primary_person_id"))
    by_id = {e["person_id"]: e for e in m["members"]}
    raw_by_id = {_s(p.get("person_id")): p for p in hh["people"]}
    main = by_id.get(primary) or (m["members"][0] if m["members"] else None)

    who = {}
    if main is not None:
        consent = {}
        if dd is not None and main["person_id"]:
            try:
                c = consent_summary(dd, person_id=main["person_id"])["consent"]
                consent = {ch: ("stopped" if c[ch]["stopped"] else (c[ch]["status"] or "unknown"))
                           for ch in records.CHANNELS}
            except (HouseholdError, NeedsQuestion, records.UnreadableFileError):
                consent = {}
        who = {"person_id": main["person_id"], "name": main["name"], "age": main["age"],
               "roles": [_ROLE_WORDS.get(r, r) for r in main["roles"]],
               "state": _s(front.get("state")), "preferred_channel": _s(front.get("preferred_channel")),
               "consent": consent, "stop_on_file": main["stop_on_file"]}

    people = []
    for e in m["members"]:
        cov = {"covered": "covered", "in_progress": "application in progress", "claim": "claim open",
               "not_covered": e.get("why", "no coverage on file")}[e["coverage"]]
        people.append({"person_id": e["person_id"], "name": e["name"], "relationship": e["relationship"],
                       "age": e["age"], "coverage": cov, "stop_on_file": e["stop_on_file"]})

    policies = []
    names = {_s(p.get("person_id")): _full_name(p) for p in hh["people"]}
    for pol in hh["policies"]:
        line = _policy_line(pol, names)
        policies.append({"insured": names.get(_s(pol.get("insured_person_id")), ""),
                         "owner": names.get(_s(pol.get("owner_person_id")), ""),
                         "words": _describe(line), "issue_date": line["issue_date"],
                         "conversion_deadline": line["conversion_deadline"],
                         "beneficiaries": ["%s %s%s" % (b["person"], b["share"],
                                                        (" (%s)" % b["type"]) if b["type"] else "")
                                           for b in line["beneficiaries"]]})
    pids = [e["person_id"] for e in m["members"] if e["person_id"]]
    touches = _prep_touches(dd, pids) if dd is not None else []
    tasks = _prep_tasks(dd, pids) if dd is not None else []
    for t in touches:
        if t.get("person_id"):
            t["name"] = by_id.get(t["person_id"], {}).get("name", "")

    goals = [g for g in records._as_list(front.get("goals")) if g and not _private_in(g)]

    questions = []
    for e in m["next_conversations"]:
        questions.append("%s: %s" % (_who_words(e["name"], e["relationship"], e["age"]), e["next_conversation"]))
    for e in m["not_for_outreach"]:
        questions.append("%s isn't covered, but %s, so it's not one to raise unless they do."
                         % (e["name"], e["stop_on_file"]))
    if not goals:
        questions.append("Goals: nothing on file yet. Ask what they want the coverage to do for the family.")
    for pid, raw in raw_by_id.items():
        e = by_id.get(pid)
        if e is None:
            continue
        if not _s(raw.get("birthday")):
            questions.append("%s: no date of birth on file." % e["name"])
    for pol, line in ((p, _policy_line(p, names)) for p in hh["policies"]):
        if line["status"] in COVERED_STATUSES + IN_PROGRESS_STATUSES and not line["beneficiaries"]:
            questions.append("%s's %s: no beneficiary on file." % (
                names.get(_s(pol.get("insured_person_id")), "A"), line["product"]))
        dl = parse_day(line["conversion_deadline"])
        if dl is not None and today_d <= dl <= today_d.replace(year=today_d.year + 1):
            questions.append("%s's %s can be converted until %s. Worth a word about what they'd like to do."
                             % (names.get(_s(pol.get("insured_person_id")), "The"), line["product"], dl.isoformat()))
    if who and who.get("preferred_channel"):
        ch = "call" if who["preferred_channel"] == "phone" else who["preferred_channel"]
        if who.get("consent") and who["consent"].get(ch) in ("unknown", "", None):
            questions.append("They prefer %s, but no yes for it is on file. Ask before using it."
                             % _CH_SHORT.get(ch, ch))
    review = _s(front.get("next_review"))
    cases = case_status_lines(dd, _s(front.get("household_id"))) if dd is not None else []
    return {"household": m["household"], "today": m["today"], "who": who, "people": people, "case_status": cases,
            "policies": policies, "recent_touches": touches, "open_tasks": tasks, "goals": goals,
            "open_questions": questions, "claims": bool(m["claims"]),
            "next_review": review, "checked_records": dd is not None,
            "left_out": "Notes, health notes, policy numbers and commission stay out of the prep sheet."}


def prep_text(s: Dict[str, object]) -> str:
    h = s["household"]
    lines = ["Prep sheet: %s%s" % (h["name"], (" (%s)" % h["state"]) if h["state"] else ""), "", "Who"]
    w = s["who"]
    if w:
        bits = [b for b in (str(w["age"]) if w["age"] is not None else "", ", ".join(w["roles"])) if b]
        lines.append("- %s%s" % (w["name"], (" (%s)" % ", ".join(bits)) if bits else ""))
        if w.get("consent"):
            lines.append("- Reaching them: " + ", ".join("%s %s" % (_CH_SHORT.get(ch, ch), st)
                                                       for ch, st in w["consent"].items()))
        if w.get("stop_on_file"):
            lines.append("- %s: no sales or marketing to them." % w["stop_on_file"].capitalize())
    else:
        lines.append("- No one on file yet.")
    lines += ["", "Household"]
    for p in s["people"]:
        lines.append("- %s: %s" % (_who_words(p["name"], p["relationship"], p["age"]), p["coverage"]))
    lines += ["", "What we know"]
    lines += ["- %s" % c for c in s.get("case_status") or []]
    for p in s["policies"]:
        extra = []
        if p["beneficiaries"]:
            extra.append("beneficiaries " + ", ".join(p["beneficiaries"]))
        if p["issue_date"]:
            extra.append("issued " + p["issue_date"])
        lines.append("- %s on %s%s" % (p["words"], p["insured"] or "someone", ("; " + "; ".join(extra)) if extra else ""))
    if not s["policies"]:
        lines.append("- No policies on file.")
    for t in s["recent_touches"]:
        if t.get("channel"):
            lines.append("- %s: %s %s %s" % (t["when"], t["channel"], "from" if t["direction"] == "in" else "to",
                                            t.get("name") or "them"))
        else:
            lines.append("- %s" % t["words"])
    for t in s["open_tasks"]:
        lines.append("- Open: %s (%s)" % (t["text"], t["due_words"]))
    lines += ["", "Goals"]
    lines += ["- %s" % g for g in s["goals"]] or ["- Nothing on file yet."]
    lines += ["", "Open questions"]
    lines += ["- %s" % q for q in s["open_questions"]] or ["- None on file."]
    if s["claims"]:
        lines += ["", "A claim is open: no coverage conversations now. client-care's claim checklist comes first."]
    if s["next_review"]:
        d = parse_day(s["next_review"])
        words = ("%s %d/%d/%d" % (d.strftime("%a"), d.month, d.day, d.year)) if d else s["next_review"]
        lines += ["", "Next review: planned for %s (a plan, not a booked meeting)." % words]
    if not s["checked_records"]:
        lines += ["", "Stops and consent weren't checked (this household isn't inside a data folder). Check before "
                      "reaching out."]
    lines += ["", s["left_out"]]
    return "\n".join(lines)
