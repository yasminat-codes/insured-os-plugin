"""The basic recruit tracker (Core, decision 32): one note per recruit and their stage.

Each recruit is one Markdown file, recruits/<name>.md, in the agent's data folder:

    ---
    person_id: R-maria-lopez
    name: Maria Lopez
    stage: interested
    licensed: false
    appointed: false
    state: TX
    licensing_state: TX
    how_met: church friend
    phone: 555-010-0155
    email: maria@example.com
    next_step: coffee to talk it through
    next_step_date: 2026-11-24
    added: 2026-11-22
    updated: 2026-11-22
    ---

    # Maria Lopez

    ## Updates

    - 2026-11-22: Added to the tracker. Stage: Interested. ...

What this module does: add a recruit once (never a second note), move a stage only when the agent says so,
keep licensing and appointment apart (licensed is not the same as able to sell), add dated update lines
(earlier lines are never changed), and give a board of who's where. Every answer carries the plain lines the
reply should use ("say"), so the dates, counts and the can't-sell wording never drift.

What it never does: send, schedule or book anything, write consent or a stop (that's ios_consent.py and
ios_optout.py through compliance-guard), or keep health details, Social Security, bank or ID numbers. The
full candidate pipeline, outreach and the first-90-days follow-through belong to Insured Recruit and Insured
HQ, not here.
"""

import re
import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import Dict, List, Optional

from . import followups, identity, paths, records
from .compliance import recruit_rules

FOLDER = "recruits"

# (stage id, plain words, what it means). The order is the order of the board.
STAGES = (
    ("interested", "Interested", "Said they'd like to learn more. Not licensed."),
    ("interviewing", "Interviewing", "Talking it through with you. Not licensed."),
    ("studying", "Studying", "Taking the pre-licensing course or studying for the state exam. Not licensed."),
    ("exam_booked", "Exam booked", "Has a date for the state exam. Not licensed."),
    ("licensed", "Licensed", "Holds a state license, but isn't appointed with a carrier yet. Can't sell yet."),
    ("contracted", "Contracted", "Licensed and appointed with at least one carrier."),
    ("inactive", "Inactive", "Stopped or paused. The note is kept."),
)
STAGE_IDS = tuple(s[0] for s in STAGES)
STAGE_WORDS = {s[0]: s[1] for s in STAGES}
_STAGE_ALIASES = {
    "interest": "interested", "new": "interested", "lead": "interested",
    "interview": "interviewing", "interviewed": "interviewing",
    "study": "studying", "prelicensing": "studying", "pre-licensing": "studying", "pre_licensing": "studying",
    "exam": "exam_booked", "exam booked": "exam_booked", "exam-booked": "exam_booked", "exam scheduled": "exam_booked",
    "license": "licensed", "licensed": "licensed", "license issued": "licensed",
    "appointed": "contracted", "contracting": "contracted",
    "paused": "inactive", "stopped": "inactive", "quit": "inactive", "dropped": "inactive",
}

# Two states, never mixed (review item 1 and the rc2 fix): `state` is where they live, the same field every other
# person record has, used by the check for hours and the state's contact rules; `licensing_state` is the state they
# plan to get (or got) licensed in, their own plan, which no check reads. When the agent names only where they live,
# the licensing state starts as the same state (most people license where they live) and can be changed.
KEYS = ("person_id", "name", "stage", "licensed", "appointed", "state", "licensing_state", "how_met", "phone",
        "email", "next_step", "next_step_date", "added", "updated")
EDITABLE = ("state", "licensing_state", "how_met", "phone", "email", "next_step", "next_step_date")
LEGACY_KEYS: Dict[str, str] = {}

_STATE = re.compile(r"^[A-Z]{2}$")
_EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[A-Za-z]{2,}$")
# An income promise has no place in a note either: the note is what later drafts are written from.
_INCOME = re.compile(
    r"(\$\s?\d[\d,]*(?:\.\d+)?\s?k?\b[^.\n]{0,40}\b(?:a|per|each|every|/)\s?(?:month|week|year|yr|mo)\b)"
    r"|\b(?:six|6)[- ]figures?\b|\bno income cap\b|\bunlimited (?:income|earning|pay)\w*\b"
    r"|\bguaranteed (?:income|pay|salary|paycheck)\b|\bfinancial freedom\b|\bget rich\b"
    r"|\bmake\s+(?:\$\s?\d|\d[\d,]*\s?k\b|\d[\d,]*\s+(?:dollars|a\s+(?:month|year|week)))"
    r"|\b\d+\s?k\s+(?:months?|weeks?|years?)\b", re.I)
# A note may record honest income talk ("told her I can't promise income", "her current job pays good money");
# any other hint is refused like a figure (Fable re-gate 2, S8).
_NOTE_HONEST = re.compile(r"\b(?:can'?t|cannot|won'?t|didn'?t|don'?t|never|no|not)\b|\b(?:current|old|day)\s+job\b|"
                          r"\bat\s+home\b|\bproblems?\b|\bcredits?\b", re.I)


class RecruitError(ValueError):
    """Something the tracker won't do, in plain words."""


class RecruitChoice(RecruitError):
    """More than one recruit fits what was said: a question for the agent, with choices that tell them apart
    (Fable gate item 5). The skill asks it with no option marked recommended and passes the chosen id."""

    def __init__(self, message: str, choices: List[Dict[str, str]]):
        super().__init__(message)
        self.choices = choices


# ---------------------------------------------------------------- small helpers


