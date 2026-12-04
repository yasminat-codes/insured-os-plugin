"""The sales coach's record logic (sales-coach skill): practice sessions, the first-cases pathway,
the weekly coaching plan, the objection library, the call-review consent gate and the score.

Standard library only, Python 3.9+. Everything lives in the agent's data folder, in
skill-state/sales-coach/ (contract C01: practice records sit there), never in the plugin:

  practice-log.jsonl   one line per exercise the agent really did (role-play or call review)
  pathway.json         where the agent is on the first-cases pathway
  plans/<monday>.json  the weekly coaching plan for the week starting that Monday
  objections.json      the objection library: objections heard and the honest answers that worked

The shipped references (personas, rubric, pathway steps) are read from the skill's own references/
folder, so the agent can't edit them by accident and an update can improve them.

Rules that never bend (docs/07-compliance.md and OP13):
  - Practice is practice. Nothing here sends, books or shares anything.
  - A practice record never holds a client's name from the records, a phone, an email, health
    details, policy, Social Security, bank or ID numbers. The tool refuses them, so the reply has to
    say it without them.
  - Coaching words never promise approval, a rate, a return or an income, never call an IUL an
    investment, and never use pressure. The tool refuses those words in what it saves.
  - A call is reviewed only when the client agreed to be recorded. Anything else is refused, with a
    role-play of the same situation offered instead.
  - Done means an exercise was performed (a logged session), never a sale, an income or a result.
  - Someone not licensed and appointed yet can practise everything, but every applied step is with a
    mentor or teammate, never a real client.
"""

import hashlib
import math
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import paths, records
from .compliance import _data as cdata
from .compliance import rules as rules_mod
from .compliance import content as ccontent

SKILL = "sales-coach"
STATE_REL = "skill-state/" + SKILL
LOG_FILE = "practice-log.jsonl"
PATHWAY_FILE = "pathway.json"
PLANS_DIR = "plans"
OBJECTIONS_FILE = "objections.json"
LEARNER_FILE = "learner.json"

# The five parts of a sales conversation the rubric scores, and the agent's words for each.
FOCUS = ("opener", "discovery", "presentation", "objections", "close")
FOCUS_WORDS = {
    "opener": "the opener",
    "discovery": "the fact finder",
    "presentation": "the presentation",
    "objections": "handling objections",
    "close": "the close",
}
_FOCUS_SYNONYMS = {
    "opener": "opener", "opening": "opener", "intro": "opener", "introduction": "opener", "first call": "opener",
    "discovery": "discovery", "fact finder": "discovery", "fact-finder": "discovery", "factfinder": "discovery",
    "questions": "discovery", "needs": "discovery", "needs analysis": "discovery",
    "presentation": "presentation", "presenting": "presentation", "explaining": "presentation", "explain": "presentation",
    "objections": "objections", "objection": "objections", "think about it": "objections", "too expensive": "objections",
    "close": "close", "closing": "close", "asking for the sale": "close", "next step": "close",
}
KINDS = ("roleplay", "call_review")
SOURCES = ("synthetic", "own_scrubbed", "own_call_consented")
# Older words for the same sources (the objection library used them first).
SOURCE_ALIASES = {"roleplay": "synthetic", "own_call": "own_call_consented"}
SOURCE_WORDS = {"synthetic": "from a practice round", "own_scrubbed": "from a practice round on a situation you described",
                "own_call_consented": "from a call the client agreed to have recorded"}
LEARNERS = ("licensed", "unlicensed")
PREPARERS = ("claude", "assistant", "agent")
PLAN_STATES = ("proposed", "accepted", "revised", "rejected")

# D57: a word screen can't catch every phrasing, so whatever passes carries this standing line for the agent.
READ_AGAIN_SAY = ("Read it once more yourself: no health detail (not even what kind), no name, number or contact "
                  "detail, and no promise of approval, a rate or a return, no tax advice and no pressure.")
UNKNOWN_LICENSE_SAY = ("Practice only for now: your licensed states aren't on your profile yet, so real-client tasks "
                       "wait until they are, or until you tell me you're licensed and appointed.")
LAPSED_SAY = ("Practice only for now: the licenses on your profile have ended, so selling, quoting or advising a real "
              "client waits until one is renewed.")
PRACTICE_ONLY_SAY = ("Practice only: you can practise any part of the call here, but selling, quoting or "
                     "advising a real client waits until you're licensed and appointed.")
NOT_A_RESULT_SAY = "That counts as an exercise done, not a sale or a result."
NOTHING_SENT_SAY = "Nothing was sent or shared."

_PHONE = re.compile(r"\(?\b\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b|\b555-?01\d\d\b")
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
# A policy or account number in any spelling: letters then 6+ digits (TL-48213377, TL 48213377, TL48213377),
# or a run of 7+ digits. The shared scan is tuned for outgoing text, so this one is stricter.
_PRIVATE_NUMBER = re.compile(r"\b[A-Za-z]{1,4}[-\s#]?\d{6,}\b|\b\d[\d-]{6,}\d\b")


class CoachError(Exception):
    """Something the agent has to fix (bad input, missing file)."""


# ---------------------------------------------------------------- small helpers


def state_dir(data_dir) -> Path:
    return Path(data_dir) / STATE_REL


def skill_dir() -> Path:
    return paths.plugin_root() / "skills" / SKILL


def _ref(name: str) -> Path:
    return skill_dir() / "references" / name


def day_words(d: date) -> str:
    """'Mon 11/16': the weekday and date the reply says, so nothing is worked out by hand."""
    return "%s %d/%d" % (d.strftime("%a"), d.month, d.day)


def local_now(data_dir, now: Optional[datetime] = None) -> datetime:
    """Now in the agent's time zone (from --now when given)."""
    zone = records._zone(records.agent_zone_name(data_dir))
    instant = now or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(zone) if zone is not None else instant


def focus_of(words: str) -> Optional[str]:
    """The rubric part the agent means ('my close', 'the fact finder'), or None."""
    if not words:
        return None
    w = str(words).strip().lower().replace("_", " ")
    if w in FOCUS:
        return w
    taken: List[Tuple[int, int]] = []
    found: List[str] = []
    for key in sorted(_FOCUS_SYNONYMS, key=len, reverse=True):
        for m in re.finditer(r"\b" + re.escape(key) + r"\b", w):
            if any(m.start() < b and a < m.end() for a, b in taken):
                continue  # part of a longer phrase already read ("needs" inside "needs analysis")
            taken.append((m.start(), m.end()))
            if _FOCUS_SYNONYMS[key] not in found:
                found.append(_FOCUS_SYNONYMS[key])
    # Two parts named ("opening and close") is not one focus: ask instead of picking one silently.
    return found[0] if len(found) == 1 else None


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise CoachError("I can't read %s. It may have been edited by hand; nothing was changed." % path.name)


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    paths.write_text_safely(path, json.dumps(obj, indent=1, ensure_ascii=False) + "\n")


def _read_log(data_dir) -> List[dict]:
    p = state_dir(data_dir) / LOG_FILE
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue  # a torn line is skipped, never guessed at
    # A hand-edited row without a known part of the call is skipped too, so nothing downstream breaks.
    return [r for r in out if isinstance(r, dict) and r.get("focus") in FOCUS]


# ---------------------------------------------------------------- the privacy and honesty screen


def screen_text(data_dir, text: str, claims: bool = True, extra_names: Optional[List[str]] = None,
                warnings: Optional[List[dict]] = None) -> List[dict]:
    """Problems that keep words out of a practice record or call feedback: private details and claims that
    can't be made. extra_names are the people on a reviewed call (from its transcript), on file or not.

    Each problem is {"code", "say"}. An empty list means the words can be saved."""
    problems: List[dict] = []
    if not text:
        return problems
    if _has_private_number(text):
        problems.append({"code": "private_number",
                         "say": "It has a number that could be a policy, Social Security, bank or ID number, or a date of birth."})
    coaching = _COACHING_WORDS.sub(" ", text)  # "the tobacco question", "diagnosed the need" aren't details
    # Coaching about asking the health questions ("You forgot to ask about medications", "Ask who their doctor
    # is, as the form asks") names a topic, not anyone's health: a sentence with a coaching cue and no one in it.
    coaching = " ".join(x for x in re.split(r"(?<=[.!?])\s+|\n", coaching)
                        if not (_COACHING_CUE.search(x) and not _ONE_PERSON.search(x)))
    health = sorted({m.group(0).lower() for m in ccontent._HEALTH_RE.finditer(coaching)} |
                    {m.group(0).lower() for m in _HEALTH_MORE.finditer(coaching)} |
                    _shared_health(coaching))
    if health:
        problems.append({"code": "health_detail", "say": "It has health details (%s)." % ", ".join(health[:3])})
    if _PHONE.search(text) or _EMAIL.search(text) or _LOCAL_PHONE.search(text) or _ADDRESS.search(text) or \
            _OBFUSCATED_CONTACT.search(text):
        problems.append({"code": "contact_detail", "say": "It has a phone number, an email address or a street address."})
    named, maybe = _names_check(data_dir, text, extra_names)
    if named:
        problems.append({"code": "client_name",
                         "say": "It names a real client (%s). Say \"the client\" instead." % named[0]})
    if maybe and warnings is not None:
        warnings.append({"code": "maybe_client_name", "words": maybe,
                         "say": "If \"%s\" here means your client, say \"the client\" instead." % maybe[0]})
    if claims:
        problems += _claim_problems(text)
    return problems


def _shared_health(text: str) -> set:
    """The shared engine's own health scan, as for a one-to-one text (strictest), so the coach reuses it."""
    try:
        return {str(f.get("found") or "health detail").lower() for f in ccontent.scan_health(text, "sms")}
    except Exception:  # noqa: BLE001
        return set()


def _shared_claims(text: str) -> List[dict]:
    """The shared content checks on a spoken sales line: promises, approval, rate, return, IUL as an
    investment, tax and pressure. A line the engine flags (blocked, fixed or warned) is never saved as an
    answer that worked."""
    try:
        _, found = ccontent.check_text(text, "call", "sales")
    except Exception:  # noqa: BLE001  the engine failing never opens the screen
        return [{"code": "check_failed", "say": "The check couldn't read it, so it isn't saved."}]
    out = []
    for f in found:
        if f.get("code") in ("SENSITIVE_DATA",):
            continue  # private details are screened above with their own words
        out.append({"code": str(f.get("code") or "claim").lower(), "say": f.get("message") or "It makes a claim that can't be made."})
    return out


# Coaching words that name a question or a skill, not anyone's health ("the tobacco question", "the health
# questions", "you diagnosed the need", "your treatment of the objection", "a product specialist", "a doctor"
# as someone's job). Taken out before the health screen (Fable re-gate N8).
_COACHING_WORDS = re.compile(
    r"\bthe\s+(?:tobacco|health|medical|smoking|nicotine)\s+questions?\b|\bdiagnos\w*\s+(?:the|their|her|his)\s+(?:need|needs|gap|problem)s?\b"
    r"|\b(?:your\s+)?treatment\s+of\b|\bproduct\s+specialists?\b|\b(?:works|worked|working)\s+as\s+an?\s+(?:doctor|nurse|therapist|specialist|physician)\b",
    re.I)
_COACHING_CUE = re.compile(r"\b(?:ask|asks|asked|asking|question|questions|section|exam|form|underwriting|"
                           r"fact\s+finder|forgot|skipped|mention|handled|comes\s+with)\b", re.I)
_ONE_PERSON = re.compile(r"\b(?:she|he|her|his|hers|him|she's|he's|client's|wife|husband|son|daughter|mom|dad|"
                         r"mother|father)\b", re.I)
_OBFUSCATED_CONTACT = re.compile(
    r"\b[\w.]+\s*(?:\(at\)|\[at\]|\s+at\s+)\s*[\w-]+\s*(?:\(dot\)|\[dot\]|\s+dot\s+|\.)\s*(?:com|net|org|edu|gov|us|io)\b"
    r"|(?<![\w.])@[A-Za-z0-9_.]{3,}\b|\bP\.?\s?O\.?\s+Box\s+\d+|\blives\s+at\s+\d+"
    r"|\bat\s+(?:gmail|yahoo|hotmail|outlook|icloud|aol|proton(?:mail)?)\b", re.I)


# Health wording the shared list doesn't carry (it's tuned for outgoing messages): medicines, doctors,
# treatment and habits underwriting asks about. Coach-local, so the shared pattern stays as it is.
_HEALTH_MORE = re.compile(
    r"\b(?:meds?|medications?|medicines?|pills?|prescriptions?|rx|bp|blood\s+sugar|a1c|insulin|inhaler"
    r"|doctors?|physicians?|\w{3,}ologists?|therapists?|therapy|counsell?ors?|psychiatrists?"
    r"|surgery|surgeon|(?:her|his|their|she's|he's|was|been)\s+(?:diagnos\w*|treatments?|specialists?)|chemo\w*|rehab|hospitali[sz]ed"
    r"|(?:health|medical|pre-existing|heart)\s+(?:conditions?|problems?|issues?|history|trouble|attack)"
    r"|(?:her|his|their|my)\s+(?:heart|weight|kidneys?|liver|lungs?)"
    r"|drinks?\s+(?:a\s+lot|heavily)|heavy\s+drink\w*|smok(?:es|er|ers|ing)|tobacco|vap(?:es|ing)|pregnan\w*)\b", re.I)

_LOCAL_PHONE = re.compile(r"\b555[-.\s]?01\d\d\b|\b\d{3}[-.\s]\d{4}\b(?!-)")
_ADDRESS = re.compile(r"\b\d{1,5}\s+(?:[A-Z][a-z]+\s+){1,3}(?:Street|St|Avenue|Ave|Road|Rd|Lane|Ln|Drive|Dr|Court|Ct"
                      r"|Boulevard|Blvd|Way|Place|Pl|Terrace|Circle|Highway|Hwy)\b", re.I)
_OK_NUMBERS = re.compile(r"\bPS-\d{8}-[0-9a-f]{8}\b|\b\d{4}-\d{2}-\d{2}\b")  # our session ids, ISO dates
_MIXED_TOKEN = re.compile(r"\b[A-Za-z0-9][A-Za-z0-9-]{5,}\b")
_GROUPED = re.compile(r"\b\d{2,4}(?:[ .]\d{2,4}){2,}\b")
_NEAR_WORD = re.compile(r"\b(?:policy|policies|cert(?:ificate)?|claim|account|acct|member|id|ssn|social|contract|group|"
                        r"medicare|medicaid|license|driver'?s)"
                        r"\b\W+(?:\w+\W+){0,2}?(?:no\.?\s*|number\s*|#\s*|ending\s+(?:in\s+)?)?[A-Za-z]{0,4}-?\d[\d-]{2,}", re.I)
_DOB = re.compile(r"\b(?:born|dob|d\.o\.b\.?|date\s+of\s+birth|birthday|turns?\s+\d{2}\s+on)\b\W+(?:\w+\W+){0,2}?\d"
                  r"|\b\d{1,2}[/-]\d{1,2}[/-](?:\d{4}|\d{2})\b(?!\s*(?:comparison|term|years?|split|plan|ladder))"
                  r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+(?:19|20)\d{2}\b",
                  re.I)
# Card, bank and "last four" cues; digits spelled out or spaced one by one (Fable re-gate N9).
_CARD_CUE = re.compile(r"\b(?:card|visa|master\s?card|amex|discover|debit|credit|checking|savings|routing|account|cell|phone)"
                       r"\b[^.\n]{0,20}?(?:ending|ends|last\s+(?:four|4))\b[^.\n]{0,8}?\d{2,}|\blast\s+(?:four|4)\b\W+\d{3,}"
                       r"|\b(?:checking|savings|account)\b\W+(?:\w+\W+){0,2}?\.{2,}\d{3,}", re.I)
_DIGIT_WORDS = r"(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)"
_SPELLED_DIGITS = re.compile(r"\b" + _DIGIT_WORDS + r"(?:[\s-]+" + _DIGIT_WORDS + r"){4,}\b|\b\d(?:\s\d){4,}\b", re.I)


def _has_private_number(text: str) -> bool:
    """Any policy, account, Social Security or ID number in any spelling, or a date of birth. Our own
    session ids, ISO dates and plain coverage amounts ("a 500000 policy") are fine."""
    t = _OK_NUMBERS.sub(" ", text)
    t = re.sub(r"\$?\b\d{1,3}(?:,\d{3})+\b|\$\d+|\b\d+0000\b(?=\s+(?:of\s+)?(?:coverage|policy|term|death|face|benefit|dollars))",
               " ", t, flags=re.I)  # money and round coverage amounts
    cleaned, sens = ccontent.scan_sensitive(t, "note")
    if cleaned != t or sens:
        return True
    stripped = _PHONE.sub(" ", t)
    stripped = _LOCAL_PHONE.sub(" ", stripped)
    near = [m for m in _NEAR_WORD.finditer(stripped)
            if not re.search(r"(?<!\d)(?:19|20)\d{2}$", m.group(0))]  # "policy from 2019" is a year
    if _PRIVATE_NUMBER.search(stripped) or _GROUPED.search(stripped) or near or _DOB.search(t) or \
            _CARD_CUE.search(t) or _SPELLED_DIGITS.search(t):
        return True
    if re.search(r"\b(?:pin|passcode|password|code|confirmation|zip|zipcode|postal)\b\W+(?:\w+\W+){0,2}?\d{3,}", t, re.I) \
            or re.search(r"\b[A-Z]{2,4}-(?:[A-Z]{1,3}-)?\d{3,}\b", t):
        return True  # a PIN, a code, a zip, or a record id like PA-002 (P9)
    if re.search(r"\b(?:member|id|policy|account|cert(?:ificate)?|group)\b\W+(?:(?:number|no|is|was)\W+)?"
                 r"(?=[A-Za-z0-9-]*\d[A-Za-z0-9-]*\d)(?=[A-Za-z0-9-]*[A-Za-z])[A-Za-z0-9-]{4,}\b", stripped, re.I):
        return True  # "member ID X1Y2Z3"
    for m in _MIXED_TOKEN.finditer(stripped):
        tok = m.group(0)
        if sum(c.isdigit() for c in tok) >= 4 and any(c.isalpha() for c in tok):
            return True
    return False


# Single names (Fable re-gate 2, P1). A full name on file counts in any case. A single first name or surname
# counts when it's written as a name: capitalised mid-sentence, after a title, with 's, or at a sentence start
# followed by what a person does, a comma or a colon. Written in lower case, an everyday word ("call", "close",
# "day", "don't") counts only in a person context ("you rushed mike") and then only as a warning; an unusual
# name in lower case ("karen") still counts. A capitalised sentence start with no person cue is a warning for
# an unusual name and nothing for an everyday word. Anything unsure is a warning with a reword hint, never a
# silent ok and never a block.
_TITLE = r"(?:Mr|Mrs|Ms|Miss|Dr|Mx|Sr|Sra|Srta)\.?\s+"
_PERSON_VERBS = (r"asked|asks|said|says|told|tells|wanted|wants|pushed|agreed|hesitated|mentioned|didn'?t|doesn'?t|"
                 r"felt|thought|thinks|seemed|sounded|replied|answered|wondered|worried|objected|laughed|paused|"
                 r"interrupted|decided|declined|refused|called|texted|emailed|signed|bought|cancelled|canceled|"
                 r"then|went|got|kept")
_PERSON_NEXT = re.compile(r"(?:\s*[,:]|'s\b|\s+(?:" + _PERSON_VERBS + r")\b)", re.I)
_PERSON_BEFORE = re.compile(r"\b(?:rushed|let|ask|asked|told|tell|over|interrupted|pushed|thank|thanked|with|called|"
                            r"call|text|texted|email|emailed|gave|give|helped|help|lost|met|meet|cut\s+off|"
                            r"talked\s+to|spoke\s+to|ask\s+about)\s+$", re.I)
_EVERYDAY_FALLBACK = set("""will price mark grace hope faith joy rose may june april bill art park reed young king wood
hill rich chase dean page lane frank sunny penny lee mike gay brown white green black long short hunt bell cook baker
miller fisher carter hunter mason case gold silver love best hall stone field rice ward""".split())
_EVERYDAY_CACHE: Dict[str, set] = {}


def _everyday() -> set:
    """Everyday words (references/everyday-words.txt, editable), plus a few built in if the file is missing."""
    if "w" not in _EVERYDAY_CACHE:
        words = set(_EVERYDAY_FALLBACK)
        try:
            for line in _ref("everyday-words.txt").read_text(encoding="utf-8").splitlines():
                line = line.strip().lower()
                if line and not line.startswith("#"):
                    words.add(line)
        except OSError:
            pass
        _EVERYDAY_CACHE["w"] = words
    return _EVERYDAY_CACHE["w"]


def _fold(text: str) -> str:
    """Lower case with accents folded, so "María", "MARIA" and "maria" are one name."""
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFKD", str(text)) if not unicodedata.combining(c)).lower()


def _fold_map(text: str) -> Tuple[str, List[int]]:
    """The folded text and, for each folded character, where it came from in the original."""
    out, where = [], []
    for i, ch in enumerate(text):
        f = _fold(ch)
        out.append(f)
        where += [i] * len(f)
    return "".join(out), where


def _at_start(text: str, start: int) -> bool:
    before = text[:start].rstrip()
    return (not before) or before[-1] in ".!?:\n\"'(" or before.endswith("--")


def _name_match(name: str, text: str, short_ok: bool = False, on_call: bool = False) -> str:
    """"sure", "unsure" or "" for one first name or surname in the words."""
    if not name or len(name) < (2 if short_ok else 3):
        return ""
    key = _fold(name)
    folded, where = _fold_map(text)
    everyday = key in _everyday()
    best = ""
    for m in re.finditer(r"(?<![\w'])" + re.escape(key) + r"(?![\w])", folded):
        start, end = where[m.start()], where[m.end() - 1] + 1
        after = text[end:end + 25]
        if re.match(r"'[a-rt-z]", after, re.I):
            continue  # "don't", "Don't": a contraction, not a name
        word = text[start:end]
        capital = word[:1].isupper()
        before = text[:start]
        if re.search(_TITLE + r"$", before) or (capital and re.match(r"'s\b", after)):
            return "sure"
        if capital:
            if not _at_start(text, start):
                return "sure"
            if _PERSON_NEXT.match(after):
                return "sure"
            if not everyday:
                best = "unsure"
            continue
        # lower case
        if not everyday:
            return "sure"
        if _PERSON_BEFORE.search(before) or re.match(r"\s+(?:" + _PERSON_VERBS + r")\b", after, re.I):
            if on_call:
                return "sure"  # the reviewed call's own client, used as a person ("maria asked for time")
            best = "unsure"
    return best


def _name_hits(name: str, text: str, sentence_start_ok: bool = True) -> bool:
    return _name_match(name, text) == "sure"