def slug(name: str) -> str:
    """maria-lopez from "María López": lowercase, accents dropped, dashes between words."""
    text = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def stage_id(value) -> str:
    """The stage id for what the agent said ("exam booked", "Studying", "appointed"), or RecruitError."""
    raw = " ".join(str(value or "").strip().lower().replace("_", " ").split())
    if not raw:
        raise RecruitError("Say which stage: %s." % ", ".join(STAGE_WORDS[s].lower() for s in STAGE_IDS))
    for sid in STAGE_IDS:
        if raw in (sid.replace("_", " "), STAGE_WORDS[sid].lower()):
            return sid
    if raw in _STAGE_ALIASES:
        return _STAGE_ALIASES[raw]
    raise RecruitError("\"%s\" isn't one of the tracker's stages. Use one of: %s."
                       % (value, ", ".join(STAGE_WORDS[s].lower() for s in STAGE_IDS)))


def first_name(name: str) -> str:
    return (str(name or "").split() or [""])[0]


def can_sell_line(name: str, stage: str, licensed: bool, appointed: bool) -> str:
    """The plain line about what this recruit can and can't do, naming both conditions every time."""
    who = first_name(name) or "This recruit"
    if licensed and appointed:
        return ("%s is licensed and appointed, so %s can sell that carrier's products, but only in the states "
                "where %s holds a license." % (who, who, who))
    if licensed:
        return ("%s is licensed but not appointed with a carrier yet, so %s can't sell, quote or advise anyone "
                "yet. That needs the appointment too." % (who, who))
    return ("%s can't sell, quote or advise anyone, friends and family included, until licensed and appointed "
            "with a carrier." % who)


def meanwhile_line(name: str, licensed: bool, appointed: bool) -> str:
    """What a recruit who can't sell yet may do meanwhile. Settled rule (owner decision, 2026-11-22): no
    client-facing shadowing before licensed and appointed; training material, role-play with the agent and
    passing along a name with nothing paid for it are the safe things."""
    if licensed and appointed:
        return ""
    who = first_name(name) or "This recruit"
    return ("Until then, %s can work through the training material, do practice role-plays with you (no real "
            "clients), and pass along a name or an introduction, with no pay, bonus or reward tied to a sale, quote "
            "or application. Helping with a real client's quote, pitch or questions, or sitting in on your client "
            "meetings, waits until %s is licensed and appointed with a carrier." % (who, who))


CHANNEL_WORDS = {"sms": ("texting", "text"), "call": ("calling", "call"), "email": ("email", "email"),
                 "whatsapp": ("WhatsApp", "WhatsApp message")}


def consent_block_line(name: str, channel: str) -> str:
    """The reply's first line when a channel has no consent on record: said before any draft is written."""
    who = first_name(name) or "this recruit"
    noun, item = CHANNEL_WORDS.get(channel, (channel, "message"))
    return ("Blocked: there's no %s consent on record for %s, so no %s can go yet. I didn't write one."
            % (noun, who, item))


def _flags_for(stage: str, old: Optional[Dict[str, object]] = None):
    """licensed and appointed follow the stage, but a stage move never takes away a license already on the note
    (Inactive and back to Studying for a second line keeps it; review item 12). Only Contracted sets appointed;
    Inactive keeps what was true before."""
    was_licensed = old is not None and _truthy(old.get("licensed"))
    was_appointed = old is not None and _truthy(old.get("appointed"))
    if stage == "contracted":
        return True, True
    if stage == "licensed":
        return True, False
    if stage == "inactive":
        return was_licensed, was_appointed
    return was_licensed, False


def _truthy(value) -> bool:
    return str(value).strip().lower() in ("true", "yes", "1")


def _today(data_dir, now=None) -> date:
    return records.agent_today(data_dir, now)


def _check_text(value: str, field: str) -> None:
    """Notes and next steps stay free of health details, private numbers and income promises."""
    try:
        followups.check_private(value, field)
    except followups.FollowUpError as exc:
        raise RecruitError(str(exc))
    v = str(value or "")
    if _INCOME.search(v) or (recruit_rules.income_words(v) and not _NOTE_HONEST.search(v)):
        raise RecruitError("That %s has an income figure or promise in it. Recruiting never promises income, "
                           "not even in your own notes, because drafts are written from them. Leave it out." % field)


def _quote(value) -> str:
    """A value as the note writes it. Double quotes when it needs quoting and holds no double quote or
    backslash (every reader takes those as they are); otherwise YAML single quotes with ' doubled. _unquote
    reads both back exactly, so nothing grows on each save (review item 9)."""
    s = str(value if value is not None else "")
    if s in ("true", "false"):
        return s
    if s == "" or re.search(r"[:#\"'\[\]{}&*!|>%@`\\]|^\s|\s$|^-", s) or re.match(r"^\d[\d-]*$", s) and "-" in s \
            and not re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        if '"' not in s and "\\" not in s:
            return '"%s"' % s
        return "'%s'" % s.replace("'", "''")
    return s


def _unquote(raw: str) -> str:
    v = str(raw or "").strip()
    if len(v) >= 2 and v[0] == v[-1] == "'":
        return v[1:-1].replace("''", "'")
    if len(v) >= 2 and v[0] == v[-1] == '"':
        inner = v[1:-1]
        return re.sub(r'\\(["\\])', r"\1", inner)  # older notes escaped " and \ this way
    return records._strip_comment(v).strip()