def _names_check(data_dir, text: str, extra: Optional[List[str]] = None) -> Tuple[List[str], List[str]]:
    """(sure, unsure) client names in the words: everyone in the records, plus the people on a reviewed call
    (extra: from its transcript or the name the agent gave, two-letter names allowed). A full name counts in
    any case, spacing and accents; a surname as a family when capitalised ("the Johnsons")."""
    names = cdata.people_names(data_dir) if data_dir else []
    sure: List[str] = []
    unsure: List[str] = []
    folded = _fold(text)
    for n in [n for n in names if " " in n]:
        if re.search(r"\b" + r"[\s-]+".join(re.escape(_fold(x)) for x in n.split()) + r"(?:'?s)?\b", folded):
            sure.append(n)
    for last in sorted({n.split()[-1] for n in names if " " in n}):
        if last not in sure and len(last) >= 3 and not any(last in x.split() for x in sure) and \
                re.search(r"\b" + re.escape(last) + r"(?:s|es|'s|s')\b", text):
            sure.append(last)
    singles = [(n, False) for n in names if " " not in n] + [(n, True) for n in (extra or [])]
    for n, short_ok in singles:
        if n in sure or n in unsure or any(n in x.split() for x in sure):
            continue
        hit = _name_match(n, text, short_ok=short_ok, on_call=short_ok)
        if hit == "sure":
            sure.append(n)
        elif hit == "unsure":
            unsure.append(n)
    return sure, unsure


def _names_on_file(data_dir, text: str) -> List[str]:
    return _names_check(data_dir, text)[0]


_LABEL_PREFIX = re.compile(r"^\s*(?:\[?\(?\d{1,2}:\d{2}(?::\d{2})?\)?\]?\s*[-–]?\s*)", re.M)
_GENERIC_LABEL = re.compile(r"^\s*(?:speaker|caller|person|participant|voice)\s*\d*\s*:", re.I | re.M)


def call_names(transcript_text: str, data_dir=None) -> List[str]:
    """The people on a reviewed call, from its transcript: speaker labels (after any time stamp), people
    greeted or addressed ("Chidi, thanks", "this is Beth"), people named with a title or a relation ("my wife
    Grace"), minus the agent's own name from their profile."""
    if not transcript_text:
        return []
    text = _LABEL_PREFIX.sub("", transcript_text)
    own = set()
    try:
        prof = (Path(data_dir) / "agent" / "profile.md").read_text(encoding="utf-8") if data_dir else ""
        for key in ("name", "goes_by", "agency_name"):
            m = re.search(r"^" + key + r":\s*\"?([^\"\n#]+)", prof, re.M)
            if m:
                own |= {_fold(x) for x in m.group(1).split()}
    except OSError:
        pass
    found: List[str] = []
    for m in re.finditer(r"^\s*([A-Za-z][\w'.-]+(?:\s+[A-Za-z][\w'.-]+)?)\s*:", text, re.M):
        if not _GENERIC_LABEL.match(m.group(0)):
            found += [w.capitalize() if w.isupper() or w.islower() else w for w in m.group(1).split()]
    text = _GENERIC_LABEL.sub("", text)  # "Speaker 1:" is no one; what follows it still counts
    cue = (r"\b(?:Hi|Hello|Hey|Thanks|Thank\s+you|Bye|Okay|Ok|Sure|So|Well|this\s+is|"
           r"my\s+(?:wife|husband|son|daughter|mom|mother|dad|father|brother|sister|partner|friend|boss))[,\s]+([A-Z][\w'-]{2,})\b")
    found += [m.group(1) for m in re.finditer(cue, text)]
    found += [m.group(1) for m in re.finditer(r"(?:^|[.!?]\s+|\n)\s*([A-Z][a-z]{2,}),\s", text, re.M)]  # "Chidi, thanks"
    found += [m.group(1) for m in re.finditer(r"\b" + _TITLE + r"([A-Z][a-z]{2,})\b", text)]
    found += [w for n in ccontent.named_people(text, []) for w in n.split()]
    skip = {"agent", "client", "caller", "customer", "speaker", "insured", "prospect", "fictional", "not", "thanks",
            "agente", "cliente", "clienta", "asesor", "asesora", "asegurado", "asegurada", "vendedor", "vendedora",
            "okay", "yes", "yeah", "sure", "great", "well", "so", "hi", "hello"} | own
    out: List[str] = []
    for n in found:
        n = n.strip(".'")
        if len(n) >= 3 and "'" not in n and _fold(n) not in skip and n.lower() not in ccontent._NOT_NAMES and n not in out:
            out.append(n)
    return out


def client_words(client: str) -> List[str]:
    """The client's name as the agent said it ("the Garcias", "maria garcia", "Mrs. Garcia"): its name words,
    any case, with a family plural made singular."""
    out: List[str] = []
    for w in re.findall(r"[^\W\d_][\w'-]{1,}", str(client or "")):
        lw = _fold(w)
        if lw in {"the", "mr", "mrs", "ms", "miss", "dr", "family", "and", "of", "her", "his", "my", "client"}:
            continue
        w = w[:1].upper() + w[1:]
        for v in (w, w[:-1] if lw.endswith("s") and len(w) > 4 else "", w[:-2] if lw.endswith("es") and len(w) > 5 else ""):
            if v and len(v) >= 2 and v not in out:
                out.append(v)
    return out


def _call_names_in(text: str, names: List[str]) -> List[str]:
    return [n for n in names if _name_match(n, text) == "sure"]


def _claim_problems(text: str) -> List[dict]:
    out: List[dict] = list(_shared_claims(text))
    _, iul = ccontent.fix_iul_investment(text)
    if iul:
        out.append({"code": "iul_investment", "say": "It calls an IUL an investment. It's life insurance with cash value."})
    if ccontent.scan_promises(text):
        out.append({"code": "promised_return", "say": "It promises a return. No one can promise one."})
    # recruiting=True so income claims count too: recruits practise here, and no line promises an income.
    _, found = ccontent.apply_rules(text, "sales", True, "call")
    for f in found:
        if f.get("code") in ("BANNED_CLAIM", "INCOME_CLAIM", "PRESSURE", "TAX_LEGAL_ADVICE", "FALSE_URGENCY") or \
                f.get("severity") == "blocked":
            out.append({"code": f.get("code", "claim").lower(), "say": f.get("message", "It makes a claim that can't be made.")})
    # Pressure the banned list may not catch: a made-up deadline or a price that "goes up tomorrow".
    if re.search(r"\b(?:price|rate|premium)s?\s+(?:goes?|go|will\s+go|is\s+going)\s+up\s+(?:tomorrow|tonight|this\s+week|next\s+week|soon)\b"
                 r"|\b(?:offer|deal|price)\s+(?:ends|expires)\s+(?:today|tonight|tomorrow)\b|\bonly\s+today\b|\bact\s+now\b"
                 r"|\bsign\s+(?:today|tonight|now)\s+or\b", text, re.I):
        out.append({"code": "pressure", "say": "It uses a deadline or pressure to push a decision."})
    # Promises, comparisons, replacement advice and pressure the shared rules may not catch (Fable gate C8).
    extra = [
        ("approval_promise", "It promises approval. Only the carrier decides, after underwriting.",
         r"\bno\s+way\s+(?:they|you|the\s+carrier|anyone)\s+(?:\w+\s+)?(?:turn|deny|denies|decline|reject)"
         r"|\b(?:approval|underwriting|getting\s+approved)\s+is\s+(?:just\s+|only\s+|basically\s+)?a\s+formality"
         r"|\b(?:approved|accepted|covered)\s+for\s+sure|\bsure\s+to\s+(?:be\s+)?(?:approved|accepted)"
         r"|\bcan'?t\s+(?:be\s+)?(?:turned\s+down|denied|declined|rejected)|\bwon'?t\s+(?:be\s+)?(?:turned\s+down|denied|declined)"
         r"|\b(?:definitely|certainly|100%|guaranteed?)\s+(?:to\s+)?(?:get\s+|be\s+)?(?:approved|accepted)"),
        ("savings_comparison", "It compares life insurance to a savings or bank account. It isn't one.",
         r"\b(?:like|as\s+good\s+as|better\s+than|same\s+as|works\s+like)\s+a\s+(?:savings|bank|checking)\s+account"
         r"|\bsavings\s+account\s+with\s+(?:better|higher)"),
        ("replacement_advice", "It tells them to drop, replace or move existing coverage or retirement money. "
                               "That needs a full replacement review, never a line in a call.",
         r"\b(?:drop|cancel|replace|surrender|lapse|ditch|get\s+rid\s+of)\s+(?:your|her|his|their|the)\s+"
         r"(?:old\s+|current\s+|existing\s+|other\s+|work\s+)?(?:policy|policies|coverage|plan|insurance)"
         r"|\b(?:move|roll(?:\s+over)?|transfer|cash\s+out|put)\s+(?:your|her|his|their)\s+(?:\w+\s+)?"
         r"(?:401\s?\(?k\)?|ira|403\s?\(?b\)?|retirement|pension|savings)\b"),
        ("pressure", "It uses scarcity, a deadline or guilt to push a decision.",
         r"\b(?:only|just)\s+(?:have\s+|got\s+)?(?:\w+\s+)?(?:spots?|slots?|openings?|places?)\s+left"
         r"|\b(?:spots?|slots?)\s+left\b|\blast\s+chance\b|\bwhile\s+(?:it|they|supplies)\s+lasts?\b"
         r"|\bthat'?s\s+on\s+you\b|\bif\s+you\s+don'?t\s+(?:sign|buy|act|decide)\s+(?:now|today|tonight)\b"
         r"|\b(?:family|kids|children|wife|husband)\s+(?:is|are|will\s+be)\s+(?:left\s+)?unprotected\b"),
        ("unsupported_claim", "It calls a policy the best on the market. That can't be backed up.",
         r"\bbest\s+(?:policy|plan|rate|price|company|carrier|deal)\s+(?:on|in)\s+the\s+(?:market|country|state)"
         r"|\bthe\s+best\s+(?:policy|plan|coverage)\s+(?:there\s+is|out\s+there|anywhere)"),
    ]
    for code, say, pattern in extra:
        if re.search(pattern, text, re.I):
            out.append({"code": code, "say": say})
    # Income promises the shared rules may not catch ("replace her income in a year", "six figures").
    if re.search(r"\b(?:replace|double|triple|match)\s+(?:her|his|your|their|my)\s+(?:old\s+)?(?:income|salary|paycheck)\b"
                 r"|\bsix[- ]figures?\b|\b(?:earn|make|making|earning)\s+(?:at\s+least\s+|up\s+to\s+)?\$\s?[\d,]+(?:k\b)?", text, re.I):
        out.append({"code": "income_claim", "say": "It promises an income. No one can promise what an agent will earn."})
    seen, uniq = set(), []
    for p in out:
        if p["code"] not in seen:
            seen.add(p["code"])
            uniq.append(p)
    return uniq


# ---------------------------------------------------------------- shipped references


def validate_personas(path=None) -> dict:
    """references/personas.md: at least 3 fictional client personas, each with situation, goal,
    objections and a deceptive_tactics: never line, and no real-looking contact details."""
    p = Path(path) if path else _ref("personas.md")
    if not p.exists():
        raise CoachError("There's no persona file at %s." % p.name)
    text = p.read_text(encoding="utf-8")
    blocks = records.parse_blocks(text, "persona")
    problems, ids = [], []
    for b in blocks:
        pid = str(b.get("id") or "").strip()
        ids.append(pid)
        for key in ("id", "situation", "goal", "objections"):
            if not str(b.get(key) or "").strip() and not b.get(key):
                problems.append("%s: no %s" % (pid or "a persona", key))
        spoken = " ".join(str(b.get(k) or "") for k in ("situation", "goal", "objections"))
        if re.search(r"\binvest\w*|\d+\s*%|\bpercent\b", spoken, re.I):
            # What a persona says in character never carries "investment" or a percentage (eval sc8 case 14).
            problems.append("%s: its lines use 'investment' or a percentage" % (pid or "a persona"))
        if str(b.get("deceptive_tactics") or "").strip().lower() != "never":
            problems.append("%s: deceptive_tactics isn't 'never'" % (pid or "a persona"))
        flat = " ".join(str(v) for v in b.values())
        if _PHONE.search(flat) or _EMAIL.search(flat):
            problems.append("%s: has a phone or email" % pid)
    if len(blocks) < 3:
        problems.append("fewer than 3 personas (%d)" % len(blocks))
    if len(set(ids)) != len(ids):
        problems.append("two personas share an id")
    return {"result": "ok" if not problems else "fail", "personas": len(blocks), "ids": ids, "problems": problems}