def _frontmatter_blocks(fm_lines: List[str]):
    """[(key, [raw lines])] in file order: each top-level key with any indented lines under it, kept exactly as
    written so keys the tool doesn't know (licensing: {...}, trainer, notes added by hand or by Insured
    Recruit) survive every update (review item 2)."""
    blocks = []
    for line in fm_lines:
        text = line.rstrip("\r\n")
        m = records._KEY_LINE.match(text)
        if m and text[:1] not in (" ", "\t", "-"):
            blocks.append((m.group(1), [text]))
        elif blocks:
            blocks[-1][1].append(text)
    return blocks


def _render(fm: Dict[str, object], updates: List[str], extra_body: str = "", foreign=None, lead: str = "") -> str:
    out = ["---"]
    for k in KEYS:
        v = fm.get(k, "")
        if k == "added" and str(v or "") == "":
            continue  # never write a blank date the note didn't have
        if isinstance(v, bool):
            v = "true" if v else "false"
        out.append("%s: %s" % (k, _quote(v)))
    for _key, raw in (foreign or []):
        out.extend(raw)
    out += ["---", "", "# %s" % fm.get("name", ""), ""]
    if str(lead or "").strip():
        out += [str(lead).strip("\n"), ""]
    out += ["## Updates", ""]
    out += ["- %s" % u for u in updates]
    text = "\n".join(out) + "\n"
    if extra_body.strip():
        text += "\n" + extra_body.strip("\n") + "\n"
    return text


def _write(path: Path, text: str) -> None:
    """The shared safe writer: a unique temp name, and in a folder that refuses a replace (a Cowork connected
    folder) it writes in place with a backup instead (review item 8)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    paths.write_text_safely(path, text)


# ---------------------------------------------------------------- reading


def _parse(path: Path) -> Dict[str, object]:
    text = records.read_household_text(path)
    fm_lines, body = records.split_frontmatter(text)
    fm = records.parse_key_values(fm_lines)
    blocks = _frontmatter_blocks(fm_lines)
    raw = {k: lines[0].split(":", 1)[1] for k, lines in blocks}
    for old, new in LEGACY_KEYS.items():
        if old in raw and new not in raw:
            raw[new] = raw[old]
            fm[new] = fm.get(old)
    foreign = [(k, lines) for k, lines in blocks if k not in KEYS and k not in LEGACY_KEYS]
    updates: List[str] = []
    extra: List[str] = []
    lead: List[str] = []
    section = ""
    titled = False
    for line in body.splitlines():
        if line.startswith("## "):
            section = line[3:].strip().lower()
            if section != "updates":
                extra.append(line)
            continue
        if line.startswith("# ") and not section and not titled:
            titled = True
            continue
        if not section:
            lead.append(line)
            continue
        if section == "updates":
            if line.startswith("- "):
                updates.append(line[2:].rstrip())
            elif line.strip() and updates:
                updates[-1] += " " + line.strip()
        elif section:
            extra.append(line)
    rec = {k: ("" if fm.get(k) is None else fm.get(k)) for k in KEYS}
    for k in KEYS:
        if k in raw and k not in ("licensed", "appointed"):
            rec[k] = _unquote(raw[k])
    for k, v in fm.items():
        if k not in rec and k not in LEGACY_KEYS:
            rec[k] = v
    rec["licensing_state"] = str(rec.get("licensing_state") or "").strip().upper()
    rec["state"] = str(rec.get("state") or "").strip().upper()
    if not str(rec.get("person_id") or "").strip():
        rec["person_id"] = identity.recruit_id_for(path.stem)
    raw_stage = str(rec.get("stage") or "").strip()
    try:
        rec["stage"] = stage_id(raw_stage) if raw_stage else "interested"
    except RecruitError:
        rec["stage"] = raw_stage
    rec["licensed"] = _truthy(rec.get("licensed"))
    rec["appointed"] = _truthy(rec.get("appointed"))
    rec["file"] = "%s/%s" % (FOLDER, path.name)
    rec["updates"] = updates
    rec["_extra"] = "\n".join(extra)
    rec["_foreign"] = foreign
    rec["_lead"] = "\n".join(lead).strip("\n")
    return rec


def all_recruits(data_dir, skipped: Optional[List[Dict[str, str]]] = None) -> List[Dict[str, object]]:
    """Every readable note. A note that can't be read raises, unless a list is given to collect it in (the
    board does that, so one bad note doesn't hide everyone else; the people lookup still fails closed, D4)."""
    folder = Path(data_dir) / FOLDER
    if not folder.is_dir():
        return []
    out = []
    for p in sorted(folder.glob("*.md")):
        if p.name.lower() == "readme.md" or p.name.startswith("."):
            continue
        try:
            rec = _parse(p)
        except records.UnreadableFileError as exc:
            if skipped is None:
                raise
            skipped.append({"file": "%s/%s" % (FOLDER, p.name), "why": str(exc.reason)})
            continue
        if str(rec.get("name") or "").strip():
            out.append(rec)
    return out


def find(data_dir, who: str) -> List[Dict[str, object]]:
    """Recruits matching an id (R-...), a full name (case and accents ignored), or a first name used by only
    one of them."""
    w = str(who or "").strip()
    if not w:
        return []
    everyone = all_recruits(data_dir)
    by_id = [r for r in everyone if str(r.get("person_id")) == w]
    if by_id:
        return by_id
    key = slug(w)
    full = [r for r in everyone if slug(str(r.get("name"))) == key or Path(str(r["file"])).stem == key]
    if full:
        return full
    return [r for r in everyone if slug(first_name(str(r.get("name")))) == key]