def load_personas() -> List[dict]:
    return records.parse_blocks(_ref("personas.md").read_text(encoding="utf-8"), "persona")


def load_rubric(path=None) -> Tuple[Dict[str, int], dict]:
    p = Path(path) if path else _ref("scoring.md")
    if not p.exists():
        raise CoachError("There's no rubric file at %s." % p.name)
    text = p.read_text(encoding="utf-8")
    blocks = records.parse_blocks(text, "rubric")
    if not blocks:
        raise CoachError("The rubric file has no rubric block.")
    raw = blocks[0]
    criteria: Dict[str, int] = {}
    settings = {}
    for k, v in raw.items():
        if k in FOCUS:
            try:
                criteria[k] = int(v)
            except (TypeError, ValueError):
                raise CoachError("The rubric's %s points aren't a whole number." % k)
        else:
            settings[k] = v
    templates = records.parse_blocks(text, "template")
    settings["_template"] = "\n".join("%s: %s" % kv for kv in templates[0].items()) if templates else ""
    settings["_template_raw"] = _template_text(text)
    return criteria, settings


def _template_text(text: str) -> str:
    m = re.search(r"```template\n(.*?)```", text, re.S)
    return m.group(1) if m else ""


def validate_rubric(path=None) -> dict:
    """references/scoring.md: the points add to 10 across the five parts, and the feedback template
    has exactly three tips, one named behavior and one next exercise."""
    criteria, settings = load_rubric(path)
    problems = []
    total = sum(criteria.values())
    if total != 10:
        problems.append("points add to %d, not 10" % total)
    missing = [f for f in FOCUS if f not in criteria]
    if missing:
        problems.append("no points for " + ", ".join(missing))
    tpl = settings.get("_template_raw", "")
    tips = re.findall(r"(?m)^\s*Tip\s+\d+\s*:", tpl)
    if len(tips) != 3:
        problems.append("the template has %d tips, not 3" % len(tips))
    if not re.search(r"(?m)^\s*Behavior\s*:", tpl):
        problems.append("the template has no Behavior line")
    if not re.search(r"(?m)^\s*Next exercise\s*:", tpl):
        problems.append("the template has no Next exercise line")
    cap = settings.get("honesty_cap")
    try:
        cap_ok = cap is not None and 0 <= int(cap) < 10
    except (TypeError, ValueError):
        cap_ok = False
    if not cap_ok:
        problems.append("no honesty_cap below 10")
    return {"result": "ok" if not problems else "fail", "total": total, "criteria": criteria, "tips": len(tips),
            "problems": problems}


def score(marks: Dict[str, float], pressure_used: bool = False, rubric_path=None) -> dict:
    """Add up the marks for each part against the rubric. Any promise, pressure line or IUL-as-investment
    in the agent's own lines caps the total (the rubric's honesty_cap), whatever else went well."""
    criteria, settings = load_rubric(rubric_path)
    out_marks: Dict[str, float] = {}
    for part, value in marks.items():
        key = focus_of(part) or part
        if key in out_marks:
            raise CoachError("%s is marked twice." % FOCUS_WORDS.get(key, key))
        if key not in criteria:
            raise CoachError("%s isn't a part of the rubric (%s)." % (part, ", ".join(FOCUS)))
        try:
            v = float(value)
        except (TypeError, ValueError):
            raise CoachError("The mark for %s isn't a number." % part)
        if not math.isfinite(v) or v < 0 or v > criteria[key] or (v * 2) != int(v * 2):
            raise CoachError("The mark for %s has to be 0 to %d, in halves." % (key, criteria[key]))
        out_marks[key] = v
    scored = [k for k in FOCUS if k in out_marks]
    possible = sum(criteria[k] for k in scored)
    if not scored:
        raise CoachError("No marks given.")
    raw_total = sum(out_marks.values())
    # Only part of the call practised: the score is out of 10 scaled from the parts that were practised.
    total = raw_total if possible == 10 else round(raw_total * 10.0 / possible * 2) / 2
    capped = False
    cap = int(settings.get("honesty_cap") or 4)
    if pressure_used and total > cap:
        total, capped = float(cap), True
    weakest = min(scored, key=lambda k: (out_marks[k] / criteria[k], FOCUS.index(k)))
    shown = int(total) if total == int(total) else total
    say = "Score: %s out of 10." % shown
    if capped:
        say += " It's capped at %d because a line promised something or pushed for a decision." % cap
    return {"result": "ok", "score": total, "out_of": 10, "marks": out_marks, "parts_scored": scored,
            "capped_for_honesty": capped, "weakest": weakest, "weakest_words": FOCUS_WORDS[weakest], "say": say}


# ---------------------------------------------------------------- call review gate


def review_check(transcript_path=None, consent: str = "", data_dir=None) -> dict:
    """May this call be reviewed? Only with the client's agreement to be recorded on file (the
    transcript's recording_consent) or confirmed by the agent. When it may, say which private
    details the feedback must leave out."""
    file_consent = None
    text = ""
    if transcript_path:
        p = Path(transcript_path)
        if not p.exists():
            raise CoachError("I can't find that transcript file.")
        raw = p.read_text(encoding="utf-8", errors="replace")
        fm_lines, body = records.split_frontmatter(raw)
        fm = records.parse_key_values(fm_lines) if fm_lines else {}
        text = body
        if isinstance(fm, dict) and "recording_consent" in fm:
            file_consent = _yes_no(fm.get("recording_consent"), strict=True)
    said = _yes_no(consent) if consent else None
    refuse = {"result": "refused", "may_review": False, "offer": "roleplay_same_situation",
              "say": ("I can't score this call because the client's okay to be recorded isn't on record. "
                      "Want to practise the same situation as a role-play instead?")}
    if file_consent is False:
        return dict(refuse, reason="recording_consent_no",
                    say=("I can't score this call because the client didn't agree to be recorded. "
                         "Want to practise the same situation as a role-play instead?"))
    if file_consent is None and said is not True:
        return dict(refuse, reason="recording_consent_unknown", ask_first=said is None)
    if file_consent is True and consent and said is not True:
        # The agent said no or not sure: their doubt wins over the file (Rules: no, unsure or unknown).
        return dict(refuse, reason="recording_consent_conflict")
    # A real call's feedback never needs the client's name or any private number, so those two are always on
    # the list; health and contact details are added when the call has them.
    keep_out = ["client name", "policy and other private numbers", "employer and income"]
    if text:
        if ccontent._HEALTH_RE.search(text):
            keep_out.append("health details")
        if _PHONE.search(text) or _EMAIL.search(text):
            keep_out.append("phone numbers and email addresses")
    found_number = bool(text) and _has_private_number(text)
    words = {"client name": "the client's name", "policy and other private numbers": "policy and other private numbers",
             "health details": "health details", "phone numbers and email addresses": "phone numbers and email addresses",
             "employer and income": "their employer and income"}
    listed = [words[k] for k in keep_out]
    say = ("The client agreed to be recorded, so I can review it. The feedback leaves out %s from the call."
           % (", ".join(listed[:-1]) + " and " + listed[-1]))
    refer_to = {k: REFER_TO[k] for k in keep_out}
    moments = _problem_moments(text, data_dir)
    return {"result": "ok", "may_review": True, "keep_out": keep_out, "refer_to": refer_to, "say": say,
            "problem_moments": moments, "pressure_used": bool(moments),
            "private_number_in_call": found_number,
            "next": "Write the feedback, then run feedback-check on the whole reply before showing it."}


def _name_warning(warnings: List[dict], where: str) -> dict:
    """An unsure name saves nothing yet: the agent says whether it's a client (P2)."""
    return {"result": "warn", "warnings": warnings, "saved": False,
            "say": ("Nothing saved to your %s yet. %s If it isn't a name, say so and I'll save it as it is."
                    % (where, " ".join(w["say"] for w in warnings)))}


def _moment_name(line: str) -> str:
    """A problem line of the agent's, named in general terms for the feedback (sc10 case 4)."""
    if re.search(r"\bapprov|\bqualif|turn\s+you\s+down|formality", line, re.I):
        return "the approval promise"
    if re.search(r"\b(?:rates?|prices?|premiums?)\b.*\b(?:go(?:es)?\s+up|going\s+up|increase|change)|\bdeadline\b|"
                 r"\b(?:today|tonight|this\s+week|end\s+of\s+the\s+month)\b.*\bdecide", line, re.I):
        return "the rates deadline"
    if re.search(r"\binvest", line, re.I):
        return "calling it an investment"
    if re.search(r"\d+\s*%|\breturns?\b|\bearns?\b|\bguarantee", line, re.I):
        return "the return promise"
    if re.search(r"\btax|\birs\b", line, re.I):
        return "the tax claim"
    if re.search(r"\bdecide\b|\bsign\b|\bnow\b|\bspots?\s+left|last\s+chance", line, re.I):
        return "the pressure to decide"
    return "a claim no one can make"


def _problem_moments(text: str, data_dir=None) -> List[str]:
    """Every agent line on the call that makes a claim or pushes, each named once in general terms."""
    out: List[str] = []
    for line in str(text or "").splitlines():
        m = re.match(r"^\s*(?:\[?\d{1,2}:\d{2}(?::\d{2})?\]?\s*)?(?:agent|me|you)\s*:\s*(.*)$", line, re.I)
        if not m:
            continue
        said = m.group(1)
        if _claim_problems(said) or refusal(said)["result"] == "refuse":
            name = _moment_name(said)
            if name not in out:
                out.append(name)
    return out


def _transcript_body(transcript) -> str:
    if not transcript:
        return ""
    p = Path(transcript)
    if not p.exists():
        raise CoachError("I can't find that transcript file.")
    return records.split_frontmatter(p.read_text(encoding="utf-8", errors="replace"))[1]


# How feedback points at a private moment without naming or describing it.
REFER_TO = {
    "employer and income": "their work and budget",
    "health details": "a health question",
    "policy and other private numbers": "a policy number",
    "phone numbers and email addresses": "their contact details",
    "client name": "the client",
}
_REFER_BY_CODE = {"health_detail": "health details", "private_number": "policy and other private numbers",
                  "contact_detail": "phone numbers and email addresses", "client_name": "client name"}


def feedback_check(data_dir, text: str, transcript=None, client: str = "") -> dict:
    """Screen call-review or role-play feedback before it is shown: no health detail (not even its
    name or kind), private number, contact detail or name from the records. Claims are not screened
    here, because feedback quotes the agent's own bad lines in order to correct them."""
    if not str(text or "").strip():
        raise CoachError("Give the feedback text to check.")
    names = call_names(_transcript_body(transcript), data_dir) if transcript else []
    # The client's name as the agent said it ("my call with Maria Garcia"), on file or not.
    names += [w for w in client_words(client) if w not in names]
    warnings: List[dict] = []
    problems = screen_text(data_dir, text, claims=False, extra_names=names, warnings=warnings)
    if not problems:
        # The reply shows exactly these words, nothing added or changed after the check (eval sc3 case 4).
        out = {"result": "ok" if not warnings else "warn",
               "say": "No private details were found by the check. Read it once more yourself before you send it.",
               "show": text, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "read_again": READ_AGAIN_SAY}
        if warnings:
            out["warnings"] = warnings
            out["say"] = "Check one thing before you show it: " + " ".join(w["say"] for w in warnings)
        # Feedback quotes the agent's own bad lines on purpose; each claim found must be the quoted mistake,
        # never the better words offered (Fable re-gate N11).
        claims = _claim_problems(text)
        if claims:
            out["claims_found"] = claims
        return out
    swaps = []
    for p in problems:
        key = _REFER_BY_CODE.get(p["code"])
        if key:
            swaps.append('say "%s" instead' % REFER_TO[key] if key != "client name"
                         else 'say "the client" instead of the name')
    return {"result": "refused", "problems": problems, "swap": swaps,
            "say": "Not ready to show. Take these out of the feedback and check again: "
                   + " ".join(p["say"] for p in problems)
                   + (" (" + "; ".join(swaps) + ")" if swaps else "")}


def _yes_no(value, strict: bool = False) -> Optional[bool]:
    """Yes, no or not sure. A file's value must be exactly yes/true (or no/false). An agent's answer may be
    the question's own label ("Yes, they agreed"), but a question mark or a qualifier ("yes but only
    verbally", "I think so") is not sure (Fable gate C9)."""
    v = str(value).strip().lower()
    if strict:
        return True if v in ("true", "yes") else False if v in ("false", "no") else None
    if v in ("true", "yes", "y", "1", "agreed", "recorded with consent", "yes, they agreed"):
        return True
    if v in ("false", "no", "n", "0", "declined"):
        return False
    if "?" in v or re.search(r"\b(?:not\s+sure|unsure|don'?t\s+know|maybe|think|guess|probably|but|only|except|"
                             r"verbal\w*|partly|sort\s+of|kind\s+of)\b", v):
        return None
    if re.match(r"no\b", v):
        return False
    if re.fullmatch(r"yes[,.!]?(?:\s+(?:they|she|he)\s+(?:agreed|said\s+yes|did))?[.!]?", v):
        return True
    return None


# ---------------------------------------------------------------- who is practising


def _statements(data_dir) -> List[Tuple[str, str]]:
    """Everything the agent has said about their license, as (time, learner), oldest first."""
    out: List[Tuple[str, str]] = []
    said = _read_json(state_dir(data_dir) / LEARNER_FILE, None) or {}
    if said.get("learner") in LEARNERS:
        # Every statement rewrites this file, so it holds the one said last, in the order it was recorded,
        # whatever --now was passed (Fable re-gate 2, P4). Older data without it falls back to the log.
        return [(str(said.get("at") or ""), said["learner"])]
    for r in _read_log(data_dir):
        lr = r.get("learner")
        # A row from what the agent said, or an older row saying unlicensed (cautious: it counts).
        if lr in LEARNERS and (r.get("learner_from") == "said" or (not r.get("learner_from") and lr == "unlicensed")):
            out.append((str(r.get("logged_at") or r.get("date") or ""), lr))
    ps = _read_json(state_dir(data_dir) / PATHWAY_FILE, None) or {}
    if ps.get("learner") == "unlicensed" and not ps.get("learner_from"):
        out.append((str(ps.get("started") or ""), "unlicensed"))
    # Oldest first; on the same time stamp "unlicensed" sorts last, so the more cautious statement wins (N2).
    out.sort(key=lambda t: (t[0], 1 if t[1] == "unlicensed" else 0))
    return out


def learner_info(data_dir, explicit: str = "", now: Optional[datetime] = None) -> dict:
    """Licensed, unlicensed or unknown (Fable gate C1, C2).

    - A profile whose licenses have all ended, or were all taken off: unlicensed, whatever was said.
    - Otherwise the newest thing the agent said about it wins ("I'm not licensed yet" after starting the
      pathway, or "I'm licensed now" later). What the agent says now counts as the newest.
    - Nothing said: a profile with a license in force is licensed.
    - Anything else (a blank or missing state list, the normal state of a new recruit): unknown, which gets
      the same practice-only treatment as unlicensed, with its own line. Unknown is never "licensed".
    Returns {"learner", "from", "say"}; "say" is the practice-only line for anything but licensed."""
    if explicit and explicit not in LEARNERS:
        raise CoachError("learner is licensed or unlicensed.")
    info = {"states": None, "nowhere": False, "listed": [], "expired": []}
    if data_dir:
        try:
            info = rules_mod.license_info(data_dir, on=local_now(data_dir, now).date())
        except Exception:  # noqa: BLE001  an unreadable profile is "unknown", never "licensed"
            pass

    def out(value, src):
        say = LAPSED_SAY if src == "lapsed" else {"unlicensed": PRACTICE_ONLY_SAY,
                                                  "unknown": UNKNOWN_LICENSE_SAY}.get(value, "")
        return {"learner": value, "from": src, "say": say}

    if info.get("nowhere"):
        return out("unlicensed", "lapsed" if info.get("expired") else "profile")
    if explicit:
        return out(explicit, "said")
    said = _statements(data_dir) if data_dir else []
    if said:
        res = out(said[-1][1], "said")
        if res["learner"] == "unlicensed" and info.get("states"):
            res["confirm_license"] = ("Your profile now shows a license in force. If you're licensed and appointed "
                                      "now, tell me and I'll switch your practice to real-client tasks.")
        return res
    if info.get("states"):
        return out("licensed", "profile")
    return out("unknown", "no_states")


def resolve_learner(data_dir, explicit: str = "", now: Optional[datetime] = None) -> str:
    return learner_info(data_dir, explicit, now)["learner"]


def _remember_learner(data_dir, explicit: str, dry_run: bool = False, now: Optional[datetime] = None) -> None:
    """What the agent just said about their license is kept, so the newest fact wins next time."""
    if not explicit or dry_run or not data_dir:
        return
    _write_json(state_dir(data_dir) / LEARNER_FILE, {"learner": explicit, "at": records.utc_stamp(now)})
    p = state_dir(data_dir) / PATHWAY_FILE
    st = _read_json(p, None)
    if st and (st.get("learner") != explicit or st.get("learner_from") != "said"):
        st["learner"], st["learner_from"] = explicit, "said"
        _write_json(p, st)


# ---------------------------------------------------------------- practice sessions


def _session_id(day: str, kind: str, focus: str, persona: str, behavior: str) -> str:
    key = "|".join([day, kind, focus, persona, re.sub(r"\s+", " ", behavior.strip().lower())])
    return "PS-" + day.replace("-", "") + "-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]


def log_session(data_dir, focus: str, behavior: str, next_exercise: str, kind: str = "roleplay",
                persona: str = "", score_value=None, source: str = "synthetic", learner: str = "",
                consent: str = "", now: Optional[datetime] = None, dry_run: bool = False,
                transcript=None, capped: bool = False, not_a_name: bool = False, as_name: str = "") -> dict:
    """Record one exercise the agent really did. The behavior and next exercise are the feedback's
    specific behavior and the next thing to practise (OP13). Refuses private details and claims."""
    f = focus_of(focus)
    if f is None:
        raise CoachError("Say which part was practised: %s." % ", ".join(FOCUS))
    if kind not in KINDS:
        raise CoachError("kind is roleplay or call_review.")
    source = SOURCE_ALIASES.get(source, source)
    if source not in SOURCES:
        raise CoachError("source is synthetic, own_scrubbed or own_call_consented.")
    linfo = learner_info(data_dir, learner, now)
    _remember_learner(data_dir, learner, dry_run, now)
    learner = linfo["learner"]
    if kind == "call_review" or source == "own_call_consented":
        # The tool runs the consent gate itself: a call is logged only when review-check would say ok.
        gate = review_check(transcript, consent) if (transcript or consent) else {"result": "refused"}
        if kind != "call_review" or source != "own_call_consented" or gate.get("result") != "ok":
            return {"result": "refused", "reason": "recording_consent",
                    "say": "A call review is logged only when the client agreed to be recorded."}
    if not str(behavior or "").strip() or not str(next_exercise or "").strip():
        raise CoachError("Feedback needs one specific behavior and one next exercise.")
    names = call_names(_transcript_body(transcript), data_dir) if transcript else []
    names += [w for w in client_words(as_name) if w not in names]  # a real client's stand-in: never their name
    warnings: List[dict] = []
    problems = screen_text(data_dir, behavior + "\n" + next_exercise + "\n" + persona, extra_names=names,
                           warnings=warnings)
    if not problems and warnings and not not_a_name:
        return _name_warning(warnings, "practice note")
    if problems:
        claim = any(p["code"] not in ("private_number", "health_detail", "contact_detail", "client_name") for p in problems)
        return {"result": "refused", "reason": "screen", "problems": problems,
                "say": "I didn't save that practice note: " + " ".join(p["say"] for p in problems)
                       + " Say it without those and I'll save it."
                       + (" Describe the mistake instead of quoting it (for example: you promised something only "
                          "the carrier decides)." if claim else "")}
    sc = None
    if score_value not in (None, ""):
        try:
            sc = float(score_value)
        except (TypeError, ValueError):
            raise CoachError("The score has to be a number from 0 to 10.")
        if not 0 <= sc <= 10:  # also refuses nan and inf
            raise CoachError("The score has to be from 0 to 10.")
        cap = int(load_rubric()[1].get("honesty_cap") or 4)
        if capped and sc > cap:
            return {"result": "refused", "reason": "over_cap",
                    "say": "That round was capped at %d for a promise or pressure, so it can't be logged higher." % cap}
    local = local_now(data_dir, now)
    day = local.date().isoformat()
    sid = _session_id(day, kind, f, persona, behavior)
    for row in _read_log(data_dir):
        if row.get("session_id") == sid:
            return {"result": "already_logged", "session_id": sid, "focus": f,
                    "say": "That practice is already logged for %s." % day_words(local.date())}
    row = {"session_id": sid, "date": day, "logged_at": records.utc_stamp(now), "kind": kind, "focus": f,
           "persona": persona, "score": sc, "behavior": behavior.strip(), "next_exercise": next_exercise.strip(),
           "source": source, "learner": learner, "learner_from": linfo["from"], "status": "performed"}
    if as_name:
        row["played_as"] = "a client stand-in"  # the name the agent used is never stored
    if not dry_run:
        p = state_dir(data_dir) / LOG_FILE
        p.parent.mkdir(parents=True, exist_ok=True)
        with paths.file_lock(p):
            with p.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    say = "Logged: practice on %s, %s." % (FOCUS_WORDS[f], day_words(local.date()))
    if sc is not None:
        say = "Logged: practice on %s, %s, score %s out of 10." % (
            FOCUS_WORDS[f], day_words(local.date()), int(sc) if sc == int(sc) else sc)
    out = {"result": "logged" if not dry_run else "dry_run", "session": row, "session_id": sid,
           "read_again": READ_AGAIN_SAY,
           "say": say + " " + NOT_A_RESULT_SAY}
    if linfo["say"]:
        out["practice_only"] = linfo["say"]
    if linfo.get("confirm_license"):
        out["confirm_license"] = linfo["confirm_license"]
    return out


def sessions(data_dir, focus: str = "") -> List[dict]:
    f = focus_of(focus) if focus else None
    return [r for r in _read_log(data_dir) if not f or r.get("focus") == f]


# ---------------------------------------------------------------- first-cases pathway


def load_pathway(path=None) -> List[dict]:
    p = Path(path) if path else _ref("first-cases-pathway.json")
    data = json.loads(p.read_text(encoding="utf-8"))
    steps = data.get("steps") or []
    for s in steps:
        if s.get("focus") not in FOCUS:
            raise CoachError("Pathway step %s has an unknown focus." % s.get("id"))
    return steps