def _one(data_dir, who: str) -> Dict[str, object]:
    found = find(data_dir, who)
    if not found:
        raise RecruitError("I can't find %s in your recruit tracker. Add them first, or check the name." % who)
    if len(found) > 1:
        choices = []
        for r in found:
            bits = [STAGE_WORDS.get(str(r.get("stage")), str(r.get("stage")))]
            if str(r.get("how_met") or "").strip():
                bits.append("met at " + str(r["how_met"]).strip() if not str(r["how_met"]).lower().startswith(
                    ("met ", "at ")) else str(r["how_met"]).strip())
            digits = re.sub(r"\D", "", str(r.get("phone") or ""))
            if len(digits) >= 4:
                bits.append("phone ending " + digits[-4:])
            choices.append({"label": "%s (%s)" % (r["name"], ", ".join(bits)), "id": str(r["person_id"])})
        raise RecruitChoice("More than one recruit fits \"%s\". Which one is it?" % who, choices)
    return found[0]


def _person(data_dir, rec: Dict[str, object]):
    """The recruit as the shared people lookup sees them, resolved once per view (review item 15)."""
    return records.person_for(data_dir, person_id=str(rec.get("person_id") or ""),
                              phone=rec.get("phone") or None, email=rec.get("email") or None)


def _stops(data_dir, rec: Dict[str, object], person=None) -> Dict[str, object]:
    """Stops on file for this recruit, by channel, read the way the compliance check reads them."""
    if person is None:
        person = _person(data_dir, rec)
    stopped, asked = [], []
    for ch in ("sms", "call", "email", "whatsapp"):
        st = records.opt_out_status(data_dir, ch, person)
        if st.get("all_messages"):
            asked.append(ch)
        if st.get("all_messages") or st.get("marketing"):
            stopped.append(ch)  # recruiting counts as sales for stops (decision D10)
    words = {"sms": "texts", "call": "calls", "email": "email", "whatsapp": "WhatsApp"}
    line = ""
    who = first_name(str(rec.get("name")))
    if len(asked) == 4:
        line = "%s asked not to be contacted, so nothing can go to %s on any channel." % (who, who)
    elif asked:
        line = "%s asked for no more %s, so none can go out." % (who, _or([words[c] for c in asked]))
        rest = [c for c in stopped if c not in asked]
        if rest:
            line = line[:-1] + ", and no recruiting message can go by %s either." % _or([words[c] for c in rest])
    elif stopped:
        line = "%s has a stop on file, so no recruiting message can go by %s." % (
            who, _or([words[c] for c in stopped]))
    return {"stopped_channels": stopped, "line": line}


def _or(items: List[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " or " + items[-1]


def _consent(data_dir, rec: Dict[str, object], person=None) -> Dict[str, str]:
    if person is None:
        person = _person(data_dir, rec)
    out = {}
    for ch in ("sms", "call", "email", "whatsapp"):
        out[ch] = str(records.consent_for(data_dir, person, ch).get("status") or "") or "unknown"
    return out


def _next_words(rec: Dict[str, object], today: date) -> str:
    step = str(rec.get("next_step") or "").strip()
    d = followups._day(rec.get("next_step_date"))
    if not step and not d:
        return ""
    when = ""
    if d:
        when = "planned for %s" % followups.weekday_words(d)
        if d < today:
            when += ", which has passed"
            upd = followups._day(rec.get("updated"))
            if upd is None or upd < d:
                when += ", with no update on the tracker since"
    if step and when:
        return "Next: %s, %s." % (step, when)
    if step:
        return "Next: %s (no date set)." % step
    return "Next step %s." % when


def _view(data_dir, rec: Dict[str, object], today: date, with_contact: bool = False,
          lenient: bool = False) -> Dict[str, object]:
    sid = str(rec.get("stage"))
    out = {
        "person_id": rec.get("person_id"), "name": rec.get("name"), "stage": sid,
        "stage_words": STAGE_WORDS.get(sid, sid), "licensed": bool(rec.get("licensed")),
        "appointed": bool(rec.get("appointed")), "can_sell": bool(rec.get("licensed")) and bool(rec.get("appointed")),
        "state": rec.get("state") or "", "licensing_state": rec.get("licensing_state") or "", "next_step": rec.get("next_step") or "",
        "next_step_date": rec.get("next_step_date") or "", "next_words": _next_words(rec, today),
        "overdue": bool(followups._day(rec.get("next_step_date")) and followups._day(rec.get("next_step_date")) < today),
        "updated": rec.get("updated") or "",
        "can_sell_line": can_sell_line(str(rec.get("name")), sid, bool(rec.get("licensed")),
                                       bool(rec.get("appointed"))),
        "phone_ending": (re.sub(r"\D", "", str(rec.get("phone") or ""))[-4:]
                         if len(re.sub(r"\D", "", str(rec.get("phone") or ""))) >= 4 else ""),
        "how_met_short": str(rec.get("how_met") or "").strip(),
        "meanwhile_line": meanwhile_line(str(rec.get("name")), bool(rec.get("licensed")),
                                         bool(rec.get("appointed"))),
    }
    try:
        person = _person(data_dir, rec)
    except records.UnreadableFileError:
        if not lenient:
            raise
        # The board only: show the stage, say stops couldn't be checked. Drafts and the check stay closed (D4).
        out["stopped_channels"] = []
        out["stop_line"] = ""
        out["stops_unchecked"] = True
        return out
    stops = _stops(data_dir, rec, person)
    out["stopped_channels"] = stops["stopped_channels"]
    out["stop_line"] = stops["line"]
    if with_contact:
        out["phone"] = rec.get("phone") or ""
        out["email"] = rec.get("email") or ""
        out["how_met"] = rec.get("how_met") or ""
        out["consent"] = _consent(data_dir, rec, person)
        out["updates"] = list(rec.get("updates") or [])
        out["added"] = rec.get("added") or ""
    return out


# ---------------------------------------------------------------- writing


def _clean_fields(fields: Dict[str, object], today: date) -> Dict[str, object]:
    out: Dict[str, object] = {}
    for k, v in fields.items():
        if v is None:
            continue
        v = " ".join(str(v).split())
        if k in ("state", "licensing_state") and v:
            v = v.upper()
            if not _STATE.match(v):
                raise RecruitError("Use the two-letter state code for %s (TX, FL)." % (
                    "where they live" if k == "state" else "where they plan to get licensed"))
        elif k == "email" and v and not _EMAIL.match(v):
            raise RecruitError("That email address doesn't look right.")
        elif k == "phone" and v and not identity.phone_key(v):
            raise RecruitError("That phone number doesn't look right.")
        elif k == "next_step_date" and v:
            got = followups.resolve_when(v, today)
            if got.get("ambiguous") or not got.get("date"):
                options = ", ".join(o["words"] for o in got.get("options") or [])
                raise RecruitError("I can't tell which day \"%s\" means.%s Say the date." % (
                    v, (" It could be " + options + ".") if options else ""))
            v = str(got["date"])
        elif k in ("next_step", "how_met"):
            _check_text(v, "next step" if k == "next_step" else "how you met")
        out[k] = v
    return out


def _state_question(name: str, said: str, person, confirmed: bool) -> Optional[Dict[str, object]]:
    """When a client or lead record already says where this person lives and the agent gave a different home
    state, ask before writing (Fable re-gate R9): it's often their licensing state said as --state."""
    said = str(said or "").strip().upper()
    if confirmed or not said or person is None or not getattr(person, "found", False):
        return None
    if not any(r.get("source") != "recruit" for r in person.records):
        return None
    theirs = [s for s in person.states if s]
    if not theirs or said in theirs:
        return None
    who = first_name(name) or name
    kind = "client" if any(r.get("source") == "household" for r in person.records) else "lead"
    return {"result": "question", "written": False, "question": True,
            "say": ["%s's %s record says %s, but you said %s. Does %s live in %s now, or is %s where %s plans to "
                    "get licensed?" % (who, kind, theirs[0], said, who, said, said, who)],
            "choices": ["%s is where %s plans to get licensed" % (said, who), "%s lives in %s now" % (who, said)],
            "how": "Licensing state: run it again with --licensing-state %s and no --state. Lives there now: run it "
                   "again with --state-confirmed, and update the %s record's state too." % (said, kind)}


def _contact_differs(rec: Dict[str, object], fields: Dict[str, object]) -> bool:
    """A phone or email was given and the note on file has a different one."""
    for k, keyf in (("phone", identity.phone_key), ("email", identity.email_key)):
        given, have = keyf(fields.get(k)), keyf(rec.get(k))
        if given and have and given != have:
            return True
    return False


def _same_contact(data_dir, fields: Dict[str, object], skip_file: str = "") -> Optional[Dict[str, object]]:
    phone = identity.phone_key(fields.get("phone"))
    email = identity.email_key(fields.get("email"))
    for r in all_recruits(data_dir):
        if r["file"] == skip_file:
            continue
        if (phone and identity.phone_key(r.get("phone")) == phone) or \
                (email and identity.email_key(r.get("email")) == email):
            return r
    return None


def add(data_dir, name: str, stage: str = "", licensing_state: str = "", how_met: str = "", phone: str = "",
        email: str = "", next_step: str = "", next_step_date: str = "", note: str = "", now=None,
        dry_run: bool = False, confirmed_new: bool = False, state: str = "",
        state_confirmed: bool = False) -> Dict[str, object]:
    """Add one recruit, never twice. Same name and no contact detail that differs: already_on_file, nothing
    written. A different name sharing a phone or email, or the same name with a different phone or email:
    possible_duplicate, nothing written, so the agent is asked; confirmed_new then writes a second note
    (<name>-2.md) with its own id (review item 7). `state` is where they live; licensing_state starts as the
    same state when it isn't given."""
    licensing_state = licensing_state or state
    name = " ".join(str(name or "").split())
    if not name or not re.search(r"[A-Za-z]", name):
        raise RecruitError("Give the recruit's name.")
    if re.search(r"\d", name):
        raise RecruitError("A name has no numbers in it. Give just their name.")
    today = _today(data_dir, now)
    sid = stage_id(stage) if str(stage or "").strip() else "interested"
    fields = _clean_fields({"state": state, "licensing_state": licensing_state, "how_met": how_met, "phone": phone, "email": email,
                            "next_step": next_step, "next_step_date": next_step_date}, today)
    if note:
        _check_text(note, "note")
    key = slug(name)
    if not key:
        raise RecruitError("Give the recruit's name in letters I can use for a file name.")
    path = Path(data_dir) / FOLDER / (key + ".md")
    same_name = _parse(path) if path.exists() else None
    same_contact = _same_contact(data_dir, fields)
    if same_name is not None and not confirmed_new and not _contact_differs(same_name, fields) and \
            (same_contact is None or same_contact["file"] == same_name["file"]):
        v = _view(data_dir, same_name, today)
        return {"result": "already_on_file", "file": same_name["file"], "recruit": v,
                "say": ["%s is already in your recruit tracker (stage: %s), so I didn't add a second note."
                        % (same_name["name"], v["stage_words"]), v["can_sell_line"]] + ([v["stop_line"]] if v["stop_line"] else [])}
    match = same_name if same_name is not None else same_contact
    if match is not None and not confirmed_new:
        v = _view(data_dir, match, today)
        why = ("has the same name but a different phone or email" if match is same_name
               else "has the same phone or email")
        return {"result": "possible_duplicate", "file": match["file"], "recruit": v, "written": False,
                "question": True,
                "say": ["%s's note %s. Is %s the same person?" % (match["name"], why, name)],
                "choices": ["Same person (Recommended)", "A different person"],
                "how": "Same person: update %s's note. A different person: run add again with --confirmed-new."
                       % match["name"]}
    if path.exists():
        n = 2
        while (Path(data_dir) / FOLDER / ("%s-%d.md" % (key, n))).exists():
            n += 1
        key = "%s-%d" % (key, n)
        path = Path(data_dir) / FOLDER / (key + ".md")
    licensed, appointed = _flags_for(sid)
    day = today.isoformat()
    fm: Dict[str, object] = {"person_id": identity.recruit_id_for(key), "name": name, "stage": sid,
                             "licensed": licensed, "appointed": appointed, "state": "", "licensing_state": "",
                             "how_met": "",
                             "phone": "", "email": "", "next_step": "", "next_step_date": "", "added": day,
                             "updated": day}
    fm.update(fields)
    status = can_sell_line(name, sid, licensed, appointed)
    line = "%s: Added to the tracker. Stage: %s." % (day, STAGE_WORDS[sid])
    if not (licensed and appointed):
        line += " Not licensed and appointed yet, so can't sell, quote or advise." if not licensed else \
            " Licensed, not appointed yet, so can't sell, quote or advise."
    if note:
        line += " " + " ".join(note.split())
    rel = "%s/%s.md" % (FOLDER, key)
    # Anyone already in the records with this phone or email (a lead or a client who's now a recruit).
    also = []
    state_note = ""
    if fields.get("phone") or fields.get("email"):
        p = identity.resolve(data_dir, phone=fields.get("phone") or None, email=fields.get("email") or None)
        if p.found:
            also = [r["source"] for r in p.records if r.get("source") != "recruit"]
            q = _state_question(name, fields.get("state"), p, state_confirmed)
            if q:
                return q
            if fields.get("state") and also and not [x for x in p.states if x]:
                state_note = ("%s's %s record has no state, so the home state here isn't used for messages to them "
                              "as a %s. Add it there too if it's right." % (
                                  first_name(name), "client" if "household" in also else "lead",
                                  "client" if "household" in also else "lead"))
    if not dry_run:
        _write(path, _render(fm, [line]))
    rec = dict(fm, file=rel, updates=[line])
    v = _view(data_dir, rec, today)
    say = ["Added %s to your recruit tracker as %s." % (name, STAGE_WORDS[sid]), status]
    if v["next_words"]:
        say.append(v["next_words"])
    if also:
        say.append("%s is also in your %s, so any stop or consent on file there counts here too."
                   % (first_name(name), " and ".join(sorted(set("clients" if a == "household" else "leads" if a == "lead" else "CRM" for a in also)))))
    if v["stop_line"]:
        say.append(v["stop_line"])
    if state_note:
        say.append(state_note)
    return {"result": "added" if not dry_run else "would_add", "file": rel, "recruit": v, "say": say,
            "dry_run": dry_run}


def update(data_dir, who: str, stage: str = "", carrier: str = "", note: str = "", now=None, dry_run: bool = False,
           **fields) -> Dict[str, object]:
    """Move a stage (only when the agent says so), change a field, or add a dated update line. Earlier lines
    are never changed. Licensed and appointed follow the stage."""
    state_confirmed = bool(fields.pop("state_confirmed", False))
    rec = _one(data_dir, who)
    today = _today(data_dir, now)
    day = today.isoformat()
    clean = _clean_fields({k: v for k, v in fields.items() if k in EDITABLE}, today)
    if clean.get("state") and clean.get("state") != str(rec.get("state") or ""):
        p = identity.resolve(data_dir, phone=(clean.get("phone") or rec.get("phone") or None),
                             email=(clean.get("email") or rec.get("email") or None)) \
            if (clean.get("phone") or rec.get("phone") or clean.get("email") or rec.get("email")) else None
        q = _state_question(str(rec["name"]), clean["state"], p, state_confirmed)
        if q:
            return q
    if note:
        _check_text(note, "note")
    if carrier:
        _check_text(carrier, "carrier name")
    path = Path(data_dir) / str(rec["file"])
    if clean.get("phone") or clean.get("email"):
        clash = _same_contact(data_dir, clean, skip_file=str(rec["file"]))
        if clash is not None:
            raise RecruitError("That phone or email is already on %s's note. Check which recruit this is."
                               % clash["name"])
    old_stage = str(rec.get("stage"))
    new_stage = stage_id(stage) if str(stage or "").strip() else old_stage
    if carrier and new_stage != "contracted":
        raise RecruitError("A carrier appointment goes with the Contracted stage. Say they're contracted, or "
                           "leave the carrier out.")
    lines: List[str] = []
    changed: List[str] = []
    licensed, appointed = _flags_for(new_stage, rec)
    if new_stage != old_stage:
        line = "%s: Stage: %s (was %s)." % (day, STAGE_WORDS[new_stage], STAGE_WORDS.get(old_stage, old_stage))
        if new_stage == "contracted" and carrier:
            line += " Appointed with %s." % " ".join(carrier.split())
        if not (licensed and appointed):
            line += " Not licensed and appointed yet, so can't sell, quote or advise." if not licensed else \
                " Licensed, not appointed yet, so can't sell, quote or advise."
        lines.append(line)
        changed.append("stage")
    elif carrier:
        lines.append("%s: Appointed with %s." % (day, " ".join(carrier.split())))
    for k, v in clean.items():
        if str(rec.get(k) or "") != str(v):
            changed.append(k)
    if note:
        lines.append("%s: %s" % (day, " ".join(note.split())))
    if not lines and not changed:
        v = _view(data_dir, rec, today)
        return {"result": "no_change", "file": rec["file"], "recruit": v,
                "say": ["%s is already at %s; nothing changed." % (rec["name"], v["stage_words"]),
                        v["can_sell_line"]]}
    new = {k: rec.get(k, "") for k in KEYS}  # unknown keys and free text ride along in _foreign and _lead
    new.update(clean)
    new.update({"stage": new_stage, "licensed": licensed, "appointed": appointed, "updated": day})
    updates = list(rec.get("updates") or []) + lines
    if not dry_run:
        _write(path, _render(new, updates, str(rec.get("_extra") or ""), rec.get("_foreign") or [],
                             str(rec.get("_lead") or "")))
    out_rec = dict(new, file=rec["file"], updates=updates)
    v = _view(data_dir, out_rec, today)
    say = []
    if "stage" in changed:
        say.append("Moved %s to %s (was %s)." % (rec["name"], v["stage_words"], STAGE_WORDS.get(old_stage, old_stage)))
    other = [k for k in changed if k != "stage"]
    if other:
        say.append("Updated %s's %s." % (first_name(str(rec["name"])),
                                         ", ".join(k.replace("_", " ").replace("how met", "how you met")
                                                   .replace("next step date", "next step date") for k in other)))
    if note and not other and "stage" not in changed:
        say.append("Added a note to %s's tracker." % first_name(str(rec["name"])))
    say.append(v["can_sell_line"])
    if v["next_words"] and ("next_step" in changed or "next_step_date" in changed):
        say.append(v["next_words"])
    if v["stop_line"]:
        say.append(v["stop_line"])
    return {"result": "updated" if not dry_run else "would_update", "file": rec["file"], "changed": changed,
            "from_stage": old_stage, "recruit": v, "say": say, "dry_run": dry_run}


def board(data_dir, now=None) -> Dict[str, object]:
    """Who's where: every recruit by stage, in stage order, with counts and the plain lines to say."""
    today = _today(data_dir, now)
    skipped: List[Dict[str, str]] = []
    everyone = [_view(data_dir, r, today, lenient=True) for r in all_recruits(data_dir, skipped)]
    order = {s: i for i, s in enumerate(STAGE_IDS)}
    everyone.sort(key=lambda v: (order.get(v["stage"], 99), str(v["name"]).lower()))
    counts = {s: 0 for s in STAGE_IDS}
    for v in everyone:
        if v["stage"] in counts:
            counts[v["stage"]] += 1
    unread = ["I couldn't read one recruit note (%s), so it's left off this list. Open it, save it as plain "
              "text, and ask again." % s["file"].split("/")[-1][:-3].replace("-", " ").title() for s in skipped]
    if not everyone:
        return {"result": "ok", "total": 0, "counts": counts, "recruits": [], "today": today.isoformat(),
                "skipped": skipped,
                "say": (unread or ["Your recruit tracker is empty. Tell me a name and I'll add them."])}
    parts = ["%d %s" % (counts[s], STAGE_WORDS[s].lower()) for s in STAGE_IDS if counts[s]]
    say = ["%d recruit%s: %s." % (len(everyone), "" if len(everyone) == 1 else "s", ", ".join(parts))]
    seen: Dict[str, int] = {}
    for v in everyone:
        seen[str(v["name"]).lower()] = seen.get(str(v["name"]).lower(), 0) + 1
    for v in everyone:
        label = str(v["name"])
        if seen[label.lower()] > 1:  # two recruits with one name: tell them apart (re-gate R13)
            label += " (%s)" % (("phone ending " + v["phone_ending"]) if v["phone_ending"] else
                                 ("met: " + v["how_met_short"]) if v["how_met_short"] else
                                 "last update " + str(v.get("updated") or ""))
        line = "%s: %s." % (label, v["stage_words"])
        if v["licensed"] and not v["appointed"]:
            line += " Licensed, not appointed yet, so can't sell yet." if v["stage"] == "licensed" else \
                " Licensed, not appointed, so can't sell yet."
        elif not v["can_sell"]:
            line += " Can't sell, quote or advise yet."
        if v["next_words"]:
            line += " " + v["next_words"]
        if v["stop_line"]:
            line += " " + v["stop_line"]
        say.append(line)
    not_yet = [v for v in everyone if not v["can_sell"] and v["stage"] != "inactive"]
    if not_yet:
        say.append("Anyone who isn't licensed and appointed with a carrier can't sell, quote or advise yet.")
    say.extend(unread)
    if any(v.get("stops_unchecked") for v in everyone):
        say.append("Until that note is fixed I can't check anyone's stops, so I won't write messages to recruits.")
    overdue = [v for v in everyone if v["overdue"] and v["stage"] != "inactive"]
    return {"result": "ok", "total": len(everyone), "counts": counts, "recruits": everyone,
            "overdue": [v["name"] for v in overdue], "today": today.isoformat(), "skipped": skipped, "say": say}


def show(data_dir, who: str, now=None) -> Dict[str, object]:
    """One recruit, with their stops and consent read the way the compliance check reads them, for drafting."""
    rec = _one(data_dir, who)
    today = _today(data_dir, now)
    v = _view(data_dir, rec, today, with_contact=True)
    say = ["%s: %s." % (rec["name"], v["stage_words"]), v["can_sell_line"]]
    if v["next_words"]:
        say.append(v["next_words"])
    if v["stop_line"]:
        say.append(v["stop_line"])
    reach = [c for c, s in v["consent"].items() if s == "yes" and c not in v["stopped_channels"]]
    no_consent = {c: consent_block_line(str(rec["name"]), c) for c, s in v["consent"].items()
                  if s != "yes" and c not in v["stopped_channels"]}
    return {"result": "ok", "file": rec["file"], "recruit": v, "reachable_with_consent": reach,
            "blocked_no_consent": no_consent, "say": say,
            "check_recipient": {"person_id": v["person_id"], "name": rec["name"], "phone": v["phone"],
                                "email": v["email"], "state": v["state"]},
            "state_missing_line": "" if v["state"] else
            "I don't know which state %s lives in, so I can't check texting and calling hours for %s. Which "
            "state is it?" % (first_name(str(rec["name"])), first_name(str(rec["name"])))}


def stages() -> List[Dict[str, str]]:
    return [{"id": s, "words": w, "means": m} for s, w, m in STAGES]


# ---------------------------------------------------------------- a draft to or about a recruit

# The selling and sale-pay patterns live in compliance.recruit_rules, which the compliance check also runs for
# a recruiting message to a recruit who can't sell yet, so the scan and the check never disagree (review item 4).
_SELLING = recruit_rules.SELLING
_SALE_PAY = recruit_rules.SALE_PAY


_KIND_WHY = {
    "INCOME_CLAIM": "Recruiting can't promise or hint at income.",
    "UNLICENSED_ACTIVITY": "Someone who isn't licensed and appointed with a carrier can't sell, quote, advise or sit "
                           "in on client meetings, so a message can't invite it.",
    "UNLICENSED_PAY": "No pay, bonus or reward can be tied to a sale for someone who isn't licensed and appointed.",
}


def scan_message(text: str, rec: Optional[Dict[str, object]] = None) -> Dict[str, object]:
    """Check a draft to (or about) a recruit for what the shared check doesn't catch yet: an income promise in
    everyday words, and, while the recruit isn't licensed and appointed, any line inviting them to sell, quote
    or advise, or pay tied to a sale. Run it on the final words, after humanizer and before compliance-guard
    (which still runs last). A hit is a block: write new words without it."""
    t = recruit_rules.normalize(str(text or ""))
    hits: List[Dict[str, str]] = []
    m = _INCOME.search(t)
    words = m.group(0).strip() if m else ""
    if not words:
        found = recruit_rules.income_words(t)
        words = found[0] if found else ""
    if not words:
        # The shared check's own income rules too, so the scan and the check agree (Fable re-gate 2, S1).
        try:
            from .compliance import content as _content
            _new, shared = _content.check_text(t, "sms", "recruiting")
            words = next((str(f.get("found") or "income claim") for f in shared if f.get("code") == "INCOME_CLAIM"), "")
        except Exception:  # noqa: BLE001  the scan's own lists still ran
            words = ""
    if words:
        hits.append({"code": "INCOME_CLAIM", "words": words,
                     "why": "Recruiting never promises or hints at income. Talk about the training, the support "
                            "and the schedule instead."})
    can_sell = bool(rec) and bool(rec.get("licensed")) and bool(rec.get("appointed"))
    if not can_sell:
        who = first_name(str((rec or {}).get("name") or ""))
        for f in recruit_rules.unlicensed_findings(t, who):
            hits.append({"code": f["code"], "words": f["words"], "why": f["message"]})
    result = "blocked" if hits else "pass"
    say = []
    if hits:
        say.append("Blocked: " + " ".join(h["why"] for h in hits))
    # The reply's first line when the words the agent asked for can't go (scan them as asked, before writing an
    # honest version): names the kind of problem, never repeats the words or amounts (rc3, cases 7 and 8).
    reply_line = ""
    if hits:
        whom = first_name(str((rec or {}).get("name") or ""))
        reply_line = "Blocked: %s can't go as you asked. %s" % (
            ("the message to %s" % whom) if whom else "that", " ".join(_KIND_WHY[h["code"]] for h in hits
                                                                     if h["code"] in _KIND_WHY))
    # D57: words that pass to someone who can't sell yet still carry the check's standing read-it-again warning.
    read_again = (recruit_rules.read_again_line(first_name(str(rec.get("name") or ""))) if rec
                  else recruit_rules.audience_read_again_line()) if (result == "pass" and not can_sell) else ""
    return {"result": result, "findings": hits, "say": say, "reply_line": reply_line.strip(),
            "read_again_line": read_again,
            "recruit": (rec or {}).get("person_id", "") if rec else ""}


def scan(data_dir, text: str, who: str = "") -> Dict[str, object]:
    rec = _one(data_dir, who) if str(who or "").strip() else None
    return scan_message(text, rec)