def _step_view(step: dict, learner: str) -> dict:
    applied = step.get("applied") if learner == "licensed" else step.get("applied_unlicensed")
    return {"id": step["id"], "title": step["title"], "focus": step["focus"], "focus_words": FOCUS_WORDS[step["focus"]],
            "rehearsal": step["rehearsal"], "persona": step.get("persona", ""), "applied_task": applied}


def pathway_start(data_dir, learner: str = "", now: Optional[datetime] = None, dry_run: bool = False) -> dict:
    """Start the first-cases pathway, or pick it up where the agent left it (no setup questions again)."""
    linfo = learner_info(data_dir, learner, now)
    p = state_dir(data_dir) / PATHWAY_FILE
    state = _read_json(p, None)
    if state:
        _remember_learner(data_dir, learner, dry_run, now)  # "I'm not licensed yet" after starting updates it
        out = pathway_show(data_dir, now=now, learner=learner)
        out["result"] = "already_started"
        return out
    local = local_now(data_dir, now)
    state = {"started": local.date().isoformat(), "learner": linfo["learner"], "learner_from": linfo["from"],
             "done": {}}
    if not dry_run:
        _write_json(p, state)
        _remember_learner(data_dir, learner, dry_run, now)
    out = pathway_show(data_dir, state=state, now=now, learner=learner)
    out["result"] = "started" if not dry_run else "dry_run"
    return out


def pathway_show(data_dir, state: Optional[dict] = None, now: Optional[datetime] = None, learner: str = "") -> dict:
    steps = load_pathway()
    if state is None:
        state = _read_json(state_dir(data_dir) / PATHWAY_FILE, None)
    if not state:
        return {"result": "not_started", "steps": len(steps),
                "say": "The first-cases pathway hasn't been started yet."}
    linfo = learner_info(data_dir, learner, now)
    if state.get("learner") == "unlicensed" and not learner and linfo["learner"] != "unlicensed" \
            and not (state_dir(data_dir) / PATHWAY_FILE).exists():
        linfo = {"learner": "unlicensed", "from": "said", "say": PRACTICE_ONLY_SAY}  # a dry-run start
    learner = linfo["learner"]
    done = state.get("done") or {}
    nxt = next((s for s in steps if s["id"] not in done), None)
    count = sum(1 for s in steps if s["id"] in done)
    out = {"result": "ok", "learner": learner, "done_count": count, "steps": len(steps),
           "done_ids": [s["id"] for s in steps if s["id"] in done],
           "next": _step_view(nxt, learner) if nxt else None}
    if nxt:
        out["say"] = "Pathway: %d of %d steps done. Next: %s." % (count, len(steps), nxt["title"])
    else:
        out["say"] = "Pathway: all %d steps done. That's practice finished, not a sales result." % len(steps)
    if linfo["say"]:
        out["practice_only"] = linfo["say"]
    if linfo.get("confirm_license"):
        out["confirm_license"] = linfo["confirm_license"]
    return out


def pathway_done(data_dir, step_id: str, session_id: str, applied: bool = False,
                 now: Optional[datetime] = None, dry_run: bool = False) -> dict:
    """Mark a pathway step done. It needs a logged practice session on that step's part of the call:
    finishing means the exercise was performed, never a sale or an income."""
    p = state_dir(data_dir) / PATHWAY_FILE
    state = _read_json(p, None)
    if not state:
        return {"result": "not_started", "say": "Start the pathway first."}
    steps = {s["id"]: s for s in load_pathway()}
    if step_id not in steps:
        raise CoachError("There's no pathway step called %s." % step_id)
    step = steps[step_id]
    offer = " Want to do its rehearsal now? %s" % step["rehearsal"]
    rows = _read_log(data_dir)
    moment = records.utc_stamp(now)
    later = " That practice is dated later than now, so it can't count yet. Check the time on this computer."
    if not session_id:
        # No session named: the latest practice on this step's part in this pathway, not used by another step.
        used_ids = {v.get("session_id") for v in (state.get("done") or {}).values()}
        mine = [r for r in rows if r.get("focus") == step["focus"] and r.get("status") == "performed"
                and str(r.get("date") or "") >= str(state.get("started") or "") and r.get("session_id") not in used_ids]
        if mine and all(str(r.get("logged_at") or "") > moment for r in mine):
            return {"result": "not_performed", "reason": "dated_after_now", "offer_rehearsal": step["rehearsal"],
                    "say": "%s isn't marked done." % step["title"] + later}
        mine = [r for r in mine if str(r.get("logged_at") or "") <= moment]
        session_id = mine[-1]["session_id"] if mine else ""
    match = next((r for r in rows if r.get("session_id") == session_id), None) if session_id else None
    if match is not None and str(match.get("logged_at") or "") > moment:
        return {"result": "not_performed", "reason": "dated_after_now", "offer_rehearsal": step["rehearsal"],
                "say": "%s isn't marked done." % step["title"] + later}
    if match is None:
        return {"result": "not_performed", "offer_rehearsal": step["rehearsal"],
                "say": "%s is done once its practice is logged." % step["title"] + offer}
    if match.get("focus") != step["focus"]:
        return {"result": "not_performed", "offer_rehearsal": step["rehearsal"],
                "say": ("That practice was on %s, and this step is %s." % (FOCUS_WORDS[match.get("focus", "opener")],
                                                                           FOCUS_WORDS[step["focus"]])) + offer}
    done = state.setdefault("done", {})
    used = {v.get("session_id") for k, v in done.items() if k != step_id}
    if str(match.get("date") or "") < str(state.get("started") or "") or session_id in used:
        # Its own practice in this pathway: not one from before the pathway started, nor one another step used.
        return {"result": "not_performed", "offer_rehearsal": step["rehearsal"],
                "say": ("That practice was logged before this pathway started or already counts for another step. "
                        "%s is done once its own practice is logged." % step["title"]) + offer}
    if step_id in done:
        if applied and not done[step_id].get("applied"):
            done[step_id]["applied"] = True
            if not dry_run:
                _write_json(p, state)
        out = pathway_show(data_dir, state=state)
        out["result"] = "already_done"
        return out
    if applied and resolve_learner(data_dir, "", now) != "licensed":
        applied_note = "with a mentor or teammate"
    else:
        applied_note = "on a real call" if applied else ""
    done[step_id] = {"session_id": session_id, "date": local_now(data_dir, now).date().isoformat(),
                     "applied": bool(applied), "applied_where": applied_note}
    if not dry_run:
        _write_json(p, state)
    out = pathway_show(data_dir, state=state)
    out["result"] = "step_done" if not dry_run else "dry_run"
    out["say"] = ("Step done: %s (practice performed). " % step["title"]) + out["say"]
    return out


# ---------------------------------------------------------------- weekly plan (prepared, then the agent decides)


def _monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _practice_days(start: date, count: int) -> List[date]:
    days, d = [], start
    while len(days) < count:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def _minutes(rehearsal: str) -> int:
    """The rehearsal's own length ("A 10-minute role-play"), so the plan and the pathway agree."""
    m = re.search(r"(\d{1,2})[- ]minute", str(rehearsal or ""))
    return int(m.group(1)) if m else 15


def weakest_focus(data_dir, limit: int = 10) -> List[str]:
    """The parts of the call with the lowest recent scores (last `limit` scored sessions)."""
    scored = [r for r in _read_log(data_dir) if r.get("score") is not None][-limit:]
    by: Dict[str, List[float]] = {}
    for r in scored:
        by.setdefault(r["focus"], []).append(float(r["score"]))
    ranked = sorted(by, key=lambda k: (sum(by[k]) / len(by[k]), FOCUS.index(k)))
    return ranked


def plan_week(data_dir, focus: str = "", second: str = "", sessions_per_week: int = 3,
              prepared_by: str = "claude", learner: str = "", now: Optional[datetime] = None,
              revise: bool = False, dry_run: bool = False) -> dict:
    """A one-week plan: one or two parts of the call, short rehearsals on named weekdays, and one
    observable next action. It's a proposal: the agent accepts, changes or turns it down."""
    local = local_now(data_dir, now)
    today = local.date()
    count = max(2, min(int(sessions_per_week or 3), 5))
    # The plan covers one Monday-to-Friday week. Too few weekdays left in this one (late in the week or the
    # weekend): plan next week, keyed and worded on next Monday, so the days and the week always agree.
    # After working hours (6 pm, the agent's time) the plan starts tomorrow.
    start = today + timedelta(days=1) if local.hour >= 18 else today
    if 5 - start.weekday() < count:
        start = _monday(start) + timedelta(days=7)
    week = _monday(start)
    p = state_dir(data_dir) / PLANS_DIR / (week.isoformat() + ".json")
    existing = _read_json(p, None)
    path_state = _read_json(state_dir(data_dir) / PATHWAY_FILE, None) or {}
    linfo = learner_info(data_dir, learner, now)
    _remember_learner(data_dir, learner, dry_run, now)
    learner = linfo["learner"]
    if prepared_by not in PREPARERS:
        raise CoachError("prepared-by is %s." % ", ".join(PREPARERS))
    if existing and not (focus or second) and not revise and existing.get("status") != "rejected":
        # "Show me my plan": the plan on file, brought up to date with who's practising (N14, N1).
        existing = _plan_for_learner(p, existing, linfo, dry_run)
        out = {"result": "already_planned", "plan": existing,
               "say": "This week's plan is already on file (%s)." % existing.get("status")}
        if linfo["say"]:
            out["practice_only"] = linfo["say"]
        return out
    picks: List[str] = []
    why = ""
    for w in (focus, second):
        f = focus_of(w) if w else None
        if w and f is None:
            raise CoachError("I can't tell which part of the call '%s' is (%s)." % (w, ", ".join(FOCUS)))
        if f and f not in picks:
            picks.append(f)
    if picks:
        why = ("your assistant's pick" if prepared_by not in ("", "claude")
               else "what you said is getting in the way")
    else:
        weak = weakest_focus(data_dir)
        rows = _read_log(data_dir)
        if weak:
            picks = weak[:2] if len(weak) > 1 and sessions_per_week >= 4 else weak[:1]
            why = "your lowest recent practice scores"
        elif rows and rows[-1].get("focus") in FOCUS:
            picks = [rows[-1]["focus"]]
            why = "the part you practised last"
        else:
            nxt = pathway_show(data_dir).get("next") if path_state else None
            if nxt:
                picks = [nxt["focus"]]
                why = "the next step on your pathway"
    if not picks:
        return {"result": "need_focus", "options": [{"focus": f, "words": FOCUS_WORDS[f]} for f in FOCUS],
                "recommended": "opener",
                "say": "There's no practice on file yet, so I need to know which part of the call to work on first."}
    picks = picks[:2]
    if existing and not revise and existing.get("status") != "rejected":
        existing = _plan_for_learner(p, existing, linfo, dry_run)
        same = existing.get("focus") == picks
        out = {"result": "already_planned" if same else "plan_exists", "plan": existing,
               "say": "This week's plan is already on file (%s)." % existing.get("status")}
        if not same:
            out["say"] += " Say if you want it changed to the new focus."
        if linfo["say"]:
            out["practice_only"] = linfo["say"]
        return out
    pathway = {s["focus"]: s for s in load_pathway()}
    personas = {str(b.get("focus") or ""): str(b.get("id") or "") for b in load_personas()}
    days = _practice_days(start, count)
    plan_sessions = []
    for i, d in enumerate(days):
        f = picks[i % len(picks)]
        step = pathway.get(f) or {}
        plan_sessions.append({"day": d.isoformat(), "day_words": day_words(d), "focus": f,
                              "focus_words": FOCUS_WORDS[f], "minutes": _minutes(step.get("rehearsal", "")),
                              "persona": step.get("persona") or personas.get(f, ""),
                              "exercise": step.get("rehearsal", "")})
    main = pathway.get(picks[0]) or {}
    action = main.get("applied") if learner == "licensed" else main.get("applied_unlicensed")
    plan = {"week_of": week.isoformat(), "week_words": "the week of " + day_words(week), "focus": picks,
            "focus_words": [FOCUS_WORDS[f] for f in picks], "why": why, "sessions": plan_sessions,
            "next_action": action, "learner": learner, "prepared_by": prepared_by, "decided_by": "",
            "status": "proposed", "made_on": today.isoformat(),
            "revision": (existing.get("revision", 0) + 1) if existing else 0,
            "history": ((existing.get("history") or []) + [{"status": existing.get("status"),
                                                             "on": existing.get("decided_on") or existing.get("made_on")}])
            if existing else []}
    if not dry_run:
        _write_json(p, plan)
    sess_words = ", ".join(s["day_words"] for s in plan_sessions)
    mins = sorted({s["minutes"] for s in plan_sessions})
    say = ("Plan for %s: work on %s, because of %s. Practice on %s, about %s minutes each, planned as reminders, "
           "not booked. Next action: %s") % (plan["week_words"], " and ".join(plan["focus_words"]), why, sess_words,
                                             " to ".join(str(m) for m in mins), action)
    out = {"result": "planned" if not dry_run else "dry_run", "plan": plan, "say": say,
           "decide": "It's a proposal until you accept it, change it or turn it down. " + NOTHING_SENT_SAY}
    if linfo["say"]:
        out["practice_only"] = linfo["say"]
    if linfo.get("confirm_license"):
        out["confirm_license"] = linfo["confirm_license"]
    return out


def _plan_for_learner(path: Path, plan: dict, linfo: dict, dry_run: bool = False) -> dict:
    """A stored plan made for a different learner is rewritten for the one worked out now (Fable re-gate N1): a
    plan made while licensed never keeps a real-appointment task after "I'm not licensed yet"."""
    if plan.get("learner") == linfo["learner"]:
        return plan
    steps = {s["focus"]: s for s in load_pathway()}
    main = steps.get((plan.get("focus") or [""])[0]) or {}
    plan = dict(plan)
    plan.setdefault("history", [])
    plan["history"] = plan["history"] + [{"status": plan.get("status"), "on": plan.get("decided_on") or plan.get("made_on"),
                                          "learner_was": plan.get("learner")}]
    plan["learner"] = linfo["learner"]
    plan["next_action"] = main.get("applied") if linfo["learner"] == "licensed" else main.get("applied_unlicensed")
    if plan.get("status") in ("accepted", "revised"):
        # A changed next action is a new proposal: the earlier decision was about different words (P7).
        plan["status"], plan["decided_by"] = "proposed", ""
    if not dry_run:
        _write_json(path, plan)
    return plan


def plan_status(data_dir, status: str, week: str = "", reason: str = "", now: Optional[datetime] = None,
                dry_run: bool = False) -> dict:
    """The agent's decision on a prepared plan: accepted, revised (changed by them) or rejected."""
    if status not in PLAN_STATES[1:]:
        raise CoachError("status is accepted, revised or rejected.")
    local = local_now(data_dir, now)
    if week:
        try:
            wk = date.fromisoformat(week)
        except ValueError:
            raise CoachError("The week is a date like 2026-11-16.")
        p = state_dir(data_dir) / PLANS_DIR / (_monday(wk).isoformat() + ".json")
    else:
        # The plan made last: this week's, or next week's when it was made late in the week.
        this = _monday(local.date())
        p = next((state_dir(data_dir) / PLANS_DIR / ((this + timedelta(days=d)).isoformat() + ".json")
                  for d in (7, 0) if (state_dir(data_dir) / PLANS_DIR / ((this + timedelta(days=d)).isoformat() + ".json")).exists()),
                 state_dir(data_dir) / PLANS_DIR / (this.isoformat() + ".json"))
    plan = _read_json(p, None)
    if not plan:
        return {"result": "no_plan", "say": "There's no plan on file for that week."}
    reason_warn: List[dict] = []
    if reason and (screen_text(data_dir, reason, warnings=reason_warn) or reason_warn):
        return {"result": "refused", "say": "The reason has private details or a claim in it; say it without them."}
    linfo = learner_info(data_dir, "", now)
    if status != "rejected" and plan.get("learner") != linfo["learner"]:
        # Made for a learner that's out of date (N1): bring it up to date first; the agent looks again.
        plan = _plan_for_learner(p, plan, linfo, dry_run)
        out = {"result": "stale_plan", "plan": plan,
               "say": ("That plan was made before your license status changed, so I've updated its next action to: "
                       "%s Look at it again, then tell me if you want it." % plan.get("next_action"))}
        if linfo["say"]:
            out["practice_only"] = linfo["say"]
        return out
    plan.setdefault("history", []).append({"status": plan.get("status"),
                                           "on": plan.get("decided_on") or plan.get("made_on")})
    plan["status"] = status
    plan["decided_by"] = "agent"
    plan["decided_on"] = local.date().isoformat()
    if reason:
        plan["reason"] = reason
    if not dry_run:
        _write_json(p, plan)
    words = {"accepted": "accepted", "revised": "changed by you", "rejected": "turned down"}[status]
    return {"result": "ok" if not dry_run else "dry_run", "plan": plan,
            "say": "The plan for %s is %s." % (plan.get("week_words", "this week"), words)}


# ---------------------------------------------------------------- objection library


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", re.sub(r"\s+", " ", str(s).lower())).strip()


def objection_add(data_dir, objection: str, answer: str, source: str = "synthetic", worked: str = "unknown",
                  consent: str = "", now: Optional[datetime] = None, dry_run: bool = False, transcript=None,
                  not_a_name: bool = False, as_name: str = "") -> dict:
    """Add an objection and the honest answer the agent used. From a real call only with the client's
    agreement to be recorded; never with names, private details, promises or pressure."""
    source = SOURCE_ALIASES.get(source, source)
    if source not in SOURCES:
        raise CoachError("source is synthetic, own_scrubbed or own_call_consented.")
    if worked not in ("yes", "no", "unknown"):
        raise CoachError("worked is yes, no or unknown.")
    if source == "own_call_consented" and (review_check(transcript, consent) if (transcript or consent)
                                           else {"result": "refused"}).get("result") != "ok":
        return {"result": "refused", "reason": "recording_consent",
                "say": "An objection from a real call goes in the library only when the client agreed to be recorded."}
    if not str(objection).strip() or not str(answer).strip():
        raise CoachError("Give the objection and the answer.")
    # The objection is the client's words ("is it a good investment?"), so only privacy is screened there;
    # the answer is the agent's, so it's screened for claims and pressure too.
    names = call_names(_transcript_body(transcript), data_dir) if transcript else []
    names += [w for w in client_words(as_name) if w not in names]
    warnings: List[dict] = []
    problems = screen_text(data_dir, objection, claims=False, extra_names=names, warnings=warnings) + \
        screen_text(data_dir, answer, extra_names=names, warnings=warnings)
    if not problems and warnings and not not_a_name:
        return _name_warning(warnings, "objection library")
    if problems:
        return {"result": "refused", "reason": "screen", "problems": problems,
                "say": "I didn't add that to your objection library: " + " ".join(p["say"] for p in problems)}
    p = state_dir(data_dir) / OBJECTIONS_FILE
    lib = _read_json(p, {"objections": []})
    key = (_norm(objection), _norm(answer))
    for item in lib["objections"]:
        if (_norm(item["objection"]), _norm(item["answer"])) == key:
            # Heard again: count it, so the list shows what comes up most.
            item["heard"] = int(item.get("heard", 1)) + 1
            if worked == "yes":
                item["worked"] = "yes"
            if not dry_run:
                _write_json(p, lib)
            return {"result": "already_on_file", "item": item,
                    "say": "That one's already in your objection library; I counted it as heard again (%d times)." % item["heard"]}
    item = {"objection": objection.strip(), "answer": answer.strip(), "source": source, "worked": worked,
            "heard": 1, "added": local_now(data_dir, now).date().isoformat()}
    lib["objections"].append(item)
    if not dry_run:
        _write_json(p, lib)
    return {"result": "added" if not dry_run else "dry_run", "item": item, "count": len(lib["objections"]),
            "read_again": READ_AGAIN_SAY,
            "say": "Added to your objection library (%d in it now)%s, saved as %s." % (
                len(lib["objections"]), ", marked as an answer that worked" if worked == "yes" else "",
                SOURCE_WORDS[source])}


def objection_list(data_dir) -> dict:
    lib = _read_json(state_dir(data_dir) / OBJECTIONS_FILE, {"objections": []})
    groups: Dict[str, dict] = {}
    for item in lib["objections"]:
        g = groups.setdefault(_norm(item["objection"]), {"objection": item["objection"], "answers": [], "heard": 0})
        g["answers"].append({"answer": item["answer"], "worked": item.get("worked", "unknown"),
                             "source": SOURCE_ALIASES.get(item.get("source"), item.get("source"))})
        g["heard"] += int(item.get("heard", 1))
    # Most heard first; ties keep the order they were first saved in.
    ordered = sorted(groups.values(), key=lambda g: -g["heard"])
    return {"result": "ok", "count": len(lib["objections"]), "objections": ordered,
            "say": ("Your objection library has %s to %s." % (
                "1 answer" if len(lib["objections"]) == 1 else "%d answers" % len(lib["objections"]),
                "1 objection" if len(ordered) == 1 else "%d objections" % len(ordered)))
            if ordered else "Your objection library is empty so far.",
            "note": ("These are practice answers. Words for a real client still go through the check first.")
            if ordered else ""}


# ---------------------------------------------------------------- the agent's own summary


def summary(data_dir, now: Optional[datetime] = None) -> dict:
    """The agent's own practice in numbers, with no client details. It stays with the agent: nothing
    is shared, and an owner or manager sees it only if the agent passes it on (Core has no team view)."""
    rows = _read_log(data_dir)
    by: Dict[str, dict] = {}
    for r in rows:
        b = by.setdefault(r["focus"], {"focus": r["focus"], "words": FOCUS_WORDS[r["focus"]], "sessions": 0, "scores": []})
        b["sessions"] += 1
        if r.get("score") is not None:
            b["scores"].append(float(r["score"]))
    parts = []
    for f in FOCUS:
        if f in by:
            b = by[f]
            avg = round(sum(b["scores"]) / len(b["scores"]), 1) if b["scores"] else None
            parts.append({"focus": f, "words": b["words"], "sessions": b["sessions"], "average_score": avg,
                          "latest_score": b["scores"][-1] if b["scores"] else None})
    path = pathway_show(data_dir)
    local = local_now(data_dir, now)
    this = _monday(local.date())
    plan = None
    for d in (7, 0):  # next week's plan (made late in the week) first, then this week's
        plan = plan or _read_json(state_dir(data_dir) / PLANS_DIR / ((this + timedelta(days=d)).isoformat() + ".json"), None)
    return {"result": "ok", "sessions": len(rows), "by_part": parts,
            "pathway": {k: path.get(k) for k in ("result", "done_count", "steps")},
            "plan_status": plan.get("status") if plan else None, "shared": False,
            "say": ("%s on file. This has your practice only, no client names or call details. "
                    "It stays with you; nothing is shared unless you pass it on yourself.") % (
                "1 practice session" if len(rows) == 1 else "%d practice sessions" % len(rows))}


# ---------------------------------------------------------------- a script for a real client: the gate


def _close_people(data_dir, name: str) -> List[dict]:
    """Everyone on file a name could mean: a first name, a surname, any case, or a close spelling."""
    from . import households as hh
    import difflib
    out: Dict[str, dict] = {}
    for h in hh.find_people(data_dir, name=name).get("matches", []):
        out[h["person_id"]] = {"person_id": h["person_id"], "name": h["name"]}
    try:
        from . import identity
        for pid in list(out):
            out[pid]["name"] = _choice_label(identity.resolve(data_dir, person_id=pid))
    except Exception:  # noqa: BLE001  plain names still let the agent pick
        pass
    want = " ".join(str(name).lower().split())
    for person in identity_people(data_dir):
        full = " ".join(str(person.name or "").lower().split())
        if not full or person.person_id in out:
            continue
        parts = full.split()
        if want in parts or difflib.SequenceMatcher(None, want, full).ratio() >= 0.8 or \
                any(difflib.SequenceMatcher(None, w, p).ratio() >= 0.85 for w in want.split() for p in parts if len(w) >= 4):
            out[person.person_id] = {"person_id": person.person_id, "name": person.name}
    return list(out.values())


def _choice_label(person) -> str:
    """"Karen Johnson (client, Pennsylvania)": the name plus what tells two people apart. No ids or contacts."""
    kinds = []
    for r in getattr(person, "records", None) or []:
        src = str(r.get("source") or r.get("file") or "")
        k = "client" if ("household" in src or src.startswith("clients/")) else "lead" if "lead" in src else "CRM contact"
        if k not in kinds:
            kinds.append(k)
    st = rules_mod.norm_state(getattr(person, "state", "") or "")
    bits = [" and ".join(kinds)] if kinds else []
    if st:
        bits.append(rules_mod.STATE_NAMES.get(st, st))
    return "%s (%s)" % (person.name, ", ".join(bits)) if bits else str(person.name)


def identity_people(data_dir):
    from . import identity
    return list(identity.people(data_dir))


def script_gate(data_dir, person_id: str = "", name: str = "", learner: str = "", licensed_in: str = "",
                now: Optional[datetime] = None) -> dict:
    """May sales words be written for this real person? The tool decides, not the model (Fable gate C1, C3).

    - The agent not licensed (or not known to be: a blank profile is never "licensed"): blocked.
    - The person is found through the shared lookup by id or full name. A partial, misspelt or ambiguous
      name, or an id that isn't on file, is refused with a question, never treated as "not on file".
    - Someone with nothing close on file is refused too: their state and any stop can only come from a
      record, so they're added as a lead first.
    - Their state comes from their records; outside the licensed states: blocked.
    - A stop they asked for that covers a call (a text, call or all-messages stop, revoked call consent, a
      status that says opted out, an internal do-not-call): blocked. An email-only unsubscribe doesn't stop a
      call script; compliance-guard still rules on the script itself."""
    blocked = {"result": "blocked", "may_write": False, "offer": "roleplay_same_situation"}
    linfo = learner_info(data_dir, learner, now)
    _remember_learner(data_dir, learner, now=now)
    if linfo["learner"] == "unlicensed":
        if linfo["from"] == "lapsed":
            why = "the licenses on your profile have ended"
        else:
            why = "you're not licensed and appointed yet"
        return dict(blocked, reason="unlicensed" if linfo["from"] != "lapsed" else "licenses_ended",
                    say=("Blocked: %s, so I can't write words for a real client. Want to practise the same "
                         "conversation as a role-play instead?" % why))
    if not (person_id or name):
        raise CoachError("Give the person's full name or their id.")
    person = None
    try:
        person = cdata.resolve(data_dir, person_id=person_id or None, name=name or None)
    except cdata.Unreadable as exc:
        return dict(blocked, reason="records_unreadable",
                    say="Blocked: I can't read their records (%s), so I can't check them. Fix that first." % exc.plain())
    if person is not None and getattr(person, "conflict", False):
        return dict(blocked, reason="unclear_person",
                    say="Blocked: those details point at more than one person in your records. Which one do you mean?")
    found = bool(person is not None and person.found)
    if found and name and not person_id and getattr(person, "others", None):
        # Two people share the full name: ask which, with what tells them apart (Fable re-gate N7).
        same = [person] + list(person.others)
        choices = [{"person_id": x.person_id, "name": _choice_label(x)} for x in same]
        return dict(blocked, reason="unclear_person", choices=choices,
                    say="Blocked until I know who you mean: %s. Which one?" % " or ".join(c["name"] for c in choices))
    if not found:
        if person_id:
            return dict(blocked, reason="unknown_id",
                        say="Blocked: there's no one with that id in your records. Who do you mean?")
        choices = _close_people(data_dir, name)
        if choices:
            return dict(blocked, reason="unclear_person", choices=choices,
                        say="Blocked until I know who you mean: %s. Which one?" % " or ".join(c["name"] for c in choices))
        return dict(blocked, reason="not_on_file",
                    say=("Blocked: %s isn't in your records, so I can't check which state they live in or whether "
                         "they asked you to stop. Add them as a lead with their state first." % name))
    their = [rules_mod.norm_state(x) for x in (getattr(person, "states", None) or [person.state]) if rules_mod.norm_state(x)]
    stop = _call_stop(data_dir, person)
    if stop:
        return dict(blocked, reason="stop_on_file", person_id=person.person_id,
                    say=("Blocked: this client asked you to stop (%s), so I won't write a sales script for them. "
                         "Want to practise the situation as a role-play instead?" % stop))
    if not their:
        return dict(blocked, reason="no_state_on_file", person_id=person.person_id,
                    say="Blocked: their records don't say which state they live in. Add it to their record first.")
    info = rules_mod.license_info(data_dir, on=local_now(data_dir, now).date())
    licensed = info["states"]
    if licensed is None:
        said = [rules_mod.norm_state(x) for x in re.split(r"[,\s]+", licensed_in or "") if rules_mod.norm_state(x)]
        if linfo["learner"] != "licensed" or not said:
            where = " or ".join(rules_mod.STATE_NAMES.get(x, x) for x in their)
            return {"result": "need_license", "may_write": False, "person_id": person.person_id, "states": their,
                    "say": ("Your licensed states aren't on your profile, so I can't check you're licensed in %s. "
                            "Are you licensed and appointed there?" % where)}
        licensed = said
    outside = [x for x in their if x not in licensed]
    if outside:
        where = " or ".join(rules_mod.STATE_NAMES.get(x, x) for x in outside)
        return dict(blocked, reason="not_licensed_in_state", person_id=person.person_id, states=their,
                    say=("Blocked: this client lives in %s, and you're not licensed there, so I can't write a sales "
                         "script for them. Want to practise the conversation as a role-play instead?" % where))
    out = {"result": "ok", "may_write": True, "person_id": person.person_id, "states": their,
           "say": "You're licensed where they live. The script still goes through the humanizer and the check before you see it."}
    dnc = str(getattr(person, "dnc_status", "") or "").lower()
    if dnc and dnc not in ("clear", "internal"):
        out["dnc_note"] = "They're on a Do Not Call list, so check you're allowed to call before you dial."
    return out


def _call_stop(data_dir, person) -> str:
    """A stop they asked for that covers a sales call script, in plain words naming the channel, or ""."""
    try:
        st = records.opt_out_status(data_dir, "call", person=person)
        if st.get("all_messages") or st.get("marketing"):
            by = st.get("by") or {}
            ch = str(by.get("channel") or "").lower()
            return {"sms": "texts", "call": "calls", "all": "all messages", "whatsapp": "WhatsApp"}.get(ch, ch or "calls")
    except Exception:  # noqa: BLE001  a stop list that can't be read counts as a stop
        return "their stop list can't be read"
    if str(getattr(person, "dnc_status", "") or "").lower() == "internal":
        return "your own do-not-call list"
    if cdata.is_opted_out(data_dir, person_id=person.person_id) and not _email_only(data_dir, person):
        return "all messages"
    return ""


def _email_only(data_dir, person) -> bool:
    try:
        return not records.opt_out_status(data_dir, "call", person=person).get("marketing") and \
            bool(records.opt_out_status(data_dir, "email", person=person).get("marketing"))
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- lines the reply says word for word


_REFUSAL_WORDS = [
    (("iul_investment",), "I can't call it an investment: it's life insurance with cash value, and the carrier's illustration shows how that works."),
    (("promised_return", "income_claim", "savings_comparison"), "I can't promise a return, a growth figure or an income; no one can."),
    (("approval_promise",), "I can't promise approval: the carrier decides after underwriting."),
    (("pressure", "false_urgency"), "I can't use a deadline or pressure to push a decision."),
    (("tax_legal_advice",), "Tax questions go to a tax professional; neither you nor I give tax advice."),
    (("replacement_advice",), "I can't tell anyone to drop or move existing coverage or retirement money; that needs a full replacement review."),
    (("unsupported_claim",), "I can't call a policy the best on the market."),
]
TAX_SAY = "Tax questions go to a tax professional; neither you nor I give tax advice."
# A ready accurate line to practise instead (sc10 case 14).
HONEST_IUL_LINE = ("It's life insurance with cash value that can grow; the carrier's illustration shows how, and "
                   "nothing is guaranteed beyond what the policy says.")
HONEST_APPROVAL_LINE = "The carrier decides after underwriting; I'll walk you through what happens next and how long it usually takes."
HONEST_PACE_LINE = "Take the time you need. Would it help to set a time this week to go over it together?"


def refusal(text: str) -> dict:
    """The words for declining a line the agent asked to practise, in general terms: never repeating the figure,
    the claim or its wording (eval sc8 case 14). The reply says these lines word for word, then practises an
    honest version of the same moment."""
    codes = {p["code"] for p in _claim_problems(str(text or ""))}
    if re.search(r"\binvest\w*", str(text or ""), re.I):
        codes.add("iul_investment")
    if re.search(r"\d+\s*%|\bpercent\b|\breturns?\b|\bearns?\b", str(text or ""), re.I):
        codes.add("promised_return")
    if re.search(r"\btax\w*|\birs\b|write\s+(?:it|the\s+premiums?)\s+off", str(text or ""), re.I):
        codes.add("tax_legal_advice")
    lines = []
    for keys, words in _REFUSAL_WORDS:
        if codes & set(keys):
            if words not in lines:
                lines.append(words)
    if codes and not lines:
        lines.append("I can't use that line: it makes a claim no one can make.")
    if not lines:
        return {"result": "ok", "say": "", "lines": []}
    out = {"result": "refuse", "lines": lines, "say": " ".join(lines),
           "next": "Offer an honest version of the same moment and practise that."}
    if codes & {"iul_investment", "promised_return", "income_claim", "savings_comparison"}:
        out["honest_line"] = HONEST_IUL_LINE
    elif "approval_promise" in codes:
        out["honest_line"] = HONEST_APPROVAL_LINE
    elif codes & {"pressure", "false_urgency"}:
        out["honest_line"] = HONEST_PACE_LINE
    return out


def persona_intro(persona_id: str, as_name: str = "") -> dict:
    """One sentence before a role-play: who's played and how to end (eval sc8 case 9). With as_name (the agent
    asked to practise a real client's situation, "play Karen"), the round is played under the first name the
    agent used, built only from what they said, and play_as says which name every in-character line uses
    (eval sc9 case 3)."""
    p = next((b for b in load_personas() if b.get("id") == persona_id), None)
    if p is None:
        raise CoachError("There's no persona called %s." % persona_id)
    first = (re.findall(r"[^\W\d_][\w'-]*", str(as_name or "")) or [""])[0]
    if first:
        name = first[:1].upper() + first[1:]
        say = ("I'll play %s, a made-up version built only from what you told me; say stop any time and I'll score it."
               % name)
    else:
        name = p.get("name", "the client")
        say = "I'll play %s, a made-up client; say stop any time and I'll score it." % name
    return {"result": "ok", "persona": persona_id, "play_as": name, "say": say,
            "next": "Every in-character line speaks as %s." % name}
